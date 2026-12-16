"""External tool table: what each optional tool is for and how to install it per OS."""
from __future__ import annotations

import platform
import shutil
from typing import Dict, Optional

# tool -> (purpose, {os_key: install command})
TOOLS: Dict[str, tuple] = {
    "pdftotext": ("PDF text extraction (poppler)", {
        "macos": "brew install poppler", "linux": "sudo apt install poppler-utils",
        "windows": "winget install oschwartz10612.Poppler  (or: choco install poppler)"}),
    "pdftoppm": ("render PDF pages to images (poppler)", {
        "macos": "brew install poppler", "linux": "sudo apt install poppler-utils",
        "windows": "winget install oschwartz10612.Poppler  (or: choco install poppler)"}),
    "tesseract": ("OCR on Linux/Windows (and macOS fallback)", {
        "macos": "brew install tesseract tesseract-lang", "linux": "sudo apt install tesseract-ocr tesseract-ocr-por",
        "windows": "winget install UB-Mannheim.TesseractOCR"}),
    "swiftc": ("Apple Vision OCR backend (macOS only)", {
        "macos": "xcode-select --install", "linux": "(not available: use tesseract)",
        "windows": "(not available: use tesseract)"}),
    "readpst": ("convert Outlook PST/OST to .eml (libpst)", {
        "macos": "brew install libpst", "linux": "sudo apt install pst-utils",
        "windows": "use WSL: wsl sudo apt install pst-utils"}),
    "pffexport": ("alternative PST/OST exporter (libpff)", {
        "macos": "(no Homebrew formula: use readpst instead, brew install libpst)", "linux": "sudo apt install pff-tools",
        "windows": "use WSL: wsl sudo apt install pff-tools"}),
    "ntfs-3g": ("optional: mount NTFS read-only through FUSE", {
        "macos": "brew install --cask macfuse && brew install gromgit/fuse/ntfs-3g-mac",
        "linux": "sudo apt install ntfs-3g", "windows": "(native NTFS: not needed)"}),
    "mkntfs": ("tests only: build synthetic NTFS images", {
        "macos": "brew install gromgit/fuse/ntfs-3g-mac", "linux": "sudo apt install ntfs-3g",
        "windows": "(tests that need it are skipped)"}),
    "ldmtool": ("optional on Linux: map dynamic-disk volumes with device-mapper", {
        "macos": "(not available: use the built-in LDM reader)", "linux": "sudo apt install ldmtool",
        "windows": "(native: not needed)"}),
}


def os_key() -> str:
    """Return 'macos', 'linux' or 'windows' for the running system."""
    name = platform.system().lower()
    if name == "darwin":
        return "macos"
    if name.startswith("win"):
        return "windows"
    return "linux"


def which(tool: str) -> Optional[str]:
    """Return the full path of tool, or None when it is not installed."""
    return shutil.which(tool)


def install_hint(tool: str) -> str:
    """Return a one-line install hint for tool on this OS."""
    purpose, cmds = TOOLS.get(tool, ("", {}))
    cmd = cmds.get(os_key(), "see the tool's documentation")
    return f"{tool} not found ({purpose}). Install: {cmd}"


def require(tool: str) -> str:
    """Return the path of tool or raise RuntimeError with an install hint."""
    path = which(tool)
    if not path:
        raise RuntimeError(install_hint(tool))
    return path
