"""The model wrapper on its own: cost, caps, failure handling, call files, who answered. Real SDK, fake transport."""
import hashlib
import json

import anthropic
import httpx2
import pytest

from clockbot.agent import smoke
from clockbot.agent.audit import AuditLog, read_events, verify
from clockbot.agent.model import (HAIKU, SONNET, Caps, CapHit, DaySpend, ModelGateway, ModelUnavailable, cost_usd,
                                  redact_call)

from .fakemodel import FAKE_KEY, Script, api_error, gateway, message, use
from .fakeops import FakeClock

TOOL = {"name": "verdict", "description": "d", "strict": True,
        "input_schema": {"type": "object", "properties": {"verdict": {"type": "string", "enum": ["yes", "no"]}},
                         "required": ["verdict"], "additionalProperties": False}}


def session(tmp_path, script, clock=None, **kw):
    clock = clock or FakeClock()
    gw = gateway(tmp_path, script, clock, **kw)
    audit = AuditLog(tmp_path / "inc" / "audit.jsonl", clock=clock)
    return clock, gw, gw.session(tmp_path / "inc", audit, clock() + 180), audit


async def ask(s, model=HAIKU, max_tokens=4000, step=True):
    return await s.call(purpose="brain", step=1, model=model, system="You are a test." * 50, tools=[TOOL],
                        messages=[{"role": "user", "content": "hello"}], max_tokens=max_tokens, effort="medium",
                        counts_as_step=step)


def events(audit):
    return [e["data"] for e in read_events(audit.path) if e["type"] == "model_call"]


# ---- cost ---------------------------------------------------------------------------------------------------
def test_cost_comes_from_the_returned_usage_at_each_models_rates():
    u = {"input": 1_000_000, "output": 1_000_000, "cache_read": 1_000_000, "cache_write": 1_000_000}
    assert cost_usd(HAIKU, {"input": 100_000}) == pytest.approx(0.01)        # 100K exactly: the short card
    assert cost_usd(HAIKU, {"input": 100_000, "output": 1_000_000}) == pytest.approx(0.51)
    assert cost_usd(SONNET, {"input": 1_000_000, "output": 1_000_000}) == pytest.approx(12.0)
    assert cost_usd(SONNET, {"cache_read": 1_000_000}) == pytest.approx(0.10)
    # a Haiku prompt over 100K tokens is billed on the 5x card, cache reads and writes included
    assert cost_usd(HAIKU, u) == pytest.approx(0.50 + 2.50 + 0.05 + 0.625)
    assert cost_usd(HAIKU, {"input": 50_000, "output": 1000}) == pytest.approx(0.005 + 0.0005)
    # an answer from a model the table does not know is billed at the dearest known rate, never at zero
    assert cost_usd("claude-unknown", {"input": 1_000_000}) == pytest.approx(2.0)


# ---- the call file and the event ------------------------------------------------------------------------------
async def test_a_call_writes_its_file_the_event_holds_the_hash_and_counts_survive_redaction(tmp_path):
    usage = {"input_tokens": 100, "output_tokens": 20, "cache_read_input_tokens": 3000, "cache_creation_input_tokens": 500}
    script = Script(brain=[message(use("verdict", verdict="yes"), usage=usage)])
    clock, gw, s, audit = session(tmp_path, script)
    reply = await ask(s)
    [ev] = events(audit)
    raw = (tmp_path / "inc" / ev["call_file"]).read_bytes()
    assert hashlib.sha256(raw).hexdigest() == ev["call_sha256"] and ev["call_file"] == "calls/1.json"
    rec = json.loads(raw)
    assert rec["response"]["usage"]["cache_read_input_tokens"] == 3000 and rec["request"]["max_tokens"] > 0
    assert FAKE_KEY not in raw.decode("utf-8")
    assert ev["usage"] == {"input": 100, "output": 20, "cache_read": 3000, "cache_write": 500}
    assert ev["cost_usd"] == pytest.approx(cost_usd(HAIKU, ev["usage"])) == pytest.approx(reply.cost)
    assert ev["model_requested"] == ev["model_returned"] == HAIKU and ev["model_matches"] is True
    assert ev["incident_cost_usd"] == pytest.approx(reply.cost) and ev["day_cost_usd"] == pytest.approx(reply.cost)
    assert verify(audit.path).ok
    # a changed call file no longer matches the hash the chain holds
    (tmp_path / "inc" / ev["call_file"]).write_bytes(raw.replace(b"yes", b"no!"))
    assert hashlib.sha256((tmp_path / "inc" / ev["call_file"]).read_bytes()).hexdigest() != ev["call_sha256"]


def test_call_redaction_removes_secrets_and_keeps_counts():
    out = redact_call({"max_tokens": 8000, "usage": {"input_tokens": 5}, "api_key": "abc",
                       "messages": [{"content": "key sk-ant-abcdefghijklmnop and mysecretvalue1"}]},
                      ("mysecretvalue1",))
    assert out["max_tokens"] == 8000 and out["usage"]["input_tokens"] == 5 and out["api_key"] == "[redacted]"
    assert "sk-ant-abcdefghijklmnop" not in json.dumps(out) and "mysecretvalue1" not in json.dumps(out)


async def test_a_different_model_answering_is_recorded(tmp_path):
    script = Script(brain=[message(use("verdict", verdict="yes"), model="claude-haiku-4-5")])
    clock, gw, s, audit = session(tmp_path, script)
    reply = await ask(s)
    [ev] = events(audit)
    assert reply.model_returned == "claude-haiku-4-5"
    assert ev["model_requested"] == HAIKU and ev["model_returned"] == "claude-haiku-4-5" and ev["model_matches"] is False


async def test_an_answer_from_a_model_the_table_does_not_know_is_billed_at_the_dearest_rate_on_the_call_path(tmp_path):
    usage = {"input_tokens": 50_000, "output_tokens": 2000, "cache_read_input_tokens": 10_000,
             "cache_creation_input_tokens": 1000}
    script = Script(brain=[message(use("verdict", verdict="yes"), model="claude-opus-5", usage=usage)])
    clock, gw, s, audit = session(tmp_path, script, caps=Caps(prompt_tokens=200_000))
    reply = await ask(s)  # a Haiku request
    # the dearest known rates, field by field: $2 input, $10 output, $0.20 cache reads, $2.50 cache writes
    dearest = (50_000 * 2.0 + 2000 * 10.0 + 10_000 * 0.20 + 1000 * 2.50) / 1e6
    [ev] = events(audit)
    assert reply.cost == pytest.approx(dearest) and ev["cost_usd"] == pytest.approx(dearest)
    assert s.spent == pytest.approx(dearest)


# ---- caps before sending ---------------------------------------------------------------------------------
async def test_the_output_budget_is_cut_so_no_call_can_pass_the_incident_cap(tmp_path):
    script = Script(brain=[message(use("verdict", verdict="yes"))])
    clock, gw, s, audit = session(tmp_path, script, caps=Caps(incident_usd=0.003))
    await ask(s, max_tokens=16000)
    sent = script.requests[0]["body"]["max_tokens"]
    est_input = s._estimate_tokens(script.requests[0]["body"])
    assert sent < 16000 and est_input * 0.10 / 1e6 + sent * 0.50 / 1e6 <= 0.003 + 1e-9


# Six real calls of one LIVE incident (runs/inc-20261127-215608-773f/calls/1-6.json, all Haiku): the request's
# size in bytes as the estimator measures it, its max_tokens, and the usage the API billed
# (input, cache_read, cache_write, output).
REAL_CALLS = [(21559, 16000, 4, 4492, 5397, 2901), (3951, 2048, 4, 686, 1024, 138),
              (29962, 16000, 2, 9889, 3399, 355), (32470, 16000, 4, 13288, 404, 482),
              (35628, 16000, 2, 13692, 702, 881), (38982, 16000, 2, 14394, 977, 320)]


def request_bytes(s, model, system, tools, messages, max_tokens) -> int:
    body = s._request(model, system, tools, messages, max_tokens, "medium")
    return len(json.dumps(body, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8"))


@pytest.mark.parametrize("nbytes,max_tokens,n_in,n_read,n_write,n_out", REAL_CALLS)
async def test_the_reservation_covers_each_real_call_even_on_a_cold_cache(tmp_path, nbytes, max_tokens, n_in, n_read,
                                                                          n_write, n_out):
    seen = {}

    def answer(body):
        seen["reserved"], seen["max_tokens"] = gw.day.pending, body["max_tokens"]
        return message(use("verdict", verdict="yes"), usage={"input_tokens": n_in, "output_tokens": n_out,
                                                             "cache_read_input_tokens": n_read,
                                                             "cache_creation_input_tokens": n_write})
    script = Script(brain=[answer])
    clock, gw, s, audit = session(tmp_path, script)
    msgs = [{"role": "user", "content": "hello"}]
    system = "x" * (nbytes - request_bytes(s, HAIKU, "", [TOOL], msgs, max_tokens))  # the real call's size
    assert request_bytes(s, HAIKU, system, [TOOL], msgs, max_tokens) == nbytes
    reply = await s.call(purpose="brain", step=1, model=HAIKU, system=system, tools=[TOOL], messages=msgs,
                         max_tokens=max_tokens, effort="medium", counts_as_step=True)
    assert seen["max_tokens"] == max_tokens and reply.cost == pytest.approx(
        cost_usd(HAIKU, {"input": n_in, "cache_read": n_read, "cache_write": n_write, "output": n_out}))
    # the worst case the reservation must hold: the same prompt as a fresh cache write, the whole output budget used
    cold = cost_usd(HAIKU, {"cache_write": n_in + n_read + n_write, "output": max_tokens})
    assert seen["reserved"] >= reply.cost and seen["reserved"] >= cold


async def test_a_sonnet_call_whose_prompt_is_all_cache_writes_cannot_pass_the_incident_cap(tmp_path):
    def answer(body):
        # billed at the densest real ratio (2.18 bytes per token), the whole prompt a fresh cache write,
        # and the reply uses its whole output budget
        nbytes = request_bytes(s, SONNET, body["system"][0]["text"], body["tools"], body["messages"], body["max_tokens"])
        return message(use("verdict", verdict="yes"),
                       usage={"input_tokens": 0, "output_tokens": body["max_tokens"], "cache_read_input_tokens": 0,
                              "cache_creation_input_tokens": int(nbytes / 2.18)})
    script = Script(brain=[answer])
    clock, gw, s, audit = session(tmp_path, script, caps=Caps(incident_usd=0.25))
    s.spent = 0.18  # earlier calls of this incident spent $0.18
    try:  # a ~32 KB request, the size of the largest real brain call
        await s.call(purpose="escalation", step=5, model=SONNET, system="You are a test. " * 2000, tools=[TOOL],
                     messages=[{"role": "user", "content": "hi"}], max_tokens=8000, effort="medium",
                     counts_as_step=True)
    except CapHit:
        assert script.requests == []  # refused before sending is fine; passing the cap is not
    assert s.spent <= 0.25


def fallback_served(n_declined_out: int, n_out: int, prompt: int) -> dict:
    """A Sonnet turn that Sonnet 5.5 declined partway through and Sonnet 5 answered (server-side fallback)."""
    hop = {"input_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": prompt}
    out = message(use("verdict", verdict="yes"), model="claude-sonnet-5",
                  usage={**hop, "output_tokens": n_out,
                         "iterations": [{"type": "message", "model": SONNET, **hop, "output_tokens": n_declined_out},
                                        {"type": "fallback_message", "model": "claude-sonnet-5", **hop,
                                         "output_tokens": n_out}]})
    out["content"].insert(0, {"type": "fallback", "from": {"model": SONNET}, "to": {"model": "claude-sonnet-5"},
                              "trigger": {"type": "refusal", "category": "cyber"}})
    return out


async def test_a_fallback_served_call_is_billed_for_every_hop(tmp_path):
    script = Script(brain=[fallback_served(1500, 300, 5000)])
    clock, gw, s, audit = session(tmp_path, script)
    reply = await ask(s, model=SONNET)
    declined = (5000 * 2.50 + 1500 * 10.0) / 1e6   # Sonnet 5.5's attempt, declined partway: billed too
    served = (5000 * 2.50 + 300 * 10.0) / 1e6      # Sonnet 5's answer: the only hop the top-level usage counts
    assert reply.model_returned == "claude-sonnet-5" and reply.cost == pytest.approx(declined + served)
    assert events(audit)[0]["cost_usd"] == pytest.approx(declined + served)


async def test_a_sonnet_reservation_covers_every_hop_of_the_fallback_chain(tmp_path):
    seen = {}

    def answer(body):
        seen["reserved"], seen["max_tokens"] = gw.day.pending, body["max_tokens"]
        # the worst case: both hops write the whole prompt to the cache and use the whole output budget
        seen["prompt"] = int(request_bytes(s, SONNET, body["system"][0]["text"], body["tools"], body["messages"],
                                           body["max_tokens"]) / 2.18)
        return fallback_served(body["max_tokens"], body["max_tokens"], seen["prompt"])
    script = Script(brain=[answer])
    clock, gw, s, audit = session(tmp_path, script, caps=Caps(incident_usd=0.25))
    s.spent = 0.05
    await ask(s, model=SONNET, max_tokens=8000)
    both_hops = 2 * (seen["prompt"] * 2.50 + seen["max_tokens"] * 10.0) / 1e6
    assert seen["reserved"] >= both_hops and s.spent <= 0.25


async def test_the_step_cap_counts_brain_calls_only(tmp_path):
    script = Script(brain=[message(use("verdict", verdict="yes"))] * 4)
    clock, gw, s, audit = session(tmp_path, script, caps=Caps(max_steps=2))
    await ask(s)
    await ask(s, step=False)  # a checker call is not a brain step
    await ask(s)
    with pytest.raises(CapHit) as hit:
        await ask(s)
    assert hit.value.cap == "brain steps" and len(script.requests) == 3


def test_the_day_spend_is_kept_per_utc_day_in_a_file(tmp_path):
    path = tmp_path / "model_spend.json"
    t = 1_800_000_000.0  # 2027-01-15 08:00 UTC
    DaySpend(path).add(t, 0.5)
    assert DaySpend(path).spent(t + 3600) == pytest.approx(0.5)   # a new process reads it back
    assert DaySpend(path).spent(t + 86400) == 0.0                  # the next UTC day starts at zero
    path.write_text("not json", encoding="utf-8")
    assert DaySpend(path).spent(t) == 0.0 and DaySpend(path).add(t, 0.1) == pytest.approx(0.1)


# ---- failures ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("status,etype,kind", [(401, "authentication_error", "auth"), (403, "permission_error", "auth"),
                                               (402, "billing_error", "quota"), (400, "invalid_request_error", "bad_request"),
                                               (404, "not_found_error", "bad_request")])
async def test_errors_that_no_retry_can_fix_are_not_retried(tmp_path, status, etype, kind):
    script = Script(brain=[api_error(status, etype)] * 3)
    clock, gw, s, audit = session(tmp_path, script)
    with pytest.raises(ModelUnavailable) as err:
        await ask(s)
    assert err.value.kind == kind and len(script.requests) == 1
    assert events(audit)[0]["stop_reason"] == f"error:{status}"


async def test_a_connection_failure_is_retried_then_goes_to_the_other_model(tmp_path):
    seen = []

    def handler(request):
        body = json.loads(request.content)
        seen.append(body["model"])
        if len(seen) < 3:
            raise httpx2.ConnectError("refused")
        return httpx2.Response(200, json={**message(use("verdict", verdict="yes")), "model": body["model"]})
    clock = FakeClock()
    client = anthropic.AsyncAnthropic(api_key=FAKE_KEY, max_retries=0,
                                      http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)))
    gw = ModelGateway(client, tmp_path, clock=clock, sleep=clock.sleep, jitter=lambda: 0.7)
    s = gw.session(tmp_path / "inc", AuditLog(tmp_path / "inc" / "audit.jsonl", clock=clock), clock() + 180)
    t0 = clock.t
    reply = await ask(s)
    assert seen == [HAIKU, HAIKU, SONNET] and reply.model_returned == SONNET
    assert clock.t - t0 == pytest.approx(0.7)  # one jittered wait before the retry
    assert [e["data"]["attempt"] for e in read_events(tmp_path / "inc" / "audit.jsonl")] == ["first", "retry", "fallback"]


async def test_a_retry_after_longer_than_the_wall_time_left_goes_straight_to_the_other_model(tmp_path):
    script = Script(brain=[api_error(429, "rate_limit_error", headers={"retry-after": "500"}),
                           message(use("verdict", verdict="yes"))])
    clock, gw, s, audit = session(tmp_path, script)
    t0 = clock.t
    await ask(s)
    assert [r["body"]["model"] for r in script.requests] == [HAIKU, SONNET] and clock.t == t0


async def test_a_sonnet_call_asks_for_the_server_side_refusal_fallback_and_a_haiku_call_does_not(tmp_path):
    script = Script(brain=[message(use("verdict", verdict="yes"))] * 2)
    clock, gw, s, audit = session(tmp_path, script)
    await ask(s, model=SONNET)
    await ask(s, model=HAIKU)
    sonnet, haiku = script.requests
    assert sonnet["body"]["fallbacks"] == "default" and sonnet["headers"]["anthropic-beta"] == "server-side-fallback-2026-07-01"
    assert "fallbacks" not in haiku["body"] and "anthropic-beta" not in haiku["headers"]
    assert sonnet["body"]["max_tokens"] <= gw.settings.sonnet_max_tokens


# ---- the smoke command ------------------------------------------------------------------------------------
async def test_the_smoke_test_passes_when_each_model_answers_as_itself(tmp_path):
    script = Script(brain=[message(use("verdict", verdict="yes", reason="ok"))] * 2)
    clock = FakeClock()
    out: list[str] = []
    code = await smoke.run(gateway(tmp_path, script, clock), tmp_path / "smoke", out.append)
    assert code == 0 and [r["body"]["model"] for r in script.requests] == [HAIKU, SONNET]
    assert out[0].startswith("OK") and out[1].startswith("OK")


async def test_the_smoke_test_fails_when_a_different_model_answers(tmp_path):
    script = Script(brain=[message(use("verdict", verdict="yes", reason="ok"), model="claude-haiku-4-5"),
                           message(use("verdict", verdict="yes", reason="ok"))])
    clock = FakeClock()
    out: list[str] = []
    code = await smoke.run(gateway(tmp_path, script, clock), tmp_path / "smoke", out.append)
    assert code == 1 and out[0].startswith("FAIL asked claude-haiku-5-5, answered by claude-haiku-4-5")
    calls = [e["data"] for e in read_events(tmp_path / "smoke" / "audit.jsonl") if e["type"] == "model_call"]
    assert calls[0]["model_matches"] is False and calls[0]["model_returned"] == "claude-haiku-4-5"


async def test_the_smoke_test_fails_when_a_call_fails(tmp_path):
    script = Script(brain=[api_error(401, "authentication_error"), message(use("verdict", verdict="yes", reason="ok"))])
    out: list[str] = []
    code = await smoke.run(gateway(tmp_path, script, FakeClock()), tmp_path / "smoke", out.append)
    assert code == 1 and out[0].startswith("FAIL claude-haiku-5-5: auth")


def test_the_smoke_command_without_a_key_fails(monkeypatch, capsys):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert smoke.main() == 1 and "ANTHROPIC_API_KEY is not set" in capsys.readouterr().out
