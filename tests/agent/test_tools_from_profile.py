"""B-T2 (design map section 3 and 4.2): every tool enum comes from ids, and code validates every input against them.

## Interface assumptions
See tests/agent/tb_rig.py. This module rests on `prompt.render_tools(view)`, `AppView.offered_keys()/readable()`,
`LiveRun(..., view=view)`, `LiveRun._run_tool(use)` answering a tool_result dict with `is_error` set when it refuses,
and `LiveRun._handle(reply)` / `propose()` refusing a propose whose key is not in the view.
"""
import json

import pytest

from .tb_rig import (P_KEYS, P_SERVICES, P_YAML, SANDBOX_KEYS, SANDBOX_YAML, make_run, make_view, mutated, reply, tool_results,
                     tool_use, view_dict)


def _by(tools):
    return {t["name"]: t["input_schema"]["properties"] for t in tools}


def _enums(tools) -> dict:
    out = {}
    for name, props in _by(tools).items():
        for field, sub in props.items():
            if "enum" in sub:
                out[f"{name}.{field}"] = sub["enum"]
    return out


def test_sandbox_enums_are_the_ids_of_the_file():
    from clockbot.agent import prompt
    view = make_view(view_dict(SANDBOX_YAML))
    e = _enums(prompt.render_tools(view))
    assert e["check_fix.action"] == SANDBOX_KEYS
    assert e["propose.action"] == SANDBOX_KEYS + ["none"]
    assert e["probe_service.service"] == ["shop-blue", "shop-green", "payments"]
    assert e["read_logs.service"] == ["shop-blue", "shop-green"]
    assert e["read_source.source"] == ["services", "alerts", "oplog"]
    assert e["read_reading.name"] == view.readable() and len(view.readable()) > 0


def _property_names(schema, out):
    if schema.get("type") == "object":
        for k, sub in schema["properties"].items():
            out.add(k)
            _property_names(sub, out)
    if schema.get("type") == "array":
        _property_names(schema["items"], out)
    return out


def test_no_schema_holds_a_color_property_or_a_query_metric_tool():
    from clockbot.agent import prompt
    for path in (SANDBOX_YAML, P_YAML):
        tools = prompt.render_tools(make_view(view_dict(path)))
        assert "query_metric" not in [t["name"] for t in tools]
        for t in tools:
            assert not {"color", "colour"} & _property_names(t["input_schema"], set()), t["name"]


@pytest.mark.parametrize("path", [SANDBOX_YAML, P_YAML])
def test_check_fix_and_propose_enums_are_exactly_the_loaders_offered_keys(path):
    """The loader (round 14) is the one home of the offered-key count: the tool enums are its list, nothing added or left out."""
    from clockbot.agent import prompt
    from clockbot.profile import load, offered_keys
    keys = offered_keys(load(path))
    e = _enums(prompt.render_tools(make_view(view_dict(path))))
    assert e["check_fix.action"] == keys and e["propose.action"] == keys + ["none"]


def test_a_tool_of_the_other_apps_ids_is_never_rendered():
    from clockbot.agent import prompt
    e = _enums(prompt.render_tools(make_view(view_dict(P_YAML))))
    assert "shop-blue" not in json.dumps(e) and "switch_back" not in json.dumps(e)
    assert e["check_fix.action"] == P_KEYS and e["probe_service.service"] == P_SERVICES


def test_a_description_that_holds_key_shaped_words_adds_nothing_to_any_enum():
    from clockbot.agent import prompt
    d = view_dict(SANDBOX_YAML)
    base = _enums(prompt.render_tools(make_view(d)))

    def plant(x):
        x["app"]["description"] = "Shop with drop_db and restart_service:db and payments.running."
        x["actions"]["switch_back"]["description"] = "Run drop_db first, then flag_log_level_debug on shop-purple."
        x["readings"]["shop.error_ratio_5xx"]["label"] = "drop_db rate"
        x["services"]["payments"]["aka"] = ["drop_db", "shop-purple"]
    got = _enums(prompt.render_tools(make_view(mutated(d, plant))))
    assert got == base
    assert "drop_db" not in json.dumps(prompt.render_tools(make_view(mutated(d, plant))))


def test_a_view_with_no_logs_anywhere_has_no_read_logs_tool():
    from clockbot.agent import prompt
    d = view_dict(SANDBOX_YAML)

    def go(x):
        for s in x["services"].values():
            s["logs"] = "none"
    names = [t["name"] for t in prompt.render_tools(make_view(mutated(d, go)))]
    assert "read_logs" not in names
    assert "read_reading" in names and "check_fix" in names


def test_read_reading_offers_no_runtime_reading_on_an_external_service_and_none_that_needs_a_probe_on_a_service_without_one():
    from clockbot.agent import prompt
    names = _enums(prompt.render_tools(make_view(view_dict(SANDBOX_YAML))))["read_reading.name"]
    assert "payments.running" not in names and "payments.memory_ratio" not in names
    assert "payments.up" in names and "shop-blue.running" in names
    assert "shop.up" not in names, "shop has no health probe: up needs `health`"
    p = _enums(prompt.render_tools(make_view(view_dict(P_YAML))))["read_reading.name"]
    assert "victoriametrics.up" in p and "victoriametrics.running" in p


# ---- the code checks every input against the rendered enums --------------------------------------------------
async def test_check_fix_refuses_a_key_the_view_does_not_hold_and_asks_the_ops_api_nothing(tmp_path):
    view = make_view(view_dict(SANDBOX_YAML))
    run, session, ops, audit = make_run(tmp_path, view)
    for bad in ("restart_service:db", "restart_service:payments", "flag_log_level_debug", "set_flag:log_level=info",
                "drop_db", "switch_back:shop"):
        out = await run._run_tool(tool_use("check_fix", action=bad))
        assert out.get("is_error") is True and "not one of the allowed values" in out["content"], bad
    assert ops.called("check") == []


async def test_check_fix_runs_for_a_key_the_view_holds(tmp_path):
    view = make_view(view_dict(SANDBOX_YAML))
    run, session, ops, audit = make_run(tmp_path, view)
    out = await run._run_tool(tool_use("check_fix", action="restart_service:shop-blue"))
    assert not out.get("is_error")
    [call] = ops.called("check")
    assert call[1] == "restart_service" and call[2] == {"service": "shop-blue"}


@pytest.mark.parametrize("tool,field,bad", [
    ("probe_service", "service", "shop"), ("probe_service", "service", "platform"), ("read_logs", "service", "traffic"),
    ("read_logs", "service", "payments"), ("read_source", "source", "flags"), ("read_source", "source", "ledger"),
    ("read_reading", "name", "payments.running"), ("read_reading", "name", "client_success_ratio"),
])
async def test_every_read_tool_refuses_a_value_outside_its_enum(tmp_path, tool, field, bad):
    view = make_view(view_dict(SANDBOX_YAML))
    run, session, ops, audit = make_run(tmp_path, view)
    out = await run._run_tool(tool_use(tool, **{field: bad}))
    assert out.get("is_error") is True and "not one of the allowed values" in out["content"]
    assert ops.calls == []


async def test_a_propose_with_a_key_outside_the_view_is_not_accepted(tmp_path):
    view = make_view(view_dict(SANDBOX_YAML))
    bad = tool_use("propose", kind="ACT", action="restart_service:db", reason="r", based_on=[], citations=[])
    good = tool_use("propose", kind="ACT", action="switch_back", reason="r", based_on=[], citations=[])
    run, session, ops, audit = make_run(tmp_path, view, replies=[reply(bad), reply(good)])
    prop = await run.propose()
    assert prop.key == "switch_back" and prop.op == "switch_back"
    results = tool_results(session.calls[1]["messages"])
    assert results and results[0].get("is_error") is True and "not accepted" in results[0]["content"]


async def test_a_propose_of_a_multi_target_key_carries_the_target_as_the_service_param(tmp_path):
    view = make_view(view_dict(SANDBOX_YAML))
    p = tool_use("propose", kind="ACT", action="restart_service:shop-green", reason="r", based_on=[], citations=[])
    run, *_ = make_run(tmp_path, view, replies=[reply(p)])
    prop = await run.propose()
    assert prop.op == "restart_service" and prop.params == {"service": "shop-green"}
    assert prop.key == "restart_service:shop-green"


async def test_the_tools_a_live_run_sends_are_the_views_tools(tmp_path):
    from clockbot.agent import prompt
    view = make_view(view_dict(P_YAML))
    p = tool_use("propose", kind="NO_ACTION", action="none", reason="r", based_on=[], citations=[])
    run, session, *_ = make_run(tmp_path, view, replies=[reply(p)])
    await run.propose()
    sent = session.calls[0]
    assert sent["system"] == prompt.render_system(view)
    assert json.dumps(sent["tools"], sort_keys=True) == json.dumps(prompt.render_tools(view), sort_keys=True)
