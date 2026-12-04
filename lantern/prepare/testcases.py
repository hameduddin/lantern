"""tests/: test cases with names and tags, what each calls, the files each reaches, reference files used."""

import os
import re

from lantern.prepare.util import is_function, write_json, write_jsonl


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


STRING_RE = re.compile(r'"((?:\\.|[^"\\])*)"|\'((?:\\.|[^\'\\])*)\'')


def build(out_dir, ix, g, s, res, build_info, log):
    d = os.path.join(out_dir, "tests")
    test_files = sorted((f for fid, f in ix.files.items() if g.cls[fid] == "test"), key=lambda f: f["path"])
    sites = {}  # (site file id, line) -> callees
    for r in ix.rels:
        if r["kind"] == "calls" and r["site_file"] is not None:
            sites.setdefault((r["site_file"], r["site_line"]), []).append(r["dst"])
    rows = []
    for f in test_files:
        cs = cases_python(ix, f) if f["language"] == "python" else cases_cpp(f, s["test_macros"])
        lines = f["text"].split("\n")
        for c in cs:
            callees = []
            if "symbol" in c:
                callees = [dst for _, _, dst in g.calls.get(c.pop("symbol"), ())]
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
            c.update({"calls": sorted({ix.symbols[x]["qualified_name"] for x in outside}),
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
