"""Synthetic PDF and image builders for OCR tests (stdlib only, plus pdftoppm for rendering).

text_pdf() writes a real text PDF with Helvetica; image_pdf_from_pdf() renders it to grayscale
pixels and wraps them into an image-only PDF so OCR has to read pixels. PNG and multipage TIFF
writers produce the same pixels as plain images.
"""
from __future__ import annotations

import os
import struct
import subprocess
import tempfile
import zlib
from dataclasses import dataclass
from typing import List, Sequence


@dataclass
class GrayImage:
    """8-bit grayscale raster, rows top to bottom."""

    width: int
    height: int
    pixels: bytes


def _pdf_string(text: str) -> str:
    """Escape text for a PDF literal string (ASCII/Latin-1 only)."""
    return "(" + text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") + ")"


def _write_pdf(path: str, objects: Sequence[bytes]) -> str:
    """Write objects 1..N with a correct xref table; object 1 must be the catalog."""
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for num, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % num + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for off in offsets:
        out += b"%010d 00000 n \n" % off
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    with open(path, "wb") as fh:
        fh.write(bytes(out))
    return path


def _stream(dictionary: str, data: bytes) -> bytes:
    """Return a stream object body with the right /Length."""
    return b"<< %s /Length %d >>\nstream\n" % (dictionary.encode(), len(data)) + data + b"\nendstream"


def text_pdf(path: str, pages: Sequence[Sequence[str]], font_size: int = 28) -> str:
    """Write a text PDF (A5 landscape-ish 600x300 pt pages), one list of lines per page."""
    n = len(pages)
    kids = " ".join(f"{3 + 2 * i} 0 R" for i in range(n))
    font_ref = 3 + 2 * n
    objects: List[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{kids}] /Count {n} >>".encode(),
    ]
    for i, lines in enumerate(pages):
        ops = [f"BT /F1 {font_size} Tf 40 {250 - font_size} Td {int(font_size * 1.5)} TL"]
        ops += [f"{_pdf_string(line)} Tj T*" for line in lines]
        ops.append("ET")
        content = "\n".join(ops).encode("latin-1")
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 300] /Contents {4 + 2 * i} 0 R "
            f"/Resources << /Font << /F1 {font_ref} 0 R >> >> >>".encode())
        objects.append(_stream("", content))
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    return _write_pdf(path, objects)


def read_pgm(path: str) -> GrayImage:
    """Parse a binary PGM (P5, maxval 255) as written by pdftoppm -gray."""
    with open(path, "rb") as fh:
        data = fh.read()
    fields: List[bytes] = []
    pos = 0
    while len(fields) < 4:
        while data[pos:pos + 1].isspace():
            pos += 1
        if data[pos:pos + 1] == b"#":
            pos = data.index(b"\n", pos) + 1
            continue
        end = pos
        while not data[end:end + 1].isspace():
            end += 1
        fields.append(data[pos:end])
        pos = end
    if fields[0] != b"P5" or fields[3] != b"255":
        raise ValueError(f"unsupported PGM: {fields!r}")
    width, height = int(fields[1]), int(fields[2])
    pos += 1
    return GrayImage(width, height, data[pos:pos + width * height])


def render_gray(pdf: str, page: int = 1, dpi: int = 150) -> GrayImage:
    """Render one PDF page to grayscale pixels with pdftoppm."""
    with tempfile.TemporaryDirectory() as tmp:
        prefix = os.path.join(tmp, "page")
        subprocess.run(["pdftoppm", "-r", str(dpi), "-gray", "-f", str(page), "-l", str(page),
                        "-singlefile", pdf, prefix], check=True, capture_output=True)
        return read_pgm(prefix + ".pgm")


def rotate_ccw(img: GrayImage) -> GrayImage:
    """Rotate pixels 90 degrees counterclockwise (a /Rotate 90 page then displays upright)."""
    rows = [img.pixels[img.width - 1 - y::img.width] for y in range(img.width)]
    return GrayImage(img.height, img.width, b"".join(rows))


def rotate_180(img: GrayImage) -> GrayImage:
    """Turn pixels upside down (a scan fed into the scanner the wrong way, no /Rotate)."""
    return GrayImage(img.width, img.height, img.pixels[::-1])


def image_pdf(path: str, images: Sequence[GrayImage], dpi: int = 150, rotate: int = 0) -> str:
    """Write an image-only PDF: one Flate-compressed DeviceGray image per page, no text.

    rotate sets /Rotate on every page (pass pixels already turned the other way).
    """
    n = len(images)
    kids = " ".join(f"{3 + 3 * i} 0 R" for i in range(n))
    objects: List[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{kids}] /Count {n} >>".encode(),
    ]
    for i, img in enumerate(images):
        w_pt, h_pt = img.width * 72.0 / dpi, img.height * 72.0 / dpi
        page_obj, content_obj, image_obj = 3 + 3 * i, 4 + 3 * i, 5 + 3 * i
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {w_pt:.2f} {h_pt:.2f}] /Rotate {rotate} "
            f"/Contents {content_obj} 0 R /Resources << /XObject << /Im0 {image_obj} 0 R >> >> >>".encode())
        assert page_obj == len(objects)
        objects.append(_stream("", f"q {w_pt:.2f} 0 0 {h_pt:.2f} 0 0 cm /Im0 Do Q".encode()))
        objects.append(_stream(
            f"/Type /XObject /Subtype /Image /Width {img.width} /Height {img.height} "
            "/ColorSpace /DeviceGray /BitsPerComponent 8 /Filter /FlateDecode",
            zlib.compress(img.pixels)))
    return _write_pdf(path, objects)


def image_pdf_from_pdf(text_pdf_path: str, out: str, dpi: int = 150) -> str:
    """Render every page of a text PDF and wrap the pixels into an image-only PDF."""
    count = _page_count(text_pdf_path)
    return image_pdf(out, [render_gray(text_pdf_path, p, dpi) for p in range(1, count + 1)], dpi)


def _page_count(pdf: str) -> int:
    """Return the /Count of a PDF written by this module."""
    with open(pdf, "rb") as fh:
        data = fh.read()
    marker = data.index(b"/Count ") + len(b"/Count ")
    return int(data[marker:data.index(b" ", marker)].rstrip(b">"))


def write_png(path: str, img: GrayImage) -> str:
    """Write an 8-bit grayscale PNG (filter 0 on every row)."""
    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))

    raw = b"".join(b"\x00" + img.pixels[y * img.width:(y + 1) * img.width] for y in range(img.height))
    ihdr = struct.pack(">IIBBBBB", img.width, img.height, 8, 0, 0, 0, 0)
    with open(path, "wb") as fh:
        fh.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw))
                 + chunk(b"IEND", b""))
    return path


def write_tiff(path: str, images: Sequence[GrayImage], dpi: int = 150) -> str:
    """Write an uncompressed little-endian grayscale TIFF with one IFD per image (multipage)."""
    out = bytearray(b"II*\x00\x00\x00\x00\x00")
    prev_next_ptr = 4
    for img in images:
        strip_off = len(out)
        out += img.pixels
        if len(out) % 2:
            out += b"\x00"
        res_off = len(out)
        out += struct.pack("<IIII", dpi, 1, dpi, 1)
        ifd_off = len(out)
        struct.pack_into("<I", out, prev_next_ptr, ifd_off)
        entries = [
            (256, 4, 1, img.width), (257, 4, 1, img.height), (258, 3, 1, 8), (259, 3, 1, 1),
            (262, 3, 1, 1), (273, 4, 1, strip_off), (277, 3, 1, 1), (278, 4, 1, img.height),
            (279, 4, 1, len(img.pixels)), (282, 5, 1, res_off), (283, 5, 1, res_off + 8), (296, 3, 1, 2),
        ]
        out += struct.pack("<H", len(entries))
        for tag, typ, count, value in entries:
            packed = struct.pack("<H", value) + b"\x00\x00" if typ == 3 else struct.pack("<I", value)
            out += struct.pack("<HHI", tag, typ, count) + packed
        prev_next_ptr = len(out)
        out += b"\x00\x00\x00\x00"
    with open(path, "wb") as fh:
        fh.write(bytes(out))
    return path
