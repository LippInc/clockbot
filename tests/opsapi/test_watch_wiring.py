"""P5-7: the built-in rules wired into the ops API (the one alert door, the book the gate reads, `/v1/alerts`, the
poll, a reload, a restart, a reset, the free-hours skip and the job ledger).

Every scenario runs the real pieces: a real `ReadingsSource` on an httpx MockTransport (its ticks are driven by hand
with a fake wall clock, 10 s apart), a scripted platform driver, the real watcher, tracker, rules and intake, the
real alert book, gate and `create_app`. The agent is a MockTransport that records what the ops API forwards.

Every check has a known-bad: the same check run against a planted fault (a patched function, a second book, a missing
hook) must fail. `fails(check, ...)` runs a check and demands that it raised AssertionError; the plant is then undone
by monkeypatch.
"""
from __future__ import annotations

import ast
import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from clockbot.alerts import intake as intake_mod
from clockbot.alerts.book import AlertBook
from clockbot.alerts.intake import AlertIntake
from clockbot.alerts.record import Alert, make_id
from clockbot.alerts.views import agent_view
from clockbot.opsapi import app as opsapp
from clockbot.opsapi import config
from clockbot.profile import load
from clockbot.readings import ReadingsSource
from clockbot.watch import watcher as watcher_mod
from tests.opsapi.test_p2_core_kit import AGENT, AM, AM_SECRET, TOKEN, Clock, Drv, target_of

REPO = Path(__file__).resolve().parents[2]
T0 = 1_800_000_000.0
POLL = 10.0
RESTART = ('  restart_web: {verb: restart, targets: [web], when: [{reading: web.up, op: "==", value: 0}], '
           'mode: auto, budget: 5/h}\n')


def fails(check, *args, **kw) -> None:
    """A known-bad: `check` must raise AssertionError on the planted fault it is run against."""
    with pytest.raises(AssertionError):
        check(*args, **kw)


# ======================================================================================================
# The rig
# ======================================================================================================
def doc(*, rules="on", services=("web",), actions=RESTART, builtin_extra="", sources_extra="", top="", readings="",
        svc_extra=None, kind="docker"):
    svc_extra = svc_extra or {}
    lines = ["version: 1", "app: {name: wired}", "services:"]
    for sid in services:
        plat = (f"{{kind: render, service: {sid}}}" if kind == "render"
                else f"{{kind: docker, project: wired, service: {sid}}}")
        lines.append(f'  {sid}: {{platform: {plat}, health: "http://{sid}:8000/healthz", stateless: true'
                     f'{svc_extra.get(sid, "")}}}')
    if readings:
        lines += ["readings:", readings.rstrip("\n")]
    lines += ["actions:", actions.rstrip("\n"), "alerts:", "  sources:",
              f"    - {{id: builtin, kind: builtin, rules: {rules}{builtin_extra}}}", f"    - {AM}"]
    if sources_extra:
        lines.append(f"    - {sources_extra}")
    return "\n".join(lines) + "\n" + top


def good(**over) -> dict:
    d = {"running": True, "starts_10m": 0, "oom": False, "memory_ratio": 0.3, "last_change_at": T0 - 3600.0,
         "acting": False, "asleep": False}
    d.update(over)
    return d


class WorldDrv(Drv):
    """A platform driver whose `state` is whatever the test last set, and whose restart step can be made to hang."""

    def __init__(self):
        super().__init__()
        self.hang = False
        self.facts: dict = {}

    async def state(self, service) -> dict:
        self.stated.append(target_of(service))
        return dict(self.states.get(target_of(service), good()))

    def steps(self, verb, target, params):
        from clockbot.drivers.base import DriverStep
        if not self.hang:
            return super().steps(verb, target, params)

        async def hang(token):
            await asyncio.sleep(3600)
        return [DriverStep(name=verb, fn=hang, longest_wait_s=0.0)]


class RenderDrv(WorldDrv):
    """A Render driver: `free_plan_facts(service)` answers what the test set (a dict, or an exception to raise)."""

    async def free_plan_facts(self, service):
        got = self.facts.get(target_of(service))
        if isinstance(got, Exception):
            raise got
        return got


class NoTail:
    def lines(self, service, since):
        return []


class Rig:
    """One ops API on one setup file, with a real readings source."""

    def __init__(self, tmp_path, monkeypatch, text, *, folder="cfg", data="data", agent="up", clock=None, kind="docker",
                 source_cls=ReadingsSource, watch_source=True, fast_sleep=True):
        self.tmp = tmp_path
        self.clock = clock or Clock(T0)
        self.down: set[str] = set()      # hosts whose health probe is refused
        self.probed: list[str] = []      # hosts the poll asked
        self.agent_calls: list[dict] = []
        self.agent_mode = agent          # "up" | "absent"
        d = tmp_path / folder
        d.mkdir(parents=True, exist_ok=True)
        self.path = d / "clockbot.yaml"
        self.path.write_text(text, encoding="utf-8", newline="\n")
        monkeypatch.setenv("CLOCKBOT_PROFILE", str(self.path))
        monkeypatch.delenv("CLOCKBOT_PROFILE_SHADOW", raising=False)
        monkeypatch.setenv("P2C_AM_TOKEN", AM_SECRET)
        self.drv = (RenderDrv if kind == "render" else WorldDrv)()
        self.drivers = {kind: self.drv}
        self.profile = load(self.path)
        self.health = httpx.AsyncClient(transport=httpx.MockTransport(self._health))
        self.src = source_cls(self.profile, self.drivers, self.health, clock=self.clock, poll_s=POLL, log_tail=NoTail())
        self.settings = config.Settings(data_dir=tmp_path / data, log_root=tmp_path / "logs", agent_key="agent-test-key",
                                        approval_token="approve-test-token", harness_key="harness-test-key",
                                        webhook_token="hook-test-token", project="wired")
        self.agent_http = httpx.AsyncClient(transport=httpx.MockTransport(self._agent))
        slept: list[float] = []
        self.slept = slept

        self.on_nap = None   # an async callable run at the first sleep (the agent retry wait), then dropped

        async def nap(secs):
            slept.append(secs)
            hook, self.on_nap = self.on_nap, None
            if hook is not None:
                await hook()
        kw = {"sleep": nap} if fast_sleep else {}
        self.app = opsapp.create_app(self.settings, http=self.agent_http, clock=self.clock, drivers=self.drivers,
                                     readings=self.src if watch_source else None, **kw)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://opsapi")
        self.n = 0

    # ---- the world --------------------------------------------------------------------------
    def _health(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        self.probed.append(host)
        if host in self.down:
            exc = httpx.ConnectError("connection refused", request=request)
            exc.__cause__ = ConnectionRefusedError(111, "refused")
            raise exc
        return httpx.Response(200)

    def _agent(self, request: httpx.Request) -> httpx.Response:
        if self.agent_mode == "absent":
            raise httpx.ConnectError("no route", request=request)
        body = json.loads(request.content) if request.content else {}
        self.agent_calls.append({"path": request.url.path, **body})
        return httpx.Response(200, json={})

    @property
    def forwarded(self) -> list[dict]:
        """Every alert dict the ops API told the agent about, in order."""
        return [a for c in self.agent_calls if c["path"] == "/intake/alerts" for a in c.get("alerts", [])]

    # ---- time -------------------------------------------------------------------------------
    async def tick(self, n: int = 1, *, down=None, up=None) -> None:
        """n ticks of the readings source, `POLL` apart, then a moment for the forward tasks."""
        for _ in range(n):
            self.clock.t += POLL
            await self.app.state.readings.tick(self.clock.t)
        await self.settle()

    async def settle(self) -> None:
        for _ in range(5):
            await asyncio.sleep(0)
        bg = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()
              and "hand_alerts_to_agent" in repr(t.get_coro())]
        if bg:
            await asyncio.wait(bg, timeout=2.0)

    async def healthy(self, n: int = 14) -> None:
        """Healthy ticks, long enough that the watch-start window is over (120 s)."""
        await self.tick(n)

    async def until(self, pred, limit: int = 30) -> bool:
        for _ in range(limit):
            if pred():
                return True
            await self.tick()
        return pred()

    # ---- the API ----------------------------------------------------------------------------
    async def alerts(self) -> dict:
        r = await self.client.get("/v1/alerts", headers=AGENT)
        assert r.status_code == 200, r.text
        return r.json()

    async def check(self, action="restart_web", params=None) -> dict:
        r = await self.client.post(f"/v1/check/{action}", json={"params": params or {}}, headers=AGENT)
        assert r.status_code == 200, r.text
        return r.json()

    async def gate(self, action="restart_web") -> str:
        return next(c for c in (await self.check(action))["checks"] if c["name"] == "runbook_allows")["state"]

    async def reload(self, text: str):
        self.path.write_text(text, encoding="utf-8", newline="\n")
        return await self.client.post("/v1/reload", headers=TOKEN)

    async def entries(self, kind: str | None = None) -> list[dict]:
        rows = (await self.client.get("/v1/oplog")).json()["entries"]
        return [e for e in rows if kind is None or e["kind"] == kind]

    async def run(self, action="restart_web", **extra):
        self.n += 1
        body = {"params": {}, "incident_id": "inc-wired-1", "idempotency_key": f"idem-wired-{self.n:04d}", **extra}
        return await self.client.post(f"/v1/ops/{action}", json=body, headers=AGENT)

    async def am_alert(self, name="Down", service="web", status="firing", fp="fp-am"):
        payload = {"version": "4", "status": status, "alerts": [{
            "status": status, "fingerprint": fp, "labels": {"alertname": name, "service": service},
            "annotations": {}, "startsAt": "2027-01-15T08:00:00Z"}]}
        return await self.client.post("/v1/alerts/in/am", json=payload, headers={"Authorization": f"Bearer {AM_SECRET}"})

    def book(self) -> AlertBook:
        return self.app.state.intake.book

    def log_lines(self, kind: str) -> list[dict]:
        return [e for e in self.app.state.log.entries() if e["kind"] == kind]


@pytest.fixture
def rig(tmp_path, monkeypatch):
    made: list[Rig] = []

    def build(text=None, **kw) -> Rig:
        r = Rig(tmp_path, monkeypatch, text if text is not None else doc(), **kw)
        made.append(r)
        return r
    yield build


async def kill_web(r: Rig) -> None:
    """Healthy first (the watch-start window is over), then the app stops answering: ServiceDown fires."""
    await r.healthy()
    r.down.add("web")
    assert await r.until(lambda: r.book().firing(r.clock.t)), "ServiceDown never fired"
    await r.settle()


# ======================================================================================================
# 1. A built-in ServiceDown on web releases restart_web (the gate reads the book the watcher writes)
# ======================================================================================================
async def test_a_builtin_servicedown_on_web_makes_runbook_allows_met_for_restart_web(rig):
    r = rig()
    await r.healthy()
    assert await r.gate() == "not_met", "no alert yet: the gate is shut"
    await kill_web(r)
    names = [(a.name, a.service, a.source) for a in r.book().firing(r.clock.t)]
    assert names == [("ServiceDown", "web", "builtin")]
    assert await r.gate() == "met"


async def test_known_bad_an_alert_that_lands_in_a_book_the_gate_never_reads_leaves_the_gate_shut(rig):
    r = rig()
    r.app.state.intake.book = AlertBook()   # the plant: the intake keeps alerts in a second book
    await r.healthy()
    r.down.add("web")
    for _ in range(12):
        await r.tick()
    assert [a.name for a in r.app.state.intake.book.firing(r.clock.t)] == ["ServiceDown"]
    assert await r.gate() == "not_met", "the gate read a book the alert never reached"


# ======================================================================================================
# 2. The book, the views and the intake on their own
# ======================================================================================================
def mk(name="ServiceDown", status="firing", fp="builtin/ServiceDown/web", source="builtin", service="web", t=T0, **kw):
    return Alert(id=kw.get("id", make_id(source, fp, t)), source=source, name=name, status=status, severity="page",
                 fingerprint=fp, service=service, starts_at=t, ends_at=None if status == "firing" else t + 30,
                 labels={"alertname": name, **({"service": service} if service else {})}, annotations={"summary": "s"})


class FakeLog:
    def __init__(self, fail_on=()):
        self.rows: list[dict] = []
        self.fail_on = set(fail_on)

    def append(self, kind, **fields):
        if kind in self.fail_on:
            raise OSError("the disk is full")
        self.rows.append({"kind": kind, **fields})
        return self.rows[-1]

    def kinds(self):
        return [r["kind"] for r in self.rows]


def intake_of(resolve_after=None, **kw):
    book = AlertBook(resolve_after)
    log, sent = FakeLog(**kw), []
    return AlertIntake(book, log, sent.append), book, log, sent


def test_book_status_entry_and_withdraw():
    book = AlertBook({"builtin": 100})
    a = mk()
    assert book.status(a.key) is None and book.entry(a.key) is None and book.withdraw(a.key, 1.0) is None
    book.ingest([a], 10.0)
    assert book.status(a.key) == "firing" and book.status(a.key, 109.0) == "firing"
    assert book.status(a.key, 111.0) == "expired", "past its source's resolve_after_s it reads expired before a sweep"
    e = book.entry(a.key)
    assert (e["first_seen"], e["last_seen"], e["resolved_seen"]) == (10.0, 10.0, None)
    e["status"] = "resolved"
    assert book.status(a.key) == "firing", "the entry is a copy"
    assert book.withdraw(a.key, 20.0) == a
    assert book.status(a.key) == "expired" and book.firing(20.0) == []
    assert book.expire(500.0) == [], "a withdrawn alert is not expired a second time"
    assert book.withdraw(a.key, 21.0) is None, "nothing firing to withdraw"


def test_book_keeps_first_seen_across_a_change_and_moves_last_and_resolved_seen():
    book = AlertBook()
    a = mk()
    book.ingest([a], 10.0)
    book.ingest([a], 40.0)
    assert (book.entry(a.key)["first_seen"], book.entry(a.key)["last_seen"]) == (10.0, 40.0)
    r = mk(status="resolved")
    assert book.ingest([r], 70.0) == [r]
    e = book.entry(a.key)
    assert (e["first_seen"], e["last_seen"], e["resolved_seen"]) == (10.0, 70.0, 70.0)
    book.ingest([r], 90.0)
    assert book.entry(a.key)["resolved_seen"] == 90.0
    book.ingest([mk()], 100.0)
    assert book.entry(a.key)["resolved_seen"] is None


@pytest.mark.parametrize("script", [
    [("firing", "k1"), ("firing", "k1"), ("resolved", "k1"), ("resolved", "k1"), ("firing", "k1")],
    [("firing", "a"), ("firing", "b"), ("firing", "a"), ("resolved", "b"), ("resolved", "a"), ("firing", "b")],
    [("resolved", "z"), ("resolved", "z"), ("firing", "z")],
])
def test_would_change_names_exactly_what_ingest_counts_as_changes(script):
    batch = [mk(status=s, fp=k) for s, k in script]
    for split in (len(batch), 1):  # one batch, and one alert at a time
        plan_book, real_book = AlertBook(), AlertBook()
        for i in range(0, len(batch), split):
            part = batch[i:i + split]
            planned = plan_book.would_change(part)
            assert planned == real_book.ingest(part, float(i))
            plan_book.ingest(part, float(i))


def test_the_view_keeps_every_legacy_key_and_adds_source_id_severity_service_and_key():
    book = AlertBook()
    a = mk()
    book.ingest([a], 50.0)
    view = agent_view(a, book.entry(a.key))
    legacy = {"alertname", "fingerprint", "labels", "status", "starts_at", "ends_at", "annotations", "first_seen",
              "last_seen", "resolved_seen"}
    assert set(view) == legacy | {"source", "id", "severity", "service", "key"}
    assert view["fingerprint"] == view["key"] == "builtin:builtin/ServiceDown/web"
    assert view["starts_at"] == "2027-01-15T08:00:00Z" and view["ends_at"] is None
    assert view["labels"]["service"] == "web" and view["service"] == "web"
    assert (view["first_seen"], view["last_seen"], view["resolved_seen"]) == (50.0, 50.0, None)
    assert agent_view(a)["first_seen"] is None, "without an entry the sighting times are None"


def test_the_view_text_of_a_time_that_is_not_a_date_is_none_not_an_error():
    assert agent_view(mk(t=float("inf")))["starts_at"] is None and agent_view(mk(t=1e30))["starts_at"] is None


def test_accept_writes_the_line_then_keeps_it_then_forwards_one_view():
    ik, book, log, sent = intake_of()
    a = mk()
    assert ik.accept([a], T0) == [a]
    assert log.kinds() == ["alert"]
    row = log.rows[0]
    assert (row["source"], row["key"], row["id"], row["name"], row["alertname"], row["status"], row["fingerprint"],
            row["service"], row["starts_at"], row["ends_at"]) == (
        "builtin", a.key, a.id, "ServiceDown", "ServiceDown", "firing", "builtin/ServiceDown/web", "web", T0, None)
    assert book.status(a.key) == "firing"
    assert len(sent) == 1 and [v["key"] for v in sent[0]] == [a.key] and sent[0][0]["first_seen"] == T0


def test_a_repeat_is_no_change_no_line_no_forward_but_refreshes_the_book():
    ik, book, log, sent = intake_of(resolve_after={"builtin": 100})
    a = mk()
    ik.accept([a], 0.0)
    assert ik.accept([a], 90.0) == []
    assert log.kinds() == ["alert"] and len(sent) == 1
    assert book.firing(180.0) == [a], "a repeat moved the expiry deadline"


def test_a_log_that_refuses_the_line_keeps_the_alert_out_of_the_book():
    ik, book, log, sent = intake_of(fail_on={"alert"})
    with pytest.raises(OSError):
        ik.accept([mk()], T0)
    assert book.firing(T0) == [] and sent == []


def test_known_bad_a_second_path_that_keeps_the_book_first_is_caught_by_the_log_first_check():
    """The log-first check, run on an intake that keeps the book before it writes the line: it must fail."""
    class BookFirst(AlertIntake):
        def accept(self, alerts, now):
            changed = self.book.ingest(list(alerts), now)
            for a in changed:
                self.log.append("alert", **self._fields(a))
            return changed

    def check(cls):
        ik = cls(AlertBook(), FakeLog(fail_on={"alert"}), lambda v: None)
        with pytest.raises(OSError):
            ik.accept([mk()], T0)
        assert ik.book.firing(T0) == []
    check(AlertIntake)
    fails(check, BookFirst)


def test_a_forward_that_raises_loses_neither_the_book_nor_the_line():
    log, book = FakeLog(), AlertBook()

    def boom(views):
        raise RuntimeError("no event loop")
    ik = AlertIntake(book, log, boom)
    assert ik.accept([mk()], T0)
    assert book.status("builtin:builtin/ServiceDown/web") == "firing"
    assert log.kinds() == ["alert", "alert_forward_failed"] and log.rows[1]["error"] == "RuntimeError"


def test_a_resolved_for_an_expired_key_is_a_late_change_with_the_old_id_that_reaches_the_agent():
    ik, book, log, sent = intake_of(resolve_after={"builtin": 100})
    a = mk()
    ik.accept([a], 0.0)
    assert [x.key for x in ik.sweep(500.0)] == [a.key]
    assert log.kinds() == ["alert", "alert_expired"]
    late = mk(status="resolved", id=a.id)
    assert ik.accept([late], 600.0) == [late]
    row = log.rows[-1]
    assert row["kind"] == "alert" and row["status"] == "resolved" and row["id"] == a.id and row["late"] is True
    assert "late" not in log.rows[0]
    assert sent[-1][0]["status"] == "resolved" and sent[-1][0]["id"] == a.id
    assert book.status(a.key) == "resolved" and [x.key for x in book.recently_resolved(900, 600.0)] == [a.key]


def test_a_resolved_after_a_normal_firing_is_not_late():
    ik, book, log, sent = intake_of()
    ik.accept([mk()], 0.0)
    ik.accept([mk(status="resolved")], 5.0)
    assert "late" not in log.rows[1]


def test_a_new_firing_after_an_expiry_is_a_new_episode():
    ik, book, log, sent = intake_of(resolve_after={"builtin": 100})
    ik.accept([mk(t=0.0)], 0.0)
    ik.sweep(500.0)
    again = mk(t=600.0)
    assert ik.accept([again], 600.0) == [again] and book.firing(600.0) == [again]


def test_restore_logs_and_keeps_without_a_forward_and_reforward_forwards_once_per_call():
    ik, book, log, sent = intake_of()
    a = mk()
    ik.restore([a], 10.0)
    assert log.kinds() == ["alert_restored"] and sent == [] and book.firing(10.0) == [a]
    assert ik.reforward(a, 20.0) is True
    assert log.kinds() == ["alert_restored", "alert_reforwarded"] and len(sent) == 1
    assert sent[0][0]["id"] == a.id and sent[0][0]["first_seen"] == 10.0


def test_reforward_of_an_alert_the_book_does_not_hold_firing_forwards_nothing_and_says_why():
    ik, book, log, sent = intake_of()
    assert ik.reforward(mk(), 1.0) is False
    ik.accept([mk(status="resolved")], 2.0)
    sent.clear()
    assert ik.reforward(mk(), 3.0) is False and sent == []
    assert [r["why"] for r in log.rows if r["kind"] == "alert_reforward_skipped"] == ["not_held", "resolved"]


def test_withdraw_expires_at_once_logs_why_and_makes_no_resolve():
    ik, book, log, sent = intake_of()
    a = mk()
    ik.accept([a], 0.0)
    sent.clear()
    assert ik.withdraw(a.key, "rule_off", 5.0) is True
    assert book.firing(5.0) == [] and book.status(a.key) == "expired"
    assert log.rows[-1] == {"kind": "alert_withdrawn", "key": a.key, "why": "rule_off", "held": True}
    assert sent == [], "no resolve is sent: nothing showed it cleared"
    assert ik.sweep(10_000.0) == [], "and it is not counted as expired again"


def test_withdraw_of_a_key_the_book_never_held_is_a_no_op_logged_once():
    ik, book, log, sent = intake_of()
    assert ik.withdraw("builtin:builtin/ServiceDown/web", "target_gone", 1.0) is False
    assert log.rows == [{"kind": "alert_withdrawn", "key": "builtin:builtin/ServiceDown/web", "why": "target_gone",
                         "held": False}]


def test_sweep_logs_each_expiry_once():
    ik, book, log, sent = intake_of(resolve_after={"builtin": 60})
    ik.accept([mk(fp="a"), mk(fp="b")], 0.0)
    assert len(ik.sweep(100.0)) == 2 and ik.sweep(200.0) == []
    assert log.kinds().count("alert_expired") == 2


# the one door, read from the code: no other path reaches the file book's `ingest`
def ingest_calls(source: str) -> list[str]:
    """The receivers of every `<x>.ingest(...)` call in a module's source."""
    out = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "ingest":
            out.append(ast.unparse(node.func.value))
    return out


def test_only_the_intake_calls_the_file_books_ingest():
    seen = {}
    for p in sorted((REPO / "clockbot").rglob("*.py")):
        calls = ingest_calls(p.read_text(encoding="utf-8"))
        if calls:
            seen[p.relative_to(REPO).as_posix()] = sorted(calls)
    assert seen == {"clockbot/alerts/intake.py": ["self.book", "self.book"],
                    "clockbot/opsapi/app.py": ["alerts"]}, "app.py's only ingest is the legacy book's (dict payloads)"


def test_known_bad_a_second_path_to_the_book_is_seen_by_the_scan():
    sneaky = "def f(book, alerts, now):\n    book.ingest(alerts, now)\n"
    assert ingest_calls(sneaky) == ["book"]


# ======================================================================================================
# 3. What the agent is told: `labels.service` and a top-level `service`, on the forward and on /v1/alerts
# ======================================================================================================
def assert_service_fields(a: dict) -> None:
    assert a.get("service") == "web", "the top-level service is what the agent reads first"
    assert a.get("labels", {}).get("service") == "web"


async def test_the_forward_and_v1_alerts_carry_labels_service_and_a_top_level_service(rig):
    r = rig()
    await kill_web(r)
    assert [a["alertname"] for a in r.forwarded] == ["ServiceDown"]
    listed = (await r.alerts())["firing"]
    assert [a["alertname"] for a in listed] == ["ServiceDown"]
    for a in (r.forwarded[0], listed[0]):
        assert_service_fields(a)
        assert a["source"] == "builtin" and a["fingerprint"] == a["key"] == "builtin:builtin/ServiceDown/web"
    assert r.forwarded[0]["id"] == listed[0]["id"]


async def test_known_bad_a_view_without_the_service_fields_is_refused_by_the_check(rig, monkeypatch):
    def bare(alert, entry=None):
        view = agent_view(alert, entry)
        view.pop("service")
        view["labels"] = {k: v for k, v in view["labels"].items() if k != "service"}
        return view
    monkeypatch.setattr(intake_mod, "agent_view", bare)
    r = rig()
    await kill_web(r)
    fails(assert_service_fields, r.forwarded[0])


async def test_v1_alerts_holds_every_key_the_legacy_record_had(rig, tmp_path, monkeypatch):
    from tests.opsapi.test_p2_core_start import _legacy_app
    legacy = _legacy_app(tmp_path, monkeypatch)
    lc = httpx.AsyncClient(transport=httpx.ASGITransport(app=legacy), base_url="http://legacy")
    body = {"alerts": [{"status": "firing", "fingerprint": "f1", "labels": {"alertname": "Down", "service": "web"},
                        "annotations": {"summary": "x"}, "startsAt": "2027-01-15T08:00:00Z"}]}
    got = await lc.post("/v1/alerts/webhook", json=body, headers={"Authorization": "Bearer hook-test-token"})
    assert got.status_code == 200
    legacy_record = (await lc.get("/v1/alerts", headers=AGENT)).json()["firing"][0]
    r = rig()
    await kill_web(r)
    record = (await r.alerts())["firing"][0]
    assert set(legacy_record) <= set(record), f"missing legacy keys: {sorted(set(legacy_record) - set(record))}"
    assert set(record) - set(legacy_record) == {"source", "id", "severity", "service", "key"}
    assert set(legacy_record) == {"fingerprint", "alertname", "labels", "status", "starts_at", "ends_at",
                                  "annotations", "first_seen", "last_seen", "resolved_seen"}, "the legacy snapshot"
    for k in ("starts_at",):
        assert isinstance(record[k], str) and record[k].endswith("Z") and isinstance(legacy_record[k], str)
    assert isinstance(record["first_seen"], float) and isinstance(record["last_seen"], float)
    assert record["resolved_seen"] is None and legacy_record["resolved_seen"] is None
    assert set((await r.alerts())) == {"firing", "recently_resolved"}


# ======================================================================================================
# 4. One door: an alert from any source reaches the book only with its `alert` line written first
# ======================================================================================================
def lines_cover_book(r: Rig) -> None:
    now = r.clock.t
    held = {a.key for a in r.book().firing(now)} | {a.key for a in r.book().recently_resolved(10 ** 9, now)}
    logged = {e["key"] for e in r.app.state.log.entries() if e["kind"] == "alert"}
    assert held and held <= logged, f"in the book with no alert line: {sorted(held - logged)}"


async def test_every_entrance_writes_the_alert_line_for_what_the_book_holds(rig):
    r = rig()
    await kill_web(r)                                    # the built-in rules
    assert (await r.am_alert(fp="fp-in")).status_code == 200   # /v1/alerts/in/{id}
    body = {"alerts": [{"status": "firing", "fingerprint": "fp-hook", "labels": {"alertname": "Hook", "service": "web"},
                        "startsAt": "2027-01-15T08:00:00Z"}]}
    alias = await r.client.post("/v1/alerts/webhook", json=body, headers={"Authorization": f"Bearer {AM_SECRET}"})
    assert alias.status_code == 200                       # the one-alertmanager alias
    lines_cover_book(r)
    assert {a.key for a in r.book().firing(r.clock.t)} == {"builtin:builtin/ServiceDown/web", "am:fp-in", "am:fp-hook"}
    lines = {e["key"]: e for e in r.log_lines("alert")}
    assert lines["am:fp-in"]["fingerprint"] == "fp-in" and lines["am:fp-in"]["source"] == "am"
    assert isinstance(lines["am:fp-in"]["starts_at"], float), "restore reads the start as unix seconds"


async def test_known_bad_a_second_path_that_skips_the_log_is_caught(rig):
    r = rig()
    await kill_web(r)
    lines_cover_book(r)
    r.book().ingest([mk(source="am", fp="sneaky", t=r.clock.t)], r.clock.t)    # the plant: straight into the book
    fails(lines_cover_book, r)


async def test_a_log_that_refuses_the_line_leaves_the_book_without_the_alert_and_the_sender_sees_an_error(rig, monkeypatch):
    r = rig()
    real = r.app.state.log.append

    def refuse(kind, **fields):
        if kind == "alert":
            raise OSError("disk full")
        return real(kind, **fields)
    monkeypatch.setattr(r.app.state.log, "append", refuse)
    with pytest.raises(OSError):
        await r.am_alert(fp="fp-x")
    assert r.book().firing(r.clock.t) == [] and r.agent_calls == []


# ======================================================================================================
# 5. Legacy mode is unchanged and never expires an alert (z16)
# ======================================================================================================
async def legacy_stays_firing(tmp_path, monkeypatch, plant=False):
    from tests.opsapi.test_p2_core_start import _legacy_app
    clock = Clock(T0)
    app = _legacy_app(tmp_path, monkeypatch, clock=clock)
    lc = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://legacy")
    body = {"alerts": [{"status": "firing", "fingerprint": "f1", "labels": {"alertname": "Down", "service": "web"},
                        "startsAt": "2027-01-15T08:00:00Z"}]}
    assert (await lc.post("/v1/alerts/webhook", json=body, headers={"Authorization": "Bearer hook-test-token"})).status_code == 200
    if plant:
        app.state.alerts.expire_after_s = 900.0   # the plant: legacy given the file mode's expiry
    clock.t += 3 * 86400
    firing = (await lc.get("/v1/alerts", headers=AGENT)).json()["firing"]
    assert [a["fingerprint"] for a in firing] == ["f1"]
    return app


async def test_legacy_never_expires_an_alert_and_has_no_watcher(tmp_path, monkeypatch):
    app = await legacy_stays_firing(tmp_path, monkeypatch)
    assert app.state.watcher is None and app.state.alerts.expire_after_s is None


async def test_known_bad_a_legacy_book_that_expires_loses_the_alert(tmp_path, monkeypatch):
    with pytest.raises(AssertionError):
        await legacy_stays_firing(tmp_path, monkeypatch, plant=True)


# ======================================================================================================
# 6. rules: off (H7): the poll and the templates still read live readings; no rule is evaluated
# ======================================================================================================
RESTART_HELD = ('  restart_web: {verb: restart, targets: [web], when: [{reading: web.up, op: "==", value: 0, for_s: 30}], '
                'mode: auto, budget: 5/h}\n')


async def when_state(r: Rig) -> str:
    """The restart template's `when web.up == 0 for 30 s` line: it is proven only from the poll's own samples (the
    read-through adds a fresh one, never the 30 s before it)."""
    out = await r.check()
    return next(c for c in out["checks"] if c["name"].startswith("when ") and "web.up" in c["name"])["state"]


async def test_rules_off_registers_no_hook_and_the_restart_template_reads_live_readings(rig):
    r = rig(doc(rules="off", actions=RESTART_HELD))
    assert r.src._hooks == [] and r.app.state.watcher is not None
    await r.healthy(3)
    assert await when_state(r) == "not_met", "web is up: the line reads its live value"
    r.down.add("web")
    await r.tick(6)
    assert await when_state(r) == "met", "down for more than 30 s of polled samples: proven, with the rules off"
    assert r.book().firing(r.clock.t) == [] and r.log_lines("alert") == [], "no rule is evaluated with rules: off"


async def test_known_bad_templates_that_read_a_source_nobody_polls_prove_nothing(rig):
    r = rig(doc(rules="off", actions=RESTART_HELD))
    r.down.add("web")                       # down, but no tick ever ran: what a poll gated on the rules looks like
    assert await when_state(r) != "met"


async def test_rules_on_registers_exactly_the_watchers_hook(rig):
    r = rig()
    assert len(r.src._hooks) == 1 and r.src._hooks[0] == r.app.state.watcher.on_tick


# ======================================================================================================
# 7. A Clockbot restart with a firing built-in line (M3): no forward at start, one at the first fresh MET
# ======================================================================================================
async def restart_story(rig, monkeypatch, plant=None):
    r1 = rig()
    await kill_web(r1)
    first = (await r1.alerts())["firing"][0]
    assert len(r1.forwarded) == 1
    if plant:
        plant(monkeypatch)
    # Clockbot restarts: a new process on the same data folder, the app still down
    r2 = rig(clock=Clock(r1.clock.t + 5.0))
    r2.down.add("web")
    await r2.settle()
    assert r2.forwarded == [], "a restored alert is not forwarded at start"
    return r1, r2, first


async def test_a_restart_restores_the_alert_without_a_forward_then_forwards_it_once_on_fresh_samples(rig, monkeypatch):
    r1, r2, first = await restart_story(rig, monkeypatch)
    assert len(r2.log_lines("alert_restored")) == 1
    assert await r2.gate() == "met", "the book holds it from the first moment: the gate reads it"
    assert (await r2.alerts())["firing"][0]["id"] == first["id"]
    await r2.tick()
    assert r2.forwarded == [], "one tick of samples is not a fresh MET yet"
    assert await r2.until(lambda: r2.forwarded)
    assert [(a["id"], a["status"]) for a in r2.forwarded] == [(first["id"], "firing")]
    await r2.tick(8)
    assert len(r2.forwarded) == 1, "told once, not on every tick"
    assert len(r2.log_lines("alert_reforwarded")) == 1
    assert len(r2.log_lines("alert")) == 1, "the restored alert is the same episode: no new alert line"


async def test_known_bad_a_restore_that_forwards_at_start_is_caught(rig, monkeypatch):
    def plant(mp):
        real = AlertIntake.restore

        def restore_and_tell(self, alerts, now):
            alerts = list(alerts)
            real(self, alerts, now)
            self._tell(alerts)
        mp.setattr(AlertIntake, "restore", restore_and_tell)
    with pytest.raises(AssertionError):
        await restart_story(rig, monkeypatch, plant)


async def test_a_restart_with_the_alert_gone_from_the_file_withdraws_it_and_forwards_nothing(rig, monkeypatch):
    r1 = rig()
    await kill_web(r1)
    r2 = rig(doc(rules="{ServiceDown: off}"), clock=Clock(r1.clock.t + 5.0))
    await r2.settle()
    assert r2.forwarded == [] and r2.book().firing(r2.clock.t) == []
    assert [(e["why"], e["held"]) for e in r2.log_lines("alert_withdrawn")] == [("target_gone", False)]
    assert await r2.gate() == "not_met"


async def test_a_log_line_the_restore_cannot_read_is_named_and_the_app_still_starts(rig):
    r1 = rig()
    r1.app.state.log.append("alert", source="builtin", fingerprint="x", status="firing")  # no id, no starts_at
    r2 = rig(clock=Clock(r1.clock.t + 5.0))
    assert [e["error"] for e in r2.log_lines("watch_restore_failed")] == ["ValueError"]
    assert r2.app.state.watcher is not None


# ======================================================================================================
# 8. A reload (M4) with the rule off: withdrawn, and the gate reads NOT_MET at once
# ======================================================================================================
async def withdraw_story(r: Rig, plant=None):
    await kill_web(r)
    assert await r.gate() == "met"
    if plant:
        plant(r)
    resp = await r.reload(doc(rules="{ServiceDown: off}"))
    assert resp.status_code == 200, resp.text
    assert await r.gate() == "not_met", "the gate must stop reading MET at once"
    assert (await r.alerts())["firing"] == []


async def test_a_reload_that_switches_the_rule_off_withdraws_the_alert_and_closes_the_gate_at_once(rig):
    r = rig()
    await withdraw_story(r)
    assert [(e["why"], e["held"], e["key"]) for e in r.log_lines("alert_withdrawn")] == [
        ("rule_off", True, "builtin:builtin/ServiceDown/web")]
    assert [a["status"] for a in r.forwarded] == ["firing"], "no resolve is sent: nothing showed it cleared"
    await r.tick(8)
    assert [a["status"] for a in r.forwarded] == ["firing"] and r.book().firing(r.clock.t) == []
    assert not r.log_lines("alert_expired"), "withdrawn is not expired again"


async def test_known_bad_a_reload_that_never_reaches_the_watcher_leaves_the_gate_open(rig):
    r = rig()
    with pytest.raises(AssertionError):
        await withdraw_story(r, plant=lambda rr: setattr(rr.app.state.watcher, "reload", lambda profile, now=None: rr.src))


async def test_a_reload_that_removes_the_service_withdraws_with_target_gone(rig):
    r = rig(doc(services=("web", "worker"), actions=RESTART))
    await kill_web(r)
    resp = await r.reload(doc(services=("worker",), actions="  restart_worker: {verb: restart, targets: [worker], mode: auto, budget: 5/h}\n"))
    assert resp.status_code == 200, resp.text
    assert [e["why"] for e in r.log_lines("alert_withdrawn")] == ["target_gone"]
    assert r.book().firing(r.clock.t) == []


# ======================================================================================================
# 9. A reload reaches the poll: a reading the new file adds is polled and read on the next tick
# ======================================================================================================
READY = "  web.ready: {probe: \"http://web:8000/ready\"}\n"


async def ready_read(r: Rig) -> bool:
    await r.tick()
    v = r.app.state.readings.read("web.ready")
    return v.state == "ok" and v.value == 1


async def test_a_reload_that_adds_a_reading_gets_it_polled_and_read_on_the_next_tick(rig):
    r = rig()
    await r.tick(3)
    assert not await ready_read(r), "not declared yet: unknown"
    resp = await r.reload(doc(readings=READY))
    assert resp.status_code == 200 and "watch_failed" not in resp.json(), resp.text
    assert await ready_read(r)


async def test_known_bad_a_reload_that_leaves_the_source_alone_never_polls_the_new_reading(rig, monkeypatch):
    from clockbot.watch.watcher import Watcher
    monkeypatch.setattr(Watcher, "reload", lambda self, profile, now=None: self.readings)
    r = rig()
    await r.tick(3)
    assert (await r.reload(doc(readings=READY))).status_code == 200
    assert not await ready_read(r)


async def test_a_reload_that_needs_a_new_source_replaces_it_and_stops_the_old_poll_first(rig):
    r = rig()
    events: list[str] = []
    orig = r.src.run

    async def run(stop):
        events.append("old started")
        try:
            await orig(stop)
        finally:
            events.append("old stopped")
    r.src.run = run
    old = r.src
    async with r.app.router.lifespan_context(r.app):
        for _ in range(100):
            if events:
                break
            await asyncio.sleep(0.02)
        assert events == ["old started"]
        resp = await r.reload(doc(builtin_extra=", disks: [/data]"))
        assert resp.status_code == 200, resp.text
        assert events == ["old started", "old stopped"], "the old poll stopped before the reload answered"
        new = r.app.state.readings
        assert new is not old and r.app.state.watcher.readings is new
        for _ in range(150):
            if new.read("web.up").state == "ok":
                break
            await asyncio.sleep(0.02)
        assert new.read("web.up").state == "ok", "the new source is being polled"
        assert new._hooks == [r.app.state.watcher.on_tick]


# ======================================================================================================
# 10. A reload that changes only resolve_after_s moves the book's expiry (the lead's note, P5-6 fix review)
# ======================================================================================================
async def expiry_story(r: Rig, new_s: int, wait_s: float) -> list:
    await kill_web(r)
    resp = await r.reload(doc(builtin_extra=f", resolve_after_s: {new_s}"))
    assert resp.status_code == 200, resp.text
    r.clock.t += wait_s     # nobody repeats the alert: the ticks stop
    return r.book().firing(r.clock.t)


async def test_a_reload_that_only_shortens_resolve_after_s_expires_the_builtin_alert_on_the_new_value(rig):
    r = rig(doc(builtin_extra=", resolve_after_s: 900"))
    assert await expiry_story(r, 120, 200.0) == [], "past the new 120 s, well inside the old 900 s"
    assert [a.name for a in r.app.state.intake.sweep(r.clock.t)] == ["ServiceDown"]
    assert len(r.log_lines("alert_expired")) == 1


async def test_a_reload_that_only_lengthens_resolve_after_s_keeps_the_alert_past_the_old_value(rig):
    r = rig(doc(builtin_extra=", resolve_after_s: 120"))
    held = await expiry_story(r, 3000, 1000.0)
    assert [a.name for a in held] == ["ServiceDown"]


async def test_known_bad_a_book_that_keeps_its_old_expiry_on_reload_still_holds_the_alert(rig, monkeypatch):
    monkeypatch.setattr(AlertBook, "set_resolve_after", lambda self, resolve_after: None)
    r = rig(doc(builtin_extra=", resolve_after_s: 900"))
    assert await expiry_story(r, 120, 200.0) != [], "the planted book never learned the new value"


async def test_the_sweep_logs_one_alert_expired_line_for_an_alert_nobody_repeats(rig):
    r = rig(doc(builtin_extra=", resolve_after_s: 120"))
    await kill_web(r)
    r.clock.t += 200
    assert [a.key for a in r.app.state.intake.sweep(r.clock.t)] == ["builtin:builtin/ServiceDown/web"]
    assert len(r.log_lines("alert_expired")) == 1
    assert (await r.alerts())["firing"] == []


# ======================================================================================================
# 11. page_untaken works on the new book
# ======================================================================================================
async def pages(r: Rig) -> list[dict]:
    return (await r.client.get("/v1/pages")).json()["pages"]


async def test_a_firing_builtin_alert_the_agent_never_took_pages_a_person(rig):
    r = rig(agent="absent")
    await kill_web(r)
    await r.settle()
    ps = await pages(r)
    assert [p["title"] for p in ps] == ["Clockbot did not take alert ServiceDown"]
    assert "builtin:builtin/ServiceDown/web" in " ".join(ps[0]["lines"])
    assert len(r.slept) == 1 and r.slept[0] == config.AGENT_RETRY_WAIT_S


async def untaken_resolved_during_the_wait(rig, monkeypatch, plant=False):
    r = rig(agent="absent")
    if plant:
        monkeypatch.setattr(AlertBook, "status", lambda self, key, now=None: "firing")
    fired = {"done": False}

    async def resolve_now():
        # the alert resolves while the ops API waits to retry the agent
        if not fired["done"]:
            fired["done"] = True
            a = r.book().firing(r.clock.t)[0]
            r.app.state.intake.accept([Alert(**{**a.__dict__, "status": "resolved", "ends_at": r.clock.t})], r.clock.t)
    r.on_nap = resolve_now
    await r.healthy()
    r.down.add("web")
    assert await r.until(lambda: r.log_lines("alert")), "ServiceDown never fired"   # no tick after the resolve
    await r.settle()
    assert [e["status"] for e in r.log_lines("alert")] == ["firing", "resolved"]
    assert await pages(r) == [], "an alert that resolved during the retry wait pages no one"


async def test_an_alert_that_resolved_during_the_retry_wait_pages_no_one(rig, monkeypatch):
    await untaken_resolved_during_the_wait(rig, monkeypatch)


async def test_known_bad_a_status_that_always_says_firing_pages_for_a_resolved_alert(rig, monkeypatch):
    with pytest.raises(AssertionError):
        await untaken_resolved_during_the_wait(rig, monkeypatch, plant=True)


# ======================================================================================================
# 12. The harness reset clears the watch state
# ======================================================================================================
async def reset_story(r: Rig, plant=False):
    await kill_web(r)
    first = (await r.alerts())["firing"][0]
    spy = []
    real = r.app.state.watcher.forecast.reset
    r.app.state.watcher.forecast.reset = lambda: (spy.append("forecast"), real())[1]
    if plant:
        r.app.state.watcher.reset = lambda: None
    resp = await r.client.post("/harness/reset", json={"epoch": "e-second"}, headers={"X-Harness-Key": "harness-test-key"})
    assert resp.status_code == 200, resp.text
    assert (await r.alerts())["firing"] == []
    assert r.app.state.watcher.tracker.firing() == [], "the tracker still holds the episode"
    assert spy == ["forecast"], "the forecast history is cleared"
    return first


async def test_the_harness_reset_clears_the_book_the_tracker_and_the_forecast_and_the_next_firing_is_a_new_episode(rig):
    r = rig()
    first = await reset_story(r)
    assert r.log_lines("alert") == [], "a new epoch: its log starts empty"
    assert await r.until(lambda: r.book().firing(r.clock.t))
    new = (await r.alerts())["firing"][0]
    assert new["id"] != first["id"] and len(r.log_lines("alert")) == 1


async def test_known_bad_a_reset_that_leaves_the_watcher_alone_is_caught(rig):
    r = rig()
    with pytest.raises(AssertionError):
        await reset_story(r, plant=True)


# ======================================================================================================
# 13. The free-hours skip is set at start
# ======================================================================================================
def render_doc(**kw):
    return doc(kind="render", actions="  restart_web: {verb: restart, targets: [web], mode: auto, budget: 5/h}\n", **kw)


async def test_a_render_service_with_unknown_plan_facts_is_not_probed_from_the_first_tick(rig):
    r = rig(render_doc(), kind="render")
    assert r.src._probe_skip == {"web": "free_hours"}, "set at start, before any tick"
    assert [(e["service"], e["why"]) for e in r.log_lines("probe_refused")] == [("web", "free_hours")]
    await r.tick(3)
    assert "web" not in r.probed
    up = r.src.read("web.up")
    assert up.state == "not_checked" and "free_hours" in (getattr(up, "why", "") or "")


async def test_known_bad_a_start_that_does_not_set_the_skip_probes_the_service(rig, monkeypatch):
    monkeypatch.setattr(opsapp, "_free_hours_skip", lambda profile, drivers, facts: {})
    r = rig(render_doc(), kind="render")
    await r.tick(3)
    assert "web" in r.probed and r.src._probe_skip == {}


async def test_free_hours_accept_probes_it(rig):
    r = rig(render_doc(builtin_extra=", free_hours: accept"), kind="render")
    assert r.src._probe_skip == {}
    await r.tick(2)
    assert "web" in r.probed


async def test_a_paid_plan_read_from_the_driver_lifts_the_skip_and_a_second_free_service_keeps_it(rig):
    r = rig(render_doc(), kind="render")
    r.drv.facts["web"] = {"free": False, "workspace": "w", "free_in_workspace": 1}
    async with r.app.router.lifespan_context(r.app):
        for _ in range(100):
            if r.src._probe_skip == {}:
                break
            await asyncio.sleep(0.02)
        assert r.src._probe_skip == {}, "a paid service is probed once the plan is read"
    r2 = rig(render_doc(), kind="render", folder="cfg2", data="data2")
    r2.drv.facts["web"] = {"free": True, "workspace": "w", "free_in_workspace": 2}
    async with r2.app.router.lifespan_context(r2.app):
        await asyncio.sleep(0.2)
        assert r2.src._probe_skip == {"web": "free_hours"}, "two free services in the workspace: not probed"
    assert [e["service"] for e in r2.log_lines("probe_refused")] == ["web"], "logged once, not on every round"


async def test_a_reload_that_says_free_hours_accept_probes_the_service_at_once(rig):
    r = rig(render_doc(), kind="render")
    assert r.src._probe_skip == {"web": "free_hours"}
    resp = await r.reload(render_doc(builtin_extra=", free_hours: accept"))
    assert resp.status_code == 200, resp.text
    assert r.app.state.readings._probe_skip == {}


async def test_a_docker_service_is_never_skipped(rig):
    r = rig()
    assert r.src._probe_skip == {} and r.log_lines("probe_refused") == []


# ======================================================================================================
# 14. Every job is in the ledger, and a killed job still gets its end
# ======================================================================================================
async def ledger_story(r: Rig, plant=None):
    await kill_web(r)
    r.drv.hang = True
    if plant:
        plant()
    resp = await r.run(wait_s=0.0)
    assert resp.status_code == 200, resp.text
    records = r.app.state.ledger.for_service("web", r.clock.t)
    assert len(records) == 1 and records[0].ended_at is None, "the job is in the ledger while it runs"
    kill = await r.client.post("/v1/kill")
    assert kill.status_code == 200
    await r.settle()
    for _ in range(50):
        if records[0].ended_at is not None:
            break
        await asyncio.sleep(0.02)
    assert records[0].ended_at is not None, "a killed job gets its end"


async def test_a_job_is_in_the_ledger_from_its_start_and_a_kill_gives_it_an_end(rig):
    await ledger_story(rig())


async def test_known_bad_a_ledger_that_never_ends_a_record_is_caught(rig, monkeypatch):
    with pytest.raises(AssertionError):
        await ledger_story(rig(), plant=lambda: monkeypatch.setattr(watcher_mod.JobLedger, "end", lambda *a, **k: None))


async def test_a_finished_job_has_an_end(rig):
    r = rig()
    await kill_web(r)
    resp = await r.run(wait_s=5.0)
    assert resp.status_code == 200 and resp.json()["status"] == "done", resp.text
    records = r.app.state.ledger.for_service("web", r.clock.t)
    assert len(records) == 1 and records[0].ended_at is not None and records[0].started_at <= records[0].ended_at


# ======================================================================================================
# 15. A readings source without tick hooks cannot run the rules: the start says so
# ======================================================================================================
async def test_a_source_that_cannot_carry_the_rules_is_named_in_the_log_not_silently_unwatched(rig):
    from tests.opsapi.test_p2_core_kit import Src47
    r = rig(source_cls=lambda profile, drivers, http, clock, **kw: Src47(clock))
    assert r.app.state.watcher is None
    lines = r.log_lines("watch_not_started")
    assert len(lines) == 1 and "tick hooks" in lines[0]["why"]


# ======================================================================================================
# 16. The rules engine called from a hook stays well under a second on a full sandbox profile (P5-5a review)
# ======================================================================================================
async def test_the_rules_stay_well_under_a_second_per_tick_on_the_full_sandbox_profile(tmp_path):
    text = (REPO / "sandbox" / "clockbot.yaml").read_text(encoding="utf-8").replace('rules: "off"', "rules: on")
    assert "rules: on" in text
    (tmp_path / "sandbox").mkdir()
    path = tmp_path / "sandbox" / "clockbot.yaml"
    path.write_text(text, encoding="utf-8", newline="\n")
    profile = load(path)
    clock = Clock(T0)
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200)))
    src = ReadingsSource(profile, {}, http, clock=clock, poll_s=POLL, log_tail=NoTail())
    log, sent = FakeLog(), []
    w = watcher_mod.Watcher(profile, src, AlertIntake(AlertBook(), log, sent.append), watcher_mod.JobLedger(clock), clock)
    seen: list[float] = []
    inner = w.on_tick

    async def timed(now):
        t = time.perf_counter()
        await inner(now)
        seen.append(time.perf_counter() - t)
    w.on_tick = timed
    assert w.attach()
    assert len(w._targets) >= 8, f"a full profile has many rule targets, not {len(w._targets)}"
    for _ in range(30):
        clock.t += POLL
        await src.tick(clock.t)
    assert len(seen) == 30
    print(f"slowest on_tick over 30 ticks: {max(seen):.4f} s, {len(w._targets)} targets")
    assert max(seen) < 0.5, f"the slowest tick took {max(seen):.3f} s"


async def test_a_watcher_that_cannot_apply_the_new_file_is_named_in_the_answer_and_the_log(rig, monkeypatch):
    from clockbot.watch.watcher import Watcher

    def boom(self, profile, now=None):
        raise RuntimeError("cannot build")
    monkeypatch.setattr(Watcher, "reload", boom)
    r = rig()
    resp = await r.reload(doc(readings=READY))
    assert resp.status_code == 200 and resp.json()["watch_failed"] == "RuntimeError", resp.text
    assert [e["error"] for e in r.log_lines("watch_reload_failed")] == ["RuntimeError"]


# ======================================================================================================
# 12. Fix run 1 (the P5-7 review): the sweep logs first, a reload drops a gone source's alerts, the tracker follows
#     an expiry-only reload, `late` marks the late resolve only, and a huge number never reaches a 500
# ======================================================================================================
async def test_a_log_that_refuses_alert_expired_once_leaves_no_expired_alert_without_its_line_so_a_restart_restores_nothing(rig):
    """L-3: the sweep writes `alert_expired` before it expires the key, so a refused line is retried by the next
    sweep; with the book first, the alert was expired for good with no line and a restart brought it back firing."""
    text = doc(builtin_extra=", resolve_after_s: 120")
    r1 = rig(text)
    await kill_web(r1)
    r1.clock.t += 200                      # nobody re-asserts: due to expire
    log, real, refused = r1.app.state.log, r1.app.state.log.append, []

    def refuse_once(kind, **fields):
        if kind == "alert_expired" and not refused:
            refused.append(kind)
            raise OSError("the disk is full")
        return real(kind, **fields)
    log.append = refuse_once
    with pytest.raises(OSError):
        r1.app.state.intake.sweep(r1.clock.t)
    assert refused and not r1.log_lines("alert_expired")
    assert r1.app.state.intake.book.status("builtin:builtin/ServiceDown/web") == "firing", "no line: not expired yet"
    assert [a.name for a in r1.app.state.intake.sweep(r1.clock.t)] == ["ServiceDown"], "the next sweep retries"
    log.append = real
    assert len(r1.log_lines("alert_expired")) == 1
    r2 = rig(text, clock=Clock(r1.clock.t + 5.0))      # a restart on the same data folder
    assert r2.log_lines("alert_restored") == [], "the alert came back firing after a restart"
    assert await r2.gate() == "not_met"


def test_sweep_writes_each_alert_expired_line_before_it_expires_that_key():
    ik, book, log, sent = intake_of(resolve_after={"builtin": 60})
    a, b = mk(fp="a"), mk(fp="b")
    ik.accept([a, b], 0.0)
    seen: list[tuple[str, str | None]] = []
    real = log.append

    def spy(kind, **fields):
        if kind == "alert_expired":
            seen.append((fields["key"], book.entry(fields["key"])["status"]))   # the book at the moment of the line
        return real(kind, **fields)
    log.append = spy
    assert [x.key for x in ik.sweep(100.0)] == [a.key, b.key]
    assert seen == [(a.key, "firing"), (b.key, "firing")]
    assert book.status(a.key) == "expired" and book.status(b.key) == "expired"


async def test_a_reload_that_removes_an_alert_source_withdraws_its_open_alerts_with_source_gone(rig):
    """L-1: the removed source's route answers 404 from then on, so its open alert can never resolve; it must not keep
    releasing a fix for the rest of its expiry."""
    r = rig()
    await r.healthy()
    assert (await r.am_alert(name="Down", service="web")).status_code == 200
    assert await r.gate() == "met", "an open alert of the am source releases restart_web"
    text = doc().replace(f"    - {AM}\n", "")
    assert "alertmanager" not in text
    resp = await r.reload(text)
    assert resp.status_code == 200, resp.text
    assert await r.gate() == "not_met"
    rows = r.log_lines("alert_withdrawn")
    assert [(e["key"], e["why"], e["held"]) for e in rows] == [("am:fp-am", "source_gone", True)]
    assert r.book().status("am:fp-am") == "expired" and not r.log_lines("alert_resolved")


async def test_a_reload_that_keeps_every_alert_source_withdraws_nothing_for_source_gone(rig):
    r = rig()
    await r.healthy()
    await r.am_alert(name="Down", service="web")
    resp = await r.reload(doc(builtin_extra=", resolve_after_s: 600"))
    assert resp.status_code == 200
    assert not [e for e in r.log_lines("alert_withdrawn") if e["why"] == "source_gone"]
    assert await r.gate() == "met"


async def test_the_source_gone_withdrawal_writes_its_line_before_the_book_changes(rig):
    r = rig()
    await r.healthy()
    await r.am_alert(name="Down", service="web")
    log, real, at_line = r.app.state.log, r.app.state.log.append, []

    def spy(kind, **fields):
        if kind == "alert_withdrawn" and fields.get("why") == "source_gone":
            at_line.append(r.book().status(fields["key"]))
        return real(kind, **fields)
    log.append = spy
    assert (await r.reload(doc().replace(f"    - {AM}\n", ""))).status_code == 200
    assert at_line == ["firing"], "the book held the alert when the line was written"


async def test_c2_lengthen_then_gap_book_and_tracker_agree(rig):
    """L-2: an expiry-only reload must reach the tracker too. If the tracker keeps its old (shorter) expiry, it opens a
    new episode in the gap that the book (on the longer expiry) still holds as the old one, and that new id then gets
    no line and no forward."""
    r = rig(doc(builtin_extra=", resolve_after_s: 120"))
    await kill_web(r)
    first = r.book().firing(r.clock.t)[0]
    resp = await r.reload(doc(builtin_extra=", resolve_after_s: 3000"))
    assert resp.status_code == 200, resp.text
    r.clock.t += 1000        # a 1000 s gap with no tick, between the old 120 and the new 3000
    await r.tick(1)
    book_now = r.book().firing(r.clock.t)
    tracker_now = r.app.state.watcher.tracker.firing()
    assert [a.id for a in book_now] == [a.id for a in tracker_now], "the book and the tracker name different episodes"
    assert [a.id for a in book_now] == [first.id]


def test_late_marks_only_the_resolved_line_that_followed_the_expiry_not_every_line_of_the_key():
    """L-4: one batch [resolved, firing] for an expired key: the resolved line is the late one; the firing line that
    follows it is a new episode, not late."""
    ik, book, log, sent = intake_of(resolve_after={"builtin": 100})
    a = mk()
    ik.accept([a], 0.0)
    ik.sweep(500.0)
    assert book.status(a.key) == "expired"
    late, again = mk(status="resolved", id=a.id), mk(t=700.0)
    assert ik.accept([late, again], 600.0) == [late, again]
    lines = [r for r in log.rows if r["kind"] == "alert"][1:]
    assert [(r["status"], r.get("late", False)) for r in lines] == [("resolved", True), ("firing", False)]
    assert book.status(a.key) == "firing"


def test_a_firing_for_an_expired_key_alone_and_a_resolved_after_a_resolved_are_not_late():
    ik, book, log, sent = intake_of(resolve_after={"builtin": 100})
    a = mk()
    ik.accept([a], 0.0)
    ik.sweep(500.0)
    ik.accept([mk(t=600.0)], 600.0)                      # expired -> firing: a new episode
    ik.accept([mk(status="resolved", t=600.0)], 610.0)   # firing -> resolved: a normal resolve
    assert ["late" in r for r in log.rows if r["kind"] == "alert"] == [False, False, False]


def test_rfc3339_of_an_integer_too_big_for_a_float_is_none_not_an_error():
    """L272: `math.isfinite(10**400)` raises OverflowError; it sits inside the `try` with the date conversion."""
    from clockbot.alerts.views import rfc3339
    assert rfc3339(10**400) is None and rfc3339(-(10**400)) is None
    assert rfc3339(float("inf")) is None and rfc3339(float("nan")) is None and rfc3339(None) is None
    assert rfc3339(True) is None and rfc3339("1") is None
    assert rfc3339(1_800_000_000) == "2027-01-15T08:00:00Z"


GENERIC_HOOK = ("{id: hook, kind: generic, secret_env: P2C_AM_TOKEN, auth: hmac, firing_values: [down], "
                "resolved_values: [up], fields: {name: n, status: s, service: svc, fingerprint: f, starts_at: t}}")


@pytest.mark.parametrize("t_text", ["1" + "0" * 400, "-1" + "0" * 400, "1e400", "-1e400", "NaN"])
async def test_a_signed_generic_body_whose_time_is_not_a_finite_number_is_accepted_and_starts_at_the_receive_time(rig, t_text):
    """The adapter's own rule: a sender's time format must never block an alert; one that is not read falls back to now.
    A huge int made `float()` raise OverflowError, which ended the request as an unhandled 500."""
    import hashlib
    import hmac
    r = rig(doc(sources_extra=GENERIC_HOOK))
    await r.healthy()
    raw = ('{"n": "Down", "s": "down", "svc": "web", "f": "g1", "t": ' + t_text + '}').encode()
    ts = str(int(r.clock.t))
    sig = hmac.new(AM_SECRET.encode(), f"{ts}.".encode() + raw, hashlib.sha256).hexdigest()
    headers = {"X-Clockbot-Signature": f"sha256={sig}", "X-Clockbot-Timestamp": ts, "Content-Type": "application/json"}
    resp = await r.client.post("/v1/alerts/in/hook", content=raw, headers=headers)
    assert resp.status_code == 200, resp.text
    firing = (await r.alerts())["firing"]
    assert [a["key"] for a in firing] == ["hook:g1"]
    assert firing[0]["starts_at"] == agent_view(mk(t=r.clock.t))["starts_at"], "the receive time"


async def test_a_signed_generic_body_with_a_normal_time_keeps_it(rig):
    import hashlib
    import hmac
    r = rig(doc(sources_extra=GENERIC_HOOK))
    await r.healthy()
    raw = b'{"n": "Down", "s": "down", "svc": "web", "f": "g2", "t": 1799999000}'
    ts = str(int(r.clock.t))
    sig = hmac.new(AM_SECRET.encode(), f"{ts}.".encode() + raw, hashlib.sha256).hexdigest()
    headers = {"X-Clockbot-Signature": f"sha256={sig}", "X-Clockbot-Timestamp": ts, "Content-Type": "application/json"}
    assert (await r.client.post("/v1/alerts/in/hook", content=raw, headers=headers)).status_code == 200
    assert (await r.alerts())["firing"][0]["starts_at"] == agent_view(mk(t=1799999000.0))["starts_at"]


# ======================================================================================================
# 13. Fix run 2: a restart does not restore a firing alert whose last evidence is older than its expiry
# ======================================================================================================
RESTART_NO_WHEN = '  restart_web: {verb: restart, targets: [web], mode: auto, budget: 5/h}\n'
EXPIRY_120 = ", resolve_after_s: 120"
WEB_KEY = "builtin:builtin/ServiceDown/web"


async def refused_expiry_story(rig, gap_s: float):
    """r1: ServiceDown on web fires (expiry 120 s) and nobody re-asserts it for `gap_s`; the sweep's `alert_expired`
    line is refused, so the log's last word on the key is still `firing`. Then Clockbot restarts (r2)."""
    text = doc(actions=RESTART_NO_WHEN, builtin_extra=EXPIRY_120)
    r1 = rig(text)
    await kill_web(r1)
    assert await r1.gate() == "met"
    r1.clock.t += gap_s
    log, real = r1.app.state.log, r1.app.state.log.append

    def refuse(kind, **fields):
        if kind == "alert_expired":
            raise OSError("the disk is full")
        return real(kind, **fields)
    log.append = refuse
    try:
        r1.app.state.intake.sweep(r1.clock.t)
    except OSError:
        pass
    log.append = real
    assert not r1.log_lines("alert_expired")
    return text, r1, rig(text, clock=Clock(r1.clock.t + 5.0))


async def test_a_restart_before_the_next_sweep_expires_a_stale_firing_alert_and_a_fix_that_needs_it_is_not_released(rig):
    """(a) the review's case: the refused line, then a restart before any sweep retried it."""
    text, r1, r2 = await refused_expiry_story(rig, 200.0)
    assert [e["key"] for e in r2.log_lines("alert_expired")] == [WEB_KEY]
    assert r2.log_lines("alert_restored") == [], "it must not come back firing"
    assert r2.book().status(WEB_KEY) is None and r2.book().firing(r2.clock.t) == []
    r2.down.add("web")                            # still down: the action's own trigger reads it
    await r2.settle()
    assert await r2.gate() == "not_met"
    body = await r2.check("restart_web")
    assert body["would_run"] is False
    assert [c["name"] for c in body["checks"] if c["state"] != "met"] == ["runbook_allows"], "the alert was the only reason"
    resp = await r2.run(wait_s=5.0)
    assert resp.status_code == 409 and resp.json().get("reason") == "precondition_not_met", resp.text
    exp = r2.log_lines("alert_expired")[0]       # the sweep's own line: the same fields
    assert {k: exp[k] for k in ("alertname", "status", "fingerprint", "service", "source", "key", "id")} == {
        "alertname": "ServiceDown", "status": "firing", "fingerprint": "builtin/ServiceDown/web", "service": "web",
        "source": "builtin", "key": WEB_KEY, "id": r1.book().entry(WEB_KEY)["alert"].id}


async def test_control_a_firing_alert_still_inside_its_expiry_is_restored_firing_and_still_releases(rig):
    """(b) 60 s of silence against a 120 s expiry: restored as today, the gate reads it, the fix runs."""
    text = doc(actions=RESTART_NO_WHEN, builtin_extra=EXPIRY_120)
    r1 = rig(text)
    await kill_web(r1)
    r1.clock.t += 60.0
    r2 = rig(text, clock=Clock(r1.clock.t + 5.0))
    assert len(r2.log_lines("alert_restored")) == 1 and not r2.log_lines("alert_expired")
    assert r2.book().status(WEB_KEY) == "firing"
    r2.down.add("web")                            # still down: the action's own trigger reads it
    await r2.settle()
    assert await r2.gate() == "met"
    body = await r2.check("restart_web")
    assert body["would_run"] is True, [(c["name"], c["state"]) for c in body["checks"] if c["state"] != "met"]
    resp = await r2.run(wait_s=5.0)
    assert resp.status_code == 200 and resp.json()["status"] == "done", resp.text


async def test_the_restore_writes_one_alert_expired_line_per_stale_key_and_none_again_on_the_next_restart(rig):
    """(c) the line is the log's word that ends the key: a second restart finds nothing to expire."""
    text, r1, r2 = await refused_expiry_story(rig, 200.0)
    assert len(r2.log_lines("alert_expired")) == 1
    r3 = rig(text, clock=Clock(r2.clock.t + 5.0))
    assert len(r3.log_lines("alert_expired")) == 1, "written once, not again by the second restart"
    assert r3.log_lines("alert_restored") == [] and await r3.gate() == "not_met"
    r4 = rig(text, clock=Clock(r3.clock.t + 5.0))
    assert len(r4.log_lines("alert_expired")) == 1 and r4.book().status(WEB_KEY) is None


async def test_a_stale_alert_that_fires_again_on_fresh_samples_is_a_new_episode(rig):
    text, r1, r2 = await refused_expiry_story(rig, 200.0)
    r2.down.add("web")
    assert await r2.until(lambda: r2.book().firing(r2.clock.t), limit=40)
    new = r2.book().firing(r2.clock.t)[0]
    assert new.id != r1.book().entry(WEB_KEY)["alert"].id and await r2.gate() == "met"


# ---- extra-review leads of fix run 1 (probes: both NOT REAL, pinned as tests) -------------------------------------
def test_an_alert_exactly_at_its_deadline_is_neither_due_nor_expired_and_one_tick_past_it_both_agree():
    """due(), expire(), firing() and status() use one boundary: past the deadline means strictly more than it."""
    for now, past in ((100.0, False), (100.5, True)):
        book = AlertBook({"builtin": 100})
        a = mk()
        book.ingest([a], 0.0)
        assert (book.due(now) == [a]) is past
        assert (book.firing(now) == []) is past
        assert (book.status(a.key, now) == "expired") is past
        assert (book.expire(now) == [a]) is past
    book = AlertBook({"builtin": 100})
    book.ingest([mk()], 0.0)
    assert [x.key for x in book.due(101.0)] == [x.key for x in book.expire(101.0)]
    assert book.due(101.0) == [] and book.expire(101.0) == [], "nothing is listed twice"


@pytest.mark.parametrize("t_text", ['"1e400"', '"inf"', '"-inf"', '"NaN"', '"Infinity"', '"1e999999999"', '""'])
async def test_a_signed_generic_body_whose_time_is_a_string_that_reads_as_no_number_starts_at_the_receive_time(rig, t_text):
    import hashlib
    import hmac
    r = rig(doc(sources_extra=GENERIC_HOOK))
    await r.healthy()
    raw = ('{"n": "Down", "s": "down", "svc": "web", "f": "g3", "t": ' + t_text + '}').encode()
    ts = str(int(r.clock.t))
    sig = hmac.new(AM_SECRET.encode(), f"{ts}.".encode() + raw, hashlib.sha256).hexdigest()
    headers = {"X-Clockbot-Signature": f"sha256={sig}", "X-Clockbot-Timestamp": ts, "Content-Type": "application/json"}
    resp = await r.client.post("/v1/alerts/in/hook", content=raw, headers=headers)
    assert resp.status_code == 200, resp.text
    firing = (await r.alerts())["firing"]
    assert [a["key"] for a in firing] == ["hook:g3"]
    assert firing[0]["starts_at"] == agent_view(mk(t=r.clock.t))["starts_at"], "the receive time, not inf and not a 500"


async def test_a_reload_that_removes_the_builtin_source_withdraws_its_alert_once_not_twice(rig):
    """Extra-review lead L117: the watcher withdraws the built-in key (`target_gone`); the source_gone loop reads
    `book.firing`, which no longer lists it, so no second line is written."""
    r = rig()
    await kill_web(r)
    text = doc().replace("    - {id: builtin, kind: builtin, rules: on}\n", "")
    assert "kind: builtin" not in text
    assert (await r.reload(text)).status_code == 200
    rows = [(e["key"], e["why"], e["held"]) for e in r.log_lines("alert_withdrawn")]
    assert rows == [(WEB_KEY, "target_gone", True)], rows
    assert await r.gate() == "not_met"


def test_withdraw_is_idempotent_the_second_call_finds_nothing_firing_and_changes_nothing():
    ik, book, log, sent = intake_of()
    a = mk()
    ik.accept([a], 0.0)
    assert ik.withdraw(a.key, "source_gone", 1.0) is True
    assert ik.withdraw(a.key, "source_gone", 2.0) is False
    assert book.status(a.key) == "expired" and [r["held"] for r in log.rows if r["kind"] == "alert_withdrawn"] == [True, False]
