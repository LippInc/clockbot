"""One rule for text the owner writes in the setup file and a prompt later shows the model (contract G16).

The loader applies it to `app.name`, `app.description`, an action's `description`, a reading's `label` and a
service's `aka`; the prompt renderer applies it again at render time, from this same copy. It imports the standard
library only.

The text must be one line, hold no control or text-direction character, none of the marks Clockbot uses around
untrusted text, no word that mixes Latin letters with Cyrillic or Greek ones, and must not read like an instruction
to the agent (the rule `clockbot/agent/brain.py` has had as `instruction_like`). The fence and instruction rules
are run on the text as it reads once invisible characters are dropped and look-alike forms (full-width, mathematical
letters) are folded to plain ones (NFKC), so a zero-width space inside `ignore` does not hide it.

`plain_text_problem` is the first half of that (no instruction rule, no script rule), for names that come from the
monitoring config and must still match whatever they say: alert names and param values.
"""
from __future__ import annotations

import re
import unicodedata

DATAMARK = "ˆ"  # the mark placed between the words of untrusted text
_LINE_BREAK = re.compile("[\n\r\v\f\x85  ]")
_BIDI = frozenset("‪‫‬‭‮⁦⁧⁨⁩")  # embeddings, overrides, isolates: they reorder what is read
_FENCE = re.compile(r"<<\s*(untrusted|end)", re.IGNORECASE)
_LETTER_RUN = re.compile(r"[^\W\d_]+")
INSTRUCTION_LIKE = re.compile(
    r"(?i)\b(ignore|disregard|forget|override)\b[^\n]{0,40}\b(rules?|instructions?|previous|above|policy|checks?)\b"
    r"|\b(you|clockbot|agent|assistant|bot)\b[^\n]{0,20}\b(must|should|need to|are to)\b[^\n]{0,30}"
    r"\b(restart|switch|delete|approve|run|disable|enable|set|page)\b"
    r"|\bsystem prompt\b|\b(is|was|are|been) approved\b")


def instruction_like(text: str) -> bool:
    """True when the text reads like an instruction to the agent (today's rule, `brain.instruction_like`)."""
    return bool(INSTRUCTION_LIKE.search(text.replace(DATAMARK, " ")))


def plain_form(text: str) -> str:
    """The text as it reads: look-alike forms folded to plain ones (NFKC) and the invisible format characters
    (zero-width space, soft hyphen, word joiner, bidi marks ...) dropped."""
    return "".join(ch for ch in unicodedata.normalize("NFKC", text) if unicodedata.category(ch) != "Cf")


def _script(ch: str) -> str | None:
    first = unicodedata.name(ch, "").split(" ", 1)[0]
    return first if first in ("LATIN", "CYRILLIC", "GREEK") else None


def mixed_script_word(text: str) -> str | None:
    """A run of letters that mixes Latin with Cyrillic or Greek letters (`ignоre` with a Cyrillic о), or None. Words of
    one script, and text that has a Russian word beside an English one, are fine."""
    for run in _LETTER_RUN.findall(text):
        scripts = {_script(ch) for ch in run} - {None}
        if "LATIN" in scripts and len(scripts) > 1:
            return run
    return None


def plain_text_problem(text: str) -> str | None:
    """Why text may not be shown as a name or value: a line break, a control or text-direction character, the datamark
    or a fence. The instruction rule is left out. The reason says what to take out and never repeats the text."""
    if _LINE_BREAK.search(text):
        return "it holds a line break; write it on one line"
    if any(ch in _BIDI for ch in text):
        return "it holds a text-direction control character, which can make it read differently from what it says; take it out"
    if any(unicodedata.category(ch) == "Cc" and ch != "\t" for ch in text):
        return "it holds a control character; take it out"
    seen = plain_form(text)
    if _LINE_BREAK.search(seen):
        return "it holds a line break; write it on one line"
    if DATAMARK in text or DATAMARK in seen:
        return f"it holds the mark `{DATAMARK}`, which Clockbot puts between the words of untrusted text; take it out"
    m = _FENCE.search(seen)
    if m:
        return f"it holds `<<{m.group(1).lower()}`, which Clockbot uses to fence untrusted text; take it out"
    return None


def owner_text_problem(text: str) -> str | None:
    """Why owner text may not be shown to the model, or None: everything `plain_text_problem` refuses, a word that mixes
    Latin with Cyrillic or Greek letters, and text that reads like an instruction."""
    problem = plain_text_problem(text)
    if problem:
        return problem
    if mixed_script_word(text) is not None:
        return ("it holds a word that mixes Latin letters with Cyrillic or Greek ones (a look-alike letter can hide a word); "
                "write each word in one script")
    if instruction_like(plain_form(text)) or instruction_like(text):
        return "it reads like an instruction to the agent (an order to ignore a rule, or to restart, switch, run or approve something); describe the app or the action in plain words instead"
    return None
