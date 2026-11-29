"""Host files: the one fd-safe compress of rotated log files, and the count of them (contract section 6, (z11)).

One product helper for every caller that compresses a log folder on the host the ops API runs on, whatever the kind of
the service the folder belongs to: the systemd driver's steps, and the ops API's compress template. It holds

- `rotated_files(folder)`: the files in a folder that match the rotation pattern (the template's `rotated_files_present`);
- `compress_steps(folder)`: one job step per rotated file, built on `compress_one`, all counting into one `jobs.CompressTally`
  (the stop rule of the built-in table's job: 3 files the app changed under us and at least as many as worked ends the job as failed);
- `compress_one(...)`: gzip one file through file descriptors (below);
- `check_folder(...)`: read-only-ish proofs that this process can write the folder and refuses a symlink out of it.

Compress works through the folder's file descriptor and the file's own descriptors, never through a path that could be
swapped (the watched app can write the folder): the folder is opened `O_DIRECTORY|O_NOFOLLOW` and its device and inode
checked; the log is opened by name with `dir_fd` and `O_NOFOLLOW`; a log with a second hard link is refused; the temp
copy is made `O_EXCL`; owner (root only), mode and times are set on its descriptor; it is published by a hard link that
never overwrites; the original is deleted only if its name still leads to the very file that was read, and that is decided
on the file itself, not on the name: the name is first renamed to `<name>.clockbot-kept-<random>` in the same folder
(atomic), the renamed file is compared with the one that was read, and only then unlinked; a file that is not ours is
never put back under its old name (the app's rotation removes and renames that name, so a file put back there can be deleted
by the app): it stays whole under `<name>.clockbot-kept-<hex>`, which the app never touches, and the result names both
names (`kept_as`, `was_named`). There is no stat-then-unlink window left. The cancel token
is looked at on every chunk (`CHUNK`, 256 KiB) and once more before the delete. Linux only: on a host without directory
descriptors `compress_steps` raises DriverRefused and `rotated_files` still lists (it opens nothing for writing).

A rotated name that comes back (the app renames `app.log.1` upward and makes `app.log.1` again) finds the `.gz` of an
earlier compress beside it. The one rule for that is written out in `clockbot/opsapi/gzname.py` (the legacy arm,
`opsapi/jobs.py` `_gzip_one`, follows the same rule): a `.gz` that reads back, whole, to exactly the bytes of the file
(byte for byte, checked in chunks: it stops at the first difference and when it would inflate past the file's length) means an earlier compress was cut off after publishing and before deleting, so the original
is deleted and the result says `finished an earlier compress`; any other `.gz` stays untouched and the file is compressed
to `<name>.<UTC yyyymmddTHHMMSSZ>.gz` (`-2` to `-9` if that is taken, then skipped with a reason). `rotated_files` counts
such a file, because the job acts on it.
"""
from __future__ import annotations

import asyncio
import errno
import os
import re
import secrets
import stat
import struct
import threading
import zlib

from clockbot.opsapi import gzname
from clockbot.opsapi.jobs import CancelToken, CompressTally, StepFailed
from clockbot.opsapi.preconditions import MET, NOT_CHECKED, NOT_MET

from .base import Check, DriverError, DriverRefused, DriverStep

COMPRESS_WAIT_S = 5.0         # one chunk plus an fsync: the longest wait of a compress step after a kill
COMPRESS_JOIN_S = 10.0        # after a task cancel: how long to let the worker put things back

# Rotated logs: `<name>.1` to `<name>.9`, or `<name>.log.<n>`. A `.gz` name and a live `<name>.log` never match.
ROTATED_RE = re.compile(r"^(?:.+\.log\.[0-9]{1,6}|.+\.[1-9])$")
CHUNK = 256 * 1024
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
CHANGED = "the log changed during compress; nothing deleted"
_IN_THE_WAY = ("{name}: a temporary copy {tmp} is in the way (another compress job may be running; if none is, it is a "
               "leftover you can remove)")
TINY_BYTES = 64     # a rotated file under this is left alone: gzip adds 18 bytes of its own and both files take a disk block, so compressing it frees no real space
KEPT_INFIX = ".clockbot-kept-"     # `<name>.clockbot-kept-<hex>`: what a log is renamed to just before it is deleted, and kept as if it was not ours
DEL_PREFIX = ".clockbot-del-"      # the same, for a name too long to add the infix to (and what the first version of this fix used)


def _swallow(fut: asyncio.Future) -> None:
    """Mark a future we stopped waiting for as looked at (its result or error is not wanted any more)."""
    if not fut.cancelled():
        fut.exception()


def verdict(st: os.stat_result, tmp_present: bool = False, no_free_name: bool = False) -> tuple[str, str] | None:
    """The one rule for a rotated file compress will not touch: None when it would act on it (compress it, or finish an
    earlier compress), else (`refused` or `skipped`, why). `compress_one` and `rotated_files` both use it, so what the
    template counts is what the job does. A `.gz` beside the file is no reason to leave it (see `gzname`).
    `tmp_present` is for the count only: the job itself finds a leftover temp when it creates its own (exclusive) and
    fails that file loudly, so a person removes it; the count leaves such a file out and `check_folder` names it.
    `no_free_name` is the case of a `.gz` already there and all nine names for a second copy taken. A file under
    `TINY_BYTES` is skipped: gzip adds 18 bytes of header and trailer, so such a file shrinks by a few dozen bytes at most
    (very repetitive text) or grows, and the file and its copy each take a whole disk block anyway; an app that rotates very
    fast makes such files all the time."""
    if stat.S_ISLNK(st.st_mode):
        return "refused", "is a symlink"
    if not stat.S_ISREG(st.st_mode):
        return "refused", "is not a regular file"
    if st.st_nlink > 1:
        return "refused", _other_names(st)
    if st.st_size < TINY_BYTES:
        return "skipped", f"is under {TINY_BYTES} bytes: compressing it would free no space"
    if tmp_present:
        return "skipped", "a temporary .gz.tmp copy is in the way (another compress job may be running; a leftover is named by the setup check)"
    if no_free_name:
        return "skipped", gzname.NO_FREE_NAME
    return None


def rotated_files(folder: str, include_links: bool = False) -> list[str]:
    """Names of the files in `folder` that compress would really touch: they match the rotation pattern and pass
    `verdict` (a regular file with one name). A hard-linked file, a symlink, a file with a leftover `.gz.tmp` and a file
    whose `.gz` exists with all nine second-copy names taken are left out, so `rotated_files_present` is not true for a
    folder where the job would do nothing. A file whose `.gz` exists is counted: the job compresses it again to a new
    name, or finishes the earlier compress (`gzname`). A file under `TINY_BYTES` is left out (compressing it frees no real space),
    so the count and the job agree. With
    `include_links` a symlink is listed too. A folder that is not a directory raises DriverError."""
    try:
        with os.scandir(os.path.realpath(folder)) as it:
            entries = list(it)
        names = {e.name for e in entries}
        out = []
        for e in entries:
            if not ROTATED_RE.fullmatch(e.name):
                continue
            try:
                st = e.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue                  # the app renamed it away after the listing: not a reason to fail the whole folder
            no_free = e.name + ".gz" in names and gzname.free_later_name(e.name, names.__contains__) is None
            if include_links and stat.S_ISLNK(st.st_mode) or verdict(
                    st, e.name + ".gz.tmp" in names, no_free) is None:
                out.append(e.name)
        return sorted(out)
    except OSError:
        raise DriverError(f"the folder {folder!r} is not a directory this process can list") from None


def all_tiny_reason(folder: str, svc: str) -> str | None:
    """Why `rotated_files` came back empty, when the reason is size: every file in `folder` that matches the rotation
    pattern is a regular file under `TINY_BYTES`, so the words say that compressing them would free no space. None when
    the folder has no such file, or any rotated-name entry is something else (a link, a bigger file): the caller keeps
    its own words for those. It reads the folder again, so call it only after `rotated_files` found nothing."""
    try:
        with os.scandir(os.path.realpath(folder)) as it:
            sizes = []
            for e in it:
                if not ROTATED_RE.fullmatch(e.name):
                    continue
                st = e.stat(follow_symlinks=False)
                sizes.append(stat.S_ISREG(st.st_mode) and st.st_size < TINY_BYTES)
    except OSError:
        return None
    if not sizes or not all(sizes):
        return None
    return f"the rotated files in {svc}'s folder are all under {TINY_BYTES} bytes: compressing them would free no space"


def _judge_opened(dfd: int, folder: str) -> None:
    """In the container install (a mount view is active), judge the folder this descriptor really is, not the path it
    was reached by: a symlink swapped in after the start's check must never send compress into `/data` or `/tmp`."""
    from ..readings import mounts          # lazily: the readings package imports this one
    if mounts.active() is None:
        return
    try:
        real = os.readlink(f"/proc/self/fd/{dfd}")
    except OSError:
        raise DriverRefused(f"compress_logs: cannot tell where the declared folder {folder!r} really is; nothing done") from None
    why = mounts.folder_problem(real)
    if why is not None:
        raise DriverRefused(f"compress_logs: the declared folder {folder!r} opens at {real}, which is {why}; nothing done")


def compress_steps(folder: str) -> list[DriverStep]:
    """One step per rotated file of the declared folder. `folder` is the action's declared folder, never a request value."""
    if not fd_ops():
        raise DriverRefused("compress_logs needs directory file descriptors (a Linux host); this host has none")
    root = os.path.realpath(folder)
    try:
        dfd = os.open(root, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC)
    except OSError:
        raise DriverError(f"compress_logs: the declared folder {folder!r} is not a directory") from None
    try:
        _judge_opened(dfd, folder)
        st = os.fstat(dfd)
        ident = (st.st_dev, st.st_ino)
        names = sorted(e.name for e in os.scandir(dfd)
                       if ROTATED_RE.fullmatch(e.name) and (e.is_symlink() or e.is_file(follow_symlinks=False)))
    finally:
        os.close(dfd)
    return _file_steps(root, ident, names)


def _file_steps(root: str, ident: tuple[int, int], names: list[str]) -> list[DriverStep]:
    """The steps of one compress job, one per name, all counting into ONE `jobs.CompressTally`: the same stop rule as the built-in
    table's single job (refusals >= 3 and >= the files that worked), checked after each file. The step that reaches it fails the job
    with the rule's own text and a record of every file tried, so a job whose every file is refused never ends as plain `done`."""
    tally = CompressTally()

    def one(name: str) -> DriverStep:
        async def fn(token: CancelToken) -> dict:
            token.check()
            halt = threading.Event()
            fut = asyncio.ensure_future(
                asyncio.to_thread(compress_one, root, ident, name, lambda: halt.is_set() or token.cancelled))
            fut.add_done_callback(_swallow)
            try:
                res = await asyncio.shield(fut)
            except asyncio.CancelledError:
                halt.set()                    # a kill that cancels the task: the worker puts things back first
                await asyncio.wait({fut}, timeout=COMPRESS_JOIN_S)
                raise
            if "cancelled" not in res:        # a file the kill left as it was is not a file tried
                tally.add(res)
                stop = tally.stop()
                if stop is not None:
                    raise stop
            return res
        return DriverStep(f"compress:{name}", fn, longest_wait_s=COMPRESS_WAIT_S)

    return [one(n) for n in names]


# ---- check: the folder -----------------------------------------------------------------------------
_FD_OPS = (bool(_O_DIRECTORY) and bool(_O_NOFOLLOW) and os.open in os.supports_dir_fd
           and os.link in os.supports_dir_fd and os.stat in os.supports_dir_fd and os.unlink in os.supports_dir_fd
           and os.rename in os.supports_dir_fd
           and hasattr(os, "fchmod"))


def fd_ops() -> bool:
    """True on a host that can do everything compress_logs needs through descriptors (Linux). Decided at import, so a
    test that swaps `os.link` for a wrapper does not turn it off."""
    return _FD_OPS


_STAMPED_TMP_RE = re.compile(r"^(?P<base>.+)\.[0-9]{8}T[0-9]{6}Z(?:-[2-9])?\.gz\.tmp$")


_KEPT_RE = re.compile(r"^.+\.clockbot-kept-[0-9a-f]{12}$")


def _leftover_of_rotated(n: str) -> bool:
    """What the setup check names in a log folder, none of it ever deleted by Clockbot (look before removing; all of it holds
    space): a temp of a rotated log, `<rotated>.gz.tmp` (it fails that file's step) or the temp of a second copy,
    `<rotated>.<UTC stamp>[-2..-9].gz.tmp` (stepped over; a compress that was killed while writing leaves one); and a whole
    rotated log kept under a private name, `<rotated>.clockbot-kept-<hex>` (or `.clockbot-del-<hex>` for a very long name):
    a crash between the rename and the delete leaves one, and so does a log that was not the file Clockbot had read (the app
    rotated in that instant): Clockbot never puts such a file back under a name the app's rotation deletes and renames."""
    if n.startswith(DEL_PREFIX) or _KEPT_RE.fullmatch(n):
        return True                       # a log renamed for its delete, left whole by a crash or because it was not ours
    if n.endswith(".gz.tmp") and ROTATED_RE.fullmatch(n[:-len(".gz.tmp")]):
        return True
    m = _STAMPED_TMP_RE.fullmatch(n)
    return bool(m and ROTATED_RE.fullmatch(m.group("base")))


def check_folder(sid: str, folder: str | None, source: str = "host") -> list[Check]:
    """Proofs for a folder compress_logs will work in, as the user this process runs as (the detail says which uid)."""
    def check(name, state, detail):
        return Check(f"{name}:{sid}", state, detail, source=source)

    if not folder:
        return [check("folder_declared", NOT_MET, "the action declares no folder")]
    root = os.path.realpath(folder)
    if not os.path.isdir(root):
        return [check("folder_exists", NOT_MET, f"{folder} is not a directory")]
    checks = [check("folder_exists", MET, root)]
    left: list[str] | None
    try:
        left = sorted(n for n in os.listdir(root) if _leftover_of_rotated(n))
    except OSError as exc:
        left = None                               # a folder that cannot be listed says nothing about leftovers
        checks.append(check("folder_leftovers", NOT_CHECKED,
                            f"could not list {root} to look for leftover .gz.tmp copies: {exc.strerror or exc}"))
    if left is not None:
        checks.append(check("folder_leftovers", NOT_MET if left else MET,
                            (f"leftover temp copies (a plain <name>.gz.tmp fails its file's step, a stamped one is stepped over, a `<name>.clockbot-kept-<hex>` name is a whole rotated log that was kept under a private name, never deleted: look before removing; all of them hold space): {', '.join(left[:5])}"
                             f"{' ...' if len(left) > 5 else ''}") if left else "no leftover .gz.tmp"))
    if not fd_ops():
        return checks + [check("folder_writable", NOT_CHECKED, "this host has no directory file descriptors, so "
                                                                 "compress_logs cannot run here")]
    try:
        dfd = os.open(root, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC)
    except OSError as exc:
        return checks + [check("folder_writable", NOT_MET, f"{root} cannot be opened ({exc.strerror})")]
    try:
        st = os.fstat(dfd)
        ident = (st.st_dev, st.st_ino)
        uid = os.geteuid() if hasattr(os, "geteuid") else "?"
        marker = f".clockbot-check-{secrets.token_hex(6)}"
        try:
            fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC, 0o600, dir_fd=dfd)
            os.close(fd)
            os.unlink(marker, dir_fd=dfd)
        except OSError as exc:
            checks.append(check("folder_writable", NOT_MET, f"this process (uid {uid}) cannot create a file in {root} "
                                                            f"({exc.strerror}); compress_logs would fail here"))
            return checks + [check("outside_symlink_refused", NOT_CHECKED, "needs a folder this process can write")]
        checks.append(check("folder_writable", MET, f"created and removed {marker} in {root} as uid {uid} "
                                                   f"(the check proves what this process can do, not another user)"))
        checks.append(_check_symlink_refused(sid, root, ident, dfd, source))
    finally:
        os.close(dfd)
    return checks


def _check_symlink_refused(sid: str, root: str, ident, dfd: int, source: str) -> Check:
    """Make a symlink named like a rotated log, pointing out of the folder, and run the real compress on it: it must
    be refused and leave no copy. The link is removed afterwards."""
    name = f".clockbot-check-{secrets.token_hex(6)}.1"
    label = f"outside_symlink_refused:{sid}"
    try:
        os.symlink(os.path.dirname(root) or "/", name, dir_fd=dfd)
    except OSError as exc:
        return Check(label, NOT_CHECKED, f"could not make the probe link ({exc.strerror})", source=source)
    try:
        result = compress_one(root, ident, name, lambda: False)
        stray = [n for n in (name + ".gz", name + ".gz.tmp") if _present(dfd, n)]
    finally:
        _unlink_quiet(dfd, name)
        for n in (name + ".gz", name + ".gz.tmp"):
            _unlink_quiet(dfd, n)
    if "refused" in result and not stray:
        return Check(label, MET, f"a symlink out of the folder is refused ({result['refused']})", source=source)
    return Check(label, NOT_MET, f"a symlink out of the folder was NOT refused: {result}", source=source)


# ---- compress_logs: one file, through file descriptors -----------------------------------------------
class _Stop(Exception):
    """The kill was seen inside the worker."""


WHAT = "what"      # `"kind": "what"`: the file was refused or skipped for what it is, not for anything that happened to it


def _refused(name: str, why: str) -> dict:
    """A refusal for what the file is (a symlink, not a regular file, a second hard link): marked `"kind": "what"`, so the job's
    stop text (`jobs.CompressTally.stop`) does not count it as a file Clockbot tried to compress."""
    return {"file": name, "refused": why, "kind": WHAT}


def _moved(name: str, why: str, **extra) -> dict:
    """A refusal that means the app changed the file under us (rotated, replaced or deleted it while we worked). Only these carry
    `"moved": True`, and only these count toward the job's stop rule (`jobs.CompressTally.stop`): a symlink or a hard-linked file
    is refused too, but the app changed nothing, so it is recorded and never stops a job."""
    return {"file": name, "refused": why, "moved": True, **extra}


def _other_names(st: os.stat_result) -> str:
    return f"has other names (st_nlink {st.st_nlink}); a log with a second hard link is never compressed"


def _present(dfd: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _unlink_quiet(dfd: int, name: str) -> None:
    """Remove a name this code made (a temp, a probe). Gone already is fine; a directory swapped in under the name stays
    and is reported (a leftover the next run refuses by name), never a raw OSError."""
    try:
        os.unlink(name, dir_fd=dfd)
    except FileNotFoundError:
        pass
    except OSError as exc:
        if exc.errno not in (errno.EISDIR, errno.EPERM):
            raise
        raise StepFailed(f"{name} was replaced by something that is not a file ({exc.strerror}); it is left in "
                         f"place, remove it by hand") from None


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


def _fsync_dir(dfd: int) -> None:
    try:
        os.fsync(dfd)
    except OSError as exc:
        if exc.errno != errno.EINVAL:     # a filesystem that cannot fsync a directory
            raise


def _open_folder(root: str, ident: tuple[int, int]) -> int:
    try:
        dfd = os.open(root, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC)
    except OSError as exc:
        raise StepFailed(f"the declared folder cannot be opened ({exc.strerror}); nothing done") from None
    st = os.fstat(dfd)
    if (st.st_dev, st.st_ino) != ident:
        os.close(dfd)
        raise StepFailed("the declared folder was replaced since the steps were built; nothing done")
    return dfd


def compress_one(root: str, ident: tuple[int, int], name: str, stop) -> dict:
    """gzip one rotated file of the declared folder. Everything goes through the folder's file descriptor and the file's
    own descriptors, never through a path that could be swapped: the log is opened `O_NOFOLLOW` by name, the temp copy
    is made `O_EXCL`, its mode, owner and times are set on its descriptor, it is published by a hard link that never
    overwrites, and the original is deleted only if the name still leads to the very file that was read."""
    dfd = _open_folder(root, ident)
    try:
        return _compress_in(dfd, name, stop)
    finally:
        os.close(dfd)


def _compress_in(dfd: int, name: str, stop) -> dict:
    gz, tmp = name + ".gz", name + ".gz.tmp"
    try:
        st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError:
        return {"file": name, "skipped": "the file is gone"}
    why = verdict(st)
    if why is not None:
        return {"file": name, why[0]: why[1], "kind": WHAT}      # `verdict`: what the file is (a symlink, other names, under the floor, ...)
    gz_present = _present(dfd, gz)
    if gz_present and _present(dfd, tmp):
        raise StepFailed(_IN_THE_WAY.format(name=name, tmp=tmp))
    try:
        src = os.open(name, os.O_RDONLY | _O_NOFOLLOW | _O_CLOEXEC | _O_NONBLOCK, dir_fd=dfd)
    except FileNotFoundError:
        return {"file": name, "skipped": "the file is gone"}
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return _refused(name, "is a symlink")
        raise StepFailed(f"{name}: cannot be opened ({exc.strerror}); nothing done") from None
    try:
        fst = os.fstat(src)
        if not stat.S_ISREG(fst.st_mode):
            return _refused(name, "is not a regular file")
        if not os.path.samestat(st, fst):
            return _moved(name, "changed while being opened")
        if fst.st_nlink > 1:
            return _refused(name, _other_names(fst))
        if gz_present:
            try:
                complete = _is_complete_copy(dfd, gz, src, fst, stop)
            except _Stop:
                return {"file": name, "cancelled": "kill seen: nothing changed"}
            if complete:
                return _finish_earlier(dfd, name, src, fst, stop)
            os.lseek(src, 0, os.SEEK_SET)
            return _compress_beside(dfd, name, src, fst, stop)
        return _compress_to(dfd, name, gz, src, fst, stop)
    finally:
        os.close(src)


def _compress_to(dfd: int, name: str, gz: str, src: int, fst: os.stat_result, stop) -> dict:
    """The first compress of `name`: temp `<gz>.tmp` (exclusive; one already there is somebody's and fails the file)."""
    tmp = gz + ".tmp"
    try:
        tmp_fd = os.open(tmp, os.O_RDWR | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC, 0o600, dir_fd=dfd)
    except FileExistsError:
        raise StepFailed(_IN_THE_WAY.format(name=name, tmp=tmp)) from None
    except OSError as exc:
        raise StepFailed(f"{name}: cannot make {tmp} ({exc.strerror}); nothing done") from None
    return _with_temp(dfd, name, gz, tmp, src, fst, tmp_fd, stop)


def _compress_beside(dfd: int, name: str, src: int, fst: os.stat_result, stop) -> dict:
    """`name.gz` is there and is not a complete copy of `name` (another round's, or not ours): leave it alone and compress
    to the first free `<name>.<stamp>[-k].gz`. A name or temp already taken is stepped over (never opened for writing);
    all nine taken is a skip with a reason."""
    for gz in gzname.later_gz_names(name):
        tmp = gz + ".tmp"
        if _present(dfd, gz) or _present(dfd, tmp):
            continue
        try:
            tmp_fd = os.open(tmp, os.O_RDWR | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC, 0o600, dir_fd=dfd)
        except FileExistsError:
            continue                      # it appeared since we looked: somebody else's, stepped over
        except OSError as exc:
            raise StepFailed(f"{name}: cannot make {tmp} ({exc.strerror}); nothing done") from None
        out = _with_temp(dfd, name, gz, tmp, src, fst, tmp_fd, stop)
        if "bytes_after" in out:
            out["copy"] = gz
        return out
    return {"file": name, "skipped": gzname.NO_FREE_NAME, "kind": WHAT}


def _with_temp(dfd: int, name: str, gz: str, tmp: str, src: int, fst: os.stat_result, tmp_fd: int, stop) -> dict:
    try:
        return _copy_and_publish(dfd, name, gz, tmp, src, fst, tmp_fd, stop)
    except _Stop:
        return {"file": name, "cancelled": "kill seen: original kept, temporary copy removed"}
    except OSError as exc:
        raise StepFailed(f"{name}: {exc.strerror} (errno {exc.errno}); original kept") from None
    finally:
        os.close(tmp_fd)
        _unlink_quiet(dfd, tmp)      # removes the temp NAME (never followed); a published `.gz` is another name and stays


def _is_complete_copy(dfd: int, gz: str, src: int, fst: os.stat_result, stop) -> bool:
    """True only when `gz` is a regular file (opened `O_NOFOLLOW`, never a link) that decompresses, whole, to exactly the
    bytes of the log, byte for byte (`gzname.gz_matches`: it stops at the first byte that differs, and as soon as the
    stream would inflate past the log's length), and the log did not change while it was read. Anything else (not gzip,
    cut short, trailing bytes, other bytes, a link) is False. The `.gz` is only read, never written."""
    try:
        gfd = os.open(gz, os.O_RDONLY | _O_NOFOLLOW | _O_CLOEXEC | _O_NONBLOCK, dir_fd=dfd)
    except OSError:
        return False
    try:
        if not stat.S_ISREG(os.fstat(gfd).st_mode):
            return False

        def reader(fd):
            def one(n):
                _look(stop)
                return os.read(fd, n)
            return one

        try:
            same = gzname.gz_matches(reader(gfd), reader(src), fst.st_size)
        except OSError:
            return False
        after = os.fstat(src)
        return same and after.st_size == fst.st_size and after.st_mtime_ns == fst.st_mtime_ns
    finally:
        os.close(gfd)


def _private_name(name: str) -> str:
    """`<name>.clockbot-kept-<hex>`, the name a file is renamed to just before it may be deleted; a short private name when `name`
    is too long to add to (the same rules apply)."""
    tag = secrets.token_hex(6)
    private = f"{name}{KEPT_INFIX}{tag}"
    if len(os.fsencode(private)) > 255:
        private = f"{DEL_PREFIX}{tag}"
    return private


def _take_away(dfd: int, name: str, ident: tuple[int, int]) -> tuple[bool, dict]:
    """Delete `name` only if it is the file with `ident` (st_dev, st_ino) and has one name, with no window between the check and
    the delete: the name is renamed (atomic, whatever the name leads to right now) to `<name>.clockbot-kept-<random>` in the same
    folder, the renamed file is compared, and only a file that is ours is unlinked. A file that is not ours (the app rotated in
    the last microseconds, or a second name appeared) is NEVER put back under its old name: that name belongs to the app's
    rotation, which renames and removes it (CPython's `doRollover` removes whatever it finds at the name it is about to
    use), so a file put back there can be deleted by the app. It stays whole under the kept name, which the app never
    touches, and the result names both (`kept_as`, `was_named`); the setup check names it. Returns (deleted, extra result
    keys). Nothing is lost and nothing is overwritten on any path."""
    private = _private_name(name)
    try:
        os.rename(name, private, src_dir_fd=dfd, dst_dir_fd=dfd)
    except FileNotFoundError:
        return False, {}
    try:
        st = os.stat(private, dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError:
        return False, {}
    if (st.st_dev, st.st_ino) == ident and st.st_nlink == 1 and stat.S_ISREG(st.st_mode):
        try:
            os.unlink(private, dir_fd=dfd)
        except FileNotFoundError:
            pass
        return True, {}
    return False, {"kept_as": private, "was_named": name}


def _finish_earlier(dfd: int, name: str, src: int, fst: os.stat_result, stop) -> dict:
    """An earlier compress was cut off between its publish and its delete: the copy is whole, so the original goes, by the
    same guard as the delete of a fresh compress (the name still leads to the file that was read)."""
    if stop():
        return {"file": name, "cancelled": "kill seen: nothing changed"}
    try:
        cur = os.stat(name, dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError:
        cur = None
    if cur is None or (cur.st_dev, cur.st_ino) != (fst.st_dev, fst.st_ino) or cur.st_nlink != 1:
        return _moved(name, CHANGED)
    deleted, extra = _take_away(dfd, name, (fst.st_dev, fst.st_ino))
    if not deleted:
        return _moved(name, CHANGED, **extra)
    return {"file": name, "finished": gzname.FINISHED, "bytes_freed": fst.st_size}


def _look(stop) -> None:
    if stop():
        raise _Stop()


def _copy_and_publish(dfd: int, name: str, gz: str, tmp: str, src: int, fst: os.stat_result, tmp_fd: int,
                      stop) -> dict:
    # 1. write: gzip header, deflate chunk by chunk (the token is looked at on every chunk), crc and length trailer
    mtime = min(max(int(fst.st_mtime), 0), 0xFFFFFFFF)
    _write_all(tmp_fd, b"\x1f\x8b\x08\x00" + struct.pack("<I", mtime) + b"\x00\x03")
    comp, crc_in, n_in = zlib.compressobj(6, zlib.DEFLATED, -15), 0, 0
    while True:
        _look(stop)
        chunk = os.read(src, CHUNK)
        if not chunk:
            break
        n_in += len(chunk)
        crc_in = zlib.crc32(chunk, crc_in)
        _write_all(tmp_fd, comp.compress(chunk))
    _write_all(tmp_fd, comp.flush() + struct.pack("<II", crc_in & 0xFFFFFFFF, n_in & 0xFFFFFFFF))
    os.fsync(tmp_fd)
    # 2. read the copy back through the same descriptor and compare it with what was read from the log
    os.lseek(tmp_fd, 0, os.SEEK_SET)
    inflate, n_back, crc_back = zlib.decompressobj(31), 0, 0
    try:
        while True:
            _look(stop)
            data = os.read(tmp_fd, CHUNK)
            if not data:
                break
            while data:
                part = inflate.decompress(data, CHUNK)
                n_back += len(part)
                crc_back = zlib.crc32(part, crc_back)
                data = inflate.unconsumed_tail
                if data:
                    _look(stop)
    except zlib.error as exc:
        raise StepFailed(f"{name}: the compressed copy does not read back ({exc}); nothing deleted") from None
    if not inflate.eof or inflate.unused_data:
        raise StepFailed(f"{name}: the compressed copy is cut short or has trailing bytes; nothing deleted")
    after = os.fstat(src)
    if (n_back != n_in or crc_back != crc_in or n_in != fst.st_size or after.st_size != fst.st_size
            or after.st_mtime_ns != fst.st_mtime_ns):
        raise StepFailed(f"{name}: changed while being compressed, or the compressed copy does not match "
                         f"(read {n_in}, copy holds {n_back}, file is {after.st_size}); nothing deleted")
    # 3. owner (only root may), mode and times, all on the descriptor of the file that was made here
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        os.fchown(tmp_fd, fst.st_uid, fst.st_gid)
    os.fchmod(tmp_fd, stat.S_IMODE(fst.st_mode) & 0o777)   # no setuid or setgid bit on a gzip
    os.utime(tmp_fd, ns=(fst.st_atime_ns, fst.st_mtime_ns))
    os.fsync(tmp_fd)
    _look(stop)
    # 4. publish: a hard link that never overwrites and never follows a symlink at the temp name
    try:
        os.link(tmp, gz, src_dir_fd=dfd, dst_dir_fd=dfd, follow_symlinks=False)
    except FileExistsError:
        return _moved(name, f"{gz} appeared while compressing; it was not overwritten")
    except OSError as exc:
        raise StepFailed(f"{name}: cannot publish {gz} by hard link ({exc.strerror}); no copy is made without hard "
                         f"links, the original is kept") from None
    mine = os.fstat(tmp_fd)
    try:
        pub = os.stat(gz, dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError:
        pub = None
    if pub is None or not os.path.samestat(mine, pub):
        if pub is not None and stat.S_ISLNK(pub.st_mode):
            _unlink_quiet(dfd, gz)       # a link to the symlink that was swapped in: only the name goes
        return _moved(name, f"the temporary copy was replaced while compressing, so {gz} was not published; "
                           f"nothing deleted")
    _fsync_dir(dfd)
    # 5. one more look right before the delete, and the name must still lead to the file that was read
    if stop():
        extra = _remove_published(dfd, gz, mine)
        return {"file": name, "cancelled": "kill seen: original kept, the published copy removed", **extra}
    try:
        cur = os.stat(name, dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError:
        cur = None
    now_src = os.fstat(src)
    if cur is None or (cur.st_dev, cur.st_ino) != (now_src.st_dev, now_src.st_ino) or cur.st_nlink != 1:
        return _moved(name, CHANGED, **_remove_published(dfd, gz, mine))
    deleted, extra = _take_away(dfd, name, (now_src.st_dev, now_src.st_ino))   # the one thing this driver deletes
    if not deleted:
        return _moved(name, CHANGED, **extra, **_remove_published(dfd, gz, mine))
    return {"file": name, "bytes_before": n_in, "bytes_after": mine.st_size}


def _remove_published(dfd: int, gz: str, mine: os.stat_result) -> dict:
    """Remove our published copy `gz` if it is still the file we made. Used for every refusal, also when the app has already
    deleted the original (its own pruning): the log was the app's to lose, a copy kept of it would be space used for nothing, and
    repeated jobs under fast rotation would pile such copies up (one rotation at `backupCount` is enough to make one). So a
    refused file costs nothing, the same as not having compressed it, and no result says "kept".
    Like the original's delete (`_take_away`) there is no check-then-delete window: `gz` is first renamed (atomic, whatever the
    name leads to right now) to a private name, the renamed file is compared with the one we made, and only ours is unlinked. A
    file another process put at that name in the meantime is not ours: it is linked back under its name (a link never
    overwrites; if the name is taken again it stays whole under the private name) and is never deleted. Returns the extra result
    keys: empty, or `copy_kept_as` and `copy_was_named` for a file that could not be put back (not `kept_as` and `was_named`:
    those name the app's own file kept by `_take_away`, and one result can carry both pairs)."""
    private = _private_name(gz)
    try:
        os.rename(gz, private, src_dir_fd=dfd, dst_dir_fd=dfd)
    except FileNotFoundError:
        return {}
    try:
        cur = os.stat(private, dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError:
        return {}
    if os.path.samestat(mine, cur):
        _unlink_quiet(dfd, private)
        return {}
    try:
        os.link(private, gz, src_dir_fd=dfd, dst_dir_fd=dfd, follow_symlinks=False)
    except OSError:
        return {"copy_kept_as": private, "copy_was_named": gz}      # the name was taken again (or cannot be linked): it stays whole, named
    _unlink_quiet(dfd, private)
    return {}
