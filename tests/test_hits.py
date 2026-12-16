"""Tests for hits.py."""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

import pytest

import hits
from lwds import textnorm, tsv

OCR_ROWS = [
    ("/scans/a.pdf", 1, 40, "Cover page of the 1nspecti0n report"),
    ("/scans/a.pdf", 2, 3, "..."),
    ("/scans/a.pdf", 3, 60, "Please read: inspection of the lease done by ACME"),
    ("/scans/b.tif", 0, 30, "ERROR: cannot decode image"),
    ("/scans/c.jpg", 1, 0, ""),
]
MAIL_COLUMNS = ("date_utc", "from", "to", "cc", "subject", "hits", "attachments", "size", "path")
MAIL_ROWS = [
    ("2004-03-10 12:00:00", "Alice <alice@example.com>", "bob@example.com", "", "Lease contract draft",
     "lease", "contract.doc (1200)", "3000", "/mail/0001.eml"),
    ("2004-03-11 09:00:00", "Bob <bob@example.com>", "alice@example.com", "", "Lunch", "", "", "500",
     "/mail/0002.eml"),
]


def write_tsv(path: Path, columns, rows) -> str:
    with open(path, "w", encoding="utf-8") as out:
        out.write(tsv.header(columns))
        tsv.write_rows(out, rows)
    return str(path)


@pytest.fixture
def ocr(tmp_path: Path) -> str:
    return write_tsv(tmp_path / "ocr.tsv", ("path", "page", "chars", "text"), OCR_ROWS)


@pytest.fixture
def mail(tmp_path: Path) -> str:
    return write_tsv(tmp_path / "mail.tsv", MAIL_COLUMNS, MAIL_ROWS)


def test_detect_layout():
    assert hits.detect_layout("#path\tpage\tchars\ttext").kind == "ocr"
    assert hits.detect_layout("#path\tpage\tmatch\tcontext\n").kind == "hits"
    mail_layout = hits.detect_layout("#" + "\t".join(MAIL_COLUMNS))
    assert mail_layout.kind == "mail" and mail_layout.path_col == 8 and mail_layout.title_cols == (0, 1, 4)
    assert hits.detect_layout(None).kind == "generic"


def test_ocr_is_fuzzy_by_default_and_grouped(ocr, capsys):
    assert hits.main([ocr, "-t", "inspection"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("== /scans/a.pdf  (2 hits)")
    assert "p1 [inspection]" in out and "p3 [inspection]" in out
    assert hits.main([ocr, "-t", "inspection", "--exact"]) == 0
    assert "(1 hits)" in capsys.readouterr().out


def test_exclude_drops_only_overlapping_hits(ocr, capsys):
    assert hits.main([ocr, "-t", "lease", "--exclude", "please"]) == 0
    captured = capsys.readouterr()
    assert "(1 hits)" in captured.out and "p3 [lease]" in captured.out
    assert "1 hits dropped by --exclude" in captured.err


def test_exclude_keeps_real_hit_next_to_excluded_word(tmp_path, capsys):
    rows = [("2004-03-10 12:00:00", "Alice <alice@example.com>", "", "", "Please find the lease attached", "",
             "lease.pdf (100)", "1", "/mail/0003.eml")]
    path = write_tsv(tmp_path / "idx.tsv", MAIL_COLUMNS, rows)
    assert hits.main([path, "-t", "lease", "--exclude", "please"]) == 0
    assert "(2 hits)" in capsys.readouterr().out


def test_all_with_terms_that_share_a_prefix(tmp_path, capsys):
    rows = [("2004-03-10 12:00:00", "a@example.com", "", "", "contract renewal", "", "", "1", "/mail/0004.eml")]
    path = write_tsv(tmp_path / "idx.tsv", MAIL_COLUMNS, rows)
    assert hits.main([path, "-t", "contract,contract renewal", "--all"]) == 0
    assert "/mail/0004.eml" in capsys.readouterr().out


def test_mail_index_grouped_with_date_sender_subject(mail, capsys):
    assert hits.main([mail, "-t", "contract"]) == 0
    out = capsys.readouterr().out
    assert "== 2004-03-10 12:00:00 | Alice <alice@example.com> | Lease contract draft  (2 hits)" in out
    assert "   /mail/0001.eml" in out and "Lunch" not in out


def test_all_terms_and_tsv_output(mail, ocr, capsys):
    assert hits.main([mail, ocr, "-t", "lease", "-t", "acme", "--all", "--tsv"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "#path\tpage\tmatch\tcontext"
    assert {line.split("\t")[0] for line in lines[1:]} == {"/scans/a.pdf"}


def test_generic_tsv_and_max_per_file(tmp_path, capsys):
    path = tmp_path / "any.tsv"
    path.write_text("x\tkeyword " + "a " * 60 + "keyword " + "b " * 60 + "keyword three\n")
    assert hits.main([str(path), "-t", "keyword", "--max-per-file", "1"]) == 0
    out = capsys.readouterr().out
    assert "== x  (3 hits)" in out and "... 2 more" in out


def test_textless_lists_pages_and_errors(ocr, capsys):
    assert hits.main([ocr, "--textless", "10"]) == 0
    out = capsys.readouterr().out
    assert "/scans/a.pdf\t2\t3" in out and "/scans/c.jpg\t1\t0" in out
    assert out.index("== OCR errors") < out.index("/scans/b.tif")


def test_textless_rejects_other_layouts(mail, capsys):
    assert hits.main([mail, "--textless", "10"]) == 2


def test_usage_errors(ocr, tmp_path, capsys):
    with pytest.raises(SystemExit):
        hits.main([ocr])
    with pytest.raises(SystemExit):
        hits.main([ocr, "-t", "x", "--all", "--follow"])
    assert hits.main([str(tmp_path / "missing.tsv"), "-t", "x"]) == 1
    assert hits.main([ocr, "-t", "re:(bad"]) == 2


def test_tail_reads_only_complete_lines(tmp_path):
    path = tmp_path / "grow.tsv"
    path.write_bytes(b"#path\tpage\tchars\ttext\n/a.pdf\t1\t5\thello\n/a.pdf\t2\t5\twor")
    tail = hits.TsvTail(str(path))
    assert [r[3] for r in tail.read_rows()] == ["hello"]
    with open(path, "ab") as out:
        out.write(b"ld\n")
    assert [r[3] for r in tail.read_rows()] == ["world"]
    assert tail.layout is not None and tail.layout.kind == "ocr"
    assert list(hits.TsvTail(str(tmp_path / "nope")).read_rows()) == []


def test_follow_until_sentinel(tmp_path, capsys):
    path = tmp_path / "ocr.tsv"
    sentinel = tmp_path / "ocr.done"
    path.write_text("#path\tpage\tchars\ttext\n")
    calls = []

    def fake_sleep(seconds):
        calls.append(seconds)
        with open(path, "a", encoding="utf-8") as out:
            out.write(f"/s{len(calls)}.pdf\t1\t20\tthe inspecti0n result\n")
        if len(calls) == 2:
            sentinel.write_text("")

    argv = [str(path), "-t", "inspection", "--follow", "--interval", "0.5", "--sentinel", str(sentinel)]
    assert hits.main(argv, sleep=fake_sleep) == 0
    out = capsys.readouterr()
    assert "/s1.pdf p1 [inspection]" in out.out and "/s2.pdf" in out.out
    assert calls == [0.5, 0.5] and "follow ended (2 hits)" in out.err


def test_follow_timeout_and_tsv(tmp_path, capsys):
    path = tmp_path / "late.tsv"  # created later by the OCR job
    ticks = iter([0.0, 0.0, 5.0, 11.0])
    args = argparse.Namespace(sentinel=None, timeout=10, interval=1, context=20, tsv=True)
    terms = textnorm.compile_terms(["x"])
    count = hits.follow([hits.TsvTail(str(path))], lambda layout: terms, None, args, sys.stdout,
                        sleep=lambda s: None, clock=lambda: next(ticks))
    assert count == 0 and "--timeout reached" in capsys.readouterr().err


def test_follow_keyboard_interrupt(ocr, capsys):
    def interrupt(seconds):
        raise KeyboardInterrupt
    assert hits.main([ocr, "-t", "lease", "--follow", "--interval", "1"], sleep=interrupt) == 0
    assert "follow ended (-1 hits)" in capsys.readouterr().err


def test_help_runs_isolated():
    script = os.path.join(os.path.dirname(hits.__file__), "hits.py")
    proc = subprocess.run([sys.executable, "-I", script, "--help"], capture_output=True, text=True, check=False)
    assert proc.returncode == 0 and "mail-index.tsv" in proc.stdout


def test_last_line_without_newline_is_read_when_not_following(tmp_path, capsys):
    path = tmp_path / "ocr.tsv"
    path.write_bytes(b"#path\tpage\tchars\ttext\n/a.pdf\t1\t9\tfinal inspection")
    assert hits.main([str(path), "-t", "inspection"]) == 0
    assert "/a.pdf" in capsys.readouterr().out


def test_grouped_output_folds_hits_of_one_passage(tmp_path, capsys):
    ocr = tmp_path / "ocr.tsv"
    sentence = "Termo de vistoria do imovel: a vistoria foi feita e o termo de vistoria assinado."
    ocr.write_text("#path\tpage\tchars\ttext\n"
                   f"scan.pdf\t1\t500\t{sentence} " + "x " * 200 + "vistoria final\n"
                   f"scan.pdf\t2\t80\t{sentence}\n")
    assert hits.main([str(ocr), "-t", "vistoria,termo de vistoria"]) == 0
    captured = capsys.readouterr()
    lines = [line for line in captured.out.splitlines() if line.startswith("   p")]
    assert len(lines) == 3  # p1 sentence, p1 far hit, p2 sentence
    assert lines[0].startswith("   p1 [termo de vistoria, vistoria]") and "(+4 nearby)" in lines[0]
    assert "nearby" not in lines[1] and lines[2].startswith("   p2 ")
    assert "11 hits in 1 files/mails (3 lines shown" in captured.err
    assert hits.main([str(ocr), "-t", "vistoria", "--tsv"]) == 0
    assert len(capsys.readouterr().out.splitlines()) == 1 + 7  # --tsv keeps every hit


def test_text_hits_rows_with_overlapping_context_fold(tmp_path, capsys):
    text = "the lease contract of ACME was signed by Alice and Bob on the first day of March in Springfield"
    rows = [text[0:70], text[5:80], text[12:95], "an unrelated lease line about something else entirely here"]
    path = tmp_path / "text-hits.tsv"
    path.write_text("#path\tpage\tmatch\tcontext\n" + "".join(f"a.doc\t\tlease\t{r}\n" for r in rows))
    assert hits.main([str(path), "-t", "lease,contract,signed"]) == 0
    out = capsys.readouterr().out
    assert out.count("\n   [") == 2 and "nearby" in out


def test_merge_nearby_keeps_pages_apart():
    a = hits.Hit("f", "1", "x", "ctx one", row=1, start=0, end=3)
    b = hits.Hit("f", "2", "x", "ctx one", row=2, start=0, end=3)
    assert len(hits.merge_nearby([a, b], 80)) == 2
    assert not hits._same_passage(hits.Hit("f", "", "x", "", row=-1), hits.Hit("f", "", "x", "", row=-1), 80)


def test_generic_rows_sharing_a_folder_are_not_folded(tmp_path, capsys):
    folder = "/Users/alice/Documents/Contracts and rentals of the ACME office building 2004/"
    inv = tmp_path / "inventory.tsv"
    inv.write_text("#state\tkind\tsize\tmtime_utc\tctime_utc\tref\tpath\n"
                   f"ok\tf\t1\t\t\t1\t{folder}lease draft.doc\n"
                   f"ok\tf\t1\t\t\t2\t{folder}lease signed.pdf\n")
    assert hits.main([str(inv), "-t", "lease"]) == 0
    out = capsys.readouterr().out
    assert "nearby" not in out and "draft.doc" in out and "signed.pdf" in out
