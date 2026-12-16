"""Tests for disk_probe.py: device listing parsers, probe report, SPEC output, permission hints."""
from __future__ import annotations

import json
import os
import plistlib
import struct
import subprocess
import sys

import pytest

import builders_disk as bd
import disk_probe
from lwds import rawio

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(disk_probe.__file__)), "disk_probe.py")


@pytest.fixture
def ldm_img(tmp_path):
    return bd.build_ldm_disk(tmp_path / "ldm disk.img", extras=("striped",))


def test_probe_text_report_lists_volumes_and_args(ldm_img, capsys):
    assert disk_probe.main([str(ldm_img.path)]) == 0
    out = capsys.readouterr().out
    assert "partition table: GPT (protective MBR)" in out
    assert "LDM data (dynamic disk)" in out and "LDM metadata" in out
    assert "logical_disk_start 6144" in out and "PRIVHEAD at sectors 3904, 4095" in out
    assert "ldm:1 Volume1" in out and "spanned" in out
    assert "backup boot sector OK" in out and "ERROR: striped volumes are not supported" in out
    quoted = disk_probe.quote_arg(str(ldm_img.path), disk_probe.deps.os_key())  # '...' or "..."
    assert f"--source {quoted} --volume ldm:Volume1" in out
    assert f"--source {quoted} --volume ldm:Volume2" in out


def test_probe_json(ldm_img, capsys):
    assert disk_probe.main([str(ldm_img.path), "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["table"] == "gpt" and rep["ldm"]["logical_disk_start"] == 6144
    vols = {v["selector"]: v for v in rep["volumes"]}
    assert vols["ldm:Volume1"]["backup_boot_ok"] is True and vols["ldm:Volume1"]["fs"] == "ntfs"
    assert vols["ldm:Stripe"]["error"]
    assert len(rep["ntfs_args"]) == 2
    assert [p["number"] for p in rep["partitions"]] == [1, 2, 3]


def test_ldmcat_spec_and_base(ldm_img, capsys):
    assert disk_probe.main([str(ldm_img.path), "--ldmcat-spec"]) == 0
    assert capsys.readouterr().out.strip() == "Volume1=0+2048,3200+4096;Volume2=2112+1024"
    assert disk_probe.main([str(ldm_img.path), "--ldmcat-base"]) == 0
    assert capsys.readouterr().out.strip() == "6144"


def test_ldmcat_spec_on_basic_disk_fails(tmp_path, capsys):
    path = bd.build_mbr_disk(tmp_path / "basic.img")
    assert disk_probe.main([str(path), "--ldmcat-spec"]) == 1
    assert "no readable LDM volume" in capsys.readouterr().err


def test_basic_disk_and_non_ntfs_reports(tmp_path, capsys):
    assert disk_probe.main([str(bd.build_mbr_disk(tmp_path / "mbr.img"))]) == 0
    out = capsys.readouterr().out
    assert "partition table: MBR" in out and "--volume p1" in out and "--volume p6" in out
    empty = bd.write_image(tmp_path / "empty.img", 64, {})
    assert disk_probe.main([str(empty)]) == 0
    out = capsys.readouterr().out
    assert "none (volume image" in out and "no readable NTFS volume" in out


def test_probe_reports_notes_and_ldm_errors(tmp_path, capsys):
    disk = bd.build_ldm_disk(tmp_path / "broken.img")
    with open(disk.path, "r+b") as fh:
        for sec in (1, 2, 2045, 2046):
            fh.seek((disk.config_start + sec) * 512)
            fh.write(b"\0" * 8)
        fh.seek(512 + 40)
        fh.write(b"\1")
    assert disk_probe.main([str(disk.path)]) == 0
    out = capsys.readouterr().out
    assert "LDM database unreadable" in out and "note: GPT header CRC" in out
    disk = bd.build_ldm_disk(tmp_path / "status.img")
    with open(disk.path, "r+b") as fh:
        fh.seek((disk.config_start + 17) * 512 + 0x10)
        fh.write(b"\0\2")
    assert disk_probe.main([str(disk.path)]) == 0
    assert "note: VMDB update status 2" in capsys.readouterr().out


def test_mismatched_backup_boot_is_flagged(tmp_path, capsys):
    vol = bytearray(bd.ntfs_volume(400, 3))
    vol[-512:] = bytes(512)
    path = bd.build_gpt_disk(tmp_path / "g.img", [(bd.GUID_BASIC, 64, 400, "data", bytes(vol))], 500)
    assert disk_probe.main([str(path)]) == 0
    assert "MISMATCH" in capsys.readouterr().out


@pytest.mark.parametrize("os_key,needle", [
    ("macos", "sudo chmod o+r /dev/rdisk7"), ("linux", "sudo setfacl -m u:$USER:r /dev/rdisk7"),
    ("windows", "Run as administrator"),
])
def test_permission_denied_prints_per_os_fix(monkeypatch, capsys, os_key, needle):
    def deny(path):
        raise PermissionError(13, "Permission denied", path)

    monkeypatch.setattr(disk_probe.deps, "os_key", lambda: os_key)
    monkeypatch.setattr(disk_probe.rawio, "open_raw", deny)
    assert disk_probe.main(["/dev/rdisk7"]) == 1
    err = capsys.readouterr().err
    assert needle in err and "chown" not in err  # never hand the user write access to evidence


def test_permission_denied_during_probe(ldm_img, monkeypatch, capsys):
    def deny(reader):
        raise PermissionError(13, "denied")

    monkeypatch.setattr(disk_probe, "probe", deny)
    assert disk_probe.main([str(ldm_img.path)]) == 1
    assert "permission denied" in capsys.readouterr().err

    def broken(reader):
        raise OSError(5, "I/O error")

    monkeypatch.setattr(disk_probe, "probe", broken)
    assert disk_probe.main([str(ldm_img.path)]) == 1
    assert "probe failed" in capsys.readouterr().err


def test_usage_errors(tmp_path, capsys):
    assert disk_probe.main([]) == 2
    assert disk_probe.main([str(tmp_path / "missing.img")]) == 1
    assert "cannot open" in capsys.readouterr().err


def test_quote_arg():
    assert disk_probe.quote_arg("\\\\.\\PhysicalDrive2", "windows") == "\\\\.\\PhysicalDrive2"
    assert disk_probe.quote_arg("a b", "windows") == '"a b"'
    assert disk_probe.quote_arg("a b", "linux") == "'a b'"


# ---------------------------------------------------------------- --list

DISKUTIL = plistlib.dumps({"AllDisksAndPartitions": [
    {"DeviceIdentifier": "disk4", "Size": 1000204886016, "Content": "GUID_partition_scheme",
     "Partitions": [{"Content": "Windows_LDM"}, {"Content": ""}, {"Content": "Windows_LDM"}]}]})
DISKUTIL_INFO = plistlib.dumps({"MediaName": "ACME USB Disk", "BusProtocol": "USB"})
LSBLK = json.dumps({"blockdevices": [
    {"name": "sda", "size": 500107862016, "model": "ACME SSD ", "tran": "sata", "type": "disk",
     "fstype": None, "children": [{"name": "sda1", "fstype": "ext4"}]},
    {"name": "sdb", "size": "250059350016", "model": None, "tran": "usb", "type": "disk", "fstype": None},
    {"name": "loop0", "size": 1, "type": "loop"}]})
GET_DISK = json.dumps({"Number": 2, "FriendlyName": "ACME USB", "Size": 80026361856, "BusType": "USB",
                       "PartitionStyle": "MBR"})


def test_parsers():
    rows = disk_probe.parse_diskutil(DISKUTIL, {"disk4": plistlib.loads(DISKUTIL_INFO)})
    assert rows == [{"device": "/dev/rdisk4", "size": 1000204886016, "model": "ACME USB Disk",
                     "transport": "USB", "content": "GUID_partition_scheme",
                     "partitions": ["Windows_LDM", "Windows_LDM"]}]
    rows = disk_probe.parse_lsblk(LSBLK)
    assert [r["device"] for r in rows] == ["/dev/sda", "/dev/sdb"]
    assert rows[0]["partitions"] == ["sda1:ext4"] and rows[1]["size"] == 250059350016
    rows = disk_probe.parse_get_disk(GET_DISK)
    assert rows[0]["device"] == "\\\\.\\PhysicalDrive2" and rows[0]["model"] == "ACME USB"
    assert disk_probe.parse_get_disk("") == []
    assert len(disk_probe.parse_get_disk(json.dumps([json.loads(GET_DISK)] * 2))) == 2


class _Done:
    def __init__(self, stdout):
        self.stdout = stdout


@pytest.mark.parametrize("os_key,expected", [
    ("macos", "/dev/rdisk4"), ("linux", "/dev/sdb"), ("windows", "\\\\.\\PhysicalDrive2")])
def test_list_disks_per_os(monkeypatch, capsys, os_key, expected):
    def fake_run(cmd, capture_output=True, check=True, text=False):
        if cmd[0] == "diskutil":
            if cmd[1] == "info":
                return _Done(DISKUTIL_INFO)
            assert cmd[-1] == "external"
            return _Done(DISKUTIL)
        return _Done(LSBLK if cmd[0] == "lsblk" else GET_DISK)

    monkeypatch.setattr(disk_probe.subprocess, "run", fake_run)
    monkeypatch.setattr(disk_probe.deps, "os_key", lambda: os_key)
    assert disk_probe.main(["--list"]) == 0
    out = capsys.readouterr().out
    assert "device (use as --source)" in out and expected in out
    assert disk_probe.main(["--list", "--json"]) == 0
    assert expected in [r["device"] for r in json.loads(capsys.readouterr().out)]


def test_list_disks_failures(monkeypatch, capsys):
    def info_fails(cmd, capture_output=True, check=True, text=False):
        if cmd[1] == "info":
            raise subprocess.CalledProcessError(1, cmd)
        return _Done(DISKUTIL)

    monkeypatch.setattr(disk_probe.subprocess, "run", info_fails)
    rows = disk_probe.list_disks("macos", all_disks=True)
    assert rows[0]["model"] == ""

    def missing(cmd, **kwargs):
        raise FileNotFoundError(cmd[0])

    monkeypatch.setattr(disk_probe.subprocess, "run", missing)
    monkeypatch.setattr(disk_probe.deps, "os_key", lambda: "linux")
    assert disk_probe.main(["--list"]) == 1
    assert "could not list disks" in capsys.readouterr().err
    disk_probe.print_disks([], sys.stdout)
    assert "no external disks" in capsys.readouterr().out


def test_cli_runs_isolated_with_help_and_probe(ldm_img):
    res = subprocess.run([sys.executable, "-I", SCRIPT, "--help"], capture_output=True, text=True)
    assert res.returncode == 0 and "disk_probe.py --list" in res.stdout
    res = subprocess.run([sys.executable, "-I", SCRIPT, str(ldm_img.path), "--ldmcat-spec"],
                         capture_output=True, text=True)
    assert res.returncode == 0 and res.stdout.startswith("Volume1=")


def test_probe_function_on_open_reader(ldm_img):
    with rawio.open_raw(str(ldm_img.path)) as reader:
        rep = disk_probe.probe(reader)
    assert rep["ldm"]["spec"].startswith("Volume1=0+2048")
    assert rep["ldm"]["volumes"][2]["layout"] == "striped"


STRANGER_GUID = "12121212-3434-4565-8787-909090909090"


def test_unknown_disk_identity_lists_no_ntfs_args(tmp_path, capsys):
    disk = bd.build_ldm_disk(tmp_path / "who.img", extras=("missing", "mirror"), privhead_guid=STRANGER_GUID)
    assert disk_probe.main([str(disk.path), "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["ntfs_args"] == [] and rep["ldm"]["spec"] == ""
    assert all("cannot tell" in v["error"] for v in rep["ldm"]["volumes"])
    assert any("matches no disk record" in n for n in rep["ldm"]["notes"])


def test_incomplete_ldm_volume_is_left_out_of_ntfs_args(tmp_path, capsys):
    disk = bd.build_ldm_disk(tmp_path / "part.img", drop_partition="Disk1-03")
    assert disk_probe.main([str(disk.path)]) == 0
    out = capsys.readouterr().out
    assert "ERROR: incomplete partition map (1 of 2 partition records found)" in out
    assert "--volume ldm:Volume1" not in out.split("NTFS volumes, pass to ntfs_tool.py:")[1]
    assert "--volume ldm:Volume2" in out


def test_corrupt_ldm_disk_record_does_not_crash(tmp_path, capsys):
    disk = bd.build_ldm_disk(tmp_path / "rec.img")
    bd.patch(disk.path, bd.record_slot(disk, "Disk1") + 0x1A, b"\x64")
    assert disk_probe.main([str(disk.path)]) == 0
    assert "note: unreadable VBLK record skipped" in capsys.readouterr().out


def test_gpt_entry_with_negative_length_does_not_crash(tmp_path, capsys):
    path = bd.build_gpt_disk(tmp_path / "neg.img", [(bd.GUID_BASIC, 64, 400, "data", bd.ntfs_volume(400, 3))], 500)
    for lba in (2, 500 - 33):
        bd.patch(path, lba * 512 + 40, struct.pack("<Q", 10))
    assert disk_probe.main([str(path)]) == 0
    out = capsys.readouterr().out
    assert "ends before it starts" in out and "no readable NTFS volume" in out


def test_value_error_during_probe_is_a_runtime_error(ldm_img, monkeypatch, capsys):
    def bad(reader):
        raise ValueError("bad extent (32768, -27136)")

    monkeypatch.setattr(disk_probe, "probe", bad)
    assert disk_probe.main([str(ldm_img.path)]) == 1
    assert "probe failed: bad extent" in capsys.readouterr().err


def test_probe_works_without_plistlib(ldm_img):
    code = ("import runpy, sys; sys.modules['plistlib'] = None; sys.modules['pyexpat'] = None; "
            f"sys.argv = ['disk_probe.py', {str(ldm_img.path)!r}, '--ldmcat-spec']; "
            f"runpy.run_path({SCRIPT!r}, run_name='__main__')")
    res = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert res.stdout.startswith("Volume1=")


def test_list_without_plistlib_explains(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "plistlib", None)
    monkeypatch.setattr(disk_probe.subprocess, "run", lambda cmd, **kw: _Done(DISKUTIL))
    monkeypatch.setattr(disk_probe.deps, "os_key", lambda: "macos")
    assert disk_probe.main(["--list"]) == 1
    assert "plistlib is unavailable" in capsys.readouterr().err


def test_plist_loads_rejects_bad_data():
    with pytest.raises(ValueError, match="unreadable diskutil plist"):
        disk_probe.plist_loads(b"<?xml version='1.0'?><plist><dict><key>x</key></plist>")
    with pytest.raises(ValueError):
        disk_probe.plist_loads(b"not a plist")
