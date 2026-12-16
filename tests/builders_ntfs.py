"""Synthetic NTFS fixtures: hand-built records and volumes, plus mkntfs/ntfscp images.

The pure-Python builder writes on-disk structures independently of lwds.ntfs so the reader is
tested against bytes it did not produce. Only synthetic names and data are used.
"""
from __future__ import annotations

import contextlib
import os
import re
import shutil
import signal
import struct
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Dict, Iterator, List, Optional, Sequence, Tuple

SECTOR = 512
ROOT = 5
NS_POSIX, NS_WIN32, NS_DOS, NS_BOTH = 0, 1, 2, 3
_FT_EPOCH = datetime(1601, 1, 1, tzinfo=timezone.utc)
MTIME = datetime(2010, 3, 4, 5, 6, 7, tzinfo=timezone.utc)
CTIME = datetime(2009, 1, 2, 3, 4, 5, tzinfo=timezone.utc)


def filetime(dt: datetime) -> int:
    """Return the FILETIME (100 ns ticks since 1601) of an aware datetime."""
    delta = dt - _FT_EPOCH
    return (delta.days * 86400 + delta.seconds) * 10_000_000 + delta.microseconds * 10


class TimeLimitExceeded(Exception):
    """Raised by time_limit; deliberately not an OSError, which readers turn into NtfsError."""


@contextlib.contextmanager
def time_limit(seconds: float) -> Iterator[None]:
    """Raise TimeLimitExceeded in the block after seconds (no limit where SIGALRM is missing)."""
    if not hasattr(signal, "SIGALRM"):
        yield
        return

    def expired(_signum: int, _frame: object) -> None:
        raise TimeLimitExceeded(f"took longer than {seconds}s")

    previous = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


class BytesVolume:
    """In-memory read-only volume."""

    def __init__(self, data: bytes, label: str = "synthetic") -> None:
        self.data = bytes(data)
        self.size = len(self.data)
        self.label = label

    def read(self, offset: int, size: int) -> bytes:
        """Return up to size bytes at offset."""
        return self.data[offset:offset + size]

    def close(self) -> None:
        """Nothing to release."""


class FlakyVolume(BytesVolume):
    """In-memory volume whose byte ranges fail like bad sectors (OSError or a short read)."""

    def __init__(self, data: bytes, bad: Sequence[Tuple[int, int]], short: bool = False) -> None:
        super().__init__(data)
        self.bad = list(bad)
        self.short = short

    def read(self, offset: int, size: int) -> bytes:
        """Return the bytes, failing when the range touches a bad [start, end) range."""
        for start, end in self.bad:
            if offset < end and start < offset + size:
                if self.short:
                    return self.data[offset:max(offset, start)]
                raise OSError(5, "Input/output error")
        return super().read(offset, size)


class ImageVolume:
    """Read-only volume backed by an image file (opened O_RDONLY)."""

    def __init__(self, path: str) -> None:
        self.fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
        self.size = os.fstat(self.fd).st_size
        self.label = os.path.basename(path)

    def read(self, offset: int, size: int) -> bytes:
        """Return up to size bytes at offset (lseek+read where os.pread is missing: Windows)."""
        if hasattr(os, "pread"):
            return os.pread(self.fd, size, offset)
        os.lseek(self.fd, offset, os.SEEK_SET)
        return os.read(self.fd, size)

    def close(self) -> None:
        """Close the file descriptor."""
        os.close(self.fd)


# ------------------------------------------------------------------ encoders

def encode_runlist(runs: Sequence[Tuple[Optional[int], int]]) -> bytes:
    """Encode (lcn or None, length) runs as NTFS mapping pairs."""
    out = bytearray()
    prev = 0
    for lcn, length in runs:
        lbytes = length.to_bytes((length.bit_length() + 8) // 8, "little")
        if lcn is None:
            out.append(len(lbytes))
            out += lbytes
            continue
        delta = lcn - prev
        size = 1
        while not -(1 << (8 * size - 1)) <= delta < (1 << (8 * size - 1)):
            size += 1
        out.append(size << 4 | len(lbytes))
        out += lbytes + delta.to_bytes(size, "little", signed=True)
        prev = lcn
    out.append(0)
    return bytes(out)


def protect(block: bytearray, usa_ofs: int, usn: int = 0x0BAD) -> bytearray:
    """Apply update-sequence protection as NTFS writes it (originals into the array)."""
    count = len(block) // SECTOR + 1
    struct.pack_into("<HH", block, 4, usa_ofs, count)
    struct.pack_into("<H", block, usa_ofs, usn)
    for i in range(1, count):
        end = i * SECTOR
        block[usa_ofs + 2 * i:usa_ofs + 2 * i + 2] = block[end - 2:end]
        struct.pack_into("<H", block, end - 2, usn)
    return block


def unprotect(block: bytearray) -> bytearray:
    """Undo update-sequence protection in place (put the saved sector tails back)."""
    usa_ofs, count = struct.unpack_from("<HH", block, 4)
    for i in range(1, count):
        end = i * SECTOR
        block[end - 2:end] = block[usa_ofs + 2 * i:usa_ofs + 2 * i + 2]
    return block


def attr_offset(rec: bytes, atype: int, nth: int = 0) -> int:
    """Return the offset of the nth attribute of a type in an unprotected record."""
    pos = struct.unpack_from("<H", rec, 0x14)[0]
    while True:
        kind, length = struct.unpack_from("<II", rec, pos)
        if kind == 0xFFFFFFFF:
            raise KeyError(hex(atype))
        if kind == atype:
            if nth == 0:
                return pos
            nth -= 1
        pos += length


def resident_attr(atype: int, value: bytes, name: str = "", flags: int = 0,
                  attr_id: int = 0) -> bytes:
    """Build a resident attribute."""
    uname = name.encode("utf-16le")
    voff = (0x18 + len(uname) + 7) & ~7
    length = (voff + len(value) + 7) & ~7
    out = bytearray(length)
    struct.pack_into("<IIBBHHH", out, 0, atype, length, 0, len(name), 0x18, flags, attr_id)
    struct.pack_into("<IH", out, 0x10, len(value), voff)
    out[0x18:0x18 + len(uname)] = uname
    out[voff:voff + len(value)] = value
    return bytes(out)


def nonresident_attr(atype: int, runs: Sequence[Tuple[Optional[int], int]], data_size: int,
                     cluster: int, name: str = "", flags: int = 0, start_vcn: int = 0,
                     init_size: Optional[int] = None, comp_unit: int = 0,
                     attr_id: int = 0) -> bytes:
    """Build a non-resident attribute piece covering the given runs."""
    clusters = sum(n for _, n in runs)
    hdr = 0x48 if flags & 0x0001 else 0x40
    uname = name.encode("utf-16le")
    roff = (hdr + len(uname) + 7) & ~7
    rl = encode_runlist(runs)
    length = (roff + len(rl) + 7) & ~7
    out = bytearray(length)
    struct.pack_into("<IIBBHHH", out, 0, atype, length, 1, len(name), hdr, flags, attr_id)
    struct.pack_into("<qqHH", out, 0x10, start_vcn, start_vcn + clusters - 1, roff, comp_unit)
    alloc = (start_vcn + clusters) * cluster if start_vcn == 0 else 0
    init = data_size if init_size is None else init_size
    struct.pack_into("<QQQ", out, 0x28, alloc, data_size if start_vcn == 0 else 0,
                     init if start_vcn == 0 else 0)
    out[hdr:hdr + len(uname)] = uname
    out[roff:roff + len(rl)] = rl
    return bytes(out)


def si_value(ctime: int, mtime: int, file_attrs: int = 0x20) -> bytes:
    """Build a 0x48-byte $STANDARD_INFORMATION value."""
    return struct.pack("<QQQQI", ctime, mtime, mtime, mtime, file_attrs) + bytes(0x48 - 0x24)


def fn_value(parent: int, parent_seq: int, name: str, ns: int = NS_WIN32, ctime: int = 0,
             mtime: int = 0, size: int = 0, is_dir: bool = False) -> bytes:
    """Build a $FILE_NAME value."""
    head = struct.pack("<QQQQQQQII", parent | parent_seq << 48, ctime, mtime, mtime, mtime,
                       size, size, 0x10000000 if is_dir else 0x20, 0)
    return head + bytes([len(name), ns]) + name.encode("utf-16le")


def attr_list_entry(atype: int, start_vcn: int, ref: int, seq: int, attr_id: int = 0) -> bytes:
    """Build one unnamed $ATTRIBUTE_LIST entry."""
    return struct.pack("<IHBBQQH", atype, 0x20, 0, 0x1A, start_vcn, ref | seq << 48,
                       attr_id) + bytes(6)


def index_entry(ref: int, seq: int, key: bytes) -> bytes:
    """Build one $I30 index entry with a FILE_NAME key."""
    length = (0x10 + len(key) + 7) & ~7
    out = bytearray(length)
    struct.pack_into("<QHHI", out, 0, ref | seq << 48, length, len(key), 0)
    out[0x10:0x10 + len(key)] = key
    return bytes(out)


def index_end(subnode_vcn: Optional[int] = None) -> bytes:
    """Build the terminating index entry (optionally pointing to a child block)."""
    if subnode_vcn is None:
        return struct.pack("<QHHI", 0, 0x10, 0, 2)
    return struct.pack("<QHHIQ", 0, 0x18, 0, 3, subnode_vcn)


def index_node(entries: bytes, start: int, alloc: int, large: bool) -> bytes:
    """Build an index node header followed by its entries (entries at offset start)."""
    used = start + len(entries)
    return struct.pack("<IIII", start, used, max(alloc, used), 1 if large else 0) + bytes(
        start - 16) + entries


def lznt1_uncompressed_chunk(data: bytes) -> bytes:
    """Store 4096 bytes as an uncompressed LZNT1 chunk."""
    assert len(data) == 4096
    return struct.pack("<H", 0x3000 | 0xFFF) + data


def lznt1_repeat_chunk(pattern: bytes, total: int = 4096) -> bytes:
    """Encode pattern repeated to total bytes: literals then maximal back-references."""
    period = len(pattern)
    body = bytearray()
    tokens: List[bytes] = [bytes([b]) for b in pattern]
    pos = period
    while pos < total:
        shift, probe = 0, pos - 1
        while probe >= 0x10:
            probe >>= 1
            shift += 1
        max_len = (0xFFF >> shift) + 3
        length = min(max_len, total - pos)
        if length < 3:  # too short for a match: finish with literals
            tokens += [bytes([pattern[(pos + k) % period]]) for k in range(length)]
            pos += length
            continue
        tokens.append(struct.pack("<H", (period - 1) << (12 - shift) | (length - 3)))
        pos += length
    for i in range(0, len(tokens), 8):
        group = tokens[i:i + 8]
        body.append(sum(1 << b for b, t in enumerate(group) if len(t) == 2))
        for t in group:
            body += t
    return struct.pack("<H", 0xB000 | (len(body) - 1)) + bytes(body)


def lznt1_compress(data: bytes) -> bytes:
    """Toy LZNT1 encoder: periodic 4 KiB chunks use back-references, others stay raw."""
    out = bytearray()
    for off in range(0, len(data), 4096):
        chunk = data[off:off + 4096]
        period = next((p for p in range(1, 17) if chunk == (chunk[:p] * (4096 // p + 1))[:len(chunk)]),
                      0)
        if period and len(chunk) > period:
            out += lznt1_repeat_chunk(chunk[:period], len(chunk))
        else:
            out += lznt1_uncompressed_chunk(chunk.ljust(4096, b"\0"))
    return bytes(out)


# ------------------------------------------------------------------ synthetic volume

@dataclass
class Node:
    """One base record of the synthetic volume."""

    ref: int
    name: str
    parent: int
    is_dir: bool
    data: bytes = b""
    layout: str = "auto"
    deleted: bool = False
    seq: int = 1
    parent_seq: Optional[int] = None
    namespace: int = NS_WIN32
    extra_names: List[Tuple[int, str]] = field(default_factory=list)
    valid: Optional[int] = None
    index: str = "root"
    no_name: bool = False
    alist_nonresident: bool = False
    freed_entries: List[Tuple[int, int, str]] = field(default_factory=list)
    mtime: int = filetime(MTIME)
    ctime: int = filetime(CTIME)


class SynthNtfs:
    """Builds a small NTFS volume image exercising the reader's code paths."""

    def __init__(self, cluster_size: int = 512, record_size: int = 1024, mft_records: int = 64,
                 total_clusters: int = 2048, fragment_mft: bool = False,
                 mft_alist_nonresident: bool = False,
                 fixed_up: bool = False) -> None:
        self.cs, self.rs = cluster_size, record_size
        self.mft_records = mft_records
        self.total = total_clusters
        self.fragment_mft = fragment_mft
        self.mft_alist_nonresident = mft_alist_nonresident
        self.fixed_up = fixed_up
        self.image = bytearray(total_clusters * cluster_size)
        self.nodes: Dict[int, Node] = {}
        self.raw_records: Dict[int, bytes] = {}
        self.next_ref = 16
        start = -(-4096 // cluster_size)
        half = mft_records * record_size // 2 // cluster_size
        if fragment_mft:  # second half sits before the first: negative run offset
            self.mft_runs = [(start + half + 2, half), (start, half)]
        else:
            self.mft_runs = [(start, 2 * half)]
        self.cursor = max(lcn + n for lcn, n in self.mft_runs) + 2
        self.nodes[ROOT] = Node(ROOT, ".", ROOT, True, namespace=NS_BOTH)

    # -- public API
    def add_dir(self, name: str, parent: int = ROOT, **kw: object) -> int:
        """Add a directory and return its record number."""
        return self._add(Node(self._ref(), name, parent, True, **kw))  # type: ignore[arg-type]

    def add_file(self, name: str, data: bytes = b"", parent: int = ROOT, **kw: object) -> int:
        """Add a file; layout is auto/resident/contiguous/fragmented/sparse/compressed/
        uninit/encrypted/extension."""
        return self._add(Node(self._ref(), name, parent, False, data, **kw))  # type: ignore[arg-type]

    def add_raw_record(self, ref: int, rec: bytes) -> None:
        """Place an arbitrary record (for corrupt-record tests)."""
        self.raw_records[ref] = rec

    def build(self) -> bytes:
        """Return the image bytes."""
        self._write_boot()
        for node in sorted(self.nodes.values(), key=lambda n: n.ref):
            for ref, rec in self._records(node):
                self._write_record(ref, rec)
        for ref, rec in self.raw_records.items():
            self._write_record(ref, bytearray(rec))
        mft = self._mft_record()
        self._write_record(0, mft)
        return bytes(self.image)

    def record_offset(self, ref: int) -> int:
        """Return the image byte offset of an MFT record."""
        off = ref * self.rs
        for lcn, n in self.mft_runs:
            if off < n * self.cs:
                return lcn * self.cs + off
            off -= n * self.cs
        raise AssertionError(f"record {ref} outside the MFT")

    def edit_record(self, ref: int, edit: Callable[[bytearray], None]) -> None:
        """Apply edit to the unprotected bytes of a built record, then protect it again."""
        off = self.record_offset(ref)
        rec = unprotect(bytearray(self.image[off:off + self.rs]))
        edit(rec)
        self.image[off:off + self.rs] = protect(rec, struct.unpack_from("<H", rec, 4)[0])

    def mft_bytes(self) -> bytes:
        """Return the $MFT stream of the last build (as stored, protected)."""
        return b"".join(self.image[lcn * self.cs:(lcn + n) * self.cs] for lcn, n in self.mft_runs)

    # -- helpers
    def _ref(self) -> int:
        ref = self.next_ref
        self.next_ref += 1
        return ref

    def _add(self, node: Node) -> int:
        self.nodes[node.ref] = node
        return node.ref

    def _alloc(self, clusters: int, gap: int = 0) -> int:
        self.cursor += gap
        lcn = self.cursor
        self.cursor += clusters
        assert self.cursor <= self.total - 1, "synthetic volume too small"
        return lcn

    def _put(self, lcn: int, data: bytes) -> None:
        self.image[lcn * self.cs:lcn * self.cs + len(data)] = data

    def _write_boot(self) -> None:
        boot = bytearray(SECTOR)
        boot[0:3] = b"\xEB\x52\x90"
        boot[3:11] = b"NTFS    "
        spc = self.cs // SECTOR
        struct.pack_into("<HB", boot, 0x0B, SECTOR, spc)
        boot[0x15] = 0xF8
        cpr = self.rs // self.cs if self.rs >= self.cs else 256 - (self.rs.bit_length() - 1)
        struct.pack_into("<QQQ", boot, 0x28, self.total * spc - 1, self.mft_runs[0][0], 1)
        boot[0x40] = cpr
        boot[0x44] = 4096 // self.cs if self.cs <= 4096 else 256 - 12
        struct.pack_into("<Q", boot, 0x48, 0x1234ABCD5678EF00)
        boot[510:512] = b"\x55\xAA"
        self.image[0:SECTOR] = boot
        self.image[-SECTOR:] = boot

    def _write_record(self, ref: int, rec: bytearray) -> None:
        start = self.record_offset(ref)
        self.image[start:start + len(rec)] = rec

    def _record(self, ref: int, seq: int, flags: int, attrs: Sequence[bytes],
                base: int = 0, base_seq: int = 0) -> bytearray:
        rec = bytearray(self.rs)
        rec[0:4] = b"FILE"
        struct.pack_into("<HHQHHHHII", rec, 4, 0x30, 0, 0, seq, 1, 0x38, flags, 0, self.rs)
        struct.pack_into("<QHHI", rec, 0x20, base | base_seq << 48, len(attrs), 0, ref)
        pos = 0x38
        for i, attr in enumerate(attrs):
            a = bytearray(attr)
            struct.pack_into("<H", a, 0x0E, i)
            rec[pos:pos + len(a)] = a
            pos += len(a)
        rec[pos:pos + 8] = struct.pack("<II", 0xFFFFFFFF, 0)
        struct.pack_into("<I", rec, 0x18, pos + 8)
        assert pos + 8 <= self.rs - 4, "record overflow"
        original = bytes(rec)
        protect(rec, 0x30)
        if self.fixed_up:  # like an ntfscat dump: USA present, sector tails already restored
            for end in range(SECTOR, self.rs + 1, SECTOR):
                rec[end - 2:end] = original[end - 2:end]
        return rec

    def _mft_record(self) -> bytearray:
        size = self.mft_records * self.rs
        si = resident_attr(0x10, si_value(filetime(CTIME), filetime(MTIME), 0x06))
        fn = resident_attr(0x30, fn_value(ROOT, ROOT, "$MFT", NS_BOTH))
        if not self.fragment_mft:
            data = nonresident_attr(0x80, self.mft_runs, size, self.cs)
            return self._record(0, 1, 1, [si, fn, data])
        first_clusters = self.mft_runs[0][1]
        piece1 = nonresident_attr(0x80, self.mft_runs[:1], size, self.cs)
        piece2 = nonresident_attr(0x80, self.mft_runs[1:], size, self.cs, start_vcn=first_clusters)
        alist = b"".join([attr_list_entry(0x10, 0, 0, 1), attr_list_entry(0x30, 0, 0, 1),
                          attr_list_entry(0x80, 0, 0, 1),
                          attr_list_entry(0x80, first_clusters, 12, 1)])
        ext = self._record(12, 1, 1, [piece2], base=0, base_seq=1)
        self._write_record(12, ext)
        return self._record(0, 1, 1, [si, self._alist_attr(alist, self.mft_alist_nonresident),
                                      fn, piece1])

    def _alist_attr(self, value: bytes, nonresident: bool) -> bytes:
        """Return an $ATTRIBUTE_LIST attribute, stored in clusters when nonresident."""
        if not nonresident:
            return resident_attr(0x20, value)
        return nonresident_attr(0x20, self._place(value), len(value), self.cs)

    def _names(self, node: Node) -> List[bytes]:
        if node.no_name:
            return []
        pseq = self.nodes[node.parent].seq if node.parent_seq is None and \
            node.parent in self.nodes else (node.parent_seq or 0)
        names = [(node.namespace, node.name)] + node.extra_names
        return [resident_attr(0x30, fn_value(node.parent, pseq, n, ns, node.ctime, node.mtime,
                                             0, node.is_dir)) for ns, n in names]

    def _records(self, node: Node) -> List[Tuple[int, bytearray]]:
        flags = (0 if node.deleted else 1) | (2 if node.is_dir else 0)
        enc = node.layout == "encrypted"
        si = resident_attr(0x10, si_value(node.ctime, node.mtime, 0x4020 if enc else 0x20))
        attrs = [si] + self._names(node)
        extra: List[Tuple[int, bytearray]] = []
        if node.is_dir:
            attrs += self._index(node)
        elif node.layout == "extension":
            attrs, extra = self._extension(node, attrs)
        else:
            attrs.append(self._data_attr(node))
        seq = node.seq + (1 if node.deleted else 0)
        return [(node.ref, self._record(node.ref, seq, flags, attrs))] + extra

    def _children(self, node: Node) -> List[bytes]:
        out = []
        for child in sorted(self.nodes.values(), key=lambda n: n.name.upper()):
            if child.parent == node.ref and child.ref != node.ref and not child.deleted \
                    and not child.no_name:
                key = fn_value(node.ref, node.seq, child.name, child.namespace,
                               is_dir=child.is_dir)
                out.append(index_entry(child.ref, child.seq, key))
                for ns, alt in child.extra_names:
                    out.append(index_entry(child.ref, child.seq, fn_value(node.ref, node.seq,
                                                                          alt, ns)))
        return out

    def _index(self, node: Node) -> List[bytes]:
        entries = b"".join(self._children(node))
        head = struct.pack("<IIIB3x", 0x30, 1, 4096, max(1, 4096 // self.cs))
        if node.index != "alloc" and len(entries) < 600:
            return [resident_attr(0x90, head + index_node(entries + index_end(), 16, 0, False),
                                  "$I30")]
        blocks = [self._indx_block(entries)]
        if node.freed_entries:  # a second block that the $BITMAP marks free (stale entries)
            blocks.append(self._indx_block(b"".join(
                index_entry(ref, seq, fn_value(node.ref, node.seq, name))
                for ref, seq, name in node.freed_entries)))
        clusters = 4096 // self.cs * len(blocks)
        lcn = self._alloc(clusters, gap=1)
        self._put(lcn, b"".join(blocks))
        root = resident_attr(0x90, head + index_node(index_end(0), 16, 0, True), "$I30")
        alloc = nonresident_attr(0xA0, [(lcn, clusters)], 4096 * len(blocks), self.cs, "$I30")
        bitmap = resident_attr(0xB0, b"\x01" + bytes(7), "$I30")
        return [root, alloc, bitmap]

    @staticmethod
    def _indx_block(entries: bytes) -> bytes:
        """Return one protected 4 KiB INDX block holding entries."""
        block = bytearray(4096)
        block[0:4] = b"INDX"
        node_hdr = index_node(entries + index_end(), 0x28, 4096 - 0x18, False)
        block[0x18:0x18 + len(node_hdr)] = node_hdr
        return bytes(protect(block, 0x28))

    def _place(self, data: bytes) -> List[Tuple[Optional[int], int]]:
        clusters = -(-len(data) // self.cs)
        lcn = self._alloc(clusters, gap=1)
        self._put(lcn, data)
        return [(lcn, clusters)]

    def _data_attr(self, node: Node) -> bytes:
        data, cs, layout = node.data, self.cs, node.layout
        if layout == "auto":
            layout = "resident" if len(data) <= 400 else "contiguous"
        if layout == "resident":
            return resident_attr(0x80, data)
        if layout in ("contiguous", "encrypted"):
            return nonresident_attr(0x80, self._place(data), len(data), cs,
                                    flags=0x4000 if layout == "encrypted" else 0)
        if layout == "fragmented":
            return nonresident_attr(0x80, self._fragments(data), len(data), cs)
        if layout == "sparse":
            return nonresident_attr(0x80, self._sparse_runs(data), len(data), cs, flags=0x8000)
        if layout == "uninit":
            valid = node.valid or 0
            stored = data[:valid] + b"\xAA" * (len(data) - valid)
            return nonresident_attr(0x80, self._place(stored), len(data), cs, init_size=valid)
        if layout == "compressed":
            return nonresident_attr(0x80, self._compressed_runs(data), len(data), cs, flags=1,
                                    comp_unit=4)
        raise ValueError(layout)

    def _fragments(self, data: bytes) -> List[Tuple[Optional[int], int]]:
        clusters = -(-len(data) // self.cs)
        sizes = [clusters // 3, clusters // 3, clusters - 2 * (clusters // 3)]
        low = self._alloc(sizes[2], gap=2)
        mid = self._alloc(sizes[0], gap=2)
        high = self._alloc(sizes[1], gap=2)
        runs = [(mid, sizes[0]), (high, sizes[1]), (low, sizes[2])]  # last delta is negative
        off = 0
        for lcn, n in runs:
            self._put(lcn, data[off * self.cs:(off + n) * self.cs])
            off += n
        return runs

    def _sparse_runs(self, data: bytes) -> List[Tuple[Optional[int], int]]:
        runs: List[Tuple[Optional[int], int]] = []
        cs = self.cs
        for off in range(0, len(data), cs):
            chunk = data[off:off + cs]
            if not chunk.strip(b"\0"):
                if runs and runs[-1][0] is None:
                    runs[-1] = (None, runs[-1][1] + 1)
                else:
                    runs.append((None, 1))
            else:
                lcn = self._alloc(1)
                self._put(lcn, chunk)
                if runs and runs[-1][0] is not None and runs[-1][0] + runs[-1][1] == lcn:
                    runs[-1] = (runs[-1][0], runs[-1][1] + 1)
                else:
                    runs.append((lcn, 1))
        return runs

    def _compressed_runs(self, data: bytes) -> List[Tuple[Optional[int], int]]:
        unit = 16 * self.cs
        runs: List[Tuple[Optional[int], int]] = []
        for off in range(0, len(data), unit):
            chunk = data[off:off + unit]
            if not chunk.strip(b"\0"):
                runs.append((None, 16))
                continue
            packed = lznt1_compress(chunk)
            used = -(-len(packed) // self.cs)
            if used < 16:
                runs += [(self._place(packed)[0][0], used), (None, 16 - used)]
            else:
                runs += self._place(chunk.ljust(unit, b"\0"))
        return runs

    def _extension(self, node: Node, attrs: List[bytes]) -> Tuple[List[bytes], list]:
        data, cs = node.data, self.cs
        runs = self._place(data)
        lcn, clusters = runs[0]
        split = clusters // 2
        ext1, ext2 = self._ref(), self._ref()
        piece1 = nonresident_attr(0x80, [(lcn, split)], len(data), cs)
        piece2 = nonresident_attr(0x80, [(lcn + split, clusters - split)], len(data), cs,
                                  start_vcn=split)
        alist = b"".join([attr_list_entry(0x10, 0, node.ref, node.seq),
                          attr_list_entry(0x30, 0, node.ref, node.seq),
                          attr_list_entry(0x80, 0, ext1, 1),
                          attr_list_entry(0x80, split, ext2, 1)])
        base_attrs = attrs[:1] + [self._alist_attr(alist, node.alist_nonresident)] + attrs[1:]
        recs = [(ext1, self._record(ext1, 1, 1, [piece1], node.ref, node.seq)),
                (ext2, self._record(ext2, 1, 1, [piece2], node.ref, node.seq))]
        return base_attrs, recs


def sample_volume(**kw: object) -> Tuple[SynthNtfs, Dict[str, int], Dict[str, bytes]]:
    """Build the standard synthetic volume used by the tests.

    Returns the builder (already built into .image), a name -> ref map and the expected
    file contents by name.
    """
    vol = SynthNtfs(**kw)  # type: ignore[arg-type]
    cs = vol.cs
    refs: Dict[str, int] = {}
    blob = bytes((i * 7 + 3) % 251 for i in range(cs * 9 + 100))
    content = {
        "tiny": b"hello ntfs",
        "multi": blob,
        "frag": bytes((i * 13) % 256 for i in range(cs * 7 + 5)),
        "sparse": b"A" * cs + bytes(cs * 3) + b"B" * 100,
        "uninit": b"V" * (cs + 10) + bytes(2 * cs),
        "comp": (b"ABCD" * 2048 + bytes(range(256)) * 16 + bytes(4096) + bytes(cs * 16)
                 + bytes((i * 89 + i // 7) % 256 for i in range(cs * 16)) + b"xy" * 1000),
        "ext": bytes((i * 31 + 1) % 256 for i in range(cs * 6)),
        "deleted": b"gone but recoverable",
    }
    refs["users"] = vol.add_dir("Users")
    refs["alice"] = vol.add_dir("alice", refs["users"], index="alloc")
    refs["docs"] = vol.add_dir("Documents", refs["alice"], index="alloc")
    refs["tiny"] = vol.add_file("tiny.txt", content["tiny"], refs["docs"],
                                extra_names=[(NS_DOS, "TINY~1.TXT")], namespace=NS_WIN32)
    refs["multi"] = vol.add_file("Résumé ação.pdf", content["multi"], refs["docs"])
    refs["frag"] = vol.add_file("frag.bin", content["frag"], refs["docs"], layout="fragmented")
    refs["sparse"] = vol.add_file("sparse.bin", content["sparse"], refs["alice"], layout="sparse")
    refs["uninit"] = vol.add_file("uninit.bin", content["uninit"], refs["alice"],
                                  layout="uninit", valid=cs + 10)
    refs["comp"] = vol.add_file("comp.bin", content["comp"], refs["alice"], layout="compressed")
    refs["ext"] = vol.add_file("big.pst", content["ext"], refs["alice"], layout="extension")
    refs["enc"] = vol.add_file("secret.efs", b"x" * 600, refs["alice"], layout="encrypted")
    refs["posix"] = vol.add_file("Posix:name", b"p", refs["alice"], namespace=NS_POSIX)
    refs["deleted"] = vol.add_file("old.doc", content["deleted"], refs["docs"], deleted=True)
    refs["deldir"] = vol.add_dir("Trash", refs["alice"], deleted=True)
    refs["delchild"] = vol.add_file("lost.txt", b"lost", refs["deldir"], deleted=True)
    refs["orphan"] = vol.add_file("orphan.txt", b"o", 60, deleted=True, parent_seq=3)
    refs["reused"] = vol.add_file("stale.txt", b"s", refs["tiny"], deleted=True)
    refs["cyc_a"] = vol.add_dir("cycA", 0, deleted=True)
    refs["cyc_b"] = vol.add_dir("cycB", refs["cyc_a"], deleted=True)
    vol.nodes[refs["cyc_a"]].parent = refs["cyc_b"]
    refs["incyc"] = vol.add_file("in-cycle.txt", b"c", refs["cyc_b"], deleted=True)
    refs["noname"] = vol.add_file("", b"", refs["alice"], no_name=True)
    vol.build()
    return vol, refs, content


# ------------------------------------------------------------------ mkntfs images

def have_ntfs_tools() -> bool:
    """True when mkntfs and ntfscp are installed."""
    return bool(shutil.which("mkntfs") and shutil.which("ntfscp"))


def _env() -> Dict[str, str]:
    env = dict(os.environ)
    env["LC_ALL"] = "en_US.UTF-8"
    return env


def _run(args: Sequence[str]) -> str:
    done = subprocess.run(list(args), check=True, capture_output=True, text=True, env=_env())
    return done.stdout


def make_mkntfs_image(path: str, files: Dict[str, bytes], size_mb: int = 16) -> str:
    """Format a zero-filled image with mkntfs and copy root-level files in with ntfscp."""
    with open(path, "wb") as fh:
        fh.truncate(size_mb << 20)
    _run(["mkntfs", "-F", "-Q", "-s", "512", "-c", "4096", "-L", "SYNTH", path])
    src_dir = path + ".src"
    os.makedirs(src_dir, exist_ok=True)
    for i, (name, data) in enumerate(files.items()):
        src = os.path.join(src_dir, f"f{i}")
        with open(src, "wb") as fh:
            fh.write(data)
        _run(["ntfscp", "-q", path, src, "/" + name])
    return path


def inode_of(path: str, name: str) -> int:
    """Return the MFT record number of a root-level file using ntfsls."""
    for line in _run(["ntfsls", "-i", path]).splitlines():
        num, _, entry = line.strip().partition(" ")
        if entry.strip() == name:
            return int(num)
    raise KeyError(name)


def mark_deleted(path: str, ref: int) -> None:
    """Clear the in-use flag of a record (fresh mkntfs: the MFT start is contiguous)."""
    with open(path, "r+b") as fh:
        boot = fh.read(512)
        bps, spc = struct.unpack_from("<HB", boot, 0x0B)
        mft_lcn = struct.unpack_from("<Q", boot, 0x30)[0]
        raw = boot[0x40]
        rsize = 1 << (256 - raw) if raw > 127 else raw * bps * spc
        off = mft_lcn * bps * spc + ref * rsize + 0x16
        fh.seek(off)
        flags = struct.unpack("<H", fh.read(2))[0]
        fh.seek(off)
        fh.write(struct.pack("<H", flags & ~1))


def fill_fragmented(path: str, name: str = "filler.bin", spare_clusters: int = 24) -> bytes:
    """Copy a file that fills nearly all free space so the allocator must fragment it."""
    info = _run(["ntfsinfo", "-m", path])
    free = int(re.search(r"Free Clusters:\s*(\d+)", info).group(1))  # type: ignore[union-attr]
    data = bytes((i * 101 + 7) % 256 for i in range((free - spare_clusters) * 4096))
    src = path + ".filler"
    with open(src, "wb") as fh:
        fh.write(data)
    _run(["ntfscp", "-q", path, src, "/" + name])
    return data


def grow_sparse(path: str, ref: int, new_size: int) -> None:
    """Grow a file with ntfstruncate: leaves a hole and initialized size < data size."""
    _run(["ntfstruncate", path, str(ref), str(new_size)])
