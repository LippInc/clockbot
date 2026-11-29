"""The webhook page's docs tell a receiver how to check what it gets: a constant-time compare, a timestamp window, and
dropping a repeat. The window they name is the reference receiver's default, and the code they point at exists.

Known-bad (the docs before this change): they gave the formula and nothing else."""
from __future__ import annotations

import re
from pathlib import Path

from clockbot.alerts.adapters import generic
from clockbot.setup import init_docker

ROOT = Path(__file__).resolve().parents[2]
DOCKER_README = (ROOT / "deploy" / "docker" / "README.md").read_text(encoding="utf-8")


def pages_section() -> str:
    return DOCKER_README.split("### Pages", 1)[1] if "### Pages" in DOCKER_README else DOCKER_README.split("## Pages", 1)[1]


def test_the_docker_readme_gives_a_receiver_the_three_rules_and_points_at_the_reference_code():
    text = re.sub(r"\s+", " ", pages_section())
    assert "constant-time" in text and "hmac.compare_digest" in text
    assert f"more than {generic.DEFAULT_MAX_SKEW_S} seconds from now" in text
    assert "already seen" in text and "resends the same timestamp and signature" in text
    for path in ("clockbot/alerts/adapters/generic.py", "clockbot/alerts/replay.py"):
        assert path in text and (ROOT / path).is_file()


def test_the_reference_receiver_really_does_the_three_things():
    src = (ROOT / "clockbot" / "alerts" / "adapters" / "generic.py").read_text(encoding="utf-8")
    assert "hmac.compare_digest" in src and "max_skew_s" in src
    assert "def seen" in (ROOT / "clockbot" / "alerts" / "replay.py").read_text(encoding="utf-8")


def test_the_init_comment_for_a_webhook_page_says_it_too():
    text = " ".join(init_docker.page_block())
    text = re.sub(r"\s+", " ", text.replace("#", " "))
    assert "constant time" in text and f"{generic.DEFAULT_MAX_SKEW_S} s" in text and "drops a signature it has seen" in text
