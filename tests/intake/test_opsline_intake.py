"""An intake claim's incident reads its own jobs in the ops-history line as `this incident`."""
from __future__ import annotations

from clockbot.intake import service as svcmod

from .test_service import drop, incidents, world


async def test_an_intake_claims_bundle_marks_its_own_incidents_job_this_incident(tmp_path, monkeypatch):
    clock, ops, m, s = world(tmp_path, red=True)
    ops.set(**{"payments.up": 0, "shop-blue.up": 0})
    seen = []
    real = svcmod.collect

    async def spy(ops_, claim, view, now, into=None, incident_id=None):
        # a job of the incident being opened, as the ops API would have logged it
        [iid] = list(m.incidents)
        ops.oplog_entries.append({"ts": now - 30, "kind": "job_started", "job_id": "j1", "op": "restart_x",
                                  "params": {}, "incident_id": iid, "verb": "restart"})
        b = await real(ops_, claim, view, now, into=into, incident_id=incident_id)
        seen.append((iid, b.get("oplog").text))
        return b
    monkeypatch.setattr(svcmod, "collect", spy)
    await drop(s, "c.txt", b"The shop is down right now.")
    assert incidents(s) and seen
    iid, text = seen[0]
    assert "this incident" in text, text
    assert f"for incident {iid}" not in text
