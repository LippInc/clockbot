"""Lane A's shared test rig (critic M1): what other lanes' tests import from lane A instead of from each other's test
modules. Every helper runs on the app view (profile mode).

  * `live(tmp_path, script, ...)`: the real Manager in LIVE mode on the canned model gateway and the profile-mode
    ops stand-in, serving the sandbox view (or `view=` another one), every impact line holding.
  * `rules(tmp_path, ...)`: the same in RULES mode.
  * `bundle()`: a small evidence bundle in the part-7 shape (reading lines with `text`, `kinds`, `reading`).
  * `h(...)`: a hypothesis as the model records it.
"""
from __future__ import annotations

from clockbot.agent import incident as incmod
from clockbot.agent.appview import AppView
from clockbot.agent.collector import OK, TRUSTED, UNTRUSTED, Bundle

from .fakemodel import gateway
from .fakeops import ProfileOps, ViewClock


def _manager(tmp_path, ops, mode, model=None, **limits):
    lim = incmod.Limits(**{"settle_s": 1, "handover_settle_s": 0, "repeat_page_s": 0, **limits})
    return incmod.Manager(ops, AppView(ops.view), tmp_path, clock=ops.clock, sleep=ops.clock.sleep, limits=lim,
                          mode=mode, model=model)


def live(tmp_path, script, caps=None, settings=None, view="sandbox", **limits):
    clock = ViewClock()
    ops = ProfileOps(view, clock)
    kw = {k: v for k, v in (("caps", caps), ("settings", settings)) if v is not None}
    gw = gateway(tmp_path, script, clock, **kw)
    return clock, ops, _manager(tmp_path, ops, "LIVE", gw, **limits)


def rules(tmp_path, view="sandbox", mode="RULES", **limits):
    clock = ViewClock()
    ops = ProfileOps(view, clock)
    return clock, ops, _manager(tmp_path, ops, mode, **limits)


def reading_item(b: Bundle, source: str, service: str, lines: list[tuple[str, object, str]]):
    rows = [{"text": f"{r} {v}", "kinds": [k], "reading": r} for r, v, k in lines]
    return b.add(source, service, TRUSTED, OK, {"lines": rows, "service": service}, "\n".join(x["text"] for x in rows))


def bundle() -> Bundle:
    b = Bundle()
    reading_item(b, "metrics", "shop", [("shop.error_ratio_5xx", 0.41, "promql"), ("shop.request_rate", 9, "promql")])  # E1
    reading_item(b, "runtime", "shop-green", [("shop-green.running", 1, "runtime"),
                                              ("shop-green.memory_ratio", 0.41, "runtime")])                          # E2
    b.add("logs", "shop-green", UNTRUSTED, OK, [], "12:00:01 error msg=Database is DOWN")                           # E3
    b.add("metrics", "shop", TRUSTED, "failed", {"lines": []}, "metrics readings of shop: not available")           # E4
    reading_item(b, "probe", "payments", [("payments.up", 1, "probe")])                                              # E5
    return b


def h(label="CONFIRMED", cits=(), ruled_out=False, rests_on=(), hid="H1"):
    return {"id": hid, "text": "t", "confidence": 0.5, "label": label, "ruled_out": ruled_out,
            "citations": [{"eid": e, "quote": q} for e, q in cits], "rests_on": list(rests_on)}
