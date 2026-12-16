# Report template

Write the report in the user's language, as `$W/report.md`, and give the user its path. Keep
the case notes (`$W/notes.md`) as the working log; the report is what they keep. If you cannot
write files there (a harness that refuses writes), put the same report in your final message:
the delivered copy and its manifest are the outputs that must exist.

## Contents

- [Template](#template)
- [Locations inside containers](#locations-inside-containers)
- [E-mail summary for chat](#e-mail-summary-for-chat)
- [Rules](#rules)

## Template

```markdown
# Search for <document> on <disk description>

Date of the search: YYYY-MM-DD. Disk: <model/size>, <partition table>, <volumes read>.
Mapping check: <backup boot sector OK for each volume read>.

## Result

<One paragraph: found or not found, and the single most useful next step.>

## Findings

| # | What | Delivered copy (your computer) | Original on the disk | Date | sha256 |
| - | - | - | - | - | - |
| 1 | Signed agreement, 2 pages, signatures on p. 2 | /Users/alice/Desktop/found-CASE/2006-09-25 Maintenance agreement signed.pdf | attachment of "Signed agreement", Bob Example to Alice Example, 2006-09-25, Inbox.dbx | 2006-09-25 | 6f7870a1... |

For each finding: how it was confirmed (page rendered and read), and what it is not
(for example "draft, not signed").

## Coverage

(Example numbers; use the counts from your own runs.)

| Source | Items | Read | Errors / skipped | Notes |
| - | - | - | - | - |
| File inventory (MFT, live + deleted) | 1,204,567 records | all | 0 unreadable | |
| Name search (fuzzy) | all files | all | | terms: ... |
| Mail stores | 3 stores, 21,430 mails | 21,430 indexed | 0 errors | Windows Live Mail, Outlook Express |
| Mail attachments in window (+-6 months) | 1,950 mails | 1,212 unique files | 85 small images skipped | |
| Document text | 2,410 files | 2,410 | 2 degraded (listed) | |
| OCR (scans from disk + attachments) | 415 files, 3,980 pages | all | 0 errors; 7 textless pages viewed | Vision pt-BR |

## Negatives (verified)

- <Terms> do not occur in <sources>, with the coverage above.
- Hits reviewed and rejected: <n>, with reasons (other property, customs inspection, ...).

## Leads for people

- <Who likely holds the paper original, from which message (date, sender, subject)>.
- <Other places: office archive, the other party, the lawyer, a scanner's memory, ...>.

## Not covered

- <Volume Shadow Copies, unallocated space, encrypted volumes, PST not converted, ...>.
```

## Locations inside containers

A finding inside a container (an attachment in a DBX, PST or mbox, a file in a zip) gets its
location as layers, outermost first, one `>` per layer, and only the layers that exist:

```text
image or device > partition > volume > path on the volume (MFT record) > store > message (date, Message-ID) > attachment
```

```text
/dev/rdisk4 > LDM data partition > ldm:Volume2 > /Documents and Settings/carol/Local Settings/Application Data/Identities/{GUID}/Microsoft/Outlook Express/Sent Items.dbx (MFT 4127) > message 2004-05-10 09:12 UTC, <a1b2c3@example.com> > "lease-2004.pdf"
```

- The MFT record number is the inventory's `ref` column; the message date and Message-ID come from
  `mail_tool.py show`.
- A deleted record or a recovered DBX fragment says so in its layer: `(MFT 4127, deleted)`,
  `fragments/000003.eml (recovered, deleted)`.
- Put the full chain in the findings table's "Original on the disk" column, or under the table
  when it is long.

## E-mail summary for chat

When the user wants the relevant e-mails summarized "to paste in chat", give a plain list in
date order, one block per message, full names and addresses, no tables (chat apps break them):

```text
2012-05-03 08:40 - Dave Sample <dave.sample@example.com> -> Alice Example <alice@example.com>; cc Bob Example <bob@example.com>
Subject: Compra da empilhadeira nova
Supplier offers the ACME E-25 electric forklift for R$ 98.000,00, delivery in 30 days.

2012-05-04 14:05 - Alice Example <alice@example.com> -> Carol Sample <carol.sample@example.com>
Subject: Fwd: Compra da empilhadeira nova
Alice forwards the proposal to Carol (finance) for review.
```

- Say which time zone you use (the index is UTC; convert to the user's zone and say so).
- Include Sent Items and recovered (deleted) messages; mark recovered ones "(recovered, deleted)".
- One line of content: what the message says or asks, and what was attached.
- Leave out unrelated messages that only share a word (say how many you left out and why).

## Rules

- Paths the user should open are paths on **their** machine, in full. The disk path is provenance.
- Every finding has a hash from the copy manifest and a note of how it was confirmed visually.
- Numbers come from the tools' outputs (summary lines, `--status`, OCR rows), not estimates.
- A negative names its coverage. "Not found" alone is not a result.
