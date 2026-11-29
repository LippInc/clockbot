"""A probe reading with `follow: true` (contract z33): the customer-path check that follows redirects.

Every case runs against a real local HTTP server (loopback, no internet). Nothing listens on port 443 of the loopback
address, so a redirect to `https://127.0.0.1/` is a dead https address, the way a changed `url` sends customers to one.
"""
from __future__ import annotations

import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from clockbot.profile.schema import Reading
from clockbot.readings import probe as probe_mod
from clockbot.readings.probe import _next_hop, probe_reading

NOW = 1_000.0


class Site:
    """A local HTTP server. `route(path, n)` answers `(status, headers, sleep_s)` for the n-th (1-based) request of that path."""

    def __init__(self, route):
        self.route = route
        self.seen: list[str] = []
        self.count: dict[str, int] = {}
        site = self

        class H(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                site.seen.append(self.path)
                n = site.count[self.path] = site.count.get(self.path, 0) + 1
                status, headers, nap = site.route(self.path, n)
                if nap:
                    time.sleep(nap)
                try:
                    self.send_response(status)
                    for k, v in headers.items():
                        self.send_header(k, v)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                except OSError:
                    pass

            def log_message(self, *a):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()

    def url(self, path="/", host="127.0.0.1"):
        return f"http://{host}:{self.port}{path}"


def redirect(location, status=301):
    return status, {"Location": location}, 0


def reading(url, **kw):
    return Reading(probe=url, **kw)


async def read(url, **kw):
    async with httpx.AsyncClient() as http:
        return await probe_reading(url, http, NOW, "front_door", reading(url, **kw))


async def timed(url, **kw):
    """(value, seconds the read took): the client is built first, its set-up is not the probe's time."""
    async with httpx.AsyncClient() as http:
        t0 = time.monotonic()
        v = await probe_reading(url, http, NOW, "front_door", reading(url, **kw))
        return v, time.monotonic() - t0


@pytest.fixture(autouse=True, scope="module")
def nothing_on_443():
    with socket.socket() as s:
        s.settimeout(1)
        if s.connect_ex(("127.0.0.1", 443)) == 0:
            pytest.skip("something listens on 127.0.0.1:443 here; the dead-https cases need it free")


# ---- the drill-2 case: the front door sends customers to a https address that does not work ----------------------
async def test_a_301_to_a_dead_https_address_reads_up_without_follow():
    with Site(lambda p, n: redirect("https://127.0.0.1/")) as s:
        v = await read(s.url())
    assert v.value == 1  # today's rule, kept: 200-399 is up


async def test_a_301_to_a_dead_https_address_reads_down_with_follow_and_names_the_hop():
    with Site(lambda p, n: redirect("https://127.0.0.1/")) as s:
        v = await read(s.url(), follow=True, timeout_s=6.0)  # a refused connect to loopback takes about 2 s on Windows
    assert v.value == 0 and v.state == "ok"
    assert v.cause == "redirect"  # never a connect-class cause: Clockbot reached the first hop, it is not blind
    assert v.why == "301 to https://127.0.0.1/ then connect refused", v.why


async def test_a_302_then_a_200_on_the_same_host_reads_up():
    def route(p, n):
        return redirect("/login/", 302) if p == "/" else (200, {}, 0)

    with Site(route) as s:
        v = await read(s.url(), follow=True)
    assert v.value == 1 and s.seen == ["/", "/login/"]


async def test_a_plain_200_reads_up_with_follow_and_asks_once():
    with Site(lambda p, n: (200, {}, 0)) as s:
        v = await read(s.url(), follow=True)
    assert v.value == 1 and s.seen == ["/"] and v.why is None


async def test_a_redirect_to_another_host_name_reads_down_and_that_host_gets_no_request():
    with Site(lambda p, n: (200, {}, 0)) as other:
        with Site(lambda p, n: redirect(other.url("/x", host="localhost"))) as s:
            v = await read(s.url(), follow=True)
        assert v.value == 0 and v.cause == "redirect", v
        assert "another host name (localhost)" in v.why, v.why
        assert other.seen == [], "the other host's server was asked"


async def test_a_redirect_to_another_host_name_on_the_same_port_sends_that_host_no_request():
    # both names are on one port, so the port rule cannot stop the hop: only the same-host check does
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.host)
        if request.url.host == "a.example":
            return httpx.Response(301, headers={"Location": "http://b.example/"})
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        rd = reading("http://a.example/", follow=True, samples=1, fail_min=1)
        v = await probe_reading("http://a.example/", http, NOW, "front_door", rd)
    assert asked == ["a.example"], asked
    assert v.value == 0 and v.cause == "redirect" and "another host name (b.example)" in v.why, v


async def test_five_redirects_are_followed_the_sixth_reads_down():
    def route(chain):
        def r(p, n):
            i = int(p[2:]) if p.startswith("/r") else 0
            return redirect(f"/r{i + 1}") if i < chain else (200, {}, 0)
        return r

    with Site(route(5)) as s:  # / then /r1../r5 : 5 redirects, the 6th request answers 200
        assert (await read(s.url(), follow=True)).value == 1
    with Site(route(6)) as s:  # a 6th redirect
        v = await read(s.url(), follow=True)
        assert v.value == 0 and v.cause == "redirect" and "more than 5 redirects" in v.why, v
        assert len(s.seen) == 6, s.seen  # the 6th answer is read, never followed


@pytest.mark.parametrize("status", [300, 304, 305, 306])
async def test_a_last_answer_that_is_3xx_reads_down(status):
    with Site(lambda p, n: (status, {}, 0)) as s:
        v = await read(s.url(), follow=True)
    assert v.value == 0 and v.cause == "redirect" and f"ended on {status}" in v.why, v


async def test_a_304_after_a_redirect_reads_down():
    with Site(lambda p, n: redirect("/b") if p == "/" else (304, {}, 0)) as s:
        v = await read(s.url(), follow=True)
    assert v.value == 0 and v.why == "301 to http://127.0.0.1:%d/b then ended on 304" % s.port, v.why


@pytest.mark.parametrize("status", [404, 500, 503])
async def test_a_last_answer_that_is_an_error_reads_down_with_no_cause(status):
    with Site(lambda p, n: redirect("/b") if p == "/" else (status, {}, 0)) as s:
        v = await read(s.url(), follow=True)
    assert v.value == 0 and v.cause is None and f"http {status}" in v.why, v


@pytest.mark.parametrize("headers,words", [
    ({}, "a redirect with no Location"),
    ({"Location": "login/"}, "not an absolute or path URL"),
    ({"Location": "//elsewhere.example/x"}, "not an absolute or path URL"),
    ({"Location": "ftp://127.0.0.1/x"}, "not an absolute or path URL"),
    ({"Location": "http://user:pw@127.0.0.1/x"}, "a Location with user info"),
])
async def test_a_location_that_is_not_an_absolute_or_path_url_reads_down(headers, words):
    with Site(lambda p, n: (302, headers, 0)) as s:
        v = await read(s.url(), follow=True)
    assert v.value == 0 and v.cause == "redirect" and words in v.why, v
    assert "pw" not in v.why


# ---- one deadline for all hops -----------------------------------------------------------------------------------
async def test_all_hops_share_the_samples_timeout():
    def route(p, n):  # two hops that each answer within 1 s, together over it
        return (302, {"Location": "/b"}, 0.7) if p == "/" else (200, {}, 0.7)

    with Site(route) as s:
        v, took = await timed(s.url(), follow=True, timeout_s=1.0)
    assert v.value == 0 and v.cause is None and v.why.endswith("then timeout"), v
    assert took < 1.0 + 0.4, took  # the sum of the hops, not 5 x timeout_s


async def test_a_server_that_sleeps_on_hop_two_stays_under_the_timeout():
    def route(p, n):
        return redirect("/b") if p == "/" else (200, {}, 5)

    with Site(route) as s:
        v, took = await timed(s.url(), follow=True, timeout_s=0.5)
    assert v.value == 0 and "timeout" in v.why and took < 0.5 + 0.4, (v, took)


# ---- sampling and causes ----------------------------------------------------------------------------------------
async def test_two_samples_two_failures_make_the_reading_down():
    with Site(lambda p, n: redirect("https://127.0.0.1/")) as s:
        v = await read(s.url(), follow=True, samples=2, fail_min=2, gap_s=0.1)
        assert v.value == 0 and v.cause == "redirect" and len(s.seen) == 2


async def test_one_failed_sample_of_two_is_up_when_fail_min_is_two():
    def route(p, n):
        return redirect("https://127.0.0.1/") if n == 1 else (200, {}, 0)

    with Site(route) as s:
        v = await read(s.url(), follow=True, samples=2, fail_min=2, gap_s=0.1)
    assert v.value == 1


async def test_a_first_hop_that_does_not_connect_keeps_the_connect_cause():
    # Clockbot itself may be blind here: this is today's rule, a connect-class cause the blind check reads
    with socket.socket() as dead:
        dead.bind(("127.0.0.1", 0))
        port = dead.getsockname()[1]
    v = await read(f"http://127.0.0.1:{port}/", follow=True)
    assert v.value == 0 and v.cause in ("refused", "connect")


async def test_https_to_a_port_that_does_not_speak_tls_reads_down_with_the_tls_cause():
    with Site(lambda p, n: (200, {}, 0)) as s:
        v = await read(f"https://127.0.0.1:{s.port}/", follow=True)
    assert v.value == 0 and v.cause == "tls", v


# ---- the redirect rule, as a table ------------------------------------------------------------------------------
@pytest.mark.parametrize("here,loc,expect", [
    ("http://a.example/", "https://a.example/", "https://a.example/"),
    ("http://a.example/", "https://A.EXAMPLE/x?y=1", "https://a.example/x?y=1"),
    ("http://a.example/", "/login/", "http://a.example/login/"),
    ("http://a.example:8080/", "/login/", "http://a.example:8080/login/"),
    ("http://a.example:8080/", "https://a.example/", "https://a.example/"),           # the https default port
    ("http://a.example:8080/", "https://a.example:443/", "https://a.example:443/"),
    ("http://a.example:8080/", "https://a.example:8080/", "https://a.example:8080/"),  # the port as it was written
    ("https://a.example/", "https://a.example:443/x", "https://a.example:443/x"),
    ("http://a.example/", "http://a.example:80/", "http://a.example:80/"),
])
def test_next_hop_follows_the_same_host(here, loc, expect):
    assert _next_hop(here, loc) == (expect, None)


@pytest.mark.parametrize("here,loc,why", [
    ("http://a.example/", "https://b.example/", "another host name (b.example)"),
    ("http://a.example/", "https://www.a.example/", "another host name (www.a.example)"),
    ("http://a.example/", "https://a.example.evil.example/", "another host name"),
    ("http://a.example:8080/", "https://a.example:9443/", "another port (9443)"),
    ("http://a.example/", "http://a.example:8080/", "another port (8080)"),
    ("https://a.example/", "http://a.example/", "down to http"),
    ("http://a.example/", "login", "not an absolute or path URL"),
    ("http://a.example/", "//b.example/", "not an absolute or path URL"),
    ("http://a.example/", "mailto:x@a.example", "not an absolute or path URL"),
    ("http://a.example/", "http://a.example:99999/", "not an absolute or path URL"),
    ("http://a.example/", "http://u@a.example/", "user info"),
    ("http://a.example/", None, "no Location"),
    ("http://a.example/", "  ", "no Location"),
    ("http://a.example/", "/a\r\nb", "not an absolute or path URL"),
])
def test_next_hop_refuses_everything_else(here, loc, why):
    target, said = _next_hop(here, loc)
    assert target is None and why in said, said


def test_the_same_host_check_is_the_one_that_refuses_a_foreign_host():
    # a hand-rolled follower that skips the host comparison would take this hop; _next_hop must not
    target, _ = _next_hop("http://a.example/", "http://other.example/")
    assert target is None
    assert probe_mod.MAX_REDIRECTS == 5
