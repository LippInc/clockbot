"""Request params: the one home of the rules a request's params must pass (contract section 8).

An action declares its params in the setup file (`params`, `params_one_of`) and an action with several targets
gets an implicit `service` param. `check_request` is pure: it reads its two arguments and nothing else, and
never repeats a request value in a reason (a request is the model's text, not the owner's).
"""
from __future__ import annotations

import re

from .schema import Action, Param, echo


def _unwanted(ch: str) -> bool:
    """A C0 control character other than tab, or a lone surrogate (which no UTF-8 text can carry: it would end
    in an error when the value is logged, sent or answered)."""
    o = ord(ch)
    return (o < 32 and ch != "\t") or 0xD800 <= o <= 0xDFFF


def value_problem(name: str, spec: Param, value: object, show_value: bool = False) -> str | None:
    """Why `value` is not allowed for the param `name`, or None. A reason names the param; the value is shown
    only when the caller says so (the loader does, for a value the owner wrote)."""
    if not isinstance(value, str):
        return f"param `{name}` must be a string"
    what = f"param `{name}` {echo(value)}" if show_value else f"param `{name}`"
    if spec.enum is not None:
        if value in spec.enum:
            return None
        return f"{what} is not one of its enum values ({', '.join(spec.enum)})"
    if len(value) > (spec.max_len or 0):
        return f"{what} is longer than its max_len {spec.max_len}"
    if re.fullmatch(spec.regex or "", value) is None:  # fullmatch: a `$` does not let a trailing newline through
        return f"{what} does not match its regex {spec.regex}"
    return None


def check_request(action: Action, params: dict) -> list[str]:
    """The reasons a request's params are refused for this action; `[]` means allowed. Each reason names the
    param: unknown, missing, not a string, off the enum, a regex miss, over `max_len`, not one of the allowed
    combinations (`params_one_of`), or `service` given to an action with fewer than two targets."""
    if not isinstance(params, dict):
        return ["params must be a mapping of param name to text"]
    allowed = action.all_params()
    reasons: list[str] = []
    for name in params:
        if name in allowed:
            continue
        if name == "service":
            reasons.append("param `service` is not accepted: this action has "
                           + ("one target" if len(action.targets) == 1 else "no target"))
        elif echo(name) != "this value":
            reasons.append(f"unknown param {echo(name)}")
        else:
            reasons.append("unknown param (its name is not shown: it is not made of letters, digits, `_`, `-` and `.`)")
    for name, spec in allowed.items():
        if name not in params:
            reasons.append(f"missing param `{name}`")
            continue
        problem = value_problem(name, spec, params[name])
        if problem:
            reasons.append(problem)
    if action.params_one_of and not reasons:
        rest = {k: v for k, v in params.items() if k != "service"}
        if rest not in action.params_one_of:
            names = ", ".join(f"`{n}`" for n in action.params)
            combos = " | ".join(", ".join(f"{k}={v}" for k, v in entry.items()) for entry in action.params_one_of)
            reasons.append(f"the params {names} are not one of the allowed combinations (allowed: {combos})")
    for name, value in params.items():  # a control character is refused whatever the param's own rule says
        if (name in allowed and isinstance(value, str) and any(_unwanted(ch) for ch in value)
                and not any(f"`{name}`" in r for r in reasons)):
            reasons.append(f"param `{name}` holds a control character or a lone surrogate (NUL or another C0 "
                           "character, or U+D800 to U+DFFF; only tab is allowed)")
    return reasons
