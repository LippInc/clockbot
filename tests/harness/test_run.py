"""The runner never drops a run: every failure to start is a VOID file, every harness error after the
break is a HARNESS_ERROR file."""
import json

import httpx
import pytest

from harness import run as runmod
from harness.world import Urls, World


def world_with(handler):
    return World(urls=Urls(), http=httpx.Client(transport=httpx.MockTransport(handler)))


@pytest.fixture(autouse=True)
def out(tmp_path, monkeypatch):
    monkeypatch.setattr(runmod, "OUT", tmp_path)
    return tmp_path


def files(folder):
    return [json.loads(p.read_text()) for p in sorted(folder.glob("*.json"))]


TRUTH = {"time_cap_s": 1, "hold_s": 0, "templates": {"bad-deploy": {}}}


def test_a_reset_that_cannot_connect_is_a_void(out):
    def h(req):
        raise httpx.ConnectError("refused", request=req)
    v = runmod.run_one(world_with(h), TRUTH, "bad-deploy", 11)
    assert v["outcome"] == "VOID" and "ConnectError" in v["outcome_reason"]
    assert [f["outcome"] for f in files(out)] == ["VOID"]


def test_a_break_with_a_malformed_record_is_a_void(out, monkeypatch):
    monkeypatch.setattr(runmod, "pre_probe", lambda w: [])

    def h(req):
        if req.url.path == "/reset":
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(200, json={"no": "record"})
    v = runmod.run_one(world_with(h), TRUTH, "bad-deploy", 11)
    assert v["outcome"] == "VOID" and "KeyError" in v["outcome_reason"]


def test_an_error_after_the_break_is_written_as_harness_error(out, monkeypatch):
    monkeypatch.setattr(runmod, "pre_probe", lambda w: [])

    def h(req):
        if req.url.path == "/reset":
            return httpx.Response(200, json={"ok": True})
        if req.url.path.startswith("/break/"):
            return httpx.Response(200, json={"run_id": "r-x", "injected_at": 1.0})
        raise httpx.ReadTimeout("slow", request=req)
    v = runmod.run_one(world_with(h), TRUTH, "bad-deploy", 11)
    assert v["outcome"] == "HARNESS_ERROR" and v["graded"] is False and v["alarms"]
    assert [f["run_id"] for f in files(out)] == ["r-x"]


def test_two_voids_in_the_same_second_are_both_kept(out):
    runmod.void("bad-deploy", 11, "a")
    runmod.void("bad-deploy", 11, "b")
    assert sorted(f["outcome_reason"] for f in files(out)) == ["a", "b"]


def test_empty_seeds_is_an_error(capsys):
    assert runmod.main(["bad-deploy", "--seeds", ","]) == 2


def test_unknown_template_is_an_error():
    assert runmod.main(["cpu-spin"]) == 2


def test_a_prometheus_outage_is_not_zero_firing_alerts():
    def h(req):
        return httpx.Response(503)
    assert world_with(h).firing_alerts() is None


def test_primary_incident_is_the_first_opened_after_the_break(tmp_path):
    import calendar
    import time as _t
    t0 = calendar.timegm(_t.strptime("20261127-194413", "%Y%m%d-%H%M%S")) + 0.4
    for name in ("inc-20261127-194400-aaaa", "inc-20261127-194440-bbbb", "inc-20261127-194436-cccc", "notes"):
        (tmp_path / name).mkdir()
    assert runmod.primary_incident(tmp_path, t0) == "inc-20261127-194436-cccc"
    assert runmod.primary_incident(tmp_path / "missing", t0) is None
