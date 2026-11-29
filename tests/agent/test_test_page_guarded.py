"""The real agent wraps manager.ops in intake's GuardedOps (clockbot/agent/server.py installs intake at every start).
The setup test alert's page must still go out through that wrapper, marked `test`, and a real incident's page must go
out unmarked, as before.

Known-bads (red before the fix): GuardedOps.page took 5 arguments, so the test incident's 6-argument call raised a
TypeError, ended as an internal-error hand-over and sent 0 pages.
"""
from __future__ import annotations

from clockbot.agent.audit import read_events
from clockbot.intake.service import install as install_intake

from .test_setup_test_alert import done, manager, marked, real


async def test_the_test_page_goes_out_marked_through_the_guarded_ops(tmp_path):
    _, ops, m = manager(tmp_path)
    install_intake(m, None)                      # what clockbot/agent/server.py does at every start
    [iid] = m.on_alerts([marked()])
    await done(m)
    errors = [e for e in read_events(m.incidents[iid].audit.path) if e["type"] == "error"]
    assert not errors, errors
    assert len(ops.pages) == 1 and ops.pages[0]["source"] == "test", ops.pages


async def test_a_real_page_goes_out_unmarked_through_the_guarded_ops(tmp_path):
    _, ops, m = manager(tmp_path, healthy=False)
    install_intake(m, None)
    [iid] = m.on_alerts([real()])
    await done(m)
    assert ops.pages and all(p["source"] is None for p in ops.pages), ops.pages
    assert len(ops.pages) == 1, ops.pages
