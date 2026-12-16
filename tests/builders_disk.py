"""Synthetic disk images for tests: MBR/EBR, GPT and Windows dynamic disks (LDM).

All data is made up. Sizes are tiny (a few MiB) so images are fast to write.
"""
from __future__ import annotations

import shutil
import struct
import subprocess
import uuid
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

SECTOR = 512
GUID_BASIC = "EBD0A0A2-B9E5-4433-87C0-68B6B72699C7"
GUID_MSR = "E3C9E316-0B5C-4DB8-817D-F92DF00215AE"
GUID_LDM_META = "5808C8AA-7E8F-42E0-85D2-E1E90434CFB3"
GUID_LDM_DATA = "AF9B60A0-1431-4F62-BC68-3311714A69AD"
DISK_GUID = "11111111-2222-4333-8444-555555555555"
OTHER_DISK_GUID = "99999999-8888-4777-8666-555555555555"
GROUP_GUID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"


# ---------------------------------------------------------------- boot sectors

def ntfs_boot(total_sectors: int, serial: int = 0x1234) -> bytes:
    """Return an NTFS-looking boot sector for a volume of total_sectors + 1 sectors."""
    b = bytearray(SECTOR)
    b[0:3] = b"\xEB\x52\x90"
    b[3:11] = b"NTFS    "
    struct.pack_into("<HB", b, 11, SECTOR, 8)
    b[0x15] = 0xF8
    struct.pack_into("<QQQ", b, 0x28, total_sectors, 4, 8)
    b[0x40] = 0xF6
    struct.pack_into("<Q", b, 0x48, serial)
    b[510:512] = b"\x55\xaa"
    return bytes(b)


def ntfs_volume(sectors: int, serial: int = 0x1234) -> bytes:
    """Return a fake NTFS volume: boot sector at 0, backup in the last sector, marker text."""
    vol = bytearray(sectors * SECTOR)
    boot = ntfs_boot(sectors - 1, serial)
    vol[0:SECTOR] = boot
    vol[-SECTOR:] = boot
    vol[SECTOR:SECTOR + 16] = b"VOLUME-SERIAL-%02x" % (serial & 0xFF)
    return bytes(vol)


def mkntfs_volume(sectors: int, workdir: Path, label: str = "ACME") -> Optional[bytes]:
    """Return a real NTFS volume made by mkntfs, or None when mkntfs is missing or fails."""
    tool = shutil.which("mkntfs")
    if not tool:
        return None
    img = workdir / f"mkntfs-{sectors}.img"
    with open(img, "wb") as fh:
        fh.truncate(sectors * SECTOR)
    res = subprocess.run([tool, "-F", "-Q", "-q", "-L", label, "-s", "512", "-p", "0", "-H", "0",
                          "-S", "0", str(img)], capture_output=True)
    if res.returncode != 0:
        return None
    return img.read_bytes()


def fat_boot(kind: str) -> bytes:
    """Return a FAT12/16/32 boot sector with a consistent BPB."""
    b = bytearray(SECTOR)
    b[0:3] = b"\xEB\x3C\x90"
    b[3:11] = b"MSDOS5.0"
    if kind == "fat32":
        struct.pack_into("<HBHBHHBHHHII", b, 11, 512, 8, 32, 2, 0, 0, 0xF8, 0, 63, 255, 0, 600000)
        struct.pack_into("<I", b, 36, 600)
        b[0x52:0x5A] = b"FAT32   "
    else:
        total = 2000 if kind == "fat12" else 60000
        struct.pack_into("<HBHBHHBH", b, 11, 512, 1 if kind == "fat12" else 4, 1, 2, 224, total, 0xF8, 12)
        b[0x36:0x3E] = b"FAT12   " if kind == "fat12" else b"FAT16   "
    b[510:512] = b"\x55\xaa"
    return bytes(b)


def oem_boot(oem: bytes) -> bytes:
    """Return a boot sector with only an OEM id (exFAT, BitLocker)."""
    b = bytearray(SECTOR)
    b[3:11] = oem
    b[510:512] = b"\x55\xaa"
    return bytes(b)


# ---------------------------------------------------------------- MBR

def mbr_sector(entries: Sequence[Tuple[int, int, int, int]]) -> bytes:
    """Return an MBR/EBR sector from up to four (status, type, lba, sectors) entries."""
    b = bytearray(SECTOR)
    for i, (status, ptype, lba, count) in enumerate(entries):
        struct.pack_into("<B3xB3xII", b, 446 + 16 * i, status, ptype, lba, count)
    b[510:512] = b"\x55\xaa"
    return bytes(b)


def write_image(path: Path, total_sectors: int, pieces: Dict[int, bytes]) -> Path:
    """Write an image of total_sectors with byte pieces placed at sector offsets."""
    with open(path, "wb") as fh:
        fh.truncate(total_sectors * SECTOR)
        for sector, data in sorted(pieces.items()):
            fh.seek(sector * SECTOR)
            fh.write(data)
    return path


def build_mbr_disk(path: Path) -> Path:
    """MBR disk: p1 NTFS (bootable), p2 extended with two logicals (FAT32, NTFS), p3 recovery."""
    pieces = {
        0: mbr_sector([(0x80, 0x07, 64, 256), (0, 0x0F, 400, 900), (0, 0x27, 1400, 100)]),
        64: ntfs_volume(256, 1),
        400: mbr_sector([(0, 0x0C, 16, 200), (0, 0x05, 300, 500)]),
        416: fat_boot("fat32"),
        700: mbr_sector([(0, 0x07, 16, 300)]),
        716: ntfs_volume(300, 2),
    }
    return write_image(path, 1600, pieces)


# ---------------------------------------------------------------- GPT

def _guid_le(text: str) -> bytes:
    """Return the mixed-endian on-disk form of a GUID string."""
    return uuid.UUID(text).bytes_le


def gpt_structures(total: int, parts: Sequence[Tuple[str, int, int, str]]) -> Dict[int, bytes]:
    """Return protective MBR, primary and backup GPT for (type, start, sectors, name) parts."""
    entries = bytearray(128 * 128)
    for i, (ptype, start, count, name) in enumerate(parts):
        e = 128 * i
        entries[e:e + 16] = _guid_le(ptype)
        entries[e + 16:e + 32] = uuid.UUID(int=i + 1).bytes_le
        struct.pack_into("<QQ", entries, e + 32, start, start + count - 1)
        enc = name.encode("utf-16-le")[:72]
        entries[e + 56:e + 56 + len(enc)] = enc
    ecrc = zlib.crc32(bytes(entries)) & 0xFFFFFFFF

    def header(my_lba: int, alt_lba: int, entries_lba: int) -> bytes:
        h = bytearray(92)
        h[0:8] = b"EFI PART"
        struct.pack_into("<IIIIQQQQ", h, 8, 0x10000, 92, 0, 0, my_lba, alt_lba, 34, total - 34)
        h[56:72] = _guid_le(DISK_GUID)
        struct.pack_into("<QIII", h, 72, entries_lba, 128, 128, ecrc)
        struct.pack_into("<I", h, 16, zlib.crc32(bytes(h)) & 0xFFFFFFFF)
        return bytes(h) + bytes(SECTOR - 92)

    return {
        0: mbr_sector([(0, 0xEE, 1, min(total - 1, 0xFFFFFFFF))]),
        1: header(1, total - 1, 2),
        2: bytes(entries),
        total - 33: bytes(entries),
        total - 1: header(total - 1, 1, total - 33),
    }


def build_gpt_disk(path: Path, parts: Sequence[Tuple[str, int, int, str, bytes]], total: int) -> Path:
    """GPT disk with (type, start, sectors, name, content) partitions."""
    pieces = gpt_structures(total, [p[:4] for p in parts])
    for _t, start, _c, _n, content in parts:
        if content:
            pieces[start] = content
    return write_image(path, total, pieces)


# ---------------------------------------------------------------- LDM

def vnum(value: int) -> bytes:
    """Encode an LDM variable-width big-endian number."""
    raw = value.to_bytes(max(1, (value.bit_length() + 7) // 8), "big")
    return bytes([len(raw)]) + raw


def vstr(text: str) -> bytes:
    """Encode an LDM length-prefixed string."""
    raw = text.encode("latin-1")
    return bytes([len(raw)]) + raw


def vblk_record(rtype: int, flags: int, body: bytes) -> bytes:
    """Return a full record: 16-byte header placeholder + status/flags/type/len + body."""
    return bytes(16) + struct.pack(">HBBI", 0, flags, rtype, len(body)) + body


def rec_group(obj_id: int, name: str) -> bytes:
    """Disk group record (revision 4)."""
    return vblk_record(0x45, 0, vnum(obj_id) + vstr(name) + bytes(44))


def rec_disk(obj_id: int, name: str, guid: str, rev3: bool = False) -> bytes:
    """Disk record: revision 4 (binary GUID) or 3 (ASCII GUID)."""
    if rev3:
        return vblk_record(0x34, 0, vnum(obj_id) + vstr(name) + vstr(guid) + vstr("") + bytes(12))
    return vblk_record(0x44, 0, vnum(obj_id) + vstr(name) + uuid.UUID(guid).bytes + bytes(29))


def rec_volume(obj_id: int, name: str, sectors: int, number: int, vol_type: int = 3,
               long_ids: bool = False, hint: str = "") -> bytes:
    """Volume record (revision 5); long_ids adds id1/id2 strings so it needs two fragments."""
    flags = (0x28 if long_ids else 0) | (0x02 if hint else 0)
    body = (vnum(obj_id) + vstr(name) + vstr("gen" if vol_type == 3 else "raid5") + vstr("")
            + b"ACTIVE".ljust(14, b"\0") + bytes([vol_type, 0, number, 0, 0, 0, 0])
            + vnum(1) + bytes(16) + vnum(sectors) + bytes(4) + b"\x07" + uuid.UUID(int=obj_id).bytes)
    if long_ids:
        body += vstr(str(uuid.UUID(int=obj_id * 7))) + vstr(str(uuid.UUID(int=obj_id * 11)))
    if hint:
        body += vstr(hint)
    return vblk_record(0x51, flags, body)


def rec_component(obj_id: int, name: str, parent: int, comp_type: int = 2, nparts: int = 1) -> bytes:
    """Component record (revision 3); striped components carry stripe size and columns."""
    flags = 0x10 if comp_type == 1 else 0
    body = (vnum(obj_id) + vstr(name) + vstr("ACTIVE") + bytes([comp_type]) + bytes(4)
            + vnum(nparts) + bytes(16) + vnum(parent) + b"\0")
    if flags:
        body += vnum(128) + vnum(2)
    return vblk_record(0x32, flags, body)


def rec_partition(obj_id: int, name: str, start: int, vol_offset: int, sectors: int,
                  parent: int, disk: int) -> bytes:
    """Partition record (revision 3)."""
    body = (vnum(obj_id) + vstr(name) + bytes(12) + struct.pack(">QQ", start, vol_offset)
            + vnum(sectors) + vnum(parent) + vnum(disk))
    return vblk_record(0x33, 0, body)


def vblk_slots(records: Sequence[bytes], vsize: int = 128, first_seq: int = 4) -> List[bytes]:
    """Split records into VBLK slots; later fragments go to the end so groups are not adjacent."""
    payload = vsize - 16
    main: List[bytes] = []
    tail: List[bytes] = []
    for group, rec in enumerate(records, start=1):
        data = rec[16:]
        chunks = [data[i:i + payload] for i in range(0, len(data), payload)]
        for idx, chunk in enumerate(chunks):
            slot = struct.pack(">4sIIHH", b"VBLK", 0, group, idx, len(chunks)) + chunk.ljust(payload, b"\0")
            (main if idx == 0 else tail).append(slot)
        if group == 2:
            main.append(struct.pack(">4sIIHH", b"VBLK", 0, 0, 0, 0) + bytes(payload))  # unused slot
    out = []
    for seq, slot in enumerate(main + tail, start=first_seq):
        out.append(slot[:4] + struct.pack(">I", seq) + slot[8:])
    return out


def privhead(lds: int, ldz: int, config_start: int, config_size: int = 2048,
             disk_guid: str = DISK_GUID) -> bytes:
    """Return a PRIVHEAD sector."""
    b = bytearray(SECTOR)
    b[0:8] = b"PRIVHEAD"
    struct.pack_into(">HH", b, 0x0C, 2, 12)
    b[0x30:0x30 + 36] = disk_guid.encode()
    b[0x70:0x70 + 36] = str(uuid.UUID(int=5)).encode()
    b[0xB0:0xB0 + 36] = GROUP_GUID.encode()
    b[0xF0:0xF0 + 8] = b"ACME-Dg0"
    struct.pack_into(">QQQQ", b, 0x11B, lds, ldz, config_start, config_size)
    return bytes(b)


def tocblock() -> bytes:
    """Return a TOCBLOCK whose 'config' region starts at sector 17 of the config area."""
    b = bytearray(SECTOR)
    b[0:8] = b"TOCBLOCK"
    b[0x24:0x2A] = b"config"
    struct.pack_into(">QQ", b, 0x2E, 17, 1840)
    b[0x46:0x49] = b"log"
    struct.pack_into(">QQ", b, 0x50, 1857, 224)
    return bytes(b)


def config_area(records: Sequence[bytes], heads_at: Sequence[int], head: bytes,
                status: int = 1, last_seq: Optional[int] = None) -> bytes:
    """Return the 1 MiB LDM config area: TOCBLOCKs, VMDB, VBLK slots and PRIVHEAD copies."""
    area = bytearray(2048 * SECTOR)
    slots = vblk_slots(records)
    last_seq = 4 + len(slots) - 1 if last_seq is None else last_seq
    vmdb = bytearray(SECTOR)
    vmdb[0:4] = b"VMDB"
    struct.pack_into(">IIIHHH", vmdb, 4, last_seq, 128, 512, status, 4, 10)
    base = 17 * SECTOR
    area[base:base + SECTOR] = vmdb
    for i, slot in enumerate(slots):
        off = base + SECTOR + i * 128
        area[off:off + 128] = slot
    for sec in (1, 2, 2045, 2046):
        area[sec * SECTOR:(sec + 1) * SECTOR] = tocblock()
    for sec in heads_at:
        area[sec * SECTOR:(sec + 1) * SECTOR] = head
    return bytes(area)


@dataclass
class LdmDisk:
    """What build_ldm_disk wrote, for assertions."""

    path: Path
    logical_disk_start: int
    config_start: int
    privhead_sectors: List[int]
    volumes: Dict[str, List[Tuple[int, int]]] = field(default_factory=dict)  # rel sectors


VOL1_A, VOL2, VOL1_B = (0, 2048), (2112, 1024), (3200, 4096)


def build_ldm_disk(path: Path, scheme: str = "gpt", vol1: Optional[bytes] = None,
                   vol2: Optional[bytes] = None, wrong_order: bool = False,
                   extras: Sequence[str] = (), disk_rev3: bool = False,
                   drop_fragment: bool = False, privhead_guid: str = DISK_GUID,
                   vmdb_last_seq: Optional[int] = None, config_size: int = 2048,
                   drop_partition: str = "", vol1_offsets: Optional[Tuple[int, int]] = None,
                   vol2_record_sectors: Optional[int] = None, scale: int = 1) -> LdmDisk:
    """Write a dynamic disk with spanned Volume1 (two extents) around simple Volume2.

    Args:
        scheme: 'gpt' (metadata + MSR + data partitions) or 'mbr' (one 0x42 partition).
        vol1, vol2: volume contents (6144 and 1024 sectors); fake NTFS when None.
        wrong_order: swap Volume1's vol_offsets so the backup boot check fails.
        extras: any of 'mirror', 'striped', 'raid5', 'missing' to add more volumes.
        disk_rev3: write the disk record as revision 3 (ASCII GUID).
        drop_fragment: omit the second fragment of Volume1's record.
        privhead_guid: disk GUID written in PRIVHEAD (another value matches no disk record).
        vmdb_last_seq, config_size: override the VMDB last sequence and PRIVHEAD config size.
        drop_partition: leave out the partition record with this name (e.g. 'Disk1-03').
        vol1_offsets: explicit vol_offsets of Volume1's two partitions.
        vol2_record_sectors: size written in Volume2's volume record (default: its partition size).
        scale: multiply every extent and the data area, for bigger real volumes (not with extras).
    """
    if scale < 1 or (extras and scale != 1):
        raise ValueError("scale must be >= 1 and cannot be combined with extras")
    vol1_a, vol2_ext, vol1_b = ((start * scale, count * scale) for start, count in (VOL1_A, VOL2, VOL1_B))
    a_len, b_len = vol1_a[1], vol1_b[1]
    vol1 = vol1 if vol1 is not None else ntfs_volume(a_len + b_len, 1)
    vol2 = vol2 if vol2 is not None else ntfs_volume(vol2_ext[1], 2)
    off_a, off_b = (b_len, 0) if wrong_order else (0, a_len)
    if vol1_offsets:
        off_a, off_b = vol1_offsets
    records = [
        rec_group(1, "ACME-Dg0"),
        rec_disk(2, "Disk1", DISK_GUID, rev3=disk_rev3),
        rec_volume(10, "Volume1", a_len + b_len, 1, long_ids=True, hint="D:"),
        rec_component(11, "Volume1-01", 10, nparts=2),
        rec_partition(12, "Disk1-01", vol1_a[0], off_a, a_len, 11, 2),
        rec_partition(13, "Disk1-03", vol1_b[0], off_b, b_len, 11, 2),
        rec_volume(20, "Volume2", vol2_record_sectors or vol2_ext[1], 2),
        rec_component(21, "Volume2-01", 20),
        rec_partition(22, "Disk1-02", vol2_ext[0], 0, vol2_ext[1], 21, 2),
    ]
    volumes = {"Volume1": [vol1_a, vol1_b], "Volume2": [vol2_ext]}
    if drop_partition:
        records = [r for r in records if vstr(drop_partition) not in r]
    if extras:
        records.append(rec_disk(3, "Disk2", OTHER_DISK_GUID))
    if "mirror" in extras:  # first plex on the missing disk, second here
        records += [rec_volume(30, "Mirror", 256, 3), rec_component(31, "Mirror-01", 30),
                    rec_partition(32, "Disk2-01", 0, 0, 256, 31, 3),
                    rec_component(33, "Mirror-02", 30), rec_partition(34, "Disk1-04", 7400, 0, 256, 33, 2)]
        volumes["Mirror"] = [(7400, 256)]
    if "striped" in extras:
        records += [rec_volume(40, "Stripe", 256, 4), rec_component(41, "Stripe-01", 40, comp_type=1),
                    rec_partition(42, "Disk1-05", 7700, 0, 128, 41, 2)]
    if "raid5" in extras:
        records += [rec_volume(50, "Parity", 256, 5, vol_type=4),
                    rec_component(51, "Parity-01", 50, comp_type=3),
                    rec_partition(52, "Disk1-06", 7900, 0, 128, 51, 2)]
    if "missing" in extras:
        records += [rec_volume(60, "Elsewhere", 512, 6), rec_component(61, "Elsewhere-01", 60),
                    rec_partition(62, "Disk2-02", 300, 0, 512, 61, 3)]
    data_len = 8192 * scale
    if scheme == "gpt":
        meta, lds = 2048, 6144
        total = lds + data_len + 33
        pieces = gpt_structures(total, [(GUID_LDM_META, meta, 2048, "LDM metadata partition"),
                                        (GUID_MSR, 4096, 2048, "Microsoft reserved partition"),
                                        (GUID_LDM_DATA, lds, data_len, "LDM data partition")])
        config, heads = meta, [1856, 2047]
        head = privhead(lds, data_len, config, config_size, privhead_guid)
        priv_abs = [config + h for h in heads]
    else:
        lds = 63
        config = lds + data_len
        total = config + 2048
        pieces = {0: mbr_sector([(0, 0x42, lds, total - lds)])}
        heads = [1856, 2047]
        head = privhead(lds, data_len, config, config_size, privhead_guid)
        pieces[6] = head
        priv_abs = [6] + [config + h for h in heads]
    area = bytearray(config_area(records, heads, head, last_seq=vmdb_last_seq))
    if drop_fragment:
        _drop_second_fragment(area)
    pieces[config] = bytes(area)
    pieces[lds + vol1_a[0]] = vol1[:a_len * SECTOR]
    pieces[lds + vol1_b[0]] = vol1[a_len * SECTOR:]
    pieces[lds + vol2_ext[0]] = vol2
    write_image(path, total, pieces)
    return LdmDisk(path, lds, config, priv_abs, volumes)


def _drop_second_fragment(area: bytearray) -> None:
    """Zero the first VBLK slot that is fragment 1 of a multi-fragment record."""
    base = 18 * SECTOR
    for i in range(0, 1000):
        off = base + i * 128
        if area[off:off + 4] != b"VBLK":
            return
        _g, rec, num = struct.unpack_from(">IHH", area, off + 8)
        if num > 1 and rec == 1:
            area[off:off + 128] = bytes(128)
            return


def record_slot(disk: LdmDisk, name: str) -> int:
    """Return the absolute byte offset of the VBLK slot holding the record called name."""
    with open(disk.path, "rb") as fh:
        fh.seek((disk.config_start + 18) * SECTOR)
        area = fh.read(1024 * SECTOR)
    pos = area.index(vstr(name))
    return (disk.config_start + 18) * SECTOR + pos - pos % 128


def patch(path: Path, offset: int, data: bytes) -> None:
    """Overwrite bytes of an image at an absolute byte offset."""
    with open(path, "r+b") as fh:
        fh.seek(offset)
        fh.write(data)
