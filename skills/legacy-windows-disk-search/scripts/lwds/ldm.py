"""Windows dynamic disk (LDM) database parser: PRIVHEAD, TOCBLOCK, VMDB, VBLK -> volumes.

On-disk facts (all big-endian) follow the public LDM documentation used by the Linux kernel
and libldm. Partition starts are relative to PRIVHEAD logical_disk_start.
"""
from __future__ import annotations

import struct
import uuid
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

from . import partitions as pt

ReadFn = Callable[[int, int], bytes]
SECTOR = 512
MBR_PRIVHEAD_SECTOR = 6
CONFIG_SECTORS = 2048
MAX_CONFIG_BYTES = 8 * 1024 * 1024  # real config areas are 1 MiB; larger values are corrupt
TOC_OFFSETS = (1, 2, 2045, 2046)
VBLK_HEAD = 16
REC_VOLUME, REC_COMPONENT, REC_PARTITION, REC_DISK, REC_GROUP = 1, 2, 3, 4, 5
COMP_STRIPED, COMP_SPANNED, COMP_RAID5 = 1, 2, 3
VOL_TYPE_GEN, VOL_TYPE_RAID5 = 3, 4


class LdmError(Exception):
    """The LDM database is missing or cannot be parsed."""


class NotSupported(LdmError):
    """The volume layout (striped, RAID-5) or a missing disk prevents reading it."""


@dataclass
class PrivHead:
    """PRIVHEAD fields (sectors are absolute on this disk)."""

    sector: int
    version: Tuple[int, int]
    disk_guid: str
    host_guid: str
    group_guid: str
    group_name: str
    logical_disk_start: int
    logical_disk_size: int
    config_start: int
    config_size: int


@dataclass
class LdmPartition:
    """LDM partition record: a slice of this disk's logical area mapped into a component."""

    obj_id: int
    name: str
    start: int          # sectors relative to logical_disk_start
    vol_offset: int     # sectors into the volume
    sectors: int
    component_id: int
    disk_id: int


@dataclass
class LdmVolume:
    """One dynamic volume with its absolute device extents."""

    index: int
    obj_id: int
    name: str
    sectors: int        # in disk sectors
    layout: str                              # simple, spanned, mirrored, striped, raid5
    extents: List[Tuple[int, int]] = field(default_factory=list)  # absolute bytes (offset, len)
    parts: List[LdmPartition] = field(default_factory=list)
    drive_hint: str = ""
    partition_type: int = 0
    error: str = ""
    sector_size: int = SECTOR

    @property
    def size(self) -> int:
        """Volume size in bytes (from the volume record)."""
        return self.sectors * self.sector_size


@dataclass
class LdmDatabase:
    """Parsed LDM database of one disk."""

    privhead: PrivHead
    privhead_sectors: List[int]
    config_start: int
    group_name: str
    disk_name: str
    disks: Dict[int, Tuple[str, str]]       # obj_id -> (name, guid)
    volumes: List[LdmVolume]
    notes: List[str] = field(default_factory=list)
    sector_size: int = SECTOR

    def spec(self) -> str:
        """Return the macOS ldmcat SPEC: name=start+len,...;... in 512-byte sectors.

        Offsets are relative to logical_disk_start; unsupported volumes are left out.
        """
        base = self.privhead.logical_disk_start * self.sector_size
        items = []
        for vol in self.volumes:
            if vol.error or not vol.extents:
                continue
            exts = ",".join(f"{(off - base) // SECTOR}+{length // SECTOR}" for off, length in vol.extents)
            items.append(f"{safe_name(vol.name)}={exts}")
        return ";".join(items)


def safe_name(name: str) -> str:
    """Return a file-name-safe volume name for the ldmcat SPEC (no '=,;/' or spaces)."""
    cleaned = "".join(c if c.isalnum() or c in "-_." else "_" for c in name)
    return cleaned or "volume"


def _vnum(buf: bytes, pos: int) -> Tuple[int, int]:
    """Read a length-prefixed big-endian number; return (value, next position)."""
    length = buf[pos]
    if length > 8 or pos + 1 + length > len(buf):
        raise LdmError(f"bad variable-width number at {pos}")
    return int.from_bytes(buf[pos + 1:pos + 1 + length], "big"), pos + 1 + length


def _vstr(buf: bytes, pos: int) -> Tuple[str, int]:
    """Read a length-prefixed string; return (text, next position)."""
    length = buf[pos]
    if pos + 1 + length > len(buf):
        raise LdmError(f"bad string at {pos}")
    return buf[pos + 1:pos + 1 + length].decode("latin-1"), pos + 1 + length


def _cstr(raw: bytes) -> str:
    """Decode a NUL-padded ASCII field."""
    return raw.split(b"\0", 1)[0].decode("latin-1").strip()


def parse_privhead(data: bytes, sector: int) -> Optional[PrivHead]:
    """Parse a PRIVHEAD sector, or return None when the signature is absent."""
    if len(data) < 0x13B or data[:8] != b"PRIVHEAD":
        return None
    lds, ldz, cs, cz = struct.unpack_from(">QQQQ", data, 0x11B)
    return PrivHead(
        sector=sector, version=struct.unpack_from(">HH", data, 0x0C),
        disk_guid=_cstr(data[0x30:0x70]).lower(), host_guid=_cstr(data[0x70:0xB0]).lower(),
        group_guid=_cstr(data[0xB0:0xF0]).lower(), group_name=_cstr(data[0xF0:0x110]),
        logical_disk_start=lds, logical_disk_size=ldz, config_start=cs, config_size=cz)


def find_privheads(read: ReadFn, layout: pt.DiskLayout, size: Optional[int]) -> List[PrivHead]:
    """Locate every PRIVHEAD copy (MBR: sector 6 and config area; GPT: LDM metadata partition)."""
    ss = layout.sector_size
    ranges: List[Tuple[int, int]] = [(MBR_PRIVHEAD_SECTOR, 1)]
    for part in layout.partitions:
        if part.type_code != pt.GPT_LDM_METADATA:
            continue
        if part.sectors <= 2 * CONFIG_SECTORS:
            ranges.append((part.start, part.sectors))
        else:  # a corrupt length must not pull the whole disk into memory
            ranges += [(part.start, CONFIG_SECTORS),
                       (part.start + part.sectors - CONFIG_SECTORS, CONFIG_SECTORS)]
    if size and len(ranges) == 1:
        total = size // ss
        ranges.append((max(0, total - CONFIG_SECTORS), min(CONFIG_SECTORS, total)))
    found: List[PrivHead] = []
    seen = set()
    for start, count in ranges:
        blob = read(start * ss, count * ss)
        pos = blob.find(b"PRIVHEAD")
        while pos != -1:
            if pos % ss == 0 and start + pos // ss not in seen:
                head = parse_privhead(blob[pos:pos + 512], start + pos // ss)
                if head:
                    seen.add(head.sector)
                    found.append(head)
            pos = blob.find(b"PRIVHEAD", pos + 1)
    return found


def _locate_config(read: ReadFn, ss: int, head: PrivHead, heads: List[PrivHead],
                   layout: pt.DiskLayout) -> int:
    """Return the config area start sector, checked by finding a TOCBLOCK in it."""
    candidates = [head.config_start]
    candidates += [p.start for p in layout.partitions if p.type_code == pt.GPT_LDM_METADATA]
    candidates += [h.sector - 2047 for h in heads] + [h.sector - 1856 for h in heads]
    for base in dict.fromkeys(c for c in candidates if c >= 0):
        for off in TOC_OFFSETS:
            if read((base + off) * ss, 8) == b"TOCBLOCK":
                return base
    raise LdmError("PRIVHEAD found but no TOCBLOCK in the LDM config area")


def _vmdb_sector(read: ReadFn, ss: int, config: int) -> int:
    """Return the VMDB sector from the TOCBLOCK 'config' entry (or scan for it)."""
    for off in TOC_OFFSETS:
        toc = read((config + off) * ss, 512)
        if toc[:8] != b"TOCBLOCK":
            continue
        for base in (0x24, 0x46):
            if _cstr(toc[base:base + 8]) == "config":
                start = struct.unpack_from(">Q", toc, base + 10)[0]
                if read((config + start) * ss, 4) == b"VMDB":
                    return config + start
    blob = read(config * ss, CONFIG_SECTORS * ss)
    for sec in range(len(blob) // ss):
        if blob[sec * ss:sec * ss + 4] == b"VMDB":
            return config + sec
    raise LdmError("no VMDB in the LDM config area")


def read_vblks(read: ReadFn, ss: int, vmdb_sector: int, notes: List[str],
               end_sector: Optional[int] = None) -> List[bytes]:
    """Return every VBLK record, reassembling multi-fragment records by group number.

    Each record is one 16-byte header followed by the concatenated fragment payloads.
    end_sector (absolute, exclusive) bounds the scan to the config area; it defaults to
    CONFIG_SECTORS past the VMDB, so a corrupt last sequence number cannot run away.
    """
    vmdb = read(vmdb_sector * ss, 512)
    last_seq, vsize, first_off = struct.unpack_from(">III", vmdb, 4)
    status = struct.unpack_from(">H", vmdb, 0x10)[0]
    if status != 1:
        notes.append(f"VMDB update status {status}: database may have uncommitted changes")
    if vsize < VBLK_HEAD + 8 or vsize > 4096:
        raise LdmError(f"implausible VBLK size {vsize}")
    per_sector = max(1, 512 // vsize)
    end_seq = -(-(last_seq + 1) // per_sector) * per_sector
    if end_sector is None or end_sector <= vmdb_sector:
        end_sector = vmdb_sector + CONFIG_SECTORS
    max_seq = (end_sector - vmdb_sector) * ss // vsize
    if end_seq > max_seq:
        notes.append(f"VMDB last VBLK sequence {last_seq} lies beyond the config area; "
                     f"scanned {max_seq} slots only")
        end_seq = max_seq
    first_seq = first_off // vsize
    blob = read(vmdb_sector * ss, end_seq * vsize)
    records: List[bytes] = []
    groups: Dict[int, Dict[int, bytes]] = {}
    counts: Dict[int, int] = {}
    for seq in range(first_seq, end_seq):
        slot = blob[seq * vsize:(seq + 1) * vsize]
        if len(slot) < vsize or slot[:4] != b"VBLK":
            continue
        group, rec, num = struct.unpack_from(">IHH", slot, 8)
        if num == 0:
            continue  # unused slot
        if num == 1:
            records.append(slot)
            continue
        if rec >= num:
            notes.append(f"VBLK seq {seq}: fragment {rec} of {num} is invalid")
            continue
        groups.setdefault(group, {})[rec] = slot
        counts[group] = num
    for group, frags in sorted(groups.items()):
        num = counts[group]
        if len(frags) != num:
            notes.append(f"VBLK group {group}: {len(frags)} of {num} fragments present, record skipped")
            continue
        records.append(frags[0][:VBLK_HEAD] + b"".join(frags[i][VBLK_HEAD:] for i in range(num)))
    return records


def _parse_record(rec: bytes) -> Optional[dict]:
    """Decode one VBLK record into a dict with 'kind' and its fields, or None if unknown."""
    flags, rtype = rec[0x12], rec[0x13]
    kind = rtype & 0x0F
    obj_id, pos = _vnum(rec, 0x18)
    name, pos = _vstr(rec, pos)
    out = {"kind": kind, "rtype": rtype, "flags": flags, "id": obj_id, "name": name}
    if rtype == 0x51:
        _vtype, pos = _vstr(rec, pos)
        _disable, pos = _vstr(rec, pos)
        out["vol_type"] = rec[pos + 14]
        children, pos = _vnum(rec, pos + 21)
        out["sectors"], pos = _vnum(rec, pos + 16)
        out["partition_type"] = rec[pos + 4]
        pos += 21
        for flag in (0x08, 0x20):
            if flags & flag:
                _ignored, pos = _vstr(rec, pos)
        if flags & 0x80:
            _size2, pos = _vnum(rec, pos)
        out["drive_hint"] = _vstr(rec, pos)[0] if flags & 0x02 else ""
        out["children"] = children
    elif rtype == 0x32:
        _state, pos = _vstr(rec, pos)
        out["comp_type"] = rec[pos]
        out["children"], pos = _vnum(rec, pos + 5)
        out["parent"], pos = _vnum(rec, pos + 16)
    elif rtype == 0x33:
        out["start"], out["vol_offset"] = struct.unpack_from(">QQ", rec, pos + 12)
        out["sectors"], pos = _vnum(rec, pos + 28)
        out["parent"], pos = _vnum(rec, pos)
        out["disk"], pos = _vnum(rec, pos)
    elif rtype == 0x34:
        out["guid"] = _vstr(rec, pos)[0].lower()
    elif rtype == 0x44:
        if pos + 16 > len(rec):
            raise LdmError(f"disk record GUID cut short at {pos}")
        out["guid"] = str(uuid.UUID(bytes=bytes(rec[pos:pos + 16])))
    elif rtype in (0x35, 0x45):
        out["guid"] = _vstr(rec, pos)[0].lower() if rtype == 0x35 else ""
    else:
        return None
    return out


def _plex_problem(comp: dict, plist: List[dict], vol_sectors: int) -> str:
    """Return why a plex's partitions do not map the whole volume, or '' when they do."""
    children = comp.get("children", 0)
    if children and len(plist) != children:
        return f"{len(plist)} of {children} partition records found"
    expected = 0
    for prt in plist:
        if prt["sectors"] <= 0:
            return f"partition {prt['name']} has no sectors"
        if prt["vol_offset"] != expected:
            return f"gap or overlap at volume sector {expected}"
        expected += prt["sectors"]
    if expected < vol_sectors:  # a surplus cannot return wrong bytes, so it is only noted
        return f"partitions cover {expected} sectors, volume record says {vol_sectors}"
    return ""


def _layout_volume(vol: dict, comps: List[dict], parts: Dict[int, List[dict]],
                   my_disk: Optional[int], disks: Dict[int, Tuple[str, str]]) -> Tuple[str, List[dict], str]:
    """Pick the plex to read and name the layout; return (layout, partition dicts, error).

    A plex is read only when all its partitions are on this disk and map the volume
    contiguously from sector 0. An incomplete local plex is returned with its error.
    """
    if vol.get("vol_type") == VOL_TYPE_RAID5 or any(c["comp_type"] == COMP_RAID5 for c in comps):
        return "raid5", [], "RAID-5 volumes are not supported"
    if not comps:
        return "unknown", [], "volume has no component record"
    if any(c["comp_type"] == COMP_STRIPED for c in comps):
        return "striped", [], "striped volumes are not supported (data alternates between disks)"
    mirrored = len(comps) > 1

    def kind(comp: dict, count: int) -> str:
        return "mirrored" if mirrored else ("spanned" if max(count, comp.get("children", 0)) > 1
                                            else "simple")

    incomplete: Optional[Tuple[str, List[dict], str]] = None
    for comp in comps:
        plist = sorted(parts.get(comp["id"], []), key=lambda p: p["vol_offset"])
        if not plist or any(p["disk"] != my_disk for p in plist):
            continue
        problem = _plex_problem(comp, plist, vol["sectors"])
        if not problem:
            return kind(comp, len(plist)), plist, ""
        incomplete = incomplete or (kind(comp, len(plist)), plist,
                                    f"incomplete partition map ({problem})")
    if incomplete:
        return incomplete
    others = sorted({p["disk"] for c in comps for p in parts.get(c["id"], [])} - {my_disk})
    names = ", ".join(f"{disks.get(d, ('disk %d' % d, ''))[0]} ({disks.get(d, ('', '?'))[1]})"
                      for d in others)
    first = parts.get(comps[0]["id"], [])
    error = f"needs a disk that is not this source: {names}" if names else "no partition records"
    return kind(comps[0], len(first)), [], error


def _identify_disk(guid: str, disks: Dict[int, Tuple[str, str]], partitions: List[dict],
                   notes: List[str]) -> Tuple[Optional[int], str]:
    """Return (this disk's record id, error) from the PRIVHEAD disk GUID.

    Without a GUID match the disk is known only when exactly one disk id appears in the
    database; otherwise every volume gets the returned error instead of guessed extents.
    """
    match = next((i for i, (_n, g) in disks.items() if g == guid), None)
    if match is not None:
        return match, ""
    ids = set(disks) | {p["disk"] for p in partitions}
    if len(ids) == 1:
        only = next(iter(ids))
        notes.append(f"disk GUID {guid} not matched; assuming disk id {only} "
                     f"({disks.get(only, ('unnamed', ''))[0]}) is this disk")
        return only, ""
    names = ", ".join(disks.get(i, (f"disk id {i}", ""))[0] for i in sorted(ids)) or "none"
    notes.append(f"disk GUID {guid} matches no disk record ({names}); volumes not mapped")
    return None, f"cannot tell which disk record is this disk (PRIVHEAD disk GUID {guid} unmatched)"


def _config_end(head: PrivHead, config: int, ss: int, notes: List[str]) -> int:
    """Return the absolute end sector of the config area, distrusting a corrupt config_size."""
    size = head.config_size
    if not 0 < size * ss <= MAX_CONFIG_BYTES:
        notes.append(f"PRIVHEAD config_size {size} implausible; assuming {CONFIG_SECTORS} sectors")
        size = CONFIG_SECTORS
    return config + size


def _parse_records(read: ReadFn, ss: int, head: PrivHead, config: int,
                   notes: List[str]) -> Dict[int, List[dict]]:
    """Read and decode every VBLK record of the config area, grouped by record kind."""
    by_kind: Dict[int, List[dict]] = {}
    vmdb = _vmdb_sector(read, ss, config)
    for raw in read_vblks(read, ss, vmdb, notes, _config_end(head, config, ss, notes)):
        try:
            rec = _parse_record(raw)
        except (LdmError, ValueError, IndexError, struct.error) as exc:
            notes.append(f"unreadable VBLK record skipped: {exc}")
            continue
        if rec:
            by_kind.setdefault(rec["kind"], []).append(rec)
    return by_kind


def _build_volume(index: int, vol: dict, by_kind: Dict[int, List[dict]], parts: Dict[int, List[dict]],
                  my_disk: Optional[int], ident_error: str, disks: Dict[int, Tuple[str, str]],
                  base: int, ss: int) -> LdmVolume:
    """Turn one volume record into an LdmVolume with absolute extents (or an error)."""
    comps = sorted((c for c in by_kind.get(REC_COMPONENT, []) if c["parent"] == vol["id"]),
                   key=lambda c: c["id"])
    kind, plist, error = _layout_volume(vol, comps, parts, my_disk, disks)
    if my_disk is None and kind not in ("striped", "raid5"):  # unknown disk: never guess extents
        plist, error = [], ident_error
    lvol = LdmVolume(index=index, obj_id=vol["id"], name=vol["name"], sectors=vol["sectors"],
                     layout=kind, drive_hint=vol.get("drive_hint", ""),
                     partition_type=vol.get("partition_type", 0), error=error, sector_size=ss)
    for prt in plist:
        lvol.parts.append(LdmPartition(prt["id"], prt["name"], prt["start"], prt["vol_offset"],
                                       prt["sectors"], prt["parent"], prt["disk"]))
        if prt["sectors"] > 0:
            lvol.extents.append((base + prt["start"] * ss, prt["sectors"] * ss))
    return lvol


def parse_database(read: ReadFn, layout: pt.DiskLayout, size: Optional[int] = None) -> Optional[LdmDatabase]:
    """Parse the LDM database of a dynamic disk.

    Returns None when the disk has no PRIVHEAD (basic disk). Raises LdmError when a PRIVHEAD
    exists but the database is unreadable.
    """
    ss = layout.sector_size
    heads = find_privheads(read, layout, size)
    if not heads:
        return None
    head = heads[0]
    notes: List[str] = []
    if any((h.logical_disk_start, h.config_start) != (head.logical_disk_start, head.config_start)
           for h in heads):
        notes.append("PRIVHEAD copies disagree; using the first one")
    config = _locate_config(read, ss, head, heads, layout)
    if config != head.config_start:
        notes.append(f"config area found at sector {config}, PRIVHEAD says {head.config_start}")
    by_kind = _parse_records(read, ss, head, config, notes)
    disks = {d["id"]: (d["name"], d.get("guid", "")) for d in by_kind.get(REC_DISK, [])}
    partitions = by_kind.get(REC_PARTITION, [])
    my_disk, ident_error = _identify_disk(head.disk_guid, disks, partitions, notes)
    parts: Dict[int, List[dict]] = {}
    for prt in partitions:
        parts.setdefault(prt["parent"], []).append(prt)
    base = head.logical_disk_start * ss
    volumes = []
    for index, vol in enumerate(sorted(by_kind.get(REC_VOLUME, []), key=lambda v: v["id"]), start=1):
        lvol = _build_volume(index, vol, by_kind, parts, my_disk, ident_error, disks, base, ss)
        mapped = sum(length for _o, length in lvol.extents)
        if not lvol.error and mapped > lvol.size:
            notes.append(f"{lvol.name}: partitions cover {mapped} bytes, volume record says {lvol.size}")
        if size and any(off + length > size for off, length in lvol.extents):
            notes.append(f"{lvol.name} extends past the end of the source (truncated image?)")
        volumes.append(lvol)
    groups = by_kind.get(REC_GROUP, [])
    return LdmDatabase(
        privhead=head, privhead_sectors=[h.sector for h in heads], config_start=config,
        group_name=groups[0]["name"] if groups else head.group_name,
        disk_name=disks.get(my_disk, ("", ""))[0] if my_disk is not None else "",
        disks=disks, volumes=volumes, notes=notes, sector_size=ss)


def volume_extents(vol: LdmVolume) -> List[Tuple[int, int]]:
    """Return the extents of a readable volume, or raise NotSupported naming the problem."""
    if vol.error:
        raise NotSupported(f"LDM volume {vol.name} ({vol.layout}): {vol.error}")
    return list(vol.extents)


def validate_volume(read: ReadFn, vol: LdmVolume) -> Optional[bool]:
    """Compare the volume's NTFS boot sector with its backup (proves extent order).

    Returns None when the volume is not NTFS or not readable.
    """
    if vol.error or not vol.extents:
        return None
    from .rawio import ExtentReader

    reader = ExtentReader(read, vol.extents)
    return pt.backup_boot_ok(reader.read, reader.size)


__all__ = ["LdmError", "NotSupported", "PrivHead", "LdmPartition", "LdmVolume", "LdmDatabase",
           "parse_privhead", "find_privheads", "read_vblks", "parse_database", "volume_extents",
           "validate_volume", "safe_name"]
