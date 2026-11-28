"""Unit tests for running declared actions (part 6c): render, the argv runner and the HTTP runner.

Commands are `sys.executable` plus a small script file, so the same tests run on Windows and on Linux. Every action
here is loaded through the real loader, so the tests use exactly what the loader lets through.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import httpx
import pytest

from clockbot.actions import ActionFailed, ActionRefused, ActionRunner, ActionTarget, render
from clockbot.actions.run import STOP_WORST_CASE_S
from clockbot.opsapi.jobs import CancelToken, Cancelled, JobRunner
from clockbot.opsapi.preconditions import MET, NOT_MET
from clockbot.opsapi.oplog import Lockdown, OpsLog
from clockbot.profile import ProfileError, load

BASE = """\
version: 1
app: {name: notes}
services:
  web: {platform: {kind: docker, project: notes, service: web}, health: "http://web:8000/healthz", stateless: true}
  api: {platform: {kind: docker, project: notes, service: api}, health: "http://api:8000/healthz", stateless: true}
actions:
"""
WHEN = [{"reading": "web.up", "op": "==", "value": 0}]
PY = os.path.abspath(sys.executable)  # a relative venv path (.venv/bin/python -m pytest) would be refused by the loader: commands must be absolute


def make(tmp_path: Path, body: dict, aid: str = "act", verb: str = "run_action") -> ActionTarget:
    """Load one action through the real loader and return it as the runner's target."""
    spec = {"verb": verb, "targets": ["web"], "mode": "ask", "when": WHEN, **body}
    path = tmp_path / "clockbot.yaml"
    path.write_text(BASE + f"  {aid}: {json.dumps(spec)}\n", encoding="utf-8")
    return ActionTarget(aid, load(path).actions[aid])


def past_loader(t: ActionTarget, **fields) -> ActionTarget:
    """The loader now refuses some files outright (a batch file as the program, Content-Type with a body). The runner
    keeps its own refusal as a second layer for a caller that skipped the loader, so a test builds a loadable action
    and puts the refused field in with `model_copy`, the way the older tests already do."""
    return ActionTarget(t.action_id, t.action.model_copy(update=fields))


def script(tmp_path: Path, name: str, code: str) -> str:
    p = tmp_path / name
    p.write_text(code, encoding="utf-8")
    return str(p)


def argv_for(tmp_path: Path, code: str, *rest: str, name: str = "cmd.py") -> list[str]:
    return [PY, script(tmp_path, name, code), *rest]


async def run(runner: ActionRunner, target: ActionTarget, params: dict | None = None, verb: str | None = None) -> dict:
    (step,) = runner.steps(verb or target.action.verb, target, params or {})
    return await step.fn(CancelToken())


DUMP_ARGV = "import json, sys\nprint(json.dumps(sys.argv[1:]))\n"
DUMP_ENV = "import json, os\nprint(json.dumps(sorted(os.environ)))\n"

# A command that starts a grandchild (which ignores TERM, so only the final KILL stops it), then waits 60 s.
HEARTBEAT = """\
import signal, sys, time
for s in ("SIGTERM", "SIGBREAK"):
    if hasattr(signal, s):
        signal.signal(getattr(signal, s), signal.SIG_IGN)
while True:
    with open(sys.argv[1], "a") as f:
        f.write("x\\n")
    time.sleep(0.1)
"""
PARENT = """\
import subprocess, sys, time
subprocess.Popen([sys.executable, sys.argv[1], sys.argv[2]])
time.sleep(60)
"""


def tree_target(tmp_path: Path, **extra) -> tuple[ActionTarget, Path]:
    beat = tmp_path / "beat.txt"
    child = script(tmp_path, "heartbeat.py", HEARTBEAT)
    argv = argv_for(tmp_path, PARENT, child, str(beat), name="parent.py")
    return make(tmp_path, {"argv": argv, **extra}), beat


async def wait_for(cond, seconds: float = 10.0) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if cond():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("condition not met in time")


def lines(p: Path) -> int:
    return len(p.read_text().splitlines()) if p.exists() else 0


async def assert_flat(p: Path) -> None:
    """The heartbeat file stops growing: nobody is writing to it any more."""
    before = lines(p)
    await asyncio.sleep(0.6)
    assert lines(p) == before, "the grandchild is still running"


# ---- render ---------------------------------------------------------------------------------------------------
def test_render_replaces_whole_tokens_only(tmp_path, monkeypatch):
    import importlib
    t = make(tmp_path, {"argv": ["/bin/tool", "--fixed", "{flag}", "plain"],
                        "params": {"flag": {"regex": "^[a-z{}]{1,20}$", "max_len": 20}}})
    assert render(t.action, {"flag": "on"}) == ["/bin/tool", "--fixed", "on", "plain"]
    # The shared request check now refuses a brace in a value that goes into argv, so the value `{flag}` never gets as far
    # as being substituted ...
    with pytest.raises(ActionRefused) as e:
        render(t.action, {"flag": "{flag}"})
    assert "brace" in str(e.value) and "{flag}" not in str(e.value)
    # ... and with that check taken away (a gap in it), render itself still does not substitute a second time
    monkeypatch.setattr(importlib.import_module("clockbot.actions.render"), "check_request", lambda action, params: [])
    assert render(t.action, {"flag": "{flag}"})[2] == "{flag}"


def test_render_never_substitutes_inside_a_longer_string(tmp_path):
    """The loader refuses `--x={flag}` in a file, so a longer string is built around the loader, as any other
    code path could: render must still leave it alone."""
    t = make(tmp_path, {"argv": ["/bin/tool", "{flag}"], "params": {"flag": {"enum": ["on", "off"]}}})
    longer = t.action.model_copy(update={"argv": ["/bin/tool", "--x={flag}", "{flag}", "a{flag}", "{flag} {flag}"]})
    assert render(longer, {"flag": "on"}) == ["/bin/tool", "--x={flag}", "on", "a{flag}", "{flag} {flag}"]


def test_loader_refuses_a_partial_token_so_render_never_sees_one(tmp_path):
    from clockbot.profile import ProfileError
    with pytest.raises(ProfileError) as e:
        make(tmp_path, {"argv": ["/bin/tool", "--x={flag}"], "params": {"flag": {"enum": ["on"]}}})
    assert "whole" in str(e.value)


def test_render_http_body_replaces_whole_string_values_only(tmp_path):
    t = make(tmp_path, {"http": {"method": "POST", "url": "https://api.example.com/flag",
                                 "body": {"name": "{name}", "nested": {"list": ["{name}", "keep"]}, "n": 3,
                                          "fixed": "text"}},
                        "params": {"name": {"enum": ["beta", "gamma"]}}})
    method, url, body = render(t.action, {"name": "beta"})
    assert (method, url) == ("POST", "https://api.example.com/flag")
    assert body == {"name": "beta", "nested": {"list": ["beta", "keep"]}, "n": 3, "fixed": "text"}
    longer = t.action.model_copy(update={"http": t.action.http.model_copy(update={"body": {"k": "x{name}", "{name}": 1}})})
    assert render(longer, {"name": "beta"})[2] == {"k": "x{name}", "{name}": 1}  # not inside a string, not a key


def test_off_list_value_is_refused_at_render_without_the_ops_api(tmp_path):
    marker = tmp_path / "ran.txt"
    code = f"open({str(marker)!r}, 'w').write('ran')\n"
    t = make(tmp_path, {"argv": argv_for(tmp_path, code, "{flag}"), "params": {"flag": {"enum": ["on", "off"]}}})
    for bad in ({"flag": "evil-value"}, {}, {"flag": "on", "extra": "x"}, {"flag": 3}):
        with pytest.raises(ActionRefused) as e:
            render(t.action, bad)
        assert "evil-value" not in str(e.value)
        with pytest.raises(ActionRefused):
            ActionRunner().steps("run_action", t, bad)
    assert not marker.exists()
    assert render(t.action, {"flag": "on"})[-1] == "on"  # the good input still renders


def test_multi_target_service_param_is_checked_and_can_be_a_token(tmp_path):
    spec = {"verb": "run_action", "targets": ["web", "api"], "mode": "ask", "when": WHEN, "argv": ["/bin/t", "{service}"]}
    path = tmp_path / "clockbot.yaml"
    path.write_text(BASE + f"  act: {json.dumps(spec)}\n", encoding="utf-8")
    a = load(path).actions["act"]
    assert render(a, {"service": "api"}) == ["/bin/t", "api"]
    with pytest.raises(ActionRefused):
        render(a, {"service": "db"})
    with pytest.raises(ActionRefused):
        render(a, {})


def test_url_env_unset_or_empty_is_refused_naming_only_the_variable(tmp_path, monkeypatch):
    t = make(tmp_path, {"http": {"method": "POST", "url_env": "HOOK_URL_ENV"}})
    monkeypatch.delenv("HOOK_URL_ENV", raising=False)
    with pytest.raises(ActionRefused) as e:
        render(t.action, {})
    assert "HOOK_URL_ENV" in str(e.value)
    monkeypatch.setenv("HOOK_URL_ENV", "")
    with pytest.raises(ActionRefused):
        render(t.action, {})
    secret = "https://hooks.example.com/services/SECRETPATH123"
    monkeypatch.setenv("HOOK_URL_ENV", secret)
    assert render(t.action, {})[:2] == ("POST", secret)
    for bad in ("not a url with SECRETPATH123", "ftp://h.example.com/SECRETPATH123", "https://u:p@h.example.com/SECRETPATH123"):
        monkeypatch.setenv("HOOK_URL_ENV", bad)
        with pytest.raises(ActionRefused) as e:
            render(t.action, {})
        assert "SECRETPATH123" not in str(e.value) and "HOOK_URL_ENV" in str(e.value)


# ---- argv: what the child sees ------------------------------------------------------------------------------------
async def test_hostile_looking_value_is_one_argv_element_and_never_interpreted(tmp_path, monkeypatch):
    marker = tmp_path / "injected"
    value = f"a b; $(touch {marker}) \"q\" 'r' `x` && | > < $HOME %PATH% \\"
    # an enum param: the loader lets it follow an interpreter (amendment (f)); a regex param there is refused
    t = make(tmp_path, {"argv": argv_for(tmp_path, DUMP_ARGV, "{v}"), "params": {"v": {"enum": ["plain", value]}}})
    res = await run(ActionRunner(), t, {"v": value})
    assert res["outcome"] == "ok"
    assert json.loads(res["output"]) == [value]
    assert not marker.exists()
    assert res["argv"][-1] == value  # the step result names the rendered argv


async def test_child_env_holds_only_the_allow_list(tmp_path, monkeypatch):
    planted = ("ANTHROPIC_API_KEY", "CLOCKBOT_APPROVAL_TOKEN", "FOO_TOKEN", "PLATFORM_KEY")
    for k in planted:
        monkeypatch.setenv(k, "planted-" + k)
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    monkeypatch.setenv("TZ", "UTC")
    t = make(tmp_path, {"argv": argv_for(tmp_path, DUMP_ENV)})
    res = await run(ActionRunner(), t)
    names = {n.upper() for n in json.loads(res["output"])}
    assert not names & set(planted), names
    assert "planted-" not in res["output"]
    # LC_CTYPE: a Python child in the C locale adds it to its own environment; it is not ours
    assert {"PATH", "LANG", "TZ"} <= names <= {"PATH", "LANG", "LC_ALL", "TZ", "LC_CTYPE"}, names
    # a name added to env_allow by the owner reaches the child; nothing else does
    res = await run(ActionRunner(env_allow=("PATH", "FOO_TOKEN")), t)
    names = {n.upper() for n in json.loads(res["output"])}
    assert {"PATH", "FOO_TOKEN"} <= names <= {"PATH", "FOO_TOKEN", "LC_CTYPE"}, names


async def test_child_has_no_stdin_and_starts_at_the_root(tmp_path):
    code = "import json, os, sys\nprint(json.dumps([sys.stdin.read(), os.getcwd()]))\n"
    res = await run(ActionRunner(), make(tmp_path, {"argv": argv_for(tmp_path, code)}))
    stdin, cwd = json.loads(res["output"])
    assert stdin == ""
    assert Path(cwd).parent == Path(cwd)  # a filesystem root


async def test_non_zero_exit_is_failed_with_the_exit_code(tmp_path):
    t = make(tmp_path, {"argv": argv_for(tmp_path, "import sys\nprint('boom')\nsys.exit(3)\n")})
    with pytest.raises(ActionFailed) as e:
        await run(ActionRunner(), t)
    assert "exit code 3" in str(e.value) and "act" in str(e.value) and "boom" not in str(e.value)
    r = e.value.result
    assert (r["outcome"], r["exit_code"], r["action"], r["trust"]) == ("failed", 3, "act", "UNTRUSTED")
    assert r["output"].strip() == "boom"


async def test_a_command_that_cannot_start_is_a_failed_step(tmp_path):
    t = make(tmp_path, {"argv": [str(tmp_path / "no-such-command"), "x"]})
    with pytest.raises(ActionFailed) as e:
        await run(ActionRunner(), t)
    assert "could not start" in str(e.value)
    assert e.value.result["exit_code"] is None


async def test_output_over_4000_chars_is_cut_and_tagged_untrusted(tmp_path):
    big = make(tmp_path, {"argv": argv_for(tmp_path, "import sys\nsys.stdout.write('x' * 10000)\nsys.stderr.write('E' * 10)\n")})
    res = await run(ActionRunner(), big)
    assert len(res["output"]) == 4000 and res["truncated"] is True and res["trust"] == "UNTRUSTED"
    exact = make(tmp_path, {"argv": argv_for(tmp_path, "import sys\nsys.stdout.write('y' * 4000)\n", name="exact.py")})
    res = await run(ActionRunner(), exact)
    assert len(res["output"]) == 4000 and res["truncated"] is False  # the boundary: all of it fits


async def test_step_result_names_action_argv_duration_and_outcome(tmp_path):
    t = make(tmp_path, {"argv": argv_for(tmp_path, "print('hi')\n")}, aid="flip_flag", verb="set_switch")
    res = await run(ActionRunner(), t, verb="set_switch")
    assert res["action"] == "flip_flag" and res["outcome"] == "ok" and res["exit_code"] == 0
    assert res["argv"][0] == PY and isinstance(res["duration_s"], float)


async def test_a_clock_is_used_for_the_duration_only_never_for_the_timeout(tmp_path):
    """The fake clock jumps 5 s per call, so the 60 s limit would be "reached" after 12 polls (about 0.25 s). A command
    that takes 0.6 s must still finish: the limit runs on the real monotonic clock (review M3)."""
    ticks = iter(range(0, 100000, 5))
    t = make(tmp_path, {"argv": argv_for(tmp_path, "import time\ntime.sleep(0.6)\n")})
    res = await run(ActionRunner(clock=lambda: float(next(ticks))), t)
    assert res["outcome"] == "ok"
    assert res["duration_s"] % 5 == 0 and res["duration_s"] >= 5  # the duration came from the injected clock


def test_steps_refuses_a_verb_the_runner_does_not_carry_or_that_is_not_the_actions(tmp_path):
    t = make(tmp_path, {"argv": argv_for(tmp_path, "pass\n")})
    with pytest.raises(ActionRefused):
        ActionRunner().steps("restart", t, {})
    with pytest.raises(ActionRefused):
        ActionRunner().steps("set_switch", t, {})  # the action is a run_action


async def test_resolve_state_and_check(tmp_path, monkeypatch):
    runner = ActionRunner()

    async def states(target) -> list:
        return [(c.state, c.detail) for c in await runner.check(target)]
    t = make(tmp_path, {"argv": argv_for(tmp_path, "pass\n")})
    assert await runner.resolve(t) == "web" and await runner.state(t) == {}
    assert [st for st, _ in await states(t)] == [MET]
    gone = make(tmp_path, {"argv": [str(tmp_path / "missing"), "x"]})
    assert [st for st, _ in await states(gone)] == [NOT_MET]
    notexec = tmp_path / "plain.txt"
    notexec.write_text("x")
    if os.name != "nt":  # on Windows every existing file passes os.access
        assert [st for st, _ in await states(make(tmp_path, {"argv": [str(notexec)]}))] == [NOT_MET]
    h = make(tmp_path, {"http": {"method": "POST", "url_env": "CHK_URL_ENV"}})
    monkeypatch.delenv("CHK_URL_ENV", raising=False)
    (st, detail), = await states(h)
    assert st == NOT_MET and "CHK_URL_ENV" in detail
    monkeypatch.setenv("CHK_URL_ENV", "https://h.example.com/x")
    assert [st for st, _ in await states(h)] == [MET]
    fixed = make(tmp_path, {"http": {"method": "GET", "url": "https://h.example.com/x"}})
    assert [st for st, _ in await states(fixed)] == [MET]
    # check(action, services): the second argument is the profile's services (contract section 6); the runner has no use for it
    assert [c.state for c in await runner.check(t, {})] == [MET]


async def test_a_per_action_timeout_replaces_the_constructors(tmp_path):
    with pytest.raises(TypeError):
        ActionRunner(timeout_s=1.0)  # the limit is the action's own `timeout_s` (amendment (w))
    assert not hasattr(ActionRunner(), "timeout_s")


async def test_a_cancelled_token_starts_nothing(tmp_path):
    marker = tmp_path / "ran.txt"
    t = make(tmp_path, {"argv": argv_for(tmp_path, f"open({str(marker)!r}, 'w').write('x')\n")})
    token = CancelToken()
    token.cancel()
    (step,) = ActionRunner().steps("run_action", t, {})
    with pytest.raises(Cancelled):
        await step.fn(token)
    assert not marker.exists()


# ---- argv: kill and timeout end the whole group ---------------------------------------------------------------------
async def test_kill_mid_run_ends_the_command_and_its_grandchild_within_3_seconds(tmp_path):
    t, beat = tree_target(tmp_path)
    runner = JobRunner(OpsLog(tmp_path / "data"), Lockdown(tmp_path / "data"))
    (step,) = ActionRunner().steps("run_action", t, {})
    task = runner.start("job1", "act", {}, [step])
    await wait_for(lambda: lines(beat) >= 3)
    t0 = time.monotonic()
    await runner.kill()
    took = time.monotonic() - t0
    assert task.done() and runner.results["job1"]["status"] == "cancelled"
    assert took < 3.0, f"the step took {took:.2f} s to end"
    await assert_flat(beat)


async def test_a_kill_by_token_alone_also_ends_the_group(tmp_path):
    t, beat = tree_target(tmp_path)
    token = CancelToken()
    (step,) = ActionRunner().steps("run_action", t, {})
    task = asyncio.create_task(step.fn(token))
    await wait_for(lambda: lines(beat) >= 3)
    t0 = time.monotonic()
    token.cancel()
    with pytest.raises(Cancelled):
        await task
    assert time.monotonic() - t0 < step.longest_wait_s  # the step's own statement of its worst case
    await assert_flat(beat)


async def test_timeout_ends_the_group_and_fails_the_step(tmp_path):
    t, beat = tree_target(tmp_path, timeout_s=1)  # the action's own limit (amendment (w))
    t0 = time.monotonic()
    with pytest.raises(ActionFailed) as e:
        await run(ActionRunner(), t)
    took = time.monotonic() - t0
    assert took < 1.0 + STOP_WORST_CASE_S + 0.5, f"{took:.2f} s"  # the limit, the stop's own worst case, a start-up allowance
    assert "timed out after 1 s" in str(e.value) and e.value.result["outcome"] == "timeout"
    await assert_flat(beat)


async def test_a_command_that_exits_ok_but_leaves_a_member_behind_does_not_leave_it_running(tmp_path):
    beat = tmp_path / "beat.txt"
    child = script(tmp_path, "heartbeat.py", HEARTBEAT)
    code = "import subprocess, sys\nsubprocess.Popen([sys.executable, sys.argv[1], sys.argv[2]])\nprint('started')\n"
    t = make(tmp_path, {"argv": argv_for(tmp_path, code, child, str(beat), name="leaver.py")})
    res = await run(ActionRunner(), t)
    assert res["outcome"] == "ok"
    await assert_flat(beat)


# ---- http ---------------------------------------------------------------------------------------------------------
def client(handler, calls: list | None = None) -> httpx.AsyncClient:
    def wrapped(req: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(req)
        return handler(req)
    return httpx.AsyncClient(transport=httpx.MockTransport(wrapped))


async def test_http_2xx_is_ok_and_sends_one_json_request(tmp_path):
    calls: list[httpx.Request] = []
    t = make(tmp_path, {"http": {"method": "POST", "url": "https://api.example.com/hook?key=1", "body": {"flag": "{v}", "n": 1}},
                        "params": {"v": {"enum": ["on", "off"]}}}, verb="set_switch")
    res = await run(ActionRunner(http=client(lambda r: httpx.Response(204), calls)), t, {"v": "on"}, verb="set_switch")
    assert len(calls) == 1
    req = calls[0]
    assert req.method == "POST" and req.headers["content-type"] == "application/json"
    assert json.loads(req.content) == {"flag": "on", "n": 1}
    assert res["outcome"] == "ok" and res["status"] == 204 and res["method"] == "POST"
    assert res["host"] == "api.example.com" and "key=1" not in repr(res) and "hook" not in repr(res)
    assert res["action"] == "act" and isinstance(res["duration_s"], float)


async def test_http_without_a_body_sends_no_content_type(tmp_path):
    calls: list[httpx.Request] = []
    t = make(tmp_path, {"http": {"method": "GET", "url": "https://api.example.com/x"}})
    await run(ActionRunner(http=client(lambda r: httpx.Response(200, text="fine"), calls)), t)
    assert "content-type" not in calls[0].headers and calls[0].content == b""


async def test_http_500_is_failed_with_the_status(tmp_path):
    t = make(tmp_path, {"http": {"method": "POST", "url": "https://api.example.com/x"}})
    with pytest.raises(ActionFailed) as e:
        await run(ActionRunner(http=client(lambda r: httpx.Response(500, text="server says no"))), t)
    assert "500" in str(e.value) and "server says no" not in str(e.value)
    assert e.value.result["status"] == 500 and e.value.result["trust"] == "UNTRUSTED"
    assert e.value.result["output"] == "server says no"


async def test_http_redirect_is_not_followed_and_is_a_failure(tmp_path):
    calls: list[httpx.Request] = []
    t = make(tmp_path, {"http": {"method": "POST", "url": "https://api.example.com/x"}})
    handler = lambda r: httpx.Response(302, headers={"location": "https://elsewhere.example.com/y"})  # noqa: E731
    with pytest.raises(ActionFailed) as e:
        await run(ActionRunner(http=client(handler, calls)), t)
    assert len(calls) == 1 and e.value.result["status"] == 302


async def test_http_is_not_retried_and_a_transport_error_is_a_failed_step(tmp_path):
    calls: list[httpx.Request] = []

    def boom(req):
        raise httpx.ConnectError("refused SECRETQUERY")
    t = make(tmp_path, {"http": {"method": "POST", "url": "https://api.example.com/x?q=SECRETQUERY"}})
    with pytest.raises(ActionFailed) as e:
        await run(ActionRunner(http=client(boom, calls)), t)
    assert len(calls) == 1 and "SECRETQUERY" not in str(e.value) and "SECRETQUERY" not in repr(e.value.result)


async def test_http_output_is_cut_and_tagged_untrusted(tmp_path):
    t = make(tmp_path, {"http": {"method": "GET", "url": "https://api.example.com/x"}})
    res = await run(ActionRunner(http=client(lambda r: httpx.Response(200, text="z" * 9000))), t)
    assert len(res["output"]) == 4000 and res["truncated"] is True and res["trust"] == "UNTRUSTED"


async def test_http_url_env_is_read_at_run_time_and_unset_refuses_without_echo(tmp_path, monkeypatch):
    t = make(tmp_path, {"http": {"method": "POST", "url_env": "RUN_HOOK_ENV"}})
    monkeypatch.delenv("RUN_HOOK_ENV", raising=False)
    with pytest.raises(ActionRefused) as e:
        ActionRunner().steps("run_action", t, {})
    assert "RUN_HOOK_ENV" in str(e.value)
    calls: list[httpx.Request] = []
    monkeypatch.setenv("RUN_HOOK_ENV", "https://hooks.example.com/T0/SECRETPATH?x=1")
    res = await run(ActionRunner(http=client(lambda r: httpx.Response(200), calls)), t)
    assert str(calls[0].url) == "https://hooks.example.com/T0/SECRETPATH?x=1"
    assert res["host"] == "hooks.example.com" and "SECRETPATH" not in repr(res)


# ---- round A fixes (review p6c-opus-review, lead's calls) -----------------------------------------------------------
# H1: a batch file as argv[0]
@pytest.mark.parametrize("name", ["TOOL.BAT", "tool.bat", "x.cmd", "X.Cmd", "x.cmd.", "x.cmd ", "x.bat. . ", "dir/sub.cmd",
                                  "C:\tools\run.BAT", "x.cmd..."])
def test_batch_file_names_are_recognised_after_windows_strips_trailing_dots_and_spaces(name):
    from clockbot.actions.render import is_batch_file
    assert is_batch_file(name)


@pytest.mark.parametrize("name", ["x.bash", "xbat", "bat", "x.cmdline", "x.bat.exe", "cmd.exe", "x.batx", "x.py", "run"])
def test_other_names_are_not_batch_files(name):
    from clockbot.actions.render import is_batch_file
    assert not is_batch_file(name)


@pytest.mark.parametrize("name", ["TOOL.BAT", "x.cmd.", "x.cmd "])
def test_steps_refuses_a_batch_file_as_argv0_on_every_os_naming_the_action_and_the_rule(tmp_path, name):
    marker = tmp_path / "ran.txt"
    spec = {"argv": [str(tmp_path / name), "{v}"], "params": {"v": {"enum": ["a"]}}}
    if name == "TOOL.BAT":  # the loader now refuses this one itself ("x.cmd." and "x.cmd " still load: the runner is the net)
        with pytest.raises(ProfileError) as pe:
            make(tmp_path, spec, aid="flip")
        assert "batch file" in str(pe.value.reasons[0].message)
    base = make(tmp_path, {"argv": [PY, "{v}"], "params": {"v": {"enum": ["a"]}}}, aid="flip")
    t = past_loader(base, argv=(str(tmp_path / name), "{v}"))  # the runner's own refusal, whatever the loader did
    with pytest.raises(ActionRefused) as e:
        ActionRunner().steps("run_action", t, {"v": "a"})
    msg = str(e.value)
    assert "flip" in msg and ".bat" in msg and ".cmd" in msg and "cmd.exe" in msg
    assert str(tmp_path) not in msg and name not in msg  # never a value
    assert not marker.exists()
    ok = make(tmp_path, {"argv": [str(tmp_path / "tool.bash"), "{v}"], "params": {"v": {"enum": ["a"]}}})
    (step,) = ActionRunner().steps("run_action", ok, {"v": "a"})  # the neighbour name is not refused
    assert step.name == "run_act"



@pytest.mark.skipif(sys.platform != "win32", reason="cmd.exe parses a batch file's command line on Windows only")
async def test_windows_batch_file_never_lets_a_request_value_reach_cmd_exe(tmp_path):
    """The review's probe_bat_windows case: `x&echo.>marker` (no space, so Python adds no quotes) ran as a command."""
    bat = tmp_path / "tool.bat"
    bat.write_text("@echo off\r\necho arg1=[%1]\r\n", encoding="ascii")
    marker = tmp_path / "INJECTED.txt"
    value = f"x&echo.>{marker}"
    with pytest.raises(ProfileError):  # the loader now refuses the file itself
        make(tmp_path, {"argv": [str(bat), "{v}"], "params": {"v": {"enum": ["plain", value]}}})
    base = make(tmp_path, {"argv": [PY, "{v}"], "params": {"v": {"enum": ["plain", value]}}})
    t = past_loader(base, argv=(str(bat), "{v}"))  # the runner's own layer, for a caller that skipped the loader
    runner = ActionRunner(env_allow=("PATH", "SYSTEMROOT", "COMSPEC"))
    refused = False
    try:
        await run(runner, t, {"v": value})
    except ActionRefused:
        refused = True
    assert not marker.exists(), "cmd.exe ran the second half of the request value as a command"
    assert refused


# M1: NUL and lone surrogates in a request value
BAD_VALUES = [("NUL after letters", "SECRETVALUE9\x00"), ("surrogate after letters", "SECRETVALUE9\ud800"),
              ("NUL in the middle", "a\x00b"), ("NUL alone", "\x00"), ("first surrogate", "a\ud800b"),
              ("a low surrogate", "\udc80"), ("last surrogate", "x\udfff")]
GOOD_ODD_VALUES = ["a\x01b", "\x1f", "\x7f", "\ud7ff", "\ue000", "caf\u00e9", "\U0001f600"]  # control chars: the owner's regex governs
def assert_value_not_echoed(message: str, value: str) -> None:
    """The whole value is not in the message, nor is any run of 4 or more letters and digits taken from it, nor is any
    odd (non letter, non digit) character of it."""
    import re as _re
    assert value not in message, "the whole value is in the message"
    for run in _re.findall("[A-Za-z0-9]{4,}", value):
        assert run not in message, f"part of the value ({len(run)} characters) is in the message"
    assert not any(ch in message for ch in value if not ch.isalnum()), "an odd character of the value is in the message"


REGEX_ACTION = {"argv": ["/bin/tool", "{v}"], "params": {"v": {"regex": "^.{1,20}$", "max_len": 20}}}


@pytest.mark.parametrize("value", [v for _, v in BAD_VALUES], ids=[n for n, _ in BAD_VALUES])
def test_render_and_steps_refuse_a_nul_or_lone_surrogate_naming_the_param_only(tmp_path, value):
    t = make(tmp_path, REGEX_ACTION)
    for call in (lambda: render(t.action, {"v": value}), lambda: ActionRunner().steps("run_action", t, {"v": value})):
        with pytest.raises(ActionRefused) as e:
            call()
        msg = str(e.value)
        assert "`v`" in msg or " v " in msg  # names the param (the loader's own reason or ours)
        if "\x00" in value:  # the loader lets a NUL through: ours is the refusal
            assert "NUL" in msg and "surrogate" in msg
        assert_value_not_echoed(msg, value)


@pytest.mark.parametrize("value", GOOD_ODD_VALUES)
def test_other_odd_characters_still_render_because_the_owners_regex_governs_them(tmp_path, value):
    """Every character the shared request rule lets through renders, as one argv element and as a body value, and the
    owner's regex is the only other rule. A C0 control character (other than tab) is now refused by that shared rule
    itself, in argv and in a body alike: the refusal names the param and never echoes the value."""
    from clockbot.profile import check_request
    t = make(tmp_path, REGEX_ACTION)
    body = make(tmp_path, {"http": {"method": "POST", "url": "https://api.example.com/x", "body": {"k": "{v}"}},
                           "params": {"v": {"regex": "^.{1,20}$", "max_len": 20}}})
    if check_request(t.action, {"v": value}):
        for target in (t, body):
            with pytest.raises(ActionRefused) as e:
                render(target.action, {"v": value})
            assert "`v`" in str(e.value)  # the param is named (argv has its own, wider wording; a body says "control character")
            assert target is t or "control character" in str(e.value)
            assert_value_not_echoed(str(e.value), value)
        assert value in ("ab", "")  # only the C0 cases are refused; nothing else slipped into the refusal
    else:
        assert render(t.action, {"v": value}) == ["/bin/tool", value]
        assert render(body.action, {"v": value})[2] == {"k": value}


async def test_a_nul_in_a_command_is_a_failed_step_naming_the_type_only(tmp_path):
    with pytest.raises(ActionFailed) as e:
        await ActionRunner()._run_argv("act", [PY, "a\x00b"], CancelToken())
    assert "ValueError" in str(e.value) and "a\x00b" not in str(e.value) and "act" in str(e.value)
    assert e.value.result["outcome"] == "failed" and e.value.result["exit_code"] is None


async def test_a_lone_surrogate_in_a_command_never_escapes_the_step(tmp_path):
    """POSIX cannot encode it (a failed step); Windows passes UTF-16 through and may run it. Either way: no exception
    other than ActionFailed, and no part of the value in the message."""
    try:
        res = await ActionRunner()._run_argv("act", [PY, "-c", "pass", "a\ud800b"], CancelToken())
        assert res["outcome"] == "ok" and sys.platform == "win32"
    except ActionFailed as e:
        assert "UnicodeEncodeError" in str(e) and "a\ud800b" not in str(e) and "ud800" not in str(e)
        assert e.result["exit_code"] is None


async def test_a_lone_surrogate_in_an_http_body_is_a_failed_step_naming_the_type_only(tmp_path):
    calls: list[httpx.Request] = []
    with pytest.raises(ActionFailed) as e:
        await ActionRunner(http=client(lambda r: httpx.Response(200), calls))._run_http(
            "act", "POST", "https://api.example.com/x", {"k": "a\ud800b"}, CancelToken())
    assert "UnicodeEncodeError" in str(e.value) and "ud800" not in str(e.value) and "a\ud800b" not in str(e.value)
    assert not calls and e.value.result["status"] is None


async def test_a_url_the_http_client_cannot_build_is_a_failed_step(tmp_path, monkeypatch):
    t = make(tmp_path, {"http": {"method": "POST", "url_env": "BAD_URL_ENV"}})
    monkeypatch.setenv("BAD_URL_ENV", "https://hooks.example.com/SECRETPATH\x01x")
    with pytest.raises(ActionFailed) as e:
        await run(ActionRunner(http=client(lambda r: httpx.Response(200))), t)
    assert "InvalidURL" in str(e.value) and "SECRETPATH" not in str(e.value) and "SECRETPATH" not in repr(e.value.result)


async def test_a_job_whose_step_hits_a_bad_value_ends_failed_not_running(tmp_path):
    from clockbot.opsapi.jobs import Step
    runner = ActionRunner()

    async def bad_argv(token):
        return await runner._run_argv("act", [PY, "a\x00b"], token)

    async def bad_http(token):
        return await ActionRunner(http=client(lambda r: httpx.Response(200)))._run_http(
            "act", "POST", "https://api.example.com/x", {"k": "a\ud800b"}, token)

    jr = JobRunner(OpsLog(tmp_path / "data"), Lockdown(tmp_path / "data"))
    for job, fn in (("j1", bad_argv), ("j2", bad_http)):
        await jr.start(job, "act", {}, [Step("run_act", fn)])
        assert jr.results[job]["status"] == "failed", jr.results[job]
        assert "act:" in jr.results[job]["error"] and "a\x00b" not in jr.results[job]["error"]


# Shared names (contract section 6): the runner acts as the driver of set_switch and run_action
def test_action_failed_is_a_driver_error_and_still_a_step_failure():
    from clockbot.drivers.base import DriverError
    from clockbot.opsapi.jobs import StepFailed
    assert issubclass(ActionFailed, DriverError) and issubclass(ActionFailed, StepFailed)
    try:
        raise ActionFailed("act: exit code 3", {"outcome": "failed"})
    except DriverError as e:  # what a registry that treats the runner as a driver writes
        assert isinstance(e, ActionFailed) and e.result == {"outcome": "failed"} and "exit code 3" in str(e)


async def test_a_failed_step_is_caught_by_except_driver_error(tmp_path):
    from clockbot.drivers.base import DriverError
    t = make(tmp_path, {"argv": argv_for(tmp_path, "import sys\nsys.exit(3)\n")})
    with pytest.raises(DriverError):
        await run(ActionRunner(), t)
    with pytest.raises(DriverError):  # "could not start" is also a DriverError
        await run(ActionRunner(), make(tmp_path, {"argv": [str(tmp_path / "no-such-command")]}))


async def test_check_returns_the_shared_check_records(tmp_path, monkeypatch):
    from clockbot.drivers.base import Check
    from clockbot.opsapi.preconditions import Check as PreCheck
    assert Check is PreCheck
    runner = ActionRunner()
    monkeypatch.setenv("CHK2_URL_ENV", "https://h.example.com/SECRETPATH")
    for target in (make(tmp_path, {"argv": argv_for(tmp_path, "pass\n")}),
                   make(tmp_path, {"argv": [str(tmp_path / "missing")]}),
                   make(tmp_path, {"http": {"method": "POST", "url_env": "CHK2_URL_ENV"}}),
                   make(tmp_path, {"http": {"method": "GET", "url": "https://h.example.com/x"}})):
        for c in await runner.check(target):
            assert isinstance(c, Check) and c.state in (MET, NOT_MET) and c.name and c.detail
            assert "SECRETPATH" not in c.detail and "SECRETPATH" not in repr(c)
            assert isinstance(c.as_dict(), dict)


async def test_check_reports_a_batch_file_as_not_met(tmp_path):
    bat = tmp_path / "tool.bat"
    bat.write_text("@echo off\r\n")
    with pytest.raises(ProfileError):  # the loader now refuses the file itself
        make(tmp_path, {"argv": [str(bat)]})
    (c,) = await ActionRunner().check(past_loader(make(tmp_path, {"argv": [PY]}), argv=(str(bat),)))
    assert c.state == NOT_MET and "batch" in c.detail


# L2: a token as argv[0] is refused even when the loader was skipped
def test_render_refuses_a_token_at_argv0_even_without_the_loader(tmp_path):
    t = make(tmp_path, {"argv": ["/bin/tool", "{flag}"], "params": {"flag": {"enum": ["/bin/evil", "on"]}}})
    for bad_argv in (["{flag}", "x"], ["{flag}"], ["{unknown}", "{flag}"]):
        a = t.action.model_copy(update={"argv": bad_argv})
        with pytest.raises(ActionRefused) as e:
            render(a, {"flag": "/bin/evil"})
        assert "argv[0]" in str(e.value) and "/bin/evil" not in str(e.value)
        with pytest.raises(ActionRefused):
            ActionRunner().steps("run_action", ActionTarget("act", a), {"flag": "/bin/evil"})
    longer = t.action.model_copy(update={"argv": ["/bin/{flag}", "{flag}"]})  # not a whole token: just a name
    assert render(longer, {"flag": "on"}) == ["/bin/{flag}", "on"]
    assert render(t.action, {"flag": "on"}) == ["/bin/tool", "on"]


# (q): tuples and any Mapping in the body, tuples in argv
def test_render_treats_a_tuple_like_a_list_and_any_mapping_like_a_dict(tmp_path):
    from types import MappingProxyType
    t = make(tmp_path, {"http": {"method": "POST", "url": "https://api.example.com/x", "body": {"k": "{name}"}},
                        "params": {"name": {"enum": ["beta"]}}})
    body = {"l": ("{name}", "keep"), "m": MappingProxyType({"k": "{name}", "n": (("{name}",), 2)}), "s": "{name}"}
    h = t.action.http.model_copy(update={"body": body})
    got = render(t.action.model_copy(update={"http": h}), {"name": "beta"})[2]
    assert got == {"l": ["beta", "keep"], "m": {"k": "beta", "n": [["beta"], 2]}, "s": "beta"}
    assert not any("{name}" in repr(v) for v in got.values())
    a = make(tmp_path, {"argv": ["/bin/tool", "{flag}"], "params": {"flag": {"enum": ["on"]}}}).action
    assert render(a.model_copy(update={"argv": ("/bin/tool", "--x", "{flag}")}), {"flag": "on"}) == ["/bin/tool", "--x", "on"]


# L3: the runner owns its HTTP client
def test_the_default_http_client_ignores_the_environment_and_never_follows_redirects(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    c = ActionRunner.default_client()
    assert c.trust_env is False and c.follow_redirects is False
    mine = httpx.AsyncClient()
    assert ActionRunner(http=mine).http is mine  # an injected client is used as given (tests; the part 8 egress client)


async def test_a_call_without_an_injected_client_uses_the_default_client_and_closes_it(tmp_path, monkeypatch):
    t = make(tmp_path, {"http": {"method": "GET", "url": "https://api.example.com/x"}})
    made: list[httpx.AsyncClient] = []

    def fake_default():
        made.append(httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, text="hi")),
                                      trust_env=False, follow_redirects=False))
        return made[-1]
    monkeypatch.setattr(ActionRunner, "default_client", staticmethod(fake_default))
    assert (await run(ActionRunner(), t))["output"] == "hi"
    assert len(made) == 1 and made[0].is_closed
    cl = client(lambda r: httpx.Response(200, text="injected"))
    assert (await run(ActionRunner(http=cl), t))["output"] == "injected"
    assert len(made) == 1 and not cl.is_closed  # the injected client is the caller's: not replaced, not closed


async def test_proxy_environment_variables_do_not_apply_to_a_call(tmp_path, monkeypatch):
    """A real loopback call with HTTP_PROXY pointing at a dead port: it only succeeds when the proxy is ignored."""
    import http.server
    import threading

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"direct")

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
        monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
        monkeypatch.setenv("NO_PROXY", "")
        t = make(tmp_path, {"http": {"method": "GET", "url": f"http://127.0.0.1:{srv.server_address[1]}/x"}})
        res = await run(ActionRunner(), t)
        assert res["outcome"] == "ok" and res["output"] == "direct"
    finally:
        srv.shutdown()
        srv.server_close()


# L4: an env-sourced value is never kept in the stored output
async def test_the_url_env_value_is_redacted_from_a_server_that_echoes_the_request(tmp_path, monkeypatch):
    secret_url = "https://hooks.example.com/T0/SECRETPATH?x=1"
    monkeypatch.setenv("ECHO_URL_ENV", secret_url)
    t = make(tmp_path, {"http": {"method": "POST", "url_env": "ECHO_URL_ENV"}})
    echoes = [lambda r: f"you called {r.url}", lambda r: f"{r.method} {r.url.raw_path.decode()} HTTP/1.1",
              lambda r: f"path={r.url.path}", lambda r: f"{secret_url} and again {secret_url}"]
    for echo in echoes:
        res = await run(ActionRunner(http=client(lambda r: httpx.Response(200, text=echo(r)))), t)
        assert "SECRETPATH" not in repr(res) and "<redacted>" in res["output"], res["output"]
    with pytest.raises(ActionFailed) as e:  # a failing call keeps the output too, redacted the same way
        await run(ActionRunner(http=client(lambda r: httpx.Response(500, text=f"bad {r.url}"))), t)
    assert "SECRETPATH" not in repr(e.value.result) and "<redacted>" in e.value.result["output"]
    assert e.value.result["output"].startswith("bad ")
    # no echo: the output is unchanged; a fixed url written in the file is not a secret and is left alone
    assert (await run(ActionRunner(http=client(lambda r: httpx.Response(200, text="fine"))), t))["output"] == "fine"
    fixed = make(tmp_path, {"http": {"method": "GET", "url": "https://api.example.com/x"}})
    res = await run(ActionRunner(http=client(lambda r: httpx.Response(200, text=f"at {r.url}"))), fixed)
    assert res["output"] == "at https://api.example.com/x"


async def test_a_redacted_value_cut_by_the_4000_character_limit_is_not_left_half_visible(tmp_path, monkeypatch):
    monkeypatch.setenv("ECHO2_URL_ENV", "https://hooks.example.com/T0/SECRETPATH")
    t = make(tmp_path, {"http": {"method": "POST", "url_env": "ECHO2_URL_ENV"}})
    body = "z" * 3975 + " https://hooks.example.com/T0/SECRETPATH tail"  # the 4,000th character falls inside the URL
    res = await run(ActionRunner(http=client(lambda r: httpx.Response(200, text=body))), t)
    assert "hooks" not in res["output"] and "https" not in res["output"] and "<redacted>" in res["output"]


# L6: the reader thread and the pipe do not outlive the step
ESCAPEE = "import os, sys, time\nos.setsid()\nopen(sys.argv[1], 'w').write(str(os.getpid()))\ntime.sleep(25)\n"
LEAVER = """\
import os, subprocess, sys, time
subprocess.Popen([sys.executable, sys.argv[1], sys.argv[2]])
end = time.time() + 10
while time.time() < end and not (os.path.exists(sys.argv[2]) and open(sys.argv[2]).read()):
    time.sleep(0.05)
print("left")
"""


def pumps() -> list:
    import threading
    return [t for t in threading.enumerate() if type(t).__name__ == "_Pump" and t.is_alive()]


@pytest.mark.skipif(sys.platform == "win32", reason="leaving the group with setsid is POSIX only")
async def test_a_member_that_left_the_group_and_holds_the_pipe_does_not_keep_the_reader_or_the_pipe(tmp_path):
    import signal
    pidfile = tmp_path / "escapee.pid"
    esc = script(tmp_path, "escapee.py", ESCAPEE)
    t = make(tmp_path, {"argv": argv_for(tmp_path, LEAVER, esc, str(pidfile), name="leaver.py")})
    fds = lambda: len(os.listdir("/proc/self/fd")) if os.path.isdir("/proc/self/fd") else 0  # noqa: E731
    before = fds()
    try:
        res = await run(ActionRunner(), t)
        assert res["outcome"] == "ok" and res["output"].strip() == "left"
        assert pidfile.read_text().strip().isdigit()  # the escapee is alive and still holds our pipe's write end
        await wait_for(lambda: not pumps(), 2.0)  # the reader gave up and closed its end
        assert fds() <= before, f"{fds() - before} descriptors left open"
    finally:
        if pidfile.exists() and pidfile.read_text().strip().isdigit():
            try:
                os.kill(int(pidfile.read_text()), signal.SIGKILL)
            except OSError:
                pass


# ======================================================================================================================
# Round B: (k) headers_env, (l) PARAM_TOKEN_RE, (w) per-action timeout_s, the async check, DriverRefused, longest_wait_s
# ======================================================================================================================
def test_render_itself_refuses_nul_and_surrogates_when_check_request_is_skipped(tmp_path, monkeypatch):
    import importlib
    r = importlib.import_module("clockbot.actions.render")  # the package attribute `render` is the function
    t = make(tmp_path, REGEX_ACTION)
    monkeypatch.setattr(r, "check_request", lambda action, params: [])  # as if the loader's rule had a gap
    for _, value in BAD_VALUES:
        with pytest.raises(ActionRefused) as e:
            render(t.action, {"v": value})
        assert "param v" in str(e.value) and "NUL" in str(e.value)
        assert_value_not_echoed(str(e.value), value)
    assert render(t.action, {"v": "fine"}) == ["/bin/tool", "fine"]


# (l) one whole-token rule, in one place
def test_render_uses_the_loaders_token_rule_not_its_own():
    import importlib
    r = importlib.import_module("clockbot.actions.render")
    from clockbot.profile import PARAM_TOKEN_RE
    assert r.PARAM_TOKEN_RE is PARAM_TOKEN_RE
    assert not hasattr(r, "_TOKEN")


# questions settled by the lead: ActionRefused is a DriverRefused; check, resolve and state are async
def test_action_refused_is_a_driver_refused_so_except_driver_error_catches_it(tmp_path):
    from clockbot.drivers.base import DriverError, DriverRefused
    assert issubclass(ActionRefused, DriverRefused) and issubclass(ActionRefused, DriverError)
    assert issubclass(ActionRefused, ValueError)
    t = make(tmp_path, {"argv": argv_for(tmp_path, "pass\n")})
    with pytest.raises(DriverError) as e:
        ActionRunner().steps("restart", t, {})
    assert isinstance(e.value, ActionRefused) and e.value.reasons


def test_steps_stay_sync_and_check_resolve_state_are_coroutines(tmp_path):
    import inspect
    r = ActionRunner()
    assert not inspect.iscoroutinefunction(r.steps)
    assert all(inspect.iscoroutinefunction(f) for f in (r.check, r.resolve, r.state))


# (k) headers_env
HDR = {"method": "POST", "url": "https://api.example.com/x",
       "headers_env": {"X-Hook-Key": "HOOK_KEY_ENV", "Authorization": "HOOK_AUTH_ENV"}}


def hdr_env(monkeypatch, key="key-one-SECRETKEY1", auth="Bearer tok-SECRETTOK1"):
    monkeypatch.setenv("HOOK_KEY_ENV", key)
    monkeypatch.setenv("HOOK_AUTH_ENV", auth)


async def test_headers_env_values_are_read_when_the_step_runs_and_sent(tmp_path, monkeypatch):
    hdr_env(monkeypatch)
    calls: list[httpx.Request] = []
    t = make(tmp_path, {"http": HDR})
    (step,) = ActionRunner(http=client(lambda r: httpx.Response(204), calls)).steps("run_action", t, {})
    monkeypatch.setenv("HOOK_KEY_ENV", "key-two-SECRETKEY2")  # changed after the step was built: read at run time
    res = await step.fn(CancelToken())
    assert calls[0].headers["x-hook-key"] == "key-two-SECRETKEY2"
    assert calls[0].headers["authorization"] == "Bearer tok-SECRETTOK1"
    blob = repr(res).lower()
    assert "secretkey" not in blob and "secrettok" not in blob  # no value in the step result
    assert "x-hook-key" not in blob and "authorization" not in blob  # no header name either


async def test_a_header_env_var_that_is_unset_or_empty_is_a_failed_step_naming_the_variable(tmp_path, monkeypatch):
    t = make(tmp_path, {"http": HDR})
    for missing in (None, ""):
        hdr_env(monkeypatch)
        if missing is None:
            monkeypatch.delenv("HOOK_AUTH_ENV")
        else:
            monkeypatch.setenv("HOOK_AUTH_ENV", missing)
        calls: list[httpx.Request] = []
        runner = ActionRunner(http=client(lambda r: httpx.Response(204), calls))
        (step,) = runner.steps("run_action", t, {})  # building the step is fine: the variable is read when it runs
        with pytest.raises(ActionFailed) as e:
            await step.fn(CancelToken())
        assert "HOOK_AUTH_ENV" in str(e.value) and "act" in str(e.value)
        assert "SECRETKEY" not in str(e.value) and "SECRETKEY" not in repr(e.value.result)
        assert not calls and e.value.result["outcome"] == "failed" and e.value.result["status"] is None


@pytest.mark.parametrize("bad", ["a\r\nX-Evil: 1", "a\nb", "a\rb"], ids=["crlf", "lf", "cr"])  # (an env value cannot hold NUL)
async def test_a_header_value_with_a_line_break_or_nul_is_a_failed_step_naming_the_variable(tmp_path, monkeypatch, bad):
    hdr_env(monkeypatch, key=bad)
    calls: list[httpx.Request] = []
    with pytest.raises(ActionFailed) as e:
        await run(ActionRunner(http=client(lambda r: httpx.Response(204), calls)), make(tmp_path, {"http": HDR}))
    assert "HOOK_KEY_ENV" in str(e.value) and "X-Evil" not in str(e.value) and "X-Evil" not in repr(e.value.result)
    assert not calls


async def test_header_values_are_redacted_from_a_server_that_echoes_them(tmp_path, monkeypatch):
    hdr_env(monkeypatch)
    t = make(tmp_path, {"http": HDR})
    echoes = [lambda r: str(dict(r.headers)), lambda r: "token is " + r.headers["authorization"].split()[1],
              lambda r: "key=" + r.headers["x-hook-key"]]
    for echo in echoes:
        res = await run(ActionRunner(http=client(lambda r: httpx.Response(200, text=echo(r)))), t)
        assert "SECRETKEY" not in repr(res) and "SECRETTOK" not in repr(res) and "<redacted>" in res["output"], res["output"]
    with pytest.raises(ActionFailed) as e:  # a failing call keeps its output too, redacted the same way
        await run(ActionRunner(http=client(lambda r: httpx.Response(500, text=str(dict(r.headers))))), t)
    assert "SECRETKEY" not in repr(e.value.result) and "<redacted>" in e.value.result["output"]
    # a server that echoes nothing of ours: the output is left as it is
    assert (await run(ActionRunner(http=client(lambda r: httpx.Response(200, text="fine"))), t))["output"] == "fine"


async def test_header_values_never_reach_the_job_log_or_the_job_record(tmp_path, monkeypatch):
    from clockbot.opsapi.jobs import Step
    hdr_env(monkeypatch)
    t = make(tmp_path, {"http": HDR})
    (step,) = ActionRunner(http=client(lambda r: httpx.Response(200, text=str(dict(r.headers))))).steps("run_action", t, {})
    jr = JobRunner(OpsLog(tmp_path / "data"), Lockdown(tmp_path / "data"))
    await jr.start("j1", "act", {}, [Step(step.name, step.fn)])
    assert jr.results["j1"]["status"] == "done"
    on_disk = "".join(p.read_text(errors="replace") for p in (tmp_path / "data").rglob("*") if p.is_file())
    assert "step_done" in on_disk and "<redacted>" in on_disk
    assert "SECRETKEY" not in on_disk and "SECRETTOK" not in on_disk and "SECRETKEY" not in repr(jr.results)


def test_a_content_type_header_with_a_json_body_is_refused_before_anything_runs(tmp_path):
    with_body = {"method": "POST", "url": "https://api.example.com/x", "body": {"a": 1},
                 "headers_env": {"content-TYPE": "CT_ENV"}}
    with pytest.raises(ProfileError) as pe:  # the loader now refuses it itself
        make(tmp_path, {"http": with_body})
    assert "Content-Type" in pe.value.reasons[0].message
    base = make(tmp_path, {"http": {k: v for k, v in with_body.items() if k != "headers_env"}})
    past = past_loader(base, http=base.action.http.model_copy(update={"headers_env": with_body["headers_env"]}))
    with pytest.raises(ActionRefused) as e:  # the runner's own layer for a caller that skipped the loader
        ActionRunner().steps("run_action", past, {})
    assert "act" in str(e.value) and "Content-Type" in str(e.value) and "CT_ENV" not in str(e.value)
    no_body = {k: v for k, v in with_body.items() if k != "body"}
    (step,) = ActionRunner().steps("run_action", make(tmp_path, {"http": no_body}), {})  # no body: the owner's header stands
    assert step.name == "run_act"


async def test_check_has_one_record_per_header_env_var_naming_the_variable_never_the_value(tmp_path, monkeypatch):
    hdr_env(monkeypatch)
    monkeypatch.delenv("HOOK_AUTH_ENV")
    cs = await ActionRunner().check(make(tmp_path, {"http": HDR}))
    assert [c.name for c in cs if not c.name.startswith("header_env_set")] == ["url_fixed"] and len(cs) == 3
    cs = [c for c in cs if c.name.startswith("header_env_set")]
    ok = next(c for c in cs if "HOOK_KEY_ENV" in c.detail)
    bad = next(c for c in cs if "HOOK_AUTH_ENV" in c.detail)
    assert ok.state == MET and bad.state == NOT_MET
    assert "SECRETKEY" not in repr(cs) and "X-Hook-Key" not in repr(cs)
    url_env = {"method": "POST", "url_env": "CHK3_URL_ENV", "headers_env": {"X-A": "HOOK_KEY_ENV"}}
    monkeypatch.setenv("CHK3_URL_ENV", "https://h.example.com/x")
    cs = await ActionRunner().check(make(tmp_path, {"http": url_env}))
    assert sorted(c.name for c in cs) == ["header_env_set:HOOK_KEY_ENV", "url_env_set"] and all(c.state == MET for c in cs)


# (w) the action's own timeout_s
SLEEP_2S = "import time\ntime.sleep(2)\n"


async def test_each_action_has_its_own_timeout(tmp_path):
    runner = ActionRunner()
    short = make(tmp_path, {"argv": argv_for(tmp_path, SLEEP_2S, name="s.py"), "timeout_s": 1}, aid="short")
    t0 = time.monotonic()
    with pytest.raises(ActionFailed) as e:
        await run(runner, short)
    assert time.monotonic() - t0 < 1.0 + STOP_WORST_CASE_S + 0.5  # the limit, the stop's own worst case, a start-up allowance
    assert "timed out after 1 s" in str(e.value) and e.value.result["outcome"] == "timeout"
    assert e.value.result["timeout_s"] == 1
    roomy = make(tmp_path, {"argv": argv_for(tmp_path, SLEEP_2S, name="s2.py"), "timeout_s": 30}, aid="roomy")
    res = await run(runner, roomy)  # the same command, another action, another limit
    assert res["outcome"] == "ok" and res["timeout_s"] == 30
    default = make(tmp_path, {"argv": argv_for(tmp_path, "pass\n", name="d.py")}, aid="dflt")
    assert (await run(runner, default))["timeout_s"] == 60  # the loader's default


async def test_an_http_call_is_limited_by_the_actions_timeout_and_names_it(tmp_path):
    async def hang(request):
        await asyncio.sleep(30)
        return httpx.Response(200)
    cl = httpx.AsyncClient(transport=httpx.MockTransport(hang))
    t = make(tmp_path, {"http": {"method": "POST", "url": "https://api.example.com/x"}, "timeout_s": 1})
    t0 = time.monotonic()
    with pytest.raises(ActionFailed) as e:
        await run(ActionRunner(http=cl), t)
    assert 0.9 < time.monotonic() - t0 < 3.0
    assert "timed out after 1 s" in str(e.value) and e.value.result["outcome"] == "timeout"
    assert e.value.result["timeout_s"] == 1


# longest_wait_s (contract section 6, settled 15:00 UTC)
def test_steps_are_driver_steps_naming_their_longest_wait(tmp_path):
    from clockbot.actions.run import (HTTP_STOP_S, STOP_WORST_CASE_S, TERM_GRACE_S, _HTTP_CANCEL_WAIT_S, _HTTP_LOOK_S,
                                      _HTTP_SLACK_S)
    from clockbot.drivers.base import DriverStep
    (a,) = ActionRunner().steps("run_action", make(tmp_path, {"argv": argv_for(tmp_path, "pass\n")}), {})
    (h,) = ActionRunner().steps("run_action", make(tmp_path, {"http": {"method": "GET", "url": "https://h.example.com/x"}}), {})
    assert isinstance(a, DriverStep) and isinstance(h, DriverStep)
    # a kill sends TERM, waits at most the 2 s grace, sends KILL, waits at most 1 s for the leader, plus two 20 ms polls
    assert a.longest_wait_s == STOP_WORST_CASE_S == pytest.approx(TERM_GRACE_S + 1.0 + 0.04)
    assert a.longest_wait_s >= 2.01  # measured on Linux: a TERM-ignoring member makes the kill take 2.01 s
    assert h.longest_wait_s == HTTP_STOP_S
    assert HTTP_STOP_S == _HTTP_LOOK_S + _HTTP_CANCEL_WAIT_S + _HTTP_SLACK_S  # derived from its parts, not typed in
    assert HTTP_STOP_S >= _HTTP_CANCEL_WAIT_S + _HTTP_LOOK_S  # a call that ignores its cancel is waited for


async def test_the_http_step_stops_on_the_token_alone_within_its_longest_wait(tmp_path):
    async def hang(request):
        await asyncio.sleep(30)
        return httpx.Response(200)
    t = make(tmp_path, {"http": {"method": "POST", "url": "https://api.example.com/x"}})
    (step,) = ActionRunner(http=httpx.AsyncClient(transport=httpx.MockTransport(hang))).steps("run_action", t, {})
    token = CancelToken()
    task = asyncio.create_task(step.fn(token))  # nobody cancels the task: the token is the only signal
    await asyncio.sleep(0.3)
    t0 = time.monotonic()
    token.cancel()
    with pytest.raises(Cancelled):
        await task
    assert time.monotonic() - t0 < step.longest_wait_s + 0.2


# ======================================================================================================================
# Round C: the HTTP step's true worst case, what may be called a timeout, redaction floor, a cancelled token before a spawn
# ======================================================================================================================
# A kill is measured against the step's declared worst case plus an allowance for a loaded machine (one run, with the
# suite sharing a busy Windows host, overshot 1.55 s by 0.25 s; measured idle it is about 1.05 s, so a declared bound
# that is too small, e.g. 0.1 s, still fails by a wide margin).
LOAD_S = 0.5


async def stubborn(request):
    """A call that ignores its cancellation: the handler swallows every CancelledError and keeps going for 4 s."""
    end = time.monotonic() + 4.0
    while time.monotonic() < end:
        try:
            await asyncio.sleep(0.05)
        except asyncio.CancelledError:
            pass
    return httpx.Response(200)


async def hang(request):
    await asyncio.sleep(30)
    return httpx.Response(200)


def http_step(tmp_path, handler, **extra):
    t = make(tmp_path, {"http": {"method": "POST", "url": "https://api.example.com/x"}, **extra})
    (step,) = ActionRunner(http=httpx.AsyncClient(transport=httpx.MockTransport(handler))).steps("run_action", t, {})
    return step


# 1. the HTTP step's declared bound is its true worst case
async def test_a_kill_on_a_call_that_ignores_cancellation_stays_under_the_declared_bound(tmp_path):
    step = http_step(tmp_path, stubborn)
    token = CancelToken()
    task = asyncio.create_task(step.fn(token))  # nobody cancels the task: the token is the only signal
    await asyncio.sleep(0.3)
    t0 = time.monotonic()
    token.cancel()
    with pytest.raises(Cancelled):
        await task
    took = time.monotonic() - t0
    assert took < step.longest_wait_s + LOAD_S, f"{took:.3f} s against the declared {step.longest_wait_s} s"
    assert took > 0.9  # it did wait out the cancel wind-down: this is the path the bound has to cover


async def test_a_kill_by_the_job_runner_on_a_call_that_ignores_cancellation_also_stays_under_the_bound(tmp_path):
    step = http_step(tmp_path, stubborn)
    runner = JobRunner(OpsLog(tmp_path / "data"), Lockdown(tmp_path / "data"))
    task = runner.start("j1", "act", {}, [step])
    await asyncio.sleep(0.3)
    t0 = time.monotonic()
    await runner.kill()
    assert task.done() and runner.results["j1"]["status"] == "cancelled"
    assert time.monotonic() - t0 < step.longest_wait_s + LOAD_S


# 2. only an elapsed action limit is a timeout
async def test_a_token_kill_mid_request_is_cancelled_never_a_timeout(tmp_path):
    step = http_step(tmp_path, hang, timeout_s=60)
    token = CancelToken()
    task = asyncio.create_task(step.fn(token))
    await asyncio.sleep(0.2)
    token.cancel()
    with pytest.raises(Cancelled):  # not ActionFailed, so never outcome "timeout"
        await task


async def test_a_task_cancel_mid_request_is_cancelled_never_a_timeout(tmp_path):
    step = http_step(tmp_path, hang, timeout_s=60)
    task = asyncio.create_task(step.fn(CancelToken()))
    await asyncio.sleep(0.2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert task.cancelled()


async def test_a_timeout_error_from_elsewhere_is_a_failure_not_the_actions_timeout(tmp_path):
    """A TimeoutError or httpx timeout that the transport raises long before the action's limit is a failed call; the
    message must not claim the limit elapsed."""
    for exc in (TimeoutError("os says so"), httpx.ReadTimeout("slow"), httpx.ConnectTimeout("slow")):
        def boom(request, exc=exc):
            raise exc
        client_ = httpx.AsyncClient(transport=httpx.MockTransport(boom))
        t = make(tmp_path, {"http": {"method": "POST", "url": "https://api.example.com/x"}, "timeout_s": 50})
        with pytest.raises(ActionFailed) as e:
            await run(ActionRunner(http=client_), t)
        assert e.value.result["outcome"] == "failed", type(exc).__name__
        assert "timed out after" not in str(e.value) and type(exc).__name__ in str(e.value)


# 4. a short value is not a credible secret: no redaction form under 6 characters
def test_no_redaction_form_is_shorter_than_six_characters():
    from clockbot.actions.run import MIN_REDACT_CHARS, _echo_forms, _header_forms
    assert MIN_REDACT_CHARS == 6
    assert _header_forms("Bearer a") == ("Bearer a",) and _header_forms("Bearer an") == ("Bearer an",)  # no short word after the scheme
    assert _header_forms("abc") == () and _header_forms("abcdef") == ("abcdef",)
    forms = _echo_forms("https://h.example.com/ab?q=1")
    assert "https://h.example.com/ab?q=1" in forms and all(len(f) >= 6 for f in forms)


async def test_a_header_value_like_bearer_an_leaves_normal_output_readable(tmp_path, monkeypatch):
    """(A header value with a token under 6 characters is now refused outright, see secret_too_short; the value here
    starts with the same short words and still must not make them vanish from the output.)"""
    hdr_env(monkeypatch, auth="Bearer an-anything")
    t = make(tmp_path, {"http": HDR})
    res = await run(ActionRunner(http=client(lambda r: httpx.Response(200, text="a banana and accept: " + str(dict(r.headers))))), t)
    assert "a banana and accept" in res["output"]  # every "a" is still there
    assert "Bearer an-anything" not in res["output"] and "<redacted>" in res["output"]  # the whole value is still hidden


async def test_a_32_character_token_is_redacted_in_all_its_forms(tmp_path, monkeypatch):
    token = "T0kEn" + "x7" * 13 + "Q"  # 32 characters
    assert len(token) == 32
    hdr_env(monkeypatch, auth="Bearer " + token)
    t = make(tmp_path, {"http": HDR})
    echoes = [lambda r: str(dict(r.headers)), lambda r: r.headers["authorization"], lambda r: "tok=" + r.headers["authorization"][7:]]
    for echo in echoes:
        res = await run(ActionRunner(http=client(lambda r: httpx.Response(200, text=echo(r)))), t)
        assert token not in res["output"] and "<redacted>" in res["output"]


# 6. a token cancelled just before the spawn: the job record is still whole
async def test_a_token_cancelled_before_the_spawn_leaves_a_well_formed_cancelled_job(tmp_path, monkeypatch):
    from clockbot.actions import run as run_module
    spawned: list = []
    monkeypatch.setattr(run_module._group, "spawn", lambda *a, **k: spawned.append(a) or pytest.fail("spawned"))
    marker = tmp_path / "ran.txt"
    t = make(tmp_path, {"argv": argv_for(tmp_path, f"open({str(marker)!r}, 'w').write('x')\n")})
    (real,) = ActionRunner().steps("run_action", t, {})
    jr = JobRunner(OpsLog(tmp_path / "data"), Lockdown(tmp_path / "data"))

    async def cancel_then_run(token):
        token.cancel()  # the kill lands between the job's own check and the step's spawn
        return await real.fn(token)
    from clockbot.opsapi.jobs import Step
    await jr.start("j1", "act", {"p": "q"}, [Step(real.name, cancel_then_run), Step("never", real.fn)])
    rec = jr.results["j1"]
    assert set(rec) >= {"job_id", "op", "params", "status", "steps", "pending", "result"}
    assert rec["status"] == "cancelled" and rec["pending"] == ["never"]  # the step that was started is no longer pending
    (killed,) = rec["steps"]  # contract z25: a started step that was killed is recorded, never "not run"
    assert killed["step"] == real.name and killed["ok"] is False and killed["killed"] is True and killed["note"]
    assert "status" not in killed  # it had not answered: not "cancelled_after_effect"
    assert rec["job_id"] == "j1" and rec["op"] == "act" and rec["params"] == {"p": "q"} and "error" not in rec
    assert not spawned and not marker.exists() and not pumps()  # nothing was started
    assert jr.current is None  # the job is finished, not left "running"
    log = "".join(p.read_text(errors="replace") for p in (tmp_path / "data").rglob("*") if p.is_file())
    assert '"status": "cancelled"' in log and "job_finished" in log


# ======================================================================================================================
# Round D: amendment (z14) `confirm: {reading, op, value, within_s}` on set_switch / run_action
#   After a call that answered 2xx (or a command that exited 0), the runner polls the reading through the reader it is
#   given until it reads true or `within_s` passes. The loader's schema does not carry the field yet, so a test builds
#   the action with `model_copy(update={"confirm": ...})`; the runner reads `action.confirm` (reading, op, value, within_s).
# ======================================================================================================================
import types as _types  # noqa: E402

HTTP_BOUND = 1.0  # allowance for a loaded machine on top of a limit


def with_confirm(t: ActionTarget, reading: str = "web.up", op: str = "==", value=1, within_s=3) -> ActionTarget:
    c = _types.SimpleNamespace(reading=reading, op=op, value=value, within_s=within_s)
    return ActionTarget(t.action_id, t.action.model_copy(update={"confirm": c}))


class FakeReader:
    """A reader the runner is given: `values` is the script (None = cannot read now); the last one repeats."""

    def __init__(self, values, delay: float = 0.0, swallow_cancel: bool = False):
        self.values, self.delay, self.swallow_cancel = list(values), delay, swallow_cancel
        self.calls: list[str] = []

    async def __call__(self, reading: str):
        self.calls.append(reading)
        end = time.monotonic() + self.delay
        while time.monotonic() < end:
            try:
                await asyncio.sleep(0.02)
            except asyncio.CancelledError:
                if not self.swallow_cancel:
                    raise
        v = self.values[min(len(self.calls), len(self.values)) - 1]
        if isinstance(v, BaseException):
            raise v
        return v


def http_confirm_target(tmp_path, **confirm):
    t = make(tmp_path, {"http": {"method": "POST", "url": "https://api.example.com/x"}, "timeout_s": confirm.pop("timeout_s", 60)})
    return with_confirm(t, **confirm)


def ok_client(calls=None):
    return client(lambda r: httpx.Response(200, text="done"), calls)


async def test_confirm_polls_until_the_reading_is_true_then_the_step_is_ok(tmp_path):
    reader = FakeReader([0, 0, 1])
    t = http_confirm_target(tmp_path, reading="web.up", op="==", value=1, within_s=5)
    res = await run(ActionRunner(http=ok_client(), reader=reader, confirm_poll_s=0.05), t)
    assert res["outcome"] == "ok" and res["status"] == 200
    assert reader.calls == ["web.up"] * 3
    assert res["confirm"] == {"reading": "web.up", "op": "==", "value": 1, "within_s": 5, "met": True, "polls": 3, "last": 1}


async def test_confirm_is_polled_after_a_command_that_exited_zero_too(tmp_path):
    reader = FakeReader([0, 1])
    t = with_confirm(make(tmp_path, {"argv": argv_for(tmp_path, "print('flipped')\n")}), within_s=5)
    res = await run(ActionRunner(reader=reader, confirm_poll_s=0.05), t)
    assert res["outcome"] == "ok" and res["confirm"]["met"] is True and len(reader.calls) == 2


@pytest.mark.parametrize("op, value, reads, expect", [
    ("==", 1, 1, True), ("==", 1, 0, False), ("!=", 1, 0, True), ("<", 5, 4, True), ("<", 5, 5, False),
    ("<=", 5, 5, True), (">", 5, 6, True), (">", 5, 5, False), (">=", 5, 5, True), (">=", 5, 4.5, False)])
async def test_every_comparison_op_is_applied_as_written(tmp_path, op, value, reads, expect):
    reader = FakeReader([reads])
    t = http_confirm_target(tmp_path, op=op, value=value, within_s=0.2)
    runner = ActionRunner(http=ok_client(), reader=reader, confirm_poll_s=0.05)
    if expect:
        assert (await run(runner, t))["confirm"]["met"] is True
    else:
        with pytest.raises(ActionFailed):
            await run(runner, t)


# KNOWN-BAD 1: a confirm that is never checked would let the job end "done" while the reading stays false
async def test_a_reading_that_never_reads_true_fails_the_step_with_the_named_reason(tmp_path):
    reader = FakeReader([0])
    t = http_confirm_target(tmp_path, reading="web.up", op="==", value=1, within_s=1)
    t0 = time.monotonic()
    with pytest.raises(ActionFailed) as e:
        await run(ActionRunner(http=ok_client(), reader=reader, confirm_poll_s=0.1), t)
    assert str(e.value) == "act: the call answered 200 but web.up never read == 1 within 1 s"
    assert 0.9 < time.monotonic() - t0 < 1.0 + HTTP_BOUND  # it did wait out the window, and no longer
    r = e.value.result
    assert r["outcome"] == "failed" and r["status"] == 200 and r["confirm"]["met"] is False and r["confirm"]["last"] == 0
    assert len(reader.calls) >= 5  # polled, not read once


async def test_a_command_that_exited_zero_but_whose_reading_never_turns_true_fails_too(tmp_path):
    t = with_confirm(make(tmp_path, {"argv": argv_for(tmp_path, "pass\n")}), reading="web.up", op=">=", value=2.5, within_s=1)
    with pytest.raises(ActionFailed) as e:
        await run(ActionRunner(reader=FakeReader([1]), confirm_poll_s=0.1), t)
    assert str(e.value) == "act: the command exited 0 but web.up never read >= 2.5 within 1 s"
    assert e.value.result["exit_code"] == 0 and e.value.result["outcome"] == "failed"


async def test_the_job_is_failed_not_done_when_the_confirm_never_holds(tmp_path):
    t = http_confirm_target(tmp_path, within_s=1)
    (step,) = ActionRunner(http=ok_client(), reader=FakeReader([0]), confirm_poll_s=0.1).steps("run_action", t, {})
    jr = JobRunner(OpsLog(tmp_path / "data"), Lockdown(tmp_path / "data"))
    await jr.start("j1", "act", {}, [step])
    rec = jr.results["j1"]
    assert rec["status"] == "failed" and "never read == 1 within 1 s" in rec["error"], rec
    assert jr.current is None


async def test_a_failed_call_is_not_confirmed_the_reader_is_never_asked(tmp_path):
    reader = FakeReader([1])
    t = http_confirm_target(tmp_path, within_s=2)
    with pytest.raises(ActionFailed) as e:
        await run(ActionRunner(http=client(lambda r: httpx.Response(500)), reader=reader), t)
    assert "answered 500" in str(e.value) and not reader.calls
    t = with_confirm(make(tmp_path, {"argv": argv_for(tmp_path, "import sys\nsys.exit(3)\n")}))
    with pytest.raises(ActionFailed):
        await run(ActionRunner(reader=reader), t)
    assert not reader.calls


# the poll counts toward the step's limit
# KNOWN-BAD 2: a confirm poll that outlives the step limit
async def test_a_confirm_window_longer_than_the_step_limit_ends_at_the_step_limit(tmp_path):
    reader = FakeReader([0])
    t = http_confirm_target(tmp_path, within_s=30, timeout_s=1)
    t0 = time.monotonic()
    with pytest.raises(ActionFailed) as e:
        await asyncio.wait_for(run(ActionRunner(http=ok_client(), reader=reader, confirm_poll_s=0.1), t), 10)
    took = time.monotonic() - t0
    assert took < 1.0 + HTTP_BOUND, f"{took:.2f} s: the poll ran past the step's own 1 s limit"
    assert e.value.result["outcome"] == "timeout" and "timed out after 1 s" in str(e.value) and "web.up" in str(e.value)
    assert e.value.result["confirm"]["met"] is False


async def test_the_command_run_time_is_spent_from_the_same_limit(tmp_path):
    """A command that takes 1.2 s of a 2 s limit leaves 0.8 s for the poll, not the 30 s the confirm asks for."""
    t = with_confirm(make(tmp_path, {"argv": argv_for(tmp_path, "import time\ntime.sleep(1.2)\n"), "timeout_s": 2}),
                     within_s=30)
    t0 = time.monotonic()
    with pytest.raises(ActionFailed) as e:
        await asyncio.wait_for(run(ActionRunner(reader=FakeReader([0]), confirm_poll_s=0.1), t), 10)
    assert time.monotonic() - t0 < 2.0 + HTTP_BOUND and e.value.result["outcome"] == "timeout"


async def test_a_reader_that_hangs_is_cut_at_the_limit_not_waited_for(tmp_path):
    t = http_confirm_target(tmp_path, within_s=30, timeout_s=1)
    reader = FakeReader([1], delay=20.0)  # never answers in time
    t0 = time.monotonic()
    with pytest.raises(ActionFailed) as e:
        await asyncio.wait_for(run(ActionRunner(http=ok_client(), reader=reader, confirm_poll_s=0.1), t), 10)
    assert time.monotonic() - t0 < 1.0 + HTTP_BOUND and e.value.result["outcome"] == "timeout"


# a reader that cannot read, or fails, is "not true yet", never an exception out of the step
@pytest.mark.parametrize("script", [[None], [RuntimeError("SECRETREADERERR down")], [float("nan")]],
                         ids=["none", "raises", "nan"])  # (a string or a bool is a broken reader: see reader_contract)
async def test_an_unreadable_reading_is_not_true_and_leaks_nothing(tmp_path, script):
    t = http_confirm_target(tmp_path, within_s=0.4)
    with pytest.raises(ActionFailed) as e:
        await run(ActionRunner(http=ok_client(), reader=FakeReader(script), confirm_poll_s=0.05), t)
    assert "never read" in str(e.value) and "SECRETREADERERR" not in repr(e.value.result) + str(e.value)
    assert e.value.result["confirm"]["last"] is None


async def test_an_unreadable_poll_between_good_ones_does_not_end_the_wait(tmp_path):
    reader = FakeReader([None, RuntimeError("blip"), 0, 1])
    res = await run(ActionRunner(http=ok_client(), reader=reader, confirm_poll_s=0.05), http_confirm_target(tmp_path, within_s=5))
    assert res["confirm"]["met"] is True and res["confirm"]["polls"] == 4


# a kill during the poll ends cancelled, and within the declared worst case
async def test_a_kill_during_the_poll_ends_cancelled_through_the_job_runner(tmp_path):
    reader = FakeReader([0])
    t = http_confirm_target(tmp_path, within_s=30)
    (step,) = ActionRunner(http=ok_client(), reader=reader, confirm_poll_s=0.1).steps("run_action", t, {})
    jr = JobRunner(OpsLog(tmp_path / "data"), Lockdown(tmp_path / "data"))
    task = jr.start("j1", "act", {}, [step])
    await wait_for(lambda: len(reader.calls) >= 3)
    t0 = time.monotonic()
    await jr.kill()
    assert task.done() and jr.results["j1"]["status"] == "cancelled"
    (recorded,) = jr.results["j1"]["steps"]  # contract z25: the answer that came before the kill is recorded with it
    assert recorded["step"] == "run_act" and recorded["ok"] is False and recorded["killed"] is True
    assert recorded["status"] == "cancelled_after_effect" and recorded["outcome"] == "cancelled_after_call"
    assert jr.results["j1"]["pending"] == []
    n = len(reader.calls)
    await asyncio.sleep(0.3)
    assert len(reader.calls) == n, "the poll went on after the kill"
    assert time.monotonic() - t0 < step.longest_wait_s + LOAD_S


async def test_a_kill_by_the_token_alone_during_a_reader_that_ignores_cancel_stays_under_longest_wait(tmp_path):
    reader = FakeReader([0], delay=3.0, swallow_cancel=True)
    t = with_confirm(make(tmp_path, {"argv": argv_for(tmp_path, "pass\n")}), within_s=30)
    (step,) = ActionRunner(reader=reader, confirm_poll_s=0.1).steps("run_action", t, {})
    token = CancelToken()
    task = asyncio.create_task(step.fn(token))  # nobody cancels the task: the token is the only signal
    await wait_for(lambda: reader.calls)
    t0 = time.monotonic()
    token.cancel()
    with pytest.raises(Cancelled):
        await task
    took = time.monotonic() - t0
    assert took < step.longest_wait_s + LOAD_S and took > 0.9, f"{took:.3f} s against {step.longest_wait_s} s"


def test_the_declared_longest_wait_covers_the_poll_phase(tmp_path):
    from clockbot.actions.run import CONFIRM_STOP_S, HTTP_STOP_S, STOP_WORST_CASE_S
    plain = make(tmp_path, {"argv": argv_for(tmp_path, "pass\n")})
    runner = ActionRunner(reader=FakeReader([1]))
    (a,) = runner.steps("run_action", with_confirm(plain), {})
    (h,) = runner.steps("run_action", http_confirm_target(tmp_path), {})
    assert a.longest_wait_s == max(STOP_WORST_CASE_S, CONFIRM_STOP_S) and h.longest_wait_s == max(HTTP_STOP_S, CONFIRM_STOP_S)
    assert CONFIRM_STOP_S >= HTTP_STOP_S  # a reader read is dropped the same way an HTTP call is
    (p,) = ActionRunner().steps("run_action", plain, {})
    assert p.longest_wait_s == STOP_WORST_CASE_S  # no confirm: unchanged


# the reader is required, and the reading may name the acted-on service
def test_an_action_with_a_confirm_and_no_reader_is_refused_before_anything_runs(tmp_path):
    marker = tmp_path / "ran.txt"
    t = with_confirm(make(tmp_path, {"argv": argv_for(tmp_path, f"open({str(marker)!r}, 'w').write('x')\n")}), reading="web.up")
    with pytest.raises(ActionRefused) as e:
        ActionRunner().steps("run_action", t, {})
    assert "act" in str(e.value) and "confirm" in str(e.value) and "reader" in str(e.value)
    assert not marker.exists()
    assert ActionRunner(reader=FakeReader([1])).steps("run_action", t, {})  # with a reader it builds


def test_a_confirm_with_an_op_the_runner_does_not_know_is_refused_naming_the_action(tmp_path):
    t = with_confirm(make(tmp_path, {"argv": argv_for(tmp_path, "pass\n")}), op="=~")
    with pytest.raises(ActionRefused) as e:
        ActionRunner(reader=FakeReader([1])).steps("run_action", t, {})
    assert "act" in str(e.value) and "confirm" in str(e.value)


async def test_a_service_token_in_the_reading_is_the_services_the_request_names(tmp_path):
    spec = {"verb": "run_action", "targets": ["web", "api"], "mode": "ask", "when": WHEN,
            "argv": argv_for(tmp_path, "pass\n", "{service}")}
    path = tmp_path / "clockbot.yaml"
    path.write_text(BASE + f"  act: {json.dumps(spec)}\n", encoding="utf-8")
    base = ActionTarget("act", load(path).actions["act"])
    t = with_confirm(base, reading="{service}.up")
    reader = FakeReader([1])
    await run(ActionRunner(reader=reader), t, {"service": "api"})
    assert reader.calls == ["api.up"]


async def test_no_confirm_means_no_reader_call_and_no_confirm_key(tmp_path):
    reader = FakeReader([1])
    res = await run(ActionRunner(http=ok_client(), reader=reader), make(tmp_path, {"http": {"method": "GET", "url": "https://h.example.com/x"}}))
    assert "confirm" not in res and not reader.calls


# ======================================================================================================================
# Round E: MED-1 (z25) Cancelled carries the step result, MED-2 (z26) query and path redaction, LOW-1 step_cancelled_itself,
#          LOW-2 reader_contract, LOW-3 secret_too_short, LOW-4 confirm fields read without AttributeError
# ======================================================================================================================
class Recorder:
    """Wraps a step's fn so a test can see the exception a job runner would see."""

    def __init__(self, step):
        self.step, self.exc = step, None

    @property
    def driver_step(self):
        """The recording step as a DriverStep that keeps the real step's `longest_wait_s`: the job runner's kill waits
        that long (plus a second) before it cancels the task, so a plain Step would be cancelled mid-stop."""
        from clockbot.drivers.base import DriverStep
        return DriverStep(self.step.name, self.fn, longest_wait_s=self.step.longest_wait_s)

    async def fn(self, token):
        try:
            return await self.step.fn(token)
        except BaseException as e:  # noqa: BLE001
            self.exc = e
            raise


def test_cancelled_still_builds_with_no_arguments_and_carries_an_optional_result():
    c = Cancelled()
    assert c.result is None and str(c) == ""
    r = {"a": 1}
    c = Cancelled("text", result=r)
    assert c.result is r and str(c) == "text"
    assert isinstance(c, Exception)


# MED-1: a kill during the confirm poll after the call answered carries the 200 result
async def test_a_token_kill_during_the_poll_after_a_200_raises_cancelled_carrying_the_answer(tmp_path):
    reader = FakeReader([0])
    t = http_confirm_target(tmp_path, within_s=30)
    (step,) = ActionRunner(http=ok_client(), reader=reader, confirm_poll_s=0.1).steps("run_action", t, {})
    token = CancelToken()
    task = asyncio.create_task(step.fn(token))
    await wait_for(lambda: len(reader.calls) >= 2)
    token.cancel()
    with pytest.raises(Cancelled) as e:
        await task
    r = e.value.result
    assert r is not None, "the 200 answer was thrown away"
    assert r["status"] == 200 and r["outcome"] == "cancelled_after_call" and r["action"] == "act" and r["trust"] == "UNTRUSTED"
    assert r["output"] == "done" and r["confirm"]["met"] is False and r["confirm"]["polls"] >= 1
    assert "act" in str(e.value) and "web.up" in str(e.value)


async def test_a_job_runner_kill_during_the_poll_also_carries_the_answer(tmp_path):
    """JobRunner.kill() cancels the task as well as the token, so the exception in flight is a CancelledError: the
    step turns it into a Cancelled that carries the result."""
    reader = FakeReader([0])
    t = http_confirm_target(tmp_path, within_s=30)
    (step,) = ActionRunner(http=ok_client(), reader=reader, confirm_poll_s=0.1).steps("run_action", t, {})
    rec = Recorder(step)
    jr = JobRunner(OpsLog(tmp_path / "data"), Lockdown(tmp_path / "data"))
    from clockbot.opsapi.jobs import Step
    jr.start("j1", "act", {}, [rec.driver_step])
    await wait_for(lambda: len(reader.calls) >= 2)
    await jr.kill()
    assert jr.results["j1"]["status"] == "cancelled"
    assert isinstance(rec.exc, Cancelled) and rec.exc.result["status"] == 200
    assert rec.exc.result["outcome"] == "cancelled_after_call"


async def test_a_command_that_exited_zero_and_is_killed_during_the_poll_carries_its_exit_code(tmp_path):
    reader = FakeReader([0])
    t = with_confirm(make(tmp_path, {"argv": argv_for(tmp_path, "print('flipped')\n")}), within_s=30)
    (step,) = ActionRunner(reader=reader, confirm_poll_s=0.1).steps("run_action", t, {})
    token = CancelToken()
    task = asyncio.create_task(step.fn(token))
    await wait_for(lambda: len(reader.calls) >= 2)
    token.cancel()
    with pytest.raises(Cancelled) as e:
        await task
    r = e.value.result
    assert r["exit_code"] == 0 and r["outcome"] == "cancelled_after_call" and r["output"].strip() == "flipped"


async def test_a_kill_before_the_call_answers_carries_no_result(tmp_path):
    step = http_step(tmp_path, hang, timeout_s=60)
    token = CancelToken()
    task = asyncio.create_task(step.fn(token))
    await asyncio.sleep(0.2)
    token.cancel()
    with pytest.raises(Cancelled) as e:
        await task
    assert e.value.result is None  # nothing answered yet: there is nothing to record


# MED-2: every query value and path segment of 6+ characters of a url_env URL
ARGS_ECHO = lambda r: json.dumps({"args": dict(r.url.params), "path": r.url.path.split("/")})  # noqa: E731


async def test_a_query_value_that_the_server_echoes_by_itself_is_redacted(tmp_path, monkeypatch):
    monkeypatch.setenv("QS_URL_ENV", "https://hooks.example.com/services/T0AAAA/B0BBBB/PATHSECRET99?token=abcdef123&x=1&key=a%20b%20c%20dd")
    t = make(tmp_path, {"http": {"method": "POST", "url_env": "QS_URL_ENV"}})
    res = await run(ActionRunner(http=client(lambda r: httpx.Response(200, text=ARGS_ECHO(r)))), t)
    out = res["output"]
    for secret in ("abcdef123", "PATHSECRET99", "T0AAAA", "B0BBBB", "a b c dd", "services"):
        assert secret not in out, f"{secret} leaked: {out}"
    assert "<redacted>" in out and '"x": "1"' in out  # a 1-character value is not a credible secret and stays
    with pytest.raises(ActionFailed) as e:  # the same on a failing call
        await run(ActionRunner(http=client(lambda r: httpx.Response(500, text=ARGS_ECHO(r)))), t)
    assert "abcdef123" not in e.value.result["output"] and "PATHSECRET99" not in e.value.result["output"]


def test_echo_forms_hold_every_query_value_and_path_segment_of_six_or_more_characters():
    from clockbot.actions.run import _echo_forms
    forms = set(_echo_forms("https://h.example.com/a/segment-one/xy/Zz9q8w7e?tok=abcdef123&a=12345&b=%7Ebcdefg&empty="))
    assert {"abcdef123", "segment-one", "Zz9q8w7e", "~bcdefg", "%7Ebcdefg"} <= forms
    assert not {"12345", "xy", "a", "tok"} & forms  # under 6 characters, or a key: not a form
    assert all(len(f) >= 6 for f in forms)


async def test_a_short_part_of_the_url_is_left_alone(tmp_path, monkeypatch):
    monkeypatch.setenv("QS2_URL_ENV", "https://hooks.example.com/ab?k=12345")
    t = make(tmp_path, {"http": {"method": "POST", "url_env": "QS2_URL_ENV"}})
    res = await run(ActionRunner(http=client(lambda r: httpx.Response(200, text="k=12345 ab"))), t)
    assert res["output"] == "k=12345 ab"  # SAFETY line: a part under 6 characters is not redacted


# LOW-1: a reader that cancels itself with no kill asked is a failed step
async def test_a_reader_that_raises_cancelled_error_by_itself_fails_the_step(tmp_path):
    t = http_confirm_target(tmp_path, within_s=5)
    with pytest.raises(ActionFailed) as e:
        await run(ActionRunner(http=ok_client(), reader=FakeReader([asyncio.CancelledError()]), confirm_poll_s=0.05), t)
    r = e.value.result
    assert r["why"] == "step_cancelled_itself" and r["outcome"] == "failed" and r["status"] == 200
    assert "step_cancelled_itself" in str(e.value) and "act" in str(e.value)


async def test_that_reader_ends_a_job_failed_not_cancelled(tmp_path):
    t = http_confirm_target(tmp_path, within_s=5)
    (step,) = ActionRunner(http=ok_client(), reader=FakeReader([asyncio.CancelledError()])).steps("run_action", t, {})
    jr = JobRunner(OpsLog(tmp_path / "data"), Lockdown(tmp_path / "data"))
    await jr.start("j1", "act", {}, [step])
    assert jr.results["j1"]["status"] == "failed" and "step_cancelled_itself" in jr.results["j1"]["error"]


# LOW-2: a reader that breaks its contract is named, the reading is not blamed
class SyncReader:
    def __call__(self, reading):
        return 1


async def not_a_number_reader(reading):
    return "1"


async def reading_object_reader(reading):
    return _types.SimpleNamespace(state="ok", value=1)


async def bool_reader(reading):
    return True


@pytest.mark.parametrize("reader", [not_a_number_reader, reading_object_reader, bool_reader],
                         ids=["string", "reading-object", "bool"])  # (a sync reader is refused earlier: round F)
async def test_a_reader_that_breaks_its_contract_fails_with_reader_contract_naming_the_reader(tmp_path, reader):
    t = http_confirm_target(tmp_path, reading="web.up", within_s=5)
    t0 = time.monotonic()
    with pytest.raises(ActionFailed) as e:
        await run(ActionRunner(http=ok_client(), reader=reader, confirm_poll_s=0.05), t)
    msg, r = str(e.value), e.value.result
    assert "reader_contract" in msg and r["why"] == "reader_contract" and r["outcome"] == "failed" and r["status"] == 200
    assert "never read" not in msg  # not blamed on the reading
    assert r["reader"] in msg and r["reader"] in ("not_a_number_reader", "reading_object_reader", "bool_reader")
    assert time.monotonic() - t0 < 2.0  # fails on the first read, does not wait out the window
    assert "web.up" not in msg or "reader" in msg


async def test_a_good_reader_and_one_that_says_none_or_raises_are_not_contract_failures(tmp_path):
    async def good(reading):
        return 1
    res = await run(ActionRunner(http=ok_client(), reader=good), http_confirm_target(tmp_path, within_s=2))
    assert res["confirm"]["met"] is True
    for script in ([None], [RuntimeError("x")], [float("nan")]):
        with pytest.raises(ActionFailed) as e:
            await run(ActionRunner(http=ok_client(), reader=FakeReader(script), confirm_poll_s=0.05),
                      http_confirm_target(tmp_path, within_s=0.3))
        assert "never read" in str(e.value) and "why" not in e.value.result


# LOW-3: a secret that is too short to redact refuses the action
async def test_check_refuses_an_action_whose_header_value_is_under_six_characters(tmp_path, monkeypatch):
    monkeypatch.setenv("HOOK_KEY_ENV", "48151")  # a 5-character PIN
    monkeypatch.setenv("HOOK_AUTH_ENV", "Bearer longenough-token")
    cs = await ActionRunner().check(make(tmp_path, {"http": HDR}))
    short = [c for c in cs if c.name == "secret_too_short:HOOK_KEY_ENV"]
    assert len(short) == 1 and short[0].state == NOT_MET
    assert "HOOK_KEY_ENV" in short[0].detail and "48151" not in repr(cs)
    assert not [c for c in cs if c.name.startswith("secret_too_short") and "AUTH" in c.name]
    monkeypatch.setenv("HOOK_KEY_ENV", "123456")  # 6 characters: the minimum, allowed
    cs = await ActionRunner().check(make(tmp_path, {"http": HDR}))
    assert not [c for c in cs if c.name.startswith("secret_too_short")] and all(c.state == MET for c in cs)


async def test_check_also_refuses_a_short_token_after_a_scheme_word(tmp_path, monkeypatch):
    hdr_env(monkeypatch, auth="Bearer k9Q2z")  # the whole value is 12 characters, the token itself 5
    cs = await ActionRunner().check(make(tmp_path, {"http": HDR}))
    assert [c.name for c in cs if c.name.startswith("secret_too_short")] == ["secret_too_short:HOOK_AUTH_ENV"]
    assert "k9Q2z" not in repr(cs)


async def test_a_short_header_value_is_a_failed_step_at_run_time_and_nothing_is_sent(tmp_path, monkeypatch):
    hdr_env(monkeypatch, key="48151")
    calls: list[httpx.Request] = []
    with pytest.raises(ActionFailed) as e:
        await run(ActionRunner(http=client(lambda r: httpx.Response(200, text=str(dict(r.headers))), calls)),
                  make(tmp_path, {"http": HDR}))
    assert "secret_too_short:HOOK_KEY_ENV" in str(e.value) and "48151" not in str(e.value) + repr(e.value.result)
    assert not calls


# LOW-4: confirm fields are read without AttributeError
@pytest.mark.parametrize("fields, named", [
    ({"reading": "web.up", "op": "==", "value": 1}, "within_s"),
    ({"reading": "web.up", "op": "==", "value": 1, "within": 3}, "within_s"),
    ({"reading": "web.up", "oper": "==", "value": 1, "within_s": 3}, "op"),
    ({"op": "==", "value": 1, "within_s": 3}, "reading"),
    ({"reading": "web.up", "op": "==", "within_s": 3}, "value"),
    ({}, "reading"),
])
def test_a_confirm_with_a_missing_or_misnamed_field_is_a_refusal_never_an_attribute_error(tmp_path, fields, named):
    t = make(tmp_path, {"argv": argv_for(tmp_path, "pass\n")})
    for shape in (_types.SimpleNamespace(**fields), dict(fields)):
        bad = ActionTarget("act", t.action.model_copy(update={"confirm": shape}))
        with pytest.raises(ActionRefused) as e:
            ActionRunner(reader=FakeReader([1])).steps("run_action", bad, {})
        assert "act" in str(e.value) and "confirm" in str(e.value) and named in str(e.value)


def test_a_confirm_reading_that_is_not_a_string_is_refused(tmp_path):
    t = with_confirm(make(tmp_path, {"argv": argv_for(tmp_path, "pass\n")}), reading=7)
    with pytest.raises(ActionRefused) as e:
        ActionRunner(reader=FakeReader([1])).steps("run_action", t, {})
    assert "reading" in str(e.value)


def test_a_confirm_given_as_a_mapping_works_like_an_object(tmp_path):
    t = make(tmp_path, {"argv": argv_for(tmp_path, "pass\n")})
    as_dict = ActionTarget("act", t.action.model_copy(update={"confirm": {"reading": "web.up", "op": "==", "value": 1, "within_s": 2}}))
    assert ActionRunner(reader=FakeReader([1])).steps("run_action", as_dict, {})


# ======================================================================================================================
# Round F: MED-E1 a kill in the wind-down after the command exited, LOW-E1 a cancel that is not a kill, LOW-E2 sync readers
# ======================================================================================================================
# Exits 0 and leaves a member that ignores TERM, but only once that member has written its first line, i.e. has already
# set itself to ignore TERM. (Exiting at once raced on Python 3.12: the runner's TERM could reach the member before it had
# set up, and the default action ended it, so the test saw no heartbeat at all.)
LEAVER_TERM_PROOF = ("import os, subprocess, sys, time\nsubprocess.Popen([sys.executable, sys.argv[1], sys.argv[2]])\n"
                     "end = time.time() + 10\n"
                     "while time.time() < end and not (os.path.exists(sys.argv[2]) and open(sys.argv[2]).read()):\n"
                     "    time.sleep(0.02)\nopen(sys.argv[2] + '.left', 'w').write('x')\nprint('flipped')\n")


def leaver_target(tmp_path: Path) -> tuple[ActionTarget, Path]:
    beat = tmp_path / "beat.txt"
    child = script(tmp_path, "heartbeat.py", HEARTBEAT)
    t = make(tmp_path, {"argv": argv_for(tmp_path, LEAVER_TERM_PROOF, child, str(beat), name="leaver2.py")})
    return t, beat


async def leader_has_exited(beat: Path) -> None:
    """The member is running and ignoring TERM, and the leader has written its `.left` mark just before exiting; a short
    wait covers the exit itself (slow on a loaded Windows host), so the runner is in its wind-down, not still waiting."""
    await wait_for(lambda: lines(beat) >= 3 and Path(str(beat) + ".left").exists())
    await asyncio.sleep(0.5)


# MED-E1
async def test_a_job_runner_kill_in_the_wind_down_after_exit_zero_carries_the_commands_result(tmp_path):
    t, beat = leaver_target(tmp_path)
    (step,) = ActionRunner().steps("run_action", t, {})
    rec = Recorder(step)
    jr = JobRunner(OpsLog(tmp_path / "data"), Lockdown(tmp_path / "data"))
    from clockbot.opsapi.jobs import Step
    task = jr.start("j1", "act", {}, [rec.driver_step])  # keeps longest_wait_s: the kill waits for the stop to end
    await leader_has_exited(beat)
    answer = await jr.kill()
    # The job runner now waits the step's declared worst case (3.04 s) plus a second before it cancels the task, and the
    # wind-down ends well inside that: the step finishes by itself, so the job is done and the record says what ran.
    assert task.done() and answer["confirmed"] is True and jr.results["j1"]["status"] == "done"
    (recorded,) = jr.results["j1"]["steps"]
    assert recorded["ok"] is True and recorded["exit_code"] == 0 and recorded["outcome"] == "ok"
    assert recorded["output"].strip() == "flipped" and recorded["action"] == "act" and recorded["trust"] == "UNTRUSTED"
    assert rec.exc is None
    await assert_flat(beat)  # the member was still stopped


async def test_a_job_runner_that_cancels_the_task_mid_wind_down_still_gets_the_commands_result(tmp_path):
    """A step that does not declare its worst case gets the job runner's default wait (a second); the task is then
    cancelled while the runner is still stopping the member, and the answer must not be lost."""
    t, beat = leaver_target(tmp_path)
    (step,) = ActionRunner().steps("run_action", t, {})
    rec = Recorder(step)
    jr = JobRunner(OpsLog(tmp_path / "data"), Lockdown(tmp_path / "data"))
    from clockbot.opsapi.jobs import Step
    task = jr.start("j1", "act", {}, [Step(step.name, rec.fn)])  # a plain Step: no longest_wait_s
    await leader_has_exited(beat)
    await jr.kill()
    await asyncio.wait([task], timeout=8)  # the stop finishes by itself after the cancel (the stop is shielded)
    assert task.done() and jr.results["j1"]["status"] == "cancelled"
    assert isinstance(rec.exc, Cancelled), type(rec.exc).__name__  # not a bare CancelledError that drops the answer
    r = rec.exc.result
    assert r is not None and r["exit_code"] == 0 and r["outcome"] == "cancelled_after_call"
    assert r["output"].strip() == "flipped" and r["action"] == "act" and r["trust"] == "UNTRUSTED"
    (recorded,) = jr.results["j1"]["steps"]
    assert recorded["status"] == "cancelled_after_effect" and recorded["exit_code"] == 0
    await assert_flat(beat)  # the member was still stopped


async def test_a_token_kill_by_itself_in_the_wind_down_also_carries_the_result(tmp_path):
    t, beat = leaver_target(tmp_path)
    (step,) = ActionRunner().steps("run_action", t, {})
    token = CancelToken()
    task = asyncio.create_task(step.fn(token))
    await leader_has_exited(beat)
    token.cancel()
    try:
        res = await task  # the wind-down does not look at the token: it may finish and report the command as ok
        assert res["outcome"] == "ok" and res["exit_code"] == 0
    except Cancelled as e:
        assert e.result["exit_code"] == 0 and e.result["outcome"] == "cancelled_after_call"
    await assert_flat(beat)


async def test_a_kill_while_the_command_still_runs_has_nothing_to_record(tmp_path):
    t, beat = tree_target(tmp_path)  # the leader is still running: no answer yet
    (step,) = ActionRunner().steps("run_action", t, {})
    rec = Recorder(step)
    token = CancelToken()
    task = asyncio.create_task(rec.fn(token))
    await wait_for(lambda: lines(beat) >= 3)
    token.cancel()
    with pytest.raises(Cancelled) as e:
        await task
    assert e.value.result is None
    await assert_flat(beat)


# LOW-E1: a cancel that is not a kill stays a cancel (asyncio's timeouts and shutdown keep working)
async def test_an_outer_timeout_during_the_confirm_poll_is_a_timeout_error_not_a_kill(tmp_path):
    t = http_confirm_target(tmp_path, within_s=30)
    (step,) = ActionRunner(http=ok_client(), reader=FakeReader([0]), confirm_poll_s=0.1).steps("run_action", t, {})
    token = CancelToken()  # never set
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.6):
            await step.fn(token)
    assert not token.cancelled


async def test_a_bare_task_cancel_during_the_confirm_poll_stays_a_cancelled_task_with_the_result_attached(tmp_path):
    reader = FakeReader([0])
    t = http_confirm_target(tmp_path, within_s=30)
    (step,) = ActionRunner(http=ok_client(), reader=reader, confirm_poll_s=0.1).steps("run_action", t, {})
    rec = Recorder(step)
    task = asyncio.create_task(rec.fn(CancelToken()))  # the token is never set: no kill was asked
    await wait_for(lambda: len(reader.calls) >= 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert task.cancelled()
    assert not isinstance(rec.exc, Cancelled) and isinstance(rec.exc, asyncio.CancelledError)
    assert rec.exc.result["status"] == 200 and rec.exc.result["outcome"] == "interrupted_after_call"  # so the record can say why


async def test_an_outer_cancel_in_the_wind_down_after_exit_zero_is_not_called_a_kill_either(tmp_path):
    t, beat = leaver_target(tmp_path)
    (step,) = ActionRunner().steps("run_action", t, {})
    rec = Recorder(step)
    task = asyncio.create_task(rec.fn(CancelToken()))
    await leader_has_exited(beat)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not isinstance(rec.exc, Cancelled) and rec.exc.result["exit_code"] == 0
    assert rec.exc.result["outcome"] == "interrupted_after_call"
    await assert_flat(beat)


# LOW-E2: a sync reader is refused before it is called
@pytest.mark.parametrize("make_reader", [lambda calls: (lambda reading: calls.append(reading) or 1),
                                         lambda calls: _SyncCallable(calls)], ids=["sync-lambda", "sync-callable"])
async def test_a_sync_reader_is_refused_before_it_is_called_and_before_anything_runs(tmp_path, make_reader):
    calls: list = []
    marker = tmp_path / "ran.txt"
    t = with_confirm(make(tmp_path, {"argv": argv_for(tmp_path, f"open({str(marker)!r}, 'w').write('x')\n")}), within_s=2)
    with pytest.raises(ActionRefused) as e:
        ActionRunner(reader=make_reader(calls)).steps("run_action", t, {})
    msg = str(e.value)
    assert "reader_contract" in msg and "act" in msg and "async" in msg
    assert not calls, "the sync reader's body ran"  # its body never runs, not even once
    assert not marker.exists()


class _SyncCallable:
    def __init__(self, calls):
        self.calls = calls

    def __call__(self, reading):
        self.calls.append(reading)
        return 1


def test_async_readers_of_every_shape_pass_the_check(tmp_path):
    import functools

    async def plain(reading):
        return 1

    class Obj:
        async def __call__(self, reading):
            return 1

        async def method(self, reading):
            return 1

    t = with_confirm(make(tmp_path, {"argv": argv_for(tmp_path, "pass\n")}))
    for reader in (plain, Obj(), Obj().method, functools.partial(plain), FakeReader([1])):
        assert ActionRunner(reader=reader).steps("run_action", t, {}), reader


# ======================================================================================================================
# Round G: MED-F1 the result goes to Cancelled by keyword, LOW-F1 an answer that lands with a kill is kept
# ======================================================================================================================
def test_cancelled_keeps_its_result_in_both_forms_and_never_puts_it_in_the_text():
    """p1's Cancelled is `__init__(self, text="", result=None)`: the result, by keyword or by position, is `.result` and
    never part of `args`, so it can never reach a note through `str(exc)`."""
    r = {"status": 200, "output": "SERVERTEXT"}
    for c in (Cancelled("text", result=r), Cancelled("text", r)):
        assert c.result is r and c.args == ("text",) and str(c) == "text" and "SERVERTEXT" not in repr(c.args)
    assert Cancelled().result is None and Cancelled().args == ("",)


@pytest.mark.parametrize("kind", ["http", "argv"])
async def test_a_kill_after_the_answer_keeps_the_result_in_result_and_the_servers_text_out_of_the_message(tmp_path, kind):
    reader = FakeReader([0])
    if kind == "http":
        t = http_confirm_target(tmp_path, within_s=30)
        runner = ActionRunner(http=client(lambda r: httpx.Response(200, text="SERVERTEXT-UNTRUSTED")), reader=reader,
                              confirm_poll_s=0.1)
    else:
        t = with_confirm(make(tmp_path, {"argv": argv_for(tmp_path, "print('SERVERTEXT-UNTRUSTED')\n")}), within_s=30)
        runner = ActionRunner(reader=reader, confirm_poll_s=0.1)
    (step,) = runner.steps("run_action", t, {})
    token = CancelToken()
    task = asyncio.create_task(step.fn(token))
    await wait_for(lambda: len(reader.calls) >= 2)
    token.cancel()
    with pytest.raises(Cancelled) as e:
        await task
    assert e.value.result is not None and "SERVERTEXT-UNTRUSTED" in e.value.result["output"]
    assert len(e.value.args) == 1 and isinstance(e.value.args[0], str)  # the text only: nothing else rode along in args
    assert "SERVERTEXT" not in str(e.value) and "SERVERTEXT" not in repr(e.value.args)


# LOW-F1: an answer that lands in the same look as the kill is read, not thrown away
async def test_an_http_answer_that_lands_with_the_kill_is_kept(tmp_path):
    token = CancelToken()

    def answer_and_die(request):
        token.cancel()  # the kill is set as the answer arrives
        return httpx.Response(200, text="DONE-ANSWER")
    t = make(tmp_path, {"http": {"method": "POST", "url": "https://api.example.com/x"}})
    (step,) = ActionRunner(http=client(answer_and_die)).steps("run_action", t, {})
    res = await step.fn(token)  # with no confirm the step is finished: the answer goes in the record
    assert res["status"] == 200 and res["output"] == "DONE-ANSWER" and res["outcome"] == "ok"


async def test_an_http_answer_that_lands_with_the_kill_reaches_the_confirm_which_ends_cancelled_with_it(tmp_path):
    token = CancelToken()

    def answer_and_die(request):
        token.cancel()
        return httpx.Response(200, text="DONE-ANSWER")
    t = http_confirm_target(tmp_path, within_s=30)
    (step,) = ActionRunner(http=client(answer_and_die), reader=FakeReader([0])).steps("run_action", t, {})
    with pytest.raises(Cancelled) as e:
        await step.fn(token)
    r = e.value.result
    assert r["status"] == 200 and r["output"] == "DONE-ANSWER" and r["outcome"] == "cancelled_after_call"


async def test_a_reader_answer_that_lands_with_the_kill_is_kept(tmp_path):
    token = CancelToken()

    async def answer_and_die(reading):
        token.cancel()
        return 1  # the reading holds, and the answer arrives with the kill
    t = http_confirm_target(tmp_path, within_s=30)
    (step,) = ActionRunner(http=ok_client(), reader=answer_and_die).steps("run_action", t, {})
    res = await step.fn(token)
    assert res["confirm"]["met"] is True and res["confirm"]["last"] == 1 and res["status"] == 200


async def test_a_kill_with_no_answer_yet_is_still_a_plain_cancel(tmp_path):
    step = http_step(tmp_path, hang, timeout_s=60)
    token = CancelToken()
    task = asyncio.create_task(step.fn(token))
    await asyncio.sleep(0.2)
    token.cancel()
    with pytest.raises(Cancelled) as e:
        await task
    assert e.value.result is None
