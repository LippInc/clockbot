"""DockerDriver.logs and the Docker log stream parser: frames split across reads, stdout and stderr interleaved, TTY mode, a
response over the cap, a container that is gone, secrets masked. A fake Docker behind an httpx MockTransport, no real Docker."""
from __future__ import annotations

import json
import time

import httpx
import pytest

from clockbot.drivers import dockerlogs, logshape
from clockbot.drivers.base import DriverError
from clockbot.drivers.docker import DockerDriver
from clockbot.drivers.dockerlogs import Keeper, LogStreamError, LogStreamParser, demux_docker_logs
from clockbot.profile import load

from .test_docker_unit import PROFILE, _write

TOKEN = "ghp_" + "Ab3dE6gH9jK2mN5pQ8sT1vW4yZ7bC0eF3hJ6"       # token-shaped, built here so no scanner sees it whole in the file
LONG_B64 = "Zm9vYmFyYmF6cXV4MTIzNDU2Nzg5MEFCQ0RFRkdISUpLTE1O"   # 48 base64 characters with upper, lower and digits


def frame(stream: int, payload: bytes) -> bytes:
    return bytes([stream, 0, 0, 0]) + len(payload).to_bytes(4, "big") + payload


class Chunks(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks

    async def __aiter__(self):
        for c in self.chunks:
            yield c


class LogDocker:
    """`/containers/json` by label and `/containers/<name>/logs`; every other call is refused 403, as the proxy does."""

    def __init__(self):
        self.containers: dict[str, dict] = {}
        self.calls: list[tuple[str, str, dict]] = []
        self.reply = lambda name, params: httpx.Response(200, content=b"")

    def add(self, name, project="notes", service="web", state="running", labels=None):
        """`labels` overrides what the inspect says (the list is by the true project and service)."""
        self.containers[name] = {"project": project, "service": service, "state": state, "labels": labels}

    def handler(self, request: httpx.Request) -> httpx.Response:
        path, params = request.url.path, dict(request.url.params)
        self.calls.append((request.method, path, params))
        if request.method != "GET":
            return httpx.Response(403, text="forbidden")
        if path == "/containers/json":
            want = dict(x.split("=", 1) for x in json.loads(params["filters"])["label"])
            out = [{"Id": name.encode().hex(), "Names": ["/" + name], "State": c["state"]}
                   for name, c in self.containers.items()
                   if want.get("com.docker.compose.project") == c["project"] and want.get("com.docker.compose.service") == c["service"]
                   and (params.get("all") == "1" or c["state"] == "running")]
            return httpx.Response(200, json=out)
        parts = path.strip("/").split("/")
        if len(parts) == 3 and parts[0] == "containers" and parts[2] == "json" and parts[1] in self.containers:
            c = self.containers[parts[1]]
            labels = {} if c.get("labels") is not None else {"com.docker.compose.project": c["project"], "com.docker.compose.service": c["service"]}
            return httpx.Response(200, json={"State": {"Status": c["state"]}, "Config": {"Labels": c.get("labels") or labels}})
        if len(parts) == 3 and parts[0] == "containers" and parts[2] == "logs":
            if parts[1] not in self.containers:
                return httpx.Response(404, json={"message": "No such container: " + parts[1]})
            return self.reply(parts[1], params)
        return httpx.Response(403, text="forbidden")


@pytest.fixture
def env():
    docker = LogDocker()
    driver = DockerDriver("http://dockguard:2375", httpx.AsyncClient(transport=httpx.MockTransport(docker.handler)))
    profile = load(_write(PROFILE.replace("web: {platform: {kind: docker, project: notes, service: web},",
                                          "web: {platform: {kind: docker, project: notes, service: web}, logs: docker,")))
    return type("Env", (), {"docker": docker, "driver": driver, "web": profile.services["web"], "profile": profile})


def served(env, body, chunk=None):
    """Serve `body` (bytes) as the logs, in pieces of `chunk` bytes (or whole)."""
    pieces = [body] if not chunk else [body[i:i + chunk] for i in range(0, len(body), chunk)]
    env.docker.reply = lambda name, params: httpx.Response(200, stream=Chunks(pieces))


# ---- the parser -------------------------------------------------------------------------------------------------------
def parse(raw: bytes, chunk: int | None = None) -> list[str]:
    p, out = LogStreamParser(), []
    for i in range(0, len(raw), chunk or len(raw) or 1):
        out += p.feed(raw[i:i + (chunk or len(raw))])
    return out + p.close()


@pytest.mark.parametrize("chunk", [1, 2, 3, 7, 8, 9, 13, None])
def test_frames_split_across_reads_come_out_the_same(chunk):
    raw = frame(1, b"2026-11-28T10:00:00.1Z one\n") + frame(1, b"2026-11-28T10:00:01.2Z two\n")
    assert parse(raw, chunk) == ["2026-11-28T10:00:00.1Z one", "2026-11-28T10:00:01.2Z two"]


def test_a_header_cut_in_half_and_a_payload_cut_in_half():
    raw = frame(1, b"abcdef\n")
    p = LogStreamParser()
    assert p.feed(raw[:5]) == [] and p.feed(raw[5:12]) == [] and p.feed(raw[12:]) == ["abcdef"]


@pytest.mark.parametrize("chunk", [1, 5, None])
def test_stdout_and_stderr_interleaved_keep_their_own_half_lines(chunk):
    raw = (frame(1, b"out-1 begin ") + frame(2, b"err-1 whole\n") + frame(1, b"out-1 end\n") + frame(2, b"err-2\n"))
    assert parse(raw, chunk) == ["err-1 whole", "out-1 begin out-1 end", "err-2"]


def test_a_line_split_over_two_frames_is_one_line_and_two_lines_in_one_frame_are_two():
    assert parse(frame(1, b"a\nb\n") + frame(1, b"c") + frame(1, b"d\n")) == ["a", "b", "cd"]


def test_tty_mode_has_no_frames_and_lines_end_in_crlf():
    raw = b"2026-11-28T10:00:00Z hello\r\n2026-11-28T10:00:01Z world\r\n"
    assert parse(raw) == ["2026-11-28T10:00:00Z hello", "2026-11-28T10:00:01Z world"]
    assert parse(raw, 3) == parse(raw)


def test_a_tty_stream_shorter_than_a_header_is_text():
    assert parse(b"hi\n") == ["hi"]
    assert parse(b"") == []


def test_a_stream_that_stops_inside_a_frame_is_an_error_not_a_short_list():
    with pytest.raises(LogStreamError):
        parse(frame(1, b"abcdef\n")[:-3])
    with pytest.raises(LogStreamError):
        parse(frame(1, b"x\n") + b"\x01\x00")            # a header that never finishes


def test_a_bad_header_in_the_middle_is_an_error():
    with pytest.raises(LogStreamError):
        parse(frame(1, b"ok\n") + b"\x07\x00\x00\x00\x00\x00\x00\x02xx")


def test_a_multibyte_character_cut_between_reads_is_whole_again():
    raw = frame(1, "café ☃\n".encode())
    assert parse(raw, 1) == ["café ☃"]


def test_invalid_utf8_is_replaced_not_fatal():
    assert parse(frame(1, b"bad \xff byte\n")) == ["bad � byte"]


def test_a_line_longer_than_the_pre_cap_is_cut_at_a_word_boundary_and_memory_stays_bounded():
    big = b"word " * 100_000 + b"tail\n"
    out = parse(frame(1, big), 4096)
    assert len(out) == 1 and len(out[0]) <= dockerlogs.LINE_PRECAP_CHARS and out[0].endswith("word")


def test_the_keeper_keeps_the_newest_and_counts_what_it_dropped():
    k = Keeper(max_lines=3, max_bytes=1000)
    for i in range(5):
        k.add(f"l{i}")
    assert list(k.lines) == ["l2", "l3", "l4"] and k.dropped == 2
    b = Keeper(max_lines=100, max_bytes=30)
    for i in range(5):
        b.add("x" * 9)
    assert len(b.lines) == 3 and b.dropped == 2


def _legacy_demux(raw: bytes) -> list[str]:
    """The function as it stood in clockbot/opsapi/telemetry.py at f28db91, copied here to pin it."""
    out, i = [], 0
    if raw[:1] not in (b"\x00", b"\x01", b"\x02"):
        return raw.decode("utf-8", "replace").splitlines()
    while i + 8 <= len(raw):
        size = int.from_bytes(raw[i + 4:i + 8], "big")
        chunk = raw[i + 8:i + 8 + size]
        out.extend(chunk.decode("utf-8", "replace").splitlines())
        i += 8 + size
    return out


def test_the_legacy_demux_lives_in_one_home_and_answers_as_it_did():
    # (telemetry.py's re-export for the built-in table's log route went with that table: part 2's legacy lane)
    import random
    rnd = random.Random(7)
    samples = [b"", b"plain\ntext\n", frame(1, b"a\nb\n") + frame(2, b"c\n"), frame(1, b"a\nb\n")[:-2], frame(1, b"x\ry\n"),
               frame(1, b"a\n")[:5], b"\x01\x00\x00\x00\x00\x00\x00\xff" + b"zz"]
    for _ in range(300):
        samples.append(bytes(rnd.choice([0, 1, 2, 10, 13, 65, 255]) for _ in range(rnd.randrange(0, 40))))
    for raw in samples:
        assert demux_docker_logs(raw) == _legacy_demux(raw)


# ---- DockerDriver.logs -----------------------------------------------------------------------------------------------------
async def test_logs_asks_by_the_declared_container_with_the_documented_query_and_returns_oldest_first(env):
    env.docker.add("notes-web-1")
    served(env, frame(1, b"2026-11-28T10:00:00Z first\n") + frame(2, b"2026-11-28T10:00:01Z second\n"), chunk=11)
    assert await env.driver.logs(env.web, 20) == ["2026-11-28T10:00:00Z first", "2026-11-28T10:00:01Z second"]
    method, path, params = env.docker.calls[-1]
    assert (method, path) == ("GET", "/containers/notes-web-1/logs")
    assert params == {"stdout": "1", "stderr": "1", "timestamps": "1", "tail": "20"}
    assert all(m == "GET" for m, _, _ in env.docker.calls)


async def test_the_container_name_comes_from_the_setup_file_never_from_the_caller(env):
    env.docker.add("notes-web-1")
    env.docker.add("other-web-1", project="other")
    served(env, frame(1, b"x\n"))
    await env.driver.logs(env.web, 5)
    assert [p for _, p, _ in env.docker.calls if p.endswith("/logs")] == ["/containers/notes-web-1/logs"]
    import inspect
    assert list(inspect.signature(env.driver.logs).parameters) == ["service", "tail"]   # no argument that could carry a name
    forged = type("S", (), {"platform": env.web.platform, "logs": "docker"})()
    await env.driver.logs(forged, 5)                             # the same platform, the same path
    assert [p for _, p, _ in env.docker.calls if p.endswith("/logs")] == ["/containers/notes-web-1/logs"] * 2


async def test_a_container_that_exited_is_still_read(env):
    env.docker.add("notes-web-1", state="exited")
    served(env, frame(2, b"2026-11-28T10:00:00Z panic: boom\n"))
    assert await env.driver.logs(env.web, 5) == ["2026-11-28T10:00:00Z panic: boom"]


async def test_a_container_that_is_gone_is_an_error_not_an_empty_list(env):
    with pytest.raises(DriverError, match="0 containers match"):
        await env.driver.logs(env.web, 5)
    env.docker.add("notes-web-1")
    env.docker.reply = lambda name, params: httpx.Response(404, json={"message": "No such container"})
    with pytest.raises(DriverError, match="404"):
        await env.driver.logs(env.web, 5)


async def test_two_containers_are_not_guessed_between(env):
    env.docker.add("notes-web-1")
    env.docker.add("notes-web-2")
    with pytest.raises(DriverError, match="2 containers match"):
        await env.driver.logs(env.web, 5)


@pytest.mark.parametrize("status", [403, 500, 503])
async def test_a_refused_or_failed_read_is_an_error_not_an_empty_list(env, status):
    env.docker.add("notes-web-1")
    env.docker.reply = lambda name, params: httpx.Response(status, text="no")
    with pytest.raises(DriverError, match=str(status)):
        await env.driver.logs(env.web, 5)


async def test_a_dropped_connection_is_an_error_not_an_empty_list(env):
    env.docker.add("notes-web-1")

    def boom(name, params):
        raise httpx.ReadError("connection reset")
    env.docker.reply = boom
    with pytest.raises(DriverError, match="ReadError"):
        await env.driver.logs(env.web, 5)


async def test_a_stream_cut_mid_frame_is_an_error(env):
    env.docker.add("notes-web-1")
    served(env, frame(1, b"abcdef\n")[:-4])
    with pytest.raises(DriverError, match="ends inside a frame"):
        await env.driver.logs(env.web, 5)


async def test_tty_logs_are_read(env):
    env.docker.add("notes-web-1")
    served(env, b"2026-11-28T10:00:00Z tty line one\r\n2026-11-28T10:00:01Z tty line two\r\n", chunk=5)
    assert await env.driver.logs(env.web, 5) == ["2026-11-28T10:00:00Z tty line one", "2026-11-28T10:00:01Z tty line two"]


@pytest.mark.parametrize("asked,sent", [(0, "1"), (-5, "1"), (3, "3"), (500, "500"), (501, "500"), (10**9, "500"), (None, "500"), ("7", "500")])
async def test_the_tail_is_capped_at_500_lines_in_the_request_and_in_the_answer(env, asked, sent):
    env.docker.add("notes-web-1")
    served(env, b"".join(frame(1, f"2026-11-28T10:00:00Z l{i}\n".encode()) for i in range(900)))   # a proxy that ignores tail
    lines = await env.driver.logs(env.web, asked)
    assert env.docker.calls[-1][2]["tail"] == sent
    assert len(lines) == int(sent) and lines[-1].endswith("l899")          # the newest ones, oldest first


async def test_a_response_over_the_cap_keeps_the_newest_lines_in_bounded_memory(env):
    env.docker.add("notes-web-1")
    line = b"2026-11-28T10:00:00Z " + b"y" * 1500 + b"\n"
    served(env, b"".join(frame(1, line) for _ in range(2000)), chunk=65536)      # 3 MB
    lines, cut = await env.driver.logs_window(env.web, tail=2001, max_lines=10_000, max_bytes=logshape.WINDOW_MAX_BYTES)
    assert cut is True
    assert sum(len(x) + 1 for x in lines) <= logshape.WINDOW_MAX_BYTES and 600 < len(lines) < 800


async def test_a_response_over_the_line_cap_says_it_cut(env):
    env.docker.add("notes-web-1")
    served(env, b"".join(frame(1, f"2026-11-28T10:00:00Z l{i}\n".encode()) for i in range(10_001)))
    lines, cut = await env.driver.logs_window(env.web, tail=10_001, max_lines=10_000, since=1.0)
    assert cut is True and len(lines) == 10_000 and lines[-1].endswith("l10000")
    assert env.docker.calls[-1][2]["since"] == "1" and env.docker.calls[-1][2]["tail"] == "10001"


async def test_a_response_that_fits_says_it_did_not_cut(env):
    env.docker.add("notes-web-1")
    served(env, frame(1, b"2026-11-28T10:00:00Z a\n"))
    assert await env.driver.logs_window(env.web, tail=10_001, max_lines=10_000) == (["2026-11-28T10:00:00Z a"], False)


async def test_a_token_shaped_value_in_a_log_line_never_comes_out_whole(env):
    env.docker.add("notes-web-1")
    body = (f"2026-11-28T10:00:00Z login ok token={TOKEN} user=anna\n"
            f"2026-11-28T10:00:01Z Authorization: Bearer {LONG_B64}\n"
            f"2026-11-28T10:00:02Z {{\"api_key\":\"sk-live{TOKEN[4:20]}\"}}\n").encode()
    served(env, frame(1, body))
    lines = await env.driver.logs(env.web, 10)
    joined = "\n".join(lines)
    assert TOKEN not in joined and LONG_B64 not in joined and TOKEN[4:20] not in joined
    assert "[secret masked]" in lines[0] and "user=anna" in lines[0] and lines[0].startswith("2026-11-28T10:00:00Z login ok")


async def test_a_secret_sitting_across_the_line_cap_is_masked_before_it_is_cut(env):
    env.docker.add("notes-web-1")
    line = "2026-11-28T10:00:00Z " + "a " * 985 + TOKEN + " tail\n"          # the token starts before 2,000 characters and ends after
    assert 1990 < line.index(TOKEN) < 2000
    served(env, frame(1, line.encode()))
    out = (await env.driver.logs(env.web, 5))[0]
    assert len(out) <= logshape.LINE_CHARS and TOKEN not in out and TOKEN[:12] not in out


async def test_every_line_is_capped_at_2000_characters(env):
    env.docker.add("notes-web-1")
    served(env, frame(1, b"2026-11-28T10:00:00Z " + b"word " * 3000 + b"\n"))
    (line,) = await env.driver.logs(env.web, 5)
    assert 1900 < len(line) <= logshape.LINE_CHARS


async def test_a_service_that_does_not_declare_logs_docker_is_not_read(env):
    env.docker.add("notes-web-1")
    db = env.profile.services["db"]
    assert db.logs is None
    with pytest.raises(DriverError, match="does not declare"):
        await env.driver.logs(db, 5)
    assert not [c for c in env.docker.calls if c[1].endswith("/logs")]


async def test_ten_thousand_masked_lines_stay_fast(env):
    env.docker.add("notes-web-1")
    served(env, b"".join(frame(1, f"2026-11-28T10:00:00Z request id={i} path=/api/items/{i} status=200 took 12ms\n".encode())
                         for i in range(10_000)))
    t0 = time.monotonic()
    lines, cut = await env.driver.logs_window(env.web, tail=10_001, max_lines=10_000)
    assert len(lines) == 10_000 and not cut and time.monotonic() - t0 < 20


async def test_a_container_named_anywhere_but_the_setup_file_is_never_used(env):
    env.docker.add("notes-web-1")
    env.docker.add("other-web-1", project="other")
    served(env, frame(1, b"x\n"))
    forged = type("S", (), {"platform": env.web.platform, "logs": "docker", "container": "other-web-1",
                            "container_override": "other-web-1", "request_container": "other-web-1", "name": "other-web-1"})()
    await env.driver.logs(forged, 5)
    assert [p for _, p, _ in env.docker.calls if p.endswith("/logs")] == ["/containers/notes-web-1/logs"]


async def test_a_container_with_the_right_name_and_the_wrong_project_label_is_not_read(env):
    env.docker.add("notes-web-1", labels={"com.docker.compose.project": "other", "com.docker.compose.service": "web"})
    served(env, frame(1, b"secret of another app\n"))
    with pytest.raises(DriverError, match=r"project='other'.*service='web'.*not project='notes' service='web'"):
        await env.driver.logs(env.web, 5)
    assert not [c for c in env.docker.calls if c[1].endswith("/logs")], "the logs are never asked for"


async def test_a_container_with_no_compose_labels_at_all_is_not_read(env):
    env.docker.add("notes-web-1", labels={"note": "docker run --name notes-web-1"})
    served(env, frame(1, b"x\n"))
    with pytest.raises(DriverError, match="project=None and com.docker.compose.service=None"):
        await env.driver.logs(env.web, 5)
