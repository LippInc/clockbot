"""Render a declared action and a request's params into the one thing that may run.

A `{name}` token is replaced only when it is a whole argv element or a whole JSON string value of the HTTP body;
a value is never split, joined, quoted or passed through a shell. Nothing else is substituted: not a longer
string, not a key, not the URL. Before it renders, `render` asks the loader's own `check_request` again, so a
caller that skipped the ops API check still cannot run a value that is off the list.
"""
from __future__ import annotations

import os
import re
from typing import Any
from urllib.parse import urlsplit

from clockbot.profile import check_request
from clockbot.profile.schema import Action

_TOKEN = re.compile(r"\{([A-Za-z][A-Za-z0-9_-]{0,63})\}")


class ActionRefused(ValueError):
    """The action may not run as asked. `.reasons` names each limit that was broken; a reason never holds a
    request value or an environment value."""

    def __init__(self, reasons: list[str]):
        self.reasons = list(reasons)
        super().__init__("; ".join(self.reasons))


def _whole_token(text: str, values: dict[str, str]) -> str:
    m = _TOKEN.fullmatch(text)
    if m is not None and m.group(1) in values:
        return values[m.group(1)]
    return text


def _body(node: Any, values: dict[str, str]) -> Any:
    if isinstance(node, str):
        return _whole_token(node, values)
    if isinstance(node, dict):
        return {k: _body(v, values) for k, v in node.items()}
    if isinstance(node, list):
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
    """`argv` -> the list to run; `http` -> `(method, url, body)`. Raises `ActionRefused` for any reason
    `check_request` gives, for a `url_env` that is unset, empty or not a URL, and for an action with neither."""
    reasons = check_request(action, params)
    if reasons:
        raise ActionRefused(reasons)
    values = {k: params[k] for k in action.all_params()}
    if action.argv is not None:
        return [_whole_token(e, values) for e in action.argv]
    if action.http is not None:
        h = action.http
        url = h.url if h.url is not None else _url_from_env(h.url_env or "")
        return h.method, url, (None if h.body is None else _body(h.body, values))
    raise ActionRefused(["the action has neither `argv` nor `http`"])
