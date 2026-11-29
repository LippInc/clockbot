"""`<service>.tls_days`: days (fractional, e.g. 13.4) until the certificate of the health URL's TLS
handshake expires, read from the same handshake the health probe already makes — never a second
connection. An `http://` or `tcp://` health URL has no certificate: the reading is not_checked,
never 0. A handshake that fails leaves no value: the probe's existing error paths stand and their
classification is unchanged.

The venv has neither cryptography nor trustme, so no test here can mint a real certificate: the
peer certificate is faked at the one seam that reads it (`probe._peercert`), the lane brief's
sanctioned fallback, against a real loopback HTTP server or httpx MockTransport. The seam's own
no-TLS plumbing (a real response whose network stream has no ssl_object) is exercised for real.
"""
from __future__ import annotations

import asyncio
import calendar
import socket
import ssl
import time

import httpx
import pytest

from clockbot.profile import load
from clockbot.readings import NOT_CHECKED, OK, ReadingsSource, probe_health, probe_reading
from clockbot.readings import probe as probe_mod

NOW = 1_800_000_000.0


# ---- fakes ----------------------------------------------------------------------------------

class Driver:
    async def state(self, service):
        return {"running": True, "starts_10m": 0, "oom": False, "memory_ratio": 0.4,
                "last_change_at": NOW - 100.0, "acting": False, "asleep": False,
                "release_at": NOW - 200.0}


class NoTail:
    async def lines(self, service, since):
        return []


class Server:
    """A real loopback HTTP server: one `HTTP/1.1 200 OK` per connection, as many as come."""

    def __init__(self):
        self.port = None
        self._server = None

    async def start(self):
        async def handle(reader, writer):
            try:
                await reader.read(65536)
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
                await writer.drain()
            finally:
                writer.close()

        self._server = await asyncio.start_server(handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def close(self):
        self._server.close()
        await self._server.wait_closed()


def closed_port() -> int:
    """A loopback port with nothing listening: connect is refused, fast."""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def handler_of(status: int = 200):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, text="ok")
    return handler


def http_of(handler=None) -> httpx.AsyncClient:
    if handler is None:
        return httpx.AsyncClient()
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def cert_expiring_in(days: float) -> dict:
    """A getpeercert()-shaped dict whose notAfter sits `days` ahead of NOW."""
    return {"notAfter": time.strftime("%b %d %H:%M:%S %Y GMT", time.gmtime(NOW + days * 86400.0))}


async def probe_tls(cert: dict | None, url: str, monkeypatch=None, handler=None):
    """`(up, latency, tls)` of one probe_health call; the seam is patched to `cert` when given."""
    if monkeypatch is not None and cert is not None:
        monkeypatch.setattr(probe_mod, "_peercert", lambda response: cert)
    async with http_of(handler if handler is not None else handler_of()) as http:
        return await probe_health(url, http, NOW, "web.up", "web.latency_s", tls_name="web.tls_days")


# ---- the happy path -------------------------------------------------------------------------

async def test_an_https_handshake_reads_the_days_until_not_after(monkeypatch):
    monkeypatch.setattr(probe_mod, "_peercert", lambda response: cert_expiring_in(14.0))
    up, latency, tls = await probe_tls(cert_expiring_in(14.0), "https://web:8000/healthz", monkeypatch)
    assert up.state == OK and up.value == 1 and latency.state == OK
    assert tls.state == OK and tls.value is not None
    assert tls.source == "probe" and tls.trust == "TRUSTED" and tls.name == "web.tls_days"
    assert tls.value == pytest.approx(14.0, abs=1.0)


async def test_partial_days_read_as_a_float(monkeypatch):
    monkeypatch.setattr(probe_mod, "_peercert", lambda response: cert_expiring_in(14.5))
    _up, _latency, tls = await probe_tls(cert_expiring_in(14.5), "https://web:8000/healthz")
    assert 14.0 <= tls.value <= 15.0


async def test_the_openssl_not_after_shape_with_a_space_padded_day_parses(monkeypatch):
    # getpeercert() hands over OpenSSL's own text, where a one-digit day is space-padded.
    monkeypatch.setattr(probe_mod, "_peercert", lambda response: {"notAfter": "Jul  5 06:00:00 2027 GMT"})
    _up, _latency, tls = await probe_tls(None, "https://web:8000/healthz", monkeypatch)
    expected_days = (calendar.timegm((2027, 7, 5, 6, 0, 0, 0, 0, 0)) - NOW) / 86400.0
    assert tls.state == OK and tls.value == pytest.approx(expected_days, abs=0.01)


async def test_a_locale_that_cannot_read_month_names_still_reads_the_days(monkeypatch):
    # time.strptime("%b") follows the process locale (a German one cannot read "Jul"); the
    # certificate text is always English, so the parse must not go through it.
    real_strptime = time.strptime

    def locale_strptime(text, fmt="%a %b %d %H:%M:%S %Y"):
        if "%b" in fmt or "%B" in fmt:  # a month name is read in the process locale
            raise ValueError("time data does not match format (a locale with other month names)")
        return real_strptime(text, fmt)
    monkeypatch.setattr(time, "strptime", locale_strptime)
    monkeypatch.setattr(probe_mod, "_peercert", lambda response: cert_expiring_in(14.0))
    _up, _latency, tls = await probe_tls(None, "https://web:8000/healthz", monkeypatch)
    assert tls.state == OK and tls.value == pytest.approx(14.0, abs=0.01)


async def test_an_unverified_peer_gives_an_empty_dict_and_reads_certificate_not_verified(monkeypatch):
    # An injected client with verify=False: getpeercert() answers {} although a certificate was sent.
    monkeypatch.setattr(probe_mod, "_peercert", lambda response: {})
    _up, _latency, tls = await probe_tls({}, "https://web:8000/healthz", monkeypatch)
    assert tls.state == NOT_CHECKED and tls.value is None and tls.why == "certificate not verified"


def test_the_seam_keeps_an_empty_getpeercert_apart_from_no_ssl_object():
    class Ssl:
        def __init__(self, cert):
            self.cert = cert

        def getpeercert(self):
            return self.cert

    class Stream:
        def __init__(self, ssl_object):
            self.ssl_object = ssl_object

        def get_extra_info(self, key):
            return self.ssl_object if key == "ssl_object" else None

    class Response:
        def __init__(self, stream):
            self.extensions = {"network_stream": stream}

    assert probe_mod._peercert(Response(Stream(Ssl({})))) == {}
    assert probe_mod._peercert(Response(Stream(None))) is None
    assert probe_mod._peercert(Response(Stream(Ssl({"notAfter": "x"})))) == {"notAfter": "x"}


async def test_an_expired_certificate_reads_negative_days(monkeypatch):
    monkeypatch.setattr(probe_mod, "_peercert", lambda response: cert_expiring_in(-3.0))
    _up, _latency, tls = await probe_tls(None, "https://web:8000/healthz", monkeypatch)
    assert tls.state == OK and tls.value == pytest.approx(-3.0, abs=1.0)


async def test_a_completed_handshake_reads_the_days_even_on_a_bad_status(monkeypatch):
    # The certificate is the handshake's, not the app's answer: a 503 still says how long it lasts.
    monkeypatch.setattr(probe_mod, "_peercert", lambda response: cert_expiring_in(30.0))
    up, latency, tls = await probe_tls(None, "https://web:8000/healthz", monkeypatch, handler_of(503))
    assert up.value == 0 and latency.state == NOT_CHECKED and latency.why == "http 503"
    assert tls.state == OK and tls.value == pytest.approx(30.0, abs=1.0)


# ---- no certificate -------------------------------------------------------------------------

async def test_an_http_health_url_reads_no_tls_days_never_zero():
    server = Server()
    await server.start()
    try:
        async with http_of() as http:
            _up, _latency, tls = await probe_health(f"http://127.0.0.1:{server.port}/healthz",
                                                    http, NOW, "web.up", "web.latency_s",
                                                    tls_name="web.tls_days")
    finally:
        await server.close()
    assert tls.state == NOT_CHECKED and tls.value is None and tls.why == "no tls"


async def test_a_tcp_health_url_reads_no_tls_days():
    server = Server()
    await server.start()
    try:
        async with http_of() as http:
            up, _latency, tls = await probe_health(f"tcp://127.0.0.1:{server.port}", http, NOW,
                                                   "web.up", "web.latency_s",
                                                   tls_name="web.tls_days")
    finally:
        await server.close()
    assert up.value == 1
    assert tls.state == NOT_CHECKED and tls.value is None and tls.why == "no tls"


async def test_a_response_without_a_certificate_reads_not_checked():
    # A transport with no network stream (MockTransport) and one whose stream has no ssl_object
    # both land here: an https URL asked for a certificate and the stream gave none.
    handler = handler_of()
    _up, _latency, tls = await probe_tls(None, "https://web:8000/healthz", None, handler)
    assert tls.state == NOT_CHECKED and tls.value is None and tls.why == "no certificate"


async def test_the_seam_reads_no_certificate_from_a_real_plain_response():
    server = Server()
    await server.start()
    try:
        async with http_of() as http:
            status, body, cert = await probe_mod._get(f"http://127.0.0.1:{server.port}/healthz",
                                                      http, 1024)
    finally:
        await server.close()
    assert status == 200 and cert is None


# ---- a failed handshake leaves no value -----------------------------------------------------

async def test_a_failed_handshake_leaves_no_tls_value_and_the_old_classification_stands():
    async with http_of() as http:
        up, latency, tls = await probe_health(f"http://127.0.0.1:{closed_port()}/healthz", http,
                                              NOW, "web.up", "web.latency_s",
                                              tls_name="web.tls_days")
    assert up.value == 0 and up.cause == "refused"
    assert latency.state == NOT_CHECKED and latency.why == "ConnectError" and latency.cause == "refused"
    assert tls.state == NOT_CHECKED and tls.value is None
    assert tls.why == "ConnectError" and tls.cause == "refused"


async def test_a_tls_failure_keeps_its_no_cause_classification():
    # A TLS error means the host answered: still no connect-class cause, as before this lane.
    exc = httpx.ConnectError("handshake failed")
    exc.__cause__ = ssl.SSLError("certificate verify failed")  # as `raise ... from ...` would set it
    assert probe_mod._connect_cause(exc, tcp=False) is None


async def test_a_probe_timeout_gives_no_tls_value(monkeypatch):
    async def slow(*args, **kwargs):
        raise asyncio.TimeoutError()

    monkeypatch.setattr(probe_mod, "_get", slow)
    async with http_of(handler_of()) as http:
        up, latency, tls = await probe_health("http://web:8000/healthz", http, NOW, "web.up",
                                              "web.latency_s", tls_name="web.tls_days")
    assert up.value == 0
    assert latency.state == NOT_CHECKED and latency.why == "timeout"
    assert tls.state == NOT_CHECKED and tls.why == "timeout" and tls.value is None


async def test_a_bad_url_reads_not_checked_for_all_three():
    async with http_of(handler_of()) as http:
        up, latency, tls = await probe_health("not a url", http, NOW, "web.up", "web.latency_s",
                                              tls_name="web.tls_days")
    assert all(v.state == NOT_CHECKED and v.why == "bad url" for v in (up, latency, tls))


# ---- the other probe callers stand ----------------------------------------------------------

async def test_a_declared_probe_reading_still_answers_one_up_value():
    async with http_of(handler_of()) as http:
        v = await probe_reading("http://web:8000/healthz", http, NOW, "web.check")
    assert v.state == OK and v.value == 1 and v.name == "web.check"


# ---- through the source ---------------------------------------------------------------------

def yaml_of(health: str) -> str:
    return ("version: 1\napp: {name: notes}\nservices:\n"
            f"  web: {{platform: {{kind: docker, project: notes, service: web}}, health: \"{health}\"}}\n")


async def test_the_source_answers_tls_days_from_the_probe_tick(tmp_path, monkeypatch):
    path = tmp_path / "clockbot.yaml"
    path.write_text(yaml_of("https://web:8000/healthz"), encoding="utf-8")
    profile = load(path)
    monkeypatch.setattr(probe_mod, "_peercert", lambda response: cert_expiring_in(14.0))
    src = ReadingsSource(profile, {"docker": Driver()}, http_of(handler_of()),
                         clock=lambda: NOW, log_tail=NoTail())
    await src.tick(NOW)
    v = src.read("web.tls_days")
    assert v.state == OK and v.value == pytest.approx(14.0, abs=1.0) and v.source == "probe"


async def test_the_source_routes_tls_days_to_the_probe_unit_and_tls_dayz_nowhere(tmp_path):
    path = tmp_path / "clockbot.yaml"
    path.write_text(yaml_of("http://web:8000/healthz"), encoding="utf-8")
    profile = load(path)
    src = ReadingsSource(profile, {"docker": Driver()}, http_of(handler_of()),
                         clock=lambda: NOW, log_tail=NoTail())
    assert src._unit_key("web.tls_days") == ("probe", "web")
    assert src.read("web.tls_days").why != "unknown reading"
    assert src.read("web.tls_dayz").why == "unknown reading"
