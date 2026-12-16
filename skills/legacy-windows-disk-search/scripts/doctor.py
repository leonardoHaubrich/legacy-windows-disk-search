"""Check the machine before a search: OS, Python, privileges, optional tools, raw disk access.

Prints what is installed, what each tool is for and how to install it on this OS
(Linux commands are for Debian/Ubuntu; other distros use the same package names where they exist).
Never writes anything; a --source is opened read-only and only 512 (or 4096) bytes are read.

Example:
    python3 doctor.py --for ocr --for mail
    sudo python3 doctor.py --for probe --source /dev/rdisk4 --json

Exit codes: 0 report printed; 1 --source not readable, or (with --strict) a required tool, the
Python version or its XML parser is not usable; 2 usage error; 3 this Python cannot run the
skill (too old or no XML parser) but another interpreter can: the report prints `use: PATH -I`.
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import argparse  # noqa: E402
import errno  # noqa: E402
import json  # noqa: E402
import platform  # noqa: E402
import shutil  # noqa: E402
import stat  # noqa: E402
import subprocess  # noqa: E402
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple  # noqa: E402

from lwds import deps  # noqa: E402

INTENTS = ("probe", "ocr", "mail", "mount")
MIN_PYTHON = (3, 9)
MACFUSE_PATH = "/Library/Filesystems/macfuse.fs"
FUSE_HEADER = "/usr/local/include/fuse/fuse.h"  # macos/mount_ldm.sh compiles ldmcat.c against it
VERSION_TIMEOUT = 5  # seconds; version flags answer instantly, a hang means a broken install
PROBE_SIZES = (512, 4096)  # 4Kn raw devices reject 512-byte reads with EINVAL
MIN_SOURCE_BYTES = 512  # less than one sector: empty or truncated image

# Cheap version flags; some tools print the version on stderr. ldmtool has no version option.
VERSION_ARGS: Dict[str, List[str]] = {
    "pdftotext": ["-v"], "pdftoppm": ["-v"], "tesseract": ["--version"], "swiftc": ["--version"],
    "readpst": ["-V"], "pffexport": ["-V"], "ntfs-3g": ["--version"], "mkntfs": ["--version"],
}

PERMISSION_FIX = {
    "macos": "run with sudo (raw devices are root-only), e.g. sudo python3 doctor.py --source /dev/rdiskN; "
             "if it still fails, give the terminal app Full Disk Access "
             "(System Settings > Privacy & Security > Full Disk Access)",
    "linux": "run with sudo (raw devices are root-only); to make the kernel refuse writes as well, "
             "first run: sudo blockdev --setro /dev/sdX",
    "windows": "open the terminal with 'Run as administrator' and use \\\\.\\PhysicalDriveN",
}
LIST_DEVICES = {
    "macos": "list disks with: diskutil list external  (use /dev/rdiskN, the raw node, for speed)",
    "linux": "list disks with: lsblk -o NAME,SIZE,MODEL,FSTYPE  (use /dev/sdX)",
    "windows": "list disks with: Get-Disk  (PowerShell; use \\\\.\\PhysicalDriveN)",
}
MACFUSE_HINT = ("brew install --cask macfuse, then allow the system extension in "
                "System Settings > Privacy & Security and reboot")
MAIL_NATIVE_NOTE = ("Outlook Express (.dbx), Windows Mail / Windows Live Mail (.eml folders), "
                    "Thunderbird and Eudora (mbox) are read natively: no external tool needed")
# mail.py looks for readpst on this OS's PATH, so a copy installed inside WSL is invisible to it.
MAIL_PST_WINDOWS = ("Outlook PST/OST: no native readpst/pffexport on the Windows PATH; a readpst "
                    "installed inside WSL is not seen by a Windows python3, so run the mail step "
                    "inside WSL: wsl sudo apt install pst-utils python3, then run mail_tool.py with "
                    "WSL's python3 on the copied .pst (C:\\work is /mnt/c/work there)")


def _run_quiet(cmd: List[str]) -> Tuple[Optional[subprocess.CompletedProcess], Optional[str]]:
    """Run cmd with merged output; return (process, problem) where problem names a hang or crash."""
    try:
        proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, timeout=VERSION_TIMEOUT, check=False)
    except subprocess.TimeoutExpired:
        return None, f"found but not responding ({' '.join(cmd[1:])} gave no answer in {VERSION_TIMEOUT} s)"
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"found but cannot run ({exc})"
    return proc, None


def tool_version(path: str, tool: str) -> Tuple[Optional[str], Optional[str]]:
    """Run a tool's version flag and return (version, problem).

    A nonzero exit gives no version but no problem (the tool exists, the flag is just not
    understood); a hang or a failure to start is a problem and the tool counts as unusable.
    """
    args = VERSION_ARGS.get(tool)
    if not args:
        return None, None
    proc, problem = _run_quiet([path, *args])
    if proc is None or proc.returncode != 0:
        return None, problem
    for line in proc.stdout.decode("utf-8", "replace").splitlines():
        if line.strip():
            return line.strip()[:100], None
    return None, None


def tesseract_languages(path: str) -> Optional[List[str]]:
    """Return the language packs tesseract reports, or None when it cannot be asked."""
    proc, _problem = _run_quiet([path, "--list-langs"])
    if proc is None or proc.returncode != 0:
        return None
    lines = proc.stdout.decode("utf-8", "replace").splitlines()
    return [line.strip() for line in lines if line.strip() and not line.startswith("List of")]


def xcode_tool_usable(path: Optional[str]) -> bool:
    """True when a developer tool really works; /usr/bin/swiftc and /usr/bin/cc are shims on
    macOS that need the Command Line Tools."""
    if not path:
        return False
    if deps.os_key() != "macos" or not path.startswith("/usr/bin/"):
        return True
    try:  # running the shim without CLT pops up an installer dialog, so ask xcode-select
        proc = subprocess.run(["xcode-select", "-p"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=VERSION_TIMEOUT, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def check_tool(tool: str, versions: bool = True) -> Dict[str, Any]:
    """Describe one tool from lwds.deps.TOOLS: found, usable, path, version and install command.

    'usable' is False when the tool is missing or hangs/crashes on its version flag.
    """
    purpose, cmds = deps.TOOLS[tool]
    path = deps.which(tool)
    if tool == "swiftc" and not xcode_tool_usable(path):
        path = None
    version, problem = tool_version(path, tool) if (path and versions) else (None, None)
    install = cmds.get(deps.os_key(), "see the tool's documentation")
    info: Dict[str, Any] = {
        "name": tool, "purpose": purpose, "found": bool(path), "usable": bool(path) and problem is None,
        "problem": problem, "path": path, "version": version, "install": install,
        "applicable": bool(path) or not install.startswith("(")}
    if tool == "tesseract" and info["usable"] and versions:
        info["languages"] = tesseract_languages(path)  # type: ignore[arg-type]
    return info


def is_admin() -> bool:
    """True when running as root (POSIX) or as an elevated administrator (Windows)."""
    if deps.os_key() == "windows":
        try:
            import ctypes
            return bool(ctypes.windll.shell32.IsUserAnAdmin())  # type: ignore[attr-defined]
        except (ImportError, AttributeError, OSError):
            return False
    geteuid = getattr(os, "geteuid", None)
    return bool(geteuid and geteuid() == 0)


def privilege_status() -> Dict[str, Any]:
    """Report whether raw devices can be opened without elevation."""
    admin = is_admin()
    note = ("elevated: raw devices can be opened" if admin
            else "not elevated: images and mounted folders work; raw devices need: "
                 + PERMISSION_FIX[deps.os_key()])
    return {"admin": admin, "note": note}


def macfuse_status() -> Optional[Dict[str, Any]]:
    """On macOS report whether macFUSE is installed (needed only to mount); None elsewhere."""
    if deps.os_key() != "macos":
        return None
    present = os.path.isdir(MACFUSE_PATH)
    version = None
    if present:
        # Best effort: plistlib needs pyexpat (broken in some builds) and a bad plist raises ExpatError.
        try:
            import plistlib
            with open(os.path.join(MACFUSE_PATH, "Contents", "Info.plist"), "rb") as handle:
                info = plistlib.load(handle)
            if isinstance(info, dict) and isinstance(info.get("CFBundleShortVersionString"), str):
                version = info["CFBundleShortVersionString"]
        except Exception:  # noqa: BLE001 - the version is cosmetic, never fail the report
            version = None
    return {"found": present, "path": MACFUSE_PATH, "version": version, "install": MACFUSE_HINT}


def ldmcat_build_status() -> Optional[Dict[str, Any]]:
    """On macOS report what mount_ldm.sh needs to build ldmcat: a C compiler and macFUSE headers."""
    if deps.os_key() != "macos":
        return None
    compiler = deps.which("cc")
    return {"cc": compiler if xcode_tool_usable(compiler) else None,
            "headers": os.path.isfile(FUSE_HEADER)}


def python_status() -> Dict[str, Any]:
    """Check the interpreter version and that its XML parser (pyexpat) loads."""
    xml_error = None
    try:  # docx/xlsx/odt extraction parses XML; a broken pyexpat breaks it
        import xml.parsers.expat  # noqa: F401
    except ImportError as exc:
        xml_error = str(exc).splitlines()[0][:200]
    return {"version": platform.python_version(), "executable": sys.executable,
            "ok": sys.version_info[:2] >= MIN_PYTHON, "xml_ok": xml_error is None, "xml_error": xml_error}


FALLBACK_PATHS = ("/usr/bin/python3", "/usr/local/bin/python3", "/opt/homebrew/bin/python3")
FALLBACK_NAMES = ("python3",) + tuple(f"python3.{minor}" for minor in range(14, MIN_PYTHON[1] - 1, -1))
FALLBACK_PROBE = ("import sys, xml.parsers.expat; "
                  f"sys.exit(0 if sys.version_info[:2] >= {MIN_PYTHON!r} else 1)")
EXIT_USE_FALLBACK = 3


def interpreter_candidates() -> List[str]:
    """Return other python3 interpreters on this machine (PATH names, then usual paths), deduplicated."""
    found = [shutil.which(name) for name in FALLBACK_NAMES] + list(FALLBACK_PATHS)
    seen = {os.path.realpath(sys.executable)}
    out = []
    for path in found:
        if not path or not os.path.isfile(path):
            continue
        real = os.path.realpath(path)
        if real not in seen:
            seen.add(real)
            out.append(path)
    return out


Runner = Callable[[List[str]], Tuple[Optional[subprocess.CompletedProcess], Optional[str]]]


def find_fallback(candidates: Optional[Sequence[str]] = None, run: Optional[Runner] = None) -> Optional[str]:
    """Return the first interpreter that is Python 3.9+ and loads pyexpat in isolated mode, or None.

    macOS /usr/bin shims are skipped without the Command Line Tools (running one opens an installer).
    """
    run = run or _run_quiet
    for path in interpreter_candidates() if candidates is None else candidates:
        if not xcode_tool_usable(path):
            continue
        proc, _problem = run([path, "-I", "-c", FALLBACK_PROBE])
        if proc is not None and proc.returncode == 0:
            return path
    return None


def vision_status(tools: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """Apple Vision OCR needs macOS and a working swiftc (compiled once, then cached)."""
    if deps.os_key() != "macos":
        return {"available": False, "note": "Apple Vision exists only on macOS: use tesseract"}
    if tools["swiftc"]["usable"]:
        return {"available": True, "note": "swiftc found; PDFs are rendered with PDFKit"}
    return {"available": False, "note": "install the Command Line Tools: " + tools["swiftc"]["install"]}


def _missing(tools: Dict[str, Dict[str, Any]], *names: str) -> List[str]:
    """Install hints for the named tools that are missing or not working."""
    hints = []
    for name in names:
        tool = tools[name]
        if not tool["found"]:
            hints.append(f"{name}: {tool['install']}")
        elif not tool["usable"]:
            hints.append(f"{name}: {tool['problem']}; reinstall: {tool['install']}")
    return hints


def _ocr_notes(tools: Dict[str, Dict[str, Any]]) -> List[str]:
    """Optional OCR hints: pdftotext and the installed tesseract language packs."""
    notes = []
    if not tools["pdftotext"]["usable"]:
        notes.append("optional pdftotext (better PDF text layer): " + tools["pdftotext"]["install"])
    langs = tools["tesseract"].get("languages")
    if langs is not None:  # matters only for the tesseract backend: each --lang needs its pack
        notes.append("tesseract languages: " + (", ".join(langs) or "none")
                     + " (tesseract backend: each ocr.py --lang needs its pack, e.g. en-US -> 'eng'; "
                     + "more packs: " + tools["tesseract"]["install"] + ")")
    return notes


def _mail_notes(tools: Dict[str, Dict[str, Any]]) -> List[str]:
    """Mail notes: native formats, then how Outlook PST/OST will be converted on this OS."""
    notes = [MAIL_NATIVE_NOTE]
    readpst, pffexport = tools["readpst"], tools["pffexport"]
    if readpst["usable"] or pffexport["usable"]:
        notes.append("Outlook PST/OST: converter found")
        return notes
    broken = [f"{tool['name']} {tool['problem']}" for tool in (readpst, pffexport) if tool["problem"]]
    if broken:
        notes.append("Outlook PST/OST: " + "; ".join(broken))
    if deps.os_key() == "windows":
        notes.append(MAIL_PST_WINDOWS)
    else:  # readpst is the one converter packaged on every POSIX platform we document
        notes.append("Outlook PST/OST need readpst: " + readpst["install"]
                     + " (pffexport from libpff is used instead when it is on the PATH)")
    return notes


def _mount_missing(tools: Dict[str, Dict[str, Any]], macfuse: Optional[Dict[str, Any]],
                   ldmcat: Optional[Dict[str, Any]]) -> List[str]:
    """What the POSIX mount path lacks: ntfs-3g, plus macFUSE and the ldmcat build on macOS."""
    missing = _missing(tools, "ntfs-3g")
    if macfuse is not None and not macfuse["found"]:
        missing.append("macFUSE: " + MACFUSE_HINT)
    if ldmcat is not None:
        if not ldmcat["cc"]:
            missing.append("C compiler (macos/mount_ldm.sh builds ldmcat for dynamic disks): "
                           "xcode-select --install")
        if (macfuse is None or macfuse["found"]) and not ldmcat["headers"]:
            missing.append(f"macFUSE headers ({FUSE_HEADER}, needed to build ldmcat): "
                           "brew reinstall --cask macfuse")
    return missing


def intent_status(intent: str, tools: Dict[str, Dict[str, Any]], vision: Dict[str, Any],
                  macfuse: Optional[Dict[str, Any]], ldmcat: Optional[Dict[str, Any]] = None
                  ) -> Dict[str, Any]:
    """Decide whether the tools needed for one intent are present and working.

    Rules: probe needs nothing; ocr needs Vision OR (tesseract AND pdftoppm); mail needs nothing
    (readpst/pffexport only for PST/OST); mount needs ntfs-3g (+ macFUSE, cc and the macFUSE headers
    on macOS, where mount_ldm.sh builds ldmcat; nothing on Windows).
    """
    missing: List[str] = []
    notes: List[str] = []
    if intent == "probe":
        notes.append("raw NTFS/LDM reading is pure Python: no external tool needed")
    elif intent == "ocr":
        tess_missing = _missing(tools, "tesseract", "pdftoppm")
        if vision["available"]:
            notes.append("backend: vision")
        elif not tess_missing:
            notes.append("backend: tesseract (+ pdftoppm to render PDF pages)")
        else:
            missing.extend(tess_missing)
        notes.extend(_ocr_notes(tools))
    elif intent == "mail":
        notes.extend(_mail_notes(tools))
    elif intent == "mount":
        if deps.os_key() == "windows":
            notes.append("Windows mounts NTFS natively; dynamic disks appear in Disk Management")
        else:
            missing.extend(_mount_missing(tools, macfuse, ldmcat))
            if macfuse is not None and macfuse["found"]:
                notes.append("macFUSE's system extension must be allowed in System Settings > "
                             "Privacy & Security (not checked here)")
            if deps.os_key() == "linux" and not tools["ldmtool"]["found"]:
                notes.append("optional ldmtool for dynamic disks: " + tools["ldmtool"]["install"])
        notes.append("mounting is optional: the raw readers work without it")
    else:
        raise ValueError(f"unknown intent: {intent}")
    return {"intent": intent, "ok": not missing, "missing": missing, "notes": notes}


def _source_fix(err: int) -> str:
    """Suggest a fix for an errno raised while opening or reading a source."""
    key = deps.os_key()
    if err in (errno.EACCES, errno.EPERM):
        return PERMISSION_FIX[key]
    if err == errno.ENOENT:
        return "path not found; " + LIST_DEVICES[key]
    if err == errno.EBUSY:
        return "device busy; unmount its volumes first (read-only access is still safe)"
    return "check the path; " + LIST_DEVICES[key]


def _source_kind(fd: int, source: str) -> Optional[str]:
    """Classify an open source as 'device' or 'file'; None when fstat fails."""
    if source.startswith("\\\\.\\"):  # Windows \\.\PhysicalDriveN: fstat says little there
        return "device"
    try:
        mode = os.fstat(fd).st_mode
    except OSError:
        return None
    return "device" if (stat.S_ISBLK(mode) or stat.S_ISCHR(mode)) else "file"


def _reject_source_type(source: str) -> Optional[Tuple[str, str]]:
    """Return (error, fix) for a path that is not a file or a device; a FIFO would block os.open."""
    if source.startswith("\\\\.\\"):  # Windows \\.\PhysicalDriveN: stat says little there
        return None
    try:
        mode = os.stat(source).st_mode
    except OSError:
        return None  # os.open reports the errno with a fix
    if stat.S_ISDIR(mode):
        return ("is a directory",
                "pass a raw device or an image file; for a mounted folder use inventory_walk.py")
    if not (stat.S_ISREG(mode) or stat.S_ISBLK(mode) or stat.S_ISCHR(mode)):
        return "not a regular file or a device (FIFO or socket?)", "pass a raw device or an image file"
    return None


def check_source(source: str) -> Dict[str, Any]:
    """Open a device or image read-only and read its first sector to prove raw access works."""
    result: Dict[str, Any] = {"source": source, "readable": False, "kind": None, "bytes_read": 0,
                              "boot_signature": False, "error": None, "fix": None}
    rejected = _reject_source_type(source)
    if rejected:
        result.update(error=rejected[0], fix=rejected[1])
        return result
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)  # never a write flag: the source is evidence
    try:
        fd = os.open(source, flags)
    except OSError as exc:
        result.update(error=f"{exc.strerror} (errno {exc.errno})", fix=_source_fix(exc.errno or 0))
        return result
    try:
        result["kind"] = _source_kind(fd, source)
        data = b""
        for size in PROBE_SIZES:
            try:
                data = os.read(fd, size)
                break
            except OSError as exc:
                if exc.errno == errno.EINVAL and size != PROBE_SIZES[-1]:
                    continue
                result.update(error=f"{exc.strerror} (errno {exc.errno})", fix=_source_fix(exc.errno or 0))
                return result
    finally:
        os.close(fd)
    result.update(bytes_read=len(data), boot_signature=data[510:512] == b"\x55\xaa")
    if len(data) < MIN_SOURCE_BYTES:
        result.update(error=f"short read: {len(data)} bytes, less than one {MIN_SOURCE_BYTES}-byte sector",
                      fix="the image is empty or truncated, or the device has no medium; check the path")
    else:
        result["readable"] = True
    return result


def collect(intents: List[str], source: Optional[str] = None, versions: bool = True) -> Dict[str, Any]:
    """Gather the whole report as a JSON-ready dict."""
    tools = {name: check_tool(name, versions) for name in deps.TOOLS}
    macfuse = macfuse_status()
    ldmcat = ldmcat_build_status()
    vision = vision_status(tools)
    python = python_status()
    python["fallback"] = None if python["ok"] and python["xml_ok"] else find_fallback()
    return {
        "os": {"system": platform.system(), "release": platform.release(), "machine": platform.machine(),
               "key": deps.os_key()},
        "python": python,
        "privileges": privilege_status(),
        "tools": list(tools.values()),
        "macfuse": macfuse,
        "ldmcat_build": ldmcat,
        "vision": vision,
        "intents": [intent_status(name, tools, vision, macfuse, ldmcat) for name in intents],
        "source": check_source(source) if source is not None else None,
    }


def format_report(report: Dict[str, Any]) -> str:
    """Render the report as plain text for a terminal."""
    osinfo, py, priv = report["os"], report["python"], report["privileges"]
    lines = [f"OS:         {osinfo['system']} {osinfo['release']} ({osinfo['machine']})",
             f"Python:     {py['version']} ({py['executable']})"
             + ("" if py["ok"] else "  TOO OLD: need 3.9+")]
    if not py["xml_ok"]:
        lines.append(f"            XML parser broken ({py['xml_error']}): office-document text extraction "
                     "will fail")
    if not (py["ok"] and py["xml_ok"]):
        lines.append(fallback_advice(py.get("fallback")))
    lines.append(f"Privileges: {priv['note']}")
    if report["macfuse"] is not None:
        mf = report["macfuse"]
        lines.append("macFUSE:    " + (f"installed {mf['version'] or ''}".rstrip() if mf["found"]
                                       else "not installed (only needed to mount): " + mf["install"]))
    lines.append(f"Vision OCR: {'yes' if report['vision']['available'] else 'no'} ({report['vision']['note']})")
    lines.append("")
    lines.append("Tools:")
    width = max(len(tool["name"]) for tool in report["tools"])
    for tool in report["tools"]:
        if tool["found"] and not tool["usable"]:
            lines.append(f"  [broken]  {tool['name']:<{width}}  {tool['problem']}. "
                         f"Reinstall: {tool['install']}")
        elif tool["found"]:
            lines.append(f"  [ok]      {tool['name']:<{width}}  {tool['version'] or tool['path']}")
        elif not tool["applicable"]:
            lines.append(f"  [n/a]     {tool['name']:<{width}}  {tool['install'].strip('()')}")
        else:
            lines.append(f"  [missing] {tool['name']:<{width}}  {tool['purpose']}. Install: {tool['install']}")
    for intent in report["intents"]:
        lines.append("")
        lines.append(f"For {intent['intent']}: {'OK' if intent['ok'] else 'MISSING TOOLS'}")
        lines.extend(f"  missing: {item}" for item in intent["missing"])
        lines.extend(f"  note: {item}" for item in intent["notes"])
    src = report["source"]
    if src is not None:
        lines.append("")
        if src["readable"]:
            sig = ", boot signature 55AA" if src["boot_signature"] else ", no 55AA boot signature"
            lines.append(f"Source {src['source']}: readable ({src['kind']}, {src['bytes_read']} bytes{sig})")
        else:
            lines.append(f"Source {src['source']}: NOT readable: {src['error']}")
            lines.append(f"  fix: {src['fix']}")
    return "\n".join(lines)


def fallback_advice(fallback: Optional[str]) -> str:
    """Tell how to run the skill's commands with a working interpreter (or how to get one)."""
    if not fallback:
        return ("            no working python3 found: install Python 3.9+ (python.org, brew install python, "
                "sudo apt install python3)")
    return (f"            use: {fallback} -I   (write it in place of 'python3 -I' in every command; "
            "do not put the interpreter and -I in one shell variable: zsh does not split it)")


def build_parser() -> argparse.ArgumentParser:
    """Command-line interface."""
    parser = argparse.ArgumentParser(
        prog="doctor.py",
        description="Check OS, Python, privileges, optional tools (with install commands) and raw\n"
                    "read access. Never writes; --source is opened read-only.\n\n"
                    "intents:\n"
                    "  probe  nothing extra (NTFS/LDM readers are pure Python)\n"
                    "  ocr    Apple Vision (macOS) OR tesseract + pdftoppm\n"
                    "  mail   nothing for Outlook Express DBX, Windows (Live) Mail EML, mbox;\n"
                    "         readpst or pffexport for Outlook PST/OST\n"
                    "  mount  ntfs-3g (+ macFUSE, cc and the macFUSE headers on macOS to build\n"
                    "         ldmcat); optional, Windows mounts natively",
        epilog="example: python3 doctor.py --for ocr --for mail --strict\n"
               "         sudo python3 doctor.py --source /dev/rdisk4 --json\n\n"
               "exit codes: 0 report printed; 1 --source not readable, or with --strict a\n"
               "            required tool, the Python version or its XML parser is not usable;\n"
               "            2 usage error; 3 this Python cannot run the skill but another one\n"
               "            can (see the 'use:' line)",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--for", dest="intents", action="append", choices=INTENTS, metavar="INTENT",
                        help="what you plan to do: probe, ocr, mail, mount (repeatable; default: all, "
                             "informational)")
    parser.add_argument("--source", help="device or image to test read-only (reads the first sector)")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    parser.add_argument("--strict", action="store_true",
                        help="exit 1 when a tool required by an intent given with --for is missing or "
                             "broken, or when Python is too old or its XML parser does not load")
    parser.add_argument("--no-versions", action="store_true", help="skip running tools for their versions")
    return parser


def failures(report: Dict[str, Any], chosen: List[str], strict: bool) -> List[str]:
    """Reasons for exit 1: an unreadable --source always; tools and Python only with --strict."""
    reasons = []
    src = report["source"]
    if src is not None and not src["readable"]:
        reasons.append(f"source not readable: {src['error']}")
    if strict:
        unmet = [item["intent"] for item in report["intents"] if not item["ok"] and item["intent"] in chosen]
        if unmet:
            reasons.append("missing tools for: " + ", ".join(unmet))
        if not report["python"]["ok"]:
            reasons.append("Python too old: need 3.9+")
        if not report["python"]["xml_ok"]:
            reasons.append("Python XML parser broken")
    return reasons


def main(argv: Optional[List[str]] = None) -> int:
    """Entry point: print the report; exit 1 on an unreadable source or (with --strict) unmet needs."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.source is not None and not args.source.strip():
        parser.error("--source is empty")
    chosen = list(dict.fromkeys(args.intents or []))
    report = collect(chosen or list(INTENTS), args.source, versions=not args.no_versions)
    print(json.dumps(report, indent=2) if args.json else format_report(report))
    reasons = failures(report, chosen, args.strict)
    for reason in reasons:
        print("doctor: " + reason, file=sys.stderr)
    fallback = report["python"].get("fallback")
    if fallback and all(reason.startswith("Python") for reason in reasons):
        print(f"doctor: this Python cannot run the skill; use: {fallback} -I", file=sys.stderr)
        return EXIT_USE_FALLBACK
    return 1 if reasons else 0


if __name__ == "__main__":
    raise SystemExit(main())
