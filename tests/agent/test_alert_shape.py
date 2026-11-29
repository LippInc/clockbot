"""P5-7: the alert the agent reads from the one alert door (`clockbot.alerts.views.agent_view`).

The agent changed in two places only: `_ts` reads unix seconds as well as RFC 3339 text, and `_service_of` reads
the alert's top-level `service` before `labels.service`. Every check here has a known-bad: the old reading of the
same input, run beside it, must give the wrong answer (`OLD_TS`, `OLD_SERVICE_OF` are the base's two bodies).
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

from clockbot.agent import incident as incmod
from clockbot.agent.audit import read_events
from clockbot.alerts.record import Alert, make_id
from clockbot.alerts.views import agent_view

from .fakeops import FakeClock, FakeOps
from .test_incident import finish, setup

T = 1764345600.0  # 2025-11-28T16:00:00Z


def OLD_TS(iso):  # the base's `_ts`, kept here as the known-bad
    if not iso or not isinstance(iso, str):
        return None
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


BOOKS: dict = {}  # train5: part 7's agent has no runbook book; the known-bad below reads none


def OLD_SERVICE_OF(a, runbooks):  # the base's `_service_of`
    svc = (a.get("labels") or {}).get("service") or getattr(runbooks.get(a.get("alertname", "")), "service", None)
    return str(svc) if svc else None


# ---- _ts -------------------------------------------------------------------------------------------------
def test_ts_reads_unix_seconds():
    assert incmod._ts(1764345600.0) == 1764345600.0
    assert OLD_TS(1764345600.0) is None, "known-bad: the old reading ignores a number"


def test_ts_reads_integer_seconds_and_text_the_same():
    assert incmod._ts(1764345600) == incmod._ts("2025-11-28T16:00:00Z") == incmod._ts("2025-11-28T16:00:00+00:00") == T


@pytest.mark.parametrize("bad", [None, "", 0, 0.0, -5, float("nan"), float("inf"), float("-inf"), True, False,
                                 "not a date", [], {}, b"2025-11-28T16:00:00Z", "99999-01-01T00:00:00Z"])
def test_ts_reads_nothing_else(bad):
    assert incmod._ts(bad) is None


# ---- _service_of -----------------------------------------------------------------------------------------
def test_the_top_level_service_is_read_first():
    a = {"alertname": "ServiceDown", "service": "web", "labels": {"alertname": "ServiceDown", "service": "other"}}
    assert incmod.Manager._service_of(a) == "web"
    assert OLD_SERVICE_OF(a, BOOKS) == "other", "known-bad: the old reading takes the sender's label"


def test_the_top_level_service_alone_names_the_service():
    a = {"alertname": "SomethingNew", "service": "web", "labels": {"alertname": "SomethingNew"}}
    assert incmod.Manager._service_of(a) == "web"
    assert OLD_SERVICE_OF(a, BOOKS) is None


@pytest.mark.parametrize("top", [None, "", 0])
def test_without_a_top_level_service_the_label_is_read(top):
    a = {"alertname": "X", "service": top, "labels": {"service": "shop-blue"}}
    assert incmod.Manager._service_of(a) == "shop-blue"


def test_without_either_nothing_names_the_service():
    # train5: part 7 dropped the runbook-book fallback; such an alert names no service and always pages
    assert incmod.Manager._service_of({"alertname": "ServiceDown", "labels": {}}) is None
    assert incmod.Manager._service_of({"alertname": "NoSuchBook", "labels": {}}) is None
    assert incmod.Manager._service_of({"alertname": "NoSuchBook"}) is None


# ---- the record the door sends, read by the agent --------------------------------------------------------
def builtin_alert(service="web", status="firing", starts_at=T):
    fp = f"builtin/ServiceDown/{service}"
    return Alert(id=make_id("builtin", fp, starts_at), source="builtin", name="ServiceDown", status=status,
                 severity="page", fingerprint=fp, service=service, starts_at=starts_at,
                 ends_at=None if status == "firing" else starts_at + 60,
                 labels={"alertname": "ServiceDown", "service": service}, annotations={"summary": "down"})


async def test_the_agent_opens_an_incident_on_a_door_record_and_knows_its_service_and_onset(tmp_path):
    clock, ops, m = setup(tmp_path)
    view = agent_view(builtin_alert(), {"first_seen": 1.0, "last_seen": 2.0, "resolved_seen": None})
    assert view["fingerprint"] == "builtin:builtin/ServiceDown/web" and view["service"] == "web"
    assert m.on_alerts([view])
    inc = next(iter(m.incidents.values()))
    opened = next(e for e in read_events(inc.audit.path) if e["type"] == "incident_opened")
    assert opened["data"]["onset_ts"] == T, "the RFC 3339 text of a door record reads as seconds"
    assert m._services(inc) == {"web"}
    m.incidents.clear()
    await asyncio.sleep(0)


async def test_a_door_record_whose_labels_name_no_service_still_names_it_through_the_top_level(tmp_path):
    clock, ops, m = setup(tmp_path)
    a = builtin_alert()
    a = Alert(**{**a.__dict__, "labels": {"alertname": "ServiceDown"}})
    m.on_alerts([agent_view(a)])
    inc = next(iter(m.incidents.values()))
    assert m._services(inc) == {"web"}
    assert OLD_SERVICE_OF(inc.alerts[0], BOOKS) is None, "known-bad: the old reading would page for any such alert"


async def test_an_alert_that_carries_its_start_in_unix_seconds_is_a_sibling_by_time(tmp_path):
    clock, ops, m = setup(tmp_path)
    m.on_alerts([agent_view(builtin_alert("web"))])
    first = next(iter(m.incidents.values()))
    first.phase, first.closed_at = incmod.CLOSED, T + 30
    late = {"alertname": "SlowResponses", "fingerprint": "builtin:builtin/SlowResponses/web", "status": "firing",
            "service": "web", "labels": {"alertname": "SlowResponses"}, "starts_at": T + 60}  # seconds, as a number
    assert m._sibling_of(late, first) is True
    assert OLD_TS(late["starts_at"]) is None
