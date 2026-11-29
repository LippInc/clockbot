"""What a setup file's default lines do not watch, as lines an owner reads (standard library only).

`init` prints the block at the end of its summary, over its in-memory draft; `check` prints it over the loaded file.
Both print the health-page warnings first: a health URL on a login, admin or API page can answer while the app's
database is down, exactly the fault a health probe cannot see. Nothing here refuses; every line is advice, and the
how-to for each item lives in docs/watch-more.md.

Both callers hand over plain data (init cannot import the loader, pydantic or PyYAML), never the loader's models:
    {"readings": {reading id: {"kind": <str or None>, "writable": <path or True or None>}},
     "impact_lines": <int>,    # how many impact lines the file declares (0 = the list is absent or empty)
     "impact_reads": <ids the impact lines name>,
     "page_kind": <"file"|"ntfy"|"slack"|"webhook" or None>,   # None = the file has no page line at all
     "docker": <bool>,         # a Docker app: the data-folders item names the disk route instead
     "services": {service id: <health URL or None>}}
`draft_data` and `init_lines` build it from init's draft; `profile_data` and `check_lines` from a loaded profile.

An item clears only when the file declares a reading of that kind AND an impact line reads it: CustomerCheckFailing
iterates the impact lines only, so a reading nothing impact-named reads (declared alone, or read by a recovery line
only) never fires, and declaring it alone watches nothing.
"""
from __future__ import annotations

from typing import NamedTuple, Optional
from urllib.parse import urlsplit

DOC = "docs/watch-more.md"

# a path segment with one of these words is a purpose-built health endpoint (`/api/health`, `/status/ping`), never
# a login page, even when the rest of the path is an admin area; a segment that starts with `health` or is
# `heartbeat` counts too (`/healthcheck`, `/health-check`, `/api/heartbeat`, `/health.json`)
HEALTH_WORDS = ("health", "healthz", "livez", "readyz", "ping", "status", "ready", "alive")


def _is_health_word(seg: str) -> bool:
    return seg in HEALTH_WORDS or seg.startswith("health") or seg == "heartbeat"


class LoginishPath(NamedTuple):
    """Path fragments of health URLs that can answer while the app's database is down: a login, an admin page or an
    API. A fragment matches whole path segments at a boundary (`/user/login/` matches `login`; `/loginhealth` and
    `/admin-health` match nothing), where a `/` or a `.` ends a segment (so `/login.php` matches, `/api/v1.2` does
    not extend a match), and a path that names a health word in any segment never matches."""

    fragments: tuple = ("/login", "/signin", "/sign-in", "/sign_in", "/log-in", "/log_in", "/admin", "/administrator",
                        "/wp-admin", "/wp-login.php", "/user/login", "/account/login", "/session", "/api", "/graphql")

    def match(self, path: str) -> Optional[str]:
        low = (path or "").lower()
        if any(_is_health_word(seg) for seg in low.replace(".", "/").split("/")):   # a "." ends a segment here too
            return None
        for frag in self.fragments:
            start = 0
            while True:
                i = low.find(frag, start)
                if i == -1:
                    break
                after = i + len(frag)
                if after == len(low) or low[after] in "/.":   # the fragment ends at a segment boundary
                    return frag
                start = i + 1
        return None


LOGINISH = LoginishPath()


def login_path(url) -> Optional[str]:
    """The first login/admin/API fragment in `url`'s path, or None (tcp:// has no path; junk never raises)."""
    if not url:
        return None
    try:
        path = urlsplit(str(url)).path
    except ValueError:
        return None
    return LOGINISH.match(path)


def health_warnings(services: dict) -> list:
    """One line per service whose health URL points at a login, admin or API page. A warning, never a refusal."""
    out = []
    for sid, url in (services or {}).items():
        if not url:
            continue
        try:
            path = urlsplit(str(url)).path
        except ValueError:
            continue
        if LOGINISH.match(path):
            out.append(f"{sid}'s health page {path} may answer while its database is down. Watch a page that reads "
                       f"data too: add a probe reading ({DOC}).")
    return out


def unwatched_lines(data: dict) -> list:
    """The Not watched block: what the file's default lines do not see, one plain line per item, with the fix.

    An item clears only when the file declares a reading of that kind AND `impact_reads` names it (a reading nothing
    reads never fires CustomerCheckFailing). `page_kind` `"file"`, or no page line at all, lists the paging item (an
    ntfy, Slack or webhook page already pages a person); on a Docker app (`"docker": True`) the data-folders item
    names the disk route, because a writable reading is host-only; a service with no health URL gets its own line.
    """
    readings = {rid: r for rid, r in (data.get("readings") or {}).items() if isinstance(r, dict)}
    reads = {str(x) for x in (data.get("impact_reads") or ())}
    out = []
    if not ("front_door" in readings and "front_door" in reads):
        out.append("- the address your customers use: the services' own health pages can answer while the public site "
                   "is broken; run init again with --front-door <url>, or add a front_door reading")
    writable = [rid for rid, r in readings.items() if r.get("kind") == "writable" or r.get("writable")]
    if not any(rid in reads for rid in writable):
        if data.get("docker"):
            out.append("- whether the app can still write its data folders: a full disk or a changed owner stops "
                       "writes while every health page still answers; a writable reading is host-only (on Docker, "
                       "watch the disk space of the volume that holds the folder instead)")
        else:
            out.append("- whether the app can still write its data folders: a full disk or a changed owner stops "
                       "writes while every health page still answers; add a writable reading (host installs)")
    log_counts = [rid for rid, r in readings.items() if r.get("kind") == "log_count"]
    if not any(rid in reads for rid in log_counts):
        out.append("- error lines in the app's own log: the count jumps when something breaks inside the app; add a "
                   "log_count reading")
    if not data.get("impact_lines"):
        out.append("- whether customers are fine after a fix: every fix will end as a hand-over saying recovery cannot "
                   "be shown; add an impact: list with one line per customer path")
    if data.get("page_kind") in ("file", None):
        out.append("- nobody is paged on a phone: the file has no page line, or pages go only to a local file; "
                   "switch to an ntfy or Slack page line")
    for sid, url in (data.get("services") or {}).items():
        if not url:
            out.append(f"- {sid}: only whether it runs, not whether it answers; write a health: URL for it")
    if not out:
        return ["Nothing on the usual list is unwatched."]
    return [f"Not watched (what the file's default lines do not see; how to add each: {DOC}):"] + out


def notice_lines(data: dict) -> list:
    """The health-page warnings, then the Not watched block (a blank line first, and one between the blocks)."""
    warn = health_warnings(data.get("services") or {})
    out = [""]
    out += warn
    if warn:
        out.append("")
    out += unwatched_lines(data)
    return out


def _on_ids(writable_on) -> list:
    """The reading ids `writable_on` names: an empty thing names none, True means only that they are on."""
    if not writable_on:
        return []
    if writable_on is True:
        return ["writable"]
    if isinstance(writable_on, str):
        return [writable_on]
    return [str(rid) for rid in writable_on]


def draft_data(found=None, front=None, writable_on=(), docker=False) -> dict:
    """The plain data for init's in-memory draft: what the draft switches on live (commented lines are not on).

    `writable_on`: the ids of the writable readings the draft switched on (True when only their being on is known);
    the draft writes each one's impact line with it, so they count as declared and read. `found=None` (the skeleton,
    no app read) sees no services. `docker`: the Docker install."""
    services = {s.fid: getattr(s, "health_url", None) for s in getattr(found, "services", {}).values()}
    on = _on_ids(writable_on)
    readings = {}
    if front is not None:
        readings["front_door"] = {"kind": "probe"}
    readings.update({rid: {"kind": "writable", "writable": True} for rid in on})
    reads = {f"{fid}.up" for fid, u in services.items() if u} | set(on)
    if front is not None:
        reads.add("front_door")
    return {"readings": readings,
            "impact_lines": len([1 for u in services.values() if u]) + (1 if front is not None else 0) + len(on),
            "impact_reads": reads,
            "page_kind": "file",
            "docker": docker,
            "services": services}


def init_lines(found=None, front=None, writable_on=(), docker=False) -> list:
    """What init prints at the end of its summary: the health-page warnings, then the Not watched block.

    `writable_on`: the writable readings the draft switched on; the train passes them once detect-write lands (its
    draft writes an impact line with each). `docker=True` from the Docker install."""
    return notice_lines(draft_data(found, front, writable_on, docker))


def _reads(lines) -> set:
    """The reading ids a list of impact/recovery lines names (never raises on junk)."""
    return {str(x) for x in (getattr(ln, "reading", None) for ln in (lines or ())) if x is not None}


def profile_data(p) -> dict:
    """The plain data for a loaded profile (duck-typed: only readings' kind/writable, the impact lines' reading
    names, the impact count, the page kind, the platforms' kinds, health)."""
    readings = {}
    for rid, r in getattr(p, "readings", {}).items():
        kind = getattr(r, "kind", None)
        w = getattr(r, "writable", None)
        readings[rid] = {"kind": kind, "writable": w if w else (True if kind == "writable" else None)}
    reads = _reads(getattr(p, "impact", ()))   # impact lines only: a reading a recovery line reads never pages
    services = getattr(p, "services", {}) or {}
    kinds = {getattr(getattr(s, "platform", None), "kind", None) for s in services.values()}
    page = getattr(p, "page", None)
    return {"readings": readings,
            "impact_lines": len(getattr(p, "impact", ()) or ()),
            "impact_reads": reads,
            "page_kind": getattr(page, "kind", None),
            "docker": bool(kinds) and kinds <= {"docker"},
            "services": {sid: getattr(s, "health", None) for sid, s in services.items()}}


def check_lines(p) -> list:
    """What check prints at the end: the health-page warnings, then the Not watched block."""
    return notice_lines(profile_data(p))
