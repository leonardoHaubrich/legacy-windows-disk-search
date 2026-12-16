"""Render one PDF page (or an image) to PNG so a candidate can be confirmed by looking at it.

Uses pdftoppm (poppler) when installed; on macOS without poppler it falls back to `sips` and then
`qlmanage`, which can only render page 1 (other pages fail with the install hint, never a silent
page 1). Images are converted with sips on macOS; PNG input is copied. --max-width downscales.

Example:
  render_page.py work/scans/contract.pdf --page 3 --dpi 150 --max-width 1600 --out /tmp/p3.png
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import argparse  # noqa: E402
import shutil  # noqa: E402
import struct  # noqa: E402
import subprocess  # noqa: E402
import tempfile  # noqa: E402
from typing import List, Optional, Tuple  # noqa: E402

from copyout import external_mount, inside  # noqa: E402
from lwds import deps, textnorm  # noqa: E402
from lwds.textextract import IMAGE_EXTS, ext_of  # noqa: E402

TIMEOUT = 300
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


class RenderError(RuntimeError):
    """Raised when a page cannot be rendered; the message says what to install or do."""


def is_png(path: str) -> bool:
    """Return True when the file starts with the PNG signature."""
    with open(path, "rb") as handle:
        return handle.read(8) == PNG_MAGIC


def png_size(path: str) -> Tuple[int, int]:
    """Return (width, height) from a PNG header."""
    with open(path, "rb") as handle:
        head = handle.read(24)
    if head[:8] != PNG_MAGIC:
        raise RenderError(f"not a PNG: {path}")
    return struct.unpack(">II", head[16:24])


def _run(cmd: List[str]) -> None:
    """Run a renderer; raise RenderError with its stderr on failure."""
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=TIMEOUT, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RenderError(f"{os.path.basename(cmd[0])} failed: {exc}") from exc
    if proc.returncode != 0:
        message = proc.stderr.decode("utf-8", "replace").strip() or f"exit {proc.returncode}"
        raise RenderError(f"{os.path.basename(cmd[0])} failed: {message}")


def _pdftoppm(exe: str, src: str, page: int, dpi: int, out: str, width: Optional[int]) -> None:
    prefix = out[:-4] if out.lower().endswith(".png") else out
    cmd = [exe, "-f", str(page), "-l", str(page), "-r", str(dpi), "-png", "-singlefile"]
    if width:
        cmd += ["-scale-to-x", str(width), "-scale-to-y", "-1"]
    _run(cmd + [src, prefix])
    if not os.path.exists(prefix + ".png"):
        raise RenderError(f"pdftoppm produced no image (page {page} may not exist)")
    if prefix + ".png" != out:
        os.replace(prefix + ".png", out)


def _sips(src: str, out: str, max_width: Optional[int]) -> None:
    exe = deps.which("sips")
    if not exe:
        raise RenderError("sips not available")
    cmd = [exe, "-s", "format", "png", src, "--out", out]
    _run(cmd)
    if max_width and png_size(out)[0] > max_width:
        _run([exe, "--resampleWidth", str(max_width), out])


def _qlmanage(src: str, out: str, size: int) -> None:
    exe = deps.which("qlmanage")
    if not exe:
        raise RenderError("qlmanage not available")
    with tempfile.TemporaryDirectory(prefix="lwds-ql-") as tmp:
        _run([exe, "-t", "-s", str(size), "-o", tmp, src])
        produced = [n for n in os.listdir(tmp) if n.lower().endswith(".png")]
        if not produced:
            raise RenderError("qlmanage produced no thumbnail")
        shutil.move(os.path.join(tmp, produced[0]), out)


def render_pdf(src: str, page: int, dpi: int, out: str, max_width: Optional[int]) -> str:
    """Render one PDF page to out; returns the method used."""
    exe = deps.which("pdftoppm")
    if exe:
        _pdftoppm(exe, src, page, dpi, out, None)
        if max_width and png_size(out)[0] > max_width:
            _pdftoppm(exe, src, page, dpi, out, max_width)
        return "pdftoppm"
    if page != 1 or deps.os_key() != "macos":
        raise RenderError(f"page {page} needs pdftoppm. {deps.install_hint('pdftoppm')}")
    try:
        _sips(src, out, max_width)
        return "sips"
    except RenderError:
        _qlmanage(src, out, max_width or max(256, dpi * 11))
        return "qlmanage"


def render_image(src: str, page: int, out: str, max_width: Optional[int]) -> str:
    """Convert an image to PNG (page 1 only); returns the method used."""
    if page != 1:
        raise RenderError("only page 1 of an image can be rendered; OCR multi-page TIFFs with ocr.py")
    real_png = ext_of(src) == "png" and is_png(src)  # a JPEG saved as .png must be converted
    if real_png and not max_width:
        shutil.copyfile(src, out)
        return "copy"
    if deps.os_key() == "macos" and deps.which("sips"):
        _sips(src, out, max_width)
        return "sips"
    if real_png:
        shutil.copyfile(src, out)
        return "copy (no resize tool)"
    raise RenderError("no image converter here (macOS sips); open the image file directly instead")


def render(src: str, page: int = 1, dpi: int = 150, out: str = "", max_width: Optional[int] = None) -> Tuple[str, str]:
    """Render page of src to a PNG; returns (output path, method)."""
    if not os.path.isfile(src):
        raise RenderError(f"not a file: {src}")
    stem = os.path.splitext(os.path.basename(src))[0]
    out = os.path.abspath(out or f"{stem}-p{page}.png")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(src, "rb") as handle:
        is_pdf = handle.read(5).startswith(b"%PDF")
    if is_pdf:
        return out, render_pdf(src, page, dpi, out, max_width)
    if ext_of(src) in IMAGE_EXTS:
        return out, render_image(src, page, out, max_width)
    raise RenderError(f"not a PDF or image: {src}")


def build_parser() -> argparse.ArgumentParser:
    """Return the argument parser."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], epilog=__doc__.split("\n\n", 1)[1],
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("file", help="PDF or image (a copy in the work folder, not the evidence mount)")
    parser.add_argument("--page", type=int, default=1, help="1-based page number (default 1)")
    parser.add_argument("--dpi", type=int, default=150, help="render resolution (default 150)")
    parser.add_argument("--max-width", type=int, help="downscale wider renders to this many pixels")
    parser.add_argument("--out", default="", help="output PNG (default ./<name>-p<N>.png)")
    parser.add_argument("--allow-same-volume", action="store_true",
                        help="allow writing onto the input's mounted volume (work folders only)")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    """CLI entry point."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.page < 1:
        parser.error("--page starts at 1")
    out = os.path.abspath(args.out or f"{os.path.splitext(os.path.basename(args.file))[0]}-p{args.page}.png")
    source_mount = external_mount(args.file) if os.path.exists(args.file) else None
    if not args.allow_same_volume and source_mount and inside(os.path.dirname(out), source_mount):
        print(f"render_page: refusing to write onto the source volume {source_mount}", file=sys.stderr)
        return 2
    textnorm.utf8_stdio()
    try:
        path, method = render(args.file, args.page, args.dpi, out, args.max_width)
        width, height = png_size(path)
    except (RenderError, OSError) as exc:
        print(f"render_page: {exc}", file=sys.stderr)
        return 1
    print(path)
    print(f"render_page: {method}, {width}x{height}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
