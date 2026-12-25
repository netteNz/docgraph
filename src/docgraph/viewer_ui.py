"""
Shared viewer UI for the static (visualize.py) and live (serve.py) graph pages.

Both templates are .format() strings, so these blocks are inserted as format
arguments (single braces here, never re-formatted). Everything below assumes
the host template has already defined: `data`, `bucketColors`, `svg`,
`zoomBehavior`, `width`, `height`, `sizeScale`, `defs`, `node`, `link`,
`legend`, `tooltip` — and calls `addArrowMarkers(defs)` once, uses `linkColor`
/ `linkOpacity` / `linkDash` / `linkMarker` / `nodeStroke` / `nodeStrokeWidth`
/ `nodeDash` when building links and nodes, `positionLinks(link)` in its tick
handler, and `addViewerLegend(legend, data)` then `initViewerUi()` after the
legend rows for buckets exist.
"""

RESOLUTION_CSS = """
  /* ── shared viewer UI ───────────────────────────────────────────────── */
  #legend { top: 52px; max-height: calc(100vh - 360px); overflow-y: auto; padding-right: 8px; }
  #legend div.toggle { cursor: pointer; user-select: none; }
  #legend div.toggle:hover { opacity: 1; }
  #legend div.toggle.off { opacity: 0.35; text-decoration: line-through; }

  /* `#legend div` (flex) outranks the plain #provSection rule: hide it until a query runs */
  #legend #provSection { display: none; }

  #searchBox { position: fixed; top: 14px; left: 14px; width: 250px; z-index: 12; }
  #searchBox input {
    width: 100%; font-family: inherit; font-size: 12px; background: #0d1117; color: #c9d1d9;
    border: 1px solid #30363d; border-radius: 6px; padding: 6px 9px;
  }
  #searchBox input:focus { outline: none; border-color: #58a6ff; }
  #searchResults {
    display: none; margin-top: 3px; background: rgba(22, 27, 34, 0.98);
    border: 1px solid #30363d; border-radius: 6px; max-height: 260px; overflow-y: auto;
    font-size: 11.5px; box-shadow: 0 4px 20px rgba(0,0,0,0.5);
  }
  #searchResults .hit { padding: 5px 9px; cursor: pointer; color: #8b949e; word-break: break-all; }
  #searchResults .hit:hover, #searchResults .hit.active { background: #1f2630; color: #e6edf3; }
  #searchResults .hit .flag { color: #f85149; margin-left: 4px; }

  #detail {
    display: none; position: fixed; left: 14px; bottom: 36px; width: 330px;
    max-height: 42vh; overflow-y: auto; z-index: 11; font-size: 11.5px; line-height: 1.55;
    background: rgba(22, 27, 34, 0.97); border: 1px solid #30363d; border-radius: 8px;
    padding: 10px 12px; box-shadow: 0 4px 20px rgba(0,0,0,0.5);
  }
  #detail b.title { color: #e6edf3; font-size: 12.5px; padding-right: 18px; display: block; }
  #detail .meta { color: #8b949e; font-size: 11px; margin-bottom: 6px; word-break: break-all; }
  #detail .close {
    position: absolute; top: 6px; right: 8px; background: none; border: none;
    color: #8b949e; font-size: 16px; cursor: pointer; line-height: 1;
  }
  #detail .close:hover { color: #e6edf3; }
  #detail h4 {
    margin: 9px 0 3px; font-size: 10px; text-transform: uppercase;
    letter-spacing: 0.06em; color: #6e7681; font-weight: 600;
  }
  #detail .row { padding: 1px 0; word-break: break-all; color: #8b949e; }
  #detail .chip {
    display: inline-block; font-size: 9.5px; padding: 0 5px; border-radius: 8px;
    border: 1px solid currentColor; margin-right: 5px; line-height: 1.5;
  }
  #detail a[data-focus] { color: #58a6ff; cursor: pointer; text-decoration: none; }
  #detail a[data-focus]:hover { text-decoration: underline; }
  #detail details summary { cursor: pointer; color: #8b949e; }
  #detail .warn { color: #d29922; }
  #detail .bad { color: #f85149; }
"""

RESOLUTION_JS = """
// ── shared viewer UI: resolution findings, toggles, search, detail panel ──────
const methodColors = {
  exact: "#bc8cff", rooted: "#d2a8ff", suffix: "#a5d6ff", basename: "#79c0ff", scoped: "#3fb950", depth: "#f0883e",
};
const methodLabels = {
  exact: "exact path", rooted: "repo-root path", suffix: "path-suffix match", basename: "unique basename",
  scoped: "scoped to doc's subtree", depth: "shallowest-path tiebreak",
};
const AMBIGUOUS_RING = "#f85149", HUB_RING = "#d29922", SUPPRESSED = "#6e7681";

const esc = s => String(s).replace(/[&<>"']/g, c => (
  {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
const nodeId = e => (typeof e === "object" ? e.id : e);
const LINK_COLOR = "#839AAF";
const isCodeEdge = l => l.kind === "code_ref" || l.kind === "code_ref_suppressed" || l.kind === "link";

function linkColor(l) {
  if (l.kind === "code_ref") return methodColors[l.method] || "#bc8cff";
  if (l.kind === "code_ref_suppressed") return SUPPRESSED;
  if (l.kind === "link") return LINK_COLOR;
  return "#49576A";
}
function linkOpacity(l) {
  if (l.kind === "code_ref") return 0.6;
  if (l.kind === "link") return 0.66;
  return l.kind === "code_ref_suppressed" ? 0.45 : 0.7;
}
function linkDash(l) {
  if (l.kind === "structural") return "3,3";
  return l.kind === "code_ref_suppressed" ? "2,3" : null;
}
function linkMarker(l) {
  if (l.kind === "code_ref") return `url(#arrow-${l.method || "exact"})`;
  if (l.kind === "link") return "url(#arrow-link)";
  return l.kind === "code_ref_suppressed" ? "url(#arrow-suppressed)" : null;
}
function nodeStroke(d) {
  if (d.ambiguous > 0) return AMBIGUOUS_RING;
  return d.hub_refs > 0 ? HUB_RING : "#0d1117";
}
function nodeStrokeWidth(d) { return (d.ambiguous > 0 || d.hub_refs > 0) ? 2.5 : 1; }
function nodeDash(d) { return d.hub_refs > 0 ? "3,2" : null; }

// Directional (code_ref) edges get an arrowhead; the line is shortened to the
// target node's rim so the head isn't hidden under the circle.
function addArrowMarkers(defs) {
  const colors = Object.assign({}, methodColors, {suppressed: SUPPRESSED, link: LINK_COLOR});
  Object.entries(colors).forEach(([k, c]) => {
    defs.append("marker").attr("id", "arrow-" + k)
      .attr("viewBox", "0 0 10 10").attr("refX", 10).attr("refY", 5)
      .attr("markerWidth", 7).attr("markerHeight", 7)
      .attr("markerUnits", "userSpaceOnUse").attr("orient", "auto")
      .append("path").attr("d", "M0,1 L10,5 L0,9 z").attr("fill", c);
  });
}
function positionLinks(sel) {
  sel.each(function(l) {
    let x2 = l.target.x, y2 = l.target.y;
    if (isCodeEdge(l)) {
      const dx = x2 - l.source.x, dy = y2 - l.source.y, len = Math.hypot(dx, dy) || 1;
      const r = radius(l.target) + 2;
      x2 -= dx / len * r; y2 -= dy / len * r;
    }
    this.setAttribute("x1", l.source.x); this.setAttribute("y1", l.source.y);
    this.setAttribute("x2", x2); this.setAttribute("y2", y2);
  });
}

// ── visibility toggles (legend rows) ─────────────────────────────────────────
const hiddenKeys = new Set();
const edgeKey = l => (l.kind === "code_ref" ? "method:" + (l.method || "exact")
  : l.kind === "code_ref_suppressed" ? "suppressed" : l.kind);

function applyVisibility() {

  const edges = data.links.filter(l=>!hiddenKeys.has(edgeKey(l)) && allowed(l.source) && allowed(l.target));
  const ids=neighborhood(edges);
  const nodeHidden=d=>!allowed(d)||(ids&&!ids.has(d.id));
  shown=data.nodes.filter(d=>!nodeHidden(d));
  node.attr("display", d => (nodeHidden(d) ? "none" : null));
  const visible = edges.filter(l=>!nodeHidden(l.source)&&!nodeHidden(l.target));
  legend.selectAll(".domain small").text(list=>list.filter(d=>!nodeHidden(d)).length+"/"+list.length);
  data.nodes.forEach(d=>d.backlinks=0);
  visible.forEach(l=>{if(l.kind==="link")l.target.backlinks++});
  const active = new Set(visible);
  link.attr("display", l => active.has(l) ? null : "none");
  adjNodes.forEach(set => set.clear());
  visible.forEach(l => {
    adjNodes.get(nodeId(l.source)).add(nodeId(l.target));
    adjNodes.get(nodeId(l.target)).add(nodeId(l.source));
  });
  sim.force("link").links(visible);
  data.nodes.forEach(d=>d.degree=adjNodes.get(d.id).size);
  ranked=[...shown].sort((a,b)=>b.degree-a.degree);
  repaint();
  sim.alpha(0.22).restart();
  persist();
  d3.select("#stats").text(shown.length+" nodes · "+visible.length+" edges · / search · F fit · G global");
  toggles.forEach((sel, key) => sel.classed("off", hiddenKeys.has(key)));
  try { localStorage.setItem(storageKey, JSON.stringify([...hiddenKeys])); } catch {}
}

const storageKey = "docgraph:" + data.graphId;
const toggles = new Map();
function preset(mode) {
  const keys = ["link", "colocation", "structural", "suppressed",
    ...Object.keys(methodColors).map(m => "method:" + m), ...data.links.map(edgeKey)];
  new Set(keys).forEach(key => {
    const show = mode === "All" || key === "link" ||
      (mode === "Explicit links + code" && key.startsWith("method:"));
    if (show) hiddenKeys.delete(key); else hiddenKeys.add(key);
  });
  applyVisibility();
}
function makeToggle(sel, key) {
  toggles.set(key, sel);
  sel.classed("toggle", true).attr("title", "click to show/hide").on("click", function() {
    if (hiddenKeys.has(key)) hiddenKeys.delete(key); else hiddenKeys.add(key);
    d3.select(this).classed("off", hiddenKeys.has(key));
    applyVisibility();
  });
}

function resolutionTooltip(d) {
  const parts = [];
  const res = d.resolved || {};
  const resBits = Object.keys(methodColors).filter(m => res[m])
    .map(m => `<span style="color:${methodColors[m]}">${res[m]} ${m}</span>`);
  if (resBits.length) parts.push("code refs: " + resBits.join(" · "));
  if (d.ambiguous > 0) {
    const ex = (d.ambiguous_samples || []).map(s => `${esc(s.mention)} (${s.candidates})`).join(", ");
    parts.push(`<span style="color:${AMBIGUOUS_RING}">${d.ambiguous} ambiguous, no edge</span>: ${ex}`);
  }
  if (d.dead > 0) parts.push(`${d.dead} dead (no such file)`);
  if (d.hub_refs > 0) {
    parts.push(`<span style="color:${HUB_RING}">hub-skipped: ${d.hub_refs} resolved refs dropped whole</span>`);
  }
  parts.push('<span style="color:#6e7681">click for details</span>');
  return "<br>" + parts.join("<br>");
}

function addViewerLegend(legend, data) {
  const present = new Set(data.links.filter(l => l.kind === "code_ref").map(l => l.method || "exact"));
  const hasSuppressed = data.links.some(l => l.kind === "code_ref_suppressed");
  const nAmb = data.nodes.filter(n => n.ambiguous > 0).length;
  const nHub = data.nodes.filter(n => n.hub_refs > 0).length;
  const count = f => data.links.filter(f).length;

  const line = (color, dash, text, key) => {
    const row = legend.append("div");
    row.append("span").style("width", "14px").style("height", "0")
      .style("border-top", `2px ${dash} ${color}`).style("display", "inline-block");
    row.append("span").text(text).style("color", "#8b949e");
    makeToggle(row, key);
  };
  const ring = (color, dash, text) => {
    const row = legend.append("div");
    row.append("span").style("width", "10px").style("height", "10px").style("border-radius", "50%")
      .style("display", "inline-block").style("border", `2px ${dash} ${color}`);
    row.append("span").text(text).style("color", "#8b949e");
  };

  legend.append("div").attr("class", "sectionTitle").text("edges");
  for (const label of ["All", "Explicit links", "Explicit links + code"]) {
    legend.append("div").append("button").text(label).on("click", () => preset(label));
  }
  const nColoc = count(l => l.kind === "colocation");
  if (nColoc) line("#484f58", "solid", `same folder (${nColoc})`, "colocation");
  const nLink = count(l => l.kind === "link");
  if (nLink) line(LINK_COLOR, "solid", `doc link / [[wikilink]] (${nLink})`, "link");
  const nStruct = count(l => l.kind === "structural");
  if (nStruct) line("#6e7681", "dashed", `structural tie (${nStruct})`, "structural");

  if (!present.size && !hasSuppressed && !nAmb && !nHub) return;
  legend.append("div").attr("class", "sectionTitle").text("code ref resolution  →");
  Object.keys(methodColors).filter(m => present.has(m)).forEach(m => {
    const n = count(l => l.kind === "code_ref" && (l.method || "exact") === m);
    line(methodColors[m], "solid", `${methodLabels[m]} (${n})`, "method:" + m);
  });
  if (hasSuppressed) {
    line(SUPPRESSED, "dotted", `dropped by hub rule (${count(l => l.kind === "code_ref_suppressed")} shown)`, "suppressed");
  }
  if (nAmb) ring(AMBIGUOUS_RING, "solid", `doc w/ ambiguous refs (${nAmb})`);
  if (nHub) ring(HUB_RING, "dashed", `hub-skipped doc (${nHub})`);
}

// ── detail panel ─────────────────────────────────────────────────────────────
const detailEl = d3.select("body").append("div").attr("id", "detail");
function closeDetail() { legend.style("display",prefs.sidebar?null:"none");delete prefs.selected; repaint();persist(); detailEl.style("display", "none"); }

function chip(method) {
  const c = methodColors[method] || "#8b949e";
  return `<span class="chip" style="color:${c}">${esc(method)}</span>`;
}
function focusLink(path) {
  return data.nodes.some(n => n.id === path)
    ? `<a data-focus="${esc(path)}">${esc(path)}</a>` : esc(path);
}

function openDetail(d) {
  const refs = d.refs || [];
  const resolved = refs.filter(r => r.status === "resolved");
  const ambiguous = refs.filter(r => r.status === "ambiguous");
  const dead = refs.filter(r => r.status === "dead");
  const inbound = data.links.filter(l => l.kind === "code_ref" && nodeId(l.target) === d.id);
  const h = [];
  h.push(`<button class="close" title="close (Esc)">×</button>`);
  h.push(`<b class="title">${esc(d.title)}</b>`);
  h.push(`<div class="meta">${esc(d.path)}<br>${esc(d.bucket)} · ~${(d.tokens || 0).toLocaleString()} tokens</div>`);

  if (d.hub_refs > 0) {
    h.push(`<div class="warn">Hub-skipped: ${d.hub_refs} distinct resolved refs exceeded the per-doc cap, so none became edges.</div>`);
  }
  if (resolved.length) {
    h.push(`<h4>resolves to (${resolved.length})</h4>`);
    resolved.forEach(r => h.push(`<div class="row">${chip(r.method)}${esc(r.mention)} → ${focusLink(r.target)}</div>`));
  }
  if (ambiguous.length) {
    h.push(`<h4 class="bad">ambiguous — no edge (${ambiguous.length})</h4>`);
    ambiguous.forEach(r => h.push(`<div class="row"><span class="bad">${esc(r.mention)}</span> · ${r.candidates} same-name files, no unique winner</div>`));
  }
  if (dead.length) {
    h.push(`<details><summary>${dead.length} dead refs (no such file)</summary>`
      + dead.map(r => `<div class="row">${esc(r.mention)}</div>`).join("") + `</details>`);
  }
  if (inbound.length) {
    h.push(`<h4>referenced by (${inbound.length})</h4>`);
    inbound.forEach(l => h.push(`<div class="row">${chip(l.method || "exact")}${focusLink(nodeId(l.source))}</div>`));
  }
  if (d.code && !refs.length && !inbound.length && !(d.hub_refs > 0)) {
    h.push(`<div class="row">No code-reference findings for this file.</div>`);
  }
  detailEl.html(h.join("")).style("display", "block").node().scrollTop = 0;
  inspect(d);
}

detailEl.on("click", e => {
  if (e.target.closest(".close")) { closeDetail(); return; }
  const a = e.target.closest("[data-focus]");
  if (a) focusNode(a.dataset.focus);
});

function focusNode(id) {
  if(!byPath.has(id))return;
  if(!shown.includes(byPath.get(id))){
    leave();hiddenKeys.delete("folder:"+domain(byPath.get(id)));
    prefs.Health="All";d3.select("#atlasHealth").property("value","All");applyVisibility();
  }
  const d = data.nodes.find(n => n.id === id);
  if (!d || d.x === undefined) return;
  const k = Math.max(d3.zoomTransform(svg.node()).k, 1.2);
  svg.transition().duration(reduced?0:500).call(
    zoomBehavior.transform,
    d3.zoomIdentity.translate(width / 2 - d.x * k, height / 2 - d.y * k).scale(k));
  openDetail(d);
  const rest = typeof restingStroke === "function" ? restingStroke : nodeStroke;
  node.filter(n => n.id === id).raise()
    .transition().duration(200).attr("stroke", "#e6edf3").attr("stroke-width", 4)
    .transition().delay(700).duration(400)
    .attr("stroke", n => rest(n)).attr("stroke-width", n => nodeStrokeWidth(n));
}

// ── search + keyboard + click wiring ─────────────────────────────────────────
function initViewerUi() {
  let saved;
  try { saved = JSON.parse(localStorage.getItem(storageKey)); } catch {}
  if (Array.isArray(saved)) {
    saved.forEach(k => hiddenKeys.add(k));
    applyVisibility();
  } else preset(data.obsidian ? "Explicit links" : "All");
  const box = d3.select("body").append("div").attr("id", "searchBox");
  const input = box.append("input").attr("placeholder", "Find file…   ( / )").attr("spellcheck", "false");
  const results = box.append("div").attr("id", "searchResults");
  let hits = [], active = 0;

  const render = () => {
    results.html("");
    results.style("display", hits.length ? "block" : "none");
    hits.forEach((n, i) => {
      const row = results.append("div").attr("class", "hit" + (i === active ? " active" : ""));
      row.append("span").text(n.path);
      if (n.ambiguous > 0) row.append("span").attr("class", "flag").text("● ambiguous");
      row.on("click", () => pick(n));
    });
  };
  const pick = n => { results.style("display", "none"); input.property("value", ""); hits = []; focusNode(n.id); };

  input.on("input", () => {
    const q = input.property("value").trim().toLowerCase();
    hits = q ? data.nodes.filter(n => n.path.toLowerCase().includes(q)).slice(0, 12) : [];
    active = 0; render();
  });
  input.on("keydown", e => {
    if (e.key === "ArrowDown" && hits.length) { active = (active + 1) % hits.length; render(); e.preventDefault(); }
    else if (e.key === "ArrowUp" && hits.length) { active = (active - 1 + hits.length) % hits.length; render(); e.preventDefault(); }
    else if (e.key === "Enter" && hits[active]) pick(hits[active]);
    else if (e.key === "Escape") { input.property("value", ""); hits = []; render(); input.node().blur(); }
    e.stopPropagation();
  });

  document.addEventListener("keydown", e => {
    const tag = document.activeElement && document.activeElement.tagName;
    if (e.key === "/" && tag !== "INPUT" && tag !== "TEXTAREA") { e.preventDefault(); input.node().focus(); }
    else if (e.key === "Escape" && tag !== "INPUT") closeDetail();
  });

  node.on("click", (e, d) => { e.stopPropagation(); openDetail(d); });
  svg.on("click", () => closeDetail());
}
"""

RESOLUTION_CSS += """
:root {
  --ink:#10151D; --panel:#19212C; --field:#232F3E; --line:#435369;
  --text:#EDF2F4; --muted:#B1C1D1; --focus:#8CE5D5;
  color-scheme:dark;
}
#controls input,#searchBox input {background:var(--ink);color:var(--text);border-color:var(--line)}
#controls button,#searchResults .hit.active,#searchResults .hit:hover {background:var(--field);color:var(--text);border-color:var(--line)}
#searchResults,#tooltip,#pack {background:var(--panel);color:var(--text);border-color:var(--line)}
#legend div:not(.off),#stats {opacity:1}
#legend .domain i {font-size:16px;font-style:normal;line-height:16px}
#legend small,#detail .meta,#detail .row,#stats,#tooltip .meta,#searchResults .hit,#status,input::placeholder {color:var(--muted);opacity:1}
#legend .domain small {font-variant-numeric:tabular-nums}
#legend button:focus-visible,#atlas button:focus-visible,#detail button:focus-visible,
#legend select:focus-visible,#controls :focus-visible,#searchBox input:focus-visible {
  outline:2px solid var(--focus);outline-offset:2px;
}

#legend,#detail,#controls {background:var(--panel);border:1px solid #344355;border-radius:12px;padding:14px;color:var(--text);box-shadow:0 8px 30px #0003}
#legend {width:210px;top:62px;max-height:calc(100vh - 140px);scrollbar-width:thin}
#legend button,#detail button,#atlas button,#legend select {background:var(--field);color:var(--text);border:1px solid var(--line);border-radius:6px;font:12px Segoe UI;padding:5px 8px;cursor:pointer}
#legend button:hover,#atlas button:hover,#detail button:hover {border-color:var(--focus)}
#legend label {display:flex;justify-content:space-between;align-items:center;margin:6px 0}
#legend .sectionTitle {color:var(--muted);margin:15px 0 8px}
#legend .domain {justify-content:space-between}
#legend .domain span {flex:1}
#atlas {position:fixed;left:275px;top:14px;z-index:15;display:flex;gap:5px}
#detail {left:auto;right:14px;max-height:62vh;width:min(330px,85vw);z-index:20}
#detail a {color:var(--focus)}
#mini {position:fixed;right:14px;bottom:42px;background:var(--panel);border:1px solid var(--line);border-radius:8px;cursor:move;z-index:8}
#graph {background:var(--ink)}
#graph .caption {font:500 12px Segoe UI;fill:var(--text);paint-order:stroke;stroke:var(--ink);stroke-width:4;pointer-events:none}
@media(max-width:950px){#atlas{top:52px;left:14px}#legend{top:90px;max-height:55vh}#controls{max-width:40vw}#searchBox{width:42vw}}
@media(max-width:620px){#controls{top:auto;bottom:24px;max-width:85vw}#detail{bottom:130px}#mini{bottom:145px}#stats{font-size:10px}}
"""

RESOLUTION_JS += r"""
const stateKey = storageKey + ":atlas1";
let prefs = {Color:"Folder",Size:"Connectivity",Labels:"Auto",Health:"All",positions:{},mini:innerWidth>950,sidebar:innerWidth>950};
try { Object.assign(prefs, JSON.parse(localStorage.getItem(stateKey))); } catch {}
const palette = new Map(Object.entries({Work:"#FFB581",Wiki:"#80C5FF",Circuits:"#54E1C2",Main:"#C3A2FF",
  "Local LLM Lab":"#F5DD75","Job Prep":"#F994CF",Templates:"#C4E584",TryHackMe:"#FF7281",Root:"#C2CED9"}));
const byPath = new Map(data.nodes.map(d=>[d.id,d]));
const domain = d=>d.path.includes("/") ? d.path.split("/")[0] : "Root";
const domains = [...new Set(data.nodes.map(domain))].sort();
const reduced = matchMedia("(prefers-reduced-motion: reduce)").matches;
let localRoot, depth=1, previousView, hover, captions, mini, toolbar, ready=false, pendingFit=false;
let shown=[], saveTimer, frame, ranked=[];
const selected = ()=>byPath.get(prefs.selected);
const camera = ()=>d3.zoomTransform(svg.node());
const radius = d=>d.radius || 8;
const recent = d=>d.modified*1000>Date.now()-86400000;
const isolated = d=>!d.code && !d.incoming.length && !d.outgoing.length;
const issues = d=>Object.entries(d.issues||{});
function group(d){
  if(prefs.Color==="Tag") return d.tags?.[0] || "Untagged";
  if(prefs.Color==="Bucket") return d.bucket;
  if(prefs.Color==="Connectivity") return d.degree>9?"Hub":d.degree>2?"Connected":d.degree?"Leaf":"Isolated";
  return domain(d);
}
function tint(d){
  const key=group(d);
  if(prefs.Color==="Bucket") return bucketColors[key]?.fill || "#C2CED9";
  if(prefs.Color==="Connectivity") return ({Hub:"#FFB581",Connected:"#54E1C2",Leaf:"#80C5FF",Isolated:"#C2CED9"})[key];
  return palette.get(key)||d3.hsl(Math.abs([...key].reduce((h,c)=>(31*h+c.charCodeAt(0))|0,0))%360,.72,.65).formatHex();
}
function persist(){
  if(!ready)return;
  clearTimeout(saveTimer);
  saveTimer=setTimeout(save,180);
}
function save(){
  if(!ready)return;
  if(!localRoot){
    prefs.positions=Object.fromEntries(data.nodes.map(d=>[d.id,[d.x,d.y,!!d.pinned]]));
    const {x,y,k}=camera();
    prefs.view=[x,y,k,innerWidth,innerHeight];
  }
  try{localStorage.setItem(stateKey,JSON.stringify(prefs))}catch{}
}
function restore(v){
  svg.call(zoomBehavior.transform,d3.zoomIdentity.translate(v[0],v[1]).scale(v[2]));
}
function fit(){
  if(!shown.length)return;
  const left=innerWidth>950&&prefs.sidebar?270:10;
  const right=innerWidth<=950?0:Math.max(...["#detail","#pack","#controls","#mini"].map(id=>{
    const rect=document.querySelector(id)?.getBoundingClientRect();
    return rect?.width && rect.left>innerWidth/2 ? innerWidth-rect.left+10:0;
  }));
  const w=innerWidth-left-right,h=innerHeight-(innerWidth<620?210:100);
  const x=d3.extent(shown,d=>d.x), y=d3.extent(shown,d=>d.y);
  const k=Math.max(.05,Math.min(2,.70*w/(x[1]-x[0]+50),.70*h/(y[1]-y[0]+50)));
  restore([left+w/2-k*(x[0]+x[1])/2,60+h/2-k*(y[0]+y[1])/2,k]);
}
function allowed(d){
  return !hiddenKeys.has("folder:"+domain(d)) && (prefs.Health==="All" ||
    (prefs.Health==="Isolated"?isolated(d):prefs.Health==="Recent"?recent(d):issues(d).length));
}
function neighborhood(edges){
  if(!localRoot)return null;
  const ids=new Set([localRoot]);
  for(let i=0;i<depth;i++){
    const prev=new Set(ids);
    for(const {source:a,target:b} of edges){
      if(prev.has(a.id))ids.add(b.id);
      if(prev.has(b.id))ids.add(a.id);
    }
  }
  return ids;
}
function repaint(){
  const score=d=>prefs.Size==="Backlinks"?d.backlinks:prefs.Size==="Length"?d.tokens:d.degree;
  const scale=d3.scaleSqrt().domain([0,d3.max(shown,score)||1]).range([5,22]);
  data.nodes.forEach(d=>d.radius=prefs.Size==="Uniform"?9:scale(score(d)||0));
  node.attr("r",radius).attr("fill",tint)
    .style("stroke",d=>selected()===d?"white":issues(d).length?"#FFE048":isolated(d)?"#DCE5F0":null)
    .style("stroke-width",d=>selected()===d?3:issues(d).length?2:null)
    .style("stroke-dasharray",d=>isolated(d)?"3 2":null)
    .style("filter",d=>recent(d)?"drop-shadow(0 0 5px #22d3ee88)":null);
  sim.force("collide").radius(d=>radius(d)+9);
  render();
}
function render(){
  if(ready&&!frame)frame=requestAnimationFrame(drawOverlay);
}
function drawOverlay(){
  frame=null;
  const t=camera(), boxes=[], labels=[];
  for(const d of new Set([hover,selected(),...ranked])){
    if(!d || ((d===hover||d===selected())&&!shown.includes(d)))continue;
    const important=d===hover||d===selected();
    if(!important && (prefs.Labels==="Hidden" || (prefs.Labels==="Auto" && t.k<1 &&
      labels.length>=(t.k<.5?10:35))))break;
    const x=t.applyX(d.x),y=t.applyY(d.y)+radius(d)*t.k+14;
    const title=d.caption;
    const half=title.length*3.8+6;
    if(x<0||y<0||x>innerWidth||y>innerHeight||boxes.some(b=>Math.abs(b.y-y)<18&&Math.abs(b.x-x)<half+b.half))continue;
    boxes.push({x,y,half}); labels.push({x,y,title});
  }
  captions.selectAll("text").data(labels).join("text").attr("x",d=>d.x).attr("y",d=>d.y).text(d=>d.title);
  if(!prefs.mini||!shown.length)return;
  const ctx=mini.node().getContext("2d");
  ctx.clearRect(0,0,164,104);
  const [a,b]=d3.extent(shown,d=>d.x),[c,e]=d3.extent(shown,d=>d.y);
  const k=Math.min(150/(b-a+1),90/(e-c+1));
  mini.datum({a,c,k});
  shown.forEach(d=>{ctx.fillStyle=tint(d);ctx.fillRect(7+(d.x-a)*k,7+(d.y-c)*k,2,2)});
  ctx.strokeStyle="#8CE5D5";
  ctx.strokeRect(7+(t.invertX(0)-a)*k,7+(t.invertY(0)-c)*k,innerWidth*k/t.k,innerHeight*k/t.k);
}


function button(parent,text,fn){
  return parent.append("button").text(text).on("click",fn);
}
function pin(d,on){
  d.pinned=on;d.fx=on?d.x:null;d.fy=on?d.y:null;persist();
}
function leave(){
  if(!localRoot)return;
  for(const d of data.nodes){
    const pos=prefs.positions[d.id];
    if(pos&&!d.pinned){d.x=pos[0];d.y=pos[1];d.vx=d.vy=0}
  }
  localRoot=null;
  toolbar.select(".back").style("display","none");
  applyVisibility();sim.alpha(.002);restore(previousView);
}
function inspect(d){
  if(innerWidth<=950)legend.style("display","none");
  prefs.selected=d.id;
  repaint();persist();
  const panel=detailEl.insert("section",":scope > h4,:scope > details,:scope > .row");
  panel.append("p").text([domain(d),...(d.tags||[]).map(t=>"#"+t),d.modified?new Date(d.modified*1000).toLocaleString():""].filter(Boolean).join(" · "));
  button(panel,d.pinned?"Unpin":"Pin",()=>{pin(d,!d.pinned);openDetail(d)});
  for(const n of [1,2,3])button(panel,n+" hop"+(n>1?"s":""),()=>{
    if(!localRoot){save();previousView=prefs.view}
    localRoot=d.id;depth=n;
    toolbar.select(".back").style("display",null);
    applyVisibility();fit();
  });
  if(data.vault&&!d.code){
    panel.append("p").append("a").attr("href","obsidian://open?vault="+encodeURIComponent(data.vault)+"&file="+encodeURIComponent(d.path)).text("Open in Obsidian ↗");
    const pre=panel.append("details");
    pre.append("summary").text("Preview");
    pre.on("toggle",async function(){
      if(!this.open||this.querySelector("p"))return;
      const body=pre.append("p").style("white-space","pre-wrap").style("overflow-wrap","anywhere");
      try{const res=await fetch("/preview?path="+encodeURIComponent(d.path));body.text((await res.json()).text||"Unavailable")}catch{body.text("Unavailable")}
    });
  }
  for(const [title,items] of [["Backlinks",d.incoming],["Outgoing",d.outgoing]]){
    panel.append("h4").text(title+" · "+items.length);
    items.forEach(n=>panel.append("div").attr("class","row").html(focusLink(n.id)));
  }
  for(const [name,v] of issues(d))panel.append("div").attr("class","warn").text(v.kind+" · "+name+" "+v.matches.join(", "));
}
function setupAtlas(){
  toolbar=d3.select("body").append("div").attr("id","atlas");
  const layout=()=>{
    legend.style("display",prefs.sidebar?null:"none");
    mini.style("display",prefs.mini?null:"none");render();persist();
  };
  button(toolbar,"☰ Graph",()=>{prefs.sidebar=!prefs.sidebar;layout()});
  button(toolbar,"Fit · F",fit);
  button(toolbar,"Map",()=>{prefs.mini=!prefs.mini;layout()});
  button(toolbar,"← Global",leave).attr("class","back").style("display","none");
  mini=d3.select("body").append("canvas").attr("id","mini").attr("width",164).attr("height",104);
  mini.on("pointerdown",function(e){this.setPointerCapture(e.pointerId)})
    .on("pointermove",function(e,m){
      if(!m||!this.hasPointerCapture(e.pointerId))return;
      const k=camera().k;
      restore([innerWidth/2-k*(m.a+(e.offsetX-7)/m.k),innerHeight/2-k*(m.c+(e.offsetY-7)/m.k),k]);
    });
  if(innerWidth<=950)prefs.sidebar=prefs.mini=false;
  layout();
  captions=svg.append("g").attr("class","caption").attr("text-anchor","middle");
  legend.append("strong").text("Graph settings");
  for(const [name,options] of Object.entries({Color:["Folder","Tag","Connectivity","Bucket"],Size:["Connectivity","Backlinks","Length","Uniform"],Labels:["Auto","Always","Hidden"],Health:["All","Isolated","Recent","Unresolved"]})){
    const input=legend.append("label").text(name).append("select").attr("id","atlas"+name);
    input.selectAll("option").data(options).join("option").text(v=>v);
    input.property("value",prefs[name]).on("change",function(){
      prefs[name]=this.value;applyVisibility();if(name==="Health")fit();persist();
    });
  }
  legend.append("div").attr("class","sectionTitle").text("Domains");
  for(const [key,list] of [...d3.group(data.nodes,domain)].sort((a,b)=>b[1].length-a[1].length)){
    const row=legend.append("div").attr("class","domain");
    row.append("i").style("color",palette.get(key)||tint(list[0])).text("●");
    row.append("span").text(key);
    row.append("small").datum(list);
    makeToggle(row,"folder:"+key);
  }
  const unpin=()=>data.nodes.forEach(d=>pin(d,false));
  button(legend,"Unpin all",unpin);
  button(legend,"Reset layout",()=>{
    leave();unpin();data.nodes.forEach(d=>{d.x=d.y=NaN;d.vx=d.vy=0});
    sim.nodes(data.nodes);pendingFit=true;sim.alpha(1).restart();
  });
  data.nodes.forEach(d=>{
    d.caption=d.title.length>29?d.title.slice(0,28)+"…":d.title;
    d.incoming=[];d.outgoing=[];
    const pos=prefs.positions[d.id];
    if(pos){[d.x,d.y]=pos;pin(d,pos[2])}
  });
  data.links.filter(l=>l.kind==="link").forEach(({source,target})=>{
    source.outgoing.push(target);target.incoming.push(source);
  });
  for(const d of data.nodes){
    const near=[...d.incoming,...d.outgoing].filter(n=>prefs.positions[n.id]);
    if(!prefs.positions[d.id]&&near.length){d.x=d3.mean(near,n=>n.x)+10;d.y=d3.mean(near,n=>n.y)+10}
  }
  const angle=d=>domains.indexOf(domain(d))*2*Math.PI/domains.length;
  sim.force("x",d3.forceX(d=>width/2+440*Math.cos(angle(d))).strength(.075))
     .force("y",d3.forceY(d=>height/2+340*Math.sin(angle(d))).strength(.075))
     .force("charge").strength(-185);
  sim.force("link").distance(100).strength(.13);
  svg.on("dblclick.zoom",null);
  zoomBehavior.on("zoom.atlas",e=>{if(e.sourceEvent)pendingFit=false;render();persist()});
  sim.on("tick.atlas",render).on("end.atlas",()=>{if(pendingFit)fit();pendingFit=false;persist()});
  node.attr("fill-opacity",1).on("mouseover.atlas",(e,d)=>{
    hover=d;render();
    link.style("stroke",l=>l.source===d?"#5eead4":l.target===d?"#fbbf24":null)
      .style("opacity",l=>l.source===d||l.target===d?1:.1);
  }).on("mouseout.atlas",()=>{hover=null;link.style("stroke",null).style("opacity",null);render()});
  window.addEventListener("pagehide",save);
  const narrow=matchMedia("(max-width:950px)");
  narrow.addEventListener("change",e=>{
    prefs.sidebar=prefs.mini=!e.matches;layout();fit();
  });
  window.addEventListener("resize",fit);
  document.addEventListener("keydown",e=>{
    if(e.target.matches("input,textarea,select")||e.ctrlKey||e.metaKey)return;
    if(e.key==="f")fit();
    if(e.key==="g")leave();
  });
}
function startAtlas(){
  ready=true;
  const v=prefs.view;
  if(v&&v[3]===innerWidth&&v[4]===innerHeight)restore(v);
  else pendingFit=true;
  sim.stop().alpha(v ? .035 : 1).tick(v?3:120);
  if(selected())openDetail(selected());
  if(pendingFit)fit();
  sim.alpha(reduced ? .001 : .012).alphaDecay(.06).restart();
  render();
}
"""
