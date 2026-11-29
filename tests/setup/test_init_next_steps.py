"""Round 7, item 4: `init` prints next steps that fit the install the owner uses.

The Docker install's steps are the commands of deploy/docker/README.md, in order, ending in `docker compose up`. A host
(systemd) install gets a pointer to the README's host section and nothing that only the Docker install uses. Nothing
here runs Docker; the fakes are the ones of test_init_docker.py.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from clockbot.setup import init_docker as I
from tests.setup import test_init_docker as T

REPO = Path(__file__).resolve().parents[2]
HEALTH = T.Fetch({"http://127.0.0.1:8080/healthz": 200})


def notes(tmp_path, *args, out="clockbot.yaml", cs=None, fetch=None, files=None):
    code, text, said, *_ = T.run_init(tmp_path, cs or T.load_fixture("notes"), fetch or HEALTH, files, args=args,
                                      out_name=out)
    assert code == 0, said
    return text, said, "\n".join(said)


def index_of(said, needle):
    hits = [i for i, ln in enumerate(said) if needle in ln]
    assert len(hits) >= 1, (needle, said)
    return hits[0]


def run_main(args, cs=None):
    said: list = []
    code = I.main(args, run=T.Docker(cs or T.load_fixture("notes")), fetch=HEALTH, read_file=lambda p: None,
                  say=said.append)
    return code, said


# ---- the Docker install --------------------------------------------------------------------------------
def test_the_docker_steps_are_the_readmes_commands_in_the_readmes_order(tmp_path):
    text, said, out = notes(tmp_path)
    order = ["python tools/setup.py check deploy/docker/clockbot.yaml",
             "chmod 644 deploy/docker/clockbot.yaml",
             "python tools/setup.py deploy/docker/.env",
             "echo APP_NETWORK=notes_default >> deploy/docker/.env",
             "docker compose -f deploy/docker/compose.yml up -d --build",
             "docker compose -f deploy/docker/compose.yml ps"]
    at = [index_of(said, c) for c in order]
    assert at == sorted(at) and len(set(at)) == len(at), at
    assert said[at[-1]].lstrip().startswith("docker compose -f deploy/docker/compose.yml ps")
    # detect-notice: the Not watched list ends init's summary, after the steps
    assert said[-1].startswith(("- ", "Nothing on the usual list is unwatched."))


def test_a_file_written_elsewhere_gets_a_plain_copy_step_before_the_check_as_the_readme_has_it(tmp_path):
    # fix run 1 (LOW-3): no CLOCKBOT_FILE detour; its relative path resolves against deploy/docker, not the repo root
    text, said, out = notes(tmp_path)
    cp = index_of(said, f"cp {tmp_path / 'clockbot.yaml'} deploy/docker/clockbot.yaml")
    assert cp < index_of(said, "python tools/setup.py check deploy/docker/clockbot.yaml")
    assert said[cp].strip() == f"cp {tmp_path / 'clockbot.yaml'} deploy/docker/clockbot.yaml"
    assert "CLOCKBOT_FILE" not in out


def test_a_file_written_where_compose_reads_it_gets_no_copy_step(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "deploy" / "docker").mkdir(parents=True)
    code, said = run_main(["--out", "deploy/docker/clockbot.yaml"])
    out = "\n".join(said)
    assert code == 0 and (tmp_path / "deploy" / "docker" / "clockbot.yaml").is_file()
    assert "cp " not in out and "Answer the lines above in deploy/docker/clockbot.yaml" in out
    assert "python tools/setup.py check deploy/docker/clockbot.yaml" in out


def test_the_default_out_is_the_file_compose_reads_when_this_folder_holds_the_install(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "deploy" / "docker").mkdir(parents=True)
    (tmp_path / "deploy" / "docker" / "compose.yml").write_text("services: {}\n", encoding="utf-8")
    code, said = run_main([])
    assert code == 0 and (tmp_path / "deploy" / "docker" / "clockbot.yaml").is_file()
    assert not (tmp_path / "clockbot.yaml").exists()
    assert "cp " not in "\n".join(said)


def test_without_the_install_folder_the_default_out_stays_here_and_the_steps_say_where_it_goes(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    code, said = run_main([])
    out = "\n".join(said)
    assert code == 0 and (tmp_path / "clockbot.yaml").is_file()
    assert "cp clockbot.yaml deploy/docker/clockbot.yaml" in out


def test_an_app_network_that_could_not_be_read_leaves_a_placeholder_the_owner_fills(tmp_path):
    cs = [T.mk("a-1", "web", exposed=[8000], published={8000: 8080})]
    cs[0]["NetworkSettings"].pop("Networks", None)
    text, said, out = notes(tmp_path, cs=cs, fetch=T.Fetch({"http://127.0.0.1:8080/health": 200}))
    assert "echo APP_NETWORK=<the app network: docker network ls> >> deploy/docker/.env" in out


def test_the_network_step_is_printed_even_when_no_health_url_was_written(tmp_path):
    # the ops API needs the app's network to receive alerts, not only to read health URLs (compose.yml requires it)
    text, said, out = notes(tmp_path, fetch=T.Fetch({}))
    assert "echo APP_NETWORK=notes_default >> deploy/docker/.env" in out
    assert "sit on the network" not in out


def test_the_alert_tool_steps_use_the_opsapi_address_of_the_docker_install(tmp_path):
    code, text, said, *_ = T.run_init(tmp_path, T.load_fixture("monitored"), T.Fetch(), {T.AM_PATH: T.AM_TEXT})
    out = "\n".join(said)
    assert code == 0 and "http://opsapi:7000/v1/alerts/in/am" in out and "<ops API host>" not in out


# ---- more than one network -------------------------------------------------------------------------------
def multi(web, api, worker):
    cs = [T.mk("a-1", "web", exposed=[8000], published={8000: 8080}), T.mk("a-2", "api", exposed=[9000]),
          T.mk("a-3", "worker")]
    for c, nets in zip(cs, (web, api, worker)):
        c["NetworkSettings"]["Networks"] = {n: {"Aliases": [c["Name"].lstrip("/")]} for n in nets}
    return cs


def test_with_two_networks_each_service_is_listed_with_its_networks_and_one_is_named(tmp_path):
    cs = multi(["demo_front", "demo_back"], ["demo_back"], ["demo_back"])
    text, said, out = notes(tmp_path, cs=cs, fetch=T.Fetch({"http://127.0.0.1:8080/healthz": 200}))
    assert "sit on more than one network" in out
    assert "  web: `demo_back`, `demo_front`" in said
    assert "  api: `demo_back`   (no health URL written)" in said
    assert "  worker: `demo_back`   (no health URL written)" in said
    assert "Name `demo_back` (step 4 below): it carries every service that has a health URL." in out
    assert "echo APP_NETWORK=demo_back >> deploy/docker/.env" in out


def test_the_network_that_carries_the_most_probed_services_is_the_one_named(tmp_path):
    # two services answer: front carries both of them, back carries one
    cs = multi(["demo_front", "demo_back"], ["demo_front"], ["demo_back"])
    cs[1]["NetworkSettings"]["Ports"] = {"9000/tcp": [{"HostIp": "0.0.0.0", "HostPort": "9090"}]}
    fetch = T.Fetch({"http://127.0.0.1:8080/healthz": 200, "http://127.0.0.1:9090/health": 200})
    text, said, out = notes(tmp_path, cs=cs, fetch=fetch)
    assert "echo APP_NETWORK=demo_front >> deploy/docker/.env" in out
    assert "Name `demo_front` (step 4 below): it carries every service that has a health URL." in out


def test_a_service_off_the_named_network_is_said_to_be_unreachable_until_the_owner_connects_it(tmp_path):
    cs = multi(["demo_front"], ["demo_back"], ["demo_back"])
    cs[1]["NetworkSettings"]["Ports"] = {"9000/tcp": [{"HostIp": "0.0.0.0", "HostPort": "9090"}]}
    fetch = T.Fetch({"http://127.0.0.1:8080/healthz": 200, "http://127.0.0.1:9090/health": 200})
    text, said, out = notes(tmp_path, cs=cs, fetch=fetch)
    named = [ln for ln in said if ln.startswith("Name `")]
    assert len(named) == 1, said
    assert "(1 of 2)" in named[0] and "not on it" in named[0] and "docker network connect" in named[0]


def test_a_secret_shaped_network_name_is_never_the_one_named(tmp_path):
    bad = "x9" * 20 + "_default"
    cs = multi(["demo_front", bad], ["demo_front", bad], ["demo_front"])
    text, said, out = notes(tmp_path, cs=cs, fetch=T.Fetch({"http://127.0.0.1:8080/healthz": 200}))
    assert bad not in text + out and "echo APP_NETWORK=demo_front >> deploy/docker/.env" in out


# ---- the host install ---------------------------------------------------------------------------------------
DOCKER_ONLY = ["docker compose", "docker network", "APP_NETWORK", "deploy/docker", "chmod", "cp ", "Docker install",
               "opsapi", "compose.yml", "CLOCKBOT_FILE", "ops API must join", "proxyconf"]


def test_a_host_install_gets_a_pointer_to_the_readme_host_section_and_nothing_docker_only(tmp_path):
    text, said, out = notes(tmp_path, "--install", "host")
    assert "follow deploy/host/README.md" in out
    # fix run 3: a command that works before install (a venv), not a bare `python`
    assert (f"python3 -m venv .venv && .venv/bin/pip install -r requirements.txt && "
            f".venv/bin/python tools/setup.py check {tmp_path / 'clockbot.yaml'}") in out
    for word in DOCKER_ONLY:
        assert word not in out, (word, out)
    assert "ops API must join" not in text


def test_the_page_a_host_install_points_to_is_in_the_tree_and_is_the_host_install_page(tmp_path):
    text, said, out = notes(tmp_path, "--install", "host")
    assert f"follow {I.HOST_README}" in out
    page = REPO / I.HOST_README
    assert page.is_file(), f"init points at {I.HOST_README}, which is not in the tree"
    assert page.read_text(encoding="utf-8").splitlines()[0].lstrip("#").strip() == "Install on a host (systemd)"


def test_a_host_install_with_alert_tools_keeps_the_placeholder_address_not_the_docker_one(tmp_path):
    code, text, said, *_ = T.run_init(tmp_path, T.load_fixture("monitored"), T.Fetch(), {T.AM_PATH: T.AM_TEXT},
                                      args=["--install", "host"])
    out = "\n".join(said)
    assert code == 0 and "http://<ops API host>:<port>/v1/alerts/in/am" in out and "opsapi" not in out


def test_a_host_install_says_the_health_urls_need_an_address_the_host_can_reach(tmp_path):
    text, said, out = notes(tmp_path, "--install", "host")
    assert "Clockbot on the host cannot resolve them" in out and "Clockbot on the host cannot resolve them" in text
    assert 'health: "http://web:8000/healthz"' in text           # what is written is unchanged


def test_the_default_install_is_docker_and_an_unknown_install_is_refused(tmp_path):
    text, said, out = notes(tmp_path)
    assert "Docker install" in out
    assert I.main(["--install", "k8s", "--out", str(tmp_path / "x.yaml")], run=T.Docker([]), say=print) == 2
    assert not (tmp_path / "x.yaml").exists()


# ---- the printed commands are the install README's (once the README is in this tree) ---------------------------------
def test_every_printed_docker_command_is_in_the_install_readme_in_the_same_order(tmp_path):
    readme = REPO / "deploy" / "docker" / "README.md"
    if not readme.is_file():
        pytest.skip("deploy/docker/README.md is not in this tree yet (it is on lane/install-docker)")
    body = readme.read_text(encoding="utf-8")
    cmds = ["python tools/setup.py check deploy/docker/clockbot.yaml", "chmod 644 deploy/docker/clockbot.yaml",
            "python tools/setup.py deploy/docker/.env", "echo APP_NETWORK=",
            "docker compose -f deploy/docker/compose.yml up -d --build", "docker compose -f deploy/docker/compose.yml ps"]
    at = [body.index(c) for c in cmds]
    assert at == sorted(at), at
