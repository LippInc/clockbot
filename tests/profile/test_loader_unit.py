"""Unit tests for the setup-file loader (part 0). Each refusal case is a known-bad file written inline and
must be refused with a reason that names the action, the line and the rule; the base file must load."""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest

from clockbot.profile import BUILTIN_READINGS, VERB_ORDER, VERBS, Profile, ProfileError, Reason, load

ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = ROOT / "docs" / "examples"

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
# Secret-shaped test values are built from pieces so no real-looking credential sits in the repo as one string.
GHP = "gh" + "p_" + "0123456789abcdefghijABCDEFGHIJ012345"
AWS = "AK" + "IA" + "IOSFODNN7EXAMPLE"
SLACK = "xo" + "xb-1234-5678-abcdefgh"
PEM = "-----" + "BEGIN PRIVATE KEY-----"
SK = "s" + "k-live-ABCDEFGH12345678"
HEX = "9f86d081884c7d659a2feaa0c55ad015" + "a3bf4f1b2b0b822cd15d6c15b0f00a08"
WHEN_DB_DOWN = '[{reading: db.up, op: "==", value: 0}]'


def write(tmp_path: Path, text: str, name: str = "clockbot.yaml") -> Path:
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


def refused(tmp_path: Path, text: str) -> list[Reason]:
    with pytest.raises(ProfileError) as e:
        load(write(tmp_path, text))
    return e.value.reasons


def plus(*lines: str) -> str:
    """The base file with action lines (or other lines) appended at line 8 onward."""
    return GOOD + "".join(l + "\n" for l in lines)


def named(reasons: list[Reason], path: str, *fragments: str, line: int | None = None) -> Reason:
    """The one reason at `path` whose message holds every fragment (and sits on `line` when given)."""
    hits = [r for r in reasons if r.path == path and all(f in r.message for f in fragments)]
    assert hits, f"no reason at {path!r} with {fragments}; got:\n" + "\n".join(str(r) for r in reasons)
    if line is not None:
        assert hits[0].line == line, f"{hits[0]} is not on line {line}"
    return hits[0]


# ---- good files ------------------------------------------------------------------------------------
def test_base_file_loads(tmp_path):
    p = load(write(tmp_path, GOOD))
    assert isinstance(p, Profile)
    assert list(p.services) == ["web", "db"]
    assert p.mode_table() == {"restart_web": "watch"}
    assert p.app.hold_s == 30 and p.page is None
    assert [s.kind for s in p.alerts.sources] == ["builtin"]


def test_the_two_sample_files_load():
    full = load(EXAMPLES / "clockbot.yaml")
    assert full.mode_table() == {"restart_web": "watch", "maint_on": "watch", "maint_off": "watch"}
    assert full.runbooks == {"HighErrorRate": ["maint_on", "restart_web"]}
    assert full.readings["web.errors"].trust == "TRUSTED"
    assert full.page.kind == "ntfy" and full.alerts.sources[1].secret_env == "AM_TOKEN"
    small = load(EXAMPLES / "one-service.yaml")
    assert list(small.services) == ["web"] and small.mode_table() == {"restart_web": "watch"}


def test_sha256_is_of_the_file_bytes(tmp_path):
    import hashlib
    p = write(tmp_path, GOOD)
    assert load(p).sha256 == hashlib.sha256(p.read_bytes()).hexdigest()


def test_exports_match_the_contract():
    assert VERB_ORDER == ("rollback", "set_switch", "run_action", "start", "restart", "scale", "compress_logs")
    assert set(VERBS) == {"restart", "start", "rollback", "scale", "set_switch", "compress_logs", "run_action", "page"}
    import clockbot.profile as pkg
    seven = ("up", "latency_s", "running", "starts_10m", "oom", "memory_ratio", "last_change_at")
    eight = seven + ("clockbot_restarts_1h",)  # L1: the ops API's own job record
    nine = eight + ("rollout_at",)  # round 13: the platform's newest-rollout time, read by the track's hold-off
    ten = nine + ("tls_days",)  # tls-days: days (fractional) until the health URL's certificate expires, from the probe's own handshake
    assert pkg.SERVICE_READINGS == ten
    assert BUILTIN_READINGS == ten + ("disk.<path>.used_ratio",)
    assert callable(pkg.check_request)


def test_a_bare_on_off_and_word_keys_stay_words(tmp_path):
    # YAML 1.1 reads `on` and `no` as booleans; keys keep their text and `rules: off` still means off.
    text = plus(
        "  maint: {verb: set_switch, targets: [web], http: {method: POST, url: 'http://web:8000/m', body: {on: true, no: 1}},",
        f"          when: {WHEN_DB_DOWN}}}",
        "alerts:",
        "  sources: [{id: builtin, kind: builtin, rules: off}]",
    )
    p = load(write(tmp_path, text))
    assert p.alerts.sources[0].rules == "off"
    assert p.actions["maint"].http.body == {"on": True, "no": 1}


def test_scale_with_max_replicas_loads_at_ask(tmp_path):
    text = """\
version: 1
app: {name: a}
services:
  api: {platform: {kind: k8s, namespace: prod, deployment: api}, rollback_safe: true}
actions:
  grow: {verb: scale, targets: [api], max_replicas: 6, min_replicas: 2, mode: ask}
  back: {verb: rollback, targets: [api], mode: auto}
"""
    p = load(write(tmp_path, text))
    assert p.mode_table() == {"grow": "ask", "back": "auto"}


# ---- section 7: each known-bad file, refused with a named reason -------------------------------------
def _run(extra: str, **kw) -> str:
    return f"  {extra}"


BAD_CASES = [
    # (id, file text, reason path, message fragments, line)
    ("shell-semicolon",
     plus(f'  x: {{verb: run_action, targets: [web], argv: ["/usr/bin/true", "a; rm -rf /"], when: {WHEN_DB_DOWN}}}'),
     "actions.x.argv", ("x:", "shell character `;`"), 8),
    ("shell-dollar-paren",
     plus(f'  x: {{verb: run_action, targets: [web], argv: ["/usr/bin/echo", "$(id)"], when: {WHEN_DB_DOWN}}}'),
     "actions.x.argv", ("x:", "shell character `$(`"), 8),
    ("shell-bash-c",
     plus(f'  x: {{verb: run_action, targets: [web], argv: ["/bin/bash", "-c", "reboot"], when: {WHEN_DB_DOWN}}}'),
     "actions.x.argv", ("x:", "`bash -c`"), 8),
    ("shell-one-string",
     plus(f'  x: {{verb: run_action, targets: [web], argv: "/usr/bin/true; reboot", when: {WHEN_DB_DOWN}}}'),
     "actions.x.argv", ("x:", "shell string is refused"), 8),
    ("relative-command",
     plus(f'  x: {{verb: run_action, targets: [web], argv: ["bin/restart.sh"], when: {WHEN_DB_DOWN}}}'),
     "actions.x.argv", ("x:", "argv[0] must be an absolute path"), 8),
    ("bare-command-name",
     plus(f'  x: {{verb: run_action, targets: [web], argv: ["systemctl", "restart", "web"], when: {WHEN_DB_DOWN}}}'),
     "actions.x.argv", ("x:", "argv[0] must be an absolute path"), 8),
    ("secret-key-token",
     plus(f'  x: {{verb: run_action, targets: [web], http: {{method: POST, url: "http://web/x", body: {{token: abc123}}}}, when: {WHEN_DB_DOWN}}}'),
     "actions.x.http.body.token", ("x:", "`token` holds a literal"), 8),
    ("secret-sk",
     plus('  x: {verb: restart, targets: [web]}', f"page: {{kind: webhook, url_env: {SK}}}"),
     "page.url_env", ("`url_env` must hold the NAME of an environment variable",), 9),
    ("secret-ghp-value",
     plus(f'app2: {{note: "{GHP}"}}'),
     "app2.note", ("looks like a secret", "ghp_"), 8),
    ("secret-aws",
     plus(f"page: {{kind: file, path: /var/log/{AWS}}}"),
     "page.path", ("looks like a secret", "AKIA"), 8),
    ("secret-private-key",
     plus(f'notes: "{PEM}"'),
     "notes", ("looks like a secret",), 8),
    ("secret-long-hex",
     plus(f'notes: "{HEX}"'),
     "notes", ("32 or more characters",), 8),
    ("secret-env-given-a-value",
     GOOD.replace("actions:", "page: {kind: ntfy, url_env: 'https://ntfy.sh/topic'}\nactions:"),
     "page.url_env", ("`url_env` must hold the NAME",), 6),
    ("when-on-untrusted-reading",
     "version: 1\napp: {name: a}\nservices:\n  web: {platform: {kind: docker, project: n, service: web}}\n"
     "readings:\n  web.body: {http_body: 'http://web:8000/status'}\n"
     "actions:\n  x: {verb: set_switch, targets: [web], http: {method: POST, url: 'http://web/x'}, "
     'when: [{reading: web.body, op: ">", value: 1}]}\n',
     "actions.x.when.0.reading", ("x:", "web.body", "UNTRUSTED", "http_body"), 8),
    ("when-on-log-text",
     "version: 1\napp: {name: a}\nservices:\n  web: {platform: {kind: docker, project: n, service: web}}\n"
     "readings:\n  web.err: {log_text: 'ERROR', service: web}\n"
     "actions:\n  x: {verb: run_action, targets: [web], argv: [/usr/bin/true], "
     'when: [{reading: web.err, op: ">", value: 1}]}\n',
     "actions.x.when.0.reading", ("x:", "UNTRUSTED", "log_text"), 8),
    ("when-on-log-count-alone",
     "version: 1\napp: {name: a}\nservices:\n  web: {platform: {kind: docker, project: n, service: web}}\n"
     "readings:\n  web.err: {log_count: 'ERROR', service: web}\n"
     "actions:\n  x: {verb: run_action, targets: [web], argv: [/usr/bin/true], "
     'when: [{reading: web.err, op: ">", value: 1}]}\n',
     "actions.x.when", ("x:", "log count is never the only input"), 8),
    ("when-unknown-reading",
     plus(f'  x: {{verb: run_action, targets: [web], argv: [/usr/bin/true], when: [{{reading: web.nope, op: "==", value: 1}}]}}'),
     "actions.x.when.0.reading", ("x:", "web.nope", "which is not a reading"), 8),
    ("set-switch-without-when",
     plus('  x: {verb: set_switch, targets: [web], argv: [/usr/bin/true]}'),
     "actions.x.when", ("x:", "needs at least one `when`"), 8),
    ("irreversible-auto",
     plus(f'  x: {{verb: run_action, targets: [web], argv: [/usr/bin/true], when: {WHEN_DB_DOWN}, irreversible: true, mode: auto}}'),
     "actions.x.mode", ("x:", "irreversible", "never runs without a human"), 8),
    ("unknown-verb",
     plus('  x: {verb: delete_everything, targets: [web]}'),
     "actions.x.verb", ("x:", "unknown verb `delete_everything`"), 8),
    ("scale-without-max",
     "version: 1\napp: {name: a}\nservices:\n  api: {platform: {kind: k8s, namespace: p, deployment: api}}\n"
     "actions:\n  grow: {verb: scale, targets: [api]}\n",
     "actions.grow", ("grow:", "needs `max_replicas`"), 6),
    ("scale-auto",
     "version: 1\napp: {name: a}\nservices:\n  api: {platform: {kind: k8s, namespace: p, deployment: api}}\n"
     "actions:\n  grow: {verb: scale, targets: [api], max_replicas: 4, mode: auto}\n",
     "actions.grow.mode", ("grow:", "scale never passes `ask`"), 6),
    ("undeclared-target",
     plus('  x: {verb: restart, targets: [web, cache]}'),
     "actions.x.targets.1", ("x:", "target `cache` is not a declared service"), 8),
    ("runbook-undeclared-action",
     plus("runbooks:", "  HighErrors: [restart_web, ghost]"),
     "runbooks.HighErrors.1", ("HighErrors", "`ghost`", "not a declared action"), 9),
    ("undo-undeclared",
     plus(f'  x: {{verb: set_switch, targets: [web], argv: [/usr/bin/true], when: {WHEN_DB_DOWN}, undo: ghost, reversible: true}}'),
     "actions.x.undo", ("x:", "undo names `ghost`", "not a declared action"), 8),
    ("set-switch-auto-no-undo-no-reversible",
     plus(f'  x: {{verb: set_switch, targets: [web], argv: [/usr/bin/true], when: {WHEN_DB_DOWN}, mode: auto}}'),
     "actions.x.mode", ("x:", "mode auto needs `undo`"), 8),
    ("set-switch-auto-no-reversible",
     plus(f'  u: {{verb: set_switch, targets: [web], argv: [/usr/bin/true], when: {WHEN_DB_DOWN}}}',
          f'  x: {{verb: set_switch, targets: [web], argv: [/usr/bin/true], when: {WHEN_DB_DOWN}, undo: u, mode: auto}}'),
     "actions.x.mode", ("x:", "mode auto needs `reversible: true`"), 9),
    ("run-action-auto-no-undo",
     plus(f'  x: {{verb: run_action, targets: [web], argv: [/usr/bin/true], when: {WHEN_DB_DOWN}, reversible: true, mode: auto}}'),
     "actions.x.mode", ("x:", "mode auto needs `undo`"), 8),
    ("run-action-auto-no-reversible",
     plus(f'  u: {{verb: run_action, targets: [web], argv: [/usr/bin/true], when: {WHEN_DB_DOWN}}}',
          f'  x: {{verb: run_action, targets: [web], argv: [/usr/bin/true], when: {WHEN_DB_DOWN}, undo: u, mode: auto}}'),
     "actions.x.mode", ("x:", "mode auto needs `reversible: true`"), 9),
    ("restart-auto-not-stateless",
     plus('  x: {verb: restart, targets: [db], mode: auto}'),
     "actions.x.mode", ("x:", "mode auto needs `stateless: true` on service db"), 8),
    ("rollback-auto-not-rollback-safe",
     "version: 1\napp: {name: a}\nservices:\n  api: {platform: {kind: k8s, namespace: p, deployment: api}}\n"
     "actions:\n  back: {verb: rollback, targets: [api], mode: auto}\n",
     "actions.back.mode", ("back:", "mode auto needs `rollback_safe: true` on service api"), 6),
    ("duplicate-action-id",
     plus("  restart_web: {verb: restart, targets: [web], mode: ask}"),
     "actions.restart_web", ("duplicate action id `restart_web`", "line 7"), 8),
    ("unknown-top-level-key",
     plus("surprise: 1"),
     "surprise", ("unknown top-level key `surprise`",), 8),
]


@pytest.mark.parametrize("case", BAD_CASES, ids=[c[0] for c in BAD_CASES])
def test_known_bad_file_is_refused_with_its_named_reason(tmp_path, case):
    _, text, path, fragments, line = case
    named(refused(tmp_path, text), path, *fragments, line=line)


def test_every_section_7_rule_has_a_case():
    ids = {c[0] for c in BAD_CASES}
    for need in ("shell-semicolon", "shell-dollar-paren", "shell-bash-c", "relative-command", "secret-key-token",
                 "when-on-untrusted-reading", "irreversible-auto", "unknown-verb", "scale-without-max", "scale-auto",
                 "undeclared-target", "runbook-undeclared-action", "undo-undeclared",
                 "set-switch-auto-no-undo-no-reversible", "run-action-auto-no-undo", "restart-auto-not-stateless",
                 "rollback-auto-not-rollback-safe", "duplicate-action-id", "unknown-top-level-key"):
        assert need in ids


def test_the_contract_example_message_for_restart_auto(tmp_path):
    r = named(refused(tmp_path, plus('  restart_web2: {verb: restart, targets: [db], mode: auto}')), "actions.restart_web2.mode")
    assert r.message == "restart_web2: mode auto needs `stateless: true` on service db"


def test_restart_auto_on_a_stateless_service_loads(tmp_path):
    assert load(write(tmp_path, plus('  fast: {verb: restart, targets: [web], mode: auto}'))).mode_table()["fast"] == "auto"


def test_run_action_auto_with_reversible_and_undo_loads(tmp_path):
    text = plus(f'  u: {{verb: run_action, targets: [web], argv: [/usr/bin/true], when: {WHEN_DB_DOWN}}}',
                f'  x: {{verb: run_action, targets: [web], argv: [/usr/bin/true], when: {WHEN_DB_DOWN}, undo: u, reversible: true, mode: auto}}')
    assert load(write(tmp_path, text)).mode_table()["x"] == "auto"


def test_irreversible_at_ask_loads(tmp_path):
    text = plus(f'  x: {{verb: run_action, targets: [web], argv: [/usr/bin/true], when: {WHEN_DB_DOWN}, irreversible: true, mode: ask}}')
    assert load(write(tmp_path, text)).mode_table()["x"] == "ask"


# ---- more refusals the verb table and schema rule out ------------------------------------------------
MORE_BAD = [
    ("platform-not-for-verb",
     "version: 1\napp: {name: a}\nservices:\n  p: {platform: {kind: process, port: 8080}}\nactions:\n  r: {verb: restart, targets: [p]}\n",
     "actions.r.targets.0", ("r:", "restart does not run on platform kind process"), 6),
    ("depends-on-undeclared",
     GOOD.replace("stateless: true}", "stateless: true, depends_on: [cache]}"),
     "services.web.depends_on.0", ("web:", "`cache`", "not a declared service"), 4),
    ("stateless-and-stateful",
     GOOD.replace("stateless: true}", "stateless: true, stateful: true}"),
     "services.web.stateless", ("web:", "contradict"), 4),
    ("budget-out-of-range", plus("  x: {verb: restart, targets: [web], budget: 101/h}"),
     "actions.x.budget", ("x:", "budget must be"), 8),
    ("budget-bad-unit", plus("  x: {verb: restart, targets: [web], budget: 2/week}"),
     "actions.x.budget", ("x:", "budget must be"), 8),
    ("hold-out-of-range", GOOD.replace("{name: notes}", "{name: notes, hold_s: 601}"),
     "app.hold_s", ("from 0 to 600",), 2),
    ("for-s-out-of-range", plus("impact:", '  - {reading: web.up, op: "==", value: 1, for_s: 3601}'),
     "impact.0.for_s", ("3600",), 9),
    ("bad-op", plus("impact:", '  - {reading: web.up, op: "=~", value: 1}'),
     "impact.0.op", ("Input should be",), 9),
    ("bool-value", plus("impact:", '  - {reading: web.up, op: "==", value: true}'),
     "impact.0.value", ("finite number",), 9),
    ("impact-unknown-reading", plus("impact:", '  - {reading: cache.up, op: "==", value: 1}'),
     "impact.0.reading", ("`cache.up`, which is not a reading",), 9),
    ("description-too-long", GOOD.replace("{name: notes}", "{name: notes, description: '" + "x" * 301 + "'}"),
     "app.description", ("300",), 2),
    ("version-2", GOOD.replace("version: 1", "version: 2"), "version", ("version must be 1",), 1),
    ("missing-services", "version: 1\napp: {name: a}\n", "", ("missing required key `services`",), 1),
    ("unknown-platform-kind", GOOD.replace("kind: docker, project: notes, service: web", "kind: mainframe"),
     "services.web.platform", ("platform `kind`",), 4),
    ("platform-missing-field", GOOD.replace("kind: docker, project: notes, service: web", "kind: docker, project: notes"),
     "services.web.platform.service", ("web:", "missing required field `service`"), 4),
    ("platform-extra-field", GOOD.replace("kind: docker, project: notes, service: web", "kind: docker, project: notes, service: web, host: x"),
     "services.web.platform.host", ("web:", "unknown key `host`"), 4),
    ("unknown-action-key", plus("  x: {verb: restart, targets: [web], sudo: true}"),
     "actions.x.sudo", ("x:", "unknown key `sudo`"), 8),
    ("field-not-for-verb", plus("  x: {verb: restart, targets: [web], argv: [/usr/bin/true]}"),
     "actions.x.argv", ("x:", "not allowed on verb restart"), 8),
    ("argv-and-http", plus(f'  x: {{verb: run_action, targets: [web], argv: [/usr/bin/true], http: {{method: GET, url: "http://web/x"}}, when: {WHEN_DB_DOWN}}}'),
     "actions.x.argv", ("x:", "only one of"), 8),
    ("restart-no-targets", plus("  x: {verb: restart, mode: watch}"),
     "actions.x.targets", ("x:", "needs at least one service"), 8),
    ("health-with-credentials", GOOD.replace("http://web:8000", "http://admin:pw@web:8000"),
     "services.web.health", ("web:", "credentials"), 4),
    ("tcp-without-port", GOOD.replace("http://web:8000/healthz", "tcp://web"),
     "services.web.health", ("tcp:// URL needs a port",), 4),
    ("demo-outside-sandbox", GOOD.replace("kind: docker, project: notes, service: web", "kind: demo, anything: 1"),
     "services.web.platform.kind", ("web:", "only allowed in a file under sandbox/"), 4),
    ("reading-two-kinds", plus("readings:", "  web.x: {promql: 'up', probe: 'http://web/x'}"),
     "readings.web.x", ("web.x:", "exactly one of"), 9),
    ("reading-shadows-builtin", plus("readings:", "  web.up: {promql: 'up'}"),
     "readings.web.up", ("web.up:", "built-in"), 9),
    ("log-reading-undeclared-service", plus("readings:", "  w.e: {log_count: 'E', service: nope}"),
     "readings.w.e.service", ("w.e:", "`nope`"), 9),
    ("alert-source-needs-secret", plus("alerts:", "  sources: [{id: am, kind: alertmanager}]"),
     "alerts.sources.0.secret_env", ("needs `secret_env`",), 9),
    ("alert-source-twice", plus("alerts:", "  sources: [{id: a, kind: builtin}, {id: a, kind: builtin}]"),
     "alerts.sources.1.id", ("used twice",), 9),
    ("page-needs-url-env", plus("page: {kind: ntfy}"), "page", ("needs `url_env`",), 8),
    ("compress-needs-folder", plus("  x: {verb: compress_logs, targets: [web]}"),
     "actions.x", ("x:", "needs `folder`"), 8),
    ("min-above-max",
     "version: 1\napp: {name: a}\nservices:\n  api: {platform: {kind: k8s, namespace: p, deployment: api}}\n"
     "actions:\n  g: {verb: scale, targets: [api], min_replicas: 5, max_replicas: 2}\n",
     "actions.g", ("g:", "min_replicas is above max_replicas"), 6),
]


@pytest.mark.parametrize("case", MORE_BAD, ids=[c[0] for c in MORE_BAD])
def test_schema_and_table_refusals(tmp_path, case):
    _, text, path, fragments, line = case
    named(refused(tmp_path, text), path, *fragments, line=line)


def test_demo_platform_loads_in_a_file_under_sandbox(tmp_path):
    (tmp_path / "sandbox").mkdir()
    text = GOOD.replace("kind: docker, project: notes, service: web", "kind: demo, anything: 1")
    p = load(write(tmp_path / "sandbox", text))
    assert p.services["web"].platform.kind == "demo"


def test_compress_logs_loads(tmp_path):
    text = plus("  c: {verb: compress_logs, targets: [web], folder: /var/log/web, ratio: 0.8, mode: auto}")
    assert load(write(tmp_path, text)).mode_table()["c"] == "auto"


# ---- every reason is collected before raising ------------------------------------------------------
def test_all_reasons_are_collected_not_only_the_first(tmp_path):
    text = plus(
        '  a: {verb: restart, targets: [db], mode: auto}',
        '  b: {verb: sweep, targets: [web]}',
        '  c: {verb: restart, targets: [ghost]}',
        'surprise: 1',
    )
    reasons = refused(tmp_path, text)
    named(reasons, "actions.a.mode", "stateless")
    named(reasons, "actions.b.verb", "unknown verb")
    named(reasons, "actions.c.targets.0", "ghost")
    named(reasons, "surprise", "unknown top-level key")
    assert len(reasons) == 4
    lines = [r.line for r in reasons]
    assert lines == sorted(lines)  # reported in file order


def test_error_text_lists_each_reason_as_path_line_message(tmp_path):
    with pytest.raises(ProfileError) as e:
        load(write(tmp_path, plus("surprise: 1")))
    assert str(e.value) == "surprise line 8: unknown top-level key `surprise`; the keys are version, app, services, " \
                           "impact, readings, alerts, actions, runbooks, runbook_fallback, recovery, page, prometheus"


def test_a_reading_with_a_failed_service_does_not_pile_on(tmp_path):
    # web's platform is broken; the action targeting it must not also be reported as targeting an undeclared service.
    reasons = refused(tmp_path, GOOD.replace("kind: docker, project: notes, service: web", "kind: docker"))
    assert not any("not a declared service" in r.message for r in reasons)


# ---- secrets never leak into a reason --------------------------------------------------------------
SECRET_VALUES = [SK, GHP, SLACK, AWS, HEX, "hunter2hunter2"]


@pytest.mark.parametrize("secret", SECRET_VALUES)
def test_reasons_never_echo_a_secret(tmp_path, secret):
    text = plus(f"password: {secret}", f'notes: "{secret}"', f"page: {{kind: ntfy, url_env: {secret}}}")
    with pytest.raises(ProfileError) as e:
        load(write(tmp_path, text))
    assert len(e.value.reasons) >= 3
    assert secret not in str(e.value) and all(secret not in r.message for r in e.value.reasons)


def test_ordinary_text_is_not_mistaken_for_a_secret(tmp_path):
    text = GOOD.replace("{name: notes}", "{name: notes, description: 'desk-fan task-queue disk-usage helper'}") + \
        "readings:\n  web.q: {promql: 'http_requests_total_by_status_code_and_method_bucket'}\n" \
        "  web.p: {probe: 'http://web:8000/some/long/path/that/goes/on/and/on/and/on/12345'}\n" \
        "prometheus: {url_env: PROM_URL}\n"
    assert load(write(tmp_path, text)).app.description.startswith("desk-fan")


# ---- the file itself: size, bombs, odd YAML ---------------------------------------------------------
def test_a_file_over_64_kb_is_refused_fast(tmp_path):
    p = write(tmp_path, GOOD + "# " + "x" * 70000 + "\n")
    t = time.perf_counter()
    with pytest.raises(ProfileError) as e:
        load(p)
    assert time.perf_counter() - t < 1.0
    assert "larger than 64 KB" in e.value.reasons[0].message


def test_a_file_just_under_the_cap_still_loads(tmp_path):
    p = write(tmp_path, GOOD + "# " + "x" * (60000) + "\n")
    assert load(p).sha256


def _bomb(levels: int = 9, width: int = 9) -> str:
    lines = ['a0: &a0 ["lol","lol","lol","lol","lol","lol","lol","lol","lol"]']
    for i in range(1, levels):
        lines.append(f"a{i}: &a{i} [" + ",".join([f"*a{i-1}"] * width) + "]")
    return "version: 1\n" + "\n".join(lines) + "\n"


def test_a_yaml_alias_bomb_is_refused_fast(tmp_path):
    text = _bomb()
    assert len(text) < 64 * 1024
    p = write(tmp_path, text)
    t = time.perf_counter()
    with pytest.raises(ProfileError) as e:
        load(p)
    assert time.perf_counter() - t < 1.0
    assert "more than 5000 YAML nodes" in e.value.reasons[0].message


def test_a_self_referencing_alias_is_refused_fast(tmp_path):
    p = write(tmp_path, "version: 1\nloop: &a [*a]\n")
    t = time.perf_counter()
    with pytest.raises(ProfileError) as e:
        load(p)
    assert time.perf_counter() - t < 1.0
    assert "YAML nodes" in e.value.reasons[0].message or "nested deeper than 32" in e.value.reasons[0].message


def test_a_file_just_over_the_node_cap_is_refused_and_just_under_loads(tmp_path):
    def many(n):  # n scalar notes: each `kN: 1` is two nodes
        return GOOD + "".join(f"k{i}: 1\n" for i in range(n))
    under = many(2400)  # about 4800 nodes plus the base file's
    with pytest.raises(ProfileError) as e:
        load(write(tmp_path, many(2600)))
    assert "more than 5000 YAML nodes" in e.value.reasons[0].message
    # under the cap the nodes parse and only the unknown keys are refused
    assert all("unknown top-level key" in r.message for r in refused(tmp_path, under))


def test_deep_nesting_is_refused_not_crashed(tmp_path):
    for depth in (40, 5000):
        p = write(tmp_path, "version: 1\nx: " + "[" * depth + "]" * depth + "\n")
        t = time.perf_counter()
        with pytest.raises(ProfileError) as e:
            load(p)
        assert time.perf_counter() - t < 1.0
        assert "nested deeper than 32" in e.value.reasons[0].message


@pytest.mark.parametrize("text,fragment", [
    ("", "the file is empty"),
    ("- a\n- b\n", "must be a mapping"),
    ("version: 1\n---\nversion: 1\n", "not valid YAML"),
    ("version: [1\n", "not valid YAML"),
    ("version: 1\nx: !!python/object/apply:os.system ['echo hi']\n", "tag"),
    ("version: 1\nx: !custom 5\n", "tags are not allowed"),
    ("base: &b {a: 1}\nversion: 1\nx:\n  <<: *b\n", "merge keys"),
    ("version: 1\nwhen: 2026-11-28\n", "only text, numbers"),
])
def test_odd_yaml_is_refused_with_a_reason(tmp_path, text, fragment):
    reasons = refused(tmp_path, text)
    assert any(fragment in r.message for r in reasons), [str(r) for r in reasons]


def test_a_missing_file_is_a_reason_not_a_crash(tmp_path):
    with pytest.raises(ProfileError) as e:
        load(tmp_path / "nope.yaml")
    assert "cannot read the setup file" in e.value.reasons[0].message


def test_a_non_utf8_file_is_refused(tmp_path):
    p = tmp_path / "bad.yaml"
    p.write_bytes(b"version: 1\nx: \xff\xfe\n")
    with pytest.raises(ProfileError) as e:
        load(p)
    assert "not valid UTF-8" in e.value.reasons[0].message and e.value.reasons[0].line == 2


# ---- runbook_for and mode_table --------------------------------------------------------------------
def test_runbook_for_uses_the_alerts_own_runbook_in_listed_order():
    p = load(EXAMPLES / "clockbot.yaml")
    assert p.runbook_for("HighErrorRate", "web") == ["maint_on", "restart_web"]
    assert p.runbook_for("HighErrorRate", None) == []          # no service = page only (amendment (i))
    assert p.runbook_for("HighErrorRate", "nope") == []         # an undeclared service too


def test_runbook_for_generates_the_service_runbook_in_verb_order():
    p = load(EXAMPLES / "clockbot.yaml")
    # restart_web is listed first in the file, but set_switch comes before restart in VERB_ORDER
    assert p.runbook_for("Anything", "web") == ["maint_on", "maint_off", "restart_web"]
    assert p.runbook_for("Anything", "db") == []
    assert p.runbook_for("Anything", None) == []
    assert p.runbook_for("Anything", "nope") == []


def test_generated_runbook_follows_every_step_of_verb_order(tmp_path):
    text = """\
version: 1
app: {name: a}
services:
  api: {platform: {kind: k8s, namespace: p, deployment: api}, health: "http://api:80/h"}
  other: {platform: {kind: systemd, unit: other.service}}
actions:
  c: {verb: compress_logs, targets: [other], folder: /var/log/other, ratio: 0.9}
  pg: {verb: page}
  s: {verb: scale, targets: [api], max_replicas: 3}
  r2: {verb: restart, targets: [api]}
  ra: {verb: run_action, targets: [api], argv: [/usr/bin/true], when: [{reading: api.up, op: "==", value: 0}]}
  sw: {verb: set_switch, targets: [api], argv: [/usr/bin/true], when: [{reading: api.up, op: "==", value: 0}]}
  rb: {verb: rollback, targets: [api]}
  r1: {verb: restart, targets: [api, other]}
  only_other: {verb: restart, targets: [other]}
"""
    p = load(write(tmp_path, text))
    assert p.runbook_for("X", "api") == ["rb", "sw", "ra", "r2", "r1", "s"]
    assert p.runbook_for("X", "other") == ["r1", "only_other", "c"]
    assert [v for v in VERB_ORDER] == ["rollback", "set_switch", "run_action", "start", "restart", "scale", "compress_logs"]


def test_mode_table_is_a_copy_in_file_order():
    p = load(EXAMPLES / "clockbot.yaml")
    t = p.mode_table()
    assert list(t) == ["restart_web", "maint_on", "maint_off"]
    t["restart_web"] = "auto"
    assert p.mode_table()["restart_web"] == "watch"


# ---- the command line ------------------------------------------------------------------------------
def _cli(path: Path):
    return subprocess.run([sys.executable, "-m", "clockbot.profile", str(path)], cwd=ROOT,
                          capture_output=True, text=True, timeout=30)


def test_cli_prints_a_summary_and_exits_0_for_the_sample():
    r = _cli(EXAMPLES / "clockbot.yaml")
    assert r.returncode == 0, r.stdout + r.stderr
    for want in ("OK", "services (2)", "restart_web: restart -> web  mode watch", "HighErrorRate: maint_on, restart_web"):
        assert want in r.stdout


def test_cli_prints_each_reason_and_exits_1_for_a_bad_file(tmp_path):
    p = write(tmp_path, plus("  x: {verb: restart, targets: [db], mode: auto}", "surprise: 1"))
    r = _cli(p)
    assert r.returncode == 1
    out = r.stdout.splitlines()
    assert "actions.x.mode line 8: x: mode auto needs `stateless: true` on service db" in out
    assert any(l.startswith("surprise line 9: unknown top-level key") for l in out)


def test_cli_without_a_file_exits_2():
    r = subprocess.run([sys.executable, "-m", "clockbot.profile"], cwd=ROOT, capture_output=True, text=True, timeout=30)
    assert r.returncode == 2


# ---- the loader reads nothing but the file ----------------------------------------------------------
def test_the_loader_does_not_touch_the_network_or_the_environment(tmp_path, monkeypatch):
    import socket
    def no_net(*a, **k):
        raise AssertionError("the loader opened a socket")
    monkeypatch.setattr(socket, "socket", no_net)
    monkeypatch.setenv("MAINT_URL", "http://example.invalid")
    monkeypatch.delenv("AM_TOKEN", raising=False)  # an env var named in the file need not exist
    assert load(EXAMPLES / "clockbot.yaml").page.url_env == "NTFY_URL"


def test_product_code_names_no_sandbox_word():
    import re
    banned = re.compile(r"\b(shop|shop-blue|shop-green|payments|degraded_mode|recommendations|checkout|"
                        r"switch_back|toxiproxy|active_color|blue|green)\b", re.I)
    for f in (ROOT / "clockbot" / "profile").glob("*.py"):
        assert not banned.search(f.read_text(encoding="utf-8")), f


# =====================================================================================================
# Round 2 (part 0b). Each block below was written before the code it covers and failed on the round 1 loader.
# =====================================================================================================
LOG_BASE = "version: 1\napp: {name: a}\nservices:\n  web: {platform: {kind: docker, project: n, service: web}}\n"


def no_echo(reasons: list[Reason], value: str) -> None:
    assert all(value not in r.message and value not in r.path for r in reasons), [str(r) for r in reasons]


# ---- 2. log readings: `service:` may be left out ------------------------------------------------------
def test_a_log_reading_takes_its_service_from_the_id_prefix(tmp_path):
    text = LOG_BASE + "readings:\n  web.error_lines: {log_count: 'ERROR'}\n  web.last_error: {log_text: 'ERROR'}\n" \
                      "  web.other: {log_count: 'WARN', service: web}\n"
    p = load(write(tmp_path, text))
    assert [p.readings[k].service for k in ("web.error_lines", "web.last_error", "web.other")] == ["web"] * 3
    assert p.readings["web.error_lines"].trust == "TRUSTED" and p.readings["web.last_error"].trust == "UNTRUSTED"


def test_a_log_reading_whose_prefix_is_not_a_service_is_refused_with_both_ways_out(tmp_path):
    text = LOG_BASE + "readings:\n  errors.lines: {log_count: 'ERROR'}\n  plain_errors: {log_text: 'ERROR'}\n"
    reasons = refused(tmp_path, text)
    for rid, line in (("errors.lines", 6), ("plain_errors", 7)):
        r = named(reasons, f"readings.{rid}", rid, "give it `service:`", "start its id with a declared service id", line=line)
        assert r.message.startswith(f"{rid}: ")


def test_a_given_service_must_be_declared_even_with_a_good_prefix(tmp_path):
    reasons = refused(tmp_path, LOG_BASE + "readings:\n  web.e: {log_count: 'E', service: nope}\n")
    named(reasons, "readings.web.e.service", "web.e:", "`nope`", "not a declared service", line=6)


@pytest.mark.parametrize("reading,fragments", [
    ("{log_text: 'E', service: nope}", ("UNTRUSTED", "log_text")),        # declared kind, failed on its service
    ("{log_text: 'E', promql: 'up'}", ("UNTRUSTED",)),                    # two kinds: failed, still not TRUSTED
    ("{http_body: 'http://web/x', service: web}", ("UNTRUSTED", "http_body")),  # failed: service on a non-log reading
])
def test_a_failed_reading_is_judged_by_its_raw_kind_key(tmp_path, reading, fragments):
    text = LOG_BASE + f"readings:\n  web.r: {reading}\n" \
        "actions:\n  x: {verb: run_action, targets: [web], argv: [/usr/bin/true], " \
        'when: [{reading: web.r, op: ">", value: 1}]}\n'
    reasons = refused(tmp_path, text)
    named(reasons, "actions.x.when.0.reading", "x:", "web.r", *fragments, line=8)


def test_a_failed_log_count_reading_still_counts_as_a_log_count(tmp_path):
    text = LOG_BASE + "readings:\n  web.r: {log_count: 'E', service: nope}\n" \
        "actions:\n  x: {verb: run_action, targets: [web], argv: [/usr/bin/true], " \
        'when: [{reading: web.r, op: ">", value: 1}]}\n'
    reasons = refused(tmp_path, text)
    named(reasons, "readings.web.r.service", "`nope`")
    named(reasons, "actions.x.when", "x:", "log count is never the only input", line=8)


# ---- 3. every refusal states the whole limit -----------------------------------------------------------
def test_a_budget_that_is_not_a_string_says_what_a_budget_looks_like(tmp_path):
    for value in ("2", "true", "[2]", "{a: 1}", "2.5"):
        r = named(refused(tmp_path, plus(f"  x: {{verb: restart, targets: [web], budget: {value}}}")), "actions.x.budget", "x:", line=8)
        assert '"<n>/h" or "<n>/day"' in r.message and "n from 1 to 100" in r.message, r.message


@pytest.mark.parametrize("what,edit,path,limit", [
    ("hold_s", lambda t: t.replace("{name: notes}", "{name: notes, hold_s: 601}"), "app.hold_s", "from 0 to 600"),
    ("hold_s-neg", lambda t: t.replace("{name: notes}", "{name: notes, hold_s: -1}"), "app.hold_s", "from 0 to 600"),
    ("hold_s-text", lambda t: t.replace("{name: notes}", "{name: notes, hold_s: slow}"), "app.hold_s", "from 0 to 600"),
    ("hold_s-float", lambda t: t.replace("{name: notes}", "{name: notes, hold_s: 1.5}"), "app.hold_s", "from 0 to 600"),
    ("for_s", lambda t: plus("impact:", '  - {reading: web.up, op: "==", value: 1, for_s: 3601}'), "impact.0.for_s", "from 0 to 3600"),
    ("for_s-neg", lambda t: plus("impact:", '  - {reading: web.up, op: "==", value: 1, for_s: -5}'), "impact.0.for_s", "from 0 to 3600"),
    ("port", lambda t: t.replace("kind: docker, project: notes, service: web", "kind: process, port: 70000"),
     "services.web.platform.port", "from 1 to 65535"),
    ("ratio", lambda t: plus("  c: {verb: compress_logs, targets: [web], folder: /var/log/w, ratio: 1.5}"),
     "actions.c.ratio", "from 0 to 1"),
    ("max_replicas", lambda t: plus("  s: {verb: restart, targets: [web], max_replicas: 0}"),
     "actions.s.max_replicas", "from 1 to 10000"),
    ("min_replicas", lambda t: plus("  s: {verb: restart, targets: [web], min_replicas: -1}"),
     "actions.s.min_replicas", "from 0 to 10000"),
    ("resolve_after_s", lambda t: plus("alerts:", "  sources: [{id: b, kind: builtin, resolve_after_s: 30}]"),
     "alerts.sources.0.resolve_after_s", "from 60 to 86400"),
    ("resolve_after_s-high", lambda t: plus("alerts:", "  sources: [{id: b, kind: builtin, resolve_after_s: 86401}]"),
     "alerts.sources.0.resolve_after_s", "from 60 to 86400"),
    ("max_skew_s", lambda t: plus("alerts:", "  sources: [{id: c, kind: checkly, secret_env: C_SECRET, max_skew_s: 0}]"),
     "alerts.sources.0.max_skew_s", "from 1 to 3600"),
    ("max_skew_s-high", lambda t: plus("alerts:", "  sources: [{id: c, kind: checkly, secret_env: C_SECRET, max_skew_s: 3601}]"),
     "alerts.sources.0.max_skew_s", "from 1 to 3600"),
    ("max_len", lambda t: plus("  x: {verb: restart, targets: [web], params: {n: {regex: '^a+$', max_len: 201}}}"),
     "actions.x.params.n.max_len", "from 1 to 200"),
    ("max_len-zero", lambda t: plus("  x: {verb: restart, targets: [web], params: {n: {regex: '^a+$', max_len: 0}}}"),
     "actions.x.params.n.max_len", "from 1 to 200"),
])
def test_an_out_of_range_number_says_from_lo_to_hi(tmp_path, what, edit, path, limit):
    r = named(refused(tmp_path, edit(GOOD)), path)
    assert limit in r.message, r.message


def test_an_unknown_platform_kind_names_the_value_and_lists_the_known_ones(tmp_path):
    r = named(refused(tmp_path, GOOD.replace("kind: docker, project: notes, service: web", "kind: mainframe")),
              "services.web.platform", "platform `kind`", "`mainframe`", line=4)
    for k in ("docker", "systemd", "process", "k8s", "vercel", "render", "railway", "netlify", "cloudflare", "fly", "heroku"):
        assert k in r.message
    named(refused(tmp_path, GOOD.replace("kind: docker, project: notes, service: web", "project: notes")),
          "services.web.platform", "platform `kind`", "docker", line=4)


def test_an_unknown_alert_kind_names_the_value_and_lists_the_known_ones(tmp_path):
    r = named(refused(tmp_path, plus("alerts:", "  sources: [{id: x, kind: pagerduty, secret_env: X_SECRET}]")),
              "alerts.sources.0", "`pagerduty`", line=9)
    for k in ("builtin", "alertmanager", "grafana", "generic", "uptime_kuma", "sentry", "checkly", "sns"):
        assert k in r.message
    named(refused(tmp_path, plus("alerts:", "  sources: [{id: x, secret_env: X_SECRET}]")),
          "alerts.sources.0", "`kind`", "alertmanager", line=9)


def test_an_unknown_auth_names_the_value_and_lists_the_known_ones(tmp_path):
    g = plus("alerts:", "  sources: [{id: g, kind: grafana, secret_env: G_SECRET, auth: basic}]")
    named(refused(tmp_path, g), "alerts.sources.0.auth", "`basic`", "signature", "bearer", line=9)
    h = plus("alerts:", "  sources: [{id: g, kind: generic, secret_env: G_SECRET, auth: mtls, fields: {name: a, status: b, service: c, fingerprint: d},",
             "             firing_values: [x], resolved_values: [y]}]")
    named(refused(tmp_path, h), "alerts.sources.0.auth", "`mtls`", "bearer", "hmac")


@pytest.mark.parametrize("bad", ["a b", SK, GHP, "x" * 65, "has/slash"])
def test_a_value_that_is_not_id_shaped_or_looks_secret_is_never_echoed(tmp_path, bad):
    reasons = refused(tmp_path, GOOD.replace("kind: docker, project: notes, service: web", f'kind: "{bad}"'))
    named(reasons, "services.web.platform", "platform `kind`", "this value")
    no_echo(reasons, bad)
    reasons = refused(tmp_path, plus("alerts:", f'  sources: [{{id: x, kind: "{bad}", secret_env: X_SECRET}}]'))
    named(reasons, "alerts.sources.0", "this value")
    no_echo(reasons, bad)
    if len(bad) <= 64:  # a longer verb fails the length rule first
        reasons = refused(tmp_path, plus(f'  x: {{verb: "{bad}", targets: [web]}}'))
        named(reasons, "actions.x.verb", "this value")
        no_echo(reasons, bad)
    reasons = refused(tmp_path, plus("impact:", f'  - {{reading: "{bad}", op: "==", value: 1}}'))
    named(reasons, "impact.0.reading", "this value")
    no_echo(reasons, bad)


def test_an_id_shaped_value_is_echoed(tmp_path):
    named(refused(tmp_path, plus("  x: {verb: sweep.v2, targets: [web]}")), "actions.x.verb", "`sweep.v2`")


# ---- 4. mistakes reported together -------------------------------------------------------------------
def test_an_action_that_fails_schema_still_gets_the_ceiling_check(tmp_path):
    reasons = refused(tmp_path, plus("  x: {verb: restart, targets: [db], mode: auto, budget: 500/h}"))
    named(reasons, "actions.x.budget", "x:", line=8)
    named(reasons, "actions.x.mode", "x:", "mode auto needs `stateless: true` on service db", line=8)


def test_an_action_that_fails_schema_still_gets_the_target_and_undo_checks(tmp_path):
    reasons = refused(tmp_path, plus("  x: {verb: restart, targets: [web, ghost], undo: nothing, hold: 3, budget: 0/h}"))
    named(reasons, "actions.x.targets.1", "x:", "`ghost`", "not a declared service")
    named(reasons, "actions.x.undo", "x:", "`nothing`", "not a declared action")
    named(reasons, "actions.x.hold", "unknown key")
    named(reasons, "actions.x.budget", "n from 1 to 100")


def test_a_shell_argv_error_and_a_when_error_are_reported_with_the_other_checks(tmp_path):
    reasons = refused(tmp_path, plus(
        '  x: {verb: run_action, targets: [web], argv: ["/bin/sh", "-c", "reboot"], mode: auto,'
        ' when: [{reading: db.up, op: "=~", value: 1}, {reading: web.nope, op: "==", value: 1}]}'))
    named(reasons, "actions.x.argv", "`sh -c`")
    named(reasons, "actions.x.when.0.op", "`op`")
    named(reasons, "actions.x.mode", "mode auto needs `reversible: true`")
    named(reasons, "actions.x.mode", "mode auto needs `undo`")


def test_a_dropped_field_does_not_pile_on_a_missing_field_reason(tmp_path):
    scale = "version: 1\napp: {name: a}\nservices:\n  api: {platform: {kind: k8s, namespace: p, deployment: api}}\n"
    reasons = refused(tmp_path, scale + "actions:\n  g: {verb: scale, targets: [api], max_replicas: 0}\n")
    assert not any("needs `max_replicas`" in r.message for r in reasons), [str(r) for r in reasons]
    named(reasons, "actions.g.max_replicas", "from 1 to 10000")
    reasons = refused(tmp_path, plus('  x: {verb: set_switch, targets: [web], argv: "/usr/bin/true; reboot", '
                                     f'when: {WHEN_DB_DOWN}}}'))
    assert not any("needs one of" in r.message for r in reasons), [str(r) for r in reasons]
    reasons = refused(tmp_path, plus('  x: {verb: run_action, targets: [web], argv: [/usr/bin/true], when: [{reading: db.up, op: "=~", value: 1}]}'))
    assert not any("needs at least one `when`" in r.message for r in reasons), [str(r) for r in reasons]
    reasons = refused(tmp_path, plus("  x: {verb: restart, targets: [web, 7]}"))
    assert not any("needs at least one service" in r.message for r in reasons), [str(r) for r in reasons]


def test_the_verb_less_action_is_reported_once_and_does_not_crash(tmp_path):
    reasons = refused(tmp_path, plus("  x: {targets: [web], mode: auto}"))
    named(reasons, "actions.x.verb", "missing required field `verb`")


def test_no_reason_is_reported_twice(tmp_path):
    seen_any = 0
    for f in sorted((ROOT / "tests" / "profile" / "bad").glob("*.yaml")):
        if f.stem in ("file_over_64kb", "yaml_alias_bomb", "yaml_node_count_over_5000"):
            continue
        text = f.read_text(encoding="utf-8")
        if "@SECRET@" in text:  # these need a value of the right shape; test_contract.py covers them
            continue
        with pytest.raises(ProfileError) as e:
            load(write(tmp_path, text))
        keys = [(r.path, r.line, r.message) for r in e.value.reasons]
        assert len(keys) == len(set(keys)), f"{f.name}: " + "\n".join(str(r) for r in e.value.reasons)
        seen_any += 1
    assert seen_any > 50


def test_a_reason_found_twice_is_reported_once():
    from clockbot.profile.load import _unique
    r1, r2 = Reason("a.b", 3, "m"), Reason("a.b", 3, "m")
    assert _unique([r1, Reason("a.c", 3, "m"), r2]) == [r1, Reason("a.c", 3, "m")]


# ---- 5. action params ----------------------------------------------------------------------------------
FLAG_BODY = '{name: "{flag}", value: "{value}"}'
FLAG_PARAMS = '{flag: {enum: [a, b]}, value: {regex: "^[0-9]{1,3}$", max_len: 3}}'


def flag_action(body: str = FLAG_BODY, params: str = FLAG_PARAMS, extra: str = "", name: str = "set_flag",
                targets: str = "[web]", verb: str = "set_switch") -> str:
    return (f'  {name}: {{verb: {verb}, targets: {targets}, http: {{method: POST, url: "http://web:8000/flag", body: {body}}}, '
            f"when: {WHEN_DB_DOWN}, params: {params}{extra}}}")


def test_declared_params_load_and_are_exposed(tmp_path):
    p = load(write(tmp_path, plus(flag_action())))
    a = p.actions["set_flag"]
    assert set(a.params) == {"flag", "value"}
    assert a.params["flag"].enum == ("a", "b") and a.params["flag"].regex is None
    assert a.params["value"].regex == "^[0-9]{1,3}$" and a.params["value"].max_len == 3
    assert list(a.all_params()) == ["flag", "value"]          # one target: no implicit `service`
    assert a.params_one_of == ()
    assert p.actions["restart_web"].params == {} and p.actions["restart_web"].all_params() == {}


def test_a_two_target_action_gets_an_implicit_service_param_in_target_order(tmp_path):
    text = plus("  both: {verb: restart, targets: [db, web], mode: watch}")
    a = load(write(tmp_path, text)).actions["both"]
    assert a.params == {}                                      # `params` holds what the file declares
    assert list(a.all_params()) == ["service"] and a.all_params()["service"].enum == ("db", "web")
    b = load(write(tmp_path, plus(flag_action(targets="[web, db]")))).actions["set_flag"]
    assert list(b.all_params()) == ["flag", "value", "service"] and b.all_params()["service"].enum == ("web", "db")


@pytest.mark.parametrize("targets", ["[web]", "[web, db]"])
def test_declaring_service_yourself_fails_the_load(tmp_path, targets):
    reasons = refused(tmp_path, plus(flag_action(params='{service: {enum: [web]}}', body="{}", targets=targets)))
    named(reasons, "actions.set_flag.params.service", "set_flag:", "service", "implicit", line=8)


@pytest.mark.parametrize("spec,fragments", [
    ("{regex: 'abc', max_len: 5}", ("regex", "anchored", "^")),
    ("{regex: '^abc', max_len: 5}", ("regex", "anchored")),
    ("{regex: 'abc$', max_len: 5}", ("regex", "anchored")),
    ("{regex: '^abc\\$', max_len: 5}", ("regex", "anchored")),          # the final $ is escaped: a literal dollar
    ("{regex: '^(abc$', max_len: 5}", ("regex", "compile")),
    ("{regex: '^[a-$', max_len: 5}", ("regex", "compile")),
    ("{regex: '^a+$'}", ("max_len",)),
    ("{regex: '^a+$', max_len: 201}", ("from 1 to 200",)),
    ("{regex: '^a+$', max_len: 0}", ("from 1 to 200",)),
    ("{regex: '^a+$', max_len: 5, enum: [a]}", ("exactly one of", "enum", "regex")),
    ("{}", ("exactly one of", "enum", "regex")),
    ("{enum: []}", ("enum", "at least one")),
    ("{enum: [1, 2]}", ("string",)),
    ("{enum: [a], max_len: 5}", ("max_len", "regex")),
    ("{enum: [a], flavour: 1}", ("unknown key `flavour`",)),
    ("{regex: 5, max_len: 5}", ("string",)),
])
def test_a_bad_param_spec_fails_the_load_with_the_rule(tmp_path, spec, fragments):
    reasons = refused(tmp_path, plus(f'  x: {{verb: restart, targets: [web], params: {{n: {spec}}}}}'))
    r = [r for r in reasons if r.path.startswith("actions.x.params.n")]
    assert r, [str(r) for r in reasons]
    assert all(f in " ".join(x.message for x in r) for f in fragments), [str(x) for x in r]
    assert all(x.line == 8 for x in r)


def test_a_param_name_must_be_an_id(tmp_path):
    reasons = refused(tmp_path, plus('  x: {verb: restart, targets: [web], params: {"a b": {enum: [a]}}}'))
    assert any(r.path.startswith("actions.x.params") for r in reasons), [str(r) for r in reasons]


def test_a_param_may_be_used_only_as_a_whole_token(tmp_path):
    ok = plus('  x: {verb: run_action, targets: [web], argv: ["/usr/bin/tool", "--flag", "{flag}", "{value}"], '
              f'when: {WHEN_DB_DOWN}, params: {FLAG_PARAMS}}}')
    assert load(write(tmp_path, ok)).actions["x"].argv == ("/usr/bin/tool", "--flag", "{flag}", "{value}")
    nested = flag_action(body='{a: {b: ["{flag}", {c: "{value}"}]}, n: 3, ok: true}')
    assert load(write(tmp_path, plus(nested))).actions["set_flag"].http.body["n"] == 3
    # `{`, `}` and `{{.Names}}` that are not a name stay literal text
    lit = plus('  x: {verb: run_action, targets: [web], argv: ["/usr/bin/tool", "--format={{.Names}}", "{ }", "{1}"], '
               f'when: {WHEN_DB_DOWN}}}')
    assert load(write(tmp_path, lit))


@pytest.mark.parametrize("where,line", [
    ('argv: ["/usr/bin/tool", "--flag={flag}"]', "argv"),
    ('argv: ["/usr/bin/tool", "{flag} now"]', "argv"),
    ('argv: ["/usr/bin/tool", "{ghost}"]', "argv"),
    ('argv: ["/usr/bin/tool", "{service}"]', "argv"),               # one target: no implicit service
    ('argv: ["/usr/bin/tool", "{{flag}}"]', "argv"),
    ('http: {method: POST, url: "http://web/x", body: {a: "v={flag}"}}', "http"),
    ('http: {method: POST, url: "http://web/x", body: {a: {b: ["{ghost}"]}}}', "http"),
    ('http: {method: POST, url: "http://web/{flag}", body: {a: 1}}', "http"),
])
def test_a_param_inside_a_longer_string_or_undeclared_fails_the_load(tmp_path, where, line):
    text = plus(f'  x: {{verb: run_action, targets: [web], {where}, when: {WHEN_DB_DOWN}, params: {FLAG_PARAMS}}}')
    reasons = refused(tmp_path, text)
    r = [r for r in reasons if r.path.startswith(f"actions.x.{line}")]
    assert r and all("x:" in x.message and "{" in x.message for x in r), [str(x) for x in reasons]
    assert r[0].line == 8


def test_service_token_works_in_a_two_target_action(tmp_path):
    text = plus('  x: {verb: run_action, targets: [web, db], argv: ["/usr/bin/tool", "{service}"], mode: watch, '
                f'when: {WHEN_DB_DOWN}}}')
    assert load(write(tmp_path, text)).actions["x"].all_params()["service"].enum == ("web", "db")


ONE_OF = '[{flag: a, value: "1"}, {flag: b, value: "22"}]'


def test_params_one_of_loads_and_is_exposed(tmp_path):
    p = load(write(tmp_path, plus(flag_action(extra=f", params_one_of: {ONE_OF}"))))
    assert p.actions["set_flag"].params_one_of == ({"flag": "a", "value": "1"}, {"flag": "b", "value": "22"})


@pytest.mark.parametrize("entries,fragments", [
    ("[]", ("params_one_of", "empty")),
    ("[{flag: a, value: '1'}, {flag: c, value: '1'}]", ("flag", "enum", "`c`")),              # off the enum
    ("[{flag: a, value: 'abc'}]", ("value", "regex")),                                          # regex miss
    ("[{flag: a, value: '1234'}]", ("value", "max_len")),                                       # over max_len
    ("[{flag: a, value: '1', ghost: x}]", ("ghost", "declared param")),
    ("[{flag: a, value: '1', service: web}]", ("service", "implicit")),
    ("[{flag: a}]", ("value", "every declared param")),
    ("[{flag: 1, value: '1'}]", ("string",)),
    ("[{}]", ("every declared param",)),
    ("{flag: a, value: '1'}", ("list",)),
])
def test_a_bad_params_one_of_fails_the_load_with_the_rule(tmp_path, entries, fragments):
    reasons = refused(tmp_path, plus(flag_action(extra=f", params_one_of: {entries}")))
    r = [r for r in reasons if r.path.startswith("actions.set_flag.params_one_of")]
    assert r, [str(x) for x in reasons]
    assert all(f in " ".join(x.message for x in r) for f in fragments), [str(x) for x in r]
    assert all("set_flag:" in x.message and x.line == 8 for x in r if x.path != "actions.set_flag.params_one_of")


def test_params_one_of_without_declared_params_fails(tmp_path):
    reasons = refused(tmp_path, plus('  x: {verb: restart, targets: [web], params_one_of: [{a: b}]}'))
    named(reasons, "actions.x.params_one_of.0", "x:", "`a`", "declared param")


def test_a_failed_params_field_does_not_pile_on_token_reasons(tmp_path):
    reasons = refused(tmp_path, plus('  x: {verb: run_action, targets: [web], argv: ["/usr/bin/tool", "{flag}"], '
                                     f'when: {WHEN_DB_DOWN}, params: {{flag: {{enum: []}}}}}}'))
    assert not any("not a declared param" in r.message for r in reasons), [str(r) for r in reasons]
    named(reasons, "actions.x.params.flag.enum", "enum")


# ---- 5. check_request: the one home of request-param rules ---------------------------------------------
@pytest.fixture()
def acts(tmp_path):
    text = plus(
        flag_action(extra=f", params_one_of: {ONE_OF}"),
        "  both: {verb: restart, targets: [db, web]}",
        "  plain: {verb: restart, targets: [web]}",
        flag_action(name="free", body='{f: "{flag}", n: "{n}"}', params='{flag: {enum: [a, b]}, n: {regex: "^[a-z]{1,5}$", max_len: 5}}'),
    )
    return load(write(tmp_path, text)).actions


def cr(acts, name, params):
    from clockbot.profile import check_request
    return check_request(acts[name], params)


def test_check_request_allows_a_good_request(acts):
    assert cr(acts, "set_flag", {"flag": "a", "value": "1"}) == []
    assert cr(acts, "set_flag", {"value": "22", "flag": "b"}) == []
    assert cr(acts, "both", {"service": "web"}) == [] and cr(acts, "both", {"service": "db"}) == []
    assert cr(acts, "plain", {}) == []
    assert cr(acts, "free", {"flag": "b", "n": "abcde"}) == []


def test_check_request_unknown_and_missing_names(acts):
    r = cr(acts, "set_flag", {"flag": "a", "value": "1", "extra": "x"})
    assert len(r) >= 1 and any("`extra`" in x and "unknown" in x for x in r)
    r = cr(acts, "free", {"flag": "a"})
    assert r == [x for x in r if "`n`" in x and "missing" in x] and len(r) == 1
    assert any("`flag`" in x and "missing" in x for x in cr(acts, "free", {"n": "ab"}))
    assert any("unknown" in x for x in cr(acts, "plain", {"anything": "x"}))
    assert any("missing" in x and "`service`" in x for x in cr(acts, "both", {}))


def test_check_request_a_non_id_name_is_not_echoed(acts):
    r = cr(acts, "plain", {"a b/c": "x", SK: "y"})
    assert len(r) == 2 and all("unknown" in x for x in r)
    assert all("a b/c" not in x and SK not in x for x in r)


def test_check_request_not_a_string(acts):
    for bad in (1, 1.5, True, None, ["a"], {"a": 1}):
        r = cr(acts, "free", {"flag": bad, "n": "ab"})
        assert len(r) == 1 and "`flag`" in r[0] and "string" in r[0], (bad, r)


def test_check_request_off_the_enum_and_regex_miss_and_over_max_len(acts):
    r = cr(acts, "free", {"flag": "zzz", "n": "ab"})
    assert len(r) == 1 and "`flag`" in r[0] and "a, b" in r[0] and "zzz" not in r[0]
    r = cr(acts, "free", {"flag": "a", "n": "AB"})
    assert len(r) == 1 and "`n`" in r[0] and "^[a-z]{1,5}$" in r[0]
    r = cr(acts, "free", {"flag": "a", "n": "abcdef"})
    assert len(r) == 1 and "`n`" in r[0] and "max_len" in r[0] and "5" in r[0]
    r = cr(acts, "free", {"flag": "a", "n": "ab\n"})
    assert len(r) == 1 and "`n`" in r[0]                         # `$` must not let a trailing newline through
    r = cr(acts, "both", {"service": "api"})
    assert len(r) == 1 and "`service`" in r[0] and "db, web" in r[0]


def test_check_request_a_request_value_is_never_echoed(acts):
    r = cr(acts, "free", {"flag": GHP, "n": SK})
    assert len(r) == 2 and all(GHP not in x and SK not in x for x in r)


def test_check_request_params_one_of(acts):
    r = cr(acts, "set_flag", {"flag": "a", "value": "22"})          # each value is fine on its own
    assert len(r) == 1 and "allowed combinations" in r[0] and "`flag`" in r[0] and "`value`" in r[0]
    assert cr(acts, "set_flag", {"flag": "b", "value": "22"}) == []
    r = cr(acts, "set_flag", {"flag": "q", "value": "22"})          # an off-enum value gets its own reason
    assert any("`flag`" in x for x in r)


def test_check_request_service_given_to_a_single_target_action(acts):
    r = cr(acts, "plain", {"service": "web"})
    assert len(r) == 1 and "`service`" in r[0] and "one target" in r[0]
    r = cr(acts, "set_flag", {"flag": "a", "value": "1", "service": "web"})
    assert any("`service`" in x and "one target" in x for x in r)


def test_check_request_params_one_of_ignores_service(tmp_path):
    text = plus(flag_action(targets="[web, db]", extra=f", params_one_of: {ONE_OF}"))
    a = load(write(tmp_path, text)).actions["set_flag"]
    from clockbot.profile import check_request
    assert check_request(a, {"flag": "a", "value": "1", "service": "db"}) == []
    assert any("allowed combinations" in x for x in check_request(a, {"flag": "b", "value": "1", "service": "db"}))


def test_check_request_a_non_mapping_is_one_reason(acts):
    for bad in (None, [], "a=b"):
        r = cr(acts, "plain", bad)
        assert len(r) == 1 and "mapping" in r[0]


def test_check_request_touches_nothing_outside_its_arguments():
    import inspect
    import clockbot.profile.params as mod
    src = inspect.getsource(mod)
    for banned in ("import os", "import socket", "open(", "subprocess", "environ", "time.time"):
        assert banned not in src, banned


# ---- 6. alert source fields ----------------------------------------------------------------------------
GEN_FIELDS = "{name: alert.name, status: alert.status, service: alert.service, fingerprint: alert.id}"
GEN = (f"{{id: g, kind: generic, secret_env: G_SECRET, auth: hmac, fields: {GEN_FIELDS}, "
       "firing_values: [firing], resolved_values: [ok]}")


def sources(*srcs: str) -> str:
    return plus("alerts:", "  sources: [" + ", ".join(srcs) + "]")


def one(tmp_path, src: str):
    return load(write(tmp_path, sources(src))).alerts.sources[0]


def test_each_kind_loads_with_its_defaults(tmp_path):
    b = one(tmp_path, "{id: b, kind: builtin}")
    assert (b.kind, b.rules, b.resolve_after_s) == ("builtin", "on", 900) and not hasattr(b, "secret_env")
    a = one(tmp_path, "{id: a, kind: alertmanager, secret_env: AM_TOKEN}")
    assert (a.service_label, a.resolve_after_s, a.secret_env) == ("service", 15300, "AM_TOKEN")
    g = one(tmp_path, "{id: g, kind: grafana, secret_env: G_SECRET, auth: signature}")
    assert (g.auth, g.service_label, g.signature_header, g.timestamp_header, g.max_skew_s) == \
        ("signature", "service", "X-Grafana-Alerting-Signature", None, 300)
    g2 = one(tmp_path, "{id: g, kind: grafana, secret_env: G_SECRET, auth: bearer, service_label: team, "
                       "signature_header: X-Sig, timestamp_header: X-Ts, max_skew_s: 3600, resolve_after_s: 60}")
    assert (g2.auth, g2.service_label, g2.signature_header, g2.timestamp_header, g2.max_skew_s, g2.resolve_after_s) == \
        ("bearer", "team", "X-Sig", "X-Ts", 3600, 60)
    u = one(tmp_path, "{id: u, kind: uptime_kuma, secret_env: UK_TOKEN}")
    assert (u.kind, u.resolve_after_s) == ("uptime_kuma", 900)
    s = one(tmp_path, "{id: s, kind: sentry, secret_env: SENTRY_SECRET, resolve_after_s: 86400}")
    assert s.resolve_after_s == 86400
    c = one(tmp_path, "{id: c, kind: checkly, secret_env: CK_SECRET}")
    assert (c.max_skew_s, c.resolve_after_s) == (900, 900)
    n = one(tmp_path, GEN)
    assert (n.auth, n.max_skew_s, n.ignored_values, n.firing_values, n.resolved_values) == ("hmac", 300, (), ("firing",), ("ok",))
    assert n.fields.name == "alert.name" and n.fields.items is None and n.fields.starts_at is None


def test_a_generic_source_with_every_field_and_ignored_values_loads(tmp_path):
    full = ("{id: g, kind: generic, secret_env: G_SECRET, auth: bearer, max_skew_s: 1, "
            "fields: {items: data.events, name: n, status: s.0.code, service: svc, fingerprint: fp, starts_at: t, "
            "severity: sev, summary: sum_x}, firing_values: ['0', 'true', down], resolved_values: ['1'], ignored_values: [pending, maint]}")
    n = one(tmp_path, full)
    assert n.fields.items == "data.events" and n.fields.status == "s.0.code" and n.fields.summary == "sum_x"
    assert n.ignored_values == ("pending", "maint") and n.firing_values == ("0", "true", "down") and n.max_skew_s == 1


def test_the_sample_file_has_a_generic_source_with_fields_and_an_alertmanager_one():
    full = load(EXAMPLES / "clockbot.yaml")
    kinds = {s.id: s for s in full.alerts.sources}
    assert kinds["am"].kind == "alertmanager" and kinds["am"].secret_env == "AM_TOKEN"
    gen = [s for s in full.alerts.sources if s.kind == "generic"]
    assert len(gen) == 1 and gen[0].fields.name and gen[0].firing_values and gen[0].resolved_values


@pytest.mark.parametrize("src,path,fragments", [
    ("{id: s, kind: sentry, secret_env: S_SECRET, auth: bearer}", "alerts.sources.0.auth", ("unknown key `auth`",)),
    ("{id: s, kind: sentry, secret_env: S_SECRET, service_label: x}", "alerts.sources.0.service_label", ("unknown key",)),
    ("{id: s, kind: sentry, secret_env: S_SECRET, max_skew_s: 5}", "alerts.sources.0.max_skew_s", ("unknown key",)),
    ("{id: b, kind: builtin, secret_env: B_SECRET}", "alerts.sources.0.secret_env", ("no HTTP route", "secret_env")),
    ("{id: b, kind: builtin, service_label: x}", "alerts.sources.0.service_label", ("unknown key",)),
    ("{id: a, kind: alertmanager, secret_env: A_SECRET, rules: off}", "alerts.sources.0.rules", ("unknown key",)),
    ("{id: a, kind: alertmanager, secret_env: A_SECRET, auth: bearer}", "alerts.sources.0.auth", ("unknown key",)),
    ("{id: a, kind: alertmanager, secret_env: A_SECRET, fields: {name: a}}", "alerts.sources.0.fields", ("unknown key",)),
    ("{id: a, kind: alertmanager, secret_env: A_SECRET, max_skew_s: 5}", "alerts.sources.0.max_skew_s", ("unknown key",)),
    ("{id: u, kind: uptime_kuma, secret_env: U_SECRET, fields: " + GEN_FIELDS + "}", "alerts.sources.0.fields", ("unknown key",)),
    ("{id: u, kind: uptime_kuma, secret_env: U_SECRET, auth: hmac}", "alerts.sources.0.auth", ("unknown key",)),
    ("{id: c, kind: checkly, secret_env: C_SECRET, auth: bearer}", "alerts.sources.0.auth", ("unknown key",)),
    ("{id: c, kind: checkly, secret_env: C_SECRET, signature_header: X}", "alerts.sources.0.signature_header", ("unknown key",)),
    ("{id: g, kind: grafana, secret_env: G_SECRET, auth: bearer, fields: " + GEN_FIELDS + "}", "alerts.sources.0.fields", ("unknown key",)),
    ("{id: g, kind: grafana, secret_env: G_SECRET, auth: bearer, firing_values: [a]}", "alerts.sources.0.firing_values", ("unknown key",)),
    ("{id: g, kind: generic, secret_env: G_SECRET, auth: hmac, field_map: {a: b}, fields: " + GEN_FIELDS
     + ", firing_values: [a], resolved_values: [b]}", "alerts.sources.0.field_map", ("unknown key",)),
    ("{id: g, kind: generic, secret_env: G_SECRET, auth: hmac, service_label: x, fields: " + GEN_FIELDS
     + ", firing_values: [a], resolved_values: [b]}", "alerts.sources.0.service_label", ("unknown key",)),
])
def test_an_unknown_source_key_fails_for_its_kind(tmp_path, src, path, fragments):
    reasons = refused(tmp_path, sources(src))
    named(reasons, path, *fragments, line=9)


@pytest.mark.parametrize("kind,extra", [
    ("alertmanager", ""), ("grafana", ", auth: bearer"), ("sentry", ""), ("checkly", ""), ("uptime_kuma", ""),
    ("generic", ", auth: bearer, fields: " + GEN_FIELDS + ", firing_values: [a], resolved_values: [b]"),
])
def test_every_kind_but_builtin_needs_secret_env(tmp_path, kind, extra):
    named(refused(tmp_path, sources(f"{{id: x, kind: {kind}{extra}}}")),
          "alerts.sources.0.secret_env", f"a {kind} source needs `secret_env`", line=9)


def test_secret_env_must_be_a_name_not_a_value(tmp_path):
    named(refused(tmp_path, sources(f"{{id: x, kind: sentry, secret_env: {SK}}}")),
          "alerts.sources.0.secret_env", "must hold the NAME of an environment variable", line=9)


def test_auth_is_required_where_a_kind_has_two_ways(tmp_path):
    named(refused(tmp_path, sources("{id: g, kind: grafana, secret_env: G_SECRET}")),
          "alerts.sources.0.auth", "missing required field `auth`", line=9)
    named(refused(tmp_path, sources("{id: g, kind: generic, secret_env: G_SECRET, fields: " + GEN_FIELDS +
                                    ", firing_values: [a], resolved_values: [b]}")),
          "alerts.sources.0.auth", "missing required field `auth`", line=9)


def test_a_generic_source_needs_fields_and_value_lists(tmp_path):
    base = "{id: g, kind: generic, secret_env: G_SECRET, auth: bearer"
    reasons = refused(tmp_path, sources(base + "}"))
    for f in ("fields", "firing_values", "resolved_values"):
        named(reasons, f"alerts.sources.0.{f}", f"missing required field `{f}`", line=9)
    for missing in ("name", "status", "service", "fingerprint"):
        keep = ", ".join(f"{k}: {k}x" for k in ("name", "status", "service", "fingerprint") if k != missing)
        named(refused(tmp_path, sources(base + f", fields: {{{keep}}}, firing_values: [a], resolved_values: [b]}}")),
              f"alerts.sources.0.fields.{missing}", f"missing required field `{missing}`", line=9)


@pytest.mark.parametrize("path", ["", "a..b", ".a", "a.", "a b", "a.b[0]", "a/b", "a.b-c.0.é", "$.a", "x" * 65, "a.b$"])
def test_a_field_path_must_be_dotted_id_shaped_parts(tmp_path, path):
    src = f'{{id: g, kind: generic, secret_env: G_SECRET, auth: bearer, fields: {{name: "{path}", status: s, service: v, fingerprint: f}}, firing_values: [a], resolved_values: [b]}}'
    r = named(refused(tmp_path, sources(src)), "alerts.sources.0.fields.name", line=9)
    assert "dotted" in r.message


@pytest.mark.parametrize("path", ["a", "a.b.0.c", "A-b_c.1", "x" * 64])
def test_good_field_paths(tmp_path, path):
    src = f'{{id: g, kind: generic, secret_env: G_SECRET, auth: bearer, fields: {{name: "{path}", items: "{path}", status: s, service: v, fingerprint: f}}, firing_values: [a], resolved_values: [b]}}'
    assert one(tmp_path, src).fields.name == path


@pytest.mark.parametrize("lists,path,fragments", [
    ("firing_values: [a], resolved_values: [a]", "alerts.sources.0", ("`a`", "firing_values", "resolved_values")),
    ("firing_values: [a, b], resolved_values: [c, b]", "alerts.sources.0", ("`b`",)),
    ("firing_values: [a], resolved_values: [b], ignored_values: [a]", "alerts.sources.0", ("`a`", "ignored_values", "firing_values")),
    ("firing_values: [a], resolved_values: [b], ignored_values: [b]", "alerts.sources.0", ("`b`", "ignored_values", "resolved_values")),
    ("firing_values: [], resolved_values: [b]", "alerts.sources.0.firing_values", ("at least one",)),
    ("firing_values: [a], resolved_values: []", "alerts.sources.0.resolved_values", ("at least one",)),
    ("firing_values: [0], resolved_values: [b]", "alerts.sources.0.firing_values.0", ("quote",)),
    ("firing_values: [true], resolved_values: [b]", "alerts.sources.0.firing_values.0", ("quote",)),
    ("firing_values: [a], resolved_values: [b], ignored_values: [1]", "alerts.sources.0.ignored_values.0", ("quote",)),
    ("firing_values: a, resolved_values: [b]", "alerts.sources.0.firing_values", ("list",)),
])
def test_generic_status_value_lists(tmp_path, lists, path, fragments):
    src = f"{{id: g, kind: generic, secret_env: G_SECRET, auth: bearer, fields: {GEN_FIELDS}, {lists}}}"
    named(refused(tmp_path, sources(src)), path, *fragments, line=9)


def test_sns_fails_the_load_as_deferred(tmp_path):
    r = named(refused(tmp_path, sources("{id: n, kind: sns, secret_env: SNS_SECRET}")), "alerts.sources.0", "sns", "deferred", line=9)
    assert "n:" in r.message or "sns" in r.message
    named(refused(tmp_path, sources("{id: n, kind: sns}")), "alerts.sources.0", "deferred")


def test_source_ids_stay_unique_across_kinds(tmp_path):
    named(refused(tmp_path, sources("{id: a, kind: builtin}", "{id: a, kind: sentry, secret_env: S_SECRET}")),
          "alerts.sources.1.id", "used twice", line=9)


def test_service_label_and_header_names_are_checked(tmp_path):
    named(refused(tmp_path, sources("{id: a, kind: alertmanager, secret_env: A_SECRET, service_label: ''}")),
          "alerts.sources.0.service_label")
    named(refused(tmp_path, sources("{id: g, kind: grafana, secret_env: G_SECRET, auth: signature, signature_header: 'X Sig'}")),
          "alerts.sources.0.signature_header", "header")
    named(refused(tmp_path, sources("{id: g, kind: grafana, secret_env: G_SECRET, auth: signature, timestamp_header: 'X:Ts'}")),
          "alerts.sources.0.timestamp_header", "header")


def test_the_cli_summary_names_every_source_kind():
    r = _cli(EXAMPLES / "clockbot.yaml")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "generic" in r.stdout and "alertmanager" in r.stdout


# ---- 7. the prometheus block ----------------------------------------------------------------------------
PROMQL = "readings:\n  web.errors: {promql: 'sum(rate(http_requests_total[1m]))'}\n"


def test_prometheus_is_none_when_absent_and_a_file_without_promql_loads(tmp_path):
    assert load(write(tmp_path, GOOD)).prometheus is None


@pytest.mark.parametrize("block,url,url_env", [
    ("prometheus: {url: 'http://prometheus:9090'}", "http://prometheus:9090", None),
    ("prometheus: {url: 'https://prom.example.com/base'}", "https://prom.example.com/base", None),
    ("prometheus: {url_env: PROM_URL}", None, "PROM_URL"),
])
def test_prometheus_block_loads_and_is_exposed(tmp_path, block, url, url_env):
    p = load(write(tmp_path, plus(block)))
    assert (p.prometheus.url, p.prometheus.url_env) == (url, url_env)


@pytest.mark.parametrize("block,path,fragments", [
    ("prometheus: {}", "prometheus", ("exactly one of", "url", "url_env")),
    ("prometheus: {url: 'http://p:9090', url_env: PROM_URL}", "prometheus", ("exactly one of", "url", "url_env")),
    ("prometheus: {url_env: prom_url}", "prometheus.url_env", ("NAME of an environment variable",)),
    ("prometheus: {url_env: 'http://p:9090'}", "prometheus.url_env", ("NAME of an environment variable",)),
    ("prometheus: {url: 'ftp://p:9090'}", "prometheus.url", ("http://", "https://")),
    ("prometheus: {url: 'http://'}", "prometheus.url", ("host",)),
    ("prometheus: {url: 'http://u:pw@p:9090'}", "prometheus.url", ("credentials",)),
    ("prometheus: {url: 'p:9090'}", "prometheus.url", ("http://", "https://")),
    ("prometheus: {url: 'http://p:9090', port: 1}", "prometheus.port", ("unknown key",)),
    ("prometheus: http://p:9090", "prometheus", ("mapping",)),
])
def test_a_bad_prometheus_block_fails_the_load_with_the_rule(tmp_path, block, path, fragments):
    named(refused(tmp_path, plus(block)), path, *fragments, line=8)


def test_a_promql_reading_needs_a_prometheus_block(tmp_path):
    reasons = refused(tmp_path, GOOD + PROMQL)
    named(reasons, "readings.web.errors", "web.errors:", "promql", "`prometheus`", line=9)
    assert load(write(tmp_path, GOOD + PROMQL + "prometheus: {url_env: PROM_URL}\n")).readings["web.errors"].promql


def test_every_promql_reading_is_named_even_when_it_failed_schema(tmp_path):
    text = GOOD + "readings:\n  web.a: {promql: 'up'}\n  web.b: {promql: 'up', probe: 'http://web/x'}\n  web.c: {probe: 'http://web/x'}\n"
    reasons = refused(tmp_path, text)
    named(reasons, "readings.web.a", "`prometheus`")
    named(reasons, "readings.web.b", "`prometheus`")
    assert not any(r.path == "readings.web.c" for r in reasons)


def test_a_bad_prometheus_block_does_not_also_say_it_is_missing(tmp_path):
    reasons = refused(tmp_path, GOOD + PROMQL + "prometheus: {}\n")
    assert not any(r.path == "readings.web.errors" for r in reasons), [str(r) for r in reasons]


def test_prometheus_is_a_top_level_key_and_the_sample_declares_it():
    assert load(EXAMPLES / "clockbot.yaml").prometheus is not None


def test_check_request_refuses_a_control_character_except_tab_naming_the_param(acts):
    for bad in ("a\u0000b", "a\u0001", "\u001f", "x\u001b[0m"):
        r = cr(acts, "free", {"flag": "a", "n": bad})
        assert any("`n`" in x for x in r), (bad, r)  # this param's own regex also refuses it; P10 (opsapi) has a regex that lets it pass
        assert not any(bad in x for x in r), "a reason never repeats the request's value"
    tab = cr(acts, "free", {"flag": "b", "n": "a\tb"})  # this param's regex refuses a tab; the control rule does not
    assert all("control character" not in x for x in tab)


def test_check_request_control_character_rule_holds_where_the_params_own_regex_lets_it_through(tmp_path):
    from clockbot.profile import check_request
    text = plus(flag_action(name="anyval", body='{a: "{n}"}', params='{n: {regex: "^.{1,5}$", max_len: 5}}'))
    a = load(write(tmp_path, text)).actions["anyval"]
    assert check_request(a, {"n": "abc"}) == [] and check_request(a, {"n": "a\tb"}) == []
    for bad in ("a\u0000b", "\u0001", "x\u001fy"):
        r = check_request(a, {"n": bad})
        assert len(r) == 1 and "`n`" in r[0] and "control character" in r[0], (bad, r)
        assert bad not in r[0]
# =====================================================================================================
# Round 3 (amendments (f) to (w) of the contract, the lead's calls on the Opus review)
# =====================================================================================================
import json as _json


def run_line(argv: list, params: str = "", extra: str = "", targets: str = "[web]", name: str = "x") -> str:
    p = f", params: {params}" if params else ""
    return (f"  {name}: {{verb: run_action, targets: {targets}, argv: {_json.dumps(argv)}, "
            f"when: {WHEN_DB_DOWN}{p}{extra}}}")


# ---- (f) shells: command-flag clusters; regex params after shells, interpreters and runners ---------------
SHELL_BAD = [["/bin/bash", f, "x"] for f in ("-c", "-ec", "-ce", "-xc", "-euc", "-cx", "-lec", "-lc", "-ic")] + [
    ["/bin/sh", "-e", "-c", "x"], ["/usr/bin/env", "bash", "-c", "x"], ["/usr/bin/pwsh", "-enc", "x"],
    ["C:/Windows/System32/cmd.exe", "/C", "x"], ["/usr/bin/pwsh", "-Command", "x"],
    ["/usr/bin/busybox", "sh", "-c", "x"], ["/bin/zsh", "-ic", "x"], ["/usr/bin/mksh", "-c", "x"],
    ["/usr/bin/powershell", "-e", "x"], ["/usr/bin/powershell.exe", "-COM", "x"], ["/bin/cmd", "/k", "x"],
]
SHELL_GOOD = [["/bin/bash", "/opt/app/scripts/rotate.sh"], ["/bin/bash", "-e", "/opt/app/x.sh"],
              ["/usr/bin/systemctl", "restart", "x"], ["/usr/bin/docker", "compose", "-p", "notes", "restart", "web"],
              ["/usr/bin/curl", "-c", "jar", "http://x"], ["/bin/sh", "/opt/x.sh", "-x"]]


@pytest.mark.parametrize("argv", SHELL_BAD, ids=lambda a: " ".join(a))
def test_a_shell_with_a_command_flag_is_refused(tmp_path, argv, monkeypatch):
    import clockbot.profile.schema as schema
    monkeypatch.setattr(schema, "_posix_host", lambda: False)  # this tests the shell rule, not the host's path rule
    reasons = refused(tmp_path, plus(run_line(argv)))
    r = [r for r in reasons if r.path.startswith("actions.x.argv")]
    assert r and "shell" in r[0].message and r[0].line == 8, [str(x) for x in reasons]


@pytest.mark.parametrize("argv", SHELL_GOOD, ids=lambda a: " ".join(a))
def test_ordinary_command_lines_still_load(tmp_path, argv):
    assert load(write(tmp_path, plus(run_line(argv)))).actions["x"].argv == tuple(argv)


CMD = '{cmd: {regex: "^[a-z ]{1,50}$", max_len: 50}}'


@pytest.mark.parametrize("argv", [
    ["/bin/bash", "-e", "{cmd}"], ["/usr/bin/python3", "-c", "{cmd}"], ["/usr/bin/python3.12", "{cmd}"],
    ["/usr/bin/ssh", "host", "{cmd}"], ["/usr/bin/sudo", "{cmd}"], ["/usr/bin/env", "{cmd}"],
    ["/usr/bin/node", "{cmd}"], ["/usr/bin/xargs", "-n1", "{cmd}"], ["/usr/bin/timeout", "5", "{cmd}"],
    ["/usr/bin/docker", "exec", "web", "{cmd}"], ["/usr/bin/kubectl", "exec", "p", "--", "{cmd}"],
    ["/usr/bin/Perl.exe", "{cmd}"], ["/opt/x/ruby3.2", "{cmd}"], ["/usr/bin/nsenter", "-t", "1", "{cmd}"],
], ids=lambda a: " ".join(a))
def test_a_regex_param_after_a_shell_interpreter_or_runner_is_refused(tmp_path, argv):
    reasons = refused(tmp_path, plus(run_line(argv, params=CMD)))
    r = [r for r in reasons if r.path.startswith("actions.x.argv")]
    assert r and "x:" in r[0].message and "`{cmd}`" in r[0].message and "regex" in r[0].message, [str(x) for x in reasons]


def test_an_enum_param_after_a_runner_and_a_regex_param_after_a_plain_tool_are_allowed(tmp_path):
    enum = "{cmd: {enum: [status, restart]}}"
    assert load(write(tmp_path, plus(run_line(["/usr/bin/sudo", "/usr/bin/systemctl", "{cmd}", "x"], params=enum))))
    assert load(write(tmp_path, plus(run_line(["/usr/bin/curl", "-s", "{cmd}"], params=CMD))))
    assert load(write(tmp_path, plus(run_line(["/opt/app/tool", "{cmd}"], params=CMD))))
    # the token comes BEFORE the runner: nothing earlier runs it
    assert load(write(tmp_path, plus(run_line(["/opt/app/tool", "{cmd}", "/usr/bin/ssh"], params=CMD))))


def test_a_longer_string_reason_names_every_offending_token(tmp_path):
    reasons = refused(tmp_path, plus(run_line(["/usr/bin/t", "{flag}-{ghost}"], params=FLAG_PARAMS)))
    r = named(reasons, "actions.x.argv.1", "x:", "longer string")
    assert "`{ghost}`" in r.message and "`{flag}`" in r.message


# ---- (g) owner regexes are matched by a linear-time engine -----------------------------------------------
import time as _time


def rx_action(tmp_path, regex: str, max_len: int = 200):
    text = plus(run_line(["/opt/app/tool", "{v}"], params=f"{{v: {{regex: '{regex}', max_len: {max_len}}}}}"))
    return load(write(tmp_path, text)).actions["x"]


@pytest.mark.parametrize("regex", ["^(a+)+$", "^(a|a)+$", "^a*a*a*a*a*a*a*a*$", "^(.*a){12}$",
                                   "^(\\w+\\s?)+$", "^([a-zA-Z0-9]+\\.?)+$", "^([a-z0-9_.-]+)+@example\\.com$"])
def test_a_backtracking_regex_cannot_stall_check_request(tmp_path, regex):
    from clockbot.profile import check_request
    a = rx_action(tmp_path, regex)
    for value in ("a" * 199 + "!", "a" * 200, "a b " * 50):
        t = _time.perf_counter()
        check_request(a, {"v": value})
        assert _time.perf_counter() - t < 0.05, (regex, value[:8])


def test_the_pattern_is_matched_as_a_whole_not_as_loose_alternatives(tmp_path):
    from clockbot.profile import check_request
    a = rx_action(tmp_path, "^a|b$")
    assert check_request(a, {"v": "a"}) == [] and check_request(a, {"v": "b"}) == []
    for bad in ("xb", "ax", "ab", "", "a\n"):
        assert check_request(a, {"v": bad}), bad


@pytest.mark.parametrize("regex,why", [
    ("^(?=a)a$", "lookaround"), ("^(?<=a)b$", "lookaround"), ("^(a)\\1$", "backreference"),
    ("^(?>a+)$", "atomic"), ("^a++$", "possessive"), ("^a*+$", "possessive"), ("^a?+$", "possessive"),
    ("^a{2}+$", "possessive"), ("^(?:ab)++$", "possessive"), ("^a)(b$", "compile"), ("^a{1,1000}{1,1000}$", "compile"),
])
def test_a_regex_the_engine_cannot_run_the_same_way_fails_the_load(tmp_path, regex, why):
    reasons = refused(tmp_path, plus(run_line(["/opt/app/tool", "{v}"], params=f"{{v: {{regex: '{regex}', max_len: 20}}}}")))
    r = [r for r in reasons if r.path == "actions.x.params.v.regex"]
    assert r and why in r[0].message and r[0].line == 8, [str(x) for x in reasons]


@pytest.mark.parametrize("regex", ["^a\\++$", "^[+]+$", "^[a-z]{1,5}\\+?$", "^(on|off)$", "^[0-9]+(\\.[0-9]+)?$",
                                   "^(?i:abc)$", "^a+?$", "^\\d{1,3}$"])
def test_ordinary_regexes_still_load(tmp_path, regex):
    assert rx_action(tmp_path, regex).params["v"].regex


def test_a_compiled_regex_is_cached():
    from clockbot.profile.schema import rust_rx
    rust_rx("^cache-me$")
    before = rust_rx.cache_info().hits
    rust_rx("^cache-me$")
    assert rust_rx.cache_info().hits == before + 1


# ---- (h) secrets in keys, runs inside URLs, ordinary long names -------------------------------------------
H40 = "9f86d081884c7d659a2f" + "eaa0c55ad015a3bf4f1b"
B64 = "Zm9vYmFyYmF6cXV4" + "MTIzNDU2Nzg5MGFiY2RlZmdo"
LONG_SECRETS = [
    "9f86d081884c7d659a2f" + "eaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08", "Zm9vYmFyYmF6cXV4" + "Zm9vYmFyYmF6cXV4Zm9vYmFy",
    f"https://api.example.com/flags?api_key={H40}",
    f"https://hooks.slack.com/services/T0ABCDEFG/B0ABCDEFG/{B64}",
    f"https://web.example.com/healthz?token={B64}",
    "dGhpc19pc19hX3NlY3JldF92YWx1ZV8xMjM0NTY3ODkw",           # base64 of words, no separators
    "q8Zr-2kLmP0xYwT7vB_nH3sJdF6gA1cE9uR4",                    # base64url with separators
    "550e8400-e29b-41d4-a716-446655440000",                    # a UUID
    "abcdefabcdefabcdefabcdefabcdefabcdef",                    # 36 hex letters, no digit
    "Zm9vYmFyYmF6cXV4Zm9vYmFyYmF6AAAA" + "==",                  # padded base64 at the end of the value
]
LONG_NAMES = [
    "turn_maintenance_mode_off_for_web2", "payments-api-worker-v2-production-eu", "/var/lib/docker/containers",
    "http://web:8000/healthz", "histogram_quantile(0.95, sum by (le) (rate(x_bucket[5m])))",
    "srv-cq1abc2def3ghi4jkl50", "https://storefront.vercel.app/api/health", "worker_sk_queue_consumer_number_2",
    "notification-service-worker-2024", "worker_sk-queue.service",
]


@pytest.mark.parametrize("value", LONG_SECRETS, ids=lambda v: v[:30])
def test_a_long_token_is_a_secret_anywhere_in_a_value(value):
    from clockbot.profile.schema import secret_rule
    assert secret_rule(value), value


@pytest.mark.parametrize("value", LONG_NAMES, ids=lambda v: v[:30])
def test_an_ordinary_long_name_is_not_a_secret(value):
    from clockbot.profile.schema import secret_rule
    assert secret_rule(value) is None, value


def test_the_sk_rule_does_not_fire_inside_a_name():
    from clockbot.profile.schema import secret_rule
    for ok in ("worker_sk-queue", "my.sk-queue.v2", "a-sk-queue-b", "task_sk-abcdef"):
        assert secret_rule(ok) is None, ok
    assert secret_rule("sk-live-abcdef") and secret_rule("key: sk-live-abcdef") and secret_rule("(sk-live-abcdef)")


def test_a_secret_inside_a_url_fails_the_load_in_every_url_slot(tmp_path):
    for edit, path in (
        (lambda t: t.replace("http://web:8000/healthz", f"https://web.example.com/healthz?token={B64}"), "services.web.health"),
        (lambda t: plus(f"prometheus: {{url: 'https://prom.example.com/api/{H40}'}}"), "prometheus.url"),
        (lambda t: plus('  x: {verb: set_switch, targets: [web], http: {method: POST, url: "https://api.example.com/f?api_key='
                        + H40 + f'"}}, when: {WHEN_DB_DOWN}}}'), "actions.x.http.url"),
        (lambda t: plus(f"readings:\n  web.p: {{probe: 'https://hooks.slack.com/services/T0ABCDEFG/B0ABCDEFG/{B64}'}}"), "readings.web.p.probe"),
    ):
        reasons = refused(tmp_path, edit(GOOD))
        named(reasons, path, "looks like a secret")
        no_echo(reasons, H40)
        no_echo(reasons, B64)


def test_long_real_world_names_load(tmp_path):
    k8s = ("version: 1\napp: {name: a}\nservices:\n"
           "  api: {platform: {kind: k8s, namespace: prod, deployment: payments-api-worker-v2-production-eu}, health: 'http://api:80/h'}\n"
           "  q: {platform: {kind: systemd, unit: worker_sk-queue.service}}\n"
           "actions:\n"
           "  turn_maintenance_mode_off_for_web2: {verb: set_switch, targets: [api], argv: [/usr/bin/true], "
           'when: [{reading: api.up, op: "==", value: 1}]}\n'
           "  on: {verb: set_switch, targets: [api], argv: [/usr/bin/true], undo: turn_maintenance_mode_off_for_web2, "
           'reversible: true, when: [{reading: api.up, op: "==", value: 0}]}\n')
    assert load(write(tmp_path, k8s))


def test_a_secret_used_as_a_key_fails_the_load_and_is_never_echoed(tmp_path):
    ghp = "gh" + "p_AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
    sk = "s" + "k-live-abcdef0123456789"
    for text, parent in (
        (plus(f"{ghp}: 1"), ""),
        (GOOD.replace("stateless: true}", f"stateless: true, {sk}: 1}}"), "services.web."),
        (plus(f'  m: {{verb: set_switch, targets: [web], http: {{method: POST, url: "http://web/x", body: {{{ghp}: true}}}}, '
              f"when: {WHEN_DB_DOWN}}}"), "actions.m.http.body."),
    ):
        reasons = refused(tmp_path, text)
        assert any("looks like a secret" in r.message and r.path.endswith("<key>") for r in reasons), [str(r) for r in reasons]
        for r in reasons:
            assert ghp not in str(r) and sk not in str(r), str(r)


def test_a_key_that_is_not_id_shaped_is_written_as_key_in_a_path_and_a_message(tmp_path):
    reasons = refused(tmp_path, plus("  x: {verb: restart, targets: [web], 'a b/c': 1}", "'odd key': 2",
                                     "runbooks:", "  'High error rate': [ghost]"))
    named(reasons, "actions.x.<key>", "unknown key `<key>`")
    named(reasons, "<key>", "unknown top-level key `<key>`")
    named(reasons, "runbooks.<key>.0", "runbook <key>:")
    for r in reasons:
        assert "a b/c" not in str(r) and "odd key" not in str(r) and "High error" not in str(r), str(r)


def test_an_id_shaped_key_is_still_named(tmp_path):
    named(refused(tmp_path, plus("surprise: 1")), "surprise", "unknown top-level key `surprise`")


# ---- (i) no service = page only; a one-service app defaults to its only service ---------------------------
ONE_SERVICE = """version: 1
app: {name: a}
services:
  web: {platform: {kind: docker, project: n, service: web}, health: "http://web:8000/h", stateless: true}
actions:
  restart_web: {verb: restart, targets: [web]}
runbooks:
  HighErrorRate: [restart_web]
"""


def test_a_one_service_app_defaults_to_its_only_service(tmp_path):
    p = load(write(tmp_path, ONE_SERVICE))
    assert p.runbook_for("HighErrorRate", None) == ["restart_web"]
    assert p.runbook_for("Other", None) == ["restart_web"]       # its generated runbook
    assert p.runbook_for("HighErrorRate", "nope") == []          # an undeclared service is never defaulted


def test_a_many_service_app_with_no_service_pages_only(tmp_path):
    p = load(write(tmp_path, plus("runbooks:", "  HighErrorRate: [restart_web]")))
    assert p.runbook_for("HighErrorRate", None) == []
    assert p.runbook_for("HighErrorRate", "web") == ["restart_web"]


# ---- (k) headers_env ---------------------------------------------------------------------------------------
def http_line(http: str, name: str = "m", extra: str = "") -> str:
    return f"  {name}: {{verb: set_switch, targets: [web], http: {http}, when: {WHEN_DB_DOWN}{extra}}}"


def test_headers_env_loads_names_only(tmp_path):
    h = http_line('{method: PATCH, url: "http://web/x", headers_env: {Authorization: VERCEL_TOKEN, X-Api-Key: MY_KEY}, body: {a: 1}}')
    a = load(write(tmp_path, plus(h))).actions["m"]
    assert dict(a.http.headers_env) == {"Authorization": "VERCEL_TOKEN", "X-Api-Key": "MY_KEY"}


@pytest.mark.parametrize("headers,path,fragments", [
    ("{Authorization: 'Bearer abc'}", "actions.m.http.headers_env.Authorization", ("NAME of an environment variable",)),
    ("{Authorization: vercel_token}", "actions.m.http.headers_env.Authorization", ("NAME of an environment variable",)),
    ("{'Bad Name': TOKEN_X}", "actions.m.http.headers_env", ("header name",)),
    ("{'X:Y': TOKEN_X}", "actions.m.http.headers_env", ("header name",)),
    ("{" + ", ".join(f"H{i}: TOKEN_{i}X" for i in range(9)) + "}", "actions.m.http.headers_env", ("at most 8",)),
    ("[Authorization]", "actions.m.http.headers_env", ("NAME of an environment variable",)),
    ("Authorization", "actions.m.http.headers_env", ("NAME of an environment variable",)),
])
def test_a_bad_headers_env_fails_the_load(tmp_path, headers, path, fragments):
    h = http_line('{method: POST, url: "http://web/x", headers_env: ' + headers + "}")
    named(refused(tmp_path, plus(h)), path, *fragments)


# ---- (l) no token in a body key; the one token rule is exported ----------------------------------------------
def test_a_param_token_in_a_body_key_fails_the_load(tmp_path):
    h = flag_action(body='{"{flag}": true, ok: "{value}"}')
    r = named(refused(tmp_path, plus(h)), "actions.set_flag.http.body.<key>", "set_flag:", "body key", "`{name}`", line=8)
    assert "flag" not in r.message.replace("set_flag", "")
    assert load(write(tmp_path, plus(flag_action())))


def test_param_token_re_is_exported_and_is_the_whole_token_rule():
    from clockbot.profile import PARAM_TOKEN_RE
    assert PARAM_TOKEN_RE.fullmatch("{flag}") and PARAM_TOKEN_RE.fullmatch("{a-b_1}")
    assert not PARAM_TOKEN_RE.fullmatch("{1}") and not PARAM_TOKEN_RE.fullmatch("{.Names}") and not PARAM_TOKEN_RE.fullmatch("{ }")
    assert PARAM_TOKEN_RE.findall("x{a}y{b}") == ["a", "b"]


# ---- (n) full matches --------------------------------------------------------------------------------------
@pytest.mark.parametrize("budget", ['"2/h\\n"', '"2/day\\n"'])
def test_a_budget_with_a_trailing_newline_is_refused(tmp_path, budget):
    named(refused(tmp_path, plus(f"  x: {{verb: restart, targets: [web], budget: {budget}}}")), "actions.x.budget", "n from 1 to 100")


@pytest.mark.parametrize("reading", ['"disk./v.used_ratio\\n"', "disk.relative.used_ratio", "disk..used_ratio", "disk.v/x.used_ratio"])
def test_a_disk_reading_is_a_full_match_with_an_absolute_path(tmp_path, reading):
    reasons = refused(tmp_path, plus("impact:", f'  - {{reading: {reading}, op: ">", value: 1}}'))
    named(reasons, "impact.0.reading", "which is not a reading")


@pytest.mark.parametrize("reading", ["disk./.used_ratio", "disk./var/log.used_ratio", "disk./mnt/data-1.used_ratio"])
def test_an_absolute_disk_reading_still_loads(tmp_path, reading):
    assert load(write(tmp_path, plus("impact:", f'  - {{reading: {reading}, op: ">", value: 1}}'))).impact[0].reading == reading


# ---- (r) the quote hint reaches enum and params_one_of ----------------------------------------------------------
@pytest.mark.parametrize("params,path", [
    ("{mode: {enum: [NO, SE]}}", "actions.x.params.mode.enum.0"),
    ("{mode: {enum: [1, 2]}}", "actions.x.params.mode.enum.0"),
    ("{mode: {enum: [on, off]}}", "actions.x.params.mode.enum.0"),
])
def test_the_quote_hint_reaches_enum_values(tmp_path, params, path):
    text = plus(f'  x: {{verb: set_switch, targets: [web], http: {{method: POST, url: "http://w/x", body: {{a: "{{mode}}"}}}}, when: {WHEN_DB_DOWN}, params: {params}}}')
    r = named(refused(tmp_path, text), path)
    assert "quote" in r.message and "string" in r.message


def test_the_quote_hint_reaches_params_one_of(tmp_path):
    text = plus(flag_action(extra=", params_one_of: [{flag: a, value: 1}]"))
    r = named(refused(tmp_path, text), "actions.set_flag.params_one_of.0.value")
    assert "quote" in r.message


# ---- secret_env on a builtin source --------------------------------------------------------------------------
def test_secret_env_on_a_builtin_source_says_why_it_takes_none(tmp_path):
    """F4 (sealed-rerun review): a builtin source refuses `secret_env` with the reason, not only
    "unknown key" — builtin has no HTTP route, so there is nothing to sign."""
    text = plus("alerts:",
                "  sources:",
                "    - {id: builtin, kind: builtin, rules: on, secret_env: BUILTIN_TOKEN}")
    r = named(refused(tmp_path, text), "alerts.sources.0.secret_env", line=10)
    assert "no HTTP route" in r.message, r.message
    assert "secret_env" in r.message, r.message


# ---- (w) timeout_s -------------------------------------------------------------------------------------------
def test_timeout_s_defaults_to_60_and_takes_1_to_600(tmp_path):
    p = load(write(tmp_path, plus(http_line('{method: POST, url: "http://web/x"}'),
                                  http_line('{method: POST, url: "http://web/x"}', "n", ", timeout_s: 600"))))
    assert p.actions["m"].timeout_s == 60 and p.actions["n"].timeout_s == 600


@pytest.mark.parametrize("value", ["0", "601", "-1", "'5'", "1.5", "true"])
def test_timeout_s_out_of_range_says_from_1_to_600(tmp_path, value):
    text = plus(http_line('{method: POST, url: "http://web/x"}', "m", f", timeout_s: {value}"))
    named(refused(tmp_path, text), "actions.m.timeout_s", "from 1 to 600")


def test_timeout_s_belongs_to_set_switch_and_run_action_only(tmp_path):
    named(refused(tmp_path, plus("  x: {verb: restart, targets: [web], timeout_s: 30}")), "actions.x.timeout_s", "not allowed on verb restart")


# ---- the version must be the int 1 (extra review lead) --------------------------------------------------------
@pytest.mark.parametrize("v", ["1.0", "true", "'1'", "2"])
def test_version_must_be_exactly_the_int_1(tmp_path, v):
    named(refused(tmp_path, GOOD.replace("version: 1", f"version: {v}")), "version", "version must be 1")


# ---- (m) undo -------------------------------------------------------------------------------------------------
def sw(name: str, targets: str = "[web]", extra: str = "", verb: str = "set_switch") -> str:
    return (f"  {name}: {{verb: {verb}, targets: {targets}, argv: [/usr/bin/true], when: {WHEN_DB_DOWN}{extra}}}")


def test_an_undo_may_not_name_the_action_itself(tmp_path):
    named(refused(tmp_path, plus(sw("m", extra=", undo: m, reversible: true, mode: auto"))),
          "actions.m.undo", "m:", "itself", line=8)


@pytest.mark.parametrize("other,why", [
    ("  p: {verb: page}", "set_switch or run_action"),
    ("  p: {verb: restart, targets: [web]}", "set_switch or run_action"),
    ("  p: {verb: compress_logs, targets: [web], folder: /var/log/w, ratio: 0.9}", "set_switch or run_action"),
])
def test_an_undo_must_be_a_set_switch_or_run_action(tmp_path, other, why):
    reasons = refused(tmp_path, plus(other, sw("m", extra=", undo: p, reversible: true, mode: auto")))
    named(reasons, "actions.m.undo", "m:", "`p`", why, line=9)


def test_an_undo_must_cover_every_target_of_the_action(tmp_path):
    reasons = refused(tmp_path, plus(sw("u", "[web]"), sw("m", "[web, db]", ", undo: u, reversible: true")))
    r = named(reasons, "actions.m.undo", "m:", "`u`", "every target", "missing: db", line=9)
    assert r.message.endswith("missing: db")


def test_an_undo_that_covers_the_targets_loads(tmp_path):
    p = load(write(tmp_path, plus(sw("u", "[db, web]", verb="run_action"), sw("m", "[web, db]", ", undo: u, reversible: true"),
                                  sw("n", "[web]", ", undo: u, reversible: true, mode: auto"))))
    assert p.actions["m"].undo == "u" and p.mode_table()["n"] == "auto"


# ---- (o) params only where they are used -------------------------------------------------------------------------
@pytest.mark.parametrize("verb,extra", [
    ("restart", ""), ("rollback", ""), ("compress_logs", ", folder: /var/log/w, ratio: 0.9"),
])
def test_params_are_refused_on_verbs_that_do_not_substitute(tmp_path, verb, extra):
    reasons = refused(tmp_path, plus(f"  x: {{verb: {verb}, targets: [web], params: {{why: {{enum: [a]}}}}{extra}}}"))
    named(reasons, "actions.x.params", "x:", f"not allowed on verb {verb}")
    reasons = refused(tmp_path, plus(f"  x: {{verb: {verb}, targets: [web], params_one_of: [{{why: a}}]{extra}}}"))
    named(reasons, "actions.x.params_one_of", f"not allowed on verb {verb}")


def test_params_are_refused_on_scale_and_page(tmp_path):
    k8s = "version: 1\napp: {name: a}\nservices:\n  api: {platform: {kind: k8s, namespace: p, deployment: api}}\n"
    named(refused(tmp_path, k8s + "actions:\n  g: {verb: scale, targets: [api], max_replicas: 4, params: {n: {enum: [a]}}}\n"),
          "actions.g.params", "not allowed on verb scale")
    named(refused(tmp_path, plus("  p: {verb: page, params: {n: {enum: [a]}}}")), "actions.p.params", "not allowed on verb page")


def test_a_declared_param_nothing_uses_fails_the_load(tmp_path):
    reasons = refused(tmp_path, plus(flag_action(body='{name: "{flag}"}')))
    named(reasons, "actions.set_flag.params.value", "set_flag:", "`value`", "no argv element or body value", line=8)
    assert not any("`flag`" in r.message for r in reasons)


def test_a_param_used_only_inside_a_longer_string_is_still_unused(tmp_path):
    reasons = refused(tmp_path, plus(flag_action(body='{name: "{flag}", value: "v={value}"}')))
    named(reasons, "actions.set_flag.http.body.value", "longer string")
    assert any(r.path == "actions.set_flag.params.value" and "no argv element" in r.message for r in reasons)


K8S_SCALE = ("version: 1\napp: {name: a}\nservices:\n  api: {platform: {kind: k8s, namespace: p, deployment: api}}\n"
             "  web: {platform: {kind: k8s, namespace: p, deployment: web}}\n")


def scale_action(tmp_path, line: str):
    return load(write(tmp_path, K8S_SCALE + "actions:\n" + line + "\n")).actions["g"]


def test_scale_gets_an_implicit_replicas_param(tmp_path):
    from clockbot.profile import check_request
    a = scale_action(tmp_path, "  g: {verb: scale, targets: [api], max_replicas: 6, min_replicas: 2}")
    assert list(a.all_params()) == ["replicas"] and a.params == {}
    assert check_request(a, {"replicas": "2"}) == [] and check_request(a, {"replicas": "6"}) == []
    for bad, frag in (("1", "from 2 to 6"), ("7", "from 2 to 6"), ("0", "from 2 to 6"), ("100000", "replicas"), ("x", "replicas"),
                      ("-3", "replicas"), ("3.0", "replicas"), ("", "replicas"), (" 3", "replicas"), ("3\n", "replicas")):
        r = check_request(a, {"replicas": bad})
        assert len(r) == 1 and "`replicas`" in r[0] and frag in r[0], (bad, r)
    assert check_request(a, {"replicas": 3}) and check_request(a, {}) == ["missing param `replicas`"]
    assert any("unknown" in x for x in check_request(a, {"replicas": "3", "extra": "1"}))


def test_scale_min_replicas_defaults_to_1(tmp_path):
    from clockbot.profile import check_request
    a = scale_action(tmp_path, "  g: {verb: scale, targets: [api], max_replicas: 4}")
    assert check_request(a, {"replicas": "1"}) == [] and "from 1 to 4" in check_request(a, {"replicas": "0"})[0]
    z = scale_action(tmp_path, "  g: {verb: scale, targets: [api], max_replicas: 4, min_replicas: 0}")
    assert check_request(z, {"replicas": "0"}) == []


def test_scale_over_two_targets_takes_service_and_replicas(tmp_path):
    from clockbot.profile import check_request
    a = scale_action(tmp_path, "  g: {verb: scale, targets: [api, web], max_replicas: 4}")
    assert list(a.all_params()) == ["service", "replicas"]
    assert check_request(a, {"service": "web", "replicas": "2"}) == []
    assert check_request(a, {"replicas": "2"}) == ["missing param `service`"]


def test_a_non_scale_action_gets_no_replicas(tmp_path):
    p = load(write(tmp_path, plus(flag_action())))
    assert "replicas" not in p.actions["set_flag"].all_params() and "replicas" not in p.actions["restart_web"].all_params()


# ---- (p) duplicate targets and depends_on cycles ---------------------------------------------------------------------
def test_a_duplicate_target_fails_the_load(tmp_path):
    reasons = refused(tmp_path, plus("  x: {verb: restart, targets: [web, db, web]}"))
    named(reasons, "actions.x.targets.2", "x:", "`web`", "twice", line=8)


def svc_file(deps: dict[str, list[str]]) -> str:
    lines = ["version: 1", "app: {name: a}", "services:"]
    for name, d in deps.items():
        lines.append(f"  {name}: {{platform: {{kind: docker, project: n, service: {name}}}, health: 'http://{name}/h', depends_on: [{', '.join(d)}]}}")
    return "\n".join(lines) + "\n"


@pytest.mark.parametrize("deps", [{"a": ["b"], "b": ["a"]}, {"a": ["b"], "b": ["c"], "c": ["a"]},
                                  {"a": [], "b": ["c"], "c": ["d"], "d": ["c"]}])
def test_a_depends_on_cycle_fails_the_load_once(tmp_path, deps):
    reasons = refused(tmp_path, svc_file(deps))
    cyc = [r for r in reasons if "cycle" in r.message]
    assert len(cyc) == 1 and cyc[0].path.startswith("services.") and "depends_on" in cyc[0].path, [str(r) for r in reasons]
    assert " -> " in cyc[0].message


def test_a_service_depending_on_itself_is_reported_once_as_itself(tmp_path):
    reasons = refused(tmp_path, svc_file({"a": ["a"]}))
    assert [r.message for r in reasons] == ["a: depends_on names itself"]


@pytest.mark.parametrize("deps", [{"a": ["b", "c"], "b": ["d"], "c": ["d"], "d": []}, {"a": ["b"], "b": [], "c": ["b"]}])
def test_a_diamond_or_a_chain_is_not_a_cycle(tmp_path, deps):
    assert load(write(tmp_path, svc_file(deps)))


# ---- (s) `..` parts and the POSIX argv[0] -------------------------------------------------------------------------
@pytest.mark.parametrize("edit,path", [
    (lambda: plus("  c: {verb: compress_logs, targets: [web], folder: /var/log/../../etc, ratio: 0.9}"), "actions.c.folder"),
    (lambda: plus("  c: {verb: compress_logs, targets: [web], folder: 'C:\\\\logs\\\\..\\\\x', ratio: 0.9}"), "actions.c.folder"),
    (lambda: GOOD.replace("stateless: true}", "stateless: true, logs: 'file:/var/log/../x.log'}"), "services.web.logs"),
    (lambda: plus(run_line(["/opt/app/../bin/tool", "x"])), "actions.x.argv"),
])
def test_dot_dot_parts_are_refused(tmp_path, edit, path):
    r = [r for r in refused(tmp_path, edit()) if r.path == path]
    assert r and ".." in r[0].message and r[0].line in (4, 8), r


@pytest.mark.parametrize("path", ["/var/log/a..b", "/var/log/..hidden", "/var/log/x.."])
def test_a_dot_dot_inside_a_name_is_fine(tmp_path, path):
    assert load(write(tmp_path, plus(f"  c: {{verb: compress_logs, targets: [web], folder: {path}, ratio: 0.9}}")))


def test_on_a_posix_host_argv0_must_start_with_a_slash(tmp_path, monkeypatch):
    import clockbot.profile.schema as schema
    text = plus(run_line(["C:/Windows/System32/tool.exe", "x"]))
    monkeypatch.setattr(schema, "_posix_host", lambda: False)
    assert load(write(tmp_path, text)).actions["x"].argv[0].startswith("C:")
    monkeypatch.setattr(schema, "_posix_host", lambda: True)
    r = named(refused(tmp_path, text), "actions.x.argv", "argv[0]", "start with `/`", line=8)
    assert load(write(tmp_path, plus(run_line(["/usr/bin/true"]))))


# ---- (t) impact reads TRUSTED readings only -------------------------------------------------------------------------
@pytest.mark.parametrize("decl,kind", [("{log_text: ok, service: web}", "log_text"), ("{http_body: 'http://web/x'}", "http_body")])
def test_impact_may_not_read_an_untrusted_reading(tmp_path, decl, kind):
    text = LOG_BASE.replace("docker, project: n, service: web}", "docker, project: n, service: web}, health: 'http://web/h'") + \
        f"readings:\n  web.banner: {decl}\nimpact:\n  - {{reading: web.banner, op: '==', value: 1}}\n"
    r = named(refused(tmp_path, text), "impact.0.reading", "impact", "web.banner", "UNTRUSTED", kind, "TRUSTED readings only", line=8)


def test_impact_may_read_trusted_declared_readings(tmp_path):
    text = GOOD + "readings:\n  web.errors: {promql: 'up'}\n  web.n: {log_count: ERROR}\nprometheus: {url_env: PROM_URL}\n" \
        "impact:\n  - {reading: web.errors, op: '<', value: 1}\n  - {reading: web.n, op: '<', value: 5}\n"
    assert len(load(write(tmp_path, text)).impact) == 2


# ---- (u) up and latency_s need a health URL ---------------------------------------------------------------------------
NO_HEALTH = "version: 1\napp: {name: a}\nservices:\n  web: {platform: {kind: docker, project: n, service: web}}\n"


@pytest.mark.parametrize("reading", ["web.up", "web.latency_s"])
def test_when_and_impact_on_a_service_without_health_fail(tmp_path, reading):
    text = NO_HEALTH + f"impact:\n  - {{reading: {reading}, op: '>', value: 0}}\n" \
        f"actions:\n  x: {{verb: run_action, targets: [web], argv: [/usr/bin/true], when: [{{reading: {reading}, op: '>', value: 0}}]}}\n"
    reasons = refused(tmp_path, text)
    for path in ("impact.0.reading", "actions.x.when.0.reading"):
        r = named(reasons, path, "web has no health", f"{reading} can never be checked")


def test_a_service_with_health_or_other_readings_are_fine(tmp_path):
    ok = NO_HEALTH + "impact:\n  - {reading: web.running, op: '==', value: 1}\n  - {reading: web.oom, op: '==', value: 0}\n"
    assert load(write(tmp_path, ok))
    healthy = NO_HEALTH.replace("service: web}}", "service: web}, health: 'tcp://web:80'}") + \
        "impact:\n  - {reading: web.up, op: '==', value: 1}\n  - {reading: web.latency_s, op: '<', value: 2}\n"
    assert load(write(tmp_path, healthy))


def test_a_failed_service_does_not_also_say_it_has_no_health(tmp_path):
    text = NO_HEALTH.replace("service: web}}", "service: web}, health: 'ftp://nope'}") + "impact:\n  - {reading: web.up, op: '==', value: 1}\n"
    assert not any("no health" in r.message for r in refused(tmp_path, text))


# ---- (v) the external platform kind --------------------------------------------------------------------------------------
EXT = ("version: 1\napp: {name: a}\nservices:\n  web: {platform: {kind: docker, project: n, service: web}, health: 'http://web/h', stateless: true}\n"
       "  db: {platform: {kind: external, provider: neon}, health: 'tcp://db.example.com:5432'}\n")


def test_an_external_service_loads_and_exposes_its_provider(tmp_path):
    p = load(write(tmp_path, EXT + "impact:\n  - {reading: db.up, op: '==', value: 1}\n  - {reading: db.latency_s, op: '<', value: 1}\n"))
    assert p.services["db"].platform.kind == "external" and p.services["db"].platform.provider == "neon"
    assert load(write(tmp_path, EXT.replace("kind: external, provider: neon", "kind: external"))).services["db"].platform.provider is None


@pytest.mark.parametrize("action", [
    "{verb: restart, targets: [db]}", "{verb: rollback, targets: [db]}",
    "{verb: set_switch, targets: [db], argv: [/usr/bin/true], when: [{reading: web.up, op: '==', value: 0}]}",
    "{verb: run_action, targets: [web, db], argv: [/usr/bin/true], when: [{reading: web.up, op: '==', value: 0}]}",
    "{verb: compress_logs, targets: [db], folder: /var/log/x, ratio: 0.9}",
])
def test_no_verb_takes_an_external_service(tmp_path, action):
    reasons = refused(tmp_path, EXT + f"actions:\n  x: {action}\n")
    r = [r for r in reasons if r.path.startswith("actions.x.targets")]
    assert r and "external" in r[0].message and "x:" in r[0].message and r[0].line == 7, [str(x) for x in reasons]


@pytest.mark.parametrize("reading", ["running", "starts_10m", "oom", "memory_ratio", "last_change_at"])
def test_a_driver_reading_of_an_external_service_fails(tmp_path, reading):
    text = EXT + f"impact:\n  - {{reading: db.{reading}, op: '==', value: 0}}\n" \
        f"actions:\n  x: {{verb: run_action, targets: [web], argv: [/usr/bin/true], when: [{{reading: db.{reading}, op: '==', value: 0}}]}}\n"
    reasons = refused(tmp_path, text)
    for path in ("impact.0.reading", "actions.x.when.0.reading"):
        named(reasons, path, "db is an external service", f"db.{reading}", "up, latency_s")


@pytest.mark.parametrize("platform", ["{kind: external, provider: 'a b'}", "{kind: external, provider: neon, region: eu}",
                                      "{kind: external, provider: 5}"])
def test_a_bad_external_platform_fails(tmp_path, platform):
    reasons = refused(tmp_path, EXT.replace("{kind: external, provider: neon}", platform))
    assert any(r.path.startswith("services.db.platform") for r in reasons), [str(r) for r in reasons]


def test_external_is_listed_among_the_known_kinds(tmp_path):
    r = named(refused(tmp_path, GOOD.replace("kind: docker, project: notes, service: web", "kind: mainframe")), "services.web.platform", "`mainframe`")
    assert "external" in r.message


# ---- (q) the profile's list fields are tuples ----------------------------------------------------------------------------
def test_the_profile_lists_are_tuples_that_cannot_be_changed_in_place(tmp_path):
    p = load(write(tmp_path, plus(flag_action(extra=f", params_one_of: {ONE_OF}"), "  both: {verb: restart, targets: [db, web]}")
                   + "impact:\n  - {reading: web.up, op: '==', value: 1}\n"))
    a, b = p.actions["set_flag"], p.actions["both"]
    for value in (a.targets, a.when, a.params["flag"].enum, a.params_one_of, p.services["web"].depends_on, p.impact,
                  p.alerts.sources, p.actions["restart_web"].targets):
        assert isinstance(value, tuple), value
    assert isinstance(load(write(tmp_path, plus(run_line(["/usr/bin/true"])))).actions["x"].argv, tuple)
    with pytest.raises(AttributeError):
        b.targets.append("api")
    assert b.all_params()["service"].enum == ("db", "web")
    with pytest.raises(Exception):
        b.targets = ("api",)  # the models stay frozen


def test_a_non_list_where_a_list_belongs_still_says_list(tmp_path):
    named(refused(tmp_path, plus("  x: {verb: restart, targets: web}")), "actions.x.targets", "valid list")


# ---- a missing file is named by its file name only; accept_wide_key; log patterns ---------------------------------------
def test_a_missing_setup_file_is_named_by_file_name_only(tmp_path):
    folder = tmp_path / "secret-customer-folder"
    with pytest.raises(ProfileError) as e:
        load(folder / "gone.yaml")
    r = e.value.reasons[0]
    assert "gone.yaml" in r.message and "cannot read the setup file" in r.message
    assert "secret-customer-folder" not in str(e.value) and str(tmp_path) not in str(e.value)
    assert r.line is None


def test_an_unreadable_setup_file_is_named_by_file_name_only(tmp_path):
    (tmp_path / "some-folder.yaml").mkdir()
    with pytest.raises(ProfileError) as e:
        load(tmp_path / "some-folder.yaml")
    assert "some-folder.yaml" in e.value.reasons[0].message and str(tmp_path) not in str(e.value)


@pytest.mark.parametrize("platform", [
    "{kind: k8s, namespace: p, deployment: web, accept_wide_key: true}", "{kind: render, service: srv-abc, accept_wide_key: true}",
    "{kind: vercel, project: web, accept_wide_key: true}",
])
def test_a_platform_block_may_accept_a_wide_key(tmp_path, platform):
    text = "version: 1\napp: {name: a}\nservices:\n  web: {platform: " + platform + "}\n"
    assert load(write(tmp_path, text)).services["web"].platform.accept_wide_key is True


def test_accept_wide_key_defaults_to_false_on_every_platform(tmp_path):
    assert load(write(tmp_path, GOOD)).services["web"].platform.accept_wide_key is False
    (tmp_path / "sandbox").mkdir()
    assert load(write(tmp_path / "sandbox", GOOD.replace("kind: docker, project: notes, service: web", "kind: demo"))
                ).services["web"].platform.accept_wide_key is False


@pytest.mark.parametrize("value", ["'true'", "1", "yes please", "[true]", "'false'", "null"])
def test_a_non_bool_accept_wide_key_fails_with_the_quote_hint(tmp_path, value):
    text = GOOD.replace("service: web}", f"service: web, accept_wide_key: {value}}}", 1)
    r = named(refused(tmp_path, text), "services.web.platform.accept_wide_key", "web:", "true or false", "quote", line=4)


LOG_FILE = LOG_BASE + "readings:\n  web.e: {%s: '%s'}\n"


@pytest.mark.parametrize("kind", ["log_count", "log_text"])
@pytest.mark.parametrize("pattern,why", [
    ("(?=ERROR)x", "lookaround"), ("(?<=a)b", "lookaround"), ("(a)\\1", "backreference"), ("(?>a+)b", "atomic"),
    ("a++b", "possessive"), ("a*+", "possessive"), ("(ERROR", "compile"), ("ERROR)", "compile"), ("a{1,1000}{1,1000}", "compile"),
])
def test_a_log_pattern_the_engine_refuses_fails_the_load(tmp_path, kind, pattern, why):
    r = named(refused(tmp_path, LOG_FILE % (kind, pattern)), "readings.web.e." + kind, "web.e:", why, line=6)
    assert "linear-time engine" in r.message


@pytest.mark.parametrize("pattern", ["ERROR", "ERROR|WARN", "\\bfoo\\b", "(?i)timeout", "status=5[0-9]{2}", "a\\++", "[+]+", "^\\d{4}-\\d{2}"])
def test_an_ordinary_log_pattern_loads_unanchored(tmp_path, pattern):
    assert load(write(tmp_path, LOG_FILE % ("log_count", pattern))).readings["web.e"].log_count == pattern


# =====================================================================================================
# Fix round 4 (the round 3 Opus review; amendments (z))
# =====================================================================================================
import clockbot.profile.schema as _schema


# ---- M1: the shell rule is tested with the host rule out of the way; a POSIX twin keeps the host rule honest ------
@pytest.mark.parametrize("argv", [["/bin/sh", "-c", "x"], ["/bin/bash", "-ec", "x"], ["/usr/bin/env", "bash", "-lc", "x"]],
                         ids=lambda a: " ".join(a))
def test_the_shell_rule_holds_on_a_posix_host_too(tmp_path, monkeypatch, argv):
    monkeypatch.setattr(_schema, "_posix_host", lambda: True)
    r = [r for r in refused(tmp_path, plus(run_line(argv))) if r.path.startswith("actions.x.argv")]
    assert r and "shell" in r[0].message and r[0].line == 8


def test_a_windows_cmd_path_is_refused_as_a_shell_on_a_windows_host(tmp_path, monkeypatch):
    monkeypatch.setattr(_schema, "_posix_host", lambda: False)
    r = [r for r in refused(tmp_path, plus(run_line(["C:/Windows/System32/cmd.exe", "/C", "x"]))) if r.path.startswith("actions.x.argv")]
    assert r and "shell" in r[0].message


# ---- M3: more one-hop runners; python3.12m; the argv backstop ------------------------------------------------------------
@pytest.mark.parametrize("prog", ["watch", "tmux", "screen", "parallel", "find", "wsl.exe", "script", "expect", "unbuffer",
                                  "rbash", "rsh", "awk", "gawk", "mawk", "nawk", "sed", "pypy", "pypy3", "python3.12m",
                                  "python3m", "Perl5.38.exe"])
def test_a_regex_param_after_the_wider_runner_list_is_refused(tmp_path, prog):
    reasons = refused(tmp_path, plus(run_line([f"/usr/bin/{prog}", "-n", "{cmd}"], params=CMD)))
    r = [r for r in reasons if r.path.startswith("actions.x.argv")]
    assert r and "`{cmd}`" in r[0].message and "regex" in r[0].message, [str(x) for x in reasons]


@pytest.fixture()
def tool_action(tmp_path):
    text = plus(run_line(["/opt/app/tool", "{cmd}"], params="{cmd: {regex: '^(?s:.{1,50})$', max_len: 50}}"),
                flag_action(name="inbody", body='{a: "{flag}", b: "{value}"}'))
    return load(write(tmp_path, text)).actions


@pytest.mark.parametrize("value", ["-rf", "--upload-pack=x", "a; b", "a | b", "a & b", "$HOME", "a`b`", "a < b", "a > b",
                                   "(a)", "a)", "a\nb"])
def test_a_regex_value_used_in_argv_may_not_start_with_a_dash_or_hold_shell_characters(tool_action, value):
    from clockbot.profile import check_request
    r = check_request(tool_action["x"], {"cmd": value})
    assert len(r) == 1 and "`cmd`" in r[0] and "argv" in r[0], r
    assert value not in r[0]


@pytest.mark.parametrize("value", ["status", "web-1", "x=1", "a.b/c", "a-b", "100%"])
def test_an_ordinary_regex_value_in_argv_passes_the_backstop(tool_action, value):
    from clockbot.profile import check_request
    assert check_request(tool_action["x"], {"cmd": value}) == []


def test_the_backstop_does_not_apply_to_a_body_value_or_an_enum(tmp_path):
    from clockbot.profile import check_request
    text = plus(run_line(["/opt/app/tool", "{cmd}"], params="{cmd: {enum: ['-x', 'a;b']}}"))
    a = load(write(tmp_path, text)).actions["x"]
    assert check_request(a, {"cmd": "-x"}) == [] and check_request(a, {"cmd": "a;b"}) == []
    body = load(write(tmp_path, plus(flag_action(body='{a: "{flag}", b: "{value}"}', params='{flag: {enum: [a, b]}, value: {regex: "^.{1,9}$", max_len: 9}}')))).actions["set_flag"]
    assert check_request(body, {"flag": "a", "value": "-1; $x"}) == []


# ---- L1: cmd and batch files never; PowerShell only with -File ----------------------------------------------------------
@pytest.mark.parametrize("argv", [
    ["/usr/bin/env", "cmd", "/q", "x"], ["C:/Windows/System32/cmd.exe", "/Q/C", "dir"], ["C:/Windows/System32/cmd.exe", "/cecho"],
    ["/opt/x/run.bat"], ["/opt/x/RUN.CMD", "a"], ["/bin/cmd"],
], ids=lambda a: " ".join(a))
def test_cmd_and_batch_files_fail_the_load(tmp_path, monkeypatch, argv):
    monkeypatch.setattr(_schema, "_posix_host", lambda: False)
    r = [r for r in refused(tmp_path, plus(run_line(argv))) if r.path.startswith("actions.x.argv")]
    assert r and ("cmd" in r[0].message or "batch" in r[0].message) and r[0].line == 8


@pytest.mark.parametrize("argv", [
    ["/usr/bin/pwsh", "/Command", "Get-Date"], ["/usr/bin/pwsh", "/enc", "ZQ"], ["/usr/bin/pwsh", "\u2013Command", "x"],
    ["/usr/bin/pwsh", "--command", "x"], ["/usr/bin/pwsh", "-CommandWithArgs", "x"], ["/usr/bin/powershell.exe", "Get-Date"],
    ["/usr/bin/pwsh", "-NoProfile"], ["/usr/bin/pwsh", "-File", "relative.ps1"], ["/usr/bin/pwsh", "-File", "/opt/../x.ps1"],
    ["/usr/bin/pwsh", "-File"], ["/usr/bin/pwsh", "-ExecutionPolicy", "-File", "/opt/x.ps1"],
    ["/usr/bin/pwsh", "-NoProfile", "-Command", "x", "-File", "/opt/x.ps1"], ["/usr/bin/pwsh", "-WindowStyle", "Hidden", "-File", "/opt/x.ps1"],
], ids=lambda a: " ".join(a))
def test_powershell_without_the_file_form_fails_the_load(tmp_path, argv):
    r = [r for r in refused(tmp_path, plus(run_line(argv))) if r.path.startswith("actions.x.argv")]
    assert r and "shell" in r[0].message and "-File" in r[0].message


@pytest.mark.parametrize("argv", [
    ["/usr/bin/pwsh", "-File", "/opt/app/x.ps1"], ["/usr/bin/pwsh", "-NoProfile", "-NonInteractive", "-File", "/opt/app/x.ps1", "a", "b"],
    ["/usr/bin/powershell.exe", "-NoLogo", "-ExecutionPolicy", "Bypass", "-file", "/opt/app/x.ps1"],
    ["/usr/bin/pwsh", "-NoProfile", "-File", "/opt/app/x.ps1", "-Verbose"],
], ids=lambda a: " ".join(a))
def test_powershell_with_the_file_form_loads(tmp_path, argv):
    assert load(write(tmp_path, plus(run_line(argv)))).actions["x"].argv == tuple(argv)


# ---- M2: standard base64 (/ and +), a padding = inside a run, a Slack webhook URL ------------------------------------------
AWS_DOCS = "wJalrXUtnFEMI/K7M" + "DENG/bPxRfiCYEXAMPLEKEY"
MISSED_BEFORE = [
    AWS_DOCS, "Ab3dE/fGh1jKlMn0" + "pQrS/tUvWxYz0123456789AbC", "QUJDREVGR0hJSktM" + "TU5PUFFS=U1RVVldYWVowMTIzNDU2Nzg5",
    "q9X+2mV/8kLp3Rt+" + "Yw7Zs1Nf/Ub4Hc6Je0Ga5Dx", "token=dGhpcyBpcyBhIHZ" + "lcnkgbG9uZyBzZWNyZXQgdmFsdWU=",
    "https://hooks.slack.com/services/T024BE7LD/B01234ABCDE/" + "aBcDeFgHiJkLmNoPqRsTuVwX",
    "key: " + AWS_DOCS, "(" + AWS_DOCS + ")", "AWS_SECRET=" + AWS_DOCS,
]
NAMES_THAT_PASS = [
    "payments-api-worker-v2-production-eu", "turn_maintenance_mode_off_for_web2", "worker_sk-queue.service",
    "/var/lib/docker/volumes/app_data_2024/_data/logs", "https://grafana.example.com/d/abc123/service-overview-production-2",
    "restart the web service when the health check fails twice", "/api/v1/organizations/Acme2024/projects/Alpha",
    "https://example.com/a/b/c/d/e/f/g/h/i/j/k/l/m/n/o/p/q/r/s/t/u/v/w/x/y/z/0/1/2/3/4",
    "histogram_quantile(0.95, sum by (le) (rate(http_request_duration_seconds_bucket[5m])))",
    "ratio=0.95&window=15m&service=payments-api-worker-v2-production-eu",
]


@pytest.mark.parametrize("value", MISSED_BEFORE, ids=lambda v: v[:32])
def test_standard_base64_and_a_slack_webhook_are_secrets(value):
    from clockbot.profile.schema import secret_rule
    assert secret_rule(value), value


@pytest.mark.parametrize("value", NAMES_THAT_PASS, ids=lambda v: v[:32])
def test_the_new_scan_adds_no_false_positive_on_names_paths_and_urls(value):
    from clockbot.profile.schema import secret_rule
    assert secret_rule(value) is None, value


def test_an_aws_secret_in_a_body_or_an_argv_fails_the_load(tmp_path):
    body = plus(f'  x: {{verb: run_action, targets: [web], http: {{method: POST, url: "https://x.example.com/a", '
                f"body: {{aws_secret_access_key: '{AWS_DOCS}'}}}}, when: {WHEN_DB_DOWN}}}")
    r = named(refused(tmp_path, body), "actions.x.http.body.aws_secret_access_key", "looks like a secret")
    argv = plus(f"  x: {{verb: run_action, targets: [web], argv: [/usr/bin/aws, --secret, '{AWS_DOCS}'], when: {WHEN_DB_DOWN}}}")
    named(refused(tmp_path, argv), "actions.x.argv.2", "looks like a secret")
    for text in (body, argv):
        no_echo(refused(tmp_path, text), AWS_DOCS)


def test_a_slack_webhook_url_fails_the_load_wherever_it_sits(tmp_path):
    url = "https://hooks.slack.com/services/T024BE7LD/B01234ABCDE/" + "aBcDeFgHiJkLmNoPqRsTuVwX"
    reasons = refused(tmp_path, plus(f'  x: {{verb: run_action, targets: [web], http: {{method: POST, url: "{url}"}}, when: {WHEN_DB_DOWN}}}'))
    named(reasons, "actions.x.http.url", "looks like a secret")
    no_echo(reasons, "aBcDeFgHiJkLmNoPqRsTuVwX")


# ---- L2, L3: refusal wording, limits, the compile-time budget; X1 log_matcher ------------------------------------------
def rx_reason(tmp_path, pattern: str, max_len: int = 20):
    text = plus(run_line(["/opt/app/tool", "{v}"], params=f"{{v: {{regex: '{pattern}', max_len: {max_len}}}}}"))
    return [r for r in refused(tmp_path, text) if r.path == "actions.x.params.v.regex" and "secret" not in r.message][0]


@pytest.mark.parametrize("pattern,belongs", [("^(?=a)a$", True), ("^(a)\\1$", True), ("^(?>a)$", True),
                                              ("^(a$", False), ("^a)b$", False), ("^a++$", False)])
def test_the_not_available_tail_comes_only_with_lookaround_backreferences_and_atomic_groups(tmp_path, pattern, belongs):
    m = rx_reason(tmp_path, pattern).message
    assert ("not available" in m) is belongs, m
    assert ("enum" in m) is belongs, m  # the way out is named where the feature itself is the problem


def test_the_lookaround_refusal_says_what_to_write_instead(tmp_path):
    m = rx_reason(tmp_path, "^(?!admin)[a-z]+$").message
    assert "lookaround" in m and "^[a-z0-9-]{1,63}$" in m and "`enum`" in m


def test_a_too_large_pattern_says_so_in_plain_words(tmp_path):
    m = rx_reason(tmp_path, "^[a-z]{1,1000}{1,1000}$").message
    assert "too large" in m and "repeats" in m and "SchemaError" not in m and "10485760" not in m


def test_a_pattern_over_512_characters_fails_before_it_is_compiled(tmp_path, monkeypatch):
    import clockbot.profile.schema as schema
    calls = []
    real = schema._engine
    monkeypatch.setattr(schema, "_engine", lambda p: calls.append(p) or real(p))
    m = rx_reason(tmp_path, "^" + "[a-z]" * 104 + "$").message
    assert "512" in m and calls == []
    text = LOG_BASE + "readings:\n  web.e: {log_count: '" + "a" * 520 + "'}\n"
    reasons = refused(tmp_path, text)
    assert any(r.path == "readings.web.e.log_count" for r in reasons)


def count_compiles(monkeypatch) -> list:
    """Wrap the linear-time engine's compile so a test can count how many patterns were really compiled."""
    import clockbot.profile.schema as sch
    calls, real = [], sch._engine
    monkeypatch.setattr(sch, "_engine", lambda p: calls.append(p) or real(p))
    return calls


def test_a_worst_case_file_of_heavy_patterns_is_refused_fast(tmp_path, monkeypatch):
    lines = "".join(f"      p{i}: {{regex: '^\\w{{1,{200 + i}}}$', max_len: 5}}\n" for i in range(600))
    text = (GOOD + "actions:\n  x:\n    verb: run_action\n    targets: [web]\n    argv: [/opt/app/tool" +
            "".join(f", '{{p{i}}}'" for i in range(600)) + "]\n    when: [{reading: db.up, op: '==', value: 0}]\n    params:\n" + lines)
    text = text.replace("actions:\n  restart_web: {verb: restart, targets: [web], mode: watch}\n", "")
    assert 20000 < len(text.encode()) <= 65536, len(text.encode())
    compiles = count_compiles(monkeypatch)
    t = _time.perf_counter()
    reasons = refused(tmp_path, text)
    took = _time.perf_counter() - t
    # What it proves is that the budget stopped the compiling (so a file cannot make the loader slow): fewer compiles
    # than patterns, and a refusal that says why. The clock only has to be far from a hang, so a loaded host passes.
    assert len(compiles) < 600, len(compiles)
    assert took < 30.0, took  # a hang is minutes (378 s with the budget off); the count above is the proof
    assert any("take too long to compile together" in r.message for r in reasons)


def test_a_worst_case_file_of_log_patterns_is_refused_fast(tmp_path, monkeypatch):
    lines = "".join(f"  web.r{i}: {{log_count: '\\w{{1,{200 + i}}}'}}\n" for i in range(700))
    text = LOG_BASE + "readings:\n" + lines
    assert 20000 < len(text.encode()) <= 65536, len(text.encode())
    compiles = count_compiles(monkeypatch)
    t = _time.perf_counter()
    reasons = refused(tmp_path, text)
    assert len(compiles) < 700, len(compiles)  # the budget stopped the compiling
    assert _time.perf_counter() - t < 30.0  # a hang is minutes; the count above is the proof
    assert any("take too long to compile together" in r.message for r in reasons)


def test_an_ordinary_file_with_several_patterns_is_not_near_the_budget(tmp_path):
    lines = "".join(f"  web.r{i}: {{log_count: 'ERROR {i}|WARN [a-z]{{1,40}}'}}\n" for i in range(40))
    assert len(load(write(tmp_path, LOG_BASE + "readings:\n" + lines)).readings) == 40


def test_log_matcher_searches_with_the_linear_time_engine():
    from clockbot.profile import log_matcher
    m = log_matcher(r"^(\w+\s?)+$")
    t = _time.perf_counter()
    assert m("a" * 28 + "!") is False
    assert _time.perf_counter() - t < 0.05
    t = _time.perf_counter()
    assert m("a few words") is True and m("a" * 200 + "!") is False
    assert _time.perf_counter() - t < 0.05
    s = log_matcher("ERROR|status=5[0-9]{2}")
    assert s("2026-01-01 ERROR x") and s("GET /a status=503 12ms") and not s("all fine")  # search, not a whole-line match
    assert log_matcher("b$")("xb") and not log_matcher("^b$")("xb") and log_matcher("^a|b$")("xb")
    assert log_matcher("ERROR") is log_matcher("ERROR")  # cached per pattern
    assert log_matcher("a")(None) is False and log_matcher("a")(b"a") is False  # a line is text


def test_log_matcher_refuses_what_the_loader_refuses():
    from clockbot.profile import log_matcher
    for bad in ("(?=a)b", "(a)\\1", "a++", "(unclosed"):
        with pytest.raises(ValueError):
            log_matcher(bad)


# ---- page secret_env (z9) -----------------------------------------------------------------------------------------------------
def test_a_webhook_page_takes_secret_env(tmp_path):
    p = load(write(tmp_path, plus("page: {kind: webhook, url_env: HOOK_URL, secret_env: HOOK_SECRET}")))
    assert p.page.secret_env == "HOOK_SECRET"
    assert load(write(tmp_path, plus("page: {kind: webhook, url_env: HOOK_URL}"))).page.secret_env is None


@pytest.mark.parametrize("page,kind", [("{kind: ntfy, url_env: NTFY_URL, secret_env: X_SECRET}", "ntfy"),
                                       ("{kind: slack, url_env: SLACK_URL, secret_env: X_SECRET}", "slack"),
                                       ("{kind: file, path: /var/log/p.log, secret_env: X_SECRET}", "file")])
def test_secret_env_on_another_page_kind_fails_naming_the_kind(tmp_path, page, kind):
    r = named(refused(tmp_path, plus("page: " + page)), "page", "secret_env", "webhook", kind, line=8)


@pytest.mark.parametrize("value", ["hook_secret", "'a b'", "https://x.example.com/s"])
def test_a_page_secret_env_must_be_an_env_name(tmp_path, value):
    named(refused(tmp_path, plus(f"page: {{kind: webhook, url_env: HOOK_URL, secret_env: {value}}}")),
          "page.secret_env", "NAME of an environment variable")


# ---- L4: the seven smaller items; Content-Type; _raw_kind fails closed ---------------------------------------------------------
def test_an_undo_that_is_irreversible_is_refused_when_the_action_runs_by_itself(tmp_path):
    text = plus(sw("u", "[web]", ", irreversible: true"), sw("m", "[web]", ", undo: u, reversible: true, mode: auto"))
    named(refused(tmp_path, text), "actions.m.undo", "m:", "`u`", "irreversible", "mode auto", line=9)
    for mode in ("watch", "ask"):  # a human is there: allowed
        assert load(write(tmp_path, plus(sw("u", "[web]", ", irreversible: true"),
                                         sw("m", "[web]", f", undo: u, reversible: true, mode: {mode}"))))


SVC_DEP = ("version: 1\napp: {name: a}\nservices:\n  web: {platform: {kind: docker, project: n, service: web}, "
           "health: 'http://web/h', stateless: true, depends_on: [db]}\n"
           "  db: {platform: {kind: docker, project: n, service: db}}\n")


def test_depends_on_a_service_with_no_health_fails_naming_both_and_the_way_out(tmp_path):
    r = named(refused(tmp_path, SVC_DEP), "services.web.depends_on.0", "web:", "`db`", "no health", "`health`", line=4)
    assert load(write(tmp_path, SVC_DEP.replace("service: db}}", "service: db}, health: 'tcp://db:5432'}")))
    ext = SVC_DEP.replace("{kind: docker, project: n, service: db}", "{kind: external}")
    named(refused(tmp_path, ext), "services.web.depends_on.0", "no health")


def test_a_secret_shaped_header_name_fails_the_load_and_is_never_echoed(tmp_path):
    name = "AbCdEfGh0123456789AbCdEfGh0123456789-x"
    h = http_line("{method: POST, url: 'https://x.example.com/a', headers_env: {" + name + ": TOKEN_X}}")
    reasons = refused(tmp_path, plus(h))
    assert any("looks like a secret" in r.message and r.path.endswith("<key>") for r in reasons), [str(r) for r in reasons]
    no_echo(reasons, name)


@pytest.mark.parametrize("platform,kind", [("{kind: docker, project: n, service: web", "docker"),
                                           ("{kind: systemd, unit: web.service", "systemd"), ("{kind: process, port: 80", "process"),
                                           ("{kind: external", "external")])
def test_accept_wide_key_only_where_the_platform_has_a_credential(tmp_path, platform, kind):
    text = f"version: 1\napp: {{name: a}}\nservices:\n  web: {{platform: {platform}, accept_wide_key: true}}}}\n"
    named(refused(tmp_path, text), "services.web.platform.accept_wide_key", "web:", kind, "credential", line=4)


@pytest.mark.parametrize("platform", ["{kind: k8s, namespace: p, deployment: web", "{kind: vercel, project: web",
                                      "{kind: render, service: srv-abc", "{kind: railway, service: web, environment: prod",
                                      "{kind: netlify, site: web", "{kind: cloudflare, worker: web", "{kind: fly, app: web",
                                      "{kind: heroku, app: web"])
def test_accept_wide_key_loads_on_credentialed_platforms(tmp_path, platform):
    text = f"version: 1\napp: {{name: a}}\nservices:\n  web: {{platform: {platform}, accept_wide_key: true}}}}\n"
    assert load(write(tmp_path, text)).services["web"].platform.accept_wide_key is True


def test_demo_may_not_carry_accept_wide_key(tmp_path):
    (tmp_path / "sandbox").mkdir()
    text = GOOD.replace("kind: docker, project: notes, service: web", "kind: demo, accept_wide_key: true")
    named(refused(tmp_path / "sandbox", text), "services.web.platform.accept_wide_key", "demo")


def test_load_py_uses_the_exported_token_rule():
    import sys
    import clockbot.profile.load  # noqa: F401  (the package exports a function called `load`, so take the module from sys.modules)
    L = sys.modules["clockbot.profile.load"]
    from clockbot.profile import PARAM_TOKEN_RE
    assert not hasattr(L, "_TOKEN") and L.PARAM_TOKEN_RE is PARAM_TOKEN_RE
    assert "PARAM_TOKEN_RE = " not in open(L.__file__, encoding="utf-8").read()  # imported, not compiled again


def test_runbook_lists_cannot_be_changed_in_place(tmp_path):
    p = load(write(tmp_path, plus("runbooks:", "  HighErr: [restart_web]")))
    assert p.runbooks == {"HighErr": ["restart_web"]}  # still equal to a plain list (test_contract compares them)
    for op in (lambda l: l.append("x"), lambda l: l.__setitem__(0, "x"), lambda l: l.pop(), lambda l: l.clear(),
               lambda l: l.extend(["x"]), lambda l: l.insert(0, "x"), lambda l: l.sort(), lambda l: l.remove("restart_web")):
        with pytest.raises(TypeError):
            op(p.runbooks["HighErr"])
    assert p.runbook_for("HighErr", "web") == ["restart_web"] and isinstance(p.runbook_for("HighErr", "web"), list)
    p.runbook_for("HighErr", "web").append("x")  # the answer is a copy
    assert p.runbooks["HighErr"] == ["restart_web"]


def test_check_request_on_a_scale_without_max_replicas_gives_a_reason_not_a_crash():
    from clockbot.profile import check_request
    from clockbot.profile.schema import Action
    a = Action.model_validate({"verb": "scale", "targets": ["api"]})
    r = check_request(a, {"replicas": "3"})
    assert len(r) == 1 and "max_replicas" in r[0] and "`replicas`" in r[0]


# ---- Content-Type with a body; _raw_kind -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("name", ["Content-Type", "content-type", "CONTENT-TYPE"])
def test_a_content_type_header_on_an_action_with_a_body_fails_the_load(tmp_path, name):
    h = http_line("{method: POST, url: 'https://x.example.com/a', body: {a: 1}, headers_env: {" + name + ": CT_ENV}}")
    r = named(refused(tmp_path, plus(h)), "actions.m.http.headers_env." + name, "m:", "Content-Type", "body", line=8)


def test_a_content_type_header_without_a_body_is_allowed(tmp_path):
    h = http_line("{method: POST, url: 'https://x.example.com/a', headers_env: {Content-Type: CT_ENV, Accept: ACC_ENV}}")
    assert load(write(tmp_path, plus(h)))


@pytest.mark.parametrize("raw", [None, {}, {"service": "web"}, {"nonsense": 1}, "text", 5, ["a"]])
def test_a_failed_reading_of_unknown_shape_counts_as_untrusted(raw):
    from clockbot.profile.load import _raw_kind
    assert _raw_kind(raw) == ("UNTRUSTED", "unknown"), raw


def test_a_failed_reading_with_a_kind_key_keeps_its_kind():
    from clockbot.profile.load import _raw_kind
    assert _raw_kind({"promql": "y"}) == ("TRUSTED", "promql")
    assert _raw_kind({"log_text": "x", "promql": "y"}) == ("UNTRUSTED", "log_text")
    assert _raw_kind({"log_text": None}) == ("UNTRUSTED", "log_text")
