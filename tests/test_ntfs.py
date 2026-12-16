"""Tests for lwds.ntfs: hand-built structures, a synthetic volume and real mkntfs images."""
from __future__ import annotations

import os
import shutil
import struct
import subprocess
import time
from typing import Dict, List

import builders_ntfs as b
import pytest
from lwds import ntfs

needs_ntfs_tools = pytest.mark.skipif(not b.have_ntfs_tools(), reason="mkntfs/ntfscp not installed")

# MS-XCA section 3.3 worked example (public specification test vector).
XCA_PLAIN = (b"F# F# G A A G F# E D D E F# F# E E F# F# G A A G F# E D D E F# E D D E E F# D E "
             b"F# G F# D E F# G F# E D E A F# F# G A A G F# E D D E F# E D D\0")
XCA_PACKED = bytes.fromhex(
    "38b08846232000204720410010a24701a045204400084501507900c045200524"
    "138805b4024a44ef0358028c091601484500be009e00040118" "9000")


@pytest.fixture(scope="module")
def sample():
    """Standard synthetic volume: (builder, refs, contents, reader)."""
    vol, refs, content = b.sample_volume()
    return vol, refs, content, ntfs.NtfsReader(b.BytesVolume(vol.image))


def _rows(records) -> Dict[int, tuple]:
    return {row[5]: row for row in ntfs.iter_inventory(records)}


# ------------------------------------------------------------------ boot sector

def test_parse_boot_negative_record_size_encoding() -> None:
    vol = b.SynthNtfs(cluster_size=4096, total_clusters=256)
    vol.build()
    boot = ntfs.parse_boot(vol.image[:512])
    assert boot.cluster_size == 4096
    assert vol.image[0x40] == 0xF6  # -10 -> 2**10
    assert boot.record_size == 1024
    assert boot.index_block_size == 4096


def test_parse_boot_positive_encoding_and_sectors_per_cluster_exponent() -> None:
    boot = bytearray(b.SynthNtfs().build()[:512])
    assert ntfs.parse_boot(bytes(boot)).record_size == 1024  # 2 clusters of 512
    boot[0x0D] = 0xF4  # 2**12 sectors per cluster (large-cluster encoding)
    boot[0x40], boot[0x44] = 0xF6, 0xF4  # sizes in bytes once clusters exceed them
    parsed = ntfs.parse_boot(bytes(boot))
    assert parsed.cluster_size == 512 << 12
    assert (parsed.record_size, parsed.index_block_size) == (1024, 4096)


@pytest.mark.parametrize("raw", [3, 0x80, 0xEF, 0xFF])
def test_parse_boot_rejects_implausible_record_size(raw: int) -> None:
    boot = bytearray(b.SynthNtfs().build()[:512])
    boot[0x40] = raw  # 3 clusters = 1536 bytes, 2**128, 128 KiB, 2 bytes
    with pytest.raises(ntfs.NtfsError, match="implausible MFT record size"):
        ntfs.parse_boot(bytes(boot))
    boot[0x40], boot[0x44] = 2, 0x81
    with pytest.raises(ntfs.NtfsError, match="index block"):
        ntfs.parse_boot(bytes(boot))


@pytest.mark.parametrize("patch", [(3, b"FAT32   "), (0x0B, b"\x00\x00"), (0x0D, b"\x00")])
def test_parse_boot_rejects_non_ntfs(patch) -> None:
    boot = bytearray(b.SynthNtfs().build()[:512])
    off, value = patch
    boot[off:off + len(value)] = value
    with pytest.raises(ntfs.NtfsError):
        ntfs.parse_boot(bytes(boot))


# ------------------------------------------------------------------ fixups / runlists

def _record_with_tails() -> bytearray:
    rec = bytearray(1024)
    rec[0:4] = b"FILE"
    rec[510:512] = b"\x11\x22"
    rec[1022:1024] = b"\x33\x44"
    return rec


def test_apply_fixups_restores_protected_record() -> None:
    original = _record_with_tails()
    rec = b.protect(bytearray(original), 0x30, usn=0x0707)
    assert rec[510:512] == b"\x07\x07"
    assert ntfs.apply_fixups(rec) == 0
    assert rec[510:512] == b"\x11\x22" and rec[1022:1024] == b"\x33\x44"


def test_apply_fixups_tolerates_already_fixed_dump() -> None:
    rec = b.protect(_record_with_tails(), 0x30, usn=0x0707)
    rec[510:512], rec[1022:1024] = b"\x11\x22", b"\x33\x44"  # ntfscat output
    before = bytes(rec)
    assert ntfs.apply_fixups(rec) == 2
    assert bytes(rec) == before


def test_apply_fixups_ignores_bad_array() -> None:
    rec = _record_with_tails()
    struct.pack_into("<HH", rec, 4, 1020, 5)  # array would run past the record
    assert ntfs.apply_fixups(rec) == 0


def test_decode_runlist_negative_offsets_and_sparse() -> None:
    runs = [(1000, 5), (None, 16), (40, 3), (70000, 300)]
    assert ntfs.decode_runlist(b.encode_runlist(runs)) == runs


def test_decode_runlist_errors() -> None:
    with pytest.raises(ntfs.NtfsError):
        ntfs.decode_runlist(b"\x21\x05")  # truncated pair
    with pytest.raises(ntfs.NtfsError):
        ntfs.decode_runlist(b.encode_runlist([(5, 1)])[:-1] + b"\x11\x01\xF0\x00")  # lcn < 0
    with pytest.raises(ntfs.NtfsError):
        ntfs.decode_runlist(b"\x10\x05\x00")  # zero-length field


# ------------------------------------------------------------------ LZNT1

def test_lznt1_matches_ms_xca_vector() -> None:
    assert len(XCA_PLAIN) == 142 and len(XCA_PACKED) == 59
    assert ntfs.lznt1_decompress(XCA_PACKED) == XCA_PLAIN


def test_lznt1_uncompressed_and_late_backreference_chunks() -> None:
    raw = bytes((i * 37 + 11) % 256 for i in range(4096))
    packed = b.lznt1_uncompressed_chunk(raw) + b.lznt1_repeat_chunk(b"xyz", 4096) + b"\0\0"
    assert ntfs.lznt1_decompress(packed) == raw + (b"xyz" * 1366)[:4096]


def test_lznt1_pads_short_inner_chunk() -> None:
    packed = XCA_PACKED + b.lznt1_repeat_chunk(b"Q", 100)
    out = ntfs.lznt1_decompress(packed)
    assert out[:142] == XCA_PLAIN and out[142:4096] == bytes(4096 - 142)
    assert out[4096:] == b"Q" * 100


@pytest.mark.parametrize("body", [b"\x01\x05", b"\x01\x00\x10"])
def test_lznt1_rejects_bad_backreferences(body: bytes) -> None:
    packed = struct.pack("<H", 0xB000 | (len(body) - 1)) + body
    with pytest.raises(ntfs.NtfsError):
        ntfs.lznt1_decompress(packed)


# ------------------------------------------------------------------ records

def _hand_record(attrs: List[bytes], flags: int = 1, base: int = 0) -> bytearray:
    vol = b.SynthNtfs()
    return ntfs_fix(vol._record(40, 3, flags, attrs, base=base))


def ntfs_fix(rec: bytearray) -> bytearray:
    ntfs.apply_fixups(rec)
    return rec


def test_iter_attributes_and_scan_record() -> None:
    attrs = [
        b.resident_attr(0x10, b.si_value(111, 222)),
        b.resident_attr(0x30, b.fn_value(77, 4, "SHORT~1.TXT", b.NS_DOS)),
        b.resident_attr(0x30, b.fn_value(77, 4, "short name.txt", b.NS_WIN32)),
        b.resident_attr(0x80, b"named stream", name="Zone.Identifier"),
        b.nonresident_attr(0x80, [(100, 2), (None, 2)], 3000, 512),
    ]
    rec = _hand_record(attrs)
    parsed = list(ntfs.iter_attributes(rec))
    assert [a.type for a in parsed] == [0x10, 0x30, 0x30, 0x80, 0x80]
    assert parsed[3].name == "Zone.Identifier" and parsed[3].size == 12
    assert parsed[4].runs == [(100, 2), (None, 2)] and parsed[4].size == 3000
    seq, flags, base, name, parent, pseq, size, mtime, ctime, alist, _rank = ntfs.scan_record(rec)
    assert (seq, flags, base, name, parent, pseq) == (3, 1, 0, "short name.txt", 77, 4)
    assert (size, mtime, ctime, alist) == (3000, 222, 111, False)


def test_scan_record_namespace_preference_and_fallback_times() -> None:
    attrs = [b.resident_attr(0x30, b.fn_value(5, 5, "posix", b.NS_POSIX, 10, 20)),
             b.resident_attr(0x30, b.fn_value(5, 5, "DOS~1", b.NS_DOS))]
    parsed = ntfs.scan_record(_hand_record(attrs))
    assert parsed[3] == "posix" and parsed[6] == -1
    assert (parsed[7], parsed[8]) == (20, 10)  # no SI: FILE_NAME times
    assert ntfs.scan_record(bytearray(1024)) is None


def test_parse_attribute_list_entries() -> None:
    value = b.attr_list_entry(0x80, 0, 30, 2, 5) + b.attr_list_entry(0x80, 8, 31, 1)
    entries = ntfs.parse_attribute_list(value)
    assert [(e.type, e.start_vcn, e.ref, e.seq) for e in entries] == [(0x80, 0, 30, 2),
                                                                      (0x80, 8, 31, 1)]
    assert entries[0].attr_id == 5
    assert ntfs.parse_attribute_list(b"\x80\0\0\0\x05\0" + bytes(30)) == []


def test_filetime_helpers() -> None:
    ft = b.filetime(b.MTIME)
    assert ntfs.filetime_str(ft) == "2010-03-04 05:06:07"
    assert ntfs.filetime_str(0) == "" and ntfs.filetime_str(2 ** 63 - 1) == ""
    assert ntfs.filetime_unix(ft) == b.MTIME.timestamp()
    assert ntfs.filetime_unix(0) is None and ntfs.filetime_unix(2 ** 63 - 1) is None


# ------------------------------------------------------------------ synthetic volume

def test_inventory_paths_states_and_sizes(sample) -> None:
    _vol, refs, content, reader = sample
    rows = _rows(reader.iter_records())
    docs = "/Users/alice/Documents"
    assert rows[refs["tiny"]] == ("ok", "f", 10, "2010-03-04 05:06:07", "2009-01-02 03:04:05",
                                  refs["tiny"], f"{docs}/tiny.txt")
    assert rows[refs["multi"]][6] == f"{docs}/Résumé ação.pdf"
    assert rows[refs["docs"]][:3] == ("ok", "d", 0)
    assert rows[refs["ext"]][2] == len(content["ext"])  # size from an extension record
    assert rows[refs["posix"]][6] == "/Users/alice/Posix:name"
    assert rows[refs["deleted"]][:2] == ("del", "f")
    assert rows[refs["delchild"]][6] == "/Users/alice/Trash/lost.txt"  # freed parent, seq + 1
    assert rows[refs["orphan"]][6] == "/$Orphan/60/orphan.txt"
    assert rows[refs["reused"]][6] == f"/$Orphan/{refs['tiny']}/stale.txt"  # parent is a file
    assert ntfs.ROOT_REF not in rows and refs["noname"] not in rows
    assert all(r not in rows for r in range(refs["noname"] + 1, refs["noname"] + 3))
    assert rows[0][6] == "/$MFT"


def test_inventory_cycle_guard_is_consistent(sample) -> None:
    _vol, refs, _content, reader = sample
    rows = _rows(reader.iter_records())
    a, bdir, inner = (rows[refs[k]][6] for k in ("cyc_a", "cyc_b", "incyc"))
    assert a.startswith("/$Orphan/") and bdir.startswith("/$Orphan/")
    assert inner == bdir + "/in-cycle.txt"
    assert a == bdir + "/cycA" or bdir == a + "/cycB"


def test_inventory_stats_and_writer(sample, tmp_path) -> None:
    _vol, _refs, _content, reader = sample
    stats = ntfs.InventoryStats()
    seen = []
    out = tmp_path / "inv.tsv"
    with open(out, "w", encoding="utf-8") as fh:
        ntfs.write_inventory(reader.iter_records(), fh, stats, progress=seen.append,
                             spool_dir=str(tmp_path))
    lines = out.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "#state\tkind\tsize\tmtime_utc\tctime_utc\tref\tpath"
    assert len(lines) - 1 == stats.live + stats.deleted == stats.dirs + stats.files
    assert stats.deleted == 8 and stats.orphans == 5 and stats.dirs == 6
    stats2 = ntfs.InventoryStats()
    list(ntfs.iter_inventory(reader.iter_records(), stats2, seen.append, progress_every=5))
    assert seen and seen[0] == 5


@pytest.mark.parametrize("key", ["tiny", "multi", "frag", "sparse", "uninit", "comp", "ext",
                                 "deleted"])
def test_read_data_layouts(sample, key: str) -> None:
    _vol, refs, content, reader = sample
    info = reader.file_info(refs[key])
    assert info.size == len(content[key])
    assert reader.read_data(info) == content[key]
    chunks = list(reader.iter_data(info, chunk_size=1000))
    assert b"".join(chunks) == content[key]


def test_layout_details(sample) -> None:
    _vol, refs, _content, reader = sample
    frag = reader.file_info(refs["frag"]).pieces()[0].runs
    assert len(frag) == 3 and frag[2][0] < frag[0][0]  # negative delta in the runlist
    comp = reader.file_info(refs["comp"]).pieces()[0]
    assert comp.flags & ntfs.ATTR_COMPRESSED and comp.comp_unit == 4
    assert any(lcn is None for lcn, _ in comp.runs)
    ext = reader.file_info(refs["ext"])
    assert len(ext.pieces()) == 2 and ext.pieces()[1].start_vcn > 0
    deleted = reader.file_info(refs["deleted"])
    assert not deleted.in_use and deleted.seq == 2


def test_encrypted_file_is_not_supported(sample) -> None:
    _vol, refs, _content, reader = sample
    info = reader.file_info(refs["enc"])
    assert info.encrypted
    with pytest.raises(ntfs.NotSupported):
        reader.read_data(info)


def test_streams_and_directories(sample) -> None:
    _vol, refs, _content, reader = sample
    with pytest.raises(ntfs.NtfsError):
        reader.read_data(reader.file_info(refs["docs"]))
    with pytest.raises(ntfs.NtfsError):
        reader.read_data(reader.file_info(refs["tiny"]), stream="missing")
    assert reader.read_data(reader.file_info(refs["noname"])) == b""


def test_file_info_names_and_times(sample) -> None:
    _vol, refs, _content, reader = sample
    info = reader.file_info(refs["tiny"])
    assert info.name == "tiny.txt" and info.parent_ref == refs["docs"]
    assert {n for _ns, _p, n in info.names} == {"tiny.txt", "TINY~1.TXT"}
    assert ntfs.filetime_str(info.mtime) == "2010-03-04 05:06:07"


def test_lookup_list_dir_and_path_of(sample) -> None:
    _vol, refs, _content, reader = sample
    assert reader.lookup("/Users/alice/Documents/tiny.txt") == refs["tiny"]
    assert reader.lookup("users/ALICE/documents/TINY.TXT") == refs["tiny"]
    assert reader.lookup("/Users/alice/Documents/TINY~1.TXT") == refs["tiny"]
    assert reader.lookup("/Users/alice/Documents/Résumé ação.pdf") == refs["multi"]
    assert reader.lookup("/Users/alice/Documents/old.doc") is None  # deleted: not indexed
    assert reader.lookup("/Nope/x") is None
    assert reader.lookup("/") == ntfs.ROOT_REF
    names = {n for _r, _s, n in reader.list_dir(refs["alice"])}
    assert {"Documents", "comp.bin", "big.pst"} <= names
    assert reader.list_dir(refs["tiny"]) == []
    assert reader.path_of(refs["multi"]) == "/Users/alice/Documents/Résumé ação.pdf"
    assert reader.path_of(refs["delchild"]) == "/Users/alice/Trash/lost.txt"
    assert reader.path_of(refs["orphan"]) == "/$Orphan/60/orphan.txt"
    assert reader.path_of(refs["incyc"]).startswith("/$Orphan/")
    assert reader.path_of(ntfs.ROOT_REF) == "/"


def test_read_record_errors(sample) -> None:
    _vol, _refs, _content, reader = sample
    with pytest.raises(ntfs.NtfsError):
        reader.read_record(reader.record_count)
    with pytest.raises(ntfs.NtfsError):
        reader.read_record(63)  # blank record


def test_fragmented_mft_with_attribute_list() -> None:
    vol = b.SynthNtfs(fragment_mft=True, mft_records=64)
    refs = {i: vol.add_file(f"f{i}.txt", f"content {i}".encode()) for i in range(20)}
    vol.build()
    reader = ntfs.NtfsReader(b.BytesVolume(vol.image))
    assert reader.record_count == 64
    rows = _rows(reader.iter_records())
    assert rows[refs[19]][6] == "/f19.txt" and refs[19] >= 32  # lives in the second run
    assert reader.read_data(reader.file_info(refs[19])) == b"content 19"
    assert reader.lookup("/f19.txt") == refs[19]
    assert reader.file_info(0).pieces()[1].start_vcn > 0


def test_mft_extension_unreachable_and_missing_data() -> None:
    vol = b.SynthNtfs(fragment_mft=True)
    vol.build()
    image = bytearray(vol.image)
    ext_off = vol.mft_runs[0][0] * vol.cs + 12 * vol.rs
    image[ext_off:ext_off + 4] = b"XXXX"
    with pytest.raises(ntfs.NtfsError, match="extension record 12"):
        ntfs.NtfsReader(b.BytesVolume(bytes(image)))
    bad = bytearray(vol.image)
    mft0 = vol.mft_runs[0][0] * vol.cs
    bad[mft0:mft0 + 4] = b"BAAD"
    with pytest.raises(ntfs.NtfsError):
        ntfs.NtfsReader(b.BytesVolume(bytes(bad)))


def test_short_read_is_an_error() -> None:
    vol = b.SynthNtfs()
    vol.add_file("x.bin", b"z" * 3000)
    image = vol.build()
    with pytest.raises(ntfs.NtfsError):
        ntfs.NtfsReader(b.BytesVolume(image[:600]))


def test_cluster_4096_volume_reads(tmp_path) -> None:
    vol = b.SynthNtfs(cluster_size=4096, total_clusters=256)
    data = bytes(range(256)) * 70
    ref = vol.add_file("big.bin", data, layout="fragmented")
    vol.build()
    path = tmp_path / "v.img"
    path.write_bytes(vol.image)
    image = b.ImageVolume(str(path))
    try:
        reader = ntfs.NtfsReader(image)
        assert reader.read_data(reader.file_info(ref)) == data
    finally:
        image.close()


@pytest.mark.parametrize("fixed_up", [False, True])
def test_mft_dump_matches_volume_inventory(tmp_path, fixed_up: bool) -> None:
    vol, _refs, _content = b.sample_volume(fixed_up=fixed_up)
    dump = tmp_path / "mft.bin"
    dump.write_bytes(vol.mft_bytes())
    source = ntfs.MftDump(str(dump))
    assert source.record_size == 1024 and source.record_count == 64
    reader = ntfs.NtfsReader(b.BytesVolume(vol.image))
    assert _rows(source.iter_records(chunk_size=3000)) == _rows(reader.iter_records())


def test_mft_dump_record_size_fallback(tmp_path) -> None:
    dump = tmp_path / "zeros.bin"
    dump.write_bytes(bytes(4096))
    assert ntfs.MftDump(str(dump)).record_size == 1024
    weird = bytearray(4096)
    weird[0:4] = b"FILE"
    struct.pack_into("<I", weird, 0x1C, 1000)
    dump.write_bytes(bytes(weird))
    assert ntfs.MftDump(str(dump)).record_size == 1024
    assert ntfs.MftDump(str(dump), record_size=4096).record_count == 1


def test_runmap_gaps_read_as_zero() -> None:
    runmap = ntfs.RunMap([(4, 10, 2)], 512)  # vcn 0-3 and 6+ not described
    segs = list(runmap.segments(0, 512 * 8))
    assert segs == [(0, None, 2048), (2048, 5120, 1024), (3072, None, 1024)]
    assert runmap.allocated(0, 4096) == 1024


def test_inventory_streams_large_dump(tmp_path) -> None:
    """Throughput check on a dump made by repeating a real-looking record."""
    vol = b.SynthNtfs()
    ref = vol.add_file("sample.txt", b"tiny")
    vol.build()
    rec = vol.mft_bytes()[ref * 1024:(ref + 1) * 1024]
    count = 100_000
    dump = tmp_path / "big.bin"
    with open(dump, "wb") as fh:
        fh.writelines(rec * 1000 for _ in range(count // 1000))
    stats = ntfs.InventoryStats()
    start = time.perf_counter()
    for _row in ntfs.iter_inventory(ntfs.MftDump(str(dump)).iter_records(), stats,
                                    spool_dir=str(tmp_path)):
        pass
    elapsed = time.perf_counter() - start
    assert stats.files == count - 1  # record 5 is the root itself
    assert elapsed < 120, f"{count} records took {elapsed:.1f}s"  # generous: shared CI runners


# ------------------------------------------------------------------ real mkntfs images

@pytest.fixture(scope="module")
def mkntfs_image(tmp_path_factory):
    """mkntfs + ntfscp image with tiny, multi-cluster, unicode, sparse and fragmented files."""
    if not b.have_ntfs_tools() or not shutil.which("ntfsls"):
        pytest.skip("ntfs-3g tools not installed")
    path = str(tmp_path_factory.mktemp("mk") / "vol.img")
    files = {
        "tiny.txt": b"hi there",
        "multi.bin": bytes((i * 7) % 256 for i in range(50_000)),
        "Relatório ação é.txt": "conteúdo".encode() * 100,
        "grow.bin": b"G" * 9000,
        "gone.txt": b"deleted content " * 300,
    }
    b.make_mkntfs_image(path, files, size_mb=8)
    b.grow_sparse(path, b.inode_of(path, "grow.bin"), 200_000)
    filler = b.fill_fragmented(path)
    b.mark_deleted(path, b.inode_of(path, "gone.txt"))
    files["filler.bin"] = filler
    files["grow.bin"] = b"G" * 9000 + bytes(200_000 - 9000)
    return path, files


@needs_ntfs_tools
def test_mkntfs_inventory_and_extraction(mkntfs_image) -> None:
    path, files = mkntfs_image
    vol = b.ImageVolume(path)
    try:
        reader = ntfs.NtfsReader(vol)
        rows = {row[6]: row for row in ntfs.iter_inventory(reader.iter_records())}
        for name, data in files.items():
            row = rows["/" + name]
            assert row[2] == len(data), name
            info = reader.file_info(row[5])
            assert reader.read_data(info) == data, name
        assert rows["/gone.txt"][0] == "del" and rows["/tiny.txt"][0] == "ok"
        assert rows["/$Extend"][1] == "d" and "/$Extend/$Quota" in rows
        assert reader.lookup("/RELATÓRIO AÇÃO É.TXT") == rows["/Relatório ação é.txt"][5]
        grow = reader.file_info(rows["/grow.bin"][5]).pieces()[0]
        assert grow.init_size < grow.data_size and any(l is None for l, _ in grow.runs)
    finally:
        vol.close()


@needs_ntfs_tools
def test_mkntfs_matches_ntfscat_and_fragmentation(mkntfs_image) -> None:
    path, _files = mkntfs_image
    vol = b.ImageVolume(path)
    try:
        reader = ntfs.NtfsReader(vol)
        ref = reader.lookup("/filler.bin")
        runs = reader.file_info(ref).pieces()[0].runs
        if shutil.which("ntfscat"):
            cat = subprocess.run(["ntfscat", path, "/filler.bin"], capture_output=True,
                                 check=True).stdout
            assert reader.read_data(reader.file_info(ref)) == cat
        assert len(runs) > 1, "allocator did not fragment the filler file"
    finally:
        vol.close()


@needs_ntfs_tools
def test_mkntfs_mft_dump_via_ntfscat(mkntfs_image, tmp_path) -> None:
    if not shutil.which("ntfscat"):
        pytest.skip("ntfscat not installed")
    path, _files = mkntfs_image
    dump = tmp_path / "mft.bin"
    with open(dump, "wb") as fh:
        subprocess.run(["ntfscat", "-i", "0", path], stdout=fh, check=True)
    names = {row[6] for row in ntfs.iter_inventory(ntfs.MftDump(str(dump)).iter_records())}
    assert {"/tiny.txt", "/gone.txt", "/Relatório ação é.txt"} <= names
    vol = b.ImageVolume(path)
    try:
        reader = ntfs.NtfsReader(vol)
        raw = b"".join(reader.iter_raw_mft())
        assert len(raw) == os.path.getsize(dump)
    finally:
        vol.close()


def test_lznt1_limit_ignores_slack() -> None:
    packed = b.lznt1_repeat_chunk(b"ab", 4096) + b"\x05\xb0garbage"
    assert ntfs.lznt1_decompress(packed, 4096) == (b"ab" * 2048)


def test_nonresident_attribute_lists() -> None:
    vol = b.SynthNtfs(fragment_mft=True, mft_alist_nonresident=True)
    data = bytes((i * 3) % 256 for i in range(5000))
    ref = vol.add_file("archive.pst", data, layout="extension", alist_nonresident=True)
    vol.build()
    reader = ntfs.NtfsReader(b.BytesVolume(vol.image))
    info = reader.file_info(ref)
    assert not next(a for a in info.attributes if a.type == ntfs.AT_ATTRIBUTE_LIST).resident
    assert len(info.attr_list) == 4 and reader.read_data(info) == data
    assert _rows(reader.iter_records())[ref][2] == len(data)


def test_unreadable_extension_record_refuses_extraction(sample) -> None:
    vol, refs, _content, _reader = sample
    info = ntfs.NtfsReader(b.BytesVolume(vol.image)).file_info(refs["ext"])
    ext_ref = info.attr_list[-1].ref
    image = bytearray(vol.image)
    off = vol.mft_runs[0][0] * vol.cs + ext_ref * vol.rs
    image[off:off + 4] = b"BAAD"
    reader = ntfs.NtfsReader(b.BytesVolume(bytes(image)))
    broken = reader.file_info(refs["ext"])
    assert broken.missing_ext == [ext_ref]
    with pytest.raises(ntfs.NtfsError, match="extension records"):
        reader.read_data(broken)
    struct.pack_into("<Q", image, off + 0x20, 99)  # reused by another base record
    image[off:off + 4] = b"FILE"
    reader = ntfs.NtfsReader(b.BytesVolume(bytes(image)))
    assert reader.file_info(refs["ext"]).missing_ext == [ext_ref]


def test_runlist_gap_or_short_runlist_is_an_error(sample) -> None:
    _vol, refs, _content, reader = sample
    info = reader.file_info(refs["ext"])
    second = info.pieces()[1]
    second.start_vcn += 1
    with pytest.raises(ntfs.NtfsError, match="gap"):
        reader.read_data(info)
    info = reader.file_info(refs["multi"])
    info.pieces()[0].data_size *= 10
    with pytest.raises(ntfs.NtfsError, match="ends before"):
        reader.read_data(info)


def test_corrupt_records_are_skipped_not_fatal(sample) -> None:
    """Byte-flip valid records: inventory survives, file_info only raises NtfsError."""
    import random

    vol, _refs, _content, _reader = sample
    rng = random.Random(1234)
    base = ntfs.NtfsReader(b.BytesVolume(vol.image))
    records = [(ref, bytes(rec)) for ref, rec in base.iter_records()]
    for _round in range(300):
        mutated = []
        for ref, rec in records:
            rec = bytearray(rec)
            for _ in range(rng.randint(1, 12)):
                rec[rng.randrange(0x14, len(rec))] = rng.randrange(256)
            mutated.append((ref, rec))
        stats = ntfs.InventoryStats()
        list(ntfs.iter_inventory(mutated, stats))
    stats = ntfs.InventoryStats()
    bad = bytearray(records[3][1])
    struct.pack_into("<HI", bad, 0x14, 0x38, 2000)  # attribute offset fine, used size bogus
    struct.pack_into("<II", bad, 0x38, 0x30, 0x80)
    struct.pack_into("<IH", bad, 0x38 + 0x10, 0x200, 0x7F0)  # value far past the record
    list(ntfs.iter_inventory([(3, bad)], stats))
    image = bytearray(vol.image)
    for ref, rec in records:
        if ref < 16:
            continue
        rec = bytearray(rec)
        rec[0x40:0x48] = bytes([rng.randrange(256) for _ in range(8)])
        vol_copy = b.SynthNtfs()
        vol_copy.image = image
        vol_copy.mft_runs = vol.mft_runs
        vol_copy._write_record(ref, b.protect(rec, 0x30))
    reader = ntfs.NtfsReader(b.BytesVolume(bytes(image)))
    for ref, _rec in records:
        try:
            reader.file_info(ref)
        except ntfs.NtfsError:
            pass


# ------------------------------------------------------------------ damaged volumes

@pytest.mark.parametrize("short", [False, True])
def test_unreadable_mft_spot_is_zero_filled_and_counted(short: bool) -> None:
    vol, refs, content = b.sample_volume()
    healthy = _rows(ntfs.NtfsReader(b.BytesVolume(vol.image)).iter_records())
    bad = vol.record_offset(refs["tiny"]) + 600  # second sector of one record
    reader = ntfs.NtfsReader(b.FlakyVolume(vol.image, [(bad, bad + 400)], short=short))
    rows = _rows(reader.iter_records())
    assert reader.counts.unreadable == [refs["tiny"]]
    assert set(healthy) - set(rows) == {refs["tiny"]} and len(rows) == len(healthy) - 1
    assert rows[refs["multi"]] == healthy[refs["multi"]]
    with pytest.raises(ntfs.NtfsError, match="read error|short read"):
        reader.file_info(refs["tiny"])
    assert reader.read_data(reader.file_info(refs["frag"])) == content["frag"]


def test_records_without_signature_and_torn_records_are_counted(tmp_path) -> None:
    vol, refs, _content = b.sample_volume()
    image = bytearray(vol.image)
    off = vol.record_offset(refs["tiny"])
    image[off:off + 4] = b"BAAD"  # multi-sector transfer error marker
    torn = vol.record_offset(refs["frag"])
    image[torn + 1022:torn + 1024] = b"\x12\x34"  # second sector never written
    reader = ntfs.NtfsReader(b.BytesVolume(bytes(image)))
    list(reader.iter_records())
    assert (reader.counts.not_file, reader.counts.torn, reader.counts.unreadable) == (1, 1, [])
    for fixed_up in (False, True):  # ntfscat-style dumps miss every tail: not torn
        dump = tmp_path / f"mft{fixed_up}.bin"
        dump.write_bytes(b.sample_volume(fixed_up=fixed_up)[0].mft_bytes())
        source = ntfs.MftDump(str(dump))
        list(source.iter_records())
        assert (source.counts.torn, source.counts.not_file) == (0, 0)


def _patch_mft_runlist(vol: b.SynthNtfs, runlist: bytes = b"", roff: int = 0) -> None:
    def edit(rec: bytearray) -> None:
        pos = b.attr_offset(rec, 0x80)
        if roff:
            struct.pack_into("<H", rec, pos + 0x20, roff)
        if runlist:
            start = pos + struct.unpack_from("<H", rec, pos + 0x20)[0]
            rec[start:start + len(runlist)] = runlist
    vol.edit_record(0, edit)


def test_damaged_mft_runlist_is_an_error_not_an_empty_inventory() -> None:
    vol = b.SynthNtfs()
    vol.add_file("a.txt", b"x")
    vol.build()
    _patch_mft_runlist(vol, roff=0x300)  # runlist offset past the attribute: no runs
    with pytest.raises(ntfs.NtfsError, match="runlist ends before"):
        ntfs.NtfsReader(b.BytesVolume(vol.image))
    vol.build()
    lcn, count = vol.mft_runs[0]
    _patch_mft_runlist(vol, b.encode_runlist([(lcn + 2, count)]))
    with pytest.raises(ntfs.NtfsError, match="does not start at the MFT cluster"):
        ntfs.NtfsReader(b.BytesVolume(vol.image))
    vol.build()
    _patch_mft_runlist(vol, b.encode_runlist([(None, count)]))
    with pytest.raises(ntfs.NtfsError, match="sparse or points outside"):
        ntfs.NtfsReader(b.BytesVolume(vol.image))


def test_mft_mirror_is_used_when_record_zero_is_damaged() -> None:
    vol = b.SynthNtfs()
    ref = vol.add_file("kept.txt", b"still here")
    vol.build()
    image = bytearray(vol.image)
    mft0 = vol.record_offset(0)
    image[512:512 + vol.rs] = image[mft0:mft0 + vol.rs]  # $MFTMirr lives at LCN 1
    image[mft0:mft0 + 4] = b"BAAD"
    reader = ntfs.NtfsReader(b.BytesVolume(bytes(image)))
    assert "$MFTMirr" in reader.mft_from_mirror and "FILE signature" in reader.mft_from_mirror
    assert reader.read_data(reader.file_info(ref)) == b"still here"
    assert _rows(reader.iter_records())[ref][6] == "/kept.txt"


def test_list_dir_skips_index_blocks_marked_free() -> None:
    vol = b.SynthNtfs()
    other = vol.add_dir("other")
    moved = vol.add_file("moved.txt", b"m", other)
    folder = vol.add_dir("d", index="alloc", freed_entries=[(moved, 1, "moved.txt")])
    vol.add_file("keep.txt", b"k", folder)
    vol.build()
    reader = ntfs.NtfsReader(b.BytesVolume(vol.image))
    assert [n for _r, _s, n in reader.list_dir(folder)] == ["keep.txt"]
    assert reader.list_index(folder)[0][3] == b.NS_WIN32
    vol.edit_record(folder, lambda rec: struct.pack_into("<I", rec, b.attr_offset(rec, 0xB0),
                                                         0xB8))  # no $BITMAP: read every block
    reader = ntfs.NtfsReader(b.BytesVolume(vol.image))
    assert sorted(n for _r, _s, n in reader.list_dir(folder)) == ["keep.txt", "moved.txt"]


def test_index_entry_key_past_the_buffer_is_ignored() -> None:
    entry = struct.pack("<QHHI", 40 | 1 << 48, 0x18, 0x50, 0) + bytes(8)
    node = struct.pack("<II", 0x10, 0x10 + len(entry)) + bytes(8) + entry
    assert ntfs._index_entries(node, 0) == []


def test_unreadable_index_block_is_reported_or_raised() -> None:
    vol, refs, _content = b.sample_volume()
    reader = ntfs.NtfsReader(b.BytesVolume(vol.image))
    lcn = reader.file_info(refs["docs"]).pieces(0xA0, "$I30")[0].runs[0][0]
    bad = lcn * vol.cs + 100
    reader = ntfs.NtfsReader(b.FlakyVolume(vol.image, [(bad, bad + 1)]))
    with pytest.raises(ntfs.NtfsError, match="read error"):
        reader.list_dir(refs["docs"])
    errors: List[str] = []
    assert reader.list_dir(refs["docs"], errors) == [] and len(errors) == 1
    assert reader.lookup("/Users/alice/Documents/tiny.txt") is None


def _set_nonresident_sizes(vol: b.SynthNtfs, ref: int, atype: int, size: int) -> None:
    vol.edit_record(ref, lambda rec: struct.pack_into("<QQ", rec, b.attr_offset(rec, atype)
                                                      + 0x30, size, size))


def test_index_allocation_size_field_is_bounded() -> None:
    vol, refs, _content = b.sample_volume()
    _set_nonresident_sizes(vol, refs["docs"], 0xA0, 1 << 40)
    reader = ntfs.NtfsReader(b.BytesVolume(vol.image))
    with b.time_limit(5):
        names = {n for _r, _s, n in reader.list_dir(refs["docs"])}
    assert {"tiny.txt", "frag.bin"} <= names


@pytest.mark.parametrize("size", [1 << 21, 1 << 61])
def test_huge_attribute_list_is_rejected(size: int) -> None:
    vol = b.SynthNtfs(fragment_mft=True, mft_alist_nonresident=True)
    ref = vol.add_file("archive.pst", bytes(5000), layout="extension", alist_nonresident=True)
    vol.build()
    _set_nonresident_sizes(vol, ref, 0x20, size)
    reader = ntfs.NtfsReader(b.BytesVolume(vol.image))
    with pytest.raises(ntfs.NtfsError, match="attribute 0x20"):
        reader.file_info(ref)
    _set_nonresident_sizes(vol, 0, 0x20, size)
    with pytest.raises(ntfs.NtfsError, match="attribute 0x20"):
        ntfs.NtfsReader(b.BytesVolume(vol.image))


def test_nonstandard_compression_unit_is_not_supported() -> None:
    vol, refs, _content = b.sample_volume()
    vol.edit_record(refs["comp"], lambda rec: struct.pack_into(
        "<H", rec, b.attr_offset(rec, 0x80) + 0x22, 60))
    reader = ntfs.NtfsReader(b.BytesVolume(vol.image))
    with pytest.raises(ntfs.NotSupported, match="compression unit"):
        reader.read_data(reader.file_info(refs["comp"]))


def test_data_size_beyond_the_volume_is_rejected(sample) -> None:
    _vol, refs, _content, reader = sample
    info = reader.file_info(refs["sparse"])
    piece = info.pieces()[0]
    piece.runs.append((None, 1 << 40))
    piece.data_size = 1 << 40
    with b.time_limit(5), pytest.raises(ntfs.NtfsError, match="exceeds the volume size"):
        reader.read_data(info)


def test_malformed_values_surface_as_ntfs_error(sample, monkeypatch) -> None:
    _vol, refs, _content, reader = sample
    info = reader.file_info(refs["frag"])
    monkeypatch.setattr(reader, "read_mapped", lambda *a, **k: int("x"))
    with pytest.raises(ntfs.NtfsError, match="malformed NTFS structure in iter_data"):
        reader.read_data(info)
    monkeypatch.setattr(ntfs, "_index_entries", lambda *a: struct.unpack("<Q", b""))
    with pytest.raises(ntfs.NtfsError, match="list_index"):
        reader.list_dir(refs["docs"])


def test_truncated_image_inventories_what_is_there() -> None:
    vol, refs, _content = b.sample_volume()
    cut = vol.record_offset(30)
    reader = ntfs.NtfsReader(b.BytesVolume(vol.image[:cut]))  # copy of a dying disk stopped here
    rows = _rows(reader.iter_records())
    assert reader.counts.unreadable == list(range(30, 64))
    assert rows[refs["tiny"]][6] == "/Users/alice/Documents/tiny.txt"
