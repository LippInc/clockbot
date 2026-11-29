"""Part 2 contract tests, loader side. Written from `specs/p2-plan.md` (picks and 'Critic answers') and
`specs/anyapp-contract.md` (sections 1-9 and amendments (z10)-(z15), (z20), (z23), (z25)) alone, blind to the
builder's code.

How each rule is tested (the contract's (b) rule: every refusal names the key and states the limit):
  * a template file holds `@V@` where the tested value goes; the line that carries it also carries `#BAD`;
  * every bad value must be refused with a reason whose path or message names the key, whose message holds
    each limit word (a tuple is a list of alternatives), and whose `line` is the marked line;
  * the same test first loads the template with a good value. A refusal test therefore cannot pass on today's
    loader by refusing every unknown key: the good sibling fails there, and so does the test.

Keys whose place in the file the contract does not spell out are listed in the return note (open points):
the probe options sit beside `probe:`, `headers:` is the literal-header map, `alias` sits on the action.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from clockbot.profile import Profile, ProfileError, Reason, load

MARK = "#BAD"

# ---------------------------------------------------------------------------------------------------------
# file building
# ---------------------------------------------------------------------------------------------------------
SERVICES = (
    '  web: {platform: {kind: docker, project: p2, service: web}, health: "http://web:8000/healthz", stateless: true, logs: docker}',
    '  worker: {platform: {kind: docker, project: p2, service: worker}, health: "http://worker:8000/healthz", stateless: true}',
    '  api: {platform: {kind: k8s, namespace: prod, deployment: api}, health: "http://api:8000/healthz", stateless: true, rollback_safe: true}',
    '  db: {platform: {kind: docker, project: p2, service: db}, health: "tcp://db:5432", stateful: true}',
)
DEFAULT_READINGS = (
    '  web.ready: {probe: "http://web:8000/ready"}',
    '  web.error_lines: {log_count: "ERROR"}',
    '  web.status_page: {http_body: "http://web:8000/status"}',
    '  web.errors: {probe: "http://web:8000/errors"}',
    '  api.errors: {probe: "http://api:8000/errors"}',
)
DOWN = '[{reading: db.up, op: "==", value: 0}]'


def mk(actions=(), readings=DEFAULT_READINGS, services=SERVICES, top=(), restart_web=True) -> str:
    lines = ["version: 1", "app: {name: p2}", "services:", *services]
    if readings:
        lines += ["readings:", *readings]
    lines += ["actions:"]
    if restart_web:
        lines += ['  restart_web: {verb: restart, targets: [web], mode: watch}']
    lines += list(actions)
    lines += list(top)
    return "\n".join(lines) + "\n"


def write(tmp: Path, text: str, name: str = "clockbot.yaml") -> Path:
    tmp.mkdir(parents=True, exist_ok=True)
    p = tmp / name
    p.write_text(text, encoding="utf-8", newline="\n")
    return p


def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9.]", "", str(s).lower())


def has(blob: str, frag) -> bool:
    alts = frag if isinstance(frag, tuple) else (frag,)
    return any(norm(a) in norm(blob) for a in alts)


def marked_lines(text: str) -> set[int]:
    return {i for i, l in enumerate(text.splitlines(), 1) if MARK in l}


def reasons_of(path: Path) -> list[Reason]:
    with pytest.raises(ProfileError) as e:
        load(path)
    return e.value.reasons


def assert_refused(tmp: Path, text: str, key: str, *limits, path_prefix: str | None = None, name="clockbot.yaml") -> Reason:
    """The file is refused; one reason names `key` (in its path or message), holds every limit word and sits on a marked line."""
    marks = marked_lines(text)
    assert marks, "test bug: the bad text has no #BAD marker"
    got = reasons_of(write(tmp, text, name))
    listing = "\n".join(f"  {r.path} line {r.line}: {r.message}" for r in got)
    hits = [r for r in got
            if has(f"{r.path} {r.message}", key) and all(has(r.message, l) for l in limits)
            and (path_prefix is None or r.path.startswith(path_prefix))]
    assert hits, f"no reason names {key!r} with {limits} (path prefix {path_prefix}); got:\n{listing}"
    on_line = [r for r in hits if r.line in marks]
    assert on_line, f"reasons naming {key!r} are not on a marked line {sorted(marks)}; got:\n{listing}"
    return on_line[0]


def fill(tpl: str, value: str) -> str:
    return tpl.replace("@V@", value)


def check_pair(tmp: Path, tpl: str, good: str, bad: str, key: str, *limits, path_prefix=None, name="clockbot.yaml"):
    """The good sibling loads; the bad value is refused naming key and limit."""
    ok = load(write(tmp / "good", fill(tpl, good), name))
    assert isinstance(ok, Profile)
    return assert_refused(tmp / "bad", fill(tpl, bad), key, *limits, path_prefix=path_prefix, name=name)


# ---------------------------------------------------------------------------------------------------------
# the one good file: every part 2 schema key in a place the contract allows
# ---------------------------------------------------------------------------------------------------------
GOOD_ALL = """\
version: 1
app: {name: p2}
services:
  web: {platform: {kind: docker, project: p2, service: web}, health: "http://web:8000/healthz", stateless: true, logs: docker, depends_on: [db], members: [web_a, web_b]}
  web_a: {platform: {kind: docker, project: p2, service: web_a}, health: "http://web-a:8000/healthz", stateless: true}
  web_b: {platform: {kind: docker, project: p2, service: web_b}, health: "http://web-b:8000/healthz", stateless: true}
  api: {platform: {kind: k8s, namespace: prod, deployment: api}, health: "http://api:8000/healthz", stateless: true, rollback_safe: true}
  db: {platform: {kind: docker, project: p2, service: db}, health: "tcp://db:5432", stateful: true}
readings:
  web.ready: {probe: "http://web:8000/ready", samples: 3, gap_s: 0.3, fail_min: 2, timeout_s: 1}
  web.errors: {probe: "http://web:8000/errors"}
actions:
  restart_pair: {verb: restart, targets: [web_a, web_b], when: [{reading: "{service}.up", op: "==", value: 0}], budget: 2/h, budget_scope: target, mode: watch}
  restart_api: {verb: restart, targets: [api], when: [{reading: api.up, op: "==", value: 0, name: api_down}], mode: watch}
  back_api: {verb: rollback, targets: [api], min_previous_live_s: 60, when: [{reading: api.up, op: "==", value: 0}], mode: watch}
  hold: {verb: set_switch, targets: [web_a], http: {method: POST, url: "http://web-a:8000/hold", body: {key: "{idempotency_key}"}}, undo: release, reversible: true, when: [{reading: db.up, op: "==", value: 0}], already: {reading: web.ready, op: "==", value: 1}, confirm: {reading: web_a.up, op: "==", value: 1, within_s: 20}, timeout_s: 30, mode: watch}
  release: {verb: set_switch, targets: [web_a], http: {method: POST, url: "http://web-a:8000/release", body: {on: false}}, when: [{reading: db.up, op: "==", value: 1}], mode: watch}
  trim: {verb: compress_logs, targets: [web_a, web_b], folder: {web_a: /var/log/a, web_b: /var/log/b}, ratio: 0.85, mode: watch}
runbooks:
  Down: [restart_pair, {action: hold, on: firing}, {action: release, on: resolved}]
runbook_fallback: none
"""


def test_good_file_with_every_part2_key_loads(tmp_path):
    p = load(write(tmp_path, GOOD_ALL))
    assert isinstance(p, Profile)
    # the keys come back under their own names, with the contract's values
    assert list(getattr(p.services["web"], "members", ())) == ["web_a", "web_b"]
    assert getattr(p.actions["back_api"], "min_previous_live_s", None) == 60
    assert getattr(p.actions["restart_pair"], "budget_scope", None) == "target"
    assert getattr(p, "runbook_fallback", None) == "none"
    probe = p.readings["web.ready"]
    assert (getattr(probe, "samples", None), getattr(probe, "gap_s", None), getattr(probe, "fail_min", None),
            getattr(probe, "timeout_s", None)) == (3, 0.3, 2, 1)
    assert set(p.runbooks["Down"][0:1]) == {"restart_pair"}


def test_defaults_when_the_new_keys_are_left_out(tmp_path):
    text = mk(actions=['  back: {verb: rollback, targets: [api], mode: watch}',
                       '  bounce: {verb: restart, targets: [web, worker], mode: watch}'],
              readings=('  web.ready: {probe: "http://web:8000/ready"}',))
    p = load(write(tmp_path, text))
    assert getattr(p.actions["back"], "min_previous_live_s", None) == 600
    assert getattr(p.actions["bounce"], "budget_scope", None) == "action"
    assert getattr(p, "runbook_fallback", None) == "generated"
    probe = p.readings["web.ready"]
    assert getattr(probe, "samples", None) == 1


# ---------------------------------------------------------------------------------------------------------
# G1 members: one level, disjoint, not nested
# ---------------------------------------------------------------------------------------------------------
def _svc(sid, extra=""):
    return f'  {sid}: {{platform: {{kind: docker, project: p2, service: {sid}}}, health: "http://{sid}:8000/h", stateless: true{extra}}}'


def test_g1_members_one_level_loads(tmp_path):
    svcs = (_svc("g1", ", members: [m1, m2]"), _svc("g2", ", members: [m3]"), _svc("m1"), _svc("m2"), _svc("m3"))
    p = load(write(tmp_path, mk(services=svcs, readings=(), restart_web=False)))
    assert list(p.services["g1"].members) == ["m1", "m2"]


G1_BAD = {
    "nested": ((_svc("g1", ", members: [m1]") + "  " + MARK, _svc("m1", ", members: [m2]") + "  " + MARK, _svc("m2")),
               ("one level", "nest")),
    "overlap": ((_svc("g1", ", members: [m1]") + "  " + MARK, _svc("g2", ", members: [m1]") + "  " + MARK, _svc("m1")),
                ("disjoint", "more than one", "already a member", "two groups", "shared")),
    "group_inside_group": ((_svc("g1", ", members: [g2]") + "  " + MARK, _svc("g2", ", members: [m1]") + "  " + MARK, _svc("m1")),
                           ("one level", "nest")),
}


@pytest.mark.parametrize("case", sorted(G1_BAD))
def test_g1_members_refusals(tmp_path, case):
    svcs, limit = G1_BAD[case]
    good_svcs = (_svc("g1", ", members: [m1]"), _svc("m1"), _svc("m2"))
    load(write(tmp_path / "good", mk(services=good_svcs, readings=(), restart_web=False)))
    assert_refused(tmp_path / "bad", mk(services=svcs, readings=(), restart_web=False), "members", limit, path_prefix="services.")


# ---------------------------------------------------------------------------------------------------------
# S1 {idempotency_key}: allowed in a header value and a body value, refused in argv
# ---------------------------------------------------------------------------------------------------------
HTTP_TPL = ('  poke: {verb: set_switch, targets: [web], http: {method: POST, url: "http://web:8000/p", '
            'body: {k: "@V@"}}, reversible: true, undo: poke_off, when: ' + DOWN + ', mode: watch}')
POKE_OFF = ('  poke_off: {verb: set_switch, targets: [web], http: {method: POST, url: "http://web:8000/p", body: {on: false}}, '
            'when: [{reading: db.up, op: "==", value: 1}], mode: watch}')


def test_s1_idempotency_key_in_a_body_value_loads(tmp_path):
    p = load(write(tmp_path, mk(actions=[fill(HTTP_TPL, "{idempotency_key}"), POKE_OFF])))
    assert "poke" in p.actions


def test_s1_idempotency_key_in_a_header_value_loads(tmp_path):
    text = mk(actions=[
        '  poke: {verb: set_switch, targets: [web], http: {method: POST, url: "http://web:8000/p", '
        'headers: {Idempotency-Key: "{idempotency_key}"}, body: {on: true}}, reversible: true, undo: poke_off, '
        'when: ' + DOWN + ', mode: watch}', POKE_OFF])
    p = load(write(tmp_path, text))
    assert "poke" in p.actions


def test_s1_idempotency_key_in_argv_is_refused(tmp_path):
    tpl = mk(actions=['  runit: {verb: run_action, targets: [web], argv: ["/usr/local/bin/x", "@V@"], when: ' + DOWN + f'}}  {MARK}'])
    check_pair(tmp_path, tpl, "plain", "{idempotency_key}", "idempotency_key", "argv", path_prefix="actions.runit")


# ---------------------------------------------------------------------------------------------------------
# (z10) when on restart and rollback
# ---------------------------------------------------------------------------------------------------------
def test_z10_when_forms_that_load(tmp_path):
    text = mk(actions=[
        '  a1: {verb: restart, targets: [web, worker], when: [{reading: "{service}.up", op: "==", value: 0}], mode: watch}',
        '  a2: {verb: restart, targets: [web], when: [{reading: web.latency_s, op: ">", value: 2, for_s: 30}], mode: watch}',
        '  a3: {verb: restart, targets: [web], when: [{reading: web.ready, op: "==", value: 0}], mode: watch}',
        '  a4: {verb: rollback, targets: [api], when: [{reading: api.up, op: "==", value: 0}, {reading: db.up, op: "==", value: 1}], mode: watch}',
        '  a5: {verb: restart, targets: [web, api], when: [{reading: "{service}.errors", op: ">", value: 5}], mode: watch}',
    ])
    p = load(write(tmp_path, text))
    assert set(p.actions) >= {"a1", "a2", "a3", "a4", "a5"}


@pytest.mark.parametrize("verb,target", [("restart", "web"), ("rollback", "api")])
def test_z10_a_when_with_no_line_on_the_acted_on_service_is_refused(tmp_path, verb, target):
    tpl = mk(actions=[f'  bounce: {{verb: {verb}, targets: [{target}], when: [{{reading: @V@, op: "==", value: 0}}], mode: watch}}  {MARK}'])
    check_pair(tmp_path, tpl, f"{target}.up", "db.up", "when", target, path_prefix="actions.bounce")


@pytest.mark.parametrize("verb,target", [("restart", "web"), ("rollback", "api")])
def test_z10_an_empty_when_list_is_refused(tmp_path, verb, target):
    """A `when` list replaces the built-in trigger, so an empty one would leave no trigger at all."""
    tpl = mk(actions=[f'  bounce: {{verb: {verb}, targets: [{target}], when: @V@, mode: watch}}  {MARK}'])
    good = '[{reading: ' + target + '.up, op: "==", value: 0}]'
    check_pair(tmp_path, tpl, good, "[]", "when", ("at least one", "empty", "no line", "trigger"), path_prefix="actions.bounce")


@pytest.mark.parametrize("verb,target", [("restart", "web"), ("rollback", "api")])
def test_z10_when_on_an_untrusted_reading_is_refused(tmp_path, verb, target):
    tpl = mk(actions=[f'  bounce: {{verb: {verb}, targets: [{target}], when: [{{reading: {target}.up, op: "==", value: 0}}, '
                      f'{{reading: @V@, op: "==", value: 1}}], mode: watch}}  {MARK}'])
    check_pair(tmp_path, tpl, "db.up", "web.status_page", "web.status_page", ("untrusted", "trusted"), path_prefix="actions.bounce")


def test_z10_log_count_is_never_the_only_when_input(tmp_path):
    tpl = mk(actions=['  bounce: {verb: restart, targets: [web], when: [{reading: @V@, op: ">=", value: 10}], mode: watch}  ' + MARK])
    check_pair(tmp_path, tpl, "web.up", "web.error_lines", "when", ("alone", "only", "log"), path_prefix="actions.bounce")


def test_z10_service_token_needs_the_reading_for_every_target(tmp_path):
    readings = ('  web.errors: {probe: "http://web:8000/errors"}', '  api.errors: {probe: "http://api:8000/errors"}')
    good = mk(actions=['  bounce: {verb: restart, targets: [web, api], when: [{reading: "{service}.errors", op: ">", value: 5}], mode: watch}'],
              readings=readings)
    load(write(tmp_path / "good", good))
    bad = mk(actions=['  bounce: {verb: restart, targets: [web, api], when: [{reading: "{service}.errors", op: ">", value: 5}], mode: watch}  ' + MARK],
             readings=readings[:1])
    assert_refused(tmp_path / "bad", bad, "when", "api.errors", path_prefix="actions.bounce")


# ---------------------------------------------------------------------------------------------------------
# (z12) min_previous_live_s 60-3600, default 600, no zero
# ---------------------------------------------------------------------------------------------------------
LIVE_TPL = mk(actions=['  back: {verb: rollback, targets: [api], min_previous_live_s: @V@, mode: watch}  ' + MARK])


@pytest.mark.parametrize("bad", ["0", "59", "3601", "-1"])
def test_z12_min_previous_live_s_out_of_range(tmp_path, bad):
    check_pair(tmp_path, LIVE_TPL, "60", bad, "min_previous_live_s", "60", "3600", path_prefix="actions.back")


@pytest.mark.parametrize("good", ["60", "600", "3600"])
def test_z12_min_previous_live_s_boundaries_load(tmp_path, good):
    p = load(write(tmp_path, fill(LIVE_TPL, good)))
    assert getattr(p.actions["back"], "min_previous_live_s", None) == int(good)


# ---------------------------------------------------------------------------------------------------------
# (z13) probe samples / gap_s / fail_min / timeout_s
# ---------------------------------------------------------------------------------------------------------
def _probe(opts: str) -> str:
    return mk(readings=(f'  web.ready: {{probe: "http://web:8000/ready", {opts}}}  {MARK}',))


PROBE_BAD = [
    ("samples", "samples: @V@, timeout_s: 0.8, gap_s: 0.5", "2", "0", ("1", "5")),
    ("samples", "samples: @V@, timeout_s: 0.8, gap_s: 0.5", "5", "6", ("1", "5")),
    ("gap_s", "samples: 2, timeout_s: 1, gap_s: @V@", "0.1", "0.05", ("0.1", "5")),
    ("gap_s", "samples: 2, timeout_s: 1, gap_s: @V@", "5", "5.5", ("0.1", "5")),
    ("fail_min", "samples: 3, timeout_s: 1, fail_min: @V@", "3", "0", ("1", "samples")),
    ("fail_min", "samples: 3, timeout_s: 1, fail_min: @V@", "3", "4", ("samples",)),
    ("fail_min", "fail_min: @V@", "1", "2", ("samples",)),  # samples defaults to 1
    ("timeout_s", "timeout_s: @V@", "0.2", "0.1", ("0.2", "10")),
    ("timeout_s", "timeout_s: @V@", "8", "10.5", ("0.2", "10")),  # 8 s is the real ceiling at samples 1 (z32); 10.5 breaks the range itself
]


@pytest.mark.parametrize("key,opts,good,bad,limits", PROBE_BAD, ids=[f"{k}-{b}" for k, _, _, b, _ in PROBE_BAD])
def test_z13_probe_options_out_of_range(tmp_path, key, opts, good, bad, limits):
    check_pair(tmp_path, _probe(opts), good, bad, key, *limits, path_prefix="readings.web.ready")


def test_z13_probe_options_at_their_boundaries_load(tmp_path):
    """Each boundary inside a set that fits z32 (samples x timeout_s + (samples - 1) x gap_s <= 8 s)."""
    for i, opts in enumerate((
            "samples: 5, gap_s: 0.75, fail_min: 5, timeout_s: 1",   # samples 5 and fail_min 5; exactly 8.0 s, the z32 edge
            "samples: 1, gap_s: 5, fail_min: 1, timeout_s: 3",      # gap_s 5 (a single sample never waits)
            "timeout_s: 8",                                         # the largest timeout that fits at samples 1
            "samples: 1, gap_s: 0.1, fail_min: 1, timeout_s: 0.2",  # the low set
    )):
        load(write(tmp_path / f"b{i}", _probe(opts)))


def test_z32_a_probe_whose_worst_case_is_over_8_seconds_is_refused(tmp_path):
    """samples x timeout_s + (samples - 1) x gap_s: 2 x 4 + 1 x 0.5 = 8.5 s."""
    tpl = mk(readings=(f'  web.ready: {{probe: "http://web:8000/ready", samples: 2, timeout_s: @V@, gap_s: 0.5}}  {MARK}',))
    r = check_pair(tmp_path, tpl, "3.75", "4", "web.ready", "8", path_prefix="readings.web.ready")  # 3.75 gives exactly 8.0
    assert r.path.startswith("readings.web.ready")


# ---------------------------------------------------------------------------------------------------------
# B1 budget_scope
# ---------------------------------------------------------------------------------------------------------
SCOPE_TPL = mk(actions=['  bounce: {verb: restart, targets: [web, worker], budget: 2/h, budget_scope: @V@, mode: watch}  ' + MARK])


def test_b1_budget_scope_values(tmp_path):
    check_pair(tmp_path, SCOPE_TPL, "target", "service", "budget_scope", "target", "action", path_prefix="actions.bounce")
    p = load(write(tmp_path / "act", fill(SCOPE_TPL, "action")))
    assert getattr(p.actions["bounce"], "budget_scope", None) == "action"


# ---------------------------------------------------------------------------------------------------------
# R1 runbook entries {action, on}
# ---------------------------------------------------------------------------------------------------------
RB_ACTIONS = ['  hold: {verb: set_switch, targets: [web], http: {method: POST, url: "http://web:8000/h", body: {on: true}}, reversible: true, undo: release, when: ' + DOWN + ', mode: watch}',
              '  release: {verb: set_switch, targets: [web], http: {method: POST, url: "http://web:8000/r", body: {on: false}}, when: [{reading: db.up, op: "==", value: 1}], mode: watch}']


def _rb(entry: str) -> str:
    return mk(actions=RB_ACTIONS, top=("runbooks:", f"  Down: [restart_web, {entry}]  {MARK}"))


def test_r1_runbook_entries_with_on(tmp_path):
    p = load(write(tmp_path, mk(actions=RB_ACTIONS, top=("runbooks:", "  Down: [restart_web, {action: hold, on: firing}, {action: release, on: resolved}, hold]"))))
    assert "Down" in p.runbooks


def test_r1_on_must_be_firing_or_resolved(tmp_path):
    tpl = _rb("{action: hold, on: @V@}")
    check_pair(tmp_path, tpl, "firing", "later", "on", "firing", "resolved", path_prefix="runbooks.Down")


def test_r1_entry_naming_an_undeclared_action(tmp_path):
    tpl = _rb("{action: @V@, on: firing}")
    check_pair(tmp_path, tpl, "hold", "nowhere", "action", "nowhere", path_prefix="runbooks.Down")


def test_r1_entry_without_an_action(tmp_path):
    good = _rb("{action: hold, on: firing}")
    load(write(tmp_path / "good", good))
    assert_refused(tmp_path / "bad", _rb("{on: firing}"), "action", path_prefix="runbooks.Down")


# ---------------------------------------------------------------------------------------------------------
# F2 runbook_fallback
# ---------------------------------------------------------------------------------------------------------
def test_f2_runbook_fallback_values(tmp_path):
    tpl = mk(top=("runbooks:", "  Own: [restart_web]", f"runbook_fallback: @V@  {MARK}"))
    check_pair(tmp_path, tpl, "none", "sometimes", "runbook_fallback", "generated", "none")


def test_f2_none_leaves_an_alert_without_its_own_runbook_page_only(tmp_path):
    base = ("runbooks:", "  Own: [restart_web]")
    gen = load(write(tmp_path / "g", mk(top=base + ("runbook_fallback: generated",))))
    none = load(write(tmp_path / "n", mk(top=base + ("runbook_fallback: none",))))
    assert gen.runbook_for("Other", "web") == ["restart_web"]
    assert none.runbook_for("Other", "web") == []
    assert none.runbook_for("Own", "web") == ["restart_web"]  # an alert's own runbook is still used


# ---------------------------------------------------------------------------------------------------------
# (z14) already, confirm, code-reserved check names; (z25) confirm like a when line
# ---------------------------------------------------------------------------------------------------------
def _switch(extra: str) -> str:
    return ('  poke: {verb: set_switch, targets: [web], http: {method: POST, url: "http://web:8000/p", body: {on: true}}, '
            f'reversible: true, undo: poke_off, when: {DOWN}, {extra}, mode: watch}}  {MARK}')


def _sw(extra: str) -> str:
    return mk(actions=[_switch(extra), POKE_OFF])


ALREADY_BAD = [
    ("untrusted-reading", "already: {reading: @V@, op: '==', value: 1}", "web.ready", "web.status_page", ("untrusted", "trusted")),
    ("unknown-op", "already: {reading: web.ready, op: '@V@', value: 1}", "==", "~=", ("==", "!=", "<=")),
    ("undeclared-reading", "already: {reading: @V@, op: '==', value: 1}", "web.ready", "web.nothing_here", ("web.nothing_here",)),
]


@pytest.mark.parametrize("name,extra,good,bad,limits", ALREADY_BAD, ids=[c[0] for c in ALREADY_BAD])
def test_z14_already_is_checked_like_a_when_line(tmp_path, name, extra, good, bad, limits):
    check_pair(tmp_path, _sw(extra), good, bad, "already", *limits, path_prefix="actions.poke")


def test_z14_already_belongs_to_set_switch_and_run_action_only(tmp_path):
    tpl = mk(actions=['  bounce: {verb: restart, targets: [web], @V@mode: watch}  ' + MARK])
    check_pair(tmp_path, tpl, "", "already: {reading: web.ready, op: '==', value: 1}, ", "already", "set_switch", "run_action",
               path_prefix="actions.bounce")


def test_z14_already_loads_on_run_action_too(tmp_path):
    text = mk(actions=['  runit: {verb: run_action, targets: [web], argv: ["/usr/local/bin/x"], when: ' + DOWN +
                       ', already: {reading: web.ready, op: "==", value: 1}, mode: watch}'])
    assert "runit" in load(write(tmp_path, text)).actions


def reserved_names() -> tuple[str, ...]:
    """The loader's own list (round 7 exports it from `clockbot.profile`); never a copy kept in the tests."""
    import clockbot.profile as pkg
    names = getattr(pkg, "RESERVED_CHECK_NAMES", None)
    if names is None:
        pytest.fail("clockbot.profile does not export RESERVED_CHECK_NAMES (the lead's answer 7: test against the exported list)")
    return tuple(names)


def test_z14_the_exported_reserved_list_holds_the_names_the_contract_names():
    assert {"flag_differs", "runbook_allows", "rotated_files_present", "previous_release_id"} <= set(reserved_names())


def test_z14_every_code_reserved_check_name_is_refused_on_a_when_line(tmp_path):
    names = reserved_names()
    assert names, "the exported reserved list is empty"
    tpl = mk(actions=['  bounce: {verb: restart, targets: [web], when: [{reading: web.up, op: "==", value: 0, name: @V@}], mode: watch}  ' + MARK])
    for i, reserved in enumerate(names):
        check_pair(tmp_path / f"n{i}", tpl, "my_check", reserved, "name", ("reserved", "code"), path_prefix="actions.bounce")


CONFIRM_BAD = [
    ("within-zero", "confirm: {reading: web.up, op: '==', value: 1, within_s: @V@}", "1", "0", ("1", "600")),
    ("within-601", "confirm: {reading: web.up, op: '==', value: 1, within_s: @V@}", "60", "601", ("1", "600")),
    ("within-over-default-timeout", "confirm: {reading: web.up, op: '==', value: 1, within_s: @V@}", "60", "61", ("timeout_s",)),
    ("within-over-own-timeout", "timeout_s: 30, confirm: {reading: web.up, op: '==', value: 1, within_s: @V@}", "30", "31", ("timeout_s",)),
    ("untrusted-reading", "confirm: {reading: @V@, op: '==', value: 1, within_s: 10}", "web.up", "web.status_page", ("untrusted", "trusted")),
    ("unknown-op", "confirm: {reading: web.up, op: '@V@', value: 1, within_s: 10}", ">=", "=>", ("==", "!=", "<=")),
    ("not-finite", "confirm: {reading: web.up, op: '==', value: @V@, within_s: 10}", "1", ".inf", ("finite", "number")),
    ("undeclared-reading", "confirm: {reading: @V@, op: '==', value: 1, within_s: 10}", "web.up", "web.nothing_here", ("web.nothing_here",)),
]


@pytest.mark.parametrize("name,extra,good,bad,limits", CONFIRM_BAD, ids=[c[0] for c in CONFIRM_BAD])
def test_z25_confirm_is_checked_like_a_when_line(tmp_path, name, extra, good, bad, limits):
    check_pair(tmp_path, _sw(extra), good, bad, "confirm", *limits, path_prefix="actions.poke")


def test_z25_confirm_within_s_boundaries_and_missing(tmp_path):
    for extra in ("timeout_s: 600, confirm: {reading: web.up, op: '==', value: 1, within_s: 600}",
                  "confirm: {reading: web.up, op: '==', value: 1, within_s: 60}"):  # within_s == default timeout_s
        load(write(tmp_path, _sw(extra)))
    assert_refused(tmp_path / "bad", _sw("confirm: {reading: web.up, op: '==', value: 1}"), "within_s", path_prefix="actions.poke")


# ---------------------------------------------------------------------------------------------------------
# (z11) compress folder: one path or {target: path}, every target covered
# ---------------------------------------------------------------------------------------------------------
FOLDER_TPL = mk(actions=['  trim: {verb: compress_logs, targets: [web, worker], folder: @V@, ratio: 0.8, mode: watch}  ' + MARK])


def test_z11_folder_one_path_or_a_map(tmp_path):
    for v in ("/var/log/app", "{web: /var/log/web, worker: /var/log/worker}"):
        load(write(tmp_path, fill(FOLDER_TPL, v)))


def test_z11_folder_map_missing_a_target(tmp_path):
    check_pair(tmp_path, FOLDER_TPL, "{web: /var/log/web, worker: /var/log/worker}", "{web: /var/log/web}",
               "folder", "worker", path_prefix="actions.trim")


def test_z11_folder_map_value_with_dotdot(tmp_path):
    check_pair(tmp_path, FOLDER_TPL, "{web: /var/log/web, worker: /var/log/worker}",
               "{web: /var/log/web, worker: /var/log/../etc}", "folder", ("..", "parent"), path_prefix="actions.trim")


# ---------------------------------------------------------------------------------------------------------
# A1 alias: gone with the ops API's built-in table (part 2's legacy lane), refused inside sandbox/ and outside
# ---------------------------------------------------------------------------------------------------------
ALIAS_TPL = mk(actions=[
    '  flag_a: {verb: set_switch, targets: [web], http: {method: POST, url: "http://web:8000/f", body: {v: x}}, reversible: true, undo: flag_b, '
    'when: ' + DOWN + ', @V@mode: watch}  ' + MARK,
    '  flag_b: {verb: set_switch, targets: [web], http: {method: POST, url: "http://web:8000/f", body: {v: y}}, when: [{reading: db.up, op: "==", value: 1}], mode: watch}'])
ALIAS = "alias: {op: set_flag, params: {name: degraded_mode, value: 'on'}}, "


@pytest.mark.parametrize("folder", ["sandbox", "elsewhere"])
def test_a1_alias_is_refused_inside_sandbox_and_outside(tmp_path, folder):
    load(write(tmp_path / f"{folder}-good", fill(ALIAS_TPL, "")))   # the same file without the alias loads
    assert_refused(tmp_path / folder, fill(ALIAS_TPL, ALIAS), "alias", "gone", path_prefix="actions.flag_a")


def test_a1_alias_is_refused_on_other_verbs_too(tmp_path):
    tpl = mk(actions=['  bounce: {verb: restart, targets: [web], @V@mode: watch}  ' + MARK])
    assert_refused(tmp_path / "sandbox", fill(tpl, ALIAS), "alias", "gone", path_prefix="actions.bounce")
    load(write(tmp_path / "sandbox2", fill(tpl, "")))


# ---------------------------------------------------------------------------------------------------------
# L1: the built-in reading <svc>.clockbot_restarts_1h is a known reading in a when line
# ---------------------------------------------------------------------------------------------------------
def test_l1_clockbot_restarts_1h_is_a_known_reading(tmp_path):
    text = mk(actions=['  runit: {verb: run_action, targets: [web], argv: ["/usr/local/bin/x"], when: [{reading: web.clockbot_restarts_1h, op: ">=", value: 1}], mode: watch}'])
    assert "runit" in load(write(tmp_path, text)).actions
    bad = mk(actions=['  runit: {verb: run_action, targets: [web], argv: ["/usr/local/bin/x"], when: [{reading: web.clockbot_restarts_2h, op: ">=", value: 1}], mode: watch}  ' + MARK])
    assert_refused(tmp_path / "bad", bad, "web.clockbot_restarts_2h", path_prefix="actions.runit")


# ---------------------------------------------------------------------------------------------------------
# the harness itself, on rules today's loader already enforces (these pass today: they test the checkers above)
# ---------------------------------------------------------------------------------------------------------
BUDGET_TPL = mk(actions=['  bounce: {verb: restart, targets: [web], budget: @V@, mode: watch}  ' + MARK])


def test_harness_accepts_a_real_refusal_that_names_key_and_limit(tmp_path):
    r = check_pair(tmp_path, BUDGET_TPL, "2/h", "101/h", "budget", "100", path_prefix="actions.bounce")
    assert r.line is not None


def test_harness_rejects_a_file_that_loads(tmp_path):
    with pytest.raises(pytest.fail.Exception):
        assert_refused(tmp_path, fill(BUDGET_TPL, "2/h"), "budget", "100")


def test_harness_rejects_a_refusal_that_does_not_state_the_limit(tmp_path):
    with pytest.raises(AssertionError):
        assert_refused(tmp_path, fill(BUDGET_TPL, "101/h"), "budget", "a limit the message never states")


def test_harness_rejects_a_refusal_on_the_wrong_line(tmp_path):
    wrong = fill(BUDGET_TPL, "101/h").replace("  " + MARK, "").replace("  restart_web:", "  restart_web:  " + MARK, 1)
    with pytest.raises(AssertionError):
        assert_refused(tmp_path, wrong, "budget", "100")


def test_harness_rejects_a_good_sibling_that_does_not_load(tmp_path):
    with pytest.raises(ProfileError):
        check_pair(tmp_path, BUDGET_TPL, "101/h", "101/h", "budget", "100")
