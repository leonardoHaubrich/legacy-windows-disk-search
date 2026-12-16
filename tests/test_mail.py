"""Unit tests for lwds.mail with synthetic stores (EML, mbox, DBX, .msg, TNEF)."""
from __future__ import annotations

import hashlib
import io
import os
import shutil
import struct
import subprocess
import time
from email import policy
from email.header import Header
from typing import List

import pytest

import builders_mail as bm
from lwds import mail

# ---------------------------------------------------------------- discovery

XP = "/Documents and Settings/Alice"
VISTA = "/Users/Alice"
OE_XP = XP + "/Local Settings/Application Data/Identities/{1A2B}/Microsoft/Outlook Express"


@pytest.mark.parametrize("path,client,kind", [
    (OE_XP + "/Inbox.dbx", "Outlook Express", "dbx"),
    (OE_XP + "/Folders.dbx", "Outlook Express", "dbx-index"),
    (OE_XP.replace("/", "\\") + "\\Sent Items.DBX", "Outlook Express", "dbx"),
    ("/Windows/Application Data/Microsoft/Outlook Express/Inbox.mbx", "Outlook Express", "oe4-mbx"),
    (XP + "/Local Settings/Application Data/Microsoft/Outlook/outlook.pst", "Outlook", "pst"),
    (VISTA + "/AppData/Local/Microsoft/Outlook/alice@example.com.ost", "Outlook", "ost"),
    (VISTA + "/Documents/Outlook Files/Archive.PST", "Outlook", "pst"),
    (VISTA + "/AppData/Local/Microsoft/Windows Mail/Local Folders/Inbox/{X}.eml", "Windows Mail",
     "eml"),
    (XP + "/Local Settings/Application Data/Microsoft/Windows Live Mail/ACME/Inbox/a.EML",
     "Windows Live Mail", "eml"),
    (VISTA + "/AppData/Local/Microsoft/Windows Live Mail/news/x.nws", "Windows Live Mail", "eml"),
    (VISTA + "/AppData/Local/Microsoft/Windows Live Mail/Mail.MSMessageStore", "Windows Live Mail",
     "index"),
    (VISTA + "/Desktop/saved.eml", "EML files", "eml"),
    (VISTA + "/Desktop/proposal.MSG", "Outlook", "msg"),
    (XP + "/Local Settings/Temporary Internet Files/OLK3F/contract.pdf", "Outlook",
     "attachment-cache"),
    (VISTA + "/AppData/Local/Microsoft/Windows/Temporary Internet Files/Content.Outlook/AB12CD34/"
     "plan.doc", "Outlook", "attachment-cache"),
    (VISTA + "/AppData/Local/Microsoft/Windows/INetCache/Content.Outlook/Z1/fwd.eml", "Outlook",
     "eml"),
    ("/Program Files/Qualcomm/Eudora/In.mbx", "Eudora", "mbox"),
    ("/Program Files/Qualcomm/Eudora/Attach/scan.pdf", "Eudora", "attachment-folder"),
    (VISTA + "/AppData/Roaming/Thunderbird/Profiles/ab.default/Mail/Local Folders/Inbox",
     "Thunderbird", "mbox"),
    ("/x/export.mbox", "mbox", "mbox"),
    (XP + "/Application Data/IncrediMail/Identities/{A}/Message Store/Inbox.imm", "IncrediMail",
     "unsupported"),
    ("/Notes/Data/mail.nsf", "Lotus Notes", "unsupported"),
])
def test_classify_known_stores(path: str, client: str, kind: str) -> None:
    found = mail.classify(path)
    assert found is not None
    assert (found.client, found.kind) == (client, kind)


@pytest.mark.parametrize("path", [
    "/Windows/system32/kernel32.dll", "", "/", XP + "/My Documents/report.doc",
    VISTA + "/AppData/Roaming/Thunderbird/Profiles/ab.default/Mail/Local Folders/Inbox.msf",
    VISTA + "/AppData/Roaming/Thunderbird/Profiles/ab.default/prefs.js",
])
def test_classify_ignores_other_files(path: str) -> None:
    assert mail.classify(path) is None


def test_classify_thunderbird_dotted_folder_needs_msf() -> None:
    base = VISTA + "/AppData/Roaming/Thunderbird/Profiles/ab.default/Mail/pop.example.com/Mr. Smith"
    assert mail.classify(base) is None
    found = mail.classify(base, {base.lower(), base.lower() + ".msf"})
    assert found is not None and found.note == "mbox with .msf index"


@pytest.mark.parametrize("path,layout", [
    (XP + "/x.pst", "Windows 2000/XP"),
    ("/WINNT/Profiles/alice/x.pst", "Windows NT 4"),
    ("/Windows/Application Data/x.dbx", "Windows 9x/ME"),
    (VISTA + "/x.pst", "Windows Vista/7+"),
    ("D:\\Mail\\AppData\\x.pst", "Windows Vista/7+"),
    ("/Mail/x.pst", ""),
])
def test_profile_layout(path: str, layout: str) -> None:
    assert mail.profile_layout(path) == layout


def _inventory_rows() -> List[List[str]]:
    wlm = VISTA + "/AppData/Local/Microsoft/Windows Live Mail/ACME/Inbox"
    return [
        ["ok", "d", "0", "", "", "5", wlm],
        ["ok", "f", "1200", "2009-01-01 10:00:00", "", "6", wlm + "/a.eml"],
        ["del", "f", "800", "2009-02-01 10:00:00", "", "7", wlm + "/b.eml"],
        ["ok", "f", "bad", "2009-01-05 10:00:00", "", "8", wlm + "/c.eml"],
        ["ok", "f", "4000000", "2006-01-01 00:00:00", "", "9", OE_XP + "/Inbox.dbx"],
        ["ok", "f", "0", "", "", "10", OE_XP + "/Empty.dbx"],
        ["ok", "f", "90000", "", "", "11", OE_XP + "/Folders.dbx"],
        ["ok", "f", "5", "", "", "12", "/Windows/notepad.exe"],
        ["short"],
    ]


def test_discover_groups_eml_folders_and_estimates_binary_stores() -> None:
    stores = mail.discover(mail.entries_from_inventory(_inventory_rows()))
    by_kind = {(s.kind, os.path.basename(s.path)): s for s in stores}
    eml = by_kind[("eml", "Inbox")]
    assert (eml.messages, eml.size, eml.deleted, eml.mtime_utc) == ("3", 2000, 1,
                                                                    "2009-02-01 10:00:00")
    assert eml.profile == "Windows Vista/7+"
    assert by_kind[("dbx", "Inbox.dbx")].messages == "~1000"
    assert by_kind[("dbx", "Empty.dbx")].messages == "0"
    assert by_kind[("dbx-index", "Folders.dbx")].messages == "0"
    assert [s.client for s in stores][:1] == ["Outlook Express"]
    assert len(stores[0].row()) == len(mail.STORE_COLUMNS)


def test_estimate_unsupported_is_blank() -> None:
    stores = mail.discover([mail.FileEntry("/a/mail.nsf", 10)])
    assert stores[0].messages == ""


def test_entries_from_root_and_table(tmp_path) -> None:
    folder = tmp_path / "Users" / "Alice" / "Desktop"
    folder.mkdir(parents=True)
    (folder / "x.eml").write_bytes(bm.simple_eml("x"))
    (folder / "y.pst").write_bytes(b"!BDN" + b"\x00" * 3000)
    entries = list(mail.entries_from_root(str(tmp_path)))
    assert {e.path for e in entries} == {"/Users/Alice/Desktop/x.eml", "/Users/Alice/Desktop/y.pst"}
    table = mail.format_table(mail.discover(entries))
    assert "Outlook" in table and "EML files" in table and "KB" in table
    assert mail.format_table([]) == "No mail stores found.\n"


def test_human_sizes() -> None:
    assert mail._human(10) == "10 B"
    assert mail._human(5 * 1024 ** 3) == "5.0 GB"


# ---------------------------------------------------------------- decoding

@pytest.mark.parametrize("raw,expected", [
    ("=?iso-8859-1?Q?Relat=F3rio?=", "Relatório"),
    ("=?ISO-8859-1?q?a?= =?ISO-8859-1?q?b?=", "ab"),
    ("=?utf-8?B?w6fDo28?=", "ção"),
    ("=?windows-1252?Q?=93quoted=94?=", "\u201cquoted\u201d"),
    ("=?koi8-r?B?8NLJ18XU?=", "Привет"),
    ("=?x-unknown-cs?Q?caf=E9?=", "café"),
    ("=?iso-8859-1*pt?Q?p=E3o?=", "pão"),
    ("=?utf-8?B?***?=", "=?utf-8?B?***?="),
    ("Re: =?iso-8859-1?Q?ol=E1?=\r\n mundo", "Re: olá mundo"),
    ("plain", "plain"),
    (None, ""),
])
def test_decode_header_value(raw, expected: str) -> None:
    assert mail.decode_header_value(raw) == expected


def test_decode_header_value_raw_8bit_and_header_object() -> None:
    raw = "Reuni\xe3o".encode("cp1252").decode("ascii", "surrogateescape")
    assert mail.decode_header_value(raw) == "Reunião"
    assert mail.decode_header_value(Header("ol\u00e1", "utf-8")).startswith("=?utf-8?") is False


@pytest.mark.parametrize("raw,charset,expected", [
    (b"caf\xe9", "utf-8", "café"),
    (b"\x80 10", "iso-8859-1", "€ 10"),
    (b"\x81", "us-ascii", "\x81"),
    ("ação".encode("utf-8"), None, "ação"),
    (b"caf\xe9", None, "café"),
    (b"x", "no-such-charset", "x"),
])
def test_decode_bytes_fallbacks(raw: bytes, charset, expected: str) -> None:
    assert mail.decode_bytes(raw, charset) == expected


def test_html_to_text_strips_script_style_and_entities() -> None:
    text = mail.html_to_text("<html><head><title>t</title></head><style>x</style><p>A&amp;B</p>"
                             "<script>bad()</script><div>C&nbsp;D</div></html>")
    assert text == "A&B\nC D"


def test_html_to_text_falls_back_on_parser_error(monkeypatch) -> None:
    def boom(self, data):  # noqa: ANN001
        raise ValueError("bad")
    monkeypatch.setattr(mail._HtmlText, "feed", boom)
    assert mail.html_to_text("<b>x</b>").strip() == "x"


def test_summarize_pdf_qp_mail() -> None:
    s = mail.summarize(mail.load_message(bm.eml_pdf_qp()))
    assert s.subject == "Orçamento anual da ACME"
    assert s.sender == "Alice Exêmplo <alice@example.com>"
    assert s.cc == "ACME Finanças <finance@example.com>"
    assert s.date_utc == "2005-03-15 17:30:00"
    assert "Preço: € 100 – ok. Linha longa que continua." in s.text
    assert s.attachments == [("contrato.pdf", len(bm.PDF_BYTES))]


def test_summarize_html_only_mail_with_8bit_subject() -> None:
    s = mail.summarize(mail.load_message(bm.eml_html_only()))
    assert s.subject == "Reunião – pauta"
    assert s.text == "Reunião amanhã & depois\nFim"
    assert s.date_utc == "2007-01-02 08:00:00"


def test_summarize_nested_message_and_tnef() -> None:
    raw = bm.eml_nested(b"J" * 50000, b"P" * 100, bm.tnef([("relatório final.pdf", b"PDF" * 9)]))
    s = mail.summarize(mail.load_message(raw))
    names = [n for n, _ in s.attachments]
    assert names == ["Planta do apartamento.eml", "planta térreo.doc", "unnamed.png",
                     "foto salão.jpg", "winmail.dat", "winmail.dat/relatório final.pdf"]
    assert "ver página 2" in s.text
    assert mail.format_attachments(s.attachments[:2]).startswith("Planta do apartamento.eml (")


def test_date_utc_from_received_and_missing() -> None:
    msg = mail.load_message(b"Received: from a by b; Thu, 5 Jan 2006 10:00:00 +0200\r\n"
                            b"Date: garbage\r\n\r\nx")
    assert mail.date_utc(msg) == "2006-01-05 08:00:00"
    assert mail.date_utc(mail.load_message(b"Subject: x\r\n\r\ny")) == ""


def test_load_message_falls_back_to_compat32(monkeypatch) -> None:
    real = mail.BytesParser

    class Picky(real):  # type: ignore[misc, valid-type]
        def parsebytes(self, data, headersonly=False):  # noqa: ANN001
            if self.parser.policy is policy.default:
                raise ValueError("strict parse failed")
            return super().parsebytes(data, headersonly)

    monkeypatch.setattr(mail, "BytesParser", Picky)
    msg = mail.load_message(bm.simple_eml("fallback"))
    assert mail.header(msg, "Subject") == "fallback"


def test_iter_parts_odd_payloads() -> None:
    raw = (b"Content-Type: multipart/mixed; boundary=B\r\n\r\n--B\r\n"
           b"Content-Type: application/octet-stream\r\n\r\nabc\r\n--B\r\n"
           b"Content-Type: message/rfc822\r\n\r\n--B--\r\n")
    parts = list(mail.iter_parts(mail.load_message(raw)))
    names = [p.name for p in parts if p.kind == "attachment"]
    assert names[0] == "unnamed.bin"
    assert any(n.endswith(".eml") for n in names)


# ---------------------------------------------------------------- TNEF

def test_tnef_short_names_and_bad_input() -> None:
    blob = bm.tnef([("longname.pdf", b"A" * 10), ("b.txt", b"B")], long_names=False)
    assert mail.tnef_attachments(blob) == [("longname", b"A" * 10), ("b.txt", b"B")]
    assert mail.tnef_attachments(b"not tnef") == []


def test_tnef_long_name_parser_edge_cases() -> None:
    named = struct.pack("<I", 2)
    named += struct.pack("<HH", 0x0003, 0x8001) + b"G" * 16 + struct.pack("<II", 0, 7) \
        + struct.pack("<I", 5)
    name = b"x" * 3
    named += struct.pack("<HH", 0x001E, 0x8002) + b"G" * 16 + struct.pack("<II", 1, 3) + name \
        + b"\x00" + struct.pack("<II", 1, 6) + b"a.docx" + b"\x00\x00"
    assert mail._tnef_long_name(named) == ""
    string8 = struct.pack("<I", 1) + struct.pack("<HHII", 0x001E, 0x3707, 1, 7) + b"c\xe9.pdf\x00\x00"
    assert mail._tnef_long_name(string8) == "cé.pdf"
    unknown = struct.pack("<I", 1) + struct.pack("<HH", 0x0048, 0x3707) + b"\x00" * 16
    assert mail._tnef_long_name(unknown) == ""
    assert mail._tnef_long_name(b"\x05\x00") == ""


# ---------------------------------------------------------------- .msg / OLE2

def test_msg_to_eml_roundtrip() -> None:
    eml = mail.msg_to_eml(bm.msg_file())
    s = mail.summarize(mail.load_message(eml))
    assert s.subject == "Lease contract ACME"
    assert s.sender == "Alice Exêmplo <alice@example.com>"
    assert s.to == "Bob <bob@example.com>" and s.cc == "Carol <carol@example.com>"
    assert s.date_utc == "2005-03-15 14:30:00"
    assert s.text.startswith("Please sign the contract.")
    assert s.attachments[0] == ("contrato.pdf", len(bm.PDF_BYTES) * 60)
    assert ("inner.txt", 16) in s.attachments
    assert s.attachments[1][0] == "Inner note.eml"


def test_msg_with_transport_headers_string8_and_html() -> None:
    tree = bm.msg_tree("ignored", "", ("a.bin", b"\x00" * 10), embedded=False)
    del tree["__substg1.0_1000001F"]
    tree["__substg1.0_007D001F"] = bm._u(
        "From: Carol <carol@example.com>\r\nTo: Bob <bob@example.com>\r\nSubject: Real subject\r\n"
        "Date: Fri, 02 Feb 2007 10:00:00 +0000\r\nContent-Type: text/plain\r\n")
    tree["__substg1.0_10130102"] = b"<p>Ol\xe1 <b>mundo</b></p>"
    tree["__substg1.0_3001001E"] = b"cp\xe9\x00"
    eml = mail.msg_to_eml(bm.cfb(tree))
    s = mail.summarize(mail.load_message(eml))
    assert (s.subject, s.sender, s.date_utc) == ("Real subject", "Carol <carol@example.com>",
                                                 "2007-02-02 10:00:00")
    assert s.text == "Olá mundo"


def test_msg_codepage_property_and_no_data_attachment() -> None:
    tree = bm.msg_tree("x", "y", ("a.bin", b"1"), embedded=False)
    tree["__properties_version1.0"] = bm._props(32, [(0x3FFD0003, 65001)])
    tree["__substg1.0_0E1D001E"] = "não".encode("utf-8") + b"\x00"
    del tree["__substg1.0_0037001F"]
    del tree["__attach_version1.0_#00000000"]["__substg1.0_37010102"]
    s = mail.summarize(mail.load_message(mail.msg_to_eml(bm.cfb(tree))))
    assert s.subject == "não" and s.attachments == [] and s.date_utc == ""


def test_compound_file_rejects_other_data() -> None:
    with pytest.raises(ValueError):
        mail.CompoundFile(b"PK\x03\x04" + b"\x00" * 600)


def test_compound_file_reads_big_and_small_streams() -> None:
    data = bm.cfb({"big": b"B" * 5000, "small": b"S" * 70, "empty": b"", "dir": {"x": b"1"}})
    cf = mail.CompoundFile(data)
    kids = cf.children(0)
    assert cf.read(kids["big"]) == b"B" * 5000
    assert cf.read(kids["small"]) == b"S" * 70
    assert cf.read(kids["empty"]) == b""
    assert cf.read(cf.children(kids["dir"])["x"]) == b"1"


# ---------------------------------------------------------------- DBX

def test_convert_dbx_recovers_messages_fragments_and_stale_links(tmp_path) -> None:
    long_body = "linha " * 400
    src = tmp_path / "Inbox.dbx"
    src.write_bytes(bm.dbx([bm.simple_eml("first", long_body), bm.simple_eml("second")],
                           fragments=[b"zz" * 400], stale_link=True))
    out = tmp_path / "out"
    result = mail.convert_dbx(str(src), str(out))
    assert (result.messages, result.fragments) == (3, 1)
    assert "1 headerless fragments written to fragments/" in result.note
    emls = [f for f in os.listdir(out) if f.endswith(".eml")]
    subjects = sorted(mail.header(mail.load_message((out / f).read_bytes()), "Subject")
                      for f in emls)
    assert subjects == ["first", "old draft", "second"]
    first = next(f for f in emls if b"Subject: first" in (out / f).read_bytes())
    assert (out / first).read_bytes() == bm.simple_eml("first", long_body)
    assert (out / "fragments" / "000001.eml").read_bytes().endswith(b"zz" * 256)


def test_dbx_chain_not_cut_when_chunk_starts_with_header_name() -> None:
    head = b"From: alice@example.com\r\nSubject: long headers\r\nX-Pad: "
    pad = b"p" * (0x200 - len(head) - 2) + b"\r\n"
    raw = head + pad + b"X-Mailer: Outlook Express 6\r\nTo: bob@example.com\r\n\r\n" + b"b" * 900
    assert raw[0x200:0x209] == b"X-Mailer:"
    found = list(mail.dbx_messages(bm.dbx([raw, bm.simple_eml("other")])))
    assert sorted(d for _o, d, _m in found) == sorted([raw, bm.simple_eml("other")])


def test_convert_dbx_folders_small_and_unsigned(tmp_path) -> None:
    folders = tmp_path / "Folders.dbx"
    folders.write_bytes(bm.dbx([], folders=True))
    assert mail.convert_dbx(str(folders), str(tmp_path / "f")).kind == "dbx-folders"
    tiny = tmp_path / "tiny.dbx"
    tiny.write_bytes(b"\xcf\xad\x12\xfe\xc5\xfd\x74\x6f")
    assert mail.convert_dbx(str(tiny), str(tmp_path / "t")).note == "file too small: no messages"
    damaged = bytearray(bm.dbx([bm.simple_eml("kept")]))
    damaged[0:4] = b"\x00\x00\x00\x00"
    unsigned = tmp_path / "damaged.dbx"
    unsigned.write_bytes(bytes(damaged))
    result = mail.convert_dbx(str(unsigned), str(tmp_path / "d"))
    assert result.messages == 1 and "no DBX signature" in result.note


def test_dbx_chunks_ignore_bad_self_offsets() -> None:
    data = bytearray(bm.dbx([bm.simple_eml("a")]))
    struct.pack_into("<I", data, bm.DBX_HEADER + 0x40, 12345)
    assert mail.dbx_chunks(bytes(data)) == {}


# ---------------------------------------------------------------- mbox

def test_iter_mbox_unescapes_and_splits() -> None:
    stream = bm.mbox([bm.simple_eml("one", "From here\n>From there\nbye"), bm.simple_eml("two")])
    msgs = list(mail.iter_mbox(io.BytesIO(stream)))
    assert len(msgs) == 2
    assert b"\nFrom here\n>From there\nbye\n" in msgs[0]
    assert msgs[1].endswith(b"body\n")


def test_iter_mbox_eudora_rfc_dates_and_loose_mode() -> None:
    eudora = bm.mbox([bm.simple_eml("a"), bm.simple_eml("b")],
                     sep=b"From ???@??? Thu Jan 05 10:00:00 2006")
    assert len(list(mail.iter_mbox(io.BytesIO(eudora)))) == 2
    rfc = bm.mbox([bm.simple_eml("a"), bm.simple_eml("b")],
                  sep=b"From alice@example.com Thu, 5 Jan 2006 10:00:00")
    assert len(list(mail.iter_mbox(io.BytesIO(rfc)))) == 2
    loose = b"From alice\nSubject: a\n\nx\n\nFrom bob\nSubject: b\n\ny\n"
    assert len(list(mail.iter_mbox(io.BytesIO(loose)))) == 2
    headless = b"\n\nSubject: no separator\n\nbody\n"
    assert list(mail.iter_mbox(io.BytesIO(headless))) == [b"Subject: no separator\n\nbody\n"]


def test_convert_mbox_counts_expunged(tmp_path) -> None:
    deleted = b"X-Mozilla-Status: 0009\nSubject: gone\n\nx\n"
    src = tmp_path / "Inbox"
    src.write_bytes(bm.mbox([bm.simple_eml("kept"), deleted]))
    result = mail.convert_mbox(str(src), str(tmp_path / "o"))
    assert result.messages == 2 and result.note.startswith("1 deleted-but-not-compacted")
    assert mail.is_expunged(b"X-Mozilla-Status: 0001\n\nx") is False


# ---------------------------------------------------------------- sniffing and resume helpers

def test_sniff_kind(tmp_path) -> None:
    files = {
        "a.dbx": bm.dbx([bm.simple_eml("a")]), "Folders.dbx": bm.dbx([], folders=True),
        "b.pst": b"!BDN" + b"\x00" * 20, "c.msg": bm.msg_file(), "d.doc": bm.msg_file(),
        "Inbox": bm.mbox([bm.simple_eml("x")]), "e.eml": b"Subject: x\n\n",
        "f.mbx": b"JMF6\x00\x00", "g.txt": b"hello",
    }
    for name, data in files.items():
        (tmp_path / name).write_bytes(data)
    kinds = {name: mail.sniff_kind(str(tmp_path / name)) for name in files}
    assert kinds == {"a.dbx": "dbx", "Folders.dbx": "dbx-folders", "b.pst": "pst", "c.msg": "msg",
                     "d.doc": None, "Inbox": "mbox", "e.eml": "eml", "f.mbx": "unsupported",
                     "g.txt": None}
    assert mail.sniff_kind(str(tmp_path / "missing")) is None


def test_store_outdir_and_done_marker(tmp_path) -> None:
    out = mail.store_outdir(str(tmp_path), "/x/Inbox.dbx")
    assert os.path.basename(mail.store_outdir(str(tmp_path), "/x/con.msg")).startswith("_con.msg-")
    assert os.path.basename(out).startswith("Inbox.dbx-")
    assert out == mail.store_outdir(str(tmp_path), "/x/Inbox.dbx")
    assert out != mail.store_outdir(str(tmp_path), "/y/Inbox.dbx")
    os.makedirs(out)
    assert mail.read_done(out) is None
    mail.mark_done(out, mail.ConvertResult("/x/Inbox.dbx", "dbx", 3, 1, 0, out, "n"))
    done = mail.read_done(out)
    assert done is not None and done.messages == 3 and done.note == "already converted; n"
    (tmp_path / "bad").mkdir()
    (tmp_path / "bad" / mail.DONE_MARKER).write_text("x\n")
    assert mail.read_done(str(tmp_path / "bad")) is None


# ---------------------------------------------------------------- PST / OST

def _fake_runner(files: dict, code: int = 0):
    """Return a subprocess.run stand-in that creates files under the -o/-t folder."""
    def run(cmd, stdout=None, stderr=None):  # noqa: ANN001
        flag = "-o" if "-o" in cmd else "-t"
        base = cmd[cmd.index(flag) + 1]
        for rel, data in files.items():
            path = os.path.join(base if flag == "-o" else os.path.dirname(base), rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as fh:
                fh.write(data)
        return subprocess.CompletedProcess(cmd, code, b"", b"warning\nlast line" if code else b"")
    return run


def test_convert_pst_without_tools(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(mail.deps, "which", lambda tool: None)
    with pytest.raises(mail.MissingToolError, match="readpst not found"):
        mail.convert_pst(str(tmp_path / "a.pst"), str(tmp_path / "o"))


def test_convert_pst_with_readpst(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(mail.deps, "which", lambda tool: "/bin/" + tool if tool == "readpst" else None)
    runner = _fake_runner({"Inbox/1.eml": b"x", "Inbox/2.eml": b"y", "Sent/1.eml": b"z"}, code=1)
    result = mail.convert_pst("a.pst", str(tmp_path / "o"), runner=runner)
    assert result.messages == 3 and result.errors == 1 and "exit 1: last line" in result.note


def test_convert_pst_with_pffexport(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(mail.deps, "which",
                        lambda tool: "/bin/" + tool if tool == "pffexport" else None)
    files = {
        "pff.export/Top/Inbox/Message00001/InternetHeaders.txt":
            b"From: alice@example.com\r\nSubject: pff mail\r\nContent-Type: text/plain\r\n\r\n",
        "pff.export/Top/Inbox/Message00001/Message.txt": b"corpo do e-mail",
        "pff.export/Top/Inbox/Message00001/Message.html": b"<p>html</p>",
        "pff.export/Top/Inbox/Message00001/Attachments/1_plan.pdf": b"%PDF-1.4 x",
        "pff.recovered/Message00002/Message.txt": b"recovered",
    }
    result = mail.convert_pst("a.pst", str(tmp_path / "o"), runner=_fake_runner(files))
    assert (result.messages, result.errors) == (2, 0)
    emls = sorted(f for f in os.listdir(tmp_path / "o") if f.endswith(".eml"))
    s = mail.summarize(mail.load_message((tmp_path / "o" / emls[0]).read_bytes()))
    assert s.subject == "pff mail" and s.attachments == [("1_plan.pdf", 10)]


def test_assemble_pffexport_outlook_headers_only(tmp_path) -> None:
    folder = tmp_path / "Sent Items" / "Message00007"
    folder.mkdir(parents=True)
    (folder / "OutlookHeaders.txt").write_text(
        "Client submit time:\t\tMar 15, 2005 14:30:00.123456789 UTC\n"
        "Subject:\t\t\tProposta ACME\nSender name:\t\t\tAlice\n"
        "Sender email address:\t\talice@example.com\nFlags:\n")
    (folder / "Message.txt").write_text("texto")
    out = tmp_path / "o"
    out.mkdir()
    assert mail.assemble_pffexport(str(tmp_path), str(out)) == (1, 0)
    s = mail.summarize(mail.load_message((out / os.listdir(out)[0]).read_bytes()))
    assert (s.subject, s.sender, s.date_utc) == ("Proposta ACME", "Alice <alice@example.com>",
                                                 "2005-03-15 14:30:00")
    msg = mail.MIMEMultipart()
    mail._pff_outlook_headers("Delivery time:\tnot a date\n", msg)
    assert "Date" not in msg


def test_assemble_pffexport_counts_broken_folders(monkeypatch, tmp_path) -> None:
    folder = tmp_path / "Message00001"
    folder.mkdir()
    (folder / "Message.txt").write_bytes(b"x")
    monkeypatch.setattr(mail, "_pff_message", lambda *a: (_ for _ in ()).throw(OSError("bad")))
    assert mail.assemble_pffexport(str(tmp_path), str(tmp_path)) == (0, 1)


SAMPLE_PST = os.environ.get("LWDS_SAMPLE_PST", "")


@pytest.mark.skipif(not (shutil.which("readpst") or shutil.which("pffexport")) or
                    not os.path.isfile(SAMPLE_PST),
                    reason="needs readpst/pffexport and LWDS_SAMPLE_PST pointing to a test PST")
def test_convert_real_pst(tmp_path) -> None:
    result = mail.convert_pst(SAMPLE_PST, str(tmp_path / "o"))
    assert result.messages > 0


# ---------------------------------------------------------------- index and attachments

def test_build_matcher_and_index_row(tmp_path) -> None:
    path = tmp_path / "a.eml"
    path.write_bytes(bm.eml_pdf_qp())
    assert mail.build_matcher([" ", ""]) is None
    matcher = mail.build_matcher(["orcamento anual", "contrato.pdf", "ausente", "PRECO"])
    row = mail.index_row(str(path), matcher)
    assert len(row) == len(mail.INDEX_COLUMNS)
    assert row[5] == "orcamento anual,contrato.pdf,PRECO"
    assert row[6] == f"contrato.pdf ({len(bm.PDF_BYTES)})"
    fuzzy = mail.build_matcher(["c0ntrato"], fuzzy=True)
    assert mail.index_row(str(path), fuzzy)[5] == "c0ntrato"
    assert mail.index_row(str(path), None)[5] == ""


def test_index_row_errors_are_rows(tmp_path) -> None:
    bad = tmp_path / "broken.msg"
    bad.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 10)
    row = mail.index_row(str(bad), None)
    assert str(row[4]).startswith("ERROR: ValueError")
    missing = mail.index_row(str(tmp_path / "nope.eml"), None)
    assert str(missing[4]).startswith("ERROR:") and missing[7] == 0


def test_worker_helpers(tmp_path) -> None:
    path = tmp_path / "a.eml"
    path.write_bytes(bm.simple_eml("hello world"))
    mail.init_worker(["world"], False)
    assert mail.index_worker(str(path))[5] == "world"


def test_iter_mail_files_and_done_paths(tmp_path) -> None:
    (tmp_path / "b").mkdir()
    for name in ("b/1.EML", "b/2.msg", "b/3.txt", "a.nws"):
        (tmp_path / name).write_bytes(b"x")
    found = list(mail.iter_mail_files([str(tmp_path), str(tmp_path / "b" / "3.txt")]))
    assert [os.path.relpath(p, tmp_path) for p in found] == [
        "a.nws", os.path.join("b", "1.EML"), os.path.join("b", "2.msg"), os.path.join("b", "3.txt")]
    out = tmp_path / "i.tsv"
    assert mail.done_paths(str(out), 0) == set()
    out.write_text("#a\tb\nx\ty\nshort\n")
    assert mail.done_paths(str(out), 1) == {"y"}


def test_attachment_ext() -> None:
    assert mail.attachment_ext("A.PDF", "") == ".pdf"
    assert mail.attachment_ext("noext", "image/png") == ".png"
    assert mail.attachment_ext("weird.<>", "application/x-unknown-thing") == ".bin"


def test_extract_from_mail_dedup_filters_and_tnef(tmp_path) -> None:
    big = b"\xff\xd8" + b"J" * 50000
    raw = bm.eml_nested(big, b"P" * 100, bm.tnef([("relatório.pdf", bm.PDF_BYTES)]))
    src = tmp_path / "m.eml"
    src.write_bytes(raw)
    outdir = tmp_path / "atts"
    outdir.mkdir()
    stats = mail.AttachmentStats()
    seen: set = set()
    rows = mail.extract_from_mail(str(src), str(outdir), seen, stats, None, 40000)
    names = [r[5] for r in rows]
    assert "unnamed.png" not in names and stats.small_images == 1
    assert "winmail.dat/relatório.pdf" in names and "foto salão.jpg" in names
    assert all(r[0] == r[1][:16] + os.path.splitext(r[0])[1] for r in rows)
    assert rows[0][3] == "2005-01-10 11:00:00" and rows[0][4] == "Fwd: Planta do apartamento"
    again = mail.extract_from_mail(str(src), str(outdir), seen, stats, {"pdf"}, 40000)
    assert [r[5] for r in again] == ["winmail.dat/relatório.pdf"]
    assert stats.duplicates == 1 and stats.other_ext > 0
    assert len(os.listdir(outdir)) == stats.written


def test_discover_thunderbird_waits_for_msf_listed_later() -> None:
    base = VISTA + "/AppData/Roaming/Thunderbird/Profiles/ab.default/Mail/Local Folders/"
    entries = [mail.FileEntry(base + "Mr. Smith", 3000), mail.FileEntry(base + "Inbox", 9000),
               mail.FileEntry(base + "Inbox.msf", 10), mail.FileEntry(base + "Mr. Smith.msf", 10),
               mail.FileEntry(base + "Notes.txt", 10)]
    stores = mail.discover(entries)
    assert [(os.path.basename(s.path), s.note) for s in stores] == [
        ("Inbox", "mbox with .msf index"), ("Mr. Smith", "mbox with .msf index")]


# ---------------------------------------------------------------- review regressions

INNER_EML = bm.eml_pdf_qp()  # carries contrato.pdf and the body 'Segue o contrato assinado'


@pytest.mark.parametrize("name,mime_tag", [
    ("forwarded.eml", ""), ("forwarded.eml", "message/rfc822"), ("page.mht", ""),
    ("news.nws", ""), ("saved.mhtml", "multipart/related"),
])
def test_msg_message_like_attachment_keeps_bytes_and_is_searched(tmp_path, name: str,
                                                                 mime_tag: str) -> None:
    src = tmp_path / "outer.msg"
    src.write_bytes(bm.msg_with_attachment(name, INNER_EML, mime_tag))
    outdir = tmp_path / "atts"
    outdir.mkdir()
    rows = mail.extract_from_mail(str(src), str(outdir), set(), mail.AttachmentStats(), None, 0)
    row = next(r for r in rows if r[5] == name)
    assert (outdir / row[0]).read_bytes() == INNER_EML
    assert row[1] == hashlib.sha256(INNER_EML).hexdigest()
    assert f"{name}/contrato.pdf" in [r[5] for r in rows]
    hits = mail.index_row(str(src), mail.build_matcher(["contrato assinado"]))[5]
    assert hits == "contrato assinado"
    s = mail.summarize(mail.load_message(mail.load_mail_file(str(src))))
    assert "RnJvbTo" not in s.text and f"[inside {name}]\nSegue o contrato" in s.text


def test_attachment_unpacking_stops_at_depth_limit() -> None:
    raw = bm.simple_eml("leaf", "deep secret")
    for level in range(mail.MAX_NESTING + 2):
        raw = mail.msg_to_eml(bm.msg_with_attachment(f"l{level}.eml", raw))
    names = [p.name for p in mail.iter_parts(mail.load_message(raw)) if p.kind == "attachment"]
    assert max(n.count("/") for n in names) <= mail.MAX_NESTING


def test_summarize_searches_html_when_text_part_is_a_stub(tmp_path) -> None:
    path = tmp_path / "stub.eml"
    path.write_bytes(bm.eml_alternative_stub("<html><body>lease contract signed</body></html>"))
    assert mail.index_row(str(path), mail.build_matcher(["lease contract"]))[5] == "lease contract"
    s = mail.summarize(mail.load_message(path.read_bytes()))
    assert s.text.startswith("Your mail reader") and "lease contract signed" in s.text


def test_summarize_does_not_repeat_html_that_mirrors_the_text() -> None:
    raw = bm.eml_alternative_stub("<p>Your mail reader does <b>not</b> support HTML.</p>")
    assert mail.summarize(mail.load_message(raw)).text == "Your mail reader does not support HTML."


def test_truncated_multipart_body_is_searched_as_text(tmp_path) -> None:
    path = tmp_path / "t.eml"
    path.write_bytes(bm.eml_truncated_multipart(b"lease contract in the preamble only"))
    row = mail.index_row(str(path), mail.build_matcher(["lease contract"]))
    assert row[5] == "lease contract" and row[6] == ""


def test_html_to_text_unclosed_head() -> None:
    assert mail.html_to_text("<html><head><title>t</title><body><p>secret contract</p></body>"
                             "</html>") == "secret contract"
    assert mail.html_to_text("<html><head><meta x><p>secret contract</p></html>") == \
        "secret contract"


def test_damaged_compound_file_raises_value_error() -> None:
    data = bm.msg_file()
    for cut in (data[:700], data[:512]):
        with pytest.raises(ValueError, match="damaged"):
            mail.msg_to_eml(cut)


def test_compound_file_difat_cycle_terminates() -> None:
    data = bytearray(bm.cfb({"a": b"1"}))
    loop_sid = len(data) // 512 - 1
    data += struct.pack("<128I", *([0xFFFFFFFF] * 127 + [loop_sid]))
    struct.pack_into("<II", data, 0x44, loop_sid, 0xFFFFFFFF)
    cf = mail.CompoundFile(bytes(data))
    assert cf.read(cf.children(0)["a"]) == b"1"


def test_tnef_long_name_huge_value_count_is_fast() -> None:
    blob = struct.pack("<I", 1) + struct.pack("<HHI", 0x1003, 0x0E21, 0xFFFFFFFF)
    started = time.monotonic()
    assert mail._tnef_long_name(blob) == ""
    assert time.monotonic() - started < 1


def test_index_matches_addresses_and_keeps_long_recipient_lists(tmp_path) -> None:
    many = ", ".join(f"user{i}@example.com" for i in range(200))
    path = tmp_path / "a.eml"
    path.write_bytes(b"From: Zebra Corp <zed@example.com>\r\nTo: " + many.encode() +
                     b"\r\nSubject: hello\r\n\r\nbody\r\n")
    row = mail.index_row(str(path), mail.build_matcher(["zebra", "user199"]))
    assert row[5] == "zebra,user199" and row[2] == many


def test_rtf_only_msg_is_flagged(tmp_path) -> None:
    tree = bm.msg_tree("rtf only", "", ("a.bin", b"1"), embedded=False)
    del tree["__substg1.0_1000001F"]
    tree["__substg1.0_10090102"] = b"\x20\x00\x00\x00" + b"\x00" * 28
    path = tmp_path / "r.msg"
    path.write_bytes(bm.cfb(tree))
    row = mail.index_row(str(path), None)
    assert "[compressed RTF body not decoded]" in str(row[6])
    rows = mail.extract_from_mail(str(path), str(tmp_path), set(), mail.AttachmentStats(), None, 0)
    assert [r[5] for r in rows] == ["a.bin"]


def test_iter_mbox_dated_from_line_in_body_does_not_split() -> None:
    stream = (b"From x Mon Jan  3 10:00:00 2005\nSubject: one\n\nquoted below:\n"
              b"From bob Mon Jan 3 10:00 quoted line\nmore text\n\n"
              b"From y Mon Jan  3 11:00:00 2005\nSubject: two\n\nbody\n")
    msgs = list(mail.iter_mbox(io.BytesIO(stream)))
    assert len(msgs) == 2
    assert b"From bob Mon Jan 3 10:00 quoted line\nmore text" in msgs[0]


def test_iter_mbox_dated_separator_without_blank_line_but_headers_follow() -> None:
    stream = (b"From ???@??? Thu Jan 05 10:00:00 2006\nSubject: a\n\nbody a\n"
              b"From ???@??? Thu Jan 05 11:00:00 2006\nSubject: b\n\nbody b\n"
              b"From ???@??? Thu Jan 05 12:00:00 2006\n")
    msgs = list(mail.iter_mbox(io.BytesIO(stream)))
    assert [m.split(b"\n", 1)[0] for m in msgs] == [b"Subject: a", b"Subject: b"]
    assert msgs[1].endswith(b"body b\nFrom ???@??? Thu Jan 05 12:00:00 2006\n")


def test_sniff_kind_falls_back_to_extension(tmp_path) -> None:
    damaged = bytearray(bm.dbx([bm.simple_eml("a")]))
    damaged[0:8] = b"\x00" * 8
    (tmp_path / "Inbox.dbx").write_bytes(bytes(damaged))
    (tmp_path / "x.ost").write_bytes(b"\x00" * 64)
    assert mail.sniff_kind(str(tmp_path / "Inbox.dbx")) == "dbx"
    assert mail.sniff_kind(str(tmp_path / "x.ost")) == "pst"


def test_assemble_pffexport_non_latin_folders_do_not_collide(tmp_path) -> None:
    for folder in ("Входящие", "Исходящие"):
        msg_dir = tmp_path / "pff.export" / folder / "Message00001"
        msg_dir.mkdir(parents=True)
        (msg_dir / "OutlookHeaders.txt").write_text(f"Subject:\t{folder}\n", encoding="utf-8")
        (msg_dir / "Message.txt").write_text("x")
    out = tmp_path / "o"
    out.mkdir()
    assert mail.assemble_pffexport(str(tmp_path), str(out)) == (2, 0)
    assert len([f for f in os.listdir(out) if f.endswith(".eml")]) == 2


def test_assemble_pffexport_long_paths_fit_a_file_name(tmp_path) -> None:
    # no trailing space: Windows drops it from a folder name, so the next level is not found
    msg_dir = tmp_path.joinpath(*([("very long folder name " * 3).strip()] * 4)) / "Message00001"
    msg_dir.mkdir(parents=True)
    (msg_dir / "Message.txt").write_text("x")
    out = tmp_path / "o"
    out.mkdir()
    assert mail.assemble_pffexport(str(tmp_path), str(out)) == (1, 0)
    assert all(len(f) < 200 for f in os.listdir(out))


def test_convert_pst_readpst_flags_match_design(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(mail.deps, "which", lambda tool: "/bin/" + tool if tool == "readpst" else None)
    seen = []

    def run(cmd, stdout=None, stderr=None):  # noqa: ANN001
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, b"", b"")
    mail.convert_pst("a.pst", str(tmp_path / "o"), runner=run)
    assert "-b" not in seen[0] and seen[0][1:5] == ["-D", "-e", "-8", "-q"]


def test_dbx_fragments_written_as_searchable_eml(tmp_path) -> None:
    src = tmp_path / "del.dbx"
    src.write_bytes(bm.dbx([bm.simple_eml("kept")],
                           fragments=[b"\x00\x30\x00\x00rn-Path: <a@example.com>\r\n"
                                      b"Subject: deleted lease contract\r\n\r\nbody"]))
    out = tmp_path / "out"
    result = mail.convert_dbx(str(src), str(out))
    assert (result.messages, result.fragments) == (1, 1)
    assert "1 headerless fragments written" in result.note
    files = list(mail.iter_mail_files([str(out)]))
    frag = [f for f in files if os.path.basename(os.path.dirname(f)) == "fragments"]
    assert len(files) == 2 and len(frag) == 1
    row = mail.index_row(frag[0], mail.build_matcher(["lease contract"]))
    assert row[5] == "lease contract" and row[4].startswith("[DBX fragment")
    skipped = mail.convert_dbx(str(src), str(tmp_path / "o2"), keep_fragments=False)
    assert "not written" in skipped.note and not (tmp_path / "o2" / "fragments").exists()


def test_dbx_cycle_of_full_chunks_is_recovered() -> None:
    raw = bm.simple_eml("cyclic", "c" * 700)
    data = bytearray(bm.dbx([raw]))
    first = bm.DBX_HEADER + 0x40
    offsets = sorted(mail.dbx_chunks(bytes(data)))
    last = offsets[-1] if offsets[-1] != first else offsets[0]
    struct.pack_into("<I", data, last + 8, 0x200)  # make the tail chunk full ...
    struct.pack_into("<I", data, last + 12, first)  # ... and point it back at the head
    found = list(mail.dbx_messages(bytes(data)))
    assert len(found) == 1 and found[0][1].startswith(b"From: alice@example.com")


def test_dbx_chunk_used_field_upper_bits_ignored() -> None:
    data = bytearray(bm.dbx([bm.simple_eml("a")]))
    off = bm.DBX_HEADER + 0x40
    used = struct.unpack_from("<I", data, off + 8)[0]
    struct.pack_into("<I", data, off + 8, used | 0x00010000)
    assert mail.dbx_chunks(bytes(data))[off][0] == used


def test_embedded_msg_nesting_is_capped_with_a_note() -> None:
    tree = bm.msg_tree("level 0", "body", ("a.txt", b"x"), embedded=False)
    node = tree
    for level in range(1, mail.MAX_NESTING + 3):
        inner = bm.msg_tree(f"level {level}", "body", ("a.txt", b"x"), embedded=False,
                            header_size=24)
        node[f"__attach_version1.0_#{level:08X}"] = {
            "__substg1.0_3001001F": bm._u(f"level {level}"),
            "__substg1.0_3701000D": inner,
            "__properties_version1.0": bm._props(8),
        }
        node = inner
    s = mail.summarize(mail.load_message(mail.msg_to_eml(bm.cfb(tree))))
    assert any("nested too deep" in n for n in s.notes)


def test_msg_conversion_errors_become_value_errors(monkeypatch) -> None:
    def boom(*_a, **_k):  # noqa: ANN002, ANN003
        raise struct.error("short read")
    monkeypatch.setattr(mail, "msg_to_message", boom)
    with pytest.raises(ValueError, match="damaged compound file"):
        mail.msg_to_eml(bm.msg_file())


def test_tnef_long_name_count_larger_than_blob() -> None:
    blob = struct.pack("<I", 3) + struct.pack("<HHI", 0x0003, 0x0E21, 7)
    assert mail._tnef_long_name(blob) == ""


def test_dbx_stale_link_into_live_chain_keeps_live_mail_whole() -> None:
    live = bm.simple_eml("live", "L" * 900)
    deleted = bm.simple_eml("deleted", "D" * 900)
    data = bytearray(bm.dbx([live, deleted]))  # the last chain gets the lowest offset

    def heads(buf: bytes) -> dict:
        return {mail.header(mail.load_message(d), "Subject"): (o, d)
                for o, d, m in mail.dbx_messages(buf) if m}
    found = heads(bytes(data))
    assert found["deleted"][0] < found["live"][0]
    live_second = mail.dbx_chunks(bytes(data))[found["live"][0]][1]
    struct.pack_into("<I", data, found["deleted"][0] + 12, live_second)
    assert heads(bytes(data))["live"][1] == live


def test_base64_message_rfc822_part_is_decoded_and_searched(tmp_path) -> None:
    src = tmp_path / "outer.eml"
    src.write_bytes(bm.eml_encoded_rfc822(INNER_EML))
    outdir = tmp_path / "atts"
    outdir.mkdir()
    rows = mail.extract_from_mail(str(src), str(outdir), set(), mail.AttachmentStats(), None, 0)
    row = next(r for r in rows if r[5] == "forwarded.eml")
    assert (outdir / row[0]).read_bytes() == INNER_EML
    assert "forwarded.eml/contrato.pdf" in [r[5] for r in rows]
    assert mail.index_row(str(src), mail.build_matcher(["contrato assinado"]))[5] == \
        "contrato assinado"
    s = mail.summarize(mail.load_message(src.read_bytes()))
    assert "RnJvbTo" not in s.text and s.text.startswith("see attached")


def test_quoted_printable_message_rfc822_part_is_decoded() -> None:
    inner = bm.simple_eml("qp inner", "price = 10")
    parts = list(mail.iter_parts(mail.load_message(bm.eml_encoded_rfc822(inner, b"quoted-printable"))))
    att = next(p for p in parts if p.kind == "attachment")
    assert att.data.replace(b"\r\n", b"\n") == inner.replace(b"\r\n", b"\n")
    assert any("price = 10" in p.text for p in parts if p.kind == "text")
