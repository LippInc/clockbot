"""Fix run 2, MED-1: a service with no health address is judged down by `running`, the watcher's own ServiceDown
reading, in the restart trigger, rollback `failing_now` and the D4 built-in lines."""
from __future__ import annotations

from tests.opsapi.test_p2_core_kit import make, named, profile_text  # noqa: F401  (make is a fixture)

# `bg` has no health address: ServiceDown reads `bg.running` for it (clockbot.watch.triggers).
BG = ('  web: {platform: {kind: docker, project: p2c, service: web}, health: "http://web:8000/healthz", '
      'stateless: true}\n'
      '  bg: {platform: {kind: k8s, namespace: prod, deployment: bg}, stateless: true, rollback_safe: true}\n')


def _acts(mode: str) -> str:
    return (f'  restart_bg: {{verb: restart, targets: [bg], mode: {mode}, budget: 5/h}}\n'
            f'  back_bg: {{verb: rollback, targets: [bg], mode: {mode}, budget: 5/h}}\n')


async def _bg_down(make, mode: str, folder: str):
    rig = make(profile_text(_acts(mode), services=BG), folder=folder)
    rig.up("web")
    for k, v in {"running": 0, "starts_10m": 0, "oom": 0, "memory_ratio": 0.3}.items():
        rig.src.set(f"bg.{k}", v)
    rig.src.kill("bg.up")  # what the real source answers for a service with no health address: not checked
    rig.drivers["k8s"].states["bg"] = {"release_id": "rel-2", "release_at": rig.clock.t - 300,
                                       "previous_release_id": "rel-1", "previous_release_live_s": 900,
                                       "previous_release_pinned": 1, "previous_release_available": 1}
    await rig.alert("ServiceDown", "bg")
    return rig


async def test_med1_a_no_health_service_that_is_not_running_is_restarted_and_rolled_back_in_auto(make):
    rig = await _bg_down(make, "auto", "auto")
    res = await rig.check("restart_bg")
    trig = named(res, "trigger")
    assert trig["state"] == "met" and trig["reading"] == "bg.running", trig
    assert res["would_run"] is True, res["checks"]
    res = await rig.check("back_bg")
    fail = named(res, "failing_now")
    assert fail["state"] == "met" and fail["reading"] == "bg.running", fail
    assert res["would_run"] is True, res["checks"]
    assert all("bg.running" in names for names in rig.src.refreshed), "both templates read `running` through"
    assert (await rig.run("restart_bg")).json()["status"] == "done"


async def test_med1_in_watch_the_same_world_reads_met_and_only_names_the_fix(make):
    rig = await _bg_down(make, "watch", "watch")
    for op in ("restart_bg", "back_bg"):
        res = await rig.check(op)
        assert all(c["state"] == "met" for c in res["checks"]), (op, res["checks"])
        assert res["would_run"] is False and res["mode"] == "watch"
        r = await rig.run(op)
        assert r.status_code == 409 and r.json()["reason"] == "mode_watch", r.text
        assert op in r.text, "the refusal names the fix (the allow command for this action)"
    assert not any(d.step_calls for d in rig.drivers.values())


async def test_med1_a_no_health_service_that_runs_is_not_restarted(make):
    rig = await _bg_down(make, "auto", "running")
    rig.src.set("bg.running", 1)
    res = await rig.check("restart_bg")
    assert named(res, "trigger")["state"] == "not_met" and res["would_run"] is False, res["checks"]
    assert named(await rig.check("back_bg"), "failing_now")["state"] == "not_met"


async def test_med1_d4_reads_running_inside_the_span_for_a_no_health_service(make):
    rig = await _bg_down(make, "auto", "d4")
    lo = rig.clock.t - 1200
    rig.src.series("bg.running", [(rig.clock.t - (lo + 500), 0)])  # it was down while the previous release served
    rig.src.set("bg.running", 0)
    res = await rig.check("back_bg")
    hb = named(res, "healthy_before")
    assert hb is not None and hb["state"] == "not_met" and res["would_run"] is False, res["checks"]
