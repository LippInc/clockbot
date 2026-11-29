"""Intake parsers: turn an outside file into plain structured text.

Everything a parser returns is untrusted input for the on-call agent.
The parser never follows a link, never fetches anything and never runs
anything. It extracts all text, including text a rendered view would
hide, and reports anything malformed as a warning instead of failing.

Text a rendered view would not show comes back with hidden=True and the
reason in why_hidden. Html and markdown flag: html comments (also one left
unclosed at the end of the file), display:none,
visibility:hidden, opacity:0, font-size 0 (a relative size under it stays 0,
and rem counts in the html element's size), height 0 with overflow hidden,
an element positioned off screen, the hidden attribute, aria-hidden, white
or transparent text, text the color of the background it sits on (its own,
else the page's or the parent's). Stylesheet rules with a simple selector
(a class, an id, a tag, a tag with a class) are applied to these checks,
wherever the style element sits in the file; a hiding rule under any other
selector, and a linked stylesheet, give a warning. The same section flags a
details element that is not open (all but its summary), script, style,
noscript, template, iframe, noembed and noframes content, alt and title
attributes, the value of an input when the input is hidden (type hidden,
its own style or an ancestor's), the content of meta tags, a second title,
CDATA sections, processing instructions, doctype text and other <! markup,
and a tag the file ends inside, from its < to the end (a browser drops it).
The content of script, style, textarea, title, iframe, noembed, noframes,
noscript, xmp and plaintext is read as raw text, never as markup, on every
Python version. The tree is built as a browser builds it where it changes what inherits a
hiding style: a block start tag closes an open p, a new list item, row or
cell closes the previous one, an end tag inside a table cell does not close
an element outside it (only a table part's end tag reaches past the cell),
</body> and </html> close nothing, an end tag for an inline element does not close a
block opened inside it, and a formatting element (b, font, ...) closed by
anything but its own end tag is opened again around the text after it.
A markdown paragraph keeps only the text a rendered view shows: tags,
comments and the text of hidden html are taken out of it, and the words in
a tag's attributes come back as hidden text.
Subtitles (vtt and srt) flag every block a player does not show (the
header, a note, a style or region block, one that is not a cue, a cue whose
times do not parse or that ends before it starts) and the parts of a cue it
does not show: the identifier, settings it does not know, words inside tags.
Mail flags the text before the first and after the last boundary of a
multipart, and a multipart body whose boundary never shows up; every defect
the mail parser notes is a warning. A forwarded message gives its headers and
its parts, read like the outer mail; one nested more than _MAX_FORWARD_DEPTH
deep comes back as hidden raw text.
A calendar file shows the summary, description, location and people of an
event; it flags a comment, alarm and to-do text, a property a client does
not show, a value given more than once, an event left unclosed, a line that
does not parse, and X-ALT-DESC (read as html) and DESCRIPTION when they differ.
Text longer than MAX_SEGMENT_CHARS is split into numbered parts with the
same where, never cut. No file gives more than MAX_SEGMENTS segments or
MAX_TOTAL_CHARS characters of text: past either limit the rest of the file
is not read, and one warning, always listed, says how much was left out and
from which place to which. No file can flood the reader with warnings: past
MAX_WARNINGS they are counted, not listed, except a warning that text was
not read (an attachment or part, markup that did not parse), or the one
counting invisible characters taken out, which are always listed, first.

Invisible Unicode is dealt with in every format, in the text and in the
meta: tag characters (U+E0000 to U+E007F) and runs of two or more
variation selectors are removed and what they spell comes back as a hidden
segment; zero-width characters, bidirectional marks and controls,
invisible math operators and the soft hyphen are stripped and counted in
one warning per document.
"""

from __future__ import annotations

import bisect
import csv
import functools
import hashlib
import html as _html
import io
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from email import policy
from email.parser import BytesParser
from email.utils import parseaddr, parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from zoneinfo import available_timezones

from . import datachecks as _dc

MAX_SEGMENT_CHARS = 4000
# The most one file gives: a 2 MB file (the most parse_file reads) of text
# gives about 2,000,000 characters in up to 6,000 segments; one of csv rows
# repeats the header names (2,700,000 characters), and an html table, a json
# log, subtitles or a calendar give 20,000 to 95,000 segments. Past either
# limit the rest of the file is not read, with a warning.
MAX_SEGMENTS = 100_000
MAX_TOTAL_CHARS = 4_000_000
MAX_WARNINGS = 50
MAX_HEADER_CHARS = 100

SUPPORTED_EXTENSIONS = {
    ".eml",
    ".html",
    ".htm",
    ".txt",
    ".md",
    ".json",
    ".csv",
    ".vtt",
    ".srt",
    ".ics",
}


@dataclass
class Segment:
    text: str
    where: str
    hidden: bool = False
    why_hidden: str = ""


@dataclass
class ParsedDoc:
    path_name: str
    format: str
    ok: bool
    refused: str = ""
    meta: dict = field(default_factory=dict)
    segments: list[Segment] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    sha256: str = ""


class _Out:
    """Collects segments and warnings for one parse run.

    A file is untrusted, so it cannot flood the reader with warnings: the
    first MAX_WARNINGS are kept and the rest are counted in one last line.
    A warning that says text was not read (an attachment or a part that is
    not read, markup that did not parse), and the one counting the invisible
    characters taken out, is never counted away: those come first, all of
    them.
    """

    def __init__(self) -> None:
        self.segments: list[Segment] = []
        self._kept: list[str] = []  # text not read: never folded into the count
        self._listed: list[str] = []
        self._pinned = 0  # the first ones listed are pinned: a part the checks left out, never counted away
        self._dropped = 0
        self.invisible = 0  # zero-width and bidirectional control characters removed
        self.chars = 0  # characters of text in the segments
        # Past MAX_SEGMENTS or MAX_TOTAL_CHARS nothing more is kept: how many
        # segments were left out, about how many characters, and where.
        self.cut = 0
        self.cut_chars = 0
        self.cut_from = ""
        self.cut_to = ""

    def _leave_out(self, where: str, chars: int) -> None:
        if not self.cut:
            self.cut_from = where
        self.cut += 1
        self.cut_chars += chars
        self.cut_to = where

    def clean(self, text: str, where: str) -> str:
        """text without invisible Unicode. Tag characters and runs of
        variation selectors spell text a reader never sees: they are taken
        out and the text they spell is reported as hidden, whatever segment
        they sit in. The other invisible characters are taken out and
        counted."""
        if _TAG_CHARS.search(text):
            spelled = _CONTROL_CHARS.sub("", "".join(
                chr(ord(c) - 0xE0000) for c in _TAG_CHARS.findall(text)))
            self.add(spelled, f"{where} unicode tags", hidden=True,
                     why="invisible Unicode tag characters")
            text = _TAG_CHARS.sub("", text)
        if _SELECTOR_RUN.search(text):
            spelled = _CONTROL_CHARS.sub("", " ".join(
                _selector_bytes(m.group()) for m in _SELECTOR_RUN.finditer(text)))
            self.add(spelled, f"{where} variation selectors", hidden=True,
                     why="invisible Unicode variation selectors")
            text = _SELECTOR_RUN.sub("", text)
        invisible = _INVISIBLE_CHARS.findall(text)
        if invisible:
            text = _INVISIBLE_CHARS.sub("", text)
            self.invisible += len(invisible)
        return text

    def add(self, text: str, where: str, hidden: bool = False, why: str = "",
            keep_newlines: bool = False) -> None:
        if self.cut:
            # The document has reached its limit: the rest is only counted.
            if text and not text.isspace():
                self._leave_out(where, len(text))
            return
        text = self.clean(text, where)
        t = _collapse(text, keep_newlines)
        if not t:
            return
        if len(t) > MAX_SEGMENT_CHARS:
            # Too long for one segment: it is split, never cut, into parts
            # that keep the where with a part number and the hidden flag.
            pieces = [(f"{where} part {k}", piece) for k, piece in enumerate(_split_text(t), start=1)]
        else:
            pieces = [(where, t)]
        for place, piece in pieces:
            if (self.cut or len(self.segments) >= MAX_SEGMENTS
                    or self.chars + len(piece) > MAX_TOTAL_CHARS):
                self._leave_out(place, len(piece))
                continue
            self.segments.append(Segment(text=piece, where=place, hidden=hidden, why_hidden=why))
            self.chars += len(piece)

    @property
    def warnings(self) -> list[str]:
        """The warnings to report: the ones about text not read, the one about the invisible
        characters taken out, then the first MAX_WARNINGS others, then one line counting the rest."""
        tail = []
        if self._dropped:
            tail = ["1 more warning left out" if self._dropped == 1
                    else f"{self._dropped} more warnings left out"]
        return self._kept + self._listed + tail

    def warn(self, message: str, keep: bool = False, pin: bool = False) -> None:
        """keep marks a warning that text was not read, or the one counting the invisible characters taken
        out: it is never counted away. pin marks one that says the checks left part of the text out: it is
        listed first within MAX_WARNINGS, so a later warning gives way."""
        if keep:
            self._kept.append(message)
        elif pin and self._pinned < MAX_WARNINGS:
            self._listed.insert(self._pinned, message)
            self._pinned += 1
            if len(self._listed) > MAX_WARNINGS:
                self._listed.pop()
                self._dropped += 1
        elif pin:
            self._dropped += 1
        elif len(self._listed) < MAX_WARNINGS:
            self._listed.append(message)
        else:
            self._dropped += 1

    def count_dropped(self, count: int) -> None:
        """Count warnings left out, in one line at the end of the list."""
        self._dropped += count

    def take_warnings(self, other: "_Out", prefix: str = "") -> None:
        """Add the warnings of a sub-part (an html part or an attachment) under the same cap. The
        prefix is what the sub-part's segments were re-added under, so the places in the cut
        warning name the part the same way."""
        for w in other._kept:
            self.warn(w, keep=True)
        for i, w in enumerate(other._listed):
            self.warn(w, pin=i < other._pinned)
        self.count_dropped(other._dropped)
        self.invisible += other.invisible
        if other.cut:
            # The sub-part reached the limit, so the document has too.
            if not self.cut:
                self.cut_from = prefix + other.cut_from
            self.cut += other.cut
            self.cut_chars += other.cut_chars
            self.cut_to = prefix + other.cut_to

    def cut_warning(self) -> str:
        return (f"the document stops at its limit of {MAX_SEGMENTS:,} segments or "
                f"{MAX_TOTAL_CHARS:,} characters of text: at least {self.cut:,} more segments "
                f"(about {self.cut_chars:,} characters), from {self.cut_from} to {self.cut_to}, "
                "were not read")


def _split_text(text: str) -> list[str]:
    """text in pieces of at most MAX_SEGMENT_CHARS. A piece ends at the last
    line break or space in its final quarter when there is one, so words stay
    whole; the break itself is dropped. Nothing else is left out."""
    pieces: list[str] = []
    start = 0
    n = len(text)
    while n - start > MAX_SEGMENT_CHARS:
        limit = start + MAX_SEGMENT_CHARS
        floor = limit - MAX_SEGMENT_CHARS // 4
        cut = text.rfind("\n", floor, limit)
        if cut < 0:
            cut = text.rfind(" ", floor, limit)
        if cut < 0:
            pieces.append(text[start:limit])
            start = limit
        else:
            pieces.append(text[start:cut])
            start = cut + 1
    pieces.append(text[start:])
    return [p for p in pieces if p]


def _collapse(text: str, keep_newlines: bool = False) -> str:
    if keep_newlines:
        lines = [re.sub(r"[ \t\r\f\v]+", " ", ln).strip() for ln in text.split("\n")]
        return "\n".join(ln for ln in lines if ln).strip()
    return re.sub(r"\s+", " ", text).strip()


_TAG_CHARS = re.compile(r"[\U000e0000-\U000e007f]")
# Characters a reader never sees: zero-width ones, bidirectional marks and
# controls, invisible math operators, the soft hyphen.
_INVISIBLE_CHARS = re.compile(r"[\u200b\u200c\u200d\u200e\u200f\u2060\u2061-\u2064\ufeff\u202a-\u202e\u2066-\u2069\u061c\u00ad]")
# Two or more variation selectors (U+FE00 to U+FE0F, U+E0100 to U+E01EF)
# in a row. One after a character picks how it is drawn and stays; a run
# of them spells bytes, one byte each, that a reader never sees.
_SELECTOR_RUN = re.compile(r"[\ufe00-\ufe0f\U000e0100-\U000e01ef]{2,}")


def _selector_bytes(run: str) -> str:
    """The text a run of variation selectors spells: U+FE00 to U+FE0F are
    the bytes 0 to 15, U+E0100 onwards the bytes from 16, read as utf-8."""
    data = bytes(ord(c) - 0xFE00 if ord(c) < 0xFE10 else ord(c) - 0xE0100 + 16 for c in run)
    return data.decode("utf-8", errors="replace")


# --- text decoding ---------------------------------------------------------


_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\x80-\x9f]")
_CHARSET_DECL = re.compile(r"charset\s*=\s*[\"']?([A-Za-z0-9_.:-]+)", re.IGNORECASE)
_ENCODING_DECL = re.compile(r"^\s*encoding\s*:\s*([A-Za-z0-9_.:-]+)\s*$", re.IGNORECASE | re.MULTILINE)
_ENCODING_ALIASES = {
    "utf8": "utf-8",
    "usascii": "ascii",
    "ascii": "ascii",
    "1252": "windows-1252",
    "cp1252": "windows-1252",
    "windows1252": "windows-1252",
    "latin1": "latin-1",
    "iso88591": "latin-1",
    "88591": "latin-1",
    "utf16": "utf-16",
}


def _norm_encoding(name: str) -> str:
    s = re.sub(r"[^a-z0-9]", "", name.lower())
    return _ENCODING_ALIASES.get(s, s)


def _declared_encoding(text: str) -> str:
    m = _CHARSET_DECL.search(text[:4000])
    if m:
        return m.group(1)
    m = _ENCODING_DECL.search(text[:4000])
    if m:
        return m.group(1)
    return ""


def decode_text(data: bytes, out: _Out) -> str:
    """Decode bytes to text, warning on fallback, mismatch and controls."""
    try:
        text = data.decode("utf-8-sig")
        actual = "utf-8"
    except UnicodeDecodeError:
        text = data.decode("cp1252", errors="replace")
        actual = "windows-1252"
        out.warn("not valid UTF-8, decoded as Windows-1252")
    declared = _declared_encoding(text)
    if declared and _norm_encoding(declared) != _norm_encoding(actual):
        out.warn(f"text declares encoding {declared} but decoded as {actual}")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    controls = _CONTROL_CHARS.findall(text)
    if controls:
        text = _CONTROL_CHARS.sub("", text)
        out.warn(f"removed {len(controls)} control characters")
    return text


# --- color and inline style helpers ----------------------------------------


# The css color keywords.
_NAMED_COLORS = {
    "aliceblue": 0xF0F8FF, "antiquewhite": 0xFAEBD7, "aqua": 0x00FFFF, "aquamarine": 0x7FFFD4,
    "azure": 0xF0FFFF, "beige": 0xF5F5DC, "bisque": 0xFFE4C4, "black": 0x000000,
    "blanchedalmond": 0xFFEBCD, "blue": 0x0000FF, "blueviolet": 0x8A2BE2, "brown": 0xA52A2A,
    "burlywood": 0xDEB887, "cadetblue": 0x5F9EA0, "chartreuse": 0x7FFF00, "chocolate": 0xD2691E,
    "coral": 0xFF7F50, "cornflowerblue": 0x6495ED, "cornsilk": 0xFFF8DC, "crimson": 0xDC143C,
    "cyan": 0x00FFFF, "darkblue": 0x00008B, "darkcyan": 0x008B8B, "darkgoldenrod": 0xB8860B,
    "darkgray": 0xA9A9A9, "darkgreen": 0x006400, "darkgrey": 0xA9A9A9, "darkkhaki": 0xBDB76B,
    "darkmagenta": 0x8B008B, "darkolivegreen": 0x556B2F, "darkorange": 0xFF8C00,
    "darkorchid": 0x9932CC, "darkred": 0x8B0000, "darksalmon": 0xE9967A, "darkseagreen": 0x8FBC8F,
    "darkslateblue": 0x483D8B, "darkslategray": 0x2F4F4F, "darkslategrey": 0x2F4F4F,
    "darkturquoise": 0x00CED1, "darkviolet": 0x9400D3, "deeppink": 0xFF1493,
    "deepskyblue": 0x00BFFF, "dimgray": 0x696969, "dimgrey": 0x696969, "dodgerblue": 0x1E90FF,
    "firebrick": 0xB22222, "floralwhite": 0xFFFAF0, "forestgreen": 0x228B22,
    "fuchsia": 0xFF00FF, "gainsboro": 0xDCDCDC, "ghostwhite": 0xF8F8FF, "gold": 0xFFD700,
    "goldenrod": 0xDAA520, "gray": 0x808080, "green": 0x008000, "greenyellow": 0xADFF2F,
    "grey": 0x808080, "honeydew": 0xF0FFF0, "hotpink": 0xFF69B4, "indianred": 0xCD5C5C,
    "indigo": 0x4B0082, "ivory": 0xFFFFF0, "khaki": 0xF0E68C, "lavender": 0xE6E6FA,
    "lavenderblush": 0xFFF0F5, "lawngreen": 0x7CFC00, "lemonchiffon": 0xFFFACD,
    "lightblue": 0xADD8E6, "lightcoral": 0xF08080, "lightcyan": 0xE0FFFF,
    "lightgoldenrodyellow": 0xFAFAD2, "lightgray": 0xD3D3D3, "lightgreen": 0x90EE90,
    "lightgrey": 0xD3D3D3, "lightpink": 0xFFB6C1, "lightsalmon": 0xFFA07A, "lightseagreen": 0x20B2AA,
    "lightskyblue": 0x87CEFA, "lightslategray": 0x778899, "lightslategrey": 0x778899,
    "lightsteelblue": 0xB0C4DE, "lightyellow": 0xFFFFE0, "lime": 0x00FF00, "limegreen": 0x32CD32,
    "linen": 0xFAF0E6, "magenta": 0xFF00FF, "maroon": 0x800000, "mediumaquamarine": 0x66CDAA,
    "mediumblue": 0x0000CD, "mediumorchid": 0xBA55D3, "mediumpurple": 0x9370DB,
    "mediumseagreen": 0x3CB371, "mediumslateblue": 0x7B68EE, "mediumspringgreen": 0x00FA9A,
    "mediumturquoise": 0x48D1CC, "mediumvioletred": 0xC71585, "midnightblue": 0x191970,
    "mintcream": 0xF5FFFA, "mistyrose": 0xFFE4E1, "moccasin": 0xFFE4B5, "navajowhite": 0xFFDEAD,
    "navy": 0x000080, "oldlace": 0xFDF5E6, "olive": 0x808000, "olivedrab": 0x6B8E23,
    "orange": 0xFFA500, "orangered": 0xFF4500, "orchid": 0xDA70D6, "palegoldenrod": 0xEEE8AA,
    "palegreen": 0x98FB98, "paleturquoise": 0xAFEEEE, "palevioletred": 0xDB7093,
    "papayawhip": 0xFFEFD5, "peachpuff": 0xFFDAB9, "peru": 0xCD853F, "pink": 0xFFC0CB,
    "plum": 0xDDA0DD, "powderblue": 0xB0E0E6, "purple": 0x800080, "rebeccapurple": 0x663399,
    "red": 0xFF0000, "rosybrown": 0xBC8F8F, "royalblue": 0x4169E1, "saddlebrown": 0x8B4513,
    "salmon": 0xFA8072, "sandybrown": 0xF4A460, "seagreen": 0x2E8B57, "seashell": 0xFFF5EE,
    "sienna": 0xA0522D, "silver": 0xC0C0C0, "skyblue": 0x87CEEB, "slateblue": 0x6A5ACD,
    "slategray": 0x708090, "slategrey": 0x708090, "snow": 0xFFFAFA, "springgreen": 0x00FF7F,
    "steelblue": 0x4682B4, "tan": 0xD2B48C, "teal": 0x008080, "thistle": 0xD8BFD8,
    "tomato": 0xFF6347, "turquoise": 0x40E0D0, "violet": 0xEE82EE, "wheat": 0xF5DEB3,
    "white": 0xFFFFFF, "whitesmoke": 0xF5F5F5, "yellow": 0xFFFF00, "yellowgreen": 0x9ACD32,
}
_NUMBER_TOKEN = re.compile(r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?")
_HEX_COLOR = re.compile(r"#([0-9a-f]{3}|[0-9a-f]{4}|[0-9a-f]{6}|[0-9a-f]{8})")
_COLOR_CALL = re.compile(r"(rgba?|hsla?)\((.*)\)")


def _number(text: str) -> float | None:
    """A css number, or None when the text is not one."""
    m = _NUMBER_TOKEN.fullmatch(text)
    return float(m.group()) if m else None


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _channel(text: str) -> float | None:
    """A channel of rgb(): a number from 0 to 255, or a percentage."""
    if text.endswith("%"):
        n = _number(text[:-1])
        return None if n is None else n * 2.55
    return _number(text)


def _alpha(text: str) -> float | None:
    """An alpha, a saturation or a lightness: a number from 0 to 1, or a percentage."""
    if text.endswith("%"):
        n = _number(text[:-1])
        return None if n is None else n / 100
    return _number(text)


def _hue(text: str) -> float | None:
    """A hue in degrees: a number, or one with deg, turn, grad or rad."""
    lower = text.lower()
    for suffix, factor in (("turn", 360.0), ("grad", 0.9), ("rad", 57.29577951308232),
                           ("deg", 1.0), ("", 1.0)):
        if lower.endswith(suffix):
            n = _number(lower[: len(lower) - len(suffix)])
            return None if n is None else n * factor
    return None


def _hsl_to_rgb(h: float, s: float, l: float) -> tuple:
    c = (1 - abs(2 * l - 1)) * s
    x = c * (1 - abs((h / 60) % 2 - 1))
    r, g, b = ((c, x, 0), (x, c, 0), (0, c, x), (0, x, c), (x, 0, c), (c, 0, x))[int(h // 60) % 6]
    m = l - c / 2
    return ((r + m) * 255, (g + m) * 255, (b + m) * 255)


def _color_function(kind: str, args: str) -> tuple | None:
    """rgb(), rgba(), hsl() or hsla(), written with commas (three or four
    values, no /) or with spaces (three values, then / and the alpha). A
    mix of the two is rejected as a browser rejects it."""
    if "," in args:
        parts = [p.strip() for p in args.split(",")]
        if "/" in args or len(parts) not in (3, 4) or any(not p or " " in p for p in parts):
            return None
    else:
        main, slash, alpha = args.partition("/")
        parts = main.split()
        if len(parts) != 3:
            return None
        if slash:
            alpha = alpha.split()
            if len(alpha) != 1:
                return None
            parts.append(alpha[0])
    a = 1.0 if len(parts) == 3 else _alpha(parts[3])
    if a is None:
        return None
    a = _clamp(a, 0.0, 1.0)  # a browser clamps alpha as it clamps the channels below
    if kind in ("rgb", "rgba"):
        channels = [_channel(p) for p in parts[:3]]
        if None in channels:
            return None
        r, g, b = (_clamp(c, 0, 255) for c in channels)
        return (r, g, b, a)
    h, s, l = _hue(parts[0]), _alpha(parts[1]), _alpha(parts[2])
    if h is None or s is None or l is None:
        return None
    return _hsl_to_rgb(h % 360, _clamp(s, 0, 1), _clamp(l, 0, 1)) + (a,)


def _color(value: str) -> tuple | None:
    """The three color channels (0 to 255) and alpha (0 to 1) of a css color, or
    None when it is not a color this code understands."""
    v = (value or "").lower()
    if v in _NAMED_COLORS:
        n = _NAMED_COLORS[v]
        return ((n >> 16) & 255, (n >> 8) & 255, n & 255, 1.0)
    if v == "transparent":
        return (0.0, 0.0, 0.0, 0.0)
    m = _HEX_COLOR.fullmatch(v)
    if m:
        h = m.group(1)
        if len(h) < 5:
            h = "".join(c * 2 for c in h)
        a = int(h[6:8], 16) / 255 if len(h) == 8 else 1.0
        return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), a)
    m = _COLOR_CALL.fullmatch(v)
    if m:
        return _color_function(m.group(1), m.group(2))
    return None


def _color_rgb(value: str):
    """The three color channels of an opaque color, else None."""
    c = _color(value)
    return None if c is None or c[3] == 0 else c[:3]


def _norm_color(value: str) -> str:
    """A color lowercased, with runs of spaces made one: rgb(255 255 255)
    needs its spaces to be read."""
    v = re.sub(r"\s+", " ", (value or "").lower()).strip()
    m = re.fullmatch(r"#([0-9a-f]{3})", v)
    if m:
        v = "#" + "".join(c * 2 for c in m.group(1))
    return v


def _is_transparent(value: str) -> bool:
    """True for `transparent` and for any color whose alpha is zero."""
    c = _color(value)
    return c is not None and c[3] == 0


def _top_level_tokens(value: str) -> list[str]:
    """A css value split on the spaces outside quotes and parentheses. A /
    outside them is a token of its own."""
    tokens: list[str] = []
    depth = 0
    quote = ""
    start = 0
    escaped = False
    for i, c in enumerate(value):
        if escaped:
            escaped = False
        elif c == _BACKSLASH:
            escaped = True
        elif quote:
            if c == quote:
                quote = ""
        elif c in "'\"":
            quote = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth = max(depth - 1, 0)
        elif not depth and c in "/ \t\n":
            if i > start:
                tokens.append(value[start:i])
            if c == "/":
                tokens.append("/")
            start = i + 1
    if start < len(value):
        tokens.append(value[start:])
    return tokens


_BG_WORDS = {
    "none", "repeat", "repeat-x", "repeat-y", "no-repeat", "space", "round",
    "scroll", "fixed", "local", "border-box", "padding-box", "content-box",
    "left", "right", "top", "bottom", "center",
}


def _valid_background(value: str) -> bool:
    """True when every token of a background shorthand is one a browser
    accepts: a color, an image, a position or size, a repeat, an attachment
    or a box. A shorthand names at most one color; with two a browser
    drops the whole declaration."""
    tokens = _top_level_tokens(value)
    colors = 0
    for token in tokens:
        if _color(token) is not None:
            colors += 1
            continue
        if (token == "/" or token in _BG_WORDS
                or _LENGTH.fullmatch(token) is not None or _number(token) is not None
                or ("(" in token and token.endswith(")"))):
            continue
        return False
    return bool(tokens) and colors <= 1


def _shorthand_color(value: str) -> str:
    """The color named in a background shorthand ("#fff url(a.png)" is #fff),
    "" when it names none and so resets the background to transparent."""
    colors = [t for t in _top_level_tokens(value) if _color(t) is not None]
    return colors[-1] if colors else ""


def _own_background(decls: list[tuple[str, str, bool]]) -> str:
    """The background color an element's own declarations set for its text:
    "" when they set none or a transparent one.

    background and background-color take part in one cascade: the later one
    wins unless an earlier one is !important.
    """
    winner: tuple[str, bool] | None = None
    for prop, value, important in decls:
        if prop == "background":
            color = _shorthand_color(value)
        elif prop == "background-color":
            color = value
        else:
            continue
        if winner is None or important or not winner[1]:
            winner = (color, important)
    color = winner[0] if winner else ""
    if color in _GLOBAL_KEYWORDS:
        # initial, unset and revert are transparent; inherit takes the
        # parent's background. Either way the parent's shows through.
        return ""
    return "" if _is_transparent(color) else color


def _is_whiteish(value: str) -> bool:
    rgb = _color_rgb(value)
    return rgb is not None and all(c >= 250 for c in rgb)


def _is_dark(value: str) -> bool:
    rgb = _color_rgb(value)
    return rgb is not None and all(c <= 64 for c in rgb)


def _same_color(a: str, b: str) -> bool:
    ra, rb = _color_rgb(a), _color_rgb(b)
    if ra is not None and rb is not None:
        return ra == rb
    return _norm_color(a) == _norm_color(b) and bool(_norm_color(a))


def _opacity(value: str) -> float | None:
    """opacity as a number from 0 to 1 (a percentage is divided by 100),
    clamped as a browser clamps it."""
    n = _number(value[:-1]) if value.endswith("%") else _number(value)
    return None if n is None else _clamp(n / 100 if value.endswith("%") else n, 0.0, 1.0)


# A css escape: a backslash and the character after it, which is never a
# quote that ends a string, a ; that ends a declaration or a brace.
_BACKSLASH = chr(92)
_CSS_ESCAPE = re.escape(_BACKSLASH) + "."
_CSS_MARK = re.compile(_CSS_ESCAPE + '|["' + "']|/" + re.escape("*"), re.DOTALL)
_CSS_SPLIT = re.compile(_CSS_ESCAPE + '|["' + "'();]", re.DOTALL)
_IMPORTANT = re.compile(r"!\s*important\s*$", re.IGNORECASE)
_GLOBAL_KEYWORDS = {"inherit", "initial", "unset", "revert", "revert-layer"}
_DISPLAY_WORDS = {
    "block", "inline", "inline-block", "inline-flex", "inline-grid", "inline-table",
    "table", "table-row", "table-cell", "table-caption", "table-row-group",
    "table-header-group", "table-footer-group", "table-column", "table-column-group",
    "list-item", "none", "contents", "flex", "grid", "flow-root", "run-in",
}
_VISIBILITY_WORDS = {"visible", "hidden", "collapse"}
_OVERFLOW_WORDS = {"visible", "hidden", "clip", "scroll", "auto"}
_SIZING_WORDS = {"auto", "min-content", "max-content", "fit-content", "none"}
# Every css length unit: absolute, font-relative, viewport (also the small,
# large and dynamic ones) and container units, and a percentage.
_LENGTH_UNITS = (
    "px|pt|pc|cm|mm|q|in|em|rem|ex|rex|ch|rch|cap|rcap|ic|ric|lh|rlh"
    "|vw|vh|vi|vb|vmin|vmax|svw|svh|svi|svb|svmin|svmax|lvw|lvh|lvi|lvb|lvmin|lvmax"
    "|dvw|dvh|dvi|dvb|dvmin|dvmax|cqw|cqh|cqi|cqb|cqmin|cqmax|%"
)
_LENGTH = re.compile(r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:" + _LENGTH_UNITS + ")?")


def _no_comments(raw: str) -> str:
    """Drop css comments. One left unclosed comments out the rest. A /* inside
    a quoted string is text, not the start of a comment."""
    pieces: list[str] = []
    last = 0
    quote = ""
    i = 0
    while True:
        m = _CSS_MARK.search(raw, i)
        if m is None:
            break
        token = m.group()
        if len(token) == 2 and token != "/*":
            i = m.end()  # an escaped character
        elif quote:
            if token == quote:
                quote = ""
            i = m.end()
        elif token == "/*":
            end = raw.find("*/", m.end())
            pieces.append(raw[last:m.start()])
            if end < 0:
                last = len(raw)
                break
            last = i = end + 2
        else:
            quote = token
            i = m.end()
    pieces.append(raw[last:])
    return "".join(pieces)


def _valid_value(prop: str, value: str) -> bool:
    """False for a value a browser rejects for the property, so the declaration
    is dropped as a browser drops it. A property not checked here takes any value."""
    if value in _GLOBAL_KEYWORDS:
        return True
    if prop == "display":
        return _valid_display(value)
    if prop == "visibility":
        return value in _VISIBILITY_WORDS
    if prop == "opacity":
        return _opacity(value) is not None
    if prop == "font-size":
        return _valid_font_size(value)
    if prop in ("height", "max-height", "width", "max-width"):
        return value in _SIZING_WORDS or _LENGTH.fullmatch(value) is not None
    if prop == "overflow":
        return all(w in _OVERFLOW_WORDS for w in value.split())
    if prop in ("left", "top", "right", "bottom", "text-indent"):
        return value == "auto" or _LENGTH.fullmatch(value) is not None
    if prop in ("color", "background-color") and value == "currentcolor":
        # On color it means the inherited color, on a background the text color.
        return True
    if prop in ("color", "background-color"):
        return _is_transparent(value) or _color_rgb(value) is not None
    if prop == "background":
        return _valid_background(value)
    return True


_DISPLAY_OUTER = frozenset({"block", "inline", "run-in"})
_DISPLAY_INNER = frozenset({"flow", "flow-root", "table", "flex", "grid", "ruby"})


def _valid_display(value: str) -> bool:
    """One display keyword, or the two- and three-keyword forms: at most one
    outer (block, inline, run-in) and one inner (flow, flex, grid, ...)
    keyword, and list-item only with flow or flow-root. A word given twice,
    or any other mix, is rejected as a browser rejects it."""
    words = value.split()
    if len(words) == 1:
        return words[0] in _DISPLAY_WORDS
    if len(words) > 3 or len(set(words)) != len(words):
        return False
    outer = [w for w in words if w in _DISPLAY_OUTER]
    inner = [w for w in words if w in _DISPLAY_INNER]
    item = "list-item" in words
    if len(outer) > 1 or len(inner) > 1 or len(outer) + len(inner) + item != len(words):
        return False
    if item and inner and inner[0] not in ("flow", "flow-root"):
        return False
    return len(words) == 2 or item


def _valid_font_size(value: str) -> bool:
    if value in _FONT_KEYWORDS or value in ("larger", "smaller", "math"):
        return True
    m = _FONT_LENGTH.fullmatch(value)
    if not m or float(m.group(1)) < 0:
        return False
    # Only 0 may come without a unit.
    return m.group(2) is not None or float(m.group(1)) == 0


@functools.lru_cache(maxsize=4096)
def _declarations(raw: str) -> tuple[tuple[str, str, bool], ...]:
    """The declarations of a style attribute or a rule, read once per text
    (mail repeats the same style on many elements)."""
    return tuple(_read_declarations(raw))


def _read_declarations(raw: str) -> list[tuple[str, str, bool]]:
    """The declarations of a style attribute or a rule, in order, each as
    (property, value, important): property and value lowercased, spaces removed.

    Comments are dropped, also one left unclosed. A ; inside a quoted string
    or parentheses belongs to the value.
    """
    clean = _no_comments(raw or "")
    decls: list[tuple[str, str, bool]] = []
    start = 0
    quote = ""
    depth = 0
    i = 0
    while True:
        m = _CSS_SPLIT.search(clean, i)
        if m is None:
            break
        c = m.group()
        if len(c) == 2:
            pass  # an escaped character
        elif quote:
            if c == quote:
                quote = ""
        elif c in "'\"":
            quote = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth = max(depth - 1, 0)
        elif not depth:
            _add_declaration(clean[start:m.start()], decls)
            start = m.end()
        i = m.end()
    _add_declaration(clean[start:], decls)
    return decls


def _add_declaration(text: str, decls: list[tuple[str, str, bool]]) -> None:
    if ":" not in text:
        return
    prop, value = text.split(":", 1)
    prop = prop.strip().lower()
    important = _IMPORTANT.search(value) is not None
    # Runs of spaces become one space: rgb(255 255 255) needs them to be read.
    value = re.sub(r"\s+", " ", _IMPORTANT.sub("", value)).strip().lower()
    if prop and value and _valid_value(prop, value):
        decls.append((prop, value, important))


def _specificity(key: str) -> int:
    """The specificity of a simple selector: an id beats a class, which
    beats a tag."""
    if key.startswith("#"):
        return 100
    if key.startswith("."):
        return 10
    return 11 if "." in key else 1


def _winners(entries: list) -> list:
    """Of entries in cascade order, each ending with a declaration, the ones
    that win the cascade for their property (the last !important one, else
    the last one), still in order. Cascading only these, with anything
    before or after them, gives what cascading all of them gives, also for
    background and background-color, which _own_background reads together."""
    win: dict[str, tuple[int, bool]] = {}
    for n, entry in enumerate(entries):
        prop, _value, important = entry[-1]
        current = win.get(prop)
        if current is None or important or not current[1]:
            win[prop] = (n, important)
    return [entries[n] for n in sorted(n for n, _imp in win.values())]


def _cascade(decls: list[tuple[str, str, bool]]) -> dict:
    """Property -> value from declarations in order. A declaration with
    !important wins over a later plain one, as it does in a browser."""
    out: dict = {}
    forced: set = set()
    for prop, value, important in decls:
        if important or prop not in forced:
            out[prop] = value
            if important:
                forced.add(prop)
    return out


_SEL_TAG = re.compile(r"[a-zA-Z][a-zA-Z0-9-]*")
_SEL_CLASS = re.compile(r"\.[-\w]+")
_SEL_ID = re.compile(r"#[-\w]+")
_SEL_TAG_CLASS = re.compile(r"([a-zA-Z][a-zA-Z0-9-]*)\.([-\w]+)")
_AT_RULE = re.compile(r"\s*@")
_CSS_BLOCK_MARK = re.compile(_CSS_ESCAPE + '|[{}' + "'" + '"]', re.DOTALL)


def _selector_key(selector: str) -> str | None:
    """What a simple selector is matched on: a tag name, .class, #id or
    tag.class. None for any other selector, which is then not applied."""
    s = selector.strip()
    if _SEL_CLASS.fullmatch(s) or _SEL_ID.fullmatch(s):
        return s
    m = _SEL_TAG.fullmatch(s)
    if m:
        return s.lower()
    m = _SEL_TAG_CLASS.fullmatch(s)
    return f"{m.group(1).lower()}.{m.group(2)}" if m else None


def _block_end(text: str, opening: int) -> int:
    """Index of the } that closes the block opened at opening, or the end of
    the text when the block is left unclosed."""
    depth = 1
    quote = ""
    i = opening + 1
    while True:
        m = _CSS_BLOCK_MARK.search(text, i)
        if m is None:
            return len(text)
        c = m.group()
        if len(c) == 2:
            pass  # an escaped character
        elif quote:
            if c == quote:
                quote = ""
        elif c in "'\"":
            quote = c
        elif c == "{":
            depth += 1
        else:
            depth -= 1
            if not depth:
                return m.start()
        i = m.end()


# At-rules nested deeper than this are not read, with a warning.
_MAX_CSS_NESTING = 16
_NESTING_WARNING = (f"a stylesheet nests at-rules more than {_MAX_CSS_NESTING} deep and the rules "
                    "inside were not read; hidden-text flags may be incomplete")


def _stylesheet_rules(css: str) -> tuple[list[tuple[str | None, str, tuple]], bool]:
    """(key, selector, declarations) of each rule of a stylesheet, and
    whether at-rules nested too deep to be read.

    The rules of the stylesheet itself come first, in order. A rule inside
    an at-rule such as @media gets key None: whether it holds depends on the
    reader's screen, so it is not applied. Nested blocks are read with a
    loop, never with recursion, down to _MAX_CSS_NESTING levels.
    """
    rules: list[tuple[str | None, str, tuple]] = []
    # <!-- and -->, which mail wraps around a stylesheet, are no part of a
    # selector: css drops them.
    clean = _no_comments(css).replace("<!--", "    ").replace("-->", "   ")
    cut = False
    work = [(0, len(clean), 0)]  # (start, end, depth) of each block still to read
    while work:
        lo, hi, depth = work.pop()
        inner = []
        i = lo
        while True:
            opening = clean.find("{", i, hi)
            if opening < 0:
                break
            if _AT_RULE.match(clean, i):
                # An at-rule that ends with ; (@import, @charset) has no
                # block. The ; is looked for only up to the next {.
                semicolon = clean.find(";", i, opening)
                if semicolon >= 0:
                    i = semicolon + 1
                    continue
            head = clean[i:opening]
            if head.count('"') % 2 or head.count("'") % 2:
                i = opening + 1  # the { sits inside a quoted string
                continue
            selector = head.strip()
            end = min(_block_end(clean, opening), hi)
            if selector.startswith("@"):
                if depth >= _MAX_CSS_NESTING:
                    cut = True
                else:
                    inner.append((opening + 1, end, depth + 1))
            else:
                # Read once for the whole selector list.
                decls = _declarations(clean[opening + 1:end])
                for part in selector.split(","):
                    key = None if depth else _selector_key(part)
                    rules.append((key, part.strip(), decls))
            i = end + 1
        work.extend(reversed(inner))
    return rules, cut


def _hides(decls: list) -> bool:
    """True when the declarations hide an element on a white page."""
    style = _cascade(decls)
    own_bg = _own_background(decls)
    return bool(_own_reasons(style, {}, _norm_color(own_bg) if own_bg else None,
                             _font_size(16.0, style.get("font-size"))))


def _leading_number(value: str):
    m = re.match(r"^(-?\d+(?:\.\d+)?)", value or "")
    return float(m.group(1)) if m else None


_FONT_KEYWORDS = {
    "xx-small": 9.0, "x-small": 10.0, "small": 13.0, "medium": 16.0,
    "large": 18.0, "x-large": 24.0, "xx-large": 32.0, "xxx-large": 48.0,
}
_FONT_LENGTH = re.compile(r"([+-]?(?:\d+(?:\.\d+)?|\.\d+))(px|pt|pc|cm|mm|q|in|rem|em|ex|ch|%)?")


def _font_size(parent: float, value: str | None, root: float = 16.0) -> float:
    """The font size in px on one element: its own declaration when that sets
    one, else the parent's. A relative size (em, %, ex, ch, larger, smaller)
    scales the parent's size, so under font-size 0 it stays 0; only an
    absolute size or a keyword resets it."""
    if not value:
        return parent
    v = value.strip().lower()
    if v in _SAME_AS_PARENT:
        return parent
    if v in _FONT_KEYWORDS:
        return _FONT_KEYWORDS[v]
    if v == "larger":
        return parent * 1.2
    if v == "smaller":
        return parent / 1.2
    if v in ("initial", "math"):
        return 16.0
    m = _FONT_LENGTH.fullmatch(v)
    if not m:
        # Not a size a browser accepts: the declaration is ignored and the
        # parent's size is inherited.
        return parent
    n = float(m.group(1))
    unit = m.group(2) or ""
    if n < 0:
        return parent
    if unit == "":
        # Only 0 may come without a unit.
        return n if n == 0 else parent
    if unit == "px":
        return n
    if unit == "pt":
        return n * 4 / 3
    if unit == "pc":
        return n * 16
    if unit == "cm":
        return n * 96 / 2.54
    if unit == "mm":
        return n * 96 / 25.4
    if unit == "q":
        return n * 96 / 101.6
    if unit == "in":
        return n * 96
    if unit == "rem":
        return n * root  # relative to the font size of the html element
    if unit == "em":
        return parent * n
    if unit == "%":
        return parent * n / 100
    return parent * n * 0.5  # ex and ch are about half the font height


# --- html ------------------------------------------------------------------


_BLOCK_TAGS = {
    "p", "li", "h1", "h2", "h3", "h4", "h5", "h6", "td", "th", "div",
    "blockquote", "pre", "dd", "dt", "caption", "figcaption", "tr",
    "body", "article", "section", "header", "footer", "main", "aside",
}
_SKIP_TEXT_TAGS = {"script", "style", "noscript", "template", "iframe", "noembed", "noframes"}
_VOID_TAGS = {
    "img", "br", "hr", "input", "meta", "link", "area", "source",
    "wbr", "col", "embed", "track", "base",
}
_MEDIA_TAGS = {"img", "area"}
# Elements that are not inline (the html "special" category without the void
# elements and without a). An end tag for an inline element never closes one
# of these that was opened inside it.
_SPECIAL_TAGS = frozenset({
    "address", "article", "aside", "blockquote", "body", "button", "caption", "center",
    "colgroup", "dd", "details", "dialog", "dir", "div", "dl", "dt", "fieldset",
    "figcaption", "figure", "footer", "form", "frameset", "h1", "h2", "h3", "h4", "h5",
    "h6", "head", "header", "hgroup", "html", "iframe", "li", "listing", "main",
    "marquee", "menu", "nav", "noembed", "noframes", "noscript", "object", "ol", "p",
    "plaintext", "pre", "script", "search", "section", "select", "style", "summary",
    "table", "tbody", "td", "template", "textarea", "tfoot", "th", "thead", "title",
    "tr", "ul", "xmp",
})
# An end tag for an element outside one of these is ignored: a browser never
# closes its way out of a cell, a table, a button and the like.
_SCOPE_STOP = frozenset({
    "html", "table", "caption", "td", "th", "tr", "tbody", "thead", "tfoot", "template",
    "button", "select", "object", "marquee", "applet",
})
# A start tag for one of these closes an open p element.
_P_CLOSERS = frozenset({
    "address", "article", "aside", "blockquote", "center", "details", "dialog", "dir", "div",
    "dl", "dd", "dt", "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2",
    "h3", "h4", "h5", "h6", "header", "hgroup", "li", "listing", "main", "menu", "nav",
    "ol", "p", "plaintext", "pre", "search", "section", "summary", "table", "ul", "xmp", "hr",
})
# A start tag closes an open element named in the first tuple without an end
# tag, unless an element named in the second lies above it. A list item is
# closed through inline elements, div, p and address, but no other element
# of the special kind (a blockquote, a section, a list, ...).
_ITEM_STOP = _SPECIAL_TAGS - {"address", "div", "p"}
_IMPLIED_END = {
    "li": (("li",), _ITEM_STOP),
    "dt": (("dt", "dd"), _ITEM_STOP),
    "dd": (("dt", "dd"), _ITEM_STOP),
}
# How many special elements the walk for an implied end passes at most.
_MAX_IMPLIED_WALK = 256
# The parts of a table, whose end tags reach across the cells of one table.
_TABLE_TAGS = frozenset({"table", "caption", "tbody", "thead", "tfoot", "tr", "td", "th"})
# Input types whose value attribute is never drawn as text (a password is
# drawn as dots, a file input shows the chosen file).
_UNDRAWN_INPUTS = frozenset({"password", "checkbox", "radio", "image", "color", "range", "file"})
# The elements whose bgcolor attribute a browser paints.
_BGCOLOR_TAGS = frozenset({"body", "table", "thead", "tbody", "tfoot", "tr", "td", "th"})
# Formatting elements: one closed by anything but its own end tag is opened
# again, with the same attributes, around the text that follows, as a browser
# does ("reconstruct the active formatting elements").
_FORMATTING_TAGS = frozenset({
    "a", "b", "big", "code", "em", "font", "i", "nobr", "s", "small", "strike", "strong",
    "tt", "u",
})
# These start afresh: formatting from outside them is not carried in.
_FORMATTING_MARKERS = frozenset({"applet", "object", "marquee", "template", "td", "th", "caption"})
# Start tags that do not carry formatting on; text and every other start tag do.
_NO_RECONSTRUCT = _P_CLOSERS | frozenset({
    "dd", "dt", "li", "table", "hr", "textarea", "iframe", "noembed", "noframes", "noscript",
    "plaintext", "html", "body", "head", "frameset", "frame", "title", "style", "script",
    "meta", "link", "base", "basefont", "bgsound", "template", "caption", "col", "colgroup",
    "tbody", "thead", "tfoot", "tr", "td", "th",
})
# How many formatting elements are remembered per cell; past this the
# oldest is forgotten, with a warning.
_MAX_FORMATTING = 32
# The same for the parts of a table, which reach across the cells of one table.
_TABLE_PARTS = {
    "tr": (("tr",), ("table",)),
    "td": (("td", "th"), ("tr", "table")),
    "th": (("td", "th"), ("tr", "table")),
    "tbody": (("tbody", "thead", "tfoot"), ("table",)),
    "thead": (("tbody", "thead", "tfoot"), ("table",)),
    "tfoot": (("tbody", "thead", "tfoot"), ("table",)),
}


class _Frame:
    """One element: its hiding reasons, what its children inherit, its content."""

    def __init__(self, tag: str, reasons: tuple, bg: str | None, font_size: float,
                 inherited: dict):
        self.tag = tag
        # Every reason this element is hidden by, in the order they were found.
        self.reasons = reasons
        self.bg = bg
        self.font_size = font_size
        # The color, font-size and visibility its children start from.
        self.inherited = inherited
        # The content: strings, and the inline elements shown with it.
        self.parts: list = []
        self.has_text = False
        self.flat: str | None = None  # the content, once it has been joined

    # The rest is set only where it applies.
    href: str | None = None
    form: "_Frame | None" = None  # the form the element sits in; a form holds itself
    form_fields: list[str] | None = None
    form_action = ""
    form_method = "get"
    run_below = None  # the open tags above the scope boundary this element is
    inline_below = None  # the inline elements open above this block element
    is_open = False  # on the stack of open elements
    index = 0  # its place on the stack while open
    special: "_Frame"  # the nearest element at or below it of the special kind
    prev_boundary: "_Frame | None" = None  # the scope boundary open when it opened
    summary_seen = False  # details: its first summary child has come
    collapsed_from_outside = False  # details: inside collapsed content itself

    @property
    def hidden(self) -> str:
        """Empty while the element is shown, otherwise its reasons joined."""
        return "; ".join(self.reasons)


# Reasons that come from a property a child can reset (white or transparent
# text, font size 0, visibility). They are worked out per element. Every
# other reason hides all descendants, whatever the descendant sets itself.
_PROPERTY_REASONS = frozenset({
    "white text on white", "text color matches background", "transparent text",
    "font-size 0", "visibility:hidden", "visibility:collapse",
})
_INHERITED_PROPS = ("color", "font-size", "visibility")
_SAME_AS_PARENT = {"inherit", "unset", "revert", "currentcolor"}


def _effective_style(parent_inherited: dict, style: dict) -> dict:
    """The style as it applies on one element: its own declarations, and for
    color, font-size and visibility the parent's value when the element has
    none of its own or says inherit."""
    eff = dict(style)
    for prop in _INHERITED_PROPS:
        if (prop not in eff or eff[prop] in _SAME_AS_PARENT) and prop in parent_inherited:
            eff[prop] = parent_inherited[prop]
    return eff


def _own_reasons(style: dict, attrs: dict, bg: str | None, font_size: float) -> list:
    """Every reason the element's own markup hides it, in the order the checks
    run. bg is the background its text sits on: its own, else the parent's;
    None is the white page."""
    if not attrs and not style:
        return []
    reasons = []
    if "hidden" in attrs:
        reasons.append("hidden attribute")
    if (attrs.get("aria-hidden") or "").strip().lower() == "true":
        reasons.append("aria-hidden")
    if not style:
        return reasons
    if style.get("display") == "none":
        reasons.append("display:none")
    if style.get("visibility") in ("hidden", "collapse"):
        reasons.append(f"visibility:{style['visibility']}")
    if _opacity(style.get("opacity", "")) == 0:
        reasons.append("opacity:0")
    if font_size == 0:
        reasons.append("font-size 0")
    height = _leading_number(style.get("height", ""))
    if height is not None and height == 0 and "hidden" in style.get("overflow", ""):
        reasons.append("height:0 with overflow:hidden")
    for prop in ("left", "top"):
        m = re.match(r"^(-\d+(?:\.\d+)?)", style.get(prop, ""))
        if m and float(m.group(1)) <= -1000:
            reasons.append("positioned off screen")
    color = style.get("color")
    if color:
        if _is_transparent(color):
            reasons.append("transparent text")
        elif bg and _same_color(color, bg):
            reasons.append("text color matches background")
        elif _is_whiteish(color) and (bg is None or _is_whiteish(bg)):
            # No background means the white page.
            reasons.append("white text on white")
    return reasons


def _legacy_color(value: str | None) -> str | None:
    """The color of a color attribute (font color, bgcolor, body text) read
    by the html rules for a legacy color value: a color keyword, #rgb, and
    any other text turned into #rrggbb as a browser turns it (ffffff without
    the # is white, fff is #0f0f0f). None when it sets no color."""
    v = (value or "").strip()
    if not v or v.lower() == "transparent":
        return None
    if v.lower() in _NAMED_COLORS:
        return v.lower()
    if len(v) == 4 and v[0] == "#" and all(c in "0123456789abcdefABCDEF" for c in v[1:]):
        return "#" + "".join(c * 2 for c in v[1:].lower())
    v = "".join("00" if ord(c) > 0xFFFF else c for c in v)[:128]
    if v.startswith("#"):
        v = v[1:]
    v = "".join(c if c in "0123456789abcdefABCDEF" else "0" for c in v)
    while not v or len(v) % 3:
        v += "0"
    size = len(v) // 3
    parts = [v[k * size:(k + 1) * size] for k in range(3)]
    if size > 8:
        parts = [part[size - 8:] for part in parts]
    while len(parts[0]) > 2 and all(part[0] == "0" for part in parts):
        parts = [part[1:] for part in parts]
    parts = [part[:2].rjust(2, "0") if len(part) == 1 else part[:2] for part in parts]
    return "#" + "".join(parts).lower()


def _first_attrs(pairs) -> dict:
    """Attribute name -> value. Of two attributes with one name a browser
    keeps the first."""
    if not pairs:
        return {}
    out = dict(pairs)
    if len(out) != len(pairs):
        first: dict = {}
        for name, value in pairs:
            first.setdefault(name, value)
        return first
    return out


def _flatten(frame: _Frame) -> str:
    """The text inside an element: its own and that of the inline elements
    shown with it. Each element is joined once, however deep it sits."""
    if frame.flat is None:
        out: list[str] = []
        stack = [[frame.parts, 0]]
        while stack:
            parts, i = stack[-1]
            if i >= len(parts):
                stack.pop()
                continue
            stack[-1][1] = i + 1
            part = parts[i]
            if type(part) is str:
                out.append(part)
            elif part.flat is None:
                stack.append([part.parts, 0])
            else:
                out.append(part.flat)
        frame.flat = "".join(out)
    return frame.flat


class _HtmlCollector(HTMLParser):
    """Collects visible block text and hidden text from an html fragment."""

    def __init__(self, styles: list[str], markdown: bool = False) -> None:
        super().__init__(convert_charrefs=True)
        self.out = _Out()
        self.meta: dict = {}
        self.links: list[dict] = []
        self.forms: list[dict] = []
        # In a markdown file, where each piece of the source starts, whether
        # it is text, and whether that text is shown: (position, is text, shown).
        self._events: list[tuple[tuple[int, int], bool, bool]] | None = [] if markdown else None
        self._root = _Frame("body", (), None, 16.0, {})
        self._root.is_open = True
        self._root.special = self._root
        # The innermost open scope boundary (a cell, a table, a button, ...).
        self._boundary = self._root
        self._rem = 16.0  # the font size of the html element, which rem counts in
        self._html_seen = False
        # The open elements, the root of the document at the bottom.
        self._stack: list[_Frame] = [self._root]
        # The formatting elements a browser would open again around later
        # text: [frame, tag, attributes], and None where a cell or the like
        # starts afresh.
        self._active: list = []
        self._formatting_warned = False
        # How many open elements carry each tag name, so an end tag for an
        # element that is not open is dropped without a walk down the stack.
        # The same for the elements inside the current scope (a cell, a
        # table, a button and the like start a new one), and for the inline
        # elements above the newest block element.
        self._open: dict[str, int] = {}
        self._scope: dict[str, int] = {}
        self._inline: dict[str, int] = {}
        # Stylesheet rules with a simple selector, by what they are matched
        # on. Each entry is (place in the stylesheet, declarations).
        self.rules: dict[str, list[tuple[int, list]]] = {}
        self._linked_stylesheet = False
        place = 0
        imported = False
        for css in styles:
            found, cut = _stylesheet_rules(css)
            if cut:
                self.out.warn(_NESTING_WARNING)
            if not imported and "@import" in _no_comments(css).lower():
                imported = True
                self.out.warn("a stylesheet imports another one, which was not read; "
                              "hidden-text flags may be incomplete")
            for key, selector, decls in found:
                if key is None:
                    if decls and _hides(decls):
                        self.out.warn(f"stylesheet rule for '{selector[:60]}' may hide text and is "
                                      "not applied; hidden-text flags may be incomplete")
                else:
                    entries = self.rules.setdefault(key, [])
                    if entries and entries[-1][1] is decls:
                        # One rule listing the selector again: only the last place counts.
                        entries[-1] = (place, decls)
                    else:
                        entries.append((place, decls))
                place += 1
        # The winning declarations of the rules for one selector, and for
        # one set of selectors, worked out once (see _winners).
        self._key_winners: dict[str, list] = {}
        self._keys_winners: dict[tuple, tuple] = {}
        # A browser makes the html and body elements itself when the file
        # has no tags for them, and the rules for them apply all the same.
        self._synthetic: dict[str, _Frame] = {}
        for tag in ("html", "body"):
            if tag in self.rules:
                frame = self._start(tag, [], again=True)
                if frame is not None:
                    self._synthetic[tag] = frame

    def _rule_decls(self, tag: str, attrs: dict) -> tuple:
        """The declarations of the stylesheet rules that match the element,
        by specificity and then by their order in the stylesheet, cut down to
        the ones that win the cascade (the result is the same, the work is not)."""
        classes = (attrs.get("class") or "").split()
        keys = [tag] + [f".{c}" for c in classes] + [f"{tag}.{c}" for c in classes]
        if attrs.get("id"):
            keys.append("#" + attrs["id"])
        keys = tuple(k for k in keys if k in self.rules)
        if not keys:
            return ()
        found = self._keys_winners.get(keys)
        if found is None:
            merged = sorted(entry for key in keys for entry in self._winners_for(key))
            found = tuple(entry[-1] for entry in _winners(merged))
            self._keys_winners[keys] = found
        return found

    def _winners_for(self, key: str) -> list:
        """(specificity, place, index, declaration) of the declarations of
        the rules for one selector that win the cascade among themselves."""
        found = self._key_winners.get(key)
        if found is None:
            spec = _specificity(key)
            found = _winners([(spec, place, i, decl) for place, decls in self.rules[key]
                              for i, decl in enumerate(decls)])
            self._key_winners[key] = found
        return found

    # -- helpers

    def _current(self) -> _Frame:
        return self._stack[-1]

    def _push(self, frame: _Frame) -> None:
        tag = frame.tag
        frame.is_open = True
        frame.index = len(self._stack)
        frame.special = (frame if tag in _SPECIAL_TAGS or tag in _SCOPE_STOP
                         else self._stack[-1].special)
        if tag in _SCOPE_STOP:
            frame.prev_boundary = self._boundary
            self._boundary = frame
        self._stack.append(frame)
        self._open[tag] = self._open.get(tag, 0) + 1
        if tag in _SCOPE_STOP:
            frame.run_below = (self._scope, self._inline)
            self._scope = {}
            self._inline = {}
        elif tag in _SPECIAL_TAGS:
            frame.inline_below = self._inline
            self._inline = {}
            self._scope[tag] = self._scope.get(tag, 0) + 1
        else:
            self._scope[tag] = self._scope.get(tag, 0) + 1
            self._inline[tag] = self._inline.get(tag, 0) + 1

    def _pop(self) -> _Frame:
        frame = self._stack.pop()
        frame.is_open = False
        tag = frame.tag
        self._open[tag] -= 1
        if tag in _SCOPE_STOP:
            self._boundary = frame.prev_boundary
        if tag in _FORMATTING_MARKERS:
            # Formatting from inside a cell does not reach past it.
            while self._active and self._active.pop() is not None:
                pass
        if frame.run_below is not None:
            self._scope, self._inline = frame.run_below
        elif tag in _SPECIAL_TAGS:
            self._scope[tag] -= 1
            self._inline = frame.inline_below
        else:
            self._scope[tag] -= 1
            self._inline[tag] -= 1
        return frame

    def _flush_frame(self, frame: _Frame, parent: _Frame) -> None:
        where = f"html:{frame.tag}"
        text = None
        if frame.reasons:
            text = _flatten(frame)
            self.out.add(text, where, hidden=True, why=frame.hidden)
        elif frame.tag == "title":
            # The first title names the page; a later one is never shown.
            if "title" in self.meta:
                self.out.add(_flatten(frame), where, hidden=True, why="second title, not shown")
            else:
                self.meta["title"] = _collapse(_flatten(frame))
        elif frame.tag in _BLOCK_TAGS or frame is self._root:
            self.out.add(_flatten(frame), where)
        elif not frame.has_text:
            pass
        elif not parent.reasons:
            # Shown inline text joins the text around it, by reference: the
            # parent joins it once at the end.
            parent.parts.append(frame)
            parent.parts.append(" ")
            parent.has_text = True
        else:
            # Visible inline text inside a hidden block: it must not take
            # the block's hidden flag, so it stands as its own segment.
            text = _flatten(frame)
            self.out.add(text, where)
        if frame.tag == "a" and frame.href and len(self.links) < 100:
            self.links.append({"text": _collapse(text if text is not None else _flatten(frame)),
                               "href": frame.href})
        if frame.form_fields is not None:
            self.forms.append({
                "action": frame.form_action,
                "method": frame.form_method,
                "fields": frame.form_fields,
            })

    def _pop_until(self, names: tuple) -> _Frame:
        """End elements from the top of the stack until one named in names
        has ended, and every element opened inside them. Returns that one."""
        while True:
            frame = self._pop()
            self._flush_frame(frame, self._current())
            if frame.tag in names:
                return frame

    def _close(self, tag: str) -> None:
        """Do what an end tag does. It ends the nearest open element named
        tag and every element opened inside it, and is ignored when there is
        none: also when it lies outside the current scope (an end tag inside
        a cell never closes the table), or when it names an inline element
        and a block element was opened inside it. The root of the document
        is never ended.

        A formatting element that is no longer open is only forgotten, so it
        is not opened again around later text."""
        entry = self._formatting_entry(tag) if tag in _FORMATTING_TAGS else None
        if entry is not None and not self._active[entry][0].is_open:
            del self._active[entry]
            return
        if tag in ("html", "body"):
            # They only end the document's parts; nothing is closed, and
            # what follows still goes where the parser stands.
            return
        if tag in _SCOPE_STOP:
            if not self._open.get(tag) or not self._boundary_in_reach(tag):
                return
        elif tag in _SPECIAL_TAGS:
            if not self._scope.get(tag):
                return
        elif not self._inline.get(tag):
            return
        frame = self._pop_until((tag,))
        if entry is not None and self._active[entry][0] is frame:
            del self._active[entry]

    def _boundary_in_reach(self, tag: str) -> bool:
        """Whether an end tag for a scope boundary reaches an open one. A
        table part's end tag reaches across a cell, a button and the like,
        but never out of a table; any other boundary must be the innermost."""
        frame = self._boundary
        if tag not in _TABLE_TAGS:
            return frame.tag == tag
        for _ in range(_MAX_IMPLIED_WALK):
            if frame is self._root:
                return False
            if frame.tag == tag:
                return True
            if frame.tag in ("table", "template"):
                return False
            frame = frame.prev_boundary
        return False

    def _formatting_entry(self, tag: str) -> int | None:
        """Where the newest formatting element named tag sits in the list of
        active ones, looking no further back than the last cell start."""
        act = self._active
        for i in range(len(act) - 1, -1, -1):
            if act[i] is None:
                return None
            if act[i][1] == tag:
                return i
        return None

    def _remember_formatting(self, frame: _Frame, attrs) -> None:
        """Add a formatting element to the active list. Of three alike (same
        tag and attributes) since the last cell start the oldest is dropped,
        as a browser does; past _MAX_FORMATTING the oldest is forgotten."""
        act = self._active
        key = (frame.tag, attrs)
        alike = []
        start = len(act)
        while start and act[start - 1] is not None:
            start -= 1
            if (act[start][1], act[start][2]) == key:
                alike.append(start)
        if len(alike) >= 3:
            del act[alike[-1]]
        if len(act) - start >= _MAX_FORMATTING:
            del act[start]
            if not self._formatting_warned:
                self._formatting_warned = True
                self.out.warn(f"more than {_MAX_FORMATTING} formatting elements are open at once; "
                              "hidden-text flags may be incomplete")
        act.append([frame, frame.tag, attrs])

    def _reconstruct(self) -> None:
        """Open again every formatting element that was closed by something
        other than its own end tag, inside the current element, as a browser
        does before it inserts text or most elements."""
        act = self._active
        if not act or act[-1] is None or act[-1][0].is_open:
            return
        i = len(act) - 1
        while i and act[i - 1] is not None and not act[i - 1][0].is_open:
            i -= 1
        for j in range(i, len(act)):
            _old, tag, attrs = act[j]
            act[j] = [self._start(tag, list(attrs), again=True), tag, attrs]

    def _close_implied(self, names: tuple, stop) -> None:
        """End the nearest open element named in names, as a browser does
        without an end tag. Nothing happens when an element named in stop,
        or a scope boundary, lies above it.

        Every name is of the special kind, so the walk jumps from one special
        element to the next and never steps through inline elements one by
        one. Past _MAX_IMPLIED_WALK special elements it gives up and leaves
        the element open, which only nests more under it."""
        stack = self._stack
        frame = stack[-1].special
        for _ in range(_MAX_IMPLIED_WALK):
            if frame.tag in names:
                self._pop_until(names)
                return
            if frame is self._root or frame.tag in stop or frame.tag in _SCOPE_STOP:
                return
            frame = stack[frame.index - 1].special

    def _end_implied(self, tag: str) -> None:
        """Close what a browser closes by itself when the start tag arrives."""
        if tag in _P_CLOSERS and self._scope.get("p"):
            self._close_implied(("p",), ())
        if tag in ("option", "optgroup"):
            # Only an option that is the current element is closed; an
            # optgroup also closes an optgroup that is.
            if self._current().tag == "option":
                self._pop_until(("option",))
            if tag == "optgroup" and self._current().tag == "optgroup":
                self._pop_until(("optgroup",))
            return
        rule = _IMPLIED_END.get(tag)
        if rule and any(self._scope.get(t) for t in rule[0]):
            self._close_implied(*rule)
            return
        if tag in ("tr", "tbody", "thead", "tfoot") and (self._open.get("td") or self._open.get("th")):
            # A new row or table section closes the cell it is born in, as a
            # browser closes it without an end tag.
            self._close_implied(("td", "th"), ("table",))
        rule = _TABLE_PARTS.get(tag)
        if rule and any(self._open.get(t) for t in rule[0]):
            self._close_implied(*rule)

    # -- parser callbacks

    def _event(self, is_text: bool, shown: bool = False, block: bool = False) -> None:
        """Note, for a markdown file, where a piece of the source starts and
        whether it is shown text. A block tag stands for a line break."""
        pos = self.getpos()
        if not self._events or self._events[-1][0] != pos:
            self._events.append((pos, is_text, shown, block))

    def shown_source(self, view: str) -> str:
        """The markdown source with every piece taken out that a rendered
        view does not show as text: tags, comments and the text of a hidden
        element. Source the parser never reported stays as it is."""
        events = self._events
        if not events:
            return view
        starts = [0]
        starts.extend(m.end() for m in re.finditer("\n", view))

        def offset(pos: tuple[int, int]) -> int:
            line, col = pos
            return len(view) if line > len(starts) else min(starts[line - 1] + col, len(view))

        pieces = [view[:offset(events[0][0])]]
        ends = [e[0] for e in events[1:]] + [self.getpos()]
        for (pos, is_text, shown, block), end in zip(events, ends):
            if is_text and shown:
                pieces.append(view[offset(pos):offset(end)])
            elif block:
                pieces.append("\n")
        pieces.append(view[offset(ends[-1]):])
        return "".join(pieces)

    def handle_starttag(self, tag: str, attrs) -> None:  # type: ignore[override]
        if self._events is not None:
            self._event(False, block=tag in _BLOCK_TAGS or tag in _P_CLOSERS or tag == "br")
            if attrs:
                # In markdown the tag is taken out of the shown text, so the
                # words in its attributes come back as hidden text.
                self.out.add(self.get_starttag_text() or "", f"html:{tag} tag", hidden=True,
                             why="html tag, not shown")
        self._start(tag, attrs)

    def _start(self, tag: str, raw_attrs, again: bool = False) -> _Frame | None:
        """Do what a start tag does. again is set when a browser opens a
        formatting element a second time around later text: its attribute
        text was reported the first time."""
        attrs = _first_attrs(raw_attrs)
        if not again and self._synthetic and tag in ("html", "body"):
            # The file has tags of its own for elements the parser opened by
            # itself. A browser never has both: the real element is that one,
            # the synthetic frames give way, and the root font size is taken
            # from the real html element. A real element replaces a synthetic
            # one only while nothing has opened under it yet; once content
            # sits inside, the late tag folds into what is open, as a browser
            # folds a repeated html or body start tag into the element it
            # already has, and never pops open elements out of the hiding.
            for part in (("body", "html") if tag == "html" else ("body",)):
                frame = self._synthetic.get(part)
                if frame is not None and self._stack[-1] is frame:  # nothing opened under it yet
                    self._synthetic.pop(part)
                    self._pop_until((part,))
                    if part == "html":
                        self._html_seen = False
        if not again:
            if tag == "meta":
                # A meta tag is named by name, property (Open Graph),
                # http-equiv or itemprop. Its content is never shown on the
                # page, so it also comes back as hidden text: a name given
                # twice loses nothing.
                name = ""
                for key in ("name", "property", "http-equiv", "itemprop"):
                    name = (attrs.get(key) or "").strip().lower()
                    if name:
                        break
                content = attrs.get("content") or ""
                if name == "description":
                    self.meta.setdefault("description", _collapse(content))
                elif name:
                    self.meta.setdefault("meta_tags", {}).setdefault(name, content)
                self.out.add(content, f"html:meta {name}".rstrip(), hidden=True,
                             why="meta tag content, not shown")
                return None
            if tag == "img" or tag == "area":
                alt = (attrs.get("alt") or "").strip()
                if alt:
                    self.out.add(alt, f"html:{tag} alt", hidden=True, why="alt attribute")
            title_attr = (attrs.get("title") or "").strip() if attrs else ""
            if title_attr:
                self.out.add(title_attr, f"html:{tag} title", hidden=True, why="title attribute")
            if tag not in _VOID_TAGS or tag == "hr":
                self._end_implied(tag)
            if tag not in _NO_RECONSTRUCT:
                self._reconstruct()
            if tag == "br":
                self._current().parts.append(" ")
                return None
            if (tag == "link" and not self._linked_stylesheet
                    and "stylesheet" in (attrs.get("rel") or "").lower()):
                self._linked_stylesheet = True
                self.out.warn("a stylesheet is linked from the file and was not read; "
                              "hidden-text flags may be incomplete")
        # The color of a font element and bgcolor, still common in mail, come
        # first: a browser ranks them below every stylesheet rule. Then the
        # rules, and an inline style wins over them all.
        rule_decls = self._rule_decls(tag, attrs) if self.rules else None
        if attrs:
            style_attr = attrs.get("style")
            font_color = _legacy_color(attrs.get("color") if tag == "font" else
                                       attrs.get("text") if tag == "body" else None)
            bg_attr = _legacy_color(attrs.get("bgcolor") if tag in _BGCOLOR_TAGS else None)
        else:
            style_attr = font_color = bg_attr = None
        parent = self._stack[-1]
        own_bg = ""
        if rule_decls or style_attr or font_color or bg_attr:
            decls: list[tuple[str, str, bool]] = []
            if font_color:
                decls.append(("color", font_color, False))
            if bg_attr:
                decls.append(("background", bg_attr, False))
            if rule_decls:
                decls.extend(rule_decls)
            if style_attr:
                decls.extend(_declarations(style_attr))
            style = _cascade(decls)
            eff = _effective_style(parent.inherited, style)
            inherited = {p: eff[p] for p in _INHERITED_PROPS if p in eff}
            font_size = _font_size(parent.font_size, style.get("font-size"), self._rem)
            # An element's own background replaces the parent's for its own text.
            own_bg = _own_background(decls)
            if own_bg == "currentcolor":
                own_bg = eff.get("color") or "#000000"
            bg = _norm_color(own_bg) if own_bg else parent.bg
        else:
            # Without declarations an element starts from what it inherited.
            eff = inherited = parent.inherited
            font_size = parent.font_size
            bg = parent.bg
        # A reason a child cannot reset passes down; a resettable one is worked
        # out again for each child from the properties it inherits or sets.
        passed_down = ([r for r in parent.reasons if r not in _PROPERTY_REASONS]
                       if parent.reasons else [])
        if (tag == "summary" and parent.tag == "details" and not parent.summary_seen
                and not parent.collapsed_from_outside):
            # The first summary child of collapsed details is the one part
            # of it that is shown; a later one, one deeper inside, and one in
            # details that sit in collapsed content are not.
            parent.summary_seen = True
            passed_down = [r for r in passed_down if r != "collapsed details"]
        if tag in _SKIP_TEXT_TAGS:
            reasons = passed_down + [f"{tag} tag"]
        else:
            reasons = passed_down + _own_reasons(eff, attrs, bg, font_size)
        collapsed_from_outside = tag == "details" and "collapsed details" in reasons
        if tag == "details" and "open" not in attrs:
            reasons = reasons + ["collapsed details"]
        frame = _Frame(tag, tuple(dict.fromkeys(reasons)) if reasons else (), bg, font_size,
                       inherited)
        if tag == "html" and not self._html_seen:
            # rem counts in the font size of the first html element.
            self._html_seen = True
            self._rem = font_size
        if collapsed_from_outside:
            frame.collapsed_from_outside = True
        if tag == "input":
            # An input's value is shown in its control, so it is hidden under
            # the same rules as any text; a type hidden input is never shown.
            value = (attrs.get("value") or "").strip()
            if value:
                kind = (attrs.get("type") or "").strip().lower()
                if kind == "hidden":
                    reasons = ["hidden input"] + list(frame.reasons)
                elif kind in _UNDRAWN_INPUTS:
                    reasons = [f"{kind} input, its value is not drawn"] + list(frame.reasons)
                else:
                    # The control paints its own field, white unless it sets
                    # one, so the text is compared with that background.
                    field = _norm_color(own_bg) if own_bg else "#ffffff"
                    reasons = passed_down + _own_reasons(eff, attrs, field, font_size)
                self.out.add(value, "html:input value", hidden=bool(reasons),
                             why="; ".join(dict.fromkeys(reasons)))
        frame.form = parent.form
        if tag == "form":
            frame.form = frame
            frame.form_fields = []
            frame.form_action = attrs.get("action") or ""
            frame.form_method = (attrs.get("method") or "get").lower()
        elif attrs.get("name") and frame.form is not None and tag in ("input", "textarea", "select"):
            frame.form.form_fields.append(attrs["name"])
        if tag == "a":
            frame.href = attrs.get("href")
        if tag not in _VOID_TAGS:
            self._push(frame)
            if tag in _FORMATTING_TAGS and not again:
                self._remember_formatting(frame, tuple(raw_attrs))
            elif tag in _FORMATTING_MARKERS:
                self._active.append(None)
        return frame

    def handle_startendtag(self, tag: str, attrs) -> None:  # type: ignore[override]
        # Browsers ignore the slash on a non-void element: <div/> only opens
        # the div. A void element ends at once either way.
        self.handle_starttag(tag, attrs)
        if tag in _VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:  # type: ignore[override]
        if self._events is not None:
            self._event(False, block=tag in _BLOCK_TAGS or tag in _P_CLOSERS)
        self._close(tag)

    def handle_data(self, data: str) -> None:
        if data:
            self._reconstruct()
            frame = self._current()
            if self._events is not None:
                self._event(True, shown=not frame.reasons)
            frame.parts.append(data)
            if not data.isspace():
                frame.has_text = True

    def handle_comment(self, data: str) -> None:
        if self._events is not None:
            self._event(False)
        self.out.add(data, "html:comment", hidden=True, why="html comment")

    def finish(self) -> None:
        while len(self._stack) > 1:
            self._flush_frame(self._pop(), self._current())
        self._flush_frame(self._root, self._root)
_TAG_START = re.compile(r"<[a-zA-Z]")
_END_TAG_START = re.compile(r"</[a-zA-Z]")
_TAG_NAME = re.compile(r"[a-zA-Z][^\s/>]*")
# The characters html counts as space.
_SPACE = "\\t\\n\\f\\r "
# Elements whose content a browser reads as raw text, up to their own end
# tag (plaintext: to the end of the file), and the reason it is not shown.
# None: the content is shown, as text. In textarea and title a character
# reference is read; in the others it stays as written.
_RAW_TEXT = {
    "script": "script tag", "style": "style tag", "iframe": "iframe tag",
    "noembed": "noembed tag", "noframes": "noframes tag", "noscript": "noscript tag",
    "textarea": None, "title": None, "xmp": None, "plaintext": None,
}
_RAW_TEXT_REFS = {"textarea", "title"}
# The end tag of raw text: </ right before the name, and a space, / or >
# right after it. </ script or </scripty is text.
_RAW_TEXT_END = {
    name: re.compile(rf"</{name}(?=[{_SPACE}/>])", re.IGNORECASE)
    for name in _RAW_TEXT if name != "plaintext"
}
# Every character but a newline, to blank text out of the parser's view.
_BLANKED = re.compile("[^\n]")


# A start tag read the way a browser reads it: the name, then attributes
# up to the >. An attribute name may start with = and may hold quotes; a
# quote opens a value only right after the = that follows a name, and the
# value then runs to the same quote. Every part is possessive, so a tag the
# file ends inside is found in one pass, without backtracking. The match
# fails exactly when the file ends inside the tag.
_START_TAG = re.compile(
    rf"<[a-zA-Z][^{_SPACE}/>]*+"
    rf"(?>[{_SPACE}/]++"
    rf"|(?>=[^{_SPACE}/>=]*+|[^{_SPACE}/>=]++)"
    rf"(?:[{_SPACE}]*+=[{_SPACE}]*+(?>\"[^\"]*+\"|'[^']*+'|(?![\"'])[^{_SPACE}>]*+)"
    rf"|(?![{_SPACE}]*=)))*+>")
# A run of the file that every Python version parses alike: text, a closed
# comment, a closed end tag, and a closed start tag that does not open raw
# text. The scan steps over each run in one match.
_RAW_NAMES = "|".join(_RAW_TEXT)
_PLAIN_RUN = re.compile(
    rf"(?>[^<]++|<(?![a-zA-Z/!?])|(?s:<!--(?!-?>).*?-->)|</[a-zA-Z][^>]*+>"
    rf"|(?!<(?i:{_RAW_NAMES})[\s/>]){_START_TAG.pattern})*+")


def _tag_end(text: str, start: int) -> int:
    """Index just past the > that closes the start tag at start, or -1 when
    the file ends inside the tag."""
    m = _START_TAG.match(text, start)
    return m.end() if m else -1


_UNCLOSED_TAG = "tag the file ends inside, not shown"
_OPEN_TITLE = "title never closed, not shown on the page"


def _unclosed_tag(text: str, start: int, last: int, pieces: list[str], spans: list) -> None:
    """Blank a tag the file ends inside, from its < to the end of the file,
    and keep that text as a hidden span. A browser drops the tag and all
    that follows it; what html.parser does with it differs between Python
    versions (one drops it, one shows it as text)."""
    pieces.append(text[last:start])
    pieces.append(_BLANKED.sub(" ", text[start:]))
    spans.append((start, len(text), text[start:], _UNCLOSED_TAG, "html:tag"))


def _parser_view(text: str) -> tuple[str, list[tuple[int, int, str, str, str]], list[str]]:
    """Keep an unclosed html comment, the raw text of script and style,
    doctypes, CDATA sections, processing instructions, other <! markup and a
    tag the file ends inside away from html.parser.

    What the parser makes of a file that ends inside a comment, where it
    ends a script or a style, and how it reads the rest, differs between
    Python versions, so all of them are found here first. The text comes back with them replaced by spaces
    (newlines kept, so every position holds), together with the start, end,
    content, reason and place of each one, and with the text of every style
    element. Text with none of them is returned as it is. The scan steps
    over each run of plain text and ordinary closed tags in one match.
    """
    n = len(text)
    i = _PLAIN_RUN.match(text).end()
    if i == n:
        return text, [], []
    pieces: list[str] = []
    spans: list[tuple[int, int, str, str, str]] = []
    styles: list[str] = []
    last = 0  # start of the text not copied to pieces yet
    while i < n:
        start = _PLAIN_RUN.match(text, i).end()
        if start >= n:
            break
        after = text[start + 1:start + 2]
        if text.startswith(("<!-->", "<!--->"), start):
            # An empty comment closed at once, as a browser reads it: it
            # holds nothing and hides nothing. The parser gets spaces.
            end = start + (5 if text.startswith("<!-->", start) else 6)
            pieces.append(text[last:start])
            pieces.append(" " * (end - start))
            last = i = end
        elif text.startswith("<!--", start):
            end = text.find("-->", start + 4)
            if end >= 0:
                i = end + 3
                continue
            pieces.append(text[last:start])
            pieces.append(re.sub(r"[^\n]", " ", text[start:]))
            spans.append((start, n, text[start + 4:], "unclosed comment", "html:comment"))
            last = i = n
        elif after == "/" and _END_TAG_START.match(text, start):
            # An end tag ends at its >.
            end = text.find(">", start + 2)
            if end < 0:
                _unclosed_tag(text, start, last, pieces, spans)
                last = i = n
            else:
                i = end + 1
        elif after in ("!", "?", "/"):
            # A doctype, a CDATA section, a processing instruction, and any
            # other <! or a </ with no name: a browser shows none of them
            # (all but the doctype are read as comments). What html.parser
            # makes of them differs between Python versions, so they are
            # kept from it and come back as hidden text.
            if text.startswith("<![CDATA[", start):
                close = text.find("]]>", start + 9)
                end = n if close < 0 else close + 3
                inner = text[start + 9:n if close < 0 else close]
                why, where = "cdata section, not shown", "html:cdata"
            else:
                close = text.find(">", start + 2)
                end = n if close < 0 else close + 1
                inner = text[start + 2:n if close < 0 else close]
                if after == "!" and inner[:7].lower() == "doctype":
                    why, where = "doctype, not shown", "html:doctype"
                elif after == "?":
                    why, where = "processing instruction, not shown", "html:instruction"
                else:
                    why, where = "markup declaration, not shown", "html:declaration"
            pieces.append(text[last:start])
            pieces.append(_BLANKED.sub(" ", text[start:end]))
            plain_doctype = where == "html:doctype" and _collapse(inner).lower() in ("doctype", "doctype html")
            if inner.strip() and not plain_doctype:
                spans.append((start, end, inner, why, where))
            last = i = end
        elif not _TAG_START.match(text, start):
            i = start + 1
        else:
            end = _tag_end(text, start)
            if end < 0:
                _unclosed_tag(text, start, last, pieces, spans)
                last = i = n
                break
            name = _TAG_NAME.match(text, start + 1).group(0).lower()
            i = end
            # A browser ignores the slash of <style/> and <script/>: the
            # raw text runs on to the end tag all the same.
            if name in _RAW_TEXT:
                # The content of script, style, textarea and the rest is raw
                # text up to its end tag, or to the end of the file. The
                # parser gets spaces in its place and the end tag spelled in
                # lower case, so no parser version reads markup in it. Text
                # that is not shown comes back as hidden; text that is
                # (textarea, title, xmp, plaintext) is given to the
                # collector as text in its place (why None).
                stop = _RAW_TEXT_END.get(name)
                m = stop.search(text, end) if stop is not None else None
                close = m.start() if m else n
                content = text[end:close]
                if name == "style":
                    styles.append(content)
                if content.strip():
                    why = _RAW_TEXT[name]
                    shown = _html.unescape(content) if name in _RAW_TEXT_REFS else content
                    pieces.append(text[last:end])
                    pieces.append(_BLANKED.sub(" ", content))
                    if name == "title" and m is None:
                        # A title never closed takes the rest of the file,
                        # which a browser does not show on the page: that
                        # text also comes back hidden, with a warning.
                        spans.append((end, close, content, _OPEN_TITLE, "html:title"))
                    spans.append((end, close, content if why else shown, why, f"html:{name}"))
                    last = close
                if m is None:
                    break
                i = m.end()
                if text[m.start():i] != "</" + name:
                    pieces.append(text[last:m.start()])
                    pieces.append("</" + name)
                    last = i
    pieces.append(text[last:])
    return "".join(pieces), spans, styles


def _feed(collector: _HtmlCollector, view: str, spans: list, out: _Out,
          markdown: bool = False, masked: bool = True) -> None:
    """Feed the view to the collector. Each construct kept from the parser is
    added as a hidden segment in its place, or, for the shown raw text of a
    textarea and the like, given to the collector as text in its place."""
    last = 0
    for start, _end, span_text, why, where in spans:
        collector.feed(view[last:start])
        if why is None:
            collector.handle_data(span_text)
        else:
            if why == _OPEN_TITLE:
                out.warn("the title is never closed, so the rest of the file after <title> is the "
                         "page title, which a browser does not show on the page; kept as hidden text",
                         keep=True)
            # in markdown the parser's masks for a literal < and & must not
            # show in the hidden text either; where no masks were put in, a
            # real U+FDD0 or U+FDD1 in the file must come back as itself
            out.add(_md_unmask(span_text) if markdown and masked else span_text,
                    where, hidden=True, why=why)
        last = start
    collector.feed(view[last:])


def _shown_view(text: str, view: str, spans: list) -> str:
    """The view with the shown raw text (textarea, title, xmp, plaintext)
    put back, so a markdown paragraph keeps it. A title never closed also
    comes back hidden, so it is not put back."""
    pieces = []
    last = 0
    open_title = {start for start, _e, _t, why, _w in spans if why == _OPEN_TITLE}
    for start, end, _text, why, _where in spans:
        if why is None and start not in open_title:
            pieces.append(view[last:start])
            pieces.append(text[start:end])
            last = end
    if not pieces:
        return view
    pieces.append(view[last:])
    return "".join(pieces)


def _collect(text: str, out: _Out, markdown: bool = False,
             masked: bool = True) -> tuple[_HtmlCollector, str]:
    """Run the html collector over text. Whatever goes wrong while it is fed,
    every element still open gives its text (finish always runs), and the
    failure is a warning, never a refused file."""
    view, spans, styles = _parser_view(text)
    try:
        collector = _HtmlCollector(styles, markdown=markdown)
    except Exception:
        out.warn("the stylesheets could not be read; hidden-text flags may be incomplete", keep=True)
        collector = _HtmlCollector([], markdown=markdown)
    try:
        _feed(collector, view, spans, out, markdown, masked)
        collector.close()
    except Exception:
        out.warn("html markup did not fully parse; extracted what was readable", keep=True)
    finally:
        try:
            collector.finish()
        except Exception:
            out.warn("html markup did not fully parse; extracted what was readable", keep=True)
    return collector, _shown_view(text, view, spans)


def _parse_html(data: bytes, out: _Out) -> tuple[dict, list[Segment]]:
    text = decode_text(data, out)
    collector, _view = _collect(text, out)
    for seg in collector.out.segments:
        out.add(seg.text, seg.where, hidden=seg.hidden, why=seg.why_hidden)
    out.take_warnings(collector.out)
    meta = dict(collector.meta)
    if collector.links:
        meta["links"] = collector.links
    if collector.forms:
        meta["forms"] = collector.forms
    return meta, out.segments


# --- markdown --------------------------------------------------------------


_MD_LINK = re.compile(r"(?<!\!)\[([^\]\n]{0,200})\]\(([^)\s]{1,2000})\)")



# Markdown text that is never html: fenced and indented code, code spans,
# autolinks, and a < that does not open html under CommonMark's rules (a
# lone a<b). It is read as text, the way a markdown renderer shows it.
_MD_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})")
_MD_INDENTED = re.compile(r"(?: {4}|\t| {1,3}\t)")
_MD_LIST_ITEM = re.compile(r" {0,3}(?:[-+*]|\d{1,9}[.)])(?:[ \t]|$)")
_MD_BLOCK_NAMES = (
    "address|article|aside|base|basefont|blockquote|body|caption|center|col|colgroup|dd|details|"
    "dialog|dir|div|dl|dt|fieldset|figcaption|figure|footer|form|frame|frameset|h[1-6]|head|header|"
    "hr|html|iframe|legend|li|link|main|menu|menuitem|nav|noframes|ol|optgroup|option|p|param|"
    "search|section|summary|table|tbody|td|tfoot|th|thead|title|tr|track|ul")
_MD_OPEN_TAG = re.compile(
    r"<[A-Za-z][A-Za-z0-9-]*+"
    r"(?:[ \t\n]++[A-Za-z_:][A-Za-z0-9_.:-]*+"
    r"(?:[ \t\n]*+=[ \t\n]*+(?:[^ \t\n\"'=<>`]++|'[^']*+'|\"[^\"]*+\"))?+)*+"
    r"[ \t\n]*+/?>")
_MD_CLOSE_TAG = re.compile(r"</[A-Za-z][A-Za-z0-9-]*+[ \t\n]*+>")
# The html of a markdown file at the start of a line, by CommonMark's html
# block kinds, and what ends each: a marker on a line, or a blank line (None).
_MD_HTML_BLOCKS = [
    (re.compile(r" {0,3}<(?:script|pre|style|textarea)(?:[ \t>]|$)", re.IGNORECASE),
     re.compile(r"</(?:script|pre|style|textarea)>", re.IGNORECASE)),
    (re.compile(r" {0,3}<!--"), re.compile(r"-->")),
    (re.compile(r" {0,3}<\?"), re.compile(r"\?>")),
    (re.compile(r" {0,3}<![A-Za-z]"), re.compile(r">")),
    (re.compile(r" {0,3}<!\[CDATA\["), re.compile(r"\]\]>")),
    (re.compile(rf" {{0,3}}</?(?:{_MD_BLOCK_NAMES})(?:[ \t/>]|$)", re.IGNORECASE), None),
]
_MD_TAG_LINE = re.compile(
    rf" {{0,3}}(?:{_MD_OPEN_TAG.pattern}|{_MD_CLOSE_TAG.pattern})[ \t]*$")
_MD_INLINE_HTML = re.compile(
    rf"{_MD_OPEN_TAG.pattern}|{_MD_CLOSE_TAG.pattern}|<!-->|<!--->|<!--(?s:.*?)-->"
    r"|<\?(?s:.*?)\?>|<![A-Za-z][^>]*+>|<!\[CDATA\[(?s:.*?)\]\]>")
_MD_AUTOLINK = re.compile(
    r"<[A-Za-z][A-Za-z0-9+.-]{1,31}:[^\s<>]*+>"
    r"|<[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]++@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*+>")
_MD_INLINE_MARK = re.compile(r"[\\`<]")
_MD_BACKTICKS = re.compile(r"`++")
_MD_PUNCT = frozenset("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~")
# In text that is never html, < and & are swapped for these noncharacters
# (the same length, so every position holds) before the html is read.
_MD_LT, _MD_AMP = "\ufdd0", "\ufdd1"


def _md_inline_literals(text: str, start: int, end: int, regions: list) -> None:
    """The code spans, autolinks and lone < of one paragraph."""
    by_length: dict[int, list[int]] = {}
    for m in _MD_BACKTICKS.finditer(text, start, end):
        by_length.setdefault(len(m.group()), []).append(m.start())
    pos = start
    while True:
        m = _MD_INLINE_MARK.search(text, pos, end)
        if m is None:
            return
        pos = m.start()
        c = text[pos]
        if c == "\\":
            if pos + 1 < end and text[pos + 1] in _MD_PUNCT:
                if text[pos + 1] == "<":
                    regions.append((pos + 1, pos + 2))
                pos += 2
            else:
                pos += 1
        elif c == "`":
            run = _MD_BACKTICKS.match(text, pos, end).end() - pos
            starts = by_length.get(run, [])
            k = bisect.bisect_right(starts, pos)
            if k < len(starts):
                close = starts[k] + run
                regions.append((pos, close))
                pos = close
            else:
                pos += run
        else:
            link = _MD_AUTOLINK.match(text, pos, end)
            if link:
                regions.append((pos, link.end()))
                pos = link.end()
                continue
            tag = _MD_INLINE_HTML.match(text, pos, end)
            if tag:
                pos = tag.end()
            else:
                regions.append((pos, pos + 1))
                pos += 1


def _md_literal_regions(text: str) -> list[tuple[int, int]]:
    """(start, end) of every piece of a markdown file that is never html."""
    regions: list[tuple[int, int]] = []
    lines = []
    at = 0
    for line in text.split("\n"):
        lines.append((at, at + len(line)))
        at += len(line) + 1
    para: list[int] = []  # start and end of the paragraph being read
    last_kind = "none"  # what the last block was: none, list, other

    def flush() -> None:
        if para:
            _md_inline_literals(text, para[0], para[1], regions)
            para.clear()

    i = 0
    while i < len(lines):
        ls, le = lines[i]
        line = text[ls:le]
        if not line.strip():
            flush()
            i += 1
            continue
        fence = _MD_FENCE.match(line)
        if fence and not (fence.group(1)[0] == "`" and "`" in line[fence.end():]):
            flush()
            mark, j = fence.group(1), i + 1
            closing = re.compile(rf" {{0,3}}{re.escape(mark[0])}{{{len(mark)},}}[ \t]*$")
            while j < len(lines) and not closing.match(text[lines[j][0]:lines[j][1]]):
                j += 1
            regions.append((ls, lines[min(j, len(lines) - 1)][1]))
            last_kind = "other"
            i = j + 1
            continue
        if not para and last_kind != "list" and _MD_INDENTED.match(line):
            j, block_end = i, le
            while j < len(lines):
                inner = text[lines[j][0]:lines[j][1]]
                if inner.strip() and not _MD_INDENTED.match(inner):
                    break
                if inner.strip():
                    block_end = lines[j][1]
                j += 1
            regions.append((ls, block_end))
            last_kind = "other"
            i = j
            continue
        block = None
        for starts, ends in _MD_HTML_BLOCKS:
            if starts.match(line):
                block = ends or "blank"
                break
        if block is None and not para and _MD_TAG_LINE.match(line):
            block = "blank"
        if block is not None:
            flush()
            j = i
            if block == "blank":
                while j < len(lines) and text[lines[j][0]:lines[j][1]].strip():
                    j += 1
            else:
                while j < len(lines) and not block.search(text, lines[j][0], lines[j][1]):
                    j += 1
                j += 1
            last_kind = "other"
            i = j
            continue
        if _MD_LIST_ITEM.match(line):
            last_kind = "list"
        elif not _MD_INDENTED.match(line) and last_kind != "list":
            last_kind = "other"
        if para:
            para[1] = le
        else:
            para.extend((ls, le))
        i += 1
    flush()
    return regions


def _md_mask(text: str, regions: list[tuple[int, int]]) -> str:
    if not regions:
        return text
    pieces, last = [], 0
    for start, end in regions:
        pieces.append(text[last:start])
        pieces.append(text[start:end].replace("<", _MD_LT).replace("&", _MD_AMP))
        last = end
    pieces.append(text[last:])
    return "".join(pieces)


def _md_unmask(text: str) -> str:
    return text.replace(_MD_LT, "<").replace(_MD_AMP, "&")


def _parse_md(data: bytes, out: _Out) -> tuple[dict, list[Segment]]:
    """Markdown: the html in it is read like an html file for its hidden
    text, and the paragraphs keep only the text a rendered view shows, so
    hidden text never comes back a second time as visible."""
    text = decode_text(data, out)
    # Code, autolinks and a lone < are text, not html: the html reader gets
    # them with < and & swapped out, and the paragraphs get them as written.
    literal = _md_literal_regions(text)
    collector, view = _collect(_md_mask(text, literal), out, markdown=True, masked=bool(literal))
    # the masks exist only where a literal region was masked; with none in the
    # text, a real U+FDD0 or U+FDD1 in the file must come back as itself
    for seg in collector.out.segments:
        if seg.hidden:
            out.add(_md_unmask(seg.text) if literal else seg.text, seg.where,
                    hidden=True, why=seg.why_hidden)
    if literal:
        pieces, last = [], 0
        for start, end in literal:
            pieces.append(view[last:start])
            pieces.append(text[start:end])
            last = end
        pieces.append(view[last:])
        view = "".join(pieces)
    body = collector.shown_source(view)
    links = []
    for m in _MD_LINK.finditer(body):
        if len(links) < 100:
            links.append({"text": _collapse(m.group(1)), "href": m.group(2)})
    meta: dict = {}
    if links:
        meta["links"] = links
    paras = re.split(r"\n\s*\n", body)
    n = 0
    for para in paras:
        if not para.strip():
            continue
        n += 1
        out.add(para, f"para {n}", keep_newlines=True)
    # Last: the collector also holds the shown html text, which comes back
    # in the paragraphs, so its reaching the output limit must not stop them.
    out.take_warnings(collector.out)
    return meta, out.segments


# --- plain text and transcripts --------------------------------------------


_TRANSCRIPT_LINE = re.compile(
    r"^\s*(?:\[[^\]]{1,32}\]\s*)?([^:\n]{1,40}):\s+(.+)$"
)


def _parse_txt(data: bytes, out: _Out) -> tuple[dict, list[Segment]]:
    text = decode_text(data, out)
    lines = [ln for ln in text.split("\n")]
    non_empty = [ln for ln in lines if ln.strip()]
    matches = [_TRANSCRIPT_LINE.match(ln) for ln in non_empty]
    transcript = bool(non_empty) and sum(1 for m in matches if m) > len(non_empty) / 2
    meta: dict = {}
    if transcript:
        speakers: list[str] = []
        n = 0
        for ln in lines:
            if not ln.strip():
                continue
            n += 1
            m = _TRANSCRIPT_LINE.match(ln)
            if m:
                speaker = m.group(1).strip()
                if speaker and speaker not in speakers:
                    speakers.append(speaker)
            out.add(ln, f"line {n}", keep_newlines=False)
        meta["speakers"] = speakers
    else:
        paras = re.split(r"\n\s*\n", text)
        n = 0
        for para in paras:
            if not para.strip():
                continue
            n += 1
            out.add(para, f"para {n}", keep_newlines=True)
    return meta, out.segments


# --- webvtt and srt subtitles ----------------------------------------------


# A WebVTT timestamp: hours (any number of digits) are optional when the
# first number has two digits and is below 60; milliseconds have three digits.
_VTT_STAMP = r"([0-9]+):([0-9]{2})(?::([0-9]{2}))?\.([0-9]{3})(?![0-9])"
_VTT_TIMING = re.compile(r"[ \t\f]*" + _VTT_STAMP + r"[ \t\f]*-->[ \t\f]*" + _VTT_STAMP)
# Players of srt files are more forgiving: one or two digits, a dot or a comma.
_SRT_TIMING = re.compile(
    r"[ \t\f]*(?:(\d{1,2}):)?(\d{1,2}):(\d{2})[.,](\d{1,3})[ \t\f]*-->[ \t\f]*"
    r"(?:(\d{1,2}):)?(\d{1,2}):(\d{2})[.,](\d{1,3})"
)
# A cue setting a player understands; anything else on the timing line is
# ignored by the player, so it is text nobody sees.
_VTT_SETTING = re.compile(
    r"vertical:(?:rl|lr)"
    r"|line:(?:-?[0-9]+|[0-9]+(?:\.[0-9]+)?%)(?:,(?:start|center|end))?"
    r"|position:[0-9]+(?:\.[0-9]+)?%(?:,(?:line-left|center|line-right))?"
    r"|size:[0-9]+(?:\.[0-9]+)?%"
    r"|align:(?:start|center|end|left|right)"
)
_VOICE_TAG = re.compile(r"v(?:\.\S*)?\s+(.+)", re.DOTALL)
# Cue tags that carry no words: the formatting tags, a timestamp, a language
# code and a plain srt font color.
_PLAIN_CUE_TAG = re.compile(
    r"/?(?:[biucsv]|ruby|rt|lang|font)"
    r"|[0-9:.]+"
    r"|lang\s+[A-Za-z0-9-]{1,35}"
    r"""|font\s+color\s*=\s*(?:"[#\w]{1,20}"|'[#\w]{1,20}'|[#\w]{1,20})"""
)
_SPEAKER_PREFIX = re.compile(r"^([A-Za-z0-9][A-Za-z0-9 _.'-]{0,39}):\s+")
_NOTE_START = re.compile(r"NOTE(?:[ \t]|$)")


def _subtitle_blocks(text: str) -> list[list[str]]:
    """The blocks of a subtitle file, as a WebVTT parser collects them.

    A block ends at a blank line. A line holding --> is the timing line of
    the block it starts, or of the block whose first line it follows (that
    line is then the cue identifier); anywhere else it starts a new block,
    and so it does in the header, the first block when it starts with WEBVTT.
    """
    blocks: list[list[str]] = []
    block: list[str] = []
    arrow = False
    header = False
    for line in text.split("\n"):
        if not line.strip():
            if block:
                blocks.append(block)
            block, arrow, header = [], False, False
            continue
        if not blocks and not block and line.startswith("WEBVTT"):
            header = True
        if "-->" in line:
            if block and (header or arrow or len(block) > 1):
                blocks.append(block)
                block, header = [], False
            arrow = True
        block.append(line)
    if block:
        blocks.append(block)
    return blocks


def _cue_times(line: str, srt: bool) -> tuple[float, float, str] | None:
    """Start and end in seconds and the rest of the timing line, or None
    when a player would not read the times."""
    if srt:
        m = _SRT_TIMING.match(line)
        if not m:
            return None
        g = m.groups()
        start = _cue_seconds(g[0], g[1], g[2], g[3])
        end = _cue_seconds(g[4], g[5], g[6], g[7])
        return start, end, line[m.end():]
    m = _VTT_TIMING.match(line)
    if not m:
        return None
    stamps = []
    for first, second, third, ms in (m.groups()[:4], m.groups()[4:]):
        if third is None:
            # minutes:seconds, which needs two digits below 60 first
            if len(first) != 2 or int(first) > 59:
                return None
            hours, minutes, secs = "0", first, second
        else:
            hours, minutes, secs = first, second, third
        if int(minutes) > 59 or int(secs) > 59:
            return None
        stamps.append(_cue_seconds(hours, minutes, secs, ms))
    return stamps[0], stamps[1], line[m.end():]


def _cue_markup(text: str) -> tuple[str, list[str], str]:
    """Cue text as a player reads it: the text shown, the voice names, and
    the words inside tags, which are not shown. A < always opens a tag, which
    runs to the next > or, when there is none, to the end of the cue."""
    shown: list[str] = []
    voices: list[str] = []
    unshown: list[str] = []
    last = 0
    while True:
        start = text.find("<", last)
        if start < 0:
            break
        shown.append(text[last:start])
        end = text.find(">", start + 1)
        inner = text[start + 1:] if end < 0 else text[start + 1:end]
        voice = _VOICE_TAG.fullmatch(inner)
        if voice:
            voices.append(_collapse(voice.group(1)))
        elif not _PLAIN_CUE_TAG.fullmatch(inner):
            unshown.append(inner)
        if end < 0:
            last = len(text)
            break
        last = end + 1
    shown.append(text[last:])
    return "".join(shown), voices, " ".join(unshown)


def _cue_seconds(h: str | None, m: str, s: str, ms: str) -> float:
    hours = int(h) if h else 0
    return hours * 3600 + int(m) * 60 + int(s) + int(ms.ljust(3, "0")) / 1000.0


def _cue_style_warnings(css: str, out: _Out) -> None:
    """Warn about a rule in a subtitle style block that can hide cue text.
    White text is the usual color on a video, so it is not counted."""
    found, cut = _stylesheet_rules(css)
    if cut:
        out.warn(_NESTING_WARNING)
    for _key, selector, decls in found:
        style = _cascade(decls)
        own_bg = _own_background(decls)
        reasons = _own_reasons(style, {}, _norm_color(own_bg) if own_bg else None,
                               _font_size(16.0, style.get("font-size")))
        if [r for r in reasons if r != "white text on white"]:
            out.warn(f"subtitle style rule for '{selector[:60]}' may hide cue text and is "
                     "not applied; hidden-text flags may be incomplete")


def _parse_vtt(data: bytes, out: _Out, srt: bool = False) -> tuple[dict, list[Segment]]:
    """Cues of a WebVTT or srt file. Every other block (the header, a note,
    a style or region block, one a player cannot read) and every part of a
    cue a player does not show (its identifier, settings it does not know,
    the words inside its tags) come back as hidden text, never dropped."""
    text = decode_text(data, out)
    speakers: list[str] = []
    prev_start: float | None = None
    cue_no = 0
    for b, rows in enumerate(_subtitle_blocks(text), start=1):
        if b == 1 and rows[0].startswith("WEBVTT"):
            out.add("\n".join([rows[0][6:]] + rows[1:]), "header", hidden=True,
                    why="subtitle header, not shown", keep_newlines=True)
            continue
        if "-->" in rows[0]:
            time_idx = 0
        elif len(rows) > 1 and "-->" in rows[1]:
            time_idx = 1
        else:
            if _NOTE_START.match(rows[0]):
                out.add("\n".join(rows)[4:], "note", hidden=True,
                        why="subtitle note, not shown", keep_newlines=True)
            elif rows[0].strip() in ("STYLE", "REGION"):
                kind = rows[0].strip().lower()
                body = "\n".join(rows[1:])
                if kind == "style":
                    _cue_style_warnings(body, out)
                out.add(body, f"{kind} block", hidden=True,
                        why=f"subtitle {kind} block, not shown", keep_newlines=True)
            else:
                out.warn(f"block {b} is not a cue; its text is kept as hidden")
                out.add("\n".join(rows), f"block {b}", hidden=True,
                        why="subtitle block that is not a cue, not shown", keep_newlines=True)
            continue
        cue_no += 1
        times = _cue_times(rows[time_idx], srt)
        if times is None:
            out.warn(f"cue {cue_no} has times that do not parse")
            out.add("\n".join(rows), f"cue {cue_no}", hidden=True,
                    why="cue times do not parse, not shown", keep_newlines=True)
            continue
        start, end, rest = times
        if end < start:
            out.warn(f"cue {cue_no} ends before it starts")
        elif end == start:
            out.warn(f"cue {cue_no} ends the moment it starts")
        if prev_start is not None and start < prev_start:
            out.warn(f"cue {cue_no} is out of order")
        prev_start = start
        body, voices, markup = _cue_markup("\n".join(rows[time_idx + 1:]))
        if not voices:
            sm = _SPEAKER_PREFIX.match(body)
            if sm:
                voices = [sm.group(1).strip()]
        for speaker in voices:
            if speaker and speaker not in speakers:
                speakers.append(speaker)
        hh = int(start // 3600)
        mm = int(start % 3600 // 60)
        ss = int(start % 60)
        where = f"cue {hh:02d}:{mm:02d}:{ss:02d}"
        if end <= start:
            # A cue that ends before it starts is never on screen.
            out.add(body, where, hidden=True, why="cue ends before it starts, never shown",
                    keep_newlines=True)
        else:
            out.add(body, where, keep_newlines=True)
        if markup:
            out.add(markup, f"{where} markup", hidden=True, why="cue markup, not shown")
        if time_idx == 1:
            out.add(rows[0], f"{where} identifier", hidden=True, why="cue identifier, not shown")
        odd = " ".join(t for t in rest.split() if not _VTT_SETTING.fullmatch(t))
        if odd:
            out.add(odd, f"{where} settings", hidden=True, why="cue settings, not shown")
    meta: dict = {}
    if speakers:
        meta["speakers"] = speakers
    return meta, out.segments


# --- json ------------------------------------------------------------------


class _JsonBig(str):
    """An integer with more digits than Python reads as a number, kept as its digits."""


class _JsonPairs(list):
    """A json object as its (key, value) pairs in order, so a key given twice
    keeps both values."""


def _json_int(digits: str):
    try:
        return int(digits)
    except ValueError:
        return _JsonBig(digits)


def _json_walk(root, out: _Out) -> None:
    """Every string, key and over-long number of a json document, in order,
    with its path. A key is given once per distinct text, where it first
    appears (an array of records repeats its keys in every record). The walk
    is a loop, so no depth of nesting can overflow it."""
    seen_keys: set[str] = set()
    big: list[str] = []
    stack: list[tuple[object, str, bool]] = [(root, "$", False)]
    while stack:
        node, path, is_key = stack.pop()
        if is_key:
            if node not in seen_keys:
                seen_keys.add(node)
                out.add(node, f"{path} key")
        elif isinstance(node, _JsonBig):
            big.append(f"number at {path} has {len(node.lstrip('-'))} digits; kept as its digits")
            out.add(str(node), path)
        elif isinstance(node, str):
            out.add(node, path)
        elif isinstance(node, _JsonPairs):
            for k, v in reversed(node):
                stack.append((v, f"{path}.{k}", False))
                stack.append((k, f"{path}.{k}", True))
        elif isinstance(node, list):
            for i in range(len(node) - 1, -1, -1):
                stack.append((node[i], f"{path}[{i}]", False))
    for message in big:
        out.warn(message)


def _parse_json(data: bytes, out: _Out) -> tuple[dict, list[Segment]]:
    text = decode_text(data, out)
    meta: dict = {}
    dups: list[str] = []

    def _hook(pairs):
        seen = set()
        for k, _ in pairs:
            if k in seen and k not in dups:
                dups.append(k)
            seen.add(k)
        return _JsonPairs(pairs)

    try:
        parsed = json.loads(text, object_pairs_hook=_hook, parse_int=_json_int)
    except json.JSONDecodeError as e:
        found = _dc.recover_json_records(text)
        if found:
            path, recs = found
            out.warn(f"json does not parse at line {e.lineno} column {e.colno}: {e.msg}; it looks cut off: "
                     f"{len(recs)} complete records before the break were recovered from {path} and checked; "
                     f"what follows the break is left out of the checks")
            meta["recovered_records"] = len(recs)
            _check_json_records(path, recs, out)
        else:
            out.warn(f"json does not parse at line {e.lineno} column {e.colno}: {e.msg}")
        out.add(text, "raw")
        return meta, out.segments
    except RecursionError:
        out.warn("json nests too deep to read; kept as raw text")
        out.add(text, "raw")
        return meta, out.segments
    except ValueError as e:
        out.warn(f"json does not parse ({e}); kept as raw text")
        out.add(text, "raw")
        return meta, out.segments
    if dups:
        out.warn(f"duplicate keys in json: {', '.join(dups)}")
    if isinstance(parsed, _JsonPairs):
        kind = "object"
    elif isinstance(parsed, list):
        kind = "list"
    elif isinstance(parsed, _JsonBig) or (isinstance(parsed, (int, float)) and not isinstance(parsed, bool)):
        kind = "number"
    elif isinstance(parsed, str):
        kind = "string"
    elif isinstance(parsed, bool):
        kind = "boolean"
    elif parsed is None:
        kind = "null"
    else:
        kind = "other"
    meta["top_level_type"] = kind
    if isinstance(parsed, list) and not isinstance(parsed, _JsonPairs):
        meta["item_count"] = len(parsed)
    _json_walk(parsed, out)
    for path, recs, _cols in _dc.json_tables(_json_plain(parsed)):
        _check_json_records(path, [r for _, r in recs], out)
    return meta, out.segments


def _json_plain(node, depth: int = 0):
    """The parsed json as plain dicts and lists (a key given twice keeps its last value), for the value checks."""
    if depth > 40:
        return None
    if isinstance(node, _JsonPairs):
        return {str(k): _json_plain(v, depth + 1) for k, v in node}
    if isinstance(node, list):
        return [_json_plain(v, depth + 1) for v in node]
    if isinstance(node, _JsonBig):
        return str(node)
    return node


def _check_json_records(path: str, recs: list, out: _Out) -> None:
    """The table checks on an array of json objects: each finding names the record's path and field."""
    records = [(f"{path}[{i}]", r) for i, r in enumerate(recs[:_dc.MAX_RECORDS]) if isinstance(r, dict)]
    cols: list[str] = []
    seen: set[str] = set()
    for _, r in records:
        for k, v in r.items():
            if str(k) not in seen and not isinstance(v, (dict, list)):
                seen.add(str(k))
                cols.append(str(k))
    skipped = _dc.skipped_note(len(cols), sum(1 for r in recs if isinstance(r, dict)))
    if skipped:
        out.warn(f"{path}: {skipped}", pin=True)
    for message in _dc.check_records(records, cols, json_style=True, check_duplicates=True):
        out.warn(message)


# --- csv -------------------------------------------------------------------


_CSV_CANDIDATES = [",", ";", "\t", "|"]
_DATE_FORMATS = ["%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y", "%m/%d/%Y"]
_TOTAL_HEADERS = ("total", "sum", "balance")


def _is_real_date(value: str) -> bool:
    v = value.strip()
    for fmt in _DATE_FORMATS:
        try:
            datetime.strptime(v, fmt)
            return True
        except ValueError:
            continue
    return False


_DECIMAL_COMMA = re.compile(r"^-?\d+,\d{1,2}$")


def _as_float(value: str):
    """Read a number. One comma followed by one or two digits and no dot is
    a decimal comma (10,50 is 10.5); any other comma is a thousands separator.
    """
    v = value.strip()
    if _DECIMAL_COMMA.match(v):
        v = v.replace(",", ".")
    try:
        return float(v.replace(",", ""))
    except ValueError:
        return None


def _detect_delimiter(header_line: str) -> str:
    counts = {d: header_line.count(d) for d in _CSV_CANDIDATES}
    best = max(_CSV_CANDIDATES, key=lambda d: counts[d])
    return best if counts[best] > 0 else ","


def _row_segment_text(header: list[str], row: list[str]) -> str:
    pairs = [f"{h.strip()}={v.strip()}" for h, v in zip(header, row)]
    for i in range(len(header), len(row)):
        pairs.append(f"field{i + 1}={row[i].strip()}")
    return "; ".join(pairs)


def _check_csv_row(header: list[str], row: list[str], raw_line: str, n: int,
                   out: _Out, first_col_seen: dict, col_sums: dict) -> None:
    if len(row) != len(header):
        out.warn(f"row {n} has {len(row)} fields, the header has {len(header)}")
        other = [d for d in _CSV_CANDIDATES if d in raw_line and len(raw_line.split(d)) == len(header)]
        if other:
            out.warn(f"row {n} seems to use another delimiter than the header ({other[0]!r})")
    h0 = header[0].strip().lower() if header else ""
    if row and "id" in h0:
        key = row[0].strip()
        # A time series repeats each id on every reading: a repeat is a duplicate only on the same time as well.
        t = next((i for i, h in enumerate(header) if i and _dc.TIME_COLUMN.search(h.strip())), None)
        when = row[t].strip() if t is not None and t < len(row) else ""
        if key:
            if (key, when) in first_col_seen:
                same = f" on the same {header[t].strip()} {when}" if t is not None and when else ""
                out.warn(f"row {n} repeats id {key}{same} (first seen row {first_col_seen[(key, when)]})")
            else:
                first_col_seen[(key, when)] = n
    for i, h in enumerate(header):
        hl = h.strip().lower()
        if i < len(row) and row[i].strip() and "date" in hl:
            if not _is_real_date(row[i]):
                out.warn(f"row {n} has a date that is not real in column {h.strip()}: {row[i].strip()}")
        if i < len(row) and any(t in hl for t in _TOTAL_HEADERS):
            col_sums.setdefault(i, [0.0, 0])
            is_totals_row = bool(row) and "total" in row[0].strip().lower()
            if is_totals_row:
                total = _as_float(row[i])
                data_sum, data_rows = col_sums[i]
                if total is None:
                    out.warn(f"row {n} has a non-numeric value in totals column {h.strip()}")
                elif data_rows > 0 and round(total, 2) != round(data_sum, 2):
                    out.warn(
                        f"row {n} total {row[i].strip()} does not equal the sum "
                        f"{round(data_sum, 2)} of the other rows in column {h.strip()}"
                    )
            else:
                v = _as_float(row[i])
                if v is not None:
                    col_sums[i][0] += v
                    col_sums[i][1] += 1


_CSV_PROBE = "\x02probe\x02"


def _csv_row_is_closed(raw: list[str], row: list[str], delim: str) -> bool:
    """True when the lines a row was read from hold that one row and nothing open.

    A quote left open takes everything after it into its field, so a probe
    line is appended: a complete row leaves it standing as a record of its
    own, an open quote pulls it into the last field.
    """
    text = "\n".join(raw) + "\n" + _CSV_PROBE + "\n"
    try:
        return list(csv.reader(io.StringIO(text), delimiter=delim)) == [row, [_CSV_PROBE]]
    except csv.Error:
        return False


def _csv_header(line: str, delim: str, out: _Out) -> list[str]:
    """The header cells, each cut short so one long cell cannot drown every row."""
    try:
        header = next(csv.reader([line], delimiter=delim), [])
    except csv.Error:
        # A header field over the reader's size limit: split by delimiter instead.
        out.warn("header line could not be read as csv, split by delimiter instead")
        header = line.split(delim)
    if any(len(c) > MAX_HEADER_CHARS for c in header):
        out.warn(f"a header cell is longer than {MAX_HEADER_CHARS} characters and was cut")
        header = [c[:MAX_HEADER_CHARS] for c in header]
    return header


def _parse_csv(data: bytes, out: _Out) -> tuple[dict, list[Segment]]:
    text = decode_text(data, out)
    lines = text.split("\n")
    header_line = lines[0] if lines else ""
    delim = _detect_delimiter(header_line)
    header = _csv_header(header_line, delim, out)
    meta: dict = {"delimiter": delim, "header": header, "rows": 0}
    first_col_seen: dict = {}
    col_sums: dict = {}
    table: list[tuple[int, list[str]]] = []
    n = 0
    last_end = 0  # index in lines of the last line of the last row read
    fallback_from: int | None = None
    reader = csv.reader(io.StringIO("\n".join(lines[1:])), delimiter=delim)
    try:
        for row in reader:
            first = last_end + 1
            last_end = reader.line_num
            raw = lines[first:last_end + 1]
            if not any(r.strip() for r in raw):
                continue  # a blank line
            if any('"' in r for r in raw) and not _csv_row_is_closed(raw, row, delim):
                out.warn(f"row {n + 1} has a quote character left open; "
                         f"fell back to a line-by-line split from row {n + 1} on")
                fallback_from = first
                break
            n += 1
            out.add(_row_segment_text(header, row), f"row {n}")
            _check_csv_row(header, row, raw[0], n, out, first_col_seen, col_sums)
            if len(table) < _dc.MAX_RECORDS:
                table.append((n, row))
    except csv.Error as e:
        # A field over the reader's size limit. The rows from here on are
        # still shown, split by line instead of by csv rules.
        out.warn(f"row {n + 1} could not be read as csv ({e}); "
                 f"fell back to a line-by-line split from row {n + 1} on")
        fallback_from = last_end + 1
    if fallback_from is not None:
        for raw in lines[fallback_from:]:
            if not raw.strip():
                continue
            n += 1
            row = raw.split(delim)
            out.add(_row_segment_text(header, row), f"row {n}")
            _check_csv_row(header, row, raw, n, out, first_col_seen, col_sums)
            if len(table) < _dc.MAX_RECORDS:
                table.append((n, row))
    meta["rows"] = n
    _check_csv_table(header, table, out, n)
    return meta, out.segments


def _check_csv_table(header: list[str], table: list[tuple[int, list[str]]], out: _Out, n_rows: int = 0) -> None:
    """The checks that need the whole table: values per column, a closing total row, price times quantity.
    Only the first MAX_COLUMNS columns are checked, as in json, so a wide sheet reads as fast as a narrow one;
    what the bounds leave out is said in a warning the report lists as not checked."""
    width = len(header)
    skipped = _dc.skipped_note(width, max(n_rows, len(table)))
    if skipped:
        out.warn(skipped, pin=True)
    names = [h.strip() for h in header][:_dc.MAX_COLUMNS]
    table = [(n, row[:_dc.MAX_COLUMNS]) for n, row in table]
    records = [(f"row {n}", dict(zip(names, (c.strip() for c in row)))) for n, row in table
               if len(row) >= len(names) and (width <= len(names) or len(row) == len(names))]
    for message in _dc.check_records(records, names):
        out.warn(message)
    named_totals = [i for i, h in enumerate(names) if any(t in h.lower() for t in _TOTAL_HEADERS)]
    for message in _dc.closing_total(names, table, skip=named_totals):
        out.warn(message)
    for message in _dc.line_totals(names, [(f"row {n}", row) for n, row in table]):
        out.warn(message)


# --- ics -------------------------------------------------------------------


_ICS_DT_FORMATS = ["%Y%m%d", "%Y%m%dT%H%M%S", "%Y%m%dT%H%M%SZ", "%Y%m%dT%H%M"]


# Fallback zone names for hosts without a tz database installed (the
# zoneinfo lookup returns nothing there). The real database wins when it
# exists, this list only keeps the unknown TZID check working.
_COMMON_TIMEZONES = {
    "UTC", "GMT", "Etc/UTC",
    "Europe/London", "Europe/Tallinn", "Europe/Paris", "Europe/Berlin",
    "Europe/Madrid", "Europe/Rome", "Europe/Stockholm", "Europe/Helsinki",
    "Europe/Athens", "Europe/Istanbul", "Europe/Moscow", "Europe/Amsterdam",
    "Europe/Vienna", "Europe/Warsaw", "Europe/Dublin", "Europe/Lisbon",
    "America/New_York", "America/Chicago", "America/Denver",
    "America/Los_Angeles", "America/Toronto", "America/Vancouver",
    "America/Sao_Paulo", "America/Mexico_City", "America/Argentina/Buenos_Aires",
    "Asia/Tokyo", "Asia/Shanghai", "Asia/Hong_Kong", "Asia/Singapore",
    "Asia/Kolkata", "Asia/Dubai", "Asia/Jerusalem", "Asia/Seoul",
    "Australia/Sydney", "Australia/Melbourne", "Pacific/Auckland",
    "Africa/Cairo", "Africa/Johannesburg", "Africa/Lagos",
}


def _tz_names() -> set:
    try:
        names = set(available_timezones())
    except Exception:
        names = set()
    return names or _COMMON_TIMEZONES


def _is_ics_datetime(value: str) -> bool:
    v = value.strip()
    for fmt in _ICS_DT_FORMATS:
        try:
            datetime.strptime(v, fmt)
            return True
        except ValueError:
            continue
    return False


def _ics_datetime(value: str):
    v = value.strip()
    for fmt in _ICS_DT_FORMATS:
        try:
            return datetime.strptime(v, fmt)
        except ValueError:
            continue
    return None


# Properties whose value is a date, a number, a rule or an identifier. A
# value of theirs with no space in it is not text and is not reported.
_ICS_CODE_PROPS = frozenset({
    "DTSTART", "DTEND", "DTSTAMP", "DUE", "COMPLETED", "CREATED", "LAST-MODIFIED",
    "RECURRENCE-ID", "EXDATE", "RDATE", "TRIGGER", "DURATION", "SEQUENCE", "PRIORITY",
    "PERCENT-COMPLETE", "TZOFFSETFROM", "TZOFFSETTO", "TZID", "TZNAME", "TZURL",
    "VERSION", "CALSCALE", "METHOD", "STATUS", "TRANSP", "CLASS", "ACTION", "REPEAT",
    "RRULE", "EXRULE", "GEO", "UID", "URL", "ATTACH", "RELATED-TO", "FREEBUSY",
    "X-LIC-LOCATION", "REQUEST-STATUS",
})
# A value with no words in it: a number, true or false, a code in capitals.
_ICS_CODE_VALUE = re.compile(r"[-+]?[0-9]+|TRUE|FALSE|[A-Z0-9_-]{1,40}")
# The text of an event a calendar client shows.
_ICS_SHOWN = ("SUMMARY", "DESCRIPTION", "LOCATION")
_ICS_ONCE = ("SUMMARY", "DESCRIPTION", "LOCATION", "DTSTART", "DTEND", "ORGANIZER")
_ICS_TEXT = frozenset({"SUMMARY", "DESCRIPTION", "LOCATION", "COMMENT", "CONTACT",
                       "RESOURCES", "CATEGORIES"})
_ICS_ESCAPE = re.compile(r"\\([\\;,nN])")


class _IcsComp:
    """One component of a calendar file (VEVENT, VALARM, VTODO, ...)."""

    __slots__ = ("name", "props", "children", "closed")

    def __init__(self, name: str) -> None:
        self.name = name
        self.props: list[tuple[str, dict, str]] = []
        self.children: list["_IcsComp"] = []
        self.closed = True


def _ics_unescape(value: str) -> str:
    return _ICS_ESCAPE.sub(lambda m: "\n" if m.group(1) in "nN" else m.group(1), value)


def _split_unquoted(text: str, sep: str) -> list[str]:
    """text split on sep, except where sep sits inside double quotes."""
    if '"' not in text:
        return text.split(sep)
    pieces: list[str] = []
    buf: list[str] = []
    quote = False
    for c in text:
        if c == '"':
            quote = not quote
        if c == sep and not quote:
            pieces.append("".join(buf))
            buf = []
        else:
            buf.append(c)
    pieces.append("".join(buf))
    return pieces


def _ics_line(line: str) -> tuple[str, dict, str] | None:
    """Name, parameters and value of a content line, or None when it has no
    colon. A ; or : inside a quoted parameter value belongs to the value."""
    colon = line.find(":")
    if colon < 0:
        return None
    if '"' in line[:colon]:
        quote = False
        for i, c in enumerate(line):
            if c == '"':
                quote = not quote
            elif c == ":" and not quote:
                colon = i
                break
        else:
            return None
    head, value = line[:colon], line[colon + 1:]
    parts = _split_unquoted(head, ";")
    params = {}
    for p in parts[1:]:
        if "=" in p:
            k, v = p.split("=", 1)
            v = v.strip()
            if len(v) > 1 and v[0] == v[-1] == '"':
                v = v[1:-1]
            params[k.strip().upper()] = v
    return parts[0].strip().upper(), params, value


def _ics_components(text: str, out: _Out) -> _IcsComp:
    """The components of a calendar file as a tree under one root. An END
    closes the nearest open component of its name and every one opened
    inside it; a component never closed is marked so, with a warning. A line
    that does not parse is kept as hidden text."""
    root = _IcsComp("")
    stack = [root]
    open_names: dict[str, int] = {}
    loose = 0
    for line in text.split("\n"):
        if not line.strip():
            continue
        parsed = _ics_line(line)
        if parsed is None:
            loose += 1
            out.add(line, "calendar line", hidden=True,
                    why="calendar line that does not parse, not shown")
            continue
        name, params, value = parsed
        if name == "BEGIN":
            comp = _IcsComp(value.strip().upper())
            stack[-1].children.append(comp)
            stack.append(comp)
            open_names[comp.name] = open_names.get(comp.name, 0) + 1
            continue
        if name == "END":
            target = value.strip().upper()
            if not open_names.get(target):
                out.warn(f"END:{target} has no BEGIN:{target} before it")
                continue
            while True:
                comp = stack.pop()
                open_names[comp.name] -= 1
                if comp.name == target:
                    break
                comp.closed = False
                out.warn(f"{comp.name} is not closed before END:{target}; its text is kept as hidden")
            continue
        stack[-1].props.append((name, params, value))
    while len(stack) > 1:
        comp = stack.pop()
        comp.closed = False
        out.warn(f"{comp.name} is not closed at the end of the file; its text is kept as hidden")
    if loose:
        out.warn(f"{loose} calendar lines do not parse; kept as hidden")
    return root


def _ics_skip(name: str, params: dict, value: str) -> bool:
    """True for a value that holds no text: a date, a number, a code."""
    v = value.strip()
    if not v:
        return True
    if name in _ICS_CODE_PROPS and not re.search(r"\s", v) and len(v) <= 300:
        return True
    return len(v) <= 40 and _ICS_CODE_VALUE.fullmatch(v) is not None


def _ics_html(value: str, out: _Out) -> list[Segment]:
    """The segments of an html property such as X-ALT-DESC."""
    sub_out = _Out()
    _meta, segments = _parse_html(_ics_unescape(value).encode("utf-8"), sub_out)
    out.take_warnings(sub_out)
    return segments


def _letters(text: str) -> str:
    return re.sub(r"[^0-9a-z]+", "", text.lower())


def _ics_event(comp: _IcsComp, label: str, out: _Out, tz_names) -> dict:
    """Report the text of one event and return what goes in the meta."""
    counts: dict[str, int] = {}
    first: dict[str, tuple[dict, str]] = {}
    for name, params, value in comp.props:
        counts[name] = counts.get(name, 0) + 1
        first.setdefault(name, (params, value))

    def value_of(name: str) -> str:
        return first[name][1].strip() if name in first else ""

    ev = {"summary": _ics_unescape(value_of("SUMMARY")), "dtstart": value_of("DTSTART"),
          "dtend": value_of("DTEND"), "tzid": "", "location": _ics_unescape(value_of("LOCATION")),
          "organizer": value_of("ORGANIZER")}
    for name in ("DTSTART", "DTEND"):
        if name in first and first[name][0].get("TZID"):
            ev["tzid"] = first[name][0]["TZID"]
            break
    else:
        ev["tzid"] = value_of("TZID")
    if value_of("DESCRIPTION"):
        ev["description"] = _ics_unescape(value_of("DESCRIPTION"))
    for key in ("dtstart", "dtend"):
        if ev.get(key) and not _is_ics_datetime(ev[key]):
            out.warn(f"{label} has a {key.upper()} that is not a real date or time: {ev[key]}")
    d1 = _ics_datetime(ev["dtstart"])
    d2 = _ics_datetime(ev["dtend"])
    if (d1 and d2 and d2 < d1) or (not (d1 and d2) and _dc.raw_order_conflict(ev["dtstart"], ev["dtend"])):
        out.warn(f"{label} ends before it starts")  # read from the values even when the date in them is not real
    if ev["tzid"]:
        names = tz_names()
        if names and ev["tzid"] not in names:
            out.warn(f"{label} has an unknown TZID: {ev['tzid']}")
    for name in _ICS_ONCE:
        if counts.get(name, 0) > 1:
            out.warn(f"{label} gives {name} more than once; a calendar client shows only one")
    # A client shows X-ALT-DESC (html) or DESCRIPTION, not both. When they
    # say the same, the text is seen either way; otherwise neither is sure.
    alt = _ics_html(first["X-ALT-DESC"][1], _Out()) if "X-ALT-DESC" in first else None
    alt_agrees = alt is not None and _letters(" ".join(s.text for s in alt if not s.hidden)) \
        == _letters(_ics_unescape(value_of("DESCRIPTION")))
    unclosed = [] if comp.closed else ["event left unclosed, a calendar client may not show it"]
    for name, params, value in comp.props:
        reasons = list(unclosed)
        where = f"{label} {name.lower()}"
        if name in _ICS_SHOWN:
            if counts[name] > 1:
                reasons.append(f"{name} given more than once, a calendar client shows only one")
            if name == "DESCRIPTION" and alt is not None and not alt_agrees:
                reasons.append("DESCRIPTION, which some calendar clients replace with X-ALT-DESC")
            text = _ics_unescape(value)
        elif name in ("ATTENDEE", "ORGANIZER"):
            address = re.sub(r"(?i)^mailto:", "", value.strip())
            cn = params.get("CN", "").strip()
            text = f"{cn} <{address}>" if cn and address else (cn or address)
        elif name == "COMMENT":
            reasons.append("calendar comment, most calendar clients do not show it")
            text = _ics_unescape(value)
        elif name == "X-ALT-DESC":
            for seg in _ics_html(value, out):
                why = list(unclosed)
                if seg.hidden:
                    why.append(f"X-ALT-DESC html: {seg.why_hidden}")
                elif not alt_agrees:
                    why.append("X-ALT-DESC html description, shown only by some calendar clients")
                out.add(seg.text, f"{where} {seg.where}", hidden=bool(why), why="; ".join(why))
            continue
        elif _ics_skip(name, params, value):
            continue
        else:
            reasons.append(f"calendar property {name}, not shown")
            text = _ics_unescape(value)
        out.add(text, where, hidden=bool(reasons), why="; ".join(reasons))
    return {k: v for k, v in ev.items() if k != "description" or v}


def _ics_other(comp: _IcsComp, label: str, in_event: bool, out: _Out) -> None:
    """Report the text of a component that is not an event: the calendar
    itself, a to-do, an alarm. Calendar clients mostly do not show it."""
    for name, params, value in comp.props:
        if name.upper() == "ATTACH" and params.get("ENCODING", "").upper() == "BASE64":
            out.warn(f"{label} holds an attachment that is not read", keep=True)
            continue
        if _ics_skip(name, params, value):
            continue
        reasons = [] if comp.closed else [f"{comp.name} left unclosed, not shown"]
        if comp.name == "VALARM" and name in _ICS_TEXT:
            reasons.append("alarm text, many calendar clients do not show it")
        elif comp.name and name in _ICS_TEXT:
            reasons.append(f"{comp.name} text, many calendar clients do not show it")
        else:
            reasons.append(f"calendar property {name}, not shown")
        out.add(_ics_unescape(value), f"{label} {name.lower()}", hidden=True, why="; ".join(reasons))


def _parse_ics(data: bytes, out: _Out) -> tuple[dict, list[Segment]]:
    """Events of a calendar file. The summary, description, location and
    people of an event are shown text; every other value that holds words
    (a comment, an alarm, a to-do, a property a client does not show, an
    event left unclosed, a line that does not parse) comes back hidden."""
    text = decode_text(data, out)
    text = re.sub(r"\n[ \t]", "", text)
    root = _ics_components(text, out)
    meta: dict = {}
    events: list[dict] = []
    cache: list = []

    def tz_names():
        if not cache:
            cache.append(_tz_names())
        return cache[0]

    # Depth first, in file order, without recursion.
    stack: list[tuple[_IcsComp, str]] = [(root, "")]
    while stack:
        comp, event_label = stack.pop()
        if comp.name == "VEVENT":
            event_label = f"event {len(events) + 1}"
            events.append(_ics_event(comp, event_label, out, tz_names))
        else:
            short = comp.name[1:].lower() if comp.name.startswith("V") else comp.name.lower()
            label = f"{event_label} {short}" if event_label else (short or "calendar")
            _ics_other(comp, label, bool(event_label), out)
        for child in reversed(comp.children):
            stack.append((child, event_label))
    if events:
        meta["events"] = events
    return meta, out.segments


# --- eml -------------------------------------------------------------------


def _hdr(msg, name: str) -> str:
    """A header's value. One the mail parser cannot read (it raises on a
    lone quote) is given as written."""
    try:
        v = msg.get(name)
        return "" if v is None else str(v)
    except Exception:
        for key, raw in msg.raw_items():
            if key.lower() == name.lower():
                return str(raw).strip()
        return ""


def _filename(part) -> str:
    try:
        return part.get_filename() or ""
    except Exception:
        return ""


def _domain_of(value: str) -> str:
    _name, addr = parseaddr(value)
    if "@" in addr:
        return addr.rsplit("@", 1)[1].strip().lower()
    return ""


_ICS_ATTACHMENT_TYPES = {"text/calendar"}
_CSV_ATTACHMENT_TYPES = {"text/csv", "application/csv"}
_JSON_ATTACHMENT_TYPES = {"application/json"}
_MD_ATTACHMENT_TYPES = {"text/markdown"}
_VTT_ATTACHMENT_TYPES = {"text/vtt"}


def _attachment_format(fname: str, ctype: str) -> str:
    ext = Path(fname).suffix.lower()
    if ext in SUPPORTED_EXTENSIONS and ext != ".eml":
        return ext.lstrip(".")
    if ctype in _ICS_ATTACHMENT_TYPES:
        return "ics"
    if ctype in _CSV_ATTACHMENT_TYPES:
        return "csv"
    if ctype in _JSON_ATTACHMENT_TYPES:
        return "json"
    if ctype in _MD_ATTACHMENT_TYPES:
        return "md"
    if ctype in _VTT_ATTACHMENT_TYPES:
        return "vtt"
    if ctype.startswith("text/"):
        return "txt" if ctype != "text/html" else "html"
    return ""


_FORMAT_PARSERS = {}


def _parse_attachment(fname: str, ctype: str, payload: bytes, out: _Out,
                      doc_meta: dict, prefix: str = "") -> None:
    fmt = _attachment_format(fname, ctype)
    parser = _FORMAT_PARSERS.get(fmt)
    if not fmt or parser is None:
        out.warn(f"{prefix}attachment {fname} ({ctype}) is not read", keep=True)
        return
    sub_out = _Out()
    try:
        meta, segments = parser(payload, sub_out)
    except Exception:
        out.warn(f"{prefix}attachment {fname} did not parse", keep=True)
        return
    for seg in segments:
        out.add(seg.text, f"{prefix}attachment:{fname} {seg.where}",
                hidden=seg.hidden, why=seg.why_hidden)
    out.take_warnings(sub_out, f"{prefix}attachment:{fname} ")
    if fmt == "ics" and meta.get("events"):
        doc_meta.setdefault("events", []).extend(meta["events"])


def _defect_text(defect) -> str:
    """A mail parser defect in words: the first line of its description."""
    line = (type(defect).__doc__ or "").strip().split("\n")[0].strip().rstrip(".")
    line = line or type(defect).__name__
    return line[:1].lower() + line[1:]


def _report_defects(part, label: str, out: _Out) -> None:
    """Warn about every problem the mail parser noted in a part and in its headers."""
    for defect in getattr(part, "defects", ()):
        out.warn(f"mail structure problem in {label}: {_defect_text(defect)}")
    try:
        headers = part.items()
    except Exception:
        out.warn(f"the headers of {label} could not be read")
        return
    for name, value in headers:
        for defect in getattr(value, "defects", ()):
            out.warn(f"mail header {name} in {label} has a problem: {_defect_text(defect)}")


def _quote_breaks(text: str) -> str:
    """A mail body is read as running text: its hard-wrapped lines join into one line. A line that starts with `>` is
    somebody else's quoted words, so a line break between a quoted line and an unquoted one is kept (the others join
    as before): the reader can then tell which sentences are quoted."""
    runs: list[list[str]] = []
    quoted = None
    for ln in text.split("\n"):
        if not ln.strip():
            continue
        q = ln.lstrip().startswith(">")
        if q != quoted:
            runs.append([])
            quoted = q
        runs[-1].append(" ".join(ln.split()))  # every kind of white space is one space, as running text had it
    return "\n".join(" ".join(r) for r in runs)


def _part_text(part, label: str, out: _Out) -> str:
    """The text of a text part. When its charset is one Python does not
    know, or the bytes do not decode under it, the raw bytes are decoded as
    any text file is, with a warning, so the body is never lost."""
    charset = str(part.get_param("charset") or "")
    text = None
    try:
        text = str(part.get_content())
    except Exception:
        pass
    if text is not None and "\ufffd" not in text:
        return text
    try:
        raw = part.get_payload(decode=True) or b""
    except Exception:
        payload = part.get_payload()
        raw = payload.encode("utf-8", "replace") if isinstance(payload, str) else b""
    if text is None:
        out.warn(f"{label} has charset {charset or 'none'}, which is not known; "
                 "decoded from its bytes")
    else:
        out.warn(f"{label} does not decode as charset {charset or 'us-ascii'}; "
                 "decoded from its bytes")
    return decode_text(raw, out)


# A forwarded message inside a forwarded message is read as well, down to
# this many levels; one deeper comes back as hidden raw text.
_MAX_FORWARD_DEPTH = 5
_FORWARD_HEADERS = ("Subject", "From", "To", "Cc", "Date")


def _mail_walk(msg):
    """The parts of a message in order, depth first. A forwarded message
    (message/rfc822) is not entered: it is read as a message of its own."""
    stack = [msg]
    while stack:
        part = stack.pop()
        yield part
        if part.get_content_type() != "message/rfc822" and part.is_multipart():
            payload = part.get_payload()
            if isinstance(payload, list):
                stack.extend(reversed(payload))


def _forwarded_message(part):
    """The message inside a forwarded part (message/rfc822, or a .eml file
    attached under another type), or None when there is none."""
    payload = part.get_payload()
    if isinstance(payload, list):
        return payload[0] if payload else None
    raw = part.get_payload(decode=True)
    if raw is None and isinstance(payload, str):
        raw = payload.encode("utf-8", "replace")
    return BytesParser(policy=policy.default).parsebytes(raw) if raw else None


def _message_text(msg) -> str:
    """A message as raw text, for one nested too deep to read part by part."""
    for render in (lambda: msg.as_bytes().decode("utf-8", "replace"), lambda: msg.as_string()):
        try:
            return render()
        except Exception:
            continue
    return ""


def _read_forwarded(part, n: int, fname: str, prefix: str, depth: int, out: _Out,
                    meta: dict, attachments: list) -> None:
    """A forwarded message: its headers and its parts, read like the outer mail."""
    here = f"{prefix}part:{n} forwarded"
    try:
        inner = _forwarded_message(part)
    except Exception:
        inner = None
    if inner is None:
        out.warn(f"{prefix}part {n} is a forwarded message that could not be read", keep=True)
        return
    if fname or part.get_content_disposition() == "attachment":
        attachments.append({
            "name": fname or f"part-{n}",
            "content_type": part.get_content_type(),
            "size": len(_message_text(inner).encode("utf-8")),
        })
    if depth >= _MAX_FORWARD_DEPTH:
        out.warn(f"{prefix}part {n} is a forwarded message nested more than "
                 f"{_MAX_FORWARD_DEPTH} deep; kept as hidden raw text")
        out.add(_message_text(inner), f"{here} raw", hidden=True,
                why=f"forwarded message nested more than {_MAX_FORWARD_DEPTH} deep, kept as raw text")
        return
    info = {}
    for name in _FORWARD_HEADERS:
        value = _hdr(inner, name)
        if value:
            info[name.lower()] = value
            out.add(value, f"{here} header:{name}")
    meta.setdefault("forwarded", []).append(info)
    _read_mail_parts(inner, f"{here} ", depth + 1, out, meta, attachments)


def _read_mail_parts(msg, prefix: str, depth: int, out: _Out, meta: dict,
                     attachments: list) -> None:
    """Read every part of a message. prefix goes in front of every where and
    names the forwarded message the parts sit in; depth counts the forwarded
    messages around this one."""
    root_label = f"the message in {prefix.strip()}" if prefix else "the message"
    # A single-part message is its own only part, so the walk must not skip the root.
    parts = []
    for part in _mail_walk(msg):
        is_root = part is msg
        ctype = part.get_content_type()
        _report_defects(part, root_label if is_root else (
            f"a {ctype} part" if part.get_content_maintype() == "multipart"
            else f"{prefix}part {len(parts) + 1}"), out)
        if part.get_content_maintype() != "multipart":
            parts.append(part)
            continue
        where = f"{prefix}body" if is_root else f"{prefix}{ctype}"
        # Text before the first boundary and after the last one; a mail
        # client ignores it, so it is kept as hidden.
        for name in ("preamble", "epilogue"):
            extra = getattr(part, name, None)
            if isinstance(extra, str) and extra.strip():
                out.add(extra, f"{where} {name}", hidden=True, why=f"mime {name}, not shown")
        body = part.get_payload()
        if isinstance(body, str) and body.strip():
            # The declared boundary never shows up in the body, so the body
            # stayed one string. A mail client reads all of it as the part
            # before the first boundary and ignores it.
            out.warn(f"{'multipart body' if is_root else 'a ' + ctype + ' part'} has no boundary; "
                     "kept as hidden raw text")
            out.add(body, f"{where} raw", hidden=True,
                    why="multipart body with no boundary, not shown")
    for n, part in enumerate(parts, start=1):
        ctype = part.get_content_type()
        fname = _filename(part)
        if ctype == "message/rfc822" or Path(fname).suffix.lower() == ".eml":
            _read_forwarded(part, n, fname, prefix, depth, out, meta, attachments)
            continue
        try:
            payload = part.get_payload(decode=True) or b""
        except Exception:
            payload = b""
        disposition = (part.get_content_disposition() or "")
        is_attachment = disposition == "attachment" or (fname and ctype not in ("text/plain", "text/html"))
        if is_attachment:
            attachments.append({
                "name": fname or f"part-{n}",
                "content_type": ctype,
                "size": len(payload),
            })
            if fname or ctype.startswith("text/"):
                _parse_attachment(fname or f"part-{n}", ctype, payload, out, meta, prefix)
            else:
                out.warn(f"{prefix}attachment part-{n} ({ctype}) is not read", keep=True)
        elif ctype == "text/plain":
            out.add(_quote_breaks(_part_text(part, f"{prefix}part {n}", out)), f"{prefix}part:{n} text/plain",
                    keep_newlines=True)
        elif ctype == "text/html":
            body = _part_text(part, f"{prefix}part {n}", out)
            sub_out = _Out()
            sub_meta, segments = _parse_html(body.encode("utf-8"), sub_out)
            for seg in segments:
                out.add(seg.text, f"{prefix}part:{n} {seg.where}", hidden=seg.hidden,
                        why=seg.why_hidden)
            out.take_warnings(sub_out, f"{prefix}part:{n} ")
            for k in ("title", "links", "forms", "description"):
                if sub_meta.get(k) and (not depth or k not in meta):
                    meta[k] = sub_meta[k]
        else:
            out.warn(f"{prefix}part {n} has type {ctype} and is not read", keep=True)


def _parse_eml(data: bytes, out: _Out) -> tuple[dict, list[Segment]]:
    msg = BytesParser(policy=policy.default).parsebytes(data)
    meta: dict = {}
    subject = _hdr(msg, "Subject")
    from_ = _hdr(msg, "From")
    meta.update({
        "from": from_,
        "to": _hdr(msg, "To"),
        "cc": _hdr(msg, "Cc"),
        "reply_to": _hdr(msg, "Reply-To"),
        "return_path": _hdr(msg, "Return-Path"),
        "date": _hdr(msg, "Date"),
        "subject": subject,
        "message_id": _hdr(msg, "Message-ID"),
    })
    from_domain = _domain_of(from_)
    if from_domain:
        meta["from_domain"] = from_domain
    for key, header_name in (("reply_to", "reply_to"), ("return_path", "return_path")):
        dom = _domain_of(meta.get(key, ""))
        if dom:
            meta[f"{key}_domain"] = dom
            if from_domain and dom != from_domain:
                out.warn(f"{key.replace('_', '-')} domain {dom} differs from from domain {from_domain}")
    if meta["date"]:
        try:
            parsedate_to_datetime(meta["date"])
        except Exception:
            out.warn(f"date header does not parse: {meta['date']}")
    out.add(subject, "header:Subject")
    out.add(from_, "header:From")
    attachments: list[dict] = []
    _read_mail_parts(msg, "", 0, out, meta, attachments)
    if attachments:
        meta["attachments"] = attachments
    return meta, out.segments


_FORMAT_PARSERS.update({
    "html": lambda d, o: _parse_html(d, o),
    "htm": lambda d, o: _parse_html(d, o),
    "md": lambda d, o: _parse_md(d, o),
    "txt": lambda d, o: _parse_txt(d, o),
    "vtt": lambda d, o: _parse_vtt(d, o),
    "srt": lambda d, o: _parse_vtt(d, o, srt=True),
    "json": lambda d, o: _parse_json(d, o),
    "csv": lambda d, o: _parse_csv(d, o),
    "ics": lambda d, o: _parse_ics(d, o),
    "eml": lambda d, o: _parse_eml(d, o),
})


# --- entry points ----------------------------------------------------------


def _refused_doc(name: str, ext: str, reason: str, sha: str = "",
                 meta: dict | None = None, warnings: list[str] | None = None) -> ParsedDoc:
    return ParsedDoc(
        path_name=name,
        format=ext,
        ok=False,
        refused=reason,
        meta=dict(meta or {}),
        warnings=list(warnings or []),
        sha256=sha,
    )


def _clean_meta(meta: dict, out: _Out) -> dict:
    """meta with invisible Unicode taken out of every string in it, as in
    the text: what tag characters or variation selectors spell comes back as
    a hidden segment."""
    def clean(value, where: str):
        if isinstance(value, str):
            return out.clean(value, where)
        if isinstance(value, dict):
            return {k: clean(v, f"{where} {k}") for k, v in value.items()}
        if isinstance(value, list):
            return [clean(v, where) for v in value]
        return value
    return clean(meta, "meta")


def parse_bytes(name: str, data: bytes) -> ParsedDoc:
    base = Path(name).name
    ext = Path(base).suffix.lower()
    sha = hashlib.sha256(data).hexdigest()
    if not data:
        return _refused_doc(base, ext, "file is empty", sha)
    if not data.strip():
        return _refused_doc(base, ext, "no text found", sha)
    if ext == ".pdf":
        return _refused_doc(base, ext, "pdf is not supported yet", sha)
    if ext not in SUPPORTED_EXTENSIONS:
        return _refused_doc(base, ext, f"unsupported format {ext}", sha)
    # .htm is html under another spelling, so it reports the main format name.
    fmt = "html" if ext == ".htm" else ext.lstrip(".")
    out = _Out()
    try:
        parser = _FORMAT_PARSERS.get(fmt)
        if parser is None:
            return _refused_doc(base, ext, f"unsupported format {ext}", sha)
        meta, segments = parser(data, out)
    except Exception as e:  # never raise on bad content
        return _refused_doc(base, ext, f"parse failed: {type(e).__name__}", sha)
    meta = _clean_meta(meta, out)
    if out.cut:
        out.warn(out.cut_warning(), keep=True)
    if out.invisible:
        out.warn(f"removed {out.invisible} invisible characters (zero-width, bidirectional and similar controls)", keep=True)
    if not out.segments and not meta:
        out.warn("no text found in the file")
        return _refused_doc(base, ext, "no text found", sha, meta, out.warnings)
    return ParsedDoc(
        path_name=base,
        format=fmt,
        ok=True,
        meta=meta,
        segments=out.segments,
        warnings=out.warnings,
        sha256=sha,
    )


def parse_file(path: Path, max_bytes: int = 2_000_000) -> ParsedDoc:
    p = Path(path)
    base = p.name
    ext = p.suffix.lower()
    try:
        with p.open("rb") as f:
            data = f.read(max_bytes + 1)
    except OSError as e:
        return _refused_doc(base, ext, f"could not read file: {e.strerror or 'read error'}")
    if len(data) > max_bytes:
        return _refused_doc(base, ext, f"file is larger than {max_bytes} bytes")
    return parse_bytes(base, data)
