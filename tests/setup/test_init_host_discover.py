"""`init --install host` reads a systemd host (clockbot/setup/init_host.py): no systemd, no dpkg, no network.

Every command and every fetch is injected. The fixtures in tests/setup/fixtures/host are hand-written in the shape of the
real output of `systemctl list-units`, `systemctl show`, `ss -Hltnp` and /proc/<pid>/cgroup. Names are generic.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from clockbot.setup import init_host as H

HERE = Path(__file__).resolve().parent
FIX = HERE / "fixtures" / "host"
TOKEN = "0123456789abcdef" * 2 + "0123456789abcdef"[:8]     # 40 hex characters: the secret rule catches a run this long
LONG = "my-long-service-" * 5                  # 75 characters: over the 64 a service id may have


def fx(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8").replace("@TOKEN@", TOKEN)


# ---- step 1: read the host ------------------------------------------------------------------------------
def test_list_units_keeps_the_first_column_only():
    units = H.parse_list_units(fx("list-units.txt"))
    assert units == ["cron.service", "notes-web.service", "acme-api@1.service", "ssh.service"]


def test_list_units_never_returns_a_description_word():
    assert "hunter2" not in repr(H.parse_list_units(fx("list-units.txt")))


def test_show_blocks_split_on_blank_lines_and_keep_only_the_fixed_properties():
    blocks = H.parse_show(fx("show-two.txt"))
    assert [b.id for b in blocks] == ["notes-web.service", "acme-api@1.service"]
    web, api = blocks
    assert (web.load, web.active, web.fragment, web.main_pid) == ("loaded", "active",
                                                                  "/etc/systemd/system/notes-web.service", 2210)
    assert (web.memory_max, web.restart, web.logs_dirs) == ("infinity", "always", ["notes-web"])
    assert web.requires == [] and web.wants == [] and web.after == []
    assert api.requires == ["postgresql@16-main.service"] and api.wants == ["notes-web.service"]
    assert api.after == ["notes-web.service", "postgresql@16-main.service"] and api.logs_dirs == []
    assert api.memory_max == "536870912" and api.fragment == "/etc/systemd/system/acme-api@.service"


def test_exec_start_is_reduced_to_the_program_name_and_the_argv_is_dropped_at_once():
    blocks = H.parse_show(fx("show-two.txt"))
    assert [b.program for b in blocks] == ["node", "python3"]
    assert TOKEN not in repr(blocks) and "server.js" not in repr(blocks)     # the argv is nowhere in what was kept


def test_exec_start_program_must_be_id_shaped_and_not_secret_shaped():
    assert H.exec_program("{ path=/usr/bin/my app ; argv[]=x ; }") is None
    assert H.exec_program("{ path=/opt/" + TOKEN + " ; argv[]=x ; }") is None
    assert H.exec_program("{ path=/usr/bin/node") is None                  # no ` ; ` after it: not a line init can read
    assert H.exec_program("{ path=/usr/bin/node ; argv[]=/usr/bin/node ; }") == "node"


def test_only_the_first_line_of_a_property_counts_and_unknown_lines_are_dropped():
    text = ("Id=a.service\nLoadState=loaded\nEnvironmentFiles=/etc/default/secret (ignore_errors=no)\n"
            "Environment=DB_PASSWORD=hunter2\nDescription=has hunter2\nLoadState=masked\n")
    [u] = H.parse_show(text)
    assert u.load == "loaded" and "hunter2" not in repr(u)


class Calls:
    """A fake `run` for the commands of step 1: records every argv, answers from a dict by program name."""

    def __init__(self, answers: dict):
        self.answers = answers
        self.calls: list = []

    def __call__(self, argv):
        self.calls.append(list(argv))
        a = self.answers.get(argv[0])
        if isinstance(a, Exception):
            raise a
        if callable(a):
            return a(argv)
        return a if a is not None else (127, "")


def test_show_runs_in_chunks_of_fifty_with_a_fixed_property_list_and_never_asks_for_environment():
    names = [f"u{i}.service" for i in range(120)]

    def answer(argv):
        return 0, "".join(f"Id={n}\nLoadState=loaded\n\n" for n in argv[3:])

    run = Calls({"systemctl": answer})
    got = H.show_units(run, names)
    assert [u.id for u in got] == names
    assert [len(c) - 3 for c in run.calls] == [50, 50, 20]
    for c in run.calls:
        assert c[:2] == ["systemctl", "show"] and c[2].startswith("--property=")
        props = c[2].split("=", 1)[1].split(",")
        assert tuple(props) == H.SHOW_PROPS
        assert "Environment" not in " ".join(c) and "Description" not in " ".join(c)
        # the data folder rule (detect-write) reads these six; the environment and the description stay forbidden
        assert {"User", "Group", "DynamicUser", "WorkingDirectory", "StateDirectory", "ReadWritePaths"} <= set(props)
        assert not {"EnvironmentFiles", "Environment", "EnvironmentFile", "Description", "PassEnvironment",
                    "SetCredential", "LoadCredential"} & set(props)


def test_show_fails_loudly_when_systemctl_fails():
    with pytest.raises(H.D.Refusal, match="systemctl show"):
        H.show_units(Calls({"systemctl": (1, "")}), ["a.service"])


def test_ss_rows_ipv4_ipv6_wildcard_scope_and_no_users():
    rows = H.parse_ss(fx("ss-root.txt"))
    got = [(r.address, r.port, r.pids, r.has_users, r.scoped) for r in rows]
    assert got == [
        ("127.0.0.53", 53, [612], True, True),                  # the scope id is cut off, and it is marked
        ("0.0.0.0", 22, [801], True, False),
        ("0.0.0.0", 3000, [2210], True, False),
        ("::1", 8001, [2301], True, False),                      # an IPv6 row
        ("::", 22, [801], True, False),
        ("127.0.0.1", 631, [], False, False),                    # a row without `users:`
        ("*", 80, [900, 901], True, False),                      # a socket shared by two processes: every pid
        ("fe80::1", 7000, [950], True, True),
    ]                                                            # the ESTAB row is not a listener


def test_ss_users_column_with_a_hostile_process_name_cannot_add_a_pid():
    row = 'LISTEN 0 4096 127.0.0.1:9000 0.0.0.0:* users:(("a\\",pid=7,fd=1),(\\"",pid=8,fd=3))'
    [r] = H.parse_ss(row)
    assert r.pids == [8]


def test_cgroup_v2_v1_template_and_user_manager():
    assert H.unit_of_cgroup(fx("cgroup-v2.txt")) == "acme-api@1.service"
    assert H.unit_of_cgroup(fx("cgroup-v1.txt")) == "notes-web.service"
    assert H.unit_of_cgroup("0::/system.slice/docker-0123.scope\n") is None
    # a process inside a user manager belongs to `user@1000.service` as far as the system manager goes
    assert H.unit_of_cgroup(fx("cgroup-user.txt")) == "user@1000.service"
    assert H.unit_of_cgroup("1:name=systemd:/system.slice/a.service\n0::/system.slice/b.service\n") == "a.service"


# ---- the package owner ------------------------------------------------------------------------------------
def dpkg_owning(*paths):
    def answer(argv):
        if argv[1] == "-S" and argv[2] in paths:
            return 0, f"somepkg: {argv[2]}\n", ""
        return 1, "", f"dpkg-query: no path found matching pattern {argv[2]}\n"
    return answer


def test_twins_of_a_path():
    assert H.twins("/usr/lib/systemd/system/a.service") == ["/usr/lib/systemd/system/a.service",
                                                            "/lib/systemd/system/a.service"]
    assert H.twins("/lib/systemd/system/a.service") == ["/lib/systemd/system/a.service",
                                                        "/usr/lib/systemd/system/a.service"]
    assert H.twins("/etc/systemd/system/a.service") == ["/etc/systemd/system/a.service"]


def test_usrmerge_dpkg_owns_the_lib_spelling_while_the_unit_says_usr_lib():
    run = Calls({"dpkg-query": dpkg_owning("/lib/systemd/system/ssh.service")})
    assert H.Owners(run).packaged("/usr/lib/systemd/system/ssh.service") is True
    assert [c[2] for c in run.calls] == ["/usr/lib/systemd/system/ssh.service", "/lib/systemd/system/ssh.service"]


def test_dpkg_that_ran_and_found_no_owner_says_not_packaged_and_rpm_is_not_asked():
    run = Calls({"dpkg-query": dpkg_owning(), "rpm": (0, "somepkg-1.0\n", "")})
    o = H.Owners(run)
    assert o.packaged("/lib/systemd/system/wiki_main.service") is False
    assert not [c for c in run.calls if c[0] == "rpm"]


def test_rpm_is_asked_when_dpkg_is_missing_and_both_spellings_are_tried():
    def rpm(argv):
        return (0, "somepkg-1.0\n", "") if argv[2] == "/usr/lib/systemd/system/a.service" else \
            (1, "", f"file {argv[2]} is not owned by any package\n")
    for dpkg in (FileNotFoundError(), (127, "", "")):
        run = Calls({"dpkg-query": dpkg, "rpm": rpm})
        o = H.Owners(run)
        assert o.packaged("/lib/systemd/system/a.service") is True
        assert o.packaged("/lib/systemd/system/b.service") is False
        assert [c[0] for c in run.calls].count("dpkg-query") == 1        # a missing tool is asked once, not again


def test_rpm_is_decided_by_its_exit_code_and_stdout_whatever_stderr_says():
    # fix run 1: the words a tool prints depend on the host's language, so they are never read (a database that rpm cannot
    # open exits with a code other than 1 or prints nothing useful, and then the tool counts as missing)
    run = Calls({"dpkg-query": (127, "", ""), "rpm": (1, "", "error: cannot open Packages database in /var/lib/rpm\n")})
    o = H.Owners(run)
    assert o.packaged("/etc/systemd/system/a.service") is False         # rpm ran, exit 1, no package name: not owned
    assert o.packaged("/lib/systemd/system/a.service") is False
    broken = H.Owners(Calls({"dpkg-query": (127, "", ""), "rpm": (255, "", "error: cannot open Packages database\n")}))
    assert broken.packaged("/etc/systemd/system/a.service") is False     # exit 255: not an answer, the path rule
    assert broken.packaged("/lib/systemd/system/a.service") is True


def test_no_dpkg_and_no_rpm_uses_the_path_rule():
    run = Calls({})
    o = H.Owners(run)
    assert o.packaged("/etc/systemd/system/app.service") is False
    assert o.packaged("/lib/systemd/system/app.service") is True
    assert o.packaged("/usr/lib/systemd/system/app.service") is True
    assert o.packaged("/opt/app/app.service") is True


def test_a_tool_that_timed_out_or_could_not_start_counts_as_missing():
    for code in (124, 126, 2):
        o = H.Owners(Calls({"dpkg-query": (code, "", ""), "rpm": (code, "", "")}))
        assert o.packaged("/etc/systemd/system/a.service") is False
        assert o.packaged("/lib/systemd/system/a.service") is True


# ---- a fake host --------------------------------------------------------------------------------------------
import json  # noqa: E402


def host_fixture() -> dict:
    return json.loads(fx("host.json"))


class FakeHost:
    """A fake `run` and `read_file` for a whole host, built from fixtures/host/host.json. It answers only the properties a
    caller asks for (as systemctl does) and records every argv."""

    def __init__(self, units=None, dpkg=True, rpm=False, root=True, ss=True, systemctl=True, drop=(), extra=None):
        data = host_fixture()
        self.units = [u for u in data["units"] if u["name"] not in drop and (units is None or u["name"] in units)]
        self.units += list(extra or [])
        self.answers = data["answers"]
        self.dpkg, self.rpm, self.root, self.ss, self.systemctl = dpkg, rpm, root, ss, systemctl
        self.calls: list = []

    def by_name(self, name):
        return next((u for u in self.units if u["name"] == name), None)

    def show_block(self, name, props):
        u = self.by_name(name)
        if u is None:
            vals = {"Id": name, "LoadState": "not-found", "ActiveState": "inactive"}
        else:
            vals = {"Id": name, "LoadState": "loaded", "ActiveState": "active", "FragmentPath": u["fragment"],
                    "MainPID": str(u["pid"]), "MemoryMax": u["memory"], "Restart": u["restart"],
                    "Requires": u.get("requires", ""), "BindsTo": u.get("binds", ""), "Wants": u.get("wants", ""),
                    "After": u.get("after", ""), "LogsDirectory": u.get("logs", ""),
                    "ExecStart": "{ path=%s ; argv[]=%s %s ; ignore_errors=no ; start_time=[n/a] ; stop_time=[n/a] ; "
                                 "pid=0 ; code=(null) ; status=0/0 }" % (u["exec"], u["exec"], u.get("argv_tail", "")
                                                                         .replace("@TOKEN@", TOKEN)),
                    "Environment": u.get("env", ""), "Description": "a description with words"}
        return "\n".join(f"{p}={vals[p]}" for p in props if p in vals) + "\n"

    def __call__(self, argv):
        self.calls.append(list(argv))
        prog = argv[0]
        if prog == "systemctl":
            if not self.systemctl:
                raise FileNotFoundError(prog)
            if argv[1] == "list-units":
                return 0, "".join(f"{u['name']:<34} loaded active running A description with hunter2\n"
                                  for u in self.units)
            if argv[1] == "show":
                props = argv[2].split("=", 1)[1].split(",")
                return 0, "\n".join(self.show_block(n, props) for n in argv[3:])
        if prog == "dpkg-query":
            if not self.dpkg:
                raise FileNotFoundError(prog)
            for u in self.units:
                if u["owner"] and u["owner"] == argv[2]:
                    return 0, f"somepkg: {argv[2]}\n", ""
            return 1, "", f"dpkg-query: no path found matching pattern {argv[2]}\n"
        if prog == "rpm":
            if not self.rpm:
                return 127, "", ""
            return 1, "", f"file {argv[2]} is not owned by any package\n"
        if prog == "ss":
            if not self.ss:
                return 127, "", ""
            rows = []
            for u in self.units:
                for addr in u["listen"]:
                    users = f' users:(("{u["exec"].rsplit("/", 1)[-1][:15]}",pid={u["pid"]},fd=3))' if self.root else ""
                    rows.append(f"LISTEN 0      4096   {addr:<22} 0.0.0.0:*  {users}".rstrip())
            return 0, "\n".join(rows) + "\n", ""
        return 127, "", ""

    def read_file(self, path):
        if path.startswith("/proc/") and path.endswith("/cgroup"):
            pid = int(path.split("/")[2])
            u = next((x for x in self.units if x["pid"] == pid), None)
            return None if u is None else f"0::/system.slice/{u['name']}\n"
        return None

    def asked(self):
        return [" ".join(c) for c in self.calls]


def read_all(host, **kw):
    return H.read_host(host, host.read_file, **kw)


# ---- step 2: choose the units -------------------------------------------------------------------------------
def test_the_fixture_host_writes_exactly_the_app_units_a_datastore_and_a_web_front():
    d = H.choose(read_all(FakeHost()))
    assert list(d.found.services) == ["acme-api@1.service", "billing-worker.service", "nginx.service",
                                      "notes-web.service", "postgresql@16-main.service", "wiki_main.service"]
    why = {i.unit: i.why for i in d.info.values()}
    assert why["notes-web.service"] == H.WHY_APP and why["wiki_main.service"] == H.WHY_APP
    assert why["postgresql@16-main.service"] == H.WHY_DB and why["nginx.service"] == H.WHY_FRONT
    assert {s.name: s.fid for s in d.found.services.values()} == {
        "acme-api@1.service": "acme-api_1", "billing-worker.service": "billing-worker", "nginx.service": "nginx",
        "notes-web.service": "notes-web", "postgresql@16-main.service": "postgresql_16-main",
        "wiki_main.service": "wiki_main"}
    assert any("acme-api@1.service is written as service acme-api_1" in n for n in d.found.notes)


def test_skipped_units_are_counted_by_reason():
    d = H.choose(read_all(FakeHost()))
    assert {r: len(v) for r, v in d.skip.items()} == {H.R_OWN: 2, H.R_PKG: 2, H.R_TRANSIENT: 1}
    assert sorted(d.skip[H.R_PKG]) == ["cron.service", "ssh.service"]
    assert sorted(d.skip[H.R_OWN]) == ["clockbot-kit-prometheus.service", "clockbot-opsapi.service"]
    assert d.skip[H.R_TRANSIENT] == ["run-u77.service"]


def test_the_kits_prometheus_is_skipped_as_clockbots_own_yet_gives_the_prometheus_block_target():
    d = H.choose(read_all(FakeHost()))
    assert d.prom == ("clockbot-kit-prometheus.service", "127.0.0.1", 9090)
    assert "prometheus" not in " ".join(d.found.services)


def test_ports_come_from_ss_through_the_cgroup_and_the_address_rule():
    hr = read_all(FakeHost())
    got = {u.name: (u.ports, u.addr) for u in hr.units}
    assert got["notes-web.service"] == ([3000], {3000: "127.0.0.1"})                 # any address -> 127.0.0.1
    assert got["acme-api@1.service"] == ([8001], {8001: "[::1]"})                    # loopback IPv6 only
    assert got["nginx.service"] == ([80], {80: "127.0.0.1"})                         # IPv4 and IPv6 rows: one port
    assert got["billing-worker.service"] == ([], {})
    assert hr.partial is False and hr.ss_ok is True


def test_usrmerge_packaged_ssh_is_found_packaged_through_the_lib_twin():
    h = FakeHost()
    d = H.choose(read_all(h))
    assert "ssh.service" not in d.found.services
    dpkg_args = [c[2] for c in h.calls if c[0] == "dpkg-query" and "ssh" in c[2]]
    assert dpkg_args == ["/usr/lib/systemd/system/ssh.service", "/lib/systemd/system/ssh.service"]


def test_planted_bad_no_twin_lookup_lets_ssh_into_the_file(monkeypatch):
    monkeypatch.setattr(H, "twins", lambda path: [path])
    d = H.choose(read_all(FakeHost()))
    assert "ssh.service" in d.found.services                       # the known-bad: the usrmerge spelling is not asked


def test_no_dpkg_and_no_rpm_uses_the_path_rule_for_the_whole_host():
    d = H.choose(read_all(FakeHost(dpkg=False, rpm=False)))
    # /etc/systemd/system -> the app's; /lib and /usr/lib -> a package's (so wiki_main in /lib is taken for a package's)
    assert set(d.found.services) == {"acme-api@1.service", "billing-worker.service", "notes-web.service",
                                     "postgresql@16-main.service", "nginx.service"}
    assert "wiki_main.service" not in d.found.services


def test_rpm_is_used_when_dpkg_is_not_there():
    d = H.choose(read_all(FakeHost(dpkg=False, rpm=True)))
    # rpm ran and said nobody owns any file: every unit file counts as the app's, so ssh comes in (and says so)
    assert "wiki_main.service" in d.found.services and "ssh.service" in d.found.services


def test_a_packaged_datastore_or_front_that_listens_on_nothing_is_skipped_when_ss_can_see_everything():
    d = H.choose(read_all(FakeHost(extra=[{"name": "redis-server.service",
                                           "fragment": "/usr/lib/systemd/system/redis-server.service",
                                           "owner": "/lib/systemd/system/redis-server.service", "pid": 5000,
                                           "exec": "/usr/bin/redis-server", "restart": "always", "memory": "infinity",
                                           "listen": []}])))
    assert "redis-server.service" not in d.found.services
    assert d.skip[H.R_PKG_QUIET] == ["redis-server.service"]


def test_service_ids_are_legal_unique_and_secret_shaped_unit_names_are_skipped():
    extra = [{"name": name, "fragment": f"/etc/systemd/system/{name}", "owner": None, "pid": 6000 + i,
              "exec": "/usr/bin/x", "restart": "", "memory": "infinity", "listen": []}
             for i, name in enumerate(["9lives.service", "my.app.service", "my_app.service", "tok-" + TOKEN + ".service",
                                       "-dash.service", LONG + ".service"])]
    d = H.choose(read_all(FakeHost(extra=extra)))
    ids = {s.name: s.fid for s in d.found.services.values()}
    assert ids["9lives.service"] == "s_9lives" and ids["my.app.service"] == "my_app"
    assert ids["my_app.service"] == "my_app_2"                      # a clash gets _2
    assert not [n for n in ids if TOKEN in n]
    assert d.skip[H.R_SECRET] == [None]                              # counted, never named
    assert H.R_NAME in d.skip and d.skip[H.R_NAME] == [None]         # `-dash` is not a name the setup file takes
    assert H.R_ID in d.skip and d.skip[H.R_ID] == [LONG + ".service"]
    for s in d.found.services.values():
        assert H.D.SERVICE_ID_RE.fullmatch(s.fid)


def test_depends_on_comes_from_requires_and_wants_that_is_also_in_after_among_written_units():
    d = H.choose(read_all(FakeHost()))
    deps = {s.name: s.depends_on for s in d.found.services.values()}
    # Requires notes-web + postgresql (written); Wants acme-api (also in After) kept; Wants wiki_main (not in After) not
    assert deps["billing-worker.service"] == ["notes-web.service", "postgresql@16-main.service",
                                              "acme-api@1.service"]
    assert deps["notes-web.service"] == []


def test_log_folders_come_from_logs_directory_under_var_log():
    d = H.choose(read_all(FakeHost()))
    assert d.found.services["notes-web.service"].log_mounts == ["/var/log/notes-web"]
    extra = [{"name": "z.service", "fragment": "/etc/systemd/system/z.service", "owner": None, "pid": 7001,
              "exec": "/usr/bin/z", "restart": "", "memory": "infinity", "listen": [], "logs": "../etc a b"}]
    d2 = H.choose(read_all(FakeHost(extra=extra)))
    assert d2.found.services["z.service"].log_mounts == ["/var/log/a", "/var/log/b"]
    assert any("1 LogsDirectory= name(s) init cannot write safely" in n for n in d2.found.notes)


def test_no_app_unit_raises_the_skeleton_reason():
    packaged = ["ssh.service", "cron.service", "clockbot-opsapi.service"]
    with pytest.raises(H.NoHostApp) as e:
        H.choose(read_all(FakeHost(units=packaged)))
    assert e.value.short == "every running service comes from an OS package; name yours with --unit"


def test_not_root_ss_rows_without_users_give_the_sudo_note_and_no_ports():
    h = FakeHost(root=False)
    hr = read_all(h, euid=1000)
    assert hr.partial is True and all(u.ports == [] for u in hr.units)
    assert any("run init with sudo to match ports to units; it only reads" in n for n in hr.notes)
    d = H.choose(hr)
    assert "postgresql@16-main.service" in d.found.services          # judged by its name when ss cannot see
    assert "nginx.service" in d.found.services
    assert read_all(FakeHost(root=False), euid=0).partial is False   # root and still no process: nothing to say


# ---- step 3: health, render and summary -----------------------------------------------------------------------
import subprocess  # noqa: E402
import sys  # noqa: E402

from tests.setup import test_init_docker as TD  # noqa: E402

REPO = HERE.parents[1]
TOOL = REPO / "tools" / "setup.py"


def draft(tmp_path, host=None, answers=None, units=None, euid=0, out_name="clockbot.yaml"):
    """Run discovery, render and summary on a fake host. -> (text, summary lines, Draft, host, fetch); the file is written."""
    host = host or FakeHost()
    fetch = TD.Fetch(host.answers if answers is None else answers)
    d = H.discover_host(host, fetch, host.read_file, units=units, euid=euid)
    text = H.render(d)
    path = tmp_path / out_name
    path.write_text(text, encoding="utf-8", newline="\n")
    return text, H.summary(d, str(path), f"Wrote {path}."), d, host, fetch


def viability(path):
    """The file loads with the real loader with no problem, every systemd unit it names passes the driver's unit rule
    (the one the sudoers lines are rendered with), and `tools/setup.py check` exits 0. -> the loaded profile."""
    from clockbot.drivers.sudoers import restart_units
    from clockbot.profile import load
    prof = load(path)                                               # raises ProfileError listing every problem
    restart_units(prof)                                             # raises DriverError for a unit that breaks the rule
    for sid, svc in prof.services.items():
        if svc.platform.kind == "systemd":
            assert H.UNIT_RE.fullmatch(svc.platform.unit), f"{sid}: {svc.platform.unit} is not a unit name"
    r = subprocess.run([sys.executable, str(TOOL), "check", str(path)], capture_output=True, text=True, timeout=120,
                       cwd=str(REPO))
    assert r.returncode == 0, r.stdout + r.stderr
    return prof


def test_rewrite_health_url_names_the_listening_address_never_the_probe_name():
    f = H.rewrite_health_url
    assert f("http://unit-probe:3000/healthz", {3000: "127.0.0.1"}) == "http://127.0.0.1:3000/healthz"
    assert f("http://unit-probe:8001/", {8001: "[::1]"}) == "http://[::1]:8001/"
    assert f("http://unit-probe:80/actuator/health", {80: "10.0.0.5", 81: "127.0.0.1"}) == \
        "http://10.0.0.5:80/actuator/health"
    for bad in ("http://other:3000/x", "https://unit-probe:3000/x", "http://unit-probe:3000", "http://unit-probe:x/"):
        with pytest.raises(ValueError):
            f(bad, {3000: "127.0.0.1"})
    with pytest.raises(ValueError):
        f("http://unit-probe:3001/x", {3000: "127.0.0.1"})          # a port with no address: no name survives


def test_health_is_asked_at_the_listening_address_in_the_probe_order_and_the_url_names_that_address(tmp_path):
    text, said, d, host, fetch = draft(tmp_path)
    urls = [u for u, _t in fetch.calls]
    assert urls[:7] == [f"http://[::1]:8001{p}" for p in H.D.HEALTH_PATHS]       # IPv6 loopback, in brackets
    assert "http://127.0.0.1:3000/healthz" in urls and "http://127.0.0.1:2400/health" in urls
    assert not [u for u in urls if "5432" in u]                                  # a datastore is never asked
    assert not [u for u in urls if "unit-probe" in u or ":22" in u or ":470" in u or ":9090" in u]
    for line in ('health: "http://127.0.0.1:3000/healthz"', 'health: "http://[::1]:8001/"',
                 'health: "http://127.0.0.1:2400/health"', 'health: "http://127.0.0.1:80/"'):
        assert line in text
    assert "unit-probe" not in text and "".join(said).count("unit-probe") == 0


def test_the_full_host_draft_names_exactly_the_expected_services_and_lines(tmp_path):
    text, said, d, host, fetch = draft(tmp_path)
    prof = viability(tmp_path / "clockbot.yaml")
    assert set(prof.services) == {"acme-api_1", "billing-worker", "nginx", "notes-web", "postgresql_16-main", "wiki_main"}
    assert {k: (s.platform.kind, s.platform.unit) for k, s in prof.services.items()} == {
        "acme-api_1": ("systemd", "acme-api@1.service"), "billing-worker": ("systemd", "billing-worker.service"),
        "nginx": ("systemd", "nginx.service"), "notes-web": ("systemd", "notes-web.service"),
        "postgresql_16-main": ("systemd", "postgresql@16-main.service"), "wiki_main": ("systemd", "wiki_main.service")}
    assert {k: s.health for k, s in prof.services.items()} == {
        "acme-api_1": "http://[::1]:8001/", "billing-worker": None, "nginx": "http://127.0.0.1:80/",
        "notes-web": "http://127.0.0.1:3000/healthz", "postgresql_16-main": None, "wiki_main": "http://127.0.0.1:2400/health"}
    assert {k for k, s in prof.services.items() if s.stateful} == {"postgresql_16-main"}
    assert {k for k, s in prof.services.items() if s.stateless} == set()
    assert {s.logs for s in prof.services.values()} == {"systemd"}
    assert tuple(prof.services["billing-worker"].depends_on) == ("notes-web", "acme-api_1")
    assert {k: v for k, v in prof.mode_table().items() if not k.startswith("start_")} == {
        "restart_acme-api_1": "watch", "restart_billing-worker": "watch", "restart_nginx": "watch",
        "restart_notes-web": "watch", "restart_wiki_main": "watch"}
    assert {k: v for k, v in prof.mode_table().items() if k.startswith("start_")} == {      # every unit, the database too
        f"start_{u}": "auto" for u in prof.services}
    assert prof.prometheus.url == "http://127.0.0.1:9090"
    assert [(c.reading, c.op, c.value) for c in prof.impact] == [("acme-api_1.up", "==", 1), ("nginx.up", "==", 1),
                                                                 ("notes-web.up", "==", 1), ("wiki_main.up", "==", 1)]
    assert prof.page.kind == "file" and prof.page.path == "/var/lib/clockbot-ops/pages-sent.jsonl"
    assert [s.kind for s in prof.alerts.sources] == ["builtin"]
    for gone in ("ssh", "cron", "clockbot-opsapi", "run-u77", "clockbot-kit"):
        assert gone not in " ".join(ln for ln in text.splitlines() if not ln.startswith("#") and "url:" not in ln)
    assert text.splitlines()[0].endswith("from the running systemd units.")
    assert "Compose" not in text and "network" not in text.lower()
    assert "# restart stops at ask until service notes-web says stateless: true" in text
    assert "#    stateless: true" in text and "restart_postgresql" not in text
    assert "# found: program node; ports 3000; Restart=always; no memory limit" in text
    assert "# found: program python3; Restart=on-failure; MemoryMax=1073741824" in text


def test_the_summary_says_why_each_unit_was_written_and_counts_each_skip_reason(tmp_path):
    text, said, d, host, fetch = draft(tmp_path)
    out = "\n".join(said)
    assert "notes-web.service: an app unit" in out and "nginx.service: a web front" in out
    assert "postgresql@16-main.service (service postgresql_16-main): a datastore" in out
    assert "Clockbot's own unit (clockbot-*) (2): clockbot-opsapi.service, clockbot-kit-prometheus.service" in out
    assert "neither a datastore nor a web front (2): ssh.service, cron.service" in out
    assert "transient unit: no unit file of its own (1): run-u77.service" in out
    assert "Skipped (5 unit(s)):" in out
    assert f".venv/bin/python tools/setup.py check {tmp_path / 'clockbot.yaml'}" in out
    # detect-notice: the Not watched list ends init's summary, after the steps
    assert said[-1].startswith(("- ", "Nothing on the usual list is unwatched."))
    assert "follow deploy/host/README.md" in out


def test_a_skip_reason_names_five_units_and_counts_the_rest():
    extra = [{"name": f"pk{i}.service", "fragment": f"/usr/lib/systemd/system/pk{i}.service",
              "owner": f"/lib/systemd/system/pk{i}.service", "pid": 8000 + i, "exec": "/usr/bin/x", "restart": "",
              "memory": "infinity", "listen": []} for i in range(8)]
    h = FakeHost(extra=extra)
    d = H.discover_host(h, TD.Fetch(h.answers), h.read_file, euid=0)
    lines = [ln for ln in H.skipped_lines(d) if "neither a datastore" in ln]
    assert len(lines) == 1 and "(10): " in lines[0] and "and 5 more" in lines[0]
    assert lines[0].count(".service") == 5


def test_a_one_unit_host_loads_and_checks(tmp_path):
    h = FakeHost(units=["notes-web.service", "ssh.service"])
    text, said, d, host, fetch = draft(tmp_path, host=h)
    prof = viability(tmp_path / "clockbot.yaml")
    assert list(prof.services) == ["notes-web"] and prof.app.name == "notes"
    assert "# <- init's guess from the unit names" in text


def test_the_app_name_guess_is_the_one_word_every_app_unit_starts_with(tmp_path):
    h = FakeHost(units=["notes-web.service", "acme-api@1.service"], extra=[
        {"name": "notes-queue.service", "fragment": "/etc/systemd/system/notes-queue.service", "owner": None,
         "pid": 9001, "exec": "/usr/bin/q", "restart": "", "memory": "infinity", "listen": []}], drop=("acme-api@1.service",))
    text, said, d, *_ = draft(tmp_path, host=h)
    assert d.app_name == "notes" and 'name: "notes"   # <- init\'s guess' in text
    viability(tmp_path / "clockbot.yaml")


def test_planted_bad_a_platform_unit_without_dot_service_fails_the_viability_check(tmp_path):
    text, *_ = draft(tmp_path)
    bad = text.replace('unit: "notes-web.service"', 'unit: "notes-web"')
    assert bad != text
    (tmp_path / "bad.yaml").write_text(bad, encoding="utf-8")
    with pytest.raises(Exception) as e:
        viability(tmp_path / "bad.yaml")
    assert "notes-web" in str(e.value) and ".service" in str(e.value)


def test_planted_bad_kind_systemd_with_the_stem_is_what_the_check_is_for(tmp_path):
    text, *_ = draft(tmp_path)
    bad = text.replace('platform: {kind: "systemd", unit: "wiki_main.service"}',
                       'platform: {kind: "systemd", unit: "wiki_main"}')
    (tmp_path / "bad.yaml").write_text(bad, encoding="utf-8")
    with pytest.raises(Exception):
        viability(tmp_path / "bad.yaml")


# ---- secrets ----------------------------------------------------------------------------------------------
def test_the_exec_start_argv_and_the_environment_reach_nothing_init_writes_prints_or_runs(tmp_path):
    text, said, d, host, fetch = draft(tmp_path)
    everything = text + "\n".join(said) + repr(host.calls) + repr(fetch.calls) + repr(d)
    assert TOKEN not in everything and "server.js" not in everything and "hunter2" not in everything
    shows = [c for c in host.calls if c[:2] == ["systemctl", "show"]]
    assert shows and not [c for c in host.calls if "Environment" in " ".join(c)]
    assert "program node" in text                                # only the program's file name is kept


def test_planted_bad_keeping_the_whole_exec_start_puts_the_token_in_the_file(tmp_path, monkeypatch):
    monkeypatch.setattr(H, "exec_program", lambda value: value)
    text, said, d, host, fetch = draft(tmp_path)
    assert TOKEN in text                                        # the check above would be red on this


def test_planted_bad_asking_for_environment_is_seen_by_the_check(tmp_path, monkeypatch):
    monkeypatch.setattr(H, "SHOW_PROPS", H.SHOW_PROPS + ("Environment",))
    text, said, d, host, fetch = draft(tmp_path)
    assert [c for c in host.calls if "Environment" in " ".join(c)]


# ---- no root: ss shows no process --------------------------------------------------------------------------
def test_not_root_writes_the_sudo_note_commented_health_lines_and_asks_nothing(tmp_path):
    text, said, d, host, fetch = draft(tmp_path, host=FakeHost(root=False), euid=1000)
    assert fetch.calls == []
    out = "\n".join(said)
    assert "run init with sudo to match ports to units; it only reads" in out
    assert not [ln for ln in text.splitlines() if ln.strip().startswith("health:")]
    assert text.count("# No health URL found (init could not match ports to units without root") >= 3
    viability(tmp_path / "clockbot.yaml")
    assert "no service has a health URL yet" in text and "# impact:" not in text


def test_ss_that_cannot_run_asks_nothing_and_says_so(tmp_path):
    text, said, d, host, fetch = draft(tmp_path, host=FakeHost(ss=False))
    assert fetch.calls == []
    assert any("`ss` could not run (it is not on this machine)" in n for n in d.found.notes)
    viability(tmp_path / "clockbot.yaml")


def test_a_probing_budget_that_runs_out_is_noted_like_the_docker_draft(tmp_path):
    ticks = iter(range(0, 10_000, 30))
    h = FakeHost()
    d = H.discover_host(h, TD.Fetch({}), h.read_file, euid=0, clock=lambda: next(ticks))
    assert any("health probing stopped at the 60 s limit" in n for n in d.found.notes)


def test_a_cycle_in_the_unit_files_leaves_one_edge_out_and_the_file_loads(tmp_path):
    extra = [{"name": "a-one.service", "fragment": "/etc/systemd/system/a-one.service", "owner": None, "pid": 9101,
              "exec": "/usr/bin/a", "restart": "", "memory": "infinity", "listen": ["0.0.0.0:7001"],
              "requires": "a-two.service"},
             {"name": "a-two.service", "fragment": "/etc/systemd/system/a-two.service", "owner": None, "pid": 9102,
              "exec": "/usr/bin/b", "restart": "", "memory": "infinity", "listen": ["0.0.0.0:7002"],
              "requires": "a-one.service"}]
    h = FakeHost(units=[], extra=extra)
    answers = {"http://127.0.0.1:7001/": 200, "http://127.0.0.1:7002/": 200}
    text, said, d, *_ = draft(tmp_path, host=h, answers=answers)
    prof = viability(tmp_path / "clockbot.yaml")
    assert tuple(prof.services["a-one"].depends_on) == ("a-two",) and tuple(prof.services["a-two"].depends_on) == ()
    assert any("need each other" in n for n in d.found.notes)
    assert d.app_name == "myapp"                                    # "a" is under 3 characters: no guess


# ---- step 4: the command ------------------------------------------------------------------------------------
import ast  # noqa: E402
import http.server  # noqa: E402
import socket  # noqa: E402
import threading  # noqa: E402

from clockbot.setup import init_docker as I  # noqa: E402


class Both:
    """`run` for a machine with Docker (answering for `containers`) and a systemd host."""

    def __init__(self, host, containers=()):
        self.host = host
        self.docker = TD.Docker(list(containers))

    def __call__(self, argv):
        return self.docker(argv) if argv[0] == "docker" else self.host(argv)

    @property
    def calls(self):
        return self.docker.calls + self.host.calls


def main_host(tmp_path, args, host=None, containers=(), answers=None, euid=0):
    host = host or FakeHost()
    run = Both(host, containers)
    fetch = TD.Fetch(host.answers if answers is None else answers)
    said: list = []
    out = tmp_path / "clockbot.yaml"
    H_euid = H._euid
    H._euid = lambda: euid
    try:
        code = I.main(["--install", "host", "--out", str(out), *args], run=run, fetch=fetch, read_file=host.read_file,
                      say=said.append)
    finally:
        H._euid = H_euid
    return code, (out.read_text(encoding="utf-8") if out.exists() else None), said, run, fetch


def test_no_compose_app_means_the_systemd_draft(tmp_path):
    code, text, said, run, fetch = main_host(tmp_path, [])
    assert code == 0 and 'platform: {kind: "systemd", unit: "notes-web.service"}' in text
    assert "filled in by hand" not in "\n".join(said) and "myapp" in text
    viability(tmp_path / "clockbot.yaml")
    assert [c[:2] for c in run.docker.calls] == [["docker", "ps"]]            # Docker was asked once, and nothing else


def test_a_compose_app_on_the_host_keeps_todays_read_even_when_systemd_has_units(tmp_path):
    code, text, said, run, fetch = main_host(tmp_path, [], containers=TD.load_fixture("notes"),
                                             answers={"http://127.0.0.1:8080/healthz": 200})
    assert code == 0 and 'project: "notes"' in text and "systemd" not in text
    assert run.host.calls == []                                               # the systemd host was not read


def test_unit_writes_exactly_the_named_units_and_does_not_ask_docker(tmp_path):
    code, text, said, run, fetch = main_host(tmp_path, ["--unit", "notes-web.service", "--unit", "ssh.service"],
                                             containers=TD.load_fixture("notes"))
    assert code == 0
    prof = viability(tmp_path / "clockbot.yaml")
    assert set(prof.services) == {"notes-web", "ssh"}
    assert run.docker.calls == []
    assert [c for c in run.host.calls if c[:2] == ["systemctl", "list-units"]] == []     # it reads the named ones only
    out = "\n".join(said)
    assert "ssh.service: named with --unit" in out and "the units you named" in out
    assert 'health: "http://127.0.0.1:3000/healthz"' in text


def test_unit_names_a_unit_that_is_not_running_and_it_is_written_without_a_health_ask(tmp_path):
    h = FakeHost()

    def run(argv):
        r = h(argv)
        if argv[:2] == ["systemctl", "show"]:
            r = (r[0], r[1].replace("ActiveState=active", "ActiveState=inactive"), "")
        return r
    fetch = TD.Fetch(h.answers)
    said: list = []
    out = tmp_path / "clockbot.yaml"
    code = I.main(["--install", "host", "--unit", "wiki_main.service", "--out", str(out)], run=run, fetch=fetch,
                  read_file=h.read_file, say=said.append)
    assert code == 0 and fetch.calls == []
    text = out.read_text(encoding="utf-8")
    assert "NOT RUNNING when init looked" in text and "it is not running now" in text
    viability(out)


@pytest.mark.parametrize("name,words", [("nosuch.service", "nosuch.service"), ("bad;name.service", "bad;name.service"),
                                        ("notes-web", "notes-web"), ("-x.service", "-x.service"),
                                        ("clockbot-opsapi.service", "clockbot-opsapi.service")])
def test_a_named_unit_that_is_not_loaded_or_breaks_the_unit_rule_refuses_with_exit_2(tmp_path, name, words):
    code, text, said, run, fetch = main_host(tmp_path, ["--unit", "notes-web.service", f"--unit={name}"])
    assert code == 2 and text is None
    assert len(said) == 1 and said[0].startswith("init: --unit ") and words in said[0]
    assert not (tmp_path / "clockbot.yaml").exists() and not (tmp_path / "clockbot.yaml.new").exists()
    assert fetch.calls == []
    shown = [c for c in run.host.calls if c[:2] == ["systemctl", "show"]]
    assert not [c for c in shown if name in c and not H.UNIT_RE.fullmatch(name)]      # a bad name never reaches argv


def test_the_refusal_for_a_unit_systemd_does_not_know_names_the_state(tmp_path):
    code, text, said, *_ = main_host(tmp_path, ["--unit", "nosuch.service"])
    assert code == 2 and "no loaded unit of that name (LoadState=not-found)" in said[0]


def test_a_secret_shaped_unit_name_is_refused_without_echoing_it(tmp_path):
    code, text, said, *_ = main_host(tmp_path, ["--unit", "tok-" + TOKEN + ".service"])
    assert code == 2 and TOKEN not in "\n".join(said) and "(that name)" in said[0]


def test_unit_belongs_to_the_host_install_and_not_with_app(tmp_path):
    said: list = []
    out = tmp_path / "clockbot.yaml"
    host = FakeHost()
    assert I.main(["--unit", "notes-web.service", "--out", str(out)], run=host, say=said.append) == 2
    assert "belongs to --install host" in said[0] and not out.exists()
    said.clear()
    assert I.main(["--install", "host", "--unit", "notes-web.service", "--app", "x", "--out", str(out)], run=host,
                  say=said.append) == 2
    assert "use one of them" in said[0] and not out.exists() and host.calls == []


def test_no_app_unit_writes_the_skeleton_with_both_reasons_and_exit_0(tmp_path):
    h = FakeHost(units=["ssh.service", "cron.service", "clockbot-opsapi.service"])
    code, text, said, run, fetch = main_host(tmp_path, [], host=h)
    out = "\n".join(said)
    assert code == 0 and "filled in by hand" in out
    assert "there is no Docker Compose app on this machine" in out
    assert "every running service comes from an OS package; name yours with --unit" in out
    assert "myapp" in text and "<- " in text
    viability(tmp_path / "clockbot.yaml")


def test_only_packaged_non_datastore_units_give_the_z34_reason(tmp_path):
    h = FakeHost(units=["ssh.service", "cron.service"])
    code, text, said, *_ = main_host(tmp_path, [], host=h)
    assert code == 0 and "every running service comes from an OS package; name yours with --unit" in "\n".join(said)
    assert 'unit: "myapp.service"' in text                                    # today's skeleton


def test_systemctl_that_is_missing_gives_the_skeleton_and_says_so(tmp_path):
    code, text, said, *_ = main_host(tmp_path, [], host=FakeHost(systemctl=False))
    out = "\n".join(said)
    assert code == 0 and "`systemctl` is not on this machine" in out and "filled in by hand" in out
    assert "init: " not in out


def test_the_host_branch_reads_the_systemd_host_only_with_read_only_commands(tmp_path):
    code, text, said, run, fetch = main_host(tmp_path, [])
    progs = {(c[0], c[1] if c[0] == "systemctl" else "") for c in run.calls}
    assert progs <= {("docker", ""), ("systemctl", "list-units"), ("systemctl", "show"), ("dpkg-query", ""), ("ss", "")}
    assert all(c[1] == "-S" for c in run.host.calls if c[0] == "dpkg-query")
    assert [c for c in run.host.calls if c[0] == "ss"] == [["ss", "-Hltnp"]]


def test_the_real_seams_are_swapped_in_for_the_host_read_and_an_injected_one_is_kept():
    r, f = H.seams(I.default_run, I.default_fetch)
    assert r is H.host_run and f is H.host_fetch
    mine = lambda argv: (0, "")      # noqa: E731
    r2, f2 = H.seams(mine, mine)
    assert r2 is mine and f2 is mine


def test_host_run_maps_a_missing_program_to_127_with_empty_output():
    assert H.host_run(["clockbot-no-such-program-xyz"]) == (127, "", "")


def test_the_fetch_for_ipv6_refuses_a_url_it_does_not_read():
    for bad in ("http://[::1]:8001", "http://[::1]:8001/a b", "https://[::1]:8001/", "http://::1:8001/", "http://[zz]:1/"):
        assert H._fetch_v6(bad, 0.2) is None


def test_the_fetch_for_ipv6_gets_a_status_from_a_loopback_server():
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(204 if self.path == "/ok" else 503)
            self.end_headers()

        def log_message(self, *a):
            pass

    class Server6(http.server.HTTPServer):
        address_family = socket.AF_INET6

    try:
        srv = Server6(("::1", 0), Handler)
    except OSError:
        pytest.skip("no IPv6 loopback on this machine")
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        port = srv.server_address[1]
        assert H.host_fetch(f"http://[::1]:{port}/ok", 2.0)[0] == 204
        assert H.host_fetch(f"http://[::1]:{port}/no", 2.0)[0] == 503
    finally:
        srv.shutdown()
        srv.server_close()


def test_init_host_imports_only_the_standard_library_the_rule_modules_and_init_docker():
    names = set()
    tree = ast.parse((REPO / "clockbot" / "setup" / "init_host.py").read_text(encoding="utf-8"))
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            names |= {a.name for a in n.names}
        elif isinstance(n, ast.ImportFrom):
            assert n.level == 0 and n.module
            names.add(n.module)
    others = {n for n in names if n.split(".")[0] not in sys.stdlib_module_names}
    # `clockbot.folderwrite` (detect-write) is the folder rule init and the `writable` reading share: standard library only
    assert others == {"clockbot.secretshape", "clockbot.folderwrite", "clockbot.setup"}, others


def test_the_real_script_with_no_systemctl_on_the_path_writes_the_skeleton(tmp_path):
    from tests.setup import test_init_host_skeleton as S
    r, work = S.init_cli(tmp_path, "--install", "host", "--out", "clockbot.yaml")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "`systemctl` is not on this machine" in r.stdout and "`docker ps` could not run (exit 127)" in r.stdout
    assert load_ok(work / "clockbot.yaml")


def load_ok(path):
    from clockbot.profile import load
    return bool(load(path).services)


def test_the_real_script_refuses_a_named_unit_it_cannot_ask_about(tmp_path):
    from tests.setup import test_init_host_skeleton as S
    r, work = S.init_cli(tmp_path, "--install", "host", "--unit", "notes-web.service", "--out", "clockbot.yaml")
    assert r.returncode == 2 and "systemctl show" in r.stdout and not (work / "clockbot.yaml").exists()


# ---- monitoring tools on the host ------------------------------------------------------------------------------
def tool_unit(name, port, pid, fragment="/etc/systemd/system/"):
    return {"name": name, "fragment": fragment + name, "owner": None, "pid": pid, "exec": "/usr/local/bin/tool",
            "restart": "always", "memory": "infinity", "listen": [f"0.0.0.0:{port}"]}


def test_an_alertmanager_unit_gives_the_commented_source_line_with_the_4_h_default_marked_as_not_read(tmp_path):
    h = FakeHost(units=["notes-web.service"], extra=[tool_unit("alertmanager.service", 9093, 9301),
                                                    tool_unit("grafana-server.service", 3001, 9302)])
    text, said, d, *_ = draft(tmp_path, host=h, answers={"http://127.0.0.1:3000/healthz": 200})
    out = "\n".join(said)
    assert "# alertmanager found as unit alertmanager.service" in text
    assert 'resolve_after_s: 14400' not in text.split("alerts:")[0]
    line = next(ln for ln in text.splitlines() if ln.startswith('#    - {id: "am"'))
    assert "resolve_after_s: 15300" in line and "NOT read from your config" in line
    assert '#    - {id: "grafana", kind: "grafana"' in text
    assert "resolve_after_s is 15300: init does not read an Alertmanager config on a host" in out
    assert "Alertmanager (service alertmanager.service): merge these three steps" in out
    prof = viability(tmp_path / "clockbot.yaml")
    assert [s.kind for s in prof.alerts.sources] == ["builtin"]            # the tools' sources stay commented out
    assert set(prof.services) >= {"alertmanager", "grafana-server"}


def test_an_app_prometheus_gives_the_block_and_the_kits_comes_first_when_both_run(tmp_path):
    h = FakeHost(units=["notes-web.service", "clockbot-kit-prometheus.service"],
                 extra=[tool_unit("prometheus.service", 9091, 9303)])
    text, said, d, *_ = draft(tmp_path, host=h, answers={})
    assert d.prom == ("clockbot-kit-prometheus.service", "127.0.0.1", 9090)
    assert d.prom_extra == ["prometheus.service"]
    assert '  url: "http://127.0.0.1:9090"   # from the unit clockbot-kit-prometheus.service' in text
    assert "another Prometheus is also running (unit prometheus.service)" in text
    prof = viability(tmp_path / "clockbot.yaml")
    assert prof.prometheus.url == "http://127.0.0.1:9090" and "prometheus" in prof.services
    h2 = FakeHost(units=["notes-web.service"], extra=[tool_unit("prometheus-node-exporter.service", 9100, 9304)])
    d2 = H.discover_host(h2, TD.Fetch({}), h2.read_file, euid=0)
    assert d2.prom is None and "prometheus-node-exporter.service" in d2.found.services      # an exporter is no Prometheus


def test_a_prometheus_without_a_known_address_is_a_comment_not_a_block(tmp_path):
    h = FakeHost(units=["notes-web.service", "clockbot-kit-prometheus.service"], root=False)
    text, said, d, *_ = draft(tmp_path, host=h, euid=1000)
    assert "prometheus:\n" not in text and "# Prometheus found as unit clockbot-kit-prometheus.service" in text
    viability(tmp_path / "clockbot.yaml")


def test_an_address_other_than_loopback_is_asked_as_it_is_and_named_in_the_url(tmp_path):
    u = tool_unit("lan-app.service", 8500, 9400)
    u["listen"] = ["10.0.0.5:8500", "[2001:db8::7]:8501"]
    h = FakeHost(units=[], extra=[u])
    text, said, d, host, fetch = draft(tmp_path, host=h, answers={"http://10.0.0.5:8500/health": 200})
    assert 'health: "http://10.0.0.5:8500/health"' in text
    assert d.info["lan-app"].addr == {8500: "10.0.0.5", 8501: "[2001:db8::7]"}
    viability(tmp_path / "clockbot.yaml")


def test_listen_address_rule():
    L = H.Listener
    la = H.listen_address
    assert la([L("0.0.0.0", 1), L("[::]".strip("[]"), 1)]) == "127.0.0.1"
    assert la([L("*", 1)]) == "127.0.0.1" and la([L("127.0.0.1", 1)]) == "127.0.0.1"
    assert la([L("::1", 1)]) == "[::1]" and la([L("::1", 1), L("127.0.0.1", 1)]) == "127.0.0.1"
    assert la([L("127.0.0.53", 1)]) == "127.0.0.53"
    assert la([L("::ffff:10.0.0.9", 1)]) == "10.0.0.9"
    assert la([L("fe80::1", 1, scoped=True)]) is None and la([]) is None
    assert la([L("not-an-address", 1)]) is None
