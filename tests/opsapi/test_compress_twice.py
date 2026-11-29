"""compress_logs works the second time: the names and the match of clockbot/opsapi/gzname.py.

An app that rotates by renaming makes `app.log.1` again while the `.gz` of the first compress is still there. The rule
is in clockbot/opsapi/gzname.py; the job tests are the product driver's, tests/drivers/test_hostfiles_twice.py (this
file's copies ran the built-in table's compress job, which the legacy cut deleted)."""
from __future__ import annotations

import gzip
import io
import os
import zlib
from pathlib import Path

import pytest

from clockbot.agent import collector
from clockbot.drivers import hostfiles
from clockbot.opsapi import gzname, telemetry

pytestmark = pytest.mark.skipif(not hostfiles.fd_ops(), reason="needs a Linux host (the driver uses directory file descriptors)")

STAMP = "20261128T221543Z"
NEW = b"the second round of the log\n" * 400
OLD = b"the first round of the log\n" * 300


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    monkeypatch.setattr(gzname, "utc_stamp", lambda: STAMP)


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


# ---- known-bad: the digest fails on a bad input ------------------------------------------------------------------------
def test_known_bad_the_match_refuses_a_cut_stream_junk_and_other_bytes():
    whole = gzip.compress(NEW)
    assert gzname.gz_matches(io.BytesIO(whole).read, io.BytesIO(NEW).read, len(NEW))
    for bad in (whole[:-5], whole[:20], b"", b"nope", whole + b"x", gzip.compress(NEW[:-1]), gzip.compress(NEW + b"x")):
        assert not gzname.gz_matches(io.BytesIO(bad).read, io.BytesIO(NEW).read, len(NEW))
    assert not gzname.gz_matches(io.BytesIO(whole).read, io.BytesIO(NEW[:-1] + b"?").read, len(NEW))
