"""Approval requests: held ops that only a human can release.

The agent can ask; only a caller with the approval token can decide. The word "approved"
anywhere in evidence does nothing: an approval exists only as a record here, decided through
the authenticated route. No answer by the deadline is a denial.
"""
from __future__ import annotations

import json
import os
import secrets
import time
from pathlib import Path

from . import config


class Approvals:
    def __init__(self, data_dir: Path, clock=time.time):
        self.path = Path(data_dir) / "approvals.json"
        self.clock = clock
        try:
            self.items: dict[str, dict] = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.items = {}

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.items), encoding="utf-8")
        os.replace(tmp, self.path)

    def _expire(self, a: dict) -> dict:
        if a["status"] == "pending" and self.clock() >= a["expires_at"]:
            a.update(status="denied", decided_by="timeout", decided_at=self.clock())
            self._save()
        return a

    def create(self, incident_id: str, op: str, params: dict, question: str, pick: str, readings: list) -> dict:
        aid = f"ap-{secrets.token_hex(4)}"
        now = self.clock()
        a = {"id": aid, "incident_id": incident_id, "op": op, "params": params, "question": question[:500],
             "pick": pick[:500], "readings": readings[:4], "status": "pending", "created_at": now,
             "expires_at": now + config.APPROVAL_HOLD_S, "used": False}
        self.items[aid] = a
        self._save()
        return a

    def get(self, aid: str) -> dict | None:
        a = self.items.get(aid)
        return self._expire(a) if a else None

    def pending(self) -> list[dict]:
        return [a for a in (self._expire(x) for x in list(self.items.values())) if a["status"] == "pending"]

    def decide(self, aid: str, decision: str, by: str) -> dict | None:
        a = self.get(aid)
        if not a or a["status"] != "pending" or decision not in ("approve", "deny"):
            return None
        a.update(status="approved" if decision == "approve" else "denied", decided_by=by, decided_at=self.clock())
        self._save()
        return a

    def withdraw(self, aid: str, incident_id: str) -> dict | None:
        """The asking side takes its own request back (it will never run it). Only lowers what can happen."""
        a = self.get(aid)
        if not a or a["status"] != "pending" or a["incident_id"] != incident_id:
            return None
        a.update(status="withdrawn", decided_by="clockbot", decided_at=self.clock())
        self._save()
        return a

    def deny_pending(self, by: str) -> list[str]:
        """The kill switch: every pending request is denied, so nobody approves an op nothing will run."""
        ids = []
        for a in list(self.items.values()):
            if self._expire(a)["status"] == "pending":
                a.update(status="denied", decided_by=by, decided_at=self.clock())
                ids.append(a["id"])
        if ids:
            self._save()
        return ids

    def usable(self, aid: str, op: str, params: dict) -> tuple[bool, str]:
        """Whether `consume` would succeed right now. Changes nothing: a run that the evidence refuses must
        leave the approval unused."""
        a = self.get(aid)
        if not a:
            return False, "no such approval"
        if a["status"] != "approved":
            return False, f"approval is {a['status']}"
        if a["used"]:
            return False, "approval already used"
        if a["op"] != op or a["params"] != params:
            return False, "approval was for a different op or parameters"
        return True, "ok"

    def consume(self, aid: str, op: str, params: dict) -> tuple[bool, str]:
        ok, why = self.usable(aid, op, params)
        if not ok:
            return False, why
        self.items[aid]["used"] = True
        self._save()
        return True, "ok"

    def clear(self) -> None:
        self.items = {}
        self._save()
