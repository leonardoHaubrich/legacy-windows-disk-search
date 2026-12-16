"""TSV helpers shared by every tool: escaping, header lines and row reading."""
from __future__ import annotations

import io
import os
from typing import Callable, Iterable, Iterator, Sequence, TextIO

_ESC = {"\\": "\\\\", "\t": "\\t", "\n": "\\n", "\r": "\\r"}
_UNESC = {"\\": "\\", "t": "\t", "n": "\n", "r": "\r"}


def escape(value: object) -> str:
    """Return a field value with backslash, tab, newline and CR escaped."""
    text = "" if value is None else str(value)
    if not any(c in text for c in _ESC):
        return text
    return "".join(_ESC.get(c, c) for c in text)


def unescape(field: str) -> str:
    """Reverse escape()."""
    if "\\" not in field:
        return field
    out, i = [], 0
    while i < len(field):
        c = field[i]
        if c == "\\" and i + 1 < len(field):
            out.append(_UNESC.get(field[i + 1], field[i + 1]))
            i += 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def format_row(fields: Sequence[object]) -> str:
    """Return one escaped TSV line (with trailing newline)."""
    return "\t".join(escape(f) for f in fields) + "\n"


def header(columns: Sequence[str]) -> str:
    """Return the header line: '#' followed by tab separated column names."""
    return "#" + "\t".join(columns) + "\n"


def write_rows(out: TextIO, rows: Iterable[Sequence[object]]) -> int:
    """Write rows to out and return how many were written."""
    n = 0
    for row in rows:
        out.write(format_row(row))
        n += 1
    return n


def read_rows(src: TextIO) -> Iterator[list[str]]:
    """Yield unescaped fields of every non-header, non-empty line."""
    for line in src:
        line = line.rstrip("\r\n")  # CRLF files (Notepad, PowerShell) end in a raw CR
        if not line or line.startswith("#"):
            continue
        yield [unescape(f) for f in line.split("\t")]


def list_entry(line: str, exists: Callable[[str], bool]) -> str:
    """Return the path written on one list line (TSV-escaped, or a hand-made Windows path).

    Lists from the tools are escaped; a hand-made list of Windows paths (E:\\work\\new.doc) is
    kept as written when that path exists, so its backslashes are not read as escapes. On Windows,
    where names hold no backslash, tab or newline, the decoded path wins when it exists, and a
    line with a backslash pair escape() never writes (C:\\Users) is a raw path.
    """
    raw = line.rstrip("\r\n")
    if "\\" not in raw:
        return raw
    decoded = unescape(raw)
    if os.name == "nt":
        if exists(decoded):
            return decoded
        return raw if exists(raw) or not _is_escaped(raw) else decoded
    return raw if exists(raw) else decoded


def _is_escaped(text: str) -> bool:
    """Return True when every backslash in text starts a pair that escape() writes."""
    i = 0
    while i < len(text):
        if text[i] == "\\":
            if text[i + 1:i + 2] not in _UNESC:
                return False
            i += 2
        else:
            i += 1
    return True


def open_text(path: str, mode: str = "r") -> TextIO:
    """Open a UTF-8 text file; '-' means stdin/stdout."""
    import sys

    if path == "-":
        return sys.stdin if "r" in mode else sys.stdout
    return io.open(path, mode, encoding="utf-8", errors="replace", newline="\n")
