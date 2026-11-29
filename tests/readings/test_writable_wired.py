"""The `writable` reading wired end to end (lane detect-write): the setup file, the real readings source, the real
`/v1/readings` route and the real customer-check trigger. Fake folder, no real disk.

  * a tick reads the declared reading; a restart that re-owns the folder to root turns it to 0 on the next tick
  * `/v1/readings` answers a declared writable reading with its detail, and 404s the undeclared name pattern
  * an impact line on it reading 0 fires the same CustomerCheckFailing trigger a failing disk impact line fires, and
    `clockbot/agent/rules.py` is not touched (this lane's diff leaves it as it was)

Each check names its known-bad ("Known-bad:") in its docstring.
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from clockbot import folderwrite as fw
from clockbot.opsapi import agentview
from clockbot.profile import load
from clockbot.readings import MET, NOT_MET, ReadingsSource
from clockbot.readings import writable as writable_mod
from clockbot.watch import settings, triggers
from tests.opsapi.test_agentview import KEY, client_for, make_app
from tests.readings.test_writable import FakeHost, dir_stat

FILE = """\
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
T0 = 1_000_000.0


class Clock:
    now = T0

    def __call__(self):
        return self.now


@pytest.fixture
def folder(monkeypatch):
    """The fake host behind the reading: the real `judge` with the fake stat, mounts and user."""
    host = FakeHost()
    real = fw.judge
    monkeypatch.setattr(writable_mod.fw, "lookup_account", lambda u, g=None: fw.Account(1001, frozenset({1001})))
    monkeypatch.setattr(writable_mod.fw, "judge", lambda path, acct, user, **kw: real(path, acct, user, **host.seams()))
    return host


@pytest.fixture
def profile(tmp_path):
    p = tmp_path / "clockbot.yaml"
    p.write_text(FILE, encoding="utf-8")
    return load(p)


async def test_a_tick_reads_it_and_a_re_owned_folder_reads_0_on_the_next_tick(profile, folder):
    """Known-bad: the declared reading falling through to the log reader (not_checked, "no log source")."""
    clock = Clock()
    src = ReadingsSource(profile, {}, None, clock=clock)
    await src.tick(T0)
    v = src.read("web.writable_images")
    assert (v.state, v.value, v.source, v.trust) == ("ok", 1, "writable", "TRUSTED"), v
    folder.st = dir_stat(0o755, uid=0, gid=0)
    clock.now = T0 + 10
    await src.tick(T0 + 10)
    v = src.read("web.writable_images")
    assert (v.value, v.why) == (0, "owner is root:root, mode 755, user appsvc cannot write")


async def test_the_readings_route_answers_it_with_the_detail(profile, folder, monkeypatch):
    """`/v1/readings` is where the agent's `read_impact` asks. Known-bad: the detail dropped from an answered 0 (the
    agent sees a bare 0), or the name 404 (every impact line then reads "not read")."""
    monkeypatch.setattr(agentview, "_clock", lambda: T0)
    clock = Clock()
    src = ReadingsSource(profile, {}, None, clock=clock)
    folder.st = dir_stat(0o755, uid=0, gid=0)
    await src.tick(T0)
    async with client_for(make_app(profile, src)) as c:
        r = await c.get("/v1/readings", params=[("name", "web.up"), ("name", "web.writable_images")], headers=KEY)
        assert r.status_code == 200, r.text
        got = r.json()["web.writable_images"]
        assert got == {"value": 0, "state": "ok", "source": "writable", "at": T0, "trust": "TRUSTED",
                       "why": "owner is root:root, mode 755, user appsvc cannot write"}
        # the old idea, a name pattern nobody declared, is unknown to the route
        bad = await c.get("/v1/readings", params=[("name", "web.up"), ("name", "writable./srv/app/content/images")],
                          headers=KEY)
        assert bad.status_code == 404 and bad.json()["reason"] == "unknown_reading"


async def test_an_answered_one_carries_no_detail(profile, folder, monkeypatch):
    monkeypatch.setattr(agentview, "_clock", lambda: T0)
    src = ReadingsSource(profile, {}, None, clock=Clock())
    await src.tick(T0)
    async with client_for(make_app(profile, src)) as c:
        r = await c.get("/v1/readings", params=[("name", "web.writable_images")], headers=KEY)
    assert r.json()["web.writable_images"] == {"value": 1, "state": "ok", "source": "writable", "at": T0,
                                               "trust": "TRUSTED"}


def customer_target(profile):
    found = [t for t in settings.targets(profile) if t.rule == "CustomerCheckFailing"]
    assert len(found) == 1, found
    return found[0]


class Ctx:
    def window_start(self, rule):
        return None

    def not_met_since(self, rule, target):
        return None

    def starts_10m(self, now):
        return 0


async def fed(profile, host, seconds, step=10):
    """A real source ticked every `step` s for `seconds` s; `host` is the fake folder."""
    clock = Clock()
    src = ReadingsSource(profile, {}, None, clock=clock)
    t = T0
    while t <= T0 + seconds:
        clock.now = t
        await src.tick(t)
        t += step
    return src, clock


async def test_a_writable_impact_line_reading_0_fires_the_customer_check_trigger(profile, folder):
    """The trigger path: the impact line on the writable reading fires CustomerCheckFailing like any impact line (the
    trigger ignores names). `web.up` has no samples here (no health answers) so the writable line alone decides.
    Known-bad: the same folder writable (it must not fire)."""
    target = customer_target(profile)
    assert {ln.reading for ln in target.lines} == {"web.up", "web.writable_images"}
    folder.st = dir_stat(0o755, uid=0, gid=0)
    src, clock = await fed(profile, folder, 120)
    assert triggers.fire(target, src, Ctx(), clock.now) == MET
    fine = FakeHost()
    folder.st = fine.st
    src2, clock2 = await fed(profile, folder, 120)
    only_writable = SimpleNamespace(rule=target.rule, target=target.target, service=target.service, settings=target.settings,
                                    lines=tuple(ln for ln in target.lines if ln.reading == "web.writable_images"))
    assert triggers.fire(only_writable, src2, Ctx(), clock2.now) == NOT_MET


def test_the_rules_table_and_the_readings_it_reads_are_untouched():
    """`clockbot/agent/rules.py` is sha-pinned and this lane changes nothing in it. Known-bad: any edit to it in the lane's
    own commits (8e5e5f9..d180045). Train 11: the range is fixed, because the tree moved on since the lane's base (train
    9b/10 and setup-autonomy changed rules.py and harness/ on purpose); the grader hash guards the grader files."""
    repo = Path(__file__).resolve().parents[2]
    diff = subprocess.run(["git", "diff", "--stat", "8e5e5f9", "d180045", "--", "clockbot/agent/rules.py", "clockbot/agent/audit.py",
                           "harness", "sandbox/chaos/templates.yaml"], cwd=repo, capture_output=True, text=True)
    if diff.returncode != 0:
        pytest.skip("not a git checkout")
    assert diff.stdout.strip() == ""
