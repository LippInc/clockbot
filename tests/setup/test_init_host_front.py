"""init-host fix run 2: the systemd draft honours `--front-door` (M3) and follows front-door's one same-host redirect for
IPv6 listeners and keeps its notes (L3).

The host draft is written by `init_host.render`; the front-door lines it adds are the Docker init's own (`front_impact`,
`front_readings`, `front_summary`, `front_decision`), so one reading of the contract (z33) holds for both installs.
"""
from __future__ import annotations

import http.server
import re
import socket
import threading

import pytest

from clockbot.profile import load
from clockbot.setup import init_docker as I
from clockbot.setup import init_host as H
from tests.setup import test_init_docker as TD
from tests.setup import test_init_front_door as F
from tests.setup import test_init_host_discover as T
from tests.setup import test_init_host_fix1 as HF
from tests.setup.test_init_host_discover import FakeHost

SITE = "https://www.example.com/"
MARK = re.compile(r"^#(?! \S)")          # the one style: a `#` in column 0, no single space after it (a note is `# ` and a word)
FRONT_LINE = '  - {reading: front_door, op: "==", value: 1}'


def run_host(tmp_path, args, host=None, ask=None, answers=None, containers=(), euid=0, name="clockbot.yaml", fetch=None):
    """`init --install host ...` with a fake host, a fake Docker and a fake front-door asker."""
    host = host or FakeHost()
    ask = ask or F.AskFront()
    said: list = []
    out = tmp_path / name
    keep = H._euid
    H._euid = lambda: euid
    try:
        code = I.main(["--install", "host", "--out", str(out), *args], run=T.Both(host, containers),
                      fetch=fetch or TD.Fetch(host.answers if answers is None else answers), read_file=host.read_file,
                      say=said.append, ask_front=ask)
    finally:
        H._euid = keep
    return code, (out.read_text(encoding="utf-8") if out.exists() else None), said, ask


# ---- M3: --front-door on the systemd branch ---------------------------------------------------------------------
def test_unit_with_front_door_asks_once_writes_the_impact_line_and_the_reading_and_loads(tmp_path):
    code, text, said, ask = run_host(tmp_path, ["--unit", "notes-web.service", "--front-door", SITE])
    assert code == 0, said
    assert ask.calls == [SITE]
    assert FRONT_LINE in text.split("\n")                                   # one service owns it: no for_s
    assert f'front_door: {{probe: "{SITE}", follow: true, samples: 2, fail_min: 2' in text
    prof = T.viability(tmp_path / "clockbot.yaml")
    assert "front_door" in prof.readings and any(c.reading == "front_door" for c in prof.impact)
    out = "\n".join(said)
    assert f"Front door: {SITE} asked once from this machine" in out
    assert "readings.front_door: written from your --front-door" in out


def test_two_units_give_the_front_door_impact_line_the_longest_start_s(tmp_path):
    code, text, said, ask = run_host(tmp_path, ["--unit", "notes-web.service", "--unit", "acme-api@1.service",
                                                "--front-door", SITE])
    assert code == 0, said
    assert '  - {reading: front_door, op: "==", value: 1, for_s: 120}' in text.split("\n")
    prof = T.viability(tmp_path / "clockbot.yaml")
    assert [c.for_s for c in prof.impact if c.reading == "front_door"] == [120]


def test_a_whole_host_read_with_front_door_writes_it_too(tmp_path):
    code, text, said, ask = run_host(tmp_path, ["--front-door", SITE])
    assert code == 0, said
    assert ask.calls == [SITE]
    assert '  - {reading: front_door, op: "==", value: 1, for_s: 120}' in text.split("\n")
    prof = T.viability(tmp_path / "clockbot.yaml")
    assert "front_door" in prof.readings


def test_a_front_door_that_did_not_answer_is_still_written_and_the_summary_says_so(tmp_path):
    ask = F.AskFront(ok=False, result="did not answer: timeout; check the URL", cause="timeout")
    code, text, said, _ = run_host(tmp_path, ["--unit", "notes-web.service", "--front-door", SITE], ask=ask)
    assert code == 0
    assert "front_door: {probe:" in text and "did not answer: timeout" in text
    assert "readings.front_door.probe: init got no 2xx" in "\n".join(said)
    T.viability(tmp_path / "clockbot.yaml")


def test_no_flag_leaves_the_commented_block_its_note_and_the_summary_line_and_asks_nothing(tmp_path):
    code, text, said, ask = run_host(tmp_path, ["--unit", "notes-web.service"])
    assert code == 0 and ask.calls == []
    lines = text.split("\n")
    assert "# Front door: nothing here watches the address your customers use; only the services' own health URLs above are" in lines
    assert "#  - {reading: front_door, op: \"==\", value: 1}" in lines
    assert "#readings:" in lines and any(ln.startswith("#  front_door: {probe: \"https://<your site>/\"") for ln in lines)
    note = next(ln for ln in lines if "each of the " in ln and "lines directly below this one" in ln)
    assert "first character (the #, nothing else)" in note
    out = "\n".join(said)
    assert "Front door: none written." in out
    assert "readings.front_door: a commented block of 3 lines" in out and "--front-door <url>" in out
    T.viability(tmp_path / "clockbot.yaml")                                  # as written it loads


def test_the_commented_front_block_switches_on_by_its_own_words_and_loads(tmp_path):
    code, text, said, ask = run_host(tmp_path, ["--unit", "notes-web.service"])
    lines = text.split("\n")
    n = int(re.search(r"each of the (\d+) lines directly below this one", text).group(1))
    first = next(i for i, ln in enumerate(lines) if "lines directly below this one" in ln) + 1
    assert n == 3
    for i in range(first, first + n):
        assert MARK.match(lines[i]), lines[i]
        lines[i] = lines[i][1:]                                              # the first character, nothing else
    edited = tmp_path / "on.yaml"
    edited.write_text("\n".join(lines).replace("https://<your site>/", SITE), encoding="utf-8", newline="\n")
    prof = load(edited)
    assert "front_door" in prof.readings and any(c.reading == "front_door" for c in prof.impact)


def test_a_front_door_with_no_service_health_url_starts_the_impact_list_and_the_log_lines_go_under_it(tmp_path):
    code, text, said, ask = run_host(tmp_path, ["--front-door", SITE], host=HF_DB_ONLY(), answers={})
    assert code == 0, said
    lines = text.split("\n")
    assert lines.count("impact:     # \"customers are fine\" when these hold; a missing value is unknown, never fine") == 1
    assert FRONT_LINE in lines and "#  - {reading: \"disk./var/log/mariadb.used_ratio\"" in " ".join(lines)
    T.viability(tmp_path / "clockbot.yaml")


def HF_DB_ONLY():
    return FakeHost(**HF.DB_ONLY)


def test_no_health_and_a_log_folder_and_no_flag_write_one_commented_impact_header_so_all_of_it_can_be_on(tmp_path):
    code, text, said, ask = run_host(tmp_path, [], host=HF_DB_ONLY(), answers={})
    assert code == 0, said
    lines = text.split("\n")
    assert len([ln for ln in lines if ln.startswith("#impact:")]) == 1          # one header, not one per writer
    assert "and of the `impact:` line above if it is still off" in text         # the block's note names it
    assert not [ln for ln in lines if ln.startswith("impact:")]
    on = [ln[1:] if MARK.match(ln) and "<service>" not in ln and not ln.startswith("#page:") else ln for ln in lines]
    p = tmp_path / "all_on.yaml"
    p.write_text("\n".join(on).replace("https://<your site>/", SITE), encoding="utf-8", newline="\n")
    prof = load(p)
    assert any(c.reading == "front_door" for c in prof.impact)
    assert any(c.reading == "disk./var/log/mariadb.used_ratio" for c in prof.impact)
    assert "compress_mariadb-galera" in prof.actions and "front_door" in prof.readings


def test_the_host_summary_counts_the_lines_of_the_block_it_names(tmp_path):
    code, text, said, ask = run_host(tmp_path, [], host=HF_DB_ONLY(), answers={})
    n = int(re.search(r"each of the (\d+) lines directly below this one", text).group(1))
    line = next(s for s in said if "readings.front_door" in s)
    assert f"{n} lines" in line, (n, line)
    assert n == 3      # the front line, #readings:, the probe line: one block; `#impact:` and the disk line (a folder may need mounting) are above


# ---- L3: an IPv6 listener's one same-host redirect, and the notes ------------------------------------------------
V6_HOST = dict(units=["acme-api@1.service"])


def v6_fetch(table):
    return F.Fetch3(table)


def test_a_redirect_from_an_ipv6_listener_to_the_same_host_is_followed_once(tmp_path):
    table = {"http://[::1]:8001/": (302, "http://[::1]:8001/login"), "http://[::1]:8001/login": 200}
    h = FakeHost(**V6_HOST)
    code, text, said, _ = run_host(tmp_path, ["--unit", "acme-api@1.service"], host=h, fetch=v6_fetch(table))
    assert code == 0, said
    assert 'health: "http://[::1]:8001/login"' in text
    T.viability(tmp_path / "clockbot.yaml")


def test_a_redirect_to_another_host_from_an_ipv6_listener_is_not_followed(tmp_path):
    table = {"http://[::1]:8001/": (302, "http://elsewhere.example:8001/login"), "http://elsewhere.example:8001/login": 200}
    h = FakeHost(**V6_HOST)
    code, text, said, _ = run_host(tmp_path, ["--unit", "acme-api@1.service"], host=h, fetch=v6_fetch(table))
    assert code == 0 and not [ln for ln in text.split("\n") if ln.startswith("    health:")]
    assert any("another host" in s for s in said)


def test_same_host_path_compares_an_ipv6_address_without_its_brackets():
    svc = I.Svc(name="unit-probe")
    assert I.same_host_path("http://[::1]:8001/login", svc, "[::1]", 8001, 8001) == "/login"
    assert I.same_host_path("http://[::1]:8002/login", svc, "[::1]", 8001, 8001) is None       # another port
    assert I.same_host_path("http://[::2]:8001/login", svc, "[::1]", 8001, 8001) is None       # another address
    assert I.same_host_path("http://127.0.0.1:8001/login", svc, "127.0.0.1", 8001, 8001) == "/login"


class Server6(http.server.HTTPServer):
    address_family = socket.AF_INET6


def serve6(handler):
    try:
        srv = Server6(("::1", 0), handler)
    except OSError:
        pytest.skip("no IPv6 loopback on this machine")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_the_ipv6_fetch_returns_the_location_of_a_redirect():
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/go":
                self.send_response(302)
                self.send_header("Location", "http://[::1]:1/login")
            else:
                self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = serve6(Handler)
    try:
        port = srv.server_address[1]
        r = H._fetch_v6(f"http://[::1]:{port}/go", 2.0)
        assert r[0] == 302 and isinstance(r[1], float) and I.location_of(r) == "http://[::1]:1/login"
        r = H.host_fetch(f"http://[::1]:{port}/plain", 2.0)
        assert r[0] == 200 and I.location_of(r) is None
        a, b = H.host_fetch(f"http://[::1]:{port}/plain", 2.0)             # still unpacks as the pair
        assert a == 200
    finally:
        srv.shutdown()
        srv.server_close()


def test_the_host_summary_keeps_the_notes_of_the_usual_paths(tmp_path):
    table = {"http://[::1]:8001/health": 401, "http://[::1]:8001/healthz": 200}
    h = FakeHost(**V6_HOST)
    code, text, said, _ = run_host(tmp_path, ["--unit", "acme-api@1.service"], host=h, fetch=v6_fetch(table))
    assert code == 0, said
    out = "\n".join(said)
    assert "unit acme-api@1.service: /health answered 401: it needs a login" in out
    assert 'health: "http://[::1]:8001/healthz"' in text


# ---- the host README says `init --install host --front-door https://your.site/` works with no Docker too ----------
class NoDocker:
    """A host with no `docker` program at all: the Docker command is not found (127), systemd answers."""

    def __init__(self, host):
        self.host = host

    def __call__(self, argv):
        return (127, "") if argv[0] == "docker" else self.host(argv)


def test_the_command_the_host_readme_shows_works_with_no_docker_program_at_all(tmp_path):
    host = FakeHost()
    ask = F.AskFront()
    said: list = []
    out = tmp_path / "clockbot.yaml"
    keep = H._euid
    H._euid = lambda: 0
    try:
        code = I.main(["--install", "host", "--front-door", "https://your.site/", "--out", str(out)], run=NoDocker(host),
                      fetch=TD.Fetch(host.answers), read_file=host.read_file, say=said.append, ask_front=ask)
    finally:
        H._euid = keep
    assert code == 0, said
    assert ask.calls == ["https://your.site/"]
    text = out.read_text(encoding="utf-8")
    assert 'platform: {kind: "systemd"' in text and 'front_door: {probe: "https://your.site/"' in text
    prof = T.viability(out)
    assert "front_door" in prof.readings and any(c.reading == "front_door" for c in prof.impact)
    assert "Front door: https://your.site/ asked once" in "\n".join(said)
