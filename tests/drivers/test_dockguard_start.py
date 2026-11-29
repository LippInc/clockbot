"""G11: the socket-proxy rule allows `POST /containers/<name>/start` only for a service some `start` action targets.

Evaluated the way haproxy reads the rule (`allowed` of `test_dockguard_unit`). A file with no start action gets no start line
at all (byte identity with 26221cc is pinned in `tests/opsapi/test_start_g12.py`); every other call stays denied.
"""
from __future__ import annotations

import pytest

from clockbot.drivers.dockguard import render_proxy_config
from clockbot.profile import load

from .test_dockguard_unit import allowed

PROFILE = """\
version: 1
app: {name: notes}
services:
  web: {platform: {kind: docker, project: notes, service: web}, health: "http://web:8000/healthz", stateless: true}
  db: {platform: {kind: docker, project: notes, service: db}, stateful: true}
  cache: {platform: {kind: docker, project: notes, service: cache.v2}}
  worker: {platform: {kind: docker, project: notes, service: worker}, stateless: true}
actions:
  restart_web: {verb: restart, targets: [web], mode: watch}
%s"""


def render(tmp_path, actions: str) -> str:
    f = tmp_path / "clockbot.yaml"
    f.write_text(PROFILE % actions, encoding="utf-8", newline="\n")
    return render_proxy_config(load(f))


def test_a_file_with_no_start_action_has_no_start_line(tmp_path):
    cfg = render(tmp_path, "")
    assert "/start" not in cfg
    assert not allowed(cfg, "POST", "/containers/notes-db-1/start") and not allowed(cfg, "POST", "/containers/notes-web-1/start")


def test_a_start_target_adds_exactly_one_line_for_that_service(tmp_path):
    base = render(tmp_path, "").splitlines()
    cfg = render(tmp_path, "  start_db: {verb: start, targets: [db], mode: auto, budget: 1/h}\n").splitlines()
    added = [line for line in cfg if line not in base and not line.startswith("#")]   # the header names the file's hash
    assert len(added) == 1 and "/containers/notes-db-1/start" not in added[0] and "notes-db-[0-9]+/start$" in added[0]
    assert [line for line in base if line not in cfg and not line.startswith("#")] == []


@pytest.mark.parametrize("method,path,ok", [
    ("POST", "/containers/notes-db-1/start", True), ("POST", "/v1.43/containers/notes-db-2/start", True),
    ("POST", "/containers/notes-db-1/start?detachKeys=x", True),
    ("POST", "/containers/notes-web-1/start", False),          # only a restart target: no start grant
    ("POST", "/containers/notes-worker-1/start", False),
    ("POST", "/containers/notes-cache.v2-1/start", False),
    ("POST", "/containers/notes-db-1x/start", False), ("POST", "/containers/other-db-1/start", False),
    ("POST", "/containers/notes-db-1/start/", False), ("POST", "/containers/notes-db-1/startx", False),
    ("POST", "/containers/notes-db-1/stop", False), ("POST", "/containers/notes-db-1/kill", False),
    ("POST", "/containers/notes-db-1/restart", False),          # a start grant is not a restart grant
    ("GET", "/containers/notes-db-1/start", False),
    ("POST", "/containers/3f4e5d6c7b8a/start", False), ("POST", "/containers/create", False)])
def test_a_start_grant_allows_only_the_start_of_the_declared_name(tmp_path, method, path, ok):
    cfg = render(tmp_path, "  start_db: {verb: start, targets: [db], mode: auto, budget: 1/h}\n")
    assert allowed(cfg, method, path) is ok


def test_start_and_restart_grants_are_independent(tmp_path):
    cfg = render(tmp_path, "  start_web: {verb: start, targets: [web], mode: auto}\n")
    assert allowed(cfg, "POST", "/containers/notes-web-1/start") and allowed(cfg, "POST", "/containers/notes-web-1/restart")
    assert not allowed(cfg, "POST", "/containers/notes-db-1/start")
    cfg = render(tmp_path, "  start_cache: {verb: start, targets: [cache], mode: auto}\n")
    assert allowed(cfg, "POST", "/containers/notes-cache.v2-1/start") and not allowed(cfg, "POST", "/containers/notes-cache.v2-1/restart")
    assert not allowed(cfg, "POST", "/containers/notes-cacheXv2-1/start")                  # the dot is a literal dot
