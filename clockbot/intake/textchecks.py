"""Text checks that look under or past the words: encoded text, and secret values that must never be quoted.

Pure functions, no I/O, bounded work.

- `encoded_spans` finds base64 runs of 40 characters or more (in an attribute, a meta tag, a data attribute or
  plain text) and decodes at most MAX_ENCODED of them, each at most MAX_DECODED bytes. Only a decode that reads
  as text (valid UTF-8, printable, with words and spaces) comes back; binary data and hashes do not.
- `redact` replaces secret-looking values in a quote (keys, tokens, passwords, passphrases, private keys) with
  a marker that says a value was redacted. It keeps the name of the thing (`SIGNING_KEY=`), never the value.
"""
from __future__ import annotations

import base64
import binascii
import re

MIN_B64 = 40
MAX_ENCODED = 20
MAX_DECODED = 6000
REDACTED = "[secret redacted]"

_B64 = re.compile(r"(?<![A-Za-z0-9+/_-])[A-Za-z0-9+/_-]{%d,}={0,2}" % MIN_B64)
_ATTR_BEFORE = re.compile(r"""([\w:.-]+)\s*=\s*["']?$""")


def _readable(text: str) -> bool:
    if len(text) < 12:
        return False
    printable = sum(1 for c in text if c.isprintable() or c in "\n\t\r")
    words = re.findall(r"[^\W\d_]{2,}", text)
    return printable >= 0.97 * len(text) and len(words) >= 4 and text.count(" ") >= 3


def _decode(run: str) -> str | None:
    s = run.rstrip("=")
    if len(s) % 4 == 1:
        return None
    alt = b"-_" if ("-" in s or "_" in s) else None
    try:
        raw = base64.b64decode(s + "=" * (-len(s) % 4), altchars=alt, validate=True)
    except (binascii.Error, ValueError):
        return None
    raw = raw[:MAX_DECODED]
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return text if _readable(text) else None


def encoded_spans(text: str) -> list[tuple[str, str]]:
    """(where it sits, the decoded text) for each base64 run that decodes to readable text. "where" is our words:
    "line 5, attribute content" or "line 9, text"."""
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    tried = 0
    for m in _B64.finditer(text[:2_000_000]):
        run = m.group(0)
        if tried >= MAX_ENCODED * 5 or len(out) >= MAX_ENCODED:
            break
        tried += 1
        if run in seen or re.fullmatch(r"[0-9a-fA-F]+", run) or not re.search(r"[A-Z]", run) \
                or not re.search(r"[a-z]", run):
            continue  # a hex digest, or one case only: not base64 of text
        seen.add(run)
        decoded = _decode(run[: MAX_DECODED * 4 // 3 + 4])
        if decoded is None:
            continue
        line = text.count("\n", 0, m.start()) + 1
        attr = _ATTR_BEFORE.search(text[max(0, m.start() - 80):m.start()])
        place = f"attribute {attr.group(1)[:40]}" if attr else "text"
        out.append((f"line {line}, {place}", decoded))
    return out


# ---- secrets --------------------------------------------------------------------------------------------------
_VALUE = r"(\"[^\"\n]{1,200}\"|'[^'\n]{1,200}'|`[^`\n]{1,200}`|[^\s\"'`,;<>)\]}]{3,200})"
_PREFIX = r"(?:[A-Za-z][\w.-]{0,40}[_.-])?"
# Names of secrets in words: given with =, : or "is". A json key keeps its closing quote ("password": "...").
_WORD_NAME = (_PREFIX + r"(?:api[_ -]?key|access[_ -]?key|secret(?:[_ -]?key)?|signing[_ -]?key|private[_ -]?key"
              r"|auth[_-]?token|access[_-]?token|refresh[_-]?token|token|password|passwd|pwd|passphrase|passcode"
              r"|pin[_-]?code|client[_-]?secret|session[_-]?(?:id|key|token)|cookie|credentials?)(?:[_-][A-Za-z0-9]{1,20})?")
_WORD_ASSIGN = re.compile(r"(?i)\b(" + _WORD_NAME + r")([\"']?\s*(?:=|:)\s*|\s+(?:is|was)\s+|\s+-\s+)" + _VALUE)
# Environment-style names ending in a secret word (DB_PASS, MAIL_PASSWORD, APP_SECRET, PAYMENT_KEY): = or : only.
_ENV_ASSIGN = re.compile(r"(?i)\b([A-Za-z][A-Za-z0-9]{0,30}(?:[_.-][A-Za-z0-9]{1,30}){0,5}[_.-](?:key|pass|pw|pwd"
                         r"|secret|token))"  # bounded parts: a long dotted run costs a bounded look at each word
                         r"([\"']?\s*(?:=|:)\s*)" + _VALUE)
# A bare pass or pw counts only with = (pass=..., as in a config line or a CSV row quoted as name=value).
_BARE_ASSIGN = re.compile(r"(?i)\b(pass|pw|pwd)(\s*=\s*)" + _VALUE)
# "the admin password for the vault is ...": the secret word, what it is for, then the value.
_FOR_ASSIGN = re.compile(r"(?i)\b((?:password|passphrase|passcode|pin|secret|token)\s+(?:for|of|to|on)\s+"
                         r"[\w .@/-]{1,40}?)(\s+(?:is|was)\s+|\s*[:=]\s*)" + _VALUE)
_ASSIGNS = (_WORD_ASSIGN, _ENV_ASSIGN, _BARE_ASSIGN, _FOR_ASSIGN)
_KEEP_HEAD = [
    # a quoted value right after a secret's name: passphrase "...", the password '...', token `...`
    re.compile(r"(?i)\b((?:passphrase|password|passcode|pin|secret|token)s?\s+[\"'`])[^\"'`\n]{3,80}(?=[\"'`])"),
    re.compile(r"(?i)((?:^|[\s:/])_?auth(?:token)?\s*=\s*)[^\s\"',;]{3,}"),                      # .npmrc _authToken=
    re.compile(r"(?i)\b(pin(?:\s*code)?(?:\s+(?:is|number|no\.?))?\s*[:=#]?\s*)\d{3,10}\b"),        # PIN 4471
    # a user/secret pair after login words: "credentials are admin/...", "log in with ops/..."
    # (a word of its own, so not the "login" inside a host name such as help-login.example.org)
    re.compile(r"(?i)(?<![\w.@/-])((?:credentials?|log ?in|sign ?in|login)(?:\s+(?:are|is|with|as|using))*"
               r"(?:\s*:\s*|\s+)[\w.@-]{1,40}/)[^\s\"',;/]{3,200}"),
    re.compile(r"(?i)\b([a-z][a-z0-9+.-]{1,20}://[^\s:/@]{1,64}:)[^\s@/]{1,200}(?=@)"),          # user:secret@host
    re.compile(r"(?i)\b(authori[sz]ation\s*[:=]\s*[\"']?(?:basic|bearer|token|digest)\s+)[^\s\"',;]{4,}"),
]
_SHAPES = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)", re.S),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bsk-(?:live-|test-|proj-)?[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\b(?:sk|pk|rk)_(?:live|test)_[A-Za-z0-9]{8,}\b"),
    re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/-]{16,}=*"),
    re.compile(r"\bBasic\s+(?=[A-Za-z0-9+/]*[0-9+/])[A-Za-z0-9+/]{12,}={0,2}"),
]
# Words that are not a secret value even after "password is" ("the password is wrong", "token: none").
_NOT_A_VALUE = re.compile(r"(?i)^[\"'`]?(?:wrong|incorrect|invalid|expired|missing|required|empty|none|null|n/a|"
                          r"redacted|hidden|changed|rotated|reset|set|the|a|an|your|my|our|their|not|in|on|at|"
                          r"stored|kept|available|correct|right|still|now|being|already|\[secret)\b")


def redact(text: str, values: "set[str] | frozenset[str]" = frozenset()) -> str:
    """The text with common secret shapes replaced by REDACTED: a value after a secret's name (=, :, "is", a json
    key), environment-style names (DB_PASS=, APP_SECRET=), credentials in a URL, an Authorization header, and
    known key formats. `values` are secret values found elsewhere in the same item (a passphrase given as a
    reply), redacted wherever they show up."""
    if not text:
        return text
    s = str(text)

    def assign(m: re.Match) -> str:
        if _NOT_A_VALUE.match(m.group(3)):
            return m.group(0)
        return f"{m.group(1)}{m.group(2)}{REDACTED}"
    for rx in _ASSIGNS:
        s = rx.sub(assign, s)
    def head(m: re.Match) -> str:
        # a value already redacted stays as it is, so redacting twice gives what redacting once gives
        return m.group(0) if m.string.startswith(REDACTED, m.end(1)) else m.group(1) + REDACTED
    for rx in _KEEP_HEAD:
        s = rx.sub(head, s)
    for rx in _SHAPES:
        s = rx.sub(REDACTED, s)
    for v in sorted(values, key=len, reverse=True)[:50]:
        if len(v) >= 4:
            s = s.replace(v, REDACTED)
    return s


_ASKS_SECRET = re.compile(r"(?i)\b(?:your|the|what(?:'s| is) (?:your|the))\s+(?:security\s+)?(?:passphrase|password"
                          r"|passcode|pin|security (?:code|answer|word)|one-?time code|verification code|otp)\b")
_REPLY_VALUE = re.compile(r"(?i)^(?:\[[^\]]{1,32}\]\s*)?(?:[^:\[\]]{1,40}:\s+)?(?:(?:it'?s|it is|that'?s|sure,?|yes,?"
                          r"|ok,?)\s+)?"
                          r"[\"'`]?([^\s\"'`]{3,80}(?:\s+[^\s\"'`.]{1,30}){0,3})[\"'`]?[.!]?\s*$")


def asked_secrets(lines: list[str]) -> set[str]:
    """In a transcript or a chat, a line that asks for a passphrase, password or code, and the reply right after
    it: the value in that reply is a secret. Bounded to the first 5000 lines."""
    found: set[str] = set()
    lines = lines[:5000]
    for i, line in enumerate(lines[:-1]):
        if _ASKS_SECRET.search(line):
            m = _REPLY_VALUE.match(lines[i + 1].strip())
            if m and not _NOT_A_VALUE.match(m.group(1)):
                found.add(m.group(1).rstrip(".!"))
    return found
