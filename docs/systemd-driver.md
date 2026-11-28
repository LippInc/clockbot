# The systemd and process drivers: what to set up and what to know

For a service declared `platform: {kind: systemd, unit: <name>.service}` or `{kind: process, port: <n>}`. The drivers
supply readings and steps; the verb templates, modes and budgets stay in the ops API.

## Set-up steps (systemd)

1. Run Clockbot's ops API as its own OS user (say `cbops`). The model's own user (say `cbagent`) gets no grant.
2. Generate the sudoers file from your setup file and install it only after `visudo -cf` accepts it:
   `python -m clockbot.drivers.sudoers clockbot.yaml --user cbops [--systemctl /usr/bin/systemctl] > /tmp/clockbot-sudoers`.
   One line per unit a `restart` action targets, nothing else. If your `systemctl` is not at `/usr/bin/systemctl`,
   pass `--systemctl` to the generator and build the driver with the same path: it is one setting, used by the line
   and by the driver. The program must be named exactly `systemctl`; the generator also refuses a path that does not
   exist, is not owned by root or is writable by group or others (sudo runs it as root).
3. `visudo -cf` checks syntax only (it accepts `restart *` and an unknown alias). Clockbot's generator checks every
   line itself before it writes it, and the setup check asks sudo what the ops user may really run.
4. For `compress_logs`, declare the folder on the action. The folder is never taken from a request.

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
- Leftover `*.gz.tmp` files are never deleted by Clockbot: the step fails and names the file.
- `check()` creates and removes a `.clockbot-check-<random>` file in the folder to prove this user can write there, and
  makes a symlink named like a rotated log to prove it is refused. Run it as the user Clockbot runs as; it says which uid.

## process

`running` is 1 when something accepts a TCP connection on `127.0.0.1:<port>`. The driver reads no process id, so another
program holding that port also reads as running. No verb runs for a bare process (every verb is refused; declare a
`run_action`), so nothing can be done wrongly because of it: only the reading can be wrong. State in your setup that the
port belongs to this service.
