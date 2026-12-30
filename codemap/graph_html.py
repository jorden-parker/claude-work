from __future__ import annotations

import html
import json
from typing import Any, Dict, Optional

_CSP = "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline';"


def _safe_json_for_script(payload: Any) -> str:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
    return (
        raw.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _safe_html_text(value: str) -> str:
    return (
        html.escape(value, quote=True)
        .replace("\u2028", "&#x2028;")
        .replace("\u2029", "&#x2029;")
    )


def _normalize_payload(payload: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    data = payload if isinstance(payload, dict) else {}
    nodes = data.get("nodes") if isinstance(data.get("nodes"), list) else []
    edges = data.get("edges") if isinstance(data.get("edges"), list) else []
    clusters = data.get("clusters") if isinstance(data.get("clusters"), list) else []
    cycles = data.get("cycles") if isinstance(data.get("cycles"), list) else []
    candidates = data.get("candidates") if isinstance(data.get("candidates"), list) else []
    raw_stats = data.get("stats") if isinstance(data.get("stats"), dict) else {}

    def _int_stat(key: str, default: int) -> int:
        try:
            return int(raw_stats.get(key, default))
        except (TypeError, ValueError):
            return default

    return {
        "command": str(data.get("command") or "graph"),
        "found": bool(data.get("found", True)),
        "ambiguous": bool(data.get("ambiguous", False)),
        "candidates": candidates,
        "mode": str(data.get("mode") or "deps"),
        "target": None if data.get("target") is None else str(data.get("target")),
        "direction": str(data.get("direction") or "both"),
        "depth": data.get("depth"),
        "collapsed_dir_depth": data.get("collapsed_dir_depth"),
        "nodes": nodes,
        "edges": edges,
        "clusters": clusters,
        "cycles": cycles,
        "stats": {
            "node_count": _int_stat("node_count", len(nodes)),
            "edge_count": _int_stat("edge_count", len(edges)),
            "omitted_nodes": _int_stat("omitted_nodes", 0),
            "omitted_edges": _int_stat("omitted_edges", 0),
            "cycle_count": _int_stat("cycle_count", len(cycles)),
        },
        "truncated": bool(data.get("truncated", False)),
        "caveat": "" if data.get("caveat") is None else str(data.get("caveat")),
    }


_CSS = """
:root {
  --bg:#f8fafc; --surface:#fff; --surface-2:#f1f5f9; --border:#cbd5e1; --text:#0f172a; --muted:#475569;
  --accent:#2563eb; --accent-soft:#dbeafe; --edge:#64748b; --edge-heur:#94a3b8; --cycle:#dc2626;
  --cycle-soft:#fee2e2; --cluster-bg:rgba(148,163,184,.10); --cluster-border:#94a3b8; --target-ring:#f59e0b;
  --shadow:0 4px 16px rgba(15,23,42,.10); --kind-file:#2563eb; --kind-type:#7c3aed; --kind-fn:#059669;
  --kind-route:#d97706; --kind-ext:#475569;
}
:root[data-theme="dark"] {
  --bg:#0b1120; --surface:#111827; --surface-2:#1e293b; --border:#334155; --text:#f1f5f9; --muted:#94a3b8;
  --accent:#60a5fa; --accent-soft:rgba(96,165,250,.18); --edge:#64748b; --edge-heur:#475569; --cycle:#f87171;
  --cycle-soft:rgba(248,113,113,.16); --cluster-bg:rgba(51,65,85,.22); --cluster-border:#475569; --target-ring:#fbbf24;
  --shadow:0 6px 22px rgba(0,0,0,.45); --kind-file:#60a5fa; --kind-type:#a78bfa; --kind-fn:#34d399;
  --kind-route:#fbbf24; --kind-ext:#94a3b8;
}
* { box-sizing:border-box; }
html, body { margin:0; padding:0; height:100%; overflow:hidden; background:var(--bg); color:var(--text);
  font:13px/1.4 ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
code, .mono { font-family:ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; }
#app { display:flex; flex-direction:column; height:100vh; width:100vw; }
.topbar { display:flex; flex-wrap:wrap; align-items:center; gap:8px; padding:8px 14px;
  background:var(--surface); border-bottom:1px solid var(--border); z-index:10; }
.title-group { display:flex; align-items:center; gap:8px; min-width:0; margin-right:auto; }
.brand { font-weight:700; letter-spacing:-.01em; }
.pill { display:inline-flex; align-items:center; padding:2px 7px; border-radius:999px; background:var(--surface-2);
  border:1px solid var(--border); font-size:11px; font-weight:600; color:var(--muted); }
.pill.mode { color:var(--accent); background:var(--accent-soft); border-color:transparent; }
.pill.warn { color:#b45309; background:rgba(245,158,11,.16); border-color:transparent; }
.pill.cycle { color:var(--cycle); background:var(--cycle-soft); border-color:transparent; }
.target-label { max-width:260px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.stats { color:var(--muted); font-size:12px; white-space:nowrap; }
.toolbar { display:flex; flex-wrap:wrap; align-items:center; gap:6px; }
.search-input { width:190px; padding:4px 9px; border-radius:6px; border:1px solid var(--border);
  background:var(--bg); color:var(--text); font-size:12px; outline:none; }
.search-input:focus { border-color:var(--accent); }
.btn { padding:4px 8px; border-radius:6px; border:1px solid var(--border); background:var(--surface-2);
  color:var(--text); font-size:12px; cursor:pointer; user-select:none; }
.btn:hover { border-color:var(--accent); }
.btn.active { background:var(--accent-soft); border-color:var(--accent); color:var(--accent); font-weight:600; }
.workspace { position:relative; flex:1; display:flex; overflow:hidden; }
.canvas-wrap { position:relative; flex:1; overflow:hidden; cursor:grab; }
.canvas-wrap.panning { cursor:grabbing; }
svg#graph-svg { width:100%; height:100%; display:block; user-select:none; }
.cluster-box { fill:var(--cluster-bg); stroke:var(--cluster-border); stroke-width:1; stroke-dasharray:4 3; rx:10; }
.cluster-label { fill:var(--muted); font-size:11px; font-weight:600; }
.edge-path { fill:none; stroke:var(--edge); stroke-width:1.5; transition:opacity 120ms; }
.edge-path.heuristic { stroke:var(--edge-heur); stroke-dasharray:5 4; }
.edge-path.cycle { stroke:var(--cycle); stroke-width:2.3; }
.edge-path.active { stroke:var(--accent); stroke-width:2.4; }
.edge-path.dim { opacity:.12; }
.edge-path.hidden, .node.hidden, .inspector.hidden, .banner.hidden, .footer.hidden { display:none; }
.node { cursor:pointer; transition:opacity 120ms; }
.node.dim { opacity:.18; }
.node-card { fill:var(--surface); stroke:var(--border); stroke-width:1.4; rx:8; }
.node.is-test .node-card { stroke-dasharray:4 2; opacity:.78; }
.node.in-cycle .node-card { stroke:var(--cycle); stroke-width:2.2; }
.node.selected .node-card { stroke:var(--accent); stroke-width:2.5; }
.node-target-ring { fill:none; stroke:var(--target-ring); stroke-width:2.5; rx:11; }
.node-label { fill:var(--text); font-size:12px; font-weight:600; pointer-events:none; }
.node-sub { fill:var(--muted); font-size:10px; pointer-events:none; }
.inspector { width:320px; max-width:42vw; background:var(--surface); border-left:1px solid var(--border);
  padding:14px; overflow-y:auto; display:flex; flex-direction:column; gap:10px; }
.insp-head { display:flex; align-items:flex-start; justify-content:space-between; gap:8px; }
.insp-title { font-size:14px; font-weight:700; word-break:break-word; }
.insp-badges { display:flex; flex-wrap:wrap; gap:5px; }
.insp-meta { font-size:12px; color:var(--muted); word-break:break-all; }
.insp-sig { padding:8px; border-radius:6px; background:var(--surface-2); border:1px solid var(--border);
  font-size:11px; white-space:pre-wrap; word-break:break-word; margin:0; }
.insp-sec-title { font-size:11px; font-weight:700; text-transform:uppercase; letter-spacing:.04em; color:var(--muted); margin-top:4px; }
.edge-list { display:flex; flex-direction:column; gap:4px; }
.edge-item { display:flex; align-items:center; justify-content:space-between; gap:6px; width:100%; text-align:left;
  padding:5px 8px; border-radius:6px; border:1px solid var(--border); background:var(--bg); color:var(--text); cursor:pointer; font-size:12px; }
.edge-item:hover { border-color:var(--accent); background:var(--accent-soft); }
.edge-item-meta { font-size:10px; color:var(--muted); white-space:nowrap; }
.banner { position:absolute; inset:0; display:flex; align-items:center; justify-content:center; padding:24px; pointer-events:none; }
.banner-card { pointer-events:auto; max-width:560px; width:100%; background:var(--surface); border:1px solid var(--border);
  border-radius:12px; padding:20px 24px; box-shadow:var(--shadow); }
.banner-title { font-size:16px; font-weight:700; margin:0 0 6px; }
.banner-msg { color:var(--muted); margin:0 0 10px; }
.cand-list { margin:8px 0 0; padding-left:18px; display:flex; flex-direction:column; gap:4px; }
.tooltip { position:fixed; pointer-events:none; z-index:30; max-width:340px; padding:8px 10px; border-radius:8px;
  background:var(--surface); border:1px solid var(--border); box-shadow:var(--shadow); font-size:11px; display:none; }
.tooltip.show { display:block; }
.tt-title { font-weight:700; margin-bottom:2px; word-break:break-word; }
.tt-sub { color:var(--muted); word-break:break-all; }
.footer { padding:5px 14px; background:var(--surface); border-top:1px solid var(--border);
  color:var(--muted); font-size:11px; display:flex; justify-content:space-between; gap:12px; }
"""

_JS = """
(() => {
  const SVG_NS = "http://www.w3.org/2000/svg";
  const NW = 180, NH = 48, COL_GAP = 92, ROW_GAP = 26;
  const dataEl = document.getElementById("codemap-graph-data");
  const data = dataEl ? JSON.parse(dataEl.textContent || "{}") : {};
  const nodes = Array.isArray(data.nodes) ? data.nodes : [];
  const rawEdges = Array.isArray(data.edges) ? data.edges : [];
  const clusters = Array.isArray(data.clusters) ? data.clusters : [];
  const candidates = Array.isArray(data.candidates) ? data.candidates : [];
  const stats = data.stats || {};

  const el = (tag, cls, text) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined && text !== null) n.textContent = String(text);
    return n;
  };
  const svgEl = (tag, attrs) => {
    const n = document.createElementNS(SVG_NS, tag);
    if (attrs) Object.keys(attrs).forEach((k) => n.setAttribute(k, String(attrs[k])));
    return n;
  };
  const trunc = (s, max) => (s && s.length > max ? s.slice(0, max - 1) + "\u2026" : (s || ""));
  const kindColor = (n) => {
    const k = String(n.kind || "").toLowerCase();
    if (n.is_external || k === "external") return "var(--kind-ext)";
    if (k === "route") return "var(--kind-route)";
    if (k === "function" || k === "method") return "var(--kind-fn)";
    if (k === "class" || k === "interface" || k === "struct" || k === "trait") return "var(--kind-type)";
    return "var(--kind-file)";
  };

  const root = document.documentElement;
  const prefersDark = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
  root.setAttribute("data-theme", prefersDark ? "dark" : "light");

  const nodeById = new Map();
  nodes.forEach((n, idx) => { if (n && n.id) nodeById.set(n.id, Object.assign({ _idx: idx }, n)); });
  const edges = rawEdges.filter((e) => e && nodeById.has(e.source) && nodeById.has(e.target));
  const outEdges = new Map(), inEdges = new Map();
  nodeById.forEach((_, id) => { outEdges.set(id, []); inEdges.set(id, []); });
  edges.forEach((e, i) => {
    const rec = Object.assign({ _idx: i }, e);
    outEdges.get(e.source).push(rec);
    inEdges.get(e.target).push(rec);
  });

  const computeLayout = () => {
    const layer = new Map();
    const targets = nodes.filter((n) => n.is_target && nodeById.has(n.id)).map((n) => n.id);
    if (targets.length) {
      const q = [];
      targets.forEach((id) => { layer.set(id, 0); q.push(id); });
      while (q.length) {
        const cur = q.shift(), curL = layer.get(cur);
        outEdges.get(cur).forEach((e) => { if (!layer.has(e.target)) { layer.set(e.target, curL + 1); q.push(e.target); } });
      }
      const qIn = targets.slice();
      while (qIn.length) {
        const cur = qIn.shift(), curL = layer.get(cur);
        inEdges.get(cur).forEach((e) => { if (!layer.has(e.source)) { layer.set(e.source, curL - 1); qIn.push(e.source); } });
      }
      let minL = 0, maxL = 0;
      layer.forEach((v) => { if (v < minL) minL = v; if (v > maxL) maxL = v; });
      nodes.forEach((n) => { if (nodeById.has(n.id) && !layer.has(n.id)) layer.set(n.id, maxL + 1); });
      layer.forEach((v, k) => layer.set(k, v - minL));
    } else {
      const inDeg = new Map();
      nodeById.forEach((_, id) => inDeg.set(id, 0));
      edges.forEach((e) => { if (e.source !== e.target) inDeg.set(e.target, inDeg.get(e.target) + 1); });
      const q = [];
      nodes.forEach((n) => { if (nodeById.has(n.id) && inDeg.get(n.id) === 0) { layer.set(n.id, 0); q.push(n.id); } });
      while (q.length) {
        const cur = q.shift(), nextL = layer.get(cur) + 1;
        outEdges.get(cur).forEach((e) => {
          if (e.source === e.target) return;
          const prev = layer.get(e.target);
          if (prev === undefined || nextL > prev) layer.set(e.target, nextL);
          const rem = inDeg.get(e.target) - 1;
          inDeg.set(e.target, rem);
          if (rem === 0) q.push(e.target);
        });
      }
      let maxL = 0;
      layer.forEach((v) => { if (v > maxL) maxL = v; });
      nodes.forEach((n) => {
        if (!nodeById.has(n.id) || layer.has(n.id)) return;
        let placed = null;
        inEdges.get(n.id).forEach((e) => {
          if (layer.has(e.source)) placed = placed === null ? layer.get(e.source) + 1 : Math.max(placed, layer.get(e.source) + 1);
        });
        layer.set(n.id, placed === null ? (layer.size ? maxL + 1 : 0) : placed);
      });
    }

    const clusterIdx = new Map();
    clusters.forEach((c, ci) => {
      if (c && Array.isArray(c.node_ids)) c.node_ids.forEach((id) => { if (!clusterIdx.has(id)) clusterIdx.set(id, ci); });
    });
    const cols = new Map();
    nodes.forEach((n) => {
      if (!nodeById.has(n.id)) return;
      const c = layer.get(n.id) || 0;
      if (!cols.has(c)) cols.set(c, []);
      cols.get(c).push(n.id);
    });
    const pos = new Map();
    const sortedCols = Array.from(cols.keys()).sort((a, b) => a - b);
    sortedCols.forEach((col, ci) => {
      const list = cols.get(col).sort((a, b) => {
        const ca = clusterIdx.has(a) ? clusterIdx.get(a) : 99999;
        const cb = clusterIdx.has(b) ? clusterIdx.get(b) : 99999;
        if (ca !== cb) return ca - cb;
        return String(nodeById.get(a).label || a).localeCompare(String(nodeById.get(b).label || b));
      });
      let y = 40, prevC = null;
      list.forEach((id) => {
        const cKey = clusterIdx.has(id) ? clusterIdx.get(id) : -1;
        if (prevC !== null && cKey !== prevC) y += 22;
        pos.set(id, { x: 50 + ci * (NW + COL_GAP), y });
        y += NH + ROW_GAP;
        prevC = cKey;
      });
    });

    for (let iter = 0; iter < 10; iter++) {
      clusters.forEach((c) => {
        const ids = c && Array.isArray(c.node_ids) ? c.node_ids.filter((id) => pos.has(id)) : [];
        if (ids.length < 2) return;
        const avgY = ids.reduce((s, id) => s + pos.get(id).y, 0) / ids.length;
        ids.forEach((id) => { const p = pos.get(id); p.y += (avgY - p.y) * 0.08; });
      });
      sortedCols.forEach((col) => {
        const list = cols.get(col).slice().sort((a, b) => pos.get(a).y - pos.get(b).y);
        for (let i = 1; i < list.length; i++) {
          const pPrev = pos.get(list[i - 1]), pCur = pos.get(list[i]);
          if (pCur.y < pPrev.y + NH + 16) pCur.y = pPrev.y + NH + 16;
        }
      });
    }
    return pos;
  };

  const initialPos = computeLayout();
  const pos = new Map();
  initialPos.forEach((p, id) => pos.set(id, { x: p.x, y: p.y }));

  const app = document.getElementById("app");
  const topbar = el("header", "topbar");
  const titleGroup = el("div", "title-group");
  titleGroup.append(el("span", "brand", "codemap"), el("span", "pill mode", data.mode || "deps"));
  if (data.target) titleGroup.append(el("span", "target-label mono", data.target));
  const nc = stats.node_count !== undefined ? stats.node_count : nodes.length;
  const ec = stats.edge_count !== undefined ? stats.edge_count : edges.length;
  const cc = stats.cycle_count !== undefined ? stats.cycle_count : 0;
  titleGroup.append(el("span", "stats", nc + " nodes \u00b7 " + ec + " edges \u00b7 " + cc + " cycles"));
  if (data.truncated) titleGroup.append(el("span", "pill warn", "truncated"));

  const toolbar = el("div", "toolbar");
  const searchInput = el("input", "search-input");
  searchInput.type = "search";
  searchInput.placeholder = "Filter nodes (/ to focus)";
  searchInput.setAttribute("aria-label", "Filter nodes");
  const btnZoomIn = el("button", "btn", "Zoom +"), btnZoomOut = el("button", "btn", "Zoom -");
  const btnFit = el("button", "btn", "Fit"), btnReset = el("button", "btn", "Reset");
  const btnHeur = el("button", "btn active", "Heuristics"), btnCycles = el("button", "btn", "Cycles Only");
  const btnTheme = el("button", "btn", "Theme");
  toolbar.append(searchInput, btnZoomIn, btnZoomOut, btnFit, btnReset, btnHeur, btnCycles, btnTheme);
  topbar.append(titleGroup, toolbar);

  const workspace = el("div", "workspace"), canvasWrap = el("div", "canvas-wrap");
  const svg = svgEl("svg", { id: "graph-svg" }), defs = svgEl("defs");
  const mkMarker = (id, color) => {
    const m = svgEl("marker", { id, viewBox: "0 0 10 10", refX: 9, refY: 5, markerWidth: 6, markerHeight: 6, orient: "auto-start-reverse" });
    m.appendChild(svgEl("path", { d: "M 0 1 L 10 5 L 0 9 z", fill: color }));
    return m;
  };
  defs.append(
    mkMarker("arrow-default", "var(--edge)"), mkMarker("arrow-heur", "var(--edge-heur)"),
    mkMarker("arrow-cycle", "var(--cycle)"), mkMarker("arrow-active", "var(--accent)")
  );
  const viewport = svgEl("g", { id: "viewport" });
  const layerClusters = svgEl("g", { id: "layer-clusters" });
  const layerEdges = svgEl("g", { id: "layer-edges" });
  const layerNodes = svgEl("g", { id: "layer-nodes" });
  viewport.append(layerClusters, layerEdges, layerNodes);
  svg.append(defs, viewport);
  canvasWrap.append(svg);

  const banner = el("div", "banner hidden"), bannerCard = el("div", "banner-card");
  banner.append(bannerCard);
  canvasWrap.append(banner);
  const inspector = el("aside", "inspector hidden");
  workspace.append(canvasWrap, inspector);
  const footer = el("footer", "footer" + (data.caveat ? "" : " hidden"));
  footer.append(el("span", "", data.caveat || ""), el("span", "", "Keys: / search \u00b7 0 fit \u00b7 Esc clear"));
  const tooltip = el("div", "tooltip");
  app.append(topbar, workspace, footer, tooltip);

  let tx = 0, ty = 0, scale = 1, showHeuristics = true, cyclesOnly = false, selectedId = null, searchQuery = "";
  const nodeEls = new Map(), edgeEls = [], clusterEls = [];
  const applyTransform = () => viewport.setAttribute("transform", "translate(" + tx + "," + ty + ") scale(" + scale + ")");

  const edgePathD = (e) => {
    const a = pos.get(e.source), b = pos.get(e.target);
    if (!a || !b) return "";
    if (e.source === e.target) {
      const cx = a.x + NW * 0.5, top = a.y;
      return "M " + (cx - 18) + " " + top + " C " + (cx - 32) + " " + (top - 36) + ", " + (cx + 32) + " " + (top - 36) + ", " + (cx + 18) + " " + top;
    }
    const fwd = b.x >= a.x, x1 = fwd ? a.x + NW : a.x, y1 = a.y + NH / 2, x2 = fwd ? b.x : b.x + NW, y2 = b.y + NH / 2;
    const dx = Math.max(36, Math.abs(x2 - x1) * 0.45);
    return "M " + x1 + " " + y1 + " C " + (fwd ? x1 + dx : x1 - dx) + " " + y1 + ", " + (fwd ? x2 - dx : x2 + dx) + " " + y2 + ", " + x2 + " " + y2;
  };

  const updateClusters = () => {
    clusterEls.forEach(({ cluster, rect, text }) => {
      const ids = (cluster.node_ids || []).filter((id) => pos.has(id));
      if (!ids.length) { rect.setAttribute("display", "none"); text.setAttribute("display", "none"); return; }
      let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
      ids.forEach((id) => {
        const p = pos.get(id);
        minX = Math.min(minX, p.x); minY = Math.min(minY, p.y);
        maxX = Math.max(maxX, p.x + NW); maxY = Math.max(maxY, p.y + NH);
      });
      const pad = 16, head = 22;
      rect.setAttribute("display", ""); rect.setAttribute("x", minX - pad); rect.setAttribute("y", minY - pad - head);
      rect.setAttribute("width", maxX - minX + pad * 2); rect.setAttribute("height", maxY - minY + pad * 2 + head);
      text.setAttribute("display", ""); text.setAttribute("x", minX - pad + 10); text.setAttribute("y", minY - pad - 6);
    });
  };

  clusters.forEach((c) => {
    if (!c || !Array.isArray(c.node_ids) || !c.node_ids.length) return;
    const rect = svgEl("rect", { class: "cluster-box" }), text = svgEl("text", { class: "cluster-label" });
    text.textContent = String(c.label || c.id || "");
    layerClusters.append(rect, text);
    clusterEls.push({ cluster: c, rect, text });
  });

  edges.forEach((e) => {
    const marker = e.in_cycle ? "url(#arrow-cycle)" : (e.heuristic ? "url(#arrow-heur)" : "url(#arrow-default)");
    const path = svgEl("path", { class: "edge-path" + (e.heuristic ? " heuristic" : "") + (e.in_cycle ? " cycle" : ""), d: edgePathD(e), "marker-end": marker });
    layerEdges.appendChild(path);
    edgeEls.push({ edge: e, path });
  });

  const showTooltip = (ev, n) => {
    tooltip.textContent = "";
    tooltip.append(el("div", "tt-title", n.label || n.id));
    const loc = n.path ? n.path + (n.start_line ? ":" + n.start_line + (n.end_line ? "-" + n.end_line : "") : "") : "";
    tooltip.append(el("div", "tt-sub mono", [n.kind || "node", loc].filter(Boolean).join(" \u00b7 ")));
    if (n.signature) tooltip.append(el("div", "tt-sub mono", trunc(n.signature, 110)));
    tooltip.classList.add("show");
    tooltip.style.left = Math.min(window.innerWidth - 350, ev.clientX + 14) + "px";
    tooltip.style.top = Math.min(window.innerHeight - 100, ev.clientY + 14) + "px";
  };

  nodes.forEach((n) => {
    if (!nodeById.has(n.id)) return;
    const p = pos.get(n.id);
    const g = svgEl("g", { class: "node" + (n.is_test ? " is-test" : "") + (n.in_cycle ? " in-cycle" : ""), transform: "translate(" + p.x + "," + p.y + ")" });
    if (n.is_target) g.appendChild(svgEl("rect", { class: "node-target-ring", x: -4, y: -4, width: NW + 8, height: NH + 8 }));
    g.appendChild(svgEl("rect", { class: "node-card", width: NW, height: NH }));
    g.appendChild(svgEl("rect", { x: 0, y: 0, width: 6, height: NH, rx: 3, fill: kindColor(n) }));
    const lbl = svgEl("text", { class: "node-label", x: 14, y: 20 });
    lbl.textContent = trunc(String(n.label || n.id), 22);
    const sub = svgEl("text", { class: "node-sub", x: 14, y: 37 });
    sub.textContent = [n.kind || "node", n.is_test ? "test" : "", n.is_external ? "ext" : "", n.in_cycle ? "cycle" : ""].filter(Boolean).join(" \u00b7 ");
    g.append(lbl, sub);

    let dragStart = null, moved = false;
    g.addEventListener("pointerdown", (ev) => {
      if (ev.button !== 0) return;
      ev.stopPropagation(); g.setPointerCapture(ev.pointerId);
      const cur = pos.get(n.id);
      dragStart = { px: ev.clientX, py: ev.clientY, nx: cur.x, ny: cur.y }; moved = false;
    });
    g.addEventListener("pointermove", (ev) => {
      if (!dragStart) { showTooltip(ev, n); return; }
      const dx = (ev.clientX - dragStart.px) / scale, dy = (ev.clientY - dragStart.py) / scale;
      if (Math.abs(ev.clientX - dragStart.px) > 4 || Math.abs(ev.clientY - dragStart.py) > 4) moved = true;
      if (moved) {
        pos.set(n.id, { x: dragStart.nx + dx, y: dragStart.ny + dy });
        g.setAttribute("transform", "translate(" + (dragStart.nx + dx) + "," + (dragStart.ny + dy) + ")");
        edgeEls.forEach((item) => { if (item.edge.source === n.id || item.edge.target === n.id) item.path.setAttribute("d", edgePathD(item.edge)); });
        updateClusters();
      }
    });
    g.addEventListener("pointerup", () => { if (dragStart && !moved) selectNode(n.id); dragStart = null; });
    g.addEventListener("pointerleave", () => tooltip.classList.remove("show"));
    layerNodes.appendChild(g);
    nodeEls.set(n.id, g);
  });
  updateClusters();

  const updateVisualState = () => {
    const q = searchQuery.trim().toLowerCase(), matched = new Set(), near = new Set();
    if (q) {
      nodeById.forEach((n, id) => {
        if ([n.label, n.key, n.path, n.kind, n.signature].filter(Boolean).join(" ").toLowerCase().includes(q)) matched.add(id);
      });
      edges.forEach((e) => { if (matched.has(e.source)) near.add(e.target); if (matched.has(e.target)) near.add(e.source); });
    }
    const selNear = new Set();
    if (selectedId) {
      selNear.add(selectedId);
      (outEdges.get(selectedId) || []).forEach((e) => selNear.add(e.target));
      (inEdges.get(selectedId) || []).forEach((e) => selNear.add(e.source));
    }
    nodeEls.forEach((g, id) => {
      const n = nodeById.get(id);
      g.classList.toggle("selected", id === selectedId);
      g.classList.toggle("hidden", cyclesOnly && !n.in_cycle);
      g.classList.toggle("dim", Boolean((q && !matched.has(id) && !near.has(id)) || (selectedId && !selNear.has(id))));
    });
    edgeEls.forEach(({ edge, path }) => {
      path.classList.toggle("hidden", (!showHeuristics && edge.heuristic) || (cyclesOnly && !edge.in_cycle));
      const touchesSel = Boolean(selectedId && (edge.source === selectedId || edge.target === selectedId));
      path.classList.toggle("active", touchesSel && !edge.in_cycle);
      path.classList.toggle("dim", selectedId ? !touchesSel : Boolean(q && !matched.has(edge.source) && !matched.has(edge.target)));
      path.setAttribute("marker-end", touchesSel && !edge.in_cycle ? "url(#arrow-active)" : (edge.in_cycle ? "url(#arrow-cycle)" : (edge.heuristic ? "url(#arrow-heur)" : "url(#arrow-default)")));
    });
  };

  const panToNode = (id) => {
    const p = pos.get(id); if (!p) return;
    const rect = canvasWrap.getBoundingClientRect();
    tx = rect.width / 2 - (p.x + NW / 2) * scale; ty = rect.height / 2 - (p.y + NH / 2) * scale;
    applyTransform();
  };

  const renderInspector = (id) => {
    inspector.textContent = "";
    if (!id || !nodeById.has(id)) { inspector.classList.add("hidden"); return; }
    const n = nodeById.get(id);
    inspector.classList.remove("hidden");
    const head = el("div", "insp-head");
    head.append(el("div", "insp-title", n.label || n.id));
    const closeBtn = el("button", "btn", "\u00d7");
    closeBtn.setAttribute("aria-label", "Close inspector");
    closeBtn.addEventListener("click", () => selectNode(null));
    head.append(closeBtn);
    inspector.append(head);

    const badges = el("div", "insp-badges");
    badges.append(el("span", "pill", n.kind || "node"));
    if (n.is_target) badges.append(el("span", "pill warn", "target"));
    if (n.in_cycle) badges.append(el("span", "pill cycle", "cycle"));
    if (n.is_test) badges.append(el("span", "pill", "test"));
    if (n.is_external) badges.append(el("span", "pill", "external"));
    inspector.append(badges);

    if (n.path) inspector.append(el("div", "insp-meta mono", n.path + (n.start_line ? ":" + n.start_line + (n.end_line ? "-" + n.end_line : "") : "")));
    if (n.signature) inspector.append(el("pre", "insp-sig mono", n.signature));

    const addEdgeSection = (title, list, isOut) => {
      inspector.append(el("div", "insp-sec-title", title + " (" + list.length + ")"));
      if (!list.length) { inspector.append(el("div", "insp-meta", "None")); return; }
      const wrap = el("div", "edge-list");
      list.forEach((e) => {
        const otherId = isOut ? e.target : e.source, other = nodeById.get(otherId);
        const btn = el("button", "edge-item");
        btn.append(el("span", "mono", trunc(other ? (other.label || otherId) : otherId, 28)));
        btn.append(el("span", "edge-item-meta", [e.kind || e.label || "edge", e.heuristic ? "heur" : "", e.line ? "L" + e.line : ""].filter(Boolean).join(" \u00b7 ")));
        btn.addEventListener("click", () => { selectNode(otherId); panToNode(otherId); });
        wrap.append(btn);
      });
      inspector.append(wrap);
    };
    addEdgeSection("Incoming", inEdges.get(id) || [], false);
    addEdgeSection("Outgoing", outEdges.get(id) || [], true);
  };

  const selectNode = (id) => { selectedId = id && nodeById.has(id) ? id : null; renderInspector(selectedId); updateVisualState(); };

  const fitView = () => {
    if (!pos.size) { tx = 0; ty = 0; scale = 1; applyTransform(); return; }
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    pos.forEach((p) => { minX = Math.min(minX, p.x); minY = Math.min(minY, p.y); maxX = Math.max(maxX, p.x + NW); maxY = Math.max(maxY, p.y + NH); });
    const rect = canvasWrap.getBoundingClientRect();
    scale = Math.max(0.2, Math.min(1.5, Math.min(rect.width / Math.max(1, maxX - minX + 120), rect.height / Math.max(1, maxY - minY + 120))));
    tx = (rect.width - (maxX - minX) * scale) / 2 - minX * scale;
    ty = (rect.height - (maxY - minY) * scale) / 2 - minY * scale;
    applyTransform();
  };

  let panStart = null;
  canvasWrap.addEventListener("pointerdown", (ev) => {
    if (ev.button !== 0 || ev.target.closest(".node")) return;
    canvasWrap.classList.add("panning"); panStart = { px: ev.clientX, py: ev.clientY, tx, ty };
  });
  window.addEventListener("pointermove", (ev) => {
    if (!panStart) return;
    tx = panStart.tx + (ev.clientX - panStart.px); ty = panStart.ty + (ev.clientY - panStart.py); applyTransform();
  });
  window.addEventListener("pointerup", () => { panStart = null; canvasWrap.classList.remove("panning"); });
  canvasWrap.addEventListener("wheel", (ev) => {
    ev.preventDefault();
    const rect = canvasWrap.getBoundingClientRect(), mx = ev.clientX - rect.left, my = ev.clientY - rect.top;
    const next = Math.max(0.15, Math.min(3.5, scale * (ev.deltaY < 0 ? 1.12 : 0.89)));
    tx = mx - (mx - tx) * (next / scale); ty = my - (my - ty) * (next / scale); scale = next; applyTransform();
  }, { passive: false });

  const zoomBy = (factor) => {
    const rect = canvasWrap.getBoundingClientRect(), cx = rect.width / 2, cy = rect.height / 2;
    const next = Math.max(0.15, Math.min(3.5, scale * factor));
    tx = cx - (cx - tx) * (next / scale); ty = cy - (cy - ty) * (next / scale); scale = next; applyTransform();
  };
  btnZoomIn.addEventListener("click", () => zoomBy(1.2));
  btnZoomOut.addEventListener("click", () => zoomBy(0.83));
  btnFit.addEventListener("click", fitView);
  btnReset.addEventListener("click", () => {
    initialPos.forEach((p, id) => {
      pos.set(id, { x: p.x, y: p.y });
      const g = nodeEls.get(id); if (g) g.setAttribute("transform", "translate(" + p.x + "," + p.y + ")");
    });
    edgeEls.forEach((item) => item.path.setAttribute("d", edgePathD(item.edge)));
    updateClusters();
    searchQuery = ""; searchInput.value = ""; showHeuristics = true; btnHeur.classList.add("active");
    cyclesOnly = false; btnCycles.classList.remove("active"); selectNode(null); fitView();
  });
  btnHeur.addEventListener("click", () => { showHeuristics = !showHeuristics; btnHeur.classList.toggle("active", showHeuristics); updateVisualState(); });
  btnCycles.addEventListener("click", () => { cyclesOnly = !cyclesOnly; btnCycles.classList.toggle("active", cyclesOnly); updateVisualState(); });
  btnTheme.addEventListener("click", () => { root.setAttribute("data-theme", root.getAttribute("data-theme") === "dark" ? "light" : "dark"); });
  searchInput.addEventListener("input", () => { searchQuery = searchInput.value; updateVisualState(); });
  window.addEventListener("keydown", (ev) => {
    if (ev.key === "/" && document.activeElement !== searchInput) { ev.preventDefault(); searchInput.focus(); searchInput.select(); }
    else if (ev.key === "Escape") { searchQuery = ""; searchInput.value = ""; searchInput.blur(); selectNode(null); }
    else if (ev.key === "0" && document.activeElement !== searchInput) { fitView(); }
  });

  const showBanner = (title, message, items) => {
    bannerCard.textContent = "";
    bannerCard.append(el("h2", "banner-title", title), el("p", "banner-msg", message));
    if (items && items.length) {
      const ul = el("ul", "cand-list");
      items.forEach((c) => {
        const text = typeof c === "string" ? c : [c.label || c.name || c.key || c.path || JSON.stringify(c), c.kind ? "(" + c.kind + ")" : "", c.path && c.path !== c.label ? c.path : ""].filter(Boolean).join(" ");
        ul.append(el("li", "mono", text));
      });
      bannerCard.append(ul);
    }
    banner.classList.remove("hidden");
  };

  if (data.ambiguous) showBanner("Ambiguous target", "Multiple candidates matched " + (data.target ? "\u201c" + data.target + "\u201d" : "the requested target") + ". Narrow your query to one of:", candidates);
  else if (data.found === false) showBanner("Target not found", "No matching symbol or file was found for " + (data.target ? "\u201c" + data.target + "\u201d." : "this query."));
  else if (!nodes.length) showBanner("Empty graph", "No nodes to display for mode \u201c" + (data.mode || "deps") + "\u201d" + (data.target ? " (" + data.target + ")." : "."));

  updateVisualState();
  requestAnimationFrame(fitView);
})();
"""


def format_html(payload: Dict[str, Any]) -> str:
    """Render a codemap graph payload into a self-contained interactive HTML document."""
    normalized = _normalize_payload(payload)
    mode = normalized["mode"]
    target = normalized["target"]
    title_raw = f"codemap graph \u00b7 {mode}" + (f" \u00b7 {target}" if target else "")
    escaped_title = _safe_html_text(title_raw)
    escaped_json = _safe_json_for_script(normalized)
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f'<meta http-equiv="Content-Security-Policy" content="{_CSP}">\n'
        f"<title>{escaped_title}</title>\n"
        f"<style>{_CSS}</style>\n"
        "</head>\n"
        "<body>\n"
        '<div id="app"></div>\n'
        f'<script id="codemap-graph-data" type="application/json">{escaped_json}</script>\n'
        f"<script>{_JS}</script>\n"
        "</body>\n"
        "</html>\n"
    )
