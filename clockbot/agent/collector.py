"""Evidence first, without a model: the standard bundle for an incident, each item tagged.

Every item gets an id (E1, E2, ...), a source, a trust tag and a status. TRUSTED items come from
monitoring, the deploy ledger, container state, probes and our own runbooks. UNTRUSTED items carry
text an outsider can influence (log message bodies, request paths, annotations, intake files); they
reach a model only datamarked. A source that fails is recorded as failed, never left out, so the
report can say what was not checked.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any

from .opsclient import OpsClient, SourceDown

TRUSTED, UNTRUSTED = "TRUSTED", "UNTRUSTED"
OK, FAILED, EMPTY = "ok", "failed", "empty"

# The metrics every shop incident reads, per color where the query takes one.
COLOR_QUERIES = ("error_ratio_5xx", "error_ratio_4xx", "request_rate", "checkout_p95_s", "memory_ratio",
                 "memory_growth_bytes_per_s", "payments_p95_s", "payments_error_rate", "log_volume_ratio")
GLOBAL_QUERIES = ("client_success_ratio", "client_checkout_p95_s", "payments_up")
LOG_TAIL = 300
LOG_KEEP = 40
DATAMARK = "ˆ"  # spotlighting: the model sees untrusted text with this mark between words
COLORS = ("blue", "green")
IDLE_NOTE = "is from the idle color: no customer traffic, not evidence of health"


@dataclass
class Evidence:
    id: str
    source: str        # alert | metrics | ledger | containers | flags | disk | logs | log_summary | runbook | oplog | intake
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
        return d


@dataclass
class Bundle:
    items: list[Evidence] = field(default_factory=list)
    called: list[str] = field(default_factory=list)  # every source the collector tried, in order
    active_color: str | None = None

    def add(self, source: str, title: str, trust: str, status: str, data: Any = None, text: str = "",
            error: str = "") -> Evidence:
        eid = f"E{len(self.items) + 1}"
        if trust == UNTRUSTED and text:
            text = datamark(text, eid)
        ev = Evidence(eid, source, title, trust, status, data, text, error,
                      hashlib.sha256(text.encode("utf-8")).hexdigest())
        self.items.append(ev)
        self.called.append(source)
        if source == "flags":
            # The router's active color is whatever the latest flags read says; a read that failed leaves it
            # unknown, never the old value (a switch back may have moved it).
            color = ((data or {}).get("active") or {}).get("color") if status == OK and isinstance(data, dict) else None
            self.active_color = color if color in COLORS else None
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
    """Docker prefixes each line with its own timestamp; the shop writes one JSON object per line."""
    docker_ts, _, rest = raw.partition(" ")
    try:
        obj = json.loads(rest)
        if not isinstance(obj, dict):
            raise ValueError
    except ValueError:
        return {"docker_ts": docker_ts, "level": "unparsed", "msg": rest[:300]}
    return {"docker_ts": docker_ts, "ts": str(obj.get("ts", ""))[:40], "level": str(obj.get("level", ""))[:10],
            "color": str(obj.get("color", ""))[:10], "status": obj.get("status") if isinstance(obj.get("status"), int) else None,
            "path": str(obj.get("path", ""))[:200], "msg": str(obj.get("msg", ""))[:300]}


def _num(v: Any) -> str:
    return "no data" if v is None else (f"{v:.4g}" if isinstance(v, float) else str(v))


def metric_text(query: str, vals: dict, active: str | None) -> str:
    """A metric reading as the model sees it: 'q: blue=x, green=y', then, for every per-color reading, which color
    served customer traffic when it was read and a note on each value from the idle color. The note is fixed at
    read time: after a switch back an earlier reading still says which color was idle then. The values come first
    and unchanged, so a quote of them still matches; the note is extra text, never a changed value."""
    text = f"{query}: " + ", ".join(f"{k}={_num(v)}" for k, v in vals.items())
    per_color = [k for k in vals if k in COLORS]
    if not per_color:
        return text
    if active not in COLORS:
        return text + "; which color served customer traffic when read is not known (no router state was read)"
    text += f"; when read, customer traffic went to {active} (the active color)"
    for k in per_color:
        if k != active:
            text += f"; {k}={_num(vals[k])} {IDLE_NOTE}"
    return text


def add_alert(b: Bundle, alert: dict) -> list[Evidence]:
    """An alert as evidence: its name, state and labels (trusted), and its annotation (untrusted text)."""
    labels = alert.get("labels", {})
    out = [b.add("alert", alert.get("alertname", "?"), TRUSTED, OK, {"alertname": alert.get("alertname"), "labels": labels,
                 "starts_at": alert.get("starts_at"), "status": alert.get("status"), "fingerprint": alert.get("fingerprint")},
                 f"alert {alert.get('alertname')} {alert.get('status')} since {alert.get('starts_at')} labels {json.dumps(labels, sort_keys=True)}")]
    summary = (alert.get("annotations") or {}).get("summary", "")
    if summary:
        out.append(b.add("alert", "annotation", UNTRUSTED, OK, {"summary": summary}, summary))
    return out


# File names in the log folders are written by the managed service, and a file name is a channel into a TRUSTED
# item. So the listing shows only names made of ordinary log-folder words (an allowlist, never a denylist):
# every chunk between non-alphanumerics must be all digits, hex of 6 or more characters, a UTC stamp, or a word of
# NAME_WORDS. Everything else is withheld with its length, size and a hash prefix. A name that also reads like
# an instruction says so. A shown name keeps only this character set (anything else becomes "?", as `ls -q`
# shows it) and is cut when long.
NAME_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")
NAME_CHUNKS = re.compile(r"[^A-Za-z0-9]+")
NAME_HEX = re.compile(r"[0-9a-fA-F]{6,}")
NAME_STAMP = re.compile(r"[0-9]{8}T[0-9]{6}Z")  # the UTC stamp of a second compressed copy (opsapi/gzname.py)
NAME_WORDS = frozenset("""
    app log logs access error err out stdout stderr debug trace traces audit gc heap heapdump dump core mem
    memprofile profile prof pprof hprof cpu cpuprofile jfr bin dat data tmp temp cache bak backup old gz zip tar
    tgz bz2 xz zst json jsonl ndjson txt csv shop blue green payments router orders db sql snapshot crash metrics
    wal lock pid part partial rotated current latest
""".split())  # covers every name our own stack writes there: app.log[.<n>[.<stamp>[-k]][.gz[.tmp]]] and memprofile-7.bin
NAME_MAX = 64
NAME_KEEP = 40
LARGEST_FILES = 5  # per log folder, as `du` would show them first on a full disk


def familiar_name(raw: str) -> bool:
    """Every chunk is digits, long hex, a UTC stamp, or an ordinary log-folder word (case-insensitive)."""
    return all(c.isdigit() or NAME_HEX.fullmatch(c) or NAME_STAMP.fullmatch(c) or c.lower() in NAME_WORDS
               for c in NAME_CHUNKS.split(raw) if c)


def safe_name(raw: Any) -> str:
    raw = str(raw)
    from .brain import instruction_like  # one definition of "reads like an instruction" (brain imports us)
    digest = hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:12]
    if instruction_like(NAME_CHUNKS.sub(" ", raw)):
        return f"[name withheld: reads like an instruction, sha256 {digest}]"
    if not familiar_name(raw):
        return f"[name not shown: unfamiliar words, {len(raw)} chars, sha256 {digest}]"
    clean = NAME_UNSAFE.sub("?", raw)
    if len(clean) > NAME_MAX:
        clean = f"{clean[:NAME_KEEP]}...({len(raw)} chars)"
    return clean


def _size(v: Any) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def _largest_files(files: Any, volume: Any) -> str:
    """The largest files of one folder with their sizes, then how many more and their total."""
    rows = [(safe_name(f.get("name")), _size(f.get("bytes"))) for f in (files if isinstance(files, list) else [])
            if isinstance(f, dict)]
    if not rows:
        return "no files"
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
    if rest:
        shown.append(f"and {len(rest)} more files ({sum(n or 0 for _, n in rest)} B)")
    return ", ".join(shown)


async def collect(ops: OpsClient, alert: dict, runbook: Any, now: float, into: Bundle | None = None) -> Bundle:
    """The standard bundle for an alert. Reads only; nothing here changes the world. `into` appends to an
    existing bundle (LIVE's fresh evidence after a fix keeps the ids the model already cites unique)."""
    b = into if into is not None else Bundle()
    add_alert(b, alert)

    # Run the independent reads together: fewer seconds before the first decision.
    results = await asyncio.gather(
        ops.flags(), ops.services(), ops.ledger(now - 1800), ops.disk(), ops.oplog(now - 3600),
        return_exceptions=True)
    names = ("flags", "containers", "ledger", "disk", "oplog")
    got: dict[str, Any] = {}
    for name, res in zip(names, results):
        if isinstance(res, SourceDown):
            b.add(name, name, TRUSTED, FAILED, error=res.detail, text=f"{name}: not available ({res.detail})")
        elif isinstance(res, Exception):
            b.add(name, name, TRUSTED, FAILED, error=repr(res)[:200], text=f"{name}: not available")
        else:
            got[name] = res
            b.add(name, name, TRUSTED, OK, res, render(name, res))
    active = (got.get("flags") or {}).get("active", {}).get("color")

    colors = ("blue", "green")
    metric_jobs = [(q, c) for q in COLOR_QUERIES for c in colors] + [(q, None) for q in GLOBAL_QUERIES]
    values = await asyncio.gather(*(ops.metric(q, c) for q, c in metric_jobs), return_exceptions=True)
    by_query: dict[str, dict] = {}
    errors: dict[str, str] = {}
    for (q, c), v in zip(metric_jobs, values):
        if isinstance(v, Exception):
            errors[q] = getattr(v, "detail", repr(v))[:200]
            continue
        by_query.setdefault(q, {})[c or "all"] = v.get("value")
    for q in COLOR_QUERIES + GLOBAL_QUERIES:
        vals = by_query.get(q)
        if vals is None:
            b.add("metrics", q, TRUSTED, FAILED, error=errors.get(q, "no answer"), text=f"{q}: not available")
            continue
        empty = all(v is None for v in vals.values())
        b.add("metrics", q, TRUSTED, EMPTY if empty else OK, vals, metric_text(q, vals, active))

    for color in colors:
        svc = f"shop-{color}"
        try:
            raw = await ops.logs(svc, LOG_TAIL)
        except SourceDown as exc:
            b.add("logs", svc, UNTRUSTED, FAILED, error=exc.detail, text="")
            b.add("log_summary", svc, TRUSTED, FAILED, error=exc.detail, text=f"logs of {svc}: not available")
            continue
        parsed = [parse_log_line(x) for x in raw.get("lines", [])]
        counts: dict[str, int] = {}
        statuses: dict[str, int] = {}
        for p in parsed:
            counts[p["level"]] = counts.get(p["level"], 0) + 1
            if p.get("status"):
                statuses[str(p["status"])] = statuses.get(str(p["status"]), 0) + 1
        b.add("log_summary", svc, TRUSTED, OK if parsed else EMPTY, {"levels": counts, "statuses": statuses, "lines": len(parsed)},
              f"last {len(parsed)} log lines of {svc}: levels {json.dumps(counts, sort_keys=True)}, statuses {json.dumps(statuses, sort_keys=True)}")
        bad = [p for p in parsed if p["level"] in ("error", "warning", "unparsed")][-LOG_KEEP:]
        text = "\n".join(f"{p.get('ts') or p['docker_ts']} {p['level']} status={p.get('status')} path={p.get('path', '')} msg={p['msg']}" for p in bad)
        b.add("logs", svc, UNTRUSTED, OK if bad else EMPTY, bad, text)

    if runbook is not None:
        ops_text = "; ".join(f"{a.op}{(' ' + json.dumps(a.params, sort_keys=True)) if a.params else ''} when {a.when}" for a in runbook.ops)
        b.add("runbook", runbook.alert, TRUSTED, OK, runbook, f"runbook {runbook.alert}: {runbook.summary} Allowed: {ops_text}")
    else:
        b.add("runbook", alert.get("alertname", "?"), TRUSTED, EMPTY, None, "no runbook for this alert")
    b.active_color = active
    return b


def render(name: str, data: Any) -> str:
    if name == "flags":
        a = data.get("active", {})
        return f"active color {a.get('color')} ({a.get('version')}) since {a.get('since')}; flags {json.dumps(data.get('flags', {}), sort_keys=True)}"
    if name == "containers":
        parts = []
        for s in data.get("services", []):
            c, p = s.get("container") or {}, s.get("probe") or {}
            parts.append(f"{s['service']}: {c.get('status', 'unknown')} restarts={c.get('restart_count')} oom={c.get('oom_killed')}"
                         + (f" probe={'ok' if p.get('ok') else 'FAIL'} {p.get('status')} {p.get('latency_ms')}ms" if p else "")
                         + (f" container error: {s['container_error']}" if s.get("container_error") else ""))
        return "; ".join(parts)
    if name == "ledger":
        es = data.get("entries", [])
        return "deploy ledger, last 30 min: " + ("; ".join(
            f"#{e.get('id')} {e.get('kind')} by {e.get('actor')} {e.get('from_color', e.get('name', ''))}->{e.get('to_color', e.get('new', ''))} at {e.get('ts')}"
            for e in es) or "no entries")
    if name == "disk":
        folders = data.get("folders") or {}
        # Rotated is the ops API's own flag (the files compress_logs checks for), so the two never disagree.
        rotated = {safe_name(k): sum(1 for f in v or [] if isinstance(f, dict) and f.get("rotated") is True)
                   for k, v in folders.items()}
        parts = [f"log volume {_num(data.get('used_ratio'))} used of {data.get('size_bytes')} bytes",
                 f"rotated files (app.log.<n>, what compress_logs can compress) {json.dumps(rotated, sort_keys=True)}"]
        parts += [f"largest files in {safe_name(k)}: {_largest_files(folders[k], data.get('size_bytes'))}"
                  for k in sorted(folders, key=str)]
        return "; ".join(parts)
    if name == "oplog":
        es = [e for e in data.get("entries", []) if e.get("kind") in ("job_started", "job_finished", "refused")]
        return "ops in the last hour: " + ("; ".join(f"{e.get('kind')} {e.get('op')} {json.dumps(e.get('params', {}), sort_keys=True)} at {e.get('ts')}" for e in es[-12:]) or "none")
    return json.dumps(data)[:500]
