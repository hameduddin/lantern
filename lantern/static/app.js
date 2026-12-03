/* Lantern page: map (Cytoscape.js + ELK) on the left, code (CodeMirror 5) and details on the right.
   No build step: plain script, libraries from the CDN. */
(function () {
  "use strict";

  var G = null;            // /api/graph
  var META = null;         // /api/meta
  var expanded = new Set(); // node ids of open modules ("m1") and files ("f7")
  var cy = null, cm = null;
  var current = { path: null, file: null, symbol: null };
  var marks = [];
  var selLines = [];
  var idx = { file: {}, fileByPath: {}, module: {}, symbol: {}, symsByFile: {}, filesByModule: {} };

  function $(id) { return document.getElementById(id); }
  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function getJSON(url) {
    return fetch(url).then(function (r) {
      if (!r.ok) throw new Error(url + ": " + r.status);
      return r.json();
    });
  }
  function base(path) { return path.split("/").pop(); }

  // ------------------------------------------------------------------ map
  function buildIndex() {
    G.modules.forEach(function (m) { idx.module[m.id] = m; idx.filesByModule[m.id] = []; });
    G.files.forEach(function (f) {
      idx.file[f.id] = f; idx.fileByPath[f.path] = f; idx.symsByFile[f.id] = [];
      if (idx.filesByModule[f.module_id]) idx.filesByModule[f.module_id].push(f);
    });
    G.symbols.forEach(function (s) {
      idx.symbol[s.id] = s;
      if (idx.symsByFile[s.file_id]) idx.symsByFile[s.file_id].push(s);
    });
  }

  // the visible node that stands for a base node id ("s12" or "f3")
  function visible(id) {
    var f, m;
    if (id.charAt(0) === "s") {
      var s = idx.symbol[+id.slice(1)];
      if (!s) return null;
      f = idx.file[s.file_id];
      if (!f) return null;
      if (!expanded.has("m" + f.module_id)) return "m" + f.module_id;
      if (!expanded.has("f" + f.id)) return "f" + f.id;
      return id;
    }
    f = idx.file[+id.slice(1)];
    if (!f) return null;
    return expanded.has("m" + f.module_id) ? id : "m" + f.module_id;
  }

  function elements() {
    var els = [];
    G.modules.forEach(function (m) {
      var files = idx.filesByModule[m.id];
      var open = expanded.has("m" + m.id);
      els.push({ data: { id: "m" + m.id, label: open ? m.name : m.name + "\n" + files.length + " files", type: "module" },
                 classes: open ? "module open" : "module" });
      if (!open) return;
      files.forEach(function (f) {
        var syms = idx.symsByFile[f.id];
        var fopen = expanded.has("f" + f.id);
        els.push({ data: { id: "f" + f.id, parent: "m" + m.id, type: "file",
                           label: fopen ? base(f.path) : base(f.path) + (syms.length ? "\n" + syms.length + " symbols" : "") },
                   classes: "file" + (fopen ? " open" : "") + (f.modified ? " modified" : "") });
        if (!fopen) return;
        syms.forEach(function (s) {
          els.push({ data: { id: "s" + s.id, parent: "f" + f.id, type: "symbol", label: s.name, kind: s.kind },
                     classes: "symbol k-" + s.kind });
        });
      });
    });
    var showRefs = $("opt-refs").checked, showInc = $("opt-includes").checked;
    var agg = {};
    G.edges.forEach(function (e) {
      if (e[3] === "ref" && !showRefs) return;
      if (e[3] === "include" && !showInc) return;
      var a = visible(e[0]), b = visible(e[1]);
      if (!a || !b || a === b) return;
      var k = a + ">" + b + ">" + e[3];
      agg[k] = (agg[k] || 0) + e[2];
    });
    Object.keys(agg).forEach(function (k) {
      var p = k.split(">");
      els.push({ data: { id: "e" + k, source: p[0], target: p[1], weight: agg[k], kind: p[2],
                         width: Math.min(8, 1 + Math.log(agg[k]) ) }, classes: "edge " + p[2] });
    });
    return els;
  }

  var hasElk = false;
  function layoutOptions() {
    if (hasElk) {
      return { name: "elk", nodeDimensionsIncludeLabels: true, fit: true, padding: 20, animate: false,
               elk: { algorithm: "layered", "elk.direction": "RIGHT", "elk.hierarchyHandling": "INCLUDE_CHILDREN",
                      "elk.spacing.nodeNode": 18, "elk.layered.spacing.nodeNodeBetweenLayers": 40,
                      "elk.padding": "[top=28,left=10,bottom=10,right=10]" } };
    }
    return { name: "cose", animate: false, fit: true, padding: 20, nodeDimensionsIncludeLabels: true };
  }

  function render(focusId) {
    cy.elements().remove();
    cy.add(elements());
    var lay = cy.layout(layoutOptions());
    lay.one("layoutstop", function () {
      if (focusId && cy.getElementById(focusId).length) {
        cy.$(":selected").unselect();
        cy.getElementById(focusId).select();
      }
    });
    lay.run();
  }

  function initMap() {
    try {
      if (typeof cytoscapeElk !== "undefined" && typeof ELK !== "undefined") { cytoscape.use(cytoscapeElk); }
    } catch (e) { /* already registered */ }
    try { hasElk = !!cytoscape.extension("layout", "elk"); } catch (e) { hasElk = false; }
    cy = cytoscape({
      container: $("map"),
      wheelSensitivity: 0.3,
      style: [
        { selector: "node", style: { "label": "data(label)", "font-size": 10, "text-wrap": "wrap",
            "text-valign": "center", "text-halign": "center", "width": "label", "height": "label",
            "padding": "6px", "shape": "round-rectangle", "background-color": "#dfe6f5", "border-width": 1,
            "border-color": "#9aa8c7" } },
        { selector: "node.module", style: { "background-color": "#d4e3ff", "border-color": "#5b7fc8", "font-weight": "bold" } },
        { selector: "node.file", style: { "background-color": "#eef2e2", "border-color": "#8ba05a" } },
        { selector: "node.file.modified", style: { "border-color": "#c0392b", "border-width": 2 } },
        { selector: "node.symbol", style: { "background-color": "#fff", "border-color": "#a0a0b8", "font-size": 9 } },
        { selector: "node.k-class, node.k-struct, node.k-class_template", style: { "background-color": "#f4e8ff", "border-color": "#8a5cc8" } },
        { selector: "node.k-function, node.k-method, node.k-function_template, node.k-constructor", style: { "background-color": "#e9f6ee", "border-color": "#3c9a63" } },
        { selector: "node.k-macro", style: { "background-color": "#fdeee0", "border-color": "#c87f3c" } },
        { selector: "node.open", style: { "text-valign": "top", "text-halign": "center", "text-margin-y": 14,
            "background-opacity": 0.35 } },
        { selector: "node:selected", style: { "border-width": 3, "border-color": "#e69b00" } },
        { selector: "edge", style: { "width": "data(width)", "curve-style": "bezier", "line-color": "#9fb0d0",
            "target-arrow-shape": "triangle", "target-arrow-color": "#9fb0d0", "arrow-scale": 0.7, "opacity": 0.7 } },
        { selector: "edge.include", style: { "line-style": "dashed", "line-color": "#b0a080", "target-arrow-color": "#b0a080" } },
        { selector: "edge:selected, edge.hover", style: { "label": "data(weight)", "font-size": 9, "line-color": "#e69b00",
            "target-arrow-color": "#e69b00", "opacity": 1 } }
      ]
    });
    cy.on("tap", "node", function (ev) {
      var n = ev.target, id = n.id(), t = n.data("type");
      if (t === "module") { toggle(id); showModule(+id.slice(1)); }
      else if (t === "file") {
        var f = idx.file[+id.slice(1)];
        if (current.path === f.path || expanded.has(id)) toggle(id);
        openFile(f.path).then(function () { showFile(f); });
      } else if (t === "symbol") { location.hash = "sym=" + id.slice(1); }
    });
    cy.on("mouseover", "edge", function (ev) { ev.target.addClass("hover"); });
    cy.on("mouseout", "edge", function (ev) { ev.target.removeClass("hover"); });
    render();
  }

  function toggle(id) {
    if (expanded.has(id)) {
      expanded.delete(id);
      if (id.charAt(0) === "m") {  // closing a module closes its files
        (idx.filesByModule[+id.slice(1)] || []).forEach(function (f) { expanded.delete("f" + f.id); });
      }
    } else { expanded.add(id); }
    render(id);
  }

  function reveal(sym) {  // open the module and file that hold an outline symbol
    var f = idx.file[sym.file_id];
    if (!f) return;
    var changed = !expanded.has("m" + f.module_id) || !expanded.has("f" + f.id);
    expanded.add("m" + f.module_id); expanded.add("f" + f.id);
    var target = idx.symbol[sym.id] ? "s" + sym.id : "f" + f.id;
    if (changed) render(target);
    else { cy.$(":selected").unselect(); cy.getElementById(target).select(); }
  }

  // ------------------------------------------------------------------ code pane
  function modeFor(lang) {
    if (lang === "cpp" || lang === "c") return "text/x-c++src";
    if (lang === "python") return "python";
    return "text/plain";
  }

  function openFile(path) {
    if (current.path === path && current.file) return Promise.resolve(current.file);
    return getJSON("/api/file?path=" + encodeURIComponent(path)).then(function (f) {
      current.path = path; current.file = f;
      cm.setOption("mode", modeFor(f.language));
      cm.setValue(f.text);
      cm.clearHistory();
      selLines = [];
      applyAnnotations();
      var info = esc(f.module || "") + " | " + f.line_count + " lines | sha256 " + esc(f.sha256.slice(0, 12));
      if (f.modified) info += ' | <span class="warn">differs from commit</span>';
      if (f.working_copy !== "same") info += ' | <span class="warn">working copy ' + esc(f.working_copy) + " since indexing</span>";
      $("fileinfo").innerHTML = info;
      var raw = $("rawlink");
      raw.hidden = false;
      raw.href = "/raw/" + path.split("/").map(encodeURIComponent).join("/");
      raw.title = "exact text at commit " + META.commit;
      crumbs(f, null);
      return f;
    });
  }

  function applyAnnotations() {
    marks.forEach(function (m) { m.clear(); });
    marks = [];
    cm.clearGutter("lantern-gutter");
    var f = current.file;
    if (!f || !$("opt-annotations").checked) return;
    cm.operation(function () {
      f.occurrences.forEach(function (o) {
        // [start_line, start_col, end_line, end_col, symbol_id, role, kind, qualified_name]
        marks.push(cm.markText({ line: o[0] - 1, ch: o[1] - 1 }, { line: o[2] - 1, ch: o[3] - 1 },
          { className: "xref xref-" + o[5], attributes: { "data-sid": String(o[4]), "data-role": o[5],
            title: o[7] + " (" + o[6] + ", " + o[5] + ")" } }));
      });
      f.outline.forEach(function (s) {
        var el = document.createElement("span");
        el.className = "gutter-mark";
        el.textContent = "●";
        el.title = s.qualified_name;
        el.onclick = function () { location.hash = "sym=" + s.id; };
        cm.setGutterMarker(s.start_line - 1, "lantern-gutter", el);
      });
    });
  }

  function highlight(start, end, flash) {
    selLines.forEach(function (l) { cm.removeLineClass(l, "background", "sel-line"); cm.removeLineClass(l, "background", "flash-line"); });
    selLines = [];
    var cls = flash ? "flash-line" : "sel-line";
    for (var l = start - 1; l <= end - 1 && l < cm.lineCount(); l++) { cm.addLineClass(l, "background", cls); selLines.push(l); }
    cm.scrollIntoView({ from: { line: Math.max(0, start - 4), ch: 0 }, to: { line: Math.min(cm.lineCount() - 1, start + 15), ch: 0 } });
  }

  function crumbs(f, sym) {
    var parts = ['<a data-go="system">' + esc(META.project) + "</a>"];
    if (f) {
      parts.push('<a data-go="module" data-id="' + f.module_id + '">' + esc(f.module || "") + "</a>");
      parts.push('<a data-go="file" data-path="' + esc(f.path) + '">' + esc(f.path) + "</a>");
    }
    if (sym) parts.push("<b>" + esc(sym.qualified_name) + "</b>");
    $("crumbs").innerHTML = parts.join('<span class="sep">/</span>');
  }

  // ------------------------------------------------------------------ detail pane
  function row(html, onclick) {
    var d = document.createElement("div");
    d.className = "row";
    d.innerHTML = html;
    if (onclick) d.onclick = onclick;
    return d;
  }
  function section(title, items, render) {
    if (!items || !items.length) return null;
    var frag = document.createDocumentFragment();
    var h = document.createElement("h3");
    h.textContent = title + " (" + items.length + ")";
    frag.appendChild(h);
    items.forEach(function (it) { frag.appendChild(render(it)); });
    return frag;
  }
  function gotoLoc(path, line) {
    location.hash = "file=" + encodeURIComponent(path) + "&line=" + line;
  }
  function occRow(o) {
    return row('<span class="loc">' + esc(o.path) + ":" + o.start_line + '</span><span class="snip">' + esc(o.text) +
               "</span>" + (o.enclosing ? '<span class="in">in ' + esc(o.enclosing) + "</span>" : ""),
               function () { gotoLoc(o.path, o.start_line); });
  }
  function relRow(r) {
    return row('<span class="loc">' + esc(r.display_name || r.qualified_name) + '</span><span class="in">' +
               esc(r.qualified_name) + (r.count > 1 ? " x" + r.count : "") + "</span>",
               function () { location.hash = "sym=" + r.id; });
  }

  function showSymbol(s) {
    var d = $("detail");
    d.innerHTML = "";
    var head = document.createElement("div");
    head.innerHTML = "<h2>" + esc(s.qualified_name) + '<span class="kind">' + esc(s.kind) + "</span></h2>" +
      '<div class="mono">' + esc(s.display_name || "") + (s.signature ? "  : " + esc(s.signature) : "") + "</div>" +
      '<div class="loc">' + esc(s.path) + ":" + s.start_line + "-" + s.end_line + (s.is_defined ? "" : " (declaration only)") + "</div>" +
      (s.documentation ? '<pre class="doc">' + esc(s.documentation) + "</pre>" : "") +
      (s.parent ? '<div>in <a href="#sym=' + s.parent.id + '">' + esc(s.parent.qualified_name) + "</a></div>" : "");
    d.appendChild(head);
    [
      section("Definition", s.definitions, occRow),
      section("Declarations", s.declarations, occRow),
      section("Called by", s.callers, relRow),
      section("Calls", s.callees, relRow),
      section("References", s.references, occRow),
      section("Used by", s.used_by, relRow),
      section("Uses", s.uses, relRow),
      section("Bases and overridden", s.bases, relRow),
      section("Derived and overriders", s.derived, relRow),
      section("Members", s.members, function (m) {
        return row('<span class="loc">' + esc(m.display_name || m.name) + '</span><span class="in">' + esc(m.kind) + " " +
                   esc(m.path) + ":" + m.start_line + "</span>", function () { location.hash = "sym=" + m.id; });
      }),
      section("Facts", s.facts, function (f) { return row("<b>" + esc(f.kind) + "</b> " + esc(f.value) + ' <span class="in">' + esc(f.source) + "</span>"); })
    ].forEach(function (x) { if (x) d.appendChild(x); });
  }

  function showFile(f) {
    var d = $("detail");
    d.innerHTML = "<h2>" + esc(f.path) + '<span class="kind">file</span></h2>';
    var outline = (current.file && current.file.path === f.path) ? current.file.outline : (idx.symsByFile[f.id] || []);
    var x = section("Symbols", outline, function (s) {
      return row('<span class="loc">' + esc(s.display_name || s.name) + '</span><span class="in">' + esc(s.kind) + " line " +
                 s.start_line + "</span>", function () { location.hash = "sym=" + s.id; });
    });
    if (x) d.appendChild(x);
  }

  function showModule(mid) {
    var m = idx.module[mid];
    var d = $("detail");
    d.innerHTML = "<h2>" + esc(m.name) + '<span class="kind">module</span></h2>';
    var x = section("Files", idx.filesByModule[mid], function (f) {
      return row('<span class="loc">' + esc(f.path) + '</span><span class="in">' + f.line_count + " lines, " +
                 (idx.symsByFile[f.id] || []).length + " symbols</span>", function () { location.hash = "file=" + encodeURIComponent(f.path); });
    });
    if (x) d.appendChild(x);
  }

  function showSystem() {
    var d = $("detail");
    var c = META.counts;
    d.innerHTML = "<h2>" + esc(META.project) + '<span class="kind">system</span></h2><div>' +
      esc(c.modules) + " modules, " + esc(c.files) + " files, " + esc(c.symbols) + " symbols, " +
      esc(c.occurrences) + " occurrences, " + esc(c.relationships) + " relationships</div><div class='mono'>indexed " +
      esc(META.indexed_at) + " by " + esc(META.indexer) + "</div>";
  }

  // ------------------------------------------------------------------ navigation (URL hash)
  function route() {
    var h = location.hash.replace(/^#/, "");
    var p = {};
    h.split("&").forEach(function (kv) { var i = kv.indexOf("="); if (i > 0) p[kv.slice(0, i)] = decodeURIComponent(kv.slice(i + 1)); });
    if (p.sym) {
      getJSON("/api/symbol?id=" + p.sym).then(function (s) {
        current.symbol = s;
        return openFile(s.path).then(function (f) {
          highlight(s.start_line, s.end_line, false);
          crumbs(f, s);
          showSymbol(s);
          reveal(s);
        });
      }).catch(err);
    } else if (p.file) {
      openFile(p.file).then(function (f) {
        if (p.line) highlight(+p.line, +p.line, true);
        var fi = idx.fileByPath[f.path];
        if (fi && !p.line) showFile(fi);
      }).catch(err);
    }
  }

  function err(e) { $("detail").innerHTML = '<p class="hint">Error: ' + esc(e.message || e) + "</p>"; }

  // ------------------------------------------------------------------ search
  function initSearch() {
    var box = $("search"), res = $("results"), timer = null, items = [], active = -1;
    function close() { res.hidden = true; active = -1; }
    function pick(i) { if (items[i]) { location.hash = "sym=" + items[i].id; close(); box.blur(); } }
    box.addEventListener("input", function () {
      clearTimeout(timer);
      timer = setTimeout(function () {
        var q = box.value.trim();
        if (!q) { close(); return; }
        getJSON("/api/search?q=" + encodeURIComponent(q)).then(function (rows) {
          items = rows; active = -1;
          res.innerHTML = rows.length ? "" : "<div>no match</div>";
          rows.forEach(function (r, i) {
            var d = document.createElement("div");
            d.innerHTML = esc(r.qualified_name) + ' <span class="where">' + esc(r.kind) + " " + esc(r.path) + ":" + r.start_line + "</span>";
            d.onmousedown = function (e) { e.preventDefault(); pick(i); };
            res.appendChild(d);
          });
          res.hidden = false;
        });
      }, 180);
    });
    box.addEventListener("keydown", function (e) {
      var rows = res.querySelectorAll("div");
      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        e.preventDefault();
        active = Math.max(0, Math.min(rows.length - 1, active + (e.key === "ArrowDown" ? 1 : -1)));
        rows.forEach(function (r, i) { r.classList.toggle("active", i === active); });
      } else if (e.key === "Enter") { pick(active < 0 ? 0 : active); }
      else if (e.key === "Escape") { close(); }
    });
    box.addEventListener("blur", function () { setTimeout(close, 150); });
  }

  // ------------------------------------------------------------------ start
  function init() {
    cm = CodeMirror($("code"), { value: "", readOnly: true, lineNumbers: true, mode: "text/x-c++src",
                                 gutters: ["lantern-gutter", "CodeMirror-linenumbers"], viewportMargin: 50 });
    cm.getWrapperElement().addEventListener("click", function (e) {
      var t = e.target.closest ? e.target.closest("[data-sid]") : null;
      if (!t) return;
      var sid = t.getAttribute("data-sid"), role = t.getAttribute("data-role");
      if (role === "reference") { location.hash = "sym=" + sid; }        // go to definition
      else { getJSON("/api/symbol?id=" + sid).then(showSymbol); }       // list references
    });
    $("opt-annotations").addEventListener("change", applyAnnotations);
    $("opt-refs").addEventListener("change", function () { render(); });
    $("opt-includes").addEventListener("change", function () { render(); });
    $("expand-all").addEventListener("click", function () { G.modules.forEach(function (m) { expanded.add("m" + m.id); }); render(); });
    $("collapse-all").addEventListener("click", function () { expanded.clear(); render(); });
    $("crumbs").addEventListener("click", function (e) {
      var a = e.target.closest("a");
      if (!a) return;
      var go = a.getAttribute("data-go");
      if (go === "system") showSystem();
      else if (go === "module") showModule(+a.getAttribute("data-id"));
      else if (go === "file") location.hash = "file=" + encodeURIComponent(a.getAttribute("data-path"));
    });
    initSearch();
    Promise.all([getJSON("/api/meta"), getJSON("/api/graph")]).then(function (r) {
      META = r[0]; G = r[1];
      document.title = "Lantern: " + META.project;
      $("project").textContent = META.project;
      $("commit").innerHTML = "commit " + esc(META.commit.slice(0, 12)) + (META.branch ? " (" + esc(META.branch) + ")" : "") +
        (META.dirty ? '<span class="dirty">uncommitted changes indexed</span>' : "");
      $("commit").title = META.commit + "\nindexed " + META.indexed_at + " by " + META.indexer;
      crumbs(null, null);
      buildIndex();
      initMap();
      showSystem();
      route();
    }).catch(err);
    window.addEventListener("hashchange", route);
  }

  if (typeof CodeMirror === "undefined" || typeof cytoscape === "undefined") {
    document.addEventListener("DOMContentLoaded", function () {
      document.body.innerHTML = "<p style='padding:20px'>Lantern could not load CodeMirror or Cytoscape from cdn.jsdelivr.net. " +
        "The page needs network access to the CDN.</p>";
    });
  } else if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else { init(); }
})();
