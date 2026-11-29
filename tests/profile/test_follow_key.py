"""`follow` on a probe reading (contract z33): it loads on a probe, it is refused on every other source, and it keeps its
words (a quoted "true" is no yes). The reading's own id and the key are named."""
from __future__ import annotations

import pytest

from clockbot.profile import load
from tests.profile.test_loader_unit import named, refused, write

HEAD = ("version: 1\napp: {name: a}\nprometheus: {url: 'http://prom.example:9090'}\n"
        "services:\n  web: {platform: {kind: docker, project: n, service: web}, logs: docker}\nreadings:\n")


def file(line: str) -> str:
    return HEAD + "  " + line + "\n"


def test_follow_loads_on_a_probe_reading_and_defaults_to_false(tmp_path):
    r = load(write(tmp_path, file("front_door: {probe: 'https://shop.example/', follow: true, samples: 2, fail_min: 2}"))).readings["front_door"]
    assert r.follow is True and r.samples == 2
    r = load(write(tmp_path, file("front_door: {probe: 'https://shop.example/'}"))).readings["front_door"]
    assert r.follow is False


@pytest.mark.parametrize("source", [
    "promql: 'up'", "log_count: 'error'", "log_text: 'error'", "http_body: 'https://shop.example/h'",
])
@pytest.mark.parametrize("value", ["true", "false"])
def test_follow_on_any_other_source_is_refused_naming_the_key_and_the_reading(tmp_path, source, value):
    kind = source.split(":")[0]
    rid = "web.r"
    reasons = refused(tmp_path, file(f"{rid}: {{{source}, follow: {value}}}"))
    named(reasons, f"readings.{rid}", rid + ":", "`follow`", "probe reading only", kind)


@pytest.mark.parametrize("bad", ["'true'", "1", "yes_please"])
def test_follow_must_be_a_bare_true_or_false(tmp_path, bad):
    reasons = refused(tmp_path, file(f"front_door: {{probe: 'https://shop.example/', follow: {bad}}}"))
    named(reasons, "readings.front_door.follow", "front_door:", "`follow`", "true or false")


def test_a_probe_reading_with_follow_reads_back_through_its_dump(tmp_path):
    r = load(write(tmp_path, file("front_door: {probe: 'https://shop.example/', follow: true}"))).readings["front_door"]
    assert r.model_dump()["follow"] is True
    other = load(write(tmp_path, file("web.e: {log_count: 'x'}"))).readings["web.e"]
    assert "follow" not in other.model_dump()  # a dump of a non-probe reading leaves the probe-only keys out
