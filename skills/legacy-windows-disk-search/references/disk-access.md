# Disk access: partition tables, dynamic disks, volumes, mounting

## Contents

- [Partition tables in one minute](#partition-tables-in-one-minute)
- [Dynamic disks (LDM)](#dynamic-disks-ldm)
- [Choosing a volume](#choosing-a-volume)
- [More than one volume](#more-than-one-volume)
- [Checking the mapping: the backup boot sector](#checking-the-mapping-the-backup-boot-sector)
- [Messages you may see](#messages-you-may-see)
- [Encryption and other filesystems](#encryption-and-other-filesystems)
- [Reading raw versus mounting](#reading-raw-versus-mounting)
- [Mounting options per OS](#mounting-options-per-os)

## Partition tables in one minute

- **MBR** (Windows 95 to 7 era disks): four primary slots in sector 0. One slot may be an
  extended partition holding a chain of logical partitions (EBR). Type `0x07` is NTFS/exFAT,
  `0x0B/0x0C` FAT32, `0x42` a dynamic disk.
- **GPT** (Vista and later, disks over 2 TB, UEFI machines): a protective MBR (type `0xEE`),
  a header at sector 1 with a backup at the end of the disk, and up to 128 typed entries
  (Microsoft basic data, MSR, recovery, EFI, LDM metadata, LDM data).
- **Basic disk:** each partition is one volume. **Dynamic disk:** the partition table only
  reserves space; the real volumes live in the LDM database.

`disk_probe.py` numbers partitions like Linux: MBR primaries `p1`..`p4` by slot (empty slots
leave gaps), logical partitions from `p5`, GPT entries by table index.

## Dynamic disks (LDM)

Windows 2000 to 10 can convert a disk to "dynamic" to make volumes that span, mirror or stripe
across extents. macOS and most Linux tools show such a disk as unreadable or as one big
unknown partition. On a GPT disk the database sits in the "LDM metadata" partition and the
volumes in the "LDM data" partition. On an MBR disk the whole disk is one `0x42` partition with
the database (PRIVHEAD at sector 6) at the end.

The built-in parser (`lwds/ldm.py`) reads PRIVHEAD, TOCBLOCK, VMDB and VBLK records and maps
each volume to its extents:

| Volume type | Support |
| - | - |
| simple | yes |
| spanned (extents concatenated in volume order) | yes |
| mirrored | yes: the first plex whose extents are all on this disk |
| striped, RAID-5, volumes needing another disk | listed with an error, not readable |

A spanned NTFS volume often has another small volume between its two extents. Reading the
extents in disk order instead of volume order gives garbage; the backup boot sector check
below catches that.

## Choosing a volume

`ntfs_tool.py` (every subcommand) takes `--source` and `--volume`. `doctor.py --source` only
tests that the device or image is readable; it takes no `--volume`.

| `--volume` | Meaning |
| - | - |
| `auto` (default) | the only NTFS volume; otherwise an error that lists every choice |
| `whole` | the source is already a volume image (boot sector at byte 0) |
| `pN` | partition N as printed by `disk_probe.py` |
| `ldm:NAME` or `ldm:N` | dynamic-disk volume by name (`ldm:Volume1`) or 1-based index |
| `offset:START[+LEN]` | raw range in 512-byte sectors; without LEN, to the end of the source |

Container partitions (extended, LDM metadata, LDM data, MBR `0x42`) are refused for `pN`. The
LDM data partition often looks like NTFS because the first volume starts at its offset 0, but it
is not a volume. Use the `ldm:` selector.

`disk_probe.py` prints the exact arguments in its last block, for example:

```
NTFS volumes, pass to ntfs_tool.py:
  --source /dev/rdisk4 --volume ldm:Volume1
```

## More than one volume

Inventory paths are rooted at their volume (`/Users/...`), so two volumes cannot share one
inventory, `copies` folder or manifest. Give each NTFS volume that `disk_probe.py` lists its own
folder, run steps 4 to 6 in each, then merge the lists that later steps read:

```bash
for V in ldm:Volume1 ldm:Volume2; do                 # every NTFS --volume disk_probe printed
  D=$W/vol-${V#*:}; mkdir -p $D                      # $W/vol-Volume1, $W/vol-Volume2 (p2 -> vol-p2)
  python3 -I $S/ntfs_tool.py inventory --source /dev/rdisk4 --volume $V --out $D/inventory.tsv
  python3 -I $S/find_files.py $D/inventory.tsv --group mail --rows --out $D/mail-rows.tsv
  python3 -I $S/ntfs_tool.py extract --source /dev/rdisk4 --volume $V --list $D/mail-rows.tsv --outdir $D/copies
  python3 -I $S/mail_tool.py find --inventory $D/inventory.tsv --out $D/stores.tsv
done
python3 -I $S/mail_tool.py convert $W/vol-*/copies --outdir $W/eml
python3 -I $S/mail_tool.py index --root $W/eml $W/vol-*/copies --terms "..." --out $W/mail-index.tsv
cat $W/vol-*/copies/manifest.tsv | LC_ALL=C grep -v '^#' | LC_ALL=C cut -f5 > $W/copied.txt
```

This `copied.txt` replaces the first line of the step 7 block (which reads `$W/copies/`); the
rest of step 7 and step 8 then run unchanged on it.

- One heavy reader per USB disk: run the loop in sequence, not one job per volume in parallel.
- `--summary`, triage and `--deleted only` run per volume (`$D/inventory.tsv`); a path alone is
  ambiguous, so report findings as volume plus path, and count coverage per volume.
- FAT32/exFAT volumes on the same disk: mount read-only and walk with `inventory_walk.py` into
  their own `$W/vol-NAME/`.

## Checking the mapping: the backup boot sector

NTFS writes a copy of its boot sector in the last sector of the volume. If sector 0 and the
last sector of the mapped volume match, the extents are complete and in the right order.
`disk_probe.py` prints the result per volume:

- `backup boot sector OK`: the mapping is right. Trust it even when the volume holds less than
  the user expected (for example a data-only disk without Windows).
- `MISMATCH (extent map wrong or source truncated?)`: the boot sector is fine but the end is
  not. An extent is shifted, or the image is cut short. Do not search this volume as is.
- No result and `fs` not NTFS on a spanned volume: the extent order is probably wrong.

## Messages you may see

| Message | What to do |
| - | - |
| `incomplete partition map (...)` | the volume is shown but not selectable. For a simple volume, try `--volume offset:START+LEN` with the extent printed. |
| `cannot tell which disk record is this disk (PRIVHEAD disk GUID ... unmatched)` | damaged or foreign metadata; volumes are not mapped. Use `offset:` for simple volumes. |
| `damaged LDM metadata (...)` | partitions stay selectable; LDM volumes are not. |
| `<vol> extends past the end of the source (truncated image?)` | the image or device is shorter than the volume; re-image. |
| `VMDB last VBLK sequence N lies beyond the config area` | corrupt counter; the parser read what fits and continued. |
| `GPT entry size N is implausible in every header` | GPT damaged; no partitions read. Probe with `offset:` if you know the layout. |
| `EBR chain longer than 128 logical partitions` | corrupt chain; the rest was not read. |

## Encryption and other filesystems

- **BitLocker** volumes show as `fs=bitlocker` (`-FVE-FS-` signature). The skill does not
  decrypt them. With the recovery key, unlock on Windows, or use `dislocker` on Linux
  to expose a decrypted image, then point `--source` at it with `--volume whole`.
- **EFS**-encrypted files on NTFS fail to extract with "not supported".
- **FAT12/16/32, exFAT:** not parsed raw. Mount read-only and use `inventory_walk.py`.
- **ext, HFS+, APFS:** not Windows disks; use the OS.

## Reading raw versus mounting

Raw reading with `ntfs_tool.py` is the default:

- It needs no driver and works the same on every OS. It reads the whole `$MFT` in one pass:
  live and deleted records, orphans, every timestamp.
- It is fast. A walk of nearly two million files through a macOS FSKit mount over USB would take hours;
  reading the `$MFT` directly listed them in under a minute.
- It never changes the disk (`O_RDONLY`, and outputs onto the source are refused).

Mount only to browse, or for FAT/exFAT. A mounted path can feed `inventory_walk.py` and
`copyout.py --root MOUNT`.

## Mounting options per OS

### macOS

- **Basic NTFS:** macOS versions with FSKit NTFS support mount it read-only by themselves. Fine for a quick look,
  slow for a full walk. Unmount before raw reads.
- **Dynamic disks:** `sudo scripts/macos/mount_ldm.sh /dev/diskN`. It compiles `ldmcat`
  (macFUSE) into a root-owned temporary folder on every run, exposes each LDM volume as a flat
  image at `/Volumes/.ldmcat-diskN/NAME`, and mounts every NTFS volume whose backup boot sector
  matches read-only with ntfs-3g at `/Volumes/LDM-diskN-NAME`. FAT volumes are left as images.
  Unmount with `sudo scripts/macos/mount_ldm.sh --unmount /dev/diskN`. It needs macFUSE (with its
  system extension approved), ntfs-3g, the Command Line Tools (`cc`) and the macFUSE headers.
  A prebuilt `ldmcat` can be passed as `sudo LDMCAT=/path ./mount_ldm.sh /dev/diskN`; it must be
  root-owned and not group- or world-writable.
- **Manual ldmcat:** `ldmcat [-b BASE] DEVICE SPEC MOUNTPOINT`. Get the two values with
  `disk_probe.py DEVICE --ldmcat-base` and `--ldmcat-spec`, for example
  `ldmcat -b 6144 /dev/rdisk4 'Volume1=0+2048,3200+4096;Volume2=2112+1024' /Volumes/.ldmcat`.
  The device is opened read-only and the mount is forced read-only.

### Linux

- Basic NTFS: `sudo mount -t ntfs-3g -o ro /dev/sdX1 /mnt/old` (or the kernel `ntfs3` driver
  with `-o ro`).
- Dynamic disks: `sudo ldmtool create all`, then mount the `/dev/mapper/ldm_vol_*` device with
  `-o ro`. Remove the mappings with `sudo ldmtool remove all`.

### Windows

Windows reads NTFS and dynamic disks natively, but bringing an evidence disk online lets
Windows write to it (and importing a foreign dynamic disk writes its database). Keep it offline
and read-only (see [platforms.md](platforms.md)) and read `\\.\PhysicalDriveN` raw.
