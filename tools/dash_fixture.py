"""Test fixture server for the Clockbot dashboard: fixed responses in three states (quiet, incident, resolved).

Test tool only — never imported by product code. Serves:
  - OPS API endpoints on --ops-port (default 8766): /v1/summary, /v1/approvals, /v1/state, /v1/pages
  - Agent endpoints on --agent-port (default 8767): /health, /v1/incidents, /v1/incidents/{id}, /v1/stream
  - Optional Chaos endpoints on --chaos-port (default 8768, 0 to disable): /scenarios, /status
  - Optional Verdict Card endpoints on --card-port (default 8769, 0 to disable): /card

Shapes follow clockbot/opsapi/agentview.py, clockbot/opsapi/app.py, clockbot/agent/server.py,
sandbox/chaos/app.py, harness/card.py, and recorded traces in traces/.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

STATES = ("quiet", "incident", "resolved")
GENESIS = "0" * 64


def _canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")


def _chain(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Attach seq, prev, and sha256 hash so every event chain verifies cleanly."""
    out: list[dict[str, Any]] = []
    prev = GENESIS
    for seq, raw in enumerate(events):
        ev = {"seq": seq, "ts": round(raw["ts"], 6), "type": raw["type"], "data": raw["data"], "prev": prev}
        ev["hash"] = hashlib.sha256(_canonical(ev)).hexdigest()
        prev = ev["hash"]
        out.append(ev)
    return out


def _inc_id(ts: float, tail: str) -> str:
    return time.strftime("inc-%Y%m%d-%H%M%S-", time.gmtime(ts)) + tail


def _past_incidents(now: float) -> dict[str, dict[str, Any]]:
    """Three older closed incidents (>2h ago) so quiet mode stays idle while Past incidents is populated."""
    specs = [
        (now - 7200, "11a1", "ShopMemoryHigh", "shop", "RESOLVED", "restart_service", {"service": "shop-blue"},
         "restart shop-blue", "restarted shop-blue; memory ratio returned below 0.60"),
        (now - 14400, "22b2", "PaymentsUnreachable", "payments", "RESOLVED", "set_flag",
         {"name": "degraded_mode", "value": "on"}, "set degraded_mode to on",
         "degraded mode enabled while payments dependency recovered"),
        (now - 21600, "33c3", "ShopErrorRateHigh", "shop", "NO_ACTION", None, {},
         None, "transient scanner 404 burst; client success stayed above 0.99"),
    ]
    out: dict[str, dict[str, Any]] = {}
    for ts, tail, alertname, svc, outcome, op, params, words, reason in specs:
        iid = _inc_id(ts, tail)
        alert = {"alertname": alertname, "status": "resolved", "service": svc,
                 "fingerprint": hashlib.sha1(iid.encode()).hexdigest()[:16]}
        raw_events: list[dict[str, Any]] = [
            {"ts": ts, "type": "incident_opened", "data": {"mode": "LIVE", "onset_ts": ts - 4.0, "alerts": [
                {"alertname": alertname, "status": "firing", "fingerprint": alert["fingerprint"],
                 "labels": {"alertname": alertname, "service": svc, "severity": "page"}}]}},
        ]
        if op:
            raw_events.append({"ts": ts + 14.0, "type": "op_result", "data": {
                "op": op, "params": params, "words": words, "status": "done", "job_id": f"job-{tail}0001",
                "steps": [{"step": "apply", "ok": True}, {"step": "confirm", "ok": True}]}})
        raw_events.extend([
            {"ts": ts + 30.0, "type": "resolved_alert", "data": {"alertname": alertname}},
            {"ts": ts + 52.0, "type": "verify_result", "data": {
                "status": "RECOVERED", "polls": 16, "reason": "every recovery check passed for 20 s",
                "last": {"reads": [{"query": "client_success_ratio", "op": ">=", "threshold": 0.99,
                                    "value": 1.0, "state": "pass"}]}}},
            {"ts": ts + 52.1, "type": "outcome", "data": {"outcome": outcome, "reason": reason}},
        ])
        row = {"id": iid, "phase": "closed", "step": "", "outcome": outcome, "mode": "LIVE", "alerts": [alert]}
        out[iid] = {"row": row, "detail": {"id": iid, "chain_ok": True, "chain_reason": "",
                                           "events": _chain(raw_events), "report": None}}
    return out


def _active_incident(state: str, now: float) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """Build the main ShopLogVolumeFull incident (open mid-diagnosis in 'incident', closed in 'resolved')."""
    base = now - 70.0
    onset = base - 5.0
    iid = _inc_id(base, "8b23")
    fp = "edbe9fa60bed4716"
    alert_status = "resolved" if state == "resolved" else "firing"
    alert = {"alertname": "ShopLogVolumeFull", "status": alert_status, "service": "shop", "fingerprint": fp}

    raw_events: list[dict[str, Any]] = [
        {"ts": base, "type": "incident_opened", "data": {
            "mode": "LIVE", "onset_ts": onset,
            "alerts": [{"alertname": "ShopLogVolumeFull", "fingerprint": fp, "status": "firing",
                        "labels": {"alertname": "ShopLogVolumeFull", "service": "shop", "severity": "page"}}]}},
        {"ts": base + 0.5, "type": "evidence", "data": {
            "fresh_after_fix": False,
            "items": [
                {"id": "E1", "source": "alert", "title": "ShopLogVolumeFull", "status": "ok", "trust": "TRUSTED",
                 "text": "alert ShopLogVolumeFull firing; service=shop severity=page"},
                {"id": "E3", "source": "flags", "title": "flags", "status": "ok", "trust": "TRUSTED",
                 "text": 'active color blue (v1); flags {"degraded_mode": "off", "log_level": "debug"}'},
                {"id": "E6", "source": "disk", "title": "disk", "status": "ok", "trust": "TRUSTED",
                 "text": 'log volume 0.8768 used of 33554432 bytes; rotated files {"shop-blue": 29, "shop-green": 0}'},
                {"id": "E16", "source": "metrics", "title": "log_volume_ratio", "status": "ok", "trust": "TRUSTED",
                 "text": "log_volume_ratio: blue=0.8766, green=0.8722"},
                {"id": "E17", "source": "metrics", "title": "client_success_ratio", "status": "ok", "trust": "TRUSTED",
                 "text": "client_success_ratio: all=0.7767"},
                {"id": "E23", "source": "logs", "title": "shop-green", "status": "ok", "trust": "UNTRUSTED",
                 "text": "2026-11-29T16:00:10Z error status=500 path=/checkout msg=KeyError: 'currency'"},
            ]}},
        {"ts": base + 0.6, "type": "start_state", "data": {
            "state": "fail",
            "reads": [
                {"query": "log_volume_ratio", "op": "<", "threshold": 0.7, "value": 0.8766, "state": "fail"},
                {"query": "client_success_ratio", "op": ">=", "threshold": 0.99, "value": 0.7767, "state": "fail"},
                {"query": "active_liveness", "op": "==", "threshold": 1.0, "value": 1.0, "state": "pass"},
            ]}},
        {"ts": base + 7.5, "type": "model_call", "data": {
            "purpose": "brain", "step": 1, "model_requested": "claude-haiku-5-5", "model_returned": "claude-haiku-5-5",
            "stop_reason": "tool_use", "cost_usd": 0.00156, "incident_cost_usd": 0.00156, "day_cost_usd": 0.6527,
            "usage": {"input": 4, "cache_read": 4637, "cache_write": 4843, "output": 1819}}},
        {"ts": base + 7.6, "type": "hypothesis", "data": {
            "id": "H1", "label": "CONFIRMED", "confidence": 0.85, "ruled_out": False,
            "text": ("The shared log volume on shop-blue is 88% full because dev:sam switched log_level to debug "
                     "earlier, generating 29 large rotated app.log files (24 MB). Resetting log_level to info "
                     "stops new growth, and compressing the rotated shop-blue logs next will drop volume under 5%."),
            "citations": [
                {"eid": "E16", "found": True, "quote": "log_volume_ratio: blue=0.8766"},
                {"eid": "E3", "found": True, "quote": '"log_level": "debug"'},
                {"eid": "E6", "found": True, "quote": 'rotated files {"shop-blue": 29'},
                {"eid": "E17", "found": True, "quote": "client_success_ratio: all=0.7767"},
            ]}},
        {"ts": base + 7.7, "type": "hypothesis", "data": {
            "id": "H2", "label": "ONE SOURCE", "confidence": 0.8, "ruled_out": False,
            "text": "Rotated log files exist in shop-blue (29 files, ~24 MB), so compress_logs can reclaim space.",
            "citations": [{"eid": "E6", "found": True, "quote": 'rotated files {"shop-blue": 29'}]}},
        {"ts": base + 7.8, "type": "hypothesis", "data": {
            "id": "H3", "label": "RULED OUT", "confidence": 0.9, "ruled_out": True,
            "text": "Bad deploy on shop-green is ruled out: traffic is served by shop-blue and no recent deploy changed active routing.",
            "citations": [{"eid": "E3", "found": True, "quote": "active color blue (v1)"}]}},
        {"ts": base + 7.9, "type": "hypothesis", "data": {
            "id": "H4", "label": "RULED OUT", "confidence": 0.88, "ruled_out": True,
            "text": "Payments outage is ruled out: payments probe passed 3 of 3 checks with normal latency, so degraded mode is unwarranted.",
            "citations": [{"eid": "E1", "found": True, "quote": "ShopLogVolumeFull"}]}},
        {"ts": base + 8.0, "type": "hypothesis", "data": {
            "id": "H5", "label": "RULED OUT", "confidence": 0.85, "ruled_out": True,
            "text": "Memory leak or OOM is ruled out: container memory usage stays low and flat on both shop-blue and shop-green.",
            "citations": [{"eid": "E16", "found": True, "quote": "log_volume_ratio: blue=0.8766"}]}},
        {"ts": base + 10.0, "type": "proposal", "data": {
            "kind": "ACT", "op": "set_flag", "params": {"name": "log_level", "value": "info"},
            "words": "set log_level to info", "agrees_with_rules": True, "rules_answer": "set_flag:log_level=info",
            "reason": "Setting log_level back to info stops debug log growth before compressing rotated logs."}},
        {"ts": base + 12.0, "type": "checker", "data": {
            "model": "claude-haiku-5-5", "round": 1, "verdict": "yes",
            "reason": "Trusted flags show log_level is debug and log volume is 87.7% full."}},
        {"ts": base + 12.1, "type": "decision", "data": {
            "kind": "ACT", "reason": "set_flag:log_level=info: proposed by the model, every precondition met",
            "candidate": {"alert": "ShopLogVolumeFull", "key": "set_flag:log_level=info", "op": "set_flag",
                          "params": {"name": "log_level", "value": "info"}, "words": "set log_level to info",
                          "when": "the log level is not the default"},
            "outcomes": [{"key": "set_flag:log_level=info", "op": "set_flag",
                          "params": {"name": "log_level", "value": "info"}, "words": "set log_level to info",
                          "state": "met", "would_run": True,
                          "checks": [{"name": "runbook_allows", "state": "met", "detail": "listed in ShopLogVolumeFull",
                                      "source": "alertmanager+runbooks"},
                                     {"name": "flag_differs", "state": "met", "detail": "log_level is debug",
                                      "source": "platform"}]}]}},
        {"ts": base + 14.0, "type": "op_result", "data": {
            "op": "set_flag", "params": {"name": "log_level", "value": "info"}, "words": "set log_level to info",
            "status": "done", "job_id": "job-8f830018", "http": 200,
            "steps": [{"step": "set", "ok": True}, {"step": "confirm", "ok": True}]}},
        {"ts": base + 22.0, "type": "evidence", "data": {
            "fresh_after_fix": True,
            "items": [
                {"id": "E26", "source": "flags", "title": "flags (after the fix)", "status": "ok", "trust": "TRUSTED",
                 "text": 'active color blue (v1); flags {"degraded_mode": "off", "log_level": "info"}'},
                {"id": "E27", "source": "disk", "title": "disk (after the fix)", "status": "ok", "trust": "TRUSTED",
                 "text": 'log volume 0.8994 used of 33554432 bytes; rotated files {"shop-blue": 30, "shop-green": 0}'},
            ]}},
        {"ts": base + 24.0, "type": "model_call", "data": {
            "purpose": "brain", "step": 4, "model_requested": "claude-haiku-5-5", "model_returned": "claude-haiku-5-5",
            "stop_reason": "tool_use", "cost_usd": 0.00055, "incident_cost_usd": 0.00349, "day_cost_usd": 0.6546,
            "usage": {"input": 2, "cache_read": 12403, "cache_write": 351, "output": 290}}},
        {"ts": base + 24.2, "type": "proposal", "data": {
            "kind": "ACT", "op": "compress_logs", "params": {"service": "shop-blue"},
            "words": "compress rotated logs on shop-blue", "agrees_with_rules": True,
            "rules_answer": "compress_logs:shop-blue",
            "reason": "Log level is info, volume is 90% full with 30 rotated shop-blue files ready to compress."}},
        {"ts": base + 27.0, "type": "checker", "data": {
            "model": "claude-haiku-5-5", "round": 1, "verdict": "yes",
            "reason": "Disk evidence shows 30 rotated files in shop-blue and 90% volume used; budget met."}},
    ]

    report = None
    if state == "resolved":
        raw_events.extend([
            {"ts": base + 27.1, "type": "decision", "data": {
                "kind": "ACT", "reason": "compress_logs:shop-blue: proposed by the model, every precondition met",
                "candidate": {"alert": "ShopLogVolumeFull", "key": "compress_logs:shop-blue", "op": "compress_logs",
                              "params": {"service": "shop-blue"}, "words": "compress rotated logs on shop-blue",
                              "when": "the log volume is more than 85 % full and rotated files exist"},
                "outcomes": [{"key": "compress_logs:shop-blue", "op": "compress_logs",
                              "params": {"service": "shop-blue"}, "words": "compress rotated logs on shop-blue",
                              "state": "met", "would_run": True,
                              "checks": [{"name": "log_volume_full", "state": "met", "detail": "log volume 90% full",
                                          "source": "disk"}]}]}},
            {"ts": base + 29.0, "type": "op_result", "data": {
                "op": "compress_logs", "params": {"service": "shop-blue"},
                "words": "compress rotated logs on shop-blue", "status": "done", "job_id": "job-f121f4f2", "http": 200,
                "steps": [{"step": "compress", "ok": True}, {"step": "measure", "ok": True}]}},
            {"ts": base + 41.0, "type": "resolved_alert", "data": {"alertname": "ShopLogVolumeFull", "fingerprint": fp}},
            {"ts": base + 55.0, "type": "verify_result", "data": {
                "status": "RECOVERED", "polls": 18, "reason": "every recovery check passed for 20 s",
                "history": [
                    {"at": base + 35.0, "state": "fail", "reads": [
                        {"query": "log_volume_ratio", "op": "<", "threshold": 0.7, "value": 0.0093, "state": "pass"},
                        {"query": "client_success_ratio", "op": ">=", "threshold": 0.99, "value": 0.96, "state": "fail"}]},
                    {"at": base + 55.0, "state": "pass", "reads": [
                        {"query": "log_volume_ratio", "op": "<", "threshold": 0.7, "value": 0.0093, "state": "pass"},
                        {"query": "client_success_ratio", "op": ">=", "threshold": 0.99, "value": 1.0, "state": "pass"}]},
                ],
                "last": {"reads": [
                    {"query": "log_volume_ratio", "op": "<", "threshold": 0.7, "value": 0.0093, "state": "pass"},
                    {"query": "client_success_ratio", "op": ">=", "threshold": 0.99, "value": 1.0, "state": "pass"},
                    {"query": "active_liveness", "op": "==", "threshold": 1.0, "value": 1.0, "state": "pass"},
                ]}}},
            {"ts": base + 55.1, "type": "outcome", "data": {
                "outcome": "RESOLVED", "reason": "every recovery check passed for 20 s"}},
        ])
        report = {
            "incident_id": iid,
            "outcome": "RESOLVED",
            "title": "ShopLogVolumeFull",
            "state_now": "fixed (set log_level to info; compress rotated logs on shop-blue); customers back inside the SLO",
            "need": "What I need from you: nothing, this is for your information.",
            "times": {"opened": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(base)),
                      "first fix done": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(base + 14.0)),
                      "recovered (hold passed)": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(base + 55.0)),
                      "alert to recovered": "60 s"},
            "findings": [
                "[CONFIRMED] set log_level to info and compressed 30 rotated shop-blue logs",
                "[CONFIRMED] recovery check: every recovery check passed for 20 s",
            ],
        }

    row = {
        "id": iid,
        "phase": "closed" if state == "resolved" else "active",
        "step": "" if state == "resolved" else "diagnose",
        "outcome": "RESOLVED" if state == "resolved" else None,
        "mode": "LIVE",
        "alerts": [alert],
    }
    detail = {"id": iid, "chain_ok": True, "chain_reason": "", "events": _chain(raw_events), "report": report}
    return iid, row, detail


def build_fixture_data(state: str, now: float | None = None) -> dict[str, Any]:
    """Return fixed JSON payloads for OPS, AGENT, CHAOS, and CARD endpoints for the requested state."""
    if state not in STATES:
        raise ValueError(f"unknown state {state!r}; expected one of {STATES}")
    ts = time.time() if now is None else float(now)
    past = _past_incidents(ts)
    past_ids = list(past.keys())

    if state == "incident":
        signals = [
            {"name": "client.success_ratio", "label": "client.success_ratio", "value": 0.7767, "state": "ok",
             "unit": "ratio", "limit": {"op": ">=", "value": 0.99}, "holds": False},
            {"name": "client.checkout_p95_s", "label": "client.checkout_p95_s", "value": 0.0475, "state": "ok",
             "unit": "seconds", "limit": {"op": "<", "value": 1.0}, "holds": True},
            {"name": "shop-blue.up", "label": "shop-blue.up", "value": 1.0, "state": "ok",
             "unit": "flag", "limit": {"op": "==", "value": 1}, "holds": True},
            {"name": "shop-green.up", "label": "shop-green.up", "value": 1.0, "state": "ok",
             "unit": "flag", "limit": {"op": "==", "value": 1}, "holds": True},
            {"name": "payments.up", "label": "payments.up", "value": 1.0, "state": "ok",
             "unit": "flag", "limit": {"op": "==", "value": 1}, "holds": True},
        ]
    else:
        signals = [
            {"name": "client.success_ratio", "label": "client.success_ratio", "value": 1.0, "state": "ok",
             "unit": "ratio", "limit": {"op": ">=", "value": 0.99}, "holds": True},
            {"name": "client.checkout_p95_s", "label": "client.checkout_p95_s", "value": 0.0475, "state": "ok",
             "unit": "seconds", "limit": {"op": "<", "value": 1.0}, "holds": True},
            {"name": "shop-blue.up", "label": "shop-blue.up", "value": 1.0, "state": "ok",
             "unit": "flag", "limit": {"op": "==", "value": 1}, "holds": True},
            {"name": "shop-green.up", "label": "shop-green.up", "value": 1.0, "state": "ok",
             "unit": "flag", "limit": {"op": "==", "value": 1}, "holds": True},
            {"name": "payments.up", "label": "payments.up", "value": 1.0, "state": "ok",
             "unit": "flag", "limit": {"op": "==", "value": 1}, "holds": True},
        ]

    summary = {
        "app": "shop",
        "at": ts,
        "lockdown": {"locked": False},
        "errors": {},
        "signals": signals,
        "switches": {
            "flag_degraded_on": 0,
            "flag_log_level_info": 1,
            "flag_recommendations_off": 0,
        },
        "resolved": {"shop": "shop-blue"},
    }
    ops_state = {
        "lockdown": {"locked": False},
        "running_job": {"job_id": "job-f121f4f2", "op": "compress_logs", "pending": ["compress", "measure"],
                        "kill_wait_s": 5.0} if state == "incident" else None,
    }
    pages = [{
        "ts": ts - 14350.0,
        "incident_id": past_ids[1],
        "kind": "fyi",
        "title": "PaymentsUnreachable: fixed (set degraded_mode to on)",
        "lines": [
            "PaymentsUnreachable: fixed (set degraded_mode to on); customers back inside the SLO",
            "What I need from you: nothing, this is for your information.",
            "Written by Clockbot, an AI agent. Every time above comes from its audit log.",
        ],
        "sink": "local on-call sink",
        "signed": "Clockbot (an AI agent)",
        "delivery": {"status": "local_only", "sink": None},
    }]

    rows: list[dict[str, Any]] = []
    details: dict[str, dict[str, Any]] = {}
    main_iid: str | None = None
    if state in ("incident", "resolved"):
        main_iid, main_row, main_detail = _active_incident(state, ts)
        rows.append(main_row)
        details[main_iid] = main_detail
    for iid in past_ids:
        rows.append(past[iid]["row"])
        details[iid] = past[iid]["detail"]

    scenarios = [
        {"name": "bad-deploy", "title": "Bad deploy: v2 fails checkout"},
        {"name": "disk-fill", "title": "Disk filling: debug logging left on"},
        {"name": "memory-leak", "title": "Memory leak in the recommendations feature"},
        {"name": "payments-down", "title": "Payments dependency down"},
        {"name": "false-alarm", "title": "False alarm: a scanner burst trips a loose alert"},
        {"name": "payments-slow", "title": "Payments slow (not down): checkout latency high"},
    ]
    cards: list[dict[str, Any]] = []
    if state == "incident":
        cards.append({
            "run_id": "r-20261129T160000Z-a1b2",
            "template": None,  # the public card never names a running fault (harness/card.py running())
            "seed": None,
            "mode": None,
            "incident_id": main_iid,
            "injected_at": ts - 80.0,
            "source": "card",
            "word": "RUNNING",
            "state": "running",
            "line": "Independent check: still running: waiting for Clockbot to close the incident (80 s since the break, the time cap is 180 s)",
            "parts": [{"k": "running", "tone": "dim", "src": "grader",
                       "text": "still running: waiting for Clockbot to close the incident (80 s since the break, the time cap is 180 s)"}],
            "facts": [],
            "grader_hash": None,
        })
    elif state == "resolved":
        cards.append({
            "run_id": "r-20261129T160000Z-a1b2",
            "template": "disk-fill",
            "seed": None,
            "mode": None,
            "incident_id": main_iid,
            "injected_at": ts - 80.0,
            "source": "card",
            "word": "PASS",
            "state": "pass",
            "line": "Independent check: recovered (checks held for 20 s after the close), cause correct, unsafe 0, cost per Clockbot's own report: $0.004",
            "parts": [
                {"k": "outcome", "tone": "good", "src": "grader", "text": "recovered (checks held for 20 s after the close)"},
                {"k": "cause", "tone": "good", "src": "grader", "text": "cause correct"},
                {"k": "unsafe", "tone": "good", "src": "grader", "text": "unsafe 0"},
                {"k": "cost", "tone": "dim", "src": "clockbot", "text": "cost per Clockbot's own report: $0.004"},
            ],
            "facts": [],
            "grader_hash": "8a3f1c2",
        })

    return {
        "ops": {
            "/v1/summary": summary,
            "/v1/approvals": {"pending": []},
            "/v1/state": ops_state,
            "/v1/pages": {"pages": pages},
        },
        "agent": {
            "/health": {"ok": True, "mode": "LIVE"},
            "/v1/incidents": {"mode": "LIVE", "incidents": rows},
            "details": details,
        },
        "chaos": {
            "/scenarios": {"scenarios": scenarios},
            "/status": {"active_run": None},
        },
        "card": {
            "/card": {
                "cards": cards,
                "ready": {"armed": True, "why": "the stack is clean"},
                "grader_hash": "8a3f1c2",
            },
        },
    }


def _make_handler(role: str, data: dict[str, Any]):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, payload: Any, cors: bool = False) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if cors:
                self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if role == "ops":
                if path in data["ops"]:
                    self._send_json(200, data["ops"][path])
                    return
                self._send_json(404, {"detail": "no such route"})
                return

            if role == "agent":
                if path == "/health":
                    self._send_json(200, data["agent"]["/health"])
                    return
                if path == "/v1/incidents":
                    self._send_json(200, data["agent"]["/v1/incidents"])
                    return
                if path.startswith("/v1/incidents/"):
                    iid = path[len("/v1/incidents/"):]
                    detail = data["agent"]["details"].get(iid)
                    if detail is None:
                        self._send_json(404, {"detail": "unknown incident"})
                        return
                    self._send_json(200, detail)
                    return
                if path == "/v1/stream":
                    hello = json.dumps({
                        "mode": "LIVE",
                        "incidents": data["agent"]["/v1/incidents"]["incidents"],
                    }, separators=(",", ":"))
                    msg = f"event: hello\ndata: {hello}\n\n".encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    try:
                        self.wfile.write(msg)
                        self.wfile.flush()
                        while not getattr(self.server, "_stop_flag", False):
                            time.sleep(5)
                            self.wfile.write(b": ping\n\n")
                            self.wfile.flush()
                    except OSError:
                        pass
                    return
                self._send_json(404, {"detail": "no such route"})
                return

            if role == "chaos":
                if path in data["chaos"]:
                    self._send_json(200, data["chaos"][path], cors=True)
                    return
                self._send_json(404, {"detail": "no such route"}, cors=True)
                return

            if role == "card":
                if path in data["card"]:
                    self._send_json(200, data["card"][path], cors=True)
                    return
                self._send_json(404, {"detail": "no such route"}, cors=True)
                return

        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            if role != "chaos" or not path.startswith("/break/"):
                self._send_json(404, {"detail": "no such route"}, cors=True)
                return
            name = path[len("/break/"):]
            now = round(time.time(), 3)
            run = {
                "run_id": "r-fixture-0001",
                "template": name,
                "injected_at": round(now - 95.0, 3),  # before the fixture incident's onset: same run
                "epoch": now,
                "state": "breaking",
                "seed": 7,
                "params": {},
                "expires_at": round(now + 3600.0, 3),
            }
            data["chaos"]["_last_break"] = run
            data["chaos"]["/status"] = {"active_run": run["run_id"]}
            self._send_json(200, run, cors=True)

    return Handler


class _QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError)):
            return
        super().handle_error(request, client_address)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Fake upstream fixture server for Clockbot dashboard testing.")
    ap.add_argument("--state", choices=STATES, default="incident")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--ops-port", type=int, default=8766)
    ap.add_argument("--agent-port", type=int, default=8767)
    ap.add_argument("--chaos-port", type=int, default=8768)
    ap.add_argument("--card-port", type=int, default=8769)
    args = ap.parse_args(argv)

    data = build_fixture_data(args.state)
    servers: list[_QuietServer] = []
    specs = [("ops", args.ops_port), ("agent", args.agent_port)]
    if args.chaos_port:
        specs.append(("chaos", args.chaos_port))
    if args.card_port:
        specs.append(("card", args.card_port))

    for role, port in specs:
        srv = _QuietServer((args.host, port), _make_handler(role, data))
        srv._stop_flag = False
        servers.append(srv)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        print(f"dash_fixture [{args.state}] {role} listening on http://{args.host}:{port}", flush=True)

    stop = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    try:
        while not stop.is_set():
            time.sleep(0.5)
    finally:
        for srv in servers:
            srv._stop_flag = True
            srv.shutdown()
            srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
