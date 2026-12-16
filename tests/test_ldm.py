"""Tests for lwds.ldm: PRIVHEAD/TOCBLOCK/VMDB/VBLK parsing, layouts, SPEC and validation."""
from __future__ import annotations

import os
import shutil
import struct
import subprocess
import sys

import pytest

import builders_disk as bd
from lwds import ldm
from lwds import partitions as pt
from lwds import rawio

SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "skills", "legacy-windows-disk-search", "scripts")


def _parse(path):
    with rawio.open_raw(str(path)) as reader:
        layout = pt.read_layout(reader.read, reader.size, reader.sector_size)
        db = ldm.parse_database(reader.read, layout, reader.size)
        checks = {v.name: ldm.validate_volume(reader.read, v) for v in db.volumes} if db else {}
    return layout, db, checks


def test_gpt_dynamic_disk_spanned_and_simple(tmp_path):
    disk = bd.build_ldm_disk(tmp_path / "ldm.img")
    layout, db, checks = _parse(disk.path)
    assert layout.is_dynamic and [p.number for p in layout.partitions] == [1, 2, 3]
    assert db.privhead_sectors == disk.privhead_sectors == [2048 + 1856, 2048 + 2047]
    assert db.privhead.logical_disk_start == disk.logical_disk_start
    assert db.config_start == disk.config_start
    assert (db.group_name, db.disk_name, db.privhead.version) == ("ACME-Dg0", "Disk1", (2, 12))
    assert db.notes == []
    v1, v2 = db.volumes
    base = disk.logical_disk_start * 512
    assert (v1.index, v1.name, v1.layout, v1.sectors) == (1, "Volume1", "spanned", 6144)
    assert v1.extents == [(base + s * 512, n * 512) for s, n in disk.volumes["Volume1"]]
    assert v1.drive_hint == "D:"  # lives in the second VBLK fragment
    assert [p.vol_offset for p in v1.parts] == [0, 2048]
    assert (v2.name, v2.layout, v2.size) == ("Volume2", "simple", 1024 * 512)
    assert db.spec() == "Volume1=0+2048,3200+4096;Volume2=2112+1024"
    assert checks == {"Volume1": True, "Volume2": True}


def test_wrong_extent_order_fails_backup_boot_check(tmp_path):
    disk = bd.build_ldm_disk(tmp_path / "bad.img", wrong_order=True)
    _layout, db, checks = _parse(disk.path)
    assert db.volumes[0].parts[0].start == 3200  # sorted by vol_offset, so the B extent first
    assert checks["Volume1"] is None and checks["Volume2"] is True  # no NTFS boot sector at 0


def test_shifted_extent_fails_backup_boot_check(tmp_path):
    disk = bd.build_ldm_disk(tmp_path / "shift.img")
    _layout, db, _checks = _parse(disk.path)
    vol = db.volumes[0]
    (a_off, a_len), (b_off, b_len) = vol.extents
    vol.extents = [(a_off, a_len), (b_off + 512, b_len)]  # B extent off by one sector
    with rawio.open_raw(str(disk.path)) as reader:
        assert ldm.validate_volume(reader.read, vol) is False


def test_mbr_dynamic_disk(tmp_path):
    disk = bd.build_ldm_disk(tmp_path / "mbr.img", scheme="mbr", disk_rev3=True)
    layout, db, checks = _parse(disk.path)
    assert layout.scheme == "mbr" and layout.partitions[0].type_code == "0x42"
    assert layout.partitions[0].is_ldm and layout.partitions[0].container
    assert db.privhead_sectors == disk.privhead_sectors
    assert db.privhead.logical_disk_start == 63
    assert db.disk_name == "Disk1"  # matched through the ASCII GUID of a revision 3 record
    assert checks == {"Volume1": True, "Volume2": True}


def test_other_layouts(tmp_path):
    disk = bd.build_ldm_disk(tmp_path / "x.img", extras=("mirror", "striped", "raid5", "missing"))
    _layout, db, _checks = _parse(disk.path)
    vols = {v.name: v for v in db.volumes}
    base = disk.logical_disk_start * 512
    assert vols["Mirror"].layout == "mirrored"
    assert vols["Mirror"].extents == [(base + 7400 * 512, 256 * 512)]  # plex on this disk
    assert ldm.volume_extents(vols["Mirror"]) == vols["Mirror"].extents
    for name, layout_name in (("Stripe", "striped"), ("Parity", "raid5"), ("Elsewhere", "simple")):
        assert vols[name].layout == layout_name
        with pytest.raises(ldm.NotSupported, match=layout_name):
            ldm.volume_extents(vols[name])
        assert ldm.validate_volume(lambda o, s: b"", vols[name]) is None
    assert "Disk2" in vols["Elsewhere"].error
    assert "Stripe" not in db.spec() and "Mirror=7400+256" in db.spec()


def test_missing_fragment_is_reported(tmp_path):
    disk = bd.build_ldm_disk(tmp_path / "frag.img", drop_fragment=True)
    _layout, db, _checks = _parse(disk.path)
    assert [v.name for v in db.volumes] == ["Volume2"]
    assert any("fragments present" in n for n in db.notes)


def test_basic_disk_has_no_database(tmp_path):
    _layout, db, _checks = _parse(bd.build_mbr_disk(tmp_path / "basic.img"))
    assert db is None


def _patch(path, sector, offset, data):
    with open(path, "r+b") as fh:
        fh.seek(sector * 512 + offset)
        fh.write(data)


def test_privhead_without_tocblock_raises(tmp_path):
    disk = bd.build_ldm_disk(tmp_path / "toc.img")
    for sec in (1, 2, 2045, 2046):
        _patch(disk.path, disk.config_start + sec, 0, b"\0" * 8)
    with pytest.raises(ldm.LdmError, match="TOCBLOCK"):
        _parse(disk.path)


def test_config_found_when_privhead_points_elsewhere(tmp_path):
    disk = bd.build_ldm_disk(tmp_path / "cfg.img")
    for sec in disk.privhead_sectors:
        _patch(disk.path, sec, 0x12B, struct.pack(">Q", 99))
    _layout, db, _checks = _parse(disk.path)
    assert db.config_start == disk.config_start
    assert any("PRIVHEAD says 99" in n for n in db.notes)


def test_privhead_copies_disagree_and_vmdb_found_by_scan(tmp_path):
    disk = bd.build_ldm_disk(tmp_path / "scan.img")
    _patch(disk.path, disk.privhead_sectors[1], 0x11B, struct.pack(">Q", 7))
    for sec in (1, 2, 2045, 2046):
        _patch(disk.path, disk.config_start + sec, 0x2E, struct.pack(">Q", 30))  # wrong VMDB pointer
    _layout, db, _checks = _parse(disk.path)
    assert [v.name for v in db.volumes] == ["Volume1", "Volume2"]
    assert any("disagree" in n for n in db.notes)


def test_missing_vmdb_raises(tmp_path):
    disk = bd.build_ldm_disk(tmp_path / "novmdb.img")
    _patch(disk.path, disk.config_start + 17, 0, b"\0\0\0\0")
    with pytest.raises(ldm.LdmError, match="VMDB"):
        _parse(disk.path)


def test_vmdb_status_and_bad_vblk_size(tmp_path):
    disk = bd.build_ldm_disk(tmp_path / "status.img")
    _patch(disk.path, disk.config_start + 17, 0x10, struct.pack(">H", 2))
    _layout, db, _checks = _parse(disk.path)
    assert any("uncommitted" in n for n in db.notes)
    _patch(disk.path, disk.config_start + 17, 0x08, struct.pack(">I", 8))
    with pytest.raises(ldm.LdmError, match="VBLK size"):
        _parse(disk.path)


def test_corrupt_records_are_skipped(tmp_path):
    disk = bd.build_ldm_disk(tmp_path / "corrupt.img")
    first_vblk = disk.config_start + 18
    _patch(disk.path, first_vblk, 0x18, b"\x20")  # group record: object id length 32
    _patch(disk.path, first_vblk, 128 + 0x13, b"\x77")  # disk record: unknown type
    _patch(disk.path, first_vblk, 3 * 128 + 0x0C, struct.pack(">HH", 5, 2))  # fragment index >= count
    _layout, db, _checks = _parse(disk.path)
    assert any("unreadable VBLK" in n for n in db.notes)
    assert any("is invalid" in n for n in db.notes)
    assert db.disk_name == "" and [v.name for v in db.volumes] == ["Volume2"]  # Volume1 lost a fragment


def test_record_decoders_reject_overruns():
    with pytest.raises(ldm.LdmError):
        ldm._vnum(b"\x09" + bytes(9), 0)
    with pytest.raises(ldm.LdmError):
        ldm._vstr(b"\x05ab", 0)
    assert ldm.parse_privhead(b"PRIVHEAD", 6) is None


@pytest.mark.parametrize("name,safe", [("Volume1", "Volume1"), ("My Data;=,/", "My_Data____"), ("", "volume")])
def test_safe_name(name, safe):
    assert ldm.safe_name(name) == safe


@pytest.mark.skipif(not shutil.which("mkntfs"), reason="mkntfs not installed")
def test_real_ntfs_split_across_extents_validates(tmp_path):
    vol1 = bd.mkntfs_volume(6144, tmp_path)
    assert vol1 is not None
    disk = bd.build_ldm_disk(tmp_path / "real.img", vol1=vol1)
    _layout, db, checks = _parse(disk.path)
    assert checks["Volume1"] is True
    swapped = bd.build_ldm_disk(tmp_path / "real-swapped.img", vol1=vol1, wrong_order=True)
    assert _parse(swapped.path)[2]["Volume1"] is not True



def test_scaled_disk_multiplies_extents_and_keeps_volume_valid(tmp_path):
    vol1 = bd.ntfs_volume(6144 * 2, 1)
    disk = bd.build_ldm_disk(tmp_path / "scaled.img", scheme="mbr", vol1=vol1, scale=2)
    assert disk.volumes["Volume1"] == [(0, 4096), (6400, 8192)]
    _layout, db, checks = _parse(disk.path)
    sizes = {v.name: sum(n for _s, n in v.extents) // bd.SECTOR for v in db.volumes}
    assert sizes == {"Volume1": 12288, "Volume2": 2048}
    assert checks["Volume1"] is True


@pytest.mark.parametrize("kwargs", [{"scale": 0}, {"scale": 2, "extras": ("mirror",)}])
def test_scaled_disk_rejects_bad_scale(tmp_path, kwargs):
    with pytest.raises(ValueError, match="scale"):
        bd.build_ldm_disk(tmp_path / "bad-scale.img", **kwargs)

FUSE_HEADER = "/usr/local/include/fuse/fuse.h"


@pytest.mark.skipif(not (shutil.which("cc") and os.path.exists(FUSE_HEADER)),
                    reason="macFUSE headers or C compiler missing")
def test_ldmcat_compiles(tmp_path):
    src = os.path.join(SCRIPTS, "macos", "ldmcat.c")
    res = subprocess.run(["cc", "-Wall", "-Wextra", "-Werror", "-D_FILE_OFFSET_BITS=64",
                          "-I/usr/local/include/fuse", "-fsyntax-only", src], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


# ---------------------------------------------------------------- damaged metadata

STRANGER_GUID = "12121212-3434-4565-8787-909090909090"
READ_LIMIT = 2 * 1024 * 1024


def _parse_bounded(path):
    """Parse like _parse but fail fast when any single read asks for more than READ_LIMIT."""
    with rawio.open_raw(str(path)) as reader:
        def read(offset, size):
            assert size <= READ_LIMIT, f"unbounded read of {size} bytes"
            return reader.read(offset, size)

        layout = pt.read_layout(read, reader.size, reader.sector_size)
        return ldm.parse_database(read, layout, reader.size)


def test_unmatched_disk_guid_in_multi_disk_group_maps_nothing(tmp_path):
    disk = bd.build_ldm_disk(tmp_path / "who.img", extras=("missing", "mirror"),
                             privhead_guid=STRANGER_GUID)
    _layout, db, checks = _parse(disk.path)
    assert any("matches no disk record (Disk1, Disk2)" in n for n in db.notes)
    for vol in db.volumes:
        assert "cannot tell which disk record" in vol.error and vol.extents == []
        with pytest.raises(ldm.NotSupported, match="cannot tell"):
            ldm.volume_extents(vol)
    assert db.spec() == "" and db.disk_name == ""
    assert set(checks.values()) == {None}


def test_unmatched_disk_guid_with_one_disk_id_is_assumed(tmp_path):
    disk = bd.build_ldm_disk(tmp_path / "one.img", privhead_guid=STRANGER_GUID)
    _layout, db, checks = _parse(disk.path)
    assert any("assuming disk id 2 (Disk1)" in n for n in db.notes)
    assert db.disk_name == "Disk1" and checks == {"Volume1": True, "Volume2": True}


def test_corrupt_disk_record_falls_back_to_the_only_disk_id(tmp_path):
    disk = bd.build_ldm_disk(tmp_path / "rec.img")
    bd.patch(disk.path, bd.record_slot(disk, "Disk1") + 0x1A, b"\x64")  # name length 100
    _layout, db, checks = _parse(disk.path)
    assert any("unreadable VBLK record skipped" in n for n in db.notes)
    assert any("assuming disk id 2" in n for n in db.notes)
    assert checks == {"Volume1": True, "Volume2": True}


def test_corrupt_vmdb_sequence_and_config_size_are_clamped(tmp_path):
    disk = bd.build_ldm_disk(tmp_path / "seq.img", vmdb_last_seq=0xFFFFFFF0, config_size=0xFFFFFFFF)
    db = _parse_bounded(disk.path)
    assert [v.name for v in db.volumes] == ["Volume1", "Volume2"]
    assert any("beyond the config area" in n for n in db.notes)
    assert any("config_size 4294967295 implausible" in n for n in db.notes)


def test_read_vblks_default_bound():
    vmdb = bytearray(512)
    vmdb[0:4] = b"VMDB"
    struct.pack_into(">IIIH", vmdb, 4, 0xFFFFFFF0, 128, 512, 1)
    sizes = []

    def read(offset, size):
        sizes.append(size)
        return bytes(vmdb) if offset == 0 else bytes(size)

    notes = []
    assert ldm.read_vblks(read, 512, 0, notes) == []
    assert max(sizes) == ldm.CONFIG_SECTORS * 512 and "beyond the config area" in notes[0]


@pytest.mark.parametrize("kwargs,needle", [
    ({"drop_partition": "Disk1-03"}, "1 of 2 partition records found"),
    ({"vol1_offsets": (0, 4096)}, "gap or overlap at volume sector 2048"),
])
def test_incomplete_partition_map_is_an_error(tmp_path, kwargs, needle):
    disk = bd.build_ldm_disk(tmp_path / "part.img", **kwargs)
    _layout, db, checks = _parse(disk.path)
    vol1 = db.volumes[0]
    assert vol1.layout == "spanned" and needle in vol1.error and vol1.extents  # kept for display
    with pytest.raises(ldm.NotSupported, match="incomplete partition map"):
        ldm.volume_extents(vol1)
    assert "Volume1" not in db.spec() and checks["Volume1"] is None and checks["Volume2"] is True


def test_plex_problem_checks_sizes():
    comp = {"children": 1}
    part = {"name": "Disk1-01", "vol_offset": 0, "sectors": 100}
    assert ldm._plex_problem(comp, [part], 100) == ""
    assert "volume record says 200" in ldm._plex_problem(comp, [part], 200)
    assert ldm._plex_problem(comp, [part], 50) == ""  # surplus: noted by parse_database only
    assert "has no sectors" in ldm._plex_problem(comp, [dict(part, sectors=0)], 0)


def test_mirror_reads_the_complete_local_plex():
    vol = {"id": 1, "sectors": 100}
    comps = [{"id": 2, "comp_type": 2, "children": 2}, {"id": 3, "comp_type": 2, "children": 1}]
    parts = {2: [{"name": "a", "vol_offset": 0, "sectors": 50, "disk": 7}],
             3: [{"name": "b", "vol_offset": 0, "sectors": 100, "disk": 7}]}
    kind, plist, error = ldm._layout_volume(vol, comps, parts, 7, {})
    assert (kind, [p["name"] for p in plist], error) == ("mirrored", ["b"], "")
    kind, plist, error = ldm._layout_volume(vol, comps[:1], parts, 7, {})
    assert kind == "spanned" and "1 of 2" in error
    assert ldm._layout_volume(vol, [{"id": 9, "comp_type": 2}], parts, 7, {})[2] == "no partition records"


def test_privhead_scan_of_huge_metadata_partition_is_capped():
    total = 10 ** 9
    heads = {100 + 5: bd.privhead(6144, 8192, 100), 100 + total - 1: bd.privhead(6144, 8192, 100)}

    def read(offset, size):
        assert size <= ldm.CONFIG_SECTORS * 512
        buf = bytearray(size)
        for sec, data in heads.items():
            rel = sec * 512 - offset
            if 0 <= rel < size:
                buf[rel:rel + 512] = data
        return bytes(buf)

    layout = pt.DiskLayout("gpt", partitions=[pt.Partition(1, 100, total, pt.GPT_LDM_METADATA, "", "gpt")])
    assert [h.sector for h in ldm.find_privheads(read, layout, None)] == sorted(heads)


def test_truncated_source_is_noted(tmp_path):
    disk = bd.build_ldm_disk(tmp_path / "short.img")
    with open(disk.path, "r+b") as fh:
        fh.truncate((disk.logical_disk_start + 5000) * 512)
    _layout, db, _checks = _parse(disk.path)
    assert any("Volume1 extends past the end of the source" in n for n in db.notes)
    assert not any("Volume2 extends" in n for n in db.notes)


def test_partitions_larger_than_volume_record_are_noted(tmp_path):
    disk = bd.build_ldm_disk(tmp_path / "big.img", vol2_record_sectors=512)
    _layout, db, checks = _parse(disk.path)
    assert db.volumes[1].error == "" and checks["Volume2"] is True
    assert any("Volume2: partitions cover 524288 bytes, volume record says 262144" in n for n in db.notes)


def test_unparsed_own_disk_record_in_multi_disk_group_maps_nothing(tmp_path):
    disk = bd.build_ldm_disk(tmp_path / "lost.img", extras=("missing", "mirror"))
    bd.patch(disk.path, bd.record_slot(disk, "Disk1") + 0x1A, b"\x64")  # only Disk2's record parses
    _layout, db, _checks = _parse(disk.path)
    assert list(db.disks) == [3]
    assert all("cannot tell which disk record" in v.error for v in db.volumes if v.layout != "striped")
    assert db.spec() == ""


# mount_ldm.sh is a macOS bash script; on Windows runners 'bash' is the WSL launcher stub.
POSIX_SHELL_ONLY = pytest.mark.skipif(sys.platform == "win32",
                                      reason="macos/mount_ldm.sh needs a POSIX bash (macOS only)")


@POSIX_SHELL_ONLY
def test_mount_script_parses_under_bash() -> None:
    """The macOS helper script has valid bash syntax."""
    script = os.path.join(SCRIPTS, "macos", "mount_ldm.sh")
    assert subprocess.run(["bash", "-n", script]).returncode == 0


def test_mount_script_never_runs_a_user_owned_ldmcat():
    script = os.path.join(SCRIPTS, "macos", "mount_ldm.sh")
    text = open(script, encoding="utf-8").read()
    assert ".cache/lwds" not in text and "chown" not in text
    assert "mktemp -d /tmp/lwds-ldmcat." in text and 'stat -f %u "$LDMCAT"' in text


@POSIX_SHELL_ONLY
def test_mount_script_help_exits_zero_and_missing_disk_exits_two():
    script = os.path.join(SCRIPTS, "macos", "mount_ldm.sh")
    shown = subprocess.run(["bash", script, "--help"], capture_output=True, text=True)
    assert shown.returncode == 0 and "mount_ldm" in shown.stdout
    assert subprocess.run(["bash", script], capture_output=True, text=True).returncode == 2
