"""Partition tables (MBR with EBR chain, GPT) and filesystem sniffing at a partition start."""
from __future__ import annotations

import struct
import uuid
import zlib
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

ReadFn = Callable[[int, int], bytes]

GPT_LDM_METADATA = "5808C8AA-7E8F-42E0-85D2-E1E90434CFB3"
GPT_LDM_DATA = "AF9B60A0-1431-4F62-BC68-3311714A69AD"
GPT_TYPES: Dict[str, str] = {
    "EBD0A0A2-B9E5-4433-87C0-68B6B72699C7": "Microsoft basic data",
    "E3C9E316-0B5C-4DB8-817D-F92DF00215AE": "Microsoft reserved (MSR)",
    "DE94BBA4-06D1-4D40-A16A-BFD50179D6AC": "Windows recovery",
    "C12A7328-F81F-11D2-BA4B-00A0C93EC93B": "EFI system",
    GPT_LDM_METADATA: "LDM metadata (dynamic disk)",
    GPT_LDM_DATA: "LDM data (dynamic disk)",
    "E75CAF8F-F680-4CEE-AFA3-B001E56EFC2D": "Storage Spaces",
    "21686148-6449-6E6F-744E-656564454649": "BIOS boot",
    "0FC63DAF-8483-4772-8E79-3D69D8477DE4": "Linux filesystem",
    "0657FD6D-A4AB-43C4-84E5-0933C84B4F4F": "Linux swap",
    "48465300-0000-11AA-AA11-00306543ECAC": "Apple HFS+",
    "7C3457EF-0000-11AA-AA11-00306543ECAC": "Apple APFS",
}
MBR_TYPES: Dict[int, str] = {
    0x01: "FAT12", 0x04: "FAT16 <32M", 0x05: "extended", 0x06: "FAT16", 0x07: "NTFS/exFAT",
    0x0B: "FAT32 (CHS)", 0x0C: "FAT32 (LBA)", 0x0E: "FAT16 (LBA)", 0x0F: "extended (LBA)",
    0x11: "hidden FAT12", 0x12: "OEM diagnostics/recovery", 0x14: "hidden FAT16", 0x16: "hidden FAT16",
    0x17: "hidden NTFS", 0x1B: "hidden FAT32", 0x1C: "hidden FAT32 (LBA)", 0x27: "Windows recovery",
    0x42: "LDM (dynamic disk)", 0x82: "Linux swap", 0x83: "Linux", 0x85: "Linux extended",
    0x8E: "Linux LVM", 0xA5: "FreeBSD", 0xAF: "Apple HFS+", 0xDE: "OEM utility", 0xEE: "GPT protective",
    0xEF: "EFI system",
}
EXTENDED_TYPES = {0x05, 0x0F, 0x85}
EXTENDED_TYPES_STR = {f"0x{t:02X}" for t in EXTENDED_TYPES}
MAX_EBR = 128
MAX_GPT_ENTRIES = 1024
SNIFF_BYTES = 4096


@dataclass
class Partition:
    """One partition, numbered the way disk_probe and --volume pN number it (1-based)."""

    number: int
    start: int          # first sector (in layout sector size units)
    sectors: int
    type_code: str      # MBR: '0x07'; GPT: type GUID
    type_name: str
    scheme: str         # 'mbr', 'ebr' (logical) or 'gpt'
    name: str = ""
    guid: str = ""
    bootable: bool = False
    fs: str = ""
    container: bool = False  # extended partition or LDM area: not a volume by itself

    @property
    def is_ldm(self) -> bool:
        """True for LDM metadata/data partitions and MBR type 0x42."""
        return self.type_code in (GPT_LDM_METADATA, GPT_LDM_DATA, "0x42")


@dataclass
class DiskLayout:
    """Partition table of a disk."""

    scheme: str                      # 'gpt', 'mbr' or 'none'
    sector_size: int = 512
    partitions: List[Partition] = field(default_factory=list)
    protective_mbr: bool = False
    disk_guid: str = ""
    notes: List[str] = field(default_factory=list)

    def get(self, number: int) -> Optional[Partition]:
        """Return the partition with this number, or None."""
        for part in self.partitions:
            if part.number == number:
                return part
        return None

    @property
    def is_dynamic(self) -> bool:
        """True when the disk holds LDM partitions (Windows dynamic disk)."""
        return any(p.is_ldm for p in self.partitions)


def _fat_kind(boot: bytes) -> Optional[str]:
    """Return 'fat12'/'fat16'/'fat32' when boot holds a plausible FAT BPB, else None."""
    if len(boot) < 512 or boot[510:512] != b"\x55\xaa":
        return None
    bps, spc, reserved, nfats, root_ents, total16, _media, fatsz16 = struct.unpack_from(
        "<HBHBHHBH", boot, 11)
    if bps not in (512, 1024, 2048, 4096) or spc == 0 or spc & (spc - 1) or reserved == 0:
        return None
    if nfats not in (1, 2):
        return None
    total32, fatsz32 = struct.unpack_from("<II", boot, 32)[0], struct.unpack_from("<I", boot, 36)[0]
    total = total16 or total32
    fatsz = fatsz16 or fatsz32
    if not total or not fatsz:
        return None
    if fatsz16 == 0:
        return "fat32"
    root_secs = (root_ents * 32 + bps - 1) // bps
    clusters = (total - reserved - nfats * fatsz - root_secs) // spc
    if clusters < 4085:
        return "fat12"
    return "fat16" if clusters < 65525 else "fat32"


def sniff_fs(data: bytes) -> str:
    """Identify the filesystem from the first bytes of a volume (ideally 4 KiB).

    Returns one of ntfs, exfat, bitlocker, fat12, fat16, fat32, ext, hfs+, apfs, empty, unknown.
    """
    if len(data) < 512:
        return "unknown"
    oem = data[3:11]
    if oem == b"NTFS    ":
        return "ntfs"
    if oem == b"EXFAT   ":
        return "exfat"
    if oem == b"-FVE-FS-":
        return "bitlocker"
    fat = _fat_kind(data)
    if fat:
        return fat
    if len(data) >= 1082 and data[1080:1082] == b"\x53\xef":
        return "ext"
    if len(data) >= 1026 and data[1024:1026] in (b"H+", b"HX"):
        return "hfs+"
    if data[32:36] == b"NXSB":
        return "apfs"
    if not any(data[:512]):
        return "empty"
    return "unknown"


def ntfs_total_sectors(boot: bytes) -> Optional[int]:
    """Return the NTFS volume sector count from a boot sector, or None if not NTFS."""
    if len(boot) < 0x30 or boot[3:11] != b"NTFS    ":
        return None
    return struct.unpack_from("<Q", boot, 0x28)[0]


def backup_boot_ok(read: ReadFn, size: Optional[int]) -> Optional[bool]:
    """Compare an NTFS boot sector with its backup copy.

    The backup lives in the last sector of the volume (equal to sector total_sectors).
    Returns None when the volume is not NTFS, True when sector 0 matches either location.
    """
    boot = read(0, 512)
    total = ntfs_total_sectors(boot)
    if total is None:
        return None
    bps = struct.unpack_from("<H", boot, 11)[0] or 512
    offsets = []
    if size:
        offsets.append(size - bps)
    offsets.append(total * bps)
    return any(read(off, 512) == boot for off in offsets if off > 0)


def _parse_mbr_entries(sector: bytes) -> List[tuple]:
    """Return the four (status, type, lba, sectors) slots of an MBR or EBR sector."""
    return [struct.unpack_from("<B3xB3xII", sector, 446 + 16 * i) for i in range(4)]


def _sniff_at(read: ReadFn, offset: int) -> str:
    """Sniff the filesystem at a byte offset."""
    return sniff_fs(read(offset, SNIFF_BYTES))


def _parse_mbr(read: ReadFn, mbr: bytes, ss: int, layout: DiskLayout) -> None:
    """Fill layout with primary partitions (1-4 by slot) and logical ones (5+)."""
    next_number = 5
    for slot, (status, ptype, lba, count) in enumerate(_parse_mbr_entries(mbr), start=1):
        if ptype == 0 or count == 0:
            continue
        extended = ptype in EXTENDED_TYPES
        layout.partitions.append(Partition(
            number=slot, start=lba, sectors=count, type_code=f"0x{ptype:02X}",
            type_name=MBR_TYPES.get(ptype, "unknown"), scheme="mbr", bootable=status == 0x80,
            container=extended or ptype == 0x42))
        if extended:
            next_number = _walk_ebr(read, lba, ss, layout, next_number)


def _walk_ebr(read: ReadFn, ext_start: int, ss: int, layout: DiskLayout, number: int) -> int:
    """Follow the EBR chain of an extended partition; return the next free number."""
    ebr_lba = ext_start
    seen = set()
    for _ in range(MAX_EBR):
        if ebr_lba in seen:
            layout.notes.append(f"EBR chain loops at sector {ebr_lba}")
            break
        seen.add(ebr_lba)
        sector = read(ebr_lba * ss, 512)
        if len(sector) < 512 or sector[510:512] != b"\x55\xaa":
            layout.notes.append(f"EBR at sector {ebr_lba} has no signature")
            break
        entries = _parse_mbr_entries(sector)
        _status, ptype, lba, count = entries[0]
        if ptype and count:
            layout.partitions.append(Partition(
                number=number, start=ebr_lba + lba, sectors=count, type_code=f"0x{ptype:02X}",
                type_name=MBR_TYPES.get(ptype, "unknown"), scheme="ebr", container=ptype == 0x42))
            number += 1
        _s2, ntype, nlba, _ncount = entries[1]
        if ntype not in EXTENDED_TYPES or nlba == 0:
            break
        ebr_lba = ext_start + nlba
    else:
        layout.notes.append(f"EBR chain longer than {MAX_EBR} logical partitions; the rest not read")
    return number


def _guid(raw: bytes) -> str:
    """Return the upper-case string form of a mixed-endian on-disk GUID."""
    return str(uuid.UUID(bytes_le=bytes(raw))).upper()


def _parse_gpt_header(hdr: bytes) -> Optional[dict]:
    """Return GPT header fields, or None when the signature is missing."""
    if len(hdr) < 92 or hdr[:8] != b"EFI PART":
        return None
    hsize = struct.unpack_from("<I", hdr, 12)[0]
    crc = struct.unpack_from("<I", hdr, 16)[0]
    body = bytearray(hdr[:max(92, min(hsize, len(hdr)))])
    body[16:20] = b"\0\0\0\0"
    return {
        "crc_ok": zlib.crc32(bytes(body)) & 0xFFFFFFFF == crc,
        "entries_lba": struct.unpack_from("<Q", hdr, 72)[0],
        "count": struct.unpack_from("<I", hdr, 80)[0],
        "entry_size": struct.unpack_from("<I", hdr, 84)[0],
        "entries_crc": struct.unpack_from("<I", hdr, 88)[0],
        "disk_guid": _guid(hdr[56:72]),
    }


def _entry_size_ok(esize: int) -> bool:
    """True for a GPT entry size the spec allows (128 times a power of two, capped at 4 KiB)."""
    return 128 <= esize <= 4096 and esize & (esize - 1) == 0


def _parse_gpt(read: ReadFn, ss: int, hdr: dict, layout: DiskLayout) -> None:
    """Fill layout with GPT entries numbered by their table index (1-based)."""
    layout.disk_guid = hdr["disk_guid"]
    esize = hdr["entry_size"]
    if not _entry_size_ok(esize):
        layout.notes.append(f"GPT entry size {esize} is implausible in every header; entries not read")
        return
    count = min(hdr["count"], MAX_GPT_ENTRIES)
    if hdr["count"] > MAX_GPT_ENTRIES:
        layout.notes.append(f"GPT header lists {hdr['count']} entries; only the first "
                            f"{MAX_GPT_ENTRIES} were read")
    table = read(hdr["entries_lba"] * ss, count * esize)
    if zlib.crc32(table) & 0xFFFFFFFF != hdr["entries_crc"]:
        layout.notes.append("GPT entry array CRC mismatch (parsed anyway)")
    if not hdr["crc_ok"]:
        layout.notes.append("GPT header CRC mismatch (parsed anyway)")
    for idx in range(count):
        entry = table[idx * esize:(idx + 1) * esize]
        if len(entry) < 128 or not any(entry[:16]):
            continue
        type_guid = _guid(entry[:16])
        first, last = struct.unpack_from("<QQ", entry, 32)
        if last < first:
            layout.notes.append(f"GPT entry {idx + 1} ends before it starts (LBA {first}..{last}); skipped")
            continue
        name = entry[56:128].decode("utf-16-le", "replace").split("\0", 1)[0]
        layout.partitions.append(Partition(
            number=idx + 1, start=first, sectors=last - first + 1, type_code=type_guid,
            type_name=GPT_TYPES.get(type_guid, "unknown"), scheme="gpt", name=name,
            guid=_guid(entry[16:32]), container=type_guid in (GPT_LDM_METADATA, GPT_LDM_DATA)))


def _find_gpt(read: ReadFn, size: Optional[int], ss_hint: int,
              notes: List[str]) -> Tuple[Optional[dict], int]:
    """Return (header dict, sector size) of the primary or backup GPT, or (None, ss_hint).

    A header with an implausible entry size is skipped (noted) in favour of the next copy;
    when no copy is sane the first one is returned so the caller can report it.
    """
    sizes = list(dict.fromkeys((ss_hint, 512, 4096)))
    spots = [(ss, ss) for ss in sizes] + ([(size - ss, ss) for ss in sizes] if size else [])
    fallback: Optional[Tuple[dict, int]] = None
    for offset, ss in spots:
        hdr = _parse_gpt_header(read(offset, 512))
        if not hdr:
            continue
        if _entry_size_ok(hdr["entry_size"]):
            return hdr, ss
        notes.append(f"GPT header at byte {offset} has entry size {hdr['entry_size']}; ignored")
        fallback = fallback or (hdr, ss)
    return fallback if fallback else (None, ss_hint)


def read_layout(read: ReadFn, size: Optional[int] = None, sector_size: int = 512) -> DiskLayout:
    """Parse the partition table of a disk and sniff every partition's filesystem.

    Args:
        read: (offset, size) -> bytes on the whole disk.
        size: disk size in bytes when known (enables the backup GPT and bounds notes).
        sector_size: logical sector size reported by the device.
    """
    mbr = read(0, 512)
    has_sig = len(mbr) == 512 and mbr[510:512] == b"\x55\xaa"
    entries = _parse_mbr_entries(mbr) if has_sig else []
    protective = any(e[1] == 0xEE for e in entries)
    gpt_notes: List[str] = []
    hdr, ss = (_find_gpt(read, size, sector_size, gpt_notes) if (protective or not has_sig)
               else (None, sector_size))
    if hdr:
        layout = DiskLayout("gpt", ss, protective_mbr=protective, notes=gpt_notes)
        if not protective:
            layout.notes.append("GPT found without a protective MBR")
        _parse_gpt(read, ss, hdr, layout)
    elif has_sig and sniff_fs(read(0, SNIFF_BYTES)) in ("unknown", "empty") and any(
            e[1] and e[3] for e in entries):
        layout = DiskLayout("mbr", sector_size)
        _parse_mbr(read, mbr, sector_size, layout)
    else:
        return DiskLayout("none", sector_size)
    for part in layout.partitions:
        if part.type_code in EXTENDED_TYPES_STR:
            continue
        if size and (part.start + part.sectors) * layout.sector_size > size:
            layout.notes.append(f"p{part.number} extends past the end of the source")
        part.fs = _sniff_at(read, part.start * layout.sector_size)
    return layout


def human_size(nbytes: Optional[int]) -> str:
    """Return a short human-readable size (binary units)."""
    if nbytes is None:
        return "?"
    value = float(nbytes)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{nbytes} B"  # pragma: no cover


__all__ = ["Partition", "DiskLayout", "read_layout", "sniff_fs", "backup_boot_ok",
           "ntfs_total_sectors", "human_size", "GPT_TYPES", "MBR_TYPES", "GPT_LDM_DATA",
           "GPT_LDM_METADATA"]
