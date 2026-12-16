"""Tests for doctor.py: tool table, intents, privileges, macFUSE and read-only source probing."""
from __future__ import annotations

import errno
import json
import os
import plistlib
import subprocess
import sys
import types
from typing import Callable, Dict, Iterable, Optional

import pytest

import doctor
from lwds import deps

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(doctor.__file__)), "doctor.py")


@pytest.fixture
def fake_env(monkeypatch: pytest.MonkeyPatch, tmp_path) -> Callable[..., None]:
    """Return a setter that fakes the OS key, the installed tools and macFUSE presence."""
    def setup(os_key: str, installed: Iterable[str] = (), macfuse: bool = True, headers: bool = True,
              broken: Iterable[str] = ()) -> None:
        found = {name: f"/opt/bin/{name}" for name in [*installed, *broken]}
        bundle = tmp_path / ("macfuse.fs" if macfuse else "absent.fs")
        if macfuse:
            bundle.mkdir(exist_ok=True)
        header = tmp_path / ("fuse.h" if headers else "absent.h")
        if headers:
            header.write_text("/* synthetic */")
        hung = set(broken)

        def fake_version(path: str, tool: str):  # type: ignore[no-untyped-def]
            return (None, "found but not responding") if tool in hung else (f"{tool} 1.0", None)

        monkeypatch.setattr(deps, "os_key", lambda: os_key)
        monkeypatch.setattr(deps, "which", lambda tool: found.get(tool))
        monkeypatch.setattr(doctor, "tool_version", fake_version)
        monkeypatch.setattr(doctor, "tesseract_languages", lambda path: ["eng", "osd"])
        monkeypatch.setattr(doctor, "MACFUSE_PATH", str(bundle))
        monkeypatch.setattr(doctor, "FUSE_HEADER", str(header))
    return setup


def _intent(report: Dict, name: str) -> Dict:
    return next(item for item in report["intents"] if item["intent"] == name)


def test_collect_lists_every_tool_with_install_command(fake_env: Callable[..., None]) -> None:
    fake_env("linux", installed=["pdftotext"])
    report = doctor.collect(list(doctor.INTENTS))
    names = [tool["name"] for tool in report["tools"]]
    assert names == list(deps.TOOLS)
    pdftotext = report["tools"][0]
    assert pdftotext["found"] and pdftotext["version"] == "pdftotext 1.0"
    readpst = next(tool for tool in report["tools"] if tool["name"] == "readpst")
    assert not readpst["found"] and readpst["install"] == "sudo apt install pst-utils"
    assert report["macfuse"] is None and report["source"] is None


def test_collect_without_versions_skips_probes(fake_env: Callable[..., None]) -> None:
    fake_env("linux", installed=["tesseract"])
    report = doctor.collect(["probe"], versions=False)
    assert all(tool["version"] is None for tool in report["tools"])


@pytest.mark.parametrize("os_key, installed, ok, backend", [
    ("macos", ["swiftc"], True, "vision"),
    ("macos", ["tesseract", "pdftoppm"], True, "tesseract"),
    ("linux", ["tesseract", "pdftoppm"], True, "tesseract"),
    ("linux", ["swiftc", "tesseract"], False, None),
    ("windows", [], False, None),
])
def test_ocr_intent_needs_vision_or_tesseract_and_pdftoppm(
        fake_env: Callable[..., None], os_key: str, installed: list, ok: bool, backend: Optional[str]) -> None:
    fake_env(os_key, installed=installed)
    item = _intent(doctor.collect(["ocr"]), "ocr")
    assert item["ok"] is ok
    if backend:
        assert any(backend in note for note in item["notes"])
    else:
        assert any(m.startswith("pdftoppm") for m in item["missing"])


def test_mail_intent_is_ok_without_tools_and_explains_pst(fake_env: Callable[..., None]) -> None:
    fake_env("linux")
    item = _intent(doctor.collect(["mail"]), "mail")
    assert item["ok"]
    text = " ".join(item["notes"])
    assert "Windows Live Mail" in text and ".dbx" in text
    assert "readpst" in text and "pst-utils" in text


def test_mail_intent_reports_converter_found(fake_env: Callable[..., None]) -> None:
    fake_env("macos", installed=["pffexport"])
    item = _intent(doctor.collect(["mail"]), "mail")
    assert "Outlook PST/OST: converter found" in item["notes"]


def test_mail_intent_on_macos_points_only_to_readpst(fake_env: Callable[..., None]) -> None:
    fake_env("macos")
    text = " ".join(_intent(doctor.collect(["mail"]), "mail")["notes"])
    assert "brew install libpst" in text and "brew install libpff" not in text


def test_mail_intent_on_windows_says_to_run_inside_wsl(fake_env: Callable[..., None]) -> None:
    fake_env("windows")
    text = " ".join(_intent(doctor.collect(["mail"]), "mail")["notes"])
    assert "Outlook" in text and "inside WSL" in text and "not seen" in text


def test_mail_intent_does_not_count_a_hanging_converter(fake_env: Callable[..., None]) -> None:
    fake_env("linux", broken=["readpst"])
    report = doctor.collect(["mail"])
    notes = _intent(report, "mail")["notes"]
    assert "Outlook PST/OST: converter found" not in notes
    assert any("readpst found but not responding" in note for note in notes)
    assert "[broken]  readpst" in doctor.format_report(report)


def test_ocr_intent_fails_with_hanging_tesseract(fake_env: Callable[..., None],
                                                 capsys: pytest.CaptureFixture) -> None:
    fake_env("linux", installed=["pdftoppm"], broken=["tesseract"])
    item = _intent(doctor.collect(["ocr"]), "ocr")
    assert not item["ok"] and any("not responding" in m for m in item["missing"])
    assert doctor.main(["--for", "ocr", "--strict"]) == 1


def test_ocr_intent_lists_tesseract_languages(fake_env: Callable[..., None]) -> None:
    fake_env("linux", installed=["tesseract", "pdftoppm"])
    notes = _intent(doctor.collect(["ocr"]), "ocr")["notes"]
    assert any(note.startswith("tesseract languages: eng, osd") and "'eng'" in note for note in notes)
    assert not any("languages" in note for note in _intent(doctor.collect(["ocr"], versions=False),
                                                           "ocr")["notes"])


@pytest.mark.parametrize("os_key, installed, macfuse, headers, ok, expect", [
    ("linux", [], True, True, False, "ntfs-3g"),
    ("linux", ["ntfs-3g"], True, True, True, None),
    ("macos", ["ntfs-3g", "cc"], False, False, False, "macFUSE:"),
    ("macos", ["ntfs-3g", "cc"], True, True, True, None),
    ("macos", ["ntfs-3g"], True, True, False, "C compiler"),
    ("macos", ["ntfs-3g", "cc"], True, False, False, "macFUSE headers"),
    ("windows", [], True, True, True, None),
])
def test_mount_intent(fake_env: Callable[..., None], os_key: str, installed: list, macfuse: bool,
                      headers: bool, ok: bool, expect: Optional[str]) -> None:
    fake_env(os_key, installed=installed, macfuse=macfuse, headers=headers)
    item = _intent(doctor.collect(["mount"]), "mount")
    assert item["ok"] is ok
    if expect:
        assert any(m.startswith(expect) for m in item["missing"])
    if os_key == "macos" and macfuse:
        assert any("system extension" in note for note in item["notes"])


def test_ldmcat_build_status_rejects_cc_shim_without_clt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(deps, "os_key", lambda: "linux")
    assert doctor.ldmcat_build_status() is None
    monkeypatch.setattr(deps, "os_key", lambda: "macos")
    monkeypatch.setattr(deps, "which", lambda tool: "/usr/bin/cc")
    monkeypatch.setattr(doctor, "xcode_tool_usable", lambda path: False)
    assert doctor.ldmcat_build_status()["cc"] is None


def test_unknown_intent_raises() -> None:
    with pytest.raises(ValueError):
        doctor.intent_status("bogus", {}, {"available": False}, None)


def test_vision_unavailable_off_macos_and_without_swiftc(fake_env: Callable[..., None]) -> None:
    fake_env("linux", installed=["swiftc"])
    assert not doctor.collect([])["vision"]["available"]
    fake_env("macos")
    vision = doctor.collect([])["vision"]
    assert not vision["available"] and "xcode-select" in vision["note"]


def test_tool_not_applicable_on_this_os(fake_env: Callable[..., None]) -> None:
    fake_env("macos")
    report = doctor.collect([])
    ldmtool = next(tool for tool in report["tools"] if tool["name"] == "ldmtool")
    assert ldmtool["applicable"] is False
    assert "[n/a]     ldmtool" in doctor.format_report(report)


def test_main_strict_fails_only_for_chosen_intents(fake_env: Callable[..., None],
                                                   capsys: pytest.CaptureFixture) -> None:
    fake_env("linux")
    assert doctor.main(["--for", "ocr"]) == 0
    assert doctor.main(["--for", "ocr", "--strict"]) == 1
    assert "missing tools for: ocr" in capsys.readouterr().err
    assert doctor.main(["--for", "mail", "--strict"]) == 0
    assert doctor.main(["--strict"]) == 0


def test_main_json_output_is_parseable(fake_env: Callable[..., None], capsys: pytest.CaptureFixture) -> None:
    fake_env("linux", installed=["readpst"])
    assert doctor.main(["--json", "--for", "mail", "--for", "mail"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert [item["intent"] for item in data["intents"]] == ["mail"]
    assert data["os"]["key"] == "linux" and data["python"]["ok"] is True


def test_main_text_output_shows_sections(fake_env: Callable[..., None], capsys: pytest.CaptureFixture,
                                         tmp_path) -> None:
    fake_env("macos", macfuse=False)
    image = tmp_path / "disk.img"
    image.write_bytes(b"\0" * 510 + b"\x55\xaa")
    assert doctor.main(["--for", "mount", "--source", str(image)]) == 0
    out = capsys.readouterr().out
    assert "macFUSE:    not installed" in out
    assert "For mount: MISSING TOOLS" in out
    assert "readable (file, 512 bytes, boot signature 55AA)" in out


def test_format_report_flags_old_python_and_unreadable_source(fake_env: Callable[..., None]) -> None:
    fake_env("linux")
    report = doctor.collect([], source="/nonexistent/lwds-test-disk")
    report["python"]["ok"] = False
    text = doctor.format_report(report)
    assert "TOO OLD" in text
    assert "NOT readable" in text and "lsblk" in text


def test_check_source_reads_first_sector_read_only(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    image = tmp_path / "disk.img"
    image.write_bytes(b"\0" * 510 + b"\x55\xaa" + b"\1" * 1024)
    seen = []
    real_open = os.open

    def spy_open(path, flags, *args):  # type: ignore[no-untyped-def]
        seen.append(flags)
        return real_open(path, flags, *args)

    monkeypatch.setattr(doctor.os, "open", spy_open)
    before = image.read_bytes()
    result = doctor.check_source(str(image))
    assert result["readable"] and result["kind"] == "file"
    assert result["bytes_read"] == 512 and result["boot_signature"]
    write_bits = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC
    assert seen and all(flags & write_bits == 0 for flags in seen)
    assert image.read_bytes() == before


@pytest.mark.parametrize("content", [b"", b"abc", b"\0" * 511])
def test_check_source_short_image_is_not_readable(tmp_path, content: bytes) -> None:
    image = tmp_path / "short.img"
    image.write_bytes(content)
    result = doctor.check_source(str(image))
    assert not result["readable"] and result["bytes_read"] == len(content)
    assert "short read" in result["error"] and "truncated" in result["fix"]


@pytest.mark.skipif(not os.path.exists("/dev/null"), reason="needs /dev/null")
def test_check_source_empty_device_is_not_readable() -> None:
    result = doctor.check_source("/dev/null")
    assert not result["readable"] and result["kind"] == "device" and "short read" in result["error"]


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs os.mkfifo")
def test_check_source_rejects_fifo_without_blocking(tmp_path) -> None:
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    result = doctor.check_source(str(fifo))  # opening a FIFO with no writer would block forever
    assert not result["readable"] and "FIFO" in result["error"]


def test_check_source_missing_path_gives_list_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(deps, "os_key", lambda: "macos")
    result = doctor.check_source("/nonexistent/lwds-test-disk")
    assert not result["readable"] and "errno" in result["error"]
    assert "diskutil list external" in result["fix"]


def test_check_source_directory_is_rejected(tmp_path) -> None:
    result = doctor.check_source(str(tmp_path))
    assert not result["readable"] and "inventory_walk.py" in result["fix"]


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root can read mode-000 files")
def test_check_source_permission_denied_gives_os_fix(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    image = tmp_path / "locked.img"
    image.write_bytes(b"\0" * 512)
    image.chmod(0)
    monkeypatch.setattr(deps, "os_key", lambda: "linux")
    try:
        result = doctor.check_source(str(image))
    finally:
        image.chmod(0o600)
    assert not result["readable"] and "sudo" in result["fix"] and "blockdev --setro" in result["fix"]
    assert "disk' group" not in result["fix"] and "usermod" not in result["fix"]


def test_check_source_retries_4096_on_einval(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    image = tmp_path / "4kn.img"
    image.write_bytes(b"\2" * 8192)
    real_read = os.read
    sizes = []

    def picky_read(fd: int, size: int) -> bytes:
        sizes.append(size)
        if size < 4096:
            raise OSError(errno.EINVAL, "Invalid argument")
        return real_read(fd, size)

    monkeypatch.setattr(doctor.os, "read", picky_read)
    result = doctor.check_source(str(image))
    assert sizes == [512, 4096] and result["readable"] and result["bytes_read"] == 4096


@pytest.mark.parametrize("err, expected", [
    (errno.EIO, "check the path"),
    (errno.EBUSY, "unmount"),
    (errno.EACCES, "Run as administrator"),
])
def test_check_source_read_errors(tmp_path, monkeypatch: pytest.MonkeyPatch, err: int, expected: str) -> None:
    image = tmp_path / "bad.img"
    image.write_bytes(b"\0" * 512)
    monkeypatch.setattr(deps, "os_key", lambda: "windows")

    def failing_read(fd: int, size: int) -> bytes:
        raise OSError(err, os.strerror(err))

    monkeypatch.setattr(doctor.os, "read", failing_read)
    result = doctor.check_source(str(image))
    assert not result["readable"] and expected in result["fix"]


def test_is_admin_posix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(deps, "os_key", lambda: "linux")
    monkeypatch.setattr(doctor.os, "geteuid", lambda: 0, raising=False)
    assert doctor.is_admin() is True
    monkeypatch.setattr(doctor.os, "geteuid", lambda: 1000, raising=False)
    assert doctor.is_admin() is False
    status = doctor.privilege_status()
    assert status["admin"] is False and "sudo" in status["note"]


def test_is_admin_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    import ctypes
    monkeypatch.setattr(deps, "os_key", lambda: "windows")
    shell32 = types.SimpleNamespace(IsUserAnAdmin=lambda: 1)
    monkeypatch.setattr(ctypes, "windll", types.SimpleNamespace(shell32=shell32), raising=False)
    assert doctor.is_admin() is True
    assert "can be opened" in doctor.privilege_status()["note"]
    monkeypatch.delattr(ctypes, "windll")
    assert doctor.is_admin() is False


def test_macfuse_status(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setattr(deps, "os_key", lambda: "linux")
    assert doctor.macfuse_status() is None
    monkeypatch.setattr(deps, "os_key", lambda: "macos")
    bundle = tmp_path / "macfuse.fs"
    monkeypatch.setattr(doctor, "MACFUSE_PATH", str(bundle))
    assert doctor.macfuse_status()["found"] is False
    (bundle / "Contents").mkdir(parents=True)
    assert doctor.macfuse_status() == {"found": True, "path": str(bundle), "version": None,
                                       "install": doctor.MACFUSE_HINT}
    with open(bundle / "Contents" / "Info.plist", "wb") as handle:
        plistlib.dump({"CFBundleShortVersionString": "9.9.9"}, handle)
    assert doctor.macfuse_status()["version"] == "9.9.9"


@pytest.mark.skipif(sys.platform.startswith("win"), reason="uses a POSIX shell script as a fake tool")
def test_tool_version_reads_first_line_from_stderr(tmp_path) -> None:
    fake = tmp_path / "readpst"
    fake.write_text("#!/bin/sh\necho '' >&2\necho 'ReadPST / LibPST v9.9' >&2\n")
    fake.chmod(0o755)
    assert doctor.tool_version(str(fake), "readpst") == ("ReadPST / LibPST v9.9", None)


def test_tool_version_handles_unknown_and_unstartable_tools(tmp_path) -> None:
    assert doctor.tool_version("/bin/true", "not-in-table") == (None, None)
    version, problem = doctor.tool_version(str(tmp_path / "missing-binary"), "tesseract")
    assert version is None and problem.startswith("found but cannot run")


def _fake_run(returncode: int, stdout: bytes) -> Callable[..., subprocess.CompletedProcess]:
    return lambda *a, **k: subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout)


def test_tool_version_returns_none_for_silent_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor.subprocess, "run", _fake_run(0, b"\n  \n"))
    assert doctor.tool_version("/opt/bin/tesseract", "tesseract") == (None, None)


def test_tool_version_ignores_error_text_on_nonzero_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(deps, "os_key", lambda: "linux")
    monkeypatch.setattr(deps, "which", lambda tool: "/opt/bin/" + tool)
    monkeypatch.setattr(doctor.subprocess, "run", _fake_run(1, b"Unknown option -V\n"))
    tool = doctor.check_tool("readpst")
    assert tool["usable"] and tool["version"] is None and tool["problem"] is None
    report = {"os": {"system": "Linux", "release": "x", "machine": "x"}, "python": {
        "version": "3.12", "executable": "python3", "ok": True, "xml_ok": True},
        "privileges": {"note": "n"}, "macfuse": None, "vision": {"available": False, "note": "n"},
        "tools": [tool], "intents": [], "source": None}
    assert "[ok]      readpst  /opt/bin/readpst" in doctor.format_report(report)


def test_ldmtool_is_never_asked_for_a_version(monkeypatch: pytest.MonkeyPatch) -> None:
    assert "ldmtool" not in doctor.VERSION_ARGS
    monkeypatch.setattr(doctor.subprocess, "run", _fake_run(1, b"option parsing failed\n"))
    assert doctor.tool_version("/opt/bin/ldmtool", "ldmtool") == (None, None)


def test_tool_version_marks_a_hang_as_not_responding(monkeypatch: pytest.MonkeyPatch) -> None:
    def hang(cmd, **kwargs):  # type: ignore[no-untyped-def]
        raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))

    monkeypatch.setattr(deps, "os_key", lambda: "linux")
    monkeypatch.setattr(deps, "which", lambda tool: "/opt/bin/" + tool)
    monkeypatch.setattr(doctor.subprocess, "run", hang)
    tool = doctor.check_tool("readpst")
    assert tool["found"] and not tool["usable"] and "not responding" in tool["problem"]
    assert doctor.tesseract_languages("/opt/bin/tesseract") is None


def test_tesseract_languages_parses_list(monkeypatch: pytest.MonkeyPatch) -> None:
    listing = b'List of available languages in "/usr/share/tessdata/" (3):\neng\nosd\npor\n'
    monkeypatch.setattr(doctor.subprocess, "run", _fake_run(0, listing))
    assert doctor.tesseract_languages("/opt/bin/tesseract") == ["eng", "osd", "por"]
    monkeypatch.setattr(doctor.subprocess, "run", _fake_run(1, b"error\n"))
    assert doctor.tesseract_languages("/opt/bin/tesseract") is None


def test_check_tool_asks_tesseract_for_languages(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(deps, "which", lambda tool: "/opt/bin/" + tool)
    monkeypatch.setattr(doctor.subprocess, "run", _fake_run(0, b"tesseract 5.0\n"))
    assert "languages" in doctor.check_tool("tesseract")
    assert "languages" not in doctor.check_tool("tesseract", versions=False)


@pytest.mark.parametrize("path", ["/usr/bin/swiftc", "/usr/bin/cc"])
def test_xcode_tool_usable(monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    assert doctor.xcode_tool_usable(None) is False
    monkeypatch.setattr(deps, "os_key", lambda: "linux")
    assert doctor.xcode_tool_usable(path) is True
    monkeypatch.setattr(deps, "os_key", lambda: "macos")
    assert doctor.xcode_tool_usable("/opt/swift/bin/swiftc") is True
    monkeypatch.setattr(doctor.subprocess, "run",
                        lambda *a, **k: subprocess.CompletedProcess(args=[], returncode=2))
    assert doctor.xcode_tool_usable(path) is False
    monkeypatch.setattr(doctor.subprocess, "run",
                        lambda *a, **k: subprocess.CompletedProcess(args=[], returncode=0))
    assert doctor.xcode_tool_usable(path) is True

    def boom(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise OSError("xcode-select missing")

    monkeypatch.setattr(doctor.subprocess, "run", boom)
    assert doctor.xcode_tool_usable(path) is False


def test_check_tool_drops_unusable_swiftc_shim(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(deps, "os_key", lambda: "macos")
    monkeypatch.setattr(deps, "which", lambda tool: "/usr/bin/swiftc")
    monkeypatch.setattr(doctor, "xcode_tool_usable", lambda path: False)
    assert doctor.check_tool("swiftc")["found"] is False


def test_cli_runs_isolated_with_help() -> None:
    proc = subprocess.run([sys.executable, "-I", SCRIPT, "--help"], capture_output=True, text=True,
                          timeout=60, check=False)
    assert proc.returncode == 0 and "example:" in proc.stdout and "exit codes:" in proc.stdout


def test_cli_runs_isolated_json() -> None:
    proc = subprocess.run([sys.executable, "-I", SCRIPT, "--json", "--no-versions", "--for", "probe"],
                          capture_output=True, text=True, timeout=60, check=False)
    assert proc.returncode == 0
    assert json.loads(proc.stdout)["intents"][0]["ok"] is True


def test_main_exits_1_for_unreadable_source(fake_env: Callable[..., None],
                                            capsys: pytest.CaptureFixture, tmp_path) -> None:
    fake_env("linux")
    assert doctor.main(["--for", "probe", "--source", str(tmp_path / "absent.img")]) == 1
    assert "source not readable" in capsys.readouterr().err
    empty = tmp_path / "empty.img"
    empty.write_bytes(b"")
    assert doctor.main(["--json", "--for", "probe", "--source", str(empty)]) == 1
    assert json.loads(capsys.readouterr().out)["source"]["readable"] is False


@pytest.mark.parametrize("value", ["", "  "])
def test_main_rejects_empty_source(fake_env: Callable[..., None], capsys: pytest.CaptureFixture,
                                   value: str) -> None:
    fake_env("linux")
    with pytest.raises(SystemExit) as exc:
        doctor.main(["--for", "probe", "--source", value])
    assert exc.value.code == 2 and "--source is empty" in capsys.readouterr().err


@pytest.mark.parametrize("field, value, reason", [("ok", False, "Python too old"),
                                                  ("xml_ok", False, "XML parser broken")])
def test_main_strict_fails_on_python_problems(fake_env: Callable[..., None], capsys: pytest.CaptureFixture,
                                              monkeypatch: pytest.MonkeyPatch, field: str, value: bool,
                                              reason: str) -> None:
    fake_env("linux")
    status = {"version": "3.8.0", "executable": "python3", "ok": True, "xml_ok": True, "xml_error": "x"}
    status[field] = value
    monkeypatch.setattr(doctor, "python_status", lambda: dict(status))
    monkeypatch.setattr(doctor, "find_fallback", lambda: None)
    assert doctor.main(["--for", "probe"]) == 0
    assert doctor.main(["--for", "probe", "--strict"]) == 1
    err = capsys.readouterr().err
    assert reason in err
    monkeypatch.setattr(doctor, "find_fallback", lambda: "/opt/py/bin/python3")
    assert doctor.main(["--for", "probe"]) == doctor.EXIT_USE_FALLBACK
    assert doctor.main(["--for", "probe", "--strict"]) == doctor.EXIT_USE_FALLBACK
    captured = capsys.readouterr()
    assert "use: /opt/py/bin/python3 -I" in captured.out and "use: /opt/py/bin/python3 -I" in captured.err


def test_main_fallback_does_not_hide_an_unreadable_source(fake_env: Callable[..., None],
                                                          monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    fake_env("linux")
    status = {"version": "3.14.0", "executable": "python3", "ok": True, "xml_ok": False, "xml_error": "x"}
    monkeypatch.setattr(doctor, "python_status", lambda: dict(status))
    monkeypatch.setattr(doctor, "find_fallback", lambda: "/usr/bin/python3")
    assert doctor.main(["--source", str(tmp_path / "missing.img")]) == 1


def test_find_fallback_probes_candidates_in_order(fake_env: Callable[..., None]) -> None:
    fake_env("linux")
    calls = []

    def run(cmd):  # type: ignore[no-untyped-def]
        calls.append(cmd)
        code = 0 if cmd[0] == "/b/python3" else 1
        return subprocess.CompletedProcess(cmd, code, b""), None

    assert doctor.find_fallback(["/a/python3", "/b/python3", "/c/python3"], run) == "/b/python3"
    assert [c[0] for c in calls] == ["/a/python3", "/b/python3"] and calls[0][1:3] == ["-I", "-c"]
    assert doctor.find_fallback(["/a/python3"], lambda cmd: (None, "hang")) is None


def test_find_fallback_skips_macos_shim_without_clt(fake_env: Callable[..., None],
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    fake_env("macos")
    monkeypatch.setattr(doctor, "xcode_tool_usable", lambda path: not path.startswith("/usr/bin/"))
    ok = lambda cmd: (subprocess.CompletedProcess(cmd, 0, b""), None)  # noqa: E731
    assert doctor.find_fallback(["/usr/bin/python3"], ok) is None
    assert doctor.find_fallback(["/usr/bin/python3", "/opt/homebrew/bin/python3.12"], ok) \
        == "/opt/homebrew/bin/python3.12"


def test_interpreter_candidates_skip_this_python(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    other = tmp_path / "python3.11"
    other.write_text("")
    monkeypatch.setattr(doctor.shutil, "which",
                        lambda name: sys.executable if name == "python3" else str(other))
    monkeypatch.setattr(doctor, "FALLBACK_PATHS", (str(other), str(tmp_path / "absent")))
    assert doctor.interpreter_candidates() == [str(other)]


def test_fallback_advice_without_fallback() -> None:
    assert "install Python 3.9+" in doctor.fallback_advice(None)


def test_cli_rejects_unknown_intent() -> None:
    proc = subprocess.run([sys.executable, "-I", SCRIPT, "--for", "bogus"], capture_output=True, text=True,
                          timeout=60, check=False)
    assert proc.returncode == 2 and "invalid choice" in proc.stderr


def test_python_status_reports_broken_xml_parser(fake_env: Callable[..., None],
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    fake_env("linux")
    assert doctor.python_status()["xml_ok"] is True
    monkeypatch.setitem(sys.modules, "xml.parsers.expat", None)
    monkeypatch.setattr(doctor, "find_fallback", lambda: None)
    status = doctor.python_status()
    assert status["xml_ok"] is False and status["xml_error"]
    assert "XML parser broken" in doctor.format_report(doctor.collect([]))


def test_macfuse_version_survives_missing_plistlib(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setattr(deps, "os_key", lambda: "macos")
    bundle = tmp_path / "macfuse.fs"
    (bundle / "Contents").mkdir(parents=True)
    with open(bundle / "Contents" / "Info.plist", "wb") as handle:
        plistlib.dump({"CFBundleShortVersionString": "9.9.9"}, handle)
    monkeypatch.setattr(doctor, "MACFUSE_PATH", str(bundle))
    monkeypatch.setitem(sys.modules, "plistlib", None)
    assert doctor.macfuse_status() == {"found": True, "path": str(bundle), "version": None,
                                       "install": doctor.MACFUSE_HINT}


@pytest.mark.parametrize("content", [b"garbage", b'<?xml version="1.0"?><plist><array/></plist>',
                                     b'<?xml version="1.0"?><plist><dict><key>a</key>'])
def test_macfuse_status_ignores_malformed_plist(monkeypatch: pytest.MonkeyPatch, tmp_path,
                                                content: bytes) -> None:
    monkeypatch.setattr(deps, "os_key", lambda: "macos")
    bundle = tmp_path / "macfuse.fs"
    (bundle / "Contents").mkdir(parents=True)
    (bundle / "Contents" / "Info.plist").write_bytes(content)
    monkeypatch.setattr(doctor, "MACFUSE_PATH", str(bundle))
    status = doctor.macfuse_status()
    assert status["found"] is True and status["version"] is None


def test_source_kind_windows_device_and_fstat_failure(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    image = tmp_path / "disk.img"
    image.write_bytes(b"\0" * 512)
    fd = os.open(str(image), os.O_RDONLY)
    try:
        assert doctor._source_kind(fd, "\\\\.\\PhysicalDrive2") == "device"
        assert doctor._source_kind(fd, str(image)) == "file"

        def broken_fstat(handle: int):  # type: ignore[no-untyped-def]
            raise OSError(errno.EINVAL, "Invalid argument")

        # os.fstat is global (pytest capture uses it too), so patch only inside a context
        with monkeypatch.context() as patched:
            patched.setattr(doctor.os, "fstat", broken_fstat)
            assert doctor._source_kind(fd, str(image)) is None
            result = doctor.check_source(str(image))
    finally:
        os.close(fd)
    assert result["readable"] and result["kind"] is None


def test_check_source_windows_device_path_skips_type_check(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(deps, "os_key", lambda: "windows")
    result = doctor.check_source("\\\\.\\PhysicalDrive99")
    assert not result["readable"] and "errno" in result["error"]
    assert "Get-Disk" in result["fix"] or "administrator" in result["fix"]  # ENOENT or, on Windows, EACCES
