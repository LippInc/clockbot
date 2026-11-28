"""Loader round 8: a disk reading name with `..`, and the reserved service id `app` (from the P5-2 lane's notes)."""
from __future__ import annotations

import pytest

from clockbot.profile import load
from tests.profile.test_loader_unit import GOOD, named, plus, refused, write

BAD_NAMES = ["disk./var/../x.used_ratio", "disk./var/log/../../etc.used_ratio", r"disk./a\..\x.used_ratio", "disk./..used_ratio.used_ratio"]


def impact_file(name: str) -> str:
    return GOOD + f"impact:\n  - {{reading: '{name}', op: '<', value: 0.9}}\n"


@pytest.mark.parametrize("name", BAD_NAMES[:3])
def test_a_disk_reading_with_a_dot_dot_part_is_refused_naming_the_reading_and_the_limit(tmp_path, name):
    r = named(refused(tmp_path, impact_file(name)), "impact.0.reading", "impact:", name, "`..`", "absolute")
    assert "not a reading" not in r.message or "disk" in r.message


@pytest.mark.parametrize("where", ["when", "already", "confirm"])
def test_the_same_refusal_in_when_already_and_confirm(tmp_path, where):
    name = "disk./var/../x.used_ratio"
    if where == "when":
        body = f"when: [{{reading: '{name}', op: '<', value: 0.9}}]"
        path = "actions.m.when.0.reading"
    else:
        extra = f"{where}: {{reading: '{name}', op: '<', value: 0.9" + (", within_s: 5}" if where == "confirm" else "}")
        body = f"when: [{{reading: db.up, op: '==', value: 0}}], {extra}"
        path = f"actions.m.{where}.reading"
    text = plus(f"  m: {{verb: set_switch, targets: [web], argv: [/usr/bin/true], {body}}}")
    named(refused(tmp_path, text), path, "m:", name, "`..`")


@pytest.mark.parametrize("name", ["disk./var/log.used_ratio", "disk./.used_ratio", "disk./srv/a..b/x.used_ratio", "disk./srv/.hidden.used_ratio"])
def test_a_disk_reading_without_a_dot_dot_part_still_loads(tmp_path, name):
    assert load(write(tmp_path, impact_file(name))).impact[0].reading == name


# ---- `app` is the app-wide group's name -----------------------------------------------------------------------------------------------
def test_a_service_called_app_is_refused_with_the_reserved_id_and_the_way_out(tmp_path):
    text = "version: 1\napp: {name: a}\nservices:\n  app: {platform: {kind: docker, project: n, service: app}}\n"
    named(refused(tmp_path, text), "services.app", "`app`", "reserved", "CustomerCheckFailing", "rename the service", line=4)


@pytest.mark.parametrize("sid", ["apps", "App", "app-web", "my-app", "app2", "web"])
def test_other_service_ids_near_app_load(tmp_path, sid):
    text = f"version: 1\napp: {{name: a}}\nservices:\n  {sid}: {{platform: {{kind: docker, project: n, service: x}}}}\n"
    assert list(load(write(tmp_path, text)).services) == [sid]


def test_a_reserved_service_id_does_not_hide_other_reasons(tmp_path):
    text = ("version: 1\napp: {name: a}\nservices:\n  app: {platform: {kind: docker, project: n, service: app}}\n"
            "  web: {platform: {kind: docker, project: n, service: web}, depends_on: [ghost]}\n")
    reasons = refused(tmp_path, text)
    named(reasons, "services.app", "reserved")
    named(reasons, "services.web.depends_on.0", "ghost")
