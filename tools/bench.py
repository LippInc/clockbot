"""One live stack at a time on this machine.

Every checkout of this repo (the main one and each git worktree) starts the same Compose project, so two
live runs at once would recreate each other's containers. Any command that brings the stack up, runs the
grader or load-tests the machine goes through here:

    python tools/bench.py run --label soak3 -- bash soak3.sh
    python tools/bench.py run --label parity --wait-s 7200 -- docker compose --profile eval run --rm grader ...
    python tools/bench.py status

The lock is a file in git's common folder, so every worktree shares it; the operating system releases it
when the holder exits, crashed or not, so a dead run never leaves the machine booked. A run that cannot get
the machine within --wait-s exits 75 and names who holds it. The command's own exit code is passed through.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

BUSY = 75  # EX_TEMPFAIL: the machine is booked, try again later


def bench_dir() -> Path:
    env = os.environ.get("CLOCKBOT_BENCH_DIR")
    if env:
        return Path(env)
    out = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                         capture_output=True, text=True, cwd=Path(__file__).resolve().parent)
    if out.returncode != 0 or not out.stdout.strip():
        sys.exit("bench: not inside a git checkout and CLOCKBOT_BENCH_DIR is not set")
    return Path(out.stdout.strip())


def _try_lock(fh) -> bool:
    fh.seek(0)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _holder(d: Path) -> str:
    try:
        h = json.loads((d / "bench.owner.json").read_text(encoding="utf-8"))
        return f"{h.get('label')} (pid {h.get('pid')}, since {h.get('since')}, cmd: {h.get('cmd')})"
    except (OSError, ValueError):
        return "unknown (no owner note)"


def _along_path(cmd: list[str]) -> list[str]:
    """Windows starts a bare name from System32 before PATH, so `bash` there is WSL's bash, which cannot see
    C:/ paths. Look a bare name up along PATH first, as the calling shell would."""
    if os.name == "nt" and cmd and not os.path.dirname(cmd[0]):
        found = shutil.which(cmd[0])
        if found:
            return [found, *cmd[1:]]
    return cmd


def run(label: str, wait_s: float, cmd: list[str]) -> int:
    d = bench_dir()
    d.mkdir(parents=True, exist_ok=True)
    fh = open(d / "bench.lock", "a+")
    deadline = time.monotonic() + wait_s
    said = False
    while not _try_lock(fh):
        if time.monotonic() >= deadline:
            print(f"bench: the machine is booked by {_holder(d)}; gave up after {wait_s:.0f} s", file=sys.stderr)
            return BUSY
        if not said:
            print(f"bench: waiting for {_holder(d)}", file=sys.stderr)
            said = True
        time.sleep(2)
    owner = d / "bench.owner.json"
    owner.write_text(json.dumps({"label": label, "pid": os.getpid(), "cmd": " ".join(cmd)[:200],
                                 "since": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}), encoding="utf-8")
    try:
        return subprocess.run(_along_path(cmd)).returncode
    finally:
        try:
            owner.unlink()
        except OSError:
            pass
        fh.close()  # releases the lock


def status() -> int:
    d = bench_dir()
    d.mkdir(parents=True, exist_ok=True)
    with open(d / "bench.lock", "a+") as fh:
        if _try_lock(fh):
            print("bench: free")
            return 0
    print(f"bench: booked by {_holder(d)}")
    return 1


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="what", required=True)
    r = sub.add_parser("run", help="run a command while holding the machine")
    r.add_argument("--label", required=True, help="who is running, shown to anyone waiting")
    r.add_argument("--wait-s", type=float, default=3600.0, help="how long to wait for the machine (default 3600)")
    r.add_argument("cmd", nargs=argparse.REMAINDER, help="-- then the command")
    sub.add_parser("status", help="say whether the machine is free")
    a = p.parse_args(argv)
    if a.what == "status":
        return status()
    cmd = a.cmd[1:] if a.cmd[:1] == ["--"] else a.cmd
    if not cmd:
        p.error("run needs a command after --")
    return run(a.label, a.wait_s, cmd)


if __name__ == "__main__":
    sys.exit(main())
