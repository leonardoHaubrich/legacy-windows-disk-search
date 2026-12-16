# Platforms: install, raw devices, privileges, read-only

## Contents

- [Test status](#test-status)
- [Python](#python)
- [macOS](#macos)
- [Linux](#linux)
- [Windows](#windows)
- [Disk images](#disk-images)

## Test status

| Host | Status |
| - | - |
| macOS (Apple silicon) | Developed and tested here. Unit and CLI tests pass with Python 3.9 and 3.12+. A synthetic image was attached as a real `/dev/rdiskN` (`hdiutil attach -nomount`) and read through `disk_probe.py` and `ntfs_tool.py`. Vision and tesseract OCR ran end to end. `ldmcat` mounted a synthetic dynamic disk. `mount_ldm.sh` never ran end to end (it needs sudo). |
| Linux | The test suite passes in CI on Ubuntu (Python 3.9 and 3.12, with poppler, tesseract, ntfs-3g and pst-utils installed); not yet run against a real USB disk on Linux. The Linux size ioctls, `lsblk` parsing and the `setfacl` hint are covered only by mocked tests. |
| Windows | The test suite passes in CI on Windows (Python 3.12, no optional tools); not yet run against a real disk on a Windows machine. `\\.\PhysicalDriveN` opening, the DeviceIoControl size query, `Get-Disk` parsing and console encoding are covered only by mocked tests. |

Never verified on any host: a real Outlook PST/OST conversion (readpst only through mocked
runners), DBX and `.msg` files made by the real programs (only synthetic files), disks with
4096-byte logical sectors, and real mirrored, striped or RAID-5 dynamic volumes.

## Python

- Python 3.9 or newer, standard library only. Run the scripts with `python3 -I`.
- `doctor.py` checks that the interpreter's XML parser (pyexpat) loads. Some Homebrew Python
  builds ship a broken pyexpat. Then docx/xlsx/odt text extraction and `disk_probe.py --list`
  fail. doctor then probes the other interpreters it finds (`python3.X` on the PATH,
  `/usr/bin/python3` when the Command Line Tools are installed, Homebrew paths), prints
  `use: PATH -I` and exits 3. Write that path in place of `python3` in every command, or define
  `py() { /usr/bin/python3 -I "$@"; }`; a variable holding the path plus `-I` fails in zsh.

## macOS

Install (Homebrew):

```bash
xcode-select --install                    # swiftc for Apple Vision OCR; cc for ldmcat
brew install poppler                      # pdftotext, pdftoppm, pdfinfo
brew install tesseract tesseract-lang     # only if you want tesseract instead of Vision
brew install libpst                       # readpst for Outlook PST/OST
brew install --cask macfuse && brew install gromgit/fuse/ntfs-3g-mac   # optional mounting
```

Homebrew has no libpff formula. `pffexport` needs a source build, and readpst is enough.

Raw devices:

- `diskutil list external` or `python3 -I scripts/disk_probe.py --list` shows the disks.
  Use the raw node `/dev/rdiskN` (fast, sector-aligned), not `/dev/diskN`.
- `/dev/rdisk*` rejects unaligned reads and reports size 0 on seek. The scripts handle both.
- Raw devices are root-only. Use `sudo`, or grant read access until the disk is re-attached:
  `sudo chmod o+r /dev/rdiskN`. Never `chown` the device: that also grants write access.
- If access still fails, give the terminal app Full Disk Access (System Settings > Privacy &
  Security > Full Disk Access).

Keeping the disk read-only:

- Recent macOS mounts NTFS read-only through FSKit. That mount is safe but slow, and it can
  hold the device: unmount it (`diskutil unmountDisk /dev/diskN`) before raw reads.
- **FAT32 and exFAT are auto-mounted read-write.** macOS may update timestamps or write
  `.Spotlight-V100`/`.fseventsd` files. Unmount at once, then remount read-only:
  `diskutil mount readOnly /dev/diskNsM`. Or skip mounting and image the volume first.
- Never click "Initialize" when macOS says it cannot read the disk (typical for dynamic disks).

## Linux

Install (Debian/Ubuntu; other distributions have the same tools under similar names):

```bash
sudo apt install poppler-utils tesseract-ocr tesseract-ocr-por pst-utils
sudo apt install ntfs-3g ldmtool          # optional mounting
```

Raw devices: `lsblk -o NAME,SIZE,MODEL,TRAN` or `disk_probe.py --list`. Use the whole disk
`/dev/sdX`, not `/dev/sdX1`. Root-only: `sudo`, or a read ACL until reboot or re-plug:
`sudo setfacl -m u:$USER:r /dev/sdX`.

Keeping the disk read-only:

- Before anything else: `sudo blockdev --setro /dev/sdX` (and on each partition, `/dev/sdX1`...).
- Desktop auto-mount (udisks) may mount partitions read-write. Turn it off for the session
  (GNOME: `gsettings set org.gnome.desktop.media-handling automount false`) or unmount with
  `udisksctl unmount -b /dev/sdX1`.
- Mount only with `-o ro`: `sudo mount -t ntfs-3g -o ro /dev/sdX1 /mnt/old`.
- Dynamic disks: the kernel may expose LDM partitions but does not join spanned volumes.
  `ldmtool create all` maps them through device-mapper; set the disk read-only first. The
  built-in reader (`--volume ldm:NAME`) needs neither.

## Windows

Install:

```powershell
winget install oschwartz10612.Poppler        # or: choco install poppler
winget install UB-Mannheim.TesseractOCR
```

Outlook PST/OST: readpst runs only inside WSL, and a Windows python3 cannot see a readpst
installed there. Run the mail steps inside WSL (`sudo apt install pst-utils`, Windows drives
under `/mnt/c`).

Raw devices: `Get-Disk` lists them. The source is `\\.\PhysicalDriveN`. Start the terminal
(and Claude Code) with Run as administrator.

Keeping the disk read-only (do this **before** plugging the disk in):

```text
diskpart
DISKPART> san policy=OfflineAll        (new disks stay offline, no drive letters)
-- plug in the disk --
DISKPART> list disk
DISKPART> select disk N
DISKPART> attributes disk set readonly
```

- Leave the disk offline. The tools read `\\.\PhysicalDriveN` without mounting.
- **Never "Import Foreign Disks"** for a dynamic disk in Disk Management: the import writes the
  disk's LDM database. Read it with `--volume ldm:NAME` instead.
- Decline any "scan and fix" or chkdsk prompt.
- Restore the policy afterwards (`san policy=OnlineAll`, the usual default on client Windows).

## Disk images

Images (`dd`, `ewfexport` raw output, `.img`, `.dd`) work everywhere without privileges:
`--source disk.img`. On macOS a raw image can be turned into a device for other tools with
`hdiutil attach -nomount -readonly -imagekey diskimage-class=CRawDiskImage disk.img` (detach it
afterwards). Imaging a failing disk first (`ddrescue`) is the safest way to work: every later
step then reads the image, not the dying disk.
