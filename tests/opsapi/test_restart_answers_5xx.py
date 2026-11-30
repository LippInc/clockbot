"""The restart trigger's serving-error guard: a service whose process runs while its own health check answers HTTP
500 or 503 does not count as `down` for the built-in trigger -- the error is in what it serves, which a restart alone
does not clear. Every other down shape still counts, every other trigger part still fires, and an action's own `when`
lines are untouched."""
from __future__ import annotations

import pytest

from tests.opsapi.test_p2_core_kit import make, named  # noqa: F401  (make is a fixture)
from tests.opsapi.test_p2_core_kit import profile_text

RESTART_WEB = '  restart_web: {verb: restart, targets: [web], mode: auto, budget: 5/h}\n'
RESTART_WEB_AND_WHEN = (RESTART_WEB
                        + '  restart_web_when: {verb: restart, targets: [web], mode: auto, budget: 5/h,\n'
                          '                      when: [{reading: web.up, op: "==", value: 0}]}\n')


async def _web(make, folder: str, **readings):
    rig = make(profile_text(RESTART_WEB), folder=folder)
    rig.up("web", "worker", "db")
    for name, value in readings.items():
        if value is None:
            rig.src.kill(f"web.{name}")
        else:
            rig.src.set(f"web.{name}", value)
    await rig.alert("ServiceDown", "web")
    return rig


async def _serving(make, folder: str, code: str, running=1):
    """`web` in the probe's shape for an app that serves HTTP `code` from its health URL: the probe reads `up` 0 and
    leaves `latency_s` not checked with the reason `http <code>` (a bad status has no honest latency), while the
    process itself keeps running."""
    rig = await _web(make, folder, up=0, running=running)
    rig.src.kill("web.latency_s", why=f"http {code}")
    return rig


async def test_an_app_that_answers_its_health_check_500_while_it_runs_is_not_down_for_the_trigger(make):
    """The crash-loop shape: old code read `up` 0 as down and restarted an app whose answer said the fault is in
    what it serves. The guard leaves the down part not met."""
    rig = await _serving(make, "serving-500", "500")
    res = await rig.check("restart_web")
    trig = named(res, "trigger")
    assert trig["state"] == "not_met" and "HTTP 500" in trig["detail"], trig
    assert trig["reading"] == "web.up", trig
    assert res["would_run"] is False, res["checks"]


async def test_the_same_for_503(make):
    rig = await _serving(make, "serving-503", "503")
    res = await rig.check("restart_web")
    trig = named(res, "trigger")
    assert trig["state"] == "not_met" and "HTTP 503" in trig["detail"], trig
    assert res["would_run"] is False, res["checks"]


async def test_a_process_that_is_not_serving_at_all_still_counts_as_down(make):
    """The crash shape: the probe cannot connect (ConnectError) and the process is not running."""
    rig = await _web(make, "crashed", up=0, running=0)
    rig.src.kill("web.latency_s", why="ConnectError")
    res = await rig.check("restart_web")
    trig = named(res, "trigger")
    assert trig["state"] == "met" and trig["reading"] == "web.up", trig
    assert res["would_run"] is True, res["checks"]


@pytest.mark.parametrize("code", ["502", "504"])
async def test_a_proxy_answer_for_a_dead_or_wedged_backend_still_counts_as_down(make, code):
    """502 and 504 are a thing in front of the app answering for it (or giving up): the process is not serving."""
    rig = await _serving(make, f"proxy-{code}", code)
    res = await rig.check("restart_web")
    trig = named(res, "trigger")
    assert trig["state"] == "met" and trig["reading"] == "web.up", trig
    assert res["would_run"] is True, res["checks"]


async def test_an_unreadable_running_keeps_todays_behaviour(make):
    """The guard fires only on positive evidence: `running` that cannot be read leaves the down part as it is."""
    rig = await _serving(make, "running-dark", "500", running=None)
    res = await rig.check("restart_web")
    trig = named(res, "trigger")
    assert trig["state"] == "met" and trig["reading"] == "web.up", trig
    assert res["would_run"] is True, res["checks"]


async def test_an_app_at_the_memory_ceiling_still_gets_restarted(make):
    """Another trigger part still fires: memory at 0.98 is over the fixed ceiling 0.97, so the trigger is met even
    in the serving-error shape."""
    rig = await _serving(make, "serving-500-fat", "500")
    rig.src.set("web.memory_ratio", 0.98)
    res = await rig.check("restart_web")
    trig = named(res, "trigger")
    assert trig["state"] == "met" and "ceiling" in trig["detail"], trig
    assert res["would_run"] is True, res["checks"]


async def test_an_action_with_its_own_when_lines_is_untouched(make):
    """The owner opted in: `when: web.up == 0` runs the restart in the serving-error shape, on the when lines alone."""
    rig = make(profile_text(RESTART_WEB_AND_WHEN), folder="when")
    rig.up("web", "worker", "db")
    rig.src.set("web.up", 0)
    rig.src.kill("web.latency_s", why="http 500")
    await rig.alert("ServiceDown", "web")
    res = await rig.check("restart_web_when")
    assert res["would_run"] is True, res["checks"]
    assert named(res, "trigger") is None, res["checks"]
