"""Review finds for oncall, fixed test-first: each test here failed on the code before its fix."""
from __future__ import annotations

import io

import httpx
import pytest

from clockbot import oncall
from clockbot.agent.audit import GENESIS, canonical, event_hash


class Ops:
    def handle(self, req: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"detail": "no route"})


def run(ops, argv):
    out = io.StringIO()
    code = oncall.main(argv, http=httpx.Client(transport=httpx.MockTransport(ops.handle)), out=out,
                       stdin=io.StringIO(""))
    return code, out.getvalue()


def one_event_file(tmp_path, ts, name="audit.jsonl"):
    body = {"seq": 0, "ts": ts, "type": "t", "data": {}, "prev": GENESIS}
    ev = {**body, "hash": event_hash(body)}
    p = tmp_path / name
    p.write_bytes(canonical(ev) + b"\n")
    return p


# ---- F1: replay crashed on an event whose ts is null or not a number -------------------------

@pytest.mark.parametrize("ts", [None, "not-a-number"])
def test_replay_prints_a_question_mark_for_an_event_whose_time_is_not_a_number(tmp_path, ts):
    """A hand-made audit file may carry ts: null (verify only checks the key exists); replay must not crash."""
    code, out = run(Ops(), ["replay", str(one_event_file(tmp_path, ts))])
    assert code == 0
    line = [ln for ln in out.splitlines() if ln.startswith("?")]
    assert line and line[0].startswith("? +") and "t: {}" in line[0]


# ---- L1: a huge numeric ts crashed replay -------------------------------------------------------

@pytest.mark.parametrize("ts", [10 ** 400, 1e300])
def test_replay_prints_a_question_mark_for_an_out_of_range_time(tmp_path, ts):
    """ts: 10**400 overflows float(); ts: 1e300 overflows time.gmtime() inside clock(): replay must
    print '?' and exit 0, like it already does for a ts that is not a number."""
    code, out = run(Ops(), ["replay", str(one_event_file(tmp_path, ts))])
    assert code == 0
    line = [ln for ln in out.splitlines() if ln.startswith("?")]
    assert line and line[0].startswith("? +") and "t: {}" in line[0]
