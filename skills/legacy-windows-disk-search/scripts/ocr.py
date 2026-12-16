"""OCR every page of scanned PDFs and images into a TSV (`#path page chars text`).

Backends: `vision` (Apple Vision on macOS, via ocr_vision.swift compiled once and cached),
`tesseract` (pdftoppm renders PDF pages, tesseract reads them) and `auto` (vision when it
can be built, else tesseract). Parallel, resumable, with progress on stderr. Errors are rows:
page 0 for the whole file, the page number for one page, text `ERROR: ...`, chars 0. Each
finished file ends with a `#done<TAB>path<TAB>pages` line; only those files count as done on
resume. No page is dropped without a row or a stderr report.
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import argparse  # noqa: E402
import hashlib  # noqa: E402
import platform  # noqa: E402
import re  # noqa: E402
import shutil  # noqa: E402
import struct  # noqa: E402
import subprocess  # noqa: E402
import tempfile  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
from concurrent.futures import ThreadPoolExecutor, as_completed  # noqa: E402
from dataclasses import dataclass, field  # noqa: E402
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Set, TextIO, Tuple  # noqa: E402

from lwds import deps, tsv  # noqa: E402

COLUMNS = ("path", "page", "chars", "text")
PDF_EXTS = {".pdf"}
IMAGE_EXTS = {".jpg", ".jpeg", ".jpe", ".png", ".tif", ".tiff", ".bmp", ".gif"}
VISION_SOURCE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ocr_vision.swift")
ERROR_PREFIX = "ERROR: "
PATH_COLUMNS = ("dest", "file", "path")  # preferred path column in TSV lists, in order
DONE_TAG = "#done"  # end-of-file marker line written after each file's rows
MAX_PROBE_PAGES = 100000  # page loop bound when the PDF page count is unknown
REREAD_MARGIN = 15.0  # a turned-over reading must beat the first by this many confidence points
OCR_HEADER = tsv.header(COLUMNS).rstrip("\n")
_TESS_CODE = re.compile(r"[a-z]{3}(?:_[a-z]+)*|script/[A-Za-z_]+")

# BCP-47 primary language -> (tesseract code, Vision default tag)
LANGS: Dict[str, Tuple[str, str]] = {
    "pt": ("por", "pt-BR"), "en": ("eng", "en-US"), "es": ("spa", "es-ES"), "fr": ("fra", "fr-FR"),
    "de": ("deu", "de-DE"), "it": ("ita", "it-IT"), "nl": ("nld", "nl-NL"), "pl": ("pol", "pl-PL"),
    "ru": ("rus", "ru-RU"), "uk": ("ukr", "uk-UA"), "tr": ("tur", "tr-TR"), "sv": ("swe", "sv-SE"),
    "da": ("dan", "da-DK"), "no": ("nor", "no-NO"), "nb": ("nor", "nb-NO"), "nn": ("nor", "nn-NO"),
    "cs": ("ces", "cs-CZ"), "ro": ("ron", "ro-RO"), "id": ("ind", "id-ID"), "ms": ("msa", "ms-MY"),
    "vi": ("vie", "vi-VT"), "th": ("tha", "th-TH"), "ar": ("ara", "ar-SA"), "ja": ("jpn", "ja-JP"),
    "ko": ("kor", "ko-KR"), "fi": ("fin", "fi-FI"), "hu": ("hun", "hu-HU"), "el": ("ell", "el-GR"),
    "he": ("heb", "he-IL"), "ca": ("cat", "ca-ES"),
}
CHINESE = {"zh-hans": ("chi_sim", "zh-Hans"), "zh-cn": ("chi_sim", "zh-Hans"),
           "zh-hant": ("chi_tra", "zh-Hant"), "zh-tw": ("chi_tra", "zh-Hant"), "zh": ("chi_sim", "zh-Hans")}
TESS_TO_BCP = {code: tag for code, tag in LANGS.values()}
TESS_TO_BCP.update({"chi_sim": "zh-Hans", "chi_tra": "zh-Hant", "nor": "no-NO"})

Row = Tuple[int, str]  # (page, text); text starting with ERROR_PREFIX marks an error row
PAGE_ERRORS = (OSError, RuntimeError, subprocess.SubprocessError)  # one page fails, not the file


@dataclass
class FileResult:
    """All rows for one input plus its page total (None when unknown)."""

    path: str
    rows: List[Row] = field(default_factory=list)
    total_pages: Optional[int] = None
    on_page: Optional[Callable[[], None]] = field(default=None, repr=False, compare=False)

    def add(self, page: int, text: str) -> None:
        """Append a row and report a finished page (page > 0) to the progress hook."""
        self.rows.append((page, text))
        if page > 0 and self.on_page:
            self.on_page()

    def error(self, page: int, message: str) -> None:
        """Append an error row."""
        self.add(page, ERROR_PREFIX + message)


# ---------------------------------------------------------------- languages

def _lookup(tag: str) -> Tuple[str, str]:
    """Return (tesseract code, Vision tag) for one BCP-47 tag or tesseract code."""
    low = tag.strip().lower().replace("_", "-")
    if low in CHINESE:
        return CHINESE[low]
    if tag in TESS_TO_BCP:
        return tag, TESS_TO_BCP[tag]
    primary = low.split("-")[0]
    if primary not in LANGS:
        raise ValueError(f"unknown language {tag!r} (use BCP-47 like pt-BR, en-US or a tesseract code)")
    tess, default = LANGS[primary]
    vision = tag.strip() if "-" in tag else default
    return tess, vision


def parse_langs(spec: str) -> List[str]:
    """Split a comma list of languages, dropping blanks."""
    langs = [part.strip() for part in spec.split(",") if part.strip()]
    if not langs:
        raise ValueError("--lang is empty")
    return langs


def tesseract_langs(langs: Sequence[str], passthrough: bool = False) -> str:
    """Map BCP-47 tags to a tesseract -l value ('por+eng').

    With passthrough, unknown tesseract-style codes (frk, lat, script/Latin, eng+osd) are kept
    as given; check_langs() later verifies they are installed.
    """
    codes: List[str] = []
    for tag in langs:
        try:
            found = [_lookup(tag)[0]]
        except ValueError:
            parts = tag.strip().split("+")
            if not passthrough or not all(_TESS_CODE.fullmatch(part) for part in parts):
                raise
            found = parts
        codes.extend(code for code in found if code not in codes)
    return "+".join(codes)


def validate_langs(langs: Sequence[str], backend: str) -> None:
    """Raise ValueError for languages the chosen backend cannot take."""
    if backend == "tesseract" or (backend == "auto" and platform.system() != "Darwin"):
        tesseract_langs(langs, passthrough=True)
    else:
        vision_langs(langs)


def vision_langs(langs: Sequence[str]) -> List[str]:
    """Map tags (or tesseract codes) to Vision recognitionLanguages."""
    out: List[str] = []
    for tag in langs:
        vision = _lookup(tag)[1]
        if vision not in out:
            out.append(vision)
    return out


# ---------------------------------------------------------------- inputs

def kind_of(path: str) -> Optional[str]:
    """Return 'pdf', 'image' or None from the file extension."""
    ext = os.path.splitext(path)[1].lower()
    if ext in PDF_EXTS:
        return "pdf"
    if ext in IMAGE_EXTS:
        return "image"
    return None


def column_index(column: Optional[str]) -> Optional[int]:
    """Validate --column; return its 0-based index when numeric, else None."""
    if column and column.isdigit():
        if int(column) < 1:
            raise ValueError("--column N counts from 1")
        return int(column) - 1
    return None


def _pick_column(names: Sequence[str], column: Optional[str]) -> Optional[int]:
    """Return the path column index for a TSV header (None = last field)."""
    if column:
        if column.isdigit():
            return int(column) - 1
        if column not in names:
            raise ValueError(f"column {column!r} not in list header {'/'.join(names)}")
        return names.index(column)
    for name in PATH_COLUMNS:
        if name in names:
            return names.index(name)
    return None


def read_inputs(lines: Iterable[str], column: Optional[str] = None, base: Optional[str] = None,
                list_dir: Optional[str] = None, skipped: Optional[Dict[str, int]] = None) -> List[str]:
    """Return unique paths in order from a list file; blanks and '#' comments are skipped.

    TSV lines take the column named by --column, else the first of dest/file/path found in
    the '#' header (copy manifest, attachment map, inventory, hits), else the last field.
    Relative paths are joined to base (--base) when given; otherwise, when missing from the
    cwd, to list_dir (the list's folder) if the file is there. With skipped, rows of a TSV
    with a header whose path is not a PDF or image are counted per extension, not returned.

    Raises:
        ValueError: bad --column, or a row shorter than the path column.
    """
    seen: Set[str] = set()
    out: List[str] = []
    index = column_index(column)
    has_header = False
    for lineno, line in enumerate(lines, start=1):
        line = line.rstrip("\r\n")
        if line.startswith("#"):
            names = line[1:].split("\t")
            if len(names) > 1 and not line.startswith(DONE_TAG + "\t"):
                index, has_header = _pick_column(names, column), True
            continue
        if not line.strip():
            continue
        fields = line.split("\t")
        if index is not None and index >= len(fields):
            raise ValueError(f"list line {lineno} has {len(fields)} fields, path column is {index + 1}")
        field_text = fields[-1] if index is None else fields[index]
        # plain lists may be hand-made Windows paths; tool TSVs are always escaped
        path = tsv.unescape(field_text) if has_header else tsv.list_entry(field_text, os.path.exists)
        if not os.path.isabs(path):
            if base:
                path = os.path.join(base, path)
            elif list_dir and not os.path.exists(path) and os.path.exists(os.path.join(list_dir, path)):
                path = os.path.join(list_dir, path)
        if skipped is not None and has_header and kind_of(path) is None:
            ext = os.path.splitext(path)[1].lower() or "(none)"
            skipped[ext] = skipped.get(ext, 0) + 1
            continue
        if path not in seen:
            seen.add(path)
            out.append(path)
    return out


@dataclass
class ResumeState:
    """What an existing --out holds, after unfinished and failed blocks were removed."""

    done: Set[str] = field(default_factory=set)
    torn: bool = False
    unfinished: int = 0  # files without a #done line (rows dropped, redone)
    failed: int = 0  # finished files in this run's inputs redone because of error rows
    with_errors: int = 0  # done files in this run's inputs that keep page error rows
    dropped_rows: int = 0


def _scan_line(raw: bytes) -> Tuple[str, Optional[str], bool, bool]:
    """Classify one output line: (kind 'done'|'row'|'other', path, is_error, page0_error)."""
    text = raw.decode("utf-8", "replace").rstrip("\n")
    if text.startswith(DONE_TAG + "\t"):
        return "done", tsv.unescape(text.split("\t")[1]), False, False
    if text.startswith("#") or not text.strip():
        return "other", None, False, False
    fields = text.split("\t")
    is_error = len(fields) >= 4 and fields[3].startswith(ERROR_PREFIX)
    return "row", tsv.unescape(fields[0]), is_error, is_error and fields[1] == "0"


def load_done(out_path: str, inputs: Optional[Set[str]] = None, retry_errors: bool = False
              ) -> ResumeState:
    """Read an existing output, drop blocks that must be redone and return what is done.

    A file is done only when its `#done` line is there (written after its rows, so a killed
    run never leaves a partial file marked). Files of this run's inputs that failed as a
    whole (page 0 ERROR), or with --retry-errors any ERROR row, are dropped and redone. The
    output is rewritten through a temp file only when something was dropped.

    Raises:
        ValueError: the file exists but does not start with the OCR header.
    """
    state = ResumeState()
    if out_path == "-" or not os.path.exists(out_path):
        return state
    with open(out_path, "rb") as fh:
        lines = fh.read().split(b"\n")
    first = lines[0].decode("utf-8", "replace").rstrip("\r")
    if not (first == OCR_HEADER or (len(lines) == 1 and OCR_HEADER.startswith(first))):
        raise ValueError(f"{out_path} is not an ocr.py output (first line {first[:60]!r}); "
                         "refusing to rewrite it")
    state.torn = lines.pop() != b""
    scanned = [_scan_line(raw) for raw in lines]
    rows: Dict[str, int] = {}
    marked: Set[str] = set()
    erred: Set[str] = set()
    fatal: Set[str] = set()
    for kind, path, is_error, page0 in scanned:
        if kind == "done" and path is not None:
            marked.add(path)
        elif kind == "row" and path is not None:
            rows[path] = rows.get(path, 0) + 1
            if is_error:
                erred.add(path)
            if page0:
                fatal.add(path)
    wanted = inputs or set()
    redo = {p for p in marked & wanted if p in fatal or (retry_errors and p in erred)}
    state.done = {p for p in rows if p in marked and p not in redo}
    state.unfinished = sum(1 for p in rows if p not in marked)
    state.failed = len(redo & set(rows))
    state.with_errors = len(state.done & erred & wanted)
    state.dropped_rows = sum(n for p, n in rows.items() if p not in state.done)
    keep = [raw for raw, (kind, path, _, _) in zip(lines, scanned) if kind == "other" or path in state.done]
    if state.torn or len(keep) != len(lines):
        tmp = f"{out_path}.tmp{os.getpid()}"
        with open(tmp, "wb") as fh:
            fh.write(b"".join(raw + b"\n" for raw in keep))
        os.replace(tmp, out_path)
    return state


def report_resume(state: ResumeState, out_path: str, skipped: int, total: int, err: TextIO) -> None:
    """Print what resume found, dropped and skips."""
    if state.torn:
        print(f"ocr: resume: removed a torn last line from {out_path} (killed run)", file=err)
    if state.unfinished:
        print(f"ocr: resume: dropped the rows of {state.unfinished} unfinished files (no {DONE_TAG} "
              "line); they are redone", file=err)
    if state.failed:
        print(f"ocr: resume: {state.failed} files had failed (ERROR rows); they are redone", file=err)
    if skipped:
        note = (f"; {state.with_errors} of them keep page ERROR rows (--retry-errors redoes them)"
                if state.with_errors else "")
        print(f"ocr: resume: {skipped} of {total} files already done in {out_path}{note}", file=err)


# ---------------------------------------------------------------- page counts

def tiff_page_count(path: str) -> Optional[int]:
    """Count IFDs in a TIFF (pages of a multipage scan); None when it is not a TIFF."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(8)
            if head[:4] not in (b"II*\x00", b"MM\x00*"):
                return None
            endian = "<" if head[:2] == b"II" else ">"
            offset = struct.unpack(endian + "I", head[4:8])[0]
            count, seen = 0, set()
            while offset and offset not in seen and count < 100000:
                seen.add(offset)
                fh.seek(offset)
                entries = struct.unpack(endian + "H", fh.read(2))[0]
                fh.seek(offset + 2 + 12 * entries)
                offset = struct.unpack(endian + "I", fh.read(4))[0]
                count += 1
            return count
    except (OSError, struct.error):
        return None


_PAGE_RE = re.compile(rb"/Type\s*/Page(?![a-zA-Z])")


def naive_pdf_pages(path: str) -> Optional[int]:
    """Count `/Type /Page` objects in the raw bytes (fallback without pdfinfo)."""
    try:
        with open(path, "rb") as fh:
            count = len(_PAGE_RE.findall(fh.read()))
    except OSError:
        return None
    return count or None


def pdfinfo_pages(path: str, pdfinfo: str) -> Optional[int]:
    """Return the page count reported by pdfinfo, or None on failure."""
    try:
        proc = subprocess.run([pdfinfo, path], capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(rb"^Pages:\s+(\d+)", proc.stdout, re.M)
    return int(match.group(1)) if match else None


def count_pages(path: str, pdfinfo: Optional[str]) -> Optional[int]:
    """Best-effort page count of one input, for progress and ETA."""
    kind = kind_of(path)
    if kind == "pdf":
        return (pdfinfo_pages(path, pdfinfo) if pdfinfo else None) or naive_pdf_pages(path)
    if kind == "image":
        return tiff_page_count(path) or 1
    return None


# ---------------------------------------------------------------- tesseract backend

class TesseractBackend:
    """Render PDF pages with pdftoppm and read them (and images) with tesseract, page by page."""

    name = "tesseract"
    on_page: Optional[Callable[[], None]] = None

    def __init__(self, langs: Sequence[str], dpi: int, max_pages: int, psm: int, timeout: int,
                 min_conf: float = 0.0) -> None:
        self.tesseract = deps.require("tesseract")
        self.lang = tesseract_langs(langs, passthrough=True)
        self.dpi, self.max_pages, self.psm, self.timeout = dpi, max_pages, psm, timeout
        self.min_conf = min_conf
        self.pdftoppm = deps.which("pdftoppm")
        self.pdfinfo = deps.which("pdfinfo")
        self.env = dict(os.environ, OMP_THREAD_LIMIT="1")
        self.cancelled = threading.Event()

    def check_langs(self) -> List[str]:
        """Drop languages tesseract does not have; return warnings (error when none is left)."""
        proc = subprocess.run([self.tesseract, "--list-langs"], capture_output=True, text=True)
        listed = proc.stdout.splitlines()[1:] if proc.returncode == 0 else []
        have = {line.strip() for line in listed if line.strip()}
        if not have:
            return []
        wanted = self.lang.split("+")
        missing = [code for code in wanted if code not in have]
        kept = [code for code in wanted if code in have]
        if not kept:
            raise RuntimeError(f"tesseract has none of the languages {self.lang} (installed: "
                               f"{' '.join(sorted(have))}). {lang_install_hint(wanted[0])}")
        self.lang = "+".join(kept)
        return [f"tesseract language {code} not installed, OCR continues with {self.lang}. "
                f"{lang_install_hint(code)}" for code in missing]

    def _tesseract(self, image: str, frame: Optional[int], psm: int, extra: Sequence[str] = ()
                   ) -> Tuple[str, Optional[float], int]:
        """Run tesseract on one image (frame = 0-based TIFF page); return (text, mean conf, words)."""
        with tempfile.TemporaryDirectory(prefix="lwds-tess-") as tmp:
            base = os.path.join(tmp, "out")
            cmd = [self.tesseract, image, base, "-l", self.lang, "--psm", str(psm)]
            if frame is not None:
                cmd += ["-c", f"tessedit_page_number={frame}"]
            proc = subprocess.run(cmd + list(extra) + ["txt", "tsv"], capture_output=True,
                                  timeout=self.timeout, env=self.env)
            if proc.returncode != 0:
                raise RuntimeError(f"tesseract exit {proc.returncode}: {_last_line(proc.stderr)}")
            with open(base + ".txt", encoding="utf-8", errors="replace") as fh:
                text = fh.read()
            with open(base + ".tsv", encoding="utf-8", errors="replace") as fh:
                conf, words = mean_confidence(fh.read())
        return _clean(text), conf, words

    def read_page(self, image: str, frame: Optional[int] = None) -> str:
        """OCR one page; below --min-conf, read it again turned over and keep the better text.

        A rendered PDF page (PGM) is turned 180 degrees here; other images are reread with
        tesseract orientation detection forced (min_orientation_margin=0), which needs a
        page with enough text to decide.
        """
        text, conf, words = self._tesseract(image, frame, self.psm)
        if conf is None or conf >= self.min_conf:
            return text
        if image.endswith(".pgm") and rotate_pgm_180(image, image + ".r.pgm"):
            try:
                again, conf2, words2 = self._tesseract(image + ".r.pgm", None, self.psm)
            finally:
                os.remove(image + ".r.pgm")
        else:
            again, conf2, words2 = self._tesseract(image, frame, 1, ("-c", "min_orientation_margin=0"))
        # Only a clear win counts: junk readings of a poor scan differ by a few points.
        better = conf2 is not None and conf2 >= conf + REREAD_MARGIN and 2 * words2 >= words
        return again if better else text

    def ocr(self, path: str) -> FileResult:
        """OCR one input file."""
        result = FileResult(path, on_page=self.on_page)
        try:
            if kind_of(path) == "pdf":
                self._ocr_pdf(path, result)
            else:
                self._ocr_image(path, result)
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            result.error(0, str(exc))
        return result

    def _limit(self, total: int) -> int:
        """Apply --max-pages to a page total."""
        return total if self.max_pages <= 0 else min(total, self.max_pages)

    def _ocr_image(self, path: str, result: FileResult) -> None:
        """OCR an image; each page of a multipage TIFF is its own tesseract call and row."""
        frames = tiff_page_count(path) or 1
        result.total_pages = frames
        if frames == 1:
            result.add(1, self.read_page(path))  # a failure is a page 0 row for the file
            return
        for page in range(1, self._limit(frames) + 1):
            if self.cancelled.is_set():
                result.error(page, "interrupted")
                break
            try:
                result.add(page, self.read_page(path, page - 1))
            except PAGE_ERRORS as exc:
                result.error(page, str(exc))

    def _render(self, path: str, page: int, prefix: str) -> Optional[str]:
        """Render one PDF page to prefix.pgm; None when the page is past the end."""
        proc = subprocess.run([self.pdftoppm, "-r", str(self.dpi), "-gray", "-f", str(page), "-l", str(page),
                               "-singlefile", path, prefix], capture_output=True, timeout=self.timeout)
        if proc.returncode != 0 and b"Wrong page range" in proc.stderr:
            return None
        if proc.returncode != 0 or not os.path.exists(prefix + ".pgm"):
            raise RuntimeError(f"pdftoppm exit {proc.returncode}: {_last_line(proc.stderr)}")
        return prefix + ".pgm"

    def _ocr_pdf(self, path: str, result: FileResult) -> None:
        """Render and OCR each page separately so one bad page costs one error row.

        Without pdfinfo the page count is unknown: pages are rendered until pdftoppm reports
        one past the end (the raw /Type /Page count can be too low with object streams).
        """
        if not self.pdftoppm:
            raise RuntimeError(deps.install_hint("pdftoppm"))
        known = pdfinfo_pages(path, self.pdfinfo) if self.pdfinfo else None
        if self.pdfinfo and not known:
            raise RuntimeError("cannot read PDF page count (damaged or encrypted PDF?)")
        naive = 0 if known else (naive_pdf_pages(path) or 0)
        limit = self._limit(known or MAX_PROBE_PAGES)
        with tempfile.TemporaryDirectory(prefix="lwds-ocr-") as tmp:
            prefix = os.path.join(tmp, "page")
            for page in range(1, limit + 1):
                if self.cancelled.is_set():
                    result.error(page, "interrupted")
                    break
                try:
                    pgm = self._render(path, page, prefix)
                    if pgm is None and not known:
                        break
                    if pgm is None:
                        raise RuntimeError(f"pdftoppm: page {page} is past the end")
                    result.add(page, self.read_page(pgm))
                except PAGE_ERRORS as exc:
                    result.error(page, str(exc))
                    if not known and page > naive:
                        break  # unknown count: an error past the raw count ends the file
                finally:
                    if os.path.exists(prefix + ".pgm"):
                        os.remove(prefix + ".pgm")
        if not known:
            if not result.rows:
                raise RuntimeError("PDF has no readable pages (damaged or encrypted PDF?)")
            known = max(naive, max(page for page, _ in result.rows))
        result.total_pages = known

    def stop(self) -> None:
        """Ask running files to stop after their current page."""
        self.cancelled.set()

    def close(self) -> None:
        """Nothing to release."""


def lang_install_hint(code: str) -> str:
    """Return how to install tesseract language data for one code on this OS."""
    cmd = {"macos": "brew install tesseract-lang",
           "linux": f"sudo apt install tesseract-ocr-{code.replace('_', '-')}",
           "windows": "rerun the Tesseract installer and tick the language"}[deps.os_key()]
    return f"Install language data: {cmd}"


def rotate_pgm_180(src: str, dst: str) -> bool:
    """Write src (binary 8-bit PGM as pdftoppm -gray makes) turned 180 degrees; False if not one."""
    with open(src, "rb") as fh:
        data = fh.read()
    match = re.match(rb"P5\s+(\d+)\s+(\d+)\s+255\s", data)
    if not match:
        return False
    pixels = data[match.end():]
    width, height = int(match.group(1)), int(match.group(2))
    if len(pixels) != width * height:
        return False
    with open(dst, "wb") as fh:
        fh.write(data[:match.end()] + pixels[::-1])
    return True


def mean_confidence(tsv_text: str) -> Tuple[Optional[float], int]:
    """Return (mean word confidence, word count) from tesseract TSV output; mean None if no word."""
    confs: List[float] = []
    for line in tsv_text.splitlines()[1:]:
        fields = line.split("\t")
        if len(fields) >= 12 and fields[0] == "5" and fields[11].strip():
            try:
                conf = float(fields[10])
            except ValueError:
                continue
            if conf >= 0:
                confs.append(conf)
    return (sum(confs) / len(confs) if confs else None), len(confs)


def _clean(text: str) -> str:
    """Strip trailing spaces per line and blank lines at both ends."""
    return "\n".join(line.rstrip() for line in text.strip().splitlines())


def _last_line(stderr: bytes) -> str:
    """Return the last non-empty stderr line, decoded."""
    lines = [ln for ln in stderr.decode("utf-8", "replace").splitlines() if ln.strip()]
    return lines[-1] if lines else "no message"


# ---------------------------------------------------------------- vision backend

def cache_dir() -> str:
    """Return the binary cache dir: $LWDS_CACHE_DIR, else ~/.cache/lwds."""
    return os.environ.get("LWDS_CACHE_DIR") or os.path.join(os.path.expanduser("~"), ".cache", "lwds")


def vision_binary(source: str = VISION_SOURCE, cache: Optional[str] = None) -> str:
    """Compile ocr_vision.swift once (keyed by source hash) and return the binary path."""
    with open(source, "rb") as fh:
        digest = hashlib.sha256(fh.read()).hexdigest()[:16]
    cache = cache or cache_dir()
    binary = os.path.join(cache, f"ocr_vision-{digest}")
    if os.path.exists(binary):
        return binary
    swiftc = deps.require("swiftc")
    os.makedirs(cache, exist_ok=True)
    tmp = f"{binary}.tmp{os.getpid()}"
    print(f"ocr: compiling Vision backend into {binary} (first use only)", file=sys.stderr)
    proc = subprocess.run([swiftc, "-O", source, "-o", tmp], capture_output=True, text=True)
    if proc.returncode != 0:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise RuntimeError(f"swiftc failed: {proc.stderr.strip()[-2000:]}")
    os.replace(tmp, binary)
    return binary


class Watchdog:
    """Call `action` once when `arm()` is not called again within `seconds`."""

    def __init__(self, seconds: float, action: Callable[[], None]) -> None:
        self.seconds, self.action = seconds, action
        self.fired = False
        self.timer: Optional[threading.Timer] = None
        self.arm()

    def _fire(self) -> None:
        self.fired = True
        self.action()

    def arm(self) -> None:
        """Restart the countdown."""
        self.cancel()
        self.timer = threading.Timer(self.seconds, self._fire)
        self.timer.daemon = True
        self.timer.start()

    def cancel(self) -> None:
        """Stop the countdown."""
        if self.timer is not None:
            self.timer.cancel()


class VisionBackend:
    """One persistent ocr_vision worker process per thread, fed one path at a time."""

    name = "vision"
    on_page: Optional[Callable[[], None]] = None

    def __init__(self, binary: str, langs: Sequence[str], dpi: int, max_pages: int,
                 timeout: float = 600) -> None:
        self.binary = binary
        self.args = [binary, "--langs", ",".join(vision_langs(langs)), "--dpi", str(dpi),
                     "--max-pages", str(max_pages)]
        self.timeout = timeout  # seconds without a finished page before the worker is killed
        self.local = threading.local()
        self.procs: List[subprocess.Popen] = []
        self.lock = threading.Lock()

    def check_langs(self) -> List[str]:
        """The worker validates languages itself and reports on stderr."""
        return []

    def _proc(self) -> subprocess.Popen:
        """Return this thread's worker, starting a new one when needed."""
        proc = getattr(self.local, "proc", None)
        if proc is None or proc.poll() is not None:
            proc = subprocess.Popen(self.args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    encoding="utf-8", errors="replace", bufsize=1)
            self.local.proc = proc
            with self.lock:
                self.procs.append(proc)
        return proc

    def ocr(self, path: str) -> FileResult:
        """Send one path and collect rows until the `#done` marker.

        A watchdog kills the worker when no row arrives for `timeout` seconds (a hung page).
        """
        result = FileResult(path, on_page=self.on_page)
        if "\n" in path or "\r" in path:
            result.error(0, "path contains a newline; the Vision worker cannot take it")
            return result
        proc = self._proc()
        watchdog = Watchdog(self.timeout, proc.kill)
        try:
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(path + "\n")
            proc.stdin.flush()
            for line in proc.stdout:
                watchdog.arm()
                fields = line.rstrip("\n").split("\t")
                if fields[0] == "#done":
                    total = int(fields[2]) if len(fields) > 2 and fields[2].isdigit() else None
                    result.total_pages = total
                    return result
                if len(fields) >= 4:
                    result.add(int(fields[1]), tsv.unescape(fields[3]))
        except (OSError, ValueError) as exc:
            result.error(0, f"Vision worker I/O failed: {exc}")
            self._kill(proc)
            return result
        finally:
            watchdog.cancel()
        code = proc.wait()
        if watchdog.fired:
            result.error(0, f"Vision worker killed: no page finished within {self.timeout:g}s "
                            f"({len(result.rows)} page rows received)")
        else:
            result.error(0, f"Vision worker exited with code {code} before finishing this file "
                            f"({len(result.rows)} page rows received)")
        return result

    @staticmethod
    def _kill(proc: subprocess.Popen) -> None:
        """Terminate a worker that misbehaved."""
        if proc.poll() is None:
            proc.kill()
        proc.wait()

    def stop(self) -> None:
        """Kill every worker so in-flight files end at once (they are not written)."""
        with self.lock:
            procs = list(self.procs)
        for proc in procs:
            if proc.poll() is None:
                proc.kill()

    def close(self) -> None:
        """Close every worker's stdin and wait for it to exit."""
        for proc in self.procs:
            try:
                if proc.stdin:
                    proc.stdin.close()
                proc.wait(timeout=30)
            except (OSError, subprocess.TimeoutExpired):
                self._kill(proc)


def vision_page_counts(binary: str, paths: Sequence[str]) -> Dict[str, Optional[int]]:
    """Count pages with the Vision binary's --count mode (PDFKit / ImageIO)."""
    safe = [p for p in paths if "\n" not in p and "\r" not in p]
    proc = subprocess.run([binary, "--count"], input="".join(p + "\n" for p in safe),
                          capture_output=True, text=True, encoding="utf-8", errors="replace")
    counts: Dict[str, Optional[int]] = {}
    for path, line in zip(safe, proc.stdout.splitlines()):
        value = line.rsplit("\t", 1)[-1]
        counts[path] = int(value) if value.isdigit() else None
    return counts


# ---------------------------------------------------------------- backend choice

def choose_backend(name: str, langs: Sequence[str], dpi: int, max_pages: int, psm: int,
                   timeout: int, min_conf: float = 0.0) -> "TesseractBackend | VisionBackend":
    """Build the requested backend; 'auto' prefers Vision on macOS and falls back to tesseract."""
    if name in ("vision", "auto") and platform.system() == "Darwin" and deps.which("swiftc"):
        try:
            return VisionBackend(vision_binary(), langs, dpi, max_pages, timeout)
        except RuntimeError as exc:
            if name == "vision":
                raise
            print(f"ocr: Vision backend unavailable ({exc}); using tesseract", file=sys.stderr)
    elif name == "vision":
        if platform.system() != "Darwin":
            raise RuntimeError("the vision backend needs macOS; use --backend tesseract")
        raise RuntimeError(deps.install_hint("swiftc"))
    return TesseractBackend(langs, dpi, max_pages, psm, timeout, min_conf)


# ---------------------------------------------------------------- run loop

@dataclass
class Progress:
    """Counters for stderr progress lines."""

    total_files: int
    total_pages: Optional[int]
    interval: float
    start: float = field(default_factory=lambda: time.monotonic())
    last: float = 0.0
    last_state: Tuple[int, int] = (-1, -1)
    files: int = 0
    pages: int = 0
    errors: int = 0
    ok_pages: int = 0  # pages with text rows (not ERROR)
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def page_done(self) -> None:
        """Count one finished page (called from worker threads)."""
        with self.lock:
            self.pages += 1

    def line(self) -> str:
        """Return one progress line with pages/min and ETA."""
        minutes = max(time.monotonic() - self.start, 1e-6) / 60
        rate = self.pages / minutes
        parts = [f"ocr: {self.files}/{self.total_files} files"]
        if self.total_pages:
            pct = 100.0 * self.pages / self.total_pages
            parts.append(f"{self.pages}/{self.total_pages} pages ({pct:.0f}%)")
        else:
            parts.append(f"{self.pages} pages")
        parts.append(f"{rate:.1f} pages/min")
        if self.total_pages and rate > 0:
            parts.append("ETA " + _duration(max(self.total_pages - self.pages, 0) / rate * 60))
        parts.append(f"errors {self.errors}")
        return ", ".join(parts)

    def tick(self, err: TextIO, force: bool = False) -> None:
        """Print a line when the interval has passed (or when forced) and anything changed."""
        with self.lock:
            now = time.monotonic()
            due = force or now - self.last >= self.interval
            if due and (self.files, self.pages) != self.last_state:
                self.last, self.last_state = now, (self.files, self.pages)
                print(self.line(), file=err, flush=True)


def _duration(seconds: float) -> str:
    """Format seconds as 1h02m03s / 2m03s / 5s."""
    sec = int(seconds)
    hours, rem = divmod(sec, 3600)
    mins, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h{mins:02d}m{secs:02d}s"
    return f"{mins}m{secs:02d}s" if mins else f"{secs}s"


def plan_pages(paths: Sequence[str], counter: Callable[[str], Optional[int]], max_pages: int
               ) -> Tuple[int, int]:
    """Return (expected pages after the cap, files with unknown count counted as 1 page)."""
    total = unknown = 0
    for path in paths:
        count = counter(path)
        if count is None:
            unknown += 1
            count = 1
        total += min(count, max_pages) if max_pages > 0 else count
    return total, unknown


def finish_rows(result: FileResult) -> List[Tuple[str, int, int, str]]:
    """Turn a FileResult into output rows; chars = len(text), 0 for error rows."""
    if not result.rows:
        result.error(0, "no pages produced")
    out = []
    for page, text in result.rows:
        chars = 0 if text.startswith(ERROR_PREFIX) else len(text)
        out.append((result.path, page, chars, text))
    return out


def done_line(result: FileResult) -> str:
    """Return the end-of-file marker written after a file's rows."""
    total = "" if result.total_pages is None else result.total_pages
    return f"{DONE_TAG}\t{tsv.escape(result.path)}\t{total}\n"


def run(paths: Sequence[str], backend: "TesseractBackend | VisionBackend", out: TextIO, workers: int,
        max_pages: int, progress: Progress, err: TextIO) -> Tuple[int, List[Tuple[str, int, int]]]:
    """OCR paths in parallel, writing each file's rows and #done line in one write.

    Returns (error rows, caps as (path, limit, total)).
    """
    caps: List[Tuple[str, int, int]] = []

    def job(path: str) -> FileResult:
        result = FileResult(path)
        if not os.path.isfile(path):
            result.error(0, "file not found")
        elif kind_of(path) is None:
            result.error(0, "unsupported file type (expected PDF or image)")
        else:
            try:
                return backend.ocr(path)
            except Exception as exc:  # noqa: BLE001 - one bad file must not stop the run
                result.error(0, f"internal error: {exc!r}")
        return result

    backend.on_page = progress.page_done
    stop = threading.Event()
    if progress.interval > 0:
        # Timed lines too, so one long PDF still shows its pages moving.
        def ticker() -> None:
            while not stop.wait(progress.interval):
                progress.tick(err)

        threading.Thread(target=ticker, daemon=True).start()
    pool = ThreadPoolExecutor(max_workers=workers)
    try:
        futures = [pool.submit(job, p) for p in paths]
        for future in as_completed(futures):
            result = future.result()
            rows = finish_rows(result)
            out.write("".join(tsv.format_row(r) for r in rows) + done_line(result))
            out.flush()
            with progress.lock:
                progress.files += 1
                progress.errors += sum(1 for r in rows if r[3].startswith(ERROR_PREFIX))
                progress.ok_pages += sum(1 for r in rows if r[1] > 0 and not r[3].startswith(ERROR_PREFIX))
            if max_pages > 0 and result.total_pages and result.total_pages > max_pages:
                caps.append((result.path, max_pages, result.total_pages))
                print(f"ocr: capped {result.path}: {max_pages} of {result.total_pages} pages",
                      file=err, flush=True)
            progress.tick(err)
    except BaseException:
        # Ctrl-C or a failed write: stop queued and running files; unwritten ones are redone.
        pool.shutdown(wait=False, cancel_futures=True)
        backend.stop()
        raise
    finally:
        stop.set()
    pool.shutdown()
    progress.tick(err, force=True)
    return progress.errors, caps


# ---------------------------------------------------------------- CLI

EPILOG = """example:
  python3 ocr.py --list scans.txt --lang pt-BR,en-US --out ocr.tsv
  find work/scans -name '*.pdf' | python3 ocr.py --out ocr.tsv --max-pages 40
  # scans that arrived by e-mail (Outlook PST, Windows Live Mail, Outlook Express): OCR the
  # attachment map of `mail_tool.py attachments --outdir work/atts --map work/atts-map.tsv`
  python3 ocr.py --list work/atts-map.tsv --base work/atts --out work/atts-ocr.tsv

Resume: each finished file ends with a '#done' line. Rerun with the same --out after a crash
or Ctrl-C: files without that line, and files that failed as a whole (page 0 ERROR: not
found, timeout, worker crash), are redone; --retry-errors also redoes files with page errors.
A file capped by --max-pages counts as done: use a new --out to OCR the rest.
From a TSV list, rows whose file is not a PDF or image (.doc, .xls) are skipped and counted.
Tesseract and upside-down scans: a page whose mean word confidence is below --min-conf is read
again turned over and the second reading is kept only when clearly better. PDF pages are turned
180 degrees; image files rely on tesseract orientation detection, which needs a page with
several lines of text (a 2-line image stays unread: check low-chars rows, or use Vision).
If none of the inputs exists, nothing is written and the exit code is 1."""


def build_parser() -> argparse.ArgumentParser:
    """Return the argument parser."""
    parser = argparse.ArgumentParser(
        prog="ocr.py", description=__doc__.split("\n\n")[0],
        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=EPILOG)
    parser.add_argument("paths", nargs="*", help="input files (else --list, else stdin)")
    parser.add_argument("--list", metavar="FILE", help="file with one path per line ('-' = stdin) or a "
                        "TSV from another tool (copy manifest, attachment map, hits)")
    parser.add_argument("--column", metavar="NAME|N",
                        help="path column of a TSV list (default: dest, file or path from the header)")
    parser.add_argument("--base", metavar="DIR",
                        help="folder that relative paths in --list/stdin are joined to (default: the "
                             "current folder, else the list's folder); e.g. the attachment --outdir")
    parser.add_argument("--out", default="-", help="output TSV (default stdout; resume needs a file)")
    parser.add_argument("--retry-errors", action="store_true",
                        help="on resume, also redo files that have page ERROR rows")
    parser.add_argument("--backend", choices=("auto", "vision", "tesseract"), default="auto")
    parser.add_argument("--lang", default="en-US",
                        help="comma list of BCP-47 languages, e.g. pt-BR,en-US (default en-US); "
                             "with --backend tesseract also tesseract codes such as frk or script/Latin")
    parser.add_argument("--dpi", type=int, default=200, help="render resolution for PDF pages (200)")
    parser.add_argument("--max-pages", type=int, default=0,
                        help="OCR at most N pages per file, 0 = all (capped files are reported)")
    parser.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) // 2),
                        help="parallel files (default: CPU count // 2)")
    parser.add_argument("--psm", type=int, default=1, help="tesseract page segmentation mode (1)")
    parser.add_argument("--min-conf", type=float, default=60.0, metavar="N",
                        help="tesseract: reread pages with mean word confidence below N turned "
                             "over, for upside-down scans (60; 0 = off)")
    parser.add_argument("--timeout", type=int, default=600,
                        help="seconds per tesseract/pdftoppm call, and per page for Vision (600)")
    parser.add_argument("--progress-every", type=float, default=15.0, metavar="SEC",
                        help="seconds between progress lines (15)")
    return parser


def _gather(args: argparse.Namespace, skipped: Dict[str, int]) -> List[str]:
    """Collect input paths from positional args, --list or stdin."""
    if args.paths:
        return list(dict.fromkeys(args.paths))
    if args.list and args.list != "-":
        with open(args.list, encoding="utf-8", errors="replace") as fh:
            return read_inputs(fh, args.column, args.base,
                               os.path.dirname(os.path.abspath(args.list)), skipped)
    return read_inputs(sys.stdin, args.column, args.base, None, skipped)


def _check_args(args: argparse.Namespace) -> Optional[str]:
    """Return a usage error message for bad option values, else None."""
    try:
        validate_langs(parse_langs(args.lang), args.backend)
        column_index(args.column)
    except ValueError as exc:
        return str(exc)
    if args.workers < 1 or args.dpi < 30 or args.max_pages < 0 or args.timeout < 1 \
            or not 0 <= args.min_conf <= 100:
        return "--workers must be >= 1, --dpi >= 30, --max-pages >= 0, --timeout >= 1, --min-conf 0..100"
    return None


def _report_inputs(paths: Sequence[str], skipped: Dict[str, int], args: argparse.Namespace,
                   err: TextIO) -> bool:
    """Report skipped non-OCR rows and missing inputs; return True when inputs exist but none is found."""
    if skipped:
        detail = ", ".join(f"{ext} {n}" for ext, n in sorted(skipped.items()))
        print(f"ocr: skipped {sum(skipped.values())} list rows that are not PDF or image ({detail})",
              file=err)
    missing = [p for p in paths if not os.path.exists(p)]
    if missing:
        hint = "" if args.base else ("; relative list paths resolve against the current folder, "
                                     "else the list's folder: --base DIR sets another")
        print(f"ocr: {len(missing)} of {len(paths)} inputs not found, e.g. {missing[0]}{hint}", file=err)
    return bool(paths) and len(missing) == len(paths)


def _plan(backend: "TesseractBackend | VisionBackend", todo: Sequence[str], args: argparse.Namespace,
          err: TextIO) -> Progress:
    """Count pages for progress and print the plan line."""
    if isinstance(backend, VisionBackend):
        counts = vision_page_counts(backend.binary, todo)
        counter: Callable[[str], Optional[int]] = lambda p: counts.get(p)  # noqa: E731
    else:
        pdfinfo = deps.which("pdfinfo")
        counter = lambda p: count_pages(p, pdfinfo)  # noqa: E731
    total, unknown = plan_pages(todo, counter, args.max_pages)
    note = f" ({unknown} files with unknown page count, counted as 1)" if unknown else ""
    print(f"ocr: backend {backend.name}, {len(todo)} files, about {total} pages{note}, "
          f"{args.workers} workers", file=err)
    return Progress(len(todo), total, args.progress_every)


def _silence_stdout() -> None:
    """Point stdout at devnull after a broken pipe so the exit flush does not fail again."""
    try:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    except (OSError, ValueError):
        pass


def main(argv: Optional[List[str]] = None) -> int:
    """CLI entry point."""
    args = build_parser().parse_args(argv)
    err = sys.stderr
    problem = _check_args(args)
    if problem:
        print(f"ocr: {problem}", file=err)
        return 2
    skipped: Dict[str, int] = {}
    try:
        paths = _gather(args, skipped)
    except (OSError, ValueError) as exc:
        print(f"ocr: {exc}", file=err)
        return 2
    if _report_inputs(paths, skipped, args, err):
        print("ocr: no input exists; nothing was written", file=err)
        return 1
    try:
        state = load_done(args.out, set(paths), args.retry_errors)
        todo = [p for p in paths if p not in state.done]
        report_resume(state, args.out, len(paths) - len(todo), len(paths), err)
        if not todo:
            _ensure_header(args.out)
            print("ocr: nothing to do", file=err)
            return 0
        out = tsv.open_text(args.out, "a" if args.out != "-" else "w")
    except (OSError, ValueError) as exc:
        print(f"ocr: cannot use --out {args.out}: {exc}", file=err)
        return 1
    try:
        return _execute(args, todo, out, err)
    finally:
        if out is not sys.stdout:
            try:
                out.close()
            except OSError:
                pass


def _ensure_header(out_path: str) -> None:
    """Create out_path with only the header when it is missing, so an empty run leaves a valid output."""
    if out_path != "-" and not os.path.exists(out_path):
        with tsv.open_text(out_path, "w") as out:
            out.write(tsv.header(COLUMNS))


def _execute(args: argparse.Namespace, todo: Sequence[str], out: TextIO, err: TextIO) -> int:
    """Build the backend, OCR todo into out and print the summary; return the exit code."""
    try:
        backend = choose_backend(args.backend, parse_langs(args.lang), args.dpi, args.max_pages,
                                 args.psm, args.timeout, args.min_conf)
        for warning in backend.check_langs():
            print(f"ocr: {warning}", file=err)
    except RuntimeError as exc:
        print(f"ocr: {exc}", file=err)
        return 1
    progress = _plan(backend, todo, args, err)
    try:
        if args.out == "-" or out.tell() == 0:
            out.write(tsv.header(COLUMNS))
        errors, caps = run(todo, backend, out, args.workers, args.max_pages, progress, err)
    except KeyboardInterrupt:
        print("ocr: interrupted; rerun with the same --out to resume", file=err)
        return 130
    except OSError as exc:
        if isinstance(exc, BrokenPipeError):
            _silence_stdout()
        print(f"ocr: cannot write output: {exc}", file=err)
        return 1
    finally:
        backend.close()
    if caps:
        lost = sum(total_pages - limit for _, limit, total_pages in caps)
        print(f"ocr: {len(caps)} files capped by --max-pages {args.max_pages}: {lost} pages not OCRed",
              file=err)
    if errors:
        print(f"ocr: {errors} error rows (text starts with 'ERROR: ')", file=err)
        if progress.ok_pages == 0:
            print("ocr: no page was OCRed", file=err)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
