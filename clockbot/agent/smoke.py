"""Smoke test: one tiny call to each model LIVE uses, through the same wrapper incidents use.

    python -m clockbot.agent.smoke

It fails (exit 1) when a call fails or when the model id the API returned differs from the one asked for:
every model call records who answered, and this is where a silent substitution is caught before an
incident relies on it. It writes its calls and an audit log to a fresh folder under RUNS_DIR (or a temp
folder) and counts toward the day's model spend like any other call.
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path

from .audit import AuditLog, verify
from .model import HAIKU, SONNET, CapHit, ModelGateway, ModelUnavailable

PROMPT = "This is a connectivity check. Call the verdict tool with verdict yes and reason ok."
TOOL = {"name": "verdict", "description": "Answer the check.", "strict": True,
        "input_schema": {"type": "object", "properties": {"verdict": {"type": "string", "enum": ["yes", "no"]},
                                                          "reason": {"type": "string"}},
                         "required": ["verdict", "reason"], "additionalProperties": False}}
SYSTEM = "You are Clockbot's connectivity check. Answer by calling the verdict tool once."


async def run(gw: ModelGateway, folder: Path, out=print) -> int:
    audit = AuditLog(folder / "audit.jsonl", clock=gw.clock, secrets=gw.secrets)
    session = gw.session(folder, audit, gw.clock() + 120.0)
    failed = 0
    for model in (HAIKU, SONNET):
        try:
            reply = await session.call(purpose="smoke", step=0, model=model, system=SYSTEM, tools=[TOOL],
                                       messages=[{"role": "user", "content": PROMPT}], max_tokens=1024,
                                       effort="low", counts_as_step=False)
        except (CapHit, ModelUnavailable) as exc:
            out(f"FAIL {model}: {exc}")
            failed += 1
            continue
        same = reply.model_returned == model
        failed += not same
        out(f"{'OK  ' if same else 'FAIL'} asked {model}, answered by {reply.model_returned or 'nobody'}, "
            f"stop {reply.stop_reason}, ${reply.cost:.6f} (calls/{reply.n}.json)")
    chain = verify(folder / "audit.jsonl")
    out(f"audit chain {'ok' if chain.ok else 'BROKEN: ' + chain.reason}; total ${session.spent:.6f}; folder {folder}")
    return 1 if failed or not chain.ok else 0


def main() -> int:
    key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not key:
        print("FAIL: ANTHROPIC_API_KEY is not set")
        return 1
    runs = Path(os.environ.get("RUNS_DIR") or tempfile.mkdtemp(prefix="clockbot-smoke-"))
    folder = runs / f"smoke-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}"
    return asyncio.run(run(ModelGateway.from_key(key, runs), folder))


if __name__ == "__main__":
    sys.exit(main())
