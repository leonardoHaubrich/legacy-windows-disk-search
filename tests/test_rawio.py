"""Tests for lwds.rawio: read-only open, aligned reads, cache, extents, size detection."""
from __future__ import annotations

import errno
import os
from pathlib import Path
from typing import Dict, List, Tuple

import pytest

from lwds import rawio


@pytest.fixture
def image(tmp_path):
    """A 64 KiB image whose bytes encode their own offset."""
    data = bytes((i * 7 + i // 256) & 0xFF for i in range(64 * 1024))
    path = tmp_path / "img.bin"
    path.write_bytes(data)
    return path, data


@pytest.mark.parametrize("offset,size", [(0, 512), (1, 3), (511, 2), (1000, 5000), (65000, 536)])
def test_read_matches_file(image, offset, size):
    path, data = image
    with rawio.open_raw(str(path)) as reader:
        assert reader.read(offset, size) == data[offset:offset + size]
        assert reader.size == len(data)
        assert not reader.is_device


def test_read_past_end_is_short_and_read_exact_raises(image):
    path, data = image
    with rawio.RawReader(str(path)) as reader:
        assert reader.read(len(data) - 10, 100) == data[-10:]
        assert reader.read(len(data) + 5, 10) == b""
        assert reader.read(0, 0) == b"" and reader.read(-1, 4) == b""
        assert reader.read_aligned(len(data), 4) == b""
        with pytest.raises(EOFError):
            reader.read_exact(len(data) - 4, 8)


def test_source_is_opened_read_only(image):
    path, _ = image
    reader = rawio.RawReader(str(path))
    with pytest.raises(OSError):
        os.write(reader.fd, b"x")
    reader.close()
    reader.close()  # idempotent
    access_mode = getattr(os, "O_ACCMODE", os.O_RDONLY | os.O_WRONLY | os.O_RDWR)  # none on Windows
    assert rawio.open_flags() & access_mode == os.O_RDONLY


def test_windows_fallback_without_pread_reads_aligned_and_threadsafe(
        image: Tuple[Path, bytes], monkeypatch: pytest.MonkeyPatch) -> None:
    """Without os.pread (Windows) reads use lseek+read under the lock, still sector aligned."""
    import threading

    path, data = image
    monkeypatch.setattr(rawio, "HAS_PREAD", False)
    reader = rawio.RawReader(str(path), cache_chunks=0)
    seen: List[Tuple[int, int]] = []
    real_read = os.read

    def spy(fd: int, size: int) -> bytes:
        """Record the file position and size of every read."""
        seen.append((os.lseek(fd, 0, os.SEEK_CUR), size))
        return real_read(fd, size)

    monkeypatch.setattr(rawio.os, "read", spy)
    assert reader.read(3, 700) == data[3:703]
    assert all(offset % 512 == 0 and size % 512 == 0 for offset, size in seen)
    results: Dict[int, bool] = {}

    def worker(start: int) -> None:
        """Read 20 unaligned ranges and record whether all matched."""
        offsets = [start + i * 997 for i in range(20)]
        results[start] = all(reader.read(off, 513) == data[off:off + 513] for off in offsets)

    threads = [threading.Thread(target=worker, args=(n * 2000,)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    reader.close()
    assert all(results.values()) and len(results) == 8


def test_unaligned_reads_go_through_bounce_buffer(image, monkeypatch):
    path, data = image
    reader = rawio.RawReader(str(path), cache_chunks=0)
    real = reader._pread

    def strict(offset, size):  # behave like /dev/rdisk: reject unaligned requests
        if offset % 512 or size % 512:
            raise OSError(errno.EINVAL, "unaligned")
        return real(offset, size)

    monkeypatch.setattr(reader, "_pread", strict)
    assert reader.read(3, 700) == data[3:703]
    assert reader.read(4095, 2) == data[4095:4097]
    reader.close()


def test_cache_serves_sequential_reads(image, monkeypatch):
    path, data = image
    reader = rawio.RawReader(str(path), chunk_size=4096, cache_chunks=2)
    calls = []
    real = reader._pread
    monkeypatch.setattr(reader, "_pread", lambda o, s: calls.append((o, s)) or real(o, s))
    out = b"".join(reader.read(i, 1024) for i in range(0, 8192, 1024))
    assert out == data[:8192]
    assert len(calls) == 2  # two 4 KiB chunks
    reader.read(16384, 10)
    reader.read(0, 10)  # chunk 0 was evicted (LRU of 2)
    assert len(calls) == 4
    big = reader.read(0, 4096 * 5)  # larger than 4 chunks: direct read
    assert big == data[:4096 * 5]
    reader.close()


def test_chunk_failure_falls_back_to_direct_read(image, monkeypatch):
    path, data = image
    reader = rawio.RawReader(str(path), chunk_size=4096)
    real = reader.read_aligned
    state = {"n": 0}

    def flaky(offset, size):
        state["n"] += 1
        if state["n"] == 1:
            raise OSError(errno.EIO, "past end")
        return real(offset, size)

    monkeypatch.setattr(reader, "read_aligned", flaky)
    assert reader.read(10, 20) == data[10:30]
    reader.close()


def test_open_missing_file_raises(tmp_path):
    with pytest.raises(OSError):
        rawio.RawReader(str(tmp_path / "missing.img"))


def test_extent_reader_concatenates_in_order(image):
    path, data = image
    with rawio.open_raw(str(path)) as reader:
        ext = rawio.ExtentReader(reader.read, [(8192, 1000), (0, 512), (30000, 2000)])
        expected = data[8192:9192] + data[0:512] + data[30000:32000]
        assert ext.size == len(expected)
        assert ext.read(0, ext.size) == expected
        assert ext.read(990, 30) == expected[990:1020]
        assert ext.read(1400, 1000) == expected[1400:2400]
        assert ext.read(ext.size - 5, 50) == expected[-5:]
        assert ext.read(ext.size, 1) == b"" and ext.read(-1, 1) == b"" and ext.read(0, 0) == b""


def test_extent_reader_stops_on_truncated_source(image):
    path, data = image
    with rawio.open_raw(str(path)) as reader:
        ext = rawio.ExtentReader(reader.read, [(len(data) - 100, 1000), (0, 10)])
        assert ext.read(0, 2000) == data[-100:]


@pytest.mark.parametrize("extents", [[(-1, 10)], [(0, 0)]])
def test_extent_reader_rejects_bad_extents(extents):
    with pytest.raises(ValueError):
        rawio.ExtentReader(lambda o, s: b"", extents)


def test_detect_geometry_regular_file(image):
    path, data = image
    fd = os.open(str(path), os.O_RDONLY)
    try:
        assert rawio.detect_geometry(fd, str(path)) == (len(data), 512, False)
        assert rawio._ioctl_int(fd, rawio.DKIOCGETBLOCKSIZE, "I") is None  # ENOTTY on files
    finally:
        os.close(fd)


@pytest.mark.parametrize("platform,values,expected", [
    ("darwin", {rawio.DKIOCGETBLOCKSIZE: 4096, rawio.DKIOCGETBLOCKCOUNT: 10}, (40960, 4096, True)),
    ("linux", {rawio.BLKSSZGET: 512, rawio.BLKGETSIZE64: 123456}, (123456, 512, True)),
    ("sunos5", {}, (None, 512, True)),
])
def test_detect_geometry_devices_use_ioctls(monkeypatch, platform, values, expected):
    if not os.path.exists("/dev/null"):
        pytest.skip("needs /dev/null as a stand-in character device")
    monkeypatch.setattr(rawio.sys, "platform", platform)
    monkeypatch.setattr(rawio, "_ioctl_int", lambda fd, req, fmt: values.get(req))
    fd = os.open("/dev/null", os.O_RDONLY)
    try:
        assert rawio.detect_geometry(fd, "/dev/null") == expected
    finally:
        os.close(fd)


def test_windows_paths_detected_and_geometry_degrades_off_windows():
    assert rawio.is_windows_device("\\\\.\\PhysicalDrive2")
    assert rawio.is_windows_device("//./PhysicalDrive0")
    assert not rawio.is_windows_device("/dev/rdisk4")
    if os.name != "nt":
        assert rawio._windows_geometry(0) == (None, None)


def test_windows_device_geometry_branch(monkeypatch):
    monkeypatch.setattr(rawio, "_windows_geometry", lambda fd: (1 << 30, 4096))
    assert rawio.detect_geometry(0, "\\\\.\\PhysicalDrive1") == (1 << 30, 4096, True)
    monkeypatch.setattr(rawio, "_windows_geometry", lambda fd: (None, None))
    assert rawio.detect_geometry(0, "\\\\.\\PhysicalDrive1") == (None, 512, True)


def test_unknown_size_reads_until_eof(image, monkeypatch):
    path, data = image
    reader = rawio.RawReader(str(path), chunk_size=4096)
    reader.size = None
    assert reader.read(len(data) - 3, 10) == data[-3:]
    assert reader.read(100, 50) == data[100:150]
    reader.close()


def test_single_pread_is_capped(image, monkeypatch):
    path, data = image
    monkeypatch.setattr(rawio, "MAX_PREAD", 4096)
    reader = rawio.RawReader(str(path), cache_chunks=0)
    real = reader._pread
    sizes = []

    def spy(offset, size):
        sizes.append(size)
        return real(offset, size)

    monkeypatch.setattr(reader, "_pread", spy)
    assert reader.read(100, 20000) == data[100:20100]
    assert max(sizes) == 4096 and len(sizes) == 5
    reader.close()
