"""p3b unit tests: the generic JSON webhook adapter and the Uptime Kuma adapter.

The negative cases come first: every refusal and mapping rule is fed a known-bad input it must
catch. The three lane-gate plants are each caught by a test below and are shown red in the
lane's return note (patch into the product code, red, revert): a body-alone HMAC signature
(test_a_signature_over_the_body_alone_is_refused), an out-of-list status becoming firing
(test_unknown_status_is_refused_naming_the_text), an undeclared service kept
(test_the_service_counts_only_when_declared).
"""
from __future__ import annotations

import hmac
import json
from datetime import datetime, timezone

from clockbot.alerts.adapters import ADAPTERS

SECRET = "hook-secret"
NOW = 1_000_000.0  # far from the real clock: every answer must follow this `now`, not the wall
T0 = datetime(2026, 11, 28, 10, 0, 0, tzinfo=timezone.utc).timestamp()

FIELDS = {"name": "a.n", "status": "a.s", "fingerprint": "a.fp", "service": "a.svc",
          "starts_at": "a.at", "severity": "a.sev", "summary": "a.sum"}
GENERIC = {"id": "gen", "kind": "generic", "auth": "bearer", "fields": FIELDS,
           "firing_values": ["firing"], "resolved_values": ["resolved"],
           "ignored_values": ["pending"], "services": ["web", "db"]}
HMAC_SOURCE = {**GENERIC, "auth": "hmac"}
SIZE_CAP = 256 * 1024


def element(**over):
    e = {"a": {"n": "HighErrorRate", "s": "firing", "fp": "fp1", "svc": "web",
               "at": "2026-11-28T10:00:00Z", "sev": "critical", "sum": "too many errors"}}
    e["a"].update(over)
    return e


def drop(*keys):
    """A complete element with inner fields removed (the paths live under "a")."""
    e = element()
    for k in keys:
        e["a"].pop(k, None)
    return e


def body(payload) -> bytes:
    return json.dumps(payload).encode()


def parse(payload, source=GENERIC, secret=SECRET, headers=None, raw=None):
    if headers is None:
        headers = {"Authorization": f"Bearer {SECRET}"}
    if raw is None:
        raw = payload if isinstance(payload, bytes) else body(payload)
    return ADAPTERS["generic"].parse(raw, headers, source, secret, now=NOW)


def sign(raw: bytes, ts: str, secret=SECRET) -> dict:
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + raw, "sha256").hexdigest()
    return {"X-Clockbot-Timestamp": ts, "X-Clockbot-Signature": f"sha256={sig}"}


def parse_hmac(payload, ts=None, source=HMAC_SOURCE, secret=SECRET, headers=None):
    raw = body(payload)
    return ADAPTERS["generic"].parse(raw, headers or sign(raw, ts or str(int(NOW))),
                                     source, secret, now=NOW)


# ---- auth: bearer ------------------------------------------------------------------------

def test_a_wrong_bearer_is_refused():
    parsed = parse(element(), headers={"Authorization": "Bearer wrong"})
    assert parsed.alerts == [] and parsed.refusal == "bad_signature"


def test_a_missing_or_schemeless_authorization_header_is_refused():
    assert parse(element(), headers={}).refusal == "bad_signature"
    assert parse(element(), headers={"Authorization": SECRET}).refusal == "bad_signature"


def test_an_empty_secret_refuses_everything():
    assert parse(element(), secret="", headers={"Authorization": f"Bearer {SECRET}"}).refusal \
        == "bad_signature"
    raw = body(element())
    parsed = ADAPTERS["generic"].parse(raw, sign(raw, str(int(NOW))), HMAC_SOURCE, "", now=NOW)
    assert parsed.alerts == [] and parsed.refusal == "bad_signature"


def test_a_source_without_an_auth_setting_or_with_an_unknown_one_refuses_everything():
    bare = {k: v for k, v in GENERIC.items() if k != "auth"}
    assert parse(element(), source=bare).refusal == "bad_signature"  # never accepts unsigned
    assert parse(element(), source={**bare, "auth": "totp"}).refusal == "bad_signature"


def test_header_names_are_matched_case_insensitively():
    parsed = parse(element(), headers={"authorization": f"Bearer {SECRET}"})
    assert parsed.refusal is None and len(parsed.alerts) == 1
    raw = body(element())
    lower = {k.lower(): v for k, v in sign(raw, str(int(NOW))).items()}
    parsed = ADAPTERS["generic"].parse(raw, lower, HMAC_SOURCE, SECRET, now=NOW)
    assert parsed.refusal is None and parsed.replay_key is not None


# ---- auth: HMAC over <timestamp>.<raw body> ----------------------------------------------

def test_a_signature_over_timestamp_dot_body_is_accepted_and_sets_the_replay_key():
    parsed = parse_hmac(element())
    assert parsed.refusal is None and len(parsed.alerts) == 1 and parsed.reply is None
    expected = hmac.new(SECRET.encode(), f"{int(NOW)}.".encode() + body(element()),
                        "sha256").hexdigest()
    assert parsed.replay_key == expected  # the signature hex, for the caller's ReplayGuard


def test_a_signature_over_the_body_alone_is_refused():
    # lane-gate plant: a verifier that drops the <timestamp>. prefix accepts this signed body.
    raw = body(element())
    sig = hmac.new(SECRET.encode(), raw, "sha256").hexdigest()
    headers = {"X-Clockbot-Timestamp": str(int(NOW)), "X-Clockbot-Signature": f"sha256={sig}"}
    parsed = ADAPTERS["generic"].parse(raw, headers, HMAC_SOURCE, SECRET, now=NOW)
    assert parsed.alerts == [] and parsed.refusal == "bad_signature"


def test_a_stale_timestamp_is_refused_but_the_window_edge_is_fresh():
    assert parse_hmac(element(), ts=str(int(NOW) - 301)).refusal == "stale_timestamp"
    assert parse_hmac(element(), ts=str(int(NOW) + 301)).refusal == "stale_timestamp"
    assert parse_hmac(element(), ts=str(int(NOW) - 300)).refusal is None


def test_max_skew_s_comes_from_the_source():
    src = {**HMAC_SOURCE, "max_skew_s": 10}
    assert parse_hmac(element(), ts=str(int(NOW) - 11), source=src).refusal == "stale_timestamp"
    assert parse_hmac(element(), ts=str(int(NOW) - 10), source=src).refusal is None


def test_a_missing_or_non_integer_timestamp_is_refused_stale():
    parsed = parse_hmac(element(), headers={"X-Clockbot-Timestamp": str(int(NOW))})
    assert parsed.refusal == "bad_signature"  # timestamp present but no signature header
    for ts in ("", "abc", "1.5", "2026-11-28"):
        raw = body(element())
        sig = hmac.new(SECRET.encode(), f"{ts}.".encode() + raw, "sha256").hexdigest()
        headers = {"X-Clockbot-Timestamp": ts, "X-Clockbot-Signature": f"sha256={sig}"}
        parsed = ADAPTERS["generic"].parse(raw, headers, HMAC_SOURCE, SECRET, now=NOW)
        assert parsed.refusal == "stale_timestamp" and parsed.alerts == []
    raw = body(element())
    parsed = ADAPTERS["generic"].parse(raw, {}, HMAC_SOURCE, SECRET, now=NOW)
    assert parsed.refusal == "stale_timestamp"  # header absent entirely


def test_a_signature_from_another_secret_or_without_the_prefix_is_refused():
    raw = body(element())
    sig = hmac.new(b"other-secret", f"{int(NOW)}.".encode() + raw, "sha256").hexdigest()
    headers = {"X-Clockbot-Timestamp": str(int(NOW)), "X-Clockbot-Signature": f"sha256={sig}"}
    assert ADAPTERS["generic"].parse(raw, headers, HMAC_SOURCE, SECRET, now=NOW).refusal \
        == "bad_signature"
    bare = sign(raw, str(int(NOW)))["X-Clockbot-Signature"].removeprefix("sha256=")
    headers = {"X-Clockbot-Timestamp": str(int(NOW)), "X-Clockbot-Signature": bare}
    assert ADAPTERS["generic"].parse(raw, headers, HMAC_SOURCE, SECRET, now=NOW).refusal \
        == "bad_signature"  # the sha256= prefix is part of the format


# ---- size before auth, then JSON, then depth ----------------------------------------------

def test_an_oversize_body_is_refused_before_auth():
    # size runs first: over the cap is too_large even with no credentials at all.
    parsed = parse(None, headers={}, raw=b"x" * (SIZE_CAP + 1))
    assert parsed.refusal == "too_large" and parsed.alerts == []


def test_a_body_at_exactly_the_cap_falls_through_to_the_json_check():
    assert parse(None, raw=b"x" * SIZE_CAP).refusal == "not_json"  # the cap is "over", not "at"


def test_not_json_and_a_scalar_root_are_refused():
    assert parse(b"<html>busy</html>").refusal == "not_json"
    for scalar in (b"42", b"null", b"true", b'"a string"'):
        assert parse(scalar).refusal == "not_json"  # a root that is neither object nor list


def test_a_body_nested_deeper_than_32_is_refused_but_32_is_fine():
    # _depth counts values too, so 32 wraps put the innermost string at level 33: refused.
    deep = shallow = "1"
    for _ in range(32):
        deep = f'{{"a": {deep}}}'
    for _ in range(31):
        shallow = f'{{"a": {shallow}}}'
    assert parse(deep.encode()).refusal == "too_large"
    assert parse(shallow.encode()).refusal == "missing_field:name"  # past depth: fails on fields


# ---- the root shapes -----------------------------------------------------------------------

def test_a_list_root_gives_one_alert_per_element():
    parsed = parse([element(fp="fp1"), element(fp="fp2", s="resolved")])
    assert parsed.refusal is None and len(parsed.alerts) == 2
    assert parsed.alerts[1].status == "resolved"


def test_an_empty_list_root_is_accepted_with_no_alerts():
    parsed = parse([])
    assert parsed.refusal is None and parsed.alerts == []


def test_items_reads_the_list_at_its_path_or_refuses_by_name():
    src = {**GENERIC, "fields": {**FIELDS, "items": "events"}}
    parsed = parse({"events": [element(fp="fp1"), element(fp="fp2")]}, source=src)
    assert parsed.refusal is None and [a.fingerprint for a in parsed.alerts] == ["fp1", "fp2"]
    for bad in ({}, {"events": {"a": 1}}, {"events": "web"}, {"events": None}, {"events": 5}):
        assert parse(bad, source=src).refusal == "missing_field:items"


def test_with_items_the_paths_read_inside_each_element_not_at_the_root():
    src = {**GENERIC, "fields": {**FIELDS, "items": "alerts"}}
    payload = {"alerts": [element()],
               "a": {"n": "RootName", "s": "firing", "fp": "root"}}
    parsed = parse(payload, source=src)
    assert parsed.refusal is None and len(parsed.alerts) == 1
    assert parsed.alerts[0].name == "HighErrorRate"  # not the root's a.n


# ---- the field map -------------------------------------------------------------------------

def test_missing_or_null_required_fields_refuse_the_whole_body():
    assert parse(element(**{"n": None})).refusal == "missing_field:name"
    assert parse(drop("fp")).refusal == "missing_field:fingerprint"
    assert parse(element(s=None)).refusal == "missing_field:status"
    assert parse(element(fp="")).refusal == "missing_field:fingerprint"  # "" names nothing
    assert parse(element(n="")).refusal == "missing_field:name"


def test_one_bad_element_refuses_the_whole_list():
    parsed = parse([element(fp="fp1"), element(fp="fp2"), element(s="weird")])
    assert parsed.refusal == "unknown_status:weird" and parsed.alerts == []


def test_dotted_paths_follow_dicts_and_list_indexes():
    src = {**GENERIC, "fields": {"name": "payload.meta.0.display", "status": "payload.state",
                                 "fingerprint": "payload.meta.1.id"}}
    payload = {"payload": {"state": "firing", "meta": [{"display": "DiskFull"}, {"id": "fp9"}]}}
    parsed = parse(payload, source=src)
    assert parsed.refusal is None
    a = parsed.alerts[0]
    assert (a.name, a.fingerprint, a.status) == ("DiskFull", "fp9", "firing")
    assert a.id == f"gen:fp9@{NOW:.3f}"  # starts_at unmapped: now fallback, id from it


def test_a_mistyped_path_reads_as_missing_not_as_a_crash():
    src = {**GENERIC, "fields": {"name": 7, "status": "a.s", "fingerprint": "a.fp"}}
    assert parse(element(), source=src).refusal == "missing_field:name"  # a non-string path is a bad map


# ---- values, statuses, service -------------------------------------------------------------

def test_non_string_values_become_their_json_text():
    src = {**GENERIC, "firing_values": ["0"], "resolved_values": ["1"], "ignored_values": ["2"]}
    a = parse(element(s=0, n=7, sev=True, **{"sum": 1.5}), source=src).alerts[0]
    assert a.status == "firing" and a.name == "7"
    assert a.severity == "true" and a.annotations == {"summary": "1.5"}
    assert parse(element(s=1), source=src).alerts[0].status == "resolved"
    assert parse(element(s=2), source=src).alerts == []  # ignored: accepted, no alert


def test_unknown_status_is_refused_naming_the_text():
    # lane-gate plant: a fallback that maps out-of-list statuses to firing fails here.
    assert parse(element(s="paused")).refusal == "unknown_status:paused"
    assert parse(element(s=9)).refusal == "unknown_status:9"  # numbers refuse as their JSON text


def test_an_ignored_status_is_accepted_with_no_alert_and_keeps_the_replay_key():
    raw = body(element(s="pending"))
    parsed = ADAPTERS["generic"].parse(raw, sign(raw, str(int(NOW))), HMAC_SOURCE, SECRET,
                                       now=NOW)
    assert parsed.alerts == [] and parsed.refusal is None
    assert parsed.replay_key is not None  # the caller's ReplayGuard still tracks the body


def test_the_service_counts_only_when_declared():
    # lane-gate plant: keeping an undeclared service value fails on the None asserts.
    assert parse(element(svc="web")).alerts[0].service == "web"
    assert parse(element(svc="ghost")).alerts[0].service is None  # not declared: page only
    assert parse(drop("svc")).alerts[0].service is None  # missing: page only


# ---- severity, summary, times --------------------------------------------------------------

def test_severity_and_summary_map_to_text_or_stay_empty():
    a = parse(element()).alerts[0]
    assert a.severity == "critical" and a.annotations == {"summary": "too many errors"}
    bare = {k: FIELDS[k] for k in ("name", "status", "fingerprint")}
    b = parse(element(), source={**GENERIC, "fields": bare}).alerts[0]
    assert b.severity == "" and b.annotations == {}  # unmapped: empty, never a refusal
    assert parse(element(sev=None)).alerts[0].severity == ""  # null reads as missing
    assert parse(element(sum=None)).alerts[0].annotations == {}


def test_starts_at_reads_iso_numbers_and_falls_back_to_now():
    assert parse(element(at="2026-11-28T10:00:00Z")).alerts[0].starts_at == T0
    assert parse(element(at="2026-11-28T12:00:00+02:00")).alerts[0].starts_at == T0
    assert parse(element(at="2026-11-28T10:00:00")).alerts[0].starts_at == T0  # no tz: UTC
    assert parse(element(at=1750000000)).alerts[0].starts_at == 1750000000.0  # a number: seconds
    for bad in (None, "yesterday", "", {"x": 1}, True):
        assert parse(element(at=bad)).alerts[0].starts_at == NOW  # never blocks the alert


def test_the_id_is_make_id_over_the_parsed_start():
    a = parse(element(at="2026-11-28T10:00:00.250Z")).alerts[0]
    assert a.id == f"gen:fp1@{T0 + 0.25:.3f}"


def test_the_record_shape_is_the_section_4_one():
    a = parse(element()).alerts[0]
    assert a.source == "gen" and a.labels == {} and a.ends_at is None
    assert a.key == "gen:fp1"
    assert (a.name, a.status, a.fingerprint) == ("HighErrorRate", "firing", "fp1")


# ---- the Uptime Kuma adapter ---------------------------------------------------------------

KUMA = {"id": "kuma", "kind": "uptime_kuma", "secret_env": "KUMA_TOKEN",
        "services": ["web", "db"]}


def kuma_heartbeat(status=0, time="2026-11-28T10:00:00.250Z", name="web"):
    return {"heartbeat": {"status": status, "time": time},
            "monitor": {"id": 7, "name": name}, "msg": "Message: monitor down"}


def kuma(payload, secret=SECRET, headers=None, source=None):
    if headers is None:
        headers = {"Authorization": f"Bearer {SECRET}"}
    return ADAPTERS["uptime_kuma"].parse(body(payload), headers, source or KUMA, secret,
                                         now=NOW)


def test_a_down_heartbeat_is_a_firing_alert_with_kuma_s_fields():
    parsed = kuma(kuma_heartbeat(status=0))
    assert parsed.refusal is None and parsed.reply is None and parsed.replay_key is None
    a = parsed.alerts[0]
    assert a.status == "firing" and a.source == "kuma"
    assert a.name == "web" and a.fingerprint == "7"  # monitor.id is a number: its JSON text
    assert a.service == "web"  # the monitor is named after a declared service
    assert a.starts_at == T0 + 0.25
    assert a.annotations == {"summary": "Message: monitor down"}
    assert a.severity == "" and a.key == "kuma:7"  # Kuma carries no severity


def test_up_resolves_and_pending_maintenance_are_ignored():
    assert kuma(kuma_heartbeat(status=1)).alerts[0].status == "resolved"
    for status in (2, 3):
        parsed = kuma(kuma_heartbeat(status=status))
        assert parsed.alerts == [] and parsed.refusal is None


def test_an_unknown_kuma_status_is_refused_naming_the_text():
    parsed = kuma(kuma_heartbeat(status=5))
    assert parsed.alerts == [] and parsed.refusal == "unknown_status:5"


def test_the_test_button_is_accepted_with_the_test_reply():
    parsed = kuma({"heartbeat": None, "monitor": None, "msg": "Uptime Kuma Testing"})
    assert parsed.alerts == [] and parsed.refusal is None
    assert parsed.reply == {"ok": True, "test": True}


def test_a_body_without_the_kuma_keys_is_not_a_test_body():
    parsed = kuma({"msg": "not kuma"})
    assert parsed.alerts == [] and parsed.refusal == "missing_field:name"  # monitor.name: absent


def test_a_monitor_not_named_after_a_declared_service_is_page_only():
    a = kuma(kuma_heartbeat(name="my-site")).alerts[0]
    assert a.service is None and a.name == "my-site"


def test_an_unreadable_heartbeat_time_never_blocks_the_alert():
    for bad in ("17:5", {"n": 1}, None, True):
        assert kuma(kuma_heartbeat(time=bad)).alerts[0].starts_at == NOW
    assert kuma(kuma_heartbeat(time=1750000000)).alerts[0].starts_at == 1750000000.0


def test_a_space_format_time_without_a_zone_reads_as_utc():
    # whatever format Kuma's wire body carries, ISO-shaped strings parse (no zone: UTC) and
    # anything unreadable falls back to now, so the format can never drop the alert.
    a = kuma(kuma_heartbeat(time="2026-11-28 10:00:00.250")).alerts[0]
    assert a.starts_at == T0 + 0.25


def test_a_source_overrides_single_paths_of_the_built_in_map():
    src = {**KUMA, "fields": {"name": "msg"}}
    a = kuma(kuma_heartbeat(), source=src).alerts[0]
    assert a.name == "Message: monitor down"  # the overridden path
    assert a.fingerprint == "7" and a.status == "firing" and a.service == "web"  # the rest kept


def test_kuma_refuses_without_a_secret_and_refuses_non_json():
    parsed = kuma(kuma_heartbeat(), secret="", headers={"Authorization": f"Bearer {SECRET}"})
    assert parsed.alerts == [] and parsed.refusal == "bad_signature"
    headers = {"Authorization": f"Bearer {SECRET}"}
    parsed = ADAPTERS["uptime_kuma"].parse(b"<html>busy</html>", headers, KUMA, SECRET,
                                           now=NOW)
    assert parsed.refusal == "not_json" and parsed.reply is None
