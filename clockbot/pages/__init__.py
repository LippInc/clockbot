"""Page delivery (contract section 3, amendment z9): the ops API keeps the pages.jsonl
record of truth; this package cleans a page and delivers a copy to the sink the owner's
setup file names (`page: {kind: file|ntfy|slack|webhook, ...}`). Wiring into the ops API
is not part of this package: a caller builds one sender with `make_sender` and awaits
`send(record)` per page."""
from __future__ import annotations

from .clean import (MESSAGE_MAX, MAX_LINES, LINE_MAX, TITLE_MAX, clean_page, clean_text,
                    cut_note_line)
from .record import PageRecord, SendResult
from .senders import make_sender

__all__ = [
    "MESSAGE_MAX", "MAX_LINES", "LINE_MAX", "TITLE_MAX",
    "PageRecord", "SendResult", "clean_page", "clean_text", "cut_note_line", "make_sender",
]
