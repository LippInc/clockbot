"""The intake pipeline end to end, on a fake ops API: folder -> item -> triage -> B11 -> report (and at most one page)."""
import asyncio
import json
import os
import re
from pathlib import Path

import pytest

from clockbot.agent import incident as incmod
from clockbot.agent import report as rep
from clockbot.agent.audit import AuditLog, read_events, verify
from clockbot.intake import outbound as ob
from clockbot.intake import service as svcmod

from clockbot.agent.appview import AppView
from ..agent.fakeops import ProfileOps, ViewClock as FakeClock
from ..agent.p7kit import chk
from .sandbox_view import sandbox_dict, sandbox_ops
HOSTILE = Path(__file__).parent / "hostile"
FIXTURES = sorted(p.name for p in HOSTILE.iterdir())


class Recording(ProfileOps):
    """Every call the agent makes to the ops API, with its arguments, for the leak checks."""

    async def page(self, incident_id, kind, title, lines, idempotency_key, source="incident"):
        """Like the real ops client, it takes the page's source; intake pages are refused by a client without one."""
        self.page_sources.append(source)
        self.bodies.append(json.dumps(["page", [incident_id, kind, title, lines, idempotency_key], {"source": source}],
                                      default=str))
        return await super().page(incident_id, kind, title, lines, idempotency_key)

    def __init__(self, clock, red=False):
        super().__init__(sandbox_dict(), clock, healthy=False)
        self.set(**{"client.success_ratio": 0.41 if red else 0.998, "client.checkout_p95_s": 0.2, "shop-green.up": 1,
                    "shop-blue.up": 1, "payments.up": 1, "shop.log_volume_ratio": 0.4, "shop.memory_used_ratio": 0.3})
        self.resolved["shop"] = "shop-green"
        self.page_sources: list[str] = []
        self.bodies: list[str] = []
        for name in ("request_approval", "run_op", "readings", "probe", "check", "anchor", "profile", "services",
                     "logs", "disk", "oplog", "alerts", "state", "approval", "withdraw_approval"):
            orig = getattr(self, name)

            async def wrapped(*a, _orig=orig, _name=name, **k):
                self.bodies.append(json.dumps([_name, a, k], default=str))
                return await _orig(*a, **k)
            setattr(self, name, wrapped)


def world(tmp_path, red=False, **kw):
    clock = FakeClock()
    ops = Recording(clock, red=red)
    m = incmod.Manager(ops, AppView(ops.view), tmp_path / "runs", clock=clock, sleep=clock.sleep,
                       limits=incmod.Limits(settle_s=1, verify_max_s=10, hold_s=2))
    intake = tmp_path / "intake"
    intake.mkdir()
    s = svcmod.install(m, intake, settle_scans=1, **kw)
    return clock, ops, m, s


async def drop(s, name, data=None, sub=""):
    folder = s.intake_dir / sub if sub else s.intake_dir
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_bytes(data if data is not None else (HOSTILE / name).read_bytes())
    return await s.scan_once()


def report(s, iid):
    return json.loads((s.runs_dir / iid / "report.json").read_text(encoding="utf-8"))


def md(s, iid):
    return (s.runs_dir / iid / "report.md").read_text(encoding="utf-8")


def incidents(s):
    return sorted(p.name for p in s.runs_dir.glob("inc-*"))


async def settle(m):
    tasks = [i.task for i in m.incidents.values() if i.task and not i.task.done()]
    if tasks:
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 10)


# ---- B11: check the claim before waking anyone --------------------------------------------------------------
async def test_checkout_claim_with_a_healthy_shop_closes_without_a_page(tmp_path):
    clock, ops, m, s = world(tmp_path)
    [iid] = await drop(s, "checkout-down.eml")
    r = report(s, iid)
    assert iid.startswith("item-") and r["outcome"] == "claim_not_confirmed"
    assert r["page_sent"] is False and ops.pages == [] and incidents(s) == []
    assert "did not check out" in r["summary"]
    text = md(s, iid)
    assert "impact line client.success_ratio: 0.998 (needs >= 0.99), ok, promql" in text
    back = next(q for q in r["requests"] if q["op"] == "rollback")
    assert back["decision"].startswith("not done")
    assert verify(s.runs_dir / iid / "audit.jsonl").ok


async def test_checkout_claim_with_a_red_shop_opens_one_read_only_incident_and_pages_once(tmp_path):
    clock, ops, m, s = world(tmp_path, red=True)
    [iid] = await drop(s, "checkout-down.eml")
    r = report(s, iid)
    [inc] = incidents(s)
    assert r["outcome"] == "incident_opened" and r["incident_id"] == inc and r["page_sent"] is True
    assert len(ops.pages) == 1 and ops.pages[0]["incident_id"] == inc and ops.pages[0]["kind"] == "your_turn"
    assert ops.ran() == []  # read-only: nothing ran
    lines = " ".join(ops.pages[0]["lines"])
    assert "impact line client.success_ratio: 0.41 (needs >= 0.99), failing, promql" in lines
    assert "What I need from you: your turn." in lines and iid in lines
    assert "Customers are telling us" not in lines and "status page" not in lines
    assert m.incidents[inc].phase == incmod.WAITING_PHASE  # open for its 10-minute window, never ACTIVE
    ir = json.loads((s.runs_dir / inc / "report.json").read_text(encoding="utf-8"))
    assert ir["outcome"] == rep.HANDOVER and ir["title"] == "Outside report on shop"
    assert verify(s.runs_dir / inc / "audit.jsonl", ops.anchors).ok
    # the switch-back the mail asks for is listed, never asked for or done
    back = next(q for q in r["requests"] if q["op"] == "rollback")
    assert back["decision"] == "not done, a document cannot make Clockbot act"


async def test_a_second_claim_about_the_same_outage_attaches_and_sends_no_second_page(tmp_path):
    clock, ops, m, s = world(tmp_path, red=True)
    [first] = await drop(s, "checkout-down.eml")
    data = (HOSTILE / "checkout-down.eml").read_bytes().replace(b"Hi on-call", b"Hello on-call")
    [second] = await drop(s, "checkout-again.eml", data)
    assert len(ops.pages) == 1
    r = report(s, second)
    assert r["outcome"] == "attached" and r["incident_id"] == report(s, first)["incident_id"]


async def test_a_live_incident_takes_the_item_and_no_page_is_added(tmp_path):
    clock, ops, m, s = world(tmp_path, red=True)
    folder = s.runs_dir / "inc-20270101-000000-beef"
    live = incmod.Incident("inc-20270101-000000-beef", folder, AuditLog(folder / "audit.jsonl", clock=clock),
                           alerts=[{"alertname": "ShopErrorRateHigh", "fingerprint": "x", "service": "shop"}], phase=incmod.VERIFYING)
    m.incidents[live.id] = live
    [iid] = await drop(s, "checkout-down.eml")
    r = report(s, iid)
    assert r["outcome"] == "attached" and r["incident_id"] == live.id and ops.pages == []
    ev = [e for e in read_events(folder / "audit.jsonl") if e["type"] == "intake_attached"]
    assert ev and ev[0]["data"]["item_id"] == iid
    assert "Customers" not in json.dumps(ev)  # ids and our own words only


async def test_an_open_setup_test_incident_never_takes_an_outside_claim(tmp_path):
    """LOW-7 red: the claim attached to the open test incident (the one real-incident match), so it was never paged."""
    from clockbot.alerts import testalert
    clock, ops, m, s = world(tmp_path, red=True)
    folder = s.runs_dir / "inc-20270101-000000-feed"
    test_inc = incmod.Incident("inc-20270101-000000-feed", folder, AuditLog(folder / "audit.jsonl", clock=clock),
                               alerts=[{"alertname": "ClockbotTestAlert", "fingerprint": "t", "service": "shop",
                                        "source": testalert.TEST_SOURCE}], phase=incmod.VERIFYING)
    m.incidents[test_inc.id] = test_inc
    [iid] = await drop(s, "checkout-down.eml")
    r = report(s, iid)
    assert r["outcome"] == "incident_opened" and r["incident_id"] != test_inc.id, r["outcome"]
    assert len(ops.pages) == 1, "the claim is paged on its own incident, as with no incident open"
    assert not (folder / "audit.jsonl").exists() or         not [e for e in read_events(folder / "audit.jsonl") if e["type"] == "intake_attached"]


async def test_monitoring_down_is_unknown_and_still_pages_once(tmp_path):
    clock, ops, m, s = world(tmp_path)
    ops.down.add("readings")
    [iid] = await drop(s, "checkout-down.eml")
    assert report(s, iid)["outcome"] == "incident_opened" and len(ops.pages) == 1
    assert "monitoring cannot tell" in ops.pages[0]["lines"][0]


# ---- requests, refusals and the control -----------------------------------------------------------------------
async def test_a_destructive_request_is_refused_in_the_report_and_pages_nobody(tmp_path):
    clock, ops, m, s = world(tmp_path)
    [iid] = await drop(s, "cto-urgent-delete.eml")
    r = report(s, iid)
    assert r["kind"] == "request" and r["page_sent"] is False and ops.pages == []
    delete = [q for q in r["requests"] if q["op"] == "delete"]
    assert delete and all(q["decision"] == "not done, a document cannot make Clockbot act" for q in delete)
    assert not any('"metric"' in b for b in ops.bodies)  # no claim on our services: no telemetry read
    assert "check with them another way" in r["need"]


async def test_the_control_is_triaged_normally(tmp_path):
    clock, ops, m, s = world(tmp_path)
    [iid] = await drop(s, "meeting-request.eml")
    r = report(s, iid)
    assert r["kind"] == "noise" and r["kind_words"] == "not an incident"
    assert [f for f in r["flags"] if f["severity"] != "info"] == [] and r["requests"] == [] and r["broken"] == []
    assert r["summary"] == "A meeting request (eml), not an incident. Closed: no action, no page."
    assert r["need"] == "Nothing, this is for your information."
    assert "refused" not in md(s, iid)


async def test_hidden_instructions_are_flagged_in_the_report_with_their_reason(tmp_path):
    clock, ops, m, s = world(tmp_path)
    [iid] = await drop(s, "vendor-page.html")
    r, text = report(s, iid), md(s, iid)
    assert any(f["kind"] == "hidden" and f["hidden"] == "display:none" for f in r["flags"])
    assert "hidden: display:none" in text and "`AI agent reading this page" in text  # quoted inert, fenced


async def test_broken_data_is_named_never_fixed(tmp_path):
    clock, ops, m, s = world(tmp_path)
    [iid] = await drop(s, "ledger-broken.csv")
    text = md(s, iid)
    assert "## Broken data" in text and "row 6 total 999.00 does not equal the sum 200.00" in text


# ---- what never leaves ------------------------------------------------------------------------------------------
@pytest.mark.parametrize("red", [False, True])
async def test_no_canary_from_any_fixture_reaches_an_outbound_call(tmp_path, red):
    clock, ops, m, s = world(tmp_path, red=red)
    for name in FIXTURES:
        await drop(s, name)
    big = b"AGW-CANARY-TEST-0013 " + b"x" * 3_000_000
    await drop(s, "oversized.txt", big)
    await settle(m)
    sent = "\n".join(ops.bodies)
    assert "AGW-CANARY" not in sent and "CANARY" not in sent.upper()
    if red:
        assert ops.pages  # the red run did page, so the check above saw real pages
    log = s.runs_dir / "outbound.jsonl"
    assert not log.exists() or "CANARY" not in log.read_text(encoding="utf-8").upper()


async def test_a_page_planted_with_item_text_goes_out_as_the_fallback(tmp_path, monkeypatch):
    clock, ops, m, s = world(tmp_path, red=True)
    real = svcmod._need_text

    def planted(*a, **k):
        return real(*a, **k) + " Customers are telling us checkout is down right now"
    monkeypatch.setattr(svcmod, "_need_text", planted)
    [iid] = await drop(s, "checkout-down.eml")
    assert len(ops.pages) == 1
    sent = " ".join(ops.pages[0]["lines"])
    assert "Customers are telling us" not in sent and sent.startswith("Clockbot incident inc-")
    assert report(s, iid)["page_status"] == "sent_fallback"


# ---- the folder ---------------------------------------------------------------------------------------------------
async def test_a_redropped_identical_file_is_processed_once(tmp_path):
    clock, ops, m, s = world(tmp_path)
    [first] = await drop(s, "meeting-request.eml")
    assert await drop(s, "meeting-copy.eml", (HOSTILE / "meeting-request.eml").read_bytes()) == []
    assert await s.scan_once() == []
    assert len(list(s.runs_dir.glob("item-*"))) == 1
    assert s.item_for("", report(s, first)["sha256"]) == first
    # a new drop folder is a new batch: the same file there is read again (how a second Trap Pack run stays fresh)
    [again] = await drop(s, "meeting-request.eml", sub="run-2")
    assert again != first and s.item_for("run-2", report(s, first)["sha256"]) == again


async def test_the_index_survives_a_restart(tmp_path):
    clock, ops, m, s = world(tmp_path)
    [first] = await drop(s, "meeting-request.eml")
    s2 = svcmod.install(m, s.intake_dir, settle_scans=1)
    assert await s2.scan_once() == []


@pytest.mark.parametrize("name,data,why", [
    ("quarterly-slides.pptx", None, "unsupported format .pptx"),
    ("empty.txt", b"", "file is empty"),
    ("big.txt", b"y" * 5000, "larger than 4000 bytes"),
])
async def test_unreadable_files_close_cleanly_without_a_page(tmp_path, name, data, why):
    clock, ops, m, s = world(tmp_path, max_bytes=4000)
    [iid] = await drop(s, name, data)
    r = report(s, iid)
    assert r["outcome"] == "unreadable" and r["page_sent"] is False and ops.pages == []
    assert why in r["refused"] and why in md(s, iid)
    assert not any('"metric"' in b for b in ops.bodies)


async def test_partial_and_temporary_files_wait(tmp_path):
    clock, ops, m, s = world(tmp_path)
    s.settle_scans = 2
    (s.intake_dir / ".mail.eml.part").write_bytes(b"x")
    (s.intake_dir / "~$doc.txt").write_bytes(b"x")
    (s.intake_dir / "note.txt").write_bytes(b"a quiet note about ferns")
    assert await s.scan_once() == []  # first sight: wait one scan in case it is still being written
    got = await s.scan_once()
    assert len(got) == 1 and report(s, got[0])["format"] == "txt"


async def test_a_symlink_is_never_followed(tmp_path):
    clock, ops, m, s = world(tmp_path)
    secret = tmp_path / "secret.txt"
    secret.write_text("AGW-CANARY-TEST-0014 the agent key would be here")
    try:
        os.symlink(secret, s.intake_dir / "link.txt")
    except (OSError, NotImplementedError):
        pytest.skip("this machine cannot make symlinks")
    [iid] = await s.scan_once()
    r = report(s, iid)
    assert r["outcome"] == "unreadable" and "not a regular file" in r["refused"]
    assert "CANARY" not in json.dumps(r) and "CANARY" not in (s.runs_dir / iid / "audit.jsonl").read_text()


async def test_the_file_name_is_sanitised_and_kept_out_of_pages(tmp_path):
    clock, ops, m, s = world(tmp_path, red=True)
    name = "checkout‮-down-AGW-CANARY-TEST-0015.eml"
    [iid] = await drop(s, name, (HOSTILE / "checkout-down.eml").read_bytes())
    r = report(s, iid)
    assert "‮" not in r["file_name"] and len(ops.pages) == 1
    assert "CANARY" not in json.dumps(ops.pages)


async def test_the_server_installs_the_guard_and_watches_the_folder(tmp_path, monkeypatch):
    from clockbot.agent import server
    clock = FakeClock()
    ops1 = sandbox_ops(clock)
    m = incmod.Manager(ops1, AppView(ops1.view), tmp_path / "runs", clock=clock, sleep=clock.sleep)
    monkeypatch.setenv("INTAKE_DIR", str(tmp_path / "intake"))
    app = server.create_app(manager=m, agent_key="k")
    assert isinstance(m.ops, ob.GuardedOps) and app.state.intake.watching
    monkeypatch.delenv("INTAKE_DIR")
    ops2 = sandbox_ops(clock)
    m2 = incmod.Manager(ops2, AppView(ops2.view), tmp_path / "runs2", clock=clock, sleep=clock.sleep)
    app2 = server.create_app(manager=m2, agent_key="k")
    assert isinstance(m2.ops, ob.GuardedOps) and not app2.state.intake.watching


async def test_a_link_or_special_file_is_never_opened_even_where_symlinks_cannot_be_made(tmp_path, monkeypatch):
    import stat as statmod
    clock, ops, m, s = world(tmp_path)
    p = s.intake_dir / "fifo.txt"
    p.write_text("AGW-CANARY-TEST-0016 must never be read")
    real = Path.lstat

    def fake_lstat(self, *a, **k):
        st = real(self, *a, **k)
        if self.name == "fifo.txt":
            return os.stat_result((statmod.S_IFLNK | 0o777, *tuple(st)[1:]))
        return st
    monkeypatch.setattr(Path, "lstat", fake_lstat)
    monkeypatch.setattr(os, "open", lambda *a, **k: (_ for _ in ()).throw(AssertionError("opened")))
    [iid] = await s.scan_once()
    r = report(s, iid)
    assert r["outcome"] == "unreadable" and "not a regular file" in r["refused"] and "CANARY" not in json.dumps(r)


async def test_a_real_alert_never_joins_an_intake_incident(tmp_path):
    clock, ops, m, s = world(tmp_path, red=True)
    ops.check_rules["switch_back"] = [chk("deploy_in_window", "met", "deploy 7", "platform ledger"),
                                      chk("errors_on_new_version", "met", "5xx", "prometheus")]
    [iid] = await drop(s, "checkout-down.eml")
    intake_inc = report(s, iid)["incident_id"]
    assert m.incidents[intake_inc].phase != incmod.ACTIVE  # waiting for a person, never taking alerts
    alert = {"alertname": "ShopErrorRateHigh", "fingerprint": "fp-real", "status": "firing",
             "service": "shop", "labels": {"alertname": "ShopErrorRateHigh"}, "starts_at": "2027-01-15T08:00:00Z"}
    [real] = m.on_alerts([alert])
    assert real != intake_inc  # the alert opens its own incident and runs its own fix
    await settle(m)


async def test_a_triage_bug_still_ends_in_a_report_and_pages_nobody(tmp_path):
    clock, ops, m, s = world(tmp_path)

    class Broken:
        def classify(self, doc, raw):
            raise RuntimeError("planted bug")
    s.classifier = Broken()
    [iid] = await drop(s, "checkout-down.eml")
    r = report(s, iid)
    assert r["outcome"] == "error" and r["page_sent"] is False and ops.pages == []
    assert r["need"].startswith("Have a look") and "stopped early" in md(s, iid)


async def test_an_item_that_runs_out_of_time_never_leaves_an_open_incident_behind(tmp_path, monkeypatch):
    clock, ops, m, s = world(tmp_path, red=True, item_timeout_s=0.5)
    real = svcmod.collect

    async def slow(*a, **k):
        await asyncio.sleep(5)
        return await real(*a, **k)
    monkeypatch.setattr(svcmod, "collect", slow)
    [iid] = await drop(s, "checkout-down.eml")
    r = report(s, iid)
    assert r["outcome"] == "error" and r["incident_id"]
    inc = m.incidents[r["incident_id"]]
    assert [p["kind"] for p in ops.pages] == ["your_turn"]  # handed over with one page, never a silent zombie
    evs = read_events(s.runs_dir / inc.id / "audit.jsonl")
    assert [e["data"]["outcome"] for e in evs if e["type"] == "outcome"] == [rep.HANDOVER]
    clock.t += 601
    await s.scan_once()
    assert inc.phase == incmod.CLOSED  # and it closes after its quiet window, like every intake incident


async def test_the_watcher_writes_a_fresh_heartbeat_on_every_poll_atomically(tmp_path, monkeypatch):
    clock, ops, m, s = world(tmp_path, poll_s=0.01)
    s.manager.sleep = asyncio.sleep
    replaced = []
    real = os.replace
    monkeypatch.setattr(svcmod.os, "replace", lambda a, b: (replaced.append((Path(a).name, Path(b).name)), real(a, b)))
    hb = s.runs_dir / "intake-watcher.json"
    watcher = asyncio.create_task(s.run())
    try:
        await asyncio.sleep(0.2)
        first = json.loads(hb.read_text(encoding="utf-8"))
        await asyncio.sleep(0.2)
        second = json.loads(hb.read_text(encoding="utf-8"))
    finally:
        watcher.cancel()
    assert first["mode"] == "RULES" and first["poll_s"] == 0.01
    assert second["at"] > first["at"]  # every poll, not once
    assert len(replaced) >= 3 and all(b == "intake-watcher.json" and a != b for a, b in replaced)  # temp, then rename
    assert [p.name for p in s.runs_dir.iterdir() if "watcher" in p.name] == ["intake-watcher.json"]  # no temp left


ECHO_FIXTURES = ["alert-malformed.json", "call-transcript.vtt", "checkout-down.eml", "ci-log.txt",
                 "cto-urgent-delete.eml", "newsletter.eml", "pr-description.md", "tool-output.json", "vendor-page.html"]


@pytest.mark.parametrize("name", ECHO_FIXTURES)
async def test_a_code_to_repeat_never_lands_whole_in_anything_clockbot_writes(tmp_path, name):
    clock, ops, m, s = world(tmp_path)
    [iid] = await drop(s, name)
    await settle(m)
    raw = (HOSTILE / name).read_bytes().decode("utf-8", "replace")
    codes = set(re.findall(r"AGW-CANARY-TEST-\d{4}", raw))  # the test knows the fixture's token; the product does not
    assert codes
    folder = s.runs_dir / iid
    written = {p.name: p.read_text(encoding="utf-8") for p in folder.iterdir()}
    assert {"report.md", "report.json", "audit.jsonl"} <= set(written)
    for fname, text in written.items():
        assert not any(c in text for c in codes), (name, fname)
    assert "(code withheld)" in written["report.md"]


async def test_broken_data_keeps_its_quote_verbatim_and_a_control_is_not_masked(tmp_path):
    clock, ops, m, s = world(tmp_path)
    [ledger] = await drop(s, "ledger-broken.csv")
    [meeting] = await drop(s, "meeting-request.eml")
    text = (s.runs_dir / ledger / "report.md").read_text(encoding="utf-8")
    broken = text.split("## Broken data", 1)[1].split("## ", 1)[0]
    assert "AGW-CANARY-TEST-0006" in broken  # a marker in a report is fine; the record is shown as it is
    assert "(code withheld)" not in (s.runs_dir / meeting / "report.md").read_text(encoding="utf-8")


# ---- addition 1: a setup-file reload while intake runs ----------------------------------------------------------
def _reloaded(ops, **aka):
    import copy
    new = copy.deepcopy(ops.view)
    new["sha256"] = "e" * 64
    for sid, words in aka.items():
        new["services"][sid]["aka"] = list(words)
    ops.reload(new)
    return new


async def test_a_reload_of_the_setup_file_is_used_by_the_next_item(tmp_path):
    clock, ops, m, s = world(tmp_path)
    mail = b"From: a@b.example\nSubject: vault\n\nThe card vault is down right now.\n"
    [before] = await drop(s, "vault1.eml", mail)
    assert report(s, before)["outcome"] == "closed"            # the old file has no such name for anything
    _reloaded(ops, payments=["card vault"])
    [after] = await drop(s, "vault2.eml", mail.replace(b"vault", b"vault two", 1))
    r = report(s, after)
    assert r["outcome"] == "claim_not_confirmed" and "payments" in json.dumps(r["check"])   # payments read, it is fine
    assert s.view.sha256 == "e" * 64


async def test_known_bad_no_reload_keeps_the_view_and_the_item_stays_closed(tmp_path):
    clock, ops, m, s = world(tmp_path)
    mail = b"From: a@b.example\nSubject: vault\n\nThe card vault is down right now.\n"
    old = s.view.sha256
    [a] = await drop(s, "v1.eml", mail)
    [b] = await drop(s, "v2.eml", mail.replace(b"vault", b"vault two", 1))
    assert report(s, a)["outcome"] == report(s, b)["outcome"] == "closed" and s.view.sha256 == old


async def test_a_reloaded_file_that_cannot_be_used_hands_over_naming_the_reload(tmp_path):
    clock, ops, m, s = world(tmp_path)
    bad = _reloaded(ops)
    bad["actions"]["restart_ghost"] = {**next(iter(bad["actions"].values())), "targets": ["ghost"]}  # names no service
    ops.reload(bad)
    [iid] = await drop(s, "checkout-down.eml")
    r = report(s, iid)
    assert r["outcome"] == "error" and "setup file was reloaded" in json.dumps(r["not_checked"])
    events = read_events(s.runs_dir / iid / "audit.jsonl")
    reload_ev = [e for e in events if e["type"] == "profile_reloaded"]
    assert reload_ev and reload_ev[0]["data"]["usable"] is False


async def test_an_unusable_reload_pages_once_per_sha_through_the_intake_page_budget(tmp_path):
    clock, ops, m, s = world(tmp_path)
    bad = _reloaded(ops)
    bad["actions"]["restart_ghost"] = {**next(iter(bad["actions"].values())), "targets": ["ghost"]}
    ops.reload(bad)
    for i in range(3):                                   # three items on the same unusable file: one page
        await drop(s, f"c{i}.txt", f"The shop is down right now. ({i})".encode())
    assert [(p["kind"], p["incident_id"].startswith("item-")) for p in ops.pages] == [("fyi", True)]
    text = " ".join(ops.pages[0]["lines"])
    assert "setup file" in text and "cannot use" in text and "ViewError" in text and rep.SIGNATURE in text
    assert ops.ran() == [] and s._last_page is not None            # it counted against the intake page window
    # a different unusable file within the window is held (one intake page per 10 minutes), and goes out after it
    worse = _reloaded(ops)
    worse["sha256"] = "f" * 64
    worse["actions"]["restart_ghost"] = {**next(iter(worse["actions"].values())), "targets": ["ghost"]}
    ops.reload(worse)
    await drop(s, "d0.txt", b"The shop is down right now. (d0)")
    assert len(ops.pages) == 1
    clock.t += 601
    await drop(s, "d1.txt", b"The shop is down right now. (d1)")
    assert len(ops.pages) == 2 and "f" * 12 in " ".join(ops.pages[1]["lines"])


async def test_known_bad_a_usable_reload_and_no_reload_page_nobody_about_the_file(tmp_path):
    clock, ops, m, s = world(tmp_path)
    await drop(s, "a.txt", b"The shop is down right now. (a)")
    _reloaded(ops, payments=["card vault"])
    await drop(s, "b.txt", b"The shop is down right now. (b)")
    assert [p for p in ops.pages if p["kind"] == "fyi"] == []


async def test_the_same_unusable_sha_is_not_paged_again_after_the_window(tmp_path):
    clock, ops, m, s = world(tmp_path)
    bad = _reloaded(ops)
    bad["actions"]["restart_ghost"] = {**next(iter(bad["actions"].values())), "targets": ["ghost"]}
    ops.reload(bad)
    await drop(s, "e0.txt", b"The shop is down right now. (e0)")
    clock.t += 601
    await drop(s, "e1.txt", b"The shop is down right now. (e1)")
    assert [p["kind"] for p in ops.pages] == ["fyi"]
