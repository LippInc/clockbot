"""Render a declared action and a request's params into the one thing that may run.

A `{name}` token is replaced only when it is a whole argv element or a whole JSON string value of the HTTP body;
a value is never split, joined, quoted or passed through a shell. Nothing else is substituted: not a longer
string, not a key, not the URL. Before it renders, `render` asks the loader's own `check_request` again, so a
caller that skipped the ops API check still cannot run a value that is off the list.
"""
from __future__ import annotations

import os
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from clockbot.drivers.base import DriverRefused
from clockbot.profile import PARAM_TOKEN_RE, check_request
from clockbot.profile.schema import Action

_UNENCODABLE = re.compile(r"[\x00\ud800-\udfff]")  # a NUL cannot be in a command; a lone surrogate has no UTF-8 form


def is_batch_file(path: str) -> bool:
    """True for a name that ends in `.bat` or `.cmd` once Windows' own stripping of trailing dots and spaces is
    done (`TOOL.BAT`, `x.cmd.`, `x.cmd ` all name a batch file). On Windows a batch file is run through
    `cmd.exe /c`, which parses the joined command line with its own rules (`&`, `|` and `>` are live), so no
    request value may follow one. The rule is the same on every OS so a file written on Linux works on Windows."""
    return path.rstrip(". ").lower().endswith((".bat", ".cmd"))


class ActionRefused(DriverRefused, ValueError):
    """The action may not run as asked. `.reasons` names each limit that was broken; a reason never holds a
    request value or an environment value."""

    def __init__(self, reasons: list[str]):
        self.reasons = list(reasons)
        super().__init__("; ".join(self.reasons))


def _whole_token(text: str, values: dict[str, str]) -> str:
    m = PARAM_TOKEN_RE.fullmatch(text)
    if m is not None and m.group(1) in values:
        return values[m.group(1)]
    return text


def _body(node: Any, values: dict[str, str]) -> Any:
    if isinstance(node, str):
        return _whole_token(node, values)
    if isinstance(node, Mapping):  # a dict, or the read-only mapping the profile may hand over
        return {k: _body(v, values) for k, v in node.items()}
    if isinstance(node, (list, tuple)):  # list fields of the profile are tuples (amendment (q)); the body is JSON
        return [_body(v, values) for v in node]
    return node


def _url_from_env(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise ActionRefused([f"environment variable {name} is not set (or is empty); the http call's url_env needs it"])
    try:
        u = urlsplit(value)
        u.port  # noqa: B018  (raises ValueError on a bad port)
        ok = u.scheme in ("http", "https") and bool(u.hostname) and "@" not in u.netloc and not re.search(r"\s", value)
    except ValueError:
        ok = False
    if not ok:
        raise ActionRefused([f"environment variable {name} does not hold an http:// or https:// URL with a host, "
                             "no spaces and no user:password@"])
    return value


def render(action: Action, params: dict) -> list[str] | tuple[str, str, dict | None]:
    """`argv` -> the list to run; `http` -> `(method, url, body)`. Raises `ActionRefused` for a token at argv[0] (even
    when the loader was skipped), for any reason `check_request` gives, for a param value holding NUL or a lone
    surrogate (every other character is left to the owner's own regex), for a `url_env` that is unset, empty or not a
    URL, and for an action with neither."""
    if action.argv is not None and PARAM_TOKEN_RE.fullmatch(action.argv[0]):  # the loader refuses this; a caller that skipped it
        raise ActionRefused(["argv[0] is a {name} token; the program to run can never come from a request"])
    reasons = check_request(action, params)
    if reasons:
        raise ActionRefused(reasons)
    for name in sorted(params):  # check_request has already shown that every name is declared and every value a str
        if _UNENCODABLE.search(params[name]):
            raise ActionRefused([f"param {name} holds a NUL character or a lone surrogate (U+D800 to U+DFFF); "
                                 "no command line or HTTP body can carry it"])
    values = {k: params[k] for k in action.all_params()}
    if action.argv is not None:
        return [_whole_token(e, values) for e in action.argv]
    if action.http is not None:
        h = action.http
        url = h.url if h.url is not None else _url_from_env(h.url_env or "")
        return h.method, url, (None if h.body is None else _body(h.body, values))
    raise ActionRefused(["the action has neither `argv` nor `http`"])
