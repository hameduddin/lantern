/* Lantern viewer. Everything it shows is in the JSON block above it; it never touches the network.
   Three panes: the outline of every level on the left (it can be hidden), the current level in the
   middle, its explanation on the right. Levels: overview > concepts (any depth) > a group of files >
   the code of one file. The URL hash holds the place, so Back and Forward work; Escape goes up. */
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
  var HAS_LAYERS = D.layer_order.length > 0 && !!D.views.L;
  // which of the two views a file, code or symbol page belongs to: "flow" (How it works, the
  // concepts and flows) or "build" (How it is built, the layers); set by the last concept or layer page
  var MODE = "flow";
  var outlineMode = null;
  var lastHash = null;
  var rawMode = false;
  var showCode = false;

  // preferences, kept in this browser
  var STORE = null;
  try { STORE = window.localStorage || null; } catch (e) { STORE = null; }
  function load(k, dflt) {
    try { var v = STORE && STORE.getItem("lantern." + k); return v ? JSON.parse(v) : dflt; } catch (e) { return dflt; }
  }
  function save(k, v) { try { if (STORE) STORE.setItem("lantern." + k, JSON.stringify(v)); } catch (e) { /* private mode */ } }
  var SET = load("prefs", {});
  [["notes", true], ["outline", true], ["log", true]].forEach(function (x) { if (typeof SET[x[0]] !== "boolean") SET[x[0]] = x[1]; });
  function savePrefs() { save("prefs", SET); }

  function $(id) { return document.getElementById(id); }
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
    n = n || 1000;
    return s.length > n ? s.slice(0, n - 3) + "..." : s;
  }
  function staleTag(x) {
    return x && x.stale ? ' <span class="stale" title="The code changed after this explanation was written">may be out of date</span>' : "";
  }
  function shortName(q) { var p = String(q).split("::"); return p[p.length - 1]; }
  function plural(n, w) { return n + " " + w + (n === 1 ? "" : "s"); }
  var raf = typeof window.requestAnimationFrame === "function" ? function (f) { return window.requestAnimationFrame(f); } : function (f) { return setTimeout(f, 16); };

  // ------------------------------------------------------------------ cross references
  // content text may mark references as [[name]] and quote names in backticks; the build resolves
  // them into D.xref
  var XREF = D.xref || {};
  function xlink(name, label, code) {
    var h = XREF[name];
    var inner = code ? "<code>" + esc(label) + "</code>" : esc(label);
    if (!h) return inner;
    return '<a class="xr" href="' + esc(h) + '" title="' + esc(name) + '">' + inner + "</a>";
  }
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
  function flat(t) { return String(t || "").replace(/\[\[([^\]]+)\]\]/g, function (m, x) { return x.split("|").pop(); }).replace(/`/g, ""); }
  function firstLine(t, n) { return firstSentence(flat(t), n); }

  // ------------------------------------------------------------------ places
  function conceptPath(id) {
    var out = [];
    while (id != null && D.concepts[id]) { out.unshift(id); id = D.concepts[id].parent; }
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
    if ((m = /^f\/(.+)$/.exec(h)) && FILES[m[1]]) return { t: "file", path: m[1] };
    if ((m = /^code\/(.+?)(?::(\d+))?$/.exec(h)) && FILES[m[1]]) return { t: "code", path: m[1], line: +(m[2] || 0) };
    if ((m = /^s\/(\d+)$/.exec(h)) && D.symbols[m[1]]) return { t: "symbol", id: m[1] };
    return SINGLE_ROOT ? { t: "concept", id: SINGLE_ROOT } : { t: "top" };
  }
  function modeOf(r) {
    if (r.t === "layers" || r.t === "layer") return "build";
    if (r.t === "top" || r.t === "concept") return "flow";
    return HAS_LAYERS ? MODE : "flow";
  }
  // the chain of places from the top down to r: [{label, href, level}]
  function chain(r) {
    var out = [];
    var cid = null, file = null, sym = null;
    if (r.t === "concept") cid = r.id;
    if (r.t === "file" || r.t === "code") { file = FILES[r.path]; cid = file.concept; }
    if (r.t === "symbol") { sym = D.symbols[r.id]; file = D.files[sym.f]; cid = file.concept; }
    if (modeOf(r) === "build") {
      out.push({ label: "How it is built", href: "#L", level: "layers" });
      var lid = r.t === "layer" ? r.id : (file ? file.layer : null);
      if (lid && D.layers[lid]) out.push({ label: D.layers[lid].title, href: "#l/" + lid, level: "layer", lid: lid });
    } else {
      if (!SINGLE_ROOT) out.push({ label: D.project.title, href: "#", level: "overview" });
      conceptPath(cid).forEach(function (c, i) {
        out.push({ label: D.concepts[c].title, href: "#c/" + c, level: i === 0 && SINGLE_ROOT ? "overview" : "concept", id: c });
      });
    }
    if (file) out.push({ label: base(file.path), href: "#f/" + file.path, level: "file", path: file.path });
    if (sym) out.push({ label: shortName(sym.q), href: "#s/" + sym.id, level: "function", sym: sym.id });
    return out;
  }
  function go(h) { if (location.hash !== h) location.hash = h; else render(); }
  function up() {
    var c = chain(parse(location.hash));
    if (c.length > 1) go(c[c.length - 2].href);
  }

  // ------------------------------------------------------------------ frame
  // the navigation guide: the outline switch, the breadcrumb, the ladder of levels with the current
  // one marked, and a small map of the level above with the current block highlighted
  var LADDER = {
    flow: ["Overview", "Stage", "Group", "File", "Function"],
    build: ["Layers", "Layer", "File", "Function"]
  };
  function levelName(r) {
    if (r.t === "top") return "Overview";
    if (r.t === "layers") return "Layers";
    if (r.t === "layer") return "Layer";
    if (r.t === "concept") return r.id === SINGLE_ROOT ? "Overview" : (D.concepts[r.id].children.length ? "Stage" : "Group");
    if (r.t === "symbol") return "Function";
    return "File";
  }
  function viewKey(href) {
    var r = parse(href);
    if (r.t === "top") return "";
    if (r.t === "concept") return D.views["c/" + r.id] ? "c/" + r.id : null;
    if (r.t === "layers") return "L";
    if (r.t === "layer") return "l/" + r.id;
    return null;
  }
  var OUTLINE_ICON = '<svg width="16" height="16" viewBox="0 0 16 16" aria-hidden="true"><rect x="1.5" y="2.5" width="13" height="11" rx="1.5" fill="none" stroke="currentColor"/><line x1="6" y1="3" x2="6" y2="13" stroke="currentColor"/></svg>';
  function renderCrumbs(c, r) {
    var html = '<button type="button" id="outline-btn" data-outline="1" aria-controls="outline" aria-pressed="' + (SET.outline ? "true" : "false") +
      '" title="' + (SET.outline ? "Hide" : "Show") + ' the outline (O)">' + OUTLINE_ICON + "<span>Outline</span></button>";
    html += '<div class="path">' + c.map(function (x, i) {
      var last = i === c.length - 1;
      return '<span class="lvl">' + esc(x.level) + "</span>" +
        (last ? '<span class="cur">' + esc(x.label) + "</span>" : '<a href="' + esc(x.href) + '">' + esc(x.label) + "</a>");
    }).join('<span class="sep">&rsaquo;</span>');
    html += c.length > 1 ? '<span class="up"><kbd>Esc</kbd> or <a href="' + esc(c[c.length - 2].href) + '">up one level</a></span>' : "";
    html += "</div>";
    var here = levelName(r);
    html += '<div class="ladder" title="The levels of this view; the current one is marked">' + LADDER[modeOf(r)].map(function (n) {
      return '<span class="' + (n === here ? "on" : "") + '">' + esc(n) + "</span>";
    }).join("<i>&rsaquo;</i>") + "</div>";
    var parent = c.length > 1 ? c[c.length - 2] : null;
    var pv = parent ? D.views[viewKey(parent.href)] : null;
    if (pv && pv.svg) {
      html += '<a class="minimap" href="' + esc(parent.href) + '" title="The level above: ' + esc(parent.label) +
        '. Your place is highlighted. Click to go there.">' + pv.svg.replace(/\sid="[^"]*"/g, "") + "</a>";
    } else {
      html += '<span class="minimap empty" title="No level above">top level</span>';
    }
    $("crumbs").innerHTML = html;
    var mm = $("crumbs").querySelector(".minimap");
    if (mm && parent) markNode(mm, c[c.length - 1].href, "here");
  }
  // add a class to the diagram box whose link is href (inside root)
  function markNode(root, href, cls) {
    var found = null;
    Array.prototype.forEach.call(root.querySelectorAll("a"), function (a) {
      var h = a.getAttribute("xlink:href") || a.getAttribute("href");
      if (h === href && !found) {
        var g = a.closest ? a.closest("g.node") : null;
        if (g) { g.classList.add(cls); found = g; }
      }
    });
    return found;
  }
  function applyOutline() {
    if (document.body && document.body.classList) document.body.classList.toggle("no-outline", !SET.outline);
    var o = $("outline");
    if (o && o.setAttribute) o.setAttribute("aria-hidden", SET.outline ? "false" : "true");
    var b = $("outline-btn");
    if (b && b.setAttribute) {
      b.setAttribute("aria-pressed", SET.outline ? "true" : "false");
      b.setAttribute("title", (SET.outline ? "Hide" : "Show") + " the outline (O)");
    }
  }
  function toggleOutline() {
    SET.outline = !SET.outline;
    savePrefs();
    applyOutline();
    logEv("toggle", "outline", { on: SET.outline });
    // the middle pane changed width: fit the diagram again
    if (DG) setupDiagram(DG.view);
  }

  function buildOutline() {
    function fileLi(p) {
      var f = FILES[p];
      return '<li class="file"><a href="#f/' + esc(p) + '" data-o="f:' + esc(p) + '" title="' +
        esc(p + (f && f.plain ? ": " + firstLine(f.plain) : "")) + '">' + esc(base(p)) + "</a></li>";
    }
    function conceptLi(id) {
      var c = D.concepts[id];
      var inner = c.children.map(conceptLi).join("") + c.members.map(fileLi).join("");
      var n = c.children.length + c.members.length;
      return '<li><details data-c="' + esc(id) + '"><summary><a href="#c/' + esc(id) + '" data-o="c:' + esc(id) +
        '" title="' + esc(firstLine(c.plain)) + '">' + esc(c.title) + '</a> <span class="count">' + n +
        "</span></summary><ul>" + inner + "</ul></details></li>";
    }
    function layerLi(id) {
      var l = D.layers[id];
      return '<li><details data-l="' + esc(id) + '"><summary><a href="#l/' + esc(id) + '" data-o="l:' + esc(id) +
        '" title="' + esc(firstLine(l.plain)) + '">' + esc(l.title) + '</a> <span class="count">' + l.members.length +
        "</span>" + (l.side ? ' <span class="count">beside</span>' : "") + "</summary><ul>" + l.members.map(fileLi).join("") + "</ul></details></li>";
    }
    outlineMode = MODE;
    if (MODE === "build") {
      $("outline").innerHTML = '<p class="ohead">How it is built: layers, top to bottom</p><ul><li><a href="#L" data-o="L"><b>All layers</b></a></li>' +
        D.layer_order.map(layerLi).join("") + "</ul>";
      return;
    }
    var top = SINGLE_ROOT ? "" : '<li><a href="#" data-o="top"><b>' + esc(D.project.title) + "</b></a></li>";
    $("outline").innerHTML = (HAS_LAYERS ? '<p class="ohead">How it works: stages and concepts</p>' : "") +
      "<ul>" + top + D.roots.map(conceptLi).join("") + "</ul>";
  }
  function markOutline(c, r) {
    var root = $("outline");
    Array.prototype.forEach.call(root.querySelectorAll("a.cur, a.onpath"), function (a) { a.classList.remove("cur", "onpath"); });
    var key = null;
    c.forEach(function (x) {
      if (x.id) {
        var d = root.querySelector('details[data-c="' + cssq(x.id) + '"]');
        if (d) d.open = true;
        var a = root.querySelector('a[data-o="c:' + cssq(x.id) + '"]');
        if (a) a.classList.add("onpath");
        key = "c:" + x.id;
      }
      if (x.lid) {
        var dl = root.querySelector('details[data-l="' + cssq(x.lid) + '"]');
        if (dl) dl.open = true;
        var al = root.querySelector('a[data-o="l:' + cssq(x.lid) + '"]');
        if (al) al.classList.add("onpath");
        key = "l:" + x.lid;
      }
      if (x.path) key = "f:" + x.path;
    });
    if (r.t === "top") key = "top";
    if (r.t === "layers") key = "L";
    var cur = key && root.querySelector('a[data-o="' + cssq(key) + '"]');
    if (cur) {
      cur.classList.add("cur");
      if (cur.scrollIntoView) cur.scrollIntoView({ block: "nearest" });
    }
  }
  function cssq(s) { return String(s).replace(/["\\]/g, "\\$&"); }

  // ------------------------------------------------------------------ math
  function eqBlock(label, focus) {
    var e = D.math[label];
    if (!e) return '<div class="eq"><div class="eqh"><b>[IM ' + esc(label) + ']</b></div><p class="muted small">No notes were given to this build.</p></div>';
    if (e.missing) return '<div class="eq"><div class="eqh"><b>[IM ' + esc(label) + ']</b></div><p class="muted small">This label is not in the notes.</p></div>';
    var pdf = "";
    if (D.pdf) {
      var frag = e.dest ? "#nameddest=" + e.dest : (e.page ? "#page=" + e.page : "");
      pdf = '<a href="' + esc(D.pdf + frag) + '" target="_blank" title="Opens the notes PDF' +
        (e.page ? " (page " + esc(e.page) + ")" : "") + '">open in the PDF' + (e.page ? ", p. " + esc(e.page) : "") + "</a>";
    }
    var head = '<div class="eqh"><span><b>' + (e.number && e.kind === "equation" ? "(" + esc(e.number) + ") " : "") +
      "</b>" + esc(e.section || "") + '</span><span>' + pdf + "</span></div>";
    var body;
    if (e.kind === "section") body = '<p class="small muted">The section of the notes for this code' +
      (e.number ? " (section " + esc(e.number) + ")" : "") + ".</p>";
    else if (e.img) {
      var w = e.w ? ' style="width:' + (e.w * 1.3).toFixed(1) + 'pt"' : "";
      body = '<div class="eqimg"><img alt="' + esc(e.tex || label) + '" src="' + e.img + '"' + w + "></div>";
    } else body = '<pre title="This equation did not render; its LaTeX source is shown">' + esc(e.tex || "") + "</pre>";
    return '<div class="eq' + (focus ? " focus" : "") + '" data-eq="' + esc(label) + '">' + head + body +
      '<div class="small muted">[IM ' + esc(label) + "]</div></div>";
  }
  function eqSection(labels, title) {
    labels = (labels || []).filter(function (x, i, a) { return a.indexOf(x) === i; });
    if (!labels.length) return "";
    return "<h3>" + esc(title || "The math") + " (" + labels.length + ")</h3>" + labels.map(function (l) { return eqBlock(l); }).join("");
  }
  function showEquation(label) {
    var p = $("panel");
    var old = p.querySelector(".eqfocus");
    if (old) old.parentNode.removeChild(old);
    var div = document.createElement("div");
    div.className = "eqfocus";
    div.innerHTML = '<h3>Equation cited in the code <a href="#" class="small" data-close="1">close</a></h3>' + eqBlock(label, true);
    p.insertBefore(div, p.firstChild);
    p.scrollTop = 0;
  }

  // ------------------------------------------------------------------ panel
  function conceptPanel(id) {
    var c = D.concepts[id];
    var h = '<span class="level">' + (c.children.length ? "concept" : "group of files") + "</span><h2>" + esc(c.title) + "</h2>";
    if (c.analogy) h += '<div class="analogy">Think of it as: ' + esc(c.analogy) + "</div>";
    h += c.plain ? "<p>" + rich(c.plain) + "</p>" : '<p class="muted">No explanation written yet.</p>';
    h += eqSection(c.math);
    var flowsIn = D.flows.filter(function (f) { return f.to === id; });
    var flowsOut = D.flows.filter(function (f) { return f.from === id; });
    if (flowsIn.length || flowsOut.length) {
      h += "<h3>What goes in and out</h3><ul class=\"plain\">";
      flowsIn.forEach(function (f) {
        h += '<li>from <a href="#c/' + esc(f.from) + '">' + esc(D.concepts[f.from].title) + '</a>: <span class="flowlab">' + rich(f.label) + "</span></li>";
      });
      flowsOut.forEach(function (f) {
        h += '<li>to <a href="#c/' + esc(f.to) + '">' + esc(D.concepts[f.to].title) + '</a>: <span class="flowlab">' + rich(f.label) + "</span></li>";
      });
      h += "</ul>";
    }
    if (c.children.length) {
      h += "<h3>Parts</h3><ul class=\"plain\">" + c.children.map(function (k) {
        var x = D.concepts[k];
        return '<li><a href="#c/' + esc(k) + '">' + esc(x.title) + "</a><br><span class=\"small muted\">" + esc(firstLine(x.plain)) + "</span></li>";
      }).join("") + "</ul>";
    }
    if (c.members.length) {
      h += "<h3>Files</h3><ul class=\"plain\">" + c.members.map(function (p) {
        var f = FILES[p];
        return '<li><a href="#f/' + esc(p) + '">' + esc(p) + "</a>" + staleTag(f) + "<br><span class=\"small muted\">" +
          esc(firstLine(f && f.plain)) + "</span></li>";
      }).join("") + "</ul>";
    }
    return h;
  }
  function topPanel() {
    var h = '<span class="level">overview</span><h2>' + esc(D.project.title) + "</h2>";
    h += D.project.plain ? "<p>" + rich(D.project.plain) + "</p>" : "";
    return h + commitInfo();
  }
  function commitInfo() {
    var p = D.project;
    return '<h3>This snapshot</h3><p class="small">Commit <code>' + esc((p.commit || "").slice(0, 12)) + "</code>" +
      (p.branch ? " on " + esc(p.branch) : "") + (p.dirty ? " (some files differed from the commit)" : "") +
      ", indexed " + esc(p.indexed_at) + " by " + esc(p.indexer) + ".</p>";
  }
  function filePanel(f) {
    var h = '<span class="level file">file</span><h2>' + esc(f.path) + "</h2>";
    h += wherePanel(f);
    h += f.plain ? "<p>" + rich(f.plain) + staleTag(f) + "</p>" : '<p class="muted">No explanation written yet.</p>';
    if (f.unindexed) h += '<p class="small muted">Not indexed by Lantern (no symbols or call links); the text is the working copy at build time.</p>';
    var syms = SYMS_BY_FILE[f.i] || [];
    var labels = (f.math || []).slice();
    syms.forEach(function (s) { (s.m || []).forEach(function (l) { labels.push(l); }); });
    h += eqSection(labels, "The math in this file");
    var outline = syms.filter(function (s) { return s.o || s.p; });
    if (outline.length) {
      h += "<h3>What is defined here (" + outline.length + ")</h3><ul class=\"plain\">" + outline.map(function (s) {
        return '<li><a href="#s/' + s.id + '">' + esc(s.q) + '</a> <span class="tagx">' + esc(s.k.replace(/_/g, " ")) + "</span>" +
          staleTag(s) + (s.p ? '<br><span class="small muted">' + esc(firstLine(s.p)) + "</span>" : "") + "</li>";
      }).join("") + "</ul>";
    }
    return h + rawLinks(f);
  }
  // a file's place in both views: its stage (concept path) and its layer
  function wherePanel(f) {
    var rows = [];
    if (f.concept && D.concepts[f.concept]) {
      rows.push('<span class="tagx">stage</span> ' + conceptPath(f.concept).map(function (c) {
        return '<a href="#c/' + esc(c) + '">' + esc(D.concepts[c].title) + "</a>";
      }).join(" &rsaquo; "));
    }
    if (f.layer && D.layers[f.layer]) {
      rows.push('<span class="tagx">layer</span> <a href="#l/' + esc(f.layer) + '">' + esc(D.layers[f.layer].title) + "</a>");
    }
    var h = rows.length ? '<p class="small where">' + rows.join("<br>") + "</p>" : "";
    var ext = D.ext_use[f.path];
    if (ext) {
      var libs = [];
      Object.keys(ext).forEach(function (k) { ext[k].forEach(function (x) { libs.push(x); }); });
      h += '<p class="small muted">Outside libraries it includes: ' + esc(libs.join(", ")) + "</p>";
    }
    var br = D.layer_breaks.filter(function (b) { return b.from === f.path || b.to === f.path; });
    if (br.length) h += "<h3>Layer breaks (" + br.length + ")</h3>" + breakList(br);
    return h;
  }
  function depText(l) {
    var p = [];
    if (l.includes) p.push(l.includes + " include" + (l.includes > 1 ? "s" : ""));
    var c = countText(l);
    if (c) p.push(c);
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
      "A layer may use the layers below it. The grey arrows count includes, calls and other references from one layer to the next; " +
      "arrows that skip a layer are behind <i>Show all links</i>. Tests and tools stand beside the stack.</p>" +
      '<p><span class="brk">Red arrows go upward</span>: a lower layer uses a higher one. These layer breaks are listed below; each one is worth a look.</p>';
    h += "<h3>Layer breaks (" + D.layer_breaks.length + ")</h3>" +
      (D.layer_breaks.length ? breakList(D.layer_breaks) : '<p class="small">None: every layer uses only the layers below it.</p>');
    h += "<h3>Layers</h3><ul class=\"plain\">" + D.layer_order.map(function (id) {
      var l = D.layers[id];
      return '<li><a href="#l/' + esc(id) + '">' + esc(l.title) + "</a>" + (l.side ? ' <span class="tagx">beside the stack</span>' : "") +
        '<br><span class="small muted">' + esc(firstLine(l.plain)) + "</span></li>";
    }).join("") + "</ul>";
    return h + commitInfo();
  }
  function layerPanel(id) {
    var l = D.layers[id];
    var h = '<span class="level layer">layer</span><h2>' + esc(l.title) + "</h2>";
    if (l.analogy) h += '<div class="analogy">Think of it as: ' + esc(l.analogy) + "</div>";
    h += l.plain ? "<p>" + rich(l.plain) + "</p>" : '<p class="muted">No explanation written yet.</p>';
    var links = (D.views.L && D.views.L.links) || [];
    function li(x, other) {
      var o = D.layers[other.slice(6)];
      return '<li><a href="#l/' + esc(other.slice(6)) + '">' + esc(o.title) + "</a> " +
        (x.brk ? '<span class="brk">layer break</span> ' : "") + '<span class="muted small">' +
        esc(x.libs ? x.libs.join(", ") + " (" + x.files + " files)" : depText(x)) + "</span></li>";
    }
    var uses = links.filter(function (x) { return x.from === "layer:" + id; });
    var usedBy = links.filter(function (x) { return x.to === "layer:" + id; });
    if (uses.length) h += "<h3>Uses</h3><ul class=\"plain\">" + uses.map(function (x) { return li(x, x.to); }).join("") + "</ul>";
    if (usedBy.length) h += "<h3>Used by</h3><ul class=\"plain\">" + usedBy.map(function (x) { return li(x, x.from); }).join("") + "</ul>";
    var br = D.layer_breaks.filter(function (b) { return b.lfrom === id || b.lto === id; });
    if (br.length) h += "<h3>Layer breaks (" + br.length + ")</h3>" + breakList(br);
    if (l.external && Object.keys(l.external).length) {
      h += "<h3>Libraries</h3><ul class=\"plain\">" + Object.keys(l.external).map(function (lib) {
        var fs = Object.keys(D.ext_use).filter(function (p) { return (D.ext_use[p][id] || []).indexOf(lib) >= 0; });
        return "<li><b>" + esc(lib) + '</b> <span class="small muted">include names starting with ' + esc(l.external[lib].join(", ")) +
          "</span><br>" + (fs.length ? fs.map(function (p) { return '<a class="small" href="#f/' + esc(p) + '">' + esc(base(p)) + "</a>"; }).join(", ")
            : '<span class="small muted">not included by any indexed file</span>') + "</li>";
      }).join("") + "</ul>";
    }
    if (l.members.length) {
      h += "<h3>Files (" + l.members.length + ")</h3><ul class=\"plain\">" + l.members.map(function (p) {
        var f = FILES[p];
        return '<li><a href="#f/' + esc(p) + '">' + esc(p) + "</a>" + staleTag(f) + "<br><span class=\"small muted\">" +
          esc(firstLine(f && f.plain)) + "</span></li>";
      }).join("") + "</ul>";
    }
    return h;
  }
  function rawLinks(f) {
    return '<h3>The file itself</h3><p class="small">' +
      '<a href="file://' + esc(D.project.root + "/" + f.path) + '" target="_blank">open the working copy</a>' +
      (f.modified ? ' <span class="stale">the indexed text differed from the commit</span>' : "") +
      '<br><span class="muted">The code view shows the text as indexed; the working copy may have changed since.</span></p>';
  }
  function symbolPanel(s) {
    var f = D.files[s.f];
    var h = '<span class="level code">' + esc(s.k.replace(/_/g, " ")) + "</span><h2>" + esc(s.q) + "</h2>";
    h += '<p class="small">In <a href="#f/' + esc(f.path) + '">' + esc(f.path) + "</a>, lines " + s.l + "&ndash;" + s.e +
      (s.d ? "" : " (declaration only)") + "</p>";
    if (s.sig) h += '<p class="small"><code>' + esc(s.sig) + "</code></p>";
    h += s.p ? "<p>" + rich(s.p) + staleTag(s) + "</p>" : '<p class="muted">No explanation written for this symbol.</p>';
    h += eqSection(s.m);
    function list(title, arr) {
      if (!arr || !arr.length) return "";
      return "<h3>" + title + " (" + arr.length + ")</h3><ul class=\"plain\">" + arr.map(function (x) {
        var t = D.symbols[x[0]];
        if (!t) return "";
        return '<li><a href="#s/' + x[0] + '" title="' + esc(firstLine(t.p) || D.files[t.f].path) + '">' + esc(t.q) + "</a>" +
          (x[1] > 1 ? ' <span class="muted small">x' + x[1] + "</span>" : "") + ' <span class="small muted">' + esc(base(D.files[t.f].path)) + "</span></li>";
      }).join("") + "</ul>";
    }
    h += list("Called by", s.cr) + list("Calls", s.ce);
    return h;
  }

  // ------------------------------------------------------------------ diagrams
  function nodeTitle(item) {
    if (item.indexOf("layer:") === 0) return D.layers[item.slice(6)] ? D.layers[item.slice(6)].title : item;
    if (item.indexOf("lib:") === 0) return item.slice(4);
    if (item.indexOf("file:") === 0) return base(item.slice(5));
    if (/^s\d+$/.test(item)) return D.symbols[item.slice(1)] ? D.symbols[item.slice(1)].q : item;
    return D.concepts[item] ? D.concepts[item].title : item;
  }
  function nodeHref(item) {
    if (item.indexOf("layer:") === 0) return "#l/" + item.slice(6);
    if (item.indexOf("lib:") === 0) return "#l/" + (D.layer_order.filter(function (k) { return D.layers[k].external && Object.keys(D.layers[k].external).length; })[0] || "");
    if (item.indexOf("file:") === 0) return "#f/" + item.slice(5);
    if (/^s\d+$/.test(item)) return "#s/" + item.slice(1);
    return "#c/" + item;
  }
  function countText(l) {
    var p = [];
    if (l.calls) p.push(l.calls + " call" + (l.calls > 1 ? "s" : ""));
    if (l.other) p.push(l.other + " other reference" + (l.other > 1 ? "s" : ""));
    return p.join(", ");
  }
  function linkText(l) {
    if (l.libs) return l.libs.join(", ") + (l.files ? " (" + l.files + " file" + (l.files > 1 ? "s" : "") + ")" : "");
    return depText(l);
  }

  // ------------------------------------------------------------------ diagrams
  function diagram(view, hint) {
    if (!view) return "";
    var h = "";
    if (view.svg) {
      h += '<div class="dtools"><span class="muted">' + esc(hint) + "</span>" +
        (view.codelinks ? '<button type="button" data-code="1" aria-pressed="' + showCode + '" title="' + (view.codelabel ? "Links that skip a layer, and the links of the tests and tools" :
          "Dashed grey lines: calls and references the indexer found between parts that also have a described flow") + '">' +
          (showCode ? "Hide " : "Show ") + esc(view.codelabel || "code links") + " (" + view.codelinks + ")</button>" : "") +
        '<button type="button" class="ib" data-zoom="0.8" aria-label="Zoom out" title="Zoom out (-). Zooming out past the edge goes up one level.">&minus;</button>' +
        '<button type="button" class="ib" data-zoom="1.25" aria-label="Zoom in" title="Zoom in (+). Zooming into a box opens it.">+</button></div>';
      h += '<div class="diagram' + (showCode ? "" : " hidecode") + '"><div class="zoomer">' + view.svg + '<div class="labels" aria-hidden="true"></div></div></div>';
    } else {
      h += '<div class="nolay">Graphviz was not available when this page was built, so this level is a list. ' +
        "Install it (<code>brew install graphviz</code>) and build again to get the diagram.</div>";
      h += '<div class="cards">' + view.nodes.filter(function (n) { return n.style !== "stub"; }).map(function (n) {
        return '<a class="card" href="' + esc(n.href) + '"><b>' + esc(n.label) + '</b><span class="small muted">' + esc(n.sub || "") +
          '</span><span class="small">' + esc(n.tip || "") + "</span></a>";
      }).join("") + "</div>";
    }
    return h + linkList(view, !view.svg);
  }
  // every link of a level as text: what the arrows say, and the links that leave the level
  function linkList(view, open) {
    var inner = view.links.filter(function (l) { return !l.stub; });
    var stubs = view.links.filter(function (l) { return l.stub; });
    if (!inner.length && !stubs.length) return "";
    var h = '<details class="links"' + (open ? " open" : "") + "><summary>Links at this level, as a list (" + (inner.length + stubs.length) + ")</summary><ul class=\"plain\">";
    inner.forEach(function (l) {
      h += '<li><a href="' + esc(nodeHref(l.from)) + '">' + esc(nodeTitle(l.from)) + "</a> &rarr; <a href=\"" + esc(nodeHref(l.to)) + '">' +
        esc(nodeTitle(l.to)) + "</a>: " + (l.flows.length ? '<span class="flowlab">' + esc(flat(l.flows.join("; "))) + "</span> " : "") +
        (l.brk ? '<span class="brk">layer break</span> ' : "") + '<span class="muted small">' + esc(linkText(l)) + "</span></li>";
    });
    stubs.forEach(function (l) {
      var a = '<a href="' + esc(nodeHref(l.inner)) + '">' + esc(nodeTitle(l.inner)) + "</a>";
      var b = '<a href="' + esc(nodeHref(l.outer)) + '">' + esc(nodeTitle(l.outer)) + '</a> <span class="tagx">elsewhere</span>';
      h += "<li>" + (l.stub === "out" ? a + " &rarr; " + b : b + " &rarr; " + a) + ": " +
        (l.flows.length ? '<span class="flowlab">' + esc(flat(l.flows.join("; "))) + "</span> " : "") +
        (l.brk ? '<span class="brk">layer break</span> ' : "") + '<span class="muted small">' + esc(linkText(l)) + "</span></li>";
    });
    return h + "</ul></details>";
  }
  // the files of a group or a layer: a grid grouped by folder, no diagram; hovering a file marks the
  // files it uses and the files that use it
  function fileGrid(view, layerId) {
    if (!view) return "";
    var nodes = view.nodes.filter(function (n) { return n.style !== "stub" && n.href; });
    var groups = {}, order = [];
    nodes.forEach(function (n) {
      var p = n.href.indexOf("#f/") === 0 ? n.href.slice(3) : null;
      var g = p ? (p.indexOf("/") >= 0 ? p.slice(0, p.lastIndexOf("/") + 1) : "./") : "";
      if (!groups[g]) { groups[g] = []; order.push(g); }
      groups[g].push({ n: n, p: p });
    });
    order.sort();
    var brk = {};
    if (layerId) D.layer_breaks.forEach(function (b) { if (b.lfrom === layerId) (brk[b.from] = brk[b.from] || []).push(b); });
    var h = '<p class="hint">' + plural(nodes.length, nodes.length && !/^#f\//.test(nodes[0].href) ? "part" : "file") +
      ". Click one to read it; hover to see which of the others it uses and which use it.</p>";
    h += '<div class="fgrid">';
    order.forEach(function (g) {
      if (g && order.length > 1) h += '<h3 class="fdir">' + esc(g) + "</h3>";
      h += '<div class="tiles">' + groups[g].map(function (x) {
        var f = x.p ? FILES[x.p] : null;
        var desc = f ? firstLine(f.plain, 600) : flat(x.n.sub || "");
        var meta = [];
        if (f) {
          meta.push(plural(f.text == null ? 0 : (f.text.match(/\n/g) || []).length + 1, "line"));
          var nd = (SYMS_BY_FILE[f.i] || []).filter(function (s) { return s.o || s.p; }).length;
          if (nd) meta.push(plural(nd, "definition"));
        }
        var b = x.p && brk[x.p] ? '<span class="brk">layer break: uses ' + esc(base(brk[x.p][0].to)) +
          (brk[x.p].length > 1 ? " and " + (brk[x.p].length - 1) + " more" : "") + "</span>" : "";
        return '<a class="tile" href="' + esc(x.n.href) + '" data-node="' + esc(x.n.id) + '"><span class="tn">' + esc(x.n.label) + staleTag(f) + "</span>" +
          (desc ? '<span class="td">' + esc(desc) + "</span>" : "") +
          (meta.length || b ? '<span class="tm">' + esc(meta.join(", ")) + (meta.length && b ? " &middot; " : "") + b + "</span>" : "") + "</a>";
      }).join("") + "</div>";
    });
    return h + "</div>" + linkList(view, false);
  }
  var HINT = "Click a box, or zoom into it, to open it; zoom out to go up a level. Dashed boxes at the edges lead to other parts.";
  var LHINT = "Click a band, or zoom into it, to open the layer. Red arrows go upward: layer breaks.";

  function renderLayers() {
    var h = '<div class="vh"><span class="level layer">layers</span><h1>How it is built</h1></div>';
    h += '<p class="lede">The code in layers, top to bottom: each layer may use the layers below it. ' +
      (D.layer_breaks.length ? '<span class="brk">' + plural(D.layer_breaks.length, "layer break") +
        "</span> (a lower layer using a higher one) are drawn in red and listed on the right." : "No layer breaks: every layer uses only the layers below it.") + "</p>";
    showView(h + diagram(D.views.L, LHINT), D.views.L);
    setPanel("#L", layersPanel());
  }
  function renderLayer(id) {
    var l = D.layers[id];
    var h = '<div class="vh"><span class="level layer">layer</span><h1>' + esc(l.title) + "</h1></div>";
    if (l.analogy) h += '<p class="lede"><i>Think of it as: ' + esc(l.analogy) + "</i></p>";
    h += '<p class="lede">' + rich(firstSentence(l.plain, 400)) + "</p>";
    var v = D.views["l/" + id];
    showView(h + fileGrid(v, id), null);
    setPanel("#l/" + id, layerPanel(id));
  }
  function renderTop() {
    var v = D.views[""];
    var h = '<div class="vh"><span class="level">overview</span><h1>' + esc(D.project.title) + "</h1></div>";
    h += '<p class="lede">' + rich(D.project.plain || "") + "</p>";
    showView(h + diagram(v, HINT), v);
    setPanel("#", topPanel());
  }
  function renderConcept(id) {
    var c = D.concepts[id];
    var v = D.views["c/" + id];
    var leaf = !c.children.length;
    var lvl = id === SINGLE_ROOT ? "overview" : (leaf ? "group of files" : "concept");
    var h = '<div class="vh"><span class="level">' + lvl + "</span><h1>" + esc(c.title) + "</h1></div>";
    if (c.analogy) h += '<p class="lede"><i>Think of it as: ' + esc(c.analogy) + "</i></p>";
    h += '<p class="lede">' + rich(id === SINGLE_ROOT && D.project.plain ? D.project.plain : firstSentence(c.plain, 400)) + "</p>";
    if (leaf && c.members.length) showView(h + fileGrid(v, null), null);
    else showView(h + diagram(v, HINT), v);
    setPanel("#c/" + id, (id === SINGLE_ROOT ? topPanel() + "<hr>" : "") + conceptPanel(id));
  }
  function showView(html, view) {
    var v = $("view");
    if (v.classList) v.classList.remove("codemode");
    v.innerHTML = html;
    CODE = null;
    setupDiagram(view);
  }

  // ------------------------------------------------------------------ code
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
  // one line to HTML: syntax colours, links on symbol occurrences, [IM label] links in comments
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
      if (lang === "c" && rest.indexOf("//") === 0 || (lang !== "c" && ch === "#")) {
        out += span("c", imLinks(esc(rest)));
        break;
      }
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
        if (o && D.symbols[o[3]]) {
          var s = D.symbols[o[3]];
          var tip = s.q + (s.p ? ": " + firstLine(s.p) : "");
          piece = '<a class="ref' + (o[4] === "d" ? " def" : "") + '" href="#s/' + o[3] + '" title="' + esc(tip) + '">' + esc(w) + "</a>";
        } else piece = kw[w] ? span("k", w) : esc(w);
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

  function renderCode(f, line, sym) {
    var h = '<div class="vh"><span class="level code">file</span><h1>' + esc(f.path) + "</h1>" + staleTag(f) + "</div>";
    if (f.plain) h += '<p class="lede">' + rich(firstSentence(f.plain, 400)) + "</p>";
    h += '<div class="codebar"><span class="muted">Commit ' + esc((D.project.commit || "").slice(0, 12)) +
      (f.unindexed ? ", working copy at build time (not indexed)" : ", as indexed") + "</span>" +
      '<a href="#" data-raw="1">' + (rawMode ? "Show the annotated code" : "Show the raw file") + "</a>" +
      '<a href="file://' + esc(D.project.root + "/" + f.path) + '" target="_blank">Open the working copy</a></div>';
    var v = $("view");
    if (v.classList) v.classList.add("codemode");
    DG = null;
    CODE = null;
    if (f.text == null) {
      v.innerHTML = h + '<p class="nolay">The text of this file was not available at build time.</p>';
      return;
    }
    if (rawMode) {
      v.innerHTML = h + '<div class="codewrap"><pre class="raw"></pre></div>';
      var pre = v.querySelector("pre.raw");
      if (pre) pre.textContent = f.text;
      return;
    }
    var lines = f.text.split("\n");
    if (lines.length > 1 && lines[lines.length - 1] === "") lines.pop();
    var occByLine = {};
    (f.occ || []).forEach(function (o) { (occByLine[o[0]] = occByLine[o[0]] || []).push(o); });
    var lang = langOf(f.path);
    var state = { block: false };
    var lo = sym ? sym.l : line, hi = sym ? sym.e : line;
    var rows = [];
    for (var k = 0; k < lines.length; k++) {
      var ln = k + 1;
      var cls = ln === line && !sym ? "target" : (lo && ln >= lo && ln <= hi ? "hl" : "");
      rows.push('<tr id="L' + ln + '" data-n="' + ln + '"' + (cls ? ' class="' + cls + '"' : "") + '><td class="n"><a href="#code/' + esc(f.path) + ":" + ln +
        '" tabindex="-1">' + ln + "</a></td><td>" + lineHtml(lines[k], lang, occByLine[ln], state) + "</td></tr>");
    }
    var notes = codeNotes(f, lines.length);
    v.innerHTML = h + '<div class="codewrap"><div class="codegrid' + (SET.notes ? "" : " nonotes") + '"><div class="codecol"><div class="rng" hidden></div>' +
      '<table class="code"><tbody>' + rows.join("") + '</tbody></table></div><div class="margin" aria-label="Notes on the code">' +
      notes.map(function (x, i) { return noteHtml(x, i); }).join("") + "</div></div></div>";
    CODE = { f: f, notes: notes, n: lines.length };
    placeNotes();
    var wrap = v.querySelector(".codewrap");
    var target = lo && document.getElementById("L" + lo);
    if (wrap && target && target.offsetTop != null) wrap.scrollTop = Math.max(0, target.offsetTop - 48);
  }
  // The notes beside the code: the explanation of each definition and the written notes on line
  // ranges, as plain text in the right margin at the height of their first line.
  function codeNotes(f, n) {
    var out = [];
    (SYMS_BY_FILE[f.i] || []).forEach(function (s) {
      if (s.p && s.l >= 1 && s.l <= n) out.push({ a: s.l, b: Math.min(Math.max(s.e, s.l), n), t: shortName(s.q), href: "#s/" + s.id, p: s.p, m: s.m, stale: s.stale });
    });
    (f.regions || []).forEach(function (g) {
      if (g.k === "skip" || !(g.t || g.p) || g.a < 1 || g.b > n) return;
      out.push({ a: g.a, b: g.b, t: g.t, p: g.p, m: g.m, stale: g.stale });
    });
    out.sort(function (x, y) { return x.a - y.a || (y.b - y.a) - (x.b - x.a); });
    return out;
  }
  function noteHtml(x, i) {
    return '<div class="mn" data-i="' + i + '">' +
      (x.t ? (x.href ? '<a class="mt" href="' + esc(x.href) + '">' + esc(flat(x.t)) + "</a>" : '<span class="mt">' + rich(x.t) + "</span>") : "") +
      (x.p ? " " + rich(x.p) : "") + staleTag(x) +
      (x.m && x.m.length ? " " + x.m.map(function (l) { return '<a class="im" data-eq="' + esc(l) + '" title="Show this equation">[IM ' + esc(l) + "]</a>"; }).join(" ") : "") +
      "</div>";
  }
  function rowGeom() {
    var v = $("view"), t = v.querySelector ? v.querySelector("table.code") : null;
    var r = t && t.querySelector("tr");
    if (!r || !r.offsetHeight) return null;
    return { top: t.offsetTop, h: r.offsetHeight };
  }
  // each note at the height of its first line, pushed down only as far as needed not to overlap
  function placeNotes() {
    var v = $("view"), m = v.querySelector ? v.querySelector(".margin") : null, g = rowGeom();
    if (!m || !g || !CODE) return;
    var bottom = 0;
    Array.prototype.forEach.call(m.querySelectorAll(".mn"), function (el) {
      var x = CODE.notes[+el.getAttribute("data-i")];
      var top = Math.max(g.top + (x.a - 1) * g.h, bottom + 8);
      el.style.top = top + "px";
      bottom = top + el.offsetHeight;
    });
    m.style.minHeight = (bottom + 40) + "px";
  }
  // a note and its lines light up together, from either side
  function noteHot(i) {
    var v = $("view"), rng = v.querySelector ? v.querySelector(".rng") : null, g = rowGeom();
    Array.prototype.forEach.call(v.querySelectorAll(".mn.hot"), function (el) { el.classList.remove("hot"); });
    if (!rng) return;
    if (i == null || !CODE || !CODE.notes[i] || !g || !SET.notes) { rng.hidden = true; return; }
    var x = CODE.notes[i];
    rng.hidden = false;
    rng.style.top = (g.top + (x.a - 1) * g.h) + "px";
    rng.style.height = ((x.b - x.a + 1) * g.h) + "px";
    var el = v.querySelector('.mn[data-i="' + i + '"]');
    if (el) el.classList.add("hot");
  }
  function noteAtLine(n) {
    var best = null;
    (CODE ? CODE.notes : []).forEach(function (x, i) {
      if (n >= x.a && n <= x.b && (best == null || x.b - x.a <= CODE.notes[best].b - CODE.notes[best].a)) best = i;
    });
    return best;
  }
  function setNotes(on) {
    SET.notes = on;
    savePrefs();
    var cb = $("notes");
    if (cb) cb.checked = on;
    if (document.body && document.body.classList) document.body.classList.toggle("bare", !on);
    var grid = $("view").querySelector ? $("view").querySelector(".codegrid") : null;
    if (grid) { grid.classList.toggle("nonotes", !on); if (on) placeNotes(); noteHot(null); }
    logEv("toggle", "notes", { on: on });
  }

  // ------------------------------------------------------------------ search
  var INDEX = [];
  function buildSearch() {
    Object.keys(D.concepts).forEach(function (id) {
      var c = D.concepts[id];
      INDEX.push({ t: c.title, sub: "concept", h: "#c/" + id, p: c.plain + " " + (c.analogy || ""), w: 0 });
    });
    D.layer_order.forEach(function (id) {
      var l = D.layers[id];
      INDEX.push({ t: l.title, sub: "layer", h: "#l/" + id, p: l.plain + " " + (l.analogy || ""), w: 0 });
    });
    D.files.forEach(function (f) { INDEX.push({ t: f.path, sub: "file", h: "#f/" + f.path, p: f.plain || "", w: 1 }); });
    Object.keys(D.symbols).forEach(function (id) {
      var s = D.symbols[id];
      if (s.o || s.p) INDEX.push({ t: s.q, sub: s.k.replace(/_/g, " "), h: "#s/" + id, p: s.p || "", w: 2 });
    });
    INDEX.forEach(function (x) { x.lt = x.t.toLowerCase(); x.lp = x.p.toLowerCase(); });
  }
  var selHit = 0;
  function search(qs) {
    var toks = qs.toLowerCase().split(/\s+/).filter(Boolean);
    if (!toks.length) return [];
    var res = [];
    INDEX.forEach(function (x) {
      var score = 0;
      for (var i = 0; i < toks.length; i++) {
        var t = toks[i];
        var inT = x.lt.indexOf(t), inP = x.lp.indexOf(t);
        if (inT < 0 && inP < 0) return;
        score += inT === 0 ? 0 : inT > 0 ? (x.lt.indexOf("::" + t) >= 0 || x.lt.indexOf("/" + t) >= 0 ? 1 : 2) : 5;
      }
      res.push([score * 3 + x.w, x.t.length, x]);
    });
    res.sort(function (a, b) { return a[0] - b[0] || a[1] - b[1]; });
    return res.slice(0, 40).map(function (r) { return r[2]; });
  }
  function showHits() {
    var qv = $("q").value.trim();
    var hits = search(qv);
    var box = $("hits");
    if (!qv) { box.hidden = true; return; }
    selHit = 0;
    box.innerHTML = hits.length ? hits.map(function (x, i) {
      return '<a href="' + esc(x.h) + '"' + (i === 0 ? ' class="sel"' : "") + '><span class="tag">' + esc(x.sub) + "</span>" + esc(x.t) +
        (x.p ? '<span class="hp">' + esc(firstLine(x.p, 140)) + "</span>" : "") + "</a>";
    }).join("") : '<div style="padding:8px" class="muted">Nothing found.</div>';
    box.hidden = false;
  }


  // ------------------------------------------------------------------ help
  function helpPanel() {
    var w = D.warnings || [];
    return '<span class="level">help</span><h2>How to read this page</h2>' +
      "<p>The page explains the code in levels, from the overall design down to single lines. Each level is one view; opening a box replaces the view with the next level.</p>" +
      '<ul class="plain"><li><b>Overview</b>: the inputs, the main stages and the results.</li>' +
      "<li><b>Concepts</b>: each stage splits into smaller parts, as many levels as the project needs.</li>" +
      "<li><b>Group of files</b>: the files that implement one part, grouped by folder. Hovering a file marks the files it uses and the files that use it.</li>" +
      "<li><b>File</b>: the source as indexed, line by line, with notes in the right margin.</li></ul>" +
      (HAS_LAYERS ? "<h3>Two views</h3><p><b>How it works</b> follows the computation from the inputs to the results: stages, then groups of files. " +
        "<b>How it is built</b> shows the same files as layers, from the executables at the top to the external libraries at the bottom; a layer may use the layers below it. " +
        'Red arrows go upward (a lower layer using a higher one): these are <span class="brk">layer breaks</span>, listed in the right pane. ' +
        "Both views lead to the same files, and a file's explanation names its stage and its layer. On a file, the view buttons keep the file.</p>" : "") +
      "<h3>Diagrams</h3><p>Scroll, pinch or press <kbd>+</kbd> and <kbd>-</kbd> to zoom, and drag to pan. Zoom into a box until it fills about half the pane to open it; zoom far out to go up a level, where the box you came from is highlighted. " +
      "<kbd>0</kbd> resets the zoom. Hover an arrow for what it carries: the described flow, the number of calls and references, and the main calls.</p>" +
      '<p class="legend"><span><i class="sw" style="background:#eef4ff;border-color:#5b7bb0"></i>concept</span>' +
      '<span><i class="sw" style="background:#fffaf0;border-color:#b08a4a"></i>file</span>' +
      '<span><i class="sw" style="background:#f6f7f9;border-style:dashed"></i>link to another part</span></p>' +
      "<p>Solid blue arrows are described flows of data from one part to the next. Dashed grey arrows are code links found by the indexer; their width grows with the number of calls and references.</p>" +
      "<h3>Code</h3><p>The margin holds the explanation of each definition and the written notes on line ranges, each at the height of its first line. Hover a note or a line to mark the lines it covers. " +
      "<kbd>A</kbd> or the Annotations switch shows or hides all notes. A comment like [IM label] links to the equation it implements.</p>" +
      "<h3>Keys</h3><p><kbd>Esc</kbd> goes up one level, <kbd>/</kbd> jumps to search, <kbd>O</kbd> shows or hides the outline, <kbd>A</kbd> shows or hides the notes. The browser's Back and Forward work.</p>" +
      "<h3>Math</h3><p>Equations come from the notes that state the math the code implements; <i>open in the PDF</i> jumps to an equation in the notes.</p>" +
      '<p>Explanations marked <span class="stale">may be out of date</span> were written for an older version of the code.</p>' +
      "<h3>Interaction log</h3><p class=\"small\">" + (SET.log ? "On" : "Off") + ": page events (views, searches, zooms) are kept in this browser only, for later analysis. " +
      '<a href="#" data-log="export">Export it</a> &middot; <a href="#" data-log="toggle">' + (SET.log ? "Switch it off" : "Switch it on") + "</a></p>" +
      commitInfo() + (w.length ? "<h3>Build notes (" + w.length + ')</h3><ul class="plain warns">' + w.map(function (x) { return "<li>" + esc(x) + "</li>"; }).join("") + "</ul>" : "");
  }

  // ------------------------------------------------------------------ interaction log
  // Semantic events kept in IndexedDB in this browser, at most LOG_CAP, oldest dropped. Sent nowhere
  // unless window.LANTERN_LOG_ENDPOINT names a local helper. Format: README.
  var LOG_CAP = 50000;
  var LOG = { db: null, q: [], t: null, sid: (Date.now().toString(36) + Math.random().toString(36).slice(2, 8)), opening: false };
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
    var ev = { time: new Date().toISOString(), session: LOG.sid, type: type, target: tid(target == null ? "" : String(target)), view: MODE, route: tid(location.hash || "#") };
    if (extra) Object.keys(extra).forEach(function (k) { ev[k] = extra[k]; });
    LOG.q.push(ev);
    if (!LOG.t) LOG.t = setTimeout(logFlush, 1500);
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
  // stable ids for the log and the extension points: the ids the content and the index use
  function tid(h) {
    h = String(h || "");
    if (h.charAt(0) !== "#") return h;
    if (h.indexOf("#eq/") === 0) return "eq:" + h.slice(4);
    var r = parse(h);
    if (r.t === "concept") return "concept:" + r.id;
    if (r.t === "layer") return "layer:" + r.id;
    if (r.t === "layers") return "layers";
    if (r.t === "file") return "file:" + r.path;
    if (r.t === "code") return "file:" + r.path + (r.line ? ":" + r.line : "");
    if (r.t === "symbol") { var s = D.symbols[r.id]; return "symbol:" + s.q + "@" + D.files[s.f].path; }
    return "top";
  }

  // ------------------------------------------------------------------ extension points
  // Registries so later features plug in without a rewrite: sections of the right pane, actions on
  // a target, and badges computed from facts (by stable id). Nothing is shown until one is used.
  var TABS = [], ACTIONS = [], BADGES = [];
  function registerTab(t) { TABS = TABS.filter(function (x) { return x.id !== t.id; }).concat([t]); }
  function registerAction(a) { ACTIONS = ACTIONS.filter(function (x) { return x.id !== a.id; }).concat([a]); }
  function registerBadge(fn) { BADGES.push(fn); }
  function factsFor(id) { return (D.facts && D.facts[id]) || []; }
  function extTop(href) {
    var id = tid(href), fs = factsFor(id), out = [];
    if (fs.length) BADGES.forEach(function (fn) { (fn(id, fs) || []).forEach(function (b) { out.push(b); }); });
    var acts = ACTIONS.filter(function (a) { return a.run && (!a.when || a.when(id)); });
    if (!out.length && !acts.length) return "";
    return '<div class="acts">' + out.map(function (b) { return '<span class="badge" title="' + esc(b.title || "") + '">' + esc(b.text) + "</span>"; }).join("") +
      acts.map(function (a) { return '<button type="button" data-act="' + esc(a.id) + '" data-of="' + esc(href) + '" title="' + esc(a.title || a.label) + '">' + esc(a.label) + "</button>"; }).join("") + "</div>";
  }
  function extBottom(href) {
    var id = tid(href);
    return TABS.filter(function (t) { return t.render && (!t.when || t.when(id)); }).map(function (t) {
      return "<h3>" + esc(typeof t.label === "function" ? t.label(id) : t.label || t.id) + "</h3>" + t.render(href, id);
    }).join("");
  }
  registerBadge(function (id, fs) {
    var by = {};
    fs.forEach(function (f) { by[f.kind] = (by[f.kind] || 0) + 1; });
    return Object.keys(by).map(function (k) { return { text: k + (by[k] > 1 ? " " + by[k] : ""), title: "facts of kind " + k + " about " + id }; });
  });
  window.Lantern = { registerTab: registerTab, registerAction: registerAction, registerBadge: registerBadge, factsFor: factsFor, id: tid };
  function setPanel(href, html) { $("panel").innerHTML = extTop(href) + html + extBottom(href); }


  // ------------------------------------------------------------------ text in the diagram boxes
  // The SVG is never scaled as a bitmap: zooming sets its size (its viewBox stays), so the browser
  // draws it sharp at every size. The names in the boxes are HTML at a fixed type size laid over the
  // boxes; a box shows its name (and its second line) only when the text fits inside it with room
  // to spare, measured, not guessed. A box too small for its name shows it on hover.
  var DG = null;
  var FITS = [["t15", true], ["t15", false], ["t13", true], ["t13", false], ["t12", false]];
  function setupDiagram(view) {
    DG = null;
    Z.s = 1; Z.x = 0; Z.y = 0; Z.busy = false;
    var d = zoomBox();
    if (!view || !d || !d.getBoundingClientRect) return;
    var z = d.querySelector(".zoomer"), svg = z.querySelector("svg"), lab = z.querySelector(".labels");
    if (!svg || !lab || !svg.getAttribute) return;
    var vb = String(svg.getAttribute("viewBox") || "").split(/[\s,]+/).map(Number);
    var W = vb[2] * 4 / 3, H = vb[3] * 4 / 3; // Graphviz points to CSS pixels
    if (!(W > 0 && H > 0)) return;
    var avail = Math.max((d.clientWidth || 0) - 24, 200);
    // fit the width, but never so small that the names stop fitting in their boxes
    var b = Math.max(0.85, Math.min(1.15, avail / W));
    DG = { d: d, z: z, svg: svg, lab: lab, W: W, H: H, base: b, nodes: [], view: view, fitS: 1 };
    svg.removeAttribute("width");
    svg.removeAttribute("height");
    z.style.width = Math.ceil(W * b) + "px";
    z.style.height = Math.ceil(H * b) + "px";
    sizeSvg();
    d.classList.add("htmltext");
    var sr = svg.getBoundingClientRect();
    var byId = {};
    (view.nodes || []).forEach(function (n) { byId[n.id] = n; });
    Array.prototype.forEach.call(svg.querySelectorAll("g.node"), function (g) {
      var shape = g.querySelector("polygon, path, ellipse");
      var data = byId[g.getAttribute("id")];
      if (!shape || !data || data.nolabel) return;
      var r = shape.getBoundingClientRect();
      var el = document.createElement("div");
      el.className = "nl" + (data.style === "stub" ? " stub" : "");
      lab.appendChild(el);
      DG.nodes.push({ g: g, data: data, el: el, u: { x: (r.left - sr.left) / b, y: (r.top - sr.top) / b, w: r.width / b, h: r.height / b } });
    });
    // a wide invisible stroke under every arrow, so it is easy to point at
    Array.prototype.forEach.call(svg.querySelectorAll("g.edge"), function (g) {
      var p = g.querySelector("path");
      if (!p || !p.cloneNode) return;
      var hit = p.cloneNode(false);
      hit.setAttribute("class", "ehit");
      hit.removeAttribute("stroke-dasharray");
      g.insertBefore(hit, g.firstChild);
    });
    layoutLabels();
    fitLabels();
  }
  function scaleNow() { return DG ? DG.base * Z.s : 1; }
  function sizeSvg() {
    var k = scaleNow();
    DG.svg.style.width = (DG.W * k).toFixed(1) + "px";
    DG.svg.style.height = (DG.H * k).toFixed(1) + "px";
  }
  function layoutLabels() {
    var k = scaleNow();
    DG.nodes.forEach(function (n) {
      var x = Math.round(n.u.x * k), y = Math.round(n.u.y * k);
      var s = n.el.style;
      s.left = x + "px"; s.top = y + "px";
      s.width = (Math.round((n.u.x + n.u.w) * k) - x) + "px"; s.height = (Math.round((n.u.y + n.u.h) * k) - y) + "px";
    });
  }
  function labelHtml(n, sub) {
    var d = n.data;
    return '<span class="nt">' + esc(d.label) + "</span>" + (sub && d.sub ? '<span class="ns">' + esc(d.sub) + "</span>" : "");
  }
  function fitLabels() {
    if (!DG) return;
    DG.fitS = Z.s;
    DG.lab.style.visibility = "";
    DG.nodes.forEach(function (n) {
      var el = n.el;
      n.fit = false;
      for (var i = 0; i < FITS.length; i++) {
        if (FITS[i][1] && !n.data.sub) continue;
        el.className = "nl " + FITS[i][0] + (n.data.style === "stub" ? " stub" : "");
        el.innerHTML = labelHtml(n, FITS[i][1]);
        if (el.scrollHeight <= el.clientHeight + 0.5 && el.scrollWidth <= el.clientWidth + 0.5) { n.fit = true; break; }
      }
      if (!n.fit) el.innerHTML = "";
    });
  }

  // ------------------------------------------------------------------ zoom
  // Semantic zoom: wheel, pinch, +/- and the buttons resize the current diagram; zooming into a box
  // until it fills about half the pane opens it, and zooming far out goes up one level, where the box
  // you came from is highlighted. Nothing is laid out again.
  var Z = { s: 1, x: 0, y: 0, busy: false, drag: null, moved: false };
  var LEAVE = 0.55, MAXZ = 6;
  var pendingEnter = null, settleT = null;
  function zoomBox() {
    var d = $("view").querySelector(".diagram");
    return d && d.querySelector(".zoomer") ? d : null;
  }
  function applyZoom() {
    if (!DG) return;
    sizeSvg();
    DG.z.style.transform = Z.x || Z.y ? "translate(" + Math.round(Z.x) + "px," + Math.round(Z.y) + "px)" : "";
    layoutLabels();
    DG.d.classList.toggle("zoomed", Z.s !== 1 || Z.x !== 0 || Z.y !== 0);
    // shrinking boxes may no longer hold their text: hide it until the gesture settles
    if (Z.s < DG.fitS) DG.lab.style.visibility = "hidden";
    if (settleT) clearTimeout(settleT);
    settleT = setTimeout(fitLabels, 140);
  }
  function animateTo(s, x, y, ms, done) {
    var s0 = Z.s, x0 = Z.x, y0 = Z.y, t0 = Date.now();
    (function step() {
      var t = Math.min(1, (Date.now() - t0) / ms), e = t * (2 - t);
      Z.s = s0 + (s - s0) * e; Z.x = x0 + (x - x0) * e; Z.y = y0 + (y - y0) * e;
      applyZoom();
      if (t < 1) raf(step); else if (done) done();
    })();
  }
  function resetZoom(anim) {
    if (!DG) return;
    if (anim) animateTo(1, 0, 0, 200); else { Z.s = 1; Z.x = 0; Z.y = 0; applyZoom(); }
  }
  function nodeAt(d, cx, cy) {
    var el = document.elementFromPoint ? document.elementFromPoint(cx, cy) : null;
    var g = el && el.closest ? el.closest("g.node") : null;
    if (g && d.contains(g)) return g;
    var best = null, bd = Infinity;
    Array.prototype.forEach.call(d.querySelectorAll("g.node"), function (n) {
      var b = n.getBoundingClientRect();
      var dx = b.left + b.width / 2 - cx, dy = b.top + b.height / 2 - cy;
      var dist = Math.sqrt(dx * dx + dy * dy);
      if (dist < Math.max(b.width, b.height) && dist < bd) { bd = dist; best = n; }
    });
    return best;
  }
  function hrefOf(g) {
    var a = g.querySelector("a");
    return a ? a.getAttribute("xlink:href") || a.getAttribute("href") : null;
  }
  // the zoomer's untranslated top-left corner on screen, and the visible part of the diagram
  function frame(d) {
    var r = d.getBoundingClientRect(), z = d.querySelector(".zoomer");
    var top = Math.max(r.top, 0), bottom = Math.min(r.bottom, window.innerHeight || r.bottom);
    var left = Math.max(r.left, 0), right = Math.min(r.right, window.innerWidth || r.right);
    return { ox: r.left + d.clientLeft + z.offsetLeft - d.scrollLeft, oy: r.top + d.clientTop + z.offsetTop - d.scrollTop,
      cx: (left + right) / 2, cy: (top + bottom) / 2, w: Math.max(right - left, 1), h: Math.max(bottom - top, 1) };
  }
  function zoomAt(cx, cy, f) {
    if (Z.busy) return;
    var d = zoomBox();
    if (!d || !DG) { if (f < 1) leaveUp(); return; }
    var F = frame(d);
    if (cx == null) { cx = F.cx; cy = F.cy; }
    var px = cx - F.ox, py = cy - F.oy;
    var ns = Math.max(0.3, Math.min(MAXZ, Z.s * f));
    Z.x = px - (px - Z.x) * ns / Z.s;
    Z.y = py - (py - Z.y) * ns / Z.s;
    Z.s = ns;
    applyZoom();
    if (f > 1) {
      var g = nodeAt(d, cx, cy);
      var href = g && hrefOf(g);
      if (href && href !== location.hash && href.charAt(0) === "#") {
        var b = g.getBoundingClientRect();
        if (b.width >= 0.5 * F.w || b.height >= 0.5 * F.h || Z.s >= MAXZ) dive(d, g, href);
      }
    } else if (Z.s <= LEAVE) leaveUp();
  }
  function dive(d, g, href) {
    Z.busy = true;
    var F = frame(d), b = g.getBoundingClientRect();
    var k = Math.min(F.w / b.width, F.h / b.height) * 0.95;
    var lx = (b.left + b.width / 2 - F.ox - Z.x) / Z.s, ly = (b.top + b.height / 2 - F.oy - Z.y) / Z.s;
    var s = Z.s * k;
    g.classList.add("diving");
    d.classList.add("diving");
    logEv("dive", href);
    animateTo(s, F.cx - F.ox - lx * s, F.cy - F.oy - ly * s, 240, function () { pendingEnter = "in"; go(href); });
  }
  function leaveUp() {
    var c = chain(parse(location.hash));
    if (c.length < 2) { Z.busy = false; resetZoom(true); return; }
    Z.busy = true;
    logEv("leave", location.hash);
    var d = zoomBox();
    if (d && DG) {
      var F = frame(d), ns = 0.3;
      var lx = (F.cx - F.ox - Z.x) / Z.s, ly = (F.cy - F.oy - Z.y) / Z.s;
      DG.z.style.transition = "opacity .22s";
      DG.z.style.opacity = "0";
      animateTo(ns, F.cx - F.ox - lx * ns, F.cy - F.oy - ly * ns, 220, function () { pendingEnter = "out"; go(c[c.length - 2].href); });
    } else {
      $("view").classList.add("leaving");
      setTimeout(function () { $("view").classList.remove("leaving"); pendingEnter = "out"; go(c[c.length - 2].href); }, 220);
    }
  }
  // after a render: play the entry animation, and highlight the box we came from
  function afterRender(prev) {
    var v = $("view");
    if (pendingEnter) {
      var cls = "enter-" + pendingEnter;
      v.classList.add(cls);
      setTimeout(function () { v.classList.remove(cls); }, 400);
      pendingEnter = null;
    }
    var d = zoomBox();
    if (d && prev) {
      var g = markNode(d, prev, "camefrom");
      if (g && g.scrollIntoView) g.scrollIntoView({ block: "nearest", inline: "nearest" });
    }
  }

  // ------------------------------------------------------------------ hover details
  // Arrows, file tiles and boxes too small for their name explain themselves in a small tooltip
  // next to the pointer; nothing is added to the diagram itself.
  function tipShow(html, x, y) {
    var t = $("tip");
    if (!t) return;
    t.innerHTML = html;
    t.hidden = false;
    tipMove(x, y);
  }
  function tipMove(x, y) {
    var t = $("tip");
    if (!t || t.hidden) return;
    var W = window.innerWidth || 1200, H = window.innerHeight || 800, w = t.offsetWidth || 300, h = t.offsetHeight || 80;
    var left = x + 14, top = y + 16;
    if (left + w > W - 8) left = Math.max(8, x - w - 14);
    if (top + h > H - 8) top = Math.max(8, y - h - 12);
    t.style.left = Math.round(left) + "px";
    t.style.top = Math.round(top) + "px";
  }
  function tipHide() { var t = $("tip"); if (t) t.hidden = true; }
  function nodeName(id) {
    var n = DG && DG.view ? DG.view.nodes.filter(function (x) { return x.id === id; })[0] : null;
    return n ? n.label : id;
  }
  function symName(id) { var s = D.symbols[id]; return s ? shortName(s.q) : "?"; }
  function edgeTip(e) {
    var h = '<div class="tt">' + esc(nodeName(e.from)) + " &rarr; " + esc(nodeName(e.to)) + "</div>";
    if (e.flow) h += '<div class="flowlab">' + esc(flat(String(e.label || "").split("\n")[0])) + "</div>";
    var counts = e.libs ? e.libs.join(", ") : depText(e);
    if (counts) h += "<div>" + esc(counts) + "</div>";
    else if (e.tip) h += "<div>" + esc(flat(e.tip)) + "</div>";
    if (e.brk) h += '<div class="brk">Layer break: a lower layer uses a higher one.</div>';
    if (e.top && e.top.length) {
      h += '<div class="tl">' + e.top.map(function (x) {
        var f = D.files[x[3]];
        return "<div>" + esc(symName(x[0])) + " &rarr; " + esc(symName(x[1])) + (x[2] > 1 ? " &times;" + x[2] : "") +
          (f ? ' <span class="muted">' + esc(base(f.path)) + ":" + x[4] + "</span>" : "") + "</div>";
      }).join("") + "</div>";
    }
    return h;
  }
  function edgeHot(g, on) {
    if (!DG || !g) return;
    g.classList.toggle("hot", on);
    var i = +(String(g.getAttribute("id") || "").replace(/^e/, ""));
    var e = DG.view.edges[i];
    if (!e) return;
    DG.nodes.forEach(function (n) { if (n.data.id === e.from || n.data.id === e.to) n.g.classList.toggle("ends", on); });
  }
  // the files a tile uses and the files that use it, within this level
  function tileDeps(id) {
    var r = parse(location.hash), v = r.t === "layer" ? D.views["l/" + r.id] : r.t === "concept" ? D.views["c/" + r.id] : null;
    var uses = [], usedBy = [];
    if (v) v.edges.forEach(function (e) {
      if (e.from === id && e.to !== id) uses.push(e.to);
      if (e.to === id && e.from !== id) usedBy.push(e.from);
    });
    return { uses: uses, usedBy: usedBy, v: v };
  }
  function tileHot(tile, on) {
    var grid = tile.closest ? tile.closest(".fgrid") : null;
    if (!grid) return null;
    Array.prototype.forEach.call(grid.querySelectorAll(".tile.uses, .tile.usedby, .tile.hot"), function (t) { t.classList.remove("uses", "usedby", "hot"); });
    grid.classList.toggle("tracing", on);
    if (!on) return null;
    var dep = tileDeps(tile.getAttribute("data-node"));
    tile.classList.add("hot");
    dep.uses.forEach(function (id) { var t = grid.querySelector('.tile[data-node="' + cssq(id) + '"]'); if (t) t.classList.add("uses"); });
    dep.usedBy.forEach(function (id) { var t = grid.querySelector('.tile[data-node="' + cssq(id) + '"]'); if (t) t.classList.add("usedby"); });
    function names(ids) {
      return ids.map(function (id) { var n = dep.v.nodes.filter(function (x) { return x.id === id; })[0]; return n ? n.label : ""; }).filter(Boolean);
    }
    var u = names(dep.uses.filter(function (id) { return !/^stub_/.test(id); }));
    var b = names(dep.usedBy.filter(function (id) { return !/^stub_/.test(id); }));
    return '<div class="tt">' + esc(tile.querySelector(".tn") ? tile.querySelector(".tn").textContent : "") + "</div>" +
      "<div><span class=\"key uses\"></span>Uses here: " + (u.length ? esc(u.join(", ")) : "none") + "</div>" +
      "<div><span class=\"key usedby\"></span>Used here by: " + (b.length ? esc(b.join(", ")) : "none") + "</div>";
  }


  // ------------------------------------------------------------------ main
  var CODE = null;
  function render() {
    var r = parse(location.hash);
    var c = chain(r);
    if (HAS_LAYERS) MODE = modeOf(r);
    tipHide();
    renderCrumbs(c, r);
    if (outlineMode !== MODE) buildOutline();
    markOutline(c, r);
    Array.prototype.forEach.call($("modes").querySelectorAll("a"), function (a) {
      a.classList.toggle("on", a.getAttribute("data-mode") === MODE);
    });
    $("view").scrollTop = 0;
    $("panel").scrollTop = 0;
    if (r.t === "top") renderTop();
    else if (r.t === "layers") renderLayers();
    else if (r.t === "layer") renderLayer(r.id);
    else if (r.t === "concept") renderConcept(r.id);
    else if (r.t === "file" || r.t === "code") {
      renderCode(FILES[r.path], r.t === "code" ? r.line : 0, null);
      setPanel("#f/" + r.path, filePanel(FILES[r.path]));
    } else if (r.t === "symbol") {
      var s = D.symbols[r.id];
      renderCode(D.files[s.f], 0, s);
      setPanel("#s/" + r.id, symbolPanel(s));
    }
    var last = c[c.length - 1];
    document.title = (last ? last.label + " | " : "") + D.project.title + " | Lantern";
    var prev = lastHash;
    lastHash = location.hash || "#";
    afterRender(prev);
    logEv("view", location.hash || "#", { level: levelName(r) });
  }

  function initInput() {
    var v = $("view");
    v.addEventListener("wheel", function (e) {
      if (!zoomBox() || !e.target.closest || !e.target.closest(".diagram")) return;
      var dy = e.deltaMode === 1 ? e.deltaY * 16 : e.deltaY, dx = e.deltaMode === 1 ? e.deltaX * 16 : e.deltaX;
      // a sideways swipe pans; the wheel and a pinch zoom
      if (!e.ctrlKey && Math.abs(dx) > Math.abs(dy)) { if (Z.s === 1 && !Z.x) return; e.preventDefault(); Z.x -= dx; applyZoom(); return; }
      e.preventDefault();
      zoomAt(e.clientX, e.clientY, Math.exp(-dy * (e.ctrlKey ? 0.01 : 0.002)));
    }, { passive: false });
    var g0 = 1;
    v.addEventListener("gesturestart", function (e) { e.preventDefault(); g0 = 1; });
    v.addEventListener("gesturechange", function (e) {
      e.preventDefault();
      zoomAt(e.clientX, e.clientY, e.scale / g0);
      g0 = e.scale;
    });
    v.addEventListener("mousedown", function (e) {
      var d = zoomBox();
      if (!d || e.button !== 0 || !d.contains(e.target)) return;
      Z.drag = { x: e.clientX, y: e.clientY, zx: Z.x, zy: Z.y };
      Z.moved = false;
    });
    window.addEventListener("mousemove", function (e) {
      if (!Z.drag) return;
      var dx = e.clientX - Z.drag.x, dy = e.clientY - Z.drag.y;
      if (!Z.moved && Math.abs(dx) + Math.abs(dy) < 5) return;
      Z.moved = true;
      Z.x = Z.drag.zx + dx;
      Z.y = Z.drag.zy + dy;
      applyZoom();
    });
    window.addEventListener("mouseup", function () { Z.drag = null; });
    // a drag is not a click
    v.addEventListener("click", function (e) {
      if (Z.moved) { e.preventDefault(); e.stopPropagation(); Z.moved = false; }
    }, true);
    window.addEventListener("resize", function () { if (DG) setupDiagram(DG.view); else placeNotes(); });

    // hover: arrows, file tiles, boxes too small for their names, notes and code lines
    document.addEventListener("pointerover", function (e) {
      var t = e.target;
      if (!t.closest) return;
      var eg = t.closest(".diagram g.edge");
      if (eg && DG) {
        var e2 = DG.view.edges[+(String(eg.getAttribute("id") || "").replace(/^e/, ""))];
        if (e2) { edgeHot(eg, true); tipShow(edgeTip(e2), e.clientX, e.clientY); }
        return;
      }
      var gn = t.closest(".diagram g.node");
      if (gn && DG) {
        var n = DG.nodes.filter(function (x) { return x.g === gn; })[0];
        if (n && !n.fit) tipShow('<div class="tt">' + esc(n.data.label) + "</div>" + (n.data.sub ? "<div>" + esc(n.data.sub) + "</div>" : ""), e.clientX, e.clientY);
        return;
      }
      var tile = t.closest(".tile");
      if (tile) { var th = tileHot(tile, true); if (th) tipShow(th, e.clientX, e.clientY); return; }
      var mn = t.closest(".mn");
      if (mn) { noteHot(+mn.getAttribute("data-i")); return; }
      var row = t.closest("table.code tr");
      if (row && CODE) noteHot(noteAtLine(+row.getAttribute("data-n")));
    });
    document.addEventListener("pointerout", function (e) {
      var t = e.target, to = e.relatedTarget;
      if (!t.closest) return;
      function left(sel) { var a = t.closest(sel); return a && !(to && to.closest && to.closest(sel) === a); }
      if (left(".diagram g.edge")) { edgeHot(t.closest("g.edge"), false); tipHide(); }
      else if (left(".diagram g.node")) tipHide();
      else if (left(".tile")) { tileHot(t.closest(".tile"), false); tipHide(); }
      if (left(".codegrid")) noteHot(null);
    });
    document.addEventListener("pointermove", function (e) { var tp = $("tip"); if (tp && !tp.hidden) tipMove(e.clientX, e.clientY); });
  }

  function init() {
    $("ptitle").textContent = D.project.title;
    $("commit").textContent = (D.project.commit || "").slice(0, 12) + (D.project.branch ? " on " + D.project.branch : "");
    $("commit").title = "Indexed " + D.project.indexed_at + " by " + D.project.indexer;
    if (HAS_LAYERS) $("modes").hidden = false;
    applyOutline();
    var cb = $("notes");
    if (cb) cb.checked = SET.notes;
    if (document.body && document.body.classList) document.body.classList.toggle("bare", !SET.notes);
    buildSearch();
    initInput();
    window.addEventListener("hashchange", render);
    window.addEventListener("pagehide", logFlush);
    $("notes").addEventListener("change", function () { setNotes(!!this.checked); });
    $("help-btn").addEventListener("click", function () { $("panel").innerHTML = helpPanel(); $("panel").scrollTop = 0; logEv("help", "open"); });
    $("q").addEventListener("input", showHits);
    $("q").addEventListener("keydown", function (e) {
      var links = $("hits").querySelectorAll("a");
      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        if (!links.length) return;
        e.preventDefault();
        links[selHit].classList.remove("sel");
        selHit = (selHit + (e.key === "ArrowDown" ? 1 : links.length - 1)) % links.length;
        links[selHit].classList.add("sel");
        links[selHit].scrollIntoView({ block: "nearest" });
      } else if (e.key === "Enter") {
        if (links[selHit]) { logEv("search", this.value, { to: links[selHit].getAttribute("href") }); go(links[selHit].getAttribute("href")); $("hits").hidden = true; this.blur(); }
      } else if (e.key === "Escape") {
        this.value = ""; $("hits").hidden = true; this.blur(); e.stopPropagation();
      }
    });
    $("hits").addEventListener("click", function () { $("hits").hidden = true; });
    document.addEventListener("click", function (e) {
      var t = e.target;
      if (!t.closest) return;
      if (!$("hits").contains(t) && t !== $("q")) $("hits").hidden = true;
      var a = t.closest("[data-eq],[data-raw],[data-code],[data-close],[data-zoom],[data-mode],[data-outline],[data-log],[data-act]");
      if (!a) return;
      if (a.hasAttribute("data-outline")) { e.preventDefault(); toggleOutline(); return; }
      if (a.hasAttribute("data-zoom")) { e.preventDefault(); zoomAt(null, null, +a.getAttribute("data-zoom")); return; }
      if (a.hasAttribute("data-mode")) {
        // on a file, code or symbol page, switch the view it belongs to and stay on it
        var cur = parse(location.hash);
        if (cur.t === "file" || cur.t === "code" || cur.t === "symbol") {
          e.preventDefault();
          MODE = a.getAttribute("data-mode");
          render();
        }
        return;
      }
      if (a.hasAttribute("data-log")) {
        e.preventDefault();
        if (a.getAttribute("data-log") === "export") logExport();
        else { SET.log = !SET.log; savePrefs(); $("panel").innerHTML = helpPanel(); }
        return;
      }
      if (a.hasAttribute("data-act")) {
        var act = ACTIONS.filter(function (x) { return x.id === a.getAttribute("data-act"); })[0];
        if (act && act.run) act.run(tid(a.getAttribute("data-of")), a.getAttribute("data-of"));
        return;
      }
      if (a.hasAttribute("data-eq") && !a.classList.contains("eq")) { e.preventDefault(); showEquation(a.getAttribute("data-eq")); logEv("equation", "#eq/" + a.getAttribute("data-eq")); }
      else if (a.hasAttribute("data-raw")) { e.preventDefault(); rawMode = !rawMode; render(); }
      else if (a.hasAttribute("data-code")) { e.preventDefault(); showCode = !showCode; logEv("toggle", "code-links", { on: showCode }); render(); }
      else if (a.hasAttribute("data-close")) { e.preventDefault(); var x = $("panel").querySelector(".eqfocus"); if (x) x.parentNode.removeChild(x); }
    });
    document.addEventListener("keydown", function (e) {
      var inField = /^(INPUT|TEXTAREA|SELECT)$/.test((document.activeElement || {}).tagName || "");
      if (inField || e.metaKey || e.ctrlKey || e.altKey) return;
      var k = e.key;
      if (k === "Escape") { e.preventDefault(); up(); }
      else if (k === "+" || k === "=") { e.preventDefault(); zoomAt(null, null, 1.3); }
      else if (k === "-" || k === "_") { e.preventDefault(); zoomAt(null, null, 1 / 1.3); }
      else if (k === "0") { e.preventDefault(); resetZoom(true); }
      else if (k === "/") { e.preventDefault(); $("q").focus(); $("q").select(); }
      else if (k === "o" || k === "O") { e.preventDefault(); toggleOutline(); }
      else if (k === "a" || k === "A") { e.preventDefault(); setNotes(!SET.notes); }
    });
    render();
    logEv("session", D.project.title, { commit: (D.project.commit || "").slice(0, 12) });
  }
  init();
})();
