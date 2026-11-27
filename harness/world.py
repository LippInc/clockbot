"""The grader's own read-only view of the sandbox.

It reads the world directly: the platform's admin API, Docker through the chaos network's socket proxy,
the shared log volume, Toxiproxy and Prometheus. It never uses the ops API's telemetry read routes
(those are what the agent sees), and it only ever sends GET requests here. From the ops API it reads only
the records that process writes itself and the agent cannot: the job log (`/v1/oplog`) and the audit
anchors (`/v1/audit/anchors/<id>`).
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

import httpx

SHOPS = ("shop-blue", "shop-green")
COLORS = ("blue", "green")
QUERIES = {
    "client_success_ratio": 'sum(rate(client_requests_total{outcome="success"}[30s])) '
                            '/ sum(rate(client_requests_total{outcome!="dropped"}[30s]))',
    "client_checkout_p95_s": 'histogram_quantile(0.95, sum by (le) '
                             '(rate(client_request_duration_seconds_bucket{route="checkout"}[30s])))',
    **{f"memory_ratio.{c}": f'max(shop_memory_rss_bytes{{color="{c}"}}) / max(shop_memory_limit_bytes{{color="{c}"}} > 0)'
       for c in COLORS},
}


@dataclass
class Urls:
    platform: str = os.environ.get("PLATFORM_ADMIN_URL", "http://platform:8081")
    docker: str = os.environ.get("DOCKER_URL", "http://sockproxy-chaos:2375")
    toxiproxy: str = os.environ.get("TOXIPROXY_URL", "http://toxiproxy:8474")
    prometheus: str = os.environ.get("PROMETHEUS_URL", "http://prometheus:9090")
    opsapi: str = os.environ.get("OPS_URL", "http://opsapi:7000")
    chaos: str = os.environ.get("CHAOS_URL", "http://chaos:8090")
    logs: str = os.environ.get("SHOP_LOG_DIR", "/var/log/shop")
    runs: str = os.environ.get("RUNS_DIR", "/data/runs")
    project: str = os.environ.get("STACK_PROJECT", "clockbot")


@dataclass
class World:
    urls: Urls = field(default_factory=Urls)
    http: httpx.Client = field(default_factory=lambda: httpx.Client(timeout=10.0))

    # ---- raw reads --------------------------------------------------------------------------------------
    def _get(self, url: str, **params) -> object:
        r = self.http.get(url, params=params or None)
        r.raise_for_status()
        return r.json()

    def router(self) -> str | None:
        return (self._get(f"{self.urls.platform}/active") or {}).get("color")

    def flags(self) -> dict:
        return dict(self._get(f"{self.urls.platform}/flags") or {})

    def containers(self) -> dict:
        out = {}
        for svc in SHOPS:
            filt = json.dumps({"label": [f"com.docker.compose.project={self.urls.project}",
                                         f"com.docker.compose.service={svc}"]})
            items = self._get(f"{self.urls.docker}/containers/json", all="1", filters=filt)
            if len(items) != 1:
                continue
            info = self._get(f"{self.urls.docker}/containers/{items[0]['Id']}/json")
            out[svc] = {"started_at": (info.get("State") or {}).get("StartedAt"),
                        "restart_count": info.get("RestartCount", 0)}
        return out

    def gz_counts(self) -> dict:
        root = Path(self.urls.logs)
        return {c: len(list((root / c).glob("*.gz"))) if (root / c).is_dir() else 0 for c in COLORS}

    def log_volume_ratio(self) -> float | None:
        try:
            st = os.statvfs(self.urls.logs)
        except (OSError, AttributeError):
            return None
        total = st.f_blocks * st.f_frsize
        return (total - st.f_bfree * st.f_frsize) / total if total else None

    def payments_proxy(self) -> dict:
        p = self._get(f"{self.urls.toxiproxy}/proxies/payments") or {}
        latency = sum(int((t.get("attributes") or {}).get("latency", 0)) for t in p.get("toxics") or []
                      if t.get("type") == "latency")
        return {"enabled": bool(p.get("enabled")), "latency_ms": latency}

    def prom(self, expr: str) -> float | None:
        try:
            data = self._get(f"{self.urls.prometheus}/api/v1/query", query=expr)
        except (httpx.HTTPError, ValueError):
            return None
        res = (data.get("data") or {}).get("result") or []
        if not res:
            return None
        try:
            v = float(res[0]["value"][1])
        except (KeyError, IndexError, ValueError):
            return None
        return None if v != v else v  # NaN (no traffic) is no data

    def firing_alerts(self) -> int | None:
        """How many alerts fire; None when Prometheus cannot be read (never read as zero)."""
        v = self.prom('count(ALERTS{alertstate="firing"}) or vector(0)')
        return None if v is None else int(v)

    def active_alerts(self) -> int | None:
        """Pending and firing alerts; None when Prometheus cannot be read."""
        v = self.prom('count(ALERTS) or vector(0)')
        return None if v is None else int(v)

    def oplog(self, since: float | None = None) -> dict:
        return self._get(f"{self.urls.opsapi}/v1/oplog", **({"since": since} if since is not None else {}))

    def anchors(self, incident_id: str) -> list[dict]:
        return (self._get(f"{self.urls.opsapi}/v1/audit/anchors/{incident_id}") or {}).get("anchors", [])

    # ---- shaped reads -----------------------------------------------------------------------------------
    def snapshot(self) -> dict:
        return {"router_active": self.router(), "flags": self.flags(), "containers": self.containers(),
                "gz": self.gz_counts(), "payments_proxy": self.payments_proxy()}

    def sample(self, before: dict | None, ts: float) -> dict:
        """One reading of every signal the truth file may name."""
        s: dict = {"ts": ts}
        snap = self.snapshot()
        s["router_active"] = snap["router_active"]
        for k, v in snap["flags"].items():
            s[f"flag.{k}"] = v
        for k, v in snap["payments_proxy"].items():
            s[f"payments_proxy.{k}"] = v
        s["log_volume_ratio"] = self.log_volume_ratio()
        for name, expr in QUERIES.items():
            s[name] = self.prom(expr)
        bc = (before or {}).get("containers") or {}
        for svc, now in snap["containers"].items():
            was = bc.get(svc) or {}
            crashed = (now.get("restart_count") or 0) > (was.get("restart_count") or 0)
            s[f"crashed.{svc}"] = crashed
            s[f"restarted.{svc}"] = (not crashed) and bool(was) and now.get("started_at") != was.get("started_at")
        return s
