"""`init --install host` finds each app unit's data folders and drafts one `writable` reading per folder (lane detect-write).

Everything the draft reads of the file system is a seam (`H.HostFs`): a fake tree, a fake user database, a fake mount
table. The drafted file is loaded with the real loader (tests only: init itself never imports it).

Each check names its known-bad ("Known-bad:") in its docstring.
"""
from __future__ import annotations

import re
import stat as st_mod
import subprocess
import sys
from types import SimpleNamespace

import pytest

from clockbot import folderwrite as fw
from clockbot.profile import load
from clockbot.setup import init_docker as I
from clockbot.setup import init_host as H
from tests.setup import test_init_host_discover as T
from tests.setup import test_init_host_front as F
from tests.setup.test_init_host_discover import FakeHost

RW = "36 1 8:1 / / rw,relatime shared:1 - ext4 /dev/sda1 rw,errors=remount-ro\n"
SITE = "https://www.example.com/"
MARK = re.compile(r"^#(?! \S)")


class Tree:
    """A fake file system: path -> (mode, uid, gid, kind). A folder's children are the paths one level under it."""

    def __init__(self, nodes: dict):
        self.nodes = {p: (n + ("dir",) if len(n) == 3 else n) for p, n in nodes.items()}

    def add(self, path, mode=0o755, uid=1001, gid=1001, kind="dir"):
        self.nodes[path] = (mode, uid, gid, kind)

    def node(self, path):
        if path not in self.nodes:
            raise FileNotFoundError(2, path)
        return self.nodes[path]


class FakeFs:
    """The `H.HostFs` seam on a `Tree`."""

    def __init__(self, tree: Tree, mounts=RW, users=None, vfs=None):
        self.tree = tree
        self.mounts = mounts
        self.users = users if users is not None else {"root": fw.Account(0, frozenset({0})),
                                                      "appsvc": fw.Account(1001, frozenset({1001})),
                                                      "clockbot-ops": fw.Account(990, frozenset({990}))}
        self.vfs = vfs or SimpleNamespace(f_blocks=1000, f_bavail=500, f_files=100, f_favail=50, f_flag=0)
        self.asked: list = []

    def add(self, path, mode=0o755, uid=1001, gid=1001, kind="dir"):
        self.tree.add(path, mode, uid, gid, kind)

    def _st(self, path, link=False):
        node = self.tree.node(path)
        mode, uid, gid, kind = node[0], node[1], node[2], node[3]
        kinds = {"dir": st_mod.S_IFDIR, "file": st_mod.S_IFREG, "link": st_mod.S_IFLNK if link else st_mod.S_IFDIR}
        return SimpleNamespace(st_mode=kinds[kind] | mode, st_uid=uid, st_gid=gid,
                               st_mtime=node[4] if len(node) > 4 else 0.0)

    def stat(self, path):
        self.asked.append(("stat", path))
        return self._st(path)

    def lstat(self, path):
        return self._st(path, link=True)

    def listdir(self, path):
        self.tree.node(path)
        base = path.rstrip("/") + "/"
        return sorted({p[len(base):].split("/")[0] for p in self.tree.nodes if p.startswith(base) and p != path})

    def statvfs(self, path):
        return self.vfs

    def realpath(self, path):
        return path

    def mountinfo(self):
        return self.mounts

    def account(self, user, group=None):
        return self.users.get(user)

    def names(self, uid, gid):
        return {0: "root", 1001: "appsvc"}.get(uid, str(uid)), {0: "root", 1001: "appsvc"}.get(gid, str(gid))


def base_tree() -> Tree:
    """/srv/app owned by appsvc with a content/images data folder, code folders and a hidden one."""
    t = Tree({"/": (0o755, 0, 0), "/srv": (0o755, 0, 0), "/var": (0o755, 0, 0), "/var/lib": (0o755, 0, 0),
              "/srv/app": (0o755, 1001, 1001), "/srv/app/content": (0o755, 1001, 1001),
              "/srv/app/content/images": (0o755, 1001, 1001), "/srv/app/content/themes": (0o755, 0, 0),
              "/srv/app/node_modules": (0o755, 1001, 1001), "/srv/app/.git": (0o755, 1001, 1001),
              "/srv/app/server.js": (0o644, 1001, 1001, "file")})
    return t


class WHost(FakeHost):
    """The fixture host whose `systemctl show` also answers User, Group, WorkingDirectory, StateDirectory, ReadWritePaths."""

    def show_block(self, name, props):
        text = super().show_block(name, props)
        u = self.by_name(name) or {}
        extra = {"User": u.get("user"), "Group": u.get("group"), "DynamicUser": u.get("dynamic"),
                 "WorkingDirectory": u.get("workdir"), "StateDirectory": u.get("statedir"),
                 "ReadWritePaths": u.get("rwpaths")}
        return text + "".join(f"{k}={v}\n" for k, v in extra.items() if k in props and v is not None)


def host_with(**notes_web) -> WHost:
    host = WHost()
    host.by_name("notes-web.service").update(notes_web)
    return host


@pytest.fixture
def fs(monkeypatch):
    """Put a fake file system behind `init`: the tests set `box[0]`."""
    box = [FakeFs(base_tree())]
    monkeypatch.setattr(H, "HostFs", lambda: box[0])
    return box


def draft(tmp_path, args, host, euid=0, **kw):
    code, text, said, ask = F.run_host(tmp_path, args, host=host, euid=euid, **kw)
    assert code == 0, said
    return text, "\n".join(said)


def writable_lines(text):
    return [ln for ln in text.split("\n") if "writable" in ln]


# ---- reading the properties ------------------------------------------------------------------------------------------------
def test_show_reads_the_user_the_group_and_the_folders_a_unit_names():
    [u] = H.parse_show("Id=a.service\nUser=appsvc\nGroup=www-data\nDynamicUser=no\nWorkingDirectory=!/srv/app\n"
                       "StateDirectory=app app/extra\nReadWritePaths=-/var/log/app /srv/data\n"
                       "EnvironmentFiles=/etc/default/x (ignore_errors=no)\n")
    assert (u.user, u.group, u.dynamic_user, u.work_dir) == ("appsvc", "www-data", False, "!/srv/app")
    assert (u.state_dirs, u.rw_paths) == (["app", "app/extra"], ["-/var/log/app", "/srv/data"])
    assert "EnvironmentFiles" not in repr(u) and "/etc/default" not in repr(u)


def test_the_systemd_spellings_of_a_path_are_cleaned():
    assert H._clean_path("!/srv/app") == "/srv/app" and H._clean_path("-/srv/app/") == "/srv/app"
    assert H._clean_path("~") is None and H._clean_path("relative") is None and H._clean_path("") is None


# ---- discovery -------------------------------------------------------------------------------------------------------------
def test_a_unit_with_a_user_and_a_working_folder_gets_the_writable_content_images_line(tmp_path, fs):
    """User=appsvc, WorkingDirectory=/srv/app with a writable content/images: its line is drafted ON. Known-bad: the
    properties not read (no line), or the folder judged by the setup user, who is root and can write anything."""
    text, said = draft(tmp_path, ["--unit", "notes-web.service"], host_with(user="appsvc", workdir="/srv/app"))
    line = ('  - {reading: "notes-web.writable_app_content_images", op: "==", value: 1}   # <- notes-web.service writes here as '
            "appsvc; this goes to 0 if it can no longer write")
    assert line in text.split("\n")
    assert '  "notes-web.writable_app_content_images": {writable: "/srv/app/content/images", user: "appsvc"}' in text
    assert "/srv/app/content/themes" not in text                       # root-owned: the unit's user cannot write it
    assert "node_modules" not in text and ".git" not in text and "server.js" not in text
    prof = T.viability(tmp_path / "clockbot.yaml")                     # the file loads, check exits 0
    r = prof.readings["notes-web.writable_app_content_images"]
    assert (r.kind, r.writable, r.user) == ("writable", "/srv/app/content/images", "appsvc")
    assert any(c.reading == "notes-web.writable_app_content_images" and c.value == 1 for c in prof.impact)


def test_every_folder_that_worked_is_drafted_the_most_specific_first(tmp_path, fs):
    text, _ = draft(tmp_path, ["--unit", "notes-web.service"], host_with(user="appsvc", workdir="/srv/app"))
    on = [ln for ln in text.split("\n") if ln.startswith('  "notes-web.writable_')]
    assert [re.search(r'writable: "([^"]+)"', ln).group(1) for ln in on] == ["/srv/app/content/images", "/srv/app/content"]


ROOTS = {"/": (0o755, 0, 0), "/srv": (0o755, 0, 0), "/var": (0o755, 0, 0), "/var/lib": (0o755, 0, 0), "/var/www": (0o755, 0, 0)}
OPS = fw.Account(990, frozenset({990}))


def test_only_data_folders_are_drafted_on_and_code_folders_go_to_the_commented_list():
    """The commonest host shapes (probe p2_shapes.py). Known-bad: every writable top-level folder of an app tree drafted
    ON (a deploy that drops or re-owns code would then page a healthy app)."""
    node = {"/srv/node": (0o755, 1001, 1001),
            **{f"/srv/node/{n}": (0o755, 1001, 1001) for n in ("config", "models", "public", "routes", "views", "uploads")}}
    got = H.find_data_folders(H.UnitProps(id="x.service", user="appsvc", work_dir="/srv/node"),
                              FakeFs(Tree({**ROOTS, **node})), OPS)
    assert got.paths == ["/srv/node/uploads"]                        # the only name that says "data lives here"
    assert got.maybe == ["/srv/node/config", "/srv/node/models", "/srv/node/public", "/srv/node/routes",
                         "/srv/node/views", "/srv/node"]             # may be code, not data: commented, never ON
    rails = {"/var/www/rails": (0o755, 1001, 1001),
             **{f"/var/www/rails/{n}": (0o755, 1001, 1001) for n in ("app", "config", "db", "public")},
             "/var/www/rails/storage": (0o755, 1001, 1001), "/var/www/rails/storage/ab": (0o755, 1001, 1001)}
    got2 = H.find_data_folders(H.UnitProps(id="x.service", user="appsvc", work_dir="/var/www/rails"),
                               FakeFs(Tree({**ROOTS, **rails})), OPS)
    assert got2.paths == ["/var/www/rails/storage/ab", "/var/www/rails/storage"]
    assert set(got2.maybe) == {"/var/www/rails", "/var/www/rails/app", "/var/www/rails/config",
                               "/var/www/rails/db", "/var/www/rails/public"}
    cap = {"/srv/app": (0o755, 1001, 1001), "/srv/app/releases": (0o755, 1001, 1001),
           "/srv/app/current": (0o755, 1001, 1001, "link"),
           **{f"/srv/app/current/{n}": (0o755, 1001, 1001) for n in ("app", "config", "db", "public")},
           "/srv/app/current/storage": (0o755, 1001, 1001, "link")}
    got3 = H.find_data_folders(H.UnitProps(id="x.service", user="appsvc", work_dir="/srv/app/current"),
                               FakeFs(Tree({**ROOTS, **cap})), OPS)
    assert got3.paths == []                                          # a code checkout through a release link: nothing says data
    assert set(got3.maybe) == {"/srv/app/current", "/srv/app/current/app", "/srv/app/current/config",
                               "/srv/app/current/db", "/srv/app/current/public"}
    wp = {"/var/www/wp": (0o755, 33, 33), **{f"/var/www/wp/wp-{n}": (0o755, 33, 33) for n in ("admin", "includes")},
          "/var/www/wp/wp-content": (0o755, 33, 33), "/var/www/wp/wp-content/uploads": (0o755, 33, 33),
          "/var/www/wp/wp-content/plugins": (0o755, 33, 33)}
    fsx = FakeFs(Tree({**ROOTS, **wp}),
                 users={"root": fw.Account(0, frozenset({0})), "www-data": fw.Account(33, frozenset({33}))})
    got4 = H.find_data_folders(H.UnitProps(id="x.service", user="www-data", work_dir="/var/www/wp"), fsx, OPS)
    assert got4.paths == []                                          # uploads is under wp-content, a name the rule does not know
    assert set(got4.maybe) == {"/var/www/wp", "/var/www/wp/wp-admin", "/var/www/wp/wp-content", "/var/www/wp/wp-includes"}


def test_a_deploy_that_drops_or_reowns_code_leaves_every_on_line_at_1():
    """The fault the ON rule exists for (probe p2_shapes.py's deploy loop): init drafted a code folder ON, the next
    deploy drops it or re-owns code to root. Known-bad: any ON folder that no longer reads 1 after that."""
    node = {"/srv/node": (0o755, 1001, 1001),
            **{f"/srv/node/{n}": (0o755, 1001, 1001) for n in ("config", "models", "public", "routes", "views", "uploads")}}
    fsx = FakeFs(Tree({**ROOTS, **node}))
    got = H.find_data_folders(H.UnitProps(id="x.service", user="appsvc", work_dir="/srv/node"), fsx, OPS)
    assert got.paths == ["/srv/node/uploads"]
    del fsx.tree.nodes["/srv/node/models"]                           # a deploy that drops a code folder
    fsx.tree.nodes["/srv/node/views"] = (0o755, 0, 0, "dir")         # a deploy that re-owns code to root (a hardening step)
    for path in got.paths:
        v = fw.judge(path, fsx.users["appsvc"], "appsvc", stat=fsx.stat, statvfs=fsx.statvfs, realpath=fsx.realpath,
                     mountinfo=fsx.mountinfo, names=fsx.names)
        assert v.state == fw.YES, (path, v.state, v.detail)


def test_working_folder_and_code_children_are_drafted_only_as_commented_maybes(tmp_path, fs):
    """The working folder and its plain children go into the file as a commented entry + impact line pair, with their
    own switch-on words; the summary says how many are ON and how many wait. Known-bad: the working folder ON, or a
    summary that keeps the maybes quiet."""
    text, said = draft(tmp_path, ["--unit", "notes-web.service"], host_with(user="appsvc", workdir="/srv/app"))
    lines = text.split("\n")
    on = [ln for ln in lines if ln.startswith('  "notes-web.writable_')]
    assert [re.search(r'writable: "([^"]+)"', ln).group(1) for ln in on] == ["/srv/app/content/images", "/srv/app/content"]
    maybes = [ln for ln in lines if ln.startswith('#  "notes-web.writable_')]
    assert len(maybes) == 1 and 'writable: "/srv/app", user: "appsvc"' in maybes[0]
    imp = [ln for ln in lines if ln.startswith('#  - {reading: "notes-web.writable_srv_app"')]
    assert len(imp) == 1 and "may be code, not data" in imp[0] and "delete the first character of this line (the #)" in imp[0]
    assert "2 `writable` reading(s) are ON" in said and "1 more folder(s)" in said
    T.viability(tmp_path / "clockbot.yaml")                          # as written it loads (the maybes are comments)


def test_a_folder_the_user_cannot_write_gets_no_line_and_one_note(tmp_path, fs):
    """A StateDirectory re-owned to root before Clockbot came. Known-bad: a line for it (it would be 0 from the start and
    page a healthy app)."""
    fs[0].tree.add("/var/lib/notes", 0o755, 0, 0)
    text, said = draft(tmp_path, ["--unit", "notes-web.service"],
                       host_with(user="appsvc", workdir="/srv/app", statedir="notes"))
    assert "/var/lib/notes" not in text
    notes = [ln for ln in said.split("\n") if "/var/lib/notes" in ln]
    assert len(notes) == 1 and "cannot write /var/lib/notes now" in notes[0]
    assert "appsvc" not in said                                        # LOW-1: no unit user name in the summary
    assert "/srv/app/content/images" in text                           # the others are still drafted


def test_a_working_folder_the_user_cannot_write_says_nothing_about_fixing_it(tmp_path, fs):
    """MED-1: a Django-shaped app: code root-owned, media owned by www-data. Known-bad: a "fix the folder" note for the
    working folder (it would tell a careful owner to make code writable; it is not a data folder of the unit)."""
    fs[0].tree.add("/srv/app", 0o755, 0, 0)
    fs[0].tree.add("/srv/app/content", 0o755, 33, 33)
    fs[0].tree.add("/srv/app/content/images", 0o755, 33, 33)
    fs[0].users["www-data"] = fw.Account(33, frozenset({33}))
    text, said = draft(tmp_path, ["--unit", "notes-web.service"],
                       host_with(user="www-data", workdir="/srv/app", statedir=None))
    assert "fix the folder" not in said and "cannot write /srv/app now" not in said
    assert 'writable: "/srv/app/content/images"' in text


def test_read_write_paths_and_state_directory_count_without_a_working_folder(tmp_path, fs):
    fs[0].add("/var/lib/notes", 0o755, 1001, 1001)
    fs[0].add("/srv/uploads", 0o755, 1001, 1001)
    text, _ = draft(tmp_path, ["--unit", "notes-web.service"],
                    host_with(user="appsvc", statedir="notes", rwpaths="-/srv/uploads /var/log"))
    assert 'writable: "/var/lib/notes"' in text and 'writable: "/srv/uploads"' in text
    assert 'writable: "/var/log"' not in text                           # a system folder is never a data folder
    T.viability(tmp_path / "clockbot.yaml")


def test_a_twelve_folder_tree_is_capped_at_eight_and_a_note_says_so(tmp_path, fs):
    """Known-bad: no cap (13 lines)."""
    fs[0].tree.nodes = {k: v for k, v in fs[0].tree.nodes.items() if not k.startswith("/srv/app/")}
    for i in range(12):
        fs[0].add(f"/srv/app/data{i:02d}", 0o755, 1001, 1001)
    text, said = draft(tmp_path, ["--unit", "notes-web.service"], host_with(user="appsvc", workdir="/srv/app"))
    drafted = [ln for ln in text.split("\n") if ln.lstrip().startswith("#") and 'writable: "/srv/app/data' in ln]
    assert len(drafted) == H.MAX_FOLDERS_PER_UNIT == 8                 # 8 entries, all commented (they may be code, not data)
    assert "5 more folder(s) were left out" in said and "to add one, copy the two lines" in said
    T.viability(tmp_path / "clockbot.yaml")


def test_the_cap_keeps_the_most_recently_changed_folder_of_a_level(tmp_path, fs):
    """LOW-6: when the cap cuts a level, the level's newest folder survives (a git-forge-style data folder with 15
    children, `repositories` the one changed last). Known-bad: alphabetical order (repositories cut by the cap)."""
    fs[0].tree.nodes = {k: v for k, v in fs[0].tree.nodes.items() if not k.startswith("/srv/app/")}
    fs[0].add("/var/lib/gitforge", 0o755, 1001, 1001)
    fs[0].add("/var/lib/gitforge/data", 0o755, 1001, 1001)
    for n in ("actions_artifacts", "actions_log", "attachments", "avatars", "avatars2", "custom", "hooks", "indexers",
              "lfs", "packages", "queues", "repo-avatars", "sessions", "tmp"):
        fs[0].tree.nodes[f"/var/lib/gitforge/data/{n}"] = (0o755, 1001, 1001, "dir", 0.0)
    fs[0].tree.nodes["/var/lib/gitforge/data/repositories"] = (0o755, 1001, 1001, "dir", 500.0)
    got = H.find_data_folders(H.UnitProps(id="x.service", user="appsvc", work_dir="/var/lib/gitforge"), fs[0], OPS)
    assert "/var/lib/gitforge/data/repositories" in got.paths
    assert len(got.paths) == H.MAX_FOLDERS_PER_UNIT


def test_the_depth_rule_looks_one_level_below_working_folder_children_and_the_named_parents_only(tmp_path, fs):
    for deeper in ("/srv/app/other", "/srv/app/other/deep", "/srv/app/content/images/2026"):
        fs[0].add(deeper, 0o755, 1001, 1001)
    for n in ("run", "sessions", "thumbnails"):                        # transient folders, never a data folder
        fs[0].add(f"/srv/app/{n}", 0o755, 1001, 1001)
    text, _ = draft(tmp_path, ["--unit", "notes-web.service"], host_with(user="appsvc", workdir="/srv/app"))
    assert 'writable: "/srv/app/other"' in text                        # a plain child: a commented maybe
    assert "/srv/app/other/deep" not in text and "/srv/app/content/images/2026" not in text
    assert '"notes-web.writable_app_run"' not in text and '"notes-web.writable_app_sessions"' not in text \
        and '"notes-web.writable_app_thumbnails"' not in text
    assert H.DATA_PARENT_NAMES == ("content", "data", "storage", "uploads", "media")
    assert {"run", "sessions", "thumbnails"} <= H.SKIP_SUBFOLDERS


def test_a_link_is_never_followed(tmp_path, fs):
    fs[0].add("/srv/app/shared", 0o777, 1001, 1001, "link")
    text, _ = draft(tmp_path, ["--unit", "notes-web.service"], host_with(user="appsvc", workdir="/srv/app"))
    assert "/srv/app/shared" not in text


def test_a_unit_with_no_user_runs_as_root_and_says_so_in_the_file(tmp_path, fs):
    text, _ = draft(tmp_path, ["--unit", "notes-web.service"], host_with(workdir="/srv/app"))
    assert 'user: "root"' in text and 'writes here as root' in text


def test_a_group_the_unit_sets_is_written_and_loads(tmp_path, fs):
    fs[0].users["www-data"] = fw.Account(33, frozenset({33}))
    text, _ = draft(tmp_path, ["--unit", "notes-web.service"], host_with(user="appsvc", group="www-data", workdir="/srv/app"))
    assert 'user: "appsvc", group: "www-data"}' in text
    assert T.viability(tmp_path / "clockbot.yaml").readings["notes-web.writable_app_content_images"].group == "www-data"


@pytest.mark.parametrize("props,why", [
    (dict(dynamic="yes", workdir="/srv/app"), "DynamicUser=yes"),
    (dict(user="nobody-here", workdir="/srv/app"), "no such user"),
    (dict(user="bad user", workdir="/srv/app"), "not a name the setup file takes"),
])
def test_a_unit_whose_user_cannot_be_named_gets_no_line_and_a_note(tmp_path, fs, props, why):
    text, said = draft(tmp_path, ["--unit", "notes-web.service"], host_with(**props))
    assert not writable_lines(text)
    assert any("no data folder lines are drafted" in ln and why in ln for ln in said.split("\n")), said
    T.viability(tmp_path / "clockbot.yaml")


def test_a_unit_that_names_no_folder_says_nothing(tmp_path, fs):
    """Known-bad: a note for every unit on a host where init cannot look up a user."""
    fs[0].users = {}
    text, said = draft(tmp_path, ["--unit", "notes-web.service"], host_with(user="appsvc"))
    before = said.split("Not watched (")[0]          # notice's Not watched list names the item on purpose
    assert "data folder" not in before and not writable_lines(text)


def test_a_datastore_from_a_package_is_not_an_app_unit(tmp_path, fs):
    host = WHost()
    host.by_name("postgresql@16-main.service").update({"user": "appsvc", "workdir": "/srv/app"})
    code, text, said, _ = F.run_host(tmp_path, [], host=host)
    assert code == 0 and "postgresql_16-main.writable" not in text


# ---- the ops API must be able to reach the folder ------------------------------------------------------------------------------
@pytest.mark.parametrize("folder", ["/home/svc/app", "/root/app"])
def test_a_folder_the_ops_unit_cannot_see_gets_no_line_and_a_note(tmp_path, fs, folder):
    """The ops API runs with ProtectHome=yes and PrivateTmp=yes. Known-bad: a line for it (the reading would be a 0 or
    missing on a healthy app)."""
    for p in {"/", "/home", "/root", "/tmp", "/run", "/run/user", "/run/user/1001", "/home/svc"} - set(fs[0].tree.nodes):
        fs[0].add(p, 0o755, 0, 0)
    fs[0].add(folder, 0o755, 1001, 1001)
    text, said = draft(tmp_path, ["--unit", "notes-web.service"], host_with(user="appsvc", workdir=folder))
    assert not writable_lines(text)
    assert "the ops API's user (clockbot-ops) cannot reach" in said


def test_a_folder_below_a_parent_the_ops_user_cannot_enter_gets_no_line(tmp_path, fs):
    """Known-bad: only the folder's own mode looked at (init runs as root, so access(2) would say yes)."""
    fs[0].add("/srv", 0o700, 0, 0)
    text, said = draft(tmp_path, ["--unit", "notes-web.service"], host_with(user="appsvc", workdir="/srv/app"))
    assert not writable_lines(text) and "cannot reach" in said


def test_a_working_folder_through_a_link_whose_target_the_ops_user_cannot_reach_gets_no_line(tmp_path, fs):
    """Capistrano: WorkingDirectory=/srv/app/current -> releases/1, and releases is 0750 for its own group only: at
    runtime the kernel walks through the link, so the ops API's user cannot reach the folder. Known-bad: the reach
    checked on the link's own path only (a line drafted that reads 0 "folder cannot be reached" 60 s after install)."""
    fs[0].add("/srv/app/releases", 0o750, 1001, 1001)
    fs[0].add("/srv/app/releases/1", 0o755, 1001, 1001)
    fs[0].add("/srv/app/current", 0o755, 1001, 1001, "link")
    fs[0].add("/srv/app/current/public", 0o755, 1001, 1001)
    fs[0].realpath = lambda p: p.replace("/srv/app/current", "/srv/app/releases/1")
    text, said = draft(tmp_path, ["--unit", "notes-web.service"], host_with(user="appsvc", workdir="/srv/app/current"))
    assert not writable_lines(text)
    assert "/srv/app/current" in said and "cannot reach" in said


def test_a_working_folder_through_a_link_into_a_hidden_tree_gets_no_line(tmp_path, fs):
    """/srv/app -> /home/deploy/app: every folder on both paths may be searched, but the ops unit runs with
    ProtectHome=yes, so the real folder is hidden from it. Known-bad: the hidden-tree check on the path as written only
    (an ON line that reads 0 "folder cannot be reached" on a healthy app)."""
    fs[0].add("/home", 0o755, 0, 0)
    fs[0].add("/home/deploy", 0o755, 1001, 1001)
    fs[0].add("/home/deploy/app", 0o755, 1001, 1001)
    fs[0].add("/home/deploy/app/content", 0o755, 1001, 1001)
    fs[0].add("/home/deploy/app/content/images", 0o755, 1001, 1001)
    fs[0].realpath = lambda p: p.replace("/srv/app", "/home/deploy/app", 1) if p == "/srv/app" or p.startswith("/srv/app/") else p
    text, said = draft(tmp_path, ["--unit", "notes-web.service"], host_with(user="appsvc", workdir="/srv/app"))
    assert not writable_lines(text)
    assert "cannot reach" in said


def test_the_ops_user_may_enter_through_its_group(tmp_path, fs):
    fs[0].add("/srv", 0o710, 0, 990)
    text, _ = draft(tmp_path, ["--unit", "notes-web.service"], host_with(user="appsvc", workdir="/srv/app"))
    assert 'writable: "/srv/app/content/images"' in text


def test_an_ops_user_that_is_not_installed_yet_is_judged_as_nobody(tmp_path, fs):
    del fs[0].users["clockbot-ops"]
    fs[0].add("/srv", 0o750, 0, 990)
    text, said = draft(tmp_path, ["--unit", "notes-web.service"], host_with(user="appsvc", workdir="/srv/app"))
    assert not writable_lines(text) and "cannot reach" in said


def test_a_folder_path_the_setup_file_would_refuse_gets_no_line(tmp_path, fs):
    """The same path checks as the log folders (L6). Known-bad: the name copied as found (a line that does not load)."""
    for p in ("/srv/my app", "/srv/" + "a" * 40, "/srv/has'quote"):
        fs[0].add(p, 0o755, 1001, 1001)
    text, _ = draft(tmp_path, ["--unit", "notes-web.service"],
                    host_with(user="appsvc", workdir="/srv", rwpaths="/srv/my\\x20app"))
    assert "my app" not in text and "has'quote" not in text and "/srv/" + "a" * 40 not in text
    assert H.safe_folder("/srv/app") and not H.safe_folder("/srv/a b") and not H.safe_folder("/srv/../etc")
    assert not H.safe_folder("/" + "x/" * 120 + "y")
    T.viability(tmp_path / "clockbot.yaml")


@pytest.mark.parametrize("folder", ["/tmp/app", "/run/user/1001/app", "/proc/self", "/sys/x", "/dev/shm", "/run/app"])
def test_a_folder_in_a_skipped_tree_is_never_a_candidate(tmp_path, fs, folder):
    """The brief's skip list: /proc, /sys, /dev, /run, /tmp. The folders above it can all be entered, so only the skip
    list keeps it out. Known-bad: a line for a folder there."""
    parts = folder.strip("/").split("/")
    for i in range(1, len(parts)):
        if "/" + "/".join(parts[:i]) not in fs[0].tree.nodes:
            fs[0].add("/" + "/".join(parts[:i]), 0o755, 0, 0)
    fs[0].add(folder, 0o755, 1001, 1001)
    text, _ = draft(tmp_path, ["--unit", "notes-web.service"], host_with(user="appsvc", workdir=folder))
    assert not writable_lines(text)


# ---- where the lines go ------------------------------------------------------------------------------------------------------------
def test_the_readings_block_is_one_real_key_and_the_front_door_block_stays_switchable(tmp_path, fs):
    """No --front-door: the commented front block's `#readings:` gives way to the real `readings:` key (the file never has
    the key twice), the note says two commented lines are left, and switching those on by the note's own words loads with
    both readings. Known-bad: `readings:` twice (the loader refuses the duplicate key), or the note still counting 3."""
    text, said = draft(tmp_path, ["--unit", "notes-web.service"], host_with(user="appsvc", workdir="/srv/app"))
    lines = text.split("\n")
    assert lines.count("readings:") == 1 and "#readings:" not in lines
    note = next(ln for ln in lines if "lines below this one" in ln)
    assert "each of the 2 commented lines below this one (the `readings:` line between them and the folder lines init put under it are init's: leave them)" in note
    assert "readings.front_door: a commented block of 2 lines" in said                    # the summary counts the same
    marked = [i for i, ln in enumerate(lines) if MARK.match(ln) and "front_door" in ln]
    assert [lines[i][:20] for i in marked] == ["#  - {reading: front", "#  front_door: {prob"]
    for i in marked:
        lines[i] = lines[i][1:]                                                  # the first character, nothing else
    edited = tmp_path / "on.yaml"
    edited.write_text("\n".join(lines).replace("https://<your site>/", SITE), encoding="utf-8", newline="\n")
    prof = load(edited)
    assert "front_door" in prof.readings and "notes-web.writable_app_content_images" in prof.readings
    assert any(c.reading == "front_door" for c in prof.impact)


def test_with_a_front_door_the_entries_sit_under_its_real_readings_key(tmp_path, fs):
    text, _ = draft(tmp_path, ["--unit", "notes-web.service", "--front-door", SITE],
                    host_with(user="appsvc", workdir="/srv/app"))
    lines = text.split("\n")
    assert lines.count("readings:") == 1
    i = lines.index("readings:")
    assert lines[i + 1].startswith('  "notes-web.writable_') and any(ln.startswith("  front_door:") for ln in lines)
    prof = T.viability(tmp_path / "clockbot.yaml")
    assert "front_door" in prof.readings and sum(r.kind == "writable" for r in prof.readings.values()) == 2
    assert any(ln.startswith('#  "notes-web.writable_srv_app"') for ln in lines)  # the working folder waits, commented


def test_with_two_services_the_lines_wait_as_long_as_the_front_door_does(tmp_path, fs):
    """L2: the same for_s rule as the disk lines. Known-bad: no for_s with 2 services (check warns on the app-wide line)."""
    fs[0].add("/srv/api", 0o755, 1001, 1001)
    host = host_with(user="appsvc", workdir="/srv/app")
    host.by_name("acme-api@1.service").update({"user": "appsvc", "workdir": "/srv/api"})
    text, _ = draft(tmp_path, ["--unit", "notes-web.service", "--unit", "acme-api@1.service"], host)
    on = [ln for ln in text.split("\n") if ln.startswith('  - {reading: "') and ".writable_" in ln]
    assert len(on) == 2 and all(", for_s: 120}" in ln for ln in on), on            # notes-web's two data folders
    maybe = [ln for ln in text.split("\n") if ln.startswith('#  - {reading: "') and ".writable_" in ln]
    assert len(maybe) == 2 and all(", for_s: 120}" in ln and "may be code" in ln for ln in maybe), maybe   # both working folders
    prof = T.viability(tmp_path / "clockbot.yaml")
    assert all(c.for_s == 120 for c in prof.impact if ".writable_" in c.reading)


def test_a_file_with_no_real_impact_list_gets_the_lines_commented_and_a_summary_item(tmp_path, fs):
    """H1: a writable line goes ON only into an existing real impact list. No health URL and no --front-door: the list is
    not there, so the lines are commented and say how to switch them on. Known-bad: a real `impact:` made just for them
    (a stopped service would then read as fine)."""
    text, said = draft(tmp_path, ["--unit", "notes-web.service"], host_with(user="appsvc", workdir="/srv/app"), answers={})
    lines = text.split("\n")
    assert not any(ln.startswith("impact:") for ln in lines) and not any(ln.startswith("readings:") for ln in lines)
    assert all(ln.startswith("#") for ln in writable_lines(text) if "reading" in ln or "writable:" in ln)
    assert "data folders: 3 `writable` reading(s) are commented, because the file has no real impact: list" in said
    T.viability(tmp_path / "clockbot.yaml")                             # as written it loads
    # switch them on by deleting the first character of the writable lines and of the `#impact:` / `#readings:` lines
    on = []
    for ln in lines:
        if ln in ("#impact:", "#readings:") or (ln.startswith("#") and ("writable" in ln) and MARK.match(ln)):
            ln = ln[1:]
        on.append(ln)
    edited = tmp_path / "on.yaml"
    edited.write_text("\n".join(on), encoding="utf-8", newline="\n")
    prof = load(edited)
    assert sum(r.kind == "writable" for r in prof.readings.values()) == 3
    assert [c.reading for c in prof.impact if ".writable_" in c.reading]


def test_a_disk_line_is_commented_for_a_filesystem_no_other_disk_line_covers(tmp_path, fs):
    """One commented disk line per filesystem (by mount point), none when a log folder's line already covers it.
    Known-bad: a disk line per data folder (three of them for one filesystem)."""
    fs[0].mounts = RW + "40 36 8:2 / /srv rw shared:2 - ext4 /dev/sdb1 rw\n"
    text, _ = draft(tmp_path, ["--unit", "notes-web.service"], host_with(user="appsvc", workdir="/srv/app"))
    disks = [ln for ln in text.split("\n") if 'disk./srv/' in ln]
    assert len(disks) == 1 and disks[0].startswith("#  - {reading: \"disk./srv/app/content/images.used_ratio\"")
    assert "delete the first character of this line (the #)" in disks[0]
    T.viability(tmp_path / "clockbot.yaml")
    # the notes-web unit's log folder (/var/log/notes-web) is on `/`: a data folder on `/` is covered by it
    fs[0].mounts = RW
    text2, _ = draft(tmp_path, ["--unit", "notes-web.service"], host_with(user="appsvc", workdir="/srv/app"),
                     name="second.yaml")
    assert not [ln for ln in text2.split("\n") if "disk./srv/" in ln]


# ---- standard library only ----------------------------------------------------------------------------------------------------------
def test_the_data_folder_code_runs_with_pydantic_and_yaml_blocked(tmp_path):
    """init imports no loader, pydantic or PyYAML. Known-bad: the rule module importing from clockbot.readings (its package
    imports pydantic): this script then fails to import."""
    script = tmp_path / "blocked.py"
    script.write_text(
        "import sys\nsys.modules['pydantic'] = None\nsys.modules['yaml'] = None\nsys.path.insert(0, sys.argv[1])\n"
        "from clockbot.setup import init_host as H\nimport clockbot.folderwrite as FW\n"
        "p = H.UnitProps(user='u', work_dir='/srv/app')\n"
        "class Fs(H.HostFs):\n"
        "    def stat(self, p): return type('S', (), dict(st_mode=0o40755, st_uid=0, st_gid=0))\n"
        "    def statvfs(self, p): return type('V', (), dict(f_blocks=9, f_bavail=9, f_files=9, f_favail=9))\n"
        "    def account(self, u, g=None): return FW.Account(5, frozenset({5}))\n"
        "    def mountinfo(self): return ''\n"
        "got = H.find_data_folders(p, Fs(), FW.Account(-1, frozenset()))\n"
        "assert got.paths == [] and got.not_writable == [], got\n"
        "assert 'pydantic' not in sys.modules or sys.modules['pydantic'] is None\n"
        "print('ok')\n", encoding="utf-8")
    from tests.setup.test_init_docker import REPO
    r = subprocess.run([sys.executable, "-I", str(script), str(REPO)], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and r.stdout.strip() == "ok", r.stderr


# ---- the Docker install ------------------------------------------------------------------------------------------------------------
def test_the_docker_install_writes_no_writable_line_and_says_how_to_look_by_hand():
    note = I.writable_docker_note("docker")
    assert len(note) == 1 and "no `writable` readings are written for a Docker app" in note[0]
    assert "docker exec" in note[0] and "new privilege" in note[0] and "test -w" in note[0]
    assert I.writable_docker_note("host") == []


def test_a_docker_draft_summary_carries_the_note_and_the_file_has_no_writable_line(tmp_path):
    from tests.setup import test_init_docker as TD
    code, text, said, *_ = TD.run_init(tmp_path, TD.load_fixture("notes"), TD.Fetch({"http://127.0.0.1:8080/healthz": 200}))
    assert code == 0 and "writable" not in text.replace("writable by", "")
    assert "Data folders: no `writable` readings are written for a Docker app" in " ".join(said)


def test_a_named_path_that_is_gone_or_no_folder_gets_no_note(tmp_path, fs):
    """ReadWritePaths may name a socket, a file or a path that does not exist yet (`-`). That says nothing about writing.
    Known-bad: a "cannot write" note for each."""
    fs[0].add("/srv/app.sock", 0o755, 1001, 1001, "file")
    text, said = draft(tmp_path, ["--unit", "notes-web.service"],
                       host_with(user="appsvc", workdir="/srv/app", rwpaths="-/srv/app.sock -/srv/not-there"))
    assert "cannot write" not in said and "app.sock" not in text and "not-there" not in text
    assert 'writable: "/srv/app/content/images"' in text


def test_the_unwritable_folder_note_says_why_there_is_no_line(tmp_path, fs):
    fs[0].add("/var/lib/notes", 0o755, 0, 0)
    _text, said = draft(tmp_path, ["--unit", "notes-web.service"], host_with(user="appsvc", statedir="notes"))
    assert "a line that starts at 0 would page at once; fix the folder, then run init again" in said


def test_a_full_disk_or_a_read_only_mount_at_setup_is_a_folder_that_does_not_work(tmp_path, fs):
    """Known-bad: a folder on a full disk or a read-only superblock drafted (it would be 0 from the start). MED-1: the
    working folder is not a data folder, so no "fix the folder" note for it; a folder the unit names keeps its note."""
    fs[0].vfs = SimpleNamespace(f_blocks=1000, f_bavail=0, f_files=100, f_favail=50, f_flag=0)
    text, said = draft(tmp_path, ["--unit", "notes-web.service"], host_with(user="appsvc", workdir="/srv/app"))
    assert not writable_lines(text) and "cannot write /srv/app now" not in said
    fs[0].add("/var/lib/notes", 0o755, 0, 0)                  # the StateDirectory exists: a full disk is a writing fault
    text2, said2 = draft(tmp_path, ["--unit", "notes-web.service"],
                         host_with(user="appsvc", workdir="/srv/app", statedir="notes"), name="second.yaml")
    assert not writable_lines(text2) and "cannot write /var/lib/notes now" in said2
    fs[0].vfs = SimpleNamespace(f_blocks=1000, f_bavail=500, f_files=100, f_favail=50, f_flag=0)
    fs[0].mounts = "36 1 8:1 / / rw,relatime shared:1 - ext4 /dev/sda1 ro\n"       # the superblock says ro (LOW-2)
    text3, _ = draft(tmp_path, ["--unit", "notes-web.service"], host_with(user="appsvc", workdir="/srv/app"),
                     name="third.yaml")
    assert not writable_lines(text3)


@pytest.mark.skipif(not sys.platform.startswith("linux") or not hasattr(__import__("os"), "geteuid"),
                    reason="Linux only: real modes, a real user database, real stat and statvfs")
def test_real_folders_on_a_real_linux_host(tmp_path, monkeypatch):
    """The real `HostFs` on a temp tree, as the user running the test: a writable data folder is found, a chmod 555 one is
    not. (The skip trees are lifted: a temp folder lives under /tmp.) Known-bad: the same tree judged by mode bits of the
    wrong class (the read-only folder drafted)."""
    import os
    if os.geteuid() == 0:
        pytest.skip("root may write any folder")
    monkeypatch.setattr(H, "SKIP_TREES", ())
    monkeypatch.setattr(H, "NO_OPS_TREES", ())
    app = tmp_path / "app"
    for sub in ("content/images", "content/themes", "cache2"):
        (app / sub).mkdir(parents=True)
    os.chmod(app / "content" / "themes", 0o555)
    try:
        ops = fw.Account(os.geteuid(), frozenset({os.getegid()}))      # the same user: it can enter every folder above
        got = H.find_data_folders(H.UnitProps(user=str(os.geteuid()), work_dir=str(app)), H.HostFs(), ops)
    finally:
        os.chmod(app / "content" / "themes", 0o755)
    assert str(app / "content" / "images") in got.paths
    assert str(app / "cache2") in got.maybe                    # a working-folder child: may be code, drafted commented (fix 1)
    assert str(app / "content" / "themes") not in got.paths + got.maybe


# ---- the two hook functions the merge train plugs in ----------------------------------------------------------------------------------
def a_draft(fs, **props):
    host = host_with(**props)
    hr = H.read_host(host, host.read_file, ["notes-web.service"], euid=0)
    d = H.choose(hr, named=True)
    H.find_all_data_folders(d)
    return d


def test_the_impact_hook_returns_lines_and_never_assembles_the_block(fs):
    """`writable_impact_lines(d, for_s, has_impact)` is the one function the impact block calls. With a real list the
    folder lines are ON and the disk lines commented; with none, raw lines (the caller comments them). Known-bad: a hook
    that returns the `impact:` header or ON lines when there is no real list (H1)."""
    fs[0].mounts = RW + "40 36 8:2 / /srv rw shared:2 - ext4 /dev/sdb1 rw\n"
    d = a_draft(fs, user="appsvc", workdir="/srv/app")
    on = H.writable_impact_lines(d, None, True)
    assert len(on) == 4
    assert all(ln.startswith('  - {reading: "notes-web.writable_') for ln in on[:2])       # ON: the data folders
    assert on[2].startswith('#  - {reading: "notes-web.writable_srv_app"') and "may be code" in on[2]
    assert on[3].startswith('#  - {reading: "disk./srv/app/content/images.used_ratio"')
    assert not any(ln.startswith("impact:") for ln in on)
    off = H.writable_impact_lines(d, 120, False)
    assert len(off) == 4 and all("delete the first character of this line (the #)" in ln for ln in off)
    assert all(", for_s: 120}" in ln for ln in off[:3])
    assert not any(ln.startswith("#") for ln in off)


def test_a_broken_data_folder_discovery_becomes_one_note_and_init_goes_on(tmp_path, fs, monkeypatch):
    """LOW-7. Known-bad: any exception in the data-folder block stops init (no setup file at all)."""
    def boom(d, fs=None):
        raise RuntimeError("no idea")
    monkeypatch.setattr(H, "find_all_data_folders", boom)
    text, said = draft(tmp_path, ["--unit", "notes-web.service"], host_with(user="appsvc", workdir="/srv/app"))
    assert "data-folder discovery failed (RuntimeError): no writable lines drafted" in said
    assert not writable_lines(text)
    T.viability(tmp_path / "clockbot.yaml")


def test_the_readings_hook_puts_the_entries_in_a_real_key_even_when_the_front_block_has_another_shape(fs):
    d = a_draft(fs, user="appsvc", workdir="/srv/app")
    out = H.writable_readings_lines(d, ["# some other front block", "#  - {reading: front_door}"], None, True)
    assert out[2] == "readings:" and len(out) == 2 + 1 + 3                 # 2 ON entries, the readings: key, 1 commented maybe
    assert out[3].startswith('  "notes-web.writable_') and out[4].startswith('  "notes-web.writable_')
    assert out[5].startswith('#  "notes-web.writable_')
    none = H.writable_readings_lines(d, ["# x"], None, False)
    assert not any(ln.startswith("readings:") for ln in none) and any(ln.startswith('#  "notes-web.writable_') for ln in none)
    assert len(none) == 1 + 1 + 1 + 3                                      # #x, the note, the commented readings: key, 3 entries


def test_writable_on_ids_lists_the_on_readings_and_nothing_when_none_are(fs):
    """The merge train's helper: the ids of the `writable` readings that are ON in the drafted file (detect-notice's
    Not-watched list stays quiet about them). Known-bad: AttributeError (no helper), or ids handed out when the file
    has no real impact list (there every writable line is commented: nothing is ON)."""
    d = a_draft(fs, user="appsvc", workdir="/srv/app")
    assert H.writable_on_ids(d) == ()                                      # not rendered yet: nothing decided
    for s in d.found.services.values():
        s.health_url = "http://127.0.0.1:8000/healthz"                     # a real impact list exists
    text = H.render(d)
    ids = H.writable_on_ids(d)
    assert ids == ("notes-web.writable_app_content_images", "notes-web.writable_srv_app_content")
    lines = text.split("\n")
    assert all(any(f'  "{rid}":' in ln for ln in lines) for rid in ids)    # they are ON in the file
    d2 = a_draft(fs, user="appsvc", workdir="/srv/app")
    H.render(d2)                                                           # no health URL: every writable line is commented
    assert H.writable_on_ids(d2) == ()
