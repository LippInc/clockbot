"""Did the service crash? Read from the platform's own exit record, never guessed (the `start` verb's `crashed` check).

`start` is the one action that runs on its own on a service that is down, a database included, so it must never start
what a person stopped on purpose (a backup that stops a database to copy its files, a restore into an emptied volume,
maintenance): a start there can tear the copy or undo the restore. The platform's record tells a crash from a stop:

  Docker   `State.ExitCode` and `State.OOMKilled` (read by `DockerDriver.start_record`, only when a start is checked)
  systemd  the unit's `Result`                       (read by `SystemdDriver.start_record`, only when a start is checked)

`crash_verdict` is the one place that judges those records. A driver supplies the facts; this module decides. Anything
that is not clearly a crash is "not met": the service pages a human instead. A record that cannot be read is
"not checked", which blocks the same way and says "could not look".

Docker, a service that is not a database: an OOM kill, or an exit code that is not a normal stop. A normal stop is 0 (the
process ended itself, or `docker compose stop` after the app handled SIGTERM), 130 (SIGINT) or 143 (SIGTERM); 137
(SIGKILL) without the OOM flag is `docker kill`, or `docker stop` after its grace period, so it is not a crash either.
Docker, a database (`stateful: true`): narrower, because Docker cannot tell who stopped a container and a database
that exits non-zero on SIGTERM is common. Only an OOM kill, or a crash signal (134 abort, 135 bus error, 136 floating
point, 139 segmentation fault), counts.
systemd: the unit's `Result` is exit-code, signal, core-dump, watchdog or oom-kill. `success`, or anything else, is not.
"""
from __future__ import annotations

from .preconditions import MET, NOT_CHECKED, NOT_MET

CLEAN_EXITS = (0, 130, 143)                   # a normal stop
KILL_EXIT = 137                               # SIGKILL: `docker kill`, a stop past its grace period, or the OOM killer
DATABASE_CRASH_EXITS = (134, 135, 136, 139)   # SIGABRT, SIGBUS, SIGFPE, SIGSEGV
SYSTEMD_CRASH_RESULTS = ("exit-code", "signal", "core-dump", "watchdog", "oom-kill")


def _int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def crash_verdict(record: dict | None, database: bool) -> tuple[str, str]:
    """(state, words) for a driver's exit record. MET says what crashed ("OOM-killed", "exit 139", "systemd Result
    oom-kill"); NOT_MET says why it is not taken for a crash; NOT_CHECKED when the record cannot be read."""
    if not isinstance(record, dict):
        return NOT_CHECKED, "not checked: the platform's exit record could not be read"
    if record.get("source") == "systemd":
        result = record.get("result")
        if not isinstance(result, str) or not result:
            return NOT_CHECKED, "not checked: systemd gave no Result for the unit"
        if result in SYSTEMD_CRASH_RESULTS:
            return MET, f"systemd Result {result}"
        return NOT_MET, f"systemd Result is {result}, which is no crash (a clean stop pages)"
    status = record.get("status")
    if isinstance(status, str) and status != "exited":
        return NOT_MET, f"the container is {status}, not exited: nothing crashed"
    oom, code = record.get("oom_killed"), record.get("exit_code")
    if not isinstance(oom, bool) or not _int(code):
        return NOT_CHECKED, "not checked: Docker's record gave no exit code or OOM flag"
    if record.get("finished_at") is None:
        return NOT_MET, "Docker records no finish time: the container never ran, so nothing crashed"
    if oom:
        return MET, "OOM-killed"
    if database:
        if code in DATABASE_CRASH_EXITS:
            return MET, f"exit {code}"
        return NOT_MET, (f"exit {code} is not an OOM kill or a crash signal (134, 135, 136, 139); a database that exits "
                         "that way may have been stopped on purpose (a backup, a restore), so a human is paged")
    if code in CLEAN_EXITS or code == KILL_EXIT or not 1 <= code <= 255:
        return NOT_MET, (f"exit {code} is a normal stop (or a kill), not a crash, so a human is paged"
                         if code != KILL_EXIT else "exit 137 without an OOM kill is `docker kill` or a stop that ran past "
                         "its grace period, not a crash, so a human is paged")
    return MET, f"exit {code}"
