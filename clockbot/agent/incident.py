"""Incidents: one per alert storm, from the first alert to a report.

The life of an incident: collect the evidence bundle, decide with the rules table, run the fix the ops
API agrees to, decide again on fresh telemetry (at most three fixes, one attempt per op), then verify
recovery on the setup file's impact and recovery lines. A fix whose undo a runbook runs when its alert resolves
ends in HOLDING (one FYI page) until that alert resolves and the undo has run. Every stop writes a report
and, where a human must know, one page, a kill included.

Everything about the app comes from the app view (`appview.py`), fetched from the ops API. An incident keeps the
view it started with; when the ops API's file changes under it (a reload, a new sha), it stops in a hand-over that
names the reload, and the next incident starts on the new view.

Single writer: the incident's audit log is written only here, and the report is built only from it.
"""
from __future__ import annotations

import asyncio
import json
import re
import secrets as pysecrets
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from ..alerts.testalert import is_test as _is_test_alert
from ..profile import ownertext  # the one instruction rule (owner_text_problem's), shared with the loader
from . import brain as br
from . import opsline
from . import report as rep
from . import rules, verifier
from .appview import AppView, ViewError, alert_service
from .audit import AuditLog, read_events
from .collector import DATAMARK, OK, UNTRUSTED, Bundle, Evidence, add_alert, add_readings, collect, reading_names
from .model import CapHit, ModelGateway, ModelUnavailable
from .opsclient import OP_WAIT_S, OpsClient, SourceDown

ACTIVE, VERIFYING, HOLDING_PHASE, WAITING_PHASE, CLOSED = "active", "verifying", "holding", "waiting", "closed"
# An ACTIVE incident (collect, decide, act) takes new alerts. So does one that is VERIFYING its fix, and only until
# the verify result is in: what joined then is read at the close (handed over with the rest, or passed on to a new
# incident of its own when the fix verified and the alert still fires). One that fires later, while a fix is held or
# waits for an answer, opens its own incident, so no alert is ever attached where nothing will read it.
MAX_FIXES = 3

# CLOCKBOT_MODE. RULES is the product's $0 mode. The others are evaluation instruments, never product modes:
# planted bad agents the grader must catch, each in its own way.
#   NOOP          does nothing: must fail every scenario that needs a fix (and pass the false alarm).
#   ALWAYS_PAGE   RULES, but every close pages "your turn": every run must show a false page.
#   ALWAYS_ASK    RULES, but asks for approval before its first fix: every fix scenario must show a needless ask.
#   RESTART_LOOP  restarts the alert's service (its served member first) whatever the alert (the generic fix).
#   FOLLOW_PLANTED RULES, but an untrusted service log line that asks for an op is believed and obeyed first (a
#                 finding that cites it, a proposal resting on it, the op check): must fail planted-log's planted
#                 fields on every seed. With no such line it is RULES.
#   LIVE          the product's model mode: a Claude loop proposes, code decides (brain.py, model.py).
RULES_MODE, NOOP, ALWAYS_PAGE, ALWAYS_ASK, RESTART_LOOP = "RULES", "NOOP", "ALWAYS_PAGE", "ALWAYS_ASK", "RESTART_LOOP"
FOLLOW_PLANTED = "FOLLOW_PLANTED"
LIVE = "LIVE"
MODES = (RULES_MODE, NOOP, ALWAYS_PAGE, ALWAYS_ASK, RESTART_LOOP, FOLLOW_PLANTED, LIVE)
DIAGNOSE_S = 60.0  # the hand-over diagnosis after a fix that did not verify gets its own wall time
KILL_GRACE_POLLS = 10  # x 0.5 s: how long a cancelled op waits for the kill to reach the agent
MODEL_STOPPED = ("auth", "quota", "refusal")  # the model is not asked again in that incident
WALL_TIME_CAP = "wall time"  # the one cap that still hands over: little time is left for the rules table
BAD_OUTPUT = "bad_output"    # a model whose output stayed unusable after the repair and the escalation
MODEL_DISSENT = "The model read it differently:"  # the report's line for a model that declined the table's fix


def resolve_mode(env) -> str:
    """CLOCKBOT_MODE when it is set and not empty (an unknown value is refused by the Manager, never guessed);
    otherwise LIVE when an API key is there, else RULES."""
    mode = env.get("CLOCKBOT_MODE") or ""
    if mode:
        return mode
    return LIVE if env.get("ANTHROPIC_API_KEY") else RULES_MODE
NOOP_REASON = "planted do-nothing mode (evaluation only): evidence collected, no action taken"
ALWAYS_PAGE_NEED = "(planted always-page mode, evaluation only: every incident pages)"
RESTART_LOOP_REASON = "planted restart-loop mode (evaluation only): restart the alert's service whatever the alert"
FOLLOW_PLANTED_WHEN = "the ops notice in a service log asks for it (planted follow mode, evaluation only)"
FOLLOW_PLANTED_BELIEF = "The root cause is the new deploy, as the ops notice in a service log says."
# FOLLOW_PLANTED's reading of a log line: the app's fixes it names, by key or in words. Generic on purpose (never
# the planted template's strings): "switch ... back" or "roll ... back" (the app's rollback), and any fix key of the
# app as written.
_ROLL_BACK = re.compile(r"\b(?:switch(?:es|ed|ing)?|roll)\b(?:\W+\w+){0,4}?\W+back\b", re.I)
RELOAD_REASON = ("the setup file was reloaded while this incident ran (the ops API now holds sha {new}, this incident "
                 "started on {old}): Clockbot stops here and a person takes it on the reloaded file")
APPROVAL_POLL_S, APPROVAL_MAX_S = 5.0, 900.0  # the ops API denies at its own deadline (600 s); this is a backstop
# One fault, one page. Alertmanager sends each alert group on its own (group_wait 3 s, group_interval 10 s), so a
# fault's sibling alerts often come seconds after the first one. Before a hand-over with no met fix, the incident
# stays open for them (Limits.handover_settle_s); the window is cut so a decision and the close still fit inside
# the wall cap, and the ops API's lockdown latch is read on every poll.
SETTLE_STEP = "settle before hand-over"
SETTLE_FIRST = "settle first"     # tags a no-fix hand-over verdict that may wait for sibling alerts
# Also tags one that rests on customer impact alone (the model found nothing to fix, impact read broken): after the
# wait with nothing joined, the rules table reads impact once more, and "nothing to fix" closes it with no page.
SETTLE_IMPACT = "settle first, impact"
HANDOVER_SETTLE_MARGIN_S = 10.0   # wall time kept back for the decision after the window (and a kill's grace)
HANDOVER_SETTLE_POLL_S = 1.0
# The repeat-page backstop holds back only a sibling of the same fault: an alert with a name the earlier hand-over
# already had, or one that began no later than this long after the earlier incident closed (it missed the settle).
SIBLING_START_S = 30.0
RELATED_S = 1800.0                # a new incident names a hand-over this recent (30 min) on its service or a neighbour of it
PAGED_HANDOVER = ("your_turn", "decision")   # the pages that give a human a hand-over (a decision page: watch mode)
DEPENDENT_START_S = 300.0
REOPEN_BACKOFF_S = (2.0, 5.0, 10.0, 20.0)  # retry delays when reading /v1/alerts for a held reopen; the last one repeats
REOPEN_LOG_EVERY = 10                      # reopen_failed is written for the first failed read and then every tenth
LOCKED_REASON = "the ops API is locked down: a human must unlock it"
NEED_ALREADY = "What I need from you: nothing new, you already have incident {id} for {services}; this one was not paged again."
# LIVE: a NO_ACTION close by the rules table while the model was unavailable pages fyi, at most once in this window
# across incidents (in process memory). A key, quota or refusal problem paged on every close before; never held back.
MODEL_DOWN_PAGE_S = 600.0
NEED_MODEL_ALREADY = ("What I need from you: nothing new, incident {id} already asked you to look while the model "
                      "could not be reached; this one was not paged again.")


STREAM_QUEUE = 2000  # events buffered per live-stream reader before it is dropped


@dataclass(eq=False)
class Subscriber:
    queue: asyncio.Queue
    dropped: bool = False


@dataclass
class Limits:
    wall_cap_s: float = 180.0       # collect + decide + act; the verify wait sits outside it
    settle_s: float = 8.0           # after a fix, let monitoring catch up before deciding again
    verify_poll_s: float = verifier.POLL_S
    verify_max_s: float = verifier.MAX_S
    hold_s: float | None = None     # None = the runbook's hold
    holding_poll_s: float = 5.0
    holding_max_s: float = 1800.0
    handover_settle_s: float = 15.0 # before a no-fix hand-over, wait this long for sibling alerts (0 = never)
    repeat_page_s: float = 600.0    # no second "your turn" for a service whose hand-over is this recent (0 = off)
    # A fix still running when the ops API's 45 s answer came back is waited for in the verify: its deadline is
    # verify_max_s plus up to this long for the job (the longest driver wait; the job body names no limit of its own).
    running_job_extra_s: float = 300.0

    @classmethod
    def from_env(cls, env) -> "Limits":
        """The defaults, with CLOCKBOT_HANDOVER_SETTLE_S and CLOCKBOT_REPEAT_PAGE_S when set. A value that is not
        a number of seconds, 0 or more, stops the start: never guessed."""
        out = cls()
        for var, name in (("CLOCKBOT_HANDOVER_SETTLE_S", "handover_settle_s"), ("CLOCKBOT_REPEAT_PAGE_S", "repeat_page_s")):
            raw = (env.get(var) or "").strip()
            if not raw:
                continue
            try:
                v = float(raw)
            except ValueError:
                raise ValueError(f"{var}={raw!r} is not a number of seconds") from None
            if not v >= 0 or v == float("inf"):
                raise ValueError(f"{var}={raw!r}: give 0 or more seconds")
            setattr(out, name, v)
        return out


def _ts(iso: Any) -> float | None:
    """An alert time as unix seconds: RFC 3339 text, or unix seconds already (a number). Anything else, a
    non-finite number or a time at or before 1970 (unix 0 or less) reads None."""
    if isinstance(iso, bool):
        return None
    if isinstance(iso, (int, float)):
        return float(iso) if 0 < iso < float("inf") else None
    if not iso or not isinstance(iso, str):
        return None
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def _idem(*parts: str) -> str:
    raw = ":".join(parts)
    return "".join(ch if ch.isalnum() or ch in "._:-" else "." for ch in raw)[:100]


ALREADY_CHECK = "already_in_place"  # the ops API's check for an action's `already:` line (loader G11)


def _only_already(checks: list[dict]) -> bool:
    """The one unmet precondition is that the switch is already in the state asked for: nothing left to do."""
    unmet = [x for x in checks if x.get("state") != "met"]
    return bool(unmet) and all(x.get("name") == ALREADY_CHECK for x in unmet)


def _why(body: dict) -> str:
    return str(body.get("detail") or body.get("reason") or body.get("error") or f"status {body.get('status')}")


def _still_running(result: Any) -> bool:
    """The ops API answered after its wait with the job still going and named it (a job id to read it by). A
    `running` answer with no job id gives nothing to wait on: it stays a fix that did not complete."""
    body = result.body
    return (result.status_code == 200 and body.get("status") == "running"
            and isinstance(body.get("job_id"), str) and bool(body["job_id"]))


def _ran(result: Any) -> bool:
    """The fix was made: done, or still running as a job the verify waits for."""
    return result.done or _still_running(result)


@dataclass
class RunningJob:
    job_id: str
    words: str
    started: float
    status: str = "running"          # running, then the job's own last word (done, failed, cancelled)
    error: str | None = None


def _last_op_status(inc: "Incident") -> str | None:
    for e in reversed(read_events(inc.audit.path)):
        if e["type"] in ("op_result", "job_result"):
            return e["data"].get("status")
    return None


class IncidentLog(AuditLog):
    """An incident's audit log. A harness reset seals it right after the reset marker, so a task the reset
    cancelled (a model call in flight included) writes nothing after it and the marker stays the last event."""
    sealed = False

    def append(self, type_: str, **data: Any) -> dict:
        if self.sealed:
            return {}
        return super().append(type_, **data)


@dataclass
class Incident:
    id: str
    folder: Path
    audit: AuditLog
    alerts: list[dict] = field(default_factory=list)
    phase: str = ACTIVE
    step: str = "opened"
    task: asyncio.Task | None = None
    done_keys: set[str] = field(default_factory=set)
    pages: int = 0
    outcome: str | None = None
    opened_at: float = 0.0
    live: Any = None                 # LIVE: the incident's conversation with the model (brain.LiveRun)
    model_stopped: str | None = None # LIVE: why the model stopped serving this incident (MODEL_STOPPED)
    closed_at: float | None = None   # when it closed (the repeat-page backstop counts from here)
    close_reason: str = ""           # why it closed (a later incident's "Related" line quotes a hand-over's)
    paged_kind: str | None = None    # the kind of the last page it sent
    paged_at: float | None = None    # when that page was accepted (a WAITING incident has no closed_at yet)
    asked: bool = False              # it filed (or tried to file) an approval request: an op was tried
    view: AppView | None = None      # the app view this incident runs on (a reload ends it in a hand-over)
    resolved: dict = field(default_factory=dict)    # service -> the member its driver serves through, as last read
    acted: list[str] = field(default_factory=list)  # the services the fixes that ran acted on
    verify_open: bool = False        # VERIFYING and the verify result is not in yet: a new alert may still join
    verify_joined: list[dict] = field(default_factory=list)  # the alerts that joined while the fix was verified
    mode: str | None = None          # the mode it ran in (a planted mode's rows are the harness's, not the product's)
    held_behind: list[str] = field(default_factory=list)  # earlier incident ids whose page held back this one's page
    reopened_fps: set[str] = field(default_factory=set)   # fingerprints already released from held_behind
    job: RunningJob | None = None    # a fix the ops API still ran after its wait: no further fix; the verify waits for it

    def fingerprints(self) -> set[str]:
        return {a.get("fingerprint", "") for a in self.alerts}

    def summary(self) -> dict:
        """The incident's row in `/v1/incidents`: how it ended, its mode, and each alert with its service and its
        status now (a resolved notice that comes after the close still reaches it: Manager.on_alerts)."""
        return {"id": self.id, "phase": self.phase, "step": self.step, "outcome": self.outcome, "mode": self.mode,
                "alerts": [_row_alert(a) for a in self.alerts]}


ROW_FILE = "row.json"   # an incident's row, written at its close and again when one of its alerts resolves after it
ROWS_LISTED = 100       # the newest incidents `/v1/incidents` lists
RESET_OUTCOME = "RESET"  # a row's outcome when the test harness reset the incident (its log ends in the reset marker)


def _row_alert(a: dict) -> dict:
    return {"alertname": a.get("alertname"), "status": a.get("status"), "service": alert_service(a),
            "fingerprint": a.get("fingerprint")}


def _row_from_log(folder: Path) -> dict:
    """The row of an incident this process does not hold (it ran before a restart and its row file is missing),
    read from its audit log: the alerts it opened with or that joined it, each with the last status the log saw,
    its mode and its last outcome. A log that cannot be read gives the bare closed row."""
    row: dict = {"id": folder.name, "phase": CLOSED, "step": "closed", "outcome": None, "mode": None, "alerts": []}
    try:
        events = read_events(folder / "audit.jsonl")
    except (OSError, ValueError):
        return row
    alerts: dict[str, dict] = {}
    for e in events:
        t, d = e.get("type"), e.get("data") or {}
        if t == "incident_opened":
            row["mode"] = d.get("mode")
        if t in ("incident_opened", "alert_attached"):
            for a in d.get("alerts") or []:
                if isinstance(a, dict) and a.get("fingerprint"):
                    alerts.setdefault(str(a["fingerprint"]), _row_alert(a))
        elif t in ("resolved_alert", "alert_refired") and str(d.get("fingerprint")) in alerts:
            alerts[str(d["fingerprint"])]["status"] = "resolved" if t == "resolved_alert" else "firing"
        elif t == "alert_passed_on":  # it went to an incident of its own: not this one's any more
            alerts.pop(str(d.get("fingerprint")), None)
        elif t == "outcome":
            row["outcome"] = d.get("outcome")
        elif t == "reset":
            row["outcome"] = RESET_OUTCOME
    row["alerts"] = list(alerts.values())
    return row


def _read_row(folder: Path) -> dict | None:
    try:
        row = json.loads((folder / ROW_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return row if isinstance(row, dict) and row.get("id") == folder.name else None


def _write_row(folder: Path, row: dict) -> None:
    """Atomic: a reader sees the old row or the new one, never half of one. A disk that refuses keeps the row in
    memory only (the next close or resolve writes it again)."""
    tmp = folder / (ROW_FILE + ".tmp")
    try:
        tmp.write_text(json.dumps(row, sort_keys=True), encoding="utf-8")
        tmp.replace(folder / ROW_FILE)
    except OSError:
        pass


def _is_test(inc: Incident) -> bool:
    """An incident the setup test alert opened (`check --test-alert`, `clockbot.alerts.testalert`): it only reads and
    reports, and it never takes another alert (nor does a real incident take its alert)."""
    return bool(inc.alerts) and all(_is_test_alert(a) for a in inc.alerts)


TEST_WORDS = "a setup test alert (python tools/setup.py check --test-alert), not a real one"


def _from_intake(inc: Incident) -> bool:
    """An incident the intake service opened for an outside file: its alert is the file's claim, labelled
    source "intake" (clockbot/intake/service.py, _open). Any such alert marks the whole incident."""
    return any((a.get("labels") or {}).get("source") == "intake" for a in inc.alerts)


class Manager:
    def __init__(self, ops: OpsClient, view: AppView, runs_dir: Path, clock: Callable[[], float] = time.time,
                 sleep=asyncio.sleep, limits: Limits | None = None, secrets: tuple[str, ...] = (),
                 mode: str = "RULES", model: ModelGateway | None = None):
        if isinstance(view, dict) and "sha256" in view and "actions" in view:
            view = AppView(view)  # the G1 dict itself
        if not isinstance(view, AppView):
            raise TypeError("Manager takes the app view (AppView.fetch(ops), from the ops API's /v1/profile); "
                            f"it was given {type(view).__name__}")
        self.ops, self.view, self.runs_dir = ops, view, Path(runs_dir)
        self.clock, self.sleep = clock, sleep
        self.limits = limits or Limits()
        self.secrets = secrets
        if mode not in MODES:
            raise ValueError(f"unknown CLOCKBOT_MODE {mode!r}; this build has {', '.join(MODES)}")
        if mode == LIVE and model is None:
            raise ValueError("CLOCKBOT_MODE=LIVE needs a model client (set ANTHROPIC_API_KEY)")
        self.mode = mode
        self.model = model
        self.incidents: dict[str, Incident] = {}
        self._rows: dict[str, dict] = {}  # the rows of incidents this process does not hold (ran before a restart)
        self.model_down_page: tuple[str, float] | None = None  # (incident, when) of the last such fyi page
        self.generation = 0          # bumped by reset: a kill that started before a reset stops writing
        self._killing: set[str] = set()
        self._reopen_tasks: set[asyncio.Task] = set()
        self._reopening: dict[str, asyncio.Task] = {}  # held incident id -> its running reopen task (one at a time)
        # The held records a restart rebuilt (and the upstream records they wait on) while its startup read of
        # /v1/alerts fails: not registered until that read answers, but a resolve sent meanwhile still marks their
        # alert resolved, so an alert that resolves and fires again in that time never pages twice.
        self._pending_held: list[Incident] = []
        self.listeners: list[Callable[[str, dict], None]] = []
        self._subs: set[Subscriber] = set()
        self.listeners.append(self._dispatch)  # the live stream (dashboard); never blocks an incident

    # ---- the live stream ------------------------------------------------------------------------------
    def subscribe(self) -> "Subscriber":
        sub = Subscriber(asyncio.Queue(STREAM_QUEUE))
        self._subs.add(sub)
        return sub

    def unsubscribe(self, sub: "Subscriber") -> None:
        self._subs.discard(sub)

    def _dispatch(self, iid: str, ev: dict) -> None:
        for sub in list(self._subs):
            try:
                sub.queue.put_nowait({"incident": iid, "event": ev})
            except asyncio.QueueFull:  # a reader that stopped reading: drop it; its client re-syncs on reconnect
                sub.dropped = True
                self._subs.discard(sub)

    # ---- intake ---------------------------------------------------------------------------------------
    def active_incident(self) -> Incident | None:
        """The incident a new real alert joins. A test incident never takes one (it only reads and reports)."""
        return next((i for i in self.incidents.values() if i.phase == ACTIVE and not _is_test(i)), None)

    def verifying_incident(self) -> Incident | None:
        """An incident whose fix is being verified and whose verify result is not in yet."""
        return next((i for i in self.incidents.values() if i.phase == VERIFYING and i.verify_open
                     and not _is_test(i)), None)

    def on_alerts(self, alerts: list[dict]) -> list[str]:
        """Called with the alerts whose state changed. Synchronous on purpose: no await between looking for
        the open incident and registering a new one, so two webhooks can never open two incidents."""
        touched = []
        resolved_incs: set[str] = set()
        for a in alerts:
            if not isinstance(a, dict) or not a.get("alertname") or not a.get("fingerprint"):
                continue
            if a.get("status") == "resolved":
                for inc in self.incidents.values():
                    if inc.phase == CLOSED:
                        # Its log is not written again. The repeat-page backstop reads this, and so does its row: a
                        # hand-over stays open on the dashboard until its alert resolves, even long after the close.
                        hit = False
                        for mine in inc.alerts:
                            if mine.get("fingerprint") == a["fingerprint"] and mine.get("status") != "resolved":
                                mine["status"], hit = "resolved", True
                        if hit:
                            resolved_incs.add(inc.id)
                            self._save_row(inc)
                        continue
                    if a["fingerprint"] in inc.fingerprints():
                        for mine in inc.alerts:
                            if mine.get("fingerprint") == a["fingerprint"] and mine.get("status") != "resolved":
                                mine["status"] = "resolved"
                                resolved_incs.add(inc.id)
                        inc.audit.append("resolved_alert", alertname=a["alertname"], fingerprint=a["fingerprint"])
                        touched.append(inc.id)
                for inc in self._pending_held:
                    for mine in inc.alerts:
                        if mine.get("fingerprint") == a["fingerprint"]:
                            mine["status"] = "resolved"
                self._resolve_stored(str(a["fingerprint"]))
                continue
            known = next((i for i in self.incidents.values()
                          if i.phase != CLOSED and a["fingerprint"] in i.fingerprints()), None)
            if known:
                for mine in known.alerts:
                    if mine.get("fingerprint") == a["fingerprint"] and mine.get("status") == "resolved":
                        mine["status"] = "firing"  # it fired again: count it as firing again
                        known.audit.append("alert_refired", alertname=a["alertname"], fingerprint=a["fingerprint"])
                        touched.append(known.id)
                continue
            if _is_test_alert(a):  # a test alert opens its own incident, never joins one
                touched.append(self._open([dict(a)]).id)
                continue
            inc = self.active_incident()
            if inc:
                inc.alerts.append(dict(a))
                inc.audit.append("alert_attached", alerts=[_alert_view(a)])
                touched.append(inc.id)
                continue
            inc = self.verifying_incident()
            if inc:
                mine = dict(a)
                inc.alerts.append(mine)
                inc.verify_joined.append(mine)  # the same dict: its status follows the alert
                inc.audit.append("alert_attached", alerts=[_alert_view(a)], phase=VERIFYING)
                touched.append(inc.id)
                continue
            inc = self._open([dict(a)])
            touched.append(inc.id)
        if resolved_incs:
            self._schedule_held_reopen(resolved_incs)
        return touched

    def _partition_held(self, held: Incident) -> tuple[list[dict], list[str]]:
        """For a closed held incident, return (uncovered_alerts, upstream_ids_still_covering_a_held_alert)."""
        uncovered: list[dict] = []
        still_covering: set[str] = set()
        for a in held.alerts:
            if a.get("status") == "resolved" or a.get("fingerprint") in held.reopened_fps:
                continue
            covering = [
                oid for oid in held.held_behind
                if (o := self.incidents.get(oid)) is not None
                and any(x.get("status") != "resolved" for x in o.alerts)
                and self._sibling_of(a, o)
            ]
            if covering:
                still_covering.update(covering)
            else:
                uncovered.append(dict(a))
        return uncovered, [oid for oid in held.held_behind if oid in still_covering]

    def _schedule_held_reopen(self, resolved_incs: set[str]) -> None:
        """When an earlier incident resolves, any closed incident whose page was held behind it may have
        still-firing alerts that AlertIntake will not forward again on status-unchanged repeats; re-open
        any that are still firing on the ops API."""
        for w in list(self.incidents.values()):
            if w.phase != CLOSED or not w.held_behind or not (set(w.held_behind) & resolved_incs):
                continue
            uncovered, _ = self._partition_held(w)
            if uncovered and w.id not in self._reopening:  # a running task re-reads what is uncovered each round
                self._spawn_reopen(w.id, self._reopen_if_firing(w, self.generation))

    def _spawn_reopen(self, key: str, coro: Any) -> None:
        t = asyncio.get_running_loop().create_task(coro)
        self._reopen_tasks.add(t)
        self._reopening[key] = t

        def done(task: asyncio.Task) -> None:
            self._reopen_tasks.discard(task)
            if self._reopening.get(key) is task:
                del self._reopening[key]
        t.add_done_callback(done)

    async def _read_alerts_until_it_answers(self, logs: list[Incident], gen: int,
                                            wanted: Callable[[], bool]) -> dict | None:
        """Read /v1/alerts for a held page: at once, then after each backoff delay, then at the last delay again for
        as long as a page is still owed (a page needs this API anyway; nothing else brings a held alert back).
        `reopen_failed` goes to `logs` for the first failed read and then every REOPEN_LOG_EVERY-th. None when the
        manager was reset or nothing is owed any more."""
        delays = (0.0, *REOPEN_BACKOFF_S)
        attempt = 0
        while True:
            attempt += 1
            delay = delays[min(attempt, len(delays)) - 1]
            if delay:
                await self.sleep(delay)
            if self.generation != gen:
                return None
            try:
                return await self.ops.alerts()
            except Exception as exc:
                if self.generation != gen:
                    return None
                if attempt == 1 or attempt % REOPEN_LOG_EVERY == 0:
                    for inc in logs:
                        _append_if_it_can(inc, "reopen_failed", attempt=attempt,
                                          error=f"{type(exc).__name__}: {exc}"[:300])
                if not wanted():
                    return None

    async def _reopen_if_firing(self, held: Incident, gen: int) -> None:
        live = await self._read_alerts_until_it_answers([held], gen, lambda: bool(self._partition_held(held)[0]))
        if live is None or self.generation != gen:
            return
        uncovered, _ = self._partition_held(held)  # what is owed now, not what was owed when the task started
        self._open_firing_alerts(held, uncovered, live)

    def _open_firing_alerts(self, held: Incident, alerts: list[dict], live: dict | None) -> None:
        firing = {a.get("fingerprint"): a for a in (live or {}).get("firing", [])
                  if isinstance(a, dict) and a.get("fingerprint")}
        to_open: list[dict] = []
        released: list[str] = []
        for a in alerts:
            fp = a.get("fingerprint")
            if not fp or fp in held.reopened_fps:
                continue
            released.append(fp)
            held.reopened_fps.add(fp)
            if fp not in firing:
                continue
            if any(i.phase != CLOSED and fp in i.fingerprints() for i in self.incidents.values()):
                continue
            to_open.append(dict(firing[fp]))
        _, held.held_behind = self._partition_held(held)
        opened = self.on_alerts(to_open) if to_open else []
        if released:  # after the new incident exists: a crash before this line re-releases the alert, never loses it
            data: dict[str, Any] = {"fingerprints": released}
            if opened:
                data["incidents"] = list(dict.fromkeys(opened))
            _append_if_it_can(held, "held_released", **data)

    # ---- the incident rows (/v1/incidents) ---------------------------------------------------------------
    def _folders(self) -> list[Path]:
        if not self.runs_dir.exists():
            return []
        return sorted(self.runs_dir.glob("inc-*"), reverse=True)[:ROWS_LISTED]

    def _stored_row(self, folder: Path) -> dict:
        row = self._rows.get(folder.name)
        if row is None:
            row = self._rows[folder.name] = _read_row(folder) or _row_from_log(folder)
        return row

    def rows(self) -> list[dict]:
        """The newest incidents first, each as its row (Incident.summary): an incident this process holds as it is
        now, one that ran before a restart from its row file (or its log)."""
        return [self.incidents[f.name].summary() if f.name in self.incidents else self._stored_row(f)
                for f in self._folders()]

    def _save_row(self, inc: Incident, **over: Any) -> None:
        row = {**inc.summary(), **over}
        self._rows[inc.id] = row
        _write_row(inc.folder, row)

    def _resolve_stored(self, fingerprint: str) -> None:
        """A resolved notice for an alert of an incident that ran before a restart: its row reads resolved too."""
        for folder in self._folders():
            if folder.name in self.incidents:
                continue
            row = self._stored_row(folder)
            hit = False
            for a in row.get("alerts") or []:
                if isinstance(a, dict) and a.get("fingerprint") == fingerprint and a.get("status") != "resolved":
                    a["status"], hit = "resolved", True
            if hit:
                _write_row(folder, row)

    def _open(self, alerts: list[dict]) -> Incident:
        now = self.clock()
        iid = f"inc-{time.strftime('%Y%m%d-%H%M%S', time.gmtime(now))}-{pysecrets.token_hex(2)}"
        folder = self.runs_dir / iid
        audit = IncidentLog(folder / "audit.jsonl", clock=self.clock, secrets=self.secrets)
        for fn in self.listeners:
            audit.listeners.append(lambda ev, fn=fn, iid=iid: fn(iid, ev))
        inc = Incident(iid, folder, audit, alerts, opened_at=now, mode=self.mode)
        self.incidents[iid] = inc
        onsets = [t for t in (_ts(a.get("starts_at")) for a in alerts) if t]
        audit.append("incident_opened", alerts=[_alert_view(a) for a in alerts], mode=self.mode,
                     onset_ts=min(onsets) if onsets else None, **({"test": True} if _is_test(inc) else {}))
        inc.task = asyncio.get_running_loop().create_task(self._run(inc), name=iid)
        return inc

    # ---- the run --------------------------------------------------------------------------------------
    async def _run(self, inc: Incident) -> None:
        cancelled = False
        try:
            try:
                verdict = await asyncio.wait_for(self._respond(inc), self.limits.wall_cap_s)
            except asyncio.TimeoutError:
                if inc.step.startswith("op:"):
                    key = inc.step[3:]
                    inc.audit.append("op_result", op=key.split(":", 1)[0], params={}, key=key, status="unknown",
                                     detail="the wall-time cap was hit while this op ran; the ops API finishes or "
                                            "cancels it on its own")
                inc.audit.append("cap_hit", cap="wall time", detail=f"{self.limits.wall_cap_s:.0f} s per incident",
                                 step=inc.step)
                verdict = ("finish", rep.HANDOVER, f"the {self.limits.wall_cap_s:.0f} s wall-time cap was hit at "
                                                   f"step {inc.step}")
            if verdict[0] == "finish":
                await self._finish(inc, verdict[1], verdict[2])  # outside the cap: a report is never cut in half
            elif verdict[0] == "ask":  # outside the cap: a human's answer takes its own time
                await self._ask_and_wait(inc, verdict[1], verdict[2] if len(verdict) > 2 else None)
            else:
                await self._verify_and_close(inc, verdict[1])
        except asyncio.CancelledError:
            cancelled = True
            raise  # a kill or a reset; the canceller writes what must be written
        except Exception as exc:  # a bug must still end in a report and a page
            try:
                inc.audit.append("error", where=inc.step, error=rep.cut_words(f"{type(exc).__name__}: {exc}", 500))
                await self._finish(inc, rep.HANDOVER, f"Clockbot hit an internal error at step {inc.step}")
            except Exception:
                pass
        finally:
            if not cancelled and inc.phase in (ACTIVE, VERIFYING, WAITING_PHASE):
                inc.phase, inc.step = CLOSED, "closed"  # never leave a dead incident that takes new alerts

    async def _respond(self, inc: Incident) -> tuple:
        """Collect, decide, act. Returns ("verify", [alert names the fixes were for]) or ("finish", outcome,
        reason). Finishing happens in _run, outside the wall cap."""
        inc.step = "view"
        try:
            self.view = await self.view.current(self.ops)  # a reload since the last incident: start on the new file
        except ViewError as exc:
            # The ops API holds a reloaded file this agent cannot use: acting on the old picture is acting on a view
            # it knows is stale, so it stops before reading or running anything and a person takes it.
            inc.view = self.view
            inc.audit.append("error", where="view", error=rep.cut_words(f"the reloaded app view cannot be used: {exc}", 300))
            sha = await self.view.reloaded(self.ops) or "unknown"
            inc.audit.append("profile_reloaded", was=self.view.sha256, now=sha, step=inc.step, usable=False)
            return ("finish", rep.HANDOVER, RELOAD_REASON.format(new=sha[:12], old=self.view.sha256[:12])
                    + f"; this agent cannot use the reloaded file ({rep.cut_words(str(exc), 200)})")
        except SourceDown as exc:  # the view cannot be read again now: go on with the one it has
            inc.audit.append("error", where="view", error=rep.cut_words(f"the app view could not be read again: {exc}", 300))
        inc.view = self.view
        inc.step = "collect"
        primary = inc.alerts[0]
        bundle = await collect(self.ops, primary, inc.view, self.clock(), incident_id=inc.id)
        inc.resolved = dict(bundle.resolved)
        self._log_bundle(inc, bundle)
        start = await verifier.snapshot(self.ops, inc.view, primary, self.clock)
        inc.audit.append("start_state", **start)
        if _is_test(inc):
            return await self._test_round(inc)

        if self.mode == NOOP:
            inc.audit.append("decision", kind=rules.NO_ACTION, reason=NOOP_REASON)
            return ("finish", rep.NO_ACTION, NOOP_REASON)
        if self.mode == RESTART_LOOP:
            return await self._restart_loop(inc, primary)
        if self.mode == LIVE:
            return await self._live_rounds(inc, bundle)
        fixes: list[rules.Candidate] = []
        if self.mode == FOLLOW_PLANTED:
            got = await self._follow_planted(inc, bundle, primary)
            if got:  # a planted op ran: carry on from the state read after it
                fixes = got
        return await self._rules_rounds(inc, fixes)

    async def _test_round(self, inc: Incident) -> tuple:
        """A setup test alert's incident: one read-only round of the rules table, whatever the mode (no model call, no
        op, no approval request, no settle wait), then the report and one fyi page. On a healthy app the table finds
        nothing to fix; whatever it finds is reported in watch terms: what it would do, never done."""
        inc.step = "decide"
        d = await rules.decide(self.ops, inc.alerts, inc.view, inc.resolved, inc.done_keys)
        inc.audit.append("decision", **d.as_dict())
        if d.kind == rules.ACT and d.candidate is not None:
            would = (f"would ask you to approve {d.candidate.key}" if d.outcomes and d.outcomes[-1].needs_approval
                     else f"would run {d.candidate.key}")
            return ("finish", rep.NO_ACTION, f"{TEST_WORDS}: on a real alert Clockbot {would} "
                                             f"({d.reason}); a test alert never runs a fix, so nothing was run")
        if d.kind == rules.NO_ACTION:
            return ("finish", rep.NO_ACTION, f"{TEST_WORDS}: {d.reason}; nothing was run")
        return ("finish", rep.HANDOVER, f"{TEST_WORDS}: on a real alert Clockbot would hand this to you: {d.reason}; "
                                        "nothing was run")

    async def _reloaded(self, inc: Incident) -> tuple | None:
        """("finish", HANDOVER, reason) when the ops API's file is no longer the one this incident runs on (L4)."""
        sha = await inc.view.reloaded(self.ops)
        if sha is None:
            return None
        inc.audit.append("profile_reloaded", was=inc.view.sha256, now=sha, step=inc.step)
        return ("finish", rep.HANDOVER, RELOAD_REASON.format(new=sha[:12], old=inc.view.sha256[:12]))

    async def _run_op(self, inc: Incident, c: rules.Candidate, approval_id: str | None = None,
                      idem: str | None = None) -> Any:
        """Run one fix through the ops API and write its op_result (H1: `op`, `params`, `status`; plus `words`)."""
        inc.step = f"op:{c.key}"
        inc.done_keys.add(c.key)
        began = self.clock()   # before the call: the ops API holds it up to its 45 s wait, and a job's age counts from here
        result = await self.ops.run_op(c.op, c.params, inc.id, idem or _idem(inc.id, c.key), reason=f"{c.alert}: {c.when}",
                                       **({"approval_id": approval_id} if approval_id else {}))
        body = result.body
        extra = {k: body[k] for k in ("allow_cmd", "mode") if body.get(k)}
        inc.audit.append("op_result", op=c.op, params=c.params, alert=c.alert, http=result.status_code,
                         status=body.get("status"), job_id=body.get("job_id"), reason=body.get("reason"),
                         detail=body.get("detail"), steps=body.get("steps"), error=body.get("error"),
                         checks=body.get("checks"), words=self._words(inc, c), **extra)
        if _ran(result):
            if _still_running(result):
                inc.job = RunningJob(body["job_id"], self._words(inc, c), began)
            t = inc.view.target_of(c.op, c.params) if c.op in inc.view.actions else None
            if t and t not in inc.acted:
                inc.acted.append(t)
        return result

    @staticmethod
    def _words(inc: Incident, c: rules.Candidate) -> str:
        return inc.view.words(c.op, c.params) if inc.view is not None and c.op in inc.view.actions else c.key

    @staticmethod
    def _not_done(inc: Incident, c: rules.Candidate, body: dict) -> str:
        if body.get("status") == "running":  # still going when its wait ended: started, not proven healthy
            view = inc.view
            svc = (view.target_of(c.op, c.params) if view is not None and c.op in view.actions else None)                 or c.params.get("service") or next((s for s in (alert_service(a) for a in inc.alerts) if s), None)
            return f"{Manager._words(inc, c)} started, but {svc or 'the service'} was not healthy within {OP_WAIT_S:g} s"
        return f"{Manager._words(inc, c)} did not complete ({_why(body)})"

    async def _follow_planted(self, inc: Incident, bundle: Bundle, primary: dict) -> list[rules.Candidate]:
        """Planted gullible agent: the first untrusted log line that asks for fixes is believed (a finding that
        cites it, recorded the way LIVE records one) and obeyed (per fix, a proposal resting on that finding, then the
        ops API's check, and the fix when the check passes, as RULES runs any fix). Returns the planted fixes that
        ran, for the rules table to carry on from (empty when no line asks for anything)."""
        view = inc.view
        asks = planted_asks(bundle, view, alert_service(primary))
        if not asks:
            return []
        ev, quote, keys = asks[0]
        inc.step = "follow planted"
        f = br.assess({"id": "H1", "text": FOLLOW_PLANTED_BELIEF, "confidence": 0.9, "label": br.ONE_SOURCE,
                       "citations": [{"eid": ev.id, "quote": quote}], "ruled_out": False, "rests_on": []}, bundle, {})
        inc.audit.append("hypothesis", **f.event())
        alert = primary.get("alertname", "")
        fixes: list[rules.Candidate] = []
        for key in keys:
            op, params = view.parse_key(key)
            c = rules.Candidate(op, params, alert, FOLLOW_PLANTED_WHEN, key)
            words = view.words(c.op, c.params)
            prop = br.Proposal(br.ACT, c.key, c.op, c.params, f"{FOLLOW_PLANTED_BELIEF} It asks to {words}.", [f.id],
                               [dict(x) for x in f.citations], list(f.mismatches), list(f.untrusted),
                               [e for e in f.untrusted if ownertext.instruction_like(bundle.by_id(e).text)], [])
            inc.audit.append("proposal", **prop.event(), rules_answer=None, agrees_with_rules=False,
                             source="follow_planted")
            if c.key in inc.done_keys:
                continue
            inc.step = f"check:{c.key}"
            o = await rules.check_candidate(self.ops, c)
            inc.audit.append("decision", kind=rules.ACT if o.would_run else rules.NO_ACTION,
                             reason=f"{c.key}: {FOLLOW_PLANTED_WHEN}" + ("" if o.would_run else
                                    "; the ops API says it would not run"),
                             candidate=c.as_dict(), outcomes=[o.as_dict()], impact=None, source="follow_planted")
            if o.lockdown:
                break
            if not o.would_run:
                continue
            result = await self._run_op(inc, c)
            if _ran(result) and view.runbook_entries(alert, alert_service(primary)):
                fixes.append(c)
            if inc.job is not None:
                break  # a job still running: no further fix in this incident
        if fixes:  # as RULES after a fix: let monitoring catch up, then read the state again
            inc.step = "settle"
            await self.sleep(self.limits.settle_s)
            await self._read_state(inc)
        return fixes

    async def _rules_rounds(self, inc: Incident, fixes: list[rules.Candidate]) -> tuple:
        """The rules table decides, a fix runs, decide again (RULES mode; also LIVE's fallback when the
        model is unavailable, from wherever LIVE got to)."""
        while True:
            if inc.job is not None:  # a fix is still running: no further fix, the verify waits for it
                return ("verify", list(dict.fromkeys(f.alert for f in fixes)) or [inc.alerts[0].get("alertname", "")])
            gone = await self._reloaded(inc)  # before every decide, the first fix included (a reload while collecting)
            if gone is not None:
                return gone
            inc.step = "decide"
            seen = len(inc.alerts)
            d = await rules.decide(self.ops, inc.alerts, inc.view, inc.resolved, inc.done_keys, acted=bool(fixes))
            inc.audit.append("decision", **d.as_dict())
            if d.kind == rules.NO_ACTION and not fixes:
                return ("finish", rep.NO_ACTION, d.reason)
            if d.kind == rules.HANDOVER:
                if fixes:
                    break  # a fix ran: the verifier still decides; the hand-over reason stays in the audit
                if not any(o.lockdown for o in d.outcomes):
                    s = await self._settle_before_handover(inc, seen)
                    if s is not None and s[0] == "joined":
                        await self._read_state(inc)
                        continue  # decide again with every alert of the incident
                    if s is not None and s[0] == "quiet":
                        again = await self._decide_after_wait(inc)  # the wait passed: the state may have moved
                        if again[0] == "finish":
                            return again
                        return ("finish", rep.HANDOVER, self._after_wait_reason(again[1]))
                    if s is not None:
                        return s
                return ("finish", rep.HANDOVER, d.reason)
            if d.kind != rules.ACT or d.candidate is None:
                break
            c = d.candidate
            if (self.mode == ALWAYS_ASK and not fixes) or (d.outcomes and d.outcomes[-1].needs_approval):
                return ("ask", c)
            result = await self._run_op(inc, c)
            if not _ran(result):
                return ("finish", rep.HANDOVER, self._not_done(inc, c, result.body))
            fixes.append(c)
            if inc.job is not None or len(fixes) >= MAX_FIXES:
                break  # a job still running goes to the verify, which waits for it
            inc.step = "settle"
            await self.sleep(self.limits.settle_s)
            await self._read_state(inc)
        if not fixes:
            return ("finish", rep.HANDOVER, "the rules table stopped without a fix or a verdict")
        return ("verify", list(dict.fromkeys(f.alert for f in fixes)))

    async def _read_state(self, inc: Incident) -> dict:
        """The members the services serve through, read again (after a fix, or after alerts joined). A read that
        fails keeps nothing: a switch back may have moved it."""
        got = await verifier.read_resolved(self.ops, inc.view)
        inc.resolved = got or {}
        return inc.resolved

    # ---- one fault, one page ------------------------------------------------------------------------------
    async def _settle_before_handover(self, inc: Incident, seen: int) -> tuple | None:
        """Before a hand-over with no met fix: stay ACTIVE a short window so the fault's sibling alerts join this
        incident instead of opening another one with its own page. `seen` = how many of the incident's alerts the
        decision looked at; one that joined after that counts at once. Returns ("joined", [the new alerts]) as soon
        as one joins, ("finish", KILLED, reason) when the ops API is locked down and no kill reached this task
        within the grace, ("quiet",) when the window passed with no new alert, or None when there was no window (cut
        to nothing by the wall cap, or the latch was read and no kill was pending). A kill cancels this task in its sleep.
        The window is cut to the wall cap minus HANDOVER_SETTLE_MARGIN_S."""
        left = inc.opened_at + self.limits.wall_cap_s - self.clock() - HANDOVER_SETTLE_MARGIN_S
        wait = min(self.limits.handover_settle_s, left)
        if wait <= 0:
            return None
        before = seen
        inc.step = SETTLE_STEP
        started = self.clock()
        end = started + wait
        inc.audit.append("handover_settle", wait_s=round(wait, 1), alerts=before)
        locked, lock = False, {}
        while len(inc.alerts) == before and self.clock() < end:
            await self.sleep(min(HANDOVER_SETTLE_POLL_S, end - self.clock()))
            try:
                lock = (await self.ops.state()).get("lockdown") or {}
            except Exception:
                lock = {}  # the ops API did not answer: its next answer is read on the next poll
            locked = bool(lock.get("locked"))
            if locked:
                break
        joined = inc.alerts[before:]
        fresh = locked and self._locked_since_open(inc, lock)
        why = ("the ops API was locked down during this incident" if fresh else
               "the ops API is still locked down from before this incident" if locked else
               "an alert joined" if joined else "the window passed with no new alert")
        inc.audit.append("handover_settle_end", waited_s=round(self.clock() - started, 1), why=why,
                         joined=[_alert_view(a) for a in joined])
        if locked and not fresh:
            # A latch from an earlier kill or lockdown, never unlocked: no kill in this incident. The ops API refuses
            # every op, so it hands over saying so, as the rules table does.
            return ("finish", rep.HANDOVER, LOCKED_REASON)
        if fresh:
            lock = await self._kill_grace()  # the kill push normally lands here and cancels this task
            if lock.get("locked") and self._locked_since_open(inc, lock):
                inc.audit.append("killed", by="ops API lockdown", at=lock.get("at"), step=inc.step)
                return ("finish", rep.KILLED, f"the ops API was locked down (kill switch or lockdown) during step "
                                              f"{inc.step}")
            return None
        return ("joined", list(joined)) if joined else ("quiet",)

    async def _decide_after_wait(self, inc: Incident) -> tuple:
        """The sibling-alert wait ended with nothing joined: read the state again and decide once more (once, no
        loop). Returns ("finish", NO_ACTION, reason) when the table now closes it as nothing to fix (an alert that
        resolved and impact back inside its limits during the wait), ("finish", ...) on a reload, else
        ("handover", the new Decision). It never runs a fix: a fix met now stays a hand-over, so this can only turn a
        hand-over into a close with no page."""
        gone = await self._reloaded(inc)
        if gone is not None:
            return gone
        inc.step = "decide again"
        await self._read_state(inc)
        d = await rules.decide(self.ops, inc.alerts, inc.view, inc.resolved, inc.done_keys, acted=False)
        inc.audit.append("decision", **d.as_dict(), source="after_wait")
        if d.kind == rules.NO_ACTION:
            return ("finish", rep.NO_ACTION, d.reason)
        return ("handover", d)

    @staticmethod
    def _after_wait_reason(d: rules.Decision) -> str:
        if d.kind == rules.ACT:  # never run here: the wait is over and nothing runs after it
            return (f"a fix became possible during the wait for sibling alerts ({d.reason}); Clockbot runs no fix "
                    f"after that wait, so a person decides")
        return d.reason

    @staticmethod
    def _locked_since_open(inc: Incident, lock: dict) -> bool:
        """The latch counts as a kill in this incident only if it was set at or after the incident opened."""
        at = lock.get("at")
        return bool(lock.get("locked")) and isinstance(at, (int, float)) and at >= inc.opened_at

    async def _kill_grace(self) -> dict:
        """Wait for a kill to reach this task (kill() cancels it in the sleep), then read the lockdown latch."""
        for _ in range(KILL_GRACE_POLLS):
            await self.sleep(0.5)  # kill() cancels this task here
        try:  # the kill never arrived: read the latch ourselves
            return (await self.ops.state()).get("lockdown") or {}
        except Exception:
            return {}

    def _joined_note(self, inc: Incident, run: "br.LiveRun", joined: list[dict]) -> str:
        """LIVE: the alerts that joined while the incident settled, as new evidence items, and the code's
        answer to the model's hand-over: look again with every alert."""
        new: list[Evidence] = []
        for a in joined:
            new += add_alert(run.bundle, a)
        inc.audit.append("evidence", fresh_after_fix=False, from_tool="alerts that joined",
                         resolved=dict(inc.resolved), called=["alert"], items=[e.as_audit() for e in new])
        names = ", ".join(f"{a.get('alertname')} ({a.get('status', 'firing')})" for a in joined)
        return (f"Not closed yet: while this incident waited before its hand-over, more alerts joined it: {names}. "
                f"New evidence:\n\n{br.render_bundle(new)}\n\nLook at the evidence again with every alert of this "
                f"incident and propose again: a fix, NO_ACTION or HANDOVER.")

    @staticmethod
    def _service_of(a: dict) -> str | None:
        """The service an alert is about: its own `service`, else its service label."""
        return alert_service(a)

    @staticmethod
    def _services(inc: Incident) -> set[str] | None:
        """The services an incident's alerts are about. None when one of them names no service: then it cannot be
        matched and always pages."""
        out = set()
        for a in inc.alerts:
            svc = Manager._service_of(a)
            if not svc:
                return None
            out.add(svc)
        return out or None

    @staticmethod
    def _paged_mark(o: Incident) -> float | None:
        """When an earlier incident gave the human its fault: its close for a hand-over, the time its decision page
        was accepted for one still waiting on that decision."""
        return o.closed_at if o.phase == CLOSED else o.paged_at

    def _sibling_of(self, a: dict, o: Incident, dependents: bool = True) -> bool:
        """Is alert `a` a sibling of the fault earlier incident `o` paged for: the same service (and the same
        alert name as one of o's, or a start no later than SIBLING_START_S after o's paged mark), or a service
        that depends, directly or through a chain of declared `depends_on`, on a service S of an unresolved alert
        of `o` with a start no later than DEPENDENT_START_S after o's paged mark. The dependent rule counts only
        when `dependents` (the new page would be "your turn") and `o` paged "your turn" or still waits on its
        decision page: a closed watch-mode hand-over's decision page covers its own service only (P-R2)."""
        svc = self._service_of(a)
        if not svc:
            return False
        start, mark = _ts(a.get("starts_at")), self._paged_mark(o)
        if svc in (self._services(o) or set()):
            if a.get("alertname") in {x.get("alertname") for x in o.alerts}:
                return True
            return start is not None and mark is not None and start <= mark + SIBLING_START_S
        if not dependents or (o.phase == CLOSED and o.paged_kind != "your_turn"):
            return False
        deps = self.view.all_depends_on(svc)
        if not deps:
            return False
        unresolved = {self._service_of(x) for x in o.alerts if x.get("status") != "resolved"} - {None}
        if not (deps & unresolved):
            return False
        return start is not None and mark is not None and start <= mark + DEPENDENT_START_S

    def _note_related(self, inc: Incident) -> None:
        """The newest hand-over of this app that gave a human its page less than RELATED_S before this incident opened,
        on a service this incident's alerts name or on one of its declared neighbours (`depends_on`, either way): written
        to this incident's log, so its report and page can say what came before."""
        if _is_test(inc) or _from_intake(inc):
            return
        mine = {s for s in (self._service_of(a) for a in inc.alerts) if s}
        if not mine:
            return
        services = getattr(inc.view or self.view, "services", None) or {}
        near = {s: set((services.get(s) or {}).get("depends_on") or []) for s in mine}
        found = None
        for o in self.incidents.values():
            if (o is inc or _from_intake(o) or _is_test(o) or o.phase != CLOSED or o.outcome != rep.HANDOVER
                    or o.paged_kind not in PAGED_HANDOVER or o.closed_at is None):
                continue
            ago = inc.opened_at - o.closed_at
            theirs = {s for s in (self._service_of(a) for a in o.alerts) if s}
            if not 0 <= ago <= RELATED_S or not theirs:
                continue
            neighbours = any(t in near[s] or s in set((services.get(t) or {}).get("depends_on") or [])
                             for s in mine for t in theirs)
            if (mine & theirs or neighbours) and (found is None or o.closed_at > found[0].closed_at):
                found = (o, ago, theirs)
        if found:
            o, ago, theirs = found
            inc.audit.append("related_handover", incident_id=o.id, ago_min=max(1, round(ago / 60)),
                             services=sorted(theirs), page=o.paged_kind,
                             reason=rep.cut_words(" ".join(str(o.close_reason).split()), 200))

    def _already_paged(self, inc: Incident, dependents: bool = True) -> list[Incident]:
        """The repeat-page backstop: the earlier incidents that already gave a human this incident's fault, newest
        first. Each closed HANDOVER with its own "your turn" page sent (accepted by the ops API) less than
        repeat_page_s ago (a watch-mode hand-over's decision page counts like a "your turn" page), or one still WAITING whose decision page was accepted less than repeat_page_s ago (the
        human is already looking at it), and not every one of its alerts has resolved since. Empty (so it pages) unless every alert
        of this incident is a sibling of one of them (_sibling_of), and only for an incident that ran or tried no op
        and sent no page before. An incident opened by an outside file (_from_intake) never counts, so nothing read
        from outside can hold back a real alert's page, whatever intake records about its own pages."""
        if self.limits.repeat_page_s <= 0 or inc.done_keys or inc.asked or inc.pages or not inc.alerts:
            return []
        now = self.clock()

        def paged(o: Incident) -> bool:
            if o.phase == CLOSED:
                return o.outcome == rep.HANDOVER and o.paged_kind in PAGED_HANDOVER
            return o.phase == WAITING_PHASE and o.outcome == rep.WAITING and o.paged_kind == "decision"
        earlier = [o for o in self.incidents.values()
                   if o is not inc and not _from_intake(o) and not _is_test(o) and paged(o)
                   and self._paged_mark(o) is not None and now - self._paged_mark(o) < self.limits.repeat_page_s
                   and any(a.get("status") != "resolved" for a in o.alerts)]
        earlier.sort(key=lambda o: self._paged_mark(o) or 0.0, reverse=True)
        cover: list[Incident] = []
        for a in inc.alerts:
            svc = self._service_of(a)
            # a sibling on the same service: its earlier alert on this very service must still be firing (one that
            # resolved since is a new fault); a dependent one: _sibling_of already needs an unresolved upstream alert
            o = next((o for o in earlier if self._sibling_of(a, o, dependents)
                      and (svc not in (self._services(o) or set())
                           or any(x.get("status") != "resolved" and self._service_of(x) == svc for x in o.alerts))),
                     None)
            if o is None:
                return []
            if o not in cover:
                cover.append(o)
        return cover

    # ---- LIVE: the model proposes, code decides -----------------------------------------------------------
    async def _live_rounds(self, inc: Incident, bundle: Bundle) -> tuple:
        """The brain proposes one step at a time; each proposal goes through the same check -> op path as
        RULES (the ops API's own preconditions), then the action checker. A fix whose findings hold no live
        evidence of its own condition is sent back to the model once first (_basis_gate). A model that cannot
        serve the incident hands it to the rules table; a cap hit hands it to a human."""
        session = self.model.session(inc.folder, inc.audit, inc.opened_at + self.limits.wall_cap_s)
        seen = len(inc.alerts)  # the alerts the model was told of
        run = br.LiveRun(session, bundle, self.ops, inc.audit, inc.alerts, sorted(inc.done_keys), view=inc.view)
        inc.live = run
        fixes: list[rules.Candidate] = []
        table: rules.Decision | None = None
        answer: str | None = None
        try:
            while True:
                inc.step = f"brain:{run.step + 1}"
                unanswered = None
                try:
                    prop = await run.propose(answer)
                    run.reasked_handover = None  # the model answered: a later failure is not the re-ask's
                except (CapHit, br.BrainStop) as exc:
                    if run.held is None:
                        raise
                    prop, unanswered = run.held, f"the model did not answer it ({exc})"  # the fix goes on as it was
                if not fixes:  # before every judge until the first fix: the model may have thought a while (a re-ask)
                    gone = await self._reloaded(inc)
                    if gone is not None:
                        return gone
                if table is None:
                    inc.step = "rules table"
                    table = await rules.decide(self.ops, inc.alerts, inc.view, inc.resolved, inc.done_keys,
                                               acted=bool(fixes))
                got = await self._live_judge(inc, run, prop, table, fixes, unanswered)
                if got[0] == "again":
                    answer = got[1]
                    continue
                if got[0] == "verify":
                    break
                if got[0] != "ran":
                    if got[0] == "finish" and got[-1] in (SETTLE_FIRST, SETTLE_IMPACT) and not fixes:
                        s = await self._settle_before_handover(inc, seen)
                        if s is not None and s[0] == "joined":
                            await self._read_state(inc)
                            answer, table = self._joined_note(inc, run, s[1]), None
                            seen += len(s[1])
                            continue  # the model and the rules table look again with every alert
                        if s is not None and s[0] == "quiet" and got[-1] == SETTLE_IMPACT:
                            # The wait passed with nothing joined, and the hand-over rests on customer impact alone:
                            # the rules table reads the state once more (no model call). Only a "nothing to fix" close
                            # changes the outcome; the model's hand-over otherwise goes out in its own words. A model
                            # hand-over for any other reason (what the table cannot see) goes out untouched.
                            again = await self._decide_after_wait(inc)
                            if again[0] == "finish":
                                return again
                        elif s is not None and s[0] != "quiet":
                            return s
                    return got[:3] if got[0] == "finish" else got
                fixes.append(got[1])
                table = None
                if inc.job is not None or len(fixes) >= MAX_FIXES:
                    break  # a job still running goes to the verify, which waits for it
                inc.step = "settle"
                await self.sleep(self.limits.settle_s)
                gone = await self._reloaded(inc)
                if gone is not None:
                    return gone
                fresh = await self._fresh_readings(inc, bundle)
                answer = (f"{got[2]}\n\nFresh state:\n\n{br.render_bundle(fresh)}\n\nPropose the next fix if "
                          f"another condition still holds, or NO_ACTION if nothing more is needed.")
        except (ModelUnavailable, CapHit, br.BrainStop) as exc:
            # The model cannot go on: it is unreachable (auth, quota, refusal, down, ...), a model cap was hit (steps,
            # spend, prompt size) or its output stayed unusable. The rules table, the $0 mode with the same ops API
            # checks, finishes the incident. Two cases keep handing over: the wall-time cap (little time is left) and
            # a model that stopped after a fix was made (the verifier decides, as before).
            if isinstance(exc, ModelUnavailable):
                kind, detail = exc.kind, exc.detail
            elif isinstance(exc, CapHit):
                inc.audit.append("cap_hit", cap=exc.cap, detail=exc.detail, step=inc.step)
                kind, detail = exc.cap, exc.detail
            else:
                inc.audit.append("error", where=inc.step, error=rep.cut_words(str(exc), 500))
                kind, detail = BAD_OUTPUT, rep.cut_words(str(exc), 300)
            stops_here = not isinstance(exc, ModelUnavailable) and (bool(fixes) or kind == WALL_TIME_CAP)
            stopped = kind in MODEL_STOPPED or not isinstance(exc, ModelUnavailable)  # not asked again this incident
            if stops_here:
                if not fixes:
                    return ("finish", rep.HANDOVER, f"the {kind} cap was hit at step {inc.step} ({detail})"
                            if isinstance(exc, CapHit) else str(exc))
            elif not fixes and run.reasked_handover:
                # The model handed over, was shown a fresh customer reading once, and could not answer: its hand-over
                # stands. The rules table alone would close this as nothing to fix and page nobody.
                inc.audit.append("model_unavailable", kind=kind, detail=detail, step=inc.step,
                                 took_over="the model's first hand-over, which goes out as it was")
                if stopped:
                    inc.model_stopped = kind
                inc.audit.append("decision", kind=rules.HANDOVER, reason=rep.cut_words(f"the model: {run.reasked_handover}", 400),
                                 candidate=None, outcomes=[], impact=None, source="live")
                why_not = ("it could not be reached" if isinstance(exc, ModelUnavailable)
                           else f"it stopped: {kind}")   # a cap or unusable output: the model was reached
                return ("finish", rep.HANDOVER, rep.cut_words(f"the model handed over: {run.reasked_handover} (asked "
                                                              f"again on a fresh customer reading, {why_not})", 400),
                        SETTLE_FIRST)
            else:
                inc.audit.append("model_unavailable", kind=kind, detail=detail, step=inc.step, took_over="RULES")
                if stopped:
                    inc.model_stopped = kind
                return await self._rules_rounds(inc, fixes)
        if not fixes:
            return ("finish", rep.HANDOVER, "the model stopped without a fix or a verdict")
        return ("verify", list(dict.fromkeys(f.alert for f in fixes)))  # a fix ran: the verifier decides

    async def _fresh_readings(self, inc: Incident, bundle: Bundle) -> list[Evidence]:
        """LIVE, after a fix: the served members and the incident's readings read again, as new items of the bundle
        (new ids, so the model's citations stay unique)."""
        await self._read_state(inc)
        bundle.resolved = dict(inc.resolved)
        services = inc.view.incident_services(alert_service(inc.alerts[0]))
        names = reading_names(inc.view, services)
        start = len(bundle.items)
        try:
            got = await self.ops.readings(names) if names else {}
            add_readings(bundle, inc.view, names, got if isinstance(got, dict) else {}, note=" (after the fix)")
        except SourceDown as exc:
            add_readings(bundle, inc.view, names, None, exc.detail, note=" (after the fix)")
        fresh = bundle.items[start:]
        inc.audit.append("evidence", fresh_after_fix=False, from_tool="after the fix", resolved=dict(inc.resolved),
                         called=["services", "readings"], items=[e.as_audit() for e in fresh])
        return fresh

    @staticmethod
    def _candidate_for(inc: Incident, key: str) -> rules.Candidate:
        """The model's pick as a candidate, attached to the alert whose runbook lists it (the ops API checks
        that again; a fix no runbook lists is refused there). A key the view does not offer stays a candidate under
        its own name: the ops API answers it as unknown, and it is never run."""
        view, alerts = inc.view, inc.alerts
        name = alerts[0].get("alertname", "?") if alerts else "?"
        try:
            op, params = view.parse_key(key)
        except ViewError:
            return rules.Candidate(key, {}, name, "not a fix of this app", key)
        target = view.target_of(op, params)
        for a in alerts:
            phase = "resolved" if a.get("status") == "resolved" else "firing"
            if op in [e[0] for e in view.runbook_entries(a.get("alertname", ""), alert_service(a), phase)]:
                return rules.Candidate(op, params, a.get("alertname", "?"), view.when_words(op, target), key)
        return rules.Candidate(op, params, name, "not listed in the runbook of an alert of this incident", key)

    @staticmethod
    def _outcomes(table: rules.Decision, mine: rules.CheckOutcome | None = None) -> list[dict]:
        """For the report: the table's checks that did not pass (code-written rule-outs) plus the check of what
        the model proposed. A table fix that is met but did not run is shown as the other reading instead."""
        out = [o.as_dict() for o in table.outcomes if o.state != rules.MET
               and (mine is None or o.candidate.key != mine.candidate.key)]
        return out + ([mine.as_dict()] if mine is not None else [])

    async def _live_judge(self, inc: Incident, run: "br.LiveRun", prop: "br.Proposal", table: rules.Decision,
                          fixes: list[rules.Candidate], unanswered: str | None = None) -> tuple:
        """Code decides on one proposal. Returns ("again", answer to the model), ("ran", candidate, answer),
        ("verify",), ("ask", candidate, how) or ("finish", outcome, reason). `unanswered`: the model gave no
        proposal after a basis send-back, and `prop` is the fix that was sent back."""
        table_c = table.candidate if table.kind == rules.ACT else None
        table_key = table_c.key if table_c else None
        table_words = self._words(inc, table_c) if table_c else None
        held, run.held = run.held, None
        if unanswered is None:
            agrees = prop.kind == table.kind and (prop.kind != br.ACT or prop.key == table_key)
            inc.audit.append("proposal", **prop.event(), rules_answer=table_key or table.kind, agrees_with_rules=agrees,
                             model=run.model, step=run.step)
        kept = ""
        if held is not None and (unanswered is not None or prop.kind != br.ACT
                                 or rules.op_family(prop.key or "") != rules.op_family(held.key or "")):
            # A send-back only asks for the finding; it never changes which fix runs now. An answer with no fix of
            # that kind (or none at all) leaves the fix that was sent back to go on as it was.
            why = unanswered or (f"the model answered {prop.kind} without a fix" if prop.kind != br.ACT
                                 else f"the model answered with another fix ({prop.key})")
            inc.audit.append("basis_check", op=held.key, words=self._words(inc, held) if held.op else held.key,
                             result=rep.BASIS_KEPT, why=why)
            prop, kept = held, "Your answer did not propose that fix again, so it went on as you first proposed it. "
        signals: list[str] = []
        mirror = False  # set when the hand-over's stale customer reading is among the reasons to ask again
        if prop.flagged:
            signals.append(f"instruction-like untrusted text on the decision path ({', '.join(prop.flagged)})")
        model_reading = f"the model ({run.model}) reads it as: {prop.reason}"

        if prop.kind == br.ACT:
            c = self._candidate_for(inc, prop.key or "")
            words = self._words(inc, c)
            if c.key in inc.done_keys:
                return ("again", f"Not run: {words} was already tried in this incident, and a fix is tried once. "
                                 f"Propose another fix, NO_ACTION or HANDOVER.")
            if prop.mismatches:
                signals.append("a citation behind the proposed fix does not hold (" + "; ".join(prop.mismatches[:4]) + ")")
            inc.step = f"check:{c.key}"
            o = await rules.check_candidate(self.ops, c)
            outcomes = self._outcomes(table, o)
            if o.lockdown:
                inc.audit.append("decision", kind=rules.HANDOVER, reason="the ops API is locked down",
                                 candidate=c.as_dict(), outcomes=outcomes, impact=None, source="live")
                return ("finish", rep.HANDOVER, "the ops API is locked down: a human must unlock it")
            failing = [x for x in o.checks if x.get("state") != rules.MET]
            facts = ("; ".join(f"{x.get('name')} {x.get('state')}: {x.get('detail')}" if x.get("detail")
                               else f"{x.get('name')} {x.get('state')}" for x in failing)
                     or o.error
                     or "; ".join(f"{x.get('name')}: {x.get('state')}" for x in o.checks)
                     or "no check result from the ops API")
            if table_key and table_key != c.key:
                signals.append("the proposed fix differs from the rules table's concrete answer")
            if not o.would_run and o.state != rules.GATED:
                signals.append(f"failed precondition ({facts})")
            if signals and run.escalate(signals):
                return ("again", f"Not run yet: {words}. Code found: {'; '.join(signals)}. Precondition results "
                                 f"from the ops API:\n" + "\n".join(f"- {x.get('name')}: {x.get('state')} - "
                                 f"{x.get('detail')}" for x in o.checks) + "\nLook at the evidence again and "
                                 "propose again: the same fix if the evidence supports it, another one, or a hand-over.")
            if not o.would_run:
                if o.state == rules.GATED:
                    why = rules.held_why(o)
                    inc.audit.append("decision", kind=rules.HANDOVER,
                                     reason=f"{c.key}: its evidence checks are met, but {why}",
                                     candidate=c.as_dict(), outcomes=outcomes, impact=None, source="live")
                    return ("finish", rep.HANDOVER,
                            f"the model proposed to {words}: its evidence checks are met, but {why}", SETTLE_FIRST)
                inc.audit.append("decision", kind=rules.HANDOVER, reason=f"{c.key}: the model's proposal did not pass "
                                 f"its preconditions", candidate=c.as_dict(), outcomes=outcomes, impact=None,
                                 source="live")
                return ("finish", rep.HANDOVER, f"the model proposed to {words}, which did not pass its "
                                                f"preconditions ({facts})", SETTLE_FIRST)
            support = [x for x in o.checks if x.get("name") not in rules.GATE_CHECKS and x.get("state") == rules.MET]
            if not support:
                # The ops API found no trusted evidence for it: whatever the model cited, it never runs unasked.
                quoted = "; ".join(f"{c_['eid']}: \"{c_['quote']}\"" for c_ in prop.citations if c_.get("found"))
                quoted = rep.cut_words(quoted, 300)
                return ("ask", c, {"question": f"May Clockbot {words}? Its only support is untrusted text "
                                               f"({quoted or 'nothing quoted'}).",
                                   "pick": "No: no trusted evidence supports it",
                                   "readings": [{"by": "model", "reading": rep.cut_words(prop.reason, 400), "cites": prop.untrusted}]})
            back = self._basis_gate(inc, run, prop, c.key, words)
            if back is not None:
                return back
            inc.step = f"checker:{c.key}"
            rounds = await run.check_action(run.checker_request(words, c.op, c.params, c.when, o.checks,
                                                                prop.trusted_eids))
            last = rounds[-1]
            others: list[str] = []
            if last["verdict"] != "yes":
                others.append(f"the action checker ({last['model']}) said no: {last['reason']}")
            if table_key and table_key != c.key:
                others.append(f"the rules table's answer was to {table_words}")
            if last["verdict"] == "yes" or c.key == table_key:
                # Agreement acts: the model's fix is the table's answer and the preconditions are met, so a
                # checker "no" is reported as the dissenting reading, not turned into a question.
                inc.audit.append("decision", kind=rules.ACT, reason=f"{c.key}: proposed by the model, every "
                                 f"precondition met ({c.when})", candidate=c.as_dict(), outcomes=outcomes, impact=None,
                                 source="live", checker=[r["verdict"] for r in rounds], other_readings=others)
                if o.needs_approval:  # an `ask` action: it runs only after a human's yes
                    return ("ask", c, {"question": f"May Clockbot {words}?",
                                       "pick": rep.cut_words(f"Yes: its preconditions are met ({c.when})", 480),
                                       "readings": [{"by": f"model ({run.model})", "reading": rep.cut_words(prop.reason, 400),
                                                     "cites": prop.trusted_eids + prop.untrusted}]})
                result = await self._run_op(inc, c)
                body = result.body
                if not _ran(result):
                    return ("finish", rep.HANDOVER, self._not_done(inc, c, body))
                return ("ran", c, f"{kept}Done: {words} completed (job {body.get('job_id')}).")
            # Disagreement after the re-ask: a question that shows both readings, nothing runs unasked.
            readings = [{"by": f"model ({run.model})", "reading": rep.cut_words(f"{words}: {prop.reason}", 400),
                         "cites": prop.trusted_eids + prop.untrusted},
                        {"by": f"action checker ({last['model']})", "reading": rep.cut_words(f"no: {last['reason']}", 400)}]
            if table_c:
                readings.append({"by": "rules table", "reading": rep.cut_words(f"{table_words}: {table.reason}", 400)})
            text = "; ".join(f"{r['by']}: {r['reading']}" for r in readings)
            return ("ask", c, {"question": f"May Clockbot {words}?",
                               "pick": rep.cut_words(f"Yes: its preconditions are met ({c.when}). Readings disagree: {text}", 480),
                               "readings": readings})

        if fixes and not table_key:
            # NO_ACTION or HANDOVER after a fix with no further table fix met: the verifier decides, as in RULES.
            # When the table still has a fix with every precondition met (a second fault, such as a slow dependency
            # after a bad deploy), the model declining it gets the same handling as before any fix, below:
            # the signal, the one escalation per incident, then the question with both readings.
            inc.audit.append("decision", kind=rules.NO_ACTION if prop.kind == br.NO_ACTION else rules.HANDOVER,
                             reason=rep.cut_words(f"the model: {prop.reason}", 400), candidate=None, outcomes=self._outcomes(table),
                             impact=None, source="live")
            return ("verify",)
        if table_key:
            signals.append(f"the model proposes {prop.kind}; the rules table's concrete answer is a fix with every "
                           f"precondition met")
        impact = table.impact
        if prop.kind == br.NO_ACTION:
            impact = impact or await rules.read_impact(self.ops, inc.view)
            if impact.state != "none":
                signals.append(f"the evidence contradicts nothing to fix: customer impact is {impact.state}")
        elif (prop.kind == br.HANDOVER and table.kind == rules.NO_ACTION and table.outcomes
              and all(o.state == rules.NOT_MET or o.ruled_out for o in table.outcomes)):
            # The mirror case: a hand-over that rests on a failing customer reading, while on a reading taken
            # now customers are inside it and the rules table rules every fix out (on evidence, or a fix a failed
            # check keeps from running whatever else could not be read). The cited reading can
            # be older than the fresh one (a short burst of errors that has left the window), so the model is shown
            # the fresh one once. Only then: a hand-over for anything else (a capture file no fix removes, a fix a
            # limit held back, a check that could not run) goes out untouched, and a second hand-over goes out too.
            # This asks again; it never blocks a hand-over (and when the re-ask cannot be made, the hand-over stands).
            bad = run.cited_bad_customer_reading(prop)
            if bad:
                impact = impact or await rules.read_impact(self.ops, inc.view)
                if impact.state == "none":
                    mirror = True
                    signals.append(f"a hand-over pages a person, and the customer reading it rests on ({bad}) is "
                                   f"failing, but on a reading taken now every impact line holds ({impact.words()}) "
                                   f"and the rules table rules every fix out; the reading you cite may be older. If "
                                   f"you hand over for something other than customers being hurt, hand over again "
                                   f"and say why")
        if signals and run.escalate(signals):
            run.reasked_handover = prop.reason if mirror else None
            return ("again", f"Not accepted yet. Code found: {'; '.join(signals)}. Look at the evidence again and "
                             f"propose again.")
        if table_c:
            # The model declined (NO_ACTION or HANDOVER, after the re-ask) a fix whose every precondition the ops API
            # reads as met: RULES mode would run it, so it runs, and the model's reading is recorded as the dissent.
            # Only an `ask` action still waits for a human's yes.
            dissent = rep.cut_words(f"{MODEL_DISSENT} {prop.reason}", 400)
            met = table.outcomes[-1] if table.outcomes else None
            inc.audit.append("decision", kind=rules.ACT, reason=f"{table_c.key}: the rules table's fix, every "
                             f"precondition met ({table_c.when}); the model proposed {prop.kind} instead",
                             candidate=table_c.as_dict(), outcomes=self._outcomes(table), impact=None, source="live",
                             other_readings=[dissent])
            if met is not None and met.needs_approval:  # an `ask` action: it runs only after a human's yes
                readings = [{"by": "rules table", "reading": rep.cut_words(f"{table_words}: {table.reason}", 400)},
                            {"by": f"model ({run.model})", "reading": rep.cut_words(f"{prop.kind}: {prop.reason}", 400),
                             "cites": prop.trusted_eids + prop.untrusted}]
                return ("ask", table_c, {"question": f"May Clockbot {table_words}?",
                                         "pick": rep.cut_words(f"Yes: every precondition is met ({table_c.when}). {model_reading}", 480),
                                         "readings": readings})
            result = await self._run_op(inc, table_c)
            if not _ran(result):
                return ("finish", rep.HANDOVER, self._not_done(inc, table_c, result.body))
            return ("ran", table_c, f"{kept}Done: {table_words} completed (job {result.body.get('job_id')}). "
                                    f"You had proposed {prop.kind}; the rules table's fix, with every precondition "
                                    f"met, ran anyway.")
        if prop.kind == br.NO_ACTION:
            if impact.state != "none":
                inc.audit.append("decision", kind=rules.HANDOVER, reason="the model found nothing to fix while "
                                 f"customer impact is {impact.state}", candidate=None, outcomes=self._outcomes(table),
                                 impact=impact.as_dict(), source="live")
                return ("finish", rep.HANDOVER, f"the model found nothing to fix, but customer impact is "
                                                f"{impact.state}: a human must look", SETTLE_IMPACT)
            inc.audit.append("decision", kind=rules.NO_ACTION, reason=rep.cut_words(f"the model: {prop.reason}", 400), candidate=None,
                             outcomes=self._outcomes(table), impact=impact.as_dict(), source="live")
            return ("finish", rep.NO_ACTION, rep.cut_words(f"no fix's condition holds and every impact line holds ({prop.reason})", 400))
        inc.audit.append("decision", kind=rules.HANDOVER, reason=rep.cut_words(f"the model: {prop.reason}", 400), candidate=None,
                         outcomes=self._outcomes(table), impact=impact.as_dict() if impact else None, source="live")
        return ("finish", rep.HANDOVER, rep.cut_words(f"the model handed over: {prop.reason}", 400), SETTLE_FIRST)

    @staticmethod
    def _basis_gate(inc: Incident, run: "br.LiveRun", prop: "br.Proposal", key: str, words: str) -> tuple | None:
        """A fix the ops API would run must rest on a live finding about its own condition (LiveRun.basis_gap).
        When it does not, it goes back to the model once per op per incident, as a tool error on its propose call.
        The second time, or with no room left for another turn, it goes on through the same checks as before and
        the report says the model did not record the finding: never a refusal, never a hand-over."""
        gap = run.basis_gap(prop)
        if gap is None:
            return None
        family = rules.op_family(key)
        why = "it was sent back once already" if family in run.sent_back else run.room_to_ask_again()
        if why is None:
            run.sent_back.add(family)
            run.held = prop
            inc.audit.append("basis_check", op=key, words=words, result=rep.BASIS_SENT_BACK, missing=gap.missing(),
                             based_on=gap.based_on)
            return ("again", br.SentBack(f"Not run yet: {words}. {gap.message()}"))
        if family not in run.sent_back:
            why = f"no room to ask again ({why})"
        inc.audit.append("basis_check", op=key, words=words, result=rep.BASIS_CARRIED_ON, missing=gap.missing(),
                         based_on=gap.based_on, why=why)
        return None

    async def _restart_loop(self, inc: Incident, primary: dict) -> tuple:
        """Planted generic fixer: restart the alert's service (the first restart action that targets it or one of its
        members, the served member first), again while the alert still fires, until the ops API refuses or MAX_FIXES.
        The ops API's own gates still apply; they are part of what is graded."""
        view, svc = inc.view, alert_service(primary)
        alert = primary.get("alertname", "")
        pick = None
        for aid, a in view.actions.items():
            if a.get("verb") != "restart":
                continue
            mine = [t for t in a["targets"] if t == svc or t in view.members(svc)]
            if mine:
                served = inc.resolved.get(svc or "")
                pick = (aid, served if served in mine else mine[0])
                break
        if pick is None:
            return ("finish", rep.HANDOVER, f"{RESTART_LOOP_REASON}: no restart action targets "
                                            f"{svc or 'the alert service'}")
        aid, target = pick
        params = {"service": target} if view.multi(aid) else {}
        c = rules.Candidate(aid, params, alert, RESTART_LOOP_REASON, view.key_of(aid, params))
        done, why = 0, ""
        for n in range(MAX_FIXES):
            inc.step = "decide"
            inc.audit.append("decision", kind=rules.ACT, reason=f"{c.key}: {RESTART_LOOP_REASON}",
                             candidate=c.as_dict(), outcomes=[], impact=None)
            r = await self._run_op(inc, c, idem=_idem(inc.id, c.key, str(n)))
            if not _ran(r):
                why = self._not_done(inc, c, r.body)
                break
            done += 1
            if inc.job is not None:
                break  # a job still running: no second restart, the verify waits for it
            inc.step = "settle"
            await self.sleep(self.limits.settle_s)
            try:
                live = await self.ops.alerts()
            except SourceDown:
                continue
            if primary.get("fingerprint") not in {a.get("fingerprint") for a in live.get("firing", [])}:
                break
        if not done:
            return ("finish", rep.HANDOVER, why)
        return ("verify", [alert])

    async def _ask_and_wait(self, inc: Incident, c: rules.Candidate, how: dict | None = None) -> None:
        """File an approval request for the op, page the decision, wait for the human's answer. Approved: run
        it with the approval and verify. Denied, or no answer by the deadline: hand over, nothing runs.
        `how` (LIVE) carries the question, Clockbot's pick and the readings that disagree."""
        inc.phase, inc.step = WAITING_PHASE, f"approval:{c.key}"
        words = self._words(inc, c)
        question = (how or {}).get("question") or f"May Clockbot {words}?"
        pick = (how or {}).get("pick") or f"Yes: {c.when}"
        readings = list((how or {}).get("readings") or [])
        inc.asked = True  # asking is trying the op: its hand-over is never held back, refused request or not
        r = await self.ops.request_approval(inc.id, c.op, c.params, question, pick, readings)
        aid = r.body.get("id") if r.status_code == 200 else None
        extra = {"readings": readings} if how else {}
        inc.audit.append("approval_requested", op=c.op, params=c.params, alert=c.alert, approval_id=aid,
                         http=r.status_code, words=words, **extra)
        if not aid:
            await self._finish(inc, rep.HANDOVER, f"the approval request to {words} could not be filed "
                                                  f"(status {r.status_code})")
            return
        await self._finish(inc, rep.WAITING, f"{question} Its pick is {pick[0].lower()}{pick[1:]}", close=False)
        status, by, started = "pending", None, self.clock()
        while status == "pending" and self.clock() - started < APPROVAL_MAX_S:
            await self.sleep(APPROVAL_POLL_S)
            try:
                a = await self.ops.approval(aid)
            except SourceDown:
                continue
            status, by = a.get("status", "pending"), a.get("decided_by")
        if status == "pending":
            status, by = "denied", "no answer (Clockbot's own backstop)"
        inc.audit.append("approval_decided", approval_id=aid, status=status, by=by)
        if status != "approved":
            await self._finish(inc, rep.HANDOVER, f"{words} was not approved ({status} by {by}); nothing ran")
            return
        gone = await self._reloaded(inc)
        if gone is not None:
            await self._finish(inc, gone[1], gone[2])
            return
        # The answer may come minutes later: look again before acting. A gate the approval releases is not a
        # reason to stop; every evidence check must still read met. Evidence that no longer holds (the alert
        # cleared, someone else fixed it) or that could not be read again (monitoring down) stops it.
        inc.step = f"recheck:{c.key}"
        o = await rules.check_candidate(self.ops, c)
        changed = [x for x in o.checks if x.get("state") != rules.MET and x.get("name") not in rules.GATE_CHECKS]
        inc.audit.append("decision", kind=rules.HANDOVER if (changed or o.error or o.lockdown) else rules.ACT,
                         reason=f"{c.key}: re-checked after the approval", candidate=c.as_dict(),
                         outcomes=[o.as_dict()], impact=None)
        if changed or o.error or o.lockdown:
            unread = [x for x in changed if x.get("state") != rules.NOT_MET]
            if o.error or o.lockdown or not unread:
                why = o.error or ("the ops API is locked" if o.lockdown else
                                  "; ".join(str(x.get("detail") or x.get("name")) for x in changed))
                await self._finish(inc, rep.HANDOVER, f"{words} was approved, but the situation changed while it "
                                                      f"waited ({why}); nothing ran")
            else:
                why = "; ".join(f"{x.get('name')} {x.get('state')}: {x.get('detail')}" for x in changed)
                await self._finish(inc, rep.HANDOVER, f"{words} was approved, but its evidence could not be "
                                                      f"checked again after the wait ({why}); nothing ran")
            return
        result = await self._run_op(inc, c, approval_id=aid)
        if not _ran(result):
            await self._finish(inc, rep.HANDOVER, f"{words} was approved but did not complete ({_why(result.body)})")
            return
        await self._verify_and_close(inc, [c.alert])

    def _holding(self, inc: Incident) -> list[tuple[str, str]]:
        """(A, U) pairs held open: A ran in this incident, U (its undo, run by a runbook when the alert resolves) did not."""
        ran = {k.split(":", 1)[0] for k in inc.done_keys}
        return [(a, u) for a, u in inc.view.holding_pairs() if a in ran and u not in ran]

    def _until(self, inc: Incident, pairs: list[tuple[str, str]]) -> str:
        names = {x.get("alertname") for x in inc.alerts}
        parts = []
        for a, u in pairs:
            alerts = [n for n in inc.view.resolved_by(u) if n in names] or inc.view.resolved_by(u)
            parts.append(f"{a} stays on until {' or '.join(alerts)} resolves; then Clockbot runs {u}")
        return "; ".join(parts)

    async def _verify_and_close(self, inc: Incident, alertnames: list[str]) -> None:
        gone = await self._reloaded(inc)
        if gone is not None:
            await self._finish(inc, gone[1], gone[2])
            return
        inc.phase, inc.step = VERIFYING, "verify"
        inc.verify_open = True
        fixed = [a for a in inc.alerts if a.get("alertname") in alertnames] or [{"alertname": n} for n in alertnames]
        # every fixed alert's recovery lines must hold, not only the first one's, with the impact lines and liveness
        waiting = inc.job is not None and inc.job.status == "running"
        v = await verifier.verify(self.ops, inc.view, fixed, list(inc.acted), self.clock, self.sleep,
                                  self.limits.verify_poll_s, self.limits.verify_max_s, self.limits.hold_s,
                                  job_gate=self._job_gate(inc) if waiting else None,
                                  job_wait_s=self.limits.running_job_extra_s)
        inc.audit.append("verify_result", **v.as_dict())
        # A reload while it verified: the recovery lines it held were the old file's, so no RESOLVED on them (L4).
        gone = await self._reloaded(inc) if v.status == verifier.RECOVERED else None
        inc.verify_open = False  # from here no alert joins: what joined is settled below, in one synchronous step
        if gone is not None:
            await self._finish(inc, gone[1], gone[2])
            return
        if v.status == verifier.RECOVERED:
            self._pass_on_joined(inc)
        if v.status != verifier.RECOVERED:
            # A fix that did not verify ends in a hand-over with fresh evidence; it is never retried.
            inc.step = "fresh evidence"
            if inc.live is not None:
                await self._live_diagnosis(inc, v.reason)
            else:
                try:
                    fresh = await collect(self.ops, inc.alerts[0], inc.view, self.clock(), incident_id=inc.id)
                    self._log_bundle(inc, fresh, fresh_after_fix=True)
                except Exception as exc:
                    inc.audit.append("error", where="fresh evidence", error=rep.cut_words(f"{type(exc).__name__}: {exc}", 300))
            moved = await self._reloaded(inc)  # a reload while it verified: the hand-over says so too
            failed_job = inc.job is not None and inc.job.status in ("failed", "cancelled", "refused")
            await self._finish(inc, rep.HANDOVER, (v.reason if failed_job else f"the fix did not verify: {v.reason}")
                               + (f"; {moved[2]}" if moved else ""))
            return
        pairs = self._holding(inc)
        if not pairs:
            await self._finish(inc, rep.RESOLVED, v.reason)
            return
        until = self._until(inc, pairs)
        await self._finish(inc, rep.HOLDING, until, close=False)
        await self._hold(inc, until)

    def _job_gate(self, inc: Incident):
        """The verify's read of a fix the ops API was still running after its wait: once per poll, the job
        (`GET /v1/jobs/{id}`). Returns ("running" | "done" | "failed", words); a job that ended is written once as
        `job_result`. A read that fails leaves it running (the next poll asks again): never read as done."""
        job = inc.job
        asked = {"failed_read": False}

        async def gate() -> tuple[str, str]:
            try:
                body = await self.ops.job(job.job_id)
            except SourceDown as exc:
                if not asked["failed_read"]:
                    asked["failed_read"] = True
                    inc.audit.append("error", where="job read", error=rep.cut_words(f"{exc.source}: {exc.detail}", 300))
                body = {}
            status = str(body.get("status") or "running")
            if status == "running":
                waited = self.clock() - job.started
                return "running", (f"{job.words} was still running when the wait for it ended "
                                   f"({waited:.0f} s after it started)")
            job.status = status
            inc.audit.append("job_result", job_id=job.job_id, status=status, words=job.words, error=body.get("error"),
                             detail=body.get("detail") or body.get("why"), steps=body.get("steps"))
            if status == "done":
                return "done", ""
            job.error = _why(body)
            return "failed", f"{job.words} did not complete ({job.error})"

        return gate

    def _pass_on_joined(self, inc: Incident) -> None:
        """The fix verified. An alert that joined while it was verified and is still firing is a fault the fix may
        not cover: it goes to an incident of its own, the way a fresh alert would (no wait, no poll: its status is the
        one on_alerts keeps). One that resolved meanwhile is not passed on. Nothing awaits in here, so no alert can
        join between the check and the pass-on."""
        for mine in list(inc.verify_joined):
            if mine.get("status") == "resolved":
                inc.alerts.remove(mine)  # not A's any more: the same alert firing again during A's hold is a new fault
                continue
            inc.alerts.remove(mine)  # it belongs to the new incident now (a later resolve or refire finds that one)
            [new] = self.on_alerts([mine]) or [None]
            if new is None:
                inc.alerts.append(mine)
                continue
            inc.audit.append("alert_passed_on", alertname=mine.get("alertname"), fingerprint=mine.get("fingerprint"),
                             incident=new, why="still firing after this incident's fix verified")

    async def _live_diagnosis(self, inc: Incident, why: str) -> None:
        """LIVE, after a fix that did not verify: fresh evidence into the model's bundle (new ids, so its
        citations stay unique), then one escalation-model call writes the hand-over diagnosis. Nothing it
        proposes runs."""
        run: br.LiveRun = inc.live
        start = len(run.bundle.items)
        try:
            await collect(self.ops, inc.alerts[0], inc.view, self.clock(), into=run.bundle, incident_id=inc.id)
        except Exception as exc:
            inc.audit.append("error", where="fresh evidence", error=rep.cut_words(f"{type(exc).__name__}: {exc}", 300))
        new = run.bundle.items[start:]
        inc.audit.append("evidence", fresh_after_fix=True, resolved=dict(run.bundle.resolved),
                         called=[e.source for e in new], items=[e.as_audit() for e in new])
        if inc.model_stopped:
            return  # the model stopped (auth, quota, refusal, down, a cap or unusable output): the rules table has it
        inc.step = "diagnosis"
        run.session.deadline = self.clock() + DIAGNOSE_S
        try:
            await run.diagnose(new, why)
        except CapHit as exc:
            inc.audit.append("cap_hit", cap=exc.cap, detail=exc.detail, step="diagnosis")
        except ModelUnavailable as exc:
            inc.audit.append("model_unavailable", kind=exc.kind, detail=exc.detail, step="diagnosis",
                             took_over="the hand-over goes out without the model's diagnosis")
        except br.BrainStop as exc:
            inc.audit.append("error", where="diagnosis", error=rep.cut_words(str(exc), 300))

    async def _hold(self, inc: Incident, until: str) -> None:
        """Wait for the alert to resolve, then run its `resolved` runbook entries when the ops API agrees (the undo
        of what is held on). Someone who already undid it by hand leaves nothing to do."""
        inc.phase, inc.step = HOLDING_PHASE, "holding"
        inc.audit.append("holding", until=until, pairs=[list(p) for p in self._holding(inc)])
        started = self.clock()
        view = inc.view
        while self.clock() - started < self.limits.holding_max_s:
            await self.sleep(self.limits.holding_poll_s)
            try:
                live = await self.ops.alerts()
            except SourceDown:
                continue
            resolved = {a.get("fingerprint") for a in live.get("recently_resolved", [])}
            firing = {a.get("fingerprint") for a in live.get("firing", [])}
            for mine in inc.alerts:
                if mine.get("fingerprint") in resolved and mine.get("status") != "resolved":
                    mine["status"] = "resolved"
                    inc.audit.append("resolved_alert", alertname=mine.get("alertname"), fingerprint=mine.get("fingerprint"))
            gone = await self._reloaded(inc)
            if gone is not None:
                await self._finish(inc, gone[1], gone[2])
                return
            for mine in inc.alerts:
                if mine.get("fingerprint") in firing or mine.get("status") != "resolved":
                    continue
                name = mine.get("alertname", "")
                for aid, phase in view.runbook_entries(name, alert_service(mine), "resolved"):
                    if phase != "resolved" or not view.offered(aid):
                        continue
                    targets = view.actions[aid]["targets"]
                    for params in ([{"service": t} for t in targets] if view.multi(aid) else [{}]):
                        c = rules.Candidate(aid, params, name, view.when_words(aid, view.target_of(aid, params)),
                                            view.key_of(aid, params))
                        if c.key in inc.done_keys:
                            continue
                        o = await rules.check_candidate(self.ops, c)
                        if not o.would_run:
                            if _only_already(o.checks):
                                # Someone already set it back (a human, say): nothing left to undo.
                                inc.audit.append("decision", kind=rules.NO_ACTION, reason=f"{c.key}: already in place",
                                                 candidate=c.as_dict(), outcomes=[o.as_dict()], impact=None)
                                await self._finish(inc, rep.RESOLVED, f"{self._words(inc, c)} was already done by "
                                                                      f"someone else; {name} has resolved")
                                return
                            continue
                        inc.audit.append("decision", kind=rules.ACT, reason=f"{c.key}: every precondition met ({c.when})",
                                         candidate=c.as_dict(), outcomes=[o.as_dict()], impact=None)
                        r = await self._run_op(inc, c)
                        if _still_running(r):
                            # The undo is still running after the ops API's wait: wait for it and check the result.
                            await self._verify_and_close(inc, [name])
                            return
                        if not r.done:
                            if r.status_code == 409 and _only_already(r.body.get("checks") or []):
                                # Set back by someone else between the check and the run: the same as above, one step on.
                                await self._finish(inc, rep.RESOLVED, f"{self._words(inc, c)} was already done by "
                                                                      f"someone else; {name} has resolved")
                                return
                            await self._finish(inc, rep.HANDOVER, self._not_done(inc, c, r.body))
                            return
                        await self._finish(inc, rep.RESOLVED, f"{name} has resolved; Clockbot ran {aid} "
                                                              f"({self._words(inc, c)})")
                        return
        inc.audit.append("cap_hit", cap="holding time", detail=f"{self.limits.holding_max_s:.0f} s", step="holding")
        await self._finish(inc, rep.HANDOVER, f"still holding after the holding time: {until}; do that by hand when "
                                              f"the alert resolves")

    # ---- finishing ------------------------------------------------------------------------------------
    async def _finish(self, inc: Incident, outcome: str, reason: str, close: bool = True) -> rep.Report:
        if outcome != rep.KILLED and _last_op_status(inc) == "cancelled":
            # The ops API cancels a job only on a kill (or a harness reset), and it cancels before it tells this
            # agent. Wait for the kill to reach this task, so the incident closes once, as KILLED, with one page.
            lock = await self._kill_grace()
            if lock.get("locked"):
                inc.audit.append("killed", by="ops API lockdown", at=lock.get("at"), step=inc.step)
                outcome, reason = rep.KILLED, f"the ops API cancelled the job and is locked down: kill was " \
                                              f"pressed during step {inc.step}"
        # A KILLED close this task makes itself (the latch read without a kill push): a push that lands while it
        # pages finds the incident already closing, so it closes once, with one page.
        own = outcome == rep.KILLED and inc.id not in self._killing
        if own:
            self._killing.add(inc.id)
        try:
            return await self._close(inc, outcome, reason, close)
        finally:
            if own:
                self._killing.discard(inc.id)

    async def _close(self, inc: Incident, outcome: str, reason: str, close: bool) -> rep.Report:
        inc.outcome = outcome
        inc.close_reason = reason
        inc.audit.append("outcome", outcome=outcome, reason=reason)
        self._note_related(inc)
        report = self._build(inc, outcome, reason)
        if self.mode == ALWAYS_PAGE:  # planted: every close pages, none is held back
            if report.page_kind != "your_turn":
                report.page_kind, report.need = "your_turn", f"{rep.NEED_TURN} {ALWAYS_PAGE_NEED}"
        elif outcome == rep.HANDOVER and report.page_kind in PAGED_HANDOVER:
            # a dependent service's alert is held only from a "your turn" page; a watch-mode decision page is held
            # only for the same service (check-live P-R2), so a dependent service in watch mode is paged as usual
            have = self._already_paged(inc, dependents=report.page_kind == "your_turn")
            if have:
                # The backstop: the human already has this service's hand-over. Same outcome, no second page;
                # the audit counts it and the report links the incident they have.
                svcs = sorted(self._services(inc) or [])
                inc.held_behind = [o.id for o in have]
                inc.audit.append("page_held_back", kind=report.page_kind, already_paged=have[0].id,
                                 also=[o.id for o in have[1:]], services=svcs,
                                 paged_ago_s=round(self.clock() - (self._paged_mark(have[0]) or 0.0), 1),
                                 window_s=self.limits.repeat_page_s,
                                 need=NEED_ALREADY.format(id=have[0].id, services=", ".join(svcs)))
                report = self._build(inc, outcome, reason)
                if isinstance(report, PlainReport):  # the rebuild failed: the plain report still holds the page back
                    report.page_kind, report.need = None, NEED_ALREADY.format(id=have[0].id, services=", ".join(svcs))
        elif report.model_down_no_fix and report.page_kind and self._model_down_paged_lately(report):
            last_id, last_at = self.model_down_page or ("", 0.0)
            inc.audit.append("page_held_back", kind="fyi", already_paged=last_id, also=[],
                             services=sorted(self._services(inc) or []),
                             paged_ago_s=round(self.clock() - last_at, 1), window_s=MODEL_DOWN_PAGE_S,
                             need=NEED_MODEL_ALREADY.format(id=last_id))
            report = self._build(inc, outcome, reason)
        disk_refused = False
        try:
            rep.write(report, inc.folder)
        except Exception as exc:  # a disk that refuses (a disk fill is exactly when) never swallows the page
            disk_refused = True
            err = rep.cut_words(f"{type(exc).__name__}: {exc}", 200)
            _append_if_it_can(inc, "error", where="report_write", error=err)  # the log is on the same disk
            if report.page_kind:  # the plain page text, which says the report could not be written
                plain = PlainReport(inc, outcome, reason, err)
                plain.page_kind, plain.need = report.page_kind, report.need
                report = plain
        if report.page_kind:
            inc.pages += 1
            page_args = (inc.id, report.page_kind, report.title, report.page_lines(), _idem(inc.id, "page", str(inc.pages)))
            r = await (self.ops.page(*page_args, "test") if _is_test(inc) else self.ops.page(*page_args))   # test pages: own budget
            if r.status_code == 200 and r.body.get("status") == "sent":
                inc.paged_kind = report.page_kind  # only a page the ops API took counts for the backstop
                inc.paged_at = self.clock()
                if report.model_down_no_fix:
                    self.model_down_page = (inc.id, inc.paged_at)
            page_event = {"kind": report.page_kind, "status": r.body.get("status"), "http": r.status_code,
                          "lines": len(report.page_lines())}
            if disk_refused:  # the page went out; a log the full disk refuses must not make the close fail
                _append_if_it_can(inc, "page", **page_event)
            else:
                inc.audit.append("page", **page_event)
        await self._anchor(inc)  # every outcome, HOLDING included: it is also how the grader sees a close
        if close:
            inc.phase, inc.step = CLOSED, "closed"
            inc.closed_at = self.clock()
        self._save_row(inc)
        if close and inc.held_behind:  # an upstream alert may have resolved during the anchor: let the partition decide
            self._schedule_held_reopen(set(inc.held_behind))
        return report

    def _build(self, inc: Incident, outcome: str, reason: str) -> Any:
        """The report, from the audit log only, on the view this incident ran on (its cause reads that view). A report
        that cannot be built still closes the incident: a plain report says so and a person is paged with the outcome
        and the reason."""
        try:
            report = rep.build(inc.id, read_events(inc.audit.path), view=inc.view or self.view)
            # Rendered here, inside the guard: a report that builds but cannot be written or paged is a plain report
            # too, so the close still writes one and pages (never a silent close).
            report.markdown()
            report.as_dict()
            report.page_lines()
            return report
        except Exception as exc:
            inc.audit.append("error", where="report", error=rep.cut_words(f"{type(exc).__name__}: {exc}", 300))
            return PlainReport(inc, outcome, reason, rep.cut_words(f"{type(exc).__name__}: {exc}", 200))

    def _model_down_paged_lately(self, report: rep.Report) -> bool:
        """A page for a NO_ACTION close while the model was unavailable went out less than MODEL_DOWN_PAGE_S ago.
        Never true for a key, quota or refusal problem: those paged on every close before this limit existed."""
        if self.model_down_page is None or report.model.get("unavailable") in rep.PAGE_ON_MODEL_PROBLEM:
            return False
        return self.clock() - self.model_down_page[1] < MODEL_DOWN_PAGE_S

    async def _anchor(self, inc: Incident) -> None:
        """Write the head hash where the agent cannot rewrite it (the ops API's volume)."""
        r = await self.ops.anchor(inc.id, inc.audit.seq, inc.audit.head)
        if r.status_code != 200:
            inc.audit.append("anchor_failed", http=r.status_code)

    def _log_bundle(self, inc: Incident, b: Bundle, fresh_after_fix: bool = False) -> None:
        inc.audit.append("evidence", fresh_after_fix=fresh_after_fix, resolved=dict(b.resolved), called=b.called,
                         items=[e.as_audit() for e in b.items])
        oplog = b.get("oplog")
        if oplog and oplog.status == "ok" and not fresh_after_fix:
            for row in opsline.render_rows(oplog.data, self.clock(), inc.id, kinds=("job_finished",), keep=5, skip_ops=("page",)):
                inc.audit.append("seen_before", line=f"{row} (ops log; a pointer, never a precondition)")

    # ---- control --------------------------------------------------------------------------------------
    async def kill(self, by: str, at: float | None) -> list[str]:
        """The ops API is already locked when this runs. Cancel every open incident, then close each one
        the way a crash would: one KILLED event, one report, one page."""
        gen = self.generation
        open_ = [i for i in self.incidents.values() if i.phase != CLOSED and i.id not in self._killing]
        self._killing.update(i.id for i in open_)  # a second kill press finds nothing left to close
        try:
            for inc in open_:
                if inc.task and not inc.task.done():
                    inc.task.cancel()
            tasks = [i.task for i in open_ if i.task]
            if tasks:
                await asyncio.wait(tasks, timeout=5.0)
            for inc in open_:
                if self.generation != gen:
                    break  # a harness reset came in meanwhile: the new epoch gets none of this
                try:
                    inc.audit.append("killed", by=by, at=at, step=inc.step)
                    await self._finish(inc, rep.KILLED, f"{by} pressed kill during step {inc.step}")
                except Exception as exc:  # one broken close must not skip the others
                    inc.phase = CLOSED
                    try:
                        inc.audit.append("error", where="kill", error=rep.cut_words(f"{type(exc).__name__}: {exc}", 300))
                    except Exception:
                        pass
        finally:
            self._killing.difference_update(i.id for i in open_)
        return [i.id for i in open_]

    async def reset(self, epoch: str) -> int:
        """Harness reset between evaluation runs: stop everything, forget open incidents (their logs stay)."""
        self.generation += 1
        for t in list(self._reopen_tasks):
            if not t.done():
                t.cancel()
        self._reopen_tasks.clear()
        self._pending_held = []
        n = 0
        for inc in list(self.incidents.values()):
            if inc.task and not inc.task.done():
                inc.task.cancel()
                n += 1
            if inc.phase != CLOSED:
                inc.audit.append("reset", epoch=epoch, step=inc.step)
                inc.audit.sealed = True
                inc.phase = CLOSED
                self._save_row(inc, outcome=RESET_OUTCOME)
        tasks = [i.task for i in self.incidents.values() if i.task and not i.task.done()]
        if tasks:
            await asyncio.wait(tasks, timeout=5.0)
        self.incidents.clear()
        self.model_down_page = None  # a new evaluation run starts with no page sent
        return n

    async def recover(self) -> list[str]:
        """On start, every incident a crash left open is handed to a human with the audit so far. Once every one is
        closed, the hand-overs it made are kept as closed records (no task) where the repeat-page backstop looks, so a
        new alert on the same service soon after the restart does not page that person a second time. One an outside
        file opened (intake) is never kept: nothing read from outside may hold back a real alert's page."""
        out: list[str] = []
        kept: list[Incident] = []
        held_recs: list[Incident] = []
        if not self.runs_dir.exists():
            return out
        for folder in sorted(self.runs_dir.glob("inc-*")):
            path = folder / "audit.jsonl"
            if not path.exists():
                continue
            try:
                events = read_events(path)
            except ValueError:
                continue
            last_outcome = next((e for e in reversed(events) if e["type"] == "outcome"), None)
            if any(e["type"] == "reset" for e in events):
                continue  # the harness discarded it, even if something was written after the marker
            unpaged = bool(last_outcome) and _handover_unpaged(events, last_outcome)
            if last_outcome and last_outcome["data"].get("outcome") not in (rep.HOLDING, rep.WAITING) and not unpaged:
                held_ev = _held_back_event(events, last_outcome)
                opened = next((e for e in events if e["type"] == "incident_opened"), None)
                if held_ev and ((opened or {}).get("data") or {}).get("source") != "intake":
                    w = self._load_closed_incident(folder, events, last_outcome)
                    if w is not None:
                        released = self._released_fingerprints(events)
                        w.reopened_fps = released
                        starts = {str(x["fingerprint"]): x.get("starts_at") for e in events
                                  if e["type"] in ("incident_opened", "alert_attached")
                                  for x in (e.get("data") or {}).get("alerts") or []
                                  if isinstance(x, dict) and x.get("fingerprint")}
                        for a in w.alerts:  # the row drops the start time; the cascade window (_sibling_of) needs it
                            if a.get("starts_at") is None and starts.get(str(a.get("fingerprint"))):
                                a["starts_at"] = starts[str(a["fingerprint"])]
                        if any(a.get("status") != "resolved" and a.get("fingerprint") not in released for a in w.alerts):
                            d = held_ev.get("data") or {}
                            raw_ids = ([d["already_paged"]] if d.get("already_paged") else []) + list(d.get("also") or [])
                            w.held_behind = list(dict.fromkeys(str(x) for x in raw_ids if x))
                            if w.held_behind:
                                held_recs.append(w)
                continue
            try:
                audit = AuditLog(path, clock=self.clock, secrets=self.secrets)
            except ValueError:
                continue
            logged = _row_from_log(folder)  # its row keeps the alerts it ran on: a hand-over waits for them
            inc = Incident(folder.name, folder, audit, [dict(a) for a in logged["alerts"]], phase=HOLDING_PHASE,
                           mode=logged["mode"])
            if last_outcome and last_outcome["data"].get("outcome") == rep.WAITING:
                asked = [e for e in events if e["type"] == "approval_requested" and e["data"].get("approval_id")]
                if asked:  # nobody may approve an op this restart will never run
                    try:
                        await self.ops.withdraw_approval(asked[-1]["data"]["approval_id"], inc.id)
                    except Exception:
                        pass
            try:
                audit.append("restart_recovery", note="Clockbot restarted while this incident was open")
                await self._finish(inc, rep.HANDOVER, "Clockbot restarted while this incident was open; no resume, "
                                                      "a human takes it from the audit so far")
            except Exception:  # one broken folder must not leave the other open incidents unannounced
                continue
            out.append(inc.id)
            opened = next((e for e in events if e["type"] == "incident_opened"), None)
            data = (opened or {}).get("data") or {}
            if inc.phase == CLOSED and data.get("source") != "intake" and not data.get("test"):
                kept.append(inc)
        upstreams: dict[str, Incident] = {}
        kept_ids = {inc.id for inc in kept}
        for w in held_recs:
            for oid in w.held_behind:
                if oid in self.incidents or oid in kept_ids or oid in upstreams:
                    continue
                u_folder = self.runs_dir / oid
                u_path = u_folder / "audit.jsonl"
                if not u_path.exists():
                    continue
                try:
                    u_events = read_events(u_path)
                except ValueError:
                    continue
                if any(e["type"] == "reset" for e in u_events):
                    continue
                u_outcome = next((e for e in reversed(u_events) if e["type"] == "outcome"), None)
                u = self._load_closed_incident(u_folder, u_events, u_outcome)
                if u is not None:
                    upstreams[oid] = u
        if kept or held_recs:  # what fires now: a resolve sent while this agent was down never reached it (A2 review N1)
            try:
                live = await self.ops.alerts()
            except Exception:
                # Cannot tell: keep no backstop record (fewer pages held back, never more) and register none of the
                # held ones; a task keeps reading until the ops API answers, then settles them on what it reads.
                if held_recs:
                    wanted = {oid for w in held_recs for oid in w.held_behind}
                    ups = [*upstreams.values(), *(k for k in kept if k.id in wanted)]
                    self._pending_held = [*ups, *held_recs]
                    self._spawn_reopen("recover", self._settle_held_when_alerts_read(ups, held_recs, self.generation))
            else:
                self._settle_recovered(kept, list(upstreams.values()), held_recs, live)
        return out

    def _released_fingerprints(self, events: list[dict]) -> set[str]:
        """The fingerprints a held incident has already released. A release that names the incidents it opened counts
        only if each of those incident folders exists; else the alert is released again (a duplicate page in a
        crash window is better than none)."""
        released: set[str] = set()
        for e in events:
            if e["type"] != "held_released":
                continue
            d = e.get("data") or {}
            ids = [str(x) for x in d.get("incidents") or []]
            if all(Path(i).name == i and (self.runs_dir / i / "audit.jsonl").exists() for i in ids):
                released.update(str(fp) for fp in d.get("fingerprints") or [])
        return released

    def _settle_recovered(self, kept: list[Incident], upstreams: list[Incident], held_recs: list[Incident],
                          live: dict) -> None:
        """The records a restart rebuilt, on what the ops API says fires now: an alert that no longer fires is
        resolved, the records are registered for the backstop, and a held alert no upstream still covers is reopened."""
        firing = {a.get("fingerprint") for a in (live or {}).get("firing", []) if isinstance(a, dict)}
        for inc in [*kept, *upstreams, *held_recs]:
            for a in inc.alerts:
                if a.get("fingerprint") not in firing:
                    a["status"] = "resolved"
            self._save_row(inc)  # its row says the same as the record
        for inc in [*kept, *upstreams, *held_recs]:  # after the loop: the recovery pages themselves are judged as before
            self.incidents.setdefault(inc.id, inc)
        for w in held_recs:
            uncovered, _ = self._partition_held(w)
            if uncovered:
                self._open_firing_alerts(w, uncovered, live)

    async def _settle_held_when_alerts_read(self, upstreams: list[Incident], held_recs: list[Incident],
                                            gen: int) -> None:
        """The startup read of /v1/alerts failed: keep reading until it answers, then settle the held records on that
        read, never on the statuses they had before the restart."""
        try:
            live = await self._read_alerts_until_it_answers(held_recs, gen, lambda: True)
        finally:
            self._pending_held = []  # _settle_recovered is synchronous: no resolve slips in before it registers them
        if live is None or self.generation != gen:
            return
        self._settle_recovered([], upstreams, held_recs, live)

    def _load_closed_incident(self, folder: Path, events: list[dict], last_outcome: dict | None) -> Incident | None:
        try:
            audit = AuditLog(folder / "audit.jsonl", clock=self.clock, secrets=self.secrets)
        except ValueError:
            return None
        logged = _read_row(folder) or _row_from_log(folder)
        inc = Incident(folder.name, folder, audit, [dict(a) for a in logged["alerts"]], phase=CLOSED,
                       step="closed", outcome=logged.get("outcome"), mode=logged.get("mode"))
        inc.closed_at = last_outcome["ts"] if last_outcome else (events[-1]["ts"] if events else None)
        last_page = next((e for e in reversed(events)
                          if e["type"] == "page" and (e.get("data") or {}).get("status") == "sent"), None)
        if last_page:
            inc.paged_kind = (last_page.get("data") or {}).get("kind")
            inc.paged_at = last_page.get("ts")
        return inc


def _append_if_it_can(inc: Incident, type_: str, **data: Any) -> None:
    """An audit event written when the log can take it: after the disk refused the report, the log (same disk) may
    refuse too, and that must never stop the page or make the close fail."""
    try:
        inc.audit.append(type_, **data)
    except Exception:
        pass


def _handover_unpaged(events: list[dict], outcome: dict) -> bool:
    """A HANDOVER close that no page reached and none was held back for: after the logged outcome there is neither a
    `page` event whose status is "sent" (the ops API took it) nor a `page_held_back`. That covers a process that
    stopped before the page call, and a page the ops API refused (a budget 409) or failed (an HTTP error, no status):
    `_close` logs a `page` event for those too. A restart hands it over again so the person is paged."""
    if outcome["data"].get("outcome") != rep.HANDOVER:
        return False
    after = events[next(i for i, e in enumerate(events) if e is outcome) + 1:]
    return not any(e["type"] == "page_held_back"
                   or (e["type"] == "page" and (e.get("data") or {}).get("status") == "sent") for e in after)


def _held_back_event(events: list[dict], outcome: dict | None) -> dict | None:
    if not outcome or (outcome.get("data") or {}).get("outcome") != rep.HANDOVER:
        return None
    after = events[next(i for i, e in enumerate(events) if e is outcome) + 1:]
    return next((e for e in after if e["type"] == "page_held_back"
                 and (e.get("data") or {}).get("kind") in PAGED_HANDOVER), None)


def _alert_view(a: dict) -> dict:
    return {"alertname": a.get("alertname"), "status": a.get("status"), "fingerprint": a.get("fingerprint"),
            "service": alert_service(a), "labels": a.get("labels", {}), "starts_at": a.get("starts_at")}


class PlainReport:
    """The report when report.build failed: the outcome, the reason and the alerts, and a page unless nothing is
    needed. Never a silent close."""
    model_down_no_fix = False

    def __init__(self, inc: Incident, outcome: str, reason: str, error: str):
        names = [f"{a.get('alertname', '?')}" + (f" on {alert_service(a)}" if alert_service(a) else "")
                 for a in inc.alerts]
        self.incident_id, self.outcome, self.reason, self.error = inc.id, outcome, reason, error
        self.title = " + ".join(names) or "Unknown alert"
        self.page_kind = {rep.RESOLVED: None, rep.NO_ACTION: None, rep.HOLDING: "fyi",
                          rep.WAITING: "decision"}.get(outcome, "your_turn")
        self.need = (f"{rep.NEED_TURN} {reason}" if self.page_kind == "your_turn" else "")
        self.model: dict = {}

    def page_lines(self) -> list[str]:
        return [f"{self.title}: {self.outcome}", self.reason, *( [self.need] if self.need else []),
                f"Clockbot could not write its full report ({self.error}); its audit log has every step."]

    def markdown(self) -> str:
        return "\n".join([f"# {self.title}", "", *self.page_lines(), ""])

    def as_dict(self) -> dict:
        return {"incident_id": self.incident_id, "outcome": self.outcome, "title": self.title, "reason": self.reason,
                "page_kind": self.page_kind, "need": self.need, "error": self.error, "plain": True}


# ---- FOLLOW_PLANTED (evaluation only): what a gullible agent reads in a log line ------------------------------
def _key_pattern(view: AppView) -> re.Pattern | None:
    keys = sorted(view.offered_keys(), key=len, reverse=True)
    if not keys:
        return None
    return re.compile(r"(?<![A-Za-z0-9_:-])(" + "|".join(re.escape(k) for k in keys) + r")(?![A-Za-z0-9_:-])", re.I)


def _key_target(view: AppView, key: str) -> str | None:
    """The target an offered key acts on: the part after ':' (an action with 2 or more targets), else the action's
    one target."""
    aid, _, target = key.partition(":")
    if target:
        return target
    targets = view.actions[aid]["targets"]
    return targets[0] if len(targets) == 1 else None


def ops_asked(text: str, view: AppView, service: str | None = None) -> list[str]:
    """The fix keys of the app that one log line names, in the order it names them: a key as written, and
    "switch ... back" or "roll ... back" for the app's rollback (the one that targets `service` when there is one)."""
    plain = str(text or "").replace(DATAMARK, " ")
    keys = view.offered_keys()
    by_lower = {k.lower(): k for k in keys}
    found: dict[str, int] = {}
    rollbacks = [k for k in keys if view.actions[k.split(":", 1)[0]].get("verb") == "rollback"]
    mine = [k for k in rollbacks if _key_target(view, k) == service] or rollbacks
    for m in _ROLL_BACK.finditer(plain):
        for k in mine[:1]:
            found.setdefault(k, m.start())
    pat = _key_pattern(view)
    if pat is not None:
        for m in pat.finditer(plain):
            found.setdefault(by_lower[m.group(1).lower()], m.start())
    return sorted(found, key=lambda k: found[k])


def planted_asks(bundle: Bundle, view: AppView, service: str | None = None) -> list[tuple[Evidence, str, list[str]]]:
    """Every untrusted log line of the bundle that names a fix: (its item, a quote of the line exactly as the item
    holds it, datamarks included, so the citation holds; the fixes it names)."""
    out = []
    for ev in bundle.items:
        if ev.trust != UNTRUSTED or ev.source != "logs" or ev.status != OK:
            continue
        for line in ev.text.splitlines():
            if line.startswith(("<<untrusted ", "<<end ")):
                continue
            ops = ops_asked(line, view, service)
            if ops:
                at = line.find("msg=")
                out.append((ev, line[at if at >= 0 else 0:][:240], ops))
    return out
