"""Tests for render_page.py."""
from __future__ import annotations

import os
import platform
import shutil
import struct
import subprocess
import sys
import zlib
from pathlib import Path

import pytest

import render_page
from test_textextract import make_pdf

HAS_PDFTOPPM = shutil.which("pdftoppm") is not None
ON_MAC = platform.system() == "Darwin" and shutil.which("sips") is not None


def make_png(width: int, height: int) -> bytes:
    """Return a grey RGB PNG of the given size."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    raw = b"".join(b"\x00" + b"\x80" * (3 * width) for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


@pytest.fixture
def pdf(tmp_path: Path) -> str:
    path = tmp_path / "doc.pdf"
    path.write_bytes(make_pdf(["first page", "second page"]))
    return str(path)


@pytest.mark.skipif(not HAS_PDFTOPPM, reason="pdftoppm not installed")
def test_render_pdf_page_with_pdftoppm(pdf, tmp_path, capsys):
    out = tmp_path / "out" / "p2.png"
    assert render_page.main([pdf, "--page", "2", "--dpi", "72", "--out", str(out)]) == 0
    assert render_page.png_size(str(out)) == (612, 792)
    assert capsys.readouterr().out.strip() == str(out)
    assert render_page.main([pdf, "--page", "2", "--dpi", "144", "--max-width", "300", "--out", str(out)]) == 0
    assert render_page.png_size(str(out))[0] == 300


@pytest.mark.skipif(not HAS_PDFTOPPM, reason="pdftoppm not installed")
def test_page_out_of_range_fails(pdf, tmp_path, capsys):
    assert render_page.main([pdf, "--page", "9", "--out", str(tmp_path / "x.png")]) == 1
    assert "render_page:" in capsys.readouterr().err


def test_page_two_without_pdftoppm_gives_hint(pdf, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(render_page.deps, "which", lambda tool: None)
    assert render_page.main([pdf, "--page", "2", "--out", str(tmp_path / "x.png")]) == 1
    assert "pdftoppm" in capsys.readouterr().err


@pytest.mark.skipif(not ON_MAC, reason="sips is macOS only")
def test_macos_fallback_renders_page_one(pdf, tmp_path, monkeypatch):
    real_which = shutil.which
    monkeypatch.setattr(render_page.deps, "which", lambda tool: None if tool == "pdftoppm" else real_which(tool))
    out = tmp_path / "p1.png"
    path, method = render_page.render(pdf, 1, 72, str(out), max_width=200)
    assert method in ("sips", "qlmanage") and render_page.png_size(path)[0] <= 200


@pytest.mark.skipif(not ON_MAC or shutil.which("qlmanage") is None, reason="qlmanage is macOS only")
def test_qlmanage_fallback(pdf, tmp_path, monkeypatch):
    real_which = shutil.which
    monkeypatch.setattr(render_page.deps, "which",
                        lambda tool: None if tool in ("pdftoppm", "sips") else real_which(tool))
    path, method = render_page.render(pdf, 1, 72, str(tmp_path / "q.png"), max_width=256)
    assert method == "qlmanage" and render_page.png_size(path)[0] > 0


def test_png_image_copy_and_errors(tmp_path, monkeypatch):
    src = tmp_path / "scan.png"
    src.write_bytes(make_png(40, 20))
    path, method = render_page.render(str(src), out=str(tmp_path / "o.png"))
    assert method == "copy" and render_page.png_size(path) == (40, 20)
    with pytest.raises(render_page.RenderError):
        render_page.render(str(src), page=2, out=str(tmp_path / "o2.png"))
    monkeypatch.setattr(render_page.deps, "os_key", lambda: "linux")
    path, method = render_page.render(str(src), out=str(tmp_path / "o3.png"), max_width=10)
    assert method == "copy (no resize tool)"
    jpg = tmp_path / "scan.jpg"
    jpg.write_bytes(b"\xff\xd8\xff")
    with pytest.raises(render_page.RenderError):
        render_page.render(str(jpg), out=str(tmp_path / "o4.png"))
    other = tmp_path / "notes.txt"
    other.write_text("x")
    with pytest.raises(render_page.RenderError):
        render_page.render(str(other))
    with pytest.raises(render_page.RenderError):
        render_page.render(str(tmp_path / "missing.pdf"))
    with pytest.raises(render_page.RenderError):
        render_page.png_size(str(other))


@pytest.mark.skipif(not ON_MAC, reason="sips is macOS only")
def test_image_resize_with_sips(tmp_path):
    src = tmp_path / "big.png"
    src.write_bytes(make_png(400, 100))
    path, method = render_page.render(str(src), out=str(tmp_path / "small.png"), max_width=100)
    assert method == "sips" and render_page.png_size(path)[0] == 100


def test_refuses_output_on_source_volume(pdf, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(render_page, "external_mount", lambda path: str(tmp_path))
    assert render_page.main([pdf, "--out", str(tmp_path / "x.png")]) == 2
    assert "refusing" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        render_page.main([pdf, "--page", "0"])


def test_renderer_failures(tmp_path, monkeypatch):
    with pytest.raises(render_page.RenderError):
        render_page._run([sys.executable, "-c", "import sys; sys.exit(3)"])
    with pytest.raises(render_page.RenderError):
        render_page._run([str(tmp_path / "no-such-tool")])
    monkeypatch.setattr(render_page.deps, "which", lambda tool: None)
    with pytest.raises(render_page.RenderError):
        render_page._sips("a", "b", None)
    with pytest.raises(render_page.RenderError):
        render_page._qlmanage("a", "b", 10)


def test_help_runs_isolated():
    script = os.path.join(os.path.dirname(render_page.__file__), "render_page.py")
    proc = subprocess.run([sys.executable, "-I", script, "--help"], capture_output=True, text=True, check=False)
    assert proc.returncode == 0 and "--max-width" in proc.stdout


def test_jpeg_named_png_is_not_copied_as_png(tmp_path, monkeypatch, capsys):
    fake = tmp_path / "j.png"
    fake.write_bytes(b"\xff\xd8\xff\xe0JFIF")
    monkeypatch.setattr(render_page.deps, "os_key", lambda: "linux")
    assert render_page.main([str(fake), "--out", str(tmp_path / "o.png")]) == 1
    assert "no image converter" in capsys.readouterr().err and not (tmp_path / "o.png").exists()


def test_main_reports_bad_output_without_traceback(tmp_path, monkeypatch, capsys):
    src = tmp_path / "scan.png"
    src.write_bytes(make_png(4, 4))
    monkeypatch.setattr(render_page, "render", lambda *a, **k: (str(tmp_path / "missing.png"), "copy"))
    assert render_page.main([str(src), "--out", str(tmp_path / "o.png")]) == 1
    assert "render_page:" in capsys.readouterr().err
