"""Search the text of many documents and mails in parallel, or list files that need OCR.

Reads file paths (one per line) from stdin or --list, extracts text with lwds.textextract
(docx/xlsx/pptx/odt, rtf, pdf, legacy .doc/.xls/.ppt, txt/html, .eml/.nws with attachments and
forwarded messages, Thunderbird mbox and Eudora .mbx, raw strings of .dbx/.msg) and prints hits
as TSV `#path page match context`. page is the PDF page when pdftotext is used, the message
number (1-based) inside an mbox/.mbx store, else empty; context is folded text. Hits beyond
--max-per-term (per file, per mbox message) are counted and reported, never dropped silently,
and so are files read only partially (naive PDF scan, size cap, raw DBX, PST not converted).
Outlook Express .dbx and Outlook .pst/.ost: convert them with mail_tool.py first and scan the
.eml files; a raw .dbx scan finds words but not which mail they belong to.

--needs-ocr lists images and PDFs whose text layer has fewer than --min-words words in total
or any page under --min-page-words words (default: a page with no word, such as a scanned
signature page inside a text PDF; blank pages are listed too).
--done records the terms (or OCR settings) it was written for and refuses a different search.

Examples:
  find_files.py inv.tsv --group docs --root /Volumes/OLD | textscan.py -t "lease,inspection" --out hits.tsv
  textscan.py --list mail-files.txt -t "invoice 2004" --fuzzy --done done.txt --out mail-hits.tsv
  textscan.py --list scans.txt --needs-ocr --min-words 30 > to-ocr.txt
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import argparse  # noqa: E402
import time  # noqa: E402
from collections import Counter  # noqa: E402
from concurrent.futures import FIRST_COMPLETED, Future, ProcessPoolExecutor, wait  # noqa: E402
from functools import partial  # noqa: E402
from typing import Callable, Dict, Iterable, Iterator, List, Optional, Set, TextIO, Tuple  # noqa: E402

from lwds import deps, textextract, textnorm, tsv  # noqa: E402

HIT_COLUMNS = ("path", "page", "match", "context")
STATUS_COLUMNS = ("path", "method", "degraded", "truncated", "note", "error")
DONE_TAG = "#lwds-done\t"
PAGED_METHODS = {"pdftotext": False, "mbox": True}
"""Extraction methods whose text is split on form feeds -> whether the hit cap is per page."""
_TERMS_CACHE: Dict[Tuple[Tuple[str, ...], bool], textnorm.Terms] = {}

Hit = Tuple[str, str, str]
ScanResult = Tuple[str, List[Hit], int, textextract.Extracted]


class DoneMismatch(ValueError):
    """Raised when a --done file was written for another search."""


def _terms(spec: Tuple[str, ...], fuzzy: bool) -> textnorm.Terms:
    """Compile terms once per process (workers receive only the spec)."""
    key = (spec, fuzzy)
    if key not in _TERMS_CACHE:
        _TERMS_CACHE[key] = textnorm.compile_terms(spec, fuzzy)
    return _TERMS_CACHE[key]


def find_hits(text: str, terms: textnorm.Terms, max_per_term: int, width: int, require_all: bool = False,
              paged: bool = False, cap_per_page: bool = False) -> Tuple[List[Hit], Counter]:
    """Return ((page, label, context) hits kept, total matches per label).

    Pages split on form feeds when paged is True; the max_per_term cap applies per page when
    cap_per_page is True (mbox messages), else per file. Huge texts are prepared in windows.
    """
    pages = text.split("\f") if paged else [text]
    hits: List[Hit] = []
    totals: Counter = Counter()
    file_kept: Counter = Counter()
    for number, page in enumerate(pages, start=1):
        kept = Counter() if cap_per_page else file_kept
        for prepared, core in textnorm.prepared_windows(page):
            for label, match in terms.finditer(prepared):
                if 0 <= core <= match.start():
                    continue  # found again by the next window
                totals[label] += 1
                if kept[label] < max_per_term:
                    kept[label] += 1
                    hits.append((str(number) if paged else "", label, textnorm.snippet(prepared, match, width)))
    if require_all and len(totals) < len(terms.labels):
        return [], Counter()
    return hits, totals


def scan_file(path: str, spec: Tuple[str, ...], fuzzy: bool, max_bytes: int, pdf_timeout: int,
              max_per_term: int, width: int, require_all: bool) -> ScanResult:
    """Extract one file and return (path, hits, hits not shown, extraction status); runs in a worker."""
    result = textextract.extract(path, max_bytes=max_bytes, pdf_timeout=pdf_timeout)
    paged = result.method in PAGED_METHODS
    hits, totals = find_hits(result.text, _terms(spec, fuzzy), max_per_term, width, require_all,
                             paged=paged, cap_per_page=PAGED_METHODS.get(result.method, False))
    result.text = ""  # do not ship the text back to the parent
    return path, hits, sum(totals.values()) - len(hits), result


def needs_ocr(path: str, min_words: int, pdf_timeout: int, min_page_words: int = 1) -> Tuple[str, Optional[bool], str]:
    """Return (path, needs_ocr, reason); needs_ocr is None when the file cannot be read.

    Images always need OCR. A PDF needs it when its text layer has fewer than min_words words,
    or when any page has fewer than min_page_words (pages are only known with pdftotext).
    """
    if not os.path.isfile(path):
        return path, None, "error: not a readable file"
    ext = textextract.ext_of(path)
    if ext in textextract.IMAGE_EXTS:
        return path, True, "image"
    if ext != "pdf":
        return path, False, "not a pdf/image"
    counts, result = textextract.pdf_page_words(path, timeout=pdf_timeout)
    if result.error:
        return path, None, f"error: {result.error}"
    total = sum(counts)
    low = [str(n) for n, words in enumerate(counts, start=1) if words < min_page_words]
    reason = f"{total} words, {len(counts)} pages" if result.method == "pdftotext" else f"{total} words (naive scan)"
    if low and result.method == "pdftotext":
        reason += f"; pages under {min_page_words} words: {','.join(low[:20])}"
    need = total < min_words or (result.method == "pdftotext" and bool(low))
    return path, need, reason


def run_parallel(func: Callable, items: Iterable[str], workers: int) -> Iterator:
    """Yield func(item) results in completion order, with at most workers*4 tasks in flight."""
    if workers <= 1:
        for item in items:
            yield func(item)
        return
    with ProcessPoolExecutor(max_workers=workers) as pool:
        pending: Set[Future] = set()
        for item in items:
            pending.add(pool.submit(func, item))
            if len(pending) >= workers * 4:
                done, pending = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    yield future.result()
        for future in pending:
            yield future.result()


def read_list(src: TextIO, done: Set[str], stats: Optional[Counter] = None) -> Iterator[str]:
    """Yield listed paths minus those already done (counted in stats['skipped_done']).

    Lines are TSV-escaped paths (find_files output); a hand-written Windows path that exists as
    written is kept verbatim. Blank and '#' lines are skipped.
    """
    for line in src:
        if not line.strip() or line.startswith("#"):
            continue
        path = tsv.list_entry(line, os.path.exists)
        if path in done:
            if stats is not None:
                stats["skipped_done"] += 1
            continue
        yield path


def done_signature(args: argparse.Namespace) -> str:
    """Return the settings a --done file is tied to (terms and matching mode, or OCR thresholds)."""
    if args.needs_ocr:
        return f"needs-ocr min-words={args.min_words} min-page-words={args.min_page_words}"
    spec = ",".join(textnorm.split_terms(args.term))
    return f"terms={spec} fuzzy={int(args.fuzzy)} all={int(args.all)}"


def load_done(path: Optional[str], signature: str = "") -> Set[str]:
    """Return the paths recorded in a --done file (empty when missing).

    Raises:
        DoneMismatch: When the file was written for a different signature.
    """
    if not path or not os.path.exists(path):
        return set()
    paths: Set[str] = set()
    with open(path, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if line.startswith(DONE_TAG):
                recorded = line[len(DONE_TAG):].rstrip("\r\n")
                if signature and recorded != signature:
                    raise DoneMismatch(f"--done {path} was written for '{recorded}', not '{signature}'; "
                                       "use a new --done file for a different search")
            elif line.strip():
                paths.add(tsv.list_entry(line, os.path.exists))
    return paths


def open_done(path: str, signature: str) -> TextIO:
    """Open a --done file for append, writing its signature line when the file is new."""
    fresh = not os.path.exists(path) or os.path.getsize(path) == 0
    handle = open(path, "a", encoding="utf-8", newline="\n")
    if fresh:
        handle.write(f"{DONE_TAG}{signature}\n")
    return handle


def _open_append(path: str, columns: Tuple[str, ...]) -> TextIO:
    """Open an output TSV for append, writing the header when the file is new or empty."""
    if path == "-":
        sys.stdout.write(tsv.header(columns))
        return sys.stdout
    fresh = not os.path.exists(path) or os.path.getsize(path) == 0
    handle = tsv.open_text(path, "a")
    if fresh:
        handle.write(tsv.header(columns))
    return handle


class Progress:
    """Prints a progress line to stderr at most every `every` seconds."""

    def __init__(self, every: float, err: Optional[TextIO] = None) -> None:
        self.every, self.err, self.last = every, err or sys.stderr, time.monotonic()

    def tick(self, message: Callable[[], str]) -> None:
        """Print message() when the interval has elapsed."""
        if self.every and time.monotonic() - self.last >= self.every:
            self.last = time.monotonic()
            print(f"textscan: {message()}", file=self.err, flush=True)


CAPPED_SHOWN = 10


def _report(stats: Counter, notes: Counter, err: TextIO, capped: Optional[Counter] = None) -> None:
    """Print the coverage summary: methods, hidden hits (per file), degraded, truncated, errors and reasons."""
    methods = ", ".join(f"{k[7:]} {v}" for k, v in sorted(stats.items()) if k.startswith("method:"))
    print(f"textscan: {stats['files']} files scanned ({methods}); hits {stats['hits']} in "
          f"{stats['files_hit']} files; degraded {stats['degraded']}; truncated {stats['truncated']}; "
          f"errors {stats['errors']}", file=err)
    if stats["hidden"]:
        print(f"textscan:   {stats['hidden']} more hits not shown in {stats['files_capped']} files "
              "(raise --max-per-term, or search the specific identifiers first):", file=err)
        for path, count in (capped or Counter()).most_common(CAPPED_SHOWN):
            print(f"textscan:     {count:>6} more  {path}", file=err)
        if capped and len(capped) > CAPPED_SHOWN:
            print(f"textscan:     ... {len(capped) - CAPPED_SHOWN} more files (see --status)", file=err)
    if stats["skipped_done"]:
        print(f"textscan:   {stats['skipped_done']} paths skipped (already in --done)", file=err)
    for note, count in notes.most_common(10):
        print(f"textscan:   {count} x {note}", file=err)


def scan(args: argparse.Namespace, paths: Iterable[str], out: TextIO, done_out: Optional[TextIO],
         status_out: Optional[TextIO], err: Optional[TextIO] = None, stats: Optional[Counter] = None) -> Counter:
    """Run the text search over paths; returns counters."""
    err = err or sys.stderr
    spec = tuple(textnorm.split_terms(args.term))
    _terms(spec, args.fuzzy)  # validate before starting workers
    func = partial(scan_file, spec=spec, fuzzy=args.fuzzy, max_bytes=int(args.max_mb * 1024 * 1024),
                   pdf_timeout=args.pdf_timeout, max_per_term=args.max_per_term, width=args.context,
                   require_all=args.all)
    stats = stats if stats is not None else Counter()
    notes: Counter = Counter()
    capped: Counter = Counter()
    progress = Progress(args.progress, err)
    for path, hits, hidden, info in run_parallel(func, paths, args.workers):
        stats["files"] += 1
        stats[f"method:{info.method}"] += 1
        stats["degraded"] += info.degraded
        stats["truncated"] += info.truncated
        stats["errors"] += bool(info.error)
        if info.note or info.error:
            notes[(info.error or info.note).split(":")[0]] += 1  # the key drops per-file details, never cut
        for page, label, context in hits:
            out.write(tsv.format_row([path, page, label, context]))
        stats["hits"] += len(hits)
        stats["files_hit"] += bool(hits)
        stats["hidden"] += hidden
        stats["files_capped"] += bool(hidden)
        if hidden:
            capped[path] = hidden
        out.flush()
        if status_out is not None:
            note = info.note
            if hidden:
                note = f"{note}; " if note else ""
                note += f"{hidden} more hits not shown (raise --max-per-term)"
            status_out.write(tsv.format_row([path, info.method, int(info.degraded), int(info.truncated),
                                             note, info.error]))
        if done_out is not None:
            done_out.write(tsv.escape(path) + "\n")
            done_out.flush()
        progress.tick(lambda: f"{stats['files']} files, {stats['hits']} hits, {stats['errors']} errors")
    _report(stats, notes, err, capped)
    return stats


def classify(args: argparse.Namespace, paths: Iterable[str], out: TextIO, done_out: Optional[TextIO],
             err: Optional[TextIO] = None, stats: Optional[Counter] = None) -> Counter:
    """Print the paths that need OCR (images, PDFs with few words); unreadable files go to stderr."""
    err = err or sys.stderr
    func = partial(needs_ocr, min_words=args.min_words, pdf_timeout=args.pdf_timeout,
                   min_page_words=args.min_page_words)
    stats = stats if stats is not None else Counter()
    if not deps.which("pdftotext"):
        print("textscan: PDF word counts use the naive scan (no per-page counts; text drawn with CID fonts "
              f"is missed, so some text PDFs are listed for OCR). {deps.install_hint('pdftotext')}", file=err)
    progress = Progress(args.progress, err)
    for path, need, reason in run_parallel(func, paths, args.workers):
        stats["files"] += 1
        if need is None:
            stats["errors"] += 1
            print(f"textscan: cannot classify {path}: {reason}", file=err)
            continue
        if need:
            stats["needs_ocr"] += 1
            out.write(tsv.escape(path) + "\n")
            out.flush()
        if done_out is not None:
            done_out.write(tsv.escape(path) + "\n")
            done_out.flush()
        progress.tick(lambda: f"{stats['files']} files classified, {stats['needs_ocr']} need OCR")
    print(f"textscan: {stats['files']} files classified; {stats['needs_ocr']} need OCR (images, PDFs under "
          f"{args.min_words} words or with a page under {args.min_page_words}); errors {stats['errors']}", file=err)
    if stats["skipped_done"]:
        print(f"textscan:   {stats['skipped_done']} paths skipped (already in --done)", file=err)
    return stats


def build_parser() -> argparse.ArgumentParser:
    """Return the argument parser."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], epilog=__doc__.split("\n\n", 1)[1],
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--list", default="-", help="file with one path per line (default stdin)")
    parser.add_argument("-t", "--term", action="append", default=[],
                        help="search term (repeat or comma list); 're:<regex>' for a raw regex")
    parser.add_argument("--fuzzy", action="store_true", help="OCR/typo tolerant matching")
    parser.add_argument("--all", action="store_true", help="report a file only when every term occurs in it")
    parser.add_argument("--needs-ocr", action="store_true", help="print files that need OCR instead of searching")
    parser.add_argument("--min-words", type=int, default=30, help="PDFs with fewer words need OCR (default 30)")
    parser.add_argument("--min-page-words", type=int, default=1,
                        help="PDFs with a page under this many words need OCR (default 1: a page with no "
                             "word at all, i.e. a scanned page; 0 = off)")
    parser.add_argument("--out", default="-", help="output TSV, appended (default stdout)")
    parser.add_argument("--done", help="resume file tied to these terms: paths already processed are skipped")
    parser.add_argument("--status", help="append per-file extraction status TSV (method, degraded, notes)")
    parser.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) - 1))
    parser.add_argument("--max-mb", type=float, default=256, help="read cap per file in MB (reported)")
    parser.add_argument("--pdf-timeout", type=int, default=textextract.PDF_TIMEOUT, help="seconds per PDF")
    parser.add_argument("--max-per-term", type=int, default=3,
                        help="hits shown per term per file (per message in mbox); the rest are counted")
    parser.add_argument("--context", type=int, default=80, help="context characters each side")
    parser.add_argument("--progress", type=float, default=10.0, help="seconds between progress lines (0 = off)")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    """CLI entry point."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.needs_ocr and not args.term:
        parser.error("give search terms with -t, or use --needs-ocr")
    textnorm.utf8_stdio()
    handles: List[Optional[TextIO]] = []
    stats: Counter = Counter()
    try:
        signature = done_signature(args)
        done = load_done(args.done, signature)
        try:
            src = tsv.open_text(args.list)
        except OSError as exc:
            raise ValueError(f"cannot read --list: {exc}") from exc
        handles.append(src)
        done_out = open_done(args.done, signature) if args.done else None
        handles.append(done_out)
        paths = read_list(src, done, stats)
        if args.needs_ocr:
            out = tsv.open_text(args.out, "a") if args.out != "-" else sys.stdout
            handles.append(out)
            classify(args, paths, out, done_out, stats=stats)
        else:
            status_out = _open_append(args.status, STATUS_COLUMNS) if args.status else None
            handles.append(status_out)
            out = _open_append(args.out, HIT_COLUMNS)
            handles.append(out)
            scan(args, paths, out, done_out, status_out, stats=stats)
    except ValueError as exc:
        print(f"textscan: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"textscan: {exc}", file=sys.stderr)
        return 1
    finally:
        for handle in handles:
            if handle is not None and handle not in (sys.stdin, sys.stdout):
                handle.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
