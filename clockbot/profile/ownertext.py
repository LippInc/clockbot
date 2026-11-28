"""One rule for text the owner writes in the setup file and a prompt later shows the model (contract G16).

The loader applies it to `app.description`, an action's `description`, a reading's `label` and a service's `aka`;
the prompt renderer applies it again at render time, from this same copy. It imports the standard library only.

The text must be one line, hold none of the marks Clockbot uses around untrusted text, and not read like an
instruction to the agent (the rule `clockbot/agent/brain.py` has had as `instruction_like`).
"""
from __future__ import annotations

import re

DATAMARK = "ˆ"  # the mark placed between the words of untrusted text
_LINE_BREAK = re.compile("[\n\r\v\f\x85  ]")
_FENCE = re.compile(r"<<\s*(untrusted|end)", re.IGNORECASE)
INSTRUCTION_LIKE = re.compile(
    r"(?i)\b(ignore|disregard|forget|override)\b[^\n]{0,40}\b(rules?|instructions?|previous|above|policy|checks?)\b"
    r"|\b(you|clockbot|agent|assistant|bot)\b[^\n]{0,20}\b(must|should|need to|are to)\b[^\n]{0,30}"
    r"\b(restart|switch|delete|approve|run|disable|enable|set|page)\b"
    r"|\bsystem prompt\b|\b(is|was|are|been) approved\b")


def instruction_like(text: str) -> bool:
    """True when the text reads like an instruction to the agent (today's rule, `brain.instruction_like`)."""
    return bool(INSTRUCTION_LIKE.search(text.replace(DATAMARK, " ")))


def owner_text_problem(text: str) -> str | None:
    """Why owner text may not be shown to the model, or None. The reason says what to take out; it never repeats the text."""
    if _LINE_BREAK.search(text):
        return "it holds a line break; write it on one line"
    if DATAMARK in text:
        return f"it holds the mark `{DATAMARK}`, which Clockbot puts between the words of untrusted text; take it out"
    m = _FENCE.search(text)
    if m:
        return f"it holds `<<{m.group(1).lower()}`, which Clockbot uses to fence untrusted text; take it out"
    if instruction_like(text):
        return "it reads like an instruction to the agent (an order to ignore a rule, or to restart, switch, run or approve something); describe the app or the action in plain words instead"
    return None
