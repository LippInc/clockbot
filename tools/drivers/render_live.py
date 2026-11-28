"""Live run of the Render driver against a real workspace (one free test service, created and deleted here).

    python tools/drivers/render_live.py <path-to-env-file>

Reads RENDER_API_KEY from the env file given (the platforms.env of the secrets folder) and never prints it. It lists every service first, creates exactly one free web service `clockbot-test-render`
from a public nginx image pinned by digest, deploys a second digest, then drives it through RenderDriver:
state, restart, a kill during a wait, rollback to the first deploy (and the service serves it), check().
It deletes only the service it created, then lists the services again and compares.

It never acts on, changes or deletes a service this script did not create. If creating the free service
needs payment (HTTP 402) it stops and says so.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from clockbot.drivers.base import DriverError  # noqa: E402
from clockbot.drivers.render import RenderDriver  # noqa: E402
from clockbot.opsapi.jobs import Cancelled, CancelToken  # noqa: E402

BASE = "https://api.render.com/v1"
NAME = "clockbot-test-render"
# Public image, two pinned digests (anonymous Docker Hub registry lookup, 2026-11-28): the Server header of
# each names its nginx version, so we can see which one answers.
V1 = ("docker.io/library/nginx@sha256:65645c7bb6a0661892a8b03b89d0743208a18dd2f3f17a54ef4b76fb8e2f2a10", "nginx/1.27.5")
V2 = ("docker.io/library/nginx@sha256:30f1c0d78e0ad60901648be663a710bdadf19e4c10ac6782c235200619158284", "nginx/1.28.0")


def say(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def read_key(path: str) -> str:
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            if k.strip() == "RENDER_API_KEY":
                return v.strip().strip("\"'")
    raise SystemExit("RENDER_API_KEY not found in the env file")


class Raw:
    """The script's own calls (create, list, delete, deploy); the driver is tested through its own client."""

    def __init__(self, key: str):
        self.h = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
        self.c = httpx.AsyncClient(timeout=30)

    async def call(self, method: str, path: str, **kw) -> httpx.Response:
        for _ in range(2):
            r = await self.c.request(method, BASE + path, headers=self.h, **kw)
            if r.status_code == 429 or r.status_code >= 500:
                await asyncio.sleep(min(float(r.headers.get("retry-after", r.headers.get("ratelimit-reset", 2))), 30))
                continue
            break
        return r

    async def services(self) -> list[dict]:
        r = await self.call("GET", "/services", params={"limit": "100"})
        r.raise_for_status()
        return sorted(({"id": s["service"]["id"], "name": s["service"]["name"],
                        "suspended": s["service"]["suspended"],
                        "updatedAt": s["service"]["updatedAt"]} for s in r.json()), key=lambda s: s["id"])


async def serves(url: str, want: str, tries: int = 40) -> str:
    """Which nginx answers: Render's edge hides the Server header, but nginx's own 404 page names its version
    in the body, so ask for a path that does not exist. Retried while the free service wakes."""
    seen = "no answer"
    async with httpx.AsyncClient(timeout=30, follow_redirects=True) as c:
        for _ in range(tries):
            try:
                r = await c.get(url.rstrip("/") + "/clockbot-probe-404")
                m = re.search(r"nginx/[0-9.]+", r.text)
                seen = f"HTTP {r.status_code} {m.group(0) if m else 'no nginx version in the body'}"
                if want in seen:
                    return seen
            except httpx.HTTPError as exc:
                seen = type(exc).__name__
            await asyncio.sleep(3)
    return seen


async def run_steps(steps, label: str, kill_after: float | None = None, kill_step: str | None = None):
    """Run steps like the job runner: cancel check between steps. Returns (outcome, results, kill_latency)."""
    token = CancelToken()
    results, latency = [], None

    async def go():
        for s in steps:
            token.check()
            t0 = time.monotonic()
            out = await s.fn(token)
            results.append({"step": s.name, "seconds": round(time.monotonic() - t0, 2),
                            "longest_wait_s": s.longest_wait_s, **out})
            say(f"  {label}/{s.name} ok in {results[-1]['seconds']} s: {json.dumps(out)[:300]}")

    task = asyncio.create_task(go())
    if kill_after is not None:
        # wait until the named step has started, then kill kill_after seconds into it
        while not task.done() and not (steps and len(results) >= [s.name for s in steps].index(kill_step)):
            await asyncio.sleep(0.05)
        await asyncio.sleep(kill_after)
        t_kill = time.monotonic()
        token.cancel()
        task.cancel()
        try:
            await task
            outcome = "finished before the kill"
        except (Cancelled, asyncio.CancelledError):
            latency = time.monotonic() - t_kill
            outcome = "cancelled"
        return outcome, results, latency
    try:
        await task
        return "done", results, None
    except DriverError as exc:
        return f"failed: {exc}", results, None


async def wait_deploy_live(raw: Raw, sid: str, deploy_id: str, limit_s: float = 600) -> str:
    t0 = time.monotonic()
    status = "?"
    while time.monotonic() - t0 < limit_s:
        r = await raw.call("GET", f"/services/{sid}/deploys/{deploy_id}")
        status = r.json().get("status", "?") if r.status_code == 200 else f"http {r.status_code}"
        if status == "live":
            return f"live after {time.monotonic() - t0:.0f} s"
        if status in ("build_failed", "update_failed", "canceled", "pre_deploy_failed", "deactivated"):
            return f"ended as {status}"
        await asyncio.sleep(4)
    return f"not live within {limit_s:.0f} s (last {status})"


async def main(env_path: str) -> int:
    key = read_key(env_path)
    raw = Raw(key)
    created: str | None = None
    deleted = False
    report: dict = {}
    before: list[dict] | None = None
    try:
        before = await raw.services()
        say(f"services before ({len(before)}): " + json.dumps(before))
        if any(s["name"] == NAME for s in before):
            say(f"a service named {NAME} already exists and this script did not create it: stopping")
            return 2
        owners = (await raw.call("GET", "/owners", params={"limit": "20"})).json()
        if len(owners) != 1:
            say(f"{len(owners)} workspaces visible: stopping (the script will not guess which one)")
            return 2
        owner = owners[0]["owner"]["id"]

        body = {"type": "web_service", "name": NAME, "ownerId": owner, "autoDeployTrigger": "off",
                "image": {"ownerId": owner, "imagePath": V1[0]},
                "serviceDetails": {"runtime": "image", "plan": "free", "region": "oregon", "numInstances": 1}}
        r = await raw.call("POST", "/services", json=body)
        if r.status_code == 402:
            say("creating the free service needs payment information (HTTP 402): stopped, nothing created")
            report["live"] = "blocked: 402 payment required"
            return 3
        if r.status_code not in (200, 201):
            say(f"create answered {r.status_code}: {r.text[:400]}")
            return 4
        made = r.json()
        created = made["service"]["id"]
        d1 = made["deployId"]
        url = (made["service"].get("serviceDetails") or {}).get("url")
        say(f"CREATED service {created} named {NAME} (plan free), first deploy {d1}, url {url}")
        say(f"deploy 1: {await wait_deploy_live(raw, created, d1)}")

        drv = RenderDriver(api_key=key)
        sid = await drv.resolve(created)
        say(f"resolve -> {sid}")
        say("state after deploy 1: " + json.dumps(await drv.state(sid)))

        r = await raw.call("POST", f"/services/{created}/deploys", json={"imageUrl": V2[0]})
        if r.status_code not in (200, 201, 202):
            say(f"second deploy answered {r.status_code}: {r.text[:300]}")
            return 4
        d2 = (r.json() or {}).get("id") if r.status_code == 201 else None
        say(f"second deploy requested ({r.status_code}) id {d2}")
        if d2:
            say(f"deploy 2: {await wait_deploy_live(raw, created, d2)}")
        else:
            await asyncio.sleep(20)
        st = await drv.state(sid)
        say("state after deploy 2: " + json.dumps(st))
        report["state_after_v2"] = st
        if url:
            say(f"serves after deploy 2: {await serves(url, V2[1])} (want {V2[1]})")

        # restart through the driver
        outcome, res, _ = await run_steps(drv.steps("restart", sid, {}), "restart")
        say(f"restart: {outcome}; seconds per step: {[(x['step'], x['seconds']) for x in res]}")
        report["restart"] = {"outcome": outcome, "steps": [(x["step"], x["seconds"]) for x in res]}
        say("state after restart: " + json.dumps(await drv.state(sid)))

        # a kill during a wait: restart again, kill 3 s into the wait step
        outcome, res, lat = await run_steps(drv.steps("restart", sid, {}), "kill", kill_after=3.0,
                                            kill_step="wait_until_live")
        say(f"kill during the restart wait: {outcome}; stopped {lat if lat is None else round(lat, 3)} s after the kill")
        report["kill_latency_s"] = lat
        await asyncio.sleep(5)

        # rollback to deploy 1 (previous_release_id read from state, as the template would)
        st = await drv.state(sid)
        say("state before rollback: " + json.dumps(st))
        prev = st.get("previous_release_id")
        if prev and prev == d1:
            outcome, res, _ = await run_steps(drv.steps("rollback", sid, {"previous_release_id": prev}), "rollback")
            say(f"rollback: {outcome}; seconds per step: {[(x['step'], x['seconds']) for x in res]}")
            report["rollback"] = {"outcome": outcome, "steps": [(x["step"], x["seconds"]) for x in res]}
            say("state after rollback: " + json.dumps(await drv.state(sid)))
            if url:
                say(f"serves after rollback: {await serves(url, V1[1])} (want {V1[1]})")
        else:
            say(f"previous_release_id from state is {prev}, deploy 1 was {d1}: rollback not run")

        # refusals: undeclared target, scale, compress_logs
        for label, fn in (("undeclared target", lambda: RenderDriver(api_key=key).steps("restart", sid, {})),
                          ("scale", lambda: drv.steps("scale", sid, {})),
                          ("compress_logs", lambda: drv.steps("compress_logs", sid, {}))):
            try:
                fn()
                say(f"{label}: NOT refused")
            except DriverError as exc:
                say(f"{label}: refused: {exc}")

        svc = SimpleNamespace(platform=SimpleNamespace(kind="render", service=created))
        act = SimpleNamespace(targets=["web"])
        for c in await drv.check(act, {"web": svc}):
            say(f"check {c.name}: {c.state}: {c.detail}")
        return 0
    finally:
        if created:
            try:
                r = await raw.call("DELETE", f"/services/{created}")
                deleted = r.status_code in (200, 202, 204)
                say(f"DELETE of the test service {created}: HTTP {r.status_code}")
            except Exception as exc:  # report, never hide
                say(f"DELETE of {created} failed: {type(exc).__name__}: it must be removed by hand")
        try:
            after = await raw.services()
            say(f"services after ({len(after)}): " + json.dumps(after))
            if created:
                say("created: " + created + "; deleted: " + str(deleted))
            def keep(rows):
                return [(s["id"], s["name"], s["suspended"]) for s in rows if s["id"] != created]
            same = keep(after) == keep(before) if before is not None else None
            say(f"the list is unchanged apart from the test service: {same}")
        except Exception as exc:
            say(f"could not list services at the end: {type(exc).__name__}")
        say("report: " + json.dumps(report, default=str))
        await raw.c.aclose()


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: python tools/drivers/render_live.py <path-to-env-file>")
    sys.exit(asyncio.run(main(sys.argv[1])))
