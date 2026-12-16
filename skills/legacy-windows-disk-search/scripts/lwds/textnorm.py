"""Text normalisation and OCR-tolerant search patterns.

All matching happens on folded text: lowercase, no diacritics, whitespace runs collapsed to one
space (see prepare()). Fuzzy patterns are built from bounded character classes and at most one
optional separator between letters, with no nested or unbounded quantifiers, so the regex engine
stays linear even on adversarial OCR noise.
"""
from __future__ import annotations

import heapq
import re
import sys
import unicodedata
from dataclasses import dataclass
from typing import Iterable, Iterator, List, Optional, Sequence, Tuple, Union

_WS = re.compile(r"\s+")


def _combining_classes() -> Tuple["re.Pattern[str]", "re.Pattern[str]"]:
    """Return regexes for combining marks in the BMP and above it (one pass at import, ~10 ms).

    The BMP class compiles to a bitmap, so stripping marks stays fast on large texts.
    """
    bmp: List[str] = []
    astral: List[str] = []
    start = None
    for code in range(0x30001):
        marked = code < 0x30000 and unicodedata.combining(chr(code))
        if marked and start is None:
            start = code
        elif not marked and start is not None:
            (bmp if code <= 0x10000 else astral).append(f"{re.escape(chr(start))}-{re.escape(chr(code - 1))}")
            start = None
    return re.compile("[" + "".join(bmp) + "]+"), re.compile("[" + "".join(astral) + "]+")


_COMBINING, _COMBINING_ASTRAL = _combining_classes()
_ASTRAL = re.compile("[\U00010000-\U0010FFFF]+")
# Letters NFKD does not decompose.
_EXTRA_PAIRS = (("ø", "o"), ("đ", "d"), ("ł", "l"), ("æ", "ae"), ("œ", "oe"), ("ħ", "h"), ("ı", "i"))
_EXTRA_CHARS = re.compile("[" + "".join(c for c, _ in _EXTRA_PAIRS) + "]")


# Single-letter OCR confusions (applied to folded text).
_CLASSES = {
    "i": "[il1|!]", "l": "[il1|!]", "1": "[il1|!]", "|": "[il1|!]", "!": "[il1|!]",
    "o": "[o0qa]", "0": "[o0]", "q": "[qo]", "a": "[ao]",
    "s": "[s5]", "5": "[s5]", "e": "[ec]", "c": "[ce]", "u": "[uv]", "v": "[vu]",
}
# Multi-letter confusions: unit -> alternation. Checked before single letters.
_MULTI = {"rn": "(?:rn|m)", "cl": "(?:cl|d)", "m": "(?:m|rn)", "d": "(?:d|cl)"}
# Between letters: nothing, one space, or a line-break hyphen ('-' or '- ' once collapsed).
_GAP = "(?:-? ?)"
# Between words of a multi-word term: one separator character (space, underscore, dot, hyphen).
_WORD_SEP = "[ _.-]?"

FUZZY_MIN_LEN = 4
"""Words shorter than this stay exact even in fuzzy mode (short fuzzy words flood results)."""

RAW_PREFIX = "re:"
"""A term starting with this prefix is used as a raw regex over folded text."""


def fold(text: str) -> str:
    """Return text lowercased (casefold) with diacritics removed.

    Args:
        text: Any unicode string.

    Returns:
        Folded string, e.g. 'Ação Ñandú' -> 'acao nandu'.
    """
    if text.isascii():
        return text.lower()  # casefold == lower for ASCII; avoids copies of large texts
    folded = _COMBINING.sub("", unicodedata.normalize("NFKD", text.casefold()))
    if _ASTRAL.search(folded):  # the astral class is slow to scan: apply it to astral runs only
        folded = _ASTRAL.sub(lambda m: _COMBINING_ASTRAL.sub("", m.group(0)), folded)
    if _EXTRA_CHARS.search(folded):
        for char, repl in _EXTRA_PAIRS:  # str.replace is much faster than translate on large texts
            folded = folded.replace(char, repl)
    return folded


def prepare(text: str) -> str:
    """Fold text and collapse every whitespace run to a single space."""
    return _WS.sub(" ", fold(text))


def _fuzzy_units(word: str) -> List[str]:
    """Split a folded word into regex units, one per letter or multi-letter confusion."""
    units: List[str] = []
    i = 0
    while i < len(word):
        pair = word[i:i + 2]
        if len(pair) == 2 and pair in _MULTI:
            units.append(_MULTI[pair])
            i += 2
            continue
        ch = word[i]
        units.append(_MULTI.get(ch) or _CLASSES.get(ch) or re.escape(ch))
        i += 1
    return units


def fuzzy(word: str) -> str:
    """Return a regex matching word in folded text despite common OCR confusions.

    Tolerates i/l/1/|/!, o/0/q/a, s/5, e/c, u/v, rn<->m, cl<->d and one optional space or
    line-break hyphen between letters. Words shorter than FUZZY_MIN_LEN are matched exactly.

    Args:
        word: A single word (folded internally).

    Returns:
        Regex source string (no groups that capture).
    """
    folded = fold(word).strip()
    if len(folded) < FUZZY_MIN_LEN:
        return re.escape(folded)
    return _GAP.join(_fuzzy_units(folded))


def term_regex(term: str, fuzzy_mode: bool = False) -> str:
    """Return the regex source for one search term (words joined by an optional separator)."""
    if term.startswith(RAW_PREFIX):
        return term[len(RAW_PREFIX):]
    words = prepare(term).split()
    if not words:
        raise ValueError(f"empty search term: {term!r}")
    parts = [fuzzy(w) if fuzzy_mode else re.escape(w) for w in words]
    return _WORD_SEP.join(parts)


@dataclass(frozen=True)
class Terms:
    """A compiled set of labelled terms.

    `regex` is one alternation (group tN = labels[N]) for quick any-match tests; `singles` holds
    one regex per term so overlapping terms ('contract', 'contract renewal') are each found.
    """

    regex: "re.Pattern[str]"
    labels: Tuple[str, ...]
    singles: Tuple["re.Pattern[str]", ...] = ()

    def label_of(self, match: "re.Match[str]") -> str:
        """Return the label of the term that produced a match of `regex`."""
        name = match.lastgroup or "t0"
        return self.labels[int(name[1:])]

    def finditer(self, text: str) -> Iterator[Tuple[str, "re.Match[str]"]]:
        """Yield (label, match) for every hit of every term in prepared text, in text order.

        Hits of one term never overlap each other; hits of different terms may.
        """
        if not self.singles:
            for match in self.regex.finditer(text):
                yield self.label_of(match), match
            return
        streams = [_keyed(rx, index, text) for index, rx in enumerate(self.singles)]
        for _start, index, match in heapq.merge(*streams):
            yield self.labels[index], match

    def labels_in(self, text: str) -> List[str]:
        """Return the sorted distinct labels found in prepared text."""
        if not self.singles:
            return sorted({label for label, _ in self.finditer(text)})
        return sorted({label for label, rx in zip(self.labels, self.singles) if rx.search(text)})


def _keyed(rx: "re.Pattern[str]", index: int, text: str) -> Iterator[Tuple[int, int, "re.Match[str]"]]:
    """Yield (start, term index, match) so hits of several terms merge in text order."""
    for match in rx.finditer(text):
        yield match.start(), index, match


def compile_terms(terms: Iterable[str], fuzzy: bool = False) -> Terms:  # noqa: A002
    """Compile terms into one regex with a named group per term, plus one regex per term.

    Args:
        terms: Search terms; plain words/phrases, or 're:<regex>' for a raw regex.
        fuzzy: Build OCR-tolerant patterns for plain terms.

    Returns:
        A Terms object; search it over prepare()d text.

    Raises:
        ValueError: If no terms are given or a raw regex is invalid.
    """
    labels: List[str] = []
    sources: List[str] = []
    for term in terms:
        term = term.strip()
        if not term:
            continue
        sources.append(term_regex(term, fuzzy))
        labels.append(term)
    if not labels:
        raise ValueError("no search terms given")
    try:
        singles = tuple(re.compile(src) for src in sources)
        regex = re.compile("|".join(f"(?P<t{i}>{src})" for i, src in enumerate(sources)))
    except re.error as exc:
        raise ValueError(f"invalid term regex: {exc}") from exc
    return Terms(regex=regex, labels=tuple(labels), singles=singles)


WINDOW = 4 * 1024 * 1024
"""Characters prepared at a time by prepared_windows() (bounds memory on huge texts)."""
OVERLAP = 4096
"""Characters a window reads past its end so terms crossing the border are still found."""


def prepared_windows(text: str, size: int = WINDOW, overlap: int = OVERLAP) -> Iterator[Tuple[str, int]]:
    """Yield (prepared window, core length) over text, cut at whitespace where possible.

    A match belongs to a window when it starts before core length (-1 = the whole window);
    matches starting later are found again by the next window, so each is kept exactly once.
    """
    start = 0
    while True:
        if len(text) - start <= size + overlap:
            yield prepare(text[start:] if start else text), -1
            return
        cut = _WS.search(text, start + size, start + 2 * size)
        end = cut.start() if cut else start + size
        core = prepare(text[start:end])
        yield core + prepare(text[end:end + overlap]), len(core)
        start = end


Span = Union["re.Match[str]", Tuple[int, int]]


def snippet(text: str, match: Span, width: int = 80) -> str:
    """Return the match with up to width characters of context each side, on one line.

    Args:
        text: The text the match was found in.
        match: A regex match or a (start, end) span.
        width: Context characters on each side.

    Returns:
        Context with whitespace collapsed and '...' where it was cut.
    """
    start, end = match.span() if hasattr(match, "span") else match  # type: ignore[union-attr]
    left = max(0, start - width)
    right = min(len(text), end + width)
    body = _WS.sub(" ", text[left:right]).strip()
    return ("..." if left > 0 else "") + body + ("..." if right < len(text) else "")


def any_match(terms: Optional[Terms], text: str) -> bool:
    """Return True when terms is None or matches prepared text."""
    return terms is None or terms.regex.search(text) is not None


def split_terms(values: Sequence[str]) -> List[str]:
    """Flatten repeated CLI values; commas separate terms unless the term is a raw regex."""
    out: List[str] = []
    for value in values:
        if value.startswith(RAW_PREFIX):
            out.append(value)
        else:
            out.extend(v.strip() for v in value.split(",") if v.strip())
    return out


def utf8_stdio() -> None:
    """Make stdout UTF-8 with LF line ends and stdin UTF-8, whatever the console code page.

    Unencodable characters (lone surrogates) are written as backslash escapes instead of aborting
    a long run; streams replaced by tests (StringIO) are left alone.
    """
    out = getattr(sys.stdout, "reconfigure", None)
    if out is not None:
        out(encoding="utf-8", errors="backslashreplace", newline="\n")
    inp = getattr(sys.stdin, "reconfigure", None)
    if inp is not None:
        try:
            inp(encoding="utf-8", errors="surrogateescape")
        except (OSError, ValueError):  # pragma: no cover - stdin already read or closed
            pass


WINDOWS_RESERVED = frozenset(["CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"]
                             + [f"{dev}{n}" for dev in ("COM", "LPT") for n in "123456789"])
"""File names that open a device on Windows, with or without an extension."""


def windows_reserved(name: str) -> bool:
    """Return True when name (one path component) is a Windows device name such as NUL or com1.txt."""
    return name.split(".", 1)[0].rstrip(" ").upper() in WINDOWS_RESERVED


__all__ = ["FUZZY_MIN_LEN", "RAW_PREFIX", "Terms", "WINDOWS_RESERVED", "any_match", "compile_terms",
           "fold", "fuzzy", "prepare", "prepared_windows", "snippet", "split_terms", "term_regex",
           "utf8_stdio", "windows_reserved"]
