"""`rotated_files_present` says the real reason when a folder's rotated files are all too small to compress.

The 64-byte floor and the words for it live in `clockbot.drivers.hostfiles` (`TINY_BYTES`, `all_tiny_reason`); the test
builds its expected sentence from `TINY_BYTES`, so there is no second copy of the number here.
"""
from __future__ import annotations

import pytest

from clockbot.drivers.hostfiles import TINY_BYTES
from clockbot.readings import mounts
from tests.opsapi.test_compress_docker import ready
from tests.opsapi.test_p2_core_kit import make, named, settle_jobs  # noqa: F401


@pytest.fixture(autouse=True)
def _no_view_left_behind():
    yield
    mounts.activate(None)


TINY_WORDS = f"the rotated files in web's folder are all under {TINY_BYTES} bytes: compressing them would free no space"


async def test_a_folder_with_only_a_10_byte_rotated_file_is_not_met_and_says_why(make, tmp_path):
    rig, folder = await ready(make, tmp_path)
    (folder / "app.log.1").write_text("x" * 10, encoding="utf-8")
    res = await rig.check("squeeze")
    rot = named(res, "rotated_files_present")
    assert rot["state"] == "not_met"
    assert rot["detail"] == TINY_WORDS, rot["detail"]
    assert res["would_run"] is False


async def test_a_10_byte_and_a_100_byte_rotated_file_together_are_met(make, tmp_path):
    rig, folder = await ready(make, tmp_path)
    (folder / "app.log.1").write_text("x" * 10, encoding="utf-8")
    (folder / "app.log.2").write_text("y" * 100, encoding="utf-8")
    res = await rig.check("squeeze")
    rot = named(res, "rotated_files_present")
    assert rot["state"] == "met"
    assert rot["detail"] == "1 rotated file(s) to compress in web's folder", rot["detail"]
    assert res["would_run"] is True, res["checks"]


async def test_a_folder_with_no_rotated_file_at_all_keeps_its_own_words(make, tmp_path):
    rig, folder = await ready(make, tmp_path)
    (folder / "app.log.1").unlink()
    res = await rig.check("squeeze")
    rot = named(res, "rotated_files_present")
    assert rot["state"] == "not_met"
    assert rot["detail"] == "no rotated file to compress in web's folder", rot["detail"]


NO_FILE_WORDS = "no rotated file to compress in web's folder"


async def test_a_tiny_file_beside_a_bigger_one_with_a_leftover_tmp_keeps_the_old_words(make, tmp_path):
    rig, folder = await ready(make, tmp_path)
    (folder / "app.log.1").write_text("x" * 10, encoding="utf-8")
    (folder / "app.log.2").write_text("y" * 100, encoding="utf-8")
    (folder / "app.log.2.gz.tmp").write_text("z", encoding="utf-8")   # the 100 B file is not counted: a copy is in the way
    res = await rig.check("squeeze")
    rot = named(res, "rotated_files_present")
    assert rot["state"] == "not_met"
    assert rot["detail"] == NO_FILE_WORDS, rot["detail"]              # not every rotated file is tiny: no size reason


async def test_a_tiny_file_beside_a_rotated_name_that_is_a_folder_keeps_the_old_words(make, tmp_path):
    rig, folder = await ready(make, tmp_path)
    (folder / "app.log.1").write_text("x" * 10, encoding="utf-8")
    (folder / "archive.1").mkdir()                                    # matches the rotation pattern, is not a regular file
    res = await rig.check("squeeze")
    rot = named(res, "rotated_files_present")
    assert rot["state"] == "not_met"
    assert rot["detail"] == NO_FILE_WORDS, rot["detail"]


async def test_a_tiny_rotated_file_beside_a_big_live_log_still_says_why(make, tmp_path):
    rig, folder = await ready(make, tmp_path)
    (folder / "app.log.1").write_text("x" * 10, encoding="utf-8")
    (folder / "app.log").write_text("l" * 200, encoding="utf-8")      # the live log is not a rotated file: it does not count
    res = await rig.check("squeeze")
    rot = named(res, "rotated_files_present")
    assert rot["state"] == "not_met"
    assert rot["detail"] == TINY_WORDS, rot["detail"]


async def test_the_built_in_table_pre_check_says_why_when_every_rotated_file_is_tiny(tmp_path):
    from types import SimpleNamespace

    from clockbot.opsapi import preconditions

    folder = tmp_path / "blue"
    folder.mkdir()
    (folder / "app.log.1").write_text("x" * 10, encoding="utf-8")
    tel = SimpleNamespace(s=SimpleNamespace(log_root=tmp_path), disk=lambda: {"used_ratio": 0.9})
    checks, _ = await preconditions.compress_logs(tel, None, {"service": "shop-blue"})
    rot = next(c for c in checks if c.name == "rotated_files_present")
    assert rot.state == "not_met"
    assert rot.detail == TINY_WORDS.replace("web's", "shop-blue's"), rot.detail
