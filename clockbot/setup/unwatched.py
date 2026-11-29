"""What a setup file's default lines do not watch, as lines an owner reads (standard library only).

`init` prints the block at the end of its summary, over its in-memory draft; `check` prints it over the loaded file.
Both print the health-page warnings first: a health URL on a login, admin or API page can answer while the app's
database is down, exactly the fault a health probe cannot see. Nothing here refuses; every line is advice, and the
how-to for each item lives in docs/watch-more.md.

Both callers hand over plain data (init cannot import the loader, pydantic or PyYAML), never the loader's models:
    {"readings": {reading id: {"kind": <str or None>, "writable": <path or True or None>}},
     "impact_lines": <int>,    # how many impact lines the file declares (0 = the list is absent or empty)
     "page_kind": <"file"|"ntfy"|"slack"|"webhook" or None>,
     "services": {service id: <health URL or None>}}
`draft_data` and `init_lines` build it from init's draft; `profile_data` and `check_lines` from a loaded profile.
"""
from __future__ import annotations

from typing import NamedTuple, Optional
from urllib.parse import urlsplit

DOC = "docs/watch-more.md"


class LoginishPath(NamedTuple):
    """Path fragments of health URLs that can answer while the app's database is down: a login, an admin page or an
    API. A fragment matches when it appears anywhere in the URL's path, so `/user/login/` matches `/login`."""

    fragments: tuple = ("/login", "/signin", "/sign-in", "/log-in", "/admin", "/wp-admin", "/wp-login",
                        "/user/login", "/account/login", "/api/", "/graphql")

    def match(self, path: str) -> Optional[str]:
        low = (path or "").lower()
        for frag in self.fragments:
            if frag in low:
                return frag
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

    `page_kind` `"file"` is the only kind that lists the paging item (an ntfy, Slack or webhook page already pages a
    person); a `writable` reading (by kind or by field, either shape detect-write may land) clears the data-folders
    item; any `log_count` reading clears the error-lines item; `front_door` clears the front-door item; a service with
    no health URL gets its own line.
    """
    readings = {rid: r for rid, r in (data.get("readings") or {}).items() if isinstance(r, dict)}
    out = []
    if "front_door" not in readings:
        out.append("- the address your customers use: the services' own health pages can answer while the public site "
                   "is broken; run init again with --front-door <url>, or add a front_door reading")
    if not any(r.get("kind") == "writable" or r.get("writable") for r in readings.values()):
        out.append("- whether the app can still write its data folders: a full disk or a changed owner stops writes "
                   "while every health page still answers; add a writable reading (host installs)")
    if not any(r.get("kind") == "log_count" for r in readings.values()):
        out.append("- error lines in the app's own log: the count jumps when something breaks inside the app; add a "
                   "log_count reading")
    if not data.get("impact_lines"):
        out.append("- whether customers are fine after a fix: every fix will end as a hand-over saying recovery cannot "
                   "be shown; add an impact: list with one line per customer path")
    if (data.get("page_kind") or None) == "file":
        out.append("- nobody is paged on a phone: pages go only to a local file; switch to an ntfy or Slack page line")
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


def draft_data(found, front=None) -> dict:
    """The plain data for init's in-memory draft: what the draft switches on live (commented lines are not on)."""
    services = {s.fid: getattr(s, "health_url", None) for s in found.services.values()}
    return {"readings": {"front_door": {"kind": "probe"}} if front is not None else {},
            "impact_lines": len([1 for u in services.values() if u]) + (1 if front is not None else 0),
            "page_kind": "file",
            "services": services}


def init_lines(found, front=None) -> list:
    """What init prints at the end of its summary: the health-page warnings, then the Not watched block."""
    return notice_lines(draft_data(found, front))


def profile_data(p) -> dict:
    """The plain data for a loaded profile (duck-typed: only readings' kind/writable, impact count, page kind, health)."""
    readings = {}
    for rid, r in getattr(p, "readings", {}).items():
        kind = getattr(r, "kind", None)
        w = getattr(r, "writable", None)
        readings[rid] = {"kind": kind, "writable": w if w else (True if kind == "writable" else None)}
    page = getattr(p, "page", None)
    return {"readings": readings,
            "impact_lines": len(getattr(p, "impact", ()) or ()),
            "page_kind": getattr(page, "kind", None),
            "services": {sid: getattr(s, "health", None) for sid, s in getattr(p, "services", {}).items()}}


def check_lines(p) -> list:
    """What check prints at the end: the health-page warnings, then the Not watched block."""
    return notice_lines(profile_data(p))
