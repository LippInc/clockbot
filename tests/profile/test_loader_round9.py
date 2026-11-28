"""Loader round 9: the P8 path nobody tested, and disk names in their one normal form."""
from __future__ import annotations

import pytest

from clockbot.profile import load
from tests.profile.test_loader_round7 import builtin_file
from tests.profile.test_loader_unit import GOOD, named, plus, refused, write


# ---- R1: a runbook entry that is bad AND names an undeclared action reports both ------------------------------------------------------
def test_a_bad_entry_that_also_names_an_undeclared_action_reports_both_reasons(tmp_path):
    reasons = refused(tmp_path, plus("runbooks:", "  A: [{action: nope, on: both}]"))
    named(reasons, "runbooks.A.0", "runbook A:", "`on`", "firing", "resolved")
    named(reasons, "runbooks.A.0", "runbook A:", "`nope`", "not a declared action")
    assert len(reasons) == 2


# ---- R2: a disk reading name must be in its normal form ---------------------------------------------------------------------------------
NOT_NORMAL = [("disk./var/log/.used_ratio", "disk./var/log.used_ratio"), ("disk.//var//log.used_ratio", "disk./var/log.used_ratio"),
              ("disk./var/./log.used_ratio", "disk./var/log.used_ratio"), ("disk./var/log//.used_ratio", "disk./var/log.used_ratio"),
              ("disk.///.used_ratio", "disk./.used_ratio"), ("disk./a/./b/.used_ratio", "disk./a/b.used_ratio")]


def at(where: str, name: str) -> tuple[str, str]:
    """(file text, reason path) with the reading named in `where`."""
    if where == "impact":
        return GOOD + f"impact:\n  - {{reading: '{name}', op: '<', value: 0.9}}\n", "impact.0.reading"
    if where == "when":
        return plus(f"  m: {{verb: set_switch, targets: [web], argv: [/usr/bin/true], when: [{{reading: '{name}', op: '<', value: 0.9}}]}}"), \
            "actions.m.when.0.reading"
    extra = {"already": "already: {reading: '%s', op: '<', value: 0.9}", "confirm": "confirm: {reading: '%s', op: '<', value: 0.9, within_s: 5}"}[where] % name
    return plus("  m: {verb: set_switch, targets: [web], argv: [/usr/bin/true], when: [{reading: db.up, op: '==', value: 0}], " + extra + "}"), \
        f"actions.m.{where}.reading"


@pytest.mark.parametrize("where", ["impact", "when", "already", "confirm"])
@pytest.mark.parametrize("name,normal", NOT_NORMAL)
def test_a_disk_reading_name_that_is_not_normal_is_refused_naming_the_normal_form(tmp_path, where, name, normal):
    text, path = at(where, name)
    named(refused(tmp_path, text), path, name, f"`{normal}`", "normal form")


@pytest.mark.parametrize("where", ["impact", "when", "already", "confirm"])
@pytest.mark.parametrize("name", ["disk./var/log.used_ratio", "disk./.used_ratio", "disk./a/b/c.used_ratio", "disk./srv/a.b/x.used_ratio"])
def test_a_normal_disk_reading_name_loads(tmp_path, where, name):
    text, _ = at(where, name)
    assert load(write(tmp_path, text))


def test_a_normal_name_matches_the_collapsed_disk_entry(tmp_path):
    text = GOOD + "impact:\n  - {reading: 'disk./var/log.used_ratio', op: '<', value: 0.9}\nalerts:\n  sources: [{id: builtin, kind: builtin, disks: ['/var//log/']}]\n"
    p = load(write(tmp_path, text))
    assert p.alerts.sources[0].disks[0].path == "/var/log" and p.impact[0].reading == "disk." + p.alerts.sources[0].disks[0].path + ".used_ratio"


# ---- R2: a `disks` entry is collapsed to its normal form, and the duplicate that makes is refused (the choice: collapse, as for a trailing slash) -----
@pytest.mark.parametrize("entry,stored", [("/var//log", "/var/log"), ("/var/./log", "/var/log"), ("//var///log//", "/var/log"),
                                          ("/a/./b/", "/a/b"), ("/", "/"), ("//", "/"), ("/./", "/")])
def test_a_disks_entry_is_stored_in_its_normal_form(tmp_path, entry, stored):
    assert load(write(tmp_path, builtin_file(f", disks: ['{entry}']"))).alerts.sources[0].disks[0].path == stored


@pytest.mark.parametrize("disks", ["['/var//log', '/var/log']", "['/var/log', '/var/./log']", "['/var/log/', '/var//log//']"])
def test_two_spellings_of_one_disk_are_a_duplicate(tmp_path, disks):
    named(refused(tmp_path, builtin_file(f", disks: {disks}")), "alerts.sources.0.disks.1", "`/var/log`", "twice")


def test_a_dot_dot_entry_is_still_refused_not_collapsed(tmp_path):
    named(refused(tmp_path, builtin_file(", disks: ['/var/../x']")), "alerts.sources.0.disks.0.path", "`..`")
