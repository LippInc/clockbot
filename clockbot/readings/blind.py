"""The blind verdict: can Clockbot see the app at all this tick?

A tick is blind when both hold:

(a) at least one service has `health`, and every such service reads `up == 0` with a
    connect-class cause: `dns`, `refused` or `connect`. A timeout or an HTTP status has no
    cause, so it never counts; a not_checked `up` is not a failing probe.
(b) a control fails:
    (b1) the agent control: a TCP connect to the agent's health address failed
         (`control_ok is False`; `None` means no control is configured, so (b1) cannot hold);
    (b2) every failing probe has cause `dns` and the driver reads `running == 1` for that
         service. A running container is named on its networks, so a name that does not
         resolve while the driver says "running" means Clockbot lost its attachment. A
         stopped or removed service has no name, so it does not make the tick blind.

Pure: no I/O, no clock, nothing is changed. `probes` maps each health service id to its `up`
Value (the `cause` field is read with `getattr`, so a Value without one reads as no cause);
`running` maps service ids to their `<svc>.running` Value (or a bare 0 or 1, or None).
A service missing from `running`, None, not_checked, or not 1 is not proven running.
A service the caller leaves out of `probes` is not a health service for this verdict.
"""
from __future__ import annotations

from collections.abc import Mapping

from .value import OK

CONNECT_CAUSES = ("dns", "refused", "connect")


def _is_failed_probe(v) -> bool:
    """A checked `up` that reads 0."""
    value = getattr(v, "value", None)
    return (getattr(v, "state", None) == OK
            and isinstance(value, (int, float)) and not isinstance(value, bool)
            and value == 0)


def _is_running(running: Mapping, sid) -> bool:
    """The driver reads `running == 1` for `sid`, as a checked answer."""
    v = running.get(sid)
    if v is None:
        return False
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return v == 1
    if isinstance(v, (str, bytes, bool)) or not hasattr(v, "value"):
        raise TypeError(
            f"running[{sid!r}] must be a Value, a number or None, not {type(v).__name__}")
    value = v.value
    return (getattr(v, "state", None) == OK
            and isinstance(value, (int, float)) and not isinstance(value, bool)
            and value == 1)


def judge(probes: Mapping, running: Mapping, control_ok: bool | None) -> bool:
    """True when this tick is blind (see the module text)."""
    if not isinstance(probes, Mapping):
        raise TypeError(f"probes must be a mapping of service id to its up Value, "
                        f"not {type(probes).__name__}")
    if not isinstance(running, Mapping):
        raise TypeError(f"running must be a mapping of service id to its running Value, "
                        f"not {type(running).__name__}")
    if control_ok is not None and not isinstance(control_ok, bool):
        raise TypeError(f"control_ok must be True, False or None, not {control_ok!r}")
    if not probes:
        return False
    causes = {}
    for sid, v in probes.items():
        cause = getattr(v, "cause", None)
        if not _is_failed_probe(v) or cause not in CONNECT_CAUSES:
            return False
        causes[sid] = cause
    if control_ok is False:
        return True
    return all(cause == "dns" and _is_running(running, sid) for sid, cause in causes.items())
