# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html). Versions match the
`version` field in `.claude-plugin/plugin.json`, `pyproject.toml` and
`skills/legacy-windows-disk-search/scripts/lwds/__init__.py`.

## [Unreleased]

## [0.1.0] - 2026-12-16

The first version (`0.1.0` in `plugin.json`): an Agent Skill and Claude Code plugin that finds
one document on an old Windows disk, read-only.

### Added

- **Skill and method.** `SKILL.md` with an 11-step checklist (setup, identify the disk, access,
  inventory, triage, e-mail, document text, scans and OCR, visual confirmation, copy out,
  report) and references for platforms, disk access, mail stores, the search playbook, OCR,
  field gotchas and the report template.
- **Disk access, read-only.** `doctor.py` checks the machine, tools, privileges and raw read
  access, and prints install commands per OS. `disk_probe.py` lists disks and identifies MBR
  (with EBR logical partitions), GPT, dynamic disks (LDM: simple and spanned volumes, and mirrored
  volumes read from one complete plex), FAT and BitLocker, and verifies each volume mapping against the NTFS backup
  boot sector.
- **NTFS from the raw device.** `ntfs_tool.py` builds a full `$MFT` inventory including deleted
  records and orphans, dumps the MFT, extracts files (resident, non-resident, sparse and LZNT1
  compressed) with a sha256 manifest, and refuses outputs on the source.
  `inventory_walk.py` gives the same inventory for a mounted FAT32 or exFAT folder.
- **Triage.** `find_files.py` filters the inventory by fuzzy name, extension group, time window,
  location and deleted state, with a summary of mail stores, profiles, folders and years.
- **E-mail of every Windows era.** `mail_tool.py` finds stores, converts Outlook Express DBX
  (native decoder, including deleted records), Outlook PST/OST (through `readpst`), `.msg`,
  Thunderbird and Eudora mbox, reads Windows Mail and Windows Live Mail `.eml` directly, builds
  a decoded index (base64 and quoted-printable bodies, RFC 2047 headers, legacy charsets), shows
  single messages, and extracts attachments deduplicated by sha256 and dated with the mail.
- **Document text and OCR.** `textscan.py` searches Office, legacy `.doc`/`.xls`/`.ppt`, RTF,
  PDF and mail text and lists scans that need OCR. `ocr.py` runs Apple Vision on macOS or
  tesseract elsewhere, in parallel and resumable. `hits.py` searches results with OCR-tolerant
  terms, follows a running job and lists textless pages.
- **Confirmation and delivery.** `render_page.py` renders a page to PNG for a visual check.
  `copyout.py` copies findings out with sha256 verification, kept mtimes and a manifest that
  maps attachments back to their mail.
- **macOS extras.** `macos/mount_ldm.sh` and `ldmcat` to mount dynamic-disk volumes read-only
  for browsing.
- **Packaging.** Claude Code plugin marketplace (`.claude-plugin/`), Agent Skills frontmatter,
  MIT license.
- **Tests and evals.** pytest suite on synthetic fixtures (`tests/builders_*.py`) with a coverage
  floor of 80%, CI on Ubuntu (Python 3.9 and 3.12), macOS and Windows (Python 3.12), and three
  eval cases under `evals/` whose disk images are built by `evals/make_fixtures.py`.

### Test status of 0.1.0

- **macOS:** developed and tested: two real USB disks (a spanned dynamic disk and a basic NTFS
  disk with nearly two million files), unit and CLI tests, a synthetic image attached as a real
  `/dev/rdiskN`, Vision and tesseract OCR end to end, `ldmcat` on a synthetic dynamic disk.
- **Linux:** the full test suite passes in CI on Ubuntu. Not yet run against a real USB disk on
  Linux. Device size ioctls and `lsblk` parsing are tested only with mocks.
- **Windows:** the full test suite passes in CI on Windows, with no optional tools installed.
  Not yet run against a real disk on a Windows machine; raw `\\.\PhysicalDriveN` access is
  covered only by mocked tests.
- **Never verified anywhere:** converting a real Outlook PST/OST (readpst ran only against
  mocks), DBX and `.msg` files made by the real programs (only synthetic files),
  `macos/mount_ldm.sh` end to end, 4K-sector disks, and real mirrored, striped or RAID-5 dynamic
  volumes.

### Known limits

- Striped and RAID-5 dynamic volumes and multi-disk LDM sets are reported, not read.
- BitLocker volumes and EFS-encrypted files are not decrypted.
- IncrediMail, Lotus Notes and Outlook Express 4 stores are found and named, not converted.
- Volume Shadow Copies and unallocated space are not searched.
