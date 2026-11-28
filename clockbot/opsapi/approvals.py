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

    def create(self, incident_id: str, op: str, params: dict, question: str, pick: str, readings: list,
               declaration: str | None = None) -> dict:
        """`declaration` is the sha256 of the action's declaration in force (None in legacy mode, where an
        approval is bound to the op and its params only)."""
        aid = f"ap-{secrets.token_hex(4)}"
        now = self.clock()
        a = {"id": aid, "incident_id": incident_id, "op": op, "params": params, "question": question[:500],
             "pick": pick[:500], "readings": readings[:4], "status": "pending", "created_at": now,
             "expires_at": now + config.APPROVAL_HOLD_S, "used": False, "declaration": declaration}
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

    def void_unused(self, by: str) -> list[tuple[str, str]]:
        """Kill and lockdown: every approval nobody has used is voided, the pending ones (denied) and the
        approved ones (voided). Returns (id, status it had) for the audit line of each."""
        out = []
        for a in list(self.items.values()):
            was = self._expire(a)["status"]
            if was == "pending":
                a.update(status="denied", decided_by=by, decided_at=self.clock())
            elif was == "approved" and not a["used"]:
                a.update(status="voided", voided_by=by, voided_at=self.clock())
            else:
                continue
            out.append((a["id"], was))
        if out:
            self._save()
        return out

    def void_stale(self, current: dict[str, str]) -> list[tuple[str, str]]:
        """After a reload: void every pending or approved-unused approval whose declaration is not the one now in
        force for its op (`current`: op -> hash; an op that is gone has none). Returns (id, status it had)."""
        out = []
        for a in list(self.items.values()):
            was = self._expire(a)["status"]
            if was not in ("pending", "approved") or a["used"] or a.get("declaration") == current.get(a["op"]):
                continue
            a.update(status="voided", voided_by="reload", voided_at=self.clock())
            out.append((a["id"], was))
        if out:
            self._save()
        return out

    def usable(self, aid: str, op: str, params: dict, declaration: str | None = None) -> tuple[bool, str]:
        """Whether `consume` would succeed right now. Changes nothing: a run that the evidence refuses must
        leave the approval unused. It holds for `APPROVAL_USE_S` after the human decided, and only while the
        action's declaration (`declaration`, a hash; None in legacy mode) is the one it was asked under."""
        a = self.get(aid)
        if not a:
            return False, "no such approval"
        if a["status"] == "voided" and a.get("voided_by") == "reload":
            return False, "approval stale: the action's declaration changed"
        if a["status"] != "approved":
            return False, f"approval is {a['status']}"
        if a["used"]:
            return False, "approval already used"
        if a["op"] != op or a["params"] != params:
            return False, "approval was for a different op or parameters"
        if self.clock() >= a.get("decided_at", 0) + config.APPROVAL_USE_S:
            return False, "approval expired"
        if a.get("declaration") != declaration:
            return False, "approval stale: the action's declaration changed"
        return True, "ok"

    def consume(self, aid: str, op: str, params: dict, declaration: str | None = None) -> tuple[bool, str]:
        ok, why = self.usable(aid, op, params, declaration)
        if not ok:
            return False, why
        self.items[aid]["used"] = True
        self._save()
        return True, "ok"

    def clear(self) -> None:
        self.items = {}
        self._save()
