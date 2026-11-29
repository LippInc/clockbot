"""What leaves a driver's `logs()`: masked by the repo's one secret rule (clockbot.secretshape), capped, never left whole."""
from __future__ import annotations

import pytest

from clockbot import secretshape
from clockbot.drivers import logshape

GH = "ghp_" + "Ab3dE6gH9jK2mN5pQ8sT1vW4yZ7bC0eF3hJ6"
SK = "sk-" + "proj9Zx8Cv7Bn6Mq5Wd4Er3Ty2Ui1Op0"
SLACK = "xoxb-" + "1234567890-abcdefghijkl"
AWS = "AKIA" + "IOSFODNN7EXAMPLE"
B64 = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY0123"
HEX = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"
JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"


@pytest.mark.parametrize("secret", [GH, SK, SLACK, AWS, B64, HEX, JWT, "https://hooks.slack.com/services/T000/B000/XXXXXXXX"])
@pytest.mark.parametrize("shape", ["{}", "token={}", "Authorization: Bearer {}", '{{"k":"{}"}}', "x '{}' y", "url?key={}&b=1", "({})"])
def test_a_secret_shaped_value_never_comes_out_whole(secret, shape):
    line = "2026-11-28T10:00:00Z " + shape.format(secret)
    out = logshape.shape_lines([line])[0]
    assert secret not in out and "[secret masked]" in out
    assert out.startswith("2026-11-28T10:00:00Z ")


def test_a_line_with_no_secret_is_untouched():
    lines = ["2026-11-28T10:00:00.123456789Z GET /api/items/42 200 12ms",
             "java.lang.NullPointerException at com.example.service.UserServiceImpl.getUserById(UserServiceImpl.java:42)",
             "ERROR payment failed order=ord_12345 user=anna", ""]
    assert logshape.shape_lines(lines) == lines


def test_a_private_key_body_is_masked_whole_even_when_no_line_looks_secret():
    lines = ["before", "-----" + "BEGIN RSA PRIVATE KEY" + "-----", "short", "MIIEowIBAAKCAQEA", "-----" + "END RSA PRIVATE KEY" + "-----", "after"]
    out = logshape.shape_lines(lines)
    assert out[0] == "before" and out[-1] == "after"
    assert out[2:4] == ["[secret masked]"] * 2 and "short" not in " ".join(out)
    assert "BEGIN" not in " ".join(out)


def test_a_line_is_capped_and_the_cut_never_leaves_half_a_word_when_a_boundary_is_near():
    out = logshape.shape_lines(["w" * 10 + " " + "word " * 1000])[0]
    assert len(out) <= logshape.LINE_CHARS and out.endswith("word")
    solid = logshape.shape_lines(["q" * 5000])[0]
    assert len(solid) == logshape.LINE_CHARS


def test_a_secret_across_the_cap_is_masked_before_it_is_cut():
    line = "a " * 995 + GH
    out = logshape.shape_lines([line])[0]
    assert GH not in out and GH[:10] not in out and len(out) <= logshape.LINE_CHARS


@pytest.mark.parametrize("asked,want", [(0, 1), (-1, 1), (1, 1), (499, 499), (500, 500), (501, 500), (None, 500), ("5", 500), (True, 500), (2.5, 500)])
def test_clamp_tail(asked, want):
    assert logshape.clamp_tail(asked) == want


def test_the_caps_are_the_documented_ones():
    assert (logshape.TAIL_MAX, logshape.LINE_CHARS, logshape.WINDOW_MAX_LINES, logshape.WINDOW_MAX_BYTES) == (500, 2000, 10_000, 1048576)


def test_mask_secrets_is_the_secret_rule_and_nothing_else():
    for word in ("hello", "42", "ord_12345", GH, B64):
        assert (secretshape.mask_secrets(word) == secretshape.MASK) == (secretshape.secret_rule(word) is not None)


# ---- fix run 1, MED-1: key mode only after a real header, only while the lines look like a PEM body ----------------------
from clockbot.readings.logs import log_count_value  # noqa: E402

STAMP = "2026-11-29T10:00:00.123456789Z "
HEADER = "-----" + "BEGIN OPENSSH PRIVATE KEY" + "-----"
FOOTER = "-----" + "END OPENSSH PRIVATE KEY" + "-----"
BODY = "b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAABAAAAMwAAAAtzc2gtZW"


def test_a_request_path_with_begin_in_it_does_not_hide_the_error_lines_after_it():
    lines = ["t GET /-----BEGIN", "t ERROR a", "t ERROR b", "t ERROR c"]
    out = logshape.shape_lines(lines)
    assert out[1:] == lines[1:]                      # (the first line's own `-----BEGIN` word is masked, as any word of that shape is)
    assert log_count_value("x", "ERROR", out, 0).value == 3


def test_the_reviewers_four_line_case_keeps_every_error_line():
    lines = [STAMP + "ERROR tls: key file must start with " + "-----" + "BEGIN PRIVATE KEY" + "-----",
             STAMP + "ERROR db connection refused", STAMP + "ERROR db connection refused", STAMP + "ERROR upstream 502"]
    out = logshape.shape_lines(lines)
    assert log_count_value("x", "ERROR", out, 0).value == log_count_value("x", "ERROR", lines, 0).value == 4
    assert log_count_value("x", "ERROR", out[1:], 0).value == 3       # the three lines after the trigger line are all there


def test_a_real_multi_line_pem_is_still_masked_whole_and_keeps_the_stamp():
    lines = [STAMP + HEADER, STAMP + BODY, STAMP + BODY[:40], STAMP + FOOTER, STAMP + "ERROR after"]
    out = logshape.shape_lines(lines)
    assert out[:4] == [STAMP + "[secret masked]"] * 4
    assert out[4] == STAMP + "ERROR after"
    assert BODY not in " ".join(out) and "OPENSSH" not in " ".join(out)


def test_a_pem_without_stamps_is_masked_whole_too():
    out = logshape.shape_lines(["before", HEADER, BODY, FOOTER, "after"])
    assert out == ["before", "[secret masked]", "[secret masked]", "[secret masked]", "after"]


def test_key_mode_ends_at_the_first_line_that_is_not_a_pem_body():
    out = logshape.shape_lines([STAMP + HEADER, STAMP + BODY, STAMP + "ERROR one", STAMP + "ERROR two"])
    assert out[0] == out[1] == STAMP + "[secret masked]"
    assert out[2:] == [STAMP + "ERROR one", STAMP + "ERROR two"]          # the footer never came: no hiding of what follows


def test_a_header_with_other_words_on_the_line_is_not_a_header():
    for line in (STAMP + "ERROR " + HEADER, STAMP + HEADER + " expired", STAMP + "/" + HEADER):
        out = logshape.shape_lines([line, STAMP + "ERROR x", STAMP + "ERROR y"])
        assert out[1:] == [STAMP + "ERROR x", STAMP + "ERROR y"], line


def test_a_line_longer_than_a_pem_body_line_ends_key_mode():
    out = logshape.shape_lines([STAMP + HEADER, STAMP + "A" * 77, STAMP + "ERROR z"])
    assert out[2] == STAMP + "ERROR z"


# ---- fix run 1, LOW-1: terminal escapes, controls, bidi and zero-width characters go before masking ---------------------------
import pytest  # noqa: E402,F811

ESC = "\x1b"


@pytest.mark.parametrize("line", [
    "t " + ESC + "[33msk-abcd1234efgh" + ESC + "[0m",
    "t " + ESC + "[1;31mghp_abcd1234" + ESC + "[0m",
    "t " + ESC + "[33;1m" + "ghp_" + "Ab3dE6gH9jK2mN5pQ8sT1vW4yZ7bC0eF3hJ6" + ESC + "[m",
    "t " + ESC + "]0;title" + "\x07" + "sk-abcd1234efgh",
    "t " + ESC + "]8;;http://x" + ESC + "\\" + "sk-abcd1234efgh" + ESC + "]8;;" + ESC + "\\",
    "t \x9b33msk-abcd1234efgh",
    "t sk-abcd\u200b1234efgh",
    "t s\u202ek-abcd1234efgh",
    "t \u2066sk-abcd1234efgh\u2069",
    "t sk\x00-abcd1234efgh",
])
def test_a_secret_wrapped_in_escapes_or_hidden_characters_is_still_masked(line):
    out = logshape.shape_lines([line])[0]
    assert "[secret masked]" in out and "abcd1234efgh" not in out and "abcd" not in out.replace("[secret masked]", "")


@pytest.mark.parametrize("bad", [ESC, "\x07", "\x00", "\x08", "\x7f", "\x85", "\u202e", "\u2066", "\u200b", "\ufeff", "\u2028"])
def test_no_control_bidi_or_zero_width_character_leaves(bad):
    out = logshape.shape_lines(["a" + bad + "b " + ESC + "[31mred" + ESC + "[0m"])[0]
    assert bad not in out and ESC not in out and out == "ab red"


def test_a_tab_stays_and_so_do_stamps_words_and_text_in_other_scripts():
    lines = ["2026-11-29T10:00:00.5Z info\tserver.go:64\tstarted at 0.0.0.0:8428", "t \u00fcber caf\u00e9 \u65e5\u672c\u8a9e \U0001F600"]
    assert logshape.shape_lines(lines) == lines


def test_a_colour_coded_log_reads_plain():
    assert logshape.shape_lines(["t " + ESC + "[32mINFO" + ESC + "[0m started"]) == ["t INFO started"]


def test_the_character_set_is_the_one_in_pages_clean():
    from clockbot.pages import clean
    assert logshape.CONTROLS is clean.CONTROLS is clean._CONTROLS


def test_the_pem_header_is_found_after_escapes_are_stripped():
    out = logshape.shape_lines(["t " + ESC + "[0m" + HEADER, "t " + BODY, "t " + FOOTER, "t ERROR x"])
    assert out == ["t [secret masked]"] * 3 + ["t ERROR x"]
