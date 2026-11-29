"""Train 4, log tail wiring: both launchers hand the readings source the log tail of the profile (`log_tail_for`), so a
service with `logs: docker` gets its lines through its driver; and a restart asks the driver to resolve for `restart`
(only a driver whose `resolve` takes `verb`)."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from clockbot.opsapi import launch, verbs
from clockbot.profile import load
from clockbot.readings.logs import FileLogTail, RoutedLogTail

FILE = """\
version: 1
app: {name: notes, description: "notes app"}
services:
  web: {platform: {kind: docker, project: notes, service: web}, health: "http://web:8000/healthz", stateless: true, logs: docker}
  db: {platform: {kind: docker, project: notes, service: db}, health: "http://db:5432/", logs: none}
actions:
  restart_web: {verb: restart, targets: [web], mode: watch, budget: 2/h}
"""


class FakeDocker:
    def __init__(self):
        self.calls = []

    async def logs_window(self, service, *, tail, max_lines, since=None, max_bytes=None):
        self.calls.append(service)
        return ["a line from the fake driver"], False


def _path(tmp_path):
    p = tmp_path / "clockbot.yaml"
    p.write_text(FILE, encoding="utf-8", newline="\n")
    return str(p)


def _build_with(module, tmp_path, monkeypatch):
    drv = FakeDocker()
    monkeypatch.setattr(module, "drivers_for", lambda profile, env, **kw: {"docker": drv})
    seen = {}
    env = {"CLOCKBOT_PROFILE": _path(tmp_path)}
    module.build(env, http=httpx.AsyncClient(), create=lambda **kw: seen.update(kw) or "app")
    return seen["readings"], drv


def _both():
    from sandbox.demo import opsapi as demo
    return [pytest.param(launch, id="product"), pytest.param(demo, id="sandbox")]


@pytest.mark.parametrize("module", _both())
def test_the_launchers_source_returns_log_lines_through_the_driver(module, tmp_path, monkeypatch):
    readings, drv = _build_with(module, tmp_path, monkeypatch)
    assert isinstance(readings.log_tail, RoutedLogTail) and not isinstance(readings.log_tail, FileLogTail)
    lines = asyncio.run(readings.log_tail.lines("web", 0.0))
    assert lines == ["a line from the fake driver"]
    assert len(drv.calls) == 1 and drv.calls[0].platform.service == "web"


# ---- a restart resolves for the restart verb ---------------------------------------------------------------------
class TakesVerb:
    def __init__(self):
        self.seen = []

    async def resolve(self, service, verb=None):
        self.seen.append(verb)
        return "web-1"


class NoVerb:
    def __init__(self):
        self.seen = []

    async def resolve(self, service):
        self.seen.append("called")
        return "web-1"


def _env(driver, tmp_path):
    profile = load(_path(tmp_path))
    return SimpleNamespace(driver_for=lambda sid: driver, profile=profile)


def test_a_restart_resolves_with_the_restart_verb_for_a_driver_that_takes_it(tmp_path):
    drv = TakesVerb()
    target, check = asyncio.run(verbs._resolve(_env(drv, tmp_path), "web", "restart"))
    assert target == "web-1" and drv.seen == ["restart"]


def test_a_driver_without_a_verb_parameter_is_called_as_before(tmp_path):
    drv = NoVerb()
    target, check = asyncio.run(verbs._resolve(_env(drv, tmp_path), "web", "restart"))
    assert target == "web-1" and drv.seen == ["called"]


def test_the_other_verbs_do_not_pass_a_verb(tmp_path):
    drv = TakesVerb()
    asyncio.run(verbs._resolve(_env(drv, tmp_path), "web"))
    assert drv.seen == [None]


def test_the_restart_template_resolves_for_restart(tmp_path, monkeypatch):
    seen = []

    async def fake(env, service, verb=None):
        seen.append((service, verb))
        raise RuntimeError("stop here")
    monkeypatch.setattr(verbs, "_resolve", fake)
    with pytest.raises(RuntimeError):
        asyncio.run(verbs.restart(_env(None, tmp_path), SimpleNamespace(service_of=lambda p: "web"), {}))
    assert seen == [("web", "restart")]
