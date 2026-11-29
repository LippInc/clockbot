"""Train 4 (P5-7 re-review R-1): after a reload removes an alert source from the file, that source's recently resolved
alerts stay in the book for ALERT_RECENT_S (a reload only withdraws the open ones), and they must not release a fix any
more: the file is the only authority on which sources count. Webhook and built-in sources alike.

Known-bad: the gate without the skip (`registry._gate_alerts` reading every alert in the book) fails the two `removed`
tests; the two controls (the source still in the file) pass either way."""
from __future__ import annotations

from tests.opsapi.test_watch_wiring import AM, doc, kill_web, rig  # noqa: F401  (rig is a fixture)

BUILTIN = "    - {id: builtin, kind: builtin, rules: on}\n"


async def _resolved_webhook_alert(r) -> None:
    await r.healthy()
    assert (await r.am_alert(name="Down", service="web")).status_code == 200
    assert (await r.am_alert(name="Down", service="web", status="resolved")).status_code == 200
    assert not r.book().firing(r.clock.t)
    assert [a.key for a in r.book().recently_resolved(900, r.clock.t)] == ["am:fp-am"]


async def _resolved_builtin_alert(r) -> None:
    await kill_web(r)
    r.down.clear()
    assert await r.until(lambda: not r.book().firing(r.clock.t)), "ServiceDown never resolved"
    assert [a.source for a in r.book().recently_resolved(900, r.clock.t)] == ["builtin"]


async def test_a_resolved_webhook_alert_still_releases_while_its_source_is_in_the_file(rig):  # noqa: F811
    r = rig()
    await _resolved_webhook_alert(r)
    assert await r.gate() == "met", "control: the resolved alert alone releases restart_web"
    assert (await r.reload(doc(builtin_extra=", resolve_after_s: 600"))).status_code == 200
    assert await r.gate() == "met", "control: a reload that keeps the source keeps the release"


async def test_a_resolved_webhook_alert_releases_nothing_after_a_reload_removes_its_source(rig):  # noqa: F811
    r = rig()
    await _resolved_webhook_alert(r)
    assert await r.gate() == "met"
    text = doc().replace(f"    - {AM}\n", "")
    assert "alertmanager" not in text
    assert (await r.reload(text)).status_code == 200
    assert [a.key for a in r.book().recently_resolved(900, r.clock.t)] == ["am:fp-am"], "it is still in the book"
    assert await r.gate() == "not_met"


async def test_a_resolved_builtin_alert_still_releases_while_its_source_is_in_the_file(rig):  # noqa: F811
    r = rig()
    await _resolved_builtin_alert(r)
    assert await r.gate() == "met", "control: the resolved built-in alert alone releases restart_web"
    assert (await r.reload(doc(builtin_extra=", resolve_after_s: 600"))).status_code == 200
    assert await r.gate() == "met"


async def test_a_resolved_builtin_alert_releases_nothing_after_a_reload_removes_its_source(rig):  # noqa: F811
    r = rig()
    await _resolved_builtin_alert(r)
    assert await r.gate() == "met"
    text = doc().replace(BUILTIN, "")
    assert "kind: builtin" not in text
    assert (await r.reload(text)).status_code == 200
    assert [a.source for a in r.book().recently_resolved(900, r.clock.t)] == ["builtin"], "it is still in the book"
    assert await r.gate() == "not_met"
