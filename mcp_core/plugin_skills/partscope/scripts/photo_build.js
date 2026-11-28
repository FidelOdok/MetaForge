#!/usr/bin/env node
// Partscope build helper: deterministic code shared with the Partscope artifact.
// Turns a photo reading (or datasheet-extracted spec) into sourced sizes, a geometry description G and a CadQuery script.
// Usage:
//   node photo_build.js photo case.json      case = {rec:{manufacturer,mpn,title?,packageText?}, meta, known, reading, similar?}
//   node photo_build.js datasheet case.json  case = {rec, spec}   (spec = datasheet extraction: {family, package_name, geometry, sources, datasheet})
// Prints JSON: {status:"ok", scale?, spec, G, ext, assumptions, script} or {status:"needs", needs, reading_notes}.
"use strict";
const NOLEAD = /^(QFN|VQFN|WQFN|UQFN|DFN|TDFN|WDFN|UDFN|SON|WSON|VSON|USON|X2SON|LGA|HVQFN|TQFN)$/i;

const GULL2 = /^(SOIC|SO|SSOP|TSSOP|HTSSOP|MSOP|VSSOP|TSOP|QSOP)$/i;

const GULL4 = /^(LQFP|TQFP|QFP|HTQFP|VQFP)$/i;

const BGA = /^(BGA|TFBGA|LFBGA|UFBGA|VFBGA|FBGA|WLCSP|CSP)$/i;

const DEF_H = { QFN: 0.9, VQFN: 0.9, WQFN: 0.75, UQFN: 0.55, DFN: 0.8, SON: 0.8, WSON: 0.75, LGA: 0.86, SOIC: 1.5, SO: 1.5, SSOP: 1.75, TSSOP: 1.0, HTSSOP: 1.0, MSOP: 0.95, VSSOP: 0.9, LQFP: 1.5, TQFP: 1.0, QFP: 2.2, BGA: 1.2 };

function lastSeg(s) { return String(s).split(/[\\/:]/).pop().replace(/\.(step|stp|wrl)$/i, ""); }

function parsePackage(texts) {
  // 1. KiCad footprint style names, e.g. LGA-14_3x2.5mm_P0.5mm, QFN-16-1EP_3x3mm_P0.5mm, SOIC-8_3.9x4.9mm_P1.27mm, R_0603_1608Metric
  for (const t of texts) {
    const seg = lastSeg(t);
    let m = seg.match(/^(R|C|L|D|LED|Fuse)_(\d{4})_(\d{2})(\d{2})Metric/i);
    if (m) {
      const L = +m[3] / 10, W = +m[4] / 10, type = m[1].toUpperCase();
      return { kind: "chip", X: L, Z: W, H: Math.min(W, L <= 1.0 ? 0.35 : L <= 1.6 ? 0.45 : 0.6), chip: type, basis: "footprint name " + seg, dimsFrom: "name", hAssumed: true, label: type + " " + m[2] + " (" + m[3].replace(/^0/, "") + m[4] + " metric)" };
    }
    m = seg.match(/^([A-Za-z]+)-(\d+)(-\d+EP)?_(\d+(?:\.\d+)?)x(\d+(?:\.\d+)?)mm(?:_P(\d+(?:\.\d+)?)mm)?/);
    if (m) {
      const fam = m[1].toUpperCase(), pins = +m[2], X = +m[4], Z = +m[5], p = m[6] ? +m[6] : null, ep = !!m[3];
      let kind = NOLEAD.test(fam) ? "nolead" : GULL2.test(fam) ? "gull2" : GULL4.test(fam) ? "gull4" : BGA.test(fam) ? "bga" : null;
      if (!kind) continue;
      const famKey = fam in DEF_H ? fam : (Object.keys(DEF_H).sort((a, b) => b.length - a.length).find((k) => fam.endsWith(k)) || fam);
      return { kind, fam, pins, X, Z, H: DEF_H[famKey] || 1.0, pitch: p, ep, basis: "footprint name " + seg, dimsFrom: "name", hAssumed: true,
        label: fam + "-" + pins + ", " + X + " × " + Z + " mm" + (p ? ", " + p + " mm pitch" : "") };
    }
  }
  // 2. Package codes in descriptions / image names: nominal JEDEC outlines
  const all = texts.join(" ").toUpperCase();
  let m;
  if (/SOT-?223/.test(all)) return { kind: "sot223", X: 3.5, Z: 6.5, H: 1.6, pins: 4, pitch: 2.3, basis: "package code SOT-223 in the part record", dimsFrom: "nominal", hAssumed: true, label: "SOT-223" };
  if (/SC-?70-?6|SOT-?363/.test(all)) return { kind: "gull2", fam: "SC-70", pins: 6, X: 1.25, Z: 2.0, H: 0.95, pitch: 0.65, ext: 0.45, basis: "package code SC-70-6 in the part record", dimsFrom: "nominal", hAssumed: true, label: "SC-70-6" };
  if ((m = all.match(/(T?SOT)-?23(-THIN)?-?([356])?(?![0-9])/))) {
    const pins = m[3] ? +m[3] : 3, thin = !!m[2] || m[1] === "TSOT";
    return { kind: "sot23", fam: (thin ? "TSOT" : "SOT") + "-23", pins, X: pins === 3 ? 1.3 : 1.6, Z: 2.9, H: thin ? 0.87 : (pins === 3 ? 1.0 : 1.1), pitch: 0.95, ext: 0.6,
      basis: "package code " + (thin ? "SOT-23-THIN" : "SOT-23") + (m[3] ? "-" + m[3] : "") + " in the part record", dimsFrom: "nominal", hAssumed: true, label: (thin ? "SOT-23 thin" : "SOT-23") + "-" + pins };
  }
  if ((m = all.match(/SOIC-?(8|14|16)(?![0-9])/))) {
    const n = +m[1], Z = { 8: 4.9, 14: 8.65, 16: 9.9 }[n];
    return { kind: "gull2", fam: "SOIC", pins: n, X: 3.9, Z, H: 1.5, pitch: 1.27, basis: "package code SOIC-" + n + " in the part record", dimsFrom: "nominal", hAssumed: true, label: "SOIC-" + n + " narrow" };
  }
  if ((m = all.match(/\b(0201|0402|0603|0805|1206|1210)\b/)) && /RESIST|CAPACIT|INDUCT|FERRITE|MLCC|THICK FILM|THIN FILM/.test(all)) {
    const dims = { "0201": [0.6, 0.3], "0402": [1.0, 0.5], "0603": [1.6, 0.8], "0805": [2.0, 1.25], "1206": [3.2, 1.6], "1210": [3.2, 2.5] }[m[1]];
    const type = /CAPACIT|MLCC/.test(all) ? "C" : /INDUCT|FERRITE/.test(all) ? "L" : "R";
    return { kind: "chip", X: dims[0], Z: dims[1], H: Math.min(dims[1], 0.6), chip: type, basis: "EIA size code " + m[1] + " in the part record", dimsFrom: "nominal", hAssumed: true, label: m[1] + " chip" };
  }
  return null;
}

function buildG(sp) {
  const g = (sp && sp.geometry) || {}, F = String((sp && sp.family) || "").toUpperCase();
  const num = (k) => (typeof g[k] === "number" && isFinite(g[k]) && g[k] > 0 ? g[k] : null);
  const int = (k) => (Number.isInteger(g[k]) && g[k] >= 0 ? g[k] : null);
  const miss = (keys) => keys.filter((k) => num(k) == null);
  const A = [];
  const G = { family: F, body: null, z0: 0, inlays: [], inlay_t: 0.02, boxes: [], cyl: null };
  const grid = (n, p) => Array.from({ length: n }, (_, i) => (i - (n - 1) / 2) * p);
  if (F === "CYLINDER") {
    const D = num("diameter_mm"), H = num("height_mm");
    if (!D || !H) return { missing: miss(["diameter_mm", "height_mm"]) };
    G.cyl = [D, H]; A.push("modelled as a plain cylinder; terminals and features not modelled");
    return { G, A, ext: [D, D, H] };
  }
  const L = num("body_length_mm"), W = num("body_width_mm"), H = num("height_mm");
  if (!L || !W || !H) return { missing: miss(["body_length_mm", "body_width_mm", "height_mm"]) };
  G.body = [L, W, H];
  if (F === "BOX" || F === "BGA" || !F) { A.push(F === "BGA" ? "balls not modelled; outline only" : "outline box only; features not modelled"); return { G, A, ext: [L, W, H] }; }
  if (F === "CHIP") {
    let t = num("terminal_length_mm");
    if (!t) { t = +(0.2 * L).toFixed(3); A.push("end-cap length " + t + " mm assumed (20 % of length; not printed)"); }
    for (const sx of [-1, 1]) G.boxes.push([sx * (L / 2 - t / 2), 0, H / 2, t, W, H]);
    return { G, A, ext: [L, W, H] };
  }
  if (F === "NOLEAD") {
    const p = num("pitch_mm"), pl = num("pad_length_mm"), pw = num("pad_width_mm"), nL = int("pads_per_long_side"), nS = int("pads_per_short_side");
    const m = miss(["pitch_mm", "pad_length_mm", "pad_width_mm"]);
    if (nL == null || nS == null || nL + nS === 0) m.push("pads_per_long_side / pads_per_short_side");
    if (m.length) return { missing: m };
    let inset = typeof g.pad_inset_mm === "number" && g.pad_inset_mm >= 0 ? g.pad_inset_mm : null;
    if (inset == null) { inset = 0; A.push("pads drawn flush with the body edge (inset not printed)"); }
    if (num("pins") && num("pins") !== 2 * (nL + nS)) A.push("pin count " + g.pins + " differs from 2 × (" + nL + " + " + nS + ") pads; check the drawing");
    for (const x of grid(nL, p)) for (const s of [-1, 1]) G.inlays.push([x, s * (W / 2 - inset - pl / 2), pw, pl]);
    for (const y of grid(nS, p)) for (const s of [-1, 1]) G.inlays.push([s * (L / 2 - inset - pl / 2), y, pl, pw]);
    const el = num("exposed_pad_length_mm"), ew = num("exposed_pad_width_mm");
    if (el && ew) G.inlays.push([0, 0, el, ew]);
    A.push("pads modelled as 0.02 mm inlays flush with the underside (pad thickness not printed)");
    return { G, A, ext: [L, W, H] };
  }
  if (F === "GULL2" || F === "GULL4") {
    const p = num("pitch_mm"), span = num("lead_span_mm"), m = miss(["pitch_mm", "lead_span_mm"]);
    const a = F === "GULL2" ? (int("pads_side_a") ?? int("pads_per_long_side")) : int("pads_per_long_side");
    const b = F === "GULL2" ? (int("pads_side_b") ?? int("pads_per_long_side")) : int("pads_per_short_side");
    if (a == null || b == null || a + b === 0) m.push(F === "GULL2" ? "pads_side_a / pads_side_b" : "pads_per_long_side / pads_per_short_side");
    if (m.length) return { missing: m };
    if (span <= W) return { missing: ["lead_span_mm (must exceed the body width)"] };
    let lw = num("lead_width_mm"); if (!lw) { lw = +(p * 0.45).toFixed(3); A.push("lead width " + lw + " mm assumed (not printed)"); }
    let lt = num("lead_thickness_mm"); if (!lt) { lt = 0.15; A.push("lead thickness 0.15 mm assumed (not printed)"); }
    let so = num("standoff_mm"); if (!so) { so = 0.05; A.push("standoff 0.05 mm assumed (not printed)"); }
    G.z0 = so;
    const yS = Math.max(lt, (H - so) * 0.4 + so);
    const lead = (pos, side, rowAlongX, e) => {
      const sh = e * 0.45, ft = e * 0.55;
      if (rowAlongX) { const y0 = side * W / 2; return [[pos, y0 + side * sh / 2, yS, lw, sh, lt], [pos, y0 + side * sh, yS / 2, lw, lt, yS], [pos, y0 + side * (sh + ft / 2), lt / 2, lw, ft, lt]]; }
      const x0 = side * L / 2; return [[x0 + side * sh / 2, pos, yS, sh, lw, lt], [x0 + side * sh, pos, yS / 2, lt, lw, yS], [x0 + side * (sh + ft / 2), pos, lt / 2, ft, lw, lt]];
    };
    const e1 = (span - W) / 2;
    if (F === "GULL2") {
      // Rows with unequal lead counts (SOT-23-3, SOT-23-5): both rows share one grid; the shorter row takes the ends or the middle.
      const N = Math.max(a, b, a + b === 3 ? 3 : 0), full = grid(N, p);
      const pick = (n) => (n === N ? full : n === 1 ? [full[Math.floor(N / 2)]] : n === N - 1 && N === 3 ? [full[0], full[2]] : grid(n, p));
      if (a !== b) A.push("lead positions on the shorter row follow the SOT-23 convention; check the drawing");
      for (const x of pick(a)) G.boxes.push(...lead(x, -1, true, e1));
      for (const x of pick(b)) G.boxes.push(...lead(x, 1, true, e1));
      return { G, A, ext: [L, span, H] };
    }
    const spanL = num("lead_span_length_mm") || (span - W + L);
    if (!num("lead_span_length_mm") && L !== W) A.push("lead length on the short sides assumed equal to the long sides");
    for (const x of grid(a, p)) for (const s of [-1, 1]) G.boxes.push(...lead(x, s, true, e1));
    for (const y of grid(b, p)) for (const s of [-1, 1]) G.boxes.push(...lead(y, s, false, (spanL - L) / 2));
    return { G, A, ext: [spanL, span, H] };
  }
  return { missing: ["a supported family"] };
}

const REF = {
  ruler_mm: [10, "ruler: pixels per 10 mm"],
  header_2_54mm: [2.54, "0.1 in (2.54 mm) pin header pitch"],
  jst_ph: [2.0, "JST PH series, 2.0 mm pitch"],
  jst_xh: [2.5, "JST XH series, 2.5 mm pitch"],
  jst_sh: [1.0, "JST SH series, 1.0 mm pitch"],
};

const STD_PITCH = [0.4, 0.5, 0.65, 0.8, 0.95, 1.0, 1.27, 2.0, 2.54];

function photoScale(rd, texts, pkg, sim) {
  const bp = rd.body_px || {}, t = rd.terminals || {};
  const Lp = +bp.length > 0 ? +bp.length : 0, Wp = +bp.width > 0 ? +bp.width : 0, Dp = +t.diameter_px > 0 ? +t.diameter_px : 0;
  const given = {};
  for (const d of Array.isArray(rd.metadata_dims) ? rd.metadata_dims : []) {
    if (!d || typeof d.value !== "number" || !(d.value > 0) || typeof d.quote !== "string" || !/\d/.test(d.quote)) continue;
    if (!texts.some((x) => x && x.includes(d.quote))) continue;   // a value counts only if its quote is really in the text
    if (!given[d.field]) given[d.field] = { v: d.value, src: "“" + d.quote.slice(0, 80) + "”" };
  }
  const c = [];
  const push = (mm, px, basis, rank, axis) => { if (mm > 0 && px > 0) c.push({ s: mm / px, basis, rank, axis: axis || "length" }); };
  // given L and W are matched to the photo's long and short sides
  const gl = given.body_length_mm, gw = given.body_width_mm;
  if (gl && gw && gw.v > gl.v) { given.body_length_mm = gw; given.body_width_mm = gl; }
  push(given.body_length_mm && given.body_length_mm.v, Lp, "length " + (given.body_length_mm && given.body_length_mm.src), 1);
  push(given.body_width_mm && given.body_width_mm.v, Wp, "width " + (given.body_width_mm && given.body_width_mm.src), 1, "width");
  push(given.diameter_mm && given.diameter_mm.v, Dp || Lp, "diameter " + (given.diameter_mm && given.diameter_mm.src), 1);
  if (pkg) { push(Math.max(pkg.X, pkg.Z), Lp, "the nominal " + pkg.label + " outline (" + pkg.basis + ")", 2); push(Math.min(pkg.X, pkg.Z), Wp, "the nominal " + pkg.label + " width", 2, "width"); }
  if (sim && sim.L) push(sim.L, Lp, "the similar part " + sim.name + " (" + sim.L + " mm long; " + sim.src + ")", 3);
  if (sim && sim.W) push(sim.W, Wp, "the similar part " + sim.name + " (" + sim.W + " mm wide)", 3, "width");
  for (const r of Array.isArray(rd.references) ? rd.references : []) {
    const ref = r && REF[r.kind]; if (!ref || !(+r.px_per_unit > 0)) continue;
    push(ref[0], +r.px_per_unit, "the " + ref[1] + " seen in the photo (" + r.px_per_unit + " px per " + (r.kind === "ruler_mm" ? "10 mm" : "pitch") + (r.n ? ", measured over " + r.n : "") + ", along the " + (r.axis === "width" ? "width" : "length") + ")", 4, r.axis === "width" ? "width" : "length");
  }
  if (!c.length) return null;
  c.sort((a, b) => a.rank - b.rank);
  // In an angled photo the two sides are foreshortened differently, so the width gets its own scale when a source runs along it.
  const pick = c.find((x) => x.axis === "length") || c[0], pickW = c.find((x) => x.axis === "width") || null;
  return { s: pick.s, basis: pick.basis, sW: pickW ? pickW.s : pick.s, basisW: pickW ? pickW.basis : null, given,
    checks: c.filter((x) => x !== pick && x !== pickW && x.axis === "length").map((x) => ({ basis: x.basis, diff: x.s / pick.s - 1 })) };
}

function photoSpec(rd, sc, pkg, sim) {
  const s = sc.s, g = sc.given, t = rd.terminals || {}, bp = rd.body_px || {};
  const px = (v) => (+v > 0 ? +(+v * s).toFixed(3) : null), pxW = (v) => (+v > 0 ? +(+v * sc.sW).toFixed(3) : null);
  const geo = {}, src = {}, A = [];
  const set = (k, v, from) => { if (v > 0) { geo[k] = v; src[k] = from; } };
  const fromPx = (pxv) => "photo " + pxv + " px × " + s.toFixed(4) + " mm/px";
  const F = String(rd.family || "BOX").toUpperCase();
  if (g.body_length_mm) set("body_length_mm", g.body_length_mm.v, "metadata " + g.body_length_mm.src); else set("body_length_mm", px(bp.length), fromPx(bp.length));
  if (g.body_width_mm) set("body_width_mm", g.body_width_mm.v, "metadata " + g.body_width_mm.src); else {
    set("body_width_mm", pxW(bp.width), "photo " + bp.width + " px × " + sc.sW.toFixed(4) + " mm/px" + (sc.basisW ? " (width scale from " + sc.basisW + ")" : ""));
    if (!sc.basisW && rd.view !== "top") A.push("the width uses the length's scale in a " + (rd.view || "unclear") + " view, so it is probably too small (the side recedes from the camera); a top-down photo or a printed width fixes this");
  }
  if (g.diameter_mm) set("diameter_mm", g.diameter_mm.v, "metadata " + g.diameter_mm.src); else set("diameter_mm", px(t.diameter_px || (F === "CYLINDER" ? bp.length : 0)), fromPx(t.diameter_px || bp.length));
  if (g.height_mm) set("height_mm", g.height_mm.v, "metadata " + g.height_mm.src);
  else if (+bp.height > 0) { set("height_mm", px(bp.height), fromPx(bp.height) + (rd.view === "side" ? "" : " (not an edge-on view)")); if (rd.view !== "side") A.push("height measured from a " + (rd.view || "unclear") + " view, so it may be foreshortened"); }
  else if (sim && sim.H) { set("height_mm", sim.H, "similar part " + sim.name + (sim.hAssumed ? " (typical height, assumed)" : "")); A.push("height taken from the similar part " + sim.name); }
  else if (pkg && pkg.H) { set("height_mm", pkg.H, "typical " + pkg.label + " height, assumed"); A.push("height is the typical " + pkg.label + " height (assumed)"); }
  // pitch: printed > package code > photo snapped to a standard pitch
  if (g.pitch_mm) set("pitch_mm", g.pitch_mm.v, "metadata " + g.pitch_mm.src);
  else if (pkg && pkg.pitch) set("pitch_mm", pkg.pitch, pkg.label + " pitch from " + pkg.basis);
  else if (+t.pitch_px > 0) {
    const raw = t.pitch_px * s, std = STD_PITCH.reduce((a, b) => (Math.abs(b - raw) < Math.abs(a - raw) ? b : a));
    if (Math.abs(std - raw) / std <= 0.12) { set("pitch_mm", std, fromPx(t.pitch_px) + " = " + raw.toFixed(3) + " mm, snapped to the standard " + std + " mm"); A.push("pitch snapped to the standard " + std + " mm (measured " + raw.toFixed(2) + " mm)"); }
    else set("pitch_mm", +raw.toFixed(3), fromPx(t.pitch_px));
  }
  for (const k of ["pins", "pads_per_long_side", "pads_per_short_side", "pads_side_a", "pads_side_b"]) if (Number.isInteger(t[k]) && t[k] >= 0) { geo[k] = t[k]; src[k] = "counted in the photo"; }
  set("pad_length_mm", px(t.pad_length_px), fromPx(t.pad_length_px));
  set("pad_width_mm", px(t.pad_width_px), fromPx(t.pad_width_px));
  set("lead_span_mm", px(t.lead_span_px), fromPx(t.lead_span_px));
  const app = Array.isArray(rd.appearance) ? rd.appearance.filter((a) => a && /^#[0-9a-f]{6}$/i.test(a.hex || "")) : [];
  return {
    sp: { found: true, family: F, package_name: rd.package_name || (pkg && pkg.label) || null, geometry: geo, sources: src,
      datasheet: { url: "", document: "photo", revision: "" },
      material: app.map((a) => ({ part: a.part, text: a.hex + " " + (a.finish || ""), source: "seen in the photo" })), notes: rd.notes || "" },
    A, body: (app.find((a) => a.part === "body" || a.part === "pcb") || {}).hex || null,
  };
}

function cqScript(G, rec, sp) {
  const ds = sp.datasheet || {};
  const fromPhoto = ds.document === "photo";
  const head = "# " + rec.manufacturer + " " + rec.mpn + ", " + (sp.package_name || sp.family) + (fromPhoto ? ": ESTIMATED by Partscope from a photo (not a datasheet drawing)\n" : ": built by Partscope from the datasheet\n") +
    "# " + [ds.url, ds.document, ds.revision].filter(Boolean).join(" ") + "\n" +
    "# Sources per value: " + JSON.stringify(sp.sources || {}).replace(/[\r\n]/g, " ").slice(0, 1500) + "\n";
  return head + [
    "import cadquery as cq",
    "G = " + JSON.stringify(G).replace(/\bnull\b/g, "None").replace(/\btrue\b/g, "True").replace(/\bfalse\b/g, "False"),
    "if G.get(\"cyl\"):",
    "    D, H = G[\"cyl\"]",
    "    result = cq.Workplane(\"XY\").circle(D / 2).extrude(H)",
    "else:",
    "    L, W, H = G[\"body\"]",
    "    z0 = G[\"z0\"]",
    "    result = cq.Workplane(\"XY\").box(L, W, H - z0, centered=(True, True, False)).translate((0, 0, z0))",
    "    if G[\"inlays\"]:",
    "        wp = cq.Workplane(\"XY\")",
    "        for (x, y, sx, sy) in G[\"inlays\"]:",
    "            wp = wp.moveTo(x, y).rect(sx, sy)",
    "        pads = wp.extrude(G[\"inlay_t\"])",
    "        result = result.cut(pads).add(pads)",
    "    for (x, y, z, sx, sy, sz) in G[\"boxes\"]:",
    "        result = result.add(cq.Workplane(\"XY\").box(sx, sy, sz).translate((x, y, z)))",
    "# one compound, so the measured bounding box covers every solid (body, pads and leads)",
    "result = cq.Workplane(\"XY\").newObject([cq.Compound.makeCompound([v for v in result.vals() if isinstance(v, cq.Shape)])])",
    "",
  ].join("\n");
}

function out(o){ process.stdout.write(JSON.stringify(o,null,2)+"\n"); }
const [mode,file]=process.argv.slice(2);
if(!mode||!file){ console.error("usage: photo_build.js photo|datasheet case.json"); process.exit(2); }
const c=JSON.parse(require("fs").readFileSync(file,"utf8"));
const rec=Object.assign({manufacturer:"unknown",mpn:"unnamed-part",title:"",packageText:[]},c.rec||{});
if(mode==="datasheet"){
  const bg=buildG(c.spec);
  if(!bg.G){ out({status:"needs",needs:bg.missing}); process.exit(0); }
  out({status:"ok",spec:c.spec,G:bg.G,ext:bg.ext,assumptions:bg.A,script:cqScript(bg.G,rec,c.spec)}); process.exit(0);
}
if(mode!=="photo"){ console.error("mode must be photo or datasheet"); process.exit(2); }
const rd=c.reading||{};
const texts=[c.meta,c.known,rec.title,...(rec.packageText||[])].filter(Boolean).map(String);
const pkg=parsePackage([c.meta,c.known,...(rec.packageText||[])].filter(Boolean));
const sim=c.similar||null;
const sc=photoScale(rd,texts,pkg,sim);
if(!sc){ out({status:"needs",needs:["a size source: a printed size in the metadata, a similar part with a known size, or a ruler / known connector in the photo"],reading_notes:rd.notes||""}); process.exit(0); }
const ps=photoSpec(rd,sc,pkg,sim);
let bg=buildG(ps.sp), A=ps.A.slice();
if(!bg.G && ps.sp.family!=="BOX" && ps.sp.family!=="CYLINDER"){ A.push("terminals couldn't be read well enough ("+bg.missing.join(", ")+"), so only the outline is modelled"); ps.sp.family="BOX"; bg=buildG(ps.sp); }
if(!bg.G){ out({status:"needs",needs:bg.missing,reading_notes:rd.notes||""}); process.exit(0); }
A=A.concat(bg.A,["every size is an estimate from a photo, not a datasheet value"]);
if(ps.body) bg.G.colour=ps.body;
const worst=sc.checks.reduce((m,x)=>Math.max(m,Math.abs(x.diff)),0);
if(worst>0.15) A.push("size sources disagree by up to "+(worst*100).toFixed(0)+" %; check the scale");
out({status:"ok",scale:{mm_per_px:sc.s,basis:sc.basis,width_mm_per_px:sc.sW,width_basis:sc.basisW,checks:sc.checks},
  confidence:Math.max(0,Math.min(1,+rd.confidence||0)),view:rd.view||"unclear",spec:ps.sp,G:bg.G,ext:bg.ext,assumptions:A,script:cqScript(bg.G,rec,ps.sp)});
