// Runs the viewer script of a built page against a minimal fake DOM: visits every route, then checks
// the two modes, the code view and its margin, the outline and notes toggles and the help panel.
// Usage: node tests/viewer_smoke.js page.html   (prints a JSON summary; exits 1 on an error)
"use strict";
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const pageDir = path.dirname(path.resolve(process.argv[2]));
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
let vmCtx = null;
const body = el("body");
const head = el("head");
function loadScriptEl(c) {
  if (c && c.src && vmCtx) {
    const chunkPath = path.join(pageDir, c.src);
    if (fs.existsSync(chunkPath)) {
      vm.runInContext(fs.readFileSync(chunkPath, "utf8"), vmCtx);
    } else if (typeof c.onerror === "function") {
      c.onerror();
    }
  }
}
head.appendChild = (c) => { head._kids.push(c); loadScriptEl(c); };
body.appendChild = (c) => { body._kids.push(c); loadScriptEl(c); };
const document = {
  getElementById(id) { if (id === "lantern-data") return { textContent: data }; return els[id] || (els[id] = el(id)); },
  createElement(tag) { const e = el("x"); e.tagName = String(tag || "DIV").toUpperCase(); return e; },
  addEventListener(n, f) { on(listeners.document, n, f); }, body, head, title: "", activeElement: null,
};
const location = { hash: "" };
const store = {};
// the interaction log: what the page would send to a helper, and the databases it opens
const posted = [], opened = [];
const window = {
  addEventListener(n, f) { on(listeners.window, n, f); }, removeEventListener() {}, innerWidth: 1400, innerHeight: 900,
  localStorage: { getItem(k) { return k in store ? store[k] : null; }, setItem(k, v) { store[k] = String(v); } },
  LANTERN_LOG_ENDPOINT: "helper", fetch(u, o) { posted.push(...JSON.parse(o.body)); return { catch() {} }; },
  indexedDB: { open(n) { opened.push(n); return {}; } },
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
vmCtx = vm.createContext({ document, location, window, console, setTimeout, clearTimeout, Date, Math, JSON });
vm.runInContext(js, vmCtx);
const D = JSON.parse(data);
function html2(e) { return e.innerHTML + (e._kids || []).map(html2).join(""); }
function fire(target, n, ev) { (target[n] || []).forEach((f) => f(ev)); }
function key(k, extra) {
  fire(listeners.document, "keydown", Object.assign({ key: k, code: "", metaKey: false, ctrlKey: false, shiftKey: false, altKey: false,
    preventDefault() {}, stopPropagation() {}, target: body }, extra || {}));
  flush();
}
function visit(h) { els.view._kids = []; location.hash = h; fire(listeners.window, "hashchange", {}); flush(); }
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
  if (!html2(els.view) || !els.crumbs.innerHTML || !els.panel.innerHTML) empty.push(r);
}
const checks = {};
try {
  // the structure view keeps a file in the structure view; the pipeline keeps it in the pipeline
  if (layerIds.length) {
    const f = D.files.find((x) => x.layer && x.concept);
    visit("#l/" + f.layer); visit("#f/" + f.path);
    checks.buildCrumbs = els.crumbs.innerHTML.includes("Architecture");
    visit("#c/" + f.concept); visit("#f/" + f.path);
    checks.flowCrumbs = !els.crumbs.innerHTML.includes("Architecture");
    visit("#L");
    checks.layerPanel = els.panel.innerHTML.length > 0;
  }
  // a file opens straight to its code, and the code carries its margin
  visit("#f/" + D.files[0].path);
  checks.fileCode = /class="code/.test(html2(els.view));
  checks.margin = /class="margin/.test(html2(els.view));
  const sym = Object.keys(D.symbols).find((s) => D.symbols[s].p) || Object.keys(D.symbols)[0];
  if (sym) { visit("#s/" + sym); checks.symbolCode = /class="code/.test(html2(els.view)); }
  // Canvas is the default layout; switch to Panes to verify outline and right-pane toggles
  visit("#");
  checks.defaultCanvas = body.classList.contains("canvas");
  key("v");
  checks.panesSwitch = !body.classList.contains("canvas") && /"layout":"panes"/.test(store["lantern.prefs"] || "");
  // O hides and shows the outline; A hides and shows the notes
  key("o"); const hidden = body.classList.contains("no-outline");
  key("o"); checks.outlineToggle = hidden && !body.classList.contains("no-outline");
  key("a"); const bare = body.classList.contains("bare");
  key("a"); checks.notesToggle = bare && !body.classList.contains("bare");
  // ] folds the right pane and the choice is kept
  key("]"); const folded = body.classList.contains("no-panel") && /"panel":false/.test(store["lantern.prefs"] || "");
  key("]"); checks.panelToggle = folded && !body.classList.contains("no-panel");
  // the help panel
  fire(els["help-btn"]._l, "click", {}); flush();
  checks.help = els.panel.innerHTML.includes("How to read");
  key("Escape");
} catch (e) { errors.push("checks: " + (e.stack || e).toString().split("\n").slice(0, 4).join(" | ")); }
// the canvas layout: V switches back and is kept, every route renders again, i and Esc open and close the details
const cvEmpty = [];
try {
  visit("#");
  key("v");
  checks.canvasLayout = body.classList.contains("canvas") && /"layout":"canvas"/.test(store["lantern.prefs"] || "");
  for (const r of routes) {
    try { visit(r); } catch (e) { errors.push("canvas " + r + ": " + (e.stack || e).toString().split("\n").slice(0, 3).join(" | ")); continue; }
    if (!html2(els.view) || !els.crumbs.innerHTML || !els.panel.innerHTML) cvEmpty.push(r);
  }
  visit("#c/" + Object.keys(D.concepts)[0]);
  // Details (i) slides in the right-side explanation sheet; Esc closes it
  key("i"); const opened = body.classList.contains("sheet");
  key("Escape"); checks.canvasDetails = opened && !body.classList.contains("sheet");
  key("v"); checks.panesBack = !body.classList.contains("canvas");
} catch (e) { errors.push("canvas: " + (e.stack || e).toString().split("\n").slice(0, 4).join(" | ")); }
empty.push(...cvEmpty.map((r) => "canvas " + r));
// every logged event names this project and commit, and the log database is this project's own
const commit = (D.project.commit || "").slice(0, 12);
checks.logPerProject = posted.length > 0 && posted.every((e) => e.project === D.project.title && e.commit === commit) &&
  opened.length > 0 && opened.every((n) => n === "lantern-log:" + D.project.title + ":" + (commit || "none"));
const bad = Object.keys(checks).filter((k) => checks[k] === false);
console.log(JSON.stringify({ routes: routes.length, empty, errors: errors.slice(0, 10), nerrors: errors.length, checks, bad }));
process.exit(empty.length || errors.length || bad.length ? 1 : 0);
