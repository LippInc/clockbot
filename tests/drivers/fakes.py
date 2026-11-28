"""Fakes for the driver tests: a scripted `run`, a clock that never really waits."""
from __future__ import annotations

from clockbot.opsapi.jobs import Cancelled


class FakeClock:
    def __init__(self, t: float = 1_700_000_000.0):
        self.t = t
        self.sleeps = 0
        self.on_sleep = None  # called with the number of sleeps so far

    def now(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.t += seconds
        self.sleeps += 1
        if self.on_sleep:
            self.on_sleep(self.sleeps)


class FakeRun:
    """`rules` is a list of (match, reply); the first rule whose `match(argv)` is true answers. `reply` is
    (rc, stdout, stderr) or a callable argv -> that tuple. An argv nobody matches fails the test loudly."""

    def __init__(self, *rules):
        self.rules = list(rules)
        self.calls: list[tuple[list[str], float]] = []

    def add(self, match, reply) -> None:
        self.rules.insert(0, (match, reply))

    def __call__(self, argv, timeout_s):
        self.calls.append((list(argv), timeout_s))
        for match, reply in self.rules:
            if match(argv):
                return reply(argv) if callable(reply) else reply
        if argv[0].endswith("journalctl"):                 # nobody scripted the journal: this user cannot read it
            return JOURNAL_DENIED_REPLY
        raise AssertionError(f"unexpected command: {argv}")

    def ran(self, *words: str) -> list[list[str]]:
        return [a for a, _ in self.calls if all(w in a for w in words)]


def journal_denied(argv) -> bool:
    return argv[0].endswith("journalctl")


JOURNAL_DENIED_REPLY = (1, "", "No journal files were opened due to insufficient permissions.")


def show(**props) -> str:
    return "".join(f"{k}={v}\n" for k, v in props.items())


def has(*words: str):
    return lambda argv: all(w in argv for w in words)


def has_prefix(prefix: str):
    return lambda argv: any(a.startswith(prefix) for a in argv)


class Svc:
    """A stand-in for a profile Service: only `.platform` is read."""

    def __init__(self, **platform):
        self.platform = type("P", (), platform)()


__all__ = ["FakeClock", "FakeRun", "show", "has", "has_prefix", "Svc", "Cancelled"]
