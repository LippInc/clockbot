"""`oncall`: the human's command line. Run it as `docker compose run --rm oncall <command>`.

It sits on the internal ops network next to the agent, holds no agent key and no approval token, and reads the
agent's run records read-only. What it can do:

  status                     the lockdown state, the running op, pending approvals, the latest pages, the agent
  incidents                  the latest incidents and how each one ended
  kill [--reason TEXT]       the kill switch: stops the running op, denies pending approvals, locks every change
                             (no token: stopping is never locked away)
  unlock                     lifts the lockdown (asks for the approval token)
  approve ID / deny ID       answers a pending approval request (asks for the approval token)
  replay INCIDENT            the incident's timeline, rebuilt from its audit log after checking the chain
  verify INCIDENT|FILE       checks the audit chain (and the ops API's anchors, which the agent cannot rewrite);
                             exit 1 and the first bad line when anything was changed, removed or cut short
  check --live               the running ops API proves the setup once, read-only (asks for the approval token)
  check --test-alert SERVICE one marked test alert, then the incident report it gave (asks for the approval token)

The token is typed at a hidden prompt, or read from stdin with --token-stdin; it is never a command-line
argument, so it stays out of shell history and process lists. Audit text can come from logs and alerts, so every
string is printed with control characters removed (no terminal escape tricks).
"""
from __future__ import annotations

import argparse
import getpass as _getpass
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable, TextIO

import httpx

from clockbot.agent.audit import read_events, verify
from clockbot.killwait import kill_timeout

INCIDENT_ID = re.compile(r"^inc-[a-z0-9-]{1,60}$")
APPROVAL_ID = re.compile(r"^ap-[0-9a-f]{8}$")
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f‪-‮⁦-⁩]")
EXIT_OK, EXIT_BAD, EXIT_USAGE, EXIT_UNREACHABLE = 0, 1, 2, 3


class Fail(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def clean(value: Any, limit: int = 400) -> str:
    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True, ensure_ascii=False)
    text = CONTROL.sub("?", text.replace("\n", " ").replace("\t", " "))
    return text if len(text) <= limit else text[: limit - 3] + "..."


def num(value: Any) -> str:
    if isinstance(value, float):
        return f"{value:.3f}".rstrip("0").rstrip(".") or "0"
    return clean(value, 30)


def clock(ts: Any) -> str:
    try:
        return time.strftime("%H:%M:%S", time.gmtime(float(ts))) + "Z"
    except (TypeError, ValueError, OverflowError, OSError):
        return "?"


def num_ts(ts: Any, default: float = 0.0) -> float:
    """The event's time as a number, or a fallback when it is missing, null, not a number or out of range (as clock() shows '?')."""
    try:
        return float(ts)
    except (TypeError, ValueError, OverflowError, OSError):
        return default


def params_text(params: Any) -> str:
    if not isinstance(params, dict) or not params:
        return ""
    return " " + " ".join(f"{clean(k, 40)}={clean(v, 80)}" for k, v in sorted(params.items()))


def describe(ev: dict) -> str:
    """One line a person can read for one audit event."""
    t, d = ev.get("type", "?"), ev.get("data") or {}
    if not isinstance(d, dict):
        return f"{clean(t, 40)}: {clean(d)}"
    if t == "incident_opened":
        names = ", ".join(clean(a.get("alertname"), 80) for a in d.get("alerts") or [] if isinstance(a, dict))
        return f"incident opened on {names or 'no alert'} (mode {clean(d.get('mode'), 20)})"
    if t == "evidence":
        n = len(d.get("items") or [])
        sources = sorted({clean(c, 30) for c in d.get("called") or []})
        what = "re-read the evidence after the fix" if d.get("fresh_after_fix") else "gathered evidence"
        return f"{what}: {n} items from {', '.join(sources)}"
    if t == "start_state":
        bad = [r for r in d.get("reads") or [] if isinstance(r, dict) and r.get("state") != "pass"]
        detail = "; ".join(f"{clean(r.get('reading') or r.get('query'), 60)} {num(r.get('value'))} (needs "
                           f"{clean(r.get('op'), 4)} {num(r.get('threshold'))})" for r in bad)
        service = clean(d.get("service"), 60) if d.get("service") else ""
        resolved = d.get("resolved") if isinstance(d.get("resolved"), dict) else {}
        member = resolved.get(d.get("service")) if d.get("service") else None
        where = (f" on {service}" if service else "") + (f" (serving {clean(member, 60)})" if member else "")
        return f"app state {clean(d.get('state'), 20)}{where}" + (f": {detail}" if detail else "")
    if t == "decision":
        return f"decided {clean(d.get('kind'), 30)}: {clean(d.get('reason'))}"
    if t == "op_result":
        extra = d.get("error") or d.get("reason") or d.get("detail")
        return (f"ran {clean(d.get('op'), 40)}{params_text(d.get('params'))}: {clean(d.get('status'), 30)}"
                + (f" ({clean(extra)})" if extra else ""))
    if t == "verify_result":
        return f"verification {clean(d.get('status'), 30)}: {clean(d.get('reason'))} ({clean(d.get('polls'), 10)} reads)"
    if t == "outcome":
        return f"OUTCOME {clean(d.get('outcome'), 30)}: {clean(d.get('reason'))}"
    if t == "page":
        return f"paged a human ({clean(d.get('kind'), 30)}): {clean(d.get('status'), 30)}"
    if t == "approval_requested":
        return f"asked for approval to run {clean(d.get('op'), 40)}{params_text(d.get('params'))} ({clean(d.get('approval_id'), 20)})"
    if t == "approval_decided":
        return f"approval {clean(d.get('approval_id'), 20)}: {clean(d.get('status'), 20)} by {clean(d.get('by'), 60)}"
    if t == "killed":
        return f"KILLED by {clean(d.get('by'), 60)} during {clean(d.get('step'), 40)}"
    if t == "error":
        return f"internal error at {clean(d.get('where'), 40)}: {clean(d.get('error'))}"
    if t == "cap_hit":
        return f"cap hit: {clean(d.get('cap'), 40)} ({clean(d.get('detail'), 80)}) at {clean(d.get('step'), 40)}"
    if t == "holding":
        return f"holding until {clean(d.get('until'))}"
    if t == "resolved_alert":
        return f"alert resolved: {clean(d.get('alertname'), 80)}"
    if t == "alert_refired":
        return f"alert fired again: {clean(d.get('alertname'), 80)}"
    if t == "seen_before":
        return f"seen before: {clean(d.get('line'))}"
    return f"{clean(t, 40)}: {clean(d)}"


class Oncall:
    def __init__(self, http: httpx.Client, ops: str, agent: str, runs: Path, out: TextIO, stdin: TextIO,
                 ask_token: Callable[[str], str]):
        self.http, self.ops, self.agent, self.runs = http, ops.rstrip("/"), agent.rstrip("/"), runs
        self.out, self.stdin, self.ask_token = out, stdin, ask_token

    def say(self, line: str = "") -> None:
        print(line, file=self.out)

    # ---- HTTP -----------------------------------------------------------------------------
    def call(self, method: str, url: str, **kw) -> httpx.Response:
        try:
            return self.http.request(method, url, **kw)
        except httpx.HTTPError as exc:
            raise Fail(EXIT_UNREACHABLE, f"cannot reach {url.split('/v1')[0]}: {type(exc).__name__}")

    def get_json(self, url: str) -> dict:
        r = self.call("GET", url)
        if r.status_code != 200:
            raise Fail(EXIT_BAD, f"{url} answered {r.status_code}: {clean(r.text, 200)}")
        return r.json()

    def token(self, from_stdin: bool) -> str:
        tok = (self.stdin.readline() if from_stdin else self.ask_token("Approval token: ")).strip()
        if not tok:
            raise Fail(EXIT_USAGE, "no token given; nothing was sent")
        return tok

    # ---- commands -------------------------------------------------------------------------
    def status(self, _args) -> int:
        state = self.get_json(f"{self.ops}/v1/state")
        lock = state.get("lockdown") or {}
        locked = lock.get("locked") if isinstance(lock, dict) else bool(lock)
        self.say(f"lockdown: {'ON' if locked else 'off'}" + (f" ({clean(lock.get('reason'), 120)}, by {clean(lock.get('by'), 60)})"
                                                             if locked and isinstance(lock, dict) else ""))
        job = state.get("running_job")
        self.say(f"running op: {clean(job.get('op'), 40)} ({clean(job.get('job_id'), 30)})" if job else "running op: none")
        pending = self.get_json(f"{self.ops}/v1/approvals").get("pending", [])
        self.say(f"pending approvals: {len(pending)}")
        for a in pending:
            left = max(0, int(float(a.get("expires_at", 0)) - time.time()))
            self.say(f"  {clean(a.get('id'), 20)}  {clean(a.get('op'), 40)}{params_text(a.get('params'))}  "
                     f"incident {clean(a.get('incident_id'), 70)}  {left} s left")
            if a.get("question"):
                self.say(f"    {clean(a.get('question'))}")
        pages = self.get_json(f"{self.ops}/v1/pages").get("pages", [])[:3]
        self.say(f"latest pages: {len(pages)}" if pages else "latest pages: none")
        for p in pages:
            self.say(f"  {clock(p.get('ts'))}  {clean(p.get('kind'), 20)}  incident {clean(p.get('incident_id'), 70)}")
        try:
            agent = self.get_json(f"{self.agent}/health")
            self.say(f"agent: up, mode {clean(agent.get('mode'), 20)}")
        except Fail as exc:
            self.say(f"agent: DOWN ({exc})")
        return EXIT_OK

    def incidents(self, args) -> int:
        folders = sorted((p for p in self.runs.glob("inc-*") if p.is_dir() and INCIDENT_ID.match(p.name)),
                         reverse=True)[: args.last]
        if not folders:
            self.say(f"no incidents in {self.runs}")
            return EXIT_OK
        for f in folders:
            outcome = "open"
            path = f / "audit.jsonl"
            try:
                for ev in read_events(path):
                    if ev.get("type") == "outcome":
                        outcome = clean((ev.get("data") or {}).get("outcome"), 30)
            except (OSError, ValueError):
                outcome = "unreadable"
            self.say(f"{f.name}  {outcome}")
        return EXIT_OK

    def kill(self, args) -> int:
        try:  # the answer waits for the running step to stop: ask how long that can take (killwait.py)
            state = self.http.get(f"{self.ops}/v1/state", timeout=5.0).json()
        except (httpx.HTTPError, ValueError):
            state = None
        r = self.call("POST", f"{self.ops}/v1/kill", json={"by": "oncall", "reason": args.reason or "oncall kill"},
                      timeout=kill_timeout(state))
        if r.status_code != 200:
            raise Fail(EXIT_BAD, f"kill answered {r.status_code}: {clean(r.text, 200)}")
        body = r.json()
        self.say(f"KILLED: every change is locked; cancelled {clean(body.get('cancelled'), 200)}. "
                 "`oncall unlock` lifts it (token required).")
        return EXIT_OK

    def unlock(self, args) -> int:
        tok = self.token(args.token_stdin)
        r = self.call("POST", f"{self.ops}/v1/unlock", json={"by": "oncall"}, headers={"X-Approval-Token": tok})
        if r.status_code == 401:
            raise Fail(EXIT_BAD, "refused: wrong approval token")
        if r.status_code != 200:
            raise Fail(EXIT_BAD, f"unlock answered {r.status_code}: {clean(r.text, 200)}")
        self.say("unlocked: changes are allowed again")
        return EXIT_OK

    def decide(self, args) -> int:
        if not APPROVAL_ID.match(args.approval):
            raise Fail(EXIT_USAGE, f"not an approval id: {clean(args.approval, 40)} (they look like ap-1a2b3c4d)")
        a = self.get_json(f"{self.ops}/v1/approvals/{args.approval}")
        self.say(f"{clean(a.get('id'), 20)}: {clean(a.get('op'), 40)}{params_text(a.get('params'))} for incident "
                 f"{clean(a.get('incident_id'), 70)} ({clean(a.get('status'), 20)})")
        if a.get("question"):
            self.say(f"  {clean(a.get('question'))}")
        if a.get("status") != "pending":
            raise Fail(EXIT_BAD, f"not pending any more ({clean(a.get('status'), 20)}); nothing was sent")
        tok = self.token(args.token_stdin)
        decision = "approve" if args.command == "approve" else "deny"
        r = self.call("POST", f"{self.ops}/v1/approvals/{args.approval}/decide", json={"decision": decision, "by": "oncall"},
                      headers={"X-Approval-Token": tok})
        if r.status_code == 401:
            raise Fail(EXIT_BAD, "refused: wrong approval token")
        if r.status_code != 200:
            raise Fail(EXIT_BAD, f"decide answered {r.status_code}: {clean(r.text, 200)}")
        self.say(f"{'approved' if decision == 'approve' else 'denied'}: the agent picks it up on its next check")
        return EXIT_OK

    def _audit_path(self, target: str) -> tuple[Path, str | None]:
        if INCIDENT_ID.match(target):
            return self.runs / target / "audit.jsonl", target
        if target.endswith(".jsonl") or "/" in target or "\\" in target:
            p = Path(target)
            iid = p.parent.name if INCIDENT_ID.match(p.parent.name) else None
            return p, iid
        raise Fail(EXIT_USAGE, f"not an incident id or an audit file: {clean(target, 80)}")

    def _anchors(self, iid: str | None) -> tuple[list[dict] | None, str]:
        if not iid:
            return None, "anchors not checked (no incident id in the path)"
        try:
            rows = self.get_json(f"{self.ops}/v1/audit/anchors/{iid}").get("anchors", [])
        except Fail as exc:
            return None, f"anchors NOT checked ({exc}): a log cut short at the end would not be caught"
        return rows, f"{len(rows)} anchors from the ops API"

    def verify(self, args) -> int:
        path, iid = self._audit_path(args.target)
        anchors, note = self._anchors(iid)
        res = verify(path, anchors)
        if not res.ok:
            where = f" at line {res.bad_line}" if res.bad_line else ""
            self.say(f"BROKEN{where}: {clean(res.reason)}")
            return EXIT_BAD
        self.say(f"OK: {len(res.events)} events, the chain is intact; {note}" + (", all match" if anchors else ""))
        return EXIT_OK

    def replay(self, args) -> int:
        path, iid = self._audit_path(args.target)
        anchors, note = self._anchors(iid)
        res = verify(path, anchors)
        if not res.ok and not args.anyway:
            where = f" at line {res.bad_line}" if res.bad_line else ""
            self.say(f"BROKEN{where}: {clean(res.reason)}")
            self.say("not replaying a log that fails its check; --anyway shows the lines before the break")
            return EXIT_BAD
        events = res.events
        self.say(f"{iid or path.name}: {len(events)} events, " + ("chain intact; " + note if res.ok else
                                                                   f"chain BROKEN at line {res.bad_line}: {clean(res.reason)}"))
        if not events:
            return EXIT_OK if res.ok else EXIT_BAD
        t0 = num_ts(events[0].get("ts"))
        for ev in events:
            dt = num_ts(ev.get("ts"), t0) - t0
            self.say(f"{clock(ev.get('ts'))} +{dt:6.1f}s  {describe(ev)}")
        return EXIT_OK if res.ok else EXIT_BAD


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="oncall", description="Clockbot's command line for the human on call.")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="lockdown, running op, pending approvals, latest pages, the agent")
    s = sub.add_parser("incidents", help="the latest incidents and how each ended")
    s.add_argument("--last", type=int, default=15)
    s = sub.add_parser("kill", help="stop everything now (no token needed)")
    s.add_argument("--reason", default="")
    s = sub.add_parser("unlock", help="lift the lockdown (asks for the approval token)")
    s.add_argument("--token-stdin", action="store_true", help="read the token from stdin instead of a prompt")
    for name in ("approve", "deny"):
        s = sub.add_parser(name, help=f"{name} a pending approval request (asks for the approval token)")
        s.add_argument("approval")
        s.add_argument("--token-stdin", action="store_true", help="read the token from stdin instead of a prompt")
    s = sub.add_parser("replay", help="an incident's timeline, rebuilt from its checked audit log")
    s.add_argument("target", help="an incident id (inc-...) or a path to an audit.jsonl")
    s.add_argument("--anyway", action="store_true", help="show the events before a broken line")
    s = sub.add_parser("verify", help="check an incident's audit chain and anchors")
    s.add_argument("target", help="an incident id (inc-...) or a path to an audit.jsonl")
    sub.add_parser("check", add_help=False, help="check --live | --test-alert SERVICE: prove the setup on the running "
                   "Clockbot (clockbot/setup/live.py; asks for the approval token)")
    return p


def main(argv: list[str] | None = None, http: httpx.Client | None = None, out: TextIO | None = None,
         stdin: TextIO | None = None, ask_token: Callable[[str], str] | None = None) -> int:
    out = out or sys.stdout
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["check"]:  # its own parser: the setup check's flags, the same in tools/setup.py check
        from clockbot.setup import live
        return live.main(argv[1:], http=http, out=out, stdin=stdin, ask_token=ask_token, prog="oncall check")
    try:
        args = parser().parse_args(argv)
    except SystemExit as exc:
        return EXIT_OK if exc.code == 0 else EXIT_USAGE
    runs = Path(os.environ.get("RUNS_DIR", "/data/runs"))
    if not runs.exists() and Path("runs").exists():
        runs = Path("runs")  # run on the host from the repo folder
    tool = Oncall(http or httpx.Client(timeout=httpx.Timeout(5.0)), os.environ.get("OPS_URL", "http://opsapi:7000"),
                  os.environ.get("AGENT_URL", "http://agent:7100"), runs, out, stdin or sys.stdin,
                  ask_token or _getpass.getpass)
    handlers = {"status": tool.status, "incidents": tool.incidents, "kill": tool.kill, "unlock": tool.unlock,
                "approve": tool.decide, "deny": tool.decide, "replay": tool.replay, "verify": tool.verify}
    try:
        return handlers[args.command](args)
    except Fail as exc:
        print(f"oncall: {exc}", file=out)
        return exc.code


if __name__ == "__main__":
    sys.exit(main())
