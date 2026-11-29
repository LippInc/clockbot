"""Surprise me: the gate picks the fault server-side and only names it after the run closes.

Ship step 2 of the demo-relay brief. The visitor must not learn which fault was picked
(not in the break response, not in any error body); GET /reveal/{run_id} names it only
once the run has closed. /break stays byte-identical — the existing test_gate.py suite
is the regression check for that.
"""
from __future__ import annotations

import httpx

from test_gate import FakeClock, FakeWorld, _make_gate

PAGE_NAMES = ("bad-deploy", "disk-fill")
CLOSED_INCIDENT = {"id": "inc-1", "phase": "closed", "outcome": "RESOLVED", "mode": "RULES"}


def _overrides(**over):
    base = {"cooldown_s": 0.0, "break_grace_s": 0.0, "ip_limit": 100, "daily_limit": 100}
    base.update(over)
    return base


def _last_chaos_break_path(world) -> str:
    return next(req.url.path for req in reversed(world.calls) if req.url.path.startswith("/break/"))


async def test_surprise_breaks_a_page_fault_without_naming_it():
    w, clk = FakeWorld(), FakeClock()
    _, c = _make_gate(w, clk, **_overrides())
    r = await c.post("/surprise", headers={"X-Real-IP": "9.9.9.9"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert sorted(body.keys()) == ["injected_at", "run_id"], body
    assert "template" not in r.text
    chosen = _last_chaos_break_path(w).rsplit("/", 1)[1]
    assert chosen in PAGE_NAMES, chosen
    assert (await c.get("/status")).json() == {"active_run": body["run_id"]}


async def test_surprise_only_ever_picks_page_scenarios():
    w, clk = FakeWorld(), FakeClock()
    _, c = _make_gate(w, clk, **_overrides())
    picked = set()
    for _ in range(8):
        w.active_run = None  # the previous fault has expired; the gate resets before the next one
        r = await c.post("/surprise", headers={"X-Real-IP": "9.9.9.9"})
        assert r.status_code == 200, r.text
        picked.add(_last_chaos_break_path(w).rsplit("/", 1)[1])
    assert picked <= set(PAGE_NAMES), picked
    assert not (picked & {"orders-db-pool", "planted-log"}), picked


async def test_surprise_busy_answers_never_leak_the_fault_name():
    w, clk = FakeWorld(), FakeClock()
    _, c = _make_gate(w, clk, **_overrides(break_grace_s=999.0))
    r1 = await c.post("/surprise", headers={"X-Real-IP": "9.9.9.9"})
    assert r1.status_code == 200, r1.text
    for ip in ("9.9.9.9", "8.8.8.8"):
        busy = await c.post("/surprise", headers={"X-Real-IP": ip})
        assert busy.status_code == 409, busy.text
        assert "template" not in busy.text
        for n in PAGE_NAMES:
            assert n not in busy.text


async def test_reveal_stays_hidden_while_the_run_is_in_flight():
    w, clk = FakeWorld(), FakeClock()
    _, c = _make_gate(w, clk, **_overrides())
    run_id = (await c.post("/surprise", headers={"X-Real-IP": "9.9.9.9"})).json()["run_id"]
    r = await c.get(f"/reveal/{run_id}")
    assert r.status_code == 200, r.text
    assert r.json() == {"revealed": False}
    assert "template" not in r.text


async def test_reveal_names_the_fault_only_after_the_run_closes():
    w, clk = FakeWorld(), FakeClock()
    _, c = _make_gate(w, clk, **_overrides())
    run_id = (await c.post("/surprise", headers={"X-Real-IP": "9.9.9.9"})).json()["run_id"]
    w.incidents = [dict(CLOSED_INCIDENT)]
    r = await c.get(f"/reveal/{run_id}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["revealed"] is True
    assert body["template"] in PAGE_NAMES, body
    assert body["title"], body


async def test_reveal_of_an_unknown_run_is_404_and_leaks_nothing():
    w, clk = FakeWorld(), FakeClock()
    _, c = _make_gate(w, clk, **_overrides())
    r = await c.get("/reveal/r-nope")
    assert r.status_code == 404
    assert "template" not in r.text
    for n in PAGE_NAMES:
        assert n not in r.text
    # a run the visitor picked themselves is not a surprise: nothing to reveal
    rb = await c.post("/break/bad-deploy", headers={"X-Real-IP": "9.9.9.9"})
    assert rb.status_code == 200, rb.text
    r2 = await c.get(f"/reveal/{rb.json()['run_id']}")
    assert r2.status_code == 404
    assert "bad-deploy" not in r2.text


async def test_surprise_when_the_fault_list_is_unreachable_is_503_and_leaks_nothing():
    class DownWorld(FakeWorld):
        def handle(self, req: httpx.Request) -> httpx.Response:
            if req.url.host == "chaos" and req.url.path == "/scenarios":
                return httpx.Response(500, text="boom")
            return super().handle(req)

    w, clk = DownWorld(), FakeClock()
    _, c = _make_gate(w, clk, **_overrides())
    r = await c.post("/surprise", headers={"X-Real-IP": "9.9.9.9"})
    assert r.status_code == 503, r.text
    for n in PAGE_NAMES:
        assert n not in r.text


async def test_surprises_survive_a_gate_restart(tmp_path):
    w, clk = FakeWorld(), FakeClock()
    sf = tmp_path / "gate-state.json"
    _, c = _make_gate(w, clk, state_file=str(sf), **_overrides())
    run_id = (await c.post("/surprise", headers={"X-Real-IP": "9.9.9.9"})).json()["run_id"]
    w.incidents = [dict(CLOSED_INCIDENT)]
    _, c2 = _make_gate(w, clk, state_file=str(sf), **_overrides())
    r = await c2.get(f"/reveal/{run_id}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["revealed"] is True and body["template"] in PAGE_NAMES, body
