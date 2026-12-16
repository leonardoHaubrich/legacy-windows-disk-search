"""Best-effort text extraction from the document and mail formats found on old Windows disks.

extract(path) never raises for bad content: it returns an Extracted result whose `degraded`,
`truncated`, `note` and `error` fields say how complete the text is, so callers can report
coverage instead of dropping files silently. Sources are only ever opened for reading.
"""
from __future__ import annotations

import codecs
import email
import html
import io
import mimetypes
import os
import re
import subprocess
import tempfile
import zipfile
import zlib
from dataclasses import dataclass
from email import policy
from email.message import Message
from typing import Callable, Dict, List, Optional, Tuple

from lwds import deps, mail

DEFAULT_MAX_BYTES = 256 * 1024 * 1024
"""Bytes read from one file (and decompressed from one archive) before text is marked truncated."""
PDF_TIMEOUT = 120
MAX_DEPTH = 2  # nested containers (mail -> attachment -> zip) followed at most this deep
HEAD_BYTES = 512  # bytes given to sniff(): magic numbers and an mbox envelope line
MESSAGE_SEP = "\f"
"""Separator between messages in mbox text (like pdftotext pages): page N = message N."""

IMAGE_EXTS = frozenset("jpg jpeg png tif tiff bmp gif".split())
TEXT_EXTS = frozenset("txt csv tsv log ini md json xml html htm xhtml".split())
MAIL_EXTS = frozenset("eml nws mht mhtml".split())
MBOX_EXTS = frozenset("mbox mbx".split())
LEGACY_EXTS = frozenset("doc dot xls xlt ppt pps wps wri msg dbx".split())
UNSUPPORTED = {
    "pst": "Outlook PST store: convert to .eml first (mail_tool.py convert, needs readpst)",
    "ost": "Outlook OST store: convert to .eml first (mail_tool.py convert, needs readpst)",
    "imm": "IncrediMail store: not supported",
}
RAW_NOTES = {
    "dbx": "Outlook Express DBX scanned as raw strings; mail_tool.py convert recovers whole messages",
    "msg": "Outlook .msg scanned as raw OLE strings (attachments not decoded)",
}

_OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_TAG = re.compile(r"<[^>]{0,4096}>")
_XML_BREAK = re.compile(
    r"</(?:w:p|a:p|text:p|text:h|si|row|w:tr|table:table-row)>|<(?:w:br|w:cr|text:line-break)\b[^>]{0,200}>")
_XML_SPACE = re.compile(r"<(?:w:tab|text:tab|text:s|w:cell)\b[^>]{0,200}/?>|</(?:c|w:tc|table:table-cell)>")
_SCRIPT = re.compile(r"<(script|style)\b[^>]{0,2048}>.*?</\1\s{0,8}>", re.I | re.S)
_HTML_BREAK = re.compile(r"<(?:br|/p|/div|/tr|/li|/h[1-6])\b[^>]{0,200}>", re.I)
# 8-bit runs include 0x80-0x9f (cp1252 quotes, dashes, euro) and UTF-8 sequences.
_PRINTABLE_8 = re.compile(rb"[\x20-\x7e\x80-\xff\t]{4,}")
# UTF-16LE units: Latin-1 text (and tab/CR/LF), Latin Extended/Greek/Cyrillic (U+0100-U+04FF),
# general punctuation such as curly quotes, dashes and the euro sign, and the trade mark sign.
_PRINTABLE_16 = re.compile(rb"(?:[\t\n\r\x20-\x7e\xa0-\xff]\x00|[\x00-\xff][\x01-\x04]|[\x10-\x1f\x21-\x27\x30-\x3a\xac]\x20"
                           rb"|\x22\x21){4,}")
_BORDER_8 = re.compile(rb"[\x00-\x08\x0a-\x1f\x7f]")
_BORDER_16 = re.compile(rb"\x00\x00")  # never inside a UTF-16 run (a unit is never 00 00)
_ENVELOPE = re.compile(rb"From \S{1,256} +[^\r\n]{0,80}\d{1,2}:\d{2}")
_LOOKS_HTML = re.compile(r"^\s{0,200}<(?:!doctype html|html|head|body)\b", re.I)
_CHARSET_DECL = re.compile(rb"""(?:charset|encoding)\s{0,4}=\s{0,4}["']?([A-Za-z0-9_.:-]{2,40})""", re.I)
_SKIP_XML = re.compile(r"theme|styles\.xml$|settings|fonttable|_rels|printersettings|calcchain|"
                       r"slidelayout|slidemaster|presprops|viewprops|tablestyles|numbering", re.I)


@dataclass
class Extracted:
    """Result of one extraction.

    Attributes:
        text: Extracted text (may be partial; see the flags).
        method: How it was obtained, e.g. 'ooxml', 'pdftotext', 'pdf-naive', 'binary-strings'.
        degraded: True when a weaker fallback was used and text may be missing.
        truncated: True when a size cap stopped reading before the end.
        note: Human readable explanation of degraded/truncated/unsupported.
        error: Non-empty when nothing could be extracted because of an error.
    """

    text: str = ""
    method: str = ""
    degraded: bool = False
    truncated: bool = False
    note: str = ""
    error: str = ""


def ext_of(name: str) -> str:
    """Return the lowercase extension of a file name without the dot ('' when none)."""
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    return base.rsplit(".", 1)[-1].lower() if "." in base.strip(".") else ""


def sniff(head: bytes, ext: str) -> str:
    """Return the format family from magic bytes, falling back to the extension."""
    if head.startswith(b"%PDF"):
        return "pdf"
    if head.startswith(b"PK\x03\x04"):
        return "zip"
    if head.startswith(b"{\\rtf"):
        return "rtf"
    if head.startswith(_OLE_MAGIC):
        return "ole"
    if ext in IMAGE_EXTS:
        return "image"
    if ext in UNSUPPORTED:
        return "unsupported"
    if ext in MAIL_EXTS:
        return "eml"
    if ext in MBOX_EXTS:
        return "mbox"
    if ext in TEXT_EXTS:
        return "text"
    if _ENVELOPE.match(head):  # Thunderbird/Mozilla stores have no extension
        return "mbox"
    return "binary"


def _join(note: str, extra: str) -> str:
    return f"{note}; {extra}" if note else extra


def _worth_text(name: str, method: str = "") -> bool:
    """Return True when a nested member/attachment is worth its text.

    Known document extensions qualify, and so does any payload whose content was recognised
    (method other than raw strings), whatever its name (scan.dat holding RTF or PDF).
    """
    ext = ext_of(name)
    if method and method not in ("binary-strings", "image", "unsupported"):
        return True
    kind = sniff(b"", ext)
    return kind not in ("binary", "image", "unsupported") or ext in LEGACY_EXTS or ext in (
        "docx", "xlsx", "pptx", "odt", "ods", "odp", "rtf", "pdf", "zip")


# ---------------------------------------------------------------- zip containers (OOXML, ODF)

def _xml_text(xml: str) -> str:
    """Turn office XML into text: paragraph/row ends become newlines, other tags vanish."""
    xml = _XML_BREAK.sub("\n", xml)
    xml = _XML_SPACE.sub(" ", xml)
    return html.unescape(_TAG.sub("", xml))


def _zip_parts(names: List[str]) -> Tuple[str, List[str]]:
    """Choose which members of a zip carry document text; returns (method, members)."""
    if "[Content_Types].xml" in names:
        parts = [n for n in names if re.match(r"(word|xl|ppt)/.*\.xml$", n) and not _SKIP_XML.search(n)]
        parts.sort(key=lambda n: [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", n)])
        return "ooxml", parts + [n for n in names if n == "docProps/core.xml"]
    if "content.xml" in names:
        return "odf", [n for n in ("content.xml", "styles.xml", "meta.xml") if n in names]
    return "zip", []


def _from_zip(data: bytes, max_bytes: int, depth: int) -> Extracted:
    """Extract text from OOXML/ODF documents; plain archives give member names and inner text."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, ValueError) as exc:
        return Extracted(method="zip", error=f"bad zip: {exc}")
    names = zf.namelist()
    method, parts = _zip_parts(names)
    result = Extracted(method=method)
    budget = max_bytes
    chunks: List[str] = []
    for name in parts:
        try:
            with zf.open(name) as member:
                raw = member.read(budget + 1)
        except (zipfile.BadZipFile, OSError, RuntimeError, zlib.error, EOFError) as exc:
            result.degraded, result.note = True, _join(result.note, f"{name}: {exc}")
            continue
        if len(raw) > budget:
            raw, result.truncated = raw[:budget], True
            result.note = _join(result.note, f"decompressed text capped at {max_bytes} bytes")
        budget -= len(raw)
        chunks.append(_xml_text(raw.decode("utf-8", "replace")))
        if budget <= 0:
            break
    if method == "zip":
        chunks.append("\n".join(names))
        _zip_inner(zf, names, max_bytes, depth, chunks, result)
    result.text = "\n".join(chunks)
    return result


def _zip_inner(zf: zipfile.ZipFile, names: List[str], max_bytes: int, depth: int,
               chunks: List[str], result: Extracted) -> None:
    """Extract documents stored inside a plain zip archive (one level, size capped)."""
    if depth >= MAX_DEPTH:
        result.note = _join(result.note, "nested archive members not opened (depth limit)")
        return
    for info in zf.infolist():
        if info.is_dir() or not _worth_text(info.filename):
            continue
        try:
            with zf.open(info) as member:
                raw = member.read(max_bytes + 1)
        except (zipfile.BadZipFile, OSError, RuntimeError, zlib.error, EOFError) as exc:
            result.degraded, result.note = True, _join(result.note, f"{info.filename}: {exc}")
            continue
        inner = extract_bytes(raw[:max_bytes], info.filename, max_bytes=max_bytes, depth=depth + 1)
        chunks.append(f"[member: {info.filename}]\n{inner.text}")
        result.truncated = result.truncated or inner.truncated or len(raw) > max_bytes


# ---------------------------------------------------------------- RTF

_RTF_TOKEN = re.compile(r"\\([a-zA-Z]{1,32})(-?\d{1,10})? ?|\\'([0-9a-fA-F]{2})|\\([^a-zA-Z])|([{}])|"
                        r"([^\\{}\r\n]{1,4096})|[\r\n]{1,4096}")
_RTF_SKIP_DEST = frozenset("""fonttbl colortbl stylesheet listtable listoverridetable rsidtbl pict object
    themedata colorschememapping datastore latentstyles xmlnstbl generator filetbl revtbl bkmkstart
    bkmkend fldinst sp""".split())
_RTF_KEEP_DEST = frozenset({"shpinst", "shptxt"})  # text boxes: {\*\shpinst ...{\shptxt ...}}
_RTF_BREAK = {"par": "\n", "line": "\n", "sect": "\n", "page": "\n", "row": "\n", "tab": "\t",
              "cell": " ", "emdash": "-", "endash": "-", "bullet": "*", "lquote": "'", "rquote": "'",
              "ldblquote": '"', "rdblquote": '"'}
_RTF_SYMBOL = {"~": " ", "-": "", "_": "-", "\\": "\\", "{": "{", "}": "}"}
_RTF_CODEPAGES = {"10000": "mac_roman", "10001": "shift_jis", "10006": "mac_greek", "10007": "mac_cyrillic",
                  "10029": "mac_latin2", "10079": "mac_iceland", "10081": "mac_turkish"}
_SURROGATE = re.compile("[\ud800-\udfff]")


def _rtf_codec(number: str) -> str:
    """Return a Python codec for an RTF \\ansicpgN value (cp1252 when unknown)."""
    name = _RTF_CODEPAGES.get(number, f"cp{number}")
    try:
        return codecs.lookup(name).name
    except LookupError:
        return "cp1252"


def _join_surrogates(text: str) -> str:
    """Combine UTF-16 surrogate pairs (how RTF writes emoji) and replace lone halves."""
    if not _SURROGATE.search(text):
        return text
    return text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")


def rtf_to_text(data: bytes) -> str:
    """Strip RTF control words and decode \\'hh (ANSI code page, multi-byte too) and \\uN escapes."""
    src = data.decode("latin-1")
    cp_match = re.search(r"\\ansicpg(\d{3,5})", src[:4096])
    codepage = _rtf_codec(cp_match.group(1)) if cp_match else "cp1252"
    out: List[str] = []
    pending = bytearray()  # consecutive \\'hh bytes, decoded together for DBCS code pages
    stack: List[Tuple[bool, int]] = []
    skip, uc, pending_skip = False, 1, 0
    for word, arg, hexbyte, symbol, brace, text in _rtf_tokens(src):
        if pending and not (hexbyte and not pending_skip and not skip):
            out.append(pending.decode(codepage, "replace"))
            pending.clear()
        if brace:
            if brace == "{":
                stack.append((skip, uc))
            elif stack:
                skip, uc = stack.pop()
            pending_skip = 0
            continue
        if pending_skip and (hexbyte or text or symbol):
            if not text:
                pending_skip -= 1
                continue
            consumed = min(len(text), pending_skip)
            text, pending_skip = text[consumed:], pending_skip - consumed
            if not text:
                continue
        if symbol == "*":
            skip = True
        elif word:
            if word in _RTF_KEEP_DEST:
                skip = stack[-1][0] if stack else False
            elif word in _RTF_SKIP_DEST:
                skip = True
            elif word == "uc" and arg:
                uc = int(arg)
            elif word == "u" and arg and not skip:
                code = int(arg)
                code = code + 65536 if code < 0 else code
                if 0 < code <= 0x10FFFF:
                    out.append(chr(code))
                pending_skip = uc
            elif word in _RTF_BREAK and not skip:
                out.append(_RTF_BREAK[word])
        elif skip:
            continue
        elif hexbyte:
            pending.append(int(hexbyte, 16))
        elif symbol:
            out.append(_RTF_SYMBOL.get(symbol, ""))
        elif text:
            out.append(text)
    if pending:
        out.append(pending.decode(codepage, "replace"))
    return _join_surrogates("".join(out))


def _rtf_tokens(src: str):
    """Yield RTF tokens as (word, arg, hexbyte, symbol, brace, text) tuples."""
    for match in _RTF_TOKEN.finditer(src):
        yield match.groups()


# ---------------------------------------------------------------- PDF

_PDF_STREAM = re.compile(rb"(?<!end)stream\r?\n")
_PDF_IMAGE = re.compile(rb"/Subtype\s*/Image|/DCTDecode|/CCITTFaxDecode|/JPXDecode|/JBIG2Decode")
_PDF_FILTER = re.compile(rb"/Filter\b")
_PDF_WORD = re.compile(r"[^\W\d_]{2,}")
_PDF_STRING = re.compile(rb"\(((?:\\.|[^\\()]){0,4096})\)", re.S)
_PDF_ESC = {b"n": b"\n", b"r": b"\r", b"t": b"\t", b"b": b"", b"f": b"", b"(": b"(", b")": b")",
            b"\\": b"\\"}


def _pdf_unescape(raw: bytes) -> str:
    """Decode a PDF literal string (escapes and octal codes); bytes taken as cp1252."""
    out = bytearray()
    i = 0
    while i < len(raw):
        ch = raw[i:i + 1]
        if ch == b"\\" and i + 1 < len(raw):
            octal = re.match(rb"[0-7]{1,3}", raw[i + 1:i + 4])
            if octal:
                out.append(int(octal.group(0), 8) & 0xFF)
                i += 1 + len(octal.group(0))
                continue
            out += _PDF_ESC.get(raw[i + 1:i + 2], raw[i + 1:i + 2])
            i += 2
            continue
        out += ch
        i += 1
    return out.decode("cp1252", "replace")


def pdf_naive_text(data: bytes) -> str:
    """Scan PDF content streams (inflating Flate streams) for literal text strings.

    Misses text drawn with CID fonts or hex strings; callers must mark the result degraded.
    """
    pieces: List[str] = []
    for match in _PDF_STREAM.finditer(data):
        end = data.find(b"endstream", match.end())
        if end < 0:
            break
        head = data[max(0, match.start() - 2048):match.start()]
        head = head[head.rfind(b"obj") + 1:]  # the stream's own dictionary
        if _PDF_IMAGE.search(head):
            continue  # image data: noise that only looks like text operators
        body = data[match.end():end]
        if b"FlateDecode" in head:
            try:
                body = zlib.decompressobj().decompress(body, 64 * 1024 * 1024)
            except zlib.error:
                continue
        elif _PDF_FILTER.search(head):
            continue  # other encodings (LZW, ASCII85, ...) are not decoded here
        if b"BT" not in body:
            continue
        for block in re.findall(rb"BT(.*?)ET", body, re.S):
            words = [_pdf_unescape(s) for s in _PDF_STRING.findall(block)]
            pieces.append("".join(words))
    return "\n".join(pieces)


def _pdftotext(path: str, timeout: int) -> Tuple[Optional[str], str]:
    """Run pdftotext; returns (text or None when unavailable/failed, note)."""
    exe = deps.which("pdftotext")
    if not exe:
        return None, deps.install_hint("pdftotext")
    try:
        proc = subprocess.run([exe, "-q", "-enc", "UTF-8", path, "-"], capture_output=True,
                              timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return None, f"pdftotext timed out after {timeout}s"
    except OSError as exc:
        return None, f"pdftotext failed: {exc}"
    if proc.returncode != 0 and not proc.stdout:
        return None, f"pdftotext exit {proc.returncode}"
    return proc.stdout.decode("utf-8", "replace"), ""


def extract_pdf(path: str, max_bytes: int = DEFAULT_MAX_BYTES, timeout: int = PDF_TIMEOUT) -> Extracted:
    """Extract PDF text with pdftotext, or a naive stream scan marked degraded."""
    text, note = _pdftotext(path, timeout)
    if text is not None:
        return Extracted(text=text, method="pdftotext")
    try:
        data, truncated = _read_capped(path, max_bytes)
    except OSError as exc:
        return Extracted(method="pdf-naive", error=str(exc))
    return Extracted(text=pdf_naive_text(data), method="pdf-naive", degraded=True, truncated=truncated,
                     note=_join(note, "naive PDF scan, text may be missing"))


def pdf_word_count(path: str, timeout: int = PDF_TIMEOUT) -> int:
    """Return the number of words (2+ letters) in a PDF's text layer; 0 when unreadable."""
    return sum(pdf_page_words(path, timeout)[0])


def pdf_page_words(path: str, timeout: int = PDF_TIMEOUT) -> Tuple[List[int], Extracted]:
    """Return words per page of a PDF's text layer and the extraction result (check its error).

    Pages come from pdftotext form feeds; the naive fallback has no pages and gives one count.
    """
    result = extract_pdf(path, timeout=timeout)
    text = result.text
    if result.method == "pdftotext":
        pages = text[:-1].split("\f") if text.endswith("\f") else text.split("\f")  # \f ends each page
    else:
        pages = [text]
    counts = [len(_PDF_WORD.findall(page)) for page in pages]
    result.text = ""
    return counts, result


# ---------------------------------------------------------------- plain text, legacy binaries

def decode_text(data: bytes) -> str:
    """Decode bytes using BOM, declared charset, UTF-16 heuristics, UTF-8, then cp1252."""
    for bom, codec in ((b"\xef\xbb\xbf", "utf-8-sig"), (b"\xff\xfe", "utf-16-le"), (b"\xfe\xff", "utf-16-be")):
        if data.startswith(bom):
            return data[len(bom):].decode(codec.replace("-sig", ""), "replace")
    head = data[:4096]
    if len(head) >= 8 and head[1::2].count(0) > len(head) // 4 and head[0::2].count(0) < len(head) // 16:
        return data.decode("utf-16-le", "replace")
    declared = _CHARSET_DECL.search(head)
    if declared:
        try:
            return data.decode(declared.group(1).decode("ascii"), "strict")
        except (LookupError, UnicodeDecodeError):
            pass
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("cp1252", "replace")


def html_to_text(markup: str) -> str:
    """Strip scripts, styles and tags from HTML; keep line structure; unescape entities."""
    markup = _SCRIPT.sub(" ", markup)
    markup = _HTML_BREAK.sub("\n", markup)
    return html.unescape(_TAG.sub(" ", markup))


# cp1252 with its five undefined bytes kept as the C1 controls of the same value (so they round-trip).
_CP1252_TABLE = "".join(chr(b) if c == "\ufffd" else c for b, c in enumerate(bytes(range(256)).decode("cp1252", "replace")))
_CP1252_BYTES = {c: b for b, c in enumerate(_CP1252_TABLE)}
_CONT = re.escape(_CP1252_TABLE[0x80:0xC0])
# Only UTF-8 sequences for Latin-1/Latin Extended-A letters (lead C2-C5) and for punctuation, euro
# and trade mark (E2 80/81/82/84) are repaired: other pairs are more likely real cp1252 ('É’').
_MOJIBAKE = re.compile(f"[\u00c2-\u00c5][{_CONT}]|\u00e2[\u20ac\x81\u201a\u201e][{_CONT}]")


def _fix_mojibake(match: "re.Match[str]") -> str:
    """Turn UTF-8 bytes read as cp1252 ('Ã§', 'â€œ') back into the character they encode."""
    try:
        return bytes(_CP1252_BYTES[c] for c in match.group(0)).decode("utf-8")
    except UnicodeDecodeError:
        return match.group(0)


def _decode_chunk(runs: List[bytes]) -> str:
    """Decode 8-bit runs as cp1252, repairing Latin UTF-8 sequences inside them (a mail body or note
    stored as UTF-8 in a legacy file); whole UTF-8 text files are read by _utf8_text instead."""
    blob = b"\n".join(runs)
    if blob.isascii():
        return blob.decode("ascii")
    return _MOJIBAKE.sub(_fix_mojibake, codecs.charmap_decode(blob, "strict", _CP1252_TABLE)[0])


BINARY_CHUNK = 4 * 1024 * 1024
"""Bytes scanned at a time by binary_strings(), so huge files do not hold millions of run objects."""


def _scan_runs(data: bytes, pattern: "re.Pattern[bytes]", border: "re.Pattern[bytes]",
               decode: Callable[[List[bytes]], str]) -> List[str]:
    """Return decoded runs of pattern, one string per chunk.

    Chunks end just after a border match (bytes that cannot be inside a run), so runs are never
    split unless BINARY_CHUNK bytes pass without one.
    """
    pieces: List[str] = []
    pos, size = 0, len(data)
    while pos < size:
        end = size
        if size - pos > BINARY_CHUNK:
            limit = pos + 2 * BINARY_CHUNK
            cut = border.search(data, pos + BINARY_CHUNK, limit)
            end = cut.start() + 1 if cut else (size if limit >= size else pos + BINARY_CHUNK)
        runs = pattern.findall(data, pos, end)
        if runs:
            pieces.append(decode(runs))
        pos = end
    return pieces


def binary_strings(data: bytes) -> str:
    """Return printable 8-bit runs (UTF-8 or cp1252) plus UTF-16LE runs (both byte alignments)."""
    pieces = _scan_runs(data, _PRINTABLE_8, _BORDER_8, _decode_chunk)
    pieces += _scan_runs(data, _PRINTABLE_16, _BORDER_16, lambda runs: b"\n\x00".join(runs).decode("utf-16-le", "replace"))
    return "\n".join(pieces)


def _utf8_text(data: bytes) -> Optional[str]:
    """Return data as text when it is NUL-free valid UTF-8 (a .sql/.php/extensionless text file)."""
    if b"\x00" in data[:65536]:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


# ---------------------------------------------------------------- mail

MAIL_HEADERS = ("Date", "From", "To", "Cc", "Subject")


def _header_lines(msg: Message) -> List[str]:
    """Return 'Name: value' lines; 8-bit (cp1252) and RFC 2047 values are decoded, never raising."""
    lines = []
    for name in MAIL_HEADERS:
        try:
            value = mail.header(msg, name)
        except Exception:  # noqa: BLE001 - malformed headers raise many types
            value = ""
        lines.append(f"{name}: {value}")
    return lines


def _part_text(part: Message) -> str:
    """Decode a text/* part using its charset with cp1252 fallback; HTML is stripped."""
    payload = part.get_payload(decode=True) or b""
    charset = part.get_content_charset() or ""
    try:
        text = payload.decode(charset or "utf-8")
    except (LookupError, UnicodeDecodeError):
        text = decode_text(payload)
    if part.get_content_subtype() == "html" or (part.get("Content-Type") is None and _LOOKS_HTML.match(text)):
        return html_to_text(text)
    return text


def _raw_body(part: Message) -> bytes:
    """Return the undecoded body of a part whose MIME structure could not be parsed."""
    payload = part.get_payload()
    if isinstance(payload, str):
        return payload.encode("ascii", "surrogateescape")
    return b""  # pragma: no cover - only called on non-multipart parts


def _attachment(part: Message, name: str, label: str, max_bytes: int, depth: int, lines: List[str],
                result: Extracted) -> None:
    """Append an attachment line and its text when the payload holds a readable document."""
    if depth >= MAX_DEPTH:
        lines.append(f"[attachment: {label}]")
        return
    payload = part.get_payload(decode=True) or b""
    inner = extract_bytes(payload, name, max_bytes=max_bytes, depth=depth + 1)
    result.truncated = result.truncated or inner.truncated
    keep = bool(inner.text) and _worth_text(name, inner.method)
    if label == name or keep:
        lines.append(f"[attachment: {label}]")
    if keep:
        lines.append(inner.text)


def eml_text(data: bytes, max_bytes: int = DEFAULT_MAX_BYTES, depth: int = 0) -> Extracted:
    """Return headers, decoded bodies and attachment names/text of one RFC 822 message.

    Forwarded/attached messages contribute their headers too. A multipart message whose boundary
    never appears keeps its raw body text and is flagged degraded.
    """
    msg = email.message_from_bytes(data, policy=policy.default)
    lines = _header_lines(msg)
    result = Extracted(method="eml")
    for part in msg.walk():
        ctype = part.get_content_type()
        if ctype == "message/rfc822":
            for inner in (p for p in (part.get_payload() or []) if isinstance(p, Message)):
                lines.append("[attached message]")
                lines.extend(_header_lines(inner))
            continue
        if part.is_multipart():
            continue
        maintype = part.get_content_maintype()
        if maintype == "multipart":
            lines.append(decode_text(_raw_body(part)))
            result.degraded = True
            result.note = _join(result.note, "MIME boundary not found; raw body text kept")
            continue
        filename = part.get_filename()
        if filename:
            _attachment(part, filename, filename, max_bytes, depth, lines, result)
        elif maintype == "text" and part.get_content_disposition() != "attachment":
            lines.append(_part_text(part))
        elif maintype not in ("image", "audio", "video", "message"):
            name = "part" + (mimetypes.guess_extension(ctype) or ".bin")
            _attachment(part, name, f"unnamed {ctype}", max_bytes, depth, lines, result)
    result.text = "\n".join(lines)
    return result


def mbox_text(data: bytes, max_bytes: int = DEFAULT_MAX_BYTES, depth: int = 0) -> Extracted:
    """Split an mbox (Thunderbird, Eudora .mbx) into messages and extract each one.

    Messages are joined with MESSAGE_SEP so callers can number them. Splitting follows
    lwds.mail.iter_mbox (dated envelope lines only), so body lines starting with 'From ' stay.
    A message that cannot be parsed keeps its raw text and marks the result degraded.
    """
    result = Extracted(method="mbox")
    texts: List[str] = []
    failed = degraded = 0
    for message in mail.iter_mbox(io.BytesIO(data)):
        try:
            inner = eml_text(message, max_bytes, depth)
        except Exception:  # noqa: BLE001 - one broken message must not hide the others
            failed += 1
            texts.append(decode_text(message).replace(MESSAGE_SEP, "\n"))
            continue
        texts.append(inner.text.replace(MESSAGE_SEP, "\n"))
        result.truncated = result.truncated or inner.truncated
        degraded += inner.degraded
    if failed:
        result.note = _join(result.note, f"{failed} unparsable messages kept as raw text")
    if degraded:
        result.note = _join(result.note, f"{degraded} messages with damaged MIME structure")
    result.degraded = bool(failed or degraded)
    result.text = MESSAGE_SEP.join(texts)
    return result


# ---------------------------------------------------------------- entry points

def _read_capped(path: str, max_bytes: int) -> Tuple[bytes, bool]:
    """Read up to max_bytes from path (read-only); returns (data, truncated)."""
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as handle:
        data = handle.read(max_bytes + 1)
    return data[:max_bytes], len(data) > max_bytes


def _pdf_bytes(data: bytes, max_bytes: int, depth: int) -> Extracted:
    """Extract a PDF held in memory (mail attachment) via a temporary file."""
    with tempfile.TemporaryDirectory(prefix="lwds-") as tmp:
        tmp_path = os.path.join(tmp, "attachment.pdf")
        with open(tmp_path, "wb") as handle:
            handle.write(data)
        return extract_pdf(tmp_path, max_bytes)


_HANDLERS: Dict[str, Callable[[bytes, int, int], Extracted]] = {
    "zip": _from_zip,
    "rtf": lambda d, m, n: Extracted(text=rtf_to_text(d), method="rtf"),
    "eml": eml_text,
    "mbox": mbox_text,
    "pdf": _pdf_bytes,
}


def extract_bytes(data: bytes, name: str, max_bytes: int = DEFAULT_MAX_BYTES, depth: int = 0,
                  truncated: bool = False) -> Extracted:
    """Extract text from in-memory bytes; name gives the extension hint.

    Args:
        data: File content (possibly already capped).
        name: File name used for the extension hint and notes.
        max_bytes: Cap for decompressed content.
        depth: Container nesting level (mail -> attachment -> zip).
        truncated: Whether the caller already cut data short.

    Returns:
        An Extracted result; errors are reported in it, not raised.
    """
    ext = ext_of(name)
    kind = sniff(data[:HEAD_BYTES], ext)
    try:
        if kind in _HANDLERS:
            result = _HANDLERS[kind](data, max_bytes, depth)
        elif kind == "image":
            result = Extracted(method="image", note="image: needs OCR")
        elif kind == "unsupported":
            result = Extracted(method="unsupported", note=UNSUPPORTED[ext], degraded=True)
        elif kind == "text":
            text = decode_text(data)
            result = Extracted(text=html_to_text(text) if ext in ("html", "htm", "xhtml") else text,
                               method="text")
        elif kind == "binary" and (plain := _utf8_text(data)) is not None:
            result = Extracted(text=plain, method="text")
        else:
            result = Extracted(text=binary_strings(data), method="binary-strings")
            if ext in RAW_NOTES:
                result.degraded, result.note = True, RAW_NOTES[ext]
    except Exception as exc:  # noqa: BLE001 - corrupt input must never stop a scan
        return Extracted(method=kind, error=f"{type(exc).__name__}: {exc}", truncated=truncated)
    if truncated:
        result.truncated = True
        result.note = _join(result.note, f"only the first {max_bytes} bytes were read")
    return result


def extract(path: str, max_bytes: int = DEFAULT_MAX_BYTES, pdf_timeout: int = PDF_TIMEOUT) -> Extracted:
    """Extract text from the file at path (opened read-only).

    Args:
        path: File to read.
        max_bytes: Read/decompress at most this many bytes; the result is flagged truncated.
        pdf_timeout: Seconds allowed for pdftotext.

    Returns:
        An Extracted result; I/O and format errors are reported in `error`.
    """
    try:
        with open(path, "rb") as handle:
            head = handle.read(HEAD_BYTES)
        kind = sniff(head, ext_of(path))
        if kind == "pdf":
            return extract_pdf(path, max_bytes, pdf_timeout)
        if kind in ("image", "unsupported"):  # nothing to read: do not load a multi-GB PST
            return extract_bytes(head, path, max_bytes=max_bytes)
        data, truncated = _read_capped(path, max_bytes)
    except OSError as exc:
        return Extracted(method="read", error=f"{type(exc).__name__}: {exc}")
    return extract_bytes(data, path, max_bytes=max_bytes, truncated=truncated)


__all__ = ["DEFAULT_MAX_BYTES", "Extracted", "IMAGE_EXTS", "MESSAGE_SEP", "binary_strings", "decode_text", "eml_text",
           "ext_of", "extract", "extract_bytes", "extract_pdf", "html_to_text", "mbox_text",
           "pdf_naive_text", "pdf_page_words", "pdf_word_count", "rtf_to_text", "sniff"]
