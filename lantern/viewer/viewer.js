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
  // the code comment that names the equation a line implements: [<tag> <label>] ([math] code_tag)
  var CODE_TAG = String(D.code_tag || "IM");
  function tagOf(label) { return "[" + CODE_TAG + " " + label + "]"; }
  function tagRe(escaped) {
    var t = (escaped ? esc(CODE_TAG) : CODE_TAG).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    return new RegExp("\\[" + t + " ([A-Za-z0-9_.:\\-]+)\\]", "g");
  }
  D.layers = D.layers || {};
  D.layer_order = D.layer_order || [];
  D.layer_breaks = D.layer_breaks || [];
  D.ext_use = D.ext_use || {};
  D.docs = D.docs || [];
  D.stats = D.stats || {};
  D.reviews = D.reviews || [];
  var DOCS_BY_PATH = {};
  D.docs.forEach(function (doc) { DOCS_BY_PATH[doc.path] = doc; });
  var HAS_LAYERS = D.layer_order.length > 0 && !!D.views.L;
  // which of the two views a file, code or symbol page belongs to: "flow" (Concepts, the
  // concepts and flows) or "build" (Architecture, the layers); set by the last concept or layer page
  var MODE = "flow";
  var outlineMode = null;
  var lastHash = null;
  var showCode = false;

  // preferences, kept in this browser
  var STORE = null;
  try { STORE = window.localStorage || null; } catch (e) { STORE = null; }
  function load(k, dflt) {
    try { var v = STORE && STORE.getItem("lantern." + k); return v ? JSON.parse(v) : dflt; } catch (e) { return dflt; }
  }
  function save(k, v) { try { if (STORE) STORE.setItem("lantern." + k, JSON.stringify(v)); } catch (e) { /* private mode */ } }
  var SET = load("prefs", {});
  [["notes", true], ["outline", true], ["log", true], ["imlabels", false], ["panel", true]].forEach(function (x) { if (typeof SET[x[0]] !== "boolean") SET[x[0]] = x[1]; });
  // two layouts over the same data and routes: "panes" (default: three panes) or "canvas"
  // (the diagram fills the window, the explanation opens in a right-side sheet)
  if (SET.layout !== "canvas") SET.layout = "panes";
  function savePrefs() { save("prefs", SET); }

  function $(id) { return document.getElementById(id); }
  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function base(p) { return p.split("/").pop(); }
  // the first sentence of t, whole (the page never cuts text with an ellipsis)
  function firstSentence(t) {
    t = String(t || "").replace(/\s+/g, " ").trim();
    var m = /^(.+?[.!?])(\s|$)/.exec(t);
    return m ? m[1] : t;
  }
  function staleTag(x) {
    return x && x.stale ? ' <span class="stale" title="The code changed after this explanation was written">may be out of date</span>' : "";
  }
  function shortName(q) {
    var s = String(q);
    var p = s.indexOf("::") >= 0 ? s.split("::") : (s.indexOf(".") >= 0 ? s.split(".") : [s]);
    return p[p.length - 1];
  }
  // the short name of a symbol; a test case keeps its whole name (it may contain "::")
  function sname(s) {
    if (s.tc) return s.q;
    var f = D.files && D.files[s.f];
    if (f && f.lang) {
      var qp = qualSplit(s.q, f.lang);
      return qp[1] || shortName(s.q);
    }
    return shortName(s.q);
  }
  function plural(n, w) { return n + " " + w + (n === 1 ? "" : "s"); }
  var raf = typeof window.requestAnimationFrame === "function" ? function (f) { return window.requestAnimationFrame(f); } : function (f) { return setTimeout(f, 16); };

  // ------------------------------------------------------------------ cross references
  // content text may mark references as [[name]] and quote names in backticks; the build resolves
  // them into D.xref
  var XREF = D.xref || {};
  function xlink(name, label, code) {
    var h = XREF[name];
    var inner = code ? "<code>" + esc(label) + "</code>" : esc(label);
    if (!h || h.indexOf("#d/") === 0) return inner;
    if (h.indexOf("#eq/") === 0) return '<a class="xr" href="#" data-eq="' + esc(h.slice(4)) + '">' + inner + "</a>";
    var k = hrefKey(h);
    if (!code && k && /^[cld]:/.test(k)) return mentionHtml(k, "block", label);
    return '<a class="xr' + (code ? " mx mc" : "") + '" href="' + esc(h) + '">' + inner + "</a>";
  }
  // a name of an item that has a page: a block (stage, group, layer, folder) as a link in the text
  // weight with a dot in its colour, or outlined (a setting); code (file, symbol) in the code style
  function mentionHtml(k, kind, text) {
    var h = keyHref(k);
    if (!h) return esc(text);
    if (kind === "code" || /^[fs]:/.test(k)) return '<a class="mx mc" href="' + esc(h) + '"><code>' + esc(text) + "</code></a>";
    var hu = hueOf(k);
    return '<a class="mx mb hu" href="' + esc(h) + '"' + (hu >= 0 ? ' style="' + huVars(hu) + '"' : "") + ">" + esc(text) + "</a>";
  }
  // gl: where glossary terms occur in t ([[offset, length, term id]], the first occurrence of each,
  // from the build); they get a faint dotted underline and explain themselves on hover
  function rich(t, gl) {
    var out = "", re = /\[\[([^\]]+)\]\]|`([^`\n]+)`|(?:^|[^\\])\$([^$\n]+)\$/g, i = 0, m;
    t = String(t || "");
    gl = (gl || []).filter(function (g) {
      var s = t.slice(g[0], g[0] + g[1]);
      return g[1] > 0 && s.length === g[1] && /^\w/.test(s) && !/\w/.test(t.charAt(g[0] - 1) || " ") &&
        (g[2].charAt(0) === "@" ? lkValid(g[2].slice(1)) : glossTerm(g[2]));
    });
    function plain(a, b) {
      var s = "", j = a;
      gl.forEach(function (g) {
        if (g[0] >= j && g[0] + g[1] <= b) {
          var x = g[0], y = g[0] + g[1];
          // a quoted name loses its quotes: the mention style marks it already
          var q = g[2].charAt(0) === "@" && x > j && /["“']/.test(t.charAt(x - 1)) && /["”']/.test(t.charAt(y)) && y < b;
          s += esc(t.slice(j, q ? x - 1 : x)) + (g[2].charAt(0) === "@" ? mentionHtml(g[2].slice(1), g[3], t.slice(x, y)) :
            '<span class="gl" data-lk="g:' + esc(g[2]) + '">' + esc(t.slice(x, y)) + "</span>");
          j = q ? y + 1 : y;
        }
      });
      return s + esc(t.slice(j, b));
    }
    while ((m = re.exec(t))) {
      var at = m.index + (m[3] != null && m[0].charAt(0) !== "$" ? 1 : 0);
      out += plain(i, at);
      if (m[1]) out += xlink(m[1].split("|")[0], m[1].split("|").pop(), false);
      else if (m[2]) out += xlink(m[2], m[2], true);
      else out += mathHtml(m[3]);
      i = m.index + m[0].length;
    }
    return out + plain(i, t.length);
  }
  // whitespace runs to one space, trimmed, with the glossary offsets moved to match
  function squash(t, gl) {
    t = String(t || "");
    var out = "", map = [], sp = false;
    for (var i = 0; i < t.length; i++) {
      map.push(out.length);
      if (/\s/.test(t[i])) { if (out.length && !sp) out += " "; sp = true; } else { out += t[i]; sp = false; }
    }
    map.push(out.length);
    if (out.charAt(out.length - 1) === " ") out = out.slice(0, -1);
    return { t: out, gl: (gl || []).map(function (g) { return [map[g[0]], map[Math.min(t.length, g[0] + g[1])] - map[g[0]]].concat(g.slice(2)); }) };
  }
  // where the first sentence of t ends (outside links and code), or -1
  function sentenceCut(t) {
    var depth = 0, tick = false;
    for (var i = 0; i < t.length - 1; i++) {
      var ch = t[i];
      if (ch === "`") tick = !tick;
      else if (!tick && t.substr(i, 2) === "[[") depth++;
      else if (!tick && t.substr(i, 2) === "]]" && depth) depth--;
      else if (!tick && !depth && /[.!?]/.test(ch) && t[i + 1] === " " && /[A-Z0-9(\[`"]/.test(t[i + 2] || "")) return i + 1;
    }
    return -1;
  }
  // t split after its first sentence, each part as HTML (rest is "" when there is one sentence)
  function richSplit(t, gl) {
    var q = squash(t, gl), cut = sentenceCut(q.t);
    if (cut < 0) return { first: rich(q.t, q.gl), rest: "" };
    return { first: rich(q.t.slice(0, cut), q.gl.filter(function (g) { return g[0] + g[1] <= cut; })),
      rest: rich(q.t.slice(cut + 1), q.gl.filter(function (g) { return g[0] > cut; }).map(function (g) { return [g[0] - cut - 1].concat(g.slice(1)); })) };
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
    var rawH = (h || "").replace(/^#/, "");
    var rm;
    if ((rm = /^trace\/(impact|path)\/(f|s)\/(.+)$/.exec(rawH))) {
      var decSeg = function (x) { try { return decodeURIComponent(x); } catch (e) { return x; } };
      if (rm[1] === "path") {
        var sp = rm[3].split("|");
        return { t: "trace", mode: "path", scope: rm[2] === "s" ? "symbol" : "file", src: decSeg(sp[0] || ""), dst: decSeg(sp.slice(1).join("|") || "") };
      }
      return { t: "trace", mode: "impact", scope: rm[2] === "s" ? "symbol" : "file", src: decSeg(rm[3]) };
    }
    h = rawH;
    try { h = decodeURIComponent(h); } catch (e) { /* keep it as it is */ }
    var m;
    if (!h || h === "/") return SINGLE_ROOT ? { t: "concept", id: SINGLE_ROOT } : { t: "top" };
    if ((m = /^c\/(.+)$/.exec(h)) && D.concepts[m[1]]) return { t: "concept", id: m[1] };
    if (h === "L" && HAS_LAYERS) return { t: "layers" };
    if ((m = /^L\/(layers|matrix|focus)(?:\/(.+))?$/.exec(h)) && HAS_LAYERS) return { t: "layers", av: m[1], fid: m[2] || "" };
    if (h === "I") return { t: "index" };
    if (h === "stats") return { t: "stats" };
    if (h === "docs") return { t: "docs" };
    if ((m = /^doc\/(.+)$/.exec(h)) && DOCS_BY_PATH[m[1]]) return { t: "doc", path: m[1] };
    if (h === "reviews") return { t: "reviews" };
    if (h === "diff") return { t: "diff" };
    if (h === "trace") return { t: "trace" };
    if (h === "tours") return { t: "tours" };
    if ((m = /^tour\/(.+)$/.exec(h))) return { t: "tours", startId: m[1] };
    if ((m = /^l\/(.+)$/.exec(h)) && D.layers[m[1]] && HAS_LAYERS) return { t: "layer", id: m[1] };
    if ((m = /^f\/(.+?):(\d+)$/.exec(h)) && FILES[m[1]]) return { t: "code", path: m[1], line: +m[2] };
    if ((m = /^f\/(.+)$/.exec(h)) && FILES[m[1]]) return { t: "file", path: m[1] };
    if ((m = /^code\/(.+?)(?::(\d+))?$/.exec(h)) && FILES[m[1]]) return { t: "code", path: m[1], line: +(m[2] || 0) };
    if ((m = /^raw\/(.+)$/.exec(h)) && FILES[m[1]]) return { t: "raw", path: m[1] };
    if ((m = /^s\/(\d+)(?:\?flow=1|\/flow)?$/.exec(h)) && D.symbols[m[1]]) return { t: "symbol", id: m[1], flow: /(?:[?&]flow=1|\/flow)$/.test(h) };
    if ((m = /^d\/(.*)$/.exec(h)) && folderFiles(m[1]).length) return { t: "folder", path: m[1].replace(/\/$/, "") };
    if ((m = /^eq\/(.+)$/.exec(h)) && D.math && D.math[m[1]]) return { t: "eq", id: m[1] };
    return { t: "missing", h: h };
  }
  function modeOf(r) {
    if (r.t === "layers" || r.t === "layer") return HAS_LAYERS ? "build" : "flow";
    if (r.t === "folder") return "files";
    if (r.t === "index") return "index";
    if (r.t === "stats") return "stats";
    if (r.t === "docs" || r.t === "doc") return "docs";
    if (r.t === "reviews") return "reviews";
    if (r.t === "diff") return "diff";
    if (r.t === "trace") return "trace";
    if (r.t === "tours") return "tours";
    if (r.t === "eq") return MODE;
    if (r.t === "top" || r.t === "concept" || r.t === "missing") return "flow";
    // a file, code or symbol page stays in the view it was opened from
    return MODE === "build" && !HAS_LAYERS ? "flow" : MODE;
  }
  // the folder boxes from the top down to folder d (a folder chain with one subfolder and no files is
  // one box, so only folders with a diagram count): [{label, href, level, dir}]
  function folderChain(d) {
    var out = [{ label: D.project.title, href: "#d/", level: "root", dir: "" }], acc = "", prev = "";
    String(d || "").split("/").filter(Boolean).forEach(function (p) {
      acc += (acc ? "/" : "") + p;
      if (!D.views["d/" + acc]) return;
      out.push({ label: acc.slice(prev ? prev.length + 1 : 0) + "/", href: "#d/" + acc, level: "folder", dir: acc });
      prev = acc;
    });
    return out;
  }
  function folderTitle(d) { var m = D.folders && D.folders[d || ""]; return m && m.title ? m.title : (d ? d + "/" : D.project.title); }
  // the chain of places from the top down to r: [{label, href, level}]
  function chain(r) {
    var out = [];
    var cid = null, file = null, sym = null;
    if (r.t === "concept") cid = r.id;
    if (r.t === "file" || r.t === "code" || r.t === "raw") { file = FILES[r.path]; cid = file.concept; }
    if (r.t === "symbol") { sym = D.symbols[r.id]; file = D.files[sym.f]; cid = file.concept; }
    if (r.t === "folder") return folderChain(r.path);
    if (r.t === "index") return [{ label: "Index", href: "#I", level: "index" }];
    if (r.t === "stats") return [{ label: "Statistics", href: "#stats", level: "stats" }];
    if (r.t === "docs") return [{ label: "Docs", href: "#docs", level: "docs" }];
    if (r.t === "doc") return [{ label: "Docs", href: "#docs", level: "docs" }, { label: DOCS_BY_PATH[r.path].title || r.path, href: "#doc/" + r.path, level: "doc" }];
    if (r.t === "reviews") return [{ label: "Reviews", href: "#reviews", level: "reviews" }];
    if (r.t === "diff") return [{ label: "Diff", href: "#diff", level: "diff" }];
    if (r.t === "trace") return [{ label: "Trace", href: "#trace", level: "trace" }];
    if (r.t === "tours") return [{ label: "Tours", href: "#tours", level: "tours" }];
    if (r.t === "eq") {
      var eqObj = D.math && D.math[r.id];
      var eqLbl = eqObj ? (eqObj.kind === "section" ? (eqObj.section || r.id) : eqName(eqObj.target || r.id)) : eqName(r.id);
      return [{ label: D.project.title, href: "#", level: "overview" }, { label: eqLbl, href: "#eq/" + r.id, level: "eq" }];
    }
    if (modeOf(r) === "files" && file) {
      out = folderChain(dirOf(file.path));
    } else if (modeOf(r) === "build") {
      out.push({ label: "Architecture", href: "#L", level: "layers" });
      var lid = r.t === "layer" ? r.id : (file ? file.layer : null);
      if (lid && D.layers[lid]) out.push({ label: D.layers[lid].title, href: "#l/" + lid, level: "layer", lid: lid });
    } else {
      if (!SINGLE_ROOT || r.t === "missing") out.push({ label: D.project.title, href: "#", level: "overview" });
      conceptPath(cid).forEach(function (c, i) {
        out.push({ label: D.concepts[c].title, href: "#c/" + c, level: i === 0 && SINGLE_ROOT ? "overview" : "concept", id: c });
      });
    }
    if (file) out.push({ label: base(file.path), href: "#f/" + file.path, level: "file", path: file.path });
    if (sym) out.push({ label: sname(sym), href: "#s/" + sym.id, level: "function", sym: sym.id });
    if (r.t === "missing") out.push({ label: noLayers(r) ? "No layers" : "Not found", href: "#", level: "missing" });
    return out;
  }
  function go(h) { if (location.hash !== h) location.hash = h; else render(); }
  function up() {
    if (isCanvas()) { cvLeave(); return; }
    var c = chain(parse(location.hash));
    if (c.length > 1) go(c[c.length - 2].href);
  }

  // ------------------------------------------------------------------ where things live
  function folderFiles(dir) {
    dir = String(dir || "").replace(/\/$/, "");
    return D.files.filter(function (f) { return !dir || f.path.indexOf(dir + "/") === 0; });
  }
  function dirOf(p) { var i = p.lastIndexOf("/"); return i < 0 ? "" : p.slice(0, i); }
  function lineCount(f) { return f.text != null ? (f.text.match(/\n/g) || []).length + (/\n$/.test(f.text) ? 0 : 1) : (f.lines || 0); }
  // a path with each folder part linking to its folder page, the last part as given
  function pathLinks(p, last) {
    var parts = p.split("/"), name = parts.pop(), acc = "", h = "";
    parts.forEach(function (x) { acc += (acc ? "/" : "") + x; h += '<a class="locd" href="#d/' + esc(acc) + '">' + esc(x) + "/</a>"; });
    return h + (last != null ? last : esc(name));
  }
  function copyBtn(text) {
    return '<button type="button" class="copyp" data-copy="' + esc(text) + '" title="Copy the path" aria-label="Copy the path">' +
      '<svg width="12" height="12" viewBox="0 0 12 12" aria-hidden="true"><rect x="3.5" y="3.5" width="7" height="7" rx="1.2" fill="none" stroke="currentColor"/><path d="M8.5 2.5v-1h-7v7h1" fill="none" stroke="currentColor"/></svg></button>';
  }
  function filesOfConcept(id) {
    var c = D.concepts[id], out = c.members.slice();
    c.children.forEach(function (k) { out = out.concat(filesOfConcept(k)); });
    return out;
  }
  // the folders a set of files sits in, as links, most files first (capped to top 3 with expandable toggle)
  function foldersLine(paths) {
    var n = {}, total = 0;
    paths.forEach(function (p) { if (FILES[p]) { var d = dirOf(p) || "."; n[d] = (n[d] || 0) + 1; total++; } });
    var ds = Object.keys(n).sort(function (a, b) { return n[b] - n[a] || (a < b ? -1 : 1); });
    if (!ds.length) return "";
    function fmt(d) {
      return (d === "." ? "the top folder" : '<a class="locd" href="#d/' + esc(d) + '">' + esc(d) + "/</a>") + ' <span class="locn">(' + plural(n[d], "file") + ")</span>";
    }
    var CAP = 3;
    if (ds.length <= CAP) return "In " + ds.map(fmt).join(", ");
    var restN = ds.length - CAP;
    return "In " + ds.slice(0, CAP).map(fmt).join(", ") +
      '<span class="locrest" hidden>, ' + ds.slice(CAP).map(fmt).join(", ") + "</span> " +
      '<button type="button" class="locmore" data-locmore="1" data-more-label="+' + restN + " more " + (restN === 1 ? "folder" : "folders") + " (" + plural(total, "file") + ')" aria-expanded="false">+' + restN + " more " + (restN === 1 ? "folder" : "folders") + " (" + plural(total, "file") + ")</button>";
  }
  // one quiet line under the title: where the item lives
  function locLine(r) {
    var h = "", copy = "";
    if (r.t === "file" || r.t === "code" || r.t === "raw") {
      var f = FILES[r.path];
      h = pathLinks(f.path) + ' <span class="locn">' + plural(lineCount(f), "line") + "</span>";
      copy = f.path;
    } else if (r.t === "symbol") {
      var s = D.symbols[r.id], sf = D.files[s.f];
      h = pathLinks(sf.path, '<a href="#f/' + esc(sf.path) + '">' + esc(base(sf.path)) + "</a>") + ', <a href="#code/' + esc(sf.path) + ":" + s.l + '">lines ' + s.l + " to " + Math.max(s.l, s.e) + "</a>";
      copy = sf.path + ":" + s.l;
    } else if (r.t === "concept") h = foldersLine(filesOfConcept(r.id));
    else if (r.t === "layer") h = foldersLine(D.layers[r.id].members);
    else if (r.t === "folder") { var ff = folderFiles(r.path); h = pathLinks(r.path + "/x", "") + ' <span class="locn">' + plural(ff.length, "file") + "</span>"; copy = r.path + "/"; }
    if (!h) return "";
    return '<p class="loc">' + h + (copy ? copyBtn(copy) : "") + "</p>";
  }
  // the Files view: interactive nested file-tree browser by default, with optional folder Diagram toggle
  var FTREE = { mode: "tree", open: {} };
  function buildFileTree(rootPath) {
    var pre = rootPath ? rootPath + "/" : "";
    var files = folderFiles(rootPath).slice().sort(function (a, b) { return a.path < b.path ? -1 : a.path > b.path ? 1 : 0; });
    var root = { path: rootPath, name: rootPath ? base(rootPath) : D.project.title, dirs: {}, dirOrder: [], files: [], total: 0 };
    files.forEach(function (f) {
      var rel = pre ? f.path.slice(pre.length) : f.path;
      var parts = rel.split("/"), cur = root, acc = rootPath;
      cur.total++;
      for (var i = 0; i < parts.length - 1; i++) {
        var seg = parts[i];
        acc = acc ? acc + "/" + seg : seg;
        if (!cur.dirs[seg]) {
          cur.dirs[seg] = { path: acc, name: seg, dirs: {}, dirOrder: [], files: [], total: 0 };
          cur.dirOrder.push(seg);
        }
        cur = cur.dirs[seg];
        cur.total++;
      }
      cur.files.push(f);
    });
    // Compact empty single-child directory chains (e.g. include/ -> include/pkg/) so more of the real tree shows at once
    function compact(node, isRoot) {
      node.dirOrder.sort();
      node.dirOrder.forEach(function (k) { compact(node.dirs[k], false); });
      if (!isRoot && !node.files.length && node.dirOrder.length === 1) {
        var child = node.dirs[node.dirOrder[0]];
        node.name = node.name + "/" + child.name;
        node.path = child.path;
        node.dirs = child.dirs;
        node.dirOrder = child.dirOrder;
        node.files = child.files;
      }
    }
    compact(root, true);
    return root;
  }
  function renderFolderTree(path, v) {
    var tree = buildFileTree(path);
    var totalDirs = 0;
    (function countD(nd) {
      nd.dirOrder.forEach(function (k) { totalDirs++; countD(nd.dirs[k]); });
    })(tree);
    // Open depth 0 and depth 1 by default (or depth 0 + small subdirs on huge repos) so more of the tree is visible
    var autoDepth = totalDirs <= 45 ? 2 : 1;
    function isOpen(nd, depth) {
      if (FTREE.open[nd.path] != null) return !!FTREE.open[nd.path];
      return depth < autoDepth;
    }
    function nodeHtml(nd, depth) {
      var out = "";
      nd.dirOrder.forEach(function (k) {
        var ch = nd.dirs[k];
        var open = isOpen(ch, depth);
        var meta = (D.folders && D.folders[ch.path]) || {};
        var sum = meta.summary || meta.title || "";
        var search = (ch.path + " " + sum).toLowerCase();
        out += '<div class="ft-branch' + (open ? " open" : "") + '" data-ftpath="' + esc(ch.path) + '" data-ftdepth="' + depth + '" data-ftsearch="' + esc(search) + '">' +
          '<div class="ft-dir" data-rvt="folder:' + esc(ch.path) + '" style="padding-left:' + (depth * 18 + 6) + 'px">' +
          '<button type="button" class="ft-tog" data-ftdir="' + esc(ch.path) + '" aria-expanded="' + (open ? "true" : "false") + '" aria-label="Toggle folder">' + (open ? "&#9662;" : "&#9656;") + "</button>" +
          '<span class="ft-ico" aria-hidden="true">&#128193;</span>' +
          '<a class="ft-dname" href="#d/' + esc(ch.path) + '" data-rvt="folder:' + esc(ch.path) + '">' + esc(ch.name) + "/</a>" +
          (sum ? '<span class="ft-sum muted">' + esc(firstLine(sum, 96)) + "</span>" : "") +
          '<span class="ft-cnt muted">' + plural(ch.total, "file") + "</span></div>" +
          '<div class="ft-kids"' + (open ? "" : " hidden") + ">" + nodeHtml(ch, depth + 1) + "</div></div>";
      });
      nd.files.forEach(function (f) {
        var desc = firstLine(f.plain, 110);
        var lc = lineCount(f);
        var stg = f.concept && D.concepts[f.concept] ? D.concepts[f.concept].title : "";
        var search = (f.path + " " + desc + " " + stg).toLowerCase();
        out += '<a class="ft-file" href="#f/' + esc(f.path) + '" data-rvt="file:' + esc(f.path) + '" data-ftsearch="' + esc(search) + '" style="padding-left:' + (depth * 18 + 26) + 'px">' +
          '<span class="ft-fname">' + esc(base(f.path)) + staleTag(f) + "</span>" +
          (desc ? '<span class="ft-fdesc muted">' + esc(desc) + "</span>" : "") +
          '<span class="ft-fmeta muted">' + (stg ? '<span class="ft-pill">' + esc(stg) + "</span>" : "") + (lc ? '<span class="ft-ln">' + lc + " L</span>" : "") + "</span></a>";
      });
      return out;
    }
    var hasDiag = !!(v && v.svg);
    var bar = '<div class="fbar ft-bar">' +
      '<span class="fcount" id="ft-count">' + (totalDirs ? plural(totalDirs, "folder") + ", " : "") + plural(tree.total, "file") + "</span>" +
      '<input type="search" class="ffilter" id="ft-filter" placeholder="Filter files and folders..." aria-label="Filter files and folders">' +
      (totalDirs ? '<button type="button" class="ft-btn" id="ft-expall">Expand all</button><button type="button" class="ft-btn" id="ft-colall">Collapse all</button>' : "") +
      (hasDiag ? '<div class="seg fviews" role="group" aria-label="Folder view"><button type="button" data-ftmode="tree" aria-pressed="true">Tree</button><button type="button" data-ftmode="diagram" aria-pressed="false">Diagram</button></div>' : "") +
      "</div>";
    return bar + '<div class="ftree" id="ftree">' + (nodeHtml(tree, 0) || '<p class="muted small">No files in this folder.</p>') + "</div>";
  }
  function hookFileTree(rootPath) {
    var box = $("ftree");
    if (!box) return;
    var inp = $("ft-filter"), cnt = $("ft-count"), exp = $("ft-expall"), col = $("ft-colall");
    function setBranch(br, open) {
      var p = br.getAttribute("data-ftpath");
      if (p) FTREE.open[p] = open;
      br.classList.toggle("open", open);
      var k = br.querySelector(":scope > .ft-kids");
      if (k) k.hidden = !open;
      var btn = br.querySelector(":scope > .ft-dir > .ft-tog");
      if (btn) { btn.setAttribute("aria-expanded", open ? "true" : "false"); btn.innerHTML = open ? "&#9662;" : "&#9656;"; }
    }
    box.addEventListener("click", function (e) {
      var tog = e.target.closest && e.target.closest("[data-ftdir]");
      if (tog) {
        e.preventDefault();
        var br = tog.closest(".ft-branch");
        if (br) setBranch(br, !br.classList.contains("open"));
        return;
      }
      var dirRow = e.target.closest && e.target.closest(".ft-dir");
      if (dirRow && !e.target.closest("a")) {
        var br2 = dirRow.closest(".ft-branch");
        if (br2) setBranch(br2, !br2.classList.contains("open"));
      }
    });
    if (exp) exp.onclick = function () {
      Array.prototype.forEach.call(box.querySelectorAll(".ft-branch"), function (br) { setBranch(br, true); });
    };
    if (col) col.onclick = function () {
      Array.prototype.forEach.call(box.querySelectorAll(".ft-branch"), function (br) { setBranch(br, false); });
    };
    if (inp) inp.addEventListener("input", function () {
      var q = inp.value.trim().toLowerCase();
      var files = box.querySelectorAll(".ft-file"), branches = box.querySelectorAll(".ft-branch");
      if (!q) {
        Array.prototype.forEach.call(files, function (f) { f.hidden = false; });
        Array.prototype.forEach.call(branches, function (br) {
          br.hidden = false;
          var p = br.getAttribute("data-ftpath"), d = +(br.getAttribute("data-ftdepth") || 0);
          var open = FTREE.open[p] != null ? !!FTREE.open[p] : d < (branches.length <= 45 ? 2 : 1);
          br.classList.toggle("open", open);
          var k = br.querySelector(":scope > .ft-kids");
          if (k) k.hidden = !open;
          var btn = br.querySelector(":scope > .ft-dir > .ft-tog");
          if (btn) { btn.setAttribute("aria-expanded", open ? "true" : "false"); btn.innerHTML = open ? "&#9662;" : "&#9656;"; }
        });
        if (cnt) cnt.textContent = (branches.length ? plural(branches.length, "folder") + ", " : "") + plural(files.length, "file");
        return;
      }
      var shownF = 0;
      Array.prototype.forEach.call(files, function (f) {
        var ok = (f.getAttribute("data-ftsearch") || "").indexOf(q) >= 0;
        f.hidden = !ok;
        if (ok) shownF++;
      });
      // Bottom-up branch visibility: show any folder matching query or containing a visible file/subfolder
      var arr = Array.prototype.slice.call(branches).reverse(), shownD = 0;
      arr.forEach(function (br) {
        var selfOk = (br.getAttribute("data-ftsearch") || "").indexOf(q) >= 0;
        var hasVis = !!br.querySelector(".ft-file:not([hidden]), .ft-branch:not([hidden])");
        if (selfOk && !hasVis) {
          Array.prototype.forEach.call(br.querySelectorAll(".ft-file"), function (f) { if (f.hidden) { f.hidden = false; shownF++; } });
          hasVis = true;
        }
        br.hidden = !(selfOk || hasVis);
        if (!br.hidden) {
          shownD++;
          br.classList.add("open");
          var k = br.querySelector(":scope > .ft-kids");
          if (k) k.hidden = false;
          var btn = br.querySelector(":scope > .ft-dir > .ft-tog");
          if (btn) { btn.setAttribute("aria-expanded", "true"); btn.innerHTML = "&#9662;"; }
        }
      });
      if (cnt) cnt.textContent = plural(shownF, "matching file") + (shownD ? " in " + plural(shownD, "folder") : "");
    });
  }
  function renderFolder(path) {
    var v = D.views["d/" + path], meta = (D.folders && D.folders[path]) || {};
    var lvl = path ? "Folder" : "Root";
    var title = path ? path + "/" : D.project.title;
    var loc = path ? locLine({ t: "folder", path: path }) : "";
    var text = meta.description || meta.summary || (path ? "" : D.project.plain);
    var extra = meta.title && path ? '<span class="hsub">' + esc(meta.title) + "</span>" : "";
    var body = lede(text, null) + loc;
    var h = levelHead(lvl, title, "file", extra, body);
    if (FTREE.mode === "diagram" && v && v.svg) {
      var sw = '<div class="fbar ft-bar"><span class="fcount muted">Folder dependency diagram</span>' +
        '<div class="seg fviews" role="group" aria-label="Folder view"><button type="button" data-ftmode="tree" aria-pressed="false">Tree</button><button type="button" data-ftmode="diagram" aria-pressed="true">Diagram</button></div></div>';
      if (isCanvas()) cvShow(lvl, "file", title, body + sw, v);
      else showView(h + sw + diagram(v, HINT), v);
    } else {
      showView(h + renderFolderTree(path, v), null);
      hookFileTree(path);
    }
    setPanel("#d/" + path, folderPanel(path));
  }
  function folderPanel(path) {
    var pre = path ? path + "/" : "", meta = (D.folders && D.folders[path]) || {}, v = D.views["d/" + path];
    var h = meta.summary ? "<p>" + esc(meta.summary) + "</p>" : "";
    var subs = v ? v.nodes.filter(function (n) { return /^#d\//.test(n.href); }) : [];
    var here = D.files.filter(function (f) { return dirOf(f.path) === path; });
    if (subs.length) h += "<h3>Folders (" + subs.length + ")</h3><ul class=\"plain\">" + subs.map(function (n) {
      var d = n.href.slice(3), m = (D.folders && D.folders[d]) || {};
      return '<li><a href="#d/' + esc(d) + '">' + esc(d.slice(pre.length)) + "/</a>" + (m.title ? " " + esc(m.title) : "") +
        (m.summary ? '<span class="ann"><br><span class="small muted">' + esc(m.summary) + "</span></span>" : "") + "</li>";
    }).join("") + "</ul>";
    if (here.length) h += "<h3>Files (" + here.length + ")</h3><ul class=\"plain\">" + here.map(function (f) {
      return '<li><a href="#f/' + esc(f.path) + '">' + esc(base(f.path)) + "</a>" + (f.plain ? '<span class="ann"><br><span class="small muted">' + esc(firstLine(f.plain)) + "</span></span>" : "") + "</li>";
    }).join("") + "</ul>";
    return h;
  }

  // ------------------------------------------------------------------ index
  // every described item in one list: search, filter by kind, stage, layer and folder, sort by name or
  // path; the list draws only the rows in view, so it stays quick with tens of thousands of rows
  var IX = { all: null, rows: [], kind: "all", stage: "", layer: "", folder: "", sort: "name", q: "", h: null, top: null, colW: 0 };
  var IX_KINDS = [["all", "Everything"], ["file", "Files"], ["folder", "Folders"], ["function", "Functions"], ["class", "Classes and types"],
    ["test", "Tests"], ["eq", "Equations"], ["term", "Glossary terms"], ["concept", "Stages and groups"], ["layer", "Layers"], ["other", "Other code"]];
  // where the own name of a qualified name starts: after the last "::" outside template brackets, -1 when there is none
  // Where the own name starts in a qualified name: after the last scope separator outside brackets,
  // "::" in C and C++, "." in Python (lang is the file's language); -1 when there is none
  function qualSplit(q, lang) {
    var dot = lang === "python" || lang === "typescript" || lang === "javascript" || lang === "go" || lang === "java" || lang === "swift" || lang === "toml" || lang === "json" || lang === "yaml", depth = 0, at = -1;
    for (var i = 0; i < q.length; i++) {
      var c = q.charAt(i);
      if (c === "<" || c === "(" || c === "[") depth++;
      else if ((c === ">" || c === ")" || c === "]") && depth > 0) depth--;
      else if (depth === 0 && dot && c === ".") at = i + 1;
      else if (depth === 0 && !dot && c === ":" && q.charAt(i + 1) === ":") { at = i + 2; i++; }
    }
    return at;
  }
  function stageOf(cid) {
    var p = cid ? conceptPath(cid) : [];
    if (SINGLE_ROOT && p[0] === SINGLE_ROOT) p = p.slice(1);
    if (p.length > 1 && isProgram(p[0])) p = p.slice(1);
    return p[0] || "";
  }
  function ixBuild() {
    if (IX.all) return IX.all;
    var out = [];
    function add(r) { r.hay = (r.n + " " + r.loc + " " + r.txt).toLowerCase(); out.push(r); }
    D.files.forEach(function (f) {
      if (!f.plain) return;
      add({ n: base(f.path), kind: "file", kl: "File", loc: f.path, txt: firstSentence(flat(f.plain)), key: "f:" + f.path, stage: stageOf(f.concept), layer: f.layer || "", folder: dirOf(f.path), path: f.path });
    });
    Object.keys(D.folders || {}).forEach(function (d) {
      var m = D.folders[d];
      if (!m.summary && !m.description) return;
      add({ n: (d || ".") + "/", kind: "folder", kl: "Folder", loc: m.title || "", txt: firstSentence(m.summary || m.description), key: "d:" + d, stage: "", layer: "", folder: d, path: d + "/" });
    });
    var FN = { "function": 1, method: 1, constructor: 1, destructor: 1, function_template: 1, macro: 1 };
    var CL = { "class": 1, struct: 1, "enum": 1, trait: 1, class_template: 1, type_alias: 1, namespace: 1, namespace_alias: 1 };
    Object.keys(D.symbols).forEach(function (id) {
      var s = D.symbols[id];
      if (!s.p) return;
      var f = D.files[s.f];
      var kind = s.tc ? "test" : FN[s.k] ? "function" : CL[s.k] ? "class" : "other";
      var sp0 = s.tc ? -1 : qualSplit(s.q, f.lang);
      add({ n: s.q, own: sp0 < 0 ? s.q : s.q.slice(sp0), pre: sp0 < 0 ? "" : s.q.slice(0, sp0), kind: kind, kl: s.tc ? "Test" : kindName(s), loc: f.path + ":" + s.l, txt: firstSentence(flat(s.p)), key: "s:" + id,
        stage: stageOf(f.concept), layer: f.layer || "", folder: dirOf(f.path), path: f.path + ":" + ("00000" + s.l).slice(-6) });
    });
    Object.keys(D.math || {}).forEach(function (l) {
      var e = D.math[l];
      if (!e || e.missing || e.kind !== "equation") return;
      add({ n: eqName(l), kind: "eq", kl: "Equation", loc: tagOf(l), txt: "In the notes: " + (e.section || e.tex_file || l) + ".", key: "eq:" + l, stage: "", layer: "", folder: "", path: "~" + l });
    });
    Object.keys(D.glossary || {}).forEach(function (id) {
      var gx = D.glossary[id];
      add({ n: gx.t, kind: "term", kl: "Term", loc: "glossary", txt: firstSentence(flat(gx.p)), key: "g:" + id, stage: "", layer: "", folder: "", path: "~~" + gx.t });
    });
    Object.keys(D.concepts).forEach(function (id) {
      var c = D.concepts[id];
      if (!c.plain) return;
      add({ n: c.title, kind: "concept", kl: conceptLevel(id), loc: conceptPath(id).map(function (x) { return D.concepts[x].title; }).slice(0, -1).join(" > ") || "top", txt: firstSentence(flat(c.plain)), key: "c:" + id, stage: stageOf(id), layer: "", folder: "", path: "~c" + id });
    });
    (D.layer_order || []).forEach(function (id) {
      var l = D.layers[id];
      if (!l || !l.plain) return;
      add({ n: l.title, kind: "layer", kl: "Layer", loc: "architecture", txt: firstSentence(flat(l.plain)), key: "l:" + id, stage: "", layer: id, folder: "", path: "~l" + id });
    });
    IX.all = out;
    return out;
  }
  function ixKinds() {
    var all = ixBuild(), n = {};
    all.forEach(function (r) { n[r.kind] = (n[r.kind] || 0) + 1; });
    return IX_KINDS.filter(function (k) { return k[0] === "all" || n[k[0]]; }).map(function (k) { return { id: k[0], label: k[1], n: k[0] === "all" ? all.length : n[k[0]] }; });
  }
  function ixFilter() {
    var q = IX.q.toLowerCase().trim().split(/\s+/).filter(Boolean);
    var rows = ixBuild().filter(function (r) {
      if (IX.kind !== "all" && r.kind !== IX.kind) return false;
      if (IX.stage && r.stage !== IX.stage) return false;
      if (IX.layer && r.layer !== IX.layer) return false;
      if (IX.folder && r.folder !== IX.folder && r.folder.indexOf(IX.folder + "/") !== 0) return false;
      for (var i = 0; i < q.length; i++) if (r.hay.indexOf(q[i]) < 0) return false;
      return true;
    });
    // by name: the item's own name (a function's name without its namespace or class), then the full name
    var by = IX.sort === "path" ? "path" : "own";
    rows.forEach(function (r) { r.sk = (by === "path" ? r.path : (r.own || r.n)).toLowerCase(); });
    rows.sort(function (a, b) { return a.sk < b.sk ? -1 : a.sk > b.sk ? 1 : a.n < b.n ? -1 : a.n > b.n ? 1 : 0; });
    IX.rows = rows;
    IX.h = null;
  }
  var IXM = null;
  function ixMeasure(s, px, bold) {
    if (!IXM) {
      try { IXM = document.createElement("canvas").getContext("2d"); } catch (e) { IXM = null; }
      IXM = IXM && IXM.measureText ? { c: IXM, fam: (window.getComputedStyle ? window.getComputedStyle(document.body).fontFamily : "") || "system-ui, sans-serif", f: "" } : { c: null };
    }
    if (!IXM.c) return s.length * px * 0.56;
    var f = (bold ? "600 " : "") + px + "px " + IXM.fam;
    if (IXM.f !== f) { IXM.c.font = f; IXM.f = f; }
    return IXM.c.measureText(s).width;
  }
  // row heights from the text widths: a head line (name, kind, place; it wraps when long) and the
  // sentence, both wrapped at the list's width
  function ixHeights(w) {
    var rows = IX.rows, n = rows.length, top = new Float64Array(n + 1), tw = Math.max(120, w - 32);
    for (var i = 0; i < n; i++) {
      var r = rows[i];
      var head = ixMeasure(r.n, 14 * TS, true) + ixMeasure(r.kl, 11 * TS) + 24 + ixMeasure(r.loc, 12 * TS) + 12;
      var hl = Math.max(1, Math.ceil(head / tw));
      var tl = r.txt ? Math.max(1, Math.ceil((ixMeasure(r.txt, 13 * TS) + 8) / tw)) : 0;
      top[i + 1] = top[i] + 16 + (hl * 20 + tl * 19) * TS;
    }
    IX.top = top;
    IX.colW = w;
    IX.ts = TS;
  }
  function ixDraw() {
    var box = $("ixlist");
    if (!box || !box.querySelector) return;
    var w = box.clientWidth || 600;
    if (!IX.top || Math.abs(IX.colW - w) > 1 || IX.ts !== TS || IX.top.length !== IX.rows.length + 1) ixHeights(w);
    var top = IX.top, n = IX.rows.length, sp = box.querySelector(".ixsp");
    sp.style.height = top[n] + "px";
    var y0 = box.scrollTop - 300, y1 = box.scrollTop + (box.clientHeight || 600) + 300;
    var lo = 0, hi = n;
    while (lo < hi) { var mid = (lo + hi) >> 1; if (top[mid + 1] < y0) lo = mid + 1; else hi = mid; }
    var h = "";
    for (var i = lo; i < n && top[i] < y1; i++) {
      var r = IX.rows[i];
      h += '<div class="ixr" data-ixk="' + esc(r.key) + '" style="top:' + top[i] + "px;height:" + (top[i + 1] - top[i]) + 'px"><div class="ixh"><span class="ixn' +
        (r.kind === "function" || r.kind === "class" || r.kind === "other" || r.kind === "test" || r.kind === "file" || r.kind === "folder" ? " mono" : "") + '">' + (r.pre ? '<span class="ixpre">' + esc(r.pre) + "</span>" + esc(r.own) : esc(r.n)) +
        '</span><span class="ixk">' + esc(r.kl) + '</span><span class="ixl">' + esc(r.loc) + "</span></div>" + (r.txt ? '<div class="ixt">' + esc(r.txt) + "</div>" : "") + "</div>";
    }
    var rowsEl = box.querySelector(".ixrows");
    rowsEl.innerHTML = h;
    var c = $("ixcount");
    if (c) c.textContent = plural(n, "item") + (n === IX.all.length ? "" : " of " + IX.all.length);
  }
  function ixRefresh() { ixFilter(); var b = $("ixlist"); if (b) b.scrollTop = 0; ixDraw(); }
  function ixOptions(list, cur, none) {
    return '<option value="">' + esc(none) + "</option>" + list.map(function (x) {
      return '<option value="' + esc(x[0]) + '"' + (x[0] === cur ? " selected" : "") + ">" + esc(x[1]) + "</option>";
    }).join("");
  }
  function renderIndex() {
    ixBuild();
    var stages = [];
    (SINGLE_ROOT ? D.concepts[SINGLE_ROOT].children : D.roots).forEach(function (id) {
      (isProgram(id) ? D.concepts[id].children : [id]).forEach(function (s) { stages.push([s, D.concepts[s].title]); });
    });
    var layers = (D.layer_order || []).map(function (id) { return [id, D.layers[id].title]; });
    var folders = Object.keys(D.views).filter(function (k) { return /^d\/./.test(k); }).map(function (k) { return [k.slice(2), k.slice(2) + "/"]; }).sort();
    var h = head("Index", "Everything described", "") +
      '<p class="lede">Every file, folder, function, class, test, equation and glossary term that has a written description. Click a row to look it up.</p>' +
      '<div class="ixbar"><input id="ixq" type="search" placeholder="Filter by words in the name, place or description" value="' + esc(IX.q) + '" aria-label="Filter the index">' +
      '<div class="seg ixkinds" role="group" aria-label="Kind">' + ixKinds().map(function (k) {
        return '<button type="button" data-ixkind="' + esc(k.id) + '" aria-pressed="' + (IX.kind === k.id) + '">' + esc(k.label) + ' <span class="muted">' + k.n + "</span></button>";
      }).join("") + "</div>" +
      '<div class="ixsel"><label>Stage <select data-ixf="stage">' + ixOptions(stages, IX.stage, "Any") + "</select></label>" +
      (layers.length ? '<label>Layer <select data-ixf="layer">' + ixOptions(layers, IX.layer, "Any") + "</select></label>" : "") +
      '<label>Folder <select data-ixf="folder">' + ixOptions(folders, IX.folder, "Any") + "</select></label>" +
      '<label>Sort <select data-ixf="sort"><option value="name"' + (IX.sort === "name" ? " selected" : "") + '>by name</option><option value="path"' + (IX.sort === "path" ? " selected" : "") + ">by path</option></select></label>" +
      '<span id="ixcount" class="muted"></span></div></div>' +
      '<div id="ixlist" class="ixlist" tabindex="0"><div class="ixsp"></div><div class="ixrows"></div></div>';
    var v = $("view");
    if (v.classList) { v.classList.remove("codemode", "dmode"); v.classList.add("ixmode"); v.classList.toggle("cvdoc", isCanvas()); }
    v.innerHTML = h;
    CODE = null; DG = null;
    var box = $("ixlist"), q = $("ixq");
    if (box && box.addEventListener) {
      var raf = 0;
      box.addEventListener("scroll", function () { if (!raf) raf = (window.requestAnimationFrame || setTimeout)(function () { raf = 0; ixDraw(); }); });
      box.addEventListener("click", function (e) {
        var r = e.target.closest && e.target.closest(".ixr");
        if (r) lkOpen(r.getAttribute("data-ixk"));
      });
    }
    if (q && q.addEventListener) {
      var tq = 0;
      q.addEventListener("input", function () { clearTimeout(tq); tq = setTimeout(function () { IX.q = q.value; ixRefresh(); }, 60); });
    }
    Array.prototype.forEach.call(v.querySelectorAll ? v.querySelectorAll("select[data-ixf]") : [], function (s) {
      s.addEventListener("change", function () { IX[s.getAttribute("data-ixf")] = s.value; ixRefresh(); });
    });
    ixFilter();
    ixDraw();
    setPanel("#I", '<h3>The index</h3><p>One row per described item: its name, its kind, where it lives and the first sentence of its description.</p>' +
      "<p>Type to filter by words; pick a kind above or in the outline; narrow by stage, layer or folder. A click opens the item in the lookup pane without leaving the list.</p>" +
      '<h3>Counts</h3><ul class="plain">' + ixKinds().map(function (k) { return "<li>" + esc(k.label) + ' <span class="muted">' + k.n + "</span></li>"; }).join("") + "</ul>");
  }
  function ixSetKind(k) {
    IX.kind = k;
    if (parse(location.hash).t !== "index") { go("#I"); return; }
    Array.prototype.forEach.call(document.querySelectorAll("[data-ixkind]"), function (b) {
      if (b.tagName === "BUTTON") b.setAttribute("aria-pressed", b.getAttribute("data-ixkind") === k ? "true" : "false");
      else b.classList.toggle("cur", b.getAttribute("data-ixkind") === k);
    });
    ixRefresh();
  }
  // a stress check: the index with n rows (copies of the real ones); returns the milliseconds to
  // filter, measure and draw
  window.LanternIndexStress = function (n) {
    var base0 = ixBuild().slice(), t0 = Date.now(), out = [];
    for (var i = 0; out.length < n; i++) { var r = base0[i % base0.length], c = {}; for (var k in r) c[k] = r[k]; c.n = r.n + (i >= base0.length ? " " + Math.floor(i / base0.length) : ""); c.hay = c.n.toLowerCase() + " " + r.hay; out.push(c); }
    IX.all = out;
    var t1 = Date.now();
    ixRefresh();
    var t2 = Date.now();
    return { rows: IX.rows.length, build: t1 - t0, filterDraw: t2 - t1, drawn: document.querySelectorAll(".ixr").length };
  };

  // ------------------------------------------------------------------ frame
  // the navigation guide: the outline switch, the breadcrumb, the ladder of levels with the current
  // one marked, and a small map of the level above with the current block highlighted
  var LADDER = {
    flow: ["Overview", "Program", "Stage", "Group", "File", "Function"],
    build: ["Layers", "Layer", "File", "Function"],
    files: ["Root", "Folder", "File", "Function"],
    index: ["Index"],
    stats: ["Stats"],
    docs: ["Docs", "Document"],
    reviews: ["Reviews"],
    diff: ["Diff"],
    trace: ["Trace"],
    tours: ["Tours"]
  };
  function levelName(r) {
    if (r.t === "top") return "Overview";
    if (r.t === "layers") return "Layers";
    if (r.t === "layer") return "Layer";
    if (r.t === "concept") return conceptLevel(r.id);
    if (r.t === "symbol") return kindName(D.symbols[r.id]);
    if (r.t === "missing") return "";
    if (r.t === "folder") return r.path ? "Folder" : "Root";
    if (r.t === "index") return "Index";
    if (r.t === "stats") return "Stats";
    if (r.t === "docs") return "Docs";
    if (r.t === "doc") return "Document";
    if (r.t === "reviews") return "Reviews";
    if (r.t === "diff") return "Diff";
    if (r.t === "trace") return "Trace";
    if (r.t === "tours") return "Tours";
    return "File";
  }
  // the level name of a symbol page: Function for functions, otherwise its own kind (Class, Struct, ...)
  function kindName(s) {
    var k = String((s && s.k) || "function").replace(/_/g, " ");
    if (k === "function" || k === "function template") return "Function";
    return k.charAt(0).toUpperCase() + k.slice(1);
  }
  // A concept the knowledge marks "kind": "program" holds a program: its level is "Program" and its
  // children are the stages. Without such a concept the page has no Program level.
  function isProgram(id) { var c = D.concepts[id]; return !!c && c.kind === "program"; }
  var HAS_PROGRAM = Object.keys(D.concepts).some(function (id) { return id !== SINGLE_ROOT && isProgram(id); });
  function conceptLevel(id) { var c = D.concepts[id]; return !c ? "Group" : id === SINGLE_ROOT ? "Overview" : isProgram(id) ? "Program" : (c.children.length ? "Stage" : "Group"); }
  function tag(name, cls) { return '<span class="level' + (cls ? " " + cls : "") + '">' + esc(name) + "</span>"; }
  var SHEET_ICON = '<svg width="16" height="16" viewBox="0 0 16 16" aria-hidden="true"><rect x="1.5" y="2.5" width="13" height="11" rx="1.5" fill="none" stroke="currentColor"/><line x1="10" y1="3" x2="10" y2="13" stroke="currentColor"/></svg>';
  var OUTLINE_ICON = '<svg width="16" height="16" viewBox="0 0 16 16" aria-hidden="true"><rect x="1.5" y="2.5" width="13" height="11" rx="1.5" fill="none" stroke="currentColor"/><line x1="6" y1="3" x2="6" y2="13" stroke="currentColor"/></svg>';
  // one line, every place shown whole; when they do not fit, the middle places fold into one "..."
  // button whose menu lists them
  // ------------------------------------------------------------------ colour
  // A muted categorical set: fill, border and text of each hue (text on fill passes WCAG AA). An item
  // takes its colour among its siblings in their fixed order, the first child keeping the parent's hue,
  // and keeps it everywhere: diagram box, outline, crumbs, panel rows, file cards, lookup, page band.
  // "Colour by layer" gives every box the colour of its structural layer instead. Blue stays the accent.
  // The values are CSS variables (viewer.css, --h<n>f, --h<n>b, --h<n>t), one set for light and one
  // for dark, so every place a hue is used follows the colour mode.
  var HUES = [0, 1, 2, 3, 4, 5, 6, 7].map(function (i) { return ["var(--h" + i + "f)", "var(--h" + i + "b)", "var(--h" + i + "t)"]; });
  var HUE_MEMO = {};
  function colorBy() { return SET.colorBy === "layer" && HAS_LAYERS ? "layer" : "position"; }
  function layerHue(id) { var i = D.layer_order.indexOf(id); return i < 0 ? 0 : i % HUES.length; }
  function conceptFiles(id, out) {
    var c = D.concepts[id];
    out = out || [];
    if (!c) return out;
    c.members.forEach(function (p) { out.push(p); });
    c.children.forEach(function (k) { conceptFiles(k, out); });
    return out;
  }
  function conceptHue(id) {
    var c = D.concepts[id];
    if (!c) return 0;
    if (colorBy() === "layer") {
      var n = {}, best = null;
      conceptFiles(id).forEach(function (p) { var f = FILES[p]; if (f && f.layer) n[f.layer] = (n[f.layer] || 0) + 1; });
      Object.keys(n).forEach(function (l) { if (best === null || n[l] > n[best]) best = l; });
      return best === null ? 0 : layerHue(best);
    }
    if (!c.parent) { var r = D.roots.indexOf(id); return r < 0 ? 0 : r % HUES.length; }
    return (conceptHue(c.parent) + Math.max(0, D.concepts[c.parent].children.indexOf(id))) % HUES.length;
  }
  function fileHue(p) {
    var f = FILES[p];
    if (!f) return 0;
    if (MODE === "files" && colorBy() !== "layer") {
      var d = dirOf(p), sibs = D.files.filter(function (x) { return dirOf(x.path) === d; }).map(function (x) { return x.path; }).sort();
      return (folderHue(d || ".") + subFolders(d || ".").length + Math.max(0, sibs.indexOf(p))) % HUES.length;
    }
    if (colorBy() === "layer") return f.layer ? layerHue(f.layer) : 0;
    var c = f.concept && D.concepts[f.concept];
    return c ? (conceptHue(f.concept) + Math.max(0, c.members.indexOf(p))) % HUES.length : 0;
  }
  function subFolders(d) {
    var seen = {}, out = [];
    D.files.forEach(function (f) {
      var p = d === "." ? f.path : f.path.indexOf(d + "/") === 0 ? f.path.slice(d.length + 1) : null;
      if (p === null || p.indexOf("/") < 0) return;
      var s = (d === "." ? "" : d + "/") + p.slice(0, p.indexOf("/"));
      if (!seen[s]) { seen[s] = 1; out.push(s); }
    });
    return out.sort();
  }
  function folderHue(d) {
    if (!d || d === ".") return 0;
    var par = dirOf(d) || ".";
    return (folderHue(par) + Math.max(0, subFolders(par).indexOf(d))) % HUES.length;
  }
  // the hue of a lookup key (c:, l:, f:, d:, s:), or -1 for things that have none
  function hueOf(k) {
    if (!k) return -1;
    var memo = colorBy() + k;
    if (memo in HUE_MEMO) return HUE_MEMO[memo];
    var a = k.slice(k.indexOf(":") + 1), h = -1;
    if (k === "top") h = 0;
    else if (/^c:/.test(k)) h = D.concepts[a] ? conceptHue(a) : -1;
    else if (/^l:/.test(k)) h = D.layers[a] ? layerHue(a) : -1;
    else if (/^f:/.test(k)) h = FILES[a] ? fileHue(a) : -1;
    else if (/^d:/.test(k)) h = folderHue(a);
    else if (/^s:/.test(k)) { var s = D.symbols[a]; h = s && D.files[s.f] ? fileHue(D.files[s.f].path) : -1; }
    HUE_MEMO[memo] = h;
    return h;
  }
  function huVars(h) { var x = HUES[h]; return "--hf:" + x[0] + ";--hb:" + x[1] + ";--ht:" + x[2]; }
  function setHue(el, h) {
    if (!el || h < 0 || !el.setAttribute) return;
    el.setAttribute("style", (el.getAttribute("style") || "").replace(/--h[fbt]:[^;]*;?/g, "") + huVars(h));
    if (el.classList) el.classList.add("hu");
  }
  function linkKey(a) {
    var h = a.getAttribute("xlink:href") || a.getAttribute("href") || "";
    if (h === "#") return "top";
    var m = /^#(c|l|f|d|s)\/(.+)$/.exec(h);
    if (!m) return null;
    var arg = decodeURIComponent(m[2]);
    if (m[1] === "s") arg = arg.replace(/(?:\?flow=1|\/flow)$/, "");
    return m[1] + ":" + arg;
  }
  // colour what a render left behind under root
  function paint(root) {
    if (!root || !root.querySelectorAll) return;
    // "Show everything": a cluster in its own colour, a file chip in its group's (or layer's) colour
    Array.prototype.forEach.call(root.querySelectorAll("svg g.cluster"), function (g) {
      var a = g.querySelector("a"), h = hueOf(a && linkKey(a));
      if (h < 0) return;
      Array.prototype.forEach.call(g.querySelectorAll("polygon, path"), function (s) { s.setAttribute("fill", HUES[h][0]); s.setAttribute("stroke", HUES[h][1]); });
    });
    Array.prototype.forEach.call(root.querySelectorAll("svg g.node.allf"), function (g) {
      var a = g.querySelector("a"), k = a && linkKey(a), f = k && FILES[k.slice(2)];
      var h = !f ? -1 : colorBy() === "layer" ? (f.layer ? layerHue(f.layer) : -1) : (f.concept ? conceptHue(f.concept) : -1);
      g.classList.add("painted");
      if (h < 0) return;
      Array.prototype.forEach.call(g.querySelectorAll("polygon, path"), function (s) { s.setAttribute("fill", "var(--g-white)"); s.setAttribute("stroke", HUES[h][1]); });
    });
    Array.prototype.forEach.call(root.querySelectorAll("svg g.node.allg"), function (g) {
      var a = g.querySelector("a"), h = hueOf(a && linkKey(a));
      g.classList.add("painted");
      if (h < 0) return;
      Array.prototype.forEach.call(g.querySelectorAll("polygon, path"), function (s) { s.setAttribute("fill", "var(--g-white)"); s.setAttribute("stroke", HUES[h][1]); });
    });
    Array.prototype.forEach.call(root.querySelectorAll("svg g.node"), function (g) {
      if (g.classList.contains("allf") || g.classList.contains("allg")) return;
      var a = g.querySelector("a"), k = a && linkKey(a), h = hueOf(k);
      if (h < 0 || g.classList.contains("stub")) return;
      var esc1 = g.classList.contains("esc");
      Array.prototype.forEach.call(g.querySelectorAll("polygon, path, ellipse"), function (s) {
        if (s.getAttribute("stroke-dasharray")) return;
        if (!esc1) s.setAttribute("fill", HUES[h][0]);
        s.setAttribute("stroke", HUES[h][1]);
      });
    });
    // rows of lists, flow endpoints and crumbs: give each named item link its colour
    Array.prototype.forEach.call(root.querySelectorAll("li > a:first-child, li[data-ef] > a, p.ends a, summary > a:first-child, .lkul a.lkl, .cr"), function (a) {
      if (a.closest && a.closest("svg")) return;
      var k = a.classList.contains("cur") ? routeKey() : linkKey(a);
      if (!k || (k === "top" && !a.classList.contains("cr")) || /^s:/.test(k) && !a.classList.contains("cr")) return;
      setHue(a, hueOf(k));
    });
  }
  // the band of a page head, the cards of a file grid
  function paintView() {
    var v = $("view");
    if (!v || !v.querySelector) return;
    paint(v);
    var k = routeKey(), h = hueOf(k);
    var vh = v.querySelector(".vh");
    if (vh && h >= 0) { setHue(vh, h); vh.classList.add("band"); }
    var tiles = v.querySelectorAll(".tiles a.tile");
    if (tiles.length) {
      var acc = tiles.length >= 2 && tiles.length <= 8;
      Array.prototype.forEach.call(tiles, function (t) {
        if (h >= 0) t.style.borderColor = HUES[h][1];
        var th = hueOf(linkKey(t));
        if (acc && th >= 0) { t.style.boxShadow = "inset 4px 0 0 " + HUES[th][1]; t.classList.add("acc"); }
      });
    }
  }
  function setColorBy(m) {
    SET.colorBy = m === "layer" ? "layer" : "position";
    savePrefs();
    HUE_MEMO = {};
    buildOutline();
    render();
  }

  // ------------------------------------------------------------------ view options
  // Switches for things being compared; each is remembered. apply() runs after a change.
  // Settings, in groups; get/set override the plain remembered value for settings that live elsewhere
  var ONOFF = [["on", "on"], ["off", "off"]];
  var VOPTS = [
    { g: "Appearance", id: "theme", label: "Colours", choices: [["light", "light"], ["dark", "dark"], ["auto", "follow the system"]], dflt: "light" },
    { g: "Appearance", id: "textsize", label: "Text size", choices: [["s", "smaller"], ["m", "default"], ["l", "larger"], ["xl", "largest"]], dflt: "m" },
    { g: "Appearance", id: "names", label: "Names in text", choices: [["dot", "link with dot"], ["outline", "outlined"]], dflt: "outline" },
    { g: "Appearance", id: "colorBy", label: "Colour by", choices: [["position", "position"], ["layer", "layer"]], dflt: "position", when: function () { return HAS_LAYERS; } },
    { g: "Diagrams", id: "outside", label: "Show outside links", choices: [["on", "on"], ["off", "off"]], dflt: "on" },
    { g: "Diagrams", id: "everything", label: "Show everything at once", choices: [["off", "off"], ["on", "on"]], dflt: "off" },
    { g: "Diagrams", id: "margins", label: "White space around a diagram", choices: [["on", "roomy"], ["off", "tight"]], dflt: "on" },
    { g: "Architecture", id: "archview", label: "Architecture opens as", choices: [["layers", "layers"], ["matrix", "matrix"], ["focus", "focus"]], dflt: "layers", when: function () { return HAS_LAYERS; } },
    { g: "Architecture", id: "archout", label: "Tests, tools and other files", choices: [["on", "shown in a strip"], ["off", "hidden"]], dflt: "on", when: function () { return HAS_LAYERS; } },
    { g: "Code", id: "notes", label: "Code annotations (A)", choices: ONOFF, dflt: "on",
      get: function () { return SET.notes ? "on" : "off"; }, set: function (v) { setNotes(v === "on"); } },
    { g: "Code", id: "fold", label: "Fold boilerplate", choices: ONOFF, dflt: "on" },
    { g: "Code", id: "rawhl", label: "Syntax colours in the raw view", choices: ONOFF, dflt: "on",
      get: function () { return SET.rawhl === false ? "off" : "on"; }, set: function (v) { SET.rawhl = v === "on"; } },
    { g: "Code", id: "imlabels", label: "Equation labels", choices: ONOFF, dflt: "off",
      get: function () { return SET.imlabels ? "on" : "off"; }, set: function (v) { setLabels(v === "on"); } },
    { g: "Layout", id: "layout", label: "Layout", choices: [["panes", "Panes"], ["canvas", "Canvas"]], dflt: "panes",
      get: function () { return isCanvas() ? "canvas" : "panes"; }, set: function (v) { setLayout(v); } },
    { g: "Layout", id: "fileView", label: "File lists", choices: [["list", "list"], ["compact", "compact"], ["cards", "cards"], ["auto", "auto"]], dflt: "list" },
    { g: "Layout", id: "panel", label: "Right pane", choices: [["on", "open"], ["off", "closed"]], dflt: "on", when: function () { return !isCanvas(); },
      get: function () { return SET.panel === false ? "off" : "on"; }, set: function (v) { if ((v === "on") !== (SET.panel !== false)) togglePanel(); } }
  ];
  // the white space a diagram's fit leaves on each side: 6 percent of the view, at least 24 px
  function fitMargins(w, h) {
    if (vopt("margins") === "off") return { x: 12, y: 12 };
    return { x: Math.max(24, 0.06 * w), y: Math.max(24, 0.06 * h) };
  }
  function vopt(id) {
    var o = VOPTS.filter(function (x) { return x.id === id; })[0];
    if (o && o.get) return o.get();
    return SET[id] != null ? SET[id] : o ? o.dflt : null;
  }
  // Text size: every size in the style sheet is in rem, so the root size scales all text (code, math
  // in em, the canvas names); the rest of the layout keeps its size
  var TS_STEPS = { s: 0.875, m: 1, l: 1.15, xl: 1.3 }, TS = 1;
  // Text size: a share of the browser's own text size, so a reader's browser setting still counts;
  // TS is the resulting size against 16 px, which the index measures its rows with
  function applyTextSize() {
    var k = TS_STEPS[vopt("textsize")] || 1, r = document.documentElement;
    if (r && r.style) r.style.fontSize = (100 * k) + "%";
    var px = r && window.getComputedStyle ? parseFloat(window.getComputedStyle(r).fontSize) : NaN;
    TS = px > 0 ? px / 16 : k;
  }
  // Dark mode: its own colour set (viewer.css, html.dark), the same tokens with dark values, diagram
  // colours and hues included; "follow the system" tracks the OS setting. Printing is always light.
  var DARK_MQ = null;
  function applyTheme() {
    var t = vopt("theme"), r = document.documentElement;
    if (!DARK_MQ && window.matchMedia) {
      DARK_MQ = window.matchMedia("(prefers-color-scheme: dark)");
      if (DARK_MQ.addEventListener) DARK_MQ.addEventListener("change", function () { if (vopt("theme") === "auto") applyTheme(); });
      if (window.addEventListener) {
        window.addEventListener("beforeprint", function () { if (r && r.classList) r.classList.remove("dark"); });
        window.addEventListener("afterprint", applyTheme);
      }
    }
    var dark = t === "dark" || (t === "auto" && !!(DARK_MQ && DARK_MQ.matches));
    if (r && r.classList) r.classList.toggle("dark", dark);
  }
  function applyVopts() {
    applyTextSize();
    applyTheme();
    var b = document.body;
    if (!b || !b.classList) return;
    VOPTS.forEach(function (o) {
      o.choices.forEach(function (c) { b.classList.toggle("vo-" + o.id + "-" + c[0], vopt(o.id) === c[0]); });
    });
  }
  function voptHtml() {
    var last = null;
    return '<h2 class="voh">Settings</h2>' + VOPTS.filter(function (o) { return !o.when || o.when(); }).map(function (o) {
      var gh = o.g !== last ? '<h3 class="vog">' + esc(o.g) + "</h3>" : "";
      last = o.g;
      return gh + '<div class="vorow"><span class="vol">' + esc(o.label) + '</span><span class="seg" role="group" aria-label="' + esc(o.label) + '">' +
        o.choices.map(function (c) {
          return '<button type="button" data-vopt="' + esc(o.id) + '" data-v="' + esc(c[0]) + '" aria-pressed="' + (vopt(o.id) === c[0]) + '">' + esc(c[1]) + "</button>";
        }).join("") + "</span></div>";
    }).join("") + '<div class="voreset">' + (VUNDO ? '<span class="vodone">Settings reset. <button type="button" data-vreset="undo">Undo</button></span>' :
      '<button type="button" data-vreset="1">Reset to defaults</button>') + "</div>";
  }
  // every setting back to its default; the reader's own data (the interaction log) stays
  var VUNDO = null, VUNDO_T = null;
  function voptValues() { var o = {}; VOPTS.forEach(function (x) { o[x.id] = vopt(x.id); }); return o; }
  function voptApply(vals) {
    VOPTS.forEach(function (o) {
      var v = vals[o.id];
      if (o.set) { if (o.get() !== v) o.set(v); } else if (v === o.dflt) delete SET[o.id]; else SET[o.id] = v;
    });
    savePrefs();
    HUE_MEMO = {};
    applyVopts();
    buildOutline();
    render();
    if (LK.open) lkRender();
  }
  function voptReset(undo) {
    if (undo) {
      if (!VUNDO) return;
      var back = VUNDO;
      VUNDO = null;
      voptApply(back);
      logEv("option", "reset-undo");
    } else {
      VUNDO = voptValues();
      var d = {};
      VOPTS.forEach(function (o) { d[o.id] = o.dflt; });
      voptApply(d);
      logEv("option", "reset");
      if (VUNDO_T) clearTimeout(VUNDO_T);
      VUNDO_T = setTimeout(function () { VUNDO = null; if (!$("vopt").hidden) $("vopt").innerHTML = voptHtml(); }, 6000);
    }
    $("vopt").innerHTML = voptHtml();
  }
  // Export menu: sidecar/embedded archives (knowledge DB, codebase files, git history), client-side
  // codebase zip fallback, review notes JSON import/export, current diagram SVG, and overview JSON.
  var XP = { files: ["Export codebase (files)", "The source files at commit {c}, as a zip with a manifest of SHA-256 sums."],
    history: ["Export with git history", "A git bundle of commit {c} and its history (git clone it), with a manifest."],
    database: ["Export knowledge database", "A sanitized SQLite copy of the knowledge database this page was built from, with a manifest."] };
  var CRC_TBL = null;
  function crc32(bytes) {
    if (!CRC_TBL) {
      CRC_TBL = new Uint32Array(256);
      for (var i = 0; i < 256; i++) {
        var c = i;
        for (var k = 0; k < 8; k++) c = (c & 1) ? (0xedb88320 ^ (c >>> 1)) : (c >>> 1);
        CRC_TBL[i] = c >>> 0;
      }
    }
    var crc = 0xffffffff;
    for (var j = 0; j < bytes.length; j++) crc = CRC_TBL[(crc ^ bytes[j]) & 0xff] ^ (crc >>> 8);
    return (crc ^ 0xffffffff) >>> 0;
  }
  function makeZipBlob(entries) {
    var enc = typeof TextEncoder !== "undefined" ? new TextEncoder() : null;
    var toBytes = function (s) {
      if (s instanceof Uint8Array) return s;
      var str = String(s || "");
      if (enc) return enc.encode(str);
      var arr = new Uint8Array(str.length);
      for (var i = 0; i < str.length; i++) arr[i] = str.charCodeAt(i) & 0xff;
      return arr;
    };
    var locals = [], centrals = [], off = 0;
    entries.forEach(function (ent) {
      var nameB = toBytes(ent.name), dataB = toBytes(ent.data), crc = crc32(dataB);
      var lh = new Uint8Array(30 + nameB.length), lv = new DataView(lh.buffer);
      lv.setUint32(0, 0x04034b50, true); lv.setUint16(4, 20, true); lv.setUint16(6, 0x0800, true);
      lv.setUint32(14, crc, true); lv.setUint32(18, dataB.length, true); lv.setUint32(22, dataB.length, true);
      lv.setUint16(26, nameB.length, true); lh.set(nameB, 30);
      locals.push(lh, dataB);
      var ch = new Uint8Array(46 + nameB.length), cv = new DataView(ch.buffer);
      cv.setUint32(0, 0x02014b50, true); cv.setUint16(4, 20, true); cv.setUint16(6, 20, true);
      cv.setUint16(8, 0x0800, true); cv.setUint32(16, crc, true); cv.setUint32(20, dataB.length, true);
      cv.setUint32(24, dataB.length, true); cv.setUint16(28, nameB.length, true); cv.setUint32(42, off, true);
      ch.set(nameB, 46);
      centrals.push(ch);
      off += lh.length + dataB.length;
    });
    var cdSize = centrals.reduce(function (a, b) { return a + b.length; }, 0);
    var eocd = new Uint8Array(22), ev = new DataView(eocd.buffer);
    ev.setUint32(0, 0x06054b50, true); ev.setUint16(8, entries.length, true); ev.setUint16(10, entries.length, true);
    ev.setUint32(12, cdSize, true); ev.setUint32(16, off, true);
    return new Blob(locals.concat(centrals, [eocd]), { type: "application/zip" });
  }
  function xpList() {
    if (!document.querySelectorAll) return [];
    return Array.prototype.slice.call(document.querySelectorAll('script[type="application/x-lantern-export"]'));
  }
  function xpInit() {
    var xs = xpList(), box = document.querySelector ? document.querySelector(".xport") : null;
    if (!box) return;
    var c = (D.project.commit || "").slice(0, 12) || "(none)";
    var hasFiles = false, hasDb = false;
    var rows = xs.map(function (s, i) {
      var k = s.getAttribute("data-kind"), t = XP[k] || [k, ""], mb = (+s.getAttribute("data-size") / 1e6);
      if (k === "files") hasFiles = true;
      if (k === "database") hasDb = true;
      return '<button type="button" role="menuitem" data-xp="' + i + '"><b>' + esc(t[0]) + '</b><span class="xpsz">zip, ' +
        (mb < 0.1 ? "under 0.1" : mb.toFixed(1)) + " MB</span><span class=\"xpd\">" + esc(t[1].replace("{c}", c)) + "</span></button>";
    });
    if (!hasFiles && D.files && D.files.length) {
      rows.push('<button type="button" role="menuitem" data-xp="codebase"><b>Export codebase (indexed files)</b><span class="xpsz">ZIP</span><span class="xpd">Bundle all ' + plural(D.files.length, "indexed source file") + ' into a downloadable zip archive.</span></button>');
    }
    if (typeof window !== "undefined" && typeof window.__LANTERN_ASSIST_CAN_EXPORT_DB__ === "function" && window.__LANTERN_ASSIST_CAN_EXPORT_DB__()) {
      rows.push('<button type="button" role="menuitem" data-xp="db-live"><b>Export knowledge database (with my review notes)</b><span class="xpsz">SQLite ZIP</span><span class="xpd">Download a sanitized .lantern.sqlite database with your current review notes merged in.</span></button>');
    } else if (!hasDb) {
      rows.push('<button type="button" role="menuitem" data-xp="db-hint"><b>Export knowledge database</b><span class="xpsz">SQLite</span><span class="xpd">Build with --dir (default) or --embed-db, or pair lantern assist to download the full SQLite DB.</span></button>');
    }
    rows.push('<button type="button" role="menuitem" data-xp="reviews-export"><b>Export review notes</b><span class="xpsz">JSON</span><span class="xpd">Download all your review statuses, tags, and notes for backup or merging into lantern build-db.</span></button>');
    rows.push('<button type="button" role="menuitem" data-xp="reviews-import"><b>Import review notes...</b><span class="xpsz">JSON</span><span class="xpd">Load and merge a previously exported .reviews.json file into this browser.</span></button>');
    rows.push('<button type="button" role="menuitem" data-xp="svg"><b>Export current diagram</b><span class="xpsz">SVG</span><span class="xpd">Download the diagram currently in view as a standalone SVG file.</span></button>');
    rows.push('<button type="button" role="menuitem" data-xp="json"><b>Export overview JSON</b><span class="xpsz">JSON</span><span class="xpd">Download the project concepts, layers, flows, and file metadata as JSON.</span></button>');
    $("xmenu").innerHTML = rows.join("");
    box.hidden = false;
  }
  function xpToggle(on) {
    var m = $("xmenu"), b = $("export-btn");
    if (!m || !b) return;
    if (on == null) on = m.hidden;
    if (on) xpInit();
    m.hidden = !on;
    b.setAttribute("aria-expanded", on ? "true" : "false");
  }
  function xpDownload(blob, name) {
    var url = URL.createObjectURL(blob), el = document.createElement("a");
    el.href = url;
    el.download = name;
    document.body.appendChild(el); el.click(); document.body.removeChild(el);
    setTimeout(function () { URL.revokeObjectURL(url); }, 10000);
  }
  function xpExportIndexedCodebase() {
    var need = D._chunked ? D.files.map(function (f) { return f._c; }).filter(Boolean) : [];
    var finish = function () {
      var slug = (D.project.title || "lantern").toLowerCase().replace(/[^a-z0-9]+/g, "-");
      var commit = (D.project.commit || "").slice(0, 12);
      var prefix = slug + (commit ? "-" + commit : "") + "/";
      var entries = D.files.filter(function (f) { return f.text != null; }).map(function (f) {
        return { name: prefix + f.path, data: f.text };
      });
      entries.push({
        name: prefix + "manifest-codebase.json",
        data: JSON.stringify({ project: D.project.title, commit: D.project.commit || "", files: entries.length, exported_at: new Date().toISOString() }, null, 2)
      });
      xpDownload(makeZipBlob(entries), slug + (commit ? "-" + commit : "") + "-codebase.zip");
      logEv("export", "codebase");
    };
    if (need.length) loadChunks(need, finish); else finish();
  }
  function xpSave(kind) {
    if (kind === "codebase") { xpExportIndexedCodebase(); xpToggle(false); return; }
    if (kind === "db-live") {
      if (typeof window.__LANTERN_ASSIST_EXPORT_DB__ === "function") {
        window.__LANTERN_ASSIST_EXPORT_DB__(revAll(true), true);
        logEv("export", "database-reviewed");
      }
      xpToggle(false);
      return;
    }
    if (kind === "db-hint") { xpToggle(false); return; }
    if (kind === "reviews-export") { revExportJson(); xpToggle(false); return; }
    if (kind === "reviews-import") { revPromptImport(); xpToggle(false); return; }
    if (kind === "svg") {
      var svg = $("view") && $("view").querySelector ? $("view").querySelector(".diagram svg") : null;
      if (!svg) { xpToggle(false); return; }
      var clone = svg.cloneNode(true);
      clone.setAttribute("xmlns", "http://www.w3.org/2000/svg");
      var slug = (location.hash || "overview").replace(/^#/, "").replace(/[^A-Za-z0-9._-]+/g, "_") || "overview";
      xpDownload(new Blob([new XMLSerializer().serializeToString(clone)], { type: "image/svg+xml" }), slug + ".svg");
      logEv("export", "svg");
      xpToggle(false);
      return;
    }
    if (kind === "json") {
      var out = { project: D.project, roots: D.roots, concepts: D.concepts, flows: D.flows, layers: D.layers, layer_order: D.layer_order, layer_breaks: D.layer_breaks,
        files: D.files.map(function (f) { return { path: f.path, lang: f.lang, lines: lineCount(f), concept: f.concept, layer: f.layer, plain: f.plain }; }) };
      var baseName = (D.project.title || "lantern").toLowerCase().replace(/[^a-z0-9]+/g, "-") + "-overview.json";
      xpDownload(new Blob([JSON.stringify(out, null, 2)], { type: "application/json" }), baseName);
      logEv("export", "json");
      xpToggle(false);
      return;
    }
    var s = xpList()[+kind];
    if (!s) return;
    var href = s.getAttribute("data-href");
    if (href) {
      var el = document.createElement("a");
      el.href = href;
      el.download = s.getAttribute("data-name") || "export.zip";
      document.body.appendChild(el); el.click(); document.body.removeChild(el);
      logEv("export", s.getAttribute("data-kind"));
      xpToggle(false);
      return;
    }
    var bin = atob(s.textContent.trim()), n = bin.length, a = new Uint8Array(n);
    for (var j = 0; j < n; j++) a[j] = bin.charCodeAt(j);
    xpDownload(new Blob([a], { type: "application/zip" }), s.getAttribute("data-name"));
    logEv("export", s.getAttribute("data-kind"));
    xpToggle(false);
  }
  function voptToggle(on) {
    var m = $("vopt"), b = $("vopt-btn");
    if (!m || !b) return;
    if (on == null) on = m.hidden;
    m.hidden = !on;
    b.setAttribute("aria-expanded", on ? "true" : "false");
    if (on) m.innerHTML = voptHtml();
  }
  function voptSet(id, v) {
    var o = VOPTS.filter(function (x) { return x.id === id; })[0];
    if (o && o.set) { o.set(v); savePrefs(); applyVopts(); logEv("option", id, { value: v }); render(); $("vopt").innerHTML = voptHtml(); return; }
    SET[id] = v;
    savePrefs();
    HUE_MEMO = {};
    applyVopts();
    logEv("option", id, { value: v });
    if (id === "colorBy") buildOutline();
    render();
    if (LK.open) lkRender();
    $("vopt").innerHTML = voptHtml();
  }

  var CRUMBS = null;
  function crumbPath(c, k) {
    // k: how many places after the first are folded
    var parts = [];
    c.forEach(function (x, i) {
      var last = i === c.length - 1;
      if (i >= 1 && i <= k && !last) {
        if (i === 1) parts.push('<button type="button" class="cr crmore" data-crumbs="1" aria-haspopup="true" aria-expanded="false" title="' +
          esc(c.slice(1, k + 1).map(function (y) { return y.label; }).join(" > ")) + '">' + k + " more</button>");
        return;
      }
      parts.push(last ? '<span class="cr cur">' + esc(x.label) + "</span>" : '<a class="cr" href="' + esc(x.href) + '">' + esc(x.label) + "</a>");
    });
    return parts.join('<span class="sep">&rsaquo;</span>');
  }
  function fitCrumbs() {
    var p = $("crumbs").querySelector ? $("crumbs").querySelector(".path") : null;
    if (!p || !CRUMBS) return;
    closeCrumbMenu();
    var c = CRUMBS.c, k = 0;
    p.innerHTML = crumbPath(c, 0);
    while (p.scrollWidth > p.clientWidth + 1 && k < c.length - 2) { k++; p.innerHTML = crumbPath(c, k); }
    CRUMBS.k = k;
  }
  function closeCrumbMenu() {
    var m = $("crmenu");
    if (m && m.parentNode) m.parentNode.removeChild(m);
    var b = $("crumbs").querySelector ? $("crumbs").querySelector(".crmore") : null;
    if (b) b.setAttribute("aria-expanded", "false");
  }
  function closeMoreMenu() {
    var m = $("moremenu");
    if (m && m.parentNode) m.parentNode.removeChild(m);
  }
  function openMoreMenu(title, items, rect) {
    closeMoreMenu();
    if (!items || !items.length) return;
    var m = document.createElement("div");
    m.id = "moremenu";
    m.setAttribute("role", "menu");
    m.innerHTML = '<div class="morehd"><span>' + esc(title) + '</span><button type="button" class="morex" data-moreclose="1" aria-label="Close">&times;</button></div>' +
      (items.length > 8 ? '<div class="ladsearch"><input type="search" class="ladq" placeholder="Filter (' + items.length + ')..." aria-label="Filter items"></div>' : "") +
      '<div class="ladlist"></div>';
    function draw(q) {
      var tok = String(q || "").toLowerCase().trim().split(/\s+/).filter(Boolean);
      var hit = !tok.length ? items : items.filter(function (x) {
        var hay = (x.label + " " + (x.sub || "")).toLowerCase();
        for (var i = 0; i < tok.length; i++) if (hay.indexOf(tok[i]) < 0) return false;
        return true;
      });
      var listEl = m.querySelector(".ladlist");
      if (!listEl) return;
      listEl.innerHTML = hit.map(function (x) {
        return '<a role="menuitem" href="' + esc(x.href) + '"><span class="ladl">' + esc(x.label) + "</span>" +
          (x.sub ? '<span class="lads">' + esc(x.sub) + "</span>" : "") + "</a>";
      }).join("") || '<div class="ladmore">No matching items</div>';
    }
    draw("");
    document.body.appendChild(m);
    var mw = m.offsetWidth || 290, mh = m.offsetHeight || 240;
    var vw = window.innerWidth || 1200, vh = window.innerHeight || 800;
    var left = Math.max(8, Math.min(vw - mw - 8, (rect ? rect.left : vw / 2 - mw / 2)));
    var top = rect ? rect.bottom + 6 : vh / 3;
    if (top + mh > vh - 8 && rect && rect.top - mh - 6 >= 8) top = rect.top - mh - 6;
    top = Math.max(8, Math.min(top, vh - mh - 8));
    m.style.left = left + "px";
    m.style.top = top + "px";
    var inp = m.querySelector && m.querySelector(".ladq");
    if (inp && inp.addEventListener) {
      inp.addEventListener("input", function () { draw(inp.value); });
      inp.addEventListener("keydown", function (e) { if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); closeMoreMenu(); } });
      inp.focus();
    }
  }
  function closeLadderMenu() {
    var m = $("ladmenu");
    if (m && m.parentNode) m.parentNode.removeChild(m);
    Array.prototype.forEach.call(($("crumbs").querySelectorAll ? $("crumbs").querySelectorAll(".ladbtn[aria-expanded='true']") : []), function (b) {
      b.setAttribute("aria-expanded", "false");
    });
  }
  // items reachable at a given ladder step from route r (scoped to the current place)
  function ladderItems(step, r, c) {
    var mode = modeOf(r);
    var curFile = (r.t === "file" || r.t === "code" || r.t === "raw") ? r.path : (r.t === "symbol" && D.symbols[r.id] ? D.files[D.symbols[r.id].f].path : "");
    var curCid = r.t === "concept" ? r.id : (curFile && FILES[curFile] ? FILES[curFile].concept : (SINGLE_ROOT || null));
    var curLid = r.t === "layer" ? r.id : (curFile && FILES[curFile] ? FILES[curFile].layer : null);
    function symsForPaths(paths) {
      var out = [], seen = {};
      paths.forEach(function (p) {
        var f = FILES[p];
        if (!f || seen[f.i]) return;
        seen[f.i] = 1;
        (SYMS_BY_FILE[f.i] || []).forEach(function (s) {
          if (paths.length === 1 || s.p || s.o) {
            out.push({ label: sname(s), sub: (paths.length > 1 ? base(f.path) + " · " : "") + kindName(s) + " · L" + s.l, href: "#s/" + s.id, cur: r.t === "symbol" && String(r.id) === String(s.id), _ord: paths.length === 1 ? s.l : sname(s).toLowerCase() });
          }
        });
      });
      if (paths.length === 1) out.sort(function (a, b) { return a._ord - b._ord; });
      else out.sort(function (a, b) { return a._ord < b._ord ? -1 : a._ord > b._ord ? 1 : 0; });
      return out;
    }
    function filesItems(paths) {
      var seen = {}, list = [];
      paths.forEach(function (p) { if (FILES[p] && !seen[p]) { seen[p] = 1; list.push(p); } });
      list.sort();
      return list.map(function (p) { return { label: base(p), sub: dirOf(p) || ".", href: "#f/" + p, cur: curFile === p }; });
    }
    if (mode === "build") {
      if (step === "Layers") return [{ label: "Architecture", sub: plural(D.layer_order.length, "layer"), href: "#L", cur: r.t === "layers" }];
      if (step === "Layer") {
        var mi = 0;
        return D.layer_order.map(function (lid) {
          var l = D.layers[lid], pre = l.side ? "" : "L" + (++mi) + " · ";
          return { label: pre + l.title, sub: l.members.length ? plural(l.members.length, "file") : "outside code", href: "#l/" + lid, cur: curLid === lid };
        });
      }
      if (step === "File") {
        var lf = curLid && D.layers[curLid] ? D.layers[curLid].members : D.files.map(function (f) { return f.path; });
        return filesItems(lf);
      }
      var sf = curFile ? [curFile] : (curLid && D.layers[curLid] ? D.layers[curLid].members : D.files.map(function (f) { return f.path; }));
      return symsForPaths(sf);
    }
    if (mode === "files") {
      var curDir = r.t === "folder" ? r.path : (curFile ? dirOf(curFile) : "");
      if (step === "Root") return [{ label: D.project.title, sub: plural(D.files.length, "file"), href: "#d/", cur: r.t === "folder" && !r.path }];
      if (step === "Folder") {
        var allDirs = Object.keys(D.views).filter(function (k) { return /^d\/./.test(k); }).map(function (k) { return k.slice(2); }).sort();
        var sub = curDir ? allDirs.filter(function (d) { return d.indexOf(curDir + "/") === 0; }) : allDirs;
        var pick = sub.length ? sub : allDirs;
        return pick.map(function (d) { return { label: d + "/", sub: plural(folderFiles(d).length, "file"), href: "#d/" + d, cur: curDir === d }; });
      }
      if (step === "File") return filesItems(folderFiles(curDir).map(function (f) { return f.path; }));
      var ff = curFile ? [curFile] : folderFiles(curDir).map(function (f) { return f.path; });
      return symsForPaths(ff);
    }
    // flow (Concepts) mode
    if (step === "Overview") return [{ label: D.project.title, sub: plural(D.files.length, "file"), href: SINGLE_ROOT ? "#c/" + SINGLE_ROOT : "#", cur: r.t === "top" || (r.t === "concept" && r.id === SINGLE_ROOT) }];
    function collectByLevel(rootId, lvl, out) {
      var kids = rootId ? (D.concepts[rootId] ? D.concepts[rootId].children : []) : D.roots;
      kids.forEach(function (k) {
        if (conceptLevel(k) === lvl) out.push(k);
        collectByLevel(k, lvl, out);
      });
    }
    if (step === "Program" || step === "Stage" || step === "Group") {
      var scope = null;
      if (step === "Stage" && curCid && isProgram(curCid)) scope = curCid;
      else if (step === "Group" && curCid && D.concepts[curCid]) {
        var curLvl = conceptLevel(curCid);
        scope = (curLvl === "Group" && D.concepts[curCid].parent) ? D.concepts[curCid].parent : curCid;
      }
      var ids = [];
      collectByLevel(scope, step, ids);
      if (!ids.length && scope) collectByLevel(null, step, ids);
      return ids.map(function (id) {
        var cx = D.concepts[id], par = cx.parent && cx.parent !== SINGLE_ROOT && D.concepts[cx.parent] ? D.concepts[cx.parent].title : "";
        return { label: cx.title, sub: (par && step === "Group" ? par + " · " : "") + plural(filesOfConcept(id).length, "file"), href: "#c/" + id, cur: curCid === id };
      });
    }
    if (step === "File") {
      var cf = curCid && curCid !== SINGLE_ROOT ? filesOfConcept(curCid) : D.files.map(function (f) { return f.path; });
      return filesItems(cf);
    }
    var sp = curFile ? [curFile] : (curCid && curCid !== SINGLE_ROOT ? filesOfConcept(curCid) : D.files.map(function (f) { return f.path; }));
    return symsForPaths(sp);
  }
  function ladderMenu(btn) {
    var step = btn.getAttribute("data-ladder");
    var was = btn.getAttribute("aria-expanded") === "true";
    closeCrumbMenu();
    closeLadderMenu();
    if (was) return;
    var r = parse(location.hash), c = chain(r);
    var items = ladderItems(step, r, c);
    if (!items.length) return;
    var m = document.createElement("div");
    m.id = "ladmenu";
    m.setAttribute("role", "menu");
    var CAP = 80;
    function renderItems(q) {
      var tok = String(q || "").toLowerCase().trim().split(/\s+/).filter(Boolean);
      var hit = !tok.length ? items : items.filter(function (x) {
        var hay = (x.label + " " + (x.sub || "")).toLowerCase();
        for (var i = 0; i < tok.length; i++) if (hay.indexOf(tok[i]) < 0) return false;
        return true;
      });
      var shown = hit.slice(0, CAP);
      var listEl = m.querySelector(".ladlist");
      if (!listEl) return;
      listEl.innerHTML = shown.map(function (x) {
        return '<a role="menuitem" href="' + esc(x.href) + '"' + (x.cur ? ' class="cur"' : "") + '>' +
          '<span class="ladl">' + esc(x.label) + "</span>" + (x.sub ? '<span class="lads">' + esc(x.sub) + "</span>" : "") + "</a>";
      }).join("") + (hit.length > CAP ? '<div class="ladmore">Showing ' + CAP + " of " + hit.length + ", type to filter</div>" :
        !hit.length ? '<div class="ladmore">No matching items</div>' : "");
    }
    m.innerHTML = (items.length > 10 ? '<div class="ladsearch"><input type="search" class="ladq" placeholder="Filter ' + esc(step.toLowerCase()) + 's (' + items.length + ')..." aria-label="Filter ' + esc(step) + '"></div>' : "") +
      '<div class="ladlist"></div>';
    renderItems("");
    var br = btn.getBoundingClientRect(), cr = $("crumbs").getBoundingClientRect();
    var left = br.left - cr.left;
    if (cr.width && left + 290 > cr.width - 8) left = Math.max(8, br.right - cr.left - 290);
    m.style.left = left + "px";
    m.style.top = (br.bottom - cr.top + 4) + "px";
    $("crumbs").appendChild(m);
    btn.setAttribute("aria-expanded", "true");
    var inp = m.querySelector && m.querySelector(".ladq");
    if (inp && inp.addEventListener) {
      inp.addEventListener("input", function () { renderItems(inp.value); });
      inp.addEventListener("keydown", function (e) {
        if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); closeLadderMenu(); btn.focus(); }
        else if (e.key === "Enter") {
          var first = m.querySelector(".ladlist a");
          if (first) { e.preventDefault(); go(first.getAttribute("href")); closeLadderMenu(); }
        }
      });
      inp.focus();
    } else {
      var first = m.querySelector && m.querySelector(".ladlist a");
      if (first) first.focus();
    }
  }
  function crumbMenu() {
    if ($("crmenu") && $("crmenu").parentNode) { closeCrumbMenu(); return; }
    var b = $("crumbs").querySelector ? $("crumbs").querySelector(".crmore") : null;
    if (!b || !CRUMBS) return;
    var m = document.createElement("div");
    m.id = "crmenu";
    m.setAttribute("role", "menu");
    m.innerHTML = CRUMBS.c.slice(1, CRUMBS.k + 1).map(function (x) {
      return '<a role="menuitem" href="' + esc(x.href) + '">' + esc(x.label) + "</a>";
    }).join("");
    var r = b.getBoundingClientRect(), cr = $("crumbs").getBoundingClientRect();
    m.style.left = (r.left - cr.left) + "px";
    m.style.top = (r.bottom - cr.top + 4) + "px";
    $("crumbs").appendChild(m);
    b.setAttribute("aria-expanded", "true");
    var first = m.querySelector && m.querySelector("a");
    if (first) first.focus();
  }
  function renderCrumbs(c, r) {
    CRUMBS = { c: c, k: 0 };
    var on = outlineShown();
    var html = isCanvas() ? "" : '<button type="button" id="outline-btn" data-outline="1" aria-controls="outline" aria-pressed="' + (on ? "true" : "false") +
      '" title="' + (on ? "Hide" : "Show") + ' the outline (O)">' + OUTLINE_ICON + "<span>Outline</span></button>";
    html += '<div class="path">' + crumbPath(c, 0) + "</div>";
    html += c.length > 1 ? '<span class="up"><kbd>Esc</kbd> <a href="' + esc(c[c.length - 2].href) + '">up one level</a></span>' : "";
    var here = levelName(r);
    var steps = LADDER[modeOf(r)].filter(function (n) { return n !== "Program" || HAS_PROGRAM; });
    if (r.t === "symbol") steps[steps.length - 1] = here;
    // each level above this one links to the nearest place of that kind on the way here
    function stepOf(x) {
      if (x.level === "concept") return conceptLevel(x.id);
      return { overview: "Overview", layers: "Layers", layer: "Layer", file: "File", root: "Root", folder: "Folder" }[x.level] || (x.level === "function" ? kindName(D.symbols[x.sym]) : "");
    }
    var at = {};
    c.slice(0, -1).forEach(function (x) { at[stepOf(x)] = x.href; });
    if (r.t === "file" || r.t === "code" || r.t === "raw" || r.t === "symbol") delete at[here];
    html += '<div class="ladder" title="The levels of this view; click any level to jump there">' + steps.map(function (n) {
      if (n === here) {
        var sibs = ladderItems(n, r, c);
        if (sibs.length > 1) return '<button type="button" class="ladbtn on" data-ladder="' + esc(n) + '" aria-haspopup="menu" aria-expanded="false" title="Switch ' + esc(n.toLowerCase()) + ' (' + sibs.length + ')">' + esc(n) + " &#9662;</button>";
        return '<span class="on">' + esc(n) + "</span>";
      }
      if (at[n]) return '<a href="' + esc(at[n]) + '" title="Up to this ' + esc(n.toLowerCase()) + '">' + esc(n) + "</a>";
      var items = ladderItems(n, r, c);
      if (items.length === 1) return '<a href="' + esc(items[0].href) + '" title="Go to ' + esc(items[0].label) + '">' + esc(n) + "</a>";
      if (items.length > 1) return '<button type="button" class="ladbtn" data-ladder="' + esc(n) + '" aria-haspopup="menu" aria-expanded="false" title="Jump to a ' + esc(n.toLowerCase()) + ' (' + items.length + ')">' + esc(n) + "</button>";
      return '<span class="off">' + esc(n) + "</span>";
    }).join("<i>&rsaquo;</i>") + "</div>";
    if (isCanvas()) html += '<button type="button" id="sheet-btn" data-sheet="1" aria-controls="side" aria-pressed="' + (SHEET ? "true" : "false") +
      '" title="' + (SHEET ? "Hide" : "Show") + ' the details (i)">' + SHEET_ICON + "<span>Details</span></button>";
    $("crumbs").innerHTML = html;
    fitCrumbs();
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
  // below 1100 px the page has two columns and the outline opens over the code as a drawer, closed
  // at first; the saved preference is for wide windows
  var NARROW_OPEN = false;
  function isNarrow() { return (window.innerWidth || 1400) < 1100; }
  function outlineShown() { return isNarrow() ? NARROW_OPEN : SET.outline; }
  function applyOutline() {
    var on = outlineShown();
    if (document.body && document.body.classList) {
      document.body.classList.toggle("no-outline", !on);
      document.body.classList.toggle("narrow", isNarrow());
    }
    var o = $("outline");
    if (o && o.setAttribute) o.setAttribute("aria-hidden", on ? "false" : "true");
    var b = $("outline-btn");
    if (b && b.setAttribute) {
      b.setAttribute("aria-pressed", on ? "true" : "false");
      b.setAttribute("title", (on ? "Hide" : "Show") + " the outline (O)");
    }
  }
  // the right pane can fold to a thin strip, so the code gets the width; the choice is kept
  function applyPanel() {
    var cv = isCanvas();
    if (document.body && document.body.classList) document.body.classList.toggle("no-panel", !SET.panel && !cv);
    var b = $("panel-btn");
    if (b && b.setAttribute) {
      if (cv) {
        // in the canvas layout the pane is the side sheet, and this button closes it
        b.removeAttribute("aria-pressed");
        b.setAttribute("aria-expanded", "true");
        b.setAttribute("title", "Close the details (Esc or i)");
        b.setAttribute("aria-label", "Close the details");
        b.innerHTML = "&times;";
      } else {
        b.setAttribute("aria-label", (SET.panel ? "Hide" : "Show") + " explanation pane");
        b.setAttribute("aria-pressed", SET.panel ? "false" : "true");
        b.setAttribute("aria-expanded", SET.panel ? "true" : "false");
        b.setAttribute("title", (SET.panel ? "Hide" : "Show") + " the explanation pane ( ] )");
        b.innerHTML = SET.panel ? "&rsaquo;" : "&lsaquo;";
      }
    }
    var p = $("panel");
    if (p && p.setAttribute) p.setAttribute("aria-hidden", SET.panel || cv ? "false" : "true");
    var t = $("side") && $("side").querySelector ? $("side").querySelector(".sidet") : null;
    if (t) t.textContent = cv ? "Details" : "Explanation";
  }
  function togglePanel() {
    SET.panel = !SET.panel;
    savePrefs();
    applyPanel();
    applyVopts();
    if ($("vopt") && !$("vopt").hidden) $("vopt").innerHTML = voptHtml();
    logEv("toggle", "panel", { on: SET.panel });
    if (DG) setupDiagram(DG.view); else if (CODE) { placeNotes(); syncMargin(); }
  }
  function toggleOutline() {
    if (isNarrow()) NARROW_OPEN = !NARROW_OPEN;
    else { SET.outline = !SET.outline; savePrefs(); }
    applyOutline();
    logEv("toggle", "outline", { on: outlineShown() });
    // the middle pane changed width: fit the diagram again
    if (DG) setupDiagram(DG.view);
  }

  function buildOutline() {
    function fileLi(p) {
      var f = FILES[p];
      return '<li class="file" data-rvt="file:' + esc(p) + '"><a href="#f/' + esc(p) + '" data-o="f:' + esc(p) + '" title="' +
        esc(p + (f && f.plain ? ": " + firstLine(f.plain) : "")) + '">' + diffMarkHtml(p) + revDotHtml("file:" + p) + esc(base(p)) + "</a></li>";
    }
    function conceptFiles(id) {
      var c = D.concepts[id];
      if (!c) return [];
      var out = (c.members || []).slice();
      (c.children || []).forEach(function (ch) { out = out.concat(conceptFiles(ch)); });
      return out;
    }
    function conceptLi(id) {
      var c = D.concepts[id];
      var inner = c.children.map(conceptLi).join("") + c.members.map(fileLi).join("");
      var n = c.children.length + c.members.length;
      var what = [];
      if (c.children.length) what.push(plural(c.children.length, "part"));
      if (c.members.length || !c.children.length) what.push(plural(c.members.length, "file"));
      var ru = revRollupHtml(conceptFiles(id));
      return '<li data-rvt="concept:' + esc(id) + '"><details data-c="' + esc(id) + '"><summary><a href="#c/' + esc(id) + '" data-o="c:' + esc(id) +
        '" title="' + esc(firstLine(c.plain)) + '">' + revDotHtml("concept:" + id) + esc(c.title) + "</a>" + ru +
        (n ? '<span class="count" title="' + esc(what.join(" and ")) + '">' + n + "</span>" : "") + "</summary><ul>" + inner + "</ul></details></li>";
    }
    function layerLi(id) {
      var l = D.layers[id];
      var libs = Object.keys(l.external || {});
      // a layer of libraries outside the repository has no files to count: say where it is instead
      if (!l.members.length && libs.length)
        return '<li data-rvt="layer:' + esc(id) + '"><details data-l="' + esc(id) + '"><summary><a href="#l/' + esc(id) + '" data-o="l:' + esc(id) +
          '" title="' + esc(firstLine(l.plain)) + '">' + revDotHtml("layer:" + id) + esc(l.title) + '</a><span class="outside">outside this repository</span></summary><ul>' +
          libs.map(function (x) { return '<li class="file lib">' + esc(x) + "</li>"; }).join("") + "</ul></details></li>";
      var ru = revRollupHtml(l.members || []);
      return '<li data-rvt="layer:' + esc(id) + '"><details data-l="' + esc(id) + '"><summary><a href="#l/' + esc(id) + '" data-o="l:' + esc(id) +
        '" title="' + esc(firstLine(l.plain)) + '">' + revDotHtml("layer:" + id) + esc(l.title) + "</a>" + ru + '<span class="count" title="' + esc(plural(l.members.length, "file")) + '">' + l.members.length +
        "</span></summary><ul>" + l.members.map(fileLi).join("") + "</ul></details></li>";
    }
    outlineMode = MODE;
    if (MODE === "stats") {
      $("outline").innerHTML = '<p class="ohead">Statistics</p><ul class="ixo">' +
        '<li><a href="#stats" class="cur">Overview &amp; coverage</a></li>' +
        '<li><a href="#reviews">Review progress</a></li>' +
        (D.docs.length ? '<li><a href="#docs">Project docs (' + D.docs.length + ")</a></li>" : "") + "</ul>";
      return;
    }
    if (MODE === "docs") {
      $("outline").innerHTML = '<p class="ohead">Project documentation (' + D.docs.length + ')</p><ul class="ixo">' +
        D.docs.map(function (doc) {
          return '<li data-rvt="doc:' + esc(doc.path) + '"><a href="#doc/' + esc(doc.path) + '" data-o="doc:' + esc(doc.path) + '" title="' + esc(doc.path) + '">' +
            revDotHtml("doc:" + doc.path) + esc(doc.title || doc.path) + "</a></li>";
        }).join("") + "</ul>";
      return;
    }
    if (MODE === "reviews") {
      var stCounts = revStatusCounts();
      $("outline").innerHTML = '<p class="ohead">Review filter</p><ul class="ixo">' +
        [["all", "All items", stCounts.total], ["question", "Questions", stCounts.question], ["suspect", "Suspect", stCounts.suspect],
         ["follow_up", "Follow-up", stCounts.follow_up], ["reviewed", "Reviewed", stCounts.reviewed], ["stale", "Changed", stCounts.stale]].map(function (x) {
          return '<li><a href="#reviews" data-rvqfilt="' + x[0] + '"' + (REV.qFilter === x[0] ? ' class="cur"' : "") + ">" + x[1] +
            '</a><span class="count">' + x[2] + "</span></li>";
        }).join("") + "</ul>";
      return;
    }
    if (MODE === "diff") {
      var ds = (D.diff && D.diff.summary) || {};
      var dkn = (D.diff && D.diff.knowledge) || {};
      var fTot = (ds.files_added || 0) + (ds.files_modified || 0) + (ds.files_removed || 0) + (ds.files_renamed || 0);
      var sTot = (ds.symbols_added || 0) + (ds.symbols_modified || 0) + (ds.symbols_removed || 0) + (ds.symbols_moved || 0);
      var dTot = (ds.edges_added || 0) + (ds.edges_removed || 0) + (ds.layer_breaks_added || 0) + (ds.layer_breaks_removed || 0);
      var kTot = (ds.stale_items || 0) + (ds.orphaned_notes || 0) + diffAffectedReviews().length +
        (dkn.affected_concepts || []).length + (dkn.affected_layers || []).length;
      $("outline").innerHTML = '<p class="ohead">Commit diff</p><ul class="ixo">' +
        [["files", "Files", fTot], ["symbols", "Symbols", sTot], ["deps", "Dependencies & layers", dTot], ["knowledge", "Knowledge & reviews", kTot]].map(function (x) {
          return '<li><a href="#diff" data-dftab="' + x[0] + '"' + (DIFF_STATE.tab === x[0] ? ' class="cur"' : "") + ">" + x[1] +
            '</a><span class="count">' + x[2] + "</span></li>";
        }).join("") + "</ul>";
      return;
    }
    if (MODE === "trace") {
      $("outline").innerHTML = '<p class="ohead">Trace Explorer</p><ul class="ixo">' +
        [["impact", "Impact (Blast Radius)"], ["path", "Find Path (A \u2192 B)"]].map(function (x) {
          return '<li><a href="#trace" data-trmode="' + x[0] + '"' + (TRACE_STATE.mode === x[0] ? ' class="cur"' : "") + ">" + x[1] + "</a></li>";
        }).join("") + "</ul>";
      return;
    }
    if (MODE === "tours") {
      var ts = D.tours || [];
      $("outline").innerHTML = '<p class="ohead">Guided Tours (' + ts.length + ')</p><ul class="ixo">' +
        ts.map(function (t) {
          return '<li><a href="#tour/' + esc(encodeURIComponent(t.id)) + '" data-gtstart="' + esc(t.id) + '">' + esc(t.title) +
            '</a><span class="count">' + (t.steps ? t.steps.length : 0) + "</span></li>";
        }).join("") + "</ul>";
      return;
    }
    if (MODE === "index") {
      var ks = ixKinds();
      $("outline").innerHTML = '<p class="ohead">Index: kinds of item</p><ul class="ixo">' + ks.map(function (x) {
        return '<li><a href="#I" data-ixkind="' + esc(x.id) + '"' + (IX.kind === x.id ? ' class="cur"' : "") + ">" + esc(x.label) +
          '</a><span class="count">' + x.n + "</span></li>";
      }).join("") + "</ul>";
      return;
    }
    if (MODE === "files") {
      var folderLi = function (d) {
        var v = D.views["d/" + d];
        if (!v) return "";
        var pre = d ? d + "/" : "";
        var kids = (v.nodes || []).filter(function (n) { return /^#d\//.test(n.href); }).map(function (n) { return n.href.slice(3); });
        var fl = D.files.filter(function (f) { return dirOf(f.path) === d; }).map(function (f) { return f.path; }).sort();
        var inner = kids.map(function (k) { return folderLi(k, d); }).join("") + fl.map(fileLi).join("");
        var par = arguments.length > 1 ? arguments[1] : "", lab = par && d.indexOf(par + "/") === 0 ? d.slice(par.length + 1) : d;
        var fRu = revRollupHtml(folderFiles(d).map(function (x) { return x.path; }));
        return '<li data-rvt="folder:' + esc(d) + '"><details data-d="' + esc(d) + '"><summary><a href="#d/' + esc(d) + '" data-o="d:' + esc(d) + '" title="' + esc(folderTitle(d)) + '">' +
          revDotHtml("folder:" + d) + esc(lab) + "/</a>" + fRu + '<span class="count" title="' + esc(plural(kids.length + fl.length, "item")) + '">' + (kids.length + fl.length) +
          "</span></summary><ul>" + inner + "</ul></details></li>";
      };
      var rootV = D.views["d/"];
      var tops = rootV ? (rootV.nodes || []).filter(function (n) { return /^#d\//.test(n.href); }).map(function (n) { return n.href.slice(3); }) : [];
      var topf = D.files.filter(function (f) { return dirOf(f.path) === ""; }).map(function (f) { return f.path; }).sort();
      $("outline").innerHTML = '<p class="ohead">Files: folders and files</p>' + revOutlineFilterHtml() + '<ul><li><a href="#d/" data-o="d:"><b>' + esc(D.project.title) + "</b></a></li>" +
        tops.map(folderLi).join("") + topf.map(fileLi).join("") + "</ul>";
      applyOutlineRevFilter();
      return;
    }
    if (MODE === "build") {
      $("outline").innerHTML = '<p class="ohead">Architecture: layers, top to bottom</p>' + revOutlineFilterHtml() + '<ul><li><a href="#L" data-o="L"><b>All layers</b></a></li>' +
        D.layer_order.map(layerLi).join("") + "</ul>";
      applyOutlineRevFilter();
      return;
    }
    var top = SINGLE_ROOT ? "" : '<li><a href="#" data-o="top"><b>' + esc(D.project.title) + "</b></a></li>";
    $("outline").innerHTML = (HAS_LAYERS ? '<p class="ohead">Concepts: stages and groups</p>' : "") + revOutlineFilterHtml() +
      "<ul>" + top + D.roots.map(conceptLi).join("") + "</ul>";
    applyOutlineRevFilter();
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
      if (x.dir != null) {
        var dd = root.querySelector('details[data-d="' + cssq(x.dir) + '"]');
        if (dd) dd.open = true;
        var ad = root.querySelector('a[data-o="d:' + cssq(x.dir) + '"]');
        if (ad) ad.classList.add("onpath");
        key = "d:" + x.dir;
      }
    });
    if (r.t === "top") key = "top";
    if (r.t === "layers") key = "L";
    var cur = r.t === "diff"
      ? root.querySelector('a[data-dftab="' + cssq(DIFF_STATE.tab || "files") + '"]')
      : (r.t === "trace"
        ? root.querySelector('a[data-trmode="' + cssq(TRACE_STATE.mode || "impact") + '"]')
        : (key && root.querySelector('a[data-o="' + cssq(key) + '"]')));
    if (cur) {
      cur.classList.add("cur");
      if (cur.scrollIntoView) cur.scrollIntoView({ block: "nearest" });
    }
  }
  function cssq(s) { return String(s).replace(/["\\]/g, "\\$&"); }

  // ------------------------------------------------------------------ math
  // an equation as a card; its code tag ([IM label]) shows on hover, or always with "show labels"
  function pdfLink(e) {
    if (!D.pdf) return "";
    var frag = e.dest ? "#nameddest=" + e.dest : (e.page ? "#page=" + e.page : "");
    return '<a href="' + esc(D.pdf + frag) + '" target="_blank" title="Opens the notes PDF' +
      (e.page ? " (page " + esc(e.page) + ")" : "") + '">PDF' + (e.page ? ", p. " + esc(e.page) : "") + "</a>";
  }
  function eqBlock(label, focus) {
    var e = D.math[label];
    var iml = '<span class="iml">' + esc(tagOf(label)) + "</span>";
    if (!e || e.missing) return '<div class="eq" title="' + esc(tagOf(label)) + '"><div class="eqh"><b>' + esc(tagOf(label)) + '</b></div><p class="muted small">' +
      (e ? "This label is not in the notes." : "No notes were given to this build.") + "</p></div>";
    var head = '<div class="eqh"><span>' + (e.number && e.kind === "equation" ? "<b>(" + esc(e.number) + ")</b> " : "") +
      esc(eqName(e.target || label)) + "</span>" + (D.pdf ? "<span>" + pdfLink(e) + "</span>" : "") + "</div>";
    var body;
    if (e.img) body = eqImg(e, label);
    else body = '<pre title="This equation did not render; its LaTeX source is shown">' + esc(e.tex || "") + "</pre>";
    return '<div class="eq' + (focus ? " focus" : "") + '" data-eq="' + esc(label) + '" title="' + esc(e.section || "") + '">' + head + body + iml + "</div>";
  }
  // Math typesetting rules (the build sets all math in TeX at 10 pt, so sizes are known in pt):
  // 1. Every piece of math is sized in em of the text around it: 10 pt of TeX is EQ_SCALE em, inline
  //    math sits on the text's baseline (its depth comes from the build). This holds wherever math
  //    appears: descriptions, the right pane, hovers, margin notes, the lookup pane and the canvas.
  // 2. A display equation wider than its container breaks where the markup allows. The build cuts it
  //    at its top level only (never inside braces, so never in a fraction, a script or a \text, nor
  //    inside brackets, \left...\right pairs, absolute values or environments such as cases), with
  //    four kinds of break: between equations (sep: a comma or semicolon with a relation on both
  //    sides, or a \quad or \qquad), before a relation (rel), before a binary plus or minus (bin),
  //    and after any other comma or at a quad after a label such as "lambda = 0:" (comma, lab). A line that does not fit breaks between its equations
  //    first: each equation then starts a line of its own, flush left, and stays whole when it fits.
  //    Only an equation that alone is too wide breaks inside: before its relations (its left side
  //    starts the line, so a left side never ends a line with its relation on the next), then inside
  //    a part between relations that alone is too wide (at its plus and minus signs), then inside a
  //    part between signs that alone is too wide (at its commas). Continuation lines are indented.
  //    A gathered or aligned block breaks line by line.
  // 3. A block (aligned, gathered, cases) is first shown whole and may shrink to EQ_MIN (85 percent)
  //    of the surrounding size; only when it would need to be smaller does it break as in rule 2.
  // 4. An equation (or a piece) that is still too wide shrinks, to no less than EQ_MIN of the
  //    surrounding size; past that it scrolls sideways, inside the equation only.
  var EQ_SCALE = 1.05, EQ_EM = EQ_SCALE / 10, EQ_MIN = 0.85;
  function emw(pt) { return (pt * EQ_EM).toFixed(3) + "em"; }
  // the space TeX puts before a relation (5 mu) or a binary operator (4 mu), in pt of the 10 pt set:
  // a piece's image is cut at its ink, so the space before its first sign is added here
  // (and after a comma, 3 mu)
  var EQ_LEAD = { rel: 50 / 18, bin: 40 / 18, comma: 30 / 18 };
  function eqImg(e, label) {
    if (e.pieces) {
      // lines (eql) hold equations (eqe), which hold the parts between relations (eqa), which hold
      // the parts between signs (eqb), which hold the pieces between commas; a line that does not fit
      // sets each equation on lines of its own, and a part wraps inside only when it alone is too
      // wide (eqFit marks both). A block also carries its whole image (eqw), preferred while it fits.
      var O = '<span class="eqe"><span class="eqa"><span class="eqb">', C = "</span></span></span>";
      return '<div class="eqimg eqflow' + (e.left ? " eqleft" : "") + '" role="img" aria-label="' + esc(e.tex || label) + '">' +
        (e.whole ? '<img class="eq1 eqw" alt="" src="' + e.whole.img + '" style="width:' + emw(e.whole.w) + '">' : "") +
        '<div class="eql">' + O + e.pieces.map(function (p, i) {
          var lead = p.k === "line" ? C + '</div><div class="eql">' + O :
            p.k === "sep" ? C + '<span class="eqgap" style="width:' + (p.g * EQ_SCALE).toFixed(3) + 'em"></span><wbr>' + O :
            p.k === "rel" ? '</span></span><wbr><span class="eqa"><span class="eqb">' :
            p.k === "bin" ? '</span><wbr><span class="eqb">' :
            p.k === "lab" ? '<span class="eqgap" style="width:' + (p.g * EQ_SCALE).toFixed(3) + 'em"></span><wbr>' : i ? "<wbr>" : "";
          return lead + '<img class="eqp" alt="" src="' + p.img + '" style="width:' + emw(p.w) + ";vertical-align:-" + emw(p.d) + (EQ_LEAD[p.k] ? ";margin-left:" + emw(EQ_LEAD[p.k]) : "") + '">';
        }).join("") + C + "</div></div>";
    }
    return '<div class="eqimg"><img class="eq1" alt="' + esc(e.tex || label) + '" src="' + e.img + '"' + (e.w ? ' style="width:' + emw(e.w) + '"' : "") + "></div>";
  }
  // inline math: the same em rule, on the baseline of the text (the depth comes from the build)
  function mathHtml(tex) {
    var m = (D.imath || {})[tex];
    if (!m || !m.img) return '<span class="texsrc">' + esc(tex) + "</span>";
    return '<img class="imath" alt="' + esc(tex) + '" src="' + m.img + '" style="width:' + emw(m.w) + ";vertical-align:-" + emw(m.d) + '">';
  }
  // apply rules 2 to 4 to every display equation under root
  function eqFit(root) {
    if (!root || !root.querySelectorAll) return;
    Array.prototype.forEach.call(root.querySelectorAll(".eqimg"), function (box) {
      if (!box.querySelector("img.eqp, img.eq1")) return;
      var lines = box.querySelectorAll(".eql");
      box.style.fontSize = "";
      box.classList.remove("scroll", "atend", "whole", "noind");
      var room = box.clientWidth;
      if (!room) return;
      // rule 3: a block shown whole while it fits at EQ_MIN or more
      var whole = box.querySelector("img.eqw");
      if (whole) {
        box.classList.add("whole");
        var ww = whole.offsetWidth;
        if (ww <= room + 1) return;
        if (room / ww >= EQ_MIN) { box.style.fontSize = (100 * room / ww).toFixed(1) + "%"; return; }
        box.classList.remove("whole");
      }
      function marks() {
        // the widths are measured with every part unbroken (all on one row), then a line too wide
        // is split into its equations (split) and the parts too wide are opened (brk)
        var parts = box.querySelectorAll(".eqe, .eqa, .eqb");
        Array.prototype.forEach.call(parts, function (c) { c.classList.remove("brk"); });
        Array.prototype.forEach.call(lines, function (l) { l.classList.remove("split"); l.classList.add("measure"); });
        var wide = Array.prototype.filter.call(parts, function (c) { return c.offsetWidth > room; });
        var split = Array.prototype.filter.call(lines, function (l) { return l.scrollWidth > room + 1; });
        Array.prototype.forEach.call(lines, function (l) { l.classList.remove("measure"); });
        split.forEach(function (l) { l.classList.add("split"); });
        wide.forEach(function (c) { c.classList.add("brk"); });
      }
      marks();
      var over = box.scrollWidth;
      if (over > room + 1) {
        box.style.fontSize = (100 * Math.max(EQ_MIN, room / over)).toFixed(1) + "%";
        marks();
      }
      // continuation lines lose their indent before the equation scrolls
      if (box.scrollWidth > room + 1 && box.querySelector(".eql.split")) { box.classList.add("noind"); marks(); }
      if (box.scrollWidth <= room + 1) return;
      box.classList.add("scroll");
      box.scrollLeft = 0;
      if (!box._sc) { box._sc = 1; box.addEventListener("scroll", function () { box.classList.toggle("atend", box.scrollLeft + box.clientWidth >= box.scrollWidth - 2); }); }
    });
  }
  // the name of an equation: the short title its label gives (solvers.slepc_eps:shift_invert is
  // "Shift invert")
  function eqName(label) {
    var s = String(label);
    s = s.indexOf(":") >= 0 ? s.slice(s.lastIndexOf(":") + 1) : s.slice(s.lastIndexOf(".") + 1);
    s = s.replace(/[_\-]+/g, " ").trim();
    return s ? s.charAt(0).toUpperCase() + s.slice(1) : label;
  }
  // the math of a place: the sections of the notes as one line, the equations as cards
  function eqSection(labels, title) {
    labels = (labels || []).filter(function (x, i, a) { return a.indexOf(x) === i; });
    if (!labels.length) return "";
    var secs = labels.filter(function (l) { return D.math[l] && D.math[l].kind === "section"; });
    var eqs = labels.filter(function (l) { return secs.indexOf(l) < 0; });
    var h = "<h3>" + esc(title || "The math") + ' <a href="#" class="labtog" data-imlabels="1">' + (SET.imlabels ? "hide labels" : "show labels") + "</a></h3>";
    if (secs.length) {
      h += '<p class="small secs">In the notes: ' + secs.map(function (l) {
        var e = D.math[l], name = (e.number ? e.number + " " : "") + (e.section || l), p = pdfLink(e);
        var t = '<span class="secn" title="' + esc(tagOf(l)) + '">' + esc(name) + '<span class="iml"> ' + esc(tagOf(l)) + "</span></span>";
        return p ? p.replace(/>PDF[^<]*</, ">" + t + "<") : t;
      }).join("; ") + "</p>";
    }
    return h + eqs.map(function (l) { return eqBlock(l); }).join("");
  }
  function showEquation(label) { lkOpen("eq:" + label, false); }

  // ------------------------------------------------------------------ panel
  function conceptPanel(id) {
    var c = D.concepts[id];
    var h = "";
    var par = conceptPath(id).slice(0, -1);
    if (par.length) h += '<p class="small where"><span class="tagx">part of</span> ' + par.map(function (p) {
      return '<a href="#c/' + esc(p) + '">' + esc(D.concepts[p].title) + "</a>";
    }).join(" &rsaquo; ") + "</p>";
    h += eqSection(c.math);
    var flowsIn = D.flows.filter(function (f) { return f.to === id; });
    var flowsOut = D.flows.filter(function (f) { return f.from === id; });
    if (flowsIn.length || flowsOut.length) {
      h += "<h3>What goes in and out</h3><ul class=\"plain\">";
      flowsIn.forEach(function (f) {
        h += '<li>in from <a href="#c/' + esc(f.from) + '">' + esc(D.concepts[f.from].title) + '</a>: <span class="flowlab">' + rich(f.label) + "</span></li>";
      });
      flowsOut.forEach(function (f) {
        h += '<li>out to <a href="#c/' + esc(f.to) + '">' + esc(D.concepts[f.to].title) + '</a>: <span class="flowlab">' + rich(f.label) + "</span></li>";
      });
      h += "</ul>";
    }
    if (c.children.length) {
      h += "<h3>Parts (" + c.children.length + ")</h3><ul class=\"plain\">" + c.children.map(function (k) {
        var x = D.concepts[k];
        return '<li><a href="#c/' + esc(k) + '">' + esc(x.title) + '</a><span class="ann"><br><span class="small muted">' + esc(firstLine(x.plain)) + "</span></span></li>";
      }).join("") + "</ul>";
    }
    if (c.members.length && c.children.length) { // a group's files are already the tiles in the centre
      h += "<h3>Files (" + c.members.length + ")</h3><ul class=\"plain\">" + c.members.map(function (p) {
        var f = FILES[p];
        return '<li><a href="#f/' + esc(p) + '">' + esc(p) + "</a>" + staleTag(f) + '<span class="ann"><br><span class="small muted">' +
          esc(firstLine(f && f.plain)) + "</span></span></li>";
      }).join("") + "</ul>";
    }
    var v = D.views["c/" + id];
    if (v && v.ends && (v.ends.usedby.length || v.ends.uses.length)) h += '<h3>Outside this level</h3><div class="pends">' + endsLine(v) + "</div>";
    if (v) h += linkList(v);
    if (SINGLE_ROOT && id === SINGLE_ROOT) h += entryFlowsPanel();
    return h || '<p class="muted small">Nothing more to show here.</p>';
  }
  function entryFlowsPanel() {
    var list = (D.entry_flows || []).map(function (id) { return D.symbols[id]; }).filter(Boolean);
    if (!list.length) return "";
    return '<h3>Key execution flows (' + list.length + ')</h3><ul class="plain">' + list.map(function (s) {
      var fp = D.files[s.f] ? base(D.files[s.f].path) : "";
      return '<li><a href="#s/' + s.id + '?flow=1">' + esc(sname(s)) + '</a> <span class="small muted">' + esc(fp) + "</span>" +
        (s.p ? '<span class="ann"><br><span class="small muted">' + esc(firstLine(s.p)) + "</span></span>" : "") + "</li>";
    }).join("") + "</ul>";
  }
  function topPanel() {
    var v = D.views[""];
    return entryFlowsPanel() + (v ? linkList(v) : "") + commitInfo();
  }
  function when(t) {
    var m = /^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2})/.exec(String(t || ""));
    return '<span class="nowrap">' + esc(m ? m[1] + " " + m[2] + (/(\+00:00|Z)$/.test(t) ? " UTC" : "") : t || "") + "</span>";
  }
  function commitInfo() {
    var p = D.project;
    var c = (p.commit || "").slice(0, 12);
    return '<h3>This snapshot</h3><p class="small">' +
      (c ? 'Commit <code>' + esc(c) + "</code>" + (p.branch ? " on " + esc(p.branch) : "") + (p.dirty ? " (some files differed from the commit)" : "") + ", indexed " : "Indexed ") +
      when(p.indexed_at) + ".</p>";
  }
  // a local link to the working copy only when the indexed checkout is a lasting place (never a
  // temporary or scratch folder). The page carries the checkout's path only when built with
  // --keep-root (the path names the builder's folders, so a published page leaves it out).
  function workingCopy(f) {
    var root = String(D.project.root || "");
    if (!root || /(^|\/)(tmp|private\/tmp|var\/folders|scratchpad)(\/|$)/.test(root)) return null;
    return "file://" + root + "/" + f.path;
  }
  function filePanel(f) {
    var h = wherePanel(f);
    if (f.unindexed) h += '<p class="small muted">Not indexed (no symbols or call links): the text is the file as it was at build time.</p>';
    else h += '<p class="small"><a class="tr-jump" href="#trace/impact/f/' + esc(encodeURIComponent(f.path)) + '">Trace blast radius &amp; paths &rarr;</a></p>';
    var syms = SYMS_BY_FILE[f.i] || [];
    var labels = (f.math || []).slice();
    syms.forEach(function (s) { (s.m || []).forEach(function (l) { labels.push(l); }); });
    h += eqSection(labels, "The math in this file");
    var outline = syms.filter(function (s) { return s.o || s.p; });
    if (outline.length) {
      h += "<h3>Defined here (" + outline.length + ")</h3><ul class=\"plain\">" + outline.map(function (s) {
        return '<li><a href="#s/' + s.id + '">' + esc(s.q) + '</a> <span class="tagx">' + esc(kindName(s).toLowerCase()) + "</span>" +
          staleTag(s) + (s.p ? '<span class="ann"><br><span class="small muted">' + esc(firstLine(s.p)) + "</span></span>" : "") + "</li>";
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
    var h = "<h3>Layer breaks (" + D.layer_breaks.length + ")</h3>" +
      (D.layer_breaks.length ? breakList(D.layer_breaks) : '<p class="small">None: every layer uses only the layers below it.</p>');
    h += "<h3>Layers</h3><ul class=\"plain\">" + D.layer_order.map(function (id) {
      var l = D.layers[id];
      return '<li><a href="#l/' + esc(id) + '">' + esc(l.title) + "</a>" + (l.side ? ' <span class="tagx">at the side</span>' : "") +
        '<span class="ann"><br><span class="small muted">' + esc(firstLine(l.plain)) + "</span></span></li>";
    }).join("") + "</ul>";
    return h + (D.views.L ? linkList(D.views.L) : "") + commitInfo();
  }
  function layerPanel(id) {
    var l = D.layers[id];
    var h = "";
    var links = (D.views.L && D.views.L.links) || [];
    function li(x, other) {
      var o = D.layers[other.slice(6)];
      return '<li><a href="#l/' + esc(other.slice(6)) + '">' + esc(o.title) + "</a> " +
        (x.brk ? '<span class="brk">layer break</span> ' : "") + '<span class="muted small">' +
        esc(x.libs ? x.libs.join(", ") + " (" + plural(x.files, "file") + ")" : depText(x)) + "</span></li>";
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
        return '<li><a href="#f/' + esc(p) + '">' + esc(p) + "</a>" + staleTag(f) + '<span class="ann"><br><span class="small muted">' +
          esc(firstLine(f && f.plain)) + "</span></span></li>";
      }).join("") + "</ul>";
    }
    var v = D.views["l/" + id];
    if (v) h += linkList(v);
    return h || '<p class="muted small">Nothing more to show here.</p>';
  }
  function rawLinks(f) {
    var wc = workingCopy(f);
    var noRoot = !D.project.root ? '<span class="muted">A link to the working copy needs a page built with <code>--keep-root</code>.</span> ' : "";
    if (!wc && !f.modified && !noRoot) return "";
    return '<h3>The file itself</h3><p class="small">' + (wc ? '<a href="' + esc(wc) + '" target="_blank">Open the working copy</a> ' : noRoot) +
      (f.modified ? '<span class="stale">The indexed text differed from the commit.</span>' : "") + "</p>";
  }
  function symbolPanel(s) {
    var f = D.files[s.f];
    var h = '<p class="small where"><span class="tagx">in</span> <a href="#f/' + esc(f.path) + '">' + esc(f.path) + "</a>, lines " + s.l + "&ndash;" + s.e +
      (s.d ? "" : " (declaration only)") + "</p>" +
      '<p class="small"><a class="tr-jump" href="#trace/impact/s/' + s.id + '">Trace callers &amp; paths &rarr;</a></p>';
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
  // the drawing of a view: with the off-page connectors when they are on and the view has them
  function vsvg(view) { return view.svg; }
  function escOn(view) { return vopt("outside") !== "off" && !!(view && !view.all && view.xnodes && view.xnodes.length); }
  // Off-page connectors, drawn by the page around the laid-out diagram: one small box per outside
  // item on the side where that item lies in the diagram of the level that shows both (a wide stage
  // leans to the left and right sides), in rows or columns that wrap so they always fit; each arrow
  // runs from the nearest edge of its inner box. fitK(w, h) gives the screen pixels per point at
  // which a drawing of w by h points would be shown, so the names are sized to fit at that scale.
  var SVGNS = "http://www.w3.org/2000/svg", XLNS = "http://www.w3.org/1999/xlink", MEASURE = null;
  function textW(s, px) {
    if (!MEASURE) { try { MEASURE = document.createElement("canvas").getContext("2d"); } catch (e) { MEASURE = null; } }
    if (!MEASURE || !MEASURE.measureText) return s.length * px * 0.56;
    var fam = "system-ui, sans-serif";
    try { fam = window.getComputedStyle(document.body).fontFamily || fam; } catch (e) { /* default */ }
    MEASURE.font = px + "px " + fam;
    return MEASURE.measureText(s).width;
  }
  // the lines of a name wrapped at maxW pixels, and the widest line
  function wrapText(s, px, maxW) {
    var words = String(s).split(/\s+/), lines = [], cur = "", w = 0;
    words.forEach(function (x) {
      var t = cur ? cur + " " + x : x;
      if (cur && textW(t, px) > maxW) { lines.push(cur); cur = x; } else cur = t;
    });
    if (cur) lines.push(cur);
    lines.forEach(function (l) { w = Math.max(w, textW(l, px)); });
    return { n: lines.length, w: w };
  }
  function svgEl(tag, attrs) {
    var e = document.createElementNS(SVGNS, tag);
    Object.keys(attrs || {}).forEach(function (k) { if (k === "href") e.setAttributeNS(XLNS, "xlink:href", attrs[k]); else e.setAttribute(k, attrs[k]); });
    return e;
  }
  function rrect(x, y, w, h, r) {
    return "M" + (x + r) + "," + y + "H" + (x + w - r) + "Q" + (x + w) + "," + y + " " + (x + w) + "," + (y + r) + "V" + (y + h - r) +
      "Q" + (x + w) + "," + (y + h) + " " + (x + w - r) + "," + (y + h) + "H" + (x + r) + "Q" + x + "," + (y + h) + " " + x + "," + (y + h - r) +
      "V" + (y + r) + "Q" + x + "," + y + " " + (x + r) + "," + y + "Z";
  }
  function graphShift(svg) {
    var g0 = svg.querySelector("g.graph");
    var tr = /translate\(\s*([-\d.]+)[\s,]+([-\d.]+)\s*\)/.exec(g0 ? g0.getAttribute("transform") || "" : "");
    return { g: g0, x: tr ? +tr[1] : 0, y: tr ? +tr[2] : 0 };
  }
  // the outline box of a Graphviz shape, from the numbers of its path or polygon
  function shapeBox(g) {
    var s = g && g.querySelector ? g.querySelector("path, polygon") : null;
    if (!s) return null;
    var nums = (s.getAttribute("d") || s.getAttribute("points") || "").match(/-?\d+(\.\d+)?/g);
    if (!nums || nums.length < 4) return null;
    var b = { x0: 1e9, y0: 1e9, x1: -1e9, y1: -1e9 };
    for (var i = 0; i + 1 < nums.length; i += 2) {
      var x = +nums[i], y = +nums[i + 1];
      b.x0 = Math.min(b.x0, x); b.x1 = Math.max(b.x1, x); b.y0 = Math.min(b.y0, y); b.y1 = Math.max(b.y1, y);
    }
    return b;
  }
  // "show everything": the summed arrows between clusters run straight from box edge to box edge, so
  // none loops around the drawing; Graphviz's own routes for them wander through the chips
  function allStraight(svg, view) {
    if (!view || !view.all || !svg.querySelector) return;
    var boxes = {};
    function box(id) {
      if (!(id in boxes)) { var g = svg.querySelector("g#" + id); boxes[id] = g ? shapeBox(g) : null; }
      return boxes[id];
    }
    function exit(b, cx, cy, dx, dy) {  // where the ray from the box centre along (dx, dy) leaves the rounded box
      var t = Math.min(dx ? (dx > 0 ? b.x1 - cx : b.x0 - cx) / dx : 1e9, dy ? (dy > 0 ? b.y1 - cy : b.y0 - cy) / dy : 1e9);
      var px = cx + dx * t, py = cy + dy * t;
      var r = Math.min(12, (b.x1 - b.x0) / 2, (b.y1 - b.y0) / 2);
      if (r > 1 && (px < b.x0 + r || px > b.x1 - r) && (py < b.y0 + r || py > b.y1 - r)) {
        var rcx = px < b.x0 + r ? b.x0 + r : b.x1 - r;
        var rcy = py < b.y0 + r ? b.y0 + r : b.y1 - r;
        var ox = cx - rcx, oy = cy - rcy, B = ox * dx + oy * dy, C = ox * ox + oy * oy - r * r, D2 = B * B - C;
        if (D2 >= 0) {
          var tr = -B + Math.sqrt(D2);
          if (tr > 0 && tr < t) return [cx + dx * tr, cy + dy * tr];
        }
      }
      return [px, py];
    }
    (view.edges || []).forEach(function (e, i) {
      if (!e.ka) return;
      var g = svg.querySelector("g#e" + i), p = g && g.querySelector("path");
      var a = box(e.ka), b = box(e.kb);
      if (!p || !a || !b) return;
      if (e.ks && e.ks !== e.ka) { var t = a; a = b; b = t; }
      var ax = (a.x0 + a.x1) / 2, ay = (a.y0 + a.y1) / 2, bx = (b.x0 + b.x1) / 2, by = (b.y0 + b.y1) / 2;
      var dx = bx - ax, dy = by - ay, L = Math.hypot(dx, dy) || 1;
      var s = exit(a, ax, ay, dx / L, dy / L), t2 = exit(b, bx, by, -dx / L, -dy / L);
      var ux = (t2[0] - s[0]), uy = (t2[1] - s[1]), l = Math.hypot(ux, uy) || 1;
      ux /= l; uy /= l;
      var H = 7, W = 3, ex = t2[0] - ux * H, ey = t2[1] - uy * H;
      var heads = g.querySelectorAll("polygon");
      var sx = heads[1] ? s[0] + ux * H : s[0], sy = heads[1] ? s[1] + uy * H : s[1];
      p.setAttribute("d", "M" + sx + "," + sy + "L" + ex + "," + ey);
      var head = function (x, y, vx, vy) { return x + "," + y + " " + (x - vx * H - vy * W) + "," + (y - vy * H + vx * W) + " " + (x - vx * H + vy * W) + "," + (y - vy * H - vx * W); };
      if (heads[0]) heads[0].setAttribute("points", head(t2[0], t2[1], ux, uy));
      if (heads[1]) heads[1].setAttribute("points", head(s[0], s[1], -ux, -uy));
    });
  }
  function escAugment(svg, view, fitK, stW, stH) {
    if (!svg || !svg.querySelector) return;
    Array.prototype.forEach.call(svg.querySelectorAll(".escadd"), function (x) { x.parentNode.removeChild(x); });
    if (svg.hasAttribute("data-vb0")) svg.setAttribute("viewBox", svg.getAttribute("data-vb0"));
    else svg.setAttribute("data-vb0", svg.getAttribute("viewBox") || "");
    var sh = graphShift(svg), g0 = sh.g;
    if (!escOn(view) || !g0 || !g0.getBBox) return;
    var nb = {}, bx = null;
    function grow(b) {
      if (!bx) bx = { x0: b.x, y0: b.y, x1: b.x + b.width, y1: b.y + b.height };
      else { bx.x0 = Math.min(bx.x0, b.x); bx.y0 = Math.min(bx.y0, b.y); bx.x1 = Math.max(bx.x1, b.x + b.width); bx.y1 = Math.max(bx.y1, b.y + b.height); }
    }
    Array.prototype.forEach.call(g0.querySelectorAll("g.node, g.edge, g.cluster"), function (g) {
      var s = g.classList.contains("node") ? g.querySelector("polygon, path, ellipse") : g;
      if (!s || !s.getBBox) return;
      var b = s.getBBox();
      if (!(b.width > 0 || b.height > 0)) return;
      if (g.classList.contains("node")) nb[g.getAttribute("id")] = { x: b.x, y: b.y, w: b.width, h: b.height };
      grow(b);
    });
    if (!bx) return;
    var D0 = { x: bx.x0, y: bx.y0, w: bx.x1 - bx.x0, h: bx.y1 - bx.y0 };
    var GAP = 34, RG = 12, CG = 14, PAD = 6;
    var k = Math.max(0.75, fitK(D0.w + 2 * 170, D0.h + 2 * 60));
    // the side of each connector: where its item lies, with the stage's spare width leaning sideways
    var dAsp = D0.w / Math.max(1, D0.h), sAsp = (function () { var a = fitK(1000, 1), b = fitK(1, 1000); return a > 0 && b > 0 ? (a / b) : dAsp; })();
    var lean = Math.max(0.35, Math.min(2.5, sAsp / dAsp));
    var items = view.xnodes.map(function (n) { return { n: n, key: n.vec || [0, 0] }; });
    // the side of each connector: where its item lies ("dir", the stage's spare width leaning sideways),
    // or only above and below ("tb"), or only left and right ("lr"); the one that shows the drawing
    // largest wins, the true directions when it is close
    function sideOf(n, mode) {
      var v = n.vec && (n.vec[0] || n.vec[1]) ? n.vec : null, dflt = n.esc === "in" ? 0 : 1;
      if (mode === "tb") return v && v[1] ? (v[1] < 0 ? "t" : "b") : (dflt ? "b" : "t");
      if (mode === "lr") return v && v[0] ? (v[0] < 0 ? "l" : "r") : (dflt ? "r" : "l");
      if (v) return Math.abs(v[0]) * lean >= Math.abs(v[1]) ? (v[0] < 0 ? "l" : "r") : (v[1] < 0 ? "t" : "b");
      return lean > 1.4 ? (dflt ? "r" : "l") : (dflt ? "b" : "t");
    }
    function size(it) {
      var px = 12, wr = it.wr || (it.wr = wrapText(it.n.label, px, 150));
      it.w = (wr.w + 2 * 10 + 10) / k;
      it.h = (wr.n * px * 1.25 + 2 * 10 + 12) / k;
    }
    var sides;
    function group() {
      sides = { t: [], b: [], l: [], r: [] };
      items.forEach(function (it) { sides[it.side].push(it); });
      sides.t.sort(function (a, b) { return a.key[0] - b.key[0]; });
      sides.b.sort(function (a, b) { return a.key[0] - b.key[0]; });
      sides.l.sort(function (a, b) { return a.key[1] - b.key[1]; });
      sides.r.sort(function (a, b) { return a.key[1] - b.key[1]; });
    }
    // rows (top, bottom) or columns (left, right) that wrap at the length of the drawing's side
    function pack(list, along, across, len) {
      var rows = [], cur = [], used = 0;
      list.forEach(function (it) {
        var l = it[along] + (cur.length ? (along === "w" ? CG : RG) : 0);
        if (cur.length && used + l > len) { rows.push(cur); cur = []; used = 0; l = it[along]; }
        cur.push(it); used += l;
      });
      if (cur.length) rows.push(cur);
      return rows;
    }
    var out, tbX0, tbX1;
    function place(side) {
      var horiz = side === "t" || side === "b";
      // a row may be as long as the drawing's side, or the stage's at this scale when that is longer
      var rows = pack(sides[side], horiz ? "w" : "h", horiz ? "h" : "w", horiz ? Math.max(D0.w * 1.05, 260, (stW || 0) / k * 0.94) : Math.max(D0.h * 1.05, 160, (stH || 0) / k * 0.94));
      var off = GAP;
      // When l/r columns extend vertically into t/b bands, anchor them outside the t/b horizontal span so corners never collide
      var xBaseL = D0.x, xBaseR = D0.x + D0.w;
      if (!horiz && rows.length && (sides.t.length || sides.b.length)) {
        var maxLen = Math.max.apply(null, rows.map(function (row) {
          return row.reduce(function (s, it, i) { return s + it.h + (i ? RG : 0); }, 0);
        }));
        var colTop = D0.y + D0.h / 2 - maxLen / 2, colBot = colTop + maxLen;
        if ((sides.t.length && colTop < D0.y - GAP / 2) || (sides.b.length && colBot > D0.y + D0.h + GAP / 2)) {
          xBaseL = Math.min(D0.x, tbX0);
          xBaseR = Math.max(D0.x + D0.w, tbX1);
        }
      }
      rows.forEach(function (row) {
        var len = row.reduce(function (s, it, i) { return s + (horiz ? it.w : it.h) + (i ? (horiz ? CG : RG) : 0); }, 0);
        var thick = Math.max.apply(null, row.map(function (it) { return horiz ? it.h : it.w; }));
        var p = horiz ? D0.x + D0.w / 2 - len / 2 : D0.y + D0.h / 2 - len / 2;
        row.forEach(function (it) {
          if (horiz) { it.x = p; it.y = side === "t" ? D0.y - off - thick + (thick - it.h) : D0.y + D0.h + off; p += it.w + CG; }
          else { it.y = p; it.x = side === "l" ? xBaseL - off - thick + (thick - it.w) : xBaseR + off; p += it.h + RG; }
          out.x0 = Math.min(out.x0, it.x); out.y0 = Math.min(out.y0, it.y); out.x1 = Math.max(out.x1, it.x + it.w); out.y1 = Math.max(out.y1, it.y + it.h);
          if (horiz) { tbX0 = Math.min(tbX0, it.x); tbX1 = Math.max(tbX1, it.x + it.w); }
          nb[it.n.id] = { x: it.x, y: it.y, w: it.w, h: it.h, side: side };
        });
        off += thick + (horiz ? RG : CG);
      });
    }
    // the names must fit at the scale the whole drawing, connectors included, is shown at
    var k00 = k;
    function run(mode) {
      k = k00;
      items.forEach(function (it) { it.side = sideOf(it.n, mode); });
      group();
      var k2 = k;
      for (var pass = 0; pass < 4; pass++) {
        items.forEach(size);
        out = { x0: D0.x, y0: D0.y, x1: D0.x + D0.w, y1: D0.y + D0.h };
        tbX0 = D0.x; tbX1 = D0.x + D0.w;
        ["t", "b", "l", "r"].forEach(place);
        k2 = fitK(out.x1 - out.x0 + 2 * PAD, out.y1 - out.y0 + 2 * PAD);
        if (Math.max(0.75, k2) >= k * 0.97) break;
        k = Math.max(0.75, k2);
      }
      return k2;
    }
    var bestMode = "dir", bestK = run("dir") * 1.15;
    ["tb", "lr"].forEach(function (m) { var kk = run(m); if (kk > bestK) { bestK = kk; bestMode = m; } });
    run(bestMode);
    var first = g0.querySelector("g.node");
    // whether the segment p-q passes through box r (shrunk a little)
    function cuts(p, q, r) {
      var x0 = r.x + 2, y0 = r.y + 2, x1 = r.x + r.w - 2, y1 = r.y + r.h - 2, t0 = 0, t1 = 1, dx = q[0] - p[0], dy = q[1] - p[1];
      var P = [-dx, dx, -dy, dy], Q = [p[0] - x0, x1 - p[0], p[1] - y0, y1 - p[1]];
      for (var j = 0; j < 4; j++) {
        if (P[j] === 0) { if (Q[j] < 0) return false; continue; }
        var t = Q[j] / P[j];
        if (P[j] < 0) { if (t > t1) return false; if (t > t0) t0 = t; } else { if (t < t0) return false; if (t < t1) t1 = t; }
      }
      return t1 - t0 > 0.02;
    }
    // the arrows: from the edge of the inner box that faces the connector, a short curve to the connector
    (view.xedges || []).forEach(function (e, i) {
      var cin = nb[e.from] && nb[e.from].side ? e.from : e.to, inner = cin === e.from ? e.to : e.from;
      var c = nb[cin], b = nb[inner];
      if (!c || !b) return;
      var s = c.side, cl = function (v, a, z) { return Math.max(a, Math.min(z, v)); };
      var N = { t: [0, -1], b: [0, 1], l: [-1, 0], r: [1, 0] };
      // the connector's end: its side facing the drawing
      var ix = b.x + b.w / 2, iy = b.y + b.h / 2;
      var q = s === "t" ? [cl(ix, c.x + 10, c.x + c.w - 10), c.y + c.h] : s === "b" ? [cl(ix, c.x + 10, c.x + c.w - 10), c.y] :
        s === "l" ? [c.x + c.w, cl(iy, c.y + 6, c.y + c.h - 6)] : [c.x, cl(iy, c.y + 6, c.y + c.h - 6)];
      // the inner box's end: the edge that reaches the connector with the fewest boxes in the way, then the shortest
      // clamp away from Graphviz's 12pt rounded corners so every arrow touches the straight side cleanly
      var rx = Math.min(14, b.w / 3), ry = Math.min(14, b.h / 3);
      var best = null;
      ["t", "b", "l", "r"].forEach(function (es) {
        var p = es === "t" ? [cl(q[0], b.x + rx, b.x + b.w - rx), b.y] : es === "b" ? [cl(q[0], b.x + rx, b.x + b.w - rx), b.y + b.h] :
          es === "l" ? [b.x, cl(q[1], b.y + ry, b.y + b.h - ry)] : [b.x + b.w, cl(q[1], b.y + ry, b.y + b.h - ry)];
        var n1 = N[es], away = (q[0] - p[0]) * n1[0] + (q[1] - p[1]) * n1[1];
        if (away < 0) return; // this edge faces away from the connector
        var hits = 0;
        Object.keys(nb).forEach(function (id) { if (id !== inner && id !== cin && !nb[id].side && cuts(p, q, nb[id])) hits++; });
        var len = Math.sqrt((q[0] - p[0]) * (q[0] - p[0]) + (q[1] - p[1]) * (q[1] - p[1]));
        var cost = hits * 1e6 + len;
        if (!best || cost < best.cost) best = { cost: cost, p: p, n: n1 };
      });
      if (!best) best = { p: [ix, iy], n: [-N[s][0], -N[s][1]] };
      var p = best.p, nq = [-N[s][0], -N[s][1]];
      var dist = Math.sqrt((q[0] - p[0]) * (q[0] - p[0]) + (q[1] - p[1]) * (q[1] - p[1]));
      var m = Math.min(60, dist * 0.4);
      var a = e.to === inner ? q : p, z = e.to === inner ? p : q;
      // the tangent at each end leaves along that end's side
      var na = e.to === inner ? nq : best.n, nz = e.to === inner ? best.n : nq;
      var c1 = [a[0] + na[0] * m, a[1] + na[1] * m], c2 = [z[0] + nz[0] * m, z[1] + nz[1] * m];
      var L = 7, ux = z[0] - c2[0], uy = z[1] - c2[1], ul = Math.sqrt(ux * ux + uy * uy) || 1;
      ux /= ul; uy /= ul;
      var zz = [z[0] - ux * L, z[1] - uy * L];
      var col = e.flow ? "var(--g-flow)" : "var(--g-edge3)";
      var g = svgEl("g", { id: "x" + i, "class": "edge escedge escadd" });
      g.appendChild(svgEl("path", { d: "M" + a[0].toFixed(1) + "," + a[1].toFixed(1) + "C" + c1[0].toFixed(1) + "," + c1[1].toFixed(1) + " " +
        (c2[0] - ux * L).toFixed(1) + "," + (c2[1] - uy * L).toFixed(1) + " " + zz[0].toFixed(1) + "," + zz[1].toFixed(1),
        fill: "none", stroke: col, "stroke-width": e.flow ? "1.3" : "1", "stroke-dasharray": e.flow ? "" : "4,3" }));
      g.appendChild(svgEl("polygon", { points: [z, [zz[0] - uy * 3.2, zz[1] + ux * 3.2], [zz[0] + uy * 3.2, zz[1] - ux * 3.2]].map(function (pt) { return pt[0].toFixed(1) + "," + pt[1].toFixed(1); }).join(" "),
        fill: col, stroke: col }));
      if (first) g0.insertBefore(g, first); else g0.appendChild(g);
    });
    items.forEach(function (it) {
      var g = svgEl("g", { id: it.n.id, "class": "node esc escadd" + (it.n.more ? " more" : "") });
      var shape = svgEl("path", { d: rrect(it.x, it.y, it.w, it.h, 5), fill: "var(--g-white)", stroke: "var(--g-escb)", "stroke-width": "1" });
      if (it.n.href) { var a = svgEl("a", { href: it.n.href }); a.appendChild(shape); g.appendChild(a); } else g.appendChild(shape);
      g0.appendChild(g);
    });
    var vb = [out.x0 - PAD + sh.x, out.y0 - PAD + sh.y, out.x1 - out.x0 + 2 * PAD, out.y1 - out.y0 + 2 * PAD];
    svg.setAttribute("viewBox", vb.map(function (x) { return x.toFixed(2); }).join(" "));
  }
  function edgeById(view, id) {
    id = String(id || "");
    if (id.charAt(0) === "x") return (view.xedges || [])[+id.slice(1)];
    return view.edges[+id.replace(/^e/, "")];
  }
  function diagram(view, hint) {
    if (!view) return "";
    if (view._c && CHUNK_ERR[view._c] && !view.svg && !(view.nodes && view.nodes.length)) {
      return '<div class="nolay">Could not load this diagram chunk (<code>' + esc(view._c) + "</code>). Ensure the sibling <code>data/</code> folder is present next to this HTML file.</div>";
    }
    var nodes = (view.nodes || []).filter(function (n) { return n.style !== "stub"; });
    if (!nodes.length) return "";
    var h = "";
    if (view.svg) {
      h += '<div class="dtools"><span class="muted">' + esc(hint) + "</span>" +
        (view.codelinks ? '<button type="button" data-code="1" aria-pressed="' + showCode + '" title="' + (view.codelabel ? "Links that skip a layer, and the links of the tests and tools" :
          "Dashed grey lines: calls and references the indexer found between parts that also have a described flow") + '">' +
          (showCode ? "Hide " : "Show ") + view.codelinks + " more link" + (view.codelinks === 1 ? "" : "s") + "</button>" : "") +
        '<button type="button" class="ib" data-zoom="0.8" aria-label="Zoom out" title="Zoom out (-). Zooming out past the edge goes up one level.">&minus;</button>' +
        '<button type="button" class="ib" data-zoom="1.25" aria-label="Zoom in" title="Zoom in (+). Zooming into a box opens it.">+</button></div>';
      h += '<div class="diagram' + (showCode ? "" : " hidecode") + '"><div class="zoomer">' + vsvg(view) + '<div class="labels" aria-hidden="true"></div></div></div>';
    } else {
      var fv = fileViewMode(nodes.length);
      h += view.big
        ? '<div class="nolay">This level has ' + view.big + " boxes, too many to draw, so it is shown as a list.</div>"
        : '<div class="nolay">Graphviz was not available when this page was built, so this level is shown as a list. ' +
          "Install it (<code>brew install graphviz</code>) and build again to get the diagram.</div>";
      h += fileBar(nodes.length, "item", fv) + '<div class="fgrid fg-' + fv + '"><div class="tiles">' + nodes.map(function (n) {
        var rvt = n.href ? tid(n.href) : "";
        return '<a class="tile" href="' + esc(n.href) + '" data-node="' + esc(n.id) + '"' + (rvt && !isMetaTarget(rvt) ? ' data-rvt="' + esc(rvt) + '"' : "") + ' data-fsearch="' + esc((n.label + " " + (n.sub || "") + " " + (n.tip || "")).toLowerCase()) + '"><span class="tn">' + esc(n.label) + "</span>" +
          (n.tip ? '<span class="td">' + esc(n.tip) + "</span>" : "") +
          (n.sub ? '<span class="tm">' + esc(n.sub) + "</span>" : "") + "</a>";
      }).join("") + "</div></div>";
    }
    return h + (escOn(view) ? "" : endsLine(view));
  }
  // every link of a level as text (in the right pane): what the arrows say, and the links that leave the level
  function linkList(view) {
    var links = (view && view.links) || [];
    var inner = links.filter(function (l) { return !l.stub; });
    var stubs = links.filter(function (l) { return l.stub; });
    if (!inner.length && !stubs.length) return "";
    var h = '<details class="links"><summary>' + plural(inner.length + stubs.length, "link") + " at this level</summary><ul class=\"plain\">";
    inner.forEach(function (l) {
      h += '<li data-ef="' + esc(nodeHref(l.from)) + '" data-et="' + esc(nodeHref(l.to)) + '"><a href="' + esc(nodeHref(l.from)) + '">' + esc(nodeTitle(l.from)) + "</a> &rarr; <a href=\"" + esc(nodeHref(l.to)) + '">' +
        esc(nodeTitle(l.to)) + "</a>: " + (l.flows.length ? '<span class="flowlab">' + esc(flat(l.flows.join("; "))) + "</span> " : "") +
        (l.brk ? '<span class="brk">layer break</span> ' : "") + '<span class="muted small">' + esc(linkText(l)) + "</span></li>";
    });
    stubs.forEach(function (l) {
      var a = '<a href="' + esc(nodeHref(l.inner)) + '">' + esc(nodeTitle(l.inner)) + "</a>";
      var b = '<a href="' + esc(nodeHref(l.outer)) + '">' + esc(nodeTitle(l.outer)) + "</a>";
      h += '<li data-ef="' + esc(nodeHref(l.stub === "out" ? l.inner : l.outer)) + '" data-et="' + esc(nodeHref(l.stub === "out" ? l.outer : l.inner)) + '">' +
        (l.stub === "out" ? a + " &rarr; " + b : b + " &rarr; " + a) + ": " +
        (l.flows.length ? '<span class="flowlab">' + esc(flat(l.flows.join("; "))) + "</span> " : "") +
        (l.brk ? '<span class="brk">layer break</span> ' : "") + '<span class="muted small">' + esc(linkText(l)) + "</span></li>";
    });
    return h + "</ul></details>";
  }
  // the links that leave a level, as one line under it: "Used by: A (188 calls), B (20)"
  function endsLine(view) {
    var e = view && view.ends;
    if (!e || (!e.usedby.length && !e.uses.length)) return "";
    function one(list, label) {
      if (!list.length) return "";
      return '<p class="ends"><b>' + label + ":</b> " + list.map(function (s, i) {
        var n = s.calls + s.other, cnt = "";
        if (n) cnt = " (" + (i === 0 ? (s.calls ? plural(s.calls, "call") + (s.other ? ", " + s.other + " other" : "") : plural(s.other, "reference")) : n) + ")";
        var tip = (s.flows.length ? flat(s.flows.join("; ")) + "; " : "") + countText(s);
        return '<a href="' + esc(s.href) + '" title="' + esc(tip) + '">' + esc(s.title) + "</a>" + cnt;
      }).join(", ") + "</p>";
    }
    return one(e.usedby, "Used by") + one(e.uses, "Uses");
  }
  function fileViewMode(count) {
    var pref = vopt("fileView") || "list";
    if (pref === "compact" || pref === "list" || pref === "cards") return pref;
    if (pref === "auto") return count > 24 ? "compact" : count > 8 ? "list" : "cards";
    return "list";
  }
  function fileBar(count, noun, mode) {
    return '<div class="fbar">' +
      '<span class="fcount" data-fcount="' + count + '" data-fnoun="' + esc(noun) + '">' + plural(count, noun) + "</span>" +
      (count >= 6 ? '<input type="search" class="ffilter" data-ffilter="1" placeholder="Filter ' + esc(noun) + 's..." aria-label="Filter ' + esc(noun) + 's">' : "") +
      '<div class="seg fviews" role="group" aria-label="File view">' +
      [["compact", "Compact"], ["list", "List"], ["cards", "Cards"]].map(function (m) {
        return '<button type="button" data-fview="' + m[0] + '" aria-pressed="' + (mode === m[0] ? "true" : "false") + '">' + m[1] + "</button>";
      }).join("") + "</div></div>";
  }
  // the files of a group or a layer: compact overview, scannable list, or cards grouped by folder;
  // hovering a file marks the files it uses and the files that use it
  function fileGrid(view, layerId) {
    if (!view) return "";
    if (view._c && CHUNK_ERR[view._c] && !(view.nodes && view.nodes.length)) {
      return '<div class="nolay">Could not load this file list chunk (<code>' + esc(view._c) + "</code>).</div>";
    }
    var nodes = (view.nodes || []).filter(function (n) { return n.style !== "stub" && n.href; });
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
    var noun = nodes.length && !/^#f\//.test(nodes[0].href) ? "part" : "file";
    var fv = fileViewMode(nodes.length);
    var h = '<p class="hint">Click a ' + noun + " to read it; hover to see its summary and which others it uses or is used by.</p>";
    h += fileBar(nodes.length, noun, fv);
    h += '<div class="fgrid fg-' + fv + '">';
    order.forEach(function (g) {
      h += '<div class="fgrp">';
      if (g && order.length > 1) {
        h += '<button type="button" class="fdir" data-fdir="1" aria-expanded="true"><span class="fdir-chev">&#9662;</span> <span class="fdir-name">' + esc(g) + '</span> <span class="fdir-cnt">(' + plural(groups[g].length, noun) + ")</span></button>";
      }
      h += '<div class="tiles">' + groups[g].map(function (x) {
        var f = x.p ? FILES[x.p] : null;
        var desc = f ? firstLine(f.plain, 600) : flat(x.n.sub || "");
        var meta = [], cmeta = "";
        if (f) {
          var lc = lineCount(f);
          meta.push(plural(lc, "line"));  // as the file's header counts
          cmeta = lc + "L";
          var nd = (SYMS_BY_FILE[f.i] || []).filter(function (s) { return s.o || s.p; }).length;
          if (nd) meta.push(plural(nd, "definition"));
        }
        var b = x.p && brk[x.p] ? '<span class="brk">layer break: uses ' + esc(base(brk[x.p][0].to)) +
          (brk[x.p].length > 1 ? " and " + (brk[x.p].length - 1) + " more" : "") + "</span>" : "";
        var search = ((x.p || x.n.label) + " " + desc).toLowerCase();
        var pin = revPinHtml(x.n.href, x.n.label);
        var rvt = x.p ? ("file:" + x.p) : (x.n.href ? tid(x.n.href) : "");
        return '<a class="tile' + (b ? " hasbrk" : "") + (pin ? " has-pin" : "") + '" href="' + esc(x.n.href) + '" data-node="' + esc(x.n.id) + '"' + (rvt && !isMetaTarget(rvt) ? ' data-rvt="' + esc(rvt) + '"' : "") + ' data-fsearch="' + esc(search) + '"><span class="tn">' + esc(x.n.label) + staleTag(f) + "</span>" +
          (desc ? '<span class="td">' + esc(desc) + "</span>" : "") +
          (meta.length || b ? '<span class="tm"><span class="tml">' + esc(meta.join(", ")) + (meta.length && b ? " &middot; " : "") + b + '</span><span class="tmc">' + esc(cmeta) + (b ? ' <span class="brk">!</span>' : "") + "</span></span>" : "") + pin + "</a>";
      }).join("") + "</div></div>";
    });
    return h + "</div>" + endsLine(view);
  }
  var HINT = "Click a box, or zoom into it, to open it; zoom out to go up a level.";
  var LHINT = "Click a band, or zoom into it, to open the layer. Red arrows go upward: layer breaks.";

  function head(level, title, cls, extra) {
    return '<div class="vh">' + (level ? tag(level, cls) : "") + "<h1>" + esc(title) + "</h1>" + (extra || "") + "</div>";
  }
  function headFoldBtn() {
    var open = SET.headOpen !== false;
    return '<button type="button" class="hfold" data-headfold="1" aria-expanded="' + (open ? "true" : "false") +
      '" title="' + (open ? "Collapse" : "Expand") + ' level description and file locations">' +
      (open ? "&#9662; Hide info" : "&#9656; Show info") + "</button>";
  }
  function levelHead(level, title, cls, extra, bodyHtml) {
    if (!bodyHtml) return head(level, title, cls, extra);
    return head(level, title, cls, (extra || "") + headFoldBtn()) + '<div class="headbody">' + bodyHtml + "</div>";
  }
  // the description of a place, shown once, here in the middle; analogies are never shown (owner rule:
  // plain technical language, no analogies), even if a knowledge file still has one
  function lede(plain, gl) {
    return plain ? '<p class="lede">' + rich(plain, gl && gl.plain) + "</p>" : "";
  }
  // a description shown by its first sentence, with "more" to show the rest in place
  // a description, whole (no "more" link)
  function ledeMore(t, gl) {
    var q = squash(t, gl);
    return '<p class="lede">' + rich(q.t, q.gl) + "</p>";
  }
  // ------------------------------------------------------------------ architecture
  // three views of the layers: bands of module or file chips (no arrows until a chip is pointed at),
  // a dependency structure matrix, and one layer or module with its direct neighbours. About nine
  // chips per band at most: a larger layer shows its folders as modules instead of its files.
  var ARCH = { sel: "", open: {}, folded: {}, foldedInit: false, units: null, byFile: null, fdata: null };
  var ARCH_BUDGET = 9;
  function archUnits() {
    if (ARCH.units) return ARCH.units;
    var units = {}, byFile = {};
    D.layer_order.forEach(function (lid) {
      var l = D.layers[lid], mem = l.members.slice().sort(), list = [];
      if (mem.length <= ARCH_BUDGET) {
        mem.forEach(function (p) { list.push({ id: "f:" + p, layer: lid, label: base(p), files: [p], key: "f:" + p, tip: (FILES[p] && firstLine(FILES[p].plain)) || p }); });
      } else {
        var by = {};
        mem.forEach(function (p) { var d = dirOf(p) || "."; (by[d] = by[d] || []).push(p); });
        var ds = Object.keys(by).sort(function (a, b) { return by[b].length - by[a].length || (a < b ? -1 : 1); });
        var keep = ds.length > ARCH_BUDGET ? ds.slice(0, ARCH_BUDGET - 1) : ds, rest = ds.slice(keep.length);
        keep.sort().forEach(function (d) {
          var fm = D.folders && D.folders[d === "." ? "" : d];
          list.push({ id: "u:" + lid + "|" + d, layer: lid, label: (d === "." ? "top folder" : d + "/"), sub: plural(by[d].length, "file"), files: by[d], key: "d:" + (d === "." ? "" : d), tip: (fm && fm.summary) || "" });
        });
        if (rest.length) {
          var rf = [];
          rest.forEach(function (d) { rf = rf.concat(by[d]); });
          list.push({ id: "u:" + lid + "|*", layer: lid, label: plural(rest.length, "more folder"), sub: plural(rf.length, "file"), files: rf, key: "l:" + lid, tip: rest.join(", ") });
        }
      }
      list.forEach(function (u) { units[u.id] = u; u.files.forEach(function (p) { byFile[p] = u.id; }); });
      l._units = list.map(function (u) { return u.id; });
    });
    ARCH.units = units;
    ARCH.byFile = byFile;
    return units;
  }
  // a unit id: "l:<layer>", "f:<path>" or "u:<layer>|<folder>"
  function archUnit(id) {
    if (/^l:/.test(id)) { var l = D.layers[id.slice(2)]; return l ? { id: id, layer: id.slice(2), label: l.title, files: l.members, key: id, tip: firstLine(l.plain) } : null; }
    return archUnits()[id] || null;
  }
  function archRank(lid) { return D.layer_order.indexOf(lid); }
  function archSide(lid) { return !!(D.layers[lid] && D.layers[lid].side); }
  // links between groups of files: {"a>b": [includes, calls, other]}; groupOf maps a path to a group id
  function archDeps(groupOf) {
    var out = {};
    (D.fdeps || []).forEach(function (r) {
      var a = groupOf(r[0]), b = groupOf(r[1]);
      if (!a || !b || a === b) return;
      var x = out[a + ">" + b] || (out[a + ">" + b] = [0, 0, 0]);
      x[0] += r[2]; x[1] += r[3]; x[2] += r[4];
    });
    return out;
  }
  function depWords(x) {
    var p = [];
    if (x[0]) p.push(plural(x[0], "include"));
    if (x[1]) p.push(plural(x[1], "call"));
    if (x[2]) p.push(plural(x[2], "other reference"));
    return p.join(", ");
  }
  function depN(x) { return x[0] + x[1] + x[2]; }
  function archUnitOfFile(p) { archUnits(); return ARCH.byFile[p] || null; }
  function archLayerOfFile(p) { var f = FILES[p]; return f && f.layer ? "l:" + f.layer : null; }
  function archUp(a, b) {  // a uses b and a's layer is below b's: a layer break
    var la = archUnit(a).layer, lb = archUnit(b).layer;
    return !archSide(la) && !archSide(lb) && archRank(la) > archRank(lb);
  }
  function archBar(av) {
    return '<div class="archbar seg" role="group" aria-label="Architecture view">' + [["layers", "Layers"], ["matrix", "Matrix"], ["focus", "Focus"]].map(function (x) {
      return '<a href="#L/' + x[0] + (x[0] === "focus" && ARCH.sel ? "/" + encodeURIComponent(ARCH.sel) : "") + '" aria-pressed="' + (av === x[0]) + '">' + x[1] + "</a>";
    }).join("") + "</div>";
  }
  function renderLayers(r) {
    r = r || parse(location.hash);
    var av = r.av || vopt("archview") || "layers";
    archUnits();
    var lede = '<p class="lede">The code in layers, top to bottom: each layer may use the layers below it. ' +
      (D.layer_breaks.length ? '<span class="brk">' + plural(D.layer_breaks.length, "layer break") + "</span> (a lower layer using a higher one) are marked in red and listed " + (isCanvas() ? "in the details" : "on the right") + "." : "No layer breaks: every layer uses only the layers below it.") + "</p>";
    var body = av === "matrix" ? archMatrix() : av === "focus" ? archFocus(r.fid || ARCH.sel || ("l:" + D.layer_order[0])) : archBands();
    var v = $("view");
    var h = head("Layers", "Architecture", "layer", archBar(av)) + lede + body;
    if (v.classList) { v.classList.remove("codemode", "dmode"); v.classList.toggle("cvdoc", isCanvas()); v.classList.add("archmode"); }
    v.innerHTML = h;
    CODE = null; DG = null;
    if (av === "focus") archFocusDraw();
    if (av === "layers") archPaintSel();
    if (av === "matrix") archMatrixFit();
    archHook();
    var fs = v.querySelector ? v.querySelector("select[data-afocus]") : null;
    if (fs && fs.addEventListener) fs.addEventListener("change", function () { go("#L/focus/" + encodeURIComponent(fs.value)); });
    setPanel("#L", layersPanel());
  }
  function archChip(u) {
    var brk = D.layer_breaks.some(function (b) { return u.files.indexOf(b.from) >= 0 || u.files.indexOf(b.to) >= 0; });
    return '<button type="button" class="achip' + (brk ? " brkend" : "") + '" data-au="' + esc(u.id) + '" title="' + esc(u.tip || u.label) + '">' +
      '<span class="acn">' + esc(u.label) + "</span>" + (u.sub ? '<span class="acs">' + esc(u.sub) + "</span>" : "") +
      (brk ? '<span class="acb">break</span>' : "") + '<span class="acc"></span></button>';
  }
  function archBands() {
    var units = archUnits();
    var mainIds = D.layer_order.filter(function (id) { return !archSide(id); });
    var side = D.layer_order.filter(archSide);
    if (!ARCH.foldedInit) {
      D.layer_order.forEach(function (id) { ARCH.folded[id] = true; });
      ARCH.foldedInit = true;
    }
    var ldeps = archDeps(archLayerOfFile);
    function band(lid, isSide, idx, total) {
      var l = D.layers[lid];
      var ext = Array.isArray(l.external) ? l.external : Object.keys(l.external || {});
      var folded = !!ARCH.folded[lid];
      var chips = (l._units || []).map(function (id) { return archChip(units[id]); }).join("") +
        (!l.members.length && ext.length ? ext.slice(0, 12).map(function (x) { return '<span class="achip ext"><span class="acn">' + esc(typeof x === "string" ? x : (x.name || x.id || "")) + "</span></span>"; }).join("") : "");
      var hu = !isSide ? layerHue(lid) : -1;
      var role = !isSide && total > 1 ? (idx === 0 ? "Top" : idx === total - 1 ? "Foundation" : "") : "";
      var fbtn = '<button type="button" class="afoldbtn" data-afold="' + esc(lid) + '" aria-expanded="' + (!folded ? "true" : "false") +
        '" title="' + (folded ? "Expand" : "Collapse") + ' this layer">' + (folded ? "&#9656;" : "&#9662;") + "</button>";
      var meta = '<div class="abmeta">' + fbtn + (!isSide ? '<span class="lbadge">L' + (idx + 1) + "</span>" + (role ? '<span class="lrole">' + role + "</span>" : "") : "") + "</div>";
      var nUnits = (l._units || []).length;
      var hasBrk = D.layer_breaks.some(function (b) { return b.lfrom === lid || b.lto === lid; });
      var sum = '<div class="absum" data-afold="' + esc(lid) + '" title="Click to expand this layer">' +
        '<span class="muted small">' + (nUnits ? plural(nUnits, l.members.length <= ARCH_BUDGET ? "file" : "module") : (ext.length ? plural(ext.length, "external") : "empty")) + "</span>" +
        (hasBrk ? '<span class="absum-brk">break</span>' : "") + '<span class="afold-trace"></span></div>';
      return '<div class="aband' + (isSide ? " side" : " hu-band") + (folded ? " folded" : "") + '" data-al="' + esc(lid) + '"' + (hu >= 0 ? ' style="' + huVars(hu) + '"' : "") + '>' +
        '<div class="abl">' + meta + '<a href="#l/' + esc(lid) + '">' + esc(l.title) + '</a><span class="muted small">' +
        (l.members.length ? plural(l.members.length, "file") : "outside code") + '</span></div>' + sum + '<div class="abc">' + (chips || '<span class="muted small">No files</span>') + "</div></div>";
    }
    function sep(idx) {
      var downCross = 0, downHere = 0, upCross = 0;
      var lid = mainIds[idx];
      for (var i = 0; i <= idx; i++) {
        for (var j = idx + 1; j < mainIds.length; j++) {
          var dk = "l:" + mainIds[i] + ">l:" + mainIds[j];
          var uk = "l:" + mainIds[j] + ">l:" + mainIds[i];
          if (ldeps[dk]) { var dn = depN(ldeps[dk]); downCross += dn; if (i === idx) downHere += dn; }
          if (ldeps[uk]) upCross += depN(ldeps[uk]);
        }
      }
      var tip = downHere ? (plural(downHere, "link") + " from " + D.layers[lid].title + " into deeper layers (" + downCross + " total crossing this boundary)") : "Higher layers depend downward on deeper layers";
      return '<div class="absep" title="' + esc(tip) + '">' +
        '<span class="absep-arr" aria-hidden="true">&#8595;</span>' +
        '<span class="absep-txt">' + (downCross ? plural(downCross, "downward link") : "builds on deeper layers") + "</span>" +
        (upCross ? '<span class="absep-brk" title="Upward dependency crossing this layer boundary">&#8593; ' + plural(upCross, "layer break") + "</span>" : "") +
        "</div>";
    }
    var main = mainIds.map(function (id, idx) {
      return band(id, false, idx, mainIds.length) + (idx < mainIds.length - 1 ? sep(idx) : "");
    }).join("");
    var depthRail = mainIds.length > 1
      ? '<div class="adepth" aria-hidden="true"><span class="adepth-lbl">Top</span><div class="adepth-line"><span class="adepth-shaft"></span><svg width="12" height="10" viewBox="0 0 12 10"><path d="M6 10L0.5 1.5h11z" fill="currentColor"/></svg></div><span class="adepth-lbl">Base</span></div>'
      : "";
    var allFolded = mainIds.length > 0 && mainIds.every(function (id) { return !!ARCH.folded[id]; });
    var legend = '<div class="alegend">' +
      '<span class="aleg-dir"><b>&#8595; Deepening layers:</b> higher layers may use layers below them</span>' +
      '<span class="aleg-keys"><span class="aleg-k uses">&#8595; uses</span><span class="aleg-k usedby">&#8593; used by</span><span class="aleg-k brk">&#8593; break</span>' +
      '<button type="button" class="afoldall" data-afoldall="1">' + (allFolded ? "&#9656; Expand all layers" : "&#9662; Collapse all layers") + "</button></span>" +
      "</div>";
    var strip = vopt("archout") !== "off" && side.length ? '<div class="astrip"><div class="ast">Outside the layers</div>' + side.map(function (id) { return band(id, true, 0, 0); }).join("") + "</div>" : "";
    return '<p class="hint">Point at a layer or chip to see what it uses (marked &#8595;) and what uses it (marked &#8593;), with the number of links; click a chip to keep it selected, or click a layer to expand it.</p>' +
      legend + '<div class="astack">' + depthRail + '<div class="abands">' + main + "</div></div>" + strip;
  }
  // the chips and bands related to unit or layer id: uses and used by, with counts
  function archRelate(id, on) {
    var view = $("view");
    if (!view.querySelectorAll) return;
    Array.prototype.forEach.call(view.querySelectorAll(".achip"), function (c) { c.classList.remove("hot", "uses", "usedby", "brkhot"); var cc = c.querySelector(".acc"); if (cc) cc.textContent = ""; });
    Array.prototype.forEach.call(view.querySelectorAll(".aband"), function (b) { b.classList.remove("fhot", "fuses", "fusedby", "fbrk"); var ft = b.querySelector(".afold-trace"); if (ft) ft.innerHTML = ""; });
    view.classList.toggle("atrace", !!(on && id));
    if (!on || !id) return;
    var isLayer = /^l:/.test(id);
    var deps = archDeps(isLayer ? archLayerOfFile : archUnitOfFile);
    if (isLayer) {
      var mb = view.querySelector('.aband[data-al="' + cssq(id.slice(2)) + '"]');
      if (mb) mb.classList.add("fhot");
    } else {
      var me = view.querySelector('.achip[data-au="' + cssq(id) + '"]');
      if (me) me.classList.add("hot");
    }
    var byLayer = {};
    Object.keys(deps).forEach(function (k) {
      var p = k.split(">"), n = depN(deps[k]);
      if (p[0] !== id && p[1] !== id) return;
      var other = p[0] === id ? p[1] : p[0], cls = p[0] === id ? "uses" : "usedby";
      var isBrk = archUp(p[0], p[1]);
      var ou = archUnit(other);
      if (ou && ou.layer) {
        var st = byLayer[ou.layer] || (byLayer[ou.layer] = { uses: 0, usedby: 0, brk: 0 });
        st[cls] += n;
        if (isBrk) st.brk += n;
      }
      if (isLayer) return;
      var c = view.querySelector('.achip[data-au="' + cssq(other) + '"]');
      if (!c) return;
      c.classList.add(cls);
      var cc = c.querySelector(".acc");
      if (cc) cc.textContent = (cls === "uses" ? "↓ " : "↑ ") + n;
      if (isBrk) c.classList.add("brkhot");
    });
    Object.keys(byLayer).forEach(function (lid) {
      var b = view.querySelector('.aband[data-al="' + cssq(lid) + '"]');
      if (!b) return;
      var st = byLayer[lid], ft = b.querySelector(".afold-trace"), parts = [];
      if (st.uses) { b.classList.add("fuses"); parts.push('<span class="aleg-k uses">&#8595; ' + st.uses + " uses</span>"); }
      if (st.usedby) { b.classList.add("fusedby"); parts.push('<span class="aleg-k usedby">&#8593; ' + st.usedby + " used by</span>"); }
      if (st.brk) { b.classList.add("fbrk"); parts.push('<span class="aleg-k brk">&#8593; ' + st.brk + " break</span>"); }
      if (ft) ft.innerHTML = parts.join(" ");
    });
  }
  function archHook() {
    var v = $("view");
    if (ARCH.hooked || !v.addEventListener) return;
    ARCH.hooked = true;
    v.addEventListener("mouseover", function (e) {
      if (!v.classList.contains("archmode")) return;
      var c = e.target.closest && e.target.closest(".achip[data-au]");
      var id = c ? c.getAttribute("data-au") : null;
      if (!id) {
        var b = e.target.closest && (e.target.closest(".aband.folded[data-al]") || (e.target.closest(".abl") && e.target.closest(".aband[data-al]")));
        if (b) id = "l:" + b.getAttribute("data-al");
      }
      // between chips of the bands the last pointed chip stays lit, so the counts do not flicker
      if (!id && e.target.closest && e.target.closest(".abands,.astrip")) return;
      id = id || ARCH.sel;
      if (id !== ARCH.hover) { ARCH.hover = id; archRelate(id, !!id); }
    });
    v.addEventListener("mouseleave", function () { if (v.classList.contains("archmode")) { ARCH.hover = ARCH.sel; archRelate(ARCH.sel, !!ARCH.sel); } });
    v.addEventListener("mouseover", function (e) {
      if (!v.classList.contains("archmode")) return;
      var td = e.target.closest && e.target.closest("td[data-ax]");
      if (!td) { if (ARCH.tipOn && !(e.target.closest && e.target.closest(".amx"))) { tipHide(); ARCH.tipOn = false; } return; }
      var c = archCellText(td.getAttribute("data-ax"));
      tipShow("<b>" + esc(c.a.label) + "</b> uses <b>" + esc(c.b.label) + "</b><br>" + esc(depWords(c.tot)) + " between " + plural(c.pairs.length, "pair") + " of files." +
        (c.up ? '<br><span class="brk">A layer break: the lower layer uses the higher one.</span>' : "") + '<br><span class="muted small">Click to list them.</span>', td.getBoundingClientRect());
      ARCH.tipOn = true;
    });
  }
  function archPaintSel() { var id = ARCH.hover || ARCH.sel; if (id && archUnit(id)) archRelate(id, true); }
  function archMatrix() {
    var units = archUnits(), rows = [];
    D.layer_order.filter(function (id) { return !archSide(id) && D.layers[id].members.length; }).forEach(function (lid) {
      if (ARCH.open[lid]) D.layers[lid]._units.forEach(function (u, i) { rows.push({ id: u, label: units[u].label, layer: lid, unit: true, first: i === 0 }); });
      else rows.push({ id: "l:" + lid, label: D.layers[lid].title, layer: lid });
    });
    function groupOf(p) {
      var f = FILES[p];
      if (!f || !f.layer || archSide(f.layer)) return null;
      return ARCH.open[f.layer] ? ARCH.byFile[p] : "l:" + f.layer;
    }
    var deps = archDeps(groupOf);
    var h = '<p class="hint">Each row uses the columns where it has a number. Above the diagonal a layer uses a lower one, as it should; <span class="brk">red cells</span> below it are layer breaks. Open a layer (+) into its modules; click a cell to list its links.</p>' +
      '<div class="amx"><table class="dsm"><thead><tr><th class="dcorner">uses →</th>' + rows.map(function (r, j) {
        return '<th class="dcol' + (r.unit ? " unit" : "") + '" title="' + esc(r.label) + '">' + (j + 1) + "</th>";
      }).join("") + "</tr></thead><tbody>";
    var mainOrder = D.layer_order.filter(function (id) { return !archSide(id); });
    rows.forEach(function (r, i) {
      var btn = !r.unit ? '<button type="button" class="dexp" data-aopen="' + esc(r.layer) + '" title="Open into its modules">+</button>' :
        r.first ? '<button type="button" class="dexp" data-aopen="' + esc(r.layer) + '" title="Close back into one layer">&minus;</button>' : '<span class="dexp none"></span>';
      var lidx = mainOrder.indexOf(r.layer);
      var ltag = !r.unit && lidx >= 0 ? '<span class="lbadge sm" style="' + huVars(layerHue(r.layer)) + '">L' + (lidx + 1) + "</span> " : "";
      h += '<tr class="' + (r.unit ? "unit" : "") + '"><th class="drow">' + btn + '<span class="dnum">' + (i + 1) + '</span>' + ltag + '<span class="dlab" title="' + esc(r.label) + '">' + esc(r.label) + "</span></th>";
      rows.forEach(function (c, j) {
        if (i === j) { h += '<td class="diag"></td>'; return; }
        var x = deps[r.id + ">" + c.id];
        if (!x) { h += "<td></td>"; return; }
        var up = archRank(r.layer) > archRank(c.layer);
        h += '<td class="dc' + (up ? " up" : "") + '" data-ax="' + esc(r.id + ">" + c.id) + '">' + depN(x) + "</td>";
      });
      h += "</tr>";
    });
    return h + "</tbody></table></div>";
  }
  // the matrix fits its pane: when it is wider, the row labels and cells get narrower, then the
  // labels are cut short (the full name stays on hover)
  function archMatrixFit() {
    var box = document.querySelector ? document.querySelector(".amx") : null;
    if (!box || !box.classList) return;
    var avail = box.parentNode ? box.parentNode.clientWidth : 0;
    ["fit1", "fit2", "fit3"].forEach(function (c) { box.classList.remove(c); });
    var steps = ["fit1", "fit2", "fit3"];
    for (var i = 0; i < steps.length && avail && box.scrollWidth > avail + 1; i++) box.classList.add(steps[i]);
  }
  function archCellText(key) {
    var p = key.split(">"), a = archUnit(p[0]), b = archUnit(p[1]);
    var tot = [0, 0, 0], pairs = [];
    (D.fdeps || []).forEach(function (r) {
      if (a.files.indexOf(r[0]) >= 0 && b.files.indexOf(r[1]) >= 0) { tot[0] += r[2]; tot[1] += r[3]; tot[2] += r[4]; pairs.push(r); }
    });
    return { a: a, b: b, tot: tot, pairs: pairs, up: archUp(a.id, b.id) };
  }
  function archCellLookup(k, a) {
    var c = archCellText(a);
    var h = lkHead(k, esc(c.a.label) + " uses " + esc(c.b.label), (c.up ? '<span class="brk">layer break</span>, ' : "") + depWords(c.tot));
    var inc = c.pairs.filter(function (r) { return r[2]; }), cal = c.pairs.filter(function (r) { return r[3] || r[4]; });
    function li(r, what) { return { k: "f:" + r[0], name: r[0] + " → " + r[1], where: what(r) }; }
    return h + lkTwo(lkSec("Includes (" + inc.length + ")", lkList(inc.map(function (r) { return li(r, function (x) { return plural(x[2], "include"); }); }))) || '<p class="muted small">No includes.</p>',
      lkSec("Calls and other references (" + cal.length + ")", lkList(cal.map(function (r) { return li(r, function (x) { return depWords([0, x[3], x[4]]); }); }))) || '<p class="muted small">No calls.</p>');
  }
  // one layer or module and its direct neighbours: what uses it on the left, what it uses on the right
  function archFocus(id) {
    var u = archUnit(id) || archUnit("l:" + D.layer_order[0]);
    var gl = /^l:/.test(u.id) ? archLayerOfFile : archUnitOfFile;
    var deps = archDeps(gl), ins = [], outs = [];
    Object.keys(deps).forEach(function (k) {
      var p = k.split(">");
      if (p[1] === u.id && archUnit(p[0])) ins.push({ id: p[0], x: deps[k], up: archUp(p[0], p[1]) });
      if (p[0] === u.id && archUnit(p[1])) outs.push({ id: p[1], x: deps[k], up: archUp(p[0], p[1]) });
    });
    function cap(list) {
      list.sort(function (a, b) { return depN(b.x) - depN(a.x); });
      if (list.length <= ARCH_BUDGET) return list;
      var keep = list.slice(0, ARCH_BUDGET - 1), rest = list.slice(ARCH_BUDGET - 1), t = [0, 0, 0];
      rest.forEach(function (r) { t[0] += r.x[0]; t[1] += r.x[1]; t[2] += r.x[2]; });
      keep.push({ id: "", x: t, label: rest.length + " more", rest: rest });
      return keep;
    }
    var insTotal = ins.length, outsTotal = outs.length;
    ins = cap(ins); outs = cap(outs);
    var inMore = ins.length && ins[ins.length - 1].rest ? ins[ins.length - 1].rest : null;
    var outMore = outs.length && outs[outs.length - 1].rest ? outs[outs.length - 1].rest : null;
    ARCH.fdata = { u: u, ins: ins, outs: outs, inRest: inMore, outRest: outMore };
    var pick = '<label class="small">Focus on <select data-afocus="1">' + D.layer_order.filter(function (l) { return D.layers[l].members.length; }).map(function (l) {
      return '<option value="l:' + esc(l) + '"' + (u.id === "l:" + l ? " selected" : "") + ">" + esc(D.layers[l].title) + "</option>" +
        (D.layers[l]._units || []).map(function (x) { var un = archUnits()[x]; return '<option value="' + esc(x) + '"' + (u.id === x ? " selected" : "") + ">&nbsp;&nbsp;&nbsp;" + esc(un.label) + "</option>"; }).join("");
    }).join("") + "</select></label>";
    var mainOrd = D.layer_order.filter(function (id) { return !archSide(id); });
    function layerTag(lid) {
      var i = mainOrd.indexOf(lid);
      return i >= 0 ? "L" + (i + 1) + " · " + D.layers[lid].title : D.layers[lid].title;
    }
    function box(side) {
      return function (r) {
        var un = r.id ? archUnit(r.id) : null;
        var hu = un && !archSide(un.layer) ? layerHue(un.layer) : -1;
        if (!un && r.rest) {
          return '<button type="button" class="afb nb afmore" data-afmore="' + side + '" title="Click to browse all ' + r.rest.length + ' items">' +
            '<span class="acn">+' + esc(r.label) + '</span><span class="acs">Click to browse</span></button>';
        }
        return '<a class="afb nb' + (r.up ? " brk" : "") + (hu >= 0 ? " hu-afb" : "") + '"' + (hu >= 0 ? ' style="' + huVars(hu) + '"' : "") +
          (un ? ' href="#L/focus/' + encodeURIComponent(r.id) + '" title="' + esc(un.tip || un.label) + '"' : "") + ">" +
          '<span class="acn">' + esc(un ? un.label : r.label) + "</span>" + (un ? '<span class="acs">' + esc(/^l:/.test(un.id) ? (mainOrd.indexOf(un.layer) >= 0 ? "L" + (mainOrd.indexOf(un.layer) + 1) + " · " : "") + plural(un.files.length, "file") : layerTag(un.layer)) + "</span>" : "") + "</a>";
      };
    }
    var meHu = !archSide(u.layer) ? layerHue(u.layer) : -1;
    return '<div class="afbar">' + pick + '<span class="muted small">Each arrow carries its number of links; red ones break the layering.</span></div>' +
      '<div class="afocus" id="afocus"><div class="afcol in"><div class="afh">Used by (' + insTotal + ")</div>" + (ins.map(box("in")).join("") || '<p class="muted small">Nothing.</p>') + "</div>" +
      '<div class="afcol mid"><div class="afb me' + (meHu >= 0 ? " hu-afb" : "") + '"' + (meHu >= 0 ? ' style="' + huVars(meHu) + '"' : "") + '><span class="acn">' + esc(u.label) + '</span><span class="acs">' + esc(/^l:/.test(u.id) ? (mainOrd.indexOf(u.layer) >= 0 ? "L" + (mainOrd.indexOf(u.layer) + 1) + " · " : "") + plural(u.files.length, "file") : layerTag(u.layer)) + "</span></div></div>" +
      '<div class="afcol out"><div class="afh">Uses (' + outsTotal + ")</div>" + (outs.map(box("out")).join("") || '<p class="muted small">Nothing.</p>') + "</div>" +
      '<svg class="afsvg" aria-hidden="true"></svg></div>';
  }
  function archFocusDraw() {
    var box = $("afocus"), F = ARCH.fdata;
    if (!box || !box.getBoundingClientRect || !F) return;
    var svg = box.querySelector(".afsvg"), R = box.getBoundingClientRect();
    var me = box.querySelector(".afb.me").getBoundingClientRect();
    var h = '<defs><marker id="afa" viewBox="0 0 10 10" refX="9" refY="5" markerUnits="userSpaceOnUse" markerWidth="10" markerHeight="10" orient="auto"><path d="M0,0L10,5L0,10z" fill="var(--g-edge)"/></marker>' +
      '<marker id="afr" viewBox="0 0 10 10" refX="9" refY="5" markerUnits="userSpaceOnUse" markerWidth="10" markerHeight="10" orient="auto"><path d="M0,0L10,5L0,10z" fill="var(--g-brk2)"/></marker></defs>';
    function line(a, b, r) {
      var x1 = a.right - R.left, y1 = a.top + a.height / 2 - R.top, x2 = b.left - R.left, y2 = b.top + b.height / 2 - R.top, mx = (x1 + x2) / 2;
      var col = r.up ? "var(--g-brk2)" : "var(--g-edge)";
      h += '<path d="M' + x1 + "," + y1 + " C" + mx + "," + y1 + " " + mx + "," + y2 + " " + (x2 - 2) + "," + y2 + '" fill="none" stroke="' + col + '" stroke-width="' + (1 + Math.min(2.5, Math.log(1 + depN(r.x)) / 2)).toFixed(2) + '" marker-end="url(#' + (r.up ? "afr" : "afa") + ')"/>';
      // the count sits at the end away from the middle box, where the arrows do not crowd
      var s = String(depN(r.x)), half = (12 + s.length * 7.2) / 2;
      var tx = b === me ? x1 + 8 + half : x2 - 12 - half, ty = b === me ? y1 : y2;
      h += '<rect x="' + (tx - 6 - s.length * 3.6) + '" y="' + (ty - 10) + '" width="' + (12 + s.length * 7.2) + '" height="20" rx="10" fill="var(--g-white)" stroke="' + col + '" stroke-width="0.8"/><text x="' + tx + '" y="' + (ty + 4) + '" text-anchor="middle" font-size="12" fill="' + (r.up ? "var(--g-brk3)" : "var(--g-text2b)") + '">' + s + "</text>";
    }
    var ins = box.querySelectorAll(".afcol.in .afb"), outs = box.querySelectorAll(".afcol.out .afb");
    F.ins.forEach(function (r, i) { if (ins[i]) line(ins[i].getBoundingClientRect(), me, r); });
    F.outs.forEach(function (r, i) { if (outs[i]) line(me, outs[i].getBoundingClientRect(), r); });
    svg.setAttribute("width", R.width); svg.setAttribute("height", R.height);
    svg.innerHTML = h;
  }
  function renderLayer(id) {
    var l = D.layers[id];
    var h = levelHead("Layer", l.title, "layer", "", lede(l.plain, l.gl) + locLine({ t: "layer", id: id }));
    var v = D.views["l/" + id];
    var nfiles = v ? v.nodes.filter(function (n) { return n.style !== "stub" && n.href; }).length : 0;
    showView(h + (nfiles ? fileGrid(v, id) : emptyLine(null)), null);
    setPanel("#l/" + id, layerPanel(id));
  }
  function renderTop() {
    var v = vopt("everything") === "on" && D.views["*"] && (D.views["*"].svg || (D.views["*"].nodes && D.views["*"].nodes.length)) ? D.views["*"] : D.views[""];
    var desc = lede(D.project.plain, D.project_gl);
    var h = levelHead("Overview", D.project.title, "", "", desc);
    if (isCanvas() && v && v.svg) cvShow("Overview", "", D.project.title, ledeMore(D.project.plain, D.project_gl && D.project_gl.plain), v);
    else showView(h + diagram(v, HINT), v);
    setPanel("#", topPanel());
  }
  // a level with no files: one line instead of an empty box
  function emptyLine(c) {
    var into = c ? D.flows.filter(function (f) { return f.to === c.id && f.label; }) : [];
    return '<p class="empty">No code files belong here' + (c && !into.length ? "." : ": these are files and printed tables written by the programs" +
      (into.length ? " (" + into.map(function (f) { return rich(f.label); }).join("; ") + ")" : "") + ".") + "</p>";
  }
  function renderConcept(id) {
    var c = D.concepts[id];
    var allV = id === SINGLE_ROOT && vopt("everything") === "on" && D.views["*"] && (D.views["*"].svg || (D.views["*"].nodes && D.views["*"].nodes.length)) ? D.views["*"] : null;
    var v = allV || D.views["c/" + id];
    var leaf = !c.children.length;
    var top = id === SINGLE_ROOT && D.project.plain, cgl = top ? D.project_gl : c.gl;
    var loc = id === SINGLE_ROOT ? "" : locLine({ t: "concept", id: id });
    var desc = lede(top ? D.project.plain : c.plain, cgl);
    var descCv = ledeMore(top ? D.project.plain : c.plain, cgl && cgl.plain);
    var h = levelHead(conceptLevel(id), c.title, "", "", desc + loc);
    if (leaf && c.members.length) showView(h + fileGrid(v, null), null);
    else if (leaf) showView(h + emptyLine(c), null);
    else if (isCanvas() && v && v.svg) cvShow(conceptLevel(id), "", c.title, descCv + loc, v);
    else showView(h + diagram(v, HINT), v);
    setPanel("#c/" + id, conceptPanel(id));
  }
  // a layer route in a project whose knowledge describes no layers
  function noLayers(r) { return !HAS_LAYERS && /^(L|l\/|x\/)/.test(String(r.h || "")); }
  function renderMissing(r) {
    var v = $("view");
    if (v.classList) { v.classList.remove("codemode", "dmode"); v.classList.toggle("cvdoc", isCanvas()); }
    v.innerHTML = noLayers(r)
      ? head("", "No layers") + '<p class="lede">The knowledge of this project describes no layers, so there is no Architecture view. ' +
        '<a href="#">Go to the overview</a>.</p>'
      : head("", "Not found") + '<p class="lede">There is no page at <code>#' + esc(r.h) + '</code> in this snapshot. ' +
        '<a href="#">Go to the overview</a>.</p>';
    CODE = null; DG = null;
    setPanel("#", commitInfo());
    try { if (window.history && window.history.replaceState) window.history.replaceState(null, "", "#/"); } catch (e) { /* file: pages may refuse */ }
  }
  function showView(html, view) {
    var v = $("view");
    if (isCanvas()) html = html.replace(/(<\/h1><\/div>)/, "$1" + CV_UPHINT);
    if (v.classList) { v.classList.remove("codemode"); v.classList.toggle("dmode", !!(view && view.svg)); v.classList.toggle("cvdoc", isCanvas()); }
    v.innerHTML = html;
    CODE = null;
    setupDiagram(view);
  }

  // ------------------------------------------------------------------ code
  var CPP_KW = words("alignas alignof asm auto bool break case catch char char8_t char16_t char32_t class concept const consteval constexpr constinit const_cast continue co_await co_return co_yield decltype default delete do double dynamic_cast else enum explicit export extern false final float for friend goto if inline int long mutable namespace new noexcept nullptr operator override private protected public register reinterpret_cast requires return short signed sizeof static static_assert static_cast struct switch template this thread_local throw true try typedef typeid typename union unsigned using virtual void volatile wchar_t while");
  var PY_KW = words("False None True and as assert async await break class continue def del elif else except finally for from global if import in is lambda nonlocal not or pass raise return try while with yield self");
  var JS_KW = words("abstract as async await break case catch class const continue debugger declare default delete do else enum export extends false finally for from function get if implements import in instanceof interface keyof let namespace new null of override private protected public readonly require return satisfies set static super switch this throw true try type typeof undefined var void while with yield");
  var RS_KW = words("as async await break const continue crate dyn else enum extern false fn for if impl in let loop match mod move mut pub ref return self Self static struct super trait true type unsafe use where while");
  var GO_KW = words("break case chan const continue default defer else fallthrough for func go goto if import interface map package range return select struct switch type var true false iota nil");
  var JAVA_KW = words("abstract assert boolean break byte case catch char class const continue default do double else enum extends final finally float for goto if implements import instanceof int interface long native new package permits private protected public record return sealed short static strictfp super switch synchronized this throw throws transient try var void volatile while yield true false null");
  var SWIFT_KW = words("actor any as associatedtype async await break case catch class continue convenience default defer deinit do else enum extension fallthrough false fileprivate final for func get guard if import in indirect infix init inout internal is lazy let mutating nil nonisolated nonmutating open operator optional override package postfix prefix private protocol public repeat required rethrows return self Self set some static struct subscript super switch throw throws true try typealias unowned var weak where while");
  function words(s) { var o = {}; s.split(" ").forEach(function (w) { o[w] = 1; }); return o; }
  function langOf(path) {
    var ext = (path.split(".").pop() || "").toLowerCase();
    if (/^(c|cc|cpp|cxx|h|hh|hpp|hxx|inc|cu|cuh|ipp|tpp)$/.test(ext)) return "c";
    if (ext === "py") return "py";
    if (/^(ts|tsx|mts|cts|js|jsx|mjs|cjs)$/.test(ext)) return "js";
    if (ext === "rs") return "rs";
    if (ext === "go") return "go";
    if (ext === "java") return "java";
    if (ext === "swift") return "swift";
    if (ext === "json" || ext === "jsonc") return "json";
    if (ext === "toml") return "toml";
    if (ext === "yaml" || ext === "yml") return "yaml";
    if (/^(sh|cmake|txt)$/.test(ext) || base(path) === "CMakeLists.txt") return "hash";
    return "plain";
  }
  function imLinks(escaped) {
    return escaped.replace(tagRe(true), function (m, l) {
      return '<a class="im" data-eq="' + l + '">' + m + "</a>";
    });
  }
  // one line to HTML: syntax colours, links on symbol occurrences, code tags ([IM label]) linked in comments
  // the math symbol of an identifier at text[i:] (symbol_math of the file), as its index, or -1: the
  // whole identifier as written (opt.tol needs the "opt." before tol), or the last part of a qualified one
  function smAt(f, w, text, i) {
    if (!f || !f.sm) return -1;
    if (!f._sm) { f._sm = {}; f.sm.forEach(function (m, j) { (f._sm[m.s] = f._sm[m.s] || []).push(j); }); }
    var c = f._sm[w];
    if (!c) return -1;
    var best = -1;
    c.forEach(function (j) {
      var id = f.sm[j].i, pre = id.slice(0, id.length - w.length);
      if (best >= 0) return;
      if (id === w && !/[.>]$/.test(text.slice(0, i).replace(/\s+$/, ""))) best = j;
      else if (pre && text.slice(i - pre.length, i) === pre) best = j;
    });
    if (best < 0) c.forEach(function (j) { if (best < 0 && f.sm[j].i.indexOf("::") >= 0) best = j; });
    return best;
  }
  function lineHtml(text, lang, occs, state, f) {
    var out = "", i = 0, n = text.length, kw = lang === "py" ? PY_KW : lang === "js" ? JS_KW : lang === "rs" ? RS_KW : lang === "go" ? GO_KW : lang === "java" ? JAVA_KW : lang === "swift" ? SWIFT_KW : CPP_KW;
    var at = {};
    (occs || []).forEach(function (o) { at[o[1] - 1] = o; });
    function span(cls, s) { return '<span class="' + cls + '">' + s + "</span>"; }
    function occLink(o, raw) { return '<a class="ref' + (o[4] === "d" ? " def" : "") + '" href="#s/' + o[3] + '">' + esc(raw) + "</a>"; }
    if (lang === "plain") return imLinks(esc(text));
    while (i < n) {
      if (state.raw) {
        if (lang === "py" && (state.raw === '"""' || state.raw === "'''")) {
          var q3 = state.raw, pk = i, pclosed = false;
          while (pk < n) {
            if (text[pk] === "\\" && pk + 1 < n) { pk += 2; continue; }
            if (text.slice(pk, pk + 3) === q3) { pk += 3; pclosed = true; break; }
            pk += 1;
          }
          out += span("s", esc(text.slice(i, pk)));
          if (pclosed) state.raw = null;
          i = pk;
          continue;
        }
        if ((lang === "java" || lang === "toml") && state.raw === '"""') {
          var jk = i, closed = false;
          while (jk < n) {
            if (text[jk] === "\\" && jk + 1 < n) { jk += 2; continue; }
            if (text.slice(jk, jk + 3) === '"""') {
              jk += 3;
              if (lang === "toml") {
                var extraQ = 0;
                while (jk < n && text[jk] === '"' && extraQ < 2) { jk += 1; extraQ += 1; }
              }
              closed = true; break;
            }
            jk += 1;
          }
          out += span("s", esc(text.slice(i, jk)));
          if (closed) state.raw = null;
          i = jk;
          continue;
        }
        if (lang === "swift" && state.raw.indexOf('"""') === 0) {
          var sh = state.raw.slice(3), sk = i, sclosed = false;
          while (sk < n) {
            if (text[sk] === "\\" && (!sh || text.slice(sk + 1, sk + 1 + sh.length) === sh) && sk + 1 + sh.length < n) {
              sk += 2 + sh.length; continue;
            }
            if (text.slice(sk, sk + state.raw.length) === state.raw) { sk += state.raw.length; sclosed = true; break; }
            sk += 1;
          }
          out += span("s", esc(text.slice(i, sk)));
          if (sclosed) state.raw = null;
          i = sk;
          continue;
        }
        var re = text.indexOf(state.raw, i);
        var rj = re < 0 ? n : re + state.raw.length;
        out += span("s", esc(text.slice(i, rj)));
        if (re >= 0) state.raw = null;
        i = rj;
        continue;
      }
      if (state.block) {
        if (lang === "rs" || lang === "swift") {
          var bj = i;
          while (bj < n && state.block > 0) {
            var o2 = text.indexOf("/*", bj), e2 = text.indexOf("*/", bj);
            if (o2 >= 0 && (e2 < 0 || o2 < e2)) { state.block++; bj = o2 + 2; }
            else if (e2 >= 0) { state.block--; bj = e2 + 2; }
            else { bj = n; }
          }
          out += span("c", imLinks(esc(text.slice(i, bj))));
          i = bj;
          continue;
        }
        var e = text.indexOf("*/", i);
        var j = e < 0 ? n : e + 2;
        out += span("c", imLinks(esc(text.slice(i, j))));
        if (e >= 0) state.block = 0;
        i = j;
        continue;
      }
      var ch = text[i], rest = text.slice(i);
      if (lang === "json") {
        if (rest.indexOf("//") === 0) { out += span("c", imLinks(esc(rest))); break; }
        if (rest.indexOf("/*") === 0) { state.block = 1; out += span("c", "/*"); i += 2; continue; }
        if (ch === '"') {
          var jq = i + 1;
          while (jq < n && text[jq] !== '"') jq += text[jq] === "\\" ? 2 : 1;
          var jend = jq < n ? jq + 1 : n;
          var jkey = /^\s*:/.test(text.slice(jend));
          var jcls = jkey ? "k" : "s";
          var jo0 = at[i], jo1 = at[i + 1];
          if (jo0 && D.symbols[jo0[3]]) {
            out += occLink(jo0, text.slice(i, jend));
          } else if (jo1 && D.symbols[jo1[3]] && jend > i + 2) {
            var jiend = Math.min(jq, Math.max(i + 2, jo1[2] - 1));
            out += span("s", '"') + occLink(jo1, text.slice(i + 1, jiend)) + (jiend < jq ? span(jcls, esc(text.slice(jiend, jq))) : "") + (jq < n ? span("s", '"') : "");
          } else if (jkey) {
            out += span("s", '"') + (jq > i + 1 ? span("k", esc(text.slice(i + 1, jq))) : "") + (jq < n ? span("s", '"') : "");
          } else {
            out += span("s", esc(text.slice(i, jend)));
          }
          i = jend;
          continue;
        }
        var jkw = /^(?:true|false|null)(?![A-Za-z0-9_])/.exec(rest);
        if (jkw) { out += span("k", jkw[0]); i += jkw[0].length; continue; }
        var jnum = /^-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?/.exec(rest);
        if (jnum) { out += span("nm", esc(jnum[0])); i += jnum[0].length; continue; }
        out += esc(ch); i += 1; continue;
      }
      if (lang === "toml") {
        if (ch === "#") { out += span("c", imLinks(esc(rest))); break; }
        if (rest.indexOf('"""') === 0) {
          var tmk = i + 3, tmclosed = false;
          while (tmk < n) {
            if (text[tmk] === "\\" && tmk + 1 < n) { tmk += 2; continue; }
            if (text.slice(tmk, tmk + 3) === '"""') {
              tmk += 3;
              var tmExtra = 0;
              while (tmk < n && text[tmk] === '"' && tmExtra < 2) { tmk += 1; tmExtra += 1; }
              tmclosed = true; break;
            }
            tmk += 1;
          }
          out += span("s", esc(text.slice(i, tmk)));
          if (!tmclosed) state.raw = '"""';
          i = tmk;
          continue;
        }
        if (rest.indexOf("'''") === 0) {
          var te = text.indexOf("'''", i + 3), tj = te < 0 ? n : te + 3;
          out += span("s", esc(text.slice(i, tj)));
          if (te < 0) state.raw = "'''";
          i = tj;
          continue;
        }
        if (ch === "[" && /^\s*$/.test(text.slice(0, i))) {
          var tOpen = text[i + 1] === "[" ? "[[" : "[";
          var tClose = tOpen === "[[" ? "]]" : "]";
          var tEnd = -1, ts = i + tOpen.length, inQ = null;
          while (ts < n) {
            var tc = text[ts];
            if (inQ) {
              if (inQ === '"' && tc === "\\" && ts + 1 < n) { ts += 2; continue; }
              if (tc === inQ) inQ = null;
              ts += 1;
              continue;
            }
            if (tc === '"' || tc === "'") { inQ = tc; ts += 1; continue; }
            if (text.slice(ts, ts + tClose.length) === tClose) { tEnd = ts; break; }
            ts += 1;
          }
          if (tEnd > i + tOpen.length) {
            out += span("pp", esc(tOpen));
            var ti = i + tOpen.length;
            while (ti < tEnd) {
              var to0 = at[ti];
              if (to0 && D.symbols[to0[3]]) {
                var toEnd = Math.min(tEnd, Math.max(ti + 1, to0[2] - 1));
                out += occLink(to0, text.slice(ti, toEnd));
                ti = toEnd;
              } else {
                out += span("pp", esc(text[ti]));
                ti += 1;
              }
            }
            out += span("pp", esc(tClose));
            i = tEnd + tClose.length;
            continue;
          }
        }
        if (ch === '"' || ch === "'") {
          var tq = i + 1;
          while (tq < n && text[tq] !== ch) tq += (ch === '"' && text[tq] === "\\") ? 2 : 1;
          var tqend = tq < n ? tq + 1 : n;
          var tkey = /^\s*(?:\.|=)/.test(text.slice(tqend));
          var tcls = tkey ? "k" : "s";
          var tqo0 = at[i], tqo1 = at[i + 1];
          if (tqo0 && D.symbols[tqo0[3]]) {
            var tqo0End = Math.min(n, Math.max(tqend, tqo0[2] - 1));
            out += occLink(tqo0, text.slice(i, tqo0End));
            i = tqo0End;
            continue;
          } else if (tqo1 && D.symbols[tqo1[3]] && tqend > i + 2) {
            var tqiend = Math.min(tq, Math.max(i + 2, tqo1[2] - 1));
            out += span(tcls, esc(ch)) + occLink(tqo1, text.slice(i + 1, tqiend)) + (tqiend < tq ? span(tcls, esc(text.slice(tqiend, tq))) : "") + (tq < n ? span(tcls, esc(ch)) : "");
          } else {
            out += span(tcls, esc(text.slice(i, tqend)));
          }
          i = tqend;
          continue;
        }
        var tbo = at[i];
        if (tbo && D.symbols[tbo[3]]) {
          var tboEnd = Math.min(n, Math.max(i + 1, tbo[2] - 1));
          out += occLink(tbo, text.slice(i, tboEnd));
          i = tboEnd;
          continue;
        }
        var tkw = /^(?:true|false)(?![A-Za-z0-9_-])/.exec(rest);
        if (tkw) { out += span("k", tkw[0]); i += tkw[0].length; continue; }
        var tid = /^[A-Za-z_][A-Za-z0-9_-]*/.exec(rest);
        if (tid) {
          var tAfter = text.slice(i + tid[0].length);
          var tIsKey = /^\s*(?:\.|=)/.test(tAfter) && text.slice(0, i).indexOf("=") < 0;
          out += tIsKey ? span("k", esc(tid[0])) : esc(tid[0]);
          i += tid[0].length;
          continue;
        }
        var tnum = /^[+-]?(?:0[xXoObB][0-9A-Fa-f_]+|[0-9][0-9_]*(?:-[0-9]{2}-[0-9]{2}(?:[Tt ][0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]+)?)?(?:[Zz]|[+-][0-9]{2}:[0-9]{2})?)?|(?:\.[0-9_]+)?(?:[eE][+-]?[0-9_]+)?))/.exec(rest);
        if (tnum) { out += span("nm", esc(tnum[0])); i += tnum[0].length; continue; }
        out += esc(ch); i += 1; continue;
      }
      if (lang === "yaml") {
        if (ch === "#" && (i === 0 || /\s/.test(text[i - 1]))) { out += span("c", imLinks(esc(rest))); break; }
        if (i === 0) {
          var ydoc = /^(?:---|\.\.\.)(?=\s|$)/.exec(rest);
          if (ydoc) { out += span("pp", esc(ydoc[0])); i += ydoc[0].length; continue; }
        }
        if (ch === "&" || ch === "*" || ch === "!") {
          var ytag = /^(?:[&*][A-Za-z0-9_.-]+|![A-Za-z0-9_!/:.-]*)/.exec(rest);
          if (ytag) {
            var yto0 = at[i], yto1 = at[i + 1];
            if (yto0 && D.symbols[yto0[3]]) out += occLink(yto0, ytag[0]);
            else if (yto1 && D.symbols[yto1[3]] && ytag[0].length > 1) out += span("pp", esc(ch)) + occLink(yto1, ytag[0].slice(1));
            else out += span("pp", esc(ytag[0]));
            i += ytag[0].length;
            continue;
          }
        }
        if (ch === '"' || ch === "'") {
          var yq = i + 1;
          while (yq < n) {
            if (ch === '"' && text[yq] === "\\" && yq + 1 < n) { yq += 2; continue; }
            if (ch === "'" && text[yq] === "'" && text[yq + 1] === "'") { yq += 2; continue; }
            if (text[yq] === ch) break;
            yq += 1;
          }
          var yqend = yq < n ? yq + 1 : n;
          var ykey = /^\s*:(?:\s|$)/.test(text.slice(yqend));
          var ycls = ykey ? "k" : "s";
          var yqo0 = at[i], yqo1 = at[i + 1];
          if (yqo0 && D.symbols[yqo0[3]]) {
            out += occLink(yqo0, text.slice(i, yqend));
          } else if (yqo1 && D.symbols[yqo1[3]] && yqend > i + 2) {
            var yqiend = Math.min(yq, Math.max(i + 2, yqo1[2] - 1));
            out += span(ycls, esc(ch)) + occLink(yqo1, text.slice(i + 1, yqiend)) + (yqiend < yq ? span(ycls, esc(text.slice(yqiend, yq))) : "") + (yq < n ? span(ycls, esc(ch)) : "");
          } else {
            out += span(ycls, esc(text.slice(i, yqend)));
          }
          i = yqend;
          continue;
        }
        var ybo = at[i];
        if (ybo && D.symbols[ybo[3]]) {
          var yboEnd = Math.min(n, Math.max(i + 1, ybo[2] - 1));
          out += occLink(ybo, text.slice(i, yboEnd));
          i = yboEnd;
          continue;
        }
        if (/^(?:\s|-\s)*$/.test(text.slice(0, i))) {
          var ykm = /^([A-Za-z0-9_./-]+)(?=\s*:(?:\s|$))/.exec(rest);
          if (ykm) {
            out += span("k", esc(ykm[1]));
            i += ykm[1].length;
            continue;
          }
        }
        var ykw = /^(?:true|false|null|True|False|Null|TRUE|FALSE|NULL|yes|no|~)(?![A-Za-z0-9_-])/.exec(rest);
        if (ykw) { out += span("k", esc(ykw[0])); i += ykw[0].length; continue; }
        var ynum = /^-?(?:0[xXoO][0-9A-Fa-f_]+|[0-9][0-9_]*(?:\.[0-9_]+)?(?:[eE][+-]?[0-9_]+)?)(?![A-Za-z0-9_/-])/.exec(rest);
        if (ynum) { out += span("nm", esc(ynum[0])); i += ynum[0].length; continue; }
        var yid = /^[A-Za-z_][A-Za-z0-9_.-]*/.exec(rest);
        if (yid) { out += esc(yid[0]); i += yid[0].length; continue; }
        out += esc(ch); i += 1; continue;
      }
      var cLike = lang === "c" || lang === "js" || lang === "rs" || lang === "go" || lang === "java" || lang === "swift";
      if (cLike && rest.indexOf("//") === 0 || (!cLike && ch === "#")) {
        out += span("c", imLinks(esc(rest)));
        break;
      }
      if (cLike && rest.indexOf("/*") === 0) { state.block = (lang === "rs" || lang === "swift") ? (state.block || 0) + 1 : 1; out += span("c", "/*"); i += 2; continue; }
      if (lang === "rs") {
        var rm = /^(?:[bc])?r(#*)"/.exec(rest);
        if (rm) {
          var close = '"' + rm[1], re2 = text.indexOf(close, i + rm[0].length);
          var rj2 = re2 < 0 ? n : re2 + close.length;
          out += span("s", esc(text.slice(i, rj2)));
          if (re2 < 0) state.raw = close;
          i = rj2;
          continue;
        }
        if ((ch === "b" || ch === "c") && text[i + 1] === '"') {
          var bk = i + 2;
          while (bk < n && text[bk] !== '"') bk += text[bk] === "\\" ? 2 : 1;
          out += span("s", esc(text.slice(i, bk + 1)));
          i = bk + 1;
          continue;
        }
        if (ch === "'" || (ch === "b" && text[i + 1] === "'")) {
          var cm = /^b?'(?:\\(?:u\{[0-9A-Fa-f_]+\}|x[0-9A-Fa-f]{2}|.)|[\uD800-\uDBFF][\uDC00-\uDFFF]|[^'\\])'/.exec(rest);
          if (cm) { out += span("s", esc(cm[0])); i += cm[0].length; continue; }
          if (ch === "'") {
            var lt = /^'[A-Za-z_][A-Za-z0-9_]*/.exec(rest);
            if (lt) { out += span("pp", esc(lt[0])); i += lt[0].length; continue; }
            out += esc(ch); i += 1; continue;
          }
        }
        if (ch === "#" && (text[i + 1] === "[" || (text[i + 1] === "!" && text[i + 2] === "["))) {
          var am = /^#!?\[(?:[A-Za-z_][A-Za-z0-9_]*)?/.exec(rest);
          var pfx = text[i + 1] === "!" ? 3 : 2, hasOcc = false;
          for (var oi = i + pfx; oi < i + am[0].length; oi++) if (at[oi]) { hasOcc = true; break; }
          var alen = hasOcc ? pfx : am[0].length;
          out += span("pp", esc(text.slice(i, i + alen)));
          i += alen;
          continue;
        }
        var rid = /^r#[A-Za-z_][A-Za-z0-9_]*/.exec(rest);
        if (rid) {
          var rw = rid[0], ro = at[i];
          out += (ro && D.symbols[ro[3]]) ? '<a class="ref' + (ro[4] === "d" ? " def" : "") + '" href="#s/' + ro[3] + '">' + esc(rw) + "</a>" : esc(rw);
          i += rw.length;
          continue;
        }
      }
      if (lang === "go" && ch === "`") {
        var ge = text.indexOf("`", i + 1);
        var gj = ge < 0 ? n : ge + 1;
        out += span("s", esc(text.slice(i, gj)));
        if (ge < 0) state.raw = "`";
        i = gj;
        continue;
      }
      if (lang === "java" && rest.indexOf('"""') === 0) {
        var jk2 = i + 3, closed2 = false;
        while (jk2 < n) {
          if (text[jk2] === "\\" && jk2 + 1 < n) { jk2 += 2; continue; }
          if (text.slice(jk2, jk2 + 3) === '"""') { jk2 += 3; closed2 = true; break; }
          jk2 += 1;
        }
        out += span("s", esc(text.slice(i, jk2)));
        if (!closed2) state.raw = '"""';
        i = jk2;
        continue;
      }
      if (lang === "java" && ch === "@") {
        var ja = /^@[A-Za-z_$][A-Za-z0-9_$]*/.exec(rest);
        if (ja && ja[0] !== "@interface") {
          if (at[i + 1]) { out += span("pp", "@"); i += 1; continue; }
          out += span("pp", esc(ja[0]));
          i += ja[0].length;
          continue;
        }
      }
      if (lang === "swift") {
        var srm = /^(#+)"""/.exec(rest);
        if (srm) {
          var sclose = '"""' + srm[1], sh2 = srm[1], sk2 = i + srm[0].length, sclosed2 = false;
          while (sk2 < n) {
            if (text[sk2] === "\\" && text.slice(sk2 + 1, sk2 + 1 + sh2.length) === sh2 && sk2 + 1 + sh2.length < n) {
              sk2 += 2 + sh2.length; continue;
            }
            if (text.slice(sk2, sk2 + sclose.length) === sclose) { sk2 += sclose.length; sclosed2 = true; break; }
            sk2 += 1;
          }
          out += span("s", esc(text.slice(i, sk2)));
          if (!sclosed2) state.raw = sclose;
          i = sk2;
          continue;
        }
        var srs = /^(#+)"/.exec(rest);
        if (srs) {
          var sclose1 = '"' + srs[1], sh1 = srs[1], sk1 = i + srs[0].length;
          while (sk1 < n) {
            if (text[sk1] === "\\" && text.slice(sk1 + 1, sk1 + 1 + sh1.length) === sh1 && sk1 + 1 + sh1.length < n) {
              sk1 += 2 + sh1.length; continue;
            }
            if (text.slice(sk1, sk1 + sclose1.length) === sclose1) { sk1 += sclose1.length; break; }
            sk1 += 1;
          }
          out += span("s", esc(text.slice(i, sk1)));
          i = sk1;
          continue;
        }
        if (rest.indexOf('"""') === 0) {
          var sk3 = i + 3, sclosed3 = false;
          while (sk3 < n) {
            if (text[sk3] === "\\" && sk3 + 1 < n) { sk3 += 2; continue; }
            if (text.slice(sk3, sk3 + 3) === '"""') { sk3 += 3; sclosed3 = true; break; }
            sk3 += 1;
          }
          out += span("s", esc(text.slice(i, sk3)));
          if (!sclosed3) state.raw = '"""';
          i = sk3;
          continue;
        }
        if (ch === "@") {
          var sa = /^@[A-Za-z_][A-Za-z0-9_]*/.exec(rest);
          if (sa) {
            if (at[i + 1]) { out += span("pp", "@"); i += 1; continue; }
            out += span("pp", esc(sa[0]));
            i += sa[0].length;
            continue;
          }
        }
        if (ch === "#") {
          var sd = /^#[A-Za-z_][A-Za-z0-9_]*/.exec(rest);
          if (sd) {
            out += span("pp", esc(sd[0]));
            i += sd[0].length;
            continue;
          }
        }
        if (ch === "`") {
          var sbt = /^`[A-Za-z_][A-Za-z0-9_]*`/.exec(rest);
          if (sbt) {
            var sbo = at[i] || at[i + 1];
            out += (sbo && D.symbols[sbo[3]]) ? occLink(sbo, sbt[0]) : esc(sbt[0]);
            i += sbt[0].length;
            continue;
          }
        }
      }
      if (lang === "py") {
        var py3 = /^(?:[rRbBuUfF]{0,2})("""|''')/.exec(rest);
        if (py3) {
          var pq3 = py3[1], pk2 = i + py3[0].length, pclosed2 = false;
          while (pk2 < n) {
            if (text[pk2] === "\\" && pk2 + 1 < n) { pk2 += 2; continue; }
            if (text.slice(pk2, pk2 + 3) === pq3) { pk2 += 3; pclosed2 = true; break; }
            pk2 += 1;
          }
          out += span("s", esc(text.slice(i, pk2)));
          if (!pclosed2) state.raw = pq3;
          i = pk2;
          continue;
        }
      }
      if (ch === '"' || (lang !== "rs" && lang !== "swift" && ch === "'") || (lang === "js" && ch === "`")) {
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
      var id = ((lang === "js" || lang === "java") ? /^[A-Za-z_$][A-Za-z0-9_$]*/ : /^[A-Za-z_][A-Za-z0-9_]*/).exec(rest);
      if (id) {
        var w = id[0], o = at[i], piece, sm = kw[w] ? -1 : smAt(f, w, text, i);
        if (o && D.symbols[o[3]]) {
          piece = '<a class="ref' + (o[4] === "d" ? " def" : "") + (sm >= 0 ? " smv" : "") + '" href="#s/' + o[3] + '"' + (sm >= 0 ? ' data-sm="' + sm + '"' : "") + ">" + esc(w) + "</a>";
        } else if (sm >= 0) piece = '<span class="smv" data-lk="m:' + esc(f.path) + "#" + sm + '">' + esc(w) + "</span>";
        else if (lang === "rs" && !kw[w] && text[i + w.length] === "!" && text[i + w.length + 1] !== "=") {
          out += span("pp", esc(w + "!"));
          i += w.length + 1;
          continue;
        } else piece = kw[w] ? span("k", w) : esc(w);
        out += piece;
        i += w.length;
        continue;
      }
      var num = (lang === "rs"
        ? /^(?:0[xXoObB][0-9A-Fa-f_]+|[0-9][0-9_]*(?:\.(?!\.)[0-9_]+)?(?:[eE][+-]?[0-9_]+)?)(?:[A-Za-z][A-Za-z0-9_]*)?/
        : /^(?:0[xXoObB][0-9A-Fa-f_']+|[0-9][0-9_']*(?:\.(?!\.)[0-9_']+)?(?:[eE][+-]?[0-9_']+)?(?:[A-Za-z_][A-Za-z0-9_]*)?)/
      ).exec(rest);
      if (num) { out += span("nm", esc(num[0])); i += num[0].length; continue; }
      out += esc(ch);
      i += 1;
    }
    return out;
  }

  // the declaration of a symbol as written, with its name and parameter names: its first lines up to
  // the body or the semicolon
  function signature(s, lines) {
    var out = "", depth = 0;
    var f = D.files[s.f], isPy = !!(f && f.lang === "python"), isRs = !!(f && (f.lang === "rust" || langOf(f.path) === "rs"));
    var isCfg = !!(f && (f.lang === "toml" || f.lang === "json" || f.lang === "yaml"));
    if (isCfg) return s.sig || s.q;
    var isAtAttr = !!(f && (f.lang === "swift" || f.lang === "java" || langOf(f.path) === "swift" || langOf(f.path) === "java"));
    var start = s.l - 1;
    if (isRs) {
      var skipped = false;
      while (start < lines.length) {
        var tr = lines[start].trim();
        if (tr.indexOf("#[") === 0) {
          skipped = true;
          var ad = 0;
          while (start < lines.length) {
            var al = lines[start];
            for (var ai = 0; ai < al.length; ai++) {
              if (al[ai] === "[") ad++;
              else if (al[ai] === "]") ad--;
            }
            start++;
            if (ad <= 0) break;
          }
        } else if (skipped && (!tr || tr.indexOf("//") === 0)) {
          start++;
        } else {
          break;
        }
      }
      if (start >= lines.length) start = s.l - 1;
    } else if (isAtAttr) {
      var askipped = false;
      while (start < lines.length) {
        var atr = lines[start].trim();
        var attrOnly = false;
        if (atr.charAt(0) === "@" && atr.indexOf("@interface") !== 0) {
          attrOnly = true;
          var aix = 0, alen = atr.length;
          while (aix < alen) {
            while (aix < alen && /\s/.test(atr[aix])) aix++;
            if (aix >= alen || atr.slice(aix, aix + 2) === "//") break;
            if (atr[aix] !== "@") { attrOnly = false; break; }
            aix++;
            while (aix < alen && /[A-Za-z0-9_$.]/.test(atr[aix])) aix++;
            while (aix < alen && /\s/.test(atr[aix])) aix++;
            if (aix < alen && atr[aix] === "(") {
              var apd0 = 0;
              while (aix < alen) {
                if (atr[aix] === "(") apd0++;
                else if (atr[aix] === ")") { apd0--; if (apd0 === 0) { aix++; break; } }
                aix++;
              }
              if (apd0 > 0) break;
            }
          }
        }
        if (attrOnly) {
          askipped = true;
          var apd = 0;
          while (start < lines.length) {
            var aal = lines[start];
            for (var aai = 0; aai < aal.length; aai++) {
              if (aal[aai] === "(") apd++;
              else if (aal[aai] === ")") apd--;
            }
            start++;
            if (apd <= 0) break;
          }
        } else if (askipped && (!atr || atr.indexOf("//") === 0)) {
          start++;
        } else {
          break;
        }
      }
      if (start >= lines.length) start = s.l - 1;
    }
    for (var k = start; k < Math.min(lines.length, start + 9); k++) {
      var t = lines[k];
      for (var i = 0; i < t.length; i++) {
        var ch = t[i];
        if (ch === "(" || ch === "<" || ch === "[") depth++;
        else if (ch === ")" || ch === "]" || (ch === ">" && t[i - 1] !== "-")) { if (depth > 0) depth--; }
        else if (depth <= 0 && (ch === "{" || ch === ";" || (isPy && ch === ":" && t[i + 1] !== ":" && t[i - 1] !== ":" && /\)\s*$/.test(t.slice(0, i))))) {
          return (out + " " + t.slice(0, i)).replace(/\s+/g, " ").trim();
        }
      }
      out += " " + t;
    }
    return s.sig ? s.sig.replace(/\s*\(/, " " + sname(s) + "(") : s.q;
  }
  // ------------------------------------------------------------------ client-side control-flow SVG
  var CFG_CTRL = { "if": 1, "for": 1, range_for: 1, "while": 1, "do": 1, "switch": 1, "try": 1 };
  var CFG_EXIT = { "return": 1, "throw": 1, "break": 1, "continue": 1 };
  var CFG_SKIP = { block: 1 };
  function cfgStmts(f, sym) {
    return (f && sym && f.st && f.st[String(sym.id)]) || null;
  }
  function hasFlowchart(f, sym) {
    var st = cfgStmts(f, sym);
    if (!st || st.length < 3) return false;
    var ctrl = 0;
    for (var i = 0; i < st.length; i++) if (CFG_CTRL[st[i][2]]) ctrl++;
    return ctrl >= 2 || st.length >= 5;
  }
  function cfgClip(s, n) {
    s = String(s || "").replace(/\s+/g, " ").trim();
    return s.length > n ? s.slice(0, n - 1) + "..." : s;
  }
  function cfgRegionTitle(f, a, b) {
    var regs = (f && f.regions) || [];
    var best = null, bestSpan = 1e9;
    for (var i = 0; i < regs.length; i++) {
      var r = regs[i];
      if (!r || !r.title || r.kind === "function" || r.kind === "preamble") continue;
      if (r.a <= a && r.b >= b) {
        var sp = r.b - r.a;
        if (sp < bestSpan) { best = r.title; bestSpan = sp; }
      }
    }
    return best;
  }
  function cfgStageLabel(f, group) {
    var a = group[0][0], b = group[group.length - 1][1];
    var rt = cfgRegionTitle(f, a, b);
    if (rt) return cfgClip(rt, 36);
    var calls = [], seen = {};
    for (var i = 0; i < group.length; i++) {
      var p = group[i][4] || {};
      var c = p.callee || "";
      if (c) {
        var short = c.split("::").pop().split(".").pop();
        if (short && !seen[short]) { seen[short] = 1; calls.push(short); }
      }
    }
    if (!calls.length && f && f.occ) {
      for (var j = 0; j < f.occ.length; j++) {
        var o = f.occ[j];
        if (o[0] >= a && o[0] <= b && o[4] !== "d" && o[3] && D.symbols[o[3]]) {
          var sn = sname(D.symbols[o[3]]);
          if (sn && !seen[sn]) { seen[sn] = 1; calls.push(sn); if (calls.length >= 2) break; }
        }
      }
    }
    if (calls.length) return cfgClip(calls.slice(0, 2).join(", ") + (calls.length > 2 ? " +" + (calls.length - 2) : ""), 36);
    var p0 = group[0][4] || {};
    var txt = p0.head || p0.lhs || p0.text || (p0.vars && p0.vars[0] ? p0.vars[0][0] : "");
    return cfgClip(txt || ("Steps L" + a + (b > a ? "-" + b : "")), 36);
  }
  function cfgIsBp(bp, a, b) {
    for (var i = 0; i < bp.length; i++) {
      if ((bp[i][2] === "check" || bp[i][2] === "log") && bp[i][0] <= a && bp[i][1] >= b) return true;
    }
    return false;
  }
  function buildCfgIR(f, sym, opts) {
    var raw = cfgStmts(f, sym) || [];
    var bp = (!opts.showChecks && f && f.bp) ? f.bp : [];
    var kids = {};
    var roots = [];
    for (var i = 0; i < raw.length; i++) {
      var par = raw[i][3];
      if (par == null || par < 0 || par >= raw.length) roots.push(i);
      else (kids[par] = kids[par] || []).push(i);
    }
    // Normalize ungrouped switch/case siblings for older indexes
    for (var si = 0; si < raw.length; si++) {
      if (raw[si][2] !== "switch" || !kids[si]) continue;
      var sk = kids[si], nk = [], curCase = -1;
      for (var k = 0; k < sk.length; k++) {
        var ci = sk[k];
        if (raw[ci][2] === "case") { curCase = ci; nk.push(ci); }
        else if (curCase >= 0) { (kids[curCase] = kids[curCase] || []).push(ci); }
        else nk.push(ci);
      }
      kids[si] = nk;
    }
    var budget = { used: 0, max: opts.expandAll ? 140 : 28, folded: false, hiddenBp: 0 };
    var maxDepth = opts.expandAll ? 10 : 3;

    function flattenBlocks(idxs) {
      var out = [];
      (idxs || []).forEach(function (idx) {
        if (raw[idx][2] === "block") out = out.concat(flattenBlocks(kids[idx] || []));
        else out.push(idx);
      });
      return out;
    }
    function convertList(idxs, depth) {
      idxs = flattenBlocks(idxs);
      var nodes = [], straight = [];
      function flush() {
        if (!straight.length) return;
        var a = straight[0][0], b = straight[straight.length - 1][1];
        budget.used++;
        nodes.push({ t: "stage", label: cfgStageLabel(f, straight), a: a, b: b, sub: "L" + a + (b > a ? "-" + b : "") });
        straight = [];
      }
      for (var i = 0; i < idxs.length; i++) {
        var idx = idxs[i], s = raw[idx], kd = s[2], p = s[4] || {};
        if (cfgIsBp(bp, s[0], s[1])) { budget.hiddenBp++; continue; }
        if (depth >= maxDepth || budget.used >= budget.max) {
          flush();
          var a0 = s[0], b0 = raw[idxs[idxs.length - 1]][1], rem = idxs.length - i;
          budget.folded = true;
          nodes.push({ t: "fold", label: "+ " + rem + " step" + (rem === 1 ? "" : "s"), sub: "L" + a0 + "-" + b0, a: a0, b: b0 });
          break;
        }
        if (CFG_EXIT[kd]) {
          flush();
          budget.used++;
          var elab = kd + (p.expr ? " " + p.expr : "");
          nodes.push({ t: "exit", label: cfgClip(elab, 26), a: s[0], b: s[1], kind: kd });
        } else if (kd === "if") {
          flush();
          var ch = kids[idx] || [], thenIds = [], elseIds = [];
          for (var c = 0; c < ch.length; c++) {
            if (raw[ch[c]][2] === "else") elseIds = kids[ch[c]] || [];
            else thenIds.push(ch[c]);
          }
          var rawHead = String(p.head || "if").trim();
          var isSwiftGuard = /^guard(?:\s|$)/i.test(rawHead) || !!p.guard;
          var cond = cfgClip(rawHead.replace(/^if\s*/i, "").replace(/^\((.*)\)$/, "$1"), 28);
          var flatThen = flattenBlocks(thenIds);
          // Guard-if compression: short no-else branch (no nested control flow) ending in return/throw/break/continue
          if (!elseIds.length && flatThen.length >= 1 && flatThen.length <= 2 &&
              CFG_EXIT[raw[flatThen[flatThen.length - 1]][2]] &&
              (flatThen.length === 1 || !CFG_CTRL[raw[flatThen[0]][2]])) {
            var last = raw[flatThen[flatThen.length - 1]], lp = last[4] || {};
            budget.used += 2;
            nodes.push({
              t: "guard", cond: cond || "check", a: s[0], b: s[1], inv: isSwiftGuard,
              exitLabel: cfgClip(last[2] + (lp.expr ? " " + lp.expr : ""), 22), exitA: last[0], exitB: last[1]
            });
          } else {
            budget.used++;
            nodes.push({
              t: "branch", cond: cond || "condition", a: s[0], b: s[1],
              yesLbl: isSwiftGuard ? "no" : undefined,
              noLbl: isSwiftGuard ? "yes" : undefined,
              yes: convertList(thenIds, depth + 1),
              no: elseIds.length ? convertList(elseIds, depth + 1) : []
            });
          }
        } else if (kd === "for" || kd === "range_for" || kd === "while" || kd === "do") {
          flush();
          budget.used++;
          var lhead = cfgClip(p.head || kd, 30);
          var lkids = (kids[idx] || []).filter(function (ci) { return raw[ci][2] !== "else"; });
          nodes.push({ t: "loop", cond: lhead, a: s[0], b: s[1], body: convertList(lkids, depth + 1) });
        } else if (kd === "switch") {
          flush();
          budget.used++;
          var cases = [];
          (kids[idx] || []).forEach(function (ci) {
            if (raw[ci][2] === "case") {
              cases.push({
                label: cfgClip((raw[ci][4] && raw[ci][4].head) || "case", 20),
                a: raw[ci][0], b: raw[ci][1],
                body: convertList(kids[ci] || [], depth + 1)
              });
            }
          });
          nodes.push({ t: "switch", cond: cfgClip(p.head || "switch", 28), a: s[0], b: s[1], cases: cases });
        } else if (kd === "try") {
          flush();
          budget.used++;
          var tBody = [], cKids = [], eKids = [], fKids = [];
          (kids[idx] || []).forEach(function (ci) {
            var ck = raw[ci][2];
            if (ck === "catch") cKids.push(ci);
            else if (ck === "finally") fKids.push(ci);
            else if (ck === "else") eKids.push(ci);
            else tBody.push(ci);
          });
          var okIds = tBody.concat(eKids.reduce(function (acc, ci) { return acc.concat(kids[ci] || []); }, []));
          nodes.push({
            t: "branch", cond: "try", a: s[0], b: s[1], yesLbl: "ok", noLbl: "catch",
            yes: convertList(okIds, depth + 1),
            no: cKids.length ? convertList(cKids.reduce(function (acc, ci) { return acc.concat(kids[ci] || []); }, []), depth + 1) : []
          });
          if (fKids.length) {
            var finIds = fKids.reduce(function (acc, ci) { return acc.concat(kids[ci] || []); }, []);
            nodes = nodes.concat(convertList(finIds, depth + 1));
          }
        } else if (kd === "with") {
          straight.push(s);
          var wk = kids[idx] || [];
          if (wk.length) {
            flush();
            nodes = nodes.concat(convertList(wk, depth + 1));
          }
        } else {
          straight.push(s);
        }
      }
      flush();
      return nodes;
    }
    var seq = convertList(roots, 0);
    return { seq: seq, folded: budget.folded, hiddenBp: budget.hiddenBp, sym: sym };
  }
  function renderCfgSvg(ir, f) {
    var NW = 196, NH = 42, DW = 186, DH = 50, PW = 148, PH = 30, VG = 24, HG = 28, LR = 26;
    function mSeq(list) {
      if (!list || !list.length) return { w: 40, h: 0, cx: 20, items: [] };
      var items = list.map(mNode), w = 0, h = 0, maxL = 0, maxR = 0;
      items.forEach(function (it, i) {
        maxL = Math.max(maxL, it.cx);
        maxR = Math.max(maxR, it.w - it.cx);
        h += it.h + (i ? VG : 0);
      });
      w = maxL + maxR;
      return { w: w, h: h, cx: maxL, items: items };
    }
    function mNode(n) {
      if (n.t === "stage" || n.t === "fold") return { n: n, w: NW, h: NH, cx: NW / 2 };
      if (n.t === "exit") return { n: n, w: PW, h: PH, cx: PW / 2 };
      if (n.t === "guard") return { n: n, w: DW + HG + PW, h: DH, cx: DW / 2 };
      if (n.t === "loop") {
        var bm = mSeq(n.body);
        var cx = LR + Math.max(DW / 2, bm.cx);
        var rClear = Math.max(DW / 2 + 28, bm.w - bm.cx + 16);
        var w = cx + rClear;
        return { n: n, w: w, h: bm.h ? DH + VG + bm.h + 14 : DH, cx: cx, rClear: rClear, body: bm };
      }
      if (n.t === "branch") {
        var ym = mSeq(n.yes), nm = mSeq(n.no);
        // Ensure both branch arms clear the diamond tips (DW/2 + 16) so wires never reverse backwards
        var minArm = DW / 2 + 16;
        var lOff = Math.max(minArm, ym.w - ym.cx + HG / 2);
        var rOff = Math.max(minArm, nm.cx + HG / 2);
        var cx = Math.max(DW / 2, lOff + ym.cx);
        var rightW = Math.max(DW / 2, rOff + Math.max(nm.w - nm.cx, 16));
        var totalW = cx + rightW;
        var bh = Math.max(ym.h, nm.h, 24);
        return { n: n, w: totalW, h: DH + VG + bh + 18, cx: cx, yes: ym, no: nm, lOff: lOff, rOff: rOff };
      }
      if (n.t === "switch") {
        var allCases = n.cases || [];
        var shown = allCases.slice(0, 5);
        var cms = shown.map(function (cs) { return { cs: cs, m: mSeq(cs.body) }; });
        if (allCases.length > 5) {
          var rest = allCases.slice(5);
          var fNode = { t: "fold", label: "+ " + rest.length + " cases", sub: "L" + rest[0].a + "-" + rest[rest.length - 1].b, a: rest[0].a, b: rest[rest.length - 1].b };
          cms.push({ cs: { label: "more" }, m: mSeq([fNode]) });
        }
        if (!cms.length) return { n: n, w: DW, h: DH, cx: DW / 2, cms: [] };
        var tw = 0, mh = 0;
        cms.forEach(function (c, i) {
          c.cw = Math.max(c.m.w, 120);
          tw += c.cw + (i ? 18 : 0);
          mh = Math.max(mh, c.m.h + 36);
        });
        tw = Math.max(tw, DW);
        return { n: n, w: tw, h: DH + VG + mh + 18, cx: tw / 2, cms: cms };
      }
      return { n: n, w: NW, h: NH, cx: NW / 2 };
    }

    var startM = { n: { t: "start", label: cfgClip(sname(ir.sym), 28), a: ir.sym.l, b: ir.sym.l }, w: PW + 24, h: PH, cx: (PW + 24) / 2 };
    var endM = { n: { t: "end", label: "End", a: ir.sym.e, b: ir.sym.e }, w: 92, h: PH, cx: 46 };
    var bodyM = mSeq(ir.seq);
    var pad = 20;
    var rootCx = pad + Math.max(startM.cx, bodyM.cx, endM.cx);
    var totalW = rootCx + Math.max(startM.w - startM.cx, bodyM.w - bodyM.cx, endM.w - endM.cx) + pad;
    var totalH = pad + startM.h + VG + bodyM.h + (bodyM.h ? VG : 0) + endM.h + pad;

    var edges = [], shapes = [];
    function arrow(d, cls) { edges.push('<path class="cfg-edge' + (cls ? " " + cls : "") + '" d="' + d + '" marker-end="url(#cfg-arr)"/>'); }
    function lbl(x, y, t, cls) { shapes.push('<text class="cfg-lbl' + (cls ? " " + cls : "") + '" x="' + x.toFixed(1) + '" y="' + y.toFixed(1) + '">' + esc(t) + "</text>"); }
    function cfgNotePinSvg(px, py, hits, fpath, sym, a, b, isStart) {
      if (!hits || !hits.length) return "";
      var primary = hits[0];
      var st = primary.status || "";
      var bg = st === "reviewed" ? "var(--rv-rev-bg)" : st === "question" ? "var(--rv-q-bg)" : st === "suspect" ? "var(--rv-sus-bg)" : "var(--rv-note-bg)";
      var bd = st === "reviewed" ? "var(--rv-rev-bd)" : st === "question" ? "var(--rv-q-bd)" : st === "suspect" ? "var(--rv-sus-bd)" : "var(--rv-note-bd)";
      var fg = st === "reviewed" ? "var(--rv-rev-fg)" : st === "question" ? "var(--rv-q-fg)" : st === "suspect" ? "var(--rv-sus-fg)" : "var(--rv-note-fg)";
      var lbl = isStart ? sname(sym) : (base(fpath) + " L" + a + (b && b !== a ? "-" + b : ""));
      var tip = primary.body ? firstLine(primary.body, 120) : (st ? "Status: " + st.replace("_", " ") : "Note");
      if (hits.length > 1) tip += " (+" + (hits.length - 1) + " more)";
      var w = hits.length > 1 ? 26 : 18;
      var ids = hits.map(function (x) { return x.id; }).join(",");
      return '<g class="cfg-note-pin" data-rvcfg-t="' + esc(primary.target) + '" data-rvcfg-ids="' + esc(ids) + '" data-rvcfg-lbl="' + esc(lbl) + '" data-rvcfg-a="' + (a || 0) + '" data-rvcfg-b="' + (b || 0) + '">' +
        "<title>" + esc(tip) + "</title>" +
        '<rect class="cfg-np-bg" x="' + (px - w).toFixed(1) + '" y="' + py.toFixed(1) + '" width="' + w + '" height="16" rx="4" fill="' + bg + '" stroke="' + bd + '" stroke-width="1.2"/>' +
        '<path d="M' + (px - w + 4).toFixed(1) + " " + (py + 3).toFixed(1) + 'h8v7l-2.5 2.5h-5.5z" fill="' + fg + '" fill-opacity=".18" stroke="' + fg + '" stroke-width="1.1" stroke-linejoin="round"/>' +
        '<path d="M' + (px - w + 9.5).toFixed(1) + " " + (py + 10).toFixed(1) + 'h2.5l-2.5 2.5z" fill="' + fg + '" fill-opacity=".5"/>' +
        (hits.length > 1 ? '<text x="' + (px - 6).toFixed(1) + '" y="' + (py + 11.5).toFixed(1) + '" font-size="9" font-weight="700" text-anchor="middle" fill="' + fg + '">' + hits.length + "</text>" : "") +
        "</g>";
    }
    function drawBox(x, y, w, h, cls, title, sub, a, b, fold, isStart) {
      var hits = revCfgNotesForRange(f, ir.sym, a, b, !!isStart);
      var g = '<g class="cfg-node ' + cls + '" data-a="' + (a || 0) + '" data-b="' + (b || 0) + '"' + (fold ? ' data-cfgfold="1"' : "") + '>';
      g += '<rect x="' + x.toFixed(1) + '" y="' + y.toFixed(1) + '" width="' + w + '" height="' + h + '" rx="' + (cls === "cfg-exit" || cls === "cfg-term" ? h / 2 : 7) + '"/>';
      g += '<text class="cfg-t" x="' + (x + w / 2).toFixed(1) + '" y="' + (y + (sub ? 18 : h / 2 + 4)).toFixed(1) + '">' + esc(title) + "</text>";
      if (sub) g += '<text class="cfg-s" x="' + (x + w / 2).toFixed(1) + '" y="' + (y + 33).toFixed(1) + '">' + esc(sub) + "</text>";
      g += cfgNotePinSvg(x + w - 3, y - 5, hits, f.path, ir.sym, a, b, !!isStart);
      g += "</g>";
      shapes.push(g);
    }
    function drawDiamond(cx, y, w, h, title, a, b, cls) {
      // Scope decision/loop diamonds to their header line `a` so inner stage notes do not duplicate onto enclosing diamonds
      var hits = revCfgNotesForRange(f, ir.sym, a, a, false);
      var cy = y + h / 2, pts = cx.toFixed(1) + "," + y.toFixed(1) + " " + (cx + w / 2).toFixed(1) + "," + cy.toFixed(1) + " " +
        cx.toFixed(1) + "," + (y + h).toFixed(1) + " " + (cx - w / 2).toFixed(1) + "," + cy.toFixed(1);
      shapes.push('<g class="cfg-node ' + (cls || "cfg-dec") + '" data-a="' + (a || 0) + '" data-b="' + (b || 0) + '" data-note-b="' + (a || 0) + '">' +
        '<polygon points="' + pts + '"/>' +
        '<text class="cfg-t" x="' + cx.toFixed(1) + '" y="' + (cy + 4).toFixed(1) + '">' + esc(title) + "</text>" +
        cfgNotePinSvg(cx + w / 2 - 4, y + 2, hits, f.path, ir.sym, a, a, false) + "</g>");
    }

    function drawSeq(seqM, cx, y) {
      var curY = y, prevExit = null;
      for (var i = 0; i < seqM.items.length; i++) {
        var it = seqM.items[i];
        if (prevExit && !prevExit.term) arrow("M" + prevExit.x.toFixed(1) + " " + prevExit.y.toFixed(1) + " L" + cx.toFixed(1) + " " + curY.toFixed(1));
        prevExit = drawNode(it, cx, curY);
        curY += it.h + VG;
      }
      return prevExit || { x: cx, y: y, term: false };
    }
    function drawNode(it, cx, y) {
      var n = it.n;
      if (n.t === "stage") { drawBox(cx - NW / 2, y, NW, NH, "cfg-stage", n.label, n.sub, n.a, n.b); return { x: cx, y: y + NH, term: false }; }
      if (n.t === "fold") { drawBox(cx - NW / 2, y, NW, NH, "cfg-fold", n.label, n.sub, n.a, n.b, true); return { x: cx, y: y + NH, term: false }; }
      if (n.t === "exit") { drawBox(cx - PW / 2, y, PW, PH, "cfg-exit", n.label, "", n.a, n.b); return { x: cx, y: y + PH, term: true }; }
      if (n.t === "guard") {
        drawDiamond(cx, y, DW, DH, n.cond, n.a, n.b, "cfg-dec");
        var gx = cx + DW / 2 + HG, gy = y + (DH - PH) / 2;
        arrow("M" + (cx + DW / 2).toFixed(1) + " " + (y + DH / 2).toFixed(1) + " L" + gx.toFixed(1) + " " + (y + DH / 2).toFixed(1), n.inv ? "cfg-no" : "cfg-yes");
        lbl(cx + DW / 2 + 12, y + DH / 2 - 5, n.inv ? "no" : "yes");
        if (n.inv) lbl(cx + 12, y + DH + 14, "yes");
        drawBox(gx, gy, PW, PH, "cfg-exit", n.exitLabel, "", n.exitA, n.exitB);
        return { x: cx, y: y + DH, term: false };
      }
      if (n.t === "loop") {
        drawDiamond(cx, y, DW, DH, n.cond, n.a, n.b, "cfg-loop");
        var botY = y + it.h;
        if (it.body && it.body.items.length) {
          var by = y + DH + VG;
          arrow("M" + cx.toFixed(1) + " " + (y + DH).toFixed(1) + " L" + cx.toFixed(1) + " " + by.toFixed(1));
          var ex = drawSeq(it.body, cx, by);
          var railX = cx - it.cx + 10;
          var backY = Math.max(ex.y + 8, botY - 6);
          if (!ex.term) {
            arrow("M" + ex.x.toFixed(1) + " " + ex.y.toFixed(1) + " L" + ex.x.toFixed(1) + " " + backY.toFixed(1) +
              " L" + railX.toFixed(1) + " " + backY.toFixed(1) + " L" + railX.toFixed(1) + " " + (y + DH / 2).toFixed(1) +
              " L" + (cx - DW / 2).toFixed(1) + " " + (y + DH / 2).toFixed(1), "cfg-back");
          }
          // Done exit from right corner of loop diamond down to botY (clears "done" label inside reserved width)
          var rx = cx + it.rClear - 4;
          edges.push('<path class="cfg-edge" d="M' + (cx + DW / 2).toFixed(1) + " " + (y + DH / 2).toFixed(1) +
            " L" + rx.toFixed(1) + " " + (y + DH / 2).toFixed(1) + " L" + rx.toFixed(1) + " " + botY.toFixed(1) +
            " L" + cx.toFixed(1) + " " + botY.toFixed(1) + '"/>');
          lbl(cx + DW / 2 + 14, y + DH / 2 - 6, "done");
          return { x: cx, y: botY, term: false };
        }
        return { x: cx, y: y + it.h, term: false };
      }
      if (n.t === "branch") {
        drawDiamond(cx, y, DW, DH, n.cond, n.a, n.b, "cfg-dec");
        var by = y + DH + VG, botY = y + it.h;
        var lCx = cx - it.lOff;
        var rCx = cx + it.rOff;
        // Left (Yes) branch
        edges.push('<path class="cfg-edge cfg-yes" d="M' + (cx - DW / 2).toFixed(1) + " " + (y + DH / 2).toFixed(1) +
          " L" + lCx.toFixed(1) + " " + (y + DH / 2).toFixed(1) + " L" + lCx.toFixed(1) + " " + by.toFixed(1) + '" marker-end="url(#cfg-arr)"/>');
        lbl(cx - DW / 2 - 14, y + DH / 2 - 6, n.yesLbl || "yes");
        var yEx = it.yes.items.length ? drawSeq(it.yes, lCx, by) : { x: lCx, y: by, term: false };
        if (!yEx.term) edges.push('<path class="cfg-edge" d="M' + yEx.x.toFixed(1) + " " + yEx.y.toFixed(1) + " L" + yEx.x.toFixed(1) + " " + botY.toFixed(1) + " L" + cx.toFixed(1) + " " + botY.toFixed(1) + '"/>');
        // Right (No) branch
        edges.push('<path class="cfg-edge cfg-no" d="M' + (cx + DW / 2).toFixed(1) + " " + (y + DH / 2).toFixed(1) +
          " L" + rCx.toFixed(1) + " " + (y + DH / 2).toFixed(1) + " L" + rCx.toFixed(1) + " " + (it.no.items.length ? by : botY).toFixed(1) +
          (it.no.items.length ? '" marker-end="url(#cfg-arr)"/>' : " L" + cx.toFixed(1) + " " + botY.toFixed(1) + '"/>'));
        lbl(cx + DW / 2 + 14, y + DH / 2 - 6, n.noLbl || "no");
        var nEx = it.no.items.length ? drawSeq(it.no, rCx, by) : { x: rCx, y: botY, term: false };
        if (it.no.items.length && !nEx.term) edges.push('<path class="cfg-edge" d="M' + nEx.x.toFixed(1) + " " + nEx.y.toFixed(1) + " L" + nEx.x.toFixed(1) + " " + botY.toFixed(1) + " L" + cx.toFixed(1) + " " + botY.toFixed(1) + '"/>');
        return { x: cx, y: botY, term: yEx.term && nEx.term && it.no.items.length > 0 };
      }
      if (n.t === "switch") {
        drawDiamond(cx, y, DW, DH, n.cond, n.a, n.b, "cfg-dec");
        var botY = y + it.h;
        if (!it.cms.length) return { x: cx, y: y + DH, term: false };
        var curX = cx - it.w / 2, lblY = y + DH + 20, bodyY = y + DH + 36;
        it.cms.forEach(function (c) {
          var ccx = curX + (c.cw - c.m.w) / 2 + c.m.cx;
          edges.push('<path class="cfg-edge" d="M' + cx.toFixed(1) + " " + (y + DH).toFixed(1) + " L" + cx.toFixed(1) + " " + (y + DH + 8).toFixed(1) +
            " L" + ccx.toFixed(1) + " " + (y + DH + 8).toFixed(1) + " L" + ccx.toFixed(1) + " " + bodyY.toFixed(1) + '" marker-end="url(#cfg-arr)"/>');
          lbl(ccx, lblY, c.cs.label);
          var cex = c.m.items.length ? drawSeq(c.m, ccx, bodyY) : { x: ccx, y: bodyY + 8, term: false };
          if (!cex.term) edges.push('<path class="cfg-edge" d="M' + cex.x.toFixed(1) + " " + cex.y.toFixed(1) + " L" + cex.x.toFixed(1) + " " + botY.toFixed(1) + " L" + cx.toFixed(1) + " " + botY.toFixed(1) + '"/>');
          curX += c.cw + 18;
        });
        return { x: cx, y: botY, term: false };
      }
      return { x: cx, y: y + NH, term: false };
    }

    var sy = pad;
    drawBox(rootCx - startM.w / 2, sy, startM.w, startM.h, "cfg-term", startM.n.label, "", ir.sym.l, ir.sym.l, false, true);
    var bodyY = sy + startM.h + VG;
    if (bodyM.items.length) {
      arrow("M" + rootCx.toFixed(1) + " " + (sy + startM.h).toFixed(1) + " L" + rootCx.toFixed(1) + " " + bodyY.toFixed(1));
      var lastEx = drawSeq(bodyM, rootCx, bodyY);
      var endY = bodyY + bodyM.h + VG;
      if (!lastEx.term) arrow("M" + lastEx.x.toFixed(1) + " " + lastEx.y.toFixed(1) + " L" + rootCx.toFixed(1) + " " + endY.toFixed(1));
      drawBox(rootCx - endM.w / 2, endY, endM.w, endM.h, "cfg-term", "End", "", ir.sym.e, ir.sym.e);
    }
    return '<svg class="flowsvg" viewBox="0 0 ' + Math.ceil(totalW) + " " + Math.ceil(totalH) + '" width="' + Math.ceil(totalW) + '" height="' + Math.ceil(totalH) + '">' +
      '<defs><marker id="cfg-arr" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M0,1 L9,5 L0,9 z" fill="currentColor"/></marker></defs>' +
      '<g class="cfg-edges">' + edges.join("") + "</g><g class=\"cfg-shapes\">" + shapes.join("") + "</g></svg>";
  }
  var FLOW_OPEN_SYM = null;
  var FLOW_REDRAW = null;
  function mountFlowBox(f, sym, openByDefault) {
    FLOW_REDRAW = null;
    var slot = document.getElementById("flowslot");
    if (!slot || !sym || !hasFlowchart(f, sym)) return;
    var state = { open: !!(openByDefault || FLOW_OPEN_SYM === sym.id), showChecks: false, expandAll: false };
    function draw() {
      var ir = buildCfgIR(f, sym, state);
      var h = '<div class="flowbox' + (state.open ? " open" : "") + '"><div class="flowbar">' +
        '<button type="button" class="flowtog" aria-expanded="' + state.open + '">' + (state.open ? "Hide flowchart" : "Show flowchart") + "</button>" +
        '<span class="small muted">Control flow from indexed statements (click any step to jump to its lines)</span>';
      if (state.open) {
        if (ir.hiddenBp > 0 || state.showChecks) {
          h += '<label class="flowopt small"><input type="checkbox" data-cfgchk="1"' + (state.showChecks ? " checked" : "") + "> Show checks/logs</label>";
        }
        if (ir.folded || state.expandAll) {
          h += '<button type="button" class="flowexp" data-cfgexp="1">' + (state.expandAll ? "Collapse folds" : "Expand all") + "</button>";
        }
      }
      h += "</div>";
      if (state.open) h += '<div class="flowscroll">' + renderCfgSvg(ir, f) + "</div>";
      h += "</div>";
      slot.innerHTML = h;
      var tog = slot.querySelector(".flowtog");
      if (tog) tog.onclick = function () { state.open = !state.open; FLOW_OPEN_SYM = state.open ? sym.id : null; draw(); syncMargin(); };
      var chk = slot.querySelector('[data-cfgchk="1"]');
      if (chk) chk.onchange = function () { state.showChecks = !!chk.checked; draw(); syncMargin(); };
      var exp = slot.querySelector('[data-cfgexp="1"]');
      if (exp) exp.onclick = function () { state.expandAll = !state.expandAll; draw(); syncMargin(); };
      Array.prototype.forEach.call(slot.querySelectorAll(".cfg-note-pin"), function (pin) {
        pin.onclick = function (ev) {
          ev.preventDefault();
          ev.stopPropagation();
          var rt = pin.getAttribute("data-rvcfg-t");
          var rl = pin.getAttribute("data-rvcfg-lbl") || rt;
          var pa = +pin.getAttribute("data-rvcfg-a") || 0, pb = +pin.getAttribute("data-rvcfg-b") || pa;
          var ids = (pin.getAttribute("data-rvcfg-ids") || "").split(",").filter(Boolean);
          var extra = ids.slice(1).map(function (id) { return REV.byId[id]; }).filter(function (x) { return x && !x.deleted; });
          var rr = pin.getBoundingClientRect ? pin.getBoundingClientRect() : { left: 160, bottom: 140 };
          var mL = /^file:.+:(\d+)$/.exec(rt);
          var la = mL ? revLineAnchorFor(f.path, +mL[1], +mL[1]) : (pa ? revLineAnchorFor(f.path, pa, pb) : null);
          revOpenNoteView(rt, rl, { x: rr.left, y: rr.bottom + 6 }, { lineAnchor: la, extraNotes: extra });
        };
      });
      Array.prototype.forEach.call(slot.querySelectorAll(".cfg-node"), function (nd) {
        nd.onclick = function (ev) {
          if (ev && ev.target && ev.target.closest && ev.target.closest(".cfg-note-pin")) return;
          if (nd.getAttribute("data-cfgfold") === "1" && !state.expandAll) { state.expandAll = true; draw(); syncMargin(); return; }
          var wasActive = nd.classList.contains("cfg-active");
          Array.prototype.forEach.call(slot.querySelectorAll(".cfg-node.cfg-active"), function (el) { el.classList.remove("cfg-active"); });
          if (!wasActive) nd.classList.add("cfg-active");
          var a = +nd.getAttribute("data-a") || 0, b = +nd.getAttribute("data-b") || a;
          if (!a) return;
          Array.prototype.forEach.call(document.querySelectorAll("tr.cfg-hl"), function (tr) { tr.classList.remove("cfg-hl"); });
          if (wasActive) return;
          var first = null;
          for (var ln = a; ln <= Math.max(a, b); ln++) {
            var tr = document.getElementById("L" + ln);
            if (tr) { tr.classList.add("cfg-hl"); if (!first) first = tr; }
          }
          var sc = $("view").querySelector(".codescroll");
          if (sc && first && first.offsetTop != null) sc.scrollTop = Math.max(0, first.offsetTop - 48);
        };
      });
    }
    draw();
    FLOW_REDRAW = function () {
      var prevScroll = slot.querySelector(".flowscroll") ? slot.querySelector(".flowscroll").scrollTop : 0;
      draw();
      var ns = slot.querySelector(".flowscroll");
      if (ns && prevScroll) ns.scrollTop = prevScroll;
    };
  }

  function renderCode(f, line, sym, raw, openFlow) {
    var lines = f.text == null ? [] : f.text.split("\n");
    if (lines.length > 1 && lines[lines.length - 1] === "") lines.pop();
    var h;
    var wc = workingCopy(f);
    var cHash = (D.project.commit || "").slice(0, 12);
    var bar = '<div class="codebar"><button type="button" class="focusbtn" data-focus="1" title="Hide the outline and the right pane (F); Esc or F leaves">Focus</button><span class="muted">' +
      (cHash ? 'Commit ' + esc(cHash) + (f.unindexed ? ", the file at build time (not indexed)" : ", as indexed") : (f.unindexed ? "File at build time (not indexed)" : "As indexed")) + "</span>" +
      (f.text == null ? "" : '<a href="' + esc(raw ? "#f/" + f.path : "#raw/" + f.path) + '">' + (raw ? "Show the annotated code" : "Show the raw file") + "</a>") +
      (wc ? '<a href="' + esc(wc) + '" target="_blank">Open the working copy</a>' : "") + "</div>";
    if (sym) {
      var sbody = (sym.p ? ledeMore(sym.p, sym.gl && sym.gl.plain) : "") + locLine({ t: "symbol", id: sym.id }) + '<pre class="sig">' + esc(signature(sym, lines)) + "</pre>";
      h = levelHead(kindName(sym), sname(sym), "code", staleTag(sym), sbody);
    } else {
      var fbody = (f.plain ? ledeMore(f.plain, f.gl && f.gl.plain) : "") + locLine({ t: "file", path: f.path });
      h = levelHead("File", base(f.path), "file", staleTag(f), fbody);
    }
    h += bar;
    if (isCanvas()) h = h.replace(/(<div class="headbody">)/, "$1" + CV_UPHINT);
    var v = $("view");
    if (v.classList) { v.classList.add("codemode"); v.classList.remove("dmode", "cvdoc", "compact"); }
    DG = null;
    CODE = null;
    if (f.text == null) {
      v.innerHTML = h + '<p class="nolay">The text of this file was not available at build time.</p>';
      return;
    }
    if (raw) {
      var hlOn = SET.rawhl !== false;
      v.innerHTML = h.replace('<div class="codebar">', '<div class="codebar"><button type="button" class="tgl" data-rawhl="1" aria-pressed="' + hlOn + '" title="Colour the syntax of the raw file (kept in this browser)">Syntax colours: ' + (hlOn ? "on" : "off") + "</button>") +
        '<div class="codewrap"><div class="codescroll"><pre class="raw"></pre></div></div>';
      var pre = v.querySelector("pre.raw");
      if (pre && hlOn) {
        var st0 = { block: 0 }, lg = langOf(f.path);
        pre.innerHTML = lines.map(function (t) { return lineHtml(t, lg, null, st0, null); }).join("\n");
      } else if (pre) pre.textContent = f.text;
      return;
    }
    var occByLine = {};
    (f.occ || []).forEach(function (o) { (occByLine[o[0]] = occByLine[o[0]] || []).push(o); });
    var lang = langOf(f.path);
    var state = { block: 0 };
    var lo = sym ? sym.l : line, hi = sym ? sym.e : line;
    var rows = [];
    var folds = foldSpans(f, lines.length, lo), fi = 0;
    // for print: each margin note as a row after the last line it annotates, or before the first line
    // when the stretch is longer than 30 lines, so the note is not pages away from its start (hidden
    // on screen)
    var notes = codeNotes(f, lines.length), pnotes = {}, pfirst = {};
    if (SET.notes) notes.forEach(function (x) {
      if (x.b - x.a + 1 > 30) (pfirst[x.a] = pfirst[x.a] || []).push(x); else (pnotes[x.b] = pnotes[x.b] || []).push(x);
    });
    function pnoteRow(list, order) {
      var seen = {};
      return '<tr class="pnote"><td class="n"></td><td>' + list.sort(order)
        .map(function (x) { var h = noteInner(x), key = h.replace(/<[^>]*>/g, ""); if (seen[key]) return ""; seen[key] = 1; return '<div class="pn">' + h + "</div>"; }).join("") + "</td></tr>";
    }
    for (var k = 0; k < lines.length; k++) {
      var ln = k + 1;
      var cls = ln === line && !sym ? "target" : (lo && ln >= lo && ln <= hi ? "hl" : "");
      while (fi < folds.length && folds[fi].b < ln) fi++;
      var fd = folds[fi] && ln >= folds[fi].a ? folds[fi] : null;
      if (pfirst[ln]) rows.push(pnoteRow(pfirst[ln], function (x, y) { return (y.b - y.a) - (x.b - x.a); }));
      if (fd && ln === fd.a) rows.push('<tr class="foldrow" data-fold="' + fi + '"><td class="n"></td><td><button type="button" class="fold" data-fold="' + fi +
        '" aria-expanded="false" title="Show these lines">&#9656; ' + esc(plural(fd.b - fd.a + 1, "line") + ": " + fd.label) + "</button></td></tr>");
      if (fd) cls = (cls ? cls + " " : "") + "fh";
      rows.push('<tr id="L' + ln + '" data-n="' + ln + '"' + (cls ? ' class="' + cls + '"' : "") + '><td class="n"><a href="#code/' + esc(f.path) + ":" + ln +
        '" tabindex="-1">' + ln + "</a></td><td>" + lineHtml(lines[k], lang, occByLine[ln], state, f) + "</td></tr>");
      if (pnotes[ln]) rows.push(pnoteRow(pnotes[ln], function (x, y) { return (x.b - x.a) - (y.b - y.a); }));
    }
    v.innerHTML = h + (sym && hasFlowchart(f, sym) ? '<div id="flowslot"></div>' : "") + '<div class="codewrap' + (SET.notes && notes.length ? "" : " nomargin") + '"><div class="codescroll"><div class="codecol"><div class="regs" aria-hidden="true"></div><div class="rng" hidden></div><div class="lrngs" aria-hidden="true"></div>' +
      '<table class="code"><tbody>' + rows.join("") + '</tbody></table></div></div><div class="margin" aria-label="Notes on the code"><div class="mi">' +
      notes.map(function (x, i) { return noteHtml(x, i); }).join("") + "</div></div></div>";
    CODE = { f: f, notes: notes, n: lines.length, folds: folds };
    if (sym && hasFlowchart(f, sym)) mountFlowBox(f, sym, !!openFlow);
    var sc = v.querySelector(".codescroll");
    if (sc && sc.addEventListener) {
      sc.addEventListener("scroll", syncMargin);
      // scrolled into the code, the head shrinks to its title line; back at the top it opens again
      // only the reader's own scrolling counts, not the jump to a function's first line
      var mine = function () { sc._user = true; };
      sc.addEventListener("wheel", mine, { passive: true });
      sc.addEventListener("touchstart", mine, { passive: true });
      sc.addEventListener("pointerdown", mine);
      sc.addEventListener("keydown", mine);
      sc.addEventListener("scroll", function () {
        if (!sc._user) return;
        var on = v.classList.contains("compact");
        if (!on && sc.scrollTop > 48) v.classList.add("compact");
        else if (on && sc.scrollTop <= 2) v.classList.remove("compact");
      });
      var mg = v.querySelector(".margin");
      // the wheel over the notes scrolls the code
      if (mg && mg.addEventListener) mg.addEventListener("wheel", function (e) { sc.scrollTop += e.deltaY; sc.scrollLeft += e.deltaX; e.preventDefault(); }, { passive: false });
    }
    renderCodeReviewRows(f);
    placeNotes();
    var target = lo && document.getElementById("L" + lo);
    if (sc && target && target.offsetTop != null) sc.scrollTop = Math.max(0, target.offsetTop - 48);
    syncMargin();
  }
  // Focus mode (F, or the Focus button above the code): the outline and the right pane go, so only
  // the middle view (the code and its margin notes) shows; Esc or F again leaves.
  var FOCUS = false;
  function setFocus(on) {
    FOCUS = !!on;
    document.body.classList.toggle("focus", FOCUS);
    var b = $("focusout");
    if (!b && document.createElement && document.body.appendChild) {
      b = document.createElement("button");
      b.id = "focusout";
      b.type = "button";
      b.setAttribute("data-focus", "1");
      b.textContent = "Leave focus (Esc)";
      document.body.appendChild(b);
    }
    if (b) b.hidden = !FOCUS;
    logEv("toggle", "focus", { on: FOCUS });
    if (CODE) { placeNotes(); syncMargin(); }
    else if (DG) setupDiagram(DG.view);
    else if (CV) cvResize();
  }
  // Boilerplate (include lists, a header comment, runs of error checks or logging; the build's
  // boilerplate table) folds to one line, "12 lines: includes", until the reader opens it. A span
  // that holds the line the page jumps to stays open. Settings: Fold boilerplate.
  var FOLD_KIND = { include: "includes", check: "error checks", log: "logging", blank_comment: "header comment" };
  function foldSpans(f, n, keep) {
    if (vopt("fold") === "off" || !f.bp) return [];
    return f.bp.filter(function (s) {
      var a = s[0], b = Math.min(s[1], n);
      if (b - a + 1 < 3 || !FOLD_KIND[s[2]]) return false;
      if (s[2] === "blank_comment" && a > 2) return false;  // comments inside the code explain it: never folded
      return !(keep && keep >= a && keep <= b);
    }).map(function (s) { return { a: s[0], b: Math.min(s[1], n), label: FOLD_KIND[s[2]], open: false }; });
  }
  function foldOpen(i) {
    var fd = CODE && CODE.folds && CODE.folds[i];
    if (!fd) return;
    fd.open = !fd.open;
    var v = $("view");
    var fr = v.querySelector('tr.foldrow[data-fold="' + i + '"]');
    if (fr) {
      fr.classList.toggle("open", fd.open);
      var btn = fr.querySelector("button.fold");
      if (btn) {
        var spanTxt = plural(fd.b - fd.a + 1, "line") + ": " + fd.label;
        btn.textContent = fd.open ? ("\u25BE Hide " + spanTxt) : ("\u25B8 " + spanTxt);
        btn.title = fd.open ? "Hide these lines" : "Show these lines";
        btn.setAttribute("aria-expanded", fd.open ? "true" : "false");
      }
    }
    for (var n = fd.a; n <= fd.b; n++) { var r = document.getElementById("L" + n); if (r) r.classList.toggle("fh", !fd.open); }
    placeNotes();
    syncMargin();
    logEv("fold", CODE.f.path + ":" + fd.a, { open: fd.open });
  }
  // the margin follows the code's scroll; it folds away while no note is in view, so the code gets
  // the width
  function syncMargin() {
    var v = $("view"), sc = v.querySelector ? v.querySelector(".codescroll") : null, wrap = sc && sc.parentNode;
    var mi = v.querySelector ? v.querySelector(".margin .mi") : null;
    if (!sc || !mi || !CODE) return;
    mi.style.transform = "translateY(" + (-sc.scrollTop) + "px)";
    var top = sc.scrollTop, bot = top + (sc.clientHeight || 0), any = false;
    var g = rowGeom();
    Array.prototype.forEach.call(mi.querySelectorAll(".mn"), function (el) {
      var t = el.offsetTop || 0, b = t + (el.offsetHeight || 0);
      // a note shown only on hover counts by its region
      if (el.classList.contains("float")) {
        var x = CODE.notes[+el.getAttribute("data-i")];
        if (!g || !x) return;
        t = g.y(x.a); b = g.y(x.b + 1);
      }
      if (b > top && t < bot) any = true;
    });
    if (wrap && wrap.classList) wrap.classList.toggle("nomargin", !SET.notes || !CODE.notes.length || (!any && !!sc.clientHeight));
  }
  // The notes beside the code: the explanation of each definition and the written notes on line
  // ranges, as plain text in the right margin at the height of their first line.
  function codeNotes(f, n) {
    var out = [];
    (SYMS_BY_FILE[f.i] || []).forEach(function (s) {
      if (s.p && s.l >= 1 && s.l <= n) out.push({ a: s.l, b: Math.min(Math.max(s.e, s.l), n), t: sname(s), href: "#s/" + s.id, k: "s:" + s.id, p: s.p, m: s.m, stale: s.stale, gl: s.gl && s.gl.plain });
    });
    (f.regions || []).forEach(function (g, ri) {
      if (g.k === "skip" || !(g.t || g.p) || g.a < 1 || g.b > n) return;
      out.push({ a: g.a, b: g.b, t: g.t, p: g.p, m: g.m, stale: g.stale, auto: g.k === "auto" || g.src === "auto" || !!g.auto,
        k: "r:" + f.path + "#" + ri, href: "#code/" + f.path + ":" + g.a, region: 1, gl: g.gl && g.gl.plain });
    });
    out.sort(function (x, y) { return x.a - y.a || (y.b - y.a) - (x.b - x.a); });
    return out;
  }
  // a note: its title and its first sentence; the rest shows while the note or its lines are hovered
  function noteInner(x) {
    var s = x.p ? richSplit(x.p, x.gl) : { first: "", rest: "" };
    return (x.t ? '<a class="mt" href="' + esc(x.href || "#") + '" data-lk="' + esc(x.k || "") + '">' + esc(flat(x.t)) + "</a>" : "") +
      (s.first ? " " + s.first : "") + (s.rest ? '<span class="nrest"> ' + s.rest + "</span>" : "") + staleTag(x) +
      (x.m && x.m.length ? '<span class="nim"> ' + x.m.map(function (l) { return '<a class="im" data-eq="' + esc(l) + '">' + esc(tagOf(l)) + "</a>"; }).join(" ") + "</span>" : "");
  }
  function noteHtml(x, i) {
    return '<div class="mn' + (x.auto ? " auto" : "") + '" data-i="' + i + '">' + noteInner(x) + "</div>";
  }
  // the geometry of the code rows: y(n) is the top of line n, a folded span counting as one row
  function rowGeom() {
    var v = $("view"), t = v.querySelector ? v.querySelector("table.code") : null;
    var r = t && t.querySelector("tr:not(.fh):not(.foldrow):not(.pnote)");
    if (!r || !r.offsetHeight) return null;
    var top = t.offsetTop, h = r.offsetHeight, allFolds = (CODE && CODE.folds) || [];
    return { top: top, h: h, y: function (n) {
      var k = n - 1;
      for (var i = 0; i < allFolds.length; i++) {
        var fd = allFolds[i];
        if (fd.open) {
          if (n >= fd.a) k += 1;
        } else {
          if (n > fd.b) k -= fd.b - fd.a;
          else if (n >= fd.a) k -= n - fd.a;
        }
      }
      return top + k * h;
    } };
  }
  // each note starts at the first line of its region (clamped to three lines); a note that collides
  // with the one above moves down, but only while it still sits beside its region; one that cannot
  // is shown only while its region is hovered
  // open: the index of the note shown whole (hovered); the notes after it move down only while it is
  function placeNotes(open) {
    var v = $("view"), m = v.querySelector ? v.querySelector(".margin .mi") : null, g = rowGeom();
    if (!m || !g || !CODE) return;
    var bottom = 0, end = 0, els = m.querySelectorAll(".mn");
    if (open != null && CODE.rest) {
      var after = false;
      Array.prototype.forEach.call(els, function (el) {
        var i = +el.getAttribute("data-i"), r = CODE.rest[i];
        if (i === open) { after = true; if (r >= 0) bottom = r + el.offsetHeight; return; }
        if (!after || r == null || r < 0) return;
        var top = Math.max(r, bottom + 6);
        el.style.top = top + "px";
        bottom = top + el.offsetHeight;
      });
      return;
    }
    CODE.rest = {};
    Array.prototype.forEach.call(els, function (el) {
      var i = +el.getAttribute("data-i"), x = CODE.notes[i];
      var want = g.y(x.a), limit = Math.max(g.y(x.b), want + g.h);
      var top = Math.max(want, bottom + 6);
      el.classList.remove("float");
      if (top > limit) { el.classList.add("float"); el.style.top = want + "px"; CODE.rest[i] = -1; return; }
      el.style.top = top + "px";
      CODE.rest[i] = top;
      bottom = top + el.offsetHeight;
      end = Math.max(end, bottom);
    });
    m.style.minHeight = (end + 40) + "px";
    placeRegions();
  }
  // every annotated region, visible at rest: a light tint and a thin bar in the gutter, offset by
  // nesting depth; regions written by the standard form or taken from the index ("auto") get a
  // teal bar
  function placeRegions() {
    var v = $("view"), box = v.querySelector ? v.querySelector(".regs") : null, g = rowGeom();
    if (!box || !g || !CODE) return;
    var stack = [], html = "";
    CODE.notes.forEach(function (x, i) {
      while (stack.length && stack[stack.length - 1].b < x.a) stack.pop();
      var d = Math.min(stack.length, 3);
      stack.push(x);
      html += '<div class="reg' + (x.auto ? " auto" : "") + '" data-i="' + i + '" style="top:' + g.y(x.a) + "px;height:" +
        Math.max(g.h, g.y(x.b + 1) - g.y(x.a)) + "px;--d:" + d + '"></div>';
    });
    box.innerHTML = html;
  }
  // a note and its lines light up together, from either side
  function noteHot(i) {
    var v = $("view"), rng = v.querySelector ? v.querySelector(".rng") : null, g = rowGeom();
    if (CODE && CODE.hot === i) return;
    var was = CODE ? CODE.hot : null;
    if (CODE) CODE.hot = i;
    Array.prototype.forEach.call(v.querySelectorAll(".mn.hot, .reg.hot, .mn.open"), function (el) { el.classList.remove("hot", "open"); });
    if (was != null && CODE && CODE.rest) Array.prototype.forEach.call(v.querySelectorAll(".margin .mn"), function (el) {
      var r = CODE.rest[+el.getAttribute("data-i")];
      if (r != null && r >= 0) el.style.top = r + "px";
    });
    linkedClear();
    if (!rng) return;
    if (i == null || !CODE || !CODE.notes[i] || !g || !SET.notes) { rng.hidden = true; return; }
    var x = CODE.notes[i];
    rng.hidden = false;
    rng.style.top = g.y(x.a) + "px";
    rng.style.height = Math.max(g.h, g.y(x.b + 1) - g.y(x.a)) + "px";
    var el = v.querySelector('.mn[data-i="' + i + '"]');
    if (el) { el.classList.add("hot", "open"); placeNotes(i); }
    var rg = v.querySelector('.reg[data-i="' + i + '"]');
    if (rg) rg.classList.add("hot");
    markPanel(x.href ? [x.href] : [], x.m || [], null);
  }
  function noteAtLine(n) {
    var best = null;
    (CODE ? CODE.notes : []).forEach(function (x, i) {
      if (n >= x.a && n <= x.b && (best == null || x.b - x.a <= CODE.notes[best].b - CODE.notes[best].a)) best = i;
    });
    return best;
  }
  // the code tag of each equation: on hover only, or always
  function setLabels(on) {
    SET.imlabels = on;
    savePrefs();
    if (document.body && document.body.classList) document.body.classList.toggle("imlabels", on);
    Array.prototype.forEach.call($("panel").querySelectorAll ? $("panel").querySelectorAll("a.labtog") : [], function (a) { a.textContent = on ? "hide labels" : "show labels"; });
    if (CODE) { placeNotes(); syncMargin(); }
  }
  function setNotes(on) {
    SET.notes = on;
    savePrefs();
    var cb = $("notes");
    if (cb) cb.checked = on;
    if (document.body && document.body.classList) document.body.classList.toggle("bare", !on);
    var grid = $("view").querySelector ? $("view").querySelector(".codewrap") : null;
    if (grid && CODE) { if (on) placeNotes(); syncMargin(); noteHot(null); }
    logEv("toggle", "notes", { on: on });
  }

  // ------------------------------------------------------------------ search
  var INDEX = [];
  var ALL_SYMS_INDEX = [];
  var SEARCH_REMOTE_TIMER = null;
  var SEARCH_REMOTE_SEQ = 0;
  function buildSearch() {
    INDEX = [];
    ALL_SYMS_INDEX = [];
    Object.keys(D.concepts).forEach(function (id) {
      var c = D.concepts[id];
      INDEX.push({ cat: "concept", sk: "", id: id, t: c.title, sub: conceptLevel(id).toLowerCase(), h: "#c/" + id, p: c.plain || "", w: 0 });
    });
    D.layer_order.forEach(function (id) {
      var l = D.layers[id];
      INDEX.push({ cat: "layer", sk: "", id: id, t: l.title, sub: "layer", h: "#l/" + id, p: l.plain || "", w: 0 });
    });
    D.files.forEach(function (f) {
      INDEX.push({ cat: "file", sk: "", t: f.path, sub: "file", h: "#f/" + f.path, p: f.plain || "", w: 1 });
    });
    D.docs.forEach(function (doc) {
      INDEX.push({ cat: "doc", sk: "", t: doc.title || doc.path, sub: "doc", h: "#doc/" + doc.path, p: doc.path || "", w: 1 });
    });
    (D.tours || []).forEach(function (tr) {
      INDEX.push({ cat: "tour", sk: "", t: tr.title || tr.id, sub: "tour", h: "#tour/" + encodeURIComponent(tr.id), p: tr.summary || "", w: 1 });
    });
    Object.keys(D.symbols).forEach(function (id) {
      var s = D.symbols[id];
      var doc = /^docs\//.test((D.files[s.f] || {}).path || "");
      var sk = kindName(s).toLowerCase();
      var rec = { cat: "symbol", sk: sk, t: s.q, sub: (doc ? "doc script " : "") + sk, h: "#s/" + id, p: s.p || "", w: doc ? 6 : 2 };
      rec.lt = rec.t.toLowerCase();
      rec.lp = rec.p.toLowerCase();
      ALL_SYMS_INDEX.push(rec);
      if (s.o || s.p) INDEX.push(rec);
    });
    INDEX.forEach(function (x) {
      if (x.lt == null) x.lt = String(x.t || "").toLowerCase();
      if (x.lp == null) x.lp = String(x.p || "").toLowerCase();
      if (x.lid == null && x.id != null) x.lid = String(x.id).toLowerCase();
    });
  }
  var selHit = 0;
  function cancelRemoteSearch() {
    if (SEARCH_REMOTE_TIMER) { clearTimeout(SEARCH_REMOTE_TIMER); SEARCH_REMOTE_TIMER = null; }
    SEARCH_REMOTE_SEQ++;
  }
  function parseSearchQuery(qs) {
    var raw = String(qs || "").trim();
    var filter = null, kindFilter = null, rest = raw;
    var pm = /^(f|file|s|sym|symbol|fn|func|method|type|struct|class|interface|enum|trait|c|concept|l|layer|d|doc|t|tour|r|review|diff|code):(?!:)(.*)$/i.exec(raw);
    if (pm) {
      var pfx = pm[1].toLowerCase();
      rest = pm[2].trim();
      if (pfx === "f" || pfx === "file") filter = "file";
      else if (pfx === "s" || pfx === "sym" || pfx === "symbol") filter = "symbol";
      else if (pfx === "fn" || pfx === "func" || pfx === "method") { filter = "symbol"; kindFilter = pfx === "method" ? ["method"] : ["function", "method", "constructor", "destructor", "conversion"]; }
      else if (pfx === "type") { filter = "symbol"; kindFilter = ["struct", "class", "class template", "interface", "enum", "trait", "union", "typedef", "type alias"]; }
      else if (pfx === "class") { filter = "symbol"; kindFilter = ["class", "class template"]; }
      else if (pfx === "struct" || pfx === "interface" || pfx === "enum" || pfx === "trait") { filter = "symbol"; kindFilter = [pfx]; }
      else if (pfx === "c" || pfx === "concept") filter = "concept";
      else if (pfx === "l" || pfx === "layer") filter = "layer";
      else if (pfx === "d" || pfx === "doc") filter = "doc";
      else if (pfx === "t" || pfx === "tour") filter = "tour";
      else if (pfx === "r" || pfx === "review") filter = "review";
      else if (pfx === "diff") filter = "diff";
      else if (pfx === "code") filter = "code";
    }
    return { filter: filter, kindFilter: kindFilter, rest: rest, raw: raw };
  }
  function search(qs) {
    var pq = parseSearchQuery(qs);
    var toks = pq.rest.toLowerCase().split(/\s+/).filter(Boolean);
    if (!pq.filter && !toks.length) return [];
    if (pq.filter === "review") {
      var rhits = [];
      revAll(false).forEach(function (r) {
        var stRaw = String(r.status || "");
        var hay = (String(r.target || "") + " " + revTargetShortLabel(r.target) + " " + stRaw + " " + stRaw.replace(/_/g, " ") + " " + stRaw.replace(/_/g, "-") + " " + (r.tags || []).join(" ") + " " + String(r.body || "")).toLowerCase();
        for (var i = 0; i < toks.length; i++) if (hay.indexOf(toks[i]) < 0) return;
        rhits.push({ t: r.target, sub: "review" + (stRaw ? " " + stRaw.replace(/_/g, " ") : ""), h: revTargetHref(r.target, r), p: r.body || "" });
      });
      return rhits.slice(0, 40);
    }
    if (pq.filter === "diff") {
      if (!D.diff) return [];
      var dhits = [];
      var dfF = D.diff.files || {}, dfS = D.diff.symbols || {};
      var pushDiff = function (t, sub, h, p) {
        var hay = (t + " " + sub + " " + p).toLowerCase();
        for (var i = 0; i < toks.length; i++) if (hay.indexOf(toks[i]) < 0) return;
        dhits.push({ t: t, sub: sub, h: h, p: p });
      };
      (dfF.modified || []).forEach(function (f) { pushDiff(f.path, "diff ~file", FILES[f.path] ? "#f/" + f.path : "#diff", "+" + (f.added_lines || 0) + "/-" + (f.removed_lines || 0)); });
      (dfF.added || []).forEach(function (f) { pushDiff(f.path, "diff +file", FILES[f.path] ? "#f/" + f.path : "#diff", "+" + (f.lines || 0) + " lines"); });
      (dfF.renamed || []).forEach(function (f) { pushDiff(f.path, "diff Rfile", FILES[f.path] ? "#f/" + f.path : "#diff", "from " + f.old_path); });
      (dfF.removed || []).forEach(function (f) { pushDiff(f.path, "diff -file", "#diff", "-" + (f.lines || 0) + " lines"); });
      (dfS.modified || []).forEach(function (x) { pushDiff(x.qualified_name || x.name, "diff ~" + (x.kind || "sym"), diffSymHref(x) || "#diff", x.path || ""); });
      (dfS.added || []).forEach(function (x) { pushDiff(x.qualified_name || x.name, "diff +" + (x.kind || "sym"), diffSymHref(x) || "#diff", x.path || ""); });
      (dfS.moved || []).forEach(function (x) { pushDiff(x.qualified_name || x.name, "diff >" + (x.kind || "sym"), diffSymHref(x) || "#diff", (x.old_path || "") + " -> " + (x.path || "")); });
      (dfS.removed || []).forEach(function (x) { pushDiff(x.qualified_name || x.name, "diff -" + (x.kind || "sym"), "#diff", x.path || ""); });
      return dhits.slice(0, 40);
    }
    if (pq.filter === "code") {
      var needle = pq.rest.toLowerCase();
      if (!needle) return [];
      var chits = [];
      for (var fi = 0; fi < D.files.length && chits.length < 40; fi++) {
        var ff = D.files[fi];
        if (!ff || typeof ff.text !== "string") continue;
        var flines = ff.text.split("\n");
        for (var li = 0; li < flines.length && chits.length < 40; li++) {
          if (flines[li].toLowerCase().indexOf(needle) >= 0) {
            chits.push({ t: ff.path + ":" + (li + 1), sub: "code", h: "#code/" + ff.path + ":" + (li + 1), p: flines[li].trim().slice(0, 140) });
          }
        }
      }
      return chits;
    }
    var pool = pq.filter === "symbol" ? ALL_SYMS_INDEX : INDEX;
    var res = [];
    pool.forEach(function (x) {
      if (pq.filter && x.cat !== pq.filter) return;
      if (pq.kindFilter && pq.kindFilter.indexOf(x.sk) < 0) return;
      var score = 0;
      for (var i = 0; i < toks.length; i++) {
        var t = toks[i];
        var inT = x.lt.indexOf(t), inId = x.lid ? x.lid.indexOf(t) : -1, inP = x.lp.indexOf(t);
        if (inT < 0 && inId < 0 && inP < 0) return;
        score += (inT === 0 || inId === 0) ? 0 : (inT > 0 || inId > 0) ? (x.lt.indexOf("::" + t) >= 0 || x.lt.indexOf("/" + t) >= 0 || x.lt.indexOf("." + t) >= 0 ? 1 : 2) : 5;
      }
      res.push([score * 3 + x.w, x.t.length, x]);
    });
    res.sort(function (a, b) { return a[0] - b[0] || a[1] - b[1]; });
    return res.slice(0, 40).map(function (r) { return r[2]; });
  }
  function renderHitsBox(hits, pq, extraNote, extraBtnHtml) {
    var box = $("hits");
    selHit = 0;
    var hint = '<div class="hit-hint">Filters: <code>f:</code> file &middot; <code>s:</code>/<code>fn:</code>/<code>type:</code> symbol &middot; <code>c:</code> concept &middot; <code>l:</code> layer &middot; <code>r:</code> review &middot; <code>diff:</code> &middot; <code>code:</code>' +
      (extraNote ? " &middot; " + esc(extraNote) : "") + (extraBtnHtml || "") + "</div>";
    box.innerHTML = hint + (hits.length ? hits.map(function (x, i) {
      var prevTxt = x.p ? (x.sub === "code" ? esc(String(x.p).slice(0, 140)) : esc(firstLine(x.p, 140))) : "";
      return '<a href="' + esc(x.h) + '"' + (i === 0 ? ' class="sel"' : "") + '><span class="tag">' + esc(x.sub) + "</span>" + esc(x.t) +
        (prevTxt ? '<span class="hp">' + prevTxt + "</span>" : "") + "</a>";
    }).join("") : '<div style="padding:8px" class="muted">Nothing found.</div>');
    box.hidden = false;
  }
  function showHits() {
    var qv = $("q").value.trim();
    var box = $("hits");
    cancelRemoteSearch();
    if (!qv) { box.hidden = true; return; }
    var pq = parseSearchQuery(qv);
    var hits = search(qv);
    var note = "", extraBtn = "";
    if (pq.filter === "code" && D._chunked) {
      var loadedN = D.files.filter(function (f) { return typeof f.text === "string"; }).length;
      var loadableN = D.files.filter(function (f) { return f && f._c && !CHUNK_DONE[f._c] && !CHUNK_ERR[f._c]; }).length;
      var failedN = D.files.filter(function (f) { return f && f._c && CHUNK_ERR[f._c]; }).length;
      if (loadedN < D.files.length) {
        note = "searched " + loadedN + "/" + D.files.length + " loaded files" + (failedN ? " (" + failedN + " unavailable)" : "");
        if (loadableN > 0) {
          extraBtn = ' <button type="button" class="rv-btn" style="margin-left:6px" data-codeall="1">Load &amp; search all ' + plural(D.files.length, "file") + "</button>";
        }
      }
    }
    renderHitsBox(hits, pq, note, extraBtn);
    // When connected to `lantern assist`, augment `code:` search across the full SQLite index
    var bridge = typeof window !== "undefined" ? window.__LANTERN_ASSIST_SEARCH__ : null;
    if (pq.filter === "code" && pq.rest.length >= 2 && typeof bridge === "function") {
      var seq = ++SEARCH_REMOTE_SEQ;
      SEARCH_REMOTE_TIMER = setTimeout(function () {
        Promise.resolve(bridge(pq.rest, { mode: "code", limit: 40 })).then(function (data) {
          if (seq !== SEARCH_REMOTE_SEQ || !data || !Array.isArray(data.hits)) return;
          if ($("hits").hidden || document.activeElement !== $("q") || $("q").value.trim() !== qv) return;
          var remoteHits = data.hits.map(function (x) {
            return { t: x.path + ":" + x.line, sub: "code", h: "#code/" + x.path + ":" + x.line, p: x.text || "" };
          });
          renderHitsBox(remoteHits, pq, "full-repo index search");
        }).catch(function () { /* ignore offline/unavailable */ });
      }, 180);
    }
  }


  // ------------------------------------------------------------------ help
  function helpPanel() {
    var w = D.warnings || [];
    return '<h2>How to read this page</h2>' +
      "<p>The page explains the code in levels, from the overall design down to single lines. Each level is one view; opening a box replaces the view with the next level.</p>" +
      '<ul class="plain"><li><b>Overview</b>: the inputs, the main stages and the results.</li>' +
      (HAS_PROGRAM ? "<li><b>Program</b>: the program as a whole, split into its stages.</li>" : "") +
      "<li><b>Stage</b>: a step of the computation; it splits into smaller stages or groups, as many levels as the project needs.</li>" +
      "<li><b>Group</b>: the files that implement one part, grouped by folder. Hovering a file marks the files it uses and the files that use it.</li>" +
      "<li><b>File</b>: the source as indexed, line by line, with notes in the margin.</li>" +
      "<li><b>Function</b>: one definition in a file, with its signature, its callers and what it calls.</li></ul>" +
      (HAS_LAYERS ? "<h3>Two views</h3><p><b>Concepts</b> follows the computation from the inputs to the results: stages, then groups of files. " +
        "<b>Architecture</b> shows the same files as layers, from the executables at the top to the external libraries at the bottom; a layer may use the layers below it. " +
        'Red arrows go upward (a lower layer using a higher one): these are <span class="brk">layer breaks</span>, listed in the right pane. ' +
        "Both views lead to the same files, and a file's explanation names its stage and its layer. On a file, the view buttons keep the file.</p>" : "") +
      "<h3>Diagrams</h3><p>Scroll, pinch or press <kbd>+</kbd> and <kbd>-</kbd> to zoom, and drag to pan. Zoom into a box until it fills about half the pane to open it; zoom far out to go up a level, where the box you came from is highlighted. " +
      "<kbd>0</kbd> resets the zoom. Hover an arrow for what it carries: the described flow, the number of calls and references, and the main calls.</p>" +
      "<p>Solid blue arrows are described flows of data from one part to the next. Dashed grey arrows are code links found by the indexer; their width grows with the number of calls and references. " +
      "The links that leave a level are listed under its diagram (Used by, Uses).</p>" +
      "<h3>Code</h3><p>The margin holds the explanation of each definition and the written notes on line ranges, each at the height of its first line. Hover a note or a line to mark the lines it covers. " +
      "Long notes show three lines; hover one to read it all. A note with no room beside its lines appears when you hover those lines. " +
      "<kbd>A</kbd> or the Annotations switch shows or hides all notes. A comment like " + esc(tagOf("label")) + " links to the equation it implements.</p>" +
      "<h3>Layouts</h3><p><b>Panes</b> shows the outline, the view and this explanation side by side. <b>Canvas</b> gives the diagram the whole window; <b>Details</b> or <kbd>i</kbd> slides this explanation in from the right. <kbd>V</kbd> switches between them.</p>" +
      "<h3>Keys</h3><p><kbd>Esc</kbd> goes up one level, <kbd>/</kbd> jumps to search, <kbd>O</kbd> shows or hides the outline, <kbd>]</kbd> shows or hides this pane, <kbd>A</kbd> shows or hides the notes. The browser's Back and Forward work.</p>" +
      "<h3>Math</h3><p>Equations come from the notes that state the math the code implements; <i>open in the PDF</i> jumps to an equation in the notes.</p>" +
      '<p>Explanations marked <span class="stale">may be out of date</span> were written for an older version of the code.</p>' +
      "<h3>Settings</h3><p>The gear button holds the settings: how names and colours look, what the diagrams and the code show, and the layout. Each is remembered in this browser.</p>" +
      "<h3>Interaction log</h3><p class=\"small\">" + (SET.log ? "On" : "Off") + ": page events (views, searches, zooms) are kept in this browser only, for later analysis. " +
      '<a href="#" data-log="export">Export it</a> &middot; <a href="#" data-log="toggle">' + (SET.log ? "Switch it off" : "Switch it on") + "</a></p>" +
      commitInfo() + (w.length ? "<h3>Build notes (" + w.length + ')</h3><ul class="plain warns">' + w.map(function (x) { return "<li>" + esc(x) + "</li>"; }).join("") + "</ul>" : "");
  }

  // ------------------------------------------------------------------ interaction log
  // Semantic events kept in IndexedDB in this browser, at most LOG_CAP, oldest dropped. Sent nowhere
  // unless window.LANTERN_LOG_ENDPOINT names a local helper. Format: README. Each project and commit
  // has its own database, every event names both, and an export holds only this page's events, so
  // pages opened in the same browser never mix their logs.
  var LOG_CAP = 50000;
  var LOG_PROJECT = String(D.project.title || ""), LOG_COMMIT = String(D.project.commit || "").slice(0, 12);
  var LOG_NAME = "lantern-log:" + LOG_PROJECT + ":" + (LOG_COMMIT || "none");
  var LOG = { db: null, q: [], recent: [], t: null, sid: (Date.now().toString(36) + Math.random().toString(36).slice(2, 8)), opening: false };
  function logOpen(cb) {
    if (LOG.db) return cb(LOG.db);
    var idb = null;
    try { idb = window.indexedDB || null; } catch (e) { idb = null; }
    if (!idb || LOG.opening) return cb(null);
    LOG.opening = true;
    try {
      var rq = idb.open(LOG_NAME, 1);
      rq.onupgradeneeded = function () { rq.result.createObjectStore("events", { autoIncrement: true }); };
      rq.onsuccess = function () { LOG.db = rq.result; LOG.opening = false; cb(LOG.db); };
      rq.onerror = function () { LOG.opening = false; cb(null); };
    } catch (e) { LOG.opening = false; cb(null); }
  }
  function logEv(type, target, extra) {
    if (!SET.log) return;
    var ev = { time: new Date().toISOString(), session: LOG.sid, project: LOG_PROJECT, commit: LOG_COMMIT, type: type, target: tid(target == null ? "" : String(target)), view: MODE, route: tid(location.hash || "#") };
    if (extra) Object.keys(extra).forEach(function (k) { ev[k] = extra[k]; });
    LOG.recent.push(ev);
    if (LOG.recent.length > 200) LOG.recent.shift();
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
        var mine = rq.result.filter(function (x) { return x && x.project === LOG_PROJECT && x.commit === LOG_COMMIT; });
        var blob = new Blob([mine.map(function (x) { return JSON.stringify(x); }).join("\n") + "\n"], { type: "application/x-ndjson" });
        var a = document.createElement("a");
        a.href = URL.createObjectURL(blob);
        a.download = "lantern-log-" + (LOG_PROJECT || "page") + (LOG_COMMIT ? "-" + LOG_COMMIT : "") + ".jsonl";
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
    if (r.t === "folder") return "folder:" + r.path;
    if (r.t === "file") return "file:" + r.path;
    if (r.t === "code") return "file:" + r.path + (r.line ? ":" + r.line : "");
    if (r.t === "symbol") { var s = D.symbols[r.id]; return "symbol:" + s.q + "@" + D.files[s.f].path; }
    if (r.t === "doc") return "doc:" + r.path;
    if (r.t === "docs") return "docs";
    if (r.t === "stats") return "stats";
    if (r.t === "reviews") return "reviews";
    if (r.t === "diff") return "diff";
    if (r.t === "trace") return "trace";
    if (r.t === "tours") return "tours";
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
  function setPanel(href, html) {
    var id = tid(href);
    revRenderSideChip(id);
    $("panel").innerHTML = extTop(href) + revNoteCardHtml(id) + html + extBottom(href);
    eqFit($("panel"));
    paint($("panel"));
  }


  // ------------------------------------------------------------------ text in the diagram boxes
  // The SVG is never scaled as a bitmap: zooming sets its size (its viewBox stays), so the browser
  // draws it sharp at every size. The names in the boxes are HTML at a fixed type size laid over the
  // boxes; a box shows its name (and its second line) only when the text fits inside it with room
  // to spare, measured, not guessed. A box too small for its name shows it on hover.
  var DG = null;
  // from the largest type to the smallest, the last with less room around the name for small boxes
  var FITS = [["t15", true], ["t15", false], ["t13", true], ["t13", false], ["t12", false], ["t12 tight", false]];
  function setupDiagram(view) {
    DG = null;
    Z.s = 1; Z.x = 0; Z.y = 0; Z.busy = false;
    var d = zoomBox();
    if (!view || !d || !d.getBoundingClientRect) return;
    var z = d.querySelector(".zoomer"), svg = z.querySelector("svg"), lab = z.querySelector(".labels");
    if (!svg || !lab || !svg.getAttribute) return;
    var fm = fitMargins(d.clientWidth || 0, d.clientHeight || 0);
    var aw = Math.max((d.clientWidth || 0) - 2 * fm.x, 200), ah = Math.max((d.clientHeight || 0) - 2 * fm.y, 160);
    allStraight(svg, view);
    escAugment(svg, view, function (w, h) { return Math.max(0.3, Math.min(1.15, aw / (w * 4 / 3), ah / (h * 4 / 3))) * 4 / 3; }, aw, ah);
    var vb = String(svg.getAttribute("viewBox") || "").split(/[\s,]+/).map(Number);
    var W = vb[2] * 4 / 3, H = vb[3] * 4 / 3; // Graphviz points to CSS pixels
    if (!(W > 0 && H > 0)) return;
    // fit the pane, width and height; scroll only after the reader zooms in
    var b = Math.max(view.all ? 0.05 : 0.3, Math.min(1.15, aw / W, ah / H));
    DG = { d: d, z: z, svg: svg, lab: lab, W: W, H: H, base: b, nodes: [], view: view, fitS: 1, tight: false };
    svg.removeAttribute("width");
    svg.removeAttribute("height");
    z.style.width = Math.ceil(W * b) + "px";
    z.style.height = Math.ceil(H * b) + "px";
    d.style.paddingTop = d.style.paddingBottom = Math.round(fm.y) + "px";
    sizeSvg();
    if (view.all) { d.classList.remove("htmltext"); lab.innerHTML = ""; return; } // nested clusters keep the drawing's own text
    d.classList.add("htmltext");
    // the labels are laid out again from scratch on every call (a resize, a pane toggle): the old
    // ones go first, so a box never carries two
    lab.innerHTML = "";
    var byId = {};
    (view.nodes || []).concat(escOn(view) ? view.xnodes : []).forEach(function (n) { byId[n.id] = n; });
    // box positions in CSS pixels at scale 1, from the SVG geometry itself (not from the screen, which
    // may not have settled yet): viewBox points to pixels, plus the graph's own translation
    var g0 = svg.querySelector("g.graph");
    var tr = /translate\(\s*([-\d.]+)[\s,]+([-\d.]+)\s*\)/.exec(g0 ? g0.getAttribute("transform") || "" : "");
    var ox = tr ? +tr[1] : 0, oy = tr ? +tr[2] : 0, pt = 4 / 3;
    Array.prototype.forEach.call(svg.querySelectorAll("g.node"), function (g) {
      var shape = g.querySelector("polygon, path, ellipse");
      var data = byId[g.getAttribute("id")];
      if (!shape || !data || data.nolabel || !shape.getBBox) return;
      var r = shape.getBBox();
      var el = document.createElement("div");
      el.className = "nl" + (data.style === "stub" ? " stub" : "") + (data.esc ? " esc" : "");
      lab.appendChild(el);
      DG.nodes.push({ g: g, data: data, el: el, u: { x: (r.x + ox - vb[0]) * pt, y: (r.y + oy - vb[1]) * pt, w: r.width * pt, h: r.height * pt } });
    });
    // a wide invisible stroke under every arrow, so it is easy to point at (added once)
    Array.prototype.forEach.call(svg.querySelectorAll("g.edge"), function (g) {
      var p = g.querySelector("path:not(.ehit)");
      if (!p || !p.cloneNode || g.querySelector("path.ehit")) return;
      var hit = p.cloneNode(false);
      hit.setAttribute("class", "ehit");
      hit.removeAttribute("stroke-dasharray");
      g.insertBefore(hit, g.firstChild);
    });
    layoutLabels();
    fitLabels();
    // a name is never dropped: when a box cannot hold its name even at the smallest size, the diagram
    // grows while it still fits the pane; then such a box gets less room around its name; only then
    // does the diagram grow past the pane (which scrolls) until every box can
    function unfit() { return DG.nodes.some(function (n) { return !n.data.esc && !n.fit; }); }
    function grow(cap) {
      DG.base = Math.min(DG.base * 1.1, cap || Infinity);
      z.style.width = Math.ceil(W * DG.base) + "px";
      z.style.height = Math.ceil(H * DG.base) + "px";
      sizeSvg();
      layoutLabels();
      fitLabels();
    }
    var paneS = Math.min(aw / W, ah / H);
    for (var g1 = 0; g1 < 12 && unfit() && DG.base < paneS - 1e-6; g1++) grow(paneS);
    if (unfit()) { DG.tight = true; fitLabels(); }
    for (var g2 = 0; g2 < 12 && unfit() && DG.base < 2.2; g2++) grow();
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
    // a path or a qualified name may break after a separator, as a title breaks at its spaces
    return '<span class="nt">' + esc(d.label).replace(/(\/|::)(?=.)/g, "$1<wbr>") + "</span>" + (sub && d.sub ? '<span class="ns">' + esc(d.sub) + "</span>" : "");
  }
  function fitLabels() {
    if (!DG || DG.cv) return;
    DG.fitS = Z.s;
    DG.lab.style.visibility = "";
    function tryFit(n, i) {
      var el = n.el;
      el.style.fontSize = "";
      el.className = "nl " + FITS[i][0] + (n.data.style === "stub" ? " stub" : "") + (n.data.esc ? " esc" : "");
      el.innerHTML = labelHtml(n, FITS[i][1]);
      return el.scrollHeight <= el.clientHeight + 0.5 && el.scrollWidth <= el.clientWidth + 0.5;
    }
    // one type size for the whole diagram: the largest at which every box holds its name
    var best = DG.nodes.filter(function (n) { return !n.data.esc; }).map(function (n) {
      for (var i = 0; i < FITS.length; i++) { if (FITS[i][1] && !n.data.sub) continue; if (tryFit(n, i)) return i; }
      return FITS.length;
    });
    // the tight form is never the diagram's size, only a last resort for one box (DG.tight)
    var ok = best.filter(function (i) { return i < FITS.length && !/tight/.test(FITS[i][0]); });
    var size = ok.length ? FITS[Math.max.apply(null, ok)][0] : "t12";
    DG.nodes.forEach(function (n) {
      n.fit = false;
      var first = -1;
      for (var i = 0; i < FITS.length; i++) {
        if (FITS[i][0] !== size || (FITS[i][1] && !n.data.sub)) continue;
        if (first < 0) first = i;
        if (tryFit(n, i)) { n.fit = true; break; }
      }
      // a box that cannot hold its name at that size tries the smaller ones
      if (!n.fit) for (var j = Math.max(first, 0) + 1; j < FITS.length && !n.fit; j++) { if (FITS[j][0] !== size && !(FITS[j][1] && !n.data.sub) && (DG.tight || !/tight/.test(FITS[j][0]))) n.fit = tryFit(n, j); }
      if (!n.fit) {
        if (n.el.clientWidth >= 30 && n.el.clientHeight >= 14) {
          n.el.className = "nl t12 tight" + (n.data.style === "stub" ? " stub" : "") + (n.data.esc ? " esc" : "");
          n.el.innerHTML = labelHtml(n, false);
          for (var fs = Math.min(11, Math.max(8, Math.round(11 * Math.min(1, Z.s)))); fs >= 8; fs--) {
            n.el.style.fontSize = fs + "px";
            if (n.el.scrollHeight <= n.el.clientHeight + 0.5 && n.el.scrollWidth <= n.el.clientWidth + 0.5) break;
          }
        } else {
          n.el.style.fontSize = "";
          n.el.innerHTML = "";
        }
      } else {
        n.el.style.fontSize = "";
      }
    });
    syncDiagramPins();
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
    if (!DG || DG.cv) return;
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

  // ------------------------------------------------------------------ linked highlighting
  // Hovering an item in the right pane lights the box, arrow, file tile or code region it names;
  // hovering one of those lights the items of the right pane that name it.
  var LINKED = [];
  function linkedClear() {
    LINKED.forEach(function (f) { f(); });
    LINKED = [];
  }
  function lit(el, cls) {
    if (!el || !el.classList) return;
    el.classList.add(cls);
    LINKED.push(function () { el.classList.remove(cls); });
  }
  // the equation labels a place carries: its own and those of its files' definitions
  function eqsOfHref(h) {
    var out = [];
    if (!h) return out;
    if (h.indexOf("#c/") === 0 && D.concepts[h.slice(3)]) out = (D.concepts[h.slice(3)].math || []).slice();
    else if (h.indexOf("#f/") === 0 && FILES[h.slice(3)]) {
      var f = FILES[h.slice(3)];
      out = (f.math || []).slice();
      (SYMS_BY_FILE[f.i] || []).forEach(function (s) { (s.m || []).forEach(function (l) { out.push(l); }); });
    } else if (h.indexOf("#s/") === 0) {
      var sid = h.slice(3).replace(/(?:\?flow=1|\/flow)$/, "");
      if (D.symbols[sid]) out = (D.symbols[sid].m || []).slice();
    }
    return out;
  }
  function nodeHref2(view, id) {
    var n = (view.nodes || []).filter(function (x) { return x.id === id; })[0];
    return n ? n.href : null;
  }
  // from the right pane to the middle
  function showLinked(item) {
    linkedClear();
    var href = item.getAttribute("href"), eq = item.getAttribute("data-eq");
    var ef = item.getAttribute("data-ef"), et = item.getAttribute("data-et");
    if (href === "#") href = null;
    var v = $("view");
    if (DG && DG.svg) {
      DG.nodes.forEach(function (n) {
        var h = hrefOf(n.g);
        if ((href && h === href) || (eq && eqsOfHref(h).indexOf(eq) >= 0)) lit(n.g, "linked");
      });
      if (ef && et) Array.prototype.forEach.call(DG.svg.querySelectorAll("g.edge"), function (eg) {
        var e = edgeById(DG.view, eg.getAttribute("id"));
        if (e && nodeHref2(DG.view, e.from) === ef && nodeHref2(DG.view, e.to) === et) lit(eg, "linked");
      });
    }
    if (href && v.querySelectorAll) Array.prototype.forEach.call(v.querySelectorAll(".tile"), function (t) {
      if (t.getAttribute("href") === href) lit(t, "linked");
    });
    if (eq && v.querySelectorAll) Array.prototype.forEach.call(v.querySelectorAll(".tile"), function (t) {
      if (eqsOfHref(t.getAttribute("href")).indexOf(eq) >= 0) lit(t, "linked");
    });
    if (CODE) {
      var ranges = [];
      CODE.notes.forEach(function (x, i) {
        if ((href && x.href === href) || (eq && x.m && x.m.indexOf(eq) >= 0)) {
          ranges.push(x);
          lit(v.querySelector('.mn[data-i="' + i + '"]'), "hot");
          lit(v.querySelector('.reg[data-i="' + i + '"]'), "hot");
        }
      });
      var s = href && href.indexOf("#s/") === 0 ? D.symbols[href.slice(3).replace(/(?:\?flow=1|\/flow)$/, "")] : null;
      if (!ranges.length && s && D.files[s.f] === CODE.f) ranges.push({ a: s.l, b: Math.max(s.l, s.e) });
      var m = href ? /^#code\/(.+):(\d+)$/.exec(href) : null;
      if (m && FILES[m[1]] === CODE.f) ranges.push({ a: +m[2], b: +m[2] });
      showRanges(ranges);
      // a region out of view comes into view if the pointer rests on the item
      if (ranges.length) {
        var first = ranges[0], tm = setTimeout(function () {
          var sc = v.querySelector(".codescroll"), g = rowGeom();
          if (!sc || !g) return;
          var top = g.y(first.a), bot = g.y(first.b + 1);
          if (top < sc.scrollTop || top > sc.scrollTop + sc.clientHeight - 2 * g.h) {
            if (sc.scrollTo) sc.scrollTo({ top: Math.max(0, top - 3 * g.h), behavior: reducedMotion() ? "auto" : "smooth" });
            else sc.scrollTop = Math.max(0, top - 3 * g.h);
          }
        }, 350);
        LINKED.push(function () { clearTimeout(tm); });
      }
    }
  }
  function showRanges(ranges) {
    var v = $("view"), box = v.querySelector ? v.querySelector(".lrngs") : null, g = rowGeom();
    if (!box || !g) return;
    box.innerHTML = ranges.map(function (x) {
      return '<div class="lrng" style="top:' + g.y(x.a) + "px;height:" + Math.max(g.h, g.y(x.b + 1) - g.y(x.a)) + 'px"></div>';
    }).join("");
    LINKED.push(function () { box.innerHTML = ""; });
  }
  // from the middle to the right pane
  function markPanel(hrefs, eqs, edge) {
    var p = $("panel");
    if (!p || !p.querySelectorAll) return;
    if (hrefs.length) Array.prototype.forEach.call(p.querySelectorAll("a[href]"), function (a) {
      if (hrefs.indexOf(a.getAttribute("href")) < 0) return;
      var li = a.closest ? a.closest("li") : null;
      lit(li && !li.hasAttribute("data-ef") ? li : a, "linked");
    });
    if (eqs.length) Array.prototype.forEach.call(p.querySelectorAll(".eq[data-eq]"), function (el) {
      if (eqs.indexOf(el.getAttribute("data-eq")) >= 0) lit(el, "linked");
    });
    if (edge) Array.prototype.forEach.call(p.querySelectorAll("li[data-ef]"), function (li) {
      if (li.getAttribute("data-ef") === edge.f && li.getAttribute("data-et") === edge.t) lit(li, "linked");
    });
  }

  // ------------------------------------------------------------------ hover details
  // Arrows, file tiles and boxes too small for their name explain themselves in a small tooltip
  // next to the pointer; nothing is added to the diagram itself.
  // the tooltip sits below (or above) the thing it explains, never under the pointer, and stays
  // inside the middle pane so it never covers the right pane
  function tipShow(html, rect) {
    var t = $("tip");
    if (!t) return;
    t.className = "";
    t.innerHTML = html;
    t.hidden = false;
    var W = window.innerWidth || 1200, H = window.innerHeight || 800, w = t.offsetWidth || 300, h = t.offsetHeight || 80;
    var pane = $("view").getBoundingClientRect ? $("view").getBoundingClientRect() : { left: 0, right: W };
    var lo = Math.max(8, pane.left + 8), hi = Math.min(W, pane.right || W) - 8;
    if (isCanvas() && SHEET && $("side").getBoundingClientRect) hi = Math.min(hi, $("side").getBoundingClientRect().left - 8);
    var left = Math.max(lo, Math.min(rect.left, hi - w));
    var top = rect.bottom + 10;
    if (top + h > H - 8) top = rect.top - h - 10;
    if (top < 8) { top = Math.max(8, Math.min(H - h - 8, rect.top)); left = rect.right + 12 + w <= hi ? rect.right + 12 : Math.max(lo, rect.left - w - 12); }
    t.style.left = Math.round(left) + "px";
    t.style.top = Math.round(top) + "px";
  }
  function pointRect(x, y) { return { left: x - 8, right: x + 8, top: y - 14, bottom: y + 14 }; }
  function tipHide() { var t = $("tip"); if (t) t.hidden = true; }
  function nodeName(id) {
    var n = DG && DG.view ? DG.view.nodes.concat(DG.view.xnodes || []).filter(function (x) { return x.id === id; })[0] : null;
    return n ? n.label : id;
  }
  function symName(id) { var s = D.symbols[id]; return s ? sname(s) : "?"; }
  function times(n) { return n === 1 ? "once" : n + " times"; }
  // the relationship an arrow stands for, as one sentence: "A calls B 28 times, mainly eps and pep"
  function relation(e) {
    var a = nodeName(e.from), b = nodeName(e.to), parts = [];
    if (e.libs) return a + " includes " + e.libs.join(", ") + (e.files ? " in " + plural(e.files, "file") : "") + ".";
    if (e.calls) parts.push("calls " + b + " " + times(e.calls));
    if (e.includes) parts.push((parts.length ? "includes " : "includes ") + plural(e.includes, "header") + (parts.length ? "" : " of " + b));
    if (e.other) parts.push(parts.length ? "refers to it " + e.other + " more time" + (e.other === 1 ? "" : "s") : "refers to " + b + " " + times(e.other));
    if (!parts.length) return "";
    var seen = [], main = [];
    (e.top || []).forEach(function (x) {
      var n = symName(x[1]);
      if (n !== "?" && seen.indexOf(n) < 0 && main.length < 3) { seen.push(n); main.push(n); }
    });
    var s = a + " " + (parts.length > 1 ? parts.slice(0, -1).join(", ") + " and " + parts[parts.length - 1] : parts[0]);
    return s + (main.length ? ", mainly " + (main.length > 1 ? main.slice(0, -1).join(", ") + " and " + main[main.length - 1] : main[0]) : "") + ".";
  }
  function edgeTip(e) {
    var h = '<div class="tt">' + esc(nodeName(e.from)) + " &rarr; " + esc(nodeName(e.to)) + "</div>";
    if (e.flow) h += '<div class="flowlab">Data: ' + esc(flat(String(e.label || "").split("\n")[0])) + "</div>";
    var rel = relation(e);
    if (rel) h += "<div>" + esc(rel) + "</div>";
    else if (e.flow) h += '<div class="muted">' + esc(nodeName(e.from)) + " hands this to " + esc(nodeName(e.to)) + "; the indexer found no calls between them.</div>";
    else if (e.tip) h += "<div>" + esc(flat(e.tip)) + "</div>";
    if (e.fp && e.fp.length) {
      h += '<div class="tl">' + e.fp.slice(0, 5).map(function (x) {
        return "<div>" + esc(base(x[0])) + " &rarr; " + esc(base(x[1])) + ' <span class="muted">' + plural(x[2], "use") + "</span></div>";
      }).join("") + "</div>";
    }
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
  // a hovered box lights up with its arrows and the boxes at their other ends
  function nodeHot(g, on) {
    if (!DG || !g) return;
    g.classList.toggle("hot", on);
    var id = g.getAttribute("id");
    DG.d.classList.toggle("tracing", on);
    DG.nodes.forEach(function (n) {
      if (n.data.id === id && n.el && n.el.classList) n.el.classList.toggle("hot", on);
    });
    Array.prototype.forEach.call(DG.svg.querySelectorAll("g.edge"), function (eg) {
      var e = edgeById(DG.view, eg.getAttribute("id"));
      // arrows hidden behind "Show more links" stay out of it
      if (on && eg.classList.contains("codelink") && DG.d.classList.contains("hidecode")) return;
      if (e && (e.from === id || e.to === id)) edgeHot(eg, on);
    });
  }
  function edgeHot(g, on) {
    if (!DG || !g) return;
    g.classList.toggle("hot", on);
    var e = edgeById(DG.view, g.getAttribute("id"));
    if (!e) return;
    DG.nodes.forEach(function (n) {
      if (n.data.id === e.from || n.data.id === e.to) {
        n.g.classList.toggle("ends", on);
        if (n.el && n.el.classList) n.el.classList.toggle("ends", on);
      }
    });
  }
  // "Show everything": the pointer on a cluster shows its arrows to the clusters beside it
  var CLHOT = null;
  function clusterHot(g, on) {
    if (!DG || !DG.svg) return;
    if (CLHOT && (!on || CLHOT !== g)) {
      CLHOT.classList.remove("hot");
      Array.prototype.forEach.call(DG.svg.querySelectorAll("g.edge.show, g.edge.hot"), function (eg) { eg.classList.remove("show", "hot"); });
      DG.d.classList.remove("tracing");
      CLHOT = null;
    }
    if (!on || !g || CLHOT === g) return;
    CLHOT = g;
    g.classList.add("hot");
    var id = g.getAttribute("id"), any = false;
    Array.prototype.forEach.call(DG.svg.querySelectorAll("g.edge"), function (eg) {
      var e = edgeById(DG.view, eg.getAttribute("id"));
      if (e && (e.ka === id || e.kb === id)) { eg.classList.add("show", "hot"); any = true; }
    });
    DG.d.classList.toggle("tracing", any);
  }
  // the files a tile uses and the files that use it, within this level
  function tileDeps(id) {
    var r = parse(location.hash), v = r.t === "layer" ? D.views["l/" + r.id] : r.t === "concept" ? D.views["c/" + r.id] : null;
    var uses = [], usedBy = [], uSeen = {}, bSeen = {};
    function addU(x) { if (x && x !== id && !uSeen[x]) { uSeen[x] = 1; uses.push(x); } }
    function addB(x) { if (x && x !== id && !bSeen[x]) { bSeen[x] = 1; usedBy.push(x); } }
    if (v) {
      // Prefer directed v.links (preserves both directions even when v.edges merged mutual pairs)
      var byHref = {};
      (v.nodes || []).forEach(function (n) { if (n.href) byHref[n.href] = n.id; });
      var usedLinks = false;
      (v.links || []).forEach(function (l) {
        if (l.stub) return;
        var a = byHref[nodeHref(l.from)], b = byHref[nodeHref(l.to)];
        if (a && b) {
          usedLinks = true;
          if (a === id) addU(b);
          if (b === id) addB(a);
        }
      });
      if (!usedLinks) {
        (v.edges || []).forEach(function (e) {
          if (e.from === id) { addU(e.to); if (e.both) addB(e.to); }
          if (e.to === id) { addB(e.from); if (e.both) addU(e.from); }
        });
      }
    }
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
    var tdEl = tile.querySelector(".td");
    var desc = tdEl && (grid.classList.contains("fg-compact") || grid.classList.contains("fg-list")) ? tdEl.textContent : "";
    return '<div class="tt">' + esc(tile.querySelector(".tn") ? tile.querySelector(".tn").textContent : "") + "</div>" +
      (desc ? '<div class="tdtip">' + esc(desc) + "</div>" : "") +
      "<div><span class=\"key uses\"></span>Uses here: " + (u.length ? esc(u.join(", ")) : "none") + "</div>" +
      "<div><span class=\"key usedby\"></span>Used here by: " + (b.length ? esc(b.join(", ")) : "none") + "</div>";
  }


  // ------------------------------------------------------------------ canvas layout
  // A second layout over the same data and the same routes. The diagram of the current level fills
  // the window under the top bars; the explanation opens on demand in a side sheet. Zooming changes
  // the SVG viewBox, so the drawing is redrawn as vectors at every step; the names in the boxes are
  // HTML at one fixed type size per level, shown only where they fit with 10 px to spare (the title
  // first, then the one-line summary). A box that fills 40 percent of the view opens; zooming out
  // past the whole level goes up, and the box you came from is outlined there.
  var CV = null;
  var SHEET = false;
  var CV_FILL = 0.4, CV_KCAP = 2, CV_PAD = 10, CV_SIZES = [15, 13, 12], CV_UP = 1.45;
  // continuous zoom: a box's own diagram starts to show inside it once the box fills this much of the view
  var CV_PV0 = 0.25, LEAVE_ZOOM = false;
  var CVLOG = { dives: [], leaves: 0 };
  var LEAVING = false;
  var CV_UPHINT = '<p class="hint cvup">Pinch out, or hold ' + (/Mac|iPhone|iPad/.test((typeof navigator !== "undefined" && navigator.platform) || "") ? "Cmd" : "Ctrl") +
    ' and scroll down, to go up a level (or press <kbd>-</kbd> or <kbd>Esc</kbd>).</p>';
  function isCanvas() { return SET.layout === "canvas"; }
  function reducedMotion() {
    try { return !!(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches); } catch (e) { return false; }
  }
  function applyLayout() {
    var on = isCanvas();
    if (document.body && document.body.classList) document.body.classList.toggle("canvas", on);
    var nav = $("layout");
    if (nav && nav.querySelectorAll) Array.prototype.forEach.call(nav.querySelectorAll("button"), function (b) {
      var me = b.getAttribute("data-layout") === SET.layout;
      b.classList.toggle("on", me);
      b.setAttribute("aria-pressed", me ? "true" : "false");
    });
    applyOutline();
    applyPanel();
    applySheet();
  }
  function setLayout(l) {
    if (l === SET.layout) return;
    SET.layout = l;
    savePrefs();
    tipHide();
    if (CV_RO) { try { CV_RO.disconnect(); } catch (e) { /* ignore */ } CV_RO = null; }
    CV = null;
    applyLayout();
    applyVopts();
    logEv("toggle", "layout", { layout: l });
    render();
  }
  function applySheet() {
    var on = isCanvas() && SHEET;
    if (document.body && document.body.classList) document.body.classList.toggle("sheet", on);
    var b = $("sheet-btn");
    if (b && b.setAttribute) {
      b.setAttribute("aria-pressed", on ? "true" : "false");
      b.setAttribute("title", (on ? "Hide" : "Show") + " the details (i)");
    }
    var s = $("side");
    if (s && s.setAttribute) { if (isCanvas()) s.setAttribute("aria-hidden", on ? "false" : "true"); else s.removeAttribute("aria-hidden"); }
  }
  // Details in the canvas: slides the explanation sheet in from the right
  function toggleSheet(on) {
    if (!isCanvas()) return;
    var next = on == null ? !SHEET : !!on;
    if (next === SHEET) return;
    SHEET = next;
    tipHide();
    applySheet();
    if (SHEET) eqFit($("panel"));
    cvSheetMoved();
    logEv("toggle", "details", { on: SHEET });
  }
  function sheetWidth() { var s = $("side"); return SHEET && s ? s.offsetWidth || 0 : 0; }

  function cvShow(level, cls, title, ledeHtml, view) {
    var v = $("view");
    if (v.classList) { v.classList.remove("codemode", "dmode", "cvdoc"); v.classList.add("cvmode"); }
    var tools = (view.codelinks ? '<button type="button" data-code="1" aria-pressed="' + showCode + '" title="' + (view.codelabel ? "Links that skip a layer, and the links of the tests and tools" :
      "Dashed grey lines: calls and references the indexer found between parts that also have a described flow") + '">' +
      (showCode ? "Hide " : "Show ") + view.codelinks + " more link" + (view.codelinks === 1 ? "" : "s") + "</button>" : "") +
      '<button type="button" class="ib" data-zoom="0.8" aria-label="Zoom out" title="Zoom out (-). Zooming out past the whole level goes up one level.">&minus;</button>' +
      '<button type="button" class="ib" data-zoom="1.25" aria-label="Zoom in" title="Zoom in (+). A box that fills 40 percent of the view opens.">+</button>' +
      '<button type="button" data-fit="1" title="Show the whole level (0)">Fit</button>';
    v.innerHTML = '<div class="cvhead"><div class="cvt">' + head(level, title, cls, headFoldBtn()) +
      '<div class="headbody">' + ledeHtml +
      '<p class="hint">Scroll or pinch to zoom, drag to move. Zoom into a box, or click it, to open it; zoom out to go up a level.</p></div></div>' +
      '<div class="cvtools">' + tools + "</div></div>" +
      '<div class="diagram cvstage' + (view.all ? "" : " htmltext") + (showCode ? "" : " hidecode") + '">' + vsvg(view) + '<div class="cvlabels" aria-hidden="true"></div></div>';
    CODE = null;
    DG = null;
    cvSetup(view);
  }
  var CV_RO = null;
  function cvSetup(view) {
    if (CV_RO) { try { CV_RO.disconnect(); } catch (e) { /* ignore */ } CV_RO = null; }
    CV = null;
    var st = $("view").querySelector ? $("view").querySelector(".cvstage") : null;
    if (!st || !st.getBoundingClientRect) return;
    var svg = st.querySelector("svg"), lab = st.querySelector(".cvlabels");
    if (!svg || !lab || !svg.getAttribute) return;
    CV = { st: st };
    var a0 = cvAvail(), m0 = fitMargins(a0.w, a0.h);
    allStraight(svg, view);
    escAugment(svg, view, function (w, h) { return Math.max(0.05, Math.min((a0.w - 2 * m0.x) / w, (a0.h - 2 * m0.y) / h, CV_KCAP)); }, a0.w - 2 * m0.x, a0.h - 2 * m0.y);
    CV = null;
    var vb = String(svg.getAttribute("viewBox") || "").split(/[\s,]+/).map(Number);
    if (!(vb[2] > 0 && vb[3] > 0)) return;
    svg.removeAttribute("width");
    svg.removeAttribute("height");
    svg.setAttribute("preserveAspectRatio", "none");
    // node boxes in viewBox units: their own box plus the translation of the graph group
    var g0 = svg.querySelector("g.graph");
    var tr = /translate\(\s*([-\d.]+)[\s,]+([-\d.]+)\s*\)/.exec(g0 ? g0.getAttribute("transform") || "" : "");
    var ox = tr ? +tr[1] : 0, oy = tr ? +tr[2] : 0;
    CV = { st: st, svg: svg, lab: lab, view: view, g: { x: vb[0], y: vb[1], w: vb[2], h: vb[3] }, vb: null, k: 1, kfit: 1,
      nodes: [], size: CV_SIZES[0], atFit: true, busy: false, anim: false, sel: null, drag: null, moved: false, settle: null };
    var byId = {};
    (view.nodes || []).concat(escOn(view) ? view.xnodes : []).forEach(function (n) { byId[n.id] = n; });
    Array.prototype.forEach.call(svg.querySelectorAll("g.node"), function (g) {
      var shape = g.querySelector("polygon, path, ellipse"), data = byId[g.getAttribute("id")];
      if (!shape || !data || data.nolabel || !shape.getBBox) return;
      var b = shape.getBBox();
      var el = document.createElement("div");
      el.className = "cvl" + (data.esc ? " esc" : "");
      lab.appendChild(el);
      CV.nodes.push({ g: g, data: data, el: el, href: hrefOf(g), u: { x: b.x + ox, y: b.y + oy, w: b.width, h: b.height }, fit: false, show: 0, w: -1, h: -1 });
    });
    Array.prototype.forEach.call(svg.querySelectorAll("g.edge"), function (g) {
      var p = g.querySelector("path");
      if (!p || !p.cloneNode) return;
      var hit = p.cloneNode(false);
      hit.setAttribute("class", "ehit");
      hit.removeAttribute("stroke-dasharray");
      g.insertBefore(hit, g.firstChild);
    });
    // the hover code of the panes (box and arrow highlights, tooltips) works on this shape
    DG = { cv: true, d: st, svg: svg, view: view, nodes: CV.nodes };
    st.addEventListener("wheel", cvWheel, { passive: false });
    var g1 = 1;
    st.addEventListener("gesturestart", function (e) { e.preventDefault(); g1 = 1; });
    st.addEventListener("gesturechange", function (e) { e.preventDefault(); cvZoomAt(e.clientX, e.clientY, e.scale / g1); g1 = e.scale; });
    st.addEventListener("mousedown", function (e) {
      if (!CV || e.button !== 0 || CV.busy) return;
      if (e.target && e.target.closest && e.target.closest(".rv-pin")) return;
      CV.drag = { x: e.clientX, y: e.clientY, vx: CV.vb.x, vy: CV.vb.y };
      CV.moved = false;
    });
    st.addEventListener("click", function (e) {
      if (!CV) return;
      if (e.target && e.target.closest && e.target.closest(".rv-pin")) return;
      if (CV.moved) { e.preventDefault(); e.stopPropagation(); CV.moved = false; return; }
      var g = e.target.closest ? e.target.closest("g.node") : null;
      var n = g && CV.nodes.filter(function (x) { return x.g === g; })[0];
      if (e.metaKey || e.ctrlKey) return; // the page's click handler looks it up
      if (n && n.data.esc) {
        e.preventDefault();
        if (n.data.more && n.data.items && n.data.items.length) {
          tipHide();
          openMoreMenu(n.data.esc === "in" ? "Also used by" : "Also uses", n.data.items, g.getBoundingClientRect());
        } else if (n.href) { tipHide(); go(n.href); }
        return;
      }
      if (n && n.href && n.href.charAt(0) === "#") { e.preventDefault(); cvDive(n); }
    });
    cvFitNow();
    // the stage can change size without a window resize (the head above it reflows): follow it
    try {
      if (typeof ResizeObserver !== "undefined") {
        CV_RO = new ResizeObserver(function () { if (CV && CV.st === st && !CV.anim && (st.clientWidth !== CV.sw || st.clientHeight !== CV.sh)) cvResize(); });
        CV_RO.observe(st);
      }
    } catch (e) { /* no observer */ }
    // a web font that arrives late changes the text metrics: fit the names again then
    try {
      if (document.fonts && document.fonts.ready) document.fonts.ready.then(function () {
        if (CV && CV.view === view && !CV.anim) { CV.nodes.forEach(function (n) { n.cw = -1; }); cvLabels(); }
      });
    } catch (e) { /* no font loading API */ }
    // the box we came from, outlined; it is the selection the sheet keeps clear of
    var prev = lastHash, from = null;
    if (prev) {
      var hrefs = chain(parse(prev)).map(function (x) { return x.href; });
      from = CV.nodes.filter(function (n) { return n.href && n.href !== location.hash && hrefs.indexOf(n.href) >= 0; })[0] || null;
    }
    if (from) { from.g.classList.add("camefrom"); CV.sel = from; }
    var fit = CV.vb, ms = reducedMotion() ? 0 : 340;
    if (pendingEnter === "out" && from) {
      cvSet(cvBoxArea(from, CV_FILL * 0.98));
      if (LEAVE_ZOOM) {
        CV.atFit = false; CV.busy = false;
        CV.settle = setTimeout(function () {
          if (CV && !CV.busy && !CV.drag && !CV.atFit) { CV.busy = true; cvAnimate(cvFitVB(), reducedMotion() ? 0 : 260, cvSettled); }
        }, 180);
      } else cvAnimate(fit, ms + 160, cvSettled);
    } else if (pendingEnter === "in") {
      cvSet(cvScaled(fit, 1.08));
      cvAnimate(fit, ms, cvSettled);
    }
    LEAVE_ZOOM = false;
  }
  // the part of the stage not under the sheet
  function cvAvail() {
    var W = CV.st.clientWidth || 1, H = CV.st.clientHeight || 1;
    return { W: W, H: H, w: Math.max(160, W - sheetWidth()), h: H };
  }
  // the whole level, centred in the free part of the stage, never larger than CV_KCAP px per point
  function cvFitVB() {
    var a = cvAvail(), m = fitMargins(a.w, a.h);
    var k = Math.max(0.05, Math.min((a.w - 2 * m.x) / CV.g.w, (a.h - 2 * m.y) / CV.g.h, CV_KCAP));
    var cx = CV.g.x + CV.g.w / 2, cy = CV.g.y + CV.g.h / 2;
    return { x: cx - a.w / 2 / k, y: cy - a.h / 2 / k, w: a.W / k, h: a.H / k };
  }
  // a view in which box n fills the fraction f of the free part of the stage
  function cvBoxVB(n, f) {
    var a = cvAvail();
    var k = Math.min(a.w * f / n.u.w, a.h * f / n.u.h);
    var cx = n.u.x + n.u.w / 2, cy = n.u.y + n.u.h / 2;
    return { x: cx - a.w / 2 / k, y: cy - a.h / 2 / k, w: a.W / k, h: a.H / k };
  }
  // vb zoomed out (s > 1) or in about the centre of the free part
  // a view in which box n covers the fraction f of the free area (or as much as fits)
  function cvBoxArea(n, f) {
    var a = cvAvail();
    var k = Math.min(Math.sqrt(f * a.w * a.h / (n.u.w * n.u.h)), a.w / n.u.w, a.h / n.u.h);
    var cx = n.u.x + n.u.w / 2, cy = n.u.y + n.u.h / 2;
    return { x: cx - a.w / 2 / k, y: cy - a.h / 2 / k, w: a.W / k, h: a.H / k };
  }
  function cvScaled(vb, s) {
    var a = cvAvail(), k = a.W / vb.w;
    var cx = vb.x + a.w / 2 / k, cy = vb.y + a.h / 2 / k, k2 = k / s;
    return { x: cx - a.w / 2 / k2, y: cy - a.h / 2 / k2, w: a.W / k2, h: a.H / k2 };
  }
  function cvSet(vb) {
    var W = CV.st.clientWidth || 1, H = CV.st.clientHeight || 1;
    CV.sw = W; CV.sh = H;
    CV.vb = { x: vb.x, y: vb.y, w: vb.w, h: vb.w * H / W };
    CV.k = W / vb.w;
    CV.svg.setAttribute("viewBox", [CV.vb.x, CV.vb.y, CV.vb.w, CV.vb.h].map(function (x) { return x.toFixed(3); }).join(" "));
    cvLabels();
    cvPreview();
  }
  // the diagram one level down that a box opens to, when there is one
  function cvChildView(n) {
    if (!n.href || n.href.charAt(0) !== "#" || n.data.esc || n.href === location.hash) return null;
    var v = D.views[n.href.slice(1)];
    return v && v.svg ? v : null;
  }
  // continuous zoom: from CV_PV0 of the view the box's own diagram fades in inside it while the rest
  // of the level fades back; at CV_FILL the box opens (cvDive). Zooming out runs the same way back.
  function cvPreview() {
    if (!CV || !CV.nodes) return;
    var best = null, bf = 0;
    CV.nodes.forEach(function (n) { if (!cvChildView(n)) return; var f = cvFill(n); if (f > bf) { bf = f; best = n; } });
    var o = best ? Math.max(0, Math.min(1, (bf - CV_PV0) / (CV_FILL - CV_PV0))) : 0;
    var pv = CV.pv;
    if (pv && (!o || pv.n !== best)) {
      if (pv.el.parentNode) pv.el.parentNode.removeChild(pv.el);
      pv.n.el.style.opacity = "";
      pv.n.g.classList.remove("pvsel");
      CV.pv = pv = null;
    }
    CV.st.classList.toggle("pv", !!o);
    if (!o) { CV.st.style.removeProperty("--pv"); return; }
    if (!pv) {
      var el = document.createElement("div");
      el.className = "cvpv";
      el.setAttribute("aria-hidden", "true");
      el.innerHTML = cvChildView(best).svg;
      var s = el.querySelector("svg");
      if (s) { s.removeAttribute("width"); s.removeAttribute("height"); s.setAttribute("preserveAspectRatio", "xMidYMid meet"); }
      CV.st.appendChild(el);
      best.g.classList.add("pvsel");
      CV.pv = pv = { n: best, el: el };
    }
    var pad = Math.round(Math.min(best.w, best.h) * 0.06);
    var st = pv.el.style;
    st.transform = "translate(" + (best.x + pad) + "px," + (best.y + pad) + "px)";
    st.width = Math.max(0, best.w - 2 * pad) + "px";
    st.height = Math.max(0, best.h - 2 * pad) + "px";
    st.opacity = o.toFixed(3);
    best.el.style.opacity = Math.max(0, 1 - 2 * o).toFixed(3);
    CV.st.style.setProperty("--pv", o.toFixed(3));
  }
  function cvFitNow() {
    var f = cvFitVB();
    cvSet(f);
    CV.kfit = CV.k;
    CV.atFit = true;
    cvChooseSize();
  }
  // one title size for the level: the largest of the type scale at which every name fits at the fit
  function cvChooseSize() {
    for (var i = 0; i < CV_SIZES.length; i++) {
      cvSize(CV_SIZES[i]);
      if (CV.nodes.every(function (n) { return n.show > 0; })) return;
    }
    // a name is never lost: zoom in from the top of the level until every name fits; the rest
    // of the diagram is a drag or a scroll away
    var vb = CV.vb, cx = vb.x + vb.w / 2;
    for (var j = 1; j <= 12; j++) {
      var w = vb.w / Math.pow(1.1, j);
      cvSet({ x: cx - w / 2, y: vb.y, w: w });
      if (cvAllFit()) break;
    }
    CV.atFit = j > 12;
    if (!CV.atFit) {
      // start from the top of the diagram, not the blank margin above it
      var top = Math.min.apply(null, CV.nodes.map(function (n) { return n.y; }));
      if (top > 24) cvSet({ x: CV.vb.x, y: CV.vb.y + (top - 24) / CV.k, w: CV.vb.w });
    }
    CV.nodes.forEach(function (n) { n.cw = -1; });
    cvLabels();
  }
  // whether every name fits its whole box at this zoom, wherever the box is
  function cvAllFit() {
    return CV.nodes.every(function (n) {
      n.cw = n.w; n.ch = n.h;
      n.el.style.width = n.w + "px";
      n.el.style.height = n.h + "px";
      cvFitOne(n);
      return n.show > 0;
    });
  }
  function cvSize(s) {
    CV.size = s;
    CV.lab.className = "cvlabels s" + s + (CV.anim ? " moving" : "");
    CV.nodes.forEach(function (n) { n.cw = -1; });
    cvLabels();
  }
  // place every name over its box; while the view animates only the places change
  function cvLabels() {
    var k = CV.k, vb = CV.vb, refit = false;
    CV.nodes.forEach(function (n) {
      var x = Math.round((n.u.x - vb.x) * k), y = Math.round((n.u.y - vb.y) * k);
      var w = Math.round((n.u.x + n.u.w - vb.x) * k) - x, h = Math.round((n.u.y + n.u.h - vb.y) * k) - y;
      var s = n.el.style;
      n.x = x; n.y = y; n.w = w; n.h = h;
      // the label covers its whole box and stays centred in it; a box partly outside the stage is
      // simply cut by the stage edge, never moved or stretched to stay in view
      var cx = x, cy = y, cw = w, ch = h;
      s.transform = "translate(" + cx + "px," + cy + "px)";
      if (cw === n.cw && ch === n.ch) return;
      n.cw = cw; n.ch = ch;
      s.width = cw + "px";
      s.height = ch + "px";
      if (!CV.anim) { cvFitOne(n); refit = true; }
    });
    if (refit && !CV.anim) syncDiagramPins();
  }
  // the title when it fits whole with CV_PAD on every side, then the summary when it fits too
  function cvFitOne(n) {
    var el = n.el, d = n.data, t = '<span class="nt">' + esc(d.label) + "</span>";
    n.show = 0;
    n.fit = false;
    el.style.fontSize = "";
    el.classList.remove("cvscale");
    if (n.cw < 28 || n.ch < 14) { el.innerHTML = ""; return; }
    el.innerHTML = '<div class="cvi">' + t + "</div>";
    if (!cvFits(el, n)) {
      // keep titles readable when zoomed out instead of wiping boxes blank
      el.classList.add("cvscale");
      var fitted = false;
      for (var fs = Math.min(CV.size - 1, 11); fs >= 8; fs--) {
        el.style.fontSize = fs + "px";
        var i0 = el.firstChild;
        if (i0 && i0.scrollWidth <= i0.clientWidth + 1 && i0.offsetHeight <= n.ch - 4) { fitted = true; break; }
      }
      if (!fitted) el.style.fontSize = "8px";
      n.show = 1;
      return;
    }
    n.show = 1;
    // the one-line summary (the first sentence of the explanation) when it fits, else the counts
    var tries = [cvSummary(d), d.sub].filter(Boolean);
    for (var i = 0; i < tries.length; i++) {
      el.innerHTML = '<div class="cvi">' + t + '<span class="ns' + (i === 0 && tries.length > 1 ? " sum" : "") + '">' + esc(tries[i]) + "</span></div>";
      if (cvFits(el, n)) { n.show = 2; n.sum = i === 0 && tries.length > 1; break; }
      el.innerHTML = '<div class="cvi">' + t + "</div>";
    }
    n.fit = n.show === 2 || !tries.length;
  }
  function cvSummary(d) {
    var h = d.href || "", m, txt = "";
    if ((m = /^#c\/(.+)$/.exec(h)) && D.concepts[decodeURIComponent(m[1])]) txt = D.concepts[decodeURIComponent(m[1])].plain || "";
    else if ((m = /^#f\/(.+)$/.exec(h))) {
      var p = decodeURIComponent(m[1]);
      D.files.some(function (f) { if (f.path === p) { txt = f.plain || ""; return true; } return false; });
    }
    m = /^.*?[.!?](?=\s|$)/.exec(txt);
    return m ? m[0] : txt;
  }
  function cvFits(el, n) {
    var i = el.firstChild;
    // a little slack below: rounded corners and late font metrics must not put text on the border
    return i.scrollWidth <= i.clientWidth + 0.5 && i.offsetHeight <= n.ch - 2 * CV_PAD - 6;
  }
  function cvAnimate(to, ms, done) {
    var me = CV, from = CV.vb, t0 = Date.now();
    var fx = from.x + from.w / 2, fy = from.y + from.h / 2, tx = to.x + to.w / 2, ty = to.y + to.w * from.h / from.w / 2;
    var gen = (CV.animGen = (CV.animGen || 0) + 1);
    CV.anim = true;
    CV.lab.classList.add("moving");
    (function step() {
      if (CV !== me || CV.animGen !== gen) return;
      var t = ms > 0 ? Math.min(1, (Date.now() - t0) / ms) : 1;
      var e = t < 0.5 ? 2 * t * t : 1 - Math.pow(-2 * t + 2, 2) / 2;
      // the scale moves geometrically, so a large zoom feels even
      var w = from.w * Math.pow(to.w / from.w, e), h = w * from.h / from.w;
      cvSet({ x: fx + (tx - fx) * e - w / 2, y: fy + (ty - fy) * e - h / 2, w: w });
      if (t < 1) { raf(step); return; }
      CV.anim = false;
      CV.lab.classList.remove("moving");
      CV.nodes.forEach(function (n) { n.cw = -1; });
      cvLabels();
      if (done) done();
    })();
  }
  function cvSettled() { if (CV) { CV.atFit = true; CV.busy = false; } }
  function cvWheel(e) {
    if (!CV) return;
    e.preventDefault();
    if (CV.busy) return;
    var dy = e.deltaMode === 1 ? e.deltaY * 16 : e.deltaY, dx = e.deltaMode === 1 ? e.deltaX * 16 : e.deltaX;
    // a sideways swipe pans; the wheel and a pinch zoom
    if (!e.ctrlKey && Math.abs(dx) > Math.abs(dy)) { cvPan(-dx, 0); return; }
    cvZoomAt(e.clientX, e.clientY, Math.exp(-dy * (e.ctrlKey ? 0.01 : 0.002)));
  }
  function cvPan(dx, dy) {
    if (CV.settle) { clearTimeout(CV.settle); CV.settle = null; }
    cvSet({ x: CV.vb.x - dx / CV.k, y: CV.vb.y - dy / CV.k, w: CV.vb.w });
    CV.atFit = false;
  }
  function cvNodeAt(px, py) {
    return CV.nodes.filter(function (n) { return px >= n.x && px <= n.x + n.w && py >= n.y && py <= n.y + n.h; })[0] || null;
  }
  // the share of the free part of the stage that box n covers
  function cvFill(n) {
    var a = cvAvail();
    var w = Math.max(0, Math.min(a.w, n.x + n.w) - Math.max(0, n.x)), h = Math.max(0, Math.min(a.h, n.y + n.h) - Math.max(0, n.y));
    return w * h / (a.w * a.h);
  }
  function cvZoomAt(cx, cy, f) {
    if (!CV || CV.busy) return;
    var r = CV.st.getBoundingClientRect(), a = cvAvail();
    var px = cx == null ? a.w / 2 : cx - r.left, py = cy == null ? a.h / 2 : cy - r.top;
    var hasUp = chain(parse(location.hash)).length > 1;
    var nk = Math.min(CV.kfit * 12, Math.max(CV.kfit / (hasUp ? 1.6 : 1.08), CV.k * f));
    var ux = CV.vb.x + px / CV.k, uy = CV.vb.y + py / CV.k;
    cvSet({ x: ux - px / nk, y: uy - py / nk, w: a.W / nk });
    CV.atFit = false;
    if (CV.settle) clearTimeout(CV.settle);
    if (f > 1) {
      var n = cvNodeAt(px, py);
      if (n && !n.data.esc && n.href && n.href.charAt(0) === "#" && n.href !== location.hash && cvFill(n) >= CV_FILL) { cvDive(n); return; }
    } else if (hasUp && CV.k <= CV.kfit / CV_UP) { LEAVE_ZOOM = true; cvLeave(); return; }
    // smaller than the whole level and not leaving: spring back
    CV.settle = setTimeout(function () {
      if (CV && !CV.busy && CV.k < CV.kfit * 0.999) { CV.busy = true; cvAnimate(cvFitVB(), 200, cvSettled); }
    }, 450);
  }
  function cvDive(n) {
    if (!CV || CV.busy) return;
    CV.busy = true;
    CVLOG.dives.push({ from: location.hash || "#", to: n.href, fill: Math.round(cvFill(n) * 1000) / 1000, zoom: Math.round(CV.k / CV.kfit * 100) / 100 });
    logEv("dive", n.href);
    tipHide();
    CV.st.classList.add("diving");
    n.g.classList.add("diving");
    cvAnimate(cvBoxVB(n, 0.92), reducedMotion() ? 0 : 300, function () { pendingEnter = "in"; go(n.href); });
  }
  function cvLeave() {
    var c = chain(parse(location.hash));
    if (c.length < 2) { if (CV && !CV.busy) { CV.busy = true; cvAnimate(cvFitVB(), 200, cvSettled); } return; }
    var to = c[c.length - 2].href;
    CVLOG.leaves++;
    logEv("leave", location.hash);
    tipHide();
    if (CV && !CV.busy) {
      // no fade: the level above opens with this one still drawn inside its box, and zooming on
      // out (or the short animation after a key) lets it fade back into the box
      CV.busy = true;
      pendingEnter = "out";
      go(to);
    } else if (!CV && !LEAVING) { LEAVING = true; setTimeout(function () { LEAVING = false; }, 500); pendingEnter = "out"; go(to); }
  }
  function cvResize() {
    if (!CV) return;
    if (CV.atFit) { cvFitNow(); return; }
    var W = CV.st.clientWidth || 1, cx = CV.vb.x + CV.vb.w / 2, cy = CV.vb.y + CV.vb.h / 2, k = CV.k;
    cvSet({ x: cx - W / 2 / k, y: cy - (CV.st.clientHeight || 1) / 2 / k, w: W / k });
    CV.kfit = CV.st.clientWidth / cvFitVB().w;
  }
  // the sheet came or went: a level shown whole is fitted to the free part; otherwise the view moves
  // or refits so visible boxes stay clear of the sheet
  function cvSheetMoved() {
    if (!CV) return;
    var f = cvFitVB();
    if (CV.atFit || CV.busy) {
      CV.busy = true;
      cvAnimate(f, reducedMotion() ? 0 : 220, function () { CV.kfit = CV.k; cvSettled(); cvChooseSize(); });
      return;
    }
    CV.kfit = (CV.st.clientWidth || 1) / f.w;
    if (!SHEET) return;
    var a = cvAvail();
    var minX = Infinity, maxR = -Infinity;
    CV.nodes.forEach(function (m) {
      if (m.x + m.w > 0 && m.x < a.W && m.y + m.h > 0 && m.y < a.H) {
        minX = Math.min(minX, m.x);
        maxR = Math.max(maxR, m.x + m.w);
      }
    });
    if (maxR > a.w - 16) {
      var dx = maxR - (a.w - 16);
      if (minX - dx >= 16) {
        CV.busy = true;
        cvAnimate({ x: CV.vb.x + dx / CV.k, y: CV.vb.y, w: CV.vb.w }, reducedMotion() ? 0 : 220, function () { CV.busy = false; });
      } else {
        CV.busy = true;
        cvAnimate(f, reducedMotion() ? 0 : 220, function () { CV.kfit = CV.k; cvSettled(); cvChooseSize(); });
      }
    }
  }
  // for checks from outside (the screenshot scripts): where each box is and how much it fills
  window.LanternCanvas = {
    log: CVLOG,
    state: function () {
      if (!CV) return null;
      return { zoom: CV.k / CV.kfit, k: CV.k, size: CV.size, atFit: CV.atFit, busy: CV.busy, nodes: CV.nodes.map(function (n) {
        return { href: n.href, label: n.data.label, x: n.x, y: n.y, w: n.w, h: n.h, show: n.show, fill: cvFill(n), sel: n === CV.sel };
      }) };
    }
  };


  // ------------------------------------------------------------------ quick lookup
  // Every link in the text works the same way, whatever it names (a function, file, stage, layer,
  // folder, equation, glossary term, caller, region or line): a short rest of the pointer shows a
  // small preview card; a plain click opens the item in the lookup pane at the bottom and the page
  // stays where it is; Cmd or Ctrl and click, or "Go to" in the pane, goes there. Lookups opened from
  // inside the pane stack, with their own Back and Forward and a trail; a pin keeps one lookup beside
  // the others. The pane is the same in both layouts; in Canvas it replaces the details sheet.
  var LK = load("lookup", null) || {};
  if (typeof LK.open !== "boolean") LK.open = false;
  if (!(LK.h >= 120)) LK.h = 300;
  if (!Array.isArray(LK.st)) LK.st = [];
  LK.st = LK.st.filter(function (x) { return x && typeof x.k === "string"; });
  if (typeof LK.i !== "number" || LK.i >= LK.st.length) LK.i = LK.st.length - 1;
  if (LK.pin && typeof LK.pin !== "string") LK.pin = null;
  var LK_MAX = 40, LK_MIN_H = 140;
  var IS_MAC = (function () { try { return /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent || ""); } catch (e) { return true; } })();
  var MOD = IS_MAC ? "⌘" : "Ctrl";
  function lkSave() { save("lookup", { open: LK.open, h: Math.round(LK.h), st: LK.st, i: LK.i, pin: LK.pin }); }
  function lkCur() { return LK.i >= 0 && LK.st[LK.i] ? LK.st[LK.i].k : null; }
  // the item a page link names
  function hrefKey(h) {
    h = String(h == null ? "" : h);
    if (h.charAt(0) !== "#") return null;
    var x = h.slice(1), m;
    try { x = decodeURIComponent(x); } catch (e) { /* keep it */ }
    if (x === "" || x === "/") return "top";
    if (x === "L") return HAS_LAYERS ? "L" : null;
    if ((m = /^c\/(.+)$/.exec(x)) && D.concepts[m[1]]) return "c:" + m[1];
    if ((m = /^l\/(.+)$/.exec(x)) && D.layers[m[1]]) return "l:" + m[1];
    if ((m = /^f\/(.+)$/.exec(x)) && FILES[m[1]]) return "f:" + m[1];
    if ((m = /^code\/(.+?):(\d+)$/.exec(x)) && FILES[m[1]]) return "n:" + m[1] + ":" + m[2];
    if ((m = /^code\/(.+)$/.exec(x)) && FILES[m[1]]) return "f:" + m[1];
    if ((m = /^raw\/(.+)$/.exec(x)) && FILES[m[1]]) return "f:" + m[1];
    if ((m = /^s\/(\d+)(?:\?flow=1|\/flow)?$/.exec(x)) && D.symbols[m[1]]) return "s:" + m[1];
    if ((m = /^d\/(.+)$/.exec(x))) return "d:" + m[1];
    if ((m = /^eq\/(.+)$/.exec(x)) && D.math[m[1]]) return "eq:" + m[1];
    return null;
  }
  function lkKind(k) { var i = k.indexOf(":"); return i < 0 ? k : k.slice(0, i); }
  function lkArg(k) { var i = k.indexOf(":"); return i < 0 ? "" : k.slice(i + 1); }
  // "path#3" (a region by its index in the file), "path:12" (a line)
  function lkSplit(a, sep) { var i = a.lastIndexOf(sep); return [a.slice(0, i), +a.slice(i + 1)]; }
  function routeKey() {
    var r = parse(location.hash);
    if (r.t === "concept") return "c:" + r.id;
    if (r.t === "layer") return "l:" + r.id;
    if (r.t === "layers") return "L";
    if (r.t === "file" || r.t === "code" || r.t === "raw") return "f:" + r.path;
    if (r.t === "symbol") return "s:" + r.id;
    return "top";
  }
  // where the lines carrying a code tag comment are, by label (built once)
  var IMLINES = null;
  function imLines(label) {
    if (!IMLINES) {
      IMLINES = {};
      D.files.forEach(function (f) {
        if (f.text == null) return;
        f.text.split("\n").forEach(function (t, i) {
          var re = tagRe(false), m;
          while ((m = re.exec(t))) (IMLINES[m[1]] = IMLINES[m[1]] || []).push([f.path, i + 1]);
        });
      });
    }
    return IMLINES[label] || [];
  }
  // the code that implements an equation: definitions and regions that cite it, and tagged lines
  function eqImpl(label) {
    var out = [];
    Object.keys(D.symbols).forEach(function (id) {
      var s = D.symbols[id];
      if (s.m && s.m.indexOf(label) >= 0) out.push({ k: "s:" + id, name: s.q, where: base(D.files[s.f].path) + ":" + s.l });
    });
    D.files.forEach(function (f) {
      (f.regions || []).forEach(function (g, i) {
        if (g.m && g.m.indexOf(label) >= 0) out.push({ k: "r:" + f.path + "#" + i, name: flat(g.t) || "lines " + g.a + "-" + g.b, where: base(f.path) + ":" + g.a });
      });
    });
    imLines(label).forEach(function (x) { out.push({ k: "n:" + x[0] + ":" + x[1], name: base(x[0]) + ":" + x[1], where: "" , line: 1 }); });
    return out;
  }
  function glossTerm(id) { return (D.glossary || {})[id] || null; }
  // the page a lookup's "Go to" opens, or null
  function keyHref(k) {
    var a = lkArg(k), x;
    switch (lkKind(k)) {
      case "c": return "#c/" + a;
      case "l": return "#l/" + a;
      case "d": return "#d/" + a;
      case "f": return "#f/" + a;
      case "s": return "#s/" + a;
      case "n": x = lkSplit(a, ":"); return "#code/" + x[0] + ":" + x[1];
      case "r": x = lkSplit(a, "#"); var g = FILES[x[0]] && (FILES[x[0]].regions || [])[x[1]]; return g ? "#code/" + x[0] + ":" + g.a : null;
      case "top": return "#";
      case "L": return "#L";
      case "eq": var im = eqImpl(a)[0]; return im ? keyHref(im.k) : null;
      case "g": var t = glossTerm(a); return t && t.h ? t.h : (t && t.m ? keyHref("eq:" + t.m) : null);
      case "m": x = lkSplit(a, "#"); var sm = FILES[x[0]] && (FILES[x[0]].sm || [])[x[1]]; return sm && sm.m ? keyHref("eq:" + sm.m) : null;
      default: return null;
    }
  }
  function kindLabel(k) {
    var a = lkArg(k);
    switch (lkKind(k)) {
      case "c": return conceptLevel(a);
      case "l": return "Layer";
      case "f": return "File";
      case "s": return kindName(D.symbols[a]);
      case "n": return "Line";
      case "r": return "Region";
      case "d": return "Folder";
      case "eq": var e = D.math[a]; return e && e.kind === "section" ? "Notes" : "Equation";
      case "g": return "Term";
      case "m": return "Symbol";
      case "top": return "Overview";
      case "L": return "Layers";
      case "x": return "Links";
      case "help": return "Help";
      default: return "";
    }
  }
  // the short name of a lookup, for the trail and the card
  function lkName(k) {
    var a = lkArg(k), x;
    switch (lkKind(k)) {
      case "c": return D.concepts[a] ? D.concepts[a].title : a;
      case "l": return D.layers[a] ? D.layers[a].title : a;
      case "x": x = a.split(">"); return archUnit(x[0]) && archUnit(x[1]) ? archUnit(x[0]).label + " uses " + archUnit(x[1]).label : a;
      case "f": return base(a);
      case "s": return D.symbols[a] ? sname(D.symbols[a]) : a;
      case "n": x = lkSplit(a, ":"); return base(x[0]) + ":" + x[1];
      case "r": x = lkSplit(a, "#"); var g = FILES[x[0]] && (FILES[x[0]].regions || [])[x[1]]; return g ? flat(g.t) || base(x[0]) + ":" + g.a : a;
      case "d": return a.replace(/\/$/, "") + "/";
      case "eq": var e = D.math[a]; return e ? (e.kind === "section" ? e.section || a : eqName(e.target || a)) : a;
      case "g": var t = glossTerm(a); return t ? t.t : a;
      case "m": x = lkSplit(a, "#"); var sm = FILES[x[0]] && (FILES[x[0]].sm || [])[x[1]]; return sm ? sm.i : a;
      case "top": return D.project.title;
      case "L": return "Architecture";
      case "help": return "How to read this page";
      default: return k;
    }
  }
  function lkValid(k) {
    var a = lkArg(k), x;
    switch (lkKind(k)) {
      case "c": return !!D.concepts[a];
      case "l": return !!D.layers[a];
      case "f": return !!FILES[a];
      case "s": return !!D.symbols[a];
      case "n": x = lkSplit(a, ":"); return !!FILES[x[0]];
      case "r": x = lkSplit(a, "#"); return !!(FILES[x[0]] && (FILES[x[0]]._c || (FILES[x[0]].regions || [])[x[1]]));
      case "m": x = lkSplit(a, "#"); return !!(FILES[x[0]] && (FILES[x[0]]._c || (FILES[x[0]].sm || [])[x[1]]));
      case "d": return !a || D.files.some(function (f) { return f.path.indexOf(a.replace(/\/$/, "") + "/") === 0; });
      case "x": x = a.split(">"); return x.length === 2 && !!archUnit(x[0]) && !!archUnit(x[1]);
      case "eq": return !!D.math[a];
      case "g": return !!glossTerm(a);
      case "top": case "help": return true;
      case "L": return HAS_LAYERS;
      default: return false;
    }
  }
  // a link that opens a lookup (and goes there with Cmd or Ctrl)
  function lkA(k, label, cls) {
    var h = keyHref(k);
    return '<a class="lkl' + (cls ? " " + cls : "") + '" href="' + esc(h || "#") + '" data-lk="' + esc(k) + '">' + label + "</a>";
  }
  function lkSec(title, body) { return body ? '<section class="lks"><h4>' + esc(title) + "</h4>" + body + "</section>" : ""; }
  function lkList(items) {
    if (!items.length) return "";
    return '<ul class="lkul">' + items.map(function (x) {
      return "<li>" + lkA(x.k, esc(x.name), x.code ? "mono" : "") + (x.where ? ' <span class="muted small">' + esc(x.where) + "</span>" : "") +
        (x.line ? ' <span class="lkln">' + esc(x.line) + "</span>" : "") + "</li>";
    }).join("") + "</ul>";
  }
  function symItems(arr) {
    return (arr || []).map(function (x) {
      var t = D.symbols[x[0]];
      return t ? { k: "s:" + x[0], name: t.q, where: base(D.files[t.f].path) + (x[1] > 1 ? ", " + x[1] + " calls" : ""), code: 1 } : null;
    }).filter(Boolean);
  }
  function eqChips(labels) {
    labels = (labels || []).filter(function (x, i, a) { return a.indexOf(x) === i && D.math[x]; });
    if (!labels.length) return "";
    return '<p class="lkchips">' + labels.map(function (l) { return lkA("eq:" + l, esc(lkName("eq:" + l)), "chip"); }).join(" ") + "</p>";
  }
  // a stretch of a file as code, with its notes beside it
  function occOf(f) {
    if (!f._occ) { f._occ = {}; (f.occ || []).forEach(function (o) { (f._occ[o[0]] = f._occ[o[0]] || []).push(o); }); }
    return f._occ;
  }
  function lkCode(f, a, b, opts) {
    opts = opts || {};
    if (f.text == null) {
      if (f._c && D._chunked && !CHUNK_ERR[f._c]) return '<p class="muted small">Loading file...</p>';
      return '<p class="muted small">The text of this file was not available at build time.</p>';
    }
    var lines = f.text.split("\n");
    if (lines.length > 1 && lines[lines.length - 1] === "") lines.pop();
    a = Math.max(1, a); b = Math.min(lines.length, Math.max(a, b));
    var cap = opts.cap || 200, end = Math.min(b, a + cap - 1);
    var lang = langOf(f.path), state = { block: 0 }, occ = occOf(f);
    for (var k = 0; k < a - 1; k++) lineHtml(lines[k], lang, null, state);
    var rows = [];
    for (k = a - 1; k < end; k++) {
      var ln = k + 1;
      rows.push('<tr data-n="' + ln + '"' + (opts.mark && ln >= opts.mark[0] && ln <= opts.mark[1] ? ' class="hl"' : "") + '><td class="n">' + ln + "</td><td>" +
        lineHtml(lines[k], lang, occ[ln], state, f) + "</td></tr>");
    }
    var notes = opts.notes === false ? [] : codeNotes(f, lines.length).filter(function (x) {
      return x.a <= end && x.b >= a && !(opts.skip && (x.href === opts.skip || (opts.skipText && x.p === opts.skipText)));
    });
    var more = end < b ? '<p class="muted small lkmore">The first ' + plural(end - a + 1, "line") + " of " + (b - a + 1) + ". " + lkA(opts.self || ("n:" + f.path + ":" + a), "Go to") + " shows them all.</p>" : "";
    return '<div class="lkcode' + (notes.length ? "" : " nonotes") + '" data-a="' + a + '"><div class="lkcs"><table class="code"><tbody>' + rows.join("") +
      '</tbody></table></div><div class="lkm">' + notes.map(function (x) {
        return '<div class="mn lkn" data-a="' + Math.max(x.a, a) + '">' + noteInner(x) + "</div>";
      }).join("") + "</div></div>" + more;
  }
  // the head of a lookup: its kind, its name and where it is
  function lkHead(k, name, where) {
    return '<div class="lkhd">' + tag(kindLabel(k), lkTagCls(k)) + '<h2 class="lkt">' + name + "</h2>" + (where ? '<span class="lkw">' + where + "</span>" : "") + "</div>";
  }
  function lkTagCls(k) {
    var c = lkKind(k);
    return c === "f" || c === "s" || c === "n" || c === "r" || c === "m" ? "code" : c === "l" || c === "L" ? "layer" : c === "eq" ? "eqk" : c === "g" ? "gk" : "";
  }
  function lkView(k) {
    var a = lkArg(k), h = "", x, f, s, side = "", main = "";
    switch (lkKind(k)) {
      case "s":
        s = D.symbols[a]; f = D.files[s.f];
        var lines = f.text == null ? [] : f.text.split("\n");
        h = lkHead(k, esc(s.q), lkA("f:" + f.path, esc(f.path)) + ", lines " + s.l + "&ndash;" + s.e + (s.d ? "" : " (declaration)"));
        side = '<pre class="sig">' + esc(signature(s, lines)) + "</pre>" + (s.p ? '<p class="lkp">' + rich(s.p, s.gl && s.gl.plain) + staleTag(s) + "</p>" : "") +
          eqChips(s.m) + lkSec("Called by", lkList(symItems(s.cr))) + lkSec("Calls", lkList(symItems(s.ce)));
        main = lkCode(f, s.l, Math.max(s.l, s.e), { skip: "#s/" + a, skipText: s.p, self: k });
        return h + lkTwo(side, main);
      case "f":
        f = FILES[a];
        h = lkHead(k, esc(f.path), f.concept && D.concepts[f.concept] ? "in " + lkA("c:" + f.concept, esc(D.concepts[f.concept].title)) : "");
        var defs = (SYMS_BY_FILE[f.i] || []).filter(function (y) { return y.o || y.p; }).map(function (y) {
          return { k: "s:" + y.id, name: y.q, where: kindName(y).toLowerCase() + ", line " + y.l, code: 1 };
        });
        var fl = (f.math || []).slice();
        (SYMS_BY_FILE[f.i] || []).forEach(function (y) { (y.m || []).forEach(function (l) { fl.push(l); }); });
        side = (f.plain ? '<p class="lkp">' + rich(f.plain, f.gl && f.gl.plain) + staleTag(f) + "</p>" : '<p class="muted">No written summary for this file.</p>') +
          (f.layer && D.layers[f.layer] ? '<p class="small">Layer: ' + lkA("l:" + f.layer, esc(D.layers[f.layer].title)) + "</p>" : "") + eqChips(fl);
        return h + lkTwo(side, lkSec("Defined here (" + defs.length + ")", lkList(defs)) || '<p class="muted small">No documented definitions.</p>');
      case "c":
        x = D.concepts[a];
        var par = conceptPath(a).slice(0, -1);
        h = lkHead(k, esc(x.title), par.length ? "part of " + par.map(function (p) { return lkA("c:" + p, esc(D.concepts[p].title)); }).join(" &rsaquo; ") : "");
        side = '<p class="lkp">' + rich(x.plain, x.gl && x.gl.plain) + "</p>" + eqChips(x.math);
        var fin = D.flows.filter(function (y) { return y.to === a; }), fout = D.flows.filter(function (y) { return y.from === a; });
        var flows = fin.map(function (y) { return "<li>in from " + lkA("c:" + y.from, esc(D.concepts[y.from].title)) + ': <span class="flowlab">' + rich(y.label, y.gl && y.gl.label) + "</span></li>"; })
          .concat(fout.map(function (y) { return "<li>out to " + lkA("c:" + y.to, esc(D.concepts[y.to].title)) + ': <span class="flowlab">' + rich(y.label, y.gl && y.gl.label) + "</span></li>"; }));
        main = lkSec("Parts (" + x.children.length + ")", lkList(x.children.map(function (c) { return { k: "c:" + c, name: D.concepts[c].title, where: firstLine(D.concepts[c].plain) }; }))) +
          lkSec("Files (" + x.members.length + ")", lkList(x.members.filter(function (p) { return FILES[p]; }).map(function (p) { return { k: "f:" + p, name: p, where: firstLine(FILES[p].plain), code: 1 }; }))) +
          lkSec("What goes in and out", flows.length ? '<ul class="lkul">' + flows.join("") + "</ul>" : "");
        return h + lkTwo(side, main || '<p class="muted small">Nothing below this level.</p>');
      case "l":
        x = D.layers[a];
        h = lkHead(k, esc(x.title), "");
        side = '<p class="lkp">' + rich(x.plain, x.gl && x.gl.plain) + "</p>";
        main = lkSec("Files (" + x.members.length + ")", lkList(x.members.filter(function (p) { return FILES[p]; }).map(function (p) { return { k: "f:" + p, name: p, where: firstLine(FILES[p].plain), code: 1 }; })));
        return h + lkTwo(side, main || '<p class="muted small">No files.</p>');
      case "x":
        return archCellLookup(k, a);
      case "d":
        var pre = a ? a.replace(/\/$/, "") + "/" : "";
        var fs = D.files.filter(function (y) { return y.path.indexOf(pre) === 0; });
        return lkHead(k, esc(pre), plural(fs.length, "file")) + lkList(fs.map(function (y) { return { k: "f:" + y.path, name: y.path, where: firstLine(y.plain), code: 1 }; }));
      case "eq":
        var e = D.math[a];
        h = lkHead(k, esc(lkName(k)), (e.number && e.kind === "equation" ? "(" + esc(e.number) + ") " : "") + esc(e.section || "") + (D.pdf && e.kind ? " &middot; " + pdfLink(e) : ""));
        var terms = Object.keys(D.glossary || {}).filter(function (id) { return D.glossary[id].m === a || D.glossary[id].m === e.target; });
        var syms = [];
        D.files.forEach(function (y) { (y.sm || []).forEach(function (m, i) { if (m.m === a || m.m === e.target) syms.push({ f: y, m: m, i: i }); }); });
        var seen = {};
        syms = syms.filter(function (y) { var key = y.m.tex + "|" + y.m.i; if (seen[key]) return false; seen[key] = 1; return true; });
        side = revPanelHtml("#eq/" + a, "eq:" + a) + (e.kind === "equation" ? eqBody(e, a) : '<p class="lkp">A section of the notes.</p>') +
          lkSec("Meaning", (terms.length ? '<ul class="lkul">' + terms.map(function (id) { return "<li>" + lkA("g:" + id, esc(D.glossary[id].t)) + ": " + esc(D.glossary[id].p) + "</li>"; }).join("") + "</ul>" : "") +
            (syms.length ? '<table class="lksym">' + syms.slice(0, 24).map(function (y) {
              return "<tr><td>" + mathHtml(y.m.tex) + '</td><td><code>' + esc(y.m.i) + '</code></td><td class="muted">' + esc(y.m.mean) + "</td></tr>";
            }).join("") + "</table>" : "") || (e.kind === "equation" ? "" : ""));
        var impl = eqImpl(a);
        main = lkSec("Implementing code (" + impl.length + ")", impl.length ? lkList(impl.map(function (y) {
          if (y.line) { var p = lkSplit(lkArg(y.k), ":"), t = (FILES[p[0]].text || "").split("\n")[p[1] - 1] || ""; return { k: y.k, name: y.name, line: t.trim(), code: 1 }; }
          return { k: y.k, name: y.name, where: y.where, code: 1 };
        })) : '<p class="muted small">No code cites this label.</p>');
        return h + lkTwo(side, main);
      case "g":
        x = glossTerm(a);
        h = lkHead(k, esc(x.t), x.a && x.a.length ? "also: " + esc(x.a.join(", ")) : "");
        side = '<p class="lkp">' + esc(x.p) + "</p>" + (x.h ? '<p class="small">In the code: ' + lkA(hrefKey(x.h) || "top", '<code>' + esc(x.s) + "</code>") + "</p>" : "");
        main = x.m && D.math[x.m] && D.math[x.m].kind === "equation" ? lkSec("Equation", '<div class="lkeq">' + lkA("eq:" + x.m, esc(lkName("eq:" + x.m))) + eqBody(D.math[x.m], x.m) + "</div>") :
          (x.m && D.math[x.m] ? lkSec("In the notes", "<p>" + lkA("eq:" + x.m, esc(lkName("eq:" + x.m))) + "</p>") : "");
        return h + lkTwo(side, main);
      case "m":
        x = lkSplit(a, "#"); f = FILES[x[0]]; var sm = (f && f.sm || [])[x[1]];
        if (!sm) {
          if (f && f._c && CHUNK_ERR[f._c]) return lkHead(k, esc(a), "") + '<p class="muted">Could not load file chunk (<code>' + esc(f._c) + "</code>).</p>";
          return lkHead(k, esc(a), "") + '<p class="muted">Loading...</p>';
        }
        h = lkHead(k, '<code>' + esc(sm.i) + "</code>", "in " + lkA("f:" + f.path, esc(f.path)));
        side = '<p class="lkp lkbig">' + mathHtml(sm.tex) + (sm.mean ? ' <span class="muted">' + esc(sm.mean) + "</span>" : "") + "</p>" +
          (sm.m && D.math[sm.m] ? '<p class="small">Defined in ' + lkA("eq:" + sm.m, esc(lkName("eq:" + sm.m))) + "</p>" : "");
        main = sm.m && D.math[sm.m] && D.math[sm.m].kind === "equation" ? lkSec("Equation", eqBody(D.math[sm.m], sm.m)) : "";
        return h + lkTwo(side, main);
      case "r":
        x = lkSplit(a, "#"); f = FILES[x[0]]; var g = (f && f.regions || [])[x[1]];
        if (!g) {
          if (f && f._c && CHUNK_ERR[f._c]) return lkHead(k, esc(a), "") + '<p class="muted">Could not load file chunk (<code>' + esc(f._c) + "</code>).</p>";
          return lkHead(k, esc(a), "") + '<p class="muted">Loading...</p>';
        }
        h = lkHead(k, g.t ? rich(g.t, g.gl && g.gl.title) : "Lines " + g.a + "&ndash;" + g.b, lkA("f:" + f.path, esc(f.path)) + ", lines " + g.a + "&ndash;" + g.b);
        side = revPanelHtml("#code/" + f.path + ":" + g.a, "region:" + f.path + ":" + g.a + "-" + g.b) + (g.p ? '<p class="lkp">' + rich(g.p, g.gl && g.gl.plain) + staleTag(g) + "</p>" : "") + eqChips(g.m);
        return h + lkTwo(side, lkCode(f, g.a, g.b, { self: k, notes: false }));
      case "n":
        x = lkSplit(a, ":"); f = FILES[x[0]];
        h = lkHead(k, esc(base(f.path)) + ":" + x[1], lkA("f:" + f.path, esc(f.path)));
        var ni = null, best = null;
        (f.regions || []).forEach(function (y, i) { if (y.k !== "skip" && y.a <= x[1] && y.b >= x[1] && (best == null || y.b - y.a < best)) { best = y.b - y.a; ni = i; } });
        side = revPanelHtml("#code/" + f.path + ":" + x[1], "file:" + f.path + ":" + x[1]) + (ni != null ? '<p class="small">In ' + lkA("r:" + f.path + "#" + ni, esc(flat(f.regions[ni].t) || "a region")) + "</p>" + (f.regions[ni].p ? '<p class="lkp">' + rich(f.regions[ni].p) + "</p>" : "") : "");
        return h + lkTwo(side, lkCode(f, x[1] - 4, x[1] + 6, { mark: [x[1], x[1]], self: k }));
      case "top":
        return lkHead(k, esc(D.project.title), "") + lkTwo('<p class="lkp">' + rich(D.project.plain, D.project_gl && D.project_gl.plain) + "</p>",
          lkSec("Stages", lkList(D.roots.map(function (c) { return { k: "c:" + c, name: D.concepts[c].title, where: firstLine(D.concepts[c].plain) }; }))));
      case "L":
        return lkHead(k, "Architecture", plural(D.layer_breaks.length, "layer break")) + lkList(D.layer_order.map(function (id) { return { k: "l:" + id, name: D.layers[id].title, where: firstLine(D.layers[id].plain) }; }));
      case "help":
        return '<div class="lkhelp">' + helpPanel() + "</div>";
    }
    return '<p class="muted">Nothing to show.</p>';
  }
  function lkTwo(side, main) {
    if (!main) return '<div class="lkg one"><div class="lkc">' + side + "</div></div>";
    if (!side) return '<div class="lkg one"><div class="lkc">' + main + "</div></div>";
    return '<div class="lkg"><div class="lkc lkside">' + side + '</div><div class="lkc lkmain">' + main + "</div></div>";
  }
  // the equation of a label as an image sized from its TeX size, or its source
  function eqBody(e, label) {
    if (e.img) return eqImg(e, label);
    return '<pre class="eqsrc" title="This equation did not render; its LaTeX source is shown">' + esc(e.tex || "") + "</pre>";
  }

  function lkTrail() {
    var r = LK.i;
    while (r > 0 && !LK.st[r].r) r--;
    var from = Math.max(r, LK.i - 5), parts = [];
    if (from > r) parts.push('<span class="lkmuted">' + plural(from - r, "earlier") + "</span>");
    for (var j = from; j <= LK.i; j++) {
      var nm = esc(lkName(LK.st[j].k));
      parts.push(j === LK.i ? '<span class="lkcur">' + nm + "</span>" : '<button type="button" class="lktb" data-lkb="at" data-i="' + j + '">' + nm + "</button>");
    }
    return parts.join('<span class="sep">&rsaquo;</span>');
  }
  function lkRender() {
    var p = $("lookup");
    if (!p) return;
    var cur = lkCur();
    if (LK.open && (!cur || !lkValid(cur))) { LK.open = false; }
    p.hidden = !LK.open;
    if (document.body && document.body.classList) document.body.classList.toggle("lkopen", LK.open);
    if (!LK.open) { p.innerHTML = ""; return; }
    var lkh = lkHeight();
    p.style.height = lkh + "px";
    if (document.documentElement && document.documentElement.style) document.documentElement.style.setProperty("--lk-h", lkh + "px");
    var pin = LK.pin && lkValid(LK.pin) && LK.pin !== cur ? LK.pin : null;
    var go = keyHref(cur);
    var bar = '<div class="lkgrip" data-lkgrip="1" title="Drag to resize" aria-hidden="true"></div>' +
      '<div class="lkbar"><span class="lkname">Lookup</span>' +
      '<button type="button" class="ib" data-lkb="back" aria-label="Back" title="Back"' + (LK.i > 0 ? "" : " disabled") + ">&lsaquo;</button>" +
      '<button type="button" class="ib" data-lkb="fwd" aria-label="Forward" title="Forward"' + (LK.i < LK.st.length - 1 ? "" : " disabled") + ">&rsaquo;</button>" +
      '<nav class="lktrail" aria-label="Lookup trail">' + lkTrail() + "</nav>" +
      '<button type="button" data-lkb="pin" aria-pressed="' + (LK.pin === cur ? "true" : "false") + '" title="Keep this lookup in view while others open">' + (LK.pin === cur ? "Pinned" : "Pin") + "</button>" +
      (go ? '<button type="button" data-lkb="go" title="Go to this place (' + MOD + '-click on a link does the same)">Go to</button>' : "") +
      '<button type="button" class="ib" data-lkb="close" aria-label="Close the lookup pane" title="Close (Esc, or L)">&times;</button></div>';
    var body = '<div class="lkbody' + (pin ? " pinned" : "") + '">' +
      (pin ? '<div class="lkcol lkpinned"><div class="lkpinbar"><span>Pinned</span><button type="button" data-lkb="unpin">Unpin</button>' +
        (keyHref(pin) ? '<button type="button" data-lkb="gopin">Go to</button>' : "") + '</div><div class="lk">' + lkView(pin) + "</div></div>" : "") +
      '<div class="lkcol lkmaincol"><div class="lk" data-k="' + esc(cur) + '">' + lkView(cur) + "</div></div></div>";
    p.innerHTML = bar + body;
    paint(p);
    Array.prototype.forEach.call(p.querySelectorAll(".lk[data-k] .lkhd"), function (x) { setHue(x, hueOf(lkCur())); });
    lkPlace(p);
    eqFit(p);
  }
  function lkHeight() {
    var H = window.innerHeight || 900;
    return Math.round(Math.max(LK_MIN_H, Math.min(LK.h, H * 0.7)));
  }
  // the notes beside a stretch of code in a lookup, each at the height of its first line
  function lkPlace(root) {
    if (!root.querySelectorAll) return;
    Array.prototype.forEach.call(root.querySelectorAll(".lkcode"), function (c) {
      var t = c.querySelector("table.code"), r = t && t.querySelector("tr");
      if (!r || !r.offsetHeight) return;
      var h = r.offsetHeight, a0 = +c.getAttribute("data-a"), bottom = 0;
      Array.prototype.forEach.call(c.querySelectorAll(".lkn"), function (el) {
        var top = Math.max(t.offsetTop + (+el.getAttribute("data-a") - a0) * h, bottom + 6);
        el.style.top = top + "px";
        bottom = top + el.offsetHeight;
      });
      var m = c.querySelector(".lkm");
      if (m) m.style.minHeight = (bottom + 8) + "px";
    });
  }
  function lkShow(open) {
    var was = LK.open;
    LK.open = open && !!lkCur();
    lkRender();
    lkSave();
    if (was !== LK.open) lkRelayout();
  }
  function lkOpen(k, inside) {
    if (!k || !lkValid(k)) return;
    tipHide();
    var cur = lkCur();
    if (cur !== k) {
      LK.st = LK.st.slice(0, LK.i + 1);
      LK.st.push({ k: k, r: !inside || !LK.open });
      if (LK.st.length > LK_MAX) LK.st = LK.st.slice(LK.st.length - LK_MAX);
      LK.i = LK.st.length - 1;
    }
    logEv("lookup", lkTid(k), { from: inside ? "lookup" : "page" });
    var body = LK.open && $("lookup").querySelector ? $("lookup").querySelector(".lkmaincol") : null;
    var lkNeed = chunkListForLookup(k);
    if (lkNeed.length) {
      loadChunks(lkNeed, function () {
        if (!LK.open) return;
        var more = chunkListForLookup(lkCur());
        if (more.length) loadChunks(more, function () { if (LK.open) lkRender(); });
        else lkRender();
      });
    }
    lkShow(true);
    if (body) { var nb = $("lookup").querySelector(".lkmaincol"); if (nb) nb.scrollTop = 0; }
  }
  function lkTid(k) {
    var a = lkArg(k);
    switch (lkKind(k)) {
      case "eq": return "eq:" + a;
      case "g": return "glossary:" + a;
      case "help": return "help";
      case "d": return "folder:" + a;
      case "m": return "symbol-math:" + a;
      default: return tid(keyHref(k) || "#");
    }
  }
  function lkStep(d) {
    var j = LK.i + d;
    if (j < 0 || j >= LK.st.length) return;
    LK.i = j;
    lkRender();
    lkSave();
  }
  function lkGo(k) {
    var h = k && keyHref(k);
    if (!h) return;
    logEv("lookup-go", lkTid(k));
    go(h);
  }
  function lkToggle() {
    if (LK.open) { lkShow(false); return; }
    var cur = lkCur();
    if (!cur) { lkOpen(routeKey(), false); return; }
    var lkNeed = chunkListForLookup(cur);
    if (lkNeed.length) {
      loadChunks(lkNeed, function () { if (LK.open) lkRender(); });
    }
    lkShow(true);
  }
  // the middle and the canvas get the room the pane leaves
  function lkRelayout() {
    if (CV) cvResize(); else if (DG && !DG.cv) setupDiagram(DG.view); else if (CODE) { placeNotes(); syncMargin(); }
  }
  function lkButton(b) {
    var w = b.getAttribute("data-lkb");
    if (w === "back") lkStep(-1);
    else if (w === "fwd") lkStep(1);
    else if (w === "at") { LK.i = +b.getAttribute("data-i"); lkRender(); lkSave(); }
    else if (w === "close") lkShow(false);
    else if (w === "go") lkGo(lkCur());
    else if (w === "gopin") lkGo(LK.pin);
    else if (w === "pin") { LK.pin = LK.pin === lkCur() ? null : lkCur(); logEv("pin", lkTid(lkCur()), { on: !!LK.pin }); lkRender(); lkSave(); }
    else if (w === "unpin") { LK.pin = null; lkRender(); lkSave(); }
  }
  // the element of a link that opens a lookup, and its item; links that move around the page itself
  // (the outline, the breadcrumb, the search, the diagram, tiles, tool bars) keep navigating
  var LK_SCOPE = "#panel, #lookup .lk, .lede, .mn, table.code, .ends, p.empty, .lkp, #tip";
  function lkTarget(t) {
    if (!t || !t.closest) return null;
    var a = t.closest("[data-lk], a[data-eq], a[href]");
    if (!a || !a.closest(LK_SCOPE) || a.closest(".lkbar, .codebar, .cvtools, .dtools, svg, .acts")) return null;
    if (a.getAttribute("target") === "_blank") return null;
    if (a.closest("td.n") && CODE && CODE.f) {
      var gh = a.getAttribute("href") || "";
      var gm = /^#code\/(.+?):(\d+)$/.exec(gh);
      if (gm) {
        var gp = gm[1];
        try { gp = decodeURIComponent(gp); } catch (e) { /* keep */ }
        if (gp === CODE.f.path || gm[1] === CODE.f.path) return null;
      }
    }
    var k = a.getAttribute("data-lk");
    if (!k && a.hasAttribute("data-eq")) k = "eq:" + a.getAttribute("data-eq");
    if (!k) { var h = a.getAttribute("href"); if (!h || h === "#") return null; k = hrefKey(h); }
    return k && lkValid(k) ? { el: a, k: k } : null;
  }
  // the preview card: name, a one-line explanation, an equation or a signature
  function lkCard(k, el) {
    var a = lkArg(k), line = "", extra = "", x;
    // an identifier that is also a math symbol of the notes shows the symbol first
    var smi = el && el.getAttribute ? el.getAttribute("data-sm") : null, cf = CODE && CODE.f;
    if (smi != null && cf && cf.sm && cf.sm[+smi]) {
      var m0 = cf.sm[+smi];
      extra += '<div class="pcm">' + mathHtml(m0.tex) + (m0.mean ? ' <span class="muted">' + esc(m0.mean) + "</span>" : "") + "</div>";
    }
    switch (lkKind(k)) {
      case "s": x = D.symbols[a]; var f = D.files[x.f]; extra += '<pre class="pcsig">' + esc(signature(x, (f.text || "").split("\n"))) + "</pre>"; line = firstLine(x.p) || base(f.path) + ":" + x.l; break;
      case "f": line = firstLine(FILES[a].plain) || a; break;
      case "c": line = firstLine(D.concepts[a].plain); break;
      case "l": line = firstLine(D.layers[a].plain); break;
      case "d": line = plural(D.files.filter(function (y) { return y.path.indexOf(a.replace(/\/$/, "") + "/") === 0; }).length, "file"); break;
      case "eq": x = D.math[a]; if (x.img) extra = '<div class="pceq">' + eqImg(x, a) + "</div>"; line = x.section || ""; break;
      case "g": x = glossTerm(a); line = x.p; if (x.m && D.math[x.m] && D.math[x.m].img) extra = '<div class="pceq">' + eqImg(D.math[x.m], x.m) + "</div>"; break;
      case "m": x = lkSplit(a, "#"); var sm = FILES[x[0]].sm[x[1]]; extra = '<div class="pcm">' + mathHtml(sm.tex) + (sm.mean ? ' <span class="muted">' + esc(sm.mean) + "</span>" : "") + "</div>";
        line = sm.m && D.math[sm.m] ? "Defined in " + lkName("eq:" + sm.m) + "." : ""; break;
      case "r": x = lkSplit(a, "#"); var g = FILES[x[0]].regions[x[1]]; line = firstLine(g.p) || base(x[0]) + ", lines " + g.a + "-" + g.b; break;
      case "n": x = lkSplit(a, ":"); line = ((FILES[x[0]].text || "").split("\n")[x[1] - 1] || "").trim(); extra = line ? '<pre class="pcsig">' + esc(line) + "</pre>" : ""; line = ""; break;
      case "top": line = firstLine(D.project.plain); break;
    }
    var lineH = line ? '<div class="pcl">' + esc(line) + "</div>" : "";
    var body = lkKind(k) === "g" ? lineH + extra : extra + lineH;
    return '<div class="pck">' + esc(kindLabel(k)) + '</div><div class="tt">' + esc(lkName(k)) + "</div>" + body +
      '<div class="pch">Click to look up' + (keyHref(k) ? ", " + MOD + "-click to go there" : "") + "</div>";
  }
  var LKH = { t: null, el: null };
  function lkHoverStart(lt) {
    if (LKH.hide) { clearTimeout(LKH.hide); LKH.hide = null; }
    if (LKH.el === lt.el) return;
    lkHoverEnd();
    LKH.el = lt.el;
    // the browser's own title tooltip would repeat the card
    if (lt.el.hasAttribute("title")) { lt.el.setAttribute("data-title", lt.el.getAttribute("title")); lt.el.removeAttribute("title"); }
    LKH.t = setTimeout(function () {
      LKH.t = null;
      if (LKH.el !== lt.el) return;
      var t = $("tip");
      t.className = "pc";
      t.innerHTML = lkCard(lt.k, lt.el);
      t.hidden = false;
      eqFit(t);
      var r = lt.el.getBoundingClientRect(), W = window.innerWidth || 1200, H = window.innerHeight || 800;
      var w = t.offsetWidth || 320, hh = t.offsetHeight || 80;
      var left = Math.max(8, Math.min(r.left, W - w - 8)), top = r.bottom + 8;
      if (top + hh > H - 8) top = Math.max(8, r.top - hh - 8);
      t.style.left = Math.round(left) + "px";
      t.style.top = Math.round(top) + "px";
      logEv("preview", lkTid(lt.k));
    }, 300);
  }
  // the card goes after a short grace, so a pointer that only crosses an edge does not make it flicker
  function lkHoverSoon() {
    if (LKH.hide) clearTimeout(LKH.hide);
    LKH.hide = setTimeout(function () { LKH.hide = null; lkHoverEnd(); }, 160);
  }
  function lkHoverEnd() {
    if (LKH.hide) { clearTimeout(LKH.hide); LKH.hide = null; }
    if (LKH.t) clearTimeout(LKH.t);
    LKH.t = null;
    if (LKH.el) { var t = $("tip"); if (t && t.className === "pc") { t.hidden = true; t.className = ""; } }
    LKH.el = null;
  }
  function lkInit() {
    var p = $("lookup");
    if (!p || !p.addEventListener) return;
    p.addEventListener("mousedown", function (e) {
      if (!e.target.closest || !e.target.closest("[data-lkgrip]")) return;
      e.preventDefault();
      var y0 = e.clientY, h0 = lkHeight();
      document.body.classList.add("lkdrag");
      function mv(ev) {
        LK.h = Math.max(LK_MIN_H, Math.min((window.innerHeight || 900) * 0.7, h0 + y0 - ev.clientY));
        var rh = Math.round(LK.h);
        p.style.height = rh + "px";
        if (document.documentElement && document.documentElement.style) document.documentElement.style.setProperty("--lk-h", rh + "px");
      }
      function up() {
        window.removeEventListener("mousemove", mv);
        window.removeEventListener("mouseup", up);
        document.body.classList.remove("lkdrag");
        lkSave();
        lkPlace(p);
        lkRelayout();
        logEv("lookup-resize", "", { h: Math.round(LK.h) });
      }
      window.addEventListener("mousemove", mv);
      window.addEventListener("mouseup", up);
    });
    lkRender();
  }

  // ------------------------------------------------------------------ on-demand chunks (--dir builds)
  var CHUNK_WAIT = {};
  var CHUNK_DONE = {};
  var CHUNK_ERR = {};
  var RENDER_GEN = 0;
  // ------------------------------------------------------------------ review notes & flags, stats, docs
  var REV_STATUSES = [
    ["reviewed", "Reviewed"],
    ["question", "Question"],
    ["suspect", "Suspect"],
    ["follow_up", "Follow-up"]
  ];
  var REV_KEY = "reviews:" + (D.project.title || "project");
  var REV = { byId: {}, oFilter: "all", qFilter: "all", qSort: "recent", qSearch: "", editingTarget: null, popEl: null };
  function revUuid() {
    if (typeof crypto !== "undefined" && crypto.randomUUID) return crypto.randomUUID();
    return "rv-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 10);
  }
  function revTargetHash(target) {
    if (!target) return "";
    if (target.indexOf("file:") === 0) {
      var p = target.slice(5).split(":")[0];
      return (FILES[p] && FILES[p].hash) || "";
    }
    if (target.indexOf("region:") === 0) {
      var rp = target.slice(7).split(":")[0];
      return (FILES[rp] && FILES[rp].hash) || "";
    }
    if (target.indexOf("doc:") === 0) {
      var d = DOCS_BY_PATH[target.slice(4)];
      return (d && d.sha256) || "";
    }
    return "";
  }
  function revTargetHref(target, rec) {
    if (rec && rec.reanchored_to && rec.reanchored_to.path && rec.reanchored_to.start_line) {
      return "#code/" + rec.reanchored_to.path + ":" + rec.reanchored_to.start_line;
    }
    if (!target || target === "top") return "#";
    if (target.indexOf("concept:") === 0) return "#c/" + target.slice(8);
    if (target.indexOf("layer:") === 0) return "#l/" + target.slice(6);
    if (target.indexOf("folder:") === 0) return "#d/" + target.slice(7);
    if (target.indexOf("file:") === 0) {
      var rest = target.slice(5);
      return rest.indexOf(":") > 0 ? "#code/" + rest : "#f/" + rest;
    }
    if (target.indexOf("region:") === 0) {
      var rrest = target.slice(7), ci = rrest.lastIndexOf(":");
      var fp0 = ci > 0 ? rrest.slice(0, ci) : rrest;
      var ln0 = ci > 0 ? parseInt(rrest.slice(ci + 1), 10) : 0;
      return ln0 ? ("#code/" + fp0 + ":" + ln0) : ("#f/" + fp0);
    }
    if (target.indexOf("doc:") === 0) return "#doc/" + target.slice(4);
    if (target.indexOf("eq:") === 0) return "#eq/" + target.slice(3);
    if (target.indexOf("symbol:") === 0) {
      var body = target.slice(7), at = body.lastIndexOf("@");
      var q = at > 0 ? body.slice(0, at) : body, fp = at > 0 ? body.slice(at + 1) : "";
      var ids = Object.keys(D.symbols);
      for (var i = 0; i < ids.length; i++) {
        var s = D.symbols[ids[i]];
        if (s.q === q && (!fp || (D.files[s.f] && D.files[s.f].path === fp))) return "#s/" + ids[i];
      }
      return fp ? "#f/" + fp : "#";
    }
    return "#";
  }
  function revIsStale(r) {
    if (!r) return false;
    if (r.stale) return true;
    if (!r.target_sha256) return false;
    var cur = revTargetHash(r.target);
    return !!(cur && cur !== r.target_sha256);
  }
  function revMergeList(list) {
    var changed = 0;
    (list || []).forEach(function (raw) {
      if (!raw || !raw.target) return;
      var id = String(raw.id || revUuid());
      var ts = String(raw.updated_at || raw.created_at || new Date().toISOString());
      var prev = REV.byId[id];
      if (prev && String(prev.updated_at || "") > ts) return;
      REV.byId[id] = {
        id: id,
        target: String(raw.target),
        reviewer: String(raw.reviewer || "local"),
        status: raw.status || null,
        tags: Array.isArray(raw.tags) ? raw.tags.slice() : [],
        body: String(raw.body || ""),
        commit_sha: raw.commit_sha || D.project.commit || "",
        target_sha256: raw.target_sha256 || "",
        line_anchor: raw.line_anchor || null,
        reanchored_to: raw.reanchored_to || null,
        stale: !!raw.stale,
        created_at: String(raw.created_at || ts),
        updated_at: ts,
        deleted: raw.deleted ? 1 : 0
      };
      changed++;
    });
    if (changed) REV._cache = null;
    return changed;
  }
  function revInit() {
    revMergeList(D.reviews || []);
    revMergeList(load(REV_KEY, []));
  }
  function revAll(includeDeleted) {
    if (!includeDeleted && REV._cache) return REV._cache;
    var list = Object.keys(REV.byId).map(function (id) { return REV.byId[id]; }).filter(function (r) {
      return includeDeleted ? true : !r.deleted;
    }).sort(function (a, b) { return String(b.updated_at || "").localeCompare(String(a.updated_at || "")); });
    if (!includeDeleted) REV._cache = list;
    return list;
  }
  function revForTarget(target) {
    return revAll(false).filter(function (r) { return r.target === target; });
  }
  function revPrimary(target) {
    var list = revForTarget(target);
    return list.length ? list[0] : null;
  }
  function revPersist() {
    REV._cache = null;
    save(REV_KEY, revAll(true));
    revUpdateNavBadge();
    if (typeof window !== "undefined" && typeof window.__LANTERN_ASSIST_SYNC_REVIEWS__ === "function") {
      try { window.__LANTERN_ASSIST_SYNC_REVIEWS__(revAll(true)); } catch (e) { /* ignore */ }
    }
  }
  function revUpsert(target, patch) {
    var cur = revPrimary(target);
    var now = new Date().toISOString();
    var rec = cur ? Object.assign({}, cur) : {
      id: revUuid(), target: target, reviewer: "local", status: null, tags: [], body: "",
      commit_sha: D.project.commit || "", target_sha256: revTargetHash(target), line_anchor: null,
      created_at: now, updated_at: now, deleted: 0
    };
    if ("status" in patch) rec.status = patch.status || null;
    if ("body" in patch) rec.body = String(patch.body || "");
    if ("tags" in patch) rec.tags = patch.tags;
    if ("line_anchor" in patch && patch.line_anchor) rec.line_anchor = patch.line_anchor;
    rec.target_sha256 = revTargetHash(target) || rec.target_sha256 || "";
    rec.commit_sha = D.project.commit || rec.commit_sha || "";
    rec.stale = false;
    rec.updated_at = now;
    rec.deleted = (!rec.status && !rec.body.trim() && !(rec.tags && rec.tags.length)) ? 1 : 0;
    REV.byId[rec.id] = rec;
    revPersist();
    logEv("review", target, { status: rec.status || "none", has_note: !!rec.body.trim() });
    return rec;
  }
  function revRollupHtml(paths) {
    var seen = {}, total = 0, done = 0;
    (paths || []).forEach(function (p) {
      if (!p || seen[p]) return;
      seen[p] = true; total++;
      var r = revPrimary("file:" + p);
      if (r && r.status === "reviewed") done++;
    });
    if (!total || !done) return "";
    if (done === total) return '<span class="rv-rollup" title="All ' + plural(total, "file") + ' reviewed">&#10003;</span>';
    return '<span class="rv-rollup partial" title="' + done + " of " + plural(total, "file") + ' reviewed">' + done + "/" + total + "</span>";
  }
  var RV_NOTE_SVG = '<svg width="14" height="14" viewBox="0 0 16 16" aria-hidden="true"><path d="M3 2h10v8l-3 4H3V2z" fill="currentColor" fill-opacity=".18" stroke="currentColor" stroke-width="1.35" stroke-linejoin="round"/><path d="M10 10h3l-3 4v-4z" fill="currentColor" fill-opacity=".48"/><path d="M5.5 5.5h5M5.5 8h3.5" stroke="currentColor" stroke-width="1.2" stroke-linecap="round"/></svg>';
  function revConceptScope(cid) {
    var cids = {}, fpaths = {};
    function walk(id) {
      if (!id || cids[id] || !D.concepts[id]) return;
      cids[id] = true;
      var c = D.concepts[id];
      (c.members || []).forEach(function (p) { fpaths[p] = true; });
      (c.children || []).forEach(walk);
    }
    walk(cid);
    return { cids: cids, fpaths: fpaths };
  }
  function revHasContent(r) {
    return !!(r && (r.body || r.status || (r.tags && r.tags.length)));
  }
  function revHasPinNote(r) {
    // Sticky-note badges show written notes, tags, or open flags (not passive "reviewed" checkmarks)
    return !!(r && (r.body || (r.tags && r.tags.length) || (r.status && r.status !== "reviewed")));
  }
  function revTargetFilePath(t) {
    if (!t) return "";
    if (t.indexOf("file:") === 0) {
      var rest = t.slice(5), m = /^(.+?):\d+$/.exec(rest);
      return m ? m[1] : rest;
    }
    if (t.indexOf("region:") === 0) {
      var r = t.slice(7), ci = r.lastIndexOf(":");
      return ci > 0 ? r.slice(0, ci) : r;
    }
    if (t.indexOf("symbol:") === 0) {
      var s = t.slice(7), at = s.lastIndexOf("@");
      return at > 0 ? s.slice(at + 1) : "";
    }
    return "";
  }
  function revNestedNotesFor(target, pinOnly) {
    if (!target || isMetaTarget(target)) return [];
    var pred = pinOnly ? revHasPinNote : revHasContent;
    var all = revAll(false).filter(pred);
    if (!all.length) return [];
    if (target === "top") {
      return all.filter(function (x) { return x.target !== "top"; });
    }
    if (target.indexOf("concept:") === 0) {
      var cid = target.slice(8);
      if (SINGLE_ROOT && cid === SINGLE_ROOT) {
        return all.filter(function (x) { return x.target !== target && x.target !== "top"; });
      }
      var sc = revConceptScope(cid);
      return all.filter(function (x) {
        if (x.target === target) return false;
        if (x.target.indexOf("concept:") === 0) return !!sc.cids[x.target.slice(8)];
        var fp = revTargetFilePath(x.target);
        return !!(fp && sc.fpaths[fp]);
      });
    }
    if (target.indexOf("layer:") === 0) {
      var lid = target.slice(6), l = D.layers[lid];
      if (!l) return [];
      var lf = {};
      (l.members || []).forEach(function (p) { lf[p] = true; });
      return all.filter(function (x) {
        if (x.target === target) return false;
        var fp = revTargetFilePath(x.target);
        return !!(fp && lf[fp]);
      });
    }
    if (target.indexOf("folder:") === 0) {
      var dir = target.slice(7).replace(/\/$/, "");
      var dpfx = dir ? (dir + "/") : "";
      return all.filter(function (x) {
        if (x.target === target) return false;
        if (x.target.indexOf("folder:") === 0) {
          var subDir = x.target.slice(7).replace(/\/$/, "");
          return !!subDir && (!dpfx || subDir.indexOf(dpfx) === 0);
        }
        var fp = revTargetFilePath(x.target);
        return !!(fp && (!dpfx || fp.indexOf(dpfx) === 0));
      });
    }
    if (target.indexOf("file:") === 0) {
      var p = target.slice(5);
      if (!p || /:\d+$/.test(p)) return [];
      var lpfx = "file:" + p + ":", rpfx = "region:" + p + ":", spfx = "@" + p;
      return all.filter(function (x) {
        return x.target !== target && (x.target.indexOf(lpfx) === 0 || x.target.indexOf(rpfx) === 0 ||
          (x.target.indexOf("symbol:") === 0 && x.target.slice(-spfx.length) === spfx));
      });
    }
    return [];
  }
  function revNodeNoteInfo(href) {
    if (!href || href.charAt(0) !== "#") return null;
    var target = tid(href);
    if (!target || isMetaTarget(target) || target === "top") return null;
    var direct = revPrimary(target);
    var hasDirect = revHasPinNote(direct);
    var nested = revNestedNotesFor(target, true);
    var count = (hasDirect ? 1 : 0) + nested.length;
    if (!count) return null;
    var st = (hasDirect && direct.status) ? direct.status : "";
    if (!st) {
      for (var i = 0; i < nested.length; i++) {
        if (nested[i].status === "suspect" || nested[i].status === "question") { st = nested[i].status; break; }
      }
      if (!st && nested.length) st = nested[0].status || "";
    }
    var preview = (hasDirect && direct.body) ? firstLine(direct.body, 110)
      : (hasDirect && direct.status ? ("Status: " + direct.status.replace("_", " "))
        : (nested.length === 1 && nested[0].body ? firstLine(nested[0].body, 110)
          : plural(nested.length, "note") + " inside"));
    return { target: target, href: href, direct: hasDirect ? direct : null, nested: nested, count: count, status: st, preview: preview };
  }
  function revPinHtml(href, label) {
    var info = revNodeNoteInfo(href);
    if (!info) return "";
    var cls = "rv-pin" + (info.status ? " st-" + info.status : "") + (!info.direct ? " nested" : "");
    var tip = info.preview + " (click to open note)";
    return '<button type="button" class="' + cls + '" data-rvpin="' + esc(info.target) + '" data-rvpinhref="' + esc(href) +
      '" data-rvpinlbl="' + esc(label || info.target) + '" title="' + esc(tip) + '" aria-label="View note on ' + esc(label || info.target) + '">' +
      RV_NOTE_SVG + (info.count > 1 ? "<span>" + info.count + "</span>" : "") + "</button>";
  }
  function syncOneNodePin(n) {
    if (!n || !n.el || !n.el.querySelector) return;
    var old = n.el.querySelector(".rv-pin");
    if (old && old.parentNode) old.parentNode.removeChild(old);
    if (n.el.classList) n.el.classList.remove("has-pin");
    var href = (n.data && n.data.href) || n.href || "";
    if (!href || (n.data && n.data.esc)) return;
    var html = revPinHtml(href, (n.data && n.data.label) || "");
    if (!html) return;
    var tmp = document.createElement("span");
    tmp.innerHTML = html;
    if (tmp.firstChild) {
      n.el.appendChild(tmp.firstChild);
      if (n.el.classList) n.el.classList.add("has-pin");
    }
  }
  function syncDiagramPins() {
    if (DG && DG.nodes) DG.nodes.forEach(syncOneNodePin);
    if (CV && CV.nodes) CV.nodes.forEach(syncOneNodePin);
  }
  function syncTilePins() {
    var v = $("view");
    if (!v || !v.querySelectorAll) return;
    Array.prototype.forEach.call(v.querySelectorAll("a.tile[href]"), function (tile) {
      var old = tile.querySelector(".rv-pin");
      if (old && old.parentNode) old.parentNode.removeChild(old);
      if (tile.classList) tile.classList.remove("has-pin");
      var href = tile.getAttribute("href");
      var tn = tile.querySelector(".tn");
      var html = revPinHtml(href, (tn && tn.textContent) || "");
      if (!html) return;
      var tmp = document.createElement("span");
      tmp.innerHTML = html;
      if (tmp.firstChild) {
        tile.appendChild(tmp.firstChild);
        if (tile.classList) tile.classList.add("has-pin");
      }
    });
  }
  function revCfgNotesForRange(f, sym, a, b, isStart) {
    if (!f || !a) return [];
    var lo = Math.min(a, b || a), hi = Math.max(a, b || a);
    var fp = f.path, lpfx = "file:" + fp + ":", rpfx = "region:" + fp + ":";
    var symT = (isStart && sym) ? ("symbol:" + sym.q + "@" + fp) : "";
    return revAll(false).filter(function (r) {
      if (!revHasPinNote(r)) return false;
      if (symT && r.target === symT) return true;
      if (r.target.indexOf(lpfx) === 0) {
        var ln = parseInt(r.target.slice(lpfx.length), 10) || 0;
        return ln >= lo && ln <= hi;
      }
      if (r.target.indexOf(rpfx) === 0) {
        var m = /^(\d+)(?:-(\d+))?$/.exec(r.target.slice(rpfx.length));
        if (!m) return false;
        var ra = +m[1], rb = +(m[2] || m[1]);
        return ra <= hi && rb >= lo;
      }
      return false;
    });
  }
  function revTargetShortLabel(target) {
    if (!target) return "";
    if (target.indexOf("concept:") === 0) {
      var c = D.concepts[target.slice(8)];
      return c ? c.title : target.slice(8);
    }
    if (target.indexOf("layer:") === 0) {
      var l = D.layers[target.slice(6)];
      return l ? l.title : target.slice(6);
    }
    if (target.indexOf("folder:") === 0) return target.slice(7) || D.project.title;
    if (target.indexOf("file:") === 0) {
      var rest = target.slice(5), m = /^(.+?):(\d+)$/.exec(rest);
      return m ? (base(m[1]) + " L" + m[2]) : base(rest);
    }
    if (target.indexOf("region:") === 0) {
      var r = target.slice(7), ci = r.lastIndexOf(":");
      return ci > 0 ? (base(r.slice(0, ci)) + " L" + r.slice(ci + 1)) : base(r);
    }
    if (target.indexOf("symbol:") === 0) {
      var s = target.slice(7), at = s.lastIndexOf("@");
      return at > 0 ? shortName(s.slice(0, at)) : shortName(s);
    }
    return target;
  }
  function revPositionPop(pop, anchor) {
    if (!pop || !pop.style) return;
    var vw = window.innerWidth || 1200, vh = window.innerHeight || 800;
    var w = pop.offsetWidth || 380, h = pop.offsetHeight || 220;
    var ax = (anchor && anchor.x != null) ? anchor.x : 140;
    var ay = (anchor && anchor.y != null) ? anchor.y : 120;
    var x = Math.max(8, Math.min(ax, vw - w - 8));
    var y = ay;
    if (y + h > vh - 8 && ay - h - 28 >= 8) y = ay - h - 28;
    y = Math.max(8, Math.min(y, vh - h - 8));
    pop.style.left = Math.round(x) + "px";
    pop.style.top = Math.round(y) + "px";
  }
  function revSyncOutlineInPlace() {
    var o = $("outline");
    if (!o || !o.querySelectorAll) return;
    Array.prototype.forEach.call(o.querySelectorAll("li[data-rvt]"), function (li) {
      var t = li.getAttribute("data-rvt");
      var a = li.querySelector(":scope > a, :scope > details > summary > a");
      if (!a) return;
      var old = a.querySelector(".rv-dot");
      if (old && old.parentNode) old.parentNode.removeChild(old);
      var html = revDotHtml(t);
      if (html) {
        var tmp = document.createElement("span");
        tmp.innerHTML = html;
        if (tmp.firstChild) a.insertBefore(tmp.firstChild, a.firstChild);
      }
    });
    Array.prototype.forEach.call(o.querySelectorAll("details[data-c], details[data-l], details[data-d]"), function (det) {
      var sum = det.querySelector(":scope > summary");
      if (!sum) return;
      var files = [];
      if (det.hasAttribute("data-c")) files = conceptFiles(det.getAttribute("data-c"));
      else if (det.hasAttribute("data-l")) {
        var ly = D.layers[det.getAttribute("data-l")];
        files = (ly && ly.members) || [];
      } else if (det.hasAttribute("data-d")) {
        files = folderFiles(det.getAttribute("data-d")).map(function (x) { return x.path; });
      }
      var oldRu = sum.querySelector(".rv-rollup");
      if (oldRu && oldRu.parentNode) oldRu.parentNode.removeChild(oldRu);
      var ruHtml = revRollupHtml(files);
      if (ruHtml) {
        var tmpRu = document.createElement("span");
        tmpRu.innerHTML = ruHtml;
        var cnt = sum.querySelector(".count");
        if (tmpRu.firstChild) {
          if (cnt && cnt.parentNode === sum) sum.insertBefore(tmpRu.firstChild, cnt);
          else sum.appendChild(tmpRu.firstChild);
        }
      }
    });
    var prog = o.querySelector(".rv-oprogress");
    if (prog) {
      var c = revStatusCounts();
      prog.innerHTML = c.filesReviewed + " / " + plural(D.files.length, "file") + " reviewed" +
        ((c.question + c.suspect + c.follow_up) ? " &middot; " + (c.question + c.suspect + c.follow_up) + " flagged" : "");
    }
    if (REV.oFilter && REV.oFilter !== "all") applyOutlineRevFilter();
  }
  function revPanelTargetNow() {
    var r = parse(location.hash || "#");
    if (r.t === "code" || r.t === "raw") return "file:" + r.path;
    return tid(location.hash || "#");
  }
  function revRefreshAll() {
    revUpdateNavBadge();
    var r = parse(location.hash || "#");
    if (r.t === "reviews" || r.t === "stats" || r.t === "diff") {
      buildOutline();
      render();
      if (LK.open) lkRender();
      return;
    }
    var curT = revPanelTargetNow();
    revRenderSideChip(curT);
    var pnl = $("panel");
    if (pnl && !isMetaTarget(curT)) {
      var prevTop = pnl.scrollTop;
      var oldTop = pnl.querySelector(".rv-top");
      var fresh = revNoteCardHtml(curT);
      if (oldTop && oldTop.parentNode) {
        if (fresh) {
          var w = document.createElement("div");
          w.innerHTML = fresh;
          if (w.firstChild) oldTop.parentNode.replaceChild(w.firstChild, oldTop);
        } else {
          oldTop.parentNode.removeChild(oldTop);
        }
      } else if (fresh) {
        var w2 = document.createElement("div");
        w2.innerHTML = fresh;
        var acts = pnl.querySelector(":scope > .acts");
        if (w2.firstChild) {
          if (acts && acts.nextSibling) pnl.insertBefore(w2.firstChild, acts.nextSibling);
          else if (acts) pnl.appendChild(w2.firstChild);
          else pnl.insertBefore(w2.firstChild, pnl.firstChild);
        }
      }
      if (!REV.editingTarget) pnl.scrollTop = prevTop;
    }
    if (CODE && CODE.f) {
      renderCodeReviewRows(CODE.f);
      if (typeof FLOW_REDRAW === "function") FLOW_REDRAW();
    }
    syncDiagramPins();
    syncTilePins();
    revSyncOutlineInPlace();
    if (LK.open) lkRender();
  }
  function revClosePopover() {
    if (REV.popEl && REV.popEl.parentNode) REV.popEl.parentNode.removeChild(REV.popEl);
    REV.popEl = null;
    REV.popTarget = null;
  }
  function revOpenNoteView(target, label, anchor, opts) {
    opts = opts || {};
    if (REV.popEl && REV.popTarget === target && !opts.edit) { revClosePopover(); return; }
    revClosePopover();
    tipHide();
    if (!target || typeof document === "undefined" || !document.body) return;
    var r = revPrimary(target);
    var hasDirect = revHasPinNote(r);
    var nested = revNestedNotesFor(target, true);
    if (opts.extraNotes && opts.extraNotes.length) {
      var seenIds = {};
      if (r) seenIds[r.id] = true;
      nested.forEach(function (x) { seenIds[x.id] = true; });
      opts.extraNotes.forEach(function (x) { if (x && !seenIds[x.id]) { seenIds[x.id] = true; nested.push(x); } });
    }
    if (opts.edit || (!hasDirect && !nested.length)) {
      revOpenPopover(target, label, anchor, opts.lineAnchor || null);
      return;
    }
    var st = (hasDirect && r.status) ? r.status : "";
    var pop = document.createElement("div");
    pop.className = "rv-pop" + (st ? " st-" + st : "");
    var href = opts.href || revTargetHref(target, r);
    var curHref = location.hash || "#";
    var showGo = !!(href && href !== curHref);
    var h = '<div class="rv-pop-head"><span class="rv-pop-title">' + RV_NOTE_SVG + "<span>" + esc(label || revTargetShortLabel(target)) + "</span></span>" +
      '<span class="rv-pop-acts">' +
      (st ? '<span class="rv-pill on st-' + esc(st) + '">' + esc(st.replace("_", " ")) + "</span>" : "") +
      '<button type="button" class="rv-btn" data-rvpopedit="1">' + (hasDirect ? "Edit" : "+ Note") + "</button>" +
      (hasDirect ? '<button type="button" class="rv-btn warn" data-rvpopdel="' + esc(r.id) + '">Clear</button>' : "") +
      (showGo ? '<a class="rv-btn" href="' + esc(href) + '" data-rvpopgo="1">Open &rarr;</a>' : "") +
      '<button type="button" class="rv-pop-close" data-rvpopx="1" aria-label="Close note">&times;</button></span></div>';
    if (hasDirect) {
      if (r.body) h += '<p class="rv-pop-body">' + esc(r.body) + "</p>";
      else if (st) h += '<p class="small muted" style="margin:2px 0 6px">Marked as <b>' + esc(st.replace("_", " ")) + "</b> (no note text yet).</p>";
      if (r.tags && r.tags.length) h += '<div class="rv-tags" style="margin-bottom:6px">' + r.tags.map(function (tg) { return '<span class="rv-tag">' + esc(tg) + "</span>"; }).join("") + "</div>";
      if (r.updated_at) h += '<div class="small muted">' + esc(String(r.updated_at).slice(0, 10)) + (revIsStale(r) ? ' &middot; <span class="rv-stale">Changed since review</span>' : "") + "</div>";
    }
    if (nested.length) {
      h += '<div class="rv-pop-sub"><h4>Notes inside (' + nested.length + ")</h4>" + nested.slice(0, 12).map(function (x) {
        var nh = revTargetHref(x.target, x);
        var nlbl = revTargetShortLabel(x.target);
        var nst = x.status ? (' <span class="rv-tag">' + esc(x.status.replace("_", " ")) + "</span>") : "";
        return '<div class="rv-pop-subitem"><div class="rv-subhead"><a href="' + esc(nh) + '" data-rvpopgo="1"><b>' + esc(nlbl) + "</b></a>" + nst +
          '<button type="button" class="rv-btn" style="margin-left:auto" data-rvpopopen="' + esc(x.target) + '" data-rvpoplbl="' + esc(nlbl) + '">Edit</button>' +
          '<button type="button" class="rv-btn warn" data-rvpopdel="' + esc(x.id) + '">Clear</button></div>' +
          (x.body ? '<p class="rv-note-text">' + esc(firstLine(x.body, 140)) + "</p>" : "") + "</div>";
      }).join("") + (nested.length > 12 ? '<div class="small muted">+' + (nested.length - 12) + " more in Reviews</div>" : "") + "</div>";
    }
    pop.innerHTML = h;
    pop.addEventListener("click", function (e) {
      if (e.target.closest && e.target.closest("[data-rvpopx]")) { revClosePopover(); return; }
      if (e.target.closest && e.target.closest("[data-rvpopgo]")) { revClosePopover(); return; }
      var dlB = e.target.closest && e.target.closest("[data-rvpopdel]");
      if (dlB) {
        e.preventDefault();
        e.stopPropagation();
        var delId = dlB.getAttribute("data-rvpopdel");
        revDeleteById(delId);
        revClosePopover();
        revRefreshAll();
        var nextExtra = (opts.extraNotes || []).filter(function (x) { return x && x.id !== delId && !x.deleted && revHasPinNote(x); });
        var remDirect = revHasPinNote(revPrimary(target));
        var remNested = revNestedNotesFor(target, true);
        if (remDirect || remNested.length) {
          revOpenNoteView(target, label, anchor, Object.assign({}, opts, { extraNotes: nextExtra }));
        } else if (nextExtra.length) {
          var prom = nextExtra[0];
          revOpenNoteView(prom.target, revTargetShortLabel(prom.target), anchor, Object.assign({}, opts, { extraNotes: nextExtra.slice(1) }));
        }
        return;
      }
      if (e.target.closest && e.target.closest("[data-rvpopedit]")) {
        e.preventDefault();
        revOpenPopover(target, label, anchor, opts.lineAnchor || null);
      }
    });
    document.body.appendChild(pop);
    revPositionPop(pop, anchor);
    REV.popEl = pop;
    REV.popTarget = target;
  }
  function revLineAnchorFor(path, startLine, endLine) {
    var f = FILES[path];
    var lo = Math.max(1, parseInt(startLine, 10) || 1);
    var hi = Math.max(lo, parseInt(endLine, 10) || lo);
    var snippet = "";
    if (f && f.text != null) {
      snippet = f.text.split("\n").slice(lo - 1, hi).map(function (s) { return s.replace(/\s+$/, ""); }).join("\n");
    }
    return { path: path, start_line: lo, end_line: hi, snippet: snippet.slice(0, 400) };
  }
  function revOpenPopover(target, label, anchor, lineAnchor) {
    revClosePopover();
    tipHide();
    if (!target || typeof document === "undefined" || !document.body) return;
    var r = revPrimary(target);
    var curSt = r ? (r.status || "") : "";
    var pop = document.createElement("div");
    pop.className = "rv-pop";
    pop.innerHTML = '<div class="rv-pop-head"><span>Review: ' + esc(label || target) + '</span><button type="button" class="rv-pop-close" data-rvpopx="1">&times;</button></div>' +
      '<div class="rv-pills" style="margin-bottom:8px">' +
      REV_STATUSES.map(function (s) {
        return '<button type="button" class="rv-pill st-' + s[0] + (curSt === s[0] ? " on" : "") + '" data-rvpopst="' + s[0] + '">' + s[1] + "</button>";
      }).join("") + "</div>" +
      '<form class="rv-editor" data-rvpopform="1">' +
      '<textarea name="body" placeholder="Write your note on ' + esc(label || target) + '...">' + esc(r ? r.body : "") + "</textarea>" +
      '<input type="text" name="tags" placeholder="Tags (comma-separated)" value="' + esc(r && r.tags ? r.tags.join(", ") : "") + '">' +
      '<div class="rv-edrow"><button type="submit" class="rv-btn prim">Save</button><button type="button" class="rv-btn" data-rvpopx="1">Cancel</button>' +
      (r ? '<button type="button" class="rv-btn warn" data-rvpopdel="' + esc(r.id) + '">Clear</button>' : "") + "</div></form>";
    var chosenSt = curSt;
    pop.addEventListener("click", function (e) {
      var stB = e.target.closest && e.target.closest("[data-rvpopst]");
      if (stB) {
        var sv = stB.getAttribute("data-rvpopst");
        chosenSt = chosenSt === sv ? "" : sv;
        Array.prototype.forEach.call(pop.querySelectorAll("[data-rvpopst]"), function (b) {
          b.classList.toggle("on", b.getAttribute("data-rvpopst") === chosenSt);
        });
        return;
      }
      if (e.target.closest && e.target.closest("[data-rvpopx]")) { revClosePopover(); return; }
      var dlB = e.target.closest && e.target.closest("[data-rvpopdel]");
      if (dlB) { revDeleteById(dlB.getAttribute("data-rvpopdel")); revClosePopover(); revRefreshAll(); }
    });
    pop.querySelector("form").addEventListener("submit", function (e) {
      e.preventDefault();
      var bodyVal = (pop.querySelector('textarea[name="body"]') || {}).value || "";
      var tagsRaw = (pop.querySelector('input[name="tags"]') || {}).value || "";
      var tags = tagsRaw.split(",").map(function (z) { return z.trim(); }).filter(Boolean);
      var patch = { status: chosenSt || null, body: bodyVal.trim(), tags: tags };
      if (lineAnchor) patch.line_anchor = lineAnchor;
      revUpsert(target, patch);
      revClosePopover();
      revRefreshAll();
    });
    document.body.appendChild(pop);
    revPositionPop(pop, anchor);
    REV.popEl = pop;
    REV.popTarget = target;
    var ta = pop.querySelector("textarea");
    if (ta) ta.focus();
  }
  function renderCodeReviewRows(f) {
    var v = $("view");
    if (!f || !v || !v.querySelectorAll) return;
    Array.prototype.forEach.call(v.querySelectorAll("tr.rv-line-row"), function (tr) {
      if (tr.parentNode) tr.parentNode.removeChild(tr);
    });
    var prefixF = "file:" + f.path + ":";
    var prefixR = "region:" + f.path + ":";
    var matches = revAll(false).filter(function (r) {
      return r.target.indexOf(prefixF) === 0 || r.target.indexOf(prefixR) === 0 || (r.line_anchor && r.line_anchor.path === f.path);
    });
    matches.forEach(function (r) {
      var ln = 0;
      if (r.reanchored_to && r.reanchored_to.start_line) ln = r.reanchored_to.start_line;
      else if (r.line_anchor && r.line_anchor.start_line) ln = r.line_anchor.start_line;
      else if (r.target.indexOf(prefixF) === 0) ln = parseInt(r.target.slice(prefixF.length), 10) || 0;
      else if (r.target.indexOf(prefixR) === 0) ln = parseInt(r.target.slice(prefixR.length), 10) || 0;
      if (!ln) return;
      var anchorRow = document.getElementById("L" + ln);
      if (!anchorRow || !anchorRow.parentNode) return;
      var tr = document.createElement("tr");
      tr.className = "rv-line-row";
      var moved = r.reanchored_to && r.reanchored_to.from_line ? ('<span class="rv-moved">Moved L' + r.reanchored_to.from_line + " &rarr; L" + r.reanchored_to.start_line + "</span>") : "";
      tr.innerHTML = '<td colspan="2"><div class="rv-line-card"><div class="rv-line-head"><b>Your note (L' + ln + ")</b>" +
        (r.status ? '<span class="rv-pill on st-' + esc(r.status) + '">' + esc(r.status.replace("_", " ")) + "</span>" : "") +
        moved + (revIsStale(r) ? '<span class="rv-stale">Changed since review</span>' : "") +
        '<button type="button" class="rv-btn" style="margin-left:auto" data-rvpopopen="' + esc(r.target) + '" data-rvpoplbl="' + esc(f.path + ":" + ln) + '">Edit</button>' +
        '<button type="button" class="rv-btn warn" data-rvdel="' + esc(r.id) + '">Remove</button></div>' +
        (r.body ? '<p class="rv-note-text">' + esc(r.body) + "</p>" : "") +
        (r.tags && r.tags.length ? '<div class="rv-tags">' + r.tags.map(function (tg) { return '<span class="rv-tag">' + esc(tg) + "</span>"; }).join("") + "</div>" : "") + "</div></td>";
      anchorRow.parentNode.insertBefore(tr, anchorRow.nextSibling);
    });
  }
  function revDeleteById(id) {
    var r = REV.byId[id];
    if (!r) return;
    r.deleted = 1;
    r.updated_at = new Date().toISOString();
    revPersist();
  }
  function revStatusCounts() {
    var c = { total: 0, reviewed: 0, question: 0, suspect: 0, follow_up: 0, stale: 0, filesReviewed: 0 };
    var seenFile = {};
    revAll(false).forEach(function (r) {
      c.total++;
      if (r.status && c[r.status] != null) c[r.status]++;
      if (revIsStale(r)) c.stale++;
      if (r.status === "reviewed" && r.target.indexOf("file:") === 0) seenFile[r.target] = true;
    });
    c.filesReviewed = Object.keys(seenFile).length;
    return c;
  }
  var MORE_MODE_LABELS = { index: "Index", docs: "Docs", tours: "Tours", stats: "Stats", reviews: "Reviews", trace: "Trace", diff: "Diff" };
  var DIFF_STATE = { tab: "files", openPatches: Object.create(null) };
  var DIFF_FILE_STATUS = Object.create(null);
  var DIFF_FILE_COUNT = 0;
  var TRACE_STATE = { mode: "impact", scope: "file", src: "", dst: "", dir: "callers", depth: 3 };
  var TRACE_FILE_ADJ = null;
  var TOUR_PLAYER = { tour: null, idx: 0, el: null };
  function isMetaTarget(t) {
    return !t || t === "stats" || t === "docs" || t === "reviews" || t === "diff" || t === "trace" || t === "tours";
  }
  function tourClose() {
    TOUR_PLAYER.tour = null;
    TOUR_PLAYER.idx = 0;
    if (TOUR_PLAYER.el && TOUR_PLAYER.el.parentNode) TOUR_PLAYER.el.parentNode.removeChild(TOUR_PLAYER.el);
    TOUR_PLAYER.el = null;
    if (document.body && document.body.classList) document.body.classList.remove("tour-active");
  }
  function tourStepTo(idx, opts) {
    opts = opts || {};
    var t = TOUR_PLAYER.tour;
    if (!t || !t.steps || !t.steps.length) { tourClose(); return false; }
    TOUR_PLAYER.idx = Math.max(0, Math.min(t.steps.length - 1, idx));
    var step = t.steps[TOUR_PLAYER.idx];
    var tgt = step.target || (step.path ? (step.start_line ? "#code/" + step.path + ":" + step.start_line : "#f/" + step.path) : "");
    var parsedTgt = tgt ? parse(tgt) : null;
    if (!tgt || (parsedTgt && parsedTgt.t === "tours" && parsedTgt.startId)) return false;
    if (!TOUR_PLAYER.el) {
      var bar = document.createElement("div");
      bar.className = "trp-bar";
      bar.setAttribute("role", "region");
      bar.setAttribute("aria-label", "Guided tour player");
      document.body.appendChild(bar);
      TOUR_PLAYER.el = bar;
    }
    if (document.body && document.body.classList) document.body.classList.add("tour-active");
    var n = t.steps.length, i = TOUR_PLAYER.idx;
    TOUR_PLAYER.el.innerHTML =
      '<div class="trp-top"><span class="tr-hop">Step ' + (i + 1) + " / " + n + "</span><b>" + esc(step.title || t.title) + "</b>" +
      '<span class="muted" style="margin-left:auto">' + esc(t.title) + "</span></div>" +
      (step.caption ? '<p class="trp-cap">' + esc(step.caption) + "</p>" : "") +
      '<div class="trp-acts">' +
      '<button type="button" class="tr-btn sec" data-trp="prev"' + (i === 0 ? " disabled" : "") + ">&larr; Prev</button>" +
      '<button type="button" class="tr-btn" data-trp="next"' + (i >= n - 1 ? " disabled" : "") + ">Next &rarr;</button>" +
      '<a class="tr-btn sec" href="#tours" style="display:inline-flex;align-items:center;text-decoration:none">All tours</a>' +
      '<button type="button" class="tr-btn sec" data-trp="close" style="margin-left:auto">Close</button></div>';
    if (step.path && step.start_line && FILES[step.path]) {
      PENDING_AI_HL = { path: step.path, start: step.start_line, end: step.end_line || step.start_line };
    }
    var replaced = false;
    if (opts.replace && typeof history !== "undefined" && history.replaceState) {
      try { history.replaceState(null, "", tgt); replaced = true; } catch (e) { /* file:// may restrict replaceState */ }
    }
    if (replaced || location.hash === tgt) { render(); return true; }
    go(tgt);
    return true;
  }
  function tourStartById(id, fromHash) {
    var list = D.tours || [];
    for (var i = 0; i < list.length; i++) {
      if (list[i].id === id) {
        TOUR_PLAYER.tour = list[i];
        return tourStepTo(0, { replace: !!fromHash });
      }
    }
    return false;
  }
  function renderTours(r) {
    if (r && r.startId && tourStartById(r.startId)) return;
    var list = D.tours || [];
    var h = '<div class="df-page"><div class="df-head"><h1>Guided Tours</h1>' +
      '<span class="df-revs">' + list.length + (list.length === 1 ? " tour" : " tours") + "</span></div>";
    if (!list.length) {
      h += '<p class="muted">No guided tours are embedded in this build yet.</p>' +
        '<p>Add curated walkthroughs in <code>docs/lantern/tours.json</code> and rebuild to share interactive step-by-step tours.</p>';
    } else {
      h += '<div class="gt-grid">' + list.map(function (t) {
        var steps = t.steps || [];
        return '<div class="gt-card"><div class="gt-meta"><span class="df-tag ' + (t.source === "curated" ? "added" : "renamed") + '">' + esc(t.source || "tour") + "</span>" +
          "<span>" + steps.length + (steps.length === 1 ? " step" : " steps") + "</span></div>" +
          "<h2>" + esc(t.title) + "</h2>" +
          (t.summary ? '<p class="muted small" style="margin:0">' + esc(t.summary) + "</p>" : "") +
          '<ol class="gt-steps">' + steps.slice(0, 5).map(function (s) { return "<li>" + esc(s.title || s.path || s.target) + "</li>"; }).join("") +
          (steps.length > 5 ? "<li>... +" + (steps.length - 5) + " more</li>" : "") + "</ol>" +
          '<div class="gt-foot"><button type="button" class="tr-btn" data-gtstart="' + esc(t.id) + '">Start tour &rarr;</button></div></div>';
      }).join("") + "</div>";
    }
    $("view").innerHTML = h + "</div>";
    setPanel("#tours", "<h2>Guided Tours</h2><p>Step through curated or auto-generated execution and architecture walkthroughs with line highlights and notes.</p>" +
      '<p class="small">Author custom tours in <code>docs/lantern/tours.json</code> to onboard teammates directly inside this offline viewer.</p>');
  }
  function traceFileAdj() {
    if (TRACE_FILE_ADJ) return TRACE_FILE_ADJ;
    var fin = Object.create(null), fout = Object.create(null);
    (D.fdeps || []).forEach(function (e) {
      var a = e[0], b = e[1], w = (e[2] || 0) + (e[3] || 0) + (e[4] || 0);
      if (!a || !b || a === b) return;
      if (!fout[a]) fout[a] = [];
      if (!fin[b]) fin[b] = [];
      fout[a].push({ id: b, w: w || 1, inc: e[2] || 0, calls: e[3] || 0, other: e[4] || 0 });
      fin[b].push({ id: a, w: w || 1, inc: e[2] || 0, calls: e[3] || 0, other: e[4] || 0 });
    });
    Object.keys(fout).forEach(function (k) { fout[k].sort(function (x, y) { return y.w - x.w || (x.id < y.id ? -1 : 1); }); });
    Object.keys(fin).forEach(function (k) { fin[k].sort(function (x, y) { return y.w - x.w || (x.id < y.id ? -1 : 1); }); });
    TRACE_FILE_ADJ = { in: fin, out: fout };
    return TRACE_FILE_ADJ;
  }
  function traceResolve(scope, raw) {
    var q = String(raw || "").trim();
    if (!q) return null;
    if (scope === "file") {
      if (FILES[q]) return q;
      var hits = D.files.filter(function (f) { return base(f.path) === q || f.path.slice(-(q.length + 1)) === "/" + q; });
      return hits.length === 1 ? hits[0].path : null;
    }
    var mId = /^#?s\/(\d+)$/.exec(q);
    if (mId && D.symbols[mId[1]]) return mId[1];
    if (/^\d+$/.test(q) && D.symbols[q]) return q;
    var ids = Object.keys(D.symbols);
    function symShort(s) { return String((s && s.q) || "").split("::").pop().split(".").pop(); }
    var exact = ids.filter(function (id) { return D.symbols[id].q === q; });
    if (exact.length === 1) return exact[0];
    if (q.indexOf("@") >= 0) {
      var parts = q.split("@"), nm = parts[0], fp = parts.slice(1).join("@");
      var atHits = ids.filter(function (id) {
        var s = D.symbols[id], f = D.files[s.f];
        return (s.q === nm || symShort(s) === nm) && f && (f.path === fp || base(f.path) === fp);
      });
      if (atHits.length === 1) return atHits[0];
    }
    var byN = ids.filter(function (id) { return symShort(D.symbols[id]) === q; });
    return byN.length === 1 ? byN[0] : null;
  }
  function traceNeighbors(scope, id, dir) {
    if (scope === "file") {
      var adj = traceFileAdj();
      return (dir === "callers" ? adj.in[id] : adj.out[id]) || [];
    }
    var s = D.symbols[id];
    if (!s) return [];
    var arr = (dir === "callers" ? s.cr : s.ce) || [];
    return arr.filter(function (x) { return D.symbols[x[0]]; }).map(function (x) { return { id: String(x[0]), w: x[1] || 1 }; });
  }
  function traceLabel(scope, id) {
    if (scope === "file") return id;
    var s = D.symbols[id];
    return s ? (s.q || s.n || ("#" + id)) : String(id);
  }
  function traceHref(scope, id) {
    return scope === "file" ? ("#f/" + id) : ("#s/" + id);
  }
  function traceRunImpact(scope, rootId, dir, maxDepth) {
    var maxNodes = 200;
    function bfs(oneDir) {
      var vis = Object.create(null);
      vis[rootId] = true;
      var q = [{ id: rootId, d: 0 }], out = [], trunc = false;
      while (q.length) {
        var cur = q.shift();
        if (cur.d >= maxDepth) continue;
        var nbs = traceNeighbors(scope, cur.id, oneDir);
        for (var i = 0; i < nbs.length; i++) {
          var nb = nbs[i];
          if (vis[nb.id]) continue;
          if (out.length >= maxNodes) { trunc = true; return { nodes: out, trunc: trunc }; }
          vis[nb.id] = true;
          out.push({ id: nb.id, d: cur.d + 1, dir: oneDir, via: cur.id, w: nb.w });
          q.push({ id: nb.id, d: cur.d + 1 });
        }
      }
      return { nodes: out, trunc: trunc };
    }
    if (dir === "both") {
      var u = bfs("callers"), dn = bfs("callees");
      return { nodes: u.nodes.concat(dn.nodes), trunc: u.trunc || dn.trunc };
    }
    return bfs(dir);
  }
  function traceRunPaths(scope, srcId, dstId, maxDepth) {
    var maxPaths = 5, maxExp = 8000;
    function search(a, b) {
      if (a === b) return [[a]];
      var found = [], bestLen = 0, q = [[a]], exp = 0;
      while (q.length && found.length < maxPaths && exp < maxExp) {
        var p = q.shift();
        if (bestLen && p.length > bestLen + 1) break;
        if (p.length - 1 >= maxDepth) continue;
        exp++;
        var last = p[p.length - 1], nbs = traceNeighbors(scope, last, "callees");
        for (var i = 0; i < nbs.length; i++) {
          var nid = nbs[i].id;
          if (p.indexOf(nid) >= 0) continue;
          var nxt = p.concat([nid]);
          if (nid === b) {
            if (!bestLen) bestLen = nxt.length;
            found.push(nxt);
            if (found.length >= maxPaths) break;
          } else if (!bestLen || nxt.length <= bestLen) {
            q.push(nxt);
          }
        }
      }
      return found;
    }
    var ps = search(srcId, dstId);
    var rev = (!ps.length && srcId !== dstId) ? search(dstId, srcId).length > 0 : false;
    return { paths: ps, reverseExists: rev };
  }
  function renderTrace(r) {
    if (r && r.mode) {
      TRACE_STATE.mode = r.mode;
      TRACE_STATE.scope = r.scope || "file";
      if (r.mode === "impact") {
        TRACE_STATE.src = r.src || "";
      } else if (r.mode === "path") {
        TRACE_STATE.src = r.src || "";
        TRACE_STATE.dst = r.dst || "";
      }
    }
    var st = TRACE_STATE;
    var dlId = "tr-opts-" + st.scope;
    var optsHtml = "";
    var qCounts = Object.create(null), qfCounts = Object.create(null);
    if (st.scope === "file") {
      optsHtml = D.files.slice(0, 600).map(function (f) { return '<option value="' + esc(f.path) + '"></option>'; }).join("");
    } else {
      var allIds = Object.keys(D.symbols);
      allIds.forEach(function (id) {
        var s0 = D.symbols[id], sf0 = D.files[s0.f];
        var q0 = s0.q, qf0 = q0 + "@" + (sf0 ? sf0.path : "");
        qCounts[q0] = (qCounts[q0] || 0) + 1;
        qfCounts[qf0] = (qfCounts[qf0] || 0) + 1;
      });
      optsHtml = allIds.slice(0, 800).map(function (id) {
        var s = D.symbols[id], sf = D.files[s.f];
        var qf = s.q + "@" + (sf ? sf.path : "");
        if (qfCounts[qf] > 1) {
          return '<option value="#s/' + esc(id) + '" label="' + esc(s.q + (sf ? "@" + sf.path + ":" + s.l : "")) + '"></option>';
        }
        var val = (qCounts[s.q] > 1 && sf) ? qf : s.q;
        return '<option value="' + esc(val) + '"></option>';
      }).join("");
    }
    function traceDisplayVal(val) {
      var rawV = String(val || "").trim();
      if (st.scope !== "symbol" || !rawV) return rawV;
      if (/^\d+$/.test(rawV) && D.symbols[rawV]) {
        var sym = D.symbols[rawV], sf = D.files[sym.f];
        var qf = sym.q + "@" + (sf ? sf.path : "");
        if (qCounts[sym.q] === 1) return sym.q;
        if (qfCounts[qf] === 1 && sf) return qf;
        return "#s/" + rawV;
      }
      return rawV;
    }
    var h = '<div class="df-page"><div class="df-head"><h1>Trace Explorer</h1>' +
      '<span class="df-revs">Offline call &amp; dependency graph</span></div>';
    h += '<div class="df-tabs">' +
      '<button type="button" class="df-tab' + (st.mode === "impact" ? " on" : "") + '" data-trmode="impact">Impact (Blast Radius)</button>' +
      '<button type="button" class="df-tab' + (st.mode === "path" ? " on" : "") + '" data-trmode="path">Find Path (A &rarr; B)</button></div>';

    h += '<form class="tr-ctrl" data-trform="1">' +
      '<div class="tr-field sm"><label for="tr-scope">Kind</label><select id="tr-scope" name="scope">' +
      '<option value="file"' + (st.scope === "file" ? " selected" : "") + '>Files</option>' +
      '<option value="symbol"' + (st.scope === "symbol" ? " selected" : "") + '>Symbols</option></select></div>' +
      '<div class="tr-field"><label for="tr-src">' + (st.mode === "impact" ? "Target" : "From (A)") + '</label>' +
      '<input id="tr-src" name="src" list="' + dlId + '" value="' + esc(traceDisplayVal(st.src)) + '" placeholder="' + (st.scope === "file" ? "path/to/file.py" : "qualified_name or #s/id") + '"></div>';
    if (st.mode === "path") {
      h += '<div class="tr-field"><label for="tr-dst">To (B)</label>' +
        '<input id="tr-dst" name="dst" list="' + dlId + '" value="' + esc(traceDisplayVal(st.dst)) + '" placeholder="' + (st.scope === "file" ? "path/to/target.py" : "qualified_name or #s/id") + '"></div>';
    } else {
      h += '<div class="tr-field sm"><label for="tr-dir">Direction</label><select id="tr-dir" name="dir">' +
        '<option value="callers"' + (st.dir === "callers" ? " selected" : "") + '>Upstream (who uses)</option>' +
        '<option value="callees"' + (st.dir === "callees" ? " selected" : "") + '>Downstream (uses)</option>' +
        '<option value="both"' + (st.dir === "both" ? " selected" : "") + '>Both</option></select></div>';
    }
    h += '<div class="tr-field sm"><label for="tr-depth">Max depth</label><select id="tr-depth" name="depth">' +
      [1, 2, 3, 4, 5, 6].map(function (d) { return '<option value="' + d + '"' + (+st.depth === d ? " selected" : "") + ">" + d + (d === 1 ? " hop" : " hops") + "</option>"; }).join("") +
      '</select></div><button type="submit" class="tr-btn">Trace</button>' +
      (st.mode === "path" ? '<button type="button" class="tr-btn sec" data-trswap="1" title="Swap A and B">Swap</button>' : "") +
      '<datalist id="' + dlId + '">' + optsHtml + "</datalist></form>";

    function traceAmbigCands(raw) {
      if (st.scope !== "symbol" || !raw) return [];
      var q = String(raw).trim();
      var nm = q, fp = "";
      if (q.indexOf("@") >= 0) {
        var pts = q.split("@");
        nm = pts[0];
        fp = pts.slice(1).join("@");
      }
      return Object.keys(D.symbols).filter(function (id) {
        var s = D.symbols[id], sf = D.files[s.f];
        var nameOk = s.q === nm || String(s.q || "").split("::").pop().split(".").pop() === nm;
        if (!nameOk) return false;
        if (fp) return sf && (sf.path === fp || base(sf.path) === fp);
        return true;
      }).slice(0, 12);
    }
    function traceAmbigHtml(raw, hrefFn) {
      var cands = traceAmbigCands(raw);
      if (cands.length <= 1) return "";
      return '<div class="df-warn">Multiple symbols match <code>' + esc(raw) + "</code>. Pick one: " +
        cands.map(function (id) {
          var s = D.symbols[id], sf = D.files[s.f];
          return '<a href="' + esc(hrefFn(id)) + '" style="margin-right:8px"><code>' + esc(s.q + (sf ? "@" + sf.path + ":" + s.l : "")) + "</code></a>";
        }).join("") + "</div>";
    }
    var srcId = traceResolve(st.scope, st.src);
    if (st.mode === "impact") {
      if (!st.src) {
        h += '<p class="muted">Pick any file or symbol above (or click <b>Trace blast radius</b> in a file/symbol sidebar) to inspect multi-hop callers and dependencies.</p>';
      } else if (!srcId) {
        var ambigImp = traceAmbigHtml(st.src, function (id) { return "#trace/impact/s/" + id; });
        h += ambigImp || ('<div class="df-warn">Target <code>' + esc(st.src) + "</code> was not found uniquely in " + esc(st.scope) + "s. Pick an entry from the list.</div>");
      } else {
        var res = traceRunImpact(st.scope, srcId, st.dir, Math.max(1, Math.min(6, +st.depth || 3)));
        var byD = Object.create(null), cSet = Object.create(null), lSet = Object.create(null);
        res.nodes.forEach(function (n) {
          byD[n.d] = byD[n.d] || [];
          byD[n.d].push(n);
          var p = st.scope === "file" ? n.id : (D.symbols[n.id] && D.files[D.symbols[n.id].f] ? D.files[D.symbols[n.id].f].path : "");
          var fo = p && FILES[p];
          if (fo && fo.concept) cSet[fo.concept] = true;
          if (fo && fo.layer) lSet[fo.layer] = true;
        });
        var directN = (byD[1] || []).length;
        var shortLbl = function (s) { return st.scope === "file" ? base(s) : s; };
        h += '<div class="df-cards">' +
          '<div class="df-card"><div class="df-clbl">Target</div><div class="df-cval"><a href="' + esc(traceHref(st.scope, srcId)) + '">' + esc(shortLbl(traceLabel(st.scope, srcId))) + '</a></div><div class="df-csub">' + esc(st.scope) + "</div></div>" +
          '<div class="df-card"><div class="df-clbl">Total reached</div><div class="df-cval">' + res.nodes.length + (res.trunc ? "+" : "") + '</div><div class="df-csub">' + directN + " direct &middot; " + (res.nodes.length - directN) + " transitive</div></div>" +
          '<div class="df-card"><div class="df-clbl">Concepts affected</div><div class="df-cval">' + Object.keys(cSet).length + '</div><div class="df-csub">across ' + Object.keys(lSet).length + " layers</div></div></div>";
        if (!res.nodes.length) {
          h += '<p class="muted">No connected ' + esc(st.scope) + "s found in this direction.</p>";
        } else {
          Object.keys(byD).sort(function (a, b) { return +a - +b; }).forEach(function (dk) {
            var arr = byD[dk];
            h += '<div class="df-sec"><h2>Depth ' + dk + " (" + arr.length + ')</h2><div class="df-list">' +
              arr.map(function (n) {
                var arrow = n.dir === "callers" ? "&larr;" : "&rarr;";
                var lbl = traceLabel(st.scope, n.id);
                var viaLbl = traceLabel(st.scope, n.via);
                var loc = "";
                if (st.scope === "symbol" && D.symbols[n.id]) {
                  var sy = D.symbols[n.id], sf = D.files[sy.f];
                  loc = sf ? (' <span class="muted small">' + esc(sf.path) + ":" + sy.l + "</span>") : "";
                }
                return '<div class="df-row"><div class="df-rhead"><span class="tr-hop">' + arrow + " hop " + n.d + "</span>" +
                  '<a class="df-path" href="' + esc(traceHref(st.scope, n.id)) + '">' + esc(lbl) + "</a>" + loc +
                  '<span class="muted small" style="margin-left:auto">via <a href="' + esc(traceHref(st.scope, n.via)) + '">' + esc(shortLbl(viaLbl)) + "</a></span></div></div>";
              }).join("") + "</div></div>";
          });
        }
      }
    } else {
      var dstId = traceResolve(st.scope, st.dst);
      if (!st.src || !st.dst) {
        h += '<p class="muted">Pick both <b>From (A)</b> and <b>To (B)</b> to find the shortest directed dependency or call paths.</p>';
      } else if (!srcId || !dstId) {
        var ambigPath = "";
        if (!srcId) ambigPath += traceAmbigHtml(st.src, function (id) { return "#trace/path/s/" + encodeURIComponent(id) + "|" + encodeURIComponent(dstId || st.dst); });
        if (!dstId) ambigPath += traceAmbigHtml(st.dst, function (id) { return "#trace/path/s/" + encodeURIComponent(srcId || st.src) + "|" + encodeURIComponent(id); });
        h += ambigPath || ('<div class="df-warn">Could not uniquely resolve ' + (!srcId ? "<code>" + esc(st.src) + "</code>" : "<code>" + esc(st.dst) + "</code>") + ". Pick an entry from the autocomplete list.</div>");
      } else {
        var pres = traceRunPaths(st.scope, srcId, dstId, Math.max(1, Math.min(8, +st.depth || 5)));
        if (!pres.paths.length) {
          h += '<p class="muted">No directed path from <code>' + esc(traceLabel(st.scope, srcId)) + "</code> to <code>" + esc(traceLabel(st.scope, dstId)) + "</code> within " + esc(st.depth) + " hops.</p>";
          if (pres.reverseExists) {
            h += '<div class="df-warn">A reverse path exists from <b>B &rarr; A</b>. Click <b>Swap</b> to inspect it.</div>';
          }
        } else {
          h += '<div class="df-sec"><h2>Shortest paths (' + pres.paths.length + ')</h2><div class="df-list">' +
            pres.paths.map(function (p, idx) {
              return '<div class="tr-chain"><span class="tr-hop">#' + (idx + 1) + " &middot; " + (p.length - 1) + (p.length === 2 ? " hop" : " hops") + "</span>" +
                p.map(function (nid) {
                  return '<a class="tr-step" href="' + esc(traceHref(st.scope, nid)) + '">' + esc(traceLabel(st.scope, nid)) + "</a>";
                }).join('<span class="tr-arrow">&rarr;</span>') + "</div>";
            }).join("") + "</div></div>";
        }
      }
    }
    $("view").innerHTML = h + "</div>";
    setPanel("#trace", "<h2>Trace Explorer</h2><p>Explore multi-hop blast radius (who depends on a file or symbol) and shortest directed call/dependency paths, 100% offline.</p>" +
      '<p class="small">CLI equivalent: <code>lantern trace &lt;target&gt;</code> for blast radius, or <code>lantern trace &lt;A&gt; &lt;B&gt;</code> for shortest paths.</p>');
  }
  function diffInit() {
    DIFF_FILE_STATUS = Object.create(null);
    DIFF_FILE_COUNT = 0;
    if (!D.diff || !D.diff.files) return;
    (D.diff.files.added || []).forEach(function (f) { if (f && f.path && FILES[f.path]) DIFF_FILE_STATUS[f.path] = "added"; });
    (D.diff.files.modified || []).forEach(function (f) { if (f && f.path && FILES[f.path]) DIFF_FILE_STATUS[f.path] = "modified"; });
    (D.diff.files.renamed || []).forEach(function (f) { if (f && f.path && FILES[f.path]) DIFF_FILE_STATUS[f.path] = "renamed"; });
    DIFF_FILE_COUNT = Object.keys(DIFF_FILE_STATUS).length;
    if (REV.oFilter === "diff" && !DIFF_FILE_COUNT) REV.oFilter = "all";
  }
  function diffMarkHtml(path) {
    var st = DIFF_FILE_STATUS[path];
    if (!st) return "";
    var ch = st === "added" ? "+" : (st === "renamed" ? "R" : "~");
    return '<span class="df-omark ' + st + '" title="Changed in diff (' + st + ')">' + ch + "</span>";
  }
  function diffExtractReviewPath(r) {
    if (!r) return "";
    var t = String(r.target || "");
    if (t.indexOf("file:") === 0) return t.slice(5).replace(/:\d+$/, "");
    if (t.indexOf("region:") === 0) return t.slice(7).replace(/:\d+-\d+$/, "");
    if (t.indexOf("symbol:") === 0 && t.indexOf("@") >= 0) return t.slice(t.lastIndexOf("@") + 1);
    if (r.line_anchor && r.line_anchor.path) return String(r.line_anchor.path);
    return "";
  }
  function diffAffectedReviews() {
    if (!D.diff) return [];
    var out = [], seen = Object.create(null);
    var kn = D.diff.knowledge || {};
    (kn.affected_reviews || []).forEach(function (r) {
      if (!r || !r.id || seen[r.id]) return;
      var live = REV.byId[r.id];
      if (live && live.deleted) { seen[r.id] = true; return; }
      seen[r.id] = true;
      out.push(live ? Object.assign({}, r, { status: live.status || "", body: (live.body || "").slice(0, 240) }) : r);
    });
    var modSet = Object.create(null), remSet = Object.create(null), renSet = Object.create(null);
    ((D.diff.files && D.diff.files.modified) || []).forEach(function (f) { modSet[f.path] = true; });
    ((D.diff.files && D.diff.files.removed) || []).forEach(function (f) { remSet[f.path] = true; });
    ((D.diff.files && D.diff.files.renamed) || []).forEach(function (f) { renSet[f.old_path] = true; renSet[f.path] = true; });
    revAll(false).forEach(function (r) {
      if (!r || !r.id || seen[r.id]) return;
      var p = diffExtractReviewPath(r);
      if (!p) return;
      var reason = remSet[p] ? "file_removed" : (renSet[p] ? "file_renamed" : (modSet[p] ? "file_modified" : ""));
      if (!reason) return;
      seen[r.id] = true;
      out.push({ id: r.id, target: r.target, path: p, reviewer: r.reviewer || "local", status: r.status || "", body: (r.body || "").slice(0, 240), reason: reason });
    });
    return out;
  }
  function diffSymHref(sym) {
    if (!sym || !sym.path || !FILES[sym.path]) return "";
    var f = FILES[sym.path];
    var list = (SYMS_BY_FILE && SYMS_BY_FILE[f.i]) || [];
    if (sym.line) {
      for (var k = 0; k < list.length; k++) {
        if (list[k].q === sym.qualified_name && Math.abs((list[k].l || 0) - sym.line) <= 2) return "#s/" + list[k].id;
      }
    }
    for (var i = 0; i < list.length; i++) {
      if (list[i].q === sym.qualified_name) return "#s/" + list[i].id;
    }
    for (var j = 0; j < list.length; j++) {
      if (list[j].n === sym.name && (!sym.line || Math.abs((list[j].l || 0) - sym.line) <= 3)) return "#s/" + list[j].id;
    }
    return sym.line ? ("#code/" + sym.path + ":" + sym.line) : ("#f/" + sym.path);
  }
  function diffFileLinkHtml(path) {
    if (path && FILES[path]) return '<a class="df-path" href="#f/' + esc(path) + '">' + esc(path) + "</a>";
    return '<span class="df-path">' + esc(path || "") + "</span>";
  }
  function diffPatchHtml(patchText, truncated, skipped) {
    if (skipped === "too_large") return '<div class="df-sig">Patch omitted: file exceeds size threshold.</div>';
    if (skipped === "budget_exceeded") return '<div class="df-sig">Patch omitted: total diff patch budget reached.</div>';
    if (!patchText) return '<div class="df-sig">No patch lines available.</div>';
    var lines = String(patchText).split("\n").map(function (ln) {
      var cls = "";
      if (ln.indexOf("@@") === 0 || ln.indexOf("---") === 0 || ln.indexOf("+++") === 0) cls = " hdr";
      else if (ln.charAt(0) === "+") cls = " add";
      else if (ln.charAt(0) === "-") cls = " del";
      return '<span class="df-ln' + cls + '">' + esc(ln) + "</span>";
    }).join("");
    return '<div class="df-patch">' + lines + (truncated ? '<span class="df-ln hdr">... [patch truncated]</span>' : "") + "</div>";
  }
  function renderDiff() {
    if (!D.diff) {
      $("view").innerHTML = '<div class="df-page"><div class="df-head"><h1>Commit Diff</h1></div>' +
        '<p class="muted">No commit diff is embedded in this viewer build yet.</p>' +
        '<p>Run <code>lantern diff HEAD~1 --build</code> or <code>lantern update .</code> to compute and embed a structural diff.</p></div>';
      setPanel("#diff", "<h2>Commit Diff</h2><p>Compare two commits or databases to inspect added, modified, and removed files, symbols, dependencies, layer breaks, and affected review notes.</p>");
      return;
    }
    var df = D.diff, cf = df.from || {}, ct = df.to || {}, s = df.summary || {};
    var files = df.files || {}, syms = df.symbols || {}, deps = df.dependencies || {}, kn = df.knowledge || {};
    var tab = DIFF_STATE.tab || "files";
    var affRevs = diffAffectedReviews();
    var h = '<div class="df-page"><div class="df-head"><h1>Commit Diff</h1>' +
      '<span class="df-revs">' + esc(cf.label || cf.short || "from") + " &rarr; " + esc(ct.label || ct.short || "to") + "</span></div>";
    (df.warnings || []).forEach(function (w) { h += '<div class="df-warn"><b>Note:</b> ' + esc(w) + "</div>"; });
    var fTot = (s.files_added || 0) + (s.files_modified || 0) + (s.files_removed || 0) + (s.files_renamed || 0);
    var sTot = (s.symbols_added || 0) + (s.symbols_modified || 0) + (s.symbols_removed || 0) + (s.symbols_moved || 0);
    var dTot = (s.edges_added || 0) + (s.edges_removed || 0) + (s.layer_breaks_added || 0) + (s.layer_breaks_removed || 0);
    var kTot = (s.stale_items || 0) + (s.orphaned_notes || 0) + affRevs.length +
      (kn.affected_concepts || []).length + (kn.affected_layers || []).length;
    h += '<div class="df-cards">' +
      '<div class="df-card"><div class="df-clbl">Files changed</div><div class="df-cval">' + fTot + '</div><div class="df-csub">+' + (s.files_added || 0) + " / ~" + (s.files_modified || 0) + " / -" + (s.files_removed || 0) + (s.files_renamed ? " / R" + s.files_renamed : "") + "</div></div>" +
      '<div class="df-card"><div class="df-clbl">Lines</div><div class="df-cval"><span style="color:#2e7d32">+' + fmtNum(s.lines_added) + '</span> <span style="color:#b42318">-' + fmtNum(s.lines_removed) + '</span></div><div class="df-csub">' + fmtNum(cf.file_count) + " &rarr; " + fmtNum(ct.file_count) + " files</div></div>" +
      '<div class="df-card"><div class="df-clbl">Symbols changed</div><div class="df-cval">' + sTot + '</div><div class="df-csub">+' + (s.symbols_added || 0) + " / ~" + (s.symbols_modified || 0) + " / -" + (s.symbols_removed || 0) + (s.symbols_moved ? " / &rarr;" + s.symbols_moved : "") + "</div></div>" +
      '<div class="df-card"><div class="df-clbl">Dependencies &amp; breaks</div><div class="df-cval">+' + (s.edges_added || 0) + " / -" + (s.edges_removed || 0) + '</div><div class="df-csub">Breaks: +' + (s.layer_breaks_added || 0) + " / -" + (s.layer_breaks_removed || 0) + "</div></div>" +
      '<div class="df-card"><div class="df-clbl">Knowledge &amp; reviews</div><div class="df-cval">' + affRevs.length + ' reviews</div><div class="df-csub">' + (s.stale_items || 0) + " stale &middot; " + (s.orphaned_notes || 0) + " orphaned</div></div>" +
      "</div>";
    h += '<div class="df-tabs">' +
      [["files", "Files (" + fTot + ")"], ["symbols", "Symbols (" + sTot + ")"], ["deps", "Dependencies & Layers (" + dTot + ")"], ["knowledge", "Knowledge & Reviews (" + kTot + ")"]].map(function (x) {
        return '<button type="button" class="df-tab' + (tab === x[0] ? " on" : "") + '" data-dftab="' + x[0] + '">' + x[1] + "</button>";
      }).join("") + "</div>";

    if (tab === "files") {
      if (!fTot) {
        h += '<p class="muted">No indexed file changes between these commits.</p>';
      } else {
        if ((files.modified || []).length) {
          h += '<div class="df-sec"><h2>Modified (' + files.modified.length + ')</h2><div class="df-list">' +
            files.modified.map(function (f) {
              var hasP = !!(f.patch || f.patch_skipped);
              var isOpen = !!DIFF_STATE.openPatches[f.path];
              return '<div class="df-row"><div class="df-rhead"><span class="df-tag modified">modified</span>' +
                diffFileLinkHtml(f.path) +
                '<span class="df-delta"><span class="plus">+' + (f.added_lines || 0) + '</span> <span class="minus">-' + (f.removed_lines || 0) + "</span></span>" +
                (hasP ? '<button type="button" class="df-pbtn" data-dfpatch="' + esc(f.path) + '">' + (isOpen ? "Hide patch" : "Show patch") + "</button>" : "") +
                "</div>" + (hasP && isOpen ? diffPatchHtml(f.patch, f.patch_truncated, f.patch_skipped) : "") + "</div>";
            }).join("") + "</div></div>";
        }
        if ((files.added || []).length) {
          h += '<div class="df-sec"><h2>Added (' + files.added.length + ')</h2><div class="df-list">' +
            files.added.map(function (f) {
              return '<div class="df-row"><div class="df-rhead"><span class="df-tag added">added</span>' +
                diffFileLinkHtml(f.path) + '<span class="df-delta"><span class="plus">+' + (f.lines || 0) + " lines</span></span></div></div>";
            }).join("") + "</div></div>";
        }
        if ((files.renamed || []).length) {
          h += '<div class="df-sec"><h2>Renamed (' + files.renamed.length + ')</h2><div class="df-list">' +
            files.renamed.map(function (f) {
              var hasP = !!(f.patch || f.patch_skipped);
              var isOpen = !!DIFF_STATE.openPatches[f.path];
              return '<div class="df-row"><div class="df-rhead"><span class="df-tag renamed">renamed</span>' +
                '<span class="df-path muted">' + esc(f.old_path) + "</span><span>&rarr;</span>" + diffFileLinkHtml(f.path) +
                (f.modified ? '<span class="df-delta"><span class="plus">+' + (f.added_lines || 0) + '</span> <span class="minus">-' + (f.removed_lines || 0) + "</span></span>" : '<span class="df-delta">unchanged</span>') +
                (hasP ? '<button type="button" class="df-pbtn" data-dfpatch="' + esc(f.path) + '">' + (isOpen ? "Hide patch" : "Show patch") + "</button>" : "") +
                "</div>" + (hasP && isOpen ? diffPatchHtml(f.patch, f.patch_truncated, f.patch_skipped) : "") + "</div>";
            }).join("") + "</div></div>";
        }
        if ((files.removed || []).length) {
          h += '<div class="df-sec"><h2>Removed (' + files.removed.length + ')</h2><div class="df-list">' +
            files.removed.map(function (f) {
              return '<div class="df-row"><div class="df-rhead"><span class="df-tag removed">removed</span>' +
                '<span class="df-path">' + esc(f.path) + '</span><span class="df-delta"><span class="minus">-' + (f.lines || 0) + " lines</span></span></div></div>";
            }).join("") + "</div></div>";
        }
      }
    } else if (tab === "symbols") {
      if (!sTot) {
        h += '<p class="muted">No indexed symbol changes between these commits.</p>';
      } else {
        var symRow = function (x, cls, lbl, linkable) {
          var href = linkable ? diffSymHref(x) : "";
          var nameHtml = href ? ('<a class="df-path" href="' + esc(href) + '">' + esc(x.qualified_name || x.name) + "</a>") : ('<span class="df-path">' + esc(x.qualified_name || x.name) + "</span>");
          var extra = "";
          if (cls === "modified") {
            var why = [];
            if (x.signature_changed) why.push("signature");
            if (x.code_changed) why.push("code");
            extra += '<span class="df-delta">[' + esc(why.join(", ") || "changed") + "]</span>";
          }
          var loc = cls === "moved" ? (esc(x.old_path) + " &rarr; " + esc(x.path) + ":" + (x.line || 0)) : (esc(x.path) + (x.line ? ":" + x.line : ""));
          var sig = "";
          if (cls === "modified" && x.signature_changed && (x.old_signature || x.signature)) {
            sig = '<div class="df-sig">- ' + esc(x.old_signature || "") + "\n+ " + esc(x.signature || "") + "</div>";
          }
          return '<div class="df-row"><div class="df-rhead"><span class="df-tag ' + cls + '">' + lbl + "</span>" +
            '<span class="muted small">' + esc(x.kind || "") + "</span>" + nameHtml + extra +
            '<span class="muted small" style="margin-left:auto">' + loc + "</span></div>" + sig + "</div>";
        };
        if ((syms.modified || []).length) h += '<div class="df-sec"><h2>Modified (' + syms.modified.length + ')</h2><div class="df-list">' + syms.modified.map(function (x) { return symRow(x, "modified", "modified", true); }).join("") + "</div></div>";
        if ((syms.added || []).length) h += '<div class="df-sec"><h2>Added (' + syms.added.length + ')</h2><div class="df-list">' + syms.added.map(function (x) { return symRow(x, "added", "added", true); }).join("") + "</div></div>";
        if ((syms.moved || []).length) h += '<div class="df-sec"><h2>Moved (' + syms.moved.length + ')</h2><div class="df-list">' + syms.moved.map(function (x) { return symRow(x, "moved", "moved", true); }).join("") + "</div></div>";
        if ((syms.removed || []).length) h += '<div class="df-sec"><h2>Removed (' + syms.removed.length + ')</h2><div class="df-list">' + syms.removed.map(function (x) { return symRow(x, "removed", "removed", false); }).join("") + "</div></div>";
      }
    } else if (tab === "deps") {
      if (!dTot) {
        h += '<p class="muted">No file dependency or layer break changes between these commits.</p>';
      } else {
        if ((deps.layer_breaks_added || []).length) {
          h += '<div class="df-sec"><h2>Layer breaks added (' + deps.layer_breaks_added.length + ')</h2><div class="df-list">' +
            deps.layer_breaks_added.map(function (b) {
              return '<div class="df-row"><div class="df-rhead"><span class="df-tag removed">new break</span>' +
                diffFileLinkHtml(b.from) + ' <span class="muted small">(' + esc(b.lfrom) + ")</span> &rarr; " +
                diffFileLinkHtml(b.to) + ' <span class="muted small">(' + esc(b.lto) + ")</span></div></div>";
            }).join("") + "</div></div>";
        }
        if ((deps.layer_breaks_removed || []).length) {
          h += '<div class="df-sec"><h2>Layer breaks resolved (' + deps.layer_breaks_removed.length + ')</h2><div class="df-list">' +
            deps.layer_breaks_removed.map(function (b) {
              return '<div class="df-row"><div class="df-rhead"><span class="df-tag added">resolved</span>' +
                diffFileLinkHtml(b.from) + ' <span class="muted small">(' + esc(b.lfrom) + ")</span> &rarr; " +
                diffFileLinkHtml(b.to) + ' <span class="muted small">(' + esc(b.lto) + ")</span></div></div>";
            }).join("") + "</div></div>";
        }
        if ((deps.edges_added || []).length) {
          h += '<div class="df-sec"><h2>File edges added (' + deps.edges_added.length + ')</h2><div class="df-list">' +
            deps.edges_added.map(function (e) {
              return '<div class="df-row"><div class="df-rhead"><span class="df-tag added">+edge</span>' +
                diffFileLinkHtml(e.from) + " &rarr; " + diffFileLinkHtml(e.to) +
                '<span class="muted small" style="margin-left:auto">' + (e.includes || 0) + " inc, " + (e.calls || 0) + " calls, " + (e.other || 0) + " other</span></div></div>";
            }).join("") + "</div></div>";
        }
        if ((deps.edges_removed || []).length) {
          h += '<div class="df-sec"><h2>File edges removed (' + deps.edges_removed.length + ')</h2><div class="df-list">' +
            deps.edges_removed.map(function (e) {
              return '<div class="df-row"><div class="df-rhead"><span class="df-tag removed">-edge</span>' +
                diffFileLinkHtml(e.from) + " &rarr; " + diffFileLinkHtml(e.to) + "</div></div>";
            }).join("") + "</div></div>";
        }
      }
    } else if (tab === "knowledge") {
      if ((kn.affected_concepts || []).length) {
        h += '<div class="df-sec"><h2>Affected concepts (' + kn.affected_concepts.length + ')</h2><div class="df-list">' +
          kn.affected_concepts.map(function (c) {
            var ch = D.concepts[c.id] ? ('<a class="df-path" href="#c/' + esc(c.id) + '">' + esc(c.title || c.id) + "</a>") : ('<span class="df-path">' + esc(c.title || c.id) + "</span>");
            return '<div class="df-row"><div class="df-rhead">' + ch + '<span class="muted small" style="margin-left:auto">' + (c.changed_files || []).length + " changed files</span></div></div>";
          }).join("") + "</div></div>";
      }
      if ((kn.affected_layers || []).length) {
        h += '<div class="df-sec"><h2>Affected layers (' + kn.affected_layers.length + ')</h2><div class="df-list">' +
          kn.affected_layers.map(function (l) {
            var lh = D.layers[l.id] ? ('<a class="df-path" href="#l/' + esc(l.id) + '">' + esc(l.title || l.id) + "</a>") : ('<span class="df-path">' + esc(l.title || l.id) + "</span>");
            return '<div class="df-row"><div class="df-rhead">' + lh + '<span class="muted small" style="margin-left:auto">' + (l.changed_files || []).length + " changed files</span></div></div>";
          }).join("") + "</div></div>";
      }
      if (affRevs.length) {
        h += '<div class="df-sec"><h2>Affected review notes (' + affRevs.length + ')</h2><div class="df-list">' +
          affRevs.map(function (r) {
            var targetOk = r.reason !== "file_removed" && FILES[r.path];
            var rh = targetOk ? ('<a class="df-path" href="' + esc(revTargetHref(r.target, r)) + '">' + esc(r.target) + "</a>") : ('<span class="df-path">' + esc(r.target) + "</span>");
            return '<div class="df-row"><div class="df-rhead"><span class="df-tag ' + (r.reason === "file_removed" ? "removed" : "modified") + '">' + esc(String(r.reason || "").replace("_", " ")) + "</span>" +
              (r.status ? '<span class="rv-pill on st-' + esc(r.status) + '">' + esc(r.status.replace("_", " ")) + "</span>" : "") + rh + "</div>" +
              (r.body ? '<div class="df-sig">' + esc(r.body) + "</div>" : "") + "</div>";
          }).join("") + "</div></div>";
      }
      var stFiles = kn.stale_files || [], stSyms = kn.stale_symbols || [], stRegs = kn.stale_regions || [];
      if (stFiles.length || stSyms.length || stRegs.length) {
        h += '<div class="df-sec"><h2>Stale knowledge notes (' + (stFiles.length + stSyms.length + stRegs.length) + ')</h2><div class="df-list">' +
          stFiles.map(function (p) { return '<div class="df-row"><div class="df-rhead"><span class="df-tag modified">file note</span>' + diffFileLinkHtml(p) + "</div></div>"; }).join("") +
          stSyms.map(function (x) { return '<div class="df-row"><div class="df-rhead"><span class="df-tag modified">symbol note</span><span class="df-path">' + esc(x.qualified_name || x.key) + '</span><span class="muted small" style="margin-left:auto">' + esc(x.path || "") + "</span></div></div>"; }).join("") +
          stRegs.map(function (x) { return '<div class="df-row"><div class="df-rhead"><span class="df-tag modified">region</span>' + diffFileLinkHtml(x.path) + '<span class="muted small">L' + (x.start_line || 0) + "-" + (x.end_line || 0) + (x.title ? ": " + esc(x.title) : "") + "</span></div></div>"; }).join("") +
          "</div></div>";
      }
      var orphF = kn.orphaned_file_notes || [], orphS = kn.orphaned_symbol_notes || [];
      if (orphF.length || orphS.length) {
        h += '<div class="df-sec"><h2>Orphaned notes (' + (orphF.length + orphS.length) + ')</h2><div class="df-list">' +
          orphF.map(function (p) { return '<div class="df-row"><div class="df-rhead"><span class="df-tag removed">orphaned file</span><span class="df-path">' + esc(p) + "</span></div></div>"; }).join("") +
          orphS.map(function (x) { return '<div class="df-row"><div class="df-rhead"><span class="df-tag removed">orphaned symbol</span><span class="df-path">' + esc(x.qualified_name || x.key) + '</span><span class="muted small" style="margin-left:auto">' + esc(x.path || "") + "</span></div></div>"; }).join("") +
          "</div></div>";
      }
      if (!((kn.affected_concepts || []).length || (kn.affected_layers || []).length || affRevs.length || stFiles.length || stSyms.length || stRegs.length || orphF.length || orphS.length)) {
        h += '<p class="muted">No stale knowledge notes or affected reviews detected for this diff.</p>';
      }
    }

    $("view").innerHTML = h + "</div>";
    setPanel("#diff", "<h2>Commit Diff</h2>" +
      "<p><b>From:</b> <code>" + esc(cf.label || cf.short || "-") + "</code>" + (cf.indexed_at ? " (" + esc(String(cf.indexed_at).slice(0, 10)) + ")" : "") + "</p>" +
      "<p><b>To:</b> <code>" + esc(ct.label || ct.short || "-") + "</code>" + (ct.indexed_at ? " (" + esc(String(ct.indexed_at).slice(0, 10)) + ")" : "") + "</p>" +
      '<p class="small">Changed files also carry <code>+</code> / <code>~</code> markers in the left outline, and can be filtered with the <b>Diff</b> pill in Concepts, Architecture, and Files modes.</p>');
  }
  function moreModesToggle(on) {
    var m = $("more-modes"), b = $("more-modes-btn");
    if (!m || !b) return;
    if (on == null) on = m.hidden;
    m.hidden = !on;
    b.setAttribute("aria-expanded", on ? "true" : "false");
  }
  function revUpdateNavBadge() {
    var c = revStatusCounts();
    var openFlags = c.question + c.suspect + c.follow_up;
    var badge = openFlags ? '<span class="rv-badge" title="' + openFlags + ' open flags">' + openFlags + "</span>" : (c.total ? '<span class="rv-badge">' + c.total + "</span>" : "");
    var mm = $("more-modes");
    var link = mm && mm.querySelector ? mm.querySelector('a[data-mode="reviews"]') : null;
    if (link) link.innerHTML = "<span>Reviews</span>" + badge;
    var mb = $("more-modes-btn");
    if (mb) {
      var activeLbl = MORE_MODE_LABELS[MODE] || "More";
      mb.innerHTML = esc(activeLbl) + (openFlags ? ' <span class="rv-badge" title="' + openFlags + ' open flags">' + openFlags + "</span>" : "") + " &#9662;";
      if (mb.classList) mb.classList.toggle("on", !!MORE_MODE_LABELS[MODE]);
    }
  }
  function revSideMenuToggle(on) {
    var m = $("side-rev") && $("side-rev").querySelector ? $("side-rev").querySelector(".rv-menu") : null;
    var b = $("side-rev") && $("side-rev").querySelector ? $("side-rev").querySelector(".rv-chip") : null;
    if (!m || !b) return;
    if (on == null) on = m.hidden;
    m.hidden = !on;
    b.setAttribute("aria-expanded", on ? "true" : "false");
  }
  function revRenderSideChip(target) {
    var box = $("side-rev");
    if (!box) return;
    if (isMetaTarget(target)) {
      box.innerHTML = "";
      return;
    }
    var r = revPrimary(target);
    var curSt = r ? (r.status || "") : "";
    var labels = { reviewed: "&#10003; Reviewed", question: "? Question", suspect: "! Suspect", follow_up: "Follow-up" };
    var hasNote = !!(r && r.body);
    var chipLbl = curSt ? labels[curSt] : "Review";
    box.innerHTML = '<button type="button" class="rv-note-btn' + (hasNote ? " has" : "") + '" data-rvedit="' + esc(target) + '" title="' + (hasNote ? "Edit your note on this item" : "Add a note on this item") + '">' +
      RV_NOTE_SVG + "<span>" + (hasNote ? "Note" : "+ Note") + "</span></button>" +
      '<button type="button" class="rv-chip' + (curSt ? " st-" + curSt : "") + '" data-rvchip="1" aria-haspopup="true" aria-expanded="false" title="Review status and notes (r: reviewed, q: question)">' +
      chipLbl + ' &#9662;</button><div class="rv-menu" role="menu" hidden>' +
      REV_STATUSES.map(function (s) {
        return '<button type="button" role="menuitem" class="' + (curSt === s[0] ? "on" : "") + '" data-rvst="' + s[0] + '" data-rvt="' + esc(target) + '">' +
          '<span class="rv-dot st-' + s[0] + '"></span>' + s[1] + (curSt === s[0] ? " &#10003;" : "") + "</button>";
      }).join("") +
      (curSt ? '<button type="button" role="menuitem" data-rvst="" data-rvt="' + esc(target) + '">Clear status</button>' : "") +
      '<div class="rv-msep"></div>' +
      '<button type="button" role="menuitem" data-rvedit="' + esc(target) + '">' + (hasNote ? "Edit note..." : "+ Add note...") + "</button></div>";
  }
  function revNoteCardHtml(target) {
    if (isMetaTarget(target)) return "";
    var r = revPrimary(target);
    var editing = REV.editingTarget === target;
    var stale = revIsStale(r);
    var sub = revNestedNotesFor(target, true);
    var hasMain = !!(r && (r.body || (r.tags && r.tags.length) || stale));
    if (!editing && !hasMain && !sub.length) return "";
    var h = '<div class="rv-top">';
    if (editing) {
      h += '<div class="rv-note-card"><div class="rv-note-meta"><b>Your note</b></div>' +
        '<form class="rv-editor" data-rvform="' + esc(target) + '">' +
        '<textarea name="body" placeholder="Write your review note (stays in this browser unless exported)...">' + esc(r ? r.body : "") + "</textarea>" +
        '<input type="text" name="tags" placeholder="Tags (comma-separated, e.g. perf, safety)" value="' + esc(r && r.tags ? r.tags.join(", ") : "") + '">' +
        '<div class="rv-edrow"><button type="submit" class="rv-btn prim">Save note</button>' +
        '<button type="button" class="rv-btn" data-rvcancel="1">Cancel</button>' +
        (r ? '<button type="button" class="rv-btn warn" data-rvdel="' + esc(r.id) + '">Clear</button>' : "") + "</div></form></div>";
    } else if (hasMain) {
      h += '<div class="rv-note-card"><div class="rv-note-meta"><b>Your note</b><span>' + esc(String(r.updated_at || "").slice(0, 10)) + "</span>" +
        (stale ? '<span class="rv-stale">Changed since review</span>' : "") +
        '<button type="button" class="rv-btn" style="margin-left:auto" data-rvedit="' + esc(target) + '">Edit</button>' +
        '<button type="button" class="rv-btn warn" data-rvdel="' + esc(r.id) + '">Clear</button></div>' +
        (r.body ? '<p class="rv-note-text">' + esc(r.body) + "</p>" : "") +
        (r.tags && r.tags.length ? '<div class="rv-tags">' + r.tags.map(function (tg) { return '<span class="rv-tag">' + esc(tg) + "</span>"; }).join("") + "</div>" : "") + "</div>";
    }
    if (sub.length) {
      var subTitle = target.indexOf("file:") === 0 ? ("Notes in this file (" + sub.length + ")") : ("Notes in this view (" + sub.length + ")");
      h += '<div class="rv-note-card" style="' + ((editing || hasMain) ? "margin-top:8px" : "") + '">' +
        '<div class="rv-note-meta">' + RV_NOTE_SVG + "<b>" + esc(subTitle) + "</b></div>" +
        sub.slice(0, 15).map(function (x) {
          var nh = revTargetHref(x.target, x);
          var lbl = revTargetShortLabel(x.target);
          var stTag = x.status ? (' <span class="rv-tag">' + esc(x.status.replace("_", " ")) + "</span>") : "";
          return '<div class="rv-subrow"><div class="rv-subhead"><a href="' + esc(nh) + '"><b>' + esc(lbl) + "</b></a>" + stTag +
            '<button type="button" class="rv-btn" style="margin-left:auto" data-rvpopopen="' + esc(x.target) + '" data-rvpoplbl="' + esc(lbl) + '">Edit</button>' +
            '<button type="button" class="rv-btn warn" data-rvdel="' + esc(x.id) + '">Clear</button></div>' +
            (x.body ? '<p class="rv-note-text">' + esc(firstLine(x.body, 140)) + "</p>" : "") + "</div>";
        }).join("") + (sub.length > 15 ? '<p class="small muted" style="margin-top:4px"><a href="#reviews">View all ' + sub.length + " notes &rarr;</a></p>" : "") + "</div>";
    }
    return h + "</div>";
  }
  function revDotHtml(target) {
    var r = revPrimary(target);
    if (!r) return "";
    var cls = r.status ? ("st-" + r.status) : (r.body.trim() ? "st-note" : "");
    return cls ? '<span class="rv-dot ' + cls + '" title="Review: ' + esc(r.status || "note") + '"></span>' : "";
  }
  function revOutlineFilterHtml() {
    var c = revStatusCounts();
    var totalFiles = D.files.length;
    var pills = [["all", "All"], ["unreviewed", "Unreviewed"], ["flagged", "Flagged"], ["notes", "Notes"]];
    if (DIFF_FILE_COUNT > 0) pills.push(["diff", "Diff (" + DIFF_FILE_COUNT + ")"]);
    return '<div class="rv-ofilt">' +
      pills.map(function (x) {
        return '<button type="button" data-rvofilt="' + x[0] + '"' + (REV.oFilter === x[0] ? ' class="on"' : "") + ">" + x[1] + "</button>";
      }).join("") +
      '<div class="rv-oprogress">' + c.filesReviewed + " / " + plural(totalFiles, "file") + " reviewed" +
      ((c.question + c.suspect + c.follow_up) ? " &middot; " + (c.question + c.suspect + c.follow_up) + " flagged" : "") + "</div></div>";
  }
  function applyOutlineRevFilter() {
    var root = $("outline");
    if (!root || !root.querySelectorAll) return;
    var f = REV.oFilter || "all";
    if (f === "diff" && !DIFF_FILE_COUNT) f = "all";
    Array.prototype.forEach.call(root.querySelectorAll("li.file[data-rvt]"), function (li) {
      var t = li.getAttribute("data-rvt"), r = revPrimary(t), show = true;
      if (f === "unreviewed") show = !(r && r.status === "reviewed");
      else if (f === "flagged") show = !!(r && (r.status === "question" || r.status === "suspect" || r.status === "follow_up"));
      else if (f === "notes") show = !!(r && r.body && r.body.trim());
      else if (f === "diff") show = !!(t && t.indexOf("file:") === 0 && DIFF_FILE_STATUS[t.slice(5)]);
      li.classList.toggle("rv-hidden", !show);
    });
    Array.prototype.forEach.call(root.querySelectorAll("details"), function (det) {
      var wrap = det.parentNode;
      if (!wrap || !wrap.classList) return;
      if (f === "diff") {
        var hasVis = !!det.querySelector("li.file[data-rvt]:not(.rv-hidden)");
        wrap.classList.toggle("df-hidden", !hasVis);
        if (hasVis) det.open = true;
      } else {
        wrap.classList.remove("df-hidden");
      }
    });
  }
  function revPanelHtml(href, target) {
    if (isMetaTarget(target)) return "";
    var r = revPrimary(target);
    var curSt = r ? (r.status || "") : "";
    var editing = REV.editingTarget === target;
    var stale = revIsStale(r);
    var h = '<div class="rv-bar" data-rvbar="' + esc(target) + '"><div class="rv-head"><span>Review</span><div class="rv-pills">' +
      REV_STATUSES.map(function (s) {
        return '<button type="button" class="rv-pill st-' + s[0] + (curSt === s[0] ? " on" : "") +
          '" data-rvst="' + s[0] + '" data-rvt="' + esc(target) + '">' + s[1] + "</button>";
      }).join("") +
      '<button type="button" class="rv-pill" data-rvedit="' + esc(target) + '">' + (r && r.body ? "Edit note" : "+ Note") + "</button></div></div>";
    if (r && (r.body || (r.tags && r.tags.length) || stale) && !editing) {
      h += '<div class="rv-note-card"><div class="rv-note-meta"><b>Your note</b><span>' + esc(String(r.updated_at || "").slice(0, 10)) + "</span>" +
        (stale ? '<span class="rv-stale">Changed since review</span>' : "") + "</div>" +
        (r.body ? '<p class="rv-note-text">' + esc(r.body) + "</p>" : "") +
        (r.tags && r.tags.length ? '<div class="rv-tags">' + r.tags.map(function (tg) { return '<span class="rv-tag">' + esc(tg) + "</span>"; }).join("") + "</div>" : "") + "</div>";
    }
    if (editing) {
      h += '<form class="rv-editor" data-rvform="' + esc(target) + '">' +
        '<textarea name="body" placeholder="Write your review note (stays in this browser unless exported)...">' + esc(r ? r.body : "") + "</textarea>" +
        '<input type="text" name="tags" placeholder="Tags (comma-separated, e.g. perf, safety)" value="' + esc(r && r.tags ? r.tags.join(", ") : "") + '">' +
        '<div class="rv-edrow"><button type="submit" class="rv-btn prim">Save note</button>' +
        '<button type="button" class="rv-btn" data-rvcancel="1">Cancel</button>' +
        (r ? '<button type="button" class="rv-btn warn" data-rvdel="' + esc(r.id) + '">Clear</button>' : "") + "</div></form>";
    }
    return h + "</div>";
  }
  function revExportJson() {
    var payload = {
      format: "lantern-reviews-v1",
      exported_at: new Date().toISOString(),
      project: D.project.title || "",
      commit: D.project.commit || "",
      reviews: revAll(true)
    };
    var slug = (D.project.title || "lantern").toLowerCase().replace(/[^a-z0-9]+/g, "-");
    xpDownload(new Blob([JSON.stringify(payload, null, 2)], { type: "application/json" }), slug + "-reviews.json");
    logEv("export", "reviews");
  }
  function revPromptImport() {
    var inp = document.createElement("input");
    inp.type = "file";
    inp.accept = ".json,application/json";
    inp.onchange = function () {
      var file = inp.files && inp.files[0];
      if (!file) return;
      var fr = new FileReader();
      fr.onload = function () {
        try {
          var parsed = JSON.parse(String(fr.result || "{}"));
          var list = Array.isArray(parsed) ? parsed : (parsed && Array.isArray(parsed.reviews) ? parsed.reviews : null);
          if (!list) return;
          revMergeList(list);
          revPersist();
          buildOutline();
          render();
        } catch (e) { /* invalid json */ }
      };
      fr.readAsText(file);
    };
    inp.click();
  }

  function computeFallbackStats() {
    var byLang = {}, byLayer = {}, byConcept = {}, symKind = {}, fanIn = {}, fanOut = {}, totalLines = 0;
    D.files.forEach(function (f) {
      var n = lineCount(f);
      totalLines += n;
      var lg = f.lang || "other";
      byLang[lg] = byLang[lg] || { lang: lg, files: 0, lines: 0 };
      byLang[lg].files++; byLang[lg].lines += n;
      var lid = f.layer || "(unassigned)";
      byLayer[lid] = byLayer[lid] || { id: lid, title: (D.layers[lid] && D.layers[lid].title) || lid, files: 0, lines: 0 };
      byLayer[lid].files++; byLayer[lid].lines += n;
      var cid = f.concept || "(unassigned)";
      byConcept[cid] = byConcept[cid] || { id: cid, title: (D.concepts[cid] && D.concepts[cid].title) || cid, files: 0, lines: 0 };
      byConcept[cid].files++; byConcept[cid].lines += n;
    });
    var defs = 0;
    Object.keys(D.symbols).forEach(function (id) {
      var s = D.symbols[id], k = s.k || "other";
      symKind[k] = (symKind[k] || 0) + 1;
      if (s.o || s.p) defs++;
    });
    (D.fdeps || []).forEach(function (e) { fanOut[e[0]] = (fanOut[e[0]] || 0) + 1; fanIn[e[1]] = (fanIn[e[1]] || 0) + 1; });
    return {
      summary: {
        files: D.files.length, lines: totalLines, non_blank_lines: totalLines, blank_lines: 0,
        symbols: Object.keys(D.symbols).length, definitions: defs, declarations: Object.keys(D.symbols).length - defs,
        relationships: (D.fdeps || []).length, file_edges: (D.fdeps || []).length,
        concepts: Object.keys(D.concepts).length, layers: Object.keys(D.layers).length,
        layer_breaks: D.layer_breaks.length, docs: D.docs.length, equations: Object.keys(D.math || {}).length
      },
      coverage: {
        file_notes: D.files.filter(function (f) { return !!f.plain; }).length,
        symbol_notes: Object.keys(D.symbols).filter(function (id) { return !!D.symbols[id].p; }).length,
        regions: 0, stale_items: D.files.filter(function (f) { return !!f.stale; }).length, unreviewed_items: 0
      },
      languages: Object.keys(byLang).map(function (k) { return byLang[k]; }).sort(function (a, b) { return b.lines - a.lines; }),
      layers: Object.keys(byLayer).map(function (k) { return byLayer[k]; }).sort(function (a, b) { return b.lines - a.lines; }),
      concepts: Object.keys(byConcept).map(function (k) { return byConcept[k]; }).sort(function (a, b) { return b.lines - a.lines; }).slice(0, 20),
      symbols_by_kind: Object.keys(symKind).map(function (k) { return { kind: k, count: symKind[k] }; }).sort(function (a, b) { return b.count - a.count; }),
      largest_files: D.files.map(function (f) { return { path: f.path, lines: lineCount(f), lang: f.lang || "" }; }).sort(function (a, b) { return b.lines - a.lines; }).slice(0, 15),
      top_fan_in: Object.keys(fanIn).map(function (p) { return { path: p, count: fanIn[p] }; }).sort(function (a, b) { return b.count - a.count; }).slice(0, 15),
      top_fan_out: Object.keys(fanOut).map(function (p) { return { path: p, count: fanOut[p] }; }).sort(function (a, b) { return b.count - a.count; }).slice(0, 15)
    };
  }
  function fmtNum(n) { return Number(n || 0).toLocaleString(); }
  function renderStats() {
    var st = (D.stats && D.stats.summary) ? D.stats : computeFallbackStats();
    var s = st.summary || {}, cov = st.coverage || {}, rc = revStatusCounts();
    var revPct = s.files ? Math.round((rc.filesReviewed / s.files) * 100) : 0;
    var maxLang = (st.languages && st.languages[0] && st.languages[0].lines) || 1;
    var maxLayer = (st.layers && st.layers[0] && st.layers[0].lines) || 1;
    var h = '<div class="st-page"><h1>' + esc(D.project.title) + ' statistics</h1>' +
      '<p class="muted small">Computed from the indexed repository and knowledge database' +
      (D.project.commit ? " at commit " + esc(D.project.commit.slice(0, 12)) : "") + ".</p>" +
      '<div class="st-cards">' +
      [["Files", fmtNum(s.files)], ["Lines", fmtNum(s.lines)], ["Symbols", fmtNum(s.symbols)],
       ["Concepts", fmtNum(s.concepts)], ["Layers", fmtNum(s.layers)], ["Layer breaks", fmtNum(s.layer_breaks)],
       ["File notes", fmtNum(cov.file_notes)], ["Project docs", fmtNum(s.docs)]].map(function (k) {
        return '<div class="st-card"><div class="st-num">' + k[1] + '</div><div class="st-lbl">' + k[0] + "</div></div>";
      }).join("") + "</div>" +
      '<div class="st-prog"><div class="st-prog-head"><strong>Review progress</strong><span>' +
      rc.filesReviewed + " / " + fmtNum(s.files) + (s.files === 1 ? " file" : " files") + " reviewed (" + revPct + "%)" +
      ((rc.question + rc.suspect + rc.follow_up) ? " &middot; " + (rc.question + rc.suspect + rc.follow_up) + " open flags" : "") +
      ' &middot; <a href="#reviews">Open review queue</a></span></div>' +
      '<div class="st-bar"><div class="st-bar-fill" style="width:' + revPct + '%"></div></div></div>' +
      '<div class="st-grid">' +
      '<div class="st-box"><h2>Languages</h2><table class="st-tbl"><thead><tr><th>Language</th><th class="num">Files</th><th class="num">Lines</th><th>Share</th></tr></thead><tbody>' +
      (st.languages || []).map(function (x) {
        var w = Math.max(2, Math.round((x.lines / maxLang) * 100));
        return "<tr><td>" + esc(x.lang) + '</td><td class="num">' + fmtNum(x.files) + '</td><td class="num">' + fmtNum(x.lines) +
          '</td><td><div class="st-bar"><div class="st-bar-fill" style="width:' + w + '%"></div></div></td></tr>';
      }).join("") + "</tbody></table></div>" +
      '<div class="st-box"><h2>Symbols by kind</h2><table class="st-tbl"><thead><tr><th>Kind</th><th class="num">Count</th></tr></thead><tbody>' +
      (st.symbols_by_kind || []).slice(0, 12).map(function (x) {
        return "<tr><td>" + esc(x.kind) + '</td><td class="num">' + fmtNum(x.count) + "</td></tr>";
      }).join("") + "</tbody></table></div></div>" +
      '<div class="st-grid">' +
      '<div class="st-box"><h2>Layers by size</h2><table class="st-tbl"><thead><tr><th>Layer</th><th class="num">Files</th><th class="num">Lines</th><th>Size</th></tr></thead><tbody>' +
      (st.layers || []).slice(0, 15).map(function (x) {
        var w = Math.max(2, Math.round((x.lines / maxLayer) * 100));
        var lbl = D.layers[x.id] ? '<a href="#l/' + esc(x.id) + '">' + esc(x.title) + "</a>" : esc(x.title);
        return "<tr><td>" + lbl + '</td><td class="num">' + fmtNum(x.files) + '</td><td class="num">' + fmtNum(x.lines) +
          '</td><td><div class="st-bar"><div class="st-bar-fill" style="width:' + w + '%"></div></div></td></tr>';
      }).join("") + "</tbody></table></div>" +
      '<div class="st-box"><h2>Knowledge coverage</h2><table class="st-tbl"><tbody>' +
      [["Files with notes", fmtNum(cov.file_notes) + " / " + fmtNum(s.files)],
       ["Symbols with notes", fmtNum(cov.symbol_notes)],
       ["Code regions", fmtNum(cov.regions)],
       ["Stale items", fmtNum(cov.stale_items)],
       ["Equations", fmtNum(s.equations)],
       ["File dependency edges", fmtNum(s.file_edges)]].map(function (r) {
        return "<tr><td>" + r[0] + '</td><td class="num"><b>' + r[1] + "</b></td></tr>";
      }).join("") + "</tbody></table></div></div>" +
      '<div class="st-grid">' +
      '<div class="st-box"><h2>Most referenced files (fan-in)</h2><table class="st-tbl"><thead><tr><th>File</th><th class="num">Callers</th></tr></thead><tbody>' +
      (st.top_fan_in || []).slice(0, 10).map(function (x) {
        return '<tr><td><a href="#f/' + esc(x.path) + '"><code>' + esc(x.path) + '</code></a></td><td class="num">' + fmtNum(x.count) + "</td></tr>";
      }).join("") + "</tbody></table></div>" +
      '<div class="st-box"><h2>Largest files</h2><table class="st-tbl"><thead><tr><th>File</th><th class="num">Lines</th></tr></thead><tbody>' +
      (st.largest_files || []).slice(0, 10).map(function (x) {
        return '<tr><td><a href="#f/' + esc(x.path) + '"><code>' + esc(x.path) + '</code></a></td><td class="num">' + fmtNum(x.lines) + "</td></tr>";
      }).join("") + "</tbody></table></div></div></div>";
    $("view").innerHTML = h;
    setPanel("#stats", "<h2>Statistics</h2><p>Summary counts for files, lines, symbols, layers, dependencies, knowledge coverage, and your local review progress.</p>" +
      '<p class="small"><a href="#reviews">View your review notes &amp; flags</a></p>');
  }

  function renderDocLink(labelHtml, rawHref, basePath) {
    var clean = String(rawHref || "").trim();
    if (/^https?:/i.test(clean)) return '<a href="' + esc(clean) + '" target="_blank" rel="noopener noreferrer">' + labelHtml + "</a>";
    var rel = clean.split("#")[0].replace(/^\.\//, "");
    if (basePath && rel && rel.indexOf("/") < 0 && basePath.indexOf("/") >= 0) {
      var dir = basePath.slice(0, basePath.lastIndexOf("/") + 1);
      if (DOCS_BY_PATH[dir + rel]) rel = dir + rel;
    }
    if (DOCS_BY_PATH[rel]) return '<a href="#doc/' + esc(rel) + '">' + labelHtml + "</a>";
    if (FILES[rel]) return '<a href="#f/' + esc(rel) + '">' + labelHtml + "</a>";
    return labelHtml;
  }
  function renderDocInline(s, basePath) {
    var src = String(s || ""), out = "", i = 0, n = src.length;
    while (i < n) {
      var ch = src.charAt(i);
      // Inline code span: contents are escaped verbatim and never italicized/linkified
      if (ch === "`") {
        var endC = src.indexOf("`", i + 1);
        if (endC > i) {
          out += "<code>" + esc(src.slice(i + 1, endC)) + "</code>";
          i = endC + 1;
          continue;
        }
      }
      // Markdown image ![alt](url) -> offline-safe alt/link label
      if (ch === "!" && src.charAt(i + 1) === "[") {
        var mImg = /^!\[([^\]]*)\]\(([^)\s]+)(?:\s+"[^"]*")?\)/.exec(src.slice(i));
        if (mImg) {
          var alt = mImg[1] ? esc(mImg[1]) : esc(mImg[2]);
          out += renderDocLink(alt, mImg[2], basePath);
          i += mImg[0].length;
          continue;
        }
      }
      // Markdown link [label](url) including linked badges [![alt](img)](url)
      if (ch === "[") {
        var mLnk = /^\[(!\[[^\]]*\]\([^)\s]+(?:\s+"[^"]*")?\)|[^\]]+)\]\(([^)\s]+)(?:\s+"[^"]*")?\)/.exec(src.slice(i));
        if (mLnk) {
          var lblSrc = mLnk[1];
          var mBadge = /^!\[([^\]]*)\]\(([^)\s]+)(?:\s+"[^"]*")?\)$/.exec(lblSrc);
          var lblHtml = mBadge ? esc(mBadge[1] || mBadge[2]) : renderDocInline(lblSrc, basePath);
          out += renderDocLink(lblHtml, mLnk[2], basePath);
          i += mLnk[0].length;
          continue;
        }
      }
      // Bold **...**
      if (ch === "*" && src.charAt(i + 1) === "*") {
        var endB = src.indexOf("**", i + 2);
        if (endB > i + 2) {
          out += "<strong>" + renderDocInline(src.slice(i + 2, endB), basePath) + "</strong>";
          i = endB + 2;
          continue;
        }
      }
      // Italic *...* (only outside word boundaries, never spanning into backtick code)
      if (ch === "*" && src.charAt(i + 1) !== " " && src.charAt(i + 1) !== "*" && (i === 0 || !/[A-Za-z0-9_]/.test(src.charAt(i - 1)))) {
        var endI = -1, inBt = false;
        for (var j = i + 1; j < n; j++) {
          var cj = src.charAt(j);
          if (cj === "`") { inBt = !inBt; continue; }
          if (!inBt && cj === "*" && src.charAt(j - 1) !== " " && src.charAt(j + 1) !== "*" && (j + 1 >= n || !/[A-Za-z0-9_]/.test(src.charAt(j + 1)))) {
            endI = j;
            break;
          }
        }
        if (endI > i + 1) {
          out += "<em>" + renderDocInline(src.slice(i + 1, endI), basePath) + "</em>";
          i = endI + 1;
          continue;
        }
      }
      out += esc(ch);
      i += 1;
    }
    return out;
  }
  function splitPipeRow(ln) {
    var s = ln.trim().replace(/^\|/, "").replace(/(^|[^\\])\|$/, "$1");
    var cells = [], cur = "", inBt = false;
    for (var i = 0; i < s.length; i++) {
      var ch = s.charAt(i);
      if (ch === "\\" && i + 1 < s.length && s.charAt(i + 1) === "|") {
        cur += "|";
        i++;
        continue;
      }
      if (ch === "`") { inBt = !inBt; cur += ch; continue; }
      if (ch === "|" && !inBt) { cells.push(cur.trim()); cur = ""; continue; }
      cur += ch;
    }
    cells.push(cur.trim());
    return cells;
  }
  function isPipeSep(ln) {
    var s = ln.trim();
    return s.indexOf("|") >= 0 && /^\|?(?:\s*:?-+:?\s*\|)+\s*:?-+:?\s*\|?$/.test(s);
  }
  function renderDocMd(text, docPath) {
    var lines = String(text || "").replace(/\r\n/g, "\n").split("\n");
    var out = [], inCode = false, codeBuf = [], listTag = "", para = [];
    function flushPara() {
      if (!para.length) return;
      out.push("<p>" + renderDocInline(para.join(" "), docPath) + "</p>");
      para = [];
    }
    function flushList() {
      if (!listTag) return;
      out.push("</" + listTag + ">");
      listTag = "";
    }
    for (var i = 0; i < lines.length; i++) {
      var ln = lines[i];
      if (/^```/.test(ln.trim())) {
        flushPara(); flushList();
        if (inCode) { out.push("<pre><code>" + esc(codeBuf.join("\n")) + "</code></pre>"); codeBuf = []; inCode = false; }
        else { inCode = true; }
        continue;
      }
      if (inCode) { codeBuf.push(ln); continue; }
      var nxt = i + 1 < lines.length ? lines[i + 1].trim() : "";
      // GFM pipe table
      if (ln.indexOf("|") >= 0 && isPipeSep(nxt)) {
        flushPara(); flushList();
        var headers = splitPipeRow(ln);
        var rows = [];
        i += 2;
        while (i < lines.length && lines[i].trim() && lines[i].indexOf("|") >= 0) {
          rows.push(splitPipeRow(lines[i]));
          i++;
        }
        i--;
        out.push("<table><thead><tr>" + headers.map(function (c) { return "<th>" + renderDocInline(c, docPath) + "</th>"; }).join("") +
          "</tr></thead><tbody>" + rows.map(function (rw) {
            return "<tr>" + headers.map(function (_h, ci) { return "<td>" + renderDocInline(rw[ci] || "", docPath) + "</td>"; }).join("") + "</tr>";
          }).join("") + "</tbody></table>");
        continue;
      }
      if (ln.trim() && (/^={3,}$/.test(nxt) || /^-{3,}$/.test(nxt))) {
        flushPara(); flushList();
        var slv = nxt.charAt(0) === "=" ? 1 : 2;
        out.push("<h" + slv + ">" + renderDocInline(ln.trim(), docPath) + "</h" + slv + ">");
        i++;
        continue;
      }
      var hm = /^(#{1,4})\s+(.+)$/.exec(ln);
      if (hm) { flushPara(); flushList(); var lv = hm[1].length; out.push("<h" + lv + ">" + renderDocInline(hm[2].trim(), docPath) + "</h" + lv + ">"); continue; }
      if (/^>\s?/.test(ln)) { flushPara(); flushList(); out.push("<blockquote>" + renderDocInline(ln.replace(/^>\s?/, ""), docPath) + "</blockquote>"); continue; }
      if (/^\s*[-*+]\s+/.test(ln)) {
        flushPara();
        if (listTag !== "ul") { flushList(); out.push("<ul>"); listTag = "ul"; }
        out.push("<li>" + renderDocInline(ln.replace(/^\s*[-*+]\s+/, ""), docPath) + "</li>");
        continue;
      }
      if (/^\s*\d+\.\s+/.test(ln)) {
        flushPara();
        if (listTag !== "ol") { flushList(); out.push("<ol>"); listTag = "ol"; }
        out.push("<li>" + renderDocInline(ln.replace(/^\s*\d+\.\s+/, ""), docPath) + "</li>");
        continue;
      }
      if (/^[-*_]{3,}\s*$/.test(ln.trim())) { flushPara(); flushList(); out.push("<hr>"); continue; }
      if (!ln.trim()) { flushPara(); flushList(); continue; }
      para.push(ln.trim());
    }
    if (inCode) out.push("<pre><code>" + esc(codeBuf.join("\n")) + "</code></pre>");
    flushPara(); flushList();
    return out.join("\n");
  }
  function renderDocs() {
    if (!D.docs.length) {
      $("view").innerHTML = '<div class="doc-page"><h1>Project documentation</h1><p class="muted">No repository documentation files were found when this database was built.</p></div>';
      setPanel("#docs", "<h2>Docs</h2><p>Repository documentation files (README, docs/*.md) appear here when present.</p>");
      return;
    }
    $("view").innerHTML = '<div class="doc-page"><h1>Project documentation</h1>' +
      '<p class="muted small">' + plural(D.docs.length, "document") + ' captured from the repository.</p>' +
      '<div class="doc-list">' + D.docs.map(function (doc) {
        var kb = Math.max(1, Math.round((doc.size || 0) / 1024));
        return '<a class="doc-card" href="#doc/' + esc(doc.path) + '"><div class="doc-t">' + revDotHtml("doc:" + doc.path) + esc(doc.title || doc.path) +
          '</div><div class="doc-p">' + esc(doc.path) + " &middot; " + kb + " KB</div></a>";
      }).join("") + "</div></div>";
    setPanel("#docs", "<h2>Project documentation</h2><p>Select any document to read it in place. Links to other repository docs and source files open directly inside Lantern.</p>");
  }
  function renderDoc(path) {
    var doc = DOCS_BY_PATH[path];
    if (!doc) { renderDocs(); return; }
    var body = doc.kind === "markdown" ? renderDocMd(doc.text || "", doc.path) : ("<pre>" + esc(doc.text || "") + "</pre>");
    $("view").innerHTML = '<div class="doc-page"><p class="small"><a href="#docs">&larr; All project docs</a> &middot; <code>' + esc(doc.path) + "</code></p>" +
      '<article class="doc-body">' + body + "</article></div>";
    setPanel("#doc/" + doc.path, "<h2>" + esc(doc.title || doc.path) + '</h2><p class="small"><code>' + esc(doc.path) + "</code> &middot; " +
      esc(doc.kind || "text") + " &middot; " + Math.max(1, Math.round((doc.size || 0) / 1024)) + " KB</p>");
  }
  function renderReviewsListHtml() {
    var statusRank = { suspect: 0, question: 1, follow_up: 2, reviewed: 3 };
    var qToks = String(REV.qSearch || "").toLowerCase().trim().split(/\s+/).filter(Boolean);
    var list = revAll(false).filter(function (r) {
      if (REV.qFilter === "stale") { if (!revIsStale(r)) return false; }
      else if (REV.qFilter !== "all" && r.status !== REV.qFilter) return false;
      if (qToks.length) {
        var stRaw = String(r.status || "");
        var hay = (String(r.target || "") + " " + revTargetShortLabel(r.target) + " " + stRaw + " " + stRaw.replace(/_/g, " ") + " " + stRaw.replace(/_/g, "-") + " " + (r.tags || []).join(" ") + " " + String(r.body || "")).toLowerCase();
        for (var i = 0; i < qToks.length; i++) if (hay.indexOf(qToks[i]) < 0) return false;
      }
      return true;
    });
    if (REV.qSort === "status") {
      list.sort(function (a, b) {
        var ra = a.status in statusRank ? statusRank[a.status] : 4;
        var rb = b.status in statusRank ? statusRank[b.status] : 4;
        return ra - rb || String(a.target).localeCompare(String(b.target));
      });
    } else if (REV.qSort === "location") {
      list.sort(function (a, b) { return String(a.target).localeCompare(String(b.target)); });
    }
    if (!list.length) {
      return '<p class="muted">' + (qToks.length ? "No review notes match your filter." : "No matching review notes yet. Open any file, symbol, concept, layer, or equation and use the Review bar (or right-click any line, or press <kbd>r</kbd> / <kbd>q</kbd>).") + "</p>";
    }
    return '<div class="rv-qlist">' + list.map(function (r) {
      var href = revTargetHref(r.target, r);
      var st = revIsStale(r);
      var mv = r.reanchored_to && r.reanchored_to.from_line ? ('<a class="rv-moved" href="' + esc(href) + '">Moved L' + r.reanchored_to.from_line + " &rarr; L" + r.reanchored_to.start_line + "</a>") : "";
      return '<div class="rv-qitem"><div class="rv-qhead"><a href="' + esc(href) + '">' + esc(r.target) + "</a>" +
        REV_STATUSES.map(function (s) {
          return '<button type="button" class="rv-pill st-' + s[0] + (r.status === s[0] ? " on" : "") + '" data-rvst="' + s[0] + '" data-rvt="' + esc(r.target) + '">' + s[1] + "</button>";
        }).join("") +
        mv + (st ? '<span class="rv-stale">Changed since review</span>' : "") +
        '<span class="muted small" style="margin-left:auto">' + esc(String(r.updated_at || "").slice(0, 10)) + '</span>' +
        '<button type="button" class="rv-btn warn" data-rvdel="' + esc(r.id) + '">Remove</button></div>' +
        (r.body ? '<p class="rv-qbody">' + esc(r.body) + "</p>" : "") +
        (r.tags && r.tags.length ? '<div class="rv-tags">' + r.tags.map(function (tg) { return '<span class="rv-tag">' + esc(tg) + "</span>"; }).join("") + "</div>" : "") + "</div>";
    }).join("") + "</div>";
  }
  function renderReviews() {
    var c = revStatusCounts();
    var pct = D.files.length ? Math.round((c.filesReviewed / D.files.length) * 100) : 0;
    var h = '<div class="rv-page"><h1>Review notes &amp; flags</h1>' +
      '<p class="muted small">Stored locally in this browser. Never mixed into generated knowledge; export to JSON or merge into a knowledge database when ready.</p>' +
      '<div class="st-prog"><div class="st-prog-head"><strong>' + c.filesReviewed + " of " + plural(D.files.length, "file") + " reviewed (" + pct + "%)</strong>" +
      '<span>' + c.question + " questions &middot; " + c.suspect + " suspect &middot; " + c.follow_up + " follow-up" +
      (c.stale ? " &middot; " + c.stale + " changed" : "") + "</span></div>" +
      '<div class="st-bar"><div class="st-bar-fill" style="width:' + pct + '%"></div></div></div>' +
      '<div class="rv-toolbar"><div class="rv-pills">' +
      [["all", "All (" + c.total + ")"], ["question", "Question (" + c.question + ")"], ["suspect", "Suspect (" + c.suspect + ")"],
       ["follow_up", "Follow-up (" + c.follow_up + ")"], ["reviewed", "Reviewed (" + c.reviewed + ")"], ["stale", "Changed (" + c.stale + ")"]].map(function (x) {
        return '<button type="button" class="rv-pill' + (REV.qFilter === x[0] ? " on st-" + (x[0] === "all" ? "question" : x[0]) : "") + '" data-rvqfilt="' + x[0] + '">' + x[1] + "</button>";
      }).join("") + '</div><input type="search" class="rv-qsearch" data-rvqsearch="1" placeholder="Filter notes by text, path, or tag..." aria-label="Filter review notes" value="' + esc(REV.qSearch || "") + '"><div class="rv-sort"><span>Sort:</span>' +
      [["recent", "Recent"], ["status", "Status"], ["location", "Location"]].map(function (x) {
        return '<button type="button" class="rv-pill' + (REV.qSort === x[0] ? " on st-question" : "") + '" data-rvqsort="' + x[0] + '">' + x[1] + "</button>";
      }).join("") + '</div><div class="rv-edrow"><button type="button" class="rv-btn" data-xp="reviews-export">Export JSON</button><button type="button" class="rv-btn" data-xp="reviews-import">Import JSON</button></div></div>';
    h += '<div id="rv-qlist-wrap">' + renderReviewsListHtml() + "</div>";
    $("view").innerHTML = h + "</div>";
    setPanel("#reviews", "<h2>Review workflow</h2><p>Mark items as <b>Reviewed</b>, <b>Question</b>, <b>Suspect</b>, or <b>Follow-up</b> and attach your own notes as you read across sittings.</p>" +
      "<p class=\"small\">Keys: <kbd>r</kbd> toggles Reviewed on the current item; <kbd>q</kbd> opens the note box flagged as Question. Right-click any code line or diagram item to annotate it directly.</p>");
  }

  function applyChunk(src, payload) {
    if (!payload) {
      CHUNK_ERR[src] = true;
    } else if (payload.kind === "view" && D.views[payload.key]) {
      var v = D.views[payload.key], vf = payload.fields || { svg: payload.svg || "" };
      Object.keys(vf).forEach(function (k) { v[k] = vf[k]; });
      delete v._c;
    } else if (payload.kind === "file" && FILES[payload.path]) {
      var f = FILES[payload.path], fields = payload.fields || {};
      Object.keys(fields).forEach(function (k) { f[k] = fields[k]; });
      delete f._c;
      IMLINES = null;
    } else if (payload.kind === "doc" && DOCS_BY_PATH[payload.path]) {
      DOCS_BY_PATH[payload.path].text = payload.text || "";
      delete DOCS_BY_PATH[payload.path]._c;
    } else if (payload.kind === "diff" && payload.patches && D.diff && D.diff.files) {
      ["modified", "renamed"].forEach(function (bk) {
        (D.diff.files[bk] || []).forEach(function (item) {
          if (item && payload.patches[item.path] != null) item.patch = payload.patches[item.path];
        });
      });
      delete D.diff._c;
    } else if (payload.kind === "math" && payload.math) {
      Object.keys(payload.math).forEach(function (lbl) {
        if (D.math[lbl]) {
          var mf = payload.math[lbl];
          Object.keys(mf).forEach(function (k) { D.math[lbl][k] = mf[k]; });
          delete D.math[lbl]._c;
        }
      });
    }
    if (payload) CHUNK_DONE[src] = true;
    var cbs = CHUNK_WAIT[src] || [];
    delete CHUNK_WAIT[src];
    cbs.forEach(function (fn) { fn(); });
  }
  window.__LANTERN_CHUNK__ = applyChunk;
  function loadChunks(srcs, done) {
    var todo = srcs.filter(function (s, i, a) { return s && !CHUNK_DONE[s] && !CHUNK_ERR[s] && a.indexOf(s) === i; });
    if (!todo.length) { done(); return; }
    var left = todo.length;
    function one() { if (--left === 0) done(); }
    todo.forEach(function (src) {
      if (CHUNK_WAIT[src]) { CHUNK_WAIT[src].push(one); return; }
      CHUNK_WAIT[src] = [one];
      var sc = document.createElement("script");
      sc.src = src;
      sc.onerror = function () { applyChunk(src, null); };
      (document.head || document.body).appendChild(sc);
    });
  }
  function pushMathChunks(out, labels) {
    (labels || []).forEach(function (l) {
      var m = D.math && D.math[l];
      if (m && m._c && !CHUNK_ERR[m._c]) out.push(m._c);
    });
  }
  function pushFileMathChunks(out, f) {
    if (!f) return;
    pushMathChunks(out, f.math || f.m);
    (SYMS_BY_FILE[f.i] || []).forEach(function (s) { pushMathChunks(out, s.m); });
    (f.regions || []).forEach(function (rg) { pushMathChunks(out, rg.m); });
  }
  function chunkListForLookup(k) {
    if (!D._chunked || !k) return [];
    var out = [], a = lkArg(k), kd = lkKind(k), x;
    if (kd === "eq") {
      pushMathChunks(out, [a]);
      eqImpl(a).forEach(function (y) {
        if (y.line) {
          var p = lkSplit(lkArg(y.k), ":");
          if (FILES[p[0]] && FILES[p[0]]._c && !CHUNK_ERR[FILES[p[0]]._c]) out.push(FILES[p[0]]._c);
        }
      });
    } else if (kd === "f" && FILES[a]) {
      if (FILES[a]._c && !CHUNK_ERR[FILES[a]._c]) out.push(FILES[a]._c);
      pushFileMathChunks(out, FILES[a]);
    } else if (kd === "s" && D.symbols[a]) {
      var sf = D.files[D.symbols[a].f];
      if (sf && sf._c && !CHUNK_ERR[sf._c]) out.push(sf._c);
      pushMathChunks(out, D.symbols[a].m);
      if (sf) pushFileMathChunks(out, sf);
    } else if (kd === "n") {
      x = lkSplit(a, ":");
      if (FILES[x[0]] && FILES[x[0]]._c && !CHUNK_ERR[FILES[x[0]]._c]) out.push(FILES[x[0]]._c);
    } else if (kd === "r" || kd === "m") {
      x = lkSplit(a, "#");
      var rf = FILES[x[0]];
      if (rf && rf._c && !CHUNK_ERR[rf._c]) out.push(rf._c);
      if (kd === "r" && rf && rf.regions && rf.regions[x[1]]) pushMathChunks(out, rf.regions[x[1]].m);
      if (kd === "m" && rf && rf.sm && rf.sm[x[1]] && rf.sm[x[1]].m) pushMathChunks(out, [rf.sm[x[1]].m]);
    } else if (kd === "c" && D.concepts[a]) {
      pushMathChunks(out, D.concepts[a].math || D.concepts[a].m);
    }
    return out.filter(function (src) { return src && !CHUNK_DONE[src] && !CHUNK_ERR[src]; });
  }
  function neededChunks(r) {
    if (!D._chunked) return [];
    var out = [], v = null;
    if (r.t === "top") {
      if (vopt("everything") === "on" && D.views["*"] && D.views["*"]._c) out.push(D.views["*"]._c);
      v = D.views[SINGLE_ROOT ? "c/" + SINGLE_ROOT : ""] || D.views[""];
    } else if (r.t === "layers") { v = D.views.L; }
    else if (r.t === "layer") { v = D.views["l/" + r.id]; }
    else if (r.t === "concept") {
      if (r.id === SINGLE_ROOT && vopt("everything") === "on" && D.views["*"] && D.views["*"]._c) out.push(D.views["*"]._c);
      v = D.views["c/" + r.id];
      if (D.concepts[r.id]) pushMathChunks(out, D.concepts[r.id].math || D.concepts[r.id].m);
    } else if (r.t === "folder") { v = D.views["d/" + r.path]; }
    else if (r.t === "file" || r.t === "code" || r.t === "raw") {
      var f = FILES[r.path];
      if (f && f._c) out.push(f._c);
      pushFileMathChunks(out, f);
    } else if (r.t === "doc") {
      var docObj = DOCS_BY_PATH[r.path];
      if (docObj && docObj._c) out.push(docObj._c);
    } else if (r.t === "diff") {
      if (D.diff && D.diff._c) out.push(D.diff._c);
    } else if (r.t === "eq") {
      pushMathChunks(out, [r.id]);
    } else if (r.t === "symbol") {
      var s = D.symbols[r.id], sf = s && D.files[s.f];
      if (sf && sf._c) out.push(sf._c);
      if (s) pushMathChunks(out, s.m);
      pushFileMathChunks(out, sf);
    }
    if (v && v._c) out.push(v._c);
    return out.filter(function (src) { return src && !CHUNK_DONE[src] && !CHUNK_ERR[src]; });
  }
  function renderEqPage(label) {
    var e = D.math && D.math[label];
    var title = e ? (e.kind === "section" ? (e.section || label) : eqName(e.target || label)) : eqName(label);
    var impl = eqImpl(label);
    var bodyHtml = !e
      ? '<p class="muted">Equation not found in this snapshot.</p>'
      : (e.kind === "section"
        ? '<p class="muted">' + esc((e.number ? "Section " + e.number + ": " : "") + (e.section || label)) + (D.pdf ? " &middot; " + pdfLink(e) : "") + "</p>"
        : eqBlock(label));
    var h = '<div class="doc-page"><h1>' + esc(title) + '</h1><p class="small muted"><code>' + esc(label) + "</code></p>" +
      bodyHtml +
      (impl.length ? '<h3>Implemented in (' + impl.length + ')</h3><ul class="plain">' + impl.map(function (y) {
        return "<li>" + lkA(y.k, esc(y.name || y.k)) + (y.where ? ' <span class="muted small">' + esc(y.where) + "</span>" : "") + "</li>";
      }).join("") + "</ul>" : "") + "</div>";
    var v = $("view");
    v.classList.remove("codemode", "dmode");
    v.classList.toggle("cvdoc", isCanvas());
    v.innerHTML = h;
    eqFit(v);
    CODE = null; DG = null;
    setPanel("#eq/" + label, "<h2>" + esc(title) + "</h2><p class=\"small muted\">" + (e && e.kind === "section" ? "Notes section" : "Equation") + " <code>" + esc(label) + "</code></p>");
  }

  // ------------------------------------------------------------------ main
  var CODE = null;
  var ROUTE_LISTENERS = [];
  var PENDING_AI_HL = null;
  function clearAiHighlights() {
    var v = $("view");
    if (!v || !v.querySelectorAll) return;
    Array.prototype.forEach.call(v.querySelectorAll("tr.ai-hl"), function (tr) {
      if (tr.classList) tr.classList.remove("ai-hl");
    });
  }
  function applyAiHighlight(startLine, endLine) {
    clearAiHighlights();
    var v = $("view");
    if (!v || !v.querySelectorAll) return;
    var lo = Math.max(1, parseInt(startLine, 10) || 1);
    var hi = Math.max(lo, parseInt(endLine, 10) || lo);
    var rows = v.querySelectorAll("table.code tr[data-n], .codetable tr[data-l]");
    var first = null;
    Array.prototype.forEach.call(rows, function (tr) {
      var n = parseInt(tr.getAttribute("data-n") || tr.getAttribute("data-l"), 10);
      if (n >= lo && n <= hi) {
        if (tr.classList) tr.classList.add("ai-hl");
        if (!first) first = tr;
      }
    });
    if (!first && document.getElementById) first = document.getElementById("L" + lo);
    if (first) {
      var sc = v.querySelector && v.querySelector(".codescroll");
      if (sc && first.offsetTop != null) sc.scrollTop = Math.max(0, first.offsetTop - 48);
      else if (first.scrollIntoView) first.scrollIntoView({ block: "center" });
    }
  }
  function render() {
    var gen = ++RENDER_GEN;
    var r = parse(location.hash);
    if (r.t === "tours" && r.startId && tourStartById(r.startId, true)) return;
    if (D._chunked) {
      var need = neededChunks(r);
      if (need.length) {
        loadChunks(need, function () { if (gen === RENDER_GEN) render(); });
        return;
      }
    }
    var c = chain(r);
    MODE = modeOf(r);  // an address opened directly selects its own tab and outline
    tipHide();
    renderCrumbs(c, r);
    if (outlineMode !== MODE) buildOutline();
    markOutline(c, r);
    Array.prototype.forEach.call($("modes").querySelectorAll("a"), function (a) {
      a.classList.toggle("on", a.getAttribute("data-mode") === MODE);
    });
    if ($("more-modes") && $("more-modes").querySelectorAll) {
      Array.prototype.forEach.call($("more-modes").querySelectorAll("a"), function (a) {
        a.classList.toggle("on", a.getAttribute("data-mode") === MODE);
      });
    }
    revUpdateNavBadge();
    $("view").scrollTop = 0;
    $("panel").scrollTop = 0;
    if (CV_RO) { try { CV_RO.disconnect(); } catch (e) { /* ignore */ } CV_RO = null; }
    CV = null;
    FLOW_REDRAW = null;
    if ($("view").classList) $("view").classList.remove("cvmode", "cvdoc", "ixmode", "archmode", "atrace");
    if (r.t === "top") renderTop();
    else if (r.t === "layers") renderLayers(r);
    else if (r.t === "layer") renderLayer(r.id);
    else if (r.t === "concept") renderConcept(r.id);
    else if (r.t === "folder") renderFolder(r.path);
    else if (r.t === "index") renderIndex();
    else if (r.t === "stats") renderStats();
    else if (r.t === "docs") renderDocs();
    else if (r.t === "doc") renderDoc(r.path);
    else if (r.t === "reviews") renderReviews();
    else if (r.t === "diff") renderDiff();
    else if (r.t === "trace") renderTrace(r);
    else if (r.t === "tours") renderTours(r);
    else if (r.t === "eq") renderEqPage(r.id);
    else if (r.t === "file" || r.t === "code" || r.t === "raw") {
      renderCode(FILES[r.path], r.t === "code" ? r.line : 0, null, r.t === "raw");
      setPanel("#f/" + r.path, filePanel(FILES[r.path]));
    } else if (r.t === "missing") renderMissing(r); else if (r.t === "symbol") {
      var s = D.symbols[r.id];
      renderCode(D.files[s.f], 0, s, false, !!r.flow);
      setPanel("#s/" + r.id, symbolPanel(s));
    }
    var last = c[c.length - 1];
    document.title = (last && last.label !== D.project.title ? last.label + " | " : "") + D.project.title + " | Lantern";
    var prev = lastHash;
    lastHash = location.hash || "#";
    afterRender(prev);
    paintView();
    paint($("crumbs"));
    paint($("outline"));
    applySheet();
    logEv("view", location.hash || "#", { level: levelName(r) });
    if (PENDING_AI_HL) {
      var hl = PENDING_AI_HL;
      PENDING_AI_HL = null;
      if (CODE && CODE.f && CODE.f.path === hl.path) applyAiHighlight(hl.start, hl.end);
    }
    var curHash = location.hash || "#";
    for (var ri = 0; ri < ROUTE_LISTENERS.length; ri++) {
      try { ROUTE_LISTENERS[ri](curHash); } catch (e) { /* listener error */ }
    }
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
      if (isCanvas()) return;
      zoomAt(e.clientX, e.clientY, e.scale / g0);
      g0 = e.scale;
    });
    v.addEventListener("mousedown", function (e) {
      var d = zoomBox();
      if (!d || e.button !== 0 || !d.contains(e.target)) return;
      if (e.target && e.target.closest && e.target.closest(".rv-pin")) return;
      Z.drag = { x: e.clientX, y: e.clientY, zx: Z.x, zy: Z.y };
      Z.moved = false;
    });
    v.addEventListener("mouseover", function (e) {
      if (e.target && e.target.closest && e.target.closest(".rv-pin, .cfg-note-pin")) tipHide();
    });
    v.addEventListener("contextmenu", function (e) {
      // Yield to assistant.js unified context menu when loaded (avoids two stacked popups)
      if (typeof window !== "undefined" && window.__LANTERN_ASSIST_CTX__) return;
      if (e.shiftKey) return;
      var t = e.target;
      if (!t || !t.closest) return;
      var cfgN = t.closest(".cfg-node");
      if (cfgN && CODE && CODE.f) {
        var ca = +cfgN.getAttribute("data-a") || 0, cb = +(cfgN.getAttribute("data-note-b") || cfgN.getAttribute("data-b")) || ca;
        if (ca) {
          e.preventDefault();
          e.stopPropagation();
          var cTgt = (cb > ca) ? ("region:" + CODE.f.path + ":" + ca + "-" + cb) : ("file:" + CODE.f.path + ":" + ca);
          var cLbl = base(CODE.f.path) + " L" + ca + (cb > ca ? "-" + cb : "");
          revOpenPopover(cTgt, cLbl, { x: e.clientX + 6, y: e.clientY + 6 }, revLineAnchorFor(CODE.f.path, ca, cb));
          return;
        }
      }
      var gn = t.closest(".diagram g.node");
      if (gn && !gn.classList.contains("esc")) {
        var nh = hrefOf(gn);
        var nt = nh ? tid(nh) : "";
        if (nt && !isMetaTarget(nt) && nt !== "top") {
          e.preventDefault();
          e.stopPropagation();
          var nd = DG && DG.nodes ? DG.nodes.filter(function (x) { return x.g === gn; })[0] : null;
          revOpenPopover(nt, (nd && nd.data && nd.data.label) || revTargetShortLabel(nt), { x: e.clientX + 6, y: e.clientY + 6 }, null);
          return;
        }
      }
      var tile = t.closest("a.tile[href]");
      if (tile) {
        var th = tile.getAttribute("href"), tt = th ? tid(th) : "";
        if (tt && !isMetaTarget(tt)) {
          e.preventDefault();
          e.stopPropagation();
          var tn = tile.querySelector(".tn");
          revOpenPopover(tt, (tn && tn.textContent) || revTargetShortLabel(tt), { x: e.clientX + 6, y: e.clientY + 6 }, null);
          return;
        }
      }
      var rvtEl = t.closest("[data-rvt]");
      if (rvtEl) {
        var rt0 = rvtEl.getAttribute("data-rvt");
        if (rt0 && !isMetaTarget(rt0)) {
          e.preventDefault();
          e.stopPropagation();
          revOpenPopover(rt0, revTargetShortLabel(rt0), { x: e.clientX + 6, y: e.clientY + 6 }, null);
        }
      }
    });
    window.addEventListener("mousemove", function (e) {
      if (CV && CV.drag) {
        var cdx = e.clientX - CV.drag.x, cdy = e.clientY - CV.drag.y;
        if (!CV.moved && Math.abs(cdx) + Math.abs(cdy) < 5) return;
        CV.moved = true;
        CV.atFit = false;
        cvSet({ x: CV.drag.vx - cdx / CV.k, y: CV.drag.vy - cdy / CV.k, w: CV.vb.w });
        return;
      }
      if (!Z.drag) return;
      var dx = e.clientX - Z.drag.x, dy = e.clientY - Z.drag.y;
      if (!Z.moved && Math.abs(dx) + Math.abs(dy) < 5) return;
      Z.moved = true;
      Z.x = Z.drag.zx + dx;
      Z.y = Z.drag.zy + dy;
      applyZoom();
    });
    window.addEventListener("mouseup", function () { Z.drag = null; if (CV) CV.drag = null; });
    // in the canvas layout a pinch out on a page of files or of code goes up a level
    var pinchOut = 0, pinchT = null;
    // the rule (said in the hint line of these pages): a pinch out, or Ctrl or Cmd with the wheel
    // turned down (the direction that zooms out on a diagram), goes up one level; a plain wheel scrolls
    v.addEventListener("wheel", function (e) {
      if (!isCanvas() || CV) return;
      var dy = e.deltaMode === 1 ? e.deltaY * 16 : e.deltaY;
      var plainLeafOut = !(e.ctrlKey || e.metaKey) && dy > 0 && parse(location.hash).t === "concept" && v.scrollHeight <= v.clientHeight + 2;
      if (!(e.ctrlKey || e.metaKey) && !plainLeafOut) return;
      e.preventDefault();
      pinchOut = Math.max(0, pinchOut + dy);
      if (pinchT) clearTimeout(pinchT);
      pinchT = setTimeout(function () { pinchOut = 0; }, 400);
      if (pinchOut > 40) { pinchOut = 0; cvLeave(); }
    }, { passive: false });
    // Safari reports a pinch as gesture events
    v.addEventListener("gesturechange", function (e) {
      if (!isCanvas() || CV) return;
      e.preventDefault();
      if (e.scale < 0.75) cvLeave();
    });
    // a drag is not a click
    v.addEventListener("click", function (e) {
      if (Z.moved) { e.preventDefault(); e.stopPropagation(); Z.moved = false; }
    }, true);
    var resizeT = null;
    window.addEventListener("resize", function () {
      if (resizeT) clearTimeout(resizeT);
      resizeT = setTimeout(relayout, 120);
    });
    var lastSize = (window.innerWidth || 0) + "x" + (window.innerHeight || 0);
    function relayout() {
      resizeT = null;
      // a resize that ended where it started (a screenshot tool, a toolbar flicker) changes nothing
      var size = (window.innerWidth || 0) + "x" + (window.innerHeight || 0);
      if (size === lastSize) return;
      lastSize = size;
      var was = document.body.classList.contains("narrow");
      applyOutline();
      if (was !== isNarrow()) renderCrumbs(chain(parse(location.hash)), parse(location.hash));
      else fitCrumbs();
      if (LK.open) lkRender();
      eqFit($("panel"));
      archMatrixFit();
      if (CV) cvResize(); else if (DG && !DG.cv) setupDiagram(DG.view); else { placeNotes(); syncMargin(); }
    }

    // hover: arrows, file tiles, boxes too small for their names, notes and code lines
    document.addEventListener("pointerover", function (e) {
      var t = e.target;
      if (!t.closest) return;
      var lt = lkTarget(t);
      if (lt) lkHoverStart(lt);
      var pi = t.closest("#panel a[href], #panel li[data-ef], #panel .eq[data-eq]");
      if (pi) { showLinked(pi); return; }
      var eg = t.closest(".diagram g.edge");
      if (eg && DG) {
        var e2 = edgeById(DG.view, eg.getAttribute("id"));
        if (e2) {
          edgeHot(eg, true);
          tipShow(edgeTip(e2), pointRect(e.clientX, e.clientY));
          linkedClear();
          markPanel([], [], { f: nodeHref2(DG.view, e2.from), t: nodeHref2(DG.view, e2.to) });
        }
        return;
      }
      var gc = t.closest(".diagram g.cluster");
      if (gc && DG && DG.view && DG.view.all && !t.closest(".diagram g.node")) { clusterHot(gc, true); return; }
      var gn = t.closest(".diagram g.node");
      if (gn && DG) {
        if (DG.view && DG.view.all && gn.classList.contains("allg")) { clusterHot(gn, true); return; }
        var n = DG.nodes.filter(function (x) { return x.g === gn; })[0];
        nodeHot(gn, true);
        linkedClear();
        markPanel([hrefOf(gn)], eqsOfHref(hrefOf(gn)), null);
        if (n && n.data.esc) tipShow('<div class="tt">' + esc(n.data.label) + '</div><div>' + esc(flat(n.data.tip || "")) + "</div>" +
          '<div class="muted">' + (n.data.more && n.data.items ? "Click to browse all " + n.data.items.length + " items." : n.data.href ? "Click to go there; " + MOD + "-click to look it up here." : "") + "</div>", gn.getBoundingClientRect());
        else if (n && !n.fit) tipShow('<div class="tt">' + esc(n.data.label) + "</div>" + (n.data.sub ? "<div>" + esc(n.data.sub) + "</div>" : ""), gn.getBoundingClientRect());
        return;
      }
      var tile = t.closest(".tile");
      if (tile) { var th = tileHot(tile, true); if (th) tipShow(th, tile.getBoundingClientRect()); linkedClear(); markPanel([tile.getAttribute("href")], eqsOfHref(tile.getAttribute("href")), null); return; }
      var mn = t.closest(".mn");
      if (mn) { noteHot(+mn.getAttribute("data-i")); return; }
      var row = t.closest("table.code tr");
      if (row && CODE) noteHot(noteAtLine(+row.getAttribute("data-n")));
    });
    document.addEventListener("pointerout", function (e) {
      var t = e.target, to = e.relatedTarget;
      if (!t.closest) return;
      function left(sel) { var a = t.closest(sel); return a && !(to && to.closest && to.closest(sel) === a); }
      // (a pointerout with no element to go to is the window losing the pointer, not a move)
      if (LKH.el && to && LKH.el.contains(t) && !LKH.el.contains(to)) lkHoverSoon();
      if (left("#panel a[href], #panel li[data-ef], #panel .eq[data-eq]")) linkedClear();
      if (left(".diagram g.edge")) { edgeHot(t.closest("g.edge"), false); tipHide(); linkedClear(); }
      else if (left(".diagram g.node")) { var gno = t.closest("g.node"); if (DG && DG.view && DG.view.all && gno.classList.contains("allg")) clusterHot(null, false); else nodeHot(gno, false); tipHide(); linkedClear(); }
      else if (left(".diagram g.cluster")) clusterHot(null, false);
      else if (left(".tile")) { tileHot(t.closest(".tile"), false); tipHide(); linkedClear(); }
      if (left(".codewrap")) noteHot(null);
    });
  }

  function init() {
    var atM = /(?:^#|[?&])assist_token=([^&]+)/.exec((typeof location !== "undefined" && location.hash) || "");
    if (atM) {
      try { if (typeof window !== "undefined") window.__LANTERN_ASSIST_TOKEN__ = decodeURIComponent(atM[1]); } catch (e) { /* ignore */ }
      var atClean = location.hash.replace(/([?&])assist_token=[^&]+&?/, "$1").replace(/^#assist_token=[^&]+&?/, "#").replace(/[?&]$/, "");
      if (typeof history !== "undefined" && history.replaceState) try { history.replaceState(null, "", (location.pathname || "") + (location.search || "") + (atClean === "#" ? "" : atClean)); } catch (e) { /* ignore */ }
    }
    applyVopts();
    $("ptitle").textContent = D.project.title;
    var cInfo = (D.project.commit || "").slice(0, 12) + (D.project.branch ? " on " + D.project.branch : "");
    if ($("home")) $("home").title = D.project.title + (cInfo ? " (" + cInfo + ")" : "") + " - Back to the overview";
    if ($("commit")) { $("commit").textContent = cInfo; $("commit").title = "The commit this page shows"; }
    $("modes").hidden = false;
    if (!HAS_LAYERS) Array.prototype.forEach.call($("modes").querySelectorAll('[data-mode="build"]'), function (a) { a.hidden = true; });
    if (D.docs.length && $("more-modes") && $("more-modes").querySelectorAll) {
      Array.prototype.forEach.call($("more-modes").querySelectorAll('[data-mode="docs"]'), function (a) { a.hidden = false; });
    }
    if ((D.tours || []).length && $("more-modes") && $("more-modes").querySelectorAll) {
      Array.prototype.forEach.call($("more-modes").querySelectorAll('[data-mode="tours"]'), function (a) { a.hidden = false; });
    }
    diffInit();
    if (D.diff && $("more-modes") && $("more-modes").querySelectorAll) {
      Array.prototype.forEach.call($("more-modes").querySelectorAll('[data-mode="diff"]'), function (a) {
        a.hidden = false;
        var ds = D.diff.summary || {};
        var nCh = (ds.files_added || 0) + (ds.files_modified || 0) + (ds.files_removed || 0) + (ds.files_renamed || 0);
        if (nCh) a.innerHTML = '<span>Diff</span><span class="rv-badge">' + nCh + "</span>";
      });
    }
    revInit();
    revUpdateNavBadge();
    applyLayout();
    var cb = $("notes");
    if (cb) cb.checked = SET.notes;
    if (document.body && document.body.classList) {
      document.body.classList.toggle("bare", !SET.notes);
      document.body.classList.toggle("imlabels", !!SET.imlabels);
      document.body.classList.toggle("head-folded", SET.headOpen === false);
    }
    buildSearch();
    initInput();
    lkInit();
    window.addEventListener("hashchange", render);
    window.addEventListener("pagehide", logFlush);
    if (cb && cb.addEventListener) cb.addEventListener("change", function () { setNotes(!!this.checked); });
    xpInit();
    xpToggle(false);
    moreModesToggle(false);
    function openHelp() {
      logEv("help", "open");
      revRenderSideChip("");
      $("panel").innerHTML = helpPanel();
      $("panel").scrollTop = 0;
      if (isCanvas()) {
        SHEET = true;
        applySheet();
        eqFit($("panel"));
        cvSheetMoved();
        return;
      }
      if (!SET.panel) {
        SET.panel = true;
        savePrefs();
        applyPanel();
        applyVopts();
        if ($("vopt") && !$("vopt").hidden) $("vopt").innerHTML = voptHtml();
        if (DG) setupDiagram(DG.view); else if (CODE) { placeNotes(); syncMargin(); }
      }
    }
    $("help-btn").addEventListener("click", openHelp);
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
        cancelRemoteSearch();
        if (links[selHit]) { logEv("search", this.value, { to: links[selHit].getAttribute("href") }); go(links[selHit].getAttribute("href")); $("hits").hidden = true; this.blur(); }
      } else if (e.key === "Escape") {
        cancelRemoteSearch();
        this.value = ""; $("hits").hidden = true; this.blur(); e.stopPropagation();
      }
    });
    $("hits").addEventListener("click", function (e) {
      if (e.target && e.target.closest && e.target.closest("[data-codeall]")) {
        e.preventDefault();
        e.stopPropagation();
        var btn = e.target.closest("[data-codeall]");
        btn.disabled = true;
        btn.textContent = "Loading...";
        var unloaded = D.files.map(function (f) { return f && f._c; }).filter(function (src) { return src && !CHUNK_DONE[src] && !CHUNK_ERR[src]; });
        loadChunks(unloaded, function () { showHits(); });
        return;
      }
      if (e.target && e.target.closest && e.target.closest("a")) { cancelRemoteSearch(); $("hits").hidden = true; }
    });
    document.addEventListener("input", function (e) {
      var t = e.target;
      if (!t || !t.hasAttribute) return;
      if (t.hasAttribute("data-rvqsearch")) {
        REV.qSearch = String(t.value || "");
        var wrap = $("rv-qlist-wrap");
        if (wrap) wrap.innerHTML = renderReviewsListHtml();
        return;
      }
      if (!t.hasAttribute("data-ffilter")) return;
      var q = String(t.value || "").toLowerCase().trim().split(/\s+/).filter(Boolean);
      var bar = t.closest && t.closest(".fbar");
      var grid = bar && bar.nextElementSibling && bar.nextElementSibling.classList && bar.nextElementSibling.classList.contains("fgrid") ? bar.nextElementSibling : null;
      if (!grid || !grid.querySelectorAll) return;
      var shown = 0;
      Array.prototype.forEach.call(grid.querySelectorAll(".tile"), function (tile) {
        var hay = tile.getAttribute("data-fsearch") || tile.textContent.toLowerCase();
        var ok = true;
        for (var i = 0; i < q.length; i++) if (hay.indexOf(q[i]) < 0) { ok = false; break; }
        tile.hidden = !ok;
        if (ok) shown++;
      });
      Array.prototype.forEach.call(grid.querySelectorAll(".fgrp"), function (grp) {
        var vis = grp.querySelectorAll(".tile:not([hidden])").length;
        grp.hidden = vis === 0;
        var cnt = grp.querySelector(".fdir-cnt");
        if (cnt) cnt.textContent = "(" + plural(vis, (bar.querySelector(".fcount") && bar.querySelector(".fcount").getAttribute("data-fnoun")) || "file") + ")";
      });
      var fc = bar.querySelector(".fcount");
      if (fc) {
        var tot = +fc.getAttribute("data-fcount") || 0, noun = fc.getAttribute("data-fnoun") || "file";
        fc.textContent = q.length ? (shown + " of " + plural(tot, noun)) : plural(tot, noun);
      }
    });
    document.addEventListener("click", function (e) {
      var t = e.target;
      if (!t.closest) return;
      if (isNarrow() && NARROW_OPEN) {
        if (t.closest("#outline a[href]") || !t.closest("#outline, #outline-btn")) {
          NARROW_OPEN = false;
          applyOutline();
        }
      }
      if (!$("hits").contains(t) && t !== $("q")) { cancelRemoteSearch(); $("hits").hidden = true; }
      if (!t.closest("#crmenu,[data-crumbs]")) closeCrumbMenu();
      if (!t.closest("#ladmenu,[data-ladder]")) closeLadderMenu();
      if (t.closest("#ladmenu a")) closeLadderMenu();
      if (t.closest("[data-moreclose]") || t.closest("#moremenu a")) { closeMoreMenu(); if (t.closest("[data-moreclose]")) { e.preventDefault(); return; } }
      else if (!t.closest("#moremenu, g.node.esc.more, [data-afmore]")) closeMoreMenu();
      if (REV.popEl && !t.closest(".rv-pop, .ai-menu, .ai-selpill") && !t.closest("[data-rvpin]") && !t.closest(".cfg-note-pin") && !t.closest("[data-rvpopopen]")) {
        revClosePopover();
      }
      var rvpin = t.closest("[data-rvpin]");
      if (rvpin) {
        e.preventDefault();
        e.stopPropagation();
        var pr = rvpin.getBoundingClientRect ? rvpin.getBoundingClientRect() : { left: 160, bottom: 140 };
        revOpenNoteView(rvpin.getAttribute("data-rvpin"), rvpin.getAttribute("data-rvpinlbl"), { x: pr.left, y: pr.bottom + 6 }, { href: rvpin.getAttribute("data-rvpinhref") });
        return;
      }
      var lb = t.closest("[data-lkb]");
      if (lb) { e.preventDefault(); lkButton(lb); return; }
      // a box or connector of a diagram: a click goes there, Cmd or Ctrl and click looks it up here
      var dgn = t.closest(".diagram g.node");
      if (dgn && dgn.classList.contains("more") && DG && !DG.cv) {
        var mn0 = DG.nodes.filter(function (x) { return x.g === dgn; })[0];
        if (mn0 && mn0.data && mn0.data.items && mn0.data.items.length) {
          e.preventDefault();
          tipHide();
          openMoreMenu(mn0.data.esc === "in" ? "Also used by" : "Also uses", mn0.data.items, dgn.getBoundingClientRect());
          return;
        }
      }
      if (dgn && (e.metaKey || e.ctrlKey)) {
        e.preventDefault();
        if (e.stopPropagation) e.stopPropagation();
        var dk = hrefKey(hrefOf(dgn));
        if (dk && lkValid(dk)) lkOpen(dk, false);
        return;
      }
      var lt = lkTarget(t);
      if (lt) {
        e.preventDefault();
        if (e.stopPropagation) e.stopPropagation();
        lkHoverEnd();
        if (e.metaKey || e.ctrlKey) lkGo(lt.k); else lkOpen(lt.k, !!lt.el.closest("#lookup"));
        return;
      }
      var cp = t.closest("[data-copy]");
      if (cp) {
        e.preventDefault();
        var txt = cp.getAttribute("data-copy");
        try { if (navigator.clipboard) navigator.clipboard.writeText(txt); } catch (err) { /* no clipboard */ }
        cp.classList.add("done");
        setTimeout(function () { cp.classList.remove("done"); }, 1200);
        logEv("copy-path", txt);
        return;
      }
      var cb = t.closest("[data-colorby]");
      if (cb) { e.preventDefault(); voptSet("colorBy", cb.getAttribute("data-colorby")); if (!isCanvas() && $("panel").querySelector(".seg")) $("panel").innerHTML = helpPanel(); return; }
      var vr = t.closest("[data-vreset]");
      if (vr) { e.preventDefault(); e.stopPropagation(); voptReset(vr.getAttribute("data-vreset") === "undo"); return; }
      var vo = t.closest("[data-vopt]");
      if (vo) { e.preventDefault(); voptSet(vo.getAttribute("data-vopt"), vo.getAttribute("data-v")); return; }
      if (t.closest("#more-modes-btn")) { e.preventDefault(); moreModesToggle(); return; }
      if (t.closest("#more-modes a")) { moreModesToggle(false); }
      else if (!t.closest("#more-modes")) { moreModesToggle(false); }
      if (t.closest("[data-rvchip]")) { e.preventDefault(); revSideMenuToggle(); return; }
      if (!t.closest("#side-rev")) { revSideMenuToggle(false); }
      if (t.closest("#export-btn")) { e.preventDefault(); xpToggle(); return; }
      var xb = t.closest("[data-xp]");
      if (xb) { e.preventDefault(); xpSave(xb.getAttribute("data-xp")); return; }
      var rvst = t.closest("[data-rvst]");
      if (rvst) {
        e.preventDefault();
        var rt = rvst.getAttribute("data-rvt"), stv = rvst.getAttribute("data-rvst"), prevR = revPrimary(rt);
        revUpsert(rt, { status: (prevR && prevR.status === stv) ? null : stv });
        revRefreshAll();
        return;
      }
      var rved = t.closest("[data-rvedit]");
      if (rved) {
        e.preventDefault();
        revSideMenuToggle(false);
        REV.editingTarget = rved.getAttribute("data-rvedit");
        revRefreshAll();
        var rta = document.querySelector(".rv-editor textarea");
        if (rta) {
          var pnl = $("panel");
          if (pnl && rta.closest && rta.closest("#panel")) pnl.scrollTop = 0;
          else if (rta.scrollIntoView) rta.scrollIntoView({ block: "nearest" });
          rta.focus();
        }
        return;
      }
      var rvpo = t.closest("[data-rvpopopen]");
      if (rvpo) {
        e.preventDefault();
        var rr = rvpo.getBoundingClientRect();
        revOpenPopover(rvpo.getAttribute("data-rvpopopen"), rvpo.getAttribute("data-rvpoplbl"), { x: rr.left, y: rr.bottom + 6 }, null);
        return;
      }
      if (t.closest("[data-rvcancel]")) { e.preventDefault(); REV.editingTarget = null; revRefreshAll(); return; }
      var rvdl = t.closest("[data-rvdel]");
      if (rvdl) { e.preventDefault(); revDeleteById(rvdl.getAttribute("data-rvdel")); REV.editingTarget = null; revRefreshAll(); return; }
      var rvof = t.closest("[data-rvofilt]");
      if (rvof) { e.preventDefault(); REV.oFilter = rvof.getAttribute("data-rvofilt") || "all"; buildOutline(); return; }
      var rvqf = t.closest("[data-rvqfilt]");
      if (rvqf) { e.preventDefault(); REV.qFilter = rvqf.getAttribute("data-rvqfilt") || "all"; buildOutline(); render(); return; }
      var rvqs = t.closest("[data-rvqsort]");
      if (rvqs) { e.preventDefault(); REV.qSort = rvqs.getAttribute("data-rvqsort") || "recent"; render(); return; }
      var dft = t.closest("[data-dftab]");
      if (dft) {
        e.preventDefault();
        DIFF_STATE.tab = dft.getAttribute("data-dftab") || "files";
        if (parse(location.hash).t !== "diff") { go("#diff"); return; }
        buildOutline();
        render();
        return;
      }
      var dfp = t.closest("[data-dfpatch]");
      if (dfp) {
        e.preventDefault();
        var dp = dfp.getAttribute("data-dfpatch");
        DIFF_STATE.openPatches[dp] = !DIFF_STATE.openPatches[dp];
        renderDiff();
        return;
      }
      var trm = t.closest("[data-trmode]");
      if (trm) {
        e.preventDefault();
        TRACE_STATE.mode = trm.getAttribute("data-trmode") || "impact";
        if (TRACE_STATE.mode === "path" && TRACE_STATE.depth < 5) TRACE_STATE.depth = 5;
        if (location.hash !== "#trace") { go("#trace"); return; }
        buildOutline();
        render();
        return;
      }
      if (t.closest("[data-trswap]")) {
        e.preventDefault();
        var srcIn = $("tr-src"), dstIn = $("tr-dst");
        var curSrc = srcIn ? String(srcIn.value || "").trim() : TRACE_STATE.src;
        var curDst = dstIn ? String(dstIn.value || "").trim() : TRACE_STATE.dst;
        TRACE_STATE.src = curDst;
        TRACE_STATE.dst = curSrc;
        var scS = TRACE_STATE.scope === "symbol" ? "s" : "f";
        var saS = traceResolve(TRACE_STATE.scope, TRACE_STATE.src), sbS = traceResolve(TRACE_STATE.scope, TRACE_STATE.dst);
        if (saS && sbS) { go("#trace/path/" + scS + "/" + encodeURIComponent(saS) + "|" + encodeURIComponent(sbS)); return; }
        renderTrace();
        return;
      }
      var gts = t.closest("[data-gtstart]");
      if (gts) { e.preventDefault(); tourStartById(gts.getAttribute("data-gtstart")); return; }
      var trp = t.closest("[data-trp]");
      if (trp) {
        e.preventDefault();
        var act = trp.getAttribute("data-trp");
        if (act === "prev") tourStepTo(TOUR_PLAYER.idx - 1);
        else if (act === "next") tourStepTo(TOUR_PLAYER.idx + 1);
        else tourClose();
        return;
      }
      if (!t.closest("#xmenu")) xpToggle(false);
      if (t.closest("#vopt-btn")) { e.preventDefault(); voptToggle(); return; }
      if (!t.closest("#vopt")) voptToggle(false);
      var rh = t.closest("[data-rawhl]");
      if (rh) { e.preventDefault(); SET.rawhl = SET.rawhl === false; savePrefs(); logEv("toggle", "raw-colours", { on: SET.rawhl }); render(); return; }
      var a = t.closest("[data-more],[data-headfold],[data-locmore],[data-ladder],[data-fview],[data-fdir],[data-ftmode],[data-afold],[data-afoldall],[data-afmore],[data-crumbs],[data-panel],[data-eq],[data-imlabels],[data-code],[data-close],[data-zoom],[data-mode],[data-outline],[data-log],[data-act],[data-layout],[data-sheet],[data-fit],[data-ixkind],[data-au],[data-ax],[data-aopen],[data-fold],[data-focus]");
      if (!a) return;
      if (a.hasAttribute("data-ftmode")) {
        e.preventDefault();
        FTREE.mode = a.getAttribute("data-ftmode") === "diagram" ? "diagram" : "tree";
        render();
        return;
      }
      if (a.hasAttribute("data-afold")) {
        e.preventDefault();
        var lid = a.getAttribute("data-afold");
        ARCH.folded[lid] = !ARCH.folded[lid];
        var band = a.closest && a.closest(".aband");
        if (band) {
          var fl = !!ARCH.folded[lid];
          band.classList.toggle("folded", fl);
          var fb = band.querySelector(".afoldbtn");
          if (fb) { fb.setAttribute("aria-expanded", !fl ? "true" : "false"); fb.innerHTML = fl ? "&#9656;" : "&#9662;"; fb.title = (fl ? "Expand" : "Collapse") + " this layer"; }
        }
        var mainIds0 = D.layer_order.filter(function (x) { return !archSide(x); });
        var allF = mainIds0.length > 0 && mainIds0.every(function (x) { return !!ARCH.folded[x]; });
        var faBtn = document.querySelector && document.querySelector("[data-afoldall]");
        if (faBtn) faBtn.innerHTML = allF ? "&#9656; Expand all layers" : "&#9662; Collapse all layers";
        return;
      }
      if (a.hasAttribute("data-afoldall")) {
        e.preventDefault();
        var mainIds1 = D.layer_order.filter(function (x) { return !archSide(x); });
        var collapse = !mainIds1.every(function (x) { return !!ARCH.folded[x]; });
        mainIds1.forEach(function (x) { ARCH.folded[x] = collapse; });
        renderLayers();
        return;
      }
      if (a.hasAttribute("data-afmore") && ARCH.fdata) {
        e.preventDefault();
        e.stopPropagation();
        var side0 = a.getAttribute("data-afmore");
        var rest0 = side0 === "in" ? ARCH.fdata.inRest : ARCH.fdata.outRest;
        if (!rest0) {
          var list0 = side0 === "in" ? ARCH.fdata.ins : ARCH.fdata.outs;
          var hit0 = (list0 || []).filter(function (x) { return x && x.rest; })[0];
          rest0 = hit0 && hit0.rest;
        }
        if (rest0 && rest0.length) {
          openMoreMenu(side0 === "in" ? "More callers" : "More dependencies", rest0.map(function (r) {
            var un = archUnit(r.id);
            return { label: un ? un.label : r.id, sub: depWords(r.x) + (r.up ? " (layer break)" : ""), href: "#L/focus/" + encodeURIComponent(r.id) };
          }), a.getBoundingClientRect());
        }
        return;
      }
      if (a.hasAttribute("data-ladder")) { e.preventDefault(); ladderMenu(a); return; }
      if (a.hasAttribute("data-fview")) {
        e.preventDefault();
        var mode = a.getAttribute("data-fview");
        SET.fileView = mode;
        savePrefs();
        var bar = a.closest && a.closest(".fbar");
        var grid = bar && bar.nextElementSibling && bar.nextElementSibling.classList && bar.nextElementSibling.classList.contains("fgrid") ? bar.nextElementSibling : null;
        if (grid) {
          grid.classList.remove("fg-compact", "fg-list", "fg-cards");
          grid.classList.add("fg-" + mode);
        }
        if (bar && bar.querySelectorAll) {
          Array.prototype.forEach.call(bar.querySelectorAll("[data-fview]"), function (b) {
            b.setAttribute("aria-pressed", b.getAttribute("data-fview") === mode ? "true" : "false");
          });
        }
        return;
      }
      if (a.hasAttribute("data-fdir")) {
        e.preventDefault();
        var tilesEl = a.nextElementSibling;
        if (tilesEl) {
          var nextOpen = tilesEl.hidden;
          tilesEl.hidden = !nextOpen;
          a.setAttribute("aria-expanded", nextOpen ? "true" : "false");
          var ch = a.querySelector(".fdir-chev");
          if (ch) ch.innerHTML = nextOpen ? "&#9662;" : "&#9656;";
        }
        return;
      }
      if (a.hasAttribute("data-headfold")) {
        e.preventDefault();
        SET.headOpen = SET.headOpen === false;
        savePrefs();
        var open = SET.headOpen !== false;
        if (document.body && document.body.classList) document.body.classList.toggle("head-folded", !open);
        a.setAttribute("aria-expanded", open ? "true" : "false");
        a.innerHTML = open ? "&#9662; Hide info" : "&#9656; Show info";
        a.title = (open ? "Collapse" : "Expand") + " level description and file locations";
        if (CODE) { placeNotes(); syncMargin(); }
        if (CV) cvResize(); else if (DG && !DG.cv) setupDiagram(DG.view);
        return;
      }
      if (a.hasAttribute("data-locmore")) {
        e.preventDefault();
        var lr = a.parentNode && a.parentNode.querySelector(".locrest");
        if (lr) {
          var showing = lr.hidden;
          lr.hidden = !showing;
          a.setAttribute("aria-expanded", showing ? "true" : "false");
          a.textContent = showing ? "Show fewer" : (a.getAttribute("data-more-label") || "Show more");
          if (CV) cvResize(); else if (DG && !DG.cv) setupDiagram(DG.view);
        }
        return;
      }
      if (a.hasAttribute("data-layout")) { e.preventDefault(); setLayout(a.getAttribute("data-layout")); return; }
      if (a.hasAttribute("data-sheet")) { e.preventDefault(); toggleSheet(); return; }
      if (a.hasAttribute("data-fit")) { e.preventDefault(); if (CV && !CV.busy) { CV.busy = true; cvAnimate(cvFitVB(), 220, cvSettled); } return; }
      if (a.hasAttribute("data-panel") && isCanvas()) { e.preventDefault(); toggleSheet(false); return; }
      if (a.hasAttribute("data-zoom") && isCanvas()) { e.preventDefault(); cvZoomAt(null, null, +a.getAttribute("data-zoom")); return; }
      if (a.hasAttribute("data-outline")) { e.preventDefault(); toggleOutline(); return; }
      if (a.hasAttribute("data-panel")) { e.preventDefault(); togglePanel(); return; }
      if (a.hasAttribute("data-crumbs")) { e.preventDefault(); crumbMenu(); return; }
      if (a.hasAttribute("data-more")) {
        e.preventDefault();
        var rest = a.parentNode && a.parentNode.querySelector(".lrest");
        if (rest) rest.hidden = false;
        if (a.parentNode) a.parentNode.removeChild(a);
        if (CODE) { placeNotes(); syncMargin(); }
        if (CV) cvResize();
        return;
      }
      if (a.hasAttribute("data-imlabels")) { e.preventDefault(); setLabels(!SET.imlabels); return; }
      if (a.hasAttribute("data-zoom")) { e.preventDefault(); zoomAt(null, null, +a.getAttribute("data-zoom")); return; }
      if (a.hasAttribute("data-au")) { e.preventDefault(); var au = a.getAttribute("data-au"); ARCH.sel = ARCH.sel === au ? "" : au; archRelate(ARCH.sel, !!ARCH.sel); if (ARCH.sel) lkOpen(archUnit(au).key); return; }
      if (a.hasAttribute("data-ax")) { e.preventDefault(); lkOpen("x:" + a.getAttribute("data-ax")); return; }
      if (a.hasAttribute("data-focus")) { e.preventDefault(); setFocus(!FOCUS); return; }
      if (a.hasAttribute("data-fold")) { e.preventDefault(); foldOpen(+a.getAttribute("data-fold")); return; }
      if (a.hasAttribute("data-aopen")) { e.preventDefault(); var ao = a.getAttribute("data-aopen"); ARCH.open[ao] = !ARCH.open[ao]; renderLayers(); return; }
      if (a.hasAttribute("data-ixkind")) { e.preventDefault(); ixSetKind(a.getAttribute("data-ixkind")); return; }
      if (a.hasAttribute("data-mode")) {
        // on a file, code or symbol page, switch between the 3 file-hierarchy views (flow, build, files) and stay on it;
        // standalone pages (index, docs, stats, reviews, diff) navigate normally via href
        var cur = parse(location.hash);
        var nextMode = a.getAttribute("data-mode");
        if ((cur.t === "file" || cur.t === "code" || cur.t === "symbol") && (nextMode === "flow" || nextMode === "build" || nextMode === "files")) {
          e.preventDefault();
          MODE = nextMode;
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
      else if (a.hasAttribute("data-code")) { e.preventDefault(); showCode = !showCode; logEv("toggle", "code-links", { on: showCode }); render(); }
      else if (a.hasAttribute("data-close")) { e.preventDefault(); var x = $("panel").querySelector(".eqfocus"); if (x) x.parentNode.removeChild(x); }
    });
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && REV.popEl) { e.preventDefault(); revClosePopover(); return; }
      var inField = /^(INPUT|TEXTAREA|SELECT)$/.test((document.activeElement || {}).tagName || "");
      if (inField || e.metaKey || e.ctrlKey || e.altKey) return;
      var k = e.key, cv = isCanvas();
      if (k === "Escape") {
        e.preventDefault();
        if ($("more-modes") && !$("more-modes").hidden) moreModesToggle(false);
        else if ($("side-rev") && $("side-rev").querySelector && $("side-rev").querySelector(".rv-menu:not([hidden])")) revSideMenuToggle(false);
        else if ($("xmenu") && !$("xmenu").hidden) xpToggle(false);
        else if (FOCUS) setFocus(false);
        else if ($("moremenu") && $("moremenu").parentNode) closeMoreMenu();
        else if ($("ladmenu") && $("ladmenu").parentNode) closeLadderMenu();
        else if ($("crmenu") && $("crmenu").parentNode) closeCrumbMenu();
        else if (LK.open) { lkShow(false); logEv("escape", "lookup"); }
        else if (TOUR_PLAYER.el) { tourClose(); }
        else if (cv && SHEET) { toggleSheet(false); logEv("escape", "details"); }
        else up();
      }
      else if (k === "?") { e.preventDefault(); openHelp(); }
      else if (k === "f" || k === "F") { e.preventDefault(); setFocus(!FOCUS); }
      else if (k === "v" || k === "V") { e.preventDefault(); setLayout(cv ? "panes" : "canvas"); }
      else if (k === "l" || k === "L") { e.preventDefault(); lkToggle(); }
      else if (cv && (k === "i" || k === "I" || k === "]")) { e.preventDefault(); toggleSheet(); }
      else if (cv && (k === "+" || k === "=")) { e.preventDefault(); cvZoomAt(null, null, 1.3); }
      else if (cv && (k === "-" || k === "_")) { e.preventDefault(); if (CV) cvZoomAt(null, null, 1 / 1.3); else cvLeave(); }
      else if (cv && k === "0") { e.preventDefault(); if (CV && !CV.busy) { CV.busy = true; cvAnimate(cvFitVB(), 220, cvSettled); } }
      else if (k === "]") { e.preventDefault(); togglePanel(); }
      else if (k === "+" || k === "=") { e.preventDefault(); zoomAt(null, null, 1.3); }
      else if (k === "-" || k === "_") { e.preventDefault(); zoomAt(null, null, 1 / 1.3); }
      else if (k === "0") { e.preventDefault(); resetZoom(true); }
      else if (k === "/") { e.preventDefault(); $("q").focus(); $("q").select(); }
      else if (!cv && (k === "o" || k === "O")) { e.preventDefault(); toggleOutline(); }
      else if (k === "a" || k === "A") { e.preventDefault(); setNotes(!SET.notes); }
      else if (k === "r") {
        var rPr = parse(location.hash || "#");
        var curT = (rPr.t === "code" || rPr.t === "raw") ? ("file:" + rPr.path) : tid(location.hash || "#");
        if (!isMetaTarget(curT)) {
          e.preventDefault();
          var pr = revPrimary(curT);
          revUpsert(curT, { status: (pr && pr.status === "reviewed") ? null : "reviewed" });
          revRefreshAll();
        }
      } else if (k === "q") {
        var qPr = parse(location.hash || "#");
        var curQ = (qPr.t === "code" || qPr.t === "raw") ? ("file:" + qPr.path) : tid(location.hash || "#");
        if (!isMetaTarget(curQ)) {
          e.preventDefault();
          revUpsert(curQ, { status: "question" });
          REV.editingTarget = curQ;
          if (!SET.panel) togglePanel();
          revRefreshAll();
          var pnlQ = $("panel");
          if (pnlQ) pnlQ.scrollTop = 0;
          var qta = pnlQ && pnlQ.querySelector ? pnlQ.querySelector(".rv-editor textarea") : null;
          if (qta) qta.focus();
        }
      }
    });
    document.addEventListener("submit", function (e) {
      var trf = e.target && e.target.closest ? e.target.closest("form[data-trform]") : null;
      if (trf) {
        e.preventDefault();
        TRACE_STATE.scope = (trf.querySelector('select[name="scope"]') || {}).value || "file";
        TRACE_STATE.src = ((trf.querySelector('input[name="src"]') || {}).value || "").trim();
        var dstEl = trf.querySelector('input[name="dst"]');
        if (dstEl) TRACE_STATE.dst = (dstEl.value || "").trim();
        var dirEl = trf.querySelector('select[name="dir"]');
        if (dirEl) TRACE_STATE.dir = dirEl.value || "callers";
        var depEl = trf.querySelector('select[name="depth"]');
        if (depEl) TRACE_STATE.depth = parseInt(depEl.value, 10) || 3;
        var sc = TRACE_STATE.scope === "symbol" ? "s" : "f";
        if (TRACE_STATE.mode === "impact" && TRACE_STATE.src) {
          var sid = traceResolve(TRACE_STATE.scope, TRACE_STATE.src);
          if (sid) { go("#trace/impact/" + sc + "/" + encodeURIComponent(sid)); return; }
        } else if (TRACE_STATE.mode === "path" && TRACE_STATE.src && TRACE_STATE.dst) {
          var sa = traceResolve(TRACE_STATE.scope, TRACE_STATE.src), sb = traceResolve(TRACE_STATE.scope, TRACE_STATE.dst);
          if (sa && sb) { go("#trace/path/" + sc + "/" + encodeURIComponent(sa) + "|" + encodeURIComponent(sb)); return; }
        }
        renderTrace();
        return;
      }
      var f = e.target && e.target.closest ? e.target.closest("form[data-rvform]") : null;
      if (!f) return;
      e.preventDefault();
      var rt = f.getAttribute("data-rvform");
      var bodyVal = (f.querySelector('textarea[name="body"]') || {}).value || "";
      var tagsRaw = (f.querySelector('input[name="tags"]') || {}).value || "";
      var tags = tagsRaw.split(",").map(function (x) { return x.trim(); }).filter(Boolean);
      revUpsert(rt, { body: bodyVal.trim(), tags: tags });
      REV.editingTarget = null;
      revRefreshAll();
    });
    document.addEventListener("change", function (e) {
      if (e.target && e.target.id === "tr-scope") {
        TRACE_STATE.scope = e.target.value || "file";
        TRACE_STATE.src = "";
        TRACE_STATE.dst = "";
        if (location.hash !== "#trace") { go("#trace"); return; }
        renderTrace();
      }
    });
    render();
    logEv("session", D.project.title, { commit: (D.project.commit || "").slice(0, 12) });
  }
  if (typeof window !== "undefined") {
    window.__LANTERN_API__ = {
      getData: function () { return D; },
      getFilesMap: function () { return FILES; },
      getSymsByFile: function () { return SYMS_BY_FILE; },
      getRoute: function () { return parse(location.hash); },
      getHash: function () { return location.hash || "#"; },
      getMode: function () { return MODE; },
      getLayout: function () { return isCanvas() ? "canvas" : "panes"; },
      getCodeState: function () { return CODE; },
      getLogRecent: function () { return LOG.recent.slice(); },
      getPinned: function () { return LK.pin ? lkTid(LK.pin) : null; },
      getVisibleLines: function () {
        if (!CODE || !CODE.f) return null;
        var v = $("view");
        var sc = v && v.querySelector ? v.querySelector(".codescroll") : null;
        var box = sc || v;
        var rows = v && v.querySelectorAll ? v.querySelectorAll("table.code tr[data-n], .codetable tr[data-l]") : [];
        if (rows.length && box && box.getBoundingClientRect) {
          var vr = box.getBoundingClientRect();
          if (vr && vr.height > 0) {
            var start = 0, end = 0;
            for (var i = 0; i < rows.length; i++) {
              var rr = rows[i].getBoundingClientRect && rows[i].getBoundingClientRect();
              if (!rr || rr.height === 0) continue;
              if (rr.bottom >= vr.top && rr.top <= vr.bottom) {
                var ln = parseInt(rows[i].getAttribute("data-n") || rows[i].getAttribute("data-l"), 10);
                if (ln) {
                  if (!start) start = ln;
                  end = ln;
                }
              } else if (start && rr.top > vr.bottom) {
                break;
              }
            }
            if (start) return { path: CODE.f.path, start: start, end: end };
          }
        }
        return { path: CODE.f.path, start: 1, end: Math.min(60, lineCount(CODE.f)) };
      },
      loadFileChunk: function (path, cb) {
        var f = FILES[path] || null;
        var need = [];
        if (f && f.text == null && f._c && D._chunked) need.push(f._c);
        if (D._chunked && D.diff && D.diff._c && DIFF_FILE_STATUS[path]) need.push(D.diff._c);
        if (!need.length) {
          if (typeof cb === "function") cb(f);
          return;
        }
        loadChunks(need, function () {
          if (typeof cb === "function") cb(FILES[path] || null);
        });
      },
      go: function (hash) { go(hash); },
      renderRich: function (text) { return rich(text); },
      highlightLines: function (path, startLine, endLine) {
        var lo = Math.max(1, parseInt(startLine, 10) || 1);
        var hi = Math.max(lo, parseInt(endLine, 10) || lo);
        if (CODE && CODE.f && CODE.f.path === path) {
          applyAiHighlight(lo, hi);
          return;
        }
        if (!FILES[path]) return;
        PENDING_AI_HL = { path: path, start: lo, end: hi };
        go("#code/" + path + ":" + lo);
      },
      clearHighlights: clearAiHighlights,
      onRouteChange: function (fn) { if (typeof fn === "function") ROUTE_LISTENERS.push(fn); },
      esc: function (s) { return esc(s); },
      tid: function (h) { return tid(h); },
      getReviews: function (target) { return target ? revForTarget(target) : revAll(false); },
      getDiff: function () { return D.diff || null; },
      getTours: function () { return D.tours || []; },
      search: function (q) { return search(q); },
      toggleReviewed: function (target, lineAnchor) {
        var pr = revPrimary(target);
        var patch = { status: (pr && pr.status === "reviewed") ? null : "reviewed" };
        if (lineAnchor) patch.line_anchor = lineAnchor;
        revUpsert(target, patch);
        revRefreshAll();
      },
      openReviewPopover: function (target, label, anchor, lineAnchor) {
        revOpenPopover(target, label, anchor, lineAnchor);
      },
      closeReviewPopover: function () {
        revClosePopover();
      },
      makeLineAnchor: function (path, startLine, endLine) {
        return revLineAnchorFor(path, startLine, endLine);
      }
    };
  }
  init();
})();
