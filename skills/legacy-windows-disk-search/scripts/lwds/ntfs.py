"""Read-only NTFS reader: boot sector, MFT records, attributes, paths and data extraction.

Works on any object with ``read(offset, size) -> bytes`` and ``size`` (``lwds.volume.Volume``),
or on a raw $MFT dump file (inventory only). Nothing here ever opens a source for writing.
"""
from __future__ import annotations

import functools
import io
import os
import struct
import tempfile
from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import (Callable, Dict, Iterable, Iterator, List, Optional, Protocol, Sequence, Tuple,
                    TypeVar)

from lwds import tsv

__all__ = [
    "INVENTORY_COLUMNS",
    "Attribute",
    "BootSector",
    "FileInfo",
    "InventoryStats",
    "MftDump",
    "NotSupported",
    "NtfsError",
    "NtfsReader",
    "Readable",
    "RecordCounts",
    "RunMap",
    "apply_fixups",
    "decode_runlist",
    "filetime_str",
    "filetime_unix",
    "iter_attributes",
    "iter_inventory",
    "lznt1_decompress",
    "parse_attribute_list",
    "parse_boot",
    "scan_record",
    "write_inventory",
]

FIXUP_STRIDE = 512  # NTFS protects every 512-byte block, whatever the sector size
ROOT_REF = 5
REF_MASK = (1 << 48) - 1
AT_STANDARD_INFORMATION = 0x10
AT_ATTRIBUTE_LIST = 0x20
AT_FILE_NAME = 0x30
AT_DATA = 0x80
AT_INDEX_ROOT = 0x90
AT_INDEX_ALLOCATION = 0xA0
AT_BITMAP = 0xB0
AT_END = 0xFFFFFFFF
REC_IN_USE = 0x01
REC_DIRECTORY = 0x02
ATTR_COMPRESSED = 0x0001
ATTR_ENCRYPTED = 0x4000
ATTR_SPARSE = 0x8000
FILE_ATTRIBUTE_ENCRYPTED = 0x4000
LZNT1_CHUNK = 4096
STANDARD_COMP_UNIT = 4  # 16-cluster compression units: the only size Windows writes
MAX_ATTR_LIST = 1 << 20  # sanity limit: real attribute lists are far smaller
MIN_RECORD, MAX_RECORD = 512, 65536
# FILE_NAME namespace -> preference rank (lower wins): Win32 / Win32+DOS, then POSIX, then DOS
NS_RANK = {1: 0, 3: 0, 0: 1, 2: 2}
INVENTORY_COLUMNS = ("state", "kind", "size", "mtime_utc", "ctime_utc", "ref", "path")

_EPOCH = datetime(1601, 1, 1)
_UNIX_EPOCH_FT = 116444736000000000
_U16 = struct.Struct("<H")
_U32 = struct.Struct("<I")
_U64 = struct.Struct("<Q")
_TWO_U32 = struct.Struct("<II")
_TWO_U64 = struct.Struct("<QQ")
_RES_VALUE = struct.Struct("<IH")
_REC_HDR = struct.Struct("<HHQHHHHII")  # usa ofs/cnt, lsn, seq, links, attr ofs, flags, used, alloc

Run = Tuple[int, Optional[int], int]  # (vcn, lcn or None when sparse, length in clusters)
# Exceptions that malformed on-disk values raise inside the parsers; reported as NtfsError
_MALFORMED = (struct.error, IndexError, OverflowError, MemoryError, ValueError)
_T = TypeVar("_T")


class Readable(Protocol):
    """Minimal read-only volume interface."""

    size: int

    def read(self, offset: int, size: int) -> bytes:
        """Return size bytes starting at offset."""


class NtfsError(Exception):
    """Malformed or unreadable NTFS structure."""


class NotSupported(NtfsError):
    """A valid NTFS feature this reader does not handle (for example EFS encryption)."""


@dataclass(frozen=True)
class BootSector:
    """Geometry from the NTFS boot sector."""

    bytes_per_sector: int
    sectors_per_cluster: int
    cluster_size: int
    total_sectors: int
    mft_lcn: int
    mftmirr_lcn: int
    record_size: int
    index_block_size: int
    serial: int


@dataclass
class Attribute:
    """One parsed attribute of an MFT record."""

    type: int
    name: str
    flags: int
    resident: bool
    attr_id: int
    value: bytes = b""
    start_vcn: int = 0
    last_vcn: int = -1
    runs: List[Tuple[Optional[int], int]] = field(default_factory=list)
    alloc_size: int = 0
    data_size: int = 0
    init_size: int = 0
    comp_unit: int = 0

    @property
    def size(self) -> int:
        """Logical size of the attribute value."""
        return len(self.value) if self.resident else self.data_size


@dataclass(frozen=True)
class AttrListEntry:
    """One entry of an $ATTRIBUTE_LIST."""

    type: int
    name: str
    start_vcn: int
    ref: int
    seq: int
    attr_id: int


@dataclass
class FileInfo:
    """Merged metadata of one file record (base plus extension records)."""

    ref: int
    seq: int
    in_use: bool
    is_dir: bool
    name: str
    parent_ref: int
    parent_seq: int
    size: int
    mtime: int
    ctime: int
    si_flags: int
    attributes: List[Attribute]
    names: List[Tuple[int, int, str]]
    attr_list: List[AttrListEntry] = field(default_factory=list)
    missing_ext: List[int] = field(default_factory=list)

    def pieces(self, atype: int = AT_DATA, name: str = "") -> List[Attribute]:
        """Return the attribute pieces of one stream ordered by starting VCN."""
        found = [a for a in self.attributes if a.type == atype and a.name == name]
        return sorted(found, key=lambda a: a.start_vcn)

    @property
    def encrypted(self) -> bool:
        """True when the file is EFS encrypted."""
        data = self.pieces()
        return bool(self.si_flags & FILE_ATTRIBUTE_ENCRYPTED) or bool(
            data and data[0].flags & ATTR_ENCRYPTED)


@dataclass
class RecordCounts:
    """Problems met while streaming MFT records (filled by iter_records)."""

    unreadable: List[int] = field(default_factory=list)  # refs zero-filled after read errors
    not_file: int = 0  # non-empty records without FILE signature (BAAD or garbage)
    torn: int = 0  # records whose update sequence matched only some sectors


@dataclass
class InventoryStats:
    """Counters filled while an inventory is produced."""

    records: int = 0
    live: int = 0
    deleted: int = 0
    dirs: int = 0
    files: int = 0
    orphans: int = 0
    bad: int = 0


# ---------------------------------------------------------------- low-level parsing

def parse_boot(data: bytes) -> BootSector:
    """Parse an NTFS boot sector.

    Raises:
        NtfsError: if the OEM id is not NTFS or the geometry is implausible.
    """
    if len(data) < 512 or data[3:11] != b"NTFS    ":
        raise NtfsError("not an NTFS boot sector (OEM id is not 'NTFS    ')")
    bps = _U16.unpack_from(data, 0x0B)[0]
    spc_raw = data[0x0D]
    spc = 1 << (256 - spc_raw) if spc_raw > 0x80 else spc_raw
    if bps < 256 or bps & (bps - 1) or spc == 0:
        raise NtfsError(f"implausible geometry: {bps} bytes/sector, {spc} sectors/cluster")
    cluster = bps * spc
    total, mft, mirr = struct.unpack_from("<QQQ", data, 0x28)

    def unit(raw: int) -> int:
        # positive: clusters per unit; negative: 2**-n bytes
        value = raw - 256 if raw > 127 else raw
        return 1 << -value if value < 0 else value * cluster

    record, index = unit(data[0x40]), unit(data[0x44])
    for what, size in (("MFT record", record), ("index block", index)):
        if not _plausible_block(size):
            raise NtfsError(f"implausible {what} size {size} (boot byte damaged?)")
    return BootSector(bps, spc, cluster, total, mft, mirr, record, index,
                      _U64.unpack_from(data, 0x48)[0])


def _plausible_block(size: int) -> bool:
    """True for a power of two between 512 and 64 KiB (record and index block sizes)."""
    return MIN_RECORD <= size <= MAX_RECORD and not size & (size - 1)


def _fixup_tails(rec: bytes) -> int:
    """Return how many sector tails the update sequence array of a record protects."""
    usa_ofs, usa_cnt = struct.unpack_from("<HH", rec, 4)
    if usa_cnt < 2 or usa_ofs + 2 * usa_cnt > len(rec):
        return 0
    return min(usa_cnt - 1, len(rec) // FIXUP_STRIDE)


def apply_fixups(rec: bytearray) -> int:
    """Apply the update sequence array in place, tolerantly.

    Only sector tails that still hold the USN are replaced, so records that are already
    fixed up (ntfscat dumps) pass unchanged. Returns how many sector tails did not hold it.
    """
    usa_ofs, usa_cnt = struct.unpack_from("<HH", rec, 4)
    if usa_cnt < 2 or usa_ofs + 2 * usa_cnt > len(rec):
        return 0
    usn = rec[usa_ofs:usa_ofs + 2]
    missed = 0
    for i in range(1, usa_cnt):
        end = i * FIXUP_STRIDE
        if end > len(rec):
            break
        if rec[end - 2:end] == usn:
            rec[end - 2:end] = rec[usa_ofs + 2 * i:usa_ofs + 2 * i + 2]
        else:
            missed += 1
    return missed


def decode_runlist(data: bytes, pos: int = 0, end: Optional[int] = None
                   ) -> List[Tuple[Optional[int], int]]:
    """Decode a mapping-pairs runlist into (lcn or None for sparse, length) tuples.

    Raises:
        NtfsError: on truncated pairs or a negative absolute LCN.
    """
    end = len(data) if end is None else end
    runs: List[Tuple[Optional[int], int]] = []
    lcn = 0
    while pos < end:
        head = data[pos]
        if head == 0:
            break
        len_size, off_size = head & 0x0F, head >> 4
        pos += 1
        if len_size == 0 or pos + len_size + off_size > end:
            raise NtfsError("truncated runlist")
        length = int.from_bytes(data[pos:pos + len_size], "little")
        pos += len_size
        if off_size:
            lcn += int.from_bytes(data[pos:pos + off_size], "little", signed=True)
            pos += off_size
            if lcn < 0:
                raise NtfsError("runlist points before the start of the volume")
            runs.append((lcn, length))
        else:
            runs.append((None, length))
    return runs


def iter_attributes(rec: bytes) -> Iterator[Attribute]:
    """Yield every attribute of a fixed-up MFT record."""
    attr_ofs, _flags, used = _REC_HDR.unpack_from(rec, 4)[5:8]
    end = used if 0 < used <= len(rec) else len(rec)
    pos = attr_ofs
    while pos + 16 <= end:
        atype, alen = _TWO_U32.unpack_from(rec, pos)
        if atype == AT_END or alen < 16 or pos + alen > end:
            break
        nonres, nlen = rec[pos + 8], rec[pos + 9]
        noff, aflags, aid = struct.unpack_from("<HHH", rec, pos + 10)
        name = bytes(rec[pos + noff:pos + noff + 2 * nlen]).decode("utf-16le", "replace")
        if not nonres:
            vlen, voff = _RES_VALUE.unpack_from(rec, pos + 0x10)
            yield Attribute(atype, name, aflags, True, aid, bytes(rec[pos + voff:pos + voff + vlen]))
        elif alen >= 0x40:
            svcn, lvcn = struct.unpack_from("<qq", rec, pos + 0x10)
            roff, cu = struct.unpack_from("<HH", rec, pos + 0x20)
            alloc, dsize, isize = struct.unpack_from("<QQQ", rec, pos + 0x28)
            runs = decode_runlist(rec, pos + roff, pos + alen)
            yield Attribute(atype, name, aflags, False, aid, b"", svcn, lvcn, runs, alloc, dsize,
                            isize, cu)
        pos += alen


def parse_attribute_list(value: bytes) -> List[AttrListEntry]:
    """Parse the value of an $ATTRIBUTE_LIST attribute."""
    out: List[AttrListEntry] = []
    pos = 0
    while pos + 0x1A <= len(value):
        atype, elen, nlen, noff = struct.unpack_from("<IHBB", value, pos)
        if elen < 0x1A:
            break
        svcn, ref = _TWO_U64.unpack_from(value, pos + 8)
        aid = _U16.unpack_from(value, pos + 0x18)[0]
        name = value[pos + noff:pos + noff + 2 * nlen].decode("utf-16le", "replace")
        out.append(AttrListEntry(atype, name, svcn, ref & REF_MASK, ref >> 48, aid))
        pos += elen
    return out


def _file_name(value: bytes) -> Tuple[int, int, int, str, int, int]:
    """Return (namespace, parent_ref, parent_seq, name, ctime, mtime) of a FILE_NAME value."""
    pref = _U64.unpack_from(value, 0)[0]
    ctime, mtime = _TWO_U64.unpack_from(value, 8)
    nlen, ns = value[0x40], value[0x41]
    name = value[0x42:0x42 + 2 * nlen].decode("utf-16le", "replace")
    return ns, pref & REF_MASK, pref >> 48, name, ctime, mtime


def scan_record(rec: bytes) -> Optional[tuple]:
    """Fast inventory parse of one fixed-up record.

    Returns (seq, flags, base_ref, name, parent, parent_seq, size, mtime, ctime, has_alist,
    rank) or None when the record has no FILE header. name is None without a FILE_NAME;
    size is -1 when no unnamed $DATA starting at VCN 0 is present.
    """
    if rec[:4] != b"FILE":
        return None
    seq, _links, pos, flags, used = _REC_HDR.unpack_from(rec, 4)[3:8]
    base = _U64.unpack_from(rec, 0x20)[0] & REF_MASK
    end = used if 0 < used <= len(rec) else len(rec)
    name = None
    rank = 9
    parent = pseq = mtime = ctime = fn_m = fn_c = 0
    size = -1
    alist = False
    unpack2, res = _TWO_U32.unpack_from, _RES_VALUE.unpack_from
    while pos + 16 <= end:
        atype, alen = unpack2(rec, pos)
        if atype == AT_END or alen < 16 or pos + alen > end:
            break
        nonres = rec[pos + 8]
        if atype == AT_STANDARD_INFORMATION and not nonres:
            vlen, voff = res(rec, pos + 0x10)
            if vlen >= 0x20 and voff + 0x10 <= alen:
                ctime, mtime = _TWO_U64.unpack_from(rec, pos + voff)
        elif atype == AT_FILE_NAME and not nonres:
            vlen, voff = res(rec, pos + 0x10)
            c = pos + voff
            if vlen >= 0x42 and voff + vlen <= alen:
                r = NS_RANK.get(rec[c + 0x41], 3)
                if r < rank:
                    rank = r
                    pref = _U64.unpack_from(rec, c)[0]
                    parent, pseq = pref & REF_MASK, pref >> 48
                    name = bytes(rec[c + 0x42:c + 0x42 + 2 * rec[c + 0x40]]).decode(
                        "utf-16le", "replace")
                    fn_c, fn_m = _TWO_U64.unpack_from(rec, c + 8)
        elif atype == AT_DATA and rec[pos + 9] == 0:
            if not nonres:
                size = res(rec, pos + 0x10)[0]
            elif alen >= 0x38 and _U64.unpack_from(rec, pos + 0x10)[0] == 0:
                size = _U64.unpack_from(rec, pos + 0x30)[0]
        elif atype == AT_ATTRIBUTE_LIST:
            alist = True
        pos += alen
    if not mtime and not ctime:
        mtime, ctime = fn_m, fn_c
    return seq, flags, base, name, parent, pseq, size, mtime, ctime, alist, rank


def _lznt1_chunk(src: bytes, out: bytearray) -> None:
    """Decompress one LZNT1 chunk body, appending to out."""
    start = len(out)
    i, n = 0, len(src)
    while i < n:
        flags = src[i]
        i += 1
        for bit in range(8):
            if i >= n:
                break
            if not (flags >> bit) & 1:
                out.append(src[i])
                i += 1
                continue
            if i + 1 >= n:
                raise NtfsError("LZNT1: truncated back-reference")
            token = src[i] | src[i + 1] << 8
            i += 2
            pos = len(out) - start
            shift = 0
            probe = pos - 1
            while probe >= 0x10:  # displacement grows with the position in the chunk
                probe >>= 1
                shift += 1
            back = (token >> (12 - shift)) + 1
            length = (token & (0xFFF >> shift)) + 3
            if back > pos:
                raise NtfsError("LZNT1: back-reference before chunk start")
            src_at = len(out) - back
            if back >= length:
                out += out[src_at:src_at + length]
            else:
                for k in range(length):  # overlapping copy, byte by byte
                    out.append(out[src_at + k])


def lznt1_decompress(data: bytes, limit: Optional[int] = None) -> bytes:
    """Decompress an LZNT1 buffer (a series of chunks, each 4 KiB when uncompressed).

    Chunks that decompress short are zero-padded to 4 KiB except the last one, as NTFS does.
    Stops once limit bytes are produced (slack after a compression unit is never parsed).
    """
    out = bytearray()
    pos = 0
    while pos + 2 <= len(data) and (limit is None or len(out) < limit):
        head = data[pos] | data[pos + 1] << 8
        if head == 0:
            break
        body = data[pos + 2:pos + 3 + (head & 0xFFF)]
        pos += 3 + (head & 0xFFF)
        mark = len(out)
        if head & 0x8000:
            _lznt1_chunk(body, out)
        else:
            out += body
        if pos + 2 <= len(data) and len(out) - mark < LZNT1_CHUNK and data[pos:pos + 2] != b"\0\0":
            out += bytes(LZNT1_CHUNK - (len(out) - mark))
    return bytes(out)


def filetime_str(value: int) -> str:
    """Format a FILETIME as 'YYYY-MM-DD HH:MM:SS' UTC; empty when zero or out of range."""
    if value <= 0:
        return ""
    try:
        return str(_EPOCH + timedelta(microseconds=value // 10))[:19]
    except (OverflowError, ValueError):
        return ""


def filetime_unix(value: int) -> Optional[float]:
    """Convert a FILETIME to Unix seconds, or None when zero or out of range."""
    if value <= 0:
        return None
    seconds = (value - _UNIX_EPOCH_FT) / 10_000_000
    try:
        datetime.fromtimestamp(seconds, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    return seconds


# ---------------------------------------------------------------- runs and readers

class RunMap:
    """Maps byte ranges of a non-resident stream to volume byte offsets."""

    __slots__ = ("cluster_size", "runs", "starts")

    def __init__(self, runs: Sequence[Run], cluster_size: int) -> None:
        self.runs = sorted(runs)
        self.starts = [r[0] for r in self.runs]
        self.cluster_size = cluster_size

    @classmethod
    def from_pieces(cls, pieces: Iterable[Attribute], cluster_size: int) -> RunMap:
        """Build a map from attribute pieces, each starting at its own start VCN."""
        runs: List[Run] = []
        for piece in pieces:
            vcn = piece.start_vcn
            for lcn, length in piece.runs:
                runs.append((vcn, lcn, length))
                vcn += length
        return cls(runs, cluster_size)

    def segments(self, offset: int, length: int) -> Iterator[Tuple[int, Optional[int], int]]:
        """Yield (offset within the range, volume byte offset or None for holes, byte count)."""
        cs = self.cluster_size
        pos, end = offset, offset + length
        i = bisect_right(self.starts, pos // cs) - 1
        while pos < end:
            if 0 <= i < len(self.runs):
                vcn, lcn, count = self.runs[i]
                run_end = (vcn + count) * cs
                if pos < run_end:
                    n = min(run_end, end) - pos
                    src = None if lcn is None else lcn * cs + pos - vcn * cs
                    yield pos - offset, src, n
                    pos += n
                    i += 1
                    continue
            nxt = self.starts[i + 1] * cs if i + 1 < len(self.runs) else end
            if pos < nxt:  # gap not described by any run: reads as zeros
                n = min(nxt, end) - pos
                yield pos - offset, None, n
                pos += n
            i += 1

    def allocated(self, offset: int, length: int) -> int:
        """Return how many bytes of the range are backed by clusters."""
        return sum(n for _, src, n in self.segments(offset, length) if src is not None)


def _records_in_buffer(buf: bytes, first_ref: int, rsize: int, counts: RecordCounts
                       ) -> Iterator[Tuple[int, bytearray]]:
    """Yield (ref, fixed-up record) for every FILE record in a buffer of whole records.

    Non-empty records without the FILE signature and torn records are counted in counts.
    """
    for off in range(0, len(buf) - rsize + 1, rsize):
        sig = buf[off:off + 4]
        if sig != b"FILE":
            if sig != b"\0\0\0\0":
                counts.not_file += 1
            continue
        rec = bytearray(buf[off:off + rsize])
        missed = apply_fixups(rec)
        if 0 < missed < _fixup_tails(rec):  # all tails missing = already fixed-up dump
            counts.torn += 1
        yield first_ref + off // rsize, rec


class MftDump:
    """A raw $MFT dump file (fixed up or not) read as a stream of records."""

    def __init__(self, path: str, record_size: int = 0) -> None:
        self.path = path
        if not record_size:
            with open(path, "rb") as fh:
                head = fh.read(0x20)
            record_size = _U32.unpack_from(head, 0x1C)[0] if head[:4] == b"FILE" else 1024
            if record_size < 256 or record_size & (record_size - 1):
                record_size = 1024
        self.record_size = record_size
        self.record_count = os.path.getsize(path) // record_size
        self.counts = RecordCounts()

    def iter_records(self, chunk_size: int = 4 << 20) -> Iterator[Tuple[int, bytearray]]:
        """Yield (ref, fixed-up record) in file order; problems go to self.counts."""
        step = max(self.record_size, chunk_size - chunk_size % self.record_size)
        ref = 0
        self.counts = RecordCounts()
        with open(self.path, "rb") as fh:
            while True:
                buf = fh.read(step)
                if not buf:
                    return
                yield from _records_in_buffer(buf, ref, self.record_size, self.counts)
                ref += len(buf) // self.record_size


def _malformed_error(where: str, exc: BaseException) -> NtfsError:
    """Return the NtfsError reported for a parser exception caused by damaged bytes."""
    return NtfsError(f"malformed NTFS structure in {where}: {type(exc).__name__}: {exc}")


def _guarded(func: Callable[..., _T]) -> Callable[..., _T]:
    """Decorator: exceptions raised by malformed on-disk values become NtfsError."""
    @functools.wraps(func)
    def wrapper(*args: object, **kwargs: object) -> _T:
        try:
            return func(*args, **kwargs)
        except _MALFORMED as exc:
            raise _malformed_error(func.__name__, exc) from exc
    return wrapper


def _guarded_iter(func: Callable[..., Iterator[_T]]) -> Callable[..., Iterator[_T]]:
    """Generator version of _guarded."""
    @functools.wraps(func)
    def wrapper(*args: object, **kwargs: object) -> Iterator[_T]:
        try:
            yield from func(*args, **kwargs)
        except _MALFORMED as exc:
            raise _malformed_error(func.__name__, exc) from exc
    return wrapper


class NtfsReader:
    """Random and streaming access to an NTFS volume.

    Attributes:
        counts: problems met by the last iter_records / iter_raw_mft pass.
        mft_from_mirror: non-empty when record 0 was unusable and $MFTMirr was used.
    """

    def __init__(self, volume: Readable) -> None:
        self.volume = volume
        self.boot = parse_boot(self._read_abs(0, 512))
        self.cluster_size = self.boot.cluster_size
        self.record_size = self.boot.record_size
        # bound for sizes found on disk; the boot sector's own size covers truncated images
        boot_bytes = (self.boot.total_sectors + 1) * self.boot.bytes_per_sector
        self.volume_bytes = max(getattr(volume, "size", 0) or 0, boot_bytes)
        self.counts = RecordCounts()
        self.mft_from_mirror = ""
        self._mft_map, self.mft_size, self.mft_init = self._load_mft()
        self.record_count = self.mft_size // self.record_size

    # -- raw access
    def _read_abs(self, offset: int, size: int) -> bytes:
        try:
            data = self.volume.read(offset, size)
        except OSError as exc:
            raise NtfsError(f"read error at byte {offset} ({size} bytes): {exc}") from exc
        if len(data) != size:
            raise NtfsError(f"short read at byte {offset}: wanted {size}, got {len(data)}"
                            " (bad sectors, or a run beyond the end of the volume)")
        return data

    def read_mapped(self, runmap: RunMap, offset: int, length: int,
                    valid_end: Optional[int] = None) -> bytearray:
        """Read a byte range of a non-resident stream; holes and bytes past valid_end are zeros."""
        out = bytearray(length)
        for dst, src, n in runmap.segments(offset, length):
            if src is None:
                continue
            if valid_end is not None:
                n = min(n, max(0, valid_end - offset - dst))
            if n:
                out[dst:dst + n] = self._read_abs(src, n)
        return out

    def _load_mft(self) -> Tuple[RunMap, int, int]:
        """Load the $MFT map from record 0, falling back to the $MFTMirr copy of record 0."""
        try:
            return self._load_mft_at(self.boot.mft_lcn)
        except NtfsError as exc:
            primary = exc
        mirror = self.boot.mftmirr_lcn
        if mirror and mirror != self.boot.mft_lcn:
            try:
                result = self._load_mft_at(mirror)
            except NtfsError:
                pass
            else:
                self.mft_from_mirror = f"$MFT record 0 unusable ({primary}); used its $MFTMirr copy"
                return result
        raise primary

    @_guarded
    def _load_mft_at(self, lcn: int) -> Tuple[RunMap, int, int]:
        """Locate every piece of the $MFT data stream from a copy of record 0 at lcn."""
        rs, cs = self.record_size, self.cluster_size
        rec0 = bytearray(self._read_abs(lcn * cs, rs))
        if rec0[:4] != b"FILE":
            raise NtfsError("MFT record 0 has no FILE signature")
        apply_fixups(rec0)
        attrs = list(iter_attributes(rec0))
        pieces = [a for a in attrs if a.type == AT_DATA and not a.name and not a.resident]
        alist = next((a for a in attrs if a.type == AT_ATTRIBUTE_LIST), None)
        if alist is not None:
            value = self.read_attribute(alist, 0)
            pending = sorted({e.ref for e in parse_attribute_list(value)
                              if e.type == AT_DATA and not e.name and e.ref != 0})
            while pending:
                runmap = RunMap.from_pieces(pieces, cs)
                ready = [r for r in pending if runmap.allocated(r * rs, rs) == rs]
                if not ready:
                    raise NtfsError(f"$MFT extension records unreachable: {pending}")
                for ref in ready:
                    rec = self.read_mapped(runmap, ref * rs, rs)
                    if rec[:4] != b"FILE" or _U64.unpack_from(rec, 0x20)[0] & REF_MASK != 0:
                        raise NtfsError(f"$MFT extension record {ref} is not an extension of $MFT")
                    apply_fixups(rec)
                    pieces += [a for a in iter_attributes(rec)
                               if a.type == AT_DATA and not a.name and not a.resident]
                    pending.remove(ref)
        pieces.sort(key=lambda a: a.start_vcn)
        if not pieces or pieces[0].start_vcn != 0:
            raise NtfsError("MFT record 0 has no non-resident $DATA")
        first = pieces[0]
        if first.data_size < rs:
            raise NtfsError(f"$MFT data size {first.data_size} is smaller than one record")
        self._check_metadata(0, pieces, "$MFT $DATA", self.volume_bytes)
        if first.runs[0][0] != self.boot.mft_lcn:
            raise NtfsError("$MFT runlist does not start at the MFT cluster of the boot sector")
        return RunMap.from_pieces(pieces, cs), first.data_size, min(first.init_size,
                                                                    first.data_size)

    def iter_raw_mft(self, chunk_size: int = 4 << 20) -> Iterator[bytes]:
        """Yield the $MFT stream as raw bytes (no fixups applied), in chunks of whole records.

        A chunk that cannot be read is retried record by record; records that still fail are
        zero-filled and listed in self.counts.unreadable (counters reset on each call).
        """
        self.counts = RecordCounts()
        step = max(self.record_size, chunk_size - chunk_size % self.record_size)
        for off in range(0, self.mft_size, step):
            n = min(step, self.mft_size - off)
            try:
                buf = bytes(self.read_mapped(self._mft_map, off, n, self.mft_init))
            except NtfsError:
                buf = self._salvage_mft(off, n)
            yield buf

    def _salvage_mft(self, offset: int, length: int) -> bytes:
        """Read a damaged $MFT range record by record, zero-filling unreadable records."""
        rs = self.record_size
        out = bytearray(length)
        for pos in range(0, length, rs):
            size = min(rs, length - pos)
            try:
                out[pos:pos + size] = self.read_mapped(self._mft_map, offset + pos, size,
                                                       self.mft_init)
            except NtfsError:
                self.counts.unreadable.append((offset + pos) // rs)
        return bytes(out)

    def iter_records(self, chunk_size: int = 4 << 20) -> Iterator[Tuple[int, bytearray]]:
        """Yield (ref, fixed-up record) for every FILE record, streaming; see self.counts."""
        ref = 0
        for buf in self.iter_raw_mft(chunk_size):
            yield from _records_in_buffer(buf, ref, self.record_size, self.counts)
            ref += len(buf) // self.record_size

    def read_record(self, ref: int) -> bytearray:
        """Return one fixed-up MFT record.

        Raises:
            NtfsError: if the record is outside the MFT, unreadable or has no FILE signature.
        """
        if ref < 0 or ref >= self.record_count:
            raise NtfsError(f"record {ref} is outside the MFT (0..{self.record_count - 1})")
        rec = self.read_mapped(self._mft_map, ref * self.record_size, self.record_size,
                               self.mft_init)
        if rec[:4] != b"FILE":
            raise NtfsError(f"record {ref} has no FILE signature")
        apply_fixups(rec)
        return rec

    # -- file metadata
    def file_info(self, ref: int) -> FileInfo:
        """Parse a base record and merge attributes held in its extension records.

        Raises:
            NtfsError: when the base record is missing or malformed.
        """
        rec = self.read_record(ref)
        try:
            return self._file_info(ref, rec)
        except _MALFORMED as exc:
            raise NtfsError(f"record {ref} is malformed: {exc}") from exc

    def _file_info(self, ref: int, rec: bytearray) -> FileInfo:
        seq, _links, _ofs, flags = _REC_HDR.unpack_from(rec, 4)[3:7]
        attrs = list(iter_attributes(rec))
        alist = next((a for a in attrs if a.type == AT_ATTRIBUTE_LIST), None)
        entries: List[AttrListEntry] = []
        missing: List[int] = []
        if alist is not None:
            entries = parse_attribute_list(self.read_attribute(alist, ref))
            for ext in sorted({e.ref for e in entries if e.ref != ref}):
                try:
                    erec = self.read_record(ext)
                except NtfsError:
                    missing.append(ext)
                    continue
                if _U64.unpack_from(erec, 0x20)[0] & REF_MASK != ref:
                    missing.append(ext)  # record reused by another file
                    continue
                attrs += iter_attributes(erec)
        info = _build_info(ref, seq, flags, attrs)
        info.attr_list, info.missing_ext = entries, missing
        return info

    def read_attribute(self, attr: Attribute, ref: int = -1, cap: int = MAX_ATTR_LIST) -> bytes:
        """Return the whole value of one small metadata attribute piece (attribute list, bitmap).

        Raises:
            NtfsError: when a non-resident value is larger than cap, sparse, outside the
                volume or not fully mapped by its runlist.
        """
        if attr.resident:
            return attr.value
        self._check_metadata(ref, [attr], f"attribute 0x{attr.type:X}", cap)
        runmap = RunMap.from_pieces([attr], self.cluster_size)
        return bytes(self.read_mapped(runmap, 0, attr.data_size, attr.init_size))

    @_guarded_iter
    def iter_data(self, info: FileInfo, stream: str = "", chunk_size: int = 1 << 20
                  ) -> Iterator[bytes]:
        """Yield the content of a data stream in chunks.

        Raises:
            NotSupported: for EFS encrypted files or a non-standard compression unit.
            NtfsError: when the stream does not exist, is malformed or unreadable.
        """
        lost = sorted({e.ref for e in info.attr_list if e.type == AT_DATA and e.name == stream
                       and e.ref in info.missing_ext})
        if lost:
            raise NtfsError(f"record {info.ref}: $DATA pieces live in unreadable or reused "
                            f"extension records {lost}")
        pieces = info.pieces(AT_DATA, stream)
        if not pieces:
            if info.is_dir or stream:
                raise NtfsError(f"record {info.ref} has no $DATA stream {stream!r}")
            return
        if info.encrypted:
            raise NotSupported(f"record {info.ref} is EFS encrypted: content cannot be decrypted")
        first = pieces[0]
        if first.resident:
            yield first.value
            return
        self._check_pieces(info.ref, pieces)
        runmap = RunMap.from_pieces(pieces, self.cluster_size)
        if first.flags & ATTR_COMPRESSED and first.comp_unit:
            if first.comp_unit != STANDARD_COMP_UNIT:
                raise NotSupported(f"record {info.ref}: compression unit of 2**{first.comp_unit}"
                                   " clusters (Windows only writes 16-cluster units)")
            yield from self._iter_compressed(runmap, first)
            return
        size, valid = first.data_size, first.init_size
        for off in range(0, size, chunk_size):
            yield bytes(self.read_mapped(runmap, off, min(chunk_size, size - off), valid))

    def _check_pieces(self, ref: int, pieces: List[Attribute], what: str = "$DATA") -> None:
        """Raise NtfsError unless the pieces describe the stream from VCN 0 without gaps.

        Also rejects a stream larger than the volume (a damaged size field).
        """
        expected = 0
        for piece in pieces:
            if piece.start_vcn != expected:
                raise NtfsError(f"record {ref}: {what} runlist has a gap at VCN {expected}")
            expected += sum(n for _, n in piece.runs)
        size = pieces[0].data_size
        if expected * self.cluster_size < size:
            raise NtfsError(f"record {ref}: {what} runlist ends before the data size")
        if size > self.volume_bytes:
            raise NtfsError(f"record {ref}: {what} size {size} exceeds the volume size "
                            f"{self.volume_bytes} (damaged record?)")

    def _check_metadata(self, ref: int, pieces: List[Attribute], what: str, cap: int) -> None:
        """Like _check_pieces, plus: size within cap, no sparse runs, every run inside the volume."""
        self._check_pieces(ref, pieces, what)
        if pieces[0].data_size > cap:
            raise NtfsError(f"record {ref}: {what} of {pieces[0].data_size} bytes is over the "
                            f"{cap}-byte sanity limit (damaged record?)")
        clusters = self.volume_bytes // self.cluster_size
        for piece in pieces:
            for lcn, n in piece.runs:
                if lcn is None or lcn + n > clusters:
                    raise NtfsError(f"record {ref}: {what} runlist is sparse or points outside "
                                    "the volume")

    def _iter_compressed(self, runmap: RunMap, first: Attribute) -> Iterator[bytes]:
        """Yield an LZNT1 compressed stream one compression unit at a time."""
        unit = self.cluster_size << first.comp_unit
        size, valid = first.data_size, first.init_size
        for off in range(0, size, unit):
            segs = list(runmap.segments(off, unit))
            allocated = sum(n for _, src, n in segs if src is not None)
            if allocated == 0:
                data = bytes(unit)
            elif allocated >= unit:
                data = bytes(self.read_mapped(runmap, off, unit))
            else:
                packed = b"".join(self._read_abs(src, n) for _, src, n in segs if src is not None)
                data = lznt1_decompress(packed, unit)[:unit]
                data += bytes(unit - len(data))
            n = min(unit, size - off)
            keep = max(0, min(n, valid - off))
            yield data[:keep] + bytes(n - keep)

    def read_data(self, info: FileInfo, stream: str = "") -> bytes:
        """Return the whole content of a data stream (use iter_data for big files)."""
        return b"".join(self.iter_data(info, stream))

    # -- paths
    @_guarded
    def path_of(self, ref: int) -> str:
        """Return the full path of a record, using the inventory's orphan convention."""
        info = self.file_info(ref)
        if ref == ROOT_REF:
            return "/"
        parts = [info.name]
        seen = {ref}
        parent, pseq = info.parent_ref, info.parent_seq
        while parent != ROOT_REF:
            try:
                pinfo = self.file_info(parent) if parent not in seen else None
            except NtfsError:
                pinfo = None
            if pinfo is None or not _parent_valid(pinfo.seq, pinfo.in_use, pinfo.is_dir, pseq):
                return f"/$Orphan/{parent}/" + "/".join(reversed(parts))
            seen.add(parent)
            parts.append(pinfo.name)
            parent, pseq = pinfo.parent_ref, pinfo.parent_seq
        return "/" + "/".join(reversed(parts))

    def list_dir(self, ref: int, errors: Optional[List[str]] = None) -> List[Tuple[int, int, str]]:
        """Return (child ref, child seq, name) from a directory's $I30 index, all namespaces."""
        return [(child, seq, name) for child, seq, name, _ns in self.list_index(ref, errors)]

    @_guarded
    def list_index(self, ref: int, errors: Optional[List[str]] = None
                   ) -> List[Tuple[int, int, str, int]]:
        """Return (child ref, child seq, name, namespace) for every $I30 index entry.

        INDX blocks marked free in the $I30 $BITMAP are skipped. An unreadable block raises
        NtfsError, or is described in errors (and skipped) when a list is given.
        """
        info = self.file_info(ref)
        root = info.pieces(AT_INDEX_ROOT, "$I30")
        if not root:
            return []
        value = root[0].value
        out = _index_entries(value, 0x10)
        alloc = info.pieces(AT_INDEX_ALLOCATION, "$I30")
        if not alloc:
            return out
        block = _U32.unpack_from(value, 8)[0]
        if not _plausible_block(block):
            raise NtfsError(f"record {ref}: implausible index block size {block}")
        cs = self.cluster_size
        runmap = RunMap.from_pieces(alloc, cs)
        real = [(vcn, n) for vcn, lcn, n in runmap.runs if lcn is not None]
        if sum(n for _vcn, n in real) * cs > self.volume_bytes:
            raise NtfsError(f"record {ref}: $I30 index allocation maps more than the volume")
        bitmap = self._index_bitmap(info)
        size, valid = alloc[0].data_size, alloc[0].init_size
        for vcn, n in real:  # only clusters that exist: a huge size field cannot spin forever
            for off in range(-(-vcn * cs // block) * block, min((vcn + n) * cs, size), block):
                bit = off // block
                if bit // 8 < len(bitmap) and not bitmap[bit // 8] >> (bit % 8) & 1:
                    continue  # freed block: its entries are stale
                try:
                    buf = self.read_mapped(runmap, off, block, valid)
                except NtfsError as exc:
                    if errors is None:
                        raise
                    errors.append(f"index block at byte {off} of directory {ref}: {exc}")
                    continue
                if buf[:4] == b"INDX":
                    apply_fixups(buf)
                    out += _index_entries(buf, 0x18)
        return out

    def _index_bitmap(self, info: FileInfo) -> bytes:
        """Return the $I30 $BITMAP value; empty (every block in use) when missing or unreadable."""
        pieces = info.pieces(AT_BITMAP, "$I30")
        if not pieces:
            return b""
        try:
            return self.read_attribute(pieces[0], info.ref)
        except NtfsError:
            return b""

    @_guarded
    def lookup(self, path: str) -> Optional[int]:
        """Resolve an absolute path through directory indexes (live files only).

        Exact name matches win over case-insensitive ones. Returns None when not found;
        unreadable index blocks are skipped (callers fall back to an MFT scan).
        """
        cur = ROOT_REF
        for comp in [c for c in path.split("/") if c]:
            entries = self.list_dir(cur, errors=[])
            hits = [e for e in entries if e[2] == comp] or [
                e for e in entries if e[2].casefold() == comp.casefold()]
            found = None
            for child, cseq, _name in hits:
                try:
                    cinfo = self.file_info(child)
                except NtfsError:
                    continue
                if cinfo.in_use and (cseq == 0 or cseq == cinfo.seq):
                    found = child
                    break
            if found is None:
                return None
            cur = found
        return cur


def _index_entries(buf: bytes, hdr: int) -> List[Tuple[int, int, str, int]]:
    """Return (ref, seq, name, namespace) for every keyed entry of an index node at hdr."""
    first, used = _TWO_U32.unpack_from(buf, hdr)
    pos, end = hdr + first, min(hdr + used, len(buf))
    out: List[Tuple[int, int, str, int]] = []
    while pos + 16 <= end:
        fref = _U64.unpack_from(buf, pos)[0]
        elen, klen = struct.unpack_from("<HH", buf, pos + 8)
        eflags = _U32.unpack_from(buf, pos + 12)[0]
        if eflags & 2 or elen < 16 or pos + elen > end:
            break
        if 0x42 <= klen <= elen - 16:  # the key must fit inside its own entry
            key = bytes(buf[pos + 16:pos + 16 + klen])
            ns, _parent, _pseq, name, _c, _m = _file_name(key)
            out.append((fref & REF_MASK, fref >> 48, name, ns))
        pos += elen
    return out


def _build_info(ref: int, seq: int, flags: int, attrs: List[Attribute]) -> FileInfo:
    """Assemble a FileInfo from the attributes of a base record and its extensions."""
    si = next((a.value for a in attrs if a.type == AT_STANDARD_INFORMATION
               and len(a.value) >= 0x24), b"")
    names = []
    best: Optional[Tuple[int, int, int, str, int, int]] = None
    for attr in attrs:
        if attr.type == AT_FILE_NAME and attr.resident and len(attr.value) >= 0x42:
            fn = _file_name(attr.value)
            names.append((fn[0], fn[1], fn[3]))
            if best is None or NS_RANK.get(fn[0], 3) < NS_RANK.get(best[0], 3):
                best = fn
    if si:
        ctime, mtime = _TWO_U64.unpack_from(si, 0)
        si_flags = _U32.unpack_from(si, 0x20)[0]
    else:
        ctime, mtime, si_flags = (best[4], best[5], 0) if best else (0, 0, 0)
    data = sorted((a for a in attrs if a.type == AT_DATA and not a.name), key=lambda a: a.start_vcn)
    size = data[0].size if data else 0
    _ns, parent, pseq, name, _c, _m = best if best else (0, 0, 0, "", 0, 0)
    return FileInfo(ref, seq, bool(flags & REC_IN_USE), bool(flags & REC_DIRECTORY), name, parent,
                    pseq, size, mtime, ctime, si_flags, attrs, names)


def _parent_valid(seq: int, in_use: bool, is_dir: bool, ref_seq: int) -> bool:
    """True when a parent record still is the directory a FILE_NAME points to.

    Accepts a matching sequence, an unspecified one (0), or a freed parent whose sequence
    was bumped once on deletion.
    """
    if not is_dir:
        return False
    return ref_seq == 0 or seq == ref_seq or (not in_use and (seq - ref_seq) & 0xFFFF == 1)


# ---------------------------------------------------------------- inventory

def iter_inventory(records: Iterable[Tuple[int, bytes]], stats: Optional[InventoryStats] = None,
                   progress: Optional[Callable[[int], None]] = None,
                   spool_dir: Optional[str] = None, progress_every: int = 50_000
                   ) -> Iterator[Tuple[str, str, int, str, str, int, str]]:
    """Yield inventory rows (state, kind, size, mtime, ctime, ref, path) for a record stream.

    Pass 1 keeps only directories in memory and spools file rows to a temporary file;
    pass 2 resolves paths. Extension records credit their name/size to the base record.
    """
    stats = stats if stats is not None else InventoryStats()
    dirs: Dict[int, list] = {}  # ref -> [seq, in_use, parent, pseq, name]
    ext: Dict[int, list] = {}  # base ref -> [size, rank, name, parent, pseq]
    with tempfile.TemporaryFile("w+", encoding="utf-8", newline="\n", dir=spool_dir) as spool:
        for ref, rec in records:
            stats.records += 1
            if progress and stats.records % progress_every == 0:
                progress(stats.records)
            try:
                parsed = scan_record(rec)
            except _MALFORMED:  # corrupt record: skip it, keep going
                stats.bad += 1
                continue
            if parsed is None:
                continue
            seq, flags, base, name, parent, pseq, size, mtime, ctime, alist, rank = parsed
            if base and base != ref:
                _merge_ext(ext, base, name, rank, parent, pseq, size)
                continue
            if name is None and not alist:
                continue
            if flags & REC_DIRECTORY:
                dirs[ref] = [seq, bool(flags & REC_IN_USE), parent, pseq, name]
            if ref == ROOT_REF:
                continue
            spool.write(f"{ref}\t{flags}\t{size}\t{mtime}\t{ctime}\t{parent}\t{pseq}\t"
                        f"{tsv.escape(name or '')}\n")
        for ref, info in dirs.items():
            if info[4] is None and ref in ext and ext[ref][2] is not None:
                info[2:5] = [ext[ref][3], ext[ref][4], ext[ref][2]]
        spool.seek(0)
        resolver = _PathResolver(dirs)
        for line in spool:
            yield _inventory_row(line, ext, resolver, stats)


def _merge_ext(ext: Dict[int, list], base: int, name: Optional[str], rank: int, parent: int,
               pseq: int, size: int) -> None:
    """Record what an extension record contributes to its base record."""
    cur = ext.setdefault(base, [-1, 9, None, 0, 0])
    if size >= 0:
        cur[0] = size
    if name is not None and rank < cur[1]:
        cur[1:5] = [rank, name, parent, pseq]


def _inventory_row(line: str, ext: Dict[int, list], resolver: _PathResolver,
                   stats: InventoryStats) -> Tuple[str, str, int, str, str, int, str]:
    """Turn one spooled line into an inventory row and update the counters."""
    f = line.rstrip("\n").split("\t")
    ref, flags, size, parent, pseq = int(f[0]), int(f[1]), int(f[2]), int(f[5]), int(f[6])
    name = tsv.unescape(f[7])
    extra = ext.get(ref)
    if extra:
        if size < 0:
            size = extra[0]
        if not name and extra[2] is not None:
            name, parent, pseq = extra[2], extra[3], extra[4]
    is_dir, in_use = bool(flags & REC_DIRECTORY), bool(flags & REC_IN_USE)
    path = resolver.path(ref, name or f"$NoName{ref}", parent, pseq)
    stats.live += in_use
    stats.deleted += not in_use
    stats.dirs += is_dir
    stats.files += not is_dir
    stats.orphans += path.startswith("/$Orphan/")
    return ("ok" if in_use else "del", "d" if is_dir else "f", 0 if is_dir else max(size, 0),
            filetime_str(int(f[3])), filetime_str(int(f[4])), ref, path)


class _PathResolver:
    """Builds full paths from the directory map with a cache and a cycle guard."""

    def __init__(self, dirs: Dict[int, list]) -> None:
        self.dirs = dirs
        self.cache: Dict[int, str] = {ROOT_REF: ""}

    def _valid(self, parent: int, pseq: int) -> bool:
        d = self.dirs.get(parent)
        return d is not None and d[4] is not None and _parent_valid(d[0], d[1], True, pseq)

    def path(self, ref: int, name: str, parent: int, pseq: int) -> str:
        """Return the full path of a record given its name and parent reference."""
        if ref in self.cache:
            return self.cache[ref]
        parts, chain, seen = [name], [], {ref}
        while True:
            if not self._valid(parent, pseq) and parent != ROOT_REF:
                prefix = f"/$Orphan/{parent}"
                break
            if parent in self.cache:
                prefix = self.cache[parent]
                break
            if parent in seen:
                prefix = f"/$Orphan/{parent}"
                break
            seen.add(parent)
            d = self.dirs[parent]
            chain.append(parent)
            parts.append(d[4])
            parent, pseq = d[2], d[3]
        for i in range(len(chain) - 1, -1, -1):
            prefix = f"{prefix}/{parts[i + 1]}"
            self.cache[chain[i]] = prefix
        full = f"{prefix}/{name}"
        if ref in self.dirs:  # keeps a dir and its children consistent when a cycle is cut
            self.cache[ref] = full
        return full


def write_inventory(records: Iterable[Tuple[int, bytes]], out: io.TextIOBase,
                    stats: Optional[InventoryStats] = None,
                    progress: Optional[Callable[[int], None]] = None,
                    spool_dir: Optional[str] = None) -> InventoryStats:
    """Write the inventory TSV (header plus rows) to out and return the counters."""
    stats = stats if stats is not None else InventoryStats()
    out.write(tsv.header(INVENTORY_COLUMNS))
    tsv.write_rows(out, iter_inventory(records, stats, progress, spool_dir))
    return stats
