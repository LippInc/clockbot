# The systemd and process drivers: what to set up and what to know

For a service declared `platform: {kind: systemd, unit: <name>.service}` or `{kind: process, port: <n>}`. The drivers
supply readings and steps; the verb templates, modes and budgets stay in the ops API.

## Set-up steps (systemd)

1. Run Clockbot's ops API as its own OS user (say `cbops`). The model's own user (say `cbagent`) gets no grant.
2. Generate the sudoers file from your setup file and install it only after `visudo -cf` accepts it:
   `python -m clockbot.drivers.sudoers clockbot.yaml --user cbops [--systemctl /usr/bin/systemctl] > /tmp/clockbot-sudoers`.
   One line per unit a `restart` action targets, nothing else. If your `systemctl` is not at `/usr/bin/systemctl`,
   pass `--systemctl` to the generator and build the driver with the path it prints in the grant line: the generator writes
   the real path (links resolved) and refuses a path through a link or a folder that someone else owns. It is one setting,
   used by the line and by the driver. The program must be named exactly `systemctl`; the generator also refuses a path that does not
   exist, is not owned by root or is writable by group or others (sudo runs it as root).
3. `visudo -cf` checks syntax only (it accepts `restart *` and an unknown alias). Clockbot's generator checks every
   line itself before it writes it, and the setup check asks sudo what the ops user may really run.
4. For `compress_logs`, declare the folder on the action. The folder is never taken from a request.

## Journal access (for `oom`)

systemd resets a unit's `Result` the moment it is running again, and with the default `RestartSec` (100 ms) the OOM kill is
over before any reading can see it (measured on systemd 259: `Result=success`, `OOMKills`, `ExecMainStatus` and the cgroup's
`oom_kill` all 0 right after the restart). Only the journal keeps the unit's own `Failed with result 'oom-kill'`. So the driver
asks `journalctl -u <unit> UNIT_RESULT=oom-kill -o json --since @<last reading>` when `NRestarts` rose since the last reading,
and holds `oom` at 1 for 600 s from the entry's own time.

- The ops user needs read access to the system journal. On most distributions that is the group `systemd-journal`.
  The host install (`deploy/host/install.sh`) adds `clockbot-ops` (and no other user) to it when the host has the group, and says so when it
  has not; for any other install: `usermod -aG systemd-journal <ops user>`. It is read access to the whole journal, which Clockbot does not narrow
  (it only ever asks the question above). Do not give it to the user the model runs as.
- The setup check (`journal_readable:<service>`) tells which it is: `met`, or `not_checked` naming the group.
- Without access, a rise in `NRestarts` leaves `oom` out (`not_checked`, why `journal_unreadable`) for 600 s instead of reading
  0, because the driver cannot know. `Result=oom-kill` seen by a reading still reads 1 with or without the journal.
- A child killed for memory under `OOMPolicy=continue` leaves the unit running (`Result=success`, no restart, no journal
  entry of that kind). Only the unit's `OOMKills` counter shows it, so a rise in it between two readings holds `oom` at 1 for
  600 s from the reading that saw it (no journal access needed). A fresh driver that sees `OOMKills` above 0 on a unit that
  started inside the window reads 1 too.
- The count is remembered with the unit's start time: after a newer start it is compared with 0, so a restart and a new
  kill between two readings still read 1. A first reading of a unit with `OOMKills` above 0 and a start older than 600 s
  cannot say when the kill was: `oom` is left out (`not_checked`, why `oomkills_before_first_reading`) for 600 s, or until a
  restart is seen, instead of reading a guessed 0.
- "A newer start" is read from `InactiveExitTimestampMonotonic` (microseconds), so a restart inside the same wall-clock second is
  seen too; the whole-second start stays the fallback and is what the 600 s window rules use.

## What a restart reports

- Step `restart` sends `sudo -n /usr/bin/systemctl restart <unit>` (the one granted line) and waits for it as a child,
  looking at the kill token at least once a second. After a kill it records "restart requested before the kill; systemd
  finishes it": a restart already sent is not recalled.
- Step `wait_running` waits until the service serves again: its declared `health` answers 2xx, or, with no `health`,
  `ActiveState=active`, `SubState=running` and a new `ExecMainStartTimestamp` (a `Type=oneshot` unit with
  `RemainAfterExit=yes` counts as serving when it is `active`). Limits: restart 100 s, wait 60 s; both are named in the
  step result. A `Type=oneshot` unit without `RemainAfterExit=yes` is refused before any restart is sent: it is never
  active after it ran, so nothing could show that it serves.
- Longest waits: both restart steps stop waiting for a kill within 1 s; compress_logs within one 256 KiB chunk plus an
  fsync (named 5 s).

## Readings

- `starts_10m` is the number of restarts the platform made after an exit in the last 10 minutes (NRestarts rising). A
  start by hand, a `systemctl restart` or a deploy never counts (systemd does not raise NRestarts for them). When the
  counter goes down between two readings (`systemctl stop`, a restart by hand, remove and add) it was reset: every restart it shows then is
  new. The driver makes the count from what it has watched. A unit seen for the first time that has restarted
  before (NRestarts above 0, or it hit its start limit) and started inside the last 10 minutes has no known count: the
  reading is left out (not_checked) until the driver has watched it for 10 minutes or its last start is older than that.
  The driver keeps this in memory, so it starts again after a Clockbot restart.
- `memory_ratio` is the unit's memory over its `MemoryMax`. The unit's memory is `MemoryCurrent` less the inactive page
  cache of its cgroup (`inactive_file` in the cgroup v2 `memory.stat` of the unit's `ControlGroup`, the same way the
  Docker driver reads a container): cache the unit has only read is not counted, so a unit that reads many files does
  not look full. A unit with no `MemoryMax` (it reads `infinity`) is read
  over the host's total memory instead (`MemTotal` in `/proc/meminfo`): the state then carries `memory_ratio_of: host`,
  and the restart check says "of the host's memory (the service has no memory limit)"; the reading itself carries the same
  words ("of the host's memory: the service has no memory limit"), so the agent and the report show them beside the
  number. Such a ratio is small unless the
  unit is eating the host, so the memory part of a restart's trigger fires late for it; set a `MemoryMax` on the unit
  if you want it to fire sooner. With no honest number the reading is left out and says why (not_checked, with the reason
  in the report): `MemoryCurrent` or `MemoryMax` not reported, `MemoryCurrent` not set (memory accounting is off for the
  unit), a `MemoryMax` that is not a limit (`0`), a `MemTotal` that cannot be read, or a `memory.stat` that cannot be read
  (a host on cgroup v1; the raw `MemoryCurrent` is never used instead, because it counts page cache).
- A restart's built-in trigger is any one of: the service is down (`<service>.up` is 0, or `<service>.running` for a
  service with no health URL), an out-of-memory kill, memory at the 0.97 ceiling or over the `MemoryHigh` line and rising,
  or slow responses. A health-probe "service down" alert therefore needs no memory reading to allow a restart
  (`tests/opsapi/test_restart_memory_basis.py`); a service that still answers and has no memory number reads "could not
  check" for the memory part, with the reason.
- `state()` on a masked or not-found unit raises `DriverError` ("unit not loaded"); it never returns zeros.
- Needs systemd 248 or newer (`--timestamp=unix`); an older systemd gets a refusal that names this.

## compress_logs

- The code is `clockbot/drivers/hostfiles.py`, one helper for any host folder (`rotated_files(folder)` counts the rotated
  files, `compress_steps(folder)` builds the steps); the ops API calls it whatever the service's kind.
- Rotated files only (`<name>.1` to `.9`, `<name>.log.<n>`); the live `<name>.log` is never touched.
- The driver works through the folder's file descriptor: it opens the log without following a symlink, refuses a log with
  more than one hard link, writes a temp copy it created exclusively, sets mode, times and (as root) owner on that open
  file, publishes by a hard link that never overwrites an existing `.gz`, and deletes the original only if its name still
  leads to the very file it read. If the log was rotated or replaced meanwhile, nothing is deleted and the step says so.
- The new `.gz` belongs to the user Clockbot runs as. If the application must read its rotated logs, put the application's
  user in the log folder's group and make the folder setgid, or give Clockbot's user the application's group.
- Leftover `*.gz.tmp` files are never deleted by Clockbot: the step fails and names the file; the count of rotated files
  leaves that file out and the setup check (`folder_leftovers:<service>`) names it.
- `check()` creates and removes a `.clockbot-check-<random>` file in the folder to prove this user can write there, and
  makes a symlink named like a rotated log to prove it is refused. Run it as the user Clockbot runs as; it says which uid.

## process

`running` is 1 when something accepts a TCP connection on `127.0.0.1:<port>`. The driver reads no process id, so another
program holding that port also reads as running. No verb runs for a bare process (every verb is refused; declare a
`run_action`), so nothing can be done wrongly because of it: only the reading can be wrong. State in your setup that the
port belongs to this service.
