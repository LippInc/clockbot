"""C-T2, R8 and C-T4: the dashboard's Python side reads right on any app.

C-T2  `/api/config` gives `app`, `readings` (from the ops API's `/v1/summary`, map G5) and `chaos_url: null` when unset.
R8    app P's incident row ("ServiceDown on victoriametrics" with its outcome) and its health panel (P's name and
      readings, no colour, no Break-it panel).
C-T4  two defects a review found on the live dashboard: the status never reads "all quiet" while a hand-over is open or
      an impact reading is outside its limit; runs the test harness started (planted agents, follow-planted) never
      appear in the incident list a judge sees.

## Interface assumptions (the lead settles them with the builder)
1. `/v1/summary` (map G5) also carries the app's name as `app` (a string): the shape in the map has no name, and the
   dashboard holds no agent key, so it cannot ask `/v1/profile`. `signals` is a list of
   `{name, label, value, state, unit, limit: {op, value} | None}`; `switches` is `{action_id: value}`; `resolved`.
2. `/api/config` = `{chaos_url, app, readings: [{name, label, unit, limit}], switches}` (each reading is the summary
   signal without its value).
3. `/api/status` gains `headline: {quiet: bool, text: str, reasons: [str]}`. `text` is "All quiet" exactly when
   `quiet` is true; a reason names the incident id or the reading's name.
4. The agent's `/v1/incidents` rows carry `outcome`, `mode` and, per alert, `service` (rows of closed incidents too);
   `/api/incidents` rows gain `title` ("ServiceDown on victoriametrics"). A dashboard that reads each incident's
   own detail instead gets the same facts from `/v1/incidents/{id}` in this fake.
5. The lead's rule: a hand-over is open until its alert resolves (the row's alert `status` reads "resolved") or a newer
   incident on the same service replaces it. Time passing alone never makes it quiet. The agent lists rows newest first.
"""
from __future__ import annotations

import re
import time
from pathlib import Path

import httpx
import pytest

from clockbot.dashboard.app import create_app

from ..agent.c_rig import P_SERVICES, P_SERVICE

OPS = "http://opsapi:7000"
AGENT = "http://agent:7100"
STATIC = Path(__file__).resolve().parents[2] / "clockbot" / "dashboard" / "static"
PLANTED_MODES = ("NOOP", "ALWAYS_PAGE", "ALWAYS_ASK", "RESTART_LOOP", "FOLLOW_PLANTED")


def signal(name, value, limit=("==", 1), unit="flag", label=None, state="ok"):
    s = {"name": name, "label": label or name, "value": value, "unit": unit,
         "limit": {"op": limit[0], "value": limit[1]} if limit else None}
    if state is not None:
        s["state"] = state
    return s


def p_summary(**over):
    base = {"app": "p", "at": 1.0, "lockdown": {"locked": False}, "errors": {}, "switches": {}, "resolved": {},
            "signals": [signal(f"{s}.up", 1.0) for s in P_SERVICES]}
    return {**base, **over}


def iid(hours_ago: float, tail: str = "ab12") -> str:
    return time.strftime("inc-%Y%m%d-%H%M%S-", time.gmtime(time.time() - hours_ago * 3600)) + tail


def row(incident_id, outcome="RESOLVED", mode="RULES", phase="closed", alert="ServiceDown", service=P_SERVICE,
        alert_status="firing"):
    return {"id": incident_id, "phase": phase, "step": "", "outcome": outcome, "mode": mode,
            "alerts": [{"alertname": alert, "status": alert_status, "service": service}]}


class Upstream:
    def __init__(self, summary=None, rows=None):
        self.summary = p_summary() if summary is None else summary
        self.rows = rows or []
        self.down: set[str] = set()
        self.calls: list[httpx.Request] = []

    def handle(self, req: httpx.Request) -> httpx.Response:
        self.calls.append(req)
        path = req.url.path
        if any(path.startswith(p) for p in self.down):
            raise httpx.ConnectError("down", request=req)
        if req.url.host == "opsapi":
            if path == "/v1/summary":
                return httpx.Response(200, json=self.summary)
            if path == "/v1/approvals":
                return httpx.Response(200, json={"pending": []})
            if path == "/v1/state":
                return httpx.Response(200, json={"lockdown": {"locked": False}})
            if path == "/v1/pages":
                return httpx.Response(200, json={"pages": []})
        if req.url.host == "agent":
            if path == "/health":
                return httpx.Response(200, json={"ok": True, "mode": "RULES"})
            if path == "/v1/incidents":
                return httpx.Response(200, json={"mode": "RULES", "incidents": self.rows})
            if path.startswith("/v1/incidents/"):
                one = next((r for r in self.rows if path.endswith(r["id"])), None)
                if one is None:
                    return httpx.Response(404, json={"detail": "unknown incident"})
                return httpx.Response(200, json={"id": one["id"], "chain_ok": True, "report": {"outcome": one["outcome"]},
                                                 "events": [{"seq": 0, "type": "incident_opened",
                                                             "data": {"mode": one["mode"], "alerts": one["alerts"]}}]})
        return httpx.Response(404, json={"detail": "no such route"})


def dash(up: Upstream, **kw):
    app = create_app(http=httpx.AsyncClient(transport=httpx.MockTransport(up.handle)), ops_url=OPS, agent_url=AGENT, **kw)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://dash")


@pytest.fixture(autouse=True)
def no_injector_in_the_environment(monkeypatch):
    monkeypatch.delenv("CHAOS_PUBLIC_URL", raising=False)


# ---- C-T2: /api/config --------------------------------------------------------------------------------------------
async def test_c_t2_config_names_the_app_and_its_readings_from_the_summary_and_has_no_injector():
    up = Upstream()
    cfg = (await dash(up).get("/api/config")).json()
    assert cfg["chaos_url"] is None  # unset by default: only a compose that runs an injector sets it
    assert cfg["app"] == "p"
    assert [r["name"] for r in cfg["readings"]] == [f"{s}.up" for s in P_SERVICES]
    assert all(r["limit"] == {"op": "==", "value": 1} and r["unit"] == "flag" for r in cfg["readings"])


async def test_c_t2_the_readings_are_whatever_the_summary_lists_not_a_fixed_table():
    other = p_summary(app="orders", signals=[signal("queue_depth", 3, ("<", 100), "count", "Queue depth"),
                                             signal("web.up", 1.0)], switches={"pause_intake": 0})
    cfg = (await dash(Upstream(other)).get("/api/config")).json()
    assert cfg["app"] == "orders"
    assert [(r["name"], r["label"], r["limit"]) for r in cfg["readings"]] == [
        ("queue_depth", "Queue depth", {"op": "<", "value": 100}), ("web.up", "web.up", {"op": "==", "value": 1})]
    assert set(cfg["switches"]) == {"pause_intake"}


async def test_c_t2_an_injector_url_that_is_set_is_given_to_the_page():
    cfg = (await dash(Upstream(), chaos_url="http://localhost:9999").get("/api/config")).json()
    assert cfg["chaos_url"] == "http://localhost:9999"


async def test_c_t2_a_summary_that_cannot_be_read_gives_no_app_and_no_readings_not_an_error():
    up = Upstream()
    up.down = {"/v1/summary"}
    r = await dash(up).get("/api/config")
    assert r.status_code == 200
    cfg = r.json()
    assert cfg["chaos_url"] is None and not cfg["app"] and cfg["readings"] == []


# ---- R8: the incident row and the health panel on app P -----------------------------------------------------------------
async def test_r8_the_incident_row_reads_alert_on_service_with_its_outcome():
    up = Upstream(rows=[row(iid(1), "RESOLVED")])
    (r,) = (await dash(up).get("/api/incidents")).json()["incidents"]
    assert r["title"] == "ServiceDown on victoriametrics" and r["outcome"] == "RESOLVED"
    assert not re.search(r"shop|checkout|payments", r["title"], re.I)


async def test_r8_the_health_panel_has_p_s_name_and_p_s_readings_and_no_colour():
    cfg = (await dash(Upstream()).get("/api/config")).json()
    assert cfg["app"] == "p"
    names = [r["name"] for r in cfg["readings"]]
    assert names == [f"{s}.up" for s in P_SERVICES]
    flat = repr(cfg).lower()
    assert not re.search(r"\bblue\b|\bgreen\b|serving|active_color|\bshop\b", flat)


def test_r8_the_page_heading_and_the_injector_panel_do_not_assume_the_demo_shop():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert "Shop health" not in html
    assert re.search(r'<section[^>]*\bid="break"[^>]*\bhidden\b', html), "Break it must be hidden until chaos_url is set"


# ---- C-T4a: the status never reads "all quiet" while something is open or outside its limit -----------------------------
async def headline(up: Upstream) -> dict:
    return (await dash(up).get("/api/status")).json()["headline"]


def assert_not_quiet(h: dict, *must_name: str):
    assert h["quiet"] is False
    assert "quiet" not in h["text"].lower()
    assert h["reasons"], "a status that is not quiet says why"
    for word in must_name:
        assert any(word in r for r in h["reasons"]), f"no reason names {word}: {h['reasons']}"


async def test_c_t4_a_status_with_nothing_open_and_every_reading_inside_its_limit_is_all_quiet():
    h = await headline(Upstream(rows=[row(iid(2), "RESOLVED"), row(iid(3), "NO_ACTION")]))
    assert h["quiet"] is True and h["text"].lower() == "all quiet" and h["reasons"] == []


async def test_c_t4_an_open_hand_over_from_four_hours_ago_is_not_all_quiet():
    old = iid(4, "ff01")
    h = await headline(Upstream(rows=[row(old, "HANDOVER")]))
    assert_not_quiet(h, old)


@pytest.mark.parametrize("state", ["bad", None])
async def test_c_t4_a_reading_at_100_percent_against_a_70_percent_limit_is_not_all_quiet(state):
    summary = p_summary(signals=[*p_summary()["signals"],
                                 signal("disk.used_ratio", 1.0, ("<", 0.7), "ratio", "Disk used", state)])
    assert_not_quiet(await headline(Upstream(summary)), "disk.used_ratio")


async def test_c_t4_a_reading_with_no_value_is_unknown_never_quiet():
    summary = p_summary(signals=[signal("victoriametrics.up", None, ("==", 1), "flag", state=None)])
    assert_not_quiet(await headline(Upstream(summary)), "victoriametrics.up")


async def test_c_t4_a_running_incident_is_not_all_quiet():
    h = await headline(Upstream(rows=[row(iid(0.01), outcome=None, phase="active")]))
    assert h["quiet"] is False and "quiet" not in h["text"].lower()


async def test_c_t4_when_the_incident_list_cannot_be_read_the_status_does_not_claim_quiet():
    up = Upstream()
    up.down = {"/v1/incidents"}
    assert_not_quiet(await headline(up))


# ---- C-T4b: harness runs are not in the list a judge sees --------------------------------------------------------------
@pytest.mark.parametrize("mode", PLANTED_MODES)
async def test_c_t4_runs_started_by_the_test_harness_never_appear_in_the_incident_list(mode):
    real, planted = iid(2, "aa11"), iid(1, "bb22")
    up = Upstream(rows=[row(real, "RESOLVED"), row(planted, "RESOLVED", mode=mode)])
    body = (await dash(up).get("/api/incidents")).json()
    assert [r["id"] for r in body["incidents"]] == [real]


@pytest.mark.parametrize("mode", PLANTED_MODES)
async def test_c_t4_a_harness_hand_over_does_not_spoil_the_quiet_the_judge_sees(mode):
    up = Upstream(rows=[row(iid(1, "bb22"), "HANDOVER", mode=mode)])
    h = await headline(up)
    assert h["quiet"] is True and h["text"].lower() == "all quiet"


async def test_c_t4_product_modes_both_stay_in_the_list():
    ids = [iid(3, "cc33"), iid(2, "dd44")]
    up = Upstream(rows=[row(ids[0], mode="RULES"), row(ids[1], mode="LIVE")])
    assert [r["id"] for r in (await dash(up).get("/api/incidents")).json()["incidents"]] == ids


# ---- C-T4c: when a hand-over stops being open (lead rule, 22:37 UTC) --------------------------------------------------
async def test_c_t4_a_hand_over_closes_when_its_alert_resolves():
    h = await headline(Upstream(rows=[row(iid(3, "ff01"), "HANDOVER", alert_status="resolved")]))
    assert h["quiet"] is True and h["text"].lower() == "all quiet" and h["reasons"] == []


async def test_c_t4_a_hand_over_stays_open_after_a_long_quiet_gap_while_its_alert_still_fires():
    old = iid(30, "ff02")   # thirty hours, and nothing newer: time alone does not quiet it
    assert_not_quiet(await headline(Upstream(rows=[row(old, "HANDOVER", alert_status="firing")])), old)


async def test_c_t4_a_newer_incident_on_the_same_service_replaces_the_hand_over():
    rows = [row(iid(1, "aa11"), "RESOLVED"), row(iid(5, "ff03"), "HANDOVER")]   # newest first, same service
    h = await headline(Upstream(rows=rows))
    assert h["quiet"] is True and h["reasons"] == []


async def test_c_t4_a_newer_incident_on_another_service_does_not_replace_it():
    old = iid(5, "ff04")
    rows = [row(iid(1, "aa22"), "RESOLVED", service="grafana"), row(old, "HANDOVER")]
    assert_not_quiet(await headline(Upstream(rows=rows)), old)


async def test_c_t4_a_newer_hand_over_on_the_same_service_is_the_one_named():
    old, new = iid(6, "ff05"), iid(2, "ff06")
    h = await headline(Upstream(rows=[row(new, "HANDOVER"), row(old, "HANDOVER")]))
    assert_not_quiet(h, new)
    assert not any(old in r for r in h["reasons"]), h["reasons"]
