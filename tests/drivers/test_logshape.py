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
    lines = ["before", "-----" + "BEGIN RSA PRIVATE KEY" + "-----", "short", "also short line", "-----" + "END RSA PRIVATE KEY" + "-----", "after"]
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
