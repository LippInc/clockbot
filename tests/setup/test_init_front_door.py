"""`init`: the front door, the health search that follows one same-host redirect, the boot time from the Docker
healthcheck, and the memory line (lane front-door). No real Docker; the front door is asked through a fake seam, and
the real asker runs only against servers this file starts on loopback."""
from __future__ import annotations

import re
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from clockbot.profile import load
from clockbot.readings.probe import _next_hop
from clockbot.setup import init_docker as I
from tests.setup.test_init_docker import Docker, Fetch, load_fixture, mk, read_files

URL = "https://www.example.com/"
AWS_KEY = "AKI" + "AABCDEFGHIJKLMNOP"      # the shape of an AWS key id, built here so no scanner reads it as a real one


# ---- helpers ------------------------------------------------------------------------------------------
class AskFront:
    """A fake front-door asker: answers `front` for any URL and records what it was asked."""

    def __init__(self, ok=True, result="answered 200 after 1 redirect", cause=""):
        self.calls: list = []
        self.ok, self.result, self.cause = ok, result, cause

    def __call__(self, url):
        self.calls.append(url)
        return I.Front(url, self.ok, self.result, self.cause)


class Fetch3(Fetch):
    """A fake `fetch` with a Location: `answers` maps a URL to a status or to (status, Location)."""

    def __call__(self, url, timeout_s):
        self.calls.append((url, timeout_s))
        a = self.answers.get(url)
        if a is None:
            return None
        status, loc = a if isinstance(a, tuple) else (a, None)
        return I.Answer((status, 0.012), loc)


def run(tmp_path, containers, fetch=None, args=(), ask=None, install="docker", name="clockbot.yaml"):
    docker = Docker(containers)
    said: list = []
    out = tmp_path / name
    ask = ask or AskFront()
    code = I.main(["--out", str(out), "--install", install, *args], run=docker, fetch=fetch or Fetch(),
                  read_file=read_files({}), say=said.append, ask_front=ask)
    return code, (out.read_text(encoding="utf-8") if out.exists() else None), said, ask


def web_db():
    return [mk("web-1", "web", exposed=(8000,), published={8000: 18000}),
            mk("db-1", "db", image="postgres:16", exposed=(5432,))]


def one_web(**kw):
    return [mk("web-1", "web", exposed=(8080,), published={8080: 18080}, **kw)]


WEB_OK = Fetch({"http://127.0.0.1:18000/": 200})


# ---- step 2: init --front-door ------------------------------------------------------------------------
@pytest.mark.parametrize("url,words", [
    ("https://user:pw@www.example.com/", "user info"),
    ("https://user@www.example.com/", "user info"),
    ("ftp://www.example.com/", "http or https"),
    ("www.example.com", "http or https"),
    ("tcp://www.example.com:80", "http or https"),
    ("https:///path", "no host"),
    ("https://www.example.com/a b", "no spaces"),
    ("https://www.example.com:99999/", "port"),
    ("https://www.example.com/" + "a" * 2000, "limit is 2000"),
    ("https://www.example.com/" + AWS_KEY, "looks like a secret"),
    ("https://www.example.com/x?key=sk-abcdefghijklmnop", "looks like a secret"),
    ("https://www.example.com/" + "aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bC1dE3fG5", "looks like a secret"),
    ("https://hooks.slack.com/services/T000/B000/XXXX", "looks like a secret"),
])
def test_a_front_door_url_that_is_not_usable_is_refused_naming_why_and_nothing_is_written(tmp_path, url, words):
    ask = AskFront()
    code, text, said, _ = run(tmp_path, web_db(), WEB_OK, ("--front-door", url), ask)
    assert code == 2 and text is None and ask.calls == []
    line = " ".join(said)
    assert "--front-door" in line and words in line, line
    for secret in (":pw@", AWS_KEY, "sk-abcdefghijklmnop", "aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bC1dE3fG5", "T000/B000"):
        assert secret not in line, secret                                                # the secret is never echoed


def test_the_front_door_refusal_uses_the_loaders_one_secret_rule():
    import importlib
    loader = importlib.import_module("clockbot.profile.load")      # the module (the package's `load` is its function)
    assert I.secret_rule is loader.secret_rule          # not a copy: the same function object


@pytest.mark.parametrize("install", ["docker", "host"])
def test_a_usable_url_is_asked_once_and_written_with_its_impact_line_and_the_file_loads(tmp_path, install):
    ask = AskFront(True, "answered 200 after 1 redirect")
    code, text, said, _ = run(tmp_path, web_db(), WEB_OK, ("--front-door", URL), ask, install)
    assert code == 0 and ask.calls == [URL]
    assert ('front_door: {probe: "https://www.example.com/", follow: true, samples: 2, fail_min: 2, '
            'label: "the site as a customer reaches it"}') in text
    assert '- {reading: front_door, op: "==", value: 1, for_s: 120}' in text           # two services: for_s as long as start_s
    assert "# the front door, from --front-door. init asked it once from this machine: answered 200 after 1 redirect" in text
    p = load(tmp_path / "clockbot.yaml")
    r = p.readings["front_door"]
    assert (r.probe, r.follow, r.samples, r.fail_min, r.label) == (URL, True, 2, 2, "the site as a customer reaches it")
    assert [c.reading for c in p.impact] == ["web.up", "front_door"]
    assert any("Front door: https://www.example.com/" in line and "answered 200 after 1 redirect" in line for line in said)


def test_a_front_door_that_does_not_answer_is_a_note_in_the_file_and_never_a_stop(tmp_path):
    ask = AskFront(False, "did not answer: connect refused; check the URL", "connect refused")
    code, text, said, _ = run(tmp_path, web_db(), WEB_OK, ("--front-door", URL), ask)
    assert code == 0
    assert "init asked it once from this machine: did not answer: connect refused; check the URL" in text
    load(tmp_path / "clockbot.yaml")
    assert any("readings.front_door.probe: init got no 2xx" in line and "connect refused" in line for line in said)


def test_an_asker_that_raises_is_a_note_never_a_stop(tmp_path):
    def boom(url):
        raise RuntimeError("secret detail that must not print")

    code, text, said, _ = run(tmp_path, web_db(), WEB_OK, ("--front-door", URL), boom)
    assert code == 0 and "did not answer: RuntimeError; check the URL" in text
    assert "secret detail" not in text + " ".join(said)
    load(tmp_path / "clockbot.yaml")


def test_with_no_flag_the_block_is_commented_out_and_the_note_says_only_the_health_urls_are_watched(tmp_path):
    ask = AskFront()
    code, text, said, _ = run(tmp_path, web_db(), WEB_OK, (), ask)
    assert code == 0 and ask.calls == []
    assert "\n#readings:\n" in text and '\n#  front_door: {probe: "https://<your site>/", follow: true, samples: 2, fail_min: 2, ' in text
    assert '\n#  - {reading: front_door, op: "==", value: 1, for_s: 120}\n' in text
    assert "only the services' own health URLs" in text
    p = load(tmp_path / "clockbot.yaml")
    assert "front_door" not in p.readings and [c.reading for c in p.impact] == ["web.up"]
    assert any(line.startswith("Front door: none written. Only the services' own health URLs are watched") for line in said)


def test_with_a_front_door_and_no_service_health_the_impact_list_is_just_the_front_door(tmp_path):
    code, text, _s, _ = run(tmp_path, web_db(), Fetch(), ("--front-door", URL))
    assert code == 0
    p = load(tmp_path / "clockbot.yaml")
    assert [c.reading for c in p.impact] == ["front_door"]


def test_the_front_door_line_of_a_file_with_several_services_carries_for_s_and_check_does_not_warn(tmp_path):
    from clockbot.setup.check import impact_warnings
    code, text, _s, _ = run(tmp_path, web_db(), WEB_OK, ("--front-door", URL))
    assert code == 0 and '- {reading: front_door, op: "==", value: 1, for_s: 120}' in text
    assert "to silence it" not in text
    p = load(tmp_path / "clockbot.yaml")
    assert next(c for c in p.impact if c.reading == "front_door").for_s == 120
    assert impact_warnings(p) == []


def test_for_s_follows_the_longest_start_s_the_file_writes(tmp_path):
    from clockbot.setup.check import impact_warnings
    containers = [mk("web-1", "web", exposed=(8000,), published={8000: 18000}, healthcheck={"Test": ["CMD", "true"], "StartPeriod": 300 * 10**9}),
                  mk("db-1", "db", image="postgres:16", exposed=(5432,))]
    code, text, _s, _ = run(tmp_path, containers, WEB_OK, ("--front-door", URL))
    assert code == 0 and "start_s: 300" in text and '- {reading: front_door, op: "==", value: 1, for_s: 300}' in text
    p = load(tmp_path / "clockbot.yaml")
    assert p.services["web"].start_s == 300 and impact_warnings(p) == []


def test_one_service_keeps_the_front_door_line_without_for_s_and_check_does_not_warn(tmp_path):
    from clockbot.setup.check import impact_warnings
    code, text, _s, _ = run(tmp_path, one_web(), WEB_OK, ("--front-door", URL))
    assert code == 0 and '- {reading: front_door, op: "==", value: 1}' in text and "for_s" not in text
    assert impact_warnings(load(tmp_path / "clockbot.yaml")) == []


def test_the_commented_no_flag_impact_line_of_several_services_carries_for_s_too(tmp_path):
    code, text, _s, _ = run(tmp_path, web_db(), WEB_OK, ())
    assert code == 0 and 'value: 1, for_s: 120}' in text


def follow_the_note(text, url):
    """Do exactly what the no-flag block says: write the public URL where it says `https://<your site>/`, then delete
    the `#` that is the first character of each of the N lines directly below the note's last line, and nothing else."""
    lines = text.split("\n")
    at = next(i for i, ln in enumerate(lines) if "lines directly below this one" in ln)
    n = int(re.search(r"each of the (\d+) lines directly below this one", lines[at]).group(1))
    if "and of the `impact:` line above" in lines[at]:             # the note names one more line: the file's one `#impact:`
        j = max(i for i in range(at) if lines[i] == "#impact:")
        lines[j] = lines[j][1:]
    for i in range(at + 1, at + 1 + n):
        assert lines[i].startswith("#"), lines[i]
        lines[i] = lines[i][1:]
    return "\n".join(lines).replace("https://<your site>/", url)


def test_following_the_no_flag_note_literally_gives_a_file_that_loads_with_the_front_door(tmp_path):
    from clockbot.setup.check import impact_warnings
    cases = {"one service with a health url": (one_web(), Fetch({"http://127.0.0.1:18080/": 200}), ["web.up", "front_door"]),
             "two services": (web_db(), WEB_OK, ["web.up", "front_door"]),
             "no service has a health url": (web_db(), Fetch(), ["front_door"]),
             "one service, no health url": (one_web(), Fetch(), ["front_door"])}
    for name, (containers, fetch, impact) in cases.items():
        code, text, _s, _ = run(tmp_path, containers, fetch, (), name=name.replace(" ", "_") + ".yaml")
        assert code == 0, name
        edited = tmp_path / ("edited_" + name.replace(" ", "_") + ".yaml")
        edited.write_text(follow_the_note(text, "https://www.example.com/"), encoding="utf-8", newline="\n")
        p = load(edited)
        r = p.readings["front_door"]
        assert (r.probe, r.follow) == ("https://www.example.com/", True), name
        assert [c.reading for c in p.impact] == impact, name
        assert impact_warnings(p) == [], name


def test_following_the_note_in_the_host_skeleton_gives_a_file_that_loads_with_the_front_door(tmp_path):
    code, text, _s, _ = run(tmp_path, [], None, (), AskFront(), "host")
    assert code == 0
    edited = tmp_path / "edited.yaml"
    edited.write_text(follow_the_note(text, "https://www.example.com/"), encoding="utf-8", newline="\n")
    p = load(edited)
    assert p.readings["front_door"].follow is True and [c.reading for c in p.impact] == ["front_door"]


def test_the_note_starts_an_impact_list_only_when_the_file_has_none(tmp_path):
    _c, with_list, _s, _ = run(tmp_path, web_db(), WEB_OK, (), name="a.yaml")
    _c, without, _s, _ = run(tmp_path, web_db(), Fetch(), (), name="b.yaml")
    assert "\n#impact:\n" not in with_list and "and of the `impact:` line above" not in with_list
    assert without.count("\n#impact:\n") == 1 and "and of the `impact:` line above" in without
    assert "\n#  - {reading: front_door" in without              # the front line goes under that one header, not under its own


def test_the_host_skeleton_takes_the_front_door_too(tmp_path):
    ask = AskFront(True, "answered 200")
    code, text, said, _ = run(tmp_path, [], None, ("--front-door", URL), ask, "host")
    assert code == 0 and ask.calls == [URL]
    p = load(tmp_path / "clockbot.yaml")
    assert p.readings["front_door"].follow is True and [c.reading for c in p.impact] == ["front_door"]
    assert any(line.startswith("Front door: https://www.example.com/") for line in said)


def test_the_host_skeleton_without_the_flag_has_the_commented_block_and_loads(tmp_path):
    code, text, said, _ = run(tmp_path, [], None, (), AskFront(), "host")
    assert code == 0 and "\n#readings:\n" in text and "front_door" not in load(tmp_path / "clockbot.yaml").readings
    assert any(line.startswith("Front door: none written") for line in said)


# ---- the real asker (loopback servers) ---------------------------------------------------------------
class Site:
    def __init__(self, route):
        self.seen: list = []
        site = self

        class H(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                site.seen.append(self.path)
                status, headers = route(self.path)
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def url(self, path="/", host="127.0.0.1"):
        return f"http://{host}:{self.port}{path}"


@pytest.fixture
def site():
    made: list = []

    def make(route):
        s = Site(route)
        made.append(s)
        return s

    yield make
    for s in made:
        s.close()


def test_the_real_asker_follows_a_same_host_redirect_and_counts_it(site):
    s = site(lambda p: (302, {"Location": "/login/"}) if p == "/" else (200, {}))
    f = I.ask_front_door(s.url())
    assert f.ok and f.result == "answered 200 after 1 redirect" and s.seen == ["/", "/login/"]
    assert I.ask_front_door(site(lambda p: (200, {})).url()).result == "answered 200"


def test_the_real_asker_names_a_redirect_to_another_host_and_asks_nobody_else(site):
    other = site(lambda p: (200, {}))
    s = site(lambda p: (301, {"Location": other.url("/x", host="localhost")}))
    f = I.ask_front_door(s.url())
    assert not f.ok and "another host name (localhost)" in f.result and f.result.endswith("; check the URL")
    assert other.seen == []


def test_the_real_asker_gives_up_after_five_redirects_and_on_a_last_3xx_or_error(site):
    s = site(lambda p: (302, {"Location": "/r" + str(int(p[2:] or 0) + 1) if p.startswith("/r") else "/r1"}))
    f = I.ask_front_door(s.url())
    assert not f.ok and "more than 5 redirects" in f.result
    assert "ended on 304" in I.ask_front_door(site(lambda p: (304, {})).url()).result
    assert "http 503" in I.ask_front_door(site(lambda p: (503, {})).url()).result


def test_the_real_asker_reports_a_refused_connection_a_timeout_and_a_tls_failure(site):
    with socket.socket() as dead:
        dead.bind(("127.0.0.1", 0))
        port = dead.getsockname()[1]
    assert "did not answer" in I.ask_front_door(f"http://127.0.0.1:{port}/", 5).result
    slow = site(lambda p: (time.sleep(1.5) or (200, {})))
    t0 = time.monotonic()
    f = I.ask_front_door(slow.url(), 0.4)
    assert not f.ok and "timeout" in f.result and time.monotonic() - t0 < 1.2
    plain = site(lambda p: (200, {}))
    f = I.ask_front_door(f"https://127.0.0.1:{plain.port}/", 3)
    assert not f.ok and "certificate or TLS" in f.result


@pytest.mark.parametrize("here,loc", [
    ("http://a.example/", "https://a.example/"), ("http://a.example/", "https://A.EXAMPLE/x?y=1"),
    ("http://a.example/", "/login/"), ("http://a.example:8080/", "https://a.example/"),
    ("http://a.example:8080/", "https://a.example:443/"), ("http://a.example:8080/", "https://a.example:8080/"),
    ("https://a.example/", "http://a.example/"), ("http://a.example/", "https://b.example/"),
    ("http://a.example/", "https://www.a.example/"), ("http://a.example:8080/", "https://a.example:9443/"),
    ("http://a.example/", "login"), ("http://a.example/", "//b.example/"), ("http://a.example/", "mailto:x@a.example"),
    ("http://a.example/", "http://a.example:99999/"), ("http://a.example/", "http://u@a.example/"),
    ("http://a.example/", None), ("http://a.example/", "  "), ("http://a.example/", "/a\r\nb"),
    ("http://a.example/", "ftp://a.example/"), ("http://a.example:81/", "http://a.example:81/x"),
    ("http://a.example:8080/", "/login/"), ("https://a.example:8443/", "/y"),
    ("https://a.example:8443/", "https://a.example/"), ("http://a.example:8080/", "http://a.example/"),
    ("http://[::1]:8080/", "http://[::1]:8080/y"),
])
def test_inits_redirect_rule_is_the_readings_rule(here, loc):
    # init may not import httpx, so its follower is its own code: this table keeps the two from drifting apart
    assert I.front_next_hop(here, loc) == _next_hop(here, loc)


# ---- step 3: the health search follows one same-host redirect ------------------------------------------
def health_of(tmp_path, containers, fetch, name="clockbot.yaml"):
    code, text, said, _ = run(tmp_path, containers, fetch, name=name)
    assert code == 0
    return text, said


def test_an_app_whose_slash_answers_302_to_a_login_page_that_answers_200_gets_that_page_as_its_health_url(tmp_path):
    fetch = Fetch3({"http://127.0.0.1:18080/": (302, "/login/?next=/"), "http://127.0.0.1:18080/login/": 200,
                    "http://127.0.0.1:18080/health": 404})
    text, said = health_of(tmp_path, one_web(), fetch)
    assert 'health: "http://web:8080/login/"' in text
    assert any("service web: / answered 302 to /login/, which answered 200" in line for line in said), said
    p = load(tmp_path / "clockbot.yaml")
    assert p.services["web"].health == "http://web:8080/login/"
    assert [c.reading for c in p.impact] == ["web.up"]
    asked = [u for u, _t in fetch.calls]
    assert asked.count("http://127.0.0.1:18080/login/") == 1                       # asked once, not followed on


def test_a_redirect_with_an_absolute_location_on_the_same_host_is_followed(tmp_path):
    for loc in ("http://127.0.0.1:18080/login/", "http://web:8080/login/", "http://WEB:18080/login/"):
        fetch = Fetch3({"http://127.0.0.1:18080/": (301, loc), "http://127.0.0.1:18080/login/": 200})
        text, _ = health_of(tmp_path, one_web(), fetch, name="a.yaml")
        assert 'health: "http://web:8080/login/"' in text, loc


@pytest.mark.parametrize("loc,hp,cp,expect", [
    ("http://web/login/", 18080, 80, "/login/"),            # no port in the URL means 80, the container port here
    ("http://web:80/login/", 18080, 80, "/login/"),
    ("http://web:9999/login/", 18080, 80, None),
    ("http://web/login/", 18080, 8080, None),               # 80 is neither of this service's ports
    ("http://web/login/", 80, 8080, "/login/"),             # ... unless 80 is the host port
    ("http://127.0.0.1/login/", 80, 8080, "/login/"),       # the asked address with the host port 80
    ("http://127.0.0.1/login/", 18080, 80, None),           # 80 is the container port: not reachable on the host address
    ("http://127.0.0.1:80/login/", 18080, 80, None),
    ("http://127.0.0.1:18080/login/", 18080, 80, "/login/"),
    ("http://web:18080/login/", 18080, 80, "/login/"),
    ("https://web/login/", 18080, 80, None),
    ("http://other/login/", 18080, 80, None),
])
def test_an_absolute_location_is_taken_only_with_the_port_its_host_is_reached_on(loc, hp, cp, expect):
    assert I.same_host_path(loc, I.Svc(name="web"), "127.0.0.1", hp, cp) == expect


def test_a_redirect_to_the_service_name_with_no_port_is_followed_when_the_container_port_is_80(tmp_path):
    fetch = Fetch3({"http://127.0.0.1:18080/": (301, "http://web/login/"), "http://127.0.0.1:18080/login/": 200})
    containers = [mk("web-1", "web", exposed=(80,), published={80: 18080})]
    text, said = health_of(tmp_path, containers, fetch)
    assert load(tmp_path / "clockbot.yaml").services["web"].health == "http://web:80/login/"
    assert any("/ answered 301 to /login/, which answered 200" in line for line in said), said


@pytest.mark.parametrize("loc", [
    "http://other.example/login/", "https://127.0.0.1:18080/login/", "http://127.0.0.1:9999/login/",
    "//other.example/login/", "login/", "/login/../x", "/a%20b", "/" + "aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bC1dE3fG5",
])
def test_a_redirect_to_another_host_or_a_path_init_would_not_copy_is_not_followed(tmp_path, loc):
    fetch = Fetch3({"http://127.0.0.1:18080/": (302, loc), "http://127.0.0.1:18080/login/": 200})
    text, said = health_of(tmp_path, one_web(), fetch)
    assert "health:" not in uncommented(text)
    assert [u for u, _t in fetch.calls if u.endswith("/login/") or "other" in u] == []        # nobody else was asked
    assert any("answered 302 to another host, another port or a path init does not copy: not followed" in line
               for line in said)


def uncommented(text):
    return [ln for ln in text.splitlines() if not ln.lstrip().startswith("#") and ln.strip().startswith("health")]


def test_a_401_or_403_is_never_taken_as_health_and_the_path_is_named(tmp_path):
    fetch = Fetch3({"http://127.0.0.1:18080/health": 403, "http://127.0.0.1:18080/status": 401})
    text, said = health_of(tmp_path, one_web(), fetch)
    assert uncommented(text) == []
    assert any("/health answered 403: it needs a login" in line and "/status answered 401: it needs a login" in line
               for line in said), said


def test_a_redirect_whose_target_needs_a_login_or_does_not_answer_is_named_not_taken(tmp_path):
    fetch = Fetch3({"http://127.0.0.1:18080/": (302, "/login/"), "http://127.0.0.1:18080/login/": 403})
    text, said = health_of(tmp_path, one_web(), fetch)
    assert uncommented(text) == []
    assert any("/ answered 302 to /login/, which answered 403: it needs a login" in line for line in said), said
    fetch = Fetch3({"http://127.0.0.1:18080/": (302, "/login/")})
    _t, said = health_of(tmp_path, one_web(), fetch, name="b.yaml")
    assert any("/ answered 302 to /login/, which did not answer" in line for line in said), said


def test_a_direct_2xx_is_preferred_over_a_followed_redirect(tmp_path):
    fetch = Fetch3({"http://127.0.0.1:18080/status": (302, "/login/"), "http://127.0.0.1:18080/login/": 200,
                    "http://127.0.0.1:18080/": 200})
    text, _ = health_of(tmp_path, one_web(), fetch)
    assert 'health: "http://web:8080/"' in text and ("http://127.0.0.1:18080/login/", 2.0) not in fetch.calls


def test_a_redirect_to_itself_or_a_loop_is_asked_once_and_ends(tmp_path):
    fetch = Fetch3({"http://127.0.0.1:18080/": (302, "/"), "http://127.0.0.1:18080/health": (301, "/health/"),
                    "http://127.0.0.1:18080/health/": (301, "/health")})
    text, _ = health_of(tmp_path, one_web(), fetch)
    assert uncommented(text) == []
    assert len([u for u, _t in fetch.calls if u.endswith("/health/")]) == 1


def test_a_plain_three_tuple_answer_with_a_location_is_read_too(tmp_path):
    class Plain:
        calls: list = []

        def __call__(self, url, timeout_s):
            return {"http://127.0.0.1:18080/": (302, 0.01, "/login/"), "http://127.0.0.1:18080/login/": (200, 0.01)}.get(url)

    text, _ = health_of(tmp_path, one_web(), Plain())
    assert 'health: "http://web:8080/login/"' in text


def test_the_real_fetch_returns_the_location_header_and_still_unpacks_as_two_values(site):
    s = site(lambda p: (302, {"Location": "/login/?next=/"}) if p == "/health" else (200, {}))
    st, took = I.default_fetch(s.url("/health"), 2.0)
    assert st == 302 and took >= 0
    a = I.default_fetch(s.url("/health"), 2.0)
    assert a.location == "/login/?next=/" and I.location_of(a) == "/login/?next=/"
    assert I.default_fetch(s.url("/other"), 2.0).location is None


# ---- step 4: start_s from the Docker healthcheck -------------------------------------------------------
def hc(seconds, test=("CMD", "true")):
    return {"Test": list(test), "StartPeriod": int(seconds * 1_000_000_000)}


def start_of(tmp_path, healthcheck, name="clockbot.yaml"):
    containers = [mk("web-1", "web", exposed=(8000,), published={8000: 18000}, healthcheck=healthcheck)]
    code, text, said, _ = run(tmp_path, containers, WEB_OK, name=name)
    assert code == 0
    return text, said, load(tmp_path / name)


@pytest.mark.parametrize("seconds,expect", [(200, 200), (205, 210), (121, 130), (900, 600), (600, 600), (601, 600)])
def test_a_start_period_over_120_s_gives_start_s_rounded_up_to_10_s_at_most_600(tmp_path, seconds, expect):
    text, said, p = start_of(tmp_path, hc(seconds))
    assert f"    start_s: {expect}   # from its Docker healthcheck start_period" in text
    assert p.services["web"].start_s == expect


def test_a_start_period_over_the_files_limit_says_so_in_the_comment(tmp_path):
    text, _, _ = start_of(tmp_path, hc(900))
    assert "start_s: 600   # from its Docker healthcheck start_period; its start_period is 900 s, over the file's limit of 600 s" in text


@pytest.mark.parametrize("seconds", [90, 120])
def test_a_start_period_at_or_below_120_s_gives_no_key_and_the_note_says_the_default_covers_it(tmp_path, seconds):
    text, said, p = start_of(tmp_path, hc(seconds))
    assert "start_s" not in "".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    assert p.services["web"].start_s == 120
    assert any(f"its Docker healthcheck start_period is {seconds} s; the 120 s default for start_s covers it" in line
               for line in said), said


@pytest.mark.parametrize("healthcheck", [None, {"Test": ["NONE"]}, {"Test": ["CMD", "true"]},
                                         {"Test": ["CMD", "true"], "StartPeriod": 0}])
def test_no_healthcheck_or_no_start_period_gives_nothing_new(tmp_path, healthcheck):
    text, said, _ = start_of(tmp_path, healthcheck)
    assert "start_s" not in text and not any("start_period" in line for line in said)


def test_the_largest_start_period_of_a_services_containers_counts(tmp_path):
    containers = [mk("web-1", "web", exposed=(8000,), published={8000: 18000}, healthcheck=hc(150)),
                  mk("web-2", "web", exposed=(8000,), published={8000: 18000}, healthcheck=hc(300))]
    code, text, _s, _ = run(tmp_path, containers, WEB_OK)
    assert code == 0 and "start_s: 300" in text


# ---- step 5: the memory line for a container with no limit ---------------------------------------------
def test_init_says_a_container_with_no_memory_limit_is_read_against_the_hosts_memory_and_no_line_claims_memoryhigh_cannot_fire(tmp_path):
    # train9b (lead call): `init` keeps its memory lines, and they are true. A container with no limit is read against the
    # host's memory (clockbot/drivers/docker.py `_memory_ratio`, `memory_ratio_of: "host"`; deploy/docker/README.md), so
    # the no-limit line names the host's memory and no line, in the draft or the summary, says MemoryHigh cannot fire.
    # The draft itself has no memory text: a container with no limit and one with a 512 MB limit get the same file.
    plain = mk("web-1", "web", exposed=(8000,), published={8000: 18000})
    limited = mk("web-1", "web", exposed=(8000,), published={8000: 18000})
    limited["HostConfig"]["Memory"] = 512 * 1024 * 1024
    a = run(tmp_path, [plain], WEB_OK, name="a.yaml")
    b = run(tmp_path, [limited], WEB_OK, name="b.yaml")
    assert a[1] == b[1]
    for out in (a, b):
        text = (out[1] + "\n".join(out[2])).lower()
        assert "cannot fire" not in text and "memoryhigh cannot" not in text
    nolimit = [x for x in a[2] if x.startswith("  web: no memory limit set")]
    assert len(nolimit) == 1 and "against the host's memory" in nolimit[0], a[2]
    assert not any(x.startswith("  web: no memory limit") for x in b[2]), b[2]
