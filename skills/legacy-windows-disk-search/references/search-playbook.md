# Search playbook: where documents hide on old Windows

## Contents

- [Order of work](#order-of-work)
- [Where to look](#where-to-look)
- [Recycle Bin](#recycle-bin)
- [Time windows](#time-windows)
- [Terms](#terms)
- [Noise](#noise)
- [Deleted and orphaned files](#deleted-and-orphaned-files)
- [Before you call it a negative](#before-you-call-it-a-negative)

## Order of work

1. `find_files.py --summary` to learn the disk: which profiles, which mail stores, which years.
2. Name search over the whole inventory (cheap): fuzzy, accents folded, deleted included.
3. Mail (often the richest source): index everything, then attachments in the window.
4. Document text of documents in the window, then everywhere if nothing turns up.
5. OCR of scans (images and image-only PDFs) in the window, from the disk and from mail.
6. Widen the window or the terms only after the coverage of the narrow pass is complete.

## Where to look

`<user>` = `Documents and Settings/<name>` (2000/XP) or `Users/<name>` (Vista and later).

| Place | Windows 2000/XP | Vista/7/10 |
| - | - | - |
| Desktop | `<user>/Desktop` | `<user>/Desktop` |
| Documents | `<user>/My Documents` | `<user>/Documents` |
| Downloads (browser saves) | `<user>/My Documents/Downloads` or Desktop | `<user>/Downloads` |
| Pictures (scanners often save here) | `<user>/My Documents/My Pictures` | `<user>/Pictures` |
| Windows Fax and Scan | n/a | `<user>/Documents/Scanned Documents` |
| Shared documents | `Documents and Settings/All Users/Documents` | `Users/Public/Documents` |
| Temp (attachments opened from mail) | `<user>/Local Settings/Temp` | `<user>/AppData/Local/Temp` |
| Browser and webmail cache | `<user>/Local Settings/Temporary Internet Files/Content.IE5` | `.../Temporary Internet Files/Content.IE5`, `.../INetCache/IE` |
| Outlook attachment cache | `.../Temporary Internet Files/OLK<hex>` | `.../Content.Outlook/<random>` |
| Old installation | n/a | `Windows.old/Users/<name>/...` |
| Windows 9x/ME | `Windows/Desktop`, `My Documents` at the root, `Windows/Profiles/<name>` | n/a |

Also:

- **Scanner software folders.** Vendor tools save under Pictures or Documents in folders named
  after the program or the date (`MP Navigator EX/2009_03_12`, `ControlCenter4/Scan`,
  `Epson Scan`, `My Scans`). Search folder names:
  `find_files.py inv.tsv --path "scan,digitaliz,navigator,controlcenter" --group scans --rows`.
  Default scan names are useless for name search (`SCAN0001.PDF`, `IMG_0001.jpg`, `doc00123.pdf`).
- **Copies of other machines.** Data disks often hold `Backup`, `Old PC`, `PC-OFFICE` or a copied
  `Documents and Settings` tree. Profile rules match only at the root, so list top folders
  with `--summary --depth 2` and search by `--path` as well.
- **Other users.** Every profile under `Users`, plus `All Users`/`Public`. The person who scanned
  the document is often not the person who signed it.
- **Archives.** `.zip`/`.rar` backups: `textscan.py` reads documents inside zips; other archives
  need extracting first.
- **USB sticks and CDs copied to the disk**, folders named after the year, the company, the
  property or the counterparty.
- **Not covered:** Volume Shadow Copies (`System Volume Information`), hibernation and page
  files, unallocated space (file carving). Say so in the report if they matter.

Useful filters:

```bash
python3 -I scripts/find_files.py inv.tsv --summary --depth 3 --top 40
python3 -I scripts/find_files.py inv.tsv --under "/Users/alice/" --group docs --rows
python3 -I scripts/find_files.py inv.tsv --group scans --since 2009-01-01 --until 2009-12-31 --exclude-system --min-size 20000 --rows
python3 -I scripts/find_files.py inv.tsv --name "contrato,locacao,aditivo" --fuzzy --rows
```

## Recycle Bin

- **Windows Vista and later:** `$Recycle.Bin/<SID>/$R<random>.<ext>` holds the content and
  `$I<random>.<ext>` the original path, size and deletion time. Read a `$I` file:

```bash
python3 -I scripts/ntfs_tool.py cat --source /dev/rdisk4 --volume p2 --path '/$Recycle.Bin/S-1-5-21-1-2-3-1001/$IAB12CD.pdf' > $W/i.bin
python3 -c "import sys; d=open(sys.argv[1],'rb').read(); v=int.from_bytes(d[:8],'little'); print(d[24 if v==1 else 28:].decode('utf-16-le','replace').split(chr(0))[0])" $W/i.bin
```

  Version 1 (Vista to 8.1) has the path at byte 24, version 2 (Windows 10) at byte 28.
- **Windows 2000/XP:** `RECYCLER/<SID>/Dc<N>.<ext>` holds the content; the `INFO2` file in the
  same folder lists original paths (ANSI and UTF-16 strings).
- **Windows 9x:** `RECYCLED/` with the same `Dc<N>` names.
- `find_files.py` keeps the Recycle Bin even with `--exclude-system`; drop it only with
  `--exclude-recycle`.

## Time windows

- Start with the event date plus or minus 6 months, then widen. Documents are drafted before,
  signed around and scanned or forwarded after the event.
- `mtime_utc` is the last write; copying a file keeps it on Windows. `ctime_utc` (creation)
  is when the file arrived at that place: a copy made in 2011 of a 2009 scan has mtime 2009 and
  ctime 2011. Try `--time ctime` when mtimes look too old.
- NTFS times are UTC. FAT stores local time without a zone. Mail dates are converted to UTC.
- Mail: filter the attachment map on `mail_date` before OCR; index all mail, which is cheap.

## Terms

- Matching folds case and accents, so `locacao` finds `Locação`.
- `--fuzzy` (and OCR output by default) tolerates OCR confusions in words of 4 or more letters:
  i/l/1/|/!, o/0, s/5, e/c, u/v, rn/m, cl/d, and one optional space or line-break hyphen
  between letters. Multi-word terms also match across `_`, `.` and `-`.
- `re:REGEX` passes a raw regex, for example `re:v[il1|][s5]t[o0]r[il1|]a` for `vistoria`.
- Use every language and spelling the documents may use, the document type
  (`termo de vistoria`, `laudo`, `inspection report`), the parties, the property, contract
  numbers and the counterparty's company name.
- Avoid terms that appear on every page of unrelated documents (see Noise).

## Noise

- **The owner's own address, name or letterhead** appears on hundreds of invoices and drowns real
  hits. Search the specific terms instead (the document type, the counterparty).
- `hits.py --exclude TERM` drops a hit only when the exclude term overlaps the match itself
  (`please` covering `lease`), and counts the drops.
- Typical false positives seen in practice: customs "vistoria fisica", powers of attorney, a lease
  for a different property, a building permit (`habite-se`) that mentions a municipal inspection.
  Confirm by looking at the page.
- `find_files.py --exclude-path SUBSTRING` drops folders you have reviewed.
- When post-processing TSVs with shell tools, filter on a column (`awk -F'\t' '$5 ~ /x/'`), never
  with a regex anchored on the whole line, and remember `IFS=$'\t' read` collapses empty fields.

## Deleted and orphaned files

- The inventory includes deleted MFT records (`state` = `del`). Their names, sizes and times are
  reliable; their content may be overwritten if the clusters were reused.
- `find_files.py --deleted only` lists them; `ntfs_tool.py extract --list rows.tsv` copies them
  with a warning. Check the copy (open it, render it) before trusting it.
- A deleted file whose folder is gone appears under `/$Orphan/<parent ref>/<name>`. Siblings of
  the same lost folder share the `<parent ref>`.
- Records that are gone from the MFT are not listed. Carving unallocated space is out of scope.

## Before you call it a negative

- Every source in the coverage table read, with counts: inventory rows, mails indexed, documents
  read (`--status`), pages OCRed, errors at 0 or listed.
- Files skipped by caps (`--max-mb`, `--max-pages`, `--min-image-bytes`) listed or justified.
- Textless OCR pages (`hits.py ocr.tsv --textless 40`) looked at as images.
- Every hit triaged into found / false positive with a reason.
- The mail thread around the event read in full, including Sent Items: it often says where
  the paper original went.
