"""C and C++ through libclang (the Homebrew LLVM's libclang.dylib and its python bindings).

One parse per translation unit in a process pool. Only cursors that sit in the files Lantern
stores are visited; system and third-party headers are skipped at the top level, so a large
include tree costs parse time but no Python time.
"""

import ctypes
import glob
import os
import re
import sys
import time
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed

from lantern import comments, compdb
from lantern.prepare.util import HEADER_EXTS
from lantern.model import IndexData, OccRec, RelRec, SymbolRec

name = "libclang"

_ci = None


def _bindings(llvm_prefix):
    global _ci
    if _ci is not None:
        return _ci
    ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
    cands = [os.path.join(llvm_prefix, "lib", ver, "site-packages")]
    cands += sorted(glob.glob(os.path.join(llvm_prefix, "lib", "python3*", "site-packages")), reverse=True)
    for c in cands:
        if os.path.exists(os.path.join(c, "clang", "cindex.py")):
            sys.path.insert(0, c)
            break
    import clang.cindex as ci  # noqa: E402

    for lib in ("libclang.dylib", "libclang.so"):
        p = os.path.join(llvm_prefix, "lib", lib)
        if os.path.exists(p):
            if not ci.Config.loaded:
                ci.Config.set_library_file(p)
            break
    _ci = ci
    return ci


def available(cfg):
    try:
        ci = _bindings(cfg.llvm_prefix)
        ci.conf.lib  # loads the library
    except Exception as e:  # noqa: BLE001
        return False, f"libclang python bindings not usable under {cfg.llvm_prefix}: {e}"
    if not cfg.compdb:
        return False, "no compile_commands.json given (--compdb or index.compdb)"
    return True, ""


def resource_dir(llvm_prefix):
    import subprocess

    clang = os.path.join(llvm_prefix, "bin", "clang")
    try:
        return subprocess.run([clang, "-print-resource-dir"], capture_output=True, text=True,
                              check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return ""


def run(repo, cfg, files, log):
    ci = _bindings(cfg.llvm_prefix)
    data = IndexData()
    try:
        import subprocess

        v = subprocess.run([os.path.join(cfg.llvm_prefix, "bin", "clang"), "--version"],
                           capture_output=True, text=True).stdout.splitlines()[0]
    except (OSError, IndexError):
        v = "unknown version"
    data.indexer = f"libclang ({v})"
    compdb_path = cfg.compdb if os.path.isabs(cfg.compdb) else os.path.join(repo, cfg.compdb)
    entries = compdb.load(compdb_path)
    root = os.path.realpath(repo)
    wanted = frozenset(files)
    tus = [e for e in entries if _rel(e["file"], root) in wanted]
    skipped = len(entries) - len(tus)
    log(f"{len(tus)} translation units ({skipped} outside the stored files skipped)")
    sources = {f for f in wanted if comments.spec(f).get("preprocessor")
               and f.rsplit(".", 1)[-1].lower() not in HEADER_EXTS}
    covered = {_rel(e["file"], root) for e in tus}
    if sources and not covered and getattr(cfg, "compdb_required", False):
        raise SystemExit(f"lantern index: the compile database {compdb_path} names none of the repository's "
                         f"{len(sources)} C and C++ source files (are its paths from another checkout?)")
    if sources and len(covered & sources) < len(sources) / 2:  # none at all: lantern prepare stops above
        log(f"WARNING: the compile database covers {len(covered & sources)} of {len(sources)} C and C++ source "
            "files; the others get no symbols")
    extra = list(cfg.extra_args)
    rd = resource_dir(cfg.llvm_prefix)
    if rd and not any(a.startswith("-resource-dir") for a in extra):
        extra = ["-resource-dir", rd] + extra
    tasks = [(e, extra, root, sorted(wanted), cfg.llvm_prefix, getattr(cfg, "comments", None)) for e in tus]
    jobs = cfg.jobs or os.cpu_count() or 4
    t0 = time.time()
    done = 0
    # One worker process per translation unit, driven from threads. This avoids
    # multiprocessing semaphores, which some sandboxes forbid, and isolates libclang crashes.
    results = []
    with ThreadPoolExecutor(max_workers=min(jobs, max(1, len(tasks)))) as pool:
        futs = {pool.submit(_run_worker, t): (k, t[0]["file"]) for k, t in enumerate(tasks)}
        for fut in as_completed(futs):
            done += 1
            res = fut.result()
            k, path = futs[fut]
            rel = _rel(path, root)
            results.append((rel, k, res))
            log(f"[{done}/{len(tasks)}] {rel} {res['seconds']:.1f}s"
                + (f" ({len(res['errors'])} errors)" if res["errors"] else ""))
    log(f"parsed in {time.time() - t0:.0f}s")
    # merge in file order, then compile-command order, not completion order, so the same inputs give the same index
    results.sort(key=lambda r: (r[0], r[1]))
    for rel, _, res in results:
        if res["errors"]:
            data.warnings.append(f"{rel}: {len(res['errors'])} errors, first: {res['errors'][0]}")
    results = [res for _, _, res in results]
    split = split_duplicate_definitions(results)
    if split:
        log(f"{len(split)} names defined in several translation units are keyed by file: "
            + ", ".join(sorted(split)[:5]))
    for res in results:
        _merge(data, res)
    return data


def split_duplicate_definitions(results):
    """A symbol defined in more than one source file under the same USR (several programs' main(), a class
    of the same name in two programs) would collapse into one symbol. Give each such definition the key
    '<usr>@<path>', with every member declared inside it, and point the records of its own translation unit
    at them. Returns the original keys that were split."""
    defined = {}
    for res in results:
        for s in res["symbols"]:
            if s["is_definition"] and s["kind"] not in ("namespace", "namespace_alias"):  # namespaces reopen
                defined.setdefault(s["key"], set()).add(s["path"])
    dup = {k for k, paths in defined.items() if len(paths) > 1}
    for res in results:
        own = {}
        for s in res["symbols"]:
            if s["key"] in dup and s["is_definition"]:
                own[s["key"]] = f"{s['key']}@{s['path']}"
        seen = set(res.get("paths") or ()) | {s["path"] for s in res["symbols"]}
        for k in dup:  # a unit that only declares or uses it: the definition it can see, else one in a header
            if k in own:
                continue
            visible = sorted(p for p in defined[k] if p in seen) or sorted(
                p for p in defined[k] if p.rsplit(".", 1)[-1].lower() in HEADER_EXTS)
            if len(visible) == 1:
                own[k] = f"{k}@{visible[0]}"
        if not own:
            continue
        grew = True
        while grew:  # members of a split symbol, declared in its file, follow it
            grew = False
            for s in res["symbols"]:
                p = s.get("parent_key")
                if p in own and s["key"] not in own and own[p].endswith("@" + s["path"]):
                    own[s["key"]] = f"{s['key']}@{s['path']}"
                    grew = True

        def m(k):
            return own.get(k, k)

        for s in res["symbols"]:
            s["key"] = m(s["key"])
            s["parent_key"] = m(s["parent_key"]) if s.get("parent_key") else s.get("parent_key")
        res["occurrences"] = [[m(o[0]), *o[1:7], m(o[7]) if o[7] else o[7]] for o in res["occurrences"]]
        res["relationships"] = [[r[0], m(r[1]) if r[1] else r[1], m(r[2]) if r[2] else r[2], *r[3:]]
                                for r in res["relationships"]]
        res["statements"] = [[p, m(k), v] for p, k, v in res.get("statements", [])]
    return dup


def _run_worker(task):
    pkg_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    env = dict(os.environ)
    env["PYTHONPATH"] = pkg_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    p = subprocess.run([sys.executable, "-m", "lantern.backends.libclang_backend"], input=json.dumps(task),
                       capture_output=True, text=True, env=env)
    if p.returncode != 0:
        return {"symbols": [], "occurrences": [], "relationships": [], "paths": [], "seconds": 0.0,
                "errors": [f"worker failed (exit {p.returncode}): {p.stderr.strip()[-500:]}"]}
    return json.loads(p.stdout)


def _merge(data, res):
    for s in res["symbols"]:
        for k in ("start", "end", "name_pos"):
            s[k] = tuple(s[k])
        data.add_symbol(SymbolRec(**s))
    data.occurrences.update(OccRec(*o) for o in res["occurrences"])
    data.relationships.update(RelRec(*r) for r in res["relationships"])
    data.paths.update(res["paths"])
    for path, key, stmts in res.get("statements", []):
        data.statements.setdefault((path, key), stmts)  # an inline function seen by several units: once


def _rel(path, root):
    p = os.path.realpath(path) if not path.startswith(root + "/") else os.path.normpath(path)
    if p.startswith(root + "/"):
        return p[len(root) + 1:]
    return None


# ---------------------------------------------------------------------------------------------
# Worker side


def parse_tu(task):
    entry, extra, root, wanted, llvm_prefix = task[:5]
    comments.configure(task[5] if len(task) > 5 else None)
    for rel in wanted:
        if rel.rsplit(".", 1)[-1] in ("inc", "m"):  # a shared extension: the compile command makes it C or C++
            comments.register(rel, "cpp")
    wanted = frozenset(wanted)
    ci = _bindings(llvm_prefix)
    t0 = time.time()
    args = compdb.clean_args(entry, extra)
    if "-fparse-all-comments" not in args:
        args = list(args) + ["-fparse-all-comments"]  # plain // comments as documentation too
    os.chdir(entry["directory"])
    idx = ci.Index.create()
    opts = ci.TranslationUnit.PARSE_DETAILED_PROCESSING_RECORD
    try:
        tu = idx.parse(entry["file"], args=args, options=opts)
    except ci.TranslationUnitLoadError as e:
        return {"symbols": [], "occurrences": [], "relationships": [], "paths": [],
                "errors": [f"parse failed: {e}"], "seconds": time.time() - t0}
    errors = [str(d) for d in tu.diagnostics if d.severity >= ci.Diagnostic.Error]
    w = _Walker(ci, root, wanted)
    w.run(tu)
    return {"symbols": w.symbols, "occurrences": list(w.occs), "relationships": list(w.rels),
            "paths": list(w.paths), "errors": errors, "seconds": time.time() - t0,
            "statements": [[k[0], k[1], v] for k, v in w.stmts.items()]}


_KIND_NAMES = {
    "STRUCT_DECL": "struct", "CLASS_DECL": "class", "UNION_DECL": "union", "ENUM_DECL": "enum",
    "ENUM_CONSTANT_DECL": "enumerator", "FUNCTION_DECL": "function", "CXX_METHOD": "method",
    "CONSTRUCTOR": "constructor", "DESTRUCTOR": "destructor", "CONVERSION_FUNCTION": "method",
    "FIELD_DECL": "field", "VAR_DECL": "variable", "TYPEDEF_DECL": "typedef",
    "TYPE_ALIAS_DECL": "type_alias", "TYPE_ALIAS_TEMPLATE_DECL": "type_alias",
    "NAMESPACE": "namespace", "NAMESPACE_ALIAS": "namespace_alias",
    "FUNCTION_TEMPLATE": "function_template", "CLASS_TEMPLATE": "class_template",
    "CLASS_TEMPLATE_PARTIAL_SPECIALIZATION": "class_template", "CONCEPT_DECL": "concept",
    "MACRO_DEFINITION": "macro",
}
_FUNC = {"FUNCTION_DECL", "CXX_METHOD", "CONSTRUCTOR", "DESTRUCTOR", "CONVERSION_FUNCTION",
         "FUNCTION_TEMPLATE"}
_REFS = {"TYPE_REF", "TEMPLATE_REF", "NAMESPACE_REF", "MEMBER_REF", "VARIABLE_REF",
         "OVERLOADED_DECL_REF", "DECL_REF_EXPR", "MEMBER_REF_EXPR", "MACRO_INSTANTIATION"}
_KEYWORD = {"FOR_STMT": "for", "CXX_FOR_RANGE_STMT": "for", "WHILE_STMT": "while", "DO_STMT": "do",
            "IF_STMT": "if", "SWITCH_STMT": "switch", "CXX_TRY_STMT": "try", "RETURN_STMT": "return"}
_ASSIGN_OPS = {"=", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "<<=", ">>="}


def _assign_op(text):
    """True when a binary expression statement is an assignment (a = b), not a comparison."""
    depth = 0
    for i, ch in enumerate(text):
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == "=" and depth == 0:
            prev = text[i - 1] if i else ""
            nxt = text[i + 1] if i + 1 < len(text) else ""
            return nxt != "=" and prev not in "=!<>"
    return False


_TRANSPARENT = {"TRANSLATION_UNIT", "LINKAGE_SPEC", "UNEXPOSED_DECL"}


def _unscoped_unnamed(c):
    """An enum without a name and without class/struct: its enumerators belong to the enclosing scope."""
    s = c.spelling or ""
    if s and not s.startswith(("(unnamed", "(anonymous")):
        return False
    try:
        return not c.is_scoped_enum()
    except Exception:  # noqa: BLE001
        return True


_UNNAMED = re.compile(r"(\((?:unnamed|anonymous)[^()]*?) at ((?:[A-Za-z]:)?[^():]+):(\d+:\d+)\)")


class _Walker:
    def __init__(self, ci, root, wanted):
        self.ci = ci
        self.root = root
        self.wanted = wanted
        self.symbols = []
        self.seen_decl = set()
        self.occs = set()
        self.rels = set()
        self.paths = set()
        self.lines = {}
        self.text_lines = {}
        self.relcache = {}
        self.qcache = {}
        self.overridden = _overridden_fn(ci)
        self.stmts = {}  # (path, function key) -> [[start line, end line, kind, parent index, parts]]

    # paths and positions -------------------------------------------------------------------
    def rel(self, f):
        if f is None:
            return None
        n = f.name
        r = self.relcache.get(n, 0)
        if r == 0:
            p = os.path.normpath(n if os.path.isabs(n) else os.path.join(os.getcwd(), n))
            if not p.startswith(self.root + "/"):
                p = os.path.realpath(p)
            r = p[len(self.root) + 1:] if p.startswith(self.root + "/") else None
            if r is not None and r not in self.wanted:
                r = None
            self.relcache[n] = r
        return r

    def col(self, rel, line, bcol):
        """libclang columns are 1-based byte offsets; convert to 1-based characters."""
        lines = self.lines.get(rel)
        if lines is None:
            try:
                with open(os.path.join(self.root, rel), "rb") as f:
                    lines = f.read().split(b"\n")
            except OSError:
                lines = []
            self.lines[rel] = lines
        if 0 < line <= len(lines):
            raw = lines[line - 1]
            if raw.isascii():
                return bcol
            return len(raw[: bcol - 1].decode("utf-8", "replace")) + 1
        return bcol

    def text_at(self, rel, line, col, n):
        lines = self.lines.get(rel) or []
        if 0 < line <= len(lines):
            return lines[line - 1][col - 1: col - 1 + n].decode("utf-8", "replace")
        return ""

    # names ---------------------------------------------------------------------------------
    def unabs(self, s):
        """A name libclang gives an unnamed entity ('(unnamed enum at /abs/path/x.h:193:1)') with the path made
        relative to the repository, so names never depend on where the checkout lies."""
        if not s or " at " not in s:
            return s

        def rel(m):
            p = m.group(2)
            if os.path.isabs(p):
                p = _rel(p, self.root) or os.path.basename(p)
            return f"{m.group(1)} at {p}:{m.group(3)})"
        return _UNNAMED.sub(rel, s)

    def qualified(self, c):
        usr = c.get_usr()
        q = self.qcache.get(usr)
        if q is not None:
            return q
        parts = []
        cur = c
        while cur is not None and cur.kind.name != "TRANSLATION_UNIT":
            if cur is not c and cur.kind.name == "ENUM_DECL" and _unscoped_unnamed(cur):
                pass  # an enumerator of an unnamed unscoped enum lives in the enclosing scope, as C++ scopes it
            elif cur.kind.name not in _TRANSPARENT:
                s = cur.spelling
                if cur.kind.name == "NAMESPACE" and not s:
                    s = "(anonymous)"
                elif cur.kind.name in ("CLASS_DECL", "STRUCT_DECL") and cur.specialized_template is not None:
                    s = cur.displayname
                parts.append(self.unabs(s) or "(unnamed)")
            cur = cur.semantic_parent
        q = "::".join(reversed(parts))
        self.qcache[usr] = q
        return q

    def parent_key(self, c):
        p = c.semantic_parent
        while p is not None and p.kind.name in ("LINKAGE_SPEC", "UNEXPOSED_DECL"):
            p = p.semantic_parent
        if p is None or p.kind.name == "TRANSLATION_UNIT":
            return None
        return p.get_usr() or None

    def target(self, ref):
        """The symbol a reference points at, mapped from template instances to the template."""
        if ref is None:
            return None, None
        st = ref.specialized_template
        if st is not None and self.rel(st.location.file) is not None:
            ref = st
        if self.rel(ref.location.file) is None:
            return None, None
        usr = ref.get_usr()
        return (usr or None), ref

    # walk ----------------------------------------------------------------------------------
    def run(self, tu):
        for inc in tu.get_includes():
            src = self.rel(inc.source)
            dst = self.rel(inc.include)
            if src and dst:
                self.rels.add(("includes", None, None, src, dst, src, inc.location.line, None))
        for c in tu.cursor.get_children():
            rel = self.rel(c.location.file)
            if rel is None:
                continue
            self.paths.add(rel)
            self.visit(c, rel, None, None, False)

    def visit(self, c, rel, scope, func, local):
        kname = c.kind.name
        new_scope, new_func, new_local = scope, func, local
        if kname in _KIND_NAMES and not local:
            usr = c.get_usr()
            if usr:
                self.declare(c, kname, usr, rel)
                new_scope = usr
                if kname in _FUNC:
                    new_func = usr
                    new_local = True  # parameters and locals are not indexed as symbols
        elif kname in _REFS:
            self.reference(c, rel, scope)
        elif kname == "CALL_EXPR":
            usr, ref = self.target(c.referenced)
            if usr and (func or scope) and ref.kind.name in _FUNC:
                loc = c.location
                self.rels.add(("calls", func or scope, usr, None, None, rel, loc.line,
                               self.col(rel, loc.line, loc.column)))
        elif kname == "CXX_BASE_SPECIFIER":
            usr, _ = self.target(c.referenced)
            if usr and scope:
                loc = c.location
                self.rels.add(("inherits", scope, usr, None, None, rel, loc.line, None))
        if kname == "MACRO_DEFINITION" or kname == "MACRO_INSTANTIATION":
            return
        for ch in c.get_children():
            self.visit(ch, rel, new_scope, new_func, new_local)

    def declare(self, c, kname, usr, rel):
        loc = c.location
        line = loc.line
        col = self.col(rel, line, loc.column)
        defn = c.is_definition() or kname in ("NAMESPACE", "MACRO_DEFINITION", "ENUM_CONSTANT_DECL",
                                              "TYPEDEF_DECL", "TYPE_ALIAS_DECL", "NAMESPACE_ALIAS",
                                              "CONCEPT_DECL", "TYPE_ALIAS_TEMPLATE_DECL")
        name = self.unabs(c.spelling) or "(unnamed)"
        end_col = col + len(name) if self.text_at(rel, line, col, len(name)) == name else col + 1
        role = "definition" if defn else "declaration"
        self.occs.add((usr, rel, line, col, line, end_col, role, self.parent_key(c)))
        k = (usr, rel, line, col)
        if k in self.seen_decl:
            return
        self.seen_decl.add(k)
        ext = c.extent
        s, e = ext.start, ext.end
        kind = _KIND_NAMES[kname]
        parent = self.parent_key(c)
        if kname == "FUNCTION_TEMPLATE" and c.semantic_parent is not None and \
                c.semantic_parent.kind.name in ("CLASS_DECL", "STRUCT_DECL", "CLASS_TEMPLATE"):
            kind = "method_template"
        sig = None
        if kname in _FUNC or kname in ("FIELD_DECL", "VAR_DECL", "TYPEDEF_DECL", "TYPE_ALIAS_DECL"):
            try:
                sig = c.type.spelling
            except Exception:  # noqa: BLE001
                sig = None
        try:
            doc = comments.clean(c.raw_comment, rel)
        except Exception:  # noqa: BLE001
            doc = None
        if not doc:  # the comment block directly above the declaration, by the file's comment type
            self.col(rel, 1, 1)
            if rel not in self.text_lines:
                self.text_lines[rel] = [b.decode("utf-8", "replace") for b in self.lines.get(rel) or []]
            doc = comments.comment_above(self.text_lines[rel], s.line, rel)
        self.symbols.append(dict(
            key=usr, name=name, qualified_name=self.qualified(c), kind=kind, path=rel,
            start=(s.line, self.col(rel, s.line, s.column)), end=(e.line, self.col(rel, e.line, e.column)),
            name_pos=(line, col), is_definition=defn, parent_key=parent,
            display_name=self.unabs(c.displayname) or name, signature=self.unabs(sig), documentation=doc or None))
        if kname in _FUNC and defn and (rel, usr) not in self.stmts:
            try:
                self.function_statements(c, rel, usr)
            except Exception:  # noqa: BLE001  (a statement the walk does not understand never stops indexing)
                self.stmts.pop((rel, usr), None)
        if kname in ("CXX_METHOD", "DESTRUCTOR") and self.overridden is not None:
            for o in self.overridden(c):
                ousr, _ = self.target(o)
                if ousr:
                    self.rels.add(("overrides", usr, ousr, None, None, None, None, None))

    # statements, for the standard-form notes and the abstraction of function bodies -----------
    def src(self, rel, start, end):
        """Source text between two libclang locations of one file (byte columns), on one line."""
        self.col(rel, 1, 1)  # loads the file
        lines = self.lines.get(rel) or []
        sl, sc, el, ec = start.line, start.column, end.line, end.column
        if not (0 < sl <= len(lines)) or (el, ec) < (sl, sc):
            return ""
        if sl == el:
            raw = lines[sl - 1][sc - 1: ec - 1]
        else:
            raw = b"\n".join([lines[sl - 1][sc - 1:]] + lines[sl: el - 1] + ([lines[el - 1][: ec - 1]] if el <= len(lines) else []))
        return " ".join(raw.decode("utf-8", "replace").split())[:300]

    def function_statements(self, fn, rel, usr):
        body = None
        for ch in fn.get_children():
            if ch.kind.name == "COMPOUND_STMT":
                body = ch
        if body is None:
            return
        out = self.stmts[(rel, usr)] = []
        self.block(body, rel, out, None, 0)

    def block(self, c, rel, out, parent, depth):
        kids = list(c.get_children()) if c.kind.name == "COMPOUND_STMT" else [c]
        for st in kids:
            self.stmt(st, rel, out, parent, depth)

    def add_stmt(self, c, rel, out, parent, kind, parts):
        s, e = c.extent.start, c.extent.end
        out.append([s.line, e.line, kind, parent, parts])
        return len(out) - 1

    def stmt(self, c, rel, out, parent, depth):
        if depth > 10 or len(out) > 4000:
            return
        s, e = c.extent.start, c.extent.end
        if s.file is None or self.rel(s.file) != rel or e.line < s.line:
            return
        k = c.kind.name
        ch = list(c.get_children())
        # a statement that a macro expands to (REQUIRE(...), PetscCall(...)): one record with the text
        # as written, nothing inside it
        word = _KEYWORD.get(k)
        whole = self.src(rel, s, e)
        if (word and not whole.startswith(word)) or (k == "DECL_STMT" and any(
                v.kind.name == "VAR_DECL" and v.spelling not in whole for v in ch)):
            self.add_stmt(c, rel, out, parent, "macro", {"text": whole})
            return
        if k in ("FOR_STMT", "CXX_FOR_RANGE_STMT", "WHILE_STMT"):
            body = ch[-1] if ch else None
            head = self.src(rel, s, body.extent.start) if body is not None else self.src(rel, s, e)
            i = self.add_stmt(c, rel, out, parent, {"FOR_STMT": "for", "CXX_FOR_RANGE_STMT": "range_for",
                                                    "WHILE_STMT": "while"}[k], {"head": head})
            if body is not None:
                self.block(body, rel, out, i, depth + 1)
        elif k == "DO_STMT":
            body = ch[0] if ch else None
            tail = self.src(rel, body.extent.end, e) if body is not None else ""
            i = self.add_stmt(c, rel, out, parent, "do", {"head": tail})
            if body is not None:
                self.block(body, rel, out, i, depth + 1)
        elif k == "IF_STMT" and len(ch) >= 2:
            then, els = ch[-1], None
            if len(ch) >= 3 and "else" in self.src(rel, ch[-2].extent.end, ch[-1].extent.start):
                then, els = ch[-2], ch[-1]
            i = self.add_stmt(c, rel, out, parent, "if", {"head": self.src(rel, s, then.extent.start)})
            self.block(then, rel, out, i, depth + 1)
            if els is not None:
                j = self.add_stmt(els, rel, out, i, "else", {"elseif": els.kind.name == "IF_STMT"})
                self.block(els, rel, out, j, depth + 1)
        elif k == "SWITCH_STMT" and ch:
            body = ch[-1]
            i = self.add_stmt(c, rel, out, parent, "switch", {"head": self.src(rel, s, body.extent.start)})
            cur_case = None
            for cs in (body.get_children() if body.kind.name == "COMPOUND_STMT" else []):
                if cs.kind.name in ("CASE_STMT", "DEFAULT_STMT"):
                    # Flatten stacked case labels (case A: case B: body) onto the inner case body
                    heads = []
                    node = cs
                    while node.kind.name in ("CASE_STMT", "DEFAULT_STMT"):
                        sub = list(node.get_children())
                        h = self.src(rel, node.extent.start, sub[-1].extent.start) if sub else self.src(rel, node.extent.start, node.extent.end)
                        heads.append(h.strip())
                        if sub and sub[-1].kind.name in ("CASE_STMT", "DEFAULT_STMT"):
                            node = sub[-1]
                        else:
                            break
                    sub = list(node.get_children())
                    j = self.add_stmt(cs, rel, out, i, "case", {"head": " ".join(heads)[:120]})
                    cur_case = j
                    if sub:
                        self.block(sub[-1], rel, out, j, depth + 2)
                else:
                    target = cur_case if cur_case is not None else i
                    before = len(out)
                    self.stmt(cs, rel, out, target, depth + 1)
                    if cur_case is not None and len(out) > before:
                        out[cur_case][1] = max(out[cur_case][1], max(r[1] for r in out[before:]))
        elif k == "CXX_TRY_STMT":
            i = self.add_stmt(c, rel, out, parent, "try", {})
            for x in ch:
                if x.kind.name == "COMPOUND_STMT":
                    self.block(x, rel, out, i, depth + 1)
                elif x.kind.name == "CXX_CATCH_STMT":
                    xs = list(x.get_children())
                    what = next((v.type.spelling for v in xs if v.kind.name == "VAR_DECL"), "...")
                    j = self.add_stmt(x, rel, out, i, "catch", {"what": what})
                    if xs:
                        self.block(xs[-1], rel, out, j, depth + 2)
        elif k == "COMPOUND_STMT":
            i = self.add_stmt(c, rel, out, parent, "block", {})
            self.block(c, rel, out, i, depth + 1)
        elif k == "RETURN_STMT":
            t = self.src(rel, s, e)
            self.add_stmt(c, rel, out, parent, "return", {"expr": t[6:].strip().rstrip(";").strip()})
        elif k in ("BREAK_STMT", "CONTINUE_STMT"):
            self.add_stmt(c, rel, out, parent, k[:-5].lower(), {})
        elif k == "DECL_STMT":
            vs = []
            for v in ch:
                if v.kind.name == "VAR_DECL":
                    t = self.src(rel, v.extent.start, v.extent.end)
                    init = t.split("=", 1)[1].strip() if "=" in t else ""
                    if not init and "{" in t:
                        init = t[t.index("{"):]
                    vs.append([v.spelling, v.type.spelling, init[:160]])
            if vs:
                self.add_stmt(c, rel, out, parent, "decl", {"vars": vs})
        elif k == "NULL_STMT":
            return
        else:
            # an expression used as a statement: a call, an assignment, a throw, ...
            t = self.src(rel, s, e)
            x = c
            while x.kind.name in ("UNEXPOSED_EXPR", "PAREN_EXPR", "EXPR_WITH_CLEANUPS") and list(x.get_children()):
                x = list(x.get_children())[0]
            parts = {"text": t}
            kind = "expr"
            if x.kind.name == "CXX_THROW_EXPR" or t.startswith("throw"):
                kind = "throw"
            elif (x.kind.name == "CALL_EXPR" and x.spelling.startswith("operator")
                  and x.spelling[8:] in _ASSIGN_OPS) or x.kind.name == "COMPOUND_ASSIGNMENT_OPERATOR" or (
                    x.kind.name == "BINARY_OPERATOR" and _assign_op(t)):
                kind = "assign"
            elif x.kind.name == "CALL_EXPR" and x.spelling.startswith("operator"):
                kind = "expr"
            elif x.kind.name == "CALL_EXPR" and x.spelling and x.spelling not in t:
                kind = "macro"
            elif x.kind.name == "CALL_EXPR":
                kind = "call"
                parts["callee"] = x.spelling
            self.add_stmt(c, rel, out, parent, kind, parts)

    def reference(self, c, rel, scope):
        usr, ref = self.target(c.referenced)
        if not usr:
            return
        loc = c.location
        if loc.file is not None and self.rel(loc.file) != rel:
            rel2 = self.rel(loc.file)
            if rel2 is None:
                return
            rel = rel2
        line = loc.line
        col = self.col(rel, line, loc.column)
        name = ref.spelling or ""
        if name and self.text_at(rel, line, col, len(name)) == name:
            end_col = col + len(name)
        else:
            e = c.extent.end
            end_col = self.col(rel, e.line, e.column) if e.line == line and e.column > loc.column else col + 1
        self.occs.add((usr, rel, line, col, line, end_col, "reference", scope))
        tk = ref.kind.name
        if scope and usr != scope and tk not in _FUNC and tk != "NAMESPACE":
            self.rels.add(("uses", scope, usr, None, None, rel, line, col))


def _overridden_fn(ci):
    """clang_getOverriddenCursors through ctypes (the python bindings do not wrap it)."""
    try:
        lib = ci.conf.lib
        f = lib.clang_getOverriddenCursors
        dispose = lib.clang_disposeOverriddenCursors
    except Exception:  # noqa: BLE001
        return None
    f.argtypes = [ci.Cursor, ctypes.POINTER(ctypes.POINTER(ci.Cursor)), ctypes.POINTER(ctypes.c_uint)]
    f.restype = None
    dispose.argtypes = [ctypes.POINTER(ci.Cursor)]
    dispose.restype = None

    def overridden(c):
        arr = ctypes.POINTER(ci.Cursor)()
        n = ctypes.c_uint(0)
        f(c, ctypes.byref(arr), ctypes.byref(n))
        out = []
        for i in range(n.value):
            oc = ci.Cursor()
            ctypes.memmove(ctypes.byref(oc), ctypes.byref(arr[i]), ctypes.sizeof(ci.Cursor))
            oc._tu = c._tu
            out.append(oc)
        if n.value:
            dispose(arr)
        return out

    return overridden


if __name__ == "__main__":
    json.dump(parse_tu(json.load(sys.stdin)), sys.stdout)
