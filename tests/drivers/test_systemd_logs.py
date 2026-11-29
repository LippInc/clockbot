"""SystemdDriver.logs: `journalctl -u <declared unit> -n <n> --no-pager -o json` as one argv through the driver's runner."""
from __future__ import annotations

import json

import pytest

from clockbot.drivers import logshape
from clockbot.drivers.base import DriverError
from clockbot.drivers.systemd import SystemdDriver

from .fakes import JOURNAL_DENIED_REPLY, FakeClock, FakeRun, Svc, has

UNIT = "cb-sample-web.service"
SVC = Svc(kind="systemd", unit=UNIT)
JOURNALCTL = "/usr/bin/journalctl"
FIELDS = "--output-fields=MESSAGE,__REALTIME_TIMESTAMP"
TOKEN = "ghp_" + "Ab3dE6gH9jK2mN5pQ8sT1vW4yZ7bC0eF3hJ6"


def entry(us: int, message, **more) -> str:
    return json.dumps({"__REALTIME_TIMESTAMP": str(us), "_SYSTEMD_UNIT": UNIT, "MESSAGE": message, **more})


def is_journal(argv) -> bool:
    return argv[0].endswith("journalctl")


def driver(*entries, rc=0, err=""):
    run = FakeRun((is_journal, (rc, "\n".join(entries) + ("\n" if entries else ""), err)))
    return SystemdDriver(run=run, clock=FakeClock()), run


async def test_the_command_is_one_argv_with_the_declared_unit_and_the_documented_flags():
    d, run = driver(entry(1_700_000_000_000_000, "started"))
    assert await d.logs(SVC, 20) == ["2023-11-14T22:13:20.000000Z started"]
    assert run.calls[0][0] == [JOURNALCTL, "-u", UNIT, "-n", "20", "--no-pager", "-o", "json", "--all", FIELDS]
    assert isinstance(run.calls[0][0], list) and all(isinstance(a, str) for a in run.calls[0][0])
    assert "--since" not in " ".join(run.calls[0][0])


async def test_no_shell_ever_sees_the_unit():
    d, run = driver(entry(1_700_000_000_000_000, "x"))
    await d.logs(SVC, 5)
    argv = run.calls[0][0]
    assert argv[0] == JOURNALCTL and "sh" not in argv and "-c" not in argv and ";" not in "".join(argv)


async def test_the_unit_is_only_the_setup_files_and_a_bad_one_is_refused_before_any_command():
    for bad in ("-evil.service", "a b.service", "x.service; id", "$(id).service", "../x.service", "ok"):
        d, run = driver()
        with pytest.raises(DriverError):
            await d.logs(Svc(kind="systemd", unit=bad), 5)
        assert run.calls == []
    d, run = driver()
    with pytest.raises(DriverError):
        await d.logs(Svc(kind="docker", project="p", service="s"), 5)   # a service of another platform has no unit
    assert run.calls == []


async def test_logs_takes_no_argument_that_could_name_a_unit():
    import inspect
    assert list(inspect.signature(SystemdDriver.logs).parameters) == ["self", "service", "tail"]


@pytest.mark.parametrize("asked,sent", [(0, "1"), (-3, "1"), (7, "7"), (500, "500"), (501, "500"), (10**9, "500"), (None, "500"), ("9", "500")])
async def test_the_tail_is_capped_at_500(asked, sent):
    d, run = driver(*[entry(1_700_000_000_000_000 + i, f"l{i}") for i in range(900)])   # a runner that ignores -n
    lines = await d.logs(SVC, asked)
    assert run.calls[0][0][run.calls[0][0].index("-n") + 1] == sent
    assert len(lines) == int(sent) and lines[-1].endswith("l899")


async def test_a_window_adds_since_as_an_at_second_and_reports_a_cut():
    d, run = driver(*[entry(1_700_000_000_000_000 + i, f"l{i}") for i in range(12)])
    lines, cut = await d.logs_window(SVC, tail=11, max_lines=10, since=1_699_999_990.7)
    assert run.calls[0][0] == [JOURNALCTL, "-u", UNIT, "-n", "11", "--no-pager", "-o", "json", "--all", FIELDS, "--since=@1699999990"]
    assert cut is True and len(lines) == 10 and lines[-1].endswith("l11")
    d, _ = driver(entry(1_700_000_000_000_000, "only"))
    assert (await d.logs_window(SVC, tail=11, max_lines=10, since=1.0))[1] is False


async def test_a_message_stored_as_a_byte_array_is_decoded_with_replacement():
    raw = list("café ok".encode()) + [0xFF] + list(b" end")
    d, _ = driver(entry(1_700_000_000_000_000, raw))
    assert await d.logs(SVC, 5) == ["2023-11-14T22:13:20.000000Z café ok� end"]


async def test_entries_that_are_not_usable_are_skipped_but_all_bad_is_an_error():
    d, _ = driver("not json", entry(1_700_000_000_000_000, "good"), json.dumps({"MESSAGE": "no stamp"}),
                  entry(1_700_000_000_000_001, [1, 2, 999]), entry(1_700_000_000_000_002, None), entry(1_700_000_000_000_003, 5))
    assert await d.logs(SVC, 5) == ["2023-11-14T22:13:20.000000Z good"]
    d, _ = driver("garbage", "more garbage")
    with pytest.raises(DriverError, match="none of its 2 lines"):
        await d.logs(SVC, 5)


async def test_a_multi_line_message_is_one_line_each_with_the_time():
    d, _ = driver(entry(1_700_000_000_000_000, "Traceback:\n  File x\nValueError"))
    assert await d.logs(SVC, 5) == ["2023-11-14T22:13:20.000000Z Traceback:", "2023-11-14T22:13:20.000000Z   File x",
                                    "2023-11-14T22:13:20.000000Z ValueError"]


async def test_a_loaded_unit_with_no_entries_is_an_empty_list_when_the_journal_was_readable():
    run = FakeRun((is_journal, (0, "", "")), (has("show", UNIT, "--property=LoadState"), (0, "LoadState=loaded\n", "")))
    assert await SystemdDriver(run=run, clock=FakeClock()).logs(SVC, 5) == []
    assert len(run.ran("show")) == 1


async def test_a_message_that_says_insufficient_permissions_is_just_a_message():
    d, _ = driver(entry(1_700_000_000_000_000, "write failed: insufficient permissions"))
    assert await d.logs(SVC, 5) == ["2023-11-14T22:13:20.000000Z write failed: insufficient permissions"]


async def test_journal_access_denied_is_the_journal_unreadable_path_never_an_empty_list():
    run = FakeRun((is_journal, JOURNAL_DENIED_REPLY))
    d = SystemdDriver(run=run, clock=FakeClock())
    with pytest.raises(DriverError, match="journal_unreadable"):
        await d.logs(SVC, 5)
    assert d.why_left_out(UNIT) == {"logs": "journal_unreadable"}
    run.add(is_journal, (0, entry(1_700_000_000_000_000, "now readable") + "\n", ""))
    assert await d.logs(SVC, 5) == ["2023-11-14T22:13:20.000000Z now readable"]
    assert d.why_left_out(UNIT) == {}


async def test_the_hint_with_exit_zero_is_also_denied():
    d, _ = driver(rc=0, err="Hint: You are currently not seeing messages from other users and the system.")
    with pytest.raises(DriverError, match="journal_unreadable"):
        await d.logs(SVC, 5)


@pytest.mark.parametrize("rc,err", [(124, "timed out after 10 s"), (127, "could not start /usr/bin/journalctl"), (1, "boom")])
async def test_a_failed_command_is_an_error_not_an_empty_list(rc, err):
    d, _ = driver(rc=rc, err=err)
    with pytest.raises(DriverError, match=f"rc {rc}"):
        await d.logs(SVC, 5)


async def test_a_token_shaped_value_in_a_journal_line_never_comes_out_whole():
    d, _ = driver(entry(1_700_000_000_000_000, f"connect password=hunter2 token={TOKEN} ok"))
    (line,) = await d.logs(SVC, 5)
    assert TOKEN not in line and "[secret masked]" in line and line.endswith(" ok")


async def test_a_huge_message_is_capped_at_2000_characters():
    d, _ = driver(entry(1_700_000_000_000_000, "word " * 50_000))
    (line,) = await d.logs(SVC, 5)
    assert 1900 < len(line) <= logshape.LINE_CHARS


async def test_a_unit_named_anywhere_but_the_setup_file_is_never_used():
    d, run = driver(entry(1_700_000_000_000_000, "x"))
    forged = type("S", (), {"platform": SVC.platform, "unit": "evil.service", "unit_override": "evil.service",
                            "request_unit": "evil.service", "name": "evil.service"})()
    await d.logs(forged, 5)
    assert run.calls[0][0][run.calls[0][0].index("-u") + 1] == UNIT
    assert not any("evil" in a for a in run.calls[0][0])


# ---- fix run 1, MED-2: a message over 4096 bytes is null without --all; null is a cut, never a silent drop ---------------------
async def test_the_command_asks_for_all_fields_of_long_messages_and_only_the_two_it_reads():
    d, run = driver(entry(1_700_000_000_000_000, "x"))
    await d.logs(SVC, 5)
    argv = run.calls[0][0]
    assert "--all" in argv and FIELDS in argv


@pytest.mark.parametrize("message", [None, 5, [1, 2, 999], {"a": 1}])
async def test_a_message_that_is_null_or_not_text_is_a_cut_not_a_dropped_line(message):
    d, _ = driver(entry(1_700_000_000_000_000, "first"), entry(1_700_000_000_000_001, message), entry(1_700_000_000_000_002, "last"))
    lines, cut = await d.logs_window(SVC, tail=11, max_lines=10)
    assert cut is True and [x.split(" ", 1)[1] for x in lines] == ["first", "last"]


async def test_an_entry_with_no_message_at_all_is_a_cut_too():
    d, _ = driver(entry(1_700_000_000_000_000, "first"), json.dumps({"__REALTIME_TIMESTAMP": "1700000000000001"}))
    assert (await d.logs_window(SVC, tail=11, max_lines=10))[1] is True


async def test_an_entry_that_is_not_json_is_a_cut_too():
    d, _ = driver(entry(1_700_000_000_000_000, "first"), "garbage")
    assert (await d.logs_window(SVC, tail=11, max_lines=10))[1] is True


async def test_a_clean_journal_is_not_a_cut():
    d, _ = driver(entry(1_700_000_000_000_000, "a"), entry(1_700_000_000_000_001, "b"))
    assert (await d.logs_window(SVC, tail=11, max_lines=10))[1] is False


async def test_the_tail_turns_a_null_message_into_log_incomplete():
    import time
    from clockbot.readings.logs import DriverLogTail, LogIncomplete
    d, _ = driver(entry(int(time.time() * 1e6), None))
    with pytest.raises(LogIncomplete):
        await DriverLogTail({"job": (d, SVC)}).lines("job", time.time() - 60)


async def test_logs_never_answers_an_empty_list_for_a_journal_whose_entries_had_no_text():
    d, _ = driver(entry(1_700_000_000_000_000, None))
    with pytest.raises(DriverError, match="no entry of it had a text message"):
        await d.logs(SVC, 5)


# ---- fix run 1, LOW-2: an empty answer for a unit that does not exist is an error; a bare template has no logs -----------------
@pytest.mark.parametrize("load", ["not-found", "masked", "error", "bad-setting"])
async def test_an_empty_answer_for_a_unit_that_is_not_loaded_is_an_error_not_zero_lines(load):
    run = FakeRun((is_journal, (0, "", "")), (has("show", UNIT, "--property=LoadState"), (0, f"LoadState={load}\n", "")))
    with pytest.raises(DriverError, match=f"LoadState is '{load}'"):
        await SystemdDriver(run=run, clock=FakeClock()).logs(SVC, 5)


async def test_an_empty_answer_whose_load_check_fails_is_an_error_too():
    run = FakeRun((is_journal, (0, "", "")), (has("show"), (1, "", "Failed to connect to bus")))
    with pytest.raises(DriverError, match="failed"):
        await SystemdDriver(run=run, clock=FakeClock()).logs(SVC, 5)


async def test_the_load_check_is_one_show_and_only_when_the_answer_was_empty():
    d, run = driver(entry(1_700_000_000_000_000, "x"))
    await d.logs(SVC, 5)
    assert run.ran("show") == []
    run = FakeRun((is_journal, (0, "", "")), (has("show"), (0, "LoadState=loaded\n", "")))
    await SystemdDriver(run=run, clock=FakeClock()).logs(SVC, 5)
    assert run.calls[1][0] == ["/usr/bin/systemctl", "show", UNIT, "--property=LoadState"] and len(run.calls) == 2


@pytest.mark.parametrize("unit", ["dlrev-tpl@.service", "@.service", "a@.service"])
async def test_a_bare_template_unit_is_refused_for_logs_before_any_command(unit):
    d, run = driver()
    with pytest.raises(DriverError, match="template"):
        await d.logs(Svc(kind="systemd", unit=unit), 5)
    assert run.calls == []


async def test_an_instance_of_a_template_is_read():
    d, run = driver(entry(1_700_000_000_000_000, "x"))
    assert await d.logs(Svc(kind="systemd", unit="dlrev-tpl@one.service"), 5)
    assert run.calls[0][0][2] == "dlrev-tpl@one.service"
