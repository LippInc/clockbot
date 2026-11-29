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


# ---- fix run 1 (demo-relay review): M6 reveal fan-out, L1 skip-last, L2 lock, L3 limits through /surprise ------------
async def test_l1_surprise_never_picks_the_same_fault_twice_in_a_row():
    w, clk = FakeWorld(), FakeClock()
    _, c = _make_gate(w, clk, **_overrides(ip_limit=1000, daily_limit=1000))
    picks = []
    for _ in range(200):
        w.active_run = None
        r = await c.post("/surprise", headers={"X-Real-IP": "9.9.9.9"})
        assert r.status_code == 200, r.text
        picks.append(_last_chaos_break_path(w).rsplit("/", 1)[1])
    repeats = [i for i, (a, b) in enumerate(zip(picks, picks[1:])) if a == b]
    assert not repeats, f"{len(repeats)} back-to-back repeats in {len(picks)} picks"
    assert set(picks) == set(PAGE_NAMES)  # both still come up


async def test_l1_a_refused_surprise_does_not_count_as_the_last_pick():
    w, clk = FakeWorld(), FakeClock()
    _, c = _make_gate(w, clk, **_overrides(break_grace_s=999.0))
    first = await c.post("/surprise", headers={"X-Real-IP": "9.9.9.9"})
    assert first.status_code == 200
    last = _last_chaos_break_path(w).rsplit("/", 1)[1]
    busy = await c.post("/surprise", headers={"X-Real-IP": "8.8.8.8"})
    assert busy.status_code == 409
    assert _last_chaos_break_path(w).rsplit("/", 1)[1] == last  # no second break went to chaos
    assert c._transport.app.state.gate.last_surprise == last


async def test_l2_the_fault_list_is_fetched_outside_the_gates_lock():
    seen = []

    class Watch(FakeWorld):
        gate = None

        async def handle(self, req):
            if req.url.host == "chaos" and req.url.path == "/scenarios":
                seen.append(self.gate.lock.locked())
            return super().handle(req)

    w, clk = Watch(), FakeClock()
    app, c = _make_gate(w, clk, **_overrides())
    w.gate = app.state.gate
    r = await c.post("/surprise", headers={"X-Real-IP": "9.9.9.9"})
    assert r.status_code == 200, r.text
    assert seen and not any(seen), seen  # the public /scenarios fetch never holds up every other press


async def test_l3_surprise_shares_the_cooldown_and_the_ip_limit_with_break_and_leaks_no_name():
    w, clk = FakeWorld(), FakeClock()
    _, c = _make_gate(w, clk, **_overrides(cooldown_s=60.0, ip_limit=2, ip_window_s=3600.0))
    ip = {"X-Real-IP": "10.9.9.9"}
    assert (await c.post("/break/bad-deploy", headers=ip)).status_code == 200
    clk.advance(10)
    w.incidents = [{"id": "inc-1", "phase": "active", "mode": "RULES"}]
    await c._transport.app.state.gate.poll_once()
    clk.advance(30)
    w.incidents = [{"id": "inc-1", "phase": "closed", "outcome": "RESOLVED", "mode": "RULES"}]
    await c._transport.app.state.gate.poll_once()
    cool = await c.post("/surprise", headers=ip)
    assert cool.status_code == 409 and "Cooling down" in cool.text, cool.text
    clk.advance(61)
    assert (await c.post("/surprise", headers=ip)).status_code == 200
    clk.advance(10)
    w.incidents.append({"id": "inc-2", "phase": "closed", "outcome": "RESOLVED", "mode": "RULES"})
    await c._transport.app.state.gate.poll_once()
    clk.advance(61)
    over = await c.post("/surprise", headers=ip)
    assert over.status_code == 429, over.text
    for n in PAGE_NAMES:
        assert n not in over.text


async def test_l3_surprise_counts_against_the_daily_limit():
    w, clk = FakeWorld(), FakeClock()
    _, c = _make_gate(w, clk, **_overrides(daily_limit=2, ip_limit=100))
    for i in range(2):
        w.active_run = None
        r = await c.post("/surprise", headers={"X-Real-IP": f"7.7.7.{i}"})
        assert r.status_code == 200, r.text
    w.active_run = None
    over = await c.post("/surprise", headers={"X-Real-IP": "7.7.7.9"})
    assert over.status_code == 429, over.text
    for n in PAGE_NAMES:
        assert n not in over.text


async def test_m6_a_flood_of_reveal_gets_makes_one_upstream_sync_per_poll_interval():
    w, clk = FakeWorld(), FakeClock()
    _, c = _make_gate(w, clk, **_overrides(poll_interval_s=2.0))
    run_id = (await c.post("/surprise", headers={"X-Real-IP": "9.9.9.9"})).json()["run_id"]
    before = len(w.calls)
    for _ in range(25):
        assert (await c.get(f"/reveal/{run_id}")).status_code == 200
    first_burst = len(w.calls) - before
    assert first_burst <= 2, f"{first_burst} upstream calls for 25 public GETs (one sync is 2 reads)"
    clk.advance(2.5)  # a poll interval later the next GET reads upstream again, so a close is still seen
    w.incidents = [dict(CLOSED_INCIDENT)]
    assert (await c.get(f"/reveal/{run_id}")).json()["revealed"] is True
