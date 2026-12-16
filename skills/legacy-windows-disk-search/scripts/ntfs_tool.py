"""Read an NTFS volume straight from the raw disk or image: inventory, dump-mft, extract, cat.

The source is only ever opened read-only; nothing is mounted. Outputs that resolve to the
source itself, or to any disk device, are refused before anything is opened for writing.
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import argparse  # noqa: E402
import contextlib  # noqa: E402
import hashlib  # noqa: E402
import stat  # noqa: E402
import time  # noqa: E402
import unicodedata  # noqa: E402
from dataclasses import dataclass, field  # noqa: E402
from typing import (Callable, Dict, IO, Iterator, List, Optional, Sequence, Set,  # noqa: E402
                    TextIO, Tuple, Union)

from lwds import ntfs, textnorm, tsv  # noqa: E402
from lwds.rawio import is_windows_device  # noqa: E402

PROG = "ntfs_tool.py"
EPILOG = """examples:
  python3 ntfs_tool.py inventory --source /dev/rdisk4 --volume p2 --out inventory.tsv
  python3 ntfs_tool.py inventory --mft-dump mft.bin --out inventory.tsv
  python3 ntfs_tool.py dump-mft --source disk.img --volume whole --out mft.bin
  python3 ntfs_tool.py extract --source /dev/sdb --list wanted.tsv --outdir work/files
  python3 ntfs_tool.py cat --source disk.img --path "/Users/alice/Desktop/notes.txt"

exit codes: 0 ok, 1 runtime failure or incomplete result (see stderr), 2 usage error
"""
INVENTORY_EPILOG = """example:
  python3 ntfs_tool.py inventory --source disk.img --volume p1 --out inventory.tsv

One row per MFT record, live and deleted. A file with several hard links is listed once,
under its preferred (Win32) name. MFT records that cannot be read (bad sectors) are
zero-filled, counted on stderr and make the exit code 1; the TSV is still complete otherwise.
"""
EXTRACT_EPILOG = """example:
  python3 ntfs_tool.py extract --source disk.img --list hits.tsv --outdir work/files

--list lines (blank lines and lines starting with '#' are ignored, spaces trimmed):
  inventory TSV row   its ref column is used when present, else its path
  digits only         an MFT record number (a file named '1234' needs its full path)
  anything else       an absolute path inside the volume (case-insensitive fallback)
A directory (row, record or path) is extracted with every live file below it. When a path
is not in the directory indexes, the MFT is scanned and every record with that path is
extracted (live first; later records get a '.ref<N>' suffix). Existing copies with the same size and
mtime are skipped; add --verify to re-read the source and redo copies whose sha256 differs.
"""
MANIFEST_COLUMNS = ("sha256", "size", "mtime_utc", "source", "dest")
PROGRESS_EVERY = 500  # files between extract progress lines
_WINDOWS_BAD = '<>:"\\|?*'
_SAFE_CHAR_DEVICES = (os.devnull, "/dev/stdout", "/dev/stderr", "/dev/tty")
_SAFE_CHAR_PREFIXES = ("/dev/fd/", "/dev/pts/", "/dev/ttys")

Identity = Tuple[int, int]
Report = Callable[[str, str, bool], None]  # (volume path, message, counts as failure)


class OutputError(Exception):
    """An output would overwrite the evidence source or a device (usage error, exit 2)."""


@dataclass
class Item:
    """A requested file: by record number, by volume path, or both (inventory row)."""

    ref: Optional[int]
    path: Optional[str]


def _open_volume(source: str, sel: str) -> ntfs.Readable:
    """Open the volume through lwds.volume (imported lazily: --help works without it)."""
    from lwds.volume import open_volume

    return open_volume(source, sel)


def _log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


class Progress:
    """Throttled progress lines on stderr."""

    def __init__(self, label: str, total: int, every: float = 5.0) -> None:
        self.label, self.total, self.every = label, total, every
        self.last = time.monotonic()

    def __call__(self, done: int) -> None:
        now = time.monotonic()
        if now - self.last >= self.every:
            self.last = now
            pct = f" ({100 * done // self.total}%)" if self.total else ""
            _log(f"{self.label}: {done:,}/{self.total:,} records{pct}")


# ---------------------------------------------------------------- evidence protection

def _identity(target: Union[str, int]) -> Optional[Identity]:
    """Return what makes a path or descriptor unique: (dev, inode), or (-1, rdev) for devices."""
    try:
        st = os.stat(target)
    except (OSError, ValueError):
        return None
    if stat.S_ISBLK(st.st_mode) or stat.S_ISCHR(st.st_mode):
        rdev = getattr(st, "st_rdev", None)  # absent on Windows (NUL, CON)
        return None if rdev is None else (-1, rdev)
    return (st.st_dev, st.st_ino)


def protected_ids(args: argparse.Namespace) -> Set[Identity]:
    """Identities of the evidence inputs (--source, --mft-dump)."""
    paths = [getattr(args, "source", None), getattr(args, "mft_dump", None)]
    return {ident for ident in map(_identity, filter(None, paths)) if ident is not None}


def check_output(path: str, protected: Set[Identity], what: str) -> None:
    """Refuse an output path that is the evidence source or a disk device.

    Raises:
        OutputError: when writing to path could damage the evidence.
    """
    if is_windows_device(path):
        raise OutputError(f"{what} {path} is a device: refusing to write to it")
    try:
        st = os.stat(path)
    except OSError:
        return  # does not exist yet
    is_char = stat.S_ISCHR(st.st_mode)
    name = path.lower() if os.name == "nt" else path  # NUL and nul are the same device there
    if stat.S_ISBLK(st.st_mode) or (is_char and name not in _SAFE_CHAR_DEVICES
                                     and not name.startswith(_SAFE_CHAR_PREFIXES)):
        raise OutputError(f"{what} {path} is a device: refusing to write to it")
    if _identity(path) in protected:
        raise OutputError(f"{what} {path} is the evidence source itself: refusing to write to it")


def _check_stdout(protected: Set[Identity]) -> None:
    """Refuse a stdout redirected onto the source or onto a block device."""
    try:
        fd = sys.stdout.fileno()
        st = os.fstat(fd)
    except (AttributeError, OSError, ValueError):
        return  # not a real descriptor (captured or replaced stream)
    if stat.S_ISBLK(st.st_mode) or _identity(fd) in protected:
        raise OutputError("stdout is the evidence source or a disk device: refusing to write")


def check_outputs(args: argparse.Namespace) -> None:
    """Check every output of a command before anything is opened for writing."""
    protected = protected_ids(args)
    targets: List[Tuple[str, str]] = []
    out = getattr(args, "out", None)
    if out and out != "-":
        targets.append((out, "--out"))
        if not _written_in_place(out):
            targets.append((out + ".part", "--out"))
    elif out == "-" or args.command in ("inventory", "cat"):
        _check_stdout(protected)
    if args.command == "extract":
        manifest = args.manifest or os.path.join(args.outdir, "manifest.tsv")
        targets += [(args.outdir, "--outdir"), (manifest, "--manifest")]
    for path, what in targets:
        check_output(path, protected, what)


def _written_in_place(path: str) -> bool:
    """True for an existing target that is not a regular file (FIFO, /dev/null): no '.part'."""
    return os.path.exists(path) and not os.path.isfile(path)


def _utf8_stdout() -> TextIO:
    """Return stdout switched to UTF-8 (TSV data must not depend on the console code page)."""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    return sys.stdout


@contextlib.contextmanager
def _output(path: Optional[str], binary: bool = False) -> Iterator[IO]:
    """Open an output: stdout for None or '-', in place for FIFOs and /dev/null, otherwise
    path + '.part' renamed on success (the partial file is removed on failure)."""
    if not path or path == "-":
        stream: IO = sys.stdout.buffer if binary else _utf8_stdout()
        yield stream
        stream.flush()
        return
    if _written_in_place(path):
        with (open(path, "wb") if binary else tsv.open_text(path, "w")) as fh:
            yield fh
        return
    part = path + ".part"
    try:
        with (open(part, "wb") if binary else tsv.open_text(part, "w")) as fh:
            yield fh
        os.replace(part, path)
    finally:
        if os.path.exists(part):
            os.remove(part)


# ---------------------------------------------------------------- inventory / dump

def _record_problems(counts: ntfs.RecordCounts, stats: ntfs.InventoryStats) -> str:
    """Return the problem counters of an inventory pass for the summary line."""
    return (f"{stats.orphans:,} under /$Orphan, {stats.bad:,} corrupt records skipped, "
            f"{counts.not_file:,} without FILE signature, {counts.torn:,} torn, "
            f"{len(counts.unreadable):,} unreadable")


def _warn_unreadable(label: str, counts: ntfs.RecordCounts) -> int:
    """Log unreadable MFT records; return the exit code they imply."""
    if not counts.unreadable:
        return 0
    refs = ", ".join(map(str, counts.unreadable[:20]))
    more = " ..." if len(counts.unreadable) > 20 else ""
    _log(f"{label}: warning: {len(counts.unreadable):,} MFT records could not be read (bad "
         f"sectors?) and were zero-filled: records {refs}{more}")
    return 1


def cmd_inventory(args: argparse.Namespace) -> int:
    """Write the inventory TSV of every MFT record (live and deleted)."""
    source: Union[ntfs.MftDump, ntfs.NtfsReader]
    volume = None
    if args.mft_dump:
        source = ntfs.MftDump(args.mft_dump, args.record_size)
    else:
        volume = _open_volume(args.source, args.volume)
    try:
        if volume is not None:
            source = ntfs.NtfsReader(volume)
            if source.mft_from_mirror:
                _log(f"inventory: warning: {source.mft_from_mirror}")
        progress = Progress("inventory", source.record_count)
        with _output(args.out) as out:
            stats = ntfs.write_inventory(source.iter_records(), out, progress=progress,
                                         spool_dir=args.tmpdir)
    finally:
        if volume is not None:
            volume.close()
    _log(f"inventory: {stats.records:,} records read; rows: {stats.live:,} live, "
         f"{stats.deleted:,} deleted, {stats.dirs:,} dirs, {stats.files:,} files "
         f"({_record_problems(source.counts, stats)})")
    return _warn_unreadable("inventory", source.counts)


def cmd_dump_mft(args: argparse.Namespace) -> int:
    """Copy the raw $MFT stream (as stored, no fixups applied) to a file."""
    volume = _open_volume(args.source, args.volume)
    try:
        reader = ntfs.NtfsReader(volume)
        if reader.mft_from_mirror:
            _log(f"dump-mft: warning: {reader.mft_from_mirror}")
        done = 0
        progress = Progress("dump-mft", reader.record_count)
        with _output(args.out, binary=True) as fh:
            for chunk in reader.iter_raw_mft():
                fh.write(chunk)
                done += len(chunk)
                progress(done // reader.record_size)
    finally:
        volume.close()
    _log(f"dump-mft: {done:,} bytes ({done // reader.record_size:,} records of "
         f"{reader.record_size} bytes) -> {args.out}")
    return _warn_unreadable("dump-mft", reader.counts)


# ---------------------------------------------------------------- item resolution

def parse_list(path: str) -> List[Item]:
    """Read a list of wanted files: inventory TSV rows, bare record numbers or paths."""
    items: List[Item] = []
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.rstrip("\r\n")
            if not line.strip() or line.startswith("#"):
                continue
            if "\t" in line:
                fields = [tsv.unescape(f) for f in line.split("\t")]
                if len(fields) >= 7:  # inventory row: ref column may be empty (inventory_walk)
                    ref = int(fields[5]) if fields[5].isdigit() else None
                    items.append(Item(ref, fields[6]))
                else:
                    items.append(Item(None, fields[0]))
            elif line.strip().isdigit():
                items.append(Item(int(line.strip()), None))
            else:
                items.append(Item(None, line.strip()))
    return items


def _scan_mft(reader: ntfs.NtfsReader, pending: List[str], tmpdir: Optional[str]
              ) -> Dict[str, List[Tuple[int, str]]]:
    """Find paths missing from the directory indexes by one MFT scan; every match, live first."""
    _log(f"extract: {len(pending)} path(s) not in directory indexes; scanning the MFT")
    exact = {p: p for p in pending}
    folded = {p.casefold(): p for p in pending}
    hits: Dict[str, List[Tuple[str, int, str]]] = {}
    for row in ntfs.iter_inventory(reader.iter_records(), spool_dir=tmpdir):
        want = exact.get(row[6]) or folded.get(row[6].casefold())
        if want:
            hits.setdefault(want, []).append((row[0], row[5], row[6]))
    _warn_unreadable("extract", reader.counts)
    out: Dict[str, List[Tuple[int, str]]] = {}
    for want, rows in hits.items():
        rows.sort(key=lambda r: (r[0] != "ok", r[1]))
        if len(rows) > 1:
            _log(f"extract: {want}: {len(rows)} records match "
                 f"({', '.join(str(r[1]) for r in rows)})")
        out[want] = [(ref, vpath) for _state, ref, vpath in rows]
    return out


def resolve(reader: ntfs.NtfsReader, items: Sequence[Item], tmpdir: Optional[str] = None
            ) -> Tuple[List[Tuple[int, str]], List[str]]:
    """Return ([(ref, path)], [unresolved or unreadable]) for the requested items.

    Paths go through directory indexes first; leftovers (deleted, orphans) need one MFT scan,
    which returns every record with that path (live first).
    """
    found: List[Tuple[int, str]] = []
    pending: List[str] = []
    failed: List[str] = []
    for item in items:
        path = "/" + item.path.strip("/") if item.path else "/"
        try:
            if item.ref is not None:
                found.append((item.ref, item.path or reader.path_of(item.ref)))
                continue
            ref = None if path.startswith("/$Orphan/") else reader.lookup(path)
            if ref is None:
                pending.append(path)
            else:
                found.append((ref, reader.path_of(ref)))  # real on-disk spelling
        except ntfs.NtfsError as exc:  # one bad item must not stop the batch
            failed.append(f"{item.ref if item.ref is not None else path} ({exc})")
    if pending:
        hits = _scan_mft(reader, pending, tmpdir)
        for path in pending:
            found += hits.get(path, [])
        pending = [p for p in pending if p not in hits]
    return found, pending + failed


def _checked_children(reader: ntfs.NtfsReader, dref: int, dpath: str,
                      entries: List[Tuple[int, int, str, int]], report: Report
                      ) -> Iterator[Tuple[int, str, ntfs.FileInfo]]:
    """Yield (ref, path, info) for the index entries that really belong to directory dref.

    An entry counts only when its record is in use, has the indexed sequence number and has a
    FILE_NAME with that name under dref; the path uses that name (Win32 preferred over DOS).
    """
    names: Dict[int, Tuple[int, Set[str]]] = {}
    for child, cseq, name, _ns in entries:
        if child != dref:
            names.setdefault(child, (cseq, set()))[1].add(name)
    base = dpath.rstrip("/")
    for child in sorted(names):
        cseq, indexed = names[child]
        shown = f"{base}/{min(indexed)}"
        try:
            cinfo = reader.file_info(child)
        except ntfs.NtfsError as exc:
            report(shown, str(exc), True)
            continue
        links = sorted((ntfs.NS_RANK.get(ns, 3), name) for ns, parent, name in cinfo.names
                       if parent == dref and name in indexed)
        if not cinfo.in_use or (cseq and cseq != cinfo.seq) or not links:
            report(shown, f"stale index entry: record {child} is no longer this file; skipped",
                   False)
            continue
        yield child, f"{base}/{links[0][1]}", cinfo


def expand(reader: ntfs.NtfsReader, ref: int, path: str, report: Report
           ) -> Iterator[Tuple[ntfs.FileInfo, str]]:
    """Yield (info, path) for a file, or for every live file below a directory.

    Problems (unreadable records or index blocks, stale entries) go to report and never stop
    the walk. A hard-linked file reachable twice in the tree is yielded under both paths.
    """
    stack: List[Tuple[int, str, Optional[ntfs.FileInfo]]] = [(ref, path, None)]
    seen_dirs: Set[int] = set()
    while stack:
        cur, cur_path, info = stack.pop()
        if info is None:
            try:
                info = reader.file_info(cur)
            except ntfs.NtfsError as exc:
                report(cur_path, str(exc), True)
                continue
        if not info.is_dir:
            yield info, cur_path
            continue
        if cur in seen_dirs:
            continue
        seen_dirs.add(cur)
        errors: List[str] = []
        try:
            entries = reader.list_index(cur, errors)
        except ntfs.NtfsError as exc:
            report(cur_path, str(exc), True)
            continue
        for msg in errors:
            report(cur_path, f"{msg}; files listed there are missing", True)
        subdirs = []  # files go out at once; only directories wait on the stack
        for child, child_path, cinfo in _checked_children(reader, cur, cur_path, entries, report):
            if cinfo.is_dir:
                subdirs.append((child, child_path, cinfo))
            else:
                yield cinfo, child_path
        stack.extend(reversed(subdirs))


def safe_relpath(vpath: str) -> str:
    """Map a volume path to a relative host path that cannot escape the output folder."""
    parts = []
    for comp in vpath.split("/"):
        if not comp:
            continue
        comp = comp.replace("\0", "_")
        if comp in (".", ".."):
            comp = comp.replace(".", "_")
        if os.name == "nt":
            comp = "".join("_" if c in _WINDOWS_BAD or ord(c) < 32 else c for c in comp)
            comp = comp.rstrip(". ") or "_"
            if textnorm.windows_reserved(comp):
                comp = "_" + comp  # CON, NUL, COM1.txt ... open a device on Windows
        parts.append(comp)
    return os.path.join(*parts) if parts else "_"


# ---------------------------------------------------------------- extract / cat

def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _dest_key(path: str) -> str:
    """Host path comparison key, insensitive to case and Unicode form (APFS, NTFS hosts)."""
    return unicodedata.normalize("NFC", os.path.abspath(path)).casefold()


@dataclass
class CopyState:
    """Destinations already taken: by earlier runs (manifest) and by this run.

    Keys are _dest_key() values, so names differing only in case never share one file.
    """

    known: Dict[str, Tuple[str, str]]  # key -> (source path, size) from the manifest
    owners: Dict[str, int] = field(default_factory=dict)  # key -> record written this run
    protected: Set[Identity] = field(default_factory=set)  # evidence inputs: never written
    verify: bool = False  # re-hash the source before skipping an existing copy
    listings: Dict[str, Set[str]] = field(default_factory=dict)  # folder -> NFC names on host


def load_state(manifest: str) -> CopyState:
    """Read an existing manifest so a rerun skips finished files and avoids clashes."""
    known: Dict[str, Tuple[str, str]] = {}
    if os.path.exists(manifest):
        with open(manifest, encoding="utf-8", errors="replace") as fh:
            known = {_dest_key(row[4]): (row[3], row[1]) for row in tsv.read_rows(fh)
                     if len(row) >= 5}
    return CopyState(known)


def _host_alias(dest: str, state: CopyState) -> bool:
    """True when dest exists on the host only under another spelling (case-insensitive host)."""
    if not os.path.lexists(dest):
        return False
    folder, name = os.path.split(dest)
    listing = state.listings.get(folder)
    if listing is None:
        listing = {unicodedata.normalize("NFC", n) for n in os.listdir(folder or ".")}
        state.listings[folder] = listing
    return unicodedata.normalize("NFC", name) not in listing


def _pick_dest(dest: str, info: ntfs.FileInfo, vpath: str, state: CopyState) -> str:
    """Give a record its own destination when another one already uses the same path.

    Happens with a live and a deleted file of the same name, same-named orphans, or names
    that differ only in case (one file on macOS and Windows hosts).
    """
    key = _dest_key(dest)
    owner, prior = state.owners.get(key), state.known.get(key)
    if owner is not None:
        clash = owner != info.ref
    elif prior is not None:
        clash = prior != (vpath, str(info.size))
    else:
        clash = _host_alias(dest, state)
    if clash:
        stem, ext = os.path.splitext(dest)
        dest = f"{stem}.ref{info.ref}{ext}"
        key = _dest_key(dest)
    state.owners[key] = info.ref
    return dest


def _source_matches(reader: ntfs.NtfsReader, info: ntfs.FileInfo, dest: str) -> bool:
    """True when the copy at dest has the sha256 of the source stream (re-read now)."""
    digest = hashlib.sha256()
    for chunk in reader.iter_data(info):
        digest.update(chunk)
    return _sha256_file(dest) == digest.hexdigest()


def _already_copied(reader: ntfs.NtfsReader, info: ntfs.FileInfo, dest: str,
                    state: CopyState) -> bool:
    """True when dest holds this file already: same size and mtime (and hash with --verify)."""
    if not os.path.isfile(dest):
        return False
    st = os.stat(dest)
    mtime = ntfs.filetime_unix(info.mtime)
    if st.st_size != info.size or (mtime is not None and abs(st.st_mtime - mtime) >= 2):
        return False
    if state.verify and not _source_matches(reader, info, dest):
        _log(f"redo: {dest} differs from the source")
        return False
    return True


def copy_one(reader: ntfs.NtfsReader, info: ntfs.FileInfo, vpath: str, outdir: str,
             state: CopyState, manifest: TextIO) -> str:
    """Copy one file into outdir (mirroring vpath); return 'copied' or 'skipped'."""
    dest = os.path.join(outdir, safe_relpath(vpath))
    root = os.path.abspath(outdir)
    if os.path.commonpath([root, os.path.abspath(dest)]) != root:
        raise ntfs.NtfsError(f"refusing to write outside --outdir: {vpath}")
    dest = _pick_dest(dest, info, vpath, state)
    part = dest + ".part"
    if {_identity(dest), _identity(part)} & state.protected:
        raise ntfs.NtfsError(f"refusing to overwrite the evidence source: {dest}")
    if _already_copied(reader, info, dest, state):
        key = _dest_key(dest)
        if key not in state.known:
            manifest.write(tsv.format_row([_sha256_file(dest), info.size,
                                           ntfs.filetime_str(info.mtime), vpath, dest]))
            state.known[key] = (vpath, str(info.size))
        return "skipped"
    if not info.in_use:
        _log(f"warning: {vpath} is a deleted record: its clusters may have been reused")
    os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
    digest, size = hashlib.sha256(), 0
    try:
        with open(part, "wb") as fh:
            for chunk in reader.iter_data(info):
                fh.write(chunk)
                digest.update(chunk)
                size += len(chunk)
        os.replace(part, dest)
    finally:
        if os.path.exists(part):
            os.remove(part)
    folder, name = os.path.split(dest)
    if folder in state.listings:
        state.listings[folder].add(unicodedata.normalize("NFC", name))
    mtime = ntfs.filetime_unix(info.mtime)
    if mtime is not None:
        os.utime(dest, (mtime, mtime))
    manifest.write(tsv.format_row([digest.hexdigest(), size, ntfs.filetime_str(info.mtime),
                                   vpath, dest]))
    manifest.flush()
    state.known[_dest_key(dest)] = (vpath, str(size))
    return "copied"


def _items_from_args(args: argparse.Namespace) -> List[Item]:
    if args.ref is not None:
        return [Item(args.ref, None)]
    if args.path:
        return [Item(None, args.path)]
    return parse_list(args.list)


def cmd_extract(args: argparse.Namespace) -> int:
    """Copy files out of the volume with sha256 and a manifest; resumable."""
    volume = _open_volume(args.source, args.volume)
    counts = {"copied": 0, "skipped": 0, "failed": 0, "stale": 0}

    def report(vpath: str, msg: str, failed: bool) -> None:
        counts["failed" if failed else "stale"] += 1
        _log(f"{'failed' if failed else 'warning'}: {vpath}: {msg}")

    try:
        reader = ntfs.NtfsReader(volume)
        if reader.mft_from_mirror:
            _log(f"extract: warning: {reader.mft_from_mirror}")
        found, missing = resolve(reader, _items_from_args(args), args.tmpdir)
        for path in missing:
            _log(f"not found: {path}")
        os.makedirs(args.outdir, exist_ok=True)
        manifest_path = args.manifest or os.path.join(args.outdir, "manifest.tsv")
        state = load_state(manifest_path)
        state.protected = protected_ids(args)
        state.verify = args.verify
        new_file = not os.path.exists(manifest_path)
        with open(manifest_path, "a", encoding="utf-8", newline="\n") as manifest:
            if new_file:
                manifest.write(tsv.header(MANIFEST_COLUMNS))
            for ref, vpath in found:
                for info, fpath in expand(reader, ref, vpath, report):
                    try:
                        counts[copy_one(reader, info, fpath, args.outdir, state, manifest)] += 1
                    except (ntfs.NtfsError, OSError) as exc:
                        report(fpath, str(exc), True)
                    done = counts["copied"] + counts["skipped"] + counts["failed"]
                    if done % PROGRESS_EVERY == 0:
                        _log(f"extract: {done:,} files processed")
    finally:
        volume.close()
    how = "same size, mtime and sha256" if args.verify else "same size and mtime"
    _log(f"extract: {counts['copied']} copied, {counts['skipped']} skipped (already present: "
         f"{how}), {counts['failed']} failed, {counts['stale']} stale index entries ignored, "
         f"{len(missing)} not found; manifest: {manifest_path}")
    return 1 if counts["failed"] or missing else 0


def cmd_cat(args: argparse.Namespace) -> int:
    """Write one file's content to stdout."""
    volume = _open_volume(args.source, args.volume)
    try:
        reader = ntfs.NtfsReader(volume)
        found, missing = resolve(reader, _items_from_args(args), args.tmpdir)
        if missing:
            _log(f"not found: {missing[0]}")
            return 1
        ref, vpath = found[0]
        if len(found) > 1:
            others = ", ".join(str(r) for r, _p in found[1:])
            _log(f"cat: writing record {ref}; other records with this path: {others} (use --ref)")
        info = reader.file_info(ref)
        if info.is_dir:
            _log(f"ntfs_tool: error: {vpath} is a directory")
            return 1
        if not info.in_use:
            _log(f"warning: {vpath} is a deleted record: its clusters may have been reused")
        out = sys.stdout.buffer
        for chunk in reader.iter_data(info):
            out.write(chunk)
        out.flush()
    finally:
        volume.close()
    return 0


# ---------------------------------------------------------------- CLI

def _record_size(text: str) -> int:
    """argparse type for --record-size: 0 (auto) or a power of two from 512 to 65536."""
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {text!r}") from None
    if value and not (512 <= value <= 65536 and not value & (value - 1)):
        raise argparse.ArgumentTypeError("must be 0 or a power of two from 512 to 65536")
    return value


def build_parser() -> argparse.ArgumentParser:
    """Return the argument parser."""
    parser = argparse.ArgumentParser(prog=PROG, description=__doc__, epilog=EPILOG,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    raw = argparse.RawDescriptionHelpFormatter

    def source_args(p: argparse.ArgumentParser, required: bool = True) -> None:
        p.add_argument("--source", required=required,
                       help="raw device (/dev/rdisk4, /dev/sdb, \\\\.\\PhysicalDrive2) or image")
        p.add_argument("--volume", default="auto",
                       help="auto | whole | pN | ldm:NAME | ldm:N | offset:START[+LEN] "
                            "(default: auto)")
        p.add_argument("--tmpdir", help="folder for temporary spool files (default: system temp)")

    def target_args(p: argparse.ArgumentParser, allow_list: bool) -> None:
        group = p.add_mutually_exclusive_group(required=True)
        group.add_argument("--ref", type=int, help="MFT record number")
        group.add_argument("--path", help="absolute path inside the volume (/Users/alice/a.pdf)")
        if allow_list:
            group.add_argument("--list", help="file with inventory TSV rows, paths or refs "
                                              "(rules below)")

    inv = sub.add_parser("inventory", help="TSV of every MFT record (live and deleted)",
                         epilog=INVENTORY_EPILOG, formatter_class=raw)
    source_args(inv, required=False)
    inv.add_argument("--mft-dump", help="parse a raw $MFT dump instead of a volume")
    inv.add_argument("--record-size", type=_record_size, default=0,
                     help="record size of --mft-dump (default: read from the first record)")
    inv.add_argument("--out", help="output TSV (default or '-': stdout)")
    inv.set_defaults(func=cmd_inventory)

    dump = sub.add_parser("dump-mft", help="copy the raw $MFT stream to a file",
                          epilog="example: python3 ntfs_tool.py dump-mft --source disk.img "
                                 "--out mft.bin")
    source_args(dump)
    dump.add_argument("--out", required=True, help="output file ('-': stdout)")
    dump.set_defaults(func=cmd_dump_mft)

    ext = sub.add_parser("extract", help="copy files out with sha256 manifest (resumable)",
                         epilog=EXTRACT_EPILOG, formatter_class=raw)
    source_args(ext)
    target_args(ext, allow_list=True)
    ext.add_argument("--outdir", required=True, help="destination root (volume tree mirrored)")
    ext.add_argument("--manifest", help="manifest TSV (default: OUTDIR/manifest.tsv)")
    ext.add_argument("--verify", action="store_true",
                     help="before skipping an existing copy, re-read the source and compare sha256")
    ext.set_defaults(func=cmd_extract)

    cat = sub.add_parser("cat", help="write one file to stdout",
                         epilog="example: python3 ntfs_tool.py cat --source disk.img "
                                "--ref 1234 > copy.bin")
    source_args(cat)
    target_args(cat, allow_list=False)
    cat.set_defaults(func=cmd_cat)
    return parser


def _usage_errors() -> Tuple[type, ...]:
    """Exceptions reported as usage errors (exit code 2)."""
    errors: List[type] = [OutputError]
    try:
        from lwds.volume import VolumeSelectionError
        errors.append(VolumeSelectionError)
    except ImportError:  # pragma: no cover - volume ships with the skill
        pass
    return tuple(errors)


def _runtime_errors() -> Tuple[type, ...]:
    """Exceptions reported as one-line runtime failures (exit code 1)."""
    errors: List[type] = [ntfs.NtfsError, OSError, RuntimeError, ValueError]
    try:
        from lwds.ldm import LdmError
        errors.append(LdmError)
    except ImportError:  # pragma: no cover - ldm ships with the skill
        pass
    return tuple(errors)


def main(argv: Optional[List[str]] = None) -> int:
    """Run the CLI and return the exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "inventory" and bool(args.source) == bool(args.mft_dump):
        parser.error("inventory needs exactly one of --source or --mft-dump")
    try:
        check_outputs(args)
        return args.func(args)
    except _usage_errors() as exc:
        _log(f"ntfs_tool: error: {exc}")
        return 2
    except _runtime_errors() as exc:
        kind = "not supported" if type(exc).__name__ == "NotSupported" else "error"
        _log(f"ntfs_tool: {kind}: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
