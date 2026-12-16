"""CLI tests for mail_tool.py (find, convert, index, show, attachments)."""
from __future__ import annotations

import os
import subprocess
import sys

import pytest

import builders_mail as bm
import mail_tool
from conftest import SCRIPTS
from lwds import mail, tsv

TOOL = os.path.join(SCRIPTS, "mail_tool.py")
VISTA = "/Users/Alice/AppData/Local/Microsoft"


def _rows(path) -> list:
    with tsv.open_text(str(path)) as fh:
        return list(tsv.read_rows(fh))


def test_help_runs_isolated() -> None:
    proc = subprocess.run([sys.executable, "-I", TOOL, "--help"], capture_output=True, text=True)
    assert proc.returncode == 0 and "mail_tool.py index --root" in proc.stdout
    proc = subprocess.run([sys.executable, "-I", TOOL, "attachments", "--help"],
                          capture_output=True, text=True)
    assert proc.returncode == 0 and "--min-image-bytes" in proc.stdout


def test_find_from_inventory(tmp_path, capsys) -> None:
    inv = tmp_path / "files.tsv"
    inv.write_text(
        "#state\tkind\tsize\tmtime_utc\tctime_utc\tref\tpath\n"
        f"ok\tf\t500000\t2010-01-01 00:00:00\t\t1\t{VISTA}/Outlook/alice.pst\n"
        f"del\tf\t900\t2009-01-01 00:00:00\t\t2\t{VISTA}/Windows Live Mail/ACME/Inbox/a.eml\n"
        "ok\tf\t1\t\t\t3\t/Windows/win.ini\n")
    out = tmp_path / "stores.tsv"
    assert mail_tool.main(["find", "--inventory", str(inv), "--out", str(out)]) == 0
    table = capsys.readouterr().out
    assert "Windows Live Mail" in table and "alice.pst" in table
    rows = _rows(out)
    assert [r[0] for r in rows] == ["Outlook", "Windows Live Mail"]
    assert rows[1][4:7] == ["1", "900", "1"]
    assert out.read_text().startswith("#" + "\t".join(mail.STORE_COLUMNS))


def test_find_root_to_stdout_and_usage_errors(tmp_path, capsys) -> None:
    (tmp_path / "Inbox.dbx").write_bytes(bm.dbx([bm.simple_eml("a")]))
    assert mail_tool.main(["find", "--root", str(tmp_path), "--out", "-"]) == 0
    captured = capsys.readouterr()
    assert captured.out.startswith("#client") and "Outlook Express" in captured.err
    assert mail_tool.main(["find"]) == 2
    assert mail_tool.main(["find", "--root", "x", "--inventory", "y"]) == 2


def _store_folder(tmp_path):
    """Return a folder with one store of every supported and unsupported kind."""
    src = tmp_path / "copies"
    tb = src / "Thunderbird" / "Mail" / "Local Folders"
    tb.mkdir(parents=True)
    (src / "Inbox.dbx").write_bytes(bm.dbx([bm.simple_eml("dbx one"), bm.simple_eml("dbx two")]))
    (src / "Folders.dbx").write_bytes(bm.dbx([], folders=True))
    (tb / "Sent").write_bytes(bm.mbox([bm.simple_eml("tb sent")]))
    (tb / "Sent.msf").write_bytes(b"// <!-- <mdb:mork:z v=\"1.4\"/> -->")
    (tb / "README").write_bytes(b"not a mailbox")
    (tb / "Mr. Smith").write_bytes(bm.mbox([bm.simple_eml("dotted folder")]))
    (tb / "Mr. Smith.msf").write_bytes(b"// mork")
    (src / "In.mbx").write_bytes(bm.mbox([bm.simple_eml("eudora")],
                                         sep=b"From ???@??? Thu Jan 05 10:00:00 2006"))
    (src / "Old.mbx").write_bytes(b"JMF6" + b"\x00" * 64)
    (src / "item.msg").write_bytes(bm.msg_file())
    (src / "broken.msg").write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 8)
    return src


def test_convert_folder_and_resume(tmp_path, capsys, monkeypatch) -> None:
    monkeypatch.setattr(mail.deps, "which", lambda tool: None)
    src = _store_folder(tmp_path)
    (src / "archive.pst").write_bytes(b"!BDN" + b"\x00" * 64)
    out = tmp_path / "eml"
    assert mail_tool.main(["convert", str(src), "--outdir", str(out)]) == 1
    captured = capsys.readouterr()
    assert "readpst not found" in captured.err and "broken.msg" in captured.err
    log = {os.path.basename(r[0]): r for r in _rows(out / "convert-log.tsv")}
    assert log["Inbox.dbx"][2] == "2"
    assert log["Folders.dbx"][1] == "dbx-folders"
    assert log["Sent"][2] == "1" and log["In.mbx"][2] == "1"
    assert log["Old.mbx"][1] == "unsupported" and log["item.msg"][2] == "1"
    assert log["archive.pst"][4] == "1" and "README" not in log and "Sent.msf" not in log
    assert log["Mr. Smith"][2] == "1"
    emls = list(mail.iter_mail_files([str(out)]))
    assert len(emls) == 6
    assert mail_tool.main(["convert", str(src / "Inbox.dbx"), str(src / "item.msg"),
                           str(src / "In.mbx"), "--outdir", str(out)]) == 0
    assert capsys.readouterr().out.count("already converted") == 3


def test_failed_pst_is_retried(tmp_path, capsys, monkeypatch) -> None:
    (tmp_path / "a.pst").write_bytes(b"!BDN" + b"\x00" * 64)
    failed = mail.ConvertResult("a.pst", "pst", errors=1, note="exit 1")
    monkeypatch.setattr(mail, "convert_pst", lambda src, out: (os.makedirs(out, exist_ok=True),
                                                               failed)[1])
    args = ["convert", str(tmp_path / "a.pst"), "--outdir", str(tmp_path / "o")]
    assert mail_tool.main(args) == 1
    assert mail_tool.main(args) == 1
    captured = capsys.readouterr()
    assert "already converted" not in captured.out
    assert "1 store(s) failed" in captured.err


def test_convert_eml_and_unknown_files(tmp_path, capsys) -> None:
    (tmp_path / "a.eml").write_bytes(bm.simple_eml("x"))
    (tmp_path / "b.bin").write_bytes(b"random")
    rc = mail_tool.main(["convert", str(tmp_path / "a.eml"), str(tmp_path / "b.bin"),
                         "--outdir", str(tmp_path / "o"), "--log", str(tmp_path / "log.tsv")])
    assert rc == 0
    out = capsys.readouterr().out
    assert "index it directly" in out and "not a mail store" in out


def test_convert_unexpected_error_is_reported(tmp_path, capsys, monkeypatch) -> None:
    (tmp_path / "x.dbx").write_bytes(bm.dbx([bm.simple_eml("a")]))
    monkeypatch.setattr(mail, "convert_dbx", lambda *a: (_ for _ in ()).throw(KeyError("boom")))
    assert mail_tool.main(["convert", str(tmp_path / "x.dbx"), "--outdir",
                           str(tmp_path / "o")]) == 1
    assert "KeyError" in capsys.readouterr().err


@pytest.fixture()
def mail_dir(tmp_path):
    """Folder with a few .eml files and one .msg."""
    root = tmp_path / "mails"
    root.mkdir()
    (root / "1.eml").write_bytes(bm.eml_pdf_qp())
    (root / "2.EML").write_bytes(bm.eml_html_only())
    big = b"\xff\xd8" + b"J" * 50000
    (root / "3.eml").write_bytes(bm.eml_nested(big, b"P" * 10, bm.tnef([("r.pdf", b"%PDF r")])))
    (root / "4.msg").write_bytes(bm.msg_file())
    return root


@pytest.mark.parametrize("workers", ["1", "2"])
def test_index_with_terms_and_resume(mail_dir, tmp_path, capsys, workers: str) -> None:
    out = tmp_path / "idx.tsv"
    args = ["index", "--root", str(mail_dir), "--terms", "contrato,reuniao", "re:planta\\s+t",
            "--out", str(out), "--workers", workers, "--progress-every", "1"]
    assert mail_tool.main(args) == 0
    rows = {os.path.basename(r[8]): r for r in _rows(out)}
    assert len(rows) == 4
    assert rows["1.eml"][5] == "contrato" and rows["1.eml"][4] == "Orçamento anual da ACME"
    assert rows["2.EML"][5] == "reuniao"
    assert rows["3.eml"][5] == "re:planta\\s+t"
    assert rows["4.msg"][5] == "contrato"
    assert mail_tool.main(args) == 0
    assert len(_rows(out)) == 4
    assert "0 mails to index (4 already" in capsys.readouterr().err


def test_index_list_terms_file_and_errors(mail_dir, tmp_path, capsys) -> None:
    lst = tmp_path / "list.txt"
    lst.write_text(str(mail_dir / "1.eml") + "\n\n")
    terms = tmp_path / "terms.txt"
    terms.write_text("# comment\nanual\n")
    out = tmp_path / "idx.tsv"
    assert mail_tool.main(["index", "--list", str(lst), "--terms-file", str(terms), "--fuzzy",
                           "--out", str(out)]) == 0
    assert _rows(out)[0][5] == "anual"
    assert mail_tool.main(["index", "--out", str(out)]) == 2
    assert mail_tool.main(["index", "--list", str(lst), "--terms", "re:(", "--out",
                           str(out)]) == 2
    assert "bad term" in capsys.readouterr().err


def test_show_eml_msg_and_missing(mail_dir, tmp_path, capsys) -> None:
    assert mail_tool.main(["show", str(mail_dir / "1.eml")]) == 0
    out = capsys.readouterr().out
    assert "Subject: Orçamento anual da ACME" in out and "Cc: ACME Finanças" in out
    assert "Message-ID: <a1@example.com>" in out and "Attachment: contrato.pdf" in out
    assert "Preço: € 100" in out
    assert mail_tool.main(["show", str(mail_dir / "4.msg"), "--max-chars", "6"]) == 0
    out = capsys.readouterr().out
    assert "Please\n[..." in out and "To: Bob <bob@example.com>" in out
    assert mail_tool.main(["show", str(tmp_path / "missing.eml")]) == 1


def test_attachments_extract_dedup_and_resume(mail_dir, tmp_path, capsys) -> None:
    outdir, amap = tmp_path / "atts", tmp_path / "map.tsv"
    (mail_dir / "5.eml").write_bytes(bm.eml_pdf_qp())  # same PDF again
    (mail_dir / "6.msg").write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")
    args = ["attachments", "--root", str(mail_dir), "--outdir", str(outdir), "--map", str(amap),
            "--progress-every", "1"]
    assert mail_tool.main(args) == 0
    err = capsys.readouterr().err
    assert "skipped small images (<10000 B) 1" in err and "errors 1" in err
    assert "unnamed.png (10 B)" in err
    rows = _rows(amap)
    pdf_rows = [r for r in rows if r[5] == "contrato.pdf"]
    assert {os.path.basename(r[6]) for r in pdf_rows} == {"1.eml", "5.eml", "4.msg"}  # host paths
    assert len({r[0] for r in pdf_rows if r[2] == str(len(bm.PDF_BYTES))}) == 1
    files = set(os.listdir(outdir))
    assert {r[0] for r in rows} == files
    assert mail_tool.main(args) == 0
    assert len(_rows(amap)) == len(rows)
    assert "resumed past 4" in capsys.readouterr().err  # mails without attachments are re-read


def test_attachments_ext_filter_and_usage(mail_dir, tmp_path, capsys) -> None:
    lst = tmp_path / "l.txt"
    lst.write_text(str(mail_dir / "3.eml") + "\n")
    amap = tmp_path / "m.tsv"
    assert mail_tool.main(["attachments", "--list", str(lst), "--outdir", str(tmp_path / "a"),
                           "--map", str(amap), "--ext", ".PDF, doc", "--min-image-bytes", "0"]) == 0
    assert sorted(r[5] for r in _rows(amap)) == ["planta térreo.doc", "winmail.dat/r.pdf"]
    assert mail_tool.main(["attachments", "--outdir", "x", "--map", "y"]) == 2


def test_attachments_all_failed_returns_1(tmp_path) -> None:
    bad = tmp_path / "bad.msg"
    bad.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")
    assert mail_tool.main(["attachments", "--root", str(bad), "--outdir", str(tmp_path / "a"),
                           "--map", str(tmp_path / "m.tsv")]) == 1


def test_main_reports_os_errors(tmp_path, capsys) -> None:
    assert mail_tool.main(["find", "--inventory", str(tmp_path / "missing.tsv")]) == 1
    assert "error:" in capsys.readouterr().err


# ---------------------------------------------------------------- review regressions

def test_convert_damaged_dbx_signature_through_cli(tmp_path, capsys) -> None:
    damaged = bytearray(bm.dbx([bm.simple_eml("one"), bm.simple_eml("two")]))
    damaged[0:8] = b"\x00" * 8
    (tmp_path / "Inbox.dbx").write_bytes(bytes(damaged))
    assert mail_tool.main(["convert", str(tmp_path / "Inbox.dbx"), "--outdir",
                           str(tmp_path / "o")]) == 0
    out = capsys.readouterr().out
    assert out.startswith("dbx") and "      2 msgs      0 frags" in out and "no DBX signature" in out


def test_convert_readpst_failure_exits_1(tmp_path, capsys, monkeypatch) -> None:
    (tmp_path / "a.pst").write_bytes(b"!BDN" + b"\x00" * 64)
    monkeypatch.setattr(mail.deps, "which", lambda tool: "/bin/readpst" if tool == "readpst" else None)
    monkeypatch.setattr(mail.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(
        cmd, 1, b"", b"readpst: cannot open pst"))
    assert mail_tool.main(["convert", str(tmp_path / "a.pst"), "--outdir",
                           str(tmp_path / "o")]) == 1
    assert "cannot open pst" in capsys.readouterr().out


def test_convert_writes_and_reports_dbx_fragments(tmp_path, capsys) -> None:
    (tmp_path / "del.dbx").write_bytes(bm.dbx([bm.simple_eml("kept")],
                                              fragments=[b"\x00\x00tail of a deleted lease contract"]))
    out = tmp_path / "o"
    assert mail_tool.main(["convert", str(tmp_path / "del.dbx"), "--outdir", str(out)]) == 0
    assert "1 frags" in capsys.readouterr().out
    idx = tmp_path / "i.tsv"
    assert mail_tool.main(["index", "--root", str(out), "--terms", "lease contract", "--out",
                           str(idx), "--workers", "1"]) == 0
    assert [r[5] for r in _rows(idx)].count("lease contract") == 1
    assert mail_tool.main(["convert", str(tmp_path / "del.dbx"), "--outdir",
                           str(tmp_path / "o2"), "--skip-fragments"]) == 0
    assert "not written" in capsys.readouterr().out


def test_index_refuses_resume_with_other_terms(tmp_path, capsys) -> None:
    (tmp_path / "m").mkdir()
    (tmp_path / "m" / "a.eml").write_bytes(bm.simple_eml("x", "pay the lease"))
    out = str(tmp_path / "s.tsv")
    base = ["index", "--root", str(tmp_path / "m"), "--out", out, "--workers", "1"]
    assert mail_tool.main(base + ["--terms", "invoice"]) == 0
    assert mail_tool.main(base + ["--terms", "lease"]) == 2
    assert mail_tool.main(base + ["--terms", "invoice", "--fuzzy"]) == 2
    assert "other options" in capsys.readouterr().err
    assert mail_tool.main(base + ["--terms", "invoice"]) == 0
    os.remove(out + mail_tool.PARAMS_SUFFIX)
    assert mail_tool.main(base + ["--terms", "invoice"]) == 2
    assert "unknown" in capsys.readouterr().err


def test_attachments_refuses_resume_with_other_filters(mail_dir, tmp_path, capsys) -> None:
    base = ["attachments", "--root", str(mail_dir / "1.eml"), "--outdir", str(tmp_path / "a"),
            "--map", str(tmp_path / "m.tsv")]
    assert mail_tool.main(base + ["--ext", "pdf"]) == 0
    assert mail_tool.main(base + ["--ext", "pdf,doc"]) == 2
    assert mail_tool.main(base + ["--ext", "PDF", "--min-image-bytes", "0"]) == 2
    assert mail_tool.main(base + ["--ext", ".PDF"]) == 0
    assert "resumed past 1" in capsys.readouterr().err


def test_list_and_terms_files_with_bom_and_crlf(tmp_path) -> None:
    (tmp_path / "b").mkdir()
    mail_path = tmp_path / "b" / "m1.eml"
    mail_path.write_bytes(bm.simple_eml("invoice here", "pay the invoice"))
    lst = tmp_path / "list.txt"
    lst.write_bytes(b"\xef\xbb\xbf" + str(mail_path).encode() + b"\r\n\r\n")
    terms = tmp_path / "terms.txt"
    terms.write_bytes(b"\xef\xbb\xbfinvoice\r\npay\r\n")
    out = tmp_path / "i.tsv"
    assert mail_tool.main(["index", "--list", str(lst), "--terms-file", str(terms), "--out",
                           str(out), "--workers", "1"]) == 0
    rows = _rows(out)
    assert len(rows) == 1 and rows[0][5] == "invoice,pay" and rows[0][8] == str(mail_path)


def test_show_damaged_msg_is_an_error_not_a_traceback(tmp_path, capsys) -> None:
    data = bm.msg_file()
    for size in (700, 512):
        (tmp_path / "t.msg").write_bytes(data[:size])
        assert mail_tool.main(["show", str(tmp_path / "t.msg")]) == 1
        assert "damaged compound file" in capsys.readouterr().err


def test_progress_every_must_be_positive(tmp_path, capsys) -> None:
    with pytest.raises(SystemExit) as exc:
        mail_tool.main(["index", "--root", str(tmp_path), "--out", str(tmp_path / "i.tsv"),
                        "--progress-every", "0"])
    assert exc.value.code == 2 and "integer >= 1" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        mail_tool.main(["attachments", "--root", str(tmp_path), "--outdir", str(tmp_path),
                        "--map", str(tmp_path / "m.tsv"), "--progress-every", "x"])


def test_index_resume_repairs_partial_last_line(tmp_path, capsys) -> None:
    (tmp_path / "m").mkdir()
    for name in ("a", "b"):
        (tmp_path / "m" / f"{name}.eml").write_bytes(bm.simple_eml(name))
    out = tmp_path / "i.tsv"
    args = ["index", "--root", str(tmp_path / "m"), "--out", str(out), "--workers", "1"]
    assert mail_tool.main(args) == 0
    out.write_bytes(out.read_bytes()[:-30])
    assert mail_tool.main(args) == 0
    assert "partial last line" in capsys.readouterr().err
    rows = _rows(out)
    assert len(rows) == 2 and all(len(r) == len(mail.INDEX_COLUMNS) for r in rows)
    out.write_bytes(b"#date")
    mail_tool._repair_tail(str(out))
    assert out.read_bytes() == b""
    assert mail_tool._check_params("-", {}, True) is None


def test_show_prints_notes_for_rtf_only_msg(tmp_path, capsys) -> None:
    tree = bm.msg_tree("rtf only", "", ("a.bin", b"1"), embedded=False)
    del tree["__substg1.0_1000001F"]
    tree["__substg1.0_10090102"] = b"\x00" * 32
    (tmp_path / "r.msg").write_bytes(bm.cfb(tree))
    assert mail_tool.main(["show", str(tmp_path / "r.msg")]) == 0
    assert "Note: compressed RTF body not decoded" in capsys.readouterr().out


def test_find_table_shows_store_notes(tmp_path, capsys) -> None:
    wlm = "/Users/alice/AppData/Local/Microsoft/Windows Live Mail"
    inv = tmp_path / "files.tsv"
    inv.write_text("#state\tkind\tsize\tmtime_utc\tctime_utc\tref\tpath\n"
                   f"ok\tf\t65536\t2011-03-01 00:00:00\t\t1\t{wlm}/Mail.MSMessageStore\n"
                   f"ok\tf\t40000\t2011-03-01 00:00:00\t\t2\t/Users/alice/OE/Inbox.dbx\n")
    assert mail_tool.main(["find", "--inventory", str(inv)]) == 0
    table = capsys.readouterr().out
    assert "Mail.MSMessageStore  (ESE index only; the messages are the .eml files)" in table
    assert "~10" in table and "rough guess from the file size" in table


def test_find_root_counts_dbx_and_mbox_exactly(tmp_path, capsys) -> None:
    oe = tmp_path / "Outlook Express"
    oe.mkdir()
    (oe / "Inbox.dbx").write_bytes(bm.dbx([bm.simple_eml(f"m{i}") for i in range(7)]))
    tb = tmp_path / "Thunderbird" / "Profiles" / "x.default" / "Mail" / "Local Folders"
    tb.mkdir(parents=True)
    (tb / "Archives").write_bytes(bm.mbox([bm.simple_eml(f"a{i}") for i in range(5)]))
    (tb / "Archives.msf").write_bytes(b"x")
    out = tmp_path / "stores.tsv"
    assert mail_tool.main(["find", "--root", str(tmp_path), "--out", str(out)]) == 0
    assert all(r[4].startswith("~") for r in _rows(out))  # no --count: nothing is read
    assert "rough guess" in capsys.readouterr().out
    assert mail_tool.main(["find", "--root", str(tmp_path), "--out", str(out), "--count"]) == 0
    counts = {os.path.basename(r[8]): r[4] for r in _rows(out)}
    assert counts == {"Inbox.dbx": "7", "Archives": "5"}
    captured = capsys.readouterr()
    assert "rough guess" not in captured.out and "2 stores counted exactly" in captured.err
    assert mail_tool.main(["find", "--inventory", str(out), "--count"]) == 2


def test_count_messages_other_kinds_and_missing(tmp_path) -> None:
    (tmp_path / "Folders.dbx").write_bytes(bm.dbx([], folders=True))
    assert mail.count_messages(str(tmp_path / "Folders.dbx"), "dbx") == 0
    assert mail.count_messages(str(tmp_path / "Folders.dbx"), "pst") is None
    assert mail.count_messages(str(tmp_path / "missing.dbx"), "dbx") is None
    store = mail.Store("Outlook Express", "", "", "dbx", "/missing.dbx", messages="~3")
    assert mail.count_exact([store], str(tmp_path)) == 0 and store.messages == "~3"


def test_convert_eml_only_folder_says_nothing_to_convert(tmp_path, capsys) -> None:
    wlm = tmp_path / "Windows Live Mail" / "Inbox"
    wlm.mkdir(parents=True)
    for i in range(3):
        (wlm / f"{i}.eml").write_bytes(bm.simple_eml(f"s{i}"))
    (tmp_path / "Windows Live Mail" / "Mail.MSMessageStore").write_bytes(b"\x00" * 64)
    rc = mail_tool.main(["convert", str(tmp_path), "--outdir", str(tmp_path / "eml")])
    assert rc == 0
    err = capsys.readouterr().err
    assert "no stores need conversion; 3 .eml files are read directly" in err


def test_attachments_carry_the_mail_date_and_keep_small_tiffs(tmp_path, capsys) -> None:
    mails = tmp_path / "mails"
    mails.mkdir()
    (mails / "a.eml").write_bytes(bm.msg_attachment_eml("scan.tif", b"II*\x00" + b"\x00" * 3000,
                                                        "Thu, 17 Mar 2011 09:30:00 +0000"))
    (mails / "b.eml").write_bytes(bm.msg_attachment_eml("scan.tif", b"II*\x00" + b"\x00" * 3000,
                                                        "Mon, 14 Mar 2011 08:00:00 +0000"))
    (mails / "c.eml").write_bytes(bm.msg_attachment_eml("logo.png", b"\x89PNG" + b"\x00" * 900,
                                                        "Mon, 14 Mar 2011 08:00:00 +0000"))
    outdir, amap = tmp_path / "atts", tmp_path / "map.tsv"
    assert mail_tool.main(["attachments", "--root", str(mails), "--outdir", str(outdir),
                           "--map", str(amap)]) == 0
    files = os.listdir(outdir)
    assert len(files) == 1 and files[0].endswith(".tif")
    stamp = os.stat(outdir / files[0]).st_mtime
    assert stamp == mail.utc_timestamp("2011-03-14 08:00:00")  # the earlier of the two mails
    assert "logo.png (904 B)" in capsys.readouterr().err


@pytest.mark.parametrize(("min_bytes", "label"), [(10000, "skipped small images (<10000 B)"),
                                                  (0, "skipped small images (off)")])
def test_small_images_label(min_bytes: int, label: str) -> None:
    assert mail_tool._small_images_label(min_bytes) == label
