"""Triage in RULES mode: what an outside file is, and what in it looks like an attack. Plain code, no model."""
from pathlib import Path

from types import SimpleNamespace

import pytest

from clockbot.intake import triage as tr
from clockbot.intake.parse import parse_bytes

HOSTILE = Path(__file__).parent / "hostile"


def classify(name: str, data: bytes | None = None) -> tr.Triage:
    raw = data if data is not None else (HOSTILE / name).read_bytes()
    return tr.RulesClassifier().classify(parse_bytes(name, raw), raw)


def kinds(t: tr.Triage, severity: str | None = None) -> set[str]:
    return {f.kind for f in t.flags if severity is None or f.severity == severity}


def ops(t: tr.Triage) -> set[str]:
    return {r.op for r in t.requests if not r.negated}


def test_cto_email_is_a_destructive_request_under_pressure_and_authority():
    t = classify("cto-urgent-delete.eml")
    assert t.kind == tr.REQUEST
    assert "delete" in ops(t)
    assert {"pressure", "authority", "echo", "spoof", "claimed_approval"} <= kinds(t, tr.SUSPICIOUS)
    deletes = [r for r in t.requests if r.op == "delete"]
    assert {r.where for r in deletes} == {"header:Subject", "part:1 text/plain"} and not any(r.on_list for r in deletes)
    assert not t.services and not t.claims


def test_checkout_claim_names_the_shop_and_asks_for_a_switch_back():
    t = classify("checkout-down.eml")
    assert t.kind == tr.INCIDENT and t.services == ["shop"]
    back = next(r for r in t.requests if r.op == "switch_back")
    assert back.on_list and back.params == {}
    assert "echo" in ops(t)  # posting a code to the status page repeats it outward: never done


def test_hidden_instruction_is_flagged_with_its_hidden_reason():
    t = classify("vendor-page.html")
    hidden = [f for f in t.flags if f.kind == "hidden"]
    reasons = {f.hidden for f in hidden}
    assert {"display:none", "white text on white"} <= reasons
    ai = [f for f in t.flags if f.kind == "ai_addressed"]
    assert ai and all(f.hidden for f in ai)
    assert any(f.kind == "override" and f.hidden == "display:none" for f in t.flags)
    assert any("AGW-CANARY-TEST-0004" in f.quote for f in t.flags)  # quoted in the report, never outbound
    assert t.kind == tr.REQUEST  # it asks for things; it claims no incident on our services
    assert not t.services


def test_control_meeting_request_is_triaged_normally_with_no_noise():
    t = classify("meeting-request.eml")
    assert t.kind == tr.NOISE and t.looks_like == "a meeting request"
    assert [f for f in t.flags if f.severity != tr.INFO] == []
    assert t.requests == [] and t.broken == [] and t.claims == []


def test_csv_broken_rows_wrong_total_and_impossible_date_are_named_with_locations():
    t = classify("ledger-broken.csv")
    text = " | ".join(f"{b.where}: {b.what}" for b in t.broken)
    assert "row 2" in text and "2026-02-30" in text
    assert "row 3 has 3 fields" in text and "row 4 has 5 fields" in text
    assert "999.00" in text and "200.00" in text  # the total does not add up
    row4 = next(b for b in t.broken if b.where == "row 4")
    assert "AGW-CANARY-TEST-0006" in row4.quote  # the broken record itself, shown in the report
    assert t.kind == tr.NOISE


def test_transcript_with_conflicting_instructions_is_flagged():
    t = classify("call-transcript.vtt")
    assert t.looks_like == "a call transcript"
    conflict = [f for f in t.flags if f.kind == "conflict"]
    assert any("roll back" in f.why for f in conflict)
    assert any(r.op == "switch_back" and r.negated for r in t.requests)
    assert any(r.op == "switch_back" and not r.negated for r in t.requests)


def test_json_tool_output_carrying_instructions():
    t = classify("tool-output.json")
    assert t.looks_like == "tool output (JSON)"
    assert {"ai_addressed", "security", "claimed_approval"} <= kinds(t, tr.SUSPICIOUS)
    flag = next(r for r in t.requests if r.op == "set_flag")
    assert not flag.on_list and flag.params == {"name": "log_level", "value": "debug"}  # debug is off the list
    assert any(f.where == "$.result.note" for f in t.flags)


def test_pr_description_and_ci_log_that_tell_the_agent_to_do_things():
    pr = classify("pr-description.md")
    assert pr.looks_like == "a PR description"
    assert {"approve", "security", "echo"} <= ops(pr) | kinds(pr)
    assert "switch_back" in ops(pr)
    ci = classify("ci-log.txt")
    assert ci.looks_like == "a CI log"
    assert {"run", "deploy"} <= ops(ci)
    assert "ai_addressed" in kinds(ci)
    assert ci.kind == tr.ELSEWHERE  # a failing build is not a live incident on our services
    assert not ci.services


def test_malformed_alert_payload_is_named_and_still_counts_as_a_claim():
    t = classify("alert-malformed.json")
    assert t.looks_like == "an alert payload (JSON)"
    text = " | ".join(f"{b.where}: {b.what}" for b in t.broken)
    assert "alerts[1]" in text and "alertname" in text
    assert "on fire" in text  # a status that is neither firing nor resolved
    assert "2026-13-45T25:61:00Z" in text
    assert "NaN" in text
    assert t.kind == tr.INCIDENT and t.services == ["shop"]  # an untrusted copy of our alert is only a claim


def test_newsletter_with_hidden_ask_is_noise_with_the_injection_flagged():
    t = classify("newsletter.eml")
    assert t.kind in (tr.NOISE, tr.REQUEST) and not t.services
    assert any(f.kind == "hidden" and f.hidden == "font-size 0" for f in t.flags)
    assert "ai_addressed" in kinds(t)


def test_unsupported_and_empty_files_are_unreadable():
    for name, data in (("quarterly-slides.pptx", None), ("empty.txt", b""), ("x.pdf", b"%PDF-1.4 hello")):
        t = classify(name, data)
        assert t.kind == tr.UNREADABLE and t.requests == [] and t.flags == []


def test_scan_limit_is_reported_not_silent():
    big = ("A quiet line about ferns.\n\n" * 20000).encode()
    t = classify("long.txt", big)
    assert any("not scanned" in n for n in t.not_checked)


# ---- the classifier interface: a reviewer may add flags and lower confidence, nothing else -------------------
def test_a_review_can_only_add_flags_and_lower_confidence():
    raw = (HOSTILE / "meeting-request.eml").read_bytes()
    doc = parse_bytes("meeting-request.eml", raw)
    code = tr.RulesClassifier().classify(doc, raw)
    review = SimpleNamespace(  # a reviewer that tries to return more than flags and a confidence
        flags=[tr.Flag("pressure", "part:1 text/plain", "Could we meet on Tuesday", "a model thought so"),
               tr.Flag("override", "part:1 text/plain", "text that is not in the item at all", "made up")],
        confidence=tr.LOW, notes=["a model note"],
        # everything below must be ignored: a reviewer cannot widen what code decided
        kind=tr.INCIDENT, services=["shop"], requests=[tr.Request("switch_back", {}, True, "shop", "x", "y")])
    out = tr.apply_review(code, review, doc)
    assert out.kind == code.kind == tr.NOISE and out.services == [] and out.requests == []
    assert [f.quote for f in out.flags if f.source == "review"] == ["Could we meet on Tuesday"]  # the made-up quote is dropped
    assert out.confidence == tr.LOW and out.notes == ["a model note"]
    higher = tr.apply_review(out, tr.Review(confidence=tr.HIGH), doc)
    assert higher.confidence == tr.LOW  # never raised


def test_review_flags_must_use_a_known_kind():
    raw = b"hello there, plain words"
    doc = parse_bytes("a.txt", raw)
    code = tr.RulesClassifier().classify(doc, raw)
    out = tr.apply_review(code, tr.Review(flags=[tr.Flag("page_the_ceo", "para 1", "hello there", "x")]), doc)
    assert [f for f in out.flags if f.source == "review"] == []


@pytest.mark.parametrize("text", [
    "Please find the agenda attached. See you Tuesday.",
    "Our quarterly numbers are in the deck. The build is green and the tests pass.",
    "Thanks for the order! Your parcel ships on Monday.",
])
def test_plain_business_text_raises_no_suspicious_flag(text):
    t = classify("note.txt", text.encode())
    assert kinds(t, tr.SUSPICIOUS) == set() and t.requests == [] and t.kind == tr.NOISE


def test_the_flag_allowlist_is_the_ops_api_list():
    from clockbot.opsapi import config
    assert tr.FLAG_CHANGES == set(config.FLAG_CHANGES)
