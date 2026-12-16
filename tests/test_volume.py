"""Tests for lwds.volume: selector parsing and open_volume over partitions, LDM, offsets."""
from __future__ import annotations

import shutil

import pytest

import builders_disk as bd
from lwds import rawio, volume


@pytest.fixture
def ldm_disk(tmp_path):
    return bd.build_ldm_disk(tmp_path / "ldm.img", extras=("striped",))


@pytest.mark.parametrize("sel,expected", [
    ("auto", ("auto", "")), ("", ("auto", "")), ("WHOLE", ("whole", "")), ("p3", ("p", "3")),
    ("ldm:Volume1", ("ldm", "Volume1")), ("ldm:2", ("ldm", "2")),
    ("offset:2048", ("offset", "2048")), ("offset:63+1000", ("offset", "63+1000")),
])
def test_parse_selector(sel, expected):
    assert volume.parse_selector(sel) == expected


@pytest.mark.parametrize("sel", ["p", "px", "ldm:", "offset:", "offset:1+", "c:", "partition1"])
def test_parse_selector_rejects(sel):
    with pytest.raises(volume.VolumeSelectionError):
        volume.parse_selector(sel)


def test_auto_on_plain_ntfs_image(tmp_path):
    path = tmp_path / "vol.img"
    path.write_bytes(bd.ntfs_volume(128))
    with volume.open_volume(str(path)) as vol:
        assert (vol.label, vol.fs, vol.size) == ("whole", "ntfs", 128 * 512)
        assert vol.backup_boot_ok() is True
        assert vol.read(3, 8) == b"NTFS    "


def test_auto_picks_only_ntfs_partition(tmp_path):
    parts = [(bd.GUID_MSR, 34, 30, "Microsoft reserved partition", b""),
             (bd.GUID_BASIC, 64, 400, "Basic data partition", bd.ntfs_volume(400, 3))]
    path = bd.build_gpt_disk(tmp_path / "gpt.img", parts, 600)
    with volume.open_volume(str(path)) as vol:
        assert vol.label == "p2" and vol.extents == [(64 * 512, 400 * 512)]
        assert vol.read(512, 16) == b"VOLUME-SERIAL-03"


def test_auto_lists_choices_when_ambiguous_or_missing(tmp_path, ldm_disk):
    with pytest.raises(volume.VolumeSelectionError) as exc:
        volume.open_volume(str(ldm_disk.path))
    msg = str(exc.value)
    assert "several NTFS volumes" in msg and "--volume ldm:Volume1" in msg and "--volume ldm:Volume2" in msg
    assert "striped volumes are not supported" in msg
    empty = bd.write_image(tmp_path / "empty.img", 100, {})
    with pytest.raises(volume.VolumeSelectionError, match="no NTFS volume"):
        volume.open_volume(str(empty))


@pytest.mark.parametrize("sel", ["ldm:Volume1", "ldm:volume1", "ldm:1"])
def test_ldm_spanned_volume_reads_across_extents(ldm_disk, sel):
    expected = bd.ntfs_volume(6144, 1)
    with volume.open_volume(str(ldm_disk.path), sel) as vol:
        assert vol.label == "ldm:Volume1" and vol.fs == "ntfs" and vol.size == len(expected)
        edge = 2048 * 512
        assert vol.read(edge - 100, 300) == expected[edge - 100:edge + 200]
        assert vol.read(vol.size - 512, 512) == expected[-512:]
        assert vol.backup_boot_ok() is True


def test_ldm_errors(ldm_disk, tmp_path):
    with pytest.raises(volume.NotSupported, match="striped"):
        volume.open_volume(str(ldm_disk.path), "ldm:Stripe")
    with pytest.raises(volume.VolumeSelectionError, match="1=Volume1"):
        volume.open_volume(str(ldm_disk.path), "ldm:Nope")
    basic = bd.build_mbr_disk(tmp_path / "basic.img")
    with pytest.raises(volume.VolumeSelectionError, match="not a dynamic disk"):
        volume.open_volume(str(basic), "ldm:1")


def test_ldm_database_error_is_reported(tmp_path):
    disk = bd.build_ldm_disk(tmp_path / "broken.img")
    with open(disk.path, "r+b") as fh:
        for sec in (1, 2, 2045, 2046):
            fh.seek((disk.config_start + sec) * 512)
            fh.write(b"\0" * 8)
    with rawio.open_raw(str(disk.path)) as reader:
        disc = volume.discover(reader)
    assert disc.ldm is None and "TOCBLOCK" in disc.ldm_error
    with pytest.raises(volume.VolumeSelectionError, match="TOCBLOCK"):
        volume.open_volume(str(disk.path), "ldm:1")


def test_partition_selectors(tmp_path, ldm_disk):
    mbr = bd.build_mbr_disk(tmp_path / "mbr.img")
    with volume.open_volume(str(mbr), "p6") as vol:
        assert vol.fs == "ntfs" and vol.extents == [(716 * 512, 300 * 512)]
    with volume.open_volume(str(mbr), "p5") as vol:
        assert vol.fs == "fat32"
    with pytest.raises(volume.VolumeSelectionError, match="logical partitions"):
        volume.open_volume(str(mbr), "p2")
    with pytest.raises(volume.VolumeSelectionError, match="no partition p9"):
        volume.open_volume(str(mbr), "p9")
    with pytest.raises(volume.VolumeSelectionError, match="ldm:NAME"):
        volume.open_volume(str(ldm_disk.path), "p3")


def test_offset_and_whole(ldm_disk):
    start = ldm_disk.logical_disk_start + bd.VOL2[0]
    with volume.open_volume(str(ldm_disk.path), f"offset:{start}+{bd.VOL2[1]}") as vol:
        assert vol.fs == "ntfs" and vol.size == bd.VOL2[1] * 512 and vol.backup_boot_ok()
    with volume.open_volume(str(ldm_disk.path), f"offset:{start}") as vol:
        assert vol.size == ldm_disk.path.stat().st_size - start * 512
    with volume.open_volume(str(ldm_disk.path), "whole") as vol:
        assert vol.size == ldm_disk.path.stat().st_size and vol.fs == "unknown"
    with pytest.raises(volume.VolumeSelectionError, match="past the end"):
        volume.open_volume(str(ldm_disk.path), "offset:99999999")


def test_unknown_source_size_uses_ntfs_boot_sector(tmp_path):
    path = tmp_path / "vol.img"
    path.write_bytes(bd.ntfs_volume(128) + bytes(4096))
    reader = rawio.open_raw(str(path))
    reader.size = None
    for sel in ("offset:0", "auto"):
        vol = volume.open_volume(reader, sel)
        assert vol.size == 128 * 512
        vol.close()
    assert reader.fd >= 0  # a passed-in reader stays open
    reader.close()
    empty = tmp_path / "zero.img"
    empty.write_bytes(bytes(4096))
    reader = rawio.open_raw(str(empty))
    reader.size = None
    with pytest.raises(volume.VolumeSelectionError, match="START\\+LEN"):
        volume.open_volume(reader, "whole")
    reader.close()


def test_open_volume_closes_reader_on_error(ldm_disk, monkeypatch):
    closed = []
    real = rawio.RawReader.close
    monkeypatch.setattr(rawio.RawReader, "close", lambda self: closed.append(1) or real(self))
    with pytest.raises(volume.VolumeSelectionError):
        volume.open_volume(str(ldm_disk.path), "p42")
    assert closed


def test_format_choices_empty():
    assert "no volumes" in volume.format_choices([])


@pytest.mark.skipif(not shutil.which("mkntfs"), reason="mkntfs not installed")
def test_real_ntfs_partition(tmp_path):
    real = bd.mkntfs_volume(4096, tmp_path)
    assert real is not None
    path = bd.build_gpt_disk(tmp_path / "real.img", [(bd.GUID_BASIC, 2048, 4096, "Basic data partition", real)],
                             2048 + 4096 + 40)
    with volume.open_volume(str(path)) as vol:
        assert vol.label == "p1" and vol.backup_boot_ok() is True
        assert vol.read(0, 512) == real[:512]


def test_dynamic_disk_without_privhead_is_reported(tmp_path):
    disk = bd.build_ldm_disk(tmp_path / "nohead.img")
    with open(disk.path, "r+b") as fh:
        for sec in disk.privhead_sectors:
            fh.seek(sec * 512)
            fh.write(b"\0" * 8)
    with rawio.open_raw(str(disk.path)) as reader:
        disc = volume.discover(reader)
    assert disc.ldm is None and "no PRIVHEAD" in disc.ldm_error


def test_damaged_ldm_metadata_keeps_partitions_selectable(ldm_disk, monkeypatch):
    def boom(*args, **kwargs):
        raise ValueError("bytes is not a 16-char string")

    monkeypatch.setattr(volume.ldm_mod, "parse_database", boom)
    with rawio.open_raw(str(ldm_disk.path)) as reader:
        disc = volume.discover(reader)
    assert disc.ldm is None and "damaged LDM metadata (ValueError" in disc.ldm_error
    with volume.open_volume(str(ldm_disk.path), "p2") as vol:
        assert vol.label == "p2"

    def io_error(*args, **kwargs):
        raise OSError(5, "I/O error")

    monkeypatch.setattr(volume.ldm_mod, "parse_database", io_error)
    with pytest.raises(OSError):  # device errors are not hidden as metadata damage
        volume.open_volume(str(ldm_disk.path), "p2")


def test_unknown_disk_identity_offers_no_ldm_volume(tmp_path):
    disk = bd.build_ldm_disk(tmp_path / "who.img", extras=("missing", "mirror"),
                             privhead_guid="12121212-3434-4565-8787-909090909090")
    with pytest.raises(volume.NotSupported, match="cannot tell which disk record"):
        volume.open_volume(str(disk.path), "ldm:Mirror")
    with pytest.raises(volume.VolumeSelectionError, match="no NTFS volume found"):
        volume.open_volume(str(disk.path), "auto")


def test_incomplete_ldm_volume_is_not_picked_by_auto(tmp_path):
    disk = bd.build_ldm_disk(tmp_path / "part.img", drop_partition="Disk1-03")
    with volume.open_volume(str(disk.path)) as vol:
        assert vol.label == "ldm:Volume2"
    with pytest.raises(volume.NotSupported, match="1 of 2 partition records"):
        volume.open_volume(str(disk.path), "ldm:Volume1")
