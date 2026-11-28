"""Loader round 11: Windows drops trailing dots and spaces, and reads an alternate data stream as the same file, so
`x.cmd.`, `x.cmd ` and `x.cmd::$DATA` are batch files exactly as `x.cmd` is (the z4 case)."""
from __future__ import annotations

import pytest

from clockbot.profile import load
from tests.profile.test_loader_unit import plus, refused, run_line, write

BATCH_FORMS = ["/opt/x/x.cmd.", "/opt/x/x.cmd ", "/opt/x/X.CmD..", "/opt/x/x.bat . ", "/opt/x/x.cmd::$DATA", "/opt/x/x.cmd:stream",
               "/opt/x/x.bat.:s", "/opt/x/X.BAT", "/opt/x/x.cmd. . ", "/opt/x/x.bat::$DATA.", "/opt/x/x.cmd.:s.", "/opt/x/x.cmd:a:b"]


@pytest.mark.parametrize("program", BATCH_FORMS)
def test_a_batch_file_is_refused_however_windows_would_spell_it(tmp_path, program):
    reasons = [r for r in refused(tmp_path, plus(run_line([program, "a"], name="x"))) if r.path == "actions.x.argv"]
    assert reasons and "batch file" in reasons[0].message and "shell script" in reasons[0].message  # the z4 reason


@pytest.mark.parametrize("argv", [["/usr/bin/env", "x.cmd."], ["/usr/bin/sudo", "-u", "root", "x.bat . "], ["/usr/bin/timeout", "5", "x.cmd::$DATA"],
                                  ["/usr/bin/env", "FOO=1", "X.CmD.."]])
def test_the_program_after_a_runner_gets_the_same_treatment(tmp_path, argv):
    reasons = [r for r in refused(tmp_path, plus(run_line(argv, name="x"))) if r.path == "actions.x.argv"]
    assert reasons and "batch file" in reasons[0].message


@pytest.mark.parametrize("program", ["/opt/x/x.cmdline", "/opt/x/x.cmd.exe", "/opt/x/x.cmdx", "/opt/x/x.bat.txt", "/opt/x/x.batch",
                                     "/opt/a:b/tool", "/opt/x/cmdtool", "/opt/x/tool.sh."])
def test_a_program_that_is_not_a_batch_file_still_loads(tmp_path, program):
    assert load(write(tmp_path, plus(run_line([program, "a"], name="x")))).actions["x"].argv[0] == program


@pytest.mark.parametrize("argv", [["/usr/bin/cp", "/srv/a.cmd.", "/srv/b"], ["/opt/app/tool", "--script", "x.cmd::$DATA"], ["/usr/bin/gzip", "x.bat . "]])
def test_a_batch_name_as_an_argument_is_still_only_text(tmp_path, argv):
    assert load(write(tmp_path, plus(run_line(argv, name="x")))).actions["x"].argv == tuple(argv)


@pytest.mark.parametrize("program", ["/usr/bin/cmd.", "/usr/bin/cmd ", "/usr/bin/CMD.exe.", "/usr/bin/cmd.exe::$DATA", "/usr/bin/sh.", "/usr/bin/pwsh "])
def test_a_shell_name_with_trailing_dots_spaces_or_a_stream_is_that_shell(tmp_path, program):
    reasons = refused(tmp_path, plus(run_line([program, "/c", "dir"] if "sh" not in program else [program, "-c", "x"], name="x")))
    assert any(r.path == "actions.x.argv" for r in reasons), [str(r) for r in reasons]
