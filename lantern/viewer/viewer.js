/* Lantern viewer. Everything it shows is in the JSON block above it; it never touches the network.
   A full-screen canvas: the diagram of the current level fills the window; chrome appears when needed.
   Levels: overview > concepts (any depth) > a file's functions > the code, in three views: "How it works"
   (concepts and flows), "How it is built" (layers) and "Where it lives" (folders). The URL hash holds
   the place, so Back and Forward work. Blocks show more of their explanation as they grow (semantic
   zoom); arrows explain themselves on hover; the sheet holds the full explanation, the math and the code. */
(function () {
  "use strict";

  var D = JSON.parse(document.getElementById("lantern-data").textContent);
  var FILES = {};
  var SYMS_BY_FILE = {};
  D.files.forEach(function (f, i) { f.i = i; FILES[f.path] = f; SYMS_BY_FILE[i] = []; });
  Object.keys(D.symbols).forEach(function (id) {
    var s = D.symbols[id];
    s.id = id;
    if (SYMS_BY_FILE[s.f]) SYMS_BY_FILE[s.f].push(s);
  });
  var SINGLE_ROOT = D.roots.length === 1 ? D.roots[0] : null;
  D.layers = D.layers || {};
  D.layer_order = D.layer_order || [];
  D.layer_breaks = D.layer_breaks || [];
  D.ext_use = D.ext_use || {};
  D.math = D.math || {};
  var HAS_LAYERS = D.layer_order.length > 0 && !!D.views.L;

  // ---- the folder tree, from the file paths (the same rule as the build: a chain of folders with one
  // subfolder and no files is shown as one box)
  var DIR_SUB = { "": {} }, DIR_FILES = { "": [] };
  D.files.forEach(function (f) {
    var parts = f.path.split("/");
    for (var i = 0; i < parts.length; i++) {
      var d = parts.slice(0, i).join("/");
      if (!DIR_SUB[d]) { DIR_SUB[d] = {}; DIR_FILES[d] = []; }
      if (i < parts.length - 1) DIR_SUB[d][parts.slice(0, i + 1).join("/")] = 1;
      else DIR_FILES[d].push(f.path);
    }
  });
  var HAS_DIRS = !!D.views["d/"];
  function dirName(p) { var i = p.lastIndexOf("/"); return i < 0 ? "" : p.slice(0, i); }
  function collapseDir(d) {
    while (DIR_SUB[d] && Object.keys(DIR_SUB[d]).length === 1 && !DIR_FILES[d].length) d = Object.keys(DIR_SUB[d])[0];
    return d;
  }
  // the folder view that shows folder d (itself, or the box it is collapsed into)
  function dirView(d) {
    if (D.views["d/" + d]) return d;
    var c = collapseDir(d);
    if (D.views["d/" + c]) return c;
    while (d) { d = dirName(d); if (D.views["d/" + d]) return d; }
    return "";
  }
  // the folder view in which file p is a box
  function fileDirView(p) { return dirView(dirName(p)); }

  // ---- settings, kept in localStorage
  var STORE = null;
  try { STORE = window.localStorage || null; } catch (e) { STORE = null; }
  function load(k, dflt) {
    try { var v = STORE && STORE.getItem("lantern." + k); return v ? JSON.parse(v) : dflt; } catch (e) { return dflt; }
  }
  function save(k, v) { try { if (STORE) STORE.setItem("lantern." + k, JSON.stringify(v)); } catch (e) { /* private mode */ } }
  var SET_DEFAULT = { card: true, drawer: true, palette: true, minimap: true, detail: true, glass: true, links: true, tint: "stage", notes: "hover", log: true };
  var SET = load("settings", {});
  Object.keys(SET_DEFAULT).forEach(function (k) { if (SET[k] === undefined) SET[k] = SET_DEFAULT[k]; });
  function saveSettings() { save("settings", SET); }

  // which view a file, code or symbol page belongs to: "flow" (How it works), "build" (How it is
  // built) or "dirs" (Where it lives); set by the last concept, layer or folder page
  var MODE = "flow";
  var lastHash = null;
  var rawMode = false;
  var showCode = false;
  var allLines = false;

  function $(id) { return document.getElementById(id); }
  function qs(root, sel) { return root && root.querySelector ? root.querySelector(sel) : null; }
  function qsa(root, sel) { return root && root.querySelectorAll ? Array.prototype.slice.call(root.querySelectorAll(sel)) : []; }
  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function base(p) { return p.split("/").pop(); }
  function firstSentence(t, n) {
    t = String(t || "").replace(/\s+/g, " ").trim();
    var m = /^(.+?[.!?])(\s|$)/.exec(t);
    var s = m ? m[1] : t;
    n = n || 180;
    return s.length > n ? s.slice(0, n - 3) + "..." : s;
  }
  function clip(t, n) { t = String(t || ""); return t.length > n ? t.slice(0, n - 3) + "..." : t; }
  function staleTag(x) {
    return x && x.stale ? ' <span class="stale" title="The code changed after this explanation was written">may be out of date</span>' : "";
  }
  function shortName(q) { var p = String(q).split("::"); return p[p.length - 1]; }
  function plural(n, w) { return n + " " + w + (n === 1 ? "" : "s"); }
  function later(f, ms) { return setTimeout(f, ms || 0); }
  var raf = (typeof window.requestAnimationFrame === "function") ? function (f) { return window.requestAnimationFrame(f); } : function (f) { return setTimeout(f, 16); };
  function vw() { return window.innerWidth || 1200; }
  function vh() { return window.innerHeight || 800; }

  // a path as small links: each folder opens the folder view with the item highlighted
  function pathCrumb(p, line, end) {
    var parts = p.split("/"), out = [];
    for (var i = 0; i < parts.length - 1; i++) {
      var d = parts.slice(0, i + 1).join("/");
      out.push('<a href="#d/' + esc(d) + '" data-sel="' + esc(p) + '" title="Show this folder in Where it lives">' + esc(parts[i]) + "</a>");
    }
    out.push('<a href="#f/' + esc(p) + '" title="Open the file">' + esc(parts[parts.length - 1]) + "</a>");
    var h = '<span class="pcrumb">' + out.join('<i>/</i>');
    if (line) h += '<i>:</i><a href="#code/' + esc(p) + ":" + line + '">' + line + (end && end !== line ? "&ndash;" + end : "") + "</a>";
    return h + "</span>";
  }
  function foldersOf(paths) {
    var seen = {}, out = [];
    paths.forEach(function (p) { var d = dirName(p) || "."; if (!seen[d]) { seen[d] = 1; out.push(d); } });
    return out;
  }

  // ------------------------------------------------------------------ places
  function conceptPath(id) {
    var out = [];
    while (id != null && D.concepts[id]) { out.unshift(id); id = D.concepts[id].parent; }
    return out;
  }
  function filesUnder(cid) {
    var c = D.concepts[cid], out = c.members.slice();
    c.children.forEach(function (k) { out = out.concat(filesUnder(k)); });
    return out;
  }
  function parse(h) {
    h = (h || "").replace(/^#/, "");
    try { h = decodeURIComponent(h); } catch (e) { /* keep it as it is */ }
    var m;
    if (!h || h === "/") return SINGLE_ROOT ? { t: "concept", id: SINGLE_ROOT } : { t: "top" };
    if ((m = /^c\/(.+)$/.exec(h)) && D.concepts[m[1]]) return { t: "concept", id: m[1] };
    if (h === "L" && HAS_LAYERS) return { t: "layers" };
    if ((m = /^l\/(.+)$/.exec(h)) && D.layers[m[1]] && HAS_LAYERS) return { t: "layer", id: m[1] };
    if ((m = /^d(?:\/(.*))?$/.exec(h)) && HAS_DIRS && DIR_SUB[(m[1] || "").replace(/\/$/, "")]) return { t: "dir", d: (m[1] || "").replace(/\/$/, "") };
    if ((m = /^f\/(.+)$/.exec(h)) && FILES[m[1]]) return { t: "file", path: m[1] };
    if ((m = /^code\/(.+?)(?::(\d+))?$/.exec(h)) && FILES[m[1]]) return { t: "code", path: m[1], line: +(m[2] || 0) };
    if ((m = /^s\/(\d+)$/.exec(h)) && D.symbols[m[1]]) return { t: "symbol", id: m[1] };
    return SINGLE_ROOT ? { t: "concept", id: SINGLE_ROOT } : { t: "top" };
  }
  function modeOf(r) {
    if (r.t === "layers" || r.t === "layer") return "build";
    if (r.t === "dir") return "dirs";
    if (r.t === "top" || r.t === "concept") return "flow";
    if (MODE === "build" && !HAS_LAYERS) return "flow";
    return MODE;
  }
  // the file of a place, if it has one
  function fileOf(r) {
    if (r.t === "file" || r.t === "code") return FILES[r.path];
    if (r.t === "symbol") return D.files[D.symbols[r.id].f];
    return null;
  }
  // the chain of places from the top down to r: [{label, href, level}]
  function chain(r) {
    var out = [];
    var cid = null, file = fileOf(r), sym = r.t === "symbol" ? D.symbols[r.id] : null;
    if (r.t === "concept") cid = r.id;
    if (file) cid = file.concept;
    var mode = modeOf(r);
    if (mode === "build") {
      out.push({ label: "How it is built", href: "#L", level: "layers" });
      var lid = r.t === "layer" ? r.id : (file ? file.layer : null);
      if (lid && D.layers[lid]) out.push({ label: D.layers[lid].title, href: "#l/" + lid, level: "layer", lid: lid });
    } else if (mode === "dirs") {
      out.push({ label: "Where it lives", href: "#d/", level: "folders", dir: "" });
      var d = r.t === "dir" ? r.d : (file ? dirName(file.path) : "");
      if (d) d.split("/").forEach(function (seg, i, all) {
        var dd = all.slice(0, i + 1).join("/");
        out.push({ label: seg, href: "#d/" + dd, level: "folder", dir: dd });
      });
    } else {
      if (!SINGLE_ROOT) out.push({ label: D.project.title, href: "#", level: "overview" });
      conceptPath(cid).forEach(function (c, i) {
        out.push({ label: D.concepts[c].title, href: "#c/" + c, level: i === 0 && SINGLE_ROOT ? "overview" : "concept", id: c });
      });
    }
    if (file) out.push({ label: base(file.path), href: "#f/" + file.path, level: "file", path: file.path });
    if (r.t === "code") out.push({ label: "code", href: "#code/" + file.path, level: "code" });
    if (sym) out.push({ label: shortName(sym.q), href: "#s/" + sym.id, level: "function" });
    return out;
  }
  function go(h) { if (location.hash !== h) location.hash = h; else render(); }
  function up() {
    var c = chain(parse(location.hash));
    if (c.length > 1) { pendingEnter = "out"; go(c[c.length - 2].href); }
  }

  // ------------------------------------------------------------------ cross references
  // content text may mark references as [[name]] (a symbol, a path, a concept or layer id, a folder or
  // an equation label) and quote names in backticks; the build resolves them into D.xref
  var XREF = D.xref || {};
  function xlink(name, label, code) {
    var h = XREF[name];
    var inner = code ? "<code>" + esc(label) + "</code>" : esc(label);
    if (!h) return inner;
    return '<a class="xr" href="' + esc(h) + '" title="' + esc(name) + '">' + inner + "</a>";
  }
  // plain text from content.json as HTML, with its references as links
  function rich(t) {
    var out = "", re = /\[\[([^\]]+)\]\]|`([^`\n]+)`/g, i = 0, m;
    t = String(t || "");
    while ((m = re.exec(t))) {
      out += esc(t.slice(i, m.index));
      out += m[1] ? xlink(m[1].split("|")[0], m[1].split("|").pop(), false) : xlink(m[2], m[2], true);
      i = m.index + m[0].length;
    }
    return out + esc(t.slice(i));
  }
  // the same text without the markup, for short labels
  function flat(t) { return String(t || "").replace(/\[\[([^\]]+)\]\]/g, function (m, x) { return x.split("|").pop(); }).replace(/`/g, ""); }
  function firstLine(t, n) { return firstSentence(flat(t), n); }

  // ------------------------------------------------------------------ the place of a file in all three views
  function locationLine(f, a, b) {
    var rows = ['<span class="tagx">folder</span> ' + pathCrumb(f.path, a, b)];
    if (f.concept && D.concepts[f.concept]) {
      rows.push('<span class="tagx">stage</span> ' + conceptPath(f.concept).map(function (c) {
        return '<a href="#c/' + esc(c) + '">' + esc(D.concepts[c].title) + "</a>";
      }).join(" &rsaquo; "));
    }
    if (f.layer && D.layers[f.layer]) rows.push('<span class="tagx">layer</span> <a href="#l/' + esc(f.layer) + '">' + esc(D.layers[f.layer].title) + "</a>");
    return '<div class="loc"><b>Location</b><br>' + rows.join("<br>") + "</div>";
  }

  // ------------------------------------------------------------------ math
  // where each [IM label] tag sits in the code: label -> [[path, line]], built on first use
  var IM_AT = null;
  function imIndex() {
    if (IM_AT) return IM_AT;
    IM_AT = {};
    D.files.forEach(function (f) {
      if (!f.text || f.text.indexOf("[IM ") < 0) return;
      var lines = f.text.split("\n");
      for (var k = 0; k < lines.length; k++) {
        var re = /\[IM ([A-Za-z0-9_.:\-]+)\]/g, m;
        while ((m = re.exec(lines[k]))) (IM_AT[m[1]] = IM_AT[m[1]] || []).push([f.path, k + 1]);
      }
    });
    return IM_AT;
  }
  function eqBlock(label, focus, here) {
    var e = D.math[label];
    var at = (imIndex()[label] || []).slice();
    if (here) at.sort(function (x, y) { return (x[0] === here ? 0 : 1) - (y[0] === here ? 0 : 1); });
    var impl = at.length ? '<div class="impl small"><span class="muted">Implemented at</span> ' + at.slice(0, 12).map(function (x) {
      return '<a class="implref" href="#code/' + esc(x[0]) + ":" + x[1] + '" data-line="' + x[1] + '" data-path="' + esc(x[0]) + '">' + esc(base(x[0])) + ":" + x[1] + "</a>";
    }).join(", ") + (at.length > 12 ? " and " + (at.length - 12) + " more" : "") + "</div>" : "";
    var tag = '<div class="small muted">[IM ' + esc(label) + "]</div>";
    if (!e) return '<div class="eq" data-eq="' + esc(label) + '"><div class="eqh"><b>[IM ' + esc(label) + ']</b></div><p class="muted small">No notes were given to this build.</p>' + impl + "</div>";
    if (e.missing) return '<div class="eq" data-eq="' + esc(label) + '"><div class="eqh"><b>[IM ' + esc(label) + ']</b></div><p class="muted small">This label is not in the notes.</p>' + impl + "</div>";
    var pdf = "";
    if (D.pdf) {
      var frag = e.dest ? "#nameddest=" + e.dest : (e.page ? "#page=" + e.page : "");
      pdf = '<a href="' + esc(D.pdf + frag) + '" target="_blank" title="Opens the notes PDF' +
        (e.page ? " (page " + esc(e.page) + ")" : "") + '">open in the PDF' + (e.page ? ", p. " + esc(e.page) : "") + "</a>";
    }
    var head = '<div class="eqh"><span><b>' + (e.number && e.kind === "equation" ? "(" + esc(e.number) + ") " : "") +
      "</b>" + esc(e.section || "") + badgesFor("eq:" + label) + "</span><span>" + pdf + "</span></div>";
    var body;
    if (e.kind === "section") body = '<p class="small muted">The section of the notes for this code' + (e.number ? " (section " + esc(e.number) + ")" : "") + ".</p>";
    else if (e.img) {
      var w = e.w ? ' style="width:' + (e.w * 1.3).toFixed(1) + 'pt"' : "";
      body = '<div class="eqimg"><img alt="' + esc(e.tex || label) + '" src="' + e.img + '"' + w + "></div>";
    } else body = '<pre title="This equation did not render; its LaTeX source is shown">' + esc(e.tex || "") + "</pre>";
    return '<div class="eq' + (focus ? " focus" : "") + '" data-eq="' + esc(label) + '">' + head + body + tag + impl + "</div>";
  }
  function uniq(a) { return a.filter(function (x, i) { return x && a.indexOf(x) === i; }); }

  // ------------------------------------------------------------------ explanation of each kind of place
  function conceptPanel(id) {
    var c = D.concepts[id];
    var h = '<span class="level">' + (c.children.length ? "concept" : "group of files") + "</span><h2>" + esc(c.title) + "</h2>";
    if (c.analogy) h += '<div class="analogy">Think of it as: ' + rich(c.analogy) + "</div>";
    h += c.plain ? "<p>" + rich(c.plain) + "</p>" : '<p class="muted">No explanation written yet.</p>';
    var dirs = foldersOf(filesUnder(id));
    if (dirs.length) h += '<p class="small"><span class="tagx">folders</span> ' + dirs.slice(0, 8).map(function (d) {
      return '<a href="#d/' + esc(d === "." ? "" : d) + '" data-selc="' + esc(id) + '">' + esc(d) + "/</a>";
    }).join(", ") + (dirs.length > 8 ? " and " + (dirs.length - 8) + " more" : "") + "</p>";
    var flowsIn = D.flows.filter(function (f) { return f.to === id; });
    var flowsOut = D.flows.filter(function (f) { return f.from === id; });
    if (flowsIn.length || flowsOut.length) {
      h += '<h3>What goes in and out</h3><ul class="plain">';
      flowsIn.forEach(function (f) { h += '<li>from <a href="#c/' + esc(f.from) + '">' + esc(D.concepts[f.from].title) + '</a>: <span class="flowlab">' + rich(f.label) + "</span></li>"; });
      flowsOut.forEach(function (f) { h += '<li>to <a href="#c/' + esc(f.to) + '">' + esc(D.concepts[f.to].title) + '</a>: <span class="flowlab">' + rich(f.label) + "</span></li>"; });
      h += "</ul>";
    }
    if (c.children.length) {
      h += '<h3>Parts</h3><ul class="plain">' + c.children.map(function (k) {
        var x = D.concepts[k];
        return '<li><a href="#c/' + esc(k) + '">' + esc(x.title) + '</a><br><span class="small muted">' + esc(firstLine(x.plain)) + "</span></li>";
      }).join("") + "</ul>";
    }
    if (c.members.length) {
      h += '<h3>Files</h3><ul class="plain">' + c.members.map(function (p) {
        var f = FILES[p];
        return "<li>" + pathCrumb(p) + staleTag(f) + '<br><span class="small muted">' + esc(firstLine(f && f.plain)) + "</span></li>";
      }).join("") + "</ul>";
    }
    return h;
  }
  function commitInfo() {
    var p = D.project;
    return '<h3>This snapshot</h3><p class="small">Commit <code>' + esc((p.commit || "").slice(0, 12)) + "</code>" +
      (p.branch ? " on " + esc(p.branch) : "") + (p.dirty ? " (some files differed from the commit)" : "") +
      ", indexed " + esc(p.indexed_at) + " by " + esc(p.indexer) + ".</p>";
  }
  function topPanel() {
    return '<span class="level">overview</span><h2>' + esc(D.project.title) + "</h2>" + (D.project.plain ? "<p>" + rich(D.project.plain) + "</p>" : "") + commitInfo();
  }
  function fileMath(f) {
    var labels = (f.math || []).slice();
    (SYMS_BY_FILE[f.i] || []).forEach(function (s) { (s.m || []).forEach(function (l) { labels.push(l); }); });
    (f.regions || []).forEach(function (g) { (g.m || []).forEach(function (l) { labels.push(l); }); });
    if (f.text && f.text.indexOf("[IM ") >= 0) {
      var re = /\[IM ([A-Za-z0-9_.:\-]+)\]/g, m;
      while ((m = re.exec(f.text))) labels.push(m[1]);
    }
    return uniq(labels);
  }
  function filePanel(f) {
    var h = '<span class="level file">file</span><h2>' + esc(base(f.path)) + "</h2>" + locationLine(f);
    h += f.plain ? "<p>" + rich(f.plain) + staleTag(f) + "</p>" : '<p class="muted">No explanation written yet.</p>';
    if (f.unindexed) h += '<p class="small muted">Not indexed by Lantern (no symbols or call links); the text is the working copy at build time.</p>';
    var ext = D.ext_use[f.path];
    if (ext) {
      var libs = [];
      Object.keys(ext).forEach(function (k) { ext[k].forEach(function (x) { libs.push(x); }); });
      h += '<p class="small muted">Outside libraries it includes: ' + esc(libs.join(", ")) + "</p>";
    }
    var br = D.layer_breaks.filter(function (b) { return b.from === f.path || b.to === f.path; });
    if (br.length) h += "<h3>Layer breaks (" + br.length + ")</h3>" + breakList(br);
    var syms = (SYMS_BY_FILE[f.i] || []).filter(function (s) { return s.o || s.p; });
    if (syms.length) {
      h += "<h3>What is defined here (" + syms.length + ')</h3><ul class="plain">' + syms.map(function (s) {
        return '<li><a href="#s/' + s.id + '">' + esc(s.q) + '</a> <span class="tagx">' + esc(s.k.replace(/_/g, " ")) + "</span>" +
          staleTag(s) + (s.p ? '<br><span class="small muted">' + esc(firstLine(s.p)) + "</span>" : "") + "</li>";
      }).join("") + "</ul>";
    }
    h += refsSection("#f/" + f.path);
    return h + rawLinks(f);
  }
  function depText(l) {
    var p = [];
    if (l.includes) p.push(plural(l.includes, "include"));
    var c = countText(l);
    if (c) p.push(c);
    return p.join(", ");
  }
  function countText(l) {
    var p = [];
    if (l.calls) p.push(plural(l.calls, "call"));
    if (l.other) p.push(plural(l.other, "other reference"));
    return p.join(", ");
  }
  function breakList(br) {
    return '<ul class="plain brks">' + br.map(function (b) {
      return '<li><a href="#f/' + esc(b.from) + '">' + esc(b.from) + '</a> uses <a href="#f/' + esc(b.to) + '">' + esc(b.to) +
        '</a><br><span class="small"><span class="brk">' + esc(D.layers[b.lfrom].title) + " &rarr; " + esc(D.layers[b.lto].title) +
        '</span> <span class="muted">' + esc(depText(b)) + "</span></span></li>";
    }).join("") + "</ul>";
  }
  function layersPanel() {
    var h = '<span class="level layer">layers</span><h2>How it is built</h2>' +
      "<p>The code arranged in layers. Each band is one layer, from the programs you run at the top down to the outside libraries at the bottom. " +
      "A layer may use the layers below it. The arrows count includes, calls and other references from one layer to the next.</p>" +
      '<p><span class="brk">Red arrows go upward</span>: a lower layer uses a higher one. These layer breaks are listed below; each one is worth a look.</p>';
    h += "<h3>Layer breaks (" + D.layer_breaks.length + ")</h3>" +
      (D.layer_breaks.length ? breakList(D.layer_breaks) : '<p class="small">None: every layer uses only the layers below it.</p>');
    h += '<h3>Layers</h3><ul class="plain">' + D.layer_order.map(function (id) {
      var l = D.layers[id];
      return '<li><a href="#l/' + esc(id) + '">' + esc(l.title) + "</a>" + (l.side ? ' <span class="tagx">beside the stack</span>' : "") +
        '<br><span class="small muted">' + esc(firstLine(l.plain)) + "</span></li>";
    }).join("") + "</ul>";
    return h + auditSection() + commitInfo();
  }
  function layerPanel(id) {
    var l = D.layers[id];
    var h = '<span class="level layer">layer</span><h2>' + esc(l.title) + "</h2>";
    if (l.analogy) h += '<div class="analogy">Think of it as: ' + rich(l.analogy) + "</div>";
    h += l.plain ? "<p>" + rich(l.plain) + "</p>" : '<p class="muted">No explanation written yet.</p>';
    var dirs = foldersOf(l.members);
    if (dirs.length) h += '<p class="small"><span class="tagx">folders</span> ' + dirs.slice(0, 8).map(function (d) {
      return '<a href="#d/' + esc(d === "." ? "" : d) + '">' + esc(d) + "/</a>";
    }).join(", ") + "</p>";
    var links = (D.views.L && D.views.L.links) || [];
    function li(x, other) {
      var o = D.layers[other.slice(6)];
      return '<li><a href="#l/' + esc(other.slice(6)) + '">' + esc(o.title) + "</a> " +
        (x.brk ? '<span class="brk">layer break</span> ' : "") + '<span class="muted small">' +
        esc(x.libs ? x.libs.join(", ") + " (" + x.files + " files)" : depText(x)) + "</span></li>";
    }
    var uses = links.filter(function (x) { return x.from === "layer:" + id; });
    var usedBy = links.filter(function (x) { return x.to === "layer:" + id; });
    if (uses.length) h += '<h3>Uses</h3><ul class="plain">' + uses.map(function (x) { return li(x, x.to); }).join("") + "</ul>";
    if (usedBy.length) h += '<h3>Used by</h3><ul class="plain">' + usedBy.map(function (x) { return li(x, x.from); }).join("") + "</ul>";
    var br = D.layer_breaks.filter(function (b) { return b.lfrom === id || b.lto === id; });
    if (br.length) h += "<h3>Layer breaks (" + br.length + ")</h3>" + breakList(br);
    if (l.external && Object.keys(l.external).length) {
      h += '<h3>Libraries</h3><ul class="plain">' + Object.keys(l.external).map(function (lib) {
        var fs = Object.keys(D.ext_use).filter(function (p) { return (D.ext_use[p][id] || []).indexOf(lib) >= 0; });
        return "<li><b>" + esc(lib) + '</b> <span class="small muted">include names starting with ' + esc(l.external[lib].join(", ")) +
          "</span><br>" + (fs.length ? fs.map(function (p) { return '<a class="small" href="#f/' + esc(p) + '">' + esc(base(p)) + "</a>"; }).join(", ")
            : '<span class="small muted">not included by any indexed file</span>') + "</li>";
      }).join("") + "</ul>";
    }
    if (l.members.length) {
      h += "<h3>Files (" + l.members.length + ')</h3><ul class="plain">' + l.members.map(function (p) {
        var f = FILES[p];
        return "<li>" + pathCrumb(p) + staleTag(f) + '<br><span class="small muted">' + esc(firstLine(f && f.plain)) + "</span></li>";
      }).join("") + "</ul>";
    }
    return h;
  }
  var DIRSTATS = {};
  function dirStats(d) {
    if (DIRSTATS[d]) return DIRSTATS[d];
    var n = 0, lines = 0, stages = {}, layers = {};
    D.files.forEach(function (f) {
      if (d && f.path.indexOf(d + "/") !== 0) return;
      n++;
      lines += f.text ? f.text.split("\n").length : 0;
      var st = stageOf(f);
      if (st) stages[st] = (stages[st] || 0) + 1;
      if (f.layer) layers[f.layer] = (layers[f.layer] || 0) + 1;
    });
    return (DIRSTATS[d] = { n: n, lines: lines, stages: stages, layers: layers });
  }
  function dirPanel(d) {
    var st = dirStats(d);
    var h = '<span class="level dir">folder</span><h2>' + esc(d ? d + "/" : D.project.title + " (the whole tree)") + "</h2>";
    h += "<p>" + plural(st.n, "file") + ", " + st.lines + " lines. Each box is a folder or a file, its area set by its lines of code, its colour by its " +
      (SET.tint === "layer" ? "layer" : "stage") + ".</p>";
    var sk = Object.keys(st.stages);
    if (sk.length) h += '<h3>Stages here</h3><ul class="plain">' + sk.map(function (c) {
      return '<li><i class="sw" style="background:' + tintOf("stage", c) + '"></i><a href="#c/' + esc(c) + '">' + esc(D.concepts[c].title) + "</a> " +
        '<span class="small muted">' + plural(st.stages[c], "file") + "</span></li>";
    }).join("") + "</ul>";
    var lk = Object.keys(st.layers);
    if (lk.length) h += '<h3>Layers here</h3><ul class="plain">' + lk.map(function (l) {
      return '<li><i class="sw" style="background:' + tintOf("layer", l) + '"></i><a href="#l/' + esc(l) + '">' + esc(D.layers[l].title) + "</a> " +
        '<span class="small muted">' + plural(st.layers[l], "file") + "</span></li>";
    }).join("") + "</ul>";
    return h;
  }
  function rawLinks(f) {
    return '<h3>The file itself</h3><p class="small"><a href="#code/' + esc(f.path) + '">Read the code</a> &middot; ' +
      '<a href="file://' + esc(D.project.root + "/" + f.path) + '" target="_blank">open the working copy</a>' +
      (f.modified ? ' <span class="stale">the indexed text differed from the commit</span>' : "") +
      '<br><span class="muted">The code view shows the text as indexed; the working copy may have changed since.</span></p>';
  }
  function symbolPanel(s) {
    var f = D.files[s.f];
    var h = '<span class="level code">' + esc(s.k.replace(/_/g, " ")) + "</span><h2>" + esc(s.q) + "</h2>" + locationLine(f, s.l, s.e);
    if (s.sig) h += '<p class="small"><code>' + esc(s.sig) + "</code>" + (s.d ? "" : " (declaration only)") + "</p>";
    h += s.p ? "<p>" + rich(s.p) + staleTag(s) + "</p>" : '<p class="muted">No explanation written for this symbol.</p>';
    if (s.e - s.l + 1 > 250) h += '<p class="small"><span class="stale">long</span> ' + (s.e - s.l + 1) + " lines: listed in the audit.</p>";
    function list(title, arr) {
      if (!arr || !arr.length) return "";
      return "<h3>" + title + " (" + arr.length + ')</h3><ul class="plain">' + arr.map(function (x) {
        var t = D.symbols[x[0]];
        if (!t) return "";
        return '<li><a href="#s/' + x[0] + '">' + esc(t.q) + "</a>" + (x[1] > 1 ? ' <span class="muted small">x' + x[1] + "</span>" : "") +
          ' <span class="small muted">' + esc(base(D.files[t.f].path)) + "</span></li>";
      }).join("") + "</ul>";
    }
    h += list("Called by", s.cr) + list("Calls", s.ce);
    h += refsSection("#s/" + s.id);
    return h;
  }
  // "Referenced by": where a target is mentioned in the written text (from the build)
  function refsSection(href) {
    var r = (D.mentions || {})[href];
    if (!r || !r.length) return "";
    return "<h3>Mentioned in (" + r.length + ')</h3><ul class="plain">' + r.slice(0, 30).map(function (h) {
      return '<li><a href="' + esc(h) + '">' + esc(placeTitle(h)) + '</a> <span class="small muted">' + esc(placeKind(h)) + "</span></li>";
    }).join("") + "</ul>";
  }
  function placeTitle(h) {
    var r = parse(h);
    if (h.indexOf("#eq/") === 0) return "[IM " + h.slice(4) + "]";
    if (r.t === "concept") return D.concepts[r.id].title;
    if (r.t === "layer") return D.layers[r.id].title;
    if (r.t === "file" || r.t === "code") return r.path;
    if (r.t === "symbol") return D.symbols[r.id].q;
    if (r.t === "dir") return (r.d || D.project.title) + "/";
    if (r.t === "layers") return "How it is built";
    return D.project.title;
  }
  function placeKind(h) {
    var r = parse(h);
    return { concept: "concept", layer: "layer", file: "file", code: "code", symbol: "function or type", dir: "folder", layers: "layers", top: "overview" }[r.t] || "";
  }
  // functions too long to read in one go, and those nested deeper than the code view abstracts
  var AUDIT = null;
  function audit() {
    if (AUDIT) return AUDIT;
    AUDIT = [];
    Object.keys(D.symbols).forEach(function (id) {
      var s = D.symbols[id];
      if (!s.d || !/function|method|constructor|destructor/.test(s.k)) return;
      var n = s.e - s.l + 1, deep = s.nest || 0;
      if (n > 250 || deep > 4) AUDIT.push({ s: s, n: n, deep: deep });
    });
    AUDIT.sort(function (a, b) { return b.n - a.n; });
    return AUDIT;
  }
  function auditSection() {
    var a = audit();
    if (!a.length) return "";
    return "<h3>Audit: long or deeply nested functions (" + a.length + ')</h3><ul class="plain">' + a.slice(0, 40).map(function (x) {
      return '<li><a href="#s/' + x.s.id + '">' + esc(x.s.q) + '</a> <span class="small muted">' + x.n + " lines" + (x.deep > 4 ? ", nested " + x.deep + " deep" : "") + "</span></li>";
    }).join("") + "</ul>";
  }

  // ------------------------------------------------------------------ colours for "Where it lives"
  var PALETTE = ["#d6e4fb", "#fde0c2", "#cfeed8", "#f7d3e6", "#e2d8f7", "#faeeb5", "#c9ecef", "#f2d5c9", "#dfe6ee", "#e9f3c4"];
  var STAGES = (SINGLE_ROOT ? D.concepts[SINGLE_ROOT].children : D.roots).slice();
  function stageOf(f) {
    var p = conceptPath(f.concept);
    if (!p.length) return null;
    return SINGLE_ROOT ? (p[1] || p[0]) : p[0];
  }
  function tintOf(kind, id) {
    var list = kind === "layer" ? D.layer_order : STAGES;
    var i = list.indexOf(id);
    return i < 0 ? "#eef0f3" : PALETTE[i % PALETTE.length];
  }
  function fileTint(p) {
    var f = FILES[p];
    if (!f) return "#ffffff";
    return SET.tint === "layer" ? tintOf("layer", f.layer) : tintOf("stage", stageOf(f));
  }

  // ------------------------------------------------------------------ what a block stands for
  var UNDER = {};
  function under(cid) { return UNDER[cid] || (UNDER[cid] = filesUnder(cid)); }
  function itemOf(href) {
    var r = parse(href);
    if (href.indexOf("#c/") === 0 && r.t === "concept") return { t: "concept", id: r.id };
    if (href.indexOf("#l/") === 0 && r.t === "layer") return { t: "layer", id: r.id };
    if (href.indexOf("#d/") === 0 && r.t === "dir") return { t: "dir", d: r.d };
    if (href.indexOf("#f/") === 0 && r.t === "file") return { t: "file", path: r.path };
    if (href.indexOf("#s/") === 0 && r.t === "symbol") return { t: "symbol", id: r.id };
    return null;
  }
  function itemFiles(it) {
    if (!it) return [];
    if (it.t === "concept") return under(it.id);
    if (it.t === "layer") return D.layers[it.id].members;
    if (it.t === "dir") return D.files.filter(function (f) { return !it.d || f.path.indexOf(it.d + "/") === 0; }).map(function (f) { return f.path; });
    if (it.t === "file") return [it.path];
    if (it.t === "symbol") return [D.files[D.symbols[it.id].f].path];
    return [];
  }
  // the text of a block at each level of detail, generated from content.json
  function blockText(it) {
    var o = { title: "", sum: "", long: "", kids: [], where: "" };
    if (!it) return o;
    if (it.t === "concept") {
      var c = D.concepts[it.id];
      o.title = c.title; o.sum = firstLine(c.plain, 200); o.long = c.plain + (c.analogy ? " Think of it as: " + c.analogy : "");
      o.kids = c.children.length ? c.children.map(function (k) { return D.concepts[k].title; }) : c.members.map(base);
      var dirs = foldersOf(under(it.id));
      if (dirs.length > 1 || c.children.length) o.where = "from " + dirs.slice(0, 4).join(", ") + (dirs.length > 4 ? " and " + (dirs.length - 4) + " more" : "");
    } else if (it.t === "layer") {
      var l = D.layers[it.id];
      o.title = l.title; o.sum = firstLine(l.plain, 200); o.long = l.plain;
      o.kids = l.members.map(base);
      var ld = foldersOf(l.members);
      if (ld.length) o.where = "from " + ld.slice(0, 4).join(", ") + (ld.length > 4 ? " and " + (ld.length - 4) + " more" : "");
    } else if (it.t === "file") {
      var f = FILES[it.path];
      o.title = base(it.path); o.sum = firstLine(f.plain, 200) || it.path; o.long = f.plain || "";
      o.kids = (SYMS_BY_FILE[f.i] || []).filter(function (s) { return s.o || s.p; }).map(function (s) { return shortName(s.q); });
      o.path = it.path;
    } else if (it.t === "symbol") {
      var s = D.symbols[it.id];
      o.title = shortName(s.q); o.sum = firstLine(s.p, 200) || s.k.replace(/_/g, " "); o.long = (s.p || "") + (s.sig ? " Signature: " + s.sig : "");
      o.kids = (s.ce || []).slice(0, 8).map(function (x) { return D.symbols[x[0]] ? "calls " + shortName(D.symbols[x[0]].q) : ""; }).filter(Boolean);
      o.path = D.files[s.f].path; o.line = s.l; o.end = s.e;
    } else if (it.t === "dir") {
      var st = dirStats(it.d);
      o.title = (it.d ? base(it.d) : D.project.title) + "/"; o.sum = plural(st.n, "file") + ", " + st.lines + " lines";
      var names = Object.keys(st.stages).map(function (k) { return D.concepts[k].title; });
      o.long = names.length ? "Stages: " + names.join(", ") + "." : "";
      o.kids = Object.keys(DIR_SUB[it.d] || {}).map(function (d) { return base(d) + "/"; }).concat((DIR_FILES[it.d] || []).map(base));
      o.path = it.d ? it.d + "/x" : null;
    }
    return o;
  }

  // ------------------------------------------------------------------ the canvas
  var CUR = { key: null, view: null, nodes: [], byId: {}, kind: "map", W: 1, H: 1, fit: 1, mids: null };
  var Z = { s: 1, x: 0, y: 0, busy: false };
  var SEL = { files: [], sym: null, href: null };
  var EXPANDED = {};
  var pendingEnter = null;
  var settleTimer = null;
  var STRIP_H = 46;

  function stripH() { var s = $("strip"); return (s && s.offsetHeight) || STRIP_H; }
  // the part of the window the canvas can use: below the strip, beside a docked sheet
  function freeRect() {
    var r = { l: 0, t: stripH(), r: vw(), b: vh() };
    var sh = $("sheet");
    if (sh && !sh.hidden && SH.detent !== "hidden" && SH.dock !== "float" && sh.getBoundingClientRect) {
      var b = sh.getBoundingClientRect();
      if (SH.dock === "bottom" && b.top > r.t + 60) r.b = b.top;
      if (SH.dock === "left") r.l = Math.min(b.right, r.r - 120);
      if (SH.dock === "right") r.r = Math.max(b.left, r.l + 120);
    }
    r.w = Math.max(r.r - r.l, 1); r.h = Math.max(r.b - r.t, 1);
    return r;
  }
  function zoomer() { return qs($("view"), ".zoomer"); }
  function applyZoom(anim) {
    var z = zoomer();
    if (!z) return;
    z.style.transition = anim ? "transform .3s ease" : "none";
    z.style.transform = "translate(" + Z.x.toFixed(2) + "px," + Z.y.toFixed(2) + "px) scale(" + Z.s.toFixed(4) + ")";
    viewChanged();
  }
  function viewChanged() {
    mmViewport();
    mmShow();
    if (settleTimer) clearTimeout(settleTimer);
    settleTimer = later(settle, 140);
  }
  function fitView(anim) {
    if (CUR.kind !== "map") return;
    var F = freeRect();
    var cap = $("caption");
    var ch = cap && !cap.hidden && cap.offsetHeight ? cap.offsetHeight + 10 : 0;
    if (ch && ch < F.h / 3) { F.t += ch; F.h -= ch; }
    var s = Math.min(F.w / CUR.W, F.h / CUR.H) * 0.92;
    s = Math.min(s, 1.6);
    CUR.fit = s;
    Z.s = s;
    Z.x = F.l + (F.w - CUR.W * s) / 2;
    Z.y = F.t + (F.h - CUR.H * s) / 2;
    applyZoom(anim);
  }
  function fitRect(x, y, w, h, frac, anim) {
    var F = freeRect();
    var s = Math.min(F.w / w, F.h / h) * (frac || 0.6);
    s = Math.max(CUR.fit * 0.5, Math.min(s, 40));
    Z.s = s;
    Z.x = F.l + F.w / 2 - (x + w / 2) * s;
    Z.y = F.t + F.h / 2 - (y + h / 2) * s;
    applyZoom(anim);
  }
  function selNode() {
    if (!SEL.href && !SEL.files.length) return null;
    var best = null;
    CUR.nodes.forEach(function (n) { if (n.sel && (!best || n.href === SEL.href)) best = n; });
    return best;
  }
  function fitSelection() {
    var n = selNode();
    if (n) fitRect(n.x, n.y, n.w, n.h, 0.45, true);
    else fitView(true);
  }
  // pan, if needed, so the selected block is not under the sheet or the strip
  function keepSelVisible() {
    if (CUR.kind !== "map") return;
    var n = selNode();
    if (!n) return;
    var F = freeRect();
    var x0 = Z.x + n.x * Z.s, y0 = Z.y + n.y * Z.s, x1 = x0 + n.w * Z.s, y1 = y0 + n.h * Z.s;
    var dx = 0, dy = 0, m = 16;
    if (x1 - x0 > F.w - 2 * m || y1 - y0 > F.h - 2 * m) return;
    if (x0 < F.l + m) dx = F.l + m - x0; else if (x1 > F.r - m) dx = F.r - m - x1;
    if (y0 < F.t + m) dy = F.t + m - y0; else if (y1 > F.b - m) dy = F.b - m - y1;
    if (dx || dy) { Z.x += dx; Z.y += dy; applyZoom(true); }
  }

  function renderMap(key) {
    var v = D.views[key];
    CUR = { key: key, view: v, nodes: [], byId: {}, kind: "map", W: 1, H: 1, fit: 1, mids: null, folder: key.indexOf("d/") === 0 };
    if (!v || !v.svg) {
      $("view").innerHTML = '<div class="nolay-wrap"><div class="nolay">Graphviz was not available when this page was built, so this level is a list. ' +
        "Install it (<code>brew install graphviz</code>) and build again to get the diagram.</div>" +
        '<div class="cards">' + (v ? v.nodes : []).filter(function (n) { return n.style !== "stub"; }).map(function (n) {
          return '<a class="card" href="' + esc(n.href) + '"><b>' + esc(n.label) + '</b><span class="small muted">' + esc(n.sub || "") +
            '</span><br><span class="small">' + esc(n.tip || "") + "</span></a>";
        }).join("") + "</div>" + linkList(v) + "</div>";
      CUR.kind = "list";
      return;
    }
    $("view").innerHTML = '<div class="diagram' + (showCode ? "" : " hidecode") + (CUR.folder ? " folder" : "") + '"><div class="zoomer">' + v.svg +
      '<div class="blocks"></div><div class="elabels"></div></div></div>';
    var z = zoomer();
    if (!z) return;
    z.style.transform = "none";
    var zr = z.getBoundingClientRect ? z.getBoundingClientRect() : { left: 0, top: 0 };
    var svg = qs(z, "svg");
    var sr = svg && svg.getBoundingClientRect ? svg.getBoundingClientRect() : { width: 800, height: 600 };
    CUR.W = Math.max(sr.width || 800, 50); CUR.H = Math.max(sr.height || 600, 50);
    var byId = {};
    (v.nodes || []).forEach(function (n) { byId[n.id] = n; });
    qsa(z, "g.node").forEach(function (g) {
      var data = byId[g.getAttribute("id")] || {};
      var shape = qs(g, "polygon") || qs(g, "path") || g;
      var b = shape.getBoundingClientRect ? shape.getBoundingClientRect() : { left: 0, top: 0, width: 0, height: 0 };
      var a = qs(g, "a");
      var href = data.href || (a ? a.getAttribute("xlink:href") || a.getAttribute("href") : null);
      var n = { g: g, id: g.getAttribute("id"), data: data, href: href, item: href ? itemOf(href) : null, stub: /^stub_/.test(g.getAttribute("id") || ""),
        x: b.left - zr.left, y: b.top - zr.top, w: b.width, h: b.height, lvl: -1, el: null, nolabel: !!data.nolabel };
      if (a) {
        a.setAttribute("aria-label", (data.label || "") + (data.sub ? ", " + data.sub : "") + ". " + (data.tip || ""));
        a.setAttribute("data-node", n.id);
      }
      if (CUR.folder && n.item && n.item.t === "file" && shape.setAttribute) shape.setAttribute("fill", fileTint(n.item.path));
      CUR.nodes.push(n);
      CUR.byId[n.id] = n;
    });
    // every arrow: an id ties it to its record; a wide invisible stroke makes it easy to point at
    qsa(z, "g.edge").forEach(function (g) {
      var i = +(String(g.getAttribute("id") || "").replace(/^e/, ""));
      var e = v.edges[i];
      if (!e) return;
      g.setAttribute("data-e", String(i));
      g.setAttribute("tabindex", "0");
      g.setAttribute("role", "button");
      g.setAttribute("aria-label", edgeTitle(e) + ": " + (e.tip || ""));
      if (e.flow) g.classList.add("flow");
      var p = qs(g, "path");
      if (p && p.cloneNode) {
        var hit = p.cloneNode(false);
        hit.setAttribute("class", "ehit");
        hit.removeAttribute("stroke-dasharray");
        g.insertBefore(hit, g.firstChild);
      }
    });
    // the middle of every arrow, for the labels, measured once while the view is not transformed
    CUR.mids = [];
    qsa(z, "g.edge[data-e]").forEach(function (g) {
      var p = qs(g, "path:not(.ehit)");
      if (!p || !p.getTotalLength || !p.getScreenCTM) return;
      try {
        var pt = p.getPointAtLength(p.getTotalLength() / 2), m = p.getScreenCTM();
        CUR.mids.push({ i: +g.getAttribute("data-e"), x: m.a * pt.x + m.c * pt.y + m.e - zr.left, y: m.b * pt.x + m.d * pt.y + m.f - zr.top });
      } catch (err) { /* not laid out */ }
    });
    applySel();
  }
  function linkList(v) {
    if (!v || !v.links || !v.links.length) return "";
    return '<details class="links" open><summary>Links at this level (' + v.links.length + ')</summary><ul class="plain">' + v.edges.map(function (e, i) {
      return '<li><a href="#" data-e="' + i + '">' + esc(edgeTitle(e)) + '</a> <span class="small muted">' + esc(e.tip || "") + "</span></li>";
    }).join("") + "</ul></details>";
  }
  function nodeLabel(id) {
    var n = CUR.byId[id];
    if (n && n.data && n.data.label) return n.data.label;
    var vn = CUR.view && (CUR.view.nodes || []).filter(function (x) { return x.id === id; })[0];
    return vn ? vn.label : id;
  }
  function edgeTitle(e) { return nodeLabel(e.from) + " to " + nodeLabel(e.to); }

  // which blocks hold the selection
  function covers(n) {
    if (!n.item) return false;
    if (n.item.t === "symbol") return SEL.sym === n.item.id;
    if (!SEL.files.length) return false;
    var fs = itemFiles(n.item);
    for (var i = 0; i < SEL.files.length; i++) if (fs.indexOf(SEL.files[i]) >= 0) return true;
    return false;
  }
  function applySel() {
    CUR.nodes.forEach(function (n) {
      n.sel = !n.stub && covers(n);
      if (n.g.classList) n.g.classList.toggle("sel", n.sel);
    });
  }
  function select(href, files, sym) {
    SEL = { href: href || null, files: files || [], sym: sym || null };
    applySel();
  }
  function selectHref(href) {
    var it = itemOf(href);
    select(href, itemFiles(it), it && it.t === "symbol" ? it.id : null);
  }

  // ------------------------------------------------------------------ level of detail inside the blocks
  // Detail is chosen on quantized zoom steps after a gesture settles, never per frame.
  function quant(s) { return Math.pow(2, Math.round(Math.log(s) / Math.LN2 * 2) / 2); }
  function lodOf(n, sw, sh) {
    if (!SET.detail || n.stub) return 0;
    if (sh >= 250 && sw >= 260) return 3;
    if (sh >= 130 && sw >= 220) return 2;
    if (sh >= 58 && sw >= 150) return 1;
    return 0;
  }
  function settle() {
    settleTimer = null;
    if (CUR.kind !== "map") return;
    var z = zoomer();
    if (!z) return;
    var sq = quant(Z.s);
    var blocks = qs(z, ".blocks");
    if (blocks) blocks.style.fontSize = (12.5 / sq).toFixed(3) + "px";
    var F = { l: -120, t: -120, r: vw() + 120, b: vh() + 120 };
    CUR.nodes.forEach(function (n) {
      var sx = Z.x + n.x * Z.s, sy = Z.y + n.y * Z.s, sw = n.w * sq, sh = n.h * sq;
      var vis = sx + n.w * Z.s > F.l && sx < F.r && sy + n.h * Z.s > F.t && sy < F.b;
      var lvl = vis ? lodOf(n, sw, sh) : -1;
      if (lvl === 0 && n.nolabel && vis) lvl = sh >= 14 && sw >= 30 ? 0 : -2;
      var key = lvl + "|" + (EXPANDED[n.href] ? 1 : 0) + "|" + (n.nolabel && lvl === 0 ? Math.round(Math.log(sq) * 4) : "");
      if (key === n.key) return;
      n.key = key;
      n.lvl = lvl;
      drawBlock(n, blocks, sq);
    });
    if (SET.links) drawEdgeLabels(z, sq); else { var el = qs(z, ".elabels"); if (el) el.innerHTML = ""; }
    logViewport();
  }
  function drawBlock(n, blocks, sq) {
    if (n.el && n.el.parentNode) n.el.parentNode.removeChild(n.el);
    n.el = null;
    if (n.g.classList) n.g.classList.toggle("lod", n.lvl > 0 || n.nolabel);
    if (n.lvl < 0 || (n.lvl === 0 && !n.nolabel) || !blocks) return;
    var t = blockText(n.item);
    var title = t.title || (n.data && n.data.label) || "";
    var h = '<div class="bt">' + esc(title) + (n.href ? badgesFor(tid(n.href)) : "") + "</div>";
    if (n.lvl === 0) h += n.data && n.data.sub && n.h * sq > 34 ? '<div class="bs">' + esc(n.data.sub) + "</div>" : "";
    if (n.lvl >= 1) h += '<div class="bsum">' + esc(t.sum) + "</div>";
    if (n.lvl >= 2) {
      if (t.path && n.item.t !== "dir") h += '<div class="bpath">' + pathCrumb(t.path, t.line, t.end) + "</div>";
      if (t.where) h += '<div class="bwhere">' + esc(t.where) + "</div>";
      if (t.long && t.long !== t.sum) {
        var ex = !!EXPANDED[n.href];
        h += '<div class="blong' + (ex ? " open" : "") + '">' + rich(t.long) + "</div>" +
          '<button type="button" class="stretch" data-stretch="' + esc(n.href) + '" aria-expanded="' + ex + '">' + (ex ? "shorter" : "longer") + "</button>";
      }
    }
    if (n.lvl >= 3 && t.kids.length) h += '<div class="bkids">' + t.kids.slice(0, 14).map(function (k) { return "<span>" + esc(k) + "</span>"; }).join("") + (t.kids.length > 14 ? "<span>and " + (t.kids.length - 14) + " more</span>" : "") + "</div>";
    if (n.lvl >= 1) h += '<button type="button" class="bmore" data-more="' + esc(n.href) + '" title="Open the full explanation in the sheet">More</button>';
    var d = document.createElement("div");
    d.className = "blk lv" + Math.max(n.lvl, 0) + (n.sel ? " sel" : "");
    d.style.left = n.x + "px"; d.style.top = n.y + "px"; d.style.width = n.w + "px"; d.style.height = n.h + "px";
    d.innerHTML = h;
    blocks.appendChild(d);
    n.el = d;
  }

  // ------------------------------------------------------------------ labels on the arrows
  function edgeShort(e) {
    if (e.flow) return clip(flat(String(e.label || "").split("\n")[0]), 36);
    var n = e.count || 0, main = "";
    if (e.top && e.top.length && D.symbols[e.top[0][1]]) main = shortName(D.symbols[e.top[0][1]].q) + (e.top[0][5] === "c" ? "()" : "");
    if (!n && e.label) return clip(e.label, 30);
    return (e.brk ? "break: " : "") + n + (main ? " · " + main : "");
  }
  function edgeMids() { return CUR.mids || []; }
  function drawEdgeLabels(z, sq) {
    var box = qs(z, ".elabels");
    if (!box || !CUR.view) return;
    box.style.fontSize = (11 / sq).toFixed(3) + "px";
    var hide = qsa(z, ".diagram.hidecode").length || ($("view").querySelector && qs($("view"), ".diagram.hidecode"));
    var cands = edgeMids(z).filter(function (m) {
      var e = CUR.view.edges[m.i];
      return e && !(hide && e.codelink && !showCode);
    });
    cands.sort(function (a, b) {
      var A = CUR.view.edges[a.i], B = CUR.view.edges[b.i];
      return (B.flow ? 1e9 : 0) + (B.brk ? 1e8 : 0) + (B.count || 0) - ((A.flow ? 1e9 : 0) + (A.brk ? 1e8 : 0) + (A.count || 0));
    });
    var step = Math.max(0, Math.min(3, Math.floor(Math.log(Z.s / CUR.fit) / Math.LN2 * 2) + 1));
    var budget = [6, 12, 28, 400][step];
    var placed = [], html = [];
    for (var j = 0; j < cands.length && placed.length < budget; j++) {
      var m = cands[j], e = CUR.view.edges[m.i], txt = edgeShort(e);
      if (!txt) continue;
      var w = txt.length * 6.2 + 14, h = 18;
      var sx = Z.x + m.x * Z.s, sy = Z.y + m.y * Z.s;
      if (sx < -w || sy < -h || sx > vw() + w || sy > vh() + h) continue;
      var offs = [0, -18, 18, -36, 36], ok = null;
      for (var k = 0; k < offs.length && !ok; k++) {
        var r = { l: sx - w / 2, t: sy - h / 2 + offs[k], r: sx + w / 2, b: sy + h / 2 + offs[k] };
        if (!placed.some(function (q) { return r.l < q.r && r.r > q.l && r.t < q.b && r.b > q.t; })) ok = r;
      }
      if (!ok) continue;
      placed.push(ok);
      var ux = (ok.l + w / 2 - Z.x) / Z.s, uy = (ok.t + h / 2 - Z.y) / Z.s;
      html.push('<span class="elab' + (e.flow ? " flow" : "") + (e.brk ? " brk" : "") + '" data-e="' + m.i + '" style="left:' + ux.toFixed(1) + "px;top:" + uy.toFixed(1) + 'px">' + esc(txt) + "</span>");
    }
    box.innerHTML = html.join("");
  }

  // ------------------------------------------------------------------ the code: standard forms
  // One template per kind of statement, filled with the statement's own source text (from the index,
  // libclang). Edit here to change how a statement reads.
  function stripParens(t) {
    t = String(t || "").trim();
    if (t.charAt(0) === "(" && t.charAt(t.length - 1) === ")") t = t.slice(1, -1).trim();
    return t;
  }
  function headOf(p, word) { return stripParens(String(p.head || "").replace(new RegExp("^\\s*" + word + "\\b"), "")); }
  var STD = {
    "for": function (p) {
      var h = headOf(p, "for");
      var m = /^(?:[\w:<>,\s*&]+?\s+)?(\w+)\s*=\s*([^;]+);\s*(\w+)\s*(<=|<|>=|>|!=)\s*([^;]+);/.exec(h);
      if (m && m[1] === m[3]) {
        if (m[4] === "<") return "Loops over " + m[1] + " from " + m[2].trim() + " to " + m[5].trim() + " - 1.";
        if (m[4] === "<=") return "Loops over " + m[1] + " from " + m[2].trim() + " to " + m[5].trim() + ".";
        return "Loops over " + m[1] + " from " + m[2].trim() + " while " + m[1] + " " + m[4] + " " + m[5].trim() + ".";
      }
      return "Loops: for (" + h + ").";
    },
    "range_for": function (p) {
      var m = /^(.*?)([\w]+)\s*:\s*(.+)$/.exec(headOf(p, "for"));
      return m ? "Loops over each " + m[2] + " in " + m[3] + "." : "Loops over a range.";
    },
    "while": function (p) { return "Repeats while " + headOf(p, "while") + "."; },
    "do": function (p) { return "Repeats, then checks " + headOf(p, "while") + "."; },
    "if": function (p) { return "If " + headOf(p, "if") + ":"; },
    "else": function (p) { return p.elseif ? "Otherwise, checks again:" : "Otherwise:"; },
    "switch": function (p) { return "Chooses by " + headOf(p, "switch") + "."; },
    "case": function (p) { return String(p.head || "").replace(/:\s*$/, "").replace(/^case\s+/, "Case ").replace(/^default$/, "Otherwise") + ":"; },
    "try": function () { return "Tries the following, catching errors:"; },
    "catch": function (p) { return "If it fails with " + (p.what === "..." ? "any error" : p.what) + ":"; },
    "block": function () { return "A block of its own:"; },
    "return": function (p) { return p.expr ? "Returns " + p.expr + "." : "Returns."; },
    "break": function () { return "Leaves the loop."; },
    "continue": function () { return "Skips to the next round of the loop."; },
    "throw": function (p) {
      var m = /^throw\s+([\w:]+)\s*[({]\s*(.*?)[)}]?;?$/.exec(String(p.text || ""));
      if (!m) return "Stops with an error: " + p.text + ".";
      var msg = /"([^"]*)"/.exec(m[2]);
      return "Stops with an error (" + shortName(m[1]) + ")" + (msg ? ": '" + msg[1] + "'" : "") + ".";
    },
    "decl": function (p) {
      return "Declares " + (p.vars || []).map(function (v) { return v[0] + " (" + v[1] + ")" + (v[2] ? " = " + clip(v[2], 80) : ""); }).join(", ") + ".";
    },
    "assign": function (p) {
      var m = /^(.+?)\s*([+\-*\/%|&^]|<<|>>)?=\s*([^=].*)$/.exec(String(p.text || ""));
      if (!m) return "Updates: " + p.text + ".";
      var op = { "+": "Adds ", "-": "Subtracts ", "*": "Multiplies ", "/": "Divides " }[m[2]];
      if (op) return op + clip(m[3], 80) + ({ "+": " to ", "-": " from ", "*": " into ", "/": " out of " })[m[2]] + m[1] + ".";
      return "Sets " + m[1] + (m[2] ? " (" + m[2] + "=)" : "") + " to " + clip(m[3], 90) + ".";
    },
    "call": function (p, callee) {
      var c = p.callee || "";
      if (/^MPI_/.test(c)) return "MPI: " + c + " (" + clip(String(p.text).replace(/^[^(]*\(/, "").replace(/\)\s*;?$/, ""), 60) + ").";
      if (/^(check|PetscCall|CHKERRQ|SlepcCheck|PetscCallMPI)$/.test(c)) return "Calls " + clip(String(p.text).replace(/^\w+\(/, "").replace(/\)\s*;?$/, ""), 80) + " and stops on a library error.";
      return "Calls " + c + (callee && callee.p ? " (" + firstLine(callee.p, 120) + ")" : "") + ".";
    },
    "macro": function (p) {
      var m = /^(\w+)\s*\((.*)\)\s*;?$/.exec(String(p.text || ""));
      if (m && /^(REQUIRE|CHECK|REQUIRE_FALSE|CHECK_FALSE)$/.test(m[1])) return "Test check: " + m[2] + (/FALSE/.test(m[1]) ? " is false." : ".");
      return m ? "Runs the macro " + m[1] + "(" + clip(m[2], 60) + ")." : "Runs " + p.text + ".";
    },
    "expr": function (p) { return "Evaluates " + clip(p.text, 100) + "."; }
  };
  var COMPOUND = { "for": 1, "range_for": 1, "while": 1, "do": 1, "if": 1, "else": 1, "switch": 1, "case": 1, "try": 1, "catch": 1, "block": 1 };

  // the symbol a statement calls: an occurrence of that name on the statement's lines
  function calleeOf(f, st) {
    var name = st[4] && st[4].callee;
    if (!name) return null;
    for (var i = 0; i < f.occ.length; i++) {
      var o = f.occ[i];
      if (o[0] < st[0]) continue;
      if (o[0] > st[1]) break;
      var s = D.symbols[o[3]];
      if (s && shortName(s.q) === name) return s;
    }
    return null;
  }
  function stdText(f, st) {
    var fn = STD[st[2]] || STD.expr;
    try { return fn(st[4] || {}, st[2] === "call" ? calleeOf(f, st) : null); } catch (e) { return st[2]; }
  }

  // ------------------------------------------------------------------ the code: abstraction tree
  // file > functions > steps > sub-steps > statements (standard form) > the real lines. Written
  // regions (content.json) override the blocks built from the syntax tree; a level with a single
  // child is skipped; at most three abstract levels inside a function.
  var KIND_LEVEL = { "function": 0, "section": 1, "math": 1, "check": 1, "loop": 1, "group": 2, "line": 3 };
  function isFn(s) { return /function|method|constructor|destructor/.test(s.k); }
  function codeTree(f) {
    if (f._tree) return f._tree;
    var lines = (f.text || "").split("\n");
    if (lines.length > 1 && lines[lines.length - 1] === "") lines.pop();
    var N = lines.length;
    var root = { a: 1, b: N, title: base(f.path), kind: "file", src: "index", ch: [], depth: 0 };
    var regs = (f.regions || []).map(function (g, i) { return g.k === "skip" ? null : { g: g, i: i }; }).filter(Boolean);
    // functions and types: written function regions, else the indexed symbols with bodies
    var tops = [];
    regs.forEach(function (r) { if (r.g.k === "function") tops.push({ a: r.g.a, b: r.g.b, title: r.g.t, sum: r.g.p, kind: "function", src: "written", stale: r.g.stale, m: r.g.m, reg: r.g.i }); });
    (SYMS_BY_FILE[f.i] || []).forEach(function (s) {
      if (!s.d || s.e <= s.l || !(isFn(s) || /class|struct|enum|union/.test(s.k))) return;
      var same = tops.filter(function (t) { return Math.abs(t.a - s.l) <= 2 && t.src === "written"; })[0];
      if (same) { same.sym = s; return; }
      tops.push({ a: s.l, b: s.e, title: shortName(s.q), sum: s.p ? firstLine(s.p, 200) : (s.sig ? s.sig : s.k.replace(/_/g, " ")), kind: isFn(s) ? "function" : "type", src: s.p ? "index" : "std", sym: s, stale: s.stale });
    });
    tops.sort(function (x, y) { return x.a - y.a || y.b - x.b; });
    // nest: a function inside a class body becomes a child of the class
    function place(list, parent) {
      var out = [];
      list.forEach(function (t) {
        var host = out.filter(function (o) { return t.a >= o.a && t.b <= o.b && o !== t; })[0];
        if (host) { host._kids = host._kids || []; host._kids.push(t); } else if (t.a >= parent.a && t.b <= parent.b) out.push(t);
      });
      out.forEach(function (o) { o.ch = place(o._kids || [], o); delete o._kids; });
      return out;
    }
    root.ch = place(tops, root);
    function inside(t) {
      // the written regions inside t whose parent is t's region (or none, inside a fallback function)
      return regs.filter(function (r) {
        var g = r.g;
        if (g.k === "function" || g.k === "line" || g.a < t.a || g.b > t.b || (g.a === t.a && g.b === t.b)) return false;
        if (t.reg != null) return g.par === t.reg;
        if (g.par == null) return true;
        var par = (f.regions || [])[g.par];
        return !par || par.k === "function" || par.a < t.a || par.b > t.b;
      });
    }
    function writtenKids(t, depth) {
      return inside(t).map(function (r) {
        var g = r.g, n = { a: g.a, b: g.b, title: g.t, sum: g.p, kind: g.k, src: "written", stale: g.stale, m: g.m, reg: r.i, ch: [] };
        if (depth < 3) n.ch = regs.filter(function (q) { return q.g.par === r.i && q.g.k !== "line"; }).map(function (q) {
          return { a: q.g.a, b: q.g.b, title: q.g.t, sum: q.g.p, kind: q.g.k, src: "written", stale: q.g.stale, m: q.g.m, reg: q.i, ch: [] };
        });
        return n;
      });
    }
    // blocks from the syntax tree: compound statements and runs of simple statements
    function astKids(stmts, f2, parentIdx, depth) {
      var out = [], run = [];
      function flush() {
        if (!run.length) return;
        if (run.length === 1) out.push(stmtNode(run[0], depth));
        else out.push(groupNode(run, depth));
        run = [];
      }
      stmts.forEach(function (st, i) {
        if (st[3] !== parentIdx) return;
        if (COMPOUND[st[2]]) { flush(); out.push(compoundNode(st, i, depth)); } else run.push(st);
      });
      flush();
      function stmtNode(st) { return { a: st[0], b: st[1], title: stdText(f2, st), kind: "stmt", src: "std", st: st, ch: [] }; }
      function groupNode(list, d) {
        var kinds = {}, names = [];
        list.forEach(function (st) {
          kinds[st[2]] = (kinds[st[2]] || 0) + 1;
          if (st[2] === "decl") (st[4].vars || []).forEach(function (v) { names.push(v[0]); });
          if (st[2] === "call" && st[4].callee) names.push(st[4].callee);
        });
        var t = [];
        if (kinds.decl) t.push("sets up " + uniq(list.filter(function (s) { return s[2] === "decl"; }).map(function (s) { return (s[4].vars || []).map(function (v) { return v[0]; }).join(", "); })).join(", "));
        if (kinds.call) t.push("calls " + uniq(list.filter(function (s) { return s[2] === "call"; }).map(function (s) { return s[4].callee; })).slice(0, 3).join(", "));
        if (kinds.assign) t.push("updates " + uniq(list.filter(function (s) { return s[2] === "assign"; }).map(function (s) { return String(s[4].text).split(/[\s=+\-*\/[(]/)[0]; })).slice(0, 3).join(", "));
        if (kinds["return"]) t.push("returns");
        if (kinds["throw"]) t.push("may stop with an error");
        var title = t.length ? t.join("; ") : plural(list.length, "statement");
        title = title.charAt(0).toUpperCase() + title.slice(1);
        var n = { a: list[0][0], b: list[list.length - 1][1], title: clip(title, 140), sum: plural(list.length, "statement"), kind: "group", src: "std", ch: [] };
        n.ch = d < 3 ? list.map(function (st) { return stmtNode(st); }) : [];
        return n;
      }
      function compoundNode(st, i, d) {
        var body = stmts.filter(function (x) { return x[3] === i; });
        var calls = [], throws = false, rets = false;
        (function scan(idx) {
          stmts.forEach(function (x, j) {
            if (x[3] !== idx) return;
            if (x[2] === "call" && x[4].callee) calls.push(x[4].callee);
            if (x[2] === "throw") throws = true;
            if (x[2] === "return") rets = true;
            scan(j);
          });
        })(i);
        var n = { a: st[0], b: st[1], title: stdText(f2, st).replace(/[.:]$/, "") + " (" + plural(st[1] - st[0] + 1, "line") + ")", kind: "ast", src: "std", st: st, ch: [] };
        var bits = [];
        if (calls.length) bits.push("calls " + uniq(calls).slice(0, 4).join(", "));
        if (rets) bits.push("may return");
        if (throws) bits.push("may stop with an error");
        n.sum = bits.length ? bits.join("; ") + "." : plural(body.length, "statement") + ".";
        if (d < 3) n.ch = astKids(stmts, f2, i, d + 1);
        return n;
      }
      return out;
    }
    function fill(t, depth) {
      if (t.kind === "type") { t.ch.forEach(function (c) { fill(c, depth); }); return; }
      if (t.kind !== "function") return;
      var w = writtenKids(t, 1);
      var stmts = t.sym && f.st ? f.st[t.sym.id] : null;
      if (w.length) {
        t.ch = w;
        // a written step without written sub-steps gets its sub-steps from the syntax tree
        if (stmts) w.forEach(function (s) {
          if (s.ch.length) return;
          var inner = astKids(stmts, f, null, 2).filter(function (n) { return n.a >= s.a && n.b <= s.b; });
          s.ch = inner;
        });
      } else if (stmts && stmts.length) t.ch = astKids(stmts, f, null, 1);
      // written regions with the same range override blocks from the syntax tree
      (function over(list) {
        list.forEach(function (n) {
          if (n.src !== "written") {
            var r = regs.filter(function (q) { return q.g.a === n.a && q.g.b === n.b && q.g.k !== "line"; })[0];
            if (r) { n.title = r.g.t; n.sum = r.g.p; n.src = "written"; n.stale = r.g.stale; n.m = r.g.m; }
          }
          over(n.ch || []);
        });
      })(t.ch);
    }
    root.ch.forEach(function (t) { fill(t, 1); });
    // skip a level with a single child
    (function squash(n) {
      while (n.ch && n.ch.length === 1 && n.ch[0].ch && n.ch[0].ch.length && n.kind !== "file") n.ch = n.ch[0].ch;
      if (n.ch && n.ch.length === 1 && !n.ch[0].ch.length && n.kind !== "file" && n.ch[0].a <= n.a + 1 && n.ch[0].b >= n.b - 1) n.ch = [];
      (n.ch || []).forEach(squash);
    })(root);
    var id = 0;
    (function number(n, depth, parent) {
      n.id = id++; n.depth = depth; n.parent = parent;
      (n.ch || []).forEach(function (c) { number(c, depth + 1, n); });
    })(root, 0, null);
    f._tree = root;
    f._lines = lines;
    return root;
  }
  function findBlock(n, id) {
    if (n.id === id) return n;
    for (var i = 0; i < (n.ch || []).length; i++) { var x = findBlock(n.ch[i], id); if (x) return x; }
    return null;
  }

  // ------------------------------------------------------------------ the code: line notes
  // Written line and group regions ("Lantern note"), statements in standard form, and notes from the
  // index (a call, an equation tag, a named option or constant used on the line).
  function lineNotes(f) {
    if (f._notes) return f._notes;
    var out = [];
    (f.regions || []).forEach(function (g) {
      if (g.k === "line" || g.k === "group") out.push({ a: g.a, b: g.b, src: "written", title: g.t, text: g.p, m: g.m, stale: g.stale, w: 3 });
    });
    Object.keys(f.st || {}).forEach(function (sid) {
      (f.st[sid] || []).forEach(function (st) {
        if (COMPOUND[st[2]] && st[1] > st[0]) return;
        out.push({ a: st[0], b: st[1], src: "std", title: stdText(f, st), w: 2, callee: st[2] === "call" ? calleeOf(f, st) : null });
      });
    });
    var occByLine = {};
    (f.occ || []).forEach(function (o) { (occByLine[o[0]] = occByLine[o[0]] || []).push(o); });
    var lines = f._lines || (f.text || "").split("\n");
    for (var n = 1; n <= lines.length; n++) {
      var bits = [], seen = {};
      (occByLine[n] || []).forEach(function (o) {
        var s = D.symbols[o[3]];
        if (!s || o[4] === "d" || seen[o[3]]) return;
        seen[o[3]] = 1;
        if (isFn(s) && s.p) bits.push({ t: "calls", s: s });
        else if (/variable|field|enumerator|macro/.test(s.k)) bits.push({ t: "uses", s: s });
      });
      var im = /\[IM ([A-Za-z0-9_.:\-]+)\]/.exec(lines[n - 1] || "");
      if (im) bits.push({ t: "eq", l: im[1] });
      if (bits.length) out.push({ a: n, b: n, src: "index", bits: bits.slice(0, 4), w: 1 });
    }
    f._notes = out;
    return out;
  }
  function noteHtml(note) {
    var lab = { written: "Lantern note", std: "standard form", index: "from the index" }[note.src];
    var h = '<div class="nsrc ' + note.src + '">' + lab + (note.a !== note.b ? " &middot; lines " + note.a + "&ndash;" + note.b : " &middot; line " + note.a) + staleTag(note) + "</div>";
    if (note.src === "index") {
      h += note.bits.map(function (b) {
        if (b.t === "eq") return '<div>Implements <a class="im" data-eq="' + esc(b.l) + '">[IM ' + esc(b.l) + "]</a>" + (D.math[b.l] && D.math[b.l].img ? '<div class="eqimg"><img alt="" src="' + D.math[b.l].img + '"></div>' : "") + "</div>";
        var s = b.s, f2 = D.files[s.f];
        if (b.t === "calls") return '<div>Calls <a class="xr" href="#s/' + s.id + '">' + esc(shortName(s.q)) + "</a>: " + esc(firstLine(s.p, 140)) + "</div>";
        return '<div>Uses <a class="xr" href="#s/' + s.id + '">' + esc(shortName(s.q)) + "</a>, defined in " + pathCrumb(f2.path, s.l) + (s.p ? ": " + esc(firstLine(s.p, 100)) : "") + "</div>";
      }).join("");
    } else {
      h += "<div>" + (note.title ? "<b>" + rich(note.title) + "</b> " : "") + (note.text ? rich(note.text) : "") + "</div>";
      if (note.callee) h += '<div class="small"><a class="xr" href="#s/' + note.callee.id + '">' + esc(note.callee.q) + "</a></div>";
      (note.m || []).forEach(function (l) { h += '<span class="chip" data-eq="' + esc(l) + '">' + esc(l) + "</span>"; });
    }
    return h;
  }

  // ------------------------------------------------------------------ the code: syntax colours
  var CPP_KW = words("alignas alignof asm auto bool break case catch char char8_t char16_t char32_t class concept const consteval constexpr constinit const_cast continue co_await co_return co_yield decltype default delete do double dynamic_cast else enum explicit export extern false final float for friend goto if inline int long mutable namespace new noexcept nullptr operator override private protected public register reinterpret_cast requires return short signed sizeof static static_assert static_cast struct switch template this thread_local throw true try typedef typeid typename union unsigned using virtual void volatile wchar_t while");
  var PY_KW = words("False None True and as assert async await break class continue def del elif else except finally for from global if import in is lambda nonlocal not or pass raise return try while with yield self");
  function words(s) { var o = {}; s.split(" ").forEach(function (w) { o[w] = 1; }); return o; }
  function langOf(path) {
    var ext = (path.split(".").pop() || "").toLowerCase();
    if (/^(c|cc|cpp|cxx|h|hh|hpp|hxx|inc|cu|cuh|ipp|tpp)$/.test(ext)) return "c";
    if (ext === "py") return "py";
    if (/^(toml|sh|cmake|txt|yml|yaml)$/.test(ext) || base(path) === "CMakeLists.txt") return "hash";
    return "plain";
  }
  function imLinks(escaped) {
    return escaped.replace(/\[IM ([A-Za-z0-9_.:\-]+)\]/g, function (m, l) {
      return '<a class="im" data-eq="' + l + '" title="Show this equation">' + m + "</a>";
    });
  }
  function lineHtml(text, lang, occs, state) {
    var out = "", i = 0, n = text.length, kw = lang === "py" ? PY_KW : CPP_KW;
    var at = {};
    (occs || []).forEach(function (o) { at[o[1] - 1] = o; });
    function span(cls, s) { return '<span class="' + cls + '">' + s + "</span>"; }
    if (lang === "plain") return imLinks(esc(text));
    while (i < n) {
      if (state.block) {
        var e = text.indexOf("*/", i);
        var j = e < 0 ? n : e + 2;
        out += span("c", imLinks(esc(text.slice(i, j))));
        if (e >= 0) state.block = false;
        i = j;
        continue;
      }
      var ch = text[i], rest = text.slice(i);
      if (lang === "c" && rest.indexOf("//") === 0 || (lang !== "c" && ch === "#")) { out += span("c", imLinks(esc(rest))); break; }
      if (lang === "c" && rest.indexOf("/*") === 0) { state.block = true; out += span("c", "/*"); i += 2; continue; }
      if (ch === '"' || ch === "'") {
        var k = i + 1;
        while (k < n && text[k] !== ch) k += text[k] === "\\" ? 2 : 1;
        out += span("s", esc(text.slice(i, k + 1)));
        i = k + 1;
        continue;
      }
      if (lang === "c" && ch === "#" && /^\s*$/.test(text.slice(0, i))) {
        var m = /^#\s*[A-Za-z_]+/.exec(rest);
        if (m) { out += span("pp", esc(m[0])); i += m[0].length; continue; }
      }
      var id = /^[A-Za-z_][A-Za-z0-9_]*/.exec(rest);
      if (id) {
        var w = id[0], o = at[i], piece;
        if (o && D.symbols[o[3]]) piece = '<a class="ref' + (o[4] === "d" ? " def" : "") + '" href="#s/' + o[3] + '">' + esc(w) + "</a>";
        else piece = kw[w] ? span("k", w) : esc(w);
        out += piece;
        i += w.length;
        continue;
      }
      var num = /^[0-9][0-9A-Za-z_.']*/.exec(rest);
      if (num) { out += span("nm", esc(num[0])); i += num[0].length; continue; }
      out += esc(ch);
      i += 1;
    }
    return out;
  }
  // whether each line starts inside a block comment, so any range can be coloured on its own
  function commentStates(f, lines) {
    if (f._cst) return f._cst;
    var st = [], inb = false;
    for (var k = 0; k < lines.length; k++) {
      st.push(inb);
      var t = lines[k], i = 0;
      while (i < t.length) {
        if (inb) { var e = t.indexOf("*/", i); if (e < 0) break; inb = false; i = e + 2; continue; }
        var c1 = t.indexOf("//", i), c2 = t.indexOf("/*", i);
        if (c2 < 0 || (c1 >= 0 && c1 < c2)) break;
        inb = true; i = c2 + 2;
      }
    }
    f._cst = st;
    return st;
  }

  // ------------------------------------------------------------------ the code view
  var CODE_LADDER = ["Functions", "Steps", "Sub-steps", "Statements", "Code"];
  var NOTE_MODES = ["hover", "all", "off"];
  function CodeView(host, f, opts) {
    var cv = { f: f, host: host, open: {}, code: {}, all: !!opts.all || allLines, sheet: !!opts.sheet, line: opts.line || 0, sym: opts.sym || null, rows: {} };
    if (f.text == null) {
      host.innerHTML = '<p class="nolay">The text of this file was not available at build time.</p>';
      return cv;
    }
    var root = codeTree(f), lines = f._lines;
    cv.root = root;
    cv.open[root.id] = 1;
    function openTo(a, b, last) {
      var n = root, guard = 0;
      while (n && guard++ < 50) {
        cv.open[n.id] = 1;
        var next = (n.ch || []).filter(function (c) { return c.a <= a && c.b >= b; })[0];
        if (!next) { if (last && n !== root) cv.code[n.id] = 1; return n; }
        n = next;
      }
      return n;
    }
    if (cv.sym) {
      var fn = openTo(cv.sym.l, cv.sym.e, false);
      cv.focus = fn;
      // the function itself shows its steps; nothing below it is opened
      (fn.ch || []).forEach(function (c) { delete cv.open[c.id]; });
    } else if (cv.line && !cv.all) cv.focus = openTo(cv.line, cv.line, true);
    var occByLine = null, cst = null, lang = langOf(f.path);
    function rowsHtml(a, b) {
      if (!occByLine) { occByLine = {}; (f.occ || []).forEach(function (o) { (occByLine[o[0]] = occByLine[o[0]] || []).push(o); }); cst = commentStates(f, lines); }
      var out = [], state = { block: cst[a - 1] };
      for (var n = a; n <= b && n <= lines.length; n++) {
        var cls = n === cv.line ? " target" : (cv.sym && n >= cv.sym.l && n <= cv.sym.e ? " insym" : "");
        out.push('<div class="r' + cls + '" data-n="' + n + '"><a class="no" href="#code/' + esc(f.path) + ":" + n + '" tabindex="-1">' + n + '</a><span class="t">' + lineHtml(lines[n - 1], lang, occByLine[n], state) + "</span></div>");
      }
      return out.join("");
    }
    function chunk(a, b) { return a <= b ? '<div class="cv-code">' + rowsHtml(a, b) + "</div>" : ""; }
    function card(n, num) {
      var len = n.b - n.a + 1;
      var srcLab = { written: "Lantern note", std: "standard form", index: "from the index" }[n.src] || "";
      return '<div class="cv-card src-' + n.src + '" data-b="' + n.id + '" tabindex="0" role="button" aria-label="' + esc(flat(n.title)) + ', lines ' + n.a + " to " + n.b + '. Press Enter to open.">' +
        (num ? '<span class="num">' + num + ".</span>" : "") + '<span class="ct">' + rich(n.title) + "</span>" + staleTag(n) +
        (n.sum && n.sum !== n.title ? ' <span class="cs">' + rich(n.sum) + "</span>" : "") +
        '<span class="cmeta"><a href="#" class="crange" data-show="' + n.id + '" title="Show the real lines">lines ' + n.a + "&ndash;" + n.b + " &middot; " + plural(len, "line") + "</a>" +
        ' <span class="csrc">' + srcLab + "</span>" + (n.ch && n.ch.length ? ' <span class="cnext">' + plural(n.ch.length, "step") + "</span>" : "") +
        (n.m || []).map(function (l) { return ' <span class="chip" data-eq="' + esc(l) + '">' + esc(l) + "</span>"; }).join("") + "</span></div>";
    }
    function node(n, num) {
      var showCodeHere = cv.code[n.id] || (cv.open[n.id] && !(n.ch && n.ch.length));
      if (n !== root && !cv.open[n.id] && !cv.code[n.id]) return card(n, num);
      var inner = "";
      if (showCodeHere) inner = chunk(n.a, n.b);
      else {
        var cur = n.a, k = 0;
        n.ch.forEach(function (c) {
          inner += chunk(cur, c.a - 1);
          inner += node(c, c.kind === "stmt" ? 0 : ++k);
          cur = Math.max(cur, c.b + 1);
        });
        inner += chunk(cur, n.b);
      }
      if (n === root) return inner;
      return '<div class="cv-open d' + Math.min(n.depth, 5) + " src-" + n.src + '" data-b="' + n.id + '"><div class="cv-head" data-close="' + n.id + '" tabindex="0" role="button" title="Fold this back to its summary">' +
        '<span class="tri">&#9662;</span> ' + rich(n.title) + ' <span class="cmeta">lines ' + n.a + "&ndash;" + n.b + "</span></div>" + inner + "</div>";
    }
    cv.depth = function () {
      if (cv.all) return 4;
      var d = 0;
      (function walk(n) { if (n !== root && cv.open[n.id]) d = Math.max(d, n.depth); if (cv.code[n.id] && n !== root) d = 4; (n.ch || []).forEach(walk); })(root);
      return Math.min(d, 4);
    };
    cv.render = function (keep) {
      var body = qs(host, ".cvbody"), st = body ? body.scrollTop : 0;
      var bar = '<div class="cvbar">' + (cv.sheet ? "" : pathCrumb(f.path)) +
        '<span class="cvl">' + CODE_LADDER.map(function (n, i) { return '<button type="button" data-cvl="' + i + '" class="' + (cv.depth() === i ? "on" : "") + '" title="Open every block to this level">' + n + "</button>"; }).join("") + "</span>" +
        '<button type="button" data-notes="1" title="Lantern notes beside the code: on hover, all, or off (A)">Lantern notes: ' + SET.notes + "</button>" +
        '<label class="toggle"><input type="checkbox" data-alllines="1"' + (cv.all ? " checked" : "") + "> show all lines</label>" +
        '<a href="#" data-raw="1">' + (rawMode ? "annotated view" : "raw file") + "</a>" +
        '<a href="file://' + esc(D.project.root + "/" + f.path) + '" target="_blank">working copy</a>' +
        '<span class="muted small">' + esc((D.project.commit || "").slice(0, 10)) + (f.unindexed ? ", working copy (not indexed)" : "") + "</span></div>";
      if (rawMode) {
        host.innerHTML = bar + '<div class="cvbody"><pre class="raw"></pre></div>';
        var pre = qs(host, "pre.raw");
        if (pre) pre.textContent = f.text;
        return;
      }
      var list = cv.all ? chunk(1, lines.length) : node(root, 0);
      host.innerHTML = bar + '<div class="cvbody"><div class="cvgrid notes-' + SET.notes + '"><div class="cvlist">' + list + '<div class="hlr" hidden></div></div><div class="cvmargin"></div></div></div>';
      cv.rows = {};
      qsa(host, ".r").forEach(function (r) { cv.rows[r.getAttribute("data-n")] = r; });
      var nb = qs(host, ".cvbody");
      if (nb && keep) nb.scrollTop = st;
      if (SET.notes === "all") later(cv.allNotes, 0);
    };
    cv.scrollToLine = function (n) {
      var r = cv.rows[n] || qs(host, '[data-b="' + (cv.focus ? cv.focus.id : -1) + '"]');
      if (r && r.scrollIntoView) r.scrollIntoView({ block: "center" });
    };
    cv.toggle = function (id, how) {
      var n = findBlock(root, id);
      if (!n) return;
      if (how === "close") { delete cv.open[id]; delete cv.code[id]; (function clear(x) { (x.ch || []).forEach(function (c) { delete cv.open[c.id]; delete cv.code[c.id]; clear(c); }); })(n); }
      else if (how === "code") cv.code[id] = 1;
      else { cv.open[id] = 1; if (!n.ch.length) cv.code[id] = 1; }
      cv.render(true);
      var el = qs(host, '[data-b="' + id + '"]');
      if (el && el.scrollIntoView && how !== "close") el.scrollIntoView({ block: "nearest" });
      ladderRefresh();
    };
    cv.level = function (k) {
      if (k >= 4) { cv.all = true; }
      else {
        cv.all = false; cv.open = {}; cv.code = {}; cv.open[root.id] = 1;
        (function walk(n) { (n.ch || []).forEach(function (c) { if (c.depth <= k) cv.open[c.id] = 1; walk(c); }); })(root);
      }
      cv.render(true);
      ladderRefresh();
    };
    // the note for a line: the innermost written one, else the statement, else the index
    cv.noteAt = function (n) {
      var best = null;
      lineNotes(f).forEach(function (x) {
        if (n < x.a || n > x.b) return;
        if (!best || x.w > best.w || (x.w === best.w && (x.b - x.a) < (best.b - best.a))) best = x;
      });
      return best;
    };
    cv.showNote = function (note) {
      var grid = qs(host, ".cvgrid"), hl = qs(host, ".hlr"), m = qs(host, ".cvmargin");
      if (!grid || !hl || !m || SET.notes === "off") return;
      if (!note) { hl.hidden = true; if (SET.notes === "hover") m.innerHTML = ""; return; }
      var ra = cv.rows[note.a], rb = cv.rows[note.b] || ra;
      if (!ra) return;
      hl.hidden = false;
      hl.className = "hlr " + note.src;
      hl.style.top = ra.offsetTop + "px";
      hl.style.height = (rb.offsetTop + rb.offsetHeight - ra.offsetTop) + "px";
      if (SET.notes === "hover") m.innerHTML = '<div class="mnote ' + note.src + '" style="top:' + ra.offsetTop + 'px">' + noteHtml(note) + "</div>";
      else qsa(m, ".mnote").forEach(function (x) { x.classList.toggle("hot", x.getAttribute("data-a") === String(note.a)); });
    };
    // every note of the shown lines at once, stacked without overlap
    cv.allNotes = function () {
      var m = qs(host, ".cvmargin");
      if (!m) return;
      var notes = lineNotes(f).filter(function (x) { return cv.rows[x.a]; });
      var byA = {};
      notes.forEach(function (x) { var o = byA[x.a]; if (!o || x.w > o.w) byA[x.a] = x; });
      var list = Object.keys(byA).map(function (k) { return byA[k]; }).sort(function (a, b) { return a.a - b.a; });
      m.innerHTML = list.map(function (x) { return '<div class="mnote ' + x.src + '" data-a="' + x.a + '">' + noteHtml(x) + "</div>"; }).join("");
      var els = qsa(m, ".mnote"), hs = els.map(function (e) { return e.offsetHeight || 40; }), bottom = 0;
      els.forEach(function (e, i) {
        var want = cv.rows[list[i].a].offsetTop, top = Math.max(want, bottom + 4);
        e.style.top = top + "px";
        bottom = top + hs[i];
      });
      m.style.minHeight = bottom + "px";
    };
    cv.render(false);
    if (cv.line || cv.sym) later(function () { cv.scrollToLine(cv.line || (cv.sym && cv.sym.l)); }, 0);
    return cv;
  }

  // ------------------------------------------------------------------ hover cards (blocks, arrows, links)
  var HC = { timer: null, hide: null, cur: null, key: null };
  function cardsBox() { return $("cards"); }
  function placeCard(el, rect) {
    var W = vw(), H = vh(), w = el.offsetWidth || 300, h = el.offsetHeight || 160, m = 8;
    var x = rect.right + m, y = rect.top;
    if (x + w > W - m) x = rect.left - w - m;
    if (x < m) { x = Math.max(m, Math.min(W - w - m, rect.left)); y = rect.bottom + m; }
    if (y + h > H - m) y = Math.max(stripH() + m, H - h - m);
    el.style.left = Math.round(x) + "px";
    el.style.top = Math.round(Math.max(y, stripH() + 4)) + "px";
  }
  function cardShell(title, body, kind) {
    return '<div class="chead"><span class="ctitle">' + title + '</span><button type="button" class="cpin" data-pin="1" aria-pressed="false" title="Pin this card (it stays, and can be dragged)">pin</button>' +
      '<button type="button" class="cx" data-cclose="1" aria-label="Close">&times;</button></div><div class="cbody ' + (kind || "") + '">' + body + "</div>";
  }
  function showCard(key, html, rect, pinned) {
    var box = cardsBox();
    if (!box) return null;
    if (!pinned && HC.cur && HC.key === key) return HC.cur;
    closeUnpinned();
    var el = document.createElement("div");
    el.className = "hcard glass" + (pinned ? " pinned" : "");
    el.setAttribute("role", "dialog");
    el.setAttribute("aria-label", "Details");
    el.innerHTML = html;
    box.appendChild(el);
    placeCard(el, rect);
    if (!pinned) { HC.cur = el; HC.key = key; }
    return el;
  }
  function closeUnpinned() {
    if (HC.cur && HC.cur.parentNode) HC.cur.parentNode.removeChild(HC.cur);
    HC.cur = null; HC.key = null;
  }
  function scheduleCard(key, make, rect, delay) {
    if (!SET.card) return;
    if (HC.hide) { clearTimeout(HC.hide); HC.hide = null; }
    if (HC.timer) clearTimeout(HC.timer);
    if (HC.key === key) return;
    HC.timer = later(function () { HC.timer = null; var r = typeof rect === "function" ? rect() : rect; if (r) showCard(key, make(), r, false); }, delay == null ? 250 : delay);
  }
  function cancelCard() {
    if (HC.timer) { clearTimeout(HC.timer); HC.timer = null; }
    if (HC.hide) clearTimeout(HC.hide);
    HC.hide = later(function () { HC.hide = null; closeUnpinned(); }, 150);
  }
  function showInButtons(href) {
    var it = itemOf(href);
    if (!it) return "";
    var b = [];
    b.push('<a href="' + esc(href) + '">Open</a>');
    b.push('<a href="#" data-more="' + esc(href) + '">More</a>');
    var where = [];
    if (MODE !== "flow") where.push('<a href="#" data-showin="flow" data-of="' + esc(href) + '">pipeline</a>');
    if (MODE !== "build" && HAS_LAYERS) where.push('<a href="#" data-showin="build" data-of="' + esc(href) + '">layers</a>');
    if (MODE !== "dirs" && HAS_DIRS) where.push('<a href="#" data-showin="dirs" data-of="' + esc(href) + '">folders</a>');
    return '<div class="cact">' + b.join(" &middot; ") + (where.length ? ' <span class="muted">Show in</span> ' + where.join(", ") : "") + "</div>";
  }
  function blockCard(href, n) {
    var it = itemOf(href);
    if (!it) return cardShell(esc(href), '<a href="' + esc(href) + '">Go there</a>');
    var t = blockText(it), h = "";
    var lvl = { concept: "concept", layer: "layer", file: "file", symbol: "function or type", dir: "folder" }[it.t];
    if (t.path && it.t !== "dir") h += '<div class="cpath">' + pathCrumb(t.path, t.line, t.end) + "</div>";
    if (t.where) h += '<div class="small muted">' + esc(t.where) + "</div>";
    h += "<p>" + esc(firstLine(t.long || t.sum, 220) || t.sum) + "</p>";
    var counts = "";
    if (it.t === "symbol") {
      var s = D.symbols[it.id];
      counts = "called by " + ((s.cr || []).length) + " &middot; calls " + ((s.ce || []).length);
    } else if (n && CUR.view) {
      var ins = 0, outs = 0, ni = 0, no = 0;
      CUR.view.edges.forEach(function (e) {
        if (e.to === n.id) { ins += e.count || 0; ni++; }
        if (e.from === n.id) { outs += e.count || 0; no++; }
      });
      counts = "in: " + plural(ni, "arrow") + (ins ? " (" + ins + " links)" : "") + " &middot; out: " + plural(no, "arrow") + (outs ? " (" + outs + " links)" : "");
    }
    if (counts) h += '<div class="small muted">' + counts + "</div>";
    h += showInButtons(href);
    return cardShell('<span class="tagx">' + lvl + "</span> " + esc(t.title), h);
  }
  function symLink(id) {
    var s = D.symbols[id];
    return s ? '<a class="xr" href="#s/' + id + '">' + esc(shortName(s.q)) + "</a>" : "?";
  }
  function edgeCard(i) {
    var e = CUR.view && CUR.view.edges[i];
    if (!e) return "";
    var h = "";
    if (e.flow) h += '<p class="flowlab">Carries: ' + rich(String(e.label || "").split("\n")[0]) + "</p>";
    var counts = e.libs ? e.libs.join(", ") : depText(e);
    if (counts) h += '<p class="small">' + esc(counts || e.tip || "") + "</p>";
    else if (e.tip) h += '<p class="small">' + esc(e.tip) + "</p>";
    if (e.brk) {
      var fromN = CUR.byId[e.from], toN = CUR.byId[e.to];
      h += '<p class="brk">Layer break: this arrow goes upward. A lower layer uses a higher one, which the layering does not allow; the files below cause it.</p>';
      if (fromN && toN) h += '<p class="small muted">' + esc(nodeLabel(e.from)) + " is below " + esc(nodeLabel(e.to)) + " in the stack.</p>";
    }
    if (e.fp && e.fp.length) h += '<div class="small"><b>Main files</b><ul class="plain">' + e.fp.map(function (x) {
      return '<li><a href="#f/' + esc(x[0]) + '">' + esc(base(x[0])) + '</a> &rarr; <a href="#f/' + esc(x[1]) + '">' + esc(base(x[1])) + '</a> <span class="muted">' + x[2] + "</span></li>";
    }).join("") + "</ul></div>";
    if (e.top && e.top.length) h += '<div class="small"><b>Main ' + (e.top[0][5] === "c" ? "calls" : "links") + '</b><ul class="plain">' + e.top.map(function (x) {
      var f = D.files[x[3]];
      return "<li>" + symLink(x[0]) + " &rarr; " + symLink(x[1]) + (x[2] > 1 ? ' <span class="muted">x' + x[2] + "</span>" : "") + (x[5] === "u" ? ' <span class="muted">uses</span>' : "") +
        (f ? ' <a class="muted" href="#code/' + esc(f.path) + ":" + x[4] + '">' + esc(base(f.path)) + ":" + x[4] + "</a>" : "") + "</li>";
    }).join("") + "</ul></div>";
    var a = CUR.byId[e.from], b = CUR.byId[e.to];
    h += '<div class="cact">' + (a && a.href ? '<a href="' + esc(a.href) + '">' + esc(nodeLabel(e.from)) + "</a>" : "") + " &rarr; " + (b && b.href ? '<a href="' + esc(b.href) + '">' + esc(nodeLabel(e.to)) + "</a>" : "") + "</div>";
    return cardShell((e.brk ? '<span class="tagx brk">break</span> ' : e.flow ? '<span class="tagx flow">flow</span> ' : '<span class="tagx">link</span> ') + esc(edgeTitle(e)), h);
  }
  function edgeHot(i, on) {
    var z = zoomer();
    if (!z || !CUR.view) return;
    var e = CUR.view.edges[i];
    qsa(z, "g.edge.hot").forEach(function (g) { g.classList.remove("hot"); });
    qsa(z, "g.node.ends").forEach(function (g) { g.classList.remove("ends"); });
    if (!on || !e) return;
    var g = qs(z, 'g.edge[data-e="' + i + '"]');
    if (g) g.classList.add("hot");
    [e.from, e.to].forEach(function (id) { var n = CUR.byId[id]; if (n && n.g.classList) n.g.classList.add("ends"); });
  }
  function rectOf(el) { return el && el.getBoundingClientRect ? el.getBoundingClientRect() : { left: 100, top: 100, right: 200, bottom: 140, width: 100, height: 40 }; }
  // a card dragged by its header once pinned
  function cardDrag(e) {
    var head = e.target.closest ? e.target.closest(".hcard.pinned .chead") : null;
    if (!head || e.target.closest("button")) return;
    var el = head.parentNode, r = rectOf(el), sx = e.clientX, sy = e.clientY;
    e.preventDefault();
    function mv(ev) { el.style.left = (r.left + ev.clientX - sx) + "px"; el.style.top = Math.max(stripH(), r.top + ev.clientY - sy) + "px"; }
    function upf() { window.removeEventListener("pointermove", mv); window.removeEventListener("pointerup", upf); }
    window.addEventListener("pointermove", mv);
    window.addEventListener("pointerup", upf);
  }

  // ------------------------------------------------------------------ the sheet
  // A non-modal panel with three tabs. Docks to the bottom, left or right (drag its handle to an
  // edge) or floats where dropped; detents when docked; size and place are kept in localStorage.
  var SH_DEFAULT = { dock: "bottom", detent: "hidden", last: "half", size: {}, float: { x: 80, y: 120, w: 520, h: 420 }, tab: "exp" };
  var SH = JSON.parse(JSON.stringify(SH_DEFAULT));
  (function () { var s = load("sheet", null); if (s) Object.keys(s).forEach(function (k) { SH[k] = s[k]; }); SH.userHid = false; })();
  var SUBJ = null, SUBJ_EQ = null, CVS = null, CVC = null;
  var DETENTS = ["peek", "half", "full"];
  function saveSheet() { save("sheet", SH); }
  function detentSize(dock, d) {
    var big = dock === "bottom" ? vh() - stripH() : vw();
    if (d === "peek") return dock === "bottom" ? 140 : 300;
    if (d === "full") return big - (dock === "bottom" ? 6 : 56);
    if (d === "custom" && SH.size[dock]) return Math.max(100, Math.min(SH.size[dock], big - 6));
    return Math.round(big * (dock === "bottom" ? 0.48 : 0.4));
  }
  function shApply(noPan) {
    var el = $("sheet");
    if (!el) return;
    var hid = SH.detent === "hidden";
    el.hidden = hid;
    el.className = "glass dock-" + SH.dock + " det-" + SH.detent;
    var st = el.style, top = stripH();
    st.left = st.right = st.top = st.bottom = st.width = st.height = "";
    if (SH.dock === "bottom") { st.left = "0px"; st.right = "0px"; st.bottom = "0px"; st.height = detentSize("bottom", SH.detent) + "px"; }
    else if (SH.dock === "left") { st.left = "0px"; st.top = top + "px"; st.bottom = "0px"; st.width = detentSize("left", SH.detent) + "px"; }
    else if (SH.dock === "right") { st.right = "0px"; st.top = top + "px"; st.bottom = "0px"; st.width = detentSize("right", SH.detent) + "px"; }
    else {
      var fl = SH.float;
      fl.w = Math.min(Math.max(fl.w, 260), vw() - 20); fl.h = Math.min(Math.max(fl.h, 140), vh() - top - 10);
      fl.x = Math.min(Math.max(fl.x, 0), vw() - 80); fl.y = Math.min(Math.max(fl.y, top), vh() - 60);
      st.left = fl.x + "px"; st.top = fl.y + "px"; st.width = fl.w + "px"; st.height = fl.h + "px";
    }
    var g = $("sheet-grip");
    if (g) g.setAttribute("aria-label", "Sheet handle (" + (hid ? "hidden" : SH.dock + ", " + SH.detent) + "): drag to move or resize; Enter cycles the size; S toggles");
    var b = $("sheet-body");
    if (b) b.classList.toggle("split", SH.tab === "code" && !hid && (el.offsetWidth || 0) >= 1000);
    saveSheet();
    layoutCanvas();
    if (!hid && !noPan) keepSelVisible();
    mmPlace();
  }
  function sheetOpen(tab, detent) {
    if (tab) SH.tab = tab;
    if (SH.detent === "hidden") SH.detent = detent || SH.last || "half";
    shApply();
    sheetRender();
  }
  function sheetHide() {
    if (SH.detent !== "hidden") SH.last = SH.detent;
    SH.detent = "hidden";
    shApply();
  }
  function sheetToggle() { if (SH.detent === "hidden") sheetOpen(); else sheetHide(); }
  function cycleDetent() {
    var i = DETENTS.indexOf(SH.detent);
    SH.detent = DETENTS[(i + 1) % DETENTS.length];
    shApply();
  }
  function subjectFile(href) {
    var r = parse(href);
    return fileOf(r);
  }
  function mathFor(href) {
    var r = parse(href), labels = [];
    if (r.t === "concept") labels = D.concepts[r.id].math.slice();
    else if (r.t === "file" || r.t === "code") labels = fileMath(FILES[r.path]);
    else if (r.t === "symbol") {
      var s = D.symbols[r.id], f = D.files[s.f];
      labels = (s.m || []).slice();
      (f.regions || []).forEach(function (g) { if (g.a >= s.l && g.b <= s.e) (g.m || []).forEach(function (l) { labels.push(l); }); });
      var lines = (f.text || "").split("\n").slice(s.l - 1, s.e).join("\n"), re = /\[IM ([A-Za-z0-9_.:\-]+)\]/g, m;
      while ((m = re.exec(lines))) labels.push(m[1]);
    } else if (r.t === "top" && SINGLE_ROOT) labels = D.concepts[SINGLE_ROOT].math.slice();
    if (SUBJ_EQ) labels.unshift(SUBJ_EQ);
    return uniq(labels);
  }
  // ------------------------------------------------------------------ extension points
  // Three registries, so later features plug in without a rewrite: sheet tabs, actions on a target,
  // and badges computed from facts (content.json "facts": [{target, kind, payload}], by stable id).
  var TABS = [];
  function registerTab(t) { TABS = TABS.filter(function (x) { return x.id !== t.id; }).concat([t]); }
  var ACTIONS = [];
  function registerAction(a) { ACTIONS = ACTIONS.filter(function (x) { return x.id !== a.id; }).concat([a]); }
  var BADGES = [];
  function registerBadge(fn) { BADGES.push(fn); }
  function factsFor(id) { return (D.facts && D.facts[id]) || []; }
  function badgesFor(id) {
    var fs = factsFor(id), out = [];
    if (!fs.length) return "";
    BADGES.forEach(function (fn) { (fn(id, fs) || []).forEach(function (b) { out.push(b); }); });
    return out.map(function (b) { return '<span class="badge ' + esc(b.cls || "") + '" title="' + esc(b.title || "") + '">' + esc(b.text) + "</span>"; }).join("");
  }
  function actionsRow(href) {
    var id = tid(href), list = ACTIONS.filter(function (a) { return !a.when || a.when(id); });
    if (!list.length) return "";
    return '<div class="acts">' + list.map(function (a) {
      var on = a.run && (!a.enabled || a.enabled(id));
      return '<button type="button" data-act="' + esc(a.id) + '" data-of="' + esc(href) + '"' + (on ? "" : " disabled") +
        ' title="' + esc(on ? a.title || a.label : a.why || "not available") + '">' + esc(a.label) + "</button>";
    }).join("") + "</div>";
  }
  registerTab({ id: "exp", label: function () { return "Explanation"; } });
  registerTab({ id: "math", label: function (s) { return "Math (" + mathFor(s).length + ")"; } });
  registerTab({ id: "code", label: function () { return "Code"; }, when: function (s, f, onCanvas) { return !!f && !onCanvas; } });
  var HELPER = "needs the local helper (planned)";
  registerAction({ id: "try", label: "Try it", why: HELPER, when: function (id) { return /^(symbol|file|eq):/.test(id); } });
  registerAction({ id: "check", label: "Check this", why: HELPER, when: function (id) { return /^(eq|symbol|region):/.test(id); } });
  registerAction({ id: "test", label: "Test this", why: HELPER, when: function (id) { return /^(symbol|file):/.test(id); } });
  // the default badge: one per kind of fact, with its count
  registerBadge(function (id, fs) {
    var by = {};
    fs.forEach(function (f) { by[f.kind] = (by[f.kind] || 0) + 1; });
    return Object.keys(by).map(function (k) { return { text: k + (by[k] > 1 ? " " + by[k] : ""), title: "facts of kind " + k + " about " + id, cls: "k-" + k }; });
  });
  window.Lantern = { registerTab: registerTab, registerAction: registerAction, registerBadge: registerBadge, factsFor: factsFor, id: function (h) { return tid(h); } };

  function panelFor(href) { return actionsRow(href) + panelBody(href); }
  function panelBody(href) {
    var r = parse(href);
    if (r.t === "top") return topPanel();
    if (r.t === "concept") return (r.id === SINGLE_ROOT ? topPanel() + "<hr>" : "") + conceptPanel(r.id);
    if (r.t === "layers") return layersPanel();
    if (r.t === "layer") return layerPanel(r.id);
    if (r.t === "dir") return dirPanel(r.d);
    if (r.t === "file" || r.t === "code") return filePanel(FILES[r.path]);
    if (r.t === "symbol") return symbolPanel(D.symbols[r.id]);
    return "";
  }
  function mathHtml(href) {
    var labels = mathFor(href), f = subjectFile(href);
    if (!labels.length) return '<p class="muted">No equations are tied to this part. Equations appear here for concepts, files and functions whose code cites them as [IM label].</p>';
    return "<h3>Equations (" + labels.length + ")</h3>" + labels.map(function (l, i) { return eqBlock(l, i === 0 && l === SUBJ_EQ, f && f.path); }).join("");
  }
  function sheetRender() {
    var el = $("sheet");
    if (!el || SH.detent === "hidden" || !SUBJ) return;
    var f = subjectFile(SUBJ);
    var codeOnCanvas = CUR.kind === "code" && f && CVC && CVC.f === f;
    var tabs = TABS.filter(function (t) { return !t.when || t.when(SUBJ, f, codeOnCanvas); }).map(function (t) { return [t.id, t.label(SUBJ, f)]; });
    if (!tabs.some(function (t) { return t[0] === SH.tab; })) SH.tab = "exp";
    $("sheet-tabs").innerHTML = tabs.map(function (t) {
      return '<button type="button" role="tab" data-tab="' + t[0] + '" aria-selected="' + (SH.tab === t[0]) + '" class="' + (SH.tab === t[0] ? "on" : "") + '">' + t[1] + "</button>";
    }).join("");
    $("sheet-title").innerHTML = '<span class="muted small">' + esc(placeKind(SUBJ)) + "</span> " + esc(clip(placeTitle(SUBJ), 60)) +
      (f ? " " + pathCrumb(f.path) : "");
    var pe = $("panel"), pm = $("sheet-math"), pc = $("sheet-code");
    pe.hidden = SH.tab !== "exp"; pm.hidden = SH.tab !== "math"; pc.hidden = SH.tab !== "code";
    // a registered tab other than the three built in renders into its own pane
    TABS.forEach(function (t) {
      if (!t.render) return;
      var pane = $("sheet-tab-" + t.id);
      if (!pane || !pane.parentNode) {
        pane = document.createElement("div");
        pane.id = "sheet-tab-" + t.id; pane.className = "xpane"; pane.setAttribute("role", "tabpanel");
        $("sheet-body").appendChild(pane);
      }
      pane.hidden = SH.tab !== t.id;
      if (SH.tab === t.id && pane.getAttribute("data-for") !== SUBJ) { pane.innerHTML = t.render(SUBJ, tid(SUBJ)); pane.setAttribute("data-for", SUBJ); }
    });
    // only the open tab is built; the code is the largest and is built only when asked for
    if (SH.tab === "exp" && pe.getAttribute("data-for") !== SUBJ) { pe.innerHTML = panelFor(SUBJ); pe.setAttribute("data-for", SUBJ); pe.scrollTop = 0; }
    if (SH.tab === "math" && pm.getAttribute("data-for") !== SUBJ + "|" + SUBJ_EQ) { pm.innerHTML = mathHtml(SUBJ); pm.setAttribute("data-for", SUBJ + "|" + SUBJ_EQ); pm.scrollTop = 0; }
    if (SH.tab === "code" && f && pc.getAttribute("data-for") !== SUBJ + "|" + rawMode) {
      pc.innerHTML = "";
      var hostEl = document.createElement("div"), side = document.createElement("div");
      hostEl.className = "cvhost"; side.className = "cvside";
      pc.appendChild(hostEl); pc.appendChild(side);
      var r = parse(SUBJ);
      CVS = CodeView(hostEl, f, { sheet: true, sym: r.t === "symbol" ? D.symbols[r.id] : null, line: r.t === "code" ? r.line : 0 });
      side.innerHTML = mathHtml(SUBJ);
      pc.setAttribute("data-for", SUBJ + "|" + rawMode);
    }
    var b = $("sheet-body");
    if (b) b.classList.toggle("split", SH.tab === "code" && (el.offsetWidth || 0) >= 1000);
  }
  function setSubject(href, tab) {
    SUBJ = href;
    SUBJ_EQ = null;
    ["panel", "sheet-math", "sheet-code"].forEach(function (id) { var x = $(id); if (x && x.removeAttribute) x.removeAttribute("data-for"); });
    if (tab) SH.tab = tab;
    sheetRender();
  }
  // the handle: drag along the dock to resize (a fast flick snaps to the next detent), drag away
  // from the edge to move (snap zones light up), tap to cycle the detents, double tap to hide
  var lastTap = 0, tapTimer = null;
  function sheetPointer(e, isEdge) {
    var el = $("sheet");
    if (!el || e.button > 0) return;
    e.preventDefault();
    var r0 = rectOf(el), sx = e.clientX, sy = e.clientY, mode = null, samples = [];
    var dock0 = SH.dock;
    function size() { return dock0 === "bottom" ? el.offsetHeight : el.offsetWidth; }
    var start = size();
    function zone(x, y) {
      if (x < 70) return "left";
      if (x > vw() - 70) return "right";
      if (y > vh() - 70) return "bottom";
      return null;
    }
    function showZones(z) {
      var s = $("snap");
      if (!s) return;
      s.hidden = false;
      qsa(s, "[data-z]").forEach(function (d) { d.classList.toggle("on", d.getAttribute("data-z") === z); });
    }
    function mv(ev) {
      var dx = ev.clientX - sx, dy = ev.clientY - sy;
      samples.push([ev.clientX, ev.clientY, Date.now()]);
      if (samples.length > 6) samples.shift();
      if (!mode) {
        if (Math.abs(dx) + Math.abs(dy) < 5) return;
        if (isEdge) mode = "resize";
        else if (SH.dock === "float") mode = "move";
        else if (SH.dock === "bottom") mode = Math.abs(dx) > Math.abs(dy) * 1.5 && Math.abs(dx) > 30 ? "move" : "resize";
        else mode = Math.abs(dy) > Math.abs(dx) * 1.5 && Math.abs(dy) > 30 ? "move" : "resize";
        if (mode === "resize" && SH.dock === "float") mode = "fresize";
      }
      if (mode === "resize") {
        var d = dock0 === "bottom" ? -dy : dock0 === "left" ? dx : -dx;
        var big = dock0 === "bottom" ? vh() - stripH() - 4 : vw() - 40;
        var nsz = Math.max(60, Math.min(big, start + d));
        SH.size[dock0] = nsz; SH.detent = "custom";
        if (dock0 === "bottom") el.style.height = nsz + "px"; else el.style.width = nsz + "px";
        // leave the bottom dock by dragging sideways far enough
        if (dock0 === "bottom" && Math.abs(dx) > 120 && Math.abs(dx) > Math.abs(dy)) mode = "move";
      } else if (mode === "fresize") {
        SH.float.w = Math.max(260, r0.width + dx); SH.float.h = Math.max(140, r0.height + dy);
        el.style.width = SH.float.w + "px"; el.style.height = SH.float.h + "px";
      }
      if (mode === "move") {
        if (SH.dock !== "float") {
          SH.float.w = Math.min(r0.width, Math.max(360, vw() * 0.45)); SH.float.h = Math.min(r0.height, Math.max(260, vh() * 0.5));
          SH.dock = "float";
          if (SH.detent === "custom" || SH.detent === "hidden") SH.detent = "half";
          shApply(true);
        }
        SH.float.x = ev.clientX - Math.min(SH.float.w / 2, 120); SH.float.y = ev.clientY - 12;
        el.style.left = SH.float.x + "px"; el.style.top = Math.max(stripH(), SH.float.y) + "px";
        showZones(zone(ev.clientX, ev.clientY));
      }
    }
    function upf(ev) {
      window.removeEventListener("pointermove", mv);
      window.removeEventListener("pointerup", upf);
      var s = $("snap");
      if (s) s.hidden = true;
      if (!mode) {
        if (isEdge) return;
        var now = Date.now();
        if (now - lastTap < 320) { if (tapTimer) clearTimeout(tapTimer); tapTimer = null; lastTap = 0; sheetHide(); return; }
        lastTap = now;
        tapTimer = later(function () { tapTimer = null; cycleDetent(); }, 260);
        return;
      }
      if (mode === "move") {
        var z = zone(ev.clientX, ev.clientY);
        if (z) { SH.dock = z; SH.detent = SH.last && SH.last !== "hidden" ? SH.last : "half"; if (SH.detent === "custom" && !SH.size[z]) SH.detent = "half"; }
      } else if (mode === "resize") {
        // a fast flick snaps to the next detent in its direction
        var a = samples[0], b = samples[samples.length - 1], v = 0;
        if (a && b && b[2] > a[2]) v = (dock0 === "bottom" ? a[1] - b[1] : dock0 === "left" ? b[0] - a[0] : a[0] - b[0]) / (b[2] - a[2]);
        if (Math.abs(v) > 0.6) {
          var cur = size(), sizes = DETENTS.map(function (d) { return [d, detentSize(dock0, d)]; });
          var pick = null;
          if (v > 0) pick = sizes.filter(function (x) { return x[1] > cur + 10; })[0];
          else pick = sizes.filter(function (x) { return x[1] < cur - 10; }).pop() || ["hidden", 0];
          SH.detent = pick ? pick[0] : "full";
          if (SH.detent === "hidden") { SH.last = "peek"; }
        } else if (size() < 80) SH.detent = "hidden";
      }
      if (SH.detent !== "hidden") SH.last = SH.detent;
      shApply();
      sheetRender();
      logEv("sheet-dock", SH.dock, { detent: SH.detent, how: mode });
    }
    window.addEventListener("pointermove", mv);
    window.addEventListener("pointerup", upf);
  }
  var CODE_WRAP = null;
  function layoutCanvas() {
    var host = CUR.kind === "code" ? CODE_WRAP : null;
    if (!host) return;
    var F = freeRect();
    host.style.left = F.l + "px"; host.style.top = F.t + "px"; host.style.width = F.w + "px"; host.style.height = F.h + "px";
  }

  // ------------------------------------------------------------------ the outline drawer
  var outlineMode = null;
  function buildOutline() {
    function fileLi(p) {
      var f = FILES[p];
      return '<li class="file"><a href="#f/' + esc(p) + '" data-o="f:' + esc(p) + '" title="' + esc(p + (f && f.plain ? ": " + firstLine(f.plain) : "")) + '">' + esc(base(p)) + "</a></li>";
    }
    function conceptLi(id) {
      var c = D.concepts[id];
      var inner = c.children.map(conceptLi).join("") + c.members.map(fileLi).join("");
      return '<li><details data-c="' + esc(id) + '"><summary><a href="#c/' + esc(id) + '" data-o="c:' + esc(id) + '" title="' + esc(firstLine(c.plain)) + '">' +
        esc(c.title) + '</a> <span class="count">' + (c.children.length + c.members.length) + "</span></summary><ul>" + inner + "</ul></details></li>";
    }
    function layerLi(id) {
      var l = D.layers[id];
      return '<li><details data-l="' + esc(id) + '"><summary><a href="#l/' + esc(id) + '" data-o="l:' + esc(id) + '" title="' + esc(firstLine(l.plain)) + '">' + esc(l.title) +
        '</a> <span class="count">' + l.members.length + "</span>" + (l.side ? ' <span class="count">beside</span>' : "") + "</summary><ul>" + l.members.map(fileLi).join("") + "</ul></details></li>";
    }
    function dirLi(d) {
      var subs = Object.keys(DIR_SUB[d] || {}).sort();
      return '<li><details data-d="' + esc(d) + '"><summary><a href="#d/' + esc(d) + '" data-o="d:' + esc(d) + '">' + esc(base(d)) + '/</a> <span class="count">' +
        (subs.length + DIR_FILES[d].length) + "</span></summary><ul>" + subs.map(dirLi).join("") + DIR_FILES[d].slice().sort().map(fileLi).join("") + "</ul></details></li>";
    }
    outlineMode = MODE;
    var o = $("outline");
    if (MODE === "build") {
      o.innerHTML = '<p class="ohead">How it is built: layers, top to bottom</p><ul><li><a href="#L" data-o="L"><b>All layers</b></a></li>' + D.layer_order.map(layerLi).join("") + "</ul>";
    } else if (MODE === "dirs") {
      o.innerHTML = '<p class="ohead">Where it lives: folders</p><ul><li><a href="#d/" data-o="d:"><b>' + esc(D.project.title) + "/</b></a></li>" +
        Object.keys(DIR_SUB[""]).sort().map(dirLi).join("") + DIR_FILES[""].slice().sort().map(fileLi).join("") + "</ul>";
    } else {
      var top = SINGLE_ROOT ? "" : '<li><a href="#" data-o="top"><b>' + esc(D.project.title) + "</b></a></li>";
      o.innerHTML = '<p class="ohead">How it works: stages and concepts</p><ul>' + top + D.roots.map(conceptLi).join("") + "</ul>";
    }
  }
  function cssq(s) { return String(s).replace(/["\\]/g, "\\$&"); }
  function markOutline(c, r) {
    var root = $("outline");
    qsa(root, "a.cur, a.onpath").forEach(function (a) { a.classList.remove("cur", "onpath"); });
    var key = null;
    c.forEach(function (x) {
      var sel = x.id ? ["c", x.id] : x.lid ? ["l", x.lid] : x.dir != null && x.level !== "folders" ? ["d", x.dir] : null;
      if (sel) {
        var d = qs(root, "details[data-" + sel[0] + '="' + cssq(sel[1]) + '"]');
        if (d) d.open = true;
        var a = qs(root, 'a[data-o="' + sel[0] + ":" + cssq(sel[1]) + '"]');
        if (a) a.classList.add("onpath");
        key = sel[0] + ":" + sel[1];
      }
      if (x.path) key = "f:" + x.path;
    });
    if (r.t === "top") key = "top";
    if (r.t === "layers") key = "L";
    if (r.t === "dir" && !r.d) key = "d:";
    var cur = key && qs(root, 'a[data-o="' + cssq(key) + '"]');
    if (cur) cur.classList.add("cur");
    return cur;
  }
  function drawerOpen(on) {
    var d = $("drawer");
    if (!d || !SET.drawer) return;
    if (on === undefined) on = !d.classList.contains("open");
    d.classList.toggle("open", on);
    d.setAttribute("aria-hidden", on ? "false" : "true");
    logEv("drawer", on ? "open" : "close");
    if (on) {
      if (outlineMode !== MODE) buildOutline();
      var cur = markOutline(chain(parse(location.hash)), parse(location.hash));
      if (cur && cur.scrollIntoView) cur.scrollIntoView({ block: "center" });
      if (cur && cur.focus) cur.focus();
    }
  }

  // ------------------------------------------------------------------ the jump palette (Cmd-K)
  var PAL = null, palSel = 0, palHits = [];
  function palIndex() {
    if (PAL) return PAL;
    PAL = [];
    Object.keys(D.concepts).forEach(function (id) {
      var c = D.concepts[id];
      PAL.push({ t: c.title, k: "concept", h: "#c/" + id, path: conceptPath(id).map(function (x) { return D.concepts[x].title; }).join(" > "), p: c.plain, w: 0 });
    });
    D.layer_order.forEach(function (id) { var l = D.layers[id]; PAL.push({ t: l.title, k: "layer", h: "#l/" + id, path: "How it is built", p: l.plain, w: 0 }); });
    Object.keys(DIR_SUB).forEach(function (d) { if (d) PAL.push({ t: d + "/", k: "folder", h: "#d/" + d, path: "Where it lives", p: "", w: 1 }); });
    D.files.forEach(function (f) { PAL.push({ t: f.path, k: "file", h: "#f/" + f.path, path: f.concept && D.concepts[f.concept] ? D.concepts[f.concept].title : "", p: f.plain || "", w: 1 }); });
    Object.keys(D.symbols).forEach(function (id) {
      var s = D.symbols[id];
      if (s.o || s.p) PAL.push({ t: s.q, k: s.k.replace(/_/g, " "), h: "#s/" + id, path: D.files[s.f].path + ":" + s.l, p: s.p || "", w: 2 });
    });
    Object.keys(D.math).forEach(function (l) {
      var e = D.math[l];
      PAL.push({ t: l, k: "equation", h: "#eq/" + l, path: (e.number ? "(" + e.number + ") " : "") + (e.section || ""), p: e.tex || "", w: 2 });
    });
    PAL.forEach(function (x) { x.lt = x.t.toLowerCase(); x.lp = String(x.p || "").toLowerCase(); });
    return PAL;
  }
  // fuzzy: the letters in order, with a bonus for word starts and runs; plain-text words as a fallback
  function fuzzy(q, s) {
    var qi = 0, score = 0, run = 0, last = -2;
    for (var i = 0; i < s.length && qi < q.length; i++) {
      if (s.charAt(i) === q.charAt(qi)) {
        var start = i === 0 || /[\s\/:_.\-]/.test(s.charAt(i - 1));
        run = last === i - 1 ? run + 1 : 0;
        score += 1 + (start ? 3 : 0) + run * 2;
        last = i; qi++;
      }
    }
    return qi === q.length ? score - s.length * 0.02 : -1;
  }
  function palSearch(qv) {
    var q = qv.toLowerCase().replace(/\s+/g, " ").trim();
    if (!q) return [];
    var toks = q.split(" "), res = [];
    palIndex().forEach(function (x) {
      var sc = fuzzy(q.replace(/ /g, ""), x.lt);
      if (x.lt.indexOf(q) >= 0) sc += 20 + (x.lt.indexOf(q) === 0 ? 10 : 0);
      if (sc < 0 && toks.every(function (t) { return x.lp.indexOf(t) >= 0; })) sc = 1;
      if (sc >= 0) res.push([sc - x.w * 2, x]);
    });
    res.sort(function (a, b) { return b[0] - a[0] || a[1].t.length - b[1].t.length; });
    return res.slice(0, 50).map(function (r) { return r[1]; });
  }
  var SHORTCUTS = [["Cmd-K, Ctrl-K, /", "jump to anything"], ["O", "outline drawer"], ["S", "show or hide the sheet"], ["L", "labels on all arrows"],
    ["A", "Lantern notes in the code: hover, all, off"], ["1, 2, 3", "pipeline, layers, folders (keeps the selection)"], ["F or Shift+1", "fit the view"],
    ["Shift+2", "fit the selection"], ["+ and -", "zoom (in the code: open or fold a step)"], ["0", "fit"], ["Space", "card for the focused block or arrow"],
    ["Esc", "close, then up one level"], ["?", "this help"]];
  function palOpen() {
    var p = $("palette");
    if (!p) return;
    p.hidden = false;
    var q = $("pal-q");
    q.value = "";
    palRender();
    if (q.focus) q.focus();
    logEv("palette", "open");
  }
  function palClose() { var p = $("palette"); if (p && !p.hidden) { p.hidden = true; return true; } return false; }
  var palLogT = null;
  function palRender() {
    var qv = $("pal-q").value, list = $("pal-list");
    palHits = palSearch(qv);
    palSel = 0;
    if (palLogT) clearTimeout(palLogT);
    if (qv.trim()) palLogT = later(function () { logEv("search", qv.trim(), { results: palHits.length }); }, 800);
    if (!qv.trim()) {
      list.innerHTML = '<div class="palhelp"><b>Type to jump</b> to a concept, layer, folder, file, function or equation label.<ul class="keys">' +
        SHORTCUTS.map(function (s) { return "<li><kbd>" + esc(s[0]) + "</kbd> " + esc(s[1]) + "</li>"; }).join("") + "</ul></div>";
      return;
    }
    list.innerHTML = palHits.length ? palHits.map(function (x, i) {
      return '<a href="' + esc(x.h) + '" role="option" data-pal="' + i + '" class="' + (i === 0 ? "sel" : "") + '"><span class="tag">' + esc(x.k) + "</span>" + esc(x.t) +
        '<span class="hp">' + esc(x.path || "") + (x.p ? " &middot; " + esc(firstLine(x.p, 120)) : "") + "</span></a>";
    }).join("") : '<div class="palhelp muted">Nothing found.</div>';
  }
  function palGo(i) {
    var x = palHits[i];
    if (!x) return;
    logEv("search-choice", x.h, { q: $("pal-q").value, rank: i, results: palHits.length });
    palClose();
    if (x.h.indexOf("#eq/") === 0) { openEquation(x.h.slice(4)); return; }
    go(x.h);
  }
  function openEquation(label) {
    var at = imIndex()[label];
    if (at && at.length && !SUBJ) SUBJ = "#f/" + at[0][0];
    if (!SUBJ) SUBJ = location.hash || "#";
    var x = $("sheet-math");
    if (x && x.removeAttribute) x.removeAttribute("data-for");
    SUBJ_EQ = label;
    sheetOpen("math");
  }

  // ------------------------------------------------------------------ the minimap
  // The level above, with your block marked; the visible part of this level is drawn inside it.
  var MM = { frame: null, hideT: null, parentHref: null, frameEl: null };
  function mmBuild(c) {
    var mm = $("minimap");
    if (!mm) return;
    MM.frame = null; MM.frameEl = null;
    if (!SET.minimap || CUR.kind !== "map") { mm.hidden = true; return; }
    var parent = c.length > 1 ? c[c.length - 2] : null;
    var pv = parent ? D.views[viewKeyOf(parent.href)] : null;
    var src = pv && pv.svg ? pv : CUR.view;
    MM.parentHref = pv && pv.svg ? parent.href : null;
    if (!src || !src.svg) { mm.hidden = true; return; }
    mm.hidden = false;
    mm.innerHTML = '<div class="mmhead">' + (MM.parentHref ? 'In <a href="' + esc(parent.href) + '">' + esc(clip(parent.label, 28)) + "</a>" : "This level") + '</div><div class="mmbody">' +
      src.svg.replace(/\sid="[^"]*"/g, "") + '<div class="mmvp"></div></div>';
    var body = qs(mm, ".mmbody");
    if (MM.parentHref) {
      var here = c[c.length - 1].href, hit = null;
      qsa(body, "a").forEach(function (a) {
        var h = a.getAttribute("xlink:href") || a.getAttribute("href");
        if (!hit && h === here) hit = a.closest ? a.closest("g.node") : null;
      });
      if (hit) { hit.classList.add("here"); MM.frameEl = hit; }
    } else MM.frameEl = qs(body, "svg");
    mmPlace();
    mmViewport();
  }
  function mmViewport() {
    var mm = $("minimap");
    if (!mm || mm.hidden || CUR.kind !== "map") return;
    var body = qs(mm, ".mmbody"), vp = qs(mm, ".mmvp");
    if (!body || !vp || !MM.frameEl || !MM.frameEl.getBoundingClientRect) return;
    var br = body.getBoundingClientRect(), fr = MM.frameEl.getBoundingClientRect();
    MM.frame = { x: fr.left - br.left, y: fr.top - br.top, w: fr.width || 1, h: fr.height || 1 };
    var F = freeRect();
    var x0 = (F.l - Z.x) / Z.s / CUR.W, y0 = (F.t - Z.y) / Z.s / CUR.H, x1 = (F.r - Z.x) / Z.s / CUR.W, y1 = (F.b - Z.y) / Z.s / CUR.H;
    x0 = Math.max(0, x0); y0 = Math.max(0, y0); x1 = Math.min(1, x1); y1 = Math.min(1, y1);
    var st = vp.style;
    st.left = (MM.frame.x + x0 * MM.frame.w).toFixed(1) + "px"; st.top = (MM.frame.y + y0 * MM.frame.h).toFixed(1) + "px";
    st.width = Math.max(3, (x1 - x0) * MM.frame.w).toFixed(1) + "px"; st.height = Math.max(3, (y1 - y0) * MM.frame.h).toFixed(1) + "px";
  }
  function mmShow() {
    var mm = $("minimap");
    if (!mm || mm.hidden) return;
    mm.classList.add("show");
    if (MM.hideT) clearTimeout(MM.hideT);
    MM.hideT = later(function () { if (!mm.matches || !mm.matches(":hover")) mm.classList.remove("show"); }, 1600);
  }
  function mmPlace() {
    var mm = $("minimap");
    if (!mm) return;
    var F = freeRect();
    mm.style.right = (vw() - F.r + 12) + "px";
    mm.style.bottom = (vh() - F.b + 12) + "px";
  }
  function mmPointer(e) {
    var mm = $("minimap");
    if (!MM.frame || !mm) return;
    var body = qs(mm, ".mmbody"), br = body.getBoundingClientRect();
    function to(ev) {
      var u = (ev.clientX - br.left - MM.frame.x) / MM.frame.w, v = (ev.clientY - br.top - MM.frame.y) / MM.frame.h;
      return { u: u, v: v, inside: u >= -0.05 && u <= 1.05 && v >= -0.05 && v <= 1.05 };
    }
    var p = to(e);
    if (!p.inside) return; // a click elsewhere on the map follows the link of that block
    e.preventDefault();
    logEv("minimap", "pan");
    function center(q) {
      var F = freeRect();
      Z.x = F.l + F.w / 2 - Math.max(0, Math.min(1, q.u)) * CUR.W * Z.s;
      Z.y = F.t + F.h / 2 - Math.max(0, Math.min(1, q.v)) * CUR.H * Z.s;
      applyZoom(false);
    }
    center(p);
    function mv(ev) { center(to(ev)); }
    function upf() { window.removeEventListener("pointermove", mv); window.removeEventListener("pointerup", upf); }
    window.addEventListener("pointermove", mv);
    window.addEventListener("pointerup", upf);
  }

  // ------------------------------------------------------------------ settings, help, legend
  function settingsHtml() {
    function sw(k, label, help) {
      return '<label class="sw-row"><input type="checkbox" data-set="' + k + '"' + (SET[k] ? " checked" : "") + "> <span><b>" + label + '</b><br><span class="small muted">' + help + "</span></span></label>";
    }
    var a = audit();
    return "<h3>Show</h3>" +
      sw("card", "Hover cards", "A small card after a short hover on a block, an arrow or a link. Focus and Space do the same.") +
      sw("detail", "Text inside the blocks", "Blocks show more of their explanation as you zoom in.") +
      sw("links", "Labels on all arrows (L)", "Short labels on the arrows, more as you zoom in.") +
      sw("drawer", "Outline drawer (O)", "The tree of all levels, from the left edge.") +
      sw("palette", "Jump palette (Cmd-K)", "Jump to anything by name. / still opens it.") +
      sw("minimap", "Minimap", "The level above in a corner while you zoom or pan.") +
      sw("glass", "Translucent panels", "Blur behind the strip, the sheet and the cards. Off: solid panels.") +
      sw("log", "Record an interaction log", "What you open, zoom, search and click, kept in this browser only (IndexedDB).") +
      '<p class="small"><button type="button" data-logexport="1">Export log</button> <button type="button" data-logclear="1">Reset log</button> <span class="muted" id="logcount"></span></p>' +
      '<h3>Folder colours</h3><label><input type="radio" name="tint" data-tint="stage"' + (SET.tint !== "layer" ? " checked" : "") + "> by stage</label> " +
      '<label><input type="radio" name="tint" data-tint="layer"' + (SET.tint === "layer" ? " checked" : "") + "> by layer</label>" +
      '<h3>Arrows</h3><p class="legend small"><span><i class="ln flow"></i>blue: a described flow, with what it carries</span><span><i class="ln code"></i>grey dashed: code links found by the indexer</span>' +
      '<span><i class="ln brk"></i>red: a layer break (an upward use)</span><span><i class="ln thick"></i>thicker: more calls and references</span></p>' +
      '<h3>Notes in the code</h3><p class="legend small"><span class="nsrc written">Lantern note</span> written for this project <span class="nsrc std">standard form</span> from the statement itself <span class="nsrc index">from the index</span> calls, equations, names</p>' +
      (a.length ? "<h3>Audit (" + a.length + ')</h3><ul class="plain small">' + a.slice(0, 12).map(function (x) { return '<li><a href="#s/' + x.s.id + '">' + esc(shortName(x.s.q)) + "</a> " + x.n + " lines" + (x.deep > 4 ? ", nested " + x.deep + " deep" : "") + "</li>"; }).join("") + (a.length > 12 ? '<li><a href="#L">all in How it is built</a></li>' : "") + "</ul>" : "") +
      '<p><button type="button" data-reset="1">Reset layout</button> <span class="small muted">sheet place and size, cards and settings</span></p>';
  }
  function helpHtml() {
    var w = D.warnings || [];
    return '<h2>How to read this page</h2><p>The page explains the code in levels, from the big picture down to single lines. The diagram fills the window; zoom into a block to go into it and out to go up. ' +
      "Blocks show more of their explanation as they grow. Arrows explain themselves when you point at them.</p>" +
      '<ul class="plain"><li><b>How it works</b>: what goes in, the stages, what comes out; each stage splits into smaller ideas, then files.</li>' +
      (HAS_LAYERS ? "<li><b>How it is built</b>: the same files as layers, from the programs you run down to the outside libraries. Red arrows go upward: layer breaks.</li>" : "") +
      (HAS_DIRS ? "<li><b>Where it lives</b>: the folders, each box sized by its lines of code and coloured by its stage or layer.</li>" : "") +
      "<li><b>File</b>: its functions and types and the calls between them.</li>" +
      "<li><b>Code</b>: the source exactly as indexed. Zoomed out, each function is one step; zooming into a step opens it into its parts, down to statements in a standard form and then the real lines. Everything Lantern adds has its own style and label.</li></ul>" +
      '<h3>Keys</h3><ul class="keys">' + SHORTCUTS.map(function (s) { return "<li><kbd>" + esc(s[0]) + "</kbd> " + esc(s[1]) + "</li>"; }).join("") + "</ul>" +
      "<h3>The sheet</h3><p>Opens when you reach a file or a function, or with More on a block. Drag its handle to the left, right or bottom edge to dock it, or drop it anywhere to float. " +
      "Tap the handle to cycle its size, double tap to hide; a quick flick snaps to the next size. Cmd-click (Ctrl-click) any link to open it in the sheet without leaving the canvas.</p>" +
      '<p>Explanations marked <span class="stale">may be out of date</span> were written for an older version of the code.</p>' +
      commitInfo() + (w.length ? "<h3>Build notes (" + w.length + ')</h3><ul class="plain warns">' + w.map(function (x) { return "<li>" + esc(x) + "</li>"; }).join("") + "</ul>" : "");
  }
  function toggleBox(id, html) {
    var el = $(id);
    if (!el) return false;
    var on = el.hidden;
    ["settings", "help"].forEach(function (k) { var x = $(k); if (x) x.hidden = true; });
    if (on) { el.innerHTML = html(); el.hidden = false; }
    logEv("panel", id, { open: on });
    return on;
  }
  function applyGlass() { if (document.body && document.body.classList) document.body.classList.toggle("solid", !SET.glass); }

  // ------------------------------------------------------------------ the strip and the caption
  var LADDER = {
    flow: ["Overview", "Stage", "Group", "File"],
    build: ["Layers", "Layer", "File"],
    dirs: ["Folders", "Folder", "File"]
  };
  function levelName(r) {
    if (r.t === "top") return "Overview";
    if (r.t === "layers") return "Layers";
    if (r.t === "layer") return "Layer";
    if (r.t === "dir") return r.d ? "Folder" : "Folders";
    if (r.t === "concept") return r.id === SINGLE_ROOT ? "Overview" : (D.concepts[r.id].children.length ? "Stage" : "Group");
    if (CUR.kind === "code" && CVC) return CODE_LADDER[CVC.depth()];
    return "File";
  }
  function ladderRefresh() {
    var r = parse(location.hash), here = levelName(r), lad = $("ladder");
    if (!lad) return;
    var names = LADDER[modeOf(r)].concat(CODE_LADDER);
    lad.innerHTML = names.map(function (n) {
      return '<span class="' + (n === here ? "on" : "") + (CODE_LADDER.indexOf(n) >= 0 ? " code" : "") + '">' + esc(n) + "</span>";
    }).join("<i>&rsaquo;</i>");
    lad.setAttribute("aria-label", "Level: " + here);
  }
  function renderCrumbs(c) {
    $("crumbs").innerHTML = c.map(function (x, i) {
      var last = i === c.length - 1;
      return last ? '<span class="cur" title="' + esc(x.level) + '">' + esc(x.label) + "</span>" : '<a href="' + esc(x.href) + '" title="' + esc(x.level) + '">' + esc(x.label) + "</a>";
    }).join('<span class="sep">&rsaquo;</span>');
  }
  function viewKeyOf(href) {
    var r = parse(href);
    if (r.t === "top") return "";
    if (r.t === "concept") return D.views["c/" + r.id] ? "c/" + r.id : null;
    if (r.t === "layers") return "L";
    if (r.t === "layer") return "l/" + r.id;
    if (r.t === "dir") return "d/" + dirView(r.d);
    if (r.t === "file") return D.views["f/" + r.path] ? "f/" + r.path : null;
    return null;
  }
  function renderCaption(r) {
    var cap = $("caption");
    if (!cap) return;
    var t = "", lede = "", lvl = levelName(r), extra = "";
    if (r.t === "top") { t = D.project.title; lede = firstLine(D.project.plain, 240); }
    else if (r.t === "concept") { var c = D.concepts[r.id]; t = c.title; lede = r.id === SINGLE_ROOT && D.project.plain ? firstLine(D.project.plain, 240) : firstLine(c.plain, 240); }
    else if (r.t === "layers") { t = "How it is built"; lede = D.layer_breaks.length ? plural(D.layer_breaks.length, "layer break") + " (red arrows): a lower layer using a higher one." : "No layer breaks."; }
    else if (r.t === "layer") { t = D.layers[r.id].title; lede = firstLine(D.layers[r.id].plain, 240); }
    else if (r.t === "dir") {
      t = (r.d || D.project.title) + "/"; lede = "Boxes sized by lines of code, coloured by " + (SET.tint === "layer" ? "layer" : "stage") + ".";
      var keys = SET.tint === "layer" ? D.layer_order : STAGES;
      extra = '<div class="tints">' + keys.map(function (k) {
        return '<span><i class="sw" style="background:' + tintOf(SET.tint === "layer" ? "layer" : "stage", k) + '"></i>' + esc(SET.tint === "layer" ? D.layers[k].title : D.concepts[k].title) + "</span>";
      }).join("") + ' <a href="#" data-tintswap="1">colour by ' + (SET.tint === "layer" ? "stage" : "layer") + "</a></div>";
    } else {
      var f = fileOf(r);
      t = r.t === "symbol" ? shortName(D.symbols[r.id].q) : base(f.path);
      lede = r.t === "symbol" ? firstLine(D.symbols[r.id].p, 200) : firstLine(f.plain, 200);
      extra = '<div class="cpath">' + pathCrumb(f.path, r.t === "symbol" ? D.symbols[r.id].l : 0, r.t === "symbol" ? D.symbols[r.id].e : 0) + "</div>";
    }
    var v = CUR.view;
    var btns = '<button type="button" data-more="' + esc(location.hash || "#") + '">More</button>';
    if (CUR.kind === "map" && v && v.codelinks) btns += '<button type="button" data-code="1" title="' + (v.codelabel ? "Links that skip a layer, and the links of tests and tools" : "Calls and references between parts that also have a described flow") + '">' +
      (showCode ? "Hide " : "Show ") + esc(v.codelabel || "code links") + " (" + v.codelinks + ")</button>";
    if (v && v.hidden && CUR.kind === "map") extra += '<div class="small muted">' + v.hidden + " symbols without links or notes are left out; the sheet lists them all.</div>";
    cap.innerHTML = '<span class="level">' + esc(lvl) + "</span> <b>" + esc(t) + "</b>" + (lede ? '<div class="lede">' + esc(lede) + "</div>" : "") + extra + '<div class="capbtns">' + btns + "</div>";
    cap.hidden = false;
  }

  // ------------------------------------------------------------------ interaction log
  // Semantic events (not raw mouse moves) kept in IndexedDB in this page, at most LOG_CAP, oldest
  // dropped. Sent nowhere unless window.LANTERN_LOG_ENDPOINT names a local helper. Format: README.
  var LOG_CAP = 50000;
  var LOG = { db: null, q: [], t: null, sid: (Date.now().toString(36) + Math.random().toString(36).slice(2, 8)), opening: false };
  function logDot() { var d = $("logdot"); if (d) d.hidden = !SET.log; }
  function logOpen(cb) {
    if (LOG.db) return cb(LOG.db);
    var idb = null;
    try { idb = window.indexedDB || null; } catch (e) { idb = null; }
    if (!idb || LOG.opening) return cb(null);
    LOG.opening = true;
    try {
      var rq = idb.open("lantern-log", 1);
      rq.onupgradeneeded = function () { rq.result.createObjectStore("events", { autoIncrement: true }); };
      rq.onsuccess = function () { LOG.db = rq.result; LOG.opening = false; cb(LOG.db); };
      rq.onerror = function () { LOG.opening = false; cb(null); };
    } catch (e) { LOG.opening = false; cb(null); }
  }
  function logEv(type, target, extra) {
    if (!SET.log) return;
    var ev = { time: new Date().toISOString(), session: LOG.sid, type: type, target: target == null ? "" : String(target), view: MODE, route: location.hash || "#" };
    if (extra) Object.keys(extra).forEach(function (k) { ev[k] = extra[k]; });
    ev.target = tid(ev.target);
    ev.route = tid(ev.route);
    LOG.q.push(ev);
    if (!LOG.t) LOG.t = later(logFlush, 1500);
  }
  function logFlush() {
    LOG.t = null;
    var batch = LOG.q.splice(0, LOG.q.length);
    if (!batch.length) return;
    if (window.LANTERN_LOG_ENDPOINT && typeof window.fetch === "function") {
      try { window.fetch(window.LANTERN_LOG_ENDPOINT, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(batch), keepalive: true }).catch(function () { /* the helper is not running */ }); } catch (e) { /* ignore */ }
    }
    logOpen(function (db) {
      if (!db) return;
      try {
        var tx = db.transaction("events", "readwrite"), st = tx.objectStore("events");
        batch.forEach(function (ev) { st.add(ev); });
        var cnt = st.count();
        cnt.onsuccess = function () {
          var extra = cnt.result - LOG_CAP;
          if (extra <= 0) return;
          var cur = st.openKeyCursor ? st.openKeyCursor() : st.openCursor();
          cur.onsuccess = function () { var c = cur.result; if (c && extra-- > 0) { st["delete"](c.primaryKey); c["continue"](); } };
        };
      } catch (e) { /* storage full or blocked */ }
    });
  }
  function logExport() {
    logFlush();
    logOpen(function (db) {
      if (!db) return;
      var rq = db.transaction("events").objectStore("events").getAll();
      rq.onsuccess = function () {
        var blob = new Blob([rq.result.map(function (x) { return JSON.stringify(x); }).join("\n") + "\n"], { type: "application/x-ndjson" });
        var a = document.createElement("a");
        a.href = URL.createObjectURL(blob);
        a.download = "lantern-log-" + (D.project.title || "page") + ".jsonl";
        document.body.appendChild(a); a.click(); document.body.removeChild(a);
      };
    });
  }
  function logClear() {
    if (typeof window.confirm === "function" && !window.confirm("Delete every event in the interaction log of this page?")) return;
    LOG.q = []; logOpen(function (db) { if (db) db.transaction("events", "readwrite").objectStore("events").clear(); logCount(); }); }
  function logCount() {
    logOpen(function (db) {
      var el = $("logcount");
      if (!db || !el) return;
      var rq = db.transaction("events").objectStore("events").count();
      rq.onsuccess = function () { el.textContent = rq.result + " events stored"; };
    });
  }
  var DWELL = { key: null, t0: 0 };
  function dwellStart(key) { DWELL.key = key; DWELL.t0 = Date.now(); }
  function dwellEnd(key) {
    if (DWELL.key && (!key || DWELL.key === key)) {
      var ms = Date.now() - DWELL.t0;
      if (ms > 600) logEv("focus_end", DWELL.key, { kind: "hover", ms: ms });
      DWELL.key = null;
    }
  }

  // ------------------------------------------------------------------ zoom and pan
  var ENTER_AREA = 0.42;
  function nodeAtPoint(cx, cy) {
    var u = (cx - Z.x) / Z.s, v = (cy - Z.y) / Z.s, best = null;
    CUR.nodes.forEach(function (n) {
      if (u >= n.x && u <= n.x + n.w && v >= n.y && v <= n.y + n.h && n.href && (!best || n.w * n.h < best.w * best.h)) best = n;
    });
    return best;
  }
  var lastStep = null;
  function zoomAt(cx, cy, f) {
    if (Z.busy) return;
    if (CUR.kind === "code") { codeZoom(f > 1 ? 1 : -1, cx, cy); return; }
    if (CUR.kind !== "map" || !zoomer()) { if (f < 1) leaveUp(); return; }
    var F = freeRect();
    if (cx == null) { cx = F.l + F.w / 2; cy = F.t + F.h / 2; }
    var ns = Math.max(CUR.fit * 0.4, Math.min(60, Z.s * f));
    Z.x = cx - (cx - Z.x) * ns / Z.s;
    Z.y = cy - (cy - Z.y) * ns / Z.s;
    Z.s = ns;
    applyZoom(false);
    var step = Math.round(Math.log(Z.s / CUR.fit) / Math.LN2 * 2);
    if (step !== lastStep) { lastStep = step; logEv("zoom", CUR.key, { step: step }); }
    if (f > 1) {
      var n = nodeAtPoint(cx, cy);
      if (n && n.href && n.href.charAt(0) === "#" && n.href !== location.hash) {
        var x0 = Math.max(F.l, Z.x + n.x * Z.s), x1 = Math.min(F.r, Z.x + (n.x + n.w) * Z.s);
        var y0 = Math.max(F.t, Z.y + n.y * Z.s), y1 = Math.min(F.b, Z.y + (n.y + n.h) * Z.s);
        if (Z.s >= CUR.fit * 1.6 && x1 > x0 && y1 > y0 && (x1 - x0) * (y1 - y0) >= ENTER_AREA * F.w * F.h) dive(n);
      }
    } else if (Z.s <= CUR.fit * 0.55) leaveUp();
  }
  function dive(n) {
    Z.busy = true;
    var F = freeRect();
    var k = Math.min(F.w / n.w, F.h / n.h) * 0.98;
    Z.s = k; Z.x = F.l + F.w / 2 - (n.x + n.w / 2) * k; Z.y = F.t + F.h / 2 - (n.y + n.h / 2) * k;
    if (n.g.classList) n.g.classList.add("diving");
    var d = qs($("view"), ".diagram");
    if (d) d.classList.add("diving");
    applyZoom(true);
    logEv("dive", n.href);
    later(function () { pendingEnter = "in"; go(n.href); }, 300);
  }
  function leaveUp() {
    var c = chain(parse(location.hash));
    if (c.length < 2) { Z.busy = false; fitView(true); return; }
    Z.busy = true;
    var z = zoomer();
    if (z && CUR.kind === "map") {
      var F = freeRect(), ns = CUR.fit * 0.3;
      var lx = (F.l + F.w / 2 - Z.x) / Z.s, ly = (F.t + F.h / 2 - Z.y) / Z.s;
      Z.s = ns; Z.x = F.l + F.w / 2 - lx * ns; Z.y = F.t + F.h / 2 - ly * ns;
      z.style.opacity = "0";
      applyZoom(true);
    } else if ($("view").classList) $("view").classList.add("leaving");
    logEv("leave", location.hash);
    later(function () { if ($("view").classList) $("view").classList.remove("leaving"); pendingEnter = "out"; go(c[c.length - 2].href); }, 260);
  }
  var codeZoomT = 0;
  function codeZoom(dir, x, y) {
    if (!CVC || Date.now() - codeZoomT < 320) return;
    codeZoomT = Date.now();
    var el = document.elementFromPoint && x != null ? document.elementFromPoint(x, y) : null;
    if (dir > 0) {
      var card = el && el.closest ? el.closest(".cv-card") : null;
      if (!card) {
        var best = null, bd = 1e9, cy = y == null ? vh() / 2 : y;
        qsa($("view"), ".cv-card").forEach(function (c) { var r = rectOf(c); var dd = Math.abs((r.top + r.bottom) / 2 - cy); if (r.bottom > 0 && r.top < vh() && dd < bd) { bd = dd; best = c; } });
        card = best;
      }
      if (card) { CVC.toggle(+card.getAttribute("data-b"), "open"); logEv("code-open", CVC.f.path + "#" + card.getAttribute("data-b")); }
    } else {
      var op = el && el.closest ? el.closest(".cv-open") : null;
      if (op) { CVC.toggle(+op.getAttribute("data-b"), "close"); logEv("code-fold", CVC.f.path + "#" + op.getAttribute("data-b")); }
      else leaveUp();
    }
  }

  // ------------------------------------------------------------------ routes to the canvas
  var PENDING_SEL = null;
  function canvasFor(r) {
    if (r.t === "top") return { kind: "map", key: "" };
    if (r.t === "concept") return { kind: "map", key: "c/" + r.id };
    if (r.t === "layers") return { kind: "map", key: "L" };
    if (r.t === "layer") return { kind: "map", key: "l/" + r.id };
    if (r.t === "dir") return { kind: "map", key: "d/" + dirView(r.d) };
    if (r.t === "file" && D.views["f/" + r.path]) return { kind: "map", key: "f/" + r.path };
    if (r.t === "file") return { kind: "code", f: FILES[r.path] };
    if (r.t === "code") return { kind: "code", f: FILES[r.path], line: r.line, all: true };
    return { kind: "code", f: D.files[D.symbols[r.id].f], sym: D.symbols[r.id] };
  }
  function commonPrefix(lists) {
    if (!lists.length) return [];
    var out = lists[0].slice();
    lists.forEach(function (l) { var i = 0; while (i < out.length && out[i] === l[i]) i++; out.length = i; });
    return out;
  }
  // the same selection in another view: the view that shows its blocks, with them highlighted
  function showIn(mode, href) {
    if (mode === "build" && !HAS_LAYERS) return;
    if (mode === "dirs" && !HAS_DIRS) return;
    var r = parse(location.hash), it = href ? itemOf(href) : null;
    logEv("switch-view", mode, { of: href || "" });
    if (!it && !SEL.files.length && fileOf(r)) { MODE = mode; render(); return; }
    if (!it) it = SEL.href ? itemOf(SEL.href) : itemOf(location.hash) || (r.t === "concept" ? { t: "concept", id: r.id } : r.t === "layer" ? { t: "layer", id: r.id } : r.t === "dir" ? { t: "dir", d: r.d } : null);
    var files = it ? itemFiles(it) : SEL.files, target = null;
    PENDING_SEL = { href: href || SEL.href, files: files, sym: it && it.t === "symbol" ? it.id : SEL.sym };
    if (!files.length) target = mode === "flow" ? "#" : mode === "build" ? "#L" : "#d/";
    else if (mode === "flow") {
      if (it && it.t === "concept") { var p = D.concepts[it.id].parent; target = p ? "#c/" + p : "#"; }
      else {
        var cp = commonPrefix(files.map(function (p2) { return conceptPath(FILES[p2].concept); }));
        if (files.length === 1) target = "#c/" + FILES[files[0]].concept;
        else target = cp.length ? (cp.length > 1 ? "#c/" + cp[cp.length - 2] : "#c/" + cp[0]) : "#";
      }
    } else if (mode === "build") {
      var ls = uniq(files.map(function (p2) { return FILES[p2].layer; }));
      target = ls.length === 1 && !(it && it.t === "layer") ? "#l/" + ls[0] : "#L";
    } else {
      var dp = commonPrefix(files.map(function (p2) { return dirName(p2).split("/"); })).join("/");
      target = files.length === 1 ? "#d/" + fileDirView(files[0]) : "#d/" + dirView(dirName(dp) === dp ? "" : dirName(dp));
      if (files.length > 1 && dp) target = "#d/" + dirView(dirName(dp));
    }
    MODE = mode;
    if (target === location.hash) render(); else go(target);
  }

  function render() {
    var r = parse(location.hash);
    var c = chain(r);
    if (r.t !== "file" && r.t !== "code" && r.t !== "symbol") MODE = modeOf(r);
    closeUnpinned();
    edgeHot(-1, false);
    var prev = lastHash;
    lastHash = location.hash || "#";
    var ck = canvasFor(r);
    var v = $("view");
    // the sheet opens by itself on a file or a function, before the canvas is fitted around it
    if ((r.t === "file" || r.t === "symbol") && SH.detent === "hidden" && !SH.userHid) { SH.detent = "peek"; shApply(true); }
    if (ck.kind === "map") {
      CVC = null;
      renderMap(ck.key);
      if (CUR.kind === "map") fitView(false);
    } else {
      CUR = { key: null, view: null, nodes: [], byId: {}, kind: "code", W: 1, H: 1, fit: 1 };
      v.innerHTML = "";
      CODE_WRAP = document.createElement("div");
      CODE_WRAP.className = "cvwrap";
      v.appendChild(CODE_WRAP);
      layoutCanvas();
      CVC = CodeView(CODE_WRAP, ck.f, { line: ck.line, sym: ck.sym, all: ck.all });
    }
    // what to highlight: a chosen selection, the block we came up from, or the place itself
    if (PENDING_SEL) { SEL = PENDING_SEL; PENDING_SEL = null; applySel(); }
    else if (pendingEnter === "out" && prev) { selectHref(prev); var cn = CUR.nodes.filter(function (n) { return n.href === prev; })[0]; if (cn && cn.g.classList) cn.g.classList.add("camefrom"); }
    else if (r.t === "symbol") select("#s/" + r.id, [D.files[D.symbols[r.id].f].path], r.id);
    else if (r.t === "file" || r.t === "code") select("#f/" + r.path, [r.path], null);
    else select(null, [], null);
    if (pendingEnter && v.classList) {
      var cls = "enter-" + pendingEnter;
      v.classList.add(cls);
      later(function () { v.classList.remove(cls); }, 450);
    }
    pendingEnter = null;
    Z.busy = false;
    renderCrumbs(c);
    ladderRefresh();
    qsa($("modes"), "a").forEach(function (a) { a.classList.toggle("on", a.getAttribute("data-mode") === MODE); });
    renderCaption(r);
    var d = $("drawer");
    if (d && d.classList.contains("open")) { if (outlineMode !== MODE) buildOutline(); markOutline(c, r); }
    mmBuild(c);
    // the sheet follows the place; it opens by itself on a file or a function
    SUBJ = null;
    if (r.t === "file" || r.t === "symbol") SH.tab = "exp";
    setSubject(location.hash || "#");
    if (CUR.kind === "map") later(keepSelVisible, 50);
    var last = c[c.length - 1];
    document.title = (last ? last.label + " | " : "") + D.project.title + " | Lantern";
    logEv("view", location.hash || "#", { kind: ck.kind, level: levelName(r) });
  }

  // stable ids for the log: the same ids the content and the index use, never DOM ids
  function tid(h) {
    h = String(h || "");
    if (h.charAt(0) !== "#") return h;
    if (h.indexOf("#eq/") === 0) return "eq:" + h.slice(4);
    var r = parse(h);
    if (r.t === "concept") return "concept:" + r.id;
    if (r.t === "layer") return "layer:" + r.id;
    if (r.t === "layers") return "layers";
    if (r.t === "dir") return "folder:" + r.d;
    if (r.t === "file") return "file:" + r.path;
    if (r.t === "code") return "file:" + r.path + (r.line ? ":" + r.line : "");
    if (r.t === "symbol") { var s = D.symbols[r.id]; return "symbol:" + s.q + "@" + D.files[s.f].path; }
    return "top";
  }
  function edgeTid(i) {
    var e = CUR.view && CUR.view.edges[i];
    if (!e) return "edge:?";
    var a = CUR.byId[e.from], b = CUR.byId[e.to];
    return "edge:" + (a && a.href ? tid(a.href) : e.from) + ">" + (b && b.href ? tid(b.href) : e.to);
  }
  function blockTid(cv, id) {
    var n = cv && cv.root ? findBlock(cv.root, id) : null;
    return n ? "region:" + cv.f.path + ":" + n.a + "-" + n.b : "region:?";
  }
  // what sits at the centre of the screen, and for how long
  var FOCUS = { id: null, t0: 0 };
  function focusOn(id) {
    if (id === FOCUS.id) return;
    if (FOCUS.id) logEv("focus_end", FOCUS.id, { kind: "centered", ms: Date.now() - FOCUS.t0 });
    FOCUS = { id: id, t0: Date.now() };
  }
  var vpT = null;
  function logViewport() {
    if (vpT) clearTimeout(vpT);
    vpT = later(function () {
      vpT = null;
      if (CUR.kind !== "map") return;
      var F = freeRect(), ids = [];
      CUR.nodes.forEach(function (n) {
        var sx = Z.x + n.x * Z.s, sy = Z.y + n.y * Z.s;
        if (n.href && sx + n.w * Z.s > F.l && sx < F.r && sy + n.h * Z.s > F.t && sy < F.b) ids.push(tid(n.href));
      });
      var cn = nodeAtPoint(F.l + F.w / 2, F.t + F.h / 2), centered = cn ? tid(cn.href) : tid(location.hash);
      logEv("viewport", location.hash || "#", { visible: ids.slice(0, 60), centered: centered, lod: Math.round(Math.log(Z.s / CUR.fit) / Math.LN2 * 2) });
      focusOn(centered);
    }, 300);
  }
  var cvT = null;
  function logCodeViewport(body) {
    if (cvT) clearTimeout(cvT);
    cvT = later(function () {
      cvT = null;
      var br = rectOf(body), first = null, lastN = null;
      qsa(body, ".r").forEach(function (r) {
        var rr = rectOf(r);
        if (rr.bottom > br.top && rr.top < br.bottom) { var n = +r.getAttribute("data-n"); if (first == null) first = n; lastN = n; }
      });
      var cv = $("sheet") && $("sheet").contains && $("sheet").contains(body) ? CVS : CVC;
      if (!cv || first == null) return;
      var mid = Math.round((first + lastN) / 2), inner = null;
      (function walk(n) { (n.ch || []).forEach(function (c) { if (c.a <= mid && c.b >= mid) { inner = c; if (cv.open[c.id]) walk(c); } }); })(cv.root);
      var centered = inner ? "region:" + cv.f.path + ":" + inner.a + "-" + inner.b : "file:" + cv.f.path;
      logEv("code-viewport", "file:" + cv.f.path, { lines: [first, lastN], where: cv === CVS ? "sheet" : "canvas", centered: centered, level: CODE_LADDER[cv.depth()] });
      if (cv === CVC) focusOn(centered);
    }, 300);
  }

  // ------------------------------------------------------------------ input
  function inField() { var a = document.activeElement; return !!a && /^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName || ""); }
  function initInput() {
    var v = $("view");
    v.addEventListener("wheel", function (e) {
      if (CUR.kind === "code") {
        if (e.ctrlKey) { e.preventDefault(); codeZoom(e.deltaY < 0 ? 1 : -1, e.clientX, e.clientY); }
        return;
      }
      if (CUR.kind !== "map") return;
      e.preventDefault();
      var dy = e.deltaMode === 1 ? e.deltaY * 16 : e.deltaY, dx = e.deltaMode === 1 ? e.deltaX * 16 : e.deltaX;
      if (!e.ctrlKey && (e.shiftKey || Math.abs(dx) > Math.abs(dy))) { Z.x -= e.shiftKey ? dy : dx; applyZoom(false); return; }
      zoomAt(e.clientX, e.clientY, Math.exp(-dy * (e.ctrlKey ? 0.01 : 0.002)));
    }, { passive: false });
    var g0 = 1;
    v.addEventListener("gesturestart", function (e) { e.preventDefault(); g0 = 1; });
    v.addEventListener("gesturechange", function (e) { e.preventDefault(); zoomAt(e.clientX, e.clientY, e.scale / g0); g0 = e.scale; });
    // drag to pan, two fingers to pinch
    var ptrs = {}, drag = null, moved = false, pinch = null;
    v.addEventListener("pointerdown", function (e) {
      if (CUR.kind !== "map" || e.button > 0) return;
      if (e.target.closest && e.target.closest("button, .pcrumb, input")) return;
      ptrs[e.pointerId] = { x: e.clientX, y: e.clientY };
      var ids = Object.keys(ptrs);
      if (ids.length === 2) {
        var a = ptrs[ids[0]], b = ptrs[ids[1]];
        pinch = { d: Math.hypot(a.x - b.x, a.y - b.y) || 1 };
        drag = null;
      } else { drag = { x: e.clientX, y: e.clientY, zx: Z.x, zy: Z.y }; moved = false; }
    });
    window.addEventListener("pointermove", function (e) {
      if (!ptrs[e.pointerId]) return;
      ptrs[e.pointerId] = { x: e.clientX, y: e.clientY };
      var ids = Object.keys(ptrs);
      if (pinch && ids.length === 2) {
        var a = ptrs[ids[0]], b = ptrs[ids[1]], d = Math.hypot(a.x - b.x, a.y - b.y) || 1;
        zoomAt((a.x + b.x) / 2, (a.y + b.y) / 2, d / pinch.d);
        pinch.d = d; moved = true;
        return;
      }
      if (!drag) return;
      var dx = e.clientX - drag.x, dy = e.clientY - drag.y;
      if (!moved && Math.abs(dx) + Math.abs(dy) < 5) return;
      moved = true;
      Z.x = drag.zx + dx; Z.y = drag.zy + dy;
      applyZoom(false);
    });
    function release(e) { delete ptrs[e.pointerId]; if (Object.keys(ptrs).length < 2) pinch = null; if (!Object.keys(ptrs).length) { if (drag && moved) logEv("pan", location.hash); drag = null; } }
    window.addEventListener("pointerup", release);
    window.addEventListener("pointercancel", release);
    v.addEventListener("click", function (e) { if (moved) { e.preventDefault(); e.stopPropagation(); moved = false; } }, true);
    window.addEventListener("resize", function () { shApply(true); if (CUR.kind === "map") fitView(false); layoutCanvas(); });
    document.addEventListener("scroll", function (e) { var t = e.target; if (t && t.classList && t.classList.contains("cvbody")) logCodeViewport(t); }, true);

    // hover: blocks, arrows and links get a card after a short dwell
    document.addEventListener("pointerover", function (e) {
      var t = e.target;
      if (!t.closest) return;
      if (t.closest(".hcard")) { if (HC.hide) { clearTimeout(HC.hide); HC.hide = null; } return; }
      var eg = CUR.kind === "map" ? t.closest("#view [data-e]") : null;
      if (eg) {
        var i = +eg.getAttribute("data-e");
        edgeHot(i, true);
        dwellStart(edgeTid(i));
        scheduleCard("e" + i, function () { return edgeCard(i); }, function () { return rectOf(eg); });
        return;
      }
      var gn = CUR.kind === "map" ? t.closest("#view g.node") : null;
      if (gn) {
        var n = CUR.byId[gn.getAttribute("id")];
        if (n && n.href && !n.stub) {
          dwellStart(tid(n.href));
          scheduleCard("n" + n.id, function () { return blockCard(n.href, n); }, function () { return rectOf(n.g); });
        }
        return;
      }
      var a = t.closest("a.xr, a.ref, .cpath a, .pcrumb a, #panel a[href^='#s/'], #panel a[href^='#f/'], #panel a[href^='#c/'], #panel a[href^='#l/']");
      if (a) {
        var h = a.getAttribute("href");
        if (h && itemOf(h)) { dwellStart(tid(h)); scheduleCard("h" + h, function () { return blockCard(h, null); }, function () { return rectOf(a); }, 300); }
        return;
      }
      var cvc = t.closest(".cv-card");
      if (cvc) { var cvh = cvc.closest(".cvwrap") ? CVC : CVS; dwellStart(blockTid(cvh, +cvc.getAttribute("data-b"))); }
      var im = t.closest("a.im, .chip[data-eq]");
      if (im) { var lab = im.getAttribute("data-eq"); qsa(document, '.eq[data-eq="' + cssq(lab) + '"]').forEach(function (x) { x.classList.add("hot"); }); }
      var ir = t.closest("a.implref");
      if (ir) {
        var n2 = ir.getAttribute("data-line"), p2 = ir.getAttribute("data-path");
        [CVC, CVS].forEach(function (cv) { if (cv && cv.f.path === p2 && cv.rows && cv.rows[n2]) cv.rows[n2].classList.add("hot"); });
      }
    });
    document.addEventListener("pointerout", function (e) {
      var t = e.target, to = e.relatedTarget;
      if (!t.closest) return;
      var same = function (sel) { var x = t.closest(sel); return x && to && to.closest && to.closest(sel) === x; };
      if (t.closest(".hcard")) { if (!(to && to.closest && to.closest(".hcard"))) { if (HC.cur) cancelCard(); } return; }
      if (t.closest("#view [data-e]") && !same("[data-e]")) { edgeHot(-1, false); dwellEnd(); cancelCard(); return; }
      if (t.closest("#view g.node") && !same("g.node")) { dwellEnd(); cancelCard(); return; }
      if (t.closest(".cv-card") && !same(".cv-card")) dwellEnd();
      if (t.closest("a") && !same("a")) { dwellEnd(); cancelCard(); }
      if (t.closest("a.im, .chip[data-eq]")) qsa(document, ".eq.hot").forEach(function (x) { x.classList.remove("hot"); });
      if (t.closest("a.implref")) qsa(document, ".r.hot").forEach(function (x) { x.classList.remove("hot"); });
    });
    // the code: the note of the line under the pointer
    var lastRow = null;
    document.addEventListener("pointermove", function (e) {
      var t = e.target;
      if (!t.closest || SET.notes === "off") return;
      var row = t.closest(".cvlist .r");
      if (row === lastRow) return;
      lastRow = row;
      if (!row) return;
      var host = row.closest(".cvwrap, .cvhost");
      var cv = host ? (host.classList.contains("cvwrap") ? CVC : CVS) : null;
      if (cv) cv.showNote(cv.noteAt(+row.getAttribute("data-n")));
    });
    document.addEventListener("focusin", function (e) {
      var t = e.target;
      if (!t.closest) return;
      var a = t.closest("#view a[data-node]");
      if (a) { var n = CUR.byId[a.getAttribute("data-node")]; if (n && n.href) selectHref(n.href); }
      var eg = t.closest("#view g.edge[data-e]");
      if (eg) edgeHot(+eg.getAttribute("data-e"), true);
    });
    document.addEventListener("pointerdown", cardDrag);
    document.addEventListener("click", onClick);
    document.addEventListener("change", onChange);
    document.addEventListener("keydown", onKey);
    var grip = $("sheet-grip"), edge = $("sheet-edge");
    if (grip) {
      grip.addEventListener("pointerdown", function (e) { sheetPointer(e, false); });
      grip.addEventListener("keydown", function (e) { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); cycleDetent(); } });
    }
    if (edge) edge.addEventListener("pointerdown", function (e) { sheetPointer(e, true); });
    var mm = $("minimap");
    if (mm) mm.addEventListener("pointerdown", mmPointer);
    var pq = $("pal-q");
    if (pq) {
      pq.addEventListener("input", palRender);
      pq.addEventListener("keydown", function (e) {
        var links = qsa($("pal-list"), "a");
        if (e.key === "ArrowDown" || e.key === "ArrowUp") {
          if (!links.length) return;
          e.preventDefault();
          links[palSel].classList.remove("sel");
          palSel = (palSel + (e.key === "ArrowDown" ? 1 : links.length - 1)) % links.length;
          links[palSel].classList.add("sel");
          if (links[palSel].scrollIntoView) links[palSel].scrollIntoView({ block: "nearest" });
        } else if (e.key === "Enter") { e.preventDefault(); if (palHits.length) palGo(palSel); else logEv("search-none", pq.value); }
        else if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); palClose(); logEv("palette", "close"); }
      });
    }
  }
  function cardFor(el) {
    if (!el) return;
    var eg = el.closest && el.closest("[data-e]");
    if (eg && CUR.kind === "map") { var i = +eg.getAttribute("data-e"); showCard("e" + i, edgeCard(i), rectOf(eg), false); return; }
    var a = el.closest && el.closest("a[data-node]");
    if (a) { var n = CUR.byId[a.getAttribute("data-node")]; if (n) showCard("n" + n.id, blockCard(n.href, n), rectOf(n.g), false); }
  }
  function onClick(e) {
    var t = e.target;
    if (!t.closest) return;
    ["settings", "help"].forEach(function (id) { var x = $(id); if (x && !x.hidden && !x.contains(t) && !t.closest("#set-btn, #help-btn")) x.hidden = true; });
    var link = t.closest("a[href^='#']");
    if (link && (e.metaKey || e.ctrlKey)) {
      e.preventDefault();
      var hh = link.getAttribute("href");
      setSubject(hh, "exp"); SH.userHid = false; sheetOpen("exp");
      logEv("open-in-sheet", hh);
      return;
    }
    if (link && /^#eq\//.test(link.getAttribute("href"))) { e.preventDefault(); openEquation(link.getAttribute("href").slice(4)); logEv("equation", link.getAttribute("href")); return; }
    if (t.closest("#outline a")) { logEv("drawer", "choose", { to: tid(t.closest("a").getAttribute("href")) }); drawerOpen(false); }
    var pl = t.closest("[data-pal]");
    if (pl) { e.preventDefault(); palGo(+pl.getAttribute("data-pal")); return; }
    var x = t.closest("[data-more],[data-stretch],[data-showin],[data-sel],[data-selc],[data-pin],[data-cclose],[data-tab],[data-b],[data-close],[data-show],[data-cvl],[data-notes],[data-raw],[data-eq],[data-code],[data-mode],[data-tintswap],[data-reset],[data-logexport],[data-logclear],[data-e],#links-btn,#pal-btn,#help-btn,#set-btn,#drawer-tab,#sheet-close");
    if (!x) {
      if (link) logEv("click", link.getAttribute("href"));
      return;
    }
    var id = x.id;
    if (id === "links-btn") { e.preventDefault(); toggleLinks(); return; }
    if (id === "pal-btn") { e.preventDefault(); palOpen(); return; }
    if (id === "help-btn") { e.preventDefault(); toggleBox("help", helpHtml); return; }
    if (id === "set-btn") { e.preventDefault(); if (toggleBox("settings", settingsHtml)) logCount(); return; }
    if (id === "drawer-tab") { e.preventDefault(); drawerOpen(); return; }
    if (id === "sheet-close") { e.preventDefault(); SH.userHid = true; sheetHide(); logEv("sheet", "hide"); return; }
    if (x.hasAttribute("data-more")) {
      e.preventDefault();
      var h = x.getAttribute("data-more");
      if (itemOf(h) && CUR.kind === "map") selectHref(h);
      setSubject(h, "exp"); SH.userHid = false; sheetOpen("exp");
      logEv("more", h);
      later(keepSelVisible, 80);
      return;
    }
    if (x.hasAttribute("data-stretch")) { e.preventDefault(); var sh = x.getAttribute("data-stretch"); EXPANDED[sh] = !EXPANDED[sh]; settle(); logEv("stretch", sh, { open: !!EXPANDED[sh] }); return; }
    if (x.hasAttribute("data-showin")) { e.preventDefault(); showIn(x.getAttribute("data-showin"), x.getAttribute("data-of")); return; }
    if (x.hasAttribute("data-sel")) { var sp = x.getAttribute("data-sel"); PENDING_SEL = { href: "#f/" + sp, files: [sp], sym: null }; logEv("click", x.getAttribute("href")); return; }
    if (x.hasAttribute("data-selc")) { var sc = x.getAttribute("data-selc"); PENDING_SEL = { href: "#c/" + sc, files: under(sc), sym: null }; return; }
    if (x.hasAttribute("data-pin")) {
      e.preventDefault();
      var card = x.closest(".hcard");
      if (card) { card.classList.add("pinned"); x.setAttribute("aria-pressed", "true"); if (HC.cur === card) { HC.cur = null; HC.key = null; } logEv("pin", "card"); }
      return;
    }
    if (x.hasAttribute("data-cclose")) { e.preventDefault(); var c2 = x.closest(".hcard"); if (c2 && c2.parentNode) c2.parentNode.removeChild(c2); if (HC.cur === c2) { HC.cur = null; HC.key = null; } return; }
    if (x.hasAttribute("data-tab")) { e.preventDefault(); SH.tab = x.getAttribute("data-tab"); shApply(true); sheetRender(); logEv("sheet-tab", SH.tab); return; }
    var cvx = x.closest(".cvwrap") ? CVC : x.closest(".cvhost") ? CVS : null;
    if (cvx && x.hasAttribute("data-b") && x.classList.contains("cv-card") && !t.closest("a, .chip")) { cvx.toggle(+x.getAttribute("data-b"), "open"); logEv("code-open", blockTid(cvx, +x.getAttribute("data-b"))); return; }
    if (cvx && x.hasAttribute("data-close")) { cvx.toggle(+x.getAttribute("data-close"), "close"); logEv("code-fold", blockTid(cvx, +x.getAttribute("data-close"))); return; }
    if (cvx && x.hasAttribute("data-show")) { e.preventDefault(); cvx.toggle(+x.getAttribute("data-show"), "code"); logEv("code-lines", blockTid(cvx, +x.getAttribute("data-show"))); return; }
    if (cvx && x.hasAttribute("data-cvl")) { cvx.level(+x.getAttribute("data-cvl")); logEv("code-level", "file:" + cvx.f.path, { level: CODE_LADDER[+x.getAttribute("data-cvl")] }); return; }
    if (x.hasAttribute("data-notes")) { cycleNotes(); return; }
    if (x.hasAttribute("data-raw")) { e.preventDefault(); rawMode = !rawMode; if (CVC) CVC.render(true); var pc = $("sheet-code"); if (pc) pc.removeAttribute("data-for"); sheetRender(); return; }
    if (x.hasAttribute("data-eq") && !x.classList.contains("eq")) { e.preventDefault(); openEquation(x.getAttribute("data-eq")); logEv("equation", "eq:" + x.getAttribute("data-eq")); return; }
    if (x.hasAttribute("data-code")) {
      e.preventDefault(); showCode = !showCode;
      var dg = qs($("view"), ".diagram");
      if (dg) dg.classList.toggle("hidecode", !showCode);
      renderCaption(parse(location.hash)); settle(); logEv("toggle", "code-links", { on: showCode });
      return;
    }
    if (x.hasAttribute("data-mode")) { e.preventDefault(); showIn(x.getAttribute("data-mode"), null); return; }
    if (x.hasAttribute("data-tintswap")) { e.preventDefault(); SET.tint = SET.tint === "layer" ? "stage" : "layer"; saveSettings(); render(); return; }
    if (x.hasAttribute("data-reset")) {
      e.preventDefault();
      SH = JSON.parse(JSON.stringify(SH_DEFAULT)); saveSheet();
      SET = JSON.parse(JSON.stringify(SET_DEFAULT)); saveSettings();
      var box = cardsBox(); if (box) box.innerHTML = "";
      HC.cur = null; HC.key = null;
      applyGlass(); logDot(); linksBtn(); shApply(true);
      var st = $("settings"); if (st) st.innerHTML = settingsHtml();
      logEv("reset", "layout");
      render();
      return;
    }
    if (x.hasAttribute("data-logexport")) { e.preventDefault(); logExport(); return; }
    if (x.hasAttribute("data-logclear")) { e.preventDefault(); logClear(); return; }
    if (x.hasAttribute("data-e")) {
      // a click on an arrow pins its card
      e.preventDefault();
      var ei = +x.getAttribute("data-e");
      closeUnpinned();
      var pc2 = showCard("pe" + ei + "_" + Date.now(), edgeCard(ei), rectOf(x), true);
      if (pc2) { var pb = qs(pc2, "[data-pin]"); if (pb) pb.setAttribute("aria-pressed", "true"); }
      logEv("click", edgeTid(ei));
    }
  }
  function onChange(e) {
    var t = e.target;
    if (!t.getAttribute) return;
    var k = t.getAttribute("data-set");
    if (k) {
      SET[k] = !!t.checked; saveSettings();
      logEv("toggle", k, { on: SET[k] });
      if (k === "glass") applyGlass();
      if (k === "log") logDot();
      if (k === "drawer") { var d = $("drawer"); if (d && !SET.drawer) d.classList.remove("open"); var dt = $("drawer-tab"); if (dt) dt.hidden = !SET.drawer; }
      if (k === "palette") { var pb = $("pal-btn"); if (pb) pb.hidden = !SET.palette; }
      if (k === "minimap") mmBuild(chain(parse(location.hash)));
      if (k === "links") linksBtn();
      if (k === "detail" || k === "links") { CUR.nodes.forEach(function (n) { n.key = null; }); settle(); }
      return;
    }
    var tn = t.getAttribute("data-tint");
    if (tn) { SET.tint = tn; saveSettings(); render(); return; }
    if (t.hasAttribute("data-alllines")) {
      allLines = !!t.checked;
      var cv = t.closest(".cvwrap") ? CVC : CVS;
      if (cv) { cv.all = allLines; cv.render(true); ladderRefresh(); }
      logEv("toggle", "all-lines", { on: allLines });
    }
  }
  function linksBtn() { var b = $("links-btn"); if (b) { b.setAttribute("aria-pressed", SET.links ? "true" : "false"); b.classList.toggle("on", !!SET.links); } }
  function toggleLinks() {
    SET.links = !SET.links; saveSettings(); linksBtn();
    CUR.nodes.forEach(function (n) { n.key = null; });
    settle();
    logEv("toggle", "link-details", { on: SET.links });
  }
  function cycleNotes() {
    SET.notes = NOTE_MODES[(NOTE_MODES.indexOf(SET.notes) + 1) % NOTE_MODES.length];
    saveSettings();
    [CVC, CVS].forEach(function (cv) { if (cv && cv.render) cv.render(true); });
    logEv("toggle", "notes", { mode: SET.notes });
  }
  function onKey(e) {
    var k = e.key;
    if ((e.metaKey || e.ctrlKey) && (k === "k" || k === "K")) { e.preventDefault(); if (SET.palette) palOpen(); return; }
    if (inField()) return;
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    var act = document.activeElement;
    if (k === "Escape") {
      e.preventDefault();
      logEv("escape", location.hash);
      if (palClose()) return;
      var closed = false;
      ["settings", "help"].forEach(function (id) { var x = $(id); if (x && !x.hidden) { x.hidden = true; closed = true; } });
      if (closed) return;
      if (HC.cur) { closeUnpinned(); return; }
      var d = $("drawer");
      if (d && d.classList.contains("open")) { drawerOpen(false); return; }
      up();
      return;
    }
    if (k === " " && act && act.closest && act.closest("#view a[data-node], #view g.edge[data-e]")) { e.preventDefault(); cardFor(act); return; }
    if (k === "/") { e.preventDefault(); palOpen(); return; }
    if (k === "?") { e.preventDefault(); toggleBox("help", helpHtml); return; }
    if (k === "o" || k === "O") { e.preventDefault(); drawerOpen(); return; }
    if (k === "s" || k === "S") { e.preventDefault(); SH.userHid = SH.detent !== "hidden"; sheetToggle(); logEv("sheet", SH.detent === "hidden" ? "hide" : "show"); return; }
    if (k === "l" || k === "L") { e.preventDefault(); toggleLinks(); return; }
    if (k === "a" || k === "A") { e.preventDefault(); cycleNotes(); return; }
    if ((e.code === "Digit1" && e.shiftKey) || k === "!" || k === "f" || k === "F") { e.preventDefault(); fitView(true); logEv("fit", "view"); return; }
    if ((e.code === "Digit2" && e.shiftKey) || k === "@") { e.preventDefault(); fitSelection(); logEv("fit", "selection"); return; }
    if (k === "1") { e.preventDefault(); showIn("flow", SEL.href); return; }
    if (k === "2") { e.preventDefault(); showIn("build", SEL.href); return; }
    if (k === "3") { e.preventDefault(); showIn("dirs", SEL.href); return; }
    if (k === "+" || k === "=") { e.preventDefault(); zoomAt(null, null, 1.3); return; }
    if (k === "-" || k === "_") { e.preventDefault(); zoomAt(null, null, 1 / 1.3); return; }
    if (k === "0") { e.preventDefault(); fitView(true); return; }
  }

  function init() {
    $("ptitle").textContent = D.project.title;
    qsa($("modes"), "a").forEach(function (a) {
      var m = a.getAttribute("data-mode");
      if ((m === "build" && !HAS_LAYERS) || (m === "dirs" && !HAS_DIRS)) a.hidden = true;
    });
    var dt = $("drawer-tab"); if (dt) dt.hidden = !SET.drawer;
    var pb = $("pal-btn"); if (pb) pb.hidden = !SET.palette;
    applyGlass();
    linksBtn();
    logDot();
    initInput();
    window.addEventListener("hashchange", render);
    window.addEventListener("pagehide", function () { focusOn(null); logFlush(); });
    shApply(true);
    render();
    logEv("session", D.project.title, { commit: (D.project.commit || "").slice(0, 12) });
  }
  init();
})();
