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
    in_force = rig.app.state.registry
    reader = in_force.env.reader
    before = rig.app.state.profile.sha256
    rig.path.write_text(with_disk("/var/log"), encoding="utf-8", newline="\n")
    r = await rig.client.post("/v1/reload", headers=TOKEN)
    assert r.status_code == 422 and r.json()["reason"] == "profile_invalid", r.text
    msg = r.json()["reasons"][0]["message"]
    assert "/var/log" in msg and "source: /var/log, target: /var/log, read_only: true" in msg
    assert rig.app.state.profile.sha256 == before          # the old file is still in force
    assert reader.own.__self__ is in_force and rig.app.state.registry is in_force   # N1: and so are its own readings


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


# ---- fix run 2 -------------------------------------------------------------------------------------------------------
async def test_a_refused_reload_builds_no_registry(make, monkeypatch):
    """N1: the folder check runs before `reg.build`, whose side effects (driver binds, the reader's own readings) must
    not happen for a file that is then refused."""
    from clockbot.opsapi import app as app_mod
    rig = make(profile_text(ACTIONS))
    mounts.activate(view())
    built = []
    real_build = app_mod.reg.build
    monkeypatch.setattr(app_mod.reg, "build", lambda *a, **k: built.append(1) or real_build(*a, **k))
    rig.path.write_text(with_disk("/var/log"), encoding="utf-8", newline="\n")
    assert (await rig.client.post("/v1/reload", headers=TOKEN)).status_code == 422
    assert built == []
    rig.path.write_text(with_disk("/srv/app/logs"), encoding="utf-8", newline="\n")
    assert (await rig.client.post("/v1/reload", headers=TOKEN)).status_code == 200
    assert built == [1]


async def test_a_hung_reload_check_never_parks_its_thread_on_the_default_executor(make, monkeypatch):
    """N2: on a dead mount the folder check hangs; it runs on the readings pool under a deadline, single-flight, so the
    loop's default executor (which resolves host names for the health probes) is never starved."""
    import asyncio
    import concurrent.futures
    import threading

    from clockbot.opsapi import app as app_mod
    from clockbot.opsapi import folders
    rig = make(profile_text(ACTIONS))
    mounts.activate(view())
    loop = asyncio.get_running_loop()
    loop.set_default_executor(concurrent.futures.ThreadPoolExecutor(max_workers=1))
    release = threading.Event()
    monkeypatch.setattr(app_mod, "FOLDER_CHECK_S", 0.2)
    monkeypatch.setattr(folders, "reasons", lambda profile, v: release.wait(5) and [])
    rig.path.write_text(with_disk("/srv/app/logs"), encoding="utf-8", newline="\n")
    try:
        r = await rig.client.post("/v1/reload", headers=TOKEN)
        assert r.status_code == 422 and "did not answer" in r.text
        again = await rig.client.post("/v1/reload", headers=TOKEN)          # single-flight: no second thread
        assert again.status_code == 422 and "still running" in again.text
        await asyncio.wait_for(loop.run_in_executor(None, lambda: 1), 1.0)   # what getaddrinfo needs: still answers
    finally:
        release.set()


# ---- init-host fix 4 (L1): host install folder checks on /v1/reload ---------------------------------------------
def _deny_host_access(monkeypatch, folder, mode_mask):
    import os
    from clockbot.opsapi import folders
    if os.name == "posix" and os.geteuid() != 0:
        os.chmod(folder, 0o555 if (mode_mask & os.W_OK) else 0o000)
        return
    # On Windows (or uid 0 on POSIX), chmod on a directory does not block os.access; monkeypatch os.access in folders.
    target = os.path.normcase(os.path.abspath(str(folder)))
    real = os.access

    def fake(p, mode, *a, **kw):
        if os.path.normcase(os.path.abspath(str(p))) == target and (mode & mode_mask):
            return False
        return real(p, mode, *a, **kw)

    monkeypatch.setattr(getattr(folders, "os", os), "access", fake)


async def test_host_reloaded_unwritable_compress_folder_is_refused_422_naming_dropin(make, monkeypatch):
    import os
    rig = make(profile_text(ACTIONS), env_extra={"CLOCKBOT_HOST_DRIVERS": "1"})
    assert mounts.active() is None
    logdir = rig.path.parent / "applogs"
    logdir.mkdir()
    _deny_host_access(monkeypatch, logdir, os.W_OK)
    try:
        squeeze = f'  squeeze: {{verb: compress_logs, targets: [web], folder: {logdir.as_posix()}, ratio: 0.8, mode: watch}}\n'
        rig.path.write_text(profile_text(ACTIONS + squeeze), encoding="utf-8", newline="\n")
        r = await rig.client.post("/v1/reload", headers=TOKEN)
    finally:
        if os.name == "posix":
            os.chmod(logdir, 0o755)
    assert r.status_code == 422 and r.json()["reason"] == "profile_invalid", r.text
    msg = r.json()["reasons"][0]["message"]
    assert logdir.as_posix() in msg
    assert "sudo systemctl edit clockbot-opsapi" in msg
    assert "[Service]" in msg
    assert f"ReadWritePaths={logdir.as_posix()}" in msg
    assert "sudo systemctl restart clockbot-opsapi" in msg


async def test_host_reloaded_writable_compress_folder_loads(make):
    rig = make(profile_text(ACTIONS), env_extra={"CLOCKBOT_HOST_DRIVERS": "1"})
    logdir = rig.path.parent / "applogs"
    logdir.mkdir()
    squeeze = f'  squeeze: {{verb: compress_logs, targets: [web], folder: {logdir.as_posix()}, ratio: 0.8, mode: watch}}\n'
    rig.path.write_text(profile_text(ACTIONS + squeeze), encoding="utf-8", newline="\n")
    r = await rig.client.post("/v1/reload", headers=TOKEN)
    assert r.status_code == 200, r.text


async def test_host_reloaded_missing_folder_is_refused_422(make):
    rig = make(profile_text(ACTIONS), env_extra={"CLOCKBOT_HOST_DRIVERS": "1"})
    missing = rig.path.parent / "missing-logs"
    squeeze = f'  squeeze: {{verb: compress_logs, targets: [web], folder: {missing.as_posix()}, ratio: 0.8, mode: watch}}\n'
    rig.path.write_text(profile_text(ACTIONS + squeeze), encoding="utf-8", newline="\n")
    r = await rig.client.post("/v1/reload", headers=TOKEN)
    assert r.status_code == 422 and missing.as_posix() in r.json()["reasons"][0]["message"]


async def test_host_reload_with_no_folder_is_unchanged(make):
    rig = make(profile_text(ACTIONS), env_extra={"CLOCKBOT_HOST_DRIVERS": "1"})
    rig.path.write_text(profile_text(ACTIONS), encoding="utf-8", newline="\n")
    r = await rig.client.post("/v1/reload", headers=TOKEN)
    assert r.status_code == 200, r.text


async def test_host_reloaded_disk_path_the_ops_user_cannot_list_loads(make, monkeypatch):
    # statvfs needs the path reachable, not readable: a database's 0700 data folder still reads disk use.
    import os
    rig = make(profile_text(ACTIONS), env_extra={"CLOCKBOT_HOST_DRIVERS": "1"})
    d = rig.path.parent / "diskdir"
    d.mkdir()
    _deny_host_access(monkeypatch, d, os.R_OK)
    try:
        rig.path.write_text(with_disk(d.as_posix()), encoding="utf-8", newline="\n")
        r = await rig.client.post("/v1/reload", headers=TOKEN)
    finally:
        if os.name == "posix":
            os.chmod(d, 0o755)
    assert r.status_code == 200, r.text


async def test_host_reloaded_unreachable_disk_path_is_refused_422(make, monkeypatch):
    import os
    rig = make(profile_text(ACTIONS), env_extra={"CLOCKBOT_HOST_DRIVERS": "1"})
    d = rig.path.parent / "diskdir"
    d.mkdir()
    target = os.path.normcase(os.path.abspath(str(d)))
    real = os.stat

    def fake(p, *a, **kw):
        if os.path.normcase(os.path.abspath(str(p))) == target:
            raise PermissionError(13, "Permission denied", str(p))
        return real(p, *a, **kw)

    rig.path.write_text(with_disk(d.as_posix()), encoding="utf-8", newline="\n")
    monkeypatch.setattr(os, "stat", fake)
    r = await rig.client.post("/v1/reload", headers=TOKEN)
    monkeypatch.undo()
    assert r.status_code == 422 and "cannot be reached" in r.json()["reasons"][0]["message"]
