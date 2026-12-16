"""Synthetic mail fixtures: EML variants, mbox, Outlook Express DBX, OLE2 .msg and TNEF.

All names and addresses are fictitious (example.com, Alice, Bob, ACME).
"""
from __future__ import annotations

import base64
import struct
from typing import Dict, List, Optional, Sequence, Tuple, Union

PDF_BYTES = (b"%PDF-1.4\n1 0 obj << /Type /Catalog >> endobj\n"
             b"% synthetic lease contract for ACME\ntrailer << /Root 1 0 R >>\n%%EOF\n")


def _b64(data: bytes) -> bytes:
    """Return base64 wrapped at 76 columns with CRLF."""
    raw = base64.b64encode(data)
    return b"\r\n".join(raw[i:i + 76] for i in range(0, len(raw), 76))


def eml_pdf_qp() -> bytes:
    """Mail with an RFC 2047 iso-8859-1 subject, a QP cp1252 body and a base64 PDF."""
    return b"\r\n".join([
        b"From: =?iso-8859-1?Q?Alice_Ex=EAmplo?= <alice@example.com>",
        b"To: Bob <bob@example.com>, Carol <carol@example.com>",
        b"Cc: =?windows-1252?B?QUNNRSBGaW5hbudhcw==?= <finance@example.com>",
        b"Subject: =?iso-8859-1?Q?Or=E7amento_anual?= =?iso-8859-1?Q?_da_ACME?=",
        b"Date: Tue, 15 Mar 2005 14:30:00 -0300",
        b"Message-ID: <a1@example.com>",
        b"MIME-Version: 1.0",
        b'Content-Type: multipart/mixed; boundary="XYZ"',
        b"",
        b"--XYZ",
        b'Content-Type: text/plain; charset="windows-1252"',
        b"Content-Transfer-Encoding: quoted-printable",
        b"",
        b"Segue o contrato assinado. Pre=E7o: =80 100 =96 ok. Linha longa que=",
        b" continua.",
        b"--XYZ",
        b'Content-Type: application/pdf; name="contrato.pdf"',
        b"Content-Transfer-Encoding: base64",
        b'Content-Disposition: attachment; filename="contrato.pdf"',
        b"",
        _b64(PDF_BYTES),
        b"--XYZ--",
        b"",
    ])


def eml_html_only() -> bytes:
    """HTML-only mail, base64 iso-8859-1 body, raw 8-bit cp1252 subject and no Date tz."""
    html = ("<html><head><style>p {color: red}</style></head><body><p>Reuni&atilde;o "
            "amanh\xe3 &amp; depois</p><script>var x = 1;</script><br>Fim</body></html>")
    return b"\r\n".join([
        b"From: alice@example.com",
        b"To: bob@example.com",
        "Subject: Reuni\xe3o \u2013 pauta".encode("cp1252"),
        b"Date: 2 Jan 2007 08:00:00",
        b"MIME-Version: 1.0",
        b"Content-Type: text/html; charset=iso-8859-1",
        b"Content-Transfer-Encoding: base64",
        b"",
        _b64(html.encode("latin-1")),
        b"",
    ])


def tnef(files: Sequence[Tuple[str, bytes]], long_names: bool = True) -> bytes:
    """Return a minimal TNEF (winmail.dat) blob carrying files."""
    def attr(level: int, attr_id: int, data: bytes) -> bytes:
        checksum = sum(data) & 0xFFFF
        return struct.pack("<BII", level, attr_id, len(data)) + data + struct.pack("<H", checksum)

    out = struct.pack("<IH", 0x223E9F78, 0x0001)
    out += attr(1, 0x00078008, b"IPM.Note\x00")  # message class, level 1 (ignored)
    for name, data in files:
        out += attr(2, 0x00069002, b"\x00" * 14)
        short = name[:8].encode("cp1252", "replace") + b"\x00"
        out += attr(2, 0x00018010, short)
        out += attr(2, 0x0006800F, data)
        if long_names:
            uname = name.encode("utf-16-le") + b"\x00\x00"
            pad = b"\x00" * (-len(uname) % 4)
            props = struct.pack("<I", 2)
            props += struct.pack("<HHI", 0x0003, 0x0E21, 7)  # PR_ATTACH_NUM, fixed int
            props += struct.pack("<HHII", 0x001F, 0x3707, 1, len(uname)) + uname + pad
            out += attr(2, 0x00069005, props)
    return out


def eml_nested(big_image: bytes, small_image: bytes, winmail: bytes) -> bytes:
    """Mail forwarding a message/rfc822 that carries a .doc, plus images and a winmail.dat."""
    inner = b"\r\n".join([
        b"From: Carol <carol@example.com>",
        b"To: alice@example.com",
        b"Subject: Planta do apartamento",
        b"Date: Mon, 10 Jan 2005 09:00:00 +0000",
        b"MIME-Version: 1.0",
        b'Content-Type: multipart/mixed; boundary="IN"',
        b"",
        b"--IN",
        b"Content-Type: text/plain; charset=utf-8",
        b"",
        "segue a planta em anexo, ver página 2".encode("utf-8"),
        b"--IN",
        b"Content-Type: application/msword",
        b"Content-Transfer-Encoding: base64",
        b"Content-Disposition: attachment; filename*=iso-8859-1''planta%20t%E9rreo.doc",
        b"",
        _b64(b"\xd0\xcf\x11\xe0fake-doc"),
        b"--IN--",
        b"",
    ])
    return b"\r\n".join([
        b"From: alice@example.com",
        b"To: bob@example.com",
        b"Subject: Fwd: Planta do apartamento",
        b"Date: Mon, 10 Jan 2005 12:00:00 +0100",
        b"MIME-Version: 1.0",
        b'Content-Type: multipart/mixed; boundary="OUT"',
        b"",
        b"--OUT",
        b"Content-Type: text/plain; charset=us-ascii",
        b"",
        b"forwarding",
        b"--OUT",
        b"Content-Type: message/rfc822",
        b"",
        inner,
        b"--OUT",
        b"Content-Type: image/png",
        b"Content-Transfer-Encoding: base64",
        b"Content-ID: <logo>",
        b"",
        _b64(small_image),
        b"--OUT",
        b'Content-Type: image/jpeg; name="=?iso-8859-1?Q?foto_sal=E3o.jpg?="',
        b"Content-Transfer-Encoding: base64",
        b"",
        _b64(big_image),
        b"--OUT",
        b'Content-Type: application/ms-tnef; name="winmail.dat"',
        b"Content-Transfer-Encoding: base64",
        b'Content-Disposition: attachment; filename="winmail.dat"',
        b"",
        _b64(winmail),
        b"--OUT--",
        b"",
    ])


def simple_eml(subject: str, body: str = "body", sender: str = "alice@example.com") -> bytes:
    """Return a tiny plain-text mail."""
    return (f"From: {sender}\r\nTo: bob@example.com\r\nSubject: {subject}\r\n"
            f"Date: Wed, 01 Jun 2005 10:00:00 +0000\r\n\r\n{body}\r\n").encode("utf-8")


def mbox(messages: Sequence[bytes], sep: bytes = b"From - Sat Jan  3 01:05:34 2004") -> bytes:
    """Return an mboxrd stream: From_ separators and '>'-escaped body 'From ' lines."""
    out: List[bytes] = []
    for msg in messages:
        out.append(sep + b"\n")
        for line in msg.replace(b"\r\n", b"\n").rstrip(b"\n").split(b"\n"):
            stripped = line.lstrip(b">")
            if stripped.startswith(b"From "):
                line = b">" + line
            out.append(line + b"\n")
        out.append(b"\n")
    return b"".join(out)


# --- Outlook Express DBX -------------------------------------------------------------------

DBX_HEADER = 0x24BC
CHUNK = 0x210


def dbx(messages: Sequence[bytes], fragments: Sequence[bytes] = (), stale_link: bool = False,
        folders: bool = False) -> bytes:
    """Build an Outlook Express 5/6 .dbx: header plus interleaved 0x200-byte message chunks.

    Args:
        messages: Raw RFC 822 messages.
        fragments: Headerless chains (look like half-overwritten deleted mail).
        stale_link: Add a deleted message whose last chunk points at message 0's first chunk.
        folders: Build a Folders.dbx (folder class id, no chunks).
    """
    header = bytearray(DBX_HEADER)
    header[0:4] = b"\xcf\xad\x12\xfe"
    header[4:8] = b"\xc6\xfd\x74\x6f" if folders else b"\xc5\xfd\x74\x6f"
    if folders:
        return bytes(header) + b"\x00" * 64
    chains = [_split(m) for m in list(messages) + list(fragments)]
    stale = _split(b"Subject: old draft\r\n\r\nold text " + b"z" * 600) if stale_link else []
    if stale:
        chains.append(stale)
    # Interleave chunk slots so chains jump back and forth through the file.
    order: List[Tuple[int, int]] = []
    depth = max(len(c) for c in chains)
    for level in range(depth):
        for ci in reversed(range(len(chains))):
            if level < len(chains[ci]):
                order.append((ci, level))
    filler = b"\x00" * 0x40  # unrelated index bytes between header and chunks
    base = DBX_HEADER + len(filler)
    offsets = {key: base + i * CHUNK for i, key in enumerate(order)}
    body = bytearray()
    for ci, level in order:
        off = offsets[(ci, level)]
        data = chains[ci][level]
        if level + 1 < len(chains[ci]):
            nxt = offsets[(ci, level + 1)]
        elif stale and ci == len(chains) - 1:
            nxt = offsets[(0, 0)]
        else:
            nxt = 0
        body += struct.pack("<4I", off, 0x200, len(data), nxt) + data.ljust(0x200, b"\x00")
    return bytes(header) + filler + bytes(body)


def _split(data: bytes) -> List[bytes]:
    """Split data into 0x200-byte pieces."""
    return [data[i:i + 0x200] for i in range(0, len(data), 0x200)] or [b""]


# --- OLE2 compound file writer and .msg ----------------------------------------------------

Tree = Dict[str, Union[bytes, "Tree"]]
_END, _FREE, _FATSECT, _NONE = 0xFFFFFFFE, 0xFFFFFFFF, 0xFFFFFFFD, 0xFFFFFFFF


def cfb(tree: Tree) -> bytes:
    """Write a version 3 compound file (512-byte sectors, mini stream for streams < 4096)."""
    entries: List[dict] = [{"name": "Root Entry", "type": 5, "children": []}]

    def add(node: Tree, parent: int) -> None:
        for name, value in node.items():
            idx = len(entries)
            entries[parent]["children"].append(idx)
            if isinstance(value, dict):
                entries.append({"name": name, "type": 1, "children": []})
                add(value, idx)
            else:
                entries.append({"name": name, "type": 2, "data": value, "children": []})

    add(tree, 0)
    sectors: List[bytes] = []
    fat: List[int] = []

    def alloc(data: bytes) -> int:
        if not data:
            return _END
        start = len(sectors)
        chunks = [data[i:i + 512].ljust(512, b"\x00") for i in range(0, len(data), 512)]
        for i, chunk in enumerate(chunks):
            sectors.append(chunk)
            fat.append(start + i + 1 if i + 1 < len(chunks) else _END)
        return start

    mini = bytearray()
    minifat: List[int] = []
    for e in entries:
        if e["type"] != 2:
            continue
        data = e["data"]
        if len(data) >= 4096:
            e["start"], e["size"] = alloc(data), len(data)
        elif data:
            start = len(mini) // 64
            n = (len(data) + 63) // 64
            mini += data.ljust(n * 64, b"\x00")
            minifat.extend(start + i + 1 if i + 1 < n else _END for i in range(n))
            e["start"], e["size"] = start, len(data)
        else:
            e["start"], e["size"] = _END, 0
    entries[0]["start"] = alloc(bytes(mini))
    entries[0]["size"] = len(mini)
    minifat_start = alloc(b"".join(struct.pack("<I", v) for v in minifat)) if minifat else _END
    for e in entries:  # siblings as a right-linked list; child points at the first one
        kids = e["children"]
        e["child"] = kids[0] if kids else _NONE
        for a, b in zip(kids, kids[1:] + [None]):
            entries[a]["right"] = b if b is not None else _NONE
    dir_bytes = b"".join(_dir_entry(e) for e in entries)
    dir_bytes += _dir_entry(None) * (-len(entries) % 4)
    dir_start = alloc(dir_bytes)
    n_fat = 1
    while len(sectors) + n_fat > n_fat * 128:
        n_fat += 1
    fat_ids = list(range(len(sectors), len(sectors) + n_fat))
    fat.extend([_FATSECT] * n_fat)
    fat.extend([_FREE] * (n_fat * 128 - len(fat)))
    fat_bytes = struct.pack(f"<{len(fat)}I", *fat)
    for i in range(n_fat):
        sectors.append(fat_bytes[i * 512:(i + 1) * 512])
    head = bytearray(512)
    head[0:8] = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
    struct.pack_into("<HHHHH", head, 0x18, 0x3E, 3, 0xFFFE, 9, 6)
    struct.pack_into("<IIIIIIIII", head, 0x28, 0, n_fat, dir_start, 0, 4096, minifat_start,
                     (len(minifat) * 4 + 511) // 512, _END, 0)
    difat = fat_ids + [_FREE] * (109 - len(fat_ids))
    struct.pack_into("<109I", head, 0x4C, *difat)
    return bytes(head) + b"".join(sectors)


def _dir_entry(e: Optional[dict]) -> bytes:
    """Return one 128-byte directory entry (None = unused)."""
    raw = bytearray(128)
    struct.pack_into("<III", raw, 68, _NONE, _NONE, _NONE)
    if e is None:
        return bytes(raw)
    name = e["name"].encode("utf-16-le") + b"\x00\x00"
    raw[0:len(name)] = name
    struct.pack_into("<HBB", raw, 64, len(name), e["type"], 1)
    struct.pack_into("<III", raw, 68, _NONE, e.get("right", _NONE), e["child"])
    struct.pack_into("<IQ", raw, 116, e.get("start", _END) if e["type"] != 1 else 0,
                     e.get("size", 0))
    return bytes(raw)


def _u(text: str) -> bytes:
    """UTF-16LE string property value."""
    return text.encode("utf-16-le") + b"\x00\x00"


def _props(header_size: int, fixed: Sequence[Tuple[int, int]] = ()) -> bytes:
    """Return a __properties_version1.0 stream with (tag, value) fixed-size entries."""
    out = b"\x00" * header_size
    for tag, value in fixed:
        out += struct.pack("<IIQ", tag, 6, value)
    return out


def _filetime(unix: int) -> int:
    """POSIX seconds -> FILETIME."""
    return unix * 10_000_000 + 116444736000000000


def msg_tree(subject: str, body: str, attachment: Tuple[str, bytes],
             embedded: bool = True, header_size: int = 32) -> Tree:
    """Return the storage tree of an Outlook .msg (recipients, one attachment, optional embedded)."""
    tree: Tree = {
        "__substg1.0_0037001F": _u(subject),
        "__substg1.0_0C1A001F": _u("Alice Exêmplo"),
        "__substg1.0_0C1F001F": _u("alice@example.com"),
        "__substg1.0_1000001F": _u(body),
        "__substg1.0_0E1D001E": subject.encode("cp1252", "replace") + b"\x00",
        "__properties_version1.0": _props(header_size, [(0x00390040, _filetime(1110897000))]),
        "__recip_version1.0_#00000000": {
            "__substg1.0_3001001F": _u("Bob"),
            "__substg1.0_39FE001F": _u("bob@example.com"),
            "__properties_version1.0": _props(8, [(0x0C150003, 1)]),
        },
        "__recip_version1.0_#00000001": {
            "__substg1.0_3001001F": _u("Carol"),
            "__substg1.0_39FE001F": _u("carol@example.com"),
            "__properties_version1.0": _props(8, [(0x0C150003, 2)]),
        },
        "__attach_version1.0_#00000000": {
            "__substg1.0_3707001F": _u(attachment[0]),
            "__substg1.0_37010102": attachment[1],
            "__properties_version1.0": _props(8),
        },
    }
    if embedded:
        inner = msg_tree("Inner note", "inner body", ("inner.txt", b"inner attachment"),
                         embedded=False, header_size=24)
        tree["__attach_version1.0_#00000001"] = {
            "__substg1.0_3001001F": _u("Inner note"),
            "__substg1.0_3701000D": inner,
            "__properties_version1.0": _props(8),
        }
    return tree


def msg_file(subject: str = "Lease contract ACME", body: str = "Please sign the contract.",
             attachment: Tuple[str, bytes] = ("contrato.pdf", PDF_BYTES * 60)) -> bytes:
    """Return a synthetic Outlook .msg file (attachment larger than 4096 bytes by default)."""
    return cfb(msg_tree(subject, body, attachment))


# --- Edge cases reported by review ---------------------------------------------------------

def eml_alternative_stub(html: str) -> bytes:
    """multipart/alternative whose text part is only a 'no HTML support' stub."""
    return b"\r\n".join([
        b"From: alice@example.com",
        b"Subject: x",
        b"MIME-Version: 1.0",
        b'Content-Type: multipart/alternative; boundary="ALT"',
        b"",
        b"--ALT",
        b"Content-Type: text/plain; charset=us-ascii",
        b"",
        b"Your mail reader does not support HTML.",
        b"--ALT",
        b"Content-Type: text/html; charset=us-ascii",
        b"",
        html.encode("ascii"),
        b"--ALT--",
        b"",
    ])


def eml_truncated_multipart(body: bytes) -> bytes:
    """Mail declared multipart whose body was cut before the first boundary line."""
    return (b"From: alice@example.com\r\nSubject: trunc\r\nMIME-Version: 1.0\r\n"
            b'Content-Type: multipart/mixed; boundary="B"\r\n\r\n' + body + b"\r\n")


def msg_with_attachment(name: str, data: bytes, mime_tag: str = "") -> bytes:
    """Return an .msg carrying one by-value attachment (optional PR_ATTACH_MIME_TAG)."""
    tree = msg_tree("Outer", "outer body", (name, data), embedded=False)
    if mime_tag:
        tree["__attach_version1.0_#00000000"]["__substg1.0_370E001F"] = _u(mime_tag)  # type: ignore[index]
    return cfb(tree)


def eml_encoded_rfc822(inner: bytes, cte: bytes = b"base64") -> bytes:
    """Mail whose message/rfc822 part is (against RFC 2046) base64 or QP encoded."""
    body = _b64(inner) if cte == b"base64" else inner.replace(b"=", b"=3D")
    return b"\r\n".join([
        b"From: alice@example.com", b"Subject: outer", b"MIME-Version: 1.0",
        b'Content-Type: multipart/mixed; boundary="O"', b"",
        b"--O", b"Content-Type: text/plain", b"", b"see attached",
        b"--O", b'Content-Type: message/rfc822; name="forwarded.eml"',
        b"Content-Transfer-Encoding: " + cte,
        b'Content-Disposition: attachment; filename="forwarded.eml"', b"", body,
        b"--O--", b""])


def msg_attachment_eml(name: str, data: bytes, date: str, subject: str = "Scan") -> bytes:
    """Return a mail dated `date` (RFC 2822) with one base64 attachment."""
    return b"\r\n".join([
        b"From: Bob <bob@example.com>", b"To: Alice <alice@example.com>",
        b"Subject: " + subject.encode(), b"Date: " + date.encode(), b"MIME-Version: 1.0",
        b'Content-Type: multipart/mixed; boundary="B"', b"", b"--B",
        b"Content-Type: text/plain", b"", b"see attached", b"--B",
        b"Content-Type: application/octet-stream; name=\"" + name.encode() + b"\"",
        b"Content-Disposition: attachment; filename=\"" + name.encode() + b"\"",
        b"Content-Transfer-Encoding: base64", b"", _b64(data), b"--B--", b""])
