"""The `writable` reading kind in the loader (lane detect-write): declared under `readings:` like `log_count`, TRUSTED,
and read by an impact line. Old files load exactly as before.

Each check names its known-bad ("Known-bad:") in its docstring.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from clockbot.opsapi.agentview import profile_view
from clockbot.profile import load
from clockbot.profile.schema import READING_TRUST
from tests.profile.test_loader_unit import named, refused, write

REPO = Path(__file__).resolve().parents[2]
BASE = """\
version: 1
app: {name: notes}
services:
  web:
    platform: {kind: systemd, unit: notes-web.service}
    health: "http://127.0.0.1:3000/healthz"
readings:
  web.writable_images: {writable: "/srv/app/content/images", user: "appsvc"}
impact:
  - {reading: web.up, op: "==", value: 1}
  - {reading: web.writable_images, op: "==", value: 1}
"""


def test_a_writable_reading_and_its_impact_line_load():
    """Known-bad: the kind absent (the loader refuses the key `writable` as unknown)."""
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        p = load(write(Path(d), BASE))
    r = p.readings["web.writable_images"]
    assert (r.kind, r.trust, r.writable, r.user, r.group, r.unit) == ("writable", "TRUSTED", "/srv/app/content/images",
                                                                       "appsvc", None, "flag")
    assert [c.reading for c in p.impact] == ["web.up", "web.writable_images"]
    assert READING_TRUST["writable"] == "TRUSTED"


def test_the_impact_line_may_carry_for_s_and_the_unit_may_name_a_group(tmp_path):
    text = BASE.replace('user: "appsvc"}', 'user: "appsvc", group: "www-data"}').replace(
        '{reading: web.writable_images, op: "==", value: 1}', '{reading: web.writable_images, op: "==", value: 1, for_s: 120}')
    p = load(write(tmp_path, text))
    assert p.readings["web.writable_images"].group == "www-data" and p.impact[1].for_s == 120


def test_the_agent_view_names_the_kind_and_never_the_folder(tmp_path):
    view = profile_view(load(write(tmp_path, BASE)))
    assert view["readings"]["web.writable_images"] == {"kind": "writable", "trust": "TRUSTED", "service": "web",
                                                       "label": None, "unit": "flag"}
    assert "/srv/app" not in repr(view) and "appsvc" not in repr(view)


@pytest.mark.parametrize("bad,fragment", [
    ('writable: ""', "at least 1 character"),
    ('writable: "content/images"', "absolute path"),
    ('writable: "/srv/../etc"', "`..`"),
    ('writable: "/srv/app/"', "normal form"),
    ('writable: "/"', "not `/`"),
])
def test_a_malformed_folder_is_refused_with_its_line(tmp_path, bad, fragment):
    """`writable.` with no path is the empty-folder case. Known-bad: the folder unchecked (any text loads)."""
    text = BASE.replace('writable: "/srv/app/content/images"', bad)
    reasons = refused(tmp_path, text)
    named(reasons, "readings.web.writable_images.writable", fragment, line=8)


def test_a_writable_reading_needs_its_user(tmp_path):
    text = BASE.replace(', user: "appsvc"', "")
    named(refused(tmp_path, text), "readings.web.writable_images", "needs `user`", line=8)


@pytest.mark.parametrize("user", ['"bad user"', '"a;b"', '""'])
def test_a_user_that_is_not_an_account_name_is_refused(tmp_path, user):
    text = BASE.replace('user: "appsvc"', f"user: {user}")
    assert any(r.path.endswith("web.writable_images.user") and r.line == 8 for r in refused(tmp_path, text))


def test_user_belongs_to_a_writable_reading_only(tmp_path):
    text = BASE.replace('writable: "/srv/app/content/images", user: "appsvc"',
                        'probe: "http://127.0.0.1:3000/x", user: "appsvc"')
    named(refused(tmp_path, text), "readings.web.writable_images", "belong to a writable reading only", line=8)


def test_a_reading_sets_one_kind_only(tmp_path):
    text = BASE.replace('user: "appsvc"}', 'user: "appsvc", probe: "http://127.0.0.1:3000/x"}')
    named(refused(tmp_path, text), "readings.web.writable_images", "exactly one", line=8)


def test_an_impact_line_on_an_undeclared_writable_name_is_refused(tmp_path):
    """The old idea was a name pattern, `writable.<path>`: it is not a reading, because only a declared reading is
    answered by `/v1/readings`. Known-bad: the loader accepting the pattern (every impact reading would then 404)."""
    text = BASE.replace("web.writable_images, op", "writable./srv/app/content/images, op", 1).replace(
        'readings:\n  web.writable_images: {writable: "/srv/app/content/images", user: "appsvc"}\n', "")
    reasons = refused(tmp_path, text)
    assert any(r.path == "impact.1.reading" and "not a reading" in r.message and r.line == 9 for r in reasons), [str(r) for r in reasons]


def test_a_writable_reading_name_cannot_be_a_builtin(tmp_path):
    text = BASE.replace("web.writable_images", "web.up").replace("web.up, op", "web.up, op", 1)
    assert any("built-in" in r.message for r in refused(tmp_path, text))


# ---- old files load as before ------------------------------------------------------------------------------------------
# The two graded setup files live outside the repo (their app names stay out of it): CLOCKBOT_OLD_SETUP_DIR names a folder
# holding B/clockbot.yaml and C/clockbot.yaml. Unset, only the sandbox's file is checked here.
GRADED = Path(os.environ.get("CLOCKBOT_OLD_SETUP_DIR", "/nonexistent-old-setup-dir"))


@pytest.mark.parametrize("path", [GRADED / "B" / "clockbot.yaml", GRADED / "C" / "clockbot.yaml",
                                  REPO / "sandbox" / "clockbot.yaml"], ids=["graded-B", "graded-C", "sandbox"])
def test_the_old_setup_files_load_unchanged(path):
    """The two graded setup files and the sandbox's load, and none has a writable reading. Known-bad: a schema that made
    `user` or `writable` required or changed an old kind (the load is refused, or a reading's kind changes)."""
    if not path.exists():
        pytest.skip("CLOCKBOT_OLD_SETUP_DIR is not set (or has no such file)" if path != REPO / "sandbox" / "clockbot.yaml"
                    else f"{path} is missing")
    p = load(path)
    assert p.services
    assert all(r.kind != "writable" for r in p.readings.values())


def test_an_old_reading_dumps_exactly_as_it_always_did(tmp_path):
    """The three new fields belong to a writable reading only. Known-bad: `writable`, `user` and `group` as None keys in
    the dump of every other reading (a dump compared with an older one then differs)."""
    text = BASE.replace('writable: "/srv/app/content/images", user: "appsvc"', 'log_count: "ERROR"')
    dump = load(write(tmp_path, text)).readings["web.writable_images"].model_dump()
    assert not {"writable", "user", "group"} & set(dump)
    assert set(dump) == {"promql", "probe", "log_count", "log_text", "http_body", "service", "label", "unit"}
    again = load(write(tmp_path, BASE)).readings["web.writable_images"].model_dump()
    assert (again["writable"], again["user"]) == ("/srv/app/content/images", "appsvc")
