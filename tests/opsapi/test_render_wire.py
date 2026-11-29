"""The launcher builds the Render driver (clockbot/opsapi/launch.py `_render`), so a `render` service's restart and
rollback work instead of stopping the start. Fakes only: Render's API is tests/drivers/test_render_unit.py's FakeRender
behind httpx.MockTransport; nothing here reaches the network, and no key is a real one."""
from __future__ import annotations

import asyncio
import logging
import os

import httpx
import pytest

from clockbot.drivers.render import RenderDriver
from clockbot.opsapi import app as opsapp
from clockbot.opsapi import config, launch
from clockbot.profile import ProfileError, load
from tests.drivers.test_render_unit import KEY, SID, FakeRender, make_available_after
from tests.opsapi.test_profile_ops import FakeReadings

HEAD = 'version: 1\napp: {name: shop, description: "a shop", hold_s: 30}\n'
RENDER_RESTART = HEAD + f"""\
services:
  site: {{platform: {{kind: render, service: {SID}}}, health: "https://shop.example/healthz", stateless: true}}
alerts:
  sources:
    - {{id: am, kind: alertmanager, secret_env: AM_TOKEN, service_label: service}}
actions:
  restart_site: {{verb: restart, targets: [site], mode: auto, budget: 2/h}}
runbooks:
  HighErrorRate: [restart_site]
"""
RENDER_ROLLBACK_ONLY = HEAD + f"""\
services:
  site: {{platform: {{kind: render, service: {SID}}}, health: "https://shop.example/healthz", rollback_safe: true}}
actions:
  rollback_site: {{verb: rollback, targets: [site], mode: watch, budget: 1/h}}
"""
RENDER_WATCH_ONLY = HEAD + f"""\
services:
  site: {{platform: {{kind: render, service: {SID}}}, health: "https://shop.example/healthz"}}
"""
AGENT = {"X-Agent-Key": "agent-test-key"}
WEBHOOK = {"Authorization": "Bearer hook-test-token"}


def write(tmp_path, text):
    p = tmp_path / "clockbot.yaml"
    p.write_text(text, encoding="utf-8", newline="\n")
    return str(p)


def test_a_render_service_with_a_restart_and_the_key_builds_a_render_driver(tmp_path):
    profile = load(write(tmp_path, RENDER_RESTART))
    got = launch.drivers_for(profile, {"RENDER_API_KEY": KEY}, http=httpx.AsyncClient())
    assert set(got) == {"render"} and isinstance(got["render"], RenderDriver)


def test_the_app_registry_holds_a_render_driver_for_the_service(tmp_path, monkeypatch):
    path = write(tmp_path, RENDER_RESTART)
    monkeypatch.setenv("CLOCKBOT_PROFILE", path)
    seen = {}
    launch.build({"CLOCKBOT_PROFILE": path, "RENDER_API_KEY": KEY}, http=httpx.AsyncClient(),
                 create=lambda **kw: seen.update(kw) or "app")
    assert set(seen["drivers"]) == {"render"} and type(seen["drivers"]["render"]).__name__ == "RenderDriver"
    # and through the real create_app: the app holds the driver for the service
    s = config.Settings(data_dir=tmp_path / "d", agent_key="agent-test-key", webhook_token="hook-test-token")
    monkeypatch.setenv("AM_TOKEN", "hook-test-token")
    app = opsapp.create_app(s, http=httpx.AsyncClient(), drivers=seen["drivers"], readings=FakeReadings(lambda: 0.0))
    assert type(app.state.drivers["render"]).__name__ == "RenderDriver"


def test_without_the_key_the_start_exits_2_and_the_reason_names_the_variable(tmp_path, monkeypatch, capsys):
    path = write(tmp_path, RENDER_RESTART)
    monkeypatch.setenv("CLOCKBOT_PROFILE", path)
    monkeypatch.delenv("RENDER_API_KEY", raising=False)
    assert launch.main({"CLOCKBOT_PROFILE": path}) == 2
    err = capsys.readouterr().err
    assert "`render`" in err and "RENDER_API_KEY" in err and "restart_site" in err, err
    assert "Clockbot has no driver" not in err, err
    assert "dashboard.render.com" in err, err                       # says where the owner makes the key


def test_a_blank_key_is_the_same_as_no_key(tmp_path):
    profile = load(write(tmp_path, RENDER_ROLLBACK_ONLY))
    with pytest.raises(ProfileError) as e:
        launch.drivers_for(profile, {"RENDER_API_KEY": "   "})
    assert "RENDER_API_KEY" in str(e.value) and "rollback_site" in str(e.value)


def test_a_render_service_nothing_acts_on_is_left_out_with_a_line_that_names_the_key(tmp_path):
    lines = []
    got = launch.drivers_for(load(write(tmp_path, RENDER_WATCH_ONLY)), {}, say=lines.append)
    assert got == {} and len(lines) == 1 and "RENDER_API_KEY" in lines[0] and "health" in lines[0]


def test_no_reason_or_line_carries_the_key_value(tmp_path):
    profile = load(write(tmp_path, RENDER_RESTART))
    lines = []
    launch.drivers_for(profile, {"RENDER_API_KEY": KEY}, say=lines.append)
    assert not any(KEY in x for x in lines)


def test_the_launcher_docstring_lists_render_with_its_variable_and_the_no_driver_line_does_not():
    doc = launch.__doc__
    assert any(line.strip().startswith("render") and "RENDER_API_KEY" in line for line in doc.splitlines())
    nod = [line for line in doc.splitlines() if "no driver exists" in line][0]
    assert "render" not in nod and "railway" in nod


# ---- a restart through the ops API, on the fake Render API ------------------------------------------------------

def _files_text(root):
    out = []
    for dirpath, _dirs, names in os.walk(root):
        for n in names:
            with open(os.path.join(dirpath, n), "rb") as f:
                out.append(f.read().decode("utf-8", "replace"))
    return "\n".join(out)


async def test_a_restart_through_the_ops_api_reaches_render_and_the_key_stays_out_of_every_record(
        tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    path = write(tmp_path, RENDER_RESTART)
    monkeypatch.setenv("CLOCKBOT_PROFILE", path)
    monkeypatch.setenv("AM_TOKEN", "hook-test-token")
    fake = FakeRender()
    make_available_after(fake, 3)
    render_http = httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))
    now = [1_800_000_000.0]
    fake_readings = FakeReadings(lambda: now[0])
    for name, v in (("up", 0), ("latency_s", 9.0), ("running", 1), ("starts_10m", 0), ("oom", 0),
                    ("memory_ratio", 0.2), ("last_change_at", now[0] - 7200)):
        fake_readings.set(f"site.{name}", v)
    s = config.Settings(data_dir=tmp_path / "data", log_root=tmp_path / "logs", platform_key="pk",
                        project="clockbot", agent_key="agent-test-key", approval_token="approve-test-token",
                        harness_key="harness-test-key", webhook_token="hook-test-token")
    out = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})))
    app = launch.build(
        {"CLOCKBOT_PROFILE": path, "RENDER_API_KEY": KEY}, http=render_http, clock=fake.clock,
        create=lambda drivers, readings: opsapp.create_app(s, http=out, clock=lambda: now[0], drivers=drivers,
                                                           readings=fake_readings))
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://opsapi")
    payload = {"alerts": [{"status": "firing", "fingerprint": "fp1", "startsAt": "2027-01-15T08:00:00Z",
                           "labels": {"alertname": "HighErrorRate", "service": "site", "severity": "page"},
                           "annotations": {"summary": "x"}}]}
    assert (await client.post("/v1/alerts/webhook", json=payload, headers=WEBHOOK)).status_code == 200
    resp = await client.post("/v1/ops/restart_site", headers=AGENT, json={
        "params": {}, "incident_id": "inc-1", "idempotency_key": "idem-key-0001", "wait_s": 30})
    assert resp.status_code == 200, resp.text
    job = resp.json()
    for _ in range(300):
        if job["status"] != "running":
            break
        await asyncio.sleep(0.01)
        job = (await client.get(f"/v1/jobs/{job['job_id']}", headers=AGENT)).json()
    assert job["status"] == "done", job
    # the driver's restart call, for the declared service id, and nothing else was POSTed
    assert fake.paths("POST") == [f"/services/{SID}/restart"]
    assert fake.auth_seen and set(fake.auth_seen) == {f"Bearer {KEY}"}          # the key sat only in the header
    # the key is in no oplog line, no job answer, no file the ops API wrote, and no log line
    entries = (await client.get("/v1/oplog")).json()
    assert any(e["kind"] == "job_started" for e in entries["entries"])
    for place, text in (("oplog", str(entries)), ("job", str(job)), ("response", resp.text),
                        ("files", _files_text(tmp_path / "data") + _files_text(tmp_path / "logs")),
                        ("log lines", "\n".join(r.getMessage() for r in caplog.records))):
        assert KEY not in text and "rnd_TESTKEY" not in text, place
