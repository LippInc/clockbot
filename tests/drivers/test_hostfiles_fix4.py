"""compress-land fix run 4, LOW-2: a file the driver refuses or skips for what it is (a symlink, not a regular file, other names,
under the size floor, no free name for a second copy) carries `"kind": "what"`, so the job's stop text counts only the files
Clockbot really tried. A file that was gone, compressed, or changed under us carries no such mark. The count itself is in
tests/opsapi/test_compress_fix2_rule.py and test_compress_fix2_linux.py. Linux only (directory file descriptors)."""
from __future__ import annotations

import os

import pytest

from clockbot.drivers import hostfiles as hf
from clockbot.opsapi import gzname
from tests.drivers.test_hostfiles_twice_fix4 import A, folder_of, one

pytestmark = pytest.mark.skipif(not hf.fd_ops(), reason="needs a Linux host (directory file descriptors)")


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    monkeypatch.setattr(gzname, "utc_stamp", lambda: "20261128T221543Z")


def test_what_the_file_is_is_marked_on_every_refusal_and_skip_for_it(tmp_path):
    d = folder_of(tmp_path, {"app.log.4": b"tiny\n"})
    (tmp_path / "elsewhere").write_bytes(A)
    os.symlink(tmp_path / "elsewhere", d / "app.log.1")
    os.link(tmp_path / "elsewhere", d / "app.log.2")
    (d / "app.log.3").mkdir()
    want = {"app.log.1": "refused", "app.log.2": "refused", "app.log.3": "refused", "app.log.4": "skipped"}
    for name, key in want.items():
        got = one(d, name)
        assert key in got and got["kind"] == "what", (name, got)


def test_no_free_name_for_a_second_copy_is_marked_what(tmp_path):
    d = folder_of(tmp_path, {"app.log.1": A, "app.log.1.gz": b"not a copy of the log"})
    for n in gzname.later_gz_names("app.log.1"):
        (d / n).write_bytes(b"taken")
    got = one(d)
    assert got == {"file": "app.log.1", "skipped": gzname.NO_FREE_NAME, "kind": "what"}, got


def test_the_checks_after_the_open_mark_what_the_file_is():
    assert hf._refused("app.log.1", "is a symlink")["kind"] == "what"      # the ELOOP, not-regular and second-link re-checks


def test_a_gone_file_and_a_compressed_file_carry_no_mark(tmp_path):
    d = folder_of(tmp_path, {"app.log.2": A})
    gone, done = one(d, "app.log.1"), one(d, "app.log.2")
    assert gone == {"file": "app.log.1", "skipped": "the file is gone"}, gone
    assert "bytes_after" in done and "kind" not in done, done
