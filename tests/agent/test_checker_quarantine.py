"""B-T5 (design map 3 and 4.3, C1-C2): the action checker never sees owner prose; the request carries the fix's checks as structure.

## Interface assumptions
tests/agent/tb_rig.py items 3 and 4. `LiveRun.checker_request(words, op, params, when, checks, trusted_eids)` keeps
today's signature; `LiveRun.check_action(text)` sends `system=prompt.render_checker()` and `tools=[VERDICT_TOOL]`.
The request gains one line that starts "Checks this fix is for:" and lists the reading ids the fix's own `when`
lines read (`view.check_readings(key)`), never the owner's description.
"""
import inspect

import pytest

from clockbot.agent.collector import OK, TRUSTED, Bundle

from .tb_rig import SANDBOX_YAML, FakeSession, make_run, make_view, mutated, reply, tool_use, view_dict

MARK = "zq7checkermark"


def _prose(x):
    x["app"]["description"] = f"{MARK} app prose"
    for aid, a in x["actions"].items():
        a["description"] = f"{MARK} fix prose of {aid}"
    for rid, r in x["readings"].items():
        r["label"] = f"{MARK} label of {rid}"
    for sid, s in x["services"].items():
        s["aka"] = [f"{MARK} aka of {sid}"]


def _args():
    return dict(words="roll shop back to its previous release", op="switch_back", params={},
                when="a deploy shortly before the alert", checks=[
                    {"name": "errors_on_new_version", "state": "met", "detail": "5xx share 41%", "source": "readings"}],
                trusted_eids=["E1"])


def _bundle():
    b = Bundle()
    b.add("readings", "shop", TRUSTED, OK, {"lines": []}, "shop.error_ratio_5xx 0.41")
    return b


def test_render_checker_takes_no_view_so_no_owner_text_can_reach_it():
    from clockbot.agent import prompt
    sig = inspect.signature(prompt.render_checker)
    assert [p for p in sig.parameters.values() if p.default is p.empty] == []
    assert len(sig.parameters) == 0


def test_the_checker_request_holds_no_owner_prose(tmp_path):
    view = make_view(mutated(view_dict(SANDBOX_YAML), _prose))
    run, *_ = make_run(tmp_path, view, bundle=_bundle())
    text = run.checker_request(**_args())
    assert MARK not in text
    assert "Proposed fix: roll shop back" in text and "Trusted evidence the proposal cites:" in text


def test_the_checker_request_lists_the_checks_the_fix_is_for_as_structure_only(tmp_path):
    view = make_view(mutated(view_dict(SANDBOX_YAML), _prose))
    run, *_ = make_run(tmp_path, view, bundle=_bundle())
    text = run.checker_request(**_args())
    [line] = [x for x in text.splitlines() if x.startswith("Checks this fix is for:")]
    assert "shop.error_ratio_5xx" in line and MARK not in line
    args = _args() | {"words": "restart shop-blue", "op": "restart_service", "params": {"service": "shop-blue"}}
    [line] = [x for x in run.checker_request(**args).splitlines() if x.startswith("Checks this fix is for:")]
    assert "shop-blue.memory_high" in line and "shop-green.memory_high" not in line


async def test_the_checker_call_sends_the_fixed_checker_prompt_and_only_the_verdict_tool(tmp_path):
    from clockbot.agent import brain as br
    from clockbot.agent import prompt
    view = make_view(mutated(view_dict(SANDBOX_YAML), _prose))
    yes = reply(tool_use("verdict", verdict="yes", reason="ok"))
    run, session, *_ = make_run(tmp_path, view, replies=[yes], bundle=_bundle())
    text = run.checker_request(**_args())
    rounds = await run.check_action(text)
    assert rounds[0]["verdict"] == "yes"
    [call] = session.calls
    assert call["purpose"] == "checker" and call["system"] == prompt.render_checker()
    assert [t["name"] for t in call["tools"]] == ["verdict"]
    assert MARK not in call["system"] and MARK not in str(call["messages"]) and MARK not in str(call["tools"])


def test_the_checker_prompt_is_the_same_for_every_app():
    from clockbot.agent import prompt
    a = make_view(view_dict(SANDBOX_YAML))
    b = make_view(mutated(view_dict(SANDBOX_YAML), _prose))
    assert prompt.render_checker() == prompt.render_checker()
    assert MARK not in prompt.render_checker()
    assert "web shop" not in prompt.render_checker()
