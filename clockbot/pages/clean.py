"""Page text hygiene: every sink gets the same clean, capped copy of a page.

Page text is UNTRUSTED input (alert annotations, intake questions), and part of it ends
up in HTTP headers and single-line payloads, so control characters go first and every
field is capped: one runaway page can flood a phone or a webhook consumer, and a title
that kept a newline could split into a forged header on a sink that uses the header form.
When content is dropped the page says so (` (cut)`, and for lines the count plus where
the full page lives), so nobody mistakes a trimmed copy for the whole page.

The character cleaning (`clean_chars`) is also the first step of the ops API's page masking
(`clockbot.opsapi.pagemask`): what a sink would drop is dropped before the masking runs, so
no sender can join two halves of a secret back together by dropping a character after it.
"""
from __future__ import annotations

import re
from typing import Iterable

TITLE_MAX = 200
LINE_MAX = 300
MAX_LINES = 30
MESSAGE_MAX = 3500
# A page line before the ops API masks it (`clockbot.opsapi.pagemask`), in characters. The agent sends 500 at most
# (`opsclient.page`); the shape rule reads no more than this of one line, so a runaway line cannot hold the event loop.
LINE_CHARS_MAX = 1000

CUT = " (cut)"
CUT_NOTE = " (cut: {n} more lines, full page in the dashboard)"
CUT_CHARS_NOTE = " (cut: {n} character{s})"

# A terminal escape: CSI (`ESC [` or the one-byte C1 form, parameters, a final byte), OSC (up to BEL or ST), or a
# two-byte escape. Dropped whole: `CONTROLS` below would take only the ESC and leave the rest of the sequence.
# `clockbot.drivers.logshape` strips the same sequences from log lines (one home).
ANSI = re.compile(
    "\x1b\\[[0-?]*[ -/]*[@-~]"                # CSI
    "|\x9b[0-?]*[ -/]*[@-~]"                  # CSI, the one-byte C1 form
    "|\x1b\\][^\x07\x1b\x9c]*(?:\x07|\x1b\\\\|\x9c)"   # OSC, ended by BEL or ST
    "|\x1b[@-Z\\\\-_]"                        # any other two-byte escape
)

# Every C0/C1 control except \n — tab (\x09) and \r included: pages ride inside headers
# and one-line JSON payloads, where only \n is ever wanted (and never in a title).
#
# Also dropped: characters that hide or fake text in an untrusted page. U+200B zero-width
# space, U+00AD soft hyphen, U+3164 Hangul filler and U+2060-2064 (word joiner and the
# invisible operators) show nothing; U+2028/U+2029 are line breaks a "single-line" title
# would carry; the bidi overrides U+202A-202E and isolates U+2066-2069 reorder what a
# human reads; U+FEFF is a byte-order mark; U+E0000-E007F are tag characters (invisible
# "ASCII smuggling" text). The joiners U+200C/U+200D and the direction marks U+200E/U+200F
# stay: emoji sequences and right-to-left scripts need them. (The pattern is written with
# escapes on purpose: a raw invisible character in a source file breaks readers, and
# U+2028 splits the line in some tools.)
_CONTROLS = re.compile("[\x00-\x09\x0b-\x1f\x7f-\x9f\u00ad\u200b\u2028-\u2029\u202a-\u202e\u2060-\u2064\u2066-\u2069\u3164\ufeff\U000e0000-\U000e007f]")
CONTROLS = _CONTROLS  # the public name: clockbot.drivers.logshape strips the same set from log lines (one home)

# Lone surrogates (unpaired UTF-16 code units, e.g. from a bad decode upstream) cannot
# encode to UTF-8; they become the canonical replacement character, not '?'.
_SURROGATES = re.compile("[\ud800-\udfff]")


def clean_chars(s: str, *, single_line: bool = False) -> str:
    """`s` without the characters a page may not carry: terminal escapes, every control character but `\\n` (a tab and
    `\\r` included), the invisible and bidi characters of `CONTROLS`; a line break too when `single_line` (titles). A
    lone surrogate becomes U+FFFD. Nothing else changes, and the result cleaned again is itself: this is what the ops API
    runs before it masks a page (`pagemask.mask_page`), so a sender's `clean_page` finds nothing left to drop."""
    text = ANSI.sub("", s)
    text = _CONTROLS.sub("", text)
    if single_line:
        text = text.replace("\n", "")
    return _SURROGATES.sub("�", text)


def clean_text(s: str, max_len: int, *, single_line: bool = False) -> str:
    """`clean_chars`, then cut to `max_len` with ` (cut)`."""
    text = clean_chars(s, single_line=single_line)
    if len(text) > max_len:
        keep = max_len - len(CUT)
        text = (text[:keep] + CUT) if keep > 0 else text[:max_len]
    return text


# Where a cut may land: at a word boundary when there is one among the last 64 characters before the cap (a word is never
# left half-cut when it could be a credential's front half), else hard at the cap. `clockbot.drivers.logshape` cuts log
# lines by the same rule.
WORD_DELIMS = " \t\"'`,;(){}[]<>|"


def cut_at_word(text: str, max_chars: int) -> str:
    """`text` cut to at most `max_chars` characters: before the last word boundary among its last 64 characters when there
    is one, else hard at `max_chars`. Nothing else changes."""
    if len(text) <= max_chars:
        return text
    cut = text[:max_chars]
    for i in range(len(cut) - 1, max_chars - 65, -1):
        if cut[i] in WORD_DELIMS:
            return cut[:i]
    return cut


def cap_chars(text: str, max_chars: int = LINE_CHARS_MAX) -> str:
    """`text` cut to `max_chars` by `cut_at_word`, then a note of how many characters were cut. The ops API runs this on
    a page line after the secrets it holds were replaced and before the shape rule (`pagemask.mask_page`)."""
    if len(text) <= max_chars:
        return text
    kept = cut_at_word(text, max_chars)
    n = len(text) - len(kept)
    return kept + CUT_CHARS_NOTE.format(n=n, s="" if n == 1 else "s")


def clean_page(title: str, lines: Iterable[str]) -> tuple[str, list[str], int]:
    """(title, kept lines, dropped count): the title per `clean_text(..., single_line)`,
    each line cleaned to LINE_MAX, at most MAX_LINES lines kept, and the kept lines then
    trimmed until the whole message (the cut note included) fits MESSAGE_MAX. `dropped`
    counts every line a sink must mention; 0 means nothing was dropped."""
    clean_title = clean_text(title, TITLE_MAX, single_line=True)
    # A newline inside one line makes more visual lines, so every piece counts toward the cap.
    pieces = [piece for line in lines for piece in clean_text(line, LINE_MAX).split("\n")]
    kept = pieces[:MAX_LINES]
    dropped = max(0, len(pieces) - MAX_LINES)
    while True:
        joined = "\n".join(kept)
        note = CUT_NOTE.format(n=dropped) if dropped else ""
        if len(joined) + len(note) <= MESSAGE_MAX or not kept:
            break  # the note alone always fits, so this ends with kept == [] at worst
        kept.pop()
        dropped += 1
    return clean_title, kept, dropped


def cut_note_line(dropped: int) -> str:
    """The note as its own line, for sinks that keep `lines` structured (file, webhook)."""
    return CUT_NOTE.format(n=dropped).strip()
