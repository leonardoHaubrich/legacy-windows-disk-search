<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/logo-dark.svg">
    <img src="docs/assets/logo.svg" width="112" height="112" alt="legacy-windows-disk-search logo: a magnifying glass whose lens is a disk platter, with an envelope inside">
  </picture>
</p>

<h1 align="center">legacy-windows-disk-search</h1>

<p align="center">
  <strong>Find the one document that matters on an old Windows disk: files, deleted files, old e-mail and scans, all read-only.</strong>
</p>

<p align="center">
  <a href="https://github.com/leonardoHaubrich/legacy-windows-disk-search/actions/workflows/ci.yml"><img src="https://github.com/leonardoHaubrich/legacy-windows-disk-search/actions/workflows/ci.yml/badge.svg" alt="CI status"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="License: MIT"></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/python-3.9%2B-blue.svg" alt="Python 3.9 or newer"></a>
  <a href="#install"><img src="https://img.shields.io/badge/Claude%20Code-plugin-D97757.svg" alt="Claude Code plugin"></a>
  <a href="https://agentskills.io"><img src="https://img.shields.io/badge/Agent%20Skills-format-555555.svg" alt="Agent Skills format"></a>
</p>

<p align="center">
  <a href="#install">Install</a> &middot;
  <a href="#what-you-can-ask">What you can ask</a> &middot;
  <a href="#try-it-without-a-disk">Try it without a disk</a> &middot;
  <a href="#how-it-works">How it works</a> &middot;
  <a href="#safety-and-privacy">Safety and privacy</a> &middot;
  <a href="#faq">FAQ</a> &middot;
  <a href="#em-português">Em português</a>
</p>

## See it work

<p align="center">
  <img src="docs/assets/demo.gif" width="900" alt="Staged replay in a terminal: the user asks Claude Code to find a scanned repair receipt on a synthetic Windows 7 disk image. The agent hashes the image, identifies one NTFS volume with the backup boot sector OK, inventories 41 entries from the MFT including 1 deleted, finds the Windows Live Mail store, indexes the mail, extracts two attachments, OCRs them, finds receipt number R-58213, shows the rendered page, copies the PDF out with its sha256, shows the image hash unchanged and ends with a short report.">
</p>

In about 45 seconds: the agent identifies the disk, finds the mail store, OCRs the attached scan
and returns receipt R-58213 with its sha256, without changing the image.
[Watch it as video (MP4)](docs/assets/demo.mp4) to pause and zoom.

<sub>Replay of a session on the synthetic test disk image (fictitious names and data). Commands
and outputs are real; long lines are trimmed, some output lines are folded (the "+N lines"
notes), the work-folder path is shortened to ~/lwds-demo, and the typing and pacing are
scripted. Claude's messages and the Read and Write tool lines are staged: written for the
replay, not recorded from a live session. The image is built by
[`evals/make_fixtures.py`](evals/make_fixtures.py); the replay's source and build script are in
[`docs/demo/`](docs/demo/). A full report from the same image:
[examples/sample-report.md](examples/sample-report.md).</sub>

Plug in a USB disk or point it at a disk image; what it finds is copied to your computer with
sha256 hashes.

- **Tested on macOS.** Linux and Windows pass the full test suite in CI but were not yet run
  against a real disk ([test status](#platforms-and-test-status)).
- **Nothing is written to the old disk**, and the bundled tools make no network connections.
  What the agent reads to answer you goes to your model provider
  ([details](#safety-and-privacy)).

## Install

**In Claude Code**, type:

```text
/plugin marketplace add leonardoHaubrich/legacy-windows-disk-search
/plugin install legacy-windows-disk-search@legacy-windows-disk-search
```

That is all. The skill loads by itself when you describe the problem, or you can call it as
`/legacy-windows-disk-search:legacy-windows-disk-search` (plugin name, then skill name).

<details>
<summary><strong>Shell install, pinning and updating</strong></summary>

From a shell, in one command:

```bash
claude plugin install legacy-windows-disk-search --marketplace leonardoHaubrich/legacy-windows-disk-search
```

If your Claude Code does not know `--marketplace`, update it or use the two-step form:

```bash
claude plugin marketplace add leonardoHaubrich/legacy-windows-disk-search
claude plugin install legacy-windows-disk-search@legacy-windows-disk-search
```

Add `--scope project` or `--scope local` to the install command to install for one project only.

**Pinning a release.** To stay on a release, add the marketplace with its tag:

```text
/plugin marketplace add leonardoHaubrich/legacy-windows-disk-search#v0.1.0
```

All releases are on the [releases page](https://github.com/leonardoHaubrich/legacy-windows-disk-search/releases).

**Updating.** The plugin declares a version (`0.1.0` today), and Claude Code keeps your
installed copy until that version changes. Every release bumps it. To update by hand, then
restart Claude Code:

```bash
claude plugin update legacy-windows-disk-search@legacy-windows-disk-search
```

Auto-update is off by default for marketplaces you add yourself. You can turn it on for this one
in `/plugin`, under Marketplaces. What changed in each release: [CHANGELOG.md](CHANGELOG.md).

</details>

<details>
<summary><strong>Plain skill folder (no plugin)</strong></summary>

```bash
git clone https://github.com/leonardoHaubrich/legacy-windows-disk-search
cp -R legacy-windows-disk-search/skills/legacy-windows-disk-search ~/.claude/skills/
```

A symlink works too. For one project only, copy it to `.claude/skills/` in that project. Invoke
it as `/legacy-windows-disk-search` or just describe the task.

</details>

<details>
<summary><strong>Other agents (agentskills.io format)</strong></summary>

The skill folder follows the [Agent Skills](https://agentskills.io) specification (only the
standard frontmatter fields), so other clients can load it:

- Cross-client folders: `.agents/skills/legacy-windows-disk-search/` in a project, or
  `~/.agents/skills/legacy-windows-disk-search/` (Codex, Gemini CLI and others scan these).
- Gemini CLI also reads `~/.gemini/skills/`.
- Community installer: `npx skills add leonardoHaubrich/legacy-windows-disk-search`.

Copy the whole folder: the scripts are referenced with paths relative to it. Only Claude Code
was used during development; the other clients were not tested.

</details>

## What you can ask

Plug in the disk (or put the image in a folder) and describe what you are looking for, in your
own words. For example:

> I have my old office PC's disk on USB. Find the signed lease contract from 2009. It probably
> came by e-mail.

> In March 2011 Bob paid for a laptop repair at ACME Computer Service and e-mailed me a scan of
> the receipt. I used Windows Live Mail back then. I need the receipt number.

> My Mac says this disk is not readable and offers to initialize it. Windows called it a dynamic
> disk. Please don't change anything, just find the signed maintenance agreement on it.

> I deleted the inspection report from this disk years ago. Is it still there?

> Summarise the e-mails with Globex about the forklift purchase: date, who wrote to whom with
> full names and addresses, subject, and one line of what each said.

> I need to be sure the signed annex is not on this disk. Tell me exactly what you checked.

> Tenho o HD antigo do escritório no USB. Preciso achar o termo de vistoria assinado de 2010,
> acho que veio por e-mail no Outlook Express.

**What happens next.** The agent checks the tools on your machine, identifies the disk and works
in a folder on your computer, such as `~/lwds-work/<case>`. It keeps you posted on long jobs and
ends with copies of what it found, their sha256 hashes and a report of what it covered, including
what it did not find. A raw USB device needs one privileged step that the agent cannot do for
you: it asks you to type a single read-only grant such as `! sudo chmod o+r /dev/rdisk4` at the
Claude Code prompt. Disk images need nothing.

## Try it without a disk

No old disk on your desk? Build the synthetic test image (a Windows 7 laptop with Windows Live
Mail and a scanned receipt, all fictitious) and ask for the receipt, as in the demo above. You
need git, Python 3.9+ and `pdftoppm` (poppler).

```bash
git clone https://github.com/leonardoHaubrich/legacy-windows-disk-search ~/lwds-repo
mkdir -p ~/lwds-demo
sh ~/lwds-repo/evals/receipt-scan-windows-live-mail/place-files.sh ~/lwds-demo
cd ~/lwds-demo && claude
```

Then paste:

> I have an image of my old Windows 7 laptop drive in this folder: basic-ntfs-disk.img. Back in
> March 2011 my colleague Bob paid for a laptop repair at ACME Computer Service, and I'm pretty
> sure he scanned the receipt and emailed it to me. I was using Windows Live Mail back then. I
> need the receipt number for an insurance claim. Can you find the receipt and put a copy in
> ./found? Please don't change the image itself.

The expected answer is receipt R-58213, the same one the eval's
[grader](evals/receipt-scan-windows-live-mail/graders/01-receipt-number.md) checks for.

## How it works

The skill is a method plus a set of standard-library Python tools. The agent follows the method;
the tools do the parts where shell one-liners fail.

```mermaid
%%{init: {"flowchart": {"wrappingWidth": 320}}}%%
flowchart TD
    subgraph RO["Old disk (read-only)"]
        SRC[("Old Windows disk<br/>USB or image file")]
    end
    ASK(["You describe the document"]) --> DOC["Check the machine<br/>doctor.py"]
    DOC --> GRANT(["Your one step, raw devices only:<br/>! sudo chmod o+r /dev/rdiskN<br/>(images need nothing)"])
    GRANT --> PROBE{"Identify the disk<br/>disk_probe.py"}
    SRC -. "read-only" .-> PROBE

    PROBE -->|"Basic: MBR or GPT"| NTFS["Read NTFS raw, no mount<br/>every file from the MFT,<br/>deleted files included"]
    PROBE -->|"Dynamic: LDM"| LDM["Join the LDM extents<br/>check the backup boot sector"]
    PROBE -->|"FAT32 or exFAT"| MNT["Mount read-only<br/>and walk it (live files)"]
    PROBE -->|"BitLocker"| STOP["Stop: no decryption<br/>ask for the recovery key"]
    LDM --> NTFS
    NTFS --> INV["Inventory every file"]
    MNT --> INV

    subgraph WORK[" "]
        TRI["Triage by name, date and folder"]
        MAIL["E-mail stores<br/>Outlook PST and OST<br/>Outlook Express DBX<br/>Windows Live Mail EML"]
        TXT["Document text<br/>Office, PDF, RTF"]
        OCR["Scans<br/>OCR every page"]
        HITS["Hits"]
        LOOK["Render the page and look at it"]
        COPY["Copy to your machine with sha256"]
        REP["Report: findings, coverage, negatives"]
        TRI --> MAIL
        TRI --> TXT
        TRI --> OCR
        MAIL -->|"attachments"| OCR
        MAIL --> HITS
        TXT --> HITS
        OCR --> HITS
        HITS --> LOOK --> COPY --> REP
    end
    INV -->|"work folder<br/>on your computer"| TRI

    classDef you fill:#FFF4E5,stroke:#D97706,color:#1F2328
    classDef stop fill:#FDECEC,stroke:#C93C37,color:#1F2328
    class ASK,GRANT you
    class STOP stop
```

Nothing is ever written to the old disk: it is only read, and everything the tools produce
(inventory, decoded mail, OCR text, copies) goes to a work folder on your computer. The same
steps as text, with the tool behind each one:

| Step | Tool |
| - | - |
| Check the machine: tools, privileges, raw read access | `doctor.py` |
| Identify the disk: MBR/GPT, basic or dynamic (LDM), filesystems, BitLocker | `disk_probe.py` |
| Inventory every file from the `$MFT` (live and deleted), extract files, dump the MFT | `ntfs_tool.py` |
| Inventory a mounted FAT32/exFAT volume | `inventory_walk.py` |
| Filter by name (fuzzy), time window, location, extension group, deleted | `find_files.py` |
| **Mail:** find stores, convert DBX/PST/OST/mbox/.msg, index decoded mail, read, extract attachments | `mail_tool.py` |
| Search document text (Office, legacy .doc, RTF, PDF, mail) and list scans that need OCR | `textscan.py` |
| OCR scans (Apple Vision on macOS, tesseract elsewhere), parallel and resumable | `ocr.py` |
| Search results with OCR-tolerant terms, follow a running job | `hits.py` |
| Render a page to PNG to confirm it visually | `render_page.py` |
| Copy findings out with sha256 verification and kept mtimes | `copyout.py` |
| Optional: mount dynamic-disk volumes read-only on macOS | `macos/mount_ldm.sh` |

The full workflow is in [skills/legacy-windows-disk-search/SKILL.md](skills/legacy-windows-disk-search/SKILL.md).
Deeper notes are in [references/](skills/legacy-windows-disk-search/references/). Start with
[mail-stores.md](skills/legacy-windows-disk-search/references/mail-stores.md).

## E-mail of the Windows era (Outlook, Outlook Express, Windows Live Mail)

On an old office PC, e-mail is usually where the document is. Scans went out by e-mail, signed
copies came back, and the attachment stays in the mail store long after the loose file was
deleted. The skill treats mail as a first-class source, not an afterthought:

| Client | Era | What is on disk | How the skill reads it |
| - | - | - | - |
| **Outlook Express 5/6** | Windows 98 to XP | one `.dbx` per folder under `Identities/{GUID}` | native DBX decoder, including deleted records |
| **Windows Mail / Windows Live Mail** | Vista, 7 (2007-2012) | one `.eml` per message under `AppData/Local/Microsoft/Windows Live Mail` | read directly; `Mail.MSMessageStore` is only an index |
| **Outlook** (97 to 2016) | all | `.pst` / `.ost`, plus `.msg` files and the `Content.Outlook` / `OLK` attachment cache | `readpst` (libpst) for PST/OST; `.msg` and caches read natively |
| Thunderbird, Eudora | all | mbox files | native |

`mail_tool.py` finds every store in the inventory and converts it to `.eml`. It decodes every
body (base64 and quoted-printable, where raw grep fails) and builds a TSV index: date, from, to,
cc, subject, hits. It then extracts attachments deduplicated by sha256 and dated with the mail's
date, so scans that arrived by mail go straight to OCR. `show` prints one decoded message with
its headers and attachment list, so a thread can be summarised with full names and addresses.
Paths per Windows version and per client are in
[references/mail-stores.md](skills/legacy-windows-disk-search/references/mail-stores.md).

## Safety and privacy

### The disk stays untouched

- Sources (devices and images) are opened read-only. Nothing is mounted unless you ask for it,
  and mounts are read-only.
- The tools refuse outputs that would land on the evidence: `ntfs_tool.py` refuses the source
  and any disk device, `copyout.py`, `render_page.py` and `inventory_walk.py` refuse folders on
  the evidence mount.
- Copies are hashed while they are read, re-read and checked before they are renamed into
  place, and listed in a manifest with sha256, size and the original mtime.
- Caps (page limits, size limits, skipped small images) are flags and are always reported.
- Per-OS steps to keep the disk read-only (Windows SAN policy and `diskpart` read-only,
  Linux `blockdev --setro`, macOS FAT/exFAT auto-mount) are in
  [references/platforms.md](skills/legacy-windows-disk-search/references/platforms.md).

### Where your data goes

Two different things, stated separately:

- **The tools are local.** The bundled scripts contain no network code. OCR runs on your machine
  (Apple Vision on macOS, or a local tesseract).
- **The agent is not.** To do its job, the agent reads search hits, decoded e-mail, OCR text and
  rendered page images. That content goes to the model provider of the agent you run (for
  Claude Code, Anthropic or the cloud provider you set it up with), under that provider's terms. Do not point it at a disk you are not
  allowed to share with that provider.

The work folder (`~/lwds-work/<case>`) holds copies of personal files: mail, attachments, page
images. Delete it when you are done. Nothing in this repository is real data: every name, file
and address in the tests, evals and demo is fictitious. Security issues:
[SECURITY.md](SECURITY.md).

## Platforms and test status

| Host | Status |
| - | - |
| macOS | Developed and tested here: two real USB disks (a spanned dynamic disk and a basic NTFS disk with nearly two million files), unit and CLI tests, a synthetic image attached as a real `/dev/rdiskN`, Vision and tesseract OCR end to end, `ldmcat` on a synthetic dynamic disk. |
| Linux | The full test suite passes in CI on Ubuntu (Python 3.9 and 3.12, with poppler, tesseract, ntfs-3g and pst-utils). Not yet run against a real USB disk on Linux. Device size ioctls and `lsblk` parsing are tested only with mocks. |
| Windows | The full test suite passes in CI on Windows (Python 3.12, no optional tools installed). Not yet run against a real disk on a Windows machine; raw `\\.\PhysicalDriveN` access is covered only by mocked tests. |

Never verified anywhere: converting a real Outlook PST/OST (readpst ran only against mocks),
DBX and `.msg` files made by the real programs (only synthetic files), `macos/mount_ldm.sh` end
to end, 4K-sector disks, and real mirrored, striped or RAID-5 dynamic volumes. Details:
[references/platforms.md](skills/legacy-windows-disk-search/references/platforms.md).

**Help wanted.** If you have any of these, a short report is worth more than code: a Linux or
Windows machine with an old disk, a real PST/OST, DBX or `.msg` file, a 4K-sector disk, or a
mirrored, striped or RAID-5 dynamic disk. Run `doctor.py` and `disk_probe.py` and tell us what
happened with the
[field report form](https://github.com/leonardoHaubrich/legacy-windows-disk-search/issues/new?template=field_report.yml).
Never attach real files; the form says what to remove first.

## Requirements

Python 3.9 or newer, standard library only. Optional tools, by task (`doctor.py` prints the
exact install command for your OS):

| Task | macOS | Linux (Debian/Ubuntu) | Windows |
| - | - | - | - |
| PDF text, page rendering | `brew install poppler` | `sudo apt install poppler-utils` | `winget install oschwartz10612.Poppler` |
| OCR | Apple Vision (`xcode-select --install`) or `brew install tesseract tesseract-lang` | `sudo apt install tesseract-ocr tesseract-ocr-por` | `winget install UB-Mannheim.TesseractOCR` |
| Outlook PST/OST | `brew install libpst` | `sudo apt install pst-utils` | inside WSL only |
| Mounting (optional) | macFUSE + `gromgit/fuse/ntfs-3g-mac` | `ntfs-3g`, `ldmtool` | native |

Outlook Express, Windows Mail, Windows Live Mail, Thunderbird and Eudora mail need no extra
tool. Raw devices need administrator rights or a one-time read grant (the FAQ entry
[Why does it ask me to run sudo?](#faq) explains it).

## Using the tools by hand

The scripts are plain Python CLIs and work without any agent. Every one has `--help` with
examples.

<details>
<summary><strong>The demo search, step by step</strong> (runs on the image from <a href="#try-it-without-a-disk">Try it without a disk</a>)</summary>

```bash
cd ~/lwds-demo
S=~/lwds-repo/skills/legacy-windows-disk-search/scripts
python3 -I $S/doctor.py --for probe --for mail --for ocr
python3 -I $S/disk_probe.py basic-ntfs-disk.img
mkdir -p work
python3 -I $S/ntfs_tool.py inventory --source basic-ntfs-disk.img --volume p1 --out work/inventory.tsv
python3 -I $S/find_files.py work/inventory.tsv --summary
python3 -I $S/find_files.py work/inventory.tsv --group mail --rows --out work/mail-rows.tsv
python3 -I $S/ntfs_tool.py extract --source basic-ntfs-disk.img --volume p1 --list work/mail-rows.tsv --outdir work/copies
python3 -I $S/mail_tool.py convert work/copies --outdir work/eml
python3 -I $S/mail_tool.py index --root work/eml work/copies --terms "receipt,repair" --fuzzy --out work/mail-index.tsv
python3 -I $S/mail_tool.py attachments --root work/eml work/copies --outdir work/atts --map work/atts-map.tsv
python3 -I $S/ocr.py --list work/atts-map.tsv --base work/atts --lang en-US --out work/atts-ocr.tsv
python3 -I $S/hits.py work/mail-index.tsv work/atts-ocr.tsv -t "receipt"
```

</details>

If `doctor.py` exits 3 with a `use: /path/to/python3 -I` line, write that interpreter in place of
`python3` in every command. For a real disk, use the raw device that `disk_probe.py --list`
prints (`/dev/rdisk4`, `/dev/sdb`, `\\.\PhysicalDrive2`) as `--source`, and the `--volume` that
`disk_probe.py` prints for it.

## FAQ

<details>
<summary><strong>Will it change anything on my old disk?</strong></summary>

No. Sources are opened read-only, nothing is mounted read-write, and the tools refuse to write
output onto the disk. The skill also tells the agent never to run chkdsk, fsck, ntfsfix or a
Windows "repair", and never to initialize a disk the OS does not recognise. See
[Safety and privacy](#safety-and-privacy).

</details>

<details>
<summary><strong>Does my data leave my computer? Does it need the internet?</strong></summary>

The tools do not: they contain no network code, and OCR is local. The agent does: what it reads
from the disk to answer you (hits, e-mail text, OCR text, page images) goes to your model
provider. Installing the plugin and the optional tools (poppler, tesseract, libpst) also needs
the internet. Details in [Where your data goes](#where-your-data-goes).

</details>

<details>
<summary><strong>Why does it ask me to run sudo? Why chmod and never chown?</strong></summary>

Raw disk devices are readable only by an administrator, and the agent cannot type your password.
`sudo chmod o+r /dev/rdisk4` (macOS) or `sudo setfacl -m u:$USER:r /dev/sdb` (Linux) gives read
access only, until the disk is unplugged. `chown` would also give write access to the evidence,
so the skill never suggests it. On Windows, start Claude Code from an elevated terminal. Disk
images need no privileges at all.

</details>

<details>
<summary><strong>Can it open BitLocker volumes?</strong></summary>

No. The skill detects them (`fs=bitlocker`) and stops; it does not decrypt. You need the
recovery key and a tool that unlocks the volume first.

</details>

<details>
<summary><strong>Can it fix or repair a disk?</strong></summary>

No. It is a search tool, not a repair tool. Never run chkdsk or a Windows repair on a disk you
want to search: it writes to the disk.

</details>

<details>
<summary><strong>The disk clicks or has bad sectors.</strong></summary>

Stop and make an image first with `ddrescue`, then work on the image. `ntfs_tool.py` zero-fills
MFT records it cannot read, counts them and exits 1, but every extra read stresses a failing disk.

</details>

<details>
<summary><strong>Does it work on Windows or Linux? Do I need a Mac?</strong></summary>

The code supports macOS, Linux and Windows hosts, and the test suite passes on all three in CI.
Only macOS was used with real disks so far. See [Platforms and test status](#platforms-and-test-status);
a report from your Linux or Windows machine helps a lot.

</details>

<details>
<summary><strong>Does it work without Claude Code? In claude.ai or Cowork?</strong></summary>

Without Claude Code, yes: the scripts are plain Python 3.9+ CLIs ([Using the tools by hand](#using-the-tools-by-hand)),
and the skill folder loads in other Agent Skills clients (not tested). For a raw USB disk, the
agent must run on the machine the disk is plugged into, with local device access, so hosted
chat apps cannot read it.

</details>

<details>
<summary><strong>How long does it take?</strong></summary>

It depends on the disk and on the number of scans. Reading the `$MFT` of a disk with nearly two
million files took under a minute; walking the same disk through a mount would take hours. OCR of real
scans ran at about 90 pages per minute with Apple Vision, so a few thousand pages is an
hours-long job. The agent runs long jobs in the background and posts progress
([OCR speed](skills/legacy-windows-disk-search/references/ocr.md#speed)).

</details>

## Troubleshooting

| Symptom | Fix |
| - | - |
| Installing from `/plugin` fails, and you have no GitHub SSH key | Set `CLAUDE_CODE_PLUGIN_PREFER_HTTPS=1` before starting Claude Code, then install again. |
| The skill does not start when you describe the task | Call it directly: `/legacy-windows-disk-search:legacy-windows-disk-search`. |
| `doctor.py` exits 3 and prints a `use:` line | Your `python3` is too old or broken. Use the interpreter it names in every command ([gotchas](skills/legacy-windows-disk-search/references/gotchas.md#text-ocr-and-search)). |
| A raw read returns 0 bytes | macOS has the volume mounted. `diskutil unmountDisk /dev/diskN` first, then read `/dev/rdiskN` ([gotchas](skills/legacy-windows-disk-search/references/gotchas.md#disk-and-device)). |
| "Operation not permitted" on macOS, even with sudo | Give your terminal app Full Disk Access ([gotchas](skills/legacy-windows-disk-search/references/gotchas.md#privileges)). |
| A PST or OST was found but not converted | Install readpst: `brew install libpst` or `sudo apt install pst-utils`; on Windows, inside WSL ([gotchas](skills/legacy-windows-disk-search/references/gotchas.md#mail)). |

More field pitfalls, one line each with the fix:
[references/gotchas.md](skills/legacy-windows-disk-search/references/gotchas.md).

## Contributing

Contributions are welcome, and the most useful one is often not code: running the tools on a
kind of disk or mail store nobody has tried yet, and telling us what happened.

- Read [CONTRIBUTING.md](CONTRIBUTING.md) first. The one rule: **no real data**, ever. Use
  fictitious names (Alice, Bob, ACME, Globex) and `example.com` addresses.
- Open an issue with a form:
  [field report](https://github.com/leonardoHaubrich/legacy-windows-disk-search/issues/new?template=field_report.yml),
  [disk not recognized](https://github.com/leonardoHaubrich/legacy-windows-disk-search/issues/new?template=disk_not_recognized.yml),
  [bug report](https://github.com/leonardoHaubrich/legacy-windows-disk-search/issues/new?template=bug_report.yml),
  [new mail client or filesystem](https://github.com/leonardoHaubrich/legacy-windows-disk-search/issues/new?template=feature_request.yml).
  Each form lists the fields to remove from tool output before you paste it (paths with your
  username, the old PC's disk group name, disk GUIDs, disk models). Never attach inventories,
  mail indexes, extracted files or screenshots of file listings.
- Security problems go through [SECURITY.md](SECURITY.md), not a public issue.
- Everyone taking part follows the [Code of Conduct](CODE_OF_CONDUCT.md).

## Why this exists

The method comes from a real search for a signed annex to an old contract. There were two old
Windows disks and a Mac.

<details>
<summary><strong>The full story</strong> (figures rounded; no data from that case is in this repository)</summary>

- **Disk one was a dynamic disk.** One NTFS volume was spanned over two extents with a small FAT32
  volume between them. macOS showed nothing useful. Parsing the LDM database and joining the
  extents gave a readable volume. The NTFS backup boot sector at the end of the volume proved the
  mapping. The disk held only data, which at first looked like a mounting error; the check showed
  it was not.
- **Disk two was a basic NTFS disk with nearly two million files.** Walking it through the macOS
  read-only mount over USB would take hours. Reading the `$MFT` directly listed every file, live
  and deleted, in under a minute.
- **Name and text search found only drafts** and an unrelated document about something else.
- **E-mail was the richest source.** There were about fifty thousand Windows Live Mail messages.
  Raw grep missed the base64 bodies; decoding every message found the negotiation thread and a
  request to scan the signed contract. That scan held only the contract, without the annex.
- **A few thousand e-mails in the time window** had their attachments extracted and deduplicated
  by hash. Scans from mail and disk were OCRed: several hundred files, thousands of pages. Hits
  were watched live and triaged with OCR-tolerant patterns.
- **The negative was verified before it was reported.** Every file was read, with 0 errors, and
  the textless pages were looked at. The report stated that the document is not on the disks and
  named who most likely holds the paper original, based on the e-mail thread.

This repository turns that work into a repeatable, read-only workflow with tests.

</details>

## Development

```bash
python3 -m venv .venv
.venv/bin/pip install pytest pytest-cov
.venv/bin/pytest
.venv/bin/pytest --cov=skills/legacy-windows-disk-search/scripts --cov-report=term-missing
```

- Tests are plain pytest functions on synthetic fixtures (`tests/builders_*.py`); tests that need
  `mkntfs`/`ntfscp`, poppler or tesseract skip when those are missing. Coverage must stay above 80%.
- Evals: `evals/` (repository level, not shipped with the skill) has three cases (a scanned
  receipt in Windows Live Mail, a document on a spanned dynamic disk with Outlook Express mail, a
  paste-ready e-mail summary in Portuguese). Disk images are not committed: each case's
  `place-files.sh` builds its image with `evals/make_fixtures.py` (needs this repository's
  `tests/` and, for the basic image, pdftoppm).
- Plugin check: `claude plugin validate --strict .`
- Design contract and file formats: [docs/DESIGN.md](docs/DESIGN.md).
- Demo GIF: `docs/demo/build.sh` rebuilds it from the captured session in
  [docs/demo/](docs/demo/) (needs vhs and ffmpeg).
- Releases: the version bump, changelog and tag steps are in
  [CONTRIBUTING.md](CONTRIBUTING.md#releases-maintainers).
- Only synthetic data in this repository: fictitious names, `example.com` addresses. The "Why"
  section describes a real case in rounded numbers only.

## License

MIT. See [LICENSE](LICENSE).

## Em português

Skill para agentes (plugin do Claude Code) que procura um documento específico num HD antigo de
Windows: contrato assinado, termo de vistoria, recibo, carta, digitalização ou anexo de e-mail.
Funciona **só leitura**, com o disco via USB ou com uma imagem. Testada no macOS com discos
reais. No Linux e no Windows a suíte de testes passa no CI, mas a skill ainda não foi usada com
um disco real.

- **Instalar no Claude Code:** `/plugin marketplace add leonardoHaubrich/legacy-windows-disk-search`
  e depois `/plugin install legacy-windows-disk-search@legacy-windows-disk-search`.
- **Usar:** conecte o disco e descreva o que procura, por exemplo "tenho o HD antigo do
  escritório, preciso achar o contrato de locação assinado de 2009, acho que veio por e-mail".
- **O que o agente faz:** identifica o disco (inclusive disco dinâmico que o Mac não abre), lê o
  NTFS direto (todos os arquivos, até os apagados) e procura por nome, data e pasta. Também
  procura nos e-mails da época (Outlook `.pst`, Outlook Express `.dbx`, Windows Live Mail `.eml`,
  Thunderbird), decodificando cada mensagem e extraindo os anexos sem duplicatas, faz
  OCR das digitalizações em português, confere as páginas olhando a imagem, copia o que achou
  para o seu computador com hash sha256 e entrega um relatório com a cobertura.
- **Acesso ao disco:** o agente não digita senha. Ele vai pedir que você rode um comando com
  `! sudo ...` no próprio Claude Code (por exemplo `! sudo chmod o+r /dev/rdisk4`, que libera
  só leitura até o disco ser reconectado).
- **Segurança:** nada é gravado no disco antigo; todo o trabalho fica numa pasta do seu
  computador.
- **Privacidade:** as ferramentas não acessam a rede e o OCR roda no seu computador. Mas o que o
  agente lê para responder (resultados da busca, texto dos e-mails, texto do OCR, imagens das
  páginas) vai para o provedor do modelo que você usa (no Claude Code, a Anthropic ou o provedor
  de nuvem que você configurou). A pasta de trabalho guarda cópias de arquivos pessoais:
  apague-a quando terminar.
- **Demonstração:** o GIF acima (também em [vídeo MP4](docs/assets/demo.mp4)) é uma reprodução de uma sessão sobre a imagem de disco sintética
  dos testes (nomes e dados fictícios). Os comandos e as saídas são reais; linhas longas
  foram cortadas e algumas saídas resumidas. As mensagens do Claude, as linhas das ferramentas
  Read e Write e o ritmo foram roteirizados, não gravados ao vivo. Para testar sem disco, veja a
  seção ["Try it without a disk"](#try-it-without-a-disk) (em inglês).
