"""compress_logs works the second time (the product driver: clockbot/drivers/hostfiles.py).

An app that rotates by renaming makes `app.log.1` again while the `.gz` of the first compress is still there. The rule
is in clockbot/opsapi/gzname.py; the legacy arm's copy of these tests is tests/opsapi/test_compress_twice.py.
Linux only (directory file descriptors); the Windows run skips this file."""
from __future__ import annotations

import gzip
import os
import stat

import pytest

from clockbot.drivers import hostfiles as hf
from clockbot.drivers.systemd import SystemdDriver
from clockbot.opsapi import gzname
from clockbot.opsapi.jobs import CancelToken, StepFailed

from .fakes import FakeRun

pytestmark = pytest.mark.skipif(not hasattr(os, "O_DIRECTORY") or not hasattr(os, "fchmod"),
                                reason="needs a Linux host (directory file descriptors)")

UNIT = "cb-sample-web.service"
STAMP = "20261128T221543Z"
NEW = b"the second round of the log\n" * 400
OLD = b"the first round of the log\n" * 300


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    monkeypatch.setattr(gzname, "utc_stamp", lambda: STAMP)


def folder_of(tmp_path, files: dict):
    d = tmp_path / "logs"
    d.mkdir()
    for name, body in files.items():
        (d / name).write_bytes(body)
    return d


def listing(d):
    return sorted(p.name for p in d.iterdir())


def steps_of(folder):
    return SystemdDriver(run=FakeRun()).steps("compress_logs", UNIT, {}, folder=str(folder))


async def run_all(folder) -> list[dict]:
    out = []
    for s in steps_of(folder):
        try:
            out.append(await s.fn(CancelToken()))
        except StepFailed as exc:
            out.append({"file": s.name.removeprefix("compress:"), "failed": str(exc)})
    return out


async def run_one(folder) -> dict:
    (out,) = await run_all(folder)
    return out


# ---- the second compress frees bytes ------------------------------------------------------------------------------
async def test_a_second_compress_after_a_reused_name_frees_bytes(tmp_path):
    old_gz = gzip.compress(OLD)
    d = folder_of(tmp_path, {"app.log": b"live", "app.log.1": NEW, "app.log.1.gz": old_gz})
    out = await run_one(d)
    new_gz = d / f"app.log.1.{STAMP}.gz"
    assert out["bytes_before"] == len(NEW) and out["bytes_after"] == new_gz.stat().st_size < len(NEW)
    assert out["copy"] == new_gz.name
    assert listing(d) == sorted(["app.log", "app.log.1.gz", f"app.log.1.{STAMP}.gz"])
    assert gzip.decompress(new_gz.read_bytes()) == NEW
    assert (d / "app.log.1.gz").read_bytes() == old_gz           # the old copy: byte for byte what it was
    assert (d / "app.log").read_bytes() == b"live"


async def test_a_third_round_gets_its_own_name_and_keeps_both_older_copies(tmp_path, monkeypatch):
    d = folder_of(tmp_path, {"app.log.1": NEW, "app.log.1.gz": gzip.compress(OLD)})
    await run_one(d)
    (d / "app.log.1").write_bytes(NEW + b"third\n")                # rotation makes app.log.1 yet again
    monkeypatch.setattr(gzname, "utc_stamp", lambda: "20261128T231543Z")
    out = await run_one(d)
    assert out["bytes_after"] < out["bytes_before"]
    assert listing(d) == sorted(["app.log.1.20261128T231543Z.gz", "app.log.1.gz", f"app.log.1.{STAMP}.gz"])


async def test_the_new_copy_keeps_the_mode_and_times_of_its_source(tmp_path):
    d = folder_of(tmp_path, {"app.log.1": NEW, "app.log.1.gz": gzip.compress(OLD)})
    os.chmod(d / "app.log.1", 0o640)
    os.utime(d / "app.log.1", ns=(1_600_000_000 * 10**9, 1_600_000_123 * 10**9))
    await run_one(d)
    st = (d / f"app.log.1.{STAMP}.gz").stat()
    assert stat.S_IMODE(st.st_mode) == 0o640 and st.st_mtime_ns == 1_600_000_123 * 10**9 and st.st_nlink == 1


# ---- (a) the earlier compress was cut off between its rename and its unlink -------------------------------------------
async def test_a_complete_copy_beside_the_source_finishes_the_earlier_compress(tmp_path):
    full = gzip.compress(NEW)
    d = folder_of(tmp_path, {"app.log.1": NEW, "app.log.1.gz": full})
    out = await run_one(d)
    assert out == {"file": "app.log.1", "finished": gzname.FINISHED, "bytes_freed": len(NEW)}
    assert listing(d) == ["app.log.1.gz"] and (d / "app.log.1.gz").read_bytes() == full   # no second copy, copy kept


@pytest.mark.parametrize("why,gz", [
    ("same length, other bytes", gzip.compress(bytes(len(NEW)))),
    ("cut short", gzip.compress(NEW)[:-9]),
    ("a prefix of the source, whole", gzip.compress(NEW[:-1])),
    ("not gzip at all", b"someone's note"),
    ("trailing bytes after the stream", gzip.compress(NEW) + b"junk"),
    ("empty", b""),
], ids=["same-length-other-bytes", "cut-short", "prefix-whole", "not-gzip", "trailing-bytes", "empty"])
async def test_a_gz_that_is_not_a_complete_copy_never_lets_the_source_go_unverified(tmp_path, why, gz):
    d = folder_of(tmp_path, {"app.log.1": NEW, "app.log.1.gz": gz})
    out = await run_one(d)
    assert "finished" not in out, why
    assert (d / "app.log.1.gz").read_bytes() == gz, why
    new_gz = d / f"app.log.1.{STAMP}.gz"
    assert gzip.decompress(new_gz.read_bytes()) == NEW and not (d / "app.log.1").exists()   # gone only after a verified copy


async def test_a_gz_that_is_a_symlink_is_not_followed_and_not_trusted(tmp_path):
    d = folder_of(tmp_path, {"app.log.1": NEW})
    elsewhere = tmp_path / "elsewhere.gz"
    elsewhere.write_bytes(gzip.compress(NEW))                      # a perfect copy, but behind a link
    os.symlink(elsewhere, d / "app.log.1.gz")
    out = await run_one(d)
    assert "finished" not in out and (d / "app.log.1.gz").is_symlink()
    assert gzip.decompress((d / f"app.log.1.{STAMP}.gz").read_bytes()) == NEW and elsewhere.read_bytes() == gzip.compress(NEW)


async def test_the_source_grows_while_it_is_checked_against_a_complete_copy_then_nothing_is_lost(tmp_path, monkeypatch):
    full = gzip.compress(NEW)
    d = folder_of(tmp_path, {"app.log.1": NEW, "app.log.1.gz": full})
    real, hit = os.read, []

    def grow(fd, n):                                # the writer comes back while the copy is being compared
        data = real(fd, n)
        if not hit and data[:8] == NEW[:8]:
            hit.append(1)
            with open(d / "app.log.1", "ab") as f:
                f.write(b"more\n")
        return data

    monkeypatch.setattr(os, "read", grow)
    out = await run_one(d)
    monkeypatch.setattr(os, "read", real)
    assert hit and (d / "app.log.1.gz").read_bytes() == full
    if (d / "app.log.1").exists():                 # kept: the copy no longer matches what is there
        assert (d / "app.log.1").read_bytes().endswith(b"more\n")
    else:                                          # or moved to a verified new copy of what was there
        assert gzip.decompress((d / f"app.log.1.{STAMP}.gz").read_bytes()).endswith(b"more\n")
    assert "finished" not in out


# ---- the new name is taken, too --------------------------------------------------------------------------------
async def test_a_taken_new_name_goes_to_dash_2(tmp_path):
    taken = gzip.compress(b"an earlier second copy")
    d = folder_of(tmp_path, {"app.log.1": NEW, "app.log.1.gz": gzip.compress(OLD), f"app.log.1.{STAMP}.gz": taken})
    out = await run_one(d)
    assert out["copy"] == f"app.log.1.{STAMP}-2.gz"
    assert gzip.decompress((d / f"app.log.1.{STAMP}-2.gz").read_bytes()) == NEW
    assert (d / f"app.log.1.{STAMP}.gz").read_bytes() == taken and not (d / "app.log.1").exists()


async def test_a_leftover_temp_of_the_new_name_is_stepped_over_and_left_alone(tmp_path):
    d = folder_of(tmp_path, {"app.log.1": NEW, "app.log.1.gz": gzip.compress(OLD),
                             f"app.log.1.{STAMP}.gz.tmp": b"someone's"})
    await run_one(d)
    assert (d / f"app.log.1.{STAMP}.gz.tmp").read_bytes() == b"someone's"
    assert gzip.decompress((d / f"app.log.1.{STAMP}-2.gz").read_bytes()) == NEW


async def test_all_nine_names_taken_skips_with_a_reason_and_changes_nothing(tmp_path):
    files = {"app.log.1": NEW, "app.log.1.gz": gzip.compress(OLD)}
    for n in gzname.later_gz_names("app.log.1"):
        files[n] = b"taken " + n.encode()
    d = folder_of(tmp_path, files)
    before = {p.name: p.read_bytes() for p in d.iterdir()}
    out = await run_one(d)
    assert out == {"file": "app.log.1", "skipped": gzname.NO_FREE_NAME, "kind": "what"}
    assert {p.name: p.read_bytes() for p in d.iterdir()} == before


async def test_a_new_name_that_appears_while_compressing_is_never_overwritten(tmp_path, monkeypatch):
    d = folder_of(tmp_path, {"app.log.1": NEW, "app.log.1.gz": gzip.compress(OLD)})
    real_link = os.link

    def appear(src, dst, *a, **k):                 # someone publishes the very name between our check and our link
        (d / dst).write_bytes(b"theirs")
        return real_link(src, dst, *a, **k)

    monkeypatch.setattr(os, "link", appear)
    out = await run_one(d)
    assert "was not overwritten" in out["refused"]
    assert (d / f"app.log.1.{STAMP}.gz").read_bytes() == b"theirs" and (d / "app.log.1").read_bytes() == NEW
    assert listing(d) == sorted(["app.log.1", "app.log.1.gz", f"app.log.1.{STAMP}.gz"])


# ---- refusals stay as they are --------------------------------------------------------------------------------------
async def test_a_leftover_gz_tmp_beside_an_existing_gz_still_fails_loudly(tmp_path):
    d = folder_of(tmp_path, {"app.log.1": NEW, "app.log.1.gz": gzip.compress(OLD), "app.log.1.gz.tmp": b"someone's"})
    out = await run_one(d)
    assert "is in the way" in out["failed"] and "another compress job may be running" in out["failed"]
    assert (d / "app.log.1.gz.tmp").read_bytes() == b"someone's" and (d / "app.log.1").read_bytes() == NEW
    assert listing(d) == ["app.log.1", "app.log.1.gz", "app.log.1.gz.tmp"]


async def test_a_hard_linked_source_with_a_gz_is_still_refused(tmp_path):
    d = folder_of(tmp_path, {"app.log.1": NEW, "app.log.1.gz": gzip.compress(NEW)})
    os.link(d / "app.log.1", tmp_path / "other-name")
    out = await run_one(d)
    assert "st_nlink 2" in out["refused"] and (d / "app.log.1").exists()


async def test_a_symlink_source_with_a_gz_is_still_refused(tmp_path):
    d = folder_of(tmp_path, {"app.log.1.gz": gzip.compress(NEW)})
    (tmp_path / "target").write_bytes(NEW)
    os.symlink(tmp_path / "target", d / "app.log.1")
    out = await run_one(d)
    assert out == {"file": "app.log.1", "refused": "is a symlink", "kind": "what"} and (tmp_path / "target").exists()


# ---- never touched ---------------------------------------------------------------------------------------------
async def test_an_existing_gz_is_byte_for_byte_unchanged_after_the_job(tmp_path):
    files = {"app.log.1": NEW, "app.log.1.gz": gzip.compress(OLD), "app.log.2": OLD, "app.log.2.gz": gzip.compress(OLD),
             "app.log.3": NEW, "app.log.3.gz": b"not gzip", "other.log.9.gz": b"somebody else's"}
    d = folder_of(tmp_path, files)
    gzs = {n: b for n, b in files.items() if n.endswith(".gz")}
    await run_all(d)
    for n, b in gzs.items():
        assert (d / n).read_bytes() == b, n
    assert listing(d) == sorted(set(gzs) | {f"app.log.1.{STAMP}.gz", f"app.log.3.{STAMP}.gz"})


async def test_the_live_log_is_never_touched(tmp_path):
    d = folder_of(tmp_path, {"app.log": b"live\n", "app.log.1": NEW, "app.log.1.gz": gzip.compress(OLD)})
    os.utime(d / "app.log", (1_600_000_000, 1_600_000_000))
    await run_all(d)
    assert (d / "app.log").read_bytes() == b"live\n" and int((d / "app.log").stat().st_mtime) == 1_600_000_000


async def test_a_kill_after_the_copy_is_written_leaves_the_old_gz_and_the_source(tmp_path):
    d = folder_of(tmp_path, {"app.log.1": NEW, "app.log.1.gz": gzip.compress(OLD)})
    (step,) = steps_of(d)
    token = CancelToken()
    real_link = os.link

    def kill_then_link(*a, **k):
        token.cancel()
        return real_link(*a, **k)

    import unittest.mock as um
    with um.patch.object(os, "link", kill_then_link):
        out = await step.fn(token)
    assert "cancelled" in out and (d / "app.log.1").read_bytes() == NEW
    assert listing(d) == ["app.log.1", "app.log.1.gz"] and (d / "app.log.1.gz").read_bytes() == gzip.compress(OLD)


# ---- the names ---------------------------------------------------------------------------------------------------
def test_no_new_name_reads_as_a_rotated_log():
    names = gzname.later_gz_names("app.log.1")
    assert len(names) == 9 and names[0] == f"app.log.1.{STAMP}.gz" and names[1] == f"app.log.1.{STAMP}-2.gz"
    assert names[-1] == f"app.log.1.{STAMP}-9.gz"
    for n in names + [n + ".tmp" for n in names] + gzname.later_gz_names("syslog.3") + gzname.later_gz_names("x.log.12"):
        assert not hf.ROTATED_RE.fullmatch(n), n


async def test_a_new_copy_is_never_taken_for_a_log_by_the_next_compress(tmp_path):
    d = folder_of(tmp_path, {"app.log.1": NEW, "app.log.1.gz": gzip.compress(OLD)})
    await run_one(d)
    assert steps_of(d) == [] and hf.rotated_files(str(d)) == []


# ---- the count is what the job does ---------------------------------------------------------------------------------
def _shapes():
    full, old = gzip.compress(NEW), gzip.compress(OLD)
    nine = {n: b"x" for n in gzname.later_gz_names("app.log.4")}
    return {
        "plain": {"app.log": b"live", "app.log.1": NEW, "syslog.3": NEW, "x.log.12": NEW},
        "stale gz": {"app.log.1": NEW, "app.log.1.gz": old},
        "complete gz": {"app.log.1": NEW, "app.log.1.gz": full},
        "mixed": {"a.log.1": NEW, "b.log.2": NEW, "b.log.2.gz": old, "c.log.3": NEW, "c.log.3.gz": full, "d.4": NEW},
        "name taken": {"app.log.1": NEW, "app.log.1.gz": old, f"app.log.1.{STAMP}.gz": b"x"},
        "all nine taken": {"app.log.4": NEW, "app.log.4.gz": old, **nine, "app.log.5": NEW},
        "leftover tmp": {"app.log.1": NEW, "app.log.1.gz.tmp": b"x", "app.log.2": NEW},
        "leftover tmp and gz": {"app.log.1": NEW, "app.log.1.gz": old, "app.log.1.gz.tmp": b"x"},
        "gz alone": {"app.log": b"live", "app.log.1.gz": old, f"app.log.2.{STAMP}.gz": old},
        "no rotated": {"app.log": b"live", "notes.txt": b"x", "app.log.bak": b"x", "keep.0": b"x"},
        "empty": {},
    }


@pytest.mark.parametrize("shape", list(_shapes()))
async def test_the_count_and_the_job_list_the_same_files(tmp_path, shape):
    d = folder_of(tmp_path, _shapes()[shape])
    counted = hf.rotated_files(str(d))
    acted = sorted(o["file"] for o in await run_all(d) if "bytes_before" in o or "finished" in o)
    assert acted == counted, f"{shape}: the template counts {counted}, the job acted on {acted}"


@pytest.mark.parametrize("shape", ["hard link", "hard link with gz", "symlink", "directory"])
async def test_the_count_and_the_job_list_the_same_files_for_refused_shapes(tmp_path, shape):
    d = folder_of(tmp_path, {"app.log.1": NEW, "app.log.2": NEW})
    if shape.startswith("hard link"):
        os.link(d / "app.log.2", tmp_path / "other")
        if shape.endswith("gz"):
            (d / "app.log.2.gz").write_bytes(gzip.compress(OLD))
    elif shape == "symlink":
        os.unlink(d / "app.log.2")
        os.symlink(tmp_path / "x", d / "app.log.2")
    else:
        os.unlink(d / "app.log.2")
        os.mkdir(d / "app.log.2")
    counted = hf.rotated_files(str(d))
    acted = sorted(o["file"] for o in await run_all(d) if "bytes_before" in o or "finished" in o)
    assert acted == counted == ["app.log.1"], shape


def test_the_verdict_has_no_gz_refusal_any_more(tmp_path):
    f = tmp_path / "x.log.1"
    f.write_bytes(b"x" * 100)
    st = os.lstat(f)
    assert hf.verdict(st) is None
    assert hf.verdict(st, tmp_present=True)[0] == "skipped"
    assert hf.verdict(st, no_free_name=True) == ("skipped", gzname.NO_FREE_NAME)
