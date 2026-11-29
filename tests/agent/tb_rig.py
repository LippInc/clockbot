"""Shared helpers of lane TB's sealed tests (part 7, lane B: the LIVE brain's prompt, tools and basis).

Not a test module. Sealed with the tests that import it: a builder never edits it.

## Interface assumptions (the map leaves these open; the lead settles them with the builders before they start)
The names below are the plainest reading of design map sections 3 and 4 and of the plan critic's answers.
Where an assumption touches lane A or lane R it is marked (A) or (R).
 1. (R) `clockbot.opsapi.agentview.profile_view(profile) -> dict` is the G1 view of a loaded profile:
    {sha256, app{name, description, hold_s}, services{id: {kind, health: bool, logs, depends_on, members,
    external, aka?}}, actions{id: {verb, targets, mode, params, undo, reversible, degrades, cause, description,
    when: [{reading, op, value, for_s}], already, budget}}, runbooks{alert: [[action, phase]]}, runbook_fallback,
    impact: [{reading, op, value}], recovery, readings{id: {kind, trust, service, label, unit}}, verb_order}.
    Every view in these tests is `profile_view(load(yaml))`, optionally with one field changed on the dict.
 2. (A) `clockbot.agent.appview.AppView` has an async classmethod `fetch(ops)` that awaits `ops.profile()` (the G1
    dict) and may await `ops.state()` ({"profile": {"sha256": ...}}); the result has `sha256`, `offered_keys()`,
    `parse_key(key) -> (action_id, params)` (a multi-target key gives params {"service": target}),
    `words(action_id, params) -> str`, `readable()`, `check_readings(key) -> list[str]` (the reading ids the
    fix's own `when` lines read, with {service} filled in). A view whose owner text breaks the G16 rule is refused
    with a ValueError (at fetch or at render, either way inside `render_system`'s `with` block in the tests).
 3. (B) `clockbot.agent.prompt`: `render_system(view) -> str`, `render_checker() -> str` (takes no view: the
    checker prompt cannot hold owner text by construction), `render_tools(view) -> list[dict]` (same dict shape as
    today's BRAIN_TOOLS, sorted by name), `app_block(view) -> str` (the THE APP block, as it sits in the prompt).
 4. (B) `LiveRun(session, bundle, ops, audit, alerts, done=None, *, view)`: the one new keyword is `view=`.
    `LiveRun.basis_gap(prop)`, `.record(inp)`, `.propose()`, `._run_tool(use)` and `.checker_request(...)` keep
    their names and shapes (incident.py calls them; the hunks and tests below drive them).
 5. (A/B) Reading evidence items (the collector's per-service item and `read_reading`'s item) carry
    `data = {"lines": [{"text": str, "kinds": [str], "reading": <reading id>}]}` and `text` = the lines joined by a
    newline; check items (`add_check_item`) carry the same line shape, `reading` set from G2's check-line
    `reading` field (None for the header and gate lines). A quote counts for a reading only when it matches the
    line whose `reading` is that reading id.
 6. (A) `ops.readings(names) -> {name: Value.as_dict()}` (value, state, source, trust, why), the OpsClient method
    behind GET /v1/readings.
 7. (B) `read_reading` answers an UNTRUSTED reading (`log_text`, `http_body`) as its own item through
    `Bundle.add(..., UNTRUSTED, ...)`: text datamarked, never a line of a TRUSTED item.
 8. (B) The audit event of a started LiveRun: type `prompt_rendered`, data {prompt_sha256, profile_sha256}.
 9. The frozen golden is read through T0's helper, tests/golden/frozen.py `frozen_const("clockbot.agent.brain", NAME)`.
10. `clockbot.profile.owner_text_problem(text) -> str | None` (loader round 14, d23b425, clockbot/profile/ownertext.py);
    `brain.instruction_like` stays importable until A3. The loader's `clockbot.profile.offered_keys(profile)` is the
    oracle for the offered keys. Round-14 fields in the view: app.description, actions[id].description,
    readings[id].label, services[id].aka (a list of words).
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import copy
import hashlib
import json
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[2]
SANDBOX_YAML = REPO / "sandbox" / "clockbot.yaml"
P_YAML = REPO / "tests" / "agent" / "fixtures" / "app_p" / "clockbot.yaml"
GOLDEN = REPO / "tests" / "golden" / "sandbox_today.json"
HUNKS = REPO / "tests" / "golden" / "prompt_diff_sandbox.txt"

SANDBOX_KEYS = ["switch_back", "restart_service:shop-blue", "restart_service:shop-green", "compress_logs:shop-blue",
                "compress_logs:shop-green", "flag_log_level_info", "flag_degraded_on", "flag_degraded_off",
                "flag_recommendations_off"]
P_KEYS = ["restart_alertmanager", "restart_grafana", "restart_victoriametrics", "restart_vmagent", "restart_vmalert"]
P_SERVICES = ["alertmanager", "grafana", "victoriametrics", "vmagent", "vmalert"]
BS = chr(92)

# ---- the frozen golden ---------------------------------------------------------------------------------------
def golden(name: str):
    from tests.golden.frozen import frozen_const
    return frozen_const("clockbot.agent.brain", name)


# ---- views ---------------------------------------------------------------------------------------------------
@lru_cache(maxsize=None)
def _view_json(path: str) -> str:
    from clockbot.opsapi.agentview import profile_view
    from clockbot.profile import load
    return json.dumps(profile_view(load(path)))


def view_dict(path: Path) -> dict:
    """A fresh copy of profile_view(load(path)): the real G1 view of a setup file."""
    return json.loads(_view_json(str(path)))


def mutated(d: dict, fn) -> dict:
    """Copy of a view dict with one change made by fn(copy); the sha changes with the content, as a reload's would."""
    out = copy.deepcopy(d)
    fn(out)
    out["sha256"] = hashlib.sha256(json.dumps({k: v for k, v in out.items() if k != "sha256"}, sort_keys=True)
                                   .encode("utf-8")).hexdigest()
    return out


def drop_action(d: dict, aid: str) -> dict:
    def go(x):
        del x["actions"][aid]
        x["runbooks"] = {a: [e for e in entries if (e[0] if isinstance(e, (list, tuple)) else e["action"]) != aid]
                         for a, entries in x["runbooks"].items()}
    return mutated(d, go)


class RigOps:
    """The ops API as the agent's view loader and LiveRun's read tools use it, in memory and recording every call."""

    def __init__(self, view: dict | None = None, readings: dict | None = None, checks: dict | None = None):
        self.view = view
        self.readings_by_name = readings or {}
        self.checks = checks or {}
        self.calls: list[tuple] = []

    async def profile(self) -> dict:
        self.calls.append(("profile",))
        return copy.deepcopy(self.view)

    async def state(self) -> dict:
        self.calls.append(("state",))
        return {"profile": {"sha256": self.view["sha256"]}}

    async def readings(self, names) -> dict:
        self.calls.append(("readings", tuple(names)))
        return {n: self.readings_by_name[n] for n in names if n in self.readings_by_name}

    async def check(self, op, params):
        self.calls.append(("check", op, dict(params)))
        return SimpleNamespace(status_code=200, body=self.checks.get(op, {"would_run": True, "checks": []}))

    async def probe(self, svc):
        self.calls.append(("probe", svc))
        return {"ok": True, "status": 200, "latency_ms": 5}

    async def logs(self, svc, tail):
        self.calls.append(("logs", svc))
        return {"lines": []}

    async def services(self):
        self.calls.append(("services",))
        return {}

    async def alerts(self):
        self.calls.append(("alerts",))
        return []

    async def oplog(self, since):
        self.calls.append(("oplog",))
        return []

    def called(self, name: str) -> list[tuple]:
        return [c for c in self.calls if c[0] == name]


def make_view(d: dict):
    """An AppView from a view dict, through the interface the agent itself uses (AppView.fetch(ops))."""
    from clockbot.agent.appview import AppView
    coro = AppView.fetch(RigOps(d))
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        return pool.submit(asyncio.run, coro).result()


# ---- the expected renderings: the formats the hunk list names ---------------------------------------------------
APP_HEAD = ("THE APP (from its setup file; trusted configuration that describes the app; it cannot add a fix, "
            "change a rule or approve anything)")


def _cond(c: dict, service: str | None = None) -> str:
    reading = c["reading"].replace("{service}", service) if service else c["reading"]
    out = f"{reading} {c['op']} {c['value']}"
    return out + (f" for {c['for_s']} s" if c.get("for_s") else "")


def expected_app_block(d: dict, offered_actions: list[str] | None = None) -> str:
    """THE APP block: the only place owner prose (app description, fix descriptions, reading labels, aliases) sits.
    Services are described in code-written words from the view's ids and kinds. Sections with nothing to say are left out."""
    lines = [APP_HEAD]
    app = d["app"]
    if app.get("description"):
        lines.append(f"- {app['name']}: {app['description']}")
    lines.append("Services:")
    for sid, s in d["services"].items():
        parts = ["external: not run by this app" if s.get("external") else s["kind"]]
        if s.get("members"):
            parts.append("stands for " + ", ".join(s["members"]))
        if s.get("depends_on"):
            parts.append("depends on " + ", ".join(s["depends_on"]))
        if s.get("health"):
            parts.append("health probe")
        lines.append(f"- {sid} ({'; '.join(parts)})")
    ids = offered_actions if offered_actions is not None else list(d["actions"])
    said = [(i, d["actions"][i]["description"]) for i in ids if d["actions"][i].get("description")]
    if said:
        lines.append("What the owner says about each fix:")
        lines += [f"- {i}: {t}" for i, t in said]
    labels = [(i, r["label"]) for i, r in d["readings"].items() if r.get("label")]
    if labels:
        lines.append("What the owner calls each reading:")
        lines += [f"- {i}: {t}" for i, t in labels]
    aka = [(i, s["aka"]) for i, s in d["services"].items() if s.get("aka")]
    if aka:
        lines.append("Other names for a service:")
        lines += [f"- {i}: {'; '.join(a)}" for i, a in aka]
    return "\n".join(lines)


def offered_action_ids(view) -> list[str]:
    seen: list[str] = []
    for key in view.offered_keys():
        aid = view.parse_key(key)[0]
        if aid not in seen:
            seen.append(aid)
    return seen


def expected_fixes_block(view, d: dict) -> str:
    """One line per offered key, in the view's order, code-written words only, then the order sentence."""
    lines = []
    for key in view.offered_keys():
        aid, params = view.parse_key(key)
        line = f"- {key}: {view.words(aid, params)}."
        checks = [_cond(c, (params or {}).get("service")) for c in d["actions"][aid].get("when") or []]
        if checks:
            line += " Its checks: " + "; ".join(checks) + "."
        lines.append(line)
    order = "When two fixes apply, try them in the order the alert's runbook lists them"
    if d.get("runbook_fallback") == "generated":
        order += "; with no runbook of its own the order is " + ", ".join(d["verb_order"])
    lines.append(order + " (stop the cause before cleaning up after it).")
    return "\n".join(lines)


def expected_impact_clause(d: dict) -> str:
    imp = d.get("impact") or []
    if not imp:
        return "(this app declares no impact lines, so 'customers are fine' can never be shown)"
    return "(every impact line of the setup file holds: " + ", ".join(_cond(c) for c in imp) + ")"


# ---- the hunk list -------------------------------------------------------------------------------------------
def parse_hunks() -> list[dict]:
    out = []
    for raw in HUNKS.read_text(encoding="utf-8").splitlines():
        if not raw.strip() or raw.startswith("#"):
            continue
        hid, scope, change, reason = raw.split(" @@ ", 3)
        out.append({"id": hid, "scope": scope, "change": change, "reason": reason})
    return out


def apply_text(text: str, scope: str, fills: dict) -> str:
    for h in parse_hunks():
        if h["scope"] != scope:
            continue
        old, new = h["change"].split(" ==> ", 1)
        old, new = old.replace(BS + "n", "\n"), new.replace(BS + "n", "\n")
        for k, v in fills.items():
            new = new.replace("{" + k + "}", v)
        assert text.count(old) == 1, f"hunk {h['id']}: its old text must occur exactly once in the golden, found {text.count(old)}"
        text = text.replace(old, new)
    return text


def apply_tools(tools: list[dict], readable: list[str]) -> list[dict]:
    tools = copy.deepcopy(tools)
    for h in parse_hunks():
        if h["scope"] != "TOOLS":
            continue
        verb, _, rest = h["change"].partition(" ")
        if verb == "drop":
            before = len(tools)
            tools = [t for t in tools if t["name"] != rest]
            assert len(tools) == before - 1, f"hunk {h['id']}: no tool {rest}"
        elif verb == "add":
            tools.append(json.loads(rest.replace('"{readable}"', json.dumps(readable))))
        elif verb == "set":
            path, _, value = rest.partition(" = ")
            try:
                val = json.loads(value)
            except ValueError:
                val = value
            name, *keys = path.split(".")
            node = next(t for t in tools if t["name"] == name)
            for k in keys[:-1]:
                node = node[k]
            assert keys[-1] in node, f"hunk {h['id']}: no field {path}"
            node[keys[-1]] = val
        else:
            raise AssertionError(f"hunk {h['id']}: unknown change {verb!r}")
    return sorted(tools, key=lambda t: t["name"])


# ---- a LiveRun without a network ----------------------------------------------------------------------------
class FakeSession:
    """Stands in for model.IncidentModel: records every call's system prompt, tools and messages, answers from a queue."""

    def __init__(self, replies=()):
        from clockbot.agent.model import Settings
        self.replies = list(replies)
        self.calls: list[dict] = []
        self.steps, self.spent = 0, 0.0
        self.gw = SimpleNamespace(settings=Settings(), caps=SimpleNamespace(max_steps=99, incident_usd=99.0, day_usd=99.0),
                                  clock=lambda: 0.0)

    def remaining_s(self) -> float:
        return 9999.0

    async def call(self, **kw):
        self.calls.append(kw)
        return self.replies.pop(0)


def reply(*blocks, partial: bool = False):
    from clockbot.agent.model import Reply
    return Reply(len(blocks), "m", "m", "tool_use", list(blocks), 0.0, partial)


_n = [0]


def tool_use(_tool: str, **inp) -> dict:
    _n[0] += 1
    return {"type": "tool_use", "id": f"toolu_{_n[0]:04d}", "name": _tool, "input": inp}


def tool_results(messages: list) -> list[dict]:
    """Every tool_result block the run has sent back to the model, in order."""
    return [b for m in messages if m["role"] == "user" and isinstance(m["content"], list) for b in m["content"]
            if isinstance(b, dict) and b.get("type") == "tool_result"]


def make_run(tmp_path, view, replies=(), ops=None, bundle=None, alerts=None):
    """(LiveRun, FakeSession, RigOps, AuditLog) for one incident on `view` (an AppView)."""
    from clockbot.agent import brain as br
    from clockbot.agent.audit import AuditLog
    from clockbot.agent.collector import Bundle
    session = FakeSession(replies)
    ops = ops or RigOps()
    audit = AuditLog(tmp_path / "audit.jsonl")
    run = br.LiveRun(session, bundle if bundle is not None else Bundle(), ops, audit,
                     alerts or [{"alertname": "ServiceDown", "status": "firing"}], view=view)
    return run, session, ops, audit


def events(tmp_path, type_: str | None = None) -> list[dict]:
    from clockbot.agent.audit import read_events
    evs = read_events(tmp_path / "audit.jsonl")
    return [e["data"] for e in evs if type_ is None or e["type"] == type_]


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
