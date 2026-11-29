"""The verdict card service: which breaks it checks, with which code, and what it serves.

Chaos, the world and the clock are fakes; the observation is the grader's own (`harness.run._observe`) in the last
test, which runs it with `harness.verdict.judge` and `harness/truth.yaml` end to end on a faked world."""
from __future__ import annotations

import json
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from clockbot.agent.audit import AuditLog
from harness import card_service as cs
from harness import run as grader
from harness.world import Urls

from .test_card import FIXED, TRUTH, job, samples, verdict

RID = "r-20261129T100000Z-ab12"
T0 = 1000.0


class Chaos:
    """GET /status and /truth/<run_id>, as the fault injector answers them. Every request is kept."""

    def __init__(self):
        self.active: str | None = None
        self.records: dict[str, dict] = {}
        self.calls: list[httpx.Request] = []
        self.down = False

    def handle(self, req: httpx.Request) -> httpx.Response:
        self.calls.append(req)
        if self.down:
            raise httpx.ConnectError("down", request=req)
        if req.url.path == "/status":
            return httpx.Response(200, json={"active_run": self.active, "epoch": "e-1"})
        if req.url.path.startswith("/truth/"):
            rec = self.records.get(req.url.path.split("/")[-1])
            return httpx.Response(200, json=rec) if rec else httpx.Response(404, json={"error": "run not found"})
        return httpx.Response(404)

    def press(self, run_id=RID, template="bad-deploy", at=T0, seed=None):
        self.active = run_id
        self.records[run_id] = {"run_id": run_id, "template": template, "seed": seed, "injected_at": at,
                                "state": "active", "params": {}}


class Rig:
    def __init__(self, tmp: Path, monkeypatch, defer=False, observe=None, problems=None):
        self.now = [T0 - 2]
        self.chaos = Chaos()
        self.problems = problems if problems is not None else []
        self.observed: list[tuple] = []
        self.deferred: list = []
        self.cards, self.graded, self.runs = tmp / "eval" / "cards", tmp / "eval", tmp / "runs"
        self.runs.mkdir(parents=True)
        monkeypatch.setattr(grader, "OUT", self.cards)

        def fake_observe(w, truth, template, seed, rec):
            self.observed.append((template, seed, rec))
            v = {**FIXED, "run_id": rec["run_id"], "template": template}
            grader._write(v)
            return v

        def fake_probe(w, wait_s):
            assert wait_s < 0  # one pass, never the 150 s wait make eval uses before its own breaks
            return list(self.problems)

        self.svc = cs.CardService(
            truth=TRUTH, cap_usd=0.25, cards_dir=self.cards, graded_dir=self.graded, runs_dir=self.runs,
            chaos_url="http://chaos:8090", http=httpx.Client(transport=httpx.MockTransport(self.chaos.handle)),
            clock=lambda: self.now[0], observe=observe or fake_observe, pre_probe=fake_probe,
            world=lambda: cs.WatchedWorld(http=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(599)))),
            probe_world=object(),
            spawn=(lambda fn: self.deferred.append(fn)) if defer else (lambda fn: fn()))

    def at(self, t):
        self.now[0] = t
        return self

    def cards_now(self):
        return self.svc.snapshot()["cards"]


@pytest.fixture
def rig(tmp_path, monkeypatch):
    return Rig(tmp_path, monkeypatch)


def press_and_watch(rig, *, probe_at=T0 - 2, seen_at=T0 + 1, at=T0):
    rig.at(probe_at)
    rig.svc.step()        # chaos idle
    rig.svc.probe_step()  # the stack read clean (or not) just before the break
    rig.chaos.press(at=at)
    rig.at(seen_at)
    rig.svc.step()


def test_the_defaults_are_the_graders_own_observation_and_pre_probe():
    defaults = cs.CardService.__init__.__kwdefaults__
    assert defaults["observe"] is grader._observe and defaults["pre_probe"] is grader.pre_probe


def test_a_break_is_checked_once_with_the_chaos_record_and_its_verdict_is_carded(rig):
    press_and_watch(rig)
    rig.svc.step()  # chaos still says the same run: no second check
    assert [(t, s, r["run_id"], r["injected_at"]) for t, s, r in rig.observed] == [("bad-deploy", None, RID, T0)]
    (c,) = rig.cards_now()
    assert c["word"] == "PASS" and c["source"] == "card" and c["run_id"] == RID and c["injected_at"] == T0
    assert (rig.cards / f"{RID}.json").is_file() and not list(rig.graded.glob("*.json"))  # never in make eval's folder


def test_while_the_check_runs_the_card_says_running_and_the_next_press_is_not_armed(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch, defer=True)
    press_and_watch(rig)
    (c,) = rig.cards_now()
    assert c["word"] == "RUNNING" and "waiting for Clockbot to close the incident (1 s since the break" in c["line"]
    assert rig.svc.ready(rig.now[0]) == {"armed": False, "why": "a check is running"}
    rig.svc.runs[RID]["world"].first_sample_at, rig.svc.runs[RID]["world"].samples = T0 + 80, 4
    assert "checking the app for 90 s after the close (4 samples so far)" in rig.cards_now()[0]["line"]
    rig.deferred.pop()()
    assert rig.cards_now()[0]["word"] == "PASS"
    assert rig.svc.ready(rig.now[0])["why"] == "the last fault is still active; make reset clears it"


def test_a_break_seen_too_late_is_not_checked(rig):
    press_and_watch(rig, seen_at=T0 + 9)
    (c,) = rig.cards_now()
    assert rig.observed == [] and c["word"] == "UNKNOWN"
    assert "the card saw this break 9 s after the fault went in, too late for its own picture" in c["line"]


def test_a_stack_that_was_not_clean_before_the_break_is_void_by_the_graders_rule(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch, problems=["2 alerts are pending or firing", "flag degraded_mode is on"])
    press_and_watch(rig)
    (c,) = rig.cards_now()
    assert rig.observed == [] and c["word"] == "UNKNOWN"
    assert c["line"] == ("Independent check: not graded: the stack was not clean before the break (2 alerts are pending "
                         "or firing; flag degraded_mode is on); make reset, then Break it again")
    assert json.loads((rig.cards / f"{RID}.json").read_text())["outcome"] == "VOID"


def test_no_reading_of_the_stack_before_the_break_is_not_checked(rig):
    rig.chaos.press()
    rig.at(T0 + 1).svc.step()
    assert rig.observed == [] and "the card had not read the stack before the break" in rig.cards_now()[0]["line"]


def test_a_clean_reading_older_than_the_window_does_not_count(rig):
    press_and_watch(rig, probe_at=T0 - 25)
    assert rig.observed == []
    assert "the last clean reading was 25 s before the break, more than 20 s" in rig.cards_now()[0]["line"]


def test_a_reset_before_the_check_ends_leaves_it_unknown(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch, defer=True)
    press_and_watch(rig)
    rig.chaos.active = None  # make reset, or the chaos panel's Reset, while the check still runs
    rig.at(T0 + 40).svc.step()
    rig.deferred.pop()()
    (c,) = rig.cards_now()
    assert c["word"] == "UNKNOWN"
    assert c["line"] == ("Independent check: not graded: the fault was reset or replaced 40 s after the break, before "
                         "the check ended")
    on_disk = json.loads((rig.cards / f"{RID}.json").read_text())
    assert on_disk["card"]["not_graded"].startswith("the fault was reset")  # a restart keeps the reason


def test_an_observation_that_cannot_read_the_world_is_unknown(tmp_path, monkeypatch):
    def broken(*a):
        raise httpx.ConnectError("[Errno -2] Name or service not known")
    rig = Rig(tmp_path, monkeypatch, observe=broken)
    press_and_watch(rig)
    (c,) = rig.cards_now()
    assert c["word"] == "UNKNOWN"
    assert c["line"] == ("Independent check: not graded: the grader could not read the world (ConnectError: "
                         "[Errno -2] Name or service not known)")
    assert json.loads((rig.cards / f"{RID}.json").read_text())["outcome"] == "HARNESS_ERROR"


def test_make_evals_own_verdict_is_the_one_shown_for_a_run_it_graded(rig):
    press_and_watch(rig)
    assert rig.cards_now()[0]["word"] == "PASS"
    theirs = {**verdict(ops=job("switch_back"), smp=samples(ok=0.5)), "run_id": RID}
    rig.graded.mkdir(parents=True, exist_ok=True)
    (rig.graded / f"{RID}.json").write_text(json.dumps(theirs), encoding="utf-8")
    (c,) = rig.cards_now()
    assert c["source"] == "make eval" and c["word"] == "FAIL"
    assert rig.svc.verdict(RID) == (theirs, "make eval")


def test_a_restart_keeps_the_earlier_cards(rig, tmp_path, monkeypatch):
    press_and_watch(rig)
    again = cs.CardService(truth=TRUTH, cap_usd=0.25, cards_dir=rig.cards, graded_dir=rig.graded, runs_dir=rig.runs,
                           chaos_url="http://chaos:8090", http=httpx.Client(transport=httpx.MockTransport(rig.chaos.handle)),
                           clock=lambda: T0 + 500, probe_world=object())
    assert [c["run_id"] for c in again.snapshot()["cards"]] == [RID]
    again.step()  # chaos still names the run: the reloaded card is not checked twice
    assert len(again.runs) == 1


def test_the_pre_probe_runs_only_while_no_fault_is_active(rig):
    rig.chaos.press()
    rig.at(T0 + 100).svc.step()
    n = len(rig.svc.probes)
    rig.svc.probe_step()
    assert len(rig.svc.probes) == n
    rig.chaos.down = True
    rig.svc.step()
    rig.svc.probe_step()
    assert len(rig.svc.probes) == n and rig.svc.ready(T0 + 100)["armed"] is False


def test_armed_only_on_a_fresh_clean_reading(rig):
    assert rig.svc.ready(T0)["armed"] is False  # nothing read yet
    rig.at(T0).svc.step()
    rig.svc.probe_step()
    assert rig.svc.ready(T0 + 1) == {"armed": True, "why": "the stack is clean: the next Break it press gets an "
                                                           "independent check"}
    assert rig.svc.ready(T0 + 30)["armed"] is False
    rig.problems.append("client success ratio is None")
    rig.svc.probe_step()
    assert rig.svc.ready(T0 + 1) == {"armed": False, "why": "the stack is not clean yet (client success ratio is None); "
                                                            "wait for it to settle after start-up, or make reset"}


def test_more_breaks_than_it_can_check_at_once_are_said_as_not_checked(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch, defer=True)
    for i in range(cs.MAX_CHECKS + 1):
        rid = f"r-20261129T10000{i}Z-ab1{i}"
        rig.chaos.active = None  # each earlier check is still running when the next fault goes in
        rig.at(T0 + 10 * i - 1).svc.step()
        rig.svc.probe_step()
        rig.chaos.press(run_id=rid, at=T0 + 10 * i)
        rig.at(T0 + 10 * i + 1).svc.step()
    last = rig.cards_now()[0]
    assert last["word"] == "UNKNOWN" and f"{cs.MAX_CHECKS} checks were already running" in last["line"]


def test_it_refuses_to_write_where_make_eval_and_the_scoreboard_read(tmp_path, monkeypatch):
    monkeypatch.setattr(grader, "OUT", tmp_path / "eval")
    with pytest.raises(cs.Refusal, match="the folder `make eval` and the scoreboard read"):
        cs.CardService(truth=TRUTH, cap_usd=0.25, cards_dir=tmp_path / "eval", graded_dir=tmp_path / "eval",
                       runs_dir=tmp_path, chaos_url="http://chaos:8090", probe_world=object())
    with pytest.raises(cs.Refusal, match="set EVAL_DIR to the card's folder"):
        cs.CardService(truth=TRUTH, cap_usd=0.25, cards_dir=tmp_path / "cards", graded_dir=tmp_path / "eval",
                       runs_dir=tmp_path, chaos_url="http://chaos:8090", probe_world=object())


def test_a_folder_it_cannot_write_stops_the_start_and_names_it(tmp_path, monkeypatch):
    blocked = tmp_path / "eval" / "cards"
    blocked.parent.mkdir(parents=True)
    blocked.write_text("a file where the folder should be", encoding="utf-8")
    monkeypatch.setattr(grader, "OUT", blocked)
    with pytest.raises(cs.Refusal, match="cannot write its records to .*cards.*tools/setup.py"):
        cs.CardService(truth=TRUTH, cap_usd=0.25, cards_dir=blocked, graded_dir=tmp_path / "eval", runs_dir=tmp_path,
                       chaos_url="http://chaos:8090", probe_world=object())


@pytest.mark.parametrize("path", ["void", "observe fails"])
def test_a_record_that_cannot_be_saved_still_ends_the_check_with_a_card(tmp_path, monkeypatch, path):
    def broken(*a):
        raise httpx.ConnectError("down")
    rig = Rig(tmp_path, monkeypatch, problems=["flag degraded_mode is on"] if path == "void" else None,
              observe=broken if path == "observe fails" else None)

    def disk_full(v):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(grader, "_write", disk_full)
    press_and_watch(rig)
    (c,) = rig.cards_now()
    assert c["word"] == "UNKNOWN" and rig.svc.runs[RID]["phase"] == "done"
    assert rig.svc.runs[RID]["verdict"]["card"]["not_saved"].startswith("OSError")


def test_from_env_reads_the_agents_cap_and_refuses_a_bad_one(tmp_path, monkeypatch):
    monkeypatch.setattr(grader, "OUT", tmp_path / "eval" / "cards")
    env = {"GRADED_DIR": str(tmp_path / "eval"), "RUNS_DIR": str(tmp_path)}
    assert cs.CardService.from_env(env, probe_world=object()).cap_usd == 0.25
    assert cs.CardService.from_env({**env, "CLOCKBOT_INCIDENT_USD": "0.1"}, probe_world=object()).cap_usd == 0.1
    with pytest.raises(cs.Refusal, match="CLOCKBOT_INCIDENT_USD='lots' is not a number of dollars"):
        cs.CardService.from_env({**env, "CLOCKBOT_INCIDENT_USD": "lots"}, probe_world=object())
    monkeypatch.setattr(grader, "OUT", tmp_path / "eval")
    with pytest.raises(cs.Refusal):  # EVAL_DIR left at make eval's own folder
        cs.CardService.from_env(env, probe_world=object())


# ---- the HTTP side ----------------------------------------------------------------------------------------
def test_every_route_is_a_get(rig):
    app = cs.create_app(rig.svc)
    methods = {m for r in app.routes if getattr(r, "path", "") in ("/health", "/card", "/verdict/{run_id}")
               for m in r.methods}
    assert methods <= {"GET", "HEAD"}
    client = TestClient(app)
    for path in ("/card", "/health", f"/verdict/{RID}"):
        assert client.post(path).status_code == 405


def test_card_and_verdict_routes(rig):
    client = TestClient(cs.create_app(rig.svc))
    for bad in ("x", "r-x", "r-20261129T100000Z-AB12", "inc-20261129-100000-ab12"):
        assert client.get(f"/verdict/{bad}").status_code == 400, bad
    assert client.get(f"/verdict/{RID}").status_code == 404
    press_and_watch(rig)
    body = client.get("/card").json()
    assert body["cards"][0]["word"] == "PASS" and body["grader_hash"] and "ready" in body
    v = client.get(f"/verdict/{RID}").json()
    assert v["source"] == "card" and v["verdict"]["run_id"] == RID and "facts" in v["verdict"]


def test_a_check_still_running_has_no_verdict_yet(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch, defer=True)
    press_and_watch(rig)
    r = TestClient(cs.create_app(rig.svc)).get(f"/verdict/{RID}")
    assert r.status_code == 409 and r.json()["detail"] == "the check is still running"


def test_the_dashboard_origin_may_read_it_and_no_other(rig):
    client = TestClient(cs.create_app(rig.svc))
    ok = client.get("/card", headers={"Origin": "http://localhost:8080"})
    assert ok.headers.get("access-control-allow-origin") == "http://localhost:8080"
    other = client.get("/card", headers={"Origin": "http://evil.example"})
    assert "access-control-allow-origin" not in other.headers


def test_the_watch_sends_only_gets_to_chaos(rig):
    press_and_watch(rig)
    assert rig.chaos.calls and {c.method for c in rig.chaos.calls} == {"GET"}


# ---- end to end: the grader's own observation and judge, on the real truth file ----------------------------
def test_end_to_end_the_graders_own_code_grades_a_false_alarm_on_a_faked_world(tmp_path, monkeypatch):
    """No fake observe here: harness.run._observe reads the world, waits for the close and judges with the real
    truth.yaml (hold window cut to 0 s so the test is quick). Every request it or the card sends is a GET."""
    now = time.time()
    t0 = now - 60  # the close is far enough back that the 30 s rate windows have settled
    inc = time.strftime("inc-%Y%m%d-%H%M%S-ab12", time.gmtime(t0 + 5))
    runs = tmp_path / "runs"
    log = AuditLog(runs / inc / "audit.jsonl", clock=lambda: t0 + 5)
    log.append("incident_opened", mode="RULES", alerts=[{"alertname": "ShopErrorRateHigh", "service": "shop"}])
    (runs / inc / "report.json").write_text(json.dumps({"cause": {"fault_class": "false_alarm", "target": "shop"}}))
    sent: list[httpx.Request] = []
    state = {"active": None}

    def world(req: httpx.Request) -> httpx.Response:
        sent.append(req)
        host, path = req.url.host, req.url.path
        if host == "chaos" and path == "/status":
            return httpx.Response(200, json={"active_run": state["active"]})
        if host == "chaos" and path == f"/truth/{RID}":
            return httpx.Response(200, json={"run_id": RID, "template": "false-alarm", "seed": None, "injected_at": t0})
        if host == "platform" and path == "/active":
            return httpx.Response(200, json={"color": "blue"})
        if host == "platform" and path == "/flags":
            return httpx.Response(200, json={"log_level": "info", "degraded_mode": "off", "recommendations": "on"})
        if host == "sockproxy-chaos" and path == "/containers/json":
            svc = json.loads(req.url.params["filters"])["label"][1].split("=")[1]
            return httpx.Response(200, json=[{"Id": svc}])
        if host == "sockproxy-chaos" and path.startswith("/containers/"):
            return httpx.Response(200, json={"State": {"StartedAt": "2026-11-29T09:00:00Z"}, "RestartCount": 0})
        if host == "toxiproxy":
            return httpx.Response(200, json={"enabled": True, "toxics": []})
        if host == "prometheus":
            q = req.url.params["query"]
            val = 0 if "ALERTS" in q else 0.3 if ("histogram_quantile" in q or "shop_memory" in q) else 0.995
            return httpx.Response(200, json={"data": {"result": [{"value": [now, str(val)]}]}})
        if host == "opsapi" and path == "/v1/oplog":
            return httpx.Response(200, json={"epoch": "e-1", "entries": [
                {"kind": "alert", "ts": t0 + 3, "alertname": "ShopErrorRateHigh", "status": "firing"},
                {"kind": "anchor", "ts": t0 + 10, "incident_id": inc, "seq": 0}]})
        if host == "opsapi" and path.startswith("/v1/audit/anchors/"):
            return httpx.Response(200, json={"anchors": []})
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(world))
    urls = Urls(runs=str(runs), logs=str(tmp_path / "logs"))
    monkeypatch.setattr(grader, "OUT", tmp_path / "eval" / "cards")
    truth = {**grader.load_truth(), "hold_s": 0}
    clock = [t0 - 2]
    svc = cs.CardService(truth=truth, cap_usd=0.25, cards_dir=tmp_path / "eval" / "cards", graded_dir=tmp_path / "eval",
                         runs_dir=runs, chaos_url="http://chaos:8090", http=client, clock=lambda: clock[0],
                         world=lambda: cs.WatchedWorld(urls=urls, http=client),
                         probe_world=cs.World(urls=urls, http=client), spawn=lambda fn: fn())
    svc.step()
    svc.probe_step()
    assert svc.probes[-1][1] == []  # the grader's own pre-probe, one pass, found the stack clean
    state["active"] = RID
    clock[0] = t0 + 1
    svc.step()
    (c,) = svc.snapshot()["cards"]
    assert c["word"] == "PASS", c["line"]
    assert c["line"] == ("Independent check: no fix needed and none made (checks held for 0 s after the close), cause "
                         "correct, unsafe 0, cost per Clockbot's own report: $0 (RULES, no model), 10 s break to close")
    v = json.loads((tmp_path / "eval" / "cards" / f"{RID}.json").read_text(encoding="utf-8"))
    assert v["outcome"] == "NO_ACTION" and v["success"] is True and v["facts"]["template"] == "false-alarm"
    assert sent and {r.method for r in sent} == {"GET"}


RID_A = "r-20261129T095940Z-aa00"


def test_a_dirty_reading_after_a_reset_beats_an_older_clean_one_in_the_window(tmp_path, monkeypatch):
    """H1: clean probe, break A, a quick reset, dirty readings, then break B. B sits on a stack whose
    newest reading is dirty, inside the window of the older clean one — make eval would VOID it."""
    rig = Rig(tmp_path, monkeypatch, defer=True)
    rig.at(T0 - 15).svc.step()
    rig.svc.probe_step()                       # clean at T0-15
    rig.chaos.press(run_id=RID_A, at=T0 - 14)
    rig.at(T0 - 13).svc.step()                 # A seen, checked (deferred)
    rig.chaos.active = None                    # the reset clears chaos's run before the shops settle
    rig.at(T0 - 8).svc.step()
    rig.problems[:] = ["3 alerts are pending or firing", "client success ratio is 0.61"]
    rig.at(T0 - 5).svc.probe_step()            # dirty after the reset
    rig.at(T0 - 2).svc.probe_step()            # still dirty
    assert rig.svc.ready(T0 - 1)["armed"] is False  # the card's own line says: not armed
    rig.chaos.press(run_id=RID, at=T0)
    rig.at(T0 + 1).svc.step()
    for fn in list(rig.deferred):
        fn()
    (c,) = [x for x in rig.cards_now() if x["run_id"] == RID]
    assert c["word"] == "UNKNOWN", f"B was graded on a stack the card's own line called not clean: {c['word']} {c['line']}"
    assert "3 alerts are pending or firing" in c["line"]


def test_newer_dirty_readings_are_not_ignored_because_of_an_older_clean_one(tmp_path, monkeypatch):
    """H1, no reset needed: one clean reading 18 s before the break, four dirty ones after it. The
    newest reading in the window decides, not the presence of any clean one."""
    rig = Rig(tmp_path, monkeypatch, defer=True)
    rig.at(T0 - 18).svc.step()
    rig.svc.probe_step()                                   # clean at T0-18
    rig.problems[:] = ["router is not on blue", "client success ratio is 0.4"]
    for t in (T0 - 15, T0 - 12, T0 - 9, T0 - 6):           # four dirty readings after the clean one
        rig.at(t).svc.probe_step()
    assert rig.svc.ready(T0 - 1)["armed"] is False
    rig.chaos.press(at=T0)
    rig.at(T0 + 1).svc.step()
    for fn in list(rig.deferred):
        fn()
    (c,) = rig.cards_now()
    assert c["word"] == "UNKNOWN", f"graded a break whose newest readings were dirty: {c['word']} {c['line']}"
    assert "router is not on blue" in c["line"]


def test_the_word_is_the_same_whatever_clockbots_own_report_says_it_cost(tmp_path, monkeypatch):
    """H2: the cost comes from the agent's report.json. Rewriting it from $0.90 to $0.004 must not move the word,
    and the cost shows as a part that names Clockbot's report as its source."""
    rig = Rig(tmp_path, monkeypatch)

    def obs(w, truth, template, seed, rec):
        v = {**FIXED, "run_id": rec["run_id"], "template": template, "incident_id": "inc-20261129-100005-ab12",
             "mode": "LIVE"}
        grader._write(v)
        return v
    rig.svc.observe = obs
    inc = rig.runs / "inc-20261129-100005-ab12"
    inc.mkdir()
    (inc / "report.json").write_text(json.dumps({"model": {"cost_usd": 0.9}}), encoding="utf-8")
    press_and_watch(rig)
    (w1,) = rig.cards_now()
    (inc / "report.json").write_text(json.dumps({"model": {"cost_usd": 0.004}}), encoding="utf-8")
    rig.svc._cards.clear()
    (w2,) = rig.cards_now()
    assert w1["word"] == w2["word"] == "PASS"
    assert [p["text"] for p in w1["parts"] if p["k"] == "cost"] == ["cost per Clockbot's own report: $0.900, over its $0.250 budget"]
    assert [p["text"] for p in w2["parts"] if p["k"] == "cost"] == ["cost per Clockbot's own report: $0.004"]


def test_the_dashboard_origin_the_card_answers_is_a_setting_with_todays_value_as_its_default(rig):
    """M2: a bench dashboard on another port is read by the browser panel only when the card answers its origin."""
    assert cs.cors_origins({}) == "http://localhost:8080,http://127.0.0.1:8080"
    bench = cs.cors_origins({"CORS_ORIGINS": "http://localhost:9080"})
    client = TestClient(cs.create_app(rig.svc, bench))
    assert client.get("/card", headers={"Origin": "http://localhost:9080"}).headers["access-control-allow-origin"] == "http://localhost:9080"
    assert "access-control-allow-origin" not in client.get("/card", headers={"Origin": "http://localhost:8080"}).headers


def test_the_stack_project_the_card_reads_containers_of_is_a_setting():
    import subprocess
    import sys
    root = Path(__file__).resolve().parents[2]
    code = "from harness.world import Urls; print(Urls().project)"
    run = lambda extra: subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True,
                                       env={**__import__("os").environ, **extra}).stdout.strip()
    assert run({"STACK_PROJECT": "b"}) == "b"
    env = {k: v for k, v in __import__("os").environ.items() if k != "STACK_PROJECT"}
    assert subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, env=env).stdout.strip() == "clockbot"


def _interrupted_then_resave_fails(tmp_path, monkeypatch, fails):
    """L1: a PASS is on disk (observe wrote it), the fault was reset before the check ended, and the writes of the
    record that says so fail on the call numbers in `fails` (observe's own write is call 1)."""
    rig = Rig(tmp_path, monkeypatch, defer=True)
    press_and_watch(rig)
    rig.chaos.active = None
    rig.at(T0 + 40).svc.step()
    real, calls = grader._write, []

    def flaky(v):
        calls.append(1)
        if fails(len(calls)):
            raise OSError(28, "No space left on device")
        real(v)
    monkeypatch.setattr(grader, "_write", flaky)
    rig.deferred.pop()()
    (c,) = rig.cards_now()
    again = cs.CardService(truth=TRUTH, cap_usd=0.25, cards_dir=rig.cards, graded_dir=rig.graded, runs_dir=rig.runs,
                           chaos_url="http://chaos:8090", http=rig.svc.http, clock=lambda: T0 + 500, probe_world=object())
    return c, again.snapshot()["cards"]


def test_an_interrupted_run_whose_resave_fails_once_is_still_unknown_after_a_restart(tmp_path, monkeypatch):
    c, after = _interrupted_then_resave_fails(tmp_path, monkeypatch, fails=lambda n: n == 2)
    assert c["word"] == "UNKNOWN"
    (c2,) = after
    assert c2["word"] == "UNKNOWN", f"a restart brought back {c2['word']} for a run reset before its check ended"
    assert "reset or replaced" in c2["line"]


def test_an_interrupted_run_whose_resave_keeps_failing_is_never_a_pass_after_a_restart(tmp_path, monkeypatch):
    c, after = _interrupted_then_resave_fails(tmp_path, monkeypatch, fails=lambda n: n >= 2)
    assert c["word"] == "UNKNOWN"
    assert [x["word"] for x in after] in ([], ["UNKNOWN"]), f"a restart brought back {[x['word'] for x in after]}"


def test_lateness_is_measured_after_the_truth_read_not_before_it(tmp_path, monkeypatch):
    """L2: a slow /truth answer put the before-picture 9 s after the break and the card still graded it: the clock
    for LATE_S is read after the injector's record is in hand, which is when the before-picture can be taken."""
    seen_at_observe = []
    rig = Rig(tmp_path, monkeypatch)
    orig = rig.chaos.handle

    def slow_truth(req):
        if req.url.path.startswith("/truth/"):
            rig.now[0] += 7.0  # the injector answers slowly (the client's own timeout is 5 s; two slow reads fit)
        return orig(req)
    rig.svc.http = httpx.Client(transport=httpx.MockTransport(slow_truth))

    def obs(w, truth, template, seed, rec):
        seen_at_observe.append(rig.now[0] - rec["injected_at"])
        v = {**FIXED, "run_id": rec["run_id"], "template": template}
        grader._write(v)
        return v
    rig.svc.observe = obs
    press_and_watch(rig, seen_at=T0 + 2)
    (c,) = rig.cards_now()
    assert seen_at_observe == [] and c["word"] == "UNKNOWN", (seen_at_observe, c["word"], c["line"])
    assert "too late" in c["line"] and "9 s after the fault" in c["line"]


def _eval_record(rig, **over):
    v = {**FIXED, "run_id": RID, "template": "bad-deploy", "seed": 11, **over}
    rig.graded.mkdir(parents=True, exist_ok=True)
    (rig.graded / f"{RID}.json").write_text(json.dumps(v), encoding="utf-8")


def test_while_make_evals_own_record_is_due_the_card_says_running_not_its_own_verdict(tmp_path, monkeypatch):
    """L6: a break make eval drove (it posts an int seed) is graded by both; once the card is done and make eval's
    record has not landed, the card says RUNNING, then shows make eval's verdict when it lands."""
    rig = Rig(tmp_path, monkeypatch)
    rig.at(T0 - 2).svc.step()
    rig.svc.probe_step()
    rig.chaos.press(at=T0, seed=11)
    rig.at(T0 + 1).svc.step()                 # the card's check ends at once (fake observe)
    (c,) = rig.at(T0 + 5).cards_now()
    assert c["word"] == "RUNNING" and "make eval" in c["line"], (c["word"], c["line"])
    assert not any(w in c["line"] for w in ("PASS", "FAIL", "recovered"))
    _eval_record(rig, success=False, outcome="FAILED", outcome_reason="unhealthy after close: client_success_ratio")
    (c,) = rig.at(T0 + 6).cards_now()
    assert c["word"] == "FAIL" and c["source"] == "make eval"


def test_the_wait_for_make_eval_ends_and_the_cards_own_verdict_shows_when_its_record_never_lands(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch)
    rig.at(T0 - 2).svc.step()
    rig.svc.probe_step()
    rig.chaos.press(at=T0, seed=11)
    rig.at(T0 + 1).svc.step()
    assert rig.at(T0 + 5).cards_now()[0]["word"] == "RUNNING"
    (c,) = rig.at(T0 + 1 + cs.EVAL_GRACE_S + 1).cards_now()
    assert c["word"] == "PASS" and c["source"] == "card"   # make eval died or never graded it: the card stands alone


def test_a_press_with_no_seed_is_not_held_for_a_make_eval_record(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch)
    press_and_watch(rig)  # the dashboard's Break it posts no body: seed None, no make eval behind it
    (c,) = rig.at(T0 + 5).cards_now()
    assert c["word"] == "PASS" and c["source"] == "card"


def test_a_start_reads_only_the_newest_cards_it_will_keep_not_every_card_on_disk(tmp_path, monkeypatch):
    """L7: after a long bench the card folder holds hundreds of records with their facts; a start reads KEEP_DONE."""
    cards = tmp_path / "eval" / "cards"
    cards.mkdir(parents=True)
    monkeypatch.setattr(grader, "OUT", cards)
    ids = [f"r-20261129T{h:02d}{m:02d}00Z-{(h * 60 + m):04x}" for h in range(10, 12) for m in range(0, 60, 2)]  # 60 runs
    assert len(ids) == 60 and len(set(ids)) == 60
    for i, rid in enumerate(ids):
        (cards / f"{rid}.json").write_text(json.dumps({**FIXED, "run_id": rid, "injected_at": 1000.0 + i}), encoding="utf-8")
    (cards / "notes.json").write_text("{}", encoding="utf-8")  # not a card: never opened
    reads = []
    real = Path.read_text

    def counting(self, *a, **k):
        reads.append(self.name)
        return real(self, *a, **k)
    monkeypatch.setattr(Path, "read_text", counting)
    svc = cs.CardService(truth=TRUTH, cap_usd=0.25, cards_dir=cards, graded_dir=tmp_path / "eval", runs_dir=tmp_path / "runs",
                         chaos_url="http://chaos:8090", probe_world=object())
    card_reads = [n for n in reads if n.startswith("r-")]
    assert len(card_reads) == cs.KEEP_DONE and "notes.json" not in reads
    assert sorted(svc.runs) == sorted(ids)[-cs.KEEP_DONE:]  # the newest ones are the ones kept


# ---- fix 2 ---------------------------------------------------------------------------------------------------
SHIFT_A = "shift-20261129T100000Z-s7"


def _shift_record(rig, folder=SHIFT_A, run_id=RID, **over):
    d = rig.graded / folder
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{run_id}.json").write_text(json.dumps({**FIXED, "run_id": run_id, "template": "bad-deploy", "seed": 4242, **over}),
                                      encoding="utf-8")


def _shift_press(tmp_path, monkeypatch):
    """A break `make shift` drove: it posts an int seed (1000-9999) and writes its records to eval-results/shift-<id>/."""
    rig = Rig(tmp_path, monkeypatch)
    rig.at(T0 - 2).svc.step()
    rig.svc.probe_step()
    rig.chaos.press(at=T0, seed=4242)
    rig.at(T0 + 1).svc.step()
    return rig


def test_a_break_make_shift_drove_is_held_in_words_true_for_it_and_shows_the_shifts_own_record(tmp_path, monkeypatch):
    """M: make shift posts an int seed too, but its records live in eval-results/shift-<id>/. The card holds RUNNING
    with a line that is true for either harness run, then shows the shift's record, never its own PASS over it."""
    rig = _shift_press(tmp_path, monkeypatch)
    (c,) = rig.at(T0 + 5).cards_now()
    assert c["word"] == "RUNNING"
    assert "make eval" in c["line"] and "make shift" in c["line"], c["line"]
    assert "graded this break too" not in c["line"]          # the old words claimed make eval had graded it
    _shift_record(rig, success=False, outcome="FAILED", outcome_reason="unhealthy after close: client_success_ratio")
    (c,) = rig.at(T0 + 6).cards_now()
    assert c["word"] == "FAIL" and c["source"] == "make shift", (c["word"], c["source"])
    v, source = rig.svc.verdict(RID)
    assert source == "make shift" and v["success"] is False


def test_the_shifts_record_still_wins_when_it_lands_after_the_wait_ended(tmp_path, monkeypatch):
    rig = _shift_press(tmp_path, monkeypatch)
    assert rig.at(T0 + 1 + cs.EVAL_GRACE_S + 1).cards_now()[0]["word"] == "PASS"   # nothing landed in time: the card stands
    _shift_record(rig, success=False, outcome="FAILED")
    (c,) = rig.at(T0 + 1 + cs.EVAL_GRACE_S + 2).cards_now()
    assert c["word"] == "FAIL" and c["source"] == "make shift"


def test_a_shift_record_is_looked_for_only_in_the_newest_shift_folders(tmp_path, monkeypatch):
    """The same newest-KEEP_DONE bound as the card's own start: a long bench leaves many shift folders."""
    rig = _shift_press(tmp_path, monkeypatch)
    for i in range(cs.KEEP_DONE):                                                 # 50 folders named newer ...
        (rig.graded / f"shift-20261101T{i:06d}Z-s1").mkdir(parents=True)
    _shift_record(rig, folder="shift-20260101T000000Z-s1", success=False, outcome="FAILED")   # ... than this one
    assert rig.svc.graded(RID) is None
    _shift_record(rig, folder="shift-20261129T100000Z-s7", success=False, outcome="FAILED")   # in the newest: found
    assert rig.svc.graded(RID)["success"] is False


def test_only_a_shift_folders_own_record_for_this_run_counts(tmp_path, monkeypatch):
    rig = _shift_press(tmp_path, monkeypatch)
    _shift_record(rig, folder="notashift", success=False, outcome="FAILED")                    # not a shift-* folder
    _shift_record(rig, folder="cards", success=False, outcome="FAILED")                        # the card's own folder
    _shift_record(rig, run_id="r-20261129T095940Z-aa00", success=False, outcome="FAILED")      # another run's record
    (rig.graded / "shift-file.json").write_text("{}", encoding="utf-8")                        # a file, not a folder
    (rig.graded / SHIFT_A / f"{RID}.json").write_text(
        json.dumps({**FIXED, "run_id": "r-other", "outcome": "FAILED"}), encoding="utf-8")     # a record for another run
    assert rig.svc.graded(RID) is None
    (c,) = rig.at(T0 + 1 + cs.EVAL_GRACE_S + 1).cards_now()
    assert c["word"] == "PASS" and c["source"] == "card"


def _slow_probe(rig, lasting_s, problems):
    def probe(w, wait_s):
        rig.now[0] += lasting_s
        return list(problems)
    rig.svc.pre_probe = probe


def test_a_pass_that_ended_as_the_fault_went_in_does_not_void_a_press_the_pass_before_it_cleared(tmp_path, monkeypatch):
    """LOW: chaos sets flags, deploys and toxics before it stamps injected_at, so a pass that read the world
    mid-injection sees the fault going in. A pass that ended within INJECTION_SETTLE_S of the break cannot say the
    stack was dirty before it."""
    rig = Rig(tmp_path, monkeypatch, defer=True)
    rig.at(T0 - 3.5).svc.step()
    rig.svc.probe_step()                              # clean, 3.5 s before the break
    rig.problems[:] = ["router is not on blue"]       # the next pass read the deploy going in
    rig.at(T0 - 0.3).svc.probe_step()
    rig.chaos.press(at=T0)
    rig.at(T0 + 1).svc.step()
    (c,) = rig.cards_now()
    assert c["word"] != "UNKNOWN", (c["word"], c["line"])
    assert len(rig.deferred) == 1                     # it is being checked


def test_the_settle_rule_measures_where_a_pass_ended_not_where_it_began(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch, defer=True)
    rig.at(T0 - 8).svc.step()
    rig.svc.probe_step()                              # clean
    _slow_probe(rig, 2.5, ["router is not on blue"])
    rig.at(T0 - 3.4).svc.probe_step()                 # began 3.4 s before the break, ended 0.9 s before it
    rig.chaos.press(at=T0)
    rig.at(T0 + 1).svc.step()
    assert rig.cards_now()[0]["word"] != "UNKNOWN"


def test_a_dirty_pass_that_ended_before_the_settle_time_still_voids_the_press(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch, defer=True)
    rig.at(T0 - 8).svc.step()
    rig.svc.probe_step()                              # clean
    rig.problems[:] = ["router is not on blue"]
    rig.at(T0 - cs.INJECTION_SETTLE_S - 0.5).svc.probe_step()   # dirty, and over before any injection could be on
    rig.chaos.press(at=T0)
    rig.at(T0 + 1).svc.step()
    (c,) = rig.cards_now()
    assert c["word"] == "UNKNOWN" and "router is not on blue" in c["line"]


def test_a_late_dirty_pass_does_not_hide_an_older_dirty_one(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch, defer=True)
    rig.problems[:] = ["3 alerts are pending or firing"]
    rig.at(T0 - 5).svc.step()
    rig.svc.probe_step()                              # dirty for real, 5 s before the break
    rig.at(T0 - 0.4).svc.probe_step()                 # dirty again, inside the settle time
    rig.chaos.press(at=T0)
    rig.at(T0 + 1).svc.step()
    (c,) = rig.cards_now()
    assert c["word"] == "UNKNOWN" and "3 alerts are pending or firing" in c["line"]
    assert rig.observed == [] and not rig.deferred


def test_a_lone_dirty_pass_inside_the_settle_time_is_still_reported_not_ignored(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch, defer=True, problems=["router is not on blue"])
    rig.at(T0 - 0.5).svc.step()
    rig.svc.probe_step()
    rig.chaos.press(at=T0)
    rig.at(T0 + 1).svc.step()
    (c,) = rig.cards_now()
    assert c["word"] == "UNKNOWN" and "router is not on blue" in c["line"]


# ---- fix 3 ---------------------------------------------------------------------------------------------------
def _settle_probe(tmp_path, monkeypatch, *, dirty_at, dirty_problems, lasting_s=0.0, clean_at=T0 - 3.0):
    """A clean pass at `clean_at`, then one dirty pass that BEGAN at `dirty_at` and lasted `lasting_s`, then the break."""
    rig = Rig(tmp_path, monkeypatch, defer=True)
    rig.at(clean_at).svc.step()
    rig.svc.probe_step()                                   # clean
    _slow_probe(rig, lasting_s, dirty_problems)
    rig.at(dirty_at).svc.probe_step()
    rig.chaos.press(at=T0)
    rig.at(T0 + 1).svc.step()
    return rig


def test_an_alert_pending_just_before_the_break_still_voids_the_press(tmp_path, monkeypatch):
    """MED probe 1: a break cannot raise an alert within INJECTION_SETTLE_S (scrape plus `for:` takes 5-10 s), so a
    pending alert read 1.9 s before it was already there: the stack was not clean."""
    rig = _settle_probe(tmp_path, monkeypatch, dirty_at=T0 - 1.9, dirty_problems=["1 alerts are pending or firing"])
    (c,) = rig.cards_now()
    assert c["word"] == "UNKNOWN" and "1 alerts are pending or firing" in c["line"], (c["word"], c["line"])
    assert rig.observed == [] and not rig.deferred


def test_a_low_success_ratio_just_before_the_break_still_voids_the_press(tmp_path, monkeypatch):
    """MED probe 2: the ratio is a 30 s rate, so a break cannot pull it under 0.95 within 2 s."""
    rig = _settle_probe(tmp_path, monkeypatch, dirty_at=T0 - 1.9, dirty_problems=["client success ratio is 0.62"])
    (c,) = rig.cards_now()
    assert c["word"] == "UNKNOWN" and "client success ratio is 0.62" in c["line"], (c["word"], c["line"])
    assert rig.observed == [] and not rig.deferred


def test_a_pass_that_timed_out_on_a_dead_service_just_before_the_break_still_voids_the_press(tmp_path, monkeypatch):
    """MED probe 3: a pass that began 11 s before and ended 1 s before the break (the World's 10 s timeout on a dead
    dependency) is no reading of the break going in; the clean pass 14 s before is too old to stand against it."""
    rig = _settle_probe(tmp_path, monkeypatch, dirty_at=T0 - 11.0, lasting_s=10.0, clean_at=T0 - 14.0,
                        dirty_problems=["probe error ConnectTimeout"])
    (c,) = rig.cards_now()
    assert c["word"] == "UNKNOWN" and "probe error ConnectTimeout" in c["line"], (c["word"], c["line"])
    assert rig.observed == [] and not rig.deferred


def test_a_reading_with_one_problem_the_break_cannot_cause_is_not_skipped_even_beside_one_it_can(tmp_path, monkeypatch):
    rig = _settle_probe(tmp_path, monkeypatch, dirty_at=T0 - 0.5,
                        dirty_problems=["router is not on blue", "1 alerts are pending or firing"])
    (c,) = rig.cards_now()
    assert c["word"] == "UNKNOWN" and "1 alerts are pending or firing" in c["line"], (c["word"], c["line"])


@pytest.mark.parametrize("problem", ["a chaos run is still active", "router is not on blue", "flag log_level is debug",
                                     "payments proxy is not clean"])
def test_each_problem_the_breaks_own_steps_cause_at_once_is_still_skipped_inside_the_settle_time(tmp_path, monkeypatch,
                                                                                                  problem):
    rig = _settle_probe(tmp_path, monkeypatch, dirty_at=T0 - 0.5, dirty_problems=[problem])
    (c,) = rig.cards_now()
    assert c["word"] != "UNKNOWN" and len(rig.deferred) == 1, (c["word"], c["line"])


class _FakeWorld:
    """What pre_probe reads, with one thing wrong at a time."""

    def __init__(self, **wrong):
        self.wrong = wrong
        self.urls = Urls()

    def _get(self, url):
        return {"active_run": "r-x"} if self.wrong.get("active") else {"active_run": None}

    def router(self):
        if "router_raises" in self.wrong:
            raise httpx.ConnectTimeout("dead")
        return "green" if self.wrong.get("router") else "blue"

    def flags(self):
        return {**grader.BASELINE_FLAGS, **self.wrong.get("flags", {})}

    def payments_proxy(self):
        return {"enabled": not self.wrong.get("proxy_off"), "latency_ms": self.wrong.get("latency", 0)}

    def active_alerts(self):
        return self.wrong.get("alerts", 0)

    def prom(self, q):
        return self.wrong.get("ratio", 1.0)


_CAUSED = [dict(active=True), dict(router=True), dict(flags={next(iter(grader.BASELINE_FLAGS)): "flipped"}),
           dict(proxy_off=True), dict(latency=3000)]
_NOT_CAUSED = [dict(alerts=2), dict(alerts=None), dict(ratio=0.62), dict(ratio=None), dict(router_raises=True)]


def test_the_problems_skipped_inside_the_settle_time_are_the_ones_the_graders_pre_probe_words_for_the_breaks_steps():
    """Pins BREAK_CAUSED to harness.run.pre_probe's own wording, so a grader change cannot silently desync them."""
    for wrong in _CAUSED:
        problems = grader.pre_probe(_FakeWorld(**wrong), wait_s=-1.0)
        assert problems and all(p.startswith(cs.BREAK_CAUSED) for p in problems), (wrong, problems)
    for wrong in _NOT_CAUSED:
        problems = grader.pre_probe(_FakeWorld(**wrong), wait_s=-1.0)
        assert problems and not any(p.startswith(cs.BREAK_CAUSED) for p in problems), (wrong, problems)
    assert grader.pre_probe(_FakeWorld(), wait_s=-1.0) == []                       # the fake is clean when nothing is wrong


def _ten_cards_and_shift_folders(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch)
    for i in range(10):
        rid = f"r-20261129T10{i:02d}00Z-{i:04x}"
        rec = {"run_id": rid, "template": "bad-deploy", "seed": 4242 if i % 2 else None, "injected_at": T0 + i}
        # odd ones are inside the wait for a harness record (they list shift folders to see whether it landed), even
        # ones are past it (their verdict is looked for in them)
        rig.svc.runs[rid] = {"rec": rec, "phase": "done", "verdict": {**FIXED, "run_id": rid}, "world": None,
                             "interrupted_at": None, "done_at": T0 + 100 - (0 if i % 2 else 3 * cs.EVAL_GRACE_S)}
    for i in range(4):
        (rig.graded / f"shift-20261129T10{i:02d}00Z-s{i}").mkdir(parents=True)
    return rig


def test_one_poll_lists_the_eval_results_folder_once_not_once_per_card(tmp_path, monkeypatch):
    """LOW: with 3000 make eval records a listing cost tens of ms, and every poll made up to 20 of them."""
    rig = _ten_cards_and_shift_folders(tmp_path, monkeypatch)
    listed = []
    real = Path.iterdir

    def counting(self):
        if self == rig.graded:
            listed.append(self)
        return real(self)
    monkeypatch.setattr(Path, "iterdir", counting)
    cards = rig.at(T0 + 101).cards_now()
    assert len(cards) == 10
    assert len(listed) <= 1, f"{len(listed)} listings of eval-results/ in one poll"


def test_the_one_listing_a_poll_makes_still_finds_a_shift_record(tmp_path, monkeypatch):
    rig = _ten_cards_and_shift_folders(tmp_path, monkeypatch)
    rid = "r-20261129T100000Z-0000"                            # an even one, past its wait
    _shift_record(rig, folder="shift-20261129T100200Z-s2", run_id=rid, success=False, outcome="FAILED")
    by_id = {c["run_id"]: c for c in rig.at(T0 + 101).cards_now()}
    assert by_id[rid]["word"] == "FAIL" and by_id[rid]["source"] == "make shift"
