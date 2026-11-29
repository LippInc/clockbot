"""The Docker install's start refuses a disk or a compress_logs folder the ops API container cannot truly see.

In a container (CLOCKBOT_HOST_DRIVERS unset) a declared disk path or compress folder must lie inside a bind or volume
mount the owner added to the ops API container; a compress folder must also be on a writable mount the ops API's user
can write. Otherwise the start stops, exit 2, one reason per path naming the path and the compose line to add. A path
that was not checked at start never becomes a number later. The host install is unchanged.
"""
from __future__ import annotations

import posixpath

import httpx
import pytest

from clockbot.opsapi import launch
from clockbot.profile import ProfileError
from clockbot.readings import mounts
from clockbot.readings.host import disk_reading
from tests.install.test_launcher import HEAD, write
from tests.readings.test_mounts import SAMPLE

DISK_FILE = HEAD + """\
services:
  web: {platform: {kind: docker, project: notes, service: web}, health: "http://web:8000/healthz", stateless: true}
actions:
  restart_web: {verb: restart, targets: [web], mode: watch, budget: 2/h}
impact:
  - {reading: 'disk./var/log.used_ratio', op: '<', value: 0.9}
"""
MOUNTED_DISK = DISK_FILE.replace("/var/log.used_ratio", "/srv/app/logs.used_ratio")
COMPRESS = HEAD + """\
services:
  web: {platform: {kind: docker, project: notes, service: web}, health: "http://web:8000/healthz", stateless: true}
actions:
  restart_web: {verb: restart, targets: [web], mode: watch, budget: 2/h}
  squeeze: {verb: compress_logs, targets: [web], folder: FOLDER, ratio: 0.8, mode: watch, budget: 2/h}
"""


def compress(folder):
    return COMPRESS.replace("FOLDER", folder)


def view(access=lambda p, w: True, exists=None):
    return mounts.ContainerView(mounts.parse_mountinfo(SAMPLE), own=("/data", "/etc/clockbot/clockbot.yaml"),
                                realpath=posixpath.normpath, access=access, exists=exists)


@pytest.fixture(autouse=True)
def _no_view_left_behind():
    yield
    mounts.activate(None)


def env_for(path, **extra):
    return {"CLOCKBOT_PROFILE": path, "DOCKER_URL": "http://sockproxy:2375", **extra}


def start(tmp_path, text, v=None, **extra):
    seen = {}
    path = write(tmp_path, text)
    launch.build(env_for(path, **extra), http=httpx.AsyncClient(), create=lambda **kw: seen.update(kw) or "app",
                 view=v if v is not None else view())
    return seen


def refused(tmp_path, text, v=None, **extra):
    with pytest.raises(ProfileError) as exc:
        start(tmp_path, text, v, **extra)
    return [str(r) for r in exc.value.reasons]


def test_a_disk_reading_with_no_mount_stops_the_start_naming_the_path_and_the_compose_lines(tmp_path):
    reasons = refused(tmp_path, DISK_FILE)
    assert len(reasons) == 1
    r = reasons[0]
    assert "/var/log" in r and "source: /var/log, target: /var/log, read_only: true" in r
    assert "opsapi" in r and "Disks and log folders" in r


def test_the_same_disk_with_its_mount_starts(tmp_path):
    seen = start(tmp_path, MOUNTED_DISK)
    assert set(seen) == {"drivers", "readings"}


def test_a_main_that_is_refused_exits_2_with_the_reason_on_stderr(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(launch.mounts, "load_view", lambda *a, **k: view())
    monkeypatch.setenv("CLOCKBOT_PROFILE", write(tmp_path, DISK_FILE))
    monkeypatch.setenv("AGENT_KEY", "a" * 12)
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("CLOCKBOT_PROFILE_SHADOW", raising=False)
    code = launch.main({"CLOCKBOT_PROFILE": write(tmp_path, DISK_FILE), "DOCKER_URL": "http://sockproxy:2375"})
    err = capsys.readouterr().err
    assert code == 2 and "/var/log" in err and "read_only: true" in err


@pytest.mark.parametrize("path", ["/tmp", "/data", "/data/runs", "/etc/clockbot/clockbot.yaml", "/", "/var"])
def test_clockbots_own_mounts_and_the_images_own_disk_are_refused(tmp_path, path):
    text = DISK_FILE.replace("/var/log.used_ratio", f"{path}.used_ratio".replace("//", "/"))
    assert len(refused(tmp_path, text)) == 1


def test_a_compress_folder_with_no_mount_names_the_path_and_a_writable_line(tmp_path):
    r = refused(tmp_path, compress("/opt/applogs"))[0]
    assert "/opt/applogs" in r and "source: /opt/applogs, target: /opt/applogs" in r
    assert "read_only" not in r.split("source:")[1].split("}")[0]


def test_a_compress_folder_on_a_read_only_mount_stops_the_start_naming_writable(tmp_path):
    r = refused(tmp_path, compress("/srv/app/logs"))              # mounted, but read-only
    assert len(r) == 1 and "/srv/app/logs" in r[0] and "writable" in r[0]
    assert "read_only: true" not in r[0].split("source:")[-1]      # the line it asks for is the writable one


def test_a_compress_folder_on_a_writable_mount_starts(tmp_path):
    assert set(start(tmp_path, compress("/srv/app/uploads"))) == {"drivers", "readings"}


def test_a_compress_folder_the_ops_api_user_cannot_write_stops_the_start(tmp_path):
    r = refused(tmp_path, compress("/srv/app/uploads"), view(access=lambda p, w: w is False))
    assert len(r) == 1 and "writable" in r[0] and "uid" in r[0]


def test_one_reason_per_path_a_folder_that_is_also_a_disk_reading_is_asked_writable(tmp_path):
    text = compress("/srv/app/logs") + "impact:\n  - {reading: 'disk./srv/app/logs.used_ratio', op: '<', value: 0.9}\n"
    r = refused(tmp_path, text)
    assert len(r) == 1 and "writable" in r[0]


def test_every_bad_path_is_named_in_one_start(tmp_path):
    text = compress("/opt/applogs") + "impact:\n  - {reading: 'disk./var/log.used_ratio', op: '<', value: 0.9}\n"
    r = refused(tmp_path, text)
    assert len(r) == 2 and any("/opt/applogs" in x for x in r) and any("target: /var/log," in x for x in r)


def test_no_declared_disk_still_loads_and_activates_the_view(tmp_path, monkeypatch):
    # M1: a disk line added later (and applied with /v1/reload) must meet a view, never the container's own overlay
    seen = []
    monkeypatch.setattr(launch.mounts, "load_view", lambda *a, **k: seen.append(1) or view())
    path = write(tmp_path, DISK_FILE.split("impact:")[0])
    launch.build(env_for(path), http=httpx.AsyncClient(), create=lambda **kw: "app")
    assert seen == [1] and mounts.active() is not None
    assert "mounted" in mounts.refusal("/var/log") and mounts.refusal("/srv/app/logs") is None


def test_no_declared_disk_and_an_unreadable_mount_table_starts_with_a_view_that_sees_nothing(tmp_path, monkeypatch):
    def gone(*a, **k):
        raise OSError("no /proc")
    monkeypatch.setattr(launch.mounts, "load_view", gone)
    path = write(tmp_path, DISK_FILE.split("impact:")[0])
    launch.build(env_for(path), http=httpx.AsyncClient(), create=lambda **kw: "app")
    assert mounts.active() is not None and mounts.refusal("/srv/app/logs") is not None
    assert "no /proc" in mounts.unreadable()


def test_a_missing_folder_is_told_as_missing_not_as_permissions(tmp_path):
    r = refused(tmp_path, MOUNTED_DISK, view(exists=lambda p: False))
    assert len(r) == 1 and "does not exist" in r[0] and "permission" not in r[0] and "Add under" not in r[0]


def test_a_memory_filesystem_is_not_told_to_add_a_line_that_is_there(tmp_path):
    text = DISK_FILE.replace("/var/log.used_ratio", "/mnt/membind.used_ratio")
    r = refused(tmp_path, text)
    assert len(r) == 1 and "tmpfs" in r[0] and "Add under" not in r[0] and "source: /mnt/membind" not in r[0]


def test_an_unreadable_mount_table_refuses_the_disks_it_cannot_check(tmp_path, monkeypatch):
    def gone(*a, **k):
        raise OSError("no /proc")
    monkeypatch.setattr(launch.mounts, "load_view", gone)
    path = write(tmp_path, MOUNTED_DISK)
    with pytest.raises(ProfileError) as exc:
        launch.build(env_for(path), http=httpx.AsyncClient(), create=lambda **kw: "app")
    assert "mountinfo" in str(exc.value) and "CLOCKBOT_HOST_DRIVERS" in str(exc.value)


def test_the_host_install_uses_no_mount_view_and_checks_real_host_paths(tmp_path):
    d = tmp_path / "hostlogs"
    d.mkdir()
    seen = {}
    path = write(tmp_path, DISK_FILE.replace("/var/log", d.as_posix()))
    env = env_for(path, CLOCKBOT_HOST_DRIVERS="1")
    launch.build(env, http=httpx.AsyncClient(), create=lambda **kw: seen.update(kw) or "app", view=view())
    assert set(seen) == {"drivers", "readings"} and mounts.active() is None


def test_the_started_container_view_is_the_one_readings_ask(tmp_path):
    start(tmp_path, MOUNTED_DISK)
    assert mounts.active() is not None
    assert "mounted" in mounts.refusal("/var/log")
    assert mounts.refusal("/srv/app/logs") is None


def test_a_disk_reading_of_a_path_that_was_not_checked_is_not_a_number(monkeypatch):
    # defence in depth: whatever got past the start, an invisible path never reads as a number
    import collections
    import clockbot.readings.host as host
    usage = collections.namedtuple("usage", "total used free")
    monkeypatch.setattr(host.shutil, "disk_usage", lambda p: usage(100, 40, 60))    # what the overlay would say
    mounts.activate(view())
    v = disk_reading("/var/log", 1.0)
    assert v.state == "not_checked" and v.value is None and "mounted" in v.why
    assert disk_reading("/srv/app/logs", 1.0).value == pytest.approx(0.4)           # a mounted folder reads
    mounts.activate(None)
    assert disk_reading("/var/log", 1.0).value == pytest.approx(0.4)                # no view (the host): as before


def test_a_mounted_folder_the_ops_api_user_cannot_enter_stops_the_start(tmp_path):
    r = refused(tmp_path, MOUNTED_DISK, view(access=lambda p, w: False))
    assert len(r) == 1 and "/srv/app/logs" in r[0] and "cannot enter" in r[0] and "Disks and log folders" in r[0]


# ---- L1 (host install): compress_logs and disk paths are checked on the host too -------------------------------
def _deny_access(monkeypatch, folder, mode_mask):
    import os
    from clockbot.opsapi import folders
    if os.name == "posix" and os.geteuid() != 0:
        os.chmod(folder, 0o555 if (mode_mask & os.W_OK) else 0o000)
        return
    # On Windows (or uid 0 on POSIX), chmod on a directory does not block os.access; monkeypatch os.access in folders.
    target = os.path.normcase(os.path.abspath(str(folder)))
    real = os.access

    def fake(p, mode, *a, **kw):
        if os.path.normcase(os.path.abspath(str(p))) == target and (mode & mode_mask):
            return False
        return real(p, mode, *a, **kw)

    monkeypatch.setattr(getattr(folders, "os", os), "access", fake)


def test_host_compress_folder_unwritable_stops_start_naming_dropin(tmp_path, monkeypatch):
    import os
    d = tmp_path / "logs"
    d.mkdir()
    _deny_access(monkeypatch, d, os.W_OK)
    try:
        r = refused(tmp_path, compress(d.as_posix()), CLOCKBOT_HOST_DRIVERS="1")
    finally:
        if os.name == "posix":
            os.chmod(d, 0o755)
    assert len(r) == 1
    msg = r[0]
    assert d.as_posix() in msg
    assert "sudo systemctl edit clockbot-opsapi" in msg
    assert "[Service]" in msg
    assert f"ReadWritePaths={d.as_posix()}" in msg
    assert "sudo systemctl restart clockbot-opsapi" in msg


def test_host_writable_compress_folder_starts(tmp_path):
    d = tmp_path / "logs"
    d.mkdir()
    seen = start(tmp_path, compress(d.as_posix()), CLOCKBOT_HOST_DRIVERS="1")
    assert set(seen) == {"drivers", "readings"} and mounts.active() is None


def test_host_missing_compress_folder_is_refused(tmp_path):
    missing = tmp_path / "no-such-logs"
    r = refused(tmp_path, compress(missing.as_posix()), CLOCKBOT_HOST_DRIVERS="1")
    assert len(r) == 1 and missing.as_posix() in r[0] and "does not exist" in r[0]


def _deny_stat(monkeypatch, folder):
    import os
    target = os.path.normcase(os.path.abspath(str(folder)))
    real = os.stat

    def fake(p, *a, **kw):
        if os.path.normcase(os.path.abspath(str(p))) == target:
            raise PermissionError(13, "Permission denied", str(p))
        return real(p, *a, **kw)

    monkeypatch.setattr(os, "stat", fake)


def test_host_missing_disk_path_is_refused(tmp_path):
    missing = tmp_path / "missing-disk"
    r = refused(tmp_path, DISK_FILE.replace("/var/log", missing.as_posix()), CLOCKBOT_HOST_DRIVERS="1")
    assert len(r) == 1 and missing.as_posix() in r[0] and "does not exist" in r[0]


def test_host_disk_path_the_ops_user_cannot_list_still_starts(tmp_path, monkeypatch):
    # A database's own data folder (0700 mysql, 0750 postgres) is not readable by clockbot-ops, but disk use is
    # statvfs, which needs only the path reachable: refusing it would stop a working install.
    import os
    unreadable = tmp_path / "db-data"
    unreadable.mkdir()
    _deny_access(monkeypatch, unreadable, os.R_OK)
    try:
        seen = start(tmp_path, DISK_FILE.replace("/var/log", unreadable.as_posix()), CLOCKBOT_HOST_DRIVERS="1")
    finally:
        if os.name == "posix":
            os.chmod(unreadable, 0o755)
    assert set(seen) == {"drivers", "readings"} and mounts.active() is None


def test_host_disk_path_the_ops_user_cannot_reach_is_refused(tmp_path, monkeypatch):
    blocked = tmp_path / "behind-a-closed-parent"
    blocked.mkdir()
    _deny_stat(monkeypatch, blocked)
    r = refused(tmp_path, DISK_FILE.replace("/var/log", blocked.as_posix()), CLOCKBOT_HOST_DRIVERS="1")
    assert len(r) == 1 and blocked.as_posix() in r[0] and "cannot be reached" in r[0]


def test_host_profile_with_no_folder_is_unchanged(tmp_path):
    seen = start(tmp_path, DISK_FILE.split("impact:")[0], CLOCKBOT_HOST_DRIVERS="1")
    assert set(seen) == {"drivers", "readings"} and mounts.active() is None


def test_host_compress_path_that_is_a_file_is_refused_and_dual_declaration_gives_one_reason(tmp_path, monkeypatch):
    import os
    f = tmp_path / "not-a-dir"
    f.write_text("x", encoding="utf-8")
    r = refused(tmp_path, compress(f.as_posix()), CLOCKBOT_HOST_DRIVERS="1")
    assert len(r) == 1 and "not a folder" in r[0]

    d = tmp_path / "both"
    d.mkdir()
    _deny_access(monkeypatch, d, os.W_OK)
    try:
        both = compress(d.as_posix()) + f"impact:\n  - {{reading: 'disk.{d.as_posix()}.used_ratio', op: '<', value: 0.9}}\n"
        r2 = refused(tmp_path, both, CLOCKBOT_HOST_DRIVERS="1")
    finally:
        if os.name == "posix":
            os.chmod(d, 0o755)
    assert len(r2) == 1 and f"ReadWritePaths={d.as_posix()}" in r2[0]
