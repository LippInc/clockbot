"""The restart trigger and the memory reading: a service that is down is restarted without any memory number, and a
memory number read against the host (no limit on the service) or missing (no honest number) says so in the check."""
from __future__ import annotations

from tests.opsapi.test_p2_core_kit import make, named  # noqa: F401  (make is a fixture)
from tests.opsapi.test_p2_core_kit import profile_text

RESTART_WEB = '  restart_web: {verb: restart, targets: [web], mode: auto, budget: 5/h}\n'
HOST = {"memory_ratio_of": "host"}
WHY = {"memory_ratio_why": "MemoryMax is infinity (no limit) and the host's MemTotal cannot be read, so there is nothing to divide by"}


async def _web(make, folder: str, state: dict, **readings):
    rig = make(profile_text(RESTART_WEB), folder=folder)
    rig.up("web", "worker", "db")
    rig.drivers["docker"].states["web"] = dict(state)
    for name, value in readings.items():
        if value is None:
            rig.src.kill(f"web.{name}")
        else:
            rig.src.set(f"web.{name}", value)
    await rig.alert("ServiceDown", "web")
    return rig


async def test_a_service_that_is_down_is_restarted_with_no_memory_reading_at_all(make):
    """The health-probe `ServiceDown` alert: `web.up` is 0 and `web.memory_ratio` is not checked. The trigger is met."""
    rig = await _web(make, "down", WHY, up=0, memory_ratio=None)
    res = await rig.check("restart_web")
    trig = named(res, "trigger")
    assert trig["state"] == "met" and trig["reading"] == "web.up", trig
    assert res["would_run"] is True, res["checks"]


async def test_a_service_that_answers_with_no_memory_number_is_not_restarted_and_the_check_says_why(make):
    rig = await _web(make, "up", WHY, up=1, memory_ratio=None)
    res = await rig.check("restart_web")
    trig = named(res, "trigger")
    assert trig["state"] == "not_checked" and res["would_run"] is False, trig
    assert "web.memory_ratio" in trig["detail"] and "MemTotal" in trig["detail"], trig["detail"]


async def test_a_memory_number_read_against_the_host_is_named_so_in_the_check(make):
    rig = await _web(make, "host-met", HOST, up=1, memory_ratio=0.97)
    trig = named(await rig.check("restart_web"), "trigger")
    assert trig["state"] == "met" and "host's memory" in trig["detail"], trig["detail"]
    rig = await _web(make, "host-low", HOST, up=1, memory_ratio=0.02)
    res = await rig.check("restart_web")
    trig = named(res, "trigger")
    assert trig["state"] == "not_met" and "host's memory" in trig["detail"], trig["detail"]
    assert res["would_run"] is False


async def test_the_host_words_read_as_plain_english_in_every_memory_part(make):
    """Seen on Ghost (after-fix run, 2026-11-30): the rising-memory part said 'memory of the host's memory (the
    service has no memory limit) not over 0.9 and rising'. The basis goes after the number, once per part."""
    for folder, ratio in (("host-met", 0.97), ("host-low", 0.02)):
        rig = await _web(make, folder, HOST, up=1, memory_ratio=ratio)
        detail = named(await rig.check("restart_web"), "trigger")["detail"]
        assert "memory of the host's memory" not in detail, detail
        assert "host's memory" in detail, detail


async def test_a_memory_number_against_a_set_limit_adds_no_host_words(make):
    rig = await _web(make, "limit", {}, up=1, memory_ratio=0.97)
    trig = named(await rig.check("restart_web"), "trigger")
    assert trig["state"] == "met" and "host" not in trig["detail"], trig["detail"]
