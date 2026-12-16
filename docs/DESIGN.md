# Design contract: legacy-windows-disk-search

This file is the contract every module is built against. Read it whole before writing code.

## Purpose

An Agent Skill (Claude Code / Agent Skills format) that helps an agent find a specific document
(a signed contract, an inspection report, an invoice, a letter) on an old Windows hard disk
connected over USB to a macOS machine (Linux and Windows hosts are supported by the code, not yet tested). The disk is evidence: it is never written.

The method it encodes, proven on a real case (nearly two million MFT entries, tens of thousands of e-mails, thousands of OCR pages):

1. Identify the disk: partition table (MBR/GPT), basic vs dynamic (LDM) disk, filesystems.
2. Read it without mounting when possible: parse NTFS directly from the raw device (fast, OS-agnostic).
   Mounting through the OS is optional and only for browsing (macOS FSKit NTFS is very slow on USB).
3. Build a full file inventory from the $MFT, including deleted records.
4. Search by name, by time window and by location (user profiles, scanner folders, recycle bin).
5. Copy candidate sets (documents, mail stores, scans) to a local work folder with hashes.
6. Search document text (docx/xlsx/odt/pdf/legacy .doc/.xls UTF-16 text).
7. Mail: find the stores (Outlook PST/OST, Outlook Express DBX, Windows Live Mail / Windows Mail EML,
   Thunderbird/Eudora mbox), convert to .eml, index headers+decoded bodies, extract attachments
   deduplicated by hash with a map back to the mail.
8. Scans: find image-only PDFs and images in the time window, OCR every page, search with
   OCR-tolerant patterns.
9. Confirm candidates visually (render the page to PNG and look at it).
10. Deliver: copy the found files out with hash verification; write a report with coverage counts,
    negative findings and human leads.

## Repository layout

```
README.md  LICENSE  docs/DESIGN.md  pyproject.toml
evals/<case>/...  evals/make_fixtures.py   (repository only: never inside the skill folder,
                                          so a solver cannot read the graders)
.claude-plugin/marketplace.json  .claude-plugin/plugin.json? (see research)
skills/legacy-windows-disk-search/
  SKILL.md
  references/*.md
  scripts/
    lwds/__init__.py      package (stdlib only)
    lwds/rawio.py         raw device / image reading, aligned reads, extent concatenation
    lwds/partitions.py    MBR (+EBR logical), GPT, filesystem signature sniffing
    lwds/ldm.py           Windows dynamic disk (LDM) database parser -> volumes with extents
    lwds/ntfs.py          NTFS reader: boot sector, MFT records, attributes, paths, data extraction
    lwds/textnorm.py      accent folding, OCR-tolerant regex builder, snippets
    lwds/textextract.py   text from documents of many formats
    lwds/tsv.py           TSV read/write helpers with escaping
    lwds/mail.py          mail store discovery, DBX/mbox/PST conversion, EML indexing, attachments
    lwds/volume.py        resolve --source/--volume into a readable volume object
    doctor.py             dependency check + install commands per OS
    disk_probe.py         list devices, probe a disk, print volumes and the exact args for other tools
    ntfs_tool.py          inventory | dump-mft | extract | cat
    inventory_walk.py     same inventory TSV from a mounted folder (FAT32, exFAT, any mount)
    find_files.py         filter an inventory TSV (name, ext groups, time window, location, deleted)
    copyout.py            copy files with sha256 verification, keep mtime, write manifest
    textscan.py           search document text; classify PDFs/images that need OCR
    mail_tool.py          find | convert | index | attachments | show
    ocr.py                OCR driver (Apple Vision on macOS, tesseract elsewhere), parallel, resumable
    ocr_vision.swift      Vision backend source (compiled on first use with swiftc, cached)
    hits.py               search TSV outputs (ocr/text/mail index) with fuzzy patterns, context
    render_page.py        render one PDF page / image to PNG for visual confirmation
    macos/ldmcat.c        optional FUSE (macFUSE) read-only concat filesystem for LDM volumes
    macos/mount_ldm.sh    optional: mount LDM volumes read-only on macOS using ldmcat + ntfs-3g
tests/                    pytest, plain functions, synthetic fixtures only
.github/workflows/ci.yml  pytest on ubuntu-latest and macos-latest
```

## Conventions (all Python)

- Python 3.9+ standard library only for the core. Optional external tools (pdftotext, pdftoppm,
  tesseract, readpst, swiftc, mkntfs/ntfscp for tests) are detected at runtime; a missing tool gives a
  clear one-line error naming the install command (via `lwds.deps.install_hint(tool)` in doctor.py's
  table; put the table in `lwds/deps.py` so every script can use it).
- `from __future__ import annotations`, full type hints, concise Google-style docstrings, modules as
  namespaces (functions + dataclasses; classes only for real state like a reader).
- CLI scripts: argparse, `main(argv: list[str] | None = None) -> int`, `if __name__ == "__main__":
  raise SystemExit(main())`. First lines after the docstring insert their own directory into
  `sys.path` so `import lwds` works even under `python3 -I`:
  `sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))`.
- Every CLI has `--help` text with one usage example. Errors go to stderr with exit code 2 for
  usage errors, 1 for runtime failures. Progress goes to stderr, data to stdout or `--out`.
- Never open the source device/image for writing. Open with `os.O_RDONLY` (plus `os.O_BINARY`
  on Windows). Never write inside a mounted evidence volume.
- Long jobs are resumable (skip items already present in the output) and print progress to stderr
  every N items / seconds. Parallelism via `concurrent.futures` with `--workers`.
- Any coverage cap (page limits, size filters) is a flag and is reported: never drop silently.
- No emojis anywhere. Comments short (1-3 lines). English everywhere.
- Paths in TSV are POSIX-style with `/` separators, rooted at the volume (`/Users/x/Desktop/a.pdf`).

## TSV formats (UTF-8, tab separated, header line starting with `#`)

Escape in any field: backslash -> `\\`, tab -> `\t`, newline -> `\n`, CR -> `\r` (lwds/tsv.py).

Inventory (`ntfs_tool.py inventory`, `inventory_walk.py`):
`#state	kind	size	mtime_utc	ctime_utc	ref	path`
- state: `ok` live, `del` deleted record still in the MFT (inventory_walk: always ok)
- kind: `f` file, `d` dir; size in bytes (data stream size); times `YYYY-MM-DD HH:MM:SS` UTC or empty
- ref: MFT record number (empty for inventory_walk); path: full path (deleted files whose parent is gone:
  `/$Orphan/<ref>/<name>`)

Copy manifest (`ntfs_tool.py extract`): `#sha256	size	mtime_utc	source	dest`
Delivery manifest (`copyout.py`): the same plus a last column `origin` (the mail an attachment came
from with `--name-from-map`, else empty), so `cut -f5` reads `dest` from both.

OCR output also holds `#done	path	pages` marker lines between data rows (resume): filter `^#`.

Text/OCR hits (`textscan.py`, `hits.py`): `#path	page	match	context`

OCR output (`ocr.py`): `#path	page	chars	text` (page 0 + text `ERROR: ...` on failure;
`chars` = len(text) so textless pages are easy to list)

Mail index (`mail_tool.py index`):
`#date_utc	from	to	cc	subject	hits	attachments	size	path`
attachments: `name (bytes)` joined by ` | `. hits: comma list of matched pattern labels.

Attachment map (`mail_tool.py attachments`):
`#file	sha256	bytes	mail_date	subject	original_name	mail_path`

## Volume selection (shared by every raw-reading tool, implemented in lwds/volume.py)

`--source PATH` : raw device (`/dev/rdisk4`, `/dev/sdb`, `\\.\PhysicalDrive2`) or image file.
`--volume SEL`  : `auto` (default: the only NTFS volume, else error listing choices), `whole`
  (source is already a volume image), `pN` (partition N as numbered by disk_probe, 1-based),
  `ldm:NAME` or `ldm:N` (dynamic disk volume by name or 1-based index), `offset:START[+LEN]`
  (512-byte sectors).
`--mft-dump FILE` (ntfs_tool only): parse a raw $MFT dump instead of a volume.

`lwds.volume.open_volume(source, sel) -> Volume` returns an object with `read(offset, size) -> bytes`,
`size`, `label`, `close()`. Reads are sector-aligned internally (macOS /dev/rdisk* and Windows
physical drives reject unaligned reads). Spanned LDM volumes concatenate extents in volume order.

## Key behaviours per module

- partitions: MBR (4 primary + extended/EBR chain), GPT (header + entries, names, type GUIDs ->
  friendly names incl. Microsoft basic data, LDM metadata 5808C8AA-7E8F-42E0-85D2-E1E90434CFB3,
  LDM data AF9B60A0-1431-4F62-BC68-3311714A69AD, MSR, recovery, EFI). Protective MBR detection.
  Sniff filesystem at each partition start: NTFS, FAT12/16/32, exFAT, BitLocker (`-FVE-FS-`), unknown.
- ldm: find PRIVHEAD by signature (MBR dynamic disk: sector 6; GPT: inside the LDM metadata
  partition, last sector and copies). Read config area (config_start/size from PRIVHEAD, absolute
  disk sectors), TOCBLOCK -> VMDB -> VBLK records (handle multi-fragment records by reassembly).
  Records: disk group 0x35/0x45, disk 0x34/0x44, volume 0x51, component 0x32, partition 0x33.
  Partition `start` is relative to PRIVHEAD `logical_disk_start`. Volumes: simple and spanned
  (concatenate partitions by vol_offset); mirrored (use first plex); striped/RAID5 -> clear
  NotSupported error naming the layout. Single-disk only (multi-disk sets: report which disk is
  missing). Validation: NTFS backup boot sector at the last sector of the volume equals sector 0.
  Also emit a macOS ldmcat SPEC string (`name=start+len,...;...` relative to logical_disk_start).
- ntfs: boot sector (bytes/sector, sectors/cluster, MFT LCN, record size incl. negative encoding),
  read $MFT record 0, follow its $DATA runlist (and $ATTRIBUTE_LIST extension records when the MFT
  is fragmented) to stream every record. Apply fixups tolerantly (records from ntfscat dumps are
  already fixed up). Attributes: 0x10 SI (times), 0x20 ATTRIBUTE_LIST, 0x30 FILE_NAME (prefer
  Win32/Win32+DOS over POSIX over DOS), 0x80 DATA (unnamed stream size; resident/non-resident).
  Path building with cache, cycle guard, orphans. Extraction: resident data, non-resident runlists
  incl. sparse runs, LZNT1 compressed streams (compression unit 16 clusters), initialized size
  (zero-fill beyond valid data length); encrypted (EFS) -> NotSupported. Deleted file extraction
  allowed with a warning (clusters may be reused). Streaming design: never load the whole MFT in
  memory for inventory beyond the small per-record tuple needed for paths.
- textnorm: `fold(s)` lowercases + strips diacritics; `fuzzy(word)` returns a regex tolerant to OCR
  confusions on folded text (i/l/1/|, o/0, s/5, e/c, a/o?, rn/m, cl/d, spaces inside words optional);
  `compile_terms(terms, fuzzy=bool)` -> one regex with named groups per term label;
  `snippet(text, m, width)`.
- textextract: docx/xlsx/pptx/odt/ods/odp (zip XML), rtf (strip control words), pdf (pdftotext;
  fall back to a naive stream text scan when pdftotext missing, and say so), legacy .doc/.xls/.ppt
  (cp1252 + UTF-16LE at both byte offsets), txt/csv/html/xml (charset sniff), eml (decoded parts).
  `pdf_word_count(path)` for the OCR classifier.
- mail: discovery rules from inventory paths (see references/mail-stores.md for the table:
  Outlook Express `Identities\{GUID}\Microsoft\Outlook Express\*.dbx`; Windows Mail
  `AppData\Local\Microsoft\Windows Mail`; Windows Live Mail `AppData\Local\Microsoft\Windows Live Mail`;
  Outlook `*.pst`/`*.ost` anywhere (Local Settings\Application Data\Microsoft\Outlook, AppData\Local\
  Microsoft\Outlook, Documents\Outlook Files); Outlook attachment cache `Content.Outlook\*\` and
  `OLK*` folders; Thunderbird `Profiles\*\Mail\**` mbox files (no extension, next to `.msf`);
  Eudora `*.mbx`; `.msg` files; IncrediMail `.imm` noted as unsupported). DBX: native parser that
  recovers messages by following message-chunk chains (works on damaged files and often recovers
  deleted messages). mbox: split on `From ` lines. PST/OST: wrap `readpst -D -e -8 -o OUT` or
  `pffexport` when installed, else explain how to install. EML index: robust decoding of RFC2047
  words, legacy charsets (cp1252, iso-8859-1), base64 / quoted-printable bodies, HTML stripped.
  Attachments: dedup by sha256, `--min-image-bytes` (default 10000, TIFF always kept, skipped files named),
  mtime set to the earliest mail date, output name
  `<sha256[:16]><ext>`.
- ocr: inputs PDFs (every page, `--max-pages` default 0 = all), images (jpg, png, tif incl. multipage,
  bmp, gif). Backends: `vision` (macOS: compile ocr_vision.swift once into a cache dir under
  `~/.cache/lwds/`), `tesseract` (pdftoppm render at `--dpi` 200 then `tesseract - - -l LANG`),
  `auto`. `--lang` takes BCP-47 (`pt-BR`, `en-US`) and maps to tesseract codes (`por`, `eng`).
  Parallel workers, resumable, progress lines.

## Testing

- pytest, plain test functions, fixtures in `tests/conftest.py`; coverage > 80% on
  `skills/legacy-windows-disk-search/scripts/lwds` and the CLIs.
- Synthetic fixtures only, built by code in `tests/builders.py`: MBR/GPT disk images, LDM metadata
  (PRIVHEAD/TOCBLOCK/VMDB/VBLK) with a spanned volume, NTFS images (via `mkntfs -F -Q` + `ntfscp`
  when available; tests skip cleanly when those tools are missing), EML/mbox/DBX samples, PDFs.
- Never commit or read real case data. No private names, addresses or paths in code, tests or docs.
