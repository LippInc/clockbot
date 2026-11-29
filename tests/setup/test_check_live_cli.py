"""The printer and the command line of `check --live` and `check --test-alert` (`clockbot/setup/live.py`).

Known-bads (red before the build: `check --live` was taken as a file name and refused): a problem row printed without its
one thing to change; exit 0 with a problem; the token taken from the command line; a test alert whose incident sent no
page reported as a pass.
"""
from __future__ import annotations

import io
import json

import httpx

from clockbot import oncall
from clockbot.setup import check, live

ROWS = [
    {"item": "restart_web: target_resolves:web", "state": "ok", "detail": "web is container app-web-1", "fix": ""},
    {"item": "restart_api: target_resolves:api", "state": "problem", "detail": "no container of app/apii is running",
     "fix": "compare the file's platform with docker compose ps"},
    {"item": "reading db.up", "state": "not_checked", "detail": "first read gave no value: timeout", "fix": "fix the source"},
    {"item": "api: render.api.forbidden_call_refused", "state": "accepted", "detail": "wide key (accepted)", "fix": ""},
]


def transport(answers: dict, seen: list):
    def handle(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, dict(request.headers), request.content))
        a = answers.get((request.method, request.url.path))
        if a is None:
            return httpx.Response(404, json={"detail": "not here"})
        if callable(a):
            a = a()
        code, body = a
        return httpx.Response(code, json=body)
    return httpx.Client(transport=httpx.MockTransport(handle))


def run(argv, answers, stdin="tok-123456\n", prompt=None):
    seen: list = []
    out = io.StringIO()
    code = live.main(argv, http=transport(answers, seen), out=out, stdin=io.StringIO(stdin),
                     ask_token=prompt or (lambda _p: "typed-token"), sleep=lambda s: None, clock=iter(range(10_000)).__next__)
    return code, out.getvalue(), seen


def test_one_line_per_item_with_the_reason_and_the_one_change():
    lines, problem = live.check_lines({"sha256": "ab" * 32, "rows": ROWS})
    assert problem
    assert lines[0].startswith("live check of the setup file in force (sha256 abababababab...)")
    assert "1 ok, 1 problem, 1 not checked, 1 accepted" in lines[0]
    body = lines[1:-1]
    assert len(body) == len(ROWS)
    bad = next(x for x in body if "restart_api" in x)
    assert bad.lstrip().startswith("PROBLEM") and "no container of app/apii is running" in bad
    assert "-> change: compare the file's platform" in bad
    good = next(x for x in body if "restart_web" in x)
    assert "change:" not in good
    assert "change:" not in next(x for x in body if "accepted" in x), "an accepted line asks for nothing"
    assert "Fix each PROBLEM line" in lines[-1]


def test_live_exits_1_on_a_problem_and_0_when_clean():
    code, out, seen = run(["--live", "--token-stdin"], {("POST", "/v1/setup/check"): (200, {"sha256": "x", "rows": ROWS})})
    assert code == 1 and "PROBLEM" in out
    assert seen[0][2]["x-approval-token"] == "tok-123456"
    clean = [r for r in ROWS if r["state"] == "ok"]
    code, out, _ = run(["--live", "--token-stdin"], {("POST", "/v1/setup/check"): (200, {"sha256": "x", "rows": clean})})
    assert code == 0 and "Next: check --test-alert" in out


def test_the_token_is_prompted_for_and_never_an_argument():
    code, _, seen = run(["--live"], {("POST", "/v1/setup/check"): (200, {"sha256": "x", "rows": []})})
    assert code == 0 and seen[0][2]["x-approval-token"] == "typed-token"
    code, out, seen = run(["--live", "--token", "abc"], {})
    assert code == 2 and seen == [], "no --token flag exists"


def test_a_wrong_token_and_an_unreachable_ops_api_are_named():
    code, out, _ = run(["--live", "--token-stdin"], {("POST", "/v1/setup/check"): (401, {"detail": "approval token required"})})
    assert code == 1 and "wrong approval token" in out

    def boom(request):
        raise httpx.ConnectError("no")
    out = io.StringIO()
    code = live.main(["--live", "--token-stdin"], http=httpx.Client(transport=httpx.MockTransport(boom)), out=out,
                     stdin=io.StringIO("t\n"))
    assert code == 3 and "cannot be reached" in out.getvalue() and "oncall check" in out.getvalue()


def incident_answers(page_status: str | None = "sent"):
    key = "clockbot.setup-test:setup-test-web-1800000000"
    row = {"id": "inc-20270115-080000-abcd", "phase": "closed", "step": "closed", "outcome": "NO_ACTION",
           "alerts": [{"alertname": "ClockbotTestAlert", "fingerprint": key, "status": "firing", "service": "web"}]}
    events = [{"type": "incident_opened", "data": {"test": True}}]
    if page_status:
        events.append({"type": "page", "data": {"kind": "fyi", "status": page_status}})
    report = {"outcome": "NO_ACTION", "title": "TEST: ClockbotTestAlert on web",
              "state_now": "nothing to fix: a setup test alert ...; nothing was run",
              "need": "What I need from you: nothing, this was a setup test alert and Clockbot ran nothing."}
    return {("POST", "/v1/setup/test-alert"): (200, {"status": "sent", "key": key, "alertname": "ClockbotTestAlert",
                                                     "service": "web", "resolves_in_s": 120}),
            ("GET", "/v1/incidents"): (200, {"incidents": [row]}),
            ("GET", f"/v1/incidents/{row['id']}"): (200, {"events": events, "report": report})}


def test_the_test_alert_follows_its_incident_and_prints_the_report():
    code, out, seen = run(["--test-alert", "web", "--token-stdin"], incident_answers())
    assert code == 0, out
    assert json.loads(seen[0][3]) == {"service": "web"}
    assert "incident inc-20270115-080000-abcd: NO_ACTION" in out
    assert "TEST: ClockbotTestAlert on web" in out and "page:       fyi, sent" in out
    assert "deploy/docker/runs/inc-20270115-080000-abcd/report.md" in out


def test_no_page_is_not_a_pass():
    code, out, _ = run(["--test-alert", "web", "--token-stdin"], incident_answers(page_status=None))
    assert code == 1 and "none was sent" in out


def test_no_incident_says_where_to_look():
    answers = incident_answers()
    answers[("GET", "/v1/incidents")] = (200, {"incidents": []})
    code, out, _ = run(["--test-alert", "web", "--token-stdin", "--wait", "3"], answers)
    assert code == 1 and "did not take the alert" in out


def test_setup_check_hands_the_live_flags_to_the_live_command(monkeypatch):
    got = []
    monkeypatch.setattr(live, "main", lambda argv, **kw: got.append(argv) or 0)
    assert check.main(["--live", "--token-stdin"]) == 0
    assert check.main(["--test-alert", "web"]) == 0
    assert got == [["--live", "--token-stdin"], ["--test-alert", "web"]]


def test_oncall_has_the_same_check_command():
    seen: list = []
    out = io.StringIO()
    code = oncall.main(["check", "--live", "--token-stdin"],
                       http=transport({("POST", "/v1/setup/check"): (200, {"sha256": "x", "rows": []})}, seen),
                       out=out, stdin=io.StringIO("tok-abcdef\n"))
    assert code == 0, out.getvalue()
    assert seen[0][1] == "/v1/setup/check"


def test_a_check_that_outlasts_the_cli_wait_is_named_a_timeout_not_unreachable():
    """LOW-6 red: a ReadTimeout (the ops API took the request, the answer was late) printed "cannot be reached ...
    is Clockbot up?"; a connection that never opens still says that."""
    def slow(request):
        raise httpx.ReadTimeout("slow", request=request)
    out = io.StringIO()
    code = live.main(["--live", "--token-stdin"], http=httpx.Client(transport=httpx.MockTransport(slow)), out=out,
                     stdin=io.StringIO("t\n"))
    text = out.getvalue()
    assert code == 3 and "did not answer within" in text and "timed out" in text, text
    assert "cannot be reached" not in text and "is Clockbot up" not in text, text
