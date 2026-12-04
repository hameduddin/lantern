// Runs the viewer script of a built page against a minimal fake DOM: visits every route, then opens
// the sheet (and its tabs), the jump palette and the outline drawer on a few routes.
// Usage: node tests/viewer_smoke.js page.html   (prints a JSON summary; exits 1 on an error)
"use strict";
const fs = require("fs");
const vm = require("vm");
const html = fs.readFileSync(process.argv[2], "utf8");
const dataStart = html.indexOf(">", html.indexOf('id="lantern-data"')) + 1;
const data = html.slice(dataStart, html.indexOf("</script>", dataStart));
const scripts = html.split("<script>");
const js = scripts[scripts.length - 1].split("</script>")[0];

const listeners = { document: {}, window: {} };
function on(map, n, f) { (map[n] = map[n] || []).push(f); }
function el(id) {
  const attrs = {};
  const cls = new Set();
  const own = {};
  return {
    id, innerHTML: "", textContent: "", value: "", hidden: false, scrollTop: 0, checked: true, title: "", style: {},
    offsetWidth: 0, offsetHeight: 0, offsetTop: 0, tagName: "DIV", parentNode: null,
    classList: { add(...c) { c.forEach((x) => cls.add(x)); }, remove(...c) { c.forEach((x) => cls.delete(x)); },
      toggle(c, on2) { if (on2 === undefined) on2 = !cls.has(c); if (on2) cls.add(c); else cls.delete(c); return on2; }, contains(c) { return cls.has(c); } },
    getAttribute(k) { return k in attrs ? attrs[k] : null; }, setAttribute(k, v) { attrs[k] = String(v); }, removeAttribute(k) { delete attrs[k]; },
    hasAttribute(k) { return k in attrs; },
    addEventListener(n, f) { on(own, n, f); }, removeEventListener() {}, _l: own,
    querySelector() { return null; }, querySelectorAll() { return []; }, _kids: [], appendChild(c) { this._kids.push(c); }, insertBefore() {}, removeChild() {},
    contains() { return false; }, closest() { return null; }, matches() { return false; }, scrollIntoView() {}, focus() {}, blur() {}, select() {}, click() {},
    getBoundingClientRect() { return { left: 0, top: 0, right: 0, bottom: 0, width: 0, height: 0 }; },
  };
}
const els = {};
const body = el("body");
const document = {
  getElementById(id) { if (id === "lantern-data") return { textContent: data }; return els[id] || (els[id] = el(id)); },
  createElement() { return el("x"); }, addEventListener(n, f) { on(listeners.document, n, f); }, body, title: "", activeElement: null,
};
const location = { hash: "" };
const store = {};
const window = {
  addEventListener(n, f) { on(listeners.window, n, f); }, removeEventListener() {}, innerWidth: 1400, innerHeight: 900,
  localStorage: { getItem(k) { return k in store ? store[k] : null; }, setItem(k, v) { store[k] = String(v); } },
};
let timers = [];
function setTimeout(f) { timers.push(f); return timers.length; }
function clearTimeout(i) { if (i && timers[i - 1]) timers[i - 1] = null; }
function flush() {
  for (let round = 0; round < 5; round++) {
    const t = timers; timers = [];
    t.forEach((f) => { if (f) f(); });
  }
  timers = [];
}
vm.runInNewContext(js, { document, location, window, console, setTimeout, clearTimeout, Date, Math, JSON });
const D = JSON.parse(data);
function html2(e) { return e.innerHTML + (e._kids || []).map(html2).join(""); }
function fire(target, n, ev) { (target[n] || []).forEach((f) => f(ev)); }
function key(k, extra) {
  fire(listeners.document, "keydown", Object.assign({ key: k, code: "", metaKey: false, ctrlKey: false, shiftKey: false, altKey: false,
    preventDefault() {}, stopPropagation() {}, target: body }, extra || {}));
  flush();
}
function visit(h) { els.view._kids = []; if (els["sheet-code"]) els["sheet-code"]._kids = []; location.hash = h; fire(listeners.window, "hashchange", {}); flush(); }
// a click on an element carrying one data attribute
function clickData(attr, value) {
  const t = el("click");
  t.setAttribute(attr, value);
  t.closest = (sel) => (sel.indexOf("[" + attr + "]") >= 0 ? t : null);
  fire(listeners.document, "click", { target: t, metaKey: false, ctrlKey: false, preventDefault() {}, stopPropagation() {} });
  flush();
}

const routes = ["#"];
Object.keys(D.concepts).forEach((c) => routes.push("#c/" + c));
const layerIds = D.layer_order || [];
if (layerIds.length) { routes.push("#L"); layerIds.forEach((l) => routes.push("#l/" + l)); }
Object.keys(D.views).filter((k) => k.indexOf("d/") === 0).forEach((k) => routes.push("#" + k));
D.files.forEach((f) => { routes.push("#f/" + f.path); routes.push("#code/" + f.path + ":3"); });
Object.keys(D.symbols).slice(0, 400).forEach((s) => routes.push("#s/" + s));
const empty = [], errors = [];
for (const r of routes) {
  try { visit(r); } catch (e) { errors.push(r + ": " + (e.stack || e).toString().split("\n").slice(0, 3).join(" | ")); continue; }
  if (!html2(els.view) || !els.crumbs.innerHTML || !els.caption.innerHTML) empty.push(r);
}
const checks = {};
try {
  // the structure view keeps a file in the structure view; the pipeline keeps it in the pipeline
  if (layerIds.length) {
    const f = D.files.find((x) => x.layer && x.concept);
    visit("#l/" + f.layer); visit("#f/" + f.path);
    checks.buildCrumbs = els.crumbs.innerHTML.includes("How it is built");
    visit("#c/" + f.concept); visit("#f/" + f.path);
    checks.flowCrumbs = !els.crumbs.innerHTML.includes("How it is built");
  }
  // the sheet on a few routes, with its tabs
  const sym = Object.keys(D.symbols).find((s) => D.symbols[s].p) || Object.keys(D.symbols)[0];
  const sheetRoutes = ["#", D.files[0] ? "#f/" + D.files[0].path : "#", sym ? "#s/" + sym : "#", layerIds.length ? "#L" : "#"];
  checks.sheet = sheetRoutes.map((r) => {
    visit(r);
    if (els.sheet.hidden) key("s");
    const exp = els.panel.innerHTML.length;
    clickData("data-tab", "math");
    const math = els["sheet-math"].innerHTML.length;
    clickData("data-tab", "exp");
    key("s");
    return { route: r, open: exp > 0, math: math > 0, hiddenAfterS: els.sheet.hidden };
  });
  // the actions on a target are listed, disabled until the local helper exists
  if (sym) {
    visit("#s/" + sym);
    if (els.sheet.hidden) key("s");
    checks.actions = /data-act="try"[^>]*disabled/.test(els.panel.innerHTML);
    key("s");
  }
  // the code: abstraction cards for a function, every line for a code route
  if (sym) { visit("#s/" + sym); checks.codeSteps = /cv-card|cv-open|cv-code/.test(html2(els.view)); }
  visit("#code/" + D.files[0].path + ":3");
  checks.codeLines = html2(els.view).includes("cv-code");
  // the palette: open, type, results
  visit("#");
  key("k", { metaKey: true });
  checks.paletteOpen = !els.palette.hidden;
  els["pal-q"].value = (D.files[0].path.split("/").pop() || "a").slice(0, 4);
  (els["pal-q"]._l.input || []).forEach((f) => f({}));
  checks.paletteHits = els["pal-list"].innerHTML.includes("data-pal");
  key("Escape");
  checks.paletteClosed = els.palette.hidden;
  // the drawer on two routes
  checks.drawer = ["#", "#f/" + D.files[0].path].map((r) => {
    visit(r);
    key("o");
    const ok = els.drawer.classList.contains("open") && els.outline.innerHTML.length > 0;
    key("Escape");
    return ok && !els.drawer.classList.contains("open");
  });
  // settings and help render
  key("?"); checks.help = els.help.innerHTML.includes("How to read");
  key("Escape");
  key("l"); key("l"); key("a"); key("a"); key("a");
  checks.keys = true;
} catch (e) { errors.push("checks: " + (e.stack || e).toString().split("\n").slice(0, 4).join(" | ")); }
const bad = Object.keys(checks).filter((k) => {
  const v = checks[k];
  if (Array.isArray(v)) return v.some((x) => x === false || (x && (x.open === false || x.hiddenAfterS === false)));
  return v === false;
});
console.log(JSON.stringify({ routes: routes.length, empty, errors: errors.slice(0, 10), nerrors: errors.length, checks, bad }));
process.exit(empty.length || errors.length || bad.length ? 1 : 0);
