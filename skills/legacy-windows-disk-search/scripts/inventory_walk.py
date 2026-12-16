"""Write the inventory TSV of a mounted folder (FAT32, exFAT, NTFS via the OS, any mount).

Same columns as `ntfs_tool.py inventory` so find_files.py works on both: state is always `ok`,
ref is empty, paths are rooted at the walked folder (`/Users/alice/a.doc`). ctime_utc is the
creation (birth) time where the OS reports one (macOS, BSD, Windows) and empty elsewhere: Linux
st_ctime is an inode change time, not creation. Symlinks and Windows directory junctions are
never followed (counted as symlinks), the walk stays on one filesystem, permission errors are
counted and reported (exit status stays 0: the rest of the inventory is valid), progress goes
to stderr.

Example:
  inventory_walk.py /Volumes/OLDDISK --out work/inventory.tsv
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import argparse  # noqa: E402
import stat  # noqa: E402
import time  # noqa: E402
from dataclasses import dataclass, field  # noqa: E402
from datetime import datetime, timezone  # noqa: E402
from typing import Iterator, List, Optional, Set, TextIO, Tuple  # noqa: E402

from lwds import textnorm, tsv  # noqa: E402

COLUMNS = ("state", "kind", "size", "mtime_utc", "ctime_utc", "ref", "path")
MAX_ERROR_LINES = 20
FILE_ATTRIBUTE_REPARSE_POINT = 0x400


@dataclass
class WalkStats:
    """Counters reported at the end of a walk."""

    files: int = 0
    dirs: int = 0
    symlinks: int = 0
    other_fs: int = 0
    loops: int = 0
    errors: int = 0
    error_samples: List[str] = field(default_factory=list)

    def error(self, path: str, exc: OSError) -> None:
        """Record one error, keeping the first few for the report."""
        self.errors += 1
        if len(self.error_samples) < MAX_ERROR_LINES:
            self.error_samples.append(f"{path}: {exc.strerror or exc}")


def utc(timestamp: Optional[float]) -> str:
    """Format a POSIX timestamp as 'YYYY-MM-DD HH:MM:SS' UTC ('' when missing or invalid)."""
    if timestamp is None:
        return ""
    try:
        return datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    except (OverflowError, OSError, ValueError):
        return ""


def birth_time(st: os.stat_result) -> Optional[float]:
    """Return the creation time when the platform reports one, else None."""
    birth = getattr(st, "st_birthtime", None)
    if birth is not None:
        return birth
    return st.st_ctime if os.name == "nt" else None


def _name(name: str) -> str:
    """Return a printable name even when the on-disk bytes are not valid UTF-8."""
    return os.fsencode(name).decode("utf-8", "replace")


def is_reparse(entry: os.DirEntry, st: os.stat_result) -> bool:
    """Return True for a directory junction or other directory reparse point (never followed).

    Only directories are checked: files with reparse data (OneDrive, deduplication) are real files.
    """
    junction = getattr(entry, "is_junction", None)  # Python 3.12+
    if junction is not None and junction():
        return True
    return bool(getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT)


def dir_identity(entry: os.DirEntry, st: os.stat_result) -> os.stat_result:
    """Return a stat with real st_dev/st_ino for a directory entry.

    On Windows os.DirEntry.stat() reports st_dev and st_ino as 0 (Python docs); os.lstat() fills
    them, so the one-filesystem and loop checks work there too.
    """
    if os.name == "nt" or st.st_dev == 0:
        return os.lstat(entry.path)
    return st


def walk(root: str, stats: WalkStats, cross_mounts: bool = False) -> Iterator[Tuple[str, str, os.stat_result]]:
    """Yield (kind, rooted_path, lstat) for every file and directory below root, sorted per folder."""
    root_st = os.stat(root)
    seen: Set[Tuple[int, int]] = {(root_st.st_dev, root_st.st_ino)}
    stack: List[Tuple[str, str]] = [(root, "")]
    while stack:
        abs_dir, rel_dir = stack.pop()
        try:
            with os.scandir(abs_dir) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError as exc:
            stats.error(rel_dir or "/", exc)
            continue
        subdirs: List[Tuple[str, str]] = []
        for entry in entries:
            rel = f"{rel_dir}/{_name(entry.name)}"
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError as exc:
                stats.error(rel, exc)
                continue
            if stat.S_ISLNK(st.st_mode) or (stat.S_ISDIR(st.st_mode) and is_reparse(entry, st)):
                stats.symlinks += 1
            elif stat.S_ISDIR(st.st_mode):
                try:
                    st = dir_identity(entry, st)
                except OSError as exc:
                    stats.error(rel, exc)
                    continue
                if st.st_dev != root_st.st_dev and not cross_mounts:
                    stats.other_fs += 1
                    continue
                key = (st.st_dev, st.st_ino)
                if st.st_ino and key in seen:
                    stats.loops += 1
                    continue
                seen.add(key)
                stats.dirs += 1
                subdirs.append((entry.path, rel))
                yield "d", rel, st
            elif stat.S_ISREG(st.st_mode):
                stats.files += 1
                yield "f", rel, st
        stack.extend(reversed(subdirs))


def inventory(root: str, out: TextIO, stats: WalkStats, progress: float = 10.0,
              cross_mounts: bool = False, err: Optional[TextIO] = None) -> int:
    """Write inventory rows for root into out; returns the number of rows."""
    err = err or sys.stderr
    out.write(tsv.header(COLUMNS))
    count, last = 0, time.monotonic()
    for kind, rel, st in walk(root, stats, cross_mounts):
        size = st.st_size if kind == "f" else 0
        out.write(tsv.format_row(["ok", kind, size, utc(st.st_mtime), utc(birth_time(st)), "", rel]))
        count += 1
        if progress and time.monotonic() - last >= progress:
            last = time.monotonic()
            print(f"inventory_walk: {count} entries, at {rel}", file=err, flush=True)
    return count


def _inside(child: str, parent: str) -> bool:
    child, parent = os.path.realpath(child), os.path.realpath(parent)
    try:
        return os.path.commonpath([child, parent]) == parent
    except ValueError:  # different Windows drives
        return False


def build_parser() -> argparse.ArgumentParser:
    """Return the argument parser."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], epilog=__doc__.split("\n\n", 1)[1],
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("root", help="mounted folder to walk (read-only)")
    parser.add_argument("--out", default="-", help="output TSV (default stdout); must be outside root")
    parser.add_argument("--progress", type=float, default=10.0, help="seconds between progress lines (0 = off)")
    parser.add_argument("--cross-mounts", action="store_true", help="descend into other filesystems below root")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    """CLI entry point."""
    args = build_parser().parse_args(argv)
    textnorm.utf8_stdio()
    if not os.path.isdir(args.root):
        print(f"inventory_walk: not a folder: {args.root}", file=sys.stderr)
        return 2
    if args.out != "-" and _inside(os.path.dirname(os.path.abspath(args.out)), args.root):
        print("inventory_walk: refusing to write --out inside the walked (evidence) folder", file=sys.stderr)
        return 2
    stats = WalkStats()
    out = tsv.open_text(args.out, "w")
    try:
        count = inventory(args.root, out, stats, args.progress, args.cross_mounts)
    finally:
        if args.out != "-":
            out.close()
    for line in stats.error_samples:
        print(f"inventory_walk: error: {line}", file=sys.stderr)
    print(f"inventory_walk: {count} rows ({stats.files} files, {stats.dirs} dirs); errors {stats.errors}; "
          f"symlinks skipped {stats.symlinks}; loops skipped {stats.loops}; other filesystems skipped "
          f"{stats.other_fs}", file=sys.stderr)
    if stats.errors:
        print("inventory_walk: the inventory is complete except for the unreadable entries above", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
