"""TypeScript and JavaScript indexer: stdlib-only tokenizer/parser, deterministic, zero dependencies.

Produces the same records as the C++ and Python backends (lantern.model): functions, arrow
functions, classes, methods, interfaces, type aliases and enums as symbols; definitions and
references as occurrences; calls, uses, inherits and imports (as includes between indexed files)
as relationships; and control-flow statements inside function bodies for region slicing.

Ids: a symbol's key is 'ts:<path>:<qualname>' and its qualified name is '<module>.<qualname>'.
"""

import os
import re

from lantern.model import IndexData, OccRec, RelRec, SymbolRec

name = "ts-js"

TS_JS_EXTS = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")

_KEYWORDS = frozenset({
    "abstract", "as", "async", "await", "break", "case", "catch", "class", "const", "continue",
    "debugger", "declare", "default", "delete", "do", "else", "enum", "export", "extends", "false",
    "finally", "for", "from", "function", "get", "if", "implements", "import", "in", "infer",
    "instanceof", "interface", "is", "keyof", "let", "module", "namespace", "never", "new", "null",
    "number", "object", "of", "override", "package", "private", "protected", "public", "readonly",
    "require", "return", "satisfies", "set", "static", "string", "super", "switch", "symbol",
    "this", "throw", "true", "try", "type", "typeof", "undefined", "unique", "unknown", "var",
    "void", "while", "with", "yield", "boolean", "bigint", "any",
})

_REGEX_PREV_KW = frozenset({
    "return", "throw", "case", "in", "of", "typeof", "void", "delete", "new", "yield", "await", "else",
})
_REGEX_PREV_PUNC = frozenset({
    "(", "[", "{", ",", ";", ":", "?", "=", "==", "===", "!=", "!==", "+", "-", "*", "%",
    "&", "&&", "|", "||", "^", "!", "~", "<", "<=", ">", ">=", "=>", "??",
})

_CLEAN_JSDOC_LINE = re.compile(r"^\s*\* ?")


def available(cfg):
    return True, ""


def _clean_doc(raw):
    """Strip /** ... */ markers from a JSDoc comment block."""
    s = raw.strip()
    if s.startswith("/**"):
        s = s[3:]
    elif s.startswith("/*"):
        s = s[2:]
    if s.endswith("*/"):
        s = s[:-2]
    lines = [_CLEAN_JSDOC_LINE.sub("", ln).rstrip() for ln in s.splitlines()]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines).strip() or None


def _tokenize(text):
    """Tokenize TS/JS source into (kind, value, line, col, end_line, end_col) tuples.

    Kinds: 'id', 'str', 'num', 'punc', 'doc'. Regular comments are skipped; JSDoc blocks are
    emitted as 'doc' tokens so declarations immediately following them attach documentation.
    """
    tokens = []
    n = len(text)
    i = 0
    line = 1
    col = 1

    def adv(k=1):
        nonlocal i, line, col
        for _ in range(k):
            if text[i] == "\n":
                line += 1
                col = 1
            else:
                col += 1
            i += 1

    prev_kind, prev_val = "punc", ";"
    while i < n:
        ch = text[i]
        if ch in " \t\r\n":
            adv()
            continue
        # Line comment
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                adv()
            continue
        # Block comment / JSDoc
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            sl, sc, start_i = line, col, i
            is_doc = i + 2 < n and text[i + 2] == "*" and (i + 3 >= n or text[i + 3] != "/")
            adv(2)
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                adv()
            if i + 1 < n:
                adv(2)
            if is_doc:
                tokens.append(("doc", text[start_i:i], sl, sc, line, col))
            continue
        # Regex literal heuristic (never treat JSX closing '</tag>' or '</>' as a regex literal)
        is_jsx_close = prev_kind == "punc" and prev_val == "<" and i + 1 < n and (text[i + 1].isalpha() or text[i + 1] in ("_", "$", ">"))
        if ch == "/" and not is_jsx_close and ((prev_kind == "punc" and prev_val in _REGEX_PREV_PUNC)
                                               or (prev_kind == "id" and prev_val in _REGEX_PREV_KW)):
            sl, sc, start_i = line, col, i
            adv()
            in_cls = False
            while i < n and text[i] != "\n":
                if text[i] == "\\" and i + 1 < n:
                    adv(2)
                    continue
                if text[i] == "[":
                    in_cls = True
                elif text[i] == "]":
                    in_cls = False
                elif text[i] == "/" and not in_cls:
                    adv()
                    while i < n and text[i].isalpha():
                        adv()
                    break
                adv()
            tokens.append(("str", text[start_i:i], sl, sc, line, col))
            prev_kind, prev_val = "str", ""
            continue
        # String literals
        if ch in ("'", '"'):
            sl, sc, start_i, quote = line, col, i, ch
            adv()
            while i < n and text[i] != quote:
                if text[i] == "\\" and i + 1 < n:
                    adv(2)
                elif text[i] == "\n":
                    break
                else:
                    adv()
            if i < n and text[i] == quote:
                adv()
            tokens.append(("str", text[start_i:i], sl, sc, line, col))
            prev_kind, prev_val = "str", ""
            continue
        # Template literals (track nested ${...} braces, strings, and comments cleanly)
        if ch == "`":
            sl, sc, start_i = line, col, i
            adv()
            depth = 0
            while i < n:
                if text[i] == "\\" and i + 1 < n:
                    adv(2)
                    continue
                if depth == 0:
                    if text[i] == "`":
                        adv()
                        break
                    if text[i] == "$" and i + 1 < n and text[i + 1] == "{":
                        depth = 1
                        adv(2)
                        continue
                    adv()
                else:
                    if text[i] in ("'", '"'):
                        qch = text[i]
                        adv()
                        while i < n and text[i] != qch:
                            if text[i] == "\\" and i + 1 < n:
                                adv(2)
                            elif text[i] == "\n":
                                break
                            else:
                                adv()
                        if i < n and text[i] == qch:
                            adv()
                        continue
                    if text[i] == "/" and i + 1 < n and text[i + 1] == "/":
                        while i < n and text[i] != "\n":
                            adv()
                        continue
                    if text[i] == "/" and i + 1 < n and text[i + 1] == "*":
                        adv(2)
                        while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                            adv()
                        if i + 1 < n:
                            adv(2)
                        continue
                    if text[i] == "{":
                        depth += 1
                    elif text[i] == "}":
                        depth -= 1
                    adv()
            tokens.append(("str", text[start_i:i], sl, sc, line, col))
            prev_kind, prev_val = "str", ""
            continue
        # Identifier
        if ch.isalpha() or ch in ("_", "$"):
            sl, sc, start_i = line, col, i
            while i < n and (text[i].isalnum() or text[i] in ("_", "$")):
                adv()
            val = text[start_i:i]
            tokens.append(("id", val, sl, sc, line, col))
            prev_kind, prev_val = "id", val
            continue
        # Number
        if ch.isdigit():
            sl, sc, start_i = line, col, i
            while i < n and (text[i].isalnum() or text[i] in (".", "_")):
                adv()
            val = text[start_i:i]
            tokens.append(("num", val, sl, sc, line, col))
            prev_kind, prev_val = "num", val
            continue
        # Multi-character punctuators
        sl, sc = line, col
        two = text[i:i + 2]
        three = text[i:i + 3]
        if three in ("===", "!==", "...", ">>>", "??=", "&&=", "||="):
            adv(3)
            val = three
        elif two in ("=>", "==", "!=", "<=", ">=", "&&", "||", "??", "?.", "::", "++", "--", "+=", "-=", "*=", "/="):
            adv(2)
            val = two
        else:
            adv(1)
            val = ch
        tokens.append(("punc", val, sl, sc, line, col))
        prev_kind, prev_val = "punc", val
    return tokens


def _unquote(s):
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"', "`"):
        return s[1:-1]
    return s


def _resolve_module(importer, spec, files):
    """Resolve a relative TS/JS module specifier to an indexed file path, or None."""
    if not spec or not spec.startswith("."):
        return None
    base_dir = os.path.dirname(importer)
    joined = os.path.normpath(os.path.join(base_dir, spec)).replace(os.sep, "/")
    if joined == ".":
        joined = ""
    elif joined.startswith("./"):
        joined = joined[2:]
    if joined and joined in files:
        return joined
    # TypeScript ESM imports often write './foo.js' when the source file is './foo.ts' or './foo.tsx'
    root, ext = os.path.splitext(joined)
    if joined and ext in (".js", ".jsx", ".mjs", ".cjs"):
        for cand_ext in (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx"):
            if root + cand_ext in files:
                return root + cand_ext
    if joined:
        for cand_ext in TS_JS_EXTS:
            if joined + cand_ext in files:
                return joined + cand_ext
    prefix = (joined + "/") if joined else ""
    for cand_ext in TS_JS_EXTS:
        if prefix + "index" + cand_ext in files:
            return prefix + "index" + cand_ext
    return None


def _matching_close(tokens, idx, open_ch, close_ch):
    """Index of the matching closing bracket starting at tokens[idx] == open_ch, or -1."""
    depth = 0
    for j in range(idx, len(tokens)):
        if tokens[j][0] == "punc":
            if tokens[j][1] == open_ch:
                depth += 1
            elif tokens[j][1] == close_ch:
                depth -= 1
                if depth == 0:
                    return j
    return -1


def _skip_generics(tokens, idx):
    """If tokens[idx] == '<', skip a balanced type-parameter list <...> (including constraint { ... }) and return next index."""
    if idx >= len(tokens) or tokens[idx][0] != "punc" or tokens[idx][1] != "<":
        return idx
    depth = 0
    bdep = 0
    for j in range(idx, len(tokens)):
        if tokens[j][0] == "punc":
            v = tokens[j][1]
            if v == "{":
                bdep += 1
            elif v == "}":
                if bdep == 0:
                    return idx
                bdep -= 1
            elif bdep == 0:
                if v == "<":
                    depth += 1
                elif v == ">":
                    depth -= 1
                    if depth == 0:
                        return j + 1
                elif v == ";":
                    return idx
    return idx


def _skip_type_annotation(tokens, idx, stop_at=("{", "=>", ";", "=")):
    """Skip a TypeScript ': Type' annotation up to a token in stop_at.

    Distinguishes object-type literals (e.g. ': { a: number }' or ': null | { a: number }')
    from function bodies '{ ... }' and allows function-type arrows '=>' when stop_at excludes '=>'.
    """
    if idx >= len(tokens) or tokens[idx][0] != "punc" or tokens[idx][1] != ":":
        return idx
    j = idx + 1
    depth_p = depth_b = depth_a = 0
    while j < len(tokens):
        k, v = tokens[j][0], tokens[j][1]
        if k == "punc":
            if v in ("(", "["):
                depth_p += 1
            elif v in (")", "]"):
                if depth_p == 0:
                    return j
                depth_p -= 1
            elif v == "<":
                depth_a += 1
            elif v == ">" and depth_a > 0:
                depth_a -= 1
            elif v == "{":
                if depth_p == 0 and depth_a == 0 and depth_b == 0 and "{" in stop_at:
                    prev_v = tokens[j - 1][1] if j > idx else ""
                    if prev_v not in (":", "|", "&", "<", ",", "=>", "extends"):
                        return j
                depth_b += 1
            elif v == "}":
                if depth_b == 0:
                    return j
                depth_b -= 1
            elif depth_p == 0 and depth_b == 0 and depth_a == 0 and v in stop_at:
                return j
        j += 1
    return j


def _sig_slice(lines, start_line, end_line):
    """Compact 1-line signature from source lines."""
    raw = " ".join(lines[start_line - 1:min(end_line, start_line + 3)]).strip()
    raw = re.sub(r"\s+", " ", raw)
    cut = raw.find("{")
    if cut > 0:
        raw = raw[:cut].strip()
    return raw[:180]


def _collect_block_stmts(tokens, start_i, end_i):
    """Extract control-flow statement ranges inside a brace-delimited function body."""
    out = []

    def walk(a, b, parent, depth):
        if depth > 10:
            return
        i = a
        while i < b:
            tk, tv, ln, _, _, _ = tokens[i]
            if tk == "id" and tv in ("if", "for", "while", "switch", "try", "catch", "return", "throw"):
                if tv in ("return", "throw"):
                    j = i + 1
                    pdep = bdep = 0
                    while j < b:
                        if tokens[j][0] == "punc":
                            pv = tokens[j][1]
                            if pv in ("(", "["):
                                pdep += 1
                            elif pv in (")", "]"):
                                pdep = max(0, pdep - 1)
                            elif pv == "{":
                                bdep += 1
                            elif pv == "}":
                                if bdep == 0:
                                    break
                                bdep -= 1
                            elif pv == ";" and pdep == 0 and bdep == 0:
                                break
                        j += 1
                    el = tokens[min(j, b - 1)][4]
                    out.append([ln, el, tv, parent, {}])
                    i = j + 1
                    continue
                # Block-bearing statement
                j = i + 1
                if j < b and tokens[j][0] == "punc" and tokens[j][1] == "(":
                    c = _matching_close(tokens, j, "(", ")")
                    if c > 0:
                        j = c + 1
                if j < b and tokens[j][0] == "punc" and tokens[j][1] == "{":
                    c = _matching_close(tokens, j, "{", "}")
                    if c > 0 and c <= b:
                        idx = len(out)
                        out.append([ln, tokens[c][4], tv, parent, {"head": tv}])
                        walk(j + 1, c, idx, depth + 1)
                        i = c + 1
                        continue
            i += 1

    walk(start_i + 1, end_i, None, 0)
    return out


class _FileIndexer:
    def __init__(self, path, text, files, data):
        self.path = path
        self.text = text
        self.lines = text.split("\n")
        self.files = files
        self.data = data
        stem = os.path.splitext(os.path.basename(path))[0]
        if stem == "index":
            stem = os.path.basename(os.path.dirname(path)) or stem
        self.module = stem
        self.tokens = _tokenize(text)
        self.defs = {}        # qualname -> key
        self.kinds = {}       # qualname -> kind
        self.exports = {}     # exported_name -> key (including 'default')
        self.imports = []     # (local_name, target_file, imported_name_or_star_or_default, line, col)
        self.inherits = []    # (class_key, base_name, line, col)
        self.bodies = []      # (key, qualname, kind, body_tok_start, body_tok_end, class_prefix)

    def key(self, qualname):
        return f"ts:{self.path}:{qualname}"

    def _doc_before(self, idx, decl_line):
        if idx > 0 and tokens_kind(self.tokens, idx - 1) == "doc":
            dt = self.tokens[idx - 1]
            if decl_line - dt[4] <= 2:
                return _clean_doc(dt[1])
        return None

    def _add_sym(self, qualname, short_name, kind, start, end, name_pos, parent_key, sig, doc, exported=False):
        k = self.key(qualname)
        qname = f"{self.module}.{qualname}"
        rec = SymbolRec(
            key=k, name=short_name, qualified_name=qname, kind=kind, path=self.path,
            start=start, end=end, name_pos=name_pos, is_definition=True,
            parent_key=parent_key, signature=sig, documentation=doc,
        )
        self.data.add_symbol(rec)
        self.data.occurrences.add(OccRec(
            key=k, path=self.path,
            start_line=name_pos[0], start_col=name_pos[1],
            end_line=name_pos[0], end_col=name_pos[1] + len(short_name),
            role="definition", enclosing_key=parent_key,
        ))
        self.defs[qualname] = k
        self.kinds[qualname] = kind
        if exported or "." not in qualname:
            self.exports.setdefault(short_name, k)
        return k

    def parse_pass1(self):
        toks = self.tokens
        n = len(toks)
        i = 0
        while i < n:
            tk, tv, ln, col, _, _ = toks[i]
            if tk == "doc":
                i += 1
                continue

            # ---- import / re-export statements
            if tk == "id" and tv == "import":
                i = self._parse_import(i)
                continue
            if tk == "id" and tv == "export":
                # Check for re-export: export { ... } from '...' or export * from '...'
                j = self._try_reexport(i)
                if j is not None:
                    i = j
                    continue

            # Skip leading export/default/declare/async/abstract modifiers
            decl_start_idx = i
            exported = False
            is_default = False
            while i < n and toks[i][0] == "id" and toks[i][1] in ("export", "default", "declare", "async", "abstract"):
                if toks[i][1] == "export":
                    exported = True
                elif toks[i][1] == "default":
                    is_default = True
                i += 1
            if i >= n:
                break
            tk, tv, ln, col, _, _ = toks[i]
            sl, sc = toks[decl_start_idx][2], toks[decl_start_idx][3]
            doc = self._doc_before(decl_start_idx, sl)

            # ---- function declaration
            if tk == "id" and tv == "function":
                j = i + 1
                if j < n and toks[j][0] == "punc" and toks[j][1] == "*":
                    j += 1
                if j < n and toks[j][0] == "id":
                    fn_name, nln, ncol = toks[j][1], toks[j][2], toks[j][3]
                    k = _skip_generics(toks, j + 1)
                    if k < n and toks[k][0] == "punc" and toks[k][1] == "(":
                        cp = _matching_close(toks, k, "(", ")")
                        if cp > 0:
                            b = _skip_type_annotation(toks, cp + 1, stop_at=("{", ";"))
                            if b < n and toks[b][0] == "punc" and toks[b][1] == "{":
                                cb = _matching_close(toks, b, "{", "}")
                                if cb > 0:
                                    end_pos = (toks[cb][4], toks[cb][5])
                                    sym_k = self._add_sym(
                                        fn_name, fn_name, "function", (sl, sc), end_pos, (nln, ncol),
                                        None, _sig_slice(self.lines, sl, toks[b][2]), doc, exported=exported,
                                    )
                                    if is_default:
                                        self.exports["default"] = sym_k
                                    self.bodies.append((sym_k, fn_name, "function", b, cb, ""))
                                    stmts = _collect_block_stmts(toks, b, cb)
                                    if stmts:
                                        self.data.statements[(self.path, sym_k)] = stmts
                                    i = cb + 1
                                    continue

            # ---- class declaration
            if tk == "id" and tv == "class" and i + 1 < n and toks[i + 1][0] == "id":
                cls_name, nln, ncol = toks[i + 1][1], toks[i + 1][2], toks[i + 1][3]
                j = _skip_generics(toks, i + 2)
                bases = []
                while j < n and not (toks[j][0] == "punc" and toks[j][1] == "{"):
                    if toks[j][0] == "id" and toks[j][1] in ("extends", "implements"):
                        j += 1
                        while j < n and not (toks[j][0] == "punc" and toks[j][1] == "{") and not (toks[j][0] == "id" and toks[j][1] in ("extends", "implements")):
                            if toks[j][0] == "id" and toks[j][1] not in _KEYWORDS:
                                bases.append((toks[j][1], toks[j][2], toks[j][3]))
                                j = _skip_generics(toks, j + 1)
                            else:
                                j += 1
                    else:
                        j += 1
                if j < n and toks[j][0] == "punc" and toks[j][1] == "{":
                    cb = _matching_close(toks, j, "{", "}")
                    if cb > 0:
                        end_pos = (toks[cb][4], toks[cb][5])
                        cls_k = self._add_sym(
                            cls_name, cls_name, "class", (sl, sc), end_pos, (nln, ncol),
                            None, _sig_slice(self.lines, sl, toks[j][2]), doc, exported=exported,
                        )
                        if is_default:
                            self.exports["default"] = cls_k
                        for bname, bln, bcol in bases:
                            self.inherits.append((cls_k, bname, bln, bcol))
                        self._parse_class_body(cls_name, cls_k, j + 1, cb)
                        i = cb + 1
                        continue

            # ---- interface / enum / namespace
            if tk == "id" and tv in ("interface", "enum", "namespace") and i + 1 < n and toks[i + 1][0] == "id":
                sname, nln, ncol = toks[i + 1][1], toks[i + 1][2], toks[i + 1][3]
                j = _skip_generics(toks, i + 2)
                bases = []
                while j < n and not (toks[j][0] == "punc" and toks[j][1] == "{"):
                    if tv == "interface" and toks[j][0] == "id" and toks[j][1] == "extends":
                        j += 1
                        while j < n and not (toks[j][0] == "punc" and toks[j][1] == "{"):
                            if toks[j][0] == "id" and toks[j][1] not in _KEYWORDS:
                                bases.append((toks[j][1], toks[j][2], toks[j][3]))
                                j = _skip_generics(toks, j + 1)
                            else:
                                j += 1
                    else:
                        j += 1
                if j < n and toks[j][0] == "punc" and toks[j][1] == "{":
                    cb = _matching_close(toks, j, "{", "}")
                    if cb > 0:
                        sym_kind = "struct" if tv == "interface" else tv
                        sym_k = self._add_sym(
                            sname, sname, sym_kind, (sl, sc), (toks[cb][4], toks[cb][5]), (nln, ncol),
                            None, _sig_slice(self.lines, sl, toks[j][2]), doc, exported=exported,
                        )
                        if is_default:
                            self.exports["default"] = sym_k
                        for bname, bln, bcol in bases:
                            self.inherits.append((sym_k, bname, bln, bcol))
                        i = cb + 1
                        continue

            # ---- type alias: type Foo = ...
            if tk == "id" and tv == "type" and i + 1 < n and toks[i + 1][0] == "id":
                tname, nln, ncol = toks[i + 1][1], toks[i + 1][2], toks[i + 1][3]
                j = _skip_generics(toks, i + 2)
                if j < n and toks[j][0] == "punc" and toks[j][1] == "=":
                    end_i = self._skip_statement(j + 1)
                    sym_k = self._add_sym(
                        tname, tname, "type_alias", (sl, sc), (toks[end_i][4], toks[end_i][5]), (nln, ncol),
                        None, _sig_slice(self.lines, sl, sl), doc, exported=exported,
                    )
                    if is_default:
                        self.exports["default"] = sym_k
                    i = end_i + 1
                    continue

            # ---- export default ExistingName;
            if exported and is_default and tk == "id" and tv not in _KEYWORDS:
                if i + 1 >= n or (toks[i + 1][0] == "punc" and toks[i + 1][1] == ";"):
                    self.exports["default"] = self.defs.get(tv) or self.key(tv)
                    i += 1
                    continue

            # ---- const/let/var arrow function, function expression, or require()
            if tk == "id" and tv in ("const", "let", "var") and i + 1 < n:
                j = i + 1
                # CommonJS: const x = require('./foo') or const { a, b } = require('./foo')
                req_end = self._try_require(j)
                if req_end is not None:
                    i = req_end
                    continue
                if toks[j][0] == "id":
                    vname, nln, ncol = toks[j][1], toks[j][2], toks[j][3]
                    k = _skip_type_annotation(toks, j + 1, stop_at=("=", ";"))
                    if k < n and toks[k][0] == "punc" and toks[k][1] == "=":
                        rhs = k + 1
                        if rhs < n and toks[rhs][0] == "id" and toks[rhs][1] == "async":
                            rhs += 1
                        # Arrow function: (params) => { ... } or param => { ... } or function(...) { ... }
                        b = self._find_fn_expr_body(rhs)
                        if b is not None:
                            body_open, body_close = b
                            sym_k = self._add_sym(
                                vname, vname, "function", (sl, sc), (toks[body_close][4], toks[body_close][5]),
                                (nln, ncol), None, _sig_slice(self.lines, sl, toks[body_open][2]), doc, exported=exported,
                            )
                            if is_default:
                                self.exports["default"] = sym_k
                            if toks[body_open][0] == "punc" and toks[body_open][1] == "{":
                                self.bodies.append((sym_k, vname, "function", body_open, body_close, ""))
                                stmts = _collect_block_stmts(toks, body_open, body_close)
                                if stmts:
                                    self.data.statements[(self.path, sym_k)] = stmts
                            i = body_close + 1
                            continue

            # Skip nested blocks so we only collect top-level declarations in this loop
            if tk == "punc" and tv == "{":
                cb = _matching_close(toks, i, "{", "}")
                if cb > 0:
                    i = cb + 1
                    continue
            i += 1

    def _find_fn_expr_body(self, rhs):
        """If tokens[rhs:] starts a function expression or arrow function, return (body_open, body_close)."""
        toks = self.tokens
        n = len(toks)
        if rhs >= n:
            return None
        if toks[rhs][0] == "id" and toks[rhs][1] == "function":
            j = rhs + 1
            if j < n and toks[j][0] == "punc" and toks[j][1] == "*":
                j += 1
            if j < n and toks[j][0] == "id":
                j += 1
            j = _skip_generics(toks, j)
            if j < n and toks[j][0] == "punc" and toks[j][1] == "(":
                cp = _matching_close(toks, j, "(", ")")
                if cp > 0:
                    b = _skip_type_annotation(toks, cp + 1, stop_at=("{", ";"))
                    if b < n and toks[b][0] == "punc" and toks[b][1] == "{":
                        cb = _matching_close(toks, b, "{", "}")
                        if cb > 0:
                            return b, cb
            return None
        # Arrow function: <T>(...) : Ret => ...  OR  x => ...
        j = _skip_generics(toks, rhs)
        if j < n and toks[j][0] == "punc" and toks[j][1] == "(":
            cp = _matching_close(toks, j, "(", ")")
            if cp < 0:
                return None
            arr = _skip_type_annotation(toks, cp + 1)
        elif j < n and toks[j][0] == "id" and toks[j][1] not in _KEYWORDS:
            arr = j + 1
        else:
            return None
        if arr < n and toks[arr][0] == "punc" and toks[arr][1] == "=>":
            b = arr + 1
            if b < n and toks[b][0] == "punc" and toks[b][1] == "{":
                cb = _matching_close(toks, b, "{", "}")
                if cb > 0:
                    return b, cb
            elif b < n:
                end_i = self._skip_statement(b)
                return b, end_i
        return None

    def _skip_statement(self, idx):
        toks = self.tokens
        n = len(toks)
        pdep = bdep = 0
        j = idx
        start_ln = toks[idx][2] if idx < n else 1
        while j < n:
            tk, tv = toks[j][0], toks[j][1]
            if tk == "punc":
                if tv in ("(", "["):
                    pdep += 1
                elif tv in (")", "]"):
                    pdep = max(0, pdep - 1)
                elif tv == "{":
                    bdep += 1
                elif tv == "}":
                    if bdep == 0 and pdep == 0:
                        return max(idx, j - 1)
                    bdep -= 1
                elif tv == ";" and pdep == 0 and bdep == 0:
                    return j
            elif pdep == 0 and bdep == 0 and j > idx and toks[j][2] > start_ln and tk == "id" and tv in (
                "export", "import", "function", "class", "interface", "type", "enum", "const", "let", "var",
            ):
                return j - 1
            j += 1
        return max(idx, n - 1)

    def _parse_class_body(self, cls_name, cls_k, start_i, end_i):
        toks = self.tokens
        i = start_i
        while i < end_i:
            if toks[i][0] == "doc":
                i += 1
                continue
            m_start = i
            while i + 1 < end_i and toks[i][0] == "id" and toks[i][1] in (
                "public", "private", "protected", "static", "readonly", "async", "abstract", "override", "get", "set",
            ) and (toks[i + 1][0] == "id" or (toks[i + 1][0] == "punc" and toks[i + 1][1] == "*")):
                i += 1
            if i >= end_i:
                break
            if toks[i][0] == "punc" and toks[i][1] == "*":
                i += 1
            if i < end_i and toks[i][0] == "id":
                mname, nln, ncol = toks[i][1], toks[i][2], toks[i][3]
                sl, sc = toks[m_start][2], toks[m_start][3]
                doc = self._doc_before(m_start, sl)
                j = _skip_generics(toks, i + 1)
                # Method: name(...) { ... }
                if j < end_i and toks[j][0] == "punc" and toks[j][1] == "(":
                    cp = _matching_close(toks, j, "(", ")")
                    if cp > 0 and cp < end_i:
                        b = _skip_type_annotation(toks, cp + 1, stop_at=("{", ";"))
                        if b < end_i and toks[b][0] == "punc" and toks[b][1] == "{":
                            cb = _matching_close(toks, b, "{", "}")
                            if cb > 0 and cb < end_i:
                                q = f"{cls_name}.{mname}"
                                kind = "constructor" if mname == "constructor" else "method"
                                mk = self._add_sym(
                                    q, mname, kind, (sl, sc), (toks[cb][4], toks[cb][5]),
                                    (nln, ncol), cls_k, _sig_slice(self.lines, sl, toks[b][2]), doc,
                                )
                                self.bodies.append((mk, q, kind, b, cb, cls_name))
                                stmts = _collect_block_stmts(toks, b, cb)
                                if stmts:
                                    self.data.statements[(self.path, mk)] = stmts
                                i = cb + 1
                                continue
                # Arrow method field: name = (...) => { ... }
                k = _skip_type_annotation(toks, j, stop_at=("=", ";"))
                if k < end_i and toks[k][0] == "punc" and toks[k][1] == "=":
                    rhs = k + 1
                    if rhs < end_i and toks[rhs][0] == "id" and toks[rhs][1] == "async":
                        rhs += 1
                    fb = self._find_fn_expr_body(rhs)
                    if fb is not None and fb[1] < end_i:
                        q = f"{cls_name}.{mname}"
                        mk = self._add_sym(
                            q, mname, "method", (sl, sc), (toks[fb[1]][4], toks[fb[1]][5]),
                            (nln, ncol), cls_k, _sig_slice(self.lines, sl, toks[fb[0]][2]), doc,
                        )
                        if toks[fb[0]][0] == "punc" and toks[fb[0]][1] == "{":
                            self.bodies.append((mk, q, "method", fb[0], fb[1], cls_name))
                            stmts = _collect_block_stmts(toks, fb[0], fb[1])
                            if stmts:
                                self.data.statements[(self.path, mk)] = stmts
                        i = fb[1] + 1
                        continue
            if toks[i][0] == "punc" and toks[i][1] == "{":
                cb = _matching_close(toks, i, "{", "}")
                if cb > 0 and cb < end_i:
                    i = cb + 1
                    continue
            i += 1

    def _parse_import(self, start_i):
        toks = self.tokens
        n = len(toks)
        ln, col = toks[start_i][2], toks[start_i][3]
        i = start_i + 1
        # Side-effect import: import './side'
        if i < n and toks[i][0] == "str":
            target = _resolve_module(self.path, _unquote(toks[i][1]), self.files)
            if target:
                self.data.relationships.add(RelRec("includes", src_path=self.path, dst_path=target, site_path=self.path, site_line=ln, site_col=col))
            return i + 1
        if i < n and toks[i][0] == "id" and toks[i][1] == "type":
            i += 1
        bindings = []  # (local, imported)
        while i < n and not (toks[i][0] == "id" and toks[i][1] == "from") and not (toks[i][0] == "punc" and toks[i][1] == ";"):
            if toks[i][0] == "punc" and toks[i][1] == "{":
                cb = _matching_close(toks, i, "{", "}")
                if cb > 0:
                    j = i + 1
                    while j < cb:
                        if toks[j][0] == "id" and toks[j][1] == "type":
                            j += 1
                            continue
                        if toks[j][0] == "id":
                            orig = toks[j][1]
                            loc = orig
                            if j + 2 < cb and toks[j + 1][0] == "id" and toks[j + 1][1] == "as" and toks[j + 2][0] == "id":
                                loc = toks[j + 2][1]
                                j += 3
                            else:
                                j += 1
                            bindings.append((loc, orig))
                        else:
                            j += 1
                    i = cb + 1
                    continue
            elif toks[i][0] == "punc" and toks[i][1] == "*":
                if i + 2 < n and toks[i + 1][0] == "id" and toks[i + 1][1] == "as" and toks[i + 2][0] == "id":
                    bindings.append((toks[i + 2][1], "*"))
                    i += 3
                    continue
            elif toks[i][0] == "id" and toks[i][1] not in _KEYWORDS:
                bindings.append((toks[i][1], "default"))
            i += 1
        if i + 1 < n and toks[i][0] == "id" and toks[i][1] == "from" and toks[i + 1][0] == "str":
            target = _resolve_module(self.path, _unquote(toks[i + 1][1]), self.files)
            if target:
                self.data.relationships.add(RelRec("includes", src_path=self.path, dst_path=target, site_path=self.path, site_line=ln, site_col=col))
                for loc, orig in bindings:
                    self.imports.append((loc, target, orig, ln, col))
            return i + 2
        return i + 1

    def _try_reexport(self, start_i):
        toks = self.tokens
        n = len(toks)
        ln, col = toks[start_i][2], toks[start_i][3]
        i = start_i + 1
        if i < n and toks[i][0] == "id" and toks[i][1] == "type":
            i += 1
        if i < n and toks[i][0] == "punc" and toks[i][1] == "*":
            j = i + 1
            if j + 1 < n and toks[j][0] == "id" and toks[j][1] == "as":
                j += 2
            if j + 1 < n and toks[j][0] == "id" and toks[j][1] == "from" and toks[j + 1][0] == "str":
                target = _resolve_module(self.path, _unquote(toks[j + 1][1]), self.files)
                if target:
                    self.data.relationships.add(RelRec("includes", src_path=self.path, dst_path=target, site_path=self.path, site_line=ln, site_col=col))
                return j + 2
        if i < n and toks[i][0] == "punc" and toks[i][1] == "{":
            cb = _matching_close(toks, i, "{", "}")
            if cb > 0 and cb + 2 < n and toks[cb + 1][0] == "id" and toks[cb + 1][1] == "from" and toks[cb + 2][0] == "str":
                target = _resolve_module(self.path, _unquote(toks[cb + 2][1]), self.files)
                if target:
                    self.data.relationships.add(RelRec("includes", src_path=self.path, dst_path=target, site_path=self.path, site_line=ln, site_col=col))
                return cb + 3
        return None

    def _try_require(self, j):
        toks = self.tokens
        n = len(toks)
        bindings = []
        k = j
        if k < n and toks[k][0] == "punc" and toks[k][1] == "{":
            cb = _matching_close(toks, k, "{", "}")
            if cb < 0:
                return None
            p = k + 1
            while p < cb:
                if toks[p][0] == "id":
                    orig = toks[p][1]
                    loc = orig
                    if p + 2 < cb and toks[p + 1][0] == "punc" and toks[p + 1][1] == ":" and toks[p + 2][0] == "id":
                        loc = toks[p + 2][1]
                        p += 3
                    else:
                        p += 1
                    bindings.append((loc, orig))
                else:
                    p += 1
            k = cb + 1
        elif k < n and toks[k][0] == "id":
            bindings.append((toks[k][1], "*"))
            k += 1
        else:
            return None
        if k + 4 < n and toks[k][0] == "punc" and toks[k][1] == "=" and toks[k + 1][0] == "id" and toks[k + 1][1] == "require" \
                and toks[k + 2][0] == "punc" and toks[k + 2][1] == "(" and toks[k + 3][0] == "str":
            ln, col = toks[k + 1][2], toks[k + 1][3]
            target = _resolve_module(self.path, _unquote(toks[k + 3][1]), self.files)
            if target:
                self.data.relationships.add(RelRec("includes", src_path=self.path, dst_path=target, site_path=self.path, site_line=ln, site_col=col))
                for loc, orig in bindings:
                    self.imports.append((loc, target, orig, ln, col))
            return k + 5
        return None

    def resolve_pass2(self, by_file):
        """Resolve calls, references, and inheritance edges across indexed files."""
        env = dict(self.defs)  # local name -> key
        ns_map = {}            # local namespace name -> target file path
        for loc, target, orig, _, _ in self.imports:
            tf = by_file.get(target)
            if not tf:
                continue
            if orig == "*":
                ns_map[loc] = target
            elif orig == "default":
                if "default" in tf.exports:
                    env[loc] = tf.exports["default"]
                elif len(tf.exports) == 1:
                    env[loc] = next(iter(tf.exports.values()))
            elif orig in tf.exports:
                env[loc] = tf.exports[orig]
            elif orig in tf.defs:
                env[loc] = tf.defs[orig]

        # Inheritance edges
        for cls_k, bname, bln, bcol in self.inherits:
            dst = env.get(bname)
            if dst and dst != cls_k:
                self.data.relationships.add(RelRec(
                    "inherits", src_key=cls_k, dst_key=dst,
                    site_path=self.path, site_line=bln, site_col=bcol,
                ))
                self.data.occurrences.add(OccRec(
                    key=dst, path=self.path,
                    start_line=bln, start_col=bcol, end_line=bln, end_col=bcol + len(bname),
                    role="reference", enclosing_key=cls_k,
                ))

        # Body references & calls
        toks = self.tokens
        for sym_k, _q, _kind, b_open, b_close, cls_prefix in self.bodies:
            i = b_open + 1
            while i < b_close:
                tk, tv, ln, col, _, _ = toks[i]
                if tk != "id":
                    i += 1
                    continue
                # this.member inside a class method
                if tv == "this" and cls_prefix and i + 2 < b_close and toks[i + 1][0] == "punc" and toks[i + 1][1] == "." and toks[i + 2][0] == "id":
                    mem = toks[i + 2][1]
                    dst = self.defs.get(f"{cls_prefix}.{mem}")
                    if dst and dst != sym_k:
                        mln, mcol = toks[i + 2][2], toks[i + 2][3]
                        is_call = i + 3 < b_close and toks[i + 3][0] == "punc" and toks[i + 3][1] == "("
                        self._emit_ref(sym_k, dst, mem, mln, mcol, is_call)
                    i += 3
                    continue
                # Namespace import: ns.member
                if tv in ns_map and i + 2 < b_close and toks[i + 1][0] == "punc" and toks[i + 1][1] == "." and toks[i + 2][0] == "id":
                    tf = by_file.get(ns_map[tv])
                    mem = toks[i + 2][1]
                    dst = (tf.exports.get(mem) or tf.defs.get(mem)) if tf else None
                    if dst and dst != sym_k:
                        mln, mcol = toks[i + 2][2], toks[i + 2][3]
                        is_call = i + 3 < b_close and toks[i + 3][0] == "punc" and toks[i + 3][1] == "("
                        self._emit_ref(sym_k, dst, mem, mln, mcol, is_call)
                    i += 3
                    continue
                # Skip property access after '.' (not a bare identifier reference)
                if i > b_open and toks[i - 1][0] == "punc" and toks[i - 1][1] in (".", "?."):
                    i += 1
                    continue
                if tv not in _KEYWORDS:
                    dst = env.get(tv)
                    if dst and dst != sym_k:
                        nxt = _skip_generics(toks, i + 1)
                        is_call = nxt < b_close and toks[nxt][0] == "punc" and toks[nxt][1] == "("
                        self._emit_ref(sym_k, dst, tv, ln, col, is_call)
                i += 1

    def _emit_ref(self, src_k, dst_k, ident, ln, col, is_call):
        self.data.occurrences.add(OccRec(
            key=dst_k, path=self.path,
            start_line=ln, start_col=col, end_line=ln, end_col=col + len(ident),
            role="reference", enclosing_key=src_k,
        ))
        self.data.relationships.add(RelRec(
            "calls" if is_call else "uses", src_key=src_k, dst_key=dst_k,
            site_path=self.path, site_line=ln, site_col=col,
        ))


def tokens_kind(toks, idx):
    return toks[idx][0] if 0 <= idx < len(toks) else ""


def run(repo, cfg, files, log=print):
    data = IndexData(indexer=name)
    file_set = set(files)
    by_file = {}
    for rel in sorted(files):
        full = os.path.join(repo, rel)
        try:
            with open(full, "rb") as f:
                text = f.read().decode("utf-8", "replace")
        except OSError as e:
            data.warnings.append(f"{rel}: {e}")
            continue
        data.paths.add(rel)
        fi = _FileIndexer(rel, text, file_set, data)
        fi.parse_pass1()
        by_file[rel] = fi
    for fi in by_file.values():
        fi.resolve_pass2(by_file)
    log(f"ts-js: {len(by_file)} files, {len(data.symbols)} symbols, {len(data.relationships)} relationships")
    return data
