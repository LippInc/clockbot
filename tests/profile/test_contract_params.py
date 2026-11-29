"""Contract tests for action params and the request gate (`clockbot.profile.check_request`).

Written from `anyapp-contract.md` section 8 ("Action params", "Readings") and amendment
12:50 (a) and (d), blind to the loader's code. The fixtures are `tests/profile/good/12..17`
(whose GOOD entries live in `test_contract.py`, so the round 1 loader tests cover them too).

`sns` is deferred by the contract, so it has no good case; `good/17` carries every other
alert kind with all defaulted fields left out, and the test at the bottom states the answers
those defaults must resolve to.
"""
from __future__ import annotations

from pathlib import Path

from clockbot.profile import (
    BUILTIN_READINGS,
    SERVICE_READINGS,
    check_request,
    load,
)

GOOD_DIR = Path(__file__).resolve().parent / "good"
TWO_TARGETS = GOOD_DIR / "12_two_targets_service_param.yaml"
REGEX_PARAM = GOOD_DIR / "13_regex_param.yaml"
ONE_OF = GOOD_DIR / "14_params_one_of.yaml"


def plain(x):
    return getattr(x, "value", x)


def param_enum(param):
    """A param spec's enum, however the loader models it; None when the shape is unknown."""
    for attr in ("enum", "values", "allowed"):
        v = getattr(param, attr, None)
        if v is not None:
            return [plain(x) for x in v]
    if isinstance(param, dict):
        for key in ("enum", "values", "allowed"):
            if key in param:
                return [plain(x) for x in param[key]]
    return None


def names_param(reasons, name):
    return any(name in str(r) for r in reasons)


def assert_refused(action, params, name):
    reasons = check_request(action, params)
    assert reasons, f"the request was allowed (check_request gave no reasons): {params}"
    assert names_param(reasons, name), f"no reason names {name!r}: {reasons}"
    return reasons


def test_all_params_holds_the_implicit_service_with_the_targets_in_order():
    ap = load(TWO_TARGETS).actions["recycle"].all_params()
    assert "service" in ap and "region" in ap, ap
    enum = param_enum(ap["service"])
    if enum is not None:
        assert list(enum) == ["web", "api"], enum
    else:
        r = repr(ap["service"])
        assert "web" in r and "api" in r and "db" not in r, r
        assert r.index("web") < r.index("api"), r


def test_a_single_target_action_has_no_service_param():
    ap = load(REGEX_PARAM).actions["tag_run"].all_params()
    assert "service" not in ap, ap
    assert "tag" in ap, ap


def test_an_allowed_request_gives_no_reasons():
    p = load(TWO_TARGETS)
    recycle = p.actions["recycle"]
    assert check_request(recycle, {"service": "web", "region": "eu"}) == []
    assert check_request(recycle, {"service": "api", "region": "us"}) == []
    assert check_request(load(REGEX_PARAM).actions["tag_run"], {"tag": "alpha-1"}) == []
    set_flag = load(ONE_OF).actions["set_flag"]
    for params in (
        {"flag": "cache", "state": "on"},
        {"flag": "cache", "state": "off"},
        {"flag": "theme", "state": "dark"},
        {"flag": "theme", "state": "light"},
    ):
        assert check_request(set_flag, dict(params)) == [], params


def test_an_unknown_param_is_refused_naming_it():
    a = load(TWO_TARGETS).actions["recycle"]
    assert_refused(a, {"service": "web", "region": "eu", "pod": "x"}, "pod")


def test_a_missing_declared_param_is_refused_naming_it():
    a = load(TWO_TARGETS).actions["recycle"]
    assert_refused(a, {"service": "web"}, "region")


def test_a_non_string_param_is_refused_naming_it():
    a = load(TWO_TARGETS).actions["recycle"]
    assert_refused(a, {"service": "web", "region": 3}, "region")


def test_a_value_off_the_enum_is_refused_naming_it():
    a = load(TWO_TARGETS).actions["recycle"]
    assert_refused(a, {"service": "web", "region": "mars"}, "region")


def test_nothing_in_a_request_adds_a_target():
    # The implicit service param is an enum of the targets: another service is off it.
    a = load(TWO_TARGETS).actions["recycle"]
    assert_refused(a, {"service": "db", "region": "eu"}, "service")


def test_service_given_to_a_single_target_action_is_refused():
    a = load(REGEX_PARAM).actions["tag_run"]
    assert_refused(a, {"tag": "alpha", "service": "web"}, "service")
    a = load(ONE_OF).actions["set_flag"]
    assert_refused(a, {"flag": "cache", "state": "on", "service": "web"}, "service")


def test_a_regex_miss_is_refused_naming_the_param():
    a = load(REGEX_PARAM).actions["tag_run"]
    assert_refused(a, {"tag": "1bad"}, "tag")


def test_over_max_len_is_refused_naming_the_param():
    # "a"*30 matches the regex, so the length is the only possible failure.
    a = load(REGEX_PARAM).actions["tag_run"]
    assert_refused(a, {"tag": "a" * 30}, "tag")


def test_a_pair_outside_params_one_of_is_refused():
    a = load(ONE_OF).actions["set_flag"]
    for params in ({"flag": "cache", "state": "dark"}, {"flag": "theme", "state": "on"}):
        reasons = check_request(a, params)
        assert reasons, f"a combination that is not listed was allowed: {params}"
        assert any("flag" in str(r) or "state" in str(r) for r in reasons), reasons


def test_nothing_in_a_request_adds_a_value():
    a = load(ONE_OF).actions["set_flag"]
    reasons = check_request(a, {"flag": "cache", "state": "on", "extra": "x"})
    assert reasons, "an extra value beyond the listed pair was allowed"
    assert any(any(n in str(r) for n in ("extra", "flag", "state")) for r in reasons), reasons


def test_service_readings_are_in_builtin_readings_with_the_disk_reading():
    names = {str(plain(x)) for x in SERVICE_READINGS}
    assert names == {
        "up",
        "latency_s",
        "running",
        "starts_10m",
        "oom",
        "memory_ratio",
        "last_change_at",
        "clockbot_restarts_1h",     # L1, contract section 3 (SERVICE_READINGS = 8)
        "rollout_at",               # loader round 13 (the lead's call after the contract's 8)
        "tls_days",                 # lane tls-days (train 7): days until an https health URL's certificate expires
    }, names
    text = repr(BUILTIN_READINGS)
    for n in names:
        assert n in text, n
    assert "disk" in text and "used_ratio" in text, text


def test_alert_source_defaults_resolve_to_the_stated_answers():
    p = load(GOOD_DIR / "17_alert_kinds_defaults.yaml")
    text = repr(p.alerts)
    # Every defaulted field was left out of the file, so these can only come from the defaults:
    # resolve_after_s 900 (every kind), max_skew_s 300 (generic, grafana), 900 (checkly),
    # grafana signature_header X-Grafana-Alerting-Signature, service_label "service",
    # ignored_values [].
    assert "900" in text, text
    assert "300" in text, text
    assert "X-Grafana-Alerting-Signature" in text, text
    for sid in ("am", "grafana", "gen", "uk", "sentry", "checkly", "builtin"):
        assert sid in text, sid
