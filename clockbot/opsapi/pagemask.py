"""A page's text before it is stored, shown or sent: the masking rule the ops API serves logs with, and the exact values of
the secrets the ops API itself holds.

A page's words are the app's: an alert name is free sender text, and the agent copies readings and log lines into a page.
This text now leaves the machine (ntfy, Slack, a webhook), so a key in it must never ride along. Three steps, in this order:

0. the text is cleaned the way every sender cleans it (`clockbot.pages.clean.clean_chars`: terminal escapes, every
   control character but a line break, the tab included, the invisible and bidi characters, a lone surrogate), so the
   text that is masked is the text that is sent. Nothing runs after the masking that could drop a character and join
   two halves of a secret back together (a tab inside a token once did exactly that);
1. every secret the ops API holds is replaced wherever it appears, whatever it looks like (`known_secrets` lists them);
2. `secretshape.mask_lines` masks what has the shape of a credential: a key, a header, `password=...`, a private key block.

A line is cut to `clean.LINE_CHARS_MAX` characters between steps 1 and 2 (`clean.cap_chars`: at a word boundary when there is one near
the cut, and the rest replaced by a note of how many characters went), so one huge page cannot hold the ops API's event loop
while the shape rule reads it. The cut comes after step 1, so a secret it holds is never cut in half.
"""
from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from clockbot import secretshape
from clockbot.drivers import k8s
from clockbot.pages.clean import cap_chars, clean_chars

MASK = secretshape.MASK
# A value shorter than this is not a credible secret, and replacing it would wreck plain text ("1", "on", "8000").
# The same floor `clockbot.actions.run` uses when it redacts a header value from an action's output.
MIN_SECRET_CHARS = 6
# Env vars the platform drivers and the ops API read a credential from (not named by the setup file, so they are listed).
PLATFORM_ENV = ("PLATFORM_KEY", "HARNESS_KEY", "AGENT_KEY", "APPROVAL_TOKEN", "ALERT_WEBHOOK_TOKEN",
                "RENDER_API_KEY", "VERCEL_TOKEN", "VERCEL_TEAM_ID")
_TOKEN_FILE_MAX = 16_384


def _env_names(node: Any) -> Iterable[str]:
    """Every env var NAME the setup file holds: a field whose key ends `_env` (a string, or a mapping whose values are
    names, as `headers_env` is). Walks models, mappings and sequences."""
    if hasattr(type(node), "model_fields"):
        node = {k: getattr(node, k, None) for k in type(node).model_fields}
    if isinstance(node, Mapping):
        for key, value in node.items():
            if isinstance(key, str) and key.endswith("_env"):
                if isinstance(value, str):
                    yield value
                elif isinstance(value, Mapping):
                    yield from (v for v in value.values() if isinstance(v, str))
            else:
                yield from _env_names(value)
    elif isinstance(node, (list, tuple)):
        for item in node:
            yield from _env_names(item)


def _token_file(env: Mapping[str, str]) -> str:
    path = env.get("CLOCKBOT_K8S_TOKEN_FILE") or k8s.DEFAULT_TOKEN_FILE
    try:
        p = Path(path)
        if p.is_file() and p.stat().st_size <= _TOKEN_FILE_MAX:
            return p.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        pass
    return ""


def known_secrets(settings: Any, profile: Any, source_secrets: Mapping[str, str],
                  env: Mapping[str, str] = os.environ) -> list[str]:
    """The values to hide, longest first: the ops API's own keys (agent key, approval token, webhook token, harness key,
    platform key), each alert source's secret, the value of every env var the setup file names (`*_env`: a page's sink URL
    and signing secret, a source's secret, an action's header values), the platform credentials the drivers read from the
    environment, and the cluster token file. Nothing shorter than `MIN_SECRET_CHARS` (a value that short is not a secret
    and would hide plain words)."""
    raw: list[str] = [getattr(settings, name, "") or "" for name in
                      ("agent_key", "approval_token", "webhook_token", "harness_key", "platform_key")]
    raw += list(source_secrets.values())
    raw += [env.get(name, "") for name in PLATFORM_ENV]
    raw += [env.get(name, "") for name in _env_names(profile)]
    raw.append(_token_file(env))
    forms: set[str] = set()
    for value in raw:
        value = value.strip()
        forms.add(value)
        if " " in value:                       # `Bearer abc...`: the token alone is also a secret
            forms.add(value.split(None, 1)[1])
    return sorted((f for f in forms if len(f) >= MIN_SECRET_CHARS), key=len, reverse=True)


def mask_page(title: str, lines: list[str], secrets: list[str]) -> tuple[str, list[str]]:
    """(title, lines) cleaned, then with every known secret replaced, each line then cut to `LINE_CHARS_MAX` characters,
    then the credential shapes masked. The title is one line (a line break in it is dropped, as the senders do; the model
    holds it to 200 characters) and a line holding line breaks is masked piece by piece, so a private key in one line is
    still seen as a key. The number of lines does not change. What comes out is what every sink sends: a sender's
    `clean_page` finds nothing left to drop in it."""
    def hide(text: str, single_line: bool = False) -> str:
        text = clean_chars(text, single_line=single_line)   # the senders' cleaning, first: nothing joins a secret back after this
        for secret in secrets:
            text = text.replace(secret, MASK)
        return text

    pieces: list[str] = [hide(title, single_line=True)]
    counts: list[int] = []
    for line in lines:
        parts = cap_chars(hide(line)).split("\n")
        counts.append(len(parts))
        pieces += parts
    masked = secretshape.mask_lines(pieces)
    out_lines, i = [], 1
    for n in counts:
        out_lines.append("\n".join(masked[i:i + n]))
        i += n
    return masked[0], out_lines
