"""The closed verb list. The setup file binds a verb to targets and sets a mode; it can never add a verb.

Everything an action may say is fixed here, in code: which platform kinds a verb runs on, which fields it
takes, and the highest mode the file may give it without a human-written word (the ceiling). A missing
word means no: the code ceiling of every verb is `ask`, and only the words named in `ceiling` lift it.
"""
from __future__ import annotations

from dataclasses import dataclass

# Platform kinds the setup file may name (the sandbox's own kind is only legal in a sandbox/ file).
PLATFORM_KINDS = (
    "docker", "systemd", "process", "k8s", "vercel", "render", "railway",
    "netlify", "cloudflare", "fly", "heroku", "external", "demo",
)
MODES = ("watch", "ask", "auto")

# `params` and `params_one_of` are allowed only on the verbs that substitute them (set_switch and run_action).
COMMON_FIELDS = ("verb", "targets", "mode", "budget", "budget_scope", "description", "cause")

# How a verb's ceiling is lifted.
CEILING_AUTO = "auto"                  # auto needs no word
CEILING_ASK = "ask"                    # never past ask
CEILING_SERVICE_WORD = "service_word"  # auto needs `<service_word>: true` on every target service
CEILING_ACTION_WORDS = "action_words"  # auto needs `reversible: true` and an `undo` action


@dataclass(frozen=True)
class Verb:
    name: str
    platforms: frozenset[str] | None            # None: any platform kind
    required: tuple[str, ...] = ()              # fields the action must carry
    one_of: tuple[tuple[str, ...], ...] = ()    # groups of fields: exactly one of each group
    allowed: tuple[str, ...] = ()               # optional fields beyond COMMON_FIELDS
    ceiling: str = CEILING_ASK
    service_word: str | None = None
    needs_when: bool = False                    # at least one `when` check on TRUSTED readings
    needs_targets: bool = True


VERBS: dict[str, Verb] = {
    "restart": Verb(
        "restart",
        frozenset({"docker", "systemd", "k8s", "render", "railway", "fly", "heroku", "demo"}),
        allowed=("when",), ceiling=CEILING_SERVICE_WORD, service_word="stateless",
    ),
    # A crash-only start (never a stop, never after a clean stop): its own verb so `restart` stays as it was. It runs on any
    # service in `auto`, stateful included, because its preconditions (read from the platform's own exit record) are its
    # safety. See `opsapi/verbs.py` (`start`) and the drivers' `start_record`.
    "start": Verb(
        "start", frozenset({"docker", "systemd"}),
        ceiling=CEILING_AUTO,
    ),
    "rollback": Verb(
        "rollback",
        frozenset({"k8s", "vercel", "render", "railway", "netlify", "cloudflare", "heroku", "demo"}),
        allowed=("when", "min_previous_live_s"), ceiling=CEILING_SERVICE_WORD, service_word="rollback_safe",
    ),
    "scale": Verb(
        "scale", frozenset({"k8s"}),
        required=("max_replicas",), allowed=("min_replicas", "max_replicas"),
        ceiling=CEILING_ASK,
    ),
    "set_switch": Verb(
        "set_switch", None,
        one_of=(("http", "argv"),),
        allowed=("http", "argv", "when", "undo", "reversible", "irreversible", "timeout_s", "params", "params_one_of",
                 "already", "confirm", "degrades"),
        ceiling=CEILING_ACTION_WORDS, needs_when=True,
    ),
    "compress_logs": Verb(
        "compress_logs", frozenset({"docker", "systemd", "demo"}),
        required=("folder", "ratio"), allowed=("folder", "ratio"),
        ceiling=CEILING_AUTO,
    ),
    "run_action": Verb(
        "run_action", None,
        one_of=(("http", "argv"),),
        allowed=("http", "argv", "when", "undo", "reversible", "irreversible", "timeout_s", "params", "params_one_of",
                 "already", "confirm", "degrades"),
        ceiling=CEILING_ACTION_WORDS, needs_when=True,
    ),
    "page": Verb("page", None, ceiling=CEILING_AUTO, needs_targets=False),
}

def allow_word(verb: str | None) -> str:
    """The mode `setup.py allow` suggests for a watch action of this verb: `auto` when the verb's own ceiling is auto
    (it needs no word, e.g. compress_logs), else `ask`. An unknown verb gets `ask`."""
    v = VERBS.get(verb) if isinstance(verb, str) else None
    return "auto" if v is not None and v.ceiling == CEILING_AUTO else "ask"


# The order a generated runbook is tried in: stop the cause before cleaning up after it.
# `page` is not in the order: it is what happens when none of these is met.
VERB_ORDER: tuple[str, ...] = (
    "rollback", "set_switch", "run_action", "start", "restart", "scale", "compress_logs",
)
