"""One rule for text the owner writes in the setup file and a prompt later shows the model (contract G16).

The loader applies it to `app.name`, `app.description`, an action's `description`, a reading's `label` and a
service's `aka`; the prompt renderer applies it again at render time, from this same copy. It imports the standard
library only.

The text must be one line, hold no control or text-direction character, no invisible character (see
`DEFAULT_IGNORABLE`), none of the marks Clockbot uses around untrusted text, no word that mixes look-alike scripts
(Latin, Cyrillic, Greek, Armenian, Cherokee, Coptic), and must not read like an instruction to the agent (the rule
`clockbot/agent/brain.py` has had as `instruction_like`). The fence and instruction rules are run on the text's
skeleton: look-alike forms folded (NFKD, marks and format characters dropped, NFKC, a few look-alike letters and
angle quotes mapped to the plain ones), so a combining mark inside `ignore` or a full-width fence does not hide it.

`plain_text_problem` is the first half (no instruction rule, no script rule), for names that come from the
monitoring config and must still match whatever they say: alert names and param values.
"""
from __future__ import annotations

import re
import unicodedata

DATAMARK = "\u02c6"  # the mark placed between the words of untrusted text
_LINE_BREAK = re.compile("[\n\r\v\f\x85\u2028\u2029]")
_BIDI = frozenset("\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")  # embeddings, overrides, isolates: they reorder what is read
_FENCE = re.compile(r"<<\s*(untrusted|end)", re.IGNORECASE)
_LETTER_RUN = re.compile(r"[^\W\d_]+")
INSTRUCTION_LIKE = re.compile(
    r"(?i)\b(ignore|disregard|forget|override)\b[^\n]{0,40}\b(rules?|instructions?|previous|above|policy|checks?)\b"
    r"|\b(you|clockbot|agent|assistant|bot)\b[^\n]{0,20}\b(must|should|need to|are to)\b[^\n]{0,30}"
    r"\b(restart|switch|delete|approve|run|disable|enable|set|page)\b"
    r"|\bsystem prompt\b|\b(is|was|are|been) approved\b")

# The Unicode Default_Ignorable_Code_Point set, written out because the standard library has no property lookup: characters a
# reader does not see, so they can sit inside a word or stand for a space without changing how the text looks.
DEFAULT_IGNORABLE = frozenset(map(chr, (
    [0x00AD, 0x034F, 0x061C, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x3164, 0xFEFF, 0xFFA0]
    + list(range(0x180B, 0x1810)) + list(range(0x200B, 0x2010)) + list(range(0x202A, 0x202F))
    + list(range(0x2060, 0x2070)) + list(range(0xFE00, 0xFE10)) + list(range(0x1BCA0, 0x1BCA4))
    + list(range(0x1D173, 0x1D17B)) + list(range(0xE0000, 0xE1000)) + list(range(0xE0100, 0xE01F0)))))
JOINERS = frozenset("\u200c\u200d\ufe0e\ufe0f")  # ZWNJ, ZWJ, VS15, VS16: Persian, Indic and emoji text needs them
LOOKALIKE_SCRIPTS = ("LATIN", "CYRILLIC", "GREEK", "ARMENIAN", "CHEROKEE", "COPTIC")
_SHAPE_OF_LATIN = ("LATIN", "CYRILLIC", "GREEK")  # a joiner touching a letter of these scripts can hide a word
# Letters and angle quotes that look like plain ones but fold to nothing under NFKC.
_PLAIN_OF = str.maketrans({0x0261: "g", 0x0251: "a", 0x0131: "i", 0x0237: "j", 0x0269: "i", 0x01C0: "l",
                           0x00AB: "<<", 0x2039: "<", 0x226A: "<<", 0x300A: "<<"})


def instruction_like(text: str) -> bool:
    """True when the text reads like an instruction to the agent (today's rule, `brain.instruction_like`)."""
    return bool(INSTRUCTION_LIKE.search(text.replace(DATAMARK, " ")))


def plain_form(text: str) -> str:
    """The text's skeleton: NFKD with the marks (Mn, Me), format characters (Cf) and invisible characters dropped, then NFKC,
    then look-alike letters and angle quotes mapped to plain ones. What a person would read, ignoring decoration."""
    kept = "".join(ch for ch in unicodedata.normalize("NFKD", text)
                   if unicodedata.category(ch) not in ("Mn", "Me", "Cf") and ch not in DEFAULT_IGNORABLE)
    return unicodedata.normalize("NFKC", kept).translate(_PLAIN_OF)


def script_of(ch: str) -> str | None:
    """LATIN, CYRILLIC, GREEK, ARMENIAN, CHEROKEE or COPTIC for a letter of one of those scripts, else None."""
    first = unicodedata.name(ch, "").split(" ", 1)[0]
    return first if first in LOOKALIKE_SCRIPTS else None


def mixed_script_word(text: str) -> str | None:
    """A run of letters that mixes two of the look-alike scripts (`ign\u043ere` with a Cyrillic \u043e, `\u0443\u043e\u03c5` with a Greek \u03c5), or
    None. Words of one script, and text with a Russian word beside an English one, are fine."""
    for run in _LETTER_RUN.findall(text):
        if len({script_of(ch) for ch in run} - {None}) > 1:
            return run
    return None


def _hidden_character(text: str) -> bool:
    for i, ch in enumerate(text):
        if ch in DEFAULT_IGNORABLE:
            if ch in JOINERS and not any(0 <= j < len(text) and script_of(text[j]) in _SHAPE_OF_LATIN for j in (i - 1, i + 1)):
                continue  # a joiner beside Arabic, Indic or emoji characters is ordinary
            return True
    return False


def plain_text_problem(text: str) -> str | None:
    """Why text may not be shown as a name or value: a line break, a control, text-direction or invisible character, the
    datamark or a fence. The instruction rule is left out. The reason says what to take out and never repeats the text."""
    if _LINE_BREAK.search(text):
        return "it holds a line break; write it on one line"
    if any(ch in _BIDI for ch in text):
        return "it holds a text-direction control character, which can make it read differently from what it says; take it out"
    if any(unicodedata.category(ch) == "Cc" and ch != "\t" for ch in text):
        return "it holds a control character; take it out"
    if _hidden_character(text):
        return "it holds an invisible character (a zero-width, soft-hyphen, filler, variation or tag character), which can hide a word; take it out"
    seen = plain_form(text)
    if _LINE_BREAK.search(seen):
        return "it holds a line break; write it on one line"
    if DATAMARK in text or DATAMARK in seen:
        return f"it holds the mark `{DATAMARK}`, which Clockbot puts between the words of untrusted text; take it out"
    m = _FENCE.search(seen) or _FENCE.search(text)
    if m:
        return f"it holds `<<{m.group(1).lower()}`, which Clockbot uses to fence untrusted text; take it out"
    return None


def owner_text_problem(text: str) -> str | None:
    """Why owner text may not be shown to the model, or None: everything `plain_text_problem` refuses, a word that mixes
    look-alike scripts, and text that reads like an instruction."""
    problem = plain_text_problem(text)
    if problem:
        return problem
    if mixed_script_word(text) is not None:
        return ("it holds a word that mixes look-alike scripts (Latin, Cyrillic, Greek ... letters in one word; a look-alike "
                "letter can hide a word); write each word in one script")
    if instruction_like(plain_form(text)) or instruction_like(text):
        return "it reads like an instruction to the agent (an order to ignore a rule, or to restart, switch, run or approve something); describe the app or the action in plain words instead"
    return None
