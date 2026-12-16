"""Tests for find_files.py."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

import find_files
from lwds import tsv

ROWS = [
    ("ok", "d", 0, "2004-01-01 00:00:00", "", "5", "/Users"),
    ("ok", "f", 1200, "2004-03-10 12:00:00", "2004-03-01 09:00:00", "10", "/Users/alice/Documents/Rental contract.doc"),
    ("del", "f", 900, "2005-06-01 08:00:00", "", "11", "/Users/alice/Desktop/c0ntract_scan.pdf"),
    ("ok", "f", 50, "2004-03-10 12:00:00", "", "12", "/Windows/System32/drivers/etc/hosts"),
    ("ok", "f", 70, "2004-03-10 12:00:00", "", "13", "/Program Files/Windows Mail/wab.exe"),
    ("ok", "f", 3000, "2006-01-01 00:00:00", "", "14",
     "/Users/alice/AppData/Local/Microsoft/Windows Live Mail/Inbox/msg001.eml"),
    ("ok", "f", 99999, "2006-01-02 00:00:00", "", "15",
     "/Users/alice/AppData/Local/Microsoft/Outlook/alice@example.com.ost"),
    ("ok", "f", 4000, "2006-01-03 00:00:00", "", "16",
     "/Users/alice/AppData/Local/Microsoft/Windows/Temporary Internet Files/Content.Outlook/AB12CD34/offer.pdf"),
    ("ok", "f", 10, "2006-01-03 00:00:00", "", "17",
     "/Users/alice/AppData/Local/Microsoft/Windows/Temporary Internet Files/Content.IE5/X1/ad.gif"),
    ("ok", "f", 5000, "2003-05-05 00:00:00", "", "18",
     "/Documents and Settings/bob/Local Settings/Application Data/Identities/{1234}/Microsoft/Outlook Express/Inbox.dbx"),
    ("ok", "f", 5000, "2003-05-05 00:00:00", "", "19",
     "/Documents and Settings/bob/Local Settings/Temporary Internet Files/OLK3F/invoice.doc"),
    ("ok", "f", 800, "", "", "20",
     "/Users/alice/AppData/Roaming/Thunderbird/Profiles/ab12.default/Mail/Local Folders/Inbox"),
    ("ok", "f", 600, "2001-01-01 00:00:00", "", "21", "/WINDOWS/Profiles/carol/Desktop/letter.wri"),
    ("ok", "f", 300, "2006-02-02 00:00:00", "", "22", "/$Recycle.Bin/S-1-5-21/$R1.docx"),
    ("ok", "f", 1, "2006-02-02 00:00:00", "", "0", "/$MFT"),
]


@pytest.fixture
def inventory(tmp_path: Path) -> str:
    path = tmp_path / "inv.tsv"
    with open(path, "w", encoding="utf-8") as out:
        out.write(tsv.header(find_files.INVENTORY_COLUMNS))
        tsv.write_rows(out, ROWS)
        out.write("broken line\n")
    return str(path)


def run(inventory: str, *args: str, capsys=None) -> list:
    assert find_files.main([inventory, *args]) == 0
    return capsys.readouterr().out.splitlines()


def test_name_terms_exact_and_fuzzy(inventory, capsys):
    assert run(inventory, "--name", "contract", capsys=capsys) == ["/Users/alice/Documents/Rental contract.doc"]
    fuzzy = run(inventory, "--name", "contract", "--fuzzy", capsys=capsys)
    assert "/Users/alice/Desktop/c0ntract_scan.pdf" in fuzzy and len(fuzzy) == 2


def test_group_mail_finds_stores_by_ext_and_location(inventory, capsys):
    out = run(inventory, "--group", "mail", capsys=capsys)
    assert any(p.endswith("msg001.eml") for p in out)
    assert any(p.endswith(".ost") for p in out) and any(p.endswith("Inbox.dbx") for p in out)
    assert any(p.endswith("Local Folders/Inbox") for p in out)
    assert any(p.endswith("Content.Outlook/AB12CD34/offer.pdf") for p in out)
    assert not any("wab.exe" in p for p in out)


def test_mail_store_labels():
    assert find_files.mail_store("/Users/a/AppData/Local/Microsoft/Windows Mail/Local Folders/x.eml") == \
        "Windows Mail (Vista)"
    assert find_files.mail_store("/Eudora/In.mbx") == "Eudora"
    assert find_files.mail_store("/Users/a/x.msg") == "Outlook .msg"
    assert find_files.mail_store("/Users/a/Documents/report.doc") is None
    assert find_files.mail_store_root("/Users/a/AppData/Local/Microsoft/Windows Live Mail/Inbox/1.eml") == \
        "/Users/a/AppData/Local/Microsoft/Windows Live Mail"
    assert find_files.mail_store_root("/x/archive.pst") == "/x/archive.pst"


def test_exclude_system_keeps_profiles_and_mail_caches(inventory, capsys):
    out = run(inventory, "--exclude-system", capsys=capsys)
    assert "/Windows/System32/drivers/etc/hosts" not in out
    assert "/Program Files/Windows Mail/wab.exe" not in out
    assert not any(p.endswith("ad.gif") for p in out)
    assert not any(p == "/$MFT" for p in out)
    assert any(p.endswith("Content.Outlook/AB12CD34/offer.pdf") for p in out)
    assert any(p.endswith("OLK3F/invoice.doc") for p in out)
    assert "/WINDOWS/Profiles/carol/Desktop/letter.wri" in out
    assert "/$Recycle.Bin/S-1-5-21/$R1.docx" in out
    assert find_files.main([inventory, "--exclude-system"]) == 0
    assert "dropped by system/recycle/path exclusions" in capsys.readouterr().err
    out = run(inventory, "--exclude-system", "--exclude-recycle", "--exclude-path", "\\Users\\alice\\Desktop",
              capsys=capsys)
    assert "/$Recycle.Bin/S-1-5-21/$R1.docx" not in out
    assert not any("Desktop/c0ntract" in p for p in out)


def test_time_window_and_ctime(inventory, capsys):
    out = run(inventory, "--group", "docs", "--since", "2004-03-10", "--until", "2004-03-10", capsys=capsys)
    assert out == ["/Users/alice/Documents/Rental contract.doc"]
    out = run(inventory, "--since", "2004-02-28 10:00", "--until", "2004-03-02", "--time", "ctime", capsys=capsys)
    assert out == ["/Users/alice/Documents/Rental contract.doc"]


def test_time_filter_reports_rows_without_time(inventory, capsys):
    assert find_files.main([inventory, "--since", "2000-01-01"]) == 0
    assert "no timestamp" in capsys.readouterr().err


def test_bad_time_is_usage_error(inventory):
    with pytest.raises(SystemExit) as exc:
        find_files.main([inventory, "--since", "March 2004"])
    assert exc.value.code == 2


def test_deleted_size_under_kind(inventory, capsys):
    assert run(inventory, "--deleted", "only", capsys=capsys) == ["/Users/alice/Desktop/c0ntract_scan.pdf"]
    assert "/Users/alice/Desktop/c0ntract_scan.pdf" not in run(inventory, "--deleted", "exclude", capsys=capsys)
    assert run(inventory, "--min-size", "90000", capsys=capsys)[0].endswith(".ost")
    assert len(run(inventory, "--max-size", "1", capsys=capsys)) == 1
    assert run(inventory, "--under", "/users/ALICE/documents", capsys=capsys) == [
        "/Users/alice/Documents/Rental contract.doc"]
    assert run(inventory, "--kind", "d", capsys=capsys) == ["/Users"]
    assert run(inventory, "--path", "identities", capsys=capsys)[0].endswith("Inbox.dbx")


def test_rows_root_and_out(inventory, capsys, tmp_path):
    rows = run(inventory, "--ext", ".DOC,wri", "--rows", capsys=capsys)
    assert rows[0].startswith("#state") and len(rows) == 4
    assert rows[1].split("\t")[5] == "10"
    out_file = tmp_path / "out.txt"
    assert find_files.main([inventory, "--ext", "wri", "--root", "/Volumes/OLD/", "--out", str(out_file)]) == 0
    assert out_file.read_text() == "/Volumes/OLD/WINDOWS/Profiles/carol/Desktop/letter.wri\n"
    assert "malformed" in capsys.readouterr().err


def test_summary_highlights_mail_and_profiles(inventory, capsys):
    text = "\n".join(run(inventory, "--summary", "--depth", "2", "--top", "3", capsys=capsys))
    assert "== mail stores" in text
    assert "Windows Live Mail: 1 files" in text and "Outlook PST/OST: 1 files" in text
    assert "Outlook Express DBX" in text and "Thunderbird" in text and "Outlook attachment cache" in text
    assert "alice" in text and "bob" in text and "carol" in text
    assert "/Users/alice" in text and "== years (mtime)" in text and "(no time)" in text
    assert "more (raise --top)" in text


def test_summary_without_mail(tmp_path, capsys):
    path = tmp_path / "inv.tsv"
    path.write_text(tsv.format_row(["ok", "f", "5", "", "", "", "/a.txt"]))
    text = "\n".join(run(str(path), "--summary", capsys=capsys))
    assert "none found" in text and "5 B" in text
    assert find_files._human(5 * 1024 ** 4) == "5.0 TB"


def test_missing_inventory_and_bad_regex(tmp_path, capsys):
    assert find_files.main([str(tmp_path / "missing.tsv")]) == 1
    inv = tmp_path / "inv.tsv"
    inv.write_text("")
    assert find_files.main([str(inv), "--name", "re:(bad"]) == 2


def test_parse_row_rejects_bad_size():
    assert find_files.parse_row(["ok", "f", "x", "", "", "", "/a"]) is None


def test_help_runs_isolated():
    script = os.path.join(os.path.dirname(find_files.__file__), "find_files.py")
    proc = subprocess.run([sys.executable, "-I", script, "--help"], capture_output=True, text=True, check=False)
    assert proc.returncode == 0 and "--group mail" in proc.stdout


MAIL_EDGE_ROWS = [
    ("ok", "f", 10, "2006-02-02 00:00:00", "", "", "/$Recycle.Bin/S-1-5-21/$R1.eml"),
    ("ok", "f", 10, "2006-02-02 00:00:00", "", "", "/Users/alice/Desktop/old/letter.eml"),
    ("ok", "f", 10, "2006-02-02 00:00:00", "", "", "/Users/alice/Desktop/new/letter.eml"),
    ("ok", "f", 10, "2006-02-02 00:00:00", "", "", "/Program Files/Python27/tcl/tcl8.5/msgs/pt.msg"),
    ("ok", "f", 10, "2006-02-02 00:00:00", "", "", "/Users/alice/AppData/Local/Dropbox/config.dbx"),
    ("ok", "f", 10, "2006-02-02 00:00:00", "", "", "/Arquivos de programas/Outlook Express/msoe.dll"),
    ("ok", "f", 10, "2006-02-02 00:00:00", "", "", "/Users/alice/olkfade/readme.txt"),
    ("ok", "f", 10, "2006-02-02 00:00:00", "", "", "/Program Files/Archive/old.pst"),
    ("ok", "f", 10, "2006-02-02 00:00:00", "", "", "/Documents and Settings/bob/Application Data/Microsoft/"
                                                    "Address Book/bob.wab"),
    ("ok", "f", 10, "2006-02-02 00:00:00", "", "",
     "/Documents and Settings/bob/Local Settings/Temporary Internet Files/Content.IE5/AB12/contract[1].pdf"),
    ("ok", "f", 10, "2006-02-02 00:00:00", "", "", "/Documents and Settings/bob/Local Settings/Temp/lease.doc"),
    ("ok", "f", 10, "2006-02-02 00:00:00", "", "", "/Documents and Settings/bob/Local Settings/Temp/setup.log"),
    ("ok", "f", 10, "2006-02-02 00:00:00", "", "", "/Users/alice/Documents/mail/a.eml"),
    ("ok", "f", 10, "2006-02-02 00:00:00", "", "", "/Users/alice/Documents/mail/b.eml"),
]


@pytest.fixture
def mail_inventory(tmp_path: Path) -> str:
    path = tmp_path / "mail-inv.tsv"
    with open(path, "w", encoding="utf-8") as out:
        out.write(tsv.header(find_files.INVENTORY_COLUMNS))
        tsv.write_rows(out, MAIL_EDGE_ROWS)
    return str(path)


def test_user_exclusions_also_drop_mail(mail_inventory, capsys):
    out = run(mail_inventory, "--group", "mail", "--exclude-path", "/Desktop/old/", "--exclude-recycle",
              capsys=capsys)
    assert "/Users/alice/Desktop/new/letter.eml" in out
    assert not any("Recycle" in p or "/Desktop/old/" in p for p in out)


def test_mail_labels_skip_program_folders_and_lookalikes():
    assert find_files.mail_store("/Program Files/Python27/tcl/tcl8.5/msgs/pt.msg") is None
    assert find_files.mail_store("/Users/alice/AppData/Local/Dropbox/config.dbx") is None
    assert find_files.mail_store("/Arquivos de programas/Outlook Express/msoe.dll") is None
    assert find_files.mail_store("/Users/alice/olkfade/readme.txt") is None
    assert find_files.mail_store("/Program Files/Archive/old.pst") == "Outlook PST/OST"
    assert find_files.mail_store("/Documents and Settings/bob/Local Settings/Temp/OLK12/x.doc") == \
        "Outlook attachment cache"
    assert find_files.mail_store("/x/bob.wab") == "Address books and Outlook autocomplete"


def test_exclude_system_keeps_opened_attachments(mail_inventory, capsys):
    out = run(mail_inventory, "--group", "docs", "--exclude-system", capsys=capsys)
    assert any(p.endswith("Content.IE5/AB12/contract[1].pdf") for p in out)
    assert any(p.endswith("Local Settings/Temp/lease.doc") for p in out)
    out = run(mail_inventory, "--exclude-system", capsys=capsys)
    assert not any(p.endswith("setup.log") for p in out) and not any(p.endswith("pt.msg") for p in out)


def test_summary_groups_loose_mail_by_folder(mail_inventory, capsys):
    text = "\n".join(run(mail_inventory, "--summary", capsys=capsys))
    assert "2  /Users/alice/Documents/mail" in text and "dirs not counted" in text
    assert "Address books and Outlook autocomplete: 1 files" in text and "mail_tool.py" in text
    assert "pt.msg" not in text.split("== user profiles")[0]


def test_crlf_inventory(tmp_path, capsys):
    path = tmp_path / "crlf.tsv"
    path.write_bytes((tsv.header(find_files.INVENTORY_COLUMNS) + tsv.format_row(ROWS[1])).replace(
        "\n", "\r\n").encode("utf-8"))
    assert run(str(path), "--ext", "doc", capsys=capsys) == ["/Users/alice/Documents/Rental contract.doc"]


def test_unwritable_out_is_a_clean_error(inventory, tmp_path, capsys):
    assert find_files.main([inventory, "--out", str(tmp_path / "missing" / "x.txt")]) == 1
    assert "find_files:" in capsys.readouterr().err


def test_pipeline_survives_a_narrow_console_code_page(tmp_path):
    path = tmp_path / "inv.tsv"
    path.write_text(tsv.header(find_files.INVENTORY_COLUMNS) +
                    tsv.format_row(["ok", "f", "1", "", "", "", "/Users/ałice/x.doc"]), encoding="utf-8")
    script = os.path.join(os.path.dirname(find_files.__file__), "find_files.py")
    env = dict(os.environ, PYTHONIOENCODING="cp1252")
    proc = subprocess.run([sys.executable, script, str(path)], capture_output=True, env=env, check=False)
    assert proc.returncode == 0 and proc.stdout.decode("utf-8") == "/Users/ałice/x.doc\n"


def test_program_folder_gate_only_covers_msg_and_dbx(tmp_path, capsys):
    eudora = "/Program Files/Qualcomm/Eudora/In.mbx"
    assert find_files.mail_store(eudora) == "Eudora"
    assert find_files.mail_store("/Users/alice/Dropbox/mail/x.eml") == "Loose .eml/.nws"
    path = tmp_path / "inv.tsv"
    banner = "/Documents and Settings/bob/Local Settings/Temporary Internet Files/Content.IE5/AB12/banner.jpg"
    scan = "/Documents and Settings/bob/Local Settings/Temp/scan0001.tif"
    path.write_text(tsv.header(find_files.INVENTORY_COLUMNS) + "".join(
        tsv.format_row(["ok", "f", "1", "", "", "", p]) for p in (eudora, banner, scan)))
    out = run(str(path), "--exclude-system", capsys=capsys)
    assert out == [eudora, scan]


def _vendor_inventory(tmp_path: Path) -> str:
    rows = [
        ("ok", "f", 400, "2011-03-01 00:00:00", "", "30", "/Drivers/scanner/install.txt"),
        ("ok", "f", 900, "2011-03-01 00:00:00", "", "31", "/Drivers/scanner/twain.dll"),
        ("ok", "f", 500, "2011-03-01 00:00:00", "", "32", "/Windows/Help/readme.txt"),
        ("ok", "f", 500, "2011-03-01 00:00:00", "", "33", "/Program Files/ACME/manual.pdf"),
        ("ok", "f", 500, "2011-03-01 00:00:00", "", "34", "/Windows/System32/kernel32.dll"),
        ("ok", "f", 500, "2011-03-01 00:00:00", "", "35", "/Users/alice/notes.txt"),
    ]
    path = tmp_path / "inv.tsv"
    with open(path, "w", encoding="utf-8") as out:
        out.write(tsv.header(find_files.INVENTORY_COLUMNS))
        tsv.write_rows(out, rows)
    return str(path)


def test_exclude_system_keeps_user_documents_in_vendor_folders(tmp_path, capsys):
    inv = _vendor_inventory(tmp_path)
    assert find_files.main([inv, "--group", "docs", "--exclude-system"]) == 0
    captured = capsys.readouterr()
    assert captured.out.splitlines() == ["/Drivers/scanner/install.txt", "/Users/alice/notes.txt"]
    # only rows the other filters kept are counted and listed as dropped
    assert "2 rows dropped" in captured.err
    assert "2 document-type files dropped as system files" in captured.err
    assert "  /Windows/Help/readme.txt" in captured.err and "kernel32" not in captured.err


def test_dropped_tsv_lists_every_excluded_row(tmp_path, capsys):
    inv = _vendor_inventory(tmp_path)
    dropped = tmp_path / "dropped.tsv"
    assert find_files.main([inv, "--exclude-system", "--exclude-path", "/users/alice/",
                            "--dropped", str(dropped)]) == 0
    with open(dropped, encoding="utf-8") as handle:
        rows = list(tsv.read_rows(handle))
    assert sorted(rows) == [["recycle/path", "/Users/alice/notes.txt"], ["system", "/Drivers/scanner/twain.dll"],
                            ["system", "/Program Files/ACME/manual.pdf"], ["system", "/Windows/Help/readme.txt"],
                            ["system", "/Windows/System32/kernel32.dll"]]
    assert dropped.read_text().startswith("#reason\tpath\n")


def test_dropped_docs_list_is_capped(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(find_files, "DROPPED_SHOWN", 1)
    assert find_files.main([_vendor_inventory(tmp_path), "--exclude-system"]) == 0
    assert "... 1 more (--dropped FILE" in capsys.readouterr().err
