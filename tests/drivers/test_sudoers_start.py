"""G11 for systemd: a `start` grant line exists only for a unit a start action targets, and it is no more than a start.

A file with no start action renders exactly what 26221cc rendered (also pinned, for the graded C file, in
`tests/opsapi/test_start_g12.py`).
"""
from __future__ import annotations

import re

import pytest

from clockbot.drivers import sudoers
from clockbot.drivers.base import DriverError
from clockbot.drivers.sudoers import check_grant_line, render_sudoers
from clockbot.profile import load

from .test_sudoers_unit import BASE, grant_lines

START_LINE = re.compile(r"^[a-z_][a-z0-9_-]{0,31} ALL=\(root\) NOPASSWD: /usr/bin/systemctl start [A-Za-z0-9@._-]+\.service$")


def profile_with(tmp_path, actions: str):
    f = tmp_path / "clockbot.yaml"
    f.write_text(BASE % actions, encoding="utf-8", newline="\n")
    return load(f)


RESTART = "  restart_web: {verb: restart, targets: [web], mode: watch}\n"


def test_a_file_with_no_start_action_is_rendered_as_before(tmp_path):
    text = render_sudoers(profile_with(tmp_path, RESTART), "cbops")
    assert "start" not in text.replace("restart", "")
    assert grant_lines(text) == ["cbops ALL=(root) NOPASSWD: /usr/bin/systemctl restart cb-sample-web.service"]
    assert text.splitlines()[1] == "# One line per declared systemd unit that a restart action targets; nothing else is granted."
    assert len(text.splitlines()) == 3


def test_a_start_target_adds_exactly_one_line_for_that_unit(tmp_path):
    base = render_sudoers(profile_with(tmp_path, RESTART), "cbops").splitlines()
    now = render_sudoers(profile_with(tmp_path, RESTART + "  start_api: {verb: start, targets: [api], mode: auto}\n"),
                         "cbops").splitlines()
    added = [ln for ln in now if ln not in base]
    assert [ln for ln in added if not ln.startswith("#")] == ["cbops ALL=(root) NOPASSWD: /usr/bin/systemctl start api@one.service"]
    assert [ln for ln in base if ln not in now and not ln.startswith("#")] == []


def test_a_start_only_file_grants_only_starts_and_says_so(tmp_path):
    text = render_sudoers(profile_with(tmp_path, "  s: {verb: start, targets: [web, api], mode: auto}\n"), "cbops")
    lines = grant_lines(text)
    assert lines == ["cbops ALL=(root) NOPASSWD: /usr/bin/systemctl start cb-sample-web.service",
                     "cbops ALL=(root) NOPASSWD: /usr/bin/systemctl start api@one.service"]
    assert all(START_LINE.match(ln) for ln in lines)
    assert "nothing is granted" not in text and not any(" restart " in ln or " stop " in ln for ln in lines)


def test_a_unit_with_both_actions_gets_a_restart_line_and_a_start_line(tmp_path):
    text = render_sudoers(profile_with(tmp_path, RESTART + "  s: {verb: start, targets: [web], mode: auto}\n"), "cbops")
    assert grant_lines(text) == ["cbops ALL=(root) NOPASSWD: /usr/bin/systemctl restart cb-sample-web.service",
                                 "cbops ALL=(root) NOPASSWD: /usr/bin/systemctl start cb-sample-web.service"]


def test_a_docker_start_target_adds_no_sudoers_line(tmp_path):
    p = profile_with(tmp_path, "  s: {verb: start, targets: [box], mode: auto}\n")
    text = render_sudoers(p, "cbops")
    assert grant_lines(text) == [] and "nothing is granted" in text


def test_a_start_target_of_two_actions_is_one_line(tmp_path):
    p = profile_with(tmp_path, "  a: {verb: start, targets: [web], mode: auto}\n  b: {verb: start, targets: [web], mode: watch}\n")
    assert grant_lines(render_sudoers(p, "cbops")) == ["cbops ALL=(root) NOPASSWD: /usr/bin/systemctl start cb-sample-web.service"]


@pytest.mark.parametrize("line", [
    "cbops ALL=(root) NOPASSWD: /usr/bin/systemctl start *", "cbops ALL=(root) NOPASSWD: /usr/bin/systemctl start a.service, /bin/sh",
    "cbops ALL=(root) NOPASSWD: /usr/bin/systemctl stop a.service", "cbops ALL=(root) NOPASSWD: /usr/bin/systemctl restart a.service",
    "cbops ALL=(ALL) NOPASSWD: /usr/bin/systemctl start a.service", "cbops ALL=(root) NOPASSWD: systemctl start a.service",
    "cbops ALL=(root) NOPASSWD: /usr/bin/../bin/systemctl start a.service", "cbops ALL=(root) NOPASSWD: /usr/bin/systemctl start -a.service"])
def test_known_bad_the_start_grant_check_refuses_anything_but_one_literal_start(line):
    with pytest.raises(DriverError):
        check_grant_line(line, "start")


def test_the_start_check_accepts_a_start_line_and_the_default_check_still_refuses_it():
    good = "cbops ALL=(root) NOPASSWD: /usr/bin/systemctl start a.service"
    check_grant_line(good, "start")
    with pytest.raises(DriverError):
        check_grant_line(good)                      # without the verb, only a restart line passes, as before
    check_grant_line("cbops ALL=(root) NOPASSWD: /usr/bin/systemctl restart a.service")


HEADER_ONE = "# One line per declared systemd unit that a restart action targets; nothing else is granted."
HEADER_BOTH = ("# One line per declared systemd unit that a restart action targets, and one `start` line per unit a start "
               "action targets; nothing else is granted.")


def test_known_bad_l3_the_header_names_the_start_lines_when_there_are_some(tmp_path):
    text = render_sudoers(profile_with(tmp_path, RESTART + "  s: {verb: start, targets: [web], mode: auto}\n"), "cbops")
    assert text.splitlines()[1] == HEADER_BOTH and HEADER_ONE not in text
    only = render_sudoers(profile_with(tmp_path, "  s: {verb: start, targets: [web], mode: auto}\n"), "cbops")
    assert only.splitlines()[1] == HEADER_BOTH


def test_l3_the_header_is_byte_identical_when_there_are_no_start_lines(tmp_path):
    for actions in (RESTART, "  s: {verb: start, targets: [box], mode: auto}\n"):       # a Docker start adds no sudoers line
        text = render_sudoers(profile_with(tmp_path, actions), "cbops")
        assert text.splitlines()[1] == HEADER_ONE and "`start`" not in text
