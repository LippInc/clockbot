"""Send one test page through the running ops API, the way the agent sends one, and say what the sink did.

    Docker install:  docker compose -f deploy/docker/compose.yml exec opsapi python -m clockbot.pages.testpage
    host install:    sudo env PYTHONPATH=/opt/clockbot/app /opt/clockbot/venv/bin/python -m clockbot.pages.testpage \\
                         --env-file /etc/clockbot/ports.env --env-file /etc/clockbot/ops.env

It posts one `fyi` page ("Clockbot test page") to the ops API's `POST /v1/page` with the agent key from the
environment (AGENT_KEY; the host install's key file holds it), at OPS_URL (default http://127.0.0.1:7000, the ops API
inside its own container; the host install's ports.env sets OPS_URL). So the page takes the real path: the page
budget, the local record and the dashboard, the setup file's `page:` sink, the ops egress proxy. It uses one page of
the hour's budget. It prints one line and exits 0 when the sink took the page (or there is no `page:` line and the
dashboard is the only sink), 1 when the send failed (the line gives the sender's reason) or the ops API refused.
The key is never printed.
"""
from __future__ import annotations

import os
import secrets
import sys
import time
from typing import Mapping

import httpx

DEFAULT_OPS = "http://127.0.0.1:7000"
TITLE = "Clockbot test page"
LINES = ["A test page, sent by python -m clockbot.pages.testpage. Nothing is wrong.",
         "If you can read this where you expect pages, the page: line of the setup file works."]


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
        return 0, "local only: the setup file has no page: line, so the page is in the dashboard and nowhere else"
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
