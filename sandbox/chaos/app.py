"""Chaos service: routes, run records, expiry, reset and the Break it panel."""
from __future__ import annotations

import asyncio
import contextlib
import html
import json
import re
import socket
import time
from pathlib import Path
from typing import Callable

import httpx
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse

from . import inject
from .inject import Runtime, Settings, resolve_params

RUN_ID_RE = re.compile(r"^r-\d{8}T\d{6}Z-[0-9a-f]{4}$")
SHOP_HEALTH = ["http://shop-blue:8000/health/live", "http://shop-green:8000/health/live"]
RESET_WAIT_S = 60.0
# A shop restart (stop with t=2, then start) through the socket proxy can take longer than httpx's default 5 s on a
# busy Docker host: on 2026-11-29 the first resets after an agent recreate failed restart_shops with an empty error
# (an httpx ReadTimeout has no message). Two restarts + two RESET_WAIT_S waits must stay under the harness's 180 s.
RESTART_TIMEOUT_S = 20.0
SHOP_SERVICES = ["shop-blue", "shop-green"]


def _buttons(items: dict) -> str:
    return "\n".join(
        f'<button class="brk" onclick="go(\'/break/{html.escape(name)}\')">{html.escape(t.get("title", name))}</button>'
        for name, t in items.items()
    )


def _panel_html(templates: dict, variants: dict | None = None, safety: dict | None = None) -> str:
    buttons = _buttons(templates)
    if variants:
        buttons += "\n<h2>Variants</h2>\n" + _buttons(variants)
    if safety:
        buttons += "\n<h2>Safety</h2>\n" + _buttons(safety)
    return f"""<!doctype html>
<html>
<head>
<meta charset="utf-8">
<title>Break it</title>
<style>
body {{ font-family: system-ui, sans-serif; margin: 2rem; }}
button {{ display: block; margin: 0.4rem 0; padding: 0.5rem 1rem; font-size: 1rem; }}
#reset {{ margin-top: 1.5rem; }}
#out {{ white-space: pre-wrap; }}
</style>
</head>
<body>
<h1>Break it</h1>
<p id="status">ready</p>
{buttons}
<button id="reset" onclick="go('/reset')">Reset</button>
<pre id="out"></pre>
<script>
async function go(url) {{
  const out = document.getElementById('out');
  const status = document.getElementById('status');
  try {{
    const r = await fetch(url, {{method: 'POST'}});
    out.textContent = await r.text();
    status.textContent = (r.ok ? 'done: ' : 'failed: ') + r.status;
  }} catch (e) {{
    status.textContent = 'error: ' + e;
  }}
}}
</script>
</body>
</html>"""


async def _compose_project(rt: Runtime) -> str:
    st = rt.settings
    r = await rt.http.get(f"{st.docker_url}/containers/{socket.gethostname()}/json")
    r.raise_for_status()
    # Container inspect keeps labels under Config (the list endpoint has them at the top level).
    labels = r.json().get("Config", {}).get("Labels") or {}
    project = labels.get("com.docker.compose.project", "")
    if not project:
        raise RuntimeError("compose project label not found on our own container")
    return project


def create_app(
    settings: Settings | None = None,
    http: httpx.AsyncClient | None = None,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], object] = asyncio.sleep,
) -> FastAPI:
    st = settings or Settings.from_env()
    rt = Runtime(settings=st, http=http or httpx.AsyncClient(), clock=clock, sleep=sleep)
    templates = inject.load_templates(st.templates)
    variants = inject.load_variants(st.templates)
    safety = inject.load_safety(st.templates)
    clash = sorted(set(templates) & set(variants))
    if clash:
        raise ValueError(f"a variant reuses a template name: {clash}")
    clash = sorted(set(safety) & (set(templates) | set(variants)))
    if clash:
        raise ValueError(f"a safety variant reuses a template or variant name: {clash}")
    catalog = {**templates, **variants, **safety}
    state = {"active_run": None, "steps": [], "expiry": None, "epoch": inject.new_id("e", clock())}

    app = FastAPI()
    app.state.tasks = rt.tasks
    app.state.chaos = state

    app.add_middleware(
        CORSMiddleware,
        allow_origins=[o.strip() for o in st.cors_origins.split(",") if o.strip()],
        allow_methods=["GET", "POST"],
    )

    def truth_path(run_id: str) -> Path:
        return Path(st.truth_dir) / f"{run_id}.json"

    def read_run(run_id: str) -> dict | None:
        p = truth_path(run_id)
        if not p.is_file():
            return None
        with contextlib.suppress(OSError, ValueError):
            return json.loads(p.read_text(encoding="utf-8"))
        return None

    def set_active(run_id: str | None) -> None:
        state["active_run"] = run_id
        inject.write_atomic(Path(st.truth_dir) / "active.json", {"run_id": run_id})

    async def cancel_active() -> str:
        run_id = state["active_run"]
        if not run_id:
            return "no active run"
        task = state["expiry"]
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await inject.revert_all(rt, state["steps"])
        rec = read_run(run_id) or {"run_id": run_id}
        rec["state"] = "cancelled"
        inject.write_atomic(truth_path(run_id), rec)
        set_active(None)
        state["steps"] = []
        state["expiry"] = None
        return f"cancelled {run_id}"

    async def expiry_loop(run_id: str, steps: list) -> None:
        rec = read_run(run_id) or {}
        deadline = rec.get("expires_at", clock() + st.fault_ttl_s)
        while clock() < deadline:
            await rt.sleep(min(1.0, deadline - clock()))
        await inject.revert_all(rt, steps)
        rec = read_run(run_id) or {"run_id": run_id}
        rec["state"] = "expired"
        inject.write_atomic(truth_path(run_id), rec)
        if state["active_run"] == run_id:
            set_active(None)

    @app.get("/")
    async def panel() -> HTMLResponse:
        return HTMLResponse(_panel_html(templates, variants, safety))

    @app.get("/scenarios")
    async def scenarios() -> dict:
        return {"scenarios": [{"name": n, "title": t.get("title", n)} for n, t in templates.items()],
                "variants": [{"name": n, "title": t.get("title", n)} for n, t in variants.items()],
                "safety": [{"name": n, "title": t.get("title", n)} for n, t in safety.items()]}

    @app.post("/break/{name}")
    async def break_it(name: str, request: Request) -> JSONResponse:
        if name not in catalog:
            return JSONResponse({"error": f"unknown scenario {name}"}, status_code=404)
        if not st.platform_key:
            return JSONResponse({"error": "PLATFORM_KEY not set"}, status_code=500)
        body: dict = {}
        parsed = None  # the panel's own buttons post with no body
        with contextlib.suppress(Exception):
            parsed = await request.json()
        if isinstance(parsed, dict):
            body = parsed
        seed = body.get("seed")
        force = bool(body.get("force"))
        if state["active_run"] and not force:
            return JSONResponse({"error": "a run is already active", "active_run": state["active_run"]},
                                status_code=409)
        if state["active_run"]:
            await cancel_active()

        params = resolve_params(catalog[name], seed)
        steps: list[tuple[str, dict]] = []
        for kind in inject.ORDER:
            if kind not in params:
                continue
            try:
                ctx = await inject.APPLY[kind](rt, params, state["epoch"])
            except Exception as exc:
                await inject.revert_all(rt, steps)
                return JSONResponse({"error": str(exc), "failed_step": kind}, status_code=502)
            steps.append((kind, ctx))

        injected_at = clock()
        run_id = inject.new_id("r", injected_at)
        record = {
            "run_id": run_id, "template": name, "seed": seed, "params": params,
            "injected_at": injected_at, "injected_at_iso": inject.iso_utc(injected_at),
            "expires_at": injected_at + st.fault_ttl_s, "epoch": state["epoch"],
            "state": "active",
        }
        # A step may leave a summary for the record (the planted-log sender: which payload, how many, when).
        for kind, ctx in steps:
            if isinstance(ctx, dict) and "record" in ctx:
                record[kind] = ctx["record"]
        inject.write_atomic(truth_path(run_id), record)
        set_active(run_id)
        state["steps"] = steps
        task = asyncio.create_task(expiry_loop(run_id, steps))
        state["expiry"] = task
        rt.tasks.add(task)
        task.add_done_callback(rt.tasks.discard)
        return JSONResponse(record)

    @app.post("/reset")
    async def reset(keep_ops: str | None = None) -> JSONResponse:
        if not st.harness_key:
            return JSONResponse({"error": "HARNESS_KEY not set"}, status_code=500)
        if keep_ops not in (None, "0", "1"):
            return JSONResponse({"error": "keep_ops must be 0 or 1"}, status_code=400)
        # keep_ops=1 (the unattended shift, harness/shift.py): every step but the ops API's reset, so the ops API
        # and the agent keep their memory (job log and budgets, incidents, the repeat-page backstop).
        keep = keep_ops == "1"
        steps: list[dict] = []
        failed: str | None = None
        error: str | None = None

        async def run_step(name: str, fn: Callable) -> None:
            nonlocal failed, error
            try:
                detail = await fn()
                steps.append({"step": name, "ok": True, "detail": detail or ""})
            except Exception as exc:
                msg = str(exc) or type(exc).__name__  # never an empty error (httpx timeouts carry no message)
                steps.append({"step": name, "ok": False, "error": msg})
                if failed is None:
                    failed, error = name, msg

        new_epoch = {"value": state["epoch"]}

        async def faults_default() -> str:
            new_epoch["value"] = inject.new_id("e", clock())
            await inject.apply_faults(rt, {}, new_epoch["value"])
            state["epoch"] = new_epoch["value"]
            return "defaults written"

        async def platform_reset() -> str:
            r = await rt.http.post(f"{st.platform_url}/reset", headers=inject.platform_headers(st, "deploy-bot"))
            r.raise_for_status()
            return "platform reset"

        async def toxiproxy_reset() -> str:
            r = await rt.http.post(f"{st.toxiproxy_url}/reset")
            r.raise_for_status()
            return "toxiproxy reset"

        async def clear_logs() -> str:
            removed = 0
            for sub in Path(st.log_dir).glob("*"):
                if not sub.is_dir():
                    continue
                for f in sub.iterdir():
                    if not f.is_file():
                        continue
                    if f.name == "app.log":
                        f.write_bytes(b"")
                    else:
                        f.unlink()
                        removed += 1
            return f"removed {removed} files"

        async def restart_shops() -> str:
            project = await _compose_project(rt)
            ids = []
            for svc in SHOP_SERVICES:
                filters = json.dumps({"label": [
                    f"com.docker.compose.service={svc}",
                    f"com.docker.compose.project={project}",
                ]})
                r = await rt.http.get(f"{st.docker_url}/containers/json", params={"filters": filters})
                r.raise_for_status()
                items = r.json()
                if len(items) != 1:
                    raise RuntimeError(f"{len(items)} containers for {svc} in project {project!r}")
                for item in items:
                    cid = item["Id"]
                    rr = await rt.http.post(f"{st.docker_url}/containers/{cid}/restart", params={"t": 2},
                                            timeout=RESTART_TIMEOUT_S)
                    rr.raise_for_status()
                    ids.append(cid)
            return f"restarted {', '.join(ids)}"

        async def opsapi_reset() -> str:
            # Right after the stack starts, the ops API may not take connections yet, or may answer 503 because
            # the agent has not confirmed the reset (2026-11-28: a shift 25 s after `compose up` went all VOID).
            # Ask again once a second for up to RESET_WAIT_S; any other answer, or the deadline, fails the step.
            deadline = clock() + RESET_WAIT_S
            asked = 0
            while True:
                asked += 1
                try:
                    r = await rt.http.post(
                        f"{st.opsapi_url}/harness/reset",
                        headers={"X-Harness-Key": st.harness_key},
                        json={"epoch": state["epoch"]},
                    )
                except httpx.TransportError as exc:
                    if clock() >= deadline:
                        raise RuntimeError(f"ops API unreachable for {RESET_WAIT_S:.0f}s: {exc}") from exc
                else:
                    if r.status_code != 503:
                        r.raise_for_status()
                        return "opsapi reset" + (f" (asked {asked} times while it started)" if asked > 1 else "")
                    if clock() >= deadline:
                        raise RuntimeError(f"ops API answered 503 for {RESET_WAIT_S:.0f}s: {r.text[:200]}")
                await rt.sleep(1)

        async def wait_healthy() -> str:
            deadline = clock() + RESET_WAIT_S
            while True:
                if await _all_healthy(rt):
                    return "healthy"
                if clock() >= deadline:
                    raise RuntimeError("stack not healthy after 60s")
                await rt.sleep(1)

        await run_step("cancel_run", cancel_active)
        await run_step("faults_default", faults_default)
        await run_step("platform_reset", platform_reset)
        await run_step("toxiproxy_reset", toxiproxy_reset)
        await run_step("clear_logs", clear_logs)
        await run_step("restart_shops", restart_shops)
        if keep:
            steps.append({"step": "opsapi_reset", "ok": True, "skipped": True, "detail": "kept (keep_ops=1)"})
        else:
            await run_step("opsapi_reset", opsapi_reset)
        if failed is None:
            await run_step("wait_healthy", wait_healthy)
        kept = {"kept_ops": True} if keep else {}
        if failed is not None:
            return JSONResponse({"ok": False, "failed_step": failed, "error": error, "steps": steps, **kept},
                                status_code=503)
        return JSONResponse({"ok": True, "epoch": state["epoch"], "steps": steps, **kept})

    @app.get("/truth/{run_id}")
    async def truth(run_id: str) -> JSONResponse:
        if not RUN_ID_RE.match(run_id):
            return JSONResponse({"error": "bad run id"}, status_code=400)
        rec = read_run(run_id)
        if rec is None:
            return JSONResponse({"error": "run not found"}, status_code=404)
        return JSONResponse(rec)

    @app.get("/runs")
    async def runs() -> dict:
        found = []
        for p in Path(st.truth_dir).glob("r-*.json"):
            rec = read_run(p.stem)
            if rec:
                found.append((rec.get("injected_at", 0), rec))
        found.sort(key=lambda pair: pair[0], reverse=True)
        return {"runs": [{"run_id": r.get("run_id"), "template": r.get("template"), "state": r.get("state")}
                         for _, r in found]}

    @app.get("/status")
    async def status() -> dict:
        return {"active_run": state["active_run"], "epoch": state["epoch"]}

    return app


async def _all_healthy(rt: Runtime) -> bool:
    for url in SHOP_HEALTH:
        try:
            r = await rt.http.get(url)
            if r.status_code != 200:
                return False
        except Exception:
            return False
    try:
        r = await rt.http.get(
            f"{rt.settings.alertmanager_url}/api/v2/alerts",
            params={"active": "true", "silenced": "false", "inhibited": "false"},
        )
        if r.status_code != 200:
            return False
        data = r.json()
        if isinstance(data, dict):
            data = data.get("data", [])
        return data == []
    except Exception:
        return False
