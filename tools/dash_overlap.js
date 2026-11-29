(() => {
  const EPS = 0.5;
  const SPILL_EPS = 1.0;

  function isHidden(el) {
    if (!el || el.nodeType !== 1) return true;
    if (el.closest(".sr-only, .skip, [hidden]")) return true;
    const cs = getComputedStyle(el);
    if (cs.display === "none" || cs.visibility === "hidden" || parseFloat(cs.opacity) === 0) return true;
    const r = el.getBoundingClientRect();
    return r.width <= 0.5 || r.height <= 0.5;
  }

  function rectObj(r) {
    return {
      left: Math.round(r.left * 10) / 10,
      top: Math.round(r.top * 10) / 10,
      right: Math.round(r.right * 10) / 10,
      bottom: Math.round(r.bottom * 10) / 10,
      width: Math.round(r.width * 10) / 10,
      height: Math.round(r.height * 10) / 10,
    };
  }

  function intersects(a, b, eps = EPS) {
    return (
      a.left < b.right - eps &&
      b.left < a.right - eps &&
      a.top < b.bottom - eps &&
      b.top < a.bottom - eps
    );
  }

  function desc(el) {
    if (!el || el.nodeType !== 1) return String(el);
    const id = el.id ? "#" + el.id : "";
    const cls = typeof el.className === "string" && el.className.trim()
      ? "." + el.className.trim().split(/\s+/).slice(0, 2).join(".")
      : "";
    const txt = (el.textContent || "").trim().replace(/\s+/g, " ").slice(0, 40);
    return `${el.tagName.toLowerCase()}${id}${cls}${txt ? `("${txt}")` : ""}`;
  }

  function directTextRects(el) {
    const rects = [];
    for (const n of el.childNodes) {
      if (n.nodeType === 3 && n.nodeValue && n.nodeValue.trim()) {
        const range = document.createRange();
        range.selectNodeContents(n);
        for (const r of range.getClientRects()) {
          if (r.width > 0.5 && r.height > 0.5) rects.push(r);
        }
      }
    }
    return rects;
  }

  function unionRect(rects) {
    if (!rects.length) return null;
    let left = Infinity, top = Infinity, right = -Infinity, bottom = -Infinity;
    for (const r of rects) {
      if (r.left < left) left = r.left;
      if (r.top < top) top = r.top;
      if (r.right > right) right = r.right;
      if (r.bottom > bottom) bottom = r.bottom;
    }
    return { left, top, right, bottom, width: right - left, height: bottom - top };
  }

  function hasClippingAncestor(el, stopAt, axis) {
    const prop = axis === "x" ? "overflowX" : "overflowY";
    let cur = el;
    while (cur && cur.nodeType === 1) {
      const ov = getComputedStyle(cur)[prop];
      if (ov === "hidden" || ov === "clip" || ov === "auto" || ov === "scroll") return true;
      if (cur === stopAt) break;
      cur = cur.parentElement;
    }
    return false;
  }

  // (i) Top-level panels and app strip tiles whose bounding boxes intersect
  const panelOverlaps = [];
  const checkPairs = (els, group) => {
    const visible = els.filter((el) => !isHidden(el));
    for (let i = 0; i < visible.length; i++) {
      for (let j = i + 1; j < visible.length; j++) {
        const a = visible[i], b = visible[j];
        if (a.contains(b) || b.contains(a)) continue;
        const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
        if (intersects(ra, rb, EPS)) {
          panelOverlaps.push({ group, a: desc(a), b: desc(b), aRect: rectObj(ra), bRect: rectObj(rb) });
        }
      }
    }
  };

  checkPairs(Array.from(document.querySelectorAll("header.top, section.lockbar, section.health, main.grid .panel")), "top_panels");
  checkPairs(Array.from(document.querySelectorAll(".readings > .reading")), "stat_tiles");
  checkPairs(Array.from(document.querySelectorAll(".chips > .chip")), "header_chips");
  checkPairs(Array.from(document.querySelectorAll("header.top > *")), "header_regions");
  checkPairs(Array.from(document.querySelectorAll("section.health > *")), "health_regions");

  // (ii) Elements with visible text spilling outside their own panel while unclipped/unscrolled
  const spills = [];
  const containers = Array.from(document.querySelectorAll("main.grid .panel, .readings > .reading, section.health, header.top, section.lockbar"))
    .filter((c) => !isHidden(c));

  const seenSpill = new Set();
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_ELEMENT);
  let node;
  while ((node = walker.nextNode())) {
    if (isHidden(node)) continue;
    const textRects = directTextRects(node);
    if (!textRects.length) continue;

    // Own container: closest stat tile, grid panel, or top strip
    const own = node.closest(".reading") || node.closest(".panel") || node.closest("section.health") || node.closest("header.top") || node.closest("section.lockbar");
    if (!own || isHidden(own)) continue;

    const ownRect = own.getBoundingClientRect();
    const cs = getComputedStyle(node);
    const clipX = hasClippingAncestor(node, own, "x");
    const clipY = hasClippingAncestor(node, own, "y");
    const elRect = node.getBoundingClientRect();

    // Check both the element's box and its direct text line boxes against own container
    const boxes = [elRect, ...textRects];
    for (const r of boxes) {
      const reasons = [];
      if (!clipX && (r.left < ownRect.left - SPILL_EPS || r.right > ownRect.right + SPILL_EPS)) {
        reasons.push("horizontal");
      }
      if (!clipY && (r.top < ownRect.top - SPILL_EPS || r.bottom > ownRect.bottom + SPILL_EPS)) {
        reasons.push("vertical");
      }
      if (reasons.length) {
        const key = `${desc(node)}|${desc(own)}|${reasons.join(",")}`;
        if (!seenSpill.has(key)) {
          seenSpill.add(key);
          spills.push({
            element: desc(node),
            panel: desc(own),
            axes: reasons,
            elRect: rectObj(r),
            panelRect: rectObj(ownRect),
          });
        }
      }
    }

    // Also detect unclipped horizontal text overflow within the element itself (scrollWidth > clientWidth when visible)
    if (!clipX && cs.overflowX === "visible" && node.clientWidth > 0 && node.scrollWidth > node.clientWidth + 2) {
      const key = `${desc(node)}|scrollWidth|${desc(own)}`;
      if (!seenSpill.has(key)) {
        seenSpill.add(key);
        spills.push({
          element: desc(node),
          panel: desc(own),
          axes: ["self_scrollWidth"],
          scrollWidth: node.scrollWidth,
          clientWidth: node.clientWidth,
          elRect: rectObj(elRect),
          panelRect: rectObj(ownRect),
        });
      }
    }
  }

  // Also flag cross-panel text overlap: any visible text element inside one stat tile/panel whose text box intersects another tile/panel
  const tileAndPanels = Array.from(document.querySelectorAll(".readings > .reading, main.grid .panel"))
    .filter((c) => !isHidden(c));
  const textEls = Array.from(document.querySelectorAll("body *")).filter((el) => !isHidden(el) && directTextRects(el).length > 0);
  for (const el of textEls) {
    const owner = el.closest(".reading, .panel");
    if (!owner) continue;
    if (hasClippingAncestor(el, owner, "x") && hasClippingAncestor(el, owner, "y")) continue;
    const tRect = unionRect(directTextRects(el));
    if (!tRect) continue;
    for (const other of tileAndPanels) {
      if (other === owner || other.contains(owner) || owner.contains(other)) continue;
      if (intersects(tRect, other.getBoundingClientRect(), SPILL_EPS)) {
        const key = `${desc(el)}|cross|${desc(other)}`;
        if (!seenSpill.has(key)) {
          seenSpill.add(key);
          spills.push({
            element: desc(el),
            panel: desc(owner),
            overlapsPanel: desc(other),
            axes: ["cross_panel"],
            elRect: rectObj(tRect),
            panelRect: rectObj(other.getBoundingClientRect()),
          });
        }
      }
    }
  }

  // (iii) Two text-bearing siblings (or header/dial items) inside a stat tile or panel header whose boxes intersect
  const siblingOverlaps = [];
  const seenSib = new Set();
  const addSibOverlap = (scope, aDesc, bDesc, ra, rb) => {
    const key = [scope, aDesc, bDesc].sort().join("|");
    if (seenSib.has(key)) return;
    seenSib.add(key);
    siblingOverlaps.push({ scope, a: aDesc, b: bDesc, aRect: rectObj(ra), bRect: rectObj(rb) });
  };

  function effectiveBox(el) {
    // If unclipped horizontal overflow exists (e.g. nowrap text), use union of text rects + element rect
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    if (cs.overflowX === "visible" && cs.overflowY === "visible") {
      const tr = unionRect(directTextRects(el));
      if (tr) {
        return {
          left: Math.min(r.left, tr.left),
          top: Math.min(r.top, tr.top),
          right: Math.max(r.right, tr.right),
          bottom: Math.max(r.bottom, tr.bottom),
        };
      }
    }
    return r;
  }

  function hasTextOrVisual(el) {
    if (el.tagName === "IMG" || el.tagName === "SVG") return true;
    return (el.textContent || "").trim().length > 0;
  }

  // Check siblings inside stat tiles, panel headers, and key layout rows
  const siblingContainers = document.querySelectorAll(
    ".reading, .r-top, .r-mid, .label, .log-head, .lh-row, .think, .think-k, .health-head, .vc-top, .pg-head, .ap-token, .ap-actions, .top, .chips, .chip, .dial-center, .ro-meta, .rail, .rail > li, .break-grid, .past-row, .vc-row, .panel"
  );
  for (const box of siblingContainers) {
    if (isHidden(box)) continue;
    // Build items: visible element children that carry text/visuals + direct text nodes (for headers like <h2 class="label">Title <span class="label-note">...</span></h2>)
    const items = [];
    for (const ch of box.children) {
      if (!isHidden(ch) && hasTextOrVisual(ch)) {
        items.push({ label: desc(ch), rect: effectiveBox(ch), el: ch });
      }
    }
    if (box.matches(".label, .think-k, .think-why, .vc-what, .pg-title")) {
      for (const n of box.childNodes) {
        if (n.nodeType === 3 && n.nodeValue && n.nodeValue.trim()) {
          const range = document.createRange();
          range.selectNodeContents(n);
          const rects = Array.from(range.getClientRects()).filter((r) => r.width > 0.5 && r.height > 0.5);
          const u = unionRect(rects);
          if (u) items.push({ label: `#text("${n.nodeValue.trim().slice(0, 30)}")`, rect: u, el: null });
        }
      }
    }
    for (let i = 0; i < items.length; i++) {
      for (let j = i + 1; j < items.length; j++) {
        if (intersects(items[i].rect, items[j].rect, EPS)) {
          addSibOverlap(desc(box), items[i].label, items[j].label, items[i].rect, items[j].rect);
        }
      }
    }
  }

  // Also check inside each stat tile: all text-bearing descendants across different rows (.r-name, .r-verdict, .r-val, .r-sub)
  for (const tile of document.querySelectorAll(".readings > .reading")) {
    if (isHidden(tile)) continue;
    const parts = Array.from(tile.querySelectorAll(".r-name, .r-verdict, .r-val, .r-sub, .r-spark"))
      .filter((el) => !isHidden(el) && hasTextOrVisual(el));
    for (let i = 0; i < parts.length; i++) {
      for (let j = i + 1; j < parts.length; j++) {
        const ra = effectiveBox(parts[i]), rb = effectiveBox(parts[j]);
        if (intersects(ra, rb, EPS)) {
          addSibOverlap(desc(tile), desc(parts[i]), desc(parts[j]), ra, rb);
        }
      }
    }
  }

  // Also check clock header (#clock-title and its .label-note) vs dial-center captions (.dc-top, .dc-time, .dc-word, .dc-sub)
  const clockTitle = document.getElementById("clock-title");
  if (clockTitle && !isHidden(clockTitle)) {
    const headerEls = [clockTitle, ...Array.from(clockTitle.querySelectorAll(".label-note"))].filter((e) => !isHidden(e));
    const dialItems = Array.from(document.querySelectorAll("#dial .dc-top, #dial .dc-time, #dial .dc-word, #dial .dc-sub"))
      .filter((e) => !isHidden(e));
    for (const hEl of headerEls) {
      const hr = effectiveBox(hEl);
      for (const dEl of dialItems) {
        const dr = effectiveBox(dEl);
        if (intersects(hr, dr, EPS)) {
          addSibOverlap("clock_header_vs_dial", desc(hEl), desc(dEl), hr, dr);
        }
      }
    }
  }

  const total = panelOverlaps.length + spills.length + siblingOverlaps.length;
  return {
    ok: total === 0,
    viewport: { width: window.innerWidth, height: window.innerHeight },
    counts: {
      panel_overlaps: panelOverlaps.length,
      spills: spills.length,
      sibling_overlaps: siblingOverlaps.length,
      total,
    },
    panel_overlaps: panelOverlaps,
    spills,
    sibling_overlaps: siblingOverlaps,
  };
})()
