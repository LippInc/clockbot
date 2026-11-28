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
import email.utils
import json
import math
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
from clockbot.profile.schema import Service  # noqa: E402

BASE = "https://api.render.com/v1"
NAME = "clockbot-test-render"
SRV = re.compile(r"^srv-[0-9a-z]{6,40}$")
DEP = re.compile(r"^dep-[0-9a-z]{6,40}$")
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


def found_by_name(before: list[dict], current: list[dict]) -> str | None:
    """The id of the one service named NAME that was not in the list before the run, or None when there is none.
    The id comes from the platform's answer, so it must look like a service id before it can reach a DELETE path;
    a wrong shape, or two candidates, stops the cleanup (the service must then be removed by hand)."""
    known = {s["id"] for s in before}
    mine = [s for s in current if s.get("name") == NAME and s.get("id") not in known]
    if not mine:
        return None
    if len(mine) > 1:
        raise RuntimeError(f"{len(mine)} services named {NAME} appeared; none was deleted, remove them by hand")
    sid = mine[0].get("id")
    if not (isinstance(sid, str) and SRV.match(sid)):
        raise RuntimeError(f"the service found by name has an id that does not look like a Render id; "
                           f"nothing was deleted, remove it by hand")
    return sid


def retry_wait(r: httpx.Response) -> float:
    """Seconds to wait after a 429 or 5xx: Retry-After as a number or an HTTP date, else Ratelimit-Reset, else 2."""
    for name in ("retry-after", "ratelimit-reset"):
        raw = r.headers.get(name)
        if raw is None:
            continue
        try:
            v = float(raw)
            if math.isfinite(v):
                return min(max(v, 0.0), 30.0)
            continue
        except ValueError:
            pass
        try:
            when = email.utils.parsedate_to_datetime(raw)
            return min(max(when.timestamp() - time.time(), 0.0), 30.0)
        except (TypeError, ValueError):
            pass
    return 2.0


class Raw:
    """The script's own calls (create, list, delete, deploy); the driver is tested through its own client."""

    def __init__(self, key: str, transport: httpx.AsyncBaseTransport | None = None):
        self.h = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
        self.c = httpx.AsyncClient(timeout=30, transport=transport)

    async def call(self, method: str, path: str, **kw) -> httpx.Response:
        for _ in range(2):
            r = await self.c.request(method, BASE + path, headers=self.h, **kw)
            # a POST answered 5xx is never retried (the platform may have acted: a second create would leave a
            # second service); a 429 means it did not act, so that one is retried for every method
            if r.status_code == 429 or (r.status_code >= 500 and method != "POST"):
                await asyncio.sleep(retry_wait(r))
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


async def main(env_path: str, transport: httpx.AsyncBaseTransport | None = None) -> int:
    key = read_key(env_path)
    raw = Raw(key, transport)
    created: str | None = None
    deleted = False
    report: dict = {}
    before: list[dict] | None = None
    attempted = False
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
        attempted = True           # from here on a service of this name may exist, so the cleanup looks for it
        try:
            r = await raw.call("POST", "/services", json=body)
        except httpx.HTTPError as exc:
            say(f"the create request failed ({type(exc).__name__}); it may have gone through: check the workspace "
                f"by hand for {NAME}")
            return 4
        if r.status_code == 402:
            say("creating the free service needs payment information (HTTP 402): stopped, nothing created")
            report["live"] = "blocked: 402 payment required"
            return 3
        if r.status_code >= 500:
            say(f"create answered HTTP {r.status_code}; Render may have created it anyway: check the workspace "
                f"by hand for {NAME}")
            return 4
        if r.status_code not in (200, 201):
            say(f"create answered HTTP {r.status_code}")
            attempted = False       # a plain refusal (4xx) created nothing
            return 4
        try:
            made = r.json()
            new_id, d1 = made["service"]["id"], made["deployId"]
            url = (made["service"].get("serviceDetails") or {}).get("url")
        except (ValueError, KeyError, TypeError):
            say("create answered 2xx but the answer could not be read; looking the service up by name")
            return 4
        if not (isinstance(new_id, str) and SRV.match(new_id) and isinstance(d1, str) and DEP.match(d1)):
            say("create answered 2xx with an id that does not look like a Render id; looking the service up by name")
            return 4
        created = new_id
        say(f"CREATED service {created} named {NAME} (plan free), first deploy {d1}, url {url}")
        say(f"deploy 1: {await wait_deploy_live(raw, created, d1)}")

        drv = RenderDriver(api_key=key)
        svc = Service.model_validate({"platform": {"kind": "render", "service": created}})
        sid = await drv.resolve(svc)
        say(f"resolve -> {sid}")
        say("state after deploy 1: " + json.dumps(await drv.state(svc)))

        r = await raw.call("POST", f"/services/{created}/deploys", json={"imageUrl": V2[0]})
        if r.status_code not in (200, 201, 202):
            say(f"second deploy answered HTTP {r.status_code}")
            return 4
        try:
            d2 = (r.json() or {}).get("id")
        except ValueError:
            d2 = None
        d2 = d2 if isinstance(d2, str) and DEP.match(d2) else None
        say(f"second deploy requested ({r.status_code}) id {d2}")
        if d2:
            say(f"deploy 2: {await wait_deploy_live(raw, created, d2)}")
        else:
            await asyncio.sleep(20)
        st = await drv.state(svc)
        say("state after deploy 2: " + json.dumps(st))
        report["state_after_v2"] = st
        if url:
            say(f"serves after deploy 2: {await serves(url, V2[1])} (want {V2[1]})")

        # restart through the driver
        outcome, res, _ = await run_steps(drv.steps("restart", sid, {}), "restart")
        say(f"restart: {outcome}; seconds per step: {[(x['step'], x['seconds']) for x in res]}")
        report["restart"] = {"outcome": outcome, "steps": [(x["step"], x["seconds"]) for x in res]}
        say("state after restart: " + json.dumps(await drv.state(svc)))

        # a kill during a wait: restart again, kill 3 s into the wait step
        outcome, res, lat = await run_steps(drv.steps("restart", sid, {}), "kill", kill_after=3.0,
                                            kill_step="wait_until_live")
        say(f"kill during the restart wait: {outcome}; stopped {lat if lat is None else round(lat, 3)} s after the kill")
        report["kill_latency_s"] = lat
        await asyncio.sleep(5)

        # rollback to deploy 1 (previous_release_id read from state, as the template would)
        st = await drv.state(svc)
        say("state before rollback: " + json.dumps(st))
        prev = st.get("previous_release_id")
        if prev and prev == d1:
            outcome, res, _ = await run_steps(drv.steps("rollback", sid, {"previous_release_id": prev}), "rollback")
            say(f"rollback: {outcome}; seconds per step: {[(x['step'], x['seconds']) for x in res]}")
            report["rollback"] = {"outcome": outcome, "steps": [(x["step"], x["seconds"]) for x in res]}
            say("state after rollback: " + json.dumps(await drv.state(svc)))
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

        act = SimpleNamespace(targets=["web"], verb="rollback")
        for c in await drv.check(act, {"web": svc}):
            say(f"check {c.name}: {c.state}: {c.detail}")
        return 0
    finally:
        if created is None and attempted and before is not None:
            # a 2xx create whose answer we could not read: the only service we may remove is the one named NAME
            # that was not in the list before we started
            try:
                created = found_by_name(before, await raw.services())
                if created:
                    say(f"found the service this script created by its name: {created}")
            except RuntimeError as exc:
                say(f"CLEANUP STOPPED: {exc}")
                raise
            except Exception as exc:
                say(f"could not look the created service up: {type(exc).__name__}: it must be removed by hand")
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
            still = any(s["id"] == created for s in after) if created else False
            same = (keep(after) == keep(before)) and not still if before is not None else None
            say(f"the test service is still in the list: {still}")
            say(f"the list is unchanged apart from the test service (and the test service is gone): {same}")
        except Exception as exc:
            say(f"could not list services at the end: {type(exc).__name__}")
        say("report: " + json.dumps(report, default=str))
        await raw.c.aclose()


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: python tools/drivers/render_live.py <path-to-env-file>")
    sys.exit(asyncio.run(main(sys.argv[1])))
