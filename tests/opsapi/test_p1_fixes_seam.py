"""Driver seam (contract section 6, settled 15:00 UTC), compress_logs and the page verb: tests of lane p1-fix.
Each was shown red on the code before its fix."""
from __future__ import annotations

import threading

import pytest

from clockbot.opsapi.preconditions import MET, NOT_CHECKED, NOT_MET  # N2: NOT_CHECKED
from clockbot.profile.schema import Service
from tests.opsapi import test_registry_unit as ru
from tests.opsapi.test_profile_ops import AGENT, AwList, alert, build, run, states, web_failing


@pytest.fixture
def rig(tmp_path, monkeypatch):
    return build(tmp_path, monkeypatch)


class Recorder:
    """Records what resolve() and state() are given and on which thread they run."""

    def __init__(self, inner, is_async: bool):
        self.inner, self.is_async = inner, is_async
        self.resolve_args, self.state_args, self.threads = [], [], []
        if is_async:
            self.resolve = self._aresolve
            self.state = self._astate
        else:
            self.resolve = self._resolve
            self.state = self._state

    def _resolve(self, service):
        self.resolve_args.append(service)
        self.threads.append(threading.get_ident())
        return "target:" + service.platform.service

    def _state(self, service):
        self.state_args.append(service)
        self.threads.append(threading.get_ident())
        return {}

    async def _aresolve(self, service):
        self.resolve_args.append(service)
        self.threads.append(threading.get_ident())
        return "target:" + service.platform.service

    async def _astate(self, service):
        self.state_args.append(service)
        self.threads.append(threading.get_ident())
        return {}

    def steps(self, verb, target, params):
        return self.inner.steps(verb, target, params)

    def check(self, action):
        return AwList()


@pytest.mark.parametrize("is_async", [False, True])
async def test_resolve_and_state_get_the_profile_service_object_never_the_id(rig, is_async):
    web_failing(rig)
    await alert(rig)
    rec = Recorder(rig.driver, is_async)
    rig.driver.resolve, rig.driver.state = rec.resolve, rec.state
    r = await run(rig, "restart_web", wait_s=2)
    assert r.status_code == 200, r.text
    assert rec.resolve_args and rec.state_args
    for arg in rec.resolve_args + rec.state_args:
        assert isinstance(arg, Service), f"the driver was given {type(arg).__name__}, not the Service"
        assert arg.platform.service == "web"


async def test_a_sync_driver_method_runs_off_the_event_loop_and_an_async_one_on_it(rig):
    web_failing(rig)
    await alert(rig)
    main = threading.get_ident()
    sync = Recorder(rig.driver, False)
    rig.driver.resolve, rig.driver.state = sync.resolve, sync.state
    assert (await run(rig, "restart_web", wait_s=2)).status_code == 200
    assert sync.threads and all(t != main for t in sync.threads), "a sync driver method ran on the event loop"
    asy = Recorder(rig.driver, True)
    rig.driver.resolve, rig.driver.state = asy.resolve, asy.state
    r = await run(rig, "restart_web", wait_s=2)
    assert r.status_code == 200, r.text                   # budget 2/h allows the second run
    assert asy.threads and all(t == main for t in asy.threads), "an async driver method left the event loop"


async def test_a_sync_method_returning_an_awaitable_is_still_awaited(rig):
    web_failing(rig)
    await alert(rig)

    async def later(service):
        return "target:" + service.platform.service
    rig.driver.resolve = lambda service: later(service)
    r = await run(rig, "restart_web", wait_s=2)
    assert r.status_code == 200 and states(r)["target_resolves"] == "met", r.text


async def test_a_driver_that_raises_in_a_sync_method_reads_not_met_never_a_500(rig):
    web_failing(rig)
    await alert(rig)

    def boom(service):
        raise RuntimeError("platform API down")
    rig.driver.resolve = boom
    r = await run(rig, "restart_web", wait_s=2)
    assert r.status_code == 409 and states(r)["target_resolves"] == "not_met"
    assert rig.driver.steps_calls == []


# ---- item 11: compress_logs is gated by the folder's disk reading only ----------------------------------------
async def test_compress_logs_does_not_need_a_rotated_files_key_from_the_driver(tmp_path, monkeypatch):  # z11: monkeypatch
    w = ru.world(tmp_path)
    from clockbot.drivers import hostfiles  # z11: rotated_files_present reads the host folder, not the driver
    monkeypatch.setattr(hostfiles, "rotated_files", lambda folder: ["notes.log.1"])  # z11: one rotated file there
    from clockbot.readings import mounts
    monkeypatch.setattr(mounts, "folder_problem", lambda folder: None)  # the folder is one the ops API can write
    ru.healthy(w)
    w.set(**{"disk__/var/log/notes__used_ratio": 0.9})
    w.docker.state_map["db"] = {}                       # no driver reports `rotated_files`
    checks, p = await w.prepare("squeeze")
    assert checks["rotated_files_present"].source == "host", list(checks)  # z11: a host check, never a driver key
    assert {n: c.state for n, c in checks.items()} == {"folder_writable": MET, "folder_disk_over_ratio": MET,
            "rotated_files_present": MET}  # z11; a docker service's compress checks its folder, not its container
    assert p.plan["action"]["folder"] == "/var/log/notes" and p.plan["action"]["ratio"] == 0.8


async def test_compress_logs_is_not_met_when_the_disk_is_under_the_ratio_or_unread(tmp_path):
    w = ru.world(tmp_path)
    ru.healthy(w)
    w.set(**{"disk__/var/log/notes__used_ratio": 0.5})
    checks, _ = await w.prepare("squeeze")
    assert checks["folder_disk_over_ratio"].state == NOT_MET
    w.readings.values.pop("disk./var/log/notes.used_ratio")
    checks, _ = await w.prepare("squeeze")
    assert checks["folder_disk_over_ratio"].state == NOT_CHECKED and "not checked" in checks["folder_disk_over_ratio"].detail  # N2: unread reads not_checked, still blocks


# ---- item 9: a page-verb action through /v1/ops is refused with a page_action check -----------------------------
async def test_a_page_action_through_ops_is_refused_with_a_page_action_check_even_with_an_approval(tmp_path, monkeypatch):
    r = ru.app_rig(tmp_path, monkeypatch)
    await ru.fire(r)
    if True:
        chk = await r.client.post("/v1/check/announce", headers=AGENT, json={})
        assert chk.status_code == 200 and chk.json()["would_run"] is False
        row = [c for c in chk.json()["checks"] if c["name"] == "page_action"]
        assert len(row) == 1 and row[0]["state"] == "not_met"
    ask = await r.client.post("/v1/approvals", headers=AGENT, json={
        "incident_id": "inc-t-1", "op": "announce", "params": {}, "question": "q", "pick": "p"})
    aid = ask.json()["id"]
    await r.client.post(f"/v1/approvals/{aid}/decide", headers=ru.TOKEN, json={"decision": "approve"})
    resp = await ru.op(r, "announce", {}, key="idem-key-pg01", approval_id=aid)
    assert resp.status_code == 409 and resp.json()["reason"] == "precondition_not_met"
    assert "page_action" in [c["name"] for c in resp.json()["checks"] if c["state"] == "not_met"]
    assert r.w.k8s.steps_calls == [] and r.w.docker.steps_calls == []
