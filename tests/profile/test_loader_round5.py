"""Loader round 5: the schema side of part 2 (members, the idempotency token, `when` on restart and rollback,
rollback floor, probe sampling, budget scope, runbook phases, `already`/`confirm`, runbook fallback, the sandbox-only
alias, per-target folders, alert-expiry defaults). Each rule has a good and a bad case."""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from clockbot.profile import ProfileError, load
from tests.profile.test_loader_unit import GOOD, WHEN_DB_DOWN, http_line, named, plus, refused, run_line, sw, write

# GOOD with `web` on k8s (restart and rollback both run there), rollback_safe; extra lines start at line 8.
R5 = GOOD.replace("kind: docker, project: notes, service: web", "kind: k8s, namespace: p, deployment: web").replace(
    "stateless: true}", "stateless: true, rollback_safe: true}", 1)


def p5(*lines: str) -> str:
    return R5 + "".join(l + "\n" for l in lines)


def svcs(*lines: str) -> str:
    return "version: 1\napp: {name: a}\nservices:\n" + "".join("  " + l + "\n" for l in lines)


def dk(name: str, extra: str = "") -> str:
    return f"{name}: {{platform: {{kind: docker, project: n, service: {name}}}{extra}}}"


# ---- 1. G1 members --------------------------------------------------------------------------------------------------------------
def test_members_load_as_a_tuple_of_declared_services(tmp_path):
    p = load(write(tmp_path, svcs(dk("front", ", members: [blue, green]"), dk("blue"), dk("green"), dk("solo"))))
    assert p.services["front"].members == ("blue", "green") and p.services["solo"].members == ()


@pytest.mark.parametrize("members,fragments", [
    ("[front]", ("front:", "members names itself")),
    ("[ghost]", ("front:", "`ghost`", "not a declared service")),
    ("[blue, blue]", ("front:", "`blue`", "twice")),
    ("[mid]", ("front:", "`mid`", "members of its own", "one level")),
])
def test_bad_members_name_the_service_and_the_rule(tmp_path, members, fragments):
    text = svcs(dk("front", f", members: {members}"), dk("blue"), dk("mid", ", members: [blue]"))
    named(refused(tmp_path, text), "services.front.members.0" if "twice" not in fragments else "services.front.members.1",
          *fragments, line=4)


def test_a_service_in_two_member_lists_is_refused_naming_both(tmp_path):
    text = svcs(dk("one", ", members: [blue]"), dk("two", ", members: [blue]"), dk("blue"))
    named(refused(tmp_path, text), "services.two.members.0", "two:", "`blue`", "already a member of `one`", line=5)


def test_a_member_that_has_members_is_one_level_too_deep_from_either_side(tmp_path):
    text = svcs(dk("top", ", members: [mid]"), dk("mid", ", members: [leaf]"), dk("leaf"))
    reasons = refused(tmp_path, text)
    assert [r.path for r in reasons] == ["services.top.members.0"], [str(r) for r in reasons]


def test_members_default_to_none_and_a_failed_service_is_no_member_error(tmp_path):
    assert load(write(tmp_path, GOOD)).services["web"].members == ()


# ---- 2. S1 the idempotency token --------------------------------------------------------------------------------------------------
KEY = "{idempotency_key}"
WHEN_WEB_DOWN = "[{reading: web.up, op: \"==\", value: 0}]"


def test_the_idempotency_token_loads_in_a_body_field_and_a_header(tmp_path):
    h = http_line('{method: PUT, url: "http://web/x", body: {value: on, key: "' + KEY + '"}, headers: {Idempotency-Key: "' + KEY + '"}}')
    a = load(write(tmp_path, plus(h))).actions["m"]
    assert a.http.body["key"] == KEY and dict(a.http.headers) == {"Idempotency-Key": KEY}


def test_the_idempotency_token_is_refused_in_argv_with_a_named_reason(tmp_path):
    reasons = refused(tmp_path, plus(run_line(["/opt/app/tool", KEY], name="m")))
    named(reasons, "actions.m.argv.1", "m:", "argv[1]", "`{idempotency_key}`", "http header or body", line=8)


def test_the_idempotency_token_may_not_sit_inside_a_longer_body_string(tmp_path):
    h = http_line('{method: PUT, url: "http://web/x", body: {k: "id-' + KEY + '"}}')
    named(refused(tmp_path, plus(h)), "actions.m.http.body.k", "m:", "longer string")


def test_the_idempotency_token_is_not_a_param_name_and_not_for_a_url(tmp_path):
    text = plus(run_line(["/opt/app/tool", "{idempotency_key}x"], name="n"),
                http_line('{method: PUT, url: "http://web/' + KEY + '"}', name="u"))
    reasons = refused(tmp_path, text)
    named(reasons, "actions.u.http.url", "u:")
    text2 = plus(run_line(["/opt/app/tool", "{idempotency_key}"], params="{idempotency_key: {enum: [a]}}", name="p"))
    named(refused(tmp_path, text2), "actions.p.params.idempotency_key", "p:", "reserved")


def test_a_header_value_other_than_the_token_is_refused(tmp_path):
    h = http_line('{method: PUT, url: "http://web/x", headers: {X-Thing: plain}}')
    named(refused(tmp_path, plus(h)), "actions.m.http.headers", "`{idempotency_key}`", "headers_env")


def test_a_literal_content_type_header_with_a_body_is_refused(tmp_path):
    h = http_line('{method: PUT, url: "http://web/x", body: {a: 1}, headers: {Content-Type: "' + KEY + '"}}')
    named(refused(tmp_path, plus(h)), "actions.m.http.headers.Content-Type", "m:", "Content-Type", "body")


# ---- 3. z10 `when` on restart and rollback -------------------------------------------------------------------------------------
def rb(name: str, when: str, verb: str = "rollback", targets: str = "[web]", extra: str = "") -> str:
    return f"  {name}: {{verb: {verb}, targets: {targets}, mode: watch, when: {when}{extra}}}"


@pytest.mark.parametrize("verb", ["restart", "rollback"])
@pytest.mark.parametrize("reading", ['"{service}.up"', "web.latency_s", "web.running"])
def test_when_on_restart_and_rollback_loads_when_a_line_reads_the_target(tmp_path, verb, reading):
    p = load(write(tmp_path, p5(rb("r", f"[{{reading: {reading}, op: \">=\", value: 0}}]", verb))))
    assert p.actions["r"].when[0].reading.endswith((".up", ".latency_s", ".running"))


def test_when_may_be_a_declared_reading_whose_id_starts_with_the_target(tmp_path):
    text = R5.replace("actions:\n", "readings:\n  web.probe_ok: {probe: 'http://web/h'}\nactions:\n") + \
        rb("r", '[{reading: web.probe_ok, op: "==", value: 1}]') + "\n"
    assert load(write(tmp_path, text)).actions["r"].when[0].reading == "web.probe_ok"


def test_a_when_that_never_reads_the_acted_on_service_is_refused(tmp_path):
    reasons = refused(tmp_path, p5(rb("r", '[{reading: db.up, op: "==", value: 0}]')))
    named(reasons, "actions.r.when", "r:", "must read the service it acts on", "{service}", line=8)


def test_a_service_token_line_must_exist_for_every_target(tmp_path):
    text = R5.replace("actions:\n", "  web2: {platform: {kind: k8s, namespace: p, deployment: w2}}\nactions:\n") + \
        rb("r", '[{reading: "{service}.up", op: ">=", value: 1}]', targets="[web, web2]") + "\n"
    named(refused(tmp_path, text), "actions.r.when.0.reading", "r:", "web2 has no health", "web2.up")


def test_a_service_token_with_no_such_reading_names_the_target_reading(tmp_path):
    reasons = refused(tmp_path, p5(rb("r", '[{reading: "{service}.nothing", op: ">=", value: 1}]')))
    named(reasons, "actions.r.when.0.reading", "r:", "{service}.nothing", "`web.nothing`", "not a reading")


def test_when_on_restart_and_rollback_is_trusted_only_and_a_log_count_never_stands_alone(tmp_path):
    base = R5.replace("actions:\n", "readings:\n  web.errs: {log_count: 'ERROR'}\n  web.txt: {log_text: 'ERROR'}\nactions:\n")
    reasons = refused(tmp_path, base + rb("r", '[{reading: web.txt, op: "==", value: 1}]') + "\n")
    named(reasons, "actions.r.when.0.reading", "UNTRUSTED")
    reasons = refused(tmp_path, base + rb("r", '[{reading: web.errs, op: ">", value: 3}]', "restart") + "\n")
    named(reasons, "actions.r.when", "never the only input")


def test_a_when_line_name_is_a_label_and_a_code_check_name_is_refused(tmp_path):
    ok = p5(rb("r", '[{reading: "{service}.up", op: "==", value: 0, name: slow_start}]'))
    assert load(write(tmp_path, ok)).actions["r"].when[0].name == "slow_start"
    for reserved in ("already_in_place", "flag_differs", "memory_high", "budget", "errors_on_new_version", "dependency_failing"):
        bad = p5(rb("r", '[{reading: "{service}.up", op: "==", value: 0, name: ' + reserved + '}]'))
        named(refused(tmp_path, bad), "actions.r.when.0.name", "r:", f"`{reserved}`", "label")
    bad = p5(rb("r", '[{reading: "{service}.up", op: "==", value: 0, name: "not id shaped"}]'))
    named(refused(tmp_path, bad), "actions.r.when.0.name")


def test_when_stays_refused_on_scale_and_compress_logs(tmp_path):
    text = plus("  c: {verb: compress_logs, targets: [web], folder: /var/log/w, ratio: 0.8, when: " + WHEN_DB_DOWN + "}")
    named(refused(tmp_path, text), "actions.c.when", "not allowed on verb compress_logs")


def test_name_is_a_when_field_not_an_impact_field(tmp_path):
    text = plus("impact:", '  - {reading: web.up, op: ">=", value: 1, name: slo}')
    assert any(r.path == "impact.0.name" for r in refused(tmp_path, text))


# ---- 4. z12 rollback min_previous_live_s -------------------------------------------------------------------------------------
def test_min_previous_live_s_defaults_to_600_and_takes_60_to_3600(tmp_path):
    assert load(write(tmp_path, p5(rb("r", WHEN_WEB_DOWN)))).actions["r"].min_previous_live_s == 600
    for n in (60, 3600, 900):
        assert load(write(tmp_path, p5(rb("r", WHEN_WEB_DOWN, extra=f", min_previous_live_s: {n}")))).actions["r"].min_previous_live_s == n


@pytest.mark.parametrize("n", ["0", "59", "3601", "-5", "'600'", "1.5"])
def test_min_previous_live_s_outside_60_to_3600_is_refused(tmp_path, n):
    r = refused(tmp_path, p5(rb("r", WHEN_WEB_DOWN, extra=f", min_previous_live_s: {n}")))
    named(r, "actions.r.min_previous_live_s", "r:", "from 60 to 3600")


def test_min_previous_live_s_belongs_to_rollback_only(tmp_path):
    named(refused(tmp_path, p5(rb("r", WHEN_WEB_DOWN, "restart", extra=", min_previous_live_s: 120"))),
          "actions.r.min_previous_live_s", "not allowed on verb restart")


# ---- 5. z13 probe sampling -----------------------------------------------------------------------------------------------------
def probe(extra: str) -> str:
    return "version: 1\napp: {name: a}\nservices:\n  web: {platform: {kind: external}}\nreadings:\n  web.p: {probe: 'http://x.example.com/h'" + extra + "}\n"


def test_probe_sampling_defaults_and_a_full_set_load(tmp_path):
    r = load(write(tmp_path, probe(""))).readings["web.p"]
    assert (r.samples, r.gap_s, r.fail_min, r.timeout_s) == (1, 1.0, 1, 3.0)
    r = load(write(tmp_path, probe(", samples: 3, gap_s: 0.3, fail_min: 2, timeout_s: 1"))).readings["web.p"]
    assert (r.samples, r.gap_s, r.fail_min, r.timeout_s) == (3, 0.3, 2, 1)
    for ok in (", samples: 5, fail_min: 5, gap_s: 1.5, timeout_s: 0.2", ", samples: 1, gap_s: 0.1, timeout_s: 0.2"):  # (z32) both fit 8 s
        load(write(tmp_path, probe(ok)))


@pytest.mark.parametrize("extra,field,words", [
    (", samples: 0", "samples", "from 1 to 5"), (", samples: 6", "samples", "from 1 to 5"),
    (", samples: '2'", "samples", "from 1 to 5"), (", gap_s: 0.05", "gap_s", "from 0.1 to 5"),
    (", gap_s: 5.5", "gap_s", "from 0.1 to 5"), (", timeout_s: 0.1", "timeout_s", "from 0.2 to 10"),
    (", timeout_s: 11", "timeout_s", "from 0.2 to 10"), (", timeout_s: x", "timeout_s", "from 0.2 to 10"),
    (", fail_min: 0", "fail_min", "from 1"),
])
def test_probe_sampling_out_of_range_names_the_field_and_the_limit(tmp_path, extra, field, words):
    named(refused(tmp_path, probe(extra)), f"readings.web.p.{field}", "web.p:", f"`{field}`", words)


def test_fail_min_above_samples_is_refused(tmp_path):
    named(refused(tmp_path, probe(", samples: 2, fail_min: 3")), "readings.web.p.fail_min", "`fail_min`", "`samples`")
    named(refused(tmp_path, probe(", fail_min: 2")), "readings.web.p.fail_min", "`samples`")


def test_probe_sampling_belongs_to_a_probe_reading_only(tmp_path):
    text = svcs(dk("web")) + "readings:\n  web.e: {log_count: x, samples: 2}\n"
    named(refused(tmp_path, text), "readings.web.e", "`samples`", "probe", "log_count")


# ---- 6. B1 budget_scope -----------------------------------------------------------------------------------------------------------
def test_budget_scope_defaults_to_action_and_takes_target(tmp_path):
    a = load(write(tmp_path, p5(rb("r", WHEN_WEB_DOWN, "restart", extra=", budget: 2/h")))).actions["r"]
    assert a.budget_scope == "action"
    a = load(write(tmp_path, p5(rb("r", WHEN_WEB_DOWN, "restart", extra=", budget: 2/h, budget_scope: target")))).actions["r"]
    assert a.budget_scope == "target"


@pytest.mark.parametrize("value", ["host", "'true'", "1"])
def test_a_bad_budget_scope_names_the_choices(tmp_path, value):
    named(refused(tmp_path, p5(rb("r", WHEN_WEB_DOWN, "restart", extra=f", budget: 2/h, budget_scope: {value}"))),
          "actions.r.budget_scope", "r:", "target", "action")


def test_budget_scope_without_a_budget_is_refused(tmp_path):
    named(refused(tmp_path, p5(rb("r", WHEN_WEB_DOWN, "restart", extra=", budget_scope: target"))),
          "actions.r.budget_scope", "r:", "needs `budget`")


# ---- 7. R1 runbook phases ---------------------------------------------------------------------------------------------------------
RB_ACTIONS = ("  a: {verb: restart, targets: [web], mode: watch}", "  b: {verb: restart, targets: [web], mode: watch}")


def test_runbook_entries_take_a_phase_and_a_plain_id_stays_plain(tmp_path):
    text = p5(*RB_ACTIONS, "runbooks:", "  H: [a, {action: b, on: resolved}, {action: a, on: firing}]")
    p = load(write(tmp_path, text))
    assert p.runbooks == {"H": ["a", "b", "a"]}  # plain lists of ids, as before
    assert p.runbook_entries("H", "web") == [("a", "any"), ("b", "resolved"), ("a", "firing")]
    assert p.runbook_for("H", "web") == ["a", "b", "a"]
    assert p.runbook_for("H", "web", phase="firing") == ["a", "a"]  # a plain id fires on both phases
    assert p.runbook_for("H", "web", phase="resolved") == ["a", "b"]


def test_a_runbook_of_plain_ids_is_all_any(tmp_path):
    p = load(write(tmp_path, p5(*RB_ACTIONS, "runbooks:", "  H: [a, b]")))
    assert p.runbook_entries("H", "web") == [("a", "any"), ("b", "any")]
    assert p.runbook_for("H", "web", phase="resolved") == ["a", "b"]


@pytest.mark.parametrize("entry,fragments", [
    ("{action: a, on: now}", ("runbook H:", "`on`", "firing", "resolved")),
    ("{action: a}", ("runbook H:", "needs `on`")),
    ("{action: a, on: firing, why: x}", ("runbook H:", "unknown key `why`")),
    ("{on: firing}", ("runbook H:", "needs `action`")),
    ("{action: 5, on: firing}", ("runbook H:", "`action`", "action id")),
    ("{action: ghost, on: firing}", ("runbook H:", "`ghost`", "not a declared action")),
    ("5", ("runbook H:", "action id")),
])
def test_a_bad_runbook_entry_names_the_runbook_and_the_rule(tmp_path, entry, fragments):
    text = p5(*RB_ACTIONS, "runbooks:", f"  H: [{entry}]")
    named(refused(tmp_path, text), "runbooks.H.0", *fragments)


# ---- 8. z14 already and confirm ---------------------------------------------------------------------------------------------------
def sw5(extra: str, name: str = "m") -> str:
    return f"  {name}: {{verb: set_switch, targets: [web], argv: [/usr/bin/true], when: {WHEN_DB_DOWN}{extra}}}"


def test_already_and_confirm_load_on_set_switch_and_run_action(tmp_path):
    extra = ', already: {reading: web.up, op: "==", value: 1}, confirm: {reading: web.up, op: "==", value: 1, within_s: 30}'
    p = load(write(tmp_path, plus(sw5(extra), run_line(["/opt/app/t"], extra=extra))))
    for name in ("m", "x"):
        a = p.actions[name]
        assert (a.already.reading, a.already.op, a.already.value) == ("web.up", "==", 1)
        assert (a.confirm.reading, a.confirm.op, a.confirm.value, a.confirm.within_s) == ("web.up", "==", 1, 30)
    assert load(write(tmp_path, plus(sw5("")))).actions["m"].already is None


@pytest.mark.parametrize("block", ["already", "confirm"])
def test_a_check_must_read_a_declared_trusted_reading(tmp_path, block):
    w = ", within_s: 5" if block == "confirm" else ""
    named(refused(tmp_path, plus(sw5(f', {block}: {{reading: web.ghost, op: "==", value: 1{w}}}'))),
          f"actions.m.{block}.reading", "m:", f"`{block}`", "not a reading")
    text = LOGS + sw5(f', {block}: {{reading: web.t, op: "==", value: 1{w}}}') + "\n"
    named(refused(tmp_path, text), f"actions.m.{block}.reading", "UNTRUSTED")


LOGS = GOOD.replace("actions:\n", "readings:\n  web.t: {log_text: ERROR}\nactions:\n")


def test_a_check_on_a_service_without_health_is_refused(tmp_path):
    text = GOOD.replace('health: "tcp://db:5432", ', "") + sw5(', already: {reading: db.up, op: "==", value: 1}') + "\n"
    named(refused(tmp_path, text), "actions.m.already.reading", "db has no health")


@pytest.mark.parametrize("extra,path,words", [
    (', already: {reading: web.up, op: "=~", value: 1}', "actions.m.already.op", "op"),
    (', already: {reading: web.up, op: "==", value: yes}', "actions.m.already.value", "finite number"),
    (', already: {reading: web.up, op: "=="}', "actions.m.already.value", "value"),
    (', already: {reading: web.up, op: "==", value: 1, for_s: 5}', "actions.m.already.for_s", "unknown key"),
    (', confirm: {reading: web.up, op: "==", value: 1}', "actions.m.confirm.within_s", "within_s"),
    (', confirm: {reading: web.up, op: "==", value: 1, within_s: 0}', "actions.m.confirm.within_s", "from 1 to 600"),
    (', confirm: {reading: web.up, op: "==", value: 1, within_s: 601, wait: 1}', "actions.m.confirm.wait", "unknown key"),
    (', confirm: {reading: web.up, op: "==", value: 1, within_s: x}', "actions.m.confirm.within_s", "from 1 to 600"),
])
def test_a_bad_already_or_confirm_names_the_field(tmp_path, extra, path, words):
    named(refused(tmp_path, plus(sw5(extra))), path, "m:", words)


def test_confirm_may_not_wait_longer_than_the_action_timeout(tmp_path):
    c = ', confirm: {reading: web.up, op: "==", value: 1, within_s: %d}'
    assert load(write(tmp_path, plus(sw5(c % 60)))).actions["m"].confirm.within_s == 60  # the default timeout_s is 60
    named(refused(tmp_path, plus(sw5(c % 61))), "actions.m.confirm.within_s", "m:", "within_s 61", "timeout_s 60", line=8)
    assert load(write(tmp_path, plus(sw5(c % 100 + ", timeout_s: 100")))).actions["m"].confirm.within_s == 100
    named(refused(tmp_path, plus(sw5(c % 101 + ", timeout_s: 100"))), "actions.m.confirm.within_s", "timeout_s 100")


@pytest.mark.parametrize("block", ['already: {reading: web.up, op: "==", value: 1}',
                                   'confirm: {reading: web.up, op: "==", value: 1, within_s: 5}'])
def test_already_and_confirm_are_not_for_other_verbs(tmp_path, block):
    r = refused(tmp_path, p5(rb("r", WHEN_WEB_DOWN, "restart", extra=", " + block)))
    named(r, "actions.r." + block.split(":")[0], "not allowed on verb restart")


# ---- 9. F2 runbook_fallback ---------------------------------------------------------------------------------------------------------
def test_runbook_fallback_defaults_to_generated_and_none_releases_nothing(tmp_path):
    base = p5(*RB_ACTIONS, "runbooks:", "  H: [a]")
    p = load(write(tmp_path, base))
    assert p.runbook_fallback == "generated" and p.runbook_for("Other", "web") == ["restart_web", "a", "b"]
    p = load(write(tmp_path, base + "runbook_fallback: none\n"))
    assert p.runbook_fallback == "none" and p.runbook_for("Other", "web") == [] and p.runbook_for("H", "web") == ["a"]
    assert load(write(tmp_path, base + "runbook_fallback: generated\n")).runbook_fallback == "generated"


@pytest.mark.parametrize("value", ["maybe", "'off'", "true", "5"])
def test_a_bad_runbook_fallback_names_the_choices(tmp_path, value):
    named(refused(tmp_path, GOOD + f"runbook_fallback: {value}\n"), "runbook_fallback", "generated", "none")


# ---- 10. A1 alias is sandbox-only ---------------------------------------------------------------------------------------------------
ALIAS = ', alias: {op: set_flag, params: {name: level, value: info}}'


def test_alias_loads_in_a_sandbox_folder_and_is_refused_elsewhere(tmp_path):
    (tmp_path / "sandbox").mkdir()
    text = plus(sw5(ALIAS))
    a = load(write(tmp_path / "sandbox", text)).actions["m"]
    assert a.alias.op == "set_flag" and dict(a.alias.params) == {"name": "level", "value": "info"}
    r = refused(tmp_path, text)
    named(r, "actions.m.alias", "m:", "alias", "sandbox/", line=8)
    shutil.rmtree(tmp_path / "sandbox")


def test_alias_is_for_set_switch_only_and_needs_an_id_shaped_op(tmp_path):
    (tmp_path / "sandbox").mkdir()
    named(refused(tmp_path / "sandbox", plus(run_line(["/opt/app/t"], extra=ALIAS))), "actions.x.alias", "not allowed on verb run_action")
    bad = plus(sw5(', alias: {op: "not an id", params: {}}'))
    assert any(r.path == "actions.m.alias.op" for r in refused(tmp_path / "sandbox", bad))


def test_two_actions_may_not_share_one_alias_and_the_op_is_not_an_action_id(tmp_path):
    (tmp_path / "sandbox").mkdir()
    dup = plus(sw5(ALIAS), sw5(ALIAS, name="n"))
    named(refused(tmp_path / "sandbox", dup), "actions.n.alias", "n:", "same alias", "`m`")
    same_op = plus(sw5(", alias: {op: n, params: {a: b}}"), sw5("", name="n"))
    named(refused(tmp_path / "sandbox", same_op), "actions.m.alias", "m:", "`n`", "action id")
    both = plus(sw5(ALIAS), sw5(', alias: {op: set_flag, params: {name: level, value: debug}}', name="n"))
    assert load(write(tmp_path / "sandbox", both)).actions["n"].alias.params["value"] == "debug"


# ---- 11. z11 compress_logs folder: one path or a map ---------------------------------------------------------------------------
def cl(folder: str) -> str:
    return plus(f"  c: {{verb: compress_logs, targets: [web, db], folder: {folder}, ratio: 0.8}}")


def test_folder_is_one_path_or_a_map_of_target_to_path(tmp_path):
    a = load(write(tmp_path, cl("/var/log/app"))).actions["c"]
    assert a.folder_for("web") == "/var/log/app" and a.folder_for("db") == "/var/log/app"
    a = load(write(tmp_path, cl("{web: /var/log/w, db: /var/log/d}"))).actions["c"]
    assert a.folder_for("web") == "/var/log/w" and a.folder_for("db") == "/var/log/d"


@pytest.mark.parametrize("folder,fragments", [
    ("{web: /var/log/w}", ("c:", "`db`", "no folder")),
    ("{web: /var/log/w, db: /var/log/d, zzz: /x}", ("c:", "`zzz`", "not a target")),
    ("{web: /var/log/w, db: logs}", ("folder", "absolute")),
    ("{web: /var/log/w, db: /var/../etc}", ("folder", "`..`")),
    ("{web: /var/log/w, db: 5}", ("folder",)),
    ("{}", ("c:", "no folder")),
    ("5", ("folder", "path")),
    ("[/var/log/w]", ("folder", "path")),
])
def test_a_bad_folder_map_names_the_target_or_the_path_rule(tmp_path, folder, fragments):
    named(refused(tmp_path, cl(folder)), "actions.c.folder", *fragments)


# ---- 12. z16 resolve_after_s defaults per source kind ----------------------------------------------------------------------------
def source_default(tmp_path, src: str) -> int:
    p = load(write(tmp_path, plus("alerts:", "  sources: [" + src + "]")))
    return p.alerts.sources[0].resolve_after_s


GEN = ("{id: g, kind: generic, secret_env: G_SECRET, auth: hmac, fields: {name: a.n, status: a.s, service: a.v, fingerprint: a.f}, "
       "firing_values: [firing], resolved_values: [ok]")


@pytest.mark.parametrize("src,expected", [
    ("{id: am, kind: alertmanager, secret_env: AM_SECRET}", 15300),
    ("{id: gr, kind: grafana, secret_env: G_SECRET, auth: bearer}", 15300),
    ("{id: b, kind: builtin}", 900),
    ("{id: s, kind: sentry, secret_env: S_SECRET}", 900),
    ("{id: u, kind: uptime_kuma, secret_env: U_SECRET}", 900),
    ("{id: c, kind: checkly, secret_env: C_SECRET}", 900),
    (GEN + "}", 900),
])
def test_resolve_after_s_defaults_by_source_kind(tmp_path, src, expected):
    assert source_default(tmp_path, src) == expected


def test_resolve_after_s_keeps_its_range_and_an_explicit_value_wins(tmp_path):
    assert source_default(tmp_path, "{id: am, kind: alertmanager, secret_env: AM_SECRET, resolve_after_s: 120}") == 120
    for n in (59, 86401):
        named(refused(tmp_path, plus("alerts:", "  sources: [{id: am, kind: alertmanager, secret_env: AM_SECRET, resolve_after_s: %d}]" % n)),
              "alerts.sources.0.resolve_after_s", "from 60 to 86400")


# ---- the top-level keys ---------------------------------------------------------------------------------------------------------------
def test_the_unknown_top_level_key_message_lists_runbook_fallback(tmp_path):
    r = refused(tmp_path, GOOD + "nonsense: 1\n")
    assert any("runbook_fallback" in x.message for x in r)


# ---- 15. `already` is not a `when` line --------------------------------------------------------------------------------------------
def test_already_alone_is_not_a_trigger_and_is_refused_like_no_when_at_all(tmp_path):
    only = "  m: {verb: set_switch, targets: [web], argv: [/usr/bin/true], already: {reading: web.up, op: '==', value: 1}}"
    none = "  m: {verb: set_switch, targets: [web], argv: [/usr/bin/true]}"
    a = named(refused(tmp_path, plus(only)), "actions.m.when", "m:", "needs at least one `when`", line=8)
    b = named(refused(tmp_path, plus(none)), "actions.m.when", "m:", "needs at least one `when`", line=8)
    assert a.message == b.message
    both = only[:-1] + ", when: " + WHEN_DB_DOWN + "}"
    assert load(write(tmp_path, plus(both))).actions["m"].already is not None


# ---- 14. platform `kind: external`: watched through its health probe only ------------------------------------------------------------
EXT = svcs(dk("web", ", depends_on: [pay]"),
           "pay: {platform: {kind: external, provider: acme}, health: 'https://pay.example.com/health'}")


def test_an_external_service_may_be_depended_on_and_has_no_driver_block(tmp_path):
    p = load(write(tmp_path, EXT))
    assert p.services["pay"].platform.kind == "external" and p.services["web"].depends_on == ("pay",)
    assert load(write(tmp_path, EXT.replace("{kind: external, provider: acme}", "{kind: external}"))).services["pay"]


def test_an_action_may_not_target_an_external_service(tmp_path):
    text = EXT + "actions:\n  r: {verb: restart, targets: [pay], mode: watch}\n"
    named(refused(tmp_path, text), "actions.r.targets.0", "r:", "pay", "external", "no verb runs on it")


def test_an_external_service_takes_no_platform_fields_and_no_driver_readings(tmp_path):
    named(refused(tmp_path, EXT.replace("provider: acme", "unit: x")), "services.pay.platform.unit", "unknown key")
    text = EXT + ("actions:\n  s: {verb: set_switch, targets: [web], argv: [/usr/bin/true], "
                  "when: [{reading: pay.running, op: '==', value: 0}]}\n")
    named(refused(tmp_path, text), "actions.s.when.0.reading", "s:", "pay", "external")
    ok = EXT + ("actions:\n  s: {verb: set_switch, targets: [web], argv: [/usr/bin/true], "
                "when: [{reading: pay.up, op: '==', value: 0}]}\n")
    assert load(write(tmp_path, ok)).actions["s"].when[0].reading == "pay.up"


def test_depending_on_an_external_service_without_a_health_probe_is_refused(tmp_path):
    named(refused(tmp_path, EXT.replace(", health: 'https://pay.example.com/health'", "")),
          "services.web.depends_on.0", "web:", "`pay`", "no health")


# ---- 13. the draft sandbox file, every GAP line un-commented -------------------------------------------------------------------------
DRAFT = Path(__file__).parent / "fixtures" / "sandbox" / "clockbot.yaml"  # the folder is called sandbox on purpose: `demo` and `alias` need it
L1_LINE = '      - {reading: shop.clockbot_restarts_1h, op: ">=", value: 1}   # GAP-L1: preconditions.py:222-226 (leak_recurred)\n'


def test_the_draft_sandbox_file_loads_with_every_gap_line_un_commented(tmp_path):
    """Every `# GAP-` line is in, the L1 reading line included: the file loads as it stands."""
    p = load(DRAFT)
    assert [c.reading for c in p.actions["flag_recommendations_off"].when] == [
        "shop.flag_recommendations_off", "shop.memory_high", "shop.clockbot_restarts_1h"]


@pytest.fixture
def draft_without_l1(tmp_path):
    text = DRAFT.read_text(encoding="utf-8")
    assert L1_LINE in text
    (tmp_path / "sandbox").mkdir()
    return write(tmp_path / "sandbox", text.replace(L1_LINE, ""))


def test_the_draft_sandbox_file_loads_without_the_l1_line(draft_without_l1):
    p = load(draft_without_l1)
    assert list(p.services) == ["shop", "shop-blue", "shop-green", "payments"]
    assert p.services["shop"].members == ("shop-blue", "shop-green")
    assert [p.services[s].platform.kind for s in ("shop", "shop-blue", "shop-green", "payments")] == ["demo", "docker", "docker", "external"]
    assert len(p.actions) == 9 and p.runbook_fallback == "none"
    assert p.actions["switch_back"].verb == "rollback" and "min_previous_live_s" not in p.actions["switch_back"].model_fields_set
    assert p.actions["switch_back"].min_previous_live_s == 600
    r = p.actions["restart_service"]
    assert r.budget_scope == "target" and r.when[0].reading == "{service}.memory_high"
    assert p.actions["compress_logs"].folder_for("shop-green") == "/var/log/shop/green"
    pr = p.readings["payments.probe_1s"]
    assert (pr.samples, pr.gap_s, pr.fail_min, pr.timeout_s) == (3, 0.3, 2, 1)
    f = p.actions["flag_degraded_on"]
    assert f.alias.op == "set_flag" and dict(f.alias.params) == {"name": "degraded_mode", "value": "on"}
    assert f.http.body["idempotency_key"] == "{idempotency_key}" and f.timeout_s == 5
    assert dict(f.http.headers_env) == {"X-Platform-Key": "PLATFORM_KEY"} and f.already.value == 1  # headers_env and timeout_s load since round 4
    assert p.runbook_entries("ShopLatencyHigh", "shop") == [("flag_degraded_on", "firing"), ("flag_degraded_off", "resolved")]
    assert p.runbook_for("ShopLatencyHigh", "shop", phase="resolved") == ["flag_degraded_off"]
    assert p.runbook_for("Unlisted", "shop") == []
    assert [s.resolve_after_s for s in p.alerts.sources] == [900, 15300]


def test_the_draft_sandbox_file_outside_a_sandbox_folder_is_refused_for_demo_and_alias(draft_without_l1, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    shutil.copy(draft_without_l1, elsewhere / "clockbot.yaml")
    with pytest.raises(ProfileError) as e:
        load(elsewhere / "clockbot.yaml")
    paths = {r.path for r in e.value.reasons}
    assert "services.shop.platform.kind" in paths and "actions.flag_log_level_info.alias" in paths
    assert not any(p.startswith("services.shop-blue") for p in paths)  # the colours are docker, not demo


# ---- L1: the built-in reading <svc>.clockbot_restarts_1h ---------------------------------------------------------------------------------
L1 = "clockbot_restarts_1h"


def test_l1_reading_is_a_trusted_built_in_in_the_list():
    from clockbot.profile import BUILTIN_READINGS, SERVICE_READINGS
    assert L1 in SERVICE_READINGS and L1 in BUILTIN_READINGS
    assert {"up", "latency_s", "running", "starts_10m", "oom", "memory_ratio", "last_change_at"} <= set(SERVICE_READINGS)


def test_l1_reading_loads_in_when_already_confirm_and_impact(tmp_path):
    name = f"web.{L1}"
    blocks = (f', already: {{reading: {name}, op: "==", value: 0}}, confirm: {{reading: {name}, op: "<", value: 3, within_s: 5}}')
    text = plus(f"  m: {{verb: set_switch, targets: [web], argv: [/usr/bin/true], when: [{{reading: {name}, op: \">=\", value: 1}}]{blocks}}}",
                "impact:", f"  - {{reading: {name}, op: \"<\", value: 5}}")
    p = load(write(tmp_path, text))
    assert p.actions["m"].when[0].reading == name and p.impact[0].reading == name
    r = load(write(tmp_path, p5(rb("r", f'[{{reading: "{{service}}.{L1}", op: ">=", value: 1}}]', "restart")))).actions["r"]
    assert r.when[0].reading == "{service}." + L1  # and `{service}.` expands to a known reading for every target


def test_a_near_miss_of_the_l1_reading_is_refused_and_the_refusal_lists_the_real_one(tmp_path):
    for bad in ("web.clockbot_restarts_2h", "web.clockbot_restart_1h", "web.clockbot_restarts_1h_x"):
        text = plus(f"  m: {{verb: run_action, targets: [web], argv: [/usr/bin/true], when: [{{reading: {bad}, op: \">=\", value: 1}}]}}")
        r = named(refused(tmp_path, text), "actions.m.when.0.reading", "not a reading", bad.split(".")[1], L1)
        assert "<service>.<built-in>" in r.message


def test_l1_reading_is_not_available_on_an_external_service(tmp_path):
    text = EXT_L1 = svcs(dk("web"), "pay: {platform: {kind: external}, health: 'https://p.example.com/h'}") + (
        "actions:\n  m: {verb: run_action, targets: [web], argv: [/usr/bin/true], "
        f"when: [{{reading: pay.{L1}, op: \">=\", value: 1}}]}}\n")
    named(refused(tmp_path, text), "actions.m.when.0.reading", "pay", "external")


def test_l1_name_is_taken_for_declared_readings(tmp_path):
    text = svcs(dk("web")) + f"readings:\n  web.{L1}: {{log_count: x}}\n"
    named(refused(tmp_path, text), f"readings.web.{L1}", "built-in")
