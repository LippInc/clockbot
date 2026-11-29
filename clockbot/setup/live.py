"""`check --live` and `check --test-alert <service>`: prove the setup against the running Clockbot.

    python tools/setup.py check --live                       host install (the ops API on 127.0.0.1:470)
    python tools/setup.py check --test-alert web
    docker compose -f deploy/docker/compose.yml run --rm oncall check --live            the Docker install
    docker compose -f deploy/docker/compose.yml run --rm oncall check --test-alert web

`--live` asks the running ops API to run, once and read-only, every check it can make from where it runs
(`clockbot/opsapi/setupcheck.py`): each driver's own check (the target exists, the credential can do the verb, the one
forbidden call is refused), each health probe, each reading's first read, each alert source's secret variable, the page
setup. It prints one line per item: `ok`, `PROBLEM` or `not checked`, the reason, and the one thing to change. Exit 1
when any line is a problem.

`--test-alert <service>` sends one test alert for that service into Clockbot's own alert path. The agent opens an
incident, reads the app, decides once with the rules table and writes a real report; the page goes out through the same
path a real incident's page takes. A test alert can never release a fix (`clockbot/alerts/testalert.py`). This command
then follows the incident on the agent and prints its report's headline and where the whole report is.

Both routes take the approval token (a human's key): typed at a hidden prompt, or read from stdin with
`--token-stdin`; never a command-line argument. `--ops-url` and `--agent-url` (or OPS_URL and AGENT_URL) say where
Clockbot runs; the defaults are the host install's ports, and the oncall container sets its own.
"""
from __future__ import annotations

import argparse
import getpass as _getpass
import os
import sys
import time
from typing import Any, Callable, TextIO

import httpx

from ..oncall import clean

HOST_OPS_URL = "http://127.0.0.1:470"      # the host install's ops API (deploy/host/README.md)
HOST_AGENT_URL = "http://127.0.0.1:7100"   # and its agent
EXIT_OK, EXIT_PROBLEM, EXIT_USAGE, EXIT_UNREACHABLE = 0, 1, 2, 3
CHECK_TIMEOUT_S = 120.0      # the ops API bounds the whole check at least 10 s under this (setupcheck.CHECK_BUDGET_S)
FOLLOW_S = 180.0             # how long --test-alert follows the incident before it says where to look
POLL_S = 2.0
LABEL = {"ok": "ok", "problem": "PROBLEM", "not_checked": "not checked", "accepted": "accepted"}


class Fail(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def parser(prog: str = "setup.py check") -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog=prog, description="Prove the setup against the running Clockbot (reads only; "
                                "--test-alert sends one marked test alert).")
    how = p.add_mutually_exclusive_group(required=True)
    how.add_argument("--live", action="store_true", help="ask the running ops API to run every setup check once")
    how.add_argument("--test-alert", metavar="SERVICE", help="send one test alert for SERVICE and follow its incident")
    p.add_argument("--ops-url", default=None, help=f"the ops API (default OPS_URL, else {HOST_OPS_URL})")
    p.add_argument("--agent-url", default=None, help=f"the agent (default AGENT_URL, else {HOST_AGENT_URL})")
    p.add_argument("--token-stdin", action="store_true", help="read the approval token from stdin instead of a prompt")
    p.add_argument("--wait", type=float, default=FOLLOW_S, help=f"seconds --test-alert follows the incident "
                   f"(default {FOLLOW_S:g})")
    return p


def row_line(row: dict) -> str:
    """One item: its state, what it is, the reason, and (not ok) the one thing to change."""
    state = LABEL.get(str(row.get("state")), clean(row.get("state"), 20))
    line = f"  {state:<11} {clean(row.get('item'), 120)}: {clean(row.get('detail'), 600)}"
    fix = row.get("fix")
    if fix and row.get("state") not in ("ok", "accepted"):
        line += f" -> change: {clean(fix, 400)}"
    return line


def check_lines(body: dict) -> tuple[list[str], bool]:
    """The printed answer of `--live`, and whether any line is a problem."""
    rows = [r for r in body.get("rows") or [] if isinstance(r, dict)]
    counts = {k: sum(1 for r in rows if r.get("state") == k) for k in LABEL}
    sha = clean(body.get("sha256"), 64)[:12]
    head = (f"live check of the setup file in force (sha256 {sha}...), run by the ops API from where it runs: "
            f"{counts['ok']} ok, {counts['problem']} problem, {counts['not_checked']} not checked"
            + (f", {counts['accepted']} accepted" if counts["accepted"] else ""))
    lines = [head] + [row_line(r) for r in rows]
    if counts["problem"]:
        lines.append("Fix each PROBLEM line, then run this check again. Nothing was changed by this check.")
    elif counts["not_checked"]:
        lines.append("No problem found. Each `not checked` line says why it could not be proven; nothing was changed.")
    else:
        lines.append("Every item checked out. Nothing was changed by this check. Next: check --test-alert <service>.")
    return lines, bool(counts["problem"])


class Live:
    def __init__(self, http: httpx.Client, ops: str, agent: str, out: TextIO, stdin: TextIO,
                 ask_token: Callable[[str], str], sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic):
        self.http, self.ops, self.agent = http, ops.rstrip("/"), agent.rstrip("/")
        self.out, self.stdin, self.ask_token = out, stdin, ask_token
        self.sleep, self.clock = sleep, clock

    def say(self, text: str) -> None:
        print(text, file=self.out)

    def token(self, from_stdin: bool) -> str:
        tok = self.stdin.readline().strip() if from_stdin else self.ask_token("approval token: ").strip()
        if not tok:
            raise Fail(EXIT_USAGE, "no approval token given; nothing was sent")
        return tok

    def post(self, path: str, tok: str, body: dict | None = None, timeout: float = 10.0) -> httpx.Response:
        try:
            return self.http.post(f"{self.ops}{path}", json=body or {}, headers={"X-Approval-Token": tok},
                                  timeout=timeout)
        except (httpx.ReadTimeout, httpx.WriteTimeout) as exc:
            # The ops API took the request and the answer did not come in time: it is up, so never "cannot be reached".
            raise Fail(EXIT_UNREACHABLE, f"the ops API at {self.ops} took the request but did not answer within "
                                         f"{timeout:g} s ({type(exc).__name__}); it is running, the check timed out here. "
                                         "Run it again; if it keeps timing out, a platform or reading the file names is "
                                         "slow to answer") from None
        except httpx.HTTPError as exc:
            raise Fail(EXIT_UNREACHABLE, f"the ops API at {self.ops} cannot be reached ({type(exc).__name__}); is "
                                         "Clockbot up? (Docker install: run this through `docker compose -f "
                                         "deploy/docker/compose.yml run --rm oncall check ...`)") from None

    @staticmethod
    def refused(r: httpx.Response) -> Fail:
        if r.status_code == 401:
            return Fail(EXIT_PROBLEM, "refused: wrong approval token (CLOCKBOT_APPROVAL_TOKEN in deploy/docker/.env, "
                                      "APPROVAL_TOKEN in /etc/clockbot/ops.env); nothing was sent")
        if r.status_code == 404:
            return Fail(EXIT_PROBLEM, "the ops API has no such route: it runs an older Clockbot; rebuild and restart it")
        try:
            body = r.json()
        except ValueError:
            body = {}
        detail = body.get("detail") if isinstance(body, dict) else None
        return Fail(EXIT_PROBLEM, f"the ops API answered {r.status_code}: {clean(detail or r.text, 300)}")

    def live(self, args) -> int:
        tok = self.token(args.token_stdin)
        r = self.post("/v1/setup/check", tok, timeout=CHECK_TIMEOUT_S)
        if r.status_code != 200:
            raise self.refused(r)
        lines, problem = check_lines(r.json())
        for line in lines:
            self.say(line)
        return EXIT_PROBLEM if problem else EXIT_OK

    def get_agent(self, path: str) -> Any:
        try:
            r = self.http.get(f"{self.agent}{path}", timeout=5.0)
        except httpx.HTTPError:
            return None
        if r.status_code != 200:
            return None
        try:
            return r.json()
        except ValueError:
            return None

    def find(self, key: str) -> dict | None:
        body = self.get_agent("/v1/incidents")
        for row in (body or {}).get("incidents") or []:
            if isinstance(row, dict) and any(isinstance(a, dict) and a.get("fingerprint") == key
                                             for a in row.get("alerts") or []):
                return row
        return None

    def test_alert(self, args) -> int:
        service = args.test_alert
        tok = self.token(args.token_stdin)
        r = self.post("/v1/setup/test-alert", tok, {"service": service})
        if r.status_code != 200:
            raise self.refused(r)
        body = r.json()
        key = str(body.get("key") or "")
        self.say(f"sent test alert {clean(body.get('alertname'), 60)} for {clean(service, 64)} ({clean(key, 120)}); it "
                 f"can never release a fix, and the ops API resolves it in {body.get('resolves_in_s', '?')} s")
        self.say(f"following its incident on the agent at {self.agent} (up to {args.wait:g} s) ...")
        end = self.clock() + max(args.wait, 0.0)
        row = None
        while True:
            row = self.find(key)
            if row is not None and row.get("outcome") and row.get("phase") == "closed":
                break
            if self.clock() >= end:
                break
            self.sleep(POLL_S)
        if row is None:
            self.say("the agent has not opened an incident for it yet (or cannot be reached from here). Look at the "
                     "dashboard (http://127.0.0.1:8080) or the incidents list (oncall incidents); if none comes, the "
                     "agent did not take the alert, and the ops API pages \"Clockbot did not take alert ...\".")
            return EXIT_PROBLEM
        iid = clean(row.get("id"), 80)
        if not (row.get("outcome") and row.get("phase") == "closed"):
            self.say(f"incident {iid} is still open (step {clean(row.get('step'), 40)}); its report will be at "
                     f"runs/{iid}/report.md when it closes")
            return EXIT_PROBLEM
        got = self.get_agent(f"/v1/incidents/{iid}") or {}
        report = got.get("report") if isinstance(got, dict) else None
        report = report if isinstance(report, dict) else {}
        pages = [e for e in got.get("events") or [] if isinstance(e, dict) and e.get("type") == "page"]
        page = pages[-1].get("data") if pages and isinstance(pages[-1].get("data"), dict) else None
        self.say(f"incident {iid}: {clean(report.get('outcome') or row.get('outcome'), 30)}")
        self.say(f"  title:      {clean(report.get('title'), 200)}")
        self.say(f"  state now:  {clean(report.get('state_now'), 600)}")
        self.say(f"  {clean(report.get('need'), 400)}")
        if page:
            self.say(f"  page:       {clean(page.get('kind'), 20)}, {clean(page.get('status'), 30)}"
                     + (" (the ops API took it: it is in the dashboard's on-call inbox)"
                        if page.get("status") == "sent" else " (the ops API did not take it: look at the ops API's log)"))
        else:
            self.say("  page:       none was sent")
        self.say(f"  the whole report: runs/{iid}/report.md (Docker install: deploy/docker/runs/{iid}/report.md), and "
                 "the dashboard's incident list")
        return EXIT_OK if page and page.get("status") == "sent" else EXIT_PROBLEM


def main(argv: list[str], http: httpx.Client | None = None, out: TextIO | None = None, stdin: TextIO | None = None,
         ask_token: Callable[[str], str] | None = None, prog: str = "setup.py check",
         sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic) -> int:
    out = out or sys.stdout
    try:
        args = parser(prog).parse_args(argv)
    except SystemExit as exc:
        return EXIT_OK if exc.code == 0 else EXIT_USAGE
    ops = args.ops_url or os.environ.get("OPS_URL") or HOST_OPS_URL
    agent = args.agent_url or os.environ.get("AGENT_URL") or HOST_AGENT_URL
    tool = Live(http or httpx.Client(timeout=httpx.Timeout(10.0)), ops, agent, out, stdin or sys.stdin,
                ask_token or _getpass.getpass, sleep, clock)
    try:
        return tool.live(args) if args.live else tool.test_alert(args)
    except Fail as exc:
        print(f"check: {exc}", file=out)
        return exc.code
