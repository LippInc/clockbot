"""The generated socket-proxy rule allows exactly the declared names and nothing else (contract section 2c).

The rule is evaluated here the way haproxy reads it: each `http-request allow if <method acl> { path,url_dec -m reg <re> }`
line is tried in file order on the URL-decoded path, and the first match allows; no match reaches the final `deny`.
`haproxy -c -f` also runs on the rendered file when haproxy is on PATH.
"""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote, unquote_plus

import pytest

from clockbot.drivers import dockguard
from clockbot.drivers.dockguard import render_proxy_config
from clockbot.profile import load

ROOT = Path(__file__).resolve().parents[2]

PROFILE = """\
version: 1
app: {name: notes}
services:
  web: {platform: {kind: docker, project: notes, service: web}, health: "http://web:8000/healthz", stateless: true}
  worker: {platform: {kind: docker, project: notes, service: worker}, stateless: true}
  db: {platform: {kind: docker, project: notes, service: db}, stateful: true}
  cache: {platform: {kind: docker, project: notes, service: cache.v2}}
  host_job: {platform: {kind: systemd, unit: notes-job.service}}
actions:
  restart_web: {verb: restart, targets: [web], mode: watch}
  restart_cache: {verb: restart, targets: [cache], mode: watch}
  restart_job: {verb: restart, targets: [host_job], mode: watch}
"""

RULE = re.compile(r"^\s*http-request allow if (METH_GET|METH_POST) \{ path,url_dec -m reg( -i)? (\S+) \}\s*$")
DENY_RULE = re.compile(r"^\s*http-request deny if \{ path,url_dec -m reg (\S+) \}\s*$")


def allowed(cfg: str, method: str, path: str, decoder=unquote) -> bool:
    """True when the first matching rule allows; False when the request reaches the final deny."""
    decoded = decoder(path.split("?", 1)[0])
    for line in cfg.splitlines():
        d = DENY_RULE.match(line)
        if d and re.search(d.group(1), decoded):
            return False
        m = RULE.match(line)
        if not m:
            continue
        acl, ci, pattern = m.groups()
        verbs = {"METH_GET": ("GET", "HEAD"), "METH_POST": ("POST",)}[acl]
        if method in verbs and re.search(pattern, decoded, re.I if ci else 0):
            return True
    return False


@pytest.fixture(scope="module")
def cfg(tmp_path_factory) -> str:
    p = tmp_path_factory.mktemp("guard") / "clockbot.yaml"
    p.write_text(PROFILE, encoding="utf-8")
    return render_proxy_config(load(p))


ALLOWED = [
    ("GET", "/containers/json"),
    ("GET", "/containers/json?all=1&filters=%7B%22label%22%3A%5B%22a%3Db%22%5D%7D"),
    ("GET", "/v1.43/containers/json"),
    ("GET", "/containers/notes-web-1/json"),
    ("GET", "/containers/notes-web-2/stats?stream=false"),
    ("GET", "/v1.43/containers/notes-web-1/json"),
    ("GET", "/containers/notes-worker-1/json"),
    ("GET", "/containers/notes-db-1/stats"),
    ("GET", "/containers/notes-cache.v2-1/json"),
    ("POST", "/containers/notes-web-1/restart?t=10"),
    ("POST", "/v1.43/containers/notes-web-1/restart"),
    ("POST", "/containers/notes-cache.v2-1/restart"),
]

DENIED = [
    # a declared service that no restart action targets: read only
    ("POST", "/containers/notes-worker-1/restart"),
    ("POST", "/containers/notes-db-1/restart"),
    # an undeclared container, a declared name with a suffix or a prefix, another project with the same service name
    ("POST", "/containers/other-web-1/restart"),
    ("GET", "/containers/other-web-1/json"),
    ("POST", "/containers/notes-web-1x/restart"),
    ("GET", "/containers/notes-web-1x/json"),
    ("POST", "/containers/notes-web-1-old/restart"),
    ("POST", "/containers/xnotes-web-1/restart"),
    ("POST", "/containers/notes-web-/restart"),
    ("POST", "/containers/notes-web/restart"),
    ("POST", "/containers/notes_web_1/restart"),
    ("POST", "/containers/notes-web-1/restart/"),
    ("POST", "/containers/notes-web-1/restartx"),
    ("POST", "/containers/Notes-Web-1/restart"),
    ("POST", "/containers/notesXweb-1/restart"),
    ("POST", "/containers/notes-cacheXv2-1/restart"),          # the dot in a declared id is a literal dot
    ("POST", "/containers/notes-cache.v2-1/restart/extra"),
    # the id of a container instead of its name
    ("POST", "/containers/3f4e5d6c7b8a/restart"),
    # other container endpoints on a declared name
    ("POST", "/containers/notes-web-1/stop"),
    ("POST", "/containers/notes-web-1/kill"),
    ("POST", "/containers/notes-web-1/start"),
    ("POST", "/containers/notes-web-1/exec"),
    ("POST", "/containers/notes-web-1/update"),
    ("POST", "/containers/notes-web-1/pause"),
    ("POST", "/containers/notes-web-1/rename"),
    ("POST", "/containers/notes-web-1/attach"),
    ("GET", "/containers/notes-web-1/logs"),
    ("GET", "/containers/notes-web-1/export"),
    ("GET", "/containers/notes-web-1/archive"),
    ("GET", "/containers/notes-web-1/top"),
    ("GET", "/containers/notes-web-1/changes"),
    ("POST", "/containers/notes-web-1/json"),
    ("POST", "/containers/notes-web-1/stats"),
    ("GET", "/containers/notes-web-1/restart"),
    ("POST", "/containers/json"),
    # the forbidden families
    ("POST", "/containers/create"),
    ("POST", "/containers/create?name=x"),
    ("POST", "/v1.43/containers/create"),
    ("POST", "/containers/prune"),
    ("POST", "/exec/abc123/start"),
    ("POST", "/containers/notes-web-1/exec"),
    ("GET", "/exec/abc123/json"),
    ("GET", "/images/json"),
    ("POST", "/images/create?fromImage=alpine"),
    ("GET", "/volumes"),
    ("POST", "/volumes/create"),
    ("GET", "/networks"),
    ("POST", "/networks/create"),
    ("POST", "/build"),
    ("GET", "/info"),
    ("GET", "/version"),
    ("GET", "/events"),
    ("GET", "/secrets"),
    ("GET", "/swarm"),
    ("GET", "/"),
    ("GET", ""),
    # DELETE and other methods, on every path that is otherwise allowed
    ("DELETE", "/containers/notes-web-1"),
    ("DELETE", "/containers/notes-web-1/json"),
    ("DELETE", "/containers/notes-web-1/restart"),
    ("DELETE", "/containers/json"),
    ("DELETE", "/images/alpine"),
    ("DELETE", "/volumes/data"),
    ("DELETE", "/networks/x"),
    ("PUT", "/containers/notes-web-1/archive"),
    ("PUT", "/containers/notes-web-1/restart"),
    ("PATCH", "/containers/notes-web-1/restart"),
    ("OPTIONS", "/containers/json"),
    # a version segment that is not a version, or a second segment before /containers
    ("GET", "/v../containers/json"),
    ("GET", "/v1/containers/json"),
    ("GET", "/v1.43/x/containers/json"),
    ("GET", "/vx.y/containers/notes-web-1/json"),
    # URL-encoded and dot-dot tricks
    ("POST", "/containers/other%2F..%2Fnotes-web-1/restart"),
    ("POST", "/containers/other/../notes-web-1/restart"),
    ("POST", "/containers/notes-web-1/../other-web-1/restart"),
    ("POST", "/containers/notes-web-1%2F..%2Fother-web-1/restart"),
    ("POST", "/containers/notes-web-1/%2e%2e/other-web-1/restart"),
    ("POST", "/containers/notes-web-1%2F%2e%2e%2Fother-web-1/restart"),
    ("POST", "/containers/notes-web-1%252F..%252Fother-web-1/restart"),
    ("POST", "/containers/notes-web-1%00x/restart"),
    ("POST", "/containers/notes-web-1%0d%0a/restart"),
    ("POST", "/containers/notes-web-1%20/restart"),
    ("POST", "/containers//notes-web-1/restart"),
    ("POST", "//containers/notes-web-1/restart"),
    ("POST", "/containers/notes-web-1/restart/../../create"),
    ("POST", "/containers/notes-web-1/restart%2F..%2Fcreate"),
    ("POST", "/containers%2Fcreate"),
    ("GET", "/containers/json/../../images/json"),
    ("GET", "/containers/notes-web-1/json/../../../volumes"),
    ("GET", "/containers/notes-web-1/json%2F..%2F..%2F..%2Fvolumes"),
    ("GET", "/containers/%2e%2e/images/json"),
    ("GET", "/containers/notes-web-1/json%00"),
    ("GET", "/containers/notes-web-1/json%0a"),
    ("GET", "/containers/notes-web-1/json%3Fx"),
    ("GET", "/containers/notes-web-1/json#x"),
    # `?` smuggled into the path position stays part of the (denied) path only when encoded
    ("POST", "/containers/other-web-1%3F/notes-web-1/restart"),
]


@pytest.mark.parametrize("method,path", ALLOWED, ids=[f"{m} {p}" for m, p in ALLOWED])
def test_the_declared_calls_are_allowed(cfg, method, path):
    assert allowed(cfg, method, path), f"{method} {path} should reach Docker"


@pytest.mark.parametrize("method,path", DENIED, ids=[f"{m} {p}" for m, p in DENIED])
def test_everything_else_reaches_the_final_deny(cfg, method, path):
    assert not allowed(cfg, method, path), f"{method} {path} must be refused by the proxy"
    assert not allowed(cfg, method, path, decoder=unquote_plus), f"{method} {path} must be refused (+ read as a space)"


def test_the_config_ends_in_deny_and_allows_only_reads_and_declared_restarts(cfg):
    lines = [ln.strip() for ln in cfg.splitlines() if ln.strip().startswith("http-request")]
    assert lines[-1] == "http-request deny"
    allows = [ln for ln in lines[:-1] if ln.startswith("http-request allow")]
    assert len(lines) == len(allows) + 2 and DENY_RULE.match("    " + lines[0]), "one odd-path deny first, the final deny last"
    assert all(RULE.match("    " + ln) for ln in allows), "an allow rule has a shape the checker does not read"
    assert sum("METH_POST" in ln for ln in allows) == 2          # web and cache.v2: the two restart-targeted docker services
    assert all("restart" in ln for ln in allows if "METH_POST" in ln)
    assert not any("-i" in ln.split("reg", 1)[1].split()[0:1] for ln in allows), "names are case-sensitive"


def test_no_rule_for_a_service_that_is_not_docker(cfg):
    assert "notes-job" not in cfg and "host_job" not in cfg


def test_another_profile_gets_its_own_names_only(tmp_path):
    p = tmp_path / "clockbot.yaml"
    p.write_text(PROFILE.replace("project: notes", "project: other"), encoding="utf-8")
    other = render_proxy_config(load(p))
    assert allowed(other, "POST", "/containers/other-web-1/restart")
    assert not allowed(other, "POST", "/containers/notes-web-1/restart")


def test_a_file_without_docker_services_allows_only_the_container_list(tmp_path):
    p = tmp_path / "clockbot.yaml"
    p.write_text("version: 1\napp: {name: x}\nservices:\n  a: {platform: {kind: systemd, unit: a.service}}\n", encoding="utf-8")
    only = render_proxy_config(load(p))
    assert allowed(only, "GET", "/containers/json")
    assert not allowed(only, "GET", "/containers/anything-a-1/json")
    assert not allowed(only, "POST", "/containers/anything-a-1/restart")


def test_a_name_with_a_regex_or_config_character_is_refused_not_written():
    for bad in ("web\nhttp-request allow", "a b", "x|y", "a(b)", "a\\b", "a#b", 'a"b', "a{1,2}", "", "-a"):
        with pytest.raises(ValueError, match="cannot be written into the proxy rule"):
            dockguard.ere_literal(bad)
    assert dockguard.ere_literal("cache.v2") == "cache[.]v2"
    assert dockguard.ere_literal("a-b_c@d:e") == "a-b_c@d:e"


def test_the_checker_catches_todays_catch_all_restart_rule(cfg):
    """Known-bad: the sandbox's current rule lets the ops API restart ANY container. This table must call that out."""
    today = (ROOT / "sandbox" / "config" / "dockguard.cfg").read_text(encoding="utf-8")
    assert allowed(today, "POST", "/containers/other-web-1/restart"), "the checker must see the catch-all"
    assert allowed(today, "POST", "/containers/notes-worker-1/restart")
    assert not allowed(cfg, "POST", "/containers/other-web-1/restart")
    wrong = [(m, p) for m, p in DENIED if allowed(today, m, p)]
    assert ("POST", "/containers/other-web-1/restart") in wrong and ("POST", "/containers/notes-web-1x/restart") in wrong


def test_the_command_line_writes_the_file_and_names_every_reason(tmp_path):
    good = tmp_path / "clockbot.yaml"
    good.write_text(PROFILE, encoding="utf-8")
    out = subprocess.run([sys.executable, "-m", "clockbot.drivers.dockguard", str(good)], cwd=ROOT, capture_output=True)
    assert out.returncode == 0 and out.stdout.decode().startswith("# The Docker API filter")
    assert b"\r\n" not in out.stdout
    assert out.stdout.decode() == render_proxy_config(load(good))
    bad = tmp_path / "bad.yaml"
    bad.write_text(PROFILE.replace("verb: restart, targets: [web]", "verb: restart, targets: [nope]"), encoding="utf-8")
    res = subprocess.run([sys.executable, "-m", "clockbot.drivers.dockguard", str(bad)], cwd=ROOT, capture_output=True)
    assert res.returncode == 1 and res.stdout == b"" and b"nope" in res.stderr
    assert subprocess.run([sys.executable, "-m", "clockbot.drivers.dockguard"], cwd=ROOT, capture_output=True).returncode == 2


@pytest.mark.skipif(shutil.which("haproxy") is None, reason="haproxy is not on PATH")
def test_haproxy_accepts_the_rendered_file(cfg, tmp_path):
    f = tmp_path / "dockguard.cfg"
    f.write_text(cfg, encoding="utf-8")
    res = subprocess.run(["haproxy", "-c", "-f", str(f)], capture_output=True, text=True)
    assert res.returncode == 0, res.stdout + res.stderr


# ---- docker logs: only for a service that declares `logs: docker`, by name, never by id ------------------------------------------
LOGS_PROFILE = """\
version: 1
app: {name: notes}
services:
  web: {platform: {kind: docker, project: notes, service: web}, stateless: true, logs: docker}
  worker: {platform: {kind: docker, project: notes, service: worker}, stateless: true, logs: systemd}
  db: {platform: {kind: docker, project: notes, service: db}, stateful: true}
  cache: {platform: {kind: docker, project: notes, service: cache}, logs: none}
  host_job: {platform: {kind: systemd, unit: notes-job.service}, logs: docker}
actions:
  restart_worker: {verb: restart, targets: [worker], mode: watch}
"""


@pytest.fixture(scope="module")
def logs_cfg(tmp_path_factory) -> str:
    p = tmp_path_factory.mktemp("guardlogs") / "clockbot.yaml"
    p.write_text(LOGS_PROFILE, encoding="utf-8")
    return render_proxy_config(load(p))


LOGS_ALLOWED = [
    ("GET", "/containers/notes-web-1/logs"),
    ("GET", "/containers/notes-web-1/logs?stdout=1&stderr=1&tail=200&since=1800000000&timestamps=1"),
    ("GET", "/v1.43/containers/notes-web-2/logs?tail=50"),
]

LOGS_DENIED = [
    # a docker service that does not declare `logs: docker` (systemd, none, or no `logs` at all)
    ("GET", "/containers/notes-worker-1/logs"),
    ("GET", "/containers/notes-db-1/logs"),
    ("GET", "/containers/notes-cache-1/logs?tail=10"),
    # an undeclared name, another project, a declared name with a suffix or a prefix, a systemd service that says `docker`
    ("GET", "/containers/other-web-1/logs"),
    ("GET", "/containers/notes-web-1x/logs"),
    ("GET", "/containers/xnotes-web-1/logs"),
    ("GET", "/containers/notes-job-1/logs"),
    ("GET", "/containers/notes-host_job-1/logs"),
    # the id of the container, whole or short, instead of its name
    ("GET", "/containers/3f4e5d6c7b8a/logs"),
    ("GET", "/containers/" + "3f4e5d6c7b8a" * 5 + "abcd/logs"),
    # other verbs and neighbouring endpoints of the declared one
    ("POST", "/containers/notes-web-1/logs"),
    ("DELETE", "/containers/notes-web-1/logs"),
    ("GET", "/containers/notes-web-1/logs/"),
    ("GET", "/containers/notes-web-1/logsx"),
    ("GET", "/containers/notes-web-1/attach/ws"),
    ("GET", "/containers/notes-web-1/top"),
    ("POST", "/containers/notes-web-1/restart"),       # logs do not grant a restart
    # encoded and odd paths
    ("GET", "/containers/notes-web-1/logs%0a"),
    ("GET", "/containers/notes-web-1%2F..%2Fnotes-db-1/logs"),
    ("GET", "/containers/other/../notes-db-1/logs"),
    ("GET", "/containers/notes-web-1/logs/../../notes-db-1/logs"),
    ("GET", "/containers/notes-web-1/logs%3Fx"),
]


@pytest.mark.parametrize("method,path", LOGS_ALLOWED, ids=[f"{m} {p}" for m, p in LOGS_ALLOWED])
def test_logs_of_a_service_that_declares_logs_docker_are_allowed_by_name(logs_cfg, method, path):
    assert allowed(logs_cfg, method, path), f"{method} {path} should reach Docker"


@pytest.mark.parametrize("method,path", LOGS_DENIED, ids=[f"{m} {p}"[:80] for m, p in LOGS_DENIED])
def test_every_other_logs_call_reaches_the_final_deny(logs_cfg, method, path):
    assert not allowed(logs_cfg, method, path), f"{method} {path} must be refused by the proxy"
    assert not allowed(logs_cfg, method, path, decoder=unquote_plus)


def test_a_service_without_logs_docker_gets_no_logs_line(cfg, logs_cfg):
    assert "/logs" not in cfg, "the base profile declares no `logs: docker`: its rule has no logs line"
    lines = [ln for ln in logs_cfg.splitlines() if "/logs" in ln]
    assert len(lines) == 1 and "notes-web-[0-9]+/logs" in lines[0] and lines[0].lstrip().startswith("http-request allow if METH_GET")
    assert not any(w in lines[0] for w in ("worker", "db", "cache", "job"))


def test_declaring_logs_docker_adds_no_restart_and_the_rest_of_the_rule_is_the_same(logs_cfg):
    posts = [ln for ln in logs_cfg.splitlines() if "METH_POST" in ln]
    assert len(posts) == 1 and "notes-worker-[0-9]+/restart" in posts[0]


def test_the_checker_catches_a_logs_rule_for_every_docker_service(tmp_path):
    """Known-bad: a generator that writes the logs line for every docker service, not only the declared one."""
    p = tmp_path / "clockbot.yaml"
    p.write_text(LOGS_PROFILE, encoding="utf-8")
    good = render_proxy_config(load(p))
    bad = good.replace("notes-web-[0-9]+/logs", "notes-[a-z]+-[0-9]+/logs")
    assert bad != good
    assert allowed(bad, "GET", "/containers/notes-db-1/logs") and not allowed(good, "GET", "/containers/notes-db-1/logs")


# ---- L44: the checker's own undeclared name is never allowed, whatever the profile declares ----------------------------------------
def test_the_probe_name_of_check_is_refused_by_a_rule_that_declares_the_nearest_names(tmp_path):
    from clockbot.drivers.docker import UNDECLARED_NAME
    p = tmp_path / "clockbot.yaml"
    p.write_text("version: 1\napp: {name: x}\nservices:\n"
                 "  a: {platform: {kind: docker, project: clockbot, service: probe-undeclared}, stateless: true}\n"
                 "  b: {platform: {kind: docker, project: clockbot-probe, service: undeclared}, stateless: true}\n"
                 "actions:\n  ra: {verb: restart, targets: [a], mode: watch}\n  rb: {verb: restart, targets: [b], mode: watch}\n",
                 encoding="utf-8")
    rule = render_proxy_config(load(p))
    assert allowed(rule, "POST", "/containers/clockbot-probe-undeclared-0/restart"), "the neighbouring declared name is allowed"
    assert not allowed(rule, "POST", f"/containers/{UNDECLARED_NAME}/restart"), "the probe name is not"
