"""`init --app`: a bind mount of the app that looks like a log folder gets a commented block (a disk reading and a
compress_logs action drafted auto, still commented out) and one "You decide these" line naming the compose mount the ops API needs. Init never
writes a mount into the owner's files, and a named volume (its host path is Docker's) gets nothing."""
from __future__ import annotations

from clockbot.profile import load
from tests.setup.test_init_docker import Fetch, mk, run_init, uncommented


def app(mounts):
    web = mk("demo-web-1", "web", exposed=[8000], published={8000: 8080})
    web["Mounts"] = mounts
    db = mk("demo-db-1", "db", image="postgres:16", exposed=[5432])
    return [web, db]


def bind(src, dest, rw=True):
    return {"Type": "bind", "Source": src, "Destination": dest, "Mode": "" if rw else "ro", "RW": rw}


def draft(tmp_path, mounts, args=()):
    code, text, said, *_ = run_init(tmp_path, app(mounts), Fetch({"http://127.0.0.1:8080/": 200}), args=args)
    assert code == 0, said
    return text, "\n".join(said)


def test_a_log_bind_mount_gets_a_commented_block_and_a_decide_line(tmp_path):
    text, said = draft(tmp_path, [bind("/srv/demo/logs", "/app/logs")])
    block = [ln for ln in text.splitlines() if "/srv/demo/logs" in ln]
    assert any("disk./srv/demo/logs.used_ratio" in ln for ln in block)
    assert any('verb: "compress_logs"' in ln and 'folder: "/srv/demo/logs"' in ln and 'mode: "auto"' in ln
               for ln in block)
    assert all(ln.lstrip().startswith("#") for ln in block)             # commented: nothing is switched on
    decide = [ln for ln in said.splitlines() if "/srv/demo/logs" in ln and "volumes" in ln]
    assert len(decide) == 1
    assert "source: /srv/demo/logs, target: /srv/demo/logs" in decide[0] and "deploy/docker/compose.yml" in decide[0]
    assert "read_only: true" in decide[0] and "writable" in decide[0]


def test_the_draft_still_loads_and_the_block_writes_nothing_live(tmp_path):
    text, _ = draft(tmp_path, [bind("/srv/demo/logs", "/app/logs")])
    p = load(tmp_path / "clockbot.yaml")
    assert set(p.actions) == {"restart_web", "start_web", "start_db"}
    assert not any("/srv/demo/logs" in ln for ln in uncommented(text))


def test_a_target_that_says_log_counts_too_and_a_plain_data_mount_does_not(tmp_path):
    text, said = draft(tmp_path, [bind("/srv/demo/data", "/var/log/demo"), bind("/srv/demo/uploads", "/app/uploads")])
    assert "disk./srv/demo/data.used_ratio" in text
    assert "/srv/demo/uploads" not in text and "/srv/demo/uploads" not in said


def test_a_named_volume_gets_nothing(tmp_path):
    vol = {"Type": "volume", "Name": "demo_logs", "Source": "/var/lib/docker/volumes/demo_logs/_data",
           "Destination": "/app/logs", "Driver": "local", "Mode": "z", "RW": True}
    text, said = draft(tmp_path, [vol])
    assert "used_ratio" not in text.split("actions:")[1] and "compress_logs" not in text
    assert "volumes/demo_logs" not in text and "volumes/demo_logs" not in said
    assert "log folder" not in said


def test_a_path_init_cannot_write_safely_is_not_drafted_and_not_echoed(tmp_path):
    odd = "/srv/demo/lo gs\n# x: [y]"
    text, said = draft(tmp_path, [bind(odd, "/app/logs"), bind("/srv/ok/logs", "/app/other")])
    assert "lo gs" not in text and "lo gs" not in said
    assert "disk./srv/ok/logs.used_ratio" in text                      # the safe one is still drafted


def test_the_same_folder_on_two_mounts_is_one_block(tmp_path):
    text, _ = draft(tmp_path, [bind("/srv/demo/logs", "/app/logs"), bind("/srv/demo/logs", "/var/log/demo")])
    assert text.count("disk./srv/demo/logs.used_ratio") == 1


def test_the_host_install_needs_no_mount_line(tmp_path):
    code, text, said, *_ = run_init(tmp_path, app([bind("/srv/demo/logs", "/app/logs")]),
                                    Fetch({"http://127.0.0.1:8080/": 200}), args=["--install", "host"])
    out = "\n".join(said)
    assert code == 0 and "disk./srv/demo/logs.used_ratio" in text
    assert "create_host_path" not in out


def test_the_commented_lines_are_valid_when_the_owner_deletes_the_first_character(tmp_path):
    """The owner switches the block on by deleting the first character, the #, of its two lines: it must then load (the compress line in auto, the verb's own ceiling)."""
    text, _ = draft(tmp_path, [bind("/srv/demo/logs", "/app/logs")])
    lines = text.splitlines()
    at = [i for i, ln in enumerate(lines) if ln.startswith("#") and "/srv/demo/logs" in ln]
    assert len(at) == 2 and all(lines[i].startswith("#  ") for i in at)            # the disk line and the compress line
    for i in at:
        lines[i] = lines[i][1:]
    (tmp_path / "on.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    p = load(tmp_path / "on.yaml")
    a = p.actions["compress_web"]
    assert a.verb == "compress_logs" and a.folder == "/srv/demo/logs" and p.mode_table()["compress_web"] == "auto"
    assert any(c.reading == "disk./srv/demo/logs.used_ratio" for c in p.impact)


# ---- fix run 1 ----------------------------------------------------------------------------------------------------
def test_two_folders_of_one_service_never_share_an_action_id(tmp_path):
    # `compress_logs_2` is both the first folder's own id (service logs_2) and the fallback of the second
    code, text, said, *_ = run_init(
        tmp_path, [_logs2(["/srv/a/logs", "/srv/b/logs"])], Fetch({"http://127.0.0.1:8080/": 200}))
    assert code == 0, said
    ids = [ln[1:].split(":")[0].strip().strip('"') for ln in text.splitlines() if ln.startswith('#  "compress_')]
    assert len(ids) == 2 and len(set(ids)) == 2, ids


def _logs2(paths):
    c = mk("demo-logs_2-1", "logs_2", exposed=[8000], published={8000: 8080})
    c["Mounts"] = [bind(p, "/app/logs") for p in paths]
    return c


def test_the_host_install_comment_does_not_say_the_folder_must_be_mounted(tmp_path):
    code, text, said, *_ = run_init(tmp_path, app([bind("/srv/demo/logs", "/app/logs")]),
                                    Fetch({"http://127.0.0.1:8080/": 200}), args=["--install", "host"])
    line = next(ln for ln in text.splitlines() if ln.startswith('#  - {reading: "disk.'))
    assert code == 0 and "mounted into the ops API" not in line and "on the host" in line
    code, text, said, *_ = run_init(tmp_path, app([bind("/srv/demo/logs", "/app/logs")]),
                                    Fetch({"http://127.0.0.1:8080/": 200}), args=["--force"])
    assert "mounted into the ops API" in next(ln for ln in text.splitlines() if ln.startswith('#  - {reading: "disk.'))


def test_host_log_folder_wording_names_the_dropin_for_compress_and_nothing_for_disk_use(tmp_path):
    from tests.setup import test_init_host_fix1 as HF
    # 1) Docker --install host
    code, text, said, *_ = run_init(tmp_path, app([bind("/srv/demo/logs", "/app/logs")]),
                                    Fetch({"http://127.0.0.1:8080/": 200}), args=["--install", "host"])
    assert code == 0
    out = "\n".join(said)
    assert "no mount is needed" not in text and "no mount is needed" not in out
    disk_ln = next(ln for ln in text.splitlines() if ln.startswith('#  - {reading: "disk.'))
    assert "reading disk use on the host needs nothing" in disk_ln
    comp_ln = next(ln for ln in text.splitlines() if "compress_logs" in ln)
    for chunk in ("sudo systemctl edit clockbot-opsapi", "[Service]", "ReadWritePaths=/srv/demo/logs",
                  "sudo systemctl restart clockbot-opsapi"):
        assert chunk in comp_ln and chunk in out
    assert "reading disk use on the host needs nothing" in out

    # 2) systemd host draft (restartable + db-only non-restartable)
    for scenario, path in (("live-shaped", "/var/log/blog-web"), ("db-only-no-impact-no-actions", "/var/log/mariadb")):
        kw, answers, euid = HF.SCENARIOS[scenario]
        h = HF.FakeHost(**kw)
        d = HF.H.discover_host(h, HF.TD.Fetch(h.answers if answers is None else answers), h.read_file, euid=euid)
        htext = HF.H.render(d)
        hsaid = "\n".join(HF.H.summary(d, "clockbot.yaml", "Wrote clockbot.yaml."))
        assert "no mount is needed" not in htext and "no mount is needed" not in hsaid
        assert "reading disk use on the host needs nothing" in htext and "reading disk use on the host needs nothing" in hsaid
        assert f"ReadWritePaths={path}" in hsaid
        assert "sudo systemctl edit clockbot-opsapi" in htext and "sudo systemctl restart clockbot-opsapi" in htext


def test_log_folder_disk_lines_carry_for_s_only_with_two_or_more_services(tmp_path):
    from clockbot.setup.check import impact_warnings
    from tests.setup import test_init_host_fix1 as HF
    # 1) Docker 2 services -> for_s: 120 and no check warnings when switched on
    text, _ = draft(tmp_path, [bind("/srv/demo/logs", "/app/logs")])
    disk_ln = next(ln for ln in text.splitlines() if "disk./srv/demo/logs.used_ratio" in ln)
    assert "for_s: 120" in disk_ln
    # 2) Docker 1 service -> no for_s
    one = [mk("demo-web-1", "web", exposed=[8000], published={8000: 8080})]
    one[0]["Mounts"] = [bind("/srv/demo/logs", "/app/logs")]
    code, text1, _said1, *_ = run_init(tmp_path, one, Fetch({"http://127.0.0.1:8080/": 200}), out_name="one.yaml")
    assert code == 0
    disk_ln1 = next(ln for ln in text1.splitlines() if "disk./srv/demo/logs.used_ratio" in ln)
    assert "for_s" not in disk_ln1
    # 3) systemd 1 service (db-only) -> no for_s
    db_text = HF.build("db-only-no-impact-no-actions")
    db_disk = next(ln for ln in db_text.splitlines() if "disk./var/log/mariadb.used_ratio" in ln)
    assert "for_s" not in db_disk
    # 4) systemd 2+ services (live-shaped) -> for_s: 120 and no check warnings when all-on
    live_text = HF.build("live-shaped")
    live_disk = next(ln for ln in live_text.splitlines() if "disk./var/log/blog-web.used_ratio" in ln)
    assert "for_s: 120" in live_disk
    on = HF.turn_on(live_text, HF.marker_lines(live_text))
    p = HF.write_load(tmp_path, "live_on", on)
    assert impact_warnings(p) == []
