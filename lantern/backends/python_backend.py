"""Python indexer: the standard library ast module, no dependencies, deterministic.

Produces the same records as the C++ backends (lantern.model): functions, classes and methods as
symbols; definitions and references as occurrences; calls, uses, inherits and imports
(as includes between indexed files) as relationships.

Ids: a symbol's key is 'py:<path>:<qualname>' (stable as long as the file and the name stay);
its qualified name is '<module>.<qualname>' with the module named by the file stem, as the scripts
import each other from their own directory. The stable target id is then
symbol:<qualified name>@<path>, as for C++.

Names are resolved within the indexed files only: definitions in the same file and in enclosing
functions, imported modules and imported names ('import x', 'from x import y as z', relative
imports), 'self.method' and 'cls.method' inside a class, and 'Class.member'. Calls through other
objects are not resolved (no type inference).
"""

import ast
import os
import platform
import re

from lantern.model import IndexData, OccRec, RelRec, SymbolRec

name = "python-ast"


def available(cfg):
    return True, ""


def _module_file(importer, dotted, level, files):
    """The indexed file a module name refers to, seen from the importing file, or None."""
    base = os.path.dirname(importer)
    for _ in range(max(0, level - 1)):
        base = os.path.dirname(base)
    parts = dotted.split(".") if dotted else []
    roots = [base] if level else [base, ""]
    for r in roots:
        stem = "/".join([p for p in [r] + parts if p])
        for cand in (stem + ".py", stem + "/__init__.py"):
            if cand in files:
                return cand
    return None


class _FileIndexer:
    def __init__(self, path, text, files, data):
        self.path = path
        self.lines = text.split("\n")
        self.files = files
        self.data = data
        self.module = os.path.splitext(os.path.basename(path))[0]
        if self.module == "__init__":
            self.module = os.path.basename(os.path.dirname(path)) or self.module
        self.defs = {}  # qualname -> key, for every def and class in this file
        self.kinds = {}

    # ---- positions: ast columns are utf-8 byte offsets; Lantern counts characters, 1-based
    def col(self, line, byte_off):
        if not (1 <= line <= len(self.lines)):
            return byte_off + 1
        return len(self.lines[line - 1].encode("utf-8")[:byte_off].decode("utf-8", "replace")) + 1

    def key(self, qualname):
        return f"py:{self.path}:{qualname}"

    # ---- pass 1: definitions
    def collect(self, tree):
        def walk(body, prefix, parent_key, in_class):
            for node in body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    q = prefix + node.name
                    k = self.key(q)
                    is_class = isinstance(node, ast.ClassDef)
                    kind = "class" if is_class else ("method" if in_class else "function")
                    self.defs[q] = k
                    self.kinds[q] = kind
                    start = min([node.lineno] + [d.lineno for d in node.decorator_list])
                    scol = min([node.col_offset] + [d.col_offset - 1 for d in node.decorator_list])
                    line = self.lines[node.lineno - 1] if node.lineno <= len(self.lines) else ""
                    m = re.search(r"\b(?:def|class)\s+(" + re.escape(node.name) + r")\b", line)
                    ncol = (len(line[:m.start(1)]) + 1) if m else self.col(node.lineno, node.col_offset)
                    if is_class:
                        bases = ", ".join(ast.unparse(b) for b in node.bases + node.keywords)
                        sig = f"class {node.name}" + (f"({bases})" if bases else "")
                    else:
                        sig = ("async def " if isinstance(node, ast.AsyncFunctionDef) else "def ") + \
                            f"{node.name}({ast.unparse(node.args)})" + \
                            (f" -> {ast.unparse(node.returns)}" if node.returns else "")
                    self.data.add_symbol(SymbolRec(
                        key=k, name=node.name, qualified_name=f"{self.module}.{q}", kind=kind, path=self.path,
                        start=(start, self.col(start, max(0, scol))),
                        end=(node.end_lineno, self.col(node.end_lineno, node.end_col_offset)),
                        name_pos=(node.lineno, ncol), is_definition=True, parent_key=parent_key,
                        display_name=f"{self.module}.{q}", signature=sig, documentation=ast.get_docstring(node)))
                    self.data.occurrences.add(OccRec(k, self.path, node.lineno, ncol, node.lineno, ncol + len(node.name),
                                                     "definition", parent_key))
                    walk(node.body, q + ".", k, is_class)
                elif isinstance(node, (ast.If, ast.Try, ast.With, ast.AsyncWith, ast.For, ast.AsyncFor, ast.While)):
                    # definitions under if/try/with at the same level (if __name__ == ..., try: import ...)
                    for field in ("body", "orelse", "finalbody"):
                        walk(getattr(node, field, []) or [], prefix, parent_key, in_class)
                    for h in getattr(node, "handlers", []) or []:
                        walk(h.body, prefix, parent_key, in_class)
        walk(tree.body, "", None, False)


def _resolve_symbol(module_file, attr, by_file):
    """Key of top-level name attr defined in module_file (indexed), or None."""
    return by_file.get(module_file, {}).get(attr)


class _Refs(ast.NodeVisitor):
    """Pass 2: references, calls, uses, inheritance and imports."""

    def __init__(self, fx, by_file):
        self.fx = fx
        self.by_file = by_file  # path -> {qualname: key}
        self.by_key = {k: (p, q) for p, defs in by_file.items() for q, k in defs.items()}
        self.scope = []  # stack of (qualname, key, kind)
        self.imports = {}  # local name -> ("module", path) or ("symbol", key)

    # ---- name lookup
    def lookup(self, name_):
        fx = self.fx
        quals = [q for q, _, _ in self.scope]
        # nested definitions of enclosing functions, innermost first (class bodies do not nest names)
        for i in range(len(quals) - 1, -1, -1):
            if self.scope[i][2] == "class":
                continue
            q = quals[i] + "." + name_
            if q in fx.defs:
                return ("symbol", fx.defs[q])
        if name_ in fx.defs:
            return ("symbol", fx.defs[name_])
        return self.imports.get(name_)

    def enclosing(self):
        for q, k, kind in reversed(self.scope):
            if kind != "class":
                return k
        return self.scope[-1][1] if self.scope else None

    def enclosing_class(self):
        for q, k, kind in reversed(self.scope):
            if kind == "class":
                return q
        return None

    def resolve(self, node):
        """(symbol key, line, col, end col) for a Name or Attribute that names an indexed symbol."""
        fx = self.fx
        if isinstance(node, ast.Name):
            r = self.lookup(node.id)
            if r and r[0] == "symbol":
                c = fx.col(node.lineno, node.col_offset)
                return r[1], node.lineno, c, c + len(node.id)
            return None
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            base, attr = node.value.id, node.attr
            key = None
            if base in ("self", "cls") and self.enclosing_class():
                key = fx.defs.get(self.enclosing_class() + "." + attr)
            else:
                r = self.lookup(base)
                if r and r[0] == "module":
                    key = _resolve_symbol(r[1], attr, self.by_file)
                elif r and r[0] == "symbol" and r[1] in self.by_key:
                    # Class.member, for a class in this file or an imported one
                    path, q = self.by_key[r[1]]
                    key = self.by_file[path].get(q + "." + attr)
            if key:
                end = fx.col(node.end_lineno, node.end_col_offset)
                return key, node.end_lineno, end - len(attr), end
        return None

    def ref(self, node, call=False):
        hit = self.resolve(node)
        if not hit:
            return False
        key, line, c0, c1 = hit
        src = self.enclosing()
        self.fx.data.occurrences.add(OccRec(key, self.fx.path, line, c0, line, c1, "reference", src))
        if src and src != key:
            self.fx.data.relationships.add(RelRec("calls" if call else "uses", src, key, site_path=self.fx.path,
                                                  site_line=line, site_col=c0))
        return True

    # ---- visitors
    def _def(self, node, kind):
        q = ".".join([s[0] for s in self.scope[-1:]] + [node.name]) if self.scope else node.name
        k = self.fx.defs.get(q)
        for d in node.decorator_list:
            self.visit(d)
        if kind == "class":
            for b in node.bases:
                hit = self.resolve(b)
                if hit and k:
                    self.fx.data.relationships.add(RelRec("inherits", k, hit[0], site_path=self.fx.path,
                                                          site_line=hit[1], site_col=hit[2]))
                self.visit(b)
        else:
            self.visit(node.args)
            if node.returns:
                self.visit(node.returns)
        self.scope.append((q, k, kind))
        for s in node.body:
            self.visit(s)
        self.scope.pop()

    def visit_FunctionDef(self, node):
        self._def(node, "method" if self.scope and self.scope[-1][2] == "class" else "function")

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node):
        self._def(node, "class")

    def _import_site(self, node, path):
        if path:
            self.fx.data.relationships.add(RelRec("includes", src_path=self.fx.path, dst_path=path,
                                                  site_path=self.fx.path, site_line=node.lineno,
                                                  site_col=self.fx.col(node.lineno, node.col_offset)))

    def visit_Import(self, node):
        for a in node.names:
            path = _module_file(self.fx.path, a.name, 0, self.fx.files)
            self._import_site(node, path)
            # 'import a.b' binds a; 'import a.b as c' binds c to a.b
            local = a.asname or a.name.split(".")[0]
            bound = path if a.asname or "." not in a.name else _module_file(self.fx.path, local, 0, self.fx.files)
            if bound:
                self.imports[local] = ("module", bound)

    def visit_ImportFrom(self, node):
        mod = _module_file(self.fx.path, node.module or "", node.level, self.fx.files)
        self._import_site(node, mod)
        for a in node.names:
            local = a.asname or a.name
            sub = _module_file(self.fx.path, ((node.module + ".") if node.module else "") + a.name, node.level,
                               self.fx.files)
            if mod and a.name in self.by_file.get(mod, {}):
                self.imports[local] = ("symbol", self.by_file[mod][a.name])
            elif sub:
                self.imports[local] = ("module", sub)
                self._import_site(node, sub)

    def visit_Call(self, node):
        if not self.ref(node.func, call=True):
            self.visit(node.func)
        for a in node.args:
            self.visit(a)
        for kw in node.keywords:
            self.visit(kw.value)

    def visit_Name(self, node):
        if isinstance(node.ctx, ast.Load):
            self.ref(node)

    def visit_Attribute(self, node):
        if isinstance(node.ctx, ast.Load) and self.ref(node):
            return
        self.visit(node.value)


def run(repo, cfg, files, log):
    data = IndexData()
    data.indexer = f"python-ast (Python {platform.python_version()})"
    py = sorted(p for p in files if p.endswith(".py"))
    fset = frozenset(py)
    parsed = {}
    for p in py:
        try:
            with open(os.path.join(repo, p), "rb") as f:
                raw = f.read()
            text = raw.decode("utf-8", "replace")
            tree = ast.parse(raw, filename=p)
        except (OSError, SyntaxError, ValueError) as e:
            data.warnings.append(f"{p}: not parsed ({e.__class__.__name__}: {e})")
            continue
        fx = _FileIndexer(p, text, fset, data)
        fx.collect(tree)
        parsed[p] = (fx, tree)
    by_file = {p: fx.defs for p, (fx, _) in parsed.items()}
    for p, (fx, tree) in parsed.items():
        # module-level imports first, so names used above a late import still resolve
        v = _Refs(fx, by_file)
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                v.visit(node)
        v.visit(tree)
    data.paths = set(parsed)
    log(f"python: {len(parsed)} files, {sum(len(fx.defs) for fx, _ in parsed.values())} definitions")
    return data
