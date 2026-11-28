"""The model wrapper: the one place that calls the Claude API.

Every call goes through `IncidentModel.call`. Before anything is sent it checks the caps: brain steps per
incident, the incident's spend, the day's spend (kept in a file under the runs folder, so a restart does
not reset it), the incident's remaining wall time, and the prompt size. The output budget of each call is
cut so that even a reply that uses all of it cannot pass a spend cap. After the call it computes the cost
from the usage the API returned, maps API failures to typed outcomes (auth and quota problems stop the
model for this incident, rate limits and server errors get one retry and then the other model, a refusal
is "model unavailable"), and writes one `model_call` audit event.

The full request and response never enter the audit stream: each call is written to
`<incident folder>/calls/<n>.json` (secrets removed) and the event carries that file's sha256, so the
hash chain covers it. Every event records the model id the API says answered.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import random
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import anthropic

from .audit import REDACTED, SECRET_KEYS, AuditLog, redact

HAIKU = "claude-haiku-5-5"
SONNET = "claude-sonnet-5-5"
FALLBACK_BETA = "server-side-fallback-2026-07-01"   # server-side refusal fallback, Sonnet calls only
LONG_PROMPT = 100_000                               # Haiku 5.5 bills a longer prompt on a 5x rate card
OTHER_MODEL = {HAIKU: SONNET, SONNET: HAIKU}        # where a call goes after its retry also failed
MIN_OUTPUT_TOKENS = 1024                            # below this a call cannot do useful work: a cap hit
# Prompt-size estimate before sending. Six real calls measured 2.18-2.54 bytes per token; 1.8 keeps about
# 17% margin at the dense end.
BYTES_PER_TOKEN = 1.8


@dataclass(frozen=True)
class Price:
    """USD per million tokens. Cache writes are the 5-minute ones (the only TTL Clockbot sends)."""
    input: float
    output: float
    cache_read: float
    cache_write: float


# Rates from the Claude API model guide (Haiku 5.5: $0.10 / $0.50, cache reads 0.1x input, 5-minute
# writes 1.25x, and $0.50 / $2.50 above a 100K-token prompt; Sonnet 5.5: $2 / $10, cache reads $0.10,
# 5-minute writes $2.50; Sonnet 5, the server-side fallback target, reads cache at $0.20).
PRICES: dict[str, tuple[Price, Price]] = {
    HAIKU: (Price(0.10, 0.50, 0.01, 0.125), Price(0.50, 2.50, 0.05, 0.625)),
    SONNET: (Price(2.0, 10.0, 0.10, 2.50), Price(2.0, 10.0, 0.10, 2.50)),
    "claude-sonnet-5": (Price(2.0, 10.0, 0.20, 2.50), Price(2.0, 10.0, 0.20, 2.50)),
}
# An answer from a model this table does not know is billed at the dearest known rate, field by field.
DEAREST = Price(*(max(getattr(p, f) for card in PRICES.values() for p in card)
                  for f in ("input", "output", "cache_read", "cache_write")))


# The hops a call may run after the requested model declines (server-side fallback, Sonnet calls only). The
# refusals-and-fallback docs: "Every attempt that produced output, including one that declined partway through
# its response, is billed separately", and the top-level usage covers only the attempt that answered. So a
# reservation covers every hop, and the cost is summed over usage.iterations. The "default" chain is not
# published; the model guide names Sonnet 5 as Sonnet 5.5's target.
FALLBACK_HOPS: dict[str, tuple[str, ...]] = {SONNET: ("claude-sonnet-5",)}


def chain(model: str) -> tuple[str, ...]:
    return (model,) + FALLBACK_HOPS.get(model, ())


def price_for(model: str, prompt_tokens: int) -> Price:
    if model not in PRICES:
        return DEAREST
    short, long_ = PRICES[model]
    return long_ if prompt_tokens > LONG_PROMPT else short


def cost_usd(model: str, usage: dict) -> float:
    """Cost of one call from the usage the API returned. The prompt is input + cache reads + cache writes."""
    n_in = int(usage.get("input") or 0)
    n_out = int(usage.get("output") or 0)
    n_read = int(usage.get("cache_read") or 0)
    n_write = int(usage.get("cache_write") or 0)
    p = price_for(model, n_in + n_read + n_write)
    return (n_in * p.input + n_out * p.output + n_read * p.cache_read + n_write * p.cache_write) / 1e6


@dataclass
class Caps:
    max_steps: int = 8            # brain calls per incident (the checker is bounded on its own: two at most)
    incident_usd: float = 0.25
    day_usd: float = 2.0          # per UTC day, persisted under the runs folder
    prompt_tokens: int = LONG_PROMPT

    @classmethod
    def from_env(cls, env) -> "Caps":
        """The defaults, with CLOCKBOT_INCIDENT_USD and CLOCKBOT_DAY_USD when set. A value that is not a positive
        number of dollars, or an incident cap over the day cap, stops the start: a cap typed wrong is never
        taken as no cap."""
        out = cls()
        for var, name in (("CLOCKBOT_INCIDENT_USD", "incident_usd"), ("CLOCKBOT_DAY_USD", "day_usd")):
            raw = (env.get(var) or "").strip()
            if not raw:
                continue
            try:
                v = float(raw)
            except ValueError:
                raise ValueError(f"{var}={raw!r} is not a number of dollars") from None
            if not (v > 0 and math.isfinite(v)):
                raise ValueError(f"{var}={raw!r}: give a number of dollars more than 0")
            setattr(out, name, v)
        if out.incident_usd > out.day_usd:
            raise ValueError(f"CLOCKBOT_INCIDENT_USD={out.incident_usd} is over the day cap ({out.day_usd})")
        return out


@dataclass
class Settings:
    brain_effort: str = "medium"
    escalation_effort: str = "medium"
    checker_effort: str = "low"
    haiku_max_tokens: int = 16000
    sonnet_max_tokens: int = 8000
    checker_max_tokens: int = 2048
    call_timeout_s: float = 90.0
    min_call_s: float = 5.0       # less wall time left than this: the wall-time cap, not a doomed call


class CapHit(Exception):
    def __init__(self, cap: str, detail: str):
        super().__init__(f"{cap} cap: {detail}")
        self.cap, self.detail = cap, detail


class ModelUnavailable(Exception):
    """The model cannot serve this incident: auth, quota, refusal, down (after retries), bad_request,
    bad_response."""

    def __init__(self, kind: str, detail: str):
        super().__init__(f"{kind}: {detail}")
        self.kind, self.detail = kind, detail


class _Retryable(Exception):
    def __init__(self, detail: str, wait_s: float | None = None):
        super().__init__(detail)
        self.detail, self.wait_s = detail, wait_s


@dataclass
class Reply:
    n: int
    model_requested: str
    model_returned: str
    stop_reason: str
    content: list[dict]           # the response's content blocks as plain dicts, ready to send back
    cost: float
    partial: bool                 # stopped at max_tokens: flagged, never read as complete


def _utc_day(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")


class DaySpend:
    """Model spend per UTC day, in a small JSON file, so a restart does not reset the day's cap.
    Spend that is reserved for a call in flight counts too, so two incidents at once cannot both pass."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.pending = 0.0

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) and isinstance(data.get("days"), dict) else {"days": {}}
        except (OSError, ValueError):
            return {"days": {}}

    def spent(self, now: float) -> float:
        v = self._load()["days"].get(_utc_day(now), 0.0)
        return float(v) if isinstance(v, (int, float)) and math.isfinite(v) else 0.0

    def add(self, now: float, usd: float) -> float:
        data = self._load()
        day = _utc_day(now)
        data["days"][day] = round(self.spent(now) + usd, 8)
        data["days"] = dict(sorted(data["days"].items())[-14:])
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.path)
        return data["days"][day]


def redact_call(value: Any, secrets: tuple[str, ...]) -> Any:
    """The audit log's redaction for a call file: secret-shaped strings and known secret values go; a
    secret-named key loses its string value. Token counts stay (they are numbers under keys that contain
    'token', which the audit log's own key rule would blank)."""
    if isinstance(value, dict):
        return {k: (REDACTED if SECRET_KEYS.search(str(k)) and isinstance(v, str) and v else redact_call(v, secrets))
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_call(v, secrets) for v in value]
    if isinstance(value, str):
        return redact(value, secrets)
    return value


def _usage(u: Any) -> dict:
    get = (lambda k: getattr(u, k, None)) if u is not None else (lambda k: None)
    return {"input": int(get("input_tokens") or 0), "output": int(get("output_tokens") or 0),
            "cache_read": int(get("cache_read_input_tokens") or 0),
            "cache_write": int(get("cache_creation_input_tokens") or 0)}


def _spend_limit(exc: anthropic.APIStatusError) -> bool:
    body = exc.body if isinstance(exc.body, dict) else {}
    err = body.get("error") if isinstance(body.get("error"), dict) else {}
    details = err.get("details") if isinstance(err.get("details"), dict) else {}
    return details.get("error_code") == "enforced_spend_limit_reached"


def _retry_after(exc: anthropic.APIStatusError) -> float | None:
    try:
        v = float(exc.response.headers.get("retry-after", ""))
    except (TypeError, ValueError, AttributeError):
        return None
    return v if math.isfinite(v) and v >= 0 else None


class ModelGateway:
    """Holds the API client, the caps and the day's spend; opens one IncidentModel per incident."""

    def __init__(self, client: Any, runs_dir: Path, clock: Callable[[], float] = time.time, sleep=asyncio.sleep,
                 caps: Caps | None = None, settings: Settings | None = None, secrets: tuple[str, ...] = (),
                 jitter: Callable[[], float] = lambda: random.uniform(0.5, 1.5)):
        self.client = client
        self.clock, self.sleep, self.jitter = clock, sleep, jitter
        self.caps = caps or Caps()
        self.settings = settings or Settings()
        self.secrets = tuple(s for s in secrets if s)
        self.day = DaySpend(Path(runs_dir) / "model_spend.json")

    @classmethod
    def from_key(cls, api_key: str, runs_dir: Path, **kw) -> "ModelGateway":
        # The SDK's own retries are off: section-four handling below owns every retry and fallback.
        client = anthropic.AsyncAnthropic(api_key=api_key, max_retries=0,
                                          timeout=anthropic.Timeout(90.0, connect=5.0))
        return cls(client, runs_dir, secrets=(api_key,), **kw)

    def session(self, folder: Path, audit: AuditLog, deadline: float) -> "IncidentModel":
        return IncidentModel(self, Path(folder), audit, deadline)


@dataclass
class IncidentModel:
    gw: ModelGateway
    folder: Path
    audit: AuditLog
    deadline: float                      # clock time when the incident's wall-time cap runs out
    steps: int = 0
    spent: float = 0.0
    calls: int = 0
    returned: list[str] = field(default_factory=list)

    # ---- caps ---------------------------------------------------------------------------------------
    def remaining_s(self) -> float:
        return self.deadline - self.gw.clock()

    def _estimate_tokens(self, body: dict) -> int:
        raw = json.dumps(body, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
        return math.ceil(len(raw) / BYTES_PER_TOKEN)

    @staticmethod
    def _prompt_cost(model: str, est_tokens: int) -> float:
        """The most the prompt can cost, over every hop the call may run. Every request sets cache breakpoints,
        so all of it may be billed as a fresh 5-minute cache write (1.25x input), dearer than plain input."""
        return sum(est_tokens * max(p.input, p.cache_write) / 1e6
                   for p in (price_for(m, est_tokens) for m in chain(model)))

    @staticmethod
    def _output_rate(model: str, est_tokens: int) -> float:
        """USD per output token, over every hop the call may run (each may use the whole output budget)."""
        return sum(price_for(m, est_tokens).output for m in chain(model)) / 1e6

    def _reserve(self, model: str, est_tokens: int, max_tokens: int) -> float:
        """The most this call can cost: what the day's pending spend holds while it is in flight."""
        return self._prompt_cost(model, est_tokens) + max_tokens * self._output_rate(model, est_tokens)

    def _budget(self, model: str, est_tokens: int, max_tokens: int) -> int:
        """The output tokens this call may use so that no spend cap can be passed; CapHit when too few."""
        now = self.gw.clock()
        rate = self._output_rate(model, est_tokens)
        input_cost = self._prompt_cost(model, est_tokens)
        left_inc = self.gw.caps.incident_usd - self.spent
        left_day = self.gw.caps.day_usd - self.gw.day.spent(now) - self.gw.day.pending
        cap, left = ("incident spend", left_inc) if left_inc <= left_day else ("day spend", left_day)
        room = math.floor((left - input_cost) / rate) if left > input_cost else 0
        allowed = min(max_tokens, room)
        if allowed < MIN_OUTPUT_TOKENS:
            limit = self.gw.caps.incident_usd if cap == "incident spend" else self.gw.caps.day_usd
            raise CapHit(cap, f"${limit:.2f} {'per incident' if cap == 'incident spend' else 'per UTC day'}: "
                              f"${max(left, 0):.4f} left, a {model} call needs up to "
                              f"${input_cost + MIN_OUTPUT_TOKENS * rate:.4f}")
        return allowed

    # ---- the call -----------------------------------------------------------------------------------
    async def call(self, *, purpose: str, step: int, model: str, system: str, tools: list[dict],
                   messages: list[dict], max_tokens: int, effort: str, counts_as_step: bool) -> Reply:
        if counts_as_step and self.steps >= self.gw.caps.max_steps:
            raise CapHit("brain steps", f"{self.gw.caps.max_steps} steps per incident")
        if counts_as_step:
            self.steps += 1
        retried = fell_back = False
        current, attempt = model, "first"
        while True:
            try:
                return await self._attempt(purpose, step, current, system, tools, messages, max_tokens, effort,
                                           attempt)
            except _Retryable as r:
                if not retried:
                    retried, attempt = True, "retry"
                    wait = r.wait_s if r.wait_s is not None else self.gw.jitter()
                    if wait <= self.remaining_s() - self.gw.settings.min_call_s:
                        await self.gw.sleep(wait)
                        continue
                    # the retry-after does not fit the wall time left: go to the other model at once
                if not fell_back:
                    fell_back, attempt, current = True, "fallback", OTHER_MODEL.get(model, model)
                    continue
                raise ModelUnavailable("down", f"{r.detail} (after one retry and the other model)")

    def _request(self, model: str, system: str, tools: list[dict], messages: list[dict], max_tokens: int,
                 effort: str) -> dict:
        body: dict = {
            "model": model,
            "max_tokens": max_tokens,
            # tools render first, then system: this one breakpoint caches both; the automatic one below
            # caches the growing conversation
            "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            "tools": tools,
            "tool_choice": {"type": "auto"},
            "messages": messages,
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": effort},
            "cache_control": {"type": "ephemeral"},
        }
        if model == SONNET:
            body["betas"] = [FALLBACK_BETA]
            body["fallbacks"] = "default"
        return body

    async def _attempt(self, purpose: str, step: int, model: str, system: str, tools: list[dict],
                       messages: list[dict], max_tokens: int, effort: str, attempt: str) -> Reply:
        left = self.remaining_s()
        if left < self.gw.settings.min_call_s:
            raise CapHit("wall time", f"{max(left, 0):.0f} s of the incident's wall time left")
        if model == SONNET:
            max_tokens = min(max_tokens, self.gw.settings.sonnet_max_tokens)
        body = self._request(model, system, tools, messages, max_tokens, effort)
        est = self._estimate_tokens(body)
        if est >= self.gw.caps.prompt_tokens:
            raise CapHit("prompt size", f"about {est} tokens estimated, the cap is {self.gw.caps.prompt_tokens}")
        body["max_tokens"] = self._budget(model, est, max_tokens)
        reserve = self._reserve(model, est, body["max_tokens"])
        timeout = max(1.0, min(self.gw.settings.call_timeout_s, left - 1.0))
        self.calls += 1
        n = self.calls
        self.gw.day.pending += reserve
        try:
            kwargs = {k: v for k, v in body.items()}
            if model == SONNET:
                msg = await self.gw.client.beta.messages.create(**kwargs, timeout=timeout)
            else:
                msg = await self.gw.client.messages.create(**kwargs, timeout=timeout)
        except asyncio.CancelledError:
            self.gw.day.pending -= reserve
            if not getattr(self.audit, "sealed", False):  # a harness reset discarded the incident: write nothing
                self._record(n, purpose, step, attempt, model, body, None, {"type": "cancelled"}, "cancelled",
                             _usage(None), 0.0)
            raise
        except anthropic.APIStatusError as exc:
            self.gw.day.pending -= reserve
            err = {"type": type(exc).__name__, "status": exc.status_code, "body": exc.body}
            self._record(n, purpose, step, attempt, model, body, None, err, f"error:{exc.status_code}",
                         _usage(None), 0.0)
            raise self._classify(exc) from exc
        except anthropic.APITimeoutError as exc:
            self.gw.day.pending -= reserve
            self._record(n, purpose, step, attempt, model, body, None, {"type": "timeout"}, "error:timeout",
                         _usage(None), 0.0)
            if self.remaining_s() < self.gw.settings.min_call_s:
                raise CapHit("wall time", "the model call ran into the incident's wall-time cap") from exc
            raise _Retryable("the model call timed out") from exc
        except anthropic.APIConnectionError as exc:
            self.gw.day.pending -= reserve
            self._record(n, purpose, step, attempt, model, body, None, {"type": "connection", "detail": str(exc)[:200]},
                         "error:connection", _usage(None), 0.0)
            raise _Retryable(f"could not reach the API ({type(exc).__name__})") from exc
        except Exception as exc:  # a response the SDK could not read (a 200 with a broken JSON body, say)
            self.gw.day.pending -= reserve
            detail = f"{type(exc).__name__}: {exc}"[:200]
            self._record(n, purpose, step, attempt, model, body, None, {"type": "bad_response", "detail": detail},
                         "error:bad_response", _usage(None), 0.0)
            raise ModelUnavailable("bad_response", f"the API sent a response Clockbot could not read ({detail})") from exc
        self.gw.day.pending -= reserve

        usage = _usage(getattr(msg, "usage", None))
        returned = str(getattr(msg, "model", "") or "")
        hops = getattr(getattr(msg, "usage", None), "iterations", None) or []
        if hops:  # every attempt is billed at its own model's rate; an entry without a model is the requested one
            cost = sum(cost_usd(str(getattr(h, "model", "") or model), _usage(h)) for h in hops)
        else:
            cost = cost_usd(returned or model, usage)
        stop = str(getattr(msg, "stop_reason", "") or "")
        content = [b.to_dict() if hasattr(b, "to_dict") else dict(b) for b in (getattr(msg, "content", None) or [])]
        self.spent += cost
        self.returned.append(returned)
        self._record(n, purpose, step, attempt, model, body, msg, None, stop, usage, cost, returned)
        prompt = usage["input"] + usage["cache_read"] + usage["cache_write"]
        if prompt >= self.gw.caps.prompt_tokens:
            raise CapHit("prompt size", f"the API counted {prompt} prompt tokens, the cap is {self.gw.caps.prompt_tokens}")
        if stop == "refusal":
            details = getattr(msg, "stop_details", None)
            cat = getattr(details, "category", None) if details is not None else None
            raise ModelUnavailable("refusal", f"{returned or model} declined (category {cat or 'not given'})")
        return Reply(n, model, returned, stop, content, cost, partial=(stop == "max_tokens"))

    def _classify(self, exc: anthropic.APIStatusError) -> Exception:
        code = exc.status_code
        if code in (401, 403):
            return ModelUnavailable("auth", f"the API refused the key ({code} {type(exc).__name__})")
        if code == 402:
            return ModelUnavailable("quota", "billing problem (402)")
        if code == 429:
            if _spend_limit(exc):
                return ModelUnavailable("quota", "the account's spend limit is reached (429)")
            return _Retryable("rate limited (429)", _retry_after(exc))
        if code >= 500:
            return _Retryable(f"server error ({code})")
        return ModelUnavailable("bad_request", f"the API rejected the request ({code} {type(exc).__name__})")

    def _record(self, n: int, purpose: str, step: int, attempt: str, model: str, body: dict, msg: Any,
                error: dict | None, stop: str, usage: dict, cost: float, returned: str = "") -> None:
        now = self.gw.clock()
        day_total = self.gw.day.add(now, cost) if cost else self.gw.day.spent(now)
        record = {"n": n, "purpose": purpose, "step": step, "attempt": attempt, "model_requested": model,
                  "endpoint": "beta.messages" if model == SONNET else "messages", "request": body,
                  "response": msg.to_dict() if msg is not None and hasattr(msg, "to_dict") else None,
                  "error": error, "cost_usd": round(cost, 8)}
        raw = (json.dumps(redact_call(record, self.gw.secrets), indent=1, sort_keys=True, ensure_ascii=False,
                          default=str) + "\n").encode("utf-8")
        calls = self.folder / "calls"
        calls.mkdir(parents=True, exist_ok=True)
        (calls / f"{n}.json").write_bytes(raw)
        # Token counts sit under "usage" with short keys: the audit log blanks any key that contains "token".
        self.audit.append("model_call", purpose=purpose, step=step, attempt=attempt, model_requested=model,
                          model_returned=returned or None, model_matches=(returned == model) if returned else None,
                          stop_reason=stop, usage=usage, cost_usd=round(cost, 8),
                          incident_cost_usd=round(self.spent, 8), day_cost_usd=round(day_total, 8),
                          call_file=f"calls/{n}.json", call_sha256=hashlib.sha256(raw).hexdigest())

