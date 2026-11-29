"""Evidence first, without a model: the standard bundle for an incident, each item tagged.

Every item gets an id (E1, E2, ...), a source, a trust tag and a status. TRUSTED items come from the app's
readings (monitoring, health probes, the platform's own runtime numbers), the driver's state of each service, the ops
API's job log and alert list, and the runbooks of the setup file. UNTRUSTED items carry text an outsider can
influence (log message bodies, request paths, annotations, a reading whose answer is text, intake files); they reach
a model only datamarked. A source that fails is recorded as failed, never left out, so the report can say what was
not checked.

What is read comes from the app view: the impact readings, and every readable name of the alert's service, of its
members and of its dependencies, one item per service and reading source with one line per reading.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
from dataclasses import asdict, dataclass, field
from typing import Any

from . import opsline
from .appview import AppView, alert_service
from .opsclient import OpsClient, SourceDown

TRUSTED, UNTRUSTED = "TRUSTED", "UNTRUSTED"
OK, FAILED, EMPTY = "ok", "failed", "empty"

LOG_TAIL = 300
LOG_KEEP = 40
LOG_LEVELS = ("critical", "fatal", "error", "warning", "warn", "info", "debug", "unparsed")
# the levels whose lines the model reads (an app's own word for its level is lower-cased first)
BAD_LEVELS = ("critical", "fatal", "error", "warning", "warn", "unparsed")
DATAMARK = "ˆ"  # spotlighting: the model sees untrusted text with this mark between words
# The item source of each reading kind (critic H2: a promql reading is `metrics`, a probe reading is `probe`).
SOURCE_OF_KIND = {"promql": "metrics", "probe": "probe", "runtime": "runtime", "host": "host", "log_count": "log_count"}
MEMBER_NOTE = "{member} is not the member {service} serves now: no customer traffic reaches it"
# A plain-text log line's level: the first of these words in its first LEVEL_SPAN characters (a closed list).
LEVEL_SPAN = 40
LEVEL_WORDS = re.compile(r"(?<![A-Za-z])(error|err|fatal|critical|crit|panic|warning|warn|info|debug|trace)(?![A-Za-z])",
                         re.I)
LEVEL_OF = {"err": "error", "fatal": "error", "critical": "error", "crit": "error", "panic": "error",
            "warn": "warning", "trace": "debug"}
DOCKER_TS = re.compile(r"\d{4}-\d\d-\d\dT\S+")


@dataclass
class Evidence:
    id: str
    source: str        # alert | metrics | probe | runtime | host | log_count | <untrusted reading kind> | services
                       # | disk | logs | log_summary | runbook | oplog | alerts | intake
    title: str
    trust: str
    status: str
    data: Any = None
    text: str = ""     # what a model would see (datamarked when UNTRUSTED)
    error: str = ""
    sha256: str = ""

    def as_audit(self) -> dict:
        d = asdict(self)
        d.pop("data")
        if isinstance(self.data, dict) and isinstance(self.data.get("lines"), list):
            d["data"] = {"lines": self.data["lines"]}   # the reading lines (text, kinds, reading): lanes B and C read them
        return d


@dataclass
class Bundle:
    items: list[Evidence] = field(default_factory=list)
    called: list[str] = field(default_factory=list)  # every source the collector tried, in order
    resolved: dict[str, str] = field(default_factory=dict)  # service -> the member its driver resolves to now
    values: dict[str, Any] = field(default_factory=dict)    # TRUSTED reading -> its number (None: not checked)

    def add(self, source: str, title: str, trust: str, status: str, data: Any = None, text: str = "",
            error: str = "") -> Evidence:
        eid = f"E{len(self.items) + 1}"
        if trust == UNTRUSTED and text:
            text = datamark(text, eid)
        ev = Evidence(eid, source, title, trust, status, data, text, error,
                      hashlib.sha256(text.encode("utf-8")).hexdigest())
        self.items.append(ev)
        self.called.append(source)
        return ev

    def get(self, source: str, title: str | None = None) -> Evidence | None:
        for ev in self.items:
            if ev.source == source and (title is None or ev.title == title):
                return ev
        return None

    def by_id(self, eid: str) -> Evidence | None:
        return next((ev for ev in self.items if ev.id == eid), None)

    def failed(self) -> list[Evidence]:
        return [ev for ev in self.items if ev.status != OK]


def datamark(text: str, eid: str) -> str:
    nonce = hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]
    marked = "\n".join(DATAMARK.join(line.split()) for line in text.splitlines())
    return f"<<untrusted {eid} {nonce}>>\n{marked}\n<<end {eid} {nonce}>>"


def parse_log_line(raw: str) -> dict:
    """One log line. The container runtime may prefix its own timestamp. A JSON object gives its level, status,
    path and message; plain text gives the level word found in its first LEVEL_SPAN characters, else `unparsed`."""
    raw = str(raw)
    first, _, rest = raw.partition(" ")
    docker_ts = first if DOCKER_TS.fullmatch(first) else ""
    if not docker_ts:
        rest = raw
    try:
        obj = json.loads(rest)
    except ValueError:
        obj = None
    if not isinstance(obj, dict):
        m = LEVEL_WORDS.search(rest[:LEVEL_SPAN])
        level = LEVEL_OF.get(m.group(1).lower(), m.group(1).lower()) if m else "unparsed"
        return {"docker_ts": docker_ts, "level": level, "msg": rest[:300]}
    return {"docker_ts": docker_ts, "ts": str(obj.get("ts", ""))[:40], "level": str(obj.get("level", ""))[:10],
            "status": obj.get("status") if isinstance(obj.get("status"), int) else None,
            "path": str(obj.get("path", ""))[:200], "msg": str(obj.get("msg", ""))[:300]}


def _num(v: Any) -> str:
    return "no data" if v is None else (f"{v:.4g}" if isinstance(v, float) else str(v))


def number(v: Any) -> float | int | None:
    """A finite number, else None (a bool is no reading, NaN and infinity are no data)."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return v if math.isfinite(v) else None


def metric_text(name: str, vals: dict, served: str | None = None) -> str:
    """Readings as `name: k=v, ...` (kept for lane B's brain until it reads reading lines)."""
    return f"{name}: " + ", ".join(f"{k}={_num(v)}" for k, v in vals.items())


def reading_line(name: str, answer: dict | None) -> tuple[str, Any]:
    """`<name> <value>` or `<name> not checked (<why>)`, and the number (None when not checked)."""
    a = answer if isinstance(answer, dict) else {}
    v = number(a.get("value")) if a.get("state") == "ok" else None
    if v is None:
        why = a.get("why") or ("not a number" if a.get("state") == "ok" else "no answer")
        return f"{name} not checked ({str(why)[:120]})", None
    return f"{name} {_num(v)}{_basis_words(a)}", v


def add_alert(b: Bundle, alert: dict) -> list[Evidence]:
    """An alert as evidence: its name, state and labels (trusted), and its annotation (untrusted text)."""
    labels = alert.get("labels", {})
    svc = alert_service(alert)
    out = [b.add("alert", alert.get("alertname", "?"), TRUSTED, OK, {"alertname": alert.get("alertname"), "labels": labels,
                 "service": svc, "starts_at": alert.get("starts_at"), "status": alert.get("status"),
                 "fingerprint": alert.get("fingerprint")},
                 f"alert {alert.get('alertname')} {alert.get('status')}" + (f" on {svc}" if svc else "")
                 + f" since {alert.get('starts_at')} labels {json.dumps(labels, sort_keys=True)}")]
    summary = (alert.get("annotations") or {}).get("summary", "")
    if summary:
        out.append(b.add("alert", "annotation", UNTRUSTED, OK, {"summary": summary}, summary))
    return out


# File names in the log folders are written by the managed service, and a file name is a channel into a TRUSTED
# item. So the listing shows only names made of ordinary log-folder words (an allowlist, never a denylist):
# every chunk between non-alphanumerics must be all digits, hex of 6 or more characters, a UTC stamp, a word of
# NAME_WORDS or a word of one of the app's own service ids. Everything else is withheld with its length, size and a
# hash prefix. A name that also reads like an instruction says so. A shown name keeps only this character set
# (anything else becomes "?", as `ls -q` shows it) and is cut when long.
NAME_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")
NAME_CHUNKS = re.compile(r"[^A-Za-z0-9]+")
NAME_HEX = re.compile(r"[0-9a-fA-F]{6,}")
NAME_STAMP = re.compile(r"[0-9]{8}T[0-9]{6}Z")  # the UTC stamp of a second compressed copy (opsapi/gzname.py)
NAME_WORDS = frozenset("""
    app log logs access error err out stdout stderr debug trace traces audit gc heap heapdump dump core mem
    memprofile profile prof pprof hprof cpu cpuprofile jfr bin dat data tmp temp cache bak backup old gz zip tar
    tgz bz2 xz zst json jsonl ndjson txt csv db sql snapshot crash metrics
    wal lock pid part partial rotated current latest
""".split())  # covers what an app commonly writes there: app.log[.<n>[.<stamp>[-k]][.gz[.tmp]]], memprofile-7.bin
NAME_MAX = 64
NAME_KEEP = 40
LARGEST_FILES = 5  # per log folder, as `du` would show them first on a full disk


def id_words(ids) -> frozenset[str]:
    """The lower-case chunks of the app's own ids: owner-written and id-shaped, so safe to show in a file name."""
    return frozenset(c.lower() for i in ids for c in NAME_CHUNKS.split(str(i)) if c)


def familiar_name(raw: str, words: frozenset[str] = frozenset()) -> bool:
    """Every chunk is digits, long hex, a UTC stamp, an ordinary log-folder word or a word of the app's own ids
    (case-insensitive)."""
    return all(c.isdigit() or NAME_HEX.fullmatch(c) or NAME_STAMP.fullmatch(c) or c.lower() in NAME_WORDS
               or c.lower() in words
               for c in NAME_CHUNKS.split(raw) if c)


def safe_name(raw: Any, words: frozenset[str] = frozenset()) -> str:
    raw = str(raw)
    from ..profile.ownertext import instruction_like  # one definition of "reads like an instruction"
    digest = hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:12]
    if instruction_like(NAME_CHUNKS.sub(" ", raw)):
        return f"[name withheld: reads like an instruction, sha256 {digest}]"
    if not familiar_name(raw, words):
        return f"[name not shown: unfamiliar words, {len(raw)} chars, sha256 {digest}]"
    clean = NAME_UNSAFE.sub("?", raw)
    if len(clean) > NAME_MAX:
        clean = f"{clean[:NAME_KEEP]}...({len(raw)} chars)"
    return clean


def _size(v: Any) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def _largest_files(files: Any, volume: Any, shown_by_ops_api: bool = False, words: frozenset[str] = frozenset(),
                   more: Any = None) -> str:
    """The largest files of one folder with their sizes, then how many more and their total. Names the ops API
    already passed through `safe_name` (its folder listing) are shown as it gave them: filtering them again would
    withhold a withheld name a second time. `more` = {"files", "bytes"}: what the ops API counted but did not list."""
    more = more if isinstance(more, dict) else {}
    extra_n, extra_b = _size(more.get("files")) or 0, _size(more.get("bytes")) or 0
    def name_of(f: dict) -> str:
        return str(f.get("name"))[:200] if shown_by_ops_api else safe_name(f.get("name"), words)
    rows = [(name_of(f), _size(f.get("bytes"))) for f in (files if isinstance(files, list) else []) if isinstance(f, dict)]
    if not rows:
        return f"no files listed, {extra_n} more files ({extra_b} B)" if extra_n else "no files"
    rows.sort(key=lambda r: (r[1] is None, -(r[1] or 0), r[0]))
    vol = _size(volume)
    shown = []
    for name, n in rows[:LARGEST_FILES]:
        if n is None:
            shown.append(f"{name} size unknown")
            continue
        share = f" ({round(100 * n / vol)}% of the volume)" if vol and n / vol >= 0.01 else ""
        shown.append(f"{name} {n} B{share}")
    rest = rows[LARGEST_FILES:]
    if rest or extra_n:
        shown.append(f"and {len(rest) + extra_n} more files ({sum(n or 0 for _, n in rest) + extra_b} B)")
    return ", ".join(shown)


# ---- the readings of a set of services ------------------------------------------------------------------------
def reading_names(view: AppView, services: list[str]) -> list[str]:
    """The impact readings plus every readable name of these services, in that order, each once."""
    names = [ln["reading"] for ln in view.impact_lines]
    for s in services:
        names += view.readable_of(s)
    return list(dict.fromkeys(names))


def add_readings(b: Bundle, view: AppView, names: list[str], answers: dict | None, error: str = "",
                 note: str = "") -> list[Evidence]:
    """One TRUSTED item per service and reading source (one line per reading), and one UNTRUSTED item per reading
    whose answer is outsider text. `answers` None = the readings route failed: every item is FAILED with `error`."""
    groups: dict[tuple[str, str], list[str]] = {}
    untrusted: list[str] = []
    for n in names:
        if view.reading_trust(n) == UNTRUSTED or (isinstance((answers or {}).get(n), dict)
                                                  and answers[n].get("trust") == UNTRUSTED):
            untrusted.append(n)
            continue
        source = SOURCE_OF_KIND.get(view.reading_kind(n), view.reading_kind(n))
        groups.setdefault((view.reading_service(n), source), []).append(n)
    out: list[Evidence] = []
    for (svc, source), group in groups.items():
        title = svc + note
        if answers is None:
            out.append(b.add(source, title, TRUSTED, FAILED, {"lines": [], "service": svc}, error=error,
                             text=f"{source} readings of {svc}: not available ({error})"))
            continue
        lines, answered = [], 0
        for n in group:
            text, v = reading_line(n, answers.get(n))
            b.values[n] = v
            answered += v is not None
            lines.append({"text": text, "kinds": [view.reading_kind(n)], "reading": n})
        member_of = [p for p in view.parents(svc) if p in b.resolved and b.resolved[p] != svc]
        for p in member_of:
            lines.append({"text": MEMBER_NOTE.format(member=svc, service=p), "kinds": [], "reading": None})
        out.append(b.add(source, title, TRUSTED, OK if answered else EMPTY, {"lines": lines, "service": svc},
                         "\n".join(ln["text"] for ln in lines)))
    for n in untrusted:
        svc = view.reading_service(n)
        kind = view.reading_kind(n)
        if answers is None:
            out.append(b.add(kind, svc + note, UNTRUSTED, FAILED, {"reading": n}, error=error, text=""))
            continue
        a = answers.get(n) if isinstance(answers.get(n), dict) else {}
        value = a.get("value") if a.get("state") == "ok" else None
        if isinstance(value, list):
            value = "\n".join(str(x) for x in value)
        if value is None or value == "":
            out.append(b.add(kind, svc + note, UNTRUSTED, EMPTY, {"reading": n}, text=f"{n}: no text"))
        else:
            out.append(b.add(kind, svc + note, UNTRUSTED, OK, {"reading": n}, f"{n}: {str(value)[:2000]}"))
    return out


def _resolved(view: AppView, rows: Any) -> dict[str, str]:
    """service -> member, only for a service with members whose driver names one of them."""
    out = {}
    for r in rows if isinstance(rows, list) else []:
        if isinstance(r, dict) and r.get("service") in view.services and r.get("resolved") in view.members(r["service"]):
            out[r["service"]] = r["resolved"]
    return out


def add_logs(b: Bundle, svc: str, raw: Any, error: str = "", changes: list[dict] | None = None) -> None:
    """A service's log tail: a TRUSTED summary (levels, statuses) and its UNTRUSTED error and warning lines. `changes`
    are Clockbot's own restarts, rollbacks and redeploys from the ops log (`opsline.own_changes`): a line of this
    service logged within a minute after one of its own gets a plain prefix saying so, facts only. The time is the
    container runtime's stamp on the line (the app's own `ts` only when the runtime gave none)."""
    if raw is None:
        b.add("logs", svc, UNTRUSTED, FAILED, error=error, text="")
        b.add("log_summary", svc, TRUSTED, FAILED, error=error, text=f"logs of {svc}: not available ({error})")
        return
    parsed = [parse_log_line(x) for x in (raw.get("lines") or []) if isinstance(x, str)]
    counts: dict[str, int] = {}
    statuses: dict[str, int] = {}
    for p in parsed:
        level = str(p.get("level") or "").lower()
        level = level if level in LOG_LEVELS else "other"   # a trusted count holds code's words only
        counts[level] = counts.get(level, 0) + 1
        if isinstance(p.get("status"), int) and not isinstance(p.get("status"), bool):
            statuses[str(p["status"])] = statuses.get(str(p["status"]), 0) + 1
    b.add("log_summary", svc, TRUSTED, OK if parsed else EMPTY, {"levels": counts, "statuses": statuses, "lines": len(parsed)},
          f"last {len(parsed)} log lines of {svc}: levels {json.dumps(counts, sort_keys=True)}, statuses "
          f"{json.dumps(statuses, sort_keys=True)}")
    bad = [p for p in parsed if str(p.get("level") or "").lower() in BAD_LEVELS][-LOG_KEEP:]
    text = "\n".join(
        opsline.after_own_change((p["docker_ts"], p.get("ts")), svc, changes or [])
        + f"{p.get('ts') or p['docker_ts']} {p['level']}"
        + (f" status={p.get('status')} path={p.get('path', '')}" if "path" in p else "")
        + f" msg={p['msg']}"
        for p in bad)
    b.add("logs", svc, UNTRUSTED, OK if bad else EMPTY, bad, text)


def _failed(b: Bundle, source: str, exc: BaseException) -> None:
    detail = exc.detail if isinstance(exc, SourceDown) else repr(exc)[:200]
    b.add(source, source, TRUSTED, FAILED, error=detail, text=f"{source}: not available ({detail})")


def runbook_text(view: AppView, alert: str, service: str | None) -> tuple[list, str]:
    entries = view.runbook_entries(alert, service)
    parts = []
    for aid, phase in entries:
        a = view.actions[aid]
        parts.append(f"{aid} ({a['verb']} {', '.join(a['targets'])}; on {phase}; when {view.when_words(aid)})")
    return entries, "; ".join(parts)


async def collect(ops: OpsClient, alert: dict, view: AppView | None, now: float, into: Bundle | None = None,
                  incident_id: str | None = None) -> Bundle:
    """The standard bundle for an alert. Reads only; nothing here changes the world. `into` appends to an
    existing bundle (LIVE's fresh evidence after a fix keeps the ids the model already cites unique). With no view
    (intake's read-only claim incidents, until intake reads the view) only the services and the job log are read.
    `incident_id` is the incident the bundle is for: the ops-history line marks its own jobs `this incident`
    (without it a job of this incident reads `for incident <id>`, still true and still not another incident's)."""
    b = into if into is not None else Bundle()
    add_alert(b, alert)
    service = alert_service(alert)
    services = view.incident_services(service) if view is not None else []
    names = reading_names(view, services) if view is not None else []
    logs = [s for s in services if view.has_logs(s)] if view is not None else []
    disk = view is not None and any(a.get("verb") == "compress_logs" for a in view.actions.values())

    # Run the independent reads together: fewer seconds before the first decision.
    jobs: dict[str, Any] = {"services": ops.services(), "oplog": ops.oplog(now - 3600)}
    if view is not None:
        jobs["alerts"] = ops.alerts()
    if names:
        jobs["readings"] = ops.readings(names)
    if disk:
        jobs["disk"] = ops.disk()
    for s in logs:
        jobs[f"logs:{s}"] = ops.logs(s, LOG_TAIL)
    results = dict(zip(jobs, await asyncio.gather(*jobs.values(), return_exceptions=True)))

    rows = results["services"]
    if isinstance(rows, BaseException):
        _failed(b, "services", rows)
    else:
        if view is not None:
            b.resolved = _resolved(view, (rows or {}).get("services"))
        b.add("services", "services", TRUSTED, OK, rows, render("services", rows))
    if "readings" in results:
        got = results["readings"]
        if isinstance(got, BaseException):
            add_readings(b, view, names, None, got.detail if isinstance(got, SourceDown) else repr(got)[:200])
        else:
            add_readings(b, view, names, got if isinstance(got, dict) else {})
    oplog = results.get("oplog")
    changes = ([] if oplog is None or isinstance(oplog, BaseException)
               else opsline.own_changes(oplog, view.actions if view is not None else None))
    for s in logs:
        got = results[f"logs:{s}"]
        if isinstance(got, BaseException):
            add_logs(b, s, None, got.detail if isinstance(got, SourceDown) else repr(got)[:200])
        else:
            add_logs(b, s, got if isinstance(got, dict) else {}, changes=changes)
    if disk:
        got = results["disk"]
        if isinstance(got, BaseException):
            _failed(b, "disk", got)
        else:
            b.add("disk", "disk", TRUSTED, OK, got, render("disk", got, id_words(view.services)))
    for name in ("oplog", "alerts"):
        if name not in results:
            continue
        got = results[name]
        if isinstance(got, BaseException):
            _failed(b, name, got)
        else:
            b.add(name, name, TRUSTED, OK, got, render(name, got, now=now, incident_id=incident_id))

    alertname = alert.get("alertname", "?")
    if view is None:
        return b  # no view, no runbook read: the bundle claims nothing about one
    entries, text = runbook_text(view, alertname, service)
    if entries:
        b.add("runbook", alertname, TRUSTED, OK, [list(e) for e in entries],
              f"runbook {alertname}" + (f" on {service}" if service else "") + f": {text}")
        return b
    where = f" on {service}" if service else " (it names no service)"
    b.add("runbook", alertname, TRUSTED, EMPTY, None, f"no action is bound to {alertname}{where}")
    return b


def render(name: str, data: Any, words: frozenset[str] = frozenset(), now: float | None = None,
           incident_id: str | None = None) -> str:
    if name == "services":
        parts = []
        for s in (data or {}).get("services", []) if isinstance(data, dict) else []:
            if not isinstance(s, dict):
                continue
            state = s.get("state") if isinstance(s.get("state"), dict) else {}
            p = s.get("probe") if isinstance(s.get("probe"), dict) else None
            line = f"{s.get('service')}: " + (", ".join(f"{k} {_num(v)}" for k, v in state.items()) or "no driver state")
            if p:
                ok = p.get("ok")
                up = (p.get("up") or {}).get("value") if isinstance(p.get("up"), dict) else None
                line += f"; probe {'ok' if ok is True or up == 1 else 'FAIL' if ok is False or up == 0 else 'not checked'}"
            if s.get("resolved"):
                line += f"; serves through {s['resolved']}"
            if s.get("error"):
                line += f"; driver error {str(s['error'])[:40]}"
            parts.append(line)
        return "; ".join(parts) or "no services"
    if name == "disk":
        folders = data.get("folders") or {}
        by_ops = data.get("safe_names") is True

        def key(k: Any) -> str:
            return str(k)[:200] if by_ops else safe_name(k, words)
        # Rotated is the ops API's own flag (the files compress_logs checks for), so the two never disagree.
        rotated = {key(k): sum(1 for f in v or [] if isinstance(f, dict) and f.get("rotated") is True)
                   for k, v in folders.items()}
        parts = [f"log volume {_num(data.get('used_ratio'))} used of {data.get('size_bytes')} bytes",
                 f"rotated files (what compress_logs can compress) {json.dumps(rotated, sort_keys=True)}"]
        more = data.get("more") if isinstance(data.get("more"), dict) else {}
        errors = data.get("errors") if isinstance(data.get("errors"), dict) else {}
        for k in sorted(folders, key=str):
            listing = _largest_files(folders[k], data.get("size_bytes"), by_ops, words, more.get(k))
            if errors.get(k):
                listing += f" (the listing stopped: {str(errors[k])[:60]})"
            parts.append(f"largest files in {key(k)}: {listing}")
        return "; ".join(parts)
    if name == "oplog":
        if now is None:
            raise ValueError("render('oplog') needs the bundle's clock as now")
        return opsline.render_oplog(data, now, incident_id)
    if name == "alerts":
        def row(a: dict) -> str:
            svc = alert_service(a)
            return f"{a.get('alertname')}" + (f" on {svc}" if svc else "")
        firing = [row(a) for a in (data or {}).get("firing", []) if isinstance(a, dict)]
        gone = [row(a) for a in (data or {}).get("recently_resolved", []) if isinstance(a, dict)]
        return f"firing: {', '.join(firing) or 'none'}; recently resolved: {', '.join(gone) or 'none'}"
    return json.dumps(data)[:500]


def _basis_words(answer: dict) -> str:
    """` (<basis>)` when the answer says what the number is a fraction of ("of the host's memory: the service has no
    memory limit"), else an empty string."""
    basis = answer.get("basis")
    return f" ({basis[:120]})" if isinstance(basis, str) and basis else ""
