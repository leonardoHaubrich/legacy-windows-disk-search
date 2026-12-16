"""Tests for ocr.py and ocr_vision.swift (end-to-end where tesseract / swiftc exist)."""
from __future__ import annotations

import io
import os
import platform
import shutil
import subprocess
import sys
from typing import List, Optional

import pytest

import builders_pdf as bp
import ocr
from lwds import tsv

HAS_POPPLER = bool(shutil.which("pdftoppm"))
HAS_TESSERACT = bool(shutil.which("tesseract")) and HAS_POPPLER
HAS_VISION = platform.system() == "Darwin" and bool(shutil.which("swiftc")) and HAS_POPPLER
PAGES = [["INVOICE 4711 ACME", "Alice Example"], ["Second page 2026"]]


def read_out(path: str) -> List[List[str]]:
    """Read OCR rows from an output TSV."""
    with open(path, encoding="utf-8") as fh:
        return list(tsv.read_rows(fh))


class FakeBackend:
    """Backend stand-in returning canned pages per path."""

    name = "fake"
    on_page = None

    def __init__(self, pages: int = 2) -> None:
        self.pages = pages
        self.seen: List[str] = []
        self.closed = False

    def check_langs(self) -> List[str]:
        return ["fake warning"]

    def ocr(self, path: str) -> ocr.FileResult:
        self.seen.append(path)
        result = ocr.FileResult(path, total_pages=self.pages + 1, on_page=self.on_page)
        for num in range(1, self.pages + 1):
            result.add(num, f"text {num}\tof {os.path.basename(path)}")
        return result

    def close(self) -> None:
        self.closed = True


@pytest.fixture(scope="module")
def scans(tmp_path_factory: pytest.TempPathFactory) -> dict:
    """Image-only PDF, PNG and two-page TIFF holding the PAGES text as pixels."""
    if not HAS_POPPLER:
        pytest.skip("pdftoppm not installed")
    root = tmp_path_factory.mktemp("scans")
    text = bp.text_pdf(str(root / "text.pdf"), PAGES)
    grays = [bp.render_gray(text, page, 150) for page in (1, 2)]
    three = bp.text_pdf(str(root / "three.pdf"), [PAGES[0] + ["signed the contract in March"]], 16)
    return {
        "pdf": bp.image_pdf(str(root / "scan.pdf"), grays, 150),
        "rotated": bp.image_pdf(str(root / "rotated.pdf"), [bp.rotate_ccw(grays[0])], 150, rotate=90),
        "png": bp.write_png(str(root / "scan.png"), grays[0]),
        "tif": bp.write_tiff(str(root / "scan.tif"), grays, 150),
        "down_png": bp.write_png(str(root / "down.png"), bp.rotate_180(bp.render_gray(three, 1, 150))),
        "down_pdf": bp.image_pdf(str(root / "down.pdf"), [bp.rotate_180(grays[0])], 150),
        "root": root,
    }


@pytest.fixture(scope="module")
def vision_cache(tmp_path_factory: pytest.TempPathFactory) -> str:
    """Compile the Vision worker once per test module into a temp cache."""
    if not HAS_VISION:
        pytest.skip("Vision backend needs macOS with swiftc")
    cache = str(tmp_path_factory.mktemp("cache"))
    ocr.vision_binary(cache=cache)
    return cache


# ---------------------------------------------------------------- languages

@pytest.mark.parametrize("spec,tess,vision", [
    ("pt-BR,en-US", "por+eng", ["pt-BR", "en-US"]),
    ("pt", "por", ["pt-BR"]),
    ("en-GB, en-US", "eng", ["en-GB", "en-US"]),
    ("por,eng", "por+eng", ["pt-BR", "en-US"]),
    ("zh-Hant,zh_CN", "chi_tra+chi_sim", ["zh-Hant", "zh-Hans"]),
    ("de-DE,fr", "deu+fra", ["de-DE", "fr-FR"]),
])
def test_lang_mapping(spec: str, tess: str, vision: List[str]) -> None:
    langs = ocr.parse_langs(spec)
    assert ocr.tesseract_langs(langs) == tess
    assert ocr.vision_langs(langs) == vision


@pytest.mark.parametrize("spec", ["", " , ", "klingon", "xx-YY"])
def test_lang_mapping_rejects_unknown(spec: str) -> None:
    with pytest.raises(ValueError):
        ocr.vision_langs(ocr.parse_langs(spec))


def test_main_bad_lang_is_usage_error(capsys: pytest.CaptureFixture) -> None:
    assert ocr.main(["--lang", "xx", "a.pdf"]) == 2
    assert "unknown language" in capsys.readouterr().err


def test_main_bad_numbers_are_usage_error() -> None:
    assert ocr.main(["--workers", "0", "a.pdf"]) == 2


# ---------------------------------------------------------------- inputs and resume

def test_read_inputs_uses_header_column_and_list_dir(tmp_path) -> None:
    (tmp_path / "0123abcd.png").write_bytes(b"x")
    attachment_map = ["#file\tsha256\tbytes\tmail_date\tsubject\toriginal_name\tmail_path\n",
                      "0123abcd.png\tff\t1\t2009-01-02\tScan\tscan.png\t/mail/a.eml\n",
                      "0123abcd.png\tff\t1\t2009-01-03\tFwd\tscan.png\t/mail/b.eml\n"]
    assert ocr.read_inputs(attachment_map, list_dir=str(tmp_path)) == [str(tmp_path / "0123abcd.png")]
    assert ocr.read_inputs(attachment_map, base="/atts") == [os.path.join("/atts", "0123abcd.png")]
    assert ocr.read_inputs(attachment_map) == ["0123abcd.png"]
    hits = ["#path\tpage\tmatch\tcontext\n", "/w/a.pdf\t3\tacme\tthe ACME deal\n"]
    assert ocr.read_inputs(hits) == ["/w/a.pdf"]
    manifest = ["#sha256\tsize\tmtime_utc\tsource\tdest\n", "ff\t1\t\t/src/a.pdf\t/w/a.pdf\n"]
    assert ocr.read_inputs(manifest) == ["/w/a.pdf"]
    assert ocr.read_inputs(manifest, column="source") == ["/src/a.pdf"]
    assert ocr.read_inputs(["x\t/w/b.pdf\n"], column="1") == ["x"]
    with pytest.raises(ValueError, match="not in list header"):
        ocr.read_inputs(manifest, column="nope")


def test_main_list_with_bad_column_is_usage_error(tmp_path, capsys) -> None:
    listing = tmp_path / "l.tsv"
    listing.write_text("#a\tb\nx\ty\nshort\n", "utf-8")
    assert ocr.main(["--list", str(listing), "--column", "path"]) == 2
    assert ocr.main(["--list", str(listing), "--column", "0"]) == 2
    assert "counts from 1" in capsys.readouterr().err
    assert ocr.main(["--list", str(listing), "--column", "9"]) == 2
    assert "list line 2 has 2 fields, path column is 9" in capsys.readouterr().err
    assert ocr.main(["--list", str(listing), "--column", "2"]) == 2
    assert "list line 3 has 1 fields" in capsys.readouterr().err


def test_read_inputs_ignores_done_lines_of_an_ocr_output() -> None:
    lines = ["#path\tpage\tchars\ttext\n", "/w/a.pdf\t1\t1\tx\n", "#done\t/w/a.pdf\t1\n",
             "/w/b.pdf\t1\t1\ty\n", "#done\t/w/b.pdf\t1\n"]
    assert ocr.read_inputs(lines) == ["/w/a.pdf", "/w/b.pdf"]


def test_read_inputs_keeps_hand_made_windows_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    """A plain list of raw Windows paths is not mangled by TSV unescaping."""
    monkeypatch.setattr(ocr.tsv.os, "name", "nt")
    plain = ["C:\\Users\\alice\\scan.pdf\r\n", "C:\\\\w\\\\b.pdf\n"]
    assert ocr.read_inputs(plain) == ["C:\\Users\\alice\\scan.pdf", "C:\\w\\b.pdf"]


def test_read_inputs_skips_non_ocr_rows_of_a_tsv_list() -> None:
    lines = ["#file\tsha256\n", "aa.pdf\tx\n", "bb.doc\tx\n", "cc.xls\tx\n", "dd.doc\tx\n", "ee\tx\n"]
    skipped: dict = {}
    assert ocr.read_inputs(lines, base="/a", skipped=skipped) == [os.path.join("/a", "aa.pdf")]
    assert skipped == {".doc": 2, ".xls": 1, "(none)": 1}
    plain: dict = {}
    assert ocr.read_inputs(["/w/x.doc\n"], skipped=plain) == ["/w/x.doc"] and plain == {}


def test_read_inputs_dedupes_and_takes_last_tsv_field() -> None:
    lines = ["# comment\n", "/w/a.pdf\n", "\n", "abc\t12\t2020\t/src/b.pdf\t/w/b\\tx.pdf\n", "/w/a.pdf\r\n"]
    assert ocr.read_inputs(lines) == ["/w/a.pdf", "/w/b\tx.pdf"]


@pytest.mark.parametrize("name,kind", [("a.PDF", "pdf"), ("b.tiff", "image"), ("c.JPG", "image"),
                                       ("d.gif", "image"), ("e.docx", None), ("noext", None)])
def test_kind_of(name: str, kind: Optional[str]) -> None:
    assert ocr.kind_of(name) == kind


def test_load_done_missing_and_stdout(tmp_path) -> None:
    assert ocr.load_done("-") == ocr.ResumeState()
    assert ocr.load_done(str(tmp_path / "none.tsv")).done == set()


HEAD = "#path\tpage\tchars\ttext\n"
DONE_AB = "/a.pdf\t1\t1\tx\n#done\t/a.pdf\t1\n/b.pdf\t1\t1\ty\n/b.pdf\t2\t1\tz\n#done\t/b.pdf\t2\n"


@pytest.mark.parametrize("tail", [
    "/c.pdf\t1\t1\tx\n/c.pdf\t2\t3\tpar",  # torn inside the text
    "/c.pdf\t1\t1\tx\n/c.pdf\t2\t1\tx\n/c.p",  # torn inside the path
    "/c.pdf\t1\t1\tx\n",  # cut exactly at a row boundary
    "/c.pdf\t1\t1\tx\n/c.pdf\t2\t1\tx\n/c.pdf\t3\t1\tx\n#done\t/c.p",  # torn inside the marker
])
def test_load_done_drops_unfinished_block(tmp_path, tail: str) -> None:
    out = tmp_path / "ocr.tsv"
    out.write_text(HEAD + DONE_AB + tail, "utf-8")
    state = ocr.load_done(str(out), {"/a.pdf", "/b.pdf", "/c.pdf"})
    assert state.done == {"/a.pdf", "/b.pdf"} and state.unfinished == 1
    assert state.torn == (not tail.endswith("\n"))
    assert out.read_text("utf-8") == HEAD + DONE_AB
    assert not [n for n in os.listdir(tmp_path) if ".tmp" in n]


def test_load_done_redoes_failed_files_of_this_run_only(tmp_path) -> None:
    out = tmp_path / "ocr.tsv"
    failed = "/f.pdf\t0\t0\tERROR: file not found\n#done\t/f.pdf\t\n"
    paged = "/p.pdf\t1\t1\tx\n/p.pdf\t2\t0\tERROR: timeout\n#done\t/p.pdf\t2\n"
    out.write_text(HEAD + DONE_AB + failed + paged, "utf-8")
    state = ocr.load_done(str(out), {"/b.pdf"})  # /f.pdf is not an input: its record stays
    assert state.done == {"/a.pdf", "/b.pdf", "/f.pdf", "/p.pdf"} and state.failed == 0
    state = ocr.load_done(str(out), {"/f.pdf", "/p.pdf"})
    assert state.done == {"/a.pdf", "/b.pdf", "/p.pdf"}
    assert (state.failed, state.with_errors, state.dropped_rows) == (1, 1, 1)
    assert out.read_text("utf-8") == HEAD + DONE_AB + paged
    state = ocr.load_done(str(out), {"/p.pdf"}, retry_errors=True)
    assert state.done == {"/a.pdf", "/b.pdf"} and state.failed == 1
    assert out.read_text("utf-8") == HEAD + DONE_AB


def test_load_done_untouched_when_complete(tmp_path) -> None:
    out = tmp_path / "ocr.tsv"
    out.write_text(HEAD + DONE_AB, "utf-8")
    before = os.stat(out).st_mtime_ns
    assert ocr.load_done(str(out), {"/a.pdf"}).done == {"/a.pdf", "/b.pdf"}
    assert os.stat(out).st_mtime_ns == before


def test_main_retries_file_that_was_missing(tmp_path, monkeypatch, capsys) -> None:
    first, later = tmp_path / "first.pdf", tmp_path / "later.pdf"
    first.write_bytes(b"%PDF")
    out = tmp_path / "res.tsv"
    fake = FakeBackend(pages=1)
    monkeypatch.setattr(ocr, "choose_backend", lambda *a, **k: fake)
    assert ocr.main([str(first), str(later), "--out", str(out)]) == 0
    assert "1 of 2 inputs not found" in capsys.readouterr().err
    later.write_bytes(b"%PDF")
    assert ocr.main([str(first), str(later), "--out", str(out)]) == 0
    err = capsys.readouterr().err
    assert "1 files had failed" in err and "1 of 2 files already done" in err
    assert fake.seen == [str(first), str(later)]
    rows = read_out(str(out))
    assert sorted((r[0], r[1], r[3][:5]) for r in rows) == [(str(first), "1", "text "), (str(later), "1", "text ")]
    assert out.read_text("utf-8").count("#done") == 2


def test_main_all_inputs_missing_writes_nothing(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(ocr, "choose_backend", lambda *a, **k: FakeBackend(pages=1))
    out = tmp_path / "res.tsv"
    assert ocr.main([str(tmp_path / "nope.pdf"), "--out", str(out)]) == 1
    assert "no input exists" in capsys.readouterr().err and not out.exists()


def test_main_exit_one_when_no_page_was_ocred(tmp_path, monkeypatch, capsys) -> None:
    (tmp_path / "a.pdf").write_bytes(b"%PDF")
    monkeypatch.setattr(ocr, "choose_backend", lambda *a, **k: FakeBackend(pages=0))
    assert ocr.main([str(tmp_path / "a.pdf"), "--out", str(tmp_path / "o.tsv")]) == 1
    assert "no page was OCRed" in capsys.readouterr().err


def test_main_refuses_to_rewrite_a_file_that_is_not_ocr_output(tmp_path, monkeypatch, capsys) -> None:
    (tmp_path / "a.pdf").write_bytes(b"%PDF")
    manifest = tmp_path / "manifest.tsv"
    content = "#sha256\tsize\tmtime_utc\tsource\tdest\nff\t1\t\t/src/a.pdf\t/w/a.pdf\n"
    manifest.write_text(content, "utf-8")
    monkeypatch.setattr(ocr, "choose_backend", lambda *a, **k: FakeBackend(pages=1))
    assert ocr.main([str(tmp_path / "a.pdf"), "--out", str(manifest)]) == 1
    assert "not an ocr.py output" in capsys.readouterr().err
    assert manifest.read_text("utf-8") == content


@pytest.mark.parametrize("content", ["", "#path\tpa"])
def test_load_done_accepts_empty_or_torn_header(tmp_path, content: str) -> None:
    out = tmp_path / "o.tsv"
    out.write_text(content, "utf-8")
    assert ocr.load_done(str(out), {"/a.pdf"}).done == set()
    assert out.read_text("utf-8") == ""


def test_main_resume_after_kill_redoes_partial_file(tmp_path, monkeypatch, capsys) -> None:
    files = [tmp_path / f"{name}.pdf" for name in "abc"]
    for path in files:
        path.write_bytes(b"%PDF")
    out = tmp_path / "o.tsv"
    monkeypatch.setattr(ocr, "choose_backend", lambda *a, **k: FakeBackend(pages=3))
    assert ocr.main([str(p) for p in files[:2]] + ["--out", str(out)]) == 0
    with open(out, "a", encoding="utf-8") as fh:  # a SIGKILL after two rows of c.pdf
        fh.write(f"{files[2]}\t1\t5\thello\n{files[2]}\t2\t5\thello\n{files[2]}\t3\t5\the")
    fake = FakeBackend(pages=3)
    monkeypatch.setattr(ocr, "choose_backend", lambda *a, **k: fake)
    assert ocr.main([str(p) for p in files] + ["--out", str(out)]) == 0
    assert fake.seen == [str(files[2])]
    err = capsys.readouterr().err
    assert "torn last line" in err and "unfinished" in err and "2 of 3 files already done" in err
    pages = sorted(int(r[1]) for r in read_out(str(out)) if r[0] == str(files[2]))
    assert pages == [1, 2, 3]


def test_main_resume_skips_done_and_appends(tmp_path, monkeypatch, capsys) -> None:
    files = [tmp_path / f"s{i}.pdf" for i in range(3)]
    for path in files:
        path.write_bytes(b"%PDF-1.4 /Type /Page /Type /Page /Type /Pages")
    out = tmp_path / "ocr.tsv"
    out.write_text(tsv.header(ocr.COLUMNS) + tsv.format_row([str(files[0]), 1, 1, "x"])
                   + f"#done\t{tsv.escape(files[0])}\t1\n", "utf-8")
    fake = FakeBackend()
    monkeypatch.setattr(ocr, "choose_backend", lambda *a, **k: fake)
    monkeypatch.setattr(ocr.deps, "which", lambda tool: None)
    code = ocr.main([str(p) for p in files] + ["--out", str(out), "--workers", "2"])
    assert code == 0 and fake.closed
    assert sorted(fake.seen) == sorted(str(p) for p in files[1:])
    rows = read_out(str(out))
    assert len(rows) == 1 + 2 * 2
    assert rows[1][3] == f"text 1\tof {files[1].name}" or rows[1][3] == f"text 1\tof {files[2].name}"
    assert all(row[2] == str(len(row[3])) for row in rows)
    err = capsys.readouterr().err
    assert "resume: 1 of 3 files already done" in err and "4 pages" in err and "fake warning" in err
    assert out.read_text("utf-8").count("#path") == 1
    # Second run: everything done.
    assert ocr.main([str(p) for p in files] + ["--out", str(out)]) == 0
    assert "nothing to do" in capsys.readouterr().err


def test_main_reads_list_file_and_reports_caps(tmp_path, monkeypatch, capsys) -> None:
    pdf = tmp_path / "a.pdf"
    pdf.write_bytes(b"%PDF")
    listing = tmp_path / "list.txt"
    listing.write_text(f"{pdf}\n{tmp_path / 'gone.pdf'}\n{tmp_path / 'x.docx'}\n", "utf-8")
    (tmp_path / "x.docx").write_bytes(b"PK")
    monkeypatch.setattr(ocr, "choose_backend", lambda *a, **k: FakeBackend(pages=2))
    out = tmp_path / "o.tsv"
    assert ocr.main(["--list", str(listing), "--out", str(out), "--max-pages", "2"]) == 0
    rows = {(r[0], r[1]): r for r in read_out(str(out))}
    assert rows[(str(tmp_path / "gone.pdf"), "0")][3] == "ERROR: file not found"
    assert rows[(str(tmp_path / "gone.pdf"), "0")][2] == "0"
    assert rows[(str(tmp_path / "x.docx"), "0")][3].startswith("ERROR: unsupported file type")
    err = capsys.readouterr().err
    assert f"capped {pdf}: 2 of 3 pages" in err
    assert "1 files capped by --max-pages 2: 1 pages not OCRed" in err
    assert "2 error rows" in err


def test_main_stdin_to_stdout(tmp_path, monkeypatch, capsys) -> None:
    pdf = tmp_path / "a.pdf"
    pdf.write_bytes(b"%PDF")
    monkeypatch.setattr(ocr, "choose_backend", lambda *a, **k: FakeBackend(pages=1))
    monkeypatch.setattr(sys, "stdin", io.StringIO(f"{pdf}\n"))
    assert ocr.main(["--list", "-"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "#path\tpage\tchars\ttext"
    assert lines[1].startswith(f"{tsv.escape(pdf)}\t1\t")


def test_main_backend_failure_is_runtime_error(tmp_path, monkeypatch, capsys) -> None:
    def boom(*args, **kwargs):
        raise RuntimeError("tesseract not found")

    monkeypatch.setattr(ocr, "choose_backend", boom)
    (tmp_path / "a.png").write_bytes(b"x")
    assert ocr.main([str(tmp_path / "a.png")]) == 1
    assert "tesseract not found" in capsys.readouterr().err


def test_main_interrupt_keeps_finished_files_only(tmp_path, monkeypatch, capsys) -> None:
    files = [tmp_path / f"s{i}.png" for i in range(3)]
    for path in files:
        path.write_bytes(b"x")
    fake = FakeBackend(pages=1)
    stopped: List[bool] = []
    fake.stop = lambda: stopped.append(True)  # type: ignore[attr-defined]
    monkeypatch.setattr(ocr, "choose_backend", lambda *a, **k: fake)

    def interrupted(futures):
        futures[0].result()
        yield futures[0]
        raise KeyboardInterrupt

    monkeypatch.setattr(ocr, "as_completed", interrupted)
    out = tmp_path / "o.tsv"
    assert ocr.main([str(p) for p in files] + ["--out", str(out), "--workers", "1"]) == 130
    assert stopped == [True] and fake.closed
    assert {r[0] for r in read_out(str(out))} == {str(files[0])}
    assert "interrupted; rerun" in capsys.readouterr().err


def test_run_turns_backend_crash_into_error_row(tmp_path) -> None:
    class Crashing(FakeBackend):
        def ocr(self, path: str) -> ocr.FileResult:
            raise KeyError("bug")

    png = tmp_path / "a.png"
    png.write_bytes(b"x")
    out = io.StringIO()
    errors, _ = ocr.run([str(png)], Crashing(), out, 1, 0, ocr.Progress(1, 1, 0), io.StringIO())
    assert errors == 1 and "ERROR: internal error: KeyError('bug')" in tsv.unescape(out.getvalue())


def test_finish_rows_never_empty() -> None:
    rows = ocr.finish_rows(ocr.FileResult("/a.pdf"))
    assert rows == [("/a.pdf", 0, 0, "ERROR: no pages produced")]


# ---------------------------------------------------------------- page counts and progress

def test_tiff_page_count(tmp_path) -> None:
    img = bp.GrayImage(4, 2, bytes(range(8)))
    tif = bp.write_tiff(str(tmp_path / "m.tif"), [img, img, img])
    assert ocr.tiff_page_count(tif) == 3
    assert ocr.count_pages(tif, None) == 3
    png = bp.write_png(str(tmp_path / "a.png"), img)
    assert ocr.tiff_page_count(png) is None
    assert ocr.count_pages(png, None) == 1
    assert ocr.tiff_page_count(str(tmp_path / "missing.tif")) is None
    assert ocr.count_pages(str(tmp_path / "a.doc"), None) is None


def test_naive_pdf_pages(tmp_path) -> None:
    pdf = bp.text_pdf(str(tmp_path / "t.pdf"), PAGES)
    assert ocr.naive_pdf_pages(pdf) == 2
    assert ocr.count_pages(pdf, None) == 2
    (tmp_path / "empty.pdf").write_bytes(b"%PDF-1.4")
    assert ocr.naive_pdf_pages(str(tmp_path / "empty.pdf")) is None
    assert ocr.naive_pdf_pages(str(tmp_path / "missing.pdf")) is None


@pytest.mark.skipif(not shutil.which("pdfinfo"), reason="pdfinfo not installed")
def test_pdfinfo_pages(tmp_path) -> None:
    pdf = bp.text_pdf(str(tmp_path / "t.pdf"), PAGES * 2)
    assert ocr.pdfinfo_pages(pdf, shutil.which("pdfinfo")) == 4
    assert ocr.pdfinfo_pages(pdf, str(tmp_path / "no-such-tool")) is None


def test_plan_pages_and_progress_line(monkeypatch) -> None:
    counts = {"a": 10, "b": 3}
    assert ocr.plan_pages(["a", "b"], counts.get, 0) == (13, 0)
    assert ocr.plan_pages(["a", "b"], counts.get, 4) == (7, 0)
    assert ocr.plan_pages(["a", "c", "d"], counts.get, 0) == (12, 2)
    clock = iter([0.0, 120.0])
    monkeypatch.setattr(ocr.time, "monotonic", lambda: next(clock))
    progress = ocr.Progress(total_files=4, total_pages=100, interval=15)
    progress.files, progress.pages = 1, 20
    line = progress.line()
    assert "1/4 files" in line and "20/100 pages (20%)" in line
    assert "10.0 pages/min" in line and "ETA 8m00s" in line


def test_progress_without_total_and_duration() -> None:
    progress = ocr.Progress(total_files=1, total_pages=None, interval=0)
    assert "0 pages" in progress.line() and "ETA" not in progress.line()
    err = io.StringIO()
    progress.tick(err)
    progress.tick(err, force=True)
    assert err.getvalue().startswith("ocr: 0/1 files") and err.getvalue().count("\n") == 1
    assert ocr._duration(3723) == "1h02m03s"
    assert ocr._duration(5) == "5s"


# ---------------------------------------------------------------- tesseract backend (mocked)

class Proc:
    """Minimal CompletedProcess."""

    def __init__(self, returncode: int = 0, stdout: bytes = b"", stderr: bytes = b"") -> None:
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


def make_tesseract(monkeypatch, max_pages: int = 0, pdfinfo: bool = True, min_conf: float = 0
                   ) -> ocr.TesseractBackend:
    """Build a TesseractBackend with fake tool paths."""
    tools = {"tesseract": "/bin/tesseract", "pdftoppm": "/bin/pdftoppm",
             "pdfinfo": "/bin/pdfinfo" if pdfinfo else None}
    monkeypatch.setattr(ocr.deps, "which", lambda tool: tools.get(tool))
    return ocr.TesseractBackend(["pt-BR", "en-US"], 200, max_pages, 1, 60, min_conf)


TSV_HEAD = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"


def tess_output(cmd: List[str], text: str, confs: List[float] = (90.0,)) -> Proc:
    """Write the txt and tsv files a tesseract call `cmd` would produce."""
    with open(cmd[2] + ".txt", "w", encoding="utf-8") as fh:
        fh.write(text)
    words = "".join(f"5\t1\t1\t1\t1\t{i}\t0\t0\t1\t1\t{c}\tw{i}\n" for i, c in enumerate(confs))
    with open(cmd[2] + ".tsv", "w", encoding="utf-8") as fh:
        fh.write(TSV_HEAD + "1\t1\t0\t0\t0\t0\t0\t0\t9\t9\t-1\t\n" + words)
    return Proc()


def test_mean_confidence() -> None:
    rows = TSV_HEAD + "1\t1\t0\t0\t0\t0\t0\t0\t9\t9\t-1\t\n5\t1\t1\t1\t1\t1\t0\t0\t1\t1\t80\tab\n" \
        "5\t1\t1\t1\t1\t2\t0\t0\t1\t1\t40\tcd\n5\t1\t1\t1\t1\t3\t0\t0\t1\t1\t95\t \n" \
        "5\t1\t1\t1\t1\t4\t0\t0\t1\t1\tbad\tef\n"
    assert ocr.mean_confidence(rows) == (60.0, 2)
    assert ocr.mean_confidence(TSV_HEAD) == (None, 0)


def test_tesseract_pdf_pages_with_one_bad_page(monkeypatch, tmp_path) -> None:
    backend = make_tesseract(monkeypatch, max_pages=3)
    calls: List[List[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[0] == "/bin/pdfinfo":
            return Proc(stdout=b"Title: x\nPages:          5\n")
        if cmd[0] == "/bin/pdftoppm":
            page = cmd[cmd.index("-f") + 1]
            if page == "2":
                return Proc(returncode=99, stderr=b"Syntax Error: bad page\n")
            open(cmd[-1] + ".pgm", "wb").close()
            return Proc()
        assert kwargs["env"]["OMP_THREAD_LIMIT"] == "1"
        return tess_output(cmd, "  Hello  \n\nWorld\n\f")

    monkeypatch.setattr(ocr.subprocess, "run", fake_run)
    result = backend.ocr(str(tmp_path / "a.pdf"))
    assert result.total_pages == 5
    assert result.rows == [(1, "Hello\n\nWorld"), (2, "ERROR: pdftoppm exit 99: Syntax Error: bad page"),
                           (3, "Hello\n\nWorld")]
    tess = [c for c in calls if c[0] == "/bin/tesseract"][0]
    assert tess[3:] == ["-l", "por+eng", "--psm", "1", "txt", "tsv"]
    assert not os.path.exists(os.path.dirname(tess[1]))


def test_tesseract_low_confidence_page_is_reread_with_orientation(monkeypatch, tmp_path) -> None:
    backend = make_tesseract(monkeypatch, min_conf=60)
    png = tmp_path / "a.png"
    png.write_bytes(b"x")
    calls: List[List[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if "min_orientation_margin=0" in cmd:
            return tess_output(cmd, "INVOICE", [92.0])
        return tess_output(cmd, "SOIOANI", [41.0])

    monkeypatch.setattr(ocr.subprocess, "run", fake_run)
    assert backend.ocr(str(png)).rows == [(1, "INVOICE")]
    assert len(calls) == 2 and calls[1][calls[1].index("--psm") + 1] == "1"
    # The second reading must win clearly (margin) without losing most words.
    for first, second in ([30.0], [10.0]), ([41.0], [50.0]), ([40.0] * 4, [95.0]):
        monkeypatch.setattr(ocr.subprocess, "run", lambda cmd, **kw: tess_output(
            cmd, "flip" if "min_orientation_margin=0" in cmd else "keep",
            second if "min_orientation_margin=0" in cmd else first))
        assert backend.ocr(str(png)).rows == [(1, "keep")]
    calls.clear()
    monkeypatch.setattr(ocr.subprocess, "run", lambda cmd, **kw: calls.append(cmd) or tess_output(cmd, "ok"))
    assert backend.ocr(str(png)).rows == [(1, "ok")] and len(calls) == 1


def test_tesseract_low_confidence_pdf_page_is_turned_over(monkeypatch, tmp_path) -> None:
    backend = make_tesseract(monkeypatch, min_conf=60)
    images: List[bytes] = []

    def fake_run(cmd, **kwargs):
        if cmd[0] == "/bin/pdfinfo":
            return Proc(stdout=b"Pages: 1\n")
        if cmd[0] == "/bin/pdftoppm":
            with open(cmd[-1] + ".pgm", "wb") as fh:
                fh.write(b"P5\n2 1\n255\n\x00\xff")
            return Proc()
        with open(cmd[1], "rb") as fh:
            images.append(fh.read()[-2:])
        flipped = cmd[1].endswith(".r.pgm")
        return tess_output(cmd, "INVOICE" if flipped else "SOIOANI", [95.0 if flipped else 30.0])

    monkeypatch.setattr(ocr.subprocess, "run", fake_run)
    assert backend.ocr(str(tmp_path / "a.pdf")).rows == [(1, "INVOICE")]
    assert images == [b"\x00\xff", b"\xff\x00"]


def test_tesseract_stop_ends_pdf_after_current_page(monkeypatch, tmp_path) -> None:
    backend = make_tesseract(monkeypatch)

    def fake_run(cmd, **kwargs):
        if cmd[0] == "/bin/pdfinfo":
            return Proc(stdout=b"Pages: 9\n")
        if cmd[0] == "/bin/pdftoppm":
            open(cmd[-1] + ".pgm", "wb").close()
            return Proc()
        backend.stop()
        return tess_output(cmd, "text")

    monkeypatch.setattr(ocr.subprocess, "run", fake_run)
    result = backend.ocr(str(tmp_path / "a.pdf"))
    assert result.rows == [(1, "text"), (2, "ERROR: interrupted")]


def test_tesseract_pdf_unreadable_count_is_file_error(monkeypatch, tmp_path) -> None:
    backend = make_tesseract(monkeypatch)
    monkeypatch.setattr(ocr.subprocess, "run", lambda cmd, **kw: Proc(1, stderr=b"Syntax Error\n"))
    result = backend.ocr(str(tmp_path / "a.pdf"))
    assert result.rows == [(0, "ERROR: cannot read PDF page count (damaged or encrypted PDF?)")]


def fake_pdftoppm(last_page: int, bad: tuple = ()) -> "object":
    """Return a subprocess.run stand-in: pdftoppm knows last_page pages, tesseract echoes."""
    def fake_run(cmd, **kwargs):
        if cmd[0] == "/bin/pdftoppm":
            page = int(cmd[cmd.index("-f") + 1])
            if page > last_page:
                return Proc(99, stderr=b"Wrong page range given: the first page (%d) can not be after "
                                       b"the last page (%d).\n" % (page, last_page))
            if page in bad:
                return Proc(1, stderr=b"Syntax Error: damaged\n")
            open(cmd[-1] + ".pgm", "wb").close()
            return Proc()
        return tess_output(cmd, "page")
    return fake_run


def test_tesseract_pdf_without_pdfinfo_renders_until_past_the_end(monkeypatch, tmp_path) -> None:
    backend = make_tesseract(monkeypatch, pdfinfo=False)
    pdf = tmp_path / "a.pdf"
    pdf.write_bytes(b"%PDF-1.5 /Type /Page")  # object streams hide pages from the raw count
    monkeypatch.setattr(ocr.subprocess, "run", fake_pdftoppm(3))
    result = backend.ocr(str(pdf))
    assert [r[0] for r in result.rows] == [1, 2, 3] and result.total_pages == 3
    capped = make_tesseract(monkeypatch, max_pages=2, pdfinfo=False)
    pdf.write_bytes(b"%PDF-1.4" + b" /Type /Page" * 5)
    result = capped.ocr(str(pdf))
    assert [r[0] for r in result.rows] == [1, 2] and result.total_pages == 5


def test_tesseract_pdf_without_pdfinfo_errors(monkeypatch, tmp_path) -> None:
    backend = make_tesseract(monkeypatch, pdfinfo=False)
    pdf = tmp_path / "a.pdf"
    pdf.write_bytes(b"%PDF-1.4 /Type /Page /Type /Page")
    monkeypatch.setattr(ocr.subprocess, "run", fake_pdftoppm(0))
    assert backend.ocr(str(pdf)).rows[0] == (0, "ERROR: PDF has no readable pages (damaged or encrypted PDF?)")
    monkeypatch.setattr(ocr.subprocess, "run", fake_pdftoppm(9, bad=(2, 3, 4)))
    result = backend.ocr(str(pdf))
    assert [r[0] for r in result.rows] == [1, 2, 3] and result.total_pages == 3
    assert result.rows[2][1].startswith("ERROR: pdftoppm exit 1")


def test_tesseract_pdf_page_past_known_end_is_page_error(monkeypatch, tmp_path) -> None:
    backend = make_tesseract(monkeypatch)
    probe = fake_pdftoppm(1)

    def fake_run(cmd, **kwargs):
        return Proc(stdout=b"Pages: 2\n") if cmd[0] == "/bin/pdfinfo" else probe(cmd, **kwargs)

    monkeypatch.setattr(ocr.subprocess, "run", fake_run)
    result = backend.ocr(str(tmp_path / "a.pdf"))
    assert result.rows == [(1, "page"), (2, "ERROR: pdftoppm: page 2 is past the end")]


def test_tesseract_pdf_needs_pdftoppm(monkeypatch, tmp_path) -> None:
    backend = make_tesseract(monkeypatch)
    backend.pdftoppm = None
    result = backend.ocr(str(tmp_path / "a.pdf"))
    assert result.rows[0][0] == 0 and "pdftoppm not found" in result.rows[0][1]


def test_tesseract_multipage_tiff_one_call_per_page(monkeypatch, tmp_path) -> None:
    img = bp.GrayImage(4, 2, bytes(range(8)))
    tif = bp.write_tiff(str(tmp_path / "m.tif"), [img] * 4)
    backend = make_tesseract(monkeypatch, max_pages=3)
    frames: List[str] = []

    def fake_run(cmd, **kwargs):
        frame = cmd[cmd.index("-c") + 1]
        frames.append(frame)
        if frame.endswith("=1"):
            raise subprocess.TimeoutExpired(cmd, 60)
        return tess_output(cmd, frame)

    monkeypatch.setattr(ocr.subprocess, "run", fake_run)
    result = backend.ocr(tif)
    assert frames == [f"tessedit_page_number={i}" for i in range(3)]
    assert result.total_pages == 4
    assert result.rows[0] == (1, "tessedit_page_number=0") and result.rows[2] == (3, "tessedit_page_number=2")
    assert result.rows[1][0] == 2 and "timed out" in result.rows[1][1]
    backend.stop()
    assert backend.ocr(tif).rows == [(1, "ERROR: interrupted")]


def test_tesseract_single_image_failure_is_file_error(monkeypatch, tmp_path) -> None:
    backend = make_tesseract(monkeypatch)
    monkeypatch.setattr(ocr.subprocess, "run", lambda cmd, **kw: Proc(2, stderr=b"Error in pixRead\n"))
    assert backend.ocr(str(tmp_path / "a.gif")).rows == [(0, "ERROR: tesseract exit 2: Error in pixRead")]


def test_tesseract_check_langs(monkeypatch) -> None:
    backend = make_tesseract(monkeypatch)
    listing = 'List of available languages in "/share/tessdata/" (3):\neng\nosd\nscript/Latin\n'
    monkeypatch.setattr(ocr.subprocess, "run", lambda cmd, **kw: Proc(stdout=listing))
    warnings = backend.check_langs()
    assert backend.lang == "eng"
    assert len(warnings) == 1 and "por not installed" in warnings[0]
    assert "Install language data" in warnings[0]
    backend.lang = "por"
    with pytest.raises(RuntimeError, match=r"installed: eng osd script/Latin\)"):
        backend.check_langs()
    backend.lang = "available"  # a header word is not an installed language
    with pytest.raises(RuntimeError, match="none of the languages"):
        backend.check_langs()
    backend.lang = "script/Latin"
    assert backend.check_langs() == [] and backend.lang == "script/Latin"
    monkeypatch.setattr(ocr.subprocess, "run", lambda cmd, **kw: Proc(1))
    assert backend.check_langs() == []
    backend.close()


@pytest.mark.parametrize("spec,expected", [("frk", "frk"), ("eng+osd,pt-BR", "eng+osd+por"),
                                           ("script/Latin", "script/Latin"), ("chi_sim_vert", "chi_sim_vert")])
def test_tesseract_langs_passthrough(spec: str, expected: str, monkeypatch) -> None:
    langs = ocr.parse_langs(spec)
    assert ocr.tesseract_langs(langs, passthrough=True) == expected
    ocr.validate_langs(langs, "tesseract")
    # 'auto' means Vision on macOS (strict tags) and tesseract elsewhere (codes pass through)
    monkeypatch.setattr(ocr.platform, "system", lambda: "Linux")
    ocr.validate_langs(langs, "auto")
    monkeypatch.setattr(ocr.platform, "system", lambda: "Darwin")
    with pytest.raises(ValueError):
        ocr.validate_langs(langs, "auto")


def test_main_lang_validation_depends_on_backend(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(ocr, "choose_backend", lambda *a, **k: FakeBackend(pages=1))
    monkeypatch.setattr(ocr.platform, "system", lambda: "Darwin")
    (tmp_path / "a.png").write_bytes(b"x")
    out = str(tmp_path / "o.tsv")
    assert ocr.main(["--lang", "frk", str(tmp_path / "a.png"), "--out", out]) == 2
    assert ocr.main(["--lang", "frk", "--backend", "tesseract", str(tmp_path / "a.png"), "--out", out]) == 0
    assert ocr.main(["--lang", "xx-YY", "--backend", "tesseract", "a.png"]) == 2
    monkeypatch.setattr(ocr.platform, "system", lambda: "Linux")  # auto means tesseract there
    assert ocr.main(["--lang", "frk", str(tmp_path / "a.png"), "--out", out]) == 0


def test_choose_backend_tesseract_and_vision_errors(monkeypatch) -> None:
    monkeypatch.setattr(ocr.deps, "which", lambda tool: "/bin/" + tool if tool != "swiftc" else None)
    backend = ocr.choose_backend("auto", ["en"], 200, 0, 1, 60)
    assert backend.name == "tesseract"
    monkeypatch.setattr(ocr.platform, "system", lambda: "Linux")
    with pytest.raises(RuntimeError, match="needs macOS"):
        ocr.choose_backend("vision", ["en"], 200, 0, 1, 60)
    monkeypatch.setattr(ocr.platform, "system", lambda: "Darwin")
    with pytest.raises(RuntimeError, match="swiftc not found"):
        ocr.choose_backend("vision", ["en"], 200, 0, 1, 60)


def test_choose_backend_auto_falls_back_when_compile_fails(monkeypatch, capsys) -> None:
    monkeypatch.setattr(ocr.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(ocr.deps, "which", lambda tool: "/bin/" + tool)

    def broken(*args, **kwargs):
        raise RuntimeError("swiftc failed: no SDK")

    monkeypatch.setattr(ocr, "vision_binary", broken)
    assert ocr.choose_backend("auto", ["en"], 200, 0, 1, 60).name == "tesseract"
    assert "Vision backend unavailable" in capsys.readouterr().err
    with pytest.raises(RuntimeError, match="no SDK"):
        ocr.choose_backend("vision", ["en"], 200, 0, 1, 60)


def test_vision_binary_compiles_once(monkeypatch, tmp_path) -> None:
    source = tmp_path / "w.swift"
    source.write_text("print(1)\n", "utf-8")
    calls: List[List[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        open(cmd[-1], "wb").close()
        return Proc(0, stdout="", stderr="")

    monkeypatch.setattr(ocr.deps, "require", lambda tool: "/bin/swiftc")
    monkeypatch.setattr(ocr.subprocess, "run", fake_run)
    monkeypatch.setenv("LWDS_CACHE_DIR", str(tmp_path / "cache"))
    first = ocr.vision_binary(str(source))
    assert ocr.vision_binary(str(source)) == first
    assert len(calls) == 1 and calls[0][:2] == ["/bin/swiftc", "-O"]
    assert os.path.basename(first).startswith("ocr_vision-") and os.path.dirname(first) == str(tmp_path / "cache")
    source.write_text("print(2)\n", "utf-8")

    def failing(cmd, **kwargs):
        open(cmd[-1], "wb").close()
        return Proc(1, stderr="error: boom")

    monkeypatch.setattr(ocr.subprocess, "run", failing)
    with pytest.raises(RuntimeError, match="boom"):
        ocr.vision_binary(str(source))
    assert [n for n in os.listdir(tmp_path / "cache") if ".tmp" in n] == []


@pytest.mark.parametrize("os_name,expected", [("macos", "tesseract-lang"),
                                              ("linux", "tesseract-ocr-chi-sim"), ("windows", "installer")])
def test_lang_install_hint(monkeypatch, os_name: str, expected: str) -> None:
    monkeypatch.setattr(ocr.deps, "os_key", lambda: os_name)
    assert expected in ocr.lang_install_hint("chi_sim")


def test_cache_dir_default(monkeypatch) -> None:
    monkeypatch.delenv("LWDS_CACHE_DIR", raising=False)
    assert ocr.cache_dir().endswith(os.path.join(".cache", "lwds"))


# ---------------------------------------------------------------- vision backend with a fake worker

FAKE_WORKER = r'''
import sys, time
for line in sys.stdin:
    path = line.rstrip("\n")
    if path.endswith("crash.pdf"):
        sys.stdout.write(path + "\t1\t3\tabc\n"); sys.stdout.flush(); sys.exit(3)
    if path.endswith("bad.pdf"):
        sys.stdout.write(path + "\tx\t3\tabc\n"); sys.stdout.flush(); continue
    if path.endswith("hang.pdf"):
        sys.stdout.write(path + "\t1\t3\tabc\n"); sys.stdout.flush(); time.sleep(60)
    sys.stdout.write(path + "\t1\t5\tone\\ttwo\n" + path + "\t2\t0\tERROR: page\n")
    sys.stdout.write("#done\t" + path + "\t7\n"); sys.stdout.flush()
'''


def test_vision_backend_protocol_and_crash_recovery(tmp_path) -> None:
    worker = tmp_path / "worker.py"
    worker.write_text(FAKE_WORKER, "utf-8")
    backend = ocr.VisionBackend(sys.executable, ["pt-BR"], 200, 0)
    backend.args = [sys.executable, str(worker)]
    good = backend.ocr("/w/a.pdf")
    assert good.rows == [(1, "one\ttwo"), (2, "ERROR: page")] and good.total_pages == 7
    crashed = backend.ocr("/w/crash.pdf")
    assert crashed.rows[0] == (1, "abc")
    assert crashed.rows[1][0] == 0 and "exited with code 3" in crashed.rows[1][1]
    again = backend.ocr("/w/b.pdf")
    assert again.total_pages == 7 and len(backend.procs) == 2
    garbled = backend.ocr("/w/bad.pdf")
    assert garbled.rows[0][0] == 0 and "I/O failed" in garbled.rows[0][1]
    assert backend.ocr("/w/c.pdf").total_pages == 7 and len(backend.procs) == 3
    assert backend.ocr("/w/new\nline.pdf").rows[0][1].startswith("ERROR: path contains a newline")
    assert backend.check_langs() == []
    backend.stop()
    assert all(p.wait(timeout=10) is not None for p in backend.procs)
    backend.close()
    assert all(p.poll() is not None for p in backend.procs)


def test_vision_backend_args() -> None:
    backend = ocr.VisionBackend("/bin/ov", ["por", "en"], 300, 5)
    assert backend.args == ["/bin/ov", "--langs", "pt-BR,en-US", "--dpi", "300", "--max-pages", "5"]


# ---------------------------------------------------------------- end to end

@pytest.mark.skipif(not HAS_TESSERACT, reason="tesseract/pdftoppm not installed")
def test_tesseract_end_to_end(scans: dict, tmp_path, capsys) -> None:
    out = tmp_path / "ocr.tsv"
    paths = [scans["pdf"], scans["png"], scans["tif"], scans["rotated"]]
    code = ocr.main(paths + ["--backend", "tesseract", "--lang", "en-US", "--out", str(out),
                             "--dpi", "150", "--workers", "2", "--max-pages", "1"])
    assert code == 0
    rows = {(r[0], int(r[1])): r[3] for r in read_out(str(out))}
    assert set(rows) == {(p, 1) for p in paths}
    for text in rows.values():
        assert "INVOICE 4711 ACME" in text
    err = capsys.readouterr().err
    assert "capped" in err and "2 files capped by --max-pages 1: 2 pages not OCRed" in err


@pytest.mark.skipif(not HAS_TESSERACT, reason="tesseract/pdftoppm not installed")
def test_tesseract_end_to_end_all_pages_of_multipage_tiff(scans: dict, tmp_path) -> None:
    out = tmp_path / "ocr.tsv"
    assert ocr.main([scans["tif"], scans["pdf"], "--backend", "tesseract", "--out", str(out)]) == 0
    rows = {(os.path.basename(r[0]), int(r[1])): r[3] for r in read_out(str(out))}
    assert "Second page 2026" in rows[("scan.tif", 2)]
    assert "Second page 2026" in rows[("scan.pdf", 2)]


@pytest.mark.skipif(not HAS_VISION, reason="Vision backend needs macOS with swiftc")
def test_vision_end_to_end(scans: dict, vision_cache: str, tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("LWDS_CACHE_DIR", vision_cache)
    broken = scans["root"] / "broken.pdf"
    broken.write_bytes(b"%PDF-1.4 not really")
    out = tmp_path / "ocr.tsv"
    paths = [scans["pdf"], scans["png"], scans["tif"], scans["rotated"], str(broken)]
    code = ocr.main(paths + ["--backend", "vision", "--lang", "pt-BR,en-US", "--out", str(out),
                             "--workers", "2"])
    assert code == 0
    rows = {(os.path.basename(r[0]), int(r[1])): r for r in read_out(str(out))}
    assert "INVOICE 4711 ACME" in rows[("scan.pdf", 1)][3]
    assert "Second page 2026" in rows[("scan.pdf", 2)][3]
    assert "Second page 2026" in rows[("scan.tif", 2)][3]
    assert "Alice Example" in rows[("scan.png", 1)][3]
    assert "INVOICE 4711 ACME" in rows[("rotated.pdf", 1)][3]
    assert rows[("broken.pdf", 0)][3].startswith("ERROR: ")
    assert rows[("scan.pdf", 1)][2] == str(len(rows[("scan.pdf", 1)][3]))
    err = capsys.readouterr().err
    assert "backend vision" in err and "pages" in err


@pytest.mark.skipif(not HAS_VISION, reason="Vision backend needs macOS with swiftc")
def test_vision_counts_and_cap(scans: dict, vision_cache: str, tmp_path) -> None:
    binary = ocr.vision_binary(cache=vision_cache)
    counts = ocr.vision_page_counts(binary, [scans["pdf"], scans["tif"], str(tmp_path / "x.pdf")])
    assert counts == {scans["pdf"]: 2, scans["tif"]: 2, str(tmp_path / "x.pdf"): None}
    backend = ocr.VisionBackend(binary, ["en-US"], 150, 1)
    try:
        result = backend.ocr(scans["pdf"])
    finally:
        backend.close()
    assert result.total_pages == 2 and [r[0] for r in result.rows] == [1]


@pytest.mark.skipif(not HAS_POPPLER, reason="pdftoppm not installed")
def test_rotated_fixture_renders_upright(scans: dict) -> None:
    page = bp.render_gray(scans["rotated"], 1, 72)
    assert page.width > page.height  # pdftoppm applies /Rotate: landscape again


def test_cli_help_runs_isolated() -> None:
    script = os.path.join(os.path.dirname(ocr.__file__), "ocr.py")
    proc = subprocess.run([sys.executable, "-I", script, "--help"], capture_output=True, text=True)
    assert proc.returncode == 0
    assert "example:" in proc.stdout and "--max-pages" in proc.stdout


def test_run_timed_progress_counts_pages_mid_file(tmp_path) -> None:
    class SlowBackend(FakeBackend):
        def ocr(self, path: str) -> ocr.FileResult:
            result = ocr.FileResult(path, on_page=self.on_page)
            for num in (1, 2, 3):
                result.add(num, "x")
                ocr.time.sleep(0.05)
            return result

    pdf = tmp_path / "a.pdf"
    pdf.write_bytes(b"%PDF")
    err, out = io.StringIO(), io.StringIO()
    progress = ocr.Progress(total_files=1, total_pages=3, interval=0.02)
    errors, caps = ocr.run([str(pdf)], SlowBackend(), out, 1, 0, progress, err)
    assert (errors, caps) == (0, [])
    lines = err.getvalue().splitlines()
    assert any("0/1 files" in line and "pages (" in line for line in lines)
    assert "1/1 files, 3/3 pages (100%)" in lines[-1]
    assert out.getvalue().count("\n") == 4 and out.getvalue().endswith(f"#done\t{tsv.escape(pdf)}\t\n")


def test_vision_watchdog_kills_hung_worker(tmp_path) -> None:
    worker = tmp_path / "worker.py"
    worker.write_text(FAKE_WORKER, "utf-8")
    backend = ocr.VisionBackend(sys.executable, ["en"], 200, 0, timeout=3)
    backend.args = [sys.executable, str(worker)]
    start = ocr.time.monotonic()
    hung = backend.ocr("/w/hang.pdf")
    assert ocr.time.monotonic() - start < 30
    assert hung.rows[0] == (1, "abc")
    assert hung.rows[1][0] == 0 and "no page finished within 3s" in hung.rows[1][1]
    assert backend.ocr("/w/a.pdf").total_pages == 7  # a fresh worker takes the next file
    backend.close()


def test_watchdog_rearm_and_cancel() -> None:
    fired: List[bool] = []
    dog = ocr.Watchdog(2.0, lambda: fired.append(True))
    for _ in range(3):
        ocr.time.sleep(0.8)
        dog.arm()
    dog.cancel()
    ocr.time.sleep(2.5)
    assert fired == [] and not dog.fired


# ---------------------------------------------------------------- CLI failures and mail chain

def test_main_out_is_directory_or_missing_folder(tmp_path, monkeypatch, capsys) -> None:
    (tmp_path / "a.png").write_bytes(b"x")
    built: List[bool] = []
    monkeypatch.setattr(ocr, "choose_backend", lambda *a, **k: built.append(True) or FakeBackend())
    assert ocr.main([str(tmp_path / "a.png"), "--out", str(tmp_path)]) == 1
    assert "cannot use --out" in capsys.readouterr().err
    assert ocr.main([str(tmp_path / "a.png"), "--out", str(tmp_path / "nodir" / "o.tsv")]) == 1
    assert "No such file or directory" in capsys.readouterr().err
    assert built == []


class FailingOut(io.StringIO):
    """Output whose writes fail after the header, like a full disk or closed pipe."""

    def __init__(self, exc: OSError) -> None:
        super().__init__()
        self.exc = exc

    def write(self, text: str) -> int:
        if text.startswith("#path"):
            return super().write(text)
        raise self.exc


@pytest.mark.parametrize("exc", [OSError(28, "No space left on device"), BrokenPipeError(32, "Broken pipe")])
def test_main_write_failure_stops_run(tmp_path, monkeypatch, capsys, exc: OSError) -> None:
    files = [tmp_path / f"s{i}.png" for i in range(6)]
    for path in files:
        path.write_bytes(b"x")
    class SlowFake(FakeBackend):
        def ocr(self, path: str) -> ocr.FileResult:
            ocr.time.sleep(0.1)
            return super().ocr(path)

    fake = SlowFake(pages=1)
    stopped: List[bool] = []
    fake.stop = lambda: stopped.append(True)  # type: ignore[attr-defined]
    monkeypatch.setattr(ocr, "choose_backend", lambda *a, **k: fake)
    monkeypatch.setattr(ocr.tsv, "open_text", lambda path, mode: FailingOut(exc))
    silenced: List[bool] = []
    monkeypatch.setattr(ocr, "_silence_stdout", lambda: silenced.append(True))
    assert ocr.main([str(p) for p in files] + ["--out", str(tmp_path / "o.tsv"), "--workers", "1"]) == 1
    assert stopped == [True] and fake.closed and len(fake.seen) < len(files)
    assert "cannot write output" in capsys.readouterr().err
    assert silenced == ([True] if isinstance(exc, BrokenPipeError) else [])


def test_silence_stdout_tolerates_missing_fileno(monkeypatch) -> None:
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    ocr._silence_stdout()


def test_main_attachment_map_elsewhere_with_base(tmp_path, monkeypatch, capsys) -> None:
    atts, maps = tmp_path / "atts", tmp_path / "maps"
    atts.mkdir()
    maps.mkdir()
    for name in ("0123abcd.pdf", "4567ef01.jpg", "89ab0000.doc"):
        (atts / name).write_bytes(b"x")
    att_map = maps / "atts-map.tsv"
    att_map.write_text("#file\tsha256\tbytes\tmail_date\tsubject\toriginal_name\tmail_path\n"
                       "0123abcd.pdf\tff\t1\t2009-01-02 10:00:00\tScan\tscan.pdf\t/eml/a.eml\n"
                       "4567ef01.jpg\tee\t1\t2009-01-02 10:00:00\tScan\tphoto.jpg\t/eml/a.eml\n"
                       "89ab0000.doc\tdd\t1\t2009-01-03 10:00:00\tLetter\tletter.doc\t/eml/b.eml\n", "utf-8")
    monkeypatch.setattr(ocr, "choose_backend", lambda *a, **k: FakeBackend(pages=1))
    monkeypatch.chdir(tmp_path)
    out = tmp_path / "o.tsv"
    assert ocr.main(["--list", str(att_map), "--out", str(out)]) == 1  # files are not next to the map
    err = capsys.readouterr().err
    assert "2 of 2 inputs not found" in err and "--base DIR" in err and not out.exists()
    assert "skipped 1 list rows that are not PDF or image (.doc 1)" in err
    assert ocr.main(["--list", str(att_map), "--base", str(atts), "--out", str(out)]) == 0
    rows = read_out(str(out))
    assert sorted(r[0] for r in rows) == [str(atts / "0123abcd.pdf"), str(atts / "4567ef01.jpg")]
    assert all(not r[3].startswith("ERROR") for r in rows)


def test_main_stdout_with_some_errors_exits_zero(tmp_path, monkeypatch, capsys) -> None:
    (tmp_path / "a.pdf").write_bytes(b"%PDF")
    monkeypatch.setattr(ocr, "choose_backend", lambda *a, **k: FakeBackend(pages=1))
    assert ocr.main([str(tmp_path / "a.pdf"), str(tmp_path / "gone.pdf")]) == 0
    assert "1 error rows" in capsys.readouterr().err


@pytest.mark.skipif(not HAS_TESSERACT, reason="tesseract/pdftoppm not installed")
def test_tesseract_end_to_end_upside_down(scans: dict, tmp_path) -> None:
    paths = [scans["down_png"], scans["down_pdf"]]
    out = tmp_path / "ocr.tsv"
    assert ocr.main(paths + ["--backend", "tesseract", "--out", str(out)]) == 0
    rows = {r[0]: r[3] for r in read_out(str(out))}
    assert all("INVOICE 4711 ACME" in rows[p] for p in paths)


def test_rotate_pgm_180(tmp_path) -> None:
    src = tmp_path / "a.pgm"
    src.write_bytes(b"P5\n3 1\n255\n" + bytes([1, 2, 3]))
    assert ocr.rotate_pgm_180(str(src), str(tmp_path / "b.pgm"))
    assert (tmp_path / "b.pgm").read_bytes() == b"P5\n3 1\n255\n" + bytes([3, 2, 1])
    src.write_bytes(b"P5\n3 2\n255\n" + bytes([1, 2, 3]))  # short pixel data
    assert not ocr.rotate_pgm_180(str(src), str(tmp_path / "c.pgm"))
    src.write_bytes(b"P6\n1 1\n255\n" + bytes(3))
    assert not ocr.rotate_pgm_180(str(src), str(tmp_path / "c.pgm"))


@pytest.mark.skipif(not HAS_TESSERACT, reason="tesseract/pdftoppm not installed")
def test_tesseract_reread_keeps_degraded_upright_text(scans: dict, tmp_path) -> None:
    poor = bp.write_png(str(tmp_path / "poor.png"), bp.render_gray(str(scans["root"] / "three.pdf"), 1, 32))
    texts = []
    for min_conf in ("0", "60", "100"):
        out = tmp_path / f"o{min_conf}.tsv"
        assert ocr.main([poor, "--backend", "tesseract", "--out", str(out), "--min-conf", min_conf]) == 0
        texts.append(read_out(str(out))[0][3])
    assert texts[0] == texts[1] == texts[2]


@pytest.mark.skipif(not HAS_TESSERACT, reason="tesseract/pdftoppm not installed")
def test_mail_attachment_map_to_ocr_end_to_end(scans: dict, tmp_path, capsys) -> None:
    """Scans that arrived by e-mail: mail_tool.py attachments, then ocr.py --list MAP --base DIR."""
    from email.message import EmailMessage

    eml_dir, atts, maps = tmp_path / "eml", tmp_path / "atts", tmp_path / "maps"
    eml_dir.mkdir()
    maps.mkdir()
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = "alice@example.com", "bob@example.com", "Signed contract"
    msg["Date"] = "Mon, 02 Mar 2009 10:00:00 +0000"
    msg.set_content("Scan attached.")
    with open(scans["pdf"], "rb") as fh:
        msg.add_attachment(fh.read(), maintype="application", subtype="pdf", filename="scan.pdf")
    msg.add_attachment(b"\xd0\xcf\x11\xe0 legacy", maintype="application", subtype="msword",
                       filename="letter.doc")
    (eml_dir / "000001.eml").write_bytes(bytes(msg))
    scripts = os.path.dirname(ocr.__file__)
    att_map = maps / "atts-map.tsv"
    proc = subprocess.run([sys.executable, "-I", os.path.join(scripts, "mail_tool.py"), "attachments",
                           "--root", str(eml_dir), "--outdir", str(atts), "--map", str(att_map)],
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    out = tmp_path / "atts-ocr.tsv"
    code = ocr.main(["--list", str(att_map), "--base", str(atts), "--backend", "tesseract",
                     "--out", str(out)])
    assert code == 0
    rows = read_out(str(out))
    assert len(rows) == 2 and all(r[0].startswith(str(atts)) and r[0].endswith(".pdf") for r in rows)
    assert "INVOICE 4711 ACME" in rows[0][3] or "INVOICE 4711 ACME" in rows[1][3]
    assert "(.doc 1)" in capsys.readouterr().err


def test_main_with_empty_list_writes_header_only_output(tmp_path, capsys) -> None:
    """An empty to-ocr list still leaves a valid output that hits.py --textless can read."""
    import hits

    listing = tmp_path / "to-ocr.txt"
    listing.write_text("", "utf-8")
    out = tmp_path / "ocr.tsv"
    assert ocr.main(["--list", str(listing), "--out", str(out)]) == 0
    assert "nothing to do" in capsys.readouterr().err
    assert out.read_text("utf-8") == tsv.header(ocr.COLUMNS)
    assert hits.main([str(out), "--textless", "40"]) == 0
