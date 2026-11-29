"""Fix run 1, M1: in the container install a reloaded file gets the same folder check as the start.

The start loads the container's mount view even when the file has no disk or compress line; `/v1/reload` then runs the
start's check on the new file and answers 422 naming the compose line, keeping the old file in force. The host install
(no view) reloads as before.
"""
from __future__ import annotations

import posixpath

import pytest

from clockbot.readings import mounts
from tests.opsapi.test_p2_core_kit import make, profile_text  # noqa: F401
from tests.readings.test_mounts import SAMPLE

TOKEN = {"X-Approval-Token": "approve-test-token"}
ACTIONS = '  restart_web: {verb: restart, targets: [web], mode: watch, budget: 2/h}\n'
IMPACT = "impact:\n  - {reading: 'disk.%s.used_ratio', op: '<', value: 0.9}\n"


def view():
    return mounts.ContainerView(mounts.parse_mountinfo(SAMPLE), own=("/data",), realpath=posixpath.normpath,
                                access=lambda p, w: True)


@pytest.fixture(autouse=True)
def _no_view_left_behind():
    yield
    mounts.activate(None)


def with_disk(path):
    return profile_text(ACTIONS) + IMPACT % path


async def test_a_reloaded_disk_line_the_container_cannot_see_is_refused_422_naming_the_compose_line(make):
    rig = make(profile_text(ACTIONS))               # started with no disk line at all
    mounts.activate(view())                         # what the container start now always does
    before = rig.app.state.profile.sha256
    rig.path.write_text(with_disk("/var/log"), encoding="utf-8", newline="\n")
    r = await rig.client.post("/v1/reload", headers=TOKEN)
    assert r.status_code == 422 and r.json()["reason"] == "profile_invalid", r.text
    msg = r.json()["reasons"][0]["message"]
    assert "/var/log" in msg and "source: /var/log, target: /var/log, read_only: true" in msg
    assert rig.app.state.profile.sha256 == before          # the old file is still in force


async def test_a_reloaded_disk_line_on_a_mounted_folder_loads(make):
    rig = make(profile_text(ACTIONS))
    mounts.activate(view())
    rig.path.write_text(with_disk("/srv/app/logs"), encoding="utf-8", newline="\n")
    r = await rig.client.post("/v1/reload", headers=TOKEN)
    assert r.status_code == 200, r.text


async def test_a_reloaded_compress_folder_on_a_read_only_mount_is_refused_naming_writable(make):
    rig = make(profile_text(ACTIONS))
    mounts.activate(view())
    squeeze = '  squeeze: {verb: compress_logs, targets: [web], folder: /srv/app/logs, ratio: 0.8, mode: watch}\n'
    rig.path.write_text(profile_text(ACTIONS + squeeze), encoding="utf-8", newline="\n")
    r = await rig.client.post("/v1/reload", headers=TOKEN)
    assert r.status_code == 422 and "writable" in r.json()["reasons"][0]["message"]


async def test_the_host_install_reloads_as_before(make):
    rig = make(profile_text(ACTIONS))
    assert mounts.active() is None
    rig.path.write_text(with_disk("/var/log"), encoding="utf-8", newline="\n")
    assert (await rig.client.post("/v1/reload", headers=TOKEN)).status_code == 200
