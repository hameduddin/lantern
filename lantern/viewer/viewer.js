/* Lantern viewer. Everything it shows is in the JSON block above it; it never touches the network.
   Levels: overview > concepts (any depth) > a file's symbols > the code. One level per view; the
   URL hash holds the place, so Back and Forward work; Escape goes up one level. */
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
  var notesOn = true;
  var rawMode = false;
  var fitMode = true;
  var showCode = false;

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
    n = n || 180;
    return s.length > n ? s.slice(0, n - 3) + "..." : s;
  }
  function staleTag(x) {
    return x && x.stale ? ' <span class="stale" title="The code changed after this explanation was written">may be out of date</span>' : "";
  }
  function symTitle(s) { return s.q; }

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
  // the chain of places from the top down to r: [{label, href, level}]
  function modeOf(r) {
    if (r.t === "layers" || r.t === "layer") return "build";
    if (r.t === "top" || r.t === "concept") return "flow";
    return HAS_LAYERS ? MODE : "flow";
  }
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
    if (r.t === "code") out.push({ label: "code", href: "#code/" + file.path, level: "code" });
    if (sym) out.push({ label: sym.q.split("::").pop(), href: "#s/" + sym.id, level: "symbol" });
    return out;
  }
  function go(h) { if (location.hash !== h) location.hash = h; else render(); }
  function up() {
    var c = chain(parse(location.hash));
    if (c.length > 1) go(c[c.length - 2].href);
  }

  // ------------------------------------------------------------------ frame
  // the navigation guide: the breadcrumb, the ladder of levels with the current one marked, and a
  // small map of the level above with the current block highlighted
  var LADDER = {
    flow: ["Overview", "Stage", "Group", "File", "Function", "Code"],
    build: ["Layers", "Layer", "File", "Function", "Code"]
  };
  function levelName(r) {
    if (r.t === "top") return "Overview";
    if (r.t === "layers") return "Layers";
    if (r.t === "layer") return "Layer";
    if (r.t === "concept") return r.id === SINGLE_ROOT ? "Overview" : (D.concepts[r.id].children.length ? "Stage" : "Group");
    if (r.t === "file") return "File";
    if (r.t === "symbol") return "Function";
    return "Code";
  }
  function viewKey(href) {
    var r = parse(href);
    if (r.t === "top") return "";
    if (r.t === "concept") return D.views["c/" + r.id] ? "c/" + r.id : null;
    if (r.t === "layers") return "L";
    if (r.t === "layer") return "l/" + r.id;
    if (r.t === "file") return D.views["f/" + r.path] ? "f/" + r.path : null;
    return null;
  }
  function renderCrumbs(c, r) {
    var html = '<div class="path">' + c.map(function (x, i) {
      var last = i === c.length - 1;
      return '<span class="lvl">' + esc(x.level) + "</span>" +
        (last ? '<span class="cur">' + esc(x.label) + "</span>" : '<a href="' + esc(x.href) + '">' + esc(x.label) + "</a>");
    }).join('<span class="sep">&rsaquo;</span>');
    html += c.length > 1 ? '<span class="up">Esc, zoom out or <a href="' + esc(c[c.length - 2].href) + '">up one level</a></span>' : "";
    html += "</div>";
    var here = levelName(r);
    html += '<div class="ladder" title="The levels of this view; the current one is marked">' + LADDER[modeOf(r)].map(function (n) {
      return '<span class="' + (n === here ? "on" : "") + '">' + esc(n) + "</span>";
    }).join('<i>&rsaquo;</i>') + "</div>";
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

  function buildOutline() {
    function fileLi(p) {
      var f = FILES[p];
      return '<li class="file"><a href="#f/' + esc(p) + '" data-o="f:' + esc(p) + '" title="' +
        esc(p + (f && f.plain ? ": " + firstSentence(f.plain) : "")) + '">' + esc(base(p)) + "</a></li>";
    }
    function conceptLi(id) {
      var c = D.concepts[id];
      var inner = c.children.map(conceptLi).join("") + c.members.map(fileLi).join("");
      var n = c.children.length + c.members.length;
      return '<li><details data-c="' + esc(id) + '"><summary><a href="#c/' + esc(id) + '" data-o="c:' + esc(id) +
        '" title="' + esc(firstSentence(c.plain)) + '">' + esc(c.title) + '</a> <span class="count">' + n +
        "</span></summary><ul>" + inner + "</ul></details></li>";
    }
    function layerLi(id) {
      var l = D.layers[id];
      return '<li><details data-l="' + esc(id) + '"><summary><a href="#l/' + esc(id) + '" data-o="l:' + esc(id) +
        '" title="' + esc(firstSentence(l.plain)) + '">' + esc(l.title) + '</a> <span class="count">' + l.members.length +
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
    h += c.plain ? "<p>" + esc(c.plain) + "</p>" : '<p class="muted">No explanation written yet.</p>';
    h += eqSection(c.math);
    var flowsIn = D.flows.filter(function (f) { return f.to === id; });
    var flowsOut = D.flows.filter(function (f) { return f.from === id; });
    if (flowsIn.length || flowsOut.length) {
      h += "<h3>What goes in and out</h3><ul class=\"plain\">";
      flowsIn.forEach(function (f) {
        h += '<li>from <a href="#c/' + esc(f.from) + '">' + esc(D.concepts[f.from].title) + '</a>: <span class="flowlab">' + esc(f.label) + "</span></li>";
      });
      flowsOut.forEach(function (f) {
        h += '<li>to <a href="#c/' + esc(f.to) + '">' + esc(D.concepts[f.to].title) + '</a>: <span class="flowlab">' + esc(f.label) + "</span></li>";
      });
      h += "</ul>";
    }
    if (c.children.length) {
      h += "<h3>Parts</h3><ul class=\"plain\">" + c.children.map(function (k) {
        var x = D.concepts[k];
        return '<li><a href="#c/' + esc(k) + '">' + esc(x.title) + "</a><br><span class=\"small muted\">" + esc(firstSentence(x.plain)) + "</span></li>";
      }).join("") + "</ul>";
    }
    if (c.members.length) {
      h += "<h3>Files</h3><ul class=\"plain\">" + c.members.map(function (p) {
        var f = FILES[p];
        return '<li><a href="#f/' + esc(p) + '">' + esc(p) + "</a>" + staleTag(f) + "<br><span class=\"small muted\">" +
          esc(firstSentence(f && f.plain)) + "</span></li>";
      }).join("") + "</ul>";
    }
    return h;
  }
  function topPanel() {
    var h = '<span class="level">overview</span><h2>' + esc(D.project.title) + "</h2>";
    h += D.project.plain ? "<p>" + esc(D.project.plain) + "</p>" : "";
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
    h += f.plain ? "<p>" + esc(f.plain) + staleTag(f) + "</p>" : '<p class="muted">No explanation written yet.</p>';
    if (f.unindexed) h += '<p class="small muted">Not indexed by Lantern (no symbols or call links); the text is the working copy at build time.</p>';
    var syms = SYMS_BY_FILE[f.i] || [];
    var labels = (f.math || []).slice();
    syms.forEach(function (s) { (s.m || []).forEach(function (l) { labels.push(l); }); });
    h += eqSection(labels, "The math in this file");
    var outline = syms.filter(function (s) { return s.o || s.p; });
    if (outline.length) {
      h += "<h3>What is defined here (" + outline.length + ")</h3><ul class=\"plain\">" + outline.map(function (s) {
        return '<li><a href="#s/' + s.id + '">' + esc(s.q) + '</a> <span class="tagx">' + esc(s.k.replace(/_/g, " ")) + "</span>" +
          staleTag(s) + (s.p ? '<br><span class="small muted">' + esc(firstSentence(s.p)) + "</span>" : "") + "</li>";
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
        '<br><span class="small muted">' + esc(firstSentence(l.plain)) + "</span></li>";
    }).join("") + "</ul>";
    return h + commitInfo();
  }
  function layerPanel(id) {
    var l = D.layers[id];
    var h = '<span class="level layer">layer</span><h2>' + esc(l.title) + "</h2>";
    if (l.analogy) h += '<div class="analogy">Think of it as: ' + esc(l.analogy) + "</div>";
    h += l.plain ? "<p>" + esc(l.plain) + "</p>" : '<p class="muted">No explanation written yet.</p>';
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
          esc(firstSentence(f && f.plain)) + "</span></li>";
      }).join("") + "</ul>";
    }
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
    var h = '<span class="level code">' + esc(s.k.replace(/_/g, " ")) + "</span><h2>" + esc(s.q) + "</h2>";
    h += '<p class="small">In <a href="#f/' + esc(f.path) + '">' + esc(f.path) + "</a>, lines " + s.l + "&ndash;" + s.e +
      (s.d ? "" : " (declaration only)") + "</p>";
    if (s.sig) h += '<p class="small"><code>' + esc(s.sig) + "</code></p>";
    h += s.p ? "<p>" + esc(s.p) + staleTag(s) + "</p>" : '<p class="muted">No explanation written for this symbol.</p>';
    h += eqSection(s.m);
    function list(title, arr) {
      if (!arr || !arr.length) return "";
      return "<h3>" + title + " (" + arr.length + ")</h3><ul class=\"plain\">" + arr.map(function (x) {
        var t = D.symbols[x[0]];
        if (!t) return "";
        return '<li><a href="#s/' + x[0] + '" title="' + esc(firstSentence(t.p) || D.files[t.f].path) + '">' + esc(t.q) + "</a>" +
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
  function diagram(view, hint) {
    if (!view) return "";
    var h = "";
    if (view.svg) {
      h += '<div class="dtools"><span class="muted">' + esc(hint) + "</span>" +
        (view.codelinks ? '<button type="button" data-code="1" title="' + (view.codelabel ? "Links that skip a layer, and the links of the tests and tools" :
          "Grey dashed lines: calls and references the indexer found between parts that also have a described flow") + '">' +
          (showCode ? "Hide " : "Show ") + (view.codelabel || "code links") + " (" + view.codelinks + ")</button>" : "") +
        '<button type="button" data-zoom="0.8" title="Zoom out (-); past the edge you go up one level">&minus;</button>' +
        '<button type="button" data-zoom="1.25" title="Zoom in (+); zooming into a box opens it">+</button>' +
        '<button type="button" data-fit="1">' + (fitMode ? "Actual size" : "Fit to width") + "</button></div>";
      h += '<div class="diagram' + (fitMode ? " fit" : "") + (showCode ? "" : " hidecode") + '"><div class="zoomer">' + view.svg + "</div></div>";
    } else {
      h += '<div class="nolay">Graphviz was not available when this page was built, so this level is a list. ' +
        "Install it (<code>brew install graphviz</code>) and build again to get the diagram.</div>";
      h += '<div class="cards" style="margin-top:10px">' + view.nodes.filter(function (n) { return n.style !== "stub"; }).map(function (n) {
        return '<a class="card" href="' + esc(n.href) + '"><b>' + esc(n.label) + '</b><span class="small muted">' + esc(n.sub || "") +
          "</span><br><span class=\"small\">" + esc(n.tip || "") + "</span></a>";
      }).join("") + "</div>";
    }
    if (view.hidden) h += '<p class="hint">' + view.hidden + " symbols without links or notes are left out of the diagram; the panel lists them all.</p>";
    var inner = view.links.filter(function (l) { return !l.stub; });
    var stubs = view.links.filter(function (l) { return l.stub; });
    if (inner.length || stubs.length) {
      h += '<details class="links"' + (view.svg ? "" : " open") + "><summary>Links at this level, as a list (" + (inner.length + stubs.length) + ")</summary><ul class=\"plain\">";
      inner.forEach(function (l) {
        h += '<li><a href="' + esc(nodeHref(l.from)) + '">' + esc(nodeTitle(l.from)) + "</a> &rarr; <a href=\"" + esc(nodeHref(l.to)) + '">' +
          esc(nodeTitle(l.to)) + "</a>: " + (l.flows.length ? '<span class="flowlab">' + esc(l.flows.join("; ")) + "</span> " : "") +
          (l.brk ? '<span class="brk">layer break</span> ' : "") + '<span class="muted small">' + esc(linkText(l)) + "</span></li>";
      });
      stubs.forEach(function (l) {
        var a = '<a href="' + esc(nodeHref(l.inner)) + '">' + esc(nodeTitle(l.inner)) + "</a>";
        var b = '<a href="' + esc(nodeHref(l.outer)) + '">' + esc(nodeTitle(l.outer)) + "</a> <span class=\"tagx\">elsewhere</span>";
        h += "<li>" + (l.stub === "out" ? a + " &rarr; " + b : b + " &rarr; " + a) + ": " +
          (l.flows.length ? '<span class="flowlab">' + esc(l.flows.join("; ")) + "</span> " : "") +
          (l.brk ? '<span class="brk">layer break</span> ' : "") + '<span class="muted small">' + esc(linkText(l)) + "</span></li>";
      });
      h += "</ul></details>";
    }
    return h;
  }
  var HINT = "Click a box, or zoom into it, to go in; zoom out to go up. Note-shaped boxes at the edges lead elsewhere.";
  var LHINT = "Click a band, or zoom into it, to open the layer. Red arrows go upward: layer breaks.";

  function renderLayers() {
    var h = '<div class="vh"><span class="level layer">layers</span><h1>How it is built</h1></div>';
    h += '<p class="lede">The code in layers, top to bottom: each layer may use the layers below it. ' +
      (D.layer_breaks.length ? '<span class="brk">' + D.layer_breaks.length + " layer break" + (D.layer_breaks.length > 1 ? "s" : "") +
        "</span> (a lower layer using a higher one) are drawn in red and listed on the right." : "No layer breaks: every layer uses only the layers below it.") + "</p>";
    $("view").innerHTML = h + diagram(D.views.L, LHINT);
    $("panel").innerHTML = layersPanel();
  }
  function renderLayer(id) {
    var l = D.layers[id];
    var h = '<div class="vh"><span class="level layer">layer</span><h1>' + esc(l.title) + "</h1></div>";
    if (l.analogy) h += '<p class="lede"><i>Think of it as: ' + esc(l.analogy) + "</i></p>";
    h += '<p class="lede">' + esc(firstSentence(l.plain, 400)) + "</p>";
    $("view").innerHTML = h + diagram(D.views["l/" + id], "Its files and their links. Layers above and below are the note-shaped boxes at the top and bottom; red arrows are layer breaks.");
    $("panel").innerHTML = layerPanel(id);
  }

  function renderTop() {
    var v = D.views[""];
    var h = '<div class="vh"><span class="level">overview</span><h1>' + esc(D.project.title) + "</h1></div>";
    h += '<p class="lede">' + esc(D.project.plain || "") + "</p>";
    $("view").innerHTML = h + diagram(v, HINT);
    $("panel").innerHTML = topPanel();
  }
  function renderConcept(id) {
    var c = D.concepts[id];
    var v = D.views["c/" + id];
    var lvl = id === SINGLE_ROOT ? "overview" : (c.children.length ? "concept" : "group of files");
    var h = '<div class="vh"><span class="level">' + lvl + "</span><h1>" + esc(c.title) + "</h1></div>";
    if (c.analogy) h += '<p class="lede"><i>Think of it as: ' + esc(c.analogy) + "</i></p>";
    h += '<p class="lede">' + esc(id === SINGLE_ROOT && D.project.plain ? D.project.plain : firstSentence(c.plain, 400)) + "</p>";
    $("view").innerHTML = h + diagram(v, HINT);
    $("panel").innerHTML = (id === SINGLE_ROOT ? topPanel() + "<hr>" : "") + conceptPanel(id);
  }
  function fileTabs(f, on) {
    var hasDiagram = !!D.views["f/" + f.path];
    return '<div class="tabs">' + (hasDiagram ? '<a href="#f/' + esc(f.path) + '"' + (on === "map" ? ' class="on"' : "") +
      ">What is in it, and its links</a>" : "") + '<a href="#code/' + esc(f.path) + '"' + (on === "code" ? ' class="on"' : "") +
      ">The code</a></div>";
  }
  function renderFile(f) {
    var v = D.views["f/" + f.path];
    if (!v) return renderCode(f, 0, null);
    var h = '<div class="vh"><span class="level file">file</span><h1>' + esc(f.path) + "</h1>" + staleTag(f) + "</div>";
    h += '<p class="lede">' + esc(firstSentence(f.plain, 400)) + "</p>" + fileTabs(f, "map");
    $("view").innerHTML = h + diagram(v, "Click a symbol to read its code. Note-shaped boxes lead to other files and concepts.");
    $("panel").innerHTML = filePanel(f);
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
          var tip = s.q + (s.p ? ": " + firstSentence(s.p) : "");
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
    var h = '<div class="vh"><span class="level code">code</span><h1>' + esc(f.path) + "</h1>" + staleTag(f) + "</div>";
    if (f.plain) h += '<p class="lede">' + esc(firstSentence(f.plain, 400)) + "</p>";
    h += fileTabs(f, "code");
    h += '<div class="codebar"><span class="muted">Commit ' + esc((D.project.commit || "").slice(0, 12)) +
      (f.unindexed ? ", working copy at build time (not indexed)" : ", as indexed") + "</span>" +
      '<a href="#" data-raw="1">' + (rawMode ? "Show the annotated code" : "Show the raw file") + "</a>" +
      '<a href="file://' + esc(D.project.root + "/" + f.path) + '" target="_blank">open the working copy</a></div>';
    if (f.text == null) {
      $("view").innerHTML = h + '<p class="nolay">The text of this file was not available at build time.</p>';
      return;
    }
    if (rawMode) {
      $("view").innerHTML = h + '<pre class="raw"></pre>';
      $("view").querySelector("pre.raw").textContent = f.text;
      return;
    }
    var lines = f.text.split("\n");
    if (lines.length > 1 && lines[lines.length - 1] === "") lines.pop();
    var occByLine = {};
    f.occ.forEach(function (o) { (occByLine[o[0]] = occByLine[o[0]] || []).push(o); });
    var notes = {};
    (SYMS_BY_FILE[f.i] || []).forEach(function (s) {
      if (s.p || (s.m && s.m.length)) (notes[s.l] = notes[s.l] || []).push(s);
    });
    var lang = langOf(f.path);
    var state = { block: false };
    var lo = sym ? sym.l : line, hi = sym ? sym.e : line;
    var rows = [];
    for (var k = 0; k < lines.length; k++) {
      var ln = k + 1;
      if (notes[ln]) {
        rows.push('<tr class="note"><td class="n"></td><td><div class="ann">' + notes[ln].map(function (s) {
          return '<b><a href="#s/' + s.id + '">' + esc(s.q) + "</a></b> " + esc(s.p || "") + staleTag(s) +
            (s.m || []).map(function (l) { return ' <span class="chip" data-eq="' + esc(l) + '" title="Show the equation">' + esc(l) + "</span>"; }).join("");
        }).join("<br>") + "</div></td></tr>");
      }
      var cls = ln === line && !sym ? "target" : (lo && ln >= lo && ln <= hi ? "hl" : "");
      rows.push('<tr id="L' + ln + '"' + (cls ? ' class="' + cls + '"' : "") + '><td class="n"><a href="#code/' + esc(f.path) + ":" + ln + '">' + ln +
        "</a></td><td>" + lineHtml(lines[k], lang, occByLine[ln], state) + "</td></tr>");
    }
    $("view").innerHTML = h + '<table class="code"><tbody>' + rows.join("") + "</tbody></table>";
    var target = lo && document.getElementById("L" + lo);
    if (target) {
      var prev = target.previousElementSibling;
      (prev && prev.className === "note" ? prev : target).scrollIntoView({ block: "start" });
      $("view").scrollTop -= 40;
    }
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
        (x.p ? '<span class="hp">' + esc(firstSentence(x.p, 140)) + "</span>" : "") + "</a>";
    }).join("") : '<div style="padding:8px" class="muted">Nothing found.</div>';
    box.hidden = false;
  }

  // ------------------------------------------------------------------ help
  function helpPanel() {
    var w = D.warnings || [];
    return '<span class="level">help</span><h2>How to read this page</h2>' +
      "<p>The page explains the code in levels, from the big picture down to single lines. Each level is one view; clicking something goes into it, and the view is replaced.</p>" +
      '<ul class="plain"><li><b>Overview</b>: what goes in, the main stages, what comes out.</li>' +
      "<li><b>Concepts</b>: each stage splits into smaller ideas, as many levels as the project needs.</li>" +
      "<li><b>Group of files</b>: the files that carry out one idea, and how they call each other.</li>" +
      "<li><b>File</b>: what is defined in it, and what it calls elsewhere.</li>" +
      "<li><b>Code</b>: the file as indexed, line by line, with plain notes above each definition.</li></ul>" +
      (HAS_LAYERS ? "<h3>Two views</h3><p><b>How it works</b> follows the work from what you give the program to what you get back: stages, then groups of files. " +
        "<b>How it is built</b> shows the same files as layers, from the programs you run at the top to the outside libraries at the bottom; a layer may use the layers below it. " +
        'Red arrows go upward (a lower layer using a higher one): these are <span class="brk">layer breaks</span>, listed in the panel. ' +
        "Both views lead to the same file pages, and a file's panel names its stage and its layer. The buttons at the top switch views; on a file page they keep the file.</p>" : "") +
      "<h3>Zoom</h3><p>Scroll, pinch or press <kbd>+</kbd> and <kbd>-</kbd> to zoom a diagram, and drag to move it. Zoom far into a box to open it; zoom far out to go up a level, where the box you came from is highlighted. " +
      "<kbd>0</kbd> resets. The bar under the title shows where you are: the path, the ladder of levels with the current one marked, and a small map of the level above with your place highlighted.</p>" +
      '<h3>In the diagrams</h3><p class="legend"><span><i class="sw" style="background:#eef4ff;border-color:#5b7bb0"></i>concept</span>' +
      '<span><i class="sw" style="background:#fffaf0;border-color:#b08a4a"></i>file</span>' +
      '<span><i class="sw" style="background:#f3faf3;border-color:#5d9b62"></i>function or type</span>' +
      '<span><i class="sw" style="background:#f6f7f9;border-style:dashed"></i>link to somewhere else</span></p>' +
      "<p>Solid blue arrows carry a plain description of what passes from one part to the next. Dashed grey arrows are code links found by the indexer; the number counts calls and other references.</p>" +
      "<h3>Finding your way</h3><p>The bar at the top shows where you are; the outline on the left shows every level with the current place highlighted. " +
      "<kbd>Esc</kbd> goes up one level, the browser's Back and Forward work, <kbd>/</kbd> jumps to search.</p>" +
      "<h3>Math</h3><p>Equations come from the notes that state the math the code implements. In the code, a comment like [IM label] is a link to its equation; " +
      "<i>open in the PDF</i> jumps to it in the notes.</p>" +
      '<p>Explanations marked <span class="stale">may be out of date</span> were written for an older version of the code.</p>' +
      commitInfo() + (w.length ? "<h3>Build notes (" + w.length + ')</h3><ul class="plain warns">' + w.map(function (x) { return "<li>" + esc(x) + "</li>"; }).join("") + "</ul>" : "");
  }

  // ------------------------------------------------------------------ zoom
  // Semantic zoom over the static diagrams: wheel, pinch and +/- scale the current SVG; zooming far
  // into a box opens it (the box grows to fill the view, then the next level fades in), and zooming
  // far out goes up one level, where the box you came from is highlighted. Nothing is laid out again.
  var Z = { s: 1, x: 0, y: 0, busy: false, drag: null, moved: false };
  var ENTER = 2.6, LEAVE = 0.55;
  var pendingEnter = null;
  function zoomBox() {
    var d = $("view").querySelector(".diagram");
    return d && d.querySelector(".zoomer") ? d : null;
  }
  function applyZoom(anim) {
    var d = zoomBox();
    if (!d) return;
    var z = d.querySelector(".zoomer");
    z.style.transition = anim ? "transform .28s ease-in, opacity .28s ease-in" : "none";
    z.style.transform = "translate(" + Z.x + "px," + Z.y + "px) scale(" + Z.s + ")";
    d.classList.toggle("zoomed", Z.s !== 1 || Z.x !== 0 || Z.y !== 0);
  }
  function resetZoom() { Z.s = 1; Z.x = 0; Z.y = 0; Z.busy = false; }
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
  // the zoomer's untransformed top-left corner on screen, and the visible part of the diagram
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
    if (!d) { if (f < 1) leaveUp(); return; }
    var F = frame(d);
    if (cx == null) { cx = F.cx; cy = F.cy; }
    var px = cx - F.ox, py = cy - F.oy;
    var ns = Math.max(0.3, Math.min(8, Z.s * f));
    Z.x = px - (px - Z.x) * ns / Z.s;
    Z.y = py - (py - Z.y) * ns / Z.s;
    Z.s = ns;
    applyZoom(false);
    if (Z.s >= ENTER) {
      var g = nodeAt(d, cx, cy);
      var href = g && hrefOf(g);
      if (href && href !== location.hash && href.charAt(0) === "#") dive(d, g, href);
    } else if (Z.s <= LEAVE) leaveUp();
  }
  function dive(d, g, href) {
    Z.busy = true;
    var F = frame(d), b = g.getBoundingClientRect();
    var k = Math.min(F.w / b.width, F.h / b.height) * 0.95;
    var lx = (b.left + b.width / 2 - F.ox - Z.x) / Z.s, ly = (b.top + b.height / 2 - F.oy - Z.y) / Z.s;
    Z.s *= k;
    Z.x = F.cx - F.ox - lx * Z.s;
    Z.y = F.cy - F.oy - ly * Z.s;
    g.classList.add("diving");
    d.classList.add("diving");
    applyZoom(true);
    setTimeout(function () { pendingEnter = "in"; go(href); }, 300);
  }
  function leaveUp() {
    var c = chain(parse(location.hash));
    if (c.length < 2) { resetZoom(); applyZoom(true); return; }
    Z.busy = true;
    var d = zoomBox();
    if (d) {
      var F = frame(d);
      var ns = 0.3;
      var lx = (F.cx - F.ox - Z.x) / Z.s, ly = (F.cy - F.oy - Z.y) / Z.s;
      Z.s = ns;
      Z.x = F.cx - F.ox - lx * ns;
      Z.y = F.cy - F.oy - ly * ns;
      d.querySelector(".zoomer").style.opacity = "0";
      applyZoom(true);
    } else $("view").classList.add("leaving");
    setTimeout(function () { $("view").classList.remove("leaving"); pendingEnter = "out"; go(c[c.length - 2].href); }, 260);
  }
  // after a render: play the entry animation, and highlight the box we came from
  function afterRender(prev) {
    resetZoom();
    var v = $("view");
    if (pendingEnter) {
      var cls = "enter-" + pendingEnter;
      v.classList.add(cls);
      setTimeout(function () { v.classList.remove(cls); }, 450);
      pendingEnter = null;
    }
    var d = zoomBox();
    if (d && prev) {
      var g = markNode(d, prev, "camefrom");
      if (g && g.scrollIntoView) g.scrollIntoView({ block: "nearest", inline: "nearest" });
    }
  }
  function initZoom() {
    var v = $("view");
    v.addEventListener("wheel", function (e) {
      if (!zoomBox() || !e.target.closest || !e.target.closest(".diagram")) return;
      e.preventDefault();
      var dy = e.deltaMode === 1 ? e.deltaY * 16 : e.deltaY;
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
      applyZoom(false);
    });
    window.addEventListener("mouseup", function () { Z.drag = null; });
    // a drag is not a click
    v.addEventListener("click", function (e) {
      if (Z.moved) { e.preventDefault(); e.stopPropagation(); Z.moved = false; }
    }, true);
  }

  // ------------------------------------------------------------------ main
  function render() {
    var r = parse(location.hash);
    var c = chain(r);
    if (HAS_LAYERS) MODE = modeOf(r);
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
    else if (r.t === "file") renderFile(FILES[r.path]);
    else if (r.t === "code") { renderCode(FILES[r.path], r.line, null); $("panel").innerHTML = filePanel(FILES[r.path]); }
    else if (r.t === "symbol") {
      var s = D.symbols[r.id];
      renderCode(D.files[s.f], 0, s);
      $("panel").innerHTML = symbolPanel(s);
    }
    var last = c[c.length - 1];
    document.title = (last ? last.label + " | " : "") + D.project.title + " | Lantern";
    var prev = lastHash;
    lastHash = location.hash || "#";
    afterRender(prev);
  }

  function init() {
    $("ptitle").textContent = D.project.title;
    $("commit").textContent = (D.project.commit || "").slice(0, 12) + (D.project.branch ? " on " + D.project.branch : "");
    $("commit").title = "Indexed " + D.project.indexed_at + " by " + D.project.indexer;
    if (HAS_LAYERS) $("modes").hidden = false;
    buildSearch();
    initZoom();
    window.addEventListener("hashchange", render);
    $("notes").addEventListener("change", function () {
      notesOn = this.checked;
      document.body.classList.toggle("bare", !notesOn);
    });
    $("help-btn").addEventListener("click", function () { $("panel").innerHTML = helpPanel(); $("panel").scrollTop = 0; });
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
        if (links[selHit]) { go(links[selHit].getAttribute("href")); $("hits").hidden = true; this.blur(); }
      } else if (e.key === "Escape") {
        this.value = ""; $("hits").hidden = true; this.blur(); e.stopPropagation();
      }
    });
    $("hits").addEventListener("click", function () { $("hits").hidden = true; });
    document.addEventListener("click", function (e) {
      var t = e.target;
      if (!$("hits").contains(t) && t !== $("q")) $("hits").hidden = true;
      var a = t.closest ? t.closest("[data-eq],[data-raw],[data-fit],[data-code],[data-close],[data-zoom],[data-mode]") : null;
      if (!a) return;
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
      if (a.hasAttribute("data-eq") && !a.classList.contains("eq")) { e.preventDefault(); showEquation(a.getAttribute("data-eq")); }
      else if (a.hasAttribute("data-raw")) { e.preventDefault(); rawMode = !rawMode; render(); }
      else if (a.hasAttribute("data-code")) { e.preventDefault(); showCode = !showCode; render(); }
      else if (a.hasAttribute("data-fit")) { e.preventDefault(); fitMode = !fitMode; render(); }
      else if (a.hasAttribute("data-close")) { e.preventDefault(); var x = $("panel").querySelector(".eqfocus"); if (x) x.parentNode.removeChild(x); }
    });
    document.addEventListener("keydown", function (e) {
      var inField = /^(INPUT|TEXTAREA)$/.test((document.activeElement || {}).tagName || "");
      if (e.key === "Escape" && !inField) { e.preventDefault(); up(); }
      else if ((e.key === "+" || e.key === "=") && !inField && !e.metaKey && !e.ctrlKey) { e.preventDefault(); zoomAt(null, null, 1.3); }
      else if ((e.key === "-" || e.key === "_") && !inField && !e.metaKey && !e.ctrlKey) { e.preventDefault(); zoomAt(null, null, 1 / 1.3); }
      else if (e.key === "0" && !inField && !e.metaKey && !e.ctrlKey) { e.preventDefault(); resetZoom(); applyZoom(true); }
      else if (e.key === "/" && !inField) { e.preventDefault(); $("q").focus(); $("q").select(); }
    });
    render();
  }
  init();
})();
