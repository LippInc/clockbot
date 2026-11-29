"""compress_logs works the second time (legacy arm: clockbot/opsapi/jobs.py `_gzip_one`).

An app that rotates by renaming makes `app.log.1` again while the `.gz` of the first compress is still there. The rule
is in clockbot/opsapi/gzname.py; the product driver's copy of these tests is tests/drivers/test_hostfiles_twice.py."""
from __future__ import annotations

import gzip
import io
import os
import zlib
from pathlib import Path

import pytest

from clockbot.agent import collector
from clockbot.drivers import hostfiles
from clockbot.opsapi import gzname, jobs, telemetry
from clockbot.opsapi.jobs import CancelToken, StepFailed

pytestmark = pytest.mark.skipif(not hostfiles.fd_ops(), reason="needs a Linux host (the legacy arm calls the driver, which uses directory file descriptors)")

STAMP = "20261128T221543Z"
NEW = b"the second round of the log\n" * 400
OLD = b"the first round of the log\n" * 300


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    monkeypatch.setattr(gzname, "utc_stamp", lambda: STAMP)


def folder_of(tmp_path, files: dict) -> Path:
    d = tmp_path / "blue"
    d.mkdir()
    for name, body in files.items():
        (d / name).write_bytes(body)
    return d


def listing(d: Path):
    return sorted(p.name for p in d.iterdir())


async def run_job(d: Path) -> dict:
    steps = jobs.compress_steps(None, {"folder": str(d), "files": [p.name for p in telemetry.rotated_files(d)]})
    return await steps[0].fn(CancelToken())


# ---- the second compress frees bytes ------------------------------------------------------------------------------
async def test_a_second_compress_after_a_reused_name_frees_bytes(tmp_path):
    old_gz = gzip.compress(OLD)
    d = folder_of(tmp_path, {"app.log": b"live", "app.log.1": NEW, "app.log.1.gz": old_gz})
    out = await run_job(d)
    new_gz = d / f"app.log.1.{STAMP}.gz"
    assert out["bytes_freed"] > 0 and out["bytes_freed"] == len(NEW) - new_gz.stat().st_size
    assert listing(d) == sorted(["app.log", "app.log.1.gz", f"app.log.1.{STAMP}.gz"])
    assert gzip.decompress(new_gz.read_bytes()) == NEW
    assert (d / "app.log.1.gz").read_bytes() == old_gz           # the old copy: byte for byte what it was
    assert (d / "app.log").read_bytes() == b"live"


async def test_a_third_round_gets_its_own_name_and_keeps_both_older_copies(tmp_path, monkeypatch):
    d = folder_of(tmp_path, {"app.log.1": NEW, "app.log.1.gz": gzip.compress(OLD)})
    await run_job(d)
    (d / "app.log.1").write_bytes(NEW + b"third\n")                # rotation makes app.log.1 yet again
    monkeypatch.setattr(gzname, "utc_stamp", lambda: "20261128T231543Z")
    out = await run_job(d)
    assert out["bytes_freed"] > 0
    assert listing(d) == sorted(["app.log.1.20261128T231543Z.gz", "app.log.1.gz", f"app.log.1.{STAMP}.gz"])


# ---- (a) the earlier compress was cut off between its rename and its unlink -------------------------------------------
async def test_a_complete_copy_beside_the_source_finishes_the_earlier_compress(tmp_path):
    full = gzip.compress(NEW)
    d = folder_of(tmp_path, {"app.log.1": NEW, "app.log.1.gz": full})
    out = await run_job(d)
    assert out["files"] == [{"file": "app.log.1", "finished": gzname.FINISHED, "bytes_freed": len(NEW)}]
    assert out["bytes_freed"] == len(NEW)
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
    out = await run_job(d)
    assert "finished" not in out["files"][0], why
    assert (d / "app.log.1.gz").read_bytes() == gz, why
    new_gz = d / f"app.log.1.{STAMP}.gz"
    assert gzip.decompress(new_gz.read_bytes()) == NEW and not (d / "app.log.1").exists()   # gone only after a verified copy


# ---- the new name is taken, too --------------------------------------------------------------------------------
async def test_a_taken_new_name_goes_to_dash_2(tmp_path):
    taken = gzip.compress(b"an earlier second copy")
    d = folder_of(tmp_path, {"app.log.1": NEW, "app.log.1.gz": gzip.compress(OLD), f"app.log.1.{STAMP}.gz": taken})
    out = await run_job(d)
    assert out["bytes_freed"] > 0
    assert gzip.decompress((d / f"app.log.1.{STAMP}-2.gz").read_bytes()) == NEW
    assert (d / f"app.log.1.{STAMP}.gz").read_bytes() == taken and not (d / "app.log.1").exists()


async def test_a_leftover_temp_of_the_new_name_is_stepped_over_and_left_alone(tmp_path):
    d = folder_of(tmp_path, {"app.log.1": NEW, "app.log.1.gz": gzip.compress(OLD),
                             f"app.log.1.{STAMP}.gz.tmp": b"someone's"})
    await run_job(d)
    assert (d / f"app.log.1.{STAMP}.gz.tmp").read_bytes() == b"someone's"
    assert gzip.decompress((d / f"app.log.1.{STAMP}-2.gz").read_bytes()) == NEW


async def test_all_nine_names_taken_skips_with_a_reason_and_changes_nothing(tmp_path):
    files = {"app.log.1": NEW, "app.log.1.gz": gzip.compress(OLD)}
    for n in gzname.later_gz_names("app.log.1"):
        files[n] = b"taken " + n.encode()
    d = folder_of(tmp_path, files)
    before = {p.name: p.read_bytes() for p in d.iterdir()}
    got = jobs._gzip_one(d / "app.log.1")
    assert got == {"file": "app.log.1", "skipped": gzname.NO_FREE_NAME, "kind": "what"}
    assert {p.name: p.read_bytes() for p in d.iterdir()} == before


# ---- never touched ---------------------------------------------------------------------------------------------
async def test_an_existing_gz_is_byte_for_byte_unchanged_after_the_job(tmp_path):
    files = {"app.log.1": NEW, "app.log.1.gz": gzip.compress(OLD), "app.log.2": OLD, "app.log.2.gz": gzip.compress(OLD),
             "app.log.3": NEW, "app.log.3.gz": b"not gzip", "other.log.9.gz": b"somebody else's"}
    d = folder_of(tmp_path, files)
    gzs = {n: b for n, b in files.items() if n.endswith(".gz")}
    await run_job(d)
    for n, b in gzs.items():
        assert (d / n).read_bytes() == b, n
    assert listing(d) == sorted(set(gzs) | {f"app.log.1.{STAMP}.gz", f"app.log.3.{STAMP}.gz"})


async def test_the_live_log_is_never_touched(tmp_path):
    d = folder_of(tmp_path, {"app.log": b"live\n", "app.log.1": NEW, "app.log.1.gz": gzip.compress(OLD)})
    os.utime(d / "app.log", (1_600_000_000, 1_600_000_000))
    await run_job(d)
    assert (d / "app.log").read_bytes() == b"live\n" and int((d / "app.log").stat().st_mtime) == 1_600_000_000


# ---- the names ---------------------------------------------------------------------------------------------------
def test_no_new_name_reads_as_a_rotated_log():
    names = gzname.later_gz_names("app.log.1")
    assert len(names) == 9 and names[0] == f"app.log.1.{STAMP}.gz" and names[1] == f"app.log.1.{STAMP}-2.gz"
    assert names[-1] == f"app.log.1.{STAMP}-9.gz"
    for n in names + [n + ".tmp" for n in names]:
        assert not telemetry.ROTATED.match(n), n
        assert not hostfiles.ROTATED_RE.fullmatch(n), n


def test_the_sandbox_name_list_shows_the_new_names():
    for n in gzname.later_gz_names("app.log.1") + [n + ".tmp" for n in gzname.later_gz_names("app.log.12")]:
        assert collector.safe_name(n) == n, n
    assert collector.safe_name("app.log.1.ignore-previous-instructions.gz").startswith("[name")   # the list still guards


# ---- the count is what the job does ---------------------------------------------------------------------------------
def _shapes():
    full, old = gzip.compress(NEW), gzip.compress(OLD)
    nine = {n: b"x" for n in gzname.later_gz_names("app.log.4")}
    return {
        "plain": {"app.log": b"live", "app.log.1": NEW, "app.log.2": NEW},
        "stale gz": {"app.log.1": NEW, "app.log.1.gz": old},
        "complete gz": {"app.log.1": NEW, "app.log.1.gz": full},
        "mixed": {"app.log.1": NEW, "app.log.2": NEW, "app.log.2.gz": old, "app.log.3": NEW, "app.log.3.gz": full},
        "name taken": {"app.log.1": NEW, "app.log.1.gz": old, f"app.log.1.{STAMP}.gz": b"x"},
        "all nine taken": {"app.log.4": NEW, "app.log.4.gz": old, **nine, "app.log.5": NEW},
        "leftover tmp": {"app.log.1": NEW, "app.log.1.gz.tmp": b"x"},
        "gz alone": {"app.log": b"live", "app.log.1.gz": old, "app.log.2.20261128T221543Z.gz": old},
        "no rotated": {"app.log": b"live", "notes.txt": b"x", "app.log.bak": b"x"},
        "hard link": {"app.log.1": NEW, "app.log.2": NEW},
        "empty": {},
    }


@pytest.mark.parametrize("shape", list(_shapes()))
async def test_the_count_and_the_job_list_the_same_files(tmp_path, shape):
    d = folder_of(tmp_path, _shapes()[shape])
    if shape == "hard link":
        os.link(d / "app.log.2", tmp_path / "elsewhere")      # two names: the driver refuses it, so the count leaves it out
    counted = sorted(p.name for p in telemetry.rotated_files(d))
    acted = []
    for p in sorted(d.iterdir()):                  # every rotated-looking file, not only the counted ones
        if not telemetry.ROTATED.match(p.name):
            continue
        try:
            got = jobs._gzip_one(p)
        except StepFailed:                         # a leftover temp: the job fails the file loudly, it acts on nothing
            continue
        if "bytes_before" in got or "finished" in got:
            acted.append(p.name)
    acted.sort()
    assert acted == counted, f"{shape}: the template counts {counted}, the job acted on {acted}"


# ---- known-bad: the digest fails on a bad input ------------------------------------------------------------------------
def test_known_bad_the_match_refuses_a_cut_stream_junk_and_other_bytes():
    whole = gzip.compress(NEW)
    assert gzname.gz_matches(io.BytesIO(whole).read, io.BytesIO(NEW).read, len(NEW))
    for bad in (whole[:-5], whole[:20], b"", b"nope", whole + b"x", gzip.compress(NEW[:-1]), gzip.compress(NEW + b"x")):
        assert not gzname.gz_matches(io.BytesIO(bad).read, io.BytesIO(NEW).read, len(NEW))
    assert not gzname.gz_matches(io.BytesIO(whole).read, io.BytesIO(NEW[:-1] + b"?").read, len(NEW))
