"""p3c unit tests: the Grafana, Sentry and Checkly alert adapters.

The negative cases come first: every refusal and mapping rule is fed a known-bad input it
must catch. The three lane-gate plants are each caught by a test below and are shown red in
the lane's return note (patch into the product code, red, revert): a Grafana signature over
the body alone when a timestamp header is configured
(test_a_timestamp_header_signature_over_the_body_alone_is_refused), a Sentry signature over a
re-serialised body accepted against the raw bytes
(test_a_signature_over_a_re_serialised_body_is_refused), a Checkly ALERT_RECOVERY becoming
firing (test_a_recovery_is_resolved_never_firing).
"""
from __future__ import annotations

import hmac
import json
from datetime import datetime, timezone
from pathlib import Path

from clockbot.alerts.adapters import ADAPTERS, checkly
from clockbot.alerts.record import make_id

SECRET = "hook-secret"
NOW = 1_000_000.0  # far from the real clock: every answer must follow this `now`, not the wall
T0 = datetime(2026, 11, 28, 10, 0, 0, tzinfo=timezone.utc).timestamp()  # a real-era second
SIZE_CAP = 256 * 1024


def body(payload) -> bytes:
    return json.dumps(payload).encode()


# ---- the Grafana adapter -------------------------------------------------------------------

GRAFANA = {"id": "graf", "kind": "grafana", "auth": "signature", "services": ["web", "db"]}
GRAFANA_BEARER = {**GRAFANA, "auth": "bearer"}
GRAFANA_TS = {**GRAFANA, "timestamp_header": "X-Grafana-Sent-At"}


def entry(**over):
    e = {
        "status": "firing",
        "labels": {"alertname": "HighErrorRate", "service": "web", "severity": "critical"},
        "annotations": {"summary": "too many errors"},
        "fingerprint": "fp1",
        "startsAt": "2026-11-28T10:00:00Z",
        "endsAt": "0001-01-01T00:00:00Z",  # Grafana's unresolved default (Go zero time)
    }
    e.update(over)
    return e


def gbody(payload=None) -> bytes:
    return body(payload if payload is not None else {"alerts": [entry()]})


def gsign(raw: bytes, ts: str | None = None, secret=SECRET) -> str:
    msg = f"{ts}:".encode() + raw if ts is not None else raw
    return hmac.new(secret.encode(), msg, "sha256").hexdigest()


def gparse(raw=None, source=GRAFANA, secret=SECRET, headers=None, now=NOW):
    if raw is None:
        raw = gbody()
    if headers is None:
        headers = {"X-Grafana-Alerting-Signature": gsign(raw, secret=secret)}
    return ADAPTERS["grafana"].parse(raw, headers, source, secret, now=now)


def ts_headers(raw: bytes, ts, secret=SECRET):
    """Headers for a timestamp-signed send: the signature covers `<ts-as-sent>:<raw body>`."""
    ts_value = str(ts)
    return {"X-Grafana-Sent-At": ts_value,
            "X-Grafana-Alerting-Signature": gsign(raw, ts_value, secret)}


def test_a_timestamp_header_signature_over_the_body_alone_is_refused():
    # lane-gate plant: a verifier that ignores the timestamp header and checks the body alone
    # accepts this send. With `timestamp_header` set the signed string is `<ts>:<body>`.
    raw = gbody()
    headers = {"X-Grafana-Sent-At": str(int(NOW)),
               "X-Grafana-Alerting-Signature": gsign(raw, secret=SECRET)}
    parsed = gparse(raw, source=GRAFANA_TS, headers=headers)
    assert parsed.alerts == [] and parsed.refusal == "bad_signature"


def test_a_body_only_signature_is_accepted_without_a_timestamp_header():
    raw = gbody()
    sig = gsign(raw, secret=SECRET)
    parsed = gparse(raw)
    assert parsed.refusal is None and len(parsed.alerts) == 1 and parsed.reply is None
    assert parsed.replay_key == sig  # the signature hex, for the caller's ReplayGuard
    assert parsed.alerts[0].key == "graf:fp1"


def test_a_timestamp_header_signature_over_timestamp_colon_body_is_accepted():
    raw = gbody()
    parsed = gparse(raw, source=GRAFANA_TS, headers=ts_headers(raw, int(NOW)))
    assert parsed.refusal is None and len(parsed.alerts) == 1
    assert parsed.replay_key == gsign(raw, str(int(NOW)), SECRET)


def test_a_stale_or_unreadable_timestamp_header_is_refused_stale():
    raw = gbody()
    for ts in (int(NOW) - 301, int(NOW) + 301):
        parsed = gparse(raw, source=GRAFANA_TS, headers=ts_headers(raw, ts))
        assert parsed.refusal == "stale_timestamp" and parsed.alerts == []
    assert gparse(raw, source=GRAFANA_TS, headers=ts_headers(raw, int(NOW) - 300)).refusal \
        is None  # the window edge is fresh
    for header in ({**ts_headers(raw, int(NOW)), "X-Grafana-Sent-At": "abc"},
                   {**ts_headers(raw, int(NOW)), "X-Grafana-Sent-At": ""},
                   {"X-Grafana-Alerting-Signature": gsign(raw, str(int(NOW)))}):  # header absent
        parsed = gparse(raw, source=GRAFANA_TS, headers=header)
        assert parsed.refusal == "stale_timestamp", header


def test_grafana_max_skew_s_comes_from_the_source():
    raw = gbody()
    src = {**GRAFANA_TS, "max_skew_s": 10}
    assert gparse(raw, source=src, headers=ts_headers(raw, int(NOW) - 11)).refusal \
        == "stale_timestamp"
    assert gparse(raw, source=src, headers=ts_headers(raw, int(NOW) - 10)).refusal is None


def test_a_wrong_grafana_signature_or_another_secret_is_refused():
    raw = gbody()
    assert gparse(raw, headers={"X-Grafana-Alerting-Signature": "ab" * 32}).refusal \
        == "bad_signature"
    other = hmac.new(b"other-secret", raw, "sha256").hexdigest()
    assert gparse(raw, headers={"X-Grafana-Alerting-Signature": other}).refusal \
        == "bad_signature"
    assert gparse(raw, headers={"X-Grafana-Alerting-Signature": gsign(raw, secret=SECRET)},
                  secret="").refusal == "bad_signature"  # an empty secret refuses everything


def test_a_custom_signature_header_name_is_honored():
    raw = gbody()
    src = {**GRAFANA, "signature_header": "X-Custom-Sig"}
    assert gparse(raw, source=src, headers={"X-Custom-Sig": gsign(raw)}).refusal is None
    assert gparse(raw, source=src).refusal == "bad_signature"  # the default header no longer counts


def test_the_default_auth_is_signature_and_an_unknown_auth_refuses():
    raw = gbody()
    bare = {k: v for k, v in GRAFANA.items() if k != "auth"}
    assert gparse(raw, source=bare).refusal is None  # signature is the kind's own auth
    assert gparse(raw, source={**bare, "auth": "totp"}).refusal == "bad_signature"


def test_bearer_auth_is_the_alertmanager_check_with_no_replay_key():
    raw = gbody()
    parsed = gparse(raw, source=GRAFANA_BEARER,
                    headers={"Authorization": f"Bearer {SECRET}"})
    assert parsed.refusal is None and len(parsed.alerts) == 1 and parsed.replay_key is None
    assert gparse(raw, source=GRAFANA_BEARER,
                  headers={"X-Grafana-Alerting-Signature": gsign(raw)}).refusal \
        == "bad_signature"  # a signature is not a bearer: the auth setting decides
    assert gparse(raw, source=GRAFANA_BEARER,
                  headers={"Authorization": f"Bearer {SECRET}"}, secret="").refusal \
        == "bad_signature"


def test_grafana_header_names_are_matched_case_insensitively():
    raw = gbody()
    parsed = gparse(raw, headers={"x-grafana-alerting-signature": gsign(raw)})
    assert parsed.refusal is None and len(parsed.alerts) == 1


def test_an_oversize_grafana_body_is_refused_before_auth():
    parsed = gparse(b"x" * (SIZE_CAP + 1), headers={})
    assert parsed.refusal == "too_large" and parsed.alerts == []


def test_the_alertmanager_body_rules_apply_whole():
    # delegation is the point: every body rule the alertmanager kind enforces, grafana does too
    raw = b"<html>busy</html>"
    assert gparse(raw).refusal == "not_json"
    assert gparse(b"[1, 2]").refusal == "not_json"
    assert gparse(gbody({"no_alerts": True})).refusal == "missing_field:alerts"
    assert gparse(gbody({"alerts": [entry(status="weird")]})).refusal == "unknown_status:weird"
    assert gparse(gbody({"alerts": [entry(fingerprint="")]})).refusal \
        == "missing_field:fingerprint"
    assert gparse(gbody({"alerts": [{"status": "firing", "labels": {}, "fingerprint": "fp"}]})) \
        .refusal == "missing_field:alertname"
    deep = "1"
    for _ in range(33):
        deep = f'{{"a": {deep}}}'
    assert gparse(deep.encode()).refusal == "too_large"


def test_the_zero_time_ends_at_reads_as_none_and_a_real_one_parses():
    assert gparse().alerts[0].ends_at is None
    a = gparse(gbody({"alerts": [entry(endsAt="2026-11-28T11:00:00Z")]})).alerts[0]
    assert a.ends_at == T0 + 3600 and a.starts_at == T0
    assert a.id == make_id("graf", "fp1", T0)


def test_the_service_label_matches_alertmanager_rules():
    assert gparse().alerts[0].service == "web"  # labels.service, declared
    assert gparse(gbody({"alerts": [entry(labels={"alertname": "A", "service": "ghost"})]})) \
        .alerts[0].service is None  # not a declared service id: page only
    src = {**GRAFANA, "service_label": "team"}
    a = gparse(gbody({"alerts": [entry(labels={"alertname": "A", "team": "db"})]}),
               source=src).alerts[0]
    assert a.service == "db" and a.name == "A"


# ---- the Sentry adapter ----------------------------------------------------------------------

SENTRY = {"id": "sentry", "kind": "sentry", "services": ["web", "db"]}


def event_body(**over):
    b = {
        "action": "triggered",
        "actor": {"id": "sentry", "name": "Sentry", "type": "application"},
        "data": {
            "event": {
                "event_id": "e4874d664c3540c1a32eab185f12c5ab",
                "issue_id": 1117540176,
                "level": "error",
                "title": "ReferenceError: heck is not defined",
                "tags": [["environment", "prod"], ["service", "web"], ["level", "error"]],
            },
            "triggered_rule": "Very Important Alert!",
        },
        "installation": {"uuid": "a8e5d37a-696c-4c54-adb5-b3f28d64c7de"},
    }
    for path, value in over.items():
        b[path] = value
    return b


def metric_body(**over):
    b = {
        "action": "critical",
        "actor": {"id": "sentry", "name": "Sentry", "type": "application"},
        "data": {
            "description_title": "Too many errors",
            "description_text": "1000 events in the last 10 minutes",
            "metric_alert": {
                "alert_rule": {"id": "7", "name": "Too many errors", "projects": ["bar", "web"]},
                "id": "4",
            },
        },
        "installation": {"uuid": "a8e5d37a-696c-4c54-adb5-b3f28d64c7de"},
    }
    for path, value in over.items():
        b[path] = value
    return b


def ssign(raw: bytes, secret=SECRET) -> str:
    return hmac.new(secret.encode(), raw, "sha256").hexdigest()


def sparse(payload=None, raw=None, source=SENTRY, secret=SECRET, headers=None,
           resource="event_alert"):
    if raw is None:
        raw = body(payload)
    if headers is None:
        headers = {"Sentry-Hook-Signature": ssign(raw, secret=secret)}
        if resource is not None:
            headers["Sentry-Hook-Resource"] = resource
    return ADAPTERS["sentry"].parse(raw, headers, source, secret, now=NOW)


def test_a_signature_over_a_re_serialised_body_is_refused():
    # lane-gate plant: Sentry signs the exact raw bytes ("compute the digest over the raw body
    # as received"). A verifier that re-serialises the JSON before hashing accepts a body the
    # wire never carried.
    raw = body(event_body())
    re_ser = json.dumps(json.loads(raw), indent=2).encode()  # same data, different spacing
    headers = {"Sentry-Hook-Signature": ssign(re_ser), "Sentry-Hook-Resource": "event_alert"}
    parsed = ADAPTERS["sentry"].parse(raw, headers, SENTRY, SECRET, now=NOW)
    assert parsed.alerts == [] and parsed.refusal == "bad_signature"


def test_an_event_alert_maps_the_documented_fields():
    parsed = sparse(event_body())
    assert parsed.refusal is None and parsed.reply is None
    assert len(parsed.alerts) == 1 and parsed.replay_key is not None
    a = parsed.alerts[0]
    assert a.status == "firing" and a.source == "sentry"
    assert a.name == "Very Important Alert!"  # data.triggered_rule
    assert a.fingerprint == "issue:1117540176" and a.key == "sentry:issue:1117540176"
    assert a.severity == "error"  # data.event.level
    assert a.service == "web"  # the event tag named "service", declared
    assert a.annotations == {"summary": "ReferenceError: heck is not defined"}  # event.title
    assert a.starts_at == NOW and a.ends_at is None  # the payload carries no timestamp
    assert a.id == make_id("sentry", "issue:1117540176", NOW) and a.labels == {}


def test_a_missing_resource_header_is_refused_by_name():
    parsed = sparse(event_body(), headers={"Sentry-Hook-Signature": ssign(body(event_body()))})
    assert parsed.alerts == [] and parsed.refusal == "missing_field:Sentry-Hook-Resource"


def test_a_missing_event_field_refuses_naming_the_leaf():
    assert sparse(event_body(data={"triggered_rule": "Rule"})).refusal \
        == "missing_field:issue_id"  # no data.event at all: issue_id is the first lack
    assert sparse(event_body(**{"data": {"event": {"issue_id": 1}}})).refusal \
        == "missing_field:triggered_rule"
    assert sparse(event_body(data={"event": {"issue_id": 1117540176},
                                   "triggered_rule": ""})).refusal \
        == "missing_field:triggered_rule"  # "" names nothing


def test_the_service_tag_counts_only_when_declared():
    assert sparse(event_body()).alerts[0].service == "web"
    ghost = event_body(data={"event": {"issue_id": 1, "tags": [["service", "ghost"]]},
                             "triggered_rule": "Rule"})
    assert sparse(ghost).alerts[0].service is None  # not a declared service id: page only
    no_tags = event_body(data={"event": {"issue_id": 1}, "triggered_rule": "Rule"})
    assert sparse(no_tags).alerts[0].service is None
    src = {**SENTRY, "service_label": "environment"}
    a = sparse(event_body(), source=src).alerts[0]
    assert a.service is None  # "prod" is not a declared service id
    assert sparse(event_body(), source={**src, "services": ["prod"]}).alerts[0].service == "prod"


def test_any_other_resource_is_accepted_with_no_alert_and_the_ignored_reply():
    raw = body({"ok": True})
    for resource in ("installation", "issue", "error", "comment", "seer", "preprod_artifact",
                     "banana"):  # the doc list is not a whitelist: any other resource is ignored
        parsed = sparse(raw=raw, resource=resource)
        assert parsed.alerts == [] and parsed.refusal is None, resource
        assert parsed.reply == {"ignored": resource} and parsed.replay_key is not None


def test_metric_alert_actions_map_to_status_and_severity():
    for action, status, severity in (("critical", "firing", "critical"),
                                     ("warning", "firing", "warning"),
                                     ("resolved", "resolved", "")):
        a = sparse(metric_body(action=action), resource="metric_alert").alerts[0]
        assert (a.status, a.severity) == (status, severity), action
    for action, refusal in (("fatal", "unknown_status:fatal"), ("", "unknown_status:")):
        parsed = sparse(metric_body(action=action), resource="metric_alert")
        assert parsed.alerts == [] and parsed.refusal == refusal, action
    parsed = sparse(metric_body(**{"action": None}), resource="metric_alert")
    assert parsed.refusal == "unknown_status:"  # null reads as absent


def test_a_metric_alert_maps_the_documented_fields():
    parsed = sparse(metric_body(), resource="metric_alert")
    a = parsed.alerts[0]
    assert parsed.refusal is None and parsed.replay_key is not None and parsed.reply is None
    assert a.status == "firing" and a.severity == "critical"
    assert a.name == "Too many errors"  # alert_rule.name
    assert a.fingerprint == "metric:7" and a.key == "sentry:metric:7"
    assert a.service is None  # the first project ("bar") is not declared: page only, never a later one
    web_first = metric_body(data={"description_title": "t",
                                  "metric_alert": {"alert_rule": {"id": "7", "name": "n",
                                                                  "projects": ["web", "bar"]}}})
    assert sparse(web_first, resource="metric_alert").alerts[0].service == "web"
    assert a.annotations == {"summary": "Too many errors"}  # data.description_title
    assert a.starts_at == NOW and a.ends_at is None


def test_a_metric_alert_service_skips_undeclared_projects():
    only_bar = metric_body(data={"description_title": "t",
                                 "metric_alert": {"alert_rule": {"id": "7",
                                                                 "name": "n",
                                                                 "projects": ["bar"]}}})
    assert sparse(only_bar, resource="metric_alert").alerts[0].service is None
    no_projects = metric_body(data={"description_title": "t",
                                    "metric_alert": {"alert_rule": {"id": "7", "name": "n"}}})
    assert sparse(no_projects, resource="metric_alert").alerts[0].service is None


def test_a_missing_metric_field_refuses_naming_the_leaf():
    no_name = metric_body(data={"metric_alert": {"alert_rule": {"id": "7"}}})
    assert sparse(no_name, resource="metric_alert").refusal == "missing_field:name"
    no_id = metric_body(data={"metric_alert": {"alert_rule": {"name": "n"}}})
    assert sparse(no_id, resource="metric_alert").refusal == "missing_field:id"


def test_a_wrong_sentry_signature_or_empty_secret_is_refused():
    raw = body(event_body())
    headers = {"Sentry-Hook-Signature": ssign(raw), "Sentry-Hook-Resource": "event_alert"}
    assert sparse(raw=raw, headers=headers, secret="").refusal == "bad_signature"
    assert sparse(raw=raw, headers={"Sentry-Hook-Resource": "event_alert"}).refusal \
        == "bad_signature"  # signature header absent
    other = {"Sentry-Hook-Signature": ssign(raw, "other-secret"),
             "Sentry-Hook-Resource": "event_alert"}
    assert sparse(raw=raw, headers=other).refusal == "bad_signature"


def test_an_oversize_sentry_body_is_refused_before_auth():
    parsed = sparse(raw=b"x" * (SIZE_CAP + 1), headers={})
    assert parsed.refusal == "too_large" and parsed.alerts == []


def test_not_json_a_scalar_root_and_a_deep_body_are_refused():
    for raw in (b"<html>busy</html>", b"42", b"[1, 2]"):
        parsed = sparse(raw=raw)
        assert parsed.refusal == "not_json", raw
    deep = "1"
    for _ in range(33):
        deep = f'{{"a": {deep}}}'
    assert sparse(raw=deep.encode()).refusal == "too_large"


def test_sentry_header_names_are_matched_case_insensitively():
    raw = body(event_body())
    headers = {"sentry-hook-signature": ssign(raw), "SENTRY-HOOK-RESOURCE": "event_alert"}
    parsed = ADAPTERS["sentry"].parse(raw, headers, SENTRY, SECRET, now=NOW)
    assert parsed.refusal is None and len(parsed.alerts) == 1


# ---- the Checkly adapter ----------------------------------------------------------------------

CHECKLY = {"id": "checkly", "kind": "checkly", "services": ["web", "db"]}
CHECKLY_NOW = T0  # a real-era second: its ms form (~1.8e12) sits above the 10^11 threshold


def checkly_payload(**over):
    b = {"check_id": "chk-7", "check_name": "web", "alert_type": "ALERT_FAILURE",
         "started_at": "2026-11-28T10:00:00Z", "title": "web is down", "group": "web"}
    b.update(over)
    return b


def csign(raw: bytes, secret=SECRET) -> str:
    return hmac.new(secret.encode(), raw, "sha256").hexdigest()


def cparse(payload=None, source=CHECKLY, secret=SECRET, headers=None, ts=None,
           now=CHECKLY_NOW):
    raw = body(payload if payload is not None else checkly_payload())
    if headers is None:
        headers = {"x-checkly-signature": csign(raw, secret=secret)}
        if ts is not None:
            headers["x-checkly-timestamp"] = ts
    return ADAPTERS["checkly"].parse(raw, headers, source, secret, now=now)


def test_a_recovery_is_resolved_never_firing():
    # lane-gate plant: a fallback that maps statuses the resolved list to firing fails here.
    # A failure and its recovery share CHECK_ID, so a recovery read as firing would keep the
    # incident open forever.
    a = cparse(checkly_payload(alert_type="ALERT_RECOVERY")).alerts[0]
    assert a.status == "resolved" and a.severity == ""
    assert cparse(checkly_payload(alert_type="ALERT_DEGRADED_RECOVERY")).alerts[0].status \
        == "resolved"


def test_a_failure_maps_the_template_fields():
    parsed = cparse()
    assert parsed.refusal is None and parsed.reply is None
    assert len(parsed.alerts) == 1 and parsed.replay_key == csign(body(checkly_payload()))
    a = parsed.alerts[0]
    assert a.status == "firing" and a.source == "checkly"
    assert a.name == "web" and a.fingerprint == "chk-7" and a.key == "checkly:chk-7"
    assert a.service == "web"  # the group, declared
    assert a.annotations == {"summary": "web is down"}
    assert a.starts_at == T0 and a.id == make_id("checkly", "chk-7", T0) and a.labels == {}


def test_the_other_documented_failure_types_are_firing():
    for alert_type in ("ALERT_DEGRADED", "ALERT_SSL"):
        a = cparse(checkly_payload(alert_type=alert_type)).alerts[0]
        assert a.status == "firing", alert_type


def test_an_unknown_alert_type_is_refused_naming_the_text():
    parsed = cparse(checkly_payload(alert_type="ALERT_CERTIFICATE_EXPIRY"))
    assert parsed.alerts == [] and parsed.refusal == "unknown_status:ALERT_CERTIFICATE_EXPIRY"


def test_the_signature_covers_the_body_only():
    raw = body(checkly_payload())
    for foreign in (f"{int(CHECKLY_NOW)}:".encode() + raw,  # grafana's timestamp:body form
                    f"{int(CHECKLY_NOW)}.".encode() + raw,  # generic's timestamp.body form
                    raw[:-1], raw + b" "):  # and near-miss bodies
        headers = {"x-checkly-signature": hmac.new(SECRET.encode(), foreign, "sha256")
                   .hexdigest()}
        parsed = ADAPTERS["checkly"].parse(raw, headers, CHECKLY, SECRET, now=CHECKLY_NOW)
        assert parsed.refusal == "bad_signature", foreign
    assert cparse(headers={"x-checkly-timestamp": str(int(CHECKLY_NOW))}).refusal \
        == "bad_signature"  # signature header absent
    assert cparse(secret="").refusal == "bad_signature"  # an empty secret refuses everything


def test_the_timestamp_reads_seconds_milliseconds_and_iso():
    assert cparse(ts=str(int(CHECKLY_NOW))).refusal is None  # unix seconds
    assert cparse(ts=str(int(CHECKLY_NOW) * 1000)).refusal is None  # unix milliseconds
    assert cparse(ts="2026-11-28T10:00:00Z").refusal is None  # ISO 8601
    assert cparse(ts="2026-11-28T12:00:00+02:00").refusal is None


def test_a_readable_timestamp_outside_the_window_is_refused_stale():
    assert cparse(ts=str(int(CHECKLY_NOW) - 901)).refusal == "stale_timestamp"
    assert cparse(ts=str(int(CHECKLY_NOW) + 901)).refusal == "stale_timestamp"
    assert cparse(ts=str(int(CHECKLY_NOW) - 900)).refusal is None  # the edge is fresh


def test_checkly_max_skew_s_comes_from_the_source():
    src = {**CHECKLY, "max_skew_s": 60}
    assert cparse(ts=str(int(CHECKLY_NOW) - 61), source=src).refusal == "stale_timestamp"
    assert cparse(ts=str(int(CHECKLY_NOW) - 60), source=src).refusal is None


def test_an_unreadable_or_missing_timestamp_skips_the_time_check():
    # Checkly's docs do not state the format, so an unreadable header checks nothing: the
    # signature is the auth, and a refusal here would drop a real alert. A date-only ISO
    # string ("2026-11-28") is readable, so the window applies to it.
    for ts in ("yesterday", "1.5"):
        assert cparse(ts=ts).refusal is None, ts
    assert cparse(ts="2026-11-28").refusal == "stale_timestamp"  # midnight UTC, far from now
    assert cparse().refusal is None  # header absent entirely


def test_the_group_counts_only_when_declared():
    assert cparse(checkly_payload(group="ghost")).alerts[0].service is None
    assert cparse(checkly_payload(group="")).alerts[0].service is None  # no group: page only
    assert cparse(checkly_payload(group="db")).alerts[0].service == "db"


def test_a_source_overrides_single_paths_of_the_built_in_map():
    src = {**CHECKLY, "fields": {"name": "title", "service": "check_name"}}
    a = cparse(source=src).alerts[0]
    assert a.name == "web is down"  # the overridden path
    assert a.fingerprint == "chk-7" and a.status == "firing"  # the rest kept
    assert a.service == "web"  # now read from check_name, still a declared service


def test_the_started_at_fallback_never_blocks_the_alert():
    for bad in ("17:5", "", None, {"x": 1}):
        assert cparse(checkly_payload(started_at=bad)).alerts[0].starts_at == CHECKLY_NOW
    assert cparse(checkly_payload(started_at=1750000000)).alerts[0].starts_at == 1750000000.0


def test_an_unsigned_or_oversize_or_non_json_body_is_refused():
    assert cparse(headers={}).refusal == "bad_signature"  # no signature header at all
    raw = b"x" * (SIZE_CAP + 1)
    parsed = ADAPTERS["checkly"].parse(raw, {"x-checkly-signature": csign(raw)}, CHECKLY,
                                       SECRET, now=CHECKLY_NOW)
    assert parsed.refusal == "too_large" and parsed.alerts == []  # size runs before auth
    html = b"<html>busy</html>"
    parsed = ADAPTERS["checkly"].parse(html, {"x-checkly-signature": csign(html)}, CHECKLY,
                                       SECRET, now=CHECKLY_NOW)
    assert parsed.refusal == "not_json"


def test_an_ignored_status_from_the_source_is_accepted_with_no_alert():
    src = {**CHECKLY, "ignored_values": ["ALERT_MAINTENANCE"]}
    parsed = cparse(checkly_payload(alert_type="ALERT_MAINTENANCE"), source=src)
    assert parsed.alerts == [] and parsed.refusal is None


def test_checkly_header_names_are_matched_case_insensitively():
    raw = body(checkly_payload())
    headers = {"X-Checkly-Signature": csign(raw), "X-Checkly-Timestamp": str(int(CHECKLY_NOW))}
    parsed = ADAPTERS["checkly"].parse(raw, headers, CHECKLY, SECRET, now=CHECKLY_NOW)
    assert parsed.refusal is None and len(parsed.alerts) == 1


# ---- the payload template our docs give ------------------------------------------------------

TEMPLATE = Path(__file__).resolve().parents[2] / "docs" / "alerts" / "checkly-template.json"


def test_the_template_file_matches_the_built_in_map():
    text = TEMPLATE.read_text(encoding="utf-8")
    template = json.loads(text)
    assert list(template) == ["check_id", "check_name", "alert_type", "started_at", "title",
                              "group"]  # the documented order, pretty-printed
    assert text == json.dumps(template, indent=2) + "\n"
    assert set(template) == set(checkly.FIELDS.values())  # the map reads only template keys
    assert template == {"check_id": "{{CHECK_ID}}", "check_name": "{{CHECK_NAME}}",
                        "alert_type": "{{ALERT_TYPE}}", "started_at": "{{STARTED_AT}}",
                        "title": "{{ALERT_TITLE}}", "group": "{{GROUP_NAME}}"}
