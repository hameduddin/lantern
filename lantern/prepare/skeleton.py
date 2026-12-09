"""skeleton/: inventory, declarations per file, dependency matrices and cycles, entry points and run paths,
types crossing modules, candidate edges the index lacks, outlines of long functions."""

import json
import os
import re

from lantern.prepare.util import (GENERATED_RULE, TYPE_KINDS, symbol_comment, test_pattern, folder_of, is_function, is_generated, is_test_path,
                                  tarjan, write_json, write_jsonl, write_text)


def _leading(f):
    """Inventory fields of a file's leading comment, with the lines it comes from and the comments passed over
    (licence notices, directives) so a reader can check the choice."""
    from lantern.comments import leading_evidence

    e = leading_evidence(f["text"], f["path"])
    return {"leading_comment": e["text"], "leading_comment_lines": e["lines"], "comments_skipped": e["skipped"]}


def leading_comment(text, path):
    """The first sentence of the comment at the top of a file that is not a licence notice (lantern/comments.py)."""
    from lantern.comments import leading_comment as lead

    return lead(text, path)


def _class_why(f, g, s):
    """Why the file got its class: the test pattern that matched, the generated marker, or neither."""
    c = g.cls[f["id"]]
    if c == "test":
        return f"test: matches the [prepare] tests pattern {test_pattern(f['path'], s)!r}"
    if c == "generated":
        return "generated: " + g.generated_at.get(f["id"], "a generated-file marker")
    return "code: no [prepare] tests pattern and no generated-file marker"


def classify(path, text, s):
    if is_test_path(path, s):
        return "test"
    if is_generated(text):
        return "generated"
    return "code"


class Graph:
    """Symbol and file graphs of the index, shared by skeleton, tests and evidence."""

    def __init__(self, ix, s):
        self.ix = ix
        self.calls = {}  # src sym -> [(site_line, site_col, dst)] in site order
        self.callers = {}
        self.uses = {}
        self.overrides = {}  # base method -> methods that override it (a virtual call may run any of them)
        for r in ix.rels:
            if r["kind"] == "overrides" and r["src"] is not None and r["dst"] is not None:
                self.overrides.setdefault(r["dst"], set()).add(r["src"])
            if r["kind"] == "calls":
                self.calls.setdefault(r["src"], []).append((r["site_line"] or 0, r["site_col"] or 0, r["dst"]))
                self.callers.setdefault(r["dst"], set()).add(r["src"])
            elif r["kind"] == "uses":
                self.uses.setdefault(r["src"], []).append((r["site_line"] or 0, r["site_col"] or 0, r["dst"]))
        for v in self.calls.values():
            v.sort()
        self.cls = {fid: classify(f["path"], f["text"], s) for fid, f in ix.files.items()}
        self.generated_at = {}  # file id -> "path:line: text" of the marker that made it generated
        for fid, f in ix.files.items():
            m = is_generated(f["text"]) if self.cls[fid] == "generated" else None
            if m:
                self.generated_at[fid] = f"{f['path']}:{m[0]}: {m[1]}"

    def callees(self, sid):
        seen, out = set(), []
        for line, col, d in self.calls.get(sid, ()):
            if d not in seen:
                seen.add(d)
                out.append((line, d))
        return out

    def dispatch(self, sid):
        """The methods that override sid, sorted: a call of sid may run any of them (a virtual call)."""
        return sorted(self.overrides.get(sid, ()))

    def reach(self, start, limit=None):
        """Functions reached from start by calls and by virtual dispatch (base method to its overrides)."""
        seen = set(start)
        todo = list(start)
        while todo:
            v = todo.pop()
            for d in [d for _, _, d in self.calls.get(v, ())] + self.dispatch(v):
                if d not in seen:
                    seen.add(d)
                    todo.append(d)
                    if limit and len(seen) >= limit:
                        return seen
        return seen


def entry_points(ix, g, s):
    """C and C++ functions named main, extra entry points from [prepare] entry_points, backend entry_point
    facts, and Python files with a main block."""
    out = []
    seen_sids = set()
    test_scope_sids = {ft["symbol_id"] for ft in ix.facts("test_scope") if ft["symbol_id"] is not None}
    extra = set(s["entry_points"])
    for sid, sym in sorted(ix.symbols.items(), key=lambda kv: (ix.sym_path(kv[0]), kv[1]["start_line"] or 0)):
        if sid in test_scope_sids:
            continue
        if not is_function(sym) or not sym["is_defined"]:
            continue
        c_main = sym["name"] == "main" and "::" not in sym["qualified_name"] \
            and ix.files[sym["file_id"]]["language"] in ("c", "cpp")
        if c_main or sym["qualified_name"] in extra:
            seen_sids.add(sid)
            out.append({"kind": "main" if sym["name"] == "main" else "configured", "symbol": sid,
                        "name": sym["qualified_name"], "path": ix.sym_path(sid), "line": sym["start_line"],
                        "test": g.cls[sym["file_id"]] == "test"})
    fact_eps = []
    seen_file_eps = set()
    for ft in ix.facts("entry_point"):
        sid = ft["symbol_id"]
        try:
            payload = json.loads(ft["value"]) if ft["value"] else {}
        except ValueError:
            payload = {}
        if sid is None:
            fid = ft["file_id"]
            if fid is None or fid not in ix.files or g.cls[fid] == "test" or fid in seen_file_eps:
                continue
            seen_file_eps.add(fid)
            f = ix.files[fid]
            row = {"kind": payload.get("kind") or "entry_point", "symbol": None,
                   "name": f["path"], "path": f["path"],
                   "line": ft["line"] or 1, "test": False}
            if payload.get("reason"):
                row["reason"] = payload["reason"]
            fact_eps.append(row)
            continue
        if sid not in ix.symbols or sid in test_scope_sids or sid in seen_sids:
            continue
        sym = ix.symbols[sid]
        seen_sids.add(sid)
        row = {"kind": payload.get("kind") or "entry_point", "symbol": sid,
               "name": sym["qualified_name"], "path": ix.sym_path(sid),
               "line": ft["line"] or sym["start_line"], "test": g.cls[sym["file_id"]] == "test"}
        if payload.get("reason"):
            row["reason"] = payload["reason"]
        fact_eps.append(row)
    fact_eps.sort(key=lambda e: (e["path"], e["line"] or 0, e["name"]))
    out.extend(fact_eps)
    for fid, f in sorted(ix.files.items(), key=lambda kv: kv[1]["path"]):
        if f["language"] != "python":
            continue
        m = re.search(r"(?m)^if\s+__name__\s*==\s*['\"]__main__['\"]\s*:", f["text"])
        if m:
            line = f["text"][:m.start()].count("\n") + 1
            out.append({"kind": "python main block", "symbol": None, "name": f["path"], "path": f["path"],
                        "line": line, "test": g.cls[fid] == "test"})
    return out


def python_block_calls(ix, f, line):
    """Functions of the same file called in a Python main block, in order."""
    names = {}
    for sid, sym in ix.symbols.items():
        if sym["file_id"] == f["id"] and is_function(sym) and "." not in sym["qualified_name"].split(".", 1)[-1]:
            names.setdefault(sym["name"], sid)
    out, seen = [], set()
    start_idx = line if (f.get("language") == "python" and line > 0) else max(0, (line or 1) - 1)
    for no, ln in enumerate(f["text"].split("\n")[start_idx:], start_idx + 1):
        for m in re.finditer(r"\b([A-Za-z_]\w*)\s*\(", ln):
            sid = names.get(m.group(1))
            if sid and sid not in seen:
                seen.add(sid)
                out.append((no, sid))
    return out


def run_path(ix, g, ep, s):
    """The call tree from one entry point in call-site order, as text lines."""
    depth, cap, large = s["runpath_depth"], s["runpath_lines"], s["large_subtree"]
    lines, expanded = [], set()
    size_cache = {}

    def size(sid):
        if sid not in size_cache:
            size_cache[sid] = len(g.reach([sid], limit=large * 4 + 1)) - 1
        return size_cache[sid]

    def label(sid):
        sym = ix.symbols[sid]
        return f"{sym['qualified_name']}  {ix.sym_path(sid)}:{sym['start_line']}"

    def walk(sid, d, site):
        if len(lines) >= cap:
            return
        n = size(sid)
        mark = []
        if n >= large:
            mark.append(f"large: reaches {n if n < large * 4 else str(large * 4) + ' or more'} functions")
        again = sid in expanded
        if again:
            mark.append("expanded above")
        lines.append("  " * d + (f"[{site}] " if site else "") + label(sid) + (f"  ({'; '.join(mark)})" if mark else ""))
        if again or d >= depth:
            return
        expanded.add(sid)
        for line, c in g.callees(sid):
            walk(c, d + 1, line)
        for o in g.dispatch(sid):  # a virtual call of sid runs one of its overrides
            walk(o, d + 1, "virtual")

    if ep["symbol"] is not None:
        walk(ep["symbol"], 0, None)
    else:
        f = ix.file_by_path[ep["path"]]
        ep_label = ep.get("reason") or ep.get("kind") or "entry point"
        lines.append(f"{ep['path']}:{ep['line']} ({ep_label})")
        for line, c in python_block_calls(ix, f, ep["line"]):
            walk(c, 1, line)
    if len(lines) >= cap:
        lines.append(f"... cut at {cap} lines")
    return lines


def outline(ix, sid):
    sym = ix.symbols[sid]
    out = [f"{sym['qualified_name']}  {ix.sym_path(sid)}:{sym['start_line']}-{sym['end_line']}"]
    sts = ix.statements(sid)
    if not sts:
        return out + ["  (no statements in the index for this language)"]
    depth = {}
    for st in sts:
        p = st["parent_idx"]
        depth[st["idx"]] = 0 if p is None else depth.get(p, 0) + 1
        if st["kind"] in ("decl", "assign", "expr", "block", "break", "continue") and depth[st["idx"]] > 0:
            continue
        try:
            parts = json.loads(st["parts"] or "{}")
        except ValueError:
            parts = {}
        head = parts.get("head") or parts.get("callee") or parts.get("expr") or parts.get("cond") or ""
        if not head and parts:
            head = json.dumps(parts, sort_keys=True)
        head = re.sub(r"\s+", " ", str(head))[:120]
        out.append("  " * (depth[st["idx"]] + 1) + f"{st['start_line']}-{st['end_line']} {st['kind']} {head}".rstrip())
    return out


def build(out_dir, ix, g, s, build_info, log):
    d = os.path.join(out_dir, "skeleton")
    files = sorted(ix.files.values(), key=lambda f: f["path"])
    syms_by_file = {}
    for sid, sym in ix.symbols.items():
        syms_by_file.setdefault(sym["file_id"], []).append(sid)
    targets_of = build_info.get("targets_of", {}) if build_info else {}

    eps = entry_points(ix, g, s)
    ep_files = {e["path"] for e in eps}
    inv = []
    for f in files:
        ss = [ix.symbols[i] for i in syms_by_file.get(f["id"], [])]
        inv.append({"path": f["path"], "language": f["language"], "lines": f["line_count"], "module": f["module"],
                    "folder": folder_of(f["path"]), "class": g.cls[f["id"]], "sha256": f["sha256"],
                    "symbols": len(ss), "functions": sum(1 for x in ss if is_function(x) and x["is_defined"]),
                    "types": sum(1 for x in ss if x["kind"] in TYPE_KINDS), "entry_point": f["path"] in ep_files,
                    "class_why": _class_why(f, g, s), "targets": targets_of.get(f["path"], []), **_leading(f),
                    **({"generated_marker": g.generated_at[f["id"]], "generated_rule": GENERATED_RULE}
                       if f["id"] in g.generated_at else {})})
    write_json(os.path.join(d, "inventory.json"), inv)

    from lantern.prepare.testcases import generated

    from lantern import comments

    gen = generated(ix, s)  # symbols a test macro generates are shown as their test case (tests/cases.jsonl)
    decl, flines = [], {}
    for f in files:
        for sid in sorted(syms_by_file.get(f["id"], []), key=lambda i: (ix.symbols[i]["start_line"] or 0, i)):
            sym = ix.symbols[sid]
            if sym["kind"] in ("namespace", "namespace_alias") or sid in gen:
                continue
            doc = (sym["documentation"] or "").strip().split("\n")[0][:200] or None
            if f["id"] not in flines:
                flines[f["id"]] = (f["text"] or "").split("\n")
            # the comment is looked up at the declaration's first line (template and return-type lines included)
            # at the declaration's first line, or at the declaration elsewhere that holds the doc comment
            ev = symbol_comment(ix, sid)
            decl.append({"path": f["path"], "line": sym["start_line"], "end_line": sym["end_line"], "comment": ev,
                         "kind": sym["kind"], "name": sym["qualified_name"], "key": sym["key"],
                         "defined": bool(sym["is_defined"]), "signature": sym["signature"], "doc": doc,
                         "parent": ix.symbols[sym["parent_id"]]["qualified_name"] if sym["parent_id"] in ix.symbols else None})
    write_jsonl(os.path.join(d, "declarations.jsonl"), decl)

    labels = [{"path": f["path"], "line": no, "label": lab, "text": text}
              for f in files for no, lab, text in comments.labelled(f["text"], f["path"])]
    write_jsonl(os.path.join(d, "labels.jsonl"), labels)  # comments starting with TODO, FIXME, NOTE, ...

    # dependencies: module and folder matrices per kind, cycles
    deps = {}
    for level, key in (("module", lambda fid: ix.files[fid]["module"] or "(none)"),
                       ("folder", lambda fid: folder_of(ix.files[fid]["path"]))):
        pairs = {}
        for r in ix.rels:
            if r["kind"] not in ("calls", "includes", "uses", "inherits") or r["sf"] is None or r["df"] is None:
                continue
            a, b = key(r["sf"]), key(r["df"])
            if a == b:
                continue
            e = pairs.setdefault((a, b), {"from": a, "to": b, "calls": 0, "includes": 0, "uses": 0, "inherits": 0})
            e[r["kind"]] += 1
        edges = {}
        for (a, b), e in pairs.items():
            if e["calls"] or e["includes"] or e["inherits"]:
                edges.setdefault(a, set()).add(b)
        nodes = sorted({key(fid) for fid in ix.files})
        deps[level] = {"nodes": nodes, "edges": sorted(pairs.values(), key=lambda e: (e["from"], e["to"])),
                       "cycles": tarjan(nodes, edges)}
    fedges = {}
    for r in ix.rels:
        if r["kind"] == "includes" and r["sf"] != r["df"]:
            fedges.setdefault(ix.path(r["sf"]), set()).add(ix.path(r["df"]))
    deps["file_include_cycles"] = tarjan(sorted(ix.file_by_path), fedges)
    deps["rule"] = ("an edge counts calls, includes, uses and inherits between different modules or folders; "
                    "cycles are strongly connected components over calls, includes and inherits")
    write_json(os.path.join(d, "deps.json"), deps)

    # entry points and run paths
    rp_dir = os.path.join(d, "runpaths")
    ep_rows, used = [], set()
    for k, ep in enumerate(eps):
        name = re.sub(r"[^\w.\-]+", "_", ep["path"]) + (f"__{ep['name']}" if ep["kind"] == "configured" else "")
        base, n = name, 2
        while name.lower() in used:  # a/b_c.py and a_b/c.py give the same name
            name, n = f"{base}__{n}", n + 1
        used.add(name.lower())
        lines = run_path(ix, g, ep, s)
        write_text(os.path.join(rp_dir, name + ".txt"), "\n".join(lines) + "\n")
        ep_rows.append({k2: v for k2, v in ep.items() if k2 != "symbol"} | {"runpath": f"skeleton/runpaths/{name}.txt",
                                                                             "runpath_lines": len(lines)})
    write_json(os.path.join(d, "entry_points.json"), ep_rows)

    # types in the signatures of calls crossing modules (scoped by language family)
    def _lang_family(lang):
        if lang in ("c", "cpp"):
            return "cpp"
        if lang in ("typescript", "javascript"):
            return "ts"
        return lang

    type_names = {}
    for sym in ix.symbols.values():
        if sym["kind"] in TYPE_KINDS:
            flang = _lang_family(ix.files[sym["file_id"]]["language"])
            type_names.setdefault((flang, sym["name"]), sym["qualified_name"])
    crossing = {}
    for r in ix.rels:
        if r["kind"] != "calls":
            continue
        ma, mb = ix.files[r["sf"]]["module"], ix.files[r["df"]]["module"]
        if ma == mb:
            continue
        callee = ix.symbols[r["dst"]]
        clang = _lang_family(ix.files[callee["file_id"]]["language"])
        sig_words = set(re.findall(r"[A-Za-z_]\w*", callee["signature"] or ""))
        for t in sorted(w for w in sig_words if (clang, w) in type_names):
            tname = type_names[(clang, t)]
            e = crossing.setdefault((ma, mb, tname), {"from": ma, "to": mb, "type": tname, "calls": 0,
                                                      "callees": set()})
            e["calls"] += 1
            e["callees"].add(callee["qualified_name"])
    write_json(os.path.join(d, "types_crossing.json"), sorted(
        ({**e, "callees": sorted(e["callees"])[:10]} for e in crossing.values()),
        key=lambda e: (-e["calls"], e["from"], e["to"], e["type"])))

    # edges the index lacks: candidates
    reg = re.compile(r"\b(" + "|".join(s["registration_calls"]) + r")\s*\(") if s["registration_calls"] else None
    cands = []
    for r in ix.rels:
        if r["kind"] == "uses" and is_function(ix.symbols[r["dst"]]) and r["src"] != r["dst"]:
            cands.append({"kind": "function used as a value", "from": ix.symbols[r["src"]]["qualified_name"],
                          "to": ix.symbols[r["dst"]]["qualified_name"], "path": ix.path(r["site_file"]),
                          "line": r["site_line"]})
    rust_callable = re.compile(r"\b(?:impl|dyn)\s+Fn(?:Mut|Once)?\b|\bfn\s*\(")
    test_scope_sids = {ft["symbol_id"] for ft in ix.facts("test_scope") if ft["symbol_id"] is not None}
    for sym in ix.symbols.values():
        sig = sym["signature"] or ""
        lang = ix.files[sym["file_id"]]["language"]
        if sym["kind"] in ("field", "variable") and (
            "std::function" in sig or "(*" in sig or (lang == "rust" and rust_callable.search(sig))
        ):
            cands.append({"kind": "callable stored", "from": sym["qualified_name"], "to": None,
                          "path": ix.sym_path(sym["id"]), "line": sym["start_line"], "type": sig[:160]})
        elif lang == "rust" and is_function(sym) and sym["id"] not in test_scope_sids and rust_callable.search(sig):
            cands.append({"kind": "callable parameter", "from": sym["qualified_name"], "to": None,
                          "path": ix.sym_path(sym["id"]), "line": sym["start_line"], "type": sig[:160]})
    if reg:
        for f in files:
            if g.cls[f["id"]] == "test":
                continue
            for no, ln in enumerate(f["text"].split("\n"), 1):
                m = reg.search(ln)
                if m and not ln.lstrip().startswith(("//", "#", "*")):
                    cands.append({"kind": "registration call", "from": None, "to": m.group(1), "path": f["path"],
                                  "line": no, "text": ln.strip()[:160]})
    cands.sort(key=lambda c: (c["kind"], c["path"] or "", c["line"] or 0, c["from"] or "", c["to"] or ""))
    write_jsonl(os.path.join(d, "missing_edges.jsonl"), cands)

    # outlines of long functions
    longs = [sid for sid, sym in ix.symbols.items()
             if is_function(sym) and sym["is_defined"] and (sym["end_line"] or 0) - (sym["start_line"] or 0) + 1
             >= s["long_function_lines"]]
    longs.sort(key=lambda i: (ix.sym_path(i), ix.symbols[i]["start_line"]))
    text = []
    for sid in longs:
        text += outline(ix, sid) + [""]
    write_text(os.path.join(d, "long_functions.txt"), "\n".join(text))
    log(f"skeleton: {len(inv)} files, {len(decl)} declarations, {len(eps)} entry points, "
        f"{len(deps['module']['cycles'])} module cycles, {len(cands)} candidate edges, {len(longs)} long functions")
    return {"inventory": inv, "entry_points": ep_rows, "deps": deps, "missing_edges": cands, "long": longs,
            "types_crossing": crossing, "labels": labels}
