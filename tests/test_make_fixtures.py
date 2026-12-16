"""Tests for evals/make_fixtures.py: the eval disk images are readable end to end by the skill."""
from __future__ import annotations

import importlib.util
import os
import shutil

import disk_probe
import mail_tool
import ntfs_tool
import pytest
from lwds import tsv

FIXTURES = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "evals", "make_fixtures.py")
WLM = "/Users/alice/AppData/Local/Microsoft/Windows Live Mail/ACME Mail (pop.example.com)"


def _load():
    spec = importlib.util.spec_from_file_location("make_fixtures", FIXTURES)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


@pytest.fixture(scope="module")
def images(tmp_path_factory):
    """Paths of both eval images (the basic one needs pdftoppm for its scanned pages)."""
    if not shutil.which("pdftoppm"):
        pytest.skip("pdftoppm not installed")
    out = tmp_path_factory.mktemp("fixtures")
    assert _load().main([str(out)]) == 0
    return out / "basic-ntfs-disk.img", out / "dynamic-ldm-disk.img"


def _inventory(source, volume, out):
    assert ntfs_tool.main(["inventory", "--source", str(source), "--volume", volume, "--out", str(out)]) == 0
    with open(out, encoding="utf-8") as fh:
        return list(tsv.read_rows(fh))


def test_basic_image_is_an_mbr_disk_with_wlm_store_and_deleted_mail(images, tmp_path, capsys):
    basic, _ = images
    assert disk_probe.main([str(basic)]) == 0
    assert "--volume p1" in capsys.readouterr().out
    rows = _inventory(basic, "p1", tmp_path / "inv.tsv")
    mails = [r for r in rows if r[-1].startswith(WLM) and r[-1].endswith(".eml")]
    assert len(mails) == 11
    assert [r[-1].split("/")[-2] for r in mails if r[0] == "del"] == ["Deleted Items"]


def test_ldm_image_has_spanned_ntfs_volume_with_outlook_express_mail(images, tmp_path, capsys):
    _, ldm = images
    assert disk_probe.main([str(ldm)]) == 0
    report = capsys.readouterr().out
    assert "ldm:Volume1" in report and "backup boot sector OK" in report and "fs=fat32" in report
    rows = _inventory(ldm, "ldm:Volume1", tmp_path / "inv.tsv")
    assert sum(r[-1].endswith(".dbx") for r in rows) == 3
    assert mail_tool.main(["find", "--inventory", str(tmp_path / "inv.tsv"), "--out", str(tmp_path / "s.tsv")]) == 0
    assert "Outlook Express" in (tmp_path / "s.tsv").read_text(encoding="utf-8")


def test_builds_are_reproducible(images, tmp_path):
    basic, ldm = images
    assert _load().main([str(tmp_path), "--only", "ldm"]) == 0
    assert (tmp_path / "dynamic-ldm-disk.img").read_bytes() == ldm.read_bytes()
    assert basic.stat().st_size > 0
