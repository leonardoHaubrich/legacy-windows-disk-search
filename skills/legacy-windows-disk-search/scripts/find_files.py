"""Filter a file inventory TSV (from ntfs_tool.py inventory or inventory_walk.py).

Filters combine with AND; repeated values of one filter combine with OR. Output is one path per
line (default), full inventory rows (--rows), or a --summary of the disk: folders, extensions,
years, user profiles and every mail store found (Outlook PST/OST, Outlook Express DBX, Windows
Live Mail, Windows Mail, Thunderbird, Eudora, loose .eml/.msg, address books .wab/.nk2).
--exclude-system never drops mail stores or the documents in Temp / Temporary Internet Files
where Outlook Express and Windows Live Mail put attachments the user opened.

Examples:
  find_files.py inv.tsv --summary
  find_files.py inv.tsv --group mail --rows            # every mail store and message file
  find_files.py inv.tsv --group docs --since 2004-01-01 --until 2006-12-31 --exclude-system
  find_files.py inv.tsv --name "contract,lease" --fuzzy --deleted include --root /Volumes/OLD
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import argparse  # noqa: E402
import re  # noqa: E402
from collections import Counter, defaultdict  # noqa: E402
from dataclasses import dataclass, field  # noqa: E402
from typing import Dict, Iterable, Iterator, List, Optional, Sequence, TextIO, Tuple  # noqa: E402

from lwds import textnorm, tsv  # noqa: E402
from lwds.textextract import ext_of  # noqa: E402

INVENTORY_COLUMNS = ("state", "kind", "size", "mtime_utc", "ctime_utc", "ref", "path")

GROUPS: Dict[str, frozenset] = {
    "docs": frozenset("pdf doc docx xls xlsx odt ods rtf txt ppt pptx odp wps wri".split()),
    "scans": frozenset("pdf tif tiff jpg jpeg png bmp gif".split()),
    "images": frozenset("jpg jpeg png gif bmp tif tiff psd webp heic".split()),
    "archives": frozenset("zip rar 7z gz tgz tar arj cab".split()),
    "mail": frozenset("eml nws dbx pst ost mbx msg mbox imm wab nk2 pab oab".split()),
}
"""Extension groups. 'mail' also matches extensionless stores by location (see mail_store())."""

# (label, extensions, folder marker regex); first match wins. Folder rules and the .msg/.dbx
# extensions ignore program folders (Program Files and its localized names): there they are not mail.
MAIL_RULES: Tuple[Tuple[str, frozenset, Optional[str]], ...] = (
    ("Outlook PST/OST", frozenset({"pst", "ost"}), None),
    ("Outlook Express DBX", frozenset({"dbx"}), r"/outlook express/"),
    ("Windows Live Mail", frozenset(), r"/windows live mail/"),
    ("Windows Mail (Vista)", frozenset(), r"/microsoft/windows mail/"),
    ("Outlook attachment cache", frozenset(),
     r"/content\.outlook/|/(?:temporary internet files|local settings|temp)/(?:[^/]{1,200}/){0,2}olk[0-9a-f]{1,8}/"),
    ("Thunderbird", frozenset(), r"/thunderbird/profiles/[^/]{1,200}/(?:mail|imapmail)/"),
    ("Eudora", frozenset({"mbx"}), r"/eudora/"),
    ("Outlook .msg", frozenset({"msg"}), None),
    ("Loose .eml/.nws", frozenset({"eml", "nws"}), None),
    ("mbox", frozenset({"mbox"}), None),
    ("Address books and Outlook autocomplete", frozenset({"wab", "nk2", "pab", "oab"}), None),
    ("IncrediMail (unsupported)", frozenset({"imm"}), r"/incredimail/"),
)
GATED_EXTS = frozenset({"msg", "dbx"})
"""Extensions reused by programs (Tcl .msg catalogs, Dropbox .dbx): not mail inside program folders."""
PROGRAM_DIRS = (r"^/(?:windows\.old/)?(?:program files(?: \(x86\))?|programme|programmi|programas|"
                r"arquivos de programas(?: \(x86\))?|archivos de programa(?: \(x86\))?|fichiers de programmes|"
                r"programfiler|program|ohjelmatiedostot)/")
NOT_MAIL = r"/\.?dropbox/"
"""Folders whose files reuse mail extensions for something else (Dropbox config.dbx)."""

# Default --exclude-system list (lowercase path regexes). Keep rules below win over it.
SYSTEM_EXCLUDES: Tuple[str, ...] = (
    r"^/(?:windows|winnt|windows\.old/windows)/",
    r"^/(?:windows\.old/)?program files(?: \(x86\))?/",
    r"^/(?:windows\.old/)?programdata/",
    r"^/system volume information/",
    r"^/\$(?:mft|mftmirr|logfile|volume|attrdef|bitmap|boot|badclus|secure|upcase|extend)\b",
    r"^/(?:msocache|recovery|perflogs|config\.msi|i386|drivers|intel|amd|nvidia|boot|efi|\$windows\.~bt"
    r"|\$windows\.~ws|\$sysreset|\$winreagent)/",
    r"^/(?:hiberfil|pagefile|swapfile)\.sys$",
    r"/(?:appdata/local|local settings)/temp/",
    r"/temporary internet files/", r"/inetcache/", r"/inetcookies/",
    r"/appdata/local/microsoft/windows/(?:explorer|webcache|caches|history|notifications)/",
    r"/(?:appdata|application data|local settings)/.{0,200}/(?:cache|cache2|code cache|gpucache|shadercache)/",
    r"/appdata/local/(?:packages|microsoft/windowsapps|microsoft/windows defender)/",
)
RECYCLE_EXCLUDES: Tuple[str, ...] = (r"^/\$recycle\.bin/", r"^/recycler/", r"^/recycled/")
_OFFICE_EXTS = "pdf|doc|docx|xls|xlsx|rtf|odt|ods|wps|wri|ppt|pptx|eml|msg"
_TEMP_EXTS = _OFFICE_EXTS + "|tif|tiff|jpg|jpeg|zip"  # attachments opened from Temp include scans
# Kept even when a system exclude matches: Windows 9x profiles under /Windows, every mail store, and
# documents in the folders where Outlook Express / Windows Live Mail open attachments (Temp, IE cache).
SYSTEM_KEEPS: Tuple[str, ...] = (
    r"^/windows/(?:profiles|application data|desktop|personal|my documents)/",
    r"/(?:local settings|appdata/local)/temp/(?:[^/]{1,255}/){0,2}[^/]{1,255}\.(?:" + _TEMP_EXTS + r")$",
    r"^/windows/temp/(?:[^/]{1,255}/){0,2}[^/]{1,255}\.(?:" + _TEMP_EXTS + r")$",
    r"/(?:temporary internet files/content\.ie5|inetcache/ie)/[^/]{1,64}/[^/]{1,255}\.(?:" + _OFFICE_EXTS + r")$",
    # Root vendor folders (C:\Drivers, C:\Intel) also hold the user's own notes and scanner setups.
    r"^/(?:drivers|intel|amd|nvidia)/(?:[^/]{1,255}/){0,8}[^/]{1,255}\.(?:" + _OFFICE_EXTS + r"|txt|odp)$",
)
DROPPED_SHOWN = 20
"""Dropped rows with a document extension printed on stderr; --dropped writes every one."""

_PROFILE = re.compile(r"^/(?:users|documents and settings|windows/profiles|winnt/profiles)/([^/]+)/", re.I)
_MAIL_COMPILED = tuple((label, exts, re.compile(rx) if rx else None) for label, exts, rx in MAIL_RULES)
_PROGRAM_DIRS = re.compile(PROGRAM_DIRS)
_NOT_MAIL = re.compile(NOT_MAIL)
_TIME_FMT = re.compile(r"^\d{4}-\d{2}-\d{2}(?: \d{2}:\d{2}(?::\d{2})?)?$")


@dataclass
class Row:
    """One inventory row."""

    state: str
    kind: str
    size: int
    mtime: str
    ctime: str
    ref: str
    path: str
    fields: List[str] = field(default_factory=list)

    @property
    def ext(self) -> str:
        """Lowercase extension of the file name."""
        return ext_of(self.path)


def parse_row(fields: List[str]) -> Optional[Row]:
    """Turn TSV fields into a Row; None when the line is malformed."""
    if len(fields) < 7:
        return None
    try:
        size = int(fields[2] or 0)
    except ValueError:
        return None
    fields[-1] = fields[-1].rstrip("\r")  # CRLF inventories (a redirected Windows stdout)
    path = "\t".join(fields[6:]).replace("\\", "/")
    return Row(fields[0], fields[1], size, fields[3], fields[4], fields[5], path, fields)


def read_inventory(sources: Sequence[TextIO], stats: Counter) -> Iterator[Row]:
    """Stream rows from inventory files, counting malformed lines in stats['malformed']."""
    for src in sources:
        for fields in tsv.read_rows(src):
            row = parse_row(fields)
            if row is None:
                stats["malformed"] += 1
                continue
            yield row


def mail_store(path: str) -> Optional[str]:
    """Return the mail store type a path belongs to (e.g. 'Windows Live Mail'), or None."""
    low = path.lower().replace("\\", "/")
    ext = ext_of(low)
    program = bool(_PROGRAM_DIRS.match(low))
    gated = ext in GATED_EXTS and (program or bool(_NOT_MAIL.search(low)))
    for label, exts, rx in _MAIL_COMPILED:
        if ext in exts and not gated:
            return label
        if rx is not None and not program and rx.search(low):
            return label
    return None


def mail_store_root(path: str) -> str:
    """Return what identifies a store: its marker folder, the file itself for single-file stores
    (PST/OST, DBX, mbox), or the parent folder for loose message files (.eml/.msg)."""
    low = path.lower()
    for _label, _exts, rx in _MAIL_COMPILED:
        found = rx.search(low) if rx else None
        if found:
            return path[:found.end()].rstrip("/")
    if ext_of(low) in ("eml", "nws", "msg", "wab", "nk2", "pab", "oab"):
        return path.rsplit("/", 1)[0] or "/"
    return path


def time_bound(value: str, end: bool) -> str:
    """Normalise a --since/--until value to 'YYYY-MM-DD HH:MM:SS' (date-only until = end of day)."""
    if not _TIME_FMT.match(value):
        raise argparse.ArgumentTypeError(f"bad time {value!r}: use YYYY-MM-DD[ HH:MM[:SS]]")
    if len(value) == 10:
        return value + (" 23:59:59" if end else " 00:00:00")
    return value if len(value) == 19 else value + (":59" if end else ":00")


@dataclass
class Filter:
    """Compiled filter options; matches() is called once per row."""

    exts: frozenset = frozenset()
    mail: bool = False
    name: Optional[textnorm.Terms] = None
    path_terms: Optional[textnorm.Terms] = None
    since: str = ""
    until: str = ""
    time_field: str = "mtime"
    under: Tuple[str, ...] = ()
    excludes: Optional["re.Pattern[str]"] = None
    keeps: Optional["re.Pattern[str]"] = None
    hard_excludes: Optional["re.Pattern[str]"] = None
    deleted: str = "include"
    kind: str = "f"
    min_size: int = 0
    max_size: int = -1
    stats: Counter = field(default_factory=Counter)
    dropped_docs: List[str] = field(default_factory=list)
    dropped_out: Optional[TextIO] = None

    def matches(self, row: Row) -> bool:
        """Return True when row passes every filter.

        Exclusions are applied last, so the rows counted (and listed) as dropped are only those
        that every other filter would have kept.
        """
        if not self._passes(row):
            return False
        low = row.path.lower()
        reason = ""
        if self.hard_excludes is not None and self.hard_excludes.search(low):
            reason = "recycle/path"  # --exclude-recycle / --exclude-path: the user's own choice
        elif self.excludes is not None and self.excludes.search(low):
            if not ((self.keeps is not None and self.keeps.search(low)) or mail_store(low)):
                reason = "system"
        if not reason:
            return True
        self.stats["excluded"] += 1
        if self.dropped_out is not None:
            self.dropped_out.write(tsv.format_row([reason, row.path]))
        if reason == "system" and row.ext in GROUPS["docs"]:
            self.stats["excluded_docs"] += 1
            if len(self.dropped_docs) < DROPPED_SHOWN:
                self.dropped_docs.append(row.path)
        return False

    def _passes(self, row: Row) -> bool:
        """Return True when row passes every filter except the exclusions."""
        if self.kind != "any" and row.kind != self.kind:
            return False
        is_deleted = row.state == "del"
        if (self.deleted == "only" and not is_deleted) or (self.deleted == "exclude" and is_deleted):
            return False
        if row.size < self.min_size or (self.max_size >= 0 and row.size > self.max_size):
            return False
        low = row.path.lower()
        if self.under and not any(low == u.rstrip("/") or low.startswith(u) for u in self.under):
            return False
        if (self.exts or self.mail) and row.ext not in self.exts and not (self.mail and mail_store(low)):
            return False
        if self.since or self.until:
            stamp = row.ctime if self.time_field == "ctime" else row.mtime
            if not stamp:
                self.stats["no_time"] += 1
                return False
            if (self.since and stamp < self.since) or (self.until and stamp > self.until):
                return False
        base = low.rsplit("/", 1)[-1]
        if self.name is not None and not self.name.regex.search(textnorm.prepare(base)):
            return False
        return self.path_terms is None or self.path_terms.regex.search(textnorm.prepare(low)) is not None


def _alternation(patterns: Iterable[str]) -> Optional["re.Pattern[str]"]:
    parts = list(patterns)
    return re.compile("|".join(f"(?:{p})" for p in parts)) if parts else None


def build_filter(args: argparse.Namespace) -> Filter:
    """Create a Filter from parsed CLI arguments."""
    exts = {e.lower().lstrip(".") for value in args.ext for e in value.split(",") if e.strip()}
    for group in args.group:
        exts |= GROUPS[group]
    excludes: List[str] = list(SYSTEM_EXCLUDES) if args.exclude_system else []
    hard: List[str] = list(RECYCLE_EXCLUDES) if args.exclude_recycle else []
    hard += [re.escape(p.lower().replace("\\", "/")) for p in args.exclude_path]
    terms = textnorm.split_terms(args.name)
    path_terms = textnorm.split_terms(args.path)
    under = tuple(u.lower().replace("\\", "/").rstrip("/") + "/" for u in args.under)
    return Filter(
        exts=frozenset(exts), mail="mail" in args.group,
        name=textnorm.compile_terms(terms, args.fuzzy) if terms else None,
        path_terms=textnorm.compile_terms(path_terms, args.fuzzy) if path_terms else None,
        since=args.since or "", until=args.until or "", time_field=args.time, under=under,
        excludes=_alternation(excludes), keeps=_alternation(SYSTEM_KEEPS) if args.exclude_system else None,
        hard_excludes=_alternation(hard),
        deleted=args.deleted, kind=args.kind, min_size=args.min_size,
        max_size=args.max_size if args.max_size is not None else -1)


# ---------------------------------------------------------------- summary

@dataclass
class Summary:
    """Counters accumulated for --summary."""

    depth: int = 1
    count_dirs: bool = True
    files: int = 0
    dirs: int = 0
    deleted: int = 0
    bytes: int = 0
    folders: Counter = field(default_factory=Counter)
    exts: Counter = field(default_factory=Counter)
    years: Counter = field(default_factory=Counter)
    profiles: Counter = field(default_factory=Counter)
    mail_count: Counter = field(default_factory=Counter)
    mail_bytes: Counter = field(default_factory=Counter)
    mail_roots: Dict[str, Counter] = field(default_factory=lambda: defaultdict(Counter))

    def add(self, row: Row) -> None:
        """Account one row."""
        if row.kind == "d":
            self.dirs += 1
            return
        self.files += 1
        self.bytes += row.size
        self.deleted += row.state == "del"
        parts = row.path.strip("/").split("/")
        self.folders["/" + "/".join(parts[:min(self.depth, len(parts) - 1)])] += 1
        self.exts[row.ext or "(none)"] += 1
        self.years[row.mtime[:4] or "(no time)"] += 1
        profile = _PROFILE.match(row.path.lower())
        if profile:
            self.profiles[row.path[profile.start(1):profile.end(1)]] += 1
        store = mail_store(row.path)
        if store:
            self.mail_count[store] += 1
            self.mail_bytes[store] += row.size
            self.mail_roots[store][mail_store_root(row.path)] += 1

    def render(self, top: int) -> str:
        """Return the summary as plain text."""
        dirs = str(self.dirs) if self.count_dirs else "not counted (--kind any)"
        lines = [f"files {self.files}  dirs {dirs}  deleted files {self.deleted}  "
                 f"bytes {_human(self.bytes)}", "", "== mail stores (Outlook, Outlook Express, Windows Live Mail, "
                 "Windows Mail, Thunderbird, Eudora)"]
        if not self.mail_count:
            lines.append("  none found (check deleted rows and $Orphan paths too)")
        else:
            lines.append("  list them: --group mail --rows; convert and index: mail_tool.py (PST/OST need readpst)")
        for store, count in self.mail_count.most_common():
            lines.append(f"  {store}: {count} files, {_human(self.mail_bytes[store])}")
            for root, n in self.mail_roots[store].most_common(5):
                lines.append(f"      {n:>7}  {root}")
        lines += _block("user profiles", self.profiles, top)
        lines += _block(f"top folders (depth {self.depth})", self.folders, top)
        lines += _block("extensions", self.exts, top)
        lines += ["", "== years (mtime)"] + [f"  {y}: {n}" for y, n in sorted(self.years.items())]
        return "\n".join(lines) + "\n"


def _block(title: str, counter: Counter, top: int) -> List[str]:
    lines = ["", f"== {title}"]
    lines += [f"  {n:>8}  {key}" for key, n in counter.most_common(top)]
    if len(counter) > top:
        lines.append(f"  ... {len(counter) - top} more (raise --top)")
    return lines


def _human(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


# ---------------------------------------------------------------- CLI

def build_parser() -> argparse.ArgumentParser:
    """Return the argument parser."""
    parser = argparse.ArgumentParser(
        description=__doc__.split("\n\n")[0], epilog=__doc__.split("Examples:")[1],
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("inventory", nargs="+", help="inventory TSV file(s); '-' for stdin")
    parser.add_argument("--name", action="append", default=[], help="terms matched on the file name (comma list)")
    parser.add_argument("--path", action="append", default=[], help="terms matched anywhere in the path")
    parser.add_argument("--fuzzy", action="store_true", help="OCR/typo tolerant name and path terms")
    parser.add_argument("--ext", action="append", default=[], help="extensions, comma list (pdf,doc)")
    parser.add_argument("--group", action="append", default=[], choices=sorted(GROUPS),
                        help="extension group; 'mail' also finds stores by location (Windows Live Mail, ...)")
    parser.add_argument("--since", type=lambda v: time_bound(v, False), help="YYYY-MM-DD[ HH:MM:SS] UTC")
    parser.add_argument("--until", type=lambda v: time_bound(v, True), help="inclusive; date = whole day")
    parser.add_argument("--time", choices=("mtime", "ctime"), default="mtime", help="time column for since/until")
    parser.add_argument("--under", action="append", default=[], help="path prefix (case-insensitive)")
    parser.add_argument("--exclude-system", action="store_true",
                        help="drop Windows, Program Files, ProgramData, caches, drivers; keeps profiles, mail "
                             "stores and documents in Temp / IE cache (attachments opened from Outlook Express "
                             "and Windows Live Mail)")
    parser.add_argument("--dropped", metavar="TSV",
                        help="write every row dropped by an exclusion here (#reason path); document-type "
                             "rows dropped as system files are also printed on stderr")
    parser.add_argument("--exclude-recycle", action="store_true",
                        help="also drop $Recycle.Bin/RECYCLER (applies to mail files too)")
    parser.add_argument("--exclude-path", action="append", default=[],
                        help="extra path substring to drop (applies to mail files too)")
    parser.add_argument("--deleted", choices=("include", "exclude", "only"), default="include")
    parser.add_argument("--kind", choices=("f", "d", "any"), default="f", help="files (default), dirs or both")
    parser.add_argument("--min-size", type=int, default=0, help="bytes")
    parser.add_argument("--max-size", type=int, default=None, help="bytes")
    parser.add_argument("--rows", action="store_true", help="print full inventory rows (with header)")
    parser.add_argument("--root", default="", help="prefix output paths with this mount point")
    parser.add_argument("--summary", action="store_true", help="counts per folder, extension, year, mail store")
    parser.add_argument("--depth", type=int, default=1, help="folder depth for --summary (default 1)")
    parser.add_argument("--top", type=int, default=25, help="lines per --summary block (default 25)")
    parser.add_argument("--out", default="-", help="output file (default stdout)")
    return parser


def run(args: argparse.Namespace, sources: Sequence[TextIO], out: TextIO,
        dropped: Optional[TextIO] = None) -> Tuple[Counter, List[str]]:
    """Filter rows from sources into out; returns (stats counters, document paths dropped as system files)."""
    filt = build_filter(args)
    filt.dropped_out = dropped
    stats = filt.stats
    summary = Summary(depth=max(1, args.depth), count_dirs=args.kind != "f") if args.summary else None
    if args.rows and not summary:
        out.write(tsv.header(INVENTORY_COLUMNS))
    for row in read_inventory(sources, stats):
        stats["rows"] += 1
        if not filt.matches(row):
            continue
        stats["matched"] += 1
        if summary is not None:
            summary.add(row)
        elif args.rows:
            out.write(tsv.format_row(row.fields[:6] + [row.path]))
        else:
            out.write(tsv.escape(args.root.rstrip("/") + row.path if args.root else row.path) + "\n")
    if summary is not None:
        out.write(summary.render(args.top))
    return stats, filt.dropped_docs


def main(argv: Optional[List[str]] = None) -> int:
    """CLI entry point."""
    args = build_parser().parse_args(argv)
    textnorm.utf8_stdio()
    try:
        sources = [tsv.open_text(p) for p in args.inventory]
    except OSError as exc:
        print(f"find_files: {exc}", file=sys.stderr)
        return 1
    dropped = None
    try:
        out = tsv.open_text(args.out, "w")
        if args.dropped:
            dropped = tsv.open_text(args.dropped, "w")
            dropped.write(tsv.header(("reason", "path")))
        stats, shown = run(args, sources, out, dropped)
    except ValueError as exc:
        print(f"find_files: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"find_files: {exc}", file=sys.stderr)
        return 1
    finally:
        for src in sources:
            if src is not sys.stdin:
                src.close()
        if dropped is not None:
            dropped.close()
    if args.out != "-":
        out.close()
    msg = f"find_files: {stats['matched']} of {stats['rows']} rows matched"
    if stats["no_time"]:
        msg += f"; {stats['no_time']} rows dropped by the time filter because they have no timestamp"
    if stats["excluded"]:
        msg += f"; {stats['excluded']} rows dropped by system/recycle/path exclusions"
    if stats["malformed"]:
        msg += f"; {stats['malformed']} malformed lines skipped"
    print(msg, file=sys.stderr)
    if shown:
        print(f"find_files: {stats['excluded_docs']} document-type files dropped as system files; check "
              "they are not the user's:", file=sys.stderr)
        for path in shown:
            print(f"  {path}", file=sys.stderr)
        if stats["excluded_docs"] > len(shown):
            more = stats["excluded_docs"] - len(shown)
            print(f"  ... {more} more (--dropped FILE lists every dropped row)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
