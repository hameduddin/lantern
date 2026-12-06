"""Rust AST indexer backend: stdlib-only deterministic multi-pass analyzer.

Produces Lantern IndexData records (symbols, occurrences, relationships, statements, facts)
from Cargo workspaces and Rust source files without external binaries or dependencies.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
from dataclasses import dataclass, field

from lantern.backends.rust.cargo import (
    CrateInfo,
    ModuleNode,
    WorkspaceGraph,
    discover_workspace,
)
from lantern.backends.rust.lexer import (
    Token,
    attr_is_cfg_test,
    find_matching,
    iter_macro_body_slices,
    parse_attr_span,
    skip_generics,
    skip_where_clause,
    split_top_level,
    strip_raw,
    tokenize,
    unquote_string,
)
from lantern.backends.rust.statements import extract_statements
from lantern.model import FactRec, IndexData, OccRec, RelRec, SymbolRec

name = "rust-ast"

_MAX_MACRO_DEPTH = 6
_MAX_REEXPORT_ROUNDS = 10

_STD_CRATES = frozenset({
    "std",
    "core",
    "alloc",
    "proc_macro",
    "test",
    "crate",
    "self",
    "super",
    "Self",
})

_RUST_PRIMITIVES = frozenset({
    "bool",
    "char",
    "str",
    "i8",
    "i16",
    "i32",
    "i64",
    "i128",
    "isize",
    "u8",
    "u16",
    "u32",
    "u64",
    "u128",
    "usize",
    "f16",
    "f32",
    "f64",
    "f128",
    "never",
})

_RUST_KEYWORDS = frozenset({
    "as",
    "async",
    "auto",
    "await",
    "break",
    "const",
    "continue",
    "crate",
    "default",
    "dyn",
    "else",
    "enum",
    "extern",
    "false",
    "fn",
    "for",
    "if",
    "impl",
    "in",
    "let",
    "loop",
    "macro_rules",
    "match",
    "mod",
    "move",
    "mut",
    "pub",
    "ref",
    "return",
    "self",
    "Self",
    "static",
    "struct",
    "super",
    "trait",
    "true",
    "type",
    "union",
    "unsafe",
    "use",
    "where",
    "while",
    "yield",
})

_WRAPPER_TYPES = frozenset({
    "Box",
    "Arc",
    "Rc",
    "Option",
    "Result",
    "Pin",
    "Cow",
    "RefCell",
    "Cell",
    "Mutex",
    "RwLock",
})

_PROC_MACRO_ATTRS = frozenset({
    "proc_macro",
    "proc_macro_derive",
    "proc_macro_attribute",
})

_WS_RE = re.compile(r"\s+")


def available(cfg):
    return True, ""


# ---------------------------------------------------------------------------
# Internal records
# ---------------------------------------------------------------------------


@dataclass
class _ModScope:
    mod_id: str
    file_path: str
    parent_mod_id: str | None
    crate_root: str
    crate_name: str
    is_test_scope: bool
    # name -> (child_mod_id, is_pub)
    submods: dict[str, tuple[str, bool]] = field(default_factory=dict)
    # name -> (sym_key, is_pub, def_file)
    items: dict[str, tuple[str, bool, str]] = field(default_factory=dict)
    # name -> (sym_key, is_pub, def_file)
    macros: dict[str, tuple[str, bool, str]] = field(default_factory=dict)
    # names defined directly in this module (never overwritten by globs)
    local_submods: set[str] = field(default_factory=set)
    local_items: set[str] = field(default_factory=set)
    local_macros: set[str] = field(default_factory=set)
    # extern crate alias -> original crate name
    extern_aliases: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class _UseEntry:
    mod_id: str
    file_path: str
    segments: tuple[str, ...]
    alias: str | None
    is_glob: bool
    is_pub: bool
    leading_colon: bool
    line: int
    col: int
    in_test_scope: bool


@dataclass
class _TypeRefSite:
    mod_id: str
    file_path: str
    enclosing_key: str
    start: int
    end: int
    generic_params: frozenset[str]
    in_test_scope: bool
    self_type_ref: _ImplInfo | None = None


@dataclass
class _TraitSuperSite:
    mod_id: str
    file_path: str
    trait_key: str
    start: int
    end: int
    generic_params: frozenset[str]
    in_test_scope: bool


@dataclass
class _ImplInfo:
    mod_id: str
    file_path: str
    line: int
    col: int
    in_test_scope: bool
    is_trait_impl: bool
    trait_leading_colon: bool
    trait_segments: tuple[str, ...]
    trait_slice: tuple[int, int] | None
    target_leading_colon: bool
    target_segments: tuple[str, ...]
    target_slice: tuple[int, int]
    where_slice: tuple[int, int] | None
    generic_params: frozenset[str]
    # (method_name, sym_key, name_line, name_col)
    methods: list[tuple[str, str, int, int]] = field(default_factory=list)
    assoc_keys: list[str] = field(default_factory=list)
    resolved_target_key: str | None = None
    resolved_trait_key: str | None = None


@dataclass
class _FnInfo:
    sym_key: str
    mod_id: str
    file_path: str
    in_test_scope: bool
    is_test_fn: bool
    test_case_name: str | None
    test_macro: str | None
    test_tags: list[str]
    start_line: int
    end_line: int
    params_start: int | None
    params_end: int | None
    ret_start: int | None
    ret_end: int | None
    where_start: int | None
    where_end: int | None
    body_lbrace: int | None
    body_rbrace: int | None
    generic_params: frozenset[str]
    impl_info: _ImplInfo | None = None
    trait_key: str | None = None


# ---------------------------------------------------------------------------
# Text, attribute, comment, and signature helpers
# ---------------------------------------------------------------------------


def _slice_text(lines: list[str], sl: int, sc: int, el: int, ec: int) -> str:
    if not lines or sl < 1 or el < sl:
        return ""
    sl = min(sl, len(lines))
    el = min(el, len(lines))
    if sl == el:
        return lines[sl - 1][max(0, sc - 1) : max(0, ec - 1)]
    parts = [lines[sl - 1][max(0, sc - 1) :]]
    for ln in range(sl + 1, el):
        parts.append(lines[ln - 1])
    parts.append(lines[el - 1][: max(0, ec - 1)])
    return "\n".join(parts)


def _compact_sig(lines: list[str], tokens: list[Token], start_idx: int, end_idx: int) -> str:
    """Build a compact single-line signature from tokens[start_idx:end_idx] (end exclusive)."""
    if start_idx >= end_idx or start_idx < 0 or end_idx > len(tokens):
        return ""
    first = tokens[start_idx]
    last = tokens[end_idx - 1]
    raw = _slice_text(lines, first.line, first.col, last.end_line, last.end_col)
    compact = _WS_RE.sub(" ", raw).strip()
    if len(compact) > 240:
        compact = compact[:237] + "..."
    return compact


def _is_line_doc_comment(line: str) -> bool:
    s = line.strip()
    return s.startswith("///") and not s.startswith("////")


def _line_is_outer_doc(lines: list[str], ln: int) -> bool:
    if ln < 1 or ln > len(lines):
        return False
    s = lines[ln - 1].strip()
    if _is_line_doc_comment(s):
        return True
    if s.startswith("/**") and not s.startswith("/***") and s != "/**/":
        return True
    if s.endswith("*/"):
        cur = ln
        while cur >= 1:
            t = lines[cur - 1].strip()
            if "/**" in t and not t.startswith("/***"):
                idx = t.find("/**")
                return idx != -1 and t[idx : idx + 4] != "/**/" and t[idx : idx + 4] != "/***"
            if "/*" in t:
                return False
            cur -= 1
    return False


def _choose_start_token(
    tokens: list[Token],
    attrs: list[tuple[int, int]],
    item_start_tok: Token,
    lines: list[str],
) -> Token:
    """Choose attribute-aware start token so doc comments sit immediately above start_line."""
    if not attrs:
        return item_start_tok
    last_doc_line = 0
    for k, (_a_s, a_e) in enumerate(attrs):
        gap_start = tokens[a_e - 1].end_line + 1
        gap_end = (tokens[attrs[k + 1][0]].line - 1) if k + 1 < len(attrs) else (item_start_tok.line - 1)
        for ln in range(gap_start, gap_end + 1):
            if _line_is_outer_doc(lines, ln):
                last_doc_line = ln
    if last_doc_line:
        for a_s, _ in attrs:
            if tokens[a_s].line > last_doc_line:
                return tokens[a_s]
        return item_start_tok
    return tokens[attrs[0][0]]


def _extract_doc_from_attrs(tokens: list[Token], attrs: list[tuple[int, int]]) -> str | None:
    docs: list[str] = []
    for a_s, a_e in attrs:
        if a_e - a_s < 5:
            continue
        if tokens[a_s].text != "#" or tokens[a_s + 1].text != "[":
            continue
        if (
            tokens[a_s + 2].kind == "IDENT"
            and tokens[a_s + 2].text == "doc"
            and tokens[a_s + 3].text == "="
            and tokens[a_s + 4].kind == "STRING"
        ):
            val = unquote_string(tokens[a_s + 4].text)
            if val is not None:
                docs.append(val.removeprefix(" "))
    if not docs:
        return None
    joined = "\n".join(docs).strip()
    return joined or None


def _extract_doc_comment(
    lines: list[str],
    start_line: int,
    tokens: list[Token],
    attrs: list[tuple[int, int]],
) -> str | None:
    """Extract leading /// or /** ... */ doc comment immediately above start_line."""
    if start_line > 1 and start_line - 1 <= len(lines):
        prev_idx = start_line - 2
        prev_s = lines[prev_idx].strip()
        if _is_line_doc_comment(prev_s):
            collected: list[str] = []
            idx = prev_idx
            while idx >= 0 and _is_line_doc_comment(lines[idx]):
                raw = lines[idx].strip()[3:].removeprefix(" ")
                collected.append(raw)
                idx -= 1
            collected.reverse()
            doc = "\n".join(collected).strip()
            if doc:
                return doc
        elif prev_s.endswith("*/"):
            idx = prev_idx
            found_open = -1
            while idx >= 0:
                t = lines[idx].strip()
                if t.startswith("/**") and not t.startswith("/***") and t != "/**/":
                    found_open = idx
                    break
                if "/*" in t:
                    break
                idx -= 1
            if found_open != -1:
                block_lines: list[str] = []
                for k in range(found_open, prev_idx + 1):
                    t = lines[k].strip()
                    if k == found_open:
                        t = t[3:]
                    if k == prev_idx and t.endswith("*/"):
                        t = t[:-2]
                    t = t.lstrip()
                    if t.startswith("*"):
                        t = t[1:].removeprefix(" ")
                    block_lines.append(t.rstrip())
                doc = "\n".join(block_lines).strip()
                if doc:
                    return doc
    return _extract_doc_from_attrs(tokens, attrs)


def _attr_path(tokens: list[Token], attr_start: int, attr_end: int) -> tuple[str, ...]:
    """Return path segments of an outer attribute #[a::b(...)] -> ('a', 'b')."""
    if attr_end - attr_start < 4 or tokens[attr_start].text != "#":
        return ()
    i = attr_start + 2 if tokens[attr_start + 1].text == "[" else attr_start + 3
    limit = attr_end - 1
    if i < limit and tokens[i].text == "::":
        i += 1
    segs: list[str] = []
    if i < limit and tokens[i].kind == "IDENT":
        segs.append(strip_raw(tokens[i].text))
        i += 1
        while i + 1 < limit and tokens[i].text == "::" and tokens[i + 1].kind == "IDENT":
            segs.append(strip_raw(tokens[i + 1].text))
            i += 2
    return tuple(segs)


def _attrs_have_cfg_test(tokens: list[Token], attrs: list[tuple[int, int]]) -> bool:
    return any(attr_is_cfg_test(tokens, a_s, a_e) for a_s, a_e in attrs)


def _attrs_have_macro_export(tokens: list[Token], attrs: list[tuple[int, int]]) -> bool:
    for a_s, a_e in attrs:
        if _attr_path(tokens, a_s, a_e) == ("macro_export",):
            return True
    return False


def _attrs_macro_use(
    tokens: list[Token],
    attrs: list[tuple[int, int]],
) -> tuple[bool, frozenset[str] | None]:
    """Return (has_macro_use, allowed_macro_names_or_None) for outer attributes on a module."""
    has_macro_use = False
    allow_all = False
    names: set[str] = set()
    for a_s, a_e in attrs:
        if a_e - a_s < 4 or tokens[a_s].text != "#":
            continue
        i = a_s + 2 if tokens[a_s + 1].text == "[" else a_s + 3
        limit = a_e - 1
        if i < limit and tokens[i].text == "::":
            i += 1
        if i >= limit or tokens[i].kind != "IDENT" or strip_raw(tokens[i].text) != "macro_use":
            continue
        i += 1
        if i < limit and tokens[i].text == "::":
            continue
        has_macro_use = True
        if i < limit and tokens[i].text == "(":
            close = find_matching(tokens, i, "(", ")", limit)
            if close is not None:
                for seg_s, seg_e in split_top_level(tokens, i + 1, close, ","):
                    if seg_s < seg_e and tokens[seg_s].kind == "IDENT":
                        names.add(strip_raw(tokens[seg_s].text))
        else:
            allow_all = True
    if not has_macro_use:
        return False, None
    return True, (None if allow_all else frozenset(names))


def _attrs_proc_macro_kind(tokens: list[Token], attrs: list[tuple[int, int]]) -> str | None:
    for a_s, a_e in attrs:
        p = _attr_path(tokens, a_s, a_e)
        if p and p[-1] in _PROC_MACRO_ATTRS:
            return p[-1]
    return None


def _attrs_test_info(tokens: list[Token], attrs: list[tuple[int, int]]) -> tuple[str | None, list[str]]:
    """Return (test_attr_label, extra_tags) if attrs mark a test/bench function."""
    test_label: str | None = None
    tags: list[str] = []
    for a_s, a_e in attrs:
        p = _attr_path(tokens, a_s, a_e)
        if not p:
            continue
        last = p[-1]
        if last in ("test", "bench") and test_label is None:
            test_label = "::".join(p)
        elif last == "should_panic" and "should_panic" not in tags:
            tags.append("should_panic")
        elif last == "ignore" and "ignore" not in tags:
            tags.append("ignore")
    return test_label, tags


def _parse_visibility(tokens: list[Token], idx: int, end: int) -> tuple[str, int]:
    """Parse optional Rust visibility modifier; return (vis_label, next_idx)."""
    if idx >= end or tokens[idx].kind != "IDENT" or tokens[idx].text != "pub":
        return "private", idx
    nxt = idx + 1
    if nxt < end and tokens[nxt].text == "(":
        close = find_matching(tokens, nxt, "(", ")", end)
        if close is not None:
            inner = [tokens[k].text for k in range(nxt + 1, close)]
            if inner == ["crate"]:
                return "pub(crate)", close + 1
            if inner == ["super"]:
                return "pub(super)", close + 1
            if inner == ["self"]:
                return "private", close + 1
            return "pub(in)", close + 1
    return "pub", nxt


def _extract_generic_params(tokens: list[Token], lt_idx: int, gt_idx: int) -> frozenset[str]:
    """Extract declared type/const generic parameter names from `<...>`."""
    if lt_idx >= gt_idx:
        return frozenset()
    names: set[str] = set()
    for seg_s, seg_e in split_top_level(tokens, lt_idx + 1, gt_idx, ","):
        k = seg_s
        while k < seg_e and tokens[k].text == "#":
            res = parse_attr_span(tokens, k, seg_e)
            if res is None:
                break
            k = res[0]
        if k >= seg_e:
            continue
        if tokens[k].kind == "LIFETIME":
            continue
        if tokens[k].kind == "IDENT" and tokens[k].text == "const":
            k += 1
        if k < seg_e and tokens[k].kind == "IDENT":
            names.add(strip_raw(tokens[k].text))
    return frozenset(names)


def _extract_primary_type_path(
    tokens: list[Token],
    start: int,
    end: int,
) -> tuple[bool, tuple[str, ...], tuple[int, int] | None]:
    """Extract primary type path `(leading_colon, segments, generic_span)` from a type slice."""
    i = start
    while i < end:
        t = tokens[i].text
        if t in ("&", "*", "!", "mut", "const", "dyn", "impl"):
            i += 1
            continue
        if tokens[i].kind == "LIFETIME":
            i += 1
            continue
        if tokens[i].kind == "IDENT" and t == "for" and i + 1 < end and tokens[i + 1].text == "<":
            i = skip_generics(tokens, i + 1, end)
            continue
        break
    if i >= end:
        return False, (), None
    leading = False
    if tokens[i].text == "::":
        leading = True
        i += 1
    segs: list[str] = []
    if i < end and tokens[i].kind == "IDENT":
        segs.append(strip_raw(tokens[i].text))
        i += 1
        while i + 1 < end and tokens[i].text == "::" and tokens[i + 1].kind == "IDENT":
            segs.append(strip_raw(tokens[i + 1].text))
            i += 2
    generic_span: tuple[int, int] | None = None
    if i < end and tokens[i].text == "<":
        close = find_matching(tokens, i, "<", ">", end)
        if close is not None:
            generic_span = (i + 1, close)
    return leading, tuple(segs), generic_span


def _peel_wrapper_type(
    tokens: list[Token],
    start: int,
    end: int,
) -> tuple[bool, tuple[str, ...]]:
    """Peel &, &mut, Box<>, Arc<>, Rc<>, Option<>, Result<> to find an inner receiver type path."""
    s, e = start, end
    for _ in range(6):
        leading, segs, gen_span = _extract_primary_type_path(tokens, s, e)
        if not segs:
            return False, ()
        if segs[-1] in _WRAPPER_TYPES and gen_span is not None:
            parts = split_top_level(tokens, gen_span[0], gen_span[1], ",")
            # Pick first non-lifetime type argument
            picked: tuple[int, int] | None = None
            for ps, pe in parts:
                if ps < pe and tokens[ps].kind != "LIFETIME":
                    picked = (ps, pe)
                    break
            if picked is not None:
                s, e = picked
                continue
        return leading, segs
    leading, segs, _ = _extract_primary_type_path(tokens, s, e)
    return leading, segs


def _norm_token_span(tokens: list[Token], start: int, end: int) -> str:
    return "".join(strip_raw(tokens[k].text) for k in range(start, end))[:80]


def _match_item_macro(tokens: list[Token], idx: int, end: int) -> tuple[int, int] | None:
    """Match an item-level macro invocation `<path>! <delim>...` (excluding macro_rules!)."""
    i = idx
    if i >= end:
        return None
    leading_colon = False
    if tokens[i].text == "::":
        leading_colon = True
        i += 1
    if i >= end or tokens[i].kind != "IDENT":
        return None
    first = tokens[i].text
    if first == "macro_rules":
        return None
    if first in _RUST_KEYWORDS and (
        leading_colon
        or first not in ("crate", "self", "super")
        or i + 1 >= end
        or tokens[i + 1].text != "::"
    ):
        return None
    i += 1
    while i + 1 < end and tokens[i].text == "::" and tokens[i + 1].kind == "IDENT":
        i += 2
    if i >= end or tokens[i].text != "!":
        return None
    open_idx = i + 1
    if open_idx >= end:
        return None
    open_ch = tokens[open_idx].text
    close_ch = "}" if open_ch == "{" else (")" if open_ch == "(" else ("]" if open_ch == "[" else ""))
    if not close_ch:
        return None
    close_idx = find_matching(tokens, open_idx, open_ch, close_ch, end)
    if close_idx is None:
        return None
    return (open_idx, close_idx)


def _parse_use_tree(
    tokens: list[Token],
    start: int,
    end: int,
    prefix: tuple[str, ...],
    leading_colon: bool,
    is_pub: bool,
    in_test_scope: bool,
    mod_id: str,
    file_path: str,
    line: int,
    col: int,
    out: list[_UseEntry],
) -> None:
    """Recursively flatten a Rust `use` tree into `_UseEntry` items."""
    for seg_s, seg_e in split_top_level(tokens, start, end, ","):
        i = seg_s
        while i < seg_e and tokens[i].text == "#":
            res = parse_attr_span(tokens, i, seg_e)
            if res is None:
                break
            i = res[0]
        if i >= seg_e:
            continue

        item_leading = leading_colon
        if not prefix and tokens[i].text == "::":
            item_leading = True
            i += 1

        segs: list[str] = []
        alias: str | None = None
        is_glob = False
        branched = False
        item_line = tokens[i].line if i < seg_e else line
        item_col = tokens[i].col if i < seg_e else col

        while i < seg_e:
            t = tokens[i].text
            if t == "*":
                is_glob = True
                i += 1
                break
            if t == "{":
                close = find_matching(tokens, i, "{", "}", seg_e)
                if close is not None:
                    _parse_use_tree(
                        tokens,
                        i + 1,
                        close,
                        prefix + tuple(segs),
                        item_leading,
                        is_pub,
                        in_test_scope,
                        mod_id,
                        file_path,
                        item_line,
                        item_col,
                        out,
                    )
                    branched = True
                break
            if tokens[i].kind == "IDENT" and t == "as":
                if i + 1 < seg_e and tokens[i + 1].kind == "IDENT":
                    alias = strip_raw(tokens[i + 1].text)
                break
            if tokens[i].kind == "IDENT":
                segs.append(strip_raw(t))
                i += 1
                if i < seg_e and tokens[i].text == "::":
                    i += 1
                continue
            i += 1

        if branched:
            continue

        if is_glob:
            full = prefix + tuple(segs)
            if full:
                out.append(
                    _UseEntry(
                        mod_id=mod_id,
                        file_path=file_path,
                        segments=full,
                        alias=None,
                        is_glob=True,
                        is_pub=is_pub,
                        leading_colon=item_leading,
                        line=item_line,
                        col=item_col,
                        in_test_scope=in_test_scope,
                    )
                )
            continue

        if segs == ["self"] and prefix:
            full = prefix
            eff_alias = alias if alias is not None else prefix[-1]
        else:
            full = prefix + tuple(segs)
            eff_alias = alias

        if full:
            out.append(
                _UseEntry(
                    mod_id=mod_id,
                    file_path=file_path,
                    segments=full,
                    alias=eff_alias,
                    is_glob=False,
                    is_pub=is_pub,
                    leading_colon=item_leading,
                    line=item_line,
                    col=item_col,
                    in_test_scope=in_test_scope,
                )
            )


# ---------------------------------------------------------------------------
# Main multi-pass analyzer
# ---------------------------------------------------------------------------


class _RustIndexer:
    def __init__(self, repo: str, files: list[str], log) -> None:
        self.repo = repo
        self.files = sorted(files)
        self.log = log
        self.data = IndexData(indexer=name)
        self.texts: dict[str, str] = {}
        self.lines: dict[str, list[str]] = {}
        self.tokens: dict[str, list[Token]] = {}
        self.graph: WorkspaceGraph = WorkspaceGraph()

        # Module tables
        self.mod_scopes: dict[str, _ModScope] = {}
        # (crate_root, full_mod_path_tuple) -> file_path
        self.file_by_mod_path: dict[tuple[str, tuple[str, ...]], str] = {}
        # normalized crate name -> crate root file path (preferring lib/proc-macro)
        self.crate_root_by_name: dict[str, str] = {}

        # Symbol & structure tables
        self.file_used_keys: dict[str, set[str]] = {}
        self.file_used_qnames: dict[str, set[str]] = {}
        self.test_scope_keys: set[str] = set()
        self.enum_variants: dict[str, dict[str, str]] = {}
        self.trait_methods: dict[str, dict[str, str]] = {}
        self.trait_super_keys: dict[str, list[str]] = {}
        self.inherent_methods: dict[str, dict[str, str]] = {}
        self.trait_impl_methods: dict[str, dict[str, str]] = {}
        self.type_alias_targets: dict[str, tuple[str, bool, tuple[str, ...]]] = {}
        self.resolved_alias_keys: dict[str, str] = {}

        # Pass 1 -> Pass 2 queues
        self.macro_use_mods: list[tuple[str, str, frozenset[str] | None, bool]] = []
        self.uses: list[_UseEntry] = []
        self.impls: list[_ImplInfo] = []
        self.trait_supers: list[_TraitSuperSite] = []
        self.type_ref_sites: list[_TypeRefSite] = []
        self.fn_infos: list[_FnInfo] = []
        # (file_path, canonical_crate_name) -> first_line
        self.external_uses: dict[tuple[str, str], int] = {}
        # fn_key -> set of resolved callee symbol keys (for test_scope helper traversal)
        self.test_raw_callees: dict[str, set[str]] = {}

    def run(self) -> IndexData:
        self._load_files()
        self.graph = discover_workspace(self.repo, self.files, self.texts, self.data.warnings)
        self._init_module_scopes()

        # Pass 1: parse definitions, imports, impls, visibility, test_scope, entry_points
        for rel in self.files:
            mod_node = self.graph.modules[rel]
            scope = self.mod_scopes[rel]
            toks = self.tokens[rel]
            self._parse_items(
                rel=rel,
                tokens=toks,
                start=0,
                end=len(toks),
                mod_id=rel,
                mod_node=mod_node,
                inline_mods=(),
                in_test_scope=scope.is_test_scope,
                macro_depth=0,
            )

        # Pass 2: #[macro_use] propagation, fixed-point pub use, includes, impls/inherits/overrides, bodies
        self._propagate_macro_uses()
        self._propagate_uses()
        self._emit_use_includes()
        self._resolve_type_aliases()
        self._resolve_impls_and_traits()
        self._scan_all_type_refs()
        self._scan_all_fn_bodies()
        self._emit_test_case_facts()
        self._emit_external_use_facts()

        # Pass 3: structured statements for defined non-test outer functions/methods
        self._extract_all_statements()

        return self.data

    # ------------------------------------------------------------------
    # Setup & Workspace Initialization
    # ------------------------------------------------------------------

    def _load_files(self) -> None:
        for rel in self.files:
            full = os.path.join(self.repo, rel)
            try:
                with open(full, encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
            except OSError as exc:
                self.data.warnings.append(f"Failed to read {rel}: {exc}")
                continue
            self.data.paths.add(rel)
            self.texts[rel] = text
            self.lines[rel] = text.split("\n")
            self.tokens[rel] = tokenize(text)
            self.file_used_keys[rel] = set()
            self.file_used_qnames[rel] = set()
        self.files = sorted(self.data.paths)

    def _init_module_scopes(self) -> None:
        # Build crate_root_by_name preferring exact lib/proc-macro, then lib/proc-macro package name, then bin
        prio = {"lib": 0, "proc-macro": 1, "bin": 4}
        best_prio: dict[str, int] = {}
        for crate in self.graph.crates:
            pkg_ident = crate.package_name.replace("-", "_")
            for tgt in crate.targets:
                p = prio.get(tgt.kind)
                if p is None:
                    continue
                if tgt.name not in best_prio or p < best_prio[tgt.name]:
                    best_prio[tgt.name] = p
                    self.crate_root_by_name[tgt.name] = tgt.root_path
                if tgt.kind in ("lib", "proc-macro") and pkg_ident != tgt.name:
                    pkg_p = p + 2
                    if pkg_ident not in best_prio or pkg_p < best_prio[pkg_ident]:
                        best_prio[pkg_ident] = pkg_p
                        self.crate_root_by_name[pkg_ident] = tgt.root_path

        for rel in self.files:
            node = self.graph.modules[rel]
            self.file_by_mod_path[(node.crate_root, node.mod_path)] = rel
            self.mod_scopes[rel] = _ModScope(
                mod_id=rel,
                file_path=rel,
                parent_mod_id=node.parent_path,
                crate_root=node.crate_root,
                crate_name=node.crate_name,
                is_test_scope=node.is_test_scope,
            )

        # Pre-seed external mod children discovered by cargo.py (visibility refined in Pass 1)
        for parent_file, children in self.graph.mod_children.items():
            pscope = self.mod_scopes.get(parent_file)
            if pscope is None:
                continue
            for ident, child_path, is_cfg_test in children:
                if child_path in self.mod_scopes:
                    prev = pscope.submods.get(ident)
                    if prev is None or (not is_cfg_test and self.mod_scopes[prev[0]].is_test_scope):
                        pscope.submods[ident] = (child_path, False)
                        pscope.local_submods.add(ident)

    # ------------------------------------------------------------------
    # Symbol Registration Helpers
    # ------------------------------------------------------------------

    def _alloc_key(self, rel: str, base_qual: str, line: int) -> str:
        used = self.file_used_keys[rel]
        cand = f"rs:{rel}:{base_qual}"
        if cand not in used:
            used.add(cand)
            return cand
        cand = f"rs:{rel}:{base_qual}#{line}"
        idx = 2
        while cand in used:
            cand = f"rs:{rel}:{base_qual}#{line}_{idx}"
            idx += 1
        used.add(cand)
        return cand

    def _register_symbol(
        self,
        *,
        rel: str,
        key: str,
        sym_name: str,
        qname: str,
        kind: str,
        start_tok: Token,
        end_tok: Token,
        name_tok: Token,
        is_definition: bool,
        parent_key: str | None,
        signature: str,
        documentation: str | None,
        visibility: str,
        in_test_scope: bool,
    ) -> SymbolRec:
        rec = SymbolRec(
            key=key,
            name=sym_name,
            qualified_name=qname,
            kind=kind,
            path=rel,
            start=(start_tok.line, start_tok.col),
            end=(end_tok.end_line, end_tok.end_col),
            name_pos=(name_tok.line, name_tok.col),
            is_definition=is_definition,
            parent_key=parent_key,
            display_name=qname,
            signature=signature,
            documentation=documentation,
        )
        self.data.add_symbol(rec)
        role = "definition" if is_definition else "declaration"
        self.data.occurrences.add(
            OccRec(
                key=key,
                path=rel,
                start_line=name_tok.line,
                start_col=name_tok.col,
                end_line=name_tok.end_line,
                end_col=name_tok.end_col,
                role=role,
                enclosing_key=parent_key,
            )
        )
        self.data.facts.append(
            FactRec(
                kind="visibility",
                value=visibility,
                path=rel,
                line=start_tok.line,
                symbol_key=key,
                source=name,
            )
        )
        if in_test_scope:
            self.test_scope_keys.add(key)
            self.data.facts.append(
                FactRec(
                    kind="test_scope",
                    value="1",
                    path=rel,
                    line=start_tok.line,
                    symbol_key=key,
                    source=name,
                )
            )
        return rec

    def _bind_scope_item(
        self,
        scope: _ModScope,
        item_name: str,
        key: str,
        is_pub: bool,
        rel: str,
        in_test_scope: bool,
    ) -> None:
        prev = scope.items.get(item_name)
        if in_test_scope and prev is not None and prev[0] not in self.test_scope_keys:
            return
        scope.items[item_name] = (key, is_pub, rel)
        scope.local_items.add(item_name)

    def _bind_scope_macro(
        self,
        scope: _ModScope,
        macro_name: str,
        key: str,
        is_pub: bool,
        rel: str,
        in_test_scope: bool,
    ) -> None:
        prev = scope.macros.get(macro_name)
        if in_test_scope and prev is not None and prev[0] not in self.test_scope_keys:
            return
        scope.macros[macro_name] = (key, is_pub, rel)
        scope.local_macros.add(macro_name)

    def _bind_scope_submod(
        self,
        scope: _ModScope,
        sub_name: str,
        target_mod_id: str,
        is_pub: bool,
        in_test_scope: bool,
    ) -> None:
        prev = scope.submods.get(sub_name)
        if in_test_scope and prev is not None and not self.mod_scopes[prev[0]].is_test_scope:
            return
        scope.submods[sub_name] = (target_mod_id, is_pub)
        scope.local_submods.add(sub_name)

    def _mod_prefix_parts(self, mod_node: ModuleNode, inline_mods: tuple[str, ...]) -> tuple[str, ...]:
        return (mod_node.crate_name,) + mod_node.mod_path + inline_mods

    def _inline_prefix(self, inline_mods: tuple[str, ...]) -> str:
        return ("::".join(inline_mods) + "::") if inline_mods else ""

    def _qname_prefix(self, mod_node: ModuleNode, inline_mods: tuple[str, ...]) -> str:
        return "::".join(self._mod_prefix_parts(mod_node, inline_mods))

    # ------------------------------------------------------------------
    # Pass 1: Recursive Item Parser
    # ------------------------------------------------------------------

    def _parse_items(
        self,
        *,
        rel: str,
        tokens: list[Token],
        start: int,
        end: int,
        mod_id: str,
        mod_node: ModuleNode,
        inline_mods: tuple[str, ...],
        in_test_scope: bool,
        macro_depth: int,
        in_extern: bool = False,
    ) -> None:
        lines = self.lines[rel]
        scope = self.mod_scopes[mod_id]
        pending_attrs: list[tuple[int, int]] = []
        i = start

        while i < end:
            tok = tokens[i]
            t = tok.text

            # Attributes (#[...] outer, #![...] inner)
            if t == "#":
                res = parse_attr_span(tokens, i, end)
                if res is not None:
                    next_i, is_inner = res
                    if is_inner:
                        if attr_is_cfg_test(tokens, i, next_i):
                            in_test_scope = True
                            scope.is_test_scope = True
                    else:
                        pending_attrs.append((i, next_i))
                    i = next_i
                    continue
                i += 1
                continue

            if t == ";":
                pending_attrs = []
                i += 1
                continue

            attrs = pending_attrs
            pending_attrs = []
            item_start_idx = i
            item_is_test = in_test_scope or _attrs_have_cfg_test(tokens, attrs)

            # Visibility modifier
            vis, j = _parse_visibility(tokens, i, end)
            if j >= end:
                break

            # `use ...;`
            if tokens[j].kind == "IDENT" and tokens[j].text == "use":
                semi = self._find_top_level(tokens, j + 1, end, ";")
                use_end = semi if semi is not None else end
                _parse_use_tree(
                    tokens,
                    j + 1,
                    use_end,
                    (),
                    False,
                    vis == "pub",
                    item_is_test,
                    mod_id,
                    rel,
                    tokens[j].line,
                    tokens[j].col,
                    self.uses,
                )
                i = (semi + 1) if semi is not None else end
                continue

            # `extern crate foo [as bar];`
            if (
                tokens[j].kind == "IDENT"
                and tokens[j].text == "extern"
                and j + 1 < end
                and tokens[j + 1].kind == "IDENT"
                and tokens[j + 1].text == "crate"
            ):
                semi = self._find_top_level(tokens, j + 2, end, ";")
                ec_end = semi if semi is not None else end
                if j + 2 < ec_end and tokens[j + 2].kind == "IDENT":
                    cname = strip_raw(tokens[j + 2].text)
                    alias = cname
                    if (
                        j + 4 < ec_end
                        and tokens[j + 3].kind == "IDENT"
                        and tokens[j + 3].text == "as"
                        and tokens[j + 4].kind == "IDENT"
                    ):
                        alias = strip_raw(tokens[j + 4].text)
                    if alias != "_":
                        if not item_is_test or alias not in scope.extern_aliases:
                            scope.extern_aliases[alias] = cname
                        crate_info = self.graph.crate_by_root.get(mod_node.crate_root)
                        canon_ec = crate_info.deps.get(cname, cname) if crate_info else cname
                        target_root = self.crate_root_by_name.get(cname) or self.crate_root_by_name.get(canon_ec)
                        if target_root:
                            self._bind_scope_submod(
                                scope,
                                alias,
                                target_root,
                                vis == "pub",
                                item_is_test,
                            )
                    if not item_is_test:
                        self._record_external_crate(rel, mod_node, scope, cname, tokens[j + 2].line)
                        crate_info = self.graph.crate_by_root.get(mod_node.crate_root)
                        canon_ec = crate_info.deps.get(cname, cname) if crate_info else cname
                        target_root = self.crate_root_by_name.get(cname) or self.crate_root_by_name.get(canon_ec)
                        target_mod = self.graph.modules.get(target_root) if target_root else None
                        if target_root and target_root != rel and not (target_mod and target_mod.is_test_scope):
                            self.data.relationships.add(
                                RelRec(
                                    "includes",
                                    src_path=rel,
                                    dst_path=target_root,
                                    site_path=rel,
                                    site_line=tokens[j].line,
                                    site_col=tokens[j].col,
                                )
                            )
                i = (semi + 1) if semi is not None else end
                continue

            # `macro_rules! name { ... }`
            if (
                tokens[j].kind == "IDENT"
                and tokens[j].text == "macro_rules"
                and j + 1 < end
                and tokens[j + 1].text == "!"
            ):
                k = j + 2
                if k < end and tokens[k].kind == "IDENT":
                    name_tok = tokens[k]
                    mname = strip_raw(name_tok.text)
                    k += 1
                    end_idx = k
                    if k < end and tokens[k].text in ("{", "(", "["):
                        oc = tokens[k].text
                        cc = "}" if oc == "{" else (")" if oc == "(" else "]")
                        close = find_matching(tokens, k, oc, cc, end)
                        end_idx = (close + 1) if close is not None else (k + 1)
                    if end_idx < end and tokens[end_idx].text == ";":
                        end_idx += 1
                    is_export = _attrs_have_macro_export(tokens, attrs)
                    mac_vis = "pub" if is_export else vis
                    start_tok = _choose_start_token(tokens, attrs, tokens[item_start_idx], lines)
                    end_tok = tokens[min(end_idx - 1, end - 1)]
                    qual = f"{self._inline_prefix(inline_mods)}{mname}"
                    qname = f"{self._qname_prefix(mod_node, inline_mods)}::{mname}"
                    key = self._alloc_key(rel, qual, start_tok.line)
                    doc = _extract_doc_comment(lines, start_tok.line, tokens, attrs)
                    sig = f"macro_rules! {mname}"
                    self._register_symbol(
                        rel=rel,
                        key=key,
                        sym_name=mname,
                        qname=qname,
                        kind="macro",
                        start_tok=start_tok,
                        end_tok=end_tok,
                        name_tok=name_tok,
                        is_definition=True,
                        parent_key=None,
                        signature=sig,
                        documentation=doc,
                        visibility=mac_vis,
                        in_test_scope=item_is_test,
                    )
                    self._bind_scope_macro(scope, mname, key, is_export, rel, item_is_test)
                    if is_export and mod_node.crate_root in self.mod_scopes:
                        root_scope = self.mod_scopes[mod_node.crate_root]
                        self._bind_scope_macro(root_scope, mname, key, True, rel, item_is_test)
                    i = end_idx
                    continue
                i = k
                continue

            # `mod name;` or `mod name { ... }`
            if (
                tokens[j].kind == "IDENT"
                and tokens[j].text == "mod"
                and j + 1 < end
                and tokens[j + 1].kind == "IDENT"
            ):
                name_tok = tokens[j + 1]
                mname = strip_raw(name_tok.text)
                k = j + 2
                if k < end and tokens[k].text == ";":
                    # External mod: update submod visibility, NEVER emit includes or symbol
                    target_mod_path = mod_node.mod_path + inline_mods + (mname,)
                    child_file = self.file_by_mod_path.get((mod_node.crate_root, target_mod_path))
                    if child_file is None:
                        for ch_ident, ch_path, _ in self.graph.mod_children.get(mod_id, ()):
                            if ch_ident == mname:
                                child_file = ch_path
                                break
                    if child_file and child_file in self.mod_scopes:
                        child_scope = self.mod_scopes[child_file]
                        prev = scope.submods.get(mname)
                        prev_is_non_test = prev is not None and not self.mod_scopes[prev[0]].is_test_scope
                        if not (item_is_test and prev_is_non_test):
                            is_pub_mod = (vis == "pub") or (
                                prev[1] if prev and prev[0] == child_file else False
                            )
                            scope.submods[mname] = (child_file, is_pub_mod)
                            scope.local_submods.add(mname)
                        if inline_mods and (not item_is_test or child_scope.is_test_scope):
                            child_scope.parent_mod_id = mod_id
                        has_macro_use, allowed_macros = _attrs_macro_use(tokens, attrs)
                        if has_macro_use:
                            self.macro_use_mods.append((mod_id, child_file, allowed_macros, item_is_test))
                    i = k + 1
                    continue
                if k < end and tokens[k].text == "{":
                    close = find_matching(tokens, k, "{", "}", end)
                    if close is not None:
                        start_tok = _choose_start_token(tokens, attrs, tokens[item_start_idx], lines)
                        end_tok = tokens[close]
                        qual = f"{self._inline_prefix(inline_mods)}{mname}"
                        qname = f"{self._qname_prefix(mod_node, inline_mods)}::{mname}"
                        key = self._alloc_key(rel, qual, start_tok.line)
                        doc = _extract_doc_comment(lines, start_tok.line, tokens, attrs)
                        sig = _compact_sig(lines, tokens, item_start_idx, k)
                        self._register_symbol(
                            rel=rel,
                            key=key,
                            sym_name=mname,
                            qname=qname,
                            kind="namespace",
                            start_tok=start_tok,
                            end_tok=end_tok,
                            name_tok=name_tok,
                            is_definition=True,
                            parent_key=None,
                            signature=sig,
                            documentation=doc,
                            visibility=vis,
                            in_test_scope=item_is_test,
                        )
                        child_inline = inline_mods + (mname,)
                        child_mod_id = f"{rel}::{'::'.join(child_inline)}"
                        if child_mod_id not in self.mod_scopes:
                            self.mod_scopes[child_mod_id] = _ModScope(
                                mod_id=child_mod_id,
                                file_path=rel,
                                parent_mod_id=mod_id,
                                crate_root=mod_node.crate_root,
                                crate_name=mod_node.crate_name,
                                is_test_scope=item_is_test,
                            )
                        self._bind_scope_submod(scope, mname, child_mod_id, vis == "pub", item_is_test)
                        has_macro_use, allowed_macros = _attrs_macro_use(tokens, attrs)
                        if has_macro_use:
                            self.macro_use_mods.append((mod_id, child_mod_id, allowed_macros, item_is_test))
                        self._parse_items(
                            rel=rel,
                            tokens=tokens,
                            start=k + 1,
                            end=close,
                            mod_id=child_mod_id,
                            mod_node=mod_node,
                            inline_mods=child_inline,
                            in_test_scope=item_is_test,
                            macro_depth=macro_depth,
                        )
                        i = close + 1
                        continue

            # Consume item-level modifiers: default, unsafe, async, auto, const (for fn), extern ["ABI"]
            k = j
            while k < end and tokens[k].kind == "IDENT":
                kt = tokens[k].text
                if kt in ("default", "unsafe", "async", "auto"):
                    k += 1
                    continue
                if kt == "const":
                    # `const` is a modifier only if followed by unsafe/extern/fn
                    if k + 1 < end and tokens[k + 1].kind == "IDENT" and tokens[k + 1].text in (
                        "unsafe",
                        "extern",
                        "fn",
                    ):
                        k += 1
                        continue
                    break
                if kt == "extern":
                    k += 1
                    if k < end and tokens[k].kind == "STRING":
                        k += 1
                    # `extern "C" { ... }` block
                    if k < end and tokens[k].text == "{":
                        close = find_matching(tokens, k, "{", "}", end)
                        if close is not None:
                            self._parse_items(
                                rel=rel,
                                tokens=tokens,
                                start=k + 1,
                                end=close,
                                mod_id=mod_id,
                                mod_node=mod_node,
                                inline_mods=inline_mods,
                                in_test_scope=item_is_test,
                                macro_depth=macro_depth,
                                in_extern=True,
                            )
                            i = close + 1
                            k = -1
                        break
                    continue
                break

            if k == -1:
                continue
            if k >= end:
                break

            kw = tokens[k].text if tokens[k].kind == "IDENT" else ""

            if kw == "fn":
                i = self._parse_fn(
                    rel=rel,
                    tokens=tokens,
                    item_start_idx=item_start_idx,
                    fn_kw_idx=k,
                    end=end,
                    attrs=attrs,
                    vis=vis,
                    mod_id=mod_id,
                    mod_node=mod_node,
                    inline_mods=inline_mods,
                    in_test_scope=item_is_test,
                    kind="function",
                    parent_key=None,
                    impl_info=None,
                    trait_key=None,
                    in_extern=in_extern,
                    extra_generics=frozenset(),
                )
                continue

            if kw in ("struct", "union"):
                i = self._parse_struct_or_union(
                    rel=rel,
                    tokens=tokens,
                    item_start_idx=item_start_idx,
                    kw_idx=k,
                    end=end,
                    attrs=attrs,
                    vis=vis,
                    kind=kw,
                    mod_id=mod_id,
                    mod_node=mod_node,
                    inline_mods=inline_mods,
                    in_test_scope=item_is_test,
                )
                continue

            if kw == "enum":
                i = self._parse_enum(
                    rel=rel,
                    tokens=tokens,
                    item_start_idx=item_start_idx,
                    kw_idx=k,
                    end=end,
                    attrs=attrs,
                    vis=vis,
                    mod_id=mod_id,
                    mod_node=mod_node,
                    inline_mods=inline_mods,
                    in_test_scope=item_is_test,
                )
                continue

            if kw == "trait":
                i = self._parse_trait(
                    rel=rel,
                    tokens=tokens,
                    item_start_idx=item_start_idx,
                    kw_idx=k,
                    end=end,
                    attrs=attrs,
                    vis=vis,
                    mod_id=mod_id,
                    mod_node=mod_node,
                    inline_mods=inline_mods,
                    in_test_scope=item_is_test,
                    macro_depth=macro_depth,
                )
                continue

            if kw == "impl":
                i = self._parse_impl(
                    rel=rel,
                    tokens=tokens,
                    kw_idx=k,
                    end=end,
                    attrs=attrs,
                    mod_id=mod_id,
                    mod_node=mod_node,
                    inline_mods=inline_mods,
                    in_test_scope=item_is_test,
                    macro_depth=macro_depth,
                )
                continue

            if kw == "type":
                i = self._parse_type_alias(
                    rel=rel,
                    tokens=tokens,
                    item_start_idx=item_start_idx,
                    kw_idx=k,
                    end=end,
                    attrs=attrs,
                    vis=vis,
                    mod_id=mod_id,
                    mod_node=mod_node,
                    inline_mods=inline_mods,
                    in_test_scope=item_is_test,
                    parent_key=None,
                    qual_prefix=self._inline_prefix(inline_mods),
                    qname_prefix=self._qname_prefix(mod_node, inline_mods),
                    in_extern=in_extern,
                    extra_generics=frozenset(),
                    bind_in_scope=True,
                )
                continue

            if kw in ("const", "static"):
                i = self._parse_const_or_static(
                    rel=rel,
                    tokens=tokens,
                    item_start_idx=item_start_idx,
                    kw_idx=k,
                    end=end,
                    attrs=attrs,
                    vis=vis,
                    mod_id=mod_id,
                    mod_node=mod_node,
                    inline_mods=inline_mods,
                    in_test_scope=item_is_test,
                    parent_key=None,
                    qual_prefix=self._inline_prefix(inline_mods),
                    qname_prefix=self._qname_prefix(mod_node, inline_mods),
                    in_extern=in_extern,
                    extra_generics=frozenset(),
                    bind_in_scope=True,
                    macro_depth=macro_depth,
                )
                continue

            # Generic item-level macro invocation `<path>! { ... }` / `<path>!(...)`
            if macro_depth < _MAX_MACRO_DEPTH and j == item_start_idx:
                mac = _match_item_macro(tokens, i, end)
                if mac is not None:
                    open_idx, close_idx = mac
                    for s_idx, e_idx in iter_macro_body_slices(tokens, open_idx + 1, close_idx):
                        self._parse_items(
                            rel=rel,
                            tokens=tokens,
                            start=s_idx,
                            end=e_idx,
                            mod_id=mod_id,
                            mod_node=mod_node,
                            inline_mods=inline_mods,
                            in_test_scope=item_is_test,
                            macro_depth=macro_depth + 1,
                            in_extern=in_extern,
                        )
                    i = close_idx + 1
                    if i < end and tokens[i].text == ";":
                        i += 1
                    continue

            # Fail-soft skip unrecognized token or delimited group
            if t in ("{", "(", "["):
                cc = "}" if t == "{" else (")" if t == "(" else "]")
                close = find_matching(tokens, i, t, cc, end)
                i = (close + 1) if close is not None else (i + 1)
            else:
                i += 1

    def _find_top_level(self, tokens: list[Token], start: int, end: int, target: str) -> int | None:
        i = start
        while i < end:
            t = tokens[i].text
            if t == target:
                return i
            if t in ("{", "(", "["):
                cc = "}" if t == "{" else (")" if t == "(" else "]")
                close = find_matching(tokens, i, t, cc, end)
                i = (close + 1) if close is not None else (i + 1)
            else:
                i += 1
        return None

    def _parse_fn(
        self,
        *,
        rel: str,
        tokens: list[Token],
        item_start_idx: int,
        fn_kw_idx: int,
        end: int,
        attrs: list[tuple[int, int]],
        vis: str,
        mod_id: str,
        mod_node: ModuleNode,
        inline_mods: tuple[str, ...],
        in_test_scope: bool,
        kind: str,
        parent_key: str | None,
        impl_info: _ImplInfo | None,
        trait_key: str | None,
        in_extern: bool,
        extra_generics: frozenset[str],
        key_prefix: str | None = None,
        qname_prefix: str | None = None,
        trait_qname_alt: str | None = None,
        trait_qname_generic_alt: str | None = None,
    ) -> int:
        lines = self.lines[rel]
        if fn_kw_idx + 1 >= end or tokens[fn_kw_idx + 1].kind != "IDENT":
            return fn_kw_idx + 1

        name_tok = tokens[fn_kw_idx + 1]
        fname = strip_raw(name_tok.text)
        k = fn_kw_idx + 2

        fn_generics: set[str] = set(extra_generics)
        if k < end and tokens[k].text == "<":
            close = find_matching(tokens, k, "<", ">", end)
            if close is not None:
                fn_generics |= _extract_generic_params(tokens, k, close)
                k = close + 1

        params_start: int | None = None
        params_end: int | None = None
        if k < end and tokens[k].text == "(":
            close = find_matching(tokens, k, "(", ")", end)
            if close is not None:
                params_start = k + 1
                params_end = close
                k = close + 1

        ret_start: int | None = None
        ret_end: int | None = None
        if k < end and tokens[k].text == "->":
            ret_start = k + 1
            k += 1
            while k < end:
                t = tokens[k].text
                if t in ("{", ";") or (tokens[k].kind == "IDENT" and t == "where"):
                    break
                if t in ("(", "[", "<"):
                    cc = ")" if t == "(" else ("]" if t == "[" else ">")
                    close = find_matching(tokens, k, t, cc, end)
                    k = (close + 1) if close is not None else (k + 1)
                else:
                    k += 1
            ret_end = k

        where_start: int | None = None
        where_end: int | None = None
        if k < end and tokens[k].kind == "IDENT" and tokens[k].text == "where":
            where_start = k + 1
            k = skip_where_clause(tokens, k, end, ("{", ";"))
            where_end = k

        sig_end_idx = k
        body_lbrace: int | None = None
        body_rbrace: int | None = None
        is_definition = False

        if k < end and tokens[k].text == "{":
            close = find_matching(tokens, k, "{", "}", end)
            if close is not None:
                body_lbrace = k
                body_rbrace = close
                is_definition = not in_extern
                end_tok = tokens[close]
                next_i = close + 1
            else:
                end_tok = tokens[k]
                next_i = k + 1
        elif k < end and tokens[k].text == ";":
            is_definition = False
            end_tok = tokens[k]
            next_i = k + 1
        else:
            end_tok = tokens[max(item_start_idx, k - 1)]
            next_i = k

        test_label, extra_tags = _attrs_test_info(tokens, attrs)
        is_test_fn = test_label is not None
        fn_is_test_scope = in_test_scope or is_test_fn

        start_tok = _choose_start_token(tokens, attrs, tokens[item_start_idx], lines)
        doc = _extract_doc_comment(lines, start_tok.line, tokens, attrs)
        sig = _compact_sig(lines, tokens, item_start_idx, sig_end_idx)

        # Build key and qualified_name
        eff_key_prefix = key_prefix if key_prefix is not None else self._inline_prefix(inline_mods)
        eff_qname_prefix = qname_prefix if qname_prefix is not None else self._qname_prefix(mod_node, inline_mods)
        key = self._alloc_key(rel, f"{eff_key_prefix}{fname}", start_tok.line)

        cand_qname = f"{eff_qname_prefix}::{fname}"
        used_qn = self.file_used_qnames[rel]
        if cand_qname in used_qn and trait_qname_alt is not None:
            cand_qname = f"{trait_qname_alt}::{fname}"
        if cand_qname in used_qn and trait_qname_generic_alt is not None:
            cand_qname = f"{trait_qname_generic_alt}::{fname}"
        used_qn.add(cand_qname)

        self._register_symbol(
            rel=rel,
            key=key,
            sym_name=fname,
            qname=cand_qname,
            kind=kind,
            start_tok=start_tok,
            end_tok=end_tok,
            name_tok=name_tok,
            is_definition=is_definition,
            parent_key=parent_key,
            signature=sig,
            documentation=doc,
            visibility=vis,
            in_test_scope=fn_is_test_scope,
        )

        # Register top-level / module-level function in scope
        if kind == "function":
            scope = self.mod_scopes[mod_id]
            self._bind_scope_item(scope, fname, key, vis == "pub", rel, fn_is_test_scope)

        # Register trait method
        if trait_key is not None:
            t_map = self.trait_methods.setdefault(trait_key, {})
            prev_mk = t_map.get(fname)
            if not (fn_is_test_scope and prev_mk is not None and prev_mk not in self.test_scope_keys):
                t_map[fname] = key

        # Register impl method
        if impl_info is not None:
            impl_info.methods.append((fname, key, name_tok.line, name_tok.col))
            impl_info.assoc_keys.append(key)

        # Entry points (production only)
        if not fn_is_test_scope and is_definition and kind == "function" and not in_extern:
            if fname == "main" and not inline_mods:
                is_bin_main = mod_node.target_kind == "bin" or (
                    mod_node.target_kind == "orphan" and posixpath.basename(rel) == "main.rs"
                )
                if is_bin_main:
                    self.data.facts.append(
                        FactRec(
                            kind="entry_point",
                            value=json.dumps({"kind": "main", "reason": "Rust binary entry point"}),
                            path=rel,
                            line=start_tok.line,
                            symbol_key=key,
                            source=name,
                        )
                    )
            pm_kind = _attrs_proc_macro_kind(tokens, attrs)
            if pm_kind and mod_node.target_kind == "proc-macro":
                self.data.facts.append(
                    FactRec(
                        kind="entry_point",
                        value=json.dumps({"kind": "proc_macro", "reason": f"Rust #[{pm_kind}] entry point"}),
                        path=rel,
                        line=start_tok.line,
                        symbol_key=key,
                        source=name,
                    )
                )

        # Record for Pass 2 & Pass 3
        test_tags = list(inline_mods) + extra_tags if is_test_fn else []
        case_name = ("::".join(inline_mods) + "::" + fname) if inline_mods else fname
        self.fn_infos.append(
            _FnInfo(
                sym_key=key,
                mod_id=mod_id,
                file_path=rel,
                in_test_scope=fn_is_test_scope,
                is_test_fn=is_test_fn,
                test_case_name=case_name if is_test_fn else None,
                test_macro=test_label,
                test_tags=test_tags,
                start_line=start_tok.line,
                end_line=end_tok.end_line,
                params_start=params_start,
                params_end=params_end,
                ret_start=ret_start,
                ret_end=ret_end,
                where_start=where_start,
                where_end=where_end,
                body_lbrace=body_lbrace,
                body_rbrace=body_rbrace,
                generic_params=frozenset(fn_generics),
                impl_info=impl_info,
                trait_key=trait_key,
            )
        )
        return next_i

    def _parse_struct_or_union(
        self,
        *,
        rel: str,
        tokens: list[Token],
        item_start_idx: int,
        kw_idx: int,
        end: int,
        attrs: list[tuple[int, int]],
        vis: str,
        kind: str,
        mod_id: str,
        mod_node: ModuleNode,
        inline_mods: tuple[str, ...],
        in_test_scope: bool,
    ) -> int:
        lines = self.lines[rel]
        if kw_idx + 1 >= end or tokens[kw_idx + 1].kind != "IDENT":
            return kw_idx + 1
        name_tok = tokens[kw_idx + 1]
        sname = strip_raw(name_tok.text)
        k = kw_idx + 2

        gen_params: frozenset[str] = frozenset()
        if k < end and tokens[k].text == "<":
            close = find_matching(tokens, k, "<", ">", end)
            if close is not None:
                gen_params = _extract_generic_params(tokens, k, close)
                k = close + 1

        field_slices: list[tuple[int, int]] = []
        where_slice: tuple[int, int] | None = None
        tuple_span: tuple[int, int] | None = None
        brace_span: tuple[int, int] | None = None

        if k < end and tokens[k].text == "(":
            close = find_matching(tokens, k, "(", ")", end)
            if close is not None:
                tuple_span = (k + 1, close)
                k = close + 1

        if k < end and tokens[k].kind == "IDENT" and tokens[k].text == "where":
            ws = k + 1
            k = skip_where_clause(tokens, k, end, ("{", ";"))
            where_slice = (ws, k)

        sig_end = k
        if k < end and tokens[k].text == "{":
            close = find_matching(tokens, k, "{", "}", end)
            if close is not None:
                brace_span = (k + 1, close)
                end_tok = tokens[close]
                next_i = close + 1
            else:
                end_tok = tokens[k]
                next_i = k + 1
        elif k < end and tokens[k].text == ";":
            end_tok = tokens[k]
            next_i = k + 1
        else:
            end_tok = tokens[max(item_start_idx, k - 1)]
            next_i = k

        start_tok = _choose_start_token(tokens, attrs, tokens[item_start_idx], lines)
        qual = f"{self._inline_prefix(inline_mods)}{sname}"
        qname = f"{self._qname_prefix(mod_node, inline_mods)}::{sname}"
        key = self._alloc_key(rel, qual, start_tok.line)
        doc = _extract_doc_comment(lines, start_tok.line, tokens, attrs)
        sig = _compact_sig(lines, tokens, item_start_idx, sig_end)

        self._register_symbol(
            rel=rel,
            key=key,
            sym_name=sname,
            qname=qname,
            kind=kind,
            start_tok=start_tok,
            end_tok=end_tok,
            name_tok=name_tok,
            is_definition=True,
            parent_key=None,
            signature=sig,
            documentation=doc,
            visibility=vis,
            in_test_scope=in_test_scope,
        )
        scope = self.mod_scopes[mod_id]
        self._bind_scope_item(scope, sname, key, vis == "pub", rel, in_test_scope)

        if tuple_span is not None:
            for fs, fe in split_top_level(tokens, tuple_span[0], tuple_span[1], ","):
                fstart = self._skip_attrs_and_vis(tokens, fs, fe)
                if fstart < fe:
                    field_slices.append((fstart, fe))
        if brace_span is not None:
            for fs, fe in split_top_level(tokens, brace_span[0], brace_span[1], ","):
                colon = self._find_top_level(tokens, fs, fe, ":")
                if colon is not None and colon + 1 < fe:
                    field_slices.append((colon + 1, fe))
        if where_slice is not None:
            self._queue_where_type_refs(rel, tokens, where_slice[0], where_slice[1], mod_id, key, gen_params, in_test_scope)
        for fs, fe in field_slices:
            self.type_ref_sites.append(_TypeRefSite(mod_id, rel, key, fs, fe, gen_params, in_test_scope))

        return next_i

    def _parse_enum(
        self,
        *,
        rel: str,
        tokens: list[Token],
        item_start_idx: int,
        kw_idx: int,
        end: int,
        attrs: list[tuple[int, int]],
        vis: str,
        mod_id: str,
        mod_node: ModuleNode,
        inline_mods: tuple[str, ...],
        in_test_scope: bool,
    ) -> int:
        lines = self.lines[rel]
        if kw_idx + 1 >= end or tokens[kw_idx + 1].kind != "IDENT":
            return kw_idx + 1
        name_tok = tokens[kw_idx + 1]
        ename = strip_raw(name_tok.text)
        k = kw_idx + 2

        gen_params: frozenset[str] = frozenset()
        if k < end and tokens[k].text == "<":
            close = find_matching(tokens, k, "<", ">", end)
            if close is not None:
                gen_params = _extract_generic_params(tokens, k, close)
                k = close + 1

        where_slice: tuple[int, int] | None = None
        if k < end and tokens[k].kind == "IDENT" and tokens[k].text == "where":
            ws = k + 1
            k = skip_where_clause(tokens, k, end, ("{", ";"))
            where_slice = (ws, k)

        sig_end = k
        body_span: tuple[int, int] | None = None
        if k < end and tokens[k].text == "{":
            close = find_matching(tokens, k, "{", "}", end)
            if close is not None:
                body_span = (k + 1, close)
                end_tok = tokens[close]
                next_i = close + 1
            else:
                end_tok = tokens[k]
                next_i = k + 1
        elif k < end and tokens[k].text == ";":
            end_tok = tokens[k]
            next_i = k + 1
        else:
            end_tok = tokens[max(item_start_idx, k - 1)]
            next_i = k

        start_tok = _choose_start_token(tokens, attrs, tokens[item_start_idx], lines)
        qual = f"{self._inline_prefix(inline_mods)}{ename}"
        qname = f"{self._qname_prefix(mod_node, inline_mods)}::{ename}"
        key = self._alloc_key(rel, qual, start_tok.line)
        doc = _extract_doc_comment(lines, start_tok.line, tokens, attrs)
        sig = _compact_sig(lines, tokens, item_start_idx, sig_end)

        self._register_symbol(
            rel=rel,
            key=key,
            sym_name=ename,
            qname=qname,
            kind="enum",
            start_tok=start_tok,
            end_tok=end_tok,
            name_tok=name_tok,
            is_definition=True,
            parent_key=None,
            signature=sig,
            documentation=doc,
            visibility=vis,
            in_test_scope=in_test_scope,
        )
        scope = self.mod_scopes[mod_id]
        self._bind_scope_item(scope, ename, key, vis == "pub", rel, in_test_scope)

        if where_slice is not None:
            self._queue_where_type_refs(rel, tokens, where_slice[0], where_slice[1], mod_id, key, gen_params, in_test_scope)

        # Parse enum variants
        if body_span is not None:
            variants = self.enum_variants.setdefault(key, {})
            for vs, ve in split_top_level(tokens, body_span[0], body_span[1], ","):
                v_attrs: list[tuple[int, int]] = []
                vi = vs
                while vi < ve and tokens[vi].text == "#":
                    res = parse_attr_span(tokens, vi, ve)
                    if res is None:
                        break
                    if not res[1]:
                        v_attrs.append((vi, res[0]))
                    vi = res[0]
                if vi >= ve or tokens[vi].kind != "IDENT":
                    continue
                v_name_tok = tokens[vi]
                vname = strip_raw(v_name_tok.text)
                v_is_test = in_test_scope or _attrs_have_cfg_test(tokens, v_attrs)
                v_start_tok = _choose_start_token(tokens, v_attrs, v_name_tok, lines)
                v_end_tok = tokens[ve - 1]
                v_key = self._alloc_key(rel, f"{qual}::{vname}", v_start_tok.line)
                v_qname = f"{qname}::{vname}"
                v_doc = _extract_doc_comment(lines, v_start_tok.line, tokens, v_attrs)
                v_sig = _compact_sig(lines, tokens, vi, ve)
                self._register_symbol(
                    rel=rel,
                    key=v_key,
                    sym_name=vname,
                    qname=v_qname,
                    kind="enumerator",
                    start_tok=v_start_tok,
                    end_tok=v_end_tok,
                    name_tok=v_name_tok,
                    is_definition=True,
                    parent_key=key,
                    signature=v_sig,
                    documentation=v_doc,
                    visibility=vis,
                    in_test_scope=v_is_test,
                )
                prev_vk = variants.get(vname)
                if not (v_is_test and prev_vk is not None and prev_vk not in self.test_scope_keys):
                    variants[vname] = v_key

                # Queue payload types as uses of the enum
                p_idx = vi + 1
                if p_idx < ve and tokens[p_idx].text == "(":
                    close = find_matching(tokens, p_idx, "(", ")", ve)
                    if close is not None:
                        for ps, pe in split_top_level(tokens, p_idx + 1, close, ","):
                            pstart = self._skip_attrs_and_vis(tokens, ps, pe)
                            if pstart < pe:
                                self.type_ref_sites.append(
                                    _TypeRefSite(mod_id, rel, key, pstart, pe, gen_params, v_is_test)
                                )
                elif p_idx < ve and tokens[p_idx].text == "{":
                    close = find_matching(tokens, p_idx, "{", "}", ve)
                    if close is not None:
                        for fs, fe in split_top_level(tokens, p_idx + 1, close, ","):
                            colon = self._find_top_level(tokens, fs, fe, ":")
                            if colon is not None and colon + 1 < fe:
                                self.type_ref_sites.append(
                                    _TypeRefSite(mod_id, rel, key, colon + 1, fe, gen_params, v_is_test)
                                )

        return next_i

    def _parse_trait(
        self,
        *,
        rel: str,
        tokens: list[Token],
        item_start_idx: int,
        kw_idx: int,
        end: int,
        attrs: list[tuple[int, int]],
        vis: str,
        mod_id: str,
        mod_node: ModuleNode,
        inline_mods: tuple[str, ...],
        in_test_scope: bool,
        macro_depth: int,
    ) -> int:
        lines = self.lines[rel]
        if kw_idx + 1 >= end or tokens[kw_idx + 1].kind != "IDENT":
            return kw_idx + 1
        name_tok = tokens[kw_idx + 1]
        tname = strip_raw(name_tok.text)
        k = kw_idx + 2

        gen_params: frozenset[str] = frozenset()
        if k < end and tokens[k].text == "<":
            close = find_matching(tokens, k, "<", ">", end)
            if close is not None:
                gen_params = _extract_generic_params(tokens, k, close)
                k = close + 1

        super_slice: tuple[int, int] | None = None
        if k < end and tokens[k].text == ":":
            sup_start = k + 1
            k += 1
            while k < end:
                t = tokens[k].text
                if t in ("{", ";") or (tokens[k].kind == "IDENT" and t == "where"):
                    break
                if t in ("(", "[", "<"):
                    cc = ")" if t == "(" else ("]" if t == "[" else ">")
                    close = find_matching(tokens, k, t, cc, end)
                    k = (close + 1) if close is not None else (k + 1)
                else:
                    k += 1
            super_slice = (sup_start, k)

        where_slice: tuple[int, int] | None = None
        if k < end and tokens[k].kind == "IDENT" and tokens[k].text == "where":
            ws = k + 1
            k = skip_where_clause(tokens, k, end, ("{", ";"))
            where_slice = (ws, k)

        sig_end = k
        body_span: tuple[int, int] | None = None
        if k < end and tokens[k].text == "{":
            close = find_matching(tokens, k, "{", "}", end)
            if close is not None:
                body_span = (k + 1, close)
                end_tok = tokens[close]
                next_i = close + 1
            else:
                end_tok = tokens[k]
                next_i = k + 1
        elif k < end and tokens[k].text == ";":
            end_tok = tokens[k]
            next_i = k + 1
        else:
            # Handle experimental `trait Alias = A + B;`
            semi = self._find_top_level(tokens, k, end, ";")
            if semi is not None:
                end_tok = tokens[semi]
                next_i = semi + 1
            else:
                end_tok = tokens[max(item_start_idx, k - 1)]
                next_i = k

        start_tok = _choose_start_token(tokens, attrs, tokens[item_start_idx], lines)
        qual = f"{self._inline_prefix(inline_mods)}{tname}"
        qname = f"{self._qname_prefix(mod_node, inline_mods)}::{tname}"
        key = self._alloc_key(rel, qual, start_tok.line)
        doc = _extract_doc_comment(lines, start_tok.line, tokens, attrs)
        sig = _compact_sig(lines, tokens, item_start_idx, sig_end)

        self._register_symbol(
            rel=rel,
            key=key,
            sym_name=tname,
            qname=qname,
            kind="trait",
            start_tok=start_tok,
            end_tok=end_tok,
            name_tok=name_tok,
            is_definition=True,
            parent_key=None,
            signature=sig,
            documentation=doc,
            visibility=vis,
            in_test_scope=in_test_scope,
        )
        scope = self.mod_scopes[mod_id]
        self._bind_scope_item(scope, tname, key, vis == "pub", rel, in_test_scope)

        if super_slice is not None:
            self.trait_supers.append(
                _TraitSuperSite(mod_id, rel, key, super_slice[0], super_slice[1], gen_params, in_test_scope)
            )
        if where_slice is not None:
            self._queue_where_type_refs(rel, tokens, where_slice[0], where_slice[1], mod_id, key, gen_params, in_test_scope)

        if body_span is not None:
            self._parse_assoc_items(
                rel=rel,
                tokens=tokens,
                start=body_span[0],
                end=body_span[1],
                mod_id=mod_id,
                mod_node=mod_node,
                inline_mods=inline_mods,
                in_test_scope=in_test_scope,
                parent_key=key,
                key_prefix=f"{qual}::",
                qname_prefix=qname,
                trait_qname_alt=None,
                inherited_vis=vis,
                impl_info=None,
                trait_key=key,
                extra_generics=gen_params,
                macro_depth=macro_depth,
            )

        return next_i

    def _parse_impl(
        self,
        *,
        rel: str,
        tokens: list[Token],
        kw_idx: int,
        end: int,
        attrs: list[tuple[int, int]],
        mod_id: str,
        mod_node: ModuleNode,
        inline_mods: tuple[str, ...],
        in_test_scope: bool,
        macro_depth: int,
    ) -> int:
        k = kw_idx + 1
        gen_params: frozenset[str] = frozenset()
        if k < end and tokens[k].text == "<":
            close = find_matching(tokens, k, "<", ">", end)
            if close is not None:
                gen_params = _extract_generic_params(tokens, k, close)
                k = close + 1

        if k < end and tokens[k].kind == "IDENT" and tokens[k].text == "const":
            k += 1

        header_start = k
        for_idx: int | None = None
        where_idx: int | None = None
        body_lbrace: int | None = None

        scan = k
        while scan < end:
            t = tokens[scan].text
            if t == "{":
                body_lbrace = scan
                break
            if t == ";":
                return scan + 1
            if tokens[scan].kind == "IDENT" and t == "where" and where_idx is None:
                where_idx = scan
                scan = skip_where_clause(tokens, scan, end, ("{", ";"))
                continue
            if (
                tokens[scan].kind == "IDENT"
                and t == "for"
                and where_idx is None
                and for_idx is None
                and not (scan + 1 < end and tokens[scan + 1].text == "<")
            ):
                for_idx = scan
                scan += 1
                continue
            if t in ("(", "[", "<"):
                cc = ")" if t == "(" else ("]" if t == "[" else ">")
                close = find_matching(tokens, scan, t, cc, end)
                scan = (close + 1) if close is not None else (scan + 1)
                continue
            scan += 1

        if body_lbrace is None:
            return scan

        body_rbrace = find_matching(tokens, body_lbrace, "{", "}", end)
        if body_rbrace is None:
            return body_lbrace + 1

        header_end = where_idx if where_idx is not None else body_lbrace
        where_slice = (where_idx + 1, body_lbrace) if where_idx is not None else None

        is_trait_impl = for_idx is not None
        if is_trait_impl and for_idx is not None:
            trait_slice = (header_start, for_idx)
            target_slice = (for_idx + 1, header_end)
            trait_leading, trait_segs, trait_gen = _extract_primary_type_path(tokens, trait_slice[0], trait_slice[1])
        else:
            trait_slice = None
            target_slice = (header_start, header_end)
            trait_leading, trait_segs, trait_gen = False, (), None

        target_leading, target_segs, target_gen = _extract_primary_type_path(tokens, target_slice[0], target_slice[1])
        target_short = target_segs[-1] if target_segs else _norm_token_span(tokens, target_slice[0], target_slice[1])
        if not target_short:
            target_short = f"anon_{tokens[kw_idx].line}"

        # Same-file parent_key resolution if available immediately
        scope = self.mod_scopes[mod_id]
        immediate_parent: str | None = None
        if len(target_segs) == 1 and target_segs[0] in scope.items:
            cand = scope.items[target_segs[0]][0]
            if in_test_scope or cand not in self.test_scope_keys:
                immediate_parent = cand

        impl_info = _ImplInfo(
            mod_id=mod_id,
            file_path=rel,
            line=tokens[kw_idx].line,
            col=tokens[kw_idx].col,
            in_test_scope=in_test_scope,
            is_trait_impl=is_trait_impl,
            trait_leading_colon=trait_leading,
            trait_segments=trait_segs,
            trait_slice=trait_slice,
            target_leading_colon=target_leading,
            target_segments=target_segs,
            target_slice=target_slice,
            where_slice=where_slice,
            generic_params=gen_params,
            resolved_target_key=immediate_parent,
        )
        self.impls.append(impl_info)

        inline_pref = self._inline_prefix(inline_mods)
        qname_mod = self._qname_prefix(mod_node, inline_mods)

        if is_trait_impl:
            trait_short = trait_segs[-1] if trait_segs else "Trait"
            if trait_gen is not None and trait_gen[0] < trait_gen[1]:
                gen_norm = _norm_token_span(tokens, trait_gen[0], trait_gen[1])
                trait_key_label = f"{trait_short}<{gen_norm}>"
            else:
                trait_key_label = trait_short
            key_prefix = f"{inline_pref}<{target_short} as {trait_key_label}>::"
            qname_prefix = f"{qname_mod}::{target_short}"
            trait_qname_alt = f"{qname_mod}::<{target_short} as {trait_short}>"
            trait_qname_generic_alt = f"{qname_mod}::<{target_short} as {trait_key_label}>"
            inherited_vis = "pub"
        else:
            if target_gen is not None and target_gen[0] < target_gen[1]:
                gen_norm = _norm_token_span(tokens, target_gen[0], target_gen[1])
                # Use plain Target::method unless it collides; _alloc_key handles fallback
                key_prefix = f"{inline_pref}{target_short}::"
                _ = gen_norm
            else:
                key_prefix = f"{inline_pref}{target_short}::"
            qname_prefix = f"{qname_mod}::{target_short}"
            trait_qname_alt = None
            trait_qname_generic_alt = None
            inherited_vis = None

        self._parse_assoc_items(
            rel=rel,
            tokens=tokens,
            start=body_lbrace + 1,
            end=body_rbrace,
            mod_id=mod_id,
            mod_node=mod_node,
            inline_mods=inline_mods,
            in_test_scope=in_test_scope,
            parent_key=immediate_parent,
            key_prefix=key_prefix,
            qname_prefix=qname_prefix,
            trait_qname_alt=trait_qname_alt,
            trait_qname_generic_alt=trait_qname_generic_alt,
            inherited_vis=inherited_vis,
            impl_info=impl_info,
            trait_key=None,
            extra_generics=gen_params,
            macro_depth=macro_depth,
        )
        return body_rbrace + 1

    def _parse_assoc_items(
        self,
        *,
        rel: str,
        tokens: list[Token],
        start: int,
        end: int,
        mod_id: str,
        mod_node: ModuleNode,
        inline_mods: tuple[str, ...],
        in_test_scope: bool,
        parent_key: str | None,
        key_prefix: str,
        qname_prefix: str,
        trait_qname_alt: str | None,
        inherited_vis: str | None,
        impl_info: _ImplInfo | None,
        trait_key: str | None,
        extra_generics: frozenset[str],
        macro_depth: int,
        trait_qname_generic_alt: str | None = None,
    ) -> None:
        pending_attrs: list[tuple[int, int]] = []
        i = start

        while i < end:
            tok = tokens[i]
            t = tok.text

            if t == "#":
                res = parse_attr_span(tokens, i, end)
                if res is not None:
                    next_i, is_inner = res
                    if is_inner:
                        if attr_is_cfg_test(tokens, i, next_i):
                            in_test_scope = True
                            if impl_info is not None:
                                impl_info.in_test_scope = True
                    else:
                        pending_attrs.append((i, next_i))
                    i = next_i
                    continue
                i += 1
                continue

            if t == ";":
                pending_attrs = []
                i += 1
                continue

            attrs = pending_attrs
            pending_attrs = []
            item_start_idx = i
            item_is_test = in_test_scope or _attrs_have_cfg_test(tokens, attrs)

            raw_vis, j = _parse_visibility(tokens, i, end)
            eff_vis = inherited_vis if inherited_vis is not None else raw_vis
            if j >= end:
                break

            k = j
            while k < end and tokens[k].kind == "IDENT":
                kt = tokens[k].text
                if kt in ("default", "unsafe", "async"):
                    k += 1
                    continue
                if kt == "const":
                    if k + 1 < end and tokens[k + 1].kind == "IDENT" and tokens[k + 1].text in (
                        "unsafe",
                        "extern",
                        "fn",
                    ):
                        k += 1
                        continue
                    break
                if kt == "extern":
                    k += 1
                    if k < end and tokens[k].kind == "STRING":
                        k += 1
                    continue
                break

            if k >= end:
                break
            kw = tokens[k].text if tokens[k].kind == "IDENT" else ""

            if kw == "fn":
                i = self._parse_fn(
                    rel=rel,
                    tokens=tokens,
                    item_start_idx=item_start_idx,
                    fn_kw_idx=k,
                    end=end,
                    attrs=attrs,
                    vis=eff_vis,
                    mod_id=mod_id,
                    mod_node=mod_node,
                    inline_mods=inline_mods,
                    in_test_scope=item_is_test,
                    kind="method",
                    parent_key=parent_key,
                    impl_info=impl_info,
                    trait_key=trait_key,
                    in_extern=False,
                    extra_generics=extra_generics,
                    key_prefix=key_prefix,
                    qname_prefix=qname_prefix,
                    trait_qname_alt=trait_qname_alt,
                    trait_qname_generic_alt=trait_qname_generic_alt,
                )
                continue

            if kw == "type":
                i = self._parse_type_alias(
                    rel=rel,
                    tokens=tokens,
                    item_start_idx=item_start_idx,
                    kw_idx=k,
                    end=end,
                    attrs=attrs,
                    vis=eff_vis,
                    mod_id=mod_id,
                    mod_node=mod_node,
                    inline_mods=inline_mods,
                    in_test_scope=item_is_test,
                    parent_key=parent_key,
                    qual_prefix=key_prefix,
                    qname_prefix=qname_prefix,
                    in_extern=False,
                    extra_generics=extra_generics,
                    bind_in_scope=False,
                    impl_info=impl_info,
                )
                continue

            if kw == "const":
                i = self._parse_const_or_static(
                    rel=rel,
                    tokens=tokens,
                    item_start_idx=item_start_idx,
                    kw_idx=k,
                    end=end,
                    attrs=attrs,
                    vis=eff_vis,
                    mod_id=mod_id,
                    mod_node=mod_node,
                    inline_mods=inline_mods,
                    in_test_scope=item_is_test,
                    parent_key=parent_key,
                    qual_prefix=key_prefix,
                    qname_prefix=qname_prefix,
                    in_extern=False,
                    extra_generics=extra_generics,
                    bind_in_scope=False,
                    impl_info=impl_info,
                    macro_depth=macro_depth,
                )
                continue

            if macro_depth < _MAX_MACRO_DEPTH and j == item_start_idx:
                mac = _match_item_macro(tokens, i, end)
                if mac is not None:
                    open_idx, close_idx = mac
                    for s_idx, e_idx in iter_macro_body_slices(tokens, open_idx + 1, close_idx):
                        self._parse_assoc_items(
                            rel=rel,
                            tokens=tokens,
                            start=s_idx,
                            end=e_idx,
                            mod_id=mod_id,
                            mod_node=mod_node,
                            inline_mods=inline_mods,
                            in_test_scope=item_is_test,
                            parent_key=parent_key,
                            key_prefix=key_prefix,
                            qname_prefix=qname_prefix,
                            trait_qname_alt=trait_qname_alt,
                            trait_qname_generic_alt=trait_qname_generic_alt,
                            inherited_vis=inherited_vis,
                            impl_info=impl_info,
                            trait_key=trait_key,
                            extra_generics=extra_generics,
                            macro_depth=macro_depth + 1,
                        )
                    i = close_idx + 1
                    if i < end and tokens[i].text == ";":
                        i += 1
                    continue

            if t in ("{", "(", "["):
                cc = "}" if t == "{" else (")" if t == "(" else "]")
                close = find_matching(tokens, i, t, cc, end)
                i = (close + 1) if close is not None else (i + 1)
            else:
                i += 1

    def _parse_type_alias(
        self,
        *,
        rel: str,
        tokens: list[Token],
        item_start_idx: int,
        kw_idx: int,
        end: int,
        attrs: list[tuple[int, int]],
        vis: str,
        mod_id: str,
        mod_node: ModuleNode,
        inline_mods: tuple[str, ...],
        in_test_scope: bool,
        parent_key: str | None,
        qual_prefix: str,
        qname_prefix: str,
        in_extern: bool,
        extra_generics: frozenset[str],
        bind_in_scope: bool,
        impl_info: _ImplInfo | None = None,
    ) -> int:
        lines = self.lines[rel]
        if kw_idx + 1 >= end or tokens[kw_idx + 1].kind != "IDENT":
            return kw_idx + 1
        name_tok = tokens[kw_idx + 1]
        tname = strip_raw(name_tok.text)
        k = kw_idx + 2

        gen_params = set(extra_generics)
        if k < end and tokens[k].text == "<":
            close = find_matching(tokens, k, "<", ">", end)
            if close is not None:
                gen_params |= _extract_generic_params(tokens, k, close)
                k = close + 1

        semi = self._find_top_level(tokens, k, end, ";")
        end_idx = (semi + 1) if semi is not None else end
        eq_idx = self._find_top_level(tokens, k, semi if semi is not None else end, "=")
        is_definition = (eq_idx is not None) and (not in_extern)

        start_tok = _choose_start_token(tokens, attrs, tokens[item_start_idx], lines)
        end_tok = tokens[max(item_start_idx, end_idx - 1)]
        key = self._alloc_key(rel, f"{qual_prefix}{tname}", start_tok.line)
        qname = f"{qname_prefix}::{tname}"
        doc = _extract_doc_comment(lines, start_tok.line, tokens, attrs)
        sig = _compact_sig(lines, tokens, item_start_idx, semi if semi is not None else end_idx)

        self._register_symbol(
            rel=rel,
            key=key,
            sym_name=tname,
            qname=qname,
            kind="type_alias",
            start_tok=start_tok,
            end_tok=end_tok,
            name_tok=name_tok,
            is_definition=is_definition,
            parent_key=parent_key,
            signature=sig,
            documentation=doc,
            visibility=vis,
            in_test_scope=in_test_scope,
        )
        if bind_in_scope:
            scope = self.mod_scopes[mod_id]
            self._bind_scope_item(scope, tname, key, vis == "pub", rel, in_test_scope)
        if impl_info is not None:
            impl_info.assoc_keys.append(key)

        if eq_idx is not None:
            rhs_end = semi if semi is not None else end
            self.type_ref_sites.append(
                _TypeRefSite(mod_id, rel, key, eq_idx + 1, rhs_end, frozenset(gen_params), in_test_scope, impl_info)
            )
            leading, segs, _ = _extract_primary_type_path(tokens, eq_idx + 1, rhs_end)
            if segs:
                self.type_alias_targets[key] = (mod_id, leading, segs)

        return end_idx

    def _parse_const_or_static(
        self,
        *,
        rel: str,
        tokens: list[Token],
        item_start_idx: int,
        kw_idx: int,
        end: int,
        attrs: list[tuple[int, int]],
        vis: str,
        mod_id: str,
        mod_node: ModuleNode,
        inline_mods: tuple[str, ...],
        in_test_scope: bool,
        parent_key: str | None,
        qual_prefix: str,
        qname_prefix: str,
        in_extern: bool,
        extra_generics: frozenset[str],
        bind_in_scope: bool,
        impl_info: _ImplInfo | None = None,
        macro_depth: int = 0,
    ) -> int:
        lines = self.lines[rel]
        k = kw_idx + 1
        if k < end and tokens[k].kind == "IDENT" and tokens[k].text == "mut":
            k += 1
        if k >= end or tokens[k].kind != "IDENT":
            return k
        name_tok = tokens[k]
        vname = strip_raw(name_tok.text)
        semi = self._find_top_level(tokens, k + 1, end, ";")
        end_idx = (semi + 1) if semi is not None else end

        # Anonymous `const _: ... = { ... };`: emit no `_` symbol, descend into block items
        if vname == "_":
            if tokens[kw_idx].text == "const" and not in_extern:
                limit = semi if semi is not None else end
                colon_idx = self._find_top_level(tokens, k + 1, limit, ":")
                eq_idx = self._find_top_level(
                    tokens, (colon_idx + 1) if colon_idx is not None else (k + 1), limit, "="
                )
                if eq_idx is not None:
                    rhs = eq_idx + 1
                    if rhs < limit and tokens[rhs].kind == "IDENT" and tokens[rhs].text in ("const", "unsafe"):
                        rhs += 1
                    if rhs < limit and tokens[rhs].text == "{":
                        close = find_matching(tokens, rhs, "{", "}", limit)
                        if close is not None:
                            self._parse_items(
                                rel=rel,
                                tokens=tokens,
                                start=rhs + 1,
                                end=close,
                                mod_id=mod_id,
                                mod_node=mod_node,
                                inline_mods=inline_mods,
                                in_test_scope=in_test_scope,
                                macro_depth=macro_depth,
                                in_extern=False,
                            )
            return end_idx

        limit = semi if semi is not None else end
        colon_idx = self._find_top_level(tokens, k + 1, limit, ":")
        eq_idx = self._find_top_level(tokens, (colon_idx + 1) if colon_idx is not None else (k + 1), limit, "=")
        is_definition = (eq_idx is not None) and (not in_extern)

        start_tok = _choose_start_token(tokens, attrs, tokens[item_start_idx], lines)
        end_tok = tokens[max(item_start_idx, end_idx - 1)]
        key = self._alloc_key(rel, f"{qual_prefix}{vname}", start_tok.line)
        qname = f"{qname_prefix}::{vname}"
        doc = _extract_doc_comment(lines, start_tok.line, tokens, attrs)
        sig_stop = eq_idx if eq_idx is not None else limit
        sig = _compact_sig(lines, tokens, item_start_idx, sig_stop)

        self._register_symbol(
            rel=rel,
            key=key,
            sym_name=vname,
            qname=qname,
            kind="variable",
            start_tok=start_tok,
            end_tok=end_tok,
            name_tok=name_tok,
            is_definition=is_definition,
            parent_key=parent_key,
            signature=sig,
            documentation=doc,
            visibility=vis,
            in_test_scope=in_test_scope,
        )
        if bind_in_scope:
            scope = self.mod_scopes[mod_id]
            self._bind_scope_item(scope, vname, key, vis == "pub", rel, in_test_scope)
        if impl_info is not None:
            impl_info.assoc_keys.append(key)

        if colon_idx is not None:
            type_end = eq_idx if eq_idx is not None else limit
            if colon_idx + 1 < type_end:
                self.type_ref_sites.append(
                    _TypeRefSite(mod_id, rel, key, colon_idx + 1, type_end, extra_generics, in_test_scope, impl_info)
                )

        return end_idx

    def _skip_attrs_and_vis(self, tokens: list[Token], start: int, end: int) -> int:
        i = start
        while i < end and tokens[i].text == "#":
            res = parse_attr_span(tokens, i, end)
            if res is None:
                break
            i = res[0]
        _, i = _parse_visibility(tokens, i, end)
        return i

    def _queue_where_type_refs(
        self,
        rel: str,
        tokens: list[Token],
        start: int,
        end: int,
        mod_id: str,
        enclosing_key: str,
        gen_params: frozenset[str],
        in_test_scope: bool,
        impl_info: _ImplInfo | None = None,
    ) -> None:
        for seg_s, seg_e in split_top_level(tokens, start, end, ","):
            colon = self._find_top_level(tokens, seg_s, seg_e, ":")
            if colon is not None and colon + 1 < seg_e:
                self.type_ref_sites.append(
                    _TypeRefSite(mod_id, rel, enclosing_key, colon + 1, seg_e, gen_params, in_test_scope, impl_info)
                )

    # ------------------------------------------------------------------
    # Pass 2: Fixed-Point Use Propagation & Resolution
    # ------------------------------------------------------------------

    def _crate_info_for(self, mod_node: ModuleNode) -> CrateInfo | None:
        return self.graph.crate_by_root.get(mod_node.crate_root)

    def _resolve_crate_root(self, scope: _ModScope, ident: str) -> str | None:
        """Resolve a workspace crate name or dependency alias to its crate root mod_id."""
        mapped = scope.extern_aliases.get(ident, ident)
        mod_node = self.graph.modules.get(scope.file_path)
        if mod_node is not None:
            cinfo = self._crate_info_for(mod_node)
            if cinfo is not None:
                canon = cinfo.deps.get(mapped) or cinfo.dev_deps.get(mapped)
                if canon and canon in self.crate_root_by_name:
                    return self.crate_root_by_name[canon]
        if mapped in self.crate_root_by_name:
            return self.crate_root_by_name[mapped]
        return None

    def _record_external_crate(
        self,
        rel: str,
        mod_node: ModuleNode,
        scope: _ModScope,
        ident: str,
        line: int,
    ) -> None:
        if not ident or ident in _STD_CRATES:
            return
        mapped = scope.extern_aliases.get(ident, ident)
        if mapped in _STD_CRATES or mapped in self.graph.workspace_crates:
            return
        cinfo = self._crate_info_for(mod_node)
        canonical: str | None = None
        if cinfo is not None:
            if mapped in cinfo.deps:
                canonical = cinfo.deps[mapped]
            elif mod_node.target_kind in ("example", "bench") and mapped in cinfo.dev_deps:
                canonical = cinfo.dev_deps[mapped]
        if canonical is None or canonical in _STD_CRATES or canonical in self.graph.workspace_crates:
            return
        key = (rel, canonical)
        prev = self.external_uses.get(key)
        if prev is None or line < prev:
            self.external_uses[key] = line

    def _resolve_member_on_type(self, type_key: str, member: str) -> str | None:
        """Resolve an associated item, enum variant, inherent method, or trait method on type_key."""
        cur_key = type_key
        for _ in range(2):
            ev = self.enum_variants.get(cur_key)
            if ev and member in ev:
                return ev[member]
            inh = self.inherent_methods.get(cur_key)
            if inh and member in inh:
                return inh[member]
            tm = self.trait_methods.get(cur_key)
            if tm and member in tm:
                return tm[member]
            tim = self.trait_impl_methods.get(cur_key)
            if tim and member in tim:
                return tim[member]
            for super_key in self.trait_super_keys.get(cur_key, ()):
                stm = self.trait_methods.get(super_key)
                if stm and member in stm:
                    return stm[member]
            nxt = self.resolved_alias_keys.get(cur_key)
            if nxt is None or nxt == cur_key:
                break
            cur_key = nxt
        return None

    def _resolve_path(
        self,
        mod_id: str,
        segments: tuple[str, ...],
        leading_colon: bool = False,
        want: str = "any",
        fn_local_imports: dict[str, tuple[str, str, str]] | None = None,
    ) -> tuple[str, str, str] | None:
        """Resolve a Rust path in `mod_id` without global name guessing.

        Returns ("sym", sym_key, def_file) or ("mod", target_mod_id, def_file) or None.
        """
        if not segments:
            return None
        scope = self.mod_scopes.get(mod_id)
        if scope is None:
            return None

        first = segments[0]

        # Function-local `use` bindings (checked first for single or multi-segment relative paths)
        if fn_local_imports and not leading_colon and first in fn_local_imports:
            bk, bt, bf = fn_local_imports[first]
            if len(segments) == 1:
                return (bk, bt, bf)
            if bk == "mod":
                return self._walk_from_mod(bt, segments[1:], cross_crate=(self.mod_scopes[bt].crate_root != scope.crate_root), want=want)
            if bk == "sym" and len(segments) == 2:
                mk = self._resolve_member_on_type(bt, segments[1])
                if mk and mk in self.data.symbols:
                    return ("sym", mk, self.data.symbols[mk].path)

        # Determine starting module
        cur_mod: str | None = None
        rest: tuple[str, ...] = segments
        cross_crate = False

        if first == "crate" or first == "$crate":
            cur_mod = scope.crate_root
            rest = segments[1:]
        elif first == "self":
            cur_mod = mod_id
            rest = segments[1:]
        elif first == "super":
            cur = mod_id
            idx = 0
            while idx < len(segments) and segments[idx] == "super":
                sc = self.mod_scopes.get(cur)
                if sc is None or sc.parent_mod_id is None:
                    return None
                cur = sc.parent_mod_id
                idx += 1
            cur_mod = cur
            rest = segments[idx:]
        elif leading_colon:
            target_root = self._resolve_crate_root(scope, first)
            if target_root is None:
                return None
            cur_mod = target_root
            rest = segments[1:]
            cross_crate = target_root != scope.crate_root
        else:
            # Relative path starting in current module
            if len(segments) == 1:
                hit = self._lookup_in_scope(scope, first, cross_crate=False, want=want)
                if hit is not None:
                    return hit
                if want == "macro":
                    # Textual macro scope: walk enclosing modules up to crate root
                    cur = scope.parent_mod_id
                    while cur is not None:
                        psc = self.mod_scopes.get(cur)
                        if psc is None:
                            break
                        if first in psc.macros:
                            sk, _, df = psc.macros[first]
                            if scope.is_test_scope or sk not in self.test_scope_keys:
                                return ("sym", sk, df)
                        cur = psc.parent_mod_id
                    rsc = self.mod_scopes.get(scope.crate_root)
                    if rsc is not None and first in rsc.macros:
                        sk, _, df = rsc.macros[first]
                        if scope.is_test_scope or sk not in self.test_scope_keys:
                            return ("sym", sk, df)
                target_root = self._resolve_crate_root(scope, first)
                if target_root is not None:
                    return ("mod", target_root, self.mod_scopes[target_root].file_path)
                return None

            # Multi-segment relative path
            if first in scope.submods:
                sub_id, _ = scope.submods[first]
                cur_mod = sub_id
                rest = segments[1:]
                cross_crate = self.mod_scopes[sub_id].crate_root != scope.crate_root
            elif first in scope.items:
                sym_key, _, _ = scope.items[first]
                if len(segments) == 2:
                    mk = self._resolve_member_on_type(sym_key, segments[1])
                    if mk and mk in self.data.symbols:
                        return ("sym", mk, self.data.symbols[mk].path)
                return None
            else:
                target_root = self._resolve_crate_root(scope, first)
                if target_root is not None:
                    cur_mod = target_root
                    rest = segments[1:]
                    cross_crate = target_root != scope.crate_root
                else:
                    return None

        if cur_mod is None:
            return None
        if not rest:
            return ("mod", cur_mod, self.mod_scopes[cur_mod].file_path)
        return self._walk_from_mod(cur_mod, rest, cross_crate=cross_crate, want=want)

    def _lookup_in_scope(
        self,
        scope: _ModScope,
        seg: str,
        *,
        cross_crate: bool,
        want: str,
    ) -> tuple[str, str, str] | None:
        def _check_item() -> tuple[str, str, str] | None:
            e = scope.items.get(seg)
            if e is not None and (not cross_crate or e[1]):
                return ("sym", e[0], e[2])
            return None

        def _check_macro() -> tuple[str, str, str] | None:
            e = scope.macros.get(seg)
            if e is not None and (not cross_crate or e[1]):
                return ("sym", e[0], e[2])
            return None

        def _check_mod() -> tuple[str, str, str] | None:
            e = scope.submods.get(seg)
            if e is not None and (not cross_crate or e[1]):
                sub_id = e[0]
                return ("mod", sub_id, self.mod_scopes[sub_id].file_path)
            return None

        if want == "macro":
            return _check_macro() or _check_item()
        if want == "mod":
            return _check_mod() or _check_item()
        if want in ("value", "type"):
            return _check_item() or _check_mod() or _check_macro()
        return _check_item() or _check_mod() or _check_macro()

    def _walk_from_mod(
        self,
        start_mod: str,
        rest: tuple[str, ...],
        *,
        cross_crate: bool,
        want: str,
    ) -> tuple[str, str, str] | None:
        cur = start_mod
        for idx, seg in enumerate(rest):
            sc = self.mod_scopes.get(cur)
            if sc is None:
                return None
            is_last = idx == len(rest) - 1
            if not is_last:
                sub = sc.submods.get(seg)
                if sub is not None and (not cross_crate or sub[1]):
                    cur = sub[0]
                    continue
                if idx == len(rest) - 2:
                    it = sc.items.get(seg)
                    if it is not None and (not cross_crate or it[1]):
                        mk = self._resolve_member_on_type(it[0], rest[-1])
                        if mk and mk in self.data.symbols:
                            return ("sym", mk, self.data.symbols[mk].path)
                return None
            return self._lookup_in_scope(sc, seg, cross_crate=cross_crate, want=want)
        return None

    def _propagate_macro_uses(self) -> None:
        """Propagate `macro_rules!` from `#[macro_use] mod ...` children into parent scopes."""
        if not self.macro_use_mods:
            return
        ordered = [e for e in self.macro_use_mods if not e[3]] + [
            e for e in self.macro_use_mods if e[3]
        ]
        for _ in range(_MAX_REEXPORT_ROUNDS):
            changed = False
            for parent_mod_id, child_mod_id, allowed_names, is_test in ordered:
                parent_scope = self.mod_scopes.get(parent_mod_id)
                child_scope = self.mod_scopes.get(child_mod_id)
                if parent_scope is None or child_scope is None or parent_scope is child_scope:
                    continue
                mod_is_test = is_test or child_scope.is_test_scope
                for mname, (sk, _is_pub, df) in child_scope.macros.items():
                    if allowed_names is not None and mname not in allowed_names:
                        continue
                    macro_is_test = mod_is_test or (sk in self.test_scope_keys)
                    if macro_is_test and not parent_scope.is_test_scope:
                        continue
                    if mname in parent_scope.local_macros:
                        continue
                    prev = parent_scope.macros.get(mname)
                    prev_is_test = prev is not None and prev[0] in self.test_scope_keys
                    if macro_is_test and prev is not None and not prev_is_test:
                        continue
                    if prev is None or (not macro_is_test and prev_is_test):
                        parent_scope.macros[mname] = (sk, False, df)
                        changed = True
            if not changed:
                break

    def _propagate_uses(self) -> None:
        """Fixed-point propagation of `use` and `pub use` re-exports across modules and crates."""
        ordered_uses = [u for u in self.uses if not u.in_test_scope] + [
            u for u in self.uses if u.in_test_scope
        ]
        for _ in range(_MAX_REEXPORT_ROUNDS):
            changed = False
            for u in ordered_uses:
                dst_scope = self.mod_scopes.get(u.mod_id)
                if dst_scope is None:
                    continue

                if u.is_glob:
                    target = self._resolve_path(u.mod_id, u.segments, u.leading_colon, want="mod")
                    if target is None:
                        continue
                    tk, tt, _tf = target
                    if tk == "mod":
                        src_scope = self.mod_scopes.get(tt)
                        if src_scope is None or src_scope is dst_scope:
                            continue
                        same_crate = src_scope.crate_root == dst_scope.crate_root
                        allow_private = same_crate and not u.is_pub
                        for nm, (sub_id, is_pub) in src_scope.submods.items():
                            if not is_pub and not allow_private:
                                continue
                            if not u.in_test_scope and self.mod_scopes[sub_id].is_test_scope:
                                continue
                            if nm in dst_scope.local_submods:
                                continue
                            prev = dst_scope.submods.get(nm)
                            prev_is_test = prev is not None and self.mod_scopes[prev[0]].is_test_scope
                            if u.in_test_scope and prev is not None and not prev_is_test:
                                continue
                            new_pub = u.is_pub or (prev[1] if prev and prev[0] == sub_id else False)
                            if (
                                prev is None
                                or (not u.in_test_scope and prev_is_test)
                                or (prev[0] == sub_id and not prev[1] and new_pub)
                            ):
                                dst_scope.submods[nm] = (sub_id, new_pub)
                                changed = True
                        for nm, (sk, is_pub, df) in src_scope.items.items():
                            if not is_pub and not allow_private:
                                continue
                            if not u.in_test_scope and sk in self.test_scope_keys:
                                continue
                            if nm in dst_scope.local_items:
                                continue
                            prev = dst_scope.items.get(nm)
                            prev_is_test = prev is not None and prev[0] in self.test_scope_keys
                            if u.in_test_scope and prev is not None and not prev_is_test:
                                continue
                            new_pub = u.is_pub or (prev[1] if prev and prev[0] == sk else False)
                            if (
                                prev is None
                                or (not u.in_test_scope and prev_is_test)
                                or (prev[0] == sk and not prev[1] and new_pub)
                            ):
                                dst_scope.items[nm] = (sk, new_pub, df)
                                changed = True
                        for nm, (sk, is_pub, df) in src_scope.macros.items():
                            if not is_pub and not allow_private:
                                continue
                            if not u.in_test_scope and sk in self.test_scope_keys:
                                continue
                            if nm in dst_scope.local_macros:
                                continue
                            prev = dst_scope.macros.get(nm)
                            prev_is_test = prev is not None and prev[0] in self.test_scope_keys
                            if u.in_test_scope and prev is not None and not prev_is_test:
                                continue
                            new_pub = u.is_pub or (prev[1] if prev and prev[0] == sk else False)
                            if (
                                prev is None
                                or (not u.in_test_scope and prev_is_test)
                                or (prev[0] == sk and not prev[1] and new_pub)
                            ):
                                dst_scope.macros[nm] = (sk, new_pub, df)
                                changed = True
                    elif tk == "sym" and tt in self.enum_variants:
                        enum_sym = self.data.symbols.get(tt)
                        df = enum_sym.path if enum_sym else dst_scope.file_path
                        for vname, vkey in self.enum_variants[tt].items():
                            if not u.in_test_scope and vkey in self.test_scope_keys:
                                continue
                            if vname in dst_scope.local_items:
                                continue
                            prev = dst_scope.items.get(vname)
                            prev_is_test = prev is not None and prev[0] in self.test_scope_keys
                            if u.in_test_scope and prev is not None and not prev_is_test:
                                continue
                            new_pub = u.is_pub or (prev[1] if prev and prev[0] == vkey else False)
                            if (
                                prev is None
                                or (not u.in_test_scope and prev_is_test)
                                or (prev[0] == vkey and not prev[1] and new_pub)
                            ):
                                dst_scope.items[vname] = (vkey, new_pub, df)
                                changed = True
                    continue

                # Explicit import `use a::b::C [as D];`
                local_name = u.alias if u.alias is not None else u.segments[-1]
                if local_name == "_":
                    continue

                # Check item, mod, and macro namespaces (a path in Rust can import multiple)
                item_hit = self._resolve_path(u.mod_id, u.segments, u.leading_colon, want="value")
                if item_hit is not None and item_hit[0] == "sym":
                    _, sk, df = item_hit
                    if u.in_test_scope or sk not in self.test_scope_keys:
                        prev = dst_scope.items.get(local_name)
                        prev_is_test = prev is not None and prev[0] in self.test_scope_keys
                        if not (u.in_test_scope and prev is not None and not prev_is_test):
                            new_pub = u.is_pub or (prev[1] if prev and prev[0] == sk else False)
                            if (
                                prev is None
                                or (not u.in_test_scope and prev_is_test)
                                or (prev[0] == sk and not prev[1] and new_pub)
                            ):
                                dst_scope.items[local_name] = (sk, new_pub, df)
                                changed = True

                mod_hit = self._resolve_path(u.mod_id, u.segments, u.leading_colon, want="mod")
                if mod_hit is not None and mod_hit[0] == "mod":
                    _, sub_id, _ = mod_hit
                    if u.in_test_scope or not self.mod_scopes[sub_id].is_test_scope:
                        prev = dst_scope.submods.get(local_name)
                        prev_is_test = prev is not None and self.mod_scopes[prev[0]].is_test_scope
                        if not (u.in_test_scope and prev is not None and not prev_is_test):
                            new_pub = u.is_pub or (prev[1] if prev and prev[0] == sub_id else False)
                            if (
                                prev is None
                                or (not u.in_test_scope and prev_is_test)
                                or (prev[0] == sub_id and not prev[1] and new_pub)
                            ):
                                dst_scope.submods[local_name] = (sub_id, new_pub)
                                changed = True

                mac_hit = self._resolve_path(u.mod_id, u.segments, u.leading_colon, want="macro")
                if mac_hit is not None and mac_hit[0] == "sym":
                    _, sk, df = mac_hit
                    sym = self.data.symbols.get(sk)
                    if sym is not None and sym.kind == "macro" and (u.in_test_scope or sk not in self.test_scope_keys):
                        prev = dst_scope.macros.get(local_name)
                        prev_is_test = prev is not None and prev[0] in self.test_scope_keys
                        if not (u.in_test_scope and prev is not None and not prev_is_test):
                            new_pub = u.is_pub or (prev[1] if prev and prev[0] == sk else False)
                            if (
                                prev is None
                                or (not u.in_test_scope and prev_is_test)
                                or (prev[0] == sk and not prev[1] and new_pub)
                            ):
                                dst_scope.macros[local_name] = (sk, new_pub, df)
                                changed = True

            if not changed:
                break

    def _emit_use_includes(self) -> None:
        """Emit anti-cycle `includes` edges from non-test, non-glob `use` statements
        directly to each imported symbol's defining file, plus external_use facts."""
        for u in self.uses:
            if u.in_test_scope:
                continue
            scope = self.mod_scopes.get(u.mod_id)
            mod_node = self.graph.modules.get(u.file_path)
            if scope is not None and mod_node is not None and u.segments:
                self._record_external_crate(u.file_path, mod_node, scope, u.segments[0], u.line)

            if u.is_glob:
                continue

            # Resolve to defining file (following pub use re-exports)
            hit = self._resolve_path(u.mod_id, u.segments, u.leading_colon, want="any")
            if hit is None:
                continue
            hit_kind, hit_target, def_file = hit
            if hit_kind == "sym" and hit_target in self.test_scope_keys:
                continue
            if hit_kind == "mod" and hit_target in self.mod_scopes and self.mod_scopes[hit_target].is_test_scope:
                continue
            if def_file in self.data.paths and def_file != u.file_path:
                self.data.relationships.add(
                    RelRec(
                        kind="includes",
                        src_path=u.file_path,
                        dst_path=def_file,
                        site_path=u.file_path,
                        site_line=u.line,
                        site_col=u.col,
                    )
                )

    def _resolve_type_aliases(self) -> None:
        for alias_key, (mod_id, leading, segs) in self.type_alias_targets.items():
            hit = self._resolve_path(mod_id, segs, leading, want="type")
            if hit is not None and hit[0] == "sym" and hit[1] != alias_key:
                self.resolved_alias_keys[alias_key] = hit[1]

    def _resolve_impls_and_traits(self) -> None:
        # 1. Resolve impl blocks: target_key, trait_key, parent_key, method tables, inherits, overrides
        for imp in self.impls:
            target_key = imp.resolved_target_key
            if target_key is None and imp.target_segments:
                hit = self._resolve_path(imp.mod_id, imp.target_segments, imp.target_leading_colon, want="type")
                if hit is not None and hit[0] == "sym":
                    target_key = hit[1]
                    imp.resolved_target_key = target_key

            if target_key is not None:
                for ak in imp.assoc_keys:
                    sym = self.data.symbols.get(ak)
                    if sym is not None and sym.parent_key is None:
                        sym.parent_key = target_key
                target_table = self.trait_impl_methods if imp.is_trait_impl else self.inherent_methods
                m_map = target_table.setdefault(target_key, {})
                for mname, mkey, _ml, _mc in imp.methods:
                    prev_mk = m_map.get(mname)
                    if prev_mk is None or (
                        mkey not in self.test_scope_keys and prev_mk in self.test_scope_keys
                    ):
                        m_map[mname] = mkey

            trait_key: str | None = None
            if imp.is_trait_impl and imp.trait_segments:
                hit = self._resolve_path(imp.mod_id, imp.trait_segments, imp.trait_leading_colon, want="type")
                if hit is not None and hit[0] == "sym":
                    trait_key = hit[1]
                    imp.resolved_trait_key = trait_key

            target_sym = self.data.symbols.get(target_key) if target_key is not None else None
            target_in_file = target_sym is not None and target_sym.path == imp.file_path

            # Emit inherits & overrides ONLY outside test_scope
            if not imp.in_test_scope:
                if (
                    imp.is_trait_impl
                    and target_key is not None
                    and target_in_file
                    and trait_key is not None
                    and target_key != trait_key
                    and target_key not in self.test_scope_keys
                    and trait_key not in self.test_scope_keys
                ):
                    self.data.relationships.add(
                        RelRec(
                            kind="inherits",
                            src_key=target_key,
                            dst_key=trait_key,
                            site_path=imp.file_path,
                            site_line=imp.line,
                            site_col=imp.col,
                        )
                    )
                if imp.is_trait_impl and trait_key is not None and trait_key not in self.test_scope_keys:
                    t_methods = self.trait_methods.get(trait_key, {})
                    for mname, mkey, ml, mc in imp.methods:
                        if mkey in self.test_scope_keys:
                            continue
                        tm_key = t_methods.get(mname)
                        if tm_key is not None and tm_key != mkey and tm_key not in self.test_scope_keys:
                            self.data.relationships.add(
                                RelRec(
                                    kind="overrides",
                                    src_key=mkey,
                                    dst_key=tm_key,
                                    site_path=imp.file_path,
                                    site_line=ml,
                                    site_col=mc,
                                )
                            )

                # Queue type refs in impl target, trait generics, and where clause
                enc_key: str | None = None
                if target_key is not None and target_in_file and target_key not in self.test_scope_keys:
                    enc_key = target_key
                else:
                    for _mn, mk, _ml, _mc in imp.methods:
                        if mk not in self.test_scope_keys:
                            enc_key = mk
                            break
                    if enc_key is None:
                        for ak in imp.assoc_keys:
                            if ak not in self.test_scope_keys:
                                enc_key = ak
                                break
                if enc_key is not None:
                    if imp.trait_slice is not None:
                        self.type_ref_sites.append(
                            _TypeRefSite(
                                imp.mod_id,
                                imp.file_path,
                                enc_key,
                                imp.trait_slice[0],
                                imp.trait_slice[1],
                                imp.generic_params,
                                False,
                                imp,
                            )
                        )
                    self.type_ref_sites.append(
                        _TypeRefSite(
                            imp.mod_id,
                            imp.file_path,
                            enc_key,
                            imp.target_slice[0],
                            imp.target_slice[1],
                            imp.generic_params,
                            False,
                            imp,
                        )
                    )
                    if imp.where_slice is not None:
                        self._queue_where_type_refs(
                            imp.file_path,
                            self.tokens[imp.file_path],
                            imp.where_slice[0],
                            imp.where_slice[1],
                            imp.mod_id,
                            enc_key,
                            imp.generic_params,
                            False,
                            imp,
                        )

        # 2. Resolve trait supertraits (`trait Sub: Super1 + Super2`)
        for sup in self.trait_supers:
            if sup.in_test_scope:
                continue
            toks = self.tokens[sup.file_path]
            self._scan_supertrait_bounds(sup, toks)

    def _scan_supertrait_bounds(self, sup: _TraitSuperSite, tokens: list[Token]) -> None:
        mod_node = self.graph.modules[sup.file_path]
        scope = self.mod_scopes[sup.mod_id]
        i = sup.start
        end = sup.end
        while i < end:
            tok = tokens[i]
            t = tok.text
            if t == "#":
                res = parse_attr_span(tokens, i, end)
                i = res[0] if res is not None else (i + 1)
                continue
            if t == "<":
                close = find_matching(tokens, i, "<", ">", end)
                if close is not None:
                    # Scan generic args inside supertrait bound as type uses
                    self._scan_type_slice(
                        tokens, i + 1, close, sup.mod_id, sup.file_path, sup.trait_key, sup.generic_params, False, None
                    )
                    i = close + 1
                    continue
                i += 1
                continue
            if t == "(" or t == "[":
                cc = ")" if t == "(" else "]"
                close = find_matching(tokens, i, t, cc, end)
                i = (close + 1) if close is not None else (i + 1)
                continue
            if t == "::" or (tok.kind == "IDENT" and t not in _RUST_KEYWORDS and t not in _RUST_PRIMITIVES):
                leading, segs, last_tok, next_i = self._read_path(tokens, i, end)
                if segs:
                    if len(segs) >= 2:
                        self._record_external_crate(sup.file_path, mod_node, scope, segs[0], tokens[i].line)
                    if not (len(segs) == 1 and segs[0] in sup.generic_params):
                        hit = self._resolve_path(sup.mod_id, segs, leading, want="type")
                        if (
                            hit is not None
                            and hit[0] == "sym"
                            and hit[1] != sup.trait_key
                            and hit[1] not in self.test_scope_keys
                        ):
                            dst_key = hit[1]
                            self.trait_super_keys.setdefault(sup.trait_key, []).append(dst_key)
                            self.data.relationships.add(
                                RelRec(
                                    kind="inherits",
                                    src_key=sup.trait_key,
                                    dst_key=dst_key,
                                    site_path=sup.file_path,
                                    site_line=last_tok.line,
                                    site_col=last_tok.col,
                                )
                            )
                            self.data.occurrences.add(
                                OccRec(
                                    key=dst_key,
                                    path=sup.file_path,
                                    start_line=last_tok.line,
                                    start_col=last_tok.col,
                                    end_line=last_tok.end_line,
                                    end_col=last_tok.end_col,
                                    role="reference",
                                    enclosing_key=sup.trait_key,
                                )
                            )
                    i = next_i
                    continue
            i += 1

    # ------------------------------------------------------------------
    # Path Reading & Type Reference Scanning
    # ------------------------------------------------------------------

    def _read_path(
        self,
        tokens: list[Token],
        idx: int,
        end: int,
        allow_turbofish: bool = False,
    ) -> tuple[bool, tuple[str, ...], Token, int]:
        """Read a Rust path starting at idx. Returns (leading_colon, segments, last_ident_tok, next_idx)."""
        i = idx
        leading = False
        if i < end and tokens[i].text == "::":
            leading = True
            i += 1
        segs: list[str] = []
        last_tok = tokens[idx]
        if i >= end or tokens[i].kind != "IDENT":
            return leading, (), last_tok, idx + 1

        segs.append(strip_raw(tokens[i].text))
        last_tok = tokens[i]
        i += 1

        while i < end:
            if tokens[i].text == "::":
                if i + 1 < end and tokens[i + 1].kind == "IDENT":
                    segs.append(strip_raw(tokens[i + 1].text))
                    last_tok = tokens[i + 1]
                    i += 2
                    continue
                if allow_turbofish and i + 1 < end and tokens[i + 1].text == "<":
                    close = find_matching(tokens, i + 1, "<", ">", end)
                    if close is not None:
                        i = close + 1
                        continue
            break
        return leading, tuple(segs), last_tok, i

    def _scan_all_type_refs(self) -> None:
        for site in self.type_ref_sites:
            if site.in_test_scope:
                continue
            toks = self.tokens[site.file_path]
            self_key = site.self_type_ref.resolved_target_key if site.self_type_ref else None
            self._scan_type_slice(
                toks,
                site.start,
                site.end,
                site.mod_id,
                site.file_path,
                site.enclosing_key,
                site.generic_params,
                False,
                self_key,
            )

    def _scan_type_slice(
        self,
        tokens: list[Token],
        start: int,
        end: int,
        mod_id: str,
        rel: str,
        enclosing_key: str,
        generic_params: frozenset[str],
        in_test_scope: bool,
        self_type_key: str | None,
        fn_local_imports: dict[str, tuple[str, str, str]] | None = None,
    ) -> None:
        if in_test_scope:
            return
        mod_node = self.graph.modules[rel]
        scope = self.mod_scopes[mod_id]
        i = start
        while i < end:
            tok = tokens[i]
            t = tok.text
            if t == "#":
                res = parse_attr_span(tokens, i, end)
                i = res[0] if res is not None else (i + 1)
                continue
            if tok.kind in ("STRING", "CHAR", "NUMBER", "LIFETIME"):
                i += 1
                continue
            if t == "::" or (
                tok.kind == "IDENT"
                and (t not in _RUST_KEYWORDS or t in ("crate", "self", "super"))
                and t not in _RUST_PRIMITIVES
            ):
                # Skip associated type binding label `Item = Foo` (ident followed by single `=`)
                if tok.kind == "IDENT" and i + 1 < end and tokens[i + 1].text == "=":
                    i += 2
                    continue
                leading, segs, last_tok, next_i = self._read_path(tokens, i, end)
                if segs:
                    if len(segs) >= 2:
                        self._record_external_crate(rel, mod_node, scope, segs[0], tok.line)
                    if not (len(segs) == 1 and (segs[0] in generic_params or segs[0] in _RUST_KEYWORDS)):
                        hit = self._resolve_path(mod_id, segs, leading, want="type", fn_local_imports=fn_local_imports)
                        if (
                            hit is not None
                            and hit[0] == "sym"
                            and hit[1] != enclosing_key
                            and hit[1] not in self.test_scope_keys
                        ):
                            dst_key = hit[1]
                            self.data.relationships.add(
                                RelRec(
                                    kind="uses",
                                    src_key=enclosing_key,
                                    dst_key=dst_key,
                                    site_path=rel,
                                    site_line=last_tok.line,
                                    site_col=last_tok.col,
                                )
                            )
                            self.data.occurrences.add(
                                OccRec(
                                    key=dst_key,
                                    path=rel,
                                    start_line=last_tok.line,
                                    start_col=last_tok.col,
                                    end_line=last_tok.end_line,
                                    end_col=last_tok.end_col,
                                    role="reference",
                                    enclosing_key=enclosing_key,
                                )
                            )
                    i = next_i
                    continue
            i += 1

    # ------------------------------------------------------------------
    # Function / Method Body Scanning
    # ------------------------------------------------------------------

    def _scan_all_fn_bodies(self) -> None:
        for fn in self.fn_infos:
            self._scan_fn(fn)

    def _scan_fn(self, fn: _FnInfo) -> None:
        toks = self.tokens[fn.file_path]
        self_type_key: str | None = None
        if fn.impl_info is not None:
            self_type_key = fn.impl_info.resolved_target_key
        elif fn.trait_key is not None:
            self_type_key = fn.trait_key

        local_types: dict[str, str] = {}
        local_vars: set[str] = set()

        # 1. Scan signature parameter types & collect parameter types into local_types
        if fn.params_start is not None and fn.params_end is not None:
            for ps, pe in split_top_level(toks, fn.params_start, fn.params_end, ","):
                pstart = self._skip_attrs_and_vis(toks, ps, pe)
                colon = self._find_top_level(toks, pstart, pe, ":")
                if colon is not None:
                    # Extract parameter variable name before `:`
                    var_tok = toks[colon - 1] if colon > pstart else None
                    if var_tok is not None and var_tok.kind == "IDENT":
                        vname = strip_raw(var_tok.text)
                        if vname not in ("self", "_"):
                            local_vars.add(vname)
                            tk = self._resolve_peeled_type(toks, colon + 1, pe, fn.mod_id, self_type_key, None)
                            if tk is not None:
                                local_types[vname] = tk
                    if not fn.in_test_scope and colon + 1 < pe:
                        self._scan_type_slice(
                            toks,
                            colon + 1,
                            pe,
                            fn.mod_id,
                            fn.file_path,
                            fn.sym_key,
                            fn.generic_params,
                            False,
                            self_type_key,
                        )

        # 2. Scan return type and where clause (production only)
        if not fn.in_test_scope:
            if fn.ret_start is not None and fn.ret_end is not None and fn.ret_start < fn.ret_end:
                self._scan_type_slice(
                    toks,
                    fn.ret_start,
                    fn.ret_end,
                    fn.mod_id,
                    fn.file_path,
                    fn.sym_key,
                    fn.generic_params,
                    False,
                    self_type_key,
                )
            if fn.where_start is not None and fn.where_end is not None and fn.where_start < fn.where_end:
                for ws, we in split_top_level(toks, fn.where_start, fn.where_end, ","):
                    colon = self._find_top_level(toks, ws, we, ":")
                    if colon is not None and colon + 1 < we:
                        self._scan_type_slice(
                            toks,
                            colon + 1,
                            we,
                            fn.mod_id,
                            fn.file_path,
                            fn.sym_key,
                            fn.generic_params,
                            False,
                            self_type_key,
                        )

        if fn.body_lbrace is None or fn.body_rbrace is None:
            return

        self._scan_body(
            fn=fn,
            tokens=toks,
            start=fn.body_lbrace + 1,
            end=fn.body_rbrace,
            self_type_key=self_type_key,
            local_types=local_types,
            local_vars=local_vars,
        )

    def _resolve_peeled_type(
        self,
        tokens: list[Token],
        start: int,
        end: int,
        mod_id: str,
        self_type_key: str | None,
        fn_local_imports: dict[str, tuple[str, str, str]] | None,
    ) -> str | None:
        leading, segs = _peel_wrapper_type(tokens, start, end)
        if not segs:
            return None
        if segs == ("Self",):
            return self_type_key
        hit = self._resolve_path(mod_id, segs, leading, want="type", fn_local_imports=fn_local_imports)
        if hit is not None and hit[0] == "sym":
            return hit[1]
        return None

    def _infer_rhs_type(
        self,
        tokens: list[Token],
        rhs_start: int,
        end: int,
        mod_id: str,
        self_type_key: str | None,
        fn_local_imports: dict[str, tuple[str, str, str]] | None,
    ) -> str | None:
        """Infer a simple receiver type from `= Foo::new(...)`, `= Foo { ... }`, or `= Box::new(Foo::new(...))`."""
        i = rhs_start
        while i < end and tokens[i].text in ("&", "mut", "("):
            i += 1
        if i >= end:
            return None
        if tokens[i].text != "::" and tokens[i].kind != "IDENT":
            return None
        leading, segs, _last, after = self._read_path(tokens, i, end, allow_turbofish=True)
        if not segs:
            return None

        # Unwrap single-arg wrapper constructors: Box::new(...), Arc::new(...), Rc::new(...), Some(...), Ok(...)
        if (
            after < end
            and tokens[after].text == "("
            and (
                (len(segs) == 2 and segs[0] in ("Box", "Arc", "Rc", "Mutex", "RwLock", "RefCell") and segs[1] == "new")
                or (len(segs) == 1 and segs[0] in ("Some", "Ok"))
            )
        ):
            close = find_matching(tokens, after, "(", ")", end)
            if close is not None:
                return self._infer_rhs_type(tokens, after + 1, close, mod_id, self_type_key, fn_local_imports)

        # Case 1: `Type::method(...)` or `mod::Type::method(...)`
        if len(segs) >= 2 and after < end and tokens[after].text == "(":
            type_segs = segs[:-1]
            if type_segs == ("Self",):
                return self_type_key
            hit = self._resolve_path(mod_id, type_segs, leading, want="type", fn_local_imports=fn_local_imports)
            if hit is not None and hit[0] == "sym":
                sym = self.data.symbols.get(hit[1])
                if sym is not None and sym.kind in ("struct", "enum", "union", "type_alias"):
                    return hit[1]

        # Case 2: `Type { ... }` struct literal
        if after < end and tokens[after].text == "{":
            if segs == ("Self",):
                return self_type_key
            hit = self._resolve_path(mod_id, segs, leading, want="type", fn_local_imports=fn_local_imports)
            if hit is not None and hit[0] == "sym":
                sym = self.data.symbols.get(hit[1])
                if sym is not None and sym.kind in ("struct", "enum", "union", "type_alias"):
                    return hit[1]

        return None

    def _emit_call(self, fn: _FnInfo, dst_key: str, tok: Token) -> None:
        if dst_key == fn.sym_key:
            return
        if fn.in_test_scope:
            self.test_raw_callees.setdefault(fn.sym_key, set()).add(dst_key)
            return
        if dst_key in self.test_scope_keys:
            return
        self.data.relationships.add(
            RelRec(
                kind="calls",
                src_key=fn.sym_key,
                dst_key=dst_key,
                site_path=fn.file_path,
                site_line=tok.line,
                site_col=tok.col,
            )
        )
        self.data.occurrences.add(
            OccRec(
                key=dst_key,
                path=fn.file_path,
                start_line=tok.line,
                start_col=tok.col,
                end_line=tok.end_line,
                end_col=tok.end_col,
                role="reference",
                enclosing_key=fn.sym_key,
            )
        )

    def _emit_use(self, fn: _FnInfo, dst_key: str, tok: Token) -> None:
        if fn.in_test_scope or dst_key == fn.sym_key or dst_key in self.test_scope_keys:
            return
        self.data.relationships.add(
            RelRec(
                kind="uses",
                src_key=fn.sym_key,
                dst_key=dst_key,
                site_path=fn.file_path,
                site_line=tok.line,
                site_col=tok.col,
            )
        )
        self.data.occurrences.add(
            OccRec(
                key=dst_key,
                path=fn.file_path,
                start_line=tok.line,
                start_col=tok.col,
                end_line=tok.end_line,
                end_col=tok.end_col,
                role="reference",
                enclosing_key=fn.sym_key,
            )
        )

    def _scan_body(
        self,
        *,
        fn: _FnInfo,
        tokens: list[Token],
        start: int,
        end: int,
        self_type_key: str | None,
        local_types: dict[str, str],
        local_vars: set[str],
    ) -> None:
        rel = fn.file_path
        mod_id = fn.mod_id
        mod_node = self.graph.modules[rel]
        scope = self.mod_scopes[mod_id]
        fn_local_imports: dict[str, tuple[str, str, str]] = {}

        i = start
        while i < end:
            tok = tokens[i]
            t = tok.text

            # Never scan inside #[...] or #![...] attributes
            if t == "#":
                res = parse_attr_span(tokens, i, end)
                i = res[0] if res is not None else (i + 1)
                continue

            if tok.kind in ("STRING", "CHAR", "NUMBER", "LIFETIME"):
                i += 1
                continue

            # Skip local `macro_rules! name { ... }` template body
            if (
                tok.kind == "IDENT"
                and t == "macro_rules"
                and i + 1 < end
                and tokens[i + 1].text == "!"
            ):
                k = i + 2
                if k < end and tokens[k].kind == "IDENT":
                    k += 1
                if k < end and tokens[k].text in ("{", "(", "["):
                    oc = tokens[k].text
                    cc = "}" if oc == "{" else (")" if oc == "(" else "]")
                    close = find_matching(tokens, k, oc, cc, end)
                    i = (close + 1) if close is not None else (k + 1)
                    continue
                i = k
                continue

            # Function-local `use ...;`
            if tok.kind == "IDENT" and t == "use":
                semi = self._find_top_level(tokens, i + 1, end, ";")
                use_end = semi if semi is not None else end
                local_entries: list[_UseEntry] = []
                _parse_use_tree(
                    tokens,
                    i + 1,
                    use_end,
                    (),
                    False,
                    False,
                    fn.in_test_scope,
                    mod_id,
                    rel,
                    tok.line,
                    tok.col,
                    local_entries,
                )
                for u in local_entries:
                    if not fn.in_test_scope and u.segments:
                        self._record_external_crate(rel, mod_node, scope, u.segments[0], u.line)
                    if u.is_glob:
                        hit = self._resolve_path(mod_id, u.segments, u.leading_colon, want="mod")
                        if hit is not None and hit[0] == "mod":
                            src_sc = self.mod_scopes.get(hit[1])
                            if src_sc is not None:
                                same_c = src_sc.crate_root == scope.crate_root
                                for nm, (sk, is_p, df) in src_sc.items.items():
                                    if is_p or same_c:
                                        fn_local_imports.setdefault(nm, ("sym", sk, df))
                                for nm, (sk, is_p, df) in src_sc.macros.items():
                                    if is_p or same_c:
                                        fn_local_imports.setdefault(nm, ("sym", sk, df))
                        elif hit is not None and hit[0] == "sym" and hit[1] in self.enum_variants:
                            esym = self.data.symbols.get(hit[1])
                            df = esym.path if esym else rel
                            for vn, vk in self.enum_variants[hit[1]].items():
                                fn_local_imports.setdefault(vn, ("sym", vk, df))
                    else:
                        hit = self._resolve_path(mod_id, u.segments, u.leading_colon, want="any")
                        if hit is not None:
                            lname = u.alias if u.alias is not None else u.segments[-1]
                            if lname != "_":
                                fn_local_imports[lname] = hit
                            if not fn.in_test_scope and hit[2] in self.data.paths and hit[2] != rel:
                                is_test_target = (
                                    (hit[0] == "sym" and hit[1] in self.test_scope_keys)
                                    or (
                                        hit[0] == "mod"
                                        and hit[1] in self.mod_scopes
                                        and self.mod_scopes[hit[1]].is_test_scope
                                    )
                                )
                                if not is_test_target:
                                    self.data.relationships.add(
                                        RelRec(
                                            kind="includes",
                                            src_path=rel,
                                            dst_path=hit[2],
                                            site_path=rel,
                                            site_line=u.line,
                                            site_col=u.col,
                                        )
                                    )
                i = (semi + 1) if semi is not None else end
                continue

            # Track `let [mut] var [: Type] [= expr]` for local variable types and shadowing
            if tok.kind == "IDENT" and t == "let":
                k = i + 1
                if k < end and tokens[k].kind == "IDENT" and tokens[k].text == "mut":
                    k += 1
                if k < end and tokens[k].kind == "IDENT":
                    vname = strip_raw(tokens[k].text)
                    if vname != "_":
                        local_vars.add(vname)
                        after_var = k + 1
                        if after_var < end and tokens[after_var].text == ":":
                            eq_or_semi = after_var + 1
                            while eq_or_semi < end and tokens[eq_or_semi].text not in ("=", ";"):
                                tt = tokens[eq_or_semi].text
                                if tt in ("(", "[", "{", "<"):
                                    cc = ")" if tt == "(" else ("]" if tt == "[" else ("}" if tt == "{" else ">"))
                                    close = find_matching(tokens, eq_or_semi, tt, cc, end)
                                    eq_or_semi = (close + 1) if close is not None else (eq_or_semi + 1)
                                else:
                                    eq_or_semi += 1
                            tk = self._resolve_peeled_type(
                                tokens, after_var + 1, eq_or_semi, mod_id, self_type_key, fn_local_imports
                            )
                            if tk is not None:
                                local_types[vname] = tk
                            i = after_var + 1
                            continue
                        if after_var < end and tokens[after_var].text == "=":
                            tk = self._infer_rhs_type(
                                tokens, after_var + 1, end, mod_id, self_type_key, fn_local_imports
                            )
                            if tk is not None:
                                local_types[vname] = tk
                            i = after_var + 1
                            continue
                i += 1
                continue

            # Track `for var in ...` loop binding for shadowing
            if tok.kind == "IDENT" and t == "for":
                if i + 1 < end and tokens[i + 1].kind == "IDENT":
                    vname = strip_raw(tokens[i + 1].text)
                    if vname != "_":
                        local_vars.add(vname)
                i += 1
                continue

            # Method call: `recv.method[::<...>](...)`
            if t == "." and i + 1 < end and tokens[i + 1].kind == "IDENT":
                m_tok = tokens[i + 1]
                m_name = strip_raw(m_tok.text)
                after_m = i + 2
                if after_m + 1 < end and tokens[after_m].text == "::" and tokens[after_m + 1].text == "<":
                    close = find_matching(tokens, after_m + 1, "<", ">", end)
                    if close is not None:
                        if not fn.in_test_scope:
                            self._scan_type_slice(
                                tokens,
                                after_m + 2,
                                close,
                                mod_id,
                                rel,
                                fn.sym_key,
                                fn.generic_params,
                                False,
                                self_type_key,
                                fn_local_imports,
                            )
                        after_m = close + 1
                if (
                    after_m < end
                    and tokens[after_m].text == "("
                    and i > start
                    and tokens[i - 1].kind == "IDENT"
                ):
                    recv_name = strip_raw(tokens[i - 1].text)
                    recv_type = self_type_key if recv_name == "self" else local_types.get(recv_name)
                    if recv_type is not None:
                        dst_key = self._resolve_member_on_type(recv_type, m_name)
                        if dst_key is not None:
                            self._emit_call(fn, dst_key, m_tok)
                i = after_m
                continue

            # Standalone path: `[::] seg (:: seg)*`
            is_path_start = False
            if t == "::" and i + 1 < end and tokens[i + 1].kind == "IDENT":
                if i == start or tokens[i - 1].kind != "IDENT":
                    is_path_start = True
            elif (
                tok.kind == "IDENT"
                and (t not in _RUST_KEYWORDS or t in ("crate", "self", "super", "Self"))
                and t not in _RUST_PRIMITIVES
                and (i == start or tokens[i - 1].text != ".")
            ):
                is_path_start = True

            if not is_path_start:
                i += 1
                continue

            # Parse path + optional turbofish spans
            leading, segs, last_tok, next_i, turbo_spans = self._read_body_path(tokens, i, end)
            if not segs:
                i += 1
                continue

            # Scan any turbofish type args `::<MyType>`
            if not fn.in_test_scope:
                for ts, te in turbo_spans:
                    self._scan_type_slice(
                        tokens,
                        ts,
                        te,
                        mod_id,
                        rel,
                        fn.sym_key,
                        fn.generic_params,
                        False,
                        self_type_key,
                        fn_local_imports,
                    )

            # External crate detection on qualified paths `<ident>::...`
            if not fn.in_test_scope and len(segs) >= 2:
                self._record_external_crate(rel, mod_node, scope, segs[0], tok.line)

            # 1. Macro invocation: `path!(...)` / `path![...]` / `path!{...}`
            if (
                next_i + 1 < end
                and tokens[next_i].text == "!"
                and tokens[next_i + 1].text in ("(", "[", "{")
            ):
                hit = self._resolve_path(mod_id, segs, leading, want="macro", fn_local_imports=fn_local_imports)
                if hit is not None and hit[0] == "sym":
                    self._emit_call(fn, hit[1], last_tok)
                # Advance to opening delimiter so calls inside macro arguments (e.g. assert_eq!(f(), 1)) are scanned
                i = next_i + 1
                continue

            # 2. Direct / associated function call: `path(...)`
            if next_i < end and tokens[next_i].text == "(":
                dst_key: str | None = None
                if segs[0] == "Self" and len(segs) == 2 and self_type_key is not None:
                    dst_key = self._resolve_member_on_type(self_type_key, segs[1])
                elif not (len(segs) == 1 and segs[0] in local_vars):
                    hit = self._resolve_path(mod_id, segs, leading, want="value", fn_local_imports=fn_local_imports)
                    if hit is not None and hit[0] == "sym":
                        dst_key = hit[1]
                if dst_key is not None:
                    self._emit_call(fn, dst_key, last_tok)
                i = next_i
                continue

            # 3. Non-call reference (type, enum variant, const/static, function value)
            if not fn.in_test_scope:
                # Skip single-ident struct field labels `field: expr`, local vars, keywords, generics
                single_label = len(segs) == 1 and next_i < end and tokens[next_i].text == ":"
                single_shadow = len(segs) == 1 and (
                    segs[0] in local_vars
                    or segs[0] in fn.generic_params
                    or segs[0] in _RUST_KEYWORDS
                )
                if not single_label and not single_shadow:
                    if segs[0] == "Self" and len(segs) == 2 and self_type_key is not None:
                        mk = self._resolve_member_on_type(self_type_key, segs[1])
                        if mk is not None:
                            self._emit_use(fn, mk, last_tok)
                    elif segs[0] != "Self":
                        hit = self._resolve_path(mod_id, segs, leading, want="any", fn_local_imports=fn_local_imports)
                        if hit is not None and hit[0] == "sym":
                            self._emit_use(fn, hit[1], last_tok)

            i = next_i

    def _read_body_path(
        self,
        tokens: list[Token],
        idx: int,
        end: int,
    ) -> tuple[bool, tuple[str, ...], Token, int, list[tuple[int, int]]]:
        """Read a path inside a function body, collecting any `::<...>` turbofish spans."""
        i = idx
        leading = False
        turbo_spans: list[tuple[int, int]] = []
        if i < end and tokens[i].text == "::":
            leading = True
            i += 1
        segs: list[str] = []
        last_tok = tokens[idx]
        if i >= end or tokens[i].kind != "IDENT":
            return leading, (), last_tok, idx + 1, turbo_spans

        segs.append(strip_raw(tokens[i].text))
        last_tok = tokens[i]
        i += 1

        while i < end:
            if tokens[i].text == "::":
                if i + 1 < end and tokens[i + 1].kind == "IDENT":
                    segs.append(strip_raw(tokens[i + 1].text))
                    last_tok = tokens[i + 1]
                    i += 2
                    continue
                if i + 1 < end and tokens[i + 1].text == "<":
                    close = find_matching(tokens, i + 1, "<", ">", end)
                    if close is not None:
                        turbo_spans.append((i + 2, close))
                        i = close + 1
                        continue
            break
        return leading, tuple(segs), last_tok, i, turbo_spans

    # ------------------------------------------------------------------
    # Facts & Pass 3 Statements
    # ------------------------------------------------------------------

    def _collect_prod_callees(self, fn_key: str) -> list[str]:
        """Collect resolved production symbol keys called directly or via test-scope helpers."""
        prod: set[str] = set()
        visited_tests: set[str] = {fn_key}
        stack = [fn_key]
        while stack:
            cur = stack.pop()
            for dst in self.test_raw_callees.get(cur, ()):
                if dst not in self.test_scope_keys:
                    prod.add(dst)
                elif dst not in visited_tests:
                    visited_tests.add(dst)
                    stack.append(dst)
        return sorted(prod)

    def _emit_test_case_facts(self) -> None:
        for fn in self.fn_infos:
            if not fn.is_test_fn or not fn.test_case_name:
                continue
            callees = self._collect_prod_callees(fn.sym_key)
            payload = {
                "name": fn.test_case_name,
                "end_line": fn.end_line,
                "macro": fn.test_macro or "test",
                "tags": fn.test_tags,
                "callees": callees,
            }
            self.data.facts.append(
                FactRec(
                    kind="test_case",
                    value=json.dumps(payload),
                    path=fn.file_path,
                    line=fn.start_line,
                    symbol_key=fn.sym_key,
                    source=name,
                )
            )

    def _emit_external_use_facts(self) -> None:
        for (rel, crate_name), first_line in sorted(self.external_uses.items()):
            self.data.facts.append(
                FactRec(
                    kind="external_use",
                    value=crate_name,
                    path=rel,
                    line=first_line,
                    source=name,
                )
            )

    def _extract_all_statements(self) -> None:
        for fn in self.fn_infos:
            if fn.in_test_scope:
                continue
            if fn.body_lbrace is None or fn.body_rbrace is None:
                continue
            toks = self.tokens[fn.file_path]
            lines = self.lines[fn.file_path]
            stmts = extract_statements(toks, fn.body_lbrace, fn.body_rbrace, lines)
            if stmts:
                self.data.statements[(fn.file_path, fn.sym_key)] = stmts


def run(repo, cfg, files, log) -> IndexData:
    """Index Rust source files in `repo` and return an IndexData instance."""
    rs_files = sorted(files)
    log(f"indexer: {name} ({len(rs_files)} Rust files)")
    return _RustIndexer(repo, rs_files, log).run()
