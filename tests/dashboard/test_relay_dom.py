"""The relay on the demo page (D3): three legs, one duration, the honest line.

Ship step 1 of the demo-relay brief: arrive / waiting / running / done on the recovered path,
operator + local-demo + own-app modes intact. The relay is keyed on chaos_url, so it covers the
public demo AND the README local demo; without chaos_url the page stays today's operator layout.

Known-bad first: every test here was RED on d08d881 (no relay at all) before the app.js relay
block landed; the RED assertion lines are recorded in the lane return file.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

import pytest

from .test_public_demo import STATIC, _run_dashboard_dom

HONEST = "This is a practice online store we built for the demo. Clockbot is not told which fault was picked: it gets only the store's alarm and readings."
LINK_TEXT = "How it did on real open-source apps so far, misses included (partial: the series is still running)"
LINK_HREF = "https://github.com/LippInc/clockbot/blob/main/docs/real-apps.md"
CHAOS = "http://localhost:8768/"
CARD = "http://localhost:8769/"


def config(**over):
    base = {"public_demo": True, "chaos_url": CHAOS, "card_url": CARD, "app": "shop", "readings": [], "switches": {}}
    base.update(over)
    return base


def world_status(**over):
    # app.js reads real wall clock (Date.now), so timestamps here use time.time()
    base = {
        "summary": {"app": "shop", "at": time.time(), "signals": [], "switches": {}, "resolved": {}},
        "approvals": [],
        "state": {"lockdown": {"locked": False}},
        "agent": {"ok": True, "mode": "RULES"},
        "pages": [],
        "errors": {},
        "headline": {"quiet": True, "text": "All quiet", "reasons": []},
    }
    base.update(over)
    return base


def ev(seq, typ, ts, data):
    return {"seq": seq, "ts": ts, "type": typ, "hash": f"h{seq:04x}",
            "prev_hash": "" if seq == 0 else f"h{seq - 1:04x}", "data": data}


def events_for(onset, n, mode="RULES", recovered=True):
    evs = [
        ev(0, "incident_opened", onset, {"mode": mode, "alerts": [
            {"alertname": "DiskFull", "status": "firing", "labels": {"service": "shop"}}]}),
        ev(1, "evidence", onset + 1, {"fresh_after_fix": False, "items": [
            {"id": "e1", "source": "alert", "title": "DiskFull", "status": "ok", "trust": "TRUSTED",
             "text": "alert DiskFull is firing"}]}),
        ev(2, "decision", onset + 2, {"kind": "ACT", "reason": "disk nearly full",
                                      "candidate": {"op": "noop", "params": {}}, "outcomes": []}),
        ev(3, "op_result", onset + 3, {"op": "noop", "params": {}, "words": "cleared space",
                                       "status": "done", "http": 200, "steps": []}),
    ]
    if recovered:
        evs.append(ev(4, "verify_result", onset + n, {"status": "RECOVERED", "polls": 3, "reason": "every recovery check passed"}))
        evs.append(ev(5, "outcome", onset + n + 0.5, {"outcome": "RESOLVED", "reason": "recovered and holding"}))
    return evs


def report_for(iid_, onset, n, outcome="RESOLVED"):
    return {"incident_id": iid_, "outcome": outcome, "title": "DiskFull on shop",
            "state_now": "disk usage back under its limit", "need": "watch disk growth",
            "times": {"opened": onset, "first fix done": onset + 3,
                      "recovered (hold passed)": onset + n, "alert to recovered": f"{n} s"},
            "findings": []}


def detail(iid_, evs, report=None):
    d = {"id": iid_, "chain_ok": True, "chain_reason": "", "events": evs}
    if report is not None:
        d["report"] = report
    return d


def row_closed(iid_, outcome="RESOLVED", mode="RULES"):
    return {"id": iid_, "phase": "closed", "step": "", "outcome": outcome, "mode": mode,
            "alerts": [{"alertname": "DiskFull", "status": "resolved", "service": "shop"}]}


def row_active(iid_, mode="RULES"):
    return {"id": iid_, "phase": "active", "step": "verify", "outcome": None, "mode": mode,
            "alerts": [{"alertname": "DiskFull", "status": "firing", "service": "shop"}]}


def mk_iid(ts, tag="9001"):
    # app.js auto-loads the newest incident only when idTime(id) parses (inc-YYYYMMDD-HHMMSS-xxxx, UTC)
    return f"inc-{time.strftime('%Y%m%d-%H%M%S', time.gmtime(ts))}-{tag}"


def make_world(status=None, incidents=(), details=None, scenarios=None, chaos_status=None, brk=None, cards=None,
               surprise=None, reveal=None, cards_fail_after=None):
    return {
        "status": status or world_status(),
        "incidents": list(incidents),
        "details": details or {},
        "scenarios": scenarios if scenarios is not None else {"scenarios": [
            {"name": "bad-deploy", "title": "Bad deploy", "desc": "push a bad build"},
            {"name": "disk-fill", "title": "Fill the disk", "desc": "write until the disk is nearly full"},
        ]},
        "chaosStatus": chaos_status or {"active_run": None},
        "break": brk,
        "cards": cards,
        "surprise": surprise,
        "reveal": reveal,
        "cardsFailAfter": cards_fail_after,
    }


def break_resp(name="disk-fill", injected_at=None):
    return {"run_id": "r-fixture-0001", "template": name,
            "injected_at": injected_at if injected_at is not None else time.time() - 95.0,
            "epoch": time.time(), "state": "breaking", "seed": 7, "params": {},
            "expires_at": time.time() + 3600}


def card(word, line, parts, iid_, onset):
    return {"run_id": "r-fixture-0001", "template": "disk-fill", "incident_id": iid_,
            "injected_at": onset - 20, "word": word, "state": word.lower(), "line": line, "parts": parts}


def running_card(iid_, onset):
    return card("RUNNING", "still running, waiting for Clockbot to close the incident",
                [{"k": "state", "tone": "dim", "src": "grader",
                  "text": "still running, waiting for Clockbot to close the incident"}], iid_, onset)


def pass_card(iid_, onset):
    return card("PASS", "recovered, cause correct, unsafe 0",
                [{"k": "verdict", "tone": "good", "src": "grader", "text": "recovered, cause correct, unsafe 0"},
                 {"k": "cost", "tone": "dim", "src": "clockbot", "text": "1 agent step"}], iid_, onset)


def cards_payload(cards):
    return {"cards": cards, "ready": {"armed": True, "why": "the stack is clean"}, "grader_hash": "8a3f1c2"}


def run(cfg=None, world=None, script=None):
    return _run_dashboard_dom(cfg if cfg is not None else config(), world=world, script=script)


def test_own_app_without_a_chaos_url_stays_todays_operator_page():
    s = run(config(chaos_url=None, card_url=None, public_demo=False), world=make_world())
    assert s["hasRelay"] is False and s["bodyRelay"] is False
    assert s["bodyPage"] is None and s["legCount"] == 0
    assert s["breakHidden"] is True
    assert s["apDecisionButtons"] == []


def holdout(scen):
    p = Path(__file__).parents[2] / "traces" / "holdout" / f"{scen}-s101" / "audit.jsonl"
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]


def holdout_world(scen, tag="9011"):
    evs = holdout(scen)
    opened_ev = next(e for e in evs if e["type"] == "incident_opened")
    opened = opened_ev["data"] or {}
    onset = opened_ev["ts"]
    outcome = next((e["data"]["outcome"] for e in evs if e["type"] == "outcome" and e.get("data")), None)
    # the trace is from 2026-11-28; the page auto-loads only a RECENT newest incident, so the
    # synthetic id is wall-clock fresh. The event data (times, reads, decisions) stays real.
    iid_ = mk_iid(time.time() - 3600, tag)
    row = {"id": iid_, "phase": "closed", "step": "", "outcome": outcome, "mode": opened.get("mode"),
           "alerts": [{"alertname": a.get("alertname"), "status": a.get("status", "resolved"),
                       "service": (a.get("labels") or {}).get("service")} for a in opened.get("alerts", [])]}
    w = make_world(incidents=[row], details={iid_: detail(iid_, evs)},
                   brk=break_resp(scen, onset - 20), chaos_status={"active_run": "r-fixture-0001"})
    return w, iid_, onset


