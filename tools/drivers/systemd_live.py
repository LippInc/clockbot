"""The live half of tools/drivers/systemd_live.sh: the systemd driver against a real systemd, as a real user.

Run by the shell script (as root, as the ops user and as the agent user); it prints PASS or FAIL per line and exits
non-zero on any FAIL. It prints no secret value. Usage: systemd_live.py <role> <fixture.yaml> <work dir>
Environment: LIVE_PREFIX names the probe units the script made (<prefix>-crash, -burst, -masked, -glob1, -glob2,
-oneshot); LIVE_BIG_MB sizes the file of the kill probe (default 128).
"""
import asyncio
import os
import subprocess
import sys
import time
import types
import urllib.request

from clockbot.drivers.base import DriverError
from clockbot.drivers.proc import default_run
from clockbot.drivers.systemd import SUDO, SYSTEMCTL, SystemdDriver
from clockbot.opsapi.jobs import CancelToken, JobRunner, StepFailed
from clockbot.opsapi.preconditions import MET, NOT_CHECKED, NOT_MET
from clockbot.profile import load
from clockbot.profile.schema import Action

role, fixture, work = sys.argv[1], sys.argv[2], sys.argv[3]
PREFIX = os.environ.get("LIVE_PREFIX", "clockbot-live")
UNIT, RO = "cb-sample-web.service", "systemd-journald.service"
profile = load(fixture)
driver = SystemdDriver(run=default_run)
fails = 0


def report(ok, name, detail=""):
    global fails
    print(("PASS  " if ok else "FAIL  ") + f"[{role}] " + name + (f"  ({detail})" if detail and not ok else ""))
    fails += 0 if ok else 1


def svc(unit):
    return types.SimpleNamespace(platform=types.SimpleNamespace(kind="systemd", unit=unit))


def prop(unit, name):
    out = subprocess.run([SYSTEMCTL, "show", unit, "-p", name, "--value", "--timestamp=unix"],
                         capture_output=True, text=True)
    return out.stdout.strip()


def run(coro):
    return asyncio.run(coro)


def restart(unit, health=None):
    """None when the driver's restart steps all passed, else the failure text."""
    async def go():
        token = CancelToken()
        for step in driver.steps("restart", unit, {}, health=health):
            await step.fn(token)
    try:
        run(go())
    except (StepFailed, DriverError) as exc:
        return str(exc)
    return None


def policy_refuses(*args):
    rc, _, _ = default_run([SUDO, "-n", "-l", SYSTEMCTL, *args], 20)
    return rc == 1


def web_status():
    try:
        return urllib.request.urlopen("http://127.0.0.1:18080/", timeout=3).status
    except Exception:
        return 0


def state_of(unit, fresh=True):
    return run((SystemdDriver(run=default_run) if fresh else driver).state(svc(unit)))


def wait_for(cond, seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.5)
    return cond()


if role == "ops":
    for sid in ("web", "journal"):
        try:
            t = run(driver.resolve(profile.services[sid]))
            report(True, f"resolve {sid} -> {t}")
        except Exception as exc:
            report(False, f"resolve {sid}", str(exc))
    for sid, unit in (("web", UNIT), ("journal", RO)):
        got = run(driver.state(profile.services[sid]))
        is_active = subprocess.run([SYSTEMCTL, "is-active", unit], capture_output=True, text=True).stdout.strip()
        stamp = prop(unit, "ActiveEnterTimestamp").lstrip("@")
        want_run = 1 if is_active == "active" and prop(unit, "SubState") == "running" else 0
        ok = (got.get("running") == want_run and got.get("oom") == (1 if prop(unit, "Result") == "oom-kill" else 0)
              and (not stamp or got.get("last_change_at") == float(stamp))
              and ("memory_ratio" in got) == (prop(unit, "MemoryMax") not in ("infinity", "")
                                              and prop(unit, "MemoryCurrent") not in ("[not set]", "")))
        report(ok, f"state({sid}) matches systemctl show", f"driver said {got}")
    for c in run(driver.check(profile.actions["restart_web"], profile.services)):
        if c.name == "journal_readable:web":      # cbops is not in the systemd-journal group: not_checked, naming the group
            report(c.state == NOT_CHECKED and "systemd-journal" in c.detail, f"check: {c.name} is not_checked and names the group",
                   f"{c.state}: {c.detail}")
        else:
            report(c.state == MET, f"check: {c.name}", c.detail)
    report(policy_refuses("restart", "ssh.service"), "sudo policy refuses restart of ssh.service")
    report(policy_refuses("restart", RO), f"sudo policy refuses restart of the read-only unit {RO}")
    report(policy_refuses("stop", UNIT), f"sudo policy refuses stop of {UNIT}")
    before = prop(UNIT, "ExecMainStartTimestamp")
    err = restart(UNIT, health=profile.services["web"].health)
    report(err is None, "restart of the declared unit through the driver works and waits for its health", err or "")
    report(web_status() == 200, "the sample page answers 200 the moment the restart step reports done")
    report(prop(UNIT, "ExecMainStartTimestamp") != before, "the unit really has a new start time")
    ro_before = prop(RO, "ActiveEnterTimestamp")
    err = restart(RO)
    report(err is not None and "sudo" in err, f"restart of {RO} through the driver is refused by sudo", err or "it ran")
    report(prop(RO, "ActiveEnterTimestamp") == ro_before, f"{RO} was not restarted")

    # ---- the crash-loop, start-limit, masked and oneshot probes (units the script made) -----------------------------
    crash, burst, masked, oneshot = (f"{PREFIX}-{n}.service" for n in ("crash", "burst", "masked", "oneshot"))
    wait_for(lambda: int(prop(crash, "NRestarts") or 0) >= 2, 30)
    first = state_of(crash)
    report("starts_10m" not in first and first.get("running") in (0, 1),
           "a fresh driver on a crash-looping unit leaves starts_10m out (not 1)",
           f"NRestarts {prop(crash, 'NRestarts')}, driver said {first}")
    again = state_of(crash, fresh=False)
    again = state_of(crash, fresh=False)
    report("starts_10m" not in again, "and it stays out on later readings of that driver", f"driver said {again}")
    wait_for(lambda: prop(burst, "ActiveState") == "failed" and int(prop(burst, "NRestarts") or 0) > 0, 30)
    got = state_of(burst)
    nr = int(prop(burst, "NRestarts") or 0)
    report(prop(burst, "ActiveState") == "failed" and nr > 0 and got.get("starts_10m") == nr and got.get("running") == 0,
           "a unit that gave up (failed, restarted before) reads its NRestarts as starts_10m on first sight, not 1 and not left out",
           f"ActiveState {prop(burst, 'ActiveState')}, Result {prop(burst, 'Result')}, NRestarts {nr}, driver said {got}")
    watched = SystemdDriver(run=default_run)
    run(watched.state(svc(burst)))
    again = run(watched.state(svc(burst)))
    report(again.get("starts_10m") == nr, "and the same reading on a later read of that driver", f"driver said {again}")
    for label, call in (("state", lambda: run(driver.state(svc(masked)))), ("resolve", lambda: run(driver.resolve(svc(masked))))):
        try:
            call()
            report(False, f"{label} of a masked unit raises", "it returned")
        except DriverError as exc:
            report("not loaded" in str(exc) or "LoadState" in str(exc), f"{label} of a masked unit raises and names it", str(exc))
    # an OOM kill, then systemd's automatic restart: Result goes back to success, oom must stay 1 (latched)
    oomu = f"{PREFIX}-oom.service"
    watcher = SystemdDriver(run=default_run)
    open(os.path.join(work, "logs-own", "oom.go"), "w").close()      # the unit allocates now
    seen_kill = wait_for(lambda: run(watcher.state(svc(oomu))).get("oom") == 1 and prop(oomu, "Result") == "oom-kill", 20)
    report(seen_kill, "an OOM-killed unit reads oom 1 while it waits for its restart", f"Result {prop(oomu, 'Result')}")
    back = wait_for(lambda: prop(oomu, "ActiveState") == "active" and prop(oomu, "Result") == "success", 20)
    after = run(watcher.state(svc(oomu)))
    report(back and prop(oomu, "NRestarts") == "1" and after.get("oom") == 1,
           "after the automatic restart (systemd's own Result is success again) it still reads oom 1",
           f"Result {prop(oomu, 'Result')}, NRestarts {prop(oomu, 'NRestarts')}, driver said {after}")
    os.unlink(os.path.join(work, "logs-own", "oom.go"))
    freshq = SystemdDriver(run=default_run)
    report("oom" not in run(freshq.state(svc(oomu))) and freshq.why_left_out(oomu) == {"oom": "journal_unreadable"},
           "a fresh driver that never saw the kill, with no journal access, leaves oom out (journal_unreadable), not 0")
    # the default-RestartSec kill, read by a user who cannot read the journal: not a confident 0
    fastu = f"{PREFIX}-oomf.service"
    quiet = SystemdDriver(run=default_run)
    report(run(quiet.state(svc(fastu))).get("oom") == 0, "before the kill (nothing restarted yet) oom reads 0")
    open(os.path.join(work, "go", "oomf.go"), "w").close()
    wait_for(lambda: prop(fastu, "NRestarts") == "1" and prop(fastu, "ActiveState") == "active", 20)
    got = run(quiet.state(svc(fastu)))
    report(prop(fastu, "Result") == "success" and "oom" not in got and quiet.why_left_out(fastu) == {"oom": "journal_unreadable"},
           "default RestartSec, no journal access: systemd's Result is already success and oom is left out, why journal_unreadable "
           "(not a confident 0)", f"Result {prop(fastu, 'Result')}, NRestarts {prop(fastu, 'NRestarts')}, driver said {got}, "
                                  f"why {quiet.why_left_out(fastu)}")
    # OOMPolicy=continue: a child killed for memory, no restart, Result stays success: OOMKills is the only sign
    contu = f"{PREFIX}-oomc.service"
    class Skew:
        """The system clock, moved on by `skew` seconds: stands in for waiting out the 600 s window."""
        skew = 0.0

        def now(self):
            return time.time() + self.skew

        async def sleep(self, seconds):
            await asyncio.sleep(seconds)
    skew = Skew()
    cont = SystemdDriver(run=default_run, clock=skew)
    report(run(cont.state(svc(contu))).get("oom") == 0 and prop(contu, "OOMKills") == "0",
           "OOMPolicy=continue unit before any kill: oom 0, OOMKills 0")
    open(os.path.join(work, "go", "oomc.go"), "w").close()
    wait_for(lambda: prop(contu, "OOMKills") not in ("0", ""), 20)
    got = run(cont.state(svc(contu)))
    report(prop(contu, "OOMKills") == "1" and prop(contu, "Result") == "success" and prop(contu, "NRestarts") == "0"
           and prop(contu, "ActiveState") == "active" and got.get("oom") == 1,
           "OOMPolicy=continue: a child killed for memory leaves the unit active, Result success, NRestarts 0, and oom reads 1 "
           "from OOMKills", f"OOMKills {prop(contu, 'OOMKills')}, Result {prop(contu, 'Result')}, "
                            f"NRestarts {prop(contu, 'NRestarts')}, driver said {got}")
    report(run(SystemdDriver(run=default_run).state(svc(contu))).get("oom") == 1,
           "a fresh driver that never saw the kill reads oom 1 too (a start inside the window and OOMKills above 0)")
    # N6-L2: a fresh driver whose clock puts the start more than 600 s back, with OOMKills above 0: not a guess of 0
    late = Skew()
    late.skew = 700.0
    old = SystemdDriver(run=default_run, clock=late)
    got = run(old.state(svc(contu)))
    report("oom" not in got and old.why_left_out(contu) == {"oom": "oomkills_before_first_reading"},
           "a fresh driver that first sees OOMKills 1 on a unit started more than 600 s ago leaves oom out "
           "(oomkills_before_first_reading), not a guessed 0", f"driver said {got}, why {old.why_left_out(contu)}")
    # N6-L1: the watching driver's latch is over; then the unit exits and is started again (OOMKills back to 0) and a child
    # is killed again (back to 1), all between two of its readings: it must read 1, not "1 is the same as before"
    skew.skew = 700.0
    report(run(cont.state(svc(contu))).get("oom") == 0, "700 s on, the watching driver's latch is over: oom 0")
    open(os.path.join(work, "go", "oomc.go.bounce"), "w").close()
    wait_for(lambda: prop(contu, "NRestarts") == "1" and prop(contu, "ActiveState") == "active", 20)
    report(prop(contu, "OOMKills") == "0", "the unit started again: OOMKills is back to 0", f"OOMKills {prop(contu, 'OOMKills')}")
    open(os.path.join(work, "go", "oomc.go.again"), "w").close()
    wait_for(lambda: prop(contu, "OOMKills") == "1", 20)
    got = run(cont.state(svc(contu)))
    report(prop(contu, "OOMKills") == "1" and got.get("oom") == 1,
           "a restart and a new child kill between two readings (OOMKills 1 again): oom reads 1",
           f"OOMKills {prop(contu, 'OOMKills')}, NRestarts {prop(contu, 'NRestarts')}, driver said {got}")
    # N7-L1: a restart inside the same wall-clock second as the last start, the same OOMKills count again: the whole-second
    # stamp cannot tell the starts apart, the monotonic one (microseconds) can. Needs two starts in one second: the script
    # waits for a second boundary, triggers the first exit, and tries up to three units.
    def shown(out):
        return dict(ln.split("=", 1) for ln in out.splitlines() if "=" in ln)

    outcome, tries = None, []
    for n in (1, 2, 3):
        qu = f"{PREFIX}-oomq{n}.service"
        goq = os.path.join(work, "go", f"oomq{n}.go")
        seen = {}

        def spy(argv, timeout_s, _seen=seen):
            r = default_run(argv, timeout_s)
            if "show" in argv and "OOMKills=" in r[1]:
                _seen.update(shown(r[1]))
            return r
        qs = Skew()
        qd = SystemdDriver(run=spy, clock=qs)
        wait_for(lambda: prop(qu, "ActiveState") == "active", 10)
        run(qd.state(svc(qu)))                                  # life 1: OOMKills 0
        base = int(seen.get("NRestarts") or 0)
        while time.time() % 1 > 0.1:                            # just after a second boundary
            time.sleep(0.005)
        t_go = time.time()
        open(goq, "w").close()
        a = None
        while time.time() - t_go < 10 and a is None:
            got = run(qd.state(svc(qu)))
            if seen.get("OOMKills") == "1" and seen.get("NRestarts") == str(base + 1):     # life 2, its child killed
                a = (dict(seen), got.get("oom"))
        if a is None:
            tries.append(f"unit {n}: life 2 never read with OOMKills 1, last {dict(seen)}")
            continue
        qs.skew = 700.0                                          # its latch is over
        time.sleep(max(0.0, t_go + 1.0 - time.time()))           # life 3 is up, its child killed, before the next reading
        got = run(qd.state(svc(qu)))
        b = (dict(seen), got.get("oom"))
        tries.append(f"unit {n}: first {a}, second {b}")
        if (b[0].get("NRestarts") == str(base + 2) and b[0].get("OOMKills") == "1"
                and a[0].get("InactiveExitTimestamp") == b[0].get("InactiveExitTimestamp")):
            outcome = (a, b)
            break
    if outcome is None:
        report(False, "N7-L1: two starts inside one wall-clock second with OOMKills 1 in both could not be arranged in 3 attempts "
                      "(timing), so the same-second case was NOT tested", " | ".join(tries))
    else:
        a, b = outcome
        report(a[1] == 1 and b[1] == 1 and a[0]["InactiveExitTimestampMonotonic"] != b[0]["InactiveExitTimestampMonotonic"],
               "two starts in the same wall-clock second, OOMKills 1 in both and the first latch over: the second reads oom 1 "
               "(told apart by the monotonic start stamp)",
               f"start stamp {a[0].get('InactiveExitTimestamp')} both times, monotonic {a[0]['InactiveExitTimestampMonotonic']} -> "
               f"{b[0]['InactiveExitTimestampMonotonic']}, oom {a[1]} then {b[1]}")
    one = state_of(oneshot)
    report(one.get("running") == 1, "a oneshot unit with RemainAfterExit reads running 1 from ActiveState", f"driver said {one}")

    # ---- the setup check on folders, as this user --------------------------------------------------------------------
    own, closed = os.path.join(work, "logs-own"), os.path.join(work, "logs-root")
    act = Action.model_validate({"verb": "compress_logs", "targets": ["web"], "folder": own, "ratio": 0.8})
    got = {c.name: c for c in run(driver.check(act, profile.services))}
    report(got["folder_writable:web"].state == MET and got["outside_symlink_refused:web"].state == MET,
           "check: this user can write its own log folder and a symlink out of it is refused",
           str({k: (v.state, v.detail) for k, v in got.items()}))
    noread = os.path.join(work, "logs-noread")
    act3 = Action.model_validate({"verb": "compress_logs", "targets": ["web"], "folder": noread, "ratio": 0.8})
    got3 = {c.name: c for c in run(driver.check(act3, profile.services))}
    report(got3["folder_leftovers:web"].state == NOT_CHECKED,
           "check: a folder this user can enter but not list reads folder_leftovers not_checked, not met",
           str({k: (v.state, v.detail) for k, v in got3.items()}))
    act2 = Action.model_validate({"verb": "compress_logs", "targets": ["web"], "folder": closed, "ratio": 0.8})
    got = {c.name: c for c in run(driver.check(act2, profile.services))}
    report(got.get("folder_writable:web") is not None and got["folder_writable:web"].state == NOT_MET,
           "check: a folder this user cannot write is NOT_MET (a root-only folder, judged as the ops user)",
           str({k: (v.state, v.detail) for k, v in got.items()}))

    # ---- compress_logs for real --------------------------------------------------------------------------------------
    body = (b"line of a rotated log\n" * 5000)
    for n in ("app.log", "app.log.1", "app.log.2"):
        with open(os.path.join(own, n), "wb") as f:
            f.write(body)
    steps = driver.steps("compress_logs", UNIT, {}, folder=own)

    async def go():
        token = CancelToken()
        return [await s.fn(token) for s in steps]
    out = run(go())
    import gzip
    ok = (len(out) == 2 and all("bytes_after" in o for o in out)
          and sorted(os.listdir(own)) == ["app.log", "app.log.1.gz", "app.log.2.gz"]
          and gzip.open(os.path.join(own, "app.log.1.gz")).read() == body)
    report(ok, "compress_logs gzips the rotated files, keeps the live one and deletes the originals", str(out))

    # ---- a kill stops compress_logs and the original stays -------------------------------------------------------------
    mb = int(os.environ.get("LIVE_BIG_MB", "128"))
    kill_dir = os.path.join(work, "logs-kill")
    big = os.path.join(kill_dir, "big.log.1")
    block = os.urandom(1 << 20)
    with open(big, "wb") as f:
        for _ in range(mb):
            f.write(block)
    size = os.path.getsize(big)
    ksteps = driver.steps("compress_logs", UNIT, {}, folder=kill_dir)

    class Log:
        def append(self, *a, **k):
            pass

    class Lock:
        locked = False

    async def killed():
        runner = JobRunner(Log(), Lock())
        task = runner.start("kill-probe", "compress_logs", {}, ksteps)
        await asyncio.sleep(0.7)
        t0 = time.monotonic()
        await runner.kill()
        state = await task
        return state["status"], time.monotonic() - t0
    status, took = run(killed())
    left = sorted(os.listdir(kill_dir))
    report(status == "cancelled" and left == ["big.log.1"] and os.path.getsize(big) == size,
           f"a kill {0.7:g} s into compress of a {mb} MiB log leaves the original whole and no temp file",
           f"status {status}, folder {left}")
    time.sleep(1.5)
    report(sorted(os.listdir(kill_dir)) == ["big.log.1"],
           "and nothing runs on after the job said cancelled (the folder is the same 1.5 s later)",
           str(sorted(os.listdir(kill_dir))))
    report(took <= ksteps[0].longest_wait_s, f"the kill returned in {took:.2f} s, inside the step's longest wait "
                                              f"({ksteps[0].longest_wait_s:g} s)")

elif role == "journal":
    # a user in the systemd-journal group: the journal tells what the polls cannot see
    fastu = f"{PREFIX}-oomj.service"
    reader = SystemdDriver(run=default_run)
    jc = {c.name: c for c in run(reader.check(profile.actions["restart_web"], profile.services))}["journal_readable:web"]
    report(jc.state == MET, "check: journal_readable:web is met for a user in the systemd-journal group", f"{jc.state}: {jc.detail}")
    report(run(reader.state(svc(fastu))).get("oom") == 0, "before the kill oom reads 0")
    open(os.path.join(work, "go", "oomj.go"), "w").close()
    wait_for(lambda: prop(fastu, "NRestarts") == "1" and prop(fastu, "ActiveState") == "active", 20)
    got = run(reader.state(svc(fastu)))
    report(prop(fastu, "Result") == "success" and got.get("oom") == 1,
           "default RestartSec: systemd's Result is success again and the journal's oom-kill entry makes oom 1",
           f"Result {prop(fastu, 'Result')}, NRestarts {prop(fastu, 'NRestarts')}, driver said {got}")
    fresh = run(SystemdDriver(run=default_run).state(svc(fastu)))
    report(fresh.get("oom") == 1, "a fresh driver that never saw the kill also reads oom 1 (the journal looks back over 600 s)",
           f"driver said {fresh}")
    clean = run(reader.state(svc(f"{PREFIX}-glob1.service")))
    report(clean.get("oom") == 0, "a unit that never restarted reads oom 0", f"driver said {clean}")

elif role == "agent":
    before = prop(UNIT, "ExecMainStartTimestamp")
    report(policy_refuses("restart", UNIT), f"sudo policy refuses restart of {UNIT} for the agent user")
    err = restart(UNIT)
    report(err is not None and "sudo" in err, "restart through the driver is refused for the agent user", err or "it ran")
    report(prop(UNIT, "ExecMainStartTimestamp") == before, f"{UNIT} was not restarted by the agent user")

else:  # root: what a wider grant could do (the driver must stop first)
    glob1, glob2 = f"{PREFIX}-glob1.service", f"{PREFIX}-glob2.service"
    before = (prop(glob1, "ExecMainStartTimestampMonotonic"), prop(glob2, "ExecMainStartTimestampMonotonic"))
    for target in (f"{PREFIX}-glob*.service", "*", f"{PREFIX}-glob?.service"):
        try:
            driver.steps("restart", target, {})
            report(False, f"steps() refuses the glob target {target!r} before any call", "it built steps")
        except DriverError as exc:
            report("unit name" in str(exc), f"steps() refuses the glob target {target!r} before any call", str(exc))
    time.sleep(1.0)
    after = (prop(glob1, "ExecMainStartTimestampMonotonic"), prop(glob2, "ExecMainStartTimestampMonotonic"))
    report(before == after and all(before), "as root, with the glob refused, neither glob unit was restarted",
           f"{before} -> {after}")
sys.exit(1 if fails else 0)
