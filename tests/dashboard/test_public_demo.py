"""Public demo mode in the dashboard: PUBLIC_DEMO=1 flag, 403s on writes, and page banner/control hiding."""
from __future__ import annotations

import json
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


def _run_dashboard_dom(config_payload: dict | None, wait_config: bool = False) -> dict:
    """Execute static/index.html + static/app.js in Node vm and inspect rendered DOM state."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    script = r"""
const fs = require("fs");
const vm = require("vm");
const path = require("path");

const staticDir = process.argv[1];
const mode = JSON.parse(process.argv[2]); // { configPayload, waitConfig }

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
    this.style = {};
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

const windowObj = {
  document: documentObj,
  Node: El,
  AbortController: class { constructor() { this.signal = {}; } abort() {} },
  EventSource: class { addEventListener() {} close() {} },
  IntersectionObserver: class { observe() {} unobserve() {} },
  matchMedia: () => ({ matches: true }),
  setTimeout(fn, ms) { pendingTimers.push([fn, ms]); return pendingTimers.length; },
  clearTimeout() {},
  setInterval() { return 1; },
  fetch(url) {
    const u = String(url);
    const jsonResp = (obj) => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(obj) });
    if (u.startsWith("/api/config")) {
      if (mode.waitConfig) {
        return new Promise((resolve) => { pendingConfigResolve = () => resolve(jsonResp(mode.configPayload)); });
      }
      return jsonResp(mode.configPayload);
    }
    if (u.startsWith("/api/status")) return jsonResp(statusPayload);
    if (u.startsWith("/api/incidents")) return jsonResp({ mode: "RULES", incidents: [] });
    if (u.endsWith("/scenarios")) return jsonResp({ scenarios: [{ name: "bad-deploy", title: "Bad deploy" }] });
    if (u.endsWith("/status")) return jsonResp({ active_run: null });
    return jsonResp({});
  },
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
  return {
    isPublicClass: body.classList.contains("is-public"),
    bannerText: banner ? banner.textContent : null,
    killboxHidden: elHidden(".killbox"),
    lockFormHidden: elHidden(".lock-form"),
    apTokenHidden: elHidden(".ap-token"),
    killDisabled: kill ? !!kill.disabled : null,
    unlockDisabled: unlock ? !!unlock.disabled : null,
    breakHidden: brk ? !!brk.hidden : null,
    apCardCount: root.querySelectorAll(".ap-card").length,
    apDecisionButtons: visibleBtns,
  };
}

(async () => {
  for (let i = 0; i < 8; i++) await Promise.resolve();
  const snap = snapshot();
  process.stdout.write(JSON.stringify(snap));
})();
"""
    payload = json.dumps({"configPayload": config_payload, "waitConfig": wait_config})
    r = subprocess.run(
        [node, "-e", script, str(STATIC), payload],
        capture_output=True, text=True, timeout=30,
    )
    assert r.returncode == 0, f"node failed:\n{r.stderr}"
    return json.loads(r.stdout)


def test_public_demo_static_banner_and_control_hiding():
    # 1. Before /api/config answers, Approve/Deny must be hidden even if /api/status returned pending approvals.
    before = _run_dashboard_dom(None, wait_config=True)
    assert before["apCardCount"] == 1
    assert before["apDecisionButtons"] == []

    # 2. Public demo mode: banner shown, write controls hidden/disabled, no Approve/Deny, Break it shown.
    pub = _run_dashboard_dom({"public_demo": True, "chaos_url": "https://demo.example.com/chaos", "app": "shop", "readings": [], "switches": {}})
    want_banner = "Public demo: press Break it and watch Clockbot work. The kill switch and approvals are off here; the video shows them."
    assert pub["isPublicClass"] is True
    assert pub["bannerText"] == want_banner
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
