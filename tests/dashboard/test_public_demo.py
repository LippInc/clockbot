"""Public demo mode in the dashboard: PUBLIC_DEMO=1 flag, 403s on writes, and page banner/control hiding."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest

from clockbot.dashboard.app import create_app

from .test_dashboard import AGENT, OPS, Upstream, W

STATIC = Path(__file__).resolve().parents[2] / "clockbot" / "dashboard" / "static"


def _client(up: Upstream, **kw):
    app = create_app(http=httpx.AsyncClient(transport=httpx.MockTransport(up.handle)), ops_url=OPS, agent_url=AGENT, **kw)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://dash")


async def test_public_demo_unset_leaves_config_and_writes_unchanged(monkeypatch):
    monkeypatch.delenv("PUBLIC_DEMO", raising=False)
    up = Upstream()
    c = _client(up)
    cfg = (await c.get("/api/config")).json()
    assert "public_demo" not in cfg
    assert (await c.post("/api/kill", headers=W)).status_code == 200
    assert (await c.post("/api/approvals/ap-0123abcd/decide", json={"decision": "approve"},
                          headers={**W, "x-approval-token": "right"})).status_code == 200
    assert (await c.post("/api/unlock", headers={**W, "x-approval-token": "right"})).status_code == 200
    assert len(up.calls) > 0


async def test_public_demo_env_sets_flag_and_blocks_all_three_writes(monkeypatch):
    monkeypatch.setenv("PUBLIC_DEMO", "1")
    up = Upstream()
    c = _client(up)
    cfg = (await c.get("/api/config")).json()
    assert cfg["public_demo"] is True
    up.calls.clear()

    for route, kw in (
        ("/api/kill", {"headers": W}),
        ("/api/approvals/ap-0123abcd/decide", {"json": {"decision": "approve"}, "headers": {**W, "x-approval-token": "right"}}),
        ("/api/unlock", {"headers": {**W, "x-approval-token": "right"}}),
    ):
        r = await c.post(route, **kw)
        assert r.status_code == 403
        body = r.json()
        assert isinstance(body.get("detail"), str) and body["detail"]
    assert up.calls == []  # none of the blocked writes reached opsapi or agent


async def test_public_demo_reads_still_work(monkeypatch):
    monkeypatch.setenv("PUBLIC_DEMO", "1")
    up = Upstream()
    c = _client(up)
    assert (await c.get("/health")).status_code == 200
    assert (await c.get("/api/status")).status_code == 200
    assert (await c.get("/api/incidents")).status_code == 200
    assert (await c.get("/api/stream")).status_code == 200


def _run_dashboard_dom(config_payload: dict | None, wait_config: bool = False, world: dict | None = None,
                       script: list | None = None, session: dict | None = None) -> dict:
    """Execute static/index.html + static/app.js in Node vm and inspect rendered DOM state.

    `world` serves realistic payloads (ops /api/status, /api/incidents list + per-id details, chaos
    scenarios/status, the POST /break answer, the grader's card). `script` drives steps
    ({click}, {emit}, {wait}, {snap}) and returns {name: snapshot, ..., final: snapshot};
    without it a single flat snapshot comes back (as before).
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    harness_js = r"""
const fs = require("fs");
const vm = require("vm");
const path = require("path");

const staticDir = process.argv[1];
let mode = null; // { configPayload, waitConfig, world, script } — read from stdin (argv breaches the Win32 command-line length limit)
let modeResolve = null;
const modeReady = new Promise((res) => { modeResolve = res; });

class El {
  constructor(tag) {
    this.tagName = String(tag).toUpperCase();
    this.id = "";
    this._classes = new Set();
    this._attrs = new Map();
    this.childNodes = [];
    this.parentNode = null;
    this.hidden = false;
    this.disabled = false;
    this.value = "";
    this._text = "";
    this.title = "";
    this.role = "";
    this.style = { setProperty(k, v) { this[k] = v; } };
    this.scrollTop = 0;
    this.scrollHeight = 0;
    this.clientHeight = 100;
    this._listeners = new Map();
  }
  get className() { return [...this._classes].join(" "); }
  set className(v) {
    this._classes = new Set(String(v || "").split(/\s+/).filter(Boolean));
    this._attrs.set("class", this.className);
  }
  get classList() {
    const self = this;
    return {
      add(...xs) { for (const x of xs) if (x) self._classes.add(x); },
      remove(...xs) { for (const x of xs) self._classes.delete(x); },
      toggle(x, force) {
        const on = force === undefined ? !self._classes.has(x) : !!force;
        if (on) self._classes.add(x); else self._classes.delete(x);
        return on;
      },
      contains(x) { return self._classes.has(x); },
    };
  }
  get children() { return this.childNodes.filter((n) => n instanceof El); }
  get firstChild() { return this.childNodes[0] || null; }
  get nextSibling() {
    if (!this.parentNode) return null;
    const sibs = this.parentNode.childNodes;
    const idx = sibs.indexOf(this);
    return idx >= 0 && idx + 1 < sibs.length ? sibs[idx + 1] : null;
  }
  get textContent() {
    if (this.childNodes.length === 0) return this._text;
    return this.childNodes.map((n) => (n instanceof El ? n.textContent : String(n))).join("");
  }
  set textContent(v) { this.childNodes = []; this._text = v == null ? "" : String(v); }
  setAttribute(k, v) {
    const val = String(v);
    this._attrs.set(k, val);
    if (k === "id") this.id = val;
    else if (k === "class") this.className = val;
    else if (k === "hidden") this.hidden = true;
    else if (k === "disabled") this.disabled = true;
  }
  getAttribute(k) { return this._attrs.has(k) ? this._attrs.get(k) : null; }
  removeAttribute(k) {
    this._attrs.delete(k);
    if (k === "hidden") this.hidden = false;
    if (k === "disabled") this.disabled = false;
  }
  addEventListener(ev, fn) {
    if (!this._listeners.has(ev)) this._listeners.set(ev, []);
    this._listeners.get(ev).push(fn);
  }
  append(...kids) {
    for (const k of kids) {
      if (k === null || k === undefined) continue;
      if (k instanceof El) {
        if (k.parentNode) k.remove();
        k.parentNode = this;
        this.childNodes.push(k);
      } else {
        this.childNodes.push(String(k));
      }
    }
  }
  prepend(...kids) {
    const norm = [];
    for (const k of kids) {
      if (k === null || k === undefined) continue;
      if (k instanceof El) {
        if (k.parentNode) k.remove();
        k.parentNode = this;
        norm.push(k);
      } else {
        norm.push(String(k));
      }
    }
    this.childNodes.unshift(...norm);
  }
  replaceChildren(...kids) {
    for (const c of this.childNodes) if (c instanceof El) c.parentNode = null;
    this.childNodes = [];
    this._text = "";
    this.append(...kids);
  }
  insertBefore(node, ref) {
    if (node.parentNode) node.remove();
    node.parentNode = this;
    const idx = ref ? this.childNodes.indexOf(ref) : -1;
    if (idx < 0) this.childNodes.push(node);
    else this.childNodes.splice(idx, 0, node);
  }
  insertAdjacentElement(pos, el) {
    if (pos === "afterend" && this.parentNode) {
      this.parentNode.insertBefore(el, this.nextSibling);
    }
    return el;
  }
  remove() {
    if (!this.parentNode) return;
    const idx = this.parentNode.childNodes.indexOf(this);
    if (idx >= 0) this.parentNode.childNodes.splice(idx, 1);
    this.parentNode = null;
  }
  focus() {}
  scrollTo() {}
  contains(node) {
    if (node === this) return true;
    for (const c of this.children) if (c.contains(node)) return true;
    return false;
  }
  _matchesSimple(sel) {
    const s = sel.trim();
    if (!s) return false;
    const parts = s.split(/(?=[.#])/);
    for (const p of parts) {
      if (!p) continue;
      if (p.startsWith("#")) { if (this.id !== p.slice(1)) return false; }
      else if (p.startsWith(".")) { if (!this._classes.has(p.slice(1))) return false; }
      else { if (this.tagName !== p.toUpperCase()) return false; }
    }
    return true;
  }
  _matchesChain(sel) {
    const segs = sel.trim().split(/\s+/).filter(Boolean);
    if (!segs.length || !this._matchesSimple(segs[segs.length - 1])) return false;
    let cur = this.parentNode;
    for (let i = segs.length - 2; i >= 0; i--) {
      while (cur && !cur._matchesSimple(segs[i])) cur = cur.parentNode;
      if (!cur) return false;
      cur = cur.parentNode;
    }
    return true;
  }
  matches(sel) {
    return sel.split(",").some((part) => this._matchesChain(part));
  }
  querySelectorAll(sel) {
    const out = [];
    const walk = (n) => {
      for (const c of n.children) {
        if (c.matches(sel)) out.push(c);
        walk(c);
      }
    };
    walk(this);
    return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}

const VOID = new Set(["meta", "link", "img", "input", "br", "hr"]);
function parseHtml(html) {
  const root = new El("document");
  const stack = [root];
  const tokRe = /<\/?([a-zA-Z0-9-]+)([^>]*)>|([^<]+)/g;
  let m;
  while ((m = tokRe.exec(html)) !== null) {
    if (m[3] !== undefined) {
      const t = m[3];
      if (t.trim()) stack[stack.length - 1].childNodes.push(t);
      continue;
    }
    const raw = m[0];
    const tag = m[1].toLowerCase();
    if (raw.startsWith("</")) {
      while (stack.length > 1 && stack[stack.length - 1].tagName !== tag.toUpperCase()) stack.pop();
      if (stack.length > 1) stack.pop();
      continue;
    }
    const el = new El(tag);
    const attrStr = m[2] || "";
    const attrRe = /([a-zA-Z0-9_-]+)(?:\s*=\s*"([^"]*)")?/g;
    let am;
    while ((am = attrRe.exec(attrStr)) !== null) {
      el.setAttribute(am[1], am[2] !== undefined ? am[2] : "");
    }
    stack[stack.length - 1].append(el);
    if (!VOID.has(tag) && !raw.endsWith("/>")) stack.push(el);
  }
  return root;
}

const html = fs.readFileSync(path.join(staticDir, "index.html"), "utf8");
const root = parseHtml(html);
const body = root.querySelector("body");

let pendingConfigResolve = null;
const pendingTimers = [];
const documentObj = {
  readyState: "complete",
  body,
  addEventListener() {},
  createElement(tag) { return new El(tag); },
  createElementNS(_ns, tag) { return new El(tag); },
  getElementById(id) { return root.querySelector("#" + id); },
  querySelector(sel) { return root.querySelector(sel); },
  querySelectorAll(sel) { return root.querySelectorAll(sel); },
};

const statusPayload = {
  summary: { app: "shop", at: 1000, signals: [], switches: {}, resolved: {} },
  approvals: [{ id: "ap-0123abcd", op: "restart", params: { service: "web" }, created_at: 990 }],
  state: { lockdown: { locked: false } },
  agent: { ok: true, mode: "RULES" },
  pages: [],
  errors: {},
  headline: { quiet: false, text: "Needs a look", reasons: [] },
};

let esInst = null;
const windowObj = {
  document: documentObj,
  Node: El,
  AbortController: class { constructor() { this.signal = {}; } abort() {} },
  EventSource: class {
    constructor() { esInst = this; this._ls = new Map(); }
    addEventListener(ev, fn) { if (!this._ls.has(ev)) this._ls.set(ev, []); this._ls.get(ev).push(fn); }
    close() {}
  },
  IntersectionObserver: class { observe() {} unobserve() {} },
  matchMedia: () => ({ matches: true }),
  setTimeout(fn, ms) { pendingTimers.push([fn, ms]); return pendingTimers.length; },
  clearTimeout() {},
  setInterval() { return 1; },
  fetch(url, opts) {
    return modeReady.then(() => windowObj._fetchImpl(url, opts));
  },
  _fetchImpl(url, opts) {
    const u = String(url);
    const method = String((opts && opts.method) || "GET").toUpperCase();
    const world = mode.world || null;
    const jsonResp = (obj, ok = true, status = 200) => Promise.resolve({ ok, status, json: () => Promise.resolve(obj) });
    if (u.startsWith("/api/config")) {
      if (mode.waitConfig) {
        return new Promise((resolve) => { pendingConfigResolve = () => resolve(jsonResp(mode.configPayload)); });
      }
      return jsonResp(mode.configPayload);
    }
    if (u.startsWith("/api/status")) {
      statusCalls += 1;   // a world can make the dashboard API stop answering after N good polls
      if (world && typeof world.status_fail_after === "number" && statusCalls > world.status_fail_after) return jsonResp({ detail: "down" }, false, 503);
      return jsonResp(world && world.status ? world.status : statusPayload);
    }
    if (u.startsWith("/api/incidents/")) {
      const id = decodeURIComponent(u.slice("/api/incidents/".length));
      const d = world && world.details ? world.details[id] : null;
      return d ? jsonResp(d) : jsonResp({ detail: "unknown incident" }, false, 404);
    }
    if (u.startsWith("/api/incidents")) {
      return jsonResp(world && world.incidents ? { mode: "LIVE", incidents: world.incidents } : { mode: "RULES", incidents: [] });
    }
    const chaos = mode.configPayload && mode.configPayload.chaos_url ? String(mode.configPayload.chaos_url).replace(/\/+$/, "") : null;
    const card = mode.configPayload && mode.configPayload.card_url ? String(mode.configPayload.card_url).replace(/\/+$/, "") : null;
    if (chaos && u.startsWith(chaos + "/")) {
      const p = u.slice(chaos.length);
      if (p === "/scenarios") {
        return jsonResp(world && world.scenarios ? world.scenarios : { scenarios: [{ name: "bad-deploy", title: "Bad deploy" }] });
      }
      if (p === "/status") return jsonResp(world && world.chaosStatus ? world.chaosStatus : { active_run: null });
      if (p.startsWith("/break/") && method === "POST") {
        if (world && world.break) return jsonResp(world.break);
        return jsonResp({ detail: "no such route" }, false, 404);
      }
      if (p === "/surprise" && method === "POST") {
        if (world && world.surprise) return jsonResp(world.surprise);
        return jsonResp({ detail: "no such route" }, false, 404);
      }
      if (p.startsWith("/reveal/") && method === "GET") {
        if (world && world.reveal) return jsonResp(world.reveal);
        return jsonResp({ detail: "no hidden fault" }, false, 404);
      }
      return jsonResp({ detail: "no such route" }, false, 404);
    }
    if (card && u.startsWith(card + "/")) {
      const p = u.slice(card.length);
      if (p === "/card") {
        cardCalls += 1;  // a world may say the card service dies after N answers (world.cardsFailAfter)
        if (world && typeof world.cardsFailAfter === "number" && cardCalls > world.cardsFailAfter) return jsonResp({ detail: "down" }, false, 503);
        return jsonResp(world && world.cards ? world.cards : { cards: [] });
      }
      return jsonResp({ detail: "no such route" }, false, 404);
    }
    return jsonResp({});
  },
};
let cardCalls = 0;
let statusCalls = 0;
let sessionData = null;  // seeded from mode.session on first use (mode arrives on stdin after this script starts)
const sess = () => (sessionData = sessionData || new Map(Object.entries((mode && mode.session) || {})));
windowObj.sessionStorage = {
  getItem(k) { return sess().has(k) ? sess().get(k) : null; },
  setItem(k, v) { sess().set(k, String(v)); },
  removeItem(k) { sess().delete(k); },
};
Object.assign(windowObj, { window: windowObj, Date, Math, JSON, Number, String, Array, Object, Set, Map, RegExp, Error, Promise, encodeURIComponent, isFinite });

const js = fs.readFileSync(path.join(staticDir, "app.js"), "utf8");
vm.runInNewContext(js, windowObj, { filename: "app.js" });

function snapshot() {
  const visibleBtns = root.querySelectorAll(".ap-actions button").filter((b) => !b.hidden && !b.disabled).map((b) => b.textContent);
  const elHidden = (sel) => { const e = root.querySelector(sel); return e ? !!e.hidden : null; };
  const kill = root.querySelector("#kill");
  const unlock = root.querySelector("#unlock");
  const banner = root.querySelector("#public-banner");
  const brk = root.querySelector("#break");
  const legs = root.querySelectorAll(".leg");
  const honest = root.querySelector("#relay-honest");
  const honestLink = honest ? honest.querySelector("a") : null;
  const txt = (sel) => { const e = root.querySelector(sel); return e ? e.textContent : null; };
  const apTile = root.querySelector("#ap-tile");
  const inLeg = (i, sel) => { const l = legs[i]; const e = root.querySelector(sel); return l && e ? l.contains(e) : null; };
  return {
    isPublicClass: body.classList.contains("is-public"),
    bodyRelay: body.classList.contains("relay"),
    bodyPage: body.getAttribute("data-page"),
    bannerText: banner ? banner.textContent : null,
    killboxHidden: elHidden(".killbox"),
    lockFormHidden: elHidden(".lock-form"),
    apTokenHidden: elHidden(".ap-token"),
    killDisabled: kill ? !!kill.disabled : null,
    unlockDisabled: unlock ? !!unlock.disabled : null,
    breakHidden: brk ? !!brk.hidden : null,
    apCardCount: root.querySelectorAll(".ap-card").length,
    apDecisionButtons: visibleBtns,
    hasRelay: !!root.querySelector("#relay"),
    legCount: legs.length,
    legTitles: legs.map((l) => { const t = l.querySelector(".leg-t"); return t ? t.textContent : null; }),
    legClasses: legs.map((l) => l.className),
    honestText: honest ? honest.textContent : null,
    honestHref: honestLink ? honestLink.getAttribute("href") : null,
    barTime: txt(".bar-t"),
    litCells: root.querySelectorAll(".cells i.is-lit").length,
    nowCells: root.querySelectorAll(".cells i.is-now").length,
    okCells: root.querySelectorAll(".cells i.is-ok").length,
    faultCount: root.querySelectorAll("#break button.brk").length,
    faultTitles: root.querySelectorAll("#break .brk-t").map((e) => e.textContent),
    breakNote: txt("#break-note"),
    breakMsg: txt("#break-msg"),
    receiptText: txt(".receipt"),
    lastRunLine: txt(".last-run"),
    botWaitText: txt(".bot-wait"),
    doneLine: txt(".bot-done-txt"),
    graderWord: txt(".vc-word"),
    graderLine: txt(".vc-line"),
    cardTitle: txt(".vc-what b"),
    cardClass: (() => { const c = root.querySelector(".card"); return c ? c.className : null; })(),
    botCauseText: txt(".bot-cause"),
    botRevealText: txt(".bot-reveal"),
    botRevealHidden: elHidden(".bot-reveal"),
    ruledOutText: txt(".think-why.dim"),
    ruledOutUntrusted: root.querySelectorAll(".think-why.dim .untrusted-text").map((e) => e.textContent),
    breakDisabled: (() => { const b = root.querySelector("#break button.brk"); return b ? !!b.disabled : null; })(),
    surpriseBtn: (() => { const b = root.querySelector("#surprise-btn"); return b ? { hidden: !!b.hidden, disabled: !!b.disabled } : null; })(),
    custText: txt(".cust"),
    custHidden: elHidden(".cust"),
    pagesOpen: (() => { const t = root.querySelector("#pages-tile"); return t ? !!t.open : null; })(),
    timelineRows: (() => {
      const tl = root.querySelector("#timeline");
      return tl ? tl.children.filter((c) => c.tagName === "LI").length : 0;
    })(),
    apTileOpen: apTile ? !!apTile.open : null,
    timelineInBot: inLeg(1, "#timeline"),
    cardInGrd: inLeg(2, "#card"),
    breakInYou: inLeg(0, "#break"),
    youText: legs[0] ? legs[0].textContent : null,
    botText: legs[1] ? legs[1].textContent : null,
    grdText: legs[2] ? legs[2].textContent : null,
    legendText: txt(".grd-legend"),
    custHead: txt(".cust-t"),
    againHidden: elHidden("#relay-again"),
    pickOwn: (() => { const p = brk && brk.parentNode; return p ? { tag: p.tagName.toLowerCase(), cls: p.className, open: !!p.open,
      summary: (p.querySelector("summary") || {}).textContent || null } : null; })(),
    sessionSurprise: sess().has("clockbot.surprise") ? sess().get("clockbot.surprise") : null,
    // design A's guided page: the break panel's now line, the store side, the steps, the footer
    bodyGuide: body.classList.contains("guide"),
    bodyResetting: body.classList.contains("is-resetting"),
    nowH: txt("#now-h"),
    nowSub: txt("#now-sub"),
    stepClasses: root.querySelectorAll(".now-steps li").map((li) => li.className),
    goText: txt("#surprise-btn .go-t"),
    storeTone: (() => { const e = root.querySelector("#store"); return e ? e.getAttribute("data-tone") : null; })(),
    storeWord: txt("#store-word"),
    storeSub: txt("#store-sub"),
    clockCap: txt("#clock .cap"),
    dialTime: txt("#dc-time"),
    dialSub: txt("#dc-sub"),
    pagesText: txt("#pages"),
    healthTone: (() => { const e = root.querySelector("#health"); return e ? e.getAttribute("data-tone") : null; })(),
    tapeBad: root.querySelectorAll(".tape i.t-bad").length,
    chipLabels: root.querySelectorAll("#chips .chip-label").map((e) => e.textContent),
    logMore: txt("#log-more"),
    footText: txt(".guide-foot"),
    footHref: (() => { const a = root.querySelector(".guide-foot a"); return a ? a.getAttribute("href") : null; })(),
    gridFirst: (() => { const g = root.querySelector(".grid"); const c = g && g.children[0]; return c ? c.id : null; })(),
    faultsInDisclosure: (() => { const g = root.querySelector("#break-grid"); const p = g && g.parentNode; return p ? p.tagName.toLowerCase() : null; })(),
  };
}

async function drain(rounds) {
  for (let i = 0; i < rounds; i++) {
    const batch = pendingTimers.splice(0, pendingTimers.length);
    for (const [fn] of batch) {
      try { const p = fn(); if (p && typeof p.catch === "function") p.catch(() => {}); } catch (err) {}
    }
    await new Promise((r) => setTimeout(r, 0));
    for (let k = 0; k < 4; k++) await Promise.resolve();
  }
}
function clickEl(sel) {
  const el = root.querySelector(sel);
  if (!el) throw new Error("no element for " + sel);
  const ls = (el._listeners.get("click") || []).slice();
  if (!ls.length) throw new Error("no click listener on " + sel);
  for (const fn of ls) fn({ preventDefault() {}, stopPropagation() {}, target: el, currentTarget: el });
}
function emitEv(ev, data) {
  const ls = (esInst && esInst._ls.get(ev)) || [];
  if (!ls.length) throw new Error("no listener for " + ev);
  for (const fn of ls) fn({ data: JSON.stringify(data) });
}
async function main() {
  const snaps = {};
  try {
    await drain(4);
    if (mode.script && mode.script.length) {
      for (const step of mode.script) {
        if (step.click) { clickEl(step.click); await drain(step.drain || 8); }
        else if (step.emit) { emitEv(step.emit.event, step.emit.data); await drain(step.drain || 4); }
        else if (step.wait) { await drain(step.wait); }
        else if (step.snap) { snaps[step.snap] = snapshot(); }
      }
      snaps.final = snapshot();
    } else {
      for (let i = 0; i < 8; i++) await Promise.resolve();
      Object.assign(snaps, snapshot());
    }
  } catch (err) {
    snaps.error = String((err && err.stack) || err);
  }
  process.stdout.write(JSON.stringify(snaps));
}
let stdinBuf = "";
process.stdin.setEncoding("utf8");
process.stdin.on("data", (d) => { stdinBuf += d; });
process.stdin.on("end", () => { mode = JSON.parse(stdinBuf); modeResolve(); main(); });
"""
    payload = json.dumps({"configPayload": config_payload, "waitConfig": wait_config,
                          "world": world, "script": script, "session": session})
    r = subprocess.run(
        [node, "-e", harness_js, os.environ.get("CLOCKBOT_STATIC_DIR") or str(STATIC)],  # a copy, to show a test RED on old code
        input=payload, capture_output=True, text=True, timeout=30,
    )
    assert r.returncode == 0, f"node failed:\n{r.stderr}"
    out = json.loads(r.stdout)
    if isinstance(out, dict) and out.get("error"):
        raise AssertionError(f"node harness error:\n{out['error']}")
    return out


def test_public_demo_static_banner_and_control_hiding():
    # 1. Before /api/config answers, Approve/Deny must be hidden even if /api/status returned pending approvals.
    before = _run_dashboard_dom(None, wait_config=True)
    assert before["apCardCount"] == 1
    assert before["apDecisionButtons"] == []

    # 2. Public demo mode: banner shown, write controls hidden/disabled, no Approve/Deny, Break it shown.
    pub = _run_dashboard_dom({"public_demo": True, "chaos_url": "https://demo.example.com/chaos", "app": "shop", "readings": [], "switches": {}})
    assert pub["isPublicClass"] is True
    assert pub["bannerText"] is None and pub["bodyGuide"] is True  # the guided page says it in its break panel, not a banner
    assert pub["killboxHidden"] is True
    assert pub["lockFormHidden"] is True
    assert pub["apTokenHidden"] is True
    assert pub["killDisabled"] is True
    assert pub["unlockDisabled"] is True
    assert pub["breakHidden"] is False
    assert pub["apCardCount"] == 1
    assert pub["apDecisionButtons"] == []

    # 3. Normal (non-public) mode: write controls visible, Approve and Deny rendered and enabled.
    priv = _run_dashboard_dom({"chaos_url": None, "app": "p", "readings": [], "switches": {}})
    assert priv["isPublicClass"] is False
    assert priv["bannerText"] is None
    assert priv["killboxHidden"] is False
    assert priv["lockFormHidden"] is False
    assert priv["apTokenHidden"] is False
    assert priv["killDisabled"] is False
    assert priv["unlockDisabled"] is False
    assert priv["breakHidden"] is True
    assert priv["apCardCount"] == 1
    assert priv["apDecisionButtons"] == ["Approve", "Deny"]

    # CSS hides public-demo selectors when body.is-public is set.
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    assert ".public-banner" in css and "body.is-public" in css
