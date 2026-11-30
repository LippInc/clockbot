"""p2-core: the runbook gate (G1, R1, F2), the steps (S1, W2, compress through the one helper), B1."""
from __future__ import annotations

import json
import os

import httpx
import pytest

from clockbot.actions.run import ActionRunner, ActionTarget
from clockbot.opsapi import registry as reg
from tests.opsapi.test_p2_core_kit import SERVICES, make, named, profile_text, settle_jobs  # noqa: F401


def act(name, targets, extra=""):
    return (f'  {name}: {{verb: restart, targets: [{targets}], when: [{{reading: "{{service}}.up", op: "==", value: 0}}], '
            f'mode: auto, budget: 5/h{extra}}}\n')


# ---- G1 / F2 / R1 -------------------------------------------------------------------------------------------
G_SERVICES = ('  grp: {platform: {kind: docker, project: p2c, service: grp}, health: "http://app:1/h", stateless: true, '
              'members: [grp_a]}\n'
              '  grp_a: {platform: {kind: docker, project: p2c, service: grp_a}, health: "http://a:1/h", stateless: true}\n'
              '  dep: {platform: {kind: docker, project: p2c, service: dep}, health: "http://d:1/h", stateless: true, '
              'depends_on: [grp]}\n')
G_ACTS = act("r_app", "grp") + act("r_a", "grp_a") + act("r_dep", "dep")


async def _g(make, top=""):
    rig = make(profile_text(G_ACTS, services=G_SERVICES, top=top))
    rig.up("grp", "grp_a", "dep")
    for s in ("grp", "grp_a", "dep"):
        rig.src.set(f"{s}.up", 0)
    return rig


async def gate(rig, action) -> str:
    return named(await rig.check(action), "runbook_allows")["state"]


async def test_g1_an_alert_on_a_member_does_not_reach_its_group(make):
    rig = await _g(make, top="runbooks:\n  Down: [r_app, r_a, r_dep]\n")
    await rig.alert("Down", "grp_a")
    assert [await gate(rig, a) for a in ("r_app", "r_a", "r_dep")] == ["not_met", "met", "not_met"], \
        "members go down from the group, never up"


async def test_g1_the_runbook_still_has_to_list_the_action(make):
    rig = await _g(make, top="runbooks:\n  Down: [r_app]\n")
    await rig.alert("Down", "grp")
    assert [await gate(rig, a) for a in ("r_app", "r_a", "r_dep")] == ["met", "not_met", "not_met"]


async def test_f2_runbook_fallback_none_releases_nothing_for_an_alert_without_its_own_runbook(make):
    rig = await _g(make, top="runbook_fallback: none\n")
    await rig.alert("Other", "grp")
    assert await gate(rig, "r_app") == "not_met"


async def test_f2_default_fallback_is_the_services_generated_runbook(make):
    rig = await _g(make)
    await rig.alert("Other", "grp")
    assert await gate(rig, "r_app") == "met"


async def test_r1_a_resolved_alert_releases_only_resolved_and_plain_entries(make):
    rig = await _g(make, top="runbooks:\n  Down: [{action: r_app, on: firing}, {action: r_a, on: resolved}, r_dep]\n")
    await rig.alert("Down", "grp", status="resolved")
    assert [await gate(rig, a) for a in ("r_app", "r_a", "r_dep")] == ["not_met", "met", "met"]
    rig.clock.t += 901
    # recently = 900 s (ALERT_RECENT_S) for every entry but `on: resolved`, a hold's undo, which has UNDO_RECENT_S
    assert [await gate(rig, a) for a in ("r_app", "r_a", "r_dep")] == ["not_met", "met", "not_met"], "recently = 900 s"
    rig.clock.t += 3600
    assert [await gate(rig, a) for a in ("r_app", "r_a", "r_dep")] == ["not_met"] * 3, "the undo's window ends too"


# ---- B1 ---------------------------------------------------------------------------------------------------
async def test_b1_target_scope_logs_and_counts_per_service(make):
    rig = make(profile_text(act("r", "web, worker", ", budget_scope: target").replace("5/h", "1/h")))
    rig.up("web", "worker", "db")
    for s in ("web", "worker"):
        rig.src.set(f"{s}.up", 0)
        await rig.alert("Down", s)
    assert (await rig.run("r", {"service": "web"})).json()["status"] == "done"
    res = await rig.check("r", {"service": "web"})
    assert named(res, "budget")["state"] == "not_met" and "on web" in named(res, "budget")["detail"]
    assert named(await rig.check("r", {"service": "worker"}), "budget")["state"] == "met"


# ---- S1 and W2 ---------------------------------------------------------------------------------------------
SWITCH = ('  hold: {verb: set_switch, targets: [web], http: {method: PUT, url: "http://web:8000/hold", '
          'body: {on: true, idempotency_key: "{idempotency_key}"}}, undo: release, reversible: true, '
          'when: [{reading: db.up, op: "==", value: 0}], mode: auto}\n'
          '  release: {verb: set_switch, targets: [web], http: {method: PUT, url: "http://web:8000/release", '
          'body: {on: false}}, when: [{reading: db.up, op: "==", value: 1}], mode: watch}\n')


@pytest.fixture
def runner_rig(make):
    sent = []

    def handler(req: httpx.Request):
        sent.append((req.method, str(req.url), json.loads(req.content or b"null")))
        return httpx.Response(200, json={"ok": True})
    runner = ActionRunner(http=httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False))
    rig = make(profile_text(SWITCH), actions=runner)
    rig.up("web", "worker", "db")
    rig.src.set("db.up", 0)
    return rig, sent


async def test_s1_the_key_fills_the_declared_body_token_and_the_runner_sends_it(runner_rig):
    rig, sent = runner_rig
    await rig.alert("DbDown", "web")
    r = await rig.run("hold", key="idem-s1-body-0001")
    assert r.json()["status"] == "done", r.text
    assert sent == [("PUT", "http://web:8000/hold", {"on": True, "idempotency_key": "idem-s1-body-0001"})]
    assert not any(c for d in rig.drivers.values() for c in d.step_calls), "W2: no platform driver was asked"


async def test_s1_the_profile_itself_is_never_changed_by_a_run(runner_rig):
    rig, _ = runner_rig
    await rig.alert("DbDown", "web")
    await rig.run("hold", key="idem-s1-body-0002")
    assert rig.app.state.profile.actions["hold"].http.body["idempotency_key"] == "{idempotency_key}"


def test_s1_a_run_with_no_key_never_sends_the_raw_token(make):
    rig = make(profile_text(SWITCH))
    registry = rig.app.state.registry
    entry = registry.get("hold")
    from clockbot.drivers.base import DriverRefused
    with pytest.raises(DriverRefused):
        reg._with_key(entry, None)


async def test_s1_platform_steps_get_the_key_and_declared_steps_get_only_declared_params(make):
    acts = act("r", "web") + SWITCH
    rig = make(profile_text(acts))
    rig.up("web", "worker", "db")
    rig.src.set("web.up", 0)
    rig.src.set("db.up", 0)
    await rig.alert("Down", "web")
    registry = rig.app.state.registry
    p = await registry.prepare(registry.get("r"), {}, "idem-s1-key-0003")
    assert p.step_params["idempotency_key"] == "idem-s1-key-0003"
    p2 = await registry.prepare(registry.get("hold"), {}, "idem-s1-key-0004")
    seen = {}

    class Spy:
        def steps(self, verb, target, params):
            seen.update(verb=verb, target=target, params=params)
            return []
    registry.env.runner = Spy()
    registry.steps(registry.get("hold"), p2)
    assert seen["params"] == {} and isinstance(seen["target"], ActionTarget)
    assert seen["target"].action.http.body["idempotency_key"] == "idem-s1-key-0004"


async def test_w2_a_declared_action_needs_no_platform_driver_but_a_restart_does(make):
    services = SERVICES + '  box: {platform: {kind: systemd, unit: box.service}, health: "http://box:1/h", stateless: true}\n'
    acts = SWITCH.replace("targets: [web]", "targets: [box]")
    rig = make(profile_text(acts, services=services))      # drivers given: docker and k8s, no systemd
    assert rig.app.state.registry.get("hold") is not None
    from clockbot.profile import ProfileError
    with pytest.raises(ProfileError) as e:
        make(profile_text(acts + act("r_box", "box"), services=services), folder="cfg-b")
    assert "no driver for platform kind `systemd`" in str(e.value)


# ---- compress_logs goes through the one product helper -----------------------------------------------------
async def test_compress_steps_come_from_hostfiles_for_this_targets_folder(make, tmp_path, monkeypatch):
    a, b = tmp_path / "la", tmp_path / "lb"
    for d in (a, b):
        d.mkdir()
    (a / "app.log.1").write_text("x" * 64, encoding="utf-8")
    acts = (f'  trim: {{verb: compress_logs, targets: [web, worker], folder: {{web: "{a.as_posix()}", '
            f'worker: "{b.as_posix()}"}}, ratio: 0.5, mode: auto}}\n')
    rig = make(profile_text(acts))
    rig.up("web", "worker", "db")
    rig.src.set(f"disk.{a.as_posix()}.used_ratio", 0.9)
    await rig.alert("Full", "web")
    calls = []
    import clockbot.drivers.hostfiles as hf
    monkeypatch.setattr(hf, "compress_steps", lambda folder: calls.append(folder) or [])
    res = await rig.check("trim", {"service": "web"})
    assert res["would_run"] is True, res["checks"]
    registry = rig.app.state.registry
    p = await registry.prepare(registry.get("trim"), {"service": "web"})
    registry.steps(registry.get("trim"), p)
    assert calls == [a.as_posix()] and not rig.drivers["docker"].step_calls


async def test_g1_a_generated_runbook_releases_only_the_alerts_own_service_even_for_a_dependant_target(make):
    acts = act("both", "grp, dep")
    rig = make(profile_text(acts, services=G_SERVICES))
    rig.up("grp", "grp_a", "dep")
    for s in ("grp", "dep"):
        rig.src.set(f"{s}.up", 0)
    await rig.alert("Other", "grp")           # no own runbook: the generated one lists `both` (it targets grp)
    assert named(await rig.check("both", {"service": "grp"}), "runbook_allows")["state"] == "met"
    assert named(await rig.check("both", {"service": "dep"}), "runbook_allows")["state"] == "not_met", \
        "a generated runbook keeps the strict rule: the run must act on the alert's own service"
