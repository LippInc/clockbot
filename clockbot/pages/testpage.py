"""Send one test page through the running ops API, the way the agent sends one, and say what the sink did.

    Docker install:  docker compose -f deploy/docker/compose.yml exec opsapi python -m clockbot.pages.testpage
    host install:    sudo env PYTHONPATH=/opt/clockbot/app /opt/clockbot/venv/bin/python -m clockbot.pages.testpage \\
                         --env-file /etc/clockbot/ports.env --env-file /etc/clockbot/ops.env

It posts one `fyi` page ("Clockbot test page") to the ops API's `POST /v1/page` with the agent key from the
environment (AGENT_KEY; the host install's key file holds it), at OPS_URL (default http://127.0.0.1:7000, the ops API
inside its own container; the host install's ports.env sets OPS_URL). So the page takes the real path: the page
budget, the local record and the dashboard, the setup file's `page:` sink, the ops egress proxy. It uses one page of
the hour's budget. It prints one line and exits 0 only when the sink took the page. Exit 1: the send failed (the line gives
the sender's reason), the ops API refused, or the ops API answered "local only" (no page was sent: it runs a setup file
older than the one on disk, without the `page:` line, and must be restarted). Exit 2: no key or a bad argument.

It first reads the setup file the ops API runs with (CLOCKBOT_PROFILE, else /etc/clockbot/clockbot.yaml) and, when that
file has no `page:` line, refuses before any request: exit 1 and one line naming the `page:` line to add. A test page
with nowhere to go would only spend one of the hour's pages and leave a card in the dashboard. The key is never printed.
"""
from __future__ import annotations

import os
import secrets
import sys
import time
from typing import Mapping

import httpx

from clockbot.pages.record import SIGNATURE_LINE

DEFAULT_OPS = "http://127.0.0.1:7000"
TITLE = "Clockbot test page"
LINES = ["A test page, sent by python -m clockbot.pages.testpage. Nothing is wrong.",
         "If you can read this where you expect pages, the page: line of the setup file works.",
         SIGNATURE_LINE]


def _env(argv: list[str], env: Mapping[str, str]) -> tuple[dict[str, str] | None, str]:
    from clockbot.opsapi.egressallow import read_env_file
    merged = dict(env)
    args = list(argv)
    while args:
        a = args.pop(0)
        if a == "--env-file" and args:
            path = args.pop(0)
            try:
                merged.update(read_env_file(path))
            except OSError as exc:
                return None, f"cannot read the env file {path}: {exc.strerror or type(exc).__name__}"
        else:
            return None, "usage: python -m clockbot.pages.testpage [--env-file FILE ...]"
    return merged, ""


DEFAULT_PROFILE = "/etc/clockbot/clockbot.yaml"
ADD_A_PAGE_LINE = ("add a `page:` line to it, for example `page: {kind: ntfy, url_env: NTFY_URL}` "
                   "(the Pages section of the README lists ntfy, slack, webhook and file), then restart the ops API")


def no_sink(env: Mapping[str, str]) -> str:
    """Why a test page must not be sent (one line), or "" when the setup file in force has a `page:` line. Reads the file
    the ops API starts with: CLOCKBOT_PROFILE, else the host install's /etc/clockbot/clockbot.yaml."""
    from clockbot.profile import ProfileError, load
    where = (env.get("CLOCKBOT_PROFILE") or "").strip() or DEFAULT_PROFILE
    if where == "legacy":
        return "refused: the ops API runs without a setup file, so there is no page: line and nowhere to send a test page"
    try:
        profile = load(where)
    except ProfileError as exc:  # the loader names a file it cannot open as one reason, never the folder
        first = str(exc.reasons[0]) if exc.reasons else "it was refused"
        return f"refused: the setup file {where} does not load, so its page: line cannot be checked ({first})"
    if profile.page is None:
        return f"refused: the setup file {where} has no page: line, so there is nowhere to send a test page; {ADD_A_PAGE_LINE}"
    return ""


def describe(status: int, body: dict) -> tuple[int, str]:
    """(exit code, the one line printed) for the ops API's answer."""
    if status == 401:
        return 1, "refused: the ops API did not take the agent key (AGENT_KEY in this environment is not its key)"
    if status == 409 and body.get("reason") == "budget":
        return 1, f"refused: the page budget is used up ({body.get('detail', '')}); try again later"
    if status != 200:
        return 1, f"refused: the ops API answered {status} ({body.get('reason') or body.get('detail') or 'no reason'})"
    d = body.get("delivery") or {}
    if d.get("status") == "local_only":
        # The file on disk has a `page:` line (`no_sink` passed), so the ops API is running an older copy of it.
        return 1, ("local only, no page was sent: the ops API is still running the old setup file, read before the page: line "
                   "was added, so the test page is in the dashboard and nowhere else; restart the ops API so it loads "
                   "the file's page: line, then run this again")
    if d.get("status") == "sent":
        extra = f", http {d['http_status']}" if d.get("http_status") else ""
        return 0, f"sent: the {d.get('sink')} sink took the page ({d.get('attempts')} attempt(s){extra})"
    return 1, (f"failed: the {d.get('sink')} sink did not take the page: {d.get('why')} "
               f"({d.get('attempts')} attempt(s)); the page is in the dashboard")


def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None,
         http: httpx.Client | None = None) -> int:
    merged, problem = _env(list(sys.argv[1:] if argv is None else argv), os.environ if env is None else env)
    if merged is None:
        print(problem, file=sys.stderr)
        return 2
    key = merged.get("AGENT_KEY", "").strip()
    if not key:
        print("AGENT_KEY is not set here: run this inside the ops API's container, or give the host install's "
              "--env-file /etc/clockbot/ops.env", file=sys.stderr)
        return 2
    refusal = no_sink(merged)
    if refusal:
        print(refusal)
        return 1
    ops = (merged.get("OPS_URL") or DEFAULT_OPS).strip().rstrip("/")
    now = int(time.time())
    body = {"incident_id": f"inc-page-test-{now}", "kind": "fyi", "title": TITLE, "lines": LINES,
            "idempotency_key": f"page-test-{now}-{secrets.token_hex(4)}"}
    client = http or httpx.Client(trust_env=False, timeout=40.0)  # the send itself is bounded at 25 s
    try:
        resp = client.post(f"{ops}/v1/page", json=body, headers={"X-Agent-Key": key})
        try:
            data = resp.json()
        except ValueError:
            data = {}
    except httpx.HTTPError as exc:
        print(f"the ops API at {ops} did not answer ({type(exc).__name__})", file=sys.stderr)
        return 1
    finally:
        if http is None:
            client.close()
    code, line = describe(resp.status_code, data if isinstance(data, dict) else {})
    print(line)
    return code


if __name__ == "__main__":
    sys.exit(main())
