"""Tests for ntfs_tool.py (inventory, dump-mft, extract, cat) on a synthetic NTFS image."""
from __future__ import annotations

import hashlib
import os
import struct
import subprocess
import sys

import builders_ntfs as b
import ntfs_tool
import pytest
from lwds import ntfs, tsv

TOOL = os.path.join(os.path.dirname(os.path.abspath(ntfs_tool.__file__)), "ntfs_tool.py")
try:
    import lwds.volume  # noqa: F401
    HAVE_VOLUME = True
except ImportError:  # volume module not present yet: open images directly
    HAVE_VOLUME = False


@pytest.fixture(autouse=True)
def _volume_seam(monkeypatch):
    if not HAVE_VOLUME:
        monkeypatch.setattr(ntfs_tool, "_open_volume", lambda source, sel: b.ImageVolume(source))


@pytest.fixture(scope="module")
def image(tmp_path_factory):
    """(image path, builder, refs, contents) of the standard synthetic volume."""
    vol, refs, content = b.sample_volume()
    path = tmp_path_factory.mktemp("img") / "volume.img"
    path.write_bytes(vol.image)
    return str(path), vol, refs, content


def _src(path: str) -> list:
    return ["--source", path, "--volume", "whole"]


def _manifest(outdir) -> dict:
    with open(os.path.join(outdir, "manifest.tsv"), encoding="utf-8") as fh:
        return {row[3]: row for row in tsv.read_rows(fh)}


# ------------------------------------------------------------------ help / usage

@pytest.mark.parametrize("sub", [[], ["inventory"], ["dump-mft"], ["extract"], ["cat"]])
def test_help_works_isolated(sub) -> None:
    done = subprocess.run([sys.executable, "-I", TOOL, *sub, "--help"], check=False,
                          capture_output=True, text=True)
    assert done.returncode == 0
    assert "example" in done.stdout


def test_inventory_needs_exactly_one_source(image) -> None:
    with pytest.raises(SystemExit) as exc:
        ntfs_tool.main(["inventory"])
    assert exc.value.code == 2
    with pytest.raises(SystemExit):
        ntfs_tool.main(["inventory", "--source", image[0], "--mft-dump", image[0]])


def test_extract_targets_are_exclusive(image, tmp_path) -> None:
    with pytest.raises(SystemExit) as exc:
        ntfs_tool.main(["extract", *_src(image[0]), "--ref", "5", "--path", "/x",
                        "--outdir", str(tmp_path)])
    assert exc.value.code == 2


# ------------------------------------------------------------------ inventory / dump

def test_inventory_to_file_and_counts(image, tmp_path, capsys) -> None:
    out = tmp_path / "inv.tsv"
    assert ntfs_tool.main(["inventory", *_src(image[0]), "--out", str(out)]) == 0
    with open(out, encoding="utf-8") as fh:
        rows = list(tsv.read_rows(fh))
    paths = {r[6] for r in rows}
    assert "/Users/alice/Documents/Résumé ação.pdf" in paths
    err = capsys.readouterr().err
    assert "13 live, 8 deleted, 6 dirs, 15 files" in err


def test_inventory_stdout_and_mft_dump_round_trip(image, tmp_path, capsys) -> None:
    path, vol, _refs, _content = image
    assert ntfs_tool.main(["inventory", *_src(path)]) == 0
    from_volume = capsys.readouterr().out
    dump = tmp_path / "mft.bin"
    assert ntfs_tool.main(["dump-mft", *_src(path), "--out", str(dump)]) == 0
    assert dump.read_bytes() == vol.mft_bytes()
    assert ntfs_tool.main(["inventory", "--mft-dump", str(dump)]) == 0
    assert capsys.readouterr().out == from_volume
    assert from_volume.startswith("#state\tkind\tsize\tmtime_utc\tctime_utc\tref\tpath\n")


def test_dump_mft_refuses_to_overwrite_source(image) -> None:
    assert ntfs_tool.main(["dump-mft", *_src(image[0]), "--out", image[0]]) == 2


def test_runtime_errors_exit_1(tmp_path, capsys) -> None:
    junk = tmp_path / "junk.img"
    junk.write_bytes(bytes(1 << 20))
    assert ntfs_tool.main(["inventory", "--source", str(junk), "--volume", "whole"]) == 1
    assert "error" in capsys.readouterr().err


@pytest.mark.skipif(not HAVE_VOLUME, reason="lwds.volume not available")
def test_bad_volume_selector_is_usage_error(image) -> None:
    assert ntfs_tool.main(["inventory", "--source", image[0], "--volume", "bogus:1"]) == 2


@pytest.mark.skipif(not HAVE_VOLUME, reason="lwds.volume not available")
def test_inventory_runs_isolated(image, tmp_path) -> None:
    out = tmp_path / "inv.tsv"
    done = subprocess.run([sys.executable, "-I", TOOL, "inventory", *_src(image[0]), "--out",
                           str(out)], check=False, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert "/Users/alice/big.pst" in out.read_text(encoding="utf-8")


# ------------------------------------------------------------------ extract

def test_extract_by_ref_keeps_mtime_and_hashes(image, tmp_path) -> None:
    path, _vol, refs, content = image
    outdir = tmp_path / "out"
    assert ntfs_tool.main(["extract", *_src(path), "--ref", str(refs["comp"]),
                           "--outdir", str(outdir)]) == 0
    dest = outdir / "Users" / "alice" / "comp.bin"
    assert dest.read_bytes() == content["comp"]
    assert dest.stat().st_mtime == b.MTIME.timestamp()
    row = _manifest(outdir)["/Users/alice/comp.bin"]
    assert row[0] == hashlib.sha256(content["comp"]).hexdigest()
    assert row[1:3] == [str(len(content["comp"])), "2010-03-04 05:06:07"]
    assert not list(outdir.rglob("*.part"))


def test_extract_directory_by_case_insensitive_path_and_resume(image, tmp_path, capsys) -> None:
    path, _vol, _refs, content = image
    outdir = tmp_path / "out"
    args = ["extract", *_src(path), "--path", "/users/ALICE/documents", "--outdir", str(outdir)]
    assert ntfs_tool.main(args) == 0
    docs = outdir / "Users" / "alice" / "Documents"
    assert (docs / "tiny.txt").read_bytes() == content["tiny"]
    assert (docs / "Résumé ação.pdf").read_bytes() == content["multi"]
    assert not (docs / "TINY~1.TXT").exists()
    capsys.readouterr()
    (docs / "frag.bin").write_bytes(b"truncated")  # damaged copy must be redone
    os.remove(outdir / "manifest.tsv")
    assert ntfs_tool.main(args) == 0
    assert "1 copied, 2 skipped" in capsys.readouterr().err
    assert (docs / "frag.bin").read_bytes() == content["frag"]
    assert len(_manifest(outdir)) == 3


def test_extract_list_with_inventory_rows_paths_and_refs(image, tmp_path, capsys) -> None:
    path, _vol, refs, content = image
    wanted = tmp_path / "wanted.txt"
    inv_row = tsv.format_row(["del", "f", 20, "", "", refs["deleted"],
                              "/Users/alice/Documents/old.doc"])
    wanted.write_text("#comment\n\n" + inv_row + f"{refs['tiny']}\n"
                      "/Users/alice/Trash/lost.txt\n/$Orphan/60/orphan.txt\n"
                      "/Users/alice/sparse.bin\tother\n/does/not/exist\n", encoding="utf-8")
    outdir = tmp_path / "out"
    assert ntfs_tool.main(["extract", *_src(path), "--list", str(wanted),
                           "--outdir", str(outdir)]) == 1
    err = capsys.readouterr().err
    assert "not found: /does/not/exist" in err and "deleted record" in err
    assert (outdir / "Users/alice/Documents/old.doc").read_bytes() == content["deleted"]
    assert (outdir / "Users/alice/Trash/lost.txt").read_bytes() == b"lost"
    assert (outdir / "$Orphan/60/orphan.txt").read_bytes() == b"o"
    assert (outdir / "Users/alice/sparse.bin").read_bytes() == content["sparse"]
    assert (outdir / "Users/alice/Documents/tiny.txt").exists()


def test_extract_encrypted_fails_cleanly(image, tmp_path, capsys) -> None:
    path, _vol, refs, _content = image
    outdir = tmp_path / "out"
    assert ntfs_tool.main(["extract", *_src(path), "--ref", str(refs["enc"]),
                           "--outdir", str(outdir), "--manifest", str(tmp_path / "m.tsv")]) == 1
    assert "EFS encrypted" in capsys.readouterr().err
    assert not (outdir / "Users/alice/secret.efs").exists()
    assert not list(outdir.rglob("*.part"))


def test_extract_unreadable_record_counts_as_failure(image, tmp_path, capsys) -> None:
    assert ntfs_tool.main(["extract", *_src(image[0]), "--ref", "62",
                           "--outdir", str(tmp_path)]) == 1


def test_safe_relpath(monkeypatch) -> None:
    assert ntfs_tool.safe_relpath("/a/../b/./c\0d") == os.path.join("a", "__", "b", "_", "c_d")
    assert ntfs_tool.safe_relpath("/") == "_"
    monkeypatch.setattr(ntfs_tool.os, "name", "nt")
    assert ntfs_tool.safe_relpath("/x/Posix:name /tail. ") == os.path.join("x", "Posix_name",
                                                                         "tail")
    assert ntfs_tool.safe_relpath("/a/../b/./c") == os.path.join("a", "__", "b", "_", "c")
    assert ntfs_tool.safe_relpath("/dev/CON/nul.txt/com1 .log/console") == os.path.join(
        "dev", "_CON", "_nul.txt", "_com1 .log", "console")


def test_identity_of_a_device_without_st_rdev(monkeypatch: pytest.MonkeyPatch) -> None:
    """Windows stat results have no st_rdev: NUL gets no identity instead of crashing."""
    import stat as stat_mod

    class WindowsStat:
        st_mode, st_dev, st_ino = stat_mod.S_IFCHR | 0o666, 0, 0

    real_stat = os.stat
    monkeypatch.setattr(ntfs_tool.os, "stat", lambda target, *a, **k: WindowsStat()
                        if target in ("nul", "NUL", "CON") else real_stat(target, *a, **k))
    assert ntfs_tool._identity("nul") is None
    monkeypatch.setattr(ntfs_tool.os, "name", "nt")
    monkeypatch.setattr(ntfs_tool, "_SAFE_CHAR_DEVICES", ("nul",))  # os.devnull on Windows
    ntfs_tool.check_output("NUL", set(), "--out")  # the null device, any case: allowed
    with pytest.raises(ntfs_tool.OutputError, match="is a device"):
        ntfs_tool.check_output("CON", set(), "--out")


def test_copy_one_refuses_escape(image, tmp_path, monkeypatch) -> None:
    path, _vol, refs, _content = image
    monkeypatch.setattr(ntfs_tool, "safe_relpath", lambda vpath: "../escape.txt")
    reader = ntfs.NtfsReader(b.ImageVolume(path))
    with open(os.devnull, "w") as sink, pytest.raises(ntfs.NtfsError):
        ntfs_tool.copy_one(reader, reader.file_info(refs["tiny"]), "/x", str(tmp_path / "o"),
                           ntfs_tool.CopyState({}), sink)


# ------------------------------------------------------------------ cat

def test_cat_by_path_and_ref(image, capsysbinary) -> None:
    path, _vol, refs, content = image
    assert ntfs_tool.main(["cat", *_src(path), "--path", "/Users/alice/big.pst"]) == 0
    assert capsysbinary.readouterr().out == content["ext"]
    assert ntfs_tool.main(["cat", *_src(path), "--ref", str(refs["deleted"])]) == 0
    captured = capsysbinary.readouterr()
    assert captured.out == content["deleted"] and b"deleted record" in captured.err


def test_cat_errors(image, capsysbinary) -> None:
    path, _vol, refs, _content = image
    assert ntfs_tool.main(["cat", *_src(path), "--path", "/Users"]) == 1
    assert ntfs_tool.main(["cat", *_src(path), "--path", "/missing.txt"]) == 1
    assert ntfs_tool.main(["cat", *_src(path), "--ref", str(refs["enc"])]) == 1
    assert b"not supported" in capsysbinary.readouterr().err


def test_progress_prints_when_due(capsys) -> None:
    progress = ntfs_tool.Progress("inventory", 200, every=0)
    progress(100)
    assert "100/200 records (50%)" in capsys.readouterr().err


def test_same_path_live_and_deleted_get_distinct_files(tmp_path, capsys) -> None:
    vol = b.SynthNtfs()
    live = vol.add_file("report.txt", b"current version")
    gone = vol.add_file("report.txt", b"older draft that was deleted", deleted=True)
    vol.build()
    img = tmp_path / "v.img"
    img.write_bytes(vol.image)
    inv = tmp_path / "inv.tsv"
    assert ntfs_tool.main(["inventory", *_src(str(img)), "--out", str(inv)]) == 0
    outdir = tmp_path / "out"
    args = ["extract", *_src(str(img)), "--list", str(inv), "--outdir", str(outdir)]
    assert ntfs_tool.main(args) == 0
    assert (outdir / "report.txt").read_bytes() == b"current version"
    assert (outdir / f"report.ref{gone}.txt").read_bytes() == b"older draft that was deleted"
    assert live != gone
    capsys.readouterr()
    assert ntfs_tool.main(args) == 0  # rerun: both recognised, nothing overwritten
    assert "0 copied" in capsys.readouterr().err
    assert (outdir / "report.txt").read_bytes() == b"current version"
    wanted = tmp_path / "gone.txt"
    wanted.write_text(f"{gone}\n", encoding="utf-8")
    assert ntfs_tool.main(["extract", *_src(str(img)), "--list", str(wanted),
                           "--outdir", str(outdir)]) == 0
    assert (outdir / "report.txt").read_bytes() == b"current version"


def test_parse_list_handles_rows_without_ref(tmp_path) -> None:
    lst = tmp_path / "l.tsv"
    lst.write_text("ok\tf\t3\t\t\t\t/Users/alice/a.txt\n", encoding="utf-8")
    items = ntfs_tool.parse_list(str(lst))
    assert [(i.ref, i.path) for i in items] == [(None, "/Users/alice/a.txt")]


def test_bad_item_does_not_stop_the_batch(image, tmp_path, capsys) -> None:
    path, _vol, refs, content = image
    wanted = tmp_path / "w.txt"
    wanted.write_text(f"62\n{refs['tiny']}\n", encoding="utf-8")
    outdir = tmp_path / "out"
    assert ntfs_tool.main(["extract", *_src(path), "--list", str(wanted),
                           "--outdir", str(outdir)]) == 1
    assert "not found: 62" in capsys.readouterr().err
    assert (outdir / "Users/alice/Documents/tiny.txt").read_bytes() == content["tiny"]


# ------------------------------------------------------------------ evidence protection

def _snapshot(path: str) -> bytes:
    with open(path, "rb") as fh:
        return fh.read()


@pytest.fixture
def scratch_image(tmp_path):
    """A private copy of the synthetic image (tests here try to damage it)."""
    vol, refs, content = b.sample_volume()
    path = tmp_path / "evidence.img"
    path.write_bytes(vol.image)
    return str(path), vol, refs, content


def test_outputs_onto_the_source_are_refused(scratch_image, tmp_path, capsys) -> None:
    path, vol, refs, _content = scratch_image
    link = tmp_path / "alias.tsv"
    os.symlink(path, link)
    attempts = [
        ["inventory", *_src(path), "--out", path],
        ["inventory", *_src(path), "--out", str(link)],
        ["inventory", "--mft-dump", path, "--out", path],
        ["extract", *_src(path), "--ref", str(refs["tiny"]), "--outdir", str(tmp_path / "o"),
         "--manifest", path],
        ["dump-mft", *_src(path), "--out", str(link)],
    ]
    for argv in attempts:
        assert ntfs_tool.main(argv) == 2, argv
        assert "evidence source" in capsys.readouterr().err
    assert _snapshot(path) == bytes(vol.image)
    assert not (tmp_path / "o").exists()


def test_stdout_redirected_onto_the_source_is_refused(scratch_image) -> None:
    path, vol, _refs, _content = scratch_image
    with open(path, "ab") as sink:  # append mode: the shell would not have truncated it
        done = subprocess.run([sys.executable, "-I", TOOL, "inventory", *_src(path)],
                              stdout=sink, stderr=subprocess.PIPE, text=True, check=False)
    assert done.returncode == 2 and "evidence source" in done.stderr
    assert _snapshot(path) == bytes(vol.image)


def test_device_outputs_are_refused(monkeypatch) -> None:
    import stat as stat_mod
    real_stat = os.stat
    fake = {"/dev/fakedisk": stat_mod.S_IFBLK, "/dev/rfakedisk": stat_mod.S_IFCHR}

    def fake_stat(target, *args, **kwargs):
        if target in fake:
            return os.stat_result((fake[target] | 0o600, 1, 1, 1, 0, 0, 0, 0, 0, 0))
        return real_stat(target, *args, **kwargs)

    monkeypatch.setattr(ntfs_tool.os, "stat", fake_stat)
    for target in ["/dev/fakedisk", "/dev/rfakedisk", "\\\\.\\PhysicalDrive2"]:
        with pytest.raises(ntfs_tool.OutputError, match="is a device"):
            ntfs_tool.check_output(target, set(), "--out")
    ntfs_tool.check_output(os.devnull, set(), "--out")  # allowed
    ntfs_tool.check_output("/no/such/file.tsv", set(), "--out")


def test_copy_one_never_writes_onto_the_source(image, tmp_path) -> None:
    path, _vol, refs, _content = image
    outdir = tmp_path / "o"
    dest = outdir / "Users" / "alice" / "Documents" / "tiny.txt"
    dest.parent.mkdir(parents=True)
    victim = tmp_path / "victim.img"
    victim.write_bytes(b"evidence bytes")
    os.symlink(victim, dest)
    reader = ntfs.NtfsReader(b.ImageVolume(path))
    state = ntfs_tool.CopyState({}, protected={ntfs_tool._identity(str(victim))})
    with open(os.devnull, "w") as sink, pytest.raises(ntfs.NtfsError, match="evidence"):
        ntfs_tool.copy_one(reader, reader.file_info(refs["tiny"]),
                           "/Users/alice/Documents/tiny.txt", str(outdir), state, sink)
    assert victim.read_bytes() == b"evidence bytes"


# ------------------------------------------------------------------ damaged sources

def test_inventory_survives_an_unreadable_mft_spot(scratch_image, tmp_path, monkeypatch,
                                                   capsys) -> None:
    path, vol, refs, _content = scratch_image
    bad = vol.record_offset(refs["tiny"]) + 600
    monkeypatch.setattr(ntfs_tool, "_open_volume",
                        lambda source, sel: b.FlakyVolume(vol.image, [(bad, bad + 400)]))
    out = tmp_path / "inv.tsv"
    assert ntfs_tool.main(["inventory", *_src(path), "--out", str(out)]) == 1
    err = capsys.readouterr().err
    assert "1 unreadable" in err and f"records {refs['tiny']}" in err
    with open(out, encoding="utf-8") as fh:
        rows = {int(r[5]): r for r in tsv.read_rows(fh)}
    assert len(rows) == 20 and refs["tiny"] not in rows and refs["multi"] in rows
    assert not list(tmp_path.glob("*.part"))
    dump = tmp_path / "mft.bin"
    assert ntfs_tool.main(["dump-mft", *_src(path), "--out", str(dump)]) == 1
    assert dump.stat().st_size == len(vol.mft_bytes())


def test_failed_inventory_leaves_no_partial_output(image, tmp_path, monkeypatch) -> None:
    def broken(records, out, **_kw):
        out.write("#state\n")
        raise ntfs.NtfsError("disk vanished")

    monkeypatch.setattr(ntfs_tool.ntfs, "write_inventory", broken)
    out = tmp_path / "inv.tsv"
    assert ntfs_tool.main(["inventory", *_src(image[0]), "--out", str(out)]) == 1
    assert not out.exists() and not list(tmp_path.glob("*.part"))


def test_inventory_stdout_is_utf8_whatever_the_console(image, monkeypatch, capsys) -> None:
    import io
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="ascii"))
    assert ntfs_tool.main(["inventory", *_src(image[0])]) == 0
    text = raw.getvalue().decode("utf-8")
    assert "/Users/alice/Documents/Résumé ação.pdf" in text and len(text.splitlines()) == 22


def test_extract_directory_keeps_going_past_a_bad_child(scratch_image, tmp_path, capsys) -> None:
    path, vol, refs, content = scratch_image
    image = bytearray(_snapshot(path))
    off = vol.record_offset(refs["frag"])
    image[off:off + 4] = b"BAAD"
    bad = tmp_path / "bad.img"
    bad.write_bytes(bytes(image))
    outdir = tmp_path / "out"
    assert ntfs_tool.main(["extract", *_src(str(bad)), "--path", "/Users/alice",
                           "--outdir", str(outdir)]) == 1
    err = capsys.readouterr().err
    assert "failed: /Users/alice/Documents/frag.bin: record" in err
    assert "7 copied" in err and "2 failed" in err  # frag.bin and the EFS file
    assert (outdir / "Users/alice/Documents/tiny.txt").read_bytes() == content["tiny"]
    assert (outdir / "Users/alice/big.pst").read_bytes() == content["ext"]


def test_extract_ignores_index_entries_of_other_files(scratch_image, tmp_path, capsys) -> None:
    path, vol, refs, _content = scratch_image
    image = bytearray(_snapshot(path))
    src, dst = vol.record_offset(refs["sparse"]), vol.record_offset(refs["frag"])
    image[dst:dst + vol.rs] = image[src:src + vol.rs]  # record reused by a file elsewhere
    bad = tmp_path / "reused.img"
    bad.write_bytes(bytes(image))
    outdir = tmp_path / "out"
    assert ntfs_tool.main(["extract", *_src(str(bad)), "--path", "/Users/alice/Documents",
                           "--outdir", str(outdir)]) == 0
    err = capsys.readouterr().err
    assert "stale index entry" in err and "1 stale index entries ignored" in err
    rows = _manifest(outdir)
    assert sorted(rows) == ["/Users/alice/Documents/Résumé ação.pdf",
                            "/Users/alice/Documents/tiny.txt"]
    assert not (outdir / "Users/alice/Documents/sparse.bin").exists()


def _edit_indx(image: bytearray, lcn: int, cs: int, edit) -> None:
    off = lcn * cs
    block = b.unprotect(bytearray(image[off:off + 4096]))
    edit(block)
    image[off:off + 4096] = b.protect(block, 0x28)


def test_malformed_index_entry_fails_one_item_not_the_batch(scratch_image, tmp_path,
                                                            capsys) -> None:
    path, vol, refs, content = scratch_image
    reader = ntfs.NtfsReader(b.ImageVolume(path))
    lcn = reader.file_info(refs["docs"]).pieces(0xA0, "$I30")[0].runs[0][0]
    tail = 4096 - 0x18

    def entry_at_tail(block: bytearray) -> None:
        first, _used = struct.unpack_from("<II", block, 0x18)
        pos = 0x18 + first
        while not struct.unpack_from("<I", block, pos + 12)[0] & 2:
            pos += struct.unpack_from("<H", block, pos + 8)[0]
        struct.pack_into("<QHHI", block, pos, 0, tail - pos, 0, 0)  # end entry -> filler
        struct.pack_into("<QHHI", block, tail, refs["tiny"] | 1 << 48, 0x18, 0x50, 0)
        struct.pack_into("<I", block, 0x1C, tail + 0x18 - 0x18)

    image = bytearray(_snapshot(path))
    _edit_indx(image, lcn, vol.cs, entry_at_tail)
    bad = tmp_path / "indx.img"
    bad.write_bytes(bytes(image))
    wanted = tmp_path / "w.txt"
    wanted.write_text("/Users/alice/Documents\n/Users/alice/sparse.bin\n", encoding="utf-8")
    outdir = tmp_path / "out"
    code = ntfs_tool.main(["extract", *_src(str(bad)), "--list", str(wanted),
                           "--outdir", str(outdir)])
    err = capsys.readouterr().err
    assert code in (0, 1) and "Traceback" not in err
    assert (outdir / "Users/alice/sparse.bin").read_bytes() == content["sparse"]


# ------------------------------------------------------------------ destinations

def _volume_with(tmp_path, build) -> str:
    vol = b.SynthNtfs()
    build(vol)
    vol.build()
    img = tmp_path / "v.img"
    img.write_bytes(vol.image)
    return str(img)


def test_names_differing_only_in_case_get_their_own_files(tmp_path, capsys) -> None:
    refs = {}

    def build(vol: b.SynthNtfs) -> None:
        folder = vol.add_dir("d")
        refs["live"] = vol.add_file("a.txt", b"live content", folder)
        refs["gone"] = vol.add_file("A.TXT", b"deleted one!", folder, deleted=True)

    img = _volume_with(tmp_path, build)
    wanted = tmp_path / "w.txt"
    wanted.write_text(f"{refs['live']}\n{refs['gone']}\n", encoding="utf-8")
    outdir = tmp_path / "out"
    args = ["extract", *_src(img), "--list", str(wanted), "--outdir", str(outdir)]
    assert ntfs_tool.main(args) == 0
    assert "2 copied, 0 skipped" in capsys.readouterr().err
    assert (outdir / "d" / "a.txt").read_bytes() == b"live content"
    assert (outdir / "d" / f"A.ref{refs['gone']}.TXT").read_bytes() == b"deleted one!"
    rows = _manifest(outdir)
    assert rows["/d/A.TXT"][0] == hashlib.sha256(b"deleted one!").hexdigest()
    assert rows["/d/a.txt"][0] == hashlib.sha256(b"live content").hexdigest()
    os.remove(outdir / "manifest.tsv")  # resume without a manifest: nothing is overwritten
    assert ntfs_tool.main(args) == 0
    assert "0 copied, 2 skipped" in capsys.readouterr().err
    assert (outdir / "d" / "a.txt").read_bytes() == b"live content"


def test_host_alias_detects_case_only_twins(tmp_path) -> None:
    (tmp_path / "Report.txt").write_bytes(b"x")
    state = ntfs_tool.CopyState({})
    assert not ntfs_tool._host_alias(str(tmp_path / "Report.txt"), state)
    assert not ntfs_tool._host_alias(str(tmp_path / "missing.txt"), state)
    if os.path.exists(tmp_path / "REPORT.TXT"):  # case-insensitive host (macOS, Windows)
        assert ntfs_tool._host_alias(str(tmp_path / "REPORT.TXT"), state)


def test_every_record_with_a_scanned_path_is_returned(tmp_path, capsys) -> None:
    refs = {}

    def build(vol: b.SynthNtfs) -> None:
        folder = vol.add_dir("d")
        refs["one"] = vol.add_file("x.txt", b"first draft", folder, deleted=True)
        refs["two"] = vol.add_file("x.txt", b"second draft", folder, deleted=True)

    img = _volume_with(tmp_path, build)
    reader = ntfs.NtfsReader(b.ImageVolume(img))
    found, missing = ntfs_tool.resolve(reader, [ntfs_tool.Item(None, "/d/x.txt")])
    assert found == [(refs["one"], "/d/x.txt"), (refs["two"], "/d/x.txt")] and missing == []
    assert "2 records match" in capsys.readouterr().err
    outdir = tmp_path / "out"
    assert ntfs_tool.main(["extract", *_src(img), "--path", "/d/x.txt",
                           "--outdir", str(outdir)]) == 0
    assert (outdir / "d" / "x.txt").read_bytes() == b"first draft"
    assert (outdir / "d" / f"x.ref{refs['two']}.txt").read_bytes() == b"second draft"
    capsys.readouterr()
    assert ntfs_tool.main(["cat", *_src(img), "--path", "/d/x.txt"]) == 0
    assert f"other records with this path: {refs['two']}" in capsys.readouterr().err


def test_verify_redoes_a_same_size_damaged_copy(image, tmp_path, capsys) -> None:
    path, _vol, refs, content = image
    outdir = tmp_path / "out"
    args = ["extract", *_src(path), "--ref", str(refs["frag"]), "--outdir", str(outdir)]
    assert ntfs_tool.main(args) == 0
    dest = outdir / "Users/alice/Documents/frag.bin"
    stamp = dest.stat().st_mtime
    dest.write_bytes(bytes(len(content["frag"])))  # same size, wrong bytes
    os.utime(dest, (stamp, stamp))
    capsys.readouterr()
    assert ntfs_tool.main(args) == 0
    assert "0 copied, 1 skipped (already present: same size and mtime)" in capsys.readouterr().err
    assert ntfs_tool.main(args + ["--verify"]) == 0
    err = capsys.readouterr().err
    assert "redo:" in err and "1 copied, 0 skipped" in err
    assert dest.read_bytes() == content["frag"]
    assert ntfs_tool.main(args + ["--verify"]) == 0
    assert "0 copied, 1 skipped (already present: same size, mtime and sha256)" in \
        capsys.readouterr().err


def test_extract_reports_progress_per_file(image, tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(ntfs_tool, "PROGRESS_EVERY", 2)
    assert ntfs_tool.main(["extract", *_src(image[0]), "--path", "/Users/alice/Documents",
                           "--outdir", str(tmp_path / "o")]) == 0
    assert "extract: 2 files processed" in capsys.readouterr().err


@pytest.mark.parametrize("value", ["1000", "-512", "x", "131072"])
def test_record_size_must_be_a_power_of_two(value: str, tmp_path) -> None:
    with pytest.raises(SystemExit) as exc:
        ntfs_tool.main(["inventory", "--mft-dump", str(tmp_path / "d.bin"), "--record-size", value])
    assert exc.value.code == 2


def test_list_rules_are_in_help() -> None:
    text = ntfs_tool.build_parser()._subparsers._group_actions[0].choices["extract"].format_help()
    assert "digits only" in text and "every live file below it" in text
    inv = ntfs_tool.build_parser()._subparsers._group_actions[0].choices["inventory"].format_help()
    assert "hard links" in inv


# ------------------------------------------------------------------ fuzzing

def test_fuzzed_images_only_raise_ntfs_errors(capsys) -> None:
    """Random byte flips in MFT records and INDX blocks: resolve, expand and iter_data must
    finish quickly and raise nothing but NtfsError."""
    import random

    vol, refs, _content = b.sample_volume()
    base = ntfs.NtfsReader(b.BytesVolume(vol.image))
    regions = [(vol.record_offset(r), vol.rs) for r in range(vol.next_ref)]
    for key in ("alice", "docs"):
        lcn = base.file_info(refs[key]).pieces(0xA0, "$I30")[0].runs[0][0]
        regions.append((lcn * vol.cs, 4096))
    items = [ntfs_tool.Item(None, p) for p in ("/Users/alice/Documents/tiny.txt",
                                                "/Users/alice/big.pst", "/Users/alice/Trash/lost.txt")]
    items.append(ntfs_tool.Item(refs["alice"], "/Users/alice"))
    rng = random.Random(4321)
    for _round in range(1500):
        image = bytearray(vol.image)
        for _ in range(rng.randint(1, 40)):
            start, length = rng.choice(regions)
            image[start + rng.randrange(length)] = rng.randrange(256)
        with b.time_limit(10):
            try:
                reader = ntfs.NtfsReader(b.BytesVolume(bytes(image)))
                found, _missing = ntfs_tool.resolve(reader, items)
                for ref, vpath in found:
                    for info, _path in ntfs_tool.expand(reader, ref, vpath, lambda *a: None):
                        budget = 4 << 20  # a damaged size may be a legal huge sparse file
                        try:
                            for chunk in reader.iter_data(info, chunk_size=1 << 16):
                                budget -= len(chunk)
                                if budget <= 0:
                                    break
                        except ntfs.NtfsError:
                            pass
            except ntfs.NtfsError:
                pass
        capsys.readouterr()


def test_out_to_dev_null_or_dash_writes_in_place(image, tmp_path, monkeypatch, capsys) -> None:
    import stat as stat_mod
    path = image[0]
    assert ntfs_tool.main(["inventory", *_src(path), "--out", os.devnull]) == 0
    assert ntfs_tool.main(["dump-mft", *_src(path), "--out", os.devnull]) == 0
    assert stat_mod.S_ISCHR(os.stat(os.devnull).st_mode)
    assert not os.path.exists(os.devnull + ".part")
    monkeypatch.chdir(tmp_path)
    capsys.readouterr()
    assert ntfs_tool.main(["inventory", *_src(path), "--out", "-"]) == 0
    assert capsys.readouterr().out.startswith("#state\tkind")
    assert not (tmp_path / "-").exists()
