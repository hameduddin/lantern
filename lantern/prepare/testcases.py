"""tests/: test cases with names and tags, what each calls, the files each reaches, reference files used."""

import json
import os
import re

from lantern.prepare.util import is_function, is_test_path, write_json, write_jsonl


def split_args(s):
    """Top-level comma split of a macro's argument text."""
    out, depth, cur, q = [], 0, "", None
    for c in s:
        if q:
            cur += c
            if c == q and not cur.endswith("\\" + q):
                q = None
            continue
        if c in "\"'":
            q = c
        elif c in "([{<":
            depth += 1
        elif c in ")]}>":
            depth -= 1
        elif c == "," and depth == 0:
            out.append(cur.strip())
            cur = ""
            continue
        cur += c
    if cur.strip():
        out.append(cur.strip())
    return out


def body_range(lines, start):
    """(first, last) line of the braced body that opens at or after line start (1-based); None if none."""
    depth, opened = 0, False
    for no in range(start, min(len(lines), start + 5000) + 1):
        ln = re.sub(r'"(\\.|[^"\\])*"|\'(\\.|[^\'\\])*\'|//.*$', "", lines[no - 1])
        for c in ln:
            if c == "{":
                depth += 1
                opened = True
            elif c == "}":
                depth -= 1
                if opened and depth == 0:
                    return start, no
    return None


def cases_cpp(f, macros):
    text = f["text"]
    lines = text.split("\n")
    pat = re.compile(r"^\s*(" + "|".join(re.escape(m) for m in macros) + r")\s*\(")
    out = []
    for no, ln in enumerate(lines, 1):
        m = pat.match(ln)
        if not m:
            continue
        # the argument text, possibly over several lines
        buf, k = ln[m.end():], no
        while buf.count("(") + 1 > buf.count(")") and k < len(lines) and k < no + 10:
            buf += " " + lines[k]
            k += 1
        depth, end = 1, len(buf)
        for i, c in enumerate(buf):
            depth += (c == "(") - (c == ")")
            if depth == 0:
                end = i
                break
        args = split_args(buf[:end])
        strs = [re.sub(r'^"|"$', "", a) for a in args if a.startswith('"')]
        idents = [a for a in args if re.fullmatch(r"[A-Za-z_]\w*", a)]
        tags = []
        if len(strs) > 1:
            tags = re.findall(r"\[([^\]]+)\]", strs[1])
        if strs:
            name = strs[0]
        else:
            name = ".".join(idents) or buf[:end].strip()
            tags = idents[:1] if len(idents) > 1 else []
        rng = body_range(lines, no) or (no, no)
        out.append({"path": f["path"], "line": no, "end_line": rng[1], "macro": m.group(1), "name": name,
                    "tags": tags})
    return out


def cases_python(ix, f):
    out = []
    for sid, sym in ix.symbols.items():
        if sym["file_id"] == f["id"] and is_function(sym) and sym["name"].startswith("test"):
            parts = sym["qualified_name"].split(".")
            out.append({"path": f["path"], "line": sym["start_line"], "end_line": sym["end_line"], "macro": "def",
                        "name": ".".join(parts[1:]), "tags": parts[1:-1], "symbol": sid})
    return sorted(out, key=lambda c: c["line"])


def cases_facts(ix, f):
    """Test cases emitted directly as backend facts (kind='test_case') for file f."""
    out = []
    for ft in ix.facts("test_case"):
        if ft["file_id"] != f["id"]:
            continue
        try:
            payload = json.loads(ft["value"]) if ft["value"] else {}
        except ValueError:
            payload = {}
        name = payload.get("name")
        if not name:
            continue
        line = ft["line"] or payload.get("line") or 1
        end_line = payload.get("end_line") or line
        row = {
            "path": f["path"],
            "line": line,
            "end_line": end_line,
            "macro": payload.get("macro") or "test",
            "name": name,
            "tags": list(payload.get("tags") or []),
        }
        if ft["symbol_id"] is not None:
            row["symbol"] = ft["symbol_id"]
        if payload.get("callees"):
            row["_callee_keys"] = list(payload["callees"])
        out.append(row)
    return sorted(out, key=lambda c: (c["line"], c["name"]))


def cases_of(ix, f, s):
    """Single dispatch for test cases in file f: backend test_case facts first, else Python or C/C++ scanners."""
    fact_cases = cases_facts(ix, f)
    if fact_cases:
        return fact_cases
    if f["language"] == "python":
        return cases_python(ix, f)
    if f["language"] in ("c", "cpp"):
        return cases_cpp(f, s["test_macros"])
    return []


def generated_symbols(files, symbols, s):
    """Symbols a C or C++ test macro generates ({symbol id: case}): in a test file, those that start or are named
    on a case's macro line, and their members (gtest's *_Test classes, TestBody, test_info_; Catch2's internal
    functions). They are shown as their case, never as symbols of their own. files: dicts with id, path,
    language, text; symbols: dicts with id, file_id, start_line, name_line, parent_id."""
    out = {}
    by_file = {}
    for sym in symbols:
        by_file.setdefault(sym["file_id"], []).append(sym)
    for f in files:
        if f["language"] not in ("c", "cpp") or not is_test_path(f["path"], s) or f["id"] not in by_file:
            continue
        lines = {c["line"]: c for c in cases_cpp(f, s["test_macros"])}
        if not lines:
            continue
        syms = by_file[f["id"]]
        for sym in syms:
            c = lines.get(sym["start_line"]) or lines.get(sym["name_line"])
            if c:
                out[sym["id"]] = c
        grew = True
        while grew:
            grew = False
            for sym in syms:
                if sym["id"] not in out and sym["parent_id"] in out:
                    out[sym["id"]] = out[sym["parent_id"]]
                    grew = True
    return out


def generated(ix, s):
    """{symbol id: case name} of an index (lantern.prepare.util.IndexView); see generated_symbols."""
    syms = [dict(v, id=k) for k, v in ix.symbols.items()]
    return {k: c["name"] for k, c in generated_symbols(ix.files.values(), syms, s).items()}


STRING_RE = re.compile(r'"((?:\\.|[^"\\])*)"|\'((?:\\.|[^\'\\])*)\'')


def build(out_dir, ix, g, s, res, build_info, log):
    d = os.path.join(out_dir, "tests")
    test_files = sorted((f for fid, f in ix.files.items() if g.cls[fid] == "test"), key=lambda f: f["path"])
    fact_fids = {ft["file_id"] for ft in ix.facts("test_case") if ft["file_id"] is not None}
    scan_files = sorted(
        (f for fid, f in ix.files.items() if g.cls[fid] == "test" or fid in fact_fids),
        key=lambda f: f["path"],
    )
    key_to_id = {sym["key"]: sid for sid, sym in ix.symbols.items()}
    sites = {}  # (site file id, line) -> callees
    for r in ix.rels:
        if r["kind"] == "calls" and r["site_file"] is not None:
            sites.setdefault((r["site_file"], r["site_line"]), []).append(r["dst"])
    gen = generated(ix, s)
    gen_by_case = {}
    for sid, name in gen.items():
        gen_by_case.setdefault((ix.sym_path(sid), name), set()).add(ix.symbols[sid]["qualified_name"])
    rows = []
    for f in scan_files:
        cs = cases_of(ix, f, s)
        lines = f["text"].split("\n")
        for c in cs:
            callees = []
            if "symbol" in c:
                callees = [dst for _, _, dst in g.calls.get(c.pop("symbol"), ())]
            for dst_key in c.pop("_callee_keys", ()):
                dst_id = key_to_id.get(dst_key)
                if dst_id is not None:
                    callees.append(dst_id)
            for line in range(c["line"], c["end_line"] + 1):
                callees += sites.get((f["id"], line), [])
            direct = []
            for dst in callees:
                if dst not in direct:
                    direct.append(dst)
            outside = [x for x in direct if g.cls[ix.symbols[x]["file_id"]] != "test"]
            reached = g.reach(direct, limit=5000)
            reached_files = sorted({ix.sym_path(x) for x in reached if g.cls[ix.symbols[x]["file_id"]] != "test"})
            refs = set()
            for line in lines[c["line"] - 1:c["end_line"]]:
                for m in STRING_RE.finditer(line):
                    t = m.group(1) or m.group(2) or ""
                    if ("/" in t or res.ext_re.search(t)) and " " not in t and len(t) < 200:
                        target, how, _ = res.path(t, os.path.dirname(f["path"]))
                        if target:
                            refs.add(target)
            c["symbols"] = sorted(gen_by_case.get((c["path"], c["name"]), ()))  # generated by the macro
            virt = {o for x in direct for o in g.dispatch(x)} - set(direct)
            c.update({"calls": sorted({ix.symbols[x]["qualified_name"] for x in outside}),
                      "calls_virtual": sorted({ix.symbols[x]["qualified_name"] for x in virt
                                               if g.cls[ix.symbols[x]["file_id"]] != "test"}),
                      "calls_in_tests": sorted({ix.symbols[x]["qualified_name"] for x in direct if x not in outside}),
                      "reaches_files": reached_files, "reference_files": sorted(refs)})
            rows.append(c)
    rows.sort(key=lambda c: (c["path"], c["line"]))
    write_jsonl(os.path.join(d, "cases.jsonl"), rows)
    ctest = (build_info or {}).get("ctest") or []
    per_file = {}
    for c in rows:
        e = per_file.setdefault(c["path"], {"cases": 0, "tags": set()})
        e["cases"] += 1
        e["tags"].update(c["tags"])
    write_json(os.path.join(d, "summary.json"), {
        "test_files": len(test_files), "cases": len(rows),
        "per_file": {p: {"cases": e["cases"], "tags": sorted(e["tags"])} for p, e in sorted(per_file.items())},
        "ctest_tests": len(ctest),
        "rule": "test files match [prepare] tests; C and C++ cases start at a [prepare] test_macros call, Python "
                "cases are functions named test*; calls are the index's call sites inside the case body",
    })
    log(f"tests: {len(test_files)} test files, {len(rows)} cases, {len(ctest)} CTest tests")
    return rows
