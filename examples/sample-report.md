> **Sample report, synthetic data.** This is the kind of report the skill asks the agent to
> write ([report template](../skills/legacy-windows-disk-search/references/report-template.md)).
> The disk image is built by [`evals/make_fixtures.py`](../evals/make_fixtures.py) for the
> [receipt-scan-windows-live-mail](../evals/receipt-scan-windows-live-mail/) eval case, and every
> person, company and address in it is fictitious. The counts, hashes and OCR text come from
> running the tools by hand on that image on one macOS machine (Apple Vision OCR); it is not an
> agent transcript. Paths were rewritten to `~/lwds-demo`. Another poppler version can render the
> scanned page differently, so hashes from a build on your machine may differ.

# Search for the laptop repair receipt on basic-ntfs-disk.img

Date of the search: 2026-12-16. Disk: image `~/lwds-demo/basic-ntfs-disk.img`, 18.0 MiB, MBR
partition table, one NTFS volume read (`--volume p1`, 16.0 MiB).
Mapping check: backup boot sector OK for p1.
Image not modified: its sha256 after the search,
`f67479dc52be617350123268df67b7f1453fdb4a39d68c4240069f7297deae63`, equals a fresh build of the
same image.

## Result

Found. The receipt number is **R-58213**: ACME Computer Service, laptop repair paid in full,
total 1,250.00, dated 15/03/2011. It is a one-page scanned PDF (`SCAN0001.PDF`) that Bob Example
e-mailed to Alice Example on 2011-03-16 in Windows Live Mail. The number is not in any mail text;
it appears only after OCR of the scan. A copy is on your computer at
`~/lwds-demo/found/2011-03-16 SCAN0001.PDF`. Next step: attach that copy to the insurance claim;
if the insurer wants the paper original, Bob Example most likely has it (see Leads).

## Findings

| # | What | Delivered copy (your computer) | Original on the disk | Date | sha256 |
| - | - | - | - | - | - |
| 1 | Receipt R-58213, ACME Computer Service, laptop repair, total 1,250.00, 1 page, scanned image | ~/lwds-demo/found/2011-03-16 SCAN0001.PDF | attachment of "scan", Bob Example to Alice Example, 2011-03-16, Windows Live Mail Inbox (full chain below) | 2011-03-15 (receipt), 2011-03-16 (mail) | ec9029c563e4b46ad6c6cfacbb6aacfaad68d7fbe2ed24bb257d3e101dd03183 |

Location of finding 1 on the disk:

```text
basic-ntfs-disk.img > p1 (NTFS) > /Users/alice/AppData/Local/Microsoft/Windows Live Mail/ACME Mail (pop.example.com)/Inbox/{7FF0271A-76F5-30FB-5ACB-F1177B6393EA}.eml (MFT 46) > message 2011-03-16 12:12 UTC, <20110316091200.bob@example.com> > "SCAN0001.PDF" (22,844 bytes)
```

How it was confirmed: page 1 was rendered to PNG with `render_page.py` and read. It shows the
header "ACME COMPUTER SERVICE", "RECEIPT No. R-58213", "Laptop repair - paid in full",
"Total: 1,250.00 Date: 15/03/2011". The OCR text (Apple Vision, en-US) says the same. The copy
was re-read and checked against its sha256 by `copyout.py`; the manifest is
`~/lwds-demo/found/manifest.tsv` and keeps the mail's date as the file's mtime.

What it is not: not the repair quote and not the printer or delivery receipts listed under
Negatives.

## Coverage

| Source | Items | Read | Errors / skipped | Notes |
| - | - | - | - | - |
| File inventory (MFT, live + deleted) | 42 records read: 20 files, 21 folders | all | 0 unreadable, 0 corrupt | 1 deleted record (a mail in Deleted Items) |
| Name search (fuzzy) | all 41 inventory rows | all | | terms: receipt, repair, acme, scan; 2 hits, both rejected |
| Mail stores | 1 client (Windows Live Mail), 3 folders, 11 mails | 11 indexed | 0 errors | Inbox 8, Sent Items 2, Deleted Items 1 (recovered, deleted); `Mail.MSMessageStore` is only an index |
| Mail attachments (all mails) | 11 mails, 2 attachments | 2 unique files | 0 duplicates, 0 skipped (`--min-image-bytes 0`) | both scanned PDFs |
| Document text | 17 files (11 mails, 2 attachments, 2 disk documents in the window, the mail index and account files) | 17 | 0 errors, 0 degraded | window 2010-09-01 to 2011-09-30 (March 2011 plus or minus 6 months) |
| OCR (scans from disk + attachments) | 3 files, 3 pages | all | 0 errors; 0 textless pages under 40 characters | Apple Vision, en-US |

## Negatives (verified)

- R-58213 does not occur in any mail body, header or attachment name, nor in any document's
  text layer: only the OCR of the scan contains it.
- Hits reviewed and rejected: 3 documents.
  - Quote **Q-2011-031**, `/Users/alice/Desktop/Repair quote ACME.rtf`, 2011-02-28: an
    estimate for the same repair, and it says "this is a quote, not a receipt".
  - Receipt **R-31877**, `/Users/alice/Documents/Receipts/2010 printer toner receipt.pdf` and
    the mail "Receipt for the printer" of 2010-11-20: ACME Office Supply, printer toner,
    total 89.90. Another purchase, another year.
  - Delivery note **D-77120**, `SCAN0002.PDF` from Carol Sample, 2011-04-05: ACME Office Supply,
    10 boxes of copy paper. A delivery note, not a receipt, and not the repair.

## Leads for people

- **Bob Example <bob@example.com>** paid the repair and most likely holds the paper original: on
  2011-03-02 ("Laptop repair") he wrote that he would pay it and send the paperwork, and on
  2011-03-16 he sent the scan.
- **ACME Computer Service** may be able to reissue a copy of receipt R-58213 if the insurer
  needs one.

## Not covered

- Volume Shadow Copies and unallocated space (file carving): not searched.
- Text search used the time window above; one document outside it
  (`/Users/alice/Documents/Compras/empilhadeira.txt`, 2012) was covered by the name search only.

## E-mail summary for chat

Times in UTC (the mail index is UTC).

```text
2011-03-02 13:00 - Bob Example <bob@example.com> -> Alice Example <alice@example.com>
Subject: Laptop repair
Bob says the ACME service desk puts the laptop repair at 1,250.00; he will pay it and send the paperwork.

2011-03-16 12:12 - Bob Example <bob@example.com> -> Alice Example <alice@example.com>
Subject: scan
"Here it is." Attached: SCAN0001.PDF, the scanned receipt R-58213.
```

Left out: 9 other mails in the store (a newsletter, the 2010 toner receipt, the delivery note
and six 2012 mails about forklifts) because they are not about this repair.
