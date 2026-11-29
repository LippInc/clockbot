"""`python tools/setup.py kit`: an owner with no monitoring can get the kit's files.

No Docker here: `shutil.which` answers None in every test but the ones that fake Compose's reading, so nothing starts and
no `docker compose config` runs. The loader tests use the real loader on the lines the command prints.
"""
from __future__ import annotations

import hashlib
import pathlib
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from clockbot.kit import EBPF_RED_LINE, kit_files, verify_compose
from clockbot.profile import ProfileError, load
from clockbot.setup import kit as K

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
TOOL = REPO / "tools" / "setup.py"
NAMES = ("compose.yml", "prometheus.yml", "clockbot-join.yml")


@pytest.fixture(autouse=True)
def no_docker(monkeypatch):
    monkeypatch.setattr(K.shutil, "which", lambda *_a, **_k: None)


class Said:
    def __init__(self):
        self.lines: list[str] = []

    def __call__(self, line=""):
        self.lines.append(line)

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


def run(args, root=None):
    said = Said()
    code = K.main([str(a) for a in args], say=said, root=root or REPO)
    return code, said.text


def digest(folder: Path) -> dict[str, str]:
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(folder.iterdir())} if folder.exists() else {}


def printed_lines(text: str) -> tuple[str, str]:
    prom = re.search(r"^\s*at the top level:\s+(prometheus: .+)$", text, re.M).group(1)
    disks = re.search(r'^\s*- \{id: "builtin", kind: "builtin", rules: "on", (disks: \[.+\])\}$', text, re.M).group(1)
    return prom, disks


# ---- the dry run and --write ----------------------------------------------------------------------------
def test_dry_run_writes_nothing_and_says_so(tmp_path):
    folder = tmp_path / "kit"
    code, out = run([folder])
    assert code == 0, out
    assert not folder.exists()
    assert "Dry run: nothing was written" in out
    for name in NAMES:
        assert any(ln.startswith("Would write ") and ln.endswith(name) for ln in out.splitlines()), name
    assert "Add --write" in out


def test_write_writes_exactly_the_generators_files_and_verify_is_clean(tmp_path):
    folder = tmp_path / "kit"
    code, out = run([folder, "--write"])
    assert code == 0, out
    expected = kit_files()
    assert {p.name for p in folder.iterdir()} == set(NAMES)
    for name, text in expected.items():
        assert (folder / name).read_text(encoding="utf-8") == text
    assert verify_compose((folder / "compose.yml").read_text(encoding="utf-8")).clean
    assert "verify: the written compose.yml holds to the kit's three choices (clean)" in out


def test_write_is_repeatable_and_leaves_the_files_alone(tmp_path):
    folder = tmp_path / "kit"
    assert run([folder, "--write"])[0] == 0
    before = digest(folder)
    mtimes = {p.name: p.stat().st_mtime_ns for p in folder.iterdir()}
    code, out = run([folder, "--write"])
    assert code == 0, out
    assert digest(folder) == before
    assert {p.name: p.stat().st_mtime_ns for p in folder.iterdir()} == mtimes
    assert out.count("is already what this command writes") == 3


def test_a_file_with_windows_line_endings_is_not_a_change(tmp_path):
    folder = tmp_path / "kit"
    assert run([folder, "--write"])[0] == 0
    p = folder / "prometheus.yml"
    p.write_bytes(p.read_bytes().replace(b"\n", b"\r\n"))
    code, out = run([folder, "--write"])
    assert code == 0, out
    assert b"\r\n" in p.read_bytes()          # left as it was


# ---- never overwrite a file the owner changed (known-bad: red if it is overwritten) -------------------------
@pytest.mark.parametrize("flags", [["--write"], []])
def test_a_changed_file_is_never_overwritten_and_nothing_else_is_written(tmp_path, flags):
    folder = tmp_path / "kit"
    folder.mkdir()
    mine = "# my own edit\nname: clockbot-kit\nservices: {}\n"
    (folder / "compose.yml").write_text(mine, encoding="utf-8")
    code, out = run([folder, *flags])
    assert code == 1, out
    assert (folder / "compose.yml").read_text(encoding="utf-8") == mine
    assert [p.name for p in folder.iterdir()] == ["compose.yml"], "the other files must not appear while one differs"
    assert "never overwrites a file that differs" in out
    assert "--- compose.yml (what is there)" in out and "+++ compose.yml (what this command writes)" in out
    assert "Nothing was written" in out


def test_the_difference_shown_names_the_changed_line(tmp_path):
    folder = tmp_path / "kit"
    assert run([folder, "--write"])[0] == 0
    p = folder / "prometheus.yml"
    p.write_text(p.read_text(encoding="utf-8").replace("15s", "99s"), encoding="utf-8")
    code, out = run([folder, "--write"])
    assert code == 1
    assert "-  scrape_interval: 99s" in out and "+  scrape_interval: 15s" in out
    assert "99s" in p.read_text(encoding="utf-8")


def test_a_changed_compose_says_whether_verify_still_holds_it(tmp_path):
    folder = tmp_path / "kit"
    assert run([folder, "--write"])[0] == 0
    p = folder / "compose.yml"
    good_edit = p.read_text(encoding="utf-8") + "# a note of mine\n"
    p.write_text(good_edit, encoding="utf-8")
    _, out = run([folder, "--write"])
    assert "passes verify" in out
    bad_edit = good_edit.replace("read_only: true", "read_only: false", 1)
    p.write_text(bad_edit, encoding="utf-8")
    code, out = run([folder, "--write"])
    assert code == 1 and "refused by verify" in out and "differs_from_generated" in out
    assert p.read_text(encoding="utf-8") == bad_edit


def test_a_hand_edited_compose_shows_the_difference_and_how_to_get_the_generated_version_back(tmp_path):
    folder = tmp_path / "kit"
    assert run([folder, "--write", "--ebpf", "--open-ports", "80,443"])[0] == 0
    p = folder / "compose.yml"
    edited = p.read_text(encoding="utf-8").replace("  obi:\n", '  obi:\n    user: "0:0"\n')
    p.write_text(edited, encoding="utf-8")
    code, out = run([folder, "--write", "--ebpf", "--open-ports", "80,443"])
    assert code == 1
    assert "services.obi.user" in out and "differs_from_generated" in out   # the difference, named
    assert "delete the generated files and run this again" in out          # how to get the generated version back
    assert p.read_text(encoding="utf-8") == edited                          # never overwritten


def test_a_folder_in_the_place_of_a_file_is_refused(tmp_path):
    folder = tmp_path / "kit"
    (folder / "compose.yml").mkdir(parents=True)
    code, out = run([folder, "--write"])
    assert code == 2
    assert (folder / "compose.yml").is_dir() and [p.name for p in folder.iterdir()] == ["compose.yml"]


def test_the_folder_may_not_be_a_file(tmp_path, capsys):
    f = tmp_path / "kit"
    f.write_text("x", encoding="utf-8")
    assert run([f, "--write"])[0] == 2
    assert f.read_text(encoding="utf-8") == "x"
    assert "not a folder" in capsys.readouterr().err


# ---- the eBPF tier is off unless asked (known-bad: red if the default turns it on) -----------------------------
def test_ebpf_is_off_by_default_everywhere(tmp_path):
    folder = tmp_path / "kit"
    code, out = run([folder, "--write"])
    assert code == 0
    compose = (folder / "compose.yml").read_text(encoding="utf-8")
    doc = yaml.safe_load(compose)                  # the header comments name obi; the services are what counts
    assert "obi" not in doc["services"]
    assert not any(k in svc for svc in doc["services"].values() for k in ("cap_add", "profiles", "environment"))
    assert "job_name: obi" not in (folder / "prometheus.yml").read_text(encoding="utf-8")
    assert "--profile ebpf" not in out.split("To remove")[0]
    assert EBPF_RED_LINE not in out and "RED LINE" not in out
    assert set(doc["services"]) == {"prometheus", "node-exporter"}


def test_ebpf_when_asked_adds_obi_the_profile_and_the_red_line(tmp_path):
    folder = tmp_path / "kit"
    code, out = run([folder, "--write", "--ebpf", "--open-ports", "80,443"])
    assert code == 0, out
    compose = (folder / "compose.yml").read_text(encoding="utf-8")
    doc = yaml.safe_load(compose)
    assert set(doc["services"]) == {"prometheus", "node-exporter", "obi"}
    assert doc["services"]["obi"]["profiles"] == ["ebpf"]
    assert doc["services"]["obi"]["environment"]["OTEL_EBPF_OPEN_PORT"] == "80,443"
    assert "job_name: obi" in (folder / "prometheus.yml").read_text(encoding="utf-8")
    assert f"RED LINE: {EBPF_RED_LINE}" in out
    assert "--profile ebpf up -d" in out
    assert verify_compose(compose).clean


@pytest.mark.parametrize("args, said", [
    (["--ebpf"], "--ebpf needs --open-ports"),
    (["--open-ports", "80"], "add --ebpf, or drop --open-ports"),
    (["--ebpf", "--open-ports", "0"], "open port '0'"),
    (["--ebpf", "--open-ports", "70000"], "open port '70000'"),
    (["--ebpf", "--open-ports", "80,,443"], "open port ''"),
    (["--ebpf", "--open-ports", "80,80"], "listed twice"),
    (["--ebpf", "--open-ports", "http"], "open port 'http'"),
    (["--disk", "data"], "starts with /"),
    (["--disk", "C:/data"], "starts with /"),
    (["--disk", "/a:b"], "colon"),
    (["--disk", "/a/../b"], "normal form"),
    (["--project", "Bad Name"], "not a Compose project name"),
    (["--project=-x"], "not a Compose project name"),
    (["--nope"], "unrecognized arguments"),
])
def test_input_the_kit_cannot_take_is_refused_by_name_and_writes_nothing(tmp_path, capsys, args, said):
    folder = tmp_path / "kit"
    code, out = run([folder, "--write", *args])
    assert code == 2, out
    assert said in capsys.readouterr().err
    assert not folder.exists()


# ---- the lines for clockbot.yaml load in the real loader -------------------------------------------------------
SKELETON = (
    "version: 1\n"
    'app: {{name: t, description: "Stand-in."}}\n'
    "services:\n"
    '  web: {{platform: {{kind: docker, project: t, service: web}}, health: "http://web:8000/healthz"}}\n'
    "{prom}\n"
    "alerts: {{sources: [{{id: builtin, kind: builtin, rules: on, {disks}}}]}}\n"
)


def load_printed(tmp_path, out: str):
    prom, disks = printed_lines(out)
    f = tmp_path / "owner.yaml"
    f.write_text(SKELETON.format(prom=prom, disks=disks), encoding="utf-8", newline="\n")
    return load(f)


def test_the_printed_lines_load_and_say_what_the_kit_gives(tmp_path):
    code, out = run([tmp_path / "kit"])
    assert code == 0
    p = load_printed(tmp_path, out)
    assert p.prometheus.url == "http://clockbot-kit-prometheus-1:9090"
    builtin = next(s for s in p.alerts.sources if s.kind == "builtin")
    assert [(d.path, d.from_) for d in builtin.disks] == [("/", "kit")]


def test_the_printed_lines_carry_the_disks_asked_for(tmp_path):
    code, out = run([tmp_path / "kit", "--disk", "/data", "--disk", "/var/lib/db", "--disk", "/data"])
    assert code == 0, out
    p = load_printed(tmp_path, out)
    builtin = next(s for s in p.alerts.sources if s.kind == "builtin")
    assert [(d.path, d.from_) for d in builtin.disks] == [("/", "kit"), ("/data", "kit"), ("/var/lib/db", "kit")]


def test_the_disks_line_matches_the_mounts_the_compose_writes(tmp_path):
    folder = tmp_path / "kit"
    code, out = run([folder, "--write", "--disk", "/data"])
    assert code == 0, out
    assert "- /data:/host/data:ro,rslave" in (folder / "compose.yml").read_text(encoding="utf-8")
    _, disks = printed_lines(out)
    assert '{path: "/data", from: kit}' in disks


def test_a_project_name_reaches_the_url_and_the_join_file(tmp_path):
    folder = tmp_path / "kit"
    code, out = run([folder, "--write", "--project", "krkit"])
    assert code == 0, out
    p = load_printed(tmp_path, out)
    assert p.prometheus.url == "http://krkit-prometheus-1:9090"
    join = yaml.safe_load((folder / "clockbot-join.yml").read_text(encoding="utf-8"))
    assert join["networks"]["kit"] == {"external": True, "name": "krkit_kit"}
    assert join["services"] == {"opsapi": {"networks": {"kit": {}}}}
    assert "-p krkit up -d" in out


def test_the_loader_check_refuses_a_line_the_loader_refuses():
    good_disks = 'disks: [{path: "/", from: kit}]'
    assert K.loader_check('prometheus: {url: "http://p:9090"}', good_disks) == []
    bad = K.loader_check('prometheus: {url: "ftp://p:9090"}', good_disks)
    assert bad and any("url" in r.lower() or "http" in r.lower() for r in bad)
    assert K.loader_check('prometheus: {}', good_disks), "a prometheus block needs a url"
    assert K.loader_check('prometheus: {url: "http://p:9090"}', 'disks: [{path: "/", from: sidecar}]')


def test_a_kit_disk_without_the_prometheus_line_is_refused_so_both_lines_are_printed(tmp_path):
    f = tmp_path / "owner.yaml"
    f.write_text(SKELETON.format(prom="", disks='disks: [{path: "/", from: kit}]'), encoding="utf-8")
    with pytest.raises(ProfileError):
        load(f)


def test_when_the_loader_refuses_nothing_is_written(tmp_path, monkeypatch):
    monkeypatch.setattr(K, "loader_check", lambda prom, disks: ["alerts: disks entry 1: planted refusal"])
    folder = tmp_path / "kit"
    code, out = run([folder, "--write"])
    assert code == 1 and "planted refusal" in out and "nothing was written" in out
    assert not folder.exists()


# ---- Compose's own reading (docker is faked) --------------------------------------------------------------------
def test_without_docker_the_normalized_check_says_it_was_not_run(tmp_path):
    code, out = run([tmp_path / "kit", "--write"])
    assert code == 0
    assert "normalized check not run: docker is not on PATH" in out


def test_the_normalized_check_compares_compose_readings(tmp_path, monkeypatch):
    from clockbot.kit import verify
    monkeypatch.setattr(K.shutil, "which", lambda *_a, **_k: "docker")
    seen = []

    def fake(path, project_directory=None):
        seen.append((Path(path).name, project_directory))
        return {"services": {"prometheus": {"user": "65534:65534"}}}, None
    monkeypatch.setattr(verify, "normalized_with_reason", fake)
    code, out = run([tmp_path / "kit", "--write"])
    assert code == 0 and "the same as the regenerated file (clean)" in out
    assert len(seen) == 2 and seen[1][1] == tmp_path / "kit"

    calls = iter([({"services": {"prometheus": {"user": "0"}}}, None),
                  ({"services": {"prometheus": {"user": "65534:65534"}}}, None)])
    monkeypatch.setattr(verify, "normalized_with_reason", lambda *_a, **_k: next(calls))
    code, out = run([tmp_path / "kit2", "--write"])
    assert code == 0 and "Compose's own reading differs" in out and "services.prometheus.user" in out


# ---- the entry in tools/setup.py and the --host seam -------------------------------------------------------------
def test_setup_py_dispatches_kit_and_a_dry_run_writes_nothing(tmp_path):
    folder = tmp_path / "kit"
    r = subprocess.run([sys.executable, str(TOOL), "kit", str(folder)], cwd=tmp_path, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    assert "Dry run: nothing was written" in r.stdout
    assert not folder.exists() and list(tmp_path.iterdir()) == []


def test_setup_py_lists_kit_in_its_usage_and_in_the_unknown_command_refusal(tmp_path):
    r = subprocess.run([sys.executable, str(TOOL), "-h"], cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert "python tools/setup.py kit" in r.stdout
    r = subprocess.run([sys.executable, str(TOOL), "kitt"], cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert r.returncode == 2 and "allow, kit" in r.stderr


def test_kit_help_prints_the_options(tmp_path):
    code, out = run(["-h"])
    assert code == 0 and "--ebpf" in out and "--disk" in out and "--host" in out


# ---- fix run 1: the review of lane kit-route (MED-1..MED-4, LOW-1, LOW-3, LOW-5, LOW-11) ------------------------
@pytest.fixture
def verify_refuses_the_file_as_written(monkeypatch):
    """Whatever this command writes as compose.yml reaches the disk with `read_only: true` turned off, once."""
    real = pathlib.Path.write_text
    done: list[int] = []

    def planted(self, data, *a, **k):
        if self.name == "compose.yml" and not done:
            done.append(1)
            data = data.replace("read_only: true", "read_only: false", 1)
        return real(self, data, *a, **k)
    monkeypatch.setattr(pathlib.Path, "write_text", planted)
    return done


def test_a_written_file_that_verify_refuses_fails_the_command(tmp_path, verify_refuses_the_file_as_written):
    # MED-2: verify must read the file that is on disk and its answer must decide the exit code. Known-bads: verify the
    # in-memory text instead (mutant C), or ignore the answer (mutant F): both leave this green on the old tests.
    code, out = run([tmp_path / "kit", "--write"])
    assert verify_refuses_the_file_as_written, "the plant did not run"
    assert code == 1, out
    assert "verify refuses the written compose.yml" in out
    assert "verify: the written compose.yml holds" not in out


def test_when_verify_refuses_after_the_write_the_owner_is_told_what_to_do_next(tmp_path, verify_refuses_the_file_as_written):
    # LOW-11
    folder = tmp_path / "kit"
    code, out = run([folder, "--write"])
    assert code == 1
    assert f"the files are left in {folder}" in out and "delete them and run this again, or report this" in out


def test_the_changed_file_message_names_no_command_that_does_not_verify(tmp_path):
    # MED-1: `setup.py check` never reads the kit's compose file
    folder = tmp_path / "kit"
    assert run([folder, "--write"])[0] == 0
    p = folder / "compose.yml"
    p.write_text(p.read_text(encoding="utf-8") + "# a note of mine\n", encoding="utf-8")
    code, out = run([folder, "--write"])
    assert code == 1
    assert "setup.py check" not in out
    assert "running `python tools/setup.py kit <the same flags>` again says whether verify still holds it" in out


def test_a_changed_file_says_how_to_write_the_new_choices(tmp_path):
    # LOW-5: kit --disk /data after a first --write differs only by the command's own earlier output
    folder = tmp_path / "kit"
    assert run([folder, "--write"])[0] == 0
    code, out = run([folder, "--write", "--disk", "/data"])
    assert code == 1
    assert "delete the generated files and run this again to write the new ones" in out


def test_every_later_install_command_is_told_to_carry_the_join_file():
    # MED-3 (text only): the install's own commands (README step 4 and 5, the line `allow` prints) leave the join file out
    code, out = run([])          # a dry run with the default folder writes nothing
    assert code == 0, out
    line = next(ln for ln in out.splitlines() if ln.startswith("From now on"))
    assert "add `-f deploy/docker/kit/clockbot-join.yml` to every `docker compose -f deploy/docker/compose.yml ...` command" in line
    assert "the one `allow` prints included" in line
    assert "the kit readings read not_checked" in line


def builtin_replacement(out: str) -> str:
    return re.search(r'^\s*(- \{id: "builtin".+\})$', out, re.M).group(1)


def test_the_printed_builtin_line_pasted_over_inits_line_loads(tmp_path):
    # MED-4: init writes the builtin source as one flow line; `disks:` on a new line, or at sources level, is refused
    from clockbot.setup import init_docker
    init_body = '- {id: "builtin", kind: "builtin", rules: "on"}'
    assert init_body in Path(init_docker.__file__).read_text(encoding="utf-8"), "init no longer writes this line"
    init_line = "    " + init_body
    code, out = run([tmp_path / "kit", "--disk", "/data"])
    assert code == 0, out
    assert "replace the `builtin` line under alerts: sources:" in out
    replacement = builtin_replacement(out)
    prom, _ = printed_lines(out)
    f = tmp_path / "owner.yaml"
    f.write_text(
        "version: 1\n"
        'app: {name: t, description: "Stand-in."}\n'
        "services:\n"
        '  web: {platform: {kind: docker, project: t, service: web}, health: "http://web:8000/healthz"}\n'
        f"{prom}\n"
        "alerts:\n  sources:\n" + init_line.replace(init_body, replacement) + "\n",
        encoding="utf-8", newline="\n")
    p = load(f)
    builtin = next(s for s in p.alerts.sources if s.kind == "builtin")
    assert [(d.path, d.from_) for d in builtin.disks] == [("/", "kit"), ("/data", "kit")]
    assert replacement.startswith('- {id: "builtin", kind: "builtin", rules: "on", disks: [')


def test_a_repeated_open_ports_is_refused_not_silently_cut_to_the_last(tmp_path, capsys):
    # LOW-1
    code, out = run([tmp_path / "kit", "--ebpf", "--open-ports", "80", "--open-ports", "443"])
    assert code == 2
    assert "--open-ports is given once" in capsys.readouterr().err


def test_another_project_name_says_to_start_the_kit_only_with_the_printed_command(tmp_path):
    # LOW-3: the generated compose still says `name: clockbot-kit`
    code, out = run([tmp_path / "kit", "--project", "krkit"])
    assert code == 0 and "start the kit only with the printed command" in out and "clockbot-kit" in out.split("start the kit only")[1][:200]
    code, out = run([tmp_path / "kit"])
    assert code == 0 and "start the kit only with the printed command" not in out


# ---- fix run 1: the README section and SAFETY say what the review found missing (MED-3, MED-5, LOW-2, 4, 5, 6, 8, 10) --
def readme_kit_section() -> str:
    text = (REPO / "README.md").read_text(encoding="utf-8")
    start = text.index("### No monitoring yet? Add the kit")
    ends = [i for i in (text.find(marker, start + 5) for marker in ("\n## ", "\n### ", "\n\nAlerts come from")) if i != -1]
    return text[start:min(ends)]


def safety_kit_section() -> str:
    text = (REPO / "SAFETY.md").read_text(encoding="utf-8")
    start = text.index("### The optional monitoring kit")
    return text[start:text.index("\n### ", start + 5)]


def test_readme_says_to_carry_the_join_file_into_every_later_install_command():
    assert ("From now on, add `-f deploy/docker/kit/clockbot-join.yml` to every `docker compose -f deploy/docker/compose.yml ...` "
            "command, the one `allow` prints included; without it the ops API leaves the kit's network and the kit readings "
            "read not_checked.") in readme_kit_section()


def test_readme_states_what_the_kit_needs_before_the_command(): # LOW-4
    s = readme_kit_section()
    assert "the Docker install only" in s and "already be up" in s
    assert "pip install -r requirements.txt" in s
    assert "the port your app listens on inside its container" in s and "not the host port" in s


def test_readme_does_not_promise_a_default_and_names_docker_desktop_and_a_changed_choice():
    s = readme_kit_section()
    assert "by default" not in s                                    # LOW-6: the root disk is read once the lines are added
    assert "once you add the printed lines" in s
    assert "On Docker Desktop (macOS, Windows) `/` is the Docker VM's disk, not your laptop's" in s   # LOW-8
    assert "delete the generated files and run it again to write the new ones" in s                   # LOW-5
    assert "replace the `builtin` line" in s                                                          # MED-4


def test_readme_says_what_node_exporter_can_read():             # MED-5
    s = readme_kit_section()
    assert "Clockbot reads only the machine's memory, load and disks from it" in s
    assert "not your app's insides" not in s


def test_safety_says_what_node_exporter_can_read_and_what_bounds_the_ebpf_tier():
    s = safety_kit_section()
    assert ("node_exporter mounts the host's whole root read-only and shares the host's process list, so it can read any file "
            "and any process's command line that any user may read; it exports only metrics, and as user 65534 with no "
            "capability it cannot open the Docker socket or write.") in s                                  # MED-5
    assert "the eBPF tier is bounded by the red line above, not by this: it can read the ops API's memory directly" in s  # LOW-10


def test_safety_cites_the_tests_that_hold_the_six_capabilities():  # LOW-2
    s = safety_kit_section()
    for cite in ("tests/kit/test_verify.py", "tests/kit/test_lookalikes.py"):
        assert cite in s and (REPO / cite).is_file(), cite
    assert '"obi capability"' in (REPO / "tests/kit/test_verify.py").read_text(encoding="utf-8")
    assert "cap_sysadmin_obi" in (REPO / "tests/kit/test_lookalikes.py").read_text(encoding="utf-8")


# ---- fix run 1: `kit --host` is wired to tools/kit_install.py -------------------------------------------------------
def host_run(monkeypatch, capsys, tmp_path, *args):
    """`kit --host` in-process against the real tools/kit_install.py, with every folder it could touch under tmp_path."""
    monkeypatch.chdir(tmp_path)
    code = K.main(["--host", *args, "--root", str(tmp_path / "root")], root=REPO)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_host_dry_runs_through_kit_install_and_writes_nothing(tmp_path, monkeypatch, capsys):
    code, out, err = host_run(monkeypatch, capsys, tmp_path)
    assert code == 0, err
    assert "Clockbot kit, host install. This is a dry run: nothing is downloaded, written or started" in out
    assert "tools/kit_install.py does not exist" not in out + err
    assert list(tmp_path.iterdir()) == [], "a --host dry run must leave no file or folder behind"


def test_host_maps_open_ports_to_ports_in_both_spellings(tmp_path, monkeypatch, capsys):
    # the extra-review lead L263: `--open-ports=80,443` was passed through untranslated and kit_install refused it
    for spelling in (["--open-ports", "80,443"], ["--open-ports=80,443"], ["--ports=80,443"]):
        code, out, err = host_run(monkeypatch, capsys, tmp_path, "--ebpf", *spelling)
        assert code == 0, (spelling, err)
        assert "Environment=OTEL_EBPF_OPEN_PORT=80,443" in out, spelling
        assert "--open-ports" not in out, spelling          # the sudo line it prints names kit_install's own flag
        assert list(tmp_path.iterdir()) == []


def test_host_without_the_clockbot_packages_prints_the_sudo_hint_and_exits_2(tmp_path, monkeypatch, capsys):
    real = K.importlib.import_module

    def missing(name, *a, **k):
        if name == "tools.kit_install":
            raise ModuleNotFoundError("No module named 'yaml'", name="yaml")
        return real(name, *a, **k)
    monkeypatch.setattr(K.importlib, "import_module", missing)
    code = K.main(["--host", "--ebpf", "--open-ports=80,443"], root=REPO)
    err = capsys.readouterr().err
    assert code == 2
    assert "cannot import the Clockbot packages (No module named 'yaml')" in err
    assert "Python of Clockbot's virtualenv" in err
    assert "  sudo " in err and "kit_install.py --ebpf --ports=80,443" in err
    assert "Traceback" not in err


def test_setup_py_host_under_a_python_with_no_packages_prints_the_hint_not_a_traceback(tmp_path):
    # `-I -S`: no site-packages, so `import yaml` fails inside clockbot.kit, as it does under a bare system Python
    r = subprocess.run([sys.executable, "-I", "-S", str(TOOL), "kit", "--host", "--ebpf", "--open-ports", "80"],
                       cwd=tmp_path, capture_output=True, text=True, timeout=120)
    assert r.returncode == 2, (r.stdout, r.stderr)
    assert "cannot import the Clockbot packages" in r.stderr and "  sudo " in r.stderr and "--ports 80" in r.stderr
    assert "Traceback" not in r.stderr + r.stdout
    assert list(tmp_path.iterdir()) == []


def test_setup_py_usage_lists_the_host_kit(tmp_path):
    r = subprocess.run([sys.executable, str(TOOL), "-h"], cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert "python tools/setup.py kit --host" in r.stdout


def test_readme_says_how_to_run_the_host_kit():
    s = readme_kit_section()
    assert "python tools/setup.py kit --host" in s
    assert "run it with the virtualenv's Python under sudo, from a copy only root can write" in s
