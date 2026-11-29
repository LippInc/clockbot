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
