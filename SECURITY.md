# Security policy

This tool reads raw disk devices and parses binary formats taken from unknown old disks (NTFS,
LDM, DBX, PST, `.msg`, mbox, PDF). People run it on disks that hold family and business mail,
sometimes after granting read access to a device with `sudo chmod o+r`. A bug here can damage
evidence or expose personal data, so security reports are welcome and treated as a priority.

## Reporting a vulnerability

Report privately. There is no e-mail address for reports.

1. Open a
   [private contact request](https://github.com/leonardoHaubrich/legacy-windows-disk-search/issues/new?template=contact_request.yml)
   **with no details**. The issue is public, so it only asks for a private channel; the
   maintainer replies there with a private way to send the report.
2. If the repository's **Security** tab shows a **Report a vulnerability** button, you can use
   it instead: it opens a private advisory between you and the maintainers. The button appears
   only when GitHub's private vulnerability reporting is turned on for this repository.

Either way, describe the problem, the affected tool and command, and how to reproduce it only in
the private channel. The report stays private until a fix is published.

**Never post evidence data in a public issue**, in a security report or anywhere else: no disk
images, MFT dumps, mail stores, `inventory.tsv`, `mail-index.tsv`, extracted files or
screenshots of file listings. Reproduce the problem with a synthetic file instead. The test
builders in [`tests/`](tests/) (`builders_disk.py`, `builders_ntfs.py`, `builders_mail.py`,
`builders_pdf.py`) and [`evals/make_fixtures.py`](evals/make_fixtures.py) make crafted disks,
mail stores and PDFs from scratch. A builder snippet that triggers the bug is the best report.

## Supported versions

Only the latest release, and `main` until the first release, get fixes. This is a small project
with one maintainer: there is no fixed response time, but security reports are read first.

| Version | Supported |
| - | - |
| 0.1.x and `main` | yes |

## Scope

In scope, roughly in order of severity:

| Severity | What |
| - | - |
| Critical | **Any write to the source device or image.** The disk is evidence. A code path that opens a source for writing, truncates it, mounts it read-write or changes its metadata is the worst bug this project can have. |
| Critical | **Bypass of an output guard**, so that output lands on the evidence: `ntfs_tool.py` refusing the source and any disk device as output, and `copyout.py`, `render_page.py` and `inventory_walk.py` refusing folders on the evidence mount. |
| High | **Path traversal during extraction.** A crafted NTFS file name (`ntfs_tool.py extract`) or mail attachment name (`mail_tool.py attachments`, `convert`) that writes outside the chosen output folder. |
| High | **Privacy leaks** of disk or mail content into places the user did not ask for: logs, temp files outside the work folder, or files left readable by other users. |
| Medium | **Parser crashes, hangs or resource exhaustion** (memory, disk, CPU) on crafted DBX, LDM, MFT, PST or `.msg` input, beyond what the input size explains. |
| Medium | **Command injection** through file names passed to external tools (`readpst`, `pdftotext`, `pdftoppm`, `tesseract`, `swiftc`). |

Out of scope:

- What the AI agent does with the content it reads. The agent reads search hits, decoded mail,
  OCR text and page images to do its job, so that content goes to the model provider of the
  agent you run. That is how the skill works, not a vulnerability. See the Safety and privacy
  section of the [README](README.md).
- Damage from commands the user runs by hand outside the tools (for example `chkdsk`, `fsck`,
  `ntfsfix`, Windows "Import Foreign Disks"). The skill tells users never to run them.
- Bugs in the optional external tools themselves (libpst, poppler, tesseract, ntfs-3g, macFUSE).
  Report those upstream.
- BitLocker and EFS: the tools do not decrypt, by design.

## After a report

1. The maintainer confirms the report and asks questions in the private channel.
2. A fix is written with a test on a synthetic fixture, so the bug cannot come back silently.
3. The fix is released, an advisory is published, and the reporter is credited unless they
   ask not to be.
