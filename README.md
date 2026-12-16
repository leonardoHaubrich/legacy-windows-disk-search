# legacy-windows-disk-search

[![CI](https://github.com/leonardoHaubrich/legacy-windows-disk-search/actions/workflows/ci.yml/badge.svg)](https://github.com/leonardoHaubrich/legacy-windows-disk-search/actions/workflows/ci.yml)

An Agent Skill (Claude Code plugin) that finds one specific document on an old Windows hard disk:
a signed contract, an inspection report, a receipt, a letter, a scan or an e-mail attachment. It
works **read-only** on a USB disk or on a disk image. It is tested on macOS; Linux and Windows
hosts are supported by the code but not yet tested (see [Platforms](#platforms-and-test-status)).
It reads NTFS straight from the raw device, including deleted files and dynamic disks. It searches
document text, **e-mail of every Windows era** (Outlook PST/OST, Outlook Express DBX, Windows Mail and
Windows Live Mail, Thunderbird, Eudora) and OCRs scans. Then it copies the findings out with
sha256 hashes and reports what was covered.

The skill is a method plus a set of standard-library Python tools. The agent follows the method;
the tools do the parts where shell one-liners fail.

## Why

The method comes from a real search for a signed annex to an old contract. There were two old
Windows disks and a Mac. The figures below are rounded, and no data from that case is in this
repository:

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

## What it does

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

`mail_tool.py` finds every store in the inventory, converts it to `.eml`, decodes every body
(base64 and quoted-printable, where raw grep fails) and builds a TSV index: date, from, to, cc,
subject, hits. It then extracts attachments deduplicated by sha256 and dated with the mail's date,
so scans that arrived by mail go straight to OCR. `show` prints one decoded message with its
headers and attachment list, so a thread can be summarised with full names and addresses. Paths per Windows version and per client are in
[references/mail-stores.md](skills/legacy-windows-disk-search/references/mail-stores.md).

The full workflow is in [skills/legacy-windows-disk-search/SKILL.md](skills/legacy-windows-disk-search/SKILL.md).
Deeper notes are in [references/](skills/legacy-windows-disk-search/references/). Start with
[mail-stores.md](skills/legacy-windows-disk-search/references/mail-stores.md).

## Install

### Claude Code (plugin marketplace)

```text
/plugin marketplace add leonardoHaubrich/legacy-windows-disk-search
/plugin install legacy-windows-disk-search@legacy-windows-disk-search
```

From a shell:

```bash
claude plugin marketplace add leonardoHaubrich/legacy-windows-disk-search
claude plugin install legacy-windows-disk-search@legacy-windows-disk-search   # --scope project|local
```

To pin a version, append a git ref to the source, for example a release tag from the repository's
tags page (`leonardoHaubrich/legacy-windows-disk-search#<tag>`). The skill then loads by itself
when you describe the problem, or as `/legacy-windows-disk-search:legacy-windows-disk-search`.

### Claude Code (plain skill folder)

```bash
git clone https://github.com/leonardoHaubrich/legacy-windows-disk-search
cp -R legacy-windows-disk-search/skills/legacy-windows-disk-search ~/.claude/skills/
```

A symlink works too. For one project only, copy it to `.claude/skills/` in that project. Invoke
it as `/legacy-windows-disk-search` or just describe the task.

### Other agents (agentskills.io format)

The skill folder follows the [Agent Skills](https://agentskills.io) specification (only the
standard frontmatter fields), so other clients can load it:

- Cross-client folders: `.agents/skills/legacy-windows-disk-search/` in a project, or
  `~/.agents/skills/legacy-windows-disk-search/` (Codex, Gemini CLI and others scan these).
- Gemini CLI also reads `~/.gemini/skills/`.
- Community installer: `npx skills add leonardoHaubrich/legacy-windows-disk-search`.

Copy the whole folder: the scripts are referenced with paths relative to it. Only Claude Code
was used during development; the other clients were not tested.

## Quick start

Plug in the disk (or put the image in a folder) and ask, for example:

> I have my old office PC's disk on USB. Find the signed lease contract from 2009. It probably
> came by e-mail.

The agent checks the tools, identifies the disk and asks you for the one privileged step that a
raw device needs. Then it works in a folder such as `~/lwds-work/<case>`, keeps you posted on long
jobs, and delivers copies plus a report.

The same tools by hand, on an image:

```bash
S=skills/legacy-windows-disk-search/scripts
python3 -I $S/doctor.py --for probe --for mail --for ocr
python3 -I $S/disk_probe.py disk.img
python3 -I $S/ntfs_tool.py inventory --source disk.img --volume p1 --out work/inventory.tsv
python3 -I $S/find_files.py work/inventory.tsv --summary
python3 -I $S/find_files.py work/inventory.tsv --group mail --rows --out work/mail-rows.tsv
python3 -I $S/ntfs_tool.py extract --source disk.img --volume p1 --list work/mail-rows.tsv --outdir work/copies
python3 -I $S/mail_tool.py convert work/copies --outdir work/eml
python3 -I $S/mail_tool.py index --root work/eml work/copies --terms "lease,inspection" --fuzzy --out work/mail-index.tsv
python3 -I $S/mail_tool.py attachments --root work/eml work/copies --outdir work/atts --map work/atts-map.tsv
python3 -I $S/ocr.py --list work/atts-map.tsv --base work/atts --lang en-US --out work/atts-ocr.tsv
python3 -I $S/hits.py work/mail-index.tsv work/atts-ocr.tsv -t "inspection"
```

For a real disk, use the raw device that `disk_probe.py --list` prints (`/dev/rdisk4`,
`/dev/sdb`, `\\.\PhysicalDrive2`) as `--source`.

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

## Safety model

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
tool. Raw devices need administrator rights (or a one-time read grant, see the skill).

## Development

```bash
python3 -m venv .venv
.venv/bin/pip install pytest pytest-cov
.venv/bin/pytest
.venv/bin/pytest --cov=skills/legacy-windows-disk-search/scripts --cov-report=term-missing
```

- Tests are plain pytest functions on synthetic fixtures (`tests/builders_*.py`); tests that need
  `mkntfs`/`ntfscp`, poppler or tesseract skip when those are missing. Coverage must stay above 80%.
- Evals: `evals/` (repository level, not shipped with the skill) has three cases (a scanned receipt in Windows
  Live Mail, a document on a spanned dynamic disk with Outlook Express mail, a paste-ready e-mail
  summary in Portuguese). Disk images are not committed: each case's `place-files.sh` builds its
  image with `evals/make_fixtures.py` (needs this repository's `tests/` and, for the basic
  image, pdftoppm).
- Plugin check: `claude plugin validate --strict .`
- Design contract and file formats: [docs/DESIGN.md](docs/DESIGN.md).
- Releases: bump the version in `.claude-plugin/plugin.json`, `pyproject.toml` and
  `skills/legacy-windows-disk-search/scripts/lwds/__init__.py` together.
- Only synthetic data in this repository: fictitious names, `example.com` addresses. The "Why"
  section describes a real case in rounded numbers only.

## License

MIT. See [LICENSE](LICENSE).

## Em portugues

Skill para agentes (plugin do Claude Code) que procura um documento específico num HD antigo de
Windows: contrato assinado, termo de vistoria, recibo, carta, digitalização ou anexo de e-mail.
Funciona **só leitura**, com o disco via USB ou com uma imagem. Testada no macOS; Linux e Windows
são suportados pelo código, mas ainda não foram testados.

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
