"""Carry out a declared action that the ops API has already allowed: `set_switch` and `run_action`.

`ActionRunner.steps(verb, target, params)` is the driver interface of contract section 6, so the registry can
treat the runner as the driver of these two verbs. A step runs one declared command or one declared HTTP call:

* argv: no shell, no stdin, an environment built only from `env_allow` names, its own process group (Windows: job
  object), a working folder at the root. On a kill, a timeout or members left behind, the group gets TERM, then
  KILL after 2 s, and is reaped, so a grandchild stops with its parent. Nothing the command leaves behind in its
  group survives the step.
* http: one request, no redirects, no retries, on the runner's own client (no proxy variables, no `.netrc`; see
  `ActionRunner.default_client`). Header values come from the env vars the file names (`headers_env`), read when
  the step runs, and from `headers`, whose only value is the request's idempotency key (the registry fills
  `{idempotency_key}` before the step is built; a raw token left in is refused). A value read from the environment
  (the url_env value, each header value) and each `headers` value is replaced by `<redacted>` in the stored output,
  and appears in no result, message or log line (the step result names no header at all).

Each action's own `timeout_s` (the loader's 1 to 600, default 60) is the limit for that action, argv or http; the step
result names it. Each step names its `longest_wait_s`: the worst case from a kill to the step stopping its own work
on the token alone (no task cancel). For a command that is the TERM grace, the KILL reap and two polls. For an HTTP
call it is one look at the token, then the wait for the dropped call to wind down (a call that ignores its cancel is
waited for 1 s, then left behind to finish by itself), plus a little scheduling slack: `HTTP_STOP_S`. A request
already sent is not recalled by a kill: the server finishes it.

Confirm (amendment (z14)): an action may carry `confirm: {reading, op, value, within_s}`. After the call answered 2xx
(or the command exited 0) the runner reads that reading through the `reader` it was given (`async reader(name) ->
number | None`) until it holds or `within_s` passes. A reading that cannot be read, or a reader that fails, is "not
true yet". Never true is a failed step. The poll is part of the step: it ends at the step's own `timeout_s` at the
latest (outcome "timeout"), and a kill during it ends the step cancelled. `already:` is the registry's precondition,
not the runner's.

What the command or the server printed is kept (at most 4,000 characters) as `output` next to `trust: "UNTRUSTED"`.
Code never parses it, never decides on it and never logs it without that tag.
"""
from __future__ import annotations

import asyncio
import inspect
import math
import operator
import os
import select
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Awaitable, Callable
from urllib.parse import unquote, urlsplit

import httpx

from clockbot.drivers.base import Check, DriverError, DriverStep
from clockbot.opsapi.jobs import CancelToken, Cancelled, StepFailed
from clockbot.opsapi.preconditions import MET, NOT_MET
from clockbot.profile.schema import IDEMPOTENCY_TOKEN, Action

from . import _group
from .render import ActionRefused, is_batch_file, render

VERBS = ("set_switch", "run_action")
DEFAULT_ENV_ALLOW = ("PATH", "LANG", "LC_ALL", "TZ")
OUTPUT_CHARS = 4000
_READ_CAP = OUTPUT_CHARS * 4  # bytes kept from the pipe; more is read and dropped so the command never blocks on it
DEFAULT_TIMEOUT_S = 60  # the loader's default; a step built by `steps()` always carries its action's own
TERM_GRACE_S = 2.0
_POLL_S = 0.02
_HTTP_LOOK_S = 0.05  # how often a running HTTP call looks at the cancel token
# Contract section 6: the worst case from a kill to the step stopping its own work, on the token alone. A command: TERM,
# at most the 2 s grace, KILL, at most 1 s to reap the leader, plus the two 20 ms polls (measured 2.01 s with a member
# that ignores TERM). An HTTP call: one 50 ms look to notice the kill, the call task is cancelled and waited for at
# most 1 s (a call that swallows its cancel is the worst case), plus 0.5 s of scheduling slack for a loaded host.
STOP_WORST_CASE_S = TERM_GRACE_S + 1.0 + 2 * _POLL_S
_HTTP_CANCEL_WAIT_S = 1.0
_HTTP_SLACK_S = 0.5  # event-loop and socket-close latency on a loaded host: one run overshot 1.05 s by 0.17 s
HTTP_STOP_S = _HTTP_LOOK_S + _HTTP_CANCEL_WAIT_S + _HTTP_SLACK_S
CONFIRM_STOP_S = HTTP_STOP_S  # a reader call in flight is watched and dropped the way an HTTP call is
CONFIRM_POLL_S = 1.0  # the gap between two reads of a confirm reading (a kill wakes the wait at once)
_OPS = {"==": operator.eq, "!=": operator.ne, "<": operator.lt, "<=": operator.le, ">": operator.gt,
        ">=": operator.ge}
MIN_REDACT_CHARS = 6  # a value shorter than this is not a credible secret, and redacting it would hide plain output
_PUMP_POLL_MS = 50  # how often a reader that is told to stop notices it


@dataclass(frozen=True)
class ActionTarget:
    """What the registry hands the runner as the `target`: the action's id and its declaration."""
    action_id: str
    action: Action


@dataclass(frozen=True)
class _Confirm:
    """The declared confirm, with `{service}` in the reading already filled in."""
    reading: str
    op: str
    value: float
    within_s: float


_CONFIRM_FIELDS = ("reading", "op", "value", "within_s")
_MISSING = object()


def _is_async(reader) -> bool:
    """True for an `async def` function, a bound method or partial of one, and an object whose `__call__` is one."""
    return inspect.iscoroutinefunction(reader) or inspect.iscoroutinefunction(getattr(reader, "__call__", None))


def _name_of(reader) -> str:
    return getattr(reader, "__name__", None) or type(reader).__name__


class _ReaderBroken(Exception):
    """The confirm reader broke its contract, or cancelled itself; `.why` is the machine word."""

    def __init__(self, why: str, detail: str):
        super().__init__(detail)
        self.why, self.detail = why, detail


class _LimitElapsed(Exception):
    """The action's own time limit ran out (and nothing else did)."""


class ActionFailed(DriverError, StepFailed):
    """The command or call did not succeed: it ran and failed, timed out, or could not start at all. The message
    names the action and the limit (an exit code, a status, a time, an exception type) and holds no output and no
    value; `.result` is the full step result (with the UNTRUSTED output).

    A `DriverError`, because the runner acts as the driver of `set_switch` and `run_action` (contract section 6);
    also a `StepFailed`, which is what the job runner turns into a failed job."""

    def __init__(self, message: str, result: dict):
        super().__init__(message)
        self.result = result


REDACTED = "<redacted>"


def _clip(raw: bytes, seen: int, redact: tuple[str, ...] = ()) -> tuple[str, bool]:
    """Decode, replace every `redact` string with `<redacted>`, then cut to 4,000 characters (in that order, so a
    secret that straddles the cut is not left half visible)."""
    text = raw.decode("utf-8", errors="replace")
    for secret in redact:
        text = text.replace(secret, REDACTED)
    return text[:OUTPUT_CHARS], seen > len(raw) or len(text) > OUTPUT_CHARS


def secret_too_short(value: str) -> bool:
    """True when a secret could not be redacted from output: under MIN_REDACT_CHARS, or a `Scheme token` value whose
    token alone is (a server may echo only the token). Contract (z26)."""
    value = value.strip()
    if len(value) < MIN_REDACT_CHARS:
        return True
    return " " in value and len(value.split(None, 1)[1]) < MIN_REDACT_CHARS


def _one_line_value(v) -> bool:
    """A `headers` value fit to send: a non-empty one-line string that is not the raw `{idempotency_key}` token (the
    registry fills that token with the request's key before the step is built; left in, the run has no key)."""
    return isinstance(v, str) and bool(v) and v != IDEMPOTENCY_TOKEN and not any(c in v for c in ("\r", "\n", "\x00"))


def _header_forms(value: str) -> tuple[str, ...]:
    """A header value as a server would print it: whole, and without its scheme word (`Bearer <token>`)."""
    forms = {value}
    if " " in value.strip():
        forms.add(value.strip().split(None, 1)[1])
    return tuple(f for f in forms if len(f) >= MIN_REDACT_CHARS)


def _echo_forms(url: str) -> tuple[str, ...]:
    """The strings a server that echoes a request would print for an env-sourced URL: the whole value, its
    normalised form, the request target (path and query) and the path, each also percent-decoded. Longest first,
    so the whole URL is replaced before the pieces of it."""
    parts = urlsplit(url)
    target = parts.path + (f"?{parts.query}" if parts.query else "")
    forms = {url, target, parts.path}
    try:
        forms.add(str(httpx.URL(url)))
    except httpx.InvalidURL:
        pass  # the call itself will fail on it, as a failed step
    # contract (z26): each path segment and each query value on its own (an echo server prints `args` by itself)
    forms |= {seg for seg in parts.path.split("/")}
    for pair in parts.query.split("&"):
        forms.add(pair.partition("=")[2])
    forms |= {unquote(f) for f in forms} | {unquote(f.replace("+", " ")) for f in forms}
    return tuple(sorted((f for f in forms if len(f) >= MIN_REDACT_CHARS), key=len, reverse=True))


class _Pump(threading.Thread):
    """Reads the child's pipe to its end, keeping the first bytes only, and closes the pipe when it stops.

    It stops at the end of the pipe, or when `done` is set. On POSIX it polls the pipe, so a member that left the
    group (setsid) and still holds the pipe's write end cannot keep this thread blocked in a read, or the pipe's
    read end open, after the step is over. On Windows the job object ends every member when the step ends (the
    pipe then reaches its end), so a plain blocking read is enough."""

    def __init__(self, stream):
        super().__init__(daemon=True)
        self.stream, self.buf, self.seen = stream, bytearray(), 0
        self.done = threading.Event()

    def _keep(self, chunk: bytes) -> None:
        self.seen += len(chunk)
        room = _READ_CAP - len(self.buf)
        if room > 0:
            self.buf += chunk[:room]

    def run(self) -> None:
        try:
            if _group.WINDOWS:
                while chunk := self.stream.read1(4096):
                    self._keep(chunk)
            else:
                fd = self.stream.fileno()
                poller = select.poll()
                poller.register(fd, select.POLLIN)
                while not self.done.is_set():
                    if not poller.poll(_PUMP_POLL_MS):
                        continue
                    chunk = os.read(fd, 4096)  # readable or at its end: this does not block
                    if not chunk:
                        break
                    self._keep(chunk)
        except (OSError, ValueError):
            pass
        finally:
            try:
                self.stream.close()
            except (OSError, ValueError):
                pass


class ActionRunner:
    def __init__(self, env_allow: tuple[str, ...] = DEFAULT_ENV_ALLOW, clock: Callable[[], float] = time.monotonic,
                 http: httpx.AsyncClient | None = None,
                 reader: Callable[[str], Awaitable[float | None]] | None = None, confirm_poll_s: float = CONFIRM_POLL_S):
        self.env_allow = tuple(env_allow)
        self.clock = clock  # for `duration_s` only: a limit never runs on an injected clock
        self.http = http
        self.reader = reader  # reads a TRUSTED reading by name for a `confirm`; None = no action with a confirm runs
        self.confirm_poll_s = confirm_poll_s

    @staticmethod
    def default_client() -> httpx.AsyncClient:
        """The client a call uses when none was injected: no proxy variables, no `.netrc`, no redirects. The ops
        API must never inject its own shared client (its `trust_env` is on, so proxy variables and `.netrc` would
        apply, and `.netrc` can add basic auth for a matching host); inject only a client built the same way, such as
        one that carries the egress proxy explicitly."""
        return httpx.AsyncClient(trust_env=False, follow_redirects=False)

    # ---- the driver interface (contract section 6) ------------------------------------------------
    async def resolve(self, target: ActionTarget) -> str:
        """The action's first target service (the service a request without a `service` param is about)."""
        if not target.action.targets:
            raise ActionRefused([f"action {target.action_id} has no target"])
        return target.action.targets[0]

    async def state(self, target: ActionTarget | None = None) -> dict:
        return {}

    async def check(self, target: ActionTarget, services: Mapping | None = None) -> list[Check]:
        """Read-only proof that the action can start: argv[0] exists, is executable and is not a batch file, or the
        url_env variable is set; plus one record per `headers_env` variable (set or not). Nothing is run and nothing is
        called. `services` is the profile's services (contract section 6); the runner has no use for it. A detail
        names a path or a variable, never a value from the environment, and never a header name."""
        a = target.action

        def one(name: str, ok: bool, detail: str) -> Check:
            return Check(name, MET if ok else NOT_MET, detail, source="action runner")

        if a.argv is not None:
            path = a.argv[0]
            if is_batch_file(path):
                return [one("argv0_executable", False, f"{path} is a batch file (.bat or .cmd); the runner refuses it "
                            "because Windows would run its arguments through cmd.exe")]
            ok = os.path.isfile(path) and os.access(path, os.X_OK)
            return [one("argv0_executable", ok, f"{path} " + ("exists and is executable" if ok
                                                              else "is missing or not executable"))]
        if a.http is None:
            return [one("runnable", False, "the action has neither argv nor http")]
        if a.http.url_env is not None:
            ok = bool(os.environ.get(a.http.url_env))
            out = [one("url_env_set", ok, f"environment variable {a.http.url_env} is "
                       + ("set" if ok else "not set (or empty)"))]
        else:
            out = [one("url_fixed", True, "the url is written in the file; nothing to probe")]
        for var in sorted(set(a.http.headers_env.values())):
            ok = bool(os.environ.get(var))
            out.append(one(f"header_env_set:{var}", ok, f"environment variable {var} (a header value) is "
                           + ("set" if ok else "not set (or empty)")))
            if ok and secret_too_short(os.environ[var]):  # the length only, never the value
                out.append(one(f"secret_too_short:{var}", False,
                               f"environment variable {var} (a header value) is under {MIN_REDACT_CHARS} characters "
                               "(or its token part is); a value that short cannot be kept out of the output"))
        return out

    def steps(self, verb: str, target: ActionTarget, params: dict) -> list[DriverStep]:
        """One step that runs the action. Renders now (and so refuses now) rather than inside the job; the header
        values are read when the step runs."""
        if verb not in VERBS:
            raise ActionRefused([f"the action runner carries out {' and '.join(VERBS)}, not {verb}"])
        if target.action.verb != verb:
            raise ActionRefused([f"action {target.action_id} is a {target.action.verb} action, not {verb}"])
        rendered = render(target.action, params)
        aid = target.action_id
        limit = target.action.timeout_s
        confirm = self._confirm_of(target, params)
        if isinstance(rendered, list) and is_batch_file(rendered[0]):
            raise ActionRefused([f"action {aid} starts a batch file (.bat or .cmd); Windows would run its arguments "
                                 "through cmd.exe, so the runner refuses it on every OS. Point argv[0] at the program "
                                 "itself (an .exe, or a script run by its interpreter)"])
        if isinstance(rendered, list):
            async def fn(token: CancelToken) -> dict:
                return await self._run_argv(aid, rendered, token, limit, confirm)
            wait = max(STOP_WORST_CASE_S, CONFIRM_STOP_S) if confirm else STOP_WORST_CASE_S
            return [DriverStep(f"run_{aid}", fn, longest_wait_s=wait)]
        method, url, body = rendered
        headers_env = tuple(target.action.http.headers_env.items())
        headers_lit = tuple(target.action.http.headers.items())
        if any(not _one_line_value(v) for _, v in headers_lit):
            raise ActionRefused([f"action {aid} sends the request's idempotency key in a header, and this run has none "
                                 "(or the header value is not one line)"])
        if body is not None and any(name.lower() == "content-type" for name, _ in headers_env + headers_lit):
            raise ActionRefused([f"action {aid} sets a Content-Type header and also has a JSON body; the runner sends "
                                 "the body as application/json and will not let a header contradict it. Remove one"])
        # what came from the environment is a secret: keep it out of the stored output, even if the server echoes it
        redact = _echo_forms(url) if target.action.http.url_env is not None else ()

        async def hfn(token: CancelToken) -> dict:
            return await self._run_http(aid, method, url, body, token, redact, headers_env, limit, confirm, headers_lit)
        wait = max(HTTP_STOP_S, CONFIRM_STOP_S) if confirm else HTTP_STOP_S
        return [DriverStep(f"run_{aid}", hfn, longest_wait_s=wait)]

    # ---- confirm (amendment (z14)) ----------------------------------------------------------------
    def _confirm_of(self, target: ActionTarget, params: dict) -> _Confirm | None:
        raw = getattr(target.action, "confirm", None)
        if raw is None:
            return None
        aid = target.action_id
        fields = {}
        for name in _CONFIRM_FIELDS:  # a typed read: a missing or misnamed field is a refusal, never an AttributeError
            got = raw.get(name, _MISSING) if isinstance(raw, Mapping) else getattr(raw, name, _MISSING)
            if got is _MISSING:
                raise ActionRefused([f"action {aid} has a confirm without `{name}` "
                                     f"(it takes {', '.join(_CONFIRM_FIELDS)})"])
            fields[name] = got
        if self.reader is None:
            raise ActionRefused([f"action {aid} has a confirm, but this runner was given no reader to check it with"])
        if not _is_async(self.reader):  # inspected, never called: a sync body would run on the event loop
            raise ActionRefused([f"action {aid}: reader_contract: the reader {_name_of(self.reader)} is not an async "
                                 "function (it must be `async def reader(name)` returning a number or None)"])
        if not isinstance(fields["reading"], str) or not fields["reading"]:
            raise ActionRefused([f"action {aid} has a confirm whose `reading` is not a name"])
        if fields["op"] not in _OPS:
            raise ActionRefused([f"action {aid} has a confirm with an operator the runner does not know "
                                 f"(it takes {', '.join(_OPS)})"])
        within, value = fields["within_s"], fields["value"]
        if isinstance(within, bool) or not isinstance(within, (int, float)) or not 0 < within:
            raise ActionRefused([f"action {aid} has a confirm whose within_s is not a number above 0"])
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ActionRefused([f"action {aid} has a confirm whose value is not a finite number"])
        service = params.get("service") or (target.action.targets[0] if target.action.targets else "")
        return _Confirm(fields["reading"].replace("{service}", service), fields["op"], value, within)

    async def _read_once(self, reading: str, token: CancelToken, room_s: float) -> float | None:
        """One read through the reader, watched like an HTTP call: a kill drops it within CONFIRM_STOP_S, a reader
        that never answers is cut at `room_s`. None, an error or a non-finite number reads as None ("cannot read now");
        a value that is not a number at all (a bool, a string) breaks the reader's contract and fails the step."""
        name = _name_of(self.reader)

        async def go():
            async with asyncio.timeout(max(room_s, 0.001)):
                return await self.reader(reading)  # `steps()` has already refused anything that is not async

        task = asyncio.ensure_future(go())
        task.add_done_callback(lambda t: t.cancelled() or t.exception())  # a call left behind never logs "unretrieved"
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=_HTTP_LOOK_S)
                if not task.done():  # an answer that landed with the kill is read first (the next poll sees the kill)
                    token.check()
            if task.cancelled():  # we did not cancel it (that happens in `finally`) and no kill is asked here
                token.check()
                raise _ReaderBroken("step_cancelled_itself", f"the reader {name} was cancelled while no kill was asked")
            try:
                value = task.result()
            except _ReaderBroken:
                raise
            except Exception:  # noqa: BLE001  (a failing reader is "cannot read now"; its text is never kept)
                return None
            if value is None:
                return None
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise _ReaderBroken("reader_contract", f"the reader {name} returned {type(value).__name__}, where "
                                                       "it must return a number or None")
            return value if math.isfinite(value) else None
        finally:
            if not task.done():
                task.cancel()
                await asyncio.wait({task}, timeout=_HTTP_CANCEL_WAIT_S)  # a reader that ignores this is left behind

    async def _confirm(self, c: _Confirm, token: CancelToken, step_end: float, info: dict) -> dict:
        """Poll until the reading holds, `within_s` passes, or the step's own limit (`step_end`, a monotonic time)
        passes, whichever comes first. A kill raises Cancelled out of here. `info` is filled as it goes, so a kill
        leaves the progress made."""
        end = min(time.monotonic() + c.within_s, step_end)
        while True:
            token.check()
            value = await self._read_once(c.reading, token, end - time.monotonic())
            info["polls"] += 1
            if value is not None:
                info["last"] = value
                if _OPS[c.op](value, c.value):
                    info["met"] = True
                    return info
            now = time.monotonic()
            if now >= end:
                info["limit"] = step_end <= now  # the step's limit ended it, not the confirm's own window
                return info
            await token.sleep(min(self.confirm_poll_s, end - now))

    def _interrupted(self, aid: str, exc: BaseException, token: CancelToken, result: dict, started: float,
                     where: str) -> None:
        """The step was interrupted after its call answered or its command exited (confirm poll, wind-down). Never
        returns. A kill (the token is set, or a Cancelled) raises `Cancelled(text, result)`: the answer is not thrown
        away. Anything else that cancelled the task (an outer timeout, a shutdown) is not a kill: the original
        CancelledError goes on, so asyncio's own timeouts keep working, with the result attached as `.result`."""
        result["duration_s"] = round(self.clock() - started, 3)
        if isinstance(exc, Cancelled) or token.cancelled:
            result["outcome"] = "cancelled_after_call"
            raise Cancelled(f"{aid}: killed {where}, and the step's result is attached", result=result) from None
        result["outcome"] = "interrupted_after_call"
        exc.result = result
        raise exc

    async def _finish_confirm(self, aid: str, result: dict, c: _Confirm, token: CancelToken, step_end: float,
                              started: float, what: str, timeout_s: float) -> dict:
        """The poll after a call that answered (2xx) or a command that exited 0. Returns the result when the reading
        held. A failure raises ActionFailed; a kill raises Cancelled that carries the result (the call did answer)."""
        info = {"reading": c.reading, "op": c.op, "value": c.value, "within_s": c.within_s, "met": False, "polls": 0,
                "last": None}
        result["confirm"] = info
        try:
            await self._confirm(c, token, step_end, info)
        except (Cancelled, asyncio.CancelledError) as exc:
            self._interrupted(aid, exc, token, result, started,
                              f"while waiting for {c.reading} to read {c.op} {c.value:g}; {what}")
        except _ReaderBroken as exc:
            result.update(outcome="failed", why=exc.why, reader=_name_of(self.reader),
                          duration_s=round(self.clock() - started, 3))
            raise ActionFailed(f"{aid}: {exc.why}: {exc.detail}", result) from None
        result["duration_s"] = round(self.clock() - started, 3)
        if info["met"]:
            return result
        raise self._unconfirmed(aid, result, info, what, timeout_s)

    def _unconfirmed(self, aid: str, result: dict, info: dict, what: str, timeout_s: float) -> ActionFailed:
        limit = info.pop("limit", False)
        result["confirm"] = info
        reading = f"{info['reading']} to read {info['op']} {info['value']:g}"
        if limit:
            result["outcome"] = "timeout"
            return ActionFailed(f"{aid}: timed out after {timeout_s:g} s while waiting for {reading}", result)
        result["outcome"] = "failed"
        return ActionFailed(f"{aid}: {what} but {info['reading']} never read {info['op']} {info['value']:g} "
                            f"within {info['within_s']:g} s", result)

    # ---- argv -------------------------------------------------------------------------------------
    def _env(self) -> dict[str, str]:
        return {k: os.environ[k] for k in self.env_allow if k in os.environ}

    async def _stop(self, group: _group.Group) -> None:
        """TERM the group, give it 2 s to end, then KILL whatever is left, then reap the leader."""
        group.terminate()
        end = time.monotonic() + TERM_GRACE_S
        while group.alive() and time.monotonic() < end:
            await asyncio.sleep(_POLL_S)
        group.kill()
        end = time.monotonic() + 1.0
        while group.proc.poll() is None and time.monotonic() < end:
            await asyncio.sleep(_POLL_S)

    async def _stop_shielded(self, group: _group.Group) -> None:
        await asyncio.shield(asyncio.ensure_future(self._stop(group)))

    async def _run_argv(self, aid: str, argv: list[str], token: CancelToken,
                        timeout_s: float = DEFAULT_TIMEOUT_S, confirm: _Confirm | None = None) -> dict:
        token.check()
        started = self.clock()
        deadline = time.monotonic() + timeout_s  # the limit runs on the real clock; self.clock is for duration_s only
        result = {"action": aid, "kind": "argv", "argv": list(argv), "timeout_s": timeout_s}
        try:
            group = _group.spawn(argv, self._env())
        except (OSError, ValueError, UnicodeError) as exc:  # ValueError: a NUL in an element; UnicodeError: a surrogate
            result.update(outcome="failed", exit_code=None, duration_s=round(self.clock() - started, 3),
                          output="", truncated=False, trust="UNTRUSTED")
            raise ActionFailed(f"{aid}: could not start the command ({type(exc).__name__})", result) from None
        pump = _Pump(group.proc.stdout)
        pump.start()
        timed_out = False
        interrupted: BaseException | None = None
        try:
            while group.proc.poll() is None:
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
                await token.sleep(_POLL_S)  # raises Cancelled the moment a kill sets the token
            if timed_out or group.alive():  # timed out, or the command left members of its group behind
                await self._stop_shielded(group)
            end = time.monotonic() + 1.0
            while pump.is_alive() and time.monotonic() < end:
                await asyncio.sleep(_POLL_S)
        except BaseException as exc:  # a kill (Cancelled, CancelledError) or anything else: the group must not outlive us
            answered = not timed_out and group.proc.poll() is not None  # the command had already exited by itself
            await self._stop_shielded(group)
            if not (answered and isinstance(exc, (Cancelled, asyncio.CancelledError))):
                raise
            interrupted = exc  # the wind-down was interrupted: the command did run; the result is built below
        finally:
            pump.done.set()  # a reader still waiting on a pipe that a member outside the group holds gives up now
            group.close()
        end = time.monotonic() + 0.5
        while pump.is_alive() and time.monotonic() < end:  # it closes the pipe as it stops
            await asyncio.sleep(_POLL_S)
        code = group.proc.returncode
        output, truncated = _clip(bytes(pump.buf), pump.seen)
        outcome = "timeout" if timed_out else ("ok" if code == 0 else "failed")
        result.update(outcome=outcome, exit_code=code, duration_s=round(self.clock() - started, 3),
                      output=output, truncated=truncated, trust="UNTRUSTED")
        if interrupted is not None:
            self._interrupted(aid, interrupted, token, result, started,
                              f"while stopping what the command left behind (it had exited with code {code})")
        if outcome == "ok":
            if confirm is not None:  # the group is gone; the poll is the rest of this step, inside its limit
                return await self._finish_confirm(aid, result, confirm, token, deadline, started,
                                                  "the command exited 0", timeout_s)
            return result
        why = f"timed out after {timeout_s:g} s" if timed_out else f"exit code {code}"
        raise ActionFailed(f"{aid}: {why}", result)

    # ---- http -------------------------------------------------------------------------------------
    async def _run_http(self, aid: str, method: str, url: str, body: dict | None, token: CancelToken,
                        redact: tuple[str, ...] = (), headers_env: tuple[tuple[str, str], ...] = (),
                        timeout_s: float = DEFAULT_TIMEOUT_S, confirm: _Confirm | None = None,
                        headers_lit: tuple[tuple[str, str], ...] = ()) -> dict:
        token.check()
        started = self.clock()
        step_end = time.monotonic() + timeout_s
        host = urlsplit(url).hostname or ""
        result = {"action": aid, "kind": "http", "method": method, "host": host, "timeout_s": timeout_s}

        def failed(message: str, outcome: str = "failed") -> ActionFailed:
            result.update(outcome=outcome, status=None, duration_s=round(self.clock() - started, 3),
                          output="", truncated=False, trust="UNTRUSTED")
            return ActionFailed(message, result)

        headers: dict[str, str] = {}
        for name, var in headers_env:  # read now, never earlier; a message names the variable, never a name or value
            value = os.environ.get(var, "")
            if not value:
                raise failed(f"{aid}: environment variable {var} (a header value) is not set (or empty)")
            if secret_too_short(value):
                raise failed(f"{aid}: secret_too_short:{var}: environment variable {var} (a header value) is under "
                             f"{MIN_REDACT_CHARS} characters, so it could not be kept out of the output; nothing was sent")
            if any(c in value for c in ("\r", "\n", "\x00")):
                raise failed(f"{aid}: environment variable {var} (a header value) holds a line break or NUL")
            headers[name] = value
            redact += _header_forms(value)
        for name, value in headers_lit:  # the filled idempotency key: sent, kept out of the stored output like the rest
            headers[name] = value
            redact += _header_forms(value)
        redact = tuple(sorted(set(redact), key=len, reverse=True))

        async def call() -> tuple[int, bytes, int]:
            kw = {} if body is None else {"json": body}
            client = self.http if self.http is not None else self.default_client()
            limit = asyncio.timeout(timeout_s)  # the one clock: httpx's own per-phase timeouts are off
            try:
                try:
                    async with limit:
                        async with client.stream(method, url, headers=headers, timeout=None, follow_redirects=False,
                                                 **kw) as r:
                            raw, seen = bytearray(), 0
                            async for chunk in r.aiter_bytes():
                                seen += len(chunk)
                                if len(raw) < _READ_CAP:
                                    raw += chunk[:_READ_CAP - len(raw)]
                            return r.status_code, bytes(raw), seen
                except TimeoutError:
                    if limit.expired():  # only our own limit makes a "timeout"; any other TimeoutError is a failure
                        raise _LimitElapsed from None
                    raise
            finally:
                if client is not self.http:
                    await client.aclose()

        # The call runs as a task that this step watches, so a kill that only sets the token stops the step within
        # HTTP_STOP_S instead of after the whole request.
        task = asyncio.ensure_future(call())
        task.add_done_callback(lambda t: t.cancelled() or t.exception())  # a call left behind never reports "unretrieved"
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=_HTTP_LOOK_S)
                if not task.done():  # an answer that landed with the kill is read first, so the record carries it
                    token.check()
            status, raw, seen = task.result()
        except _LimitElapsed:
            raise failed(f"{aid}: the {method} call to {host} timed out after {timeout_s:g} s", "timeout") from None
        except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError, UnicodeError) as exc:
            raise failed(f"{aid}: the {method} call to {host} failed ({type(exc).__name__})") from None
        finally:
            if not task.done():
                task.cancel()
                await asyncio.wait({task}, timeout=_HTTP_CANCEL_WAIT_S)  # a call that ignores this is left behind
        output, truncated = _clip(raw, seen, redact)
        ok = 200 <= status < 300
        result.update(outcome="ok" if ok else "failed", status=status, duration_s=round(self.clock() - started, 3),
                      output=output, truncated=truncated, trust="UNTRUSTED")
        if ok:
            if confirm is not None:
                return await self._finish_confirm(aid, result, confirm, token, step_end, started,
                                                  f"the call answered {status}", timeout_s)
            return result
        raise ActionFailed(f"{aid}: the {method} call to {host} answered {status}", result)
