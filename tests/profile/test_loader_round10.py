"""Loader round 10 (X1): a compress_logs folder is stored in the disk normal form, like `disks` and disk reading names."""
from __future__ import annotations

import pytest

from clockbot.profile import load
from tests.profile.test_loader_round5 import cl
from tests.profile.test_loader_unit import GOOD, named, plus, refused, write

SPELLINGS = ["/var/log/app/", "//var///log/app", "/var/./log/app", "/var/log//app//", "/./var/log/app/./"]


@pytest.mark.parametrize("spelling", SPELLINGS)
def test_a_folder_string_is_stored_in_its_normal_form(tmp_path, spelling):
    a = load(write(tmp_path, cl(f"'{spelling}'"))).actions["c"]
    assert a.folder == "/var/log/app" and a.folder_for("web") == "/var/log/app" and a.folder_for("db") == "/var/log/app"


@pytest.mark.parametrize("spelling", SPELLINGS)
def test_every_value_of_a_folder_map_is_stored_in_its_normal_form(tmp_path, spelling):
    a = load(write(tmp_path, cl(f"{{web: '{spelling}', db: '/data//logs/'}}"))).actions["c"]
    assert dict(a.folder) == {"web": "/var/log/app", "db": "/data/logs"} and a.folder_for("db") == "/data/logs"


def test_the_root_folder_keeps_its_slash(tmp_path):
    assert load(write(tmp_path, cl("'//'"))).actions["c"].folder == "/"


@pytest.mark.parametrize("folder", ["'/var/../x/'", "{web: '/var/log', db: '/var/./../x'}"])
def test_a_dot_dot_folder_is_still_refused(tmp_path, folder):
    named(refused(tmp_path, cl(folder)), "actions.c.folder", "`..`")


def test_a_folder_next_to_a_disk_reading_line_matches_it(tmp_path):
    text = plus("  c: {verb: compress_logs, targets: [web], folder: '/var/log/app/', ratio: 0.8}",
                "impact:", "  - {reading: 'disk./var/log/app.used_ratio', op: '<', value: 0.9}")
    p = load(write(tmp_path, text))
    assert "disk." + p.actions["c"].folder_for("web") + ".used_ratio" == p.impact[0].reading


def test_a_folder_and_a_disks_entry_naming_one_disk_end_up_equal(tmp_path):
    text = plus("  c: {verb: compress_logs, targets: [web], folder: '/var/log//app/', ratio: 0.8}",
                "alerts:", "  sources: [{id: builtin, kind: builtin, disks: ['/var/./log/app/']}]")
    p = load(write(tmp_path, text))
    assert p.actions["c"].folder_for("web") == p.alerts.sources[0].disks[0].path == "/var/log/app"


def test_a_dumped_profile_with_a_folder_validates_again(tmp_path):
    from clockbot.profile import Profile
    p = load(write(tmp_path, cl("{web: '/var/log//w/', db: '/d/'}")))
    assert Profile.model_validate(p.model_dump()) == p
