"""Tests for copyout.py."""
from __future__ import annotations

import hashlib
import io
import os
import subprocess
import sys
from pathlib import Path

import pytest

import copyout
from lwds import tsv


@pytest.fixture
def volume(tmp_path: Path) -> Path:
    root = tmp_path / "vol"
    (root / "Users" / "alice" / "Documents").mkdir(parents=True)
    (root / "Users" / "bob").mkdir(parents=True)
    (root / "Users" / "alice" / "Documents" / "report.doc").write_bytes(b"report body")
    (root / "Users" / "bob" / "report.doc").write_bytes(b"another report")
    (root / "Users" / "alice" / "Inbox.dbx").write_bytes(b"\xcf\xad\x12\xfe" * 1000)
    for path in root.rglob("*.*"):
        os.utime(path, (1078920000, 1078920000))
    return root


def write_list(tmp_path: Path, lines) -> str:
    path = tmp_path / "list.txt"
    path.write_text("# volume paths\n" + "".join(tsv.escape(line) + "\n" for line in lines))
    return str(path)


LISTED = ["/Users/alice/Documents/report.doc", "/Users/bob/report.doc", "/Users/alice/Inbox.dbx"]


def manifest_rows(path: Path) -> list:
    with open(path, encoding="utf-8") as handle:
        return list(tsv.read_rows(handle))


def test_copy_with_structure_hash_mtime_and_manifest(volume, tmp_path, capsys):
    dest = tmp_path / "out"
    argv = ["--root", str(volume), "--dest", str(dest), "--list", write_list(tmp_path, LISTED), "--progress", "0"]
    assert copyout.main(argv) == 0
    copy = dest / "Users" / "alice" / "Documents" / "report.doc"
    assert copy.read_bytes() == b"report body"
    assert int(copy.stat().st_mtime) == 1078920000
    rows = manifest_rows(dest / "manifest.tsv")
    assert (dest / "manifest.tsv").read_text().startswith("#sha256\tsize\tmtime_utc\tsource\tdest\torigin\n")
    assert rows[0][0] == hashlib.sha256(b"report body").hexdigest()
    assert rows[0][1:4] == ["11", "2004-03-10 12:00:00", "/Users/alice/Documents/report.doc"]
    assert not list(dest.rglob("*.part"))
    # resume: nothing copied again
    assert copyout.main(argv) == 0
    assert "0 copied" in capsys.readouterr().err.splitlines()[-1]
    assert len(manifest_rows(dest / "manifest.tsv")) == 3


def test_flat_names_are_collision_safe_and_stable(volume, tmp_path):
    dest = tmp_path / "flat"
    argv = ["--root", str(volume), "--dest", str(dest), "--flat", "--list", write_list(tmp_path, LISTED)]
    assert copyout.main(argv) == 0
    names = sorted(p.name for p in dest.iterdir())
    suffix = hashlib.sha256(b"/Users/bob/report.doc").hexdigest()[:8]
    assert names == ["Inbox.dbx", "manifest.tsv", "report.doc", f"report__{suffix}.doc"]
    (dest / "Inbox.dbx").unlink()  # a lost copy is redone at the same name
    assert copyout.main(argv) == 0
    assert sorted(p.name for p in dest.iterdir()) == names


def test_absolute_sources_without_root(volume, tmp_path):
    dest = tmp_path / "abs"
    listed = [str(volume / "Users" / "alice" / "Documents" / "report.doc"), str(volume / "Users" / "bob" / "report.doc")]
    assert copyout.main(["--dest", str(dest), "--list", write_list(tmp_path, listed)]) == 0
    assert (dest / "alice" / "Documents" / "report.doc").exists() and (dest / "bob" / "report.doc").exists()


def test_refuses_destination_inside_source(volume, tmp_path, capsys):
    listing = write_list(tmp_path, LISTED)
    assert copyout.main(["--root", str(volume), "--dest", str(volume / "out"), "--list", listing]) == 2
    assert not (volume / "out").exists()
    abs_list = write_list(tmp_path, [str(volume / "Users" / "bob" / "report.doc")])
    assert copyout.main(["--dest", str(volume / "Users" / "bob" / "copies"), "--list", abs_list]) == 2
    assert "refusing" in capsys.readouterr().err
    assert copyout.main(["--root", str(tmp_path / "missing"), "--dest", str(tmp_path / "o"), "--list", listing]) == 2


def test_refuses_same_mounted_volume(volume, tmp_path, monkeypatch):
    monkeypatch.setattr(copyout, "EXTERNAL_MOUNT_PREFIXES", (str(tmp_path),))
    monkeypatch.setenv("SystemDrive", "Q:")  # Windows: tmp_path's drive is then not the system one
    monkeypatch.setattr(copyout, "mount_point", lambda path: str(tmp_path))
    listing = write_list(tmp_path, [str(volume / "Users" / "bob" / "report.doc")])
    assert copyout.main(["--dest", str(tmp_path / "elsewhere"), "--list", listing]) == 2
    assert copyout.main(["--dest", str(tmp_path / "elsewhere"), "--list", listing, "--allow-same-volume"]) == 0


def test_missing_source_and_hash_mismatch(volume, tmp_path, monkeypatch, capsys):
    dest = tmp_path / "out"
    listing = write_list(tmp_path, ["/Users/nobody/gone.doc", "/Users/bob/report.doc"])
    assert copyout.main(["--root", str(volume), "--dest", str(dest), "--list", listing]) == 1
    assert "FAILED /Users/nobody/gone.doc" in capsys.readouterr().err
    monkeypatch.setattr(copyout, "sha256_file", lambda path: "0" * 64)
    with pytest.raises(ValueError):
        copyout.copy_verified(str(volume / "Users" / "bob" / "report.doc"), str(tmp_path / "x" / "copy.doc"))
    assert not (tmp_path / "x" / "copy.doc.part").exists()


def test_progress_and_helpers(volume, tmp_path, monkeypatch):
    ticks = iter(range(1000))  # a clock that always advances (Windows monotonic has 15 ms steps)
    monkeypatch.setattr(copyout.time, "monotonic", lambda: float(next(ticks)))
    err = io.StringIO()
    job = copyout.Job("/a", str(volume / "Users" / "bob" / "report.doc"), str(tmp_path / "p" / "a"))
    stats = copyout.run_jobs([job], {}, io.StringIO(), progress=1e-9, err=err)
    assert stats["copied"] == 1 and "copyout: 1 copied" in err.getvalue()
    assert copyout.mount_point(str(tmp_path))
    assert copyout.flat_name("/", set()) == "unnamed"


def test_stdin_list(volume, tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "stdin", io.StringIO("/Users/bob/report.doc\n"))
    assert copyout.main(["--root", str(volume), "--dest", str(tmp_path / "s"), "--manifest",
                         str(tmp_path / "m.tsv")]) == 0
    assert (tmp_path / "s" / "Users" / "bob" / "report.doc").exists() and (tmp_path / "m.tsv").exists()


def test_help_runs_isolated():
    script = os.path.join(os.path.dirname(copyout.__file__), "copyout.py")
    proc = subprocess.run([sys.executable, "-I", script, "--help"], capture_output=True, text=True, check=False)
    assert proc.returncode == 0 and "--flat" in proc.stdout


def test_external_mount_classification(monkeypatch):
    monkeypatch.setattr(copyout.os, "name", "posix")  # mount prefixes; drives are tested below
    monkeypatch.setattr(copyout, "mount_point", lambda path: "/Volumes/OLD")
    assert copyout.external_mount("/Volumes/OLD/a.doc") == "/Volumes/OLD"
    monkeypatch.setattr(copyout, "mount_point", lambda path: "/")
    assert copyout.external_mount("/home/alice/a.doc") is None


def test_external_mount_classification_windows_drives(monkeypatch: pytest.MonkeyPatch) -> None:
    """On Windows any drive other than the system drive is an attached (evidence) disk."""
    monkeypatch.setattr(copyout.os, "name", "nt")
    monkeypatch.setenv("SystemDrive", "C:")
    monkeypatch.setattr(copyout, "mount_point", lambda path: "E:\\")
    assert copyout.external_mount("E:\\Users\\a.doc") == "E:\\"
    monkeypatch.setattr(copyout, "mount_point", lambda path: "c:\\")
    assert copyout.external_mount("c:\\work\\a.doc") is None


def test_inside_handles_different_drives(monkeypatch):
    def cross_drive(paths):
        raise ValueError("Paths don't have the same drive")
    monkeypatch.setattr(copyout.os.path, "commonpath", cross_drive)
    assert copyout.inside("C:/out", "E:/") is False


def tree_state(root: Path) -> list:
    """Return (path, inode, bytes) of everything below root, to prove it is untouched."""
    return sorted((str(p), p.stat().st_ino, p.read_bytes() if p.is_file() else b"") for p in root.rglob("*"))


def test_parent_refs_never_write_into_the_evidence(volume, tmp_path, capsys):
    before = tree_state(volume)
    rel = "/../" + volume.name
    listing = write_list(tmp_path, [rel + "/Users/bob/report.doc", rel + "/NEW/x.doc", "\\..\\vol\\Users\\bob\\report.doc",
                                    "/Users/alice/Documents/report.doc"])
    assert copyout.main(["--root", str(volume), "--dest", str(tmp_path / "out"), "--list", listing]) == 1
    err = capsys.readouterr().err
    assert err.count("refused: listed path has a '..' component") == 3
    assert tree_state(volume) == before and not (volume / "NEW").exists()
    assert (tmp_path / "out" / "Users" / "alice" / "Documents" / "report.doc").exists()


def test_manifest_destinations_outside_dest_are_refused(volume, tmp_path, capsys):
    dest = tmp_path / "out"
    dest.mkdir()
    victim = volume / "Users" / "bob" / "report.doc"
    before = tree_state(volume)
    (dest / "manifest.tsv").write_text(tsv.header(copyout.MANIFEST_COLUMNS) + tsv.format_row(
        ["0" * 64, 1, "", "/Users/alice/Documents/report.doc", str(victim)]))
    listing = write_list(tmp_path, ["/Users/alice/Documents/report.doc"])
    assert copyout.main(["--root", str(volume), "--dest", str(dest), "--list", listing]) == 1
    assert "target falls outside --dest" in capsys.readouterr().err
    assert tree_state(volume) == before


def test_missing_source_creates_no_folders(tmp_path):
    with pytest.raises(OSError):
        copyout.copy_verified(str(tmp_path / "nope.doc"), str(tmp_path / "new" / "deep" / "nope.doc"))
    assert not (tmp_path / "new").exists()


def test_source_named_like_the_manifest_does_not_replace_it(volume, tmp_path, capsys):
    work = tmp_path / "work1"
    listing = write_list(tmp_path, LISTED[:2])
    assert copyout.main(["--root", str(volume), "--dest", str(work), "--list", listing]) == 0
    delivered = [str(p) for p in sorted(work.rglob("*")) if p.is_file()]
    assert any(p.endswith("manifest.tsv") for p in delivered)
    second = write_list(tmp_path, delivered)
    deliver = tmp_path / "deliver"
    assert copyout.main(["--dest", str(deliver), "--list", second]) == 0
    rows = manifest_rows(deliver / "manifest.tsv")
    assert len(rows) == 3 and all(r[4].startswith(str(deliver)) for r in rows)
    renamed = [r[4] for r in rows if r[3].endswith("manifest.tsv")]
    assert renamed and os.path.basename(renamed[0]).startswith("manifest__")
    assert copyout.refuse_target(str(deliver / "manifest.tsv"), "/x", str(deliver), None,
                                 str(deliver / "manifest.tsv")) == "target is the manifest"
    assert copyout.refuse_target(str(deliver / "a"), str(deliver / "a"), str(deliver), None,
                                 str(deliver / "m.tsv")) == "target is the source itself"
    assert copyout.refuse_target(str(volume / "a"), "/x", str(volume), str(volume), "") == \
        "target falls inside --root"


def test_list_entry_keeps_existing_windows_paths():
    existing = {"E:\\work\\new\\table.doc"}.__contains__
    assert copyout.list_entry("E:\\work\\new\\table.doc\r\n", existing) == "E:\\work\\new\\table.doc"
    assert copyout.list_entry("/a\\tb.doc\n", lambda p: False) == "/a\tb.doc"


def test_missing_list_and_unwritable_dest(volume, tmp_path, capsys):
    assert copyout.main(["--dest", str(tmp_path / "o"), "--list", str(tmp_path / "nope.txt")]) == 2
    assert "cannot read --list" in capsys.readouterr().err
    blocker = tmp_path / "file"
    blocker.write_text("x")
    listing = write_list(tmp_path, LISTED[:1])
    assert copyout.main(["--root", str(volume), "--dest", str(blocker / "sub"), "--list", listing]) == 1
    assert "cannot write" in capsys.readouterr().err
    assert copyout.main(["--root", str(volume), "--dest", str(tmp_path / "o"), "--list", listing,
                         "--manifest", str(volume / "m.tsv")]) == 2


def _atts(tmp_path: Path):
    """An attachment folder and map: one scan in two mails, one file whose name lacks an extension."""
    atts = tmp_path / "atts"
    atts.mkdir()
    (atts / "0123456789abcdef.pdf").write_bytes(b"%PDF scan")
    (atts / "fedcba9876543210.tif").write_bytes(b"II*\x00")
    amap = tmp_path / "atts-map.tsv"
    amap.write_text(
        "#file\tsha256\tbytes\tmail_date\tsubject\toriginal_name\tmail_path\n"
        "0123456789abcdef.pdf\tx\t9\t2011-03-17 09:30:00\tFwd: receipt\treceipt.pdf\t/w/eml/b.eml\n"
        "0123456789abcdef.pdf\tx\t9\t2011-03-14 08:00:00\treceipt\treceipt.pdf\t/w/eml/a.eml\n"
        f"fedcba9876543210.tif\ty\t4\t\tscan\t{tsv.escape('C:/scans/SCAN0101'.replace('/', chr(92)))}\t/w/eml/c.eml\n")
    return atts, amap


def test_name_from_map_dates_names_and_origin(tmp_path, capsys):
    atts, amap = _atts(tmp_path)
    lst = tmp_path / "found.txt"
    lst.write_text(f"{atts}/0123456789abcdef.pdf\n{atts}/fedcba9876543210.tif\n")
    dest = tmp_path / "deliver"
    argv = ["--list", str(lst), "--dest", str(dest), "--flat", "--name-from-map", str(amap), "--progress", "0"]
    assert copyout.main(argv) == 0
    assert (dest / "2011-03-14 receipt.pdf").read_bytes() == b"%PDF scan"
    assert (dest / "SCAN0101.tif").exists()
    rows = manifest_rows(dest / "manifest.tsv")
    assert [os.path.basename(r[4]) for r in rows] == ["2011-03-14 receipt.pdf", "SCAN0101.tif"]
    assert [r[5] for r in rows] == ["/w/eml/a.eml", "/w/eml/c.eml"]
    assert rows[0][3] == f"{atts}/0123456789abcdef.pdf"


def test_list_second_column_names_the_copy(tmp_path, volume):
    lst = tmp_path / "found.txt"
    lst.write_text(tsv.escape("/Users/alice/Documents/report.doc") + "\t2004-03-10 Report: final/v2.doc\n"
                   + "/Users/bob/report.doc\n")
    dest = tmp_path / "deliver"
    assert copyout.main(["--root", str(volume), "--list", str(lst), "--dest", str(dest), "--progress", "0"]) == 0
    assert (dest / "Users" / "alice" / "Documents" / "2004-03-10 Report final v2.doc").read_bytes() == b"report body"
    assert (dest / "Users" / "bob" / "report.doc").exists()


def test_name_collisions_get_a_suffix_and_bad_map_is_usage_error(tmp_path):
    atts, amap = _atts(tmp_path)
    (atts / "1111111111111111.pdf").write_bytes(b"other")
    lst = tmp_path / "found.txt"
    lst.write_text(f"{atts}/0123456789abcdef.pdf\tsame.pdf\n{atts}/1111111111111111.pdf\tsame.pdf\n")
    dest = tmp_path / "deliver"
    assert copyout.main(["--list", str(lst), "--dest", str(dest), "--flat", "--progress", "0"]) == 0
    names = sorted(p.name for p in dest.iterdir() if p.name != "manifest.tsv")
    assert names[0] == "same.pdf" and names[1].startswith("same__") and names[1].endswith(".pdf")
    assert copyout.main(["--list", str(lst), "--dest", str(dest), "--name-from-map", str(tmp_path / "no.tsv")]) == 2


def test_safe_file_name_and_map_rows():
    assert copyout.safe_file_name(' a/b\\c:*?"<>|.pdf ') == "a b c .pdf"
    assert copyout.safe_file_name("..") == ""
    assert copyout.safe_file_name("con.pdf") == "_con.pdf" and copyout.safe_file_name("Console") == "Console"
    names = copyout.delivery_names([("/x/0123456789abcdef.pdf", ""), ("/y/plain.doc", "")],
                                   {"0123456789abcdef.pdf": ("2011-03-14 r.pdf", "/m.eml")})
    assert names == {"/x/0123456789abcdef.pdf": ("2011-03-14 r.pdf", "/m.eml")}
