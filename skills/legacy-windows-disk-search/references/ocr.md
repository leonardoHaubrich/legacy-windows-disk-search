# OCR of scans

## Contents

- [What needs OCR](#what-needs-ocr)
- [Backends and languages](#backends-and-languages)
- [Running a job](#running-a-job)
- [Speed](#speed)
- [Resume and errors](#resume-and-errors)
- [Watching hits live](#watching-hits-live)
- [Textless pages](#textless-pages)
- [Looking at pages](#looking-at-pages)

## What needs OCR

- Images: jpg, png, tif (multipage too), bmp, gif.
- PDFs without a text layer (scanner output), and PDFs with a scanned page inside a text PDF.
  `textscan.py --needs-ocr` lists images and PDFs with fewer than `--min-words` words (default 30)
  or with any page under `--min-page-words` words (default 1, a page with no word). Blank pages
  also count, so some text PDFs are listed. Per-page counts need pdftotext (poppler).
- Scans that came by e-mail: the attachment map of `mail_tool.py attachments` goes straight in.

```bash
python3 -I scripts/textscan.py --list $W/copied.txt --needs-ocr > $W/to-ocr.txt
```

## Backends and languages

| `--backend` | Engine | Notes |
| - | - | - |
| `auto` (default) | Vision on macOS when `swiftc` works, else tesseract | a Vision compile failure warns and falls back |
| `vision` | Apple Vision, accurate level, no language correction | compiled once from `ocr_vision.swift` into `~/.cache/lwds/` (`LWDS_CACHE_DIR` overrides); needs the Command Line Tools |
| `tesseract` | `pdftoppm -r DPI -gray` per page, then `tesseract --psm 1` | needs poppler and the language packs |

- `--lang` takes BCP-47 tags, comma separated: `pt-BR,en-US`. **The default is `en-US`: pass the
  documents' language.** Tesseract maps them to its codes (`por`, `eng`); with
  `--backend tesseract` raw codes such as `frk` or `script/Latin` work too. Missing tesseract
  packs are reported and dropped (`brew install tesseract-lang`, `sudo apt install tesseract-ocr-por`).
- Vision falls back to the main regional variant it supports (`pt-PT` to `pt-BR`).
- Upside-down scans (tesseract): pages with mean word confidence under `--min-conf` (default 60,
  `0` = off) are read again turned 180 degrees; the second reading is kept only when clearly
  better. Image files rely on tesseract's orientation detection, which needs several lines of text.
- EXIF orientation of photos is not applied; a sideways phone photo may read poorly.

## Running a job

```bash
python3 -I scripts/ocr.py --list $W/to-ocr.txt --lang pt-BR,en-US --out $W/ocr.tsv; touch $W/ocr.done
python3 -I scripts/ocr.py --list $W/atts-map.tsv --base $W/atts --lang pt-BR,en-US --out $W/atts-ocr.tsv
find $W/scans -name '*.pdf' | python3 -I scripts/ocr.py --lang pt-BR --out $W/ocr.tsv --max-pages 40
```

- Inputs: positional paths, `--list FILE` (one path per line, or a TSV from another tool: the path
  column is taken from the header, `dest` then `file` then `path`; `--column` overrides), or stdin.
- `--base DIR` joins relative paths (the attachment map stores bare file names).
- Output: `#path page chars text`, rows of one file written together, followed by
  `#done<TAB>path<TAB>pages`. Text keeps line breaks as `\n`. The `#done` lines sit between data
  rows: drop them before `cut`, `awk` or `sort` (`LC_ALL=C grep -v '^#' $W/ocr.tsv`); `hits.py`
  skips them itself.
- Defaults: `--dpi 200`, `--workers` CPU count // 2, `--psm 1`, `--timeout 600` seconds per
  tool call (and per page of inactivity for Vision), progress every 15 s.
- `--max-pages N` caps pages per file. Capped files are reported, and they count as done.
- To OCR only a time window of mail scans, filter the map on its `mail_date` column first.
  `mail_date` carries a time, so compare its first 10 characters (the last day stays in):
  `LC_ALL=C awk -F'\t' '/^#/ || (substr($4,1,10) >= "2008-07-01" && substr($4,1,10) <= "2010-01-31")' $W/atts-map.tsv > $W/atts-window.tsv`

## Speed

| Setting | Pages per minute |
| - | - |
| Vision, real scans (pt-BR, 4 workers, several thousand pages) | about 90 on dense pages, faster on simple pages |
| Vision, synthetic one-line pages, 2 workers, Apple silicon | about 1200 |
| tesseract, synthetic one-line pages, 2 workers, Apple silicon | about 600 |

Plan with the real-scan figure. A few thousand pages is an hours-long job: run it in the
background, copy the inputs off the USB disk first, and keep one OCR job at a time.

## Resume and errors

- Rerun with the same `--out` to resume (Ctrl-C exits 130 and prints how to resume). Only files
  with their `#done` line count as done; a torn tail from a killed run is cut and redone.
- Error rows have text `ERROR: ...` and `chars` 0. Page 0 means the whole file failed (not found,
  timeout, worker crash, unsupported type); page N means only that page failed.
- Files that failed as a whole are redone on the next run. `--retry-errors` also redoes files
  with page errors.
- Paths are kept as given. Resume needs the same spelling of the paths.
- An empty list (or every file already done) exits 0; a missing `--out` is created with only
  the header.
- Exit 1 when every listed input is missing (nothing written), when `--out` is not an OCR output (left
  untouched), on a write failure, or when every row is an error.

## Watching hits live

```bash
python3 -I scripts/hits.py $W/ocr.tsv -t "vistoria,termo de vistoria" --follow --sentinel $W/ocr.done --interval 60
python3 -I scripts/hits.py $W/ocr.tsv -t "re:v[il1|][s5]t[o0]r[il1|]a" --tsv > $W/ocr-hits.tsv
```

- `hits.py` is fuzzy by default on OCR output (`--exact` turns it off). Hits print per file
  as `p<page> [term] context`.
- `--follow` reads complete lines every `--interval` seconds and stops after a final read once
  the `--sentinel` file exists (or after `--timeout`). Create the sentinel when the OCR ends.
- Report to the user as you go: pages done, hits so far, errors.

## Textless pages

```bash
python3 -I scripts/hits.py $W/ocr.tsv --textless 40
```

Lists pages with fewer than 40 characters, then the error rows. These are blank backs, photos,
banners, or pages OCR could not read (handwriting, very faint scans). Look at each one before
declaring a negative.

## Looking at pages

```bash
python3 -I scripts/render_page.py $W/atts/0123456789abcdef.pdf --page 2 --max-width 1600 --out $W/p2.png
```

- Uses pdftoppm (default `--dpi 150`). On macOS without poppler it falls back to `sips`, then
  `qlmanage`, which can render page 1 only (other pages fail with the install hint).
- PNG input is copied; other images need `sips` (macOS) or open the image file directly.
- Output must not land on the evidence disk (`--allow-same-volume` for work disks only).
- Then open the PNG (Read tool) and check the content, signatures, dates and page count.
