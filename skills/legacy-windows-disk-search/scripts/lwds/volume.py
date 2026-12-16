"""Resolve --source/--volume into a readable volume (partition, LDM volume, offset or whole source)."""
from __future__ import annotations

import re
import struct
from dataclasses import dataclass, field
from typing import List, Optional, Tuple, Union

from . import ldm as ldm_mod
from . import partitions as pt
from .rawio import ExtentReader, RawReader, open_raw

SECTOR = 512
NotSupported = ldm_mod.NotSupported
# Parse failures on corrupt metadata; OSError is not here so device errors still surface.
LDM_PARSE_ERRORS = (ValueError, IndexError, KeyError, struct.error, OverflowError)


class VolumeSelectionError(ValueError):
    """The --volume selector is invalid or does not match exactly one volume."""


@dataclass
class Candidate:
    """A volume that --volume can select."""

    selector: str                    # p2, ldm:Volume1, whole
    kind: str                        # partition, ldm, whole
    size: Optional[int]
    extents: List[Tuple[int, int]] = field(default_factory=list)
    fs: str = ""
    description: str = ""
    layout: str = ""
    error: str = ""


@dataclass
class Discovery:
    """Everything known about a source: partition table, LDM database and volume candidates."""

    layout: pt.DiskLayout
    ldm: Optional[ldm_mod.LdmDatabase]
    candidates: List[Candidate]
    ldm_error: str = ""


def _sniff_extents(reader: RawReader, extents: List[Tuple[int, int]]) -> str:
    """Sniff the filesystem at the start of a set of extents."""
    if not extents:
        return ""
    return pt.sniff_fs(ExtentReader(reader.read, extents).read(0, pt.SNIFF_BYTES))


def discover(reader: RawReader) -> Discovery:
    """Read the partition table and LDM database and list the selectable volumes."""
    layout = pt.read_layout(reader.read, reader.size, reader.sector_size)
    ss = layout.sector_size
    cands: List[Candidate] = []
    if layout.scheme == "none":
        size = reader.size or _size_from_boot(reader, 0)
        exts = [(0, size)] if size else []
        cands.append(Candidate("whole", "whole", size, exts,
                               pt.sniff_fs(reader.read(0, pt.SNIFF_BYTES)), "entire source"))
    for part in layout.partitions:
        if part.container:
            continue
        desc = part.type_name + (f" '{part.name}'" if part.name else "")
        cands.append(Candidate(f"p{part.number}", "partition", part.sectors * ss,
                               [(part.start * ss, part.sectors * ss)], part.fs, desc))
    db, error = None, ""
    if layout.is_dynamic or layout.scheme == "none":
        try:
            db = ldm_mod.parse_database(reader.read, layout, reader.size)
        except ldm_mod.LdmError as exc:
            error = str(exc)
        except LDM_PARSE_ERRORS as exc:  # damaged metadata must not hide the partitions
            error = f"damaged LDM metadata ({type(exc).__name__}: {exc})"
        if db is None and not error and layout.is_dynamic:
            error = "LDM partitions present but no PRIVHEAD found; try --volume offset:START+LEN"
    for vol in db.volumes if db else []:
        desc = f"{vol.layout} LDM volume, {len(vol.extents)} extent(s)"
        cands.append(Candidate(f"ldm:{vol.name}", "ldm", vol.size, list(vol.extents),
                               _sniff_extents(reader, vol.extents), desc, vol.layout, vol.error))
    return Discovery(layout, db, cands, error)


def parse_selector(sel: str) -> Tuple[str, str]:
    """Split a --volume value into (kind, argument); raise VolumeSelectionError when malformed."""
    sel = (sel or "auto").strip()
    low = sel.lower()
    if low in ("auto", "whole"):
        return low, ""
    if re.fullmatch(r"p\d+", low):
        return "p", low[1:]
    if low.startswith("ldm:") and len(sel) > 4:
        return "ldm", sel[4:]
    match = re.fullmatch(r"offset:(\d+)(?:\+(\d+))?", low)
    if match:
        return "offset", sel[7:]
    raise VolumeSelectionError(
        f"bad --volume {sel!r}: use auto, whole, pN, ldm:NAME, ldm:N or offset:START[+LEN] (sectors)")


def format_choices(cands: List[Candidate]) -> str:
    """Return one line per candidate, for error messages and listings."""
    lines = []
    for c in cands:
        note = f"  [{c.error}]" if c.error else ""
        lines.append(f"  --volume {c.selector:<16} {pt.human_size(c.size):>10}  {c.fs or '-':<9} "
                     f"{c.description}{note}")
    return "\n".join(lines) or "  (no volumes found)"


class Volume:
    """A readable volume: linear byte space over one or more extents of the source."""

    def __init__(self, reader: RawReader, extents: List[Tuple[int, int]], label: str,
                 fs: str = "", owns_reader: bool = True) -> None:
        """Wrap extents of reader; close() closes the reader when owns_reader is True."""
        self.reader = reader
        self._map = ExtentReader(reader.read, extents)
        self.extents = list(extents)
        self.size = self._map.size
        self.label = label
        self.fs = fs
        self._owns = owns_reader

    def read(self, offset: int, size: int) -> bytes:
        """Return up to size bytes at offset in the volume."""
        return self._map.read(offset, size)

    def backup_boot_ok(self) -> Optional[bool]:
        """Compare the NTFS boot sector with its backup; None when not NTFS."""
        return pt.backup_boot_ok(self.read, self.size)

    def close(self) -> None:
        """Release the source when this volume owns it."""
        if self._owns:
            self.reader.close()

    def __enter__(self) -> "Volume":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def _size_from_boot(reader: RawReader, offset: int) -> Optional[int]:
    """Return the NTFS volume size implied by a boot sector at offset (backup sector included)."""
    boot = reader.read(offset, 512)
    total = pt.ntfs_total_sectors(boot)
    if total is None:
        return None
    bps = struct.unpack_from("<H", boot, 11)[0] or 512
    return (total + 1) * bps


def _extent_from(reader: RawReader, start: int, length: Optional[int]) -> List[Tuple[int, int]]:
    """Return one extent at start bytes; length defaults to the rest of the source."""
    if length is None:
        if reader.size is not None:
            length = reader.size - start
        else:
            length = _size_from_boot(reader, start)
        if not length:
            raise VolumeSelectionError("source size unknown: give the length as offset:START+LEN")
    if length <= 0:
        raise VolumeSelectionError(f"offset {start} is past the end of the source")
    return [(start, length)]


def _pick_auto(disc: Discovery) -> Candidate:
    """Return the only NTFS candidate, or raise listing the choices."""
    ntfs = [c for c in disc.candidates if c.fs == "ntfs" and not c.error]
    if len(ntfs) == 1:
        return ntfs[0]
    why = "several NTFS volumes" if ntfs else "no NTFS volume found"
    raise VolumeSelectionError(f"{why}; choose one with --volume:\n{format_choices(disc.candidates)}")


def _pick_ldm(disc: Discovery, arg: str) -> Candidate:
    """Return the LDM candidate selected by name (case-insensitive) or 1-based index."""
    if disc.ldm is None:
        extra = f" ({disc.ldm_error})" if disc.ldm_error else ""
        raise VolumeSelectionError(f"not a dynamic disk: no LDM database{extra}")
    vols = disc.ldm.volumes
    if arg.isdigit():
        match = [v for v in vols if v.index == int(arg)]
    else:
        match = [v for v in vols if v.name.lower() == arg.lower()]
    if not match:
        names = ", ".join(f"{v.index}={v.name}" for v in vols) or "none"
        raise VolumeSelectionError(f"no LDM volume {arg!r}; volumes: {names}")
    ldm_mod.volume_extents(match[0])  # raises NotSupported for striped/RAID-5/missing disk
    return next(c for c in disc.candidates if c.selector == f"ldm:{match[0].name}")


def select(reader: RawReader, sel: str) -> Tuple[List[Tuple[int, int]], str, str]:
    """Resolve a selector on an open source; return (extents, label, fs)."""
    kind, arg = parse_selector(sel)
    if kind == "whole":
        exts = _extent_from(reader, 0, None)
        return exts, "whole", pt.sniff_fs(reader.read(0, pt.SNIFF_BYTES))
    if kind == "offset":
        start_s, _plus, len_s = arg.partition("+")
        exts = _extent_from(reader, int(start_s) * SECTOR, int(len_s) * SECTOR if len_s else None)
        return exts, f"offset:{arg}", pt.sniff_fs(ExtentReader(reader.read, exts).read(0, pt.SNIFF_BYTES))
    disc = discover(reader)
    if kind == "auto":
        cand = _pick_auto(disc)
    elif kind == "ldm":
        cand = _pick_ldm(disc, arg)
    else:
        part = disc.layout.get(int(arg))
        if part is None:
            raise VolumeSelectionError(f"no partition p{arg}; choices:\n{format_choices(disc.candidates)}")
        if part.container:
            hint = "use --volume ldm:NAME" if part.is_ldm else "pick one of its logical partitions"
            raise VolumeSelectionError(f"p{arg} is a container ({part.type_name}): {hint}")
        cand = next(c for c in disc.candidates if c.selector == f"p{arg}")
    if not cand.extents:
        raise VolumeSelectionError(f"{cand.selector}: size unknown, use offset:START+LEN")
    return cand.extents, cand.selector, cand.fs


def open_volume(source: Union[str, RawReader], sel: str = "auto") -> Volume:
    """Open a volume read-only from a device/image path (or an open RawReader).

    Args:
        source: raw device or image path, or an already open RawReader (not closed by the Volume).
        sel: auto, whole, pN, ldm:NAME, ldm:N or offset:START[+LEN] (512-byte sectors).

    Raises:
        VolumeSelectionError: bad selector or ambiguous auto choice (message lists choices).
        NotSupported: striped/RAID-5 volume or a volume on another disk.
        OSError: the source cannot be opened (PermissionError when access is denied).
    """
    owns = isinstance(source, str)
    reader = open_raw(source) if isinstance(source, str) else source
    try:
        extents, label, fs = select(reader, sel)
    except Exception:
        if owns:
            reader.close()
        raise
    return Volume(reader, extents, label, fs, owns_reader=owns)


__all__ = ["Volume", "Candidate", "Discovery", "VolumeSelectionError", "NotSupported", "discover",
           "parse_selector", "format_choices", "select", "open_volume"]
