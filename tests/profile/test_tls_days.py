"""The built-in reading `<service>.tls_days` in the setup file: an owner may name it in an
`impact:` line or a `when:` line (a service with an https health URL, external included); a service with
no https health URL (none, `http://` or `tcp://`) can never give it and is refused at load; a near-miss of the name is refused with the usual unknown-reading
message, which now lists `tls_days` among the real built-ins."""
from __future__ import annotations

from pathlib import Path

import pytest

from clockbot.profile import BUILTIN_READINGS, ProfileError, load

# Lines: 1 version, 2 app, 3 services, 4 web, 5 db, 6 actions, 7 restart_web. Extra lines start at 8.
GOOD = """\
version: 1
app: {name: notes}
services:
  web: {platform: {kind: docker, project: notes, service: web}, health: "https://web:8000/healthz", stateless: true}
  db: {platform: {kind: docker, project: notes, service: db}, health: "tcp://db:5432", stateful: true}
actions:
  restart_web: {verb: restart, targets: [web], mode: watch}
"""


def write(tmp_path: Path, text: str, name: str = "clockbot.yaml") -> Path:
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


def refused(tmp_path: Path, text: str) -> list:
    with pytest.raises(ProfileError) as e:
        load(write(tmp_path, text))
    return e.value.reasons


def plus(*lines: str) -> str:
    """The base file with action lines (or other lines) appended at line 8 onward."""
    return GOOD + "".join(l + "\n" for l in lines)


def named(reasons: list, path: str, *fragments: str) -> object:
    """The one reason at `path` whose message holds every fragment."""
    hits = [r for r in reasons if r.path == path and all(f in r.message for f in fragments)]
    assert hits, f"no reason at {path!r} with {fragments}; got:\n" + "\n".join(str(r) for r in reasons)
    return hits[0]


def test_tls_days_is_a_registered_built_in():
    import clockbot.profile as pkg
    assert "tls_days" in pkg.SERVICE_READINGS and "tls_days" in BUILTIN_READINGS


def test_tls_days_loads_in_impact_and_in_a_when_line(tmp_path):
    name = "web.tls_days"
    text = plus('  m: {verb: run_action, targets: [web], argv: [/usr/bin/true], when: [{reading: web.tls_days, op: "<", value: 14}]}',
                "impact:", f'  - {{reading: {name}, op: ">=", value: 14}}')
    p = load(write(tmp_path, text))
    assert p.actions["m"].when[0].reading == name and p.impact[0].reading == name


def test_tls_days_loads_on_an_external_service_with_a_health_url(tmp_path):
    text = """\
version: 1
app: {name: notes}
services:
  web: {platform: {kind: docker, project: notes, service: web}, health: "https://web:8000/healthz", stateless: true}
  pay: {platform: {kind: external}, health: "https://pay.example.com/h"}
actions:
  m: {verb: run_action, targets: [web], argv: [/usr/bin/true], when: [{reading: pay.tls_days, op: "<", value: 14}]}
"""
    p = load(write(tmp_path, text))
    assert p.actions["m"].when[0].reading == "pay.tls_days"


def test_tls_days_needs_a_health_url(tmp_path):
    text = """\
version: 1
app: {name: notes}
services:
  web: {platform: {kind: docker, project: notes, service: web}, stateless: true}
actions:
  m: {verb: run_action, targets: [web], argv: [/usr/bin/true], when: [{reading: web.tls_days, op: "<", value: 14}]}
"""
    named(refused(tmp_path, text), "actions.m.when.0.reading", "web", "tls_days", "has no health",
          "`health` URL")


def test_tls_days_on_an_http_health_url_is_refused_and_names_the_fix(tmp_path):
    text = GOOD.replace("https://web:8000", "http://web:8000") + (
        '  m: {verb: run_action, targets: [web], argv: [/usr/bin/true], when: [{reading: web.tls_days, op: "<", value: 14}]}\n')
    r = named(refused(tmp_path, text), "actions.m.when.0.reading", "web", "http://", "web.tls_days",
              "can never be checked", "needs an https health URL")
    assert "web's health URL is http://, so web.tls_days can never be checked" in r.message


def test_tls_days_on_a_tcp_health_url_is_refused_in_an_impact_line_too(tmp_path):
    text = GOOD + 'impact:\n  - {reading: db.tls_days, op: ">=", value: 14}\n'
    r = named(refused(tmp_path, text), "impact.0.reading", "db", "tcp://", "db.tls_days", "needs an https health URL")
    assert "db's health URL is tcp://, so db.tls_days can never be checked" in r.message


def test_tls_days_on_an_https_health_url_still_loads_in_an_impact_line(tmp_path):
    text = GOOD + 'impact:\n  - {reading: web.tls_days, op: ">=", value: 14}\n'
    assert load(write(tmp_path, text)).impact[0].reading == "web.tls_days"


def test_a_near_miss_of_tls_days_is_refused_and_the_refusal_lists_the_real_one(tmp_path):
    text = plus('  m: {verb: run_action, targets: [web], argv: [/usr/bin/true], when: [{reading: web.tls_dayz, op: ">=", value: 1}]}')
    r = named(refused(tmp_path, text), "actions.m.when.0.reading", "not a reading", "tls_dayz", "tls_days")
    assert "<service>.<built-in>" in r.message


def test_an_http_service_that_never_names_tls_days_still_loads(tmp_path):
    text = GOOD.replace("https://web:8000", "http://web:8000") + 'impact:\n  - {reading: web.up, op: "==", value: 1}\n'
    p = load(write(tmp_path, text))
    assert p.services["web"].health == "http://web:8000/healthz" and p.impact[0].reading == "web.up"


def test_tls_days_on_an_external_service_with_an_http_health_url_is_refused(tmp_path):
    text = """\
version: 1
app: {name: notes}
services:
  web: {platform: {kind: docker, project: notes, service: web}, health: "https://web:8000/healthz", stateless: true}
  pay: {platform: {kind: external}, health: "http://pay.example.com/h"}
actions:
  m: {verb: run_action, targets: [web], argv: [/usr/bin/true], when: [{reading: pay.tls_days, op: "<", value: 14}]}
"""
    r = named(refused(tmp_path, text), "actions.m.when.0.reading", "pay", "http://", "pay.tls_days", "needs an https health URL")
    assert "pay's health URL is http://, so pay.tls_days can never be checked" in r.message


def test_a_service_token_tls_days_line_over_an_https_and_an_http_target_names_only_the_http_one(tmp_path):
    text = """\
version: 1
app: {name: notes}
services:
  web: {platform: {kind: docker, project: notes, service: web}, health: "https://web:8000/healthz", stateless: true}
  api: {platform: {kind: docker, project: notes, service: api}, health: "http://api:9000/healthz", stateless: true}
actions:
  r: {verb: restart, targets: [web, api], mode: watch, when: [{reading: "{service}.tls_days", op: "<", value: 14}]}
"""
    reasons = refused(tmp_path, text)
    r = named(reasons, "actions.r.when.0.reading", "api's health URL is http://", "api.tls_days", "needs an https health URL")
    assert r.message.startswith("r: ")
    assert not [x for x in reasons if "web.tls_days" in x.message or "web's health URL" in x.message], reasons
