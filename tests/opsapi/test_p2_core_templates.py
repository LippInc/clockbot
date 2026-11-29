"""p2-core: the verb templates on a readings source built to map 4.7 (`Src47`, the semantics of lane/p5-5a).

The three sealed p2-tests scenarios whose fake cannot carry the real source's answers (its `held` returns a bool,
its `value_at` a bare number, its values never age and its `refresh` restamps nothing) are run here on `Src47`.
"""
from __future__ import annotations

import pytest

from tests.opsapi.test_p2_core_kit import Src47, make, named, profile_text, settle_jobs  # noqa: F401

DOWN = '[{reading: web.up, op: "==", value: 0}]'
RESTART_WORKER = '  restart_worker: {verb: restart, targets: [worker], mode: auto, budget: 5/h}\n'


async def _z20(make):
    rig = make(profile_text(RESTART_WORKER))
    rig.up("web", "worker", "db")
    await rig.alert("Down", "worker")
    return rig


def every10(span, fn):
    return [(a, fn(a)) for a in range(span, -1, -10)]


# ---- z20: the built-in trigger is the rules' own test ----------------------------------------------------
async def test_z20_memory_over_above_and_rising_is_a_trigger_on_the_real_semantics(make):
    rig = await _z20(make)
    rig.src.series("worker.memory_ratio", every10(600, lambda a: 0.80 + 0.15 * (600 - a) / 600))
    res = await rig.check("restart_worker")
    assert named(res, "trigger")["state"] == "met", named(res, "trigger")
    assert res["would_run"] is True


@pytest.mark.parametrize("fn,why", [
    (lambda a: 0.93, "over above but flat"),
    (lambda a: 0.60 + 0.25 * (600 - a) / 600, "rising but under above"),
    (lambda a: 0.95 if a <= 30 else 0.60, "over above for 30 s only"),
])
async def test_z20_memory_known_bads_are_not_a_trigger(make, fn, why):
    rig = await _z20(make)
    rig.src.series("worker.memory_ratio", every10(600, fn))
    assert await rig.would_run("restart_worker") is False, why


async def test_z20_latency_over_above_s_held_for_s_is_a_trigger_on_the_real_semantics(make):
    rig = await _z20(make)
    rig.src.series("worker.latency_s", every10(900, lambda a: 2.5 if a <= 90 else 0.1))
    res = await rig.check("restart_worker")
    assert named(res, "trigger")["state"] == "met" and named(res, "trigger")["reading"] == "worker.latency_s"
    assert res["would_run"] is True


@pytest.mark.parametrize("fn", [lambda a: 1.5, lambda a: 2.5 if a <= 30 else 0.1])
async def test_z20_latency_under_or_not_held_is_not_a_trigger(make, fn):
    rig = await _z20(make)
    rig.src.series("worker.latency_s", every10(900, fn))
    assert await rig.would_run("restart_worker") is False


async def test_z20_reads_the_rules_numbers_from_the_file(make):
    text = profile_text(RESTART_WORKER, sources="{id: builtin, kind: builtin, rules: {SlowResponses: {above_s: 3}}}, "
                        "{id: am, kind: alertmanager, secret_env: P2C_AM_TOKEN, service_label: service}")
    rig = make(text)
    rig.up("web", "worker", "db")
    await rig.alert("Down", "worker")
    rig.src.series("worker.latency_s", every10(900, lambda a: 2.5 if a <= 90 else 0.1))
    assert await rig.would_run("restart_worker") is False, "2.5 s is under the file's above_s of 3"


# ---- L1 on a source whose values stay fresh -----------------------------------------------------------
L1 = ('  restart_web: {verb: restart, targets: [web], when: ' + DOWN + ', mode: auto, budget: 5/h}\n'
      '  fresh: {verb: restart, targets: [web], when: [{reading: web.up, op: "==", value: 0}, '
      '{reading: web.clockbot_restarts_1h, op: "<", value: 1}], mode: auto, budget: 5/h}\n')


async def test_l1_counts_done_restarts_for_one_hour_on_the_real_semantics(make):
    rig = make(profile_text(L1))
    rig.up("web", "worker", "db")
    rig.src.set("web.up", 0)
    await rig.alert("Down", "web")
    assert await rig.would_run("fresh") is True
    r = await rig.run("restart_web")
    assert r.json()["status"] == "done", r.text
    res = await rig.check("fresh")
    line = named(res, "when web.clockbot_restarts_1h < 1")
    assert line["state"] == "not_met" and line["value"] == 1 and line["source_kind"] == "job_log"
    rig.clock.t += 3700
    rig.up("web", "worker", "db")      # the poll keeps the readings fresh
    rig.src.set("web.up", 0)
    await rig.alert("Down", "web", fp="fp-late")
    assert await rig.would_run("fresh") is True


async def test_l1_a_failed_restart_does_not_count(make):
    rig = make(profile_text(L1))
    rig.up("web", "worker", "db")
    rig.src.set("web.up", 0)
    await rig.alert("Down", "web")
    log = rig.app.state.log
    log.append("job_started", job_id="j1", op="restart_web", verb="restart", plan={"service": "web"}, params={})
    log.append("job_finished", job_id="j1", op="restart_web", params={}, status="failed")
    assert named(await rig.check("fresh"), "when web.clockbot_restarts_1h < 1")["value"] == 0


async def test_l1_counts_a_members_restart_for_the_group(make):
    services = ('  web: {platform: {kind: docker, project: p2c, service: web}, health: "http://web:8000/healthz", '
                'stateless: true, members: [worker]}\n'
                '  worker: {platform: {kind: docker, project: p2c, service: worker}, health: "http://worker:8000/h", '
                'stateless: true}\n')
    acts = ('  restart_worker: {verb: restart, targets: [worker], when: [{reading: worker.up, op: "==", value: 0}], '
            'mode: auto, budget: 5/h}\n'
            '  calm: {verb: restart, targets: [web], when: [{reading: web.up, op: "==", value: 0}, '
            '{reading: web.clockbot_restarts_1h, op: "<", value: 1}], mode: auto, budget: 5/h}\n')
    rig = make(profile_text(acts, services=services))
    rig.up("web", "worker")
    rig.src.set("worker.up", 0)
    await rig.alert("Down", "worker")
    assert (await rig.run("restart_worker")).json()["status"] == "done"
    assert named(await rig.check("calm"), "when web.clockbot_restarts_1h < 1")["value"] == 1


# ---- rollback: z12 floor, D4 live span ------------------------------------------------------------------
RB_SERVICES = ('  api: {platform: {kind: k8s, namespace: prod, deployment: api}, health: "http://api:8000/healthz", '
               'stateless: true, rollback_safe: true}\n')
RB = '  back: {verb: rollback, targets: [api], mode: auto, budget: 5/h}\n'


async def _rb(make, actions=RB, **state):
    rig = make(profile_text(actions, services=RB_SERVICES))
    rig.up("api", kind="k8s")
    rig.drivers["k8s"].states["api"] = {"release_id": "rel-2", "release_at": rig.clock.t - 300,
                                         "previous_release_id": "rel-1", "previous_release_live_s": 900,
                                         "previous_release_pinned": 1, "previous_release_available": 1, **state}
    rig.src.set("api.up", 0)
    await rig.alert("Down", "api")
    return rig


async def test_rollback_without_when_fails_now_on_down_and_runs(make):
    rig = await _rb(make)
    res = await rig.check("back")
    assert named(res, "failing_now")["state"] == "met" and res["would_run"] is True
    assert named(res, "healthy_before") is None, "no tick samples inside the span: no check"


async def test_d4_a_failing_tick_inside_the_span_blocks_and_one_outside_does_not(make):
    rig = await _rb(make)
    lo, hi = rig.clock.t - 1200, rig.clock.t - 300
    rig.src.series("api.up", [(rig.clock.t - lo - 100, 1), (rig.clock.t - hi + 100, 1)])
    rig.src.set("api.up", 0)
    assert await rig.would_run("back") is True
    rig.src.series("api.up", [(rig.clock.t - (lo + 500), 0)])
    rig.src.set("api.up", 0)
    res = await rig.check("back")
    assert named(res, "healthy_before")["state"] == "not_met" and res["would_run"] is False


async def test_d4_judges_the_when_lines_over_the_span(make):
    acts = '  back: {verb: rollback, targets: [api], when: [{reading: api.latency_s, op: ">", value: 1}], mode: auto, budget: 5/h}\n'
    rig = await _rb(make, acts)
    rig.src.set("api.latency_s", 3.0)
    rig.src.series("api.latency_s", [(800, 0.2), (600, 0.2)])
    rig.src.set("api.latency_s", 3.0)
    assert named(await rig.check("back"), "healthy_before")["state"] == "met"
    rig.src.series("api.latency_s", [(700, 1.5)])
    rig.src.set("api.latency_s", 3.0)
    assert named(await rig.check("back"), "healthy_before")["state"] == "not_met"


async def test_d4_no_span_when_the_driver_does_not_say_how_long_the_previous_release_served(make):
    rig = await _rb(make, previous_release_live_s=None, previous_release_warm=1)
    rig.src.series("api.up", [(700, 0)])
    rig.src.set("api.up", 0)
    res = await rig.check("back")
    assert named(res, "healthy_before") is None and res["would_run"] is True


@pytest.mark.parametrize("live,warm,ok", [(600, None, True), (599, None, False), (120, 1, True), (120, 0, False),
                                          (None, None, False)])
async def test_z12_the_floor_and_the_warm_waiver(make, live, warm, ok):
    rig = await _rb(make, previous_release_live_s=live, previous_release_warm=warm)
    res = await rig.check("back")
    assert (named(res, "previous_live_long_enough")["state"] == "met") is ok, named(res, "previous_live_long_enough")
    if live is None and warm is None:
        assert named(res, "previous_live_long_enough")["state"] == "not_checked"


# ---- N2 and G2 ----------------------------------------------------------------------------------------
PROBE_READING = '  payments.ok: {probe: "http://payments:8000/health"}\n'
WHEN_PROBE = ('  hold: {verb: set_switch, targets: [web], http: {method: POST, url: "http://web:8000/hold", body: {on: true}}, '
              'undo: release, reversible: true, when: [{reading: payments.ok, op: "==", value: 0}], mode: auto}\n'
              '  release: {verb: set_switch, targets: [web], http: {method: POST, url: "http://web:8000/release", '
              'body: {on: false}}, when: [{reading: payments.ok, op: "==", value: 1}], mode: watch}\n')
PAY = '  payments: {platform: {kind: external}, health: "http://payments:8000/health"}\n'


async def test_g2_a_line_that_reads_a_probe_reading_names_it_and_probe(make):
    rig = make(profile_text(WHEN_PROBE, services=__import__("tests.opsapi.test_p2_core_kit", fromlist=["SERVICES"]).SERVICES + PAY,
                            readings=PROBE_READING))
    rig.up("web", "worker", "db")
    rig.src.set("payments.ok", 0)
    await rig.alert("PaymentsDown", "web")
    res = await rig.check("hold")
    line = named(res, "when payments.ok == 0")
    assert (line["reading"], line["source_kind"], line["state"]) == ("payments.ok", "probe", "met")
    for name in ("runbook_allows", "budget", "day_cap"):
        c = named(res, name)
        assert (c["reading"], c["source_kind"]) == (None, None), name


async def test_g2_every_line_of_a_restart_names_what_it_read(make):
    rig = make(profile_text('  restart_web: {verb: restart, targets: [web], when: ' + DOWN + ', mode: auto}\n'))
    rig.up("web", "worker", "db")
    rig.src.set("web.up", 0)
    await rig.alert("Down", "web")
    rows = {c["name"]: (c["reading"], c["source_kind"]) for c in (await rig.check("restart_web"))["checks"]}
    assert rows["when web.up == 0"] == ("web.up", "probe")
    assert rows["not_crash_looping"] == ("web.starts_10m", "runtime")
    assert rows["platform_idle"] == ("web.acting", "driver")
    assert rows["target_resolves"] == (None, None)


async def test_g2_lines_reach_the_job_log_with_their_fields(make):
    rig = make(profile_text('  restart_web: {verb: restart, targets: [web], when: ' + DOWN + ', mode: auto}\n'))
    rig.up("web", "worker", "db")
    rig.src.set("web.up", 0)
    await rig.alert("Down", "web")
    assert (await rig.run("restart_web")).json()["status"] == "done"
    started = [e for e in await rig.entries() if e["kind"] == "job_started"][-1]
    assert {"reading", "source_kind"} <= set(started["checks"][0])


async def test_n2_a_dead_when_reading_is_not_checked_and_blocks(make):
    rig = make(profile_text('  restart_web: {verb: restart, targets: [web], when: ' + DOWN + ', mode: auto}\n'))
    rig.up("web", "worker", "db")
    rig.src.kill("web.up")
    await rig.alert("Down", "web")
    res = await rig.check("restart_web")
    assert named(res, "when web.up == 0")["state"] == "not_checked" and res["would_run"] is False


async def test_w1_the_template_reads_through_the_names_it_judges(make):
    rig = make(profile_text('  restart_web: {verb: restart, targets: [web], when: ' + DOWN + ', mode: auto}\n'))
    rig.up("web", "worker", "db")
    rig.src.set("web.up", 0)
    await rig.alert("Down", "web")
    rig.src.refreshed.clear()
    await rig.check("restart_web")
    assert rig.src.refreshed and set(rig.src.refreshed[0]) >= {"web.up", "web.starts_10m"}


async def test_a_when_line_name_is_the_lines_label(make):
    acts = ('  restart_web: {verb: restart, targets: [web], when: [{reading: web.up, op: "==", value: 0, name: web_down}], '
            'mode: auto}\n')
    rig = make(profile_text(acts))
    rig.up("web", "worker", "db")
    rig.src.set("web.up", 0)
    await rig.alert("Down", "web")
    assert named(await rig.check("restart_web"), "web_down")["state"] == "met"


async def test_a_for_s_line_is_proven_by_the_sources_own_held(make):
    acts = ('  restart_web: {verb: restart, targets: [web], when: [{reading: web.up, op: "==", value: 0, for_s: 60}], '
            'mode: auto}\n')
    rig = make(profile_text(acts))
    rig.up("web", "worker", "db")
    rig.src.series("web.up", every10(30, lambda a: 0))
    await rig.alert("Down", "web")
    assert named(await rig.check("restart_web"), "when web.up == 0")["state"] == "not_checked", "30 s of 60"
    rig.src.series("web.up", every10(120, lambda a: 0))
    assert named(await rig.check("restart_web"), "when web.up == 0")["state"] == "met"
