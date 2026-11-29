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
        assert not {"User", "WorkingDirectory", "EnvironmentFiles"} & set(props)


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


def test_rpm_failing_in_another_way_is_not_an_answer():
    run = Calls({"dpkg-query": (127, "", ""), "rpm": (1, "", "error: cannot open Packages database in /var/lib/rpm\n")})
    o = H.Owners(run)
    assert o.packaged("/etc/systemd/system/a.service") is False         # no tool answered: the path rule
    assert o.packaged("/lib/systemd/system/a.service") is True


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
        self.units = [u for u in data["units"] if u["name"] not in drop]
        self.units += list(extra or [])
        if units is not None:
            self.units = [u for u in self.units if u["name"] in units]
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
