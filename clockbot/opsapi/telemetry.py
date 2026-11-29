"""Trusted telemetry the ops API reads for itself: Prometheus, the platform, Docker, probes, disk.

Every read either returns a value or raises SourceError. Callers turn a SourceError into
"not checked", never into "fine" or "not met". An empty Prometheus result or a NaN is None,
which means UNKNOWN.
"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import socket
import time
from dataclasses import dataclass
from pathlib import Path

import httpx

from . import config, gzname

ROTATED = re.compile(r"^app\.log\.(\d{1,4})$")


class SourceError(Exception):
    def __init__(self, source: str, detail: str):
        super().__init__(f"{source}: {detail}")
        self.source = source
        self.detail = detail


def _color_selector(color: str) -> str:
    if color not in ("blue", "green"):
        raise ValueError("color must be blue or green")
    return f'color="{color}"'


# Named queries: the only PromQL the ops API runs. `{c}` is replaced by a validated color selector.
QUERIES: dict[str, str] = {
    # A numerator with no series yet is a real zero (`or vector(0)`); an empty denominator (no scrape) stays no data.
    "error_ratio_5xx": '(sum(rate(shop_http_requests_total{{{c},status=~"5.."}}[1m])) or vector(0)) / sum(rate(shop_http_requests_total{{{c}}}[1m]))',
    "error_ratio_all": '(sum(rate(shop_http_requests_total{{{c},status=~"[45].."}}[1m])) or vector(0)) / sum(rate(shop_http_requests_total{{{c}}}[1m]))',
    "error_ratio_4xx": '(sum(rate(shop_http_requests_total{{{c},status=~"4.."}}[1m])) or vector(0)) / sum(rate(shop_http_requests_total{{{c}}}[1m]))',
    "request_rate": 'sum(rate(shop_http_requests_total{{{c}}}[1m]))',
    "checkout_p95_s": 'histogram_quantile(0.95, sum by (le) (rate(shop_http_request_duration_seconds_bucket{{{c},route="/checkout"}}[1m])))',
    "payments_p95_s": 'histogram_quantile(0.95, sum by (le) (rate(shop_payments_request_duration_seconds_bucket{{{c}}}[1m])))',
    "payments_error_rate": 'sum(rate(shop_payments_errors_total{{{c}}}[1m])) or (0 * sum(rate(shop_http_requests_total{{{c}}}[1m])))',
    "memory_ratio": 'max(shop_memory_rss_bytes{{{c}}}) / max(shop_memory_limit_bytes{{{c}}} > 0)',
    "memory_rss_bytes": 'max(shop_memory_rss_bytes{{{c}}})',
    "memory_growth_bytes_per_s": 'max(deriv(shop_memory_rss_bytes{{{c}}}[2m]))',
    "log_volume_ratio": 'max(shop_log_volume_used_ratio{{{c}}})',
    "payments_up": 'min(up{{job="payments"}})',
    "payments_up_min_1m": 'min(min_over_time(up{{job="payments"}}[1m]))',
    "client_success_ratio": 'sum(rate(client_requests_total{{outcome="success"}}[30s])) / sum(rate(client_requests_total{{outcome!="dropped"}}[30s]))',
    "client_checkout_p95_s": 'histogram_quantile(0.95, sum by (le) (rate(client_request_duration_seconds_bucket{{route="checkout"}}[30s])))',
}
COLORLESS = {"payments_up", "payments_up_min_1m", "client_success_ratio", "client_checkout_p95_s"}


def render_query(name: str, color: str | None) -> str:
    if name not in QUERIES:
        raise ValueError(f"unknown query {name}")
    if name in COLORLESS:
        return QUERIES[name].format(c="")
    return QUERIES[name].format(c=_color_selector(color or ""))


def _num(raw: str) -> float | None:
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(v) or math.isinf(v) else v


@dataclass
class Probe:
    target: str
    ok: bool
    status: int | None
    latency_ms: float
    error: str | None = None

    def as_dict(self) -> dict:
        return {"target": self.target, "ok": self.ok, "status": self.status,
                "latency_ms": round(self.latency_ms, 1), "error": self.error}


class Telemetry:
    def __init__(self, settings: config.Settings, http: httpx.AsyncClient, clock=time.time):
        self.s = settings
        self.http = http
        self.clock = clock
        self._project = settings.project

    # ---- Prometheus -------------------------------------------------------------------------
    async def query(self, name: str, color: str | None = None, at: float | None = None) -> float | None:
        q = render_query(name, color)
        params = {"query": q}
        if at is not None:
            params["time"] = f"{at:.3f}"
        try:
            r = await self.http.get(f"{self.s.prometheus_url}/api/v1/query", params=params, timeout=5.0)
            body = r.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise SourceError("prometheus", type(exc).__name__) from exc
        if r.status_code != 200 or body.get("status") != "success":
            raise SourceError("prometheus", f"status {r.status_code}")
        result = body.get("data", {}).get("result", [])
        if not result:
            return None
        return _num(result[0].get("value", [None, None])[1])

    async def query_range(self, name: str, color: str | None, seconds: int = 300, step: int = 15) -> list:
        q = render_query(name, color)
        end = self.clock()
        try:
            r = await self.http.get(f"{self.s.prometheus_url}/api/v1/query_range",
                                    params={"query": q, "start": f"{end - seconds:.3f}", "end": f"{end:.3f}",
                                            "step": str(step)}, timeout=5.0)
            body = r.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise SourceError("prometheus", type(exc).__name__) from exc
        if r.status_code != 200 or body.get("status") != "success":
            raise SourceError("prometheus", f"status {r.status_code}")
        result = body.get("data", {}).get("result", [])
        if not result:
            return []
        return [[float(t), _num(v)] for t, v in result[0].get("values", [])]

    # ---- platform ---------------------------------------------------------------------------
    async def _platform_get(self, path: str, params: dict | None = None):
        try:
            r = await self.http.get(f"{self.s.platform_url}{path}", params=params, timeout=3.0)
            r.raise_for_status()
            return r.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise SourceError("platform", type(exc).__name__) from exc

    async def active(self) -> dict:
        return await self._platform_get("/active")

    async def flags(self) -> dict:
        return await self._platform_get("/flags")

    async def ledger(self, since: float | None = None) -> list:
        body = await self._platform_get("/ledger", {"since": since} if since is not None else None)
        return list(body.get("entries", []))

    # ---- probes -----------------------------------------------------------------------------
    async def probe(self, service: str) -> Probe:
        url = config.INVENTORY[service]["health"]
        if not url:
            return Probe(service, False, None, 0.0, "no health check")
        t0 = time.monotonic()
        try:
            r = await self.http.get(url, timeout=config.PROBE_TIMEOUT_S)
            ms = (time.monotonic() - t0) * 1000
            return Probe(service, 200 <= r.status_code < 300, r.status_code, ms)
        except httpx.TimeoutException:
            return Probe(service, False, None, (time.monotonic() - t0) * 1000, "timeout")
        except httpx.HTTPError as exc:
            return Probe(service, False, None, (time.monotonic() - t0) * 1000, type(exc).__name__)

    # ---- Docker (through the restricted socket proxy) -----------------------------------------
    async def _docker(self, method: str, path: str, params: dict | None = None, timeout: float = 10.0):
        try:
            r = await self.http.request(method, f"{self.s.docker_url}{path}", params=params, timeout=timeout)
        except httpx.HTTPError as exc:
            raise SourceError("docker", type(exc).__name__) from exc
        if r.status_code >= 300:
            raise SourceError("docker", f"status {r.status_code}")
        return r

    async def project(self) -> str:
        if not self._project:
            r = await self._docker("GET", f"/containers/{socket.gethostname()}/json")
            self._project = r.json().get("Config", {}).get("Labels", {}).get("com.docker.compose.project", "")
            if not self._project:
                raise SourceError("docker", "compose project label not found")
        return self._project

    async def container(self, service: str) -> dict:
        if service not in config.INVENTORY:
            raise ValueError(f"unknown service {service}")
        proj = await self.project()
        filt = json.dumps({"label": [f"com.docker.compose.project={proj}",
                                     f"com.docker.compose.service={service}"]})
        r = await self._docker("GET", "/containers/json", {"all": "1", "filters": filt})
        items = r.json()
        if len(items) != 1:
            raise SourceError("docker", f"{len(items)} containers for {service}")
        cid = items[0]["Id"]
        info = (await self._docker("GET", f"/containers/{cid}/json")).json()
        st = info.get("State", {})
        return {"service": service, "id": cid, "status": st.get("Status"), "started_at": st.get("StartedAt"),
                "restart_count": info.get("RestartCount", 0), "oom_killed": st.get("OOMKilled", False)}

    async def restart(self, container_id: str) -> None:
        await self._docker("POST", f"/containers/{container_id}/restart",
                           {"t": str(config.RESTART_STOP_TIMEOUT_S)}, timeout=config.RESTART_STOP_TIMEOUT_S + 15)

    async def logs(self, service: str, tail: int = 200) -> list[str]:
        c = await self.container(service)
        r = await self._docker("GET", f"/containers/{c['id']}/logs",
                               {"stdout": "1", "stderr": "1", "tail": str(tail), "timestamps": "1"})
        return demux_docker_logs(r.content)

    # ---- disk (the log volume is mounted here) ----------------------------------------------
    def disk(self) -> dict:
        root = self.s.log_root
        try:
            size, used = volume_usage(root)
        except OSError as exc:
            raise SourceError("disk", type(exc).__name__) from exc
        folders = {}
        for svc in config.SHOP_SERVICES:
            d = root / config.INVENTORY[svc]["color"]
            files = []
            if d.is_dir():
                # One definition of "rotated" for the reading and the precondition: rotated_files, the files
                # compress_logs checks for and compresses. Consumers count this flag, never a name of their own.
                rotated = {p.name for p in rotated_files(d)}
                for p in sorted(d.iterdir()):
                    try:
                        if p.is_file() and not p.is_symlink():
                            files.append({"name": p.name, "bytes": p.stat().st_size, "rotated": p.name in rotated})
                    except FileNotFoundError:
                        continue          # the app renamed it away while the folder was read
            folders[svc] = files
        return {"size_bytes": size, "used_bytes": used, "used_ratio": (used / size) if size else None,
                "folders": folders}


def volume_usage(root: Path) -> tuple[int, int]:
    """(size, used) in bytes of the filesystem holding `root`."""
    if hasattr(os, "statvfs"):
        st = os.statvfs(root)
        return st.f_blocks * st.f_frsize, (st.f_blocks - st.f_bfree) * st.f_frsize
    du = shutil.disk_usage(root)
    return du.total, du.used


def demux_docker_logs(raw: bytes) -> list[str]:
    """Docker's log stream without a TTY: 8-byte frame headers (stream, 0, 0, 0, size big-endian)."""
    out, i = [], 0
    if raw[:1] not in (b"\x00", b"\x01", b"\x02"):
        return raw.decode("utf-8", "replace").splitlines()
    while i + 8 <= len(raw):
        size = int.from_bytes(raw[i + 4:i + 8], "big")
        chunk = raw[i + 8:i + 8 + size]
        out.extend(chunk.decode("utf-8", "replace").splitlines())
        i += 8 + size
    return out


def rotated_files(folder: Path) -> list[Path]:
    """Rotated logs in one allowlisted folder: `app.log.<n>` only, and only what the compress job would act on: the driver's
    `hostfiles.verdict` decides (a regular file with one name, no leftover `.gz.tmp`). A file whose `.gz` is there counts
    (the job acts on it, see gzname) unless all nine names for a second copy are taken. An empty or tiny file counts too."""
    if not folder.is_dir() or folder.is_symlink():
        return []
    from clockbot.drivers import hostfiles    # the one rule (a cycle if imported at load: hostfiles imports opsapi)
    found = []
    entries = list(folder.iterdir())
    names = {p.name for p in entries}
    for p in entries:
        m = ROTATED.match(p.name)
        if m and p.is_file() and not p.is_symlink() and p.resolve().parent == folder.resolve():
            no_free = p.name + ".gz" in names and gzname.free_later_name(p.name, names.__contains__) is None
            try:
                st = p.lstat()
            except FileNotFoundError:
                continue                  # the app renamed it away after the listing (it rotates by renaming): not a crash
            if hostfiles.verdict(st, p.name + ".gz.tmp" in names, no_free) is None:
                found.append((int(m.group(1)), p))
    return [p for _, p in sorted(found, reverse=True)]
