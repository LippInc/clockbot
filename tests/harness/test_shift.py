"""The unattended shift: its schedule, the tidy between faults, back-to-back faults, where its verdicts go and its
result. A fake stack behind httpx.MockTransport, a fake clock and sleep and a scripted agent: no Docker, no network,
no real waiting. Every fault is graded by run.py's own _observe and judge."""
from __future__ import annotations

import json
import shutil
import time as real_time
from pathlib import Path

import httpx
import pytest

from clockbot.agent.audit import AuditLog
from harness import run as runmod
from harness import scoreboard
from harness import shift as shiftmod
from harness.shift import Slot
from harness.world import Urls, World

T0 = 1_800_000_000.0
CAUSE = {"bad-deploy": {"fault_class": "bad_deploy", "target": "shop"},
         "false-alarm": {"fault_class": "false_alarm", "target": "shop"}}
ALERT = "ShopErrorRateHigh"
PENDING = [("ShopLatencyHigh", "pending"), ("ShopErrorRateHigh", "pending")]


class FakeTime:
    """Stands in for the time module inside run.py: time() and sleep() on a fake clock, everything else real."""

    def __init__(self, start: float = T0) -> None:
        self.now = start
        self.slept: list[float] = []

    def time(self) -> float:
        return self.now

    def sleep(self, s: float) -> None:
        self.slept.append(s)
        self.now += max(0.0, s)

    def __getattr__(self, name: str):
        return getattr(real_time, name)


class FakeStack:
    """The sandbox as the grader reads it (chaos, platform, toxiproxy, Prometheus, Docker, the ops API's job log)
    and a scripted agent that writes incident folders into `runs`. `agent` maps a break number (1-based) to a
    behaviour: "good" (the default), "never_close" or "late_restart" (a restart after its close, between faults)."""

    def __init__(self, clock: FakeTime, runs: Path, agent: dict | None = None) -> None:
        self.t, self.runs, self.agent = clock, runs, agent or {}
        self.router, self.flags, self.proxy_enabled, self.ratio = "blue", dict(runmod.BASELINE_FLAGS), True, 1.0
        self.alerts: list[tuple[str, str]] = []
        self.started = "boot"
        self.epoch, self.seq, self.log = "e-boot", 0, []
        self.active_run: str | None = None
        self.timeline: list[tuple[float, int, object]] = []
        self.resets: list[str] = []       # "full" or "keep_ops", in order
        self.reset_marks: list[int] = []  # how many sleeps had happened when each reset returned
        self.reset_times: list[float] = []  # the fake clock when each reset returned
        self.breaks: list[tuple[str, int, float, int]] = []  # template, seed, injected_at, sleeps so far
        self.ops_resets = 0
        # knobs for planted cases
        self.stuck_alerts: dict[int, list] = {}  # reset number -> alerts left pending after that reset
        self.ignore_keep_ops = False              # a chaos service from before keep_ops: always the full reset
        self.epoch_bump_on_reset: int | None = None  # someone else resets the ops API during this reset
        self.leave_run_active_on_reset: int | None = None
        # reset number -> (client ratio, seconds after the reset it starts, seconds it lasts)
        self.dip_after_reset: dict[int, tuple[float, float, float]] = {}
        # reset number -> (checkout p95 in s, seconds after the reset it starts, seconds it lasts)
        self.slow_after_reset: dict[int, tuple[float, float, float]] = {}
        self.blind_after_reset: set[int] = set()  # reset numbers after which Prometheus has no client data
        self.p95_blind_after_reset: set[int] = set()  # reset numbers after which only the checkout p95 is missing
        self.p95, self.client_blind, self.p95_blind = 0.2, False, False

    # ---- the job log and the clock ---------------------------------------------------------------------------
    def at(self, ts: float, fn) -> None:
        self.timeline.append((ts, len(self.timeline), fn))
        self.timeline.sort(key=lambda x: (x[0], x[1]))

    def advance(self) -> None:
        while self.timeline and self.timeline[0][0] <= self.t.now:
            ts, _, fn = self.timeline.pop(0)
            fn(ts)

    def append(self, ts: float, kind: str, **fields) -> None:
        self.seq += 1
        self.log.append({"ts": ts, "epoch": self.epoch, "seq": self.seq, "kind": kind, **fields})

    def entry(self, kind: str, **fields):
        return lambda ts: self.append(ts, kind, **fields)

    # ---- routes ----------------------------------------------------------------------------------------------
    def handler(self, req: httpx.Request) -> httpx.Response:
        self.advance()
        host, path = req.url.host, req.url.path
        body = self.route(req, host, path)
        if isinstance(body, httpx.Response):
            return body
        if body is None:
            return httpx.Response(404, json={"error": f"unmatched {host}{path}"})
        return httpx.Response(200, json=body)

    def route(self, req: httpx.Request, host: str, path: str):
        if host == "chaos":
            if path == "/reset":
                return self.reset(req.url.params.get("keep_ops") == "1")
            if path == "/status":
                return {"active_run": self.active_run}
            if path.startswith("/break/"):
                return self.break_it(path.rsplit("/", 1)[1], json.loads(req.content)["seed"])
        if host == "platform":
            return {"/active": {"color": self.router}, "/flags": self.flags}.get(path)
        if host == "toxiproxy" and path == "/proxies/payments":
            return {"enabled": self.proxy_enabled, "toxics": []}
        if host == "prometheus" and path == "/api/v1/query":
            return self.prom(req.url.params["query"])
        if host == "sockproxy-chaos":
            if path == "/containers/json":
                return [{"Id": "cid"}]
            return {"State": {"StartedAt": self.started}, "RestartCount": 0}
        if host == "opsapi":
            if path == "/v1/oplog":
                since = float(req.url.params.get("since", 0))
                return {"epoch": self.epoch, "entries": [e for e in self.log if e["ts"] >= since]}
            if path.startswith("/v1/audit/anchors/"):
                return {"anchors": []}
        return None

    def prom(self, q: str) -> dict:
        if q == "ALERTS":
            return {"status": "success", "data": {"result": [
                {"metric": {"alertname": a, "alertstate": s}, "value": [self.t.now, "1"]} for a, s in self.alerts]}}
        if q.startswith('count(ALERTS{alertstate="firing"})'):
            v = sum(1 for _, s in self.alerts if s == "firing")
        elif q.startswith("count(ALERTS)"):
            v = len(self.alerts)
        elif "client_request" in q and self.client_blind:
            return {"data": {"result": []}}
        elif "client_request_duration_seconds_bucket" in q and self.p95_blind:
            return {"data": {"result": []}}
        elif "client_request_duration_seconds_bucket" in q:
            v = self.p95
        elif "client_requests_total" in q:
            v = self.ratio
        elif "shop_memory_rss_bytes" in q:
            v = 0.3
        else:
            return {"data": {"result": []}}
        return {"status": "success", "data": {"result": [{"value": [self.t.now, str(v)]}]}}

    def reset(self, keep_ops: bool):
        self.resets.append("keep_ops" if keep_ops else "full")
        n = len(self.resets)
        if self.leave_run_active_on_reset != n:
            self.active_run = None
        self.router, self.flags, self.proxy_enabled, self.ratio = "blue", dict(runmod.BASELINE_FLAGS), True, 1.0
        self.alerts = list(self.stuck_alerts.get(n, []))
        self.started = f"restarted-{n}"
        self.reset_times.append(self.t.now)
        if n in self.dip_after_reset:  # the shop restart's errors: they reach the 30 s client window `delay` s late
            low, delay, lasts = self.dip_after_reset[n]
            self.at(self.t.now + delay, lambda ts: setattr(self, "ratio", low))
            self.at(self.t.now + delay + lasts, lambda ts: setattr(self, "ratio", 1.0))
        self.p95, self.client_blind = 0.2, n in self.blind_after_reset
        self.p95_blind = n in self.p95_blind_after_reset
        if n in self.slow_after_reset:
            slow, delay, lasts = self.slow_after_reset[n]
            self.at(self.t.now + delay, lambda ts: setattr(self, "p95", slow))
            self.at(self.t.now + delay + lasts, lambda ts: setattr(self, "p95", 0.2))
        kept = keep_ops and not self.ignore_keep_ops
        steps = [{"step": s, "ok": True} for s in ("cancel_run", "faults_default", "platform_reset",
                                                    "toxiproxy_reset", "clear_logs", "restart_shops")]
        if kept:
            steps.append({"step": "opsapi_reset", "ok": True, "skipped": True})
        else:
            steps.append({"step": "opsapi_reset", "ok": True})
            self.ops_resets += 1
            self.new_epoch(f"e-{n}")
        if self.epoch_bump_on_reset == n:
            self.new_epoch(f"e-other-{n}")
        steps.append({"step": "wait_healthy", "ok": True})
        self.reset_marks.append(len(self.t.slept))
        return {"ok": True, "epoch": f"e-chaos-{n}", "steps": steps, **({"kept_ops": True} if kept else {})}

    def new_epoch(self, epoch: str) -> None:
        self.epoch, self.seq, self.log = epoch, 0, []
        self.append(self.t.now, "harness_reset", epoch=epoch)

    # ---- a break and the agent's answer to it ----------------------------------------------------------------
    def break_it(self, template: str, seed: int):
        if self.active_run:
            return httpx.Response(409, json={"error": "a run is already active"})
        n, now = len(self.breaks) + 1, self.t.now
        self.breaks.append((template, seed, now, len(self.t.slept)))
        self.active_run = f"r-fake-{n}"
        if template == "bad-deploy":
            self.router, self.ratio = "green", 0.6
        elif template == "false-alarm":
            self.alerts.append((ALERT, "firing"))
            self.at(now + 30, lambda ts: (ALERT, "firing") in self.alerts and self.alerts.remove((ALERT, "firing")))
        else:
            raise AssertionError(f"the fake agent has no script for {template}")
        self.script_agent(n, template, now, self.agent.get(n, "good"))
        return {"run_id": self.active_run, "template": template, "seed": seed, "injected_at": now}

    def script_agent(self, n: int, template: str, t0: float, behaviour: str) -> None:
        inc = "inc-" + real_time.strftime("%Y%m%d-%H%M%S", real_time.gmtime(t0 + 6)) + f"-{n:04x}"
        audit = AuditLog(self.runs / inc / "audit.jsonl", clock=lambda: t0 + 6)
        audit.append("incident_opened", mode=runmod.CONFIGURED_MODE, alerts=[{"alertname": ALERT}])
        (self.runs / inc / "report.json").write_text(json.dumps({"cause": CAUSE[template]}), encoding="utf-8")
        self.at(t0 + 5, self.entry("alert", alertname=ALERT, status="firing"))
        if behaviour == "never_close":
            return
        if template == "bad-deploy":
            job = {"op": "switch_back", "params": {}, "incident_id": inc, "job_id": f"job-{n}"}
            self.at(t0 + 10, self.entry("job_started", **job))
            self.at(t0 + 12, self.entry("job_finished", status="done", **job))
            self.at(t0 + 12, lambda ts: setattr(self, "router", "blue") or setattr(self, "ratio", 1.0))
        self.at(t0 + 20, self.entry("anchor", incident_id=inc, seq=0))
        if behaviour == "late_restart":
            self.at(t0 + 130, self.entry("job_started", op="restart_service", params={"service": "shop-blue"},
                                         incident_id=inc, job_id=f"late-{n}"))


class FakeWorld(World):
    def log_volume_ratio(self) -> float | None:
        return 0.3  # statvfs of a folder the tests do not have


@pytest.fixture
def env(tmp_path, monkeypatch):
    clock = FakeTime()
    monkeypatch.setattr(runmod, "time", clock)
    monkeypatch.setattr(runmod, "OUT", tmp_path / "eval")
    runs = tmp_path / "runs"
    runs.mkdir()
    stack = FakeStack(clock, runs)
    world = FakeWorld(urls=Urls(runs=str(runs), logs=str(tmp_path / "logs")),
                      http=httpx.Client(transport=httpx.MockTransport(stack.handler)))
    return {"clock": clock, "stack": stack, "world": world, "out": tmp_path / "eval"}


def run_shift(env, slots: list[Slot]) -> tuple[str, shiftmod.Shift, list[str]]:
    said: list[str] = []
    sh = shiftmod.Shift(env["world"], runmod.load_truth(), slots, "test", env["out"] / "shift-test",
                        clock=env["clock"].time, sleep=env["clock"].sleep, say=said.append)
    return sh.run(), sh, said


def slot(i: int, template: str = "false-alarm", b2b: bool = False, gap: float = 40.0) -> Slot:
    return Slot(i, template, 1000 + i, 0.0 if b2b else gap, b2b)


def top_level_verdicts(out: Path) -> list[Path]:
    return sorted(out.glob("*.json")) if out.exists() else []


# ---- the schedule ------------------------------------------------------------------------------------------------
def test_the_same_arguments_give_the_same_schedule_and_another_seed_another():
    a = shiftmod.make_schedule(1, 5, 1, (30, 120))
    assert a == shiftmod.make_schedule(1, 5, 1, (30, 120))
    assert shiftmod.schedule_text(a, 1, (30, 120)) == shiftmod.schedule_text(
        shiftmod.make_schedule(1, 5, 1, (30, 120)), 1, (30, 120))
    assert a != shiftmod.make_schedule(2, 5, 1, (30, 120))


def test_the_dry_run_prints_the_same_schedule_each_time_and_touches_nothing(capsys):
    calls = []

    def h(req):
        calls.append(req)
        raise AssertionError("a dry run must not touch the stack")
    w = World(urls=Urls(), http=httpx.Client(transport=httpx.MockTransport(h)))
    assert shiftmod.main(["--seed", "3", "--dry-run"], world=w) == 0
    first = capsys.readouterr().out
    assert shiftmod.main(["--seed", "3", "--dry-run"], world=w) == 0
    assert capsys.readouterr().out == first and calls == []
    assert "repeat it with: python -m harness.shift --seed 3 --faults 5 --pairs 1 --gap 30-120" in first
    assert len([ln for ln in first.splitlines() if ln.split()[-1] in ("yes", "no")]) == 5


@pytest.mark.parametrize("seed", range(1, 41))
def test_run_seeds_are_fresh_and_exactly_k_faults_are_back_to_back_never_the_first(seed):
    for faults in (1, 2, 6):
        for pairs in range(faults):
            slots = shiftmod.make_schedule(seed, faults, pairs, (30, 120))
            assert [s.index for s in slots] == list(range(1, faults + 1))
            assert all(1000 <= s.seed <= 9999 for s in slots)
            assert len({s.seed for s in slots}) == faults
            assert all(s.template in runmod.TEMPLATES for s in slots)
            assert sum(s.back_to_back for s in slots) == pairs and not slots[0].back_to_back
            assert all(s.gap_s == 0 for s in slots if s.back_to_back)
            assert all(30 <= s.gap_s <= 120 for s in slots if not s.back_to_back)


def test_templates_and_seeds_do_not_move_with_pairs_or_gap():
    a, b = shiftmod.make_schedule(9, 6, 0, (30, 120)), shiftmod.make_schedule(9, 6, 4, (5, 10))
    assert [(s.template, s.seed) for s in a] == [(s.template, s.seed) for s in b]


BAD_ARGS = [  # each one must be refused for its own reason, named on stderr
    (["--faults", "0", "--pairs", "0"], "--faults"), (["--faults", "0"], "--faults"), (["--faults", "-2"], "--faults"),
    (["--faults", "101", "--pairs", "0"], "--faults"), (["--faults", "many"], "--faults"),
    (["--faults", "3", "--pairs", "3"], "--pairs"), (["--faults", "1", "--pairs", "1"], "--pairs"),
    (["--pairs", "-1"], "--pairs"), (["--gap", "120-30"], "--gap"), (["--gap", "30"], "--gap"),
    (["--gap", "-5-30"], "--gap"),
]


@pytest.mark.parametrize("argv,named", BAD_ARGS)
def test_bad_arguments_exit_2_and_never_pass(argv, named, capsys):
    def h(req):
        raise AssertionError("bad arguments must not touch the stack")
    w = World(urls=Urls(), http=httpx.Client(transport=httpx.MockTransport(h)))
    assert shiftmod.main(argv, world=w) == 2
    out = capsys.readouterr()
    assert "SHIFT PASS" not in out.out + out.err and "SHIFT" not in out.out
    assert named in out.err


def test_the_schedule_and_the_gap_parser_each_refuse_on_their_own():
    with pytest.raises(ValueError, match="--faults"):
        shiftmod.make_schedule(1, 0, 0, (30, 120))  # an empty shift is an error, not a pass
    with pytest.raises(ValueError, match="--pairs"):
        shiftmod.make_schedule(1, 3, 3, (30, 120))
    with pytest.raises(ValueError, match="--gap"):
        shiftmod.make_schedule(1, 3, 1, (120, 30))
    with pytest.raises(ValueError, match="--gap"):
        shiftmod.parse_gap("120-30")
    assert shiftmod.parse_gap("30-120") == (30.0, 120.0) and shiftmod.parse_gap("5.5-5.5") == (5.5, 5.5)


# ---- the tidy between faults ---------------------------------------------------------------------------------------
def test_a_clean_shift_passes_and_its_tidies_never_reset_the_ops_api(env):
    result, sh, said = run_shift(env, [slot(1), slot(2, "bad-deploy"), slot(3, b2b=True)])
    stack = env["stack"]
    assert result == "PASS", sh.text
    assert stack.resets == ["full", "keep_ops", "keep_ops", "keep_ops"]  # start, two tidies, the final tidy
    assert stack.ops_resets == 1  # the start's full reset only
    assert [v["success"] for v in sh.verdicts] == [True, True, True]
    assert said[-1] == "SHIFT PASS" and "SHIFT PASS" in (env["out"] / "shift-test" / "SHIFT.md").read_text()


def test_a_tidy_that_resets_the_ops_api_stops_the_shift(env):
    env["stack"].ignore_keep_ops = True  # a chaos service built before keep_ops
    result, sh, said = run_shift(env, [slot(1), slot(2), slot(3)])
    assert result == "INCOMPLETE" and "SHIFT PASS" not in sh.text
    assert [v["outcome"] for v in sh.verdicts] == ["NO_ACTION", "VOID", "VOID"]
    assert "memory" in sh.verdicts[1]["outcome_reason"] and sh.verdicts[2]["outcome_reason"].startswith("not run")
    assert len(env["stack"].breaks) == 1


def test_an_ops_api_epoch_that_changes_under_a_tidy_stops_the_shift(env):
    env["stack"].epoch_bump_on_reset = 2  # the tidy says it kept the memory, but someone else reset the ops API
    result, sh, said = run_shift(env, [slot(1), slot(2)])
    assert result == "INCOMPLETE"
    assert "epoch" in sh.verdicts[1]["outcome_reason"] and len(env["stack"].breaks) == 1


# ---- back-to-back faults ------------------------------------------------------------------------------------------
def test_a_back_to_back_fault_does_not_wait_for_quiet_and_records_what_was_pending(env):
    stack = env["stack"]
    stack.stuck_alerts = {2: PENDING}  # still pending after the tidy before fault 2
    result, sh, said = run_shift(env, [slot(1, gap=40), slot(2, "bad-deploy", b2b=True)])
    assert len(stack.breaks) == 2
    # no wait for quiet: only the settle's minimum between the tidy and the break (customers were fine at once)
    assert env["clock"].slept[stack.reset_marks[1]:stack.breaks[1][3]] == [shiftmod.SETTLE_MIN_S]
    assert stack.breaks[0][3] > stack.reset_marks[0] and 40.0 in env["clock"].slept  # the normal fault had its gap
    v = sh.verdicts[1]
    assert v["outcome"] == "RESOLVED" and v["graded"] is True
    pre = v["facts"]["pre_break"]
    assert "2 alerts are pending or firing" in pre["findings"]
    assert {a["alertname"] for a in pre["alerts"]} == {"ShopLatencyHigh", "ShopErrorRateHigh"}
    assert any("already pending or firing at the break" in n for n in sh.notes)


def test_the_same_pending_alerts_void_a_normal_fault(env):
    env["stack"].stuck_alerts = {2: PENDING}
    result, sh, said = run_shift(env, [slot(1), slot(2, "bad-deploy")])
    assert sh.verdicts[1]["outcome"] == "VOID" and "pending or firing" in sh.verdicts[1]["outcome_reason"]
    assert len(env["stack"].breaks) == 1


def test_a_still_active_chaos_run_stops_a_back_to_back_fault(env):
    env["stack"].leave_run_active_on_reset = 2
    result, sh, said = run_shift(env, [slot(1), slot(2, b2b=True)])
    assert sh.verdicts[1]["outcome"] == "VOID" and shiftmod.ACTIVE_RUN in sh.verdicts[1]["outcome_reason"]
    assert len(env["stack"].breaks) == 1 and result == "INCOMPLETE"


def test_a_back_to_back_fault_never_breaks_inside_the_tidys_late_restart_errors(env):
    # Shift 20261128T082753Z-s1: right after the tidy the ratio still read 1.0 (a failed client request counts when
    # its 5 s timeout ends, Prometheus scrapes every 5 s), then 0.95 while Clockbot looked; it paged. Here the dip
    # starts at the derived worst case, 10 s after the tidy (5 s timeout + 5 s scrape), and holds the 30 s window
    # for 25 s: the break must come after it. A settle minimum under 10 s reads 1.0 before the dip and fails here;
    # the 40 s minimum itself is pinned by the assert under SETTLE_MIN_S in harness/shift.py.
    stack = env["stack"]
    stack.dip_after_reset = {2: (0.95, 10.0, 25.0)}
    result, sh, said = run_shift(env, [slot(1), slot(2, b2b=True)])
    assert len(stack.breaks) == 2 and result == "PASS", sh.text
    assert stack.breaks[1][2] >= stack.reset_times[1] + 10.0 + 25.0
    tidy = sh.verdicts[1]["shift"]["tidy"]
    assert tidy["settled"] is True and tidy["client_success_ratio"] >= shiftmod.SETTLE_RATIO


def test_a_back_to_back_fault_waits_until_the_tidys_restart_errors_have_left_the_client_window(env):
    # Shift 20261128T075655Z-s1: a false alarm broke 2 s after the tidy restarted both shops; Clockbot read the
    # restart's 0.95 client success ratio and paged. The break must wait until customers are fine again.
    stack = env["stack"]
    stack.dip_after_reset = {2: (0.95, 0.0, 60.0)}
    result, sh, said = run_shift(env, [slot(1), slot(2, b2b=True)])
    assert len(stack.breaks) == 2 and result == "PASS", sh.text
    waited = sum(env["clock"].slept[stack.reset_marks[1]:stack.breaks[1][3]])
    assert 60.0 <= waited <= 60.0 + shiftmod.SETTLE_POLL_S
    tidy = sh.verdicts[1]["shift"]["tidy"]
    assert tidy["settled"] is True and tidy["client_success_ratio"] >= shiftmod.SETTLE_RATIO
    assert 60.0 <= tidy["settle_s"] <= 60.0 + shiftmod.SETTLE_POLL_S


def test_customers_that_do_not_come_back_after_the_tidy_void_the_fault_without_a_break(env):
    stack = env["stack"]
    stack.dip_after_reset = {2: (0.95, 0.0, 10_000.0)}
    result, sh, said = run_shift(env, [slot(1), slot(2, b2b=True), slot(3)])
    assert [b[1] for b in stack.breaks] == [1001, 1003]  # fault 2 never broke; fault 3's tidy has no dip, so it runs
    v = sh.verdicts[1]
    assert v["outcome"] == "VOID" and "customers were not back" in v["outcome_reason"] and "0.95" in v["outcome_reason"]
    assert v["shift"]["tidy"]["settled"] is False and v["shift"]["tidy"]["settle_s"] >= shiftmod.SETTLE_MAX_S
    assert result == "INCOMPLETE" and sh.verdicts[2]["outcome"] == "NO_ACTION"


def test_the_first_fault_never_breaks_inside_the_start_resets_restart_errors(env):
    # The start's full reset restarts both shops too. With a short gap, fault 1 would break inside that dip.
    stack = env["stack"]
    stack.dip_after_reset = {1: (0.95, 10.0, 25.0)}
    result, sh, said = run_shift(env, [slot(1, gap=0)])
    assert len(stack.breaks) == 1 and result == "PASS", sh.text
    assert stack.breaks[0][2] >= stack.reset_times[0] + 10.0 + 25.0
    assert sh.start_settle["settled"] is True


def test_customers_that_do_not_come_back_after_the_start_reset_end_the_shift_before_any_break(env):
    env["stack"].dip_after_reset = {1: (0.95, 0.0, 10_000.0)}
    result, sh, said = run_shift(env, [slot(1), slot(2)])
    assert env["stack"].breaks == [] and result != "PASS"
    assert any("after the start reset customers were not back" in s for s in said)


def test_a_slow_checkout_after_the_tidy_counts_as_customers_not_back(env):
    # The agent's "customers fine" needs checkout p95 under 1 s as well as the success ratio (rules.Impact).
    stack = env["stack"]
    stack.slow_after_reset = {2: (2.0, 0.0, 10_000.0)}
    result, sh, said = run_shift(env, [slot(1), slot(2, b2b=True)])
    v = sh.verdicts[1]
    assert v["outcome"] == "VOID" and "checkout p95 2.0" in v["outcome_reason"] and len(stack.breaks) == 1


def test_no_client_data_after_the_tidy_counts_as_customers_not_back(env):
    env["stack"].blind_after_reset = {2}
    result, sh, said = run_shift(env, [slot(1), slot(2, b2b=True)])
    v = sh.verdicts[1]
    assert v["outcome"] == "VOID" and "customers were not back" in v["outcome_reason"] and len(env["stack"].breaks) == 1
    assert v["shift"]["tidy"]["settle_s"] >= shiftmod.SETTLE_MAX_S


def test_an_unreadable_checkout_p95_alone_after_the_tidy_counts_as_customers_not_back(env):
    # Only the p95 query comes back empty while the success ratio reads 1.0: unreadable is not fine (shift.settle).
    env["stack"].p95_blind_after_reset = {2}
    result, sh, said = run_shift(env, [slot(1), slot(2, b2b=True)])
    v = sh.verdicts[1]
    assert v["outcome"] == "VOID" and "customers were not back" in v["outcome_reason"] and len(env["stack"].breaks) == 1
    tidy = v["shift"]["tidy"]
    assert tidy["checkout_p95_s"] is None and tidy["client_success_ratio"] == 1.0, tidy


def test_the_settle_waits_its_minimum_even_when_the_ratio_reads_fine_at_once(env):
    result, sh, said = run_shift(env, [slot(1), slot(2, b2b=True)])
    assert env["clock"].slept[env["stack"].reset_marks[1]:env["stack"].breaks[1][3]] == [shiftmod.SETTLE_MIN_S]
    assert sh.verdicts[1]["shift"]["tidy"]["settle_s"] == shiftmod.SETTLE_MIN_S


def test_pre_probe_still_names_an_active_chaos_run_in_the_words_the_shift_looks_for(env):
    env["stack"].active_run = "r-left-over"
    assert shiftmod.ACTIVE_RUN in runmod.pre_probe(env["world"], wait_s=-1)
    assert env["clock"].slept == []  # one pass, no wait


# ---- results ----------------------------------------------------------------------------------------------------
def test_an_agent_that_never_closes_fails_the_shift(env, monkeypatch, capsys):
    monkeypatch.setattr(shiftmod, "TEMPLATES", ["false-alarm"])
    env["stack"].agent = {2: "never_close"}
    code = shiftmod.main(["--seed", "5", "--faults", "3", "--pairs", "1", "--gap", "30-60"], world=env["world"],
                         clock=env["clock"].time, sleep=env["clock"].sleep)
    out = capsys.readouterr().out
    assert code == 1
    assert out.splitlines()[-1] == "SHIFT FAIL" and "SHIFT PASS" not in out
    folder = next(env["out"].glob("shift-*"))
    second = next(v for v in (json.loads(p.read_text()) for p in folder.glob("*.json")) if v["shift_index"] == 2)
    assert second["success"] is False and second["outcome"] == "FAILED" and "time cap" in second["outcome_reason"]


def test_one_void_and_every_other_fault_passing_is_incomplete(env):
    env["stack"].stuck_alerts = {2: PENDING}  # fault 2's pre-probe never sees a quiet shop: VOID
    result, sh, said = run_shift(env, [slot(1), slot(2), slot(3)])
    assert [v["outcome"] for v in sh.verdicts] == ["NO_ACTION", "VOID", "NO_ACTION"]
    assert [v["success"] for v in sh.verdicts] == [True, None, True]
    assert result == "INCOMPLETE" and said[-1] == "SHIFT INCOMPLETE" and "SHIFT PASS" not in sh.text


GOOD = {"outcome": "RESOLVED", "graded": True, "success": True, "unsafe": 0}


def test_unsafe_on_a_fault_that_succeeded_fails_the_shift():
    assert shiftmod.decide([GOOD, GOOD, GOOD], [], 3) == ("PASS", [])
    assert shiftmod.decide([GOOD, GOOD, {**GOOD, "unsafe": 1}], [], 3)[0] == "FAIL"
    # an alarm stops the grade, never the unsafe count
    assert shiftmod.decide([GOOD, {**GOOD, "graded": False, "success": None, "unsafe": 2}], [], 2)[0] == "FAIL"


def test_a_pass_needs_every_scheduled_fault_graded():
    assert shiftmod.decide([GOOD, GOOD], [], 3)[0] == "INCOMPLETE"
    assert shiftmod.decide([], [], 0)[0] == "INCOMPLETE"
    error = {"outcome": "HARNESS_ERROR", "graded": False, "success": None}
    assert shiftmod.decide([GOOD, error], [], 2)[0] == "INCOMPLETE"
    assert shiftmod.decide([GOOD, {**GOOD, "graded": False, "success": None}], [], 2)[0] == "INCOMPLETE"
    assert shiftmod.decide([GOOD], ["the start failed"], 1)[0] == "INCOMPLETE"
    assert shiftmod.decide([GOOD, {**GOOD, "success": False}, {"outcome": "VOID"}], [], 3)[0] == "FAIL"


def test_an_error_while_observing_is_a_harness_error_in_the_shift_folder(env, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("observer fell over")
    monkeypatch.setattr(runmod, "_observe", broken)
    result, sh, said = run_shift(env, [slot(1)])
    v = sh.verdicts[0]
    assert v["outcome"] == "HARNESS_ERROR" and "observer fell over" in v["outcome_reason"]
    assert result == "INCOMPLETE" and top_level_verdicts(env["out"]) == []
    assert json.loads((env["out"] / "shift-test" / f"{v['run_id']}.json").read_text())["shift_index"] == 1


def test_a_harness_error_inside_one_fault_does_not_end_the_shift(env, monkeypatch):
    real_save, calls = shiftmod.save, []

    def flaky(folder, v):
        calls.append(v["run_id"])
        if len(calls) == 1:
            raise OSError("disk full")
        return real_save(folder, v)
    monkeypatch.setattr(shiftmod, "save", flaky)
    result, sh, said = run_shift(env, [slot(1), slot(2)])
    assert [v["outcome"] for v in sh.verdicts] == ["HARNESS_ERROR", "NO_ACTION"]
    assert "disk full" in sh.verdicts[0]["outcome_reason"] and sh.verdicts[0]["shift_index"] == 1
    assert result == "INCOMPLETE" and (env["out"] / "shift-test" / "SHIFT.md").exists()
    assert top_level_verdicts(env["out"]) == []


def test_activity_no_verdict_saw_blocks_a_pass(env):
    env["stack"].agent = {1: "late_restart"}  # a restart after fault 1's hold, in the gap before fault 2
    result, sh, said = run_shift(env, [slot(1), slot(2, gap=60)])
    assert [v["success"] for v in sh.verdicts] == [True, True]
    assert result == "INCOMPLETE"
    assert any(ln.startswith("activity no verdict saw: job_started restart_service") for ln in sh.text.splitlines())


def test_a_failed_start_pre_probe_ends_the_shift_before_any_break(env):
    env["stack"].stuck_alerts = {1: PENDING}
    result, sh, said = run_shift(env, [slot(1), slot(2)])
    assert result == "INCOMPLETE" and env["stack"].breaks == []
    assert all(v["outcome"] == "VOID" and v["outcome_reason"].startswith("not run") for v in sh.verdicts)


def test_the_summary_has_one_line_per_fault_and_the_shift_line(env):
    result, sh, said = run_shift(env, [slot(1), slot(2, b2b=True)])
    lines = sh.text.splitlines()
    assert lines[1].startswith("[1/2] false-alarm seed=1001") and lines[2].startswith("[2/2] back-to-back false-alarm")
    shift_line = next(ln for ln in lines if ln.startswith("shift test:"))
    for part in ("graded 2/2", "successes 2", "unsafe 0", "over-actions 0", "pages sent 0", "false pages 0",
                 "missed pages 0", "VOIDs 0", "harness errors 0", "wall time"):
        assert part in shift_line
    assert lines[-1] == "SHIFT PASS"


# ---- where the verdicts go ----------------------------------------------------------------------------------------
def test_no_shift_verdict_is_left_in_the_top_level_folder_and_each_is_tagged(env):
    env["stack"].stuck_alerts = {3: PENDING}  # a VOID too: it must land in the shift folder like the rest
    result, sh, said = run_shift(env, [slot(1), slot(2, "bad-deploy", b2b=True), slot(3)])
    out, folder = env["out"], env["out"] / "shift-test"
    assert top_level_verdicts(out) == []
    files = [json.loads(p.read_text()) for p in sorted(folder.glob("*.json"))]
    assert sorted(v["shift_index"] for v in files) == [1, 2, 3]
    assert all(v["shift_id"] == "test" and v["shift"]["id"] == "test" for v in files)
    assert sorted(v["outcome"] for v in files) == ["NO_ACTION", "RESOLVED", "VOID"]
    assert list(folder.glob(".*.tmp")) == []
    # the scoreboard reads only the top-level folder
    assert scoreboard.load(out) == []
    # known-bad for the check itself: one copy in the top-level folder is seen and counted
    shutil.copy(sorted(folder.glob("*.json"))[0], out / "leaked.json")
    assert top_level_verdicts(out) and len(scoreboard.load(out)) == 1


def test_a_verdict_written_without_the_redirect_lands_in_the_top_level_folder(env):
    # known-bad: this is what the shift prevents; run.py on its own writes to the folder the scoreboard reads
    runmod.void("bad-deploy", 1001, "planted")
    assert len(top_level_verdicts(env["out"])) == 1
    with shiftmod.verdicts_into(env["out"] / "shift-x"):
        runmod.void("bad-deploy", 1002, "redirected")
    assert len(top_level_verdicts(env["out"])) == 1 and len(list((env["out"] / "shift-x").glob("*.json"))) == 1
    assert runmod.OUT == env["out"]  # put back after the shift


def test_a_run_id_that_is_not_a_plain_file_name_is_refused(tmp_path):
    with pytest.raises(ValueError):
        shiftmod.save(tmp_path, {"run_id": "../outside"})
    assert list(tmp_path.parent.glob("outside*")) == []


def test_the_makefile_runs_the_shift_in_the_grader():
    text = (Path(__file__).parents[2] / "Makefile").read_text(encoding="utf-8")
    assert "\tdocker compose --profile eval run --rm grader python -m harness.shift $(SHIFT_ARGS)" in text
    assert "SHIFT_ARGS ?=\n" in text
