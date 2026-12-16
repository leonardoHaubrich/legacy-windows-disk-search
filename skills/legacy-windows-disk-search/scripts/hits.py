"""Search TSV outputs (OCR pages, mail index, text hits, any TSV) and print grouped hits.

The layout is detected from the '#' header: OCR output (`path page chars text`, fuzzy matching
by default because OCR text is noisy), the mail index (`date_utc from to cc subject ... path`:
headers, attachment names and the index's own hit labels are searched, and hits are grouped per
mail with date, sender and subject; search mail bodies with textscan.py on the .eml files), text hits (`path page match context`) or
any other TSV (all columns searched). Matching is on folded text (no accents, lowercase).

--exclude drops a hit only when an exclude term overlaps the matched text itself (fuzzy 'lease'
inside 'please'), not when it merely appears nearby; dropped hits are counted on stderr.
The grouped listing folds hits of one file and page that sit within --context characters of each
other (or whose context lines overlap) into one line marked '(+N nearby)'; --tsv lists every hit.

Examples:
  hits.py ocr.tsv -t "lease,inspection" --exclude "please"
  hits.py mail-index.tsv -t "invoice,contract" --all          # mails mentioning both
  hits.py ocr.tsv -t inspection --follow --sentinel ocr.done   # watch a running OCR job
  hits.py ocr.tsv --textless 40                                # pages that may be photos
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import argparse  # noqa: E402
import difflib  # noqa: E402
import time  # noqa: E402
from collections import Counter, OrderedDict  # noqa: E402
from dataclasses import dataclass, field  # noqa: E402
from typing import Callable, Dict, Iterable, Iterator, List, Optional, TextIO, Tuple  # noqa: E402

from lwds import textnorm, tsv  # noqa: E402

HIT_COLUMNS = ("path", "page", "match", "context")
CHUNK = 8 * 1024 * 1024


@dataclass(frozen=True)
class Layout:
    """Where path, page and searchable text live in a TSV row."""

    kind: str
    path_col: int = 0
    page_col: Optional[int] = None
    text_cols: Tuple[int, ...] = ()
    chars_col: Optional[int] = None
    title_cols: Tuple[int, ...] = ()


def detect_layout(header: Optional[str]) -> Layout:
    """Return the Layout for a header line ('#a<TAB>b...'), or the generic layout."""
    cols = [c.strip().lower() for c in header.lstrip("#").rstrip("\r\n").split("\t")] if header else []
    if cols[:4] == ["path", "page", "chars", "text"]:
        return Layout("ocr", 0, 1, (3,), 2)
    if cols[:4] == ["path", "page", "match", "context"]:
        return Layout("hits", 0, 1, (3,))
    if cols and cols[0] == "date_utc" and "subject" in cols and cols[-1] == "path":
        wanted = [cols.index(c) for c in ("from", "to", "cc", "subject", "attachments", "hits") if c in cols]
        title = tuple(cols.index(c) for c in ("date_utc", "from", "subject") if c in cols)
        return Layout("mail", len(cols) - 1, None, tuple(wanted), None, title)
    return Layout("generic")


@dataclass
class Hit:
    """One match inside one TSV row."""

    path: str
    page: str
    label: str
    context: str
    title: str = ""
    row: int = -1
    start: int = -1
    end: int = -1
    merged: int = 0
    labels: List[str] = field(default_factory=list)
    """Labels of the hits folded into this one (merge_nearby), in first-seen order."""
    kind: str = ""
    """Layout kind of the row (only 'hits' rows are folded across rows)."""


def _field(fields: List[str], index: Optional[int]) -> str:
    return fields[index] if index is not None and index < len(fields) else ""


def row_hits(fields: List[str], layout: Layout, terms: textnorm.Terms, exclude: Optional[textnorm.Terms],
             width: int, stats: Optional[Counter] = None, row: int = -1) -> List[Hit]:
    """Return the hits of one row; a hit overlapped by an exclude match is dropped (counted in stats)."""
    if layout.kind == "generic":
        text = " | ".join(fields)
    else:
        text = " | ".join(_field(fields, c) for c in layout.text_cols)
    prepared = textnorm.prepare(text)
    title = " | ".join(_field(fields, c) for c in layout.title_cols)
    hits = []
    spans = [m.span() for _, m in exclude.finditer(prepared)] if exclude is not None else []
    for label, match in terms.finditer(prepared):
        if any(start < match.end() and end > match.start() for start, end in spans):
            if stats is not None:
                stats["excluded"] += 1
            continue
        context = textnorm.snippet(prepared, match, width)
        hits.append(Hit(_field(fields, layout.path_col), _field(fields, layout.page_col), label, context,
                        title, row, match.start(), match.end(), kind=layout.kind))
    return hits


MIN_OVERLAP = 40
"""Characters two context lines must share to count as the same passage (rows without offsets)."""


def _same_passage(kept: Hit, hit: Hit, width: int) -> bool:
    """True when hit repeats kept's passage: close offsets in one row, or (text-hit rows only, which
    hold one hit each) overlapping context lines. Rows of other TSVs are distinct records."""
    if kept.page != hit.page:
        return False
    if hit.row >= 0 and hit.row == kept.row:
        return hit.start <= kept.end + width
    if not (kept.kind == hit.kind == "hits"):
        return False
    a, b = kept.context, hit.context
    need = min(MIN_OVERLAP, len(a) // 2, len(b) // 2)
    match = difflib.SequenceMatcher(None, a, b, autojunk=False).find_longest_match(0, len(a), 0, len(b))
    return need > 0 and match.size >= need


def merge_nearby(hits: List[Hit], width: int) -> List[Hit]:
    """Fold hits of one passage (same page, within width characters) into the first; count the rest."""
    kept: List[Hit] = []
    for hit in hits:
        last = kept[-1] if kept else None
        if last is not None and _same_passage(last, hit, width):
            last.merged += 1
            last.end = max(last.end, hit.end) if hit.row == last.row else last.end
            if hit.label not in last.labels:
                last.labels.append(hit.label)
            continue
        kept.append(Hit(hit.path, hit.page, hit.label, hit.context, hit.title, hit.row, hit.start, hit.end,
                        0, [hit.label], hit.kind))
    return kept


class TsvTail:
    """Reads complete new lines from a growing TSV file and remembers its layout."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.offset = 0
        self.partial = b""
        self.layout: Optional[Layout] = None
        self.rows = 0

    def read_rows(self, final: bool = False) -> Iterator[List[str]]:
        """Yield rows appended since the last call.

        An incomplete last line waits for the next call unless final is True (file is complete).
        """
        try:
            handle = open(self.path, "rb")
        except FileNotFoundError:
            return
        with handle:
            handle.seek(self.offset)
            for chunk in iter(lambda: handle.read(CHUNK), b""):
                self.offset += len(chunk)
                lines = (self.partial + chunk).split(b"\n")
                self.partial = lines.pop()
                yield from self._rows(lines)
        if final and self.partial:
            self.partial, last = b"", self.partial
            yield from self._rows([last])

    def _rows(self, lines: List[bytes]) -> Iterator[List[str]]:
        """Parse complete lines; '#' lines set the layout."""
        for raw in lines:
            line = raw.decode("utf-8", "replace").rstrip("\r")
            if line.startswith("#"):
                if self.layout is None:
                    self.layout = detect_layout(line)
                continue
            if self.layout is None:
                self.layout = detect_layout(None)
            if line:
                yield [tsv.unescape(f) for f in line.split("\t")]


def search_files(tails: Iterable[TsvTail], terms_for: Callable[[Layout], textnorm.Terms],
                 exclude: Optional[textnorm.Terms], width: int, final: bool = True,
                 stats: Optional[Counter] = None) -> Iterator[Hit]:
    """Yield hits from the rows currently available in every tail."""
    for tail in tails:
        for fields in tail.read_rows(final):
            layout = tail.layout or detect_layout(None)
            tail.rows += 1
            yield from row_hits(fields, layout, terms_for(layout), exclude, width, stats, tail.rows)


@dataclass
class Group:
    """Hits of one file or mail, in first-seen order."""

    title: str
    hits: List[Hit] = field(default_factory=list)


def group_hits(hits: Iterable[Hit], all_labels: Optional[Tuple[str, ...]] = None) -> "OrderedDict[str, Group]":
    """Group hits by path; with all_labels, keep only groups where every label occurs."""
    groups: "OrderedDict[str, Group]" = OrderedDict()
    for hit in hits:
        groups.setdefault(hit.path, Group(hit.title)).hits.append(hit)
    if all_labels:
        wanted = set(all_labels)
        return OrderedDict((k, g) for k, g in groups.items() if wanted <= {h.label for h in g.hits})
    return groups


def print_groups(groups: "OrderedDict[str, Group]", out: TextIO, max_per_group: int, width: int = 80) -> int:
    """Print grouped hits: a heading per file/mail, then one line per passage; returns lines printed.

    Hits of one passage (see merge_nearby) share a line ending in '(+N nearby)'.
    """
    lines = 0
    for path, group in groups.items():
        if group.title:
            out.write(f"== {group.title}  ({len(group.hits)} hits)\n   {path}\n")
        else:
            out.write(f"== {path}  ({len(group.hits)} hits)\n")
        passages = merge_nearby(group.hits, width)
        for hit in passages[:max_per_group]:
            page = f"p{hit.page} " if hit.page else ""
            more = f"  (+{hit.merged} nearby)" if hit.merged else ""
            out.write(f"   {page}[{', '.join(hit.labels)}] {hit.context}{more}\n")
            lines += 1
        if len(passages) > max_per_group:
            out.write(f"   ... {len(passages) - max_per_group} more\n")
    return lines


def print_flat(hit: Hit, out: TextIO, as_tsv: bool) -> None:
    """Print one hit on one line (streaming modes)."""
    if as_tsv:
        out.write(tsv.format_row([hit.path, hit.page, hit.label, hit.context]))
    else:
        page = f" p{hit.page}" if hit.page else ""
        title = f" {{{hit.title}}}" if hit.title else ""
        out.write(f"{hit.path}{page}{title} [{hit.label}] {hit.context}\n")
    out.flush()


def textless(tails: Iterable[TsvTail], max_chars: int, out: TextIO) -> Tuple[int, int]:
    """Print OCR pages with fewer than max_chars characters, then the ERROR rows; returns counts."""
    low, errors = [], []
    for tail in tails:
        for fields in tail.read_rows(final=True):
            layout = tail.layout
            if layout is None or layout.kind != "ocr":
                raise ValueError(f"{tail.path}: --textless needs OCR output (#path page chars text)")
            text = _field(fields, 3)
            if text.startswith("ERROR"):
                errors.append(fields)
                continue
            try:
                chars = int(_field(fields, 2) or len(text))
            except ValueError:
                chars = len(text)
            if chars < max_chars:
                low.append((fields[0], _field(fields, 1), chars))
    for path, page, chars in low:
        out.write(tsv.format_row([path, page, chars]))
    if errors:
        out.write("== OCR errors (not textless: the page was never read)\n")
        for fields in errors:
            out.write(tsv.format_row([fields[0], _field(fields, 1), _field(fields, 3)]))
    return len(low), len(errors)


def follow(tails: List[TsvTail], terms_for: Callable[[Layout], textnorm.Terms], exclude: Optional[textnorm.Terms],
           args: argparse.Namespace, out: TextIO, sleep: Callable[[float], None] = time.sleep,
           clock: Callable[[], float] = time.monotonic) -> int:
    """Poll growing files and print new hits until the sentinel exists or the timeout passes."""
    start, count = clock(), 0
    while True:
        finished = bool(args.sentinel and os.path.exists(args.sentinel))
        for hit in search_files(tails, terms_for, exclude, args.context, final=finished):
            print_flat(hit, out, args.tsv)
            count += 1
        if finished:
            return count
        if args.timeout and clock() - start >= args.timeout:
            print("hits: --timeout reached", file=sys.stderr)
            return count
        sleep(args.interval)


def build_parser() -> argparse.ArgumentParser:
    """Return the argument parser."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], epilog=__doc__.split("\n\n", 1)[1],
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("files", nargs="+", help="TSV files (OCR output, mail index, hits, any TSV)")
    parser.add_argument("-t", "--term", action="append", default=[], help="terms (repeat or comma list)")
    parser.add_argument("--exclude", action="append", default=[],
                        help="drop hits whose matched text overlaps these terms (e.g. 'please' for 'lease')")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--fuzzy", dest="fuzzy", action="store_const", const="on", default="auto",
                      help="OCR-tolerant matching for every file (default: only OCR output)")
    mode.add_argument("--exact", dest="fuzzy", action="store_const", const="off", help="never fuzzy")
    parser.add_argument("--all", action="store_true", help="keep only files/mails that contain every term")
    parser.add_argument("--context", type=int, default=80, help="context characters each side")
    parser.add_argument("--max-per-file", type=int, default=10, help="hit lines shown per file/mail")
    parser.add_argument("--tsv", action="store_true", help="print hits as TSV (path page match context)")
    parser.add_argument("--follow", action="store_true", help="keep reading the files as they grow")
    parser.add_argument("--interval", type=float, default=30.0, help="--follow poll seconds (default 30)")
    parser.add_argument("--sentinel", help="--follow stops (after a last read) once this file exists")
    parser.add_argument("--timeout", type=float, default=0, help="--follow stops after these seconds (0 = never)")
    parser.add_argument("--textless", type=int, metavar="N", help="list OCR pages with fewer than N chars")
    return parser


def main(argv: Optional[List[str]] = None, sleep: Callable[[float], None] = time.sleep) -> int:
    """CLI entry point."""
    parser = build_parser()
    args = parser.parse_args(argv)
    textnorm.utf8_stdio()
    tails = [TsvTail(p) for p in args.files]
    missing = [p for p in args.files if not os.path.exists(p) and not args.follow]
    if missing:
        print(f"hits: not found: {', '.join(missing)}", file=sys.stderr)
        return 1
    try:
        if args.textless is not None:
            low, errors = textless(tails, args.textless, sys.stdout)
            print(f"hits: {low} pages under {args.textless} chars; {errors} OCR errors", file=sys.stderr)
            return 0
        if not args.term:
            parser.error("give search terms with -t (or use --textless)")
        if args.follow and args.all:
            parser.error("--all cannot be combined with --follow")
        labels = textnorm.split_terms(args.term)
        compiled: Dict[bool, textnorm.Terms] = {f: textnorm.compile_terms(labels, f) for f in (False, True)}
        exclude_terms = textnorm.split_terms(args.exclude)
        exclude = textnorm.compile_terms(exclude_terms, False) if exclude_terms else None
    except ValueError as exc:
        print(f"hits: {exc}", file=sys.stderr)
        return 2

    def terms_for(layout: Layout) -> textnorm.Terms:
        return compiled[args.fuzzy == "on" or (args.fuzzy == "auto" and layout.kind == "ocr")]

    if args.follow:
        try:
            count = follow(tails, terms_for, exclude, args, sys.stdout, sleep=sleep)
        except KeyboardInterrupt:
            count = -1
        print(f"hits: follow ended ({count} hits)", file=sys.stderr)
        return 0
    stats: Counter = Counter()
    hits = list(search_files(tails, terms_for, exclude, args.context, stats=stats))
    groups = group_hits(hits, compiled[False].labels if args.all else None)
    if args.tsv:
        sys.stdout.write(tsv.header(HIT_COLUMNS))
        for group in groups.values():
            for hit in group.hits:
                print_flat(hit, sys.stdout, True)
        shown = ""
    else:
        lines = print_groups(groups, sys.stdout, args.max_per_file, args.context)
        shown = f" ({lines} lines shown after folding nearby hits)"
    print(f"hits: {sum(len(g.hits) for g in groups.values())} hits in {len(groups)} files/mails{shown}",
          file=sys.stderr)
    if stats["excluded"]:
        print(f"hits: {stats['excluded']} hits dropped by --exclude", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
