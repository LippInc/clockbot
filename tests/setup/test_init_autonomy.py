"""Setup autonomy (lane/setup-autonomy): A health URLs for services with no published port, B monitoring tools are not
"customers are fine" lines, C log compression drafted ready to run on its own. No real Docker, no network."""
from __future__ import annotations

import inspect
import re
import time

from clockbot.setup import init_docker as I
from tests.setup.test_init_docker import Docker, Fetch, mk, read_files, uncommented


class Reach:
    """A fake `reach`: `up` is the set of IPs that answer a TCP connect; every call is recorded."""

    def __init__(self, up=()):
        self.up = set(up)
        self.calls: list = []

    def __call__(self, ip, port, timeout_s):
        self.calls.append((ip, port, timeout_s))
        return ip in self.up


def with_ip(c: dict, ip: str, net: str = "demo_default") -> dict:
    c["NetworkSettings"]["Networks"] = {net: {"Aliases": [c["Config"]["Labels"]["com.docker.compose.service"]],
                                              "IPAddress": ip}}
    return c


def run_a(tmp_path, containers, fetch, reach=None, args=()):
    docker = Docker(containers)
    said: list = []
    out = tmp_path / "clockbot.yaml"
    kw = {}
    if "reach" in inspect.signature(I.main).parameters:
        kw["reach"] = reach if reach is not None else Reach()
    code = I.main(["--out", str(out), *args], run=docker, fetch=fetch, read_file=read_files({}), say=said.append, **kw)
    return code, out.read_text(encoding="utf-8"), said


def app_with_internal_api(**kw):
    web = mk("web", "web", published={8000: 8080})
    api = with_ip(mk("api", "api", exposed=(9000,), **kw), "172.20.0.5")
    return [web, api]


# ---- A: services with no published port --------------------------------------------------------------
def test_internal_service_asked_on_its_network_ip_and_written_by_name(tmp_path):
    fetch = Fetch({"http://127.0.0.1:8080/health": 200, "http://172.20.0.5:9000/health": 200})
    code, text, said = run_a(tmp_path, app_with_internal_api(), fetch, Reach({"172.20.0.5"}))
    assert code == 0
    assert 'health: "http://api:9000/health"' in text                 # the service NAME, from the ip probe
    assert "172.20.0.5" not in text
    assert [ln for ln in uncommented(text) if "up\", op:" in ln and "api.up" in ln]      # and its impact line is drafted


def test_host_install_keeps_todays_reading_for_a_service_with_no_published_port(tmp_path):
    """Clockbot on the host cannot reach a service that publishes no port: no health line, no ON `api.up` line."""
    fetch = Fetch({"http://127.0.0.1:8080/health": 200, "http://172.20.0.5:9000/health": 200})
    reach = Reach({"172.20.0.5"})
    code, text, said = run_a(tmp_path, app_with_internal_api(), fetch, reach, args=("--install", "host"))
    assert code == 0
    assert not [ln for ln in uncommented(text) if 'health: "http://api' in ln]
    assert not [ln for ln in uncommented(text) if "api.up" in ln]
    assert "Clockbot on the host cannot reach a service that publishes none (publish a port, or use the Docker install)"         in text
    assert not reach.calls and not any("172.20.0.5" in u for u, _t in fetch.calls)    # never asked on its network
    assert 'health: "http://web:8000/health"' in text                              # a published service is as before


def test_docker_install_still_asks_the_internal_service_on_its_network(tmp_path):
    fetch = Fetch({"http://127.0.0.1:8080/health": 200, "http://172.20.0.5:9000/health": 200})
    code, text, _s = run_a(tmp_path, app_with_internal_api(), fetch, Reach({"172.20.0.5"}), args=("--install", "docker"))
    assert 'health: "http://api:9000/health"' in text
    assert [ln for ln in uncommented(text) if "api.up" in ln]


def test_unreachable_network_falls_back_to_the_note_in_bounded_time(tmp_path):
    fetch = Fetch({"http://127.0.0.1:8080/health": 200, "http://172.20.0.5:9000/health": 200})
    reach = Reach(up=())
    t0 = time.monotonic()
    code, text, said = run_a(tmp_path, app_with_internal_api(), fetch, reach)
    assert time.monotonic() - t0 < 1.0
    assert code == 0 and 'health: "http://api' not in text
    assert "init could not reach its network from this host" in text
    assert not any("172.20.0.5" in u for u, _t in fetch.calls)        # never asked over HTTP
    assert reach.calls and all(t <= 0.5 for _ip, _p, t in reach.calls) and len(reach.calls) <= I.MAX_NETS_TRIED


def test_real_connect_to_a_dead_address_is_quick_and_false_and_refused_counts_as_reachable():
    import socket
    import sys
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    assert I.default_reach("127.0.0.1", port, 0.4) is True            # it connects
    srv.close()
    if sys.platform != "win32":                                      # Windows holds a refused connect for seconds
        assert I.default_reach("127.0.0.1", port, 0.4) is True        # refused: the network is reachable
    t0 = time.monotonic()
    assert I.default_reach("192.0.2.1", 9, 0.3) is False              # TEST-NET-1: no route or a timeout
    assert time.monotonic() - t0 < 1.5


def test_no_ip_or_no_port_keeps_todays_note(tmp_path):
    web = mk("web", "web", published={8000: 8080})
    api = mk("api", "api", exposed=(9000,))                           # no IPAddress anywhere
    code, text, _s = run_a(tmp_path, [web, api], Fetch({"http://127.0.0.1:8080/health": 200}), Reach({"172.20.0.5"}))
    assert "no published port, so init could not ask it" in text


def test_the_containers_own_healthcheck_path_is_asked_first(tmp_path):
    hc = {"Test": ["CMD-SHELL", "curl -fsS http://localhost:9000/ping || exit 1"]}
    fetch = Fetch({"http://127.0.0.1:8080/health": 200, "http://172.20.0.5:9000/ping": 200,
                   "http://172.20.0.5:9000/health": 200})
    code, text, _s = run_a(tmp_path, app_with_internal_api(healthcheck=hc), fetch, Reach({"172.20.0.5"}))
    assert 'health: "http://api:9000/ping"' in text
    assert [u for u, _t in fetch.calls if "172.20.0.5" in u][0] == "http://172.20.0.5:9000/ping"


def test_healthcheck_path_on_a_published_port_is_asked_first_too(tmp_path):
    hc = {"Test": ["CMD", "wget", "-qO-", "http://127.0.0.1:8000/up"]}
    web = mk("web", "web", published={8000: 8080}, healthcheck=hc)
    fetch = Fetch({"http://127.0.0.1:8080/up": 200, "http://127.0.0.1:8080/health": 200})
    code, text, _s = run_a(tmp_path, [web], fetch)
    assert 'health: "http://web:8000/up"' in text


def test_a_login_wall_on_an_internal_service_is_never_taken(tmp_path):
    fetch = Fetch({"http://127.0.0.1:8080/health": 200, "http://172.20.0.5:9000/health": 401,
                   "http://172.20.0.5:9000/": 403})
    code, text, said = run_a(tmp_path, app_with_internal_api(), fetch, Reach({"172.20.0.5"}))
    assert code == 0 and 'health: "http://api' not in text
    assert "needs a login" in "\n".join(said + [text])


# ---- B: monitoring tools are not "customers are fine" lines ------------------------------------------
NOTE_B = "a monitoring tool: customers do not use it; delete the # if they do"


def _viability(path):
    from tests.setup.test_init_host_discover import viability
    return viability(path)


def _impact_lines(text: str) -> list:
    return [ln for ln in text.splitlines() if re.match(r'#?\s*- \{reading: "[A-Za-z0-9_-]+\.up"', ln)]


def test_web_plus_grafana_web_is_on_and_grafana_is_commented_with_the_note(tmp_path):
    web = mk("web", "web", published={8000: 8080})
    gr = mk("grafana", "grafana", image="grafana/grafana:11.3.0", published={3000: 3001})
    fetch = Fetch({"http://127.0.0.1:8080/health": 200, "http://127.0.0.1:3001/health": 200})
    code, text, said = run_a(tmp_path, [web, gr], fetch)
    assert code == 0
    lines = _impact_lines(text)
    assert [ln for ln in lines if '"web.up"' in ln and not ln.startswith("#")]
    g = [ln for ln in lines if '"grafana.up"' in ln]
    assert len(g) == 1 and g[0].startswith("#  - {reading: ") and g[0].endswith(NOTE_B)
    prof = _viability(tmp_path / "clockbot.yaml")
    assert [c.reading for c in prof.impact] == ["web.up"]


def test_an_app_that_is_only_monitoring_tools_keeps_every_line_on(tmp_path):
    pr = mk("prometheus", "prometheus", image="prom/prometheus:v2.55.0", published={9090: 9091})
    gr = mk("grafana", "grafana", image="grafana/grafana:11.3.0", published={3000: 3001})
    fetch = Fetch({"http://127.0.0.1:9091/health": 200, "http://127.0.0.1:3001/health": 200})
    code, text, said = run_a(tmp_path, [pr, gr], fetch)
    assert code == 0
    lines = _impact_lines(text)
    assert len(lines) == 2 and not [ln for ln in lines if ln.startswith("#")] and NOTE_B not in text
    prof = _viability(tmp_path / "clockbot.yaml")
    assert sorted(c.reading for c in prof.impact) == ["grafana.up", "prometheus.up"]


def test_the_host_draft_comments_a_monitoring_unit_the_same_way(tmp_path):
    from tests.setup import test_init_host_discover as HD
    extra = [{"name": "grafana-server.service", "fragment": "/etc/systemd/system/grafana-server.service", "owner": None,
              "pid": 5100, "exec": "/opt/grafana/bin/grafana-server", "restart": "always", "memory": "infinity",
              "listen": ["127.0.0.1:3300"]}]
    host = HD.FakeHost(extra=extra)
    answers = dict(host.answers)
    answers["http://127.0.0.1:3300/health"] = 200
    text, said, d, host, fetch = HD.draft(tmp_path, host=host, answers=answers)
    g = [ln for ln in _impact_lines(text) if "grafana" in ln]
    assert len(g) == 1 and g[0].startswith("#  - {reading: ") and g[0].endswith(NOTE_B)
    prof = _viability(tmp_path / "clockbot.yaml")
    assert "notes-web.up" in [c.reading for c in prof.impact] and not [c for c in prof.impact if "grafana" in c.reading]


# ---- C: log compression is drafted ready to run on its own -------------------------------------------
def _with_logs(tmp_path):
    from tests.setup import test_init_disks as DK
    text, said = DK.draft(tmp_path, [DK.bind("/srv/demo/logs", "/app/logs")])
    return text, said


def test_compress_line_is_drafted_auto_commented_with_the_one_sentence(tmp_path):
    from tests.setup.test_init_docker import auto_failures
    text, said = _with_logs(tmp_path)
    c = [ln for ln in text.splitlines() if 'verb: "compress_logs"' in ln]
    assert len(c) == 1 and c[0].startswith("#  ") and 'mode: "auto"' in c[0] and 'mode: "watch"' not in c[0]
    assert "once you allow writes to this folder, delete the first character of this line (the #) and Clockbot " \
           "compresses rotated logs on its own" in c[0]
    r = [ln for ln in text.splitlines() if ln.lstrip().startswith('"restart_')]
    assert r and all('mode: "watch"' in ln and "auto" not in ln for ln in r)       # restarts keep watch
    assert auto_failures(text) == [] and "A log compression line is" in text
    from clockbot.profile import load
    assert {a.mode for a in load(tmp_path / "clockbot.yaml").actions.values()
            if a.verb != "start"} == {"watch"}             # nothing live is auto but a start (drafted auto, crash only)


def test_switching_the_compress_line_on_loads_it_as_auto_and_check_passes(tmp_path):
    text, _ = _with_logs(tmp_path)
    lines = text.splitlines()
    i = next(n for n, ln in enumerate(lines) if 'verb: "compress_logs"' in ln)
    lines[i] = lines[i][1:]
    path = tmp_path / "on.yaml"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    prof = _viability(path)
    assert prof.mode_table()["compress_web"] == "auto"
    assert prof.mode_table()["restart_web"] == "watch"


def test_the_host_draft_writes_the_compress_line_auto_too(tmp_path):
    from tests.setup import test_init_host_discover as HD
    from tests.setup.test_init_docker import auto_failures
    text, said, d, host, fetch = HD.draft(tmp_path)
    c = [ln for ln in text.splitlines() if 'verb: "compress_logs"' in ln]
    assert c and all(ln.startswith("#") and 'mode: "auto"' in ln for ln in c)
    assert auto_failures(text) == []
    assert "A log compression line is" in text


def test_the_allow_command_suggests_auto_only_for_a_verb_whose_ceiling_is_auto():
    from clockbot.agent import rules
    from clockbot.profile.verbs import allow_word
    assert [allow_word(v) for v in ("compress_logs", "start", "restart", "rollback", "set_switch", "run_action",
                                    "scale", "nonsense", None)] == ["auto", "auto", "ask", "ask", "ask", "ask", "ask",
                                                                    "ask", "ask"]
    cand = rules.Candidate("compress_web", {}, "DiskFull", "when it is full")
    for verb, word in (("compress_logs", "auto"), ("start", "auto"), ("restart", "ask"), (None, "ask")):
        o = rules.CheckOutcome(cand, False, [{"name": "evidence", "state": "met"}], mode="watch", verb=verb)
        assert o.as_dict()["allow_cmd"] == f"python tools/setup.py allow compress_web {word}"
        assert f"allow compress_web {word}" in rules.held_why(o)
    assert "on its own" in rules.held_why(rules.CheckOutcome(cand, False, mode="watch", verb="compress_logs"))
    assert "after a yes" in rules.held_why(rules.CheckOutcome(cand, False, mode="watch", verb="restart"))
