"""p3a unit tests: the Alert record, AlertBook, ReplayGuard, the Alertmanager adapter.

The negative cases come first: every refusal and every book/replay rule is fed a known-bad
input it must catch (the lane gate's two plants are shown red in the lane's return note).
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from clockbot.alerts import Alert, AlertBook, ReplayGuard
from clockbot.alerts.adapters import ADAPTERS

SECRET = "hook-secret"
SOURCE = {"id": "am", "kind": "alertmanager", "secret_env": "AM_TOKEN", "services": ["web", "db"]}
NOW = 1000.0
T0 = datetime(2026, 11, 28, 10, 0, 0, tzinfo=timezone.utc).timestamp()


def entry(**over):
    e = {
        "status": "firing",
        "labels": {"alertname": "HighErrorRate", "service": "web", "severity": "critical"},
        "annotations": {"summary": "too many errors"},
        "fingerprint": "fp1",
        "startsAt": "2026-11-28T10:00:00Z",
        "endsAt": "0001-01-01T00:00:00Z",
    }
    e.update(over)
    return e


def parse(payload, source=SOURCE, secret=SECRET, headers=None):
    if headers is None:
        headers = {"Authorization": f"Bearer {SECRET}"}
    return ADAPTERS["alertmanager"].parse(payload, headers, source, secret, now=NOW)


def body(payload) -> bytes:
    return json.dumps(payload).encode()


def alert(fp="fp1", status="firing", source="am"):
    return Alert(id=f"{source}:{fp}@{T0:.3f}", source=source, name="HighErrorRate",
                 status=status, severity="critical", fingerprint=fp, service="web",
                 starts_at=T0, ends_at=None, labels={}, annotations={})


# ---- the adapter refuses bad input -------------------------------------------------------

def test_a_wrong_bearer_is_refused():
    parsed = parse(body({"alerts": [entry()]}), headers={"Authorization": "Bearer wrong"})
    assert parsed.alerts == [] and parsed.refusal == "bad_signature"


def test_a_missing_or_mistyped_authorization_header_is_refused():
    assert parse(body({"alerts": [entry()]}), headers={}).refusal == "bad_signature"
    assert parse(body({"alerts": [entry()]}), headers={"Authorization": SECRET}).refusal \
        == "bad_signature"  # the scheme word is part of the compared string


def test_an_empty_secret_refuses_everything():
    parsed = parse(body({"alerts": [entry()]}), secret="")  # even with the correct bearer
    assert parsed.alerts == [] and parsed.refusal == "bad_signature"


def test_header_names_are_case_insensitive():
    parsed = parse(body({"alerts": [entry()]}), headers={"authorization": f"Bearer {SECRET}"})
    assert parsed.refusal is None and len(parsed.alerts) == 1


def test_not_json_and_a_non_object_root_are_refused():
    assert parse(b"<html>busy</html>").refusal == "not_json"
    assert parse(b"[1, 2]").refusal == "not_json"


def test_an_oversize_body_is_refused():
    parsed = parse(b'{"x": "' + b"a" * (256 * 1024) + b'"}')
    assert parsed.refusal == "too_large" and parsed.alerts == []


def test_a_body_nested_too_deep_is_refused_but_text_depth_is_not_nesting():
    deep = "1"
    for _ in range(35):
        deep = f'{{"a": [{deep}]}}'
    assert parse(deep.encode()).refusal == "too_large"
    shallow = {"alerts": [entry(annotations={"tree": '{"a": ' * 15 + "1" + "}" * 15})]}
    assert parse(body(shallow)).refusal is None


def test_unknown_status_is_refused_naming_the_value():
    assert parse(body({"alerts": [entry(status="paused")]})).refusal == "unknown_status:paused"
    assert parse(body({"alerts": [entry(status=None)]})).refusal == "unknown_status:None"


def test_missing_or_broken_fields_are_refused_by_name():
    assert parse(body({"alerts": [entry(fingerprint="")]})).refusal == "missing_field:fingerprint"
    assert parse(body({"alerts": [entry(fingerprint=None)]})).refusal \
        == "missing_field:fingerprint"
    assert parse(body({"alerts": [entry(labels={"severity": "x"})]})).refusal \
        == "missing_field:alertname"
    assert parse(body({"alerts": [entry(labels="web")]})).refusal == "missing_field:alertname"
    assert parse(body({"alerts": [entry(startsAt="not-a-time")]})).refusal \
        == "missing_field:startsAt"
    assert parse(body({"alerts": [entry(startsAt=None)]})).refusal == "missing_field:startsAt"
    assert parse(body({"alerts": [entry(endsAt="not-a-time")]})).refusal == "missing_field:endsAt"
    assert parse(body({"alerts": ["just-a-string"]})).refusal == "missing_field:alerts"


# ---- the adapter's happy path -------------------------------------------------------------

def test_one_alert_per_entry_with_every_field():
    second = entry(status="resolved", fingerprint="fp2",
                   labels={"alertname": "HighErrorRate", "service": "db"},
                   endsAt="2026-11-28T10:05:00Z")
    parsed = parse(body({"version": "4", "alerts": [entry(), second]}))
    assert parsed.refusal is None and parsed.replay_key is None and parsed.reply is None
    a = parsed.alerts[0]
    assert (a.source, a.name, a.status, a.fingerprint, a.service, a.severity) \
        == ("am", "HighErrorRate", "firing", "fp1", "web", "critical")
    assert a.starts_at == T0
    assert a.ends_at is None  # AM's Go zero time means no end
    assert parsed.alerts[1].ends_at is not None
    assert a.key == "am:fp1" and a.id.startswith("am:fp1@")
    assert a.labels["service"] == "web" and a.annotations["summary"] == "too many errors"
    assert parsed.alerts[1].status == "resolved" and parsed.alerts[1].service == "db"
    assert parsed.alerts[1].ends_at == datetime(2026, 11, 28, 10, 5,
                                                tzinfo=timezone.utc).timestamp()


def test_service_only_from_the_declared_list():
    out = parse(body({"alerts": [entry(labels={"alertname": "A", "service": "cdn"})]}))
    assert out.alerts[0].service is None  # not a declared id: page only
    out = parse(body({"alerts": [entry(labels={"alertname": "A"})]}))
    assert out.alerts[0].service is None
    out = parse(body({"alerts": [entry(labels={"alertname": "A", "job": "api"})]}),
                source={"id": "am", "service_label": "job", "services": ["api"]})
    assert out.alerts[0].service == "api"


def test_times_read_as_utc_never_as_this_machine():
    a = parse(body({"alerts": [entry(startsAt="2026-11-28T10:00:00")]})).alerts[0]
    assert a.starts_at == T0  # no timezone: read as UTC (this machine runs UTC+2 in November)
    a = parse(body({"alerts": [entry(startsAt="2026-11-28T12:00:00+02:00")]})).alerts[0]
    assert a.starts_at == T0
    a = parse(body({"alerts": [entry(startsAt="2026-11-28T10:00:00.987654321Z")]})).alerts[0]
    assert a.starts_at == T0 + 0.987654  # nanosecond fractions parse (kept to microseconds)


def test_an_empty_alerts_list_is_accepted_with_no_alerts():
    parsed = parse(body({"version": "4", "alerts": []}))
    assert parsed.alerts == [] and parsed.refusal is None


# ---- the record ---------------------------------------------------------------------------

def test_the_record_is_frozen_and_to_dict_carries_key():
    a = alert()
    with pytest.raises(Exception):
        a.status = "resolved"  # frozen
    assert a.key == "am:fp1"
    assert set(a.to_dict()) == {"id", "source", "name", "status", "severity", "fingerprint",
                                "service", "starts_at", "ends_at", "labels", "annotations", "key"}


# ---- the book -----------------------------------------------------------------------------

def test_an_empty_book_answers_empty():
    book = AlertBook()
    assert book.firing(0.0) == [] and book.expire(0.0) == []
    assert book.recently_resolved(60.0, now=0.0) == []


def test_ingest_returns_only_status_changes():
    book = AlertBook({"am": 60.0})
    a = alert()
    assert book.ingest([a], now=0.0) == [a]  # first sighting counts as a change
    assert book.ingest([a], now=1.0) == []  # same status again: not a change
    r = alert(status="resolved")
    assert book.ingest([r], now=2.0) == [r]  # firing -> resolved
    assert book.ingest([r], now=3.0) == []
    assert book.ingest([a], now=4.0) == [a]  # resolved -> firing again


def test_a_silent_sender_expires_once_and_can_come_back():
    book = AlertBook({"am": 60.0})
    a = alert()
    book.ingest([a], now=0.0)
    assert [x.fingerprint for x in book.firing(59.0)] == ["fp1"]
    assert book.expire(59.0) == []
    assert book.firing(61.0) == []  # past resolve_after_s with no new firing
    assert [x.fingerprint for x in book.expire(61.0)] == ["fp1"]  # reported once
    assert book.expire(62.0) == []  # never again
    assert book.firing(62.0) == [] and book.recently_resolved(3600.0, now=62.0) == []
    assert book.ingest([alert(status="resolved")], now=63.0) != []  # expired -> resolved: change
    assert [x.fingerprint for x in book.recently_resolved(60.0, now=63.0)] == ["fp1"]
    assert book.ingest([a], now=64.0) != []  # resolved -> firing: change
    assert [x.fingerprint for x in book.firing(64.0)] == ["fp1"]


def test_firing_hides_an_overdue_alert_even_before_the_sweep():
    book = AlertBook({"am": 60.0})
    book.ingest([alert()], now=0.0)
    assert book.firing(61.0) == []  # a stale firing can allow nothing unswpt
    assert [x.fingerprint for x in book.expire(61.0)] == ["fp1"]


def test_a_fresh_firing_resets_the_expiry_deadline():
    book = AlertBook({"am": 60.0})
    book.ingest([alert()], now=0.0)
    book.ingest([alert()], now=50.0)  # a chatty sender, same status
    assert book.expire(100.0) == []
    assert [x.fingerprint for x in book.firing(109.0)] == ["fp1"]
    assert [x.fingerprint for x in book.expire(111.0)] == ["fp1"]  # 61 s after the last firing


def test_each_source_expires_on_its_own_deadline():
    book = AlertBook({"am": 60.0})
    book.ingest([alert(), alert(fp="fp9", source="other")], now=0.0)
    assert [x.source for x in book.expire(61.0)] == ["am"]  # "other" has no entry: default
    assert [x.fingerprint for x in book.firing(61.0)] == ["fp9"]
    assert [x.fingerprint for x in book.expire(901.0)] == ["fp9"]  # default resolve_after 900 s


def test_recently_resolved_window_and_re_sends():
    book = AlertBook({"am": 60.0})
    book.ingest([alert(status="resolved")], now=100.0)
    assert [x.fingerprint for x in book.recently_resolved(50.0, now=149.0)] == ["fp1"]
    assert book.recently_resolved(50.0, now=151.0) == []
    book.ingest([alert(status="resolved")], now=150.0)  # a re-send refreshes recency
    assert [x.fingerprint for x in book.recently_resolved(50.0, now=199.0)] == ["fp1"]


def test_clear_forgets_everything():
    book = AlertBook({"am": 60.0})
    book.ingest([alert()], now=0.0)
    book.clear()
    assert book.firing(1.0) == [] and book.expire(1.0) == []


# ---- replay guard -------------------------------------------------------------------------

def test_replay_guard_first_pass_then_replay_then_window_expiry():
    g = ReplayGuard(10.0)
    assert g.seen("k", 0.0) is False
    assert g.seen("k", 5.0) is True
    assert g.seen("k", 10.0) is True  # exactly at the window edge is still inside
    assert g.seen("k", 11.0) is False  # outside the window: allowed again
    assert g.seen("other", 11.0) is False


# ---- lead review fixes (2026-11-28): each test fails on the packet's first version --------

def test_go_zero_end_time_reads_as_no_end():
    # Alertmanager sends Go's zero time for "no end"; stored as year 1 it would sort as long resolved.
    parsed = parse(body({"alerts": [entry()]}))
    assert parsed.refusal is None and parsed.alerts[0].ends_at is None


@pytest.mark.parametrize("payload", [{}, {"alerts": 5}, {"alerts": True}, {"alerts": {"a": 1}}, {"alerts": None}])
def test_a_body_whose_alerts_is_missing_or_not_a_list_is_refused_not_crashed(payload):
    parsed = parse(body(payload))
    assert parsed.alerts == [] and parsed.refusal == "missing_field:alerts"


def test_a_refire_within_the_same_second_is_a_new_episode():
    a = parse(body({"alerts": [entry(startsAt="2026-11-28T10:00:00.200Z")]})).alerts[0]
    b = parse(body({"alerts": [entry(startsAt="2026-11-28T10:00:00.700Z")]})).alerts[0]
    assert a.id != b.id
