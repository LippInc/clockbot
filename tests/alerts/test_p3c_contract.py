"""Contract tests for the Grafana, Sentry and Checkly adapters (part 3 packet c), written blind.

Every assertion comes from the contract (anyapp-contract.md sections 4 and 10, with the 12:26
Amendments) and the build lane's spec (p3c.body.md, with its FACTS block), plus the vendor
quotes in p3-docs.md sections 1-3. The adapters under test (clockbot/alerts/adapters/grafana.py,
sentry.py, checkly.py) are built in another lane and were not read: they do not exist in this
worktree, so the first run of this file fails at collection. docs/alerts/checkly-template.json
is likewise the build lane's file and is asserted to exist here.

Sample bodies are real-shaped, built from the payload examples quoted in p3-docs.md: Grafana's
webhook-notifier body shape, Sentry's issue-alert and metric-alert payloads, and Checkly's
template keys as the build spec fixes them (Checkly's docs give no default body).

All `now` values are far from the real clock (the real epoch is about 1.79e9 in 2026; Grafana
and Sentry use 1e6, Checkly uses 2e9 — 2e9*1000 is the first millisecond value above the 1e11
threshold the contract names). A module that secretly reads the clock fails: every window the
tests accept lies around the passed `now`, and one-step-outside values must refuse.

Contract points left open are flagged inline and in the return note:
- Sentry `starts_at`: no time source is stated for Sentry alerts; its type is asserted, not its
  value. `ends_at` is None (Sentry sends no end).
- Sentry `labels` content is unstated (only tags->service and title->summary are): not asserted.
- Grafana's check order (auth vs size vs JSON) is not stated for these kinds (p3b.body.md stated
  one for generic), so every refusal test here carries a valid signature: the assertion holds
  under any order.
- Grafana `auth` has no stated default; every grafana source here sets it explicitly.
- The exactly-at-the-edge timestamp is accepted for Grafana (300 s) and Checkly (900 s): the
  contract's Checkly wording is "more than max_skew_s away", and the merged generic adapter
  accepts exactly-at; Grafana is asserted on that same window semantics.
- A metric_alert with empty `projects` ("the first of projects when it is a declared service
  id" — an empty list has no first element) is read as service=None; not tested.
- `reply` for Grafana, and for Sentry event_alert/metric_alert, is unstated: asserted nowhere.
  Replies are asserted only where a fact states one (Sentry's ignored resources).
- event_alert `action` values other than "triggered" are contract-ruled-out input (the docs
  say it "will always be triggered") and are not tested.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import time
from datetime import datetime, timezone
from pathlib import Path

from clockbot.alerts.adapters import ADAPTERS
from clockbot.alerts.record import Alert

GRAF = ADAPTERS["grafana"]
SENTRY = ADAPTERS["sentry"]
CHECKLY = ADAPTERS["checkly"]

GRAF_SECRET = "grafana-signing-secret"
SENTRY_SECRET = "sentry-client-secret"
CHECKLY_SECRET = "checkly-webhook-secret"

NOW = 1_000_000.0  # Grafana and Sentry parses; results must follow it, not the real clock
NOW_CK = 2_000_000_000.0  # Checkly parses; *1000 = 2e12 ms, above the 1e11 ms threshold
SIZE_CAP = 256 * 1024  # contract: raw body over 256 KB is too_large
ISO_T = "2026-11-28T10:00:00Z"
UTC_TS = datetime(2026, 11, 28, 10, 0, 0, tzinfo=timezone.utc).timestamp()
ISO_T_END = "2026-11-28T10:05:00Z"
UTC_TS_END = datetime(2026, 11, 28, 10, 5, 0, tzinfo=timezone.utc).timestamp()
ZERO_TIME = "0001-01-01T00:00:00Z"  # Grafana's endsAt when not resolved (FACTS)
INSTALL_UUID = "a8e5d37a-696c-4c54-adb5-b3f28d64c7de"  # from the Sentry docs payloads


# ---- fixtures and helpers ------------------------------------------------------------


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


def hex_sig(message: bytes, secret: str) -> str:
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def iso_of(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ==== grafana: fixtures ----------------------------------------------------------------


def grafana_source(**over) -> dict:
    """An alerts.sources[] entry as contract section 10 lists it for grafana."""
    src = {"id": "graf", "kind": "grafana", "secret_env": "GRAF_TOKEN",
           "auth": "signature", "services": ["web", "db"]}
    src.update(over)
    return src


def grafana_alert(fingerprint, *, status="firing", alertname="WebDown", service="web",
                  severity="critical", summary=None, starts_at=ISO_T, ends_at=ZERO_TIME):
    """One entry of the body's alerts[]: the fields the Grafana docs list per alert."""
    return {
        "status": status,
        "labels": {"alertname": alertname, "service": service, "severity": severity,
                   "grafana_folder": "app"},
        "annotations": {"summary": summary or f"{alertname} is {status}"},
        "startsAt": starts_at,
        "endsAt": ends_at,
        "values": {"B": 42},
        "generatorURL": "https://grafana.example/alerting/1/view",
        "fingerprint": fingerprint,
    }


def grafana_body(alerts, *, state="alerting"):
    """The webhook body's top-level keys as the Grafana docs list them."""
    return {
        "receiver": "clockbot",
        "status": "firing" if any(a["status"] == "firing" for a in alerts) else "resolved",
        "orgId": 1,
        "alerts": alerts,
        "groupLabels": {"alertname": "WebDown"},
        "commonLabels": {"team": "core"},
        "commonAnnotations": {},
        "externalURL": "https://grafana.example/",
        "version": "1",
        "groupKey": "alertname-1",
        "truncatedAlerts": 0,
        "state": state,
        "title": "[FIRING] WebDown",
        "message": "Grafana alerting webhook",
    }


def graf_sign(raw: bytes, *, ts=None, secret=GRAF_SECRET) -> str:
    """The correct signature per p3c.body.md/FACTS: HMAC-SHA256 hex of the raw body, or of
    `<timestamp>:<raw body>` when the source sets a timestamp_header."""
    message = raw if ts is None else f"{ts}:".encode() + raw
    return hex_sig(message, secret)


def parse_graf(body=None, *, source=None, secret=GRAF_SECRET, now=NOW, headers=None, raw=None):
    """parse() through the grafana adapter. Default headers: the signature (over the body, or
    over `<ts>:<body>` when the source sets timestamp_header) in the source's signature header."""
    raw = raw_of(body) if raw is None else raw
    src = source if source is not None else grafana_source()
    if headers is None:
        name = src.get("signature_header") or "X-Grafana-Alerting-Signature"
        ts = str(int(now)) if src.get("timestamp_header") else None
        headers = {name: graf_sign(raw, ts=ts, secret=secret)}
        if ts is not None:
            headers[src["timestamp_header"]] = ts
    return as_parsed(GRAF.parse(raw, headers, src, secret, now))


# ==== grafana: the body parses ==========================================================


def test_a_real_firing_body_with_two_alerts_gives_two_alerts_with_the_right_fields():
    body = grafana_body([
        grafana_alert("g-1"),
        grafana_alert("g-2", alertname="DBDown", service="db", severity="warning"),
    ])
    alerts, refusal, replay_key, _ = parse_graf(body)
    assert refusal is None
    assert replay_key == graf_sign(raw_of(body))  # replay_key = the signature hex
    assert len(alerts) == 2
    first, second = alerts
    for a in alerts:
        assert isinstance(a, Alert)
    assert first.source == "graf"  # source["id"]
    assert first.name == "WebDown"  # labels.alertname, Alertmanager shape
    assert first.status == "firing"
    assert first.severity == "critical"  # labels.severity
    assert first.fingerprint == "g-1"
    assert first.service == "web"  # the "service" label, a declared id
    assert first.starts_at == UTC_TS  # startsAt "2026-11-28T10:00:00Z"
    assert first.ends_at is None  # endsAt 0001-01-01T00:00:00Z = Grafana's "not resolved"
    assert first.labels == {"alertname": "WebDown", "service": "web", "severity": "critical",
                            "grafana_folder": "app"}
    assert first.annotations == {"summary": "WebDown is firing"}
    assert first.id == f"graf:g-1@{UTC_TS:.3f}"  # record.make_id
    assert first.key == "graf:g-1"
    assert second.name == "DBDown"
    assert second.severity == "warning"
    assert second.service == "db"
    assert second.fingerprint == "g-2"


def test_a_resolved_alert_gives_status_resolved_and_a_parsed_end():
    body = grafana_body([grafana_alert("g-9", status="resolved", ends_at=ISO_T_END)],
                        state="ok")
    alerts, refusal, _, _ = parse_graf(body)
    assert refusal is None
    assert len(alerts) == 1
    a = alerts[0]
    assert a.status == "resolved"
    assert a.ends_at == UTC_TS_END  # a real endsAt parses to unix seconds
    assert a.starts_at == UTC_TS


# ==== grafana: signature auth ===========================================================


def test_a_wrong_signature_is_refused_bad_signature():
    raw = raw_of(grafana_body([grafana_alert("g-1")]))
    wrong = graf_sign(raw_of(grafana_body([grafana_alert("g-other")])))  # a different body's sig
    alerts, refusal, replay_key, _ = parse_graf(raw=raw,
                                                headers={"X-Grafana-Alerting-Signature": wrong})
    assert refusal == "bad_signature"
    assert alerts == [] and replay_key is None


def test_a_missing_signature_header_is_refused_bad_signature():
    alerts, refusal, _, _ = parse_graf(grafana_body([grafana_alert("g-1")]), headers={})
    assert refusal == "bad_signature"
    assert alerts == []


def test_with_a_timestamp_header_the_signature_covers_ts_colon_body():
    src = grafana_source(timestamp_header="X-Grafana-Alerting-Timestamp")
    raw = raw_of(grafana_body([grafana_alert("g-1")]))
    ts = str(int(NOW))
    alerts, refusal, replay_key, _ = parse_graf(
        raw=raw, source=src,
        headers={"X-Grafana-Alerting-Signature": graf_sign(raw, ts=ts),
                 "X-Grafana-Alerting-Timestamp": ts})
    assert refusal is None
    assert len(alerts) == 1
    assert replay_key == graf_sign(raw, ts=ts)  # replay_key = the signature hex


def test_known_bad_with_a_timestamp_header_a_body_alone_signature_is_refused():
    # The gate's known-bad: with a timestamp_header set, Grafana signs `<ts>:<body>`; a
    # signature computed over the body alone must not verify.
    src = grafana_source(timestamp_header="X-Grafana-Alerting-Timestamp")
    raw = raw_of(grafana_body([grafana_alert("g-1")]))
    alerts, refusal, replay_key, _ = parse_graf(
        raw=raw, source=src,
        headers={"X-Grafana-Alerting-Signature": graf_sign(raw),  # body alone: wrong string
                 "X-Grafana-Alerting-Timestamp": str(int(NOW))})
    assert refusal == "bad_signature"
    assert alerts == [] and replay_key is None


def test_with_a_timestamp_header_a_timestamp_outside_the_window_is_stale():
    src = grafana_source(timestamp_header="X-Grafana-Alerting-Timestamp")
    raw = raw_of(grafana_body([grafana_alert("g-1")]))
    for ts, why in (("999699", "301 s in the past"), ("1000301", "301 s in the future")):
        sig = graf_sign(raw, ts=ts)
        alerts, refusal, _, _ = parse_graf(
            raw=raw, source=src,
            headers={"X-Grafana-Alerting-Signature": sig, "X-Grafana-Alerting-Timestamp": ts})
        assert refusal == "stale_timestamp", (ts, why)
        assert alerts == []


def test_with_a_timestamp_header_at_exactly_the_skew_is_accepted_and_missing_is_stale():
    src = grafana_source(timestamp_header="X-Grafana-Alerting-Timestamp")
    raw = raw_of(grafana_body([grafana_alert("g-1")]))
    for ts in ("999700", "1000300"):  # exactly 300 s away: inside the default window
        sig = graf_sign(raw, ts=ts)
        alerts, refusal, _, _ = parse_graf(
            raw=raw, source=src,
            headers={"X-Grafana-Alerting-Signature": sig, "X-Grafana-Alerting-Timestamp": ts})
        assert refusal is None, ts
        assert len(alerts) == 1, ts
    sig = graf_sign(raw, ts=str(int(NOW)))
    alerts, refusal, _, _ = parse_graf(
        raw=raw, source=src,
        headers={"X-Grafana-Alerting-Signature": sig})  # the timestamp header is missing
    assert refusal == "stale_timestamp"
    assert alerts == []


def test_a_custom_max_skew_s_tightens_the_grafana_window():
    src = grafana_source(timestamp_header="X-Grafana-Alerting-Timestamp", max_skew_s=60)
    raw = raw_of(grafana_body([grafana_alert("g-1")]))
    for ts, want in (("1000061", "stale_timestamp"), ("1000059", None)):
        sig = graf_sign(raw, ts=ts)
        alerts, refusal, _, _ = parse_graf(
            raw=raw, source=src,
            headers={"X-Grafana-Alerting-Signature": sig, "X-Grafana-Alerting-Timestamp": ts})
        assert refusal == want, (ts, want)


def test_a_custom_signature_header_is_honoured():
    src = grafana_source(signature_header="X-My-Alert-Sig")
    raw = raw_of(grafana_body([grafana_alert("g-1")]))
    sig = graf_sign(raw)
    alerts, refusal, _, _ = parse_graf(raw=raw, source=src,
                                       headers={"X-My-Alert-Sig": sig})
    assert refusal is None and len(alerts) == 1
    # the default header name is not read once the source names its own:
    alerts, refusal, _, _ = parse_graf(raw=raw, source=src,
                                       headers={"X-Grafana-Alerting-Signature": sig})
    assert refusal == "bad_signature"
    assert alerts == []


# ==== grafana: bearer auth ==============================================================


def test_bearer_right_is_accepted_and_wrong_is_refused():
    body = grafana_body([grafana_alert("g-1")])
    alerts, refusal, replay_key, _ = parse_graf(
        body, source=grafana_source(auth="bearer"),
        headers={"Authorization": f"Bearer {GRAF_SECRET}"})
    assert refusal is None
    assert len(alerts) == 1
    assert replay_key is None  # bearer is not a signature: no replay key
    alerts, refusal, _, _ = parse_graf(body, source=grafana_source(auth="bearer"),
                                       headers={"Authorization": "Bearer nope"})
    assert refusal == "bad_signature"
    assert alerts == []


def test_grafana_empty_secret_refuses_everything():
    body = grafana_body([grafana_alert("g-1")])
    alerts, refusal, _, _ = parse_graf(body, secret="")  # a valid signature changes nothing
    assert refusal == "bad_signature"
    assert alerts == []
    alerts, refusal, _, _ = parse_graf(body, source=grafana_source(auth="bearer"), secret="",
                                       headers={"Authorization": f"Bearer {GRAF_SECRET}"})
    assert refusal == "bad_signature"
    assert alerts == []


# ==== grafana: service label ============================================================


def test_grafana_service_declared_undeclared_missing_and_a_custom_label():
    body = grafana_body([
        grafana_alert("s-1", service="web"),        # declared
        grafana_alert("s-2", service="payments"),   # not a declared id
        grafana_alert("s-3", service=""),           # "" is a value, just not a declared id
        grafana_alert("s-4"),                       # no service label at all
    ])
    del body["alerts"][3]["labels"]["service"]
    alerts, refusal, _, _ = parse_graf(body)
    assert refusal is None
    by_fp = {a.fingerprint: a for a in alerts}
    assert by_fp["s-1"].service == "web"
    assert by_fp["s-2"].service is None  # undeclared: page only
    assert by_fp["s-4"].service is None  # missing: page only

    src = grafana_source(service_label="app")
    body = grafana_body([grafana_alert("s-5", service="db")])
    body["alerts"][0]["labels"]["app"] = "web"  # the label named by service_label wins
    alerts, refusal, _, _ = parse_graf(body, source=src)
    assert refusal is None
    assert alerts[0].service == "web"


# ==== grafana: size, JSON, depth ========================================================


def test_grafana_an_oversized_signed_body_is_too_large():
    pad = " " * (SIZE_CAP + 1 - 20)
    raw = ('{"alerts": [], "pad": "' + pad + '"}').encode()
    assert len(raw) > SIZE_CAP
    alerts, refusal, _, _ = parse_graf(raw=raw)
    assert refusal == "too_large"
    assert alerts == []


def test_grafana_a_signed_non_json_body_is_not_json():
    alerts, refusal, _, _ = parse_graf(raw=b"{not json")
    assert refusal == "not_json"
    assert alerts == []


def test_grafana_json_nested_33_deep_is_refused_too_large():
    raw = ('{"a":' * 33 + "1" + "}" * 33).encode()
    assert json.loads(raw) is not None  # valid JSON: the refusal comes from depth, not not_json
    alerts, refusal, _, _ = parse_graf(raw=raw)
    assert refusal == "too_large"
    assert alerts == []


# ==== sentry: fixtures ------------------------------------------------------------------


def sentry_source(**over) -> dict:
    src = {"id": "sentry", "kind": "sentry", "secret_env": "SENTRY_CLIENT_SECRET",
           "services": ["web", "bar"]}
    src.update(over)
    return src


def sentry_headers(raw: bytes, *, resource="event_alert", sig=None, secret=SENTRY_SECRET) -> dict:
    headers = {"Sentry-Hook-Signature": sig if sig is not None else hex_sig(raw, secret)}
    if resource is not None:
        headers["Sentry-Hook-Resource"] = resource
    return headers


def parse_sen(body=None, *, source=None, secret=SENTRY_SECRET, now=NOW, headers=None, raw=None,
              resource="event_alert"):
    raw = raw_of(body) if raw is None else raw
    src = source if source is not None else sentry_source()
    if headers is None:
        headers = sentry_headers(raw, resource=resource, secret=secret)
    return as_parsed(SENTRY.parse(raw, headers, src, secret, now))


def event_alert_body(*, issue_id="1117540176", level="error",
                     title="ReferenceError: heck is not defined",
                     rule="Very Important Alert!", tags=None):
    """Sentry's issue-alert payload shape, from the docs example in p3-docs.md section 1."""
    if tags is None:
        tags = [["browser", "Chrome 75.0.3770"], ["level", "error"], ["service", "web"]]
    return {
        "action": "triggered",
        "actor": {"id": "sentry", "name": "Sentry", "type": "application"},
        "data": {
            "event": {
                "event_id": "e4874d664c3540c1a32eab185f12c5ab",
                "issue_id": issue_id,
                "level": level,
                "tags": tags,
                "title": title,
            },
            "triggered_rule": rule,
            "issue_alert": {"title": rule,
                            "settings": [{"name": "channel", "value": "#general"}]},
        },
        "installation": {"uuid": INSTALL_UUID},
    }


def metric_alert_body(*, action="critical", rule_id="7", rule_name="Too many errors",
                      projects=None, description_title=None):
    """Sentry's metric-alert payload shape, from the docs example in p3-docs.md section 1."""
    if projects is None:
        projects = ["bar"]
    if description_title is None:
        description_title = f"{'Resolved: ' if action == 'resolved' else ''}{rule_name}"
    return {
        "action": action,
        "actor": {"id": "sentry", "name": "Sentry", "type": "application"},
        "data": {
            "description_text": "1000 events in the last 10 minutes\nFilter: level:error",
            "description_title": description_title,
            "metric_alert": {
                "alert_rule": {
                    "aggregate": "count()", "dataset": "events", "id": rule_id,
                    "name": rule_name, "projects": projects, "query": "level:error",
                    "time_window": 10,
                },
                "id": "4", "identifier": "1", "projects": projects,
                "status": 2, "title": "Sacred Marmot",
            },
            "web_url": "https://sentry.io/organizations/baz/alerts/1/",
        },
        "installation": {"uuid": INSTALL_UUID},
    }


# ==== sentry: event_alert ===============================================================


def test_an_event_alert_gives_one_firing_alert_with_the_documented_fields():
    body = event_alert_body()
    alerts, refusal, replay_key, _ = parse_sen(body)
    assert refusal is None
    assert replay_key == hex_sig(raw_of(body), SENTRY_SECRET)  # replay_key = the signature hex
    assert len(alerts) == 1
    a = alerts[0]
    assert isinstance(a, Alert)
    assert a.source == "sentry"
    assert a.status == "firing"  # Sentry never resolves an event alert itself
    assert a.name == "Very Important Alert!"  # data.triggered_rule
    assert a.fingerprint == "issue:1117540176"  # "issue:" + data.event.issue_id
    assert a.severity == "error"  # data.event.level
    assert a.service == "web"  # the event tag named "service", a declared id
    assert a.annotations == {"summary": "ReferenceError: heck is not defined"}  # event title
    assert a.ends_at is None  # Sentry sends no end
    assert isinstance(a.starts_at, float)  # OPEN POINT: the exact value is unstated
    assert a.key == "sentry:issue:1117540176"


def test_an_event_alert_without_issue_id_is_refused_missing_field():
    alerts, refusal, _, _ = parse_sen(event_alert_body(issue_id=None))
    assert refusal == "missing_field:issue_id"
    assert alerts == []


def test_an_event_alerts_service_comes_from_the_named_tag():
    no_tag = event_alert_body(tags=[["level", "error"], ["user", "ip:1.2.3.4"]])
    alerts, refusal, _, _ = parse_sen(no_tag)
    assert refusal is None and alerts[0].service is None  # no service tag: page only

    undeclared = event_alert_body(tags=[["service", "payments"]])
    alerts, refusal, _, _ = parse_sen(undeclared)
    assert refusal is None
    assert alerts[0].service is None  # not a declared id: page only

    src = sentry_source(service_label="team")
    tagged = event_alert_body(tags=[["service", "payments"], ["team", "web"]])
    alerts, refusal, _, _ = parse_sen(tagged, source=src)
    assert refusal is None
    assert alerts[0].service == "web"  # the tag named by service_label wins


# ==== sentry: metric_alert ==============================================================


def test_a_metric_alert_critical_and_warning_fire_with_that_severity():
    for action in ("critical", "warning"):
        alerts, refusal, _, _ = parse_sen(metric_alert_body(action=action), resource="metric_alert")
        assert refusal is None, action
        assert len(alerts) == 1, action
        a = alerts[0]
        assert a.status == "firing", action
        assert a.severity == action, action  # the action IS the severity
        assert a.name == "Too many errors"  # data.metric_alert.alert_rule.name
        assert a.fingerprint == "metric:7"  # "metric:" + alert_rule.id
        assert a.service == "bar"  # the first project, a declared id
        assert a.annotations == {"summary": "Too many errors"}  # data.description_title
        assert a.key == "sentry:metric:7"


def test_a_metric_alert_resolved_resolves():
    alerts, refusal, _, _ = parse_sen(metric_alert_body(action="resolved"), resource="metric_alert")
    assert refusal is None
    assert len(alerts) == 1
    a = alerts[0]
    assert a.status == "resolved"
    assert a.severity == ""  # a resolved action names no severity
    assert a.fingerprint == "metric:7"


def test_a_metric_alerts_trigger_and_resolve_share_a_fingerprint():
    firing, refusal, _, _ = parse_sen(metric_alert_body(action="critical"), resource="metric_alert")
    resolved, refusal2, _, _ = parse_sen(metric_alert_body(action="resolved"), resource="metric_alert")
    assert refusal is None and refusal2 is None
    assert firing[0].fingerprint == resolved[0].fingerprint == "metric:7"
    assert firing[0].key == resolved[0].key


def test_a_metric_alert_with_an_unknown_action_is_refused_unknown_status():
    # "triggered" is a real Sentry action value — for event_alert, not metric_alert.
    alerts, refusal, _, _ = parse_sen(metric_alert_body(action="triggered"), resource="metric_alert")
    assert refusal == "unknown_status:triggered"
    assert alerts == []


def test_a_metric_alerts_service_is_the_first_declared_project():
    alerts, refusal, _, _ = parse_sen(metric_alert_body(projects=["nope", "bar"]), resource="metric_alert")
    assert refusal is None
    assert alerts[0].service is None  # the first project is not declared: page only


# ==== sentry: resources, signature ======================================================


def test_installation_and_issue_resources_are_accepted_with_the_ignored_reply():
    for resource in ("installation", "issue", "comment"):  # comment: any other listed resource
        raw = raw_of({"installation": {"uuid": INSTALL_UUID}})
        alerts, refusal, replay_key, reply = parse_sen(
            raw=raw, headers=sentry_headers(raw, resource=resource))
        assert refusal is None, resource
        assert alerts == [], resource
        assert reply == {"ignored": resource}, resource
        assert replay_key == hex_sig(raw, SENTRY_SECRET), resource


def test_the_signature_is_checked_even_for_ignored_resources():
    raw = raw_of({"installation": {"uuid": INSTALL_UUID}})
    wrong = hex_sig(raw, "another-secret")
    alerts, refusal, replay_key, reply = parse_sen(raw=raw,
                                                   headers=sentry_headers(raw, resource="installation", sig=wrong))
    assert refusal == "bad_signature"
    assert alerts == [] and reply is None and replay_key is None


def test_a_missing_resource_header_is_refused_naming_the_header():
    raw = raw_of(event_alert_body())
    alerts, refusal, _, _ = parse_sen(raw=raw,
                                      headers=sentry_headers(raw, resource=None))
    assert refusal == "missing_field:Sentry-Hook-Resource"
    assert alerts == []


def test_known_bad_a_signature_over_reserialised_json_is_refused_against_the_raw_bytes():
    # The gate's known-bad: Sentry signs the exact raw bytes. A signature computed over
    # re-serialised JSON (different spacing) must not verify against the raw body.
    raw = json.dumps(event_alert_body(), indent=2).encode()
    re_serialised = json.dumps(json.loads(raw))  # different spacing, same JSON
    assert raw != re_serialised and json.loads(raw) == json.loads(re_serialised)  # sanity
    alerts, refusal, replay_key, _ = parse_sen(raw=raw, headers=sentry_headers(re_serialised.encode()))
    assert refusal == "bad_signature"
    assert alerts == [] and replay_key is None


def test_a_sentry_body_signed_with_the_wrong_secret_is_refused():
    raw = raw_of(event_alert_body())
    alerts, refusal, _, _ = parse_sen(raw=raw, headers=sentry_headers(raw, secret="other-secret"))
    assert refusal == "bad_signature"
    assert alerts == []


def test_a_missing_sentry_signature_header_is_refused():
    alerts, refusal, _, _ = parse_sen(event_alert_body(), headers={"Sentry-Hook-Resource": "event_alert"})
    assert refusal == "bad_signature"
    assert alerts == []


def test_sentry_empty_secret_refuses_everything():
    raw = raw_of(event_alert_body())
    alerts, refusal, _, _ = parse_sen(raw=raw, secret="",
                                      headers=sentry_headers(raw, secret=SENTRY_SECRET))
    assert refusal == "bad_signature"
    assert alerts == []


def test_the_same_sentry_body_twice_gives_the_same_replay_key():
    body = event_alert_body()
    first_key = parse_sen(body)[2]
    second_key = parse_sen(body)[2]  # a retry: same body, same signature
    assert first_key is not None
    assert first_key == second_key


# ==== sentry: size, JSON, depth =========================================================


def test_sentry_an_oversized_signed_body_is_too_large():
    raw = json.dumps({"pad": "x" * (SIZE_CAP + 1)}).encode()
    assert len(raw) > SIZE_CAP
    alerts, refusal, _, _ = parse_sen(raw=raw, headers=sentry_headers(raw, resource="installation"))
    assert refusal == "too_large"
    assert alerts == []


def test_sentry_a_signed_non_json_body_is_not_json():
    alerts, refusal, _, _ = parse_sen(raw=b"{not json", headers=sentry_headers(b"{not json"))
    assert refusal == "not_json"
    assert alerts == []


def test_sentry_json_nested_33_deep_is_refused_too_large():
    raw = ('{"a":' * 33 + "1" + "}" * 33).encode()
    assert json.loads(raw) is not None
    alerts, refusal, _, _ = parse_sen(raw=raw, headers=sentry_headers(raw, resource="installation"))
    assert refusal == "too_large"
    assert alerts == []


# ==== checkly: fixtures -----------------------------------------------------------------


def checkly_source(**over) -> dict:
    src = {"id": "checkly", "kind": "checkly", "secret_env": "CHECKLY_SECRET",
           "services": ["web", "api"]}
    src.update(over)
    return src


def checkly_body(*, check_id="chk-1", check_name="GET /healthz", alert_type="ALERT_FAILURE",
                 started_at=ISO_T, title="Check failed: status code 500", group="web"):
    """The body our template (docs/alerts/checkly-template.json) renders, per p3c.body.md."""
    return {"check_id": check_id, "check_name": check_name, "alert_type": alert_type,
            "started_at": started_at, "title": title, "group": group}


def parse_ck(body=None, *, source=None, secret=CHECKLY_SECRET, now=NOW_CK, ts=None,
             sig=None, headers=None, raw=None, with_timestamp=True, with_signature=True):
    """parse() through the checkly adapter. Defaults: signature over the raw body, timestamp
    header = int(now) in unix seconds. The signature never covers the timestamp (FACTS)."""
    raw = raw_of(body) if raw is None else raw
    src = source if source is not None else checkly_source()
    if headers is None:
        headers = {}
        if with_signature:
            headers["x-checkly-signature"] = sig if sig is not None else hex_sig(raw, secret)
        if with_timestamp:
            headers["x-checkly-timestamp"] = str(int(now)) if ts is None else ts
    return as_parsed(CHECKLY.parse(raw, headers, src, secret, now))


# ==== checkly: the five alert types =====================================================


def test_the_documented_alert_types_map_to_firing_and_resolved():
    cases = [("ALERT_FAILURE", "firing"), ("ALERT_DEGRADED", "firing"), ("ALERT_SSL", "firing"),
             ("ALERT_RECOVERY", "resolved"), ("ALERT_DEGRADED_RECOVERY", "resolved")]
    for alert_type, want in cases:
        alerts, refusal, _, _ = parse_ck(checkly_body(alert_type=alert_type))
        assert refusal is None, alert_type
        assert len(alerts) == 1, alert_type
        a = alerts[0]
        assert a.status == want, (alert_type, want)
        assert a.source == "checkly"
        assert a.name == "GET /healthz"  # check_name
        assert a.fingerprint == "chk-1"  # check_id
        assert a.service == "web"  # group, a declared id
        assert a.severity == ""  # the built-in map maps no severity
        assert a.starts_at == UTC_TS  # started_at, ISO, via the generic machinery
        assert a.ends_at is None
        assert a.annotations == {"summary": "Check failed: status code 500"}  # title
        assert a.id == f"checkly:chk-1@{UTC_TS:.3f}"
        assert a.key == "checkly:chk-1"


def test_a_failure_and_the_recovery_that_follows_it_share_a_fingerprint():
    # FACTS: "A failure and the recovery that follow it share CHECK_ID."
    failure, refusal, _, _ = parse_ck(checkly_body(alert_type="ALERT_FAILURE"))
    recovery, refusal2, _, _ = parse_ck(checkly_body(alert_type="ALERT_RECOVERY"))
    assert refusal is None and refusal2 is None
    assert failure[0].fingerprint == recovery[0].fingerprint == "chk-1"
    assert failure[0].key == recovery[0].key == "checkly:chk-1"


def test_an_unknown_alert_type_is_refused_unknown_status():
    alerts, refusal, _, _ = parse_ck(checkly_body(alert_type="ALERT_FLAP"))
    assert refusal == "unknown_status:ALERT_FLAP"
    assert alerts == []


def test_checkly_group_declared_undeclared_and_missing():
    alerts, refusal, _, _ = parse_ck(checkly_body(check_id="c-1", group="api"))
    assert refusal is None and alerts[0].service == "api"
    alerts, refusal, _, _ = parse_ck(checkly_body(check_id="c-2", group="payments"))
    assert refusal is None and alerts[0].service is None  # not a declared id: page only
    alerts, refusal, _, _ = parse_ck(checkly_body(check_id="c-3", group=""))
    assert refusal is None and alerts[0].service is None  # "" is a value, just not a declared id


# ==== checkly: signature ================================================================


def test_known_bad_a_signature_over_timestamp_dot_body_is_refused():
    # The gate's known-bad: Checkly signs the raw body ONLY (the timestamp is not signed).
    # A generic-style `<timestamp>.<body>` signature must not verify.
    raw = raw_of(checkly_body())
    ts = str(int(NOW_CK))
    ts_dot_body_sig = hmac.new(CHECKLY_SECRET.encode(), ts.encode() + b"." + raw,
                               hashlib.sha256).hexdigest()
    alerts, refusal, replay_key, _ = parse_ck(raw=raw, ts=ts, sig=ts_dot_body_sig)
    assert refusal == "bad_signature"
    assert alerts == [] and replay_key is None


def test_a_wrong_or_missing_checkly_signature_is_refused():
    raw = raw_of(checkly_body())
    alerts, refusal, _, _ = parse_ck(raw=raw, sig=hex_sig(raw, "other-secret"))
    assert refusal == "bad_signature"
    alerts, refusal, _, _ = parse_ck(raw=raw, with_signature=False)
    assert refusal == "bad_signature"
    assert alerts == []


def test_checkly_empty_secret_refuses_everything():
    raw = raw_of(checkly_body())
    alerts, refusal, _, _ = parse_ck(raw=raw, secret="")
    assert refusal == "bad_signature"
    assert alerts == []


def test_a_retry_gives_the_same_replay_key():
    body = checkly_body()
    first = parse_ck(body)
    second = parse_ck(body)  # FACTS: a retry sends the same body, timestamp and signature
    assert first[1] is None and second[1] is None
    assert first[2] == second[2] == hex_sig(raw_of(body), CHECKLY_SECRET)


# ==== checkly: the timestamp header =====================================================


def test_the_timestamp_reads_as_seconds_milliseconds_and_iso_8601():
    for ts, why in ((str(int(NOW_CK)), "unix seconds"),
                    (str(int(NOW_CK) * 1000), "unix milliseconds (2e12, above 1e11)"),
                    (iso_of(NOW_CK), "ISO 8601")):
        alerts, refusal, _, _ = parse_ck(checkly_body(), ts=ts)
        assert refusal is None, (why, ts)
        assert len(alerts) == 1, (why, ts)


def test_a_timestamp_more_than_900s_away_is_stale_in_both_directions():
    for ts, why in ((str(int(NOW_CK) - 901), "901 s in the past"),
                    (str(int(NOW_CK) + 901), "901 s in the future")):
        alerts, refusal, _, _ = parse_ck(checkly_body(), ts=ts)
        assert refusal == "stale_timestamp", (why, ts)
        assert alerts == []


def test_a_timestamp_at_exactly_900s_is_accepted():
    for ts in (str(int(NOW_CK) - 900), str(int(NOW_CK) + 900)):  # not MORE than 900 away
        alerts, refusal, _, _ = parse_ck(checkly_body(), ts=ts)
        assert refusal is None, ts
        assert len(alerts) == 1, ts


def test_an_unreadable_or_missing_timestamp_is_accepted_with_no_time_check():
    # Checkly's docs do not state the timestamp's format; when it reads as none of the three,
    # the signature is the auth and the body is accepted. (A huge numeric value is NOT here:
    # it reads as seconds far outside the window and must refuse.)
    for ts in ("not a timestamp", "", "2000000000.5"):  # garbage, empty, a decimal
        alerts, refusal, _, _ = parse_ck(checkly_body(), ts=ts)
        assert refusal is None, repr(ts)
        assert len(alerts) == 1, repr(ts)
    alerts, refusal, _, _ = parse_ck(checkly_body(), with_timestamp=False)  # header missing
    assert refusal is None
    assert len(alerts) == 1


def test_a_custom_max_skew_s_tightens_the_checkly_window():
    for ts, want in ((str(int(NOW_CK) + 61), "stale_timestamp"), (str(int(NOW_CK) + 59), None)):
        alerts, refusal, _, _ = parse_ck(checkly_body(), ts=ts,
                                         source=checkly_source(max_skew_s=60))
        assert refusal == want, (ts, want)


# ==== checkly: field-map override =======================================================


def test_a_fields_override_changes_one_path_only():
    body = checkly_body()
    body["region"] = "api"
    src = checkly_source(fields={"service": "region"})
    alerts, refusal, _, _ = parse_ck(body, source=src)
    assert refusal is None
    a = alerts[0]
    assert a.service == "api"  # the one overridden path
    assert a.name == "GET /healthz"  # every other path still the built-in map
    assert a.fingerprint == "chk-1"
    assert a.status == "firing"
    assert a.annotations == {"summary": "Check failed: status code 500"}


# ==== checkly: size, JSON, depth ========================================================


def test_checkly_an_oversized_signed_body_is_too_large():
    raw = json.dumps({"pad": "x" * (SIZE_CAP + 1)}).encode()
    assert len(raw) > SIZE_CAP
    alerts, refusal, _, _ = parse_ck(raw=raw)
    assert refusal == "too_large"
    assert alerts == []


def test_checkly_a_signed_non_json_body_is_not_json():
    alerts, refusal, _, _ = parse_ck(raw=b"{not json")
    assert refusal == "not_json"
    assert alerts == []


def test_checkly_json_nested_33_deep_is_refused_too_large():
    raw = ('{"a":' * 33 + "1" + "}" * 33).encode()
    assert json.loads(raw) is not None
    alerts, refusal, _, _ = parse_ck(raw=raw)
    assert refusal == "too_large"
    assert alerts == []


# ==== the template file =================================================================

TEMPLATE_PLACEHOLDERS = {
    "check_id": "CHECK_ID", "check_name": "CHECK_NAME", "alert_type": "ALERT_TYPE",
    "started_at": "STARTED_AT", "title": "ALERT_TITLE", "group": "GROUP_NAME",
}


def test_the_checkly_template_exists_and_renders_to_a_parsable_body():
    path = Path(__file__).resolve().parents[2] / "docs" / "alerts" / "checkly-template.json"
    assert path.is_file(), f"{path} does not exist"
    template = json.loads(path.read_text(encoding="utf-8"))
    # p3c.body.md fixes the template exactly:
    assert template == {"check_id": "{{CHECK_ID}}", "check_name": "{{CHECK_NAME}}",
                        "alert_type": "{{ALERT_TYPE}}", "started_at": "{{STARTED_AT}}",
                        "title": "{{ALERT_TITLE}}", "group": "{{GROUP_NAME}}"}
    values = {"CHECK_ID": "chk-tmpl", "CHECK_NAME": "GET /healthz",
              "ALERT_TYPE": "ALERT_FAILURE", "STARTED_AT": ISO_T,
              "ALERT_TITLE": "Check failed: status code 500", "GROUP_NAME": "web"}
    rendered = {key: value.replace("{{" + TEMPLATE_PLACEHOLDERS[key] + "}}",
                                   values[TEMPLATE_PLACEHOLDERS[key]])
                for key, value in template.items()}
    assert rendered == checkly_body(check_id="chk-tmpl")  # it renders to our real-shaped body
    alerts, refusal, _, _ = parse_ck(rendered)
    assert refusal is None
    assert len(alerts) == 1 and alerts[0].status == "firing" and alerts[0].fingerprint == "chk-tmpl"


# ==== no clock reads ====================================================================


def test_no_adapter_reads_the_clock(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("a clock read: the interface passes `now` instead")

    monkeypatch.setattr(time, "time", boom)
    monkeypatch.setattr(time, "monotonic", boom)

    alerts, refusal, _, _ = parse_graf(grafana_body([grafana_alert("g-1")]))
    assert refusal is None and len(alerts) == 1
    alerts, refusal, _, _ = parse_sen(event_alert_body())
    assert refusal is None and alerts[0].status == "firing"
    alerts, refusal, _, _ = parse_ck(checkly_body())
    assert refusal is None and len(alerts) == 1
    # and `now` really drives the windows: one step outside must refuse, here, with a dead clock
    src = grafana_source(timestamp_header="X-Grafana-Alerting-Timestamp")
    raw = raw_of(grafana_body([grafana_alert("g-1")]))
    ts = "999699"
    alerts, refusal, _, _ = parse_graf(raw=raw, source=src,
                                       headers={"X-Grafana-Alerting-Signature": graf_sign(raw, ts=ts),
                                                "X-Grafana-Alerting-Timestamp": ts})
    assert refusal == "stale_timestamp"
    alerts, refusal, _, _ = parse_ck(checkly_body(), ts=str(int(NOW_CK) - 901))
    assert refusal == "stale_timestamp"
