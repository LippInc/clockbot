"""The one renderer of the ops-history line the model sees.

Run 3 of the 2026-11-29 incident handed over claiming "a fix just tried that failed" because both
ops-history lines showed raw epoch floats (`job_finished restart_x {} at 1795936217.0964305`): no
current time to read an age from, no status, no incident id. This module is the single renderer both
readers use (collector.py's first bundle and brain.py's re-read).

Rows use only the fields the ops API already writes (the agent adds nothing):
- `job_started` carries `incident_id` and `verb` (clockbot/opsapi/app.py, where the request is logged);
- `job_finished` carries `job_id` and `status` but no `incident_id` (clockbot/opsapi/jobs.py), so its
  incident comes from the `job_started` row with the same `job_id`;
- `refused` carries `reason` and, when the refused request named one, `incident_id`
  (clockbot/opsapi/app.py `refuse()`).
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import time
from datetime import datetime, timezone
from typing import Any

from ..profile.ownertext import instruction_like, plain_form

KINDS = ("job_started", "job_finished", "refused")
KEEP = 12            # rows shown, as before
REASON_MAX = 100     # a refusal reason is cut past this, at a word boundary
CHANGE_VERBS = ("restart", "rollback", "redeploy")   # the verbs whose effect an app's own log lines may show
# Every text of a row is the ops API's, written from owner-file words and from values the model chose (a param the file allows
# by regex), so it is cleaned like other app text before the model reads it: whitespace and control characters collapsed,
# `<<`/`>>` (the datamark's own delimiters) narrowed, text that reads like an instruction withheld with its length and hash
# (the rule `safe_name` uses), and each field cut with its length. The caps are for size, not for ordinary rows: a normal
# row ("job_finished restart_x {} 17 min ago (07:10:17 UTC) status done for incident inc-20261129-070949-f68d") is about
# 100 characters, so a field past FIELD_MAX is not a real id or word. KEEP rows of at most ROW_MAX characters bound the line
# at about 5,400 characters however long the ops API's rows are (the unbounded line was 120,000 for 12 rows of 10,000).
FIELD_MAX = 60       # op, status, incident id, one param value, one param name
PARAMS_MAX = 160     # all of a row's params, as JSON
ROW_MAX = 450        # the longest a row can be: the sum of the field caps and their `...(N chars)` marks, plus the fixed words (417 measured)
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
AFTER_S = 60.0       # a log line this close after Clockbot's own change of the same service gets the prefix


def _clock(ts: float) -> str:
    return time.strftime("%H:%M:%S", time.gmtime(ts))


def _is_num(ts: Any) -> bool:
    return isinstance(ts, (int, float)) and not isinstance(ts, bool) and math.isfinite(ts)


def _age(age: float) -> str:
    age = max(age, 0.0)
    if age < 120:
        return f"{int(age)} s ago"
    return f"{int(age // 60)} min ago"


def cut_at_word(text: str, limit: int) -> str:
    """`text` cut to at most `limit` characters, at the last space when there is one."""
    text = str(text)
    if len(text) <= limit:
        return text
    head = text[: limit + 1]
    if " " in head:
        return head[: head.rfind(" ")]
    return text[:limit]


def _tidy(value: Any, limit: int | None = FIELD_MAX) -> str:
    """One text of a row, cleaned: see the note above FIELD_MAX. `limit` None leaves the cut to the caller."""
    raw = str(value)
    text = " ".join(_CONTROL.sub(" ", raw).split())
    text = re.sub(r"<{2,}", "<", re.sub(r">{2,}", ">", text))
    if instruction_like(text) or instruction_like(plain_form(text)):
        return f"[withheld: reads like an instruction, {len(raw)} chars, sha256 {hashlib.sha256(raw.encode('utf-8', 'replace')).hexdigest()[:12]}]"
    if limit is not None and len(text) > limit:
        return f"{text[:limit]}...({len(raw)} chars)"
    return text


def _clean(v: Any) -> Any:
    """`v` (a row's params) with every string, and every key, through `_tidy`; numbers, booleans and None as they are."""
    if isinstance(v, dict):
        return {_tidy(k): _clean(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_clean(x) for x in v]
    return _tidy(v) if isinstance(v, str) else v


def _params(v: Any) -> str:
    text = json.dumps(_clean(v), sort_keys=True, default=str)
    return text if len(text) <= PARAMS_MAX else f"{text[:PARAMS_MAX]}...({len(text)} chars)"


def _rows(data: Any) -> list:
    entries = data.get("entries") if isinstance(data, dict) else data
    if not isinstance(entries, list):
        return []
    return [e for e in entries if isinstance(e, dict) and e.get("kind") in KINDS]


def render_rows(data: Any, now: float, incident_id: str | None = None, kinds: tuple = KINDS, keep: int = KEEP,
                skip_ops: tuple = ()) -> list[str]:
    """The last `keep` rows of the ops log of the given `kinds` (not of `skip_ops`), one line each:
    `<kind> <op> <params> <n> min ago (<HH:MM:SS> UTC)`, a finished job's `status`, a refusal's `reason` (cut at a word
    boundary), and `this incident` / `for incident <id>` where the row carries an incident (a finished job's comes
    from its `job_started` row, via `job_id`, wherever that row is in the log)."""
    rows = _rows(data)
    # job_id -> incident, from the rows that carry one (a later row of the same job must not clobber it)
    by_job = {e["job_id"]: e["incident_id"] for e in rows
              if isinstance(e.get("job_id"), str) and isinstance(e.get("incident_id"), str) and e["incident_id"]}

    def inc_of(e: dict) -> str | None:
        iid = e.get("incident_id")
        if not isinstance(iid, str) or not iid:
            iid = by_job.get(e.get("job_id"))
        return iid if isinstance(iid, str) and iid else None

    parts = []
    for e in [e for e in rows if e.get("kind") in kinds and e.get("op") not in skip_ops][-keep:]:
        ts = e.get("ts")
        line = f"{e.get('kind')} {_tidy(e.get('op'))} {_params(e.get('params', {}))}"
        if _is_num(ts):
            line += (f" at {_clock(ts)} UTC (after now: the clocks differ)" if ts > now
                     else f" {_age(now - ts)} ({_clock(ts)} UTC)")
        if e.get("kind") == "job_finished" and e.get("status"):
            line += f" status {_tidy(e['status'])}"
        if e.get("kind") == "refused" and e.get("reason"):
            line += f" reason {cut_at_word(_tidy(e['reason'], None), REASON_MAX)}"
        iid = inc_of(e)
        if iid:
            line += " this incident" if iid == incident_id else f" for incident {_tidy(iid)}"
        parts.append(line)
    return parts


def render_oplog(data: Any, now: float, incident_id: str | None = None) -> str:
    """The ops-history line both evidence readers show: `ops in the last hour (now <HH:MM:SS> UTC):` and
    up to KEEP rows (`render_rows`)."""
    return f"ops in the last hour (now {_clock(now)} UTC): " + ("; ".join(render_rows(data, now, incident_id)) or "none")


def session_incident_id(session: Any) -> str | None:
    """A live run's incident id, when there is one: the incident's folder is `runs/<id>` (incident.py
    mints the folder from the id and hands the folder to the session), so the session knows its id by
    its folder's name. A session without a folder (the test stand-in) names no incident."""
    name = getattr(getattr(session, "folder", None), "name", None)
    return name if isinstance(name, str) and name.startswith("inc-") else None


def own_changes(data: Any, actions: Any = None) -> list[dict]:
    """Clockbot's own restarts, rollbacks and redeploys in the ops log, as `{service, verb, ts}` rows (one for
    each `job_started` and each `job_finished`, oldest first). The verb and the service come from the
    `job_started` row (`verb`, and `plan.service` or `params.service`; clockbot/opsapi/app.py), a
    `job_finished` row from the `job_started` row with its `job_id` (it carries neither), and a row without
    them from the app view's action of that `op` (`actions`: action id -> {verb, targets}) when that action
    has one target. A row whose service or verb cannot be told is left out: nothing is guessed."""
    rows = _rows(data)
    known: dict[str, tuple[Any, Any]] = {}
    for e in rows:
        if e.get("kind") == "job_started" and isinstance(e.get("job_id"), str):
            known[e["job_id"]] = (e.get("verb"), _service_of(e))
    out = []
    for e in rows:
        if e.get("kind") not in ("job_started", "job_finished") or not _is_num(e.get("ts")):
            continue
        verb, svc = (e.get("verb"), _service_of(e)) if e["kind"] == "job_started" else known.get(e.get("job_id"), (None, None))
        act = actions.get(e.get("op")) if isinstance(actions, dict) else None
        if isinstance(act, dict):
            verb = verb or act.get("verb")
            targets = act.get("targets")
            if not svc and isinstance(targets, (list, tuple)) and len(targets) == 1:
                svc = targets[0]
        if verb in CHANGE_VERBS and isinstance(svc, str) and svc:
            out.append({"service": svc, "verb": verb, "ts": float(e["ts"])})
    return out


def _service_of(e: dict) -> str | None:
    for src in (e.get("plan"), e.get("params")):
        svc = src.get("service") if isinstance(src, dict) else None
        if isinstance(svc, str) and svc:
            return svc
    return None


_ISO = re.compile(r"(\d{4}-\d\d-\d\d)[T ](\d\d:\d\d:\d\d)(?:[.,](\d+))?(Z|[+-]\d\d:?\d\d)$")
_EPOCH = re.compile(r"\d{10}(?:\.\d+)?$")


def parse_time(text: Any) -> float | None:
    """The epoch seconds of a log line's timestamp when it is readable and says its zone (`...Z`, `+02:00`), or is
    plain epoch seconds; else None. A timestamp with no zone is not guessed at."""
    t = str(text or "").strip()
    if _EPOCH.fullmatch(t):
        return float(t)
    m = _ISO.fullmatch(t)
    if not m:
        return None
    day, clock, frac, zone = m.groups()
    zone = "+00:00" if zone == "Z" else (zone if ":" in zone else zone[:3] + ":" + zone[3:])
    try:
        got = datetime.fromisoformat(f"{day}T{clock}{zone}")
    except ValueError:
        return None
    return got.timestamp() + (float("0." + frac) if frac else 0.0)


def after_own_change(ts_texts: Any, service: str, changes: list[dict]) -> str:
    """`(logged <n> s after Clockbot's own <verb> of <service> at <HH:MM:SS> UTC) ` (with its trailing space) for a
    log line of `service` whose timestamp falls 0 to AFTER_S seconds after a restart, rollback or redeploy of
    that same service in `changes` (the nearest one before it); an empty string when the line has no readable
    timestamp, falls outside the window, or follows only another service's change. The first readable of
    `ts_texts` is the line's time: callers pass the container runtime's own stamp first (it is Clockbot's host that
    wrote it) and the app's own `ts` after it (text the app wrote, trusted only when the runtime gave none). Facts only: the prefix says when, never why."""
    when = next((t for t in (parse_time(x) for x in ts_texts) if t is not None), None)
    if when is None:
        return ""
    near = [c for c in changes if c["service"] == service and 0 <= when - c["ts"] <= AFTER_S]
    if not near:
        return ""
    c = max(near, key=lambda c: c["ts"])
    return f"(logged {int(when - c['ts'])} s after Clockbot's own {c['verb']} of {service} at {_clock(c['ts'])} UTC) "
