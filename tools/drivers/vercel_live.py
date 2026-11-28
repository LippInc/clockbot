"""Live run of the Vercel driver against a real team (one test project, created and deleted here).

    python tools/drivers/vercel_live.py <path to an env file holding VERCEL_TOKEN>

It creates one project named clockbot-test-vercel, makes two production deployments of a one-file static
page (v1 then v2) through the deployments API, then drives the driver: state, a kill during the wait, the
rollback, the production URL, check(). It deletes the project at the end. It never reads, changes or
deletes any other project, and never prints the token. Free plan only: it stops if a step needs more.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from clockbot.drivers.vercel import API, VercelDriver  # noqa: E402
from clockbot.opsapi.jobs import Cancelled, CancelToken  # noqa: E402

PROJECT = "clockbot-test-vercel"
TOKEN = ""
TEAM: str | None = None
DUMP = sys.argv[2] if len(sys.argv) > 2 else ""   # optional: a file to write the raw project and deployment JSON to


def say(*a) -> None:
    print(*[str(x).replace(TOKEN, "<token>") if TOKEN else str(x) for x in a], flush=True)


def load_env(path: Path) -> dict:
    env = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


async def api(c: httpx.AsyncClient, method: str, path: str, params=None, body=None) -> httpx.Response:
    q = dict(params or {})
    if TEAM:
        q["teamId"] = TEAM
    return await c.request(method, API + path, params=q, json=body, headers={"Authorization": f"Bearer {TOKEN}"},
                           timeout=30.0)


async def list_projects(c) -> list[str]:
    names, until = [], None
    while True:
        p = {"limit": 100}
        if until:
            p["until"] = until
        r = await api(c, "GET", "/v10/projects", p)
        if r.status_code != 200:
            raise SystemExit(f"cannot list projects: status {r.status_code}")
        d = r.json()
        names += [x["name"] for x in d.get("projects", [])]
        until = (d.get("pagination") or {}).get("next")
        if not until:
            return sorted(names)


def digest(names: list[str]) -> str:
    return hashlib.sha256("\n".join(names).encode()).hexdigest()[:12]


async def deploy(c, project_id: str, text: str) -> str:
    body = {"name": PROJECT, "project": project_id, "target": "production",
            "files": [{"file": "index.html", "data": text, "encoding": "utf-8"}],
            "projectSettings": {"framework": None}}
    r = await api(c, "POST", "/v13/deployments", {"forceNew": 1, "skipAutoDetectionConfirmation": 1}, body)
    if r.status_code not in (200, 201):
        raise SystemExit(f"create deployment answered {r.status_code} ({r.json().get('error', {}).get('code')}); stopping")
    dep = r.json()["id"]
    t0 = time.time()
    while time.time() - t0 < 180:
        g = await api(c, "GET", f"/v13/deployments/{dep}")
        st = g.json().get("readyState")
        if st == "READY":
            say(f"  deployment {dep} READY after {time.time() - t0:.1f}s")
            return dep
        if st in ("ERROR", "CANCELED"):
            raise SystemExit(f"deployment {dep} ended {st}")
        await asyncio.sleep(2)
    raise SystemExit(f"deployment {dep} not READY in 180s")


async def current_prod(c, pid: str) -> str | None:
    r = await api(c, "GET", f"/v9/projects/{pid}")
    return ((r.json().get("targets") or {}).get("production") or {}).get("id")


async def main(env_path: Path) -> int:
    global TOKEN, TEAM
    env = load_env(env_path)
    TOKEN = env.get("VERCEL_TOKEN", "")
    TEAM = env.get("VERCEL_TEAM_ID") or None
    if not TOKEN:
        raise SystemExit("VERCEL_TOKEN is not in the env file")
    created = deleted = None
    problems: list[str] = []
    async with httpx.AsyncClient() as c:
        before = await list_projects(c)
        say(f"projects before: {len(before)} (digest {digest(before)})")
        if PROJECT in before:
            raise SystemExit(f"{PROJECT} already exists and this script did not create it; stopping")
        pid = None
        try:
            r = await api(c, "POST", "/v11/projects", None, {"name": PROJECT, "framework": None})
            if r.status_code not in (200, 201):
                raise SystemExit(f"create project answered {r.status_code}; stopping")
            pid = r.json()["id"]
            created = PROJECT
            say(f"created project {PROJECT} ({pid})")

            say("deploying v1 and v2 (production)")
            v1 = await deploy(c, pid, "clockbot-live-v1")
            await asyncio.sleep(3)
            v2 = await deploy(c, pid, "clockbot-live-v2")
            for _ in range(30):
                if await current_prod(c, pid) == v2:
                    break
                await asyncio.sleep(1)

            pr = (await api(c, "GET", f"/v9/projects/{pid}")).json()
            aliases = (pr.get("targets") or {}).get("production", {}).get("alias") or []
            say(f"production aliases: {aliases}")
            url = "https://" + aliases[0] if aliases else None

            svc = SimpleNamespace(platform=SimpleNamespace(kind="vercel", project=PROJECT))
            action = SimpleNamespace(targets=["web"])
            drv = VercelDriver(token=TOKEN, team_id=TEAM)
            target = await drv.resolve(svc)
            say(f"resolve -> {target}")

            st = await drv.state(svc)
            say("state:", {k: (round(v, 1) if isinstance(v, float) else v) for k, v in st.items()})
            if st.get("release_id") != v2 or st.get("previous_release_id") != v1:
                problems.append("state does not show v2 current with v1 previous")
            else:
                say("  OK state shows v2 current, v1 previous")

            async def fetch(want: str) -> str:
                """The production URL's text once it holds `want` (up to 60 s: the edge may lag the record)."""
                last = ""
                t0 = time.monotonic()
                while time.monotonic() - t0 < 60:
                    try:
                        g = await c.get(url, timeout=15.0, headers={"Cache-Control": "no-cache"})
                        last = g.text.strip() if g.status_code == 200 else f"status {g.status_code}"
                    except httpx.HTTPError as exc:
                        last = type(exc).__name__
                    if want in last:
                        say(f"  URL showed {want!r} after {time.monotonic() - t0:.1f}s")
                        return last
                    await asyncio.sleep(1)
                return last

            if url:
                body = await fetch("v2")
                say(f"production URL serves: {body!r}")
                if "v2" not in body:
                    problems.append(f"production URL did not serve v2 before rollback: {body!r}")

            pre = (await api(c, "GET", f"/v9/projects/{pid}", {"rollbackInfo": "true"})).json()
            say(f"before any rollback: lastAliasRequest present={'lastAliasRequest' in pre} value={pre.get('lastAliasRequest')}")

            # kill during the wait: run recheck, skip the POST, wait for a state that never comes
            steps = drv.steps("rollback", target, {"previous_release_id": v1})
            tok = CancelToken()
            await steps[0].fn(tok)
            waiter = asyncio.create_task(steps[2].fn(tok))
            await asyncio.sleep(3.0)
            t_kill = time.monotonic()
            tok.cancel()
            try:
                await waiter
                problems.append("wait step finished instead of being cancelled")
            except Cancelled:
                pass
            kill_s = time.monotonic() - t_kill
            say(f"kill during the wait: step stopped {kill_s:.2f}s after cancel")
            if kill_s > 1.0:
                problems.append(f"kill took {kill_s:.2f}s (> 1 s)")

            # the real rollback
            steps = drv.steps("rollback", target, {"previous_release_id": v1})
            tok = CancelToken()
            for s in steps:
                t0 = time.monotonic()
                out = await s.fn(tok)
                say(f"step {s.name}: {time.monotonic() - t0:.2f}s (declared longest_wait_s={s.longest_wait_s}) {out}")
            if DUMP:
                dump = {"project": (await api(c, "GET", f"/v9/projects/{pid}", {"rollbackInfo": "true"})).json(),
                        "deployments": (await api(c, "GET", "/v7/deployments", {"projectId": pid, "target": "production", "state": "READY", "limit": 20})).json()}
                for d in dump["deployments"].get("deployments", []):
                    d.pop("creator", None)
                dump["project"].pop("creator", None)
                Path(DUMP).write_text(json.dumps(dump, indent=1), encoding="utf-8")
            st2 = await drv.state(svc)
            say("state after:", {k: (round(v, 1) if isinstance(v, float) else v) for k, v in st2.items()})
            if st2.get("release_id") != v1:
                problems.append("state after rollback does not show v1 current")
            if any(k.startswith("previous_release") for k in st2):
                problems.append("previous_release_* still read after a rollback (it must be left out)")
            else:
                say("  OK previous_release_* left out after the rollback")
            if url:
                body = await fetch("v1")
                say(f"production URL after rollback serves: {body!r}")
                if "v1" not in body:
                    problems.append(f"production URL did not serve v1 after rollback: {body!r}")

            checks = await drv.check(action, {"web": svc})
            say("check():")
            for k in checks:
                say(f"  [{k.state}] {k.name}: {k.detail}")
            await drv.aclose()
        finally:
            if pid and created:
                d = await api(c, "DELETE", f"/v9/projects/{pid}")
                if d.status_code in (200, 204):
                    deleted = PROJECT
                    say(f"deleted project {PROJECT} (status {d.status_code})")
                else:
                    problems.append(f"DELETE of the test project answered {d.status_code}: delete it by hand")
        after = await list_projects(c)
        say(f"projects after: {len(after)} (digest {digest(after)})")
        say(f"unchanged apart from the test project: {after == before}")
        if after != before:
            problems.append("project list changed: " + str(sorted(set(after) ^ set(before))))
    say(f"created: {created}; deleted: {deleted}")
    say("PROBLEMS: " + ("; ".join(problems) if problems else "none"))
    return 1 if problems else 0


if __name__ == "__main__":
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    if path is None:
        raise SystemExit("usage: python tools/drivers/vercel_live.py <env file with VERCEL_TOKEN>")
    sys.exit(asyncio.run(main(path)))
