import json

import pytest

from clockbot.agent.audit import GENESIS, AuditLog, redact, verify


def make_log(tmp_path, n=5):
    t = iter(range(1000, 2000))
    log = AuditLog(tmp_path / "inc" / "audit.jsonl", clock=lambda: next(t), secrets=("supersecretvalue123",))
    for i in range(n):
        log.append("step", i=i, note=f"event {i}")
    return log


def lines(path):
    return path.read_text(encoding="utf-8").splitlines()


def write(path, ls):
    path.write_text("\n".join(ls) + "\n", encoding="utf-8", newline="\n")


def test_good_chain_verifies(tmp_path):
    log = make_log(tmp_path)
    r = verify(log.path)
    assert r.ok and len(r.events) == 5
    assert r.events[0]["prev"] == GENESIS
    assert all(r.events[i]["prev"] == r.events[i - 1]["hash"] for i in range(1, 5))


def test_changed_character_fails_at_that_line(tmp_path):
    log = make_log(tmp_path)
    ls = lines(log.path)
    ls[2] = ls[2].replace("event 2", "event X")
    write(log.path, ls)
    r = verify(log.path)
    assert not r.ok and r.bad_line == 3 and "changed" in r.reason


def test_deleted_line_fails(tmp_path):
    log = make_log(tmp_path)
    ls = lines(log.path)
    del ls[1]
    write(log.path, ls)
    r = verify(log.path)
    assert not r.ok and r.bad_line == 2


def test_swapped_lines_fail(tmp_path):
    log = make_log(tmp_path)
    ls = lines(log.path)
    ls[1], ls[2] = ls[2], ls[1]
    write(log.path, ls)
    assert not verify(log.path).ok


def test_rehashed_forgery_still_breaks_the_chain(tmp_path):
    # An attacker edits a line and recomputes its hash: the next line no longer chains to it.
    from clockbot.agent.audit import canonical, event_hash
    log = make_log(tmp_path)
    ls = lines(log.path)
    ev = json.loads(ls[1])
    ev["data"]["note"] = "forged"
    ev["hash"] = event_hash(ev)
    ls[1] = canonical(ev).decode()
    write(log.path, ls)
    r = verify(log.path)
    assert not r.ok and r.bad_line == 3


def test_truncation_caught_by_anchor(tmp_path):
    log = make_log(tmp_path)
    anchor = {"seq": log.seq, "hash": log.head}
    ls = lines(log.path)
    write(log.path, ls[:-2])
    assert verify(log.path).ok  # the chain alone cannot see a cut end
    r = verify(log.path, anchors=[anchor])
    assert not r.ok and "cut short" in r.reason


def test_append_refuses_a_broken_log(tmp_path):
    log = make_log(tmp_path)
    ls = lines(log.path)
    ls[0] = ls[0].replace("event 0", "event Z")
    write(log.path, ls)
    with pytest.raises(ValueError):
        AuditLog(log.path)


def test_reopen_continues_the_chain(tmp_path):
    log = make_log(tmp_path, 3)
    again = AuditLog(log.path)
    again.append("more")
    r = verify(log.path)
    assert r.ok and len(r.events) == 4


def test_secrets_are_redacted(tmp_path):
    fake = "sk-" + "ant-api03-"  # built at runtime so no key-shaped literal sits in the repo
    log = make_log(tmp_path, 0)
    log.append("model_call", api_key=fake + "abcdefghijk", prompt="key is " + fake + "zzzzzzzzzzzz",
               note="the value supersecretvalue123 leaked", headers={"Authorization": "Bearer abc"})
    text = log.path.read_text(encoding="utf-8")
    assert fake not in text and "supersecretvalue123" not in text and "Bearer abc" not in text
    assert verify(log.path).ok


def test_crlf_checkout_still_verifies(tmp_path):
    log = make_log(tmp_path)
    log.path.write_bytes(log.path.read_bytes().replace(b"\n", b"\r\n"))
    assert verify(log.path).ok


def test_redact_keeps_ordinary_text():
    assert redact({"msg": "token bucket full", "n": 3}) == {"msg": "token bucket full", "n": 3}
