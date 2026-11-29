"""The verdict card service: after every break, the grader's own verdict, served on its own port.

    python -m harness.card_service

The `verdict-card` compose service runs it, on the grader's networks (appnet, dockchaos) plus front for its
published port, and never on a network the agent joins: the browser reaches it on 127.0.0.1:8091, as it reaches
the fault injector for "Break it". It holds no key and sends only GET requests:

- to chaos: `/status` once a second and `/truth/<run_id>` for each new break, so it knows which fault went in and when;
- through `harness.run.pre_probe`, one pass every few seconds while no fault is active, so it knows the stack was
  clean before the break, as `make eval` makes sure before each of its own breaks;
- through `harness.run._observe`, the grader's own observation (before-snapshot, the wait for the close in the ops
  API's job log, the hold window, the after-snapshot) and `harness.verdict.judge` on `harness/truth.yaml`.

It never resets, breaks or changes anything, and the agent's view is the same with or without it.

A break is checked only when the card saw it within LATE_S of the fault going in (its own before-picture of the world
must come before the agent can act) and a clean pre-probe lies within CLEAN_WINDOW_S before the break; a reset or
another break before the check ends leaves it unknown. When `make eval` (eval-results/<run_id>.json) or `make shift`
(eval-results/shift-<id>/<run_id>.json) graded the same run, the card shows that record, and shows RUNNING for a break
one of them drove until that record lands (EVAL_GRACE_S). The card's own records go to EVAL_DIR (eval-results/cards/ in
compose), never to the folder the scoreboard reads: the service refuses to start if they are the same folder.

Routes, all GET: /health; /card (the newest cards, and whether the next break will be checked); /verdict/<run_id>
(the full verdict record, facts included).
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from . import run as grader
from .card import card as card_of
from .card import running as running_card
from .card import waiting_for_eval
from .demo import run_cost
from .scoreboard import grader_hash
from .world import World

RUN_ID_RE = re.compile(r"^r-\d{8}T\d{6}Z-[0-9a-f]{4}$")  # chaos's own run ids (sandbox/chaos/app.py)
PORT = 8091
POLL_S = 1.0             # how often chaos's /status is read
PROBE_EVERY_S = 3.0      # one pre-probe pass this often while no fault is active
# The earliest alert comes about 10 s after a fault goes in (5 s scrapes, `for: 5s`..`10s` in sandbox/config/alerts.yml),
# so a before-picture taken within 8 s of the break comes before the agent can act on it.
LATE_S = 8.0
# The reading that counts is the newest one inside this window before the break (leaving out a dirty one that
# INJECTION_SETTLE_S, below, says may be the fault itself): it must be clean.
CLEAN_WINDOW_S = 20.0
# Chaos applies a break's steps (flags, deploy, toxics) and only then stamps `injected_at`, so a pre-probe pass that
# ends within this long of the stamp may have read the fault going in. Such a pass cannot say the stack was dirty before
# the break, so a dirty one is skipped, but only when every problem it shows is one of BREAK_CAUSED, below. 2 s is a
# judgement, not a measured figure: a pass is a handful of GETs and takes well under a second, so it covers a pass that
# read the last step as it landed, plus the time chaos takes to stamp.
INJECTION_SETTLE_S = 2.0
# The pre_probe problems (harness/run.py pre_probe's own wording, matched by prefix; a test pins them to it) that a
# break's own steps cause at once, so a reading showing only these, inside INJECTION_SETTLE_S, may be the fault going in:
#   "a chaos run is still active"   chaos marks the run active (sandbox/chaos/app.py:222, set_active) right after the
#                                   steps and the stamp, so a pass begun before the stamp can read it
#   "router is not on blue"         the deploy step (sandbox/chaos/inject.py:298, apply_deploy) switches the router
#   "flag "                         the flags step (sandbox/chaos/inject.py:226, apply_flags) sets flags off baseline
#   "payments proxy is not clean"   the toxiproxy step (sandbox/chaos/inject.py:310, apply_toxiproxy) disables the proxy
#                                   or adds latency to it
# Every other problem is not skipped, whatever its timing, because a break cannot cause it within this long:
# "N alerts are pending or firing" (a 5 s scrape plus `for:` 5-10 s in sandbox/config/alerts.yml), "client success
# ratio is X" (a 30 s rate window), "cannot read the alerts", and "probe error <Exc>" (a dead service or a timeout).
BREAK_CAUSED = ("a chaos run is still active", "router is not on blue", "flag ", "payments proxy is not clean")
# `make eval` and `make shift` write their record the moment their own observation ends, which is within seconds of the
# card's. A break either drove (both post an int seed; the dashboard's Break it posts none) shows RUNNING until the
# record lands, for at most this long after the card's own check ended, so a dead harness run never leaves a card
# waiting for ever.
EVAL_GRACE_S = 60.0
MAX_CHECKS = 4           # checks at once; one more break is said as not checked, never queued silently
KEEP = 10                # cards served
KEEP_DONE = 50           # finished runs kept in memory (all are on disk)
CORS_ORIGINS = "http://localhost:8080,http://127.0.0.1:8080"
SHIFT_DIR_RE = re.compile(r"^shift-[0-9A-Za-z-]+$")  # harness/shift.py new_folder: shift-<UTC stamp>-s<seed>[-<k>]


def cors_origins(env=os.environ) -> str:
    """The dashboard origins whose page may read the card: CORS_ORIGINS (compose: CARD_CORS_ORIGINS), else the
    default stack's dashboard on localhost:8080."""
    return env.get("CORS_ORIGINS") or CORS_ORIGINS


class Refusal(Exception):
    """The service will not start: the reason names the setting that broke the rule."""


@dataclass
class WatchedWorld(World):
    """The grader's World, counting its samples: harness.run._observe takes its first one at the close (or the cap)."""
    samples: int = 0
    first_sample_at: float | None = None

    def sample(self, before, ts):
        out = super().sample(before, ts)
        if self.first_sample_at is None:
            self.first_sample_at = ts
        self.samples += 1
        return out


def _thread(fn: Callable[[], None]) -> None:
    threading.Thread(target=fn, daemon=True).start()


class CardService:
    def __init__(self, *, truth: dict, cap_usd: float | None, cards_dir: Path, graded_dir: Path, runs_dir: Path,
                 chaos_url: str, http: httpx.Client | None = None, clock: Callable[[], float] = time.time,
                 observe: Callable = grader._observe, pre_probe: Callable = grader.pre_probe,
                 world: Callable[[], World] = WatchedWorld, probe_world: World | None = None,
                 spawn: Callable[[Callable[[], None]], None] = _thread):
        cards_dir, graded_dir = Path(cards_dir), Path(graded_dir)
        if cards_dir.resolve() == graded_dir.resolve():
            raise Refusal(f"EVAL_DIR is {cards_dir}, the folder `make eval` and the scoreboard read: a judge's press "
                          "is not an eval run, so the card writes its own records to a folder of their own "
                          "(eval-results/cards/ in compose)")
        if cards_dir.resolve() != Path(grader.OUT).resolve():
            raise Refusal(f"the card writes to {cards_dir} but harness.run writes its verdicts to {grader.OUT}: "
                          "set EVAL_DIR to the card's folder")
        try:  # a folder it cannot write would lose every verdict: say so now, not after the first break
            cards_dir.mkdir(parents=True, exist_ok=True)
            probe = cards_dir / ".write-check"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
        except OSError as exc:
            raise Refusal(f"it cannot write its records to {cards_dir} ({type(exc).__name__}: {exc}); python "
                          "tools/setup.py makes eval-results/ writable for the containers") from None
        self.truth, self.cap_usd = truth, cap_usd
        self.cards_dir, self.graded_dir, self.runs_dir = cards_dir, graded_dir, Path(runs_dir)
        self.chaos_url = chaos_url.rstrip("/")
        self.http = http or httpx.Client(timeout=5.0)
        self.clock, self.observe, self.pre_probe, self.world, self.spawn = clock, observe, pre_probe, world, spawn
        self.probe_world = probe_world or World()
        self.lock = threading.Lock()
        self.runs: dict[str, dict] = {}
        self.probes: list[tuple[float, list[str], float]] = []  # (pass started, its problems, pass ended), newest last
        self.chaos: dict = {"ok": None, "active_run": None, "error": "not read yet"}
        self._cards: dict[tuple, dict] = {}
        self._reload()

    # ---- start ------------------------------------------------------------------------------------------
    @classmethod
    def from_env(cls, env=os.environ, **kw) -> "CardService":
        from clockbot.agent.model import Caps  # the agent's own parsing of its spend caps, so both read one number
        try:
            cap = Caps.from_env(env).incident_usd
        except ValueError as exc:
            raise Refusal(str(exc)) from None
        return cls(truth=grader.load_truth(), cap_usd=cap, cards_dir=Path(grader.OUT),
                   graded_dir=Path(env.get("GRADED_DIR", "/data/eval")), runs_dir=Path(env.get("RUNS_DIR", "/data/runs")),
                   chaos_url=env.get("CHAOS_URL", "http://chaos:8090"), **kw)

    def _reload(self) -> None:
        """The cards of earlier runs, from the card's own folder (a restart keeps them)."""
        found = []
        # run ids begin with the break's own UTC time, so the name order is the time order: read the newest KEEP_DONE
        # (the rest are on disk and not served), not every card a long bench left behind, facts and all
        names = sorted((p for p in self.cards_dir.glob("r-*.json") if RUN_ID_RE.match(p.stem)),
                       key=lambda p: p.stem, reverse=True) if self.cards_dir.is_dir() else []
        for p in names:
            if len(found) >= KEEP_DONE:
                break
            try:
                v = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue  # cut off mid-write: not shown, as the scoreboard does not count it
            if isinstance(v, dict) and RUN_ID_RE.match(str(v.get("run_id"))) and p.stem == v["run_id"]:
                found.append(v)
        for v in found:
            self.runs[v["run_id"]] = {"rec": {"run_id": v["run_id"], "template": v.get("template"), "seed": v.get("seed"),
                                              "injected_at": _injected_at(v)},
                                      "phase": "done", "verdict": v, "world": None, "interrupted_at": None,
                                      "done_at": None}
        self._trim()

    def start(self) -> None:
        """Two loops: the watch on chaos, and the pre-probe apart from it, so a slow read of the stack (the grader's
        World waits up to 10 s per request) never makes the watch late for a break."""
        def watch():
            while True:
                try:
                    self.step()
                except Exception as exc:  # one odd answer never stops the watcher
                    self.chaos = {"ok": False, "active_run": None, "error": f"{type(exc).__name__}: {exc}"[:200]}
                time.sleep(POLL_S)

        def probe():
            while True:
                try:
                    self.probe_step()
                except Exception as exc:
                    now = self.clock()
                    self.probes = (self.probes + [(now, [f"probe error {type(exc).__name__}"], now)])[-40:]
                time.sleep(PROBE_EVERY_S)
        self.spawn(watch)
        self.spawn(probe)

    # ---- the watch --------------------------------------------------------------------------------------
    def _get(self, url: str) -> dict:
        r = self.http.get(url)
        r.raise_for_status()
        body = r.json()
        if not isinstance(body, dict):
            raise ValueError("not a JSON object")
        return body

    def step(self) -> None:
        """One look at chaos: a new break starts a check; a check whose fault went away is marked."""
        now = self.clock()
        try:
            active = self._get(f"{self.chaos_url}/status").get("active_run")
        except (httpx.HTTPError, ValueError) as exc:
            self.chaos = {"ok": False, "active_run": None, "error": f"{type(exc).__name__}: {exc}"[:200]}
            return
        self.chaos = {"ok": True, "active_run": active, "error": None}
        with self.lock:
            for rid, r in self.runs.items():
                if r["phase"] == "checking" and rid != active and r["interrupted_at"] is None:
                    r["interrupted_at"] = now  # reset or replaced while the check still needed the fault in place
        if isinstance(active, str) and RUN_ID_RE.match(active) and active not in self.runs:
            self._begin(active, now)

    def probe_step(self) -> None:
        """One pre-probe pass while no fault is active (with one active, the stack is not clean by definition)."""
        if not self.chaos.get("ok") or self.chaos.get("active_run"):
            return
        now = self.clock()
        # one pass: with a deadline already behind it, pre_probe reads once and never waits
        problems = list(self.pre_probe(self.probe_world, wait_s=-1.0))
        self.probes = (self.probes + [(now, problems, self.clock())])[-40:]

    def _not_clean(self, t0: float) -> list[str]:
        """Empty only when the NEWEST trusted reading within CLEAN_WINDOW_S before the break is clean; else what was
        wrong. A newer dirty reading wins over an older clean one, so a break is never graded on a stack the card's
        own ready line would call not armed, except a dirty pass that ended within INJECTION_SETTLE_S of the break and
        shows only problems the break's own steps cause at once (BREAK_CAUSED): it may have read the fault going in,
        so it is skipped (and counts only when no other reading exists). Any other problem decides as before."""
        before = [(ts, p, end) for ts, p, end in self.probes if ts <= t0]
        trusted = [(ts, p, end) for ts, p, end in before
                   if not p or end <= t0 - INJECTION_SETTLE_S or not all(x.startswith(BREAK_CAUSED) for x in p)] or before
        window = [(ts, p) for ts, p, end in trusted if ts >= t0 - CLEAN_WINDOW_S]
        if window:
            return window[-1][1]
        if not before:
            return ["the card had not read the stack before the break"]
        ts, problems, _ = trusted[-1]
        if not problems:
            return [f"the last clean reading was {t0 - ts:.0f} s before the break, more than {CLEAN_WINDOW_S:.0f} s"]
        return problems

    def _begin(self, run_id: str, now: float) -> None:
        try:
            rec = self._get(f"{self.chaos_url}/truth/{run_id}")
            t0 = float(rec["injected_at"])
            template = str(rec["template"])
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            rec = {"run_id": run_id, "template": None, "seed": None, "injected_at": now}
            self._done(rec, self._record(rec, "NOT_CHECKED", f"the fault injector's record of the break could not "
                                                             f"be read ({type(exc).__name__})"))
            return
        rec = {**rec, "run_id": run_id, "template": template}
        late = self.clock() - t0  # after the read: the before-picture is taken now, not when this look at chaos began
        with self.lock:
            busy = sum(1 for r in self.runs.values() if r["phase"] == "checking")
        if late > LATE_S:
            self._done(rec, self._record(rec, "NOT_CHECKED", f"the card saw this break {late:.0f} s after the fault "
                                                             f"went in, too late for its own picture of the world "
                                                             f"before Clockbot could act (it must within {LATE_S:.0f} s)"))
        elif problems := self._not_clean(t0):
            # the grader's own rule: a run on a stack that was not clean before the break is VOID
            self._done(rec, self._record(rec, "VOID", "pre-probe: " + "; ".join(problems)))
        elif busy >= MAX_CHECKS:
            self._done(rec, self._record(rec, "NOT_CHECKED", f"{busy} checks were already running"))
        else:
            w = self.world()
            with self.lock:
                self.runs[run_id] = {"rec": rec, "phase": "checking", "verdict": None, "world": w,
                                     "interrupted_at": None, "done_at": None}
            self.spawn(lambda: self._check(run_id))

    def _check(self, run_id: str) -> None:
        """One check, start to end. Whatever goes wrong, it ends with a record, never a card that stays RUNNING."""
        r = self.runs[run_id]
        rec = r["rec"]
        v: dict | None = None
        try:
            try:
                v = self.observe(r["world"], self.truth, rec["template"], rec.get("seed"), rec)
            except Exception as exc:
                reason = f"harness error after the break: {type(exc).__name__}: {exc}"[:300]
                v = self._record(rec, "HARNESS_ERROR", reason, alarms=[reason])
            with self.lock:
                stop = r["interrupted_at"]
            if stop is not None:
                v = {**v, "card": {**(v.get("card") or {}), "not_graded": f"the fault was reset or replaced "
                                   f"{stop - float(rec['injected_at']):.0f} s after the break, before the check ended"}}
                self._replace(v)
        finally:
            if v is None:  # only an error in the card's own code gets here
                v = {"run_id": run_id, "template": rec.get("template"), "outcome": "HARNESS_ERROR", "success": None,
                     "graded": False, "outcome_reason": "the card service failed while it checked this break"}
            with self.lock:
                r["verdict"], r["phase"], r["done_at"] = v, "done", self.clock()
            self._trim()

    def _save(self, v: dict) -> bool:
        """Write the record beside the card's verdicts; a write that fails is noted on the record, never fatal."""
        try:
            grader._write(v)
        except OSError as exc:
            v.setdefault("card", {})["not_saved"] = f"{type(exc).__name__}: {exc}"[:200]
            return False
        (v.get("card") or {}).pop("not_saved", None)
        return True

    def _replace(self, v: dict) -> None:
        """Save a record over the one `observe` already wrote for this run (a PASS or FAIL the run no longer stands
        for). If that write fails, the old record would come back as the run's grade after a restart, so it is
        removed (which also frees the space) and the write is tried once more."""
        if self._save(v):
            return
        try:
            (self.cards_dir / f"{v['run_id']}.json").unlink(missing_ok=True)
        except OSError:
            pass
        self._save(v)

    def _record(self, rec: dict, outcome: str, reason: str, alarms: list[str] | None = None) -> dict:
        """A record for a break the card did not grade, in the shape of harness.run's VOID and HARNESS_ERROR ones,
        under the chaos run id, written beside the card's verdicts."""
        v = {"run_id": rec["run_id"], "template": rec.get("template"), "seed": rec.get("seed"), "outcome": outcome,
             "outcome_reason": reason, "success": None, "graded": False, "grader_hash": grader_hash(),
             "injected_at": rec.get("injected_at"), "configured_mode": grader.CONFIGURED_MODE}
        if alarms:
            v["alarms"] = alarms
        self._save(v)
        return v

    def _done(self, rec: dict, v: dict) -> None:
        with self.lock:
            self.runs[rec["run_id"]] = {"rec": rec, "phase": "done", "verdict": v, "world": None, "interrupted_at": None,
                                        "done_at": self.clock()}
        self._trim()

    def _trim(self) -> None:
        with self.lock:
            done = sorted((rid for rid, r in self.runs.items() if r["phase"] == "done"),
                          key=lambda rid: float(self.runs[rid]["rec"].get("injected_at") or 0), reverse=True)
            for rid in done[KEEP_DONE:]:
                del self.runs[rid]
            for key in [k for k in self._cards if k[0] not in self.runs]:
                del self._cards[key]

    # ---- what is served ---------------------------------------------------------------------------------
    def _shift_folders(self) -> list[Path]:
        """The newest KEEP_DONE shift folders (`make shift` writes eval-results/shift-<UTC stamp>-s<seed>/): the stamp
        leads the name, so the name order is the time order, and a long bench's old shifts are never listed."""
        try:
            names = sorted((p for p in self.graded_dir.iterdir() if SHIFT_DIR_RE.match(p.name) and p.is_dir()),
                           key=lambda p: p.name, reverse=True)
        except OSError:
            return []
        return names[:KEEP_DONE]

    def _graded(self, run_id: str, folders: list[Path] | None = None) -> tuple[dict, str] | None:
        """(the harness run's own verdict for this run, whose it is): `make eval`'s `<run_id>.json` beside the
        scoreboard's records, else `make shift`'s in its own shift folder. Never the card's own folder. `folders` is a
        list of shift folders already taken (a poll lists them once for all its cards); None lists them now."""
        if folders is None:
            folders = self._shift_folders()
        for path, source in [(self.graded_dir / f"{run_id}.json", "make eval"),
                             *((d / f"{run_id}.json", "make shift") for d in folders)]:
            try:
                v = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(v, dict) and v.get("run_id") == run_id and "outcome" in v:
                return v, source
        return None

    def graded(self, run_id: str) -> dict | None:
        """The verdict `make eval` or `make shift` wrote for this run, when one of them graded it too."""
        found = self._graded(run_id)
        return found[0] if found else None

    def verdict(self, run_id: str, folders: list[Path] | None = None) -> tuple[dict | None, str]:
        """(the record, where it came from): the harness run's when it graded the run ("make eval" or "make shift"),
        else the card's own."""
        found = self._graded(run_id, folders)
        if found is not None:
            return found
        r = self.runs.get(run_id)
        if r and r["verdict"] is not None:
            return r["verdict"], "card"
        p = self.cards_dir / f"{run_id}.json"
        try:
            v = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None, ""
        return (v, "card") if isinstance(v, dict) and v.get("run_id") == run_id else (None, "")

    def _eval_due(self, run_id: str, r: dict, now: float, folders: list[Path] | None = None) -> bool:
        """Did a harness run (`make eval` or `make shift`) drive this break, and is its record still within its grace
        to land? Either posts an int seed; the dashboard's Break it and the chaos panel post none."""
        seed, done_at = r["rec"].get("seed"), r.get("done_at")
        return (isinstance(seed, int) and not isinstance(seed, bool) and done_at is not None
                and now - done_at < EVAL_GRACE_S and self._graded(run_id, folders) is None)

    def _finished(self, run_id: str, r: dict, now: float, folders: list[Path] | None = None) -> dict:
        if self._eval_due(run_id, r, now, folders):
            return waiting_for_eval(run_id=run_id, template=r["rec"].get("template"), seed=r["rec"].get("seed"),
                                    injected_at=r["rec"].get("injected_at"), incident_id=None)
        v, source = self.verdict(run_id, folders)
        v = v or r["verdict"]
        key = (run_id, source)
        with self.lock:  # the request handler fills this cache while a check thread may trim it
            hit = self._cards.get(key)
        if hit is None:
            c = card_of(v, self.truth, cost=run_cost(self.runs_dir, v), cap_usd=self.cap_usd)
            hit = {**c, "source": source, "injected_at": _injected_at(v) or r["rec"].get("injected_at")}
            with self.lock:
                self._cards[key] = hit
        if v.get("graded") is False and run_id == self.chaos.get("active_run"):
            # a record written at once (VOID, NOT_CHECKED, nothing graded) for the fault that is still going: nameless,
            # like a running card, until that run is no longer the active one (demo-relay N3). The cache keeps the name.
            return {**hit, "template": None}
        return hit

    def _running(self, run_id: str, r: dict, now: float) -> dict:
        rec, w = r["rec"], r["world"]
        t0 = float(rec["injected_at"])
        c = running_card(run_id=run_id, template=rec["template"], seed=rec.get("seed"), injected_at=t0, now=now,
                         cap_s=float(self.truth.get("time_cap_s", 300)), hold_s=float(self.truth.get("hold_s", 0)),
                         closed=bool(w is not None and w.first_sample_at is not None),
                         samples=w.samples if w is not None else 0,
                         incident_id=grader.primary_incident(self.runs_dir, t0))
        return {**c, "source": "card", "injected_at": t0}

    def ready(self, now: float) -> dict:
        """Will the next press be checked? Said from the same readings the check itself will use."""
        if not self.chaos.get("ok"):
            return {"armed": False, "why": f"the fault injector does not answer ({self.chaos.get('error')})"}
        active = self.chaos.get("active_run")
        if active:
            r = self.runs.get(active)
            if r and r["phase"] == "checking":
                return {"armed": False, "why": "a check is running"}
            return {"armed": False, "why": "the last fault is still active; make reset clears it"}
        if not self.probes:
            return {"armed": False, "why": "the grader has not read the stack yet"}
        ts, problems, _ = self.probes[-1]
        if problems:
            return {"armed": False, "why": "the stack is not clean yet (" + "; ".join(problems) + "); wait for it to "
                                          "settle after start-up, or make reset"}
        if now - ts > CLEAN_WINDOW_S:
            return {"armed": False, "why": f"the last reading of the stack is {now - ts:.0f} s old"}
        return {"armed": True, "why": "the stack is clean: the next Break it press gets an independent check"}

    def snapshot(self) -> dict:
        now = self.clock()
        with self.lock:
            runs = sorted(self.runs.items(), key=lambda kv: float(kv[1]["rec"].get("injected_at") or 0), reverse=True)
        folders = self._shift_folders()  # listed once for the whole poll, not once per card
        cards = [self._running(rid, r, now) if r["phase"] == "checking" else self._finished(rid, r, now, folders)
                 for rid, r in runs[:KEEP]]
        return {"cards": cards, "ready": self.ready(now), "grader_hash": grader_hash(), "now": now,
                "hold_s": self.truth.get("hold_s"), "time_cap_s": self.truth.get("time_cap_s")}


def _injected_at(v: dict) -> float | None:
    t = v.get("injected_at", (v.get("facts") or {}).get("injected_at"))
    return float(t) if isinstance(t, (int, float)) and not isinstance(t, bool) else None


def create_app(service: CardService, cors_origins: str = CORS_ORIGINS) -> FastAPI:
    app = FastAPI(title="Clockbot verdict card", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(CORSMiddleware, allow_origins=[o.strip() for o in cors_origins.split(",") if o.strip()],
                       allow_methods=["GET"])

    @app.get("/health")
    async def health():
        return {"ok": True}

    @app.get("/card")
    async def card():
        return JSONResponse(service.snapshot(), headers={"Cache-Control": "no-store"})

    @app.get("/verdict/{run_id}")
    async def verdict(run_id: str):
        if not RUN_ID_RE.match(run_id):
            raise HTTPException(400, "bad run id")
        v, source = service.verdict(run_id)
        if v is None:
            r = service.runs.get(run_id)
            raise HTTPException(409 if r and r["phase"] == "checking" else 404,
                                "the check is still running" if r else "no such run")
        if v.get("graded") is False and run_id == service.chaos.get("active_run"):
            # the full record of a not-graded run that is still going carries the fault's name too: nameless, like its
            # card, until the run is no longer the active one (fix 2 review F1)
            v = {**v, "template": None}
        return JSONResponse({"source": source, "verdict": v}, headers={"Cache-Control": "no-store"})

    return app


def main() -> int:
    import uvicorn
    try:
        service = CardService.from_env(os.environ)
    except Refusal as exc:
        print(f"verdict-card: refusing to start: {exc}", file=sys.stderr)
        return 2
    service.start()
    uvicorn.run(create_app(service, cors_origins(os.environ)), host="0.0.0.0", port=PORT,
                access_log=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
