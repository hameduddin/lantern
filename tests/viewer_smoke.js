// Runs the viewer script of a built page against a minimal fake DOM and visits every route.
// Usage: node tests/viewer_smoke.js page.html   (prints a JSON summary; exits 1 on an error)
"use strict";
const fs = require("fs");
const vm = require("vm");
const html = fs.readFileSync(process.argv[2], "utf8");
const dataStart = html.indexOf(">", html.indexOf('id="lantern-data"')) + 1;
const data = html.slice(dataStart, html.indexOf("</script>", dataStart));
const scripts = html.split("<script>");
const js = scripts[scripts.length - 1].split("</script>")[0];

function el(id) {
  return {
    id, innerHTML: "", textContent: "", value: "", hidden: false, scrollTop: 0, checked: true, title: "",
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    addEventListener() {}, querySelector() { return id === "view" ? el("raw") : null; },
    querySelectorAll() { return []; }, appendChild() {}, insertBefore() {}, removeChild() {},
    contains() { return false; }, scrollIntoView() {}, focus() {}, blur() {}, select() {},
  };
}
const els = {};
const listeners = {};
const document = {
  getElementById(id) { if (id === "lantern-data") return { textContent: data }; return els[id] || (els[id] = el(id)); },
  createElement() { return el("x"); }, addEventListener() {}, body: el("body"), title: "", activeElement: null,
};
const location = { hash: "" };
const window = { addEventListener(n, f) { listeners[n] = f; } };
vm.runInNewContext(js, { document, location, window, console });
const D = JSON.parse(data);
const routes = ["#"];
Object.keys(D.concepts).forEach((c) => routes.push("#c/" + c));
// the structure view: all layers, each layer, then files, code and symbols reached from it
const layerIds = D.layer_order || [];
if (layerIds.length) {
  routes.push("#L");
  layerIds.forEach((l) => routes.push("#l/" + l));
}
D.files.forEach((f) => { routes.push("#f/" + f.path); routes.push("#code/" + f.path + ":3"); });
Object.keys(D.symbols).slice(0, 400).forEach((s) => routes.push("#s/" + s));
let empty = [];
for (const r of routes) {
  location.hash = r;
  listeners.hashchange();
  if (!els.view.innerHTML || !els.panel.innerHTML || !els.crumbs.innerHTML) empty.push(r);
}
// a file reached from a layer stays in the structure view; from a concept, in the pipeline view
const modes = {};
if (layerIds.length) {
  const f = D.files.find((x) => x.layer && x.concept);
  location.hash = "#l/" + f.layer;
  listeners.hashchange();
  location.hash = "#f/" + f.path;
  listeners.hashchange();
  modes.build = { crumbs: els.crumbs.innerHTML.includes("How it is built"), outline: els.outline.innerHTML.includes('data-o="l:'),
    panel: els.panel.innerHTML.includes(">layer<") && els.panel.innerHTML.includes(">stage<") };
  location.hash = "#c/" + f.concept;
  listeners.hashchange();
  location.hash = "#f/" + f.path;
  listeners.hashchange();
  modes.flow = { crumbs: !els.crumbs.innerHTML.includes("How it is built"), outline: !els.outline.innerHTML.includes('data-o="l:') };
  location.hash = "#L";
  listeners.hashchange();
  modes.breaks = (els.panel.innerHTML.match(/class="plain brks"/g) || []).length;
}
location.hash = "#c/" + Object.keys(D.concepts)[0];
listeners.hashchange();
const sample = { crumbs: els.crumbs.innerHTML, outline: els.outline.innerHTML.length, modes };
const badModes = layerIds.length && !(modes.build.crumbs && modes.build.outline && modes.build.panel && modes.flow.crumbs && modes.flow.outline);
if (badModes) empty.push("modes: " + JSON.stringify(modes));
console.log(JSON.stringify({ routes: routes.length, empty, sample }));
process.exit(empty.length ? 1 : 0);
