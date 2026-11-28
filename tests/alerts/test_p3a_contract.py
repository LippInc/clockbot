"""Contract tests for clockbot.alerts (part 3), written blind to its code.

Every assertion here comes from the part 3 contract spec (anyapp-contract.md sections 4
and 10), not from any implementation, plus the shape of a real
Alertmanager v4 webhook body as today's code reads one (clockbot/opsapi/oplog.py AlertBook.ingest,
clockbot/opsapi/app.py /v1/alerts/webhook). The negative cases come first: each feeds a bad body or
a bad secret and requires the named refusal.

All `now` values are far from the real clock (real epoch is about 1.79e9 in 2026; these are 1e6 and
2e6, weeks after 1970). A module that secretly reads the clock fails these, because every cutoff
computed from time.time() lands about 1.79 billion seconds away from the ones the test asks for.

Two details the contract leaves open are flagged inline and in the return note:
- how parse() learns the declared service ids: this file passes them as source["services"],
  the only channel parse()'s signature leaves;
- the AlertBook constructor: settled by the lead at review as AlertBook(resolve_after={source id:
  resolve_after_s}), 900 for a source it does not name (the builder's form; the loader bounds the value).
"""
from __future__ import annotations

import dataclasses
import json
import time
from datetime import datetime

import pytest

from clockbot.alerts.adapters import ADAPTERS
from clockbot.alerts.book import AlertBook
from clockbot.alerts.record import Alert
from clockbot.alerts.replay import ReplayGuard

SECRET = "am-webhook-secret"
NOW = 1_000_000.0  # passed to every parse/guard call; results must follow it, not the real clock
T0 = 2_000_000.0  # start of firing for the book tests
SIZE_CAP = 256 * 1024  # contract: raw body over 256 KB is too_large


# ---- fixtures and helpers ------------------------------------------------------------


def am_source(**over) -> dict:
    """An alerts.sources[] entry as the contract's section 10 lists it for alertmanager."""
    src = {"id": "am", "kind": "alertmanager", "secret_env": "AM_TOKEN",
           "services": ["web", "db"]}  # services: open point, see module docstring
    src.update(over)
    return src


def as_parsed(result):
    """Parsed is positional (alerts, refusal, replay_key, reply); accept a tuple/NamedTuple or an
    object with those attributes. The contract fixes the four positions, not the container type."""
    try:
        alerts, refusal, replay_key, reply = result
    except TypeError:
        alerts, refusal, replay_key, reply = result.alerts, result.refusal, result.replay_key, result.reply
    return alerts, refusal, replay_key, reply


def parse_am(body, source=None, secret=SECRET, now=NOW, headers=None, raw=None):
    if headers is None:
        headers = {"Authorization": f"Bearer {secret}"} if secret else {}
    if raw is None:
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    return as_parsed(ADAPTERS["alertmanager"].parse(raw, headers, source or am_source(), secret, now))


def am_body(entries, status="firing"):
    """A real-shaped Alertmanager v4 body: the top-level fields a real sender carries."""
    return {
        "version": "4",
        "groupKey": '{}:{alertname="HighErrorRate"}',
        "truncatedAlerts": 0,
        "status": status,
        "receiver": "clockbot",
        "groupLabels": {"alertname": "HighErrorRate"},
        "commonLabels": {"alertname": "HighErrorRate", "service": "web", "severity": "warning"},
        "commonAnnotations": {"summary": "High error rate on web"},
        "externalURL": "http://alertmanager:9093/#/alerts?receiver=clockbot",
        "alerts": entries,
    }


def am_entry(**over) -> dict:
    """One alerts[] entry as Alertmanager v4 sends it: firing alerts carry the Go zero time in
    endsAt, RFC3339 strings in the times, strings only in labels and annotations."""
    entry = {
        "status": "firing",
        "labels": {"alertname": "HighErrorRate", "service": "web", "severity": "warning",
                   "instance": "web-1"},
        "annotations": {"summary": "High error rate on web", "description": "5xx above 5% for 5m"},
        "startsAt": "2026-11-28T10:00:00Z",
        "endsAt": "0001-01-01T00:00:00Z",
        "generatorURL": "http://prometheus:9090/graph?g0.expr=error_rate",
        "fingerprint": "f42a2b0f95d0c8ac",
    }
    entry.update(over)
    return entry


def same_time(actual, given: str) -> bool:
    """The contract does not say whether the record keeps times as given (RFC3339 strings) or
    parses them; a conforming adapter may do either, so this accepts both."""
    if isinstance(actual, str):
        return actual == given
    if isinstance(actual, datetime):
        return actual == datetime.fromisoformat(given.replace("Z", "+00:00"))
    if isinstance(actual, (int, float)) and not isinstance(actual, bool):  # unix seconds (settled at review)
        return actual == datetime.fromisoformat(given.replace("Z", "+00:00")).timestamp()
    return False


def make_alert(**over) -> Alert:
    """An Alert built straight from the section 4 field list, for the book and guard tests."""
    fields = dict(
        id="am:f42a2b0f95d0c8ac",
        source="am",
        name="HighErrorRate",
        status="firing",
        severity="warning",
        fingerprint="f42a2b0f95d0c8ac",
        service="web",
        starts_at="2026-11-28T10:00:00Z",
        ends_at=None,
        labels={"alertname": "HighErrorRate", "severity": "warning"},
        annotations={"summary": "High error rate on web"},
    )
    fields.update(over)
    return Alert(**fields)


def make_book(**source_over) -> AlertBook:
    """The book fed each source's resolve_after_s (900 when a source is not named)."""
    if "resolve_after_s" in source_over:
        return AlertBook(resolve_after={"am": source_over["resolve_after_s"]})
    return AlertBook()


# ---- refusals: a status that is neither firing nor resolved ---------------------------


def test_a_status_that_is_neither_firing_nor_resolved_is_refused():
    alerts, refusal, _, _ = parse_am(am_body([am_entry(status="suppressed")]))
    assert refusal == "unknown_status:suppressed"
    assert alerts == []


def test_a_refused_body_yields_no_alerts_even_around_a_good_entry():
    body = am_body([am_entry(), am_entry(status="suppressed", fingerprint="0bad0c0ffee00001")])
    alerts, refusal, _, _ = parse_am(body)
    assert refusal == "unknown_status:suppressed"
    assert alerts == []


# ---- refusals: secrets and tokens -----------------------------------------------------


def test_missing_secret_refuses_everything_even_with_a_valid_looking_header():
    # "a missing or empty secret refuses everything (never accepts unsigned)": no secret means no
    # accepted body, whatever the header claims. The contract names no refusal word for this case,
    # so the test requires a refusal and an empty alert list, not a specific word.
    alerts, refusal, _, _ = parse_am(am_body([am_entry()]), secret="", headers={"Authorization": f"Bearer {SECRET}"})
    assert refusal
    assert alerts == []


def test_empty_secret_refuses_everything_including_unsigned():
    alerts, refusal, _, _ = parse_am(am_body([am_entry()]), secret="", headers={})
    assert refusal
    assert alerts == []


def test_wrong_bearer_token_is_refused():
    alerts, refusal, _, _ = parse_am(am_body([am_entry()]), headers={"Authorization": "Bearer wrong"})
    assert refusal == "bad_signature"
    assert alerts == []


def test_missing_authorization_header_is_refused():
    alerts, refusal, _, _ = parse_am(am_body([am_entry()]), headers={})
    assert refusal == "bad_signature"
    assert alerts == []


# ---- refusals: too_large, size before parse -------------------------------------------


def test_oversize_body_is_refused_too_large_before_json_is_parsed():
    # The body is one byte over the cap and is not JSON at all: only a size check that runs before
    # parsing can answer too_large here, which is the "fast" the contract asks for.
    alerts, refusal, _, _ = parse_am(None, raw=b"x" * (SIZE_CAP + 1))
    assert refusal == "too_large"
    assert alerts == []


def test_a_body_at_exactly_the_size_cap_is_not_refused_too_large():
    # "raw body over 256 KB" is over, not at; this body falls through the size check and is then
    # refused for the stated reason that fits it, not_json.
    alerts, refusal, _, _ = parse_am(None, raw=b"x" * SIZE_CAP)
    assert refusal == "not_json"
    assert alerts == []


def test_json_nested_deeper_than_32_is_refused_too_large():
    raw = ('{"a":' * 33 + "1" + "}" * 33).encode()
    assert json.loads(raw) is not None  # valid JSON, so the refusal comes from depth, not not_json
    alerts, refusal, _, _ = parse_am(None, raw=raw)
    assert refusal == "too_large"
    assert alerts == []


# ---- the happy paths: one Alert per entry, the right fields ---------------------------


def test_a_firing_body_gives_one_alert_per_entry_with_the_right_fields():
    body = am_body([
        am_entry(),
        am_entry(fingerprint="7c1a9e33b2d40f61", labels={
            "alertname": "HighErrorRate", "service": "db", "severity": "critical",
            "instance": "db-1"}),
    ])
    alerts, refusal, _, _ = parse_am(body)
    assert refusal is None
    assert len(alerts) == 2
    a = alerts[0]
    assert isinstance(a, Alert)
    for field in ("id", "source", "name", "status", "severity", "fingerprint", "service",
                  "starts_at", "ends_at", "labels", "annotations"):
        assert hasattr(a, field), f"section 4 field missing: {field}"
    assert a.source == "am"
    assert a.name == "HighErrorRate"  # the alertname label, as today's ingest reads it
    assert a.status == "firing"
    assert a.fingerprint == "f42a2b0f95d0c8ac"
    assert a.service == "web"
    assert a.severity == "warning"  # from labels.severity; the only severity a v4 body carries
    assert same_time(a.starts_at, "2026-11-28T10:00:00Z")
    # endsAt of a firing alert is the Go zero time in a real body; the contract does not say
    # whether it is kept as given, parsed, or nulled, so all three readings pass here.
    assert a.ends_at is None or same_time(a.ends_at, "0001-01-01T00:00:00Z")
    assert a.labels == {"alertname": "HighErrorRate", "service": "web", "severity": "warning",
                        "instance": "web-1"}
    assert a.annotations == {"summary": "High error rate on web", "description": "5xx above 5% for 5m"}
    assert a.key == "am:f42a2b0f95d0c8ac"
    b = alerts[1]
    assert b.fingerprint == "7c1a9e33b2d40f61"
    assert b.status == "firing"
    assert b.severity == "critical"
    assert b.key == "am:7c1a9e33b2d40f61"


def test_a_resolved_body_gives_a_resolved_alert():
    entry = am_entry(status="resolved", startsAt="2026-11-28T09:55:00Z", endsAt="2026-11-28T10:05:00Z")
    alerts, refusal, _, _ = parse_am(am_body([entry], status="resolved"))
    assert refusal is None
    assert len(alerts) == 1
    a = alerts[0]
    assert a.status == "resolved"
    assert same_time(a.starts_at, "2026-11-28T09:55:00Z")
    assert same_time(a.ends_at, "2026-11-28T10:05:00Z")


# ---- the service label ----------------------------------------------------------------


def test_the_service_label_picks_declared_undeclared_gives_none_missing_gives_none():
    body = am_body([
        am_entry(labels={"alertname": "HighErrorRate", "service": "web", "severity": "warning"},
                 fingerprint="aa00000000000001"),
        am_entry(labels={"alertname": "HighErrorRate", "service": "payments", "severity": "warning"},
                 fingerprint="aa00000000000002"),
        am_entry(labels={"alertname": "HighErrorRate", "severity": "warning"},
                 fingerprint="aa00000000000003"),
    ])
    alerts, refusal, _, _ = parse_am(body)
    assert refusal is None
    assert len(alerts) == 3
    by_fp = {a.fingerprint: a for a in alerts}
    assert by_fp["aa00000000000001"].service == "web"  # declared: the service is named
    assert by_fp["aa00000000000002"].service is None  # undeclared: page only
    assert by_fp["aa00000000000003"].service is None  # label missing: page only


# ---- UNTRUSTED text is kept as given ---------------------------------------------------


def test_label_values_and_annotations_are_kept_as_given():
    labels = {"alertname": "HighErrorRate", "service": "web", "severity": "warning",
              "runbook": "a:b=c; wcześniej", "empty": "", "jsonish": '{"not":"parsed"}'}
    annotations = {"summary": "5xx > 5% — check the dashboards", "grep_me": "fingerprint-like: deadbeef"}
    entry = am_entry(labels=labels, annotations=annotations)
    alerts, refusal, _, _ = parse_am(am_body([entry]))
    assert refusal is None
    assert alerts[0].labels == labels
    assert alerts[0].annotations == annotations


# ---- the record itself -----------------------------------------------------------------


def test_the_record_is_frozen_and_key_is_source_fingerprint():
    a = make_alert()
    assert a.key == "am:f42a2b0f95d0c8ac"
    with pytest.raises(dataclasses.FrozenInstanceError):
        a.status = "resolved"


# ---- the book: changed only, firing and recently_resolved by now -----------------------


def test_book_ingest_returns_only_changed_alerts():
    book = make_book()
    a = make_alert()
    assert book.ingest([a], now=NOW) == [a]  # first sight is a change
    assert book.ingest([a], now=NOW + 1) == []  # the same firing again: nothing
    r = make_alert(status="resolved", id="resolved", ends_at="2026-11-28T10:05:00Z")
    assert book.ingest([r], now=NOW + 2) == [r]  # firing -> resolved
    assert book.ingest([r], now=NOW + 3) == []
    f2 = make_alert(id="refired")
    assert book.ingest([f2], now=NOW + 4) == [f2]  # resolved -> firing again
    assert book.ingest([f2], now=NOW + 5) == []


def test_book_keys_alerts_by_source_and_fingerprint():
    # Alert.key is source:fingerprint, so the same fingerprint under two sources is two records.
    book = AlertBook()
    a = make_alert()
    b = make_alert(source="am2", id="am2:f42a2b0f95d0c8ac")
    changed = book.ingest([a, b], now=NOW)
    assert len(changed) == 2
    assert {c.key for c in changed} == {a.key, b.key}


def test_firing_and_recently_resolved_follow_the_passed_now():
    book = make_book()
    a = make_alert()
    book.ingest([a], now=NOW)
    assert [x.key for x in book.firing(now=NOW)] == [a.key]
    assert book.recently_resolved(300, now=NOW) == []
    r = make_alert(status="resolved", id="resolved", ends_at="2026-11-28T10:05:00Z")
    book.ingest([r], now=NOW + 1000)
    assert book.firing(now=NOW + 1000) == []
    assert [x.key for x in book.recently_resolved(300, now=NOW + 1000)] == [r.key]
    assert [x.key for x in book.recently_resolved(300, now=NOW + 1299)] == [r.key]  # 299s inside
    assert book.recently_resolved(300, now=NOW + 1301) == []  # 301s: outside the window


# ---- the book: expiry ------------------------------------------------------------------


def test_an_alert_that_never_resolves_expires_after_resolve_after_s():
    book = make_book()  # no resolve_after_s on the source: the contract default of 900
    a = make_alert()
    book.ingest([a], now=T0)
    assert book.expire(now=T0 + 899) == []  # inside the window: still firing
    assert [x.key for x in book.firing(now=T0 + 899)] == [a.key]
    assert book.expire(now=T0 + 901) == [a]  # 901s firing, no resolve ever sent: expired
    assert book.firing(now=T0 + 901) == []  # expired: neither firing...
    assert book.recently_resolved(90000, now=T0 + 901) == []  # ...nor recently resolved
    assert book.expire(now=T0 + 902) == []  # and expire returns it once only


def test_expiry_uses_the_source_own_resolve_after_s():
    book = make_book(resolve_after_s=60)
    a = make_alert()
    book.ingest([a], now=T0)
    assert book.expire(now=T0 + 59) == []
    assert [x.key for x in book.firing(now=T0 + 59)] == [a.key]
    assert book.expire(now=T0 + 61) == [a]
    assert book.firing(now=T0 + 61) == []


def test_a_new_firing_after_expiry_fires_again_and_expires_again():
    book = make_book(resolve_after_s=60)
    a = make_alert()
    book.ingest([a], now=T0)
    book.expire(now=T0 + 61)
    f2 = make_alert(id="refired")
    assert book.ingest([f2], now=T0 + 1000) == [f2]  # expiry is not a tombstone: it fires again
    assert [x.key for x in book.firing(now=T0 + 1000)] == [f2.key]
    assert book.expire(now=T0 + 1061) == [f2]  # and the new firing can expire too, once
    assert book.expire(now=T0 + 1062) == []


# ---- the replay guard ------------------------------------------------------------------


def test_replay_guard_refuses_inside_the_window_and_forgets_after():
    guard = ReplayGuard(window_s=300)
    assert guard.seen("am:f42a2b0f95d0c8ac", now=NOW) is False  # first sight passes
    assert guard.seen("am:f42a2b0f95d0c8ac", now=NOW + 299) is True  # inside the window: refused
    assert guard.seen("am:f42a2b0f95d0c8ac", now=NOW + 301) is False  # forgotten after the window
    assert guard.seen("am:f42a2b0f95d0c8ac", now=NOW + 302) is True  # and counts again once seen
    assert guard.seen("am:other", now=NOW) is False  # keys are independent


# ---- no module reads the clock ---------------------------------------------------------


def test_no_alerts_module_reads_the_clock(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("a clock read: the interface passes `now` instead")

    monkeypatch.setattr(time, "time", boom)
    monkeypatch.setattr(time, "monotonic", boom)

    alerts, refusal, _, _ = parse_am(am_body([am_entry()]))
    assert refusal is None and len(alerts) == 1

    book = make_book(resolve_after_s=60)
    book.ingest(alerts, now=NOW)
    assert len(book.firing(now=NOW)) == 1
    assert book.recently_resolved(300, now=NOW) == []
    assert len(book.expire(now=NOW + 61)) == 1
    assert ReplayGuard(300).seen("am:f42a2b0f95d0c8ac", now=NOW) is False
