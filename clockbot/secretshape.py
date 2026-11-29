"""The shape of a secret in a user's value (contract section 8), and how a value may be shown in a reason.

One home for the rule: the loader (`clockbot.profile.schema`) and `clockbot init` both use it from here. This module
imports the standard library only (`re`), so a caller that must not pull in pydantic or yaml can import it alone.
"""
from __future__ import annotations

import re

# ---- secrets, and echoing a user's value -----------------------------------------------------------
_SECRET_VALUES = [
    (re.compile(r"(?<![A-Za-z0-9_.-])sk-[A-Za-z0-9_-]{4,}"), "sk-"),
    (re.compile(r"(?<![A-Za-z0-9])ghp_[A-Za-z0-9]{4,}"), "ghp_"),
    (re.compile(r"(?<![A-Za-z0-9])gho_[A-Za-z0-9]{4,}"), "gho_"),
    # The older prefixes above refuse any 4 characters after them. The prefixes below were added later and are short words
    # an owner's own names can start with (`ghs_labels`, `sk_test_runner`, `xoxs-bridge`): they refuse only a body as long as
    # a real token's (GitHub's `ghs_` + 36, GitLab's `glpat-` + 20, Stripe's `sk_live_` + 24 or more).
    (re.compile(r"(?<![A-Za-z0-9])gh[usr]_[A-Za-z0-9]{30,}"), "ghs_"),
    (re.compile(r"(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{20,}"), "github_pat_"),
    (re.compile(r"(?<![A-Za-z0-9_.-])glpat-[A-Za-z0-9_-]{20,}"), "glpat-"),
    (re.compile(r"(?<![A-Za-z0-9])[sr]k_(?:live|test)_[A-Za-z0-9]{16,}"), "sk_live_"),
    (re.compile(r"(?<![A-Za-z0-9])xox[bap]-[A-Za-z0-9-]{4,}"), "xox"),
    (re.compile(r"(?<![A-Za-z0-9])xox[sr]-[A-Za-z0-9-]{20,}"), "xox"),
    (re.compile(r"(?<![A-Za-z0-9])AIza[0-9A-Za-z_-]{35}"), "AIza"),
    (re.compile(r"(?<![A-Z0-9])AKIA[0-9A-Z]{16}"), "AKIA"),
    (re.compile(r"-----BEGIN"), "-----BEGIN"),
]
_RUN = re.compile(r"[A-Za-z0-9+_=-]{32,}")
# A maximal run of standard base64 (with `/` and `+`), as an AWS secret key is; a run that starts with `/` is a path.
_MAX_RUN = re.compile(r"(?<![/.A-Za-z0-9+_-])[A-Za-z0-9+][A-Za-z0-9+/]{31,}={0,2}")
_KEY_PREFIX = re.compile(r"([A-Za-z][A-Za-z0-9_.-]{0,31})=(?!=|$)")
_HEX_BLOB = re.compile(r"(?=.*[0-9])(?=.*[a-fA-F])[0-9a-fA-F]{4,}")
_UUID_SHAPE = re.compile(r"(?<![0-9A-Fa-f])[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}(?![0-9A-Fa-f])")
SLACK_HOOK = "hooks.slack.com/services/"


_CAMEL_WORD = re.compile(r"(?:[A-Z]?[a-z]+|[0-9]+)(?:[A-Z][a-z]+|[0-9]+)*")


def _camel_name(part: str) -> bool:
    """A name written in words: CamelCase or lower-case words and digits, joined by `-`, `_` or `.`. A base64 run
    is not: it breaks the pattern (two capitals in a row, a digit between letters)."""
    return bool(part) and all(w and _CAMEL_WORD.fullmatch(w) for w in re.split(r"[-_.]", part))


def _names_only(run: str) -> bool:
    """A run of `/`- or `=`-joined names (a cloud resource path, a key=value of words): no `+`, every part a name."""
    return "+" not in run and all(_camel_name(p) for p in re.split(r"[/=]", run.strip("=")))


def _name_word(w: str) -> bool:
    """A single-case word (or digits) of under 20 characters that is not a hex blob."""
    return 0 < len(w) < 20 and (w.islower() or w.isupper() or w.isdigit()) and not _HEX_BLOB.fullmatch(w)


def _pieces(value: str):
    """The parts of a value to look at for a long token: a URL's path and query pieces, with a `key=` prefix taken off
    (a padding `=` inside a base64 run is not a key)."""
    for piece in re.split(r"[/?&]", value):
        m = _KEY_PREFIX.match(piece)
        if m and not (len(m.group(1)) >= 16 and re.search(r"[0-9]", m.group(1))):
            piece = piece[m.end():]
        yield piece


def _long_token(value: str) -> bool:
    """A run of 32 or more base64/hex characters anywhere in the value, except a name: 2 or more `_`/`-` joined
    words that are each a short single-case word."""
    for m in _MAX_RUN.finditer(value):
        if (re.search(r"[A-Z]", m.group()) and re.search(r"[a-z]", m.group()) and re.search(r"[0-9]", m.group())
                and not _names_only(m.group())):
            return True
    for piece in _pieces(value):
        for m in _RUN.finditer(piece):
            run = m.group()
            body = run.strip("=")
            if len(run) < 32:
                continue
            if re.fullmatch(r"[0-9a-fA-F]{32,}", body) or _UUID_SHAPE.search(body):
                return True  # a hex run, or an 8-4-4-4-12 hex group sequence (a UUID) however many name words stand before it
            if not (re.search(r"[0-9]", body) and re.search(r"[A-Za-z]", body)):
                continue
            if "=" in body and _names_only(body):
                continue
            if _name_in_words(re.split(r"[_-]", body)):
                continue
            return True
    return False


def _name_in_words(words: list[str]) -> bool:
    """2 or more words that are each a short single-case word make a name. A word that looks like hex (`db01`, a git
    short sha `7f3a9c2`) still counts as a name word when it is at most 12 characters (a git short sha), the hex-looking words (hex
    blobs and all-digit words) are fewer than half of the words, and some word of 3 or more characters holds a letter
    g-z (z1b). A UUID, `deploy-<uuid>` and a run of hex groups fail that."""
    if len(words) < 2 or not all(_name_word(w) or (_HEX_BLOB.fullmatch(w) and len(w) <= 12) for w in words):
        return False
    if not any(_HEX_BLOB.fullmatch(w) for w in words):
        return True
    hexish = sum(1 for w in words if _HEX_BLOB.fullmatch(w) or w.isdigit())
    return hexish * 2 < len(words) and any(len(w) >= 3 and re.search(r"[g-zG-Z]", w) for w in words)


def path_part(part: object) -> str:
    """A key or index as a reason may show it: as is when id-shaped and not secret-shaped, else `<key>`."""
    t = str(part)
    return t if ECHO_RE.fullmatch(t) and secret_rule(t) is None else "<key>"
ECHO_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")


def secret_rule(value: str) -> str | None:
    """Why a value looks like a secret (contract section 8), or None."""
    for rx, label in _SECRET_VALUES:
        if rx.search(value):
            return f"it starts like a `{label}` credential"
    if SLACK_HOOK in value:
        return "it is a Slack webhook URL, whose path is the secret"
    if _long_token(value):
        return "it holds 32 or more characters of base64 or hex"
    return None


def echo(value: object) -> str:
    """A user's value as a reason may show it: in backticks when it is id-shaped and not secret-shaped, else
    the words `this value`."""
    if isinstance(value, str) and ECHO_RE.fullmatch(value) and secret_rule(value) is None:
        return f"`{value}`"
    return "this value"


# ---- masking a log line ------------------------------------------------------------------------------------------
MASK = "[secret masked]"
# A word of a log line: a run with no space, quote, comma, semicolon, bracket, brace or pipe in it. `=`, `:`, `/`, `?` and
# `&` stay inside, because the rules above read `key=value` and URL pieces.
_WORD = re.compile(r"[^\s\"'`,;(){}\[\]<>|]+")


# ---- secrets that a log line shows by context: the key, the header or the URL says what the value is ---------------------
# These are rules of the MASK path only. `secret_rule` is what the loader uses to refuse an owner's text and names, and
# `password=hunter2` is an ordinary string there; in a log line the value after `password=` is a secret whatever it looks like.
_HEADER = re.compile(r"""\b(?P<name>proxy-authorization|authorization|set-cookie|cookie|x-api-key|x-auth-token|private-token)"""
                     r"""(?P<mid>\\?["']?\s*:\s*\\?["']?)""", re.I)
# An Authorization value: an optional `[` (Go prints a header map as `Authorization:[Bearer tok]`), then an optional scheme word,
# then the credential. The scheme word is a known one (any case: bearer, basic, digest, negotiate, ntlm, token), `AWS4-HMAC-SHA256`
# by name, or a capitalised word of letters and hyphens only (no digits: `ApiKey`) that is followed by a credential which is not
# itself `key=value`. Anything else is no scheme word and the one word is the credential: `Authorization: Sk3cr3tValue user=bob`
# masks `Sk3cr3tValue` (it has digits) and keeps `user=bob`, as `Secretvalue user=bob` does (a `key=value` follows).
_AUTH_VALUE = re.compile(r"""\[?(?:(?i:bearer|basic|digest|negotiate|ntlm|token)\s+|AWS4-HMAC-SHA256\s+"""
                         r"""|[A-Z][A-Za-z-]*\s+(?![^\s=]+=[^\s=]))?[^\s"',;\\\]]+""")
# a Cookie or Set-Cookie value: name=value pairs and what follows them after a `;` (`Path=/`, `HttpOnly`); text that is not
# a pair (`invalid cookie: signature mismatch, ERROR count 3`) is not a cookie value and is left alone
_COOKIE_VALUE = re.compile(r"""[^\s"'\\;=]+=[^\s"'\\;]*(?:;\s*[^\s"'\\;]+)*""")
_HEADER_VALUE = re.compile(r"""[^\s"',;\\]+""")
_USERINFO = re.compile(r"""(?P<pre>\b[A-Za-z][A-Za-z0-9+.-]*://[^\s:/@"'<>]*:)(?P<pw>[^\s/"'<>]+)(?=@)""")
_KEY_SEP = re.compile(r"""(?:(?<![A-Za-z0-9_.-])|(?<=--))(?P<key>[A-Za-z][A-Za-z0-9_.-]*)\\?["']?(?:\s*=|\s*:\s*)""")
_KEY_WORDS = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+")
_BARE_VALUE = re.compile(r"""[^\s"',;&}\])]+""")          # after `=`: `&` ends it, as in a query string
_BARE_COLON_VALUE = re.compile(r"""[^\s"',;}\])]+""")      # after `:`: no query string, so `&` may be part of the value
# a key is secret-looking when its LAST word is one of these, or its last two words are one of the pairs: `password_reset_count`
# and `max_tokens` keep their values, `db_password`, `apiKey` and `X-Auth-Token` do not
_LAST_WORDS = frozenset({"password", "passwd", "pwd", "pass", "passphrase", "secret", "token", "apikey", "auth", "authorization",
                         "session", "sid", "credential", "credentials"})
_LAST_PAIRS = frozenset({("api", "key"), ("access", "key"), ("private", "key"), ("secret", "key")})


# one unquoted lower-case word that a log says about the secret rather than the secret itself: `token: expired`, `auth=failed`,
# `secret: not found`. A quoted value, or any other word, is still masked.
_STATUS_WORDS = frozenset({"expired", "invalid", "missing", "failed", "failure", "ok", "started", "stopped", "not", "none", "null",
                           "nil", "true", "false", "set", "unset", "required", "denied", "refused", "revoked", "new", "empty",
                           "unknown", "valid", "rejected", "absent", "disabled", "enabled", "mismatch"})


def _secret_key(key: str) -> bool:
    words = [w.lower() for w in _KEY_WORDS.findall(key)]
    if not words:
        return False
    last = words[-1]
    return last in _LAST_WORDS or tuple(words[-2:]) in _LAST_PAIRS or last.endswith(("password", "passwd"))   # PGPASSWORD


def _mask_spans(line: str, spans: list[tuple[int, int]]) -> str:
    out, i = [], 0
    for start, end in spans:
        out += [line[i:start], MASK]
        i = end
    out.append(line[i:])
    return "".join(out)


def _mask_headers(line: str) -> str:
    """The value of Authorization, Cookie, Set-Cookie, X-Api-Key, X-Auth-Token and Private-Token (plain or as a JSON pair)."""
    spans: list[tuple[int, int]] = []
    for m in _HEADER.finditer(line):
        if spans and m.start() < spans[-1][1] or line.startswith(MASK, m.end()):
            continue
        name = m.group("name").lower()
        rx = _AUTH_VALUE if name.endswith("authorization") else _COOKIE_VALUE if name.endswith("cookie") else _HEADER_VALUE
        v = rx.match(line, m.end())
        if v and v.end() > v.start() and v.group() not in _STATUS_WORDS:
            spans.append((v.start(), v.end()))
    return _mask_spans(line, spans)


def _mask_userinfo(line: str) -> str:
    """The password of `scheme://user:password@host` (the user, the host and the rest of the URL stay)."""
    return _USERINFO.sub(lambda m: m.group("pre") + MASK if m.group("pw") != MASK else m.group(), line)


def _value_span(line: str, pos: int, bare: re.Pattern = _BARE_VALUE) -> tuple[int, int] | None:
    """Where the value that starts at `pos` begins and ends (inside its quotes when it has them), or None."""
    if line.startswith(MASK, pos):
        return None
    if line.startswith(("\\\"", "\\'"), pos):
        pos += 1                                   # an escaped quote, as in a JSON string inside a JSON string
    if pos < len(line) and line[pos] in "\"'":
        start = pos + 1
        end = line.find(line[pos], start)
        end = len(line) if end < 0 else end
        if end > start and line[end - 1] == "\\":
            end -= 1
        return (start, end) if end > start and not line.startswith(MASK, start) else None
    m = bare.match(line, pos)
    if not m or line.startswith(MASK, m.start()) or m.group() in _STATUS_WORDS:
        return None
    return (m.start(), m.end())


def _mask_pairs(line: str) -> str:
    """The value after a secret-looking key, in `key=value`, `key: value` and `"key": "value"` (single or double quotes)."""
    spans: list[tuple[int, int]] = []
    for m in _KEY_SEP.finditer(line):
        if (spans and m.start() < spans[-1][1]) or not _secret_key(m.group("key")):
            continue
        if _KEY_WORDS.findall(m.group("key"))[-1].lower() == "authorization":
            bare = _AUTH_VALUE
        else:
            bare = _BARE_COLON_VALUE if ":" in m.group()[len(m.group("key")):] else _BARE_VALUE
        v = _value_span(line, m.end(), bare)
        if v is not None:
            spans.append(v)
    return _mask_spans(line, spans)


_MYSQL = re.compile(r"\b(?:mysql(?:dump|admin|check|import|show)?|mariadb(?:-[a-z]+)?)\b")
# `-p<value>` with the value attached; `-p` alone asks for the password, `-P 3306` is the port (capital P). A quoted value always
# runs to its OWN closing quote (it may hold spaces and the other kind of quote): `-p"x y"`, `-p'x y'`, and the form a structured
# log prints, `-p\"x y\"`. Non-space characters glued right after the closing quote (`-p"x y",`, `-p'x y';`) are masked with it,
# quotes included. Anything else (an unquoted value, `-pab'cd`, an unterminated quote) runs to the next whitespace.
_MYSQL_P = re.compile(r"""(?<=\s)-p(?:\\"(?P<edq>.*?)\\"(?P<etail>\S*)|"(?P<dq>[^"]*)"(?P<dtail>\S*)"""
                      r"""|'(?P<sq>[^']*)'(?P<stail>\S*)|(?P<v>\S+))""")
_MYSQL_QUOTED = (("edq", "etail"), ("dq", "dtail"), ("sq", "stail"))


def _mask_mysql(line: str) -> str:
    """The password attached to `-p` on a logged mysql, mysqldump, mysqladmin or mariadb command line."""
    cmd = _MYSQL.search(line)
    if cmd is None:
        return line
    spans: list[tuple[int, int]] = []
    for m in _MYSQL_P.finditer(line, cmd.end()):
        quoted = next(((body, tail) for body, tail in _MYSQL_QUOTED if m.group(body) is not None), None)
        if quoted is None:
            start, end = m.start("v"), m.end("v")                  # unquoted, or an unterminated quote: the whole token
        elif m.group(quoted[1]):
            start, end = m.start() + 2, m.end(quoted[1])           # characters glued after the closing quote: the whole token
        else:
            start, end = m.start(quoted[0]), m.end(quoted[0])      # between the quotes (`-p""` is empty: nothing to hide)
        if end > start and not line.startswith(MASK, start):
            spans.append((start, end))
    return _mask_spans(line, spans)


def mask_secrets(line: str) -> str:
    """`line` with its secrets replaced by `[secret masked]`: the value of a credential header, the password of a URL, the
    value after a secret-looking key (`password=`, `"api_key":`, `token:`...), and every word that `secret_rule` calls
    secret-shaped. The rest of the line is untouched, so a log still reads."""
    line = _mask_mysql(_mask_pairs(_mask_userinfo(_mask_headers(line))))
    return _WORD.sub(lambda m: MASK if secret_rule(m.group()) is not None else m.group(), line)


_STAMP_PREFIX = re.compile(r"\d{4}-\d\d-\d\dT[0-9:.]+(?:Z|[+-]\d\d:\d\d) ")
_PEM_HEADER = re.compile(r"-----BEGIN [A-Z0-9 ]+-----\s*")
_PEM_FOOTER = re.compile(r"-----END [A-Z0-9 ]+-----\s*")
_PEM_BODY = re.compile(r"[A-Za-z0-9+/=]{1,76}\s*")


def _prefix_and_text(line: str) -> list[tuple[str, str]]:
    """The ways to read `line` as (prefix, text): after the time stamp a driver puts in front of it, else the whole line,
    else after its first word (a source label). A PEM line is a line whose text, read any of these ways, is one."""
    m = _STAMP_PREFIX.match(line)
    if m:
        return [(m.group(), line[m.end():])]
    word, sep, rest = line.partition(" ")
    return [("", line)] + ([(word + sep, rest)] if sep else [])


def _pem_line(line: str, shape: re.Pattern) -> str | None:
    """The prefix to keep when `line` is, apart from its prefix, exactly one line of the PEM kind `shape`; else None."""
    for prefix, text in _prefix_and_text(line):
        if shape.fullmatch(text):
            return prefix
    return None


def mask_lines(lines: list[str]) -> list[str]:
    """`mask_secrets` on each line, and a private key's lines masked whole: from a line that is a PEM header
    (`-----BEGIN <WORDS>-----` and nothing else, after the time stamp) through the lines that look like a PEM body
    (base64, up to 76 characters), ending with the `-----END` line. Key mode ends at the first line that is not a body
    line, so a header in running text or a request path (`GET /-----BEGIN`) never hides the lines after it. A masked
    line keeps its time stamp. A key whose header is before the first line given is only masked as far as its lines
    look secret-shaped one by one."""
    out: list[str] = []
    in_key = False
    for line in lines:
        if in_key:
            footer = _pem_line(line, _PEM_FOOTER)
            prefix = footer if footer is not None else _pem_line(line, _PEM_BODY)
            if prefix is not None:
                out.append(prefix + MASK)
                in_key = footer is None
                continue
            in_key = False
        header = _pem_line(line, _PEM_HEADER)
        if header is not None:
            out.append(header + MASK)
            in_key = True
            continue
        out.append(mask_secrets(line))
    return out
