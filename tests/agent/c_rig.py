"""Lane C's sealed test rig: app P's setup file (with one-line copies), the app view, and the audit events an
incident on P leaves. Not a test module. Sealed with the lane C tests; a builder never edits it.

## Interface assumptions (every name below is the plainest pick; the lead settles each with the builder)
1. `clockbot.opsapi.agentview.profile_view(profile) -> dict` (lane R) and `clockbot.agent.appview.AppView(view_dict)`
   (lane A1: the constructor takes the dict `profile_view` returns). `view_of()` returns None while either is
   missing, so a test then fails on behaviour (no view), not on an import.
2. `report.build(incident_id, events, view=view)`: the view is an optional keyword (lane C adds it). `build_report()`
   below passes it only when the signature has it, so on today's code the test fails on what the report says.
3. Audit events as part 7 writes them (lane A writes, lane C reads). Fields not in today's audit:
   - `op_result.words` (map section 3 lane A "Gives"): "restart victoriametrics". Where it is missing the report
     falls back to the view's own words, never the raw action id.
   - `op_result.allow_cmd` / `.reason` on a watch-mode refusal (the ops API's own `mode_watch` answer, app.py:620-622).
   - `decision.impact = {"state": "none"|"impact"|"unknown", "lines": [{"reading", "op", "value", "actual", "ok"}],
     "errors": []}` replaces `{success_ratio, checkout_p95_s, state, errors}`.
   - check lines (`decision.outcomes[].checks[]`) carry `reading` (the reading read, or None) and `source_kind` (G2).
   - an evidence item per service: `{"source": "readings", "title": <service id>, "service": <service id>,
     "status": "ok", "trust": "TRUSTED", "data": {"lines": [{"text": "<reading id> <value>", "kinds": [...]}]}}`
     (map section 1.2: "<name> <value>", the name being the reading's full id).
   - `verify_result.last.reads[]` = `{"reading", "query" (same string), "op", "value", "kind"}`.
   - `holding.until` is the text the page shows.
   - `start_state` = `{"state", "service", "resolved": {service: member} | {}, "reads": [{"reading", "query", "value",
     "op", "threshold", "state"}]}` and never `active_color` (map 1.8, oncall.py:99).
   - an `incident_opened` alert carries the alert's own `service` next to `labels` (P5-7: top-level `service`).
4. Audit `op` is the action id; `params` is `{"service": <target>}` for a targeted action and `{}` otherwise.
"""
from __future__ import annotations

import inspect
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
P_FIXTURE = REPO / "tests" / "agent" / "fixtures" / "app_p" / "clockbot.yaml"
SANDBOX_FILE = REPO / "sandbox" / "clockbot.yaml"
T0 = 1_800_000_000.0

P_SERVICE = "victoriametrics"
P_ACTION = "restart_victoriametrics"
P_WORDS = "restart victoriametrics"
P_ALLOW = f"python tools/setup.py allow {P_ACTION} ask"

# The words of the demo shop that must not appear on a page about app P (map section 5: "sandbox words").
SANDBOX_WORDS = ("shop", "payments", "slo", "degraded mode", "degraded_mode", "colour", "color", "router", "flags",
                 "ledger", "checkout", "recommendations", "switch traffic back", "blue", "green", "client metrics",
                 "restart_service", "set_flag", "log_level", "flag_differs", "active_liveness")


def has_word(text: str, word: str) -> bool:
    return re.search(r"(?<![A-Za-z0-9_-])" + re.escape(word) + r"(?![A-Za-z0-9_-])", text, re.I) is not None


def sandbox_words_in(text: str) -> list[str]:
    return [w for w in SANDBOX_WORDS if has_word(text, w)]


# ---- app P's file, and the copies a test needs ------------------------------------------------------------
_RESTART_VM = '"restart_victoriametrics": {verb: "restart", targets: ["victoriametrics"], mode: "watch", budget: "2/h"}'
_VM_STATELESS = ('    health: "http://victoriametrics:8428/health"\n'
                 '    # stateless: true   # <- only you can say this; until then restart stops at ask\n')


PAUSE_ID, RESUME_ID = "pause_vmagent", "resume_vmagent"
_SWITCH = """  "pause_vmagent":
    verb: "set_switch"
    targets: ["vmagent"]
    mode: "auto"
    budget: "4/h"
{degrades}    reversible: true
    undo: "resume_vmagent"
    http: {{method: "POST", url: "http://vmagent:8429/-/pause", body: {{}}}}
    when: [{{reading: "victoriametrics.up", op: "==", value: 0}}]
  "resume_vmagent":
    verb: "set_switch"
    targets: ["vmagent"]
    mode: "watch"
    reversible: true
    undo: "pause_vmagent"
    http: {{method: "POST", url: "http://vmagent:8429/-/resume", body: {{}}}}
    when: [{{reading: "vmagent.up", op: "==", value: 1}}]
"""


def p_text(mode: str | None = None, stateless: bool = False, impact: bool = True, cause: str | None = None,
           aka: list[str] | None = None, switch: str | None = None) -> str:
    """P's file as `init` wrote it, with only the named lines changed: the restart action's mode, the line that
    says victoriametrics is stateless (needed before `auto`), or the impact block taken out."""
    t = P_FIXTURE.read_text(encoding="utf-8")
    if mode:
        assert _RESTART_VM in t
        t = t.replace(_RESTART_VM, _RESTART_VM.replace('mode: "watch"', f'mode: "{mode}"'))
    if stateless:
        assert _VM_STATELESS in t
        t = t.replace(_VM_STATELESS, _VM_STATELESS.split("\n")[0] + "\n    stateless: true\n")
    if cause:  # part 7's loader (G7): the owner's own label for what the restart of victoriametrics fixes
        line = next(x for x in t.splitlines() if x.lstrip().startswith('"restart_victoriametrics"'))
        t = t.replace(line, line[:-1] + ', cause: "%s"}' % cause)
    if aka:  # G14: other names people use for victoriametrics
        health = '    health: "http://victoriametrics:8428/health"' + chr(10)
        assert health in t
        t = t.replace(health, health + "    aka: [%s]" % ", ".join('"%s"' % a for a in aka) + chr(10))
    if switch:  # G9: a switch that runs vmagent reduced; "degrades" marks it, "plain" is the same action unmarked
        assert switch in ("degrades", "plain")
        marker = "  # restart stops at ask until service vmalert"
        assert marker in t
        t = t.replace(marker, _SWITCH.format(degrades="    degrades: true" + chr(10) if switch == "degrades" else "")
                      + marker, 1)
    if not impact:
        t, n = re.subn(r"(?ms)^impact:.*?(?=^alerts:)", "", t)
        assert n == 1
    return t


def p_profile(tmp_path: Path, **kw):
    from clockbot.profile import load
    path = Path(tmp_path) / "clockbot.yaml"
    path.write_text(p_text(**kw), encoding="utf-8", newline="\n")
    return load(path)


def sandbox_profile():
    from clockbot.profile import load
    return load(SANDBOX_FILE)


def view_of(profile):
    """The app view for a loaded profile, or None while lane R's `profile_view` or lane A's `AppView` is missing."""
    try:
        from clockbot.agent.appview import AppView
        from clockbot.opsapi.agentview import profile_view
    except ImportError:
        return None
    return AppView(profile_view(profile))


def build_report(events: list[dict], view, iid: str = "inc-x"):
    """`report.build`, with the view passed when the signature takes one (see assumption 2)."""
    from clockbot.agent import report as rep
    if "view" in inspect.signature(rep.build).parameters:
        return rep.build(iid, events, view=view)
    return rep.build(iid, events)


# ---- audit events -----------------------------------------------------------------------------------------
def ev(seq: int, type_: str, **data) -> dict:
    return {"seq": seq, "ts": T0 + seq * 5.0, "type": type_, "data": data}


def alert(name: str, service: str, **extra) -> dict:
    return {"alertname": name, "status": "firing", "fingerprint": f"fp-{name}-{service}", "service": service,
            "labels": {"alertname": name, "rule": name, "target": service, "service": service, "severity": "page"},
            "starts_at": "2027-01-15T08:00:00Z", **extra}


def check(name: str, state: str, detail: str, source: str = "readings", reading: str | None = None,
          kind: str | None = None, value=None) -> dict:
    return {"name": name, "state": state, "detail": detail, "source": source, "reading": reading,
            "source_kind": kind, "value": value}


def line(reading: str, value, kind: str = "probe") -> dict:
    return {"text": f"{reading} {value:g}" if isinstance(value, (int, float)) else f"{reading} {value}",
            "kinds": [kind]}


def service_item(service: str, lines: list[dict], status: str = "ok", error: str = "") -> dict:
    item = {"source": "readings", "title": service, "service": service, "status": status, "trust": "TRUSTED",
            "data": {"lines": lines}}
    if error:
        item["error"] = error
    return item


def p_items(memory: float = 0.41, up: float = 0.0, failed_logs: bool = False) -> list[dict]:
    """The evidence bundle for ServiceDown on victoriametrics: its readings, the oplog, alerts, runbook, logs."""
    logs = {"source": "logs", "title": P_SERVICE, "status": "ok", "trust": "UNTRUSTED", "text": "level=info msg=started"}
    if failed_logs:
        logs = {"source": "logs", "title": P_SERVICE, "status": "failed", "trust": "UNTRUSTED",
                "error": "connection refused"}
    return [service_item(P_SERVICE, [line(f"{P_SERVICE}.up", up), line(f"{P_SERVICE}.memory_ratio", memory, "runtime"),
                                     line(f"{P_SERVICE}.starts_10m", 0, "runtime")]),
            service_item("vmagent", [line("vmagent.up", 1)]),
            {"source": "oplog", "title": "oplog", "status": "ok", "trust": "TRUSTED", "text": "no ops in the last hour"},
            {"source": "alerts", "title": "alerts", "status": "ok", "trust": "TRUSTED", "text": "ServiceDown firing"},
            {"source": "runbook", "title": "ServiceDown", "status": "ok", "trust": "TRUSTED",
             "text": f"{P_ACTION}: restart"}, logs]


def restart_outcome(trigger_reading: str = f"{P_SERVICE}.up", trigger_detail: str = f"{P_SERVICE} is down",
                    trigger_kind: str = "probe", state: str = "met", with_kinds: bool = True,
                    action: str = P_ACTION, service: str = P_SERVICE) -> dict:
    def k(kind):
        return kind if with_kinds else None

    def r(name):
        return name if with_kinds else None
    checks = [check("runbook_allows", state, "listed in the runbook", "alertmanager+runbooks"),
              check("target_resolves", "met", f"{service} resolves on its platform", "driver", None, k("driver")),
              check("trigger", state, trigger_detail, "readings", r(trigger_reading), k(trigger_kind), [trigger_detail]),
              check("not_crash_looping", "met", f"fewer than 3 starts in 10 minutes ({service}.starts_10m is 0)",
                    "readings", r(f"{service}.starts_10m"), k("runtime"), 0),
              check("dependencies_healthy", "met", f"{service} declares no dependency", "readings"),
              check("platform_idle", "met", f"the platform is not changing {service}", "driver", None, k("driver"))]
    return {"op": action, "params": {"service": service}, "state": state, "checks": checks, "lockdown": False,
            "would_run": state == "met"}


P_SERVICES = ("alertmanager", "grafana", "victoriametrics", "vmagent", "vmalert")


def impact_none(names=P_SERVICES) -> dict:
    return {"state": "none", "errors": [],
            "lines": [{"reading": f"{n}.up", "op": "==", "value": 1, "actual": 1.0, "ok": True} for n in names]}


def impact_down(down: str = P_SERVICE) -> dict:
    return {"state": "impact", "errors": [],
            "lines": [{"reading": f"{n}.up", "op": "==", "value": 1, "actual": 0.0 if n == down else 1.0,
                       "ok": n != down} for n in P_SERVICES]}


IMPACT_UNKNOWN = {"state": "unknown", "lines": [], "errors": ["this app declares no impact lines"]}


def p_incident(*, outcome: str = "RESOLVED", outcomes: list[dict] | None = None, items: list[dict] | None = None,
               impact: dict | None = None, words: bool = True, op_status: str = "done", verified: bool = True,
               reason: str = "", extra_evidence: list[list[dict]] = (), tail: list[tuple] = (),
               service: str = P_SERVICE, mode: str = "RULES", ran: bool | None = None, op: str | None = None) -> list[dict]:
    """One incident on P as the agent's audit log holds it: ServiceDown on `service`, a restart, a verify."""
    action = op or f"restart_{service}"  # `op`: another action of P's file (a switch), run with no params
    run_params = {"service": service} if op is None else {}
    run_words = f"restart {service}" if op is None else f"switch {op} on"
    outcomes = [restart_outcome(action=action, service=service, trigger_reading=f"{service}.up",
                                trigger_detail=f"{service} is down")] if outcomes is None else outcomes
    if op is not None and outcomes and outcomes[0]["op"] == action:
        outcomes[0]["params"] = {}
    items = p_items() if items is None else items
    impact = impact_none() if impact is None and outcome == "RESOLVED" else impact
    ran = outcome in ("RESOLVED", "HOLDING") if ran is None else ran
    seq = iter(range(100))
    events = [ev(next(seq), "incident_opened", alerts=[alert("ServiceDown", service)], mode=mode, onset_ts=T0 - 10)]
    events.append(ev(next(seq), "evidence", items=items, called=sorted({i["source"] for i in items})))
    for more in extra_evidence:
        events.append(ev(next(seq), "evidence", items=more, called=sorted({i["source"] for i in more})))
    events.append(ev(next(seq), "decision", kind="ACT" if ran else outcome, reason=reason or f"restart {service}",
                     outcomes=outcomes, impact=impact))
    if ran:
        data = {"op": action, "params": run_params, "status": op_status}
        if words:
            data["words"] = run_words
        events.append(ev(next(seq), "op_result", **data))
    if verified and ran and op_status == "done":
        events.append(ev(next(seq), "verify_result", status="RECOVERED", reason="every recovery line held for 20 s",
                         last={"reads": [{"reading": f"{service}.up", "query": f"{service}.up", "op": "==",
                                          "value": 1.0, "kind": "probe"}]}))
    for type_, data in tail:
        events.append(ev(next(seq), type_, **data))
    events.append(ev(next(seq), "outcome", outcome=outcome, reason=reason or "done"))
    return events


# ---- a stand-in ops API for the readers of app P (intake) --------------------------------------------------
class PFakeOps:
    """What a profile-mode ops API answers to the agent's reads (contract section 9, map G1/G3/G5), for P.
    `readings` maps reading id -> number or None (not checked). Every name asked for is logged in `asked`."""

    def __init__(self, readings: dict | None = None, firing: list | None = None):
        self.values = {f"{s}.up": 1.0 for s in P_SERVICES}
        self.values.update({f"{s}.latency_s": 0.02 for s in P_SERVICES})
        self.values.update(readings or {})
        self.firing = firing or []
        self.asked: list[str] = []
        self.down: set[str] = set()

    async def readings(self, names, range_s: int = 0):
        from clockbot.agent.opsclient import SourceDown
        if "readings" in self.down:
            raise SourceDown("readings", "connection refused")
        out = {}
        for n in names:
            self.asked.append(n)
            v = self.values.get(n)
            out[n] = ({"name": n, "value": v, "state": "ok", "source": "probe", "trust": "TRUSTED", "why": None}
                      if v is not None else
                      {"name": n, "value": None, "state": "not_checked", "source": "probe", "trust": "TRUSTED",
                       "why": "no answer"})
        return out

    async def alerts(self):
        return {"firing": list(self.firing), "recently_resolved": []}

    async def state(self):
        return {"lockdown": {"locked": False, "at": None}}

    async def services(self):
        return {"services": [{"service": s, "state": {}, "probe": {"ok": self.values.get(f"{s}.up") == 1.0},
                              "resolved": None}
                             for s in P_SERVICES]}

    async def probe(self, service):
        self.asked.append(f"probe:{service}")
        return {"ok": self.values.get(f"{service}.up") == 1.0, "status": 200, "latency_ms": 3.0}

    # The legacy read routes do not exist in profile mode: the real ops API answers 404, which the client raises as
    # SourceDown. An agent or reader that still asks for them on P gets this, and the ask is logged.
    async def flags(self):
        from clockbot.agent.opsclient import SourceDown
        self.asked.append("flags")
        raise SourceDown("flags", "status 404")

    async def metric(self, name, color=None, range_s=0):
        from clockbot.agent.opsclient import SourceDown
        self.asked.append(f"metric:{name}")
        raise SourceDown("metrics", "status 404")
