"""Fix run 1, L1: compress judges the folder it actually opened, not the path it was given.

A symlink swapped into a parent of the declared folder after the start's check must never send compress into `/data` or
`/tmp`. After `os.open` the folder's real place (`/proc/self/fd/<fd>`) is judged by the container's mount view.
"""
from __future__ import annotations

import os

import pytest

from clockbot.drivers import hostfiles
from clockbot.drivers.base import DriverRefused
from clockbot.readings import mounts

pytestmark = pytest.mark.skipif(not hostfiles.fd_ops() or not os.path.isdir("/proc/self/fd"),
                                reason="needs directory fds and /proc (a Linux host)")


class Sees(mounts.ContainerView):
    """A view that sees only the folders named in `ok`."""

    def __init__(self, ok):
        super().__init__([])
        self.ok = [os.path.realpath(p) for p in ok]

    def verdict(self, path, writable=False):
        good = any(os.path.realpath(path) == p for p in self.ok)
        return mounts.Verdict(good, "ok" if good else "not_mounted", "mounted" if good else "not a mounted folder")


@pytest.fixture(autouse=True)
def _no_view_left_behind():
    yield
    mounts.activate(None)


def test_a_folder_that_is_where_the_view_judged_it_builds_its_steps(tmp_path):
    d = tmp_path / "logs"
    d.mkdir()
    (d / "app.log.1").write_text("old", encoding="utf-8")
    mounts.activate(Sees([d]))
    assert [s.name for s in hostfiles.compress_steps(str(d))] == ["compress:app.log.1"]


def test_a_symlink_swapped_in_after_the_check_is_refused(tmp_path):
    good, other = tmp_path / "good", tmp_path / "other"
    good.mkdir()
    other.mkdir()
    (other / "app.log.1").write_text("not yours", encoding="utf-8")
    mounts.activate(Sees([good]))                       # the start's check judged `good`
    link = tmp_path / "declared"
    link.symlink_to(other)                              # ... then the declared path was pointed somewhere else
    with pytest.raises(DriverRefused) as e:
        hostfiles.compress_steps(str(link))
    assert "not a mounted folder" in str(e.value)


def test_without_a_view_the_host_install_is_unchanged(tmp_path):
    (tmp_path / "app.log.1").write_text("old", encoding="utf-8")
    assert mounts.active() is None
    assert len(hostfiles.compress_steps(str(tmp_path))) == 1
