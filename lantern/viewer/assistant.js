/* Lantern AI assistant: zero-clutter spatial UI, 4 LLM transports, client context builder. */
(function () {
  "use strict";
  if (typeof window === "undefined" || typeof document === "undefined" || !window.__LANTERN_API__) return;
  if (typeof document.querySelector !== "function" || typeof window.addEventListener !== "function") return;

  const api = window.__LANTERN_API__;
  const esc = typeof api.esc === "function" ? api.esc : (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const MEM = {};
  const storeOf = (tab) => { try { return tab ? window.sessionStorage : window.localStorage; } catch (e) { return null; } };
  const getVal = (k, tab) => { const s = storeOf(tab); try { const v = s ? s.getItem(k) : MEM[k]; return v == null ? "" : v; } catch (e) { return MEM[k] || ""; } };
  const setVal = (k, v, tab) => { MEM[k] = v; const s = storeOf(tab); try { if (s) { if (v) s.setItem(k, v); else s.removeItem(k); } } catch (e) {} };
  const loadJson = (k, d) => { try { const s = getVal(k, false) || getVal(k, true); return s ? JSON.parse(s) : d; } catch (e) { return d; } };
  const isHttp = () => !!(window.location && (location.protocol === "http:" || location.protocol === "https:"));
  const estTokens = (s) => Math.ceil(String(s || "").length / 4);
  const getRoute = () => { const r = (api.getRoute && api.getRoute()) || {}; return Object.assign({ k: r.t || r.k || "top", t: r.t || r.k || "top" }, r); };
  const fileLines = (f) => (f && f.text != null ? String(f.text).split("\n") : null);
  const mk = (tag, cls, html) => { const e = document.createElement(tag); if (cls) e.className = cls; if (html != null) e.innerHTML = html; return e; };
  const rm = (e) => { if (e && e.parentNode) e.parentNode.removeChild(e); };
  const bind = (root, sel, ev, fn) => { const e = root && root.querySelector(sel); if (e) e.addEventListener(ev, fn); return e; };
  const field = (lbl, inner) => '<div class="ai-field"><label>' + lbl + "</label>" + inner + "</div>";

  function fnv1a(s) {
    let h = 2166136261;
    s = String(s || "");
    for (let i = 0; i < s.length; i++) { h ^= s.charCodeAt(i); h = Math.imul(h, 16777619); }
    return (h >>> 0).toString(16);
  }
  function firstSentences(t, n) {
    t = String(t || "").replace(/\s+/g, " ").trim();
    if (!t) return "";
    const out = [], re = /[^.!?]+[.!?]+/g;
    let m;
    while ((m = re.exec(t)) && out.length < (n || 2)) out.push(m[0].trim());
    return out.length ? out.join(" ") : t.slice(0, 220);
  }
  function loadFile(path) {
    return new Promise((res) => {
      const fm = (api.getFilesMap && api.getFilesMap()) || {}, f = fm[path];
      if (!f || f.text != null || typeof api.loadFileChunk !== "function") return res(f || null);
      try { api.loadFileChunk(path, (loaded) => res(loaded || fm[path] || f)); } catch (e) { res(f); }
    });
  }
  function fetchTimeout(url, opts, ms) {
    const ctrl = typeof AbortController === "function" ? new AbortController() : null;
    const t = ctrl ? setTimeout(() => ctrl.abort(), ms || 1200) : null;
    const o = Object.assign({}, opts || {});
    if (ctrl && !o.signal) o.signal = ctrl.signal;
    return fetch(url, o).finally(() => { if (t) clearTimeout(t); });
  }
  function safeHashHref(raw) {
    var s = String(raw || "").trim();
    return s.charAt(0) === "#" ? s : "#";
  }
  function renderInline(line) {
    let h = typeof api.renderRich === "function" ? api.renderRich(line) : esc(line);
    // Only apply bold and `#...` linkification in plain text segments outside existing <a> or <code> tags
    const parts = h.split(/(<[^>]+>)/);
    let inA = 0, inCode = 0;
    for (let i = 0; i < parts.length; i++) {
      const p = parts[i];
      if (p.charAt(0) === "<") {
        if (/^<a\b/i.test(p)) inA++;
        else if (/^<\/a\b/i.test(p)) inA = Math.max(0, inA - 1);
        else if (/^<code\b/i.test(p)) inCode++;
        else if (/^<\/code\b/i.test(p)) inCode = Math.max(0, inCode - 1);
      } else if (!inCode) {
        let seg = p.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
        if (!inA) {
          seg = seg.replace(/(^|[\s(>])(#(?:f|s|c|l|code|d|eq)\/[A-Za-z0-9_.:/\-]+)/g, (m, pre, u) => pre + '<a class="ai-link" href="' + esc(u) + '">' + esc(u) + "</a>");
        }
        parts[i] = seg;
      }
    }
    return parts.join("");
  }
  function renderMd(text) {
    text = String(text || "").trim();
    if (!text) return "";
    const blocks = [], parts = text.split(/```([a-zA-Z0-9_-]*)\n?([\s\S]*?)```/g);
    for (let i = 0; i < parts.length; i += 3) {
      if (parts[i] && parts[i].trim()) {
        parts[i].trim().split(/\n{2,}/).forEach((p) => {
          const ls = p.split("\n");
          if (ls.every((l) => /^\s*[-*]\s+/.test(l))) blocks.push("<ul>" + ls.map((l) => "<li>" + renderInline(l.replace(/^\s*[-*]\s+/, "")) + "</li>").join("") + "</ul>");
          else blocks.push("<p>" + ls.map(renderInline).join("<br>") + "</p>");
        });
      }
      if (i + 2 < parts.length) blocks.push("<pre><code>" + esc(parts[i + 2].replace(/\n$/, "")) + "</code></pre>");
    }
    return blocks.join("");
  }
  const VALID_ACTS = { annotate: 1, highlight: 1, tour: 1, replace_note: 1, navigate: 1 };
  function extractActions(fullText) {
    const actions = [];
    const reply = String(fullText || "").replace(/```lantern-actions\s*([\s\S]*?)```/g, (m, body) => {
      try {
        const p = JSON.parse(body.trim());
        const list = Array.isArray(p) ? p : (Array.isArray(p && p.actions) ? p.actions : (p && p.type ? [p] : []));
        list.forEach((a) => { if (a && VALID_ACTS[a.type]) actions.push(a); });
      } catch (e) {}
      return "";
    }).trim();
    return { actions, reply };
  }

  // ------------------------------------------------------------------ state
  const _savedCfg = loadJson("lantern.ai.cfg", {});
  const _initCfg = Object.assign({
    transport: "local-harness", harnessUrl: isHttp() ? location.origin : "http://127.0.0.1:8766", harnessKind: "lantern",
    localLlmUrl: "http://127.0.0.1:11434/v1", localLlmModel: "", openrouterModel: "openrouter/free",
    apiProvider: "openrouter", apiModel: "openrouter/free", tabOnly: false, enabled: false, cfgVersion: 2
  }, _savedCfg);
  if ((_savedCfg.cfgVersion || 0) < 2) { _initCfg.tabOnly = false; _initCfg.cfgVersion = 2; }
  const ST = {
    cfg: _initCfg,
    connected: false, enabled: false, agentLabel: "", oauthError: "", busy: false, abortCtrl: null, drawerOpen: false, ctxExpanded: false,
    history: [], sentHashes: {}, excluded: {}, extraPins: [], serverCtx: null, afterRoute: [],
    activeTour: null, activeSpot: null, lastTarget: null, lastSelection: null, threadId: "t-" + Date.now().toString(36)
  };
  const saveCfg = () => { ST.cfg.cfgVersion = 2; setVal("lantern.ai.cfg", JSON.stringify(ST.cfg), false); };
  const getApiKey = (k) => getVal("lantern.ai.key." + k, true) || getVal("lantern.ai.key." + k, false);
  const getApiKeyScope = (k) => getVal("lantern.ai.key." + k, false) ? "browser" : (getVal("lantern.ai.key." + k, true) ? "tab" : "");
  const setApiKey = (k, v, tab) => { setVal("lantern.ai.key." + k, "", true); setVal("lantern.ai.key." + k, "", false); if (v) setVal("lantern.ai.key." + k, v, !!tab); };
  const getHarnessToken = () => getVal("lantern.ai.assistToken", true);
  const setHarnessToken = (tok) => setVal("lantern.ai.assistToken", tok || "", true);
  ST.enabled = !!ST.cfg.enabled || (_savedCfg.enabled == null && (
    (ST.cfg.transport === "openrouter" && !!getApiKey("openrouter")) ||
    (ST.cfg.transport === "api-key" && !!getApiKey(ST.cfg.apiProvider || "openrouter")) ||
    (ST.cfg.transport === "local-llm" && !!(ST.cfg.localLlmUrl && ST.cfg.localLlmModel))
  ));
  const isHarnessPaired = () => ST.cfg.transport === "local-harness" && ST.cfg.harnessKind === "lantern" && !!getHarnessToken();
  const defaultModelFor = (p) => ({ openai: "gpt-4o-mini", anthropic: "claude-sonnet-4-20250514", gemini: "gemini-2.5-flash" }[p] || "openrouter/free");
  function currentAgentName() {
    if (ST.agentLabel) return ST.agentLabel;
    const id = ST.cfg.transport;
    if (id === "local-harness") return ST.cfg.harnessKind === "opencode" ? "OpenCode" : (ST.cfg.harnessLabel || "Local Helper");
    if (id === "local-llm") return "Local LLM (" + (ST.cfg.localLlmModel || "local") + ")";
    if (id === "openrouter") return "OpenRouter (" + (ST.cfg.openrouterModel || "openrouter/free") + ")";
    return (ST.cfg.apiProvider || "API") + " (" + (ST.cfg.apiModel || defaultModelFor(ST.cfg.apiProvider)) + ")";
  }
  function refreshConnected() {
    const id = ST.cfg.transport;
    const ready = id === "local-harness" ? (ST.cfg.harnessKind === "opencode" || !!getHarnessToken())
      : id === "local-llm" ? !!(ST.cfg.localLlmUrl && ST.cfg.localLlmModel)
      : id === "openrouter" ? !!getApiKey("openrouter") : (id === "api-key" && !!getApiKey(ST.cfg.apiProvider));
    ST.connected = !!(ST.enabled && ready);
    updateStatusDot();
    const btn = document.getElementById("ai-btn");
    if (btn) btn.title = ST.connected ? ("AI Assistant: " + currentAgentName()) : "Connect AI assistant";
    if (ui.drawer) { const sub = ui.drawer.querySelector("[data-dsub]"); if (sub) sub.textContent = ST.connected ? currentAgentName() : "Not connected"; }
  }

  // ------------------------------------------------------------------ 5-tier context builder
  const SYSTEM_RULES = [
    "You are a concise, precise codebase assistant embedded inside Lantern.",
    "Cite real Lantern hashes (#f/path, #s/id, #code/path:line, #c/id, #l/id). No filler, no analogies, no em/en dashes.",
    "When a spatial viewer action fits, append one fenced ```lantern-actions JSON array at the end:",
    '1. {"type":"annotate","path":"src/a.rs","start_line":10,"end_line":24,"title":"Title","text":"Concise note"}',
    '2. {"type":"highlight","targets":["#f/src/a.rs","#l/core"],"caption":"Short caption"}',
    '3. {"type":"tour","title":"Title","steps":[{"target":"#code/src/a.rs:10","title":"Step","caption":"1-2 sentences","start_line":10,"end_line":20}]}',
    '4. {"type":"replace_note","target":"file:src/a.rs","text":"Plain-English rewrite"}',
    '5. {"type":"navigate","hash":"#f/src/a.rs"}',
    "Prefer annotate for Explain here/selection, highlight or tour for Trace connections, replace_note for Rewrite in plain English."
  ].join("\n");

  function fmtSlice(fl, lo, hi, cap) {
    lo = Math.max(1, lo); hi = Math.min(fl.length, Math.min(lo + (cap || 100), hi));
    const out = []; for (let i = lo; i <= hi; i++) out.push(i + ": " + fl[i - 1]); return out;
  }
  function describeTarget(tidStr) {
    const D = api.getData && api.getData(), fm = (api.getFilesMap && api.getFilesMap()) || {};
    if (!D || !tidStr) return "";
    if (tidStr.startsWith("file:")) { const p = tidStr.slice(5).split(":")[0], f = fm[p]; return f ? "File " + p + (f.plain ? ": " + firstSentences(f.plain, 2) : "") : tidStr; }
    if (tidStr.startsWith("concept:")) { const c = D.concepts && D.concepts[tidStr.slice(8)]; return c ? "Concept " + c.title + (c.plain ? ": " + firstSentences(c.plain, 2) : "") : tidStr; }
    if (tidStr.startsWith("layer:")) { const l = D.layers && D.layers[tidStr.slice(6)]; return l ? "Layer " + l.title + (l.plain ? ": " + firstSentences(l.plain, 2) : "") : tidStr; }
    if (tidStr.startsWith("symbol:")) {
      const rawS = tidStr.slice(7);
      const [q, fp] = rawS.split("@");
      const s = (D.symbols && D.symbols[rawS]) || Object.values(D.symbols || {}).find((x) => x.q === q && (!fp || (D.files[x.f] && D.files[x.f].path === fp)));
      if (s) return "Symbol " + s.q + " (#s/" + s.id + " in " + ((D.files[s.f] || {}).path || "") + ":" + s.l + ")" + (s.p ? ": " + firstSentences(s.p, 2) : "");
    }
    return tidStr;
  }
  const NAV_EVENTS = { view: 1, dive: 1, open: 1, lookup: 1, "lookup-go": 1, preview: 1, pin: 1, equation: 1 };
  function buildAttentionTrail() {
    const evs = (api.getLogRecent && api.getLogRecent()) || [];
    if (!evs.length) return { trail: "", signals: [], ranked: [] };
    const now = Date.now(), scores = {}, seq = [];
    let fails = 0, rapidEsc = 0, lastEsc = 0;
    evs.forEach((ev) => {
      if (!ev) return;
      const ts = ev.time ? Date.parse(ev.time) : now, age = Math.max(0, (now - (isNaN(ts) ? now : ts)) / 1000);
      const decay = Math.pow(0.5, age / 300), tp = String(ev.type || "");
      if (tp === "search" && (ev.hits === 0 || ev.empty)) { fails++; return; }
      if (tp === "escape" || tp === "up" || tp === "esc") { if (lastEsc && ts - lastEsc < 8000) rapidEsc++; lastEsc = ts; return; }
      if (!NAV_EVENTS[tp] || (tp === "pin" && ev.on === false)) return;
      let tgt = String(ev.target || ev.route || "");
      if (!tgt || tgt === "top") return;
      if (tgt.startsWith("file:")) tgt = "file:" + tgt.slice(5).split(":")[0];
      else if (tgt.startsWith("region:")) tgt = "file:" + tgt.slice(7).split(":")[0];
      const w = tp === "pin" ? 5 : (tp === "lookup" || tp === "lookup-go") ? 3 : (tp === "dive" || tp === "view" || tp === "open") ? (2 + Math.min(4, (ev.dwell || 0) / 15)) : 1;
      scores[tgt] = (scores[tgt] || 0) + w * decay;
      if (!seq.length || seq[seq.length - 1] !== tgt) seq.push(tgt);
    });
    const signals = [];
    if (seq.length >= 4) {
      const tail = seq.slice(-8), a = tail[tail.length - 1], b = tail[tail.length - 2];
      let sw = 0; for (let i = 1; i < tail.length; i++) if ((tail[i] === a && tail[i - 1] === b) || (tail[i] === b && tail[i - 1] === a)) sw++;
      if (sw >= 3 && a !== b) signals.push("Oscillating between " + a + " and " + b);
    }
    if (fails >= 2) signals.push(fails + " failed searches recently");
    if (rapidEsc >= 2) signals.push("Repeated rapid escapes while navigating");
    return { trail: seq.slice(-10).join(" -> "), signals, ranked: Object.keys(scores).sort((x, y) => scores[y] - scores[x]) };
  }
  function buildFocusSection(opts) {
    const D = api.getData && api.getData(), fm = (api.getFilesMap && api.getFilesMap()) || {}, sbf = (api.getSymsByFile && api.getSymsByFile()) || {};
    if (!D) return { id: "top", label: "Current view", tier: 1, text: "" };
    const sel = opts && opts.selection, tgt = opts && opts.target, r = getRoute(), ls = [];
    if (sel && sel.path && fm[sel.path]) {
      const sf = fm[sel.path], fl = fileLines(sf), lbl = sel.path + ":" + sel.startLine + "-" + sel.endLine;
      ls.push("Selected code in #code/" + sel.path + ":" + sel.startLine + " (lines " + sel.startLine + "-" + sel.endLine + "):");
      if (sf.plain) ls.push("File note: " + firstSentences(sf.plain, 2));
      ls.push(...(fl ? fmtSlice(fl, sel.startLine - 10, sel.endLine + 10, 110) : [String(sel.text || "").slice(0, 2400)]));
      return { id: "region:" + lbl, label: "Selection " + lbl, tier: 1, text: ls.join("\n") };
    }
    if (tgt && tgt.kind === "equation" && D.math && D.math[tgt.eq]) {
      const eq = D.math[tgt.eq];
      return { id: "eq:" + tgt.eq, label: "Equation " + tgt.eq, tier: 1, text: "Equation [" + tgt.eq + "] (" + (eq.section || eq.tex_file || "") + "):\nTeX: " + (eq.tex || "") };
    }
    if (tgt && (tgt.kind === "line" || (tgt.kind === "region" && tgt.startLine)) && tgt.path && fm[tgt.path]) {
      const lf = fm[tgt.path], fl = fileLines(lf), sL = tgt.startLine || tgt.line, eL = tgt.endLine || sL, lbl = tgt.path + ":" + sL + (eL !== sL ? "-" + eL : "");
      ls.push("Focused code #code/" + tgt.path + ":" + sL + (eL !== sL ? " (lines " + sL + "-" + eL + ")" : ""));
      if (lf.plain) ls.push("File note: " + firstSentences(lf.plain, 2));
      if (fl) ls.push(...fmtSlice(fl, sL - 10, eL + 12, 60));
      return { id: "region:" + tgt.path + ":" + sL + "-" + eL, label: lbl, tier: 1, text: ls.join("\n") };
    }
    const symId = (tgt && tgt.symId) || (r.k === "symbol" ? r.id : null);
    if (symId && D.symbols && D.symbols[symId]) {
      const s = D.symbols[symId], f0 = D.files && D.files[s.f];
      ls.push("Symbol #s/" + s.id + " (" + s.q + ") in " + (f0 ? f0.path : "") + ":" + s.l + "-" + s.e);
      if (s.sig) ls.push("Signature: " + s.sig);
      if (s.p) ls.push("Note: " + s.p);
      if (f0) {
        if (f0.concept && D.concepts[f0.concept]) ls.push("Concept: #c/" + f0.concept + " (" + D.concepts[f0.concept].title + ")");
        if (f0.layer && D.layers[f0.layer]) ls.push("Layer: #l/" + f0.layer + " (" + D.layers[f0.layer].title + ")");
        const fl0 = fileLines(f0); if (fl0) ls.push("Source:", ...fmtSlice(fl0, (s.l || 1) - 10, Math.max(s.l || 1, s.e || s.l || 1) + 10, 90));
      }
      const fmtRel = (arr) => arr.slice(0, 8).map((x) => { const cs = D.symbols[x[0]]; return cs ? "#s/" + cs.id + " " + cs.q + (cs.p ? " (" + firstSentences(cs.p, 1) + ")" : "") : x[0]; }).join("; ");
      if (s.cr && s.cr.length) ls.push("Callers: " + fmtRel(s.cr));
      if (s.ce && s.ce.length) ls.push("Callees: " + fmtRel(s.ce));
      if (s.m && s.m.length) ls.push("Equations: " + s.m.join(", "));
      return { id: "symbol:" + s.q + (f0 ? "@" + f0.path : ""), label: "Symbol " + s.q, tier: 1, text: ls.join("\n") };
    }
    const fpath = (tgt && tgt.path) || ((r.k === "file" || r.k === "code" || r.k === "raw") ? r.path : null);
    if (fpath && fm[fpath]) {
      const f1 = fm[fpath], fl1 = fileLines(f1), syms = (sbf[f1.i] || []).slice(0, 24), vis = api.getVisibleLines && api.getVisibleLines();
      ls.push("File #f/" + fpath + " (" + (f1.lines || (fl1 ? fl1.length : 0)) + " lines)");
      if (f1.concept && D.concepts[f1.concept]) ls.push("Concept: #c/" + f1.concept + " (" + D.concepts[f1.concept].title + ")");
      if (f1.layer && D.layers[f1.layer]) ls.push("Layer: #l/" + f1.layer + " (" + D.layers[f1.layer].title + ")");
      if (f1.plain) ls.push("Note: " + f1.plain);
      if (syms.length) ls.push("Symbols: " + syms.map((x) => "#s/" + x.id + " " + (x.sig || x.q) + " [L" + x.l + "]").join("; "));
      if (fl1) { const vlo = (vis && vis.path === fpath && vis.start) ? vis.start : (r.line || 1), vhi = (vis && vis.path === fpath && vis.end) ? Math.min(vis.end, vlo + 55) : Math.min(fl1.length, vlo + 55); ls.push("Visible lines (" + vlo + "-" + vhi + "):", ...fmtSlice(fl1, vlo, vhi, 55)); }
      const uses = [], usedBy = [];
      (D.fdeps || []).forEach((d) => { if (d[0] === fpath) uses.push(d[1]); else if (d[1] === fpath) usedBy.push(d[0]); });
      if (uses.length) ls.push("Uses: " + uses.slice(0, 10).join(", "));
      if (usedBy.length) ls.push("Used by: " + usedBy.slice(0, 10).join(", "));
      if (D.diff && D.diff.files) {
        const mod = (D.diff.files.modified || []).find((x) => x.path === fpath);
        const add = (D.diff.files.added || []).find((x) => x.path === fpath);
        const ren = (D.diff.files.renamed || []).find((x) => x.path === fpath);
        if (mod) {
          ls.push("Recent diff (" + ((D.diff.from && D.diff.from.label) || "prev") + " -> " + ((D.diff.to && D.diff.to.label) || "cur") + "): modified (+" + (mod.added_lines || 0) + "/-" + (mod.removed_lines || 0) + " lines)");
          if (mod.patch) ls.push("Patch excerpt:\n" + String(mod.patch).split("\n").slice(0, 35).join("\n"));
        } else if (add) {
          ls.push("Recent diff: file added (+" + (add.lines || 0) + " lines)");
        } else if (ren) {
          ls.push("Recent diff: renamed from " + ren.old_path + (ren.modified ? " (+" + (ren.added_lines || 0) + "/-" + (ren.removed_lines || 0) + ")" : " (unchanged)"));
        }
      }
      return { id: "file:" + fpath, label: "File " + fpath, tier: 1, text: ls.join("\n") };
    }
    if (r.k === "diff" && D.diff) {
      const df = D.diff, s = df.summary || {}, dfF = df.files || {}, dfS = df.symbols || {}, dfD = df.dependencies || {};
      ls.push("Commit Diff (#diff): " + ((df.from && df.from.label) || "from") + " -> " + ((df.to && df.to.label) || "to"));
      ls.push("Files: +" + (s.files_added || 0) + " added, ~" + (s.files_modified || 0) + " modified, -" + (s.files_removed || 0) + " removed, R" + (s.files_renamed || 0) + " renamed (+" + (s.lines_added || 0) + "/-" + (s.lines_removed || 0) + " lines)");
      ls.push("Symbols: +" + (s.symbols_added || 0) + " added, ~" + (s.symbols_modified || 0) + " modified, -" + (s.symbols_removed || 0) + " removed, >" + (s.symbols_moved || 0) + " moved");
      if ((dfF.modified || []).length) ls.push("Modified files: " + dfF.modified.slice(0, 15).map((f) => "#f/" + f.path + " (+" + (f.added_lines || 0) + "/-" + (f.removed_lines || 0) + ")").join(", "));
      if ((dfF.added || []).length) ls.push("Added files: " + dfF.added.slice(0, 10).map((f) => "#f/" + f.path).join(", "));
      if ((dfF.removed || []).length) ls.push("Removed files: " + dfF.removed.slice(0, 10).map((f) => f.path).join(", "));
      if ((dfS.modified || []).length) ls.push("Modified symbols: " + dfS.modified.slice(0, 15).map((x) => x.qualified_name + " (" + x.path + ")").join("; "));
      if ((dfD.layer_breaks_added || []).length) ls.push("New layer breaks: " + dfD.layer_breaks_added.slice(0, 8).map((b) => b.from + " (" + b.lfrom + ") -> " + b.to + " (" + b.lto + ")").join("; "));
      return { id: "diff", label: "Commit Diff", tier: 1, text: ls.join("\n") };
    }
    const lid = (tgt && tgt.layerId) || (r.k === "layer" ? r.id : null);
    if (lid && D.layers && D.layers[lid]) {
      const ly = D.layers[lid], brks = (D.layer_breaks || []).filter((b) => b.lfrom === lid || b.lto === lid);
      ls.push("Layer #l/" + lid + " (" + ly.title + ")", ly.plain ? "Summary: " + ly.plain : "", (ly.members || []).length ? "Files: " + ly.members.slice(0, 20).join(", ") : "", brks.length ? "Layer breaks: " + brks.slice(0, 10).map((b) => b.from + " -> " + b.to).join("; ") : "");
      return { id: "layer:" + lid, label: "Layer " + ly.title, tier: 1, text: ls.filter(Boolean).join("\n") };
    }
    if (r.k === "layers") {
      ls.push("Architecture (#L): " + (D.layer_order || []).map((id) => "#l/" + id + " " + ((D.layers[id] || {}).title || id)).join(" -> "));
      if ((D.layer_breaks || []).length) ls.push("Breaks (" + D.layer_breaks.length + "): " + D.layer_breaks.slice(0, 12).map((b) => b.from + " -> " + b.to).join("; "));
      return { id: "layers", label: "Architecture", tier: 1, text: ls.join("\n") };
    }
    const cid = (tgt && tgt.conceptId) || (r.k === "concept" ? r.id : null);
    if (cid && D.concepts && D.concepts[cid]) {
      const c0 = D.concepts[cid], flw = (D.flows || []).filter((x) => x.from === cid || x.to === cid);
      ls.push("Concept #c/" + cid + " (" + c0.title + ")", c0.plain ? "Summary: " + c0.plain : "",
        (c0.children || []).length ? "Children: " + c0.children.map((k) => { const ch = D.concepts[k]; return ch ? "#c/" + k + " " + ch.title + (ch.plain ? " (" + firstSentences(ch.plain, 1) + ")" : "") : k; }).join("; ") : "",
        (c0.members || []).length ? "Files: " + c0.members.slice(0, 16).join(", ") : "",
        flw.length ? "Flows: " + flw.slice(0, 10).map((x) => x.from + " -> " + x.to + (x.label ? " (" + x.label + ")" : "")).join("; ") : "");
      return { id: "concept:" + cid, label: "Concept " + c0.title, tier: 1, text: ls.filter(Boolean).join("\n") };
    }
    return { id: "top", label: (D.project && D.project.title) || "Overview", tier: 1, text: "Viewing route " + (api.getHash ? api.getHash() : "#") };
  }
  function buildContextPack(opts) {
    opts = opts || {};
    const D = api.getData && api.getData(), budget = 3500, sections = [];
    if (D && D.project) {
      const t0 = ["Project: " + (D.project.title || ""), D.project.plain ? "Summary: " + firstSentences(D.project.plain, 2) : "",
        (D.roots || []).length ? "Top concepts: " + D.roots.slice(0, 8).map((id) => "#c/" + id + " " + ((D.concepts && D.concepts[id] && D.concepts[id].title) || id)).join(", ") : "",
        (D.layer_order || []).length ? "Layers: " + D.layer_order.map((id) => (D.layers && D.layers[id] && D.layers[id].title) || id).join(" -> ") : ""].filter(Boolean);
      sections.push({ id: "tier0", label: "Project orientation", tier: 0, text: t0.join("\n") });
    }
    const focus = buildFocusSection(opts); if (focus.text) sections.push(focus);
    const att = buildAttentionTrail();
    if (att.trail || att.signals.length) sections.push({ id: "tier2:trail", label: "Recent attention trail", tier: 2, text: [att.trail ? "Recent trail: " + att.trail : "", att.signals.length ? "Signals: " + att.signals.join("; ") : ""].filter(Boolean).join("\n") });
    const pinnedSet = new Set([api.getPinned && api.getPinned(), ...ST.extraPins].filter(Boolean));
    const bgIds = [];
    [...pinnedSet, ...att.ranked.slice(0, 3)].forEach((id) => { if (id && id !== focus.id && !bgIds.includes(id)) bgIds.push(id); });
    bgIds.slice(0, Math.max(4, pinnedSet.size)).forEach((id) => {
      const d = describeTarget(id);
      if (d && d !== id) sections.push({ id, label: (pinnedSet.has(id) ? "Pinned: " : "Related: ") + id, tier: 2, text: d });
    });
    if (typeof api.getReviews === "function") {
      const curTid = api.tid ? api.tid(api.getHash ? api.getHash() : "#") : focus.id;
      const rvs = (api.getReviews(curTid) || []).filter((r) => r && (r.body || r.status === "question" || r.status === "suspect" || r.status === "follow_up"));
      if (rvs.length) {
        const rvTxt = rvs.map((r) => "[" + (r.status || "note") + "]" + (r.tags && r.tags.length ? " (" + r.tags.join(", ") + ")" : "") + (r.body ? ": " + r.body : "")).join("\n");
        sections.push({ id: "reviews:" + curTid, label: "Your review notes", tier: 1, text: rvTxt });
      }
    }

    // Stateless browser-direct transports rebuild system each turn, so never replace Tier 0/1 with [unchanged].
    const allowDelta = !opts.forceFull && ST.cfg.transport === "local-harness";
    let used = 0;
    const out = [], items = [], nextHashes = Object.assign({}, ST.sentHashes);
    sections.forEach((sec) => {
      let excl = !!ST.excluded[sec.id], h = fnv1a(sec.text), unchanged = allowDelta && ST.sentHashes[sec.id] === h;
      let body = unchanged ? "[" + sec.label + ": unchanged since prior turn]" : sec.text, tok = excl ? 0 : estTokens(body);
      if (!excl && used + tok > budget) {
        const allow = Math.max(0, (budget - used) * 4);
        if (allow < 120) { excl = true; tok = 0; } else { body = body.slice(0, allow) + "\n...[truncated]"; tok = estTokens(body); }
      }
      if (!excl) { used += tok; out.push("## " + sec.label + "\n" + body); nextHashes[sec.id] = h; }
      items.push({ id: sec.id, label: sec.label, tier: sec.tier, tokens: tok, excluded: !!ST.excluded[sec.id], unchanged });
    });
    return { systemPrompt: SYSTEM_RULES, contextText: out.join("\n\n"), summaryPill: focus.label, items, estTokens: used, nextHashes };
  }

  // ------------------------------------------------------------------ in-browser read-only tools
  const TOOLS_SPEC = [
    { type: "function", function: { name: "search_index", description: "Search concepts, layers, files, symbols, equations in Lantern.", parameters: { type: "object", properties: { query: { type: "string" }, limit: { type: "integer" } }, required: ["query"] } } },
    { type: "function", function: { name: "get_symbol", description: "Get symbol signature, note, location, callers, callees, and equations.", parameters: { type: "object", properties: { id_or_name: { type: "string" } }, required: ["id_or_name"] } } },
    { type: "function", function: { name: "read_lines", description: "Read 1-based source code lines from a file (max 120).", parameters: { type: "object", properties: { path: { type: "string" }, start_line: { type: "integer" }, end_line: { type: "integer" } }, required: ["path", "start_line", "end_line"] } } },
    { type: "function", function: { name: "get_graph_neighbors", description: "Get callers/callees or file/concept/layer neighbors for a target.", parameters: { type: "object", properties: { target: { type: "string" } }, required: ["target"] } } },
    { type: "function", function: { name: "get_equation", description: "Get equation TeX, section, and referencing symbols.", parameters: { type: "object", properties: { label: { type: "string" } }, required: ["label"] } } }
  ];
  async function runBrowserTool(name, args) {
    args = args || {};
    const D = api.getData && api.getData(), fm = (api.getFilesMap && api.getFilesMap()) || {};
    if (!D) return { error: "No Lantern index loaded" };
    if (name === "search_index") {
      const q = String(args.query || "").toLowerCase().trim(), lim = Math.min(20, Math.max(1, +(args.limit || 10))), hits = [];
      if (!q) return { hits };
      Object.entries(D.concepts || {}).forEach(([id, c]) => { if ((c.title + " " + (c.plain || "")).toLowerCase().includes(q)) hits.push({ kind: "concept", hash: "#c/" + id, label: c.title, note: firstSentences(c.plain, 1) }); });
      Object.entries(D.layers || {}).forEach(([id, l]) => { if ((l.title + " " + (l.plain || "")).toLowerCase().includes(q)) hits.push({ kind: "layer", hash: "#l/" + id, label: l.title, note: firstSentences(l.plain, 1) }); });
      (D.files || []).forEach((f) => { if ((f.path + " " + (f.plain || "")).toLowerCase().includes(q)) hits.push({ kind: "file", hash: "#f/" + f.path, label: f.path, note: firstSentences(f.plain, 1) }); });
      Object.entries(D.symbols || {}).forEach(([id, s]) => { if ((s.q + " " + (s.p || "")).toLowerCase().includes(q)) hits.push({ kind: "symbol", hash: "#s/" + id, label: s.q, path: (D.files[s.f] || {}).path || "", line: s.l, note: firstSentences(s.p, 1) }); });
      Object.entries(D.math || {}).forEach(([lbl, e]) => { if (e && (lbl + " " + (e.section || "") + " " + (e.tex || "")).toLowerCase().includes(q)) hits.push({ kind: "equation", label: lbl, section: e.section || "" }); });
      return { hits: hits.slice(0, lim) };
    }
    if (name === "get_symbol") {
      const key = String(args.id_or_name || "").replace(/^#s\//, "").trim(), low = key.toLowerCase();
      const s = (D.symbols && D.symbols[key]) || Object.values(D.symbols || {}).find((c) => c.q === key || c.q.toLowerCase() === low || c.q.toLowerCase().endsWith("::" + low));
      if (!s) return { error: "Symbol not found: " + key };
      const mapS = (arr) => (arr || []).slice(0, 12).map((x) => { const cs = D.symbols[x[0]]; return cs ? { hash: "#s/" + cs.id, q: cs.q } : x[0]; });
      return { id: s.id, hash: "#s/" + s.id, q: s.q, sig: s.sig || "", path: (D.files[s.f] || {}).path || "", start_line: s.l, end_line: s.e, plain: s.p || "", callers: mapS(s.cr), callees: mapS(s.ce), equations: s.m || [] };
    }
    if (name === "read_lines") {
      const p = String(args.path || "").replace(/^#(?:f|code)\//, "").split(":")[0], f = await loadFile(p), fl = fileLines(f);
      if (!f || !fl) return { error: "File text unavailable: " + p };
      const a = Math.max(1, +(args.start_line || 1)), b = Math.min(fl.length, Math.min(a + 119, Math.max(a, +(args.end_line || a + 40))));
      return { path: p, start_line: a, end_line: b, total_lines: fl.length, text: fmtSlice(fl, a, b, 120).join("\n") };
    }
    if (name === "get_graph_neighbors") {
      const clean = String(args.target || "").trim().replace(/^#(?:f|s|c|l|code)\//, "").replace(/^(?:file|symbol|concept|layer):/, "").split(":")[0];
      if (fm[clean]) {
        const uses = [], used_by = [];
        (D.fdeps || []).forEach((d) => { if (d[0] === clean) uses.push({ path: d[1], includes: d[2], calls: d[3], other: d[4] }); else if (d[1] === clean) used_by.push({ path: d[0], includes: d[2], calls: d[3], other: d[4] }); });
        return { kind: "file", path: clean, uses: uses.slice(0, 20), used_by: used_by.slice(0, 20) };
      }
      if (D.symbols && D.symbols[clean]) return runBrowserTool("get_symbol", { id_or_name: clean });
      if (D.layers && D.layers[clean]) return { kind: "layer", id: clean, members: (D.layers[clean].members || []).slice(0, 25), breaks: (D.layer_breaks || []).filter((b) => b.lfrom === clean || b.lto === clean).slice(0, 15) };
      if (D.concepts && D.concepts[clean]) return { kind: "concept", id: clean, children: D.concepts[clean].children || [], members: (D.concepts[clean].members || []).slice(0, 20), flows: (D.flows || []).filter((x) => x.from === clean || x.to === clean).slice(0, 15) };
      return { error: "Target not found: " + clean };
    }
    if (name === "get_equation") {
      const lbl = String(args.label || "").replace(/^#eq\//, "").trim(), eq = D.math && D.math[lbl];
      if (!eq) return { error: "Equation not found: " + lbl };
      const syms = Object.values(D.symbols || {}).filter((s) => s.m && s.m.includes(lbl)).slice(0, 12).map((s) => ({ hash: "#s/" + s.id, q: s.q }));
      return { label: lbl, section: eq.section || "", tex_file: eq.tex_file || "", tex: eq.tex || "", symbols: syms };
    }
    return { error: "Unknown tool: " + name };
  }

  // ------------------------------------------------------------------ SSE & browser-direct runners
  async function* iterSSE(resp) {
    if (!resp.body || !resp.body.getReader || typeof TextDecoder !== "function") {
      for (const l of (await resp.text()).split(/\r?\n/)) if (l.startsWith("data:")) yield l.slice(5).trim();
      return;
    }
    const reader = resp.body.getReader(), dec = new TextDecoder("utf-8");
    let buf = "";
    while (true) {
      const step = await reader.read(); if (step.done) break;
      buf += dec.decode(step.value, { stream: true });
      let idx;
      while ((idx = buf.indexOf("\n")) >= 0) { const l = buf.slice(0, idx).replace(/\r$/, ""); buf = buf.slice(idx + 1); if (l.startsWith("data:")) yield l.slice(5).trim(); }
    }
    if (buf.startsWith("data:")) yield buf.slice(5).trim();
  }
  async function* finishText(full) {
    const ex = extractActions(full);
    for (const a of ex.actions) yield { type: "action", action: a };
    yield { type: "done", reply: ex.reply, actions: ex.actions };
  }
  function cleanHistory(hist) {
    const out = [];
    for (const m of (hist || []).slice(-8)) {
      if (!m || m.error || (m.role !== "user" && m.role !== "assistant")) continue;
      const c = String(m.content || "").trim();
      if (!c) continue;
      if (out.length && out[out.length - 1].role === m.role) out[out.length - 1] = { role: m.role, content: c };
      else out.push({ role: m.role, content: c });
    }
    if (out.length && out[out.length - 1].role === "user") out.pop();
    return out;
  }
  async function* streamOpenAICompat(url, headers, model, req) {
    const msgs = [{ role: "system", content: req.ctx.systemPrompt + "\n\n" + req.ctx.contextText },
      ...cleanHistory(req.history),
      { role: "user", content: req.prompt }];
    let full = "";
    for (let round = 0; round < 4; round++) {
      let resp;
      try { resp = await fetch(url, { method: "POST", headers: Object.assign({ "Content-Type": "application/json" }, headers), body: JSON.stringify({ model, messages: msgs, stream: true, tools: TOOLS_SPEC }), signal: req.signal }); }
      catch (e) { yield { type: "error", message: (e && e.message ? e.message : "Network error") + ((!isHttp() && url.includes("127.0.0.1")) ? " (CORS blocked on file://; set OLLAMA_ORIGINS=* or run: lantern assist --serve)" : "") }; return; }
      if (!resp.ok) { let et = ""; try { et = (await resp.text()).slice(0, 200); } catch (e) {} yield { type: "error", message: "HTTP " + resp.status + (et ? ": " + et : "") }; return; }
      let roundText = ""; const tcMap = {};
      for await (const data of iterSSE(resp)) {
        if (!data || data === "[DONE]") continue;
        let ch; try { ch = JSON.parse(data); } catch (e) { continue; }
        const d = ch.choices && ch.choices[0] && ch.choices[0].delta; if (!d) continue;
        if (d.content) { roundText += d.content; full += d.content; yield { type: "delta", text: d.content }; }
        (d.tool_calls || []).forEach((tc) => {
          const i = tc.index != null ? tc.index : 0, cur = tcMap[i] || (tcMap[i] = { id: tc.id || ("tc_" + round + "_" + i), type: "function", function: { name: "", arguments: "" } });
          if (tc.id) cur.id = tc.id;
          if (tc.function && tc.function.name) cur.function.name += tc.function.name;
          if (tc.function && tc.function.arguments) cur.function.arguments += tc.function.arguments;
        });
      }
      const calls = Object.keys(tcMap).sort((a, b) => (+a) - (+b)).map((k) => tcMap[k]);
      if (!calls.length) break;
      msgs.push({ role: "assistant", content: roundText || null, tool_calls: calls });
      for (const c of calls) {
        let parsed = {}; try { parsed = JSON.parse(c.function.arguments || "{}"); } catch (e) {}
        yield { type: "tool", name: c.function.name, status: "running", detail: c.function.arguments };
        const res = await runBrowserTool(c.function.name, parsed);
        yield { type: "tool", name: c.function.name, status: "done", detail: JSON.stringify(res).slice(0, 600) };
        msgs.push({ role: "tool", tool_call_id: c.id, content: JSON.stringify(res) });
      }
    }
    yield* finishText(full);
  }
  async function* streamAnthropic(apiKey, model, req) {
    const tools = TOOLS_SPEC.map((t) => ({ name: t.function.name, description: t.function.description, input_schema: t.function.parameters }));
    const msgs = [...cleanHistory(req.history), { role: "user", content: req.prompt }];
    const sys = req.ctx.systemPrompt + "\n\n" + req.ctx.contextText; let full = "";
    for (let round = 0; round < 4; round++) {
      let resp;
      try {
        resp = await fetch("https://api.anthropic.com/v1/messages", { method: "POST", signal: req.signal,
          headers: { "Content-Type": "application/json", "x-api-key": apiKey, "anthropic-version": "2023-06-01", "anthropic-dangerous-direct-browser-access": "true" },
          body: JSON.stringify({ model, max_tokens: 1800, system: sys, messages: msgs, tools, stream: true }) });
      } catch (e) { yield { type: "error", message: e.message || "Anthropic request failed" }; return; }
      if (!resp.ok) { yield { type: "error", message: "Anthropic HTTP " + resp.status }; return; }
      const tUses = []; let cur = null;
      for await (const data of iterSSE(resp)) {
        if (!data) continue; let ev; try { ev = JSON.parse(data); } catch (e) { continue; }
        if (ev.type === "content_block_start" && ev.content_block && ev.content_block.type === "tool_use") { cur = { type: "tool_use", id: ev.content_block.id, name: ev.content_block.name, _j: "" }; tUses.push(cur); }
        else if (ev.type === "content_block_delta" && ev.delta) {
          if (ev.delta.type === "text_delta" && ev.delta.text) { full += ev.delta.text; yield { type: "delta", text: ev.delta.text }; }
          if (ev.delta.type === "input_json_delta" && cur) cur._j += ev.delta.partial_json || "";
        } else if (ev.type === "content_block_stop") cur = null;
      }
      if (!tUses.length) break;
      const content = tUses.map((t) => { let inp = {}; try { inp = JSON.parse(t._j || "{}"); } catch (e) {} return { type: "tool_use", id: t.id, name: t.name, input: inp }; });
      msgs.push({ role: "assistant", content });
      const results = [];
      for (const tc of content) {
        yield { type: "tool", name: tc.name, status: "running", detail: JSON.stringify(tc.input) };
        const r = await runBrowserTool(tc.name, tc.input);
        yield { type: "tool", name: tc.name, status: "done", detail: JSON.stringify(r).slice(0, 600) };
        results.push({ type: "tool_result", tool_use_id: tc.id, content: JSON.stringify(r) });
      }
      msgs.push({ role: "user", content: results });
    }
    yield* finishText(full);
  }
  async function* streamGemini(apiKey, model, req) {
    const contents = [...cleanHistory(req.history).map((m) => ({ role: m.role === "assistant" ? "model" : "user", parts: [{ text: m.content }] })), { role: "user", parts: [{ text: req.prompt }] }];
    const decls = TOOLS_SPEC.map((t) => ({ name: t.function.name, description: t.function.description, parameters: t.function.parameters }));
    const url = "https://generativelanguage.googleapis.com/v1beta/models/" + encodeURIComponent(model) + ":streamGenerateContent?alt=sse&key=" + encodeURIComponent(apiKey);
    let full = "";
    for (let round = 0; round < 4; round++) {
      let resp;
      try { resp = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, signal: req.signal, body: JSON.stringify({ systemInstruction: { parts: [{ text: req.ctx.systemPrompt + "\n\n" + req.ctx.contextText }] }, contents, tools: [{ functionDeclarations: decls }] }) }); }
      catch (e) { yield { type: "error", message: e.message || "Gemini request failed" }; return; }
      if (!resp.ok) { yield { type: "error", message: "Gemini HTTP " + resp.status }; return; }
      const fnParts = [];
      for await (const data of iterSSE(resp)) {
        if (!data) continue; let ev; try { ev = JSON.parse(data); } catch (e) { continue; }
        for (const p of ((ev.candidates && ev.candidates[0] && ev.candidates[0].content && ev.candidates[0].content.parts) || [])) {
          if (p.text) { full += p.text; yield { type: "delta", text: p.text }; }
          if (p.functionCall) fnParts.push(p);
        }
      }
      if (!fnParts.length) break;
      contents.push({ role: "model", parts: fnParts });
      const fRes = [];
      for (const part of fnParts) {
        const fc = part.functionCall;
        yield { type: "tool", name: fc.name, status: "running", detail: JSON.stringify(fc.args || {}) };
        const r = await runBrowserTool(fc.name, fc.args || {});
        yield { type: "tool", name: fc.name, status: "done", detail: JSON.stringify(r).slice(0, 600) };
        fRes.push({ functionResponse: { name: fc.name, response: r } });
      }
      contents.push({ role: "user", parts: fRes });
    }
    yield* finishText(full);
  }

  // ------------------------------------------------------------------ 4 uniform LLMTransport adapters
  const TRANSPORTS = {
    "local-harness": {
      id: "local-harness", label: "Local Helper",
      async probe() {
        for (const u of [...new Set([isHttp() ? location.origin : "", ST.cfg.harnessUrl, "http://127.0.0.1:8766"].filter(Boolean))]) {
          try {
            const r = await fetchTimeout(u.replace(/\/$/, "") + "/api/health", {}, 900);
            if (r.ok) {
              const j = await r.json();
              if (j && j.ok) {
                const hName = j.harness || "Local Helper";
                const mName = j.model ? (" [" + j.model + "]") : "";
                return { detected: true, kind: "lantern", url: u.replace(/\/$/, ""), serveUrl: j.serve_url || "", label: hName + mName, harnessName: hName + mName, detectedAgents: j.detected_agents || [], note: j.requires_pair && !getHarnessToken() ? "Enter 6-char pairing code from terminal" : "Ready to connect (" + hName + mName + ")" };
              }
            }
          } catch (e) {}
        }
        try { const oc = await fetchTimeout("http://127.0.0.1:4096/global/health", {}, 700); if (oc.ok) return { detected: true, kind: "opencode", url: "http://127.0.0.1:4096", label: "OpenCode Server", harnessName: "OpenCode Server", note: "Detected OpenCode on 127.0.0.1:4096" }; } catch (e) {}
        return { detected: false, label: "Not running", note: "Run: lantern assist --db ... --serve ..." };
      },
      async *stream(req) {
        const base = ST.cfg.harnessUrl.replace(/\/$/, "");
        if (ST.cfg.harnessKind === "opencode") {
          try {
            const sj = await (await fetch(base + "/session", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}", signal: req.signal })).json();
            const mj = await (await fetch(base + "/session/" + encodeURIComponent(sj.id || sj.session_id || "") + "/message", { method: "POST", headers: { "Content-Type": "application/json" }, signal: req.signal, body: JSON.stringify({ parts: [{ type: "text", text: req.ctx.systemPrompt + "\n\n" + req.ctx.contextText + "\n\nUser: " + req.prompt }] }) })).json();
            const txt = (mj.parts || []).map((p) => p.text || "").join("") || mj.text || "";
            if (txt) yield { type: "delta", text: txt };
            yield* finishText(txt);
          } catch (e) { yield { type: "error", message: "OpenCode error: " + (e.message || e) }; }
          return;
        }
        const tok = getHarnessToken();
        if (!tok) { yield { type: "error", message: "Not paired with lantern assist. Enter your pairing code in Connect AI." }; return; }
        const state = {
          route: getRoute(), hash: api.getHash ? api.getHash() : "#", target: req.target ? req.target.tid : null,
          selection: req.selection ? { path: req.selection.path, start_line: req.selection.startLine, end_line: req.selection.endLine, text: req.selection.text } : null,
          visible_lines: api.getVisibleLines ? api.getVisibleLines() : null,
          pinned: (api.getPinned && api.getPinned() ? [api.getPinned()] : []).concat(ST.extraPins), intent: req.intent || "ask"
        };
        const excluded_ids = Object.keys(ST.excluded).filter((k) => ST.excluded[k]);
        let resp;
        try { resp = await fetch(base + "/api/chat", { method: "POST", signal: req.signal, headers: { "Content-Type": "application/json", "Authorization": "Bearer " + tok }, body: JSON.stringify({ message: req.prompt, intent: req.intent || "ask", state, events: api.getLogRecent ? api.getLogRecent() : [], sent_hashes: ST.sentHashes, excluded_ids, session_id: ST.threadId }) }); }
        catch (e) { yield { type: "error", message: "Could not reach lantern assist at " + base }; return; }
        if (!resp.ok) { yield { type: "error", message: "Helper HTTP " + resp.status + (resp.status === 401 ? " (re-pair required)" : "") }; return; }
        let acc = "", gotDone = false;
        for await (const data of iterSSE(resp)) {
          if (!data || data === "[DONE]") continue;
          let ev; try { ev = JSON.parse(data); } catch (e) { continue; }
          if (ev.type === "delta") { acc += ev.text || ""; yield ev; }
          else if (ev.type === "tool" || ev.type === "action" || ev.type === "permission" || ev.type === "context" || ev.type === "error") yield ev;
          else if (ev.type === "done") { gotDone = true; if (ev.sent_hashes) ST.sentHashes = ev.sent_hashes; yield ev; }
        }
        if (!gotDone) yield* finishText(acc);
      }
    },
    "local-llm": {
      id: "local-llm", label: "Local LLM",
      async probe() {
        const found = []; let cors = false;
        for (const ep of [{ name: "Ollama", url: "http://127.0.0.1:11434/v1" }, { name: "LM Studio", url: "http://127.0.0.1:1234/v1" }]) {
          try { const r = await fetchTimeout(ep.url + "/models", {}, 900); if (r.ok) { const j = await r.json(); found.push({ name: ep.name, url: ep.url, models: (j.data || j.models || []).map((m) => m.id || m.name).filter(Boolean) }); } }
          catch (e) { if (!isHttp() && e && e.name === "TypeError") cors = true; }
        }
        return found.length ? { detected: true, endpoints: found, label: found.map((x) => x.name + (x.models && x.models[0] ? ": " + x.models[0] : "")).join(", ") }
          : { detected: false, endpoints: [], label: "Not detected", note: cors ? "CORS blocked on file://. Set OLLAMA_ORIGINS=* or run lantern assist --serve" : "Start Ollama (:11434) or LM Studio (:1234)" };
      },
      stream(req) { return streamOpenAICompat((ST.cfg.localLlmUrl || "http://127.0.0.1:11434/v1").replace(/\/$/, "") + "/chat/completions", {}, ST.cfg.localLlmModel || "llama3.2", req); }
    },
    "openrouter": {
      id: "openrouter", label: "OpenRouter",
      async probe() { return getApiKey("openrouter") ? { detected: true, label: "Connected", note: "Model: " + (ST.cfg.openrouterModel || "openrouter/free") } : { detected: false, label: isHttp() ? "OAuth ready" : "Key paste", note: isHttp() ? "One-click OAuth PKCE" : "OAuth requires HTTP/HTTPS; paste a key or run lantern assist --serve" }; },
      stream(req) {
        const key = getApiKey("openrouter"); if (!key) return (async function* () { yield { type: "error", message: "Connect OpenRouter first." }; })();
        const hdrs = Object.assign({ "Authorization": "Bearer " + key, "X-Title": "Lantern Viewer" }, isHttp() ? { "HTTP-Referer": location.origin + location.pathname } : {});
        return streamOpenAICompat("https://openrouter.ai/api/v1/chat/completions", hdrs, ST.cfg.openrouterModel || "openrouter/free", req);
      }
    },
    "api-key": {
      id: "api-key", label: "API Key",
      async probe() { const ok = !!getApiKey(ST.cfg.apiProvider); return { detected: ok, label: ok ? ST.cfg.apiProvider : "Direct key", note: "OpenRouter, OpenAI, Anthropic, Gemini" }; },
      stream(req) {
        const p = ST.cfg.apiProvider || "openrouter", key = getApiKey(p), model = ST.cfg.apiModel || defaultModelFor(p);
        if (!key) return (async function* () { yield { type: "error", message: "Add an API key for " + p + " in Connect AI." }; })();
        if (p === "anthropic") return streamAnthropic(key, model, req);
        if (p === "gemini") return streamGemini(key, model, req);
        return streamOpenAICompat(p === "openai" ? "https://api.openai.com/v1/chat/completions" : "https://openrouter.ai/api/v1/chat/completions", Object.assign({ "Authorization": "Bearer " + key }, p === "openrouter" ? { "X-Title": "Lantern Viewer" } : {}), model, req);
      }
    }
  };

  // OAuth PKCE S256 & auto-pair helpers
  const b64url = (bytes) => btoa(String.fromCharCode(...bytes)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  function sha256Fallback(str) {
    const msg = new TextEncoder().encode(str), K = [
      0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,
      0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
      0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,
      0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
      0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,
      0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
      0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,
      0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2
    ];
    let H = [0x6a09e667,0xbb67ae85,0x3c6ef372,0xa54ff53a,0x510e527f,0x9b05688c,0x1f83d9ab,0x5be0cd19];
    const bitLen = msg.length * 8, padLen = ((msg.length + 9 + 63) >> 6) << 6;
    const buf = new Uint8Array(padLen); buf.set(msg); buf[msg.length] = 0x80;
    const dv = new DataView(buf.buffer); dv.setUint32(padLen - 4, bitLen >>> 0, false); dv.setUint32(padLen - 8, Math.floor(bitLen / 4294967296), false);
    const W = new Uint32Array(64), rotr = (x, n) => (x >>> n) | (x << (32 - n));
    for (let off = 0; off < padLen; off += 64) {
      for (let i = 0; i < 16; i++) W[i] = dv.getUint32(off + i * 4, false);
      for (let i = 16; i < 64; i++) W[i] = ((rotr(W[i-2],17)^rotr(W[i-2],19)^(W[i-2]>>>10)) + W[i-7] + (rotr(W[i-15],7)^rotr(W[i-15],18)^(W[i-15]>>>3)) + W[i-16]) >>> 0;
      let [a,b,c,d,e,f,g,h] = H;
      for (let i = 0; i < 64; i++) {
        const t1 = (h + (rotr(e,6)^rotr(e,11)^rotr(e,25)) + ((e&f)^(~e&g)) + K[i] + W[i]) >>> 0;
        const t2 = ((rotr(a,2)^rotr(a,13)^rotr(a,22)) + ((a&b)^(a&c)^(b&c))) >>> 0;
        h=g; g=f; f=e; e=(d+t1)>>>0; d=c; c=b; b=a; a=(t1+t2)>>>0;
      }
      H = [H[0]+a,H[1]+b,H[2]+c,H[3]+d,H[4]+e,H[5]+f,H[6]+g,H[7]+h].map((x) => x >>> 0);
    }
    const out = new Uint8Array(32), od = new DataView(out.buffer);
    H.forEach((x, i) => od.setUint32(i * 4, x, false));
    return out;
  }
  async function startOpenRouterOAuth() {
    if (!isHttp()) return;
    const rnd = new Uint8Array(48);
    if (window.crypto && crypto.getRandomValues) crypto.getRandomValues(rnd);
    else for (let i = 0; i < rnd.length; i++) rnd[i] = Math.floor(Math.random() * 256);
    const verifier = b64url(rnd);
    setVal("lantern.ai.or_verifier", verifier, true);
    setVal("lantern.ai.or_hash", location.hash || "", true);
    let digestBytes;
    if (window.crypto && crypto.subtle) {
      digestBytes = new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier)));
    } else {
      digestBytes = sha256Fallback(verifier);
    }
    const challenge = b64url(digestBytes);
    location.href = "https://openrouter.ai/auth?callback_url=" + encodeURIComponent(location.origin + location.pathname) + "&code_challenge=" + encodeURIComponent(challenge) + "&code_challenge_method=S256";
  }
  async function checkOpenRouterCallback() {
    if (!isHttp() || typeof URLSearchParams !== "function") return;
    const sp = new URLSearchParams(location.search || ""), code = sp.get("code"), verifier = getVal("lantern.ai.or_verifier", true);
    if (!code || !verifier) return;
    const savedHash = getVal("lantern.ai.or_hash", true) || location.hash || "";
    setVal("lantern.ai.or_verifier", "", true);
    setVal("lantern.ai.or_hash", "", true);
    try {
      const r = await fetch("https://openrouter.ai/api/v1/auth/keys", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ code, code_verifier: verifier, code_challenge_method: "S256" }) });
      if (r.ok) {
        const j = await r.json();
        if (j && j.key) {
          setApiKey("openrouter", j.key, ST.cfg.tabOnly);
          ST.cfg.transport = "openrouter";
          ST.cfg.enabled = true;
          ST.enabled = true;
          ST.oauthError = "";
          ST.agentLabel = "OpenRouter (" + (ST.cfg.openrouterModel || "openrouter/free") + ")";
          saveCfg();
          refreshConnected();
        } else {
          ST.oauthError = "OpenRouter sign-in succeeded but returned no API key.";
        }
      } else {
        ST.oauthError = "OpenRouter sign-in failed (HTTP " + r.status + "). Try again or paste a key.";
      }
    } catch (e) {
      ST.oauthError = "Could not complete OpenRouter sign-in. Try again or paste a key.";
    }
    if (window.history && history.replaceState) { sp.delete("code"); const q = sp.toString(); try { history.replaceState(null, "", location.pathname + (q ? "?" + q : "") + savedHash); } catch (e) {} }
    if (ST.oauthError) openConnectModal("openrouter");
  }
  function checkAutoPair() {
    let tok = "";
    if (window.__LANTERN_ASSIST_TOKEN__) {
      tok = String(window.__LANTERN_ASSIST_TOKEN__);
      try { delete window.__LANTERN_ASSIST_TOKEN__; } catch (e) { window.__LANTERN_ASSIST_TOKEN__ = ""; }
    }
    const h = (window.location && location.hash) || "", m = /(?:^#|[?&])assist_token=([^&]+)/.exec(h);
    if (!tok && m) { try { tok = decodeURIComponent(m[1]); } catch (e) { tok = m[1]; } }
    if (!tok) return;
    setHarnessToken(tok); ST.cfg.transport = "local-harness"; ST.cfg.harnessKind = "lantern"; ST.cfg.enabled = true; ST.enabled = true;
    if (isHttp()) ST.cfg.harnessUrl = location.origin;
    saveCfg();
    if (m) {
      const cleaned = h.replace(/([?&])assist_token=[^&]+&?/, "$1").replace(/^#assist_token=[^&]+&?/, "#").replace(/[?&]$/, "");
      const nextHash = cleaned === "#" ? "" : cleaned;
      if (window.history && history.replaceState) try { history.replaceState(null, "", (location.pathname || "") + (location.search || "") + nextHash); } catch (e) {}
      if (typeof api.go === "function") api.go(nextHash);
    }
  }
  function harnessPost(path, payload) {
    const hdrs = { "Content-Type": "application/json" }, tok = getHarnessToken();
    if (tok) hdrs["Authorization"] = "Bearer " + tok;
    return fetch(ST.cfg.harnessUrl.replace(/\/$/, "") + path, { method: "POST", headers: hdrs, body: JSON.stringify(payload) });
  }

  // ------------------------------------------------------------------ 5 spatial non-chat viewer actions
  function linkHref(el) {
    const a = el && (el.tagName === "A" || el.tagName === "a") ? el : (el && el.querySelector && el.querySelector("a"));
    if (!a) return "";
    return a.getAttribute("href") || a.getAttribute("xlink:href") || (a.getAttributeNS && a.getAttributeNS("http://www.w3.org/1999/xlink", "href")) || "";
  }
  function afterNextRoute(fn) {
    let ran = false;
    const run = () => { if (ran) return; ran = true; fn(); };
    ST.afterRoute.push(run);
    setTimeout(run, 400);
  }
  function findCodeRow(ln) {
    const v = document.getElementById("view");
    if (!v) return null;
    return v.querySelector("#L" + ln) || v.querySelector('table.code tr[data-n="' + ln + '"], .codetable tr[data-l="' + ln + '"]');
  }
  function clearAnnotations() { document.querySelectorAll("tr.ai-ann-row").forEach(rm); if (api.clearHighlights) api.clearHighlights(); }
  function applyAnnotate(act, meta) {
    const path = act.path || (meta && meta.selection && meta.selection.path) || (meta && meta.target && meta.target.path) || (api.getCodeState && api.getCodeState() && api.getCodeState().f && api.getCodeState().f.path);
    const sL = +(act.start_line || (meta && meta.selection && meta.selection.startLine) || (meta && meta.target && (meta.target.startLine || meta.target.line)) || 0), eL = +(act.end_line || (meta && meta.selection && meta.selection.endLine) || (meta && meta.target && meta.target.endLine) || sL);
    function mount() {
      if (path && sL && api.highlightLines) api.highlightLines(path, sL, eL || sL);
      const row = findCodeRow(eL || sL);
      if (!row || !row.parentNode) return showPopover(meta && meta.anchor, act.title || "Explanation", renderMd(act.text || ""), true);
      const saveB = isHarnessPaired() ? '<button type="button" class="ai-actbtn" data-ann-save="1">Save as note</button>' : "";
      const tr = mk("tr", "ai-ann-row", '<td colspan="2"><div class="ai-ann"><div class="ai-ann-head"><span class="ai-ann-title">' + esc(act.title || "AI Note") + '</span><button type="button" class="ai-icbtn" data-ann-x="1" title="Dismiss (Esc)">x</button></div><div class="ai-ann-body">' + renderMd(act.text || "") + '</div><div class="ai-ann-foot"><button type="button" class="ai-actbtn" data-ann-chat="1">Follow up in chat</button>' + saveB + "</div></div></td>");
      tr.addEventListener("click", async (e) => {
        if (e.target.closest("[data-ann-x]")) rm(tr);
        else if (e.target.closest("[data-ann-chat]")) openDrawer(true);
        else if (e.target.closest("[data-ann-save]")) {
          const b = e.target.closest("[data-ann-save]"); b.disabled = true; b.textContent = "Saving...";
          try { const r = await harnessPost("/api/save-note", { target: path ? ("region:" + path + ":" + sL + "-" + (eL || sL)) : (api.tid ? api.tid(api.getHash()) : ""), text: act.text || "", kind: "region" }); b.textContent = r.ok ? "Saved" : "Save failed"; } catch (err) { b.textContent = "Save failed"; }
        }
      });
      row.parentNode.insertBefore(tr, row.nextSibling);
      if (tr.scrollIntoView) tr.scrollIntoView({ block: "nearest" });
    }
    const cur = api.getCodeState && api.getCodeState();
    if (path && (!cur || !cur.f || cur.f.path !== path) && api.go) { afterNextRoute(mount); api.go("#code/" + path + (sL ? ":" + sL : "")); } else mount();
  }
  function clearSpotlight() {
    document.querySelectorAll(".ai-spot-dim").forEach((e) => e.classList.remove("ai-spot-dim"));
    document.querySelectorAll(".ai-spot-hit").forEach((e) => e.classList.remove("ai-spot-hit"));
    document.querySelectorAll(".ai-spot-badge").forEach(rm);
    rm(document.getElementById("ai-spot-bar")); ST.activeSpot = null;
  }
  const normKey = (s) => String(s || "").replace(/^#(?:f|c|l|s|d|code)\//, "").replace(/^(?:file|concept|layer|symbol|folder|[fd]):/, "").split(":")[0].toLowerCase();
  const normHash = (h) => { const s = String(h || "").replace(/^#/, ""); return (!s || s === "/") ? "#" : "#" + s; };
  function applyHighlight(act) {
    clearSpotlight();
    const targets = Array.isArray(act.targets) ? act.targets : []; if (!targets.length) return;
    const norm = targets.map(normKey), view = document.getElementById("view") || document; let total = 0;
    ["g.node", ".aband[data-al]", ".achip[data-au]", ".ft-file", ".tile[data-node]"].forEach((sel) => {
      const list = view.querySelectorAll(sel), hits = []; if (!list.length) return;
      list.forEach((el) => {
        const href = linkHref(el);
        const keys = [el.getAttribute("id"), el.getAttribute("data-al"), el.getAttribute("data-au"), el.getAttribute("data-node"), href, el.textContent && el.textContent.trim()].filter(Boolean).map(normKey);
        const idx = norm.findIndex((n) => keys.some((k) => k === n || (n.length > 3 && k.includes(n))));
        if (idx >= 0) hits.push({ el, idx });
      });
      if (!hits.length) return;
      list.forEach((el) => el.classList.add("ai-spot-dim"));
      hits.forEach(({ el, idx }) => {
        el.classList.remove("ai-spot-dim"); el.classList.add("ai-spot-hit");
        if (el.tagName !== "g" && el.tagName !== "G") el.appendChild(mk("span", "ai-spot-badge", String(idx + 1)));
        total++;
      });
    });
    ST.activeSpot = { caption: act.caption || "Highlighted items", count: total || targets.length, hash: normHash(api.getHash ? api.getHash() : (location.hash || "")) };
    const bar = mk("div", "ai-spot-bar", "<span>Showing: " + esc(ST.activeSpot.caption) + " (" + ST.activeSpot.count + ' items)</span><button type="button" data-sc="1">Clear</button>');
    bar.id = "ai-spot-bar"; bind(bar, "[data-sc]", "click", clearSpotlight); document.body.appendChild(bar);
  }
  function closeTour() { rm(document.getElementById("ai-tour")); ST.activeTour = null; if (api.clearHighlights) api.clearHighlights(); }
  function renderTourStep() {
    const t = ST.activeTour; if (!t || !t.steps.length) return closeTour();
    const s = t.steps[t.idx];
    let el = document.getElementById("ai-tour");
    if (!el) { el = mk("div", "ai-tour"); el.id = "ai-tour"; const main = document.getElementById("main"); if (main && main.parentNode) main.parentNode.insertBefore(el, main); else document.body.appendChild(el); }
    el.innerHTML = '<div class="ai-tour-bar"><span class="ai-tour-step">Step ' + (t.idx + 1) + " / " + t.steps.length + ':</span><span class="ai-tour-title">' + esc(s.title || t.title || s.target || "") + '</span><button type="button" class="ai-actbtn" data-tp="prev"' + (t.idx === 0 ? " disabled" : "") + '>&lt; Prev</button><button type="button" class="ai-actbtn" data-tp="next"' + (t.idx >= t.steps.length - 1 ? " disabled" : "") + '>Next &gt;</button><button type="button" class="ai-icbtn" data-tp="close" title="Close tour (Esc)">Close</button></div>' + (s.caption ? '<div class="ai-tour-cap">' + renderInline(firstSentences(s.caption, 2)) + "</div>" : "");
    bind(el, '[data-tp="prev"]', "click", () => { if (t.idx > 0) { t.idx--; renderTourStep(); } });
    bind(el, '[data-tp="next"]', "click", () => { if (t.idx < t.steps.length - 1) { t.idx++; renderTourStep(); } });
    bind(el, '[data-tp="close"]', "click", closeTour);
    const hl = () => {
      if (!s.start_line || !api.highlightLines) return;
      const m = /^#(?:code|f)\/([^:]+)/.exec(s.target || ""), p = s.path || (m && m[1]);
      if (p) api.highlightLines(p, +s.start_line, +(s.end_line || s.start_line));
    };
    const curHash = normHash(api.getHash ? api.getHash() : (location.hash || ""));
    if (s.target && api.go && normHash(s.target) !== curHash) { if (s.start_line) afterNextRoute(hl); api.go(s.target); } else hl();
  }
  function applyReplaceNote(act, meta) {
    const el = (meta && meta.target && meta.target.noteEl) || document.querySelector("#view .lede");
    if (!el) return showPopover(meta && meta.anchor, "Plain-English rewrite", renderMd(act.text || ""), true);
    const orig = el.innerHTML;
    el.classList.add("ai-repl-active"); el.innerHTML = renderInline(act.text || "");
    const bar = mk("div", "ai-repl-bar", '<button type="button" class="ai-actbtn" data-ru="1">Undo</button>' + (isHarnessPaired() ? '<button type="button" class="ai-actbtn prim" data-rs="1">Save</button>' : ""));
    bind(bar, "[data-ru]", "click", () => { el.classList.remove("ai-repl-active"); el.innerHTML = orig; });
    const sb = bind(bar, "[data-rs]", "click", async () => {
      sb.disabled = true; sb.textContent = "Saving...";
      try { const r = await harnessPost("/api/save-note", { target: act.target || (meta && meta.target && meta.target.tid) || (api.tid ? api.tid(api.getHash()) : ""), text: act.text || "" }); sb.textContent = r.ok ? "Saved" : "Failed"; } catch (e) { sb.textContent = "Failed"; }
    });
    el.appendChild(bar);
  }
  function applyActions(actions, meta) {
    (actions || []).forEach((a) => {
      if (!a || !a.type) return;
      if (a.type === "annotate") applyAnnotate(a, meta);
      else if (a.type === "highlight") applyHighlight(a);
      else if (a.type === "tour" && Array.isArray(a.steps) && a.steps.length) { ST.activeTour = { title: a.title || "Guided tour", steps: a.steps.filter(Boolean), idx: 0 }; renderTourStep(); }
      else if (a.type === "replace_note") applyReplaceNote(a, meta);
      else if (a.type === "navigate" && (a.hash || a.target) && api.go) api.go(a.hash || a.target);
    });
  }

  // ------------------------------------------------------------------ UI: entry points, popover, drawer, modal
  const ui = {};
  const clampPos = (x, y, w, h) => ({ x: Math.max(8, Math.min(x, (window.innerWidth || 1200) - w - 10)), y: Math.max(8, Math.min(y, (window.innerHeight || 800) - h - 10)) });
  const closeMenu = () => { rm(ui.menu); ui.menu = null; };
  const closeSelPill = () => { rm(ui.selPill); ui.selPill = null; };
  const closePopover = () => { rm(ui.pop); ui.pop = null; };
  function updateStatusDot() { const c = "ai-dot " + (ST.busy ? "busy" : (ST.connected ? "on" : "off")); document.querySelectorAll(".ai-dot").forEach((d) => { d.className = c; }); }
  function injectTopButton() {
    const top = document.getElementById("top") || document.getElementById("bar") || document.getElementById("tb");
    if (!top || document.getElementById("ai-btn")) return;
    const btn = mk("button", "ai-btn", '<span class="ai-dot off"></span>AI');
    btn.id = "ai-btn"; btn.type = "button"; btn.title = "Connect or open AI assistant";
    btn.addEventListener("click", () => { if (!ST.connected) openConnectModal(); else openDrawer(!ST.drawerOpen); });
    const xport = top.querySelector && top.querySelector(".xport");
    const help = document.getElementById("help-btn");
    if (xport && xport.parentNode === top) top.insertBefore(btn, xport);
    else if (help && help.parentNode === top) top.insertBefore(btn, help);
    else top.appendChild(btn);
  }
  function detectTarget(node) {
    if (!node || typeof node.closest !== "function") return null;
    const D = api.getData && api.getData(), fCur = api.getCodeState && api.getCodeState() && api.getCodeState().f;
    let el;
    if ((el = node.closest("table.code tr[data-n], .codetable tr[data-l]"))) { const ln = +(el.getAttribute("data-n") || el.getAttribute("data-l") || 0); return fCur && ln ? { kind: "line", label: fCur.path + ":" + ln, path: fCur.path, line: ln, hash: "#code/" + fCur.path + ":" + ln, tid: "file:" + fCur.path + ":" + ln, el } : null; }
    if ((el = node.closest("a[href^='#s/']"))) { const id = el.getAttribute("href").slice(3).split(/[?/]/)[0], s = D && D.symbols && D.symbols[id]; return { kind: "symbol", label: s ? s.q : "Symbol " + id, symId: id, hash: "#s/" + id, tid: api.tid ? api.tid("#s/" + id) : "symbol:" + id, el }; }
    if ((el = node.closest("[data-eq]"))) { const eq = el.getAttribute("data-eq"); return { kind: "equation", label: "Equation " + eq, eq, hash: "#eq/" + eq, tid: "eq:" + eq, el }; }
    if ((el = node.closest(".reg, .mn"))) {
      const cs = api.getCodeState && api.getCodeState(), ni = el.getAttribute("data-i"), note = cs && cs.notes && ni != null ? cs.notes[+ni] : null;
      if (note && fCur) {
        const sL = note.a || 1, eL = note.b || sL;
        return { kind: "region", label: fCur.path + ":" + sL + "-" + eL, path: fCur.path, line: sL, startLine: sL, endLine: eL, symId: note.sym || null, hash: "#code/" + fCur.path + ":" + sL, tid: note.sym && api.tid ? api.tid("#s/" + note.sym) : ("region:" + fCur.path + ":" + sL + "-" + eL), el, noteEl: el };
      }
      return { kind: "region", label: "Code note", path: fCur ? fCur.path : null, hash: api.getHash ? api.getHash() : "#", tid: api.tid ? api.tid(api.getHash()) : "", el, noteEl: el };
    }
    if ((el = node.closest(".brk"))) return { kind: "break", label: "Layer break", hash: api.getHash ? api.getHash() : "#L", tid: "layers", el };
    if ((el = node.closest(".achip[data-au]"))) {
      const raw = el.getAttribute("data-au") || "", isDir = raw.startsWith("d:"), clean = raw.replace(/^[fd]:/, ""), fm = (api.getFilesMap && api.getFilesMap()) || {};
      return { kind: "chip", label: (el.querySelector(".acn") && el.querySelector(".acn").textContent) || clean, path: (!isDir && fm[clean]) ? clean : null, hash: (isDir ? "#d/" : "#f/") + clean, tid: (isDir ? "folder:" : "file:") + clean, el };
    }
    if ((el = node.closest(".aband[data-al]"))) { const al = el.getAttribute("data-al"), ly = D && D.layers && D.layers[al]; return { kind: "layer", label: ly ? ly.title : al, layerId: al, hash: "#l/" + al, tid: "layer:" + al, el }; }
    if ((el = node.closest(".ft-file"))) { const fh = el.getAttribute("href") || "", fp = fh.replace(/^#f\//, ""); return { kind: "file", label: fp, path: fp, hash: fh, tid: "file:" + fp, el }; }
    if ((el = node.closest(".ft-dname, .ft-dir[data-rvt], a[href^='#d/']"))) {
      const dec = (s) => { try { return decodeURIComponent(s); } catch (e) { return s; } };
      const aEl = (el.tagName === "A" || el.tagName === "a") ? el : (el.querySelector && el.querySelector("a[href^='#d/']"));
      const dh = (aEl && aEl.getAttribute("href")) || "";
      const rvt = el.getAttribute("data-rvt") || "";
      const dirp = dh.startsWith("#d/") ? dec(dh.slice(3)).replace(/\/$/, "") : (rvt.startsWith("folder:") ? rvt.slice(7).replace(/\/$/, "") : "");
      const lbl = dirp ? (dirp + "/") : ((D && D.project && D.project.title) || "Root");
      return { kind: "folder", label: lbl, hash: "#d/" + dirp, tid: "folder:" + dirp, el };
    }
    if ((el = node.closest(".tile[data-node]"))) {
      const th = el.getAttribute("href") || "", mc = /^#c\/(.+)$/.exec(th), mf = /^#f\/(.+)$/.exec(th), md = /^#d\/(.*)$/.exec(th);
      const dec = (s) => { try { return decodeURIComponent(s); } catch (e) { return s; } };
      const tnEl = el.querySelector && el.querySelector(".tn");
      const rawLbl = (tnEl ? tnEl.textContent : el.textContent) || "";
      return { kind: mc ? "concept" : (md ? "folder" : "file"), label: rawLbl.trim().slice(0, 60), conceptId: mc && dec(mc[1]), path: mf && dec(mf[1]), hash: th, tid: api.tid ? api.tid(th) : th, el };
    }
    if ((el = node.closest("#view .lede"))) {
      const r = getRoute(), h = api.getHash ? api.getHash() : "#", t = api.tid ? api.tid(h) : "top";
      if (r.k === "file" || r.k === "code" || r.k === "raw") return { kind: "file", label: r.path, path: r.path, hash: "#f/" + r.path, tid: "file:" + r.path, el, noteEl: el };
      if (r.k === "concept") { const c = D && D.concepts && D.concepts[r.id]; return { kind: "concept", label: c ? c.title : r.id, conceptId: r.id, hash: "#c/" + r.id, tid: "concept:" + r.id, el, noteEl: el }; }
      if (r.k === "layer") { const l = D && D.layers && D.layers[r.id]; return { kind: "layer", label: l ? l.title : r.id, layerId: r.id, hash: "#l/" + r.id, tid: "layer:" + r.id, el, noteEl: el }; }
      if (r.k === "symbol") { const s = D && D.symbols && D.symbols[r.id]; return { kind: "symbol", label: s ? s.q : "Symbol " + r.id, symId: r.id, hash: "#s/" + r.id, tid: t, el, noteEl: el }; }
      return { kind: "note", label: (D && D.project && D.project.title) || "Summary", hash: h, tid: t, el, noteEl: el };
    }
    if ((el = node.closest(".cfg-node[data-a]"))) {
      const f = api.getCodeState && api.getCodeState() && api.getCodeState().f;
      const a = +el.getAttribute("data-a") || 0, b = +(el.getAttribute("data-note-b") || el.getAttribute("data-b")) || a;
      if (f && a) {
        const t = b > a ? ("region:" + f.path + ":" + a + "-" + b) : ("file:" + f.path + ":" + a);
        const lbl = f.path.split("/").pop() + " L" + a + (b > a ? "-" + b : "");
        return { kind: "line", label: lbl, path: f.path, line: a, startLine: a, endLine: b, hash: "#code/" + f.path + ":" + a, tid: t, el };
      }
    }
    if ((el = node.closest("g.node[id], g.node"))) {
      if (el.classList && (el.classList.contains("esc") || el.classList.contains("more"))) return null;
      const gh = linkHref(el), mc = /^#c\/(.+)$/.exec(gh), mf = /^#f\/(.+)$/.exec(gh), ml = /^#l\/(.+)$/.exec(gh), md = /^#d\/(.*)$/.exec(gh);
      const dec = (s) => { try { return decodeURIComponent(s); } catch (e) { return s; } };
      const cid = mc ? dec(mc[1]) : null, fpath = mf ? dec(mf[1]) : null, lid = ml ? dec(ml[1]) : null, dirp = md ? dec(md[1]) : null;
      const d = api.getData && api.getData();
      const nice = (cid && d && d.concepts && d.concepts[cid] && d.concepts[cid].title)
        || (lid && d && d.layers && d.layers[lid] && d.layers[lid].title)
        || (fpath && fpath.split("/").pop())
        || (dirp != null ? (dirp ? dirp + "/" : ((d && d.project && d.project.title) || "Root")) : null);
      const lbl = nice || (el.textContent || "").replace(/\s+/g, " ").trim().slice(0, 50) || el.getAttribute("id") || "Node";
      return { kind: cid ? "concept" : (lid ? "layer" : (dirp != null ? "folder" : "node")), label: lbl, conceptId: cid, path: fpath, layerId: lid, hash: gh || "#", tid: api.tid ? api.tid(gh) : lbl, el };
    }
    if ((el = node.closest("[data-rvt]"))) {
      const rvt = el.getAttribute("data-rvt") || "";
      if (rvt.startsWith("file:")) {
        const fp = rvt.slice(5).split(":")[0];
        return { kind: "file", label: fp, path: fp, hash: "#f/" + fp, tid: rvt, el };
      }
      if (rvt.startsWith("folder:")) {
        const dp = rvt.slice(7).replace(/\/$/, "");
        return { kind: "folder", label: dp ? (dp + "/") : ((D && D.project && D.project.title) || "Root"), hash: "#d/" + dp, tid: "folder:" + dp, el };
      }
      if (rvt.startsWith("concept:")) {
        const cid = rvt.slice(8), c = D && D.concepts && D.concepts[cid];
        return { kind: "concept", label: c ? c.title : cid, conceptId: cid, hash: "#c/" + cid, tid: rvt, el };
      }
      if (rvt.startsWith("layer:")) {
        const lid = rvt.slice(6), l = D && D.layers && D.layers[lid];
        return { kind: "layer", label: l ? l.title : lid, layerId: lid, hash: "#l/" + lid, tid: rvt, el };
      }
      if (rvt.startsWith("doc:")) {
        const docp = rvt.slice(4);
        return { kind: "doc", label: docp, hash: "#doc/" + docp, tid: rvt, el };
      }
    }
    return null;
  }
  function showContextMenu(x, y, tgt) {
    closeMenu();
    if (typeof api.closeReviewPopover === "function") api.closeReviewPopover();
    ST.lastTarget = tgt;
    const hasRev = !!(tgt && tgt.tid && typeof api.openReviewPopover === "function");
    const isRev = hasRev && typeof api.getReviews === "function" && (api.getReviews(tgt.tid) || []).some((r) => r.status === "reviewed");
    const revHtml = hasRev ? ('<button type="button" data-act="rev-note">Add / edit review note...</button><button type="button" data-act="rev-toggle">' + (isRev ? "Unmark reviewed" : "Mark reviewed") + "</button>") : "";
    const m = mk("div", "ai-menu", '<div class="ai-menu-head">' + esc(tgt.label) + '</div>' + revHtml + '<button type="button" data-act="explain">Explain here</button><button type="button" data-act="trace">Trace connections</button><button type="button" data-act="plain">Rewrite in plain English</button><button type="button" data-act="ask">Ask assistant...</button><div class="ai-menu-foot">Shift+Right-click for browser menu</div>');
    m.setAttribute("role", "menu");
    const pos = clampPos(x, y, 220, hasRev ? 245 : 185); m.style.left = pos.x + "px"; m.style.top = pos.y + "px";
    m.addEventListener("click", (e) => {
      const b = e.target.closest("button[data-act]"); if (!b) return;
      e.preventDefault();
      e.stopPropagation();
      const act = b.getAttribute("data-act"); closeMenu();
      const la = (tgt && tgt.path && (tgt.startLine || tgt.line) && typeof api.makeLineAnchor === "function")
        ? api.makeLineAnchor(tgt.path, tgt.startLine || tgt.line, tgt.endLine || tgt.line) : null;
      if (act === "rev-toggle" && typeof api.toggleReviewed === "function") return api.toggleReviewed(tgt.tid, la);
      if (act === "rev-note" && typeof api.openReviewPopover === "function") return api.openReviewPopover(tgt.tid, tgt.label, pos, la);
      if (act === "ask") return showAskPopover(pos, tgt, null);
      const prompts = { explain: "Explain this clearly in context and emit an annotate action if viewing code.", trace: "Trace what uses this and what it depends on; emit a highlight or tour action.", plain: "Rewrite the explanation for this item in clear, direct plain English and emit a replace_note action." };
      runQuery({ prompt: prompts[act], intent: act, target: tgt, anchor: pos, inline: false });
    });
    document.body.appendChild(m); ui.menu = m;
    const vw = window.innerWidth || 1200, vh = window.innerHeight || 800;
    const mw = m.offsetWidth || 220, mh = m.offsetHeight || (hasRev ? 245 : 185);
    const left = Math.max(8, Math.min(x, vw - mw - 8));
    let top = y;
    if (top + mh > vh - 8) top = y - mh;
    top = Math.max(8, Math.min(top, vh - mh - 8));
    m.style.left = left + "px"; m.style.top = top + "px";
    pos.x = left; pos.y = top;
  }
  function showSelPill(rect, sel, mousePt) {
    closeSelPill(); ST.lastSelection = sel;
    const p = mk("div", "ai-selpill", '<button type="button" data-sp="explain">Explain</button><span class="ai-sep"></span><button type="button" data-sp="ask">Ask</button><span class="ai-sep"></span><button type="button" data-sp="note">Note</button>');
    const mx = (mousePt && mousePt.x > 0) ? mousePt.x : (rect.left + Math.min(rect.width / 2, 120));
    const my = (mousePt && mousePt.y > 0) ? mousePt.y : rect.top;
    const pos = clampPos(mx - 82, my - 42, 168, 32);
    p.style.left = pos.x + "px"; p.style.top = pos.y + "px";
    p.addEventListener("mousedown", (e) => e.preventDefault());
    p.addEventListener("click", (e) => {
      const b = e.target.closest("button[data-sp]"); if (!b) return;
      e.preventDefault();
      e.stopPropagation();
      const act = b.getAttribute("data-sp"); closeSelPill();
      const anchor = { x: Math.max(12, mx - 40), y: my + 12 };
      if (act === "note" && typeof api.openReviewPopover === "function") {
        const tid = "region:" + sel.path + ":" + sel.startLine + "-" + sel.endLine;
        const la = typeof api.makeLineAnchor === "function" ? api.makeLineAnchor(sel.path, sel.startLine, sel.endLine) : null;
        return api.openReviewPopover(tid, sel.path + ":" + sel.startLine + "-" + sel.endLine, anchor, la);
      }
      if (act === "ask") showAskPopover(anchor, null, sel);
      else runQuery({ prompt: "Explain these selected lines clearly and concisely; also emit an annotate action on lines " + sel.startLine + "-" + sel.endLine + ".", intent: "explain", selection: sel, anchor, inline: false });
    });
    document.body.appendChild(p); ui.selPill = p;
  }
  function resolvePinTarget(raw) {
    const v = String(raw || "").trim();
    if (!v) return null;
    const D = api.getData && api.getData(), fm = (api.getFilesMap && api.getFilesMap()) || {};
    if (!D) return null;
    const cleanHash = v.replace(/^#/, "");
    if (v.startsWith("file:") || cleanHash.startsWith("f/") || cleanHash.startsWith("code/")) {
      const p = v.startsWith("file:") ? v.slice(5).split(":")[0] : cleanHash.replace(/^(?:f|code)\//, "").split(":")[0];
      return fm[p] ? ("file:" + p) : null;
    }
    if (v.startsWith("concept:") || cleanHash.startsWith("c/")) {
      const id = v.startsWith("concept:") ? v.slice(8) : cleanHash.slice(2);
      return (D.concepts && D.concepts[id]) ? ("concept:" + id) : null;
    }
    if (v.startsWith("layer:") || cleanHash.startsWith("l/")) {
      const id = v.startsWith("layer:") ? v.slice(6) : cleanHash.slice(2);
      return (D.layers && D.layers[id]) ? ("layer:" + id) : null;
    }
    if (v.startsWith("symbol:") || cleanHash.startsWith("s/")) {
      const rawS = v.startsWith("symbol:") ? v.slice(7) : cleanHash.slice(2);
      if (D.symbols && D.symbols[rawS]) {
        const s = D.symbols[rawS], f = D.files && D.files[s.f];
        return "symbol:" + s.q + (f ? "@" + f.path : "");
      }
      const [q, fp] = rawS.split("@");
      const s = Object.values(D.symbols || {}).find((x) => x.q === q && (!fp || (D.files[x.f] && D.files[x.f].path === fp)));
      if (s) {
        const f = D.files && D.files[s.f];
        return "symbol:" + s.q + (f ? "@" + f.path : "");
      }
      return null;
    }
    if (fm[v]) return "file:" + v;
    if (D.concepts && D.concepts[v]) return "concept:" + v;
    if (D.layers && D.layers[v]) return "layer:" + v;
    return null;
  }
  function mountCtxBar(container, opts) {
    if (!container) return;
    const srv = ST.cfg.transport === "local-harness" && ST.serverCtx && !(opts && (opts.target || opts.selection));
    const pack = srv ? { summaryPill: ST.serverCtx.summaryPill, estTokens: ST.serverCtx.estTokens, items: (ST.serverCtx.items || []).map((it) => Object.assign({ excluded: !!ST.excluded[it.id] }, it)) } : buildContextPack(Object.assign({ forceFull: true }, opts || {}));
    container.innerHTML = '<button type="button" class="ai-ctxpill" data-ctxbtn="1"><span class="ai-ctxpill-lbl">Context: ' + esc(pack.summaryPill) + '</span><span class="ai-ctxpill-tok">~' + pack.estTokens + ' tok</span></button><div class="ai-ctxlist" data-ctxlist="1"' + (ST.ctxExpanded ? "" : " hidden") + "></div>";
    bind(container, "[data-ctxbtn]", "click", () => { ST.ctxExpanded = !ST.ctxExpanded; mountCtxBar(container, opts); });
    if (!ST.ctxExpanded) return;
    const list = container.querySelector("[data-ctxlist]");
    list.innerHTML = pack.items.map((it) => '<div class="ai-ctxitem"><input type="checkbox" data-cid="' + esc(it.id) + '"' + (it.excluded ? "" : " checked") + '><label title="' + esc(it.label) + '">' + esc(it.label) + '</label><span class="ai-ctok">' + it.tokens + "t</span></div>").join("") + '<div class="ai-ctxpin"><input type="text" placeholder="Pin target (e.g. file:src/a.py)" aria-label="Pin context target" data-pininp="1"><button type="button" class="ai-actbtn" data-pinadd="1">Pin</button></div><p class="ai-hint warn" data-pinerr="1" hidden></p>';
    list.querySelectorAll("input[data-cid]").forEach((cb) => cb.addEventListener("change", () => { ST.excluded[cb.getAttribute("data-cid")] = !cb.checked; ST.serverCtx = null; mountCtxBar(container, opts); }));
    function handlePinAdd() {
      const inp = list.querySelector("[data-pininp]");
      const err = list.querySelector("[data-pinerr]");
      const raw = inp ? inp.value.trim() : "";
      if (!raw) {
        if (err) { err.textContent = "Enter a target to pin (e.g. file:path, concept:id, layer:id, or symbol:id)."; err.hidden = false; }
        return;
      }
      const resolved = resolvePinTarget(raw);
      if (!resolved) {
        if (err) { err.textContent = 'Target "' + raw + '" was not found in files, concepts, layers, or symbols.'; err.hidden = false; }
        return;
      }
      if (ST.extraPins.includes(resolved)) {
        if (err) { err.textContent = 'Target "' + resolved + '" is already pinned.'; err.hidden = false; }
        return;
      }
      if (err) err.hidden = true;
      ST.extraPins.push(resolved);
      ST.serverCtx = null;
      mountCtxBar(container, opts);
    }
    bind(list, "[data-pinadd]", "click", handlePinAdd);
    bind(list, "[data-pininp]", "keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); handlePinAdd(); } });
  }
  function makeDraggable(pop) {
    const head = pop && pop.querySelector(".ai-pop-head");
    if (!head || typeof window.addEventListener !== "function") return;
    head.addEventListener("mousedown", (e) => {
      if (e.button !== 0 || (e.target && e.target.closest && e.target.closest("button, input, a"))) return;
      e.preventDefault();
      const rect = pop.getBoundingClientRect(), ox = e.clientX - rect.left, oy = e.clientY - rect.top;
      const onMove = (ev) => {
        const w = pop.offsetWidth || 380, h = pop.offsetHeight || 180;
        const pos = clampPos(ev.clientX - ox, ev.clientY - oy, w, h);
        pop.style.left = pos.x + "px"; pop.style.top = pos.y + "px";
      };
      const onUp = () => { window.removeEventListener("mousemove", onMove); window.removeEventListener("mouseup", onUp); };
      window.addEventListener("mousemove", onMove); window.addEventListener("mouseup", onUp);
    });
  }
  function summarizeActionsHtml(actions, hasText) {
    const parts = [];
    (actions || []).forEach((a) => {
      if (a.type === "highlight") {
        const links = (a.targets || []).map((t) => {
          const s = String(t || "").trim();
          const h = s.charAt(0) === "#" ? s : ("#f/" + s);
          return '<li><a class="ai-link" href="' + esc(safeHashHref(h)) + '">' + esc(t) + "</a></li>";
        }).join("");
        parts.push("<p><b>" + esc(a.caption || "Highlighted connections") + "</b></p>" + (links ? "<ul>" + links + "</ul>" : ""));
      } else if (a.type === "tour" && Array.isArray(a.steps) && a.steps.length) {
        const items = a.steps.map((s, i) => '<li><a class="ai-link" href="' + esc(safeHashHref(s.target)) + '"><b>' + esc(s.title || ("Step " + (i + 1))) + "</b></a>" + (s.caption ? ": " + esc(s.caption) : "") + "</li>").join("");
        parts.push("<p><b>" + esc(a.title || "Guided tour") + "</b></p><ol>" + items + "</ol>");
      } else if (a.type === "annotate" && !hasText) {
        parts.push("<p><b>" + esc(a.title || "Explanation") + "</b></p>" + renderMd(a.text || ""));
      } else if (a.type === "navigate" && (a.hash || a.target)) {
        const h = safeHashHref(a.hash || a.target);
        parts.push('<p>Navigated to <a class="ai-link" href="' + esc(h) + '">' + esc(h) + "</a>.</p>");
      }
    });
    return parts.join("");
  }
  function showAskPopover(anchor, tgt, sel) {
    if (!ST.connected) return openConnectModal();
    closePopover();
    const label = sel ? (sel.path + ":" + sel.startLine + "-" + sel.endLine) : (tgt ? tgt.label : "Current view");
    const pop = mk("div", "ai-pop", '<div class="ai-pop-head" title="Drag to move"><span class="ai-pop-title">Ask about ' + esc(label) + '</span><button type="button" class="ai-icbtn" data-px="1">x</button></div><div class="ai-ctxbar" data-pctx="1"></div><form class="ai-pop-form"><input type="text" placeholder="Ask a question..." aria-label="Ask assistant"><button type="submit" class="ai-actbtn prim">Ask</button></form>');
    const pos = clampPos((anchor && anchor.x) || 140, (anchor && anchor.y) || 120, 440, 180);
    pop.style.left = pos.x + "px"; pop.style.top = pos.y + "px";
    mountCtxBar(pop.querySelector("[data-pctx]"), { target: tgt, selection: sel });
    makeDraggable(pop);
    bind(pop, "[data-px]", "click", closePopover);
    bind(pop, "form", "submit", (e) => {
      e.preventDefault();
      const qInp = pop.querySelector(".ai-pop-form input");
      const q = qInp ? qInp.value.trim() : "";
      if (q) {
        closePopover();
        runQuery({ prompt: q, intent: "ask", target: tgt, selection: sel, anchor: pos, inline: false });
      }
    });
    document.body.appendChild(pop); ui.pop = pop;
    const clamped = clampPos(pos.x, pos.y, pop.offsetWidth || 440, pop.offsetHeight || 180);
    pop.style.left = clamped.x + "px"; pop.style.top = clamped.y + "px";
    const inp = pop.querySelector(".ai-pop-form input"); if (inp) inp.focus();
  }
  function showPopover(anchor, title, bodyHtml, showCont) {
    closePopover();
    const pop = mk("div", "ai-pop", '<div class="ai-pop-head" title="Drag to move"><span class="ai-pop-title">' + esc(title || "Assistant") + '</span><button type="button" class="ai-icbtn" data-px="1">x</button></div><div class="ai-pop-body">' + (bodyHtml || '<span class="muted">Thinking...</span>') + "</div>" + (showCont ? '<div class="ai-pop-foot"><span class="muted">Drag header to move &middot; Esc to close</span><button type="button" class="ai-actbtn" data-pc="1">Open in chat</button></div>' : ""));
    const pos = clampPos((anchor && anchor.x) || 140, (anchor && anchor.y) || 120, 440, 260);
    pop.style.left = pos.x + "px"; pop.style.top = pos.y + "px";
    makeDraggable(pop);
    bind(pop, "[data-px]", "click", closePopover);
    bind(pop, "[data-pc]", "click", () => { closePopover(); openDrawer(true); });
    document.body.appendChild(pop); ui.pop = pop; return pop;
  }
  function ensureDrawer() {
    if (ui.drawer) return ui.drawer;
    const d = mk("aside", "ai-drawer", '<div class="ai-dhead"><span class="ai-dhead-title"><span class="ai-dot off"></span>Assistant</span><span class="ai-dhead-sub" data-dsub="1"></span><button type="button" class="ai-icbtn" data-dnew="1" title="New thread">New</button><button type="button" class="ai-icbtn" data-dcfg="1" title="AI provider settings &amp; OpenRouter sign-in">Settings</button><button type="button" class="ai-icbtn" data-dx="1" title="Close">x</button></div><div class="ai-ctxbar" data-dctx="1"></div><div class="ai-feed" data-feed="1"></div><form class="ai-comp" data-comp="1"><textarea placeholder="Ask about this view, trace a path, or request a guided tour..." rows="2"></textarea><div class="ai-comp-row"><span class="ai-comp-hint">Enter to send, Shift+Enter for newline</span><div class="ai-row"><button type="button" class="ai-actbtn warn" data-stop="1" hidden>Stop</button><button type="submit" class="ai-actbtn prim" data-send="1">Send</button></div></div></form>');
    d.id = "ai-drawer"; d.hidden = true; d.setAttribute("aria-label", "AI Assistant");
    bind(d, "[data-dx]", "click", () => openDrawer(false));
    bind(d, "[data-dcfg]", "click", openConnectModal);
    bind(d, "[data-dnew]", "click", () => { ST.history = []; ST.sentHashes = {}; ST.serverCtx = null; ST.threadId = "t-" + Date.now().toString(36); renderFeed(); refreshContextPill(); });
    bind(d, "[data-stop]", "click", () => { if (ST.abortCtrl) ST.abortCtrl.abort(); });
    const ta = bind(d, "textarea", "keydown", (e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); d.querySelector("[data-comp]").dispatchEvent(new Event("submit")); } });
    bind(d, "[data-comp]", "submit", (e) => { e.preventDefault(); const q = ta.value.trim(); if (q && !ST.busy) { ta.value = ""; runQuery({ prompt: q, intent: "ask", inline: false }); } });
    document.body.appendChild(d); ui.drawer = d; updateStatusDot(); return d;
  }
  function openDrawer(open) {
    const d = ensureDrawer(); ST.drawerOpen = !!open; d.hidden = !ST.drawerOpen;
    if (document.body && document.body.classList) document.body.classList.toggle("ai-drawer-open", ST.drawerOpen);
    if (ST.drawerOpen) { const sub = d.querySelector("[data-dsub]"); if (sub) sub.textContent = currentAgentName(); refreshContextPill(); renderFeed(); }
  }
  function refreshContextPill() { if (ui.drawer) mountCtxBar(ui.drawer.querySelector("[data-dctx]"), { selection: ST.lastSelection }); }
  function renderFeed() {
    if (!ui.drawer) return;
    const feed = ui.drawer.querySelector("[data-feed]");
    if (!ST.history.length) { feed.innerHTML = '<div class="ai-empty">Right-click any code line, symbol, diagram node, or layer band, or ask below.</div>'; return; }
    feed.innerHTML = "";
    ST.history.forEach((m) => {
      const el = mk("div", "ai-msg " + (m.role === "user" ? "user" : (m.error ? "err" : "asst")));
      if (m.tools && m.tools.length) {
        const tw = mk("div", "ai-tools");
        m.tools.forEach((t) => tw.appendChild(mk("details", "ai-tool", "<summary><span>" + esc(t.name) + '</span><span class="ai-badge' + (t.status === "done" ? " ok" : "") + '">' + esc(t.status) + '</span></summary><div class="ai-tool-body">' + esc(t.detail || "") + "</div>")));
        el.appendChild(tw);
      }
      (m.perms || []).forEach((p) => {
        const card = mk("div", "ai-perm", '<div class="ai-perm-t">' + esc(p.title || "Permission requested") + "</div>" + (p.detail ? '<div class="ai-perm-d">' + esc(p.detail) + "</div>" : "") + '<div class="ai-perm-btns">' + (p.resolved ? '<span class="ai-badge ok">' + esc(p.resolved) + "</span>" : '<button type="button" class="ai-actbtn prim" data-pa="1">Allow once</button><button type="button" class="ai-actbtn warn" data-pd="1">Deny</button>') + "</div>");
        bind(card, "[data-pa]", "click", () => resolvePerm(p, true));
        bind(card, "[data-pd]", "click", () => resolvePerm(p, false));
        el.appendChild(card);
      });
      const isAuthErr = m.error && /(?:401|403|api key|openrouter|unauthorized|not paired|connect)/i.test(m.content || "");
      el.appendChild(mk("div", "ai-bubble", m.role === "user" || m.error ? (esc(m.content) + (isAuthErr ? '<div class="ai-row" style="margin-top:6px"><button type="button" class="ai-actbtn" data-open-cfg="1">Open AI Settings</button></div>' : "")) : (renderMd(m.content) || '<span class="muted">...</span>')));
      feed.appendChild(el);
    });
    feed.scrollTop = feed.scrollHeight;
  }
  async function resolvePerm(perm, allow) { perm.resolved = allow ? "Allowed" : "Denied"; renderFeed(); try { await harnessPost("/api/approve", { id: perm.id, allow: !!allow }); } catch (e) {} }

  // ------------------------------------------------------------------ query execution loop
  async function runQuery(opts) {
    if (!ST.connected) return openConnectModal();
    if (ST.busy && ST.abortCtrl) ST.abortCtrl.abort();
    const tr = TRANSPORTS[ST.cfg.transport]; if (!tr) return openConnectModal();
    const D = api.getData && api.getData(), r0 = getRoute();
    const symObj = D && D.symbols && D.symbols[(opts.target && opts.target.symId) || (r0.k === "symbol" ? r0.id : "")];
    const needPath = (opts.selection && opts.selection.path) || (opts.target && opts.target.path) || (symObj && D.files && D.files[symObj.f] && D.files[symObj.f].path) || ((r0.k === "file" || r0.k === "code" || r0.k === "raw") ? r0.path : null);
    if (needPath) await loadFile(needPath);
    const ctx = buildContextPack({ intent: opts.intent, target: opts.target, selection: opts.selection });
    const asstMsg = { role: "assistant", content: "", tools: [], perms: [], error: false };
    ST.history.push({ role: "user", content: opts.prompt }, asstMsg);
    ST.busy = true; ST.abortCtrl = typeof AbortController === "function" ? new AbortController() : null; updateStatusDot();
    const pop = opts.inline ? showPopover(opts.anchor, opts.selection ? opts.selection.path : (opts.target ? opts.target.label : "Assistant"), '<span class="muted">Thinking...</span>', true) : null;
    if (!opts.inline || !pop) openDrawer(true);
    if (ui.drawer) { ui.drawer.querySelector("[data-stop]").hidden = false; ui.drawer.querySelector("[data-send]").disabled = true; renderFeed(); }
    let actions = [], hadErr = false;
    try {
      for await (const ev of tr.stream({ prompt: opts.prompt, intent: opts.intent || "ask", ctx, target: opts.target, selection: opts.selection, history: ST.history.slice(0, -2), signal: ST.abortCtrl ? ST.abortCtrl.signal : undefined })) {
        if (!ev) continue;
        if (ev.type === "delta") {
          asstMsg.content += ev.text || "";
          if (pop) pop.querySelector(".ai-pop-body").innerHTML = renderMd(extractActions(asstMsg.content).reply) || '<span class="muted">Working...</span>';
          if (ST.drawerOpen) renderFeed();
        } else if (ev.type === "tool") {
          const ex = asstMsg.tools.find((t) => t.name === ev.name && t.status === "running");
          if (ex) { ex.status = ev.status || "done"; ex.detail = ev.detail || ex.detail; } else asstMsg.tools.push({ name: ev.name, status: ev.status || "running", detail: ev.detail || "" });
          if (ST.drawerOpen) renderFeed();
        } else if (ev.type === "permission") {
          asstMsg.perms.push({ id: ev.id, title: ev.title, detail: ev.detail, resolved: "" });
          if (!ST.drawerOpen) openDrawer(true); renderFeed();
        } else if (ev.type === "context") {
          ST.serverCtx = { summaryPill: ev.summary_pill || ctx.summaryPill, items: ev.items || [], estTokens: ev.est_tokens || 0 };
          if (ST.drawerOpen) refreshContextPill();
        } else if (ev.type === "action") {
          if (Array.isArray(ev.actions)) ev.actions.forEach((a) => { if (a && VALID_ACTS[a.type]) actions.push(a); });
          else if (ev.action && VALID_ACTS[ev.action.type]) actions.push(ev.action);
        } else if (ev.type === "error") {
          hadErr = true; asstMsg.error = true; asstMsg.content = ev.message || "Request failed";
          const authBtn = /(?:401|403|api key|openrouter|unauthorized|not paired|connect)/i.test(asstMsg.content) ? '<div class="ai-row" style="margin-top:6px"><button type="button" class="ai-actbtn" data-open-cfg="1">Open AI Settings</button></div>' : "";
          if (pop) pop.querySelector(".ai-pop-body").innerHTML = '<p class="ai-hint warn">' + esc(asstMsg.content) + "</p>" + authBtn;
          if (ST.drawerOpen) renderFeed();
        } else if (ev.type === "done") {
          const txt = ev.reply != null ? ev.reply : ev.text;
          if (txt != null) asstMsg.content = txt;
          if (Array.isArray(ev.actions) && !actions.length) actions = ev.actions;
        }
      }
      if (!hadErr) {
        const ex = extractActions(asstMsg.content); asstMsg.content = ex.reply;
        if (!actions.length && ex.actions.length) actions = ex.actions;
        if (ST.cfg.transport === "local-harness") ST.sentHashes = ctx.nextHashes;
        if (actions.length) {
          applyActions(actions, { target: opts.target, selection: opts.selection, anchor: opts.anchor });
          const onlyReplace = actions.every((a) => a.type === "replace_note");
          if (pop && onlyReplace && !asstMsg.content) closePopover();
          else if (pop) {
            const parts = [];
            if (asstMsg.content) parts.push(renderMd(asstMsg.content));
            const sum = summarizeActionsHtml(actions, !!asstMsg.content);
            if (sum) parts.push(sum);
            pop.querySelector(".ai-pop-body").innerHTML = parts.join("") || '<span class="muted">Done.</span>';
          }
        } else if (pop) pop.querySelector(".ai-pop-body").innerHTML = renderMd(asstMsg.content) || '<span class="muted">Done.</span>';
      }
    } catch (e) {
      if (!e || e.name !== "AbortError") { asstMsg.error = true; asstMsg.content = (e && e.message) || "Stream interrupted"; if (pop) pop.querySelector(".ai-pop-body").innerHTML = '<p class="ai-hint warn">' + esc(asstMsg.content) + "</p>"; }
    } finally {
      ST.busy = false; ST.abortCtrl = null; updateStatusDot();
      if (ui.drawer) { ui.drawer.querySelector("[data-stop]").hidden = true; ui.drawer.querySelector("[data-send]").disabled = false; renderFeed(); }
    }
  }

  // ------------------------------------------------------------------ Connect AI modal
  const closeConnectModal = () => { if (ui.modal) ui.modal.hidden = true; };
  function openRouterAuthHtml(hasOr) {
    if (isHttp()) {
      return '<div class="ai-row"><button type="button" class="ai-actbtn prim" data-oroauth="1">' + (hasOr ? "Sign in again with OpenRouter" : "Sign in with OpenRouter") + '</button><a class="ai-actbtn" href="https://openrouter.ai/settings/keys" target="_blank" rel="noopener noreferrer">OpenRouter keys &nearr;</a></div>';
    }
    return '<div class="ai-row"><a class="ai-actbtn prim" href="https://openrouter.ai/settings/keys" target="_blank" rel="noopener noreferrer">' + (hasOr ? "Sign in to OpenRouter (manage keys) &nearr;" : "Sign in to OpenRouter &amp; get key &nearr;") + '</a></div>' +
      '<p class="ai-hint">One-click OAuth redirect requires HTTP/HTTPS (run <code>lantern open --assist</code> or <code>lantern assist --serve</code>). On <code>file://</code>, sign in above to copy a key and paste it below; it will be remembered in this browser.</p>';
  }
  function keyScopeHintHtml(scope) {
    if (scope === "browser") return '<p class="ai-hint">Status: <span class="ai-badge ok">Key saved in this browser</span></p>';
    if (scope === "tab") return '<p class="ai-hint">Status: <span class="ai-badge">Key saved for this tab only</span> (check below &amp; click Connect to remember across sessions)</p>';
    return "";
  }
  function openConnectModal(initialTab) {
    if (!ui.modal) {
      const bg = mk("div", "ai-modal-bg", '<div class="ai-modal" role="dialog" aria-modal="true" aria-label="Connect AI"><div class="ai-mhead"><h2>AI Assistant Settings</h2><button type="button" class="ai-icbtn" data-mx="1">x</button></div><div class="ai-tabs" data-mtabs="1"></div><div class="ai-mbody" data-mbody="1"></div></div>');
      bg.id = "ai-modal-bg"; bg.addEventListener("click", (e) => { if (e.target === bg || e.target.closest("[data-mx]")) closeConnectModal(); });
      document.body.appendChild(bg); ui.modal = bg;
    }
    ui.modal.hidden = false;
    let tab = (typeof initialTab === "string" && TRANSPORTS[initialTab]) ? initialTab : (ST.cfg.transport || "local-harness");
    let dirty = false;
    const probes = { "local-harness": { label: "Probing..." }, "local-llm": { label: "Probing..." }, "openrouter": { label: "..." }, "api-key": { label: "..." } };
    function drawTabs() {
      const tabs = ui.modal.querySelector("[data-mtabs]");
      tabs.innerHTML = ["local-harness", "local-llm", "openrouter", "api-key"].map((id) => {
        const pinfo = probes[id] || {};
        const badgeTxt = pinfo.detected ? (pinfo.harnessName || pinfo.label || "Detected") : (pinfo.label || "");
        return '<button type="button" class="ai-tab' + (tab === id ? " on" : "") + '" data-tid="' + id + '"><strong>' + esc(TRANSPORTS[id].label) + '</strong><span class="ai-badge' + (pinfo.detected ? " ok" : "") + '">' + esc(badgeTxt) + "</span></button>";
      }).join("");
      tabs.querySelectorAll("[data-tid]").forEach((b) => b.addEventListener("click", () => { tab = b.getAttribute("data-tid"); dirty = false; drawTabs(); drawBody(); }));
    }
    function drawBody() {
      const body = ui.modal.querySelector("[data-mbody]"), pr = probes[tab] || {};
      if (tab === "local-harness") {
        const paired = !!getHarnessToken();
        const activeName = pr.harnessName || ST.cfg.harnessLabel || (ST.cfg.harnessKind === "opencode" ? "OpenCode Server" : "Local Helper");
        const canSwitch = paired && pr.detected && pr.kind === "lantern";
        const detHtml = (pr.detectedAgents && pr.detectedAgents.length)
          ? '<div class="ai-field"><label>Detected local agents' + (canSwitch ? " (click to switch)" : "") + '</label><div class="ai-detected-list">' + pr.detectedAgents.map((a) => canSwitch
              ? '<button type="button" class="ai-badge' + (a.healthy !== false ? " ok" : "") + '" data-hswitch="' + esc(a.id) + '" style="cursor:pointer">' + esc(a.label) + "</button>"
              : '<span class="ai-badge' + (a.healthy !== false ? " ok" : "") + '">' + esc(a.label) + "</span>").join("") + "</div></div>"
          : "";
        const serveJump = (!isHttp() && pr.detected && pr.serveUrl)
          ? '<div class="ai-row"><a class="ai-actbtn prim" href="' + esc(pr.serveUrl) + '">Open served viewer (' + esc(pr.serveUrl) + ') &nearr;</a></div><p class="ai-hint"><code>lantern assist</code> is serving this viewer on localhost. Open it there to pair and chat (or run <code>lantern assist --db ...</code> without <code>--serve</code> for <code>file://</code>).</p>'
          : "";
        const offlineExplain = !pr.detected
          ? '<p class="ai-hint">Browsers cannot run local CLIs (<code>claude</code>, <code>agy</code>, <code>codex</code>, <code>gemini</code>) directly from a static HTML file. Start the local bridge in your terminal (<code>lantern assist</code> or <code>lantern open --assist</code>) to detect and use them.</p>'
          : "";
        body.innerHTML = '<p class="ai-hint">Connect to <code>lantern assist</code> (Claude Code, Antigravity <code>agy</code>, Codex, Gemini CLI, ACP agents) or <code>opencode serve</code> on localhost.</p>' +
          detHtml + serveJump + offlineExplain +
          field("Helper URL", '<input type="text" data-hurl="1" value="' + esc(ST.cfg.harnessUrl) + '">') +
          ((paired || (!isHttp() && pr.serveUrl)) ? "" : field("6-character pairing code", '<div class="ai-row"><input type="text" data-hcode="1" placeholder="ABC-123" style="flex:1"><button type="button" class="ai-actbtn prim" data-hpair="1">Pair &amp; Connect</button></div>')) +
          '<p class="ai-hint" data-hmsg="1">' + esc(ST.connected && ST.cfg.transport === "local-harness" ? ("Connected to " + activeName + ".") : (paired ? ("Paired with " + activeName + " (click Connect to enable).") : (pr.note || "Run: lantern assist --db <db> --serve <html_dir>"))) + '</p><div class="ai-row">' + ((paired || ST.cfg.harnessKind === "opencode") ? '<button type="button" class="ai-actbtn prim" data-huse="1">Connect ' + esc(activeName) + "</button>" : "") + ((paired || ST.connected) ? '<button type="button" class="ai-actbtn warn" data-hdisc="1">Disconnect</button>' : "") + "</div>";
        body.querySelectorAll("[data-hswitch]").forEach((btn) => btn.addEventListener("click", async () => {
          const aid = btn.getAttribute("data-hswitch"), msg = body.querySelector("[data-hmsg]");
          try {
            const r = await harnessPost("/api/switch-agent", { agent: aid }), j = await r.json();
            if (r.ok && j.ok) {
              const nm = (j.harness || aid) + (j.model ? (" [" + j.model + "]") : "");
              ST.cfg.harnessLabel = nm; ST.cfg.transport = "local-harness"; ST.cfg.enabled = true; ST.enabled = true; ST.agentLabel = nm;
              probes["local-harness"].harnessName = nm; probes["local-harness"].label = nm;
              saveCfg(); refreshConnected(); drawTabs(); drawBody();
            } else { msg.className = "ai-hint warn"; msg.textContent = (j && j.error) || "Could not switch agent"; }
          } catch (e) { msg.className = "ai-hint warn"; msg.textContent = "Could not switch agent"; }
        }));
        bind(body, "[data-hpair]", "click", async () => {
          const url = body.querySelector("[data-hurl]").value.trim().replace(/\/$/, ""), code = body.querySelector("[data-hcode]").value.trim(), msg = body.querySelector("[data-hmsg]");
          if (!code) { msg.textContent = "Enter the pairing code shown by lantern assist."; return; }
          try {
            const r = await fetch(url + "/api/pair", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ code }) }), j = await r.json();
            if (r.ok && j.token) { setHarnessToken(j.token); ST.cfg.harnessUrl = url; ST.cfg.harnessKind = "lantern"; ST.cfg.harnessLabel = activeName; ST.cfg.transport = "local-harness"; ST.cfg.enabled = true; ST.enabled = true; ST.agentLabel = activeName; saveCfg(); refreshConnected(); closeConnectModal(); if (ST.connected) openDrawer(true); }
            else { msg.className = "ai-hint warn"; msg.textContent = j.error || "Pairing failed (HTTP " + r.status + ")"; }
          } catch (e) { msg.className = "ai-hint warn"; msg.textContent = "Could not reach " + url; }
        });
        bind(body, "[data-huse]", "click", () => { ST.cfg.harnessUrl = body.querySelector("[data-hurl]").value.trim().replace(/\/$/, ""); ST.cfg.harnessLabel = activeName; ST.cfg.transport = "local-harness"; ST.cfg.enabled = true; ST.enabled = true; ST.agentLabel = activeName; saveCfg(); refreshConnected(); closeConnectModal(); if (ST.connected) openDrawer(true); });
        bind(body, "[data-hdisc]", "click", () => { ST.enabled = false; ST.cfg.enabled = false; ST.agentLabel = ""; setHarnessToken(""); saveCfg(); refreshConnected(); openDrawer(false); dirty = false; drawTabs(); drawBody(); });
      } else if (tab === "local-llm") {
        const models = (pr.endpoints || []).flatMap((e) => (e.models || []).map((m) => ({ url: e.url, model: m, label: e.name + ": " + m })));
        body.innerHTML = '<p class="ai-hint">Direct connection to Ollama (<code>:11434/v1</code>) or LM Studio (<code>:1234/v1</code>) with in-browser Lantern tools.</p>' +
          (pr.note ? '<p class="ai-hint' + (pr.note.includes("CORS") ? " warn" : "") + '">' + esc(pr.note) + "</p>" : "") +
          (models.length ? field("Detected models", '<select data-lmdd="1">' + models.map((x) => '<option value="' + esc(x.url + "|" + x.model) + '"' + (x.model === ST.cfg.localLlmModel ? " selected" : "") + ">" + esc(x.label) + "</option>").join("") + "</select>") : "") +
          field("OpenAI-compatible base URL", '<input type="text" data-lmurl="1" value="' + esc(ST.cfg.localLlmUrl) + '">') +
          field("Model", '<input type="text" data-lmmod="1" value="' + esc(ST.cfg.localLlmModel || (models[0] ? models[0].model : "llama3.2")) + '">') +
          '<div class="ai-row"><button type="button" class="ai-actbtn prim" data-lmsave="1">Connect Local LLM</button>' + (ST.connected && ST.cfg.transport === "local-llm" ? '<button type="button" class="ai-actbtn warn" data-lmdisc="1">Disconnect</button>' : "") + "</div>";
        bind(body, "[data-lmdd]", "change", (e) => { const [u, m] = e.target.value.split("|"); body.querySelector("[data-lmurl]").value = u; body.querySelector("[data-lmmod]").value = m; });
        bind(body, "[data-lmsave]", "click", () => { ST.cfg.localLlmUrl = body.querySelector("[data-lmurl]").value.trim(); ST.cfg.localLlmModel = body.querySelector("[data-lmmod]").value.trim(); ST.cfg.transport = "local-llm"; ST.cfg.enabled = true; ST.enabled = true; ST.agentLabel = "Local LLM (" + ST.cfg.localLlmModel + ")"; saveCfg(); refreshConnected(); closeConnectModal(); if (ST.connected) openDrawer(true); });
        bind(body, "[data-lmdisc]", "click", () => { ST.enabled = false; ST.cfg.enabled = false; ST.agentLabel = ""; saveCfg(); refreshConnected(); openDrawer(false); dirty = false; drawTabs(); drawBody(); });
      } else if (tab === "openrouter") {
        const hasOr = !!getApiKey("openrouter"), scope = getApiKeyScope("openrouter");
        body.innerHTML = '<p class="ai-hint">Connect with OpenRouter OAuth PKCE or an OpenRouter API key.</p>' +
          (ST.oauthError ? '<p class="ai-hint warn">' + esc(ST.oauthError) + "</p>" : "") +
          openRouterAuthHtml(hasOr) +
          keyScopeHintHtml(scope) +
          field("Model", '<input type="text" data-ormod="1" value="' + esc(ST.cfg.openrouterModel || "openrouter/free") + '">') +
          field("OpenRouter API key", '<input type="password" data-orkey="1" placeholder="sk-or-..." value="' + (hasOr ? "********" : "") + '">') +
          '<label class="ai-check"><input type="checkbox" data-orrem="1"' + (!ST.cfg.tabOnly ? " checked" : "") + '> Remember key in this browser (uncheck for this tab only)</label><p class="ai-hint warn" data-ormsg="1" hidden></p><div class="ai-row"><button type="button" class="ai-actbtn prim" data-orsave="1">' + (hasOr ? "Save &amp; Connect OpenRouter" : "Connect OpenRouter") + "</button>" + (hasOr ? '<button type="button" class="ai-actbtn warn" data-orclr="1">Disconnect / Clear key</button>' : "") + "</div>";
        bind(body, "[data-oroauth]", "click", () => { ST.cfg.openrouterModel = body.querySelector("[data-ormod]").value.trim() || "openrouter/free"; ST.cfg.tabOnly = !body.querySelector("[data-orrem]").checked; saveCfg(); startOpenRouterOAuth(); });
        bind(body, "[data-orsave]", "click", () => {
          const k = body.querySelector("[data-orkey]").value.trim(), msg = body.querySelector("[data-ormsg]");
          const existing = getApiKey("openrouter");
          ST.cfg.openrouterModel = body.querySelector("[data-ormod]").value.trim() || "openrouter/free";
          ST.cfg.tabOnly = !body.querySelector("[data-orrem]").checked;
          const finalKey = (k && k !== "********") ? k : existing;
          if (!finalKey) { msg.hidden = false; msg.textContent = "Sign in with OpenRouter or paste an API key first."; return; }
          setApiKey("openrouter", finalKey, ST.cfg.tabOnly);
          ST.cfg.transport = "openrouter"; ST.cfg.enabled = true; ST.enabled = true; ST.oauthError = "";
          ST.agentLabel = "OpenRouter (" + ST.cfg.openrouterModel + ")";
          saveCfg(); refreshConnected(); closeConnectModal(); if (ST.connected) openDrawer(true);
        });
        bind(body, "[data-orclr]", "click", () => { ST.enabled = false; ST.cfg.enabled = false; ST.agentLabel = ""; setApiKey("openrouter", "", false); saveCfg(); refreshConnected(); openDrawer(false); probes.openrouter = { detected: false, label: "Not connected" }; dirty = false; drawTabs(); drawBody(); });
      } else {
        const pv = ST.cfg.apiProvider || "openrouter", hasK = !!getApiKey(pv), scope = getApiKeyScope(pv);
        body.innerHTML = '<p class="ai-hint">Direct browser API key (OpenRouter, OpenAI, Anthropic direct-browser-access, Gemini).</p>' +
          field("Provider", '<select data-apip="1">' + ["openrouter", "openai", "anthropic", "gemini"].map((x) => '<option value="' + x + '"' + (pv === x ? " selected" : "") + ">" + x + "</option>").join("") + "</select>") +
          (pv === "openrouter" ? openRouterAuthHtml(hasK) : "") +
          keyScopeHintHtml(scope) +
          field("Model", '<input type="text" data-apim="1" value="' + esc(ST.cfg.apiModel || defaultModelFor(pv)) + '">') +
          field("API Key", '<input type="password" data-apik="1" placeholder="Paste API key" value="' + (hasK ? "********" : "") + '">') +
          '<label class="ai-check"><input type="checkbox" data-apirem="1"' + (!ST.cfg.tabOnly ? " checked" : "") + '> Remember key in this browser (uncheck for this tab only)</label><p class="ai-hint warn" data-apimsg="1" hidden></p><div class="ai-row"><button type="button" class="ai-actbtn prim" data-apisave="1">' + (hasK ? "Save &amp; Connect" : "Connect") + "</button>" + (hasK ? '<button type="button" class="ai-actbtn warn" data-apiclr="1">Disconnect / Clear key</button>' : "") + "</div>";
        bind(body, "[data-oroauth]", "click", () => { ST.cfg.openrouterModel = body.querySelector("[data-apim]").value.trim() || "openrouter/free"; ST.cfg.tabOnly = !body.querySelector("[data-apirem]").checked; saveCfg(); startOpenRouterOAuth(); });
        bind(body, "[data-apip]", "change", (e) => { ST.cfg.apiProvider = e.target.value; ST.cfg.apiModel = defaultModelFor(ST.cfg.apiProvider); dirty = false; drawBody(); });
        bind(body, "[data-apisave]", "click", () => {
          const p = body.querySelector("[data-apip]").value, k = body.querySelector("[data-apik]").value.trim(), msg = body.querySelector("[data-apimsg]");
          const existing = getApiKey(p);
          ST.cfg.apiProvider = p; ST.cfg.apiModel = body.querySelector("[data-apim]").value.trim() || defaultModelFor(p);
          if (p === "openrouter") ST.cfg.openrouterModel = ST.cfg.apiModel;
          ST.cfg.tabOnly = !body.querySelector("[data-apirem]").checked;
          const finalKey = (k && k !== "********") ? k : existing;
          if (!finalKey) { msg.hidden = false; msg.textContent = "Paste an API key first."; return; }
          setApiKey(p, finalKey, ST.cfg.tabOnly);
          ST.cfg.transport = p === "openrouter" ? "openrouter" : "api-key";
          ST.cfg.enabled = true; ST.enabled = true;
          ST.agentLabel = (p === "openrouter" ? "OpenRouter" : p) + " (" + ST.cfg.apiModel + ")";
          saveCfg(); refreshConnected(); closeConnectModal(); if (ST.connected) openDrawer(true);
        });
        bind(body, "[data-apiclr]", "click", () => { ST.enabled = false; ST.cfg.enabled = false; ST.agentLabel = ""; setApiKey(pv, "", false); saveCfg(); refreshConnected(); openDrawer(false); probes["api-key"] = { detected: false, label: "Not set" }; if (pv === "openrouter") probes.openrouter = { detected: false, label: "Not connected" }; dirty = false; drawTabs(); drawBody(); });
      }
      body.querySelectorAll("input, select").forEach((el) => {
        el.addEventListener("input", () => { dirty = true; });
        el.addEventListener("change", () => { dirty = true; });
      });
    }
    drawTabs();
    drawBody();
    Promise.all(["local-harness", "local-llm", "openrouter", "api-key"].map((id) => TRANSPORTS[id].probe().then((r) => {
      probes[id] = r;
      if (id === "local-harness" && r.detected && r.url) { ST.cfg.harnessUrl = r.url; ST.cfg.harnessKind = r.kind || "lantern"; if (r.harnessName) ST.cfg.harnessLabel = r.harnessName; }
      if (id === "local-llm" && r.detected && r.endpoints && r.endpoints[0] && !ST.cfg.localLlmModel && r.endpoints[0].models[0]) { ST.cfg.localLlmUrl = r.endpoints[0].url; ST.cfg.localLlmModel = r.endpoints[0].models[0]; }
    }).catch(() => { probes[id] = { detected: false, label: "Offline" }; }))).then(() => {
      if (!ui.modal || ui.modal.hidden) return;
      drawTabs();
      if (!dirty && (tab === "local-harness" || tab === "local-llm")) drawBody();
    });
  }

  // ------------------------------------------------------------------ global listeners & bootstrap
  function handleContextMenu(e) {
    if (e.defaultPrevented || e.shiftKey || !e.target || !e.target.closest || !e.target.closest("#view, #outline")) return;
    if (e.target.closest(".rv-pin, .cfg-note-pin")) return;
    const tgt = detectTarget(e.target); if (!tgt) return;
    e.preventDefault(); showContextMenu(e.clientX, e.clientY, tgt);
  }
  function handleCodeMouseUp(e) {
    if (ui.selPill && ui.selPill.contains(e.target)) return;
    if (!e.target || !e.target.closest || !e.target.closest("table.code, .codetable") || typeof window.getSelection !== "function") return closeSelPill();
    const sel = window.getSelection();
    if (!sel || sel.isCollapsed || !sel.rangeCount || !String(sel.toString() || "").trim()) return closeSelPill();
    const range = sel.getRangeAt(0), rowOf = (n) => { const el = n && n.nodeType === 1 ? n : (n && n.parentElement); return el && el.closest ? el.closest("tr[data-n], tr[data-l]") : null; };
    const r1 = rowOf(range.startContainer), r2 = rowOf(range.endContainer), f = api.getCodeState && api.getCodeState() && api.getCodeState().f;
    if ((!r1 && !r2) || !f) return closeSelPill();
    const a = +(r1 ? (r1.getAttribute("data-n") || r1.getAttribute("data-l")) : (r2.getAttribute("data-n") || r2.getAttribute("data-l")));
    const b = +(r2 ? (r2.getAttribute("data-n") || r2.getAttribute("data-l")) : a);
    if (a) showSelPill(range.getBoundingClientRect(), { path: f.path, startLine: Math.min(a, b), endLine: Math.max(a, b), text: String(sel.toString()).trim() }, { x: e.clientX, y: e.clientY });
  }
  function handleKeyDown(e) {
    if (e.key !== "Escape") return;
    if (ui.menu) { closeMenu(); e.stopPropagation(); }
    else if (ui.selPill) { closeSelPill(); e.stopPropagation(); }
    else if (ui.modal && !ui.modal.hidden) { closeConnectModal(); e.stopPropagation(); }
    else if (ui.pop) { closePopover(); e.stopPropagation(); }
    else if (document.querySelector("tr.ai-ann-row")) { clearAnnotations(); e.stopPropagation(); }
    else if (ST.activeSpot) { clearSpotlight(); e.stopPropagation(); }
    else if (ST.activeTour) { closeTour(); e.stopPropagation(); }
  }
  function handleDocClick(e) {
    if (ui.menu && !ui.menu.contains(e.target)) closeMenu();
    if (ui.selPill && !ui.selPill.contains(e.target)) { const s = typeof window.getSelection === "function" ? window.getSelection() : null; if (!s || s.isCollapsed) closeSelPill(); }
    if (e.target && e.target.closest && e.target.closest("[data-open-cfg]")) { e.preventDefault(); openConnectModal(); return; }
    const a = e.target && e.target.closest ? e.target.closest("a.ai-link") : null;
    if (a && api.go) { e.preventDefault(); api.go(a.getAttribute("href")); }
  }

  checkAutoPair();
  checkOpenRouterCallback();
  injectTopButton();
  refreshConnected();
  window.__LANTERN_ASSIST_CTX__ = true;
  window.__LANTERN_ASSIST_CAN_EXPORT_DB__ = () => !!(getHarnessToken() && ST.cfg.harnessKind === "lantern");
  window.__LANTERN_ASSIST_EXPORT_DB__ = async (reviews, includeReviews) => {
    const tok = getHarnessToken();
    if (!tok || ST.cfg.harnessKind !== "lantern") return false;
    const base = (ST.cfg.harnessUrl || (isHttp() ? location.origin : "http://127.0.0.1:8766")).replace(/\/$/, "");
    try {
      const r = await fetch(base + "/api/export-db", {
        method: "POST",
        headers: { "Content-Type": "application/json", "Authorization": "Bearer " + tok },
        body: JSON.stringify({ include_reviews: includeReviews !== false, reviews: Array.isArray(reviews) ? reviews : [] })
      });
      if (!r.ok) return false;
      const blob = await r.blob();
      const cd = r.headers.get("Content-Disposition") || "";
      const fm = /filename="([^"]+)"/.exec(cd);
      const url = URL.createObjectURL(blob), el = document.createElement("a");
      el.href = url; el.download = (fm && fm[1]) || "lantern-database-reviewed.zip";
      document.body.appendChild(el); el.click(); document.body.removeChild(el);
      setTimeout(() => URL.revokeObjectURL(url), 10000);
      return true;
    } catch (e) { return false; }
  };
  window.__LANTERN_ASSIST_SYNC_REVIEWS__ = (reviews) => {
    const tok = getHarnessToken();
    if (!tok || ST.cfg.harnessKind !== "lantern" || !ST.connected) return;
    harnessPost("/api/reviews", { reviews }).catch(() => {});
  };
  window.__LANTERN_ASSIST_SEARCH__ = async (query, opts) => {
    const tok = getHarnessToken();
    if (!tok || ST.cfg.harnessKind !== "lantern") return null;
    const base = (ST.cfg.harnessUrl || (isHttp() ? location.origin : "http://127.0.0.1:8766")).replace(/\/$/, "");
    const mode = (opts && opts.mode) || "code";
    const lim = (opts && opts.limit) || 40;
    try {
      const r = await fetch(base + "/api/search?mode=" + encodeURIComponent(mode) + "&limit=" + encodeURIComponent(lim) + "&q=" + encodeURIComponent(query || ""), {
        headers: { "Authorization": "Bearer " + tok }
      });
      if (!r.ok) return null;
      return await r.json();
    } catch (e) { return null; }
  };
  document.addEventListener("contextmenu", handleContextMenu);
  document.addEventListener("mouseup", handleCodeMouseUp);
  document.addEventListener("keydown", handleKeyDown, true);
  document.addEventListener("click", handleDocClick);
  if (typeof api.onRouteChange === "function") api.onRouteChange((h) => {
    closeMenu(); closeSelPill(); ST.serverCtx = null;
    if (ST.activeSpot && normHash(h) !== ST.activeSpot.hash) clearSpotlight();
    const cbs = ST.afterRoute.splice(0, ST.afterRoute.length);
    cbs.forEach((fn) => { try { fn(); } catch (e) {} });
    if (ST.drawerOpen) refreshContextPill();
  });
})();
