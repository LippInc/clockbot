"""The Not watched list and the health-page warning (detect-notice).

`clockbot/setup/unwatched.py` is standard-library only and works over plain data (H4): `init` feeds it its in-memory
draft, `check` feeds it the loaded file. The planted cases here are the known-bads: an ntfy or webhook page must NOT
be listed as "nobody is paged", `/healthz` and `/` must NOT warn as login pages, junk URLs must never raise, and a
writable reading by kind or by field must clear the data-folders item. Each of those failed the first version of the
check that listed or warned too much (shown RED before the module existed, and re-shown by the planted inputs once
it did).
"""
from __future__ import annotations

from pathlib import Path

import pytest

from clockbot.setup import unwatched
from tests.setup import test_init_docker as T

REPO = Path(__file__).resolve().parents[2]
DOC = "docs/watch-more.md"

# plain data: a file with nothing declared (all six items must fire), and a file with everything (none must)
NONE_DATA = {"readings": {}, "impact_lines": 0, "page_kind": "file", "services": {"web": None}}
FULL_DATA = {"readings": {"front_door": {"kind": "probe"},
                          "web.log_errors": {"kind": "log_count"},
                          "web.data_writes": {"kind": "writable", "writable": "/srv/notes-web/data"}},
             "impact_lines": 2, "page_kind": "ntfy", "services": {"web": "http://web:8000/healthz"}}


def items(lines):
    return [ln for ln in lines if ln.startswith("- ")]


# ---- the module itself is standard library only ---------------------------------------------------------------------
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
        body = "\n".join(unwatched.unwatched_lines({**NONE_DATA, "readings": readings}))
        assert "write its data folders" not in body, readings


def test_an_empty_services_map_lists_five_no_service_item():
    data = {**NONE_DATA, "services": {}}
    assert len(items(unwatched.unwatched_lines(data))) == 5


# ---- the health-page warning ----------------------------------------------------------------------------------------
def test_a_login_health_page_warns_in_the_briefs_words():
    out = unwatched.health_warnings({"web": "http://web:8000/login/"})
    assert out == ["web's health page /login/ may answer while its database is down. "
                   "Watch a page that reads data too: add a probe reading (docs/watch-more.md)."]


@pytest.mark.parametrize("url", ["http://web:8000/healthz", "http://web:8000/", "http://web:8000",
                                 "tcp://db:6379", None, "http://Web:8000/Status"])
def test_plain_health_pages_do_not_warn(url):
    assert unwatched.health_warnings({"web": url}) == []


@pytest.mark.parametrize("url", ["http://web:8000/login/", "http://web:8000/Admin/", "http://web:8000/api/ping",
                                 "http://web:8000/users/sign-in", "http://web:8000/wp-login.php"])
def test_login_admin_and_api_health_pages_warn(url):
    out = unwatched.health_warnings({"web": url})
    assert len(out) == 1 and "may answer while its database is down" in out[0], out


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
    found = Found({"web": S("web", "http://web:8000/wp-admin/health")})
    body = "\n".join(unwatched.init_lines(found))
    assert "web's health page /wp-admin/health may answer while its database is down" in body


# ---- the check (loaded file) side -----------------------------------------------------------------------------------
MINIMAL = """version: 1
app: {name: notes-web}
services:
  web: {platform: {kind: docker, project: notes-web, service: web}, health: "http://web:8000/login/"}
page: {kind: "file", path: "/data/pages-sent.jsonl"}
actions:
  restart_web: {verb: restart, targets: [web], mode: watch}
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
  - {reading: web.log_errors, op: ">", value: 20, for_s: 300}
"""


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
    assert said[-1].startswith("- "), said[-4:]


# ---- end to end over init's own fakes -------------------------------------------------------------------------------
HEALTH = T.Fetch({"http://127.0.0.1:8080/healthz": 200})


def test_the_docker_summary_ends_with_the_not_watched_list(tmp_path):
    code, text, said, *_ = T.run_init(tmp_path, T.load_fixture("notes"), HEALTH, None, args=(),
                                      out_name="clockbot.yaml")
    assert code == 0
    assert "Not watched" in "\n".join(said)
    assert items(said), said[-8:]
    assert "Not watched" not in text            # the list is printed, never written into the drafted file
