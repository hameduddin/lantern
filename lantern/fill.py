"""'lantern fill-regions': give every line of every indexed C++ file a region with a note.

Deterministic. For each file the lines not covered by any region are grouped into units taken from
the index (functions, classes, includes, using-declarations, declaration groups) and written as
top-level regions of kind "auto" into the knowledge file, with provenance generated_by "lantern
fill-regions". Written regions keep their text and are never replaced; earlier auto regions are
replaced on every run, so the command can be repeated after notes were added.

Rules that every run follows (docs/knowledge-pipeline.md, "Code regions"):

1. A note says something the line does not: it never repeats the code text and never repeats the title.
2. Comment blocks are not regions of their own. A comment joins the region it describes by extending
   it: normally the next region; a comment that sits directly under a region and is followed by a
   blank line joins the previous one.
3. The file preamble (leading includes, defines, using-declarations, forward declarations, the
   comments among them) is one region titled "Preamble".
4. Namespace openers join the first region after them, namespace closers and lone closing braces the
   region before; blank lines never form regions. Written regions are extended the same way (their
   first or last partition children with them), so a written note keeps its meaning.
5. A region whose note is still generated has kind "auto"; a written note replaces it with another kind.

Coverage rule used for measuring: a line is covered when a region contains it; blank lines are
covered; a line holding only closing brackets or braces directly after a covered line is covered.
"""

import ast
import datetime
import hashlib
import json
import os
import re
import sqlite3

from lantern import knowledge as K
from lantern import comments
from lantern.config import resolve_config
from lantern.kinds import FUNCTION_KINDS_SET as FUNC, TYPE_NOTE_KINDS_SET as TYPE
from lantern.prepare.util import is_test_path, settings

VERSION = "1"
GEN = "lantern fill-regions"
BT = chr(96)  # a backtick: generated text writes code names as code
CLOSER = re.compile(r"^\s*[})\]]+[\s;,)]*((?://|#).*)?$")
DASH = {0x2014: "-", 0x2013: "-"}


def _h(s):
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def clean(t):
    """Text that quotes the code must not trip the validator: no dashes, no [[ref]] syntax."""
    t = t.translate(DASH).replace("[[", "[ [").replace("]]", "] ]")
    return re.sub(r"\s+", " ", t).strip()


def scan_lines(lines, path):
    """Per line: 'blank', 'comment' (only a comment) or 'code', by the file's type (lantern/comments.py); and
    which code lines are preprocessor lines (types with a C preprocessor)."""
    from lantern import comments

    kind = comments.scan(lines, path)
    has_pp = comments.spec(path).get("preprocessor")
    pp, in_pp = [], False
    for k, ln in zip(kind, lines):
        s = ln.strip()
        is_pp = bool(has_pp) and k == "code" and (in_pp or s.startswith("#"))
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


_RS_RAW_STR = re.compile(r'(?:[bc])?r(#*)"')
_RS_CHAR = re.compile(r"b?'(?:\\(?:u\{[0-9A-Fa-f_]+\}|x[0-9A-Fa-f]{2}|.)|[^'\\])'")


def _scan_rust_line(line, str_state, block_depth):
    """Strip Rust strings, raw strings, char literals, and comments from one line.
    Returns (code_text, str_state, block_depth) left open at end of line."""
    code = []
    i, n = 0, len(line)
    while i < n:
        if str_state is not None:
            delim, is_raw = str_state
            if is_raw:
                j = line.find(delim, i)
                if j < 0:
                    break
                i = j + len(delim)
                str_state = None
            else:
                ch = line[i]
                if ch == "\\":
                    i += 2
                elif ch == '"':
                    i += 1
                    str_state = None
                else:
                    i += 1
            continue
        if block_depth > 0:
            if line[i:i + 2] == "/*":
                block_depth += 1
                i += 2
            elif line[i:i + 2] == "*/":
                block_depth -= 1
                i += 2
            else:
                i += 1
            continue
        ch = line[i]
        if ch == "/" and line[i:i + 2] == "//":
            break
        if ch == "/" and line[i:i + 2] == "/*":
            block_depth = 1
            i += 2
            continue
        if ch in ("r", "b", "c") and (i == 0 or not (line[i - 1].isalnum() or line[i - 1] == "_")):
            rm = _RS_RAW_STR.match(line, i)
            if rm:
                str_state = ('"' + rm.group(1), True)
                i = rm.end()
                continue
        if ch == "'" or (ch == "b" and line[i:i + 2] == "b'" and (i == 0 or not (line[i - 1].isalnum() or line[i - 1] == "_"))):
            cm = _RS_CHAR.match(line, i)
            if cm:
                i = cm.end()
                continue
        if ch == '"':
            str_state = ('"', False)
            i += 1
            continue
        code.append(ch)
        i += 1
    return "".join(code), str_state, block_depth


def _scan_rust(lines, kinds):
    """Classify Rust structural lines (1-based line sets): uses/mod decls, inner/outer attributes,
    inline mod openers, and non-empty impl headers."""
    uses, inner_attrs, outer_attrs, mod_opens, impl_headers = set(), set(), set(), set(), set()
    n = len(lines)
    in_str = [False] * n
    ends_in_str = [False] * n
    code_of = [""] * n
    str_state, block_depth = None, 0
    for idx_line, ln in enumerate(lines):
        in_str[idx_line] = str_state is not None
        code_of[idx_line], str_state, block_depth = _scan_rust_line(ln, str_state, block_depth)
        ends_in_str[idx_line] = str_state is not None

    def _next_code_line(start_idx):
        for j in range(start_idx, n):
            if kinds[j] == "code" and not in_str[j] and lines[j].strip():
                return lines[j].strip()
        return ""

    i = 0
    while i < n:
        if kinds[i] != "code" or in_str[i]:
            i += 1
            continue
        s = lines[i].strip()
        # Inner attribute: #![...]
        if s.startswith("#!["):
            depth = 0
            j = i
            while j < n:
                if kinds[j] == "code":
                    inner_attrs.add(j + 1)
                    code = code_of[j]
                    depth += code.count("[") - code.count("]")
                    if depth <= 0 and not ends_in_str[j]:
                        break
                j += 1
            i = j + 1
            continue
        # Outer attribute: #[...]
        if s.startswith("#["):
            depth = 0
            j = i
            while j < n:
                if kinds[j] == "code":
                    outer_attrs.add(j + 1)
                    code = code_of[j]
                    depth += code.count("[") - code.count("]")
                    if depth <= 0 and not ends_in_str[j]:
                        break
                j += 1
            i = j + 1
            continue
        # use ...; or extern crate ...; (possibly multi-line)
        if re.match(r"^(?:pub(?:\([^)]*\))?\s+)?(?:use|extern\s+crate)\b", s):
            j = i
            while j < n:
                if kinds[j] == "code":
                    uses.add(j + 1)
                    if ";" in code_of[j]:
                        break
                j += 1
            i = j + 1
            continue
        # External module declaration: mod foo;
        if re.match(r"^(?:pub(?:\([^)]*\))?\s+)?mod\s+\w+\s*;", s):
            uses.add(i + 1)
            i += 1
            continue
        # Inline module opener: mod foo { (only when body is non-empty)
        if re.match(r"^(?:pub(?:\([^)]*\))?\s+)?mod\s+\w+\s*\{\s*(?://.*)?$", s):
            if not _next_code_line(i + 1).startswith("}"):
                mod_opens.add(i + 1)
            i += 1
            continue
        # impl header: [unsafe] impl ... { (only when body is non-empty and header does not close on same line)
        if re.match(r"^(?:unsafe\s+)?impl\b", s):
            j = i
            hdr = []
            opened = False
            closed_same = False
            while j < n:
                if kinds[j] == "code":
                    hdr.append(j + 1)
                    code = code_of[j]
                    if "{" in code:
                        opened = True
                        after = code.split("{", 1)[1]
                        if "}" in after:
                            closed_same = True
                        break
                    if ";" in code:
                        break
                j += 1
            if opened and not closed_same and not _next_code_line(j + 1).startswith("}"):
                impl_headers.update(hdr)
            i = j + 1
            continue
        i += 1
    return uses, inner_attrs, outer_attrs, mod_opens, impl_headers


def _load_fact_tests(con, cid, fid):
    """Load test_case facts for a file from the index facts table (generic across backends)."""
    out = []
    try:
        rows = con.execute(
            "SELECT line, value FROM facts WHERE commit_id=? AND file_id=? AND kind='test_case' ORDER BY line",
            (cid, fid),
        ).fetchall()
    except sqlite3.OperationalError:
        return out
    for ln, val in rows:
        try:
            payload = json.loads(val) if val else {}
        except ValueError:
            payload = {}
        name = payload.get("name")
        if not name:
            continue
        a = ln or payload.get("line") or 1
        b = payload.get("end_line") or a
        out.append({"a": a, "b": b, "name": name, "tags": list(payload.get("tags") or []),
                    "macro": payload.get("macro") or "test"})
    return out


_RUST_TEST_ATTR = re.compile(r"^\s*#\[\s*(?:[\w:]+::)?test(?:\s*\(|\s*\])")


def _find_rust_tests(lines, kinds, syms, outer_attrs):
    """Fallback Rust #[test] detector when no test_case facts are present in the index."""
    out = []
    for s in syms:
        if s["kind"] not in FUNC or not s["defd"] or not s["a"] or not s["b"]:
            continue
        a = s["a"]
        found = False
        # Check the symbol's own start line and contiguous attribute lines directly above it
        if _RUST_TEST_ATTR.match(lines[a - 1]):
            found = True
        else:
            j = a - 1
            while j >= 1:
                if not lines[j - 1].strip() or kinds[j - 1] == "comment":
                    j -= 1
                    continue
                if j in outer_attrs:
                    if _RUST_TEST_ATTR.match(lines[j - 1]):
                        found = True
                    j -= 1
                    continue
                break
        if found:
            out.append({"a": a, "b": s["b"], "name": s["name"], "tags": [], "macro": "#[test]"})
    return out


class FileCtx:
    def __init__(self, con, cid, path, lines, test_macros=None, lang="cpp"):
        self.path, self.lines, self.lang = path, lines, lang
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
        self.kind, self.pp = scan_lines(lines, path)
        self.rs_uses = set()
        self.rs_inner_attrs = set()
        self.rs_outer_attrs = set()
        self.rs_mod_opens = set()
        self.rs_impl_headers = set()
        if lang == "rust":
            (self.rs_uses, self.rs_inner_attrs, self.rs_outer_attrs,
             self.rs_mod_opens, self.rs_impl_headers) = _scan_rust(lines, self.kind)
        fact_tests = _load_fact_tests(con, cid, fid)
        if fact_tests:
            self.tests = fact_tests
        elif test_macros and lang in ("cpp", "c"):
            self.tests = find_tests(path, lines, test_macros)
        elif lang == "rust":
            self.tests = _find_rust_tests(lines, self.kind, self.syms, self.rs_outer_attrs)
        else:
            self.tests = []
        self.go_imports = set()
        if lang == "go":
            i_ln = 0
            n_ln = len(lines)
            while i_ln < n_ln:
                if self.kind[i_ln] == "code" and re.match(r"^import\s*\(", lines[i_ln].strip()):
                    j_ln = i_ln
                    while j_ln < n_ln:
                        self.go_imports.add(j_ln + 1)
                        if ")" in lines[j_ln].split("//", 1)[0]:
                            break
                        j_ln += 1
                    i_ln = j_ln + 1
                else:
                    i_ln += 1
        self.ts_imports = set()
        if lang in ("typescript", "javascript"):
            i_ln = 0
            n_ln = len(lines)
            while i_ln < n_ln:
                s_ln = lines[i_ln].strip()
                if self.kind[i_ln] == "code" and re.match(r"^import\b", s_ln):
                    j_ln = i_ln
                    if "{" in s_ln and "}" not in s_ln:
                        while j_ln < n_ln:
                            self.ts_imports.add(j_ln + 1)
                            if "}" in lines[j_ln].split("//", 1)[0]:
                                break
                            j_ln += 1
                    else:
                        self.ts_imports.add(i_ln + 1)
                    i_ln = j_ln + 1
                else:
                    i_ln += 1
        self.cfg_sections = []
        if lang in ("toml", "json", "yaml"):
            parent_ids = {s["parent"] for s in self.syms if s["parent"] is not None}
            n_ln = len(lines)
            root_wrappers = {
                s["id"] for s in self.syms
                if s["parent"] is None and s["id"] in parent_ids
                and (s["kind"] == "module" or (s["a"] == 1 and s["b"] >= n_ln))
            }
            for s in self.syms:
                if s["id"] in root_wrappers:
                    continue
                is_top = s["parent"] is None or s["parent"] in root_wrappers
                is_section = s["kind"] in ("namespace", "struct", "class", "module")
                if is_top and (s["b"] > s["a"] or is_section):
                    self.cfg_sections.append(s)
                elif is_section and s["b"] >= s["a"]:
                    if not any(prev["a"] <= s["a"] and s["b"] <= prev["b"] for prev in self.cfg_sections):
                        self.cfg_sections.append(s)
        self.py_imports = set()
        self.py_mod_doc = set()
        self.py_decorators = set()
        if lang == "python":
            try:
                tree = ast.parse("\n".join(lines))
                if tree.body and isinstance(tree.body[0], ast.Expr):
                    val = tree.body[0].value
                    if isinstance(val, ast.Constant) and isinstance(val.value, str):
                        da = tree.body[0].lineno
                        db = getattr(tree.body[0], "end_lineno", da) or da
                        self.py_mod_doc.update(range(da, db + 1))
                for node in tree.body:
                    if isinstance(node, (ast.Import, ast.ImportFrom)):
                        ia = node.lineno
                        ib = getattr(node, "end_lineno", ia) or ia
                        self.py_imports.update(range(ia, ib + 1))
                for node in ast.walk(tree):
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.decorator_list:
                        for dec in node.decorator_list:
                            da = dec.lineno
                            db = getattr(dec, "end_lineno", da) or da
                            self.py_decorators.update(range(da, db + 1))
            except SyntaxError:
                pass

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


NSCLOSE = re.compile(r"^\s*\}\s*(?://|/\*)\s*(?:end\s+)?namespace\b\s*([\w:]*)")


def find_tests(path, lines, macros):
    """Test cases from [prepare] test_macros, read as lantern prepare reads them (tests/cases.jsonl)."""
    from lantern.prepare.testcases import cases_cpp

    return [{"a": c["line"], "b": c["end_line"], "name": c["name"], "tags": c["tags"], "macro": c["macro"]}
            for c in cases_cpp({"path": path, "text": "\n".join(lines)}, macros)]


def unit_of(ctx, i, notes_by_q):
    """(unit key, unit type, symbol or None) for an uncovered line."""
    ln = ctx.lines[i - 1]
    s = ln.strip()
    k = ctx.kind[i - 1]
    if ctx.lang in ("toml", "json", "yaml"):
        if k == "comment":
            return (("cmt",), "cmt", None)
        for sec in ctx.cfg_sections:
            if sec["a"] <= i <= sec["b"]:
                return (("cfg", sec["id"]), "cfg", sec)
        return (("cfg_top",), "cfg_top", None)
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
    if ctx.lang == "python":
        if i in ctx.py_imports:
            return (("inc",), "inc", None)
        if i in ctx.py_mod_doc:
            return (("cmt",), "cmt", None)
    if k == "comment":
        return (("cmt",), "cmt", None)
    if ctx.lang == "rust":
        if i in ctx.rs_uses or i in ctx.rs_inner_attrs:
            return (("inc",), "inc", None)
        if i in ctx.rs_mod_opens or i in ctx.rs_impl_headers:
            return (("nsline", i), "nsopen", None)
    if ctx.lang == "go":
        if i in ctx.go_imports or re.match(r"^(?:package|import)\b", s):
            return (("inc",), "inc", None)
    if ctx.lang == "swift":
        if re.match(r"^(?:@\w+(?:\([^)]*\))?\s+)*(?:(?:public|internal|private|fileprivate|package)\s+)?import\b", s):
            return (("inc",), "inc", None)
    if ctx.lang in ("typescript", "javascript"):
        if i in ctx.ts_imports or re.match(r"^import\b", s):
            return (("inc",), "inc", None)
    if ctx.lang == "java":
        if re.match(r"^(?:package|import)\b", s):
            return (("inc",), "inc", None)
        # package-info.java annotations preceding a `package ...;` declaration
        if s.startswith("@") and not ctx.type_at(i):
            for nxt in range(i, min(len(ctx.lines), i + 10)):
                ns = ctx.lines[nxt].strip()
                if ns.startswith("package "):
                    return (("inc",), "inc", None)
                if ns and not ns.startswith(("@", "//", "/*", "*")):
                    break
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


def project_namespace(con, cid):
    """'ns::' when one top-level namespace holds at least half of the project's named symbols (titles of
    generated notes drop it, as every reader of the project knows it); else ''."""
    tops = [r[0] for r in con.execute(
        "SELECT DISTINCT qualified_name FROM symbols WHERE commit_id=? AND kind='namespace' "
        "AND qualified_name NOT LIKE '%::%'", (cid,))]
    total = con.execute("SELECT COUNT(*) FROM symbols WHERE commit_id=? AND kind!='namespace'", (cid,)).fetchone()[0]
    best, n = "", 0
    for ns in tops:
        pre = ns + "::"  # exact, case-sensitive prefix (LIKE would treat _ as a wildcard and ignore case)
        c = con.execute("SELECT COUNT(*) FROM symbols WHERE commit_id=? AND kind!='namespace' "
                        "AND substr(qualified_name, 1, ?) = ?", (cid, len(pre), pre)).fetchone()[0]
        if c > n:
            best, n = ns, c
    return best + "::" if total and n * 2 >= total else ""


def project_header_test(paths):
    """A test for <include> paths that name one of the project's own files: a path suffix of at least two
    parts (dir/file.h), so a bare <config.h> of some library is not taken for the project's own."""
    suffixes = set()
    for p in paths:
        parts = p.split("/")
        for i in range(len(parts) - 1):
            suffixes.add("/".join(parts[i:]))
    return lambda h: "/" in h and h in suffixes


def runs_for(ctx, unc, cov):
    """Group uncovered lines into runs: consecutive (blank lines allowed) with the same unit, no covered line between."""
    runs = []
    cur = None
    last = None
    for i in unc:
        key, typ, sym = unit_of(ctx, i, None)
        gap_ok = last is not None and all(
            (ctx.lines[j - 1].strip() == "") for j in range(last + 1, i)) and not any(cov[j] for j in range(last + 1, i))
        if key[0] == "cmt" and last is not None and last + 1 != i:
            gap_ok = False  # a comment block ends at a blank line
        if cur and cur["key"] == key and gap_ok and key[0] not in ("ns", "nsline"):
            cur["b"] = i
        else:
            cur = {"key": key, "typ": typ, "sym": sym, "a": i, "b": i}
            runs.append(cur)
        last = i
    if ctx.lang in ("toml", "json", "yaml"):
        return runs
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
    # template headers, attributes and Python decorators directly above a function or type join it
    merged = []
    for r in runs:
        if merged and merged[-1]["typ"] == "decl":
            if ctx.lang == "rust":
                gap_blank = r["a"] > merged[-1]["b"] and all(
                    not ctx.lines[j - 1].strip() for j in range(merged[-1]["b"] + 1, r["a"]))
                if r["typ"] in ("func", "type", "test", "nsopen", "inc") and gap_blank:
                    is_hdr = all(j in ctx.rs_outer_attrs
                                 for j in range(merged[-1]["a"], merged[-1]["b"] + 1) if ctx.lines[j - 1].strip())
                    if is_hdr:
                        r["a"] = merged.pop()["a"]
            elif r["typ"] in ("func", "type", "test") and r["a"] == merged[-1]["b"] + 1:
                if ctx.lang == "python":
                    is_hdr = all(j in ctx.py_decorators or ctx.lines[j - 1].strip().startswith("@")
                                 for j in range(merged[-1]["a"], merged[-1]["b"] + 1) if ctx.lines[j - 1].strip())
                elif ctx.lang in ("swift", "java"):
                    is_hdr = all(ctx.lines[j - 1].strip().startswith("@")
                                 for j in range(merged[-1]["a"], merged[-1]["b"] + 1) if ctx.lines[j - 1].strip())
                else:
                    is_hdr = all(ctx.lines[j - 1].strip().startswith(("template", "[[")) or ctx.lines[j - 1].strip().startswith(("class ", "typename ", ">"))
                                 for j in range(merged[-1]["a"], merged[-1]["b"] + 1) if ctx.lines[j - 1].strip())
                if is_hdr:
                    r["a"] = merged.pop()["a"]
        merged.append(r)
    return merged


def names_in(ctx, a, b, limit=8):
    seen, out = set(), []
    for i in range(a, b + 1):
        for n, kind in ctx.occ.get(i, []):
            if n not in seen and kind in ("field", "method", "function", "constructor", "destructor", "variable",
                                          "enumerator", "type_alias", "macro", "function_template", "struct", "class",
                                          "enum", "trait", "namespace_alias", "typedef"):
                seen.add(n)
                out.append(n)
    more = len(out) - limit
    return out[:limit], max(more, 0)


def listing(names, more):
    t = ", ".join(names)
    return t + (f" and {more} more" if more else "")


def type_words(sym):
    return {"class_template": "class template"}.get(sym["kind"], sym["kind"])


def _article(word):
    w = (word or "").strip().lower()
    if w.startswith("union"):
        return "A"
    return "An" if w[:1] in "aeiou" else "A"


def _rust_balanced_group(s, pos, open_ch, close_ch):
    """Read a balanced delimited group starting at s[pos]; returns (inner, end_pos) or (None, pos)."""
    if pos >= len(s) or s[pos] != open_ch:
        return None, pos
    depth = 0
    i = pos
    while i < len(s):
        if open_ch == "<" and s[i:i + 2] == "->":
            i += 2
            continue
        if s[i] == open_ch:
            depth += 1
        elif s[i] == close_ch:
            depth -= 1
            if depth == 0:
                return s[pos + 1:i], i + 1
        i += 1
    return None, pos


def _split_top_commas(text):
    """Split a Rust parameter list on top-level commas, respecting nested (), [], {}, <>."""
    out, cur, depth = [], [], 0
    i, n = 0, len(text)
    while i < n:
        if text[i:i + 2] == "->":
            cur.append("->")
            i += 2
            continue
        ch = text[i]
        if ch in "([{<":
            depth += 1
            cur.append(ch)
        elif ch in ")]}>":
            depth = max(0, depth - 1)
            cur.append(ch)
        elif ch == "," and depth == 0:
            part = "".join(cur).strip()
            if part:
                out.append(part)
            cur = []
        else:
            cur.append(ch)
        i += 1
    part = "".join(cur).strip()
    if part:
        out.append(part)
    return out


_RUST_QUAL_RE = re.compile(
    r"^(?:pub(?:\([^)]*\))?|default|const|async|unsafe|extern(?:\s+\"[^\"]*\")?)\s+"
)
_RUST_SELF_RE = re.compile(r"^(?:&(?:'\w+\s+)?)?(?:mut\s+)?self(?:\s*:\s*.+)?$")


def _rust_function_note(sig, kind):
    """Summarize a Rust function or method signature in plain English."""
    s = re.sub(r"\s+", " ", sig).strip()
    while s.startswith("#["):
        _, end = _rust_balanced_group(s, 1, "[", "]")
        if end == 1:
            break
        s = s[end:].lstrip()
    while True:
        m = _RUST_QUAL_RE.match(s)
        if not m:
            break
        s = s[m.end():]
    m_fn = re.match(r"^fn\s+(?:r#)?\w+\s*", s)
    if m_fn:
        s = s[m_fn.end():]
        if s.startswith("<"):
            _, end = _rust_balanced_group(s, 0, "<", ">")
            if end > 0:
                s = s[end:].lstrip()
    art = _article(kind)
    if not s.startswith("("):
        return f"{art} {kind}."
    params_raw, end = _rust_balanced_group(s, 0, "(", ")")
    if params_raw is None:
        return f"{art} {kind}."
    plist = _split_top_commas(params_raw)
    if plist and _RUST_SELF_RE.match(plist[0]):
        plist = plist[1:]
    n = len(plist)
    takes = "takes no parameters" if n == 0 else ("takes one parameter" if n == 1 else f"takes {n} parameters")
    rest = s[end:].strip()
    ret = ""
    if rest.startswith("->"):
        ret = rest[2:].strip()
        ret = re.split(r"\bwhere\b|\{|;", ret, maxsplit=1)[0].strip()
    if not ret or ret == "()":
        return f"{art} {kind} that {takes} and returns nothing."
    return f"{art} {kind} that {takes} and returns a value."


def _strip_java_annotations(s):
    """Strip Java annotations (`@Anno`, `@pkg.Anno(...)` with balanced parens/strings) from `s`."""
    out = []
    i, n = 0, len(s)
    while i < n:
        ch = s[i]
        if ch in ('"', "'"):
            q = ch
            j = i + 1
            while j < n and s[j] != q:
                j += 2 if s[j] == "\\" else 1
            out.append(s[i:j + 1])
            i = j + 1
            continue
        if ch == "@" and not re.match(r"@\s*interface\b", s[i:]):
            j = i + 1
            while j < n and (s[j].isalnum() or s[j] in ("_", "$", ".")):
                j += 1
            while j < n and s[j].isspace():
                j += 1
            if j < n and s[j] == "(":
                _, end = _rust_balanced_group(s, j, "(", ")")
                j = end if end > j else j + 1
            out.append(" ")
            i = j
            continue
        out.append(ch)
        i += 1
    return " ".join("".join(out).split()).strip()


def _java_function_note(sig, kind, sym_kind):
    """Summarize a Java method or constructor signature in plain English."""
    cleaned = _strip_java_annotations(sig)
    # Find the parameter list `(...)` at depth 0 (skipping leading `<...>` generics)
    i, n = 0, len(cleaned)
    paren_at = -1
    while i < n:
        c = cleaned[i]
        if c == "<":
            _, end = _rust_balanced_group(cleaned, i, "<", ">")
            i = end if end > i else i + 1
            continue
        if c == "(":
            paren_at = i
            break
        i += 1
    art = _article(kind)
    if paren_at < 0:
        if sym_kind == "constructor":
            return "A constructor."
        return f"{art} {kind}."
    params_raw, _ = _rust_balanced_group(cleaned, paren_at, "(", ")")
    if params_raw is None:
        return f"{art} {kind}."
    plist = _split_top_commas(params_raw)
    pn = len(plist)
    takes = "takes no parameters" if pn == 0 else ("takes one parameter" if pn == 1 else f"takes {pn} parameters")
    # Return type lives before the method name (last word in `cleaned[:paren_at]`)
    prefix = cleaned[:paren_at].strip()
    before_name = re.sub(r"[A-Za-z_$][A-Za-z0-9_$]*\s*$", "", prefix).strip()
    if sym_kind == "constructor" or re.search(r"\bvoid\b", before_name):
        return f"{art} {kind} that {takes} and returns nothing."
    return f"{art} {kind} that {takes} and returns a value."


def _swift_function_note(sig, kind, sym_kind):
    """Summarize a Swift func/init/deinit signature in plain English."""
    cleaned = _strip_java_annotations(sig)
    if sym_kind == "destructor" or re.match(r"^(?:\w+\s+)*deinit\b", cleaned):
        return "A destructor that takes no parameters and returns nothing."
    i, n = 0, len(cleaned)
    paren_at = -1
    while i < n:
        c = cleaned[i]
        if c == "<":
            _, end = _rust_balanced_group(cleaned, i, "<", ">")
            i = end if end > i else i + 1
            continue
        if c == "(":
            paren_at = i
            break
        i += 1
    art = _article(kind)
    if paren_at < 0:
        return f"{art} {kind}."
    params_raw, end = _rust_balanced_group(cleaned, paren_at, "(", ")")
    if params_raw is None:
        return f"{art} {kind}."
    plist = _split_top_commas(params_raw)
    pn = len(plist)
    takes = "takes no parameters" if pn == 0 else ("takes one parameter" if pn == 1 else f"takes {pn} parameters")
    if sym_kind == "constructor":
        return f"{art} {kind} that {takes} and returns nothing."
    rest = cleaned[end:].strip()
    m_ret = re.search(r"->\s*([^\{;]+)", rest)
    ret = re.split(r"\bwhere\b", m_ret.group(1), maxsplit=1)[0].strip() if m_ret else ""
    if not ret or ret in ("Void", "()"):
        return f"{art} {kind} that {takes} and returns nothing."
    return f"{art} {kind} that {takes} and returns a value."


def _ts_function_note(sig, kind, sym_kind):
    """Summarize a TypeScript or JavaScript function/method signature in plain English."""
    cleaned = _strip_java_annotations(sig)
    i, n = 0, len(cleaned)
    paren_at = -1
    while i < n:
        c = cleaned[i]
        if c == "<":
            _, end = _rust_balanced_group(cleaned, i, "<", ">")
            i = end if end > i else i + 1
            continue
        if c == "(":
            paren_at = i
            break
        i += 1
    art = _article(kind)
    if paren_at < 0:
        return f"{art} {kind}."
    params_raw, end = _rust_balanced_group(cleaned, paren_at, "(", ")")
    if params_raw is None:
        return f"{art} {kind}."
    plist = _split_top_commas(params_raw)
    pn = len(plist)
    takes = "takes no parameters" if pn == 0 else ("takes one parameter" if pn == 1 else f"takes {pn} parameters")
    if sym_kind == "constructor":
        return f"{art} {kind} that {takes} and returns nothing."
    rest = cleaned[end:].strip()
    m_ret = re.match(r"^:\s*([^\{;=]+)", rest)
    if m_ret:
        ret = m_ret.group(1).strip()
        if ret in ("void", "Promise<void>"):
            return f"{art} {kind} that {takes} and returns nothing."
        return f"{art} {kind} that {takes} and returns a value."
    return f"{art} {kind} that {takes}."


def standard_function_note(sym, lang="cpp"):
    """A note for a function without a written one: what the signature says in words, not its text."""
    sig = (sym["sig"] or "").strip()
    kind = {"method": "member function", "constructor": "constructor", "destructor": "destructor",
            "function_template": "function template"}.get(sym["kind"], "function")
    if lang == "rust":
        return _rust_function_note(sig, kind)
    if lang == "swift":
        return _swift_function_note(sig, kind, sym["kind"])
    if lang in ("typescript", "javascript"):
        return _ts_function_note(sig, kind, sym["kind"])
    art = _article(kind)
    if lang == "go":
        m = re.match(r"^func\s*(?:\([^)]*\)\s*)?\w+(?:\[[^\]]*\])?\s*\(([^)]*)\)\s*(.*)$", sig)
        if not m:
            return f"{art} {kind}."
        params, ret = m.groups()
        plist = [p.strip() for p in re.split(r",(?![^(\[]*[)\]])", params) if p.strip()] if params.strip() else []
        n = len(plist)
        takes = "takes no parameters" if n == 0 else ("takes one parameter" if n == 1 else f"takes {n} parameters")
        if ret.strip():
            return f"{art} {kind} that {takes} and returns a value."
        return f"{art} {kind} that {takes} and returns nothing."
    if lang == "java":
        return _java_function_note(sig, kind, sym["kind"])
    if lang == "python":
        m = re.match(r"^(?:async\s+)?(?:def\s+\w+)?\s*\((.*)\)\s*(?:->\s*(.+))?$", sig)
        if not m:
            return f"{art} {kind}."
        params, ret = m.groups()
        plist = [p.strip() for p in re.split(r",(?![^(\[]*[)\]])", params) if p.strip()] if params.strip() else []
        if sym["kind"] == "method" and plist and plist[0] in ("self", "cls"):
            plist = plist[1:]
        n = len(plist)
        takes = "takes no parameters" if n == 0 else ("takes one parameter" if n == 1 else f"takes {n} parameters")
        if ret and ret.strip() != "None":
            return f"{art} {kind} that {takes} and returns a value."
        return f"{art} {kind} that {takes}."
    m = re.match(r"^(.*?)\s*\((.*)\)\s*(const|noexcept|const noexcept)?$", sig)
    if not m:
        return f"{art} {kind}."
    ret, params, _ = m.groups()
    n = len([p for p in re.split(r",(?![^<(]*[>)])", params) if p.strip()]) if params.strip() else 0
    takes = "takes no parameters" if n == 0 else ("takes one parameter" if n == 1 else f"takes {n} parameters")
    if sym["kind"] in ("constructor", "destructor") or ret in ("void", ""):
        return f"{art} {kind} that {takes} and returns nothing."
    return f"{art} {kind} that {takes} and returns a value."


C_HEADERS = {"math.h", "stdio.h", "stdlib.h", "string.h", "stdint.h", "stddef.h", "assert.h", "errno.h", "limits.h",
             "float.h", "time.h", "ctype.h", "signal.h", "stdarg.h", "complex.h", "inttypes.h", "unistd.h"}
# Well-known libraries named by their include paths (defaults; a project adds its own under
# [conventions] libraries in lantern.toml). Any other <include> is named by its first path part.
LIBS = [(r"^(petsc|slepc)", "PETSc/SLEPc"), (r"^mpi", "MPI"), (r"^Kokkos", "Kokkos"),
        (r"^(unsupported/)?Eigen/", "Eigen"), (r"^(lapacke|lapack|cblas)", "LAPACK"), (r"^(hdf5|H5)", "HDF5"),
        (r"^catch2/|^catch\.hpp", "the Catch2 test framework"), (r"^omp\.h", "OpenMP"),
        (r"^(cuda|cub/|thrust/)", "CUDA")]
FWD = re.compile(r"^\s*(template\s*<[^>]*>\s*)?(class|struct|union|enum(\s+class)?)\s+[\w:]+(\s*:\s*[\w:\s]+)?\s*;\s*$")
FWDNS = re.compile(r"^\s*(inline\s+)?namespace\s+[\w:]+\s*\{.*\}\s*$")
ALIAS = re.compile(r"\s*(typedef\b|using\s+\w+\s*=)")


def _join(items):
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def preamble_note(ctx, a, b):
    """What the leading includes/imports, defines and declarations of a file pull in, in words."""
    if ctx.lang == "go":
        pkg = ""
        imps = []
        for i in range(a, b + 1):
            if ctx.kind[i - 1] != "code":
                continue
            s = ctx.lines[i - 1].strip()
            mp = re.match(r"^package\s+(\w+)", s)
            if mp:
                pkg = mp.group(1)
                continue
            mi = re.search(r'"([^"]+)"', s)
            if mi:
                imps.append(mi.group(1).rsplit("/", 1)[-1])
        parts = []
        if pkg:
            parts.append(f"declares package {pkg}")
        if imps:
            uniq = list(dict.fromkeys(imps))
            shown = _join(uniq[:4]) + (f" and {len(uniq) - 4} more" if len(uniq) > 4 else "")
            parts.append(f"imports {shown}")
        return ("This section " + " and ".join(parts) + ".") if parts else "Package and import declarations."
    if ctx.lang == "java":
        pkg = ""
        imps = []
        for i in range(a, b + 1):
            if ctx.kind[i - 1] != "code":
                continue
            s = ctx.lines[i - 1].strip()
            mp = re.match(r"^package\s+([\w.]+)\s*;", s)
            if mp:
                pkg = mp.group(1)
                continue
            mi = re.match(r"^import\s+(?:static\s+)?([\w.*]+)\s*;", s)
            if mi:
                target = mi.group(1)
                if target.endswith(".*"):
                    imps.append(target[:-2].rsplit(".", 1)[-1] + ".*")
                else:
                    imps.append(target.rsplit(".", 1)[-1])
        parts = []
        if pkg:
            parts.append(f"declares package {pkg}")
        if imps:
            uniq = list(dict.fromkeys(imps))
            shown = _join(uniq[:4]) + (f" and {len(uniq) - 4} more" if len(uniq) > 4 else "")
            parts.append(f"imports {shown}")
        return ("This section " + " and ".join(parts) + ".") if parts else "Package and import declarations."
    if ctx.lang == "swift":
        imps = []
        for i in range(a, b + 1):
            if ctx.kind[i - 1] != "code":
                continue
            s = ctx.lines[i - 1].strip()
            m = re.match(
                r"^(?:@\w+(?:\([^)]*\))?\s+)*(?:(?:public|internal|private|fileprivate|package)\s+)?"
                r"import\s+(?:(?:typealias|struct|class|enum|protocol|let|var|func)\s+)?([A-Za-z_][\w.]*)",
                s,
            )
            if m:
                mod = m.group(1).split(".")[0]
                if mod not in imps:
                    imps.append(mod)
        if imps:
            shown = imps[:5]
            more = len(imps) - len(shown)
            return "Imports " + _join(shown) + (f" and {more} more" if more else "") + "."
        return "Module imports."
    if ctx.lang in ("typescript", "javascript"):
        mods = []
        rel_n = 0
        for i in range(a, b + 1):
            if ctx.kind[i - 1] != "code":
                continue
            s = ctx.lines[i - 1].strip()
            m = re.search(r"""(?:from|import)\s+['"]([^'"]+)['"]""", s)
            if m:
                src = m.group(1)
                if src.startswith("."):
                    rel_n += 1
                else:
                    pkg = "/".join(src.split("/")[:2]) if src.startswith("@") else src.split("/")[0]
                    if pkg not in mods:
                        mods.append(pkg)
        bits = []
        if mods:
            shown = mods[:5]
            more = len(mods) - len(shown)
            bits.append(_join(shown) + (f" and {more} other module{'s' if more != 1 else ''}" if more else ""))
        if rel_n:
            bits.append("local modules")
        if bits:
            return "Imports from " + _join(bits) + "."
        return "Module imports."
    if ctx.lang == "rust":
        crates, mods, std_crates = [], [], set()
        local_n = n_attrs = 0
        for i in range(a, b + 1):
            if ctx.kind[i - 1] != "code":
                continue
            s = ctx.lines[i - 1].strip()
            if s.startswith("#!["):
                n_attrs += 1
                continue
            m_use = re.match(r"^(?:pub(?:\([^)]*\))?\s+)?use\s+(?:::)?([A-Za-z_]\w*)", s)
            m_ext = re.match(r"^(?:pub(?:\([^)]*\))?\s+)?extern\s+crate\s+([A-Za-z_]\w*)", s)
            m_mod = re.match(r"^(?:pub(?:\([^)]*\))?\s+)?mod\s+([A-Za-z_]\w*)\s*;", s)
            if m_use or m_ext:
                root = (m_use or m_ext).group(1)
                if root in ("std", "core", "alloc"):
                    std_crates.add(root)
                elif root in ("crate", "self", "super"):
                    local_n += 1
                elif root not in crates:
                    crates.append(root)
            elif m_mod:
                nm = m_mod.group(1)
                if nm not in mods:
                    mods.append(nm)
        out = []
        imp_bits = []
        if crates:
            shown = crates[:5]
            more = len(crates) - len(shown)
            imp_bits.append(_join(shown) + (f" and {more} other crate{'s' if more != 1 else ''}" if more else ""))
        if local_n:
            imp_bits.append("local crate modules")
        if std_crates:
            imp_bits.append("the Rust standard library" if "std" in std_crates else _join(sorted(std_crates)))
        if imp_bits:
            out.append("Imports from " + _join(imp_bits) + ".")
        if mods:
            shown = mods[:5]
            more = len(mods) - len(shown)
            out.append(f"Declares submodule{'s' if len(mods) != 1 else ''} "
                       + _join(shown) + (f" and {more} more" if more else "") + ".")
        if n_attrs:
            out.append(f"Sets {n_attrs} crate or module attribute{'s' if n_attrs != 1 else ''}.")
        return " ".join(out) or "Module header and imports."
    if ctx.lang == "python":
        mods = []
        rel_n = 0
        for i in range(a, b + 1):
            s = ctx.lines[i - 1].strip()
            m1 = re.match(r"^from\s+(\.+|[A-Za-z_][\w.]*)\s+import\b", s)
            m2 = re.match(r"^import\s+([A-Za-z_][\w.]*)", s)
            if m1:
                src = m1.group(1)
                if src.startswith("."):
                    rel_n += 1
                else:
                    top = src.split(".")[0]
                    if top not in mods:
                        mods.append(top)
            elif m2:
                top = m2.group(1).split(".")[0]
                if top not in mods:
                    mods.append(top)
        bits = []
        if mods:
            shown = mods[:5]
            more = len(mods) - len(shown)
            bits.append(_join(shown) + (f" and {more} other module{'s' if more != 1 else ''}" if more else ""))
        if rel_n:
            bits.append("relative package imports")
        if bits:
            return "Imports from " + _join(bits) + "."
        return "Module header and imports."
    stem = os.path.splitext(os.path.basename(ctx.path))[0]
    own = project = std = cstd = 0
    libs, other = [], []
    ndef = nusing = nfwd = 0
    last_inc = first_def = None
    pragma = False
    for i in range(a, b + 1):
        s = ctx.lines[i - 1].strip()
        m = re.match(r'#\s*include\s*([<"])([^>"]+)[>"]', s)
        if m:
            q, h = m.groups()
            last_inc = i
            if q == '"':
                if os.path.splitext(os.path.basename(h))[0] == stem:
                    own += 1
                else:
                    project += 1
                continue
            lib = next((n for pat, n in ctx.libs if re.match(pat, h)), None)  # named libraries first
            if not lib and ctx.is_project_header(h):
                project += 1
                continue
            if lib:
                if lib not in libs:
                    libs.append(lib)
            elif h in C_HEADERS:
                cstd += 1
            elif "." not in h and "/" not in h:
                std += 1
            else:
                nm = h.split("/")[0].split(".")[0]
                if nm not in other:
                    other.append(nm)
        elif s.startswith("#define"):
            ndef += 1
            first_def = first_def or i
        elif s.startswith("#pragma once"):
            pragma = True
        elif re.match(r"using\b", s) and not ALIAS.match(s):
            nusing += 1
        elif FWD.match(s) or FWDNS.match(s):
            nfwd += 1
    deps = []
    if own:
        deps.append("its own header")
    if project:
        deps.append("one other project header" if project == 1 else f"{project} other project headers")
    deps += libs
    deps += [f"the {n} library" for n in other]
    if std or cstd:
        deps.append("the C and C++ standard libraries" if std and cstd else
                    ("the C++ standard library" if std else "the C standard library"))
    out = []
    if deps:
        out.append("Pulls in " + _join(deps) + ".")
    if ndef:
        early = first_def is not None and last_inc is not None and first_def < last_inc
        out.append(f"Defines {ndef} macro{'s' if ndef != 1 else ''}" +
                   (" that the headers after them read." if early else "."))
    if nusing:
        out.append("Brings names into scope with using-declarations.")
    if nfwd:
        out.append(f"Forward-declares {nfwd} type{'s' if nfwd != 1 else ''} so this header need not include their definitions.")
    if pragma:
        out.append("The header is read once per translation unit.")
    return " ".join(out) or "Sets up what the rest of the file uses."


def count_words(kinds):
    names = {"method": "member function", "function": "function", "field": "data member", "variable": "variable",
             "enumerator": "enumerator", "type_alias": "type alias", "macro": "macro", "constructor": "constructor",
             "destructor": "destructor", "function_template": "function template", "struct": "struct", "class": "class",
             "enum": "enum", "trait": "trait", "typedef": "typedef", "namespace_alias": "namespace alias"}
    c = {}
    for k in kinds:
        c[names.get(k, "name")] = c.get(names.get(k, "name"), 0) + 1
    return _join([f"{n} {w}{'s' if n != 1 else ''}" for w, n in sorted(c.items(), key=lambda x: -x[1])])


def syms_in(ctx, a, b):
    return [s for s in ctx.syms if a <= s["a"] <= b and s["kind"] not in ("namespace", "parameter")]


def decl_like(ctx, a, b, notes):
    """(title, note) for lines that declare names: the symbols' own notes when written, else counts."""
    names, more = names_in(ctx, a, b)
    ss = [s for s in syms_in(ctx, a, b) if s["kind"] in FUNC | TYPE | {"field", "variable", "type_alias", "enumerator", "macro", "typedef"}]
    if not names and not ss:
        return None
    title = (", ".join(names[:3]) + (", ..." if len(names) > 3 or more else "")) if names else "Declarations"
    had = [notes[s["q"]] for s in ss if s["q"] in notes]
    if had:
        return title, " ".join(dict.fromkeys(had[:2]))
    kmap = {}
    for i in range(a, b + 1):
        for n, k in ctx.occ.get(i, []):
            kmap.setdefault(n, k)
    tail = f" ({more} more not listed)" if more else ""
    kinds = [kmap.get(n) for n in names] or [s["kind"] for s in ss]
    return title, count_words(kinds) + " declared here" + tail + "."


def describe(ctx, r, notes, first_of_type):
    """(role, title, note) of a run. The note adds what the lines do not say; it never repeats the code
    text or the title."""
    typ, sym = r["typ"], r["sym"]
    a, b = r["a"], r["b"]
    lines = ctx.lines
    first = next((lines[i - 1].strip() for i in range(a, b + 1) if lines[i - 1].strip()), "")
    if typ == "cfg":
        title = sym["q"] or sym["name"] or "Configuration section"
        inner = [s for s in syms_in(ctx, sym["a"], sym["b"]) if s["id"] != sym["id"]]
        if inner:
            n_inner = len(inner)
            plain = f"Configuration section defining {n_inner} entr{'y' if n_inner == 1 else 'ies'}."
        else:
            plain = "Configuration section."
        return "section", title, plain
    if typ == "cfg_top":
        names, more = names_in(ctx, a, b)
        total = len(names) + more
        if total:
            return "preamble", "Top-level settings", f"Defines {total} top-level configuration setting{'s' if total != 1 else ''}."
        return "preamble", "Configuration header", "Top-level configuration structure."
    if typ == "preamble":
        return "preamble", "Preamble", preamble_note(ctx, a, b)
    if typ == "func":
        title = sym["q"].replace("(anonymous)::", "")
        if ctx.ns_prefix and title.startswith(ctx.ns_prefix):
            title = title[len(ctx.ns_prefix):]
        plain = standard_function_note(sym, lang=ctx.lang)  # a written symbol note is shown on the page, never copied here
        if r.get("part"):
            plain = "Part of " + sym["name"] + ": " + plain
        return "function", title, plain
    if typ == "test":
        text = "\n".join(lines[a - 1:b])
        nchk = len(re.findall(r"\b(?:REQUIRE|CHECK|EXPECT_|ASSERT_|BOOST_(?:CHECK|REQUIRE))\w*\s*\(", text))
        nchk += len(re.findall(r"\b(?:debug_)?assert(?:_eq|_ne)?!\s*[\(\[{]", text))
        nchk += len(re.findall(r"\bXCTAssert\w*\s*\(|#(?:expect|require)\s*\(", text))
        nchk += len(re.findall(r"\b[A-Za-z_]\w*\.(?:Error|Errorf|Fatal|Fatalf|Fail|FailNow)\s*\(", text))
        nchk += len(re.findall(r"\bassert(?:Equals|NotEquals|True|False|Null|NotNull|Throws|Same|NotSame|ArrayEquals|That)\s*\(", text))
        nchk += len(re.findall(r"\bexpect\s*\(", text))
        nsec = len(re.findall(r"\bSECTION\s*\(", text))
        bits = [f"{nchk} check{'s' if nchk != 1 else ''}"] if nchk else []
        if nsec:
            bits.append(f"{nsec} section{'s' if nsec != 1 else ''}")
        tg = f" Tags: {', '.join(BT + t + BT for t in sym['tags'])}." if sym["tags"] else ""
        return "test", clean(sym["name"])[:80], (f"A test case ({sym['macro']})" + (" with " + _join(bits) if bits else "")
                                                  + "." + tg)
    if typ == "type":
        words = type_words(sym)
        # the type's own members (parent is the type), counted over its whole extent, wherever its regions split it,
        # so the head line's note is true
        inner = [s for s in syms_in(ctx, sym["a"], sym["b"]) if s["id"] != sym["id"] and s["parent"] == sym["id"]]
        if r["a"] <= sym["a"] <= r["b"]:
            note = notes.get(sym["q"])
            art = _article(words)
            plain = note or (f"{art} {words} with " + count_words([s["kind"] for s in inner]) + "."
                             if inner else f"{art} {words} with no members of its own.")
            return "class", f"{words} {sym['name']}", plain
        got = decl_like(ctx, a, b, notes)
        if got:
            return "members", got[0], got[1]
        return "members", f"Members of {sym['name']}", "More of the " + words + "'s body."
    if typ == "pp":
        dirs = [clean(lines[i - 1].strip()) for i in range(a, b + 1) if ctx.pp[i - 1] and lines[i - 1].strip().startswith("#")]
        d0 = dirs[0] if dirs else clean(first)
        if d0.startswith(("#if", "#endif", "#else", "#elif")):
            return "preprocessor", "Conditional compilation", "Selects code by build configuration; only one branch is compiled in a given build."
        if d0.startswith("#define"):
            m = re.match(r"#define\s+(\w+)(\()?", d0)
            nm = m.group(1) if m else "macro"
            return "preprocessor", f"Macro {nm}", (
                "A function-like macro: the preprocessor pastes its body in before compilation." if m and m.group(2)
                else "A constant or flag the preprocessor substitutes before compilation.")
        return "preprocessor", "Preprocessor", "Directives the compiler front end handles before the code is parsed."
    if typ == "inc":
        return "using", "Imports", preamble_note(ctx, a, b)
    if typ == "using":
        return "using", "Using declarations", "Gives names a shorter or local spelling; it adds no new code."
    if typ == "cmt":
        return "comment", "Comments", "Comment lines with no code beside them."
    if typ in ("nsopen", "nsclose") or typ.startswith("ns"):
        return "namespace", "Namespace scope", "Opens or closes a namespace; it carries no behaviour of its own."
    if typ == "decl":
        got = decl_like(ctx, a, b, notes)
        if got:
            return "declaration", got[0], got[1]
    code = next((x.strip() for x in (lines[i - 1] for i in range(a, b + 1)) if x.strip() and not x.strip().startswith(("//", "/*", "*"))), first)
    if ctx.lang == "rust" and re.match(r"^(?:unsafe\s+)?impl\b", code):
        hdr = clean(code.split("{", 1)[0])[:60]
        return "declaration", hdr or "Implementation block", "A trait or inherent implementation block."
    if ctx.lang == "swift" and re.match(r"^(?:(?:public|internal|private|fileprivate|package)\s+)?extension\b", code):
        hdr = clean(code.split("{", 1)[0])[:60]
        return "declaration", hdr or "Extension", "Adds methods or protocol conformances to an existing type."
    ms = re.match(r"^(?:template\s*<.*>\s*)?(struct|class|enum class|enum|union)\s+(\w+)\b[^;(]*(\{|$)", code)
    if ms:
        return "class", f"{ms.group(1)} {ms.group(2)}", (
            "A local type definition that the index does not resolve; the lines below are its members.")
    m = re.match(r"^(?:template\s*<.*>\s*)?(?:[\w:<>,&*\s]+?[\s&*])?(operator\s*[^\s(\w]+|\w+)\s*\([^;]*$", code)
    if m and not code.startswith(("if", "for", "while", "return", "switch")) and (code.endswith("{") or code.endswith(",") or code.endswith("(")):
        return "function", m.group(1), "A function that the index does not resolve, probably a macro-generated or template-dependent definition."
    n = sum(1 for i in range(a, b + 1) if lines[i - 1].strip())
    return "code", "Other code", f"{n} line{'s' if n != 1 else ''} the index does not attribute to a function or type, such as a static initializer or a macro use."


def _reshape(r, path, lines):
    """Recompute the hash of a region whose lines changed, and its provenance input."""
    a, b = r["lines"]
    sha = _h("\n".join(lines[a - 1:b]))
    r["sha256"] = sha
    inp = (r.get("provenance") or {}).get("inputs")
    if isinstance(inp, dict):
        keys = [k for k in inp if k.startswith("region:")]
        if len(keys) == 1:
            inp.pop(keys[0])
            inp[f"region:{path}:{a}-{b}"] = sha


def extend_start(regs, i, a, path, lines):
    """Move the first line of region i up to a, with the first partition children that start where it did."""
    r = regs[i]
    old = r["lines"][0]
    if a >= old:
        return
    for j, c in enumerate(regs):
        if c.get("parent") == i and c["lines"][0] == old and c["kind"] != "line":
            extend_start(regs, j, a, path, lines)
            break
    r["lines"][0] = a
    _reshape(r, path, lines)


def extend_end(regs, i, b, path, lines):
    """Move the last line of region i down to b, with the last partition children that end where it did."""
    r = regs[i]
    old = r["lines"][1]
    if b <= old:
        return
    kids = [j for j, c in enumerate(regs) if c.get("parent") == i and c["lines"][1] == old and c["kind"] != "line"]
    if kids:
        extend_end(regs, kids[-1], b, path, lines)
    r["lines"][1] = b
    _reshape(r, path, lines)


def _normalize(ctx, runs):
    """One-line namespaces that only forward-declare types are declarations, not openers."""
    for r in runs:
        if r["typ"] == "nsopen" and FWDNS.match(ctx.lines[r["a"] - 1]) and r["a"] == r["b"]:
            r["typ"] = "decl"
    return runs


def _pre_ok(ctx, it):
    if ctx.lang in ("toml", "json", "yaml"):
        return False
    if ctx.lang in ("rust", "swift", "go", "java", "typescript", "javascript"):
        return it["typ"] in ("cmt", "inc")
    body = [ctx.lines[i - 1] for i in range(it["a"], it["b"] + 1) if ctx.lines[i - 1].strip() and ctx.kind[i - 1] != "comment"]
    if it["typ"] == "decl":
        return bool(body) and all(FWD.match(x) or FWDNS.match(x) for x in body)
    if it["typ"] == "using":
        return not any(ALIAS.match(x) for x in body)
    return True


def structure(ctx, regs, runs):
    """Fold comments, namespace edges and the file preamble into regions (rules 2 to 4).

    regs are the kept written regions (ordered, modified in place when one is extended); runs are the
    uncovered units. Returns the units that become auto regions."""
    lines = ctx.lines
    items = [{"w": i, "a": r["lines"][0], "b": r["lines"][1]} for i, r in enumerate(regs) if r.get("parent") is None]
    items += _normalize(ctx, runs)
    items.sort(key=lambda x: (x["a"], x["b"]))
    k = 0
    while k < len(items) and "w" not in items[k] and items[k]["typ"] in ("cmt", "inc", "pp", "using", "decl", "nsopen") \
            and _pre_ok(ctx, items[k]):
        k += 1
    while k and items[k - 1]["typ"] in ("nsopen", "cmt"):
        k -= 1
    if any(x["typ"] in ("inc", "pp", "using", "decl") for x in items[:k]):
        items = [{"typ": "preamble", "sym": None, "a": items[0]["a"], "b": items[k - 1]["b"]}] + items[k:]
    out, pending = [], []
    for idx, it in enumerate(items):
        t = it.get("typ")
        if t == "nsopen":
            pending.append(it)
            continue
        if t == "cmt":
            prev = out[-1] if out else None
            nxt = items[idx + 1] if idx + 1 < len(items) else None
            if prev and not pending and prev["b"] + 1 == it["a"] and (nxt is None or nxt["a"] > it["b"] + 1):
                prev["b"] = it["b"]
            else:
                pending.append(it)
            continue
        closer = t == "nsclose" or (t in ("type", "decl", "cfg_top") and all(
            CLOSER.match(lines[i - 1]) for i in range(it["a"], it["b"] + 1) if lines[i - 1].strip()))
        if closer and out:
            out[-1]["b"] = max(out[-1]["b"], it["b"])
            pending = []
            continue
        if pending:
            it["a"] = min(it["a"], pending[0]["a"])
            pending = []
        out.append(it)
    if pending:
        if out:
            out[-1]["b"] = max(out[-1]["b"], pending[-1]["b"])
        else:
            out.append({"typ": "cmt", "sym": None, "a": pending[0]["a"], "b": pending[-1]["b"]})
    new = []
    for it in out:
        if "w" in it:
            r = regs[it["w"]]
            if it["a"] < r["lines"][0]:
                extend_start(regs, it["w"], it["a"], ctx.path, lines)
            if it["b"] > r["lines"][1]:
                extend_end(regs, it["w"], it["b"], ctx.path, lines)
        else:
            new.append(it)
    return new


def absorb_closers(ctx, merged):
    """Namespace closers and lone closing braces after a region join it (explicitly, not by the coverage rule)."""
    lines = ctx.lines
    n = len(lines)
    for i in range(1, n + 1):
        s = lines[i - 1]
        if not s.strip() or not (CLOSER.match(s) or NSCLOSE.match(s)):
            continue
        j = i - 1
        while j >= 1 and not lines[j - 1].strip():
            j -= 1
        if j < 1:
            continue
        tops = [x for x, r in enumerate(merged) if r.get("parent") is None]
        if any(merged[x]["lines"][0] <= i <= merged[x]["lines"][1] for x in tops):
            continue
        hit = [x for x in tops if merged[x]["lines"][0] <= j <= merged[x]["lines"][1]]
        if hit and merged[hit[0]]["lines"][1] == j:
            extend_end(merged, hit[0], i, ctx.path, lines)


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


def run(knowledge, index, repo, write=True, date=None, log=print, config=None):
    K.require_dir(knowledge, "lantern fill-regions")
    date = date or datetime.date.today().isoformat()
    con = sqlite3.connect(index)
    cid = con.execute("SELECT id FROM commits ORDER BY id DESC LIMIT 1").fetchone()[0]
    paths = [(r[0], r[1] or "cpp") for r in con.execute(
        "SELECT path, language FROM files WHERE commit_id=? AND language IN "
        "('cpp', 'c', 'python', 'typescript', 'javascript', 'rust', 'go', 'java', 'swift', 'toml', 'json', 'yaml') "
        "ORDER BY path", (cid,))]
    cfg = resolve_config(config, repo=repo, knowledge=knowledge)
    s = settings(cfg)
    comments.configure(cfg.comments, cfg.comment_labels)
    libs = [(pat, name) for name, pat in cfg.libraries.items()] + LIBS
    ns_prefix = project_namespace(con, cid)
    all_paths = [r[0] for r in con.execute("SELECT path FROM files WHERE commit_id=?", (cid,))]
    is_project_header = project_header_test(all_paths)
    parts = K.read_dir(knowledge)
    before_total = after_total = added = nfiles = 0
    kinds = {}
    for path, lang in paths:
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
        ctx = FileCtx(con, cid, path, lines, s["test_macros"] if is_test_path(path, s) else None, lang=lang)
        ctx.libs, ctx.ns_prefix, ctx.is_project_header = libs, ns_prefix, is_project_header
        notes = {}  # written symbol notes are never copied into regions; the page shows them on the region
        new = []
        rs = runs_for(ctx, unc, cov)
        for r in rs:
            while r["a"] < r["b"] and not lines[r["b"] - 1].strip():
                r["b"] -= 1
            while r["a"] < r["b"] and not lines[r["a"] - 1].strip():
                r["a"] += 1
        final = structure(ctx, regs, rs)
        for r in final:
            kind, title, plain = describe(ctx, r, notes, None)
            new.append({"lines": [r["a"], r["b"]], "kind": "auto", "role": kind, "title": clean(title), "plain": plain,
                        "math": [], "parent": None, "sha256": "", "provenance": None})
            kinds[kind] = kinds.get(kind, 0) + 1
        merged = order_regions(regs + new) if (regs or new) else []
        absorb_closers(ctx, merged)
        for r in merged:
            if _is_auto(r) or (r["kind"] == "auto" and r["provenance"] is None):
                a, b = r["lines"]
                r["sha256"] = _h("\n".join(lines[a - 1:b]))
                r["provenance"] = prov(path, a, b, r["sha256"], date)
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
