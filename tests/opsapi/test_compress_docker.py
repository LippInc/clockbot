"""compress_logs on a docker service is the folder's fix, not the container's.

The ops API compresses the declared folder itself (`clockbot.drivers.hostfiles.compress_steps`, fd-safe and confined to
the folder), so what the action needs is that the folder is there and writable, never a running container: a disk
fill that stopped the app must not block the one fix it needs. Restart and every other verb keep their checks.
"""
from __future__ import annotations

import pytest

from clockbot.drivers.base import DriverError
from clockbot.readings import mounts
from tests.opsapi.test_p2_core_kit import make, named, profile_text, settle_jobs  # noqa: F401


def squeeze(folder):
    return (f'  squeeze: {{verb: compress_logs, targets: [web], folder: "{folder.as_posix()}", ratio: 0.5, mode: auto}}\n'
            '  restart_web: {verb: restart, targets: [web], mode: auto, budget: 5/h}\n')


@pytest.fixture(autouse=True)
def _no_view_left_behind():
    yield
    mounts.activate(None)


def stop_container(rig):
    """The docker driver cannot resolve `web`: no running container (it is how a stopped app looks to it)."""
    async def gone(service, *a):
        raise DriverError("0 running containers match project p2c service web (need exactly 1)")
    rig.drivers["docker"].resolve = gone


async def ready(make, tmp_path):
    folder = tmp_path / "applogs"
    folder.mkdir()
    (folder / "app.log.1").write_text("old " * 16, encoding="utf-8")
    rig = make(profile_text(squeeze(folder)))
    rig.up("web", "worker", "db")
    rig.src.set(f"disk.{folder.as_posix()}.used_ratio", 0.9)
    await rig.alert("Full", "web")
    return rig, folder


async def test_compress_with_the_container_stopped_still_runs_its_steps(make, tmp_path, monkeypatch):
    rig, folder = await ready(make, tmp_path)
    calls = []
    import clockbot.drivers.hostfiles as hf
    monkeypatch.setattr(hf, "compress_steps", lambda f: calls.append(f) or [])
    stop_container(rig)
    res = await rig.check("squeeze")
    assert res["would_run"] is True, res["checks"]
    assert named(res, "target_resolves") is None                       # no container check for the folder's fix
    assert named(res, "folder_writable")["state"] == "met"
    registry = rig.app.state.registry
    p = await registry.prepare(registry.get("squeeze"), {})
    registry.steps(registry.get("squeeze"), p)
    assert calls == [folder.as_posix()] and not rig.drivers["docker"].step_calls


async def test_restart_with_the_container_stopped_keeps_its_check(make, tmp_path):
    rig, _ = await ready(make, tmp_path)
    stop_container(rig)
    res = await rig.check("restart_web")
    assert named(res, "target_resolves")["state"] == "not_met" and res["would_run"] is False


async def test_a_folder_the_ops_api_cannot_write_blocks_compress_naming_writable(make, tmp_path, monkeypatch):
    rig, _ = await ready(make, tmp_path)
    monkeypatch.setattr(mounts, "_own_writable", lambda p: False)
    res = await rig.check("squeeze")
    c = named(res, "folder_writable")
    assert c["state"] == "not_met" and "writable" in c["detail"] and res["would_run"] is False


async def test_a_folder_the_container_does_not_see_blocks_compress(make, tmp_path):
    rig, _ = await ready(make, tmp_path)
    class Nothing(mounts.ContainerView):                               # nothing mounted: the folder is the image's own
        def verdict(self, path, writable=False):
            return mounts.Verdict(False, "not_mounted", "not a folder mounted into this container")
    mounts.activate(Nothing([]))
    res = await rig.check("squeeze")
    c = named(res, "folder_writable")
    assert c["state"] == "not_met" and "mounted" in c["detail"] and res["would_run"] is False


async def test_the_docker_driver_still_refuses_compress_and_says_what_really_happens():
    from clockbot.drivers.base import DriverRefused
    from clockbot.drivers.docker import DockerDriver
    drv = DockerDriver("http://sockproxy:2375")
    with pytest.raises(DriverRefused) as e:
        drv.steps("compress_logs", "notes-web-1", {})
    msg = str(e.value)
    assert "ops API" in msg and "folder" in msg and "writable" in msg
    assert "Docker's own storage, which Clockbot never touches" not in msg and "systemd/host path" not in msg


# ---- fix run 1, M2: the folder check never blocks the event loop -------------------------------------------------
async def test_a_hanging_folder_check_is_not_checked_and_the_loop_keeps_running(make, tmp_path, monkeypatch):
    """A dead network mount hangs `realpath`/`access`: the check runs on the readings pool under a deadline, so the
    answer is not_checked, quickly, and the event loop keeps ticking (the kill switch still answers)."""
    import asyncio
    import time

    from clockbot.opsapi import verbs
    rig, _ = await ready(make, tmp_path)
    monkeypatch.setattr(verbs, "FOLDER_TIMEOUT_S", 0.2)
    monkeypatch.setattr(mounts, "folder_problem", lambda folder: time.sleep(1.5))      # the planted slow call
    ticks = []

    async def ticker():
        while True:
            ticks.append(time.monotonic())
            await asyncio.sleep(0.02)
    t = asyncio.create_task(ticker())
    t0 = time.monotonic()
    res = await rig.check("squeeze")
    took = time.monotonic() - t0
    t.cancel()
    c = named(res, "folder_writable")
    assert c["state"] == "not_checked" and res["would_run"] is False
    assert took < 1.0, f"the check waited for the hung call ({took:.2f} s)"
    assert len(ticks) >= 5 and max(b - a for a, b in zip(ticks, ticks[1:])) < 0.5, "the event loop was blocked"
