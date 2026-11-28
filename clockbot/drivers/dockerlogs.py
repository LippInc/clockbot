"""Docker's container log stream, in one home: the whole-buffer reader the legacy ops API uses and the incremental one the
Docker driver uses. This module imports the standard library only.

Without a TTY the stream is a series of frames: an 8-byte header (stream 0 stdin, 1 stdout or 2 stderr, three zero bytes,
the payload size as a big-endian 32-bit number) and the payload. With a TTY (`-t`) there are no frames: the bytes are the
terminal's output, lines ending in `\\r\\n`.
"""
from __future__ import annotations

from collections import deque

HEADER = 8
LINE_PRECAP_CHARS = 8192   # a line longer than this is cut (at a word boundary) before anything else looks at it


def demux_docker_logs(raw: bytes) -> list[str]:
    """Docker's log stream without a TTY: 8-byte frame headers (stream, 0, 0, 0, size big-endian).

    The legacy whole-buffer reader of the ops API; its behaviour is fixed (the driver uses `LogStreamParser`)."""
    out, i = [], 0
    if raw[:1] not in (b"\x00", b"\x01", b"\x02"):
        return raw.decode("utf-8", "replace").splitlines()
    while i + 8 <= len(raw):
        size = int.from_bytes(raw[i + 4:i + 8], "big")
        chunk = raw[i + 8:i + 8 + size]
        out.extend(chunk.decode("utf-8", "replace").splitlines())
        i += 8 + size
    return out


class LogStreamError(ValueError):
    """The bytes are not a Docker log stream (a frame header that is none, or a stream that ends inside a frame)."""


def _is_header(head: bytes) -> bool:
    return len(head) >= HEADER and head[0] in (0, 1, 2) and head[1:4] == b"\x00\x00\x00"


class LogStreamParser:
    """Reads Docker's log stream a chunk at a time, in whatever pieces the network gives it, and yields whole lines.

    A frame (or a header) split across two reads is joined. A line is joined across frames of the same stream, so stdout and
    stderr that interleave never mix: each stream has its own half-written line. The framed form and the raw TTY form are
    told apart by the first 8 bytes (a header is stream 0, 1 or 2 then three zero bytes: no text starts that way). A line
    longer than `LINE_PRECAP_CHARS` keeps its first part only. `feed` returns the lines the chunk completed, `close` the
    half-written ones, and raises `LogStreamError` for a stream that stops inside a frame or a header that is none."""

    def __init__(self) -> None:
        self._head = bytearray()            # the first bytes, until the form is known
        self._mode: str | None = None       # "framed" or "tty"
        self._hdr = bytearray()             # a header split across reads
        self._left = 0                      # payload bytes still due in the current frame
        self._stream = 1
        self._part: dict[int, bytearray] = {}
        self._over: dict[int, bool] = {}    # this stream's current line is past the keep limit
        self.bytes_read = 0

    def feed(self, chunk: bytes) -> list[str]:
        self.bytes_read += len(chunk)
        out: list[str] = []
        if self._mode is None:
            self._head += chunk
            if len(self._head) < HEADER:
                return out
            self._mode = "framed" if _is_header(self._head) else "tty"
            chunk, self._head = bytes(self._head), bytearray()
        if self._mode == "tty":
            self._text(1, chunk, out)
            return out
        view = memoryview(chunk)
        i = 0
        while i < len(view):
            if self._left == 0:
                need = HEADER - len(self._hdr)
                self._hdr += view[i:i + need]
                i += min(need, len(view) - i)
                if len(self._hdr) < HEADER:
                    break
                if not _is_header(self._hdr):
                    raise LogStreamError("the log stream has a frame header that is not one")
                self._stream = self._hdr[0]
                self._left = int.from_bytes(self._hdr[4:8], "big")
                self._hdr = bytearray()
                continue
            take = min(self._left, len(view) - i)
            self._text(self._stream, bytes(view[i:i + take]), out)
            self._left -= take
            i += take
        return out

    def close(self) -> list[str]:
        if self._mode == "framed" and (self._left or self._hdr):
            raise LogStreamError("the log stream ends inside a frame")
        out: list[str] = []
        if self._mode is None and self._head:
            self._text(1, bytes(self._head), out)    # under 8 bytes: it can only be text
        for stream in sorted(self._part):
            part = self._part[stream]
            if part:
                out.append(self._decode(part, self._over.pop(stream, False)))
            part.clear()
        return out

    def _text(self, stream: int, data: bytes, out: list[str]) -> None:
        part = self._part.setdefault(stream, bytearray())
        limit = LINE_PRECAP_CHARS * 4
        while True:
            nl = data.find(b"\n")
            piece = data if nl < 0 else data[:nl]
            room = limit - len(part)
            if len(piece) > room:
                piece = piece[:max(0, room)]
                self._over[stream] = True       # the rest of this line is thrown away as it comes
            part += piece
            if nl < 0:
                return
            out.append(self._decode(part, self._over.pop(stream, False)))
            part.clear()
            data = data[nl + 1:]
            if not data:
                return

    @staticmethod
    def _decode(part: bytearray, truncated: bool = False) -> str:
        text = bytes(part).decode("utf-8", "replace")
        if text.endswith("\r"):
            text = text[:-1]
        if truncated:
            text = _drop_last_word(text)      # a cut line always loses its last, maybe partial, word
        return precap(text)


_DELIMS = " \t\"\'`,;(){}[]<>|"


def _drop_last_word(text: str) -> str:
    for i in range(len(text) - 1, -1, -1):
        if text[i] in _DELIMS:
            return text[:i]
    return ""


def precap(line: str) -> str:
    """A line over `LINE_PRECAP_CHARS` cut at the last word boundary before it (a secret cut in half is not left behind)."""
    if len(line) <= LINE_PRECAP_CHARS:
        return line
    return _drop_last_word(line[:LINE_PRECAP_CHARS])


class Keeper:
    """The newest lines, bounded in count and in bytes. `dropped` is how many older lines no longer fit."""

    def __init__(self, max_lines: int, max_bytes: int) -> None:
        self.max_lines, self.max_bytes = max_lines, max_bytes
        self.lines: deque[str] = deque()
        self.size = 0
        self.dropped = 0

    def add(self, line: str) -> None:
        self.lines.append(line)
        self.size += len(line.encode("utf-8", "replace")) + 1
        while self.lines and (len(self.lines) > self.max_lines or (self.size > self.max_bytes and len(self.lines) > 1)):
            old = self.lines.popleft()
            self.size -= len(old.encode("utf-8", "replace")) + 1
            self.dropped += 1
        if self.size > self.max_bytes:               # one line alone over the byte cap (cannot happen under the pre-cap)
            self.dropped += len(self.lines)
            self.lines.clear()
            self.size = 0
