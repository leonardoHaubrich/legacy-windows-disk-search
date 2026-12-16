"""Tests for lwds.textextract (synthetic fixtures built inline)."""
from __future__ import annotations

import io
import shutil
import zipfile
import zlib
from email.message import EmailMessage
from pathlib import Path
from typing import List

import pytest

from lwds import textextract as tx

HAS_PDFTOTEXT = shutil.which("pdftotext") is not None


def make_pdf(pages: List[str], compress: bool = False) -> bytes:
    """Build a minimal valid PDF with one Helvetica text line per page."""
    objs: List[bytes] = [b"<< /Type /Catalog /Pages 2 0 R >>", b""]
    kids = []
    for text in pages:
        content = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("latin-1")
        if compress:
            content = zlib.compress(content)
            stream = b"<< /Length %d /Filter /FlateDecode >>\nstream\n" % len(content) + content + b"\nendstream"
        else:
            stream = b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream"
        objs.append(stream)
        content_no = len(objs)
        objs.append(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents %d 0 R "
                    b"/Resources << /Font << /F1 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> >> >> >>"
                    % content_no)
        kids.append(len(objs))
    objs[1] = b"<< /Type /Pages /Kids [%s] /Count %d >>" % (
        b" ".join(b"%d 0 R" % k for k in kids), len(kids))
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objs, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % off for off in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return bytes(out)


def make_docx(text: str) -> bytes:
    """Build a minimal .docx whose body has text split across two runs."""
    buf = io.BytesIO()
    half = len(text) // 2
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml",
                    f"<w:document><w:body><w:p><w:r><w:t>{text[:half]}</w:t></w:r><w:r><w:t>{text[half:]}"
                    "</w:t></w:r></w:p><w:p><w:r><w:t>second &amp; line</w:t></w:r></w:p></w:body></w:document>")
        zf.writestr("word/styles.xml", "<w:styles>STYLENOISE</w:styles>")
        zf.writestr("docProps/core.xml", "<cp:coreProperties><dc:creator>Alice</dc:creator></cp:coreProperties>")
    return buf.getvalue()


def make_eml(attach: bytes = b"", attach_name: str = "") -> bytes:
    """Build an e-mail with a quoted-printable latin-1 body, an HTML part and an optional attachment."""
    msg = EmailMessage()
    msg["From"] = "Alice <alice@example.com>"
    msg["To"] = "bob@example.com"
    msg["Subject"] = "=?iso-8859-1?q?Relat=F3rio_mensal?="
    msg["Date"] = "Mon, 05 Jan 2004 10:00:00 +0000"
    msg.set_content("Corpo com ação e café\n", charset="iso-8859-1", cte="quoted-printable")
    msg.add_alternative("<html><style>.x{}</style><p>Html &eacute; part</p></html>", subtype="html")
    if attach:
        maintype, subtype = ("application", "octet-stream")
        msg.add_attachment(attach, maintype=maintype, subtype=subtype, filename=attach_name)
    return msg.as_bytes()


def write(tmp_path: Path, name: str, data: bytes) -> str:
    path = tmp_path / name
    path.write_bytes(data)
    return str(path)


def test_docx_joins_runs_and_skips_styles(tmp_path):
    result = tx.extract(write(tmp_path, "a.docx", make_docx("Inspection report")))
    assert result.method == "ooxml"
    assert "Inspection report" in result.text and "second & line" in result.text
    assert "STYLENOISE" not in result.text and "Alice" in result.text


def test_xlsx_and_odt(tmp_path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("xl/sharedStrings.xml", "<sst><si><t>Invoice 42</t></si><si><t>Total</t></si></sst>")
        zf.writestr("xl/worksheets/sheet1.xml", "<row><c><v>1234</v></c></row>")
    xlsx = tx.extract(write(tmp_path, "b.xlsx", buf.getvalue()))
    assert "Invoice 42\nTotal" in xlsx.text and "1234" in xlsx.text
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("mimetype", "application/vnd.oasis.opendocument.text")
        zf.writestr("content.xml", "<office:text><text:p>Lease<text:s/>contract</text:p></office:text>")
    odt = tx.extract(write(tmp_path, "c.odt", buf.getvalue()))
    assert odt.method == "odf" and "Lease contract" in odt.text


def test_zip_member_cap_marks_truncated(tmp_path):
    path = write(tmp_path, "big.docx", make_docx("x" * 50000))
    result = tx.extract(path, max_bytes=2000)
    assert result.truncated and "capped" in result.note


def test_plain_zip_lists_members_and_reads_inner_docs(tmp_path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("folder/notes.txt", "inner keyword here")
        zf.writestr("folder/photo.jpg", b"\xff\xd8binary")
        zf.writestr("folder/report.docx", make_docx("nested docx text"))
    result = tx.extract(write(tmp_path, "pack.zip", buf.getvalue()))
    assert result.method == "zip"
    assert "folder/photo.jpg" in result.text and "inner keyword here" in result.text
    assert "nested docx text" in result.text


def test_bad_zip_reports_error(tmp_path):
    result = tx.extract(write(tmp_path, "broken.docx", b"PK\x03\x04garbage"))
    assert result.error and not result.text


def test_rtf_decodes_escapes_and_skips_tables(tmp_path):
    rtf = (rb"{\rtf1\ansi\ansicpg1252{\fonttbl{\f0 Arial;}}{\colortbl;\red0;}"
           rb"{\*\generator Fake;}Relat\'f3rio de inspe\'e7\'e3o\par Caf\u233?\uc2\u8364??x\tab end"
           rb"{\pict 0a0b0c}}")
    result = tx.extract(write(tmp_path, "a.rtf", rtf))
    assert result.method == "rtf"
    assert "Relatório de inspeção\nCafé€x\tend" in result.text
    assert "Arial" not in result.text and "Fake" not in result.text and "0a0b" not in result.text


def test_rtf_saved_as_doc_is_sniffed(tmp_path):
    result = tx.extract(write(tmp_path, "letter.doc", rb"{\rtf1 Hello \{brace\} world}"))
    assert result.method == "rtf" and "Hello {brace} world" in result.text


def test_legacy_doc_utf16_both_offsets(tmp_path):
    data = (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00\x01" * 20 + "Annual summary".encode("utf-16-le")
            + b"\x00\x07" + "\x01Odd aligned text".encode("utf-16-le")[1:] + b"\x02\x03" + b"Plain ANSI caf\xe9")
    result = tx.extract(write(tmp_path, "old.doc", data))
    assert result.method == "binary-strings" and not result.degraded
    assert result.text.count("Annual summary") == 1
    assert result.text.count("Odd aligned text") == 1
    assert "Plain ANSI café" in result.text


def test_dbx_and_msg_are_marked_degraded(tmp_path):
    result = tx.extract(write(tmp_path, "Inbox.dbx", b"\x00\x01Subject: hello there\x00"))
    assert result.degraded and "mail_tool.py" in result.note and "hello there" in result.text


@pytest.mark.parametrize("ext", ["pst", "ost"])
def test_pst_is_unsupported_with_hint(tmp_path, ext):
    result = tx.extract(write(tmp_path, f"Outlook.{ext}", b"!BDN" + b"\x00" * 100))
    assert result.method == "unsupported" and "readpst" in result.note and result.degraded


def test_text_charsets(tmp_path):
    assert tx.extract(write(tmp_path, "a.txt", "café".encode("utf-8"))).text == "café"
    assert tx.extract(write(tmp_path, "b.txt", "café".encode("cp1252"))).text == "café"
    assert tx.extract(write(tmp_path, "c.txt", b"\xff\xfe" + "olá".encode("utf-16-le"))).text == "olá"
    assert tx.extract(write(tmp_path, "d.txt", "no bom text".encode("utf-16-le"))).text == "no bom text"
    assert tx.extract(write(tmp_path, "e.txt", b"\xef\xbb\xbfbom")).text == "bom"
    assert tx.decode_text(b"\xfe\xff\x00h\x00i") == "hi"
    html_doc = b'<meta charset="iso-8859-1"><script>var x;</script><p>Pre\xe7o &amp; prazo</p><br>fim'
    result = tx.extract(write(tmp_path, "f.htm", html_doc))
    assert "Preço & prazo" in result.text and "var x" not in result.text


def test_eml_decodes_headers_bodies_and_attachment_text(tmp_path):
    eml = make_eml(make_docx("attached contract text"), "contract.docx")
    result = tx.extract(write(tmp_path, "m.eml", eml))
    assert result.method == "eml"
    assert "Relatório mensal" in result.text and "ação e café" in result.text
    assert "Html é part" in result.text and ".x{}" not in result.text
    assert "[attachment: contract.docx]" in result.text and "attached contract text" in result.text


def test_mbox_splits_messages(tmp_path):
    one = make_eml()
    data = (b"From alice@example.com Mon Jan  5 10:00:00 2004\n" + one + b"\nFrom ???@??? Tue Jan 06 10:00:00 2004\n"
            + one)
    result = tx.extract(write(tmp_path, "Inbox.mbx", data))
    assert result.method == "mbox" and result.text.count("Relatório mensal") == 2
    assert result.text.count(tx.MESSAGE_SEP) == 1 and not result.degraded


def test_image_needs_ocr(tmp_path):
    result = tx.extract(write(tmp_path, "scan.JPG", b"\xff\xd8\xff"))
    assert result.method == "image" and "OCR" in result.note and result.text == ""


def test_size_cap_reported(tmp_path):
    result = tx.extract(write(tmp_path, "big.txt", b"a" * 1000), max_bytes=10)
    assert result.truncated and result.text == "a" * 10 and "first 10 bytes" in result.note


def test_missing_file_reports_error(tmp_path):
    result = tx.extract(str(tmp_path / "nope.doc"))
    assert result.error and result.method == "read"


def test_ext_of_and_sniff():
    assert tx.ext_of("/A/B/Report.Final.PDF") == "pdf"
    assert tx.ext_of("C:\\x\\noext") == "" and tx.ext_of("/x/.hidden") == ""
    assert tx.sniff(b"From - Mon Jan 05 10:00:00 2004\n", "") == "mbox"  # Thunderbird, no extension
    assert tx.sniff(b"From the landlord: lease signed on 2004\n", "txt") == "text"
    assert tx.sniff(b"From the landlord: lease signed on 2004\n", "") == "binary"


def test_corrupt_input_never_raises(monkeypatch, tmp_path):
    def boom(data, max_bytes, depth):
        raise ValueError("bad")
    monkeypatch.setitem(tx._HANDLERS, "rtf", boom)
    result = tx.extract(write(tmp_path, "x.rtf", rb"{\rtf1 x}"))
    assert "ValueError" in result.error


def test_pdf_naive_fallback_is_degraded(monkeypatch, tmp_path):
    monkeypatch.setattr(tx.deps, "which", lambda tool: None)
    path = write(tmp_path, "a.pdf", make_pdf(["Signed agreement \\(copy\\) \\101"], compress=True))
    result = tx.extract(path)
    assert result.method == "pdf-naive" and result.degraded
    assert "Signed agreement (copy) A" in result.text and "pdftotext" in result.note
    assert tx.pdf_word_count(path) == 3


def test_pdf_naive_on_unreadable(monkeypatch, tmp_path):
    monkeypatch.setattr(tx.deps, "which", lambda tool: None)
    assert tx.extract_pdf(str(tmp_path / "missing.pdf")).error
    assert tx.pdf_naive_text(b"stream\nno end") == ""


@pytest.mark.skipif(not HAS_PDFTOTEXT, reason="pdftotext not installed")
def test_pdf_with_pdftotext_and_word_count(tmp_path):
    path = write(tmp_path, "b.pdf", make_pdf(["Page one words here", "Second page"]))
    result = tx.extract(path)
    assert result.method == "pdftotext" and "Page one words here" in result.text and "Second page" in result.text
    assert tx.pdf_word_count(path) == 6


@pytest.mark.skipif(not HAS_PDFTOTEXT, reason="pdftotext not installed")
def test_pdftotext_failure_falls_back(tmp_path):
    result = tx.extract(write(tmp_path, "c.pdf", b"%PDF-1.4 garbage"))
    assert result.method == "pdf-naive" and result.degraded


def test_pdftotext_timeout_and_oserror(monkeypatch, tmp_path):
    import subprocess

    monkeypatch.setattr(tx.deps, "which", lambda tool: "/bin/pdftotext")

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("pdftotext", 1)
    monkeypatch.setattr(tx.subprocess, "run", timeout)
    assert "timed out" in tx._pdftotext("x.pdf", 1)[1]

    def oserror(*args, **kwargs):
        raise OSError("no exec")
    monkeypatch.setattr(tx.subprocess, "run", oserror)
    assert "failed" in tx._pdftotext("x.pdf", 1)[1]


@pytest.mark.skipif(not HAS_PDFTOTEXT, reason="pdftotext not installed")
def test_pdf_attachment_inside_eml(tmp_path):
    eml = make_eml(make_pdf(["Attached scan text"]), "scan.pdf")
    result = tx.extract(write(tmp_path, "n.eml", eml))
    assert "Attached scan text" in result.text


def test_unsupported_store_is_not_read(tmp_path, monkeypatch):
    def no_read(path, max_bytes):
        raise AssertionError("must not read a PST")
    monkeypatch.setattr(tx, "_read_capped", no_read)
    assert tx.extract(write(tmp_path, "big.pst", b"!BDN" * 10)).method == "unsupported"


# ---------------------------------------------------------------- mail edge cases (old Outlook Express / WLM mail)

def test_multipart_without_boundary_keeps_body(tmp_path):
    data = b'Subject: s\nContent-Type: multipart/mixed; boundary="XYZ"\n\nthe lease text is here\n'
    result = tx.extract(write(tmp_path, "broken.eml", data))
    assert "the lease text is here" in result.text and result.degraded and "boundary" in result.note


def test_raw_8bit_headers_decode_as_cp1252(tmp_path):
    data = b"From: Jos\xe9 <jose@example.com>\nSubject: Relat\xf3rio de inspe\xe7\xe3o\n\nbody\n"
    result = tx.extract(write(tmp_path, "oe.eml", data))
    assert "Subject: Relatório de inspeção" in result.text and "From: José" in result.text


def test_forwarded_message_headers_are_included(tmp_path):
    inner = EmailMessage()
    inner["Subject"] = "Inner inspection notice"
    inner["From"] = "carol@example.com"
    inner.set_content("inner body")
    outer = EmailMessage()
    outer["Subject"] = "Fwd"
    outer.set_content("see below")
    outer.add_attachment(inner)
    result = tx.extract(write(tmp_path, "fwd.eml", outer.as_bytes()))
    assert "[attached message]" in result.text and "Subject: Inner inspection notice" in result.text
    assert "From: carol@example.com" in result.text and "inner body" in result.text


def test_attachment_kind_comes_from_content_not_name(tmp_path):
    msg = EmailMessage()
    msg["Subject"] = "scan"
    msg.set_content("body")
    msg.add_attachment(rb"{\rtf1 secret inspection text}", maintype="application", subtype="octet-stream",
                       filename="scan.dat")
    msg.add_attachment(rb"{\rtf1 unnamed rtf text}", maintype="application", subtype="rtf")
    msg.add_attachment(b"\x00\x01binary noise words\x00", maintype="application", subtype="octet-stream",
                       filename="blob.dat")
    del msg.get_payload()[2]["Content-Disposition"]
    result = tx.extract(write(tmp_path, "att.eml", msg.as_bytes()))
    assert "[attachment: scan.dat]\nsecret inspection text" in result.text
    assert "unnamed application/rtf" in result.text and "unnamed rtf text" in result.text
    assert "[attachment: blob.dat]" in result.text and "binary noise words" not in result.text


def test_html_body_without_content_type_is_stripped(tmp_path):
    data = b"Subject: x\n\n<html><body><p>Hello &amp; welcome</p></body></html>\n"
    result = tx.extract(write(tmp_path, "h.eml", data))
    assert "Hello & welcome" in result.text and "<p>" not in result.text


def test_mbox_keeps_from_lines_in_bodies_and_decodes_each_message(tmp_path):
    data = (b"From - Mon Jan 05 10:00:00 2004\nSubject: first\nContent-Type: text/plain; charset=iso-8859-1\n"
            b"Content-Transfer-Encoding: quoted-printable\n\nline one\nFrom the landlord: lease attached\n"
            b"inspe=E7=E3o segunda\n\nFrom ???@??? Tue Jan 06 10:00:00 2004\nSubject: second\n\nbody two\n")
    result = tx.extract(write(tmp_path, "In.mbx", data))
    first, second = result.text.split(tx.MESSAGE_SEP)
    assert "From the landlord: lease attached" in first and "inspeção segunda" in first
    assert "Subject: second" in second and not result.degraded


def test_mbox_bad_message_does_not_hide_the_others(tmp_path, monkeypatch):
    calls = []
    original = tx.eml_text

    def flaky(data, max_bytes, depth):
        calls.append(data)
        if b"Subject: bad" in data:
            raise ValueError("embedded null character")
        return original(data, max_bytes, depth)
    monkeypatch.setattr(tx, "eml_text", flaky)
    data = b"".join(b"From - Mon Jan 05 10:00:0%d 2004\nSubject: %s\n\nbody %s\n\n" % (i, name, name)
                    for i, name in enumerate((b"good1", b"bad", b"good2")))
    result = tx.extract(write(tmp_path, "In.mbox", data))
    assert len(calls) == 3 and "body good1" in result.text and "body good2" in result.text
    assert "body bad" in result.text and result.degraded and "1 unparsable" in result.note


def test_text_file_starting_with_from_is_not_mbox(tmp_path):
    result = tx.extract(write(tmp_path, "note.txt", b"From the landlord: lease signed on 2004\nsecond line\n"))
    assert result.method == "text" and result.text.startswith("From the landlord")


def test_extensionless_thunderbird_store_is_mbox(tmp_path):
    data = b"From - Mon Jan 05 10:00:00 2004\nSubject: tb\n\nthunderbird body\n"
    result = tx.extract(write(tmp_path, "Inbox", data))
    assert result.method == "mbox" and "thunderbird body" in result.text


# ---------------------------------------------------------------- legacy binaries, RTF and PDF edge cases

def test_binary_strings_keep_cp1252_punctuation_and_utf16_quotes():
    assert tx.binary_strings(b"\x00\x01the tenant\x92s lease\x00") == "the tenant’s lease"
    utf16 = "the tenant’s lease “signed”".encode("utf-16-le")
    assert tx.binary_strings(b"\x00\x00" + utf16 + b"\x00\x00") == "the tenant’s lease “signed”"
    assert tx.binary_strings(b"\x00\x01" + "inspeção".encode("utf-8") + b"\x00") == "inspeção"


def test_utf8_text_with_unknown_extension(tmp_path):
    result = tx.extract(write(tmp_path, "notes.sql", "relatório de inspeção\n".encode()))
    assert result.method == "text" and result.text == "relatório de inspeção\n"


def rtf(source: str) -> str:
    """Run rtf_to_text on source written with '/' instead of backslashes."""
    return tx.rtf_to_text(source.replace("/", "\\").encode("latin-1"))


def test_rtf_text_boxes_code_pages_and_bad_escapes():
    body = rtf("{/rtf1/ansi body {/shp{/*/shpinst{/sp{/sn fillColor}{/sv 1}}{/shptxt textbox words}}} end}")
    assert body == "body textbox words end"
    assert rtf("{/rtf1/mac/ansicpg10000 caf/'8e x}") == "café x"
    assert rtf("{/rtf1/ansicpg77777 caf/'e9}") == "café"
    assert rtf("{/rtf1 a/u" + "9999999999?b}") == "ab"
    assert rtf("{/rtf1/ansi/ansicpg932 /'93/'fa/'96/'7b}") == "日本"


def test_rtf_surrogate_pairs_are_combined():
    text = rtf("{/rtf1/ansi lease /u-10179?/u-8704? x /u-10179?y}")
    assert text == "lease \U0001F600 x �y"
    text.encode("utf-8")  # no lone surrogates left


def make_scan_pdf(pages_with_text: int = 0) -> bytes:
    """Build a PDF whose image stream holds noise that looks like text operators."""
    noise = b"BT (lorem ipsum dolor sit amet) Tj ET \xff\xd8" * 400
    image = (b"4 0 obj\n<< /Type /XObject /Subtype /Image /Width 10 /Height 10 /Filter /DCTDecode /Length %d >>\n"
             b"stream\n" % len(noise) + noise + b"\nendstream\nendobj\n")
    bad_flate = b"5 0 obj\n<< /Length 30 /Filter /FlateDecode >>\nstream\nBT (fake words here) Tj ET xx\nendstream\n"
    lzw = b"6 0 obj\n<< /Length 30 /Filter /LZWDecode >>\nstream\nBT (more fake words) Tj ET\nendstream\nendobj\n"
    text = make_pdf(["real words on the page"] * pages_with_text, compress=True) if pages_with_text else b"%PDF-1.4\n"
    return text + image + bad_flate + lzw


def test_pdf_naive_skips_image_and_undecodable_streams(monkeypatch, tmp_path):
    monkeypatch.setattr(tx.deps, "which", lambda tool: None)
    assert tx.pdf_word_count(write(tmp_path, "scan.pdf", make_scan_pdf())) == 0
    assert tx.pdf_word_count(write(tmp_path, "text.pdf", make_scan_pdf(1))) == 5


@pytest.mark.skipif(not HAS_PDFTOTEXT, reason="pdftotext not installed")
def test_pdf_page_words_per_page(tmp_path):
    counts, result = tx.pdf_page_words(write(tmp_path, "mixed.pdf", make_pdf(["one two three", "", "four"])))
    assert counts == [3, 0, 1] and result.method == "pdftotext" and not result.error


def test_pdf_page_words_naive_and_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(tx.deps, "which", lambda tool: None)
    counts, result = tx.pdf_page_words(write(tmp_path, "a.pdf", make_pdf(["alpha beta", "gamma"])))
    assert counts == [3] and result.method == "pdf-naive"
    assert tx.pdf_page_words(str(tmp_path / "missing.pdf"))[1].error


def test_binary_strings_utf8_inside_cp1252_and_other_scripts():
    mixed = b"\x00\x01inspe\xc3\xa7\xc3\xa3o \xe2\x80\x9cx\xe2\x80\x9d caf\xe9 \xc3\x81rea \x92s\x00"
    assert tx.binary_strings(mixed) == "inspeção “x” café Área ’s"
    cyrillic = "Привет ™ €5".encode("utf-16-le")
    assert tx.binary_strings(b"\x00\x00" + cyrillic + b"\x00\x00") == "Привет ™ €5"
    assert tx.binary_strings(b"a b c d " + b" " * 16 + b"\x00") == "a b c d " + " " * 16  # no U+2020 junk


def test_binary_strings_chunks_keep_runs_whole(monkeypatch):
    monkeypatch.setattr(tx, "BINARY_CHUNK", 16)
    words = [f"word{n:02d}run" for n in range(12)]
    data = b"\x01".join(w.encode() for w in words) + b"\x00\x00" + b"\x00\x00".join(
        w.encode("utf-16-le") for w in words)
    assert tx.binary_strings(data).split("\n") == words + words


def test_binary_strings_keep_cp1252_capitals_before_punctuation():
    assert tx.binary_strings(b"\x00JOS\xc9\x92S CAF\xc9\x94\x00") == "JOSÉ’S CAFÉ”"
