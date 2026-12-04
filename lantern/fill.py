"""'lantern fill-regions': give every line of every indexed C++ file a region with a note.

Deterministic. For each file the lines not covered by any region are grouped into units taken from
the index (functions, classes, namespaces, includes, using-declarations, comment blocks, declaration
groups) and written as top-level regions of kind "auto" into the knowledge file, with provenance
generated_by "lantern fill-regions". Written regions are never touched; earlier auto regions are
replaced on every run, so the command can be repeated after notes were added.

Coverage rule used for measuring: a line is covered when a region contains it; blank lines are
covered; a line holding only closing brackets or braces directly after a covered line is covered.
"""

import datetime
import hashlib
import os
import re
import sqlite3

from lantern import knowledge as K

VERSION = "1"
GEN = "lantern fill-regions"
FUNC = {"function", "method", "constructor", "destructor", "function_template"}
TYPE = {"class", "struct", "union", "enum", "class_template"}
CLOSER = re.compile(r"^\s*[})\]]+[\s;,)]*(//.*)?$")
DASH = {0x2014: "-", 0x2013: "-"}


def _h(s):
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def clean(t):
    """Text that quotes the code must not trip the validator: no dashes, no [[ref]] syntax."""
    t = t.translate(DASH).replace("[[", "[ [").replace("]]", "] ]")
    return re.sub(r"\s+", " ", t).strip()


def scan_lines(lines):
    """Per line: 'blank', 'comment' (only a comment) or 'code'; and which code lines are preprocessor."""
    kind, pp = [], []
    in_block, in_pp = False, False
    for ln in lines:
        s = ln.strip()
        if in_block:
            kind.append("comment")
            pp.append(False)
            if "*/" in s:
                in_block = False
            continue
        if not s:
            kind.append("blank")
            pp.append(False)
            in_pp = False
            continue
        if s.startswith("/*"):
            kind.append("comment")
            pp.append(False)
            if "*/" not in s:
                in_block = True
            continue
        if s.startswith("//"):
            kind.append("comment")
            pp.append(False)
            continue
        kind.append("code")
        is_pp = in_pp or s.startswith("#")
        pp.append(is_pp)
        in_pp = is_pp and s.endswith("\\")
    return kind, pp


def uncovered(lines, regions):
    """1-based numbers of non-blank lines in no region, closers after a covered line excluded."""
    n = len(lines)
    cov = [False] * (n + 2)
    for r in regions:
        for i in range(r["lines"][0], r["lines"][1] + 1):
            if i <= n:
                cov[i] = True
    out = []
    prev_cov = False
    for i in range(1, n + 1):
        s = lines[i - 1]
        if not s.strip():
            continue
        if not cov[i] and not (CLOSER.match(s) and prev_cov):
            out.append(i)
        prev_cov = cov[i]
    return out, cov


class FileCtx:
    def __init__(self, con, cid, path, lines):
        self.path, self.lines = path, lines
        fid = con.execute("SELECT id FROM files WHERE commit_id=? AND path=?", (cid, path)).fetchone()[0]
        self.syms = [dict(zip(("id", "kind", "name", "q", "sig", "a", "b", "defd", "parent"), r)) for r in con.execute(
            "SELECT id, kind, name, qualified_name, signature, start_line, end_line, is_defined, parent_id "
            "FROM symbols WHERE commit_id=? AND file_id=? AND start_line IS NOT NULL ORDER BY start_line, -end_line",
            (cid, fid))]
        self.occ = {}
        for ln, name, role, kind in con.execute(
                "SELECT o.start_line, s.name, o.role, s.kind FROM occurrences o JOIN symbols s ON s.id=o.symbol_id "
                "WHERE o.commit_id=? AND o.file_id=? AND o.role IN ('definition','declaration') ORDER BY o.start_line, o.start_col",
                (cid, fid)):
            if kind not in ("parameter",) and name and not name.startswith("("):
                self.occ.setdefault(ln, []).append((name, kind))
        self.kind, self.pp = scan_lines(lines)
        self.tests = find_tests(lines)

    def test_at(self, i):
        for t in self.tests:
            if t["a"] <= i <= t["b"]:
                return t
        return None

    def func_at(self, i):
        best = None
        for s in self.syms:
            if s["kind"] in FUNC and s["defd"] and s["a"] <= i <= s["b"]:
                if best is None or (s["a"], -s["b"]) < (best["a"], -best["b"]):
                    best = s
        return best

    def type_at(self, i):
        best = None
        for s in self.syms:
            if s["kind"] in TYPE and s["defd"] and s["a"] <= i <= s["b"]:
                if best is None or s["a"] >= best["a"]:
                    best = s
        return best

    def ns_edge(self, i):
        for s in self.syms:
            if s["kind"] == "namespace":
                if s["a"] == i:
                    return ("open", s)
                if s["b"] == i:
                    return ("close", s)
        return None


TESTSTART = re.compile(r"^(TEST_CASE|TEST_CASE_METHOD|TEMPLATE_TEST_CASE|SCENARIO)\b")
NSCLOSE = re.compile(r"^\s*\}\s*(?://|/\*)\s*(?:end\s+)?namespace\b\s*([\w:]*)")


def find_tests(lines):
    """Catch2 test cases: a TEST_CASE line at column 0 up to the next line that is just a closing brace."""
    out = []
    for i, ln in enumerate(lines, 1):
        if TESTSTART.match(ln):
            j = i
            while j <= len(lines) and lines[j - 1].rstrip() != "}":
                j += 1
            m = re.match(r'^\w+\(\s*"((?:[^"\\]|\\.)*)"(?:\s*,\s*"((?:[^"\\]|\\.)*)")?', ln)
            out.append({"a": i, "b": min(j, len(lines)), "name": m.group(1) if m else ln.strip(),
                        "tags": m.group(2) if m and m.group(2) else ""})
    return out


def unit_of(ctx, i, notes_by_q):
    """(unit key, unit type, symbol or None) for an uncovered line."""
    ln = ctx.lines[i - 1]
    s = ln.strip()
    k = ctx.kind[i - 1]
    t0 = ctx.test_at(i)
    if t0:
        return (("test", t0["a"]), "test", t0)
    if NSCLOSE.match(ln):
        return (("nsclose", i), "nsclose", None)
    f = ctx.func_at(i)
    if f and k != "comment":
        return (("func", f["id"]), "func", f)
    if f:
        return (("func", f["id"]), "func", f)
    if k == "comment":
        return (("cmt",), "cmt", None)
    t = ctx.type_at(i)
    if ctx.pp[i - 1]:
        if s.startswith("#include"):
            return (("inc",), "inc", None)
        return (("pp",), "pp", None)
    e = ctx.ns_edge(i)
    if e and re.search(r"\bnamespace\b|^}", s):
        return (("ns", e[0], e[1]["id"]), "ns" + e[0], e[1])
    if re.match(r"^(inline\s+)?namespace\b", s):
        return (("nsline", i), "nsopen", None)
    if t:
        return (("type", t["id"]), "type", t)
    if re.match(r"^(using|typedef)\b", s):
        return (("using",), "using", None)
    return (("decl",), "decl", None)


def runs_for(ctx, unc, cov):
    """Group uncovered lines into runs: consecutive (blank lines allowed) with the same unit, no covered line between."""
    runs = []
    cur = None
    last = None
    for i in unc:
        key, typ, sym = unit_of(ctx, i, None)
        gap_ok = last is not None and all(
            (ctx.lines[j - 1].strip() == "") for j in range(last + 1, i)) and not any(cov[j] for j in range(last + 1, i))
        if cur and cur["key"] == key and gap_ok and key[0] not in ("ns", "nsline"):
            cur["b"] = i
        else:
            cur = {"key": key, "typ": typ, "sym": sym, "a": i, "b": i}
            runs.append(cur)
        last = i
    # unresolved blocks: end a run of plain code after a closing brace at column 0
    split = []
    for r in runs:
        if r["typ"] == "decl" and r["b"] > r["a"]:
            a = r["a"]
            for i in range(r["a"], r["b"] + 1):
                if ctx.lines[i - 1].rstrip() in ("}", "};") and i < r["b"]:
                    split.append(dict(r, a=a, b=i))
                    a = i + 1
            if a <= r["b"]:
                split.append(dict(r, a=a, b=r["b"]))
        else:
            split.append(r)
    runs = split
    # template headers and attributes directly above a function or type join it
    merged = []
    for r in runs:
        if merged and merged[-1]["typ"] == "decl" and r["typ"] in ("func", "type") and r["a"] == merged[-1]["b"] + 1 \
                and all(ctx.lines[j - 1].strip().startswith(("template", "[[")) or ctx.lines[j - 1].strip().startswith(("class ", "typename ", ">"))
                        for j in range(merged[-1]["a"], merged[-1]["b"] + 1) if ctx.lines[j - 1].strip()):
            r["a"] = merged.pop()["a"]
        merged.append(r)
    runs = merged
    # a comment run directly above (no blank line) another run joins it
    out = []
    for r in runs:
        if out and out[-1]["typ"] == "cmt" and r["typ"] not in ("cmt",) and r["a"] == out[-1]["b"] + 1 \
                and r["typ"] in ("func", "type", "decl", "using", "nsopen", "test"):
            c = out.pop()
            r["a"] = c["a"]
            r["lead_comment"] = True
        out.append(r)
    return out


def names_in(ctx, a, b, limit=8):
    seen, out = set(), []
    for i in range(a, b + 1):
        for n, kind in ctx.occ.get(i, []):
            if n not in seen and kind in ("field", "method", "function", "constructor", "destructor", "variable",
                                          "enumerator", "type_alias", "macro", "function_template", "struct", "class",
                                          "enum", "namespace_alias", "typedef"):
                seen.add(n)
                out.append(n)
    more = len(out) - limit
    return out[:limit], max(more, 0)


def listing(names, more):
    t = ", ".join(names)
    return t + (f" and {more} more" if more else "")


def type_words(sym):
    return {"class_template": "class template"}.get(sym["kind"], sym["kind"])


def standard_function_note(sym):
    sig = sym["sig"] or ""
    m = re.match(r"^(.*?)\s*\((.*)\)\s*(const|noexcept|const noexcept)?$", sig)
    kind = {"method": "Member function", "constructor": "Constructor", "destructor": "Destructor",
            "function_template": "Function template"}.get(sym["kind"], "Function")
    if not m:
        return f"{kind} {sym['name']}."
    ret, params, _ = m.groups()
    n = len([p for p in re.split(r",(?![^<(]*[>)])", params) if p.strip()]) if params.strip() else 0
    ptxt = "no parameters" if n == 0 else (f"one parameter ({clean(params)})" if n == 1 else f"{n} parameters ({clean(params)})")
    if sym["kind"] in ("constructor", "destructor") or ret in ("void", ""):
        return f"{kind} {sym['name']} with {ptxt}; returns nothing."
    return f"{kind} {sym['name']} with {ptxt}; returns {clean(ret)}."


def describe(ctx, r, notes, first_of_type):
    typ, sym = r["typ"], r["sym"]
    a, b = r["a"], r["b"]
    lines = ctx.lines
    first = next((lines[i - 1].strip() for i in range(a, b + 1) if lines[i - 1].strip()), "")
    role = typ
    if typ == "func":
        note = notes.get(sym["q"])
        title = sym["q"].replace("(anonymous)::", "")
        title = title[4:] if title.startswith("cs::") else title
        plain = note or standard_function_note(sym)
        if r.get("part"):
            plain = "Part of " + sym["name"] + ": " + plain
        return "function", title, plain
    if typ == "test":
        body = ""
        for i in range(sym["a"] + 1, b + 1):
            if ctx.kind[i - 1] == "comment":
                body = re.sub(r"^(//+|/\*+|\*+)\s*", "", lines[i - 1].strip())
                j = i + 1
                while j <= b and ctx.kind[j - 1] == "comment" and not re.search(r"[.:]$", body):
                    body += " " + re.sub(r"^(//+|\*+)\s*", "", lines[j - 1].strip())
                    j += 1
                break
            if ctx.kind[i - 1] == "code":
                break
        tg = f" Tags: {sym['tags']}." if sym["tags"] else ""
        extra = (" " + clean(body)[:200]) if body else ""
        return "test", clean(sym["name"])[:80], f"Test case: {clean(sym['name'])}.{tg}{extra}"
    if typ == "type":
        words = type_words(sym)
        if r["a"] <= sym["a"] <= r["b"] or r.get("lead_comment") and r["b"] >= sym["a"]:
            note = notes.get(sym["q"])
            members, more = names_in(ctx, sym["a"], min(sym["b"], b), 10)
            members = [m for m in members if m != sym["name"]]
            plain = note or (f"Defines {words} {sym['name']}" + (f" with members {listing(members, more)}." if members else "."))
            return "class", f"{words} {sym['name']}", plain
        names, more = names_in(ctx, a, b)
        if all(CLOSER.match(lines[i - 1]) for i in range(a, b + 1) if lines[i - 1].strip()):
            return "members", f"End of {words} {sym['name']}", f"Closes the definition of {words} {sym['name']}."
        txt = listing(names, more) if names else clean(first)[:60]
        return "members", f"Members of {sym['name']}", f"Members of {words} {sym['name']}: {txt}."
    if typ == "inc":
        items = []
        for i in range(a, b + 1):
            m = re.match(r'\s*#\s*include\s*([<"]([^>"]+)[>"])', lines[i - 1])
            if m:
                items.append(m.group(1))
        return "include", "Includes", "Includes: " + clean(", ".join(items)) + "."
    if typ == "pp":
        dirs = [clean(lines[i - 1].strip()) for i in range(a, b + 1) if ctx.pp[i - 1] and lines[i - 1].strip().startswith("#")]
        d0 = dirs[0] if dirs else clean(first)
        if len(dirs) == 1 and d0.startswith("#pragma once"):
            return "preprocessor", "Include guard", "Preprocessor: #pragma once, the header is included only once per translation unit."
        if d0.startswith(("#if", "#endif", "#else", "#elif")) and len(dirs) == 1:
            return "preprocessor", "Conditional compilation", f"Preprocessor: {d0}, conditional compilation."
        if d0.startswith("#define"):
            return "preprocessor", "Macro", f"Preprocessor: {d0[:90]}"
        return "preprocessor", "Preprocessor", "Preprocessor: " + "; ".join(dirs[:3])[:140] + "."
    if typ == "nsopen":
        mm = next((re.match(r"^(?:inline\s+)?namespace\s*([\w:]*)", lines[i - 1].strip()) for i in range(a, b + 1)
                   if re.match(r"^(?:inline\s+)?namespace\b", lines[i - 1].strip())), None)
        nm = mm.group(1) if mm else (sym["q"] if sym else "")
        return "namespace", f"Namespace {nm}" if nm else "Anonymous namespace", (
            f"Opens namespace {nm}." if nm else "Opens an anonymous namespace: names inside are private to this file.")
    if typ == "nsclose" and sym is None:
        mm = NSCLOSE.match(lines[a - 1])
        nm = mm.group(1) if mm else ""
        return "namespace", ("End of namespace " + nm) if nm else "End of anonymous namespace", (
            f"Closes namespace {nm}." if nm else "Closes an anonymous namespace.")
    if typ in ("nsopen", "nsclose") or typ.startswith("ns"):
        nm = sym["q"].replace("cs::(anonymous)", "(anonymous)") if sym else ""
        anon = sym is None or sym["name"] == "(unnamed)"
        label = "an anonymous namespace" if anon else f"namespace {sym['q']}"
        if typ == "nsopen":
            return "namespace", "Namespace " + (sym["q"] if not anon else "(anonymous)"), f"Opens {label}."
        if typ == "nsclose":
            return "namespace", "End of namespace " + (sym["q"] if not anon else "(anonymous)"), f"Closes {label}."
    if typ == "using":
        return "using", "Using declarations", "Declares: " + clean("; ".join(lines[i - 1].strip().rstrip(";") for i in range(a, b + 1) if lines[i - 1].strip())[:160]) + "."
    if typ == "cmt":
        txt = ""
        for i in range(a, b + 1):
            t = re.sub(r"^(/\*+|\*+/?|//+!?<?|\s)+", "", lines[i - 1].strip()).strip(" */-=_#")
            if t:
                txt = t
                break
        txt = clean(txt) or "separator"
        return "comment", "Comment: " + (txt[:50] + "..." if len(txt) > 50 else txt), "Comment: " + txt[:160] + ("..." if len(txt) > 160 else "")
    if typ == "decl":
        names, more = names_in(ctx, a, b)
        if names:
            kinds = {}
            for i in range(a, b + 1):
                for n, k in ctx.occ.get(i, []):
                    kinds.setdefault(n, k)
            words = {"method": "member function", "function": "function", "field": "data member", "variable": "variable",
                     "enumerator": "enumerator", "type_alias": "type alias", "macro": "macro", "constructor": "constructor",
                     "destructor": "destructor", "function_template": "function template", "struct": "struct", "class": "class",
                     "enum": "enum", "typedef": "typedef", "namespace_alias": "namespace alias"}
            parts = [f"{words.get(kinds.get(n), 'name')} {n}" for n in names]
            return "declaration", "Declares " + (", ".join(names[:3]) + (", ..." if len(names) > 3 or more else "")), (
                "Declares " + ", ".join(parts) + (f" and {more} more" if more else "") + ".")
    code = next((x.strip() for x in (lines[i - 1] for i in range(a, b + 1)) if x.strip() and not x.strip().startswith(("//", "/*", "*"))), first)
    ms = re.match(r"^(?:template\s*<.*>\s*)?(struct|class|enum class|enum|union)\s+(\w+)\b[^;(]*(\{|$)", code)
    if ms:
        return "class", f"{ms.group(1)} {ms.group(2)}", (
            f"Defines {ms.group(1)} {ms.group(2)} (a local definition that the index does not resolve); "
            f"its members follow.")
    m = re.match(r"^(?:template\s*<.*>\s*)?(?:[\w:<>,&*\s]+?[\s&*])?(operator\s*[^\s(\w]+|\w+)\s*\([^;]*$", code)
    if m and not code.startswith(("if", "for", "while", "return", "switch")) and (code.endswith("{") or code.endswith(",") or code.endswith("(")):
        return "function", m.group(1), f"Function {m.group(1)} defined here (not resolved by the index); signature as written: {clean(code.rstrip('{ '))[:120]}."
    return "code", "Code: " + clean(code)[:50], "Code: " + clean(code)[:140]


def prov(path, a, b, sha, date):
    return {"generated_by": {"model": GEN, "prompt": "fill", "version": VERSION, "date": date},
            "inputs": {f"region:{path}:{a}-{b}": sha}, "reviewed": None}


def order_regions(regs):
    """Sort whole trees (a top-level region and its descendants) by start line; remap parent indices."""
    roots = [i for i, r in enumerate(regs) if r.get("parent") is None]
    tree = {}
    for i, r in enumerate(regs):
        root = i
        while regs[root].get("parent") is not None:
            root = regs[root]["parent"]
        tree.setdefault(root, []).append(i)
    order = sorted(roots, key=lambda i: (regs[i]["lines"][0], -regs[i]["lines"][1]))
    flat = [j for i in order for j in tree[i]]
    new = {old: n for n, old in enumerate(flat)}
    out = []
    for old in flat:
        r = dict(regs[old])
        if r.get("parent") is not None:
            r["parent"] = new[r["parent"]]
        out.append(r)
    return out


def run(knowledge, index, repo, write=True, date=None, log=print):
    date = date or datetime.date.today().isoformat()
    con = sqlite3.connect(index)
    cid = con.execute("SELECT id FROM commits ORDER BY id DESC LIMIT 1").fetchone()[0]
    paths = [r[0] for r in con.execute("SELECT path FROM files WHERE commit_id=? AND language='cpp' ORDER BY path", (cid,))]
    parts = K.read_dir(knowledge)
    before_total = after_total = added = nfiles = 0
    kinds = {}
    for path in paths:
        with open(os.path.join(repo, path), "rb") as f:
            lines = f.read().decode("utf-8", "replace").split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        rel = f"files/{path}.json"
        doc = parts.get(rel) or {"path": path}
        allr = doc.get("regions", [])
        newidx, kept = {}, []
        for i, r in enumerate(allr):
            if not _is_auto(r):
                newidx[i] = len(kept)
                kept.append(dict(r, parent=None) if r.get("parent") is None else dict(r, parent=newidx[r["parent"]]))
        regs = order_regions(kept) if kept else []
        unc, cov = uncovered(lines, regs)
        before_total += len(unc)
        ctx = FileCtx(con, cid, path, lines)
        notes = {}
        for key, e in (doc.get("symbols") or {}).items():
            if e.get("plain"):
                notes[key.split("@", 1)[0]] = e["plain"]
        new = []
        for r in runs_for(ctx, unc, cov):
            while r["a"] < r["b"] and not lines[r["b"] - 1].strip():
                r["b"] -= 1
            while r["a"] < r["b"] and not lines[r["a"] - 1].strip():
                r["a"] += 1
            kind, title, plain = describe(ctx, r, notes, None)
            block = "\n".join(lines[r["a"] - 1:r["b"]])
            sha = _h(block)
            new.append({"lines": [r["a"], r["b"]], "kind": "auto", "role": kind, "title": clean(title), "plain": plain,
                        "math": [], "parent": None, "sha256": sha, "provenance": prov(path, r["a"], r["b"], sha, date)})
            kinds[kind] = kinds.get(kind, 0) + 1
        merged = order_regions(regs + new) if (regs or new) else []
        after, _ = uncovered(lines, merged)
        after_total += len(after)
        added += len(new)
        nfiles += 1
        if write and (new or "regions" in doc):
            if merged:
                doc["regions"] = merged
            else:
                doc.pop("regions", None)
            doc.setdefault("path", path)
            parts[rel] = doc
    if write:
        K.write_dir({k: v for k, v in parts.items() if k.startswith("files/")}, knowledge)
    log(f"files {nfiles}: uncovered non-blank lines before {before_total}, after {after_total}; "
        f"auto regions {added} {dict(sorted(kinds.items()))}")
    return {"before": before_total, "after": after_total, "added": added, "kinds": kinds}


def measure(knowledge, index, repo):
    return run(knowledge, index, repo, write=False)


def _is_auto(r):
    return r.get("kind") == "auto" and ((r.get("provenance") or {}).get("generated_by") or {}).get("model") == GEN
