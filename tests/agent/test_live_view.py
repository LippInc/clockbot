"""Plan critic L4 and H1 for lane B: a LiveRun keeps the view and tools it started with; the audit fields B writes keep their names.

## Interface assumptions
tests/agent/tb_rig.py items 4 and 8. A LiveRun is given its AppView at construction (`view=`) and never fetches or
re-renders on its own: a reload is the incident flow's business (lane A2 ends the incident in a hand-over naming it).
The audit field names below are the frozen interface `harness/run.py` reads (H1); a superset is fine, a rename is not.
"""
import json

from clockbot.agent import brain as br
from clockbot.agent.collector import OK, TRUSTED, UNTRUSTED, Bundle

from .tb_rig import (SANDBOX_YAML, P_YAML, RigOps, drop_action, events, make_run, make_view, mutated, reply, sha, tool_results,
                     tool_use, view_dict)


def _propose(action, kind="ACT"):
    return tool_use("propose", kind=kind, action=action, reason="r", based_on=[], citations=[])


# ---- L4 ---------------------------------------------------------------------------------------------------------
async def test_a_live_run_keeps_the_system_prompt_and_tools_it_started_with_after_the_profile_changes(tmp_path):
    from clockbot.agent import prompt
    d1 = view_dict(SANDBOX_YAML)
    d2 = drop_action(d1, "switch_back")
    v1 = make_view(d1)
    ops = RigOps(view=d1)
    probe = tool_use("probe_service", service="shop-blue")
    replies = [reply(probe), reply(_propose("switch_back")), reply()]
    run, session, ops, audit = make_run(tmp_path, v1, replies=replies, ops=ops)
    real_probe = ops.probe

    async def reload_after_probe(svc):
        out = await real_probe(svc)
        ops.view = d2                      # the file is reloaded while the incident runs: new sha, one action fewer
        return out
    ops.probe = reload_after_probe

    prop = await run.propose()
    assert prop.key == "switch_back", "a key of the view the run started with is still accepted"
    await run.diagnose([], "did not move the reading")
    want_system, want_tools = prompt.render_system(v1), json.dumps(prompt.render_tools(v1), sort_keys=True)
    assert len(session.calls) == 3
    for call in session.calls:
        assert call["system"] == want_system
        assert json.dumps(call["tools"], sort_keys=True) == want_tools
    assert ops.called("profile") == [] and ops.called("state") == [], "a LiveRun never re-fetches the view"


async def test_a_key_that_only_the_new_file_offers_is_still_refused_after_the_reload(tmp_path):
    d1 = view_dict(SANDBOX_YAML)
    d2 = mutated(d1, lambda x: x["runbooks"]["ShopLogVolumeFull"].append(["flag_log_level_debug", "firing"]))
    v1, v2 = make_view(d1), make_view(d2)
    assert "flag_log_level_debug" in v2.offered_keys() and "flag_log_level_debug" not in v1.offered_keys()
    ops = RigOps(view=d1)
    run, session, ops, audit = make_run(tmp_path, v1, ops=ops, replies=[reply(_propose("flag_log_level_debug")),
                                                                       reply(_propose("none", "NO_ACTION"))])
    ops.view = d2
    prop = await run.propose()
    assert prop.kind == "NO_ACTION"
    first = tool_results(session.calls[1]["messages"])
    assert first and first[0].get("is_error") is True


# ---- the rendered prompt is logged ----------------------------------------------------------------------------
async def test_the_audit_log_holds_a_prompt_rendered_event_with_both_hashes(tmp_path):
    from clockbot.agent import prompt
    view = make_view(view_dict(P_YAML))
    run, session, ops, audit = make_run(tmp_path, view, replies=[reply(_propose("none", "NO_ACTION"))])
    await run.propose()
    [ev] = events(tmp_path, "prompt_rendered")
    assert ev["prompt_sha256"] == sha(prompt.render_system(view))
    assert ev["profile_sha256"] == view.sha256


# ---- H1: the audit fields B writes keep their names -----------------------------------------------------------
HYPOTHESIS = {"id", "text", "confidence", "label_proposed", "label", "citations", "ruled_out", "rests_on", "uncited",
              "mismatches", "untrusted"}
PROPOSAL = {"kind", "op", "params", "reason", "citations", "based_on", "citation_problems", "untrusted_on_path", "flagged",
            "trusted_cited"}
EVIDENCE_ITEM = {"id", "source", "title", "trust", "status", "text", "error", "sha256"}
TOOL_CALL = {"name", "input", "evidence_ids_added", "error"}


async def test_hypothesis_proposal_evidence_and_tool_call_events_keep_their_field_names(tmp_path):
    view = make_view(view_dict(SANDBOX_YAML))
    b = Bundle()
    b.add("readings", "shop", TRUSTED, OK, {"lines": []}, "shop.error_ratio_5xx 0.41")
    ops = RigOps(readings={"shop.error_ratio_5xx": {"value": 0.41, "state": "ok", "source": "promql", "trust": "TRUSTED",
                                                      "why": None, "at": 1.0}})
    hyp = tool_use("record_hypothesis", id="H1", text="errors", confidence=0.7, label="ONE SOURCE", ruled_out=False,
                   citations=[{"eid": "E1", "quote": "shop.error_ratio_5xx 0.41"}], rests_on=[])
    read = tool_use("read_reading", name="shop.error_ratio_5xx")
    prop = tool_use("propose", kind="ACT", action="restart_service:shop-blue", reason="r", based_on=["H1"],
                    citations=[{"eid": "E1", "quote": "shop.error_ratio_5xx 0.41"}])
    run, session, ops, audit = make_run(tmp_path, view, replies=[reply(hyp, read, prop)], ops=ops, bundle=b)
    p = await run.propose()
    [h] = events(tmp_path, "hypothesis")
    assert HYPOTHESIS <= set(h)
    assert h["id"] == "H1" and h["label"] in ("ONE SOURCE", "UNVERIFIED") and isinstance(h["citations"], list)
    assert {"eid", "quote", "found"} <= set(h["citations"][0])
    ev = p.event()
    assert PROPOSAL <= set(ev)
    assert ev["kind"] == "ACT" and ev["op"] == "restart_service" and ev["based_on"] == ["H1"]
    assert ev["params"] == {"service": "shop-blue"}
    items = [i for e in events(tmp_path, "evidence") for i in e["items"]]
    assert items and EVIDENCE_ITEM <= set(items[0])
    assert items[0]["trust"] == "TRUSTED" and items[0]["status"] == "ok" and items[0]["source"]
    [tc] = [t for t in events(tmp_path, "tool_call") if t["name"] == "read_reading"]
    assert TOOL_CALL <= set(tc) and tc["input"] == {"name": "shop.error_ratio_5xx"} and tc["evidence_ids_added"]


async def test_a_refused_tool_call_is_still_one_tool_call_event_with_its_error(tmp_path):
    view = make_view(view_dict(SANDBOX_YAML))
    run, *_ = make_run(tmp_path, view)
    await run._run_tool(tool_use("check_fix", action="restart_service:db"))
    [tc] = events(tmp_path, "tool_call")
    assert TOOL_CALL <= set(tc) and tc["error"] and tc["evidence_ids_added"] == []
