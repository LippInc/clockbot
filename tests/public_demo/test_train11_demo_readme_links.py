"""Train 11 (a train 10 leftover): deploy/public-demo/README.md cites the root README's cost caps by its heading, not by
a line number that drifts (it said `README.md#L59` while the caps sat on line 61). Every `../../README.md#<anchor>` link
that is not a line link must name a heading of the root README, and the cost-caps one must hold the caps sentence."""
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DEMO = REPO / "deploy" / "public-demo" / "README.md"
ROOT = REPO / "README.md"


def slug(heading: str) -> str:
    """GitHub's anchor for a heading: lower case, punctuation dropped, spaces to hyphens."""
    return re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")


def sections() -> dict:
    out, cur = {}, None
    for line in ROOT.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^#{1,6} (.+)$", line)
        if m:
            cur = slug(m.group(1))
            out[cur] = []
        elif cur:
            out[cur].append(line)
    return out


def anchors(text: str) -> list:
    return re.findall(r"\]\(\.\./\.\./README\.md#([^)]+)\)", text)


def test_the_cost_caps_link_names_the_heading_that_holds_the_caps():
    text = DEMO.read_text(encoding="utf-8")
    assert "README.md#L59" not in text
    secs = sections()
    caps = [a for a in anchors(text) if not re.fullmatch(r"L\d+(-L\d+)?", a)]
    assert caps, "no heading link to the root README"
    for a in caps:
        assert a in secs, f"#{a} is not a heading of README.md"
    body = "\n".join(secs["keys-and-what-a-run-costs"])
    assert "keys-and-what-a-run-costs" in caps
    assert "$0.25 per incident and $2 per day" in body and "CLOCKBOT_DAY_USD" in body


def test_known_bad_a_line_link_or_a_missing_heading_is_caught():
    assert anchors("x [a](../../README.md#L59) y") == ["L59"]
    assert "no-such-heading" not in sections()
