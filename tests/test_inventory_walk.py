"""Tests for inventory_walk.py."""
from __future__ import annotations

import io
import os
import subprocess
import sys
from pathlib import Path

import pytest

import find_files
import inventory_walk
from lwds import tsv

# Windows names cannot hold a tab; elsewhere the odd name exercises TSV escaping.
ODD_NAME = "Lease copy.doc" if os.name == "nt" else "Lease\tcopy.doc"


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    root = tmp_path / "vol"
    (root / "Users" / "alice" / "Documents").mkdir(parents=True)
    (root / "Users" / "alice" / "Documents" / ODD_NAME).write_bytes(b"x" * 10)
    (root / "Users" / "alice" / "notes.txt").write_text("hello")
    (root / "Empty").mkdir()
    os.utime(root / "Users" / "alice" / "notes.txt", (1078920000, 1078920000))  # 2004-03-10 12:00 UTC
    (root / "Users" / "loop").symlink_to(root / "Users")
    return root


def rows_of(text: str) -> list:
    return list(tsv.read_rows(io.StringIO(text)))


def test_inventory_rows_and_symlinks(tree, capsys, tmp_path):
    out = tmp_path / "inv.tsv"
    assert inventory_walk.main([str(tree), "--out", str(out), "--progress", "0"]) == 0
    text = out.read_text(encoding="utf-8")
    assert text.startswith("#state\tkind\tsize\tmtime_utc\tctime_utc\tref\tpath\n")
    rows = rows_of(text)
    paths = [r[6] for r in rows]
    assert sorted(paths) == ["/Empty", "/Users", "/Users/alice", "/Users/alice/Documents",
                             f"/Users/alice/Documents/{ODD_NAME}", "/Users/alice/notes.txt"]
    notes = rows[paths.index("/Users/alice/notes.txt")]
    assert notes[:4] == ["ok", "f", "5", "2004-03-10 12:00:00"] and notes[5] == ""
    assert rows[1][1] == "d" and rows[1][2] == "0"
    err = capsys.readouterr().err
    assert "symlinks skipped 1" in err and "errors 0" in err
    # the output feeds find_files directly
    assert find_files.main([str(out), "--ext", "doc"]) == 0
    assert tsv.escape(ODD_NAME) in capsys.readouterr().out


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs POSIX permissions as non-root")
def test_permission_errors_are_counted(tree, capsys):
    locked = tree / "Users" / "alice" / "Documents"
    locked.chmod(0)
    try:
        assert inventory_walk.main([str(tree), "--progress", "0"]) == 0
    finally:
        locked.chmod(0o755)
    captured = capsys.readouterr()
    assert "error: /Users/alice/Documents" in captured.err and "errors 1" in captured.err
    assert "/Users/alice/notes.txt" in captured.out


def test_refuses_out_inside_root(tree, capsys):
    assert inventory_walk.main([str(tree), "--out", str(tree / "inv.tsv")]) == 2
    assert not (tree / "inv.tsv").exists()
    assert inventory_walk.main([str(tree / "missing")]) == 2


def test_progress_lines(tree, monkeypatch):
    ticks = iter(range(1000))  # a clock that always advances (Windows monotonic has 15 ms steps)
    monkeypatch.setattr(inventory_walk.time, "monotonic", lambda: float(next(ticks)))
    err = io.StringIO()
    count = inventory_walk.inventory(str(tree), io.StringIO(), inventory_walk.WalkStats(), progress=1e-9, err=err)
    assert count == 6 and "inventory_walk: " in err.getvalue()


def test_loop_and_other_fs_guards(tree, monkeypatch):
    stats = inventory_walk.WalkStats()
    root_st = os.stat(tree)
    entries = list(inventory_walk.walk(str(tree), stats))
    assert stats.loops == 0 and len(entries) == 6

    class FakeStat:
        def __init__(self, st, dev):
            self._st, self.st_dev = st, dev

        def __getattr__(self, name):
            return getattr(self._st, name)

    original = os.scandir

    def scandir(path):
        it = original(path)

        class Wrapper:
            def __enter__(self):
                return [Entry(e) for e in it.__enter__()]

            def __exit__(self, *exc):
                return it.__exit__(*exc)
        return Wrapper()

    class Entry:
        def __init__(self, entry):
            self._e, self.name, self.path = entry, entry.name, entry.path

        def stat(self, follow_symlinks=True):
            st = self._e.stat(follow_symlinks=follow_symlinks)
            if self.name == "Empty":
                return FakeStat(st, root_st.st_dev + 1)
            if self.name == "alice":
                return FakeStat(os.stat(tree), root_st.st_dev)  # same inode as root: a loop
            return st

    monkeypatch.setattr(inventory_walk.os, "scandir", scandir)
    # keep the fake stats: on Windows dir_identity would re-stat the real folders
    real_identity = inventory_walk.dir_identity
    monkeypatch.setattr(inventory_walk, "dir_identity", lambda entry, st: st if isinstance(st, FakeStat)
                        else real_identity(entry, st))
    stats = inventory_walk.WalkStats()
    paths = [p for _, p, _ in inventory_walk.walk(str(tree), stats)]
    assert paths == ["/Users"] and stats.other_fs == 1 and stats.loops == 1
    stats = inventory_walk.WalkStats()
    paths = [p for _, p, _ in inventory_walk.walk(str(tree), stats, cross_mounts=True)]
    assert "/Empty" in paths


def test_utc_and_birth_time():
    assert inventory_walk.utc(None) == "" and inventory_walk.utc(1e20) == ""
    assert inventory_walk.utc(0) == "1970-01-01 00:00:00"
    st = os.stat(__file__)
    assert inventory_walk.birth_time(st) is None or inventory_walk.birth_time(st) > 0


def test_stat_error_is_counted(tree, monkeypatch):
    original = os.scandir

    class Bad:
        name, path = "bad", "/nowhere/bad"

        def stat(self, follow_symlinks=True):
            raise PermissionError(13, "Permission denied")

    def scandir(path):
        class Wrapper:
            def __enter__(self):
                return [Bad()]

            def __exit__(self, *exc):
                return False
        return Wrapper() if path == str(tree) else original(path)

    monkeypatch.setattr(inventory_walk.os, "scandir", scandir)
    stats = inventory_walk.WalkStats()
    assert list(inventory_walk.walk(str(tree), stats)) == []
    assert stats.errors == 1 and "Permission denied" in stats.error_samples[0]


def test_help_runs_isolated():
    script = os.path.join(os.path.dirname(inventory_walk.__file__), "inventory_walk.py")
    proc = subprocess.run([sys.executable, "-I", script, "--help"], capture_output=True, text=True, check=False)
    assert proc.returncode == 0 and "Example" in proc.stdout


def test_inside_handles_different_drives(monkeypatch):
    def cross_drive(paths):
        raise ValueError("Paths don't have the same drive")
    monkeypatch.setattr(inventory_walk.os.path, "commonpath", cross_drive)
    assert inventory_walk._inside("C:/out", "E:/") is False


class ZeroDevStat:
    """A stat result as os.DirEntry.stat() gives it on Windows: st_dev and st_ino are 0."""

    def __init__(self, st: os.stat_result, attributes: int = 0) -> None:
        self._st, self.st_dev, self.st_ino, self.st_file_attributes = st, 0, 0, attributes

    def __getattr__(self, name: str):
        return getattr(self._st, name)


def windows_like_scandir(junction: str = ""):
    """Return an os.scandir replacement whose entries report st_dev/st_ino 0 (and one junction)."""
    original = os.scandir

    class Entry:
        def __init__(self, entry: os.DirEntry) -> None:
            self._e, self.name, self.path = entry, entry.name, entry.path

        def stat(self, follow_symlinks: bool = True):
            attributes = inventory_walk.FILE_ATTRIBUTE_REPARSE_POINT if self.name == junction else 0
            return ZeroDevStat(self._e.stat(follow_symlinks=follow_symlinks), attributes)

    class Wrapper:
        def __init__(self, path: str) -> None:
            self._it = original(path)

        def __enter__(self):
            return [Entry(e) for e in self._it.__enter__()]

        def __exit__(self, *exc):
            return self._it.__exit__(*exc)
    return Wrapper


def test_windows_zero_st_dev_still_descends(tree, monkeypatch):
    monkeypatch.setattr(inventory_walk.os, "scandir", windows_like_scandir())
    stats = inventory_walk.WalkStats()
    paths = [p for _, p, _ in inventory_walk.walk(str(tree), stats)]
    assert f"/Users/alice/Documents/{ODD_NAME}" in paths and "/Users/alice/notes.txt" in paths
    assert stats.other_fs == 0 and stats.loops == 0


def test_windows_junction_is_not_followed(tree, monkeypatch):
    monkeypatch.setattr(inventory_walk.os, "scandir", windows_like_scandir(junction="Documents"))
    stats = inventory_walk.WalkStats()
    paths = [p for _, p, _ in inventory_walk.walk(str(tree), stats)]
    assert "/Users/alice/Documents" not in paths and "/Users/alice/notes.txt" in paths
    assert stats.symlinks == 2  # the junction and the POSIX symlink 'loop'


def test_dir_identity_error_is_counted(tree, monkeypatch):
    monkeypatch.setattr(inventory_walk.os, "scandir", windows_like_scandir())

    def denied(path):
        raise PermissionError(13, "Permission denied")
    monkeypatch.setattr(inventory_walk.os, "lstat", denied)
    stats = inventory_walk.WalkStats()
    assert [p for _, p, _ in inventory_walk.walk(str(tree), stats)] == []
    assert stats.errors == 2  # Empty and Users
