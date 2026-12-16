"""Copy listed files to a destination with sha256 verification, kept mtimes and a manifest.

Sources come from a mounted evidence volume (paths rooted at the volume plus --root, as printed by
find_files.py) or from a work folder (absolute paths). Each file is read once (hashed while
copying into `<dest>.part`), the copy is re-read and hashed, and only a matching copy is renamed
into place. The manifest TSV (`#sha256 size mtime_utc source dest`) doubles as the resume log.
The destination may never lie inside --root, inside a source file's folder, or on an attached
disk (/Volumes, /media, /mnt, other Windows drive) that holds a source; override the last rule
with --allow-same-volume when that disk is a work disk, not evidence. Each copy is also checked on
its own: a listed path with a '..' component, or one whose target would leave --dest, enter --root,
hit the source or the manifest, is refused and counted as failed (a source file named like the
manifest is copied under a __<hash8> name instead).

Naming: a list line may carry a second TSV column, `source<TAB>new name`, for the delivered file
name. --name-from-map ATTS-MAP names each listed attachment copy (a `<sha256[:16]>.ext` file of
mail_tool.py attachments) `YYYY-MM-DD original name.ext` from its earliest mail, and fills the
manifest's `origin` column with that mail's path. A source already in the manifest keeps its first
name on rerun: deliver into a new --dest to rename.

Examples:
  find_files.py inv.tsv --group mail | copyout.py --root /Volumes/OLD --dest work/mail-stores
  copyout.py --list found.txt --dest deliver --flat
  copyout.py --list found.txt --dest deliver --flat --name-from-map work/atts-map.tsv
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import argparse  # noqa: E402
import hashlib  # noqa: E402
import re  # noqa: E402
import time  # noqa: E402
from collections import Counter  # noqa: E402
from dataclasses import dataclass  # noqa: E402
from datetime import datetime, timezone  # noqa: E402
from typing import Callable, Dict, List, Optional, Set, TextIO, Tuple  # noqa: E402

from lwds import textnorm, tsv  # noqa: E402

MANIFEST_COLUMNS = ("sha256", "size", "mtime_utc", "source", "dest", "origin")
"""origin: the mail an attachment came from (--name-from-map), else empty. Always the last column."""
MAP_FILE, MAP_DATE, MAP_NAME, MAP_MAIL = 0, 3, 5, 6
"""Columns of mail_tool.py's attachment map (#file sha256 bytes mail_date subject original_name mail_path)."""
_UNSAFE = re.compile(r"[\x00-\x1f/\\:*?\"<>|]+")
CHUNK = 1024 * 1024
EXTERNAL_MOUNT_PREFIXES = ("/Volumes/", "/media/", "/mnt/", "/run/media/")


@dataclass(frozen=True)
class Job:
    """One planned copy: the path as listed, the real source path, the destination and why it is refused."""

    listed: str
    source: str
    dest: str
    error: str = ""
    origin: str = ""


def mount_point(path: str) -> str:
    """Return the mount point that contains path."""
    current = os.path.realpath(path)
    while not os.path.ismount(current):
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return current


def external_mount(path: str) -> Optional[str]:
    """Return the mount point of path when it is an attached disk (where evidence lives), else None.

    Attached disks are mounts under /Volumes, /media, /mnt, /run/media, or a non-system Windows drive.
    """
    mount = mount_point(path)
    if os.name == "nt":
        system = os.environ.get("SystemDrive", "C:").upper()
        return mount if not mount.upper().startswith(system) else None
    return mount if mount.startswith(EXTERNAL_MOUNT_PREFIXES) else None


def inside(child: str, parent: str) -> bool:
    """Return True when real path child is parent or below it."""
    child, parent = os.path.realpath(child), os.path.realpath(parent)
    try:
        return os.path.commonpath([child, parent]) == parent
    except ValueError:  # different Windows drives
        return False


def check_destination(dest: str, root: Optional[str], sources: List[str], allow_same_volume: bool) -> str:
    """Return '' when dest is safe, else the reason to refuse writing there."""
    if root and inside(dest, root):
        return f"destination is inside the source root {root}"
    for folder in sorted({os.path.dirname(s) for s in sources}):
        if inside(dest, folder):
            return f"destination is inside the source folder {folder}"
    if not allow_same_volume:
        mounts = {external_mount(s) for s in sources if os.path.exists(s)}
        for mount in sorted(m for m in mounts if m):
            if inside(dest, mount):
                return f"destination is on the source volume {mount} (use --allow-same-volume for work folders)"
    return ""


def flat_name(listed: str, used: Set[str], key: str = "") -> str:
    """Return a collision-safe flat file name; the suffix depends only on key (default the listed path)."""
    base = os.path.basename(listed.rstrip("/")) or "unnamed"
    if base.lower() not in used:
        used.add(base.lower())
        return base
    stem, ext = os.path.splitext(base)
    digest = hashlib.sha256((key or listed).encode("utf-8", "surrogateescape")).hexdigest()
    name = f"{stem}__{digest[:8]}{ext}"
    used.add(name.lower())
    return name


def safe_file_name(name: str) -> str:
    """Return name usable as one file name on every OS ('' when nothing usable is left)."""
    name = re.sub(r"\s+", " ", _UNSAFE.sub(" ", name)).strip().strip(".").strip()
    if textnorm.windows_reserved(name):
        name = "_" + name  # 'CON.pdf' cannot be created on Windows
    return "" if name in ("", ".", "..") else name[:200]


def load_attachment_map(path: str) -> Dict[str, Tuple[str, str]]:
    """Return {attachment file name: (delivery name, origin mail path)} from an attachment map.

    The earliest dated mail of each file wins (undated rows only when no row has a date). The
    name is 'YYYY-MM-DD original name' with the saved file's extension added when missing.

    Raises:
        OSError: When the map cannot be read.
    """
    best: Dict[str, Tuple[str, str, str]] = {}
    with tsv.open_text(path) as handle:
        for row in tsv.read_rows(handle):
            if len(row) <= MAP_MAIL or not row[MAP_FILE]:
                continue
            key, date = row[MAP_FILE], row[MAP_DATE]
            old = best.get(key)
            if old is None or (date and (not old[0] or date < old[0])):
                best[key] = (date, row[MAP_NAME], row[MAP_MAIL])
    names: Dict[str, Tuple[str, str]] = {}
    for key, (date, original, mail_path) in best.items():
        ext = os.path.splitext(key)[1]
        original = safe_file_name(original.replace("\\", "/").rsplit("/", 1)[-1]) or key
        if ext and not original.lower().endswith(ext.lower()):
            original += ext
        names[key] = (f"{date[:10]} {original}" if date else original, mail_path)
    return names


def has_parent_ref(listed: str) -> bool:
    """Return True when a listed path has a '..' component ('/' or '\\' separated)."""
    return ".." in re.split(r"[/\\]", listed)


def refuse_target(target: str, source: str, dest: str, root: Optional[str], manifest: str) -> str:
    """Return '' when target is a safe place for a copy, else the reason to refuse it."""
    if not inside(target, dest) or os.path.realpath(target) == os.path.realpath(dest):
        return "target falls outside --dest"
    if root and inside(target, root):
        return "target falls inside --root"
    if os.path.realpath(target) == os.path.realpath(source):
        return "target is the source itself"
    real = os.path.normcase(os.path.realpath(target))
    if real in {os.path.normcase(os.path.realpath(manifest + s)) for s in ("", ".part")}:
        return "target is the manifest"
    return ""


def _avoid_manifest(target: str, listed: str, manifest: str) -> str:
    """Rename a copy that would land on the manifest (a delivered work folder's own manifest.tsv)."""
    if os.path.normcase(os.path.abspath(target)) != os.path.normcase(os.path.abspath(manifest)):
        return target
    stem, ext = os.path.splitext(target)
    return f"{stem}__{hashlib.sha256(listed.encode('utf-8', 'surrogateescape')).hexdigest()[:8]}{ext}"


def source_path(item: str, root: Optional[str]) -> str:
    """Return the real path of a listed item (volume path under root, or a local path)."""
    return os.path.join(root, item.lstrip("/\\")) if root else os.path.abspath(item)


def plan(listed: List[str], root: Optional[str], dest: str, flat: bool, done: Dict[str, str],
         reserved: Set[str], manifest: str = "", names: Optional[Dict[str, Tuple[str, str]]] = None
         ) -> List[Job]:
    """Map listed paths to jobs; paths already in the manifest keep their previous destination.

    names maps a listed path to (delivery file name, origin); the name replaces the copy's base
    name (collisions get a __<hash8> suffix). A job whose path has a '..' component or whose
    target would fall outside dest, inside root, on the source or on the manifest carries
    `error` and is never copied.
    """
    names = names or {}
    manifest = manifest or os.path.join(dest, "manifest.tsv")
    sources = [source_path(p, root) for p in listed]
    try:
        base = os.path.commonpath([os.path.dirname(s) for s in sources]) if sources and not root else ""
    except ValueError:  # sources on different Windows drives
        base = ""
    used = set(reserved) | {os.path.basename(d).lower() for d in done.values()}
    jobs = []
    for item, source in zip(listed, sources):
        if root and has_parent_ref(item):
            jobs.append(Job(item, source, "", "listed path has a '..' component"))
            continue
        name, origin = names.get(item, ("", ""))
        if item in done:
            target = done[item]
        elif flat:
            target = os.path.join(dest, flat_name(name or item, used, item))
        else:
            rel = item.lstrip("/\\") if root else (os.path.relpath(source, base) if base else
                                                   os.path.splitdrive(source)[1].lstrip("/\\"))
            if name:
                rel = os.path.join(os.path.dirname(rel), name)
            target = _avoid_manifest(os.path.join(dest, rel), item, manifest)
        jobs.append(Job(item, source, target, refuse_target(target, source, dest, root, manifest), origin))
    return jobs


def sha256_file(path: str) -> str:
    """Return the sha256 hex digest of a file."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def copy_verified(source: str, dest: str) -> Tuple[str, int, float]:
    """Copy source to dest via dest.part, verify sha256 of the copy, keep times; returns (sha, size, mtime).

    Raises:
        OSError: On read/write errors.
        ValueError: When the copy's hash differs from the source's.
    """
    fd = os.open(source, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    part = dest + ".part"
    digest = hashlib.sha256()
    size = 0
    with os.fdopen(fd, "rb") as src:  # opened first: a missing source creates no destination folders
        os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
        with open(part, "wb") as out:
            st = os.fstat(src.fileno())
            for chunk in iter(lambda: src.read(CHUNK), b""):
                digest.update(chunk)
                out.write(chunk)
                size += len(chunk)
    source_sha = digest.hexdigest()
    if sha256_file(part) != source_sha:
        os.remove(part)
        raise ValueError(f"sha256 mismatch after copy: {source}")
    os.replace(part, dest)
    os.utime(dest, ns=(st.st_atime_ns, st.st_mtime_ns))
    return source_sha, size, st.st_mtime


def load_manifest(path: str) -> Dict[str, str]:
    """Return {listed source: dest} from an existing manifest (empty when missing)."""
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8", errors="replace") as handle:
        return {row[3]: row[4] for row in tsv.read_rows(handle) if len(row) >= 5}


def _utc(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def run_jobs(jobs: List[Job], done: Dict[str, str], manifest: TextIO, progress: float,
             err: Optional[TextIO] = None) -> Counter:
    """Copy every job not already done; append manifest rows; returns counters."""
    err = err or sys.stderr
    stats: Counter = Counter()
    last = time.monotonic()
    for job in jobs:
        if job.error:
            stats["failed"] += 1
            print(f"copyout: FAILED {job.listed}: refused: {job.error}", file=err)
            continue
        if job.listed in done and os.path.exists(job.dest):
            stats["skipped"] += 1
            continue
        try:
            sha, size, mtime = copy_verified(job.source, job.dest)
        except (OSError, ValueError) as exc:
            stats["failed"] += 1
            print(f"copyout: FAILED {job.listed}: {exc}", file=err)
            continue
        manifest.write(tsv.format_row([sha, size, _utc(mtime), job.listed, job.dest, job.origin]))
        manifest.flush()
        stats["copied"] += 1
        stats["bytes"] += size
        if progress and time.monotonic() - last >= progress:
            last = time.monotonic()
            print(f"copyout: {stats['copied']} copied, {stats['bytes']} bytes", file=err, flush=True)
    return stats


def build_parser() -> argparse.ArgumentParser:
    """Return the argument parser."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], epilog=__doc__.split("\n\n", 1)[1],
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--list", default="-",
                        help="file with one path per line, optionally 'path<TAB>new name' (default stdin)")
    parser.add_argument("--name-from-map", metavar="ATTS_MAP",
                        help="name attachment copies 'YYYY-MM-DD original name.ext' from mail_tool.py's "
                             "attachment map and record the mail in the manifest's origin column")
    parser.add_argument("--root", help="mount point the listed volume paths are relative to")
    parser.add_argument("--dest", required=True, help="destination folder (never inside the source)")
    parser.add_argument("--flat", action="store_true", help="no folders; collisions get a __<hash8> suffix")
    parser.add_argument("--manifest", help="manifest/resume TSV (default <dest>/manifest.tsv)")
    parser.add_argument("--allow-same-volume", action="store_true",
                        help="allow a destination on the same mount as the sources (work folders only)")
    parser.add_argument("--progress", type=float, default=10.0, help="seconds between progress lines (0 = off)")
    return parser


list_entry = tsv.list_entry  # kept here for callers that import it from copyout


def read_list(path: str, exists: Callable[[str], bool]) -> List[Tuple[str, str]]:
    """Return (path, new name or '') per line of a list file ('-' = stdin); blank and '#' lines are skipped.

    A raw tab separates the optional name column (escaped paths never hold a raw tab).

    Raises:
        OSError: When the list cannot be read.
    """
    src = tsv.open_text(path)
    try:
        entries = []
        for line in src:
            if not line.strip() or line.startswith("#"):
                continue
            first, _tab, name = line.rstrip("\r\n").partition("\t")
            entries.append((list_entry(first, exists), safe_file_name(tsv.unescape(name))))
        return entries
    finally:
        if src is not sys.stdin:
            src.close()


def delivery_names(entries: List[Tuple[str, str]],
                   atts: Dict[str, Tuple[str, str]]) -> Dict[str, Tuple[str, str]]:
    """Return {listed path: (name, origin)}: a list name wins, else the attachment map by base name."""
    names: Dict[str, Tuple[str, str]] = {}
    for listed, name in entries:
        mapped = atts.get(os.path.basename(listed.replace("\\", "/")))
        if name or mapped:
            names[listed] = (name or (mapped[0] if mapped else ""), mapped[1] if mapped else "")
    return names


def main(argv: Optional[List[str]] = None) -> int:
    """CLI entry point."""
    args = build_parser().parse_args(argv)
    textnorm.utf8_stdio()
    if args.root and not os.path.isdir(args.root):
        print(f"copyout: --root is not a folder: {args.root}", file=sys.stderr)
        return 2
    try:
        entries = read_list(args.list, lambda p: os.path.exists(source_path(p, args.root)))
    except OSError as exc:
        print(f"copyout: cannot read --list: {exc}", file=sys.stderr)
        return 2
    try:
        atts = load_attachment_map(args.name_from_map) if args.name_from_map else {}
    except OSError as exc:
        print(f"copyout: cannot read --name-from-map: {exc}", file=sys.stderr)
        return 2
    listed = [path for path, _name in entries]
    names = delivery_names(entries, atts)
    dest = os.path.abspath(args.dest)
    manifest_path = os.path.abspath(args.manifest or os.path.join(dest, "manifest.tsv"))
    sources = [source_path(p, args.root) for p in listed]
    reason = check_destination(dest, args.root, sources, args.allow_same_volume)
    if not reason and args.root and inside(manifest_path, args.root):
        reason = f"--manifest is inside the source root {args.root}"
    if reason:
        print(f"copyout: refusing: {reason}", file=sys.stderr)
        return 2
    done = load_manifest(manifest_path)
    reserved = {os.path.basename(manifest_path).lower()} if os.path.dirname(manifest_path) == dest else set()
    jobs = plan(listed, args.root, dest, args.flat, done, reserved, manifest_path, names)
    try:
        os.makedirs(dest, exist_ok=True)
        fresh = not os.path.exists(manifest_path) or os.path.getsize(manifest_path) == 0
        with tsv.open_text(manifest_path, "a") as manifest:
            if fresh:
                manifest.write(tsv.header(MANIFEST_COLUMNS))
            stats = run_jobs(jobs, done, manifest, args.progress)
    except OSError as exc:
        print(f"copyout: cannot write {dest}: {exc}", file=sys.stderr)
        return 1
    print(f"copyout: {stats['copied']} copied ({stats['bytes']} bytes), {stats['skipped']} already done, "
          f"{stats['failed']} failed; manifest {manifest_path}", file=sys.stderr)
    return 1 if stats["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
