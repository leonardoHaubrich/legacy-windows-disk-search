# Gotchas seen in the field

One line for the problem, one for the fix.

## Contents

- [Disk and device](#disk-and-device)
- [Privileges](#privileges)
- [NTFS and inventory](#ntfs-and-inventory)
- [Mail](#mail)
- [Text, OCR and search](#text-ocr-and-search)
- [macOS command-line tools](#macos-command-line-tools)
- [Shell and TSV handling](#shell-and-tsv-handling)
- [Delivery and communication](#delivery-and-communication)

## Disk and device

- **Problem:** macOS shows nothing useful for a dynamic disk and offers to initialize it.
  **Fix:** never initialize; probe it with `disk_probe.py` and read `--volume ldm:NAME`.
- **Problem:** a raw tool reads 0 bytes while macOS has the volume mounted (FSKit holds the device).
  **Fix:** `diskutil unmountDisk /dev/diskN` first; read `/dev/rdiskN`.
- **Problem:** `/dev/rdisk*` rejects unaligned reads (EINVAL) and reports size 0 on seek.
  **Fix:** use the scripts, which align reads and ask the size by ioctl; plain `dd` needs `bs=` a multiple of 512.
- **Problem:** the user ejected or unplugged the disk while a remount or scan was racing.
  **Fix:** one process touches the disk at a time; tell the user before you mount, unmount or start a long read.
- **Problem:** two scans at once over a slow USB disk, each slower than both run in sequence.
  **Fix:** one heavy reader per disk; copy working sets to the local work folder first.
- **Problem:** the disk has data but no Windows folder, and the user thinks the mapping is wrong.
  **Fix:** check `backup boot sector OK`; a verified mapping on a data-only disk is the right answer.
- **Problem:** macOS auto-mounts FAT32/exFAT read-write.
  **Fix:** unmount at once, then `diskutil mount readOnly /dev/diskNsM`.
- **Problem:** Windows "Import Foreign Disks" on a dynamic disk writes its LDM database.
  **Fix:** keep the disk offline and read-only (diskpart) and read it raw.
- **Problem:** a failing disk with bad sectors.
  **Fix:** image it first with `ddrescue`, then work on the image; `ntfs_tool.py` zero-fills unreadable MFT records, counts them and exits 1.

## Privileges

- **Problem:** raw devices are root-only and the agent cannot type a sudo password.
  **Fix:** ask the user to type `! sudo chmod o+r /dev/rdiskN` (macOS) or `! sudo setfacl -m u:$USER:r /dev/sdX` (Linux) at the Claude Code prompt, or one `! sudo ...` command that writes into the work folder.
- **Problem:** a suggestion to `chown` the device to the user.
  **Fix:** never: it grants write access to the evidence. The `chmod o+r` grant is read-only and ends when the disk is re-attached.
- **Problem:** "Operation not permitted" on macOS even with sudo.
  **Fix:** give the terminal app Full Disk Access.
- **Problem:** files written by a `sudo` command are owned by root, so later unprivileged steps cannot append to them.
  **Fix:** let the privileged command write only its own output; later steps write new files.

## NTFS and inventory

- **Problem:** walking a mounted NTFS volume with nearly two million files over USB takes hours.
  **Fix:** `ntfs_tool.py inventory` reads the `$MFT` directly in minutes; for repeated runs, `dump-mft` once and use `--mft-dump`.
- **Problem:** an `$MFT` dump made by `ntfscat` has its records already fixed up.
  **Fix:** nothing to do: `--mft-dump` accepts both raw and fixed-up dumps.
- **Problem:** `ntfscat` printed 0 bytes.
  **Fix:** the device was held by a mount; unmount, or use `ntfs_tool.py cat`, which reports errors.
- **Problem:** a deleted file extracted fine but holds other data.
  **Fix:** deleted clusters may be reused; open or render every deleted copy before trusting it.
- **Problem:** two records with the same path (a live and a deleted version).
  **Fix:** `extract` copies both; the later one gets `name.ref<N>.ext`.
- **Problem:** a hard-linked file appears under one path only.
  **Fix:** the inventory lists one row per file (the Win32 name); search by name, not only by folder.
- **Problem:** inventory exit code 1.
  **Fix:** read stderr: unreadable records are counted; the TSV is otherwise complete. Report the count.
- **Problem:** an EFS-encrypted file fails to extract with "not supported".
  **Fix:** it needs the user's Windows keys; list it in the report as not readable.
- **Problem:** `inventory_walk.py` leaves `ctime_utc` empty on Linux.
  **Fix:** expected (Linux has no creation time there); use `mtime_utc`, or read NTFS raw with `ntfs_tool.py`.
- **Problem:** `--exclude-system` dropped a user file in a system-looking folder (`/Drivers/scanner/notes.txt`).
  **Fix:** documents under root vendor folders are now kept, and every other document-type file it drops is printed on stderr; `--dropped FILE` lists all dropped rows.

## Mail

- **Problem:** `grep` over mail found nothing, but the words were there.
  **Fix:** bodies and attachments are base64 or quoted-printable; index with `mail_tool.py index` and search decoded text.
- **Problem:** `Mail.MSMessageStore` or `.edb` looks like the mailbox (`find` shows it as `index`, 0 messages).
  **Fix:** it is only an ESE index (the note says so); the messages are the `.eml` files next to it. It is not an unsearched source.
- **Problem:** `convert` on Windows Live Mail or Windows Mail copies reports no messages.
  **Fix:** expected: those `.eml` files need no conversion; `index`, `show` and `attachments` read them directly.
- **Problem:** `find` says `~3` messages for a DBX that holds 40.
  **Fix:** `~N` is a size guess; `find --root $W/copies --count` or `convert` counts exactly.
- **Problem:** a small scanned attachment (a 30 KB 1-bit page) is missing from `atts/`.
  **Fix:** it was skipped as a logo; the skipped images are named on stderr. Rerun `attachments` with `--min-image-bytes 0` and a new `--map`.
- **Problem:** `Folders.dbx`, `Offline.dbx`, `Pop3uidl.dbx` convert to 0 messages.
  **Fix:** expected; they hold folder lists and POP3 state.
- **Problem:** Outlook Express 4 `.mbx/.idx` are not mbox.
  **Fix:** listed as `oe4-mbx`, unsupported.
- **Problem:** Eudora attachments are missing from the `.mbx`.
  **Fix:** they live in Eudora's `Attach` folder; `mail_tool.py find` lists it.
- **Problem:** `convert` fails on a PST.
  **Fix:** install readpst (`brew install libpst`, `sudo apt install pst-utils`); `brew install libpff` does not exist; on Windows run inside WSL.
- **Problem:** rerunning `index` or `attachments` with other terms or options exits 2.
  **Fix:** use a new `--out`/`--map`; the options of a file are kept in `*.params.json`.
- **Problem:** the attachment map has bare file names and `ocr.py` cannot find them.
  **Fix:** pass `--base` with the attachments folder.
- **Problem:** text inside attached `.msg` files and `rtf-body.rtf` is not in the index.
  **Fix:** extract attachments, then index the `.msg` files or `textscan.py` the folder.
- **Problem:** a `.msg` with only a compressed RTF body shows an empty body.
  **Fix:** it is flagged `[compressed RTF body not decoded]`; open it in Outlook or another converter if it matters.
- **Problem:** DBX conversion writes `fragments/*.eml` with odd subjects.
  **Fix:** they are tails of deleted messages (`[DBX fragment at 0x.. of NAME]`); they are indexed, read them for context.

## Text, OCR and search

- **Problem:** the owner's own street address appears on hundreds of invoices and drowns the real hits.
  **Fix:** search the specific document terms and parties instead; use `hits.py --exclude` for overlaps.
- **Problem:** a hit for the right word in the wrong document (customs "vistoria fisica", a power of attorney, another property's lease, a building permit).
  **Fix:** render the page and read it before calling it found.
- **Problem:** OCR splits or garbles words (`v1st0ria`, `vis toria`).
  **Fix:** fuzzy terms (default on OCR output) or a raw `re:` pattern such as `re:v[il1|][s5]t[o0]r[il1|]a`.
- **Problem:** a text PDF with one scanned signature page is never OCRed.
  **Fix:** `--needs-ocr` lists PDFs with any page under `--min-page-words` (default 1).
- **Problem:** `ocr.py` reads Portuguese scans as English.
  **Fix:** pass `--lang pt-BR,en-US`; the default is `en-US`.
- **Problem:** some OCR pages have no text.
  **Fix:** `hits.py ocr.tsv --textless 40`, then look at each page; blank backs and banners are common.
- **Problem:** a `--done` or `--out` file from another search makes a tool refuse to start.
  **Fix:** one resume file per search; start a new file for new terms.
- **Problem:** the default Homebrew python3 fails on docx/xlsx or `disk_probe.py --list` (broken pyexpat).
  **Fix:** run with another interpreter, for example `/usr/bin/python3`; `doctor.py` detects it.
- **Problem:** running `swiftc` or `cc` on a Mac without the Command Line Tools pops up an installer dialog.
  **Fix:** `doctor.py` checks `xcode-select -p` first; install with `xcode-select --install` when needed.
- **Problem:** `render_page.py` fails for page 2 and later on macOS without poppler.
  **Fix:** the sips/qlmanage fallback renders page 1 only; `brew install poppler`.

## macOS command-line tools

- **Problem:** BSD `strings` has no `-e l`, so UTF-16 text in `.doc` files is invisible.
  **Fix:** `textscan.py` reads cp1252 and UTF-16 runs of legacy Office files.
- **Problem:** on macOS versions that ship ugrep as `grep`, complex regexes are rejected
  (`grep --version` names ugrep).
  **Fix:** use `hits.py`/`textscan.py` patterns, or keep shell regexes short with `grep -E`.
- **Problem:** BSD `split` lacks `-n r/N` for round-robin chunks.
  **Fix:** use the tools' `--workers` instead of splitting lists by hand.
- **Problem:** `sort`, `cut`, `awk` abort or mangle lines on "illegal byte sequence".
  **Fix:** prefix them with `LC_ALL=C`.

## Shell and TSV handling

- **Problem:** `while IFS=$'\t' read -r a b c` collapses empty fields (tab is whitespace to `read`).
  **Fix:** split with `awk -F'\t'` or Python, not `read`.
- **Problem:** an exclusion regex anchored on the whole TSV line (`^/Windows`) never matches, because the line starts with the state column.
  **Fix:** match the column: `awk -F'\t' '$7 !~ /^\/Windows\//'`, or use `find_files.py --exclude-path`.
- **Problem:** paths in TSVs are escaped (`\t`, `\n`, `\\`).
  **Fix:** feed TSVs to the tools, which unescape them; `find_files.py --root MOUNT` prints openable paths.
- **Problem:** `cut` or `awk` over `ocr.tsv` mixes `#done<TAB>path<TAB>pages` lines into the data.
  **Fix:** filter `grep -v '^#'` first.
- **Problem:** `P="/usr/bin/python3 -I"; $P script.py` fails with "no such file" in zsh.
  **Fix:** zsh does not split a variable into words. Write the interpreter path in each command, or define `py() { /usr/bin/python3 -I "$@"; }`.

## Delivery and communication

- **Problem:** the user asked for "the file" and got a path on the old disk or in a temp folder.
  **Fix:** copy it with `copyout.py` to a folder on their machine (Desktop or Documents) and give that full path.
- **Problem:** delivered attachments have hash names (`0123456789abcdef.pdf`).
  **Fix:** `copyout.py --name-from-map $W/atts-map.tsv` names them `YYYY-MM-DD original name.ext` and records the mail in the manifest's `origin` column; other names go in the list as `source<TAB>new name`. Renaming by hand leaves the manifest pointing at the old name.
- **Problem:** `report.md` cannot be written (the harness refuses file writes).
  **Fix:** give the same report in the final message; the delivered copy and its manifest are the required outputs.
- **Problem:** `copyout.py` refuses the destination.
  **Fix:** it never writes inside `--root`, next to a source file, or on the attached disk that holds a source; pick a folder on the user's own disk (`--allow-same-volume` only for work disks).
- **Problem:** "not found" without numbers.
  **Fix:** always report the coverage table and the textless pages you looked at.
