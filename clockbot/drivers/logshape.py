"""What a log line may look like when it leaves a driver: capped in length and count, secret-shaped words masked.

Both drivers that read logs (`DockerDriver.logs`, `SystemdDriver.logs`) end in `shape_lines`; there is no other way out.
The secret rule itself lives in `clockbot.secretshape` and is not repeated here.
"""
from __future__ import annotations

from clockbot import secretshape

TAIL_MAX = 500                    # most lines `logs(service, tail)` ever returns
LINE_CHARS = 2000                 # one line, after masking (the readings layer cuts at the same length)
WINDOW_MAX_LINES = 10_000         # the window read for a log reading: same caps as `FileLogTail`
WINDOW_MAX_BYTES = 1024 * 1024
_DELIMS = " \t\"'`,;(){}[]<>|"


def clamp_tail(tail) -> int:
    """`tail` as a whole number from 1 to `TAIL_MAX`; anything that is not a number reads as the cap."""
    if isinstance(tail, bool) or not isinstance(tail, int):
        return TAIL_MAX
    return max(1, min(tail, TAIL_MAX))


def cap_line(line: str) -> str:
    """`line` cut to `LINE_CHARS` at a word boundary when there is one in its last 64 characters (a word is never left
    half-cut when it could be a credential's front half); otherwise cut hard."""
    if len(line) <= LINE_CHARS:
        return line
    cut = line[:LINE_CHARS]
    for i in range(len(cut) - 1, LINE_CHARS - 65, -1):
        if cut[i] in _DELIMS:
            return cut[:i]
    return cut


def shape_lines(lines: list[str]) -> list[str]:
    """Every line masked (`secretshape.mask_lines`), then capped. Masking runs first on the whole line, so a secret that
    sits across the cap is masked whole before the cut."""
    return [cap_line(line) for line in secretshape.mask_lines(lines)]
