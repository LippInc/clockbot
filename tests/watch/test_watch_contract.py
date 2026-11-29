"""Part 5 contract tests for `clockbot.watch`: the built-in rules, end to end on a real readings source.

Written blind: from the design map (sections 1.1-1.8, 3.1, 4.1-4.7), the lead's calls (p5-common.md),
the defaults table and the contract, never from the builder's code. Everything goes through the
section 4.7 names: `ReadingsSource` (real, with an httpx MockTransport and a fake driver),
`Watcher(profile, readings, intake, jobs, clock)` with `on_tick`, `restore`, `reload`, and
`settings.targets(profile)`. The intake is a fake with the five calls of section 4.2
(`accept`, `restore`, `reforward`, `withdraw`, `sweep`); a rule's record is judged by what the
intake receives.

Known-bads covered, each a test that goes red when the piece is wrong:
  H1  a 75 s boot after a start or a release, and a 70 s wake at watch-start, page nothing.
  H4  an OOM and a restart inside 20 s gives OutOfMemory (and it is never held off).
  H5  a crash loop while the driver's count is absent gives CrashLooping; ServiceDown is not held
      for 10 minutes; an operator restart of a healthy app is not a crash.
  M2  a deploy that never comes up pages by start_s + 29 s, for a start or a release.
  M3  a restart while firing and the service still down forwards once, never at restore.
  M4  a reload with the rule off withdraws the alert and sends no resolve; a gone target too.
  M9  blind gives one WatcherBlind and no ServiceDown; a one-service kill is not blind.
  M10 a flat 0.93 gives no MemoryHigh; a rising one and 0.97 do; a plateau clears once.
  L2  a service with no health ends its hold-off on `running == 1`.
  Core: a kill is in the book by K + 30 at every phase, slow gives SlowResponses and no
        ServiceDown, resolved is sent once, a refire is a new episode, `rules: off` evaluates nothing.
"""
from __future__ import annotations

import asyncio
import contextlib
import datetime
import importlib
import inspect
import shutil
import socket
from collections import namedtuple

import httpx
import pytest

from clockbot.profile import load
from clockbot.readings import ReadingsSource

DU = namedtuple("DU", ["total", "used", "free"])
SERVICE_NAME = "web"


# ---- names, looked up per test ---------------------------------------------------------------

def need(obj, name, where):
    if not hasattr(obj, name):
        pytest.fail(f"{where}.{name} is missing (design map 4.7)")
    return getattr(obj, name)


def watcher_cls():
    try:
        mod = importlib.import_module("clockbot.watch.watcher")
    except ImportError as err:
        pytest.fail(f"clockbot.watch.watcher is missing (design map 4.7): {err}")
    return need(mod, "Watcher", "clockbot.watch.watcher")


async def maybe(x):
    return await x if inspect.isawaitable(x) else x


# ---- fakes -----------------------------------------------------------------------------------

class FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


class FakeDriver:
    def __init__(self, **state):
        self.state_dict = {"running": True, "oom": False, "memory_ratio": 0.4, "last_change_at": 500.0,
                           **state}

    async def state(self, service):
        return dict(self.state_dict)


class Web:
    def __init__(self):
        self.mode: dict[str, str] = {}
        self.delay: dict[str, float] = {}

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if self.delay.get(host):
            await asyncio.sleep(self.delay[host])
        mode = self.mode.get(host, "up")
        if mode == "refused":
            raise httpx.ConnectError("refused", request=request) from ConnectionRefusedError(111, "refused")
        if mode == "timeout":
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(200, text="ok")


class _Ret(list):
    """What a fake intake call returns: iterable like the changed list, and awaitable like a coroutine."""

    def __await__(self):
        return list(self)
        yield


FIELDS = ("id", "source", "name", "status", "severity", "fingerprint", "service", "starts_at", "ends_at",
          "labels", "annotations")


def view(alert) -> dict:
    return {k: (alert.get(k) if isinstance(alert, dict) else getattr(alert, k, None)) for k in FIELDS}


def secs(x):
    """A record time as unix seconds, whether the record holds seconds or RFC 3339 text."""
    if x is None or isinstance(x, (int, float)):
        return x
    return datetime.datetime.fromisoformat(str(x).replace("Z", "+00:00")).timestamp()


class FakeIntake:
    """The five calls of design map 4.2, recorded with the tick time they came in."""

    def __init__(self):
        self.accepts: list[tuple[float, dict]] = []
        self.restores: list[tuple[float, list[dict]]] = []
        self.reforwards: list[tuple[float, dict]] = []
        self.withdrawals: list[tuple[float, str, str]] = []
        self.sweeps: list[float] = []

    def accept(self, alerts, now):
        self.accepts += [(now, view(a)) for a in alerts]
        return _Ret()

    def restore(self, alerts, now):
        self.restores.append((now, [view(a) for a in alerts]))
        return _Ret()

    def reforward(self, alert, now):
        self.reforwards.append((now, view(alert)))
        return _Ret()

    def withdraw(self, key, why, now):
        self.withdrawals.append((now, key, why))
        return _Ret()

    def sweep(self, now):
        self.sweeps.append(now)
        return _Ret()

    # -- what the tests ask --
    def named(self, name, status=None, service=None):
        return [(t, a) for t, a in self.accepts if a["name"] == name
                and (status is None or a["status"] == status)
                and (service is None or a["service"] == service)]

    def fired(self, name, service=None):
        return self.named(name, "firing", service)

    def resolved(self, name, service=None):
        return self.named(name, "resolved", service)

    def first_fire(self, name, service=None):
        rows = self.fired(name, service)
        return rows[0][0] if rows else None

    def ids(self, name, status="firing", service=None):
        return {a["id"] for _t, a in self.named(name, status, service)}

    def names(self):
        return {a["name"] for _t, a in self.accepts}


class NullJobs:
    """No Clockbot job ever ran. Anything the watcher asks of it reads as empty."""
    results: dict = {}
    current = None
    busy = False

    def __iter__(self):
        return iter(())

    def __len__(self):
        return 0

    def entries(self, *a, **k):
        return []

    def __getattr__(self, name):
        return lambda *a, **k: []


# ---- the world -------------------------------------------------------------------------------

def profile_text(*, services="web", rules="on", impact="", disks="", extra_top=""):
    blocks = {
        "web": '  web:\n    platform: {kind: docker, project: notes, service: web}\n'
               '    health: "http://web:8000/healthz"\n',
        "db": '  db:\n    platform: {kind: docker, project: notes, service: db}\n'
              '    health: "http://db:8000/healthz"\n',
        "worker": '  worker:\n    platform: {kind: docker, project: notes, service: worker}\n',
    }
    body = "".join(blocks[s] for s in services.split(","))
    if rules == "on" or rules == "off":
        rules_line = f"      rules: {rules}\n"
    else:
        rules_line = "      rules:\n" + "".join(f"        {l}\n" for l in rules.splitlines())
    disks_line = f"      disks: {disks}\n" if disks else ""
    return ("version: 1\napp: {name: notes}\nservices:\n" + body + impact + extra_top
            + "alerts:\n  sources:\n    - id: builtin\n      kind: builtin\n" + rules_line + disks_line)


class World:
    """A real ReadingsSource over fakes, a real Watcher over it, a fake intake, a fake clock.
    `await w.tick(n)` advances n ticks of 10 s and runs the readings tick, whose hook runs the rules."""

    _n = 0

    def __init__(self, tmp_path, text=None, *, control=None, state=None, start=1000.0, register=True,
                 jobs=None, build_watcher=True):
        World._n += 1
        self.dir = tmp_path
        self.path = tmp_path / f"clockbot{World._n}.yaml"
        self.path.write_text(text or profile_text(), encoding="utf-8")
        self.profile = load(self.path)
        self.web = Web()
        self.driver = FakeDriver(**(state or {}))
        self.clock = FakeClock(start - 10.0)
        self.t = start - 10.0
        http = httpx.AsyncClient(transport=httpx.MockTransport(self.web))
        kw = {"control": control} if control else {}
        self.src = ReadingsSource(self.profile, {"docker": self.driver}, http, clock=self.clock, **kw)
        self.intake = FakeIntake()
        self.watcher = None
        if build_watcher:
            self.watcher = watcher_cls()(self.profile, self.src, self.intake, jobs or NullJobs(), self.clock)
            if register:
                need(self.src, "add_tick_hook", "ReadingsSource")(self.watcher.on_tick)

    async def tick(self, n=1):
        for _ in range(n):
            self.t += 10.0
            self.clock.now = self.t
            await need(self.src, "tick", "ReadingsSource")(self.t)


async def drive(w, until, limit=40):
    """Tick until `until()` is true or `limit` ticks pass. Returns the tick count."""
    for i in range(limit):
        if until():
            return i
        await w.tick()
    return limit


# =============================================================================================
# targets: one per (rule, target), each with its fingerprint (P5-2, through settings.targets)
# =============================================================================================

def fingerprint_of(target):
    for key in ("fingerprint", "fp"):
        if isinstance(target, dict) and key in target:
            return target[key]
        if hasattr(target, key):
            return getattr(target, key)
    pytest.fail(f"Target has no `fingerprint` (design map 1.2 and P5-2 'each with its fingerprint'): {target!r}")


def targets_of(profile):
    try:
        mod = importlib.import_module("clockbot.watch.settings")
    except ImportError as err:
        pytest.fail(f"clockbot.watch.settings is missing (design map 4.7): {err}")
    return {fingerprint_of(t) for t in need(mod, "targets", "clockbot.watch.settings")(profile)}


def load_text(tmp_path, text, name="t.yaml"):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return load(p)


FOUR = ('  web:\n    platform: {kind: docker, project: notes, service: web}\n'
        '    health: "http://web:8000/healthz"\n{web_rules}'
        '  db:\n    platform: {kind: docker, project: notes, service: db}\n'
        '    health: "http://db:8000/healthz"\n'
        '  worker:\n    platform: {kind: docker, project: notes, service: worker}\n'
        '  ext:\n    platform: {kind: external}\n')
IMPACT2 = ('impact:\n  - {reading: web.up, op: "==", value: 1}\n'
           '  - {reading: web.latency_s, op: "<", value: 1.5}\n  - {reading: db.up, op: "==", value: 1}\n')


def four_text(web_rules="", app_rules="on", disks='["/var/log/notes"]'):
    rules = "      rules: on\n" if app_rules == "on" else "      rules:\n" + "".join(
        f"        {l}\n" for l in app_rules.splitlines())
    if app_rules == "off":
        rules = "      rules: off\n"
    return ("version: 1\napp: {name: notes}\nservices:\n" + FOUR.replace("{web_rules}", web_rules)
            + IMPACT2 + "alerts:\n  sources:\n    - id: builtin\n      kind: builtin\n" + rules
            + (f"      disks: {disks}\n" if disks else ""))


def fp(rule, target):
    return f"builtin/{rule}/{target}"


def test_targets_are_one_per_rule_and_target_with_the_documented_fingerprint(tmp_path):
    got = targets_of(load_text(tmp_path, four_text()))
    want = set()
    for s in ("web", "db", "worker"):
        want |= {fp("ServiceDown", s), fp("CrashLooping", s), fp("MemoryHigh", s), fp("OutOfMemory", s)}
    want |= {fp("SlowResponses", "web"), fp("SlowResponses", "db")}          # health only
    want |= {fp("CustomerCheckFailing", "web"), fp("CustomerCheckFailing", "db")}   # grouped by service
    want |= {fp("DiskFilling", "disk:/var/log/notes"), fp("DiskFillingSoon", "disk:/var/log/notes")}
    want |= {fp("WatcherBlind", "app")}
    assert got == want, (sorted(got - want), sorted(want - got))   # ext has none; worker has no Slow


def test_a_service_with_no_health_gets_no_slow_target_and_an_external_one_gets_nothing(tmp_path):
    got = targets_of(load_text(tmp_path, four_text()))
    assert fp("SlowResponses", "worker") not in got        # known-bad: a Slow target without health
    assert not [g for g in got if g.endswith("/ext")], got  # no runtime readings, no health


def test_rules_off_gives_no_targets_at_all(tmp_path):
    assert targets_of(load_text(tmp_path, four_text(app_rules="off"))) == set()


def test_the_app_map_turns_a_rule_off_for_every_service(tmp_path):
    got = targets_of(load_text(tmp_path, four_text(app_rules="SlowResponses: off\nWatcherBlind: off")))
    assert not [g for g in got if "/SlowResponses/" in g or "/WatcherBlind/" in g]
    assert fp("ServiceDown", "web") in got


def test_a_service_off_turns_the_rule_off_for_that_service_only(tmp_path):
    web_rules = "    rules:\n      OutOfMemory: off\n"
    got = targets_of(load_text(tmp_path, four_text(web_rules=web_rules)))
    assert fp("OutOfMemory", "web") not in got            # known-bad: a service `off` that leaves it on
    assert fp("OutOfMemory", "db") in got


def test_the_service_map_wins_over_the_app_map(tmp_path):
    # app: off, service: on -> on for that service; app: on, service: off -> off for that service
    on_for_web = four_text(web_rules="    rules:\n      MemoryHigh: on\n", app_rules="MemoryHigh: off")
    got = targets_of(load_text(tmp_path, on_for_web, "a.yaml"))
    assert fp("MemoryHigh", "web") in got                  # known-bad: the app map overrides the service map
    assert fp("MemoryHigh", "db") not in got
    off_for_web = four_text(web_rules="    rules:\n      MemoryHigh: off\n", app_rules="MemoryHigh: on")
    got = targets_of(load_text(tmp_path, off_for_web, "b.yaml"))
    assert fp("MemoryHigh", "web") not in got and fp("MemoryHigh", "db") in got


def test_a_disk_named_twice_is_one_target(tmp_path):
    text = four_text(disks='["/var/log/notes"]').replace(
        "impact:\n", 'impact:\n  - {reading: "disk./var/log/notes.used_ratio", op: "<", value: 0.9}\n')
    got = targets_of(load_text(tmp_path, text))
    assert sum(1 for g in got if g == fp("DiskFilling", "disk:/var/log/notes")) == 1


def test_an_impact_line_with_no_service_goes_to_app_when_there_are_several_services(tmp_path):
    text = four_text().replace(
        "impact:\n", 'impact:\n  - {reading: "disk./var/log/notes.used_ratio", op: "<", value: 0.9}\n')
    got = targets_of(load_text(tmp_path, text))
    assert fp("CustomerCheckFailing", "app") in got


# =============================================================================================
# the core gates: a kill, slow, resolved once, a refire
# =============================================================================================

async def killed_world(tmp_path, phase, **kw):
    w = World(tmp_path, **kw)
    await w.tick(7)                                 # 1000..1060, healthy
    kill = w.t + phase                              # the app dies `phase` s after the last probe
    w.web.mode["web"] = "refused"
    return w, kill


@pytest.mark.parametrize("phase", [0.5, 2.5, 4.5, 6.5, 8.5, 9.5])
async def test_a_kill_is_in_the_book_by_k_plus_30_at_every_phase(tmp_path, phase):
    w, kill = await killed_world(tmp_path, phase)
    await drive(w, lambda: w.intake.fired("ServiceDown"), 12)
    t = w.intake.first_fire("ServiceDown")
    assert t is not None, "no ServiceDown within 12 ticks of a kill"
    assert 20 < t - kill <= 30, f"ServiceDown at K+{t - kill:.1f}: the tick returns by K+39, inside 45 s"


async def test_the_firing_record_has_the_documented_shape(tmp_path):
    w, _ = await killed_world(tmp_path, 3.5)
    await drive(w, lambda: w.intake.fired("ServiceDown"), 12)
    t, a = w.intake.fired("ServiceDown")[0]
    assert a["source"] == "builtin" and a["service"] == "web"
    assert a["fingerprint"] == "builtin/ServiceDown/web"
    assert (a["severity"] or a["labels"].get("severity")) == "critical"
    labels = a["labels"]
    assert labels["alertname"] == "ServiceDown" and labels["rule"] == "ServiceDown"
    assert labels["target"] == "web" and labels["service"] == "web"      # H6: builtin alerts carry service
    assert secs(a["starts_at"]) == pytest.approx(t - 20.0)               # tick minus the fire hold
    assert a["id"]


async def test_nothing_else_fires_on_a_plain_kill_and_the_alert_is_not_repeated_as_new(tmp_path):
    w, _ = await killed_world(tmp_path, 3.5)
    await w.tick(16)
    assert w.intake.names() == {"ServiceDown"}, w.intake.names()
    assert len(w.intake.ids("ServiceDown")) == 1      # re-asserts carry the one id


async def test_resolved_is_sent_once_with_the_same_id_after_a_minute_of_good_probes(tmp_path):
    w, kill = await killed_world(tmp_path, 3.5)
    await drive(w, lambda: w.intake.fired("ServiceDown"), 12)
    w.web.mode["web"] = "up"
    back = w.t + 10.0                                  # the first good probe is the next tick
    await w.tick(14)
    rows = w.intake.resolved("ServiceDown")
    assert len(rows) == 1, f"{len(rows)} resolved records"            # sent once
    t, a = rows[0]
    assert 50 <= t - back <= 79, f"resolved at R+{t - back:.0f}"
    assert a["id"] in w.intake.ids("ServiceDown")
    assert secs(a["ends_at"]) == pytest.approx(t)
    n = len(w.intake.accepts)
    await w.tick(6)
    assert len(w.intake.accepts) == n, "the target kept talking after it resolved"


async def test_a_refire_is_a_new_episode_with_a_new_start_and_id(tmp_path):
    w, _ = await killed_world(tmp_path, 3.5)
    await drive(w, lambda: w.intake.fired("ServiceDown"), 12)
    w.web.mode["web"] = "up"
    await w.tick(12)
    assert w.intake.resolved("ServiceDown")
    w.web.mode["web"] = "refused"
    await w.tick(6)
    ids = w.intake.ids("ServiceDown")
    assert len(ids) == 2, ids
    starts = sorted({secs(a["starts_at"]) for _t, a in w.intake.fired("ServiceDown")})
    assert len(starts) == 2


async def test_a_pod_failure_with_acting_set_still_pages_inside_the_gate(tmp_path):
    """k8s sets acting 1 while a failed pod is replaced. An acting-armed hold-off would hold the
    page past the 45 s gate (design map D4)."""
    w = World(tmp_path)
    await w.tick(7)
    kill = w.t + 4.5
    w.web.mode["web"] = "refused"
    w.driver.state_dict["acting"] = True
    await drive(w, lambda: w.intake.fired("ServiceDown"), 12)
    assert w.intake.first_fire("ServiceDown") - kill <= 30


# =============================================================================================
# slow gives SlowResponses, not ServiceDown (tuned so the test does not wait seconds per probe)
# =============================================================================================

SLOW_RULES = "SlowResponses: {above_s: 0.1}"
SLOW_PAGE_S = 0.25      # above 0.1 and well above the clear line 0.075; a fast MockTransport answer is ~ms


async def test_a_slow_page_gives_slow_responses_and_never_service_down(tmp_path):
    w = World(tmp_path, profile_text(rules=SLOW_RULES))
    await w.tick(5)
    onset = w.t + 10.0
    w.web.delay["web"] = SLOW_PAGE_S
    await w.tick(12)
    t = w.intake.first_fire("SlowResponses")
    assert t is not None, "no SlowResponses for a page above above_s held 60 s"
    assert 50 <= t - onset <= 79, f"SlowResponses at S+{t - onset:.0f}"
    assert not w.intake.named("ServiceDown"), "a slow page must never read as down"
    a = w.intake.fired("SlowResponses")[0][1]
    assert a["fingerprint"] == "builtin/SlowResponses/web" and a["service"] == "web"
    assert (a["severity"] or a["labels"].get("severity")) == "warning"


async def test_slow_responses_resolves_once_after_a_minute_of_fast_pages(tmp_path):
    w = World(tmp_path, profile_text(rules=SLOW_RULES))
    await w.tick(5)
    w.web.delay["web"] = SLOW_PAGE_S
    await drive(w, lambda: w.intake.fired("SlowResponses"), 14)
    w.web.delay["web"] = 0.0
    back = w.t + 10.0
    await w.tick(14)
    rows = w.intake.resolved("SlowResponses")
    assert len(rows) == 1 and 50 <= rows[0][0] - back <= 79, rows


async def test_slow_with_some_timeouts_still_gives_slow_responses_and_no_service_down(tmp_path):
    w = World(tmp_path, profile_text(rules=SLOW_RULES))
    await w.tick(5)
    onset = w.t + 10.0
    for i in range(14):                      # slow, slow, slow, timeout, ...
        w.web.delay["web"] = SLOW_PAGE_S
        w.web.mode["web"] = "timeout" if i % 4 == 3 else "up"
        await w.tick()
    t = w.intake.first_fire("SlowResponses")
    assert t is not None, "mixed slow and failing pages never gave SlowResponses"
    assert t - onset <= 90
    assert not w.intake.named("ServiceDown")


async def test_a_fast_page_that_is_half_down_gives_service_down_and_no_slow_responses(tmp_path):
    w = World(tmp_path, profile_text(rules=SLOW_RULES))
    await w.tick(5)
    onset = w.t + 10.0
    for i in range(18):                      # down, up, down, up ... : never 20 s in a row
        w.web.mode["web"] = "refused" if i % 2 == 0 else "up"
        await w.tick()
    t = w.intake.first_fire("ServiceDown")
    assert t is not None, "a flapping service never reached ServiceDown's second trigger"
    assert 90 <= t - onset <= 150, f"flapping paged at {t - onset:.0f} s"
    assert not w.intake.named("SlowResponses"), "a page with no slow tick must not be SlowResponses B"


# =============================================================================================
# H1 / M2: boots, wakes and deploys
# =============================================================================================

@pytest.mark.parametrize("event", ["last_change_at", "release_at"])
async def test_a_75_s_boot_after_a_start_or_a_release_pages_nothing(tmp_path, event):
    w = World(tmp_path, state={"release_at": 400.0})      # a release id the driver already reports
    await w.tick(4)
    w.web.mode["web"] = "refused"
    w.driver.state_dict[event] = w.t + 5.0              # one new value: one start (or one release)
    await w.tick(8)                                     # down for 75 s (8 ticks), the start seen at once
    w.web.mode["web"] = "up"
    await w.tick(20)
    assert w.intake.accepts == [], w.intake.names()     # known-bad: B's window holds the boot samples


async def test_a_70_s_wake_at_watch_start_pages_nothing(tmp_path):
    w = World(tmp_path)
    w.web.mode["web"] = "refused"
    await w.tick(7)                                     # Clockbot starts while the app is waking
    w.web.mode["web"] = "up"
    await w.tick(20)
    assert w.intake.accepts == [], w.intake.names()


async def test_the_same_boot_that_never_ends_does_page(tmp_path):
    """The control of the two tests above: the quiet is the hold-off, not a rule that cannot fire."""
    w = World(tmp_path)
    await w.tick(4)
    w.web.mode["web"] = "refused"
    w.driver.state_dict["last_change_at"] = w.t + 5.0
    await w.tick(20)
    assert w.intake.fired("ServiceDown")


@pytest.mark.parametrize("changed", [("release_at",), ("last_change_at",), ("release_at", "last_change_at")])
async def test_a_deploy_that_never_comes_up_pages_by_start_s_plus_29(tmp_path, changed):
    w = World(tmp_path, state={"release_at": 400.0})      # a release id the driver already reports
    await w.tick(4)
    w.web.mode["web"] = "refused"
    for key in changed:
        w.driver.state_dict[key] = w.t + 5.0
    armed = w.t + 10.0
    await w.tick(1)
    await drive(w, lambda: w.intake.fired("ServiceDown"), 25)
    t = w.intake.first_fire("ServiceDown")
    assert t is not None, "a deploy that never came up never paged (a 600 s hold-off?)"
    assert 100 <= t - armed <= 120 + 29, f"paged at deploy+{t - armed:.0f} s; start_s 120 + 29 is the limit"


async def test_the_first_appearance_of_release_at_is_not_a_release(tmp_path):
    """The driver reports no release id, then one: absent -> present arms no hold-off, so a service that
    is down from that tick pages inside the gate. Known-bad: reading the first value as a release."""
    w = World(tmp_path)                                    # no release_at in the driver state
    await w.tick(4)
    w.web.mode["web"] = "refused"
    w.driver.state_dict["release_at"] = w.t + 5.0
    first_down = w.t + 10.0
    await drive(w, lambda: w.intake.fired("ServiceDown"), 12)
    t = w.intake.first_fire("ServiceDown")
    assert t is not None and t - first_down <= 30, f"paged at {t}: held off by a first-seen release id"


async def test_a_known_release_id_replaced_by_a_new_one_is_a_release(tmp_path):
    """The mirror: a known id -> a new id arms the hold-off (the page waits for start_s)."""
    w = World(tmp_path, state={"release_at": 400.0})
    await w.tick(4)
    w.web.mode["web"] = "refused"
    w.driver.state_dict["release_at"] = w.t + 5.0
    armed = w.t + 10.0
    await drive(w, lambda: w.intake.fired("ServiceDown"), 25)
    t = w.intake.first_fire("ServiceDown")
    assert t is not None and t - armed >= 100, f"paged at deploy+{(t or 0) - armed}: a new release id armed no hold-off"


# =============================================================================================
# L2: a service with no health ends its hold-off on running == 1
# =============================================================================================

async def test_a_service_with_no_health_is_held_off_only_until_it_runs(tmp_path):
    w = World(tmp_path, profile_text(services="worker"))
    await w.tick(3)
    w.driver.state_dict["last_change_at"] = w.t + 5.0          # a start, running at once
    await w.tick(3)
    died = w.t + 10.0
    w.driver.state_dict["running"] = False                      # 30 s after the start, well inside start_s
    await drive(w, lambda: w.intake.fired("ServiceDown"), 12)
    t = w.intake.first_fire("ServiceDown", "worker")
    assert t is not None
    assert t - died <= 30, f"held off for {t - died:.0f} s after it ran: the hold-off lasted the whole start_s"
    assert w.intake.fired("ServiceDown", "worker")[0][1]["fingerprint"] == "builtin/ServiceDown/worker"


# =============================================================================================
# H4: OOM
# =============================================================================================

async def test_an_oom_and_a_restart_within_20_s_gives_out_of_memory_once_and_clears_after_600_s(tmp_path):
    w = World(tmp_path)
    await w.tick(4)
    w.driver.state_dict["last_change_at"] = w.t + 5.0            # the fast restart: a start hold-off is armed
    w.driver.state_dict["oom"] = True
    w.web.mode["web"] = "refused"
    await w.tick()                                               # the tick that sees the OOM
    saw = w.t
    w.web.mode["web"] = "up"
    w.driver.state_dict["oom"] = False                           # the latch is gone by the next tick
    await w.tick(3)
    rows = w.intake.fired("OutOfMemory")
    assert rows and rows[0][0] == saw, "OutOfMemory must fire at the tick that reads oom == 1, held off or not"
    a = rows[0][1]
    assert a["fingerprint"] == "builtin/OutOfMemory/web" and a["service"] == "web"
    assert (a["severity"] or a["labels"].get("severity")) == "warning"
    assert not w.intake.named("ServiceDown")
    first_zero = saw + 10.0
    await w.tick(64)
    done = w.intake.resolved("OutOfMemory")
    assert len(done) == 1, done
    assert 590 <= done[0][0] - first_zero <= 620, f"cleared {done[0][0] - first_zero:.0f} s after oom read 0"
    assert len(w.intake.ids("OutOfMemory")) == 1


# =============================================================================================
# H5: a crash loop
# =============================================================================================

def start_event(w, n):
    w.driver.state_dict["last_change_at"] = 700.0 + n


async def test_a_crash_loop_while_the_driver_count_is_absent_gives_crash_looping_then_service_down(tmp_path):
    """Three starts, each after a down tick, with no starts_10m from the driver at all; then it dies
    for good right after the third start. The tracker's own count must give CrashLooping at the third
    start, and the hold-off of the first start must not be re-armed by the second and third (known-bad:
    the third start's hold-off has no good probe to end it, so ServiceDown is held until start_s)."""
    w = World(tmp_path)
    assert "starts_10m" not in w.driver.state_dict
    await w.tick(4)
    for n in (1, 2, 3):
        w.web.mode["web"] = "refused"
        w.driver.state_dict["running"] = False
        await w.tick()
        w.web.mode["web"] = "up"
        w.driver.state_dict["running"] = True
        start_event(w, n)
        await w.tick()
        if n == 2:
            assert not w.intake.named("CrashLooping"), "two starts are not a crash loop"
    third = w.t                              # the third start, seen at this tick; the app dies right after it
    crash = w.intake.first_fire("CrashLooping")
    assert crash is not None and third <= crash <= third + 10, f"CrashLooping at {crash} (third start {third})"
    a = w.intake.fired("CrashLooping")[0][1]
    assert a["fingerprint"] == "builtin/CrashLooping/web" and a["service"] == "web"
    assert not w.intake.named("ServiceDown"), "a one-tick dip between starts is not ServiceDown"
    w.web.mode["web"] = "refused"
    w.driver.state_dict["running"] = False
    dead = w.t + 10.0
    await drive(w, lambda: w.intake.fired("ServiceDown"), 14)
    t = w.intake.first_fire("ServiceDown")
    assert t is not None and t - dead <= 30, f"ServiceDown at {t}: held off after the crash loop's starts"


async def test_operator_restarts_of_a_healthy_app_are_not_a_crash_loop(tmp_path):
    w = World(tmp_path)
    await w.tick(4)
    for n in (1, 2, 3):                       # a start with the app up before and after
        start_event(w, n)
        await w.tick(2)
    await w.tick(6)
    assert not w.intake.named("CrashLooping"), "a deliberate restart was counted as a crash"


# =============================================================================================
# M9: WatcherBlind
# =============================================================================================

@contextlib.asynccontextmanager
async def agent_port():
    server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    box = {"server": server}
    try:
        yield port, box
    finally:
        box["server"].close()


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


async def test_blind_gives_one_watcher_blind_and_no_service_down_and_not_checked_readings(tmp_path):
    async with agent_port() as (port, box):
        w = World(tmp_path, control=("tcp", "127.0.0.1", port))
        await w.tick(6)                                  # control reachable: the hold-off is over
        box["server"].close()
        await box["server"].wait_closed()                # the agent address stops answering
        w.web.mode["web"] = "refused"
        onset = w.t + 10.0
        await w.tick(12)
        assert w.src.read("web.up").state == "not_checked" and w.src.read("web.up").why == "watcher_blind"
        rows = w.intake.fired("WatcherBlind")
        assert rows, "blind for 120 s and no WatcherBlind page"
        assert 20 <= rows[0][0] - onset <= 40, f"WatcherBlind at onset+{rows[0][0] - onset:.0f}"
        assert len(w.intake.ids("WatcherBlind")) == 1
        a = rows[0][1]
        assert a["fingerprint"] == "builtin/WatcherBlind/app" and a["service"] is None
        assert (a["severity"] or a["labels"].get("severity")) == "critical"
        assert not w.intake.named("ServiceDown"), "blind data fired a ServiceDown"


async def test_a_one_service_kill_with_the_agent_reachable_is_not_blind(tmp_path):
    async with agent_port() as (port, _box):
        w = World(tmp_path, control=("tcp", "127.0.0.1", port))
        await w.tick(6)
        w.web.mode["web"] = "refused"
        await w.tick(12)
        assert w.intake.fired("ServiceDown")
        assert not w.intake.named("WatcherBlind")
        assert w.src.read("web.up").state == "ok" and w.src.read("web.up").value == 0


async def test_blind_from_the_start_waits_for_the_control_to_have_answered_once_at_most_120_s(tmp_path):
    w = World(tmp_path, control=("tcp", "127.0.0.1", free_port()))     # the agent address never answers
    w.web.mode["web"] = "refused"
    await w.tick(7)                                                      # 70 s in
    assert not w.intake.named("WatcherBlind"), "paged blind in the first minute of a start"
    await w.tick(10)
    t = w.intake.first_fire("WatcherBlind")
    assert t is not None, "never paged blind, even after the 120 s hold-off"
    assert t - 1000.0 <= 150
    assert not w.intake.named("ServiceDown")


async def test_blind_clears_after_a_minute_of_not_blind(tmp_path):
    async with agent_port() as (port, box):
        w = World(tmp_path, control=("tcp", "127.0.0.1", port))
        await w.tick(6)
        box["server"].close()
        await box["server"].wait_closed()
        w.web.mode["web"] = "refused"
        await drive(w, lambda: w.intake.fired("WatcherBlind"), 14)
        try:
            server = await asyncio.start_server(lambda r, wr: wr.close(), "127.0.0.1", port)
        except OSError:
            pytest.skip("the agent port could not be re-bound on this host")
        try:
            w.web.mode["web"] = "up"
            back = w.t + 10.0
            await w.tick(12)
        finally:
            server.close()
        rows = w.intake.resolved("WatcherBlind")
        assert len(rows) == 1 and 50 <= rows[0][0] - back <= 79, rows


# =============================================================================================
# M10: MemoryHigh
# =============================================================================================

async def run_memory(tmp_path, ratios):
    w = World(tmp_path)
    for r in ratios:
        w.driver.state_dict["memory_ratio"] = r
        await w.tick()
    return w


async def test_a_flat_0_93_gives_no_memory_high(tmp_path):
    w = await run_memory(tmp_path, [0.93] * 160)         # more than 25 minutes
    assert not w.intake.named("MemoryHigh"), "a plain threshold fires on a flat 0.93"


async def test_a_rising_ratio_gives_memory_high_and_a_plateau_clears_it_once(tmp_path):
    ratios = [0.805 + 0.0004 * min(k, 300) for k in range(430)]
    w = await run_memory(tmp_path, ratios)
    rows = w.intake.fired("MemoryHigh")
    assert rows, "a ratio over 0.90 and rising 0.024 in 10 minutes never fired"
    k_fire = round((rows[0][0] - 1000.0) / 10.0)
    assert 245 <= k_fire <= 262, f"fired at tick {k_fire} (over 0.90 from tick 238, held 120 s)"
    a = rows[0][1]
    assert a["fingerprint"] == "builtin/MemoryHigh/web" and a["service"] == "web"
    assert (a["severity"] or a["labels"].get("severity")) == "warning"
    done = w.intake.resolved("MemoryHigh")
    assert len(done) == 1, "the plateau must clear it exactly once"
    k_clear = round((done[0][0] - 1000.0) / 10.0)
    assert 365 <= k_clear <= 400, f"cleared at tick {k_clear} (the fire test reads NOT_MET from tick 311 for 600 s)"
    assert len(w.intake.ids("MemoryHigh")) == 1


async def test_0_97_fires_without_a_rise(tmp_path):
    w = await run_memory(tmp_path, [0.975] * 30)
    t = w.intake.first_fire("MemoryHigh")
    assert t is not None, "0.975 held 120 s never fired"
    assert 100 <= t - 1000.0 <= 160


# =============================================================================================
# CustomerCheckFailing
# =============================================================================================

IMPACT_UP = 'impact:\n  - {reading: web.up, op: "==", value: 1}\n'


async def test_customer_check_failing_fires_after_60_s_and_clears_after_60_s_as_written(tmp_path):
    w = World(tmp_path, profile_text(impact=IMPACT_UP))
    await w.tick(6)
    w.web.mode["web"] = "refused"
    onset = w.t + 10.0
    await w.tick(10)
    t = w.intake.first_fire("CustomerCheckFailing")
    assert t is not None and 60 <= t - onset <= 80, f"CustomerCheckFailing at onset+{(t or 0) - onset:.0f}"
    a = w.intake.fired("CustomerCheckFailing")[0][1]
    assert a["fingerprint"] == "builtin/CustomerCheckFailing/web" and a["service"] == "web"
    assert (a["severity"] or a["labels"].get("severity")) == "critical"
    w.web.mode["web"] = "up"
    back = w.t + 10.0
    await w.tick(12)
    rows = w.intake.resolved("CustomerCheckFailing")
    assert len(rows) == 1 and 50 <= rows[0][0] - back <= 79, rows


async def test_customer_check_uses_the_opposite_operator(tmp_path):
    impact = 'impact:\n  - {reading: web.latency_s, op: "<", value: 0.1}\n'
    w = World(tmp_path, profile_text(impact=impact))
    await w.tick(5)
    assert not w.intake.named("CustomerCheckFailing")
    w.web.delay["web"] = SLOW_PAGE_S                    # latency >= 0.1: the line's opposite
    await w.tick(10)
    assert w.intake.fired("CustomerCheckFailing"), "latency >= 0.1 held 60 s did not break `latency_s < 0.1`"


# =============================================================================================
# asleep holds ServiceDown and CustomerCheckFailing
# =============================================================================================

async def test_asleep_holds_service_down_and_customer_check_until_it_wakes(tmp_path):
    w = World(tmp_path, profile_text(impact=IMPACT_UP))
    await w.tick(4)
    w.web.mode["web"] = "refused"
    w.driver.state_dict["asleep"] = 1
    w.driver.state_dict.pop("running")                 # left out while asleep
    await w.tick(15)                                   # 150 s: far past every for_s
    assert w.intake.accepts == [], w.intake.names()
    w.driver.state_dict["asleep"] = 0
    w.driver.state_dict["running"] = True
    woke = w.t + 10.0
    await w.tick(8)
    t = w.intake.first_fire("ServiceDown")
    assert t is not None and t - woke <= 20, f"ServiceDown after it woke at {t}"


# =============================================================================================
# disks
# =============================================================================================

DISK_RULES = "DiskFilling: {above: 0.90}"


@contextlib.contextmanager
def disk(monkeypatch, level):
    box = {"u": level}
    monkeypatch.setattr(shutil, "disk_usage", lambda p: DU(100.0, box["u"] * 100.0, (1.0 - box["u"]) * 100.0))
    yield box


async def test_disk_filling_fires_after_60_s_clears_below_0_85_for_5_minutes_and_has_hysteresis(tmp_path, monkeypatch):
    text = profile_text(rules="on", disks='["/var/log/notes"]')
    with disk(monkeypatch, 0.50) as d:
        w = World(tmp_path, text)
        await w.tick(3)
        d["u"] = 0.95
        onset = w.t + 10.0
        await w.tick(10)
        t = w.intake.first_fire("DiskFilling")
        assert t is not None and 60 <= t - onset <= 80, f"DiskFilling at onset+{(t or 0) - onset:.0f}"
        a = w.intake.fired("DiskFilling")[0][1]
        assert a["fingerprint"] == "builtin/DiskFilling/disk:/var/log/notes"
        assert (a["severity"] or a["labels"].get("severity")) == "warning"
        d["u"] = 0.87                                       # below 0.90 but not below 0.85
        await w.tick(45)
        assert not w.intake.resolved("DiskFilling"), "cleared inside the hysteresis band"
        d["u"] = 0.80
        low = w.t + 10.0
        await w.tick(34)
        rows = w.intake.resolved("DiskFilling")
        assert len(rows) == 1 and 290 <= rows[0][0] - low <= 320, rows


SOON_FIRST_FIRE_S = (7100.0, 7500.0)     # warm-up (3600 s of history) plus the 3600 s hold, minute and tick slack


def soon_fire_in_window(seconds: float) -> bool:
    lo, hi = SOON_FIRST_FIRE_S
    return lo <= seconds <= hi


def test_the_soon_window_rejects_a_fire_at_60_minutes():
    """Known-bad: a build that lets the hold overlap the warm-up fires at about 3600 s."""
    assert not soon_fire_in_window(3600.0) and not soon_fire_in_window(5400.0)
    assert soon_fire_in_window(7200.0)


async def test_disk_filling_soon_first_fires_at_warm_up_plus_the_hold(tmp_path, monkeypatch):
    """6 % an hour from 0.81 is full in 3.2 h, inside the 4 h default, and every sample is over 0.80.
    Each minute sample needs its own 60 minutes of history (earlier ones read not_checked) and the hold
    needs every sample of `for_s` (3600 s) MET, so the first fire is at about 120 minutes."""
    text = profile_text(rules="on", disks='["/var/log/notes"]')
    with disk(monkeypatch, 0.81) as d:
        w = World(tmp_path, text)
        for k in range(900):                                # 150 minutes
            d["u"] = 0.81 + 0.06 * (k * 10.0) / 3600.0
            await w.tick()
        t = w.intake.first_fire("DiskFillingSoon")
        assert t is not None, "6 % an hour from 0.81 (full in 3.2 h) never fired in 150 minutes"
        assert soon_fire_in_window(t - 1000.0), f"fired at {t - 1000.0:.0f} s; want warm-up + hold, 7100 to 7500 s"
        a = w.intake.fired("DiskFillingSoon")[0][1]
        assert a["fingerprint"] == "builtin/DiskFillingSoon/disk:/var/log/notes"
        assert (a["severity"] or a["labels"].get("severity")) == "warning"


async def test_a_short_burst_on_a_disk_70_percent_full_does_not_page(tmp_path, monkeypatch):
    text = profile_text(rules="on", disks='["/var/log/notes"]')
    with disk(monkeypatch, 0.70) as d:
        w = World(tmp_path, text)
        await w.tick(720)                                   # two quiet hours
        for k in range(150):                                # 25 minutes at 3.75 % per 15 minutes
            d["u"] = 0.70 + 0.0375 * (k * 10.0) / 900.0
            await w.tick()
        await w.tick(180)                                   # then flat for 30 minutes
        assert not w.intake.named("DiskFillingSoon"), "a 15-minute slope paged on a 25-minute burst (M1)"
        assert not w.intake.named("DiskFilling")


# =============================================================================================
# rules: off, restore (M3), reload (M4)
# =============================================================================================

async def test_rules_off_evaluates_nothing_and_pages_nothing(tmp_path):
    w = World(tmp_path, profile_text(rules="off"))
    await w.tick(4)
    w.web.mode["web"] = "refused"
    await w.tick(14)
    assert w.intake.accepts == [] and w.intake.restores == [] and w.intake.withdrawals == []
    await maybe(w.watcher.on_tick(w.t + 10.0))             # even called by hand
    assert w.intake.accepts == []


def log_line(a, kind="alert"):
    return {"kind": kind, "ts": a["starts_at"], "source": a["source"], "key": f"{a['source']}:{a['fingerprint']}",
            "id": a["id"], "name": a["name"], "status": a["status"], "fingerprint": a["fingerprint"],
            "service": a["service"], "starts_at": a["starts_at"], "ends_at": a["ends_at"]}


async def first_run_alert(tmp_path):
    w = World(tmp_path)
    await w.tick(7)
    w.web.mode["web"] = "refused"
    await drive(w, lambda: w.intake.fired("ServiceDown"), 12)
    return w, w.intake.fired("ServiceDown")[0][1]


async def test_a_restart_while_firing_and_still_down_forwards_once_and_never_at_restore(tmp_path):
    w1, alert = await first_run_alert(tmp_path)
    w2 = World(tmp_path, start=w1.t + 20.0)                  # Clockbot restarts 20 s later
    w2.web.mode["web"] = "refused"
    await maybe(w2.watcher.restore([log_line(alert)], w2.t + 10.0))
    assert len(w2.intake.restores) == 1 and w2.intake.restores[0][1][0]["id"] == alert["id"]
    assert w2.intake.reforwards == [], "forwarded at restore"            # known-bad
    assert w2.intake.accepts == []
    await w2.tick()
    assert w2.intake.reforwards == [], "forwarded before a fresh sample could prove it"
    await w2.tick(10)
    assert len(w2.intake.reforwards) == 1, f"{len(w2.intake.reforwards)} forwards"   # known-bad: never
    assert w2.intake.reforwards[0][1]["id"] == alert["id"]
    assert w2.intake.resolved("ServiceDown") == [], "a restart resolved a firing alert"
    assert w2.intake.ids("ServiceDown") <= {alert["id"]}, "a restored alert opened a second episode"


async def test_a_restored_alert_is_not_resolved_by_empty_rings_but_by_a_fresh_minute_of_good_probes(tmp_path):
    w1, alert = await first_run_alert(tmp_path)
    w2 = World(tmp_path, start=w1.t + 20.0)                  # the service is back up after the restart
    await maybe(w2.watcher.restore([log_line(alert)], w2.t + 10.0))
    await w2.tick(5)
    assert w2.intake.resolved("ServiceDown") == [], "resolved on empty rings"           # known-bad
    await w2.tick(5)
    rows = w2.intake.resolved("ServiceDown")
    assert len(rows) == 1 and rows[0][1]["id"] == alert["id"]
    assert w2.intake.reforwards == [], "an alert that is already fine was forwarded again"


async def reload_with(w, profile):
    return await maybe(need(w.watcher, "reload", "Watcher")(profile, w.t))    # reload(profile, now)


async def test_a_reload_with_the_rule_off_withdraws_the_alert_and_sends_no_resolve(tmp_path):
    w, alert = await first_run_alert(tmp_path)
    off = load_text(tmp_path, profile_text(rules="ServiceDown: off"), "off.yaml")
    await reload_with(w, off)
    n_accepts = len(w.intake.accepts)
    await w.tick(3)
    assert [(k, why) for _t, k, why in w.intake.withdrawals] == [("builtin:builtin/ServiceDown/web", "rule_off")]
    assert w.intake.resolved("ServiceDown") == [], "a switched-off rule sent a resolve"       # known-bad
    assert not [a for _t, a in w.intake.accepts[n_accepts:] if a["name"] == "ServiceDown"], \
        "a withdrawn target kept re-asserting"                                                  # known-bad


async def test_a_reload_that_only_changes_a_number_keeps_the_alert_and_withdraws_nothing(tmp_path):
    w, alert = await first_run_alert(tmp_path)
    tuned = load_text(tmp_path, profile_text(rules="ServiceDown: {for_s: 30}"), "tuned.yaml")
    await reload_with(w, tuned)
    await w.tick(4)
    assert w.intake.withdrawals == [] and w.intake.resolved("ServiceDown") == []
    assert w.intake.ids("ServiceDown") == {alert["id"]}


async def test_a_reload_that_drops_a_service_withdraws_its_alerts_as_target_gone(tmp_path):
    w = World(tmp_path, profile_text(services="web,db"))
    await w.tick(7)
    w.web.mode["db"] = "refused"
    await drive(w, lambda: w.intake.fired("ServiceDown", "db"), 12)
    web_only = load_text(tmp_path, profile_text(services="web"), "web_only.yaml")
    await reload_with(w, web_only)
    await w.tick(3)
    keys = {k: why for _t, k, why in w.intake.withdrawals}
    assert keys.get("builtin:builtin/ServiceDown/db") == "target_gone", keys
    assert w.intake.resolved("ServiceDown", "db") == []


async def test_a_restored_alert_whose_target_is_gone_is_withdrawn_never_resolved(tmp_path):
    w1, alert = await first_run_alert(tmp_path)
    ghost = dict(alert, fingerprint="builtin/ServiceDown/gone", service="gone",
                 id="ghost-id")
    w2 = World(tmp_path, start=w1.t + 20.0)
    await maybe(w2.watcher.restore([log_line(ghost)], w2.t + 10.0))
    await w2.tick(3)
    assert [(k, why) for _t, k, why in w2.intake.withdrawals] == [("builtin:builtin/ServiceDown/gone", "target_gone")]
    assert w2.intake.resolved("ServiceDown", "gone") == []
