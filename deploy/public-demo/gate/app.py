"""Break gate: sits between Caddy and sandbox chaos to enforce one break at a time,
cooldown, per-IP and daily UTC budgets, and reset via chaos POST /reset."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import math
import os
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

PRODUCT_MODES = ("RULES", "LIVE")
BUSY_MESSAGE = "Clockbot is working on another visitor's break right now. Watch it live below."
DAILY_CAP_MESSAGE = "Today's demo budget is used up; it resets at 00:00 UTC."


def _utc_day(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")


def _bool_env(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes")


@dataclass
class GateSettings:
    """Configurable gate limits and upstream endpoints."""

    chaos_url: str = "http://chaos:8090"
    incidents_url: str = "http://agent:7100/v1/incidents"
    cooldown_s: float = 60.0
    ip_limit: int = 6
    ip_window_s: float = 3600.0
    daily_limit: int = 150
    break_grace_s: float = 240.0
    client_ip_header: str = "X-Real-IP"
    poll_interval_s: float = 2.0
    reset_timeout_s: float = 180.0
    enable_background_poll: bool = True
    state_file: str | None = None

    @classmethod
    def from_env(cls) -> "GateSettings":
        incidents = os.environ.get("GATE_INCIDENTS_URL")
        if not incidents:
            agent = os.environ.get("AGENT_URL", "http://agent:7100").rstrip("/")
            incidents = f"{agent}/v1/incidents"
        return cls(
            chaos_url=os.environ.get("CHAOS_URL", "http://chaos:8090").rstrip("/"),
            incidents_url=incidents.rstrip("/"),
            cooldown_s=float(os.environ.get("GATE_COOLDOWN_S", "60")),
            ip_limit=int(os.environ.get("GATE_IP_LIMIT", "6")),
            ip_window_s=float(os.environ.get("GATE_IP_WINDOW_S", "3600")),
            daily_limit=int(os.environ.get("GATE_DAILY_LIMIT", "150")),
            break_grace_s=float(os.environ.get("GATE_BREAK_GRACE_S", "240")),
            client_ip_header=os.environ.get("GATE_CLIENT_IP_HEADER", "X-Real-IP"),
            poll_interval_s=float(os.environ.get("GATE_POLL_INTERVAL_S", "2")),
            reset_timeout_s=float(os.environ.get("GATE_RESET_TIMEOUT_S", "180")),
            enable_background_poll=_bool_env("GATE_BACKGROUND_POLL", True),
            state_file=os.environ.get("GATE_STATE_FILE") or None,
        )


def _product_incidents(rows: object) -> list[dict]:
    if not isinstance(rows, list):
        return []
    return [
        r for r in rows
        if isinstance(r, dict) and (not isinstance(r.get("mode"), str) or r["mode"] in PRODUCT_MODES)
    ]


def _is_open(row: dict) -> bool:
    phase = row.get("phase")
    if isinstance(phase, str) and phase:
        return phase != "closed"
    return row.get("outcome") is None


class BreakGate:
    """State machine enforcing public-demo safety and rate limits (persists salted IP hashes and the surprise reveal map only)."""

    def __init__(
        self,
        settings: GateSettings,
        http: httpx.AsyncClient,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.settings = settings
        self.http = http
        self.clock = clock
        self.lock = asyncio.Lock()

        self.allowed_scenarios: set[str] | None = None
        self.scenario_titles: dict[str, str] = {}
        self.surprises: dict[str, str] = {}  # run_id -> template, revealed only after the run closes
        self.last_surprise: str | None = None  # the last fault Surprise me picked: never picked twice in a row
        self._reveal_synced_at: float = -1e18  # last upstream read done for a public GET /reveal
        self.in_flight: bool = False
        self.saw_open: bool = False
        self.last_seen_open: bool = False
        self.needs_reset: bool = False
        self.last_break_at: float | None = None
        self.closed_at: float | None = None
        self.known_ids_at_break: set[str] = set()
        self.cached_active_run: str | None = None
        self.has_status_snapshot: bool = False
        self.resetting: bool = False
        self._break_seq: int = 0

        self.ip_salt: str = secrets.token_hex(16)
        self.ip_hits: dict[str, list[float]] = {}
        self.daily_day: str = _utc_day(clock())
        self.daily_count: int = 0
        self._load_state()

    def _ip_key(self, ip: str) -> str:
        return hashlib.sha256(f"{self.ip_salt}:{ip}".encode("utf-8")).hexdigest()[:24]

    def _load_state(self) -> None:
        if not self.settings.state_file:
            return
        path = Path(self.settings.state_file)
        if not path.is_file():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        if isinstance(data.get("ip_salt"), str) and data["ip_salt"]:
            self.ip_salt = data["ip_salt"]
        if isinstance(data.get("daily_day"), str) and isinstance(data.get("daily_count"), int):
            self.daily_day = data["daily_day"]
            self.daily_count = max(0, data["daily_count"])
        raw_hits = data.get("ip_hits")
        if isinstance(raw_hits, dict):
            self.ip_hits = {
                str(k): [float(t) for t in v if isinstance(t, (int, float))]
                for k, v in raw_hits.items()
                if isinstance(v, list)
            }
        self.in_flight = bool(data.get("in_flight", False))
        self.saw_open = bool(data.get("saw_open", False))
        self.needs_reset = bool(data.get("needs_reset", False))
        if isinstance(data.get("last_break_at"), (int, float)):
            self.last_break_at = float(data["last_break_at"])
        if isinstance(data.get("closed_at"), (int, float)):
            self.closed_at = float(data["closed_at"])
        if isinstance(data.get("known_ids_at_break"), list):
            self.known_ids_at_break = {str(x) for x in data["known_ids_at_break"]}
        raw_surprises = data.get("surprises")
        if isinstance(raw_surprises, dict):
            self.surprises = {
                str(k): str(v)
                for k, v in raw_surprises.items()
                if isinstance(k, str) and isinstance(v, str)
            }
            self._prune_surprises()
        now = self.clock()
        self._roll_day(now)
        self._prune_ips(now)

    def _save_state(self) -> None:
        if not self.settings.state_file:
            return
        path = Path(self.settings.state_file)
        payload = {
            "ip_salt": self.ip_salt,
            "daily_day": self.daily_day,
            "daily_count": self.daily_count,
            "ip_hits": self.ip_hits,
            "in_flight": self.in_flight,
            "saw_open": self.saw_open,
            "needs_reset": self.needs_reset,
            "last_break_at": self.last_break_at,
            "closed_at": self.closed_at,
            "known_ids_at_break": sorted(self.known_ids_at_break),
            "surprises": self.surprises,
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            pass

    def client_ip(self, request: Request) -> str:
        raw = request.headers.get(self.settings.client_ip_header, "")
        ip = raw.split(",", 1)[0].strip()
        return ip or "unknown"

    def _roll_day(self, now: float) -> None:
        today = _utc_day(now)
        if today != self.daily_day:
            self.daily_day = today
            self.daily_count = 0

    def _prune_ips(self, now: float) -> None:
        cutoff = now - self.settings.ip_window_s
        stale = []
        for ip, hits in self.ip_hits.items():
            kept = [t for t in hits if t > cutoff]
            if kept:
                self.ip_hits[ip] = kept
            else:
                stale.append(ip)
        for ip in stale:
            del self.ip_hits[ip]

    def _prune_surprises(self) -> None:
        while len(self.surprises) > 200:
            del self.surprises[next(iter(self.surprises))]

    async def fetch_scenarios(self, refresh: bool = False) -> dict:
        r = await self.http.get(f"{self.settings.chaos_url}/scenarios", timeout=5.0)
        r.raise_for_status()
        data = r.json()
        items = data.get("scenarios") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise ValueError("chaos /scenarios returned invalid shape")
        names = {str(item["name"]) for item in items if isinstance(item, dict) and item.get("name")}
        self.scenario_titles = {
            str(item["name"]): str(item.get("title") or item["name"])
            for item in items
            if isinstance(item, dict) and item.get("name")
        }
        if refresh or self.allowed_scenarios is None:
            self.allowed_scenarios = names
        return {"scenarios": items}

    async def _ensure_allowed(self, name: str) -> bool:
        if self.allowed_scenarios is None:
            await self.fetch_scenarios(refresh=True)
        return name in (self.allowed_scenarios or set())

    async def _read_world(self) -> tuple[list[dict], str | None]:
        inc_resp, status_resp = await asyncio.gather(
            self.http.get(self.settings.incidents_url, timeout=5.0),
            self.http.get(f"{self.settings.chaos_url}/status", timeout=5.0),
        )
        inc_resp.raise_for_status()
        status_resp.raise_for_status()
        inc_json = inc_resp.json()
        status_json = status_resp.json()
        rows = _product_incidents(inc_json.get("incidents") if isinstance(inc_json, dict) else None)
        active_run = status_json.get("active_run") if isinstance(status_json, dict) else None
        return rows, active_run

    async def _post_reset(self) -> None:
        r = await self.http.post(
            f"{self.settings.chaos_url}/reset",
            timeout=self.settings.reset_timeout_s,
        )
        r.raise_for_status()

    async def _reset_chaos(self) -> None:
        await self._post_reset()
        self.needs_reset = False
        self.cached_active_run = None
        self._save_state()

    def _apply_world(self, now: float, rows: list[dict], active_run: str | None) -> tuple[str | None, list[dict], str | None]:
        """Update lifecycle flags from observed incidents + chaos status without holding lock across I/O."""
        self.cached_active_run = active_run
        self.has_status_snapshot = True
        open_now = any(_is_open(r) for r in rows)
        current_ids = {str(r["id"]) for r in rows if r.get("id")}
        prev_flags = (self.in_flight, self.saw_open, self.needs_reset, self.closed_at)

        if open_now:
            if self.in_flight:
                self.saw_open = True
            self.last_seen_open = True
            if (self.in_flight, self.saw_open, self.needs_reset, self.closed_at) != prev_flags:
                self._save_state()
            return "busy", rows, active_run

        if self.in_flight:
            new_ids = current_ids - self.known_ids_at_break
            if self.saw_open or new_ids:
                self.in_flight = False
                self.saw_open = False
                self.last_seen_open = False
                self.closed_at = now
            elif active_run is not None or (
                self.last_break_at is not None and (now - self.last_break_at) < self.settings.break_grace_s
            ):
                return "busy", rows, active_run
            else:
                self.in_flight = False
                self.saw_open = False
                self.last_seen_open = False
                self.closed_at = now
        elif self.last_seen_open:
            self.last_seen_open = False
            self.closed_at = now
            self.needs_reset = True
        elif not self.needs_reset and active_run is not None:
            # Gate restarted mid-break before the alert fired: adopt active_run so the first poll does not reset it.
            self.in_flight = True
            self.saw_open = False
            self.needs_reset = True
            if self.last_break_at is None:
                self.last_break_at = now
            if not self.known_ids_at_break:
                self.known_ids_at_break = current_ids
            self._save_state()
            return "busy", rows, active_run

        if (self.in_flight, self.saw_open, self.needs_reset, self.closed_at) != prev_flags:
            self._save_state()

        if self.closed_at is not None and (now - self.closed_at) < self.settings.cooldown_s:
            return "cooldown", rows, active_run

        return None, rows, active_run

    async def _sync_state(self, now: float, reset_if_needed: bool) -> tuple[str | None, list[dict], str | None]:
        """Inspect agent incidents + chaos status, update lifecycle flags, and optionally reset when idle.
        Returns (busy_reason, product_rows, active_run) where busy_reason is None | 'busy' | 'cooldown'."""
        rows, active_run = await self._read_world()
        state, rows, active_run = self._apply_world(now, rows, active_run)

        if reset_if_needed and state != "busy" and (self.needs_reset or active_run is not None):
            await self._reset_chaos()
            active_run = None

        return state, rows, active_run

    async def poll_once(self) -> None:
        async with self.lock:
            if self.resetting:
                return
            seq = self._break_seq

        try:
            rows, active_run = await self._read_world()
        except (httpx.HTTPError, ValueError):
            return

        do_reset = False
        async with self.lock:
            if seq != self._break_seq or self.resetting:
                return
            state, _, active_run = self._apply_world(self.clock(), rows, active_run)
            # Reset only when idle, never during the cool-down: the grader keeps checking for hold_s (90 s) after the
            # close and needs the fault in place; a reset at the close marked live runs "not graded" (2026-11-30).
            if state is None and (self.needs_reset or active_run is not None):
                self.resetting = True
                do_reset = True

        if not do_reset:
            return

        reset_ok = False
        try:
            await self._post_reset()
            reset_ok = True
        except httpx.HTTPError:
            pass
        finally:
            async with self.lock:
                self.resetting = False
                if reset_ok and seq == self._break_seq:
                    self.needs_reset = False
                    self.cached_active_run = None
                    self._save_state()

    async def handle_break(self, name: str, ip: str, *, hide: bool = False) -> JSONResponse:
        async with self.lock:
            if self.resetting:
                return JSONResponse({"detail": "Resetting the sandbox after the last incident. Try again shortly."}, status_code=409)
            now = self.clock()
            self._roll_day(now)
            self._prune_ips(now)

            try:
                allowed = await self._ensure_allowed(name)
            except (httpx.HTTPError, ValueError):
                return JSONResponse({"detail": "fault injector is unreachable"}, status_code=503)
            if not allowed:
                if hide:
                    return JSONResponse({"detail": "no faults to pick from right now"}, status_code=503)
                return JSONResponse({"detail": f"unknown scenario {name}"}, status_code=404)

            try:
                state, rows, active_run = await self._sync_state(now, reset_if_needed=False)
            except (httpx.HTTPError, ValueError):
                return JSONResponse({"detail": "sandbox status is unavailable; try again shortly"}, status_code=503)

            if state == "busy":
                return JSONResponse({"detail": BUSY_MESSAGE}, status_code=409)
            if state == "cooldown":
                rem = max(1, math.ceil(self.settings.cooldown_s - (now - (self.closed_at or now))))
                return JSONResponse(
                    {"detail": f"Cooling down after the last incident. Try again in {rem} s."},
                    status_code=409,
                )

            if self.daily_count >= self.settings.daily_limit:
                return JSONResponse({"detail": DAILY_CAP_MESSAGE}, status_code=429)

            ip_key = self._ip_key(ip)
            if len(self.ip_hits.get(ip_key, [])) >= self.settings.ip_limit:
                return JSONResponse(
                    {"detail": f"Rate limit reached ({self.settings.ip_limit} breaks per hour). Please wait and try again."},
                    status_code=429,
                )

            # Ensure sandbox is clean via the README reset flow before injecting the next break.
            if self.needs_reset or active_run is not None:
                try:
                    await self._reset_chaos()
                except httpx.HTTPError:
                    return JSONResponse({"detail": "sandbox reset failed; try again shortly"}, status_code=503)

            try:
                # Forward an empty POST only; never forward body fields such as seed or force.
                r = await self.http.post(f"{self.settings.chaos_url}/break/{name}", timeout=60.0)
            except httpx.HTTPError:
                return JSONResponse({"detail": "fault injector did not answer"}, status_code=503)

            try:
                body = r.json()
            except ValueError:
                body = {"detail": r.text[:300]}

            if 200 <= r.status_code < 300:
                self.ip_hits.setdefault(ip_key, []).append(now)
                self.daily_count += 1
                self.in_flight = True
                self.saw_open = False
                self.needs_reset = True
                self.last_break_at = now
                self.known_ids_at_break = {str(row["id"]) for row in rows if row.get("id")}
                self._break_seq += 1
                run_id = None
                if isinstance(body, dict) and body.get("run_id"):
                    run_id = str(body["run_id"])
                    self.cached_active_run = run_id
                    self.has_status_snapshot = True
                if hide:
                    self.last_surprise = name
                if hide and run_id:
                    self.surprises[run_id] = name
                    self._prune_surprises()
                self._save_state()
                if hide:
                    # a surprise names its fault only through /reveal, after the run closes
                    out = {k: body[k] for k in ("run_id", "injected_at") if isinstance(body, dict) and k in body}
                    return JSONResponse(out, status_code=r.status_code)
                out = {
                    k: body[k]
                    for k in ("run_id", "template", "injected_at")
                    if isinstance(body, dict) and k in body
                }
                return JSONResponse(out, status_code=r.status_code)
            if hide:
                # never echo the fault injector's error body for a hidden pick
                return JSONResponse({"detail": "the fault did not go in; try again"}, status_code=r.status_code)
            return JSONResponse(body, status_code=r.status_code)

    async def handle_surprise(self, ip: str) -> JSONResponse:
        """Pick a page scenario server-side and break with it; the response never names the fault."""
        async with self.lock:
            if self.resetting:
                return JSONResponse({"detail": "Resetting the sandbox after the last incident. Try again shortly."}, status_code=409)

        # the fault list is read and the pick made outside the lock (GET /scenarios reads it the same way);
        # handle_break re-checks the reset, every limit and the allowed list under it
        try:
            await self.fetch_scenarios(refresh=True)
        except (httpx.HTTPError, ValueError):
            return JSONResponse({"detail": "fault injector is unreachable"}, status_code=503)
        names = sorted(self.allowed_scenarios or set())
        if not names:
            return JSONResponse({"detail": "no faults to pick from right now"}, status_code=503)
        # read outside the lock: two presses at the same moment may pick the same name, but handle_break serializes them
        # and refuses the second as busy (409), so no fault ever runs twice in a row
        if len(names) > 1 and self.last_surprise in names:
            names = [n for n in names if n != self.last_surprise]  # never the same fault twice in a row
        name = secrets.choice(names)
        return await self.handle_break(name, ip, hide=True)

    async def handle_reveal(self, run_id: str) -> JSONResponse:
        """Name a surprise run's fault only once the run has closed; never in error bodies."""
        async with self.lock:
            name = self.surprises.get(run_id)
            if name is None:
                return JSONResponse({"detail": "No hidden fault for that run id."}, status_code=404)
            now = self.clock()
            if now - self._reveal_synced_at >= self.settings.poll_interval_s:
                # at most one upstream read per poll interval however many public GETs arrive: this path takes the
                # global lock and has no rate limit of its own
                self._reveal_synced_at = now
                try:
                    await self._sync_state(now, reset_if_needed=False)
                except (httpx.HTTPError, ValueError):
                    pass  # judge from what we already know
            if self.in_flight or self.closed_at is None:
                return JSONResponse({"revealed": False})
            return JSONResponse({
                "revealed": True,
                "template": name,
                "title": self.scenario_titles.get(name, name),
            })


def create_app(
    settings: GateSettings | None = None,
    http: httpx.AsyncClient | None = None,
    clock: Callable[[], float] = time.time,
) -> FastAPI:
    st = settings or GateSettings.from_env()
    owns_http = http is None
    client = http or httpx.AsyncClient(timeout=httpx.Timeout(10.0))
    gate = BreakGate(st, client, clock=clock)

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI):
        stop = asyncio.Event()
        task: asyncio.Task | None = None
        if st.enable_background_poll:
            async def loop() -> None:
                while not stop.is_set():
                    await gate.poll_once()
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(stop.wait(), timeout=st.poll_interval_s)

            task = asyncio.create_task(loop())
        try:
            yield
        finally:
            stop.set()
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            if owns_http:
                await client.aclose()

    app = FastAPI(title="Clockbot break gate", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.gate = gate

    @app.get("/scenarios")
    async def scenarios():
        try:
            return await gate.fetch_scenarios(refresh=True)
        except (httpx.HTTPError, ValueError):
            return JSONResponse({"detail": "fault injector is unreachable"}, status_code=503)

    @app.get("/status")
    async def status():
        if gate.has_status_snapshot:
            return {"active_run": gate.cached_active_run}
        try:
            r = await gate.http.get(f"{gate.settings.chaos_url}/status", timeout=5.0)
            r.raise_for_status()
            data = r.json()
            active_run = data.get("active_run") if isinstance(data, dict) else None
            gate.cached_active_run = active_run
            gate.has_status_snapshot = True
            return {"active_run": active_run}
        except (httpx.HTTPError, ValueError):
            return JSONResponse({"detail": "fault injector is unreachable"}, status_code=503)

    @app.post("/break/{name}")
    async def break_it(name: str, request: Request):
        return await gate.handle_break(name, gate.client_ip(request))

    @app.post("/surprise")
    async def surprise(request: Request):
        return await gate.handle_surprise(gate.client_ip(request))

    @app.get("/reveal/{run_id}")
    async def reveal(run_id: str):
        return await gate.handle_reveal(run_id)

    return app
