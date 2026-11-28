"""Instant Prometheus queries (contract section 5): one instant query per `promql` reading,
against the `prometheus` block of the setup file (`url`, or an env var named by `url_env`, read
once at start).

Exactly one sample with a finite number is an answer. Zero samples, more than one, a NaN or an
Inf, a non-200 response, a body that is not Prometheus JSON, or no Prometheus URL at all: all
`not_checked`, with the short reason. An ambiguous answer is no answer. One query has a total
deadline (`QUERY_TIMEOUT_S`): httpx's own timeout is per read, so a trickled response body would
otherwise hang forever.
"""
from __future__ import annotations

import asyncio
import json
import math
import os

import httpx

from .value import Value, not_checked, ok

QUERY_TIMEOUT_S = 3.0
BODY_MAX_BYTES = 1024 * 1024  # a larger answer is not one sample: it reads not_checked ("too large")


class PromqlQueries:
    """Instant queries against the profile's Prometheus."""

    def __init__(self, profile, http: httpx.AsyncClient, env=None):
        self.http = http
        prom = getattr(profile, "prometheus", None)
        if prom is None:
            self.url = None
        elif prom.url is not None:
            self.url = prom.url
        else:
            source = os.environ if env is None else env
            self.url = source.get(prom.url_env)  # read once, here; never again per query

    async def read(self, name: str, query: str, now: float) -> Value:
        if not self.url:
            return not_checked(name, "promql", "no prometheus url", now)
        async def fetch() -> tuple[int, bytes | None]:
            """(status, body), the body None when it passed the cap. Streamed, so a huge answer
            is cut off instead of buffered whole."""
            async with self.http.stream("GET", self.url.rstrip("/") + "/api/v1/query",
                                        params={"query": query}, timeout=QUERY_TIMEOUT_S) as r:
                if r.status_code != 200:
                    return r.status_code, b""
                buf = bytearray()
                async for chunk in r.aiter_bytes():
                    buf += chunk
                    if len(buf) > BODY_MAX_BYTES:
                        return r.status_code, None
                return r.status_code, bytes(buf)

        try:
            status, raw = await asyncio.wait_for(fetch(), QUERY_TIMEOUT_S)
        except (httpx.TimeoutException, asyncio.TimeoutError, TimeoutError):
            return not_checked(name, "promql", "timeout", now)
        except httpx.HTTPError as exc:
            return not_checked(name, "promql", type(exc).__name__, now)
        if status != 200:
            return not_checked(name, "promql", f"http {status}", now)
        if raw is None:
            return not_checked(name, "promql", "too large", now)
        try:
            body = json.loads(raw)
        except ValueError:  # includes a body that is not UTF-8
            return not_checked(name, "promql", "bad body", now)
        result = _result(body)
        if isinstance(result, str):
            return not_checked(name, "promql", result, now)
        if len(result) != 1:
            return not_checked(name, "promql", f"{len(result)} samples" if result else "no sample", now)
        number = _sample_number(result[0])
        if isinstance(number, str):
            return not_checked(name, "promql", number, now)
        return ok(name, number, "promql", now)


def _result(body) -> "list | str":
    """The `data.result` list, or a short why-string when the body is not Prometheus JSON."""
    if not isinstance(body, dict) or body.get("status") != "success":
        return "bad body"
    data = body.get("data")
    result = data.get("result") if isinstance(data, dict) else None
    if not isinstance(result, list):
        return "bad body"
    return result


def _sample_number(sample) -> "float | str":
    """The sample's number, or a short why-string (bad shape, NaN, Inf)."""
    value = sample.get("value") if isinstance(sample, dict) else None
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return "bad body"
    try:
        v = float(value[1])
    except (TypeError, ValueError):
        return "bad body"
    if math.isnan(v):
        return "NaN"
    if math.isinf(v):
        return "Inf"
    return v
