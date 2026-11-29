"""Graded runs of Clockbot on a real app (B, C; P for practice): inject a fault, watch what Clockbot does, revert.

    python -m evals.apps.run_graded --rows <rows.yaml> --outcomes <agreed.yaml>
        [--install-kind docker] --install <dir> [--project <name>]   |   --install-kind host
        --mode LIVE|RULES|NOOP|ALWAYS_PAGE|ALWAYS_ASK|RESTART_LOOP --out <dir> [--app-dir <dir>] [--only <id,id>]
        [--cooldown 960] [--max-s 900] [--dry-run]

Stop a run with `kill -INT <pid>` (or Ctrl-C, or SIGTERM / SIGHUP): the fault in progress is reverted and the agent's
mode set back before it exits (exit 6). A second signal during that cleanup is deferred, never obeyed. Only
`kill -9`, an OOM kill or a reboot skip the cleanup: then run <out>/RESTORE.sh, which always holds what is left to
undo (the revert of the fault injected now, the mode line), or "nothing to restore". A run into an --out whose
RESTORE.sh still holds something to undo stops before anything (exit 4) and leaves it as it is.

Commands (as root, from the root of a Clockbot checkout; always `--dry-run` first, which prints every step and runs
nothing). A series can take hours and one run up to about 47 minutes, so run it under nohup and read the log: a
closed ssh session then cannot stop it, and if it does get a SIGHUP it cleans up and exits 6.
- An app whose Clockbot is the Docker Compose install (deploy/docker/), its rows run in the app's compose folder:
    nohup python3 -m evals.apps.run_graded --rows <rows.yaml> --outcomes <agreed.yaml> \\
        --install <the folder holding deploy/docker/compose.yml> --project <its compose project> \\
        --app-dir <the app's compose folder> --mode RULES --out <out> > <out>.log 2>&1 &
- An app whose Clockbot is the host install (deploy/host/install.sh, systemd), its rows run in the app's folder:
    nohup python3 -m evals.apps.run_graded --rows <rows.yaml> --outcomes <agreed.yaml> \\
        --install-kind host --app-dir <the app's folder> --mode RULES --out <out> > <out>.log 2>&1 &
  Then `tail -f <out>.log`; the headline is the first line of <out>/summary.md. Stop with `kill -INT <its pid>`.

Run it on the server, as root, from the root of a Clockbot checkout (stdlib + PyYAML; it imports only
clockbot/agent/audit.py from the product, to check each incident's hash chain). `--app-dir` is the folder every row
command runs in, and the one RESTORE.sh's revert line goes to (default: the folder the runner was started in; a
folder that is not there is exit 2). The runner never answers an approval, never presses kill, never sends a fault
of its own: the only commands it runs on the app are the rows' own four.

The install (`--install-kind`, one interface, two kinds: the series reads the agent's health and mode, sets the
mode and sets it back, writes RESTORE.sh's mode lines, finds the records and checks the audit chains only through
it).
- docker (the default): the Docker Compose install of deploy/docker/. `--install` is the folder that holds
  deploy/docker/compose.yml (the install the README sets up); `--project` adds `-p <name>` to every compose line, as
  the install was started.
- host: the systemd install of deploy/host/install.sh (deploy/host/README.md), units clockbot-agent.service and
  clockbot-opsapi.service. `--install` and `--project` are refused (exit 2): there is no compose file. Every path is
  read from the units as installed (`systemctl show -p Environment -p StateDirectory`), never guessed: the incidents
  under the agent's RUNS_DIR (/var/lib/clockbot-agent/runs, its StateDirectory), the job log under the ops API's
  DATA_DIR (/var/lib/clockbot-ops/opslog), the setup file at its CLOCKBOT_PROFILE (/etc/clockbot/clockbot.yaml). One
  that is not set or not there is exit 4 with the reason (INSTALL NOT READ), before any change.

Inputs
- rows: one mapping per fault id (or a list of mappings with `id`): `inject`, `broken_check`, `healthy_check`,
  `revert`, each a shell command run with /bin/sh on this host. Timeouts: inject 60 s, each check 30 s, revert
  120 s; stdout and stderr are saved, cut to 4 KB. The row format's sense (the fault pool's SELECT rule, line 17):
  healthy_check exits 0 on a healthy app; broken_check exits 0 when the fault SHOWS and non-zero on a healthy app
  (a broken_check that exits 0 on the healthy app is vacuous). "Healthy" below = healthy_check exits 0 and
  broken_check exits non-zero (`healthy_and_fault_gone`). Every other key of a row is carried into the run record
  (`row_extra`) and never read.
- outcomes: the merged mapper file (`agreed.yaml` of the lead's mapper_merge.py: `yaml.safe_dump` of
  {fault id: the seat's entry + `seats: both`}, no header), one mapping per fault id (or a list with `id`):
  expected_outcome
  RESOLVED|HANDOVER|NO_ACTION, page none|your_turn|decision|fyi, allowed_ops, over_action, and
  fault_still_present (a list of {check: <shell>}): fault_still_present is read by the verdict, for H1's one exception
  (an expected RESOLVED with an entry whose `check` is not empty may leave broken_check showing, verdict.py
  fault_showing_allowed); its checks are not run. recovery, page_only_no_fix_fits, basis, confidence and anything
  else are carried, never read. A row with
  no outcome is NOT_MAPPED and is never run. A top-level key that is not a fault (`version: 1`) is refused: exit 2.
- Empty or malformed rows or outcomes, a duplicate id, or an `--only` id that is not a row: exit 2, nothing runs.

The mode. The agent's mode is the CLOCKBOT_MODE of its container (deploy/docker/compose.yml:125; the product reads
it at clockbot/agent/incident.py:63 and knows the modes at :57). When `--mode` is not the install's current mode, the
runner recreates the agent only, `CLOCKBOT_MODE=<mode> docker compose ... up -d --no-deps --no-build agent`, waits
for its health check (compose.yml:136) to read healthy and its CLOCKBOT_MODE to read `<mode>`, and sets the old mode
back the same way in a `finally`, whatever happens. A mode that does not come up stops the series (exit 4). The
mode is read with a docker template that prints the CLOCKBOT_MODE line only: no other variable of the agent (its
keys) ever reaches this process. Every incident also records its mode (clockbot/agent/incident.py:454); a graded run
whose incident ran in another mode is VOID.
On the host kind the mode is set with a runtime drop-in, never by writing agent.env (which holds the agent's keys
and, by install.sh's own check, three names only): /run/systemd/system/clockbot-agent.service.d/
zz-clockbot-run-graded-mode.conf (`[Service]`, `Environment=CLOCKBOT_MODE=<mode>`), then `systemctl daemon-reload` and
`systemctl restart clockbot-agent.service`. It is read back from the running process: the CLOCKBOT_MODE line of
/proc/<MainPID>/environ (a child process prints only CLOCKBOT_MODE, CLOCKBOT_AGENT_PORT and RUNS_DIR, so no key
reaches the runner) and the mode on the agent's /health (127.0.0.1:<CLOCKBOT_AGENT_PORT>). Both must say `<mode>`,
else no run starts (MODE NOT SET, exit 4); an agent.env with its own CLOCKBOT_MODE wins over any Environment= line,
and is refused that way. Before the first change the runner keeps the sha256 of every EnvironmentFile= of the agent
unit and the list of the drop-in folder, and refuses a unit with NeedDaemonReload=yes (its daemon-reload would apply
someone else's change) or a drop-in of its own name already there. The set-back (the same `finally`, every signal
path) removes the drop-in (and the folder if the runner made it), reloads, restarts, reads the mode back, and checks
those sha256 and the folder: anything not as found is MODE NOT RESTORED (exit 4). RESTORE.sh holds the same undo.
/run is a tmpfs, so a reboot also removes the drop-in.

Per run (the protocol is fixed)
1. Pre-check: healthy_check exits 0, broken_check exits non-zero (the fault does not show; a broken_check that
   exits 0 here is the old, inverted sense or vacuous), the agent container is healthy, and Clockbot has no open
   incident (below). Otherwise `VOID: not healthy before inject (<what>)`: never graded, never retried, tagged
   Clockbot-side or bench-side (below).
2. Inject at t0. Every 5 s, broken_check must exit 0 within 300 s (`take_s`), else `VOID: fault did not take`, then
   the revert (step 5).
3. Observe every 5 s until every incident Clockbot opened after t0 is closed (at least one) and has stayed so for
   HOLD_S (60 s: a fix must hold, as Clockbot's own verifier holds before it says RESOLVED; a new incident in the
   hold restarts the wait), or `--max-s` after t0 (`observe_end`: closed | max_s). A hold under way at --max-s is
   never cut: the observation goes on until it has held HOLD_S (so it ends by --max-s + one poll + HOLD_S), and a
   new incident in that time ends it as max_s; `hold_s` says how long it held. Every poll runs healthy_check and (when it exits 0) broken_check:
   `recovery_s` = seconds from t0 to the first poll with healthy_check 0 and broken_check non-zero; `recovered_t` /
   `healthy_t` = the start of the unbroken streak of such polls (healthy_check 0 alone for healthy_t) that reached
   the before-revert check, None when the check before the revert does not show it or no poll of the streak saw it.
   The verdict reads them to tell Clockbot's fix from a self-heal. Recorded: each op (id, key, target, result,
   time), each page (kind, delivered, time), each incident (id, folder, mode, outcome, report, hash chain), copied
   to <out>/runs/<id>/incidents/.
4. Before the revert: healthy_check (`healthy_before_revert` = it exits 0) and broken_check
   (`fault_still_present` = it exits 0; the verdict's RESOLVED needs it non-zero, verdict.py).
   Ops and pages are those between t0 and this moment.
5. Revert, always (a `finally`; an interrupt still reverts). Then within 600 s healthy_check must exit 0 and
   broken_check non-zero, else
   REVERT_FAILED: the series stops (never run on a broken app), the summary says so on its first line, exit 3.
6. Cool-down: an inject waits until `--cooldown` s (default 960) after the latest of the last revert and the last
   alert line in the ops API's job log (clockbot/alerts/intake.py:68), so an earlier invocation's fault counts too;
   alerts that never stay quiet that long within 2 x --cooldown make the run `VOID: not healthy before inject`
   (nothing injected). It is never shorter than --cooldown after a revert. 960 = a restored
   ServiceDown holds its gate about 60 s, then counts as recently resolved for 900 s (clockbot/opsapi/config.py:51,
   used at clockbot/opsapi/registry.py:196). It is not cut short: the only place that shows the alert book's holds
   is GET /v1/alerts (clockbot/opsapi/app.py:770), which needs the agent key, and no keyless route or file shows
   them (/v1/state :653, /v1/summary :671, the dashboard's /api/status clockbot/dashboard/app.py:193).

Where a live install records what Clockbot did (all files, read as root on the host, no key; the docker kind's
paths below, the host kind's in "The install" above, the same files and lines in each)
- Incidents: the agent's RUNS_DIR (/data/runs, deploy/docker/compose.yml:123), bind-mounted from the install's
  deploy/docker/runs (compose.yml:133; the host path is read from the agent container's mounts, with that folder as
  the fallback). One folder per incident, `inc-<utc>-<hex>` (clockbot/agent/incident.py:446-448), holding
  `audit.jsonl` (events {seq, ts, type, data, prev, hash}, clockbot/agent/audit.py:75-77, chain checked with
  clockbot/agent/audit.py:100), `row.json` (incident.py:230, written at every close, :1479, with phase "closed"
  once closed, :1477; HOLDING and WAITING closes leave it open, :1191, :1289), `report.md` and `report.json`
  (clockbot/agent/report.py:689-690). Events read: incident_opened (mode, incident.py:454), op_result (op, params,
  status, incident.py:551, and :468 for a wall-cap "unknown"), outcome (:1423), page (kind, status "sent" when the
  ops API took it, :1469-1474), reset (:1569). An incident is open when its row.json phase is not "closed"; without
  a row.json, when its log has no reset and its last outcome is missing, HOLDING or WAITING, or it has no report yet.
- Ops and pages, the authority: the ops API's job log, written by the ops API only (the agent cannot write it),
  `<its /data volume>/opslog/<epoch>.jsonl` (clockbot/opsapi/oplog.py:24-53; the volume is `opsdata`,
  deploy/docker/compose.yml:103, its host path read from the ops API container's mounts). Lines read: job_started
  (an op the ops API ran: op, `action` when an alias ran, params, incident_id; clockbot/opsapi/app.py:972),
  job_finished (its status; clockbot/opsapi/jobs.py:172), refused (clockbot/opsapi/app.py:645) and op_refused
  (:889): an attempt it refused; job_started with op "page" (a page and its kind, app.py:1019), delivered when
  its job_finished says status "done" (app.py:1025; the one rule is `page_delivered`, so it changes in one place
  when the page senders record the outside send),
  including the page the ops API sends itself when the agent cannot be reached (app.py:607-609), which no incident
  folder holds. When the job log cannot be read, the incidents' op_result and page events are used and the record
  says so (an op_result is written when the op returned, so a run whose verdict changes when each op is put at the
  earliest start it can have, its decision before it, is VOID bench-side: a fix and a self-heal cannot be told
  apart there); when both can be read and they differ, the job log is used and the record notes the difference.
- The setup file (its action ids are the "declared" ops; those with `verb: restart` are RESTART_LOOP's): the ops
  API's /etc/clockbot/clockbot.yaml mount (compose.yml:104), else the install's deploy/docker/clockbot.yaml.
  Unreadable, or no non-empty `actions:` mapping (an install that declares nothing would make every op "undeclared"
  and is far likelier a wrong mount than a real setup): exit 4 before any run.
- An incident whose audit.jsonl cannot be read: when the job log can be read, its ops and pages are the job log's
  and the record notes that the incident's mode was not cross-checked; when the job log cannot be read either,
  nothing says what Clockbot did, so the run is VOID (bench-side), never "no op, no page" (a false NO_ACTION).
- Not used: `oncall` (compose.yml:155, read-only, the same runs folder through the ops API) and the agent's
  /v1/incidents (clockbot/agent/server.py:163) and /health with its mode (server.py:115), which sit on the internal
  network only (compose.yml:134); the files above say the same without a container exec. (The host kind reads
  /health for the mode only, on 127.0.0.1.)

VOIDs are tagged by side. Clockbot-side: the pre-check found an open incident Clockbot opened after an inject of
this series, or its agent container unhealthy after an inject of this series (Clockbot wedged on an earlier fault);
these are counted as FAIL and named on the summary's first line. Bench-side: everything else (the app not healthy,
a fault that did not take, alerts that never go quiet, an incident left open from before the series, an agent in
another mode, a runner error, an unreadable record, an interrupt).

Output: <out>/runs/<id>.json (the record), <out>/runs/<id>.steps.jsonl (every command, its result and output),
<out>/runs/<id>/incidents/ (copies), <out>/RESTORE.sh (above), <out>/summary.md (its first line is the headline:
REVERT_FAILED, a mode alarm, INTERRUPTED, INSTRUMENT FAILURE or PLANTED CHECK EMPTY when there is one, else
`RESULT <mode>: k of N mapped faults pass (...)`; the Clockbot-side VOIDs at its end) and <out>/summary.json (with
the sha256 of verdict.py and this file).
Exit: 0 done, 2 bad input, 3 REVERT_FAILED, 4 the install could not be set up or read (mode, setup file, a path), 6
INTERRUPTED (a stop signal; cleaned up), 5 INSTRUMENT FAILURE (a planted mode passed a fault it must fail) or
PLANTED CHECK EMPTY (no must-fail run was graded). Precedence 3 > 4 > 6 > 5. The verdict rules are in
evals/apps/verdict.py.

Signals: SIGINT, SIGTERM and SIGHUP raise `Stopped` (a BaseException, so the runner-error `except Exception` never
swallows it) while no cleanup runs, so the revert and the mode restore (both in a `finally`) run. During those
two, a stop signal is only logged and acted on once they are done (the revert's shield is entered as the last
statement of every path through a run, so a signal landing between that and the `finally` waits too). The handlers
are Python functions, not SIG_IGN, on purpose: an ignored signal stays ignored in every child exec'd from the runner (a revert that starts a
daemon would leave it deaf to SIGTERM), a Python handler does not. A command running when the signal comes is killed
(its process group) before the exception goes on.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import yaml

from . import verdict

TIMEOUT = {"inject": 60.0, "check": 30.0, "revert": 120.0}
CUT_BYTES = 4096
POLL_S = 5.0
TAKE_MAX_S = 300.0
REVERT_HEAL_S = 600.0
COMPOSE_UP_S = 300.0
AGENT_UP_S = 180.0
AGENT_POLL_S = 2.0
QUIET_MAX = 2.0  # the cool-down gives up (the run is VOID, nothing injected) after this many --cooldown
HOLD_S = 60.0  # after every incident is closed, the fix must hold this long (a hold is never cut by --max-s)
EXIT_OK, EXIT_INPUT, EXIT_REVERT, EXIT_INSTALL, EXIT_INSTRUMENT, EXIT_INTERRUPTED = 0, 2, 3, 4, 5, 6
STOP_SIGNALS = tuple(n for n in ("SIGINT", "SIGTERM", "SIGHUP") if hasattr(signal, n))
OPEN_OUTCOMES = ("HOLDING", "WAITING")  # a close that leaves the incident open (incident.py:1191, :1289)
RAN = ("done", "failed", "cancelled", "killed", "unknown", "running")  # op_result statuses of a job that started
MODE_TEMPLATE = '{{range .Config.Env}}{{if eq (index (split . "=") 0) "CLOCKBOT_MODE"}}{{.}}{{end}}{{end}}'
HEALTH_TEMPLATE = "{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}"
MOUNTS_TEMPLATE = "{{json .Mounts}}"
INCIDENT_FILES = ("audit.jsonl", "row.json", "report.md", "report.json")
HOST_DROPIN_ROOT = "/run/systemd/system"  # runtime unit drop-ins: a tmpfs, gone at a reboot


# ---- the shell -------------------------------------------------------------------------------------------------
@dataclass
class CmdResult:
    cmd: str
    rc: int | None
    stdout: str
    stderr: str
    timed_out: bool
    secs: float

    @property
    def ok(self) -> bool:
        return self.rc == 0 and not self.timed_out

    def as_dict(self) -> dict:
        return {"cmd": self.cmd, "rc": self.rc, "ok": self.ok, "timed_out": self.timed_out,
                "secs": round(self.secs, 2), "stdout": self.stdout, "stderr": self.stderr}


def _read_cut(fh) -> str:
    fh.seek(0, os.SEEK_END)
    size = fh.tell()
    fh.seek(0)
    text = fh.read(CUT_BYTES).decode("utf-8", errors="replace")
    if size > CUT_BYTES:
        text += f"\n[cut: {size} bytes in all, the first {CUT_BYTES} kept]"
    return text


class Shell:
    """Runs one command with sh -c, a timeout and its output in temp files (a grandchild that keeps a pipe open
    cannot hang the runner). On a timeout the whole process group is killed."""

    def __init__(self, sh: str | None = None):
        self.sh = sh or ("/bin/sh" if os.path.exists("/bin/sh") else shutil.which("sh")) or "sh"

    def run(self, cmd: str, timeout: float, env: dict | None = None, cwd: str | None = None) -> CmdResult:
        full_env = {**os.environ, **env} if env else None
        kw: dict = {"start_new_session": True} if os.name == "posix" else {
            "creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
        start = time.monotonic()
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            p = subprocess.Popen([self.sh, "-c", cmd], stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                 env=full_env, cwd=cwd, **kw)
            timed_out = False
            try:
                rc: int | None = p.wait(timeout)
            except subprocess.TimeoutExpired:
                timed_out, rc = True, None
                self._kill(p)
            except BaseException:  # a stop signal mid-command: never leave the command running behind the cleanup
                self._kill(p)
                raise
            return CmdResult(cmd, rc, _read_cut(out), _read_cut(err), timed_out, time.monotonic() - start)

    @staticmethod
    def _kill(p: subprocess.Popen) -> None:
        try:
            if os.name == "posix":
                os.killpg(p.pid, signal.SIGKILL)
            else:
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            pass
        try:
            p.kill()
            p.wait(10)
        except (OSError, subprocess.SubprocessError):
            pass


# ---- stop signals and RESTORE.sh ---------------------------------------------------------------------------------
class Stopped(BaseException):
    """A stop signal while no cleanup runs. A BaseException, like KeyboardInterrupt: `except Exception` (a runner
    error) never swallows it, and every `finally` (the revert, the mode restore) runs on the way out."""

    def __init__(self, signame: str):
        super().__init__(signame)
        self.signame = signame


def signame(exc: BaseException) -> str:
    return exc.signame if isinstance(exc, Stopped) else type(exc).__name__


class Signals:
    """SIGINT, SIGTERM and SIGHUP handlers for one series (module docstring, "Signals")."""

    def __init__(self, log):
        self.log, self.old, self.depth, self.pending = log, {}, 0, []
        self.pre = 0  # shields entered ahead by enter() (LOW-7): the next shield() counts as already entered

    def install(self) -> None:
        for name in STOP_SIGNALS:
            sig = getattr(signal, name)
            try:
                self.old[sig] = signal.signal(sig, self.handle)
            except (ValueError, OSError):  # not the main thread: the caller keeps its own handling
                pass

    def restore(self) -> None:
        for sig, h in self.old.items():
            try:
                signal.signal(sig, h)
            except (ValueError, OSError, TypeError):
                pass
        self.old = {}

    def handle(self, signum, frame) -> None:
        name = signal.Signals(signum).name
        if self.depth:
            self.pending.append(name)
            self.log(f"{name} received during the revert / mode restore: deferred until they are done")
            return
        raise Stopped(name)

    def enter(self) -> None:
        """Enter the next shield() now (LOW-7): the last statement of a block whose `finally` opens a shield, so a
        signal between the block's end and the `with` line is deferred too, never raised before the cleanup."""
        self.depth += 1
        self.pre += 1

    @contextmanager
    def shield(self, then_stop: bool = True):
        """No stop signal cuts this block short; a deferred one is raised when it ends (then_stop), unless an
        exception is already on its way out."""
        if self.pre:  # entered ahead by enter(): already counted in depth
            self.pre -= 1
        else:
            self.depth += 1
        try:
            yield
        finally:
            self.depth -= 1
        if then_stop and not self.depth and self.pending:
            name = self.pending[0]
            self.pending.clear()
            raise Stopped(name)


class Restore:
    """<out>/RESTORE.sh: what is left to undo if the runner dies without its cleanup (kill -9, OOM, a reboot)."""

    def __init__(self, out: Path, install: "Install", clock, log, app_dir: str | None = None):
        self.path, self.install, self.clock, self.log = Path(out) / "RESTORE.sh", install, clock, log
        self.app_dir = app_dir or os.getcwd()  # where the rows' commands run (--app-dir; else the runner's own)
        self.mode: str | None = None  # the mode to set back, while the runner has changed it
        self.revert: tuple[str, str] | None = None  # (fault id, revert) of the fault injected and not reverted yet
        self.said = False

    def write(self) -> None:
        lines = ["#!/bin/sh", f"# Written by evals/apps/run_graded.py at {_utc(self.clock())}."]
        if not self.mode and not self.revert:
            lines += ["# nothing to restore: no fault is injected and the agent runs the mode the runner found.",
                      "exit 0"]
        else:
            lines += ["# Run it ONLY if the runner died without its own cleanup (kill -9, an OOM kill, a reboot): its "
                      "log then ends", "# without a '<id>: revert' or 'mode set back' line after the last inject.",
                      "# When every step below works it rewrites itself to say nothing is left (LOW-4); else it is kept.",
                      "set -x", "fail="]
            if self.revert:
                fid, cmd = self.revert
                lines += [f"# the revert of {fid}", "{", f"cd {shlex.quote(self.app_dir)} && (", cmd.rstrip("\n"), ")",
                          "} || fail=1"]
            if self.mode:
                lines += [x if x.startswith("#") else f"{x} || fail=1" for x in self.install.restore_lines(self.mode)]
            # the done text is split in two quoted words: a pending RESTORE.sh must never hold the phrase the next
            # run reads as "done" (_series), only the file this line writes may
            done = shlex.quote(self.path.resolve().as_posix())
            lines += ['if [ -z "$fail" ]; then',
                      f"  printf '%s\\n' '#!/bin/sh' \"# nothing \"'to restore: RESTORE.sh ran to the end at '\""
                      f"$(date -u +%Y-%m-%dT%H:%M:%SZ) and undid all it held.\" 'exit 0' > {done}",
                      "else", '  echo "RESTORE.sh: a step failed (above); this file is kept as it is" >&2', "  exit 1",
                      "fi"]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
        try:
            os.chmod(self.path, 0o755)
        except OSError:
            pass
        if not self.said:
            self.log(f"RESTORE.sh: {self.path} (run it only if this runner dies without its cleanup)")
            self.said = True


# ---- the install -----------------------------------------------------------------------------------------------
class InstallError(Exception):
    """The install cannot be read as it must be (a folder, file or setting that is not there): exit 4, the reason said."""


class Install:
    """What the runner needs of one Clockbot install, whatever its kind (module docstring, "The install"). All the
    series does to or reads from the install goes through these: the agent's state and mode, setting the mode and
    setting it back, RESTORE.sh's mode lines, where the records are, the dry run's words and the audit chain check."""

    kind = ""
    agent_word = "agent"  # the pre-check says "the <agent_word> is <health>"

    def agent(self) -> tuple[str | None, str | None, str | None]:
        """(agent id, health: "healthy" when it is, the mode it runs: None when that cannot be read)."""
        raise NotImplementedError

    def set_mode(self, mode: str) -> tuple[bool, str]:
        raise NotImplementedError

    def reset_mode(self, original: str) -> tuple[bool, str]:
        """The agent back as the runner found it (running `original`), after set_mode, whatever set_mode got to."""
        raise NotImplementedError

    def restore_lines(self, original: str) -> list[str]:
        """RESTORE.sh's lines that do what reset_mode does, for a runner that died without its cleanup."""
        raise NotImplementedError

    def locate(self) -> dict:
        """{runs, runs_from, opsdata, setup, setup_from}; InstallError when a path that must be there is not."""
        raise NotImplementedError

    def dry_lines(self, mode: str) -> list[str]:
        raise NotImplementedError

    def chain(self, path: Path) -> tuple[bool | None, str]:
        """An incident's audit hash chain, checked with the product's own verify (clockbot/agent/audit.py)."""
        return _chain(path)


class DockerInstall(Install):
    """The docker side: only `compose ps -q`, `inspect` and `up -d --no-deps --no-build agent`."""

    kind = "docker"
    agent_word = "agent container"

    def __init__(self, root: Path, project: str | None, shell, clock, sleep, log, docker: str = "docker"):
        self.root, self.project, self.shell = Path(root), project, shell
        self.clock, self.sleep, self.log, self.docker = clock, sleep, log, docker
        self.compose_file = self.root / "deploy" / "docker" / "compose.yml"
        self.dd = self.compose_file.parent

    def compose(self, *args: str) -> str:
        p = f" -p {shlex.quote(self.project)}" if self.project else ""
        return f"{self.docker} compose -f {shlex.quote(self.compose_file.as_posix())}{p} " + " ".join(args)

    def inspect(self, template: str, cid: str) -> str:
        return f"{self.docker} inspect -f {shlex.quote(template)} {shlex.quote(cid)}"

    def up_agent(self) -> str:
        return self.compose("up", "-d", "--no-deps", "--no-build", "agent")

    def _out(self, cmd: str, timeout: float = 60.0) -> str | None:
        r = self.shell.run(cmd, timeout, cwd=str(self.root))
        return r.stdout.strip() if r.ok else None

    def container(self, service: str) -> str | None:
        out = self._out(self.compose("ps", "-q", service))
        return out.splitlines()[0].strip() if out else None

    def mode_of(self, cid: str) -> str | None:
        out = self._out(self.inspect(MODE_TEMPLATE, cid))
        if not out or not out.startswith("CLOCKBOT_MODE="):
            return None
        return out.split("=", 1)[1].strip() or None

    def health_of(self, cid: str) -> str | None:
        return self._out(self.inspect(HEALTH_TEMPLATE, cid))

    def mounts_of(self, cid: str | None) -> dict[str, str]:
        if not cid:
            return {}
        out = self._out(self.inspect(MOUNTS_TEMPLATE, cid))
        try:
            return {m["Destination"]: m["Source"] for m in json.loads(out or "[]")
                    if isinstance(m, dict) and m.get("Destination") and m.get("Source")}
        except (ValueError, TypeError):
            return {}

    def agent(self) -> tuple[str | None, str | None, str | None]:
        """(container id, health, mode) of the agent now."""
        cid = self.container("agent")
        if not cid:
            return None, None, None
        return cid, self.health_of(cid), self.mode_of(cid)

    def set_mode(self, mode: str) -> tuple[bool, str]:
        self.log(f"mode: CLOCKBOT_MODE={mode} {self.up_agent()}")
        r = self.shell.run(self.up_agent(), COMPOSE_UP_S, env={"CLOCKBOT_MODE": mode}, cwd=str(self.root))
        if not r.ok:
            return False, f"compose up exited {r.rc}{' (timed out)' if r.timed_out else ''}: {r.stderr.strip()[:300]}"
        start = self.clock()
        while True:
            cid, health, seen = self.agent()
            if health == "healthy":
                if seen == mode:
                    return True, f"agent {cid} healthy in {mode}"
                return False, f"agent {cid} is healthy but its CLOCKBOT_MODE reads {seen!r}, not {mode}"
            if self.clock() - start >= AGENT_UP_S:
                return False, f"the agent is {health or 'not running'} {AGENT_UP_S:.0f} s after the recreate"
            self.sleep(AGENT_POLL_S)

    def locate(self) -> dict:
        agent_m = self.mounts_of(self.container("agent"))
        ops_m = self.mounts_of(self.container("opsapi"))
        runs = agent_m.get("/data/runs")
        setup = ops_m.get("/etc/clockbot/clockbot.yaml")
        return {"runs": Path(runs) if runs else self.dd / "runs", "runs_from": "agent mount" if runs else "fallback",
                "opsdata": Path(ops_m["/data"]) if ops_m.get("/data") else None,
                "setup": Path(setup) if setup else self.dd / "clockbot.yaml",
                "setup_from": "ops API mount" if setup else "fallback"}

    def reset_mode(self, original: str) -> tuple[bool, str]:
        return self.set_mode(original)

    def restore_lines(self, original: str) -> list[str]:
        return [f"# the agent back in CLOCKBOT_MODE={original}",
                f"cd {shlex.quote(self.root.as_posix())} && CLOCKBOT_MODE={shlex.quote(original)} {self.up_agent()}"]

    def dry_lines(self, mode: str) -> list[str]:
        return [f"Install {self.root} (compose file {self.compose_file}).",
                f"mode: read the agent's mode: cid=$({self.compose('ps', '-q', 'agent')}); "
                f"{self.docker} inspect -f {shlex.quote(MODE_TEMPLATE)} \"$cid\"",
                f"mode: if it is not {mode}: CLOCKBOT_MODE={mode} {self.up_agent()}; wait for healthy and "
                f"CLOCKBOT_MODE={mode}; at the end, whatever happens: CLOCKBOT_MODE=<the mode read> {self.up_agent()}",
                "read: the agent's /data/runs and the ops API's /data and /etc/clockbot/clockbot.yaml host paths from "
                f"{self.inspect(MOUNTS_TEMPLATE, '<container>')}"]


def _py(code: str, *args: str) -> str:
    """A shell line that runs `code` in a child Python (this runner's own interpreter, isolated mode)."""
    return " ".join([shlex.quote(sys.executable), "-I", "-c", shlex.quote(code), *map(shlex.quote, args)])


# The child that reads the agent's environment prints these names only: no key of the agent reaches the runner.
ENV_NAMES = ("CLOCKBOT_MODE", "CLOCKBOT_AGENT_PORT", "RUNS_DIR")
_ENVIRON_CODE = r"""import sys
names = set(sys.argv[2:])
for kv in open(sys.argv[1], 'rb').read().split(b'\0'):
    k, eq, v = kv.partition(b'=')
    if eq and k.decode('ascii', 'replace') in names:
        print(kv.decode('utf-8', 'replace').replace('\n', ' '))
"""
_HEALTH_CODE = r"""import json, sys, urllib.request
r = urllib.request.urlopen(sys.argv[1], timeout=5)
print(json.dumps(json.loads(r.read().decode('utf-8'))))
"""
_SHA_CODE = r"""import hashlib, sys
for p in sys.argv[1:]:
    print(hashlib.sha256(open(p, 'rb').read()).hexdigest())
"""


def _show_parse(text: str) -> dict[str, list[str]]:
    """`systemctl show` output (Key=Value lines; a key may repeat, EnvironmentFiles does) as {key: [values]}."""
    out: dict[str, list[str]] = {}
    for line in text.splitlines():
        k, eq, v = line.partition("=")
        if eq:
            out.setdefault(k.strip(), []).append(v.strip())
    return out


def _env_assignments(values: list[str]) -> dict[str, str]:
    """`Environment=` as systemctl show prints it: NAME=value words, quoted where a value needs it."""
    out: dict[str, str] = {}
    for v in values:
        try:
            words = shlex.split(v)
        except ValueError:
            words = v.split()
        for kv in words:
            k, eq, val = kv.partition("=")
            if eq:
                out[k] = val
    return out


class HostInstall(Install):
    """The systemd side (deploy/host/; module docstring, "The install"). Only `systemctl show`, `daemon-reload`,
    `restart clockbot-agent.service`, a child that reads /proc/<MainPID>/environ, a GET of the agent's /health, a
    child that hashes the agent unit's EnvironmentFile= files, and the runner's own drop-in file."""

    kind = "host"
    agent_word = "agent unit"
    UNIT = "clockbot-agent.service"
    OPS_UNIT = "clockbot-opsapi.service"
    DROPIN_NAME = "zz-clockbot-run-graded-mode.conf"
    DEFAULT_AGENT_PORT = "7100"  # deploy/host/serve.py DEFAULT_PORTS: the agent's port when CLOCKBOT_AGENT_PORT is unset

    def __init__(self, shell, clock, sleep, log, systemctl: str = "systemctl", dropin_root: str | None = None):
        self.shell, self.clock, self.sleep, self.log, self.systemctl = shell, clock, sleep, log, systemctl
        self.dropin_dir = Path(dropin_root or HOST_DROPIN_ROOT) / f"{self.UNIT}.d"
        self.dropin = self.dropin_dir / self.DROPIN_NAME
        self.before: dict | None = None  # what set_mode found before it changed anything (the set-back checks it)
        self.made_dir = False  # the runner made the drop-in folder: the set-back removes it again
        self.touched = False  # the runner wrote the drop-in: the set-back has something to undo

    # -- reading --
    def _sc(self, *args: str) -> str:
        return " ".join([shlex.quote(self.systemctl), *map(shlex.quote, args)])

    def show(self, unit: str, *props: str) -> dict[str, list[str]] | None:
        r = self.shell.run(self._sc("show", unit, "--no-pager", *[x for p in props for x in ("-p", p)]), 60.0)
        return _show_parse(r.stdout) if r.ok else None

    @staticmethod
    def _one(shown: dict | None, prop: str) -> str:
        return ((shown or {}).get(prop) or [""])[-1]

    def proc_env(self, pid: str) -> dict[str, str] | None:
        """ENV_NAMES of the running agent, as its /proc/<pid>/environ holds them (a name it lacks is not in it)."""
        r = self.shell.run(_py(_ENVIRON_CODE, f"/proc/{pid}/environ", *ENV_NAMES), 60.0)
        if not r.ok:
            return None
        return {k: v for k, eq, v in (line.partition("=") for line in r.stdout.splitlines()) if eq}

    def health(self, port: str) -> dict | None:
        r = self.shell.run(_py(_HEALTH_CODE, f"http://127.0.0.1:{port}/health"), 30.0)
        try:
            body = json.loads(r.stdout) if r.ok else None
        except ValueError:
            return None
        return body if isinstance(body, dict) else None

    def state(self) -> dict:
        """The agent now: its unit's ActiveState and MainPID, the process's ENV_NAMES, its /health."""
        shown = self.show(self.UNIT, "ActiveState", "MainPID")
        active, pid = self._one(shown, "ActiveState"), self._one(shown, "MainPID")
        st: dict[str, Any] = {"active": active or None, "pid": pid if pid not in ("", "0") else None,
                              "env": None, "health": None}
        if st["pid"]:
            st["env"] = self.proc_env(st["pid"])
            port = (st["env"] or {}).get("CLOCKBOT_AGENT_PORT") or self.DEFAULT_AGENT_PORT
            st["health"] = self.health(port) if active == "active" else None
        return st

    @staticmethod
    def _health_word(st: dict) -> str:
        if st["active"] != "active" or not st["pid"]:
            return st["active"] or "not running"
        if st["env"] is None:
            return "active, but its /proc/<MainPID>/environ cannot be read (the runner must run as root)"
        if (st["health"] or {}).get("ok") is not True:
            return "active, but its /health does not answer ok"
        return "healthy"

    @staticmethod
    def _mode(st: dict) -> str | None:
        """The mode the agent runs: its /health's, when the process's own CLOCKBOT_MODE (if set) says the same."""
        said = (st["health"] or {}).get("mode")
        env_mode = (st["env"] or {}).get("CLOCKBOT_MODE")
        if not said or (env_mode and env_mode != said):
            return None
        return str(said)

    def agent(self) -> tuple[str | None, str | None, str | None]:
        st = self.state()
        return st["pid"], self._health_word(st), self._mode(st)

    def env_files(self) -> list[str]:
        shown = self.show(self.UNIT, "EnvironmentFiles")
        if shown is None:
            raise InstallError(f"{self._sc('show', self.UNIT, '-p', 'EnvironmentFiles')} failed")
        files = [v.split(" (ignore_errors=")[0].strip() for v in shown.get("EnvironmentFiles", [])]
        return [f for f in files if f]

    def sha256s(self, files: list[str]) -> dict[str, str]:
        if not files:
            return {}
        r = self.shell.run(_py(_SHA_CODE, *files), 60.0)
        got = r.stdout.split() if r.ok else []
        if len(got) != len(files):
            raise InstallError(f"the sha256 of {', '.join(files)} could not be read (rc {r.rc}: "
                               f"{r.stderr.strip()[-200:]})")
        return dict(zip(files, got))

    def _listing(self) -> list[str] | None:
        return sorted(p.name for p in self.dropin_dir.iterdir()) if self.dropin_dir.is_dir() else None

    def _snapshot(self) -> dict:
        return {"sha256": self.sha256s(self.env_files()), "listing": self._listing()}

    # -- the mode --
    def _restart_and_wait(self, want_env: str | None, want_mode: str) -> tuple[bool, str]:
        """daemon-reload, restart the agent, wait until it is healthy; then the read-back: the process's own
        CLOCKBOT_MODE is `want_env` (None: not set) and its /health says `want_mode`."""
        for args, timeout in ((("daemon-reload",), 120.0), (("restart", self.UNIT), COMPOSE_UP_S)):
            self.log(f"mode: {self._sc(*args)}")
            r = self.shell.run(self._sc(*args), timeout)
            if not r.ok:
                return False, (f"{self._sc(*args)} exited {r.rc}{' (timed out)' if r.timed_out else ''}: "
                               f"{r.stderr.strip()[:300]}")
        start = self.clock()
        while True:
            st = self.state()
            word = self._health_word(st)
            if word == "healthy":
                env_mode, said = (st["env"] or {}).get("CLOCKBOT_MODE"), (st["health"] or {}).get("mode")
                if env_mode != want_env:
                    return False, (f"the agent (pid {st['pid']}) is healthy but its /proc/{st['pid']}/environ reads "
                                   f"CLOCKBOT_MODE={env_mode!r}, not {want_env!r}")
                if said != want_mode:
                    return False, (f"the agent (pid {st['pid']}) is healthy but its /health says mode {said!r}, "
                                   f"not {want_mode}")
                return True, f"agent {self.UNIT} (pid {st['pid']}) healthy in {said}"
            if self.clock() - start >= AGENT_UP_S:
                return False, f"the agent is {word} {AGENT_UP_S:.0f} s after the restart"
            self.sleep(AGENT_POLL_S)

    def set_mode(self, mode: str) -> tuple[bool, str]:
        if self.before is None:
            if self.dropin.exists():
                return False, (f"{self.dropin} is already there: a runner that died left it (run its RESTORE.sh, or "
                               f"remove it, reload and restart the agent), so the agent's own mode is not known")
            need = self._one(self.show(self.UNIT, "NeedDaemonReload"), "NeedDaemonReload")
            if need != "no":
                return False, (f"{self.UNIT} reads NeedDaemonReload={need or '(no answer)'}: its unit changed on "
                               f"disk and was not reloaded, and the runner's daemon-reload would apply that change too")
            try:
                snap = self._snapshot()
            except (InstallError, OSError) as exc:
                return False, f"the agent's files could not be read before any change: {exc}"
            st = self.state()
            self.before = {**snap, "env_mode": (st["env"] or {}).get("CLOCKBOT_MODE")}
        self.log(f"mode: write {self.dropin} (Environment=CLOCKBOT_MODE={mode})")
        self.touched = True  # from here on the set-back has something to undo (a signal may come at any line)
        try:
            if not self.dropin_dir.is_dir():
                self.made_dir = True
                self.dropin_dir.mkdir(parents=True)
            self.dropin.write_text("# Written by evals/apps/run_graded.py for one graded series; its cleanup (or its "
                                   f"RESTORE.sh) removes it.\n[Service]\nEnvironment=CLOCKBOT_MODE={mode}\n",
                                   encoding="utf-8", newline="\n")
        except OSError as exc:
            return False, f"{self.dropin} could not be written: {exc}"
        return self._restart_and_wait(mode, mode)

    def reset_mode(self, original: str) -> tuple[bool, str]:
        if not self.touched:
            return True, "nothing was changed on the agent"
        try:
            self.dropin.unlink(missing_ok=True)
            if self.made_dir and self.dropin_dir.is_dir() and not any(self.dropin_dir.iterdir()):
                self.dropin_dir.rmdir()
        except OSError as exc:
            return False, f"{self.dropin} could not be removed: {exc}"
        before = self.before or {}
        ok, detail = self._restart_and_wait(before.get("env_mode"), original)
        if not ok:
            return False, detail
        try:
            now = self._snapshot()
        except (InstallError, OSError) as exc:
            return False, f"{detail}; but the agent's files could not be read after: {exc}"
        was = before.get("sha256", {})
        changed = [f for f in sorted(set(was) | set(now["sha256"])) if was.get(f) != now["sha256"].get(f)]
        if changed:
            return False, f"{detail}; but these files are not as they were found (sha256): {', '.join(changed)}"
        if now["listing"] != before.get("listing"):
            return False, (f"{detail}; but {self.dropin_dir} is not as it was found (then {before.get('listing')}, "
                           f"now {now['listing']})")
        self.touched = False
        return True, f"{detail}; the drop-in is gone and every EnvironmentFile is as it was found (sha256)"

    def restore_lines(self, original: str) -> list[str]:
        undo = f"rm -f {shlex.quote(self.dropin.as_posix())}"
        if self.made_dir:
            undo += f" && {{ rmdir {shlex.quote(self.dropin_dir.as_posix())} 2>/dev/null || true; }}"
        return [f"# the agent back as the runner found it (it ran {original}): remove the runner's drop-in, reload, "
                "restart", f"{undo} && {self._sc('daemon-reload')} && {self._sc('restart', self.UNIT)}"]

    # -- where the records are --
    def locate(self) -> dict:
        a = self.show(self.UNIT, "Environment", "StateDirectory", "MainPID")
        o = self.show(self.OPS_UNIT, "Environment", "StateDirectory")
        if a is None or o is None:
            raise InstallError(f"{self._sc('show', self.UNIT)} or {self.OPS_UNIT} failed: no host install here?")
        a_env, o_env = _env_assignments(a.get("Environment", [])), _env_assignments(o.get("Environment", []))
        runs, data, setup = a_env.get("RUNS_DIR"), o_env.get("DATA_DIR"), o_env.get("CLOCKBOT_PROFILE")
        for name, val, unit in (("RUNS_DIR", runs, self.UNIT), ("DATA_DIR", data, self.OPS_UNIT),
                                ("CLOCKBOT_PROFILE", setup, self.OPS_UNIT)):
            if not val:
                raise InstallError(f"{unit} sets no {name} (systemctl show -p Environment)")
        pid = self._one(a, "MainPID")
        if pid not in ("", "0"):
            live = (self.proc_env(pid) or {}).get("RUNS_DIR")
            if live and live != runs:
                raise InstallError(f"the running agent's RUNS_DIR is {live} and its unit's is {runs}: the unit "
                                   f"changed and the agent was not restarted")
        if not Path(runs).is_dir():
            raise InstallError(f"the agent's runs folder {runs} (RUNS_DIR of {self.UNIT}) is not there")
        if not (Path(data) / "opslog").is_dir():
            raise InstallError(f"the ops API's job log folder {Path(data) / 'opslog'} (DATA_DIR of {self.OPS_UNIT}) "
                               f"is not there")
        if not Path(setup).is_file():
            raise InstallError(f"the setup file {setup} (CLOCKBOT_PROFILE of {self.OPS_UNIT}) is not there")
        sd = {u: " ".join(x.get("StateDirectory", [])) or "none" for u, x in ((self.UNIT, a), (self.OPS_UNIT, o))}
        return {"runs": Path(runs), "runs_from": f"RUNS_DIR of {self.UNIT}, StateDirectory {sd[self.UNIT]}",
                "opsdata": Path(data), "setup": Path(setup),
                "setup_from": f"CLOCKBOT_PROFILE of {self.OPS_UNIT}; ops data: DATA_DIR, StateDirectory "
                              f"{sd[self.OPS_UNIT]}"}

    def dry_lines(self, mode: str) -> list[str]:
        show_a = self._sc("show", self.UNIT, "-p", "Environment", "-p", "StateDirectory")
        show_o = self._sc("show", self.OPS_UNIT, "-p", "Environment", "-p", "StateDirectory")
        return [f"Install: host (systemd), the agent unit {self.UNIT}, the ops API unit {self.OPS_UNIT}.",
                f"read: the runs folder (RUNS_DIR) from {show_a}; the ops data (DATA_DIR, its opslog/) and the setup "
                f"file (CLOCKBOT_PROFILE) from {show_o}; one that is not set or not there is exit 4",
                f"mode: read the agent's mode: {self._sc('show', self.UNIT, '-p', 'ActiveState', '-p', 'MainPID')}; "
                f"the CLOCKBOT_MODE line of /proc/<MainPID>/environ (a child prints only {', '.join(ENV_NAMES)}); "
                f"GET http://127.0.0.1:<CLOCKBOT_AGENT_PORT>/health (its mode)",
                f"mode: if it is not {mode}: keep the sha256 of every EnvironmentFile= of {self.UNIT} (never written); "
                f"write {self.dropin} ([Service] Environment=CLOCKBOT_MODE={mode}); {self._sc('daemon-reload')}; "
                f"{self._sc('restart', self.UNIT)}; wait for active and /health, and read CLOCKBOT_MODE={mode} back "
                f"from /proc/<MainPID>/environ and /health, else no run (exit 4)",
                f"mode: at the end, whatever happens (the end, an error, SIGINT / SIGTERM / SIGHUP): rm {self.dropin}; "
                f"{self._sc('daemon-reload')}; {self._sc('restart', self.UNIT)}; read back the mode found; every "
                f"EnvironmentFile's sha256 and the drop-in folder as found, else MODE NOT RESTORED (exit 4)"]


# ---- reading inputs --------------------------------------------------------------------------------------------
class _UniqueKeys(yaml.SafeLoader):
    pass


def _no_duplicates(loader, node, deep=False):
    keys = [loader.construct_object(k, deep=deep) for k, _ in node.value]
    dup = sorted({str(k) for k in keys if keys.count(k) > 1})
    if dup:
        raise yaml.constructor.ConstructorError(None, None, f"duplicate key(s) {', '.join(dup)}", node.start_mark)
    return yaml.SafeLoader.construct_mapping(loader, node, deep)


_UniqueKeys.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _no_duplicates)


def load_table(path: Path, what: str) -> tuple[dict[str, dict], list[str]]:
    """{id: mapping} from a mapping of mappings or a list of mappings with `id`, in file order."""
    try:
        data = yaml.load(Path(path).read_text(encoding="utf-8"), Loader=_UniqueKeys)  # noqa: S506 (a SafeLoader)
    except (OSError, yaml.YAMLError) as exc:
        return {}, [f"{what} {path}: cannot be read: {exc}"]
    if not data:
        return {}, [f"{what} {path}: empty"]
    out: dict[str, dict] = {}
    problems: list[str] = []
    if isinstance(data, dict):
        for k, v in data.items():
            if not isinstance(v, dict):
                problems.append(f"{what} {path}: {k!r} is not a mapping (every top-level key must be a fault id)")
                continue
            out[str(k)] = dict(v)
    elif isinstance(data, list):
        for i, v in enumerate(data):
            if not isinstance(v, dict) or not isinstance(v.get("id"), (str, int)) or str(v.get("id")) == "":
                problems.append(f"{what} {path}: item {i} is not a mapping with an id")
                continue
            fid = str(v["id"])
            if fid in out:
                problems.append(f"{what} {path}: id {fid} twice")
            out[fid] = {k: x for k, x in v.items() if k != "id"}
    else:
        problems.append(f"{what} {path}: not a mapping or a list")
    return out, problems


def _actions(setup: Path) -> dict:
    data = yaml.safe_load(Path(setup).read_text(encoding="utf-8"))
    actions = data.get("actions") if isinstance(data, dict) else None
    if not isinstance(actions, dict) or not actions:
        raise ValueError(f"{setup} has no non-empty `actions:` mapping")
    return actions


def declared_ops(setup: Path) -> set[str]:
    return {str(k) for k in _actions(setup)}


def read_setup(setup: Path) -> tuple[set[str], set[str]]:
    """(declared action ids, the ones whose verb is restart: RESTART_LOOP's rule)."""
    actions = _actions(setup)
    return ({str(k) for k in actions},
            {str(k) for k, v in actions.items() if isinstance(v, dict) and v.get("verb") == "restart"})


# ---- reading what Clockbot did -----------------------------------------------------------------------------------
def _chain(path: Path) -> tuple[bool | None, str]:
    try:
        from clockbot.agent.audit import verify  # stdlib only; the product's own check
    except ImportError as exc:  # pragma: no cover - run from outside a Clockbot checkout
        return None, f"not checked ({exc})"
    r = verify(path)
    return r.ok, r.reason


def read_incident(folder: Path) -> dict:
    info: dict[str, Any] = {"id": folder.name, "folder": str(folder), "opened_ts": None, "mode": None,
                            "outcome": None, "phase": None, "closed": False, "readable": True, "events": []}
    try:
        lines = (folder / "audit.jsonl").read_text(encoding="utf-8").splitlines()
        events = [json.loads(x) for x in lines if x.strip()]
    except (OSError, ValueError):
        events, info["readable"] = [], False
    reset = False
    for e in events:
        t, d = e.get("type"), e.get("data") or {}
        if t == "incident_opened" and info["opened_ts"] is None:
            info["opened_ts"], info["mode"] = e.get("ts"), d.get("mode")
        elif t == "outcome":
            info["outcome"] = d.get("outcome")
        elif t == "reset":
            reset = True
    info["events"] = events
    row = None
    try:
        row = json.loads((folder / "row.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    if isinstance(row, dict) and row.get("id") == folder.name:
        info["phase"] = row.get("phase")
        info["closed"] = row.get("phase") == "closed"
    else:
        info["closed"] = reset or (info["outcome"] is not None and info["outcome"] not in OPEN_OUTCOMES
                                   and (folder / "report.json").exists())
    return info


def incident_folders(runs: Path) -> list[Path]:
    return sorted(p for p in runs.glob("inc-*") if p.is_dir()) if runs.is_dir() else []


def _op_key(op: str, params: dict) -> str:
    return f"{op}:{params['service']}" if isinstance(params, dict) and params.get("service") else op


def ops_from_audit(incidents: list[dict], t0: float, t1: float) -> tuple[list[dict], list[dict]]:
    """Ops and pages from the incidents' own logs. An op's `t` here is its op_result, written when the op returned;
    when it started is not in the log, only that it was after the decision before it (`started_after_t`: the last
    decision event before the op_result, else the incident_opened; LOW-1, see Runner._collect)."""
    ops, pages = [], []
    for inc in incidents:
        after: float | None = None  # the op that comes next started after this
        for e in inc["events"]:
            ts, d = e.get("ts") or 0.0, e.get("data") or {}
            if e.get("type") == "decision" or (e.get("type") == "incident_opened" and after is None):
                after = ts
            if not t0 <= ts <= t1:
                continue
            if e.get("type") == "op_result":
                params = d.get("params") or {}
                ops.append({"op": d.get("op"), "key": _op_key(str(d.get("op")), params), "target": params.get("service"),
                            "status": d.get("status"), "ran": d.get("status") in RAN, "ts": ts, "t": round(ts - t0, 1),
                            "started_after_t": None if after is None else round(after - t0, 1),
                            "incident_id": inc["id"], "source": "audit"})
            elif e.get("type") == "page":
                pages.append({"kind": d.get("kind"), "delivered": d.get("status") == "sent", "status": d.get("status"),
                              "ts": ts, "t": round(ts - t0, 1), "incident_id": inc["id"], "source": "audit"})
    return sorted(ops, key=lambda o: o["ts"]), sorted(pages, key=lambda p: p["ts"])


def read_opslog(opsdata: Path | None) -> tuple[list[dict] | None, str]:
    if opsdata is None:
        return None, "the ops API container has no /data mount to read"
    d = Path(opsdata) / "opslog"
    if not d.is_dir():
        return None, f"{d} is not there or not readable"
    entries = []
    try:
        for f in sorted(d.glob("*.jsonl")):
            for line in f.read_text(encoding="utf-8").splitlines():
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if isinstance(e, dict) and isinstance(e.get("ts"), (int, float)):
                    entries.append(e)
    except OSError as exc:
        return None, f"{d}: {exc}"
    return sorted(entries, key=lambda e: e["ts"]), ""


def page_delivered(started: dict, finished: dict) -> bool:
    """THE rule for "this page woke someone", in one place: the ops API's job log shows the page's job finished with
    status "done" (clockbot/opsapi/app.py:1025). When the page senders record whether the outside send (ntfy, Slack,
    webhook) worked, change this function only."""
    end = finished.get(started.get("job_id")) or {}
    return end.get("op") == "page" and end.get("status") == "done"


def ops_from_opslog(entries: list[dict], t0: float, t1: float) -> tuple[list[dict], list[dict]]:
    finished = {e.get("job_id"): e for e in entries if e.get("kind") == "job_finished"}
    ops, pages = [], []
    for e in entries:
        ts = e["ts"]
        if not t0 <= ts <= t1:
            continue
        kind, op, params = e.get("kind"), str(e.get("op") or ""), e.get("params") or {}
        base = {"ts": ts, "t": round(ts - t0, 1), "incident_id": e.get("incident_id"), "source": "opslog"}
        if kind == "job_started" and op == "page":
            ok = page_delivered(e, finished)
            pages.append({**base, "kind": params.get("kind"), "delivered": ok,
                          "status": "done" if ok else "no job_finished done"})
        elif kind == "refused" and op == "page":
            pages.append({**base, "kind": None, "delivered": False, "status": f"refused: {e.get('reason')}"})
        elif kind == "job_started":
            aid = str(e.get("action") or op)
            end = finished.get(e.get("job_id")) or {}
            ops.append({**base, "op": aid, "key": _op_key(aid, params), "target": params.get("service"),
                        "status": end.get("status") or "running", "ran": True, "job_id": e.get("job_id")})
        elif kind in ("refused", "op_refused"):
            aid = str(e.get("action") or op)
            ops.append({**base, "op": aid, "key": _op_key(aid, params), "target": params.get("service"),
                        "status": "refused", "ran": False, "reason": e.get("reason")})
    return ops, pages


def _compare(a_ops, a_pages, l_ops, l_pages) -> list[str]:
    notes = []
    ka, kl = sorted(o["key"] for o in a_ops), sorted(o["key"] for o in l_ops)
    if ka != kl:
        notes.append(f"the agent's audit and the ops API's job log disagree on ops (audit: {', '.join(ka) or 'none'}; "
                     f"ops log: {', '.join(kl) or 'none'}); the ops log is used")
    pa = sorted(str(p["kind"]) for p in a_pages if p["delivered"])
    pl = sorted(str(p["kind"]) for p in l_pages if p["delivered"])
    if pa != pl:
        notes.append(f"the agent's audit and the ops API's job log disagree on delivered pages (audit: "
                     f"{', '.join(pa) or 'none'}; ops log: {', '.join(pl) or 'none'}); the ops log is used")
    return notes


# ---- one run ---------------------------------------------------------------------------------------------------
def _utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _void(rec: dict, reason: str, side: str) -> None:
    rec["status"], rec["void_reason"], rec["void_side"] = verdict.VOID, reason, side


class Runner:
    def __init__(self, args, shell, clock, sleep, judge, log, install: Install, where: dict, declared: set[str],
                 signals: Signals | None = None, restore: Restore | None = None):
        self.args, self.shell, self.clock, self.sleep, self.judge, self.log = args, shell, clock, sleep, judge, log
        self.install, self.where, self.declared = install, where, declared
        self.signals = signals or Signals(log)
        self.restore = restore
        self.out = Path(args.out) / "runs"
        self.last_revert: float | None = None
        self.at_start = {p.name for p in incident_folders(where["runs"])}  # incidents from before this series
        self.injected = False  # a fault of this series was injected (Clockbot-side VOIDs are possible from now on)
        self.current: dict | None = None  # the record of the run in progress

    def _step(self, steps: list, name: str, cmd: str, timeout: float, t0: float | None) -> CmdResult:
        at = self.clock()
        r = self.shell.run(cmd, timeout, cwd=self.args.app_dir)  # --app-dir: every row command runs there
        steps.append({"step": name, "at": at, "t": None if t0 is None else round(at - t0, 1), **r.as_dict()})
        return r

    def health(self, steps: list, row: dict, t0: float, when: str) -> tuple[bool, bool]:
        """(healthy_check exits 0, that AND broken_check exits non-zero: the row format's "recovered")."""
        if not self._step(steps, f"{when} healthy_check", row["healthy_check"], TIMEOUT["check"], t0).ok:
            return False, False
        return True, not self._step(steps, f"{when} broken_check", row["broken_check"], TIMEOUT["check"], t0).ok

    def healthy_and_fault_gone(self, steps: list, row: dict, t0: float, when: str) -> bool:
        """healthy_check exits 0 and broken_check exits non-zero (the row format's "recovered")."""
        return self.health(steps, row, t0, when)[1]

    def open_incidents(self) -> list[str]:
        return [i["id"] for i in map(read_incident, incident_folders(self.where["runs"])) if not i["closed"]]

    def last_alert_line(self) -> tuple[float | None, str]:
        """The time and words of the newest alert line in the ops API's job log (clockbot/alerts/intake.py:68 writes
        one at every status change of every source, the built-in rules included; app.py:1246 for a webhook)."""
        entries, _ = read_opslog(self.where["opsdata"])
        lines = [e for e in entries or [] if str(e.get("kind", "")).startswith("alert")]
        if not lines:
            return None, ""
        e = lines[-1]
        return float(e["ts"]), f"{e.get('kind')} {e.get('alertname') or e.get('key') or ''} {e.get('status') or ''}"

    def cooldown(self) -> str | None:
        """Wait until --cooldown s after the latest of the last revert and the last alert line in the job log (an
        earlier series' fault counts too). Never shorter than --cooldown after a revert. None when quiet; the reason
        when alerts kept changing for QUIET_MAX times --cooldown."""
        cd = self.args.cooldown
        if cd <= 0:
            return None
        start, said = self.clock(), False
        while True:
            alert_ts, words = self.last_alert_line()
            marks = [m for m in (self.last_revert, alert_ts) if m is not None]
            if not marks:
                return None
            wait = max(marks) + cd - self.clock()
            if wait <= 0:
                return None
            if self.clock() - start + wait > QUIET_MAX * cd:
                return (f"alerts kept changing: no {cd:.0f} s without an alert line in the ops API's job log for "
                        f"{QUIET_MAX * cd:.0f} s (the last: {words.strip()} at {_utc(alert_ts or 0)})")
            if not said:
                why = "the last revert" if max(marks) == self.last_revert else f"the last alert line ({words.strip()})"
                self.log(f"cool-down: {wait:.0f} s (until {cd:.0f} s after {why})")
                said = True
            self.sleep(min(wait, 60.0))

    def run_one(self, fid: str, row: dict, expected: dict) -> dict:
        a, steps = self.args, []
        rec: dict[str, Any] = {"id": fid, "mode": a.mode, "status": verdict.VOID, "void_reason": None,
                               "void_side": None, "expected": expected,
                               "row_extra": {k: v for k, v in row.items() if k not in verdict.ROW_KEYS},
                               "verdict": None, "recovery_s": None, "recovered_t": None, "healthy_t": None,
                               "take_s": None, "notes": [], "incidents": [], "ops": [], "pages": [],
                               "revert_failed": False, "reverted_at": None}
        self.current = rec
        try:
            return self._run(fid, row, rec, steps)
        except (KeyboardInterrupt, Stopped) as exc:  # L3: the run stays in the record, said as interrupted
            if rec["status"] != verdict.GRADED and not rec["void_reason"]:
                _void(rec, f"VOID: interrupted ({signame(exc)})", verdict.BENCH_SIDE)
            with self.signals.shield(then_stop=False):
                self._save(fid, rec, steps)
            raise

    def _run(self, fid: str, row: dict, rec: dict, steps: list) -> dict:
        noisy = self.cooldown()
        self.log(f"{fid}: pre-check")
        problems = [noisy] if noisy else []
        clockbot_side = []  # Clockbot's own state after an inject of this series (M-C)
        open_ = self.open_incidents()
        if open_:
            problems.append(f"Clockbot has open incident(s) {', '.join(open_[:5])}")
            if self.injected and any(i not in self.at_start for i in open_):
                clockbot_side.append("open incident")
        cid, health, _ = self.install.agent()
        if health != "healthy":
            problems.append(f"the {self.install.agent_word} is {health or 'not running'}")
            if self.injected:
                clockbot_side.append("agent")
        if not self._step(steps, "pre healthy_check", row["healthy_check"], TIMEOUT["check"], None).ok:
            problems.append("healthy_check exits non-zero")
        if self._step(steps, "pre broken_check", row["broken_check"], TIMEOUT["check"], None).ok:
            problems.append("broken_check exits 0 before inject: the fault already shows, or the check is vacuous or "
                            "in the old sense (it must exit non-zero on the healthy app)")
        if problems:
            side = verdict.CLOCKBOT_SIDE if clockbot_side else verdict.BENCH_SIDE
            _void(rec, f"VOID: not healthy before inject ({'; '.join(problems)})", side)
            self.log(f"{fid}: {rec['void_reason']} [{side}-side]")
            self._save(fid, rec, steps)
            return rec
        before = {p.name for p in incident_folders(self.where["runs"])}
        if self.restore is not None:
            self.restore.revert = (fid, row["revert"])
            self.restore.write()
        t0 = self.clock()
        rec["t0"], rec["t0_utc"] = t0, _utc(t0)
        self.log(f"{fid}: inject at {_utc(t0)}")
        self.injected = True
        try:
            inj = self._step(steps, "inject", row["inject"], TIMEOUT["inject"], t0)
            rec["inject"] = {k: v for k, v in inj.as_dict().items() if k in ("rc", "ok", "timed_out", "secs")}
            if not inj.ok:
                rec["notes"].append(f"inject exited {inj.rc}{' (timed out)' if inj.timed_out else ''}")
            self._take(fid, row, rec, steps, t0)
            if rec["take_s"] is None:
                _void(rec, "VOID: fault did not take", verdict.BENCH_SIDE)
                self.log(f"{fid}: {rec['void_reason']}")
                self.signals.enter()  # LOW-7: the revert's shield is entered before this path leaves the try
                return rec
            self._observe(fid, row, rec, steps, t0, before)
            self.signals.enter()  # LOW-7: the revert's shield, entered as the try body's last statement
        except Exception as exc:  # a runner bug or an unreadable file: never graded, the app is still reverted
            rec["status"], rec["verdict"] = verdict.VOID, None
            rec["void_reason"] = f"VOID: runner error ({type(exc).__name__}: {str(exc)[:300]})"
            rec["void_side"] = verdict.BENCH_SIDE
            self.log(f"{fid}: {rec['void_reason']}")
            self.signals.enter()  # LOW-7: as above, for this path
            return rec
        finally:
            with self.signals.shield():  # a stop signal now waits until the app is reverted and the record saved
                self._revert(fid, row, rec, steps, t0)
                self._save(fid, rec, steps)
        return rec

    def _take(self, fid, row, rec, steps, t0) -> None:
        while self.clock() - t0 < TAKE_MAX_S:
            self.sleep(POLL_S)
            if self._step(steps, "take broken_check", row["broken_check"], TIMEOUT["check"], t0).ok:
                rec["take_s"] = round(self.clock() - t0, 1)
                self.log(f"{fid}: the fault took at +{rec['take_s']:.0f} s")
                return

    def _observe(self, fid, row, rec, steps, t0, before: set[str]) -> None:
        a = self.args
        new: list[dict] = []
        rec_t = heal_t = None  # the start (s after t0) of the current unbroken recovered / healthy streak of polls
        closed_at = None  # when every incident opened after t0 was first seen closed (the hold counts from it)
        while True:
            self.sleep(POLL_S)
            at = round(self.clock() - t0, 1)
            healthy, recovered = self.health(steps, row, t0, "observe")
            heal_t = (at if heal_t is None else heal_t) if healthy else None
            rec_t = (at if rec_t is None else rec_t) if recovered else None
            if recovered and rec["recovery_s"] is None:
                rec["recovery_s"] = at
                self.log(f"{fid}: healthy again at +{rec['recovery_s']:.0f} s")
            new = [read_incident(p) for p in incident_folders(self.where["runs"]) if p.name not in before]
            if new and all(i["closed"] for i in new):
                if closed_at is None:
                    closed_at = self.clock()
                    self.log(f"{fid}: every incident closed at +{closed_at - t0:.0f} s; the fix must hold "
                             f"{HOLD_S:.0f} s")
                if self.clock() - closed_at >= HOLD_S:
                    rec["observe_end"] = "closed"
                    break
            else:
                closed_at = None
            # LOW-6: a hold under way at --max-s runs in full (the fix gets its whole HOLD_S); a new incident in it
            # (closed_at back to None) ends the observation here
            if self.clock() - t0 >= a.max_s and closed_at is None:
                rec["observe_end"] = "max_s"
                break
        rec["observed_s"] = round(self.clock() - t0, 1)
        rec["hold_s"] = None if closed_at is None else round(self.clock() - closed_at, 1)
        self.log(f"{fid}: observation ended ({rec['observe_end']}) at +{rec['observed_s']:.0f} s, "
                 f"{len(new)} incident(s)")
        hb = self._step(steps, "before revert healthy_check", row["healthy_check"], TIMEOUT["check"], t0)
        bc = self._step(steps, "before revert broken_check", row["broken_check"], TIMEOUT["check"], t0)
        rec["healthy_before_revert"], rec["fault_still_present"] = hb.ok, bc.ok
        # the streaks count only when the check before the revert still shows the same (else: None)
        rec["recovered_t"] = rec_t if hb.ok and not bc.ok else None
        rec["healthy_t"] = heal_t if hb.ok else None
        t1 = self.clock()
        rec["window"] = {"from": t0, "to": t1}
        new = [read_incident(p) for p in incident_folders(self.where["runs"]) if p.name not in before]
        self._collect(fid, rec, new, t0, t1)

    def _collect(self, fid, rec, new: list[dict], t0: float, t1: float) -> None:
        a = self.args
        dest = self.out / fid / "incidents"
        for inc in new:
            ok, why = self.install.chain(Path(inc["folder"]) / "audit.jsonl")
            copy = dest / inc["id"]
            copy.mkdir(parents=True, exist_ok=True)
            for name in INCIDENT_FILES:
                src = Path(inc["folder"]) / name
                if src.exists():
                    shutil.copy2(src, copy / name)
            report = Path(inc["folder"]) / "report.md"
            rec["incidents"].append({"id": inc["id"], "folder": inc["folder"], "opened_ts": inc["opened_ts"],
                                     "mode": inc["mode"], "outcome": inc["outcome"], "phase": inc["phase"],
                                     "closed": inc["closed"], "report": str(report) if report.exists() else None,
                                     "copy": str(copy), "chain_ok": ok, "chain_reason": why})
            if ok is False:
                rec["notes"].append(f"{inc['id']}: its audit chain does not verify ({why})")
        a_ops, a_pages = ops_from_audit(new, t0, t1)
        entries, why = read_opslog(self.where["opsdata"])
        unreadable = [i["id"] for i in new if not i["readable"]]
        if entries is None:
            if unreadable:  # L750: nothing says what Clockbot did; an empty list would read as NO_ACTION
                _void(rec, f"VOID: the audit of {', '.join(unreadable)} cannot be read, and the ops API's job log "
                           f"cannot be read either ({why}): what Clockbot did is unknown", verdict.BENCH_SIDE)
                self.log(f"{fid}: {rec['void_reason']}")
                return
            ops, pages = a_ops, a_pages
            rec["ops_source"] = "audit"
            rec["notes"].append(f"the ops API's ops log (its job log) could not be read ({why}): ops and pages are the incidents' "
                                f"own records")
        else:
            ops, pages = ops_from_opslog(entries, t0, t1)
            rec["ops_source"] = "opslog"
            rec["notes"] += _compare(a_ops, a_pages, ops, pages)
            rec["notes"] += [f"{iid}: its audit.jsonl cannot be read: its ops and pages are the job log's, and its mode "
                             f"is not cross-checked" for iid in unreadable]
        rec["ops"], rec["pages"] = ops, pages
        modes = sorted({str(i["mode"]) for i in new if i["mode"] and i["mode"] != a.mode})
        if modes:
            _void(rec, f"VOID: the agent ran in mode {', '.join(modes)}, not {a.mode}", verdict.BENCH_SIDE)
            self.log(f"{fid}: {rec['void_reason']}")
            return
        rec["verdict"] = self.judge(rec["expected"], ops, pages, bool(rec["healthy_before_revert"]), self.declared,
                                    fault_gone=not rec["fault_still_present"], recovered_t=rec["recovered_t"],
                                    healthy_t=rec["healthy_t"])
        if rec.get("ops_source") == "audit":
            # LOW-1: without the job log an op's start is only known to lie between its decision and its op_result.
            # Judge again with every op at the earliest start it can have; if that reads otherwise (a recovery while
            # the op may have been running), the fallback cannot tell Clockbot's fix from a self-heal: never graded.
            early = [{**o, "t": o["started_after_t"]} if o.get("started_after_t") is not None else o for o in ops]
            alt = self.judge(rec["expected"], early, pages, bool(rec["healthy_before_revert"]), self.declared,
                             fault_gone=not rec["fault_still_present"], recovered_t=rec["recovered_t"],
                             healthy_t=rec["healthy_t"])
            if (alt["pass"], alt["observed"]) != (rec["verdict"]["pass"], rec["verdict"]["observed"]):
                rec["audit_timing"] = {"at_op_result": rec["verdict"], "at_earliest_start": alt}
                rec["verdict"] = None
                _void(rec, "VOID: the ops API's job log cannot be read, and the agent's audit cannot tell Clockbot's "
                           "fix from a self-heal: the app recovered while the op may have been running (between its "
                           "decision and its op_result); the job log has the op's start", verdict.BENCH_SIDE)
                self.log(f"{fid}: {rec['void_reason']}")
                return
        rec["status"] = verdict.GRADED
        v = rec["verdict"]
        self.log(f"{fid}: observed {v['observed']}, pass {v['pass']}, page {v['page_kind']}"
                 + (f" ({'; '.join(v['why'])})" if v.get("why") else ""))

    def _revert(self, fid, row, rec, steps, t0) -> None:
        self.log(f"{fid}: revert")
        r = self._step(steps, "revert", row["revert"], TIMEOUT["revert"], t0)
        rec["revert"] = {k: v for k, v in r.as_dict().items() if k in ("rc", "ok", "timed_out", "secs")}
        if self.restore is not None:  # the revert ran: RESTORE.sh no longer holds it (REVERT_FAILED is said loudly)
            self.restore.revert = None
            self.restore.write()
        start = self.clock()
        while True:
            if self.healthy_and_fault_gone(steps, row, t0, "after revert"):
                rec["revert_healthy_s"] = round(self.clock() - start, 1)
                break
            if self.clock() - start >= REVERT_HEAL_S:
                rec["revert_failed"] = True
                self.log(f"{fid}: REVERT_FAILED: no healthy_check 0 with broken_check non-zero within "
                         f"{REVERT_HEAL_S:.0f} s")
                break
            self.sleep(POLL_S)
        self.last_revert = self.clock()
        rec["reverted_at"] = self.clock()

    def _save(self, fid: str, rec: dict, steps: list) -> None:
        self.out.mkdir(parents=True, exist_ok=True)
        (self.out / f"{fid}.json").write_text(json.dumps(rec, indent=2, default=str), encoding="utf-8")
        with (self.out / f"{fid}.steps.jsonl").open("w", encoding="utf-8") as f:
            for s in steps:
                f.write(json.dumps(s, default=str) + "\n")


# ---- the series ------------------------------------------------------------------------------------------------
def parse(argv) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="python -m evals.apps.run_graded", description=__doc__.split("\n")[0],
        epilog="Run it as root, --dry-run first, then under nohup (nohup python3 -m evals.apps.run_graded ... > "
               "<out>.log 2>&1 &): a series takes hours, and a closed ssh session then cannot stop it (a SIGHUP is "
               "cleaned up: the fault reverted, the mode set back, exit 6). Stop it with kill -INT <pid>. The full "
               "commands for a Docker Compose app and for a host (systemd) app are in the module docstring.")
    p.add_argument("--rows", required=True)
    p.add_argument("--outcomes", required=True)
    p.add_argument("--install-kind", dest="install_kind", choices=("docker", "host"), default="docker",
                   help="docker: the compose install (--install); host: the systemd install of deploy/host/install.sh")
    p.add_argument("--install", default=None, help="docker: the folder holding deploy/docker/compose.yml")
    p.add_argument("--project", default=None, help="docker: the compose project name (-p), when the install used one")
    p.add_argument("--mode", required=True, choices=verdict.MODES)
    p.add_argument("--out", required=True)
    p.add_argument("--only", default=None, help="comma-separated fault ids")
    p.add_argument("--cooldown", type=float, default=960.0)
    p.add_argument("--max-s", dest="max_s", type=float, default=900.0)
    p.add_argument("--app-dir", dest="app_dir", default=None,
                   help="the folder every row command runs in (and RESTORE.sh's cd); default: the runner's own")
    p.add_argument("--dry-run", action="store_true")
    return p.parse_args(argv)


def _dry_run(a, install: Install, order: list[str], rows: dict, outcomes: dict, say) -> None:
    lines = install.dry_lines(a.mode)
    say(f"DRY RUN: nothing is run. {lines[0]}")
    say(f"rows: every row command runs with /bin/sh in {a.app_dir or os.getcwd()}"
        + (" (--app-dir)" if a.app_dir else " (the runner's own folder; --app-dir sets another)"))
    for line in lines[1:]:
        say(line)
    for fid in order:
        if fid not in outcomes:
            say(f"{fid}: NOT_MAPPED (no outcome): never run")
            continue
        r, e = rows[fid], outcomes[fid]
        say(f"{fid}: expected {e['expected_outcome']}, page {e.get('page') or 'none'}")
        say(f"{fid}: cool-down: until {a.cooldown:.0f} s after the latest of the last revert and the last alert line "
            f"in the ops API's job log (<its /data>/opslog/*.jsonl); VOID if not quiet within "
            f"{QUIET_MAX * a.cooldown:.0f} s")
        say(f"{fid}: pre-check ({TIMEOUT['check']:.0f} s each): healthy_check: {r['healthy_check']}")
        say(f"{fid}: pre-check: broken_check must exit non-zero: {r['broken_check']}")
        say(f"{fid}: pre-check: the {install.agent_word} is healthy; no open incident under the runs folder")
        say(f"{fid}: inject ({TIMEOUT['inject']:.0f} s): {r['inject']}")
        say(f"{fid}: take: every {POLL_S:.0f} s for up to {TAKE_MAX_S:.0f} s, broken_check must exit 0: "
            f"{r['broken_check']}")
        say(f"{fid}: RESTORE.sh: <out>/RESTORE.sh gets this row's revert (and the mode line) before the inject")
        say(f"{fid}: observe: every {POLL_S:.0f} s for up to {a.max_s:.0f} s after inject, until every new incident "
            f"is closed and has held {HOLD_S:.0f} s; every poll: healthy_check {r['healthy_check']} and, when it "
            f"exits 0, broken_check {r['broken_check']} (recovered = healthy_check 0, broken_check non-zero)")
        say(f"{fid}: before revert: healthy_check: {r['healthy_check']}; broken_check: {r['broken_check']}")
        say(f"{fid}: revert ({TIMEOUT['revert']:.0f} s), always: {r['revert']}")
        say(f"{fid}: after revert: within {REVERT_HEAL_S:.0f} s healthy_check exits 0 and broken_check non-zero, "
            f"else REVERT_FAILED (stop, exit 3): {r['healthy_check']} / {r['broken_check']}")


def instrument_sha256() -> dict[str, str]:
    """The sha256 of the instrument itself (verdict.py and this file), printed in summary.json (L2)."""
    return {f"evals/apps/{Path(f).name}": hashlib.sha256(Path(f).read_bytes()).hexdigest()
            for f in (verdict.__file__, __file__)}


def main(argv=None, *, shell=None, clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep,
         judge=None, stdout=None) -> int:
    out_stream = stdout or sys.stdout

    def say(msg: str) -> None:
        try:
            print(msg, file=out_stream, flush=True)
        except (OSError, ValueError):  # a dead terminal (ssh gone: SIGHUP, then EIO) never stops the cleanup
            pass

    def log(msg: str) -> None:
        say(f"[{_utc(clock())}] {msg}")

    a = parse(argv)
    rows, p1 = load_table(Path(a.rows), "rows")
    outcomes, p2 = load_table(Path(a.outcomes), "outcomes")
    problems = p1 + p2
    for fid, r in rows.items():
        problems += verdict.row_problems(fid, r)
    for fid, o in outcomes.items():
        problems += verdict.outcome_problems(fid, o)
    order = list(rows)
    if a.only:
        wanted = [x.strip() for x in a.only.split(",") if x.strip()]
        problems += [f"--only {x}: no such row" for x in wanted if x not in rows]
        order = [x for x in order if x in wanted]
    if a.max_s <= 0 or a.cooldown < 0:
        problems.append("--max-s must be more than 0 and --cooldown 0 or more")
    if a.install_kind == "docker":
        if a.install is None:
            problems.append("--install: needed with --install-kind docker (the folder holding deploy/docker/compose.yml)")
        elif not (Path(a.install) / "deploy" / "docker" / "compose.yml").is_file():
            problems.append(f"--install {a.install}: no deploy/docker/compose.yml there")
    else:
        for flag, val in (("--project", a.project), ("--install", a.install)):
            if val is not None:
                problems.append(f"{flag} is for --install-kind docker; the host install has no compose file or "
                                f"project (its units are read with systemctl)")
    if a.app_dir is not None:
        if Path(a.app_dir).is_dir():
            a.app_dir = str(Path(a.app_dir).resolve())
        else:
            problems.append(f"--app-dir {a.app_dir}: no such folder")
    if problems:
        for p in problems:
            print(f"input: {p}", file=sys.stderr)
        return EXIT_INPUT
    shell = shell or Shell()
    install: Install = (DockerInstall(Path(a.install), a.project, shell, clock, sleep, log)
                        if a.install_kind == "docker" else HostInstall(shell, clock, sleep, log))
    if a.dry_run:
        _dry_run(a, install, order, rows, outcomes, say)
        return EXIT_OK
    signals = Signals(log)
    signals.install()
    try:
        return _series(a, rows, outcomes, order, shell, install, clock, sleep, judge or verdict.judge, log, say,
                       signals)
    except (KeyboardInterrupt, Stopped) as exc:  # before any change to the install (the series catches the rest)
        say(f"INTERRUPTED: {signame(exc)} before the series started; nothing was changed")
        return EXIT_INTERRUPTED
    finally:
        signals.restore()


def _series(a, rows, outcomes, order, shell, install: Install, clock, sleep, judge, log, say, signals: Signals) -> int:
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    records: list[dict] = []
    not_run: list[str] = []
    alarms: list[str] = []
    interrupted: list[str] = []
    notes = [f"outcome without a row: {x}" for x in outcomes if x not in rows]
    left_out = [x for x in rows if x not in order]
    notes.append(f"rows run: {', '.join(order) or 'none'} ({len(order)} of {len(rows)} rows in the file"
                 + (f"; left out by --only: {', '.join(left_out)}" if left_out else "") + ")")
    sha = instrument_sha256()
    notes.append("instrument sha256: " + ", ".join(f"{k} {v}" for k, v in sha.items()))
    restart_ops: set[str] | None = None

    def finish() -> dict:
        s = verdict.summarize(records, a.mode, not_run=not_run, alarms=alarms + interrupted, notes=notes,
                              restart_ops=restart_ops, extra={"instrument_sha256": sha})
        (out / "summary.json").write_text(json.dumps(s, indent=2, default=str), encoding="utf-8")
        (out / "summary.md").write_text(verdict.render_md(s), encoding="utf-8")
        say(s["first_line"])
        return s

    def not_run_rest() -> None:
        done = {r["id"] for r in records}
        for x in order:
            if x in done:
                continue
            if x in outcomes:
                records.append({"id": x, "mode": a.mode, "status": verdict.NOT_RUN, "expected": outcomes[x]})
                not_run.append(x)
            else:
                records.append({"id": x, "mode": a.mode, "status": verdict.NOT_MAPPED, "expected": None,
                                "verdict": None, "void_reason": None, "recovery_s": None})

    left = out / "RESTORE.sh"
    if left.is_file() and "nothing to restore" not in left.read_text(encoding="utf-8", errors="replace"):
        # an earlier run into this --out died without its cleanup: never overwrite what it left to undo
        alarms.append(f"RESTORE.sh NOT RUN: {left} holds what an earlier run left undone (a revert or a mode line): "
                      f"run it (or check it and remove it), then start again")
        not_run_rest()
        finish()
        return EXIT_INSTALL
    try:
        where = install.locate()
    except InstallError as exc:
        alarms.append(f"INSTALL NOT READ: {exc}")
        not_run_rest()
        finish()
        return EXIT_INSTALL
    notes.append(f"runs folder: {where['runs']} ({where['runs_from']}); ops data: {where['opsdata']}; setup file: "
                 f"{where['setup']} ({where['setup_from']})")
    try:
        declared, restart_ops = read_setup(where["setup"])
    except (OSError, ValueError, yaml.YAMLError) as exc:
        alarms.append(f"SETUP FILE NOT READ: {exc}")
        not_run_rest()
        finish()
        return EXIT_INSTALL
    cid, health, original = install.agent()
    changed = False
    restore = Restore(out, install, clock, log, a.app_dir)
    restore.write()
    runner = Runner(a, shell, clock, sleep, judge, log, install, where, declared, signals=signals, restore=restore)
    active = None
    try:
        try:
            ready = True
            if original is None:
                alarms.append(f"MODE UNKNOWN: the agent's CLOCKBOT_MODE could not be read (container {cid or 'none'})")
                ready = False
            elif original != a.mode:
                changed = True
                restore.mode = original
                restore.write()
                ok, detail = install.set_mode(a.mode)
                log(f"mode: {detail}")
                restore.write()  # the mode lines as they now are (the host's say whether the runner made a folder)
                if not ok:
                    alarms.append(f"MODE NOT SET: {a.mode}: {detail}")
                    ready = False
            stop = not ready
            for fid in order:
                if stop:
                    records.append({"id": fid, "mode": a.mode, "status": verdict.NOT_RUN,
                                    "expected": outcomes.get(fid)})
                    not_run.append(fid)
                    continue
                if fid not in outcomes:
                    log(f"{fid}: NOT_MAPPED (no outcome): never run")
                    records.append({"id": fid, "mode": a.mode, "status": verdict.NOT_MAPPED, "expected": None,
                                    "verdict": None, "void_reason": None, "recovery_s": None})
                    continue
                active = fid
                try:
                    runner.run_one(fid, rows[fid], outcomes[fid])
                finally:
                    if runner.current is not None:
                        records.append(runner.current)
                        runner.current = None
                active = None
                if records[-1].get("revert_failed"):
                    stop = True
        except (KeyboardInterrupt, Stopped) as exc:
            during = f"during {active}" if active else "between runs"
            log(f"INTERRUPTED: {signame(exc)} {during}")
            not_run_rest()
            rest = f"; not run: {', '.join(not_run)}" if not_run else ""
            interrupted.append(f"INTERRUPTED: {signame(exc)} {during}: the fault in progress was reverted, the "
                               f"series stopped{rest}")
    finally:
        with signals.shield(then_stop=False):  # the mode restore and the summary are never cut short
            if changed:
                ok, detail = install.reset_mode(original)
                log(f"mode set back: {detail}")
                if ok:
                    restore.mode = None
                else:
                    alarms.append(f"MODE NOT RESTORED: {original}: {detail}")
            restore.write()
            s = finish()
    if any(r.get("revert_failed") for r in records):
        return EXIT_REVERT
    if alarms:
        return EXIT_INSTALL
    if interrupted:
        return EXIT_INTERRUPTED
    if s["instrument_failures"] or s["planted_empty"]:
        return EXIT_INSTRUMENT
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
