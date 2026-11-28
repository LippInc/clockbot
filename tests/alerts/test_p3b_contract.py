"""Contract tests for the generic JSON and Uptime Kuma adapters (part 3 packet b), written blind.

Every assertion comes from the contract (anyapp-contract.md sections 4 and 10, with the 12:18
and 12:26 amendments) and the build lane's spec (p3b.body.md), plus UPTIME-KUMA-FACTS
(p3-docs.md section 4, from Uptime Kuma's own source). The adapters under test
(clockbot/alerts/adapters/generic.py, uptime_kuma.py) are built in another lane and were not
read: they do not exist in this worktree, so the first run of this file fails at collection.

Order of checks is the one p3b.body.md states: size, auth, JSON (not_json, then depth), then
fields. The HMAC signed string is `<X-Clockbot-Timestamp value>.<raw body>`.

All `now` values are far from the real clock (the real epoch is about 1.79e9 in 2026; this file
uses 1e6, weeks after 1970). A module that secretly reads the clock fails, because every cutoff
computed from time.time() lands about 1.79 billion seconds away from the ones asked for.

Contract points left open are flagged inline and in the return note:
- an ignored status in ONE element of a multi-element list: this file reads the spec's
  per-element wording ("in ignored_values -> nothing") as skip that element, siblings still
  parse; the FACTS wording ("accepted, no alert") describes whole single-element bodies;
- a required value of "" is neither missing nor null by the spec's words, while the merged
  alertmanager adapter refuses "" as missing; not tested either way here;
- `reply` for generic is unstated ("most kinds: none"), so reply is asserted nowhere for
  generic; replies are asserted only where a fact states one (the Uptime Kuma test notification);
- whether exactly 32 nesting levels pass: only "deeper than 32 refuses" is stated, and only a
  33-deep refusal is asserted, matching the merged p3a contract tests.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import time
from datetime import datetime, timezone

from clockbot.alerts.adapters import ADAPTERS
from clockbot.alerts.record import Alert

GENERIC = ADAPTERS["generic"]
UPTIME_KUMA = ADAPTERS["uptime_kuma"]

GEN_SECRET = "generic-webhook-secret"
KUMA_SECRET = "kuma-webhook-secret"
NOW = 1_000_000.0  # passed to every parse call; results must follow it, not the real clock
SIZE_CAP = 256 * 1024  # contract: raw body over 256 KB is too_large
ISO_T = "2026-11-28T10:00:00Z"
UTC_TS = datetime(2026, 11, 28, 10, 0, 0, tzinfo=timezone.utc).timestamp()
KUMA_TIME = "2026-11-28T10:00:00.000Z"  # same instant, Uptime Kuma's heartbeat.time shape


# ---- fixtures and helpers ------------------------------------------------------------


def gen_source(**over) -> dict:
    """An alerts.sources[] entry as contract section 10 lists it for generic."""
    src = {
        "id": "gen", "kind": "generic", "secret_env": "GEN_TOKEN", "auth": "bearer",
        "services": ["web", "db"],
        "fields": {"name": "name", "status": "status", "fingerprint": "fingerprint",
                   "service": "service", "summary": "summary"},
        "firing_values": ["down"], "resolved_values": ["up"],
    }
    src.update(over)
    return src


def kuma_source(**over) -> dict:
    """An alerts.sources[] entry for uptime_kuma: bearer and the field map are the kind's own."""
    src = {"id": "kuma", "kind": "uptime_kuma", "secret_env": "KUMA_TOKEN",
           "services": ["web"]}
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


def raw_of(body) -> bytes:
    return body if isinstance(body, bytes) else json.dumps(body).encode()


def sign(raw: bytes, ts: str, secret: str = GEN_SECRET) -> str:
    """The correct signature per p3b.body.md: HMAC-SHA256 hex over `<timestamp>.<raw body>`."""
    return hmac.new(secret.encode(), ts.encode() + b"." + raw, hashlib.sha256).hexdigest()


def parse_gen(body=None, *, source=None, secret=GEN_SECRET, now=NOW, headers=None, raw=None):
    """parse() through the generic adapter. The default header is the bearer one; HMAC tests
    hand their headers explicitly (parse_hmac builds them)."""
    src = source if source is not None else gen_source()
    raw = raw_of(body) if raw is None else raw
    if headers is None:
        headers = {"Authorization": f"Bearer {secret}"}
    return as_parsed(GENERIC.parse(raw, headers, src, secret, now))


def parse_hmac(body=None, *, ts=None, sig=None, prefix=True, with_signature=True,
               with_timestamp=True, secret=GEN_SECRET, now=NOW, source=None, raw=None):
    """parse() with an X-Clockbot-Signature/-Timestamp pair. Defaults: correct signature over
    `<ts>.<raw>` with ts = int(now), both headers present, `sha256=` prefixed."""
    raw = raw_of(body) if raw is None else raw
    ts = str(int(now)) if ts is None else ts
    src = source if source is not None else gen_source(auth="hmac")
    headers = {}
    if with_signature:
        value = sig if sig is not None else sign(raw, ts, secret)
        headers["X-Clockbot-Signature"] = f"sha256={value}" if prefix else value
    if with_timestamp:
        headers["X-Clockbot-Timestamp"] = ts
    return as_parsed(GENERIC.parse(raw, headers, src, secret, now))


def gen_element(**over) -> dict:
    """One element of a generic body: flat, with the paths the default field map names."""
    el = {"name": "HighErrorRate", "status": "down", "fingerprint": "fp-1",
          "service": "web", "summary": "5xx above 5% for 5m"}
    el.update(over)
    return el


def kuma_body(status=0, *, monitor_id=7, monitor_name="web", msg=None, monitor=None,
              heartbeat=None):
    """A real-shaped Uptime Kuma webhook body: {heartbeat, monitor, msg} per webhook.js."""
    if heartbeat is None:
        heartbeat = {"id": 941, "monitor_id": monitor_id, "status": status,
                     "time": KUMA_TIME, "ping": None, "msg": "", "important": False}
    if monitor is None:
        monitor = {"id": monitor_id, "name": monitor_name, "type": "http",
                   "url": "http://web:8000/healthz"}
    if msg is None:
        msg = f"Monitor {monitor_name} Down" if status == 0 else f"Monitor {monitor_name} Up"
    return {"heartbeat": heartbeat, "monitor": monitor, "msg": msg}


def parse_kuma(body, *, source=None, secret=KUMA_SECRET, now=NOW, headers=None, raw=None):
    raw = raw_of(body) if raw is None else raw
    if headers is None:
        headers = {"Authorization": f"Bearer {secret}"} if secret else {}
    return as_parsed(UPTIME_KUMA.parse(raw, headers, source or kuma_source(), secret, now))


# ==== generic: auth =====================================================================


def test_bearer_right_is_accepted_with_the_full_section4_shape():
    alerts, refusal, replay_key, _ = parse_gen(gen_element())
    assert refusal is None
    assert replay_key is None  # bearer is not a signature: no replay key (p3b.body.md)
    assert len(alerts) == 1
    a = alerts[0]
    assert isinstance(a, Alert)
    assert a.source == "gen"  # source["id"]
    assert a.name == "HighErrorRate"
    assert a.status == "firing"  # "down" is in firing_values
    assert a.fingerprint == "fp-1"
    assert a.service == "web"  # a declared id
    assert a.severity == ""  # severity not mapped: "" as alertmanager's adapter does
    assert a.starts_at == NOW  # no starts_at mapped or present: falls back to the passed now
    assert a.ends_at is None  # generic never has an end
    assert a.labels == {}  # generic always
    assert a.annotations == {"summary": "5xx above 5% for 5m"}
    assert a.id == f"gen:fp-1@{NOW:.3f}"  # record.make_id
    assert a.key == "gen:fp-1"


def test_bearer_wrong_token_is_refused_bad_signature():
    alerts, refusal, _, _ = parse_gen(gen_element(), headers={"Authorization": "Bearer nope"})
    assert refusal == "bad_signature"
    assert alerts == []


def test_bearer_missing_header_is_refused_bad_signature():
    alerts, refusal, _, _ = parse_gen(gen_element(), headers={})
    assert refusal == "bad_signature"
    assert alerts == []


def test_empty_secret_refuses_everything_with_bad_signature():
    # p3b.body.md: "Empty or missing secret refuses everything with bad_signature" - a valid
    # looking header changes nothing when no secret is configured.
    alerts, refusal, _, _ = parse_gen(gen_element(), secret="",
                                      headers={"Authorization": f"Bearer {GEN_SECRET}"})
    assert refusal == "bad_signature"
    assert alerts == []


def test_hmac_right_is_accepted_and_replay_key_is_the_signature_hex():
    body = gen_element()
    first = parse_hmac(body)
    second = parse_hmac(body)
    expected_key = sign(raw_of(body), "1000000")
    assert first[1] is None
    assert len(first[0]) == 1
    assert first[2] == expected_key  # p3b.body.md: replay_key = the signature hex
    assert second[2] == expected_key  # the same body twice: the same key


def test_hmac_over_the_body_alone_is_refused_bad_signature():
    # The known-bad the gate names: signing the body without the `<ts>.` prefix must not pass.
    raw = raw_of(gen_element())
    body_alone_sig = hmac.new(GEN_SECRET.encode(), raw, hashlib.sha256).hexdigest()
    alerts, refusal, replay_key, _ = parse_hmac(raw=raw, sig=body_alone_sig)
    assert refusal == "bad_signature"
    assert alerts == [] and replay_key is None


def test_hmac_signed_with_the_wrong_secret_is_refused_bad_signature():
    alerts, refusal, _, _ = parse_hmac(gen_element(),
                                       sig=sign(raw_of(gen_element()), "1000000", "other-secret"))
    assert refusal == "bad_signature"
    assert alerts == []


def test_a_missing_signature_header_is_refused_bad_signature():
    alerts, refusal, _, _ = parse_hmac(gen_element(), with_signature=False)
    assert refusal == "bad_signature"
    assert alerts == []


def test_a_signature_without_the_sha256_prefix_is_refused_bad_signature():
    # The header format is `sha256=<hex>`; a bare hex value does not match it.
    alerts, refusal, _, _ = parse_hmac(gen_element(),
                                       sig=sign(raw_of(gen_element()), "1000000"), prefix=False)
    assert refusal == "bad_signature"


def test_a_timestamp_past_the_skew_is_refused_stale_in_both_directions():
    alerts, refusal, _, _ = parse_hmac(gen_element(), ts="999699")  # now - 301
    assert refusal == "stale_timestamp"
    assert alerts == []
    alerts, refusal, _, _ = parse_hmac(gen_element(), ts="1000301")  # now + 301
    assert refusal == "stale_timestamp"
    assert alerts == []


def test_a_timestamp_at_exactly_the_skew_is_accepted():
    # `abs(now - ts) > max_skew_s` refuses: at exactly 300 there is nothing over.
    for ts in ("999700", "1000300"):
        alerts, refusal, _, _ = parse_hmac(gen_element(), ts=ts)
        assert refusal is None, ts
        assert len(alerts) == 1, ts


def test_a_custom_max_skew_s_is_honoured():
    src = gen_source(auth="hmac", max_skew_s=60)
    alerts, refusal, _, _ = parse_hmac(gen_element(), ts="1000061", source=src)
    assert refusal == "stale_timestamp"
    alerts, refusal, _, _ = parse_hmac(gen_element(), ts="1000059", source=src)
    assert refusal is None


def test_a_missing_timestamp_header_is_refused_stale_timestamp():
    # p3b.body.md: a missing timestamp refuses stale_timestamp (the signature cannot even be
    # formed without one), it is not a bad_signature case.
    alerts, refusal, _, _ = parse_hmac(gen_element(), with_timestamp=False)
    assert refusal == "stale_timestamp"
    assert alerts == []


def test_a_non_integer_timestamp_is_refused_stale_timestamp():
    alerts, refusal, _, _ = parse_hmac(gen_element(), ts="abc")
    assert refusal == "stale_timestamp"
    assert alerts == []


def test_header_names_match_in_any_case():
    raw = raw_of(gen_element())
    headers = {"x-clockbot-signature": f"sha256={sign(raw, '1000000')}",
               "x-clockbot-timestamp": "1000000"}  # lowercase header names
    alerts, refusal, _, _ = parse_gen(None, source=gen_source(auth="hmac"), raw=raw,
                                      headers=headers)
    assert refusal is None and len(alerts) == 1
    alerts, refusal, _, _ = parse_gen(gen_element(),
                                      headers={"AUTHORIZATION": f"Bearer {GEN_SECRET}"})
    assert refusal is None and len(alerts) == 1


# ==== generic: size and depth, in the stated order ======================================


def test_a_non_json_body_over_256kb_is_too_large_not_not_json():
    alerts, refusal, _, _ = parse_gen(raw=b"x" * (300 * 1024))
    assert refusal == "too_large"  # size before any parsing (p3b.body.md)
    assert alerts == []


def test_size_is_checked_before_auth():
    alerts, refusal, _, _ = parse_gen(raw=b"x" * (SIZE_CAP + 1),
                                      headers={"Authorization": "Bearer wrong"})
    assert refusal == "too_large"  # order: size, then auth (p3b.body.md)
    assert alerts == []


def test_a_body_at_exactly_the_cap_is_not_too_large():
    # "over 256 KB" is over, not at: this body falls through to the next stated check, not_json.
    alerts, refusal, _, _ = parse_gen(raw=b"x" * SIZE_CAP)
    assert refusal == "not_json"
    assert alerts == []


def test_auth_is_checked_before_json():
    alerts, refusal, _, _ = parse_gen(raw=b"{not json", headers={})
    assert refusal == "bad_signature"  # order: auth, then JSON (p3b.body.md)
    assert alerts == []


def test_json_nested_33_deep_is_refused_too_large():
    raw = ('{"a":' * 33 + "1" + "}" * 33).encode()
    assert json.loads(raw) is not None  # valid JSON: the refusal comes from depth, not not_json
    alerts, refusal, _, _ = parse_gen(raw=raw)
    assert refusal == "too_large"
    assert alerts == []


# ==== generic: roots, items and paths ===================================================


def test_a_list_root_gives_one_alert_per_element():
    body = [gen_element(fingerprint="r-1"), gen_element(fingerprint="r-2", status="up")]
    alerts, refusal, _, _ = parse_gen(body)
    assert refusal is None
    assert [a.fingerprint for a in alerts] == ["r-1", "r-2"]
    assert [a.status for a in alerts] == ["firing", "resolved"]


def test_the_items_path_reads_a_list_inside_an_object_root():
    src = gen_source(fields={"items": "events", "name": "name", "status": "status",
                             "fingerprint": "fingerprint"})
    body = {"events": [gen_element(fingerprint="e-1"), gen_element(fingerprint="e-2")],
            "cursor": "next-10"}  # sibling keys are ignored
    alerts, refusal, _, _ = parse_gen(body, source=src)
    assert refusal is None
    assert [a.fingerprint for a in alerts] == ["e-1", "e-2"]


def test_a_dotted_items_path_reaches_a_nested_list():
    src = gen_source(fields={"items": "payload.events", "name": "name", "status": "status",
                             "fingerprint": "fingerprint"})
    body = {"payload": {"events": [gen_element(fingerprint="n-1")], "page": 2}}
    alerts, refusal, _, _ = parse_gen(body, source=src)
    assert refusal is None
    assert [a.fingerprint for a in alerts] == ["n-1"]


def test_a_missing_items_value_is_refused_missing_field_items():
    src = gen_source(fields={"items": "events", "name": "name", "status": "status",
                             "fingerprint": "fingerprint"})
    alerts, refusal, _, _ = parse_gen({"other": 1}, source=src)
    assert refusal == "missing_field:items"
    assert alerts == []


def test_a_non_list_items_value_is_refused_missing_field_items():
    src = gen_source(fields={"items": "events", "name": "name", "status": "status",
                             "fingerprint": "fingerprint"})
    alerts, refusal, _, _ = parse_gen({"events": {"not": "a list"}}, source=src)
    assert refusal == "missing_field:items"
    assert alerts == []


def test_a_number_segment_indexes_into_a_list():
    # The path grammar is `a.b.0.c`: a number segment indexes a list.
    src = gen_source(fields={"name": "tags.0", "status": "status", "fingerprint": "fingerprint"})
    alerts, refusal, _, _ = parse_gen(gen_element(tags=["HighErrorRate", "prod"]), source=src)
    assert refusal is None
    assert alerts[0].name == "HighErrorRate"


# ==== generic: required fields and status values ========================================


def test_a_missing_name_in_one_element_refuses_the_whole_body():
    body = [gen_element(), gen_element(fingerprint="fp-2")]
    del body[1]["name"]
    alerts, refusal, _, _ = parse_gen(body)
    assert refusal == "missing_field:name"
    assert alerts == []


def test_a_missing_status_in_one_element_refuses_the_whole_body():
    body = [gen_element(), gen_element(fingerprint="fp-2")]
    del body[1]["status"]
    alerts, refusal, _, _ = parse_gen(body)
    assert refusal == "missing_field:status"
    assert alerts == []


def test_a_missing_fingerprint_in_one_element_refuses_the_whole_body():
    body = [gen_element(), gen_element(fingerprint="fp-2")]
    del body[1]["fingerprint"]
    alerts, refusal, _, _ = parse_gen(body)
    assert refusal == "missing_field:fingerprint"
    assert alerts == []


def test_a_null_required_value_counts_as_missing():
    alerts, refusal, _, _ = parse_gen(gen_element(fingerprint=None))
    assert refusal == "missing_field:fingerprint"
    assert alerts == []


def test_a_numeric_status_is_matched_as_its_json_text():
    # Uptime Kuma sends numbers; the conversion is to JSON text, so "0" matches firing_values.
    src = gen_source(firing_values=["0"], resolved_values=["1"])
    body = [gen_element(fingerprint="n-1", status=0), gen_element(fingerprint="n-2", status=1)]
    alerts, refusal, _, _ = parse_gen(body, source=src)
    assert refusal is None
    assert [a.status for a in alerts] == ["firing", "resolved"]


def test_a_boolean_status_is_matched_as_its_json_text():
    # JSON text is "true"/"false" - str(True) would give "True" and must fail this test.
    src = gen_source(firing_values=["true"], resolved_values=["false"])
    body = [gen_element(fingerprint="b-1", status=True), gen_element(fingerprint="b-2", status=False)]
    alerts, refusal, _, _ = parse_gen(body, source=src)
    assert refusal is None
    assert [a.status for a in alerts] == ["firing", "resolved"]


def test_a_status_in_neither_list_is_refused_unknown_status():
    alerts, refusal, _, _ = parse_gen(gen_element(status="weird"))
    assert refusal == "unknown_status:weird"
    assert alerts == []
    alerts, refusal, _, _ = parse_gen(gen_element(status=5))
    assert refusal == "unknown_status:5"
    assert alerts == []


def test_an_ignored_status_alone_is_accepted_with_no_alert_and_no_refusal():
    src = gen_source(ignored_values=["2"])
    alerts, refusal, _, _ = parse_gen(gen_element(status="2"), source=src)
    assert refusal is None
    assert alerts == []


def test_an_ignored_status_skips_its_element_in_a_list():
    # OPEN POINT (module docstring): "in ignored_values -> nothing" read per element.
    src = gen_source(ignored_values=["2"])
    body = [gen_element(fingerprint="ig-1", status="2"), gen_element(fingerprint="ok-1")]
    alerts, refusal, _, _ = parse_gen(body, source=src)
    assert refusal is None
    assert [a.fingerprint for a in alerts] == ["ok-1"]


# ==== generic: service, annotations, severity ===========================================


def test_service_declared_undeclared_and_missing():
    no_service = gen_element(fingerprint="s-3")
    del no_service["service"]  # the helper's default carries service "web"
    body = [gen_element(fingerprint="s-1", service="web"),
            gen_element(fingerprint="s-2", service="payments"),  # not a declared id
            no_service]  # no service value at all
    alerts, refusal, _, _ = parse_gen(body)
    assert refusal is None
    by_fp = {a.fingerprint: a for a in alerts}
    assert by_fp["s-1"].service == "web"
    assert by_fp["s-2"].service is None  # undeclared: page only
    assert by_fp["s-3"].service is None  # missing: page only


def test_summary_lands_in_annotations_and_labels_stay_empty():
    alerts, refusal, _, _ = parse_gen(gen_element(summary="web is down hard"))
    assert refusal is None
    assert alerts[0].annotations == {"summary": "web is down hard"}
    assert alerts[0].labels == {}
    src = gen_source(fields={"name": "name", "status": "status", "fingerprint": "fingerprint"})
    alerts, refusal, _, _ = parse_gen(gen_element(), source=src)
    assert refusal is None
    assert alerts[0].annotations == {}  # summary not mapped: empty annotations


def test_severity_is_the_mapped_value_as_text_or_empty():
    src = gen_source(fields={"name": "name", "status": "status", "fingerprint": "fingerprint",
                             "severity": "sev"})
    alerts, refusal, _, _ = parse_gen(gen_element(sev=2), source=src)
    assert refusal is None
    assert alerts[0].severity == "2"  # a non-string mapped value becomes JSON text
    alerts, refusal, _, _ = parse_gen(gen_element())
    assert alerts[0].severity == ""  # not mapped: ""


# ==== generic: times ====================================================================


def time_source() -> dict:
    return gen_source(fields={"name": "name", "status": "status", "fingerprint": "fingerprint",
                              "starts_at": "started"})


def test_an_iso_starts_at_is_read_as_unix_seconds():
    alerts, refusal, _, _ = parse_gen(gen_element(started=ISO_T), source=time_source())
    assert refusal is None
    assert alerts[0].starts_at == UTC_TS
    assert alerts[0].id == f"gen:fp-1@{UTC_TS:.3f}"  # the id follows the parsed time


def test_an_iso_starts_at_without_a_timezone_reads_as_utc():
    alerts, refusal, _, _ = parse_gen(gen_element(started="2026-11-28T10:00:00"),
                                      source=time_source())
    assert refusal is None
    assert alerts[0].starts_at == UTC_TS  # p3b.body.md: no timezone reads as UTC


def test_a_numeric_starts_at_is_unix_seconds():
    alerts, refusal, _, _ = parse_gen(gen_element(started=1_234_567), source=time_source())
    assert refusal is None
    assert alerts[0].starts_at == 1_234_567.0


def test_unreadable_null_and_missing_starts_at_all_fall_back_to_now():
    # p3b.body.md: "a missing or unreadable value falls back to now ... a sender's time format
    # must never block an alert". now is the passed value (1e6), not the real clock.
    body = [gen_element(fingerprint="t-1", started="not a time"),
            gen_element(fingerprint="t-2", started=None),
            gen_element(fingerprint="t-3")]  # started absent
    alerts, refusal, _, _ = parse_gen(body, source=time_source())
    assert refusal is None
    assert len(alerts) == 3
    assert all(a.starts_at == NOW for a in alerts)


# ==== generic: no clock reads ===========================================================


def test_no_adapter_reads_the_clock(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("a clock read: the interface passes `now` instead")

    monkeypatch.setattr(time, "time", boom)
    monkeypatch.setattr(time, "monotonic", boom)

    alerts, refusal, _, _ = parse_gen(gen_element())
    assert refusal is None and len(alerts) == 1
    alerts, refusal, _, _ = parse_hmac(gen_element())
    assert refusal is None and len(alerts) == 1
    alerts, refusal, _, reply = parse_kuma(kuma_body())
    assert refusal is None and alerts[0].status == "firing"
    alerts, refusal, _, reply = parse_kuma({"heartbeat": None, "monitor": None, "msg": "t"})
    assert refusal is None and alerts == [] and reply == {"ok": True, "test": True}


# ==== uptime_kuma =======================================================================


def test_a_down_heartbeat_gives_a_firing_alert_per_the_builtin_map():
    alerts, refusal, replay_key, _ = parse_kuma(kuma_body(status=0, msg="Monitor web Down"))
    assert refusal is None
    assert replay_key is None  # bearer only: no signature, no replay key
    assert len(alerts) == 1
    a = alerts[0]
    assert isinstance(a, Alert)
    assert a.source == "kuma"
    assert a.name == "web"  # monitor.name
    assert a.fingerprint == "7"  # monitor.id, a JSON number, as text
    assert a.status == "firing"  # heartbeat.status 0 is in firing_values ["0"]
    assert a.service == "web"  # monitor.name, a declared id
    assert a.severity == ""  # the built-in map maps no severity
    assert a.starts_at == UTC_TS  # heartbeat.time "2026-11-28T10:00:00.000Z"
    assert a.ends_at is None
    assert a.labels == {}
    assert a.annotations == {"summary": "Monitor web Down"}  # msg
    assert a.id == f"kuma:7@{UTC_TS:.3f}"
    assert a.key == "kuma:7"


def test_an_up_heartbeat_gives_a_resolved_alert():
    alerts, refusal, _, _ = parse_kuma(kuma_body(status=1, msg="Monitor web Up"))
    assert refusal is None
    assert len(alerts) == 1
    a = alerts[0]
    assert a.status == "resolved"  # heartbeat.status 1 is in resolved_values ["1"]
    assert a.name == "web"
    assert a.fingerprint == "7"
    assert a.service == "web"
    assert a.starts_at == UTC_TS


def test_pending_and_maintenance_are_accepted_with_no_alert():
    for status, word in ((2, "PENDING"), (3, "MAINTENANCE")):
        alerts, refusal, _, reply = parse_kuma(kuma_body(status=status))
        assert refusal is None, word
        assert alerts == [], word
        # reply is deliberately not asserted here: the facts state a reply only for the test
        # notification, and the contract's "answered 200" is the route's job, not parse's.


def test_the_test_notification_is_accepted_with_the_test_reply():
    # The test button posts the same body with heartbeat and monitor left null
    # (UPTIME-KUMA-FACTS, server/server.js testNotification).
    body = {"heartbeat": None, "monitor": None, "msg": "My Uptime Kuma Testing"}
    alerts, refusal, _, reply = parse_kuma(body)
    assert refusal is None
    assert alerts == []
    assert reply == {"ok": True, "test": True}


def test_a_wrong_bearer_is_refused_bad_signature():
    alerts, refusal, _, _ = parse_kuma(kuma_body(), headers={"Authorization": "Bearer nope"})
    assert refusal == "bad_signature"
    assert alerts == []


def test_an_empty_secret_refuses_everything_with_bad_signature():
    alerts, refusal, _, _ = parse_kuma(kuma_body(), secret="",
                                       headers={"Authorization": f"Bearer {KUMA_SECRET}"})
    assert refusal == "bad_signature"
    assert alerts == []


def test_an_undeclared_monitor_name_gives_service_none():
    alerts, refusal, _, _ = parse_kuma(kuma_body(monitor_name="legacy-job"))
    assert refusal is None
    assert alerts[0].name == "legacy-job"  # kept as the alert name
    assert alerts[0].service is None  # not a declared id: page only


def test_a_fields_override_changes_one_path_only():
    body = kuma_body()
    body["monitor"]["hostname"] = "backend"
    src = kuma_source(fields={"service": "monitor.hostname"}, services=["backend"])
    alerts, refusal, _, _ = parse_kuma(body, source=src)
    assert refusal is None
    a = alerts[0]
    assert a.service == "backend"  # the one overridden path
    assert a.name == "web"  # every other path still the built-in map
    assert a.fingerprint == "7"
    assert a.status == "firing"
    assert a.annotations == {"summary": body["msg"]}
