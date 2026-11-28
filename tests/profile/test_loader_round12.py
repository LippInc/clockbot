"""Loader round 12 (L56): a drive-letter disk path is collapsed like a POSIX one (repeated `/` and `.` parts), so
`C:/a//b` and `C:/a/b` are one disk and one reading."""
from __future__ import annotations

import pytest

from clockbot.profile import load
from clockbot.profile.schema import norm_disk_path
from tests.profile.test_loader_round5 import cl
from tests.profile.test_loader_round9 import at
from tests.profile.test_loader_unit import GOOD, named, plus, refused, write

DRIVE = [("C:/a//b", "C:/a/b"), ("C:/./a/b", "C:/a/b"), ("C:/a/b/", "C:/a/b"), ("C:///a/./b//", "C:/a/b"), ("C://a", "C:/a"),
         ("c:/a//b", "c:/a/b"), ("C:/", "C:/"), ("C://", "C:/"), ("C:/./", "C:/"), ("D:/data/./x", "D:/data/x")]


@pytest.mark.parametrize("spelling,normal", DRIVE)
def test_norm_disk_path_collapses_a_drive_letter_path(spelling, normal):
    assert norm_disk_path(spelling) == normal


BACKSLASH = [("C:\\a\\b", "C:/a/b"), ("C:\\a\\\\b", "C:/a/b"), ("C:\\a\\.\\b", "C:/a/b"), ("D:\\", "D:/"), ("C:\\", "C:/"),
             ("C:/a\\b/", "C:/a/b"), ("C:\\a\\b\\", "C:/a/b")]


@pytest.mark.parametrize("spelling,normal", BACKSLASH)
def test_a_backslash_drive_path_has_the_slash_spelling_as_its_normal_form(spelling, normal):
    assert norm_disk_path(spelling) == normal


@pytest.mark.parametrize("path", ["/a\\b", "/a/b\\"])
def test_a_posix_path_keeps_a_backslash_as_a_name_character(path):
    assert norm_disk_path(path) == path


@pytest.mark.parametrize("spelling,normal", DRIVE)
def test_a_disks_entry_with_a_drive_letter_is_stored_in_its_normal_form(tmp_path, spelling, normal):
    text = GOOD + f"alerts:\n  sources: [{{id: builtin, kind: builtin, disks: ['{spelling}']}}]\n"
    assert load(write(tmp_path, text)).alerts.sources[0].disks[0].path == normal


def test_two_drive_spellings_of_one_disk_are_a_duplicate(tmp_path):
    text = GOOD + "alerts:\n  sources: [{id: builtin, kind: builtin, disks: ['C:/a/b', 'C:/a//b']}]\n"
    named(refused(tmp_path, text), "alerts.sources.0.disks.1", "twice")


NOT_NORMAL = [("disk.C:/./a.used_ratio", "disk.C:/a.used_ratio"), ("disk.C:/a//b.used_ratio", "disk.C:/a/b.used_ratio"),
              ("disk.C:/a/b/.used_ratio", "disk.C:/a/b.used_ratio"), ("disk.C://.used_ratio", "disk.C:/.used_ratio")]


@pytest.mark.parametrize("where", ["impact", "when", "already", "confirm"])
@pytest.mark.parametrize("name,normal", NOT_NORMAL)
def test_a_drive_disk_reading_that_is_not_normal_is_refused_naming_the_normal_form(tmp_path, where, name, normal):
    text, path = at(where, name)
    named(refused(tmp_path, text), path, name, f"`{normal}`", "normal form")


@pytest.mark.parametrize("where", ["impact", "when", "already", "confirm"])
@pytest.mark.parametrize("name", ["disk.C:/.used_ratio", "disk.C:/a/b.used_ratio", "disk.d:/data.used_ratio"])
def test_a_normal_drive_disk_reading_loads(tmp_path, where, name):
    text, _ = at(where, name)
    assert load(write(tmp_path, text))


def test_a_drive_reading_name_matches_the_collapsed_disk_entry(tmp_path):
    text = GOOD + ("impact:\n  - {reading: 'disk.C:/a/b.used_ratio', op: '<', value: 0.9}\n"
                   "alerts:\n  sources: [{id: builtin, kind: builtin, disks: ['C:/a//b/']}]\n")
    p = load(write(tmp_path, text))
    assert p.impact[0].reading == "disk." + p.alerts.sources[0].disks[0].path + ".used_ratio"


@pytest.mark.parametrize("name", ["disk.C:/a/../b.used_ratio"])
def test_a_drive_reading_with_dot_dot_is_still_refused(tmp_path, name):
    text, path = at("impact", name)
    named(refused(tmp_path, text), path, "`..`")


def test_a_drive_folder_is_stored_in_its_normal_form(tmp_path):
    assert load(write(tmp_path, cl("'C:/logs//app/'"))).actions["c"].folder == "C:/logs/app"


@pytest.mark.parametrize("spelling,normal", BACKSLASH)
def test_a_disks_entry_with_backslashes_is_stored_with_slashes(tmp_path, spelling, normal):
    text = GOOD + f"alerts:\n  sources: [{{id: builtin, kind: builtin, disks: ['{spelling}']}}]\n"
    assert load(write(tmp_path, text)).alerts.sources[0].disks[0].path == normal


BACKSLASH_READINGS = [("disk.C:\\x.used_ratio", "disk.C:/x.used_ratio"), ("disk.C:\\a\\b.used_ratio", "disk.C:/a/b.used_ratio"),
                      ("disk.C:/x//.used_ratio", "disk.C:/x.used_ratio"), ("disk.C:\\x\\.used_ratio", "disk.C:/x.used_ratio")]


@pytest.mark.parametrize("where", ["impact", "when"])
@pytest.mark.parametrize("name,normal", BACKSLASH_READINGS)
def test_a_backslash_drive_reading_name_is_refused_naming_the_slash_spelling(tmp_path, where, name, normal):
    text, path = at(where, name)
    named(refused(tmp_path, text), path, f"`{normal}`", "normal form")


@pytest.mark.parametrize("entry", ["C:/x", "C:\\x", "C:/x//", "d:/a/./b", "/var/log", "//var//log/"])
def test_a_reading_name_accepts_exactly_what_a_disks_entry_accepts(tmp_path, entry):
    normal = norm_disk_path(entry)
    text = GOOD + (f"impact:\n  - {{reading: 'disk.{normal}.used_ratio', op: '<', value: 0.9}}\n"
                   f"alerts:\n  sources: [{{id: builtin, kind: builtin, disks: ['{entry}']}}]\n")
    p = load(write(tmp_path, text))
    assert p.impact[0].reading == "disk." + p.alerts.sources[0].disks[0].path + ".used_ratio"
