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
  db: {platform: {kind: docker, project: notes, service: db}, stateful: true}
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
    assert VERB_ORDER == ("rollback", "set_switch", "run_action", "restart", "scale", "compress_logs")
    assert set(VERBS) == {"restart", "rollback", "scale", "set_switch", "compress_logs", "run_action", "page"}
    assert BUILTIN_READINGS == ("up", "latency_s", "running", "starts_10m", "oom", "memory_ratio", "last_change_at")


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
     "app.hold_s", ("less than or equal to 600",), 2),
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
     "alerts.sources.0", ("needs `secret_env`",), 9),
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
                           "impact, readings, alerts, actions, runbooks, page"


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
        "  web.p: {probe: 'http://web:8000/some/long/path/that/goes/on/and/on/and/on/12345'}\n"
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
    assert p.runbook_for("HighErrorRate", None) == ["maint_on", "restart_web"]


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
    assert [v for v in VERB_ORDER] == ["rollback", "set_switch", "run_action", "restart", "scale", "compress_logs"]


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
