"""Canned Messages API answers behind the real SDK: every test builds real requests and parses real responses.

A `Script` holds two queues, one for the brain (and its escalation) and one for the action checker, told
apart by the system prompt each request carries. An entry is a response body (sent with status 200), an
httpx2.Response (for errors), or a callable that gets the parsed request body and returns either.
"""
from __future__ import annotations

import itertools
import json
import re
from typing import Any, Callable

import anthropic
import httpx2

from clockbot.agent.model import HAIKU, ModelGateway

FAKE_KEY = "sk-ant-fake-key"  # short on purpose: never shaped like a real key
_ids = itertools.count(1)


class Script:
    def __init__(self, brain: list | None = None, checker: list | None = None):
        self.brain = list(brain or [])
        self.checker = list(checker or [])
        self.requests: list[dict] = []
        self.overrun: list[str] = []

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        system = (body.get("system") or [{}])[0].get("text", "") if isinstance(body.get("system"), list) else ""
        role = "checker" if system.startswith("You are the action checker") else "brain"
        self.requests.append({"role": role, "path": request.url.path, "headers": dict(request.headers),
                              "body": body, "raw": request.content.decode("utf-8")})
        queue = self.checker if role == "checker" else self.brain
        if not queue:
            self.overrun.append(role)
            return httpx2.Response(500, json={"type": "error", "error": {"type": "api_error", "message": "script ran out"}})
        entry = queue.pop(0)
        if callable(entry):
            entry = entry(body)
        if isinstance(entry, httpx2.Response):
            return entry
        if "model" not in entry or entry["model"] is None:
            entry = {**entry, "model": body["model"]}
        return httpx2.Response(200, json=entry)

    def of(self, role: str) -> list[dict]:
        return [r for r in self.requests if r["role"] == role]


def message(*content: dict, model: str | None = None, stop: str = "tool_use", usage: dict | None = None,
            stop_details: dict | None = None) -> dict:
    out = {"id": f"msg_{next(_ids)}", "type": "message", "role": "assistant", "model": model,
           "content": [{"type": "thinking", "thinking": "", "signature": "sig"}, *content],
           "stop_reason": stop, "stop_sequence": None,
           "usage": usage or {"input_tokens": 1200, "output_tokens": 300, "cache_read_input_tokens": 4000,
                              "cache_creation_input_tokens": 0}}
    if stop_details is not None:
        out["stop_details"] = stop_details
    return out


def use(name: str, **inp: Any) -> dict:
    return {"type": "tool_use", "id": f"toolu_{next(_ids):04d}", "name": name, "input": inp}


def text(t: str) -> dict:
    return {"type": "text", "text": t}


def cite(eid: str, quote: str) -> dict:
    return {"eid": eid, "quote": quote}


def hyp(hid: str, words: str, label: str, cits: list[dict], ruled_out: bool = False, rests_on: list[str] | None = None,
        confidence: float = 0.8) -> dict:
    return use("record_hypothesis", id=hid, text=words, confidence=confidence, label=label, ruled_out=ruled_out,
               citations=cits, rests_on=list(rests_on or []))


def propose(kind: str, action: str = "none", reason: str = "because", based_on: list[str] | None = None,
            cits: list[dict] | None = None) -> dict:
    return use("propose", kind=kind, action=action, reason=reason, based_on=list(based_on or []),
               citations=list(cits or []))


def verdict(v: str, reason: str = "the evidence shows it") -> dict:
    return message(use("verdict", verdict=v, reason=reason))


def api_error(status: int, etype: str, msg: str = "x", headers: dict | None = None, details: dict | None = None):
    err = {"type": etype, "message": msg}
    if details:
        err["details"] = details
    return httpx2.Response(status, headers=headers or {}, json={"type": "error", "error": err})


def eid(body: dict, source: str, title: str) -> str:
    """The id the collector gave an item, read from the bundle the model was shown."""
    blob = json.dumps(body["messages"], ensure_ascii=False)
    m = re.search(rf"\[(E\d+) \w+ {re.escape(source)} {re.escape(title)} \|", blob)
    assert m, f"no item {source} {title} in the bundle"
    return m.group(1)


def turn(build: Callable[[dict], list[dict]], **kw) -> Callable[[dict], dict]:
    """A brain turn whose content is built from the request (so it can cite the ids the model was shown)."""
    return lambda body: message(*build(body), **kw)


def gateway(tmp_path, script: Script, clock, **kw) -> ModelGateway:
    # base_url pinned: the SDK would otherwise honor the machine's ANTHROPIC_BASE_URL (this
    # machine routes it through api.z.ai/api/anthropic), and the recorded request paths
    # (asserted as /v1/messages) would change with the shell the suite runs from.
    client = anthropic.AsyncAnthropic(api_key=FAKE_KEY, max_retries=0,
                                      base_url="https://api.anthropic.com",
                                      http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(script.handler)))
    return ModelGateway(client, tmp_path, clock=clock, sleep=clock.sleep, secrets=(FAKE_KEY,), jitter=lambda: 0.5, **kw)


__all__ = ["Script", "message", "use", "text", "cite", "hyp", "propose", "verdict", "api_error", "eid", "turn",
           "gateway", "FAKE_KEY", "HAIKU"]
