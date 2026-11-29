"""The agent's read side (`agentview.py`, lane R) on the REAL `create_app` (p2-core), in profile mode.

Lane R tested its router on a fake app (`test_agentview.py`); this is the seam test the merge train owes it: the two on
one branch. The ops API includes `build_router(agent_key)` in profile mode only, before its own legacy routes, so R's
routes answer every path both define (`/v1/services`, `/v1/logs/{service}`, `/v1/probe/{service}`), and it keys
`app.state.drivers` by service id, which is how R reads it.

Two files: `sandbox/clockbot.yaml` and app P's `tests/agent/fixtures/app_p/clockbot.yaml`. Known-bad, shown red when
written (train 3): the old `try: from .agentview import router ... except ImportError: ... = None` put back (then
`/v1/profile` is 404 and the services are the shop's); `_service_drivers` keyed by `svc.platform.kind` instead of the
service id (then every row says "no driver").
"""
from __future__ import annotations

import shutil
from pathlib import Path

import httpx
import pytest

from clockbot.opsapi import app as opsapp
from clockbot.opsapi import config
from tests.opsapi.test_p2_core_kit import AGENT, REPO, TOKEN, Clock, Drv, Src47

SANDBOX = REPO / "sandbox" / "clockbot.yaml"
APP_P = REPO / "tests" / "agent" / "fixtures" / "app_p" / "clockbot.yaml"
FILES = {"sandbox": SANDBOX, "app_p": APP_P}
LEGACY_SHOP = {"shop-blue", "shop-green", "payments", "platform", "traffic"}


class Rig:
    def __init__(self, app, client, drivers, path):
        self.app, self.client, self.drivers, self.path = app, client, drivers, path

    async def get(self, route: str, key: bool = True):
        return await self.client.get(route, headers=AGENT if key else {})


def build(tmp_path: Path, monkeypatch, profile: str | None, file: Path | None = None) -> Rig:
    """The real `create_app`. `profile` is the CLOCKBOT_PROFILE value (None = unset); the file is copied to
    `tmp_path` so a test can edit it and `/v1/reload`."""
    monkeypatch.delenv("CLOCKBOT_PROFILE_SHADOW", raising=False)
    monkeypatch.setenv("ALERT_WEBHOOK_TOKEN", "sandbox-am-token-0001")
    monkeypatch.setenv("PLATFORM_KEY", "platform-key-for-tests")
    path = None
    if file is not None:
        path = tmp_path / "sandbox" / "clockbot.yaml" if file == SANDBOX else tmp_path / "clockbot.yaml"
        path.parent.mkdir(exist_ok=True)   # the sandbox file's demo kind and aliases load only from a folder `sandbox/`
        shutil.copyfile(file, path)
        monkeypatch.setenv("CLOCKBOT_PROFILE", str(path))
    elif profile is None:
        monkeypatch.delenv("CLOCKBOT_PROFILE", raising=False)
    else:
        monkeypatch.setenv("CLOCKBOT_PROFILE", profile)
    clock = Clock()
    drivers = {"demo": Drv(), "docker": Drv()}
    s = config.Settings(data_dir=tmp_path / "data", log_root=tmp_path / "logs", agent_key="agent-test-key",
                        approval_token="approve-test-token", harness_key="h", webhook_token="legacy-token")
    app = opsapp.create_app(s, http=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(503))),
                            clock=clock, drivers=drivers, readings=Src47(clock) if file is not None else None)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://opsapi")
    return Rig(app, client, drivers, path)


@pytest.fixture(params=sorted(FILES))
def rig(request, tmp_path, monkeypatch) -> Rig:
    return build(tmp_path, monkeypatch, None, FILES[request.param])


def declared(rig: Rig) -> dict:
    return rig.app.state.profile.services


async def test_profile_answers_200_with_the_apps_name(rig):
    r = await rig.get("/v1/profile")
    assert r.status_code == 200, r.text
    assert r.json()["app"]["name"] == rig.app.state.profile.app.name
    assert (await rig.get("/v1/profile", key=False)).status_code == 401


async def test_summary_has_the_agent_views_shape(rig):
    r = await rig.get("/v1/summary", key=False)    # the summary is the one route without the agent key
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["app"] == rig.app.state.profile.app.name
    assert isinstance(body["signals"], list) and body["signals"], "R's list of signals, not the legacy dict"
    for sig in body["signals"]:
        assert isinstance(sig["name"], str) and sig["name"]
        assert isinstance(sig["label"], str) and sig["label"]


async def test_services_lists_the_files_services_never_the_shops(rig):
    r = await rig.get("/v1/services")
    assert r.status_code == 200, r.text
    rows = r.json()["services"]
    assert {row["service"] for row in rows} == set(declared(rig))
    assert all({"state", "resolved", "error"} <= set(row) for row in rows), "the legacy rows have no such keys"
    if set(declared(rig)) != LEGACY_SHOP:
        assert {row["service"] for row in rows} != LEGACY_SHOP


async def test_a_services_driver_is_found_keyed_by_service_id(rig):
    r = await rig.get("/v1/services")
    rows = {row["service"]: row for row in r.json()["services"]}
    asked = {name for d in rig.drivers.values() for name in d.stated}
    for sid, svc in declared(rig).items():
        if svc.platform.kind == "external":
            continue
        assert rows[sid]["error"] != "no driver", (sid, rows[sid])
        assert rows[sid]["state"] is not None
    # the driver's own state() was called for each service that has one: the row is not a stand-in
    expected = {getattr(s.platform, "service", None) for s in declared(rig).values() if s.platform.kind != "external"}
    assert expected - {None} <= asked
    assert set(rig.app.state.drivers) == {sid for sid, s in declared(rig).items() if s.platform.kind in rig.drivers}


async def test_after_reload_with_a_changed_file_the_agent_view_sees_the_new_file(rig):
    old = rig.app.state.profile.app.name
    text = rig.path.read_text(encoding="utf-8")
    needle = f'name: "{old}"' if f'name: "{old}"' in text else f"name: {old}"
    assert text.count(needle) >= 1
    rig.path.write_text(text.replace(needle, 'name: "reloaded-app"', 1), encoding="utf-8", newline="\n")
    r = await rig.client.post("/v1/reload", headers=TOKEN)
    assert r.status_code == 200, r.text
    assert (await rig.get("/v1/profile")).json()["app"]["name"] == "reloaded-app"
    assert (await rig.get("/v1/summary", key=False)).json()["app"] == "reloaded-app"
    assert {row["service"] for row in (await rig.get("/v1/services")).json()["services"]} == set(declared(rig))


@pytest.mark.parametrize("profile", [None, "legacy"])
async def test_legacy_mode_answers_as_before_and_profile_is_404(tmp_path, monkeypatch, profile):
    rig = build(tmp_path, monkeypatch, profile)
    assert not hasattr(rig.app.state, "profile")
    assert (await rig.get("/v1/profile")).status_code == 404
    r = await rig.get("/v1/services")
    assert r.status_code == 200, r.text
    assert {row["service"] for row in r.json()["services"]} == LEGACY_SHOP
    assert (await rig.get("/v1/logs/not-a-service")).status_code == 404
    legacy = await rig.get("/v1/summary", key=False)    # today's summary: a dict of signals, no "app"
    assert legacy.status_code == 200 and isinstance(legacy.json()["signals"], dict) and "app" not in legacy.json()
