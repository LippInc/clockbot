"""B-T4 (design map section 3, lane B; G2): a fix rests on a finding that cites a reading its own checks read.

The table of per-fix condition sources (rules.CONDITION_EVIDENCE) leaves the code: the readings a fix's condition
rests on are the readings its own `when` lines read (`view.check_readings(key)`), and a citation counts only when
its quote is in the line of that reading, in a TRUSTED item that answered.

## Interface assumptions
tests/agent/tb_rig.py item 5 (evidence lines carry `reading`), plus: `brain.add_check_item(bundle, key, body)` reads
each check dict's `reading` (the reading id or None) and `source_kind` (G2) and writes `reading` on the item's
lines; `LiveRun.basis_gap(prop)` returns None when the fix has a basis, else a BasisGap with `.no_evidence`.
"""
import pytest

from clockbot.agent import brain as br
from clockbot.agent.collector import FAILED, OK, TRUSTED, UNTRUSTED, Bundle

from .tb_rig import SANDBOX_YAML, make_run, make_view, view_dict

ERR = "shop.error_ratio_5xx"


def line(text, reading, kind="metrics"):
    return {"text": text, "kinds": [kind], "reading": reading}


def reading_item(b, title, *lines, trust=TRUSTED, status=OK):
    return b.add("readings", title, trust, status, {"lines": list(lines)}, "\n".join(x["text"] for x in lines))


def check_body(*checks):
    return {"would_run": True, "checks": list(checks)}


def chk(name, detail, reading, source_kind="promql", state="met"):
    return {"name": name, "state": state, "detail": detail, "source": "readings", "reading": reading,
            "source_kind": source_kind}


def _bundle():
    b = Bundle()
    b.add("alert", "ShopErrorRateHigh", TRUSTED, OK, {}, "alert ShopErrorRateHigh firing")                      # E1
    reading_item(b, "shop", line("shop.error_ratio_5xx 0.41", ERR), line("shop.memory_high 0", "shop.memory_high"))  # E2
    reading_item(b, "shop-blue", line("shop-blue.memory_high 1", "shop-blue.memory_high"))                    # E3
    reading_item(b, "shop-green", line("shop-green.memory_high 1", "shop-green.memory_high"))                 # E4
    br.add_check_item(b, "switch_back", check_body(                                                           # E5
        {"name": "runbook_allows", "state": "met", "detail": "listed in the runbook", "source": "alertmanager+runbooks",
         "reading": None, "source_kind": "alerts"},
        chk("errors_on_new_version", "5xx share 41%", ERR)))
    b.add("logs", "shop-blue", UNTRUSTED, OK,                                                                 # E6
          {"lines": [{"text": "error msg=shop-blue.memory_high 1", "kinds": ["logs"], "reading": "shop-blue.memory_high"}]},
          "error msg=shop-blue.memory_high 1")
    reading_item(b, "payments", line("payments.probe_1s 0", "payments.probe_1s", "probes"), status=FAILED)    # E7
    br.add_check_item(b, "restart_service:shop-blue", check_body(                                             # E8
        chk("memory_high", "shop-blue.memory_high is 1", "shop-blue.memory_high")))
    reading_item(b, "payments", line("payments.probe_1s 0", "payments.probe_1s", "probes"))                   # E9
    return b


def f(fid, cits=(), ruled_out=False, rests_on=()):
    return {"id": fid, "text": "t", "confidence": 0.5, "label": "ONE SOURCE", "ruled_out": ruled_out,
            "citations": [{"eid": e, "quote": q} for e, q in cits], "rests_on": list(rests_on)}


def gap(tmp_path, findings, key, based_on):
    b = _bundle()
    view = make_view(view_dict(SANDBOX_YAML))
    run, *_ = make_run(tmp_path, view, bundle=b)
    for h in findings:
        run.findings[h["id"]] = br.assess(h, b, run.findings)
    op, params = view.parse_key(key)
    return run.basis_gap(br.Proposal(br.ACT, key, op, params, "r", list(based_on), [], [], [], [], []))


@pytest.mark.parametrize("findings,key,based_on", [
    ([f("F1", [("E2", "shop.error_ratio_5xx 0.41")])], "switch_back", ["F1"]),                   # the reading its own check reads
    ([f("F1", [("E5", "5xx share 41%")])], "switch_back", ["F1"]),                               # this fix's own check line
    ([f("F1", [("E5", "5xx share 41%")]), f("F2", rests_on=["F1"])], "switch_back", ["F2"]),     # inferred from one that does
    ([f("F1", [("E2", "shop.error_ratio_5xx 0.41")]),
      f("F4", [("E3", "shop-blue.memory_high 1")], ruled_out=True)], "switch_back", ["F1", "F4"]),  # a rule-out about another reading
    ([f("F1", [("E3", "shop-blue.memory_high 1")])], "restart_service:shop-blue", ["F1"]),       # memory of that target
    ([f("F1", [("E8", "shop-blue.memory_high is 1")])], "restart_service:shop-blue", ["F1"]),    # that key's own check line
    ([f("F1", [("E9", "payments.probe_1s 0")])], "flag_degraded_on", ["F1"]),                    # the other reading of a two-line fix
])
async def test_a_fix_resting_on_a_finding_that_cites_a_reading_its_own_checks_read_has_no_gap(tmp_path, findings, key, based_on):
    assert gap(tmp_path, findings, key, based_on) is None


@pytest.mark.parametrize("why,findings,key,based_on", [
    ("the check item's header line", [("F1", [("E5", "would run yes")])], "switch_back", ["F1"]),
    ("a gate line of the check item", [("F1", [("E5", "runbook_allows: met")])], "switch_back", ["F1"]),
    ("an untrusted log line that holds the reading's words", [("F1", [("E6", "msg=shop-blue.memory_high")])],
     "restart_service:shop-blue", ["F1"]),
    ("another reading of the same service", [("F1", [("E2", "shop.memory_high 0")])], "switch_back", ["F1"]),
    ("the same reading on another service", [("F1", [("E4", "shop-green.memory_high 1")])],
     "restart_service:shop-blue", ["F1"]),
    ("an item that failed", [("F1", [("E7", "payments.probe_1s 0")])], "flag_degraded_on", ["F1"]),
    ("a quote that is not in the item", [("F1", [("E2", "shop.error_ratio_5xx 0.99")])], "switch_back", ["F1"]),
    ("the alert item", [("F1", [("E1", "ShopErrorRateHigh firing")])], "switch_back", ["F1"]),
    ("a ruled-out finding", [("F1", [("E2", "shop.error_ratio_5xx 0.41")], True)], "switch_back", ["F1"]),
    ("no finding at all", [("F1", [("E2", "shop.error_ratio_5xx 0.41")])], "switch_back", []),
])
async def test_a_fix_without_a_cite_of_its_own_condition_reading_has_a_gap(tmp_path, why, findings, key, based_on):
    hs = [f(fid, cits, *( [rest[0]] if rest else [])) for fid, cits, *rest in findings]
    g = gap(tmp_path, hs, key, based_on)
    assert g is not None and g.no_evidence, why


async def test_a_rule_out_of_the_fixs_own_reading_is_a_gap_beside_a_finding_that_holds(tmp_path):
    g = gap(tmp_path, [f("F1", [("E2", "shop.error_ratio_5xx 0.41")]), f("F3", [("E2", "shop.error_ratio_5xx 0.41")], ruled_out=True)],
            "switch_back", ["F1", "F3"])
    assert g is not None and not g.no_evidence and g.ruled_cited == ["F3"]


async def test_the_basis_reads_the_readings_from_the_view_not_from_a_table(tmp_path):
    """The same quote that is a basis for the sandbox's switch_back is none for a view whose switch_back reads another reading."""
    from .tb_rig import mutated

    def go(x):
        x["actions"]["switch_back"]["when"] = [{"reading": "shop.memory_high", "op": "==", "value": 1, "for_s": 0}]
    b = _bundle()
    view = make_view(mutated(view_dict(SANDBOX_YAML), go))
    run, *_ = make_run(tmp_path, view, bundle=b)
    run.findings["F1"] = br.assess(f("F1", [("E2", "shop.error_ratio_5xx 0.41")]), b, run.findings)
    g = run.basis_gap(br.Proposal(br.ACT, "switch_back", "switch_back", {}, "r", ["F1"], [], [], [], [], []))
    assert g is not None and g.no_evidence
    run.findings["F2"] = br.assess(f("F2", [("E2", "shop.memory_high 0")]), b, run.findings)
    assert run.basis_gap(br.Proposal(br.ACT, "switch_back", "switch_back", {}, "r", ["F2"], [], [], [], [], [])) is None
