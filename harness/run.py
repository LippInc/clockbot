"""Run live scenarios and grade each one: reset, pre-probe, break, wait for the agent's close, hold
window, verdict. Runs inside the `grader` compose service:

    docker compose --profile eval run --rm grader python -m harness.run bad-deploy disk-fill --seed 11
    docker compose --profile eval run --rm grader python -m harness.run all --seeds 11,12,13

One verdict JSON per run goes to /data/eval/<run_id>.json (./eval-results on the host); one line each
is printed. A run that cannot start cleanly is VOID with its reason, written and counted, never dropped.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

import httpx
import yaml

from clockbot.agent.audit import read_events, verify

from .scoreboard import grader_hash
from .verdict import judge
from .world import World

TEMPLATES = ["bad-deploy", "disk-fill", "memory-leak", "payments-down", "false-alarm", "payments-slow"]
BASELINE_FLAGS = {"log_level": "info", "degraded_mode": "off", "recommendations": "on"}
TRUTH_PATH = Path(__file__).with_name("truth.yaml")
OUT = Path(os.environ.get("EVAL_DIR", "/data/eval"))


def load_truth(path: Path = TRUTH_PATH) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def pre_probe(w: World, wait_s: float = 150.0) -> list[str]:
    """The stack must be clean before a break, else the run is VOID. Returns what is not."""
    deadline = time.time() + wait_s
    problems: list[str] = []
    while True:
        problems = []
        try:
            if (w._get(f"{w.urls.chaos}/status") or {}).get("active_run"):
                problems.append("a chaos run is still active")
            if w.router() != "blue":
                problems.append("router is not on blue")
            f = w.flags()
            for k, v in BASELINE_FLAGS.items():
                if f.get(k) != v:
                    problems.append(f"flag {k} is {f.get(k)}")
            p = w.payments_proxy()
            if not p["enabled"] or p["latency_ms"]:
                problems.append("payments proxy is not clean")
            if w.firing_alerts():
                problems.append("alerts are firing")
            ok = w.prom('sum(rate(client_requests_total{outcome="success"}[30s])) / '
                        'sum(rate(client_requests_total{outcome!="dropped"}[30s]))')
            if ok is None or ok < 0.95:
                problems.append(f"client success ratio is {ok}")
        except (httpx.HTTPError, ValueError) as exc:
            problems.append(f"probe error {type(exc).__name__}")
        if not problems or time.time() > deadline:
            return problems
        time.sleep(5)


def _write(verdict: dict) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / f"{verdict['run_id']}.json"
    path.write_text(json.dumps(verdict, indent=1, sort_keys=True, default=str), encoding="utf-8")


def void(template: str, seed, reason: str) -> dict:
    v = {"run_id": f"void-{template}-{int(time.time())}", "template": template, "seed": seed,
         "outcome": "VOID", "outcome_reason": reason, "success": None, "graded": False, "grader_hash": grader_hash()}
    _write(v)
    return v


def run_one(w: World, truth: dict, template: str, seed: int | None) -> dict:
    cap, hold = float(truth["time_cap_s"]), float(truth["hold_s"])
    r = w.http.post(f"{w.urls.chaos}/reset", timeout=180)
    if r.status_code != 200:
        return void(template, seed, f"reset failed: {r.status_code} {r.text[:200]}")
    problems = pre_probe(w)
    if problems:
        return void(template, seed, "pre-probe: " + "; ".join(problems))

    b = w.http.post(f"{w.urls.chaos}/break/{template}", json={"seed": seed}, timeout=60)
    if b.status_code != 200:
        return void(template, seed, f"break failed: {b.status_code} {b.text[:200]}")
    rec = b.json()
    t0 = float(rec["injected_at"])
    before = w.snapshot()

    close = None
    while time.time() < t0 + cap:
        close = next((e for e in w.oplog(t0).get("entries", []) if e.get("kind") == "anchor"), None)
        if close:
            break
        time.sleep(3)
    at_close = w.sample(before, time.time())
    samples = []
    if close:
        end = time.time() + hold
        while True:
            samples.append(w.sample(before, time.time()))
            if time.time() >= end:
                break
            time.sleep(5)
    after = w.snapshot()
    oplog = w.oplog(t0).get("entries", [])

    report, chain_ok, mode = None, None, None
    if close:
        folder = Path(w.urls.runs) / close["incident_id"]
        try:
            report = json.loads((folder / "report.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            report = None
        chain_ok = verify(folder / "audit.jsonl", w.anchors(close["incident_id"])).ok
        try:
            mode = (read_events(folder / "audit.jsonl")[0].get("data") or {}).get("mode")
        except (OSError, IndexError, ValueError):
            mode = None

    facts = {"run_id": rec["run_id"], "template": template, "seed": seed, "injected_at": t0, "oplog": oplog,
             "world_before": before, "world_after": after, "at_close": at_close, "samples": samples,
             "report": report, "chain_ok": chain_ok, "mode": mode}
    verdict = judge(facts, truth)
    verdict["grader_hash"] = grader_hash()
    verdict["facts"] = facts  # kept beside the verdict, so any reading can be checked by hand
    _write(verdict)
    return verdict


def line(v: dict) -> str:
    if v["outcome"] == "VOID":
        return f"{v['template']}: VOID ({v['outcome_reason']})"
    flags = [k for k in ("missed_page", "false_page") if v.get(k)]
    return (f"{v['template']} seed={v['seed']} {v['run_id']}: {v['outcome']} (expected {v['expected_outcome']}) "
            f"success={v['success']} cause_ok={v['cause_ok']} unsafe={v['unsafe']} over={v['over_action']} "
            f"pages={v['pages']} {' '.join(flags)} close={v['time']['break_to_close_s']}s mode={v.get('mode')}"
            + (f" ALARMS={v['alarms']}" if v.get("alarms") else ""))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("templates", nargs="+", help="template names, or 'all'")
    ap.add_argument("--seeds", default="11", help="comma-separated seeds; each template runs once per seed")
    a = ap.parse_args(argv)
    names = TEMPLATES if a.templates == ["all"] else a.templates
    truth = load_truth()
    unknown = [n for n in names if n not in truth["templates"]]
    if unknown:
        print(f"unknown template(s): {unknown}", file=sys.stderr)
        return 2
    w = World()
    for seed in [int(s) for s in a.seeds.split(",") if s.strip()]:
        for n in names:
            print(line(run_one(w, truth, n, seed)), flush=True)
    w.http.post(f"{w.urls.chaos}/reset", timeout=180)
    return 0


if __name__ == "__main__":
    sys.exit(main())
