# Mail stores: Outlook, Outlook Express, Windows Live Mail and the rest

E-mail is where documents travel: drafts to the lawyer, scans from the office scanner, signed
copies back to the owner. A mail store keeps those attachments long after the files were deleted
from the disk, and the thread names the people and dates that lead to the paper original.
Search mail early and completely.

## Contents

- [Which client, which era, which path](#which-client-which-era-which-path)
- [Finding the stores](#finding-the-stores)
- [Converting each kind](#converting-each-kind)
- [Indexing and searching](#indexing-and-searching)
- [Reading a thread](#reading-a-thread)
- [Attachments and deduplication](#attachments-and-deduplication)
- [Deleted messages](#deleted-messages)
- [What is verified](#what-is-verified)

## Which client, which era, which path

`<user>` is the profile folder. Windows 2000/XP profiles live under `Documents and Settings`,
Vista/7/8/10 profiles under `Users`. Windows 9x/ME used `Windows/Application Data` or
`Windows/Profiles/<user>`.

| Client (years) | Windows 2000/XP path | Windows Vista/7/10 path | Store | Tool |
| - | - | - | - | - |
| Outlook Express 4 (1997-1999) | `.../Outlook Express/*.mbx` + `*.idx` | n/a | binary | not supported |
| Outlook Express 5/6 (1999-2006) | `<user>/Local Settings/Application Data/Identities/{GUID}/Microsoft/Outlook Express/*.dbx` | n/a (Vista replaced it) | one `.dbx` per folder | `convert` (native) |
| Windows Mail (Vista, 2007-2009) | n/a | `<user>/AppData/Local/Microsoft/Windows Mail/Local Folders/<folder>/*.eml` | one `.eml` per message | none needed |
| Windows Live Mail 2009-2012 | `<user>/Local Settings/Application Data/Microsoft/Windows Live Mail/<account>/<folder>/*.eml` | `<user>/AppData/Local/Microsoft/Windows Live Mail/<account>/<folder>/*.eml` | one `.eml` per message | none needed |
| Outlook 97-2002 | `<user>/Local Settings/Application Data/Microsoft/Outlook/*.pst` | same under `AppData/Local` | ANSI `.pst`, 2 GB limit (damaged past it) | `convert` (readpst) |
| Outlook 2003-2007 | same as above | `<user>/AppData/Local/Microsoft/Outlook/*.pst` | Unicode `.pst` | `convert` (readpst) |
| Outlook 2010+ | `<user>/My Documents/Outlook Files/*.pst` | `<user>/Documents/Outlook Files/*.pst` | Unicode `.pst` | `convert` (readpst) |
| Outlook with Exchange or IMAP | `.../Microsoft/Outlook/*.ost` | `<user>/AppData/Local/Microsoft/Outlook/*.ost` | offline cache | `convert` (readpst, no password) |
| Outlook attachment cache | `<user>/Local Settings/Temporary Internet Files/OLK<hex>/` | `.../Temporary Internet Files/Content.Outlook/<random>/` or `.../INetCache/Content.Outlook/<random>/` | plain copies of opened attachments | read directly |
| Saved Outlook items | anywhere | anywhere | `.msg` (OLE2) | read directly by `index`, `show`, `attachments` |
| Thunderbird / Mozilla / SeaMonkey | `<user>/Application Data/Thunderbird/Profiles/<x>.default/Mail/<account>/Inbox` | `<user>/AppData/Roaming/Thunderbird/Profiles/<x>.default/Mail/...` (and `ImapMail/`) | mbox file without extension, `.msf` index next to it | `convert` (native) |
| Eudora (1990s-2006) | `Program Files/Eudora/*.mbx` or `<user>/Application Data/Qualcomm/Eudora/` | same | mbox `.mbx`; attachments in the `Attach` folder | `convert` (native) |
| IncrediMail, Lotus Notes | various | various | `.imm`, `.nsf` | listed as unsupported |

Notes:

- **Windows Live Mail** keeps every message as a plain `.eml` file. `Mail.MSMessageStore` (an ESE
  database) is only an index: you do not need it. Each account folder holds an
  `account{GUID}.oeaccount` XML file with the account name, server and address: useful to
  tell whose mail it is. The store folder can be moved in the program's options, so also look for
  loose `.eml` folders elsewhere (`find_files.py --group mail` lists them as "Loose .eml/.nws").
- **Outlook Express:** `Folders.dbx`, `Offline.dbx` and `Pop3uidl.dbx` hold no messages. Each
  identity (`{GUID}`) is a separate mail user on the same Windows account.
- **Outlook:** one profile can open several PST files; archives are often `archive.pst`.
  An ANSI PST that hit 2 GB is often damaged: readpst may still recover most of it.
- Address books (`.wab`, `.pab`, `.oab`) and Outlook autocomplete (`.nk2`) are listed too. They
  give full names and addresses of correspondents.
- Windows 8/10 "Mail" app data (`AppData/Local/Comms`) and webmail are not covered; webmail
  leaves at most downloaded attachments in Downloads or the browser cache.

## Finding the stores

```bash
python3 -I scripts/find_files.py $W/inventory.tsv --summary                    # 'mail stores' block first
python3 -I scripts/find_files.py $W/inventory.tsv --group mail --rows --out $W/mail-rows.tsv
python3 -I scripts/mail_tool.py find --inventory $W/inventory.tsv --out $W/stores.tsv
python3 -I scripts/mail_tool.py find --root /Volumes/OLDDISK --out $W/stores.tsv   # mounted volume
python3 -I scripts/mail_tool.py find --root $W/copies --count                     # exact counts of the copies
```

`mail_tool.py find` prints a table and writes
`#client era profile kind messages size deleted mtime_utc path note`:

- `kind`: `dbx`, `dbx-index`, `oe4-mbx`, `pst`, `ost`, `eml`, `msg`, `mbox`, `index`,
  `attachment-cache`, `attachment-folder`, `unsupported`.
- `messages`: an exact count for folder stores (`.eml`, `.msg`, caches); for DBX and mbox an
  exact count with `--root DIR --count` (every store is read in full: use it on the copies, not
  on the evidence disk over USB), else `~N`, a rough guess from the file size
  (4 KB per message; stores with attachments hold far fewer); 0 for index files.
- `note`: printed after the path in the table too. `index` rows (`Mail.MSMessageStore`, `.edb`)
  are ESE indexes, not mail: never list them as an unsearched source.
- `deleted`: deleted MFT records in that store (for example deleted `.eml` files).
- `profile`: `Windows 2000/XP`, `Windows Vista/7+`, `Windows 9x/ME` or `Windows NT 4`.

Then copy the stores out of the disk (the raw image or device):

```bash
python3 -I scripts/ntfs_tool.py extract --source /dev/rdisk4 --volume p2 --list $W/mail-rows.tsv --outdir $W/copies
```

`extract` streams large PST/OST files with bounded memory (their data often sits in extension
records; that case is handled) and writes `copies/manifest.tsv` with sha256 values.

## Converting each kind

```bash
python3 -I scripts/mail_tool.py convert $W/copies --outdir $W/eml
python3 -I scripts/mail_tool.py convert "$W/copies/.../Outlook.pst" --outdir $W/eml
```

- A folder argument picks `.dbx`, `.pst`, `.ost`, `.mbx`, `.mbox`, `.msg` files and
  extensionless files that start with `From ` (or have a `.msf` sibling).
- Output: `OUTDIR/<store name>-<hash>/NNNNNN.eml` per store, a `.msg` becomes
  `OUTDIR/<name>-<hash>.eml`, and `OUTDIR/convert-log.tsv` logs
  `#source kind messages fragments errors outdir note`. Each line on stderr reads
  `KIND  N msgs  M frags  SOURCE (note)`.
- **DBX** (native): messages are recovered by following chunk chains, which also works on
  damaged files and often brings back deleted messages. Headerless chains (tails of deleted
  mail) go to `<store>/fragments/NNNNNN.eml` with a `[DBX fragment at 0x.. of NAME]` subject and
  are indexed. `--skip-fragments` only counts them.
- **PST/OST:** needs `readpst` (`brew install libpst`, `sudo apt install pst-utils`; on Windows
  only inside WSL). It runs `readpst -D -e -8 -q -o OUT` (`-D` includes the deleted items
  folder). `pffexport` from libpff is used when readpst is missing.
- **mbox** (Thunderbird, Eudora): split on `From ` lines. Thunderbird keeps deleted messages in the
  file until the folder is compacted; they are recovered and counted.
- **Windows Mail / Windows Live Mail `.eml`** and **`.msg`** need no conversion: `index`, `show` and
  `attachments` read them directly.
- `convert` exits 1 if any store failed. A rerun skips finished stores (`.lwds-done` marker) and
  retries the failed ones. A `.dbx`, `.pst` or `.ost` with a damaged signature is still tried,
  based on its extension.

## Indexing and searching

```bash
python3 -I scripts/mail_tool.py index --root $W/eml $W/copies --terms "contrato,vistoria,locacao" \
    --fuzzy --out $W/mail-index.tsv
python3 -I scripts/hits.py $W/mail-index.tsv -t "vistoria,laudo"
python3 -I scripts/hits.py $W/mail-index.tsv -t "contrato,assinado" --all     # mails with both
```

- The index row is `#date_utc from to cc subject hits attachments size path`. From/To/Cc keep
  display names and addresses (`Bob Example <bob@example.com>`). Dates are UTC.
- Decoding: RFC 2047 headers, legacy charsets (cp1252, iso-8859-1), raw 8-bit headers,
  base64 and quoted-printable bodies, HTML stripped, attached `.eml/.nws/.mht`, forwarded
  `message/rfc822` parts, TNEF `winmail.dat`.
- `hits` lists the `--terms` labels found in headers, body (plain plus HTML text the plain part
  lacks), attachment names and attached mails. Text inside attached PDFs or Word files is not
  in the index: extract attachments and search them (below).
- `attachments` lists `name (bytes)` joined by ` | `, with nested names like
  `winmail.dat/inner.pdf` or `forwarded.eml/contract.pdf`, and notes like
  `[compressed RTF body not decoded]` (RTF-only `.msg` items are not searched).
- Rows for broken files carry `ERROR: ...` in the subject column.
- The index resumes when rerun with the same `--out`. Other `--terms` or `--fuzzy` need a new
  `--out` (the options are stored in `OUT.params.json`).
- `hits.py` on the index groups hits per mail as `date | from | subject` with the path. It searches
  headers, attachment names and the `hits` labels, not bodies. For new body terms, run
  `textscan.py` on the `.eml` files (`find $W/eml $W/copies -name '*.eml' > $W/emls.txt`).
- **Never grep the raw stores or `.eml` files**: base64 bodies and attachments are invisible to
  grep, and DBX/PST are binary.

## Reading a thread

1. Find the subject or people with `hits.py` on the index.
2. List the whole thread in date order:
   `LC_ALL=C grep -iE 'empilhadeira' $W/mail-index.tsv | LC_ALL=C sort -t "$(printf '\t')" -k1,1`
   (the first column is the UTC date, so this sorts by time).
3. Read every message: `python3 -I scripts/mail_tool.py show PATH` prints the date (UTC), From,
   To, Cc, Subject, Message-ID, attachments and the decoded body (`--max-chars N` cuts it).
4. Look in Sent Items too: the user's own replies say what they received and what they did.
5. Write down per message: date, sender and recipients with full names and addresses, subject,
   one line of content, attachments. That becomes the e-mail summary in the report.

Threads answer "where is the original": a message like "please scan the new lease" with only
the contract attached tells the user the annex was never scanned and who had the paper.

## Attachments and deduplication

```bash
python3 -I scripts/mail_tool.py attachments --root $W/eml $W/copies --outdir $W/atts --map $W/atts-map.tsv --min-image-bytes 0
python3 -I scripts/mail_tool.py attachments --list $W/window-mails.txt --outdir $W/atts --map $W/atts-map.tsv --ext pdf,doc,docx,jpg,tif
```

- Each unique file is written once as `<sha256[:16]><ext>`. The same scan sent in ten mails is
  one file and ten map rows.
- Map: `#file sha256 bytes mail_date subject original_name mail_path`, one row per occurrence.
  Any hit in `atts/` maps back to every mail that carried it.
- Each file's mtime is the date of the earliest mail that carried it, so `copyout.py` delivers
  it with that date.
- Images under `--min-image-bytes` (default 10000, logos and signatures) are skipped, counted and
  named on stderr (largest first); TIFF is never skipped. A 1-bit office scan can be 30 KB: when
  the target is a scan, pass `0` to keep all. `--ext` limits the extensions. The summary line
  reports duplicates and skips.
- Resumable with the same `--ext` and `--min-image-bytes` (stored in `MAP.params.json`).
- Text attachments: `LC_ALL=C awk -F'\t' -v d="$W/atts" '!/^#/ {print d "/" $1}' $W/atts-map.tsv | LC_ALL=C sort -u > $W/att-files.txt`,
  then `textscan.py --list $W/att-files.txt -t TERMS`.
- Scans: `ocr.py --list $W/atts-map.tsv --base $W/atts --out $W/atts-ocr.tsv`. Non-image rows
  (.doc, .xls) are skipped and counted; duplicate rows are read once. Filter the map on
  `mail_date` first to OCR only the time window (see [ocr.md](ocr.md)).

## Deleted messages

| Where | How to recover |
| - | - |
| Outlook Express `.dbx` | `convert` follows chunk chains, including chains of deleted messages; headerless tails become `fragments/*.eml` |
| Outlook `.pst/.ost` | readpst `-D` exports the Deleted Items folder; items purged from it need other tools |
| Windows Mail / Live Mail `.eml` | a deleted message is a deleted file: `find_files.py --group mail --deleted only --rows`, then `ntfs_tool.py extract` (warning: clusters may be reused; check the copy with `show`) |
| Thunderbird mbox | deleted messages stay in the file until compaction; `convert` recovers them |
| Recycle Bin | whole stores or `.eml/.msg` files may sit in `$Recycle.Bin` or `RECYCLER` |
| Outlook attachment cache | opened attachments stay in `Content.Outlook`/`OLK*` after the mail is gone |

## What is verified

- `.eml` decoding, attachments, mbox and the CLI flow: tested on synthetic mail, end to end.
- DBX, `.msg` (OLE2) and TNEF parsers: tested only on synthetic files written from the same
  format knowledge, not on files made by the real programs.
- PST/OST: the readpst and pffexport calls ran only against mocked tools. No real PST was
  converted in testing. Compressed RTF bodies in `.msg` are flagged, not decoded.
