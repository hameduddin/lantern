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
D.files.forEach((f) => { routes.push("#f/" + f.path); routes.push("#code/" + f.path + ":3"); });
Object.keys(D.symbols).slice(0, 400).forEach((s) => routes.push("#s/" + s));
let empty = [];
for (const r of routes) {
  location.hash = r;
  listeners.hashchange();
  if (!els.view.innerHTML || !els.panel.innerHTML || !els.crumbs.innerHTML) empty.push(r);
}
location.hash = "#c/" + Object.keys(D.concepts)[0];
listeners.hashchange();
const sample = { crumbs: els.crumbs.innerHTML, outline: els.outline.innerHTML.length };
console.log(JSON.stringify({ routes: routes.length, empty, sample }));
process.exit(empty.length ? 1 : 0);
