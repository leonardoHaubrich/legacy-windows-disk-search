"""Tests for textscan.py."""
from __future__ import annotations

import io
from collections import Counter
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import textscan
from lwds import tsv
from test_textextract import make_docx, make_eml, make_pdf, make_scan_pdf

HAS_PDFTOTEXT = shutil.which("pdftotext") is not None


@pytest.fixture
def corpus(tmp_path: Path) -> Path:
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "lease.docx").write_bytes(make_docx("Lease agreement for ACME"))
    (docs / "note.txt").write_text("nothing relevant here")
    (docs / "Inbox.eml").write_bytes(make_eml(make_docx("Inspection report attached"), "report.docx"))
    (docs / "scan.jpg").write_bytes(b"\xff\xd8\xff")
    (docs / "Outlook.pst").write_bytes(b"!BDN")
    (docs / "image-only.pdf").write_bytes(make_pdf([""]))
    (docs / "text.pdf").write_bytes(make_pdf(["Inspection one", "Second page mentions the lease again " * 3]))
    listing = tmp_path / "list.txt"
    listing.write_text("# header comment\n\n" + "\n".join(str(p) for p in sorted(docs.iterdir())) + "\n")
    return tmp_path


def hits_of(path: Path) -> list:
    with open(path, encoding="utf-8") as handle:
        return list(tsv.read_rows(handle))


def test_scan_finds_hits_in_docx_eml_and_pdf_pages(corpus, capsys):
    out = corpus / "hits.tsv"
    status = corpus / "status.tsv"
    argv = ["--list", str(corpus / "list.txt"), "-t", "lease,inspection", "--workers", "1",
            "--out", str(out), "--status", str(status), "--progress", "0"]
    assert textscan.main(argv) == 0
    assert out.read_text().startswith("#path\tpage\tmatch\tcontext\n")
    rows = hits_of(out)
    by_file = {(Path(r[0]).name, r[1], r[2]) for r in rows}
    assert ("lease.docx", "", "lease") in by_file
    assert ("Inbox.eml", "", "inspection") in by_file
    if HAS_PDFTOTEXT:
        assert ("text.pdf", "1", "inspection") in by_file and ("text.pdf", "2", "lease") in by_file
        assert sum(1 for r in rows if Path(r[0]).name == "text.pdf" and r[2] == "lease") >= 2
    err = capsys.readouterr().err
    assert "files scanned" in err and "degraded" in err and "readpst" in status.read_text()
    status_rows = hits_of(status)
    assert any(r[1] == "image" for r in status_rows)


def test_scan_resumes_with_done_file(corpus, capsys):
    out, done = corpus / "hits.tsv", corpus / "done.txt"
    argv = ["--list", str(corpus / "list.txt"), "-t", "lease", "--workers", "1", "--out", str(out),
            "--done", str(done), "--progress", "0"]
    assert textscan.main(argv) == 0
    first = out.read_text()
    assert done.read_text().splitlines()[0] == "#lwds-done\tterms=lease fuzzy=0 all=0"
    assert len(done.read_text().splitlines()) == 8
    assert textscan.main(argv) == 0
    assert out.read_text() == first  # nothing rescanned, header not repeated
    err = capsys.readouterr().err
    assert "0 files scanned" in err and "7 paths skipped (already in --done)" in err


def test_done_file_is_tied_to_the_terms(corpus, capsys):
    done = corpus / "done.txt"
    base = ["--list", str(corpus / "list.txt"), "--workers", "1", "--out", str(corpus / "h.tsv"),
            "--done", str(done), "--progress", "0"]
    assert textscan.main(base + ["-t", "lease"]) == 0
    assert textscan.main(base + ["-t", "number"]) == 2
    assert "written for 'terms=lease" in capsys.readouterr().err
    legacy = corpus / "legacy-done.txt"  # files from older versions have no signature line
    legacy.write_text(str(corpus / "docs" / "note.txt") + "\n")
    assert textscan.load_done(str(legacy), "terms=x fuzzy=0 all=0") == {str(corpus / "docs" / "note.txt")}


def test_scan_require_all_terms(corpus, capsys):
    out = corpus / "hits.tsv"
    argv = ["--list", str(corpus / "list.txt"), "-t", "lease", "-t", "acme", "--all", "--workers", "1",
            "--out", str(out), "--progress", "0"]
    assert textscan.main(argv) == 0
    assert {Path(r[0]).name for r in hits_of(out)} == {"lease.docx"}


def test_scan_parallel_workers(corpus):
    out = io.StringIO()
    args = textscan.build_parser().parse_args(["-t", "lease", "--workers", "2", "--progress", "0"])
    paths = [str(corpus / "docs" / n) for n in ("lease.docx", "note.txt")] * 5
    stats = textscan.scan(args, paths, out, None, None, err=io.StringIO())
    assert stats["files"] == 10 and stats["files_hit"] == 5


@pytest.mark.skipif(not HAS_PDFTOTEXT, reason="pdftotext not installed")
def test_needs_ocr_lists_images_and_textless_pdfs(corpus, capsys):
    done = corpus / "done-ocr.txt"
    argv = ["--list", str(corpus / "list.txt"), "--needs-ocr", "--min-words", "3", "--workers", "1",
            "--done", str(done), "--progress", "0"]
    assert textscan.main(argv) == 0
    names = {Path(p).name for p in capsys.readouterr().out.splitlines()}
    assert names == {"scan.jpg", "image-only.pdf"}
    out = corpus / "ocr.txt"
    argv = ["--list", str(corpus / "list.txt"), "--needs-ocr", "--min-words", "1000", "--workers", "1",
            "--out", str(out), "--progress", "0"]
    assert textscan.main(argv) == 0
    assert "text.pdf" in out.read_text()


def test_needs_ocr_unit(tmp_path):
    tif, doc = tmp_path / "a.TIF", tmp_path / "a.doc"
    tif.write_bytes(b"II*\x00")
    doc.write_bytes(b"x")
    assert textscan.needs_ocr(str(tif), 30, 5) == (str(tif), True, "image")
    assert textscan.needs_ocr(str(doc), 30, 5)[1] is False
    assert textscan.needs_ocr(str(tmp_path / "missing.pdf"), 30, 5)[1] is None


@pytest.mark.skipif(not HAS_PDFTOTEXT, reason="pdftotext not installed")
def test_needs_ocr_per_page_and_errors(tmp_path, capsys):
    mixed = tmp_path / "mixed.pdf"
    mixed.write_bytes(make_pdf(["words " * 40] + [""] * 9))
    text = tmp_path / "text.pdf"
    text.write_bytes(make_pdf(["words " * 40, "Signature page"]))
    listing = tmp_path / "list.txt"
    listing.write_text(f"{mixed}\n{text}\n{tmp_path / 'missing.pdf'}\n")
    argv = ["--list", str(listing), "--needs-ocr", "--min-words", "10", "--workers", "1", "--progress", "0"]
    assert textscan.main(argv) == 0
    captured = capsys.readouterr()
    assert captured.out.splitlines() == [tsv.escape(mixed)]  # a list line, escaped like any TSV field
    assert "cannot classify" in captured.err and "missing.pdf" in captured.err and "errors 1" in captured.err
    assert "pages under 1 words: 2,3,4" in textscan.needs_ocr(str(mixed), 10, 5)[2]


def test_needs_ocr_naive_scan_ignores_image_noise(tmp_path, monkeypatch):
    monkeypatch.setattr(textscan.textextract.deps, "which", lambda tool: None)
    scan_pdf = tmp_path / "scan.pdf"
    scan_pdf.write_bytes(make_scan_pdf())
    assert textscan.needs_ocr(str(scan_pdf), 30, 5)[1] is True


def test_find_hits_limits_and_folds():
    terms = textscan._terms(("acao",), False)
    hits, totals = textscan.find_hits("AÇÃO one, ação two, acao three, acao four", terms, 2, 5)
    assert len(hits) == 2 and hits[0][0] == "" and "acao" in hits[0][2] and totals["acao"] == 4


def test_find_hits_prefix_terms_and_all():
    terms = textscan._terms(("contract", "contract renewal"), False)
    hits, totals = textscan.find_hits("The contract renewal was signed", terms, 3, 10, require_all=True)
    assert {h[1] for h in hits} == {"contract", "contract renewal"}


def test_find_hits_huge_text_is_windowed(monkeypatch):
    monkeypatch.setattr(textscan.textnorm.prepared_windows, "__defaults__", (1000, 50))
    text = " ".join(f"w{i} lease" for i in range(3000))
    hits, totals = textscan.find_hits(text, textscan._terms(("lease", "w2999 lease"), False), 3, 10)
    assert totals == {"lease": 3000, "w2999 lease": 1} and len(hits) == 4


def make_mbox(count: int) -> bytes:
    return b"".join(b"From - Mon Jan 05 10:00:00 2004\nSubject: m%d\n\nthe lease %d\nlease again\n\n" % (i, i)
                    for i in range(count))


def test_mbox_hits_numbered_per_message_and_hidden_hits_reported(tmp_path, capsys):
    store = tmp_path / "Inbox.mbx"
    store.write_bytes(make_mbox(50))
    status = tmp_path / "status.tsv"
    monkey_in = tmp_path / "list.txt"
    monkey_in.write_text(f"{store}\n")
    argv = ["--list", str(monkey_in), "-t", "lease", "--workers", "1", "--max-per-term", "1",
            "--status", str(status), "--progress", "0"]
    assert textscan.main(argv) == 0
    captured = capsys.readouterr()
    rows = list(tsv.read_rows(io.StringIO(captured.out)))
    assert [r[1] for r in rows] == [str(n) for n in range(1, 51)]
    assert "the lease 7" in rows[7][3] and "lease 8" not in rows[7][3]
    assert "50 more hits not shown in 1 files (raise --max-per-term" in captured.err
    assert f"    50 more  {store}" in captured.err
    assert "50 more hits not shown" in status.read_text()


def test_report_lists_capped_files_and_full_notes():
    err = io.StringIO()
    stats = Counter({"files": 12, "hidden": 24, "files_capped": 12})
    capped = Counter({f"/w/f{i:02d}.txt": i + 1 for i in range(12)})
    note = "Outlook Express DBX scanned as raw strings; mail_tool.py convert recovers whole messages"
    textscan._report(stats, Counter({note: 1}), err, capped)
    text = err.getvalue()
    assert "      12 more  /w/f11.txt" in text and "/w/f00.txt" not in text
    assert "... 2 more files (see --status)" in text
    assert note in text


def test_progress_ticks(monkeypatch):
    ticks = iter(range(1000))  # a clock that always advances (Windows monotonic has 15 ms steps)
    monkeypatch.setattr(textscan.time, "monotonic", lambda: float(next(ticks)))
    err = io.StringIO()
    progress = textscan.Progress(1e-9, err)
    progress.tick(lambda: "working")
    assert "textscan: working" in err.getvalue()


def test_usage_errors(corpus, capsys):
    with pytest.raises(SystemExit) as exc:
        textscan.main(["--list", str(corpus / "list.txt")])
    assert exc.value.code == 2
    assert textscan.main(["--list", str(corpus / "list.txt"), "-t", "re:(bad", "--workers", "1"]) == 2


def test_stdin_list_and_escaped_paths(tmp_path, monkeypatch, capsys):
    weird = tmp_path / ("tab here.txt" if os.name == "nt" else "tab\there.txt")  # no tabs on Windows
    weird.write_text("keyword inside")
    monkeypatch.setattr(sys, "stdin", io.StringIO(tsv.escape(str(weird)) + "\n"))
    assert textscan.main(["-t", "keyword", "--workers", "1", "--progress", "0"]) == 0
    rows = list(tsv.read_rows(io.StringIO(capsys.readouterr().out)))
    assert rows[0][0] == str(weird)


def test_help_runs_isolated():
    script = os.path.join(os.path.dirname(textscan.__file__), "textscan.py")
    proc = subprocess.run([sys.executable, "-I", script, "--help"], capture_output=True, text=True, check=False)
    assert proc.returncode == 0 and "--needs-ocr" in proc.stdout


def test_cli_isolated_parallel_run(corpus):
    script = os.path.join(os.path.dirname(textscan.__file__), "textscan.py")
    proc = subprocess.run([sys.executable, "-I", script, "--list", str(corpus / "list.txt"), "-t", "acme",
                           "--workers", "2"], capture_output=True, text=True, check=False)
    assert proc.returncode == 0 and "lease.docx" in proc.stdout


def test_list_keeps_existing_windows_style_paths(tmp_path, capsys):
    if os.name == "nt":
        odd = tmp_path / "new" / "table.txt"  # a real Windows path, written raw in the list
        odd.parent.mkdir()
    else:
        odd = tmp_path / "E:\\work\\new\\table.txt"  # a POSIX file name with backslashes stands in for it
    odd.write_text("keyword inside")
    listing = tmp_path / "list.txt"
    listing.write_text(str(odd) + "\n")
    assert textscan.main(["--list", str(listing), "-t", "keyword", "--workers", "1", "--progress", "0"]) == 0
    rows = list(tsv.read_rows(io.StringIO(capsys.readouterr().out)))
    assert rows[0][0] == str(odd)


def test_missing_list_is_a_clean_error(tmp_path, capsys):
    assert textscan.main(["--list", str(tmp_path / "nope.txt"), "-t", "x"]) == 2
    assert "cannot read --list" in capsys.readouterr().err


def test_unencodable_output_does_not_abort(tmp_path):
    rtf = tmp_path / "s.rtf"
    rtf.write_bytes(b"{\\rtf1\\ansi lease \\u-10179?\\u-8704? x \\u-10179?y}".replace(b"\\\\", b"\\"))
    odd = tmp_path / "caf\u00e9 \u0142 lease.txt"
    odd.write_text("lease here")
    listing = tmp_path / "list.txt"
    listing.write_text(f"{rtf}\n{odd}\n", encoding="utf-8")
    script = os.path.join(os.path.dirname(textscan.__file__), "textscan.py")
    env = dict(os.environ, PYTHONIOENCODING="cp1252")
    proc = subprocess.run([sys.executable, script, "--list", str(listing), "-t", "lease", "--workers", "1"],
                          capture_output=True, env=env, check=False)
    assert proc.returncode == 0, proc.stderr
    out = proc.stdout.decode("utf-8")
    assert "\U0001F600" in out and "\u0142 lease.txt" in out


def test_needs_ocr_warns_without_pdftotext(monkeypatch):
    monkeypatch.setattr(textscan.deps, "which", lambda tool: None)
    args = textscan.build_parser().parse_args(["--needs-ocr", "--workers", "1", "--progress", "0"])
    err = io.StringIO()
    textscan.classify(args, [], io.StringIO(), None, err=err)
    assert "naive scan" in err.getvalue()
