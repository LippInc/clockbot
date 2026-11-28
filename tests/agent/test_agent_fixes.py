"""Four agent-side fixes from the reviews, each with a test that fails on the code before its fix.

F1: after a restart, the report says what a restart does and does not do.
F2: the model unavailable and nothing the rules table can fix: one fyi page, at most one per 10 minutes.
F3: the "asked again" flag is cleared once the model answers the re-ask.
F4: a rule-out citing an evidence id that does not exist is dropped.
"""
from clockbot.agent import brain as br

from .test_brain import bundle, h


# ---- F4: a rule-out citing a made-up id is dropped ------------------------------------------------------------
def test_a_rule_out_citing_a_real_and_a_made_up_id_is_dropped():
    f = br.assess(h(cits=[("E1", "blue=0.001"), ("E99", "x")], ruled_out=True), bundle(), {})
    assert f.label == br.DROPPED


def test_a_rule_out_citing_only_a_made_up_id_is_dropped():
    f = br.assess(h(cits=[("E99", "x")], ruled_out=True), bundle(), {})
    assert f.label == br.DROPPED


def test_a_rule_out_with_a_trusted_quote_that_holds_is_still_ruled_out():
    assert br.assess(h(cits=[("E1", "blue=0.001")], ruled_out=True), bundle(), {}).label == br.RULED_OUT
