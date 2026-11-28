"""Carry out a declared action that the ops API has already allowed: `set_switch` and `run_action`.

`ActionRunner.steps(verb, target, params)` is the driver interface of contract section 6, so the registry can
treat the runner as the driver of these two verbs. A step runs one declared command or one declared HTTP call:

* argv: no shell, no stdin, an environment built only from `env_allow` names, its own process group (Windows: job
  object), a working folder at the root. On a kill, a timeout or members left behind, the group gets TERM, then
  KILL after 2 s, and is reaped, so a grandchild stops with its parent. Nothing the command leaves behind in its
  group survives the step.
* http: one request, 10 s, no redirects, no retries, on the runner's own client (no proxy variables, no `.netrc`; see
  `ActionRunner.default_client`). A value read from the environment is replaced by `<redacted>` in the stored output.

What the command or the server printed is kept (at most 4,000 characters) as `output` next to `trust: "UNTRUSTED"`.
Code never parses it, never decides on it and never logs it without that tag.
"""
from __future__ import annotations

import asyncio
import os
import select
import threading
import time
from dataclasses import dataclass
from typing import Callable
from urllib.parse import unquote, urlsplit

import httpx

from clockbot.drivers.base import Check, DriverError
from clockbot.opsapi.jobs import CancelToken, Step, StepFailed
from clockbot.opsapi.preconditions import MET, NOT_MET
from clockbot.profile.schema import Action

from . import _group
from .render import ActionRefused, is_batch_file, render

VERBS = ("set_switch", "run_action")
DEFAULT_ENV_ALLOW = ("PATH", "LANG", "LC_ALL", "TZ")
OUTPUT_CHARS = 4000
_READ_CAP = OUTPUT_CHARS * 4  # bytes kept from the pipe; more is read and dropped so the command never blocks on it
HTTP_TIMEOUT_S = 10.0
DEFAULT_TIMEOUT_S = 60.0
TERM_GRACE_S = 2.0
_POLL_S = 0.02
_PUMP_POLL_MS = 50  # how often a reader that is told to stop notices it


@dataclass(frozen=True)
class ActionTarget:
    """What the registry hands the runner as the `target`: the action's id and its declaration."""
    action_id: str
    action: Action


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
    forms |= {unquote(f) for f in forms}
    return tuple(sorted((f for f in forms if len(f) > 1), key=len, reverse=True))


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
                 http: httpx.AsyncClient | None = None, timeout_s: float = DEFAULT_TIMEOUT_S):
        if not 0 < timeout_s <= 600:
            raise ValueError("timeout_s must be above 0 and at most 600")
        self.env_allow = tuple(env_allow)
        self.clock = clock
        self.http = http
        self.timeout_s = float(timeout_s)

    @staticmethod
    def default_client() -> httpx.AsyncClient:
        """The client a call uses when none was injected: no proxy variables, no `.netrc`, no redirects. The ops
        API must never inject its own shared client (its `trust_env` is on, so proxy variables and `.netrc` would
        apply, and `.netrc` can add basic auth for a matching host); inject only a client built the same way, such as
        one that carries the egress proxy explicitly."""
        return httpx.AsyncClient(trust_env=False, follow_redirects=False)

    # ---- the driver interface (contract section 6) ------------------------------------------------
    def resolve(self, target: ActionTarget) -> str:
        """The action's first target service (the service a request without a `service` param is about)."""
        if not target.action.targets:
            raise ActionRefused([f"action {target.action_id} has no target"])
        return target.action.targets[0]

    def state(self, target: ActionTarget | None = None) -> dict:
        return {}

    def check(self, target: ActionTarget) -> list[Check]:
        """Read-only proof that the action can start: argv[0] exists, is executable and is not a batch file, or the
        url_env variable is set. Nothing is run and nothing is called. A detail names a path or a variable, never a
        value from the environment."""
        a = target.action

        def one(name: str, ok: bool, detail: str) -> list[Check]:
            return [Check(name, MET if ok else NOT_MET, detail, source="action runner")]

        if a.argv is not None:
            path = a.argv[0]
            if is_batch_file(path):
                return one("argv0_executable", False, f"{path} is a batch file (.bat or .cmd); the runner refuses it "
                           "because Windows would run its arguments through cmd.exe")
            ok = os.path.isfile(path) and os.access(path, os.X_OK)
            return one("argv0_executable", ok, f"{path} " + ("exists and is executable" if ok
                                                             else "is missing or not executable"))
        if a.http is not None and a.http.url_env is not None:
            ok = bool(os.environ.get(a.http.url_env))
            return one("url_env_set", ok, f"environment variable {a.http.url_env} is "
                       + ("set" if ok else "not set (or empty)"))
        if a.http is not None:
            return one("url_fixed", True, "the url is written in the file; nothing to probe")
        return one("runnable", False, "the action has neither argv nor http")

    def steps(self, verb: str, target: ActionTarget, params: dict) -> list[Step]:
        """One step that runs the action. Renders now (and so refuses now) rather than inside the job."""
        if verb not in VERBS:
            raise ActionRefused([f"the action runner carries out {' and '.join(VERBS)}, not {verb}"])
        if target.action.verb != verb:
            raise ActionRefused([f"action {target.action_id} is a {target.action.verb} action, not {verb}"])
        rendered = render(target.action, params)
        aid = target.action_id
        if isinstance(rendered, list) and is_batch_file(rendered[0]):
            raise ActionRefused([f"action {aid} starts a batch file (.bat or .cmd); Windows would run its arguments "
                                 "through cmd.exe, so the runner refuses it on every OS. Point argv[0] at the program "
                                 "itself (an .exe, or a script run by its interpreter)"])
        if isinstance(rendered, list):
            async def fn(token: CancelToken) -> dict:
                return await self._run_argv(aid, rendered, token)
        else:
            method, url, body = rendered
            # what came from the environment is a secret: keep it out of the stored output, even if the server echoes it
            redact = _echo_forms(url) if target.action.http.url_env is not None else ()

            async def fn(token: CancelToken) -> dict:
                return await self._run_http(aid, method, url, body, token, redact)
        return [Step(f"run_{aid}", fn)]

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

    async def _run_argv(self, aid: str, argv: list[str], token: CancelToken) -> dict:
        token.check()
        started = self.clock()
        result = {"action": aid, "kind": "argv", "argv": list(argv)}
        try:
            group = _group.spawn(argv, self._env())
        except (OSError, ValueError, UnicodeError) as exc:  # ValueError: a NUL in an element; UnicodeError: a surrogate
            result.update(outcome="failed", exit_code=None, duration_s=round(self.clock() - started, 3),
                          output="", truncated=False, trust="UNTRUSTED")
            raise ActionFailed(f"{aid}: could not start the command ({type(exc).__name__})", result) from None
        pump = _Pump(group.proc.stdout)
        pump.start()
        timed_out = False
        try:
            deadline = time.monotonic() + self.timeout_s  # the limit runs on the real clock; self.clock is for duration_s only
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
        except BaseException:  # a kill (Cancelled, CancelledError) or anything else: the group must not outlive us
            await self._stop_shielded(group)
            raise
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
        if outcome == "ok":
            return result
        why = f"timed out after {self.timeout_s:g} s" if timed_out else f"exit code {code}"
        raise ActionFailed(f"{aid}: {why}", result)

    # ---- http -------------------------------------------------------------------------------------
    async def _run_http(self, aid: str, method: str, url: str, body: dict | None, token: CancelToken,
                        redact: tuple[str, ...] = ()) -> dict:
        token.check()
        started = self.clock()
        host = urlsplit(url).hostname or ""
        result = {"action": aid, "kind": "http", "method": method, "host": host}

        async def call(client: httpx.AsyncClient) -> tuple[int, bytes, int]:
            kw = {} if body is None else {"json": body}
            async with client.stream(method, url, timeout=HTTP_TIMEOUT_S, follow_redirects=False, **kw) as r:
                raw, seen = bytearray(), 0
                async for chunk in r.aiter_bytes():
                    seen += len(chunk)
                    if len(raw) < _READ_CAP:
                        raw += chunk[:_READ_CAP - len(raw)]
                return r.status_code, bytes(raw), seen

        try:
            async with asyncio.timeout(HTTP_TIMEOUT_S):
                if self.http is not None:
                    status, raw, seen = await call(self.http)
                else:
                    async with self.default_client() as client:
                        status, raw, seen = await call(client)
        except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, OSError, ValueError, UnicodeError) as exc:
            result.update(outcome="failed", status=None, duration_s=round(self.clock() - started, 3),
                          output="", truncated=False, trust="UNTRUSTED")
            raise ActionFailed(f"{aid}: the {method} call to {host} failed ({type(exc).__name__})", result) from None
        output, truncated = _clip(raw, seen, redact)
        ok = 200 <= status < 300
        result.update(outcome="ok" if ok else "failed", status=status, duration_s=round(self.clock() - started, 3),
                      output=output, truncated=truncated, trust="UNTRUSTED")
        if ok:
            return result
        raise ActionFailed(f"{aid}: the {method} call to {host} answered {status}", result)
