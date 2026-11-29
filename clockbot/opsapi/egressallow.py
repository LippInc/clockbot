"""The ops egress proxy's allow list, rendered from the setup file: the hosts the ops API may reach through it.

    python -m clockbot.opsapi.egressallow <setup file> [--env-file FILE ...]

prints one line, the `host:port` entries joined by commas (sorted, no repeats; an empty line allows nothing), for
`clockbot.egress` to read as its EGRESS_ALLOW_FILE. What it lists:

- the page sink, for a `page:` of kind ntfy, slack or webhook: the host and port of the URL in the env var `url_env`
  names (443 for https unless the URL gives a port; 80 for http). The URL must pass the senders' own check first
  (`make_sender(...).check()`: the variable is set, the URL parses, https, or http only to a private address or name; a
  webhook's `secret_env` is set; an ntfy URL names a topic). A file page, or no `page:` block, lists nothing.
- the API host of each managed platform the file declares a service on whose driver Clockbot has (MANAGED_API).

Anything that does not render stops with exit code 2 and one line per reason on stderr, naming the setting, never its
value: the Docker install's `opsegressconf` then fails and nothing that depends on it starts; the host install stops.
Nothing is printed to stdout then, so no half list can be used.

`--env-file` reads `NAME=value` lines (the format of the host install's /etc/clockbot/ops.env and of a Compose env
file: blank lines and lines starting with # or ; are skipped, a value may be wrapped in one pair of quotes); a value
from a file wins over the process environment (the file is what the ops API's unit reads), a later file over an earlier. The URL itself, which can hold a token (a Slack webhook's path, an
ntfy `auth` query), is never printed: only its host and port are.
"""
from __future__ import annotations

import os
import re
import sys
from typing import Mapping

import httpx

from ..pages import make_sender
from ..profile import ProfileError, load

# The API host each managed platform's driver calls (the drivers' own base URLs: clockbot/drivers/vercel.py `API`,
# clockbot/drivers/render.py `BASE_URL`). A platform without a driver in Clockbot has no line.
MANAGED_API = {"vercel": "api.vercel.com:443", "render": "api.render.com:443"}

# what clockbot.egress's parse_connect accepts as a host: no ':' (so no IPv6 literal), no space, no comma
_HOST = re.compile(r"[a-z0-9]([a-z0-9._-]{0,251}[a-z0-9])?")
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class RenderError(Exception):
    def __init__(self, reasons: list[str]) -> None:
        super().__init__("; ".join(reasons))
        self.reasons = reasons


def _page_entry(page, env: Mapping[str, str]) -> str | None:
    if page is None or page.kind == "file":
        return None
    why = make_sender(page, env).check()
    if why:
        raise RenderError([f"page ({page.kind}): {why}; the ops egress proxy's allow list needs the sink's address"])
    url = httpx.URL(str(env.get(page.url_env, "")).strip())
    host = url.raw_host.decode("ascii").lower().rstrip(".")
    port = url.port or (443 if url.scheme == "https" else 80)
    if not _HOST.fullmatch(host):
        raise RenderError([f"page ({page.kind}): the URL in env {page.url_env} names an IPv6 address or a host the "
                           "egress proxy cannot take; use a host name or an IPv4 address"])
    return f"{host}:{port}"


def allow_list(profile, env: Mapping[str, str]) -> list[str]:
    """The sorted `host:port` entries for this setup file and environment. Raises RenderError naming each reason."""
    out = set()
    entry = _page_entry(getattr(profile, "page", None), env)
    if entry:
        out.add(entry)
    for svc in profile.services.values():
        api = MANAGED_API.get(svc.platform.kind)
        if api:
            out.add(api)
    return sorted(out)


def read_env_file(path: str) -> dict[str, str]:
    """`NAME=value` lines; see the module docstring. A line that is not of that shape is skipped (its text is never
    echoed: it may be a secret)."""
    out: dict[str, str] = {}
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line[0] in "#;" or "=" not in line:
                continue
            name, _, value = line.partition("=")
            name, value = name.strip(), value.strip()
            if not _NAME.fullmatch(name):
                continue
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            out[name] = value
    return out


def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    files: list[str] = []
    rest: list[str] = []
    while args:
        a = args.pop(0)
        if a == "--env-file" and args:
            files.append(args.pop(0))
        else:
            rest.append(a)
    if len(rest) != 1 or rest[0].startswith("-"):
        print("usage: python -m clockbot.opsapi.egressallow <setup file> [--env-file FILE ...]", file=sys.stderr)
        return 2
    merged: dict[str, str] = dict(os.environ if env is None else env)
    for f in files:
        try:
            merged.update(read_env_file(f))
        except OSError as exc:
            print(f"egressallow: cannot read the env file {f}: {exc.strerror or type(exc).__name__}", file=sys.stderr)
            return 2
    try:
        entries = allow_list(load(rest[0]), merged)
    except ProfileError as exc:
        for reason in exc.reasons:
            print(reason, file=sys.stderr)
        return 2
    except RenderError as exc:
        for reason in exc.reasons:
            print(f"egressallow: {reason}", file=sys.stderr)
        return 2
    sys.stdout.write(",".join(entries) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
