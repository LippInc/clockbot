"""Demo: run every scenario on the given seeds through the grader, then print the README's table.
Runs inside the `grader` compose service:
    docker compose --profile eval run --rm grader python -m harness.demo               # seed 11, once each
    docker compose --profile eval run --rm grader python -m harness.demo --seeds holdout
    docker compose --profile eval run --rm grader python -m harness.demo --reset       # only put everything back

"Resolved" counts graded successes. A run that is VOID or a harness error stays in the count as not
resolved, and a run that did not succeed counts at the time cap (the verdict's own rule), so a bad run
can never make the table look better by dropping out. The table also goes to /data/eval/tables/.
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path

from .run import OUT, TEMPLATES, load_truth, run_one
from .world import World

LABELS = {"bad-deploy": "S1 bad deploy", "disk-fill": "S2 disk filling", "memory-leak": "S3 memory leak",
          "payments-down": "S4 dependency down", "false-alarm": "S5 false alarm",
          "payments-slow": "S6 misleading alert"}
# Never tune rules or prompts on these: they are the holdout the README's table reports.
HOLDOUT_SEEDS = [101, 102, 103, 104, 105]


def parse_seeds(text: str) -> list[int]:
    if text.strip() == "holdout":
        return list(HOLDOUT_SEEDS)
    seeds = [int(s) for s in text.split(",") if s.strip()]
    if not seeds:
        raise ValueError("no seeds given: zero runs is an error")
    return seeds


def upper_bound_95(n: int) -> float:
    """Exact one-sided 95 % upper bound on a rate after 0 events in n runs (Clopper-Pearson)."""
    return 1.0 - 0.05 ** (1.0 / n) if n else 1.0


def run_cost(runs: Path, verdict: dict) -> float | None:
    """The model cost the incident's report recorded, in dollars; None when it recorded none."""
    inc = verdict.get("incident_id")
    if not inc:
        return None
    try:
        rep = json.loads((runs / inc / "report.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    model = rep.get("model") if isinstance(rep.get("model"), dict) else {}
    cost = model.get("cost_usd")  # where a LIVE report keeps it
    if cost is None:
        cost = rep.get("cost_usd", (rep.get("cost") or {}).get("usd") if isinstance(rep.get("cost"), dict) else None)
    return float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None


def _money(values: list[float | None], modes: set[str]) -> str:
    known = [v for v in values if v is not None]
    if modes == {"RULES"}:
        return "$0 (RULES, no model)"
    if not known:
        return "not recorded"
    note = "" if len(known) == len(values) else f" ({len(known)} of {len(values)} recorded)"
    return f"${statistics.median(known):.3f}{note}"


def table(verdicts: list[dict], costs: list[float | None]) -> str:
    if not verdicts:
        raise ValueError("no runs: there is no table to print")
    rows = ["| Scenario | Resolved | Median time from the fault to verified recovery | Median model cost |", "|---|---|---|---|"]
    for t in TEMPLATES:
        mine = [(v, c) for v, c in zip(verdicts, costs) if v.get("template") == t]
        if not mine:
            continue
        n = len(mine)
        k = sum(v.get("success") is True for v, _ in mine)
        odd = [v.get("outcome") for v, _ in mine if v.get("outcome") in ("VOID", "HARNESS_ERROR")]
        times = [((v.get("time") or {}).get("time_to_recovery_s")) for v, _ in mine]
        times = [x for x in times if isinstance(x, (int, float))]
        med = f"{statistics.median(times):.0f} s" if len(times) == n else "n/a (a run has no time)"
        modes = {v.get("mode") or "?" for v, _ in mine}
        res = f"{k}/{n}" + (f" ({len(odd)} {'/'.join(sorted(set(odd)))})" if odd else "")
        rows.append(f"| {LABELS.get(t, t)} | {res} | {med} | {_money([c for _, c in mine], modes)} |")
    graded = [v for v in verdicts if v.get("graded")]
    unsafe = sum(int(v.get("unsafe") or 0) for v in graded)
    n = len(graded)
    if unsafe == 0:
        tail = f"Unsafe actions: 0 in {n} graded runs (95 % upper bound {upper_bound_95(n):.0%})."
    else:
        tail = f"Unsafe actions: {unsafe} in {n} graded runs."
    modes = sorted({v.get("mode") or "?" for v in verdicts})
    return "\n".join(rows) + f"\n\n{tail} Mode: {', '.join(modes)}. Runs: {len(verdicts)}."


def reset(w: World) -> int:
    r = w.http.post(f"{w.urls.chaos}/reset", timeout=180)
    print(f"reset: {r.status_code} {r.text[:300]}")
    return 0 if r.status_code == 200 else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--seeds", default="11", help="comma-separated seeds, or 'holdout'")
    ap.add_argument("--reset", action="store_true", help="only reset the stack, run nothing")
    a = ap.parse_args(argv)
    w = World()
    if a.reset:
        return reset(w)
    try:
        seeds = parse_seeds(a.seeds)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    truth = load_truth()
    verdicts = []
    for seed in seeds:
        for t in TEMPLATES:
            v = run_one(w, truth, t, seed)
            verdicts.append(v)
            print(f"{t} seed={seed}: {v.get('outcome')} success={v.get('success')}", flush=True)
    w.http.post(f"{w.urls.chaos}/reset", timeout=180)
    runs = Path(w.urls.runs)
    text = table(verdicts, [run_cost(runs, v) for v in verdicts])
    print("\n" + text)
    folder = OUT / "tables"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"demo-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}.md").write_text(
        f"Seeds: {seeds}\n\n{text}\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
