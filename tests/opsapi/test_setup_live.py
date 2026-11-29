"""`check --live` and `check --test-alert` on the ops API (`clockbot/opsapi/setupcheck.py`), on the real `create_app`.

Known-bads, each shown red before the build (the route absent: 404) and kept as planted cases:
- a planted driver whose `steps()` and verbs raise: the live check never reaches them (it only calls `check()`);
- no approval token, a wrong one: 401; the routes are not on the app network's open list (origin guard);
- a second live check inside CHECK_GAP_S: 429 naming the wait;
- an UNMARKED alert with the same name and service, sent through the file's own alertmanager source, releases
  restart_web at the runbook gate; the marked test alert does not, and the gate's detail names it.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from clockbot.alerts import testalert
from clockbot.drivers.base import DriverError
from clockbot.opsapi import app as opsapp
from clockbot.opsapi import config, origin, setupcheck
from clockbot.opsapi.preconditions import Check
from clockbot.readings.value import not_checked, ok

TOKEN = {"X-Approval-Token": "approve-test-token"}
AGENT = {"X-Agent-Key": "agent-test-key"}
AM_SECRET = "am-secret-for-the-test-0001"

FILE = """version: 1
app: {name: demoapp, description: "a small test app"}
services:
  web: {platform: {kind: docker, project: demoapp, service: web}, health: "http://web:8000/healthz", stateless: true}
  db: {platform: {kind: docker, project: demoapp, service: db}}
  outside: {platform: {kind: external}, health: "http://outside:9000/h"}
impact:
  - {reading: web.up, op: "==", value: 1}
alerts:
  sources:
    - {id: builtin, kind: builtin, rules: "off"}
    - {id: am, kind: alertmanager, secret_env: CL_AM_SECRET}
    - {id: hook, kind: alertmanager, secret_env: CL_UNSET_SECRET}
actions:
  restart_web: {verb: restart, targets: [web], mode: auto, budget: 2/h}
page: {kind: file, path: "PAGES"}
"""


class Clock:
    def __init__(self, t: float = 1_800_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


class Planted:
    """A docker driver whose every mutating door raises: the live check must reach `check()` only."""

    def __init__(self, missing: set[str] | None = None):
        self.missing = missing or set()
        self.checked: list[tuple] = []
        self.mutations: list[str] = []

    async def resolve(self, service, verb=None) -> str:
        if service.platform.service in self.missing:
            raise DriverError(f"no container of {service.platform.project}/{service.platform.service} is running")
        return f"{service.platform.project}-{service.platform.service}-1"

    async def state(self, service) -> dict:
        return {"running": 1}

    def steps(self, verb, target, params, **kw):
        self.mutations.append(f"steps:{verb}")
        raise AssertionError("the live check built a job step")

    async def restart(self, *a, **kw):
        self.mutations.append("restart")
        raise AssertionError("the live check restarted something")

    async def check(self, action, services) -> list:
        self.checked.append((tuple(action.targets), action.verb))
        out = []
        for t in action.targets:
            try:
                name = await self.resolve(services[t])
                out.append(Check(f"target_resolves:{t}", "met", f"{t} is container {name}", name, source="docker"))
            except DriverError as exc:
                out.append(Check(f"target_resolves:{t}", "not_met", str(exc), source="docker"))
                out.append(Check(f"inspect_allowed:{t}", "not_checked", "no container to read", source="docker"))
        out.append(Check("undeclared_restart_refused", "met", "POST /containers/x/restart is refused by the proxy (403)",
                         403, 403, "docker"))
        return out


RENDER_FILE = """version: 1
app: {name: demoapp}
services:
  api: {platform: {kind: render, service: srv-abc123}, health: "http://api:8000/healthz"}
alerts:
  sources:
    - {id: builtin, kind: builtin, rules: "off"}
page: {kind: file, path: "PAGES"}
"""


class Src:
    """A readings source with the read-through; `values` is what a fresh read gives."""

    def __init__(self, clock):
        self.clock = clock
        self.values: dict = {"web.up": 1, "web.latency_s": 0.012, "outside.up": 0, "outside.latency_s": None}
        self.refreshed: list[list[str]] = []

    def read(self, name):
        return self.refresh([name], self.clock())[name]

    def refresh(self, names, now):
        self.refreshed.append(list(names))
        out = {}
        for n in names:
            v = self.values.get(n)
            out[n] = ok(n, v, "probe", now) if v is not None else not_checked(n, "probe", "connect refused", now)
        return out


class FreeHoursSrc(Src):
    """What production's free-hours guard answers for a probe it skips (`clockbot/opsapi/app.py`): not_checked,
    why `free_hours`."""

    def refresh(self, names, now):
        self.refreshed.append(list(names))
        return {n: not_checked(n, "probe", "free_hours", now) for n in names}


class Rig:
    def __init__(self, app, client, driver, src, clock, posted):
        self.app, self.client, self.driver, self.src, self.clock, self.posted = app, client, driver, src, clock, posted


def build(tmp_path: Path, monkeypatch, legacy: bool = False, missing: set[str] | None = None,
          text: str = FILE, src_cls=Src) -> Rig:
    monkeypatch.delenv("CLOCKBOT_PROFILE_SHADOW", raising=False)
    monkeypatch.setenv("CL_AM_SECRET", AM_SECRET)
    monkeypatch.delenv("CL_UNSET_SECRET", raising=False)
    path = tmp_path / "clockbot.yaml"
    path.write_text(text.replace("PAGES", (tmp_path / "pages.jsonl").as_posix()), encoding="utf-8")
    if legacy:
        monkeypatch.delenv("CLOCKBOT_PROFILE", raising=False)
    else:
        monkeypatch.setenv("CLOCKBOT_PROFILE", str(path))
    clock = Clock()
    driver = Planted(missing)
    src = src_cls(clock)
    posted: list = []

    def agent(request: httpx.Request) -> httpx.Response:
        posted.append((request.url.path, json.loads(request.content or b"{}")))
        return httpx.Response(200, json={"incidents": []})
    s = config.Settings(data_dir=tmp_path / "data", log_root=tmp_path / "logs", agent_key="agent-test-key",
                        approval_token="approve-test-token", harness_key="h", webhook_token="legacy-token")
    app = opsapp.create_app(s, http=httpx.AsyncClient(transport=httpx.MockTransport(agent)), clock=clock,
                            drivers={"docker": driver}, readings=None if legacy else src)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://opsapi")
    monkeypatch.setattr(setupcheck, "_clock", lambda: clock.t)
    return Rig(app, client, driver, src, clock, posted)


@pytest.fixture
def rig(tmp_path, monkeypatch) -> Rig:
    return build(tmp_path, monkeypatch)


def rows_of(body: dict) -> dict:
    return {r["item"]: r for r in body["rows"]}


# ---- check --live -------------------------------------------------------------------------------------------
async def test_the_live_check_refuses_without_the_approval_token(rig):
    assert (await rig.client.post("/v1/setup/check")).status_code == 401
    assert (await rig.client.post("/v1/setup/check", headers={"X-Approval-Token": "wrong"})).status_code == 401
    assert (await rig.client.post("/v1/setup/check", headers=AGENT)).status_code == 401, "the agent's key is not a human's"
    assert (await rig.client.post("/v1/setup/test-alert", json={"service": "web"})).status_code == 401
    assert rig.driver.checked == [], "nothing ran for a refused request"


def test_the_setup_routes_are_not_open_to_the_app_network():
    assert not origin.open_to_all("/v1/setup/check")
    assert not origin.open_to_all("/v1/setup/test-alert")


async def test_the_live_check_runs_each_driver_check_and_never_a_mutating_verb(rig):
    r = await rig.client.post("/v1/setup/check", headers=TOKEN)
    assert r.status_code == 200, r.text
    rows = rows_of(r.json())
    assert rig.driver.mutations == [], rig.driver.mutations
    # the action's own check (verb restart) and a watch-only check for the service no action covers
    assert ((("web",), "restart") in rig.driver.checked) and ((("db",), None) in rig.driver.checked), rig.driver.checked
    assert rows["restart_web: target_resolves:web"]["state"] == "ok"
    assert rows["db: target_resolves:db"]["state"] == "ok"
    # the forbidden-call row is asked once per check() and shown once
    assert sum(1 for k in rows if k.endswith("undeclared_restart_refused")) == 1
    assert rows["outside: platform"]["state"] == "ok"


async def test_a_wrong_container_name_is_a_problem_with_the_drivers_reason_and_one_change(tmp_path, monkeypatch):
    rig = build(tmp_path, monkeypatch, missing={"web"})
    body = (await rig.client.post("/v1/setup/check", headers=TOKEN)).json()
    row = rows_of(body)["restart_web: target_resolves:web"]
    assert row["state"] == "problem"
    assert "no container of demoapp/web is running" in row["detail"], "the driver's own reason"
    assert "docker compose" in row["fix"] and "platform" in row["fix"]
    assert body["counts"]["problem"] >= 1
    follow = rows_of(body)["restart_web: inspect_allowed:web"]
    assert follow["state"] == "not_checked" and "PROBLEM line for web above" in follow["fix"], \
        "a line that could not be checked for the same target asks for the same change, not the proxy's"


async def test_health_probes_and_first_reads_are_rows(rig):
    rows = rows_of((await rig.client.post("/v1/setup/check", headers=TOKEN)).json())
    assert rows["web: health probe"]["state"] == "ok" and "0.012" in rows["web: health probe"]["detail"]
    bad = rows["outside: health probe"]
    assert bad["state"] == "problem" and "localhost" in bad["fix"]
    assert any("web.up" in names for names in rig.src.refreshed), "read through the source's refresh"


async def test_a_render_service_whose_plan_cannot_be_read_is_a_problem_naming_free_hours_accept(tmp_path, monkeypatch):
    rig = build(tmp_path, monkeypatch, text=RENDER_FILE, src_cls=FreeHoursSrc)
    body = (await rig.client.post("/v1/setup/check", headers=TOKEN)).json()
    rows = rows_of(body)
    row = rows["api: health probe"]
    assert row["state"] == "problem", row
    assert "its plan could not be read, so its health is not probed" in row["detail"], row
    said = "add `free_hours: accept` to the builtin alert source (it covers every free-plan service in the file)"
    assert said in row["fix"] and "probe-hours" in row["fix"], row
    assert said in rows["api: probe-hours"]["detail"], body
    assert body["counts"]["problem"] >= 1, f"the run must not exit 0 on this line alone: {body['counts']}"


def _apply_printed_instruction(text: str, doc: dict) -> dict:
    """Do what the printed words say, as the owner would: "add `key: value` to the <where>". Only the two places the
    words can name are known; any other wording fails the test, so a sentence cannot dodge it by being vague."""
    import re
    m = re.search(r"add `(\w+): (\w+)` to the (service|builtin alert source)", text)
    assert m, f"no instruction the owner can follow in: {text!r}"
    key, value, where = m.groups()
    if where == "service":
        doc["services"]["api"][key] = value
    else:
        next(src for src in doc["alerts"]["sources"] if src["kind"] == "builtin")[key] = value
    return doc


async def test_the_printed_free_hours_instruction_makes_a_file_that_loads(tmp_path, monkeypatch):
    """MED-A: the lines told the owner to put `free_hours: accept` on the service; the loader refuses it there (it is
    a key of the builtin alert source). Each place that says it, done literally to a sample file, loads: 0 problems."""
    import yaml
    from clockbot.profile.load import load
    from clockbot.setup import check as static_check
    rig = build(tmp_path, monkeypatch, text=RENDER_FILE, src_cls=FreeHoursSrc)
    body = (await rig.client.post("/v1/setup/check", headers=TOKEN)).json()
    rows = rows_of(body)
    static: list = []
    sample = tmp_path / "sample.yaml"
    sample.write_text(RENDER_FILE.replace("PAGES", (tmp_path / "pages.jsonl").as_posix()), encoding="utf-8")
    assert static_check.main([str(sample)], say=static.append, now=1_795_000_000.0) == 0
    texts = {"the problem row's fix": rows["api: health probe"]["fix"],
             "the probe-hours row": rows["api: probe-hours"]["detail"],
             "the static check line": next(ln for ln in static if ln.startswith("probe-hours this month"))}
    for place, text in texts.items():
        doc = _apply_printed_instruction(text, yaml.safe_load(RENDER_FILE.replace("PAGES", (tmp_path / "pages.jsonl").as_posix())))
        f = tmp_path / f"applied-{len(place)}.yaml"
        f.write_text(yaml.safe_dump(doc), encoding="utf-8")
        load(f)      # raises ProfileError carrying every problem; no raise = 0 problems


def test_an_unhealthy_probe_line_carries_the_reason():
    """The three ways a probe answers unhealthy (probe.py): refused (cause + the exception's name), a bad HTTP
    status, a timeout. The detail names the reason; `HEALTH_FIX` alone was never enough (MED-1)."""
    from types import SimpleNamespace as NS
    from clockbot.readings.value import not_checked as nc, ok as v_ok
    profile = NS(services={"web": NS(health="http://web:8000/h")})
    refused = {"web.up": v_ok("web.up", 0, "probe", 1.0, cause="refused"),
               "web.latency_s": nc("web.latency_s", "probe", "ConnectError", 1.0, cause="refused")}
    row = setupcheck.reading_rows(profile, refused, {})[0]
    assert row.state == "problem" and "(refused, ConnectError)" in row.detail, row
    for why in ("http 503", "timeout"):
        got = {"web.up": v_ok("web.up", 0, "probe", 1.0),
               "web.latency_s": nc("web.latency_s", "probe", why, 1.0)}
        row = setupcheck.reading_rows(profile, got, {})[0]
        assert f"({why})" in row.detail, row


def test_permission_problems_name_the_way_out():
    """MED-2: a k8s or systemd permission problem's fix names the module that prints the grant — never the
    fallback sentence. The docker forbidden-call name (no service suffix) still takes the proxy's fix."""
    for name in ("k8s.api.can_patch", "k8s.api.can_scale", "k8s.api.can_list_replicasets"):
        fix = setupcheck.fix_for(name, "k8s", "problem", "the key lacks this permission")
        assert "clockbot.drivers.k8s_rbac" in fix and fix != setupcheck.FALLBACK_FIX, (name, fix)
    for name in ("restart_allowed:web", "undeclared_restart_refused:web", "stop_refused:web"):
        fix = setupcheck.fix_for(name, "systemd", "problem", "sudo exited 1")
        assert "clockbot.drivers.sudoers" in fix and "--user" in fix and fix != setupcheck.FALLBACK_FIX, (name, fix)
    assert setupcheck.fix_for("undeclared_restart_refused", "docker", "problem", "403") is setupcheck.PROXY_FIX


async def test_alert_source_secrets_are_named_never_shown(rig):
    body = (await rig.client.post("/v1/setup/check", headers=TOKEN)).json()
    rows = rows_of(body)
    assert rows["alert source am"]["state"] == "ok"
    assert rows["alert source hook"]["state"] == "problem" and "CL_UNSET_SECRET" in rows["alert source hook"]["detail"]
    assert AM_SECRET not in json.dumps(body)
    assert rows["page"]["state"] == "ok" and "nothing was sent" in rows["page"]["detail"]


async def test_a_second_live_check_inside_the_gap_is_refused(rig):
    assert (await rig.client.post("/v1/setup/check", headers=TOKEN)).status_code == 200
    again = await rig.client.post("/v1/setup/check", headers=TOKEN)
    assert again.status_code == 429 and again.json()["reason"] == "rate_limited"
    assert "Retry-After" in again.headers
    rig.clock.t += setupcheck.CHECK_GAP_S + 1
    assert (await rig.client.post("/v1/setup/check", headers=TOKEN)).status_code == 200


async def test_a_second_live_check_while_one_is_running_gets_busy(rig):
    """LOW-2: a check can run long past CHECK_GAP_S (items run one after another at up to ITEM_TIMEOUT_S each), so
    the gap guard alone does not keep two checks off each other; the busy flag does."""
    held, inside = asyncio.Event(), asyncio.Event()
    real_check = rig.driver.check
    seen = {"n": 0}

    async def slow_check(action, services):
        seen["n"] += 1
        inside.set()                        # the route is in: last_check is stamped, the check is held below
        if seen["n"] == 1:
            await held.wait()               # only the first run's first item is held: a red second check completes
        return await real_check(action, services)
    rig.driver.check = slow_check
    first = asyncio.ensure_future(rig.client.post("/v1/setup/check", headers=TOKEN))
    await asyncio.wait_for(inside.wait(), 2)
    rig.clock.t += setupcheck.CHECK_GAP_S * 2   # past the gap: only the busy flag can refuse the second
    second = await rig.client.post("/v1/setup/check", headers=TOKEN)
    assert second.status_code == 429 and second.json()["reason"] == "busy", second.text
    assert "Retry-After" in second.headers
    held.set()
    assert (await first).status_code == 200


def test_the_servers_whole_check_bound_is_well_under_the_cli_wait():
    """LOW-6: the answer must come inside the command's wait, with at least 10 s to spare."""
    from clockbot.setup import live
    assert setupcheck.CHECK_BUDGET_S <= live.CHECK_TIMEOUT_S - 10, (setupcheck.CHECK_BUDGET_S, live.CHECK_TIMEOUT_S)


async def test_a_check_that_runs_out_of_time_answers_in_time_and_names_what_it_did_not_reach(rig, monkeypatch):
    """LOW-6 red: items ran one after another at up to ITEM_TIMEOUT_S each, so a check with several slow items ran
    past the CLI's wait; now the whole check is bounded and the items not reached read `not checked: ...` by name."""
    import time as _time
    monkeypatch.setattr(setupcheck, "_clock", _time.monotonic)      # a real clock: the bound is real time
    monkeypatch.setattr(setupcheck, "CHECK_BUDGET_S", 0.3, raising=False)
    real_check = rig.driver.check

    async def slow_check(action, services):
        await asyncio.sleep(3.0)
        return await real_check(action, services)
    rig.driver.check = slow_check
    began = _time.monotonic()
    r = await rig.client.post("/v1/setup/check", headers=TOKEN)
    assert r.status_code == 200, r.text
    assert _time.monotonic() - began < 2.0, "the answer came inside the bound, not after every slow item"
    rows = rows_of(r.json())
    for item in ("restart_web: docker check", "db: docker check", "web: health probe", "outside: health probe"):
        assert rows[item]["state"] == "not_checked", (item, rows[item])
        assert rows[item]["detail"] == "not checked: the check ran out of time", (item, rows[item])
    assert r.json()["counts"]["not_checked"] >= 4
    monkeypatch.setattr(setupcheck, "_clock", lambda: rig.clock.t)
    rig.clock.t += setupcheck.CHECK_GAP_S + 1
    monkeypatch.setattr(setupcheck, "CHECK_BUDGET_S", 100.0, raising=False)
    rig.driver.check = real_check
    again = rows_of((await rig.client.post("/v1/setup/check", headers=TOKEN)).json())
    assert again["restart_web: target_resolves:web"]["state"] == "ok", "the bound is per check, not for good"


async def test_every_action_whose_check_hits_the_item_limit_gets_its_own_row(tmp_path, monkeypatch):
    """LOW-A: several actions' driver checks each ran past ITEM_TIMEOUT_S while the check still had time left; the rows
    read the same `<kind> check` words and were folded into one, so the owner never learned which other services were
    not checked. Each is shown under its own name."""
    import time as _time
    svcs = [f"s{i}" for i in range(8)]
    text = ("version: 1\napp: {name: demoapp}\nservices:\n"
            + "".join(f"  {s}: {{platform: {{kind: docker, project: demoapp, service: {s}}}, "
                      f"health: \"http://{s}:80/h\", stateless: true}}\n" for s in svcs)
            + "impact:\n  - {reading: s0.up, op: \"==\", value: 1}\n"
            + "alerts:\n  sources:\n    - {id: builtin, kind: builtin, rules: \"off\"}\n"
            + "actions:\n" + "".join(f"  restart_{s}: {{verb: restart, targets: [{s}], mode: auto, budget: 2/h}}\n"
                                     for s in svcs[:6])
            + "page: {kind: file, path: \"PAGES\"}\n")
    rig = build(tmp_path, monkeypatch, text=text)
    monkeypatch.setattr(setupcheck, "_clock", _time.monotonic)
    monkeypatch.setattr(setupcheck, "CHECK_BUDGET_S", 20.0)
    monkeypatch.setattr(setupcheck, "ITEM_TIMEOUT_S", 0.2)

    async def hangs(action, services):
        await asyncio.sleep(5.0)
    rig.driver.check = hangs
    r = await rig.client.post("/v1/setup/check", headers=TOKEN)
    assert r.status_code == 200, r.text
    rows = rows_of(r.json())
    items = [f"restart_{s}: docker check" for s in svcs[:6]] + [f"{s}: docker check" for s in svcs[6:]]
    for item in items:
        assert item in rows, (item, sorted(rows))
        assert "did not answer within 0.2 s" in rows[item]["detail"], rows[item]


async def test_every_action_whose_check_raises_gets_its_own_row(tmp_path, monkeypatch):
    """LOW-A, the same fold for the `check failed` rows: two actions and a watched service, each its own row."""
    rig = build(tmp_path, monkeypatch)

    async def breaks(action, services):
        raise RuntimeError("daemon went away")
    rig.driver.check = breaks
    rows = rows_of((await rig.client.post("/v1/setup/check", headers=TOKEN)).json())
    failed = [i for i, row in rows.items() if "the driver's check failed: " in row["detail"]]
    assert "restart_web: docker check" in failed and "db: docker check" in failed, (failed, sorted(rows))


async def test_legacy_mode_says_no_setup_file(tmp_path, monkeypatch):
    rig = build(tmp_path, monkeypatch, legacy=True)
    r = await rig.client.post("/v1/setup/check", headers=TOKEN)
    assert r.status_code == 409 and r.json()["reason"] == "no_profile"


async def test_the_check_is_in_the_job_log(rig):
    await rig.client.post("/v1/setup/check", headers=TOKEN)
    lines = [e for e in rig.app.state.log.entries() if e["kind"] == "setup_check"]
    assert len(lines) == 1 and lines[0]["ok"] >= 1


async def test_an_accepted_wide_key_reads_accepted_never_ok(tmp_path):
    from clockbot.profile import load

    async def wide(action, services):
        return [Check("render.api.forbidden_call_refused", "not_met", "Render keys reach every service", source="render")]
    for accept, want in ((False, "problem"), (True, "accepted")):
        f = tmp_path / f"wide_{accept}.yaml"
        f.write_text("version: 1\napp: {name: demoapp}\nservices:\n"
                     f"  api: {{platform: {{kind: render, service: srv-abc123, accept_wide_key: {str(accept).lower()}}}}}\n",
                     encoding="utf-8")
        profile = load(f)
        rows = await setupcheck._driver_rows("api", "render", wide, setupcheck.WatchOnly(("api",)), profile)
        assert rows[0].state == want, (accept, rows[0])
        assert (rows[0].fix == "") == accept


async def test_one_services_accept_wide_key_does_not_cover_another_services_line(tmp_path):
    """LOW-3 red: accept_wide_key was read over every target of the action, so api's true also accepted two's
    forbidden-call line. The line's own service decides."""
    from clockbot.profile import load

    async def wide(action, services):
        return [Check("render.api.forbidden_call_refused", "not_met", "Render keys reach every service", source="render"),
                Check("render.two.forbidden_call_refused", "not_met", "Render keys reach every service", source="render")]
    f = tmp_path / "wide_pair.yaml"
    f.write_text("version: 1\napp: {name: demoapp}\nservices:\n"
                 "  api: {platform: {kind: render, service: srv-abc123, accept_wide_key: true}}\n"
                 "  two: {platform: {kind: render, service: srv-def456}}\n", encoding="utf-8")
    profile = load(f)
    rows = await setupcheck._driver_rows("api", "render", wide, setupcheck.WatchOnly(("api", "two")), profile)
    got = {r.item: (r.state, r.fix) for r in rows}
    assert got == {"api: render.api.forbidden_call_refused": ("accepted", ""),
                   "api: render.two.forbidden_call_refused":
                       ("problem", "the key reaches more than this app: make a narrower key (the reason says how), "
                        "or accept this one line with `accept_wide_key: true` on the service's platform block")}, got


def test_probe_hours_fail_above_the_free_hours():
    from types import SimpleNamespace as NS
    services = {"a": NS(health="http://a/h"), "b": NS(health="http://b/h")}
    profile = NS(services=services, alerts=NS(sources=[NS(kind="builtin", free_hours="accept")]))
    facts = {"a": {"free": True, "workspace": "ws1", "free_in_workspace": 2},
             "b": {"free": True, "workspace": "ws1", "free_in_workspace": 2}}
    nov = 1_795_000_000.0   # a November: 30 days, 720 h
    rows = setupcheck.probe_hours_rows(profile, facts, nov)
    assert [r.state for r in rows] == ["problem"] and "1440 h" in rows[0].detail
    profile.alerts.sources[0].free_hours = None      # the guard then probes neither (two free in one workspace)
    rows = setupcheck.probe_hours_rows(profile, facts, nov)
    assert [r.state for r in rows] == ["ok"] and "0 h" in rows[0].detail
    one = {"a": {"free": True, "workspace": "ws1", "free_in_workspace": 1}}
    rows = setupcheck.probe_hours_rows(profile, one, nov)
    assert [r.state for r in rows] == ["ok"] and "720 h" in rows[0].detail


# ---- check --test-alert -------------------------------------------------------------------------------------
def am_body(name: str, service: str, fp: str) -> dict:
    return {"version": "4", "status": "firing", "receiver": "clockbot",
            "alerts": [{"status": "firing", "labels": {"alertname": name, "service": service}, "annotations": {},
                        "startsAt": "2027-01-15T08:00:00Z", "endsAt": "0001-01-01T00:00:00Z", "fingerprint": fp}]}


async def gate_of(rig) -> dict:
    r = await rig.client.post("/v1/check/restart_web", headers=AGENT, json={})
    assert r.status_code == 200, r.text
    return next(c for c in r.json()["checks"] if c["name"] == "runbook_allows")


async def test_the_test_alert_goes_through_the_one_door_and_releases_nothing(rig):
    r = await rig.client.post("/v1/setup/test-alert", headers=TOKEN, json={"service": "web"})
    assert r.status_code == 200, r.text
    key = r.json()["key"]
    assert key.startswith(testalert.TEST_SOURCE + ":")
    lines = [e for e in rig.app.state.log.entries() if e["kind"] == "alert"]
    assert [ln["source"] for ln in lines] == [testalert.TEST_SOURCE], "its alert line is written (the one door)"
    assert [a.key for a in rig.app.state.intake.book.firing(rig.clock())] == [key]
    for _ in range(20):
        await asyncio.sleep(0)
    told = [p for p in rig.posted if p[0] == "/intake/alerts"]
    assert told and told[0][1]["alerts"][0]["source"] == testalert.TEST_SOURCE, "the agent is told"
    gate = await gate_of(rig)
    assert gate["state"] == "not_met"
    assert "setup test alert" in gate["detail"], gate["detail"]


async def test_known_bad_an_unmarked_alert_like_it_passes_the_gate(rig):
    """The control the mark is measured against: the same name and service, sent by a declared source, releases the fix."""
    r = await rig.client.post("/v1/alerts/in/am", headers={"Authorization": f"Bearer {AM_SECRET}"},
                              json=am_body(testalert.TEST_NAME, "web", "fp-unmarked-1"))
    assert r.status_code == 200, r.text
    assert (await gate_of(rig))["state"] == "met"


async def test_a_test_alert_beside_a_real_one_adds_no_release(rig):
    await rig.client.post("/v1/setup/test-alert", headers=TOKEN, json={"service": "web"})
    assert (await gate_of(rig))["state"] == "not_met"
    await rig.client.post("/v1/alerts/in/am", headers={"Authorization": f"Bearer {AM_SECRET}"},
                          json=am_body("WebDown", "web", "fp-real-1"))
    gate = await gate_of(rig)
    assert gate["state"] == "met" and gate["value"] == ["WebDown"], "only the real alert releases it"


async def test_the_test_alert_names_a_declared_service_only(rig):
    r = await rig.client.post("/v1/setup/test-alert", headers=TOKEN, json={"service": "nope"})
    assert r.status_code == 422 and r.json()["services"] == ["db", "outside", "web"]
    r = await rig.client.post("/v1/setup/test-alert", headers=TOKEN, json={"service": "web", "extra": 1})
    assert r.status_code == 422
    assert rig.app.state.intake.book.firing(rig.clock()) == []


async def test_one_test_alert_at_a_time_and_one_per_gap(rig, monkeypatch):
    held = asyncio.Event()

    async def wait(_s):
        await held.wait()
    monkeypatch.setattr(setupcheck, "_sleep", wait)
    assert (await rig.client.post("/v1/setup/test-alert", headers=TOKEN, json={"service": "web"})).status_code == 200
    again = await rig.client.post("/v1/setup/test-alert", headers=TOKEN, json={"service": "db"})
    assert again.status_code == 409 and again.json()["reason"] == "test_running"
    held.set()                       # the route resolves it
    for _ in range(20):
        await asyncio.sleep(0)
    assert rig.app.state.intake.book.firing(rig.clock()) == []
    soon = await rig.client.post("/v1/setup/test-alert", headers=TOKEN, json={"service": "db"})
    assert soon.status_code == 429
    rig.clock.t += setupcheck.TEST_GAP_S + 1
    assert (await rig.client.post("/v1/setup/test-alert", headers=TOKEN, json={"service": "db"})).status_code == 200


async def test_the_route_resolves_its_test_alert(rig, monkeypatch):
    async def now(_s):
        return None
    monkeypatch.setattr(setupcheck, "_sleep", now)
    key = (await rig.client.post("/v1/setup/test-alert", headers=TOKEN, json={"service": "web"})).json()["key"]
    for _ in range(20):
        await asyncio.sleep(0)
    assert rig.app.state.intake.book.status(key) == "resolved"
    assert (await gate_of(rig))["state"] == "not_met", "recently resolved, it still releases nothing"


async def test_test_alerts_are_capped_per_hour(rig, monkeypatch):
    """LOW-4 red: the route had no hourly cap; each test alert pages once, so a looped --test-alert could send a
    test page a minute, an hour long."""
    async def instant(_s):
        pass
    monkeypatch.setattr(setupcheck, "_sleep", instant)
    for i in range(config.BUDGETS["test_page"][0]):
        rig.clock.t += setupcheck.TEST_GAP_S + 1
        assert (await rig.client.post("/v1/setup/test-alert", headers=TOKEN, json={"service": "web"})).status_code == 200, i
    rig.clock.t += setupcheck.TEST_GAP_S + 1
    r = await rig.client.post("/v1/setup/test-alert", headers=TOKEN, json={"service": "web"})
    assert r.status_code == 429 and r.json()["reason"] == "test_alert_budget", r.text
    assert "Retry-After" in r.headers
    rig.clock.t += 3601
    assert (await rig.client.post("/v1/setup/test-alert", headers=TOKEN, json={"service": "web"})).status_code == 200
