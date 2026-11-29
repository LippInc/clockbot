"""Fix run 2, LOW-1: an alias (A1) on an action with more than one target, or with declared params, is refused
when the file loads (a ProfileError naming the action and why), never a KeyError at request time."""
from __future__ import annotations

import pytest

from clockbot.profile import ProfileError
from tests.opsapi.test_p2_core_fix2 import BG
from tests.opsapi.test_p2_core_kit import make, profile_text  # noqa: F401  (make is a fixture)


# ---- LOW-1 ------------------------------------------------------------------------------------------------
def _alias_file(make, action: str):
    """An alias (A1) is accepted only in a file under sandbox/: the folder name is the fence."""
    return make(profile_text(action, services=BG), folder="sandbox")


WATCH_WHEN = 'when: [{reading: web.up, op: "==", value: 1}], mode: watch}\n'


@pytest.mark.parametrize("action,why", [
    ('  sw_on: {verb: set_switch, targets: [web, bg], http: {method: POST, url: "http://web:8000/on", body: {on: true}}, '
     'alias: {op: set_flag, params: {name: sw, value: "on"}}, ' + WATCH_WHEN, "more than one target"),
    ('  sw_lvl: {verb: set_switch, targets: [web], http: {method: POST, url: "http://web:8000/lvl", body: {lvl: "{lvl}"}}, '
     'params: {lvl: {enum: [low, high]}}, alias: {op: set_flag, params: {name: lvl, value: "low"}}, ' + WATCH_WHEN,
     "declares params"),
])
def test_low1_an_alias_on_a_multi_target_or_params_action_is_refused_when_the_file_loads(make, action, why):
    with pytest.raises(ProfileError) as e:
        _alias_file(make, action)
    text = str(e.value)
    assert action.split(":")[0].strip() in text and why in text, text


def test_low1_a_single_target_alias_without_params_still_loads(make):
    rig = _alias_file(make, '  sw_one: {verb: set_switch, targets: [web], http: {method: POST, url: "http://web:8000/on", '
                            'body: {on: true}}, alias: {op: set_flag, params: {name: sw, value: "on"}}, ' + WATCH_WHEN)
    assert rig.app.state.registry.alias("set_flag") is not None


async def test_low1_a_reload_to_such_a_file_is_a_422_and_keeps_the_table(make):
    good = ('  sw_one: {verb: set_switch, targets: [web], http: {method: POST, url: "http://web:8000/on", '
            'body: {on: true}}, alias: {op: set_flag, params: {name: sw, value: "on"}}, ' + WATCH_WHEN)
    rig = _alias_file(make, good)
    before = rig.app.state.registry
    rig.path.write_text(profile_text(good.replace("targets: [web]", "targets: [web, bg]"), services=BG),
                        encoding="utf-8", newline="\n")
    r = await rig.client.post("/v1/reload", headers={"X-Approval-Token": "approve-test-token"})
    assert r.status_code == 422 and r.json()["reason"] == "profile_invalid", r.text
    assert "more than one target" in r.text
    assert rig.app.state.registry is before
