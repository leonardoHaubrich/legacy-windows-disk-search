"""Read-only raw access to disks and images: aligned reads, a small cache, extent concatenation.

macOS /dev/rdisk* and Windows physical drives reject reads that are not sector aligned, so
every read is widened to the alignment through a bounce buffer and sliced afterwards.
"""
from __future__ import annotations

import os
import stat
import sys
import threading
from collections import OrderedDict
from typing import Callable, List, Optional, Sequence, Tuple

DEFAULT_ALIGN = 512
CHUNK_SIZE = 256 * 1024
CACHE_CHUNKS = 32
MAX_PREAD = 64 * 1024 * 1024  # macOS pread fails with EINVAL above INT_MAX bytes
HAS_PREAD = hasattr(os, "pread")  # False on Windows

# ioctl request numbers (confirmed against <sys/disk.h> and <linux/fs.h>)
DKIOCGETBLOCKSIZE = 0x40046418
DKIOCGETBLOCKCOUNT = 0x40086419
BLKSSZGET = 0x1268
BLKGETSIZE64 = 0x80081272
IOCTL_DISK_GET_LENGTH_INFO = 0x0007405C
IOCTL_DISK_GET_DRIVE_GEOMETRY = 0x00070000

Extent = Tuple[int, int]


def is_windows_device(path: str) -> bool:
    """Return True for Windows device namespace paths such as \\\\.\\PhysicalDrive2."""
    return path.startswith("\\\\.\\") or path.startswith("//./")


def open_flags() -> int:
    """Return the os.open flags used for every source: read-only, binary on Windows."""
    return os.O_RDONLY | getattr(os, "O_BINARY", 0)


def _ioctl_int(fd: int, request: int, fmt: str) -> Optional[int]:
    """Run an ioctl that returns one integer, or return None when unsupported."""
    try:
        import fcntl
        import struct

        buf = fcntl.ioctl(fd, request, b"\0" * struct.calcsize(fmt))
        return int(struct.unpack(fmt, buf)[0])
    except (ImportError, OSError, ValueError):
        return None


def _windows_geometry(fd: int) -> Tuple[Optional[int], Optional[int]]:
    """Return (size, sector_size) of a Windows device via DeviceIoControl, None when unknown."""
    try:
        import ctypes
        import msvcrt
        from ctypes import wintypes
    except ImportError:
        return None, None
    handle = msvcrt.get_osfhandle(fd)  # type: ignore[attr-defined]
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    returned = wintypes.DWORD(0)
    length = ctypes.c_longlong(0)
    size = None
    if kernel32.DeviceIoControl(handle, IOCTL_DISK_GET_LENGTH_INFO, None, 0, ctypes.byref(length),
                                8, ctypes.byref(returned), None):
        size = int(length.value)
    geo = (ctypes.c_ubyte * 24)()
    sector = None
    if kernel32.DeviceIoControl(handle, IOCTL_DISK_GET_DRIVE_GEOMETRY, None, 0, geo, 24,
                                ctypes.byref(returned), None):
        sector = int.from_bytes(bytes(geo[20:24]), "little") or None
    return size, sector


def detect_geometry(fd: int, path: str) -> Tuple[Optional[int], int, bool]:
    """Return (size or None, logical sector size, is_device) for an open descriptor."""
    if is_windows_device(path):
        size, sector = _windows_geometry(fd)
        return size, sector or DEFAULT_ALIGN, True
    st = os.fstat(fd)
    if stat.S_ISREG(st.st_mode):
        return st.st_size, DEFAULT_ALIGN, False
    size: Optional[int] = None
    try:
        end = os.lseek(fd, 0, os.SEEK_END)
        os.lseek(fd, 0, os.SEEK_SET)
        size = end or None  # macOS raw devices report 0 here
    except OSError:
        size = None
    sector: Optional[int] = None
    if sys.platform == "darwin":
        sector = _ioctl_int(fd, DKIOCGETBLOCKSIZE, "I")
        count = _ioctl_int(fd, DKIOCGETBLOCKCOUNT, "Q")
        if size is None and sector and count:
            size = sector * count
    elif sys.platform.startswith("linux"):
        sector = _ioctl_int(fd, BLKSSZGET, "i")
        if size is None:
            size = _ioctl_int(fd, BLKGETSIZE64, "Q")
    return size, sector or DEFAULT_ALIGN, True


class RawReader:
    """Read-only reader over a device or image file with aligned, cached reads."""

    def __init__(self, path: str, align: Optional[int] = None, chunk_size: int = CHUNK_SIZE,
                 cache_chunks: int = CACHE_CHUNKS) -> None:
        """Open path read-only and detect its size and sector size.

        Args:
            path: device (/dev/rdisk4, /dev/sdb, \\\\.\\PhysicalDrive2) or image file.
            align: read alignment in bytes; defaults to the logical sector size.
            chunk_size: cache chunk size in bytes (rounded up to the alignment).
            cache_chunks: number of chunks kept in the LRU cache (0 disables it).

        Raises:
            PermissionError: the OS refused read access (see disk_probe for fixes).
            OSError: any other open failure.
        """
        self.path = path
        self.fd = os.open(path, open_flags())
        self._lock = threading.Lock()
        try:
            self.size, self.sector_size, self.is_device = detect_geometry(self.fd, path)
        except Exception:
            os.close(self.fd)
            raise
        self.align = max(1, align or self.sector_size)
        self.chunk_size = -(-max(chunk_size, self.align) // self.align) * self.align
        self.cache_chunks = cache_chunks
        self._cache: "OrderedDict[int, bytes]" = OrderedDict()

    def _pread(self, offset: int, size: int) -> bytes:
        """Read up to size bytes at offset (os.pread, or lseek+read under a lock on Windows)."""
        if HAS_PREAD:
            return os.pread(self.fd, size, offset)
        with self._lock:  # Windows: the file position is shared, so seek+read must not interleave
            os.lseek(self.fd, offset, os.SEEK_SET)
            return os.read(self.fd, size)

    def _read_loop(self, offset: int, size: int) -> bytes:
        """Read until size bytes are gathered or end of data."""
        parts: List[bytes] = []
        got = 0
        while got < size:
            data = self._pread(offset + got, min(size - got, MAX_PREAD))
            if not data:
                break
            parts.append(data)
            got += len(data)
        return b"".join(parts)

    def read_aligned(self, offset: int, size: int) -> bytes:
        """Read [offset, offset+size) without the cache, widening to the alignment."""
        if size <= 0 or offset < 0:
            return b""
        if self.size is not None:
            size = min(size, self.size - offset)
            if size <= 0:
                return b""
        start = offset - offset % self.align
        end = -(-(offset + size) // self.align) * self.align
        if self.size is not None and self.size % self.align == 0:
            end = min(end, self.size)
        data = self._read_loop(start, end - start)
        return data[offset - start:offset - start + size]

    def _chunk(self, index: int) -> bytes:
        """Return one cache chunk, reading it on a miss."""
        data = self._cache.get(index)
        if data is not None:
            self._cache.move_to_end(index)
            return data
        try:
            data = self.read_aligned(index * self.chunk_size, self.chunk_size)
        except OSError:
            data = b""  # a chunk past the device end can fail; caller falls back
        self._cache[index] = data
        while len(self._cache) > self.cache_chunks:
            self._cache.popitem(last=False)
        return data

    def read(self, offset: int, size: int) -> bytes:
        """Return up to size bytes at offset (short only at the end of the source)."""
        if size <= 0 or offset < 0:
            return b""
        if self.cache_chunks <= 0 or size > self.chunk_size * 4:
            return self.read_aligned(offset, size)
        first = offset // self.chunk_size
        last = (offset + size - 1) // self.chunk_size
        buf = b"".join(self._chunk(i) for i in range(first, last + 1))
        rel = offset - first * self.chunk_size
        out = buf[rel:rel + size]
        if len(out) < size and (self.size is None or offset + len(out) < self.size):
            return self.read_aligned(offset, size)
        return out

    def read_exact(self, offset: int, size: int) -> bytes:
        """Like read() but raise EOFError when fewer than size bytes are available."""
        data = self.read(offset, size)
        if len(data) != size:
            raise EOFError(f"{self.path}: wanted {size} bytes at {offset}, got {len(data)}")
        return data

    def close(self) -> None:
        """Close the descriptor (idempotent)."""
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1
        self._cache.clear()

    def __enter__(self) -> "RawReader":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


ReadFn = Callable[[int, int], bytes]


class ExtentReader:
    """Concatenate (offset, length) extents of a base reader into one linear byte space."""

    def __init__(self, read: ReadFn, extents: Sequence[Extent]) -> None:
        """Build the map.

        Args:
            read: function (offset, size) -> bytes on the underlying source.
            extents: (absolute byte offset, byte length) in volume order.

        Raises:
            ValueError: an extent has a negative offset or a non-positive length.
        """
        for off, length in extents:
            if off < 0 or length <= 0:
                raise ValueError(f"bad extent ({off}, {length})")
        self._read = read
        self.extents: List[Extent] = list(extents)
        self.size = sum(length for _, length in self.extents)

    def read(self, offset: int, size: int) -> bytes:
        """Return up to size bytes at offset in the concatenated space."""
        if offset < 0 or size <= 0 or offset >= self.size:
            return b""
        size = min(size, self.size - offset)
        parts: List[bytes] = []
        base = 0
        pos = offset
        end = offset + size
        for ext_off, ext_len in self.extents:
            if pos >= end:
                break
            if pos < base + ext_len:
                within = pos - base
                take = min(ext_len - within, end - pos)
                data = self._read(ext_off + within, take)
                parts.append(data)
                pos += len(data)
                if len(data) < take:
                    break  # source truncated
            base += ext_len
        return b"".join(parts)


def open_raw(path: str, **kwargs: int) -> RawReader:
    """Open a device or image read-only (see RawReader)."""
    return RawReader(path, **kwargs)  # type: ignore[arg-type]


__all__ = ["RawReader", "ExtentReader", "open_raw", "open_flags", "detect_geometry",
           "is_windows_device", "Extent", "ReadFn"]
