"""The Not watched list and the health-page warning (detect-notice).

`clockbot/setup/unwatched.py` is standard-library only and works over plain data (H4): `init` feeds it its in-memory
draft, `check` feeds it the loaded file. The planted cases here are the known-bads: an ntfy or webhook page must NOT
be listed as "nobody is paged", `/healthz` and `/` must NOT warn as login pages, junk URLs must never raise, and a
writable reading by kind or by field must clear the data-folders item. Each of those failed the first version of the
check that listed or warned too much (shown RED before the module existed, and re-shown by the planted inputs once
it did). Fix run 1 adds known-bads of its own: a declared reading that no impact line reads must stay listed, a
missing page line must list the paging item, `/api/health` must not warn while `/users/sign_in` must, the Docker
list must not offer the host-only writable reading, and `init_lines` must take the draft's writable state.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from clockbot.setup import unwatched
from tests.setup import test_init_docker as T

REPO = Path(__file__).resolve().parents[2]
DOC = "docs/watch-more.md"

# plain data: a file with nothing declared (all six items must fire), and a file with everything (none must)
NONE_DATA = {"readings": {}, "impact_lines": 0, "impact_reads": (), "page_kind": "file", "services": {"web": None}}
FULL_DATA = {"readings": {"front_door": {"kind": "probe"},
                          "web.log_errors": {"kind": "log_count"},
                          "web.data_writes": {"kind": "writable", "writable": "/srv/notes-web/data"}},
             "impact_lines": 2, "impact_reads": ("front_door", "web.log_errors", "web.data_writes"),
             "page_kind": "ntfy", "services": {"web": "http://web:8000/healthz"}}


def items(lines):
    return [ln for ln in lines if ln.startswith("- ")]


# ---- the module itself is standard library only ----------------------------------------------------------------------
def test_the_module_imports_only_the_standard_library():
    import sys
    roots = {n.split(".")[0] for n in T._import_names(REPO / "clockbot" / "setup" / "unwatched.py")}
    assert roots <= set(sys.stdlib_module_names) | {"__future__"}, roots


# ---- the Not watched list, over plain data --------------------------------------------------------------------------
def test_a_file_with_none_of_the_readings_lists_all_six():
    lines = unwatched.unwatched_lines(NONE_DATA)
    assert lines[0].startswith("Not watched") and DOC in lines[0]
    body = "\n".join(lines)
    assert "the address your customers use" in body
    assert "whether the app can still write its data folders" in body
    assert "error lines in the app's own log" in body
    assert "recovery cannot be shown" in body
    assert "nobody is paged on a phone" in body
    assert "web: only whether it runs, not whether it answers" in body
    assert len(items(lines)) == 6, lines


def test_a_file_with_everything_lists_nothing():
    assert unwatched.unwatched_lines(FULL_DATA) == ["Nothing on the usual list is unwatched."]


def test_a_full_file_still_lists_nothing_when_a_health_page_is_loginish():
    # the warning is separate from the block: a login-ish health page does not put the service back on the list
    data = {**FULL_DATA, "services": {"web": "http://web:8000/login/"}}
    assert unwatched.unwatched_lines(data) == ["Nothing on the usual list is unwatched."]


def test_an_ntfy_or_webhook_page_is_not_listed_as_unpaged():
    for kind in ("ntfy", "webhook", "slack"):
        body = "\n".join(unwatched.unwatched_lines({**NONE_DATA, "page_kind": kind}))
        assert "nobody is paged" not in body, kind


def test_a_writable_reading_counts_by_kind_or_by_field():
    for readings in ({"w.data": {"kind": "writable"}}, {"w.data": {"kind": "probe", "writable": "/srv/data"}}):
        data = {**NONE_DATA, "readings": readings, "impact_reads": ("w.data",)}
        body = "\n".join(unwatched.unwatched_lines(data))
        assert "write its data folders" not in body, readings


def test_an_empty_services_map_lists_five_no_service_item():
    data = {**NONE_DATA, "services": {}}
    assert len(items(unwatched.unwatched_lines(data))) == 5


# ---- fix run 1 (MED-3): a declared reading that nothing reads stays listed -------------------------------------------
def test_a_declared_reading_no_impact_line_reads_stays_listed():
    # a reading no impact line names never fires CustomerCheckFailing, so declaring it alone watches nothing
    readings = {"front_door": {"kind": "probe"}, "web.log_errors": {"kind": "log_count"}}
    data = {**NONE_DATA, "readings": readings, "impact_lines": 2}
    body = "\n".join(unwatched.unwatched_lines(data))
    assert "the address your customers use" in body
    assert "error lines in the app's own log" in body


def test_an_impact_line_that_reads_the_reading_clears_the_item():
    readings = {"front_door": {"kind": "probe"}, "web.log_errors": {"kind": "log_count"}}
    data = {**NONE_DATA, "readings": readings, "impact_lines": 2,
            "impact_reads": ("front_door", "web.log_errors")}
    body = "\n".join(unwatched.unwatched_lines(data))
    assert "the address your customers use" not in body
    assert "error lines in the app's own log" not in body


def test_a_writable_reading_also_needs_an_impact_line_that_reads_it():
    readings = {"web.data_writes": {"kind": "writable", "writable": "/srv/data"}}
    data = {**NONE_DATA, "readings": readings}
    assert "write its data folders" in "\n".join(unwatched.unwatched_lines(data))
    data = {**NONE_DATA, "readings": readings, "impact_reads": ("web.data_writes",)}
    assert "write its data folders" not in "\n".join(unwatched.unwatched_lines(data))


# ---- fix run 1 (LOW-1): a missing page line is the worst case ---------------------------------------------------------
def test_a_missing_page_line_lists_the_paging_item():
    body = "\n".join(unwatched.unwatched_lines({**NONE_DATA, "page_kind": None}))
    assert "nobody is paged on a phone" in body
    assert "no page line" in body


# ---- fix run 1 (LOW-5): the Docker list must not offer the host-only writable reading --------------------------------
def test_on_docker_the_data_folders_item_names_the_docker_route():
    body = "\n".join(unwatched.unwatched_lines({**NONE_DATA, "docker": True}))
    assert "host-only" in body and "disk space" in body, body
    assert "(host installs)" not in body
    body = "\n".join(unwatched.unwatched_lines(NONE_DATA))
    assert "(host installs)" in body


# ---- the health-page warning ----------------------------------------------------------------------------------------
def test_a_login_health_page_warns_in_the_briefs_words():
    out = unwatched.health_warnings({"web": "http://web:8000/login/"})
    assert out == ["web's health page /login/ may answer while its database is down. "
                   "Watch a page that reads data too: add a probe reading (docs/watch-more.md)."]


@pytest.mark.parametrize("url", ["http://web:8000/healthz", "http://web:8000/", "http://web:8000",
                                 "tcp://db:6379", None, "http://Web:8000/Status",
                                 "http://web:8000/api/health", "http://web:8000/loginhealth",
                                 "http://web:8000/wp-admin/health"])
def test_plain_health_pages_do_not_warn(url):
    assert unwatched.health_warnings({"web": url}) == []


@pytest.mark.parametrize("url", ["http://web:8000/api/status.json", "http://web:8000/api/health.json",
                                 "http://web:8000/admin/ping.php"])
def test_a_health_word_before_a_file_extension_is_a_health_page(url):
    # lead, xr L53: a '.' ends a segment for the health words too, the same rule the fragments use
    assert unwatched.health_warnings({"web": url}) == []


@pytest.mark.parametrize("url", ["http://web:8000/login/", "http://web:8000/Admin/", "http://web:8000/wp-login.php",
                                 "http://web:8000/users/sign-in", "http://web:8000/users/sign_in",
                                 "http://web:8000/session/new", "http://web:8000/log_in"])
def test_login_admin_and_api_health_pages_warn(url):
    out = unwatched.health_warnings({"web": url})
    assert len(out) == 1 and "may answer while its database is down" in out[0], out


WARN_TABLE = [
    # the review's table (LOW-2): a purpose-built health endpoint never warns, a login or admin path always does
    ("http://web:8000/healthz", False), ("http://web:8000/health", False), ("http://web:8000/", False),
    ("http://web:8000", False), ("http://web:8000/status", False), ("http://web:8000/ping", False),
    ("http://web:8000/readyz", False), ("http://web:8000/livez", False), ("http://web:8000/-/healthy", False),
    ("http://web:8000/metrics", False), ("http://web:8000/api/health", False),
    ("http://web:8000/api/v1/health", False), ("http://web:8000/api/healthz", False),
    ("http://web:8000/api/status", False), ("http://web:8000/api/ping", False),
    ("http://web:8000/api/v4/system/ping", False), ("http://web:8000/loginhealth", False),
    ("http://web:8000/admin-health", False), ("http://web:8000/administrator/health", False),
    ("http://web:8000/status/admin", False), ("http://web:8000/wp-admin/health", False),
    # fix run 2 (LOW-B): health words with extensions or prefixes, right at 0a39e88, went silent at 930efe1
    ("http://web:8000/healthcheck", False), ("http://web:8000/heartbeat", False),
    ("http://web:8000/api/healthcheck", False), ("http://web:8000/api/v1/healthcheck", False),
    ("http://web:8000/api/health-check", False), ("http://web:8000/api/heartbeat", False),
    ("http://web:8000/login", True), ("http://web:8000/login/", True), ("http://web:8000/signin", True),
    ("http://web:8000/admin", True), ("http://web:8000/Admin/", True), ("http://web:8000/wp-admin/", True),
    ("http://web:8000/user/login", True), ("http://web:8000/api/", True), ("http://web:8000/api/posts", True),
    ("http://web:8000/wp-login.php", True), ("http://web:8000/accounts/login/", True),
    ("http://web:8000/auth/login", True), ("http://web:8000/users/sign_in", True),
    ("http://web:8000/users/sign-in", True), ("http://web:8000/log_in", True),
    ("http://web:8000/session/new", True),
    # fix run 2 (LOW-B): login and admin pages with a file extension warned at 0a39e88, went silent at 930efe1
    ("http://web:8000/login.php", True), ("http://web:8000/login.html", True),
    ("http://web:8000/admin.php", True), ("http://web:8000/signin.aspx", True),
    ("http://web:8000/administrator/", True), ("http://web:8000/administrator/index.php", True),
    ("http://web:8000/index.php/login", True),
]


@pytest.mark.parametrize("url, warn", WARN_TABLE,
                         ids=[u.split(":8000", 1)[1] or "/" for u, _ in WARN_TABLE])
def test_the_reviewers_warning_table(url, warn):
    # /loginhealth and /admin-health are neither (substring matches warned on them); boundaries fix that
    out = unwatched.health_warnings({"web": url})
    assert bool(out) == warn, (url, out)


def test_a_junk_url_never_raises_and_never_refuses():
    assert unwatched.health_warnings({"web": "not a url", "db": "http://[::1", "x": "", "y": "tcp://"}) == []


# ---- the init (draft) side ------------------------------------------------------------------------------------------
class S:
    def __init__(self, fid, health_url=None):
        self.fid, self.health_url = fid, health_url


class Found:
    def __init__(self, services, front=None):
        self.services, self.front = services, front


def test_a_draft_with_no_health_and_no_front_lists_all_six():
    found = Found({"web": S("web")})
    assert len(items(unwatched.init_lines(found))) == 6


def test_a_draft_with_health_lists_five_the_impact_list_is_already_on():
    found = Found({"web": S("web", "http://web:8000/healthz"), "db": S("db")})
    lines = unwatched.init_lines(found)
    assert len(items(lines)) == 5, lines
    assert "recovery cannot be shown" not in "\n".join(lines)


def test_a_draft_with_a_front_door_drops_the_front_door_item():
    found = Found({"web": S("web", "http://web:8000/healthz")}, front=object())
    body = "\n".join(unwatched.init_lines(found, found.front))
    assert "the address your customers use" not in body
    assert len(items(unwatched.init_lines(found, found.front))) == 3, body   # writable, log_count, page


def test_the_docker_summary_warns_on_a_loginish_health_page():
    found = Found({"web": S("web", "http://web:8000/wp-admin/")})
    body = "\n".join(unwatched.init_lines(found))
    assert "web's health page /wp-admin/ may answer while its database is down" in body


# ---- fix run 1 (MED-2): init_lines takes the draft's writable state --------------------------------------------------
def test_init_lines_takes_writable_on_and_drops_the_data_folders_item():
    found = Found({"web": S("web")})
    assert "write its data folders" in "\n".join(unwatched.init_lines(found))
    body = "\n".join(unwatched.init_lines(found, writable_on=("web.data_writes",)))
    assert "write its data folders" not in body, body


def test_init_lines_writable_on_true_drops_it_too():
    found = Found({"web": S("web")})
    body = "\n".join(unwatched.init_lines(found, front=None, writable_on=True))
    assert "write its data folders" not in body, body


# ---- fix run 1 (MED-3): the plain data names what the impact and recovery lines read ---------------------------------
class _R:
    kind = "probe"
    writable = None


class _Ln:
    def __init__(self, reading):
        self.reading = reading


class _Plat:
    def __init__(self, kind):
        self.kind = kind


class _Svc:
    def __init__(self, kind, health=None):
        self.platform, self.health = _Plat(kind), health


class _P:
    readings = {"front_door": _R()}
    impact = ()
    recovery = {"ServiceDown": [_Ln("front_door")]}
    page = None
    services = {}


class _P2:
    readings, impact, recovery, page = {}, (), {}, None

    def __init__(self, services):
        self.services = services


def test_profile_data_names_the_readings_the_impact_lines_read(tmp_path):
    from clockbot.profile import load
    p = tmp_path / "clockbot.yaml"
    p.write_text(FULL_LOADABLE_YAML, encoding="utf-8")
    assert set(unwatched.profile_data(load(str(p)))["impact_reads"]) == {"front_door", "web.log_errors"}
    # LOW-A (fix run 2): a recovery-only read is not an impact read (_P has impact = (), recovery reading front_door)
    assert unwatched.profile_data(_P())["impact_reads"] == set()


def test_profile_data_says_whether_the_app_is_docker():
    assert unwatched.profile_data(_P2({"web": _Svc("docker", "http://web:8000/healthz")}))["docker"] is True
    assert unwatched.profile_data(_P2({"web": _Svc("systemd")}))["docker"] is False


# ---- fix run 1 (LOW-6): the skeleton summary prints the list too ------------------------------------------------------
def test_the_skeleton_summary_prints_the_not_watched_list():
    from clockbot.setup.init_docker import skeleton_summary
    lines = skeleton_summary("no Compose app is running here", "clockbot.yaml", "wrote clockbot.yaml")
    assert "Not watched" in "\n".join(lines)
    assert items(lines), lines[-8:]


def test_the_skeleton_summary_with_a_front_door_keeps_the_front_door_off_the_list():
    from clockbot.setup.init_docker import Front, skeleton_summary
    front = Front("https://site.example/", True, "answered 200", "")
    lines = skeleton_summary("no Compose app is running here", "clockbot.yaml", "wrote clockbot.yaml", front=front)
    body = "\n".join(lines)
    assert "Not watched" in body
    assert "the address your customers use" not in body


# ---- the check (loaded file) side -----------------------------------------------------------------------------------
MINIMAL = """version: 1
app: {name: notes-web}
services:
  web: {platform: {kind: docker, project: notes-web, service: web}, health: "http://web:8000/login/"}
page: {kind: "file", path: "/data/pages-sent.jsonl"}
actions:
  restart_web: {verb: restart, targets: [web], mode: watch}
"""

# the same file without the writable reading: loads on this branch too (FULL_YAML needs detect-write's fields)
FULL_LOADABLE_YAML = """version: 1
app: {name: notes-web}
services:
  web: {platform: {kind: docker, project: notes-web, service: web}, health: "http://web:8000/healthz", logs: docker}
page: {kind: "ntfy", url_env: "NTFY_URL"}
readings:
  front_door: {probe: "http://web:8000/", follow: true, samples: 2, fail_min: 2, label: "the front door"}
  web.log_errors: {log_count: " ERROR ", label: "error lines in the web log"}
impact:
  - {reading: front_door, op: "==", value: 1}
  - {reading: web.log_errors, op: "<", value: 20, for_s: 300}
"""

FULL_YAML = """version: 1
app: {name: notes-web}
services:
  web: {platform: {kind: docker, project: notes-web, service: web}, health: "http://web:8000/healthz", logs: docker}
page: {kind: "ntfy", url_env: "NTFY_URL"}
readings:
  front_door: {probe: "http://web:8000/", follow: true, samples: 2, fail_min: 2, label: "the front door"}
  web.log_errors: {log_count: " ERROR ", label: "error lines in the web log"}
  web.data_writes: {writable: "/data", user: "root"}
impact:
  - {reading: front_door, op: "==", value: 1}
  - {reading: web.log_errors, op: "<", value: 20, for_s: 300}
  - {reading: web.data_writes, op: "==", value: 1}
"""


# ---- fix run 2 (LOW-A): only an impact line clears an item -----------------------------------------------------------
RECOVERY_ONLY_YAML = """version: 1
app: {name: notes-web}
services:
  web: {platform: {kind: systemd, unit: notes-web.service}, health: "http://web:8000/healthz", logs: systemd}
page: {kind: "ntfy", url_env: "NTFY_URL"}
readings:
  front_door: {probe: "http://web:8000/", follow: true, samples: 2, fail_min: 2, label: "the front door"}
impact:
  - {reading: web.up, op: "==", value: 1}
recovery:
  ServiceDown:
    - {reading: front_door, op: "==", value: 1}
"""

IMPACT_READS_FRONT_YAML = RECOVERY_ONLY_YAML.replace(
    'impact:\n  - {reading: web.up, op: "==", value: 1}\nrecovery:\n  ServiceDown:\n'
    '    - {reading: front_door, op: "==", value: 1}\n',
    'impact:\n  - {reading: web.up, op: "==", value: 1}\n  - {reading: front_door, op: "==", value: 1}\n')


def test_only_an_impact_line_clears_an_item_a_recovery_only_read_does_not(tmp_path):
    # CustomerCheckFailing iterates the impact lines only (watch/settings.py builds its targets from
    # profile.impact), so a reading only a `recovery:` line reads never pages and must not clear its item.
    from clockbot.profile import load
    p = tmp_path / "clockbot.yaml"
    p.write_text(RECOVERY_ONLY_YAML, encoding="utf-8")
    body = "\n".join(unwatched.check_lines(load(str(p))))
    assert "the address your customers use" in body, "front item cleared by a recovery-only read"
    q = tmp_path / "clockbot2.yaml"
    q.write_text(IMPACT_READS_FRONT_YAML, encoding="utf-8")
    assert "the address your customers use" not in "\n".join(unwatched.check_lines(load(str(q))))


def test_check_lines_over_a_loaded_file(tmp_path):
    from clockbot.profile import load
    p = tmp_path / "clockbot.yaml"
    p.write_text(MINIMAL, encoding="utf-8")
    lines = unwatched.check_lines(load(str(p)))
    body = "\n".join(lines)
    assert "web's health page /login/ may answer while its database is down" in body
    assert "the address your customers use" in body
    assert "whether the app can still write its data folders" in body
    assert "error lines in the app's own log" in body
    assert "recovery cannot be shown" in body
    assert "nobody is paged on a phone" in body
    assert items(lines), lines


def test_a_full_loaded_file_lists_nothing(tmp_path):
    from clockbot.profile.schema import Reading
    if not {"writable", "user"} <= set(Reading.model_fields):
        pytest.skip("the writable reading is not on this branch yet (detect-write adds it)")
    from clockbot.profile import load
    p = tmp_path / "clockbot.yaml"
    p.write_text(FULL_YAML, encoding="utf-8")
    lines = unwatched.check_lines(load(str(p)))
    assert lines[-1] == "Nothing on the usual list is unwatched.", lines


def test_check_prints_the_warning_and_the_list_at_the_end(tmp_path):
    from clockbot.setup import check as C
    p = tmp_path / "clockbot.yaml"
    p.write_text(MINIMAL, encoding="utf-8")
    said: list = []
    code = C.main([str(p)], say=said.append)
    assert code == 0
    assert "Not watched" in "\n".join(said)
    # train10: main's check ends with its `check --live` pointer (test_check_small_lines); the Not watched list is the
    # last block before it, after the rule and action lines
    live = max(i for i, ln in enumerate(said) if "check --live" in ln)
    assert live == len(said) - 1 and said[live - 1] == "", said[-4:]
    assert said[live - 2].startswith("- "), said[-4:]
    head = max(i for i, ln in enumerate(said) if ln.startswith("Not watched"))
    assert all(ln.startswith("- ") for ln in said[head + 1:live - 1]), said[head:]


# ---- end to end over init's own fakes -------------------------------------------------------------------------------
HEALTH = T.Fetch({"http://127.0.0.1:8080/healthz": 200})


def test_the_docker_summary_ends_with_the_not_watched_list(tmp_path):
    code, text, said, *_ = T.run_init(tmp_path, T.load_fixture("notes"), HEALTH, None, args=(),
                                      out_name="clockbot.yaml")
    assert code == 0
    assert "Not watched" in "\n".join(said)
    assert items(said), said[-8:]
    assert "Not watched" not in text            # the list is printed, never written into the drafted file
