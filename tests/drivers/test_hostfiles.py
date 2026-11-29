"""The host-files helper (clockbot/drivers/hostfiles.py): compress_logs through file descriptors: every race the review found, injected deterministically.

Linux only (directory file descriptors, O_NOFOLLOW, hard links with dir_fd); the Windows run skips this file."""
from __future__ import annotations

import asyncio
import errno
import gzip
import os
import stat
import threading
import zlib

import pytest

from clockbot.drivers import hostfiles as hf
from clockbot.drivers import systemd as sd
from clockbot.drivers.base import DriverError
from clockbot.drivers.systemd import SystemdDriver
from clockbot.opsapi.jobs import CancelToken, Cancelled, StepFailed

from .fakes import FakeRun

pytestmark = pytest.mark.skipif(not hasattr(os, "O_DIRECTORY") or not hasattr(os, "fchmod"),
                                reason="needs a Linux host (directory file descriptors)")

UNIT = "cb-sample-web.service"
CHANGED = "the log changed during compress; nothing deleted"


def make(tmp_path, *names, size=40_000, mode=0o644):
    folder = tmp_path / "logs"
    folder.mkdir(exist_ok=True)
    for n in names:
        p = folder / n
        p.write_bytes((n.encode() * (size // len(n) + 1))[:size])
        p.chmod(mode)
    return folder


def steps_of(folder):
    return SystemdDriver(run=FakeRun()).steps("compress_logs", UNIT, {}, folder=str(folder))


async def run_one(folder, token=None):
    (step,) = steps_of(folder)
    return await step.fn(token or CancelToken())


def listing(folder):
    return sorted(p.name for p in folder.iterdir())


class Chunks(CancelToken):
    """Reads as not cancelled for the first `n` looks at `.cancelled`, cancelled after that."""

    def __init__(self, n):
        super().__init__()
        self.n, self.looks = n, 0

    @property
    def cancelled(self):
        self.looks += 1
        return self.looks > self.n or self._ev.is_set()


# ---- H1: the temp name is swapped between create and publish ------------------------------------------------
async def test_a_temp_name_swapped_for_a_symlink_before_the_publish_changes_nothing_else(tmp_path, monkeypatch):
    folder = make(tmp_path, "app.log", "app.log.1", mode=0o666)         # the attacker picks the log's mode
    victim = tmp_path / "ops.env"
    victim.write_text("SECRET=1\n")
    victim.chmod(0o600)
    real_link = os.link

    def swap_then_link(src, dst, *a, **k):
        tmp = folder / "app.log.1.gz.tmp"
        tmp.unlink()
        os.symlink(victim, tmp)
        return real_link(src, dst, *a, **k)

    monkeypatch.setattr(os, "link", swap_then_link)
    out = await run_one(folder)
    assert "refused" in out and "replaced" in out["refused"]
    assert stat.S_IMODE(victim.stat().st_mode) == 0o600 and victim.read_text() == "SECRET=1\n"
    assert (folder / "app.log.1").exists()                                 # the original stays
    assert listing(folder) == ["app.log", "app.log.1"]                     # no .gz, no .tmp, no stray symlink
    assert victim.stat().st_nlink == 1                                     # nothing was hard-linked to it


def test_the_driver_source_has_no_path_based_chmod_chown_link_rename_or_gzip_open():
    text = open(hf.__file__, encoding="utf-8").read() + open(sd.__file__, encoding="utf-8").read()
    for forbidden in ("os.chmod(", "os.chown(", "os.link(tmp, dst)", "os.rename(tmp", "gzip.open("):
        assert forbidden not in text, f"{forbidden} acts on a path that may be swapped"


# ---- H1: the log name is swapped between open and unlink ----------------------------------------------------
@pytest.mark.parametrize("how", ["renamed away", "replaced by another file", "second hard link"])
async def test_a_log_that_changed_during_the_compress_is_refused_and_nothing_is_deleted(tmp_path, monkeypatch, how):
    folder = make(tmp_path, "app.log", "app.log.1")
    log = folder / "app.log.1"
    real = hf._fsync_dir

    def change(*a, **k):
        if how == "renamed away":                                          # logrotate runs between copy and delete
            os.rename(log, folder / "app.log.2")
        elif how == "replaced by another file":
            os.rename(log, folder / "elsewhere")
            log.write_bytes(b"someone else's log")
        else:
            os.link(log, folder / "other-name")
        return real(*a, **k)

    monkeypatch.setattr(hf, "_fsync_dir", change)
    out = await run_one(folder)
    assert out["refused"] == CHANGED and out["file"] == "app.log.1"
    survivors = listing(folder)
    if how == "renamed away":
        assert "app.log.2" in survivors
    elif how == "replaced by another file":
        assert log.read_bytes() == b"someone else's log" and "elsewhere" in survivors
    else:
        assert log.exists() and "other-name" in survivors
    assert "app.log.1.gz" not in survivors                                 # the original still exists, so our copy is removed (fix run 4)
    assert not [n for n in survivors if n.endswith(".gz") or n.endswith(".tmp")]


# ---- L1: a .gz is never overwritten ---------------------------------------------------------------------------
async def test_a_gz_that_appears_before_the_publish_is_refused_naming_it_and_kept(tmp_path, monkeypatch):
    folder = make(tmp_path, "app.log", "app.log.1")
    real_link = os.link

    def other_copy_first(src, dst, *a, **k):
        (folder / "app.log.1.gz").write_bytes(b"someone else's copy")
        return real_link(src, dst, *a, **k)

    monkeypatch.setattr(os, "link", other_copy_first)
    out = await run_one(folder)
    assert "app.log.1.gz" in out["refused"]
    assert (folder / "app.log.1.gz").read_bytes() == b"someone else's copy"
    assert listing(folder) == ["app.log", "app.log.1", "app.log.1.gz"]


async def test_no_hard_links_means_a_failed_step_never_a_rename_over_a_late_copy(tmp_path, monkeypatch):
    folder = make(tmp_path, "app.log", "app.log.1")

    def no_links(src, dst, *a, **k):
        (folder / "app.log.1.gz").write_bytes(b"someone else's copy")      # appears while the link fails
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "link", no_links)
    with pytest.raises(StepFailed, match="hard link"):
        await run_one(folder)
    assert (folder / "app.log.1.gz").read_bytes() == b"someone else's copy"
    assert (folder / "app.log.1").exists() and not (folder / "app.log.1.gz.tmp").exists()


# ---- L2/L3/L5 ------------------------------------------------------------------------------------------------------
async def test_a_hard_linked_log_is_refused_and_both_names_stay(tmp_path):
    folder = make(tmp_path, "app.log", "app.log.5")
    outside = tmp_path / "other.log"
    os.link(folder / "app.log.5", outside)
    out = await run_one(folder)
    assert out["refused"].startswith("has other names") and "st_nlink 2" in out["refused"]
    assert listing(folder) == ["app.log", "app.log.5"] and outside.exists()


async def test_a_symlink_swapped_in_between_the_listing_and_the_open_is_a_named_refusal(tmp_path, monkeypatch):
    folder = make(tmp_path, "app.log", "app.log.1")
    target = tmp_path / "hostname"
    target.write_text("x")
    real_open, done = os.open, []

    def swap(path, flags, *a, **k):
        if str(path) == "app.log.1" and not done:                          # the first open of the log by name
            done.append(1)
            (folder / "app.log.1").rename(folder / "moved")
            os.symlink(target, folder / "app.log.1")
        return real_open(path, flags, *a, **k)

    monkeypatch.setattr(os, "open", swap)
    out = await run_one(folder)
    assert out == {"file": "app.log.1", "refused": "is a symlink", "kind": "what"}
    assert target.read_text() == "x" and (folder / "moved").exists()


async def test_a_fifo_swapped_in_never_hangs_the_open(tmp_path, monkeypatch):
    folder = make(tmp_path, "app.log", "app.log.1")
    real_open, done = os.open, []

    def swap(path, flags, *a, **k):
        if str(path) == "app.log.1" and not done:
            done.append(1)
            (folder / "app.log.1").rename(folder / "moved")
            os.mkfifo(folder / "app.log.1")
        return real_open(path, flags, *a, **k)

    monkeypatch.setattr(os, "open", swap)
    out = await asyncio.wait_for(run_one(folder), 5)
    assert "refused" in out and (folder / "moved").exists()


async def test_the_folder_replaced_after_the_steps_were_built_is_refused(tmp_path):
    folder = make(tmp_path, "app.log", "app.log.1")
    (step,) = steps_of(folder)
    folder.rename(tmp_path / "logs-old")
    other = tmp_path / "logs"
    other.mkdir()
    (other / "app.log.1").write_bytes(b"not the folder that was declared")
    with pytest.raises(StepFailed, match="folder was replaced"):
        await step.fn(CancelToken())
    assert listing(other) == ["app.log.1"]


async def test_the_folder_swapped_for_a_symlink_is_refused(tmp_path):
    folder = make(tmp_path, "app.log", "app.log.1")
    (step,) = steps_of(folder)
    folder.rename(tmp_path / "logs-old")
    os.symlink(tmp_path / "logs-old", folder)
    with pytest.raises(StepFailed, match="folder"):
        await step.fn(CancelToken())
    assert "app.log.1.gz" not in listing(tmp_path / "logs-old")


# ---- L15: a full disk, a cut-short copy -------------------------------------------------------------------------------
async def test_a_full_disk_is_a_failed_step_with_the_original_kept_and_no_noise(tmp_path, monkeypatch, capfd):
    folder = make(tmp_path, "app.log", "app.log.1")
    real_fsync, hit = os.fsync, []

    def enospc(fd):
        if not hit and stat.S_ISREG(os.fstat(fd).st_mode):
            hit.append(1)
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", enospc)
    with pytest.raises(StepFailed, match="No space left"):
        await run_one(folder)
    assert listing(folder) == ["app.log", "app.log.1"]
    assert "lost gzip_file" not in capfd.readouterr().err


async def test_a_copy_that_is_cut_short_is_a_failed_step_and_nothing_is_deleted(tmp_path, monkeypatch):
    folder = make(tmp_path, "app.log", "app.log.1", size=400_000)
    real_fsync, hit = os.fsync, []

    def cut(fd):
        if not hit and stat.S_ISREG(os.fstat(fd).st_mode):
            hit.append(1)
            os.ftruncate(fd, os.fstat(fd).st_size // 2)
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", cut)
    with pytest.raises(StepFailed, match="copy"):
        await run_one(folder)
    assert listing(folder) == ["app.log", "app.log.1"]


# ---- H2: a kill stops compress_logs ------------------------------------------------------------------------------------
def big(folder, name="app.log.1", mib=3):
    rnd = os.urandom(1 << 16)
    (folder / name).write_bytes(rnd * (mib * 16))


async def test_the_token_is_looked_at_on_every_chunk_and_a_cancel_keeps_the_original(tmp_path, monkeypatch):
    folder = make(tmp_path, "app.log")
    big(folder)
    real_read, reads = os.read, []

    def counting(fd, n):
        reads.append(n)
        return real_read(fd, n)

    monkeypatch.setattr(os, "read", counting)
    out = await run_one(folder, Chunks(2))                                  # cancelled on the 3rd look: after two chunks
    assert "cancelled" in out and "original kept" in out["cancelled"] and "temporary copy removed" in out["cancelled"]
    assert len(reads) == 2                                                  # it stopped between chunks, not at the end
    assert listing(folder) == ["app.log", "app.log.1"]
    assert (folder / "app.log.1").stat().st_size == 3 << 20


async def test_the_chunk_is_at_most_one_mib():
    assert hf.CHUNK <= 1 << 20


async def test_one_more_look_right_before_the_unlink_removes_the_published_copy_and_keeps_the_original(tmp_path,
                                                                                                         monkeypatch):
    folder = make(tmp_path, "app.log", "app.log.1")
    token = CancelToken()
    real = hf._fsync_dir

    def kill_now(*a, **k):
        token.cancel()                                                      # the kill lands after the publish
        return real(*a, **k)

    monkeypatch.setattr(hf, "_fsync_dir", kill_now)
    out = await run_one(folder, token)
    assert "cancelled" in out and listing(folder) == ["app.log", "app.log.1"]    # copy removed: back where it was


async def test_a_kill_through_the_runner_leaves_the_original_and_nothing_runs_on(tmp_path, monkeypatch):
    folder = make(tmp_path, "app.log")
    big(folder, mib=2)
    (step,) = steps_of(folder)
    started, proceed = threading.Event(), threading.Event()
    real_fsync, hit = os.fsync, []

    def hold(fd):
        if not hit and stat.S_ISREG(os.fstat(fd).st_mode):
            hit.append(1)
            started.set()
            proceed.wait(10)
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", hold)
    token = CancelToken()
    task = asyncio.ensure_future(step.fn(token))
    await asyncio.to_thread(started.wait, 10)
    token.cancel()                                                          # what JobRunner.kill does ...
    task.cancel()                                                           # ... and then the task
    proceed.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10)
    assert listing(folder) == ["app.log", "app.log.1"]                      # settled before the job said cancelled
    await asyncio.sleep(0.3)
    assert listing(folder) == ["app.log", "app.log.1"]                      # and nothing came after


# ---- the happy path through fds ------------------------------------------------------------------------------------------
async def test_the_gz_is_a_real_gzip_with_the_mode_and_times_of_the_original(tmp_path):
    folder = make(tmp_path, "app.log", "app.log.1", mode=0o640)
    os.utime(folder / "app.log.1", ns=(1_600_000_000 * 10**9, 1_600_000_123 * 10**9))
    body = (folder / "app.log.1").read_bytes()
    out = await run_one(folder)
    gz = folder / "app.log.1.gz"
    assert out["bytes_before"] == len(body) and out["bytes_after"] == gz.stat().st_size
    assert gzip.decompress(gz.read_bytes()) == body and zlib.decompress(gz.read_bytes(), 31) == body
    assert stat.S_IMODE(gz.stat().st_mode) == 0o640 and gz.stat().st_mtime_ns == 1_600_000_123 * 10**9
    assert gz.stat().st_nlink == 1 and listing(folder) == ["app.log", "app.log.1.gz"]


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() != 0, reason="chown needs root")
async def test_run_as_root_the_gz_keeps_the_owner_of_the_original(tmp_path):
    folder = make(tmp_path, "app.log", "app.log.1")
    os.chown(folder / "app.log.1", 12345, 23456)
    await run_one(folder)
    st = (folder / "app.log.1.gz").stat()
    assert (st.st_uid, st.st_gid) == (12345, 23456)


async def test_an_empty_log_is_left_alone_and_a_log_of_exactly_one_chunk_is_compressed(tmp_path):
    folder = make(tmp_path, "app.log", "a.log.1", "b.log.2", size=0)       # fix run 5: under 64 bytes is skipped (verdict)
    (folder / "b.log.2").write_bytes(b"z" * hf.CHUNK)
    assert hf.rotated_files(str(folder)) == ["b.log.2"]
    out = [await s.fn(CancelToken()) for s in steps_of(folder)]
    assert "skipped" in out[0] and "64 bytes" in out[0]["skipped"] and out[1]["bytes_before"] == hf.CHUNK, out   # a step per name; the empty one does nothing
    assert not (folder / "a.log.1.gz").exists() and (folder / "a.log.1").read_bytes() == b""
    assert gzip.decompress((folder / "b.log.2.gz").read_bytes()) == b"z" * hf.CHUNK


# ---- the rest of compress_logs (kept from the first round, on the fd code) ---------------------------------------------
async def test_compress_rotated_files_only(tmp_path):
    folder = make(tmp_path, "app.log", "app.log.1", "app.log.2", "app.log.10", "syslog.3", size=400)
    (folder / "old.log.1.gz").write_bytes(b"already")
    (folder / "notes.txt").write_text("x")
    (folder / "x.log.12").write_text("twelve " * 50)
    (folder / "keep.0").write_text("zero is not a rotation")
    (folder / "subdir.1").mkdir()
    steps = steps_of(folder)
    assert [s.name for s in steps] == ["compress:app.log.1", "compress:app.log.10", "compress:app.log.2",
                                       "compress:syslog.3", "compress:x.log.12"]
    out = [await s.fn(CancelToken()) for s in steps]
    assert all(o["bytes_after"] < o["bytes_before"] for o in out)
    assert listing(folder) == ["app.log", "app.log.1.gz", "app.log.10.gz", "app.log.2.gz", "keep.0", "notes.txt",
                               "old.log.1.gz", "subdir.1", "syslog.3.gz", "x.log.12.gz"]
    assert (folder / "app.log").exists() and (folder / "old.log.1.gz").read_bytes() == b"already"
    assert all(s.longest_wait_s == hf.COMPRESS_WAIT_S for s in steps)


async def test_compress_never_overwrites_a_gz_that_is_already_there(tmp_path):
    """The rule for a `.gz` already there is in tests/drivers/test_hostfiles_twice.py: the copy stays what it was, and the
    file is compressed to a new name."""
    folder = make(tmp_path, "app.log", "app.log.1")
    (folder / "app.log.1.gz").write_bytes(b"someone else's copy")
    out = await run_one(folder)
    assert (folder / "app.log.1.gz").read_bytes() == b"someone else's copy"
    assert out["copy"].startswith("app.log.1.") and out["copy"].endswith("Z.gz") and not (folder / "app.log.1").exists()


async def test_compress_refuses_a_real_symlink_out_of_the_folder(tmp_path):
    folder = tmp_path / "logs"
    folder.mkdir()
    secret = tmp_path / "secret.txt"
    secret.write_text("do not touch")
    os.symlink(secret, folder / "app.log.1")
    (folder / "app.log.2").write_text("fine " * 20)
    out = [await s.fn(CancelToken()) for s in steps_of(folder)]
    assert out[0] == {"file": "app.log.1", "refused": "is a symlink", "kind": "what"} and "bytes_after" in out[1]
    assert secret.read_text() == "do not touch" and not (tmp_path / "secret.txt.gz").exists()
    assert not (folder / "app.log.1.gz").exists()


async def test_compress_kill_between_files(tmp_path):
    folder = make(tmp_path, "app.log", "app.log.1", "app.log.2", "app.log.3")
    steps = steps_of(folder)
    token = CancelToken()
    await steps[0].fn(token)
    token.cancel()
    for s in steps[1:]:
        with pytest.raises(Cancelled):
            await s.fn(token)
    assert listing(folder) == ["app.log", "app.log.1.gz", "app.log.2", "app.log.3"]


async def test_compress_a_file_that_grows_while_it_is_compressed_is_left_alone(tmp_path, monkeypatch):
    folder = make(tmp_path, "app.log", "app.log.1")
    real_fsync, hit = os.fsync, []

    def grow(fd):                                # the writer comes back before the copy is checked
        if not hit and stat.S_ISREG(os.fstat(fd).st_mode):
            hit.append(1)
            with open(folder / "app.log.1", "ab") as f:
                f.write(b"more")
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", grow)
    with pytest.raises(StepFailed, match="changed while being compressed"):
        await run_one(folder)
    assert listing(folder) == ["app.log", "app.log.1"]       # no .gz, no .tmp, original kept


async def test_compress_a_leftover_tmp_is_not_deleted_by_us(tmp_path):
    folder = make(tmp_path, "app.log", "app.log.1")
    (folder / "app.log.1.gz.tmp").write_bytes(b"someone's")
    with pytest.raises(StepFailed, match="leftover"):
        await run_one(folder)
    assert (folder / "app.log.1.gz.tmp").read_bytes() == b"someone's" and (folder / "app.log.1").exists()


def test_compress_a_folder_that_is_not_a_directory(tmp_path):
    with pytest.raises(DriverError, match="not a directory"):
        steps_of(tmp_path / "missing")


def test_compress_no_rotated_files_is_no_steps(tmp_path):
    assert steps_of(make(tmp_path, "app.log", "app.log.gz", "app.log.1.gz.tmp")) == []


def test_compress_without_a_folder_is_refused():
    with pytest.raises(DriverError, match="declared folder"):
        SystemdDriver(run=FakeRun()).steps("compress_logs", UNIT, {})



# ---- check(): the folder proofs fail on a known-bad ---------------------------------------------------------------------
def folder_check(folder):
    return {c.name: c for c in hf.check_folder("web", str(folder), "systemd")}


def test_check_proves_write_access_with_a_real_file_and_leaves_nothing_behind(tmp_path):
    folder = make(tmp_path, "app.log")
    got = folder_check(folder)
    assert got["folder_writable:web"].state == "met" and f"as uid {os.geteuid()}" in got["folder_writable:web"].detail
    assert got["outside_symlink_refused:web"].state == "met"
    assert listing(folder) == ["app.log"]                                  # the marker and the probe link are gone


def test_check_known_bad_a_folder_this_process_cannot_write_is_not_met(tmp_path, monkeypatch):
    folder = make(tmp_path, "app.log")
    real_open = os.open

    def deny(path, flags, *a, **k):                                         # what a read-only folder does, as any user
        if str(path).startswith(".clockbot-check-") and flags & os.O_CREAT:
            raise PermissionError(errno.EACCES, "Permission denied")
        return real_open(path, flags, *a, **k)

    monkeypatch.setattr(os, "open", deny)
    got = folder_check(folder)
    assert got["folder_writable:web"].state == "not_met" and "cannot create a file" in got["folder_writable:web"].detail
    assert got["outside_symlink_refused:web"].state == "not_checked"


def test_check_known_bad_a_compress_that_follows_a_symlink_out_of_the_folder_is_not_met(tmp_path, monkeypatch):
    folder = make(tmp_path, "app.log")
    monkeypatch.setattr(hf, "compress_one", lambda root, ident, name, stop: {"file": name, "bytes_before": 1,
                                                                              "bytes_after": 1})
    got = folder_check(folder)
    assert got["outside_symlink_refused:web"].state == "not_met" and "NOT refused" in got["outside_symlink_refused:web"].detail
    assert listing(folder) == ["app.log"]                                  # the probe still cleans up after itself


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() != 0, reason="needs root to make a folder it cannot write")
def test_check_as_another_user_a_root_only_folder_is_not_writable():
    import shutil
    import tempfile
    base = tempfile.mkdtemp(prefix="p6bfix-check-", dir="/tmp")           # reachable by every user
    try:
        os.chmod(base, 0o755)
        folder = os.path.join(base, "rootonly")
        os.mkdir(folder, 0o755)
        os.chmod(folder, 0o755)
        os.chmod(folder, 0o700)
        pid = os.fork()
        if pid == 0:                                                         # the ops user, not root
            code = 2
            try:
                os.setgid(65534)
                os.setuid(65534)
                got = {c.name: c for c in hf.check_folder("web", folder)}
                writable = got.get("folder_writable:web")
                code = 0 if writable is not None and writable.state in ("not_met", "not_checked") else 1
            finally:
                os._exit(code)
        _, status = os.waitpid(pid, 0)
        assert os.WEXITSTATUS(status) == 0
        assert {c.name: c.state for c in hf.check_folder("web", folder)}["folder_writable:web"] == "met"   # root can, which proves nothing
    finally:
        shutil.rmtree(base, ignore_errors=True)


# ---- rotated_files: the count the compress template reads (z11) -------------------------------------------------------------
def test_rotated_files_lists_what_matches_the_rotation_pattern_and_nothing_else(tmp_path):
    folder = make(tmp_path, "app.log", "app.log.1", "app.log.10", "syslog.3", "x.log.12", size=100)
    for n in ("old.log.1.gz", "app.log.1.gz.tmp", "keep.0", "notes.txt"):
        (folder / n).write_text("x")
    (folder / "subdir.1").mkdir()
    # app.log.1 has a leftover .gz.tmp beside it: compress fails that file until a person removes it, so it is not counted
    assert hf.rotated_files(str(folder)) == ["app.log.10", "syslog.3", "x.log.12"]
    assert len(hf.rotated_files(str(folder))) == 3


def test_rotated_files_counts_regular_files_only_unless_asked_for_links(tmp_path):
    folder = make(tmp_path, "app.log.1", size=100)
    if hasattr(os, "symlink"):
        try:
            os.symlink(tmp_path / "elsewhere", folder / "app.log.2")
        except (OSError, NotImplementedError):
            pytest.skip("this account cannot make a symlink")
        assert hf.rotated_files(str(folder)) == ["app.log.1"]
        assert hf.rotated_files(str(folder), include_links=True) == ["app.log.1", "app.log.2"]


def test_rotated_files_of_a_missing_folder_is_a_named_error(tmp_path):
    with pytest.raises(DriverError, match="not a directory"):
        hf.rotated_files(str(tmp_path / "missing"))


def test_rotated_files_is_the_helper_the_driver_steps_are_built_from(tmp_path):
    folder = make(tmp_path, "app.log", "app.log.1", "app.log.2", size=100)
    assert [s.name for s in steps_of(folder)] == [f"compress:{n}" for n in hf.rotated_files(str(folder))]
    assert steps_of is not hf.compress_steps and hf.compress_steps(str(folder))[0].name == "compress:app.log.1"


# ---- N-L1, N-L2 -------------------------------------------------------------------------------------------------------------------
async def test_a_temp_name_swapped_for_a_directory_is_a_named_failure_not_a_raw_oserror(tmp_path, monkeypatch):
    folder = make(tmp_path, "app.log", "app.log.1")
    real_link = os.link

    def swap(src, dst, *a, **k):
        tmp = folder / "app.log.1.gz.tmp"
        tmp.unlink()
        tmp.mkdir()
        return real_link(src, dst, *a, **k)

    monkeypatch.setattr(os, "link", swap)
    with pytest.raises(StepFailed, match="remove it by hand"):
        await run_one(folder)
    assert (folder / "app.log.1").exists()


async def test_setuid_and_setgid_bits_are_not_copied_onto_the_gz(tmp_path):
    folder = make(tmp_path, "app.log", "app.log.1", mode=0o644)
    os.chmod(folder / "app.log.1", 0o6755)
    await run_one(folder)
    assert stat.S_IMODE((folder / "app.log.1.gz").stat().st_mode) == 0o755


# ---- N2-L2: the count is what compress would really touch ---------------------------------------------------------------------------
def test_known_bad_a_folder_of_only_hard_linked_rotated_files_reads_not_present(tmp_path):
    folder = make(tmp_path, "app.log", "app.log.3", "app.log.4", size=100)
    for n in ("app.log.3", "app.log.4"):
        os.link(folder / n, tmp_path / f"other-{n}")
    assert hf.rotated_files(str(folder)) == []


def test_a_rotated_file_with_its_gz_already_there_is_counted_because_the_job_acts_on_it(tmp_path):
    folder = make(tmp_path, "app.log", "app.log.5", "app.log.6", size=100)
    (folder / "app.log.5.gz").write_bytes(b"x")
    assert hf.rotated_files(str(folder)) == ["app.log.5", "app.log.6"]


async def test_the_count_and_the_job_agree_on_a_mixed_folder(tmp_path):
    folder = make(tmp_path, "app.log", "a.log.1", "b.log.2", "c.log.3", "d.log.4", size=100)
    os.link(folder / "b.log.2", tmp_path / "elsewhere")                    # two names: refused
    (folder / "c.log.3.gz").write_bytes(b"x")                              # an earlier copy exists: a new name is used
    counted = hf.rotated_files(str(folder))
    assert counted == ["a.log.1", "c.log.3", "d.log.4"]
    out = [await s.fn(CancelToken()) for s in steps_of(folder)]
    done = sorted(o["file"] for o in out if "bytes_after" in o)
    assert done == counted                                                 # exactly what was counted was compressed
    assert hf.rotated_files(str(folder)) == []                             # and nothing is left to count


def test_the_verdict_is_one_rule_for_both(tmp_path):
    f = tmp_path / "x.log.1"
    f.write_bytes(b"x" * 100)
    st = os.lstat(f)
    assert hf.verdict(st) is None
    assert hf.verdict(st, tmp_present=True)[0] == "skipped"
    os.link(f, tmp_path / "y")
    assert hf.verdict(os.lstat(f))[0] == "refused" and "st_nlink 2" in hf.verdict(os.lstat(f))[1]


async def test_a_changed_log_result_says_the_original_is_kept_and_our_copy_is_removed(tmp_path, monkeypatch):
    folder = make(tmp_path, "app.log", "app.log.1")
    real = hf._fsync_dir

    def rotate(*a, **k):
        os.rename(folder / "app.log.1", folder / "app.log.2")
        return real(*a, **k)

    monkeypatch.setattr(hf, "_fsync_dir", rotate)
    out = await run_one(folder)
    assert out["refused"] == CHANGED and "copy_kept" not in out              # the original is kept (as app.log.2); our copy is removed
    assert (folder / "app.log.2").exists() and not (folder / "app.log.1.gz").exists()
