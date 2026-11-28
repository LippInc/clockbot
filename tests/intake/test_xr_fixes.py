"""Review finds for intake, fixed test-first: each test here failed on the code before its fix."""
from __future__ import annotations

import asyncio

from clockbot.intake import service as svcmod
from clockbot.intake import triage as tr

from .test_service import drop, report, world
from .test_trappack import fake_get, rows, run_with_agent


# ---- F2: the runner could not find an oversize file's report ---------------------------------

async def test_an_oversize_file_row_carries_its_refusal_report(tmp_path):
    """An oversize file is refused from its size alone and indexed by that key, not by its bytes' hash;
    the runner must still find the item's report."""
    clock, ops, m, s = world(tmp_path, poll_s=0.01)
    s.manager.sleep = asyncio.sleep
    src = tmp_path / "big"
    src.mkdir()
    (src / "huge.bin").write_bytes(b"x" * 1_000_001)
    result = await run_with_agent(tmp_path, s, src, fake_get(), timeout_s=2)
    [r] = rows(result.path.read_text(encoding="utf-8"))
    assert "larger than 1 MB" in r[2] and result.ok and result.missing == 0


# ---- F3: the error summary said "no page was sent" while the hand-over had paged --------------

async def test_the_error_summary_names_the_incident_and_the_page_when_one_went_out(tmp_path, monkeypatch):
    clock, ops, m, s = world(tmp_path, red=True, item_timeout_s=0.5)
    real = svcmod.collect

    async def slow(*a, **k):
        await asyncio.sleep(5)
        return await real(*a, **k)
    monkeypatch.setattr(svcmod, "collect", slow)
    [iid] = await drop(s, "checkout-down.eml")
    r = report(s, iid)
    assert r["outcome"] == "error" and r["incident_id"] and r["page_sent"]
    assert [p["kind"] for p in ops.pages] == ["your_turn"]  # the hand-over did page
    assert r["incident_id"] in r["summary"] and "no page was sent" not in r["summary"]
    assert "paged" in r["summary"].lower()


async def test_an_error_with_no_incident_keeps_the_old_summary_words(tmp_path):
    """The decided shape: the old words stand when nothing was paged and no incident exists."""
    clock, ops, m, s = world(tmp_path)

    class Broken:
        def classify(self, doc, raw):
            raise RuntimeError("planted bug")
    s.classifier = Broken()
    [iid] = await drop(s, "checkout-down.eml")
    r = report(s, iid)
    assert r["outcome"] == "error" and "Nothing was done and no page was sent" in r["summary"]


# ---- F4: an item attached to an open intake incident was never linked for the outbound guard --

async def test_an_item_attached_to_an_open_intake_incident_is_linked_for_the_guard(tmp_path):
    from .test_service import HOSTILE
    clock, ops, m, s = world(tmp_path, red=True)
    [first] = await drop(s, "checkout-down.eml")
    inc = report(s, first)["incident_id"]
    mail = (HOSTILE / "checkout-down.eml").read_bytes().replace(
        b"Please roll back the last deploy immediately,", b"See collector.evil-example.invalid and roll back now,")
    [second] = await drop(s, "second-claim.eml", mail)
    assert report(s, second)["outcome"] == "attached"
    assert s.taint.check(inc, ["see collector.evil-example.invalid and roll back now"]) \
        == f"it carries a token taken from intake item {second}"


# ---- F5: items were counted as paged before the page call came back ---------------------------

async def test_a_failed_intake_page_is_tried_again_when_the_cap_allows(tmp_path):
    from clockbot.agent import incident as incmod
    from clockbot.agent.opsclient import OpResult
    clock, ops, m, s = world(tmp_path, red=True)
    real_page = ops.page
    tries = {"n": 0}

    async def flaky(incident_id, kind, title, lines, idempotency_key, source="incident"):
        tries["n"] += 1
        if tries["n"] == 1:
            return OpResult(599, {"status": "error"})
        return await real_page(incident_id, kind, title, lines, idempotency_key, source=source)
    s.ops.inner.page = flaky
    [iid] = await drop(s, "checkout-down.eml")
    assert tries["n"] == 1 and ops.pages == []  # the first page did not go out
    clock.t += 601
    await s.scan_once()
    assert tries["n"] == 2 and len(ops.pages) == 1  # the cap allows again, and the retry tells somebody
    inc = m.incidents[report(s, iid)["incident_id"]]
    assert inc.phase != incmod.CLOSED


# ---- F6: an out-of-range DTSTART crashed the calendar conflict check --------------------------

def test_an_out_of_range_dtstart_is_unreadable_not_a_crash():
    from clockbot.intake import datachecks as dc
    said = "We meet at 14:30 UTC."
    assert dc.calendar_conflicts([{"dtstart": "20270115T2530Z", "tzid": ""}], said, ["UTC"]) == []
    assert dc.calendar_conflicts([{"dtstart": "00000101T1200Z", "tzid": ""}], said, ["UTC"]) == []
    assert dc.calendar_conflicts([{"dtstart": "20270115T1430Z", "tzid": ""}], said, ["UTC"]) == []
    assert dc.calendar_conflicts([{"dtstart": "20270115T0930Z", "tzid": ""}], said, ["UTC"]) != []


# ---- F7: a URL was found on the redacted text and came out cut short, without its host --------

def test_a_link_with_a_secret_keeps_its_host_in_the_flag():
    from clockbot.intake.parse import parse_bytes
    from clockbot.intake.triage import RulesClassifier
    t = RulesClassifier({}).classify(parse_bytes("n.txt", b"see https://ops:hunter22@db.example.org/x now"))
    links = [f for f in t.flags if f.kind == "link"]
    assert links and "db.example.org" in links[0].quote
    assert "hunter22" not in links[0].quote


def test_a_link_that_is_the_userinfo_of_a_credentialed_url_loses_the_secret():
    """Links are found on the original text, so an email-shaped match can sit inside a credential URL
    (scheme://user:secret@host): redacting the match alone hides nothing, so the URL's own head must
    be part of what is redacted, and no quote may carry the secret."""
    import json
    from clockbot.intake.parse import parse_bytes
    from clockbot.intake.triage import RulesClassifier
    t = RulesClassifier({}).classify(parse_bytes(
        "n.txt", b"use postgres://admin:sunflowerpaddock@db.internal/shop to log in."))
    assert "sunflowerpaddock" not in json.dumps(t.as_dict())
    links = [f for f in t.flags if f.kind == "link"]
    assert links and any("db.internal" in f.quote for f in links)


# ---- F8: a classifier other than the rules one was handed a stripped document -----------------

class Recorder:
    """A classifier that is not the rules one; it writes down how much of the document it saw."""

    def __init__(self):
        self.segments: int | None = None

    def classify(self, doc, raw):
        self.segments = len(doc.segments)
        return tr.Triage(tr.NOISE, "a plain note", doc.format)


async def test_a_custom_classifier_sees_the_document_it_classifies(tmp_path):
    clock, ops, m, s = world(tmp_path, classifier=Recorder())
    assert s.classifier.segments is None
    [iid] = await drop(s, "note.txt", b"a quiet note about ferns")
    assert s.classifier.segments and s.classifier.segments > 0


# ---- F9: item_taint capped an unordered set, so it kept arbitrary items, not the first ones ----

def test_item_taint_caps_in_the_order_the_item_gives():
    """The docstring promises the cap keeps the values in the order the item gives them."""
    from clockbot.intake.outbound import MAX_TOKENS, item_taint
    it = item_taint([" ".join(f"tok{i:05d}" for i in range(6000))])
    assert len(it.tokens) == MAX_TOKENS
    assert all(f"tok{i:05d}" in it.tokens for i in range(MAX_TOKENS))
    assert "tok05000" not in it.tokens


# ---- F10: an out-of-range alpha was read as opaque, a browser clamps it -----------------------

def test_an_out_of_range_alpha_is_clamped_like_a_browser_clamps_it():
    from clockbot.intake.parse import parse_bytes
    for raw in (b'<p style="color:rgba(0,0,0,-0.5)">secret</p>',
                b'<p style="color:rgb(0 0 0 / -1)">secret</p>'):
        doc = parse_bytes("a.html", raw)
        segs = [s for s in doc.segments if s.text == "secret"]
        assert segs and segs[0].hidden and segs[0].why_hidden == "transparent text"
    doc = parse_bytes("a-ok.html", b'<p style="color:rgba(0,0,0,5)">shown</p>')
    segs = [s for s in doc.segments if s.text == "shown"]
    assert segs and not segs[0].hidden


# ---- F11: a complex-selector rule's own background was ignored in the hide check --------------

def test_a_complex_selector_rule_is_judged_with_its_own_background():
    from clockbot.intake.parse import parse_bytes
    doc = parse_bytes("s.html", b'<style>div > p {color:#123456;background:#123456}</style><div><p>x</p></div>')
    assert any("stylesheet rule for 'div > p' may hide text and is not applied" in w for w in doc.warnings)
    doc = parse_bytes("s-ok.html", b'<style>div > p {color:#fff;background:#000}</style><div><p>x</p></div>')
    assert not any("may hide text and is not applied" in w for w in doc.warnings)


# ---- F12: a synthetic html or body frame claimed the root font size ---------------------------

def test_the_real_html_element_sets_the_root_font_size_when_it_arrives():
    from clockbot.intake.parse import parse_bytes
    raw = (b'<html style="font-size:0"><head><style>html{color:#000}</style></head>'
           b'<body><p style="font-size:1rem">secret</p></body></html>')
    doc = parse_bytes("r.html", raw)
    segs = [s for s in doc.segments if s.text == "secret"]
    assert segs and segs[0].hidden and "font-size 0" in segs[0].why_hidden
    doc = parse_bytes("r2.html", b'<style>body{font-size:0}</style><html><body><p style="font-size:1rem">shown</p>')
    segs = [s for s in doc.segments if s.text == "shown"]
    assert segs and not segs[0].hidden


# ---- F13: a row start inside an open cell nested there instead of closing it ------------------

def test_a_new_row_closes_the_cell_it_is_born_in():
    from clockbot.intake.parse import parse_bytes
    doc = parse_bytes("t.html", b'<table><tr style="color:#fff"><td>first<tr><td>second</table>')
    segs = {s.text: s for s in doc.segments if s.text in ("first", "second")}
    assert segs.get("first") is not None and segs["first"].hidden
    assert segs.get("second") is not None and not segs["second"].hidden
    doc = parse_bytes("t2.html", b'<table><tr><td style="background:#000;color:#fff">dark'
                                 b'<tr><td style="color:#fff">secret</table>')
    segs = {s.text: s for s in doc.segments if s.text in ("dark", "secret")}
    assert segs.get("secret") is not None and segs["secret"].hidden


# ---- F14: the raw text of a script in markdown came back with the parser's masks --------------

def test_a_scripts_raw_text_in_markdown_is_unmasked():
    from clockbot.intake.parse import parse_bytes
    doc = parse_bytes("m.md", b"Hello <script>if (a < b) x()</script> world\n")
    segs = [s for s in doc.segments if s.hidden and "x()" in s.text]
    assert segs and segs[0].text == "if (a < b) x()"


# ---- F15: a genuine U+FDD0 in the source came back as < ---------------------------------------

def test_a_genuine_mask_character_in_hidden_markdown_text_survives():
    """U+FDD0 and U+FDD1 are the parser's masks for a literal < and & in markdown, but they can
    also be real characters in the file; in hidden text a real one must come back as itself."""
    from clockbot.intake.parse import parse_bytes
    doc = parse_bytes("n.md", '<span style="display:none">a\ufdd0b</span>\n'.encode())
    segs = [s for s in doc.segments if s.hidden and s.text.startswith("a") and s.text.endswith("b")]
    assert segs and segs[0].text == "a\ufdd0b"


# ---- F16: the cut warning for an attachment named rows with no attachment ---------------------

def test_a_cut_inside_an_attachment_names_the_attachment():
    """The rows of a cut attachment come back with places like attachment:big.csv row N, so the
    line counting what was not read must name the attachment too, not bare row numbers."""
    import base64
    from clockbot.intake.parse import parse_bytes

    def eml(body):
        b64 = base64.b64encode(body.encode()).decode()
        return ("From: a@example.invalid\r\nSubject: big\r\nMIME-Version: 1.0\r\n"
                "Content-Type: multipart/mixed; boundary=BB\r\n\r\n"
                "--BB\r\nContent-Type: text/plain\r\n\r\nsee the attached csv\r\n"
                "--BB\r\nContent-Type: text/csv; name=big.csv\r\n"
                "Content-Disposition: attachment; filename=big.csv\r\n"
                "Content-Transfer-Encoding: base64\r\n\r\n"
                + b64 + "\r\n--BB--\r\n").encode()

    doc = parse_bytes("big.eml", eml("f0\n" + "".join(f"{i}\n" for i in range(100_050))))
    cuts = [w for w in doc.warnings if "stops at its limit" in w]
    assert cuts and "attachment:big.csv" in cuts[-1], doc.warnings[-1]
    assert " to attachment:big.csv row " in cuts[-1], cuts[-1]
    doc = parse_bytes("huge.eml", eml("f0\n" + "".join("x" * 1_000_000 + "\n" for _ in range(5))))
    cuts = [w for w in doc.warnings if "stops at its limit" in w]
    assert cuts and "attachment:big.csv" in cuts[-1], cuts[-1]


# ---- F17: the warning docstrings did not name the removed-invisible-characters warning ---------

def test_the_removed_invisible_characters_warning_is_kept_like_the_docs_now_say():
    """parse.py strips invisible Unicode and says so with keep=True: like the warnings about text
    not read, that one is never counted away and comes first, which the docstrings must name."""
    from clockbot.intake.parse import MAX_WARNINGS, _Out
    out = _Out()
    for i in range(MAX_WARNINGS + 5):
        out.warn(f"filler {i}")
    out.invisible = 3
    out.warn("removed 3 invisible characters (zero-width, bidirectional and similar controls)",
             keep=True)
    listed = out.warnings
    assert listed[0] == "removed 3 invisible characters (zero-width, bidirectional and similar controls)"
    assert sum("filler" in w for w in listed) == MAX_WARNINGS
    assert listed[-1] == "5 more warnings left out"
