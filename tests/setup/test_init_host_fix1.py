"""init-host fix run 1: every commented line of the host draft loads when the owner does what its comment says, the
package verdict does not depend on the host's language, and the summary counts and names are right.

The uncomment checks cannot go stale: they build the host drafts, find every line the owner turns on by its marker (a `#`
directly before the first character of the line), delete that `#` (the words of the instruction), and load the result with
the real loader. A new commented line that does not load fails here without anyone editing this file.
"""
from __future__ import annotations

import os
import re
import subprocess

import pytest

from clockbot.profile import load
from clockbot.setup import init_docker as I
from clockbot.setup import init_host as H
from tests.setup import test_init_docker as TD
from tests.setup import test_init_host_discover as T
from tests.setup.test_init_host_discover import FakeHost, tool_unit

MARK = re.compile(r"^(\s*)#(?=\S)")                    # the `#` the instruction says to delete: directly before the key


def unit(name, port=None, pid=9000, fragment=None, owner=None, logs="", exe="/usr/bin/node", listen=None,
         restart="on-failure"):
    return {"name": name, "fragment": fragment or f"/etc/systemd/system/{name}", "owner": owner, "pid": pid, "exec": exe,
            "restart": restart, "memory": "infinity", "logs": logs,
            "listen": listen if listen is not None else ([f"0.0.0.0:{port}"] if port else [])}


# a host shaped like a real Ubuntu server: usrmerge package spelling, a database on two ports, a web front, an app, the tools
LIVE = dict(units=[], extra=[
    unit("blog-web.service", 2368, 9101, logs="blog-web"),
    unit("blog-cron.service", 2369, 9102),
    unit("mysql.service", None, 9103, fragment="/usr/lib/systemd/system/mysql.service",
         owner="/lib/systemd/system/mysql.service", exe="/usr/sbin/mysqld", listen=["127.0.0.1:3306", "127.0.0.1:33060"],
         logs="mysql"),
    unit("nginx.service", 80, 9104, fragment="/usr/lib/systemd/system/nginx.service",
         owner="/lib/systemd/system/nginx.service", exe="/usr/sbin/nginx", listen=["0.0.0.0:80", "[::]:80"]),
    tool_unit("alertmanager.service", 9093, 9301), tool_unit("grafana-server.service", 3001, 9302),
    tool_unit("uptime-kuma.service", 3002, 9303)])
LIVE_ANSWERS = {"http://127.0.0.1:2368/": 200, "http://127.0.0.1:2369/": 200, "http://127.0.0.1:80/": 200}

# a host whose only unit is a packaged database with a log folder: no restart action, no health URL, so the draft has neither
# an `impact:` key nor an `actions:` key where the log lines go
DB_ONLY = dict(units=[], extra=[unit("mariadb.service", None, 9201, fragment="/usr/lib/systemd/system/mariadb.service",
                                     owner="/lib/systemd/system/mariadb.service", exe="/usr/sbin/mariadbd",
                                     listen=["127.0.0.1:3306"], logs="mariadb")])

SCENARIOS = {
    "fixture-full": (dict(extra=[tool_unit("alertmanager.service", 9093, 9301), tool_unit("grafana-server.service", 3001, 9302),
                                 tool_unit("uptime-kuma.service", 3002, 9303)]), None, 0),
    "fixture-no-health": (dict(), {}, 0),                                   # every health line missing: no `impact:` key
    "fixture-not-root": (dict(root=False), None, 1000),
    "fixture-one-unit": (dict(units=["notes-web.service", "ssh.service"]), None, 0),
    "live-shaped": (LIVE, LIVE_ANSWERS, 0),
    "live-shaped-no-health": (LIVE, {}, 0),
    "db-only-no-impact-no-actions": (DB_ONLY, {}, 0),
}


def build(name):
    kw, answers, euid = SCENARIOS[name]
    h = FakeHost(**kw)
    d = H.discover_host(h, TD.Fetch(h.answers if answers is None else answers), h.read_file, euid=euid)
    return H.render(d)


def write_load(tmp_path, tag, text):
    p = tmp_path / f"{tag}.yaml"
    p.write_text(text, encoding="utf-8", newline="\n")
    return load(p)                                    # raises ProfileError with every problem


def marker_lines(text):
    return [i for i, ln in enumerate(text.split("\n")) if MARK.match(ln)]


def blocks(idx):
    """Consecutive marker lines form one block: a commented header with the lines that belong under it."""
    out: list = []
    for i in idx:
        if out and out[-1][-1] == i - 1:
            out[-1].append(i)
        else:
            out.append([i])
    return out


def turn_on(text, lines_idx):
    lines = text.split("\n")
    for i in lines_idx:
        lines[i] = MARK.sub(r"\1", lines[i], count=1)             # delete the `#`, nothing else
    return "\n".join(lines)


def explained(text, block):
    """The instruction for a block says `delete the #`, on its first line or in the comment lines just above it."""
    lines = text.split("\n")
    i = block[0]
    near = lines[i]
    j = i - 1
    while j >= 0 and lines[j].lstrip().startswith("#") and not MARK.match(lines[j]):
        near = lines[j] + "\n" + near
        j -= 1
    return "delete the #" in near


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_every_commented_line_loads_when_the_owner_deletes_its_hash(tmp_path, name):
    text = build(name)
    lines = text.splitlines()
    write_load(tmp_path, "as-written", text)                      # the draft itself loads
    idx = marker_lines(text)
    assert idx, "the scenario writes no line to turn on: it proves nothing"
    for b in blocks(idx):
        assert explained(text, b), f"line {b[0] + 1} has a `#` to delete but no `delete the #` instruction: {lines[b[0]]}"
        if not lines[b[0]].startswith(("#impact:", "#actions:")):    # a line that is not under a commented header
            for i in b:                                              # the obvious edit: this one line, hash gone
                write_load(tmp_path, f"{name}-line{i}", turn_on(text, [i]))
        write_load(tmp_path, f"{name}-block{b[0]}", turn_on(text, b))      # the whole block, as its instruction says
    write_load(tmp_path, f"{name}-all", turn_on(text, idx))        # every line at once


def test_the_scenarios_between_them_write_every_kind_of_line_the_owner_turns_on():
    bodies = []
    for name in SCENARIOS:
        text = build(name)
        t = text.splitlines()
        bodies += [MARK.sub("", t[i], count=1).strip() for i in marker_lines(text)]
    for start in ("stateless: true", "health: \"tcp://", "- {id:", "- {reading: \"disk.", "\"compress_", "impact:", "actions:"):
        assert any(b.startswith(start) for b in bodies), start


def test_a_log_folder_goes_under_a_commented_header_when_the_draft_has_no_impact_or_actions_key(tmp_path):
    text = build("db-only-no-impact-no-actions")
    lines = text.split("\n")
    assert "impact:" not in [ln.split("#")[0].strip() for ln in lines if ln.startswith("impact")]
    assert [ln for ln in lines if ln.startswith("#impact:")] and [ln for ln in lines if ln.startswith("#actions:")]
    assert not [ln for ln in lines if ln.startswith("actions:")]
    on = write_load(tmp_path, "on", turn_on(text, marker_lines(text)))
    assert on.actions["compress_mariadb"].verb == "compress_logs"
    assert any(c.reading == "disk./var/log/mariadb.used_ratio" for c in on.impact)
    off = write_load(tmp_path, "off", text)
    assert "compress_mariadb" not in off.actions and not off.impact


def test_the_log_folder_lines_sit_inside_the_real_impact_and_actions_blocks_when_those_exist(tmp_path):
    text = build("fixture-full")
    lines = text.split("\n")
    i = next(n for n, ln in enumerate(lines) if ln.startswith("  #- {reading: \"disk."))
    assert lines[i - 1].startswith("  - {reading:") and lines[i].startswith("  #- {")
    j = next(n for n, ln in enumerate(lines) if ln.startswith("  #\"compress_"))
    assert lines[j - 1].startswith("  \"restart_") and lines[j].startswith("  #\"compress_notes-web\": {verb: \"compress_logs\"")
    on = write_load(tmp_path, "on", turn_on(text, [i, j]))
    assert on.mode_table()["compress_notes-web"] == "watch"


def test_the_stateless_line_is_the_real_line_with_a_hash_before_its_first_character(tmp_path):
    text = build("fixture-full")
    lines = [ln for ln in text.split("\n") if ln.lstrip().startswith("#stateless: true")]
    assert lines and all(ln.startswith("    #stateless: true   # <- delete the # to") for ln in lines)
    first = next(n for n, ln in enumerate(text.split("\n")) if ln.startswith("    #stateless: true"))
    prof = write_load(tmp_path, "s", turn_on(text, [first]))
    assert [k for k, v in prof.services.items() if v.stateless] == ["acme-api_1"]       # the service the line sits in


def test_the_database_health_line_is_the_real_line_with_a_hash_before_its_first_character(tmp_path):
    text = build("fixture-full")
    first = next(n for n, ln in enumerate(text.split("\n")) if ln.startswith('    #health: "tcp://127.0.0.1:5432"'))
    assert "delete the # at the start of this line" in text.split("\n")[first]
    assert write_load(tmp_path, "h", turn_on(text, [first])).services["postgresql_16-main"].health == "tcp://127.0.0.1:5432"


def test_an_alert_source_line_is_turned_on_by_deleting_its_hash(tmp_path):
    text = build("fixture-full")
    lines = text.split("\n")
    srcs = [n for n, ln in enumerate(lines) if ln.startswith("    #- {id:")]
    assert len(srcs) == 3
    on = write_load(tmp_path, "src", turn_on(text, srcs))
    assert sorted(s.kind for s in on.alerts.sources) == ["alertmanager", "builtin", "grafana", "uptime_kuma"]


@pytest.mark.parametrize("name", ["fixture-full", "live-shaped", "fixture-no-health"])
def test_the_page_hint_says_to_replace_the_value_after_page_and_both_options_load(tmp_path, name):
    text = build(name)
    lines = text.split("\n")
    p = next(n for n, ln in enumerate(lines) if ln.startswith("page:"))
    hint = "\n".join(ln for ln in lines[:p] if ln.startswith("# To be paged"))
    assert "replace the value after `page:`" in hint
    options = re.findall(r"\{kind: \"(?:ntfy|slack)\"[^}]*\}", hint)
    assert len(options) == 2
    for k, opt in enumerate(options):
        lines2 = lines[:]
        lines2[p] = "page: " + opt
        prof = write_load(tmp_path, f"page{k}", "\n".join(lines2))
        assert prof.page.kind in ("ntfy", "slack")


def test_no_line_writes_a_hash_then_a_space_before_a_line_the_owner_is_told_to_turn_on():
    """The older style (`# stateless: true`, `# - {...}`, `#   under impact:`) must not come back."""
    for name in SCENARIOS:
        text = build(name)
        for ln in text.split("\n"):
            s = ln.lstrip()
            assert not re.match(r"# (stateless|health|- \{|\"compress_)", s), ln
            assert "under impact:" not in ln and "under actions:" not in ln and "remove the first #" not in ln, ln
            assert "replace the page line" not in ln, ln


# ---- M2: the verdict does not depend on the host's language ---------------------------------------------------
TRANSLATED = "dpkg-query: kein Pfad gefunden, der auf Muster {} passt\n"
TRANSLATED_RPM = "Datei {} gehört keinem Paket\n"


def translated(host, dpkg_msg=TRANSLATED, rpm_msg=TRANSLATED_RPM):
    def run(argv):
        r = host(argv)
        if argv[0] == "dpkg-query" and r[0] == 1:
            return 1, "", dpkg_msg.format(argv[2])
        if argv[0] == "rpm" and r[0] == 1:
            return 1, "", rpm_msg.format(argv[2])
        return r
    return run


def draft_text(run, host):
    d = H.discover_host(run, TD.Fetch(host.answers), host.read_file, euid=0)
    return H.render(d), d


def test_a_translated_dpkg_message_gives_the_same_draft_as_the_english_one():
    h1, h2 = FakeHost(), FakeHost()
    english, d1 = draft_text(h1, h1)
    other, d2 = draft_text(translated(h2), h2)
    assert other == english
    assert "wiki_main.service" in d2.found.services and d2.skip == d1.skip
    assert "ssh.service" in d2.skip[H.R_PKG]


def test_a_translated_rpm_message_gives_the_same_draft_as_the_english_one():
    h1, h2 = FakeHost(dpkg=False, rpm=True), FakeHost(dpkg=False, rpm=True)
    english, _ = draft_text(h1, h1)
    other, d2 = draft_text(translated(h2), h2)
    assert other == english and "wiki_main.service" in d2.found.services


def test_dpkg_and_rpm_are_decided_by_exit_code_and_stdout_whatever_stderr_says():
    for err in ("", "kein Pfad", "no path found matching pattern x", "rubbish éè"):
        o = H.Owners(T.Calls({"dpkg-query": (1, "", err)}))
        assert o.packaged("/etc/systemd/system/a.service") is False
        o = H.Owners(T.Calls({"dpkg-query": (127, "", ""), "rpm": (1, "", err)}))
        assert o.packaged("/etc/systemd/system/a.service") is False
        assert o.packaged("/lib/systemd/system/a.service") is False         # rpm ran and found no owner
    o = H.Owners(T.Calls({"dpkg-query": (1, "somepkg: /lib/systemd/system/a.service\n", "anything")}))
    assert o.packaged("/lib/systemd/system/a.service") is True              # a `<pkg>: <path>` line is an owner
    o = H.Owners(T.Calls({"dpkg-query": (127, "", ""), "rpm": (0, "somepkg-1.0\n", "irrelevant text")}))
    assert o.packaged("/lib/systemd/system/a.service") is True


def test_a_tool_that_is_missing_is_still_missing_whatever_it_printed():
    for code in (127, 126, 124, 2, 255):
        o = H.Owners(T.Calls({"dpkg-query": (code, "", "kein Pfad gefunden"), "rpm": (code, "", "Datei gehört keinem Paket")}))
        assert o.packaged("/etc/systemd/system/a.service") is False       # the path rule
        assert o.packaged("/lib/systemd/system/a.service") is True
        assert o.missing == {"dpkg", "rpm"}


def test_every_host_command_runs_in_the_c_locale(monkeypatch):
    seen: list = []

    def fake(argv, **kw):
        seen.append(kw)
        return subprocess.CompletedProcess(argv, 0, "", "")
    monkeypatch.setattr(H.subprocess, "run", fake)
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    monkeypatch.setenv("LANG", "de_DE.UTF-8")
    monkeypatch.setenv("LANGUAGE", "de")
    monkeypatch.setenv("CLOCKBOT_KEEP_ME", "1")
    H.host_run(["dpkg-query", "-S", "/x"])
    [kw] = seen
    assert kw["env"]["LC_ALL"] == "C" and kw["env"]["LANG"] == "C" and kw["env"]["LANGUAGE"] == "C"
    assert kw["env"]["CLOCKBOT_KEEP_ME"] == "1" and kw["shell"] is False and os.environ["LC_ALL"] == "de_DE.UTF-8"


def test_host_run_still_maps_a_missing_program_to_127():
    assert H.host_run(["definitely-not-a-program-xyz"]) == (127, "", "")


# ---- L1 -------------------------------------------------------------------------------------------------------
def test_the_several_compose_apps_refusal_under_host_names_the_unit_option_too_and_docker_does_not(tmp_path):
    containers = TD.load_fixture("notes") + TD.load_fixture("monitored")
    code, text, said, run, fetch = T.main_host(tmp_path, [], containers=containers)
    out = "\n".join(said)
    assert code == 2 and "several Compose apps are running; name one with --app <name>" in out
    assert "or name your systemd units with --unit <name>.service" in out
    said2: list = []
    code2 = I.main(["--out", str(tmp_path / "d.yaml")], run=T.Both(FakeHost(), containers), fetch=TD.Fetch({}),
                   read_file=lambda p: None, say=said2.append)
    assert code2 == 2 and "several Compose apps are running" in "\n".join(said2)
    assert "--unit" not in "\n".join(said2)


# ---- L2 -------------------------------------------------------------------------------------------------------
def test_the_progress_lines_name_the_unit_not_the_probe(tmp_path):
    h = FakeHost()
    said: list = []
    H.discover_host(h, TD.Fetch(h.answers), h.read_file, euid=0, progress=said.append)
    assert said and not [m for m in said if H.PROBE_NAME in m]
    assert any(m.startswith("asking notes-web.service for a health URL") for m in said)
    assert any(m.startswith("asking acme-api@1.service for a health URL") for m in said)


def test_a_unit_name_that_failed_the_name_rule_is_never_printed_in_progress(tmp_path):
    hostile = "evil$(touch${IFS}/tmp/pwn).service"
    h = FakeHost(units=["notes-web.service"])
    said: list = []
    base = h

    def run(argv):
        r = base(argv)
        if argv[:2] == ["systemctl", "list-units"]:
            return 0, r[1] + f"{hostile} loaded active running x\n", ""
        return r
    H.discover_host(run, TD.Fetch(h.answers), h.read_file, euid=0, progress=said.append)
    assert said and "pwn" not in "\n".join(said) and "evil" not in "\n".join(said)


# ---- L4 -------------------------------------------------------------------------------------------------------
def hostile_host():
    """13 units listed: 6 readable and running, 6 with names the rule refuses, 1 listed but with no unit loaded."""
    good = [f"app{i}.service" for i in range(6)]
    bad = ["a;b.service", "-H.service", "x$(y).service", "q\"uote.service", "back`tick`.service", "--property=E.service"]
    gone = "ghost-listed.service"
    listed = good + bad + [gone]

    def run(argv):
        if argv[:2] == ["systemctl", "list-units"]:
            return 0, "".join(f"{n} loaded active running d\n" for n in listed), ""
        if argv[:2] == ["systemctl", "show"]:
            blocks_ = []
            for n in argv[3:]:
                if n in good:
                    blocks_.append(f"Id={n}\nLoadState=loaded\nActiveState=active\nFragmentPath=/etc/systemd/system/{n}\n"
                                   "MainPID=0\nRestart=always\n")
                else:
                    blocks_.append(f"Id={n}\nLoadState=not-found\nActiveState=inactive\n")
            return 0, "\n".join(blocks_), ""
        if argv[0] == "dpkg-query":
            return 1, "", ""
        if argv[0] == "ss":
            return 0, "", ""
        return 127, "", ""
    return run, listed


def test_n_running_counts_only_units_that_were_read_and_are_active():
    run, listed = hostile_host()
    assert len(listed) == 13
    d = H.discover_host(run, lambda u, t: None, lambda p: None, euid=0)
    assert d.n_running == 6
    assert "Read the running systemd units: 6 running, 6 written to the draft." in H.summary(d, "x.yaml", "Wrote x.yaml.")[0]


def test_a_listed_unit_with_no_unit_loaded_gets_its_own_reason_not_transient():
    run, _ = hostile_host()
    d = H.discover_host(run, lambda u, t: None, lambda p: None, euid=0)
    assert d.skip[H.R_NOT_FOUND] == ["ghost-listed.service"] and H.R_TRANSIENT not in d.skip
    out = "\n".join(H.skipped_lines(d))
    assert "ghost-listed.service" in out and "no unit loaded" in out
    assert d.skip[H.R_NAME] == [None] * 6


# ---- L5 -------------------------------------------------------------------------------------------------------
def generated_host():
    extra = [unit("legacy-app.service", 7001, 9501, fragment="/run/systemd/generator.late/legacy-app.service"),
             unit("old-init.service", 7002, 9502, fragment="/run/systemd/generator/old-init.service"),
             unit("early.service", 7003, 9503, fragment="/run/systemd/generator.early/early.service"),
             unit("snap.lxd.daemon.service", 7004, 9504, fragment="/etc/systemd/system/snap.lxd.daemon.service"),
             unit("snap.foo.bar.service", 7005, 9505, fragment="/etc/systemd/system/snap.foo.bar.service")]
    return FakeHost(units=["notes-web.service"], extra=extra)


def test_generated_and_snap_units_are_skipped_and_counted_with_their_own_reasons():
    h = generated_host()
    d = H.discover_host(h, TD.Fetch(h.answers), h.read_file, euid=0)
    assert list(d.found.services) == ["notes-web.service"]
    assert d.skip[H.R_GENERATED] == ["legacy-app.service", "old-init.service", "early.service"]
    assert d.skip[H.R_SNAP] == ["snap.lxd.daemon.service", "snap.foo.bar.service"]
    assert H.R_GENERATED == "generated from an old init script; name it with --unit if it is yours"
    assert H.R_SNAP == "a snap package; name it with --unit if it is yours"
    out = "\n".join(H.skipped_lines(d))
    assert "generated from an old init script; name it with --unit if it is yours (3)" in out
    assert "a snap package; name it with --unit if it is yours (2)" in out
    assert not [c for c in h.calls if c[0] == "dpkg-query" and "generator" in c[2]]      # no package lookup for them


def test_unit_still_writes_a_generated_or_a_snap_unit_when_named(tmp_path):
    h = generated_host()
    code, text, said, run, fetch = T.main_host(tmp_path, ["--unit", "legacy-app.service", "--unit",
                                                          "snap.lxd.daemon.service"], host=h)
    assert code == 0
    prof = T.viability(tmp_path / "clockbot.yaml")
    assert set(prof.services) == {"legacy-app", "snap_lxd_daemon"} or len(prof.services) == 2
    assert "named with --unit" in "\n".join(said)
