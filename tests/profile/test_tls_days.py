"""The built-in reading `<service>.tls_days` in the setup file: an owner may name it in an
`impact:` line or a `when:` line (a service with a health URL, external included); a service with
no health URL can never give it; a near-miss of the name is refused with the usual unknown-reading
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
  web: {platform: {kind: docker, project: notes, service: web}, health: "http://web:8000/healthz", stateless: true}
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
  web: {platform: {kind: docker, project: notes, service: web}, health: "http://web:8000/healthz", stateless: true}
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


def test_a_near_miss_of_tls_days_is_refused_and_the_refusal_lists_the_real_one(tmp_path):
    text = plus('  m: {verb: run_action, targets: [web], argv: [/usr/bin/true], when: [{reading: web.tls_dayz, op: ">=", value: 1}]}')
    r = named(refused(tmp_path, text), "actions.m.when.0.reading", "not a reading", "tls_dayz", "tls_days")
    assert "<service>.<built-in>" in r.message
