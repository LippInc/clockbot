"""Watchdog for the public demo stack: resets via chaos POST /reset when idle and unhealthy
for 20 minutes (checked every 10 minutes), and once a day at 04:00 UTC when idle."""
from __future__ import annotations

import asyncio
import contextlib
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable

import httpx

from .app import _is_open, _product_incidents


@dataclass
class WatchdogSettings:
    chaos_url: str = "http://chaos:8090"
    status_url: str = "http://dashboard:8080/api/status"
    incidents_url: str = "http://dashboard:8080/api/incidents"
    poll_interval_s: float = 600.0
    idle_unhealthy_s: float = 1200.0
    daily_reset_utc_hour: int = 4
    reset_timeout_s: float = 180.0

    @classmethod
    def from_env(cls) -> "WatchdogSettings":
        return cls(
            chaos_url=os.environ.get("CHAOS_URL", "http://chaos:8090").rstrip("/"),
            status_url=os.environ.get("STATUS_URL", "http://dashboard:8080/api/status").rstrip("/"),
            incidents_url=os.environ.get("INCIDENTS_URL", "http://dashboard:8080/api/incidents").rstrip("/"),
            poll_interval_s=float(os.environ.get("WATCHDOG_POLL_S", "600")),
            idle_unhealthy_s=float(os.environ.get("WATCHDOG_IDLE_UNHEALTHY_S", "1200")),
            daily_reset_utc_hour=int(os.environ.get("WATCHDOG_DAILY_UTC_HOUR", "4")),
            reset_timeout_s=float(os.environ.get("WATCHDOG_RESET_TIMEOUT_S", "180")),
        )


class Watchdog:
    """Periodic health and daily-reset watchdog using chaos POST /reset."""

    def __init__(
        self,
        settings: WatchdogSettings,
        http: httpx.AsyncClient,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.settings = settings
        self.http = http
        self.clock = clock
        self.last_open_at: float = clock()
        self.last_daily_reset_day: str | None = None

    async def _read_json(self, url: str) -> tuple[bool, dict | None]:
        try:
            r = await self.http.get(url, timeout=5.0)
            if r.status_code != 200:
                return False, None
            body = r.json()
            return isinstance(body, dict), body if isinstance(body, dict) else None
        except (httpx.HTTPError, ValueError):
            return False, None

    async def _reset(self) -> bool:
        try:
            r = await self.http.post(
                f"{self.settings.chaos_url}/reset",
                timeout=self.settings.reset_timeout_s,
            )
            return r.status_code == 200
        except httpx.HTTPError:
            return False

    async def step(self) -> str:
        now = self.clock()
        inc_ok, inc_body = await self._read_json(self.settings.incidents_url)
        st_ok, st_body = await self._read_json(self.settings.status_url)
        ch_ok, ch_body = await self._read_json(f"{self.settings.chaos_url}/status")

        open_incident = False
        if inc_ok and inc_body is not None:
            rows = _product_incidents(inc_body.get("incidents"))
            open_incident = any(_is_open(r) for r in rows)

        active_run = ch_body.get("active_run") if (ch_ok and ch_body is not None) else None

        if open_incident:
            self.last_open_at = now
            return "open"

        if active_run is not None:
            return "busy"

        utc_now = datetime.fromtimestamp(now, tz=timezone.utc)
        today = utc_now.strftime("%Y-%m-%d")
        if (
            utc_now.hour == self.settings.daily_reset_utc_hour
            and self.last_daily_reset_day != today
            and active_run is None
        ):
            if await self._reset():
                self.last_daily_reset_day = today
                self.last_open_at = now
                return "daily_reset"
            return "reset_failed"

        quiet = (
            inc_ok
            and st_ok
            and ch_ok
            and st_body is not None
            and not st_body.get("errors")
            and bool((st_body.get("headline") or {}).get("quiet"))
            and active_run is None
        )
        if not quiet and (now - self.last_open_at) >= self.settings.idle_unhealthy_s:
            if await self._reset():
                self.last_open_at = now
                return "unhealthy_reset"
            return "reset_failed"

        return "ok"


async def run_forever(settings: WatchdogSettings | None = None) -> None:
    st = settings or WatchdogSettings.from_env()
    async with httpx.AsyncClient(timeout=httpx.Timeout(10.0)) as client:
        wd = Watchdog(st, client)
        while True:
            with contextlib.suppress(Exception):
                await wd.step()
            await asyncio.sleep(st.poll_interval_s)


if __name__ == "__main__":
    asyncio.run(run_forever())
