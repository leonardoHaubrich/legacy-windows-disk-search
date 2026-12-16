---
name: legacy-windows-disk-search
description: Finds a specific document, scan or e-mail on an old Windows hard disk or SSD, read-only, from macOS (Linux and Windows hosts are supported but not yet tested). Use whenever someone has a legacy Windows HD, an external USB disk, a disk image or a dynamic disk (LDM, spanned volume that macOS or Linux cannot open) and wants to find or recover a contract, signed report, receipt, invoice, letter, scan or e-mail attachment on it. Reads NTFS straight from the raw device (full MFT inventory, deleted files included), searches document text, converts and searches mail from Outlook PST/OST and .msg, Outlook Express DBX, Windows Mail and Windows Live Mail EML, Thunderbird and Eudora mbox, OCRs scanned PDFs and images (Apple Vision or tesseract), copies findings out with sha256 and reports coverage. Also use for Portuguese requests such as disco antigo, HD antigo, HD externo, procurar documento, achar contrato, recuperar arquivo, e-mail antigo, anexo, digitalizacao.
license: MIT
compatibility: Python 3.9+ (standard library only). Optional tools per task - poppler, tesseract or macOS Vision (swiftc), libpst (readpst) for PST/OST, macFUSE and ntfs-3g for mounting. Tested on macOS hosts; Linux and Windows hosts are supported by the code but not yet tested.
---

# Legacy Windows disk search

Finds one document (a signed contract, an inspection report, a receipt, a letter) on an old
Windows disk. The method: identify the disk, read NTFS directly, inventory every file, triage by
name, time and location, search **e-mail first-class**, search document text, OCR the scans,
look at the candidates, copy them out with hashes, and report coverage, including negatives.

## Principles

1. **The disk is evidence: read-only, always.** Never mount it read-write, never run chkdsk,
   fsck, ntfsfix or a Windows "repair". Never write files onto it. The scripts open sources
   read-only and refuse outputs that would land on the source.
2. **Work folder outside the disk**, on the user's machine, for example `~/lwds-work/CASE`.
   Every TSV, copy, conversion and render goes there.
3. **Verify, then claim.** Check the volume mapping (backup boot sector), hash every copy, and
   render a page and look at it before you say "found". OCR text alone is not proof.
4. **Coverage before negatives.** "It is not on the disk" needs counts: files inventoried, mails
   indexed, documents read, pages OCRed, errors at 0 or explained, textless pages looked at.
5. **Report paths on the user's machine.** When the user asks for a file, give the delivered
   copy's path on their computer (and the original path on the disk as provenance).

## Scripts (run them, do not read them)

Every CLI has `--help` with examples. Run them as `python3 -I scripts/NAME.py` from this skill's
folder. In Claude Code the folder is `${CLAUDE_SKILL_DIR}`; elsewhere use the folder holding this
SKILL.md. Shell variables may not survive between commands, so write absolute paths. Below, `$S`
stands for the absolute path of `scripts/`, and `$W` for the case's work folder. `python3` stands
for the interpreter doctor approves (step 1 says how to switch when it names another one).

| Script | Use |
| - | - |
| `doctor.py` | OS, Python, privileges, optional tools with install commands, `--source` read test |
| `disk_probe.py` | list disks; probe one: MBR/GPT, LDM volumes, filesystems, exact `--source/--volume` args |
| `ntfs_tool.py` | `inventory`, `dump-mft`, `extract`, `cat` straight from the raw device or image |
| `inventory_walk.py` | same inventory TSV from a mounted folder (FAT32, exFAT, any mount) |
| `find_files.py` | filter the inventory: name, extension group, time window, location, deleted; `--summary` |
| `mail_tool.py` | `find`, `convert`, `index`, `show`, `attachments` for every mail store era |
| `textscan.py` | search document and mail text in parallel; `--needs-ocr` lists scans |
| `ocr.py` | OCR every page (Apple Vision on macOS, tesseract elsewhere), parallel, resumable |
| `hits.py` | search TSV outputs with OCR-tolerant terms; `--follow` a running job; `--textless` |
| `render_page.py` | render one PDF page or image to PNG to look at it |
| `copyout.py` | copy files out with sha256 verification, kept mtime and a manifest |
| `macos/mount_ldm.sh` | optional: mount dynamic-disk NTFS volumes read-only on macOS for browsing |

## Privileges inside Claude Code

Images, copies and mounted folders need no privileges. Raw devices (`/dev/rdiskN`, `/dev/sdX`,
`\\.\PhysicalDriveN`) do, and you cannot type a password. Pick one, and tell the user why:

- **One-time read grant (preferred for many steps).** Ask the user to type at the Claude Code
  prompt `! sudo chmod o+r /dev/rdisk4` (macOS; lasts until the disk is re-attached) or
  `! sudo setfacl -m u:$USER:r /dev/sdb` (Linux). Then every tool runs unprivileged.
  Never suggest `chown`: it also grants write access to the evidence.
- **One privileged command.** Ask the user to run exactly one command with `! sudo ...`, writing
  into `$W`, for example the inventory. Later steps read that output without sudo.
- **Windows:** Claude Code must be started from an elevated terminal (Run as administrator).
- **macOS still says "Operation not permitted":** give the terminal app Full Disk Access.

## Long jobs

Inventory over USB, mail indexing and OCR can take minutes to hours. Run them in the background
(Claude Code: `run_in_background`; elsewhere `nohup ... &`), with output to a file in `$W`, and
`touch` a sentinel file when they end. Watch hits live with
`hits.py OUT.tsv -t TERMS --follow --sentinel OUT.done --interval 60`, and post counts to the user
(files done, pages, hits, errors, ETA). One heavy reader per USB disk at a time: two scans
fighting over a slow disk are slower than both in sequence. Long jobs resume with the same `--out`.

## Workflow

Copy this checklist into your notes and tick it as you go:

```
- [ ] 1 Setup: doctor, work folder, case notes (goal, event date, window, people, terms)
- [ ] 2 Identify the disk: disk_probe (basic / dynamic / FAT / BitLocker)
- [ ] 3 Access: raw read with ntfs_tool, or read-only mount for FAT/exFAT
- [ ] 4 Inventory every file, live and deleted
- [ ] 5 Triage: find_files --summary, then name, time window, location
- [ ] 6 E-mail: find stores, extract, convert, index, read threads, attachments
- [ ] 7 Document text: textscan with fuzzy terms
- [ ] 8 Scans: needs-ocr + attachments, OCR, watch hits, textless pages
- [ ] 9 Visual confirmation of every candidate
- [ ] 10 Copy out to the user's machine with hashes
- [ ] 11 Report: coverage table, findings, negatives, human leads
```

### 1. Setup

```bash
python3 -I $S/doctor.py --for probe --for mail --for ocr
mkdir -p ~/lwds-work/CASE && cd ~/lwds-work/CASE          # this folder is $W
```

- If an intent you need is not OK, run the install command doctor prints. PST/OST need `readpst`.
- **Exit 3 with a `use: /path/python3 -I` line:** this `python3` is too old or broken, and
  doctor found one that works. Write that absolute interpreter in place of `python3` in **every**
  command below. Never put the interpreter and its flags in one variable (`P="/usr/bin/python3 -I"`):
  zsh does not split it.
- Write `$W/notes.md`: what the document is, the event date, the search window (start with
  plus or minus 6 months), the people and companies, and the terms in every language and
  spelling (`contrato,locacao,vistoria`, `lease,inspection`).

### 2. Identify the disk

```bash
python3 -I $S/disk_probe.py --list            # attached disks and the raw device to use
python3 -I $S/disk_probe.py /dev/rdisk4       # needs the read grant or sudo (see above)
```

It ends with the exact `--source ... --volume ...` arguments for `ntfs_tool.py`. Decide from the
output:

- **Basic disk, NTFS:** use the printed `--volume pN`.
- **Dynamic disk (LDM):** use `--volume ldm:NAME`. `backup boot sector OK` proves the extents
  are in the right order. `MISMATCH` or `incomplete partition map`: stop and read
  [references/disk-access.md](references/disk-access.md).
- **FAT32/exFAT:** mount read-only (step 3).
- **`fs=bitlocker`:** the volume is encrypted; the skill does not decrypt. Ask for the recovery key.
- **No Windows folder on the volume:** a data-only disk is normal. A verified mapping
  (backup boot sector OK) means the reading is right, even when the user expected more.

### 3. Access

- **NTFS:** read it raw, no mount. On macOS, if the OS auto-mounted the volume, run
  `diskutil unmountDisk /dev/disk4` first: a mounted volume can hold the device and raw reads
  return nothing.
- **FAT32/exFAT:** macOS and many Linux desktops auto-mount these **read-write**. Remount read-only
  (`diskutil unmountDisk /dev/disk4 && diskutil mount readOnly /dev/disk4s1`), then walk the
  mount. Per-OS details: [references/platforms.md](references/platforms.md).
- **Browsing only:** macOS FSKit can mount basic NTFS read-only, but walking a million files
  over USB takes hours. Dynamic disks: `sudo $S/macos/mount_ldm.sh /dev/disk4`. See
  [references/disk-access.md](references/disk-access.md).

### 4. Inventory

```bash
python3 -I $S/ntfs_tool.py inventory --source /dev/rdisk4 --volume p2 --out $W/inventory.tsv
python3 -I $S/inventory_walk.py /Volumes/OLDDISK --out $W/inventory.tsv     # mounted FAT/exFAT
```

- Columns: `#state kind size mtime_utc ctime_utc ref path`. `state` is `ok` or `del` (deleted
  record still in the MFT). Orphans of lost folders: `/$Orphan/<parent ref>/<name>`.
- Repeated runs over slow USB: `dump-mft --out $W/mft.bin` once, then `inventory --mft-dump $W/mft.bin`.
- Exit 1 with "N MFT records could not be read": the TSV is still complete except those
  records. Write the count in the report.
- **More than one NTFS volume** (two partitions, `ldm:Volume1` and `ldm:Volume2`): inventory each
  into its own `$W/vol-NAME/` folder and merge the lists afterwards. Recipe:
  [references/disk-access.md](references/disk-access.md#more-than-one-volume).

### 5. Triage

Start with the summary. It shows mail stores first, then profiles, folders, extensions and years:

```bash
python3 -I $S/find_files.py $W/inventory.tsv --summary
python3 -I $S/find_files.py $W/inventory.tsv --name "contrato,vistoria" --fuzzy --rows
python3 -I $S/find_files.py $W/inventory.tsv --group docs --group scans --since 2008-07-01 \
    --until 2010-01-31 --exclude-system --rows --out $W/docs-rows.tsv      # scans too: step 8 OCRs them
python3 -I $S/find_files.py $W/inventory.tsv --deleted only --group docs --rows
```

- Groups: `docs`, `scans`, `images`, `archives`, `mail`. `--deleted include` is the default.
- `--exclude-system` drops Windows and program folders but keeps profiles, mail stores,
  attachments opened from Temp or the IE cache, and documents under root vendor folders
  (`/Drivers`, `/Intel`). It prints the document-type files it still dropped: read that list;
  `--dropped $W/dropped.tsv` writes every dropped row. Where documents hide (Desktop, scanner folders,
  Recycle Bin `$I` files, USB copies, other users): [references/search-playbook.md](references/search-playbook.md).
- Copy candidates out of the image or device. `extract` mirrors the volume tree and writes a
  sha256 manifest. Deleted records extract with a warning:

```bash
python3 -I $S/ntfs_tool.py extract --source /dev/rdisk4 --volume p2 --list $W/docs-rows.tsv --outdir $W/copies
```

### 6. E-mail: search it as a first-class source

**Documents travel by e-mail.** A contract goes to the lawyer, a scan goes from the office
scanner to the owner, a signed copy comes back as an attachment. The mail store keeps those
copies after the file was deleted, and the thread tells who sent what, when, and who holds the
paper original. In practice e-mail is often the richest source. **Never grep mail stores raw:**
bodies and attachments are base64; decode them with `mail_tool.py`.

| Client and era | Store | Convert? |
| - | - | - |
| Outlook Express 5/6 (98 to XP) | `Identities/{GUID}/.../Outlook Express/*.dbx` | yes |
| Windows Mail, Windows Live Mail | one `.eml` per message under `AppData/Local/Microsoft/...` (skip the `.edb` index) | no |
| Outlook | `.pst`, `.ost`; attachment cache `Content.Outlook/*`, `OLK*` | PST/OST: readpst |
| Thunderbird, Eudora | mbox without extension (`.msf` next to it), `.mbx` | yes |
| Saved messages | `.msg`, `.eml` anywhere | no |

Paths per Windows version, deleted mail and caveats: [references/mail-stores.md](references/mail-stores.md).

```bash
python3 -I $S/find_files.py $W/inventory.tsv --group mail --rows --out $W/mail-rows.tsv
python3 -I $S/mail_tool.py find --inventory $W/inventory.tsv --out $W/stores.tsv
python3 -I $S/ntfs_tool.py extract --source /dev/rdisk4 --volume p2 --list $W/mail-rows.tsv --outdir $W/copies
python3 -I $S/mail_tool.py convert $W/copies --outdir $W/eml            # DBX, PST/OST, mbox, .msg
python3 -I $S/mail_tool.py index --root $W/eml $W/copies --terms "contrato,vistoria,locacao" \
    --fuzzy --out $W/mail-index.tsv
python3 -I $S/hits.py $W/mail-index.tsv -t "vistoria"
python3 -I $S/mail_tool.py show "$W/eml/Inbox.dbx-1a2b3c4d/000042.eml"
python3 -I $S/mail_tool.py attachments --root $W/eml $W/copies --outdir $W/atts --map $W/atts-map.tsv \
    --min-image-bytes 0                                              # looking for a scan: keep every image
```

- `find` prints a table and writes `#client era profile kind messages size deleted mtime_utc path note`.
  Read the note after each path. `~N` messages is a guess from the file size; `convert` and
  `find --root $W/copies --count` give real counts.
- Windows Live Mail and Windows Mail need no `convert` (it says "no stores need conversion"):
  `index`, `show` and `attachments` read their `.eml` files directly.
- `convert` writes `OUTDIR/<store>-<hash>/NNNNNN.eml`, DBX fragments of deleted mail under
  `fragments/`, and `convert-log.tsv`. It exits 1 if any store failed (for example no readpst).
- The index (`#date_utc from to cc subject hits attachments size path`) keeps names and
  addresses. Its `hits` column covers headers, bodies and attachment names for the index-time
  terms; new terms need a new `--out` (or `textscan.py` on the `.eml` files).
- **Read the thread, not just the hit.** Sort the index by date, filter on the subject, `show`
  each message in order. Note dates, who wrote to whom (full names and addresses) and what was
  attached. A message like "please scan the signed copy" tells where the paper is.
- `attachments` saves each unique file once as `<sha256[:16]><ext>`, with the date of its
  earliest mail as mtime. The map `#file sha256 bytes mail_date subject original_name mail_path`
  has one row per occurrence, so every hit maps back to its mails. Without `--min-image-bytes 0`,
  images under 10000 bytes (logos) are skipped, counted and named; TIFF is always kept.
- Text attachments go to step 7 (the `text-list.txt` recipe adds them), scans to step 8
  (`ocr.py --list $W/atts-map.tsv --base $W/atts`).
  To OCR only the time window, filter the map on `mail_date` first (one-liner in
  [references/ocr.md](references/ocr.md)) into `$W/atts-window.tsv`.

### 7. Document text

```bash
LC_ALL=C grep -v '^#' $W/copies/manifest.tsv | LC_ALL=C cut -f5 > $W/copied.txt      # files from the disk
{ cat $W/copied.txt                                                                    # + mail attachments
  LC_ALL=C grep -v '^#' $W/atts-map.tsv | LC_ALL=C cut -f1 | sort -u | sed "s|^|$W/atts/|"; } > $W/text-list.txt
python3 -I $S/textscan.py --list $W/text-list.txt -t "contrato,vistoria" --fuzzy \
    --status $W/text-status.tsv --done $W/text-done.txt --out $W/text-hits.tsv
python3 -I $S/textscan.py --list $W/copied.txt --needs-ocr > $W/to-ocr.txt          # attachments: step 8 map
```

- Several volumes: build `copied.txt` from `$W/vol-*/copies/manifest.tsv` instead
  ([recipe](references/disk-access.md#more-than-one-volume)).

- Reads docx/xlsx/pptx/odt, rtf, pdf (pdftotext), legacy .doc/.xls/.ppt (cp1252 and UTF-16
  runs), txt/html, .eml with attachments, mbox. Hits: `#path page match context`.
- `--status` is the per-file coverage record; `--done` resumes (one `--done` file per search).
- **Specific identifiers first** (a contract or receipt number, a name, an address), broad words
  after: broad terms on a whole disk hit the cap (`N more hits not shown`, with the files listed).
- `--needs-ocr` lists images and PDFs with fewer than 30 words or with a page without words, so
  short text PDFs (an invoice, a one-page receipt) appear there too: an extra OCR is cheap.

### 8. Scans and OCR

```bash
python3 -I $S/ocr.py --list $W/to-ocr.txt --lang pt-BR,en-US --out $W/ocr.tsv; touch $W/ocr.done
python3 -I $S/hits.py $W/ocr.tsv -t "vistoria,termo de vistoria" --follow --sentinel $W/ocr.done --interval 60
python3 -I $S/ocr.py --list $W/atts-window.tsv --base $W/atts --lang pt-BR,en-US --out $W/atts-ocr.tsv
python3 -I $S/hits.py $W/ocr.tsv --textless 40
```

- Inputs: `to-ocr.txt` from step 7 (built from the docs and scans copied in step 5) and the
  attachment map. An empty list still writes the header, so the later steps run. Run OCR in the background, watch hits arrive. Output: `#path page chars text`,
  plus one `#done<TAB>path<TAB>pages` line per finished file: filter `grep -v '^#'` before
  `cut` or `awk` (`hits.py` skips them itself).
- **Pass the user's language** (`--lang`, default `en-US`). Vision on macOS reads pt-BR without
  extra packs; tesseract needs its language pack.
- Fuzzy matching is on by default for OCR output (`vistoria` matches `v1st0ria`). **Noise:** if a common string (the owner's own street address, a letterhead) floods the hits,
  search the specific terms instead, or drop overlaps with `--exclude`.
- Check the `--textless` pages by eye before a negative. Speeds, backends, upside-down pages:
  [references/ocr.md](references/ocr.md).

### 9. Visual confirmation

```bash
python3 -I $S/render_page.py "$W/atts/0123456789abcdef.pdf" --page 3 --max-width 1600 --out $W/p3.png
```

Open the PNG (Read tool): right document, parties and date, signed, complete? Note what you saw.
Common false positives: another property, a customs "vistoria fisica", a power of attorney.

### 10. Copy out to the user's machine

```bash
python3 -I $S/copyout.py --list $W/found.txt --dest ~/Desktop/found-CASE --flat \
    --name-from-map $W/atts-map.tsv              # only when found.txt lists files from $W/atts
```

- Each copy is re-read and checked against its sha256; mtime is kept (`extract` copies carry the
  disk's mtime, attachment copies their earliest mail's date). The manifest
  `#sha256 size mtime_utc source dest origin` sits in the destination.
- `--name-from-map` delivers hash-named attachments as `YYYY-MM-DD original name.ext` and
  writes the mail they came from in `origin`. For any other name, give it in the list:
  `source<TAB>new name`. Do not rename by hand afterwards: the manifest would point at the old name.
- Tell the user the delivered paths on **their** machine, not the path on the old disk.

### 11. Report

Write `$W/report.md` with [references/report-template.md](references/report-template.md): a coverage
table (counts per source, errors, caps), findings with both paths and hashes, verified negatives,
human leads (who likely holds the paper original, from the e-mail thread), and, when asked, a
chat-ready summary of the relevant e-mails (date, sender to recipients with full names and
addresses, subject, one line of content). If you cannot write files there, put the same report
in your final message: the delivered copy and its manifest are the outputs that must exist.

## References

- [references/platforms.md](references/platforms.md): install commands, raw device names, privileges, keeping a disk read-only on each OS, test status
- [references/disk-access.md](references/disk-access.md): MBR, GPT, LDM, volume selectors, backup boot sector, BitLocker, mounting
- [references/mail-stores.md](references/mail-stores.md): every mail client by era, paths, conversion, threads, attachments, deleted mail
- [references/search-playbook.md](references/search-playbook.md): where documents hide on old Windows, time windows, terms, noise
- [references/ocr.md](references/ocr.md): backends, languages, speed, resume, textless pages, rendering
- [references/gotchas.md](references/gotchas.md): field pitfalls, one line each with the fix
- [references/report-template.md](references/report-template.md): report and e-mail summary formats
