"""Tests for lwds.partitions: MBR/EBR, GPT, protective MBR and filesystem sniffing."""
from __future__ import annotations

import struct

import pytest

import builders_disk as bd
from lwds import partitions as pt
from lwds import rawio


def _layout(path):
    with rawio.open_raw(str(path)) as reader:
        return pt.read_layout(reader.read, reader.size, reader.sector_size)


def test_mbr_with_ebr_chain_numbers_like_linux(tmp_path):
    lay = _layout(bd.build_mbr_disk(tmp_path / "mbr.img"))
    assert lay.scheme == "mbr" and not lay.protective_mbr
    got = {p.number: (p.scheme, p.type_code, p.start, p.sectors, p.fs, p.container) for p in lay.partitions}
    assert got == {
        1: ("mbr", "0x07", 64, 256, "ntfs", False),
        2: ("mbr", "0x0F", 400, 900, "", True),
        3: ("mbr", "0x27", 1400, 100, "empty", False),
        5: ("ebr", "0x0C", 416, 200, "fat32", False),
        6: ("ebr", "0x07", 716, 300, "ntfs", False),
    }
    assert lay.get(1).bootable and lay.get(1).type_name == "NTFS/exFAT"
    assert lay.get(4) is None and not lay.is_dynamic


def test_ebr_loop_and_missing_signature_are_noted(tmp_path):
    ends = {0: bd.mbr_sector([(0, 0x05, 100, 400)]),
            100: bd.mbr_sector([(0, 0x07, 16, 50), (0, 0x05, 0, 10)])}  # next offset 0 ends the chain
    lay = _layout(bd.write_image(tmp_path / "a.img", 600, ends))
    assert [p.number for p in lay.partitions] == [1, 5]
    looping = {0: bd.mbr_sector([(0, 0x05, 100, 400)]),
               100: bd.mbr_sector([(0, 0x07, 16, 50), (0, 0x05, 50, 10)]),
               150: bd.mbr_sector([(0, 0x07, 16, 20), (0, 0x05, 50, 10)])}
    lay = _layout(bd.write_image(tmp_path / "b.img", 600, looping))
    assert any("loops" in n for n in lay.notes)
    nosig = {0: bd.mbr_sector([(0, 0x05, 100, 400)])}
    lay = _layout(bd.write_image(tmp_path / "c.img", 600, nosig))
    assert any("no signature" in n for n in lay.notes)


def _basic_gpt(tmp_path, name="gpt.img"):
    parts = [(bd.GUID_MSR, 34, 30, "Microsoft reserved partition", b""),
             (bd.GUID_BASIC, 64, 400, "Basic data partition", bd.ntfs_volume(400, 3)),
             ("C12A7328-F81F-11D2-BA4B-00A0C93EC93B", 500, 64, "EFI", bd.fat_boot("fat16")),
             ("12345678-0000-0000-0000-000000000000", 600, 16, "", b"")]
    return bd.build_gpt_disk(tmp_path / name, parts, 700)


def test_gpt_entries_names_and_types(tmp_path):
    lay = _layout(_basic_gpt(tmp_path))
    assert lay.scheme == "gpt" and lay.protective_mbr and lay.sector_size == 512
    assert lay.disk_guid == bd.DISK_GUID.upper()
    assert lay.notes == []
    p1, p2, p3, p4 = lay.partitions
    assert (p1.number, p1.type_name, p1.name) == (1, "Microsoft reserved (MSR)", "Microsoft reserved partition")
    assert (p2.start, p2.sectors, p2.fs, p2.type_name) == (64, 400, "ntfs", "Microsoft basic data")
    assert p3.fs == "fat16" and p3.type_name == "EFI system"
    assert p4.type_name == "unknown" and p4.guid


def test_gpt_backup_header_used_when_primary_is_damaged(tmp_path):
    path = _basic_gpt(tmp_path)
    with open(path, "r+b") as fh:
        fh.seek(512)
        fh.write(b"\0" * 8)
    lay = _layout(path)
    assert lay.scheme == "gpt" and len(lay.partitions) == 4


def test_gpt_crc_mismatch_is_noted_not_fatal(tmp_path):
    path = _basic_gpt(tmp_path)
    with open(path, "r+b") as fh:
        fh.seek(2 * 512 + 3 * 128 + 56)  # name of the 4th entry
        fh.write(b"X\0")
        fh.seek(512 + 40)  # header body
        fh.write(b"\1")
    lay = _layout(path)
    assert any("entry array CRC" in n for n in lay.notes)
    assert any("header CRC" in n for n in lay.notes)
    assert lay.partitions[3].name == "X"


def test_gpt_without_protective_mbr(tmp_path):
    path = _basic_gpt(tmp_path)
    with open(path, "r+b") as fh:
        fh.write(b"\0" * 512)
    lay = _layout(path)
    assert lay.scheme == "gpt" and not lay.protective_mbr
    assert any("without a protective MBR" in n for n in lay.notes)


def test_partition_past_end_is_noted(tmp_path):
    path = bd.write_image(tmp_path / "t.img", 200, {0: bd.mbr_sector([(0, 0x07, 64, 1000)])})
    lay = _layout(path)
    assert any("past the end" in n for n in lay.notes)


def test_volume_image_has_no_table(tmp_path):
    path = tmp_path / "vol.img"
    path.write_bytes(bd.ntfs_volume(64))
    assert _layout(path).scheme == "none"
    path.write_bytes(bytes(4096))
    assert _layout(path).scheme == "none"


@pytest.mark.parametrize("data,expected", [
    (bd.ntfs_boot(100), "ntfs"),
    (bd.oem_boot(b"EXFAT   "), "exfat"),
    (bd.oem_boot(b"-FVE-FS-"), "bitlocker"),
    (bd.fat_boot("fat12"), "fat12"),
    (bd.fat_boot("fat16"), "fat16"),
    (bd.fat_boot("fat32"), "fat32"),
    (bytes(4096), "empty"),
    (b"\1" * 4096, "unknown"),
    (b"short", "unknown"),
    (bytes(1080) + b"\x53\xef" + bytes(100), "ext"),
    (bytes(1024) + b"H+" + bytes(100), "hfs+"),
    (bytes(32) + b"NXSB" + bytes(600), "apfs"),
])
def test_sniff_fs(data, expected):
    assert pt.sniff_fs(data) == expected


def test_fat_kind_rejects_bad_bpb():
    boot = bytearray(bd.fat_boot("fat16"))
    boot[13] = 3  # sectors per cluster not a power of two
    assert pt.sniff_fs(bytes(boot)) == "unknown"
    boot = bytearray(bd.fat_boot("fat16"))
    boot[16] = 5  # number of FATs
    assert pt.sniff_fs(bytes(boot)) == "unknown"
    boot = bytearray(bd.fat_boot("fat16"))
    struct.pack_into("<H", boot, 19, 0)  # no total sectors
    assert pt.sniff_fs(bytes(boot)) == "unknown"
    boot = bytearray(bd.fat_boot("fat16"))
    struct.pack_into("<HH", boot, 19, 0, 0)
    struct.pack_into("<I", boot, 32, 2_000_000)
    struct.pack_into("<H", boot, 22, 250)
    boot[13] = 16
    assert pt.sniff_fs(bytes(boot)) == "fat32"  # >= 65525 clusters


def test_backup_boot_ok():
    vol = bytearray(bd.ntfs_volume(64))
    assert pt.backup_boot_ok(lambda o, s: bytes(vol[o:o + s]), len(vol)) is True
    vol[-512:] = bytes(512)
    assert pt.backup_boot_ok(lambda o, s: bytes(vol[o:o + s]), len(vol)) is False
    bigger = bytes(bd.ntfs_volume(64)) + bytes(4096)  # container larger than the filesystem
    assert pt.backup_boot_ok(lambda o, s: bigger[o:o + s], len(bigger)) is True
    assert pt.backup_boot_ok(lambda o, s: bytes(s), 4096) is None
    assert pt.ntfs_total_sectors(b"") is None


@pytest.mark.parametrize("value,text", [(None, "?"), (10, "10 B"), (2048, "2.0 KiB"),
                                        (3 << 30, "3.0 GiB"), (5 << 50, "5120.0 TiB")])
def test_human_size(value, text):
    assert pt.human_size(value) == text


def _layout_bounded(path):
    """Like _layout but fail fast on any single read above 2 MiB."""
    with rawio.open_raw(str(path)) as reader:
        def read(offset, size):
            assert size <= 2 * 1024 * 1024, f"unbounded read of {size} bytes"
            return reader.read(offset, size)

        return pt.read_layout(read, reader.size, reader.sector_size)


def test_gpt_entry_ending_before_its_start_is_skipped(tmp_path):
    path = _basic_gpt(tmp_path)
    for array_lba in (2, 700 - 33):
        bd.patch(path, array_lba * 512 + 128 + 40, struct.pack("<Q", 10))  # p2 last LBA < first
    lay = _layout(path)
    assert [p.number for p in lay.partitions] == [1, 3, 4]
    assert any("GPT entry 2 ends before it starts (LBA 64..10)" in n for n in lay.notes)


def test_gpt_implausible_entry_size_falls_back_to_backup_header(tmp_path):
    path = _basic_gpt(tmp_path)
    bd.patch(path, 512 + 84, struct.pack("<I", 0x1000000))
    lay = _layout_bounded(path)
    assert len(lay.partitions) == 4 and lay.get(2).fs == "ntfs"
    assert any("entry size 16777216; ignored" in n for n in lay.notes)


@pytest.mark.parametrize("esize", [0, 100, 192, 8192, 0x1000000])
def test_gpt_implausible_entry_size_in_every_header(tmp_path, esize):
    path = _basic_gpt(tmp_path)
    for lba in (1, 699):
        bd.patch(path, lba * 512 + 84, struct.pack("<I", esize))
    lay = _layout_bounded(path)
    assert lay.scheme == "gpt" and lay.partitions == []
    assert any("implausible in every header" in n for n in lay.notes)


def test_gpt_entry_count_cap_is_noted(tmp_path):
    path = _basic_gpt(tmp_path)
    bd.patch(path, 512 + 80, struct.pack("<I", 5000))
    lay = _layout(path)
    assert [p.number for p in lay.partitions][:4] == [1, 2, 3, 4]  # later "entries" are disk data
    assert any("lists 5000 entries; only the first 1024" in n for n in lay.notes)


def test_ebr_chain_cap_is_noted(tmp_path, monkeypatch):
    chain = {0: bd.mbr_sector([(0, 0x05, 100, 400)]),
             100: bd.mbr_sector([(0, 0x07, 16, 50), (0, 0x05, 100, 100)]),
             200: bd.mbr_sector([(0, 0x07, 16, 50)])}
    path = bd.write_image(tmp_path / "chain.img", 600, chain)
    assert [p.number for p in _layout(path).partitions] == [1, 5, 6]
    monkeypatch.setattr(pt, "MAX_EBR", 1)
    lay = _layout(path)
    assert [p.number for p in lay.partitions] == [1, 5]
    assert any("longer than 1 logical partitions" in n for n in lay.notes)
