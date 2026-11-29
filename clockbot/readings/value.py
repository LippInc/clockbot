"""The reading value (contract section 5): what `read(name)` answers for one named reading.

`value` is a number for every TRUSTED reading and text for UNTRUSTED ones. A source that is dead,
slow, stale or ambiguous answers `not_checked`: `value` is None and `why` names the short reason
for the log. Trust is fixed by the source kind, never by the content.
"""
from __future__ import annotations

from dataclasses import dataclass

from clockbot.profile.schema import TRUSTED, UNTRUSTED

OK = "ok"
NOT_CHECKED = "not_checked"

# Trust by source kind (contract section 5). An unknown source kind reads UNTRUSTED: a source
# the contract never named has no earned trust, whichever state it answers in.
TRUST_BY_SOURCE: dict[str, str] = {
    "probe": TRUSTED,
    "runtime": TRUSTED,
    "host": TRUSTED,
    "promql": TRUSTED,
    "log_count": TRUSTED,
    "writable": TRUSTED,
    "log_text": UNTRUSTED,
    "http_body": UNTRUSTED,
}


@dataclass(frozen=True)
class Value:
    """One reading's answer. The first five fields are the contract's shape; `name` and `why` ride
    along for logs and reports (both factories always fill them)."""

    value: float | int | str | list[str] | None
    state: str  # OK | NOT_CHECKED
    source: str  # probe | runtime | host | promql | log_count | writable | log_text | http_body
    at: float  # unix seconds of the read
    trust: str  # TRUSTED | UNTRUSTED
    name: str = ""
    why: str | None = None  # set when not_checked: the short reason for the log
    # Only a probe failure sets it: why the connect failed, `dns` | `refused` | `connect`. A timeout,
    # an HTTP status or any other error leaves it None. `why` keeps the exception's name; this is
    # the class of failure, for the blind verdict.
    cause: str | None = None
    # What a number is a fraction of, when the reading's name alone does not say: a `memory_ratio` of a service with
    # no memory limit is "of the host's memory: the service has no memory limit". None for every other reading.
    basis: str | None = None


def ok(name: str, value, source: str, now: float, trust: str | None = None,
       cause: str | None = None, basis: str | None = None) -> Value:
    """A checked answer; trust comes from the source kind unless it is given."""
    return Value(value=value, state=OK, source=source, at=now, name=name,
                 trust=trust if trust is not None else TRUST_BY_SOURCE.get(source, UNTRUSTED),
                 cause=cause, basis=basis)


def not_checked(name: str, source: str, why: str, now: float, cause: str | None = None) -> Value:
    """The source could not be asked, or its answer means nothing: no number, ever."""
    return Value(value=None, state=NOT_CHECKED, source=source, at=now, name=name,
                 trust=TRUST_BY_SOURCE.get(source, UNTRUSTED), why=why, cause=cause)
