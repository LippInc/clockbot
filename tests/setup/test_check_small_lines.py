"""The small setup lines: `init` prints each service's memory ratio now, `check` prints the month's probe-hours of a
service on a platform whose free plan counts hours, and names `/` as Docker's data-root disk in the Docker install.

Known-bads (red before the build): a service with a limit and a stats answer printed no ratio; a service with no limit
was not told its ratio is read against the host's memory (the Docker driver's `memory_ratio_of: "host"`); a `/` disk got
no word about the Docker install; a probed Render service got no probe-hours line.
"""
from __future__ import annotations

from clockbot.setup import check
from clockbot.setup import init_docker as I

from .test_init_docker import Docker, Fetch, mk, run_init

NOV = 1_795_000_000.0     # 2026-11-18: a 30-day month, 720 h


class StatsDocker(Docker):
    def __init__(self, containers, stats: dict, code: int = 0):
        super().__init__(containers)
        self.stats, self.code = stats, code

    def __call__(self, argv):
        if argv[:2] == ["docker", "stats"]:
            self.calls.append(list(argv))
            return self.code, "".join(f"{cid} {self.stats[cid]}\n" for cid in argv[5:] if cid in self.stats)
        return super().__call__(argv)


def limited(name, service, limit, running=True):
    c = mk(name, service, exposed=[8000], running=running)
    c["HostConfig"]["Memory"] = limit
    return c


def init_lines(tmp_path, containers, stats, code=0):
    docker = StatsDocker(containers, stats, code)
    said: list = []
    rc = I.main(["--out", str(tmp_path / "clockbot.yaml")], run=docker, fetch=Fetch(), read_file=lambda p: None,
                say=said.append)
    assert rc == 0
    return said, docker


def test_init_prints_the_memory_ratio_of_a_limited_container_and_that_one_without_a_limit_is_read_against_the_host(tmp_path):
    web = limited("demo-web-1", "web", 512 * 1048576)
    api = mk("demo-api-1", "api", exposed=[9000])
    said, docker = init_lines(tmp_path, [web, api], {web["Id"][:12]: "23.40%"})
    text = "\n".join(said)
    assert "  web: memory_ratio now 0.23 of its 512 MiB limit" in said, text
    assert any(ln.startswith("  api: no memory limit set") and "against the host's memory" in ln for ln in said), text
    assert not any("cannot fire" in ln for ln in said), text
    stats = [c for c in docker.calls if c[:2] == ["docker", "stats"]]
    assert stats == [["docker", "stats", "--no-stream", "--format", "{{.ID}} {{.MemPerc}}", web["Id"][:12]]], \
        "one read-only stats call, only for the limited running container"


def test_a_stats_call_that_fails_leaves_the_ratio_unread_never_a_guess(tmp_path):
    web = limited("demo-web-1", "web", 256 * 1048576)
    said, _ = init_lines(tmp_path, [web], {web["Id"][:12]: "50%"}, code=1)
    line = next(ln for ln in said if ln.startswith("  web: memory_ratio now"))
    assert "not read" in line and "0.5" not in line


def test_a_stopped_service_is_said_to_be_not_running(tmp_path):
    web = limited("demo-web-1", "web", 256 * 1048576, running=False)
    api = mk("demo-api-1", "api", exposed=[9000])     # init drafts an app with at least one running container
    said, docker = init_lines(tmp_path, [web, api], {})
    assert "  web: not running: memory not read" in said
    assert not [c for c in docker.calls if c[:2] == ["docker", "stats"]]


def write(tmp_path, text: str):
    f = tmp_path / "clockbot.yaml"
    f.write_text(text, encoding="utf-8")
    return str(f)


def test_check_prints_probe_hours_for_a_probed_render_service(tmp_path):
    f = write(tmp_path, "version: 1\napp: {name: demoapp}\nservices:\n"
                        "  api: {platform: {kind: render, service: srv-abc123}, health: \"https://api.example.com/h\"}\n"
                        "  two: {platform: {kind: render, service: srv-def456}, health: \"https://two.example.com/h\"}\n")
    said: list = []
    assert check.main([f], say=said.append, now=NOV) == 0
    line = next(ln for ln in said if ln.startswith("probe-hours this month"))
    assert "(720 h in it)" in line and "api, two on render" in line and "1440 h" in line
    assert "(more than the free hours)" in line
    # MED-3: the dictated truth, true before and after the render plan lane merges:
    assert ("is probed only inside its free hours, once Clockbot can read its plan (`check --live` says so per "
            "service)") in line
    assert ("a service whose plan cannot be read is not probed; to probe it, add `free_hours: accept` to the builtin "
            "alert source (it covers every free-plan service in the file)") in line
    assert "probed every 10 s" not in line, "the old false words"
    assert "and fails above the free hours" not in line, "the old false words"


def test_check_names_slash_as_dockers_data_root_disk(tmp_path):
    f = write(tmp_path, "version: 1\napp: {name: demoapp}\nservices:\n"
                        "  web: {platform: {kind: docker, project: demoapp, service: web}, health: \"http://web:8000/h\"}\n"
                        "impact:\n  - {reading: disk./.used_ratio, op: \"<\", value: 0.9}\n")
    said: list = []
    assert check.main([f], say=said.append, now=NOV) == 0
    line = next(ln for ln in said if ln.startswith("disk./.used_ratio:"))
    assert "Docker's data-root" in line and "DockerRootDir" in line and "host install it is the host's /" in line


def test_check_without_those_says_neither_and_points_at_the_live_check(tmp_path):
    f = write(tmp_path, "version: 1\napp: {name: demoapp}\nservices:\n"
                        "  web: {platform: {kind: docker, project: demoapp, service: web}, health: \"http://web:8000/h\"}\n")
    said: list = []
    assert check.main([f], say=said.append, now=NOV) == 0
    assert not [ln for ln in said if ln.startswith(("probe-hours", "disk./"))]
    assert "check --live" in said[-1]
