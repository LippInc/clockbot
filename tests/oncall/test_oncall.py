"""The oncall command line against a fake ops API and agent, on audit logs written by the real AuditLog."""
from __future__ import annotations

import io
import json
from pathlib import Path

import httpx
import pytest

from clockbot import oncall
from clockbot.agent.audit import AuditLog

IID = "inc-20261127-200000-ab12"
AID = "ap-0123abcd"
TOKEN = "right-token"


class Ops:
    def __init__(self):
        self.calls: list[httpx.Request] = []
        self.down = False
        self.anchors: list[dict] = []
        self.approval = {"id": AID, "incident_id": IID, "op": "restart_service", "params": {"service": "shop-green"},
                         "question": "Restart shop-green?", "status": "pending", "expires_at": 9e12}
        self.locked = {"locked": False}

    def handle(self, req: httpx.Request) -> httpx.Response:
        self.calls.append(req)
        if self.down:
            raise httpx.ConnectError("down", request=req)
        p = req.url.path
        if p == "/v1/state":
            return httpx.Response(200, json={"lockdown": self.locked, "epoch": "e-1", "running_job": None})
        if p == "/v1/approvals":
            return httpx.Response(200, json={"pending": [self.approval] if self.approval["status"] == "pending" else []})
        if p == f"/v1/approvals/{AID}":
            return httpx.Response(200, json=self.approval)
        if p.startswith("/v1/approvals/") and not p.endswith("/decide"):
            return httpx.Response(404, json={"detail": "unknown approval"})
        if p == "/v1/pages":
            return httpx.Response(200, json={"pages": [{"incident_id": IID, "kind": "fyi", "ts": 1795809000}]})
        if p == "/health":
            return httpx.Response(200, json={"ok": True, "mode": "RULES"})
        if p.startswith("/v1/audit/anchors/"):
            return httpx.Response(200, json={"anchors": self.anchors})
        if p == "/v1/kill":
            self.locked = {"locked": True, "by": "oncall", "reason": "x"}
            return httpx.Response(200, json={"locked": True, "at": 1.0, "cancelled": None})
        if p == "/v1/unlock" or p.endswith("/decide"):
            if req.headers.get("x-approval-token") != TOKEN:
                return httpx.Response(401, json={"detail": "approval token required"})
            return httpx.Response(200, json={"locked": False} if p == "/v1/unlock" else {**self.approval, "status": "approved"})
        return httpx.Response(404, json={"detail": "no route"})


@pytest.fixture
def ops():
    return Ops()


@pytest.fixture
def runs(tmp_path, monkeypatch):
    d = tmp_path / "runs"
    (d / IID).mkdir(parents=True)
    log = AuditLog(d / IID / "audit.jsonl", clock=iter(range(1795809000, 1795809100, 5)).__next__)
    log.append("incident_opened", alerts=[{"alertname": "ShopErrorRateHigh"}], mode="RULES", onset_ts=1795808990)
    log.append("decision", kind="ACT", reason="switch_back: every precondition met", candidate=None, impact=None,
               outcomes=[])
    log.append("op_result", op="switch_back", params={}, status="done", error=None, reason=None, detail=None)
    log.append("verify_result", status="RECOVERED", reason="every recovery check passed for 20 s", polls=20)
    log.append("outcome", outcome="RESOLVED", reason="every recovery check passed for 20 s")
    monkeypatch.setenv("RUNS_DIR", str(d))
    monkeypatch.setenv("OPS_URL", "http://opsapi:7000")
    monkeypatch.setenv("AGENT_URL", "http://agent:7100")
    return d


def run(ops, argv, token=TOKEN, stdin=""):
    out = io.StringIO()
    asked = []

    def ask(prompt):
        asked.append(prompt)
        return token

    code = oncall.main(argv, http=httpx.Client(transport=httpx.MockTransport(ops.handle)), out=out,
                       stdin=io.StringIO(stdin), ask_token=ask)
    return code, out.getvalue(), asked


def audit_lines(runs) -> list[str]:
    return (runs / IID / "audit.jsonl").read_text(encoding="utf-8").splitlines()


def write_lines(runs, lines):
    (runs / IID / "audit.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


# ---- verify ---------------------------------------------------------------------------------

def test_verify_ok(ops, runs):
    code, out, _ = run(ops, ["verify", IID])
    assert code == 0 and out.startswith("OK: 5 events")


def test_verify_catches_one_changed_character(ops, runs):
    lines = audit_lines(runs)
    lines[2] = lines[2].replace("switch_back", "switch_bacK")
    write_lines(runs, lines)
    code, out, _ = run(ops, ["verify", IID])
    assert code == 1 and "BROKEN at line 3" in out


def test_verify_catches_a_removed_line(ops, runs):
    lines = audit_lines(runs)
    write_lines(runs, lines[:1] + lines[2:])
    code, out, _ = run(ops, ["verify", IID])
    assert code == 1 and "line 2" in out


def test_verify_catches_a_log_cut_short_by_the_anchor(ops, runs):
    lines = audit_lines(runs)
    ops.anchors = [{"incident_id": IID, "seq": 4, "hash": json.loads(lines[4])["hash"]}]
    assert run(ops, ["verify", IID])[0] == 0
    write_lines(runs, lines[:3])  # a clean chain, just shorter
    code, out, _ = run(ops, ["verify", IID])
    assert code == 1 and "cut short" in out


def test_verify_says_when_anchors_could_not_be_checked(ops, runs):
    ops.down = True
    code, out, _ = run(ops, ["verify", IID])
    assert code == 0 and "anchors NOT checked" in out


def test_verify_takes_a_file_path(ops, runs):
    code, out, _ = run(ops, ["verify", str(runs / IID / "audit.jsonl")])
    assert code == 0 and "anchors from the ops API" in out


def test_verify_missing_incident(ops, runs):
    code, out, _ = run(ops, ["verify", "inc-20261127-000000-ffff"])
    assert code == 1 and "does not exist" in out


@pytest.mark.parametrize("target", ["INC-1", "inc-", "rm -rf", "inc-a_b"])
def test_verify_rejects_what_is_not_an_id_or_a_jsonl(ops, runs, target):
    """A path (with a slash or ending .jsonl) is allowed on purpose: the operator names a local file."""
    code, out, _ = run(ops, ["verify", target])
    assert code == 2


# ---- replay ---------------------------------------------------------------------------------

def test_replay_prints_the_timeline_in_words(ops, runs):
    code, out, _ = run(ops, ["replay", IID])
    assert code == 0
    assert "chain intact" in out
    assert "incident opened on ShopErrorRateHigh (mode RULES)" in out
    assert "decided ACT: switch_back: every precondition met" in out
    assert "ran switch_back: done" in out
    assert "verification RECOVERED" in out and "OUTCOME RESOLVED" in out
    assert "+  20.0s" in out


def test_replay_refuses_a_broken_log(ops, runs):
    lines = audit_lines(runs)
    lines[3] = lines[3].replace("RECOVERED", "RECOVERD")
    write_lines(runs, lines)
    code, out, _ = run(ops, ["replay", IID])
    assert code == 1 and "BROKEN at line 4" in out and "not replaying" in out
    assert "ran switch_back" not in out and "incident opened" not in out  # nothing from a log that fails its check
    code, out, _ = run(ops, ["replay", IID, "--anyway"])
    assert code == 1 and "ran switch_back" in out and "OUTCOME" not in out  # only the lines before the break


def test_replay_strips_terminal_escapes_from_audit_text(ops, runs):
    log = AuditLog(runs / IID / "audit.jsonl")
    log.append("error", where="collector", error="bad \x1b[2J\x1b]0;owned\x07 text ‮evil")
    code, out, _ = run(ops, ["replay", IID])
    assert code == 0
    assert "\x1b" not in out and "\x07" not in out and "‮" not in out
    assert "internal error at collector" in out


# ---- kill / unlock / approve ----------------------------------------------------------------

def test_kill_needs_no_token(ops, runs):
    code, out, asked = run(ops, ["kill", "--reason", "drill"])
    assert code == 0 and "KILLED" in out and asked == []
    (call,) = [c for c in ops.calls if c.url.path == "/v1/kill"]   # (it asked /v1/state first for how long to wait)
    assert json.loads(call.content) == {"by": "oncall", "reason": "drill"}
    assert "x-approval-token" not in call.headers and "x-agent-key" not in call.headers


def test_kill_unreachable_is_exit_3(ops, runs):
    ops.down = True
    code, out, _ = run(ops, ["kill"])
    assert code == 3 and "cannot reach" in out


def test_unlock_asks_for_the_token_and_sends_it(ops, runs):
    code, out, asked = run(ops, ["unlock"])
    assert code == 0 and asked == ["Approval token: "]
    assert ops.calls[-1].headers["x-approval-token"] == TOKEN


def test_unlock_wrong_token_is_refused(ops, runs):
    code, out, _ = run(ops, ["unlock"], token="nope")
    assert code == 1 and "wrong approval token" in out


def test_unlock_empty_token_sends_nothing(ops, runs):
    code, out, _ = run(ops, ["unlock"], token="  ")
    assert code == 2 and ops.calls == []


def test_unlock_token_from_stdin(ops, runs):
    code, out, asked = run(ops, ["unlock", "--token-stdin"], stdin=TOKEN + "\n")
    assert code == 0 and asked == []
    assert ops.calls[-1].headers["x-approval-token"] == TOKEN


def test_there_is_no_token_argument(ops, runs):
    code, _, _ = run(ops, ["unlock", "--token", TOKEN])
    assert code == 2 and ops.calls == []


@pytest.mark.parametrize("cmd,decision", [("approve", "approve"), ("deny", "deny")])
def test_decide_shows_the_request_then_sends_the_decision(ops, runs, cmd, decision):
    code, out, asked = run(ops, [cmd, AID])
    assert code == 0 and asked
    assert "restart_service service=shop-green" in out and "Restart shop-green?" in out
    call = ops.calls[-1]
    assert call.url.path == f"/v1/approvals/{AID}/decide"
    assert json.loads(call.content) == {"decision": decision, "by": "oncall"}


def test_decide_not_pending_sends_nothing_and_asks_no_token(ops, runs):
    ops.approval["status"] = "expired"
    code, out, asked = run(ops, ["approve", AID])
    assert code == 1 and asked == [] and "not pending" in out
    assert not any(c.url.path.endswith("/decide") for c in ops.calls)


@pytest.mark.parametrize("aid", ["ap-xyz", "AP-0123ABCD", "ap-0123abcd0", "../v1/kill"])
def test_decide_bad_id_never_calls_out(ops, runs, aid):
    code, _, _ = run(ops, ["approve", aid])
    assert code == 2 and ops.calls == []


# ---- status / incidents ---------------------------------------------------------------------

def test_status(ops, runs):
    code, out, _ = run(ops, ["status"])
    assert code == 0
    assert "lockdown: off" in out and "pending approvals: 1" in out and AID in out
    assert "agent: up, mode RULES" in out and "fyi" in out


def test_status_after_kill_shows_lockdown(ops, runs):
    run(ops, ["kill"])
    code, out, _ = run(ops, ["status"])
    assert "lockdown: ON" in out


def test_status_ops_down_is_exit_3(ops, runs):
    ops.down = True
    assert run(ops, ["status"])[0] == 3


def test_incidents_lists_outcomes(ops, runs):
    (runs / "inc-20261127-210000-cd34").mkdir()
    AuditLog(runs / "inc-20261127-210000-cd34" / "audit.jsonl").append("incident_opened", alerts=[], mode="RULES")
    (runs / "not-an-incident").mkdir()
    code, out, _ = run(ops, ["incidents"])
    lines = out.strip().splitlines()
    assert code == 0 and lines == ["inc-20261127-210000-cd34  open", f"{IID}  RESOLVED"]


def test_help_and_unknown_command(ops, runs):
    assert run(ops, ["--help"])[0] == 0
    assert run(ops, ["explode"])[0] == 2
    assert ops.calls == []
