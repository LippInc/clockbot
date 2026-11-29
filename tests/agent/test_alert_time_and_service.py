"""P5-7's two incident.py edits, taken by lane A2 (plan Risk 6): `_ts` reads unix seconds as well as RFC 3339 text,
and `_service_of` reads the alert's top-level `service` before `labels.service` (part 7 has no runbook fallback)."""
from __future__ import annotations

import pytest

from clockbot.agent import incident as incmod

T = 1764345600.0  # 2025-11-28T16:00:00Z


def test_ts_reads_unix_seconds():
    assert incmod._ts(T) == T
    assert incmod._ts(int(T)) == T


def test_ts_reads_text_and_seconds_the_same():
    assert incmod._ts("2025-11-28T16:00:00Z") == incmod._ts("2025-11-28T16:00:00+00:00") == incmod._ts(int(T)) == T


@pytest.mark.parametrize("bad", [None, "", 0, 0.0, -5, float("nan"), float("inf"), float("-inf"), True, False,
                                 "not a date", [], {}, b"2025-11-28T16:00:00Z", "99999-01-01T00:00:00Z"])
def test_ts_reads_nothing_else(bad):
    assert incmod._ts(bad) is None


def test_the_top_level_service_is_read_before_the_label():
    a = {"alertname": "ServiceDown", "service": "web", "labels": {"alertname": "ServiceDown", "service": "other"}}
    assert incmod.Manager._service_of(a) == "web"


def test_the_label_is_read_when_there_is_no_top_level_service():
    assert incmod.Manager._service_of({"alertname": "X", "labels": {"service": "db"}}) == "db"


def test_an_alert_with_no_service_names_none():
    assert incmod.Manager._service_of({"alertname": "X", "labels": {}}) is None
