"""Tests for lwds.tsv and lwds.deps."""
from __future__ import annotations

import io

import pytest

from lwds import deps, tsv


@pytest.mark.parametrize("value", ["plain", "a\tb", "line\nbreak", "back\\slash", "cr\r", ""])
def test_escape_roundtrip(value):
    assert tsv.unescape(tsv.escape(value)) == value


def test_rows_skip_header_and_blank():
    buf = io.StringIO(tsv.header(["a", "b"]) + tsv.format_row(["x\ty", 2]) + "\n")
    assert list(tsv.read_rows(buf)) == [["x\ty", "2"]]


def test_rows_of_a_crlf_file_lose_the_cr() -> None:
    """Lists and inventories saved by Notepad or PowerShell end lines in CRLF."""
    buf = io.StringIO("#a\tb\r\nx\t/w/a.pst\r\n\r\ny\tcr\\r\r\n", newline="")
    assert list(tsv.read_rows(buf)) == [["x", "/w/a.pst"], ["y", "cr\r"]]


@pytest.mark.parametrize("line,existing,expected", [
    ("/a/plain.doc\n", set(), "/a/plain.doc"),
    ("/a\\tb.doc\n", set(), "/a\tb.doc"),
    ("E:\\work\\new\\t.doc\r\n", {"E:\\work\\new\\t.doc"}, "E:\\work\\new\\t.doc"),
])
def test_list_entry_posix(monkeypatch: pytest.MonkeyPatch, line: str, existing: set, expected: str) -> None:
    """Elsewhere a raw line is kept only when that path exists; otherwise it is decoded."""
    monkeypatch.setattr(tsv.os, "name", "posix")
    assert tsv.list_entry(line, existing.__contains__) == expected


@pytest.mark.parametrize("line,existing,expected", [
    # escaped by a tool: the decoded path wins even though Windows also finds the doubled form
    ("C:\\\\w\\\\a.pdf\n", {"C:\\w\\a.pdf", "C:\\\\w\\\\a.pdf"}, "C:\\w\\a.pdf"),
    ("C:\\\\w\\\\gone.pdf\n", set(), "C:\\w\\gone.pdf"),
    # hand-made: '\U' is no escape pair, so the line is raw even when the file is missing
    ("C:\\Users\\x\\gone.pdf\r\n", set(), "C:\\Users\\x\\gone.pdf"),
    ("C:\\new\\table.txt\n", {"C:\\new\\table.txt"}, "C:\\new\\table.txt"),
    ("C:\\new\\table.txt\n", set(), "C:\new\table.txt"),
    ("C:\\x\\", set(), "C:\\x\\"),
])
def test_list_entry_windows(monkeypatch: pytest.MonkeyPatch, line: str, existing: set, expected: str) -> None:
    """On Windows the decoded path wins when it exists; invalid escape pairs mean a raw line."""
    monkeypatch.setattr(tsv.os, "name", "nt")
    assert tsv.list_entry(line, existing.__contains__) == expected


def test_write_rows_counts():
    out = io.StringIO()
    assert tsv.write_rows(out, [[1, None], ["z"]]) == 2
    assert out.getvalue() == "1\t\nz\n"


def test_install_hint_names_tool():
    assert "readpst" in deps.install_hint("readpst")
    assert deps.os_key() in {"macos", "linux", "windows"}


def test_install_hints_never_name_a_missing_homebrew_formula():
    """Homebrew has no libpff formula; no hint may tell the user to install it."""
    for _purpose, commands in deps.TOOLS.values():
        assert "brew install libpff" not in commands.get("macos", "")


def test_pffexport_hint_on_macos_points_to_readpst(monkeypatch):
    monkeypatch.setattr(deps.platform, "system", lambda: "Darwin")
    assert "brew install libpst" in deps.install_hint("pffexport")


def test_require_missing_tool_raises():
    with pytest.raises(RuntimeError, match="not found"):
        deps.require("definitely-not-a-tool-xyz")
