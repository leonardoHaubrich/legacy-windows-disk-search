# Contributing

Thanks for helping. This project finds documents on old Windows disks, and its main asset is
being exact about what was tested. The most useful contribution is often not code: it is
running the tools on a kind of disk or mail store nobody has tried yet and telling us what
happened.

By taking part you agree to the [Code of Conduct](CODE_OF_CONDUCT.md).

## The one rule: no real data

This repository is public. **Never attach, paste or commit real personal data**: no disk images,
MFT dumps, mail stores (`.pst`, `.dbx`, `.eml` from a real mailbox), `inventory.tsv`,
`mail-index.tsv`, extracted files, OCR output, or screenshots of file listings. Not in issues,
pull requests, discussions or security reports.

- Use only synthetic data: fictitious people and companies (Alice Example, Bob Example, Carol
  Sample, ACME, Globex) and `example.com` addresses.
- Before you paste tool output, remove what identifies a person or a machine. The issue forms
  list the exact fields (paths with your username, the old PC's disk group name, disk GUIDs,
  disk model names).
- To show a bug, build a synthetic file that triggers it (see [Tests](#tests)). A failing test
  is the best bug report.

## Ways to help

### 1. Field reports (most wanted)

These were never verified anywhere (from the README's test status):

- converting a real Outlook PST/OST (readpst ran only against mocks);
- DBX and `.msg` files made by the real programs (only synthetic files);
- `macos/mount_ldm.sh` end to end;
- 4K-sector disks;
- real mirrored, striped or RAID-5 dynamic volumes.

Linux and Windows hosts are also not yet run against a real disk: the test suite passes in CI
there, but raw device access is covered only by mocks.

If you have one of these, run `doctor.py` and `disk_probe.py` on it and open a
[field report](https://github.com/leonardoHaubrich/legacy-windows-disk-search/issues/new?template=field_report.yml), whether it worked or failed. If the
disk is not recognized at all, use the
[disk not recognized](https://github.com/leonardoHaubrich/legacy-windows-disk-search/issues/new?template=disk_not_recognized.yml) form. Both forms say
what to redact. Nothing is written to the disk: the tools open it read-only.

### 2. Bug reports and feature requests

Use the [issue forms](https://github.com/leonardoHaubrich/legacy-windows-disk-search/issues/new/choose). A request for a new mail client or file system
is welcome; say which program and Windows era, and where it kept its files.

### 3. Code and docs

Small, focused pull requests are easiest to review. For a larger change (a new mail format, a
new file system), open a feature request first so we can agree on the approach.

## Development setup

Python 3.9 or newer. The tools use the standard library only; tests need pytest and pytest-cov.

With `venv`:

```bash
git clone https://github.com/leonardoHaubrich/legacy-windows-disk-search
cd legacy-windows-disk-search
python3 -m venv .venv
.venv/bin/pip install pytest pytest-cov
```

Or with [uv](https://docs.astral.sh/uv/):

```bash
uv venv
uv pip install pytest pytest-cov
```

Optional tools make more tests run instead of skip (`doctor.py` prints the install command for
your OS): poppler (`pdftotext`, `pdftoppm`), tesseract, ntfs-3g (`mkntfs`, `ntfscp`) and libpst
(`readpst`).

```bash
python3 -I skills/legacy-windows-disk-search/scripts/doctor.py --for probe --for mail --for ocr
```

## Tests

```bash
.venv/bin/pytest
.venv/bin/pytest --cov=skills/legacy-windows-disk-search/scripts --cov-report=term-missing
```

- **Coverage must stay above 80%.** CI fails below that (`--cov-fail-under=80`).
- **Plain pytest functions**, no test classes. Arrange, act, assert. Mock external tools and
  devices; test behaviour, not implementation details.
- **Synthetic fixtures only, built by code.** The builders create every test input from
  scratch, so no binary sample from a real disk is ever needed:
  - `tests/builders_disk.py`: MBR and GPT disk images, LDM metadata (PRIVHEAD, TOCBLOCK, VMDB,
    VBLK) with spanned volumes;
  - `tests/builders_ntfs.py`: NTFS volumes, written in pure Python;
  - `tests/builders_mail.py`: EML, mbox, DBX, `.msg` (CFB) and TNEF samples;
  - `tests/builders_pdf.py`: text PDFs and image-only scanned pages.
- Tests that need `mkntfs`/`ntfscp`, poppler or tesseract skip cleanly when the tool is missing.
  CI runs them on Ubuntu, where those tools are installed.
- CI runs on Ubuntu (Python 3.9 and 3.12), macOS and Windows (Python 3.12). Keep Python 3.9
  syntax: `from __future__ import annotations`, no `match`, no `X | Y` outside annotations.

Check the plugin manifest when you touch `.claude-plugin/` or `SKILL.md`:

```bash
claude plugin validate --strict .
```

## Code conventions

The full contract is [docs/DESIGN.md](docs/DESIGN.md). Read it before writing code. In short:

- **Never open a source for writing.** Sources are opened with `os.O_RDONLY` (plus `O_BINARY` on
  Windows). Outputs that would land on the source or on an evidence mount are refused. A change
  that weakens this will not be merged.
- Standard library only for the core. External tools are detected at runtime, and a missing
  tool gives a one-line error with the install command (`lwds/deps.py`).
- Full type hints and short Google-style docstrings. Modules as namespaces: functions and
  dataclasses, classes only for real state.
- CLIs: argparse, `main(argv) -> int`, `--help` with one example, exit 2 for usage errors and 1
  for runtime failures, progress on stderr, data on stdout or `--out`.
- Long jobs are resumable and report progress. Any coverage cap is a flag and is reported,
  never a silent drop.
- English everywhere, short comments (1 to 3 lines), **no emojis** in code, docs, commits or
  issues.

## Adding a new mail format

Say you want to support a mail client that is found today but not converted (IncrediMail,
Outlook Express 4 `.mbx`, Lotus Notes) or a new one. The path a store takes through the tools:

1. **Triage finds it.** `find_files.py`: add the extension to `GROUPS["mail"]` and a rule to
   `MAIL_RULES` (label, extensions, folder pattern for stores without a telling extension), so
   `--group mail` and `--summary` list it.
2. **`mail_tool.py find` names it.** `lwds/mail.py`, `classify()`: return a `Kind` with client,
   era and store kind (and a note). Add the client to `_CLIENT_ORDER`.
3. **`convert` recognizes the file.** `sniff_kind()`: match the magic bytes first and the file
   name only as a fallback for damaged files.
4. **Write the converter.** `convert_<format>(path, outdir) -> ConvertResult` in `lwds/mail.py`,
   writing one `NNNNNN.eml` per message. Recover deleted messages if the format keeps them, and
   count errors instead of stopping. Export it in `__all__`.
5. **Dispatch it** in `mail_tool.py`, `convert_one()`.
6. **Build a synthetic store** in `tests/builders_mail.py`, from the format's documentation,
   with fictitious content. Test discovery, sniffing, conversion, attachments surviving into
   `mail_tool.py attachments`, a deleted message, and a truncated or corrupted file (no crash,
   errors counted).
7. **Document it**: the client table in
   [references/mail-stores.md](skills/legacy-windows-disk-search/references/mail-stores.md),
   the mail table in [SKILL.md](skills/legacy-windows-disk-search/SKILL.md) and the README, and
   `lwds/deps.py` if it needs an external tool.
8. **Be honest in the test status.** A format tested only on synthetic files goes on the
   "never verified with files made by the real program" list until someone reports a real one.

A sample made with the real program is very valuable, but only if you made it yourself, for
this purpose, with fictitious names, `example.com` addresses and no real account. Check it for
your computer name and username (`strings FILE | grep -i yourname`) before sharing it.

## Evals

`evals/` holds three end-to-end cases for an agent with the skill installed. They are kept out
of the skill folder so a solver cannot read the graders.

| Case | Image | What it checks |
| - | - | - |
| `receipt-scan-windows-live-mail` | `basic-ntfs-disk.img` | a scanned receipt attached in Windows Live Mail, found only after OCR |
| `dynamic-disk-outlook-express` | `dynamic-ldm-disk.img` | a signed agreement on a spanned dynamic disk, in Outlook Express DBX mail |
| `email-thread-summary-pt` | `basic-ntfs-disk.img` | a paste-ready summary of a Portuguese e-mail thread, including a deleted message |

Disk images are not committed. Build one with the case's `place-files.sh` (needs `python3`
3.9+ and, for the basic image, `pdftoppm`):

```bash
mkdir -p ~/lwds-evals/receipt
sh evals/receipt-scan-windows-live-mail/place-files.sh ~/lwds-evals/receipt
```

Then start a fresh agent session in that folder (not inside the repository, so the graders stay
out of reach), give it the text of the case's `prompt.md`, and check the session against
`case.yaml` (`expected_outcome`) and each file in `graders/`. When a change touches the method
or a tool used by a case, say in the pull request which cases you ran and how they scored.

## Pull requests

- One topic per pull request. Fill in the template checklist.
- `pytest` passes and coverage stays above 80%.
- New behaviour has tests on synthetic fixtures.
- `SKILL.md`, `references/`, the README and `docs/DESIGN.md` match the change.
- The README test-status section stays true: do not move anything to "tested" without the test
  or field report behind it.
- Add a line under `## [Unreleased]` in [CHANGELOG.md](CHANGELOG.md).

## Releases (maintainers)

1. Bump the version together in `.claude-plugin/plugin.json`, `pyproject.toml` and
   `skills/legacy-windows-disk-search/scripts/lwds/__init__.py`. Installed users get a new
   version only when the `plugin.json` version changes.
2. Move the `[Unreleased]` entries in `CHANGELOG.md` under the new version and date.
3. Tag `vX.Y.Z` and publish a GitHub Release with the changelog entry.
