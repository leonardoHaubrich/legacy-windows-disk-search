"""Find, convert, index and read the mail of an old Windows disk.

Covers Outlook (PST/OST, .msg, attachment caches), Outlook Express (DBX), Windows Mail and
Windows Live Mail (EML), Thunderbird/Mozilla and Eudora (mbox).
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import argparse  # noqa: E402
import json  # noqa: E402
import re  # noqa: E402
import time  # noqa: E402
from concurrent.futures import ProcessPoolExecutor  # noqa: E402
from typing import Dict, Iterable, List, Optional, Sequence, Set, TextIO, Tuple  # noqa: E402

from lwds import mail, textnorm, tsv  # noqa: E402

EPILOG = """examples:
  mail_tool.py find --inventory files.tsv --out mail-stores.tsv
  mail_tool.py convert work/mail/Inbox.dbx work/mail/archive.pst --outdir work/eml
  mail_tool.py index --root work/eml --terms "lease contract" invoice --out mail-index.tsv
  mail_tool.py show work/eml/Inbox.dbx-1a2b3c4d/000042.eml
  mail_tool.py attachments --list emls.txt --outdir atts --map atts-map.tsv --ext pdf,doc,docx
"""

CONVERTIBLE_EXTS = (".dbx", ".pst", ".ost", ".mbx", ".mbox", ".msg")
PARAMS_SUFFIX = ".params.json"
"""Sidecar next to --out / --map recording the options a resumable run was started with."""


def _progress(message: str) -> None:
    """Print a progress line to stderr."""
    print(message, file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------------------------
# find
# ---------------------------------------------------------------------------------------------

def cmd_find(args: argparse.Namespace) -> int:
    """Classify inventory paths (or a folder walk) into mail stores."""
    if bool(args.inventory) == bool(args.root):
        print("error: give exactly one of --inventory or --root", file=sys.stderr)
        return 2
    if args.count and not args.root:
        print("error: --count needs --root (an inventory has no file contents)", file=sys.stderr)
        return 2
    if args.inventory:
        with tsv.open_text(args.inventory) as fh:
            stores = mail.discover(mail.entries_from_inventory(tsv.read_rows(fh)))
    else:
        stores = mail.discover(mail.entries_from_root(args.root))
        if args.count:  # reads every DBX/mbox in full: meant for copies, not an evidence disk over USB
            _progress("counting DBX and mbox messages (reads each store in full) ...")
            _progress(f"{mail.count_exact(stores, args.root)} stores counted exactly")
    table_out: TextIO = sys.stderr if args.out == "-" else sys.stdout
    table_out.write(mail.format_table(stores))
    if args.out:
        out = tsv.open_text(args.out, "w")
        try:
            out.write(tsv.header(mail.STORE_COLUMNS))
            tsv.write_rows(out, (s.row() for s in stores))
        finally:
            if out is not sys.stdout:
                out.close()
        _progress(f"{len(stores)} stores written to {args.out}")
    return 0


# ---------------------------------------------------------------------------------------------
# convert
# ---------------------------------------------------------------------------------------------

def _convert_candidates(sources: Sequence[str]) -> Iterable[str]:
    """Expand folders into the mail store files they contain."""
    for src in sources:
        if os.path.isfile(src):
            yield src
            continue
        for dirpath, dirnames, files in os.walk(src):
            dirnames.sort()
            for name in sorted(files):
                full = os.path.join(dirpath, name)
                low = name.lower()
                if low.endswith(CONVERTIBLE_EXTS):
                    yield full
                elif ("." not in name or name + ".msf" in files) and not low.endswith(".msf") \
                        and mail.sniff_kind(full) == "mbox":
                    yield full


def convert_one(src: str, outdir: str, keep_fragments: bool = True) -> mail.ConvertResult:
    """Convert one store according to its sniffed kind (resumable per store).

    Raises:
        mail.MissingToolError: For PST/OST without readpst or pffexport.
    """
    kind = mail.sniff_kind(src)
    target = mail.store_outdir(outdir, src)
    if kind == "msg":
        if os.path.isfile(target + ".eml"):
            return mail.ConvertResult(src, "msg", 1, outdir=target + ".eml", note="already converted")
        return mail.convert_msg(src, outdir)
    if kind in ("eml", None, "unsupported"):
        note = {"eml": "already .eml: index it directly",
                "unsupported": "format not supported (OE4 .mbx, IncrediMail, Lotus Notes)"}
        return mail.ConvertResult(src, kind or "unknown", note=note.get(kind or "", "not a mail store"))
    done = mail.read_done(target)
    if done is not None:
        return done
    if kind in ("dbx", "dbx-folders"):
        result = mail.convert_dbx(src, target, keep_fragments)
    elif kind == "pst":
        result = mail.convert_pst(src, target)
    else:
        result = mail.convert_mbox(src, target)
    if os.path.isdir(target) and not result.errors:
        mail.mark_done(target, result)  # failed runs are retried next time
    return result


def cmd_convert(args: argparse.Namespace) -> int:
    """Convert DBX, mbox, PST/OST and .msg stores into .eml files."""
    os.makedirs(args.outdir, exist_ok=True)
    log_path = args.log or os.path.join(args.outdir, "convert-log.tsv")
    new_log = not os.path.isfile(log_path)
    total = stores = 0
    failed: List[str] = []
    with tsv.open_text(log_path, "a") as log:
        if new_log:
            log.write(tsv.header(mail.CONVERT_COLUMNS))
        for src in _convert_candidates(args.sources):
            stores += 1
            try:
                result = convert_one(src, args.outdir, not args.skip_fragments)
            except mail.MissingToolError as exc:
                print(f"error: {src}: {exc}", file=sys.stderr)
                result = mail.ConvertResult(src, "pst", errors=1, note=str(exc))
            except Exception as exc:  # noqa: BLE001 - one broken store must not stop the run
                print(f"error: {src}: {type(exc).__name__}: {exc}", file=sys.stderr)
                result = mail.ConvertResult(src, "?", errors=1, note=str(exc))
            total += result.messages
            if result.errors:
                failed.append(src)
            log.write(tsv.format_row(result.row()))
            log.flush()
            extra = f" ({result.note})" if result.note else ""
            print(f"{result.kind:12} {result.messages:7d} msgs {result.fragments:6d} frags  "
                  f"{src}{extra}")
    if not stores:
        eml = sum(1 for _ in mail.iter_mail_files(args.sources, (".eml", ".nws")))
        if eml:  # Windows Mail / Windows Live Mail: one .eml per message, nothing to convert
            _progress(f"no stores need conversion; {eml} .eml files are read directly by "
                      "index, show and attachments")
            return 0
    _progress(f"{total} messages; log: {log_path}")
    if failed:
        _progress(f"{len(failed)} store(s) failed (rerun retries them): " + ", ".join(failed))
    return 1 if failed else 0


# ---------------------------------------------------------------------------------------------
# index
# ---------------------------------------------------------------------------------------------

def _read_list(path: str) -> List[str]:
    """Return non-empty lines of a list file ('-' = stdin); Windows BOM and CRLF are accepted."""
    with tsv.open_text(path) as fh:
        lines = [line.rstrip("\r\n") for line in fh]
    if lines:
        lines[0] = lines[0].lstrip("\ufeff")
    return [line for line in lines if line.strip()]


def _repair_tail(path: str) -> None:
    """Cut a partial last line left by a killed run, so appended rows start on a new line."""
    if path == "-" or not os.path.isfile(path):
        return
    with open(path, "rb+") as fh:
        size = fh.seek(0, os.SEEK_END)
        pos = size
        while pos > 0:
            step = min(65536, pos)
            fh.seek(pos - step)
            block = fh.read(step)
            nl = block.rfind(b"\n")
            if nl != -1:
                pos = pos - step + nl + 1
                break
            pos -= step
        if pos != size:
            fh.truncate(pos)
            _progress(f"note: removed a partial last line from {path} ({size - pos} bytes)")


def _check_params(out_path: str, params: Dict[str, object], resuming: bool) -> Optional[str]:
    """Record the run options next to out_path; on resume, return an error if they changed."""
    if out_path == "-":
        return None
    side = out_path + PARAMS_SUFFIX
    if resuming:
        try:
            with open(side, encoding="utf-8") as fh:
                old = json.load(fh)
        except (OSError, ValueError):
            old = None
        if old != params:
            was = json.dumps(old) if old is not None else "unknown (no " + side + ")"
            return (f"{out_path} was started with other options: {was}; now {json.dumps(params)}. "
                    "Rows already there would not be redone. Use a new output file.")
    with open(side, "w", encoding="utf-8") as fh:
        json.dump(params, fh)
    return None


def _gather(roots: Optional[Sequence[str]], list_file: Optional[str]) -> List[str]:
    """Return mail files from --root folders and/or a --list file."""
    paths: List[str] = list(mail.iter_mail_files(roots or []))
    if list_file:
        paths.extend(_read_list(list_file))
    return paths


def _terms(args: argparse.Namespace) -> List[str]:
    """Collect terms from --terms and --terms-file."""
    terms = textnorm.split_terms(args.terms or [])
    if args.terms_file:
        terms.extend(t for t in _read_list(args.terms_file) if not t.startswith("#"))
    return terms


def cmd_index(args: argparse.Namespace) -> int:
    """Index .eml/.msg files: one TSV row per mail with decoded headers, hits and attachments."""
    if not args.root and not args.list:
        print("error: give --root and/or --list", file=sys.stderr)
        return 2
    terms = _terms(args)
    try:
        mail.build_matcher(terms, args.fuzzy)
    except (ValueError, re.error) as exc:
        print(f"error: bad term: {exc}", file=sys.stderr)
        return 2
    _repair_tail(args.out)
    done = mail.done_paths(args.out, 8)
    problem = _check_params(args.out, {"terms": terms, "fuzzy": bool(args.fuzzy)}, bool(done))
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return 2
    todo = [p for p in _gather(args.root, args.list) if p not in done]
    _progress(f"{len(todo)} mails to index ({len(done)} already in {args.out})")
    new = not os.path.isfile(args.out) or os.path.getsize(args.out) == 0
    count = errors = hit_rows = 0
    start = time.time()
    with tsv.open_text(args.out, "a") as out:
        if new:
            out.write(tsv.header(mail.INDEX_COLUMNS))
        for row in _index_rows(todo, terms, args.fuzzy, args.workers):
            out.write(tsv.format_row(row))
            count += 1
            errors += str(row[4]).startswith("ERROR:")
            hit_rows += bool(row[5])
            if count % args.progress_every == 0:
                out.flush()
                _progress(f"{count}/{len(todo)} indexed, {hit_rows} with hits, "
                          f"{errors} errors, {time.time() - start:.0f}s")
    _progress(f"done: {count} indexed, {hit_rows} with hits, {errors} errors -> {args.out}")
    return 0


def _index_rows(paths: List[str], terms: List[str], fuzzy: bool, workers: int) -> Iterable[list]:
    """Yield index rows, in parallel when workers > 1."""
    if workers <= 1 or len(paths) < 2:
        matcher = mail.build_matcher(terms, fuzzy)
        for path in paths:
            yield mail.index_row(path, matcher)
        return
    with ProcessPoolExecutor(max_workers=workers, initializer=mail.init_worker,
                             initargs=(terms, fuzzy)) as pool:
        yield from pool.map(mail.index_worker, paths, chunksize=16)


# ---------------------------------------------------------------------------------------------
# show
# ---------------------------------------------------------------------------------------------

def cmd_show(args: argparse.Namespace) -> int:
    """Print decoded headers, attachment list and body of one mail."""
    try:
        msg = mail.load_message(mail.load_mail_file(args.path))
    except (OSError, ValueError) as exc:
        print(f"error: {args.path}: {exc}", file=sys.stderr)
        return 1
    summary = mail.summarize(msg)
    lines = [f"Date (UTC): {summary.date_utc}", f"From: {summary.sender}", f"To: {summary.to}"]
    if summary.cc:
        lines.append(f"Cc: {summary.cc}")
    lines.append(f"Subject: {summary.subject}")
    for name in ("Message-ID", "In-Reply-To"):
        value = mail.header(msg, name)
        if value:
            lines.append(f"{name}: {value}")
    for name, size in summary.attachments:
        lines.append(f"Attachment: {name} ({size} bytes)")
    lines.extend(f"Note: {note}" for note in summary.notes)
    body = summary.text
    if args.max_chars and len(body) > args.max_chars:
        body = body[:args.max_chars] + f"\n[... {len(summary.text) - args.max_chars} more chars]"
    sys.stdout.write("\n".join(lines) + "\n\n" + body.rstrip() + "\n")
    return 0


# ---------------------------------------------------------------------------------------------
# attachments
# ---------------------------------------------------------------------------------------------

def cmd_attachments(args: argparse.Namespace) -> int:
    """Extract attachments deduplicated by sha256 and write the attachment map."""
    if not args.root and not args.list:
        print("error: give --root and/or --list", file=sys.stderr)
        return 2
    exts: Optional[Set[str]] = None
    if args.ext:
        exts = {e.strip().lower().lstrip(".") for e in args.ext.split(",") if e.strip()}
    _repair_tail(args.map)
    done_mails = mail.done_paths(args.map, 6)
    params = {"ext": sorted(exts) if exts is not None else None,
              "min_image_bytes": args.min_image_bytes}
    problem = _check_params(args.map, params, bool(done_mails))
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return 2
    os.makedirs(args.outdir, exist_ok=True)
    seen = mail.done_paths(args.map, 0)
    stats = mail.AttachmentStats()
    new = not os.path.isfile(args.map) or os.path.getsize(args.map) == 0
    with tsv.open_text(args.map, "a") as out:
        if new:
            out.write(tsv.header(mail.MAP_COLUMNS))
        for path in _gather(args.root, args.list):
            if path in done_mails:
                stats.skipped_mails += 1
                continue
            stats.mails += 1
            try:
                rows = mail.extract_from_mail(path, args.outdir, seen, stats, exts,
                                              args.min_image_bytes)
            except Exception as exc:  # noqa: BLE001 - one broken mail must not stop the run
                stats.errors += 1
                print(f"error: {path}: {type(exc).__name__}: {exc}", file=sys.stderr)
                continue
            tsv.write_rows(out, rows)
            if stats.mails % args.progress_every == 0:
                out.flush()
                _progress(f"{stats.mails} mails, {stats.written} files written")
    _progress(f"mails {stats.mails} (resumed past {stats.skipped_mails}), attachments "
              f"{stats.attachments}, written {stats.written}, duplicates {stats.duplicates}, "
              f"{_small_images_label(args.min_image_bytes)} {stats.small_images}, "
              f"skipped by --ext {stats.other_ext}, errors {stats.errors}")
    _report_skipped(stats.skipped_images)
    return 1 if stats.errors and not stats.mails - stats.errors else 0


SKIPPED_SHOWN = 20


def _small_images_label(min_bytes: int) -> str:
    """Return the summary label for skipped small images ('off' when the threshold is 0)."""
    return f"skipped small images (<{min_bytes} B)" if min_bytes > 0 else "skipped small images (off)"


def _report_skipped(skipped: Dict[str, Tuple[str, int]]) -> None:
    """Name the distinct small images skipped, so a small scan is never dropped unseen."""
    if not skipped:
        return
    items = sorted(skipped.values(), key=lambda item: -item[1])
    _progress("skipped images (distinct, largest first; rerun with --min-image-bytes 0 to keep "
              "them): " + ", ".join(f"{name} ({size} B)" for name, size in items[:SKIPPED_SHOWN])
              + (f", ... {len(items) - SKIPPED_SHOWN} more" if len(items) > SKIPPED_SHOWN else ""))


# ---------------------------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------------------------

def _positive_int(value: str) -> int:
    """argparse type: an integer >= 1."""
    try:
        number = int(value)
    except ValueError:
        number = 0
    if number < 1:
        raise argparse.ArgumentTypeError(f"expected an integer >= 1, got {value!r}")
    return number


def build_parser() -> argparse.ArgumentParser:
    """Return the argument parser with every subcommand."""
    parser = argparse.ArgumentParser(
        prog="mail_tool.py", description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=EPILOG)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("find", help="list mail stores from an inventory TSV or a folder",
                       epilog="example: mail_tool.py find --inventory files.tsv --out stores.tsv")
    p.add_argument("--inventory", help="inventory TSV from ntfs_tool.py / inventory_walk.py")
    p.add_argument("--root", help="walk this local folder instead of an inventory")
    p.add_argument("--out", help="write the stores TSV here ('-' = stdout, table then on stderr)")
    p.add_argument("--count", action="store_true",
                   help="with --root: read each DBX and mbox to count its messages exactly (use it on "
                        "copies in the work folder; without it binary stores show a '~N' size guess)")
    p.set_defaults(func=cmd_find)

    p = sub.add_parser("convert", help="convert DBX / mbox / PST / OST / .msg stores to .eml",
                       epilog="example: mail_tool.py convert copies/mail --outdir work/eml")
    p.add_argument("sources", nargs="+", help="store files or folders holding them")
    p.add_argument("--outdir", required=True, help="output folder (one subfolder per store)")
    p.add_argument("--skip-fragments", action="store_true",
                   help="do not write DBX chains that lack a header (tails of deleted mail); "
                        "by default they go to <store>/fragments/*.eml and get indexed")
    p.add_argument("--log", help="conversion log TSV (default OUTDIR/convert-log.tsv)")
    p.set_defaults(func=cmd_convert)

    p = sub.add_parser("index", help="index .eml/.msg files into a TSV with term hits",
                       epilog='example: mail_tool.py index --root work/eml --terms "lease contract"'
                              ' --fuzzy --out mail-index.tsv')
    p.add_argument("--root", nargs="+", help="folders (or files) to index")
    p.add_argument("--list", help="file with one mail path per line")
    p.add_argument("--terms", nargs="*", action="extend", help="search terms (comma separated ok; "
                   "'re:<regex>' for a raw regex)")
    p.add_argument("--terms-file", help="one term per line")
    p.add_argument("--fuzzy", action="store_true", help="tolerate OCR-like letter confusions")
    p.add_argument("--out", required=True,
                   help="index TSV (appended; resumable with the same terms: other terms or "
                        "--fuzzy need a new file, see OUT" + PARAMS_SUFFIX + ")")
    p.add_argument("--workers", type=_positive_int, default=min(4, os.cpu_count() or 1))
    p.add_argument("--progress-every", type=_positive_int, default=1000)
    p.set_defaults(func=cmd_index)

    p = sub.add_parser("show", help="print one mail decoded (headers, attachments, body)",
                       epilog="example: mail_tool.py show work/eml/Inbox.dbx-1a2b3c4d/000042.eml")
    p.add_argument("path", help=".eml or .msg file")
    p.add_argument("--max-chars", type=int, default=0, help="cut the body (0 = all)")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("attachments", help="extract attachments deduplicated by sha256",
                       epilog="example: mail_tool.py attachments --list emls.txt --outdir atts "
                              "--map atts-map.tsv --ext pdf,doc,docx,jpg")
    p.add_argument("--list", help="file with one mail path per line")
    p.add_argument("--root", nargs="+", help="folders of .eml/.msg files")
    p.add_argument("--outdir", required=True, help="where '<sha256[:16]><ext>' files go")
    p.add_argument("--map", required=True,
                   help="attachment map TSV (appended; resumable with the same --ext and "
                        "--min-image-bytes, see MAP" + PARAMS_SUFFIX + ")")
    p.add_argument("--ext", help="only these extensions, comma separated (default: all)")
    p.add_argument("--min-image-bytes", type=int, default=mail.MIN_IMAGE_BYTES,
                   help="skip smaller images such as logos; TIFF is always kept and every skipped "
                        f"image is named (default {mail.MIN_IMAGE_BYTES}; 0 = keep all, use it "
                        "when the target is a scan)")
    p.add_argument("--progress-every", type=_positive_int, default=1000)
    p.set_defaults(func=cmd_attachments)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    """Run the CLI; return the exit code."""
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except (OSError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
