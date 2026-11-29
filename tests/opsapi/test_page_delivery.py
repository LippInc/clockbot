"""`/v1/page` sends through the setup file's `page:` block, over the ops egress proxy, and keeps the local record.

Every receiver here is a local one (127.0.0.1, ephemeral port; never a real ntfy or Slack host). The proxy is the real
`clockbot.egress` on 127.0.0.1, and the app builds its page client the way production does, from CLOCKBOT_OPS_EGRESS
(`clockbot/opsapi/outbound.py`): nothing in the app is injected for the page path, so these tests run the route as an
install runs it.
"""
from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest

from clockbot import egress
from clockbot.alerts.adapters import generic
from clockbot.opsapi import outbound
from clockbot.pages import senders as page_senders
from clockbot.profile import ProfileError
from tests.pages._receiver import Receiver

from .test_profile_ops import AGENT, build, make_profile

SECRET = "pw-wire-test-key"
WEBHOOK_PAGE = "page: {kind: webhook, url_env: PW_HOOK_URL, secret_env: PW_HOOK_SECRET}"
ORIGINAL_PAGE = "page: {kind: ntfy, url_env: NTFY_URL}"


def profile_text(page_line: str | None = WEBHOOK_PAGE) -> str:
    text = make_profile()
    assert ORIGINAL_PAGE in text
    return text.replace(ORIGINAL_PAGE, page_line or "")


def page_body(key: str = "page-key-0001", incident: str = "inc-page-1", kind: str = "your_turn") -> dict:
    return {"incident_id": incident, "kind": kind, "title": "web is down", "lines": ["web.up 0", "restart refused"],
            "idempotency_key": key}


class Proxy:
    """The real egress proxy on 127.0.0.1 with the given allow list; `lines` is what it logged (allow / deny)."""

    def __init__(self, allow: list[str], monkeypatch) -> None:
        self.allow, self.lines = allow, []
        monkeypatch.setattr(egress, "log", self.lines.append)

    async def __aenter__(self) -> "Proxy":
        self.server = await egress.serve("127.0.0.1", 0, self.allow)
        self.port = self.server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        return self

    async def __aexit__(self, *exc) -> None:
        # close() alone: wait_closed() would wait for the page client's kept-alive tunnel, which the app never closes
        self.server.close()
        if hasattr(self.server, "close_clients"):  # Python 3.13: drop the open tunnels too
            self.server.close_clients()


class SlowSink:
    """An asyncio receiver that reads the request and answers only after `delay_s` (or never, if longer than the
    test). Counts the requests whose head it read."""

    def __init__(self, delay_s: float) -> None:
        self.delay_s, self.count = delay_s, 0

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await reader.readuntil(b"\r\n\r\n")
            self.count += 1
            await asyncio.sleep(self.delay_s)
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            writer.close()

    async def __aenter__(self) -> "SlowSink":
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc) -> None:
        self.server.close()


def wire(monkeypatch, proxy_url: str | None, hook_url: str) -> None:
    if proxy_url is None:
        monkeypatch.delenv(outbound.ENV, raising=False)
    else:
        monkeypatch.setenv(outbound.ENV, proxy_url)
    monkeypatch.setenv("PW_HOOK_URL", hook_url)
    monkeypatch.setenv("PW_HOOK_SECRET", SECRET)


def page_lines(r) -> list[dict]:
    path = r.settings.data_dir / "pages.jsonl"
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


async def log_of(r, kind: str) -> list[dict]:
    return [e for e in (await r.client.get("/v1/oplog")).json()["entries"] if e["kind"] == kind and e.get("op") == "page"]


# ---- a page reaches a person ---------------------------------------------------------------------------------------

async def test_a_page_reaches_a_local_receiver_through_the_ops_egress_proxy(tmp_path, monkeypatch):
    """Known-bad: on the code before this change `/v1/page` wrote pages.jsonl only, so the receiver saw nothing."""
    with Receiver() as rx:
        async with Proxy([f"127.0.0.1:{rx.port}"], monkeypatch) as proxy:
            wire(monkeypatch, proxy.url, f"http://127.0.0.1:{rx.port}/page")
            r = build(tmp_path, monkeypatch, text=profile_text())
            resp = await r.client.post("/v1/page", json=page_body(), headers=AGENT)
    assert rx.count() == 1, "the page never reached the receiver"
    assert proxy.lines == [f"allow 127.0.0.1:{rx.port}"]  # it went through the proxy, as a CONNECT tunnel
    req = rx.requests[0]
    assert req["method"] == "POST" and req["path"] == "/page"
    sent = json.loads(req["body"])
    assert sent["incident_id"] == "inc-page-1" and sent["key"] == "page-key-0001" and sent["kind"] == "your_turn"
    assert sent["lines"] == ["web.up 0", "restart refused"]
    refusal, _ = generic.auth(req["body"], req["headers"], {"auth": "hmac"}, SECRET, time.time())
    assert refusal is None  # signed the way a Clockbot generic source verifies
    assert resp.status_code == 200
    out = resp.json()
    assert out["status"] == "sent"
    assert out["delivery"]["status"] == "sent" and out["delivery"]["sink"] == "webhook"
    assert out["delivery"]["http_status"] == 200 and out["delivery"]["attempts"] == 1
    lines = page_lines(r)
    assert [x["delivery"]["status"] for x in lines] == ["sending", "sent"]  # on the dashboard before the send ends
    assert lines[-1]["sink"] == "local on-call sink" and lines[-1]["title"] == "web is down"
    shown = (await r.client.get("/v1/pages")).json()["pages"]
    assert len(shown) == 1 and shown[0]["delivery"]["status"] == "sent"
    finished = await log_of(r, "job_finished")
    assert len(finished) == 1 and finished[0]["status"] == "done" and finished[0]["sink"] == "webhook"
    assert finished[0]["delivery"] == "sent"


async def test_a_host_the_proxy_does_not_list_is_refused_and_the_page_stays_local(tmp_path, monkeypatch):
    with Receiver() as rx:
        async with Proxy(["ntfy.example.org:443"], monkeypatch) as proxy:
            wire(monkeypatch, proxy.url, f"http://127.0.0.1:{rx.port}/page")
            r = build(tmp_path, monkeypatch, text=profile_text())
            resp = await r.client.post("/v1/page", json=page_body(), headers=AGENT)
    assert rx.count() == 0
    assert proxy.lines and proxy.lines[0].startswith("deny CONNECT 127.0.0.1:")
    assert resp.status_code == 200
    out = resp.json()
    assert out["status"] == "send_failed"
    assert out["delivery"]["status"] == "failed" and out["delivery"]["why"] == page_senders.PROXY_WHY
    assert out["delivery"]["attempts"] == 1  # a refusal is not retried
    final = page_lines(r)[-1]
    assert final["delivery"]["why"] == page_senders.PROXY_WHY and final["incident_id"] == "inc-page-1"
    shown = (await r.client.get("/v1/pages")).json()["pages"]
    assert len(shown) == 1 and shown[0]["title"] == "web is down"  # never lost from the dashboard
    finished = await log_of(r, "job_finished")
    assert finished[0]["status"] == "failed" and finished[0]["why"] == page_senders.PROXY_WHY


async def test_a_failing_sink_leaves_the_local_record_with_the_senders_reason(tmp_path, monkeypatch):
    async def instant(_s):
        return None
    monkeypatch.setattr(page_senders, "_sleep", instant)
    with Receiver([(500, {}, b"no")]) as rx:
        async with Proxy([f"127.0.0.1:{rx.port}"], monkeypatch) as proxy:
            wire(monkeypatch, proxy.url, f"http://127.0.0.1:{rx.port}/page")
            r = build(tmp_path, monkeypatch, text=profile_text())
            resp = await r.client.post("/v1/page", json=page_body(), headers=AGENT)
    assert rx.count() == 2  # one retry after a 5xx, never more
    out = resp.json()
    assert out["status"] == "send_failed" and out["delivery"]["why"] == "http 500"
    assert out["delivery"]["attempts"] == 2 and out["delivery"]["http_status"] is None
    final = page_lines(r)[-1]
    assert final["delivery"] == out["delivery"] and final["lines"] == ["web.up 0", "restart refused"]
    finished = await log_of(r, "job_finished")
    assert finished[0]["status"] == "failed" and finished[0]["why"] == "http 500"


async def test_an_unset_sink_url_fails_the_send_by_name_and_keeps_the_page(tmp_path, monkeypatch):
    monkeypatch.delenv("PW_HOOK_URL", raising=False)
    monkeypatch.delenv(outbound.ENV, raising=False)
    r = build(tmp_path, monkeypatch, text=profile_text())
    out = (await r.client.post("/v1/page", json=page_body(), headers=AGENT)).json()
    assert out["status"] == "send_failed" and out["delivery"]["why"] == "env PW_HOOK_URL not set"
    assert out["delivery"]["attempts"] == 0
    assert (await r.client.get("/v1/pages")).json()["pages"][0]["incident_id"] == "inc-page-1"


async def test_no_page_block_is_local_only_and_counts_as_sent(tmp_path, monkeypatch):
    monkeypatch.delenv(outbound.ENV, raising=False)
    r = build(tmp_path, monkeypatch, text=profile_text(None))
    out = (await r.client.post("/v1/page", json=page_body(), headers=AGENT)).json()
    assert out["status"] == "sent"
    assert out["delivery"] == {"status": "local_only", "sink": None}
    assert [x["delivery"]["status"] for x in page_lines(r)] == ["local_only"]
    finished = await log_of(r, "job_finished")
    assert finished[0]["status"] == "done" and finished[0]["delivery"] == "local_only"


async def test_a_file_page_block_writes_the_file_and_the_local_record(tmp_path, monkeypatch):
    monkeypatch.delenv(outbound.ENV, raising=False)
    sink = (tmp_path / "pages-sent.jsonl").as_posix()
    r = build(tmp_path, monkeypatch, text=profile_text(f'page: {{kind: file, path: "{sink}"}}'))
    out = (await r.client.post("/v1/page", json=page_body(), headers=AGENT)).json()
    assert out["status"] == "sent" and out["delivery"]["sink"] == "file"
    written = [json.loads(x) for x in (tmp_path / "pages-sent.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(written) == 1 and written[0]["incident_id"] == "inc-page-1" and written[0]["key"] == "page-key-0001"


# ---- bounded: a slow sink stalls nothing --------------------------------------------------------------------------

async def test_a_slow_receiver_does_not_stall_health_or_the_kill_switch(tmp_path, monkeypatch):
    monkeypatch.setattr(page_senders, "ATTEMPT_DEADLINE_S", 0.6)
    monkeypatch.setattr(page_senders, "TOTAL_DEADLINE_S", 1.5)

    async def instant(_s):
        return None
    monkeypatch.setattr(page_senders, "_sleep", instant)
    async with SlowSink(delay_s=30.0) as slow:
        async with Proxy([f"127.0.0.1:{slow.port}"], monkeypatch) as proxy:
            wire(monkeypatch, proxy.url, f"http://127.0.0.1:{slow.port}/page")
            r = build(tmp_path, monkeypatch, text=profile_text())
            t0 = time.monotonic()
            sending = asyncio.create_task(r.client.post("/v1/page", json=page_body(), headers=AGENT))
            while slow.count == 0 and time.monotonic() - t0 < 5:
                await asyncio.sleep(0.01)
            assert slow.count == 1 and not sending.done()  # the send is in flight, waiting on the sink
            t1 = time.monotonic()
            health = await r.client.get("/health")
            kill = await r.client.post("/v1/kill", json={"by": "test"})
            took = time.monotonic() - t1
            assert health.status_code == 200 and kill.status_code == 200 and kill.json()["locked"] is True
            assert took < 0.5, took
            assert not sending.done()
            resp = await sending
            total = time.monotonic() - t0
    assert total < 3.0, total  # bounded by the senders' own deadlines, here shortened
    out = resp.json()
    assert out["status"] == "send_failed" and out["delivery"]["why"] == "timeout"
    assert page_lines(r)[-1]["delivery"]["why"] == "timeout"


# ---- idempotency and the budget -------------------------------------------------------------------------------------

async def test_a_repeat_key_sends_once_even_while_the_first_send_is_in_flight(tmp_path, monkeypatch):
    async with SlowSink(delay_s=0.3) as slow:
        async with Proxy([f"127.0.0.1:{slow.port}"], monkeypatch) as proxy:
            wire(monkeypatch, proxy.url, f"http://127.0.0.1:{slow.port}/page")
            r = build(tmp_path, monkeypatch, text=profile_text())
            first, second = await asyncio.gather(
                r.client.post("/v1/page", json=page_body(), headers=AGENT),
                r.client.post("/v1/page", json=page_body(), headers=AGENT))
            third = await r.client.post("/v1/page", json=page_body(), headers=AGENT)
    assert slow.count == 1
    assert first.json() == second.json() == third.json()
    assert first.json()["status"] == "sent"
    assert len(await log_of(r, "job_started")) == 1
    assert len(await log_of(r, "job_finished")) == 1


async def test_a_failed_send_still_uses_the_page_budget(tmp_path, monkeypatch):
    """No retry storm through the budget's back door: a page whose send failed is a page."""
    monkeypatch.delenv("PW_HOOK_URL", raising=False)
    monkeypatch.delenv(outbound.ENV, raising=False)
    r = build(tmp_path, monkeypatch, text=profile_text())
    for n in range(30):
        assert (await r.client.post("/v1/page", json=page_body(f"page-key-{n:04d}"), headers=AGENT)).json()[
            "status"] == "send_failed"
    refused = await r.client.post("/v1/page", json=page_body("page-key-0100"), headers=AGENT)
    assert refused.status_code == 409 and refused.json()["reason"] == "budget"


# ---- the client: one route out --------------------------------------------------------------------------------------

@pytest.mark.parametrize("value", ["https://127.0.0.1:3128", "http://opsegress", "http://opsegress:3128/x",
                                   "http://u:p@opsegress:3128", "opsegress:3128", "http://opsegress:99999"])
def test_a_bad_egress_setting_stops_the_start_naming_it(tmp_path, monkeypatch, value):
    monkeypatch.setenv(outbound.ENV, value)
    with pytest.raises(ProfileError) as err:
        build(tmp_path, monkeypatch, text=profile_text())
    text = str(err.value.reasons[0])
    assert outbound.ENV in text and "http://<host>:<port>" in text


async def test_a_host_the_proxy_cannot_reach_is_a_connect_failure_and_is_retried(tmp_path, monkeypatch):
    async def instant(_s):
        return None
    monkeypatch.setattr(page_senders, "_sleep", instant)
    probe = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
    dead = probe.sockets[0].getsockname()[1]
    probe.close()
    await probe.wait_closed()  # nothing listens on `dead` now
    async with Proxy([f"127.0.0.1:{dead}"], monkeypatch) as proxy:
        client = outbound.page_client({outbound.ENV: proxy.url})
        from clockbot.pages import make_sender
        from tests.pages.test_pages_unit import record, sink_cfg
        sender = make_sender(sink_cfg("webhook", url_env="U"), {"U": f"http://127.0.0.1:{dead}/x"}, http=client)
        result = await sender.send(record())
        await client.aclose()
    assert result.status == "failed" and result.why == "connect failed" and result.attempts == 2


async def test_the_tunnel_refuses_an_ipv6_literal_without_a_connection(monkeypatch):
    async with Proxy(["::1:80"], monkeypatch) as proxy:
        client = outbound.page_client({outbound.ENV: proxy.url})
        with pytest.raises(httpx.ProxyError):
            await client.post("http://[::1]:80/x", content=b"{}")
        await client.aclose()
    assert proxy.lines == []  # it never asked the proxy


def test_an_unset_egress_setting_is_a_direct_client_with_no_proxy_variables():
    client = outbound.page_client({})
    assert client.trust_env is False and client.follow_redirects is False
    assert outbound.proxy_address({outbound.ENV: " http://opsegress:3128 "}) == ("opsegress", 3128)
