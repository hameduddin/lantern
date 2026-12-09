"""Deterministic precomputations for lantern generate.

Produces structured, evidence-backed inputs so stateless LLM queries never need to
explore the repository:
  - scc_layers: SCC-collapsed topological layer draft with inter-band edges and breaks.
  - concept_dossier: multi-signal cluster dossier (Louvain, run paths, build targets, docs).
  - preslice_functions: gap-free section tiling for long C/C++ and Python functions.
  - extract_glossary_candidates: recurring domain terms and math/doc symbols with evidence.
"""

import ast
import json
import math
import os
import re
import sqlite3
from collections import Counter

from lantern import comments
from lantern.check import FUNCTION_SECTIONS_OVER, code_lines
from lantern.config import resolve_config
from lantern.kinds import (
    FUNCTION_KINDS_SET as FUNC_KINDS,
    TYPE_NOTE_KINDS_SET,
    TYPE_SYMBOL_KINDS,
)
from lantern.prepare.util import IndexView, folder_of, is_function, settings, tokens
from lantern.fill import LIBS as DEFAULT_LIBS

DASH_MAP = {0x2014: "-", 0x2013: "-"}
INCLUDE_RE = re.compile(r'^\s*#\s*include\s*<([^>]+)>')
PY_IMPORT_RE = re.compile(r'^\s*(?:from\s+([A-Za-z_][A-Za-z0-9_]*)|import\s+([A-Za-z_][A-Za-z0-9_]*))')
BOLD_TERM_RE = re.compile(r'\*\*([A-Za-z][A-Za-z0-9 _\-/]{2,40})\*\*\s*(?::|-|is\b|are\b|refers\b)')
ACRONYM_RE = re.compile(r'\b([A-Z][A-Z0-9]{2,8})\b')
COMMON_ACRONYMS = {
    "TODO", "FIXME", "NOTE", "HACK", "XXX", "BUG", "WARN", "ERROR", "INFO", "DEBUG",
    "README", "LICENSE", "MIT", "BSD", "GPL", "APACHE", "SPDX", "HTTP", "HTTPS", "URL",
    "JSON", "HTML", "YAML", "TOML", "XML", "CSV", "UTF", "ASCII", "POSIX", "UNIX",
    "GNU", "LLVM", "GCC", "MSVC", "CMAKE", "CTEST", "NULL", "TRUE", "FALSE", "EOF",
    "API", "CLI", "GUI", "CPU", "GPU", "RAM", "ROM", "PID", "STD", "STL", "INT", "STR",
    "PASS", "FAIL", "SKIP", "ACCEPT", "REJECT", "CHANGES", "DRAFT", "DONE", "OPEN",
    "CLOSED", "WIP", "TBD", "SPEC", "PLAN", "LOG", "RFC", "ADR", "DIFF", "PATCH",
    "TEST", "TESTS", "MAIN", "NONE", "AUTO", "CONST", "VOID", "BOOL", "CHAR", "SIZE",
    "TYPE", "DATA", "FILE", "PATH", "LINE", "NAME", "LIST", "DICT", "CODE", "DOCS",
    "MUST", "SHALL", "SHOULD", "MAY", "NOT", "AND", "FOR", "WITH", "FROM", "THIS",
    "THAT", "HOST", "ORDER", "NICE", "CHECKSUMS", "MEASURE",
}
PROCESS_DOC_NAMES = {
    "changelog.md", "changes.md", "history.md", "log.md", "contributing.md",
    "code_of_conduct.md", "security.md", "authors.md", "notice.md", "license.md",
    "copying.md", "plan.md", "todo.md", "agents.md", "claude.md", "gemini.md",
    "copilot-instructions.md",
}
PROCESS_DOC_DIRS = {"agents", "prompts", "templates", "reviews", "changelogs", "records", "decisions", "adrs"}
GENERIC_CODE_TERMS = {
    "value", "values", "size", "data", "index", "count", "state", "result", "error",
    "errors", "config", "options", "option", "context", "manager", "helper", "helpers",
    "util", "utils", "impl", "detail", "details", "base", "test", "tests", "mock",
    "stub", "node", "item", "items", "entry", "entries", "info", "meta", "status",
    "type", "types", "kind", "mode", "flag", "flags", "view", "span", "buffer",
    "handle", "builder", "factory", "runner", "driver", "wrapper", "params", "param",
    "input", "inputs", "output", "outputs", "header", "source", "target", "common",
    "default", "defaults", "setup", "fixture", "case", "cases", "check", "checks",
    "report", "summary", "record", "records", "table", "map", "list", "set", "key",
}
PY_STDLIB_SKIP = {
    "os", "sys", "re", "json", "math", "time", "datetime", "pathlib", "typing", "collections",
    "itertools", "functools", "subprocess", "shutil", "tempfile", "unittest", "argparse",
    "logging", "io", "hashlib", "sqlite3", "ast", "copy", "dataclasses", "enum", "abc",
    "contextlib", "inspect", "threading", "multiprocessing", "concurrent", "urllib", "http",
    "socket", "struct", "glob", "fnmatch", "csv", "zipfile", "tarfile", "gzip", "zlib",
    "random", "statistics", "decimal", "fractions", "warnings", "traceback", "textwrap",
    "string", "codecs", "locale", "platform", "signal", "errno", "stat", "timeit",
}


def load_pkg(pkg_dir, rel):
    """Load a JSON or JSONL file from a prepare package (empty container if absent)."""
    p = os.path.join(pkg_dir, rel)
    if not os.path.exists(p):
        return [] if rel.endswith(".jsonl") else {}
    with open(p, encoding="utf-8") as f:
        if rel.endswith(".jsonl"):
            return [json.loads(line) for line in f if line.strip()]
        return json.load(f)


def clean_prose(text):
    """Normalize extracted text so it never trips check.py (no em/en dashes, no raw [[...]])."""
    if not text:
        return ""
    s = str(text).translate(DASH_MAP)
    s = s.replace("[[", "[ [").replace("]]", "] ]")
    return re.sub(r"\s+", " ", s).strip()


_LIMITATION_RE = re.compile(r"^\s*(?:TODO|FIXME|HACK|XXX|BUG|LIMITATION|WARNING|ASSUMES|CAVEAT)\b[:\s-]?", re.I)
_DIRECTIVE_NOISE_RE = re.compile(
    r"\b(?:NOLINT|NOLINTNEXTLINE|clang-format|clang-tidy|noqa|type:\s*ignore|pylint:|pragma:|noinspection)\b",
    re.I,
)
_CODE_PUNCT_RE = re.compile(r"(?:;\s*$|[{}]|==|!=|<=|>=|->|::|\+=|-=|\w+\s*=\s*[^=]|\b\w+\s*\([^)]*\)\s*;?\s*$)")
_CODE_START_RE = re.compile(
    r"^\s*(?:#\s*(?:include|define|ifdef|ifndef|endif|pragma)\b|"
    r"(?:if|for|while|switch|return|def|class|import|from|using|typedef|namespace|struct|template|"
    r"fn|pub|let|match|impl|enum|trait|mod|use|loop|unsafe|async|"
    r"func|var|package|interface|protocol|extension|guard|defer|actor|typealias|export|const|function|public|private|protected)\b)"
)
_DOXY_ARG_TAG_RE = re.compile(r"[@\\](?:param(?:\[(?:in|out|in,out)\])?|tparam|file|retval|throw|throws|exception|see|sa|ref|ingroup|defgroup|addtogroup|relates|fn|var|class|struct)\s+\S+", re.I)
_DOXY_BARE_TAG_RE = re.compile(r"[@\\](?:brief|details|return|returns|note|warning|deprecated|since|author|date|copyright|pre|post|invariant|par|code|endcode|p|c|a|b|e)\b", re.I)


def strip_comment_prefix(line, path=""):
    """Strip leading/trailing comment markers from a single comment line."""
    s = line.strip()
    for pre in ("///", "//!", "//", "/**", "/*!", "/*", "*/", "*", "#"):
        if s.startswith(pre):
            s = s[len(pre):].strip()
    if s.endswith("*/"):
        s = s[:-2].strip()
    return s


def is_limitation_comment(text, path=""):
    """True for TODO/FIXME/HACK/LIMITATION comment lines (kept for limitation evidence, excluded from role noise)."""
    body = strip_comment_prefix(text, path)
    return bool(body and _LIMITATION_RE.match(body))


def is_commented_code(text, path=""):
    """Heuristic for commented-out source lines (requires code punctuation or syntax markers, never bare prose)."""
    body = strip_comment_prefix(text, path)
    if not body or len(body) < 4:
        return False
    has_punct = bool(_CODE_PUNCT_RE.search(body))
    if not has_punct:
        return False
    if _CODE_START_RE.match(body):
        return True
    if body.endswith(";") or body.endswith("{") or body.endswith("}"):
        return True
    # Assignment or call-like code line with few plain prose words
    if "=" in body and not re.search(r"\b(?:is|are|was|were|the|that|this|with|from)\b", body, re.I):
        return True
    return False


def is_signal_comment_line(line, path=""):
    """True when a comment line carries substantive technical prose (not licence, directive, banner, TODO, or dead code)."""
    if (path and comments.is_directive(line, path)) or _DIRECTIVE_NOISE_RE.search(line):
        return False
    if comments.is_licence(line):
        return False
    body = strip_comment_prefix(line, path)
    if not body:
        return False
    if sum(1 for ch in body if ch.isalnum()) < 3:
        return False
    if is_limitation_comment(line, path):
        return False
    if is_commented_code(line, path):
        return False
    return True


def substantive_doc(text, symbol_name=""):
    """True when a doc string has >= 3 alphabetic words not drawn from Doxygen tags or the symbol's own name."""
    if not text:
        return False
    cleaned = _DOXY_ARG_TAG_RE.sub(" ", str(text))
    cleaned = _DOXY_BARE_TAG_RE.sub(" ", cleaned)
    cleaned = clean_prose(cleaned)
    if not cleaned:
        return False
    sym_tokens = set()
    if symbol_name:
        base = symbol_name.split("::")[-1].split(".")[-1]
        for w in re.findall(r"[A-Za-z]{2,}", _split_camel(base)):
            sym_tokens.add(w.lower())
    words = [w.lower() for w in re.findall(r"[A-Za-z]{2,}", cleaned)]
    novel = [w for w in words if w not in sym_tokens]
    return len(novel) >= 3


def trim_templates(text, max_len=64):
    """Trim overly long <...> C++ template parameter lists using balanced-bracket scanning."""
    if not text or len(text) <= max_len or "<" not in text:
        return text
    out = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "<" and not (i + 1 < n and text[i + 1] == "<"):
            # Scan balanced <...> while ignoring << / >> shift operators
            depth = 1
            j = i + 1
            while j < n and depth > 0:
                if text[j:j + 2] in ("<<", ">>", "<=", ">=", "->"):
                    j += 2
                    continue
                if text[j] == "<":
                    depth += 1
                elif text[j] == ">":
                    depth -= 1
                j += 1
            if depth == 0 and (j - i) > 16:
                out.append("<...>")
                i = j
                continue
        out.append(ch)
        i += 1
    res = "".join(out)
    return res if len(res) <= max_len + 16 else res[:max_len] + "..."


def _tarjan_scc(nodes, adj):
    """Deterministic Tarjan strongly connected components; returns list of sorted node lists."""
    index = {}
    low = {}
    on_stack = set()
    stack = []
    sccs = []
    counter = [0]

    for root in sorted(nodes):
        if root in index:
            continue
        call_stack = [(root, iter(sorted(adj.get(root, ()))))]
        index[root] = low[root] = counter[0]
        counter[0] += 1
        stack.append(root)
        on_stack.add(root)
        while call_stack:
            v, it = call_stack[-1]
            try:
                w = next(it)
            except StopIteration:
                call_stack.pop()
                if call_stack:
                    parent = call_stack[-1][0]
                    low[parent] = min(low[parent], low[v])
                if low[v] == index[v]:
                    comp = []
                    while True:
                        u = stack.pop()
                        on_stack.remove(u)
                        comp.append(u)
                        if u == v:
                            break
                    sccs.append(sorted(comp))
                continue
            if w not in index:
                index[w] = low[w] = counter[0]
                counter[0] += 1
                stack.append(w)
                on_stack.add(w)
                call_stack.append((w, iter(sorted(adj.get(w, ())))))
            elif w in on_stack:
                low[v] = min(low[v], index[w])
    sccs.sort(key=lambda c: (c[0], len(c)))
    return sccs


def _detect_externals(ix, cfg):
    """Detect external libraries included or imported by indexed files, with file evidence."""
    cfg_patterns = []
    if cfg and getattr(cfg, "libraries", None):
        for name, pat in sorted(cfg.libraries.items()):
            cfg_patterns.append((name, re.compile(pat)))
    compiled = list(cfg_patterns)
    for pat, name in DEFAULT_LIBS:
        compiled.append((name, re.compile(pat)))

    found_prefixes = {}  # lib_name -> set of include prefixes
    found_files = {}     # lib_name -> set of source paths
    other_cpp = Counter()
    other_py = Counter()
    indexed_stems = {os.path.splitext(os.path.basename(p))[0] for p in ix.file_by_path}
    indexed_roots = {p.split("/")[0] for p in ix.file_by_path if "/" in p}

    # Generic backend external_use facts (works for Rust and any future backend emitting them)
    fact_rows = []
    if hasattr(ix, "facts"):
        for ft in ix.facts("external_use"):
            p = ix.path(ft["file_id"]) if ft.get("file_id") is not None else None
            val = (ft.get("value") or "").strip()
            if p and val:
                fact_rows.append((p, val))
    elif getattr(ix, "db", None) is not None:
        try:
            for p, val in ix.db.execute(
                "SELECT f.path, ft.value FROM facts ft JOIN files f ON f.id=ft.file_id "
                "WHERE ft.commit_id=? AND ft.kind='external_use'",
                (ix.cid,),
            ):
                if p and (val or "").strip():
                    fact_rows.append((p, val.strip()))
        except sqlite3.OperationalError:
            pass
    for path, val in fact_rows:
        matched_name = next((name for name, rx in cfg_patterns if rx.search(val)), None)
        lib_name = matched_name or val
        found_prefixes.setdefault(lib_name, set()).add(val)
        found_files.setdefault(lib_name, set()).add(path)

    for path, frow in sorted(ix.file_by_path.items()):
        text = frow.get("text") or ""
        lang = frow.get("language") or ""
        for line in text.splitlines():
            if lang in ("cpp", "c", "cuda"):
                m = INCLUDE_RE.match(line)
                if not m:
                    continue
                inc = m.group(1).strip()
                # Skip if it looks like a project-owned header
                if any(p.endswith("/" + inc) or p == inc for p in ix.file_by_path):
                    continue
                matched = False
                for name, rx in compiled:
                    if rx.search(inc):
                        prefix = inc.split("/")[0] + "/" if "/" in inc else inc
                        found_prefixes.setdefault(name, set()).add(prefix)
                        found_files.setdefault(name, set()).add(path)
                        matched = True
                        break
                if not matched and "/" in inc:
                    root = inc.split("/")[0]
                    if root not in ("sys", "bits", "asm", "linux", "mach", "arpa", "netinet"):
                        other_cpp[root] += 1
            elif lang == "python":
                m = PY_IMPORT_RE.match(line)
                if not m:
                    continue
                mod = m.group(1) or m.group(2)
                if mod and mod not in PY_STDLIB_SKIP and mod not in indexed_stems and mod not in indexed_roots:
                    other_py[mod] += 1

    external = {}
    evidence = {}
    for name in sorted(found_prefixes):
        external[name] = sorted(found_prefixes[name])
        evidence[name] = sorted(found_files[name])[:10]
    for root, cnt in other_cpp.most_common(6):
        if cnt >= 2:
            title = root
            if title not in external:
                external[title] = [root + "/"]
                evidence[title] = [f"{cnt} include sites"]
    for mod, cnt in other_py.most_common(6):
        if cnt >= 2 and mod not in external:
            external[mod] = [mod]
            evidence[mod] = [f"{cnt} import sites"]
    return external, evidence


def scc_layers(pkg_dir, cfg=None, max_main_layers=9):
    """Build a deterministic SCC-collapsed topological layer draft from a prepare package.

    Returns a dict with:
      - rule: human-readable description of the layering algorithm
      - bands: ordered top (0, closest to entry points) to bottom (foundation)
      - side: side layers (tests)
      - external: detected outside libraries -> include prefixes
      - external_evidence: library -> sample files
      - sccs: non-trivial strongly connected components (cycles)
      - breaks: any upward dependencies between main bands (normally 0 before manual merges)
    """
    inv_rows = load_pkg(pkg_dir, "skeleton/inventory.json")
    inv = {r["path"]: r for r in inv_rows}
    ix = IndexView(os.path.join(pkg_dir, "index.sqlite"))
    try:
        external, ext_ev = _detect_externals(ix, cfg)
        paths = sorted(ix.file_by_path)
        side_tests = sorted(p for p in paths if (inv.get(p) or {}).get("class") == "test")
        side_gen = sorted(p for p in paths if (inv.get(p) or {}).get("class") == "generated")
        side_set = set(side_tests) | set(side_gen)
        main_files = sorted(p for p in paths if p not in side_set)
        main_set = set(main_files)

        eps = load_pkg(pkg_dir, "skeleton/entry_points.json")
        ep_files = {e.get("path") for e in eps if isinstance(e, dict) and e.get("path")}

        side = {}
        if side_tests:
            side["tests"] = {
                "id": "tests",
                "title": "Tests",
                "side": True,
                "members": side_tests,
                "rule": "inventory class == test",
            }
        if side_gen:
            side["generated"] = {
                "id": "generated",
                "title": "Generated code",
                "side": True,
                "members": side_gen,
                "rule": "inventory class == generated",
            }

        if not main_files:
            return {
                "rule": "No non-test, non-generated main files indexed; side layers only.",
                "bands": [],
                "side": side,
                "external": external,
                "external_evidence": ext_ev,
                "cycles": [],
                "breaks": [],
            }

        # Directed dependency graph matching check.py exactly:
        # includes via src_file_id -> dst_file_id, calls/uses via coalesce(site_file_id, sa.file_id) -> sb.file_id
        adj = {p: set() for p in main_files}
        edge_counts = {}
        dep_q = (
            "SELECT fa.path, fb.path FROM relationships r "
            "JOIN files fa ON fa.id = r.src_file_id "
            "JOIN files fb ON fb.id = r.dst_file_id "
            "WHERE r.kind = 'includes' AND r.commit_id=?1 "
            "UNION ALL "
            "SELECT fa.path, fb.path FROM relationships r "
            "JOIN symbols sa ON sa.id = r.src_symbol_id "
            "JOIN symbols sb ON sb.id = r.dst_symbol_id "
            "JOIN files fa ON fa.id = coalesce(r.site_file_id, sa.file_id) "
            "JOIN files fb ON fb.id = sb.file_id "
            "WHERE r.kind IN ('calls', 'uses') AND r.commit_id=?1"
        )
        for a, b in ix.db.execute(dep_q, (ix.cid,)):
            if a != b and a in main_set and b in main_set:
                adj[a].add(b)
                edge_counts[(a, b)] = edge_counts.get((a, b), 0) + 1

        # Move non-production auxiliary scripts (docs, benchmarks, verification, examples, tools)
        # that no production file depends on into a side layer so they do not displace L0.
        from lantern.prepare.util import DEFAULTS as PREP_DEFAULTS, is_auxiliary_path, settings as prep_settings
        ps = prep_settings(cfg) if cfg is not None else PREP_DEFAULTS
        aux_cands = {p for p in main_files if is_auxiliary_path(p, ps)}
        prod_files = [p for p in main_files if p not in aux_cands]
        if prod_files and aux_cands:
            prod_reach = set(prod_files)
            stack_r = list(prod_files)
            while stack_r:
                u = stack_r.pop()
                for v in adj.get(u, ()):
                    if v not in prod_reach:
                        prod_reach.add(v)
                        stack_r.append(v)
            side_aux = sorted(p for p in aux_cands if p not in prod_reach)
            if side_aux:
                side["auxiliary"] = {
                    "id": "auxiliary",
                    "title": "Tools, Benchmarks, and Scripts",
                    "side": True,
                    "members": side_aux,
                    "rule": "auxiliary non-production path with no incoming production dependencies",
                }
                side_aux_set = set(side_aux)
                main_files = [p for p in main_files if p not in side_aux_set]
                main_set = set(main_files)
                adj = {p: {v for v in adj[p] if v in main_set} for p in main_files}
                edge_counts = {(a, b): c for (a, b), c in edge_counts.items() if a in main_set and b in main_set}

        sccs = _tarjan_scc(main_files, adj)
        comp_of = {p: i for i, comp in enumerate(sccs) for p in comp}
        dag = {i: set() for i in range(len(sccs))}
        undir = {i: set() for i in range(len(sccs))}
        for a in main_files:
            ca = comp_of[a]
            for b in adj[a]:
                cb = comp_of[b]
                if ca != cb:
                    dag[ca].add(cb)
                    undir[ca].add(cb)
                    undir[cb].add(ca)

        # Longest path from sinks (nodes with out-degree 0 are depth 0 = foundation)
        memo = {}

        def depth_from_bottom(c):
            if c in memo:
                return memo[c]
            kids = dag[c]
            d = 0 if not kids else 1 + max(depth_from_bottom(k) for k in sorted(kids))
            memo[c] = d
            return d

        for c in range(len(sccs)):
            depth_from_bottom(c)

        global_max_d = max(memo.values(), default=0)
        # Weakly connected components of the SCC DAG: top-align ONLY components containing entry points
        # so shallow standalone binaries sit at band 0, while standalone libraries and isolated files bottom-align.
        raw_level = {}
        seen_c = set()
        for c in range(len(sccs)):
            if c in seen_c:
                continue
            wcc = []
            stack = [c]
            seen_c.add(c)
            while stack:
                u = stack.pop()
                wcc.append(u)
                for v in undir[u]:
                    if v not in seen_c:
                        seen_c.add(v)
                        stack.append(v)
            has_ep = any(f in ep_files for u in wcc for f in sccs[u])
            anchor = max((memo[u] for u in wcc), default=0) if has_ep else global_max_d
            for u in wcc:
                raw_level[u] = anchor - memo[u]
        distinct = sorted(set(raw_level.values()))

        # Group files by exact topological level first, then greedily merge the smallest
        # adjacent pair until <= max_main_layers so dense middle tiers stay distinct
        level_groups = []
        for lv in distinct:
            files = []
            for c, comp in enumerate(sccs):
                if raw_level[c] == lv:
                    files.extend(comp)
            level_groups.append({"levels": [lv], "files": files})

        while len(level_groups) > max_main_layers:
            best_i = min(
                range(len(level_groups) - 1),
                key=lambda i: (len(level_groups[i]["files"]) + len(level_groups[i + 1]["files"]), i),
            )
            merged = {
                "levels": level_groups[best_i]["levels"] + level_groups[best_i + 1]["levels"],
                "files": level_groups[best_i]["files"] + level_groups[best_i + 1]["files"],
            }
            level_groups[best_i:best_i + 2] = [merged]

        band_files = {i: grp["files"] for i, grp in enumerate(level_groups)}
        band_depths = {i: set(grp["levels"]) for i, grp in enumerate(level_groups)}
        ordered_bands = sorted(band_files)
        dense = {old: i for i, old in enumerate(ordered_bands)}
        file_band = {}
        for old, files in band_files.items():
            bi = dense[old]
            for f in files:
                file_band[f] = bi

        # Inter-band edge counts and upward breaks
        inter = {}
        breaks = []
        for (a, b), cnt in sorted(edge_counts.items()):
            ba, bb = file_band[a], file_band[b]
            if ba != bb:
                inter[(ba, bb)] = inter.get((ba, bb), 0) + cnt
                if ba > bb:
                    breaks.append({"from": a, "from_band": ba, "to": b, "to_band": bb, "count": cnt})

        bands = []
        for old in ordered_bands:
            bi = dense[old]
            files = sorted(band_files[old])
            folders = Counter(folder_of(f) for f in files)
            modules = Counter((inv.get(f) or {}).get("module") or folder_of(f) for f in files)
            uses = {bb: c for (ba, bb), c in sorted(inter.items()) if ba == bi}
            used_by = {ba: c for (ba, bb), c in sorted(inter.items()) if bb == bi}
            band_sccs = [comp for comp in sccs if len(comp) > 1 and file_band[comp[0]] == bi]
            bands.append({
                "band": bi,
                "order": bi,
                "members": files,
                "file_count": len(files),
                "topological_levels": sorted(band_depths[old]),
                "folders": [k for k, _ in folders.most_common(6)],
                "modules": [k for k, _ in modules.most_common(6)],
                "has_entry_points": sorted(f for f in files if f in ep_files),
                "uses_bands": uses,
                "used_by_bands": used_by,
                "cycles": band_sccs,
            })

        return {
            "rule": ("Tarjan SCC collapse on main files (calls, includes, uses), longest path from bottom "
                     "with entry-point WCCs top-aligned at order 0 and non-entry WCCs bottom-aligned, "
                     f"compressed to at most {max_main_layers} bands; tests and generated code separated into side layers."),
            "bands": bands,
            "side": side,
            "external": external,
            "external_evidence": ext_ev,
            "cycles": [c for c in sccs if len(c) > 1],
            "breaks": breaks,
        }
    finally:
        ix.db.close()


def concept_dossier(pkg_dir, max_symbols_per_cluster=8, max_docs=25):
    """Combine Louvain clusters, run paths, build targets, centrality and docs into one compact dossier.

    Designed to be handed directly to the stateless concept_tree query without filesystem exploration.
    """
    manifest = load_pkg(pkg_dir, "MANIFEST.json")
    inv_rows = load_pkg(pkg_dir, "skeleton/inventory.json")
    inv = {r["path"]: r for r in inv_rows}
    cent_rows = load_pkg(pkg_dir, "evidence/centrality_files.json")
    rank_of = {r["path"]: r["rank"] for r in cent_rows}
    hubs_data = load_pkg(pkg_dir, "evidence/hubs.json")
    hub_paths = {h["path"] for h in (hubs_data.get("hubs") if isinstance(hubs_data, dict) else hubs_data or [])
                 if isinstance(h, dict) and h.get("path")}
    clusters_raw = load_pkg(pkg_dir, "evidence/clusters.json")
    eps = load_pkg(pkg_dir, "skeleton/entry_points.json")
    types_cross = load_pkg(pkg_dir, "skeleton/types_crossing.json")
    docs_list = load_pkg(pkg_dir, "docs/documents.json")
    sections = load_pkg(pkg_dir, "docs/sections.jsonl")
    mentions = load_pkg(pkg_dir, "docs/mentions.jsonl")
    decls_rows = load_pkg(pkg_dir, "skeleton/declarations.jsonl")
    stats = load_pkg(pkg_dir, "stats.json")

    decls_by_file = {}
    for d in decls_rows:
        if d.get("kind") in FUNC_KINDS | TYPE_NOTE_KINDS_SET:
            decls_by_file.setdefault(d["path"], []).append(d)

    # Map file -> document sections mentioning it (excluding process/review/agent docs)
    doc_refs_by_file = {}
    for m in mentions:
        if m.get("kind") == "path" and m.get("target") in inv and not _is_process_doc(m.get("doc") or ""):
            ref = f"{m.get('doc')}:{m.get('line')}"
            sec = m.get("section") or ""
            doc_refs_by_file.setdefault(m["target"], []).append((ref, sec))

    # Assign every indexed file to a candidate group (Louvain cluster, hubs, tests, or unclustered folder)
    assigned = {}
    groups = {}
    cluster_items = clusters_raw.get("clusters") if isinstance(clusters_raw, dict) else (clusters_raw or [])
    for idx, cl in enumerate(cluster_items):
        files = sorted(f for f in (cl.get("files") or []) if f in inv)
        if not files:
            continue
        gid = f"cluster-{idx}"
        groups[gid] = {
            "id": gid,
            "kind": "cluster",
            "files": files,
            "rule": f"Louvain cluster #{idx} from evidence/clusters.json",
        }
        for f in files:
            assigned[f] = gid

    # Remaining files: hubs, tests, isolated code
    rem_hubs = sorted(f for f in inv if f not in assigned and f in hub_paths)
    if rem_hubs:
        groups["hubs"] = {"id": "hubs", "kind": "hubs", "files": rem_hubs,
                          "rule": "utility hubs listed in evidence/hubs.json"}
        for f in rem_hubs:
            assigned[f] = "hubs"

    rem_tests = sorted(f for f in inv if f not in assigned and (inv[f].get("class") == "test"))
    if rem_tests:
        # Group tests by folder if there are many
        by_folder = {}
        for f in rem_tests:
            by_folder.setdefault(folder_of(f), []).append(f)
        if len(rem_tests) <= 15 or len(by_folder) <= 1:
            groups["tests"] = {"id": "tests", "kind": "tests", "files": rem_tests,
                               "rule": "inventory class == test"}
            for f in rem_tests:
                assigned[f] = "tests"
        else:
            for folder, fs in sorted(by_folder.items()):
                gid = "tests-" + re.sub(r"[^a-z0-9]+", "-", folder.lower()).strip("-")
                if gid in groups:
                    gid += f"-{len(groups)}"
                groups[gid] = {"id": gid, "kind": "tests", "files": sorted(fs),
                               "rule": f"inventory class == test in folder {folder}"}
                for f in fs:
                    assigned[f] = gid

    rem_other = sorted(f for f in inv if f not in assigned)
    if rem_other:
        code_langs = {"cpp", "c", "python", "typescript", "javascript", "rust", "go", "java", "swift"}
        cluster_gids = [gid for gid, g in groups.items() if g["kind"] == "cluster"]
        folder_clusters = {}
        for gid in cluster_gids:
            for cf in groups[gid]["files"]:
                fd = folder_of(cf)
                fc = folder_clusters.setdefault(fd, Counter())
                fc[gid] += 1
        still_other = []
        config_files = []
        for f in rem_other:
            fd = folder_of(f)
            best_gid = None
            if fd in folder_clusters:
                best_gid = min(folder_clusters[fd], key=lambda g: (-folder_clusters[fd][g], g))
            elif inv[f].get("language") not in code_langs and fd != "(root)":
                prefix = fd + "/"
                sub_counts = Counter()
                for gid in cluster_gids:
                    n = sum(1 for cf in groups[gid]["files"] if cf.startswith(prefix))
                    if n:
                        sub_counts[gid] = n
                if sub_counts:
                    best_gid = min(sub_counts, key=lambda g: (-sub_counts[g], g))
            if best_gid is not None:
                groups[best_gid]["files"].append(f)
                groups[best_gid]["files"].sort()
                assigned[f] = best_gid
            elif inv[f].get("language") not in code_langs:
                config_files.append(f)
            else:
                still_other.append(f)
        if config_files:
            gid = "config"
            while gid in groups:
                gid += "x"
            groups[gid] = {"id": gid, "kind": "folder", "files": sorted(config_files),
                           "rule": "build manifests and configuration files"}
            for f in config_files:
                assigned[f] = gid
        by_folder = {}
        for f in still_other:
            by_folder.setdefault(folder_of(f), []).append(f)
        for folder, fs in sorted(by_folder.items()):
            slug = re.sub(r"[^a-z0-9]+", "-", folder.lower()).strip("-") or "root"
            gid = f"folder-{slug}"
            while gid in groups:
                gid += "x"
            groups[gid] = {"id": gid, "kind": "folder", "files": sorted(fs),
                           "rule": f"isolated files in folder {folder} (not in a Louvain cluster)"}
            for f in fs:
                assigned[f] = gid

    # Cross-group edges from index.sqlite
    ix = IndexView(os.path.join(pkg_dir, "index.sqlite"))
    cross = {}
    try:
        for r in ix.rels:
            if r["kind"] not in ("calls", "includes", "uses"):
                continue
            if r["sf"] is None or r["df"] is None:
                continue
            pa, pb = ix.path(r["sf"]), ix.path(r["df"])
            ga, gb = assigned.get(pa), assigned.get(pb)
            if ga and gb and ga != gb:
                w = 1.0 if r["kind"] == "calls" else (0.5 if r["kind"] == "includes" else 0.25)
                cross[(ga, gb)] = cross.get((ga, gb), 0.0) + w
    finally:
        ix.db.close()

    ep_by_file = {}
    for e in eps or []:
        if isinstance(e, dict) and e.get("path"):
            ep_by_file.setdefault(e["path"], []).append(e.get("qualified_name") or e.get("name") or "main")

    # Build enriched cluster summaries
    dossier_groups = []
    for gid in sorted(groups, key=lambda k: (
            0 if groups[k]["kind"] == "cluster" else (1 if groups[k]["kind"] == "hubs" else (2 if groups[k]["kind"] == "folder" else 3)),
            min((rank_of.get(f, 999999) for f in groups[k]["files"]), default=999999),
            k)):
        g = groups[gid]
        files_sorted = sorted(g["files"], key=lambda f: (rank_of.get(f, 999999), f))
        file_summaries = []
        top_syms = []
        group_docs = Counter()
        group_eps = []
        folders = Counter()
        targets = Counter()
        for f in files_sorted:
            meta = inv.get(f) or {}
            folders[folder_of(f)] += 1
            for t in meta.get("targets") or []:
                targets[t] += 1
            if f in ep_by_file:
                group_eps.extend(f"{name}@{f}" for name in ep_by_file[f])
            lead = clean_prose(meta.get("leading_comment") or "")
            if len(lead) > 140:
                lead = lead[:137] + "..."
            file_summaries.append({
                "path": f,
                "lines": meta.get("lines") or 0,
                "language": meta.get("language") or "",
                "rank": rank_of.get(f),
                "leading_comment": lead,
            })
            for d in decls_by_file.get(f, [])[:4]:
                if len(top_syms) < max_symbols_per_cluster:
                    top_syms.append(f"{d.get('qualified_name') or d.get('name')} ({d.get('kind')}, {f})")
            for ref, sec in doc_refs_by_file.get(f, []):
                group_docs[sec or ref] += 1

        out_edges = [{"to": gb, "weight": round(w, 2)}
                     for (ga, gb), w in sorted(cross.items(), key=lambda kv: -kv[1]) if ga == gid][:6]
        in_edges = [{"from": ga, "weight": round(w, 2)}
                    for (ga, gb), w in sorted(cross.items(), key=lambda kv: -kv[1]) if gb == gid][:6]

        dossier_groups.append({
            "id": gid,
            "kind": g["kind"],
            "rule": g["rule"],
            "file_count": len(files_sorted),
            "folders": [k for k, _ in folders.most_common(5)],
            "build_targets": [k for k, _ in targets.most_common(5)],
            "entry_points": group_eps[:6],
            "top_symbols": top_syms,
            "files": file_summaries,
            "outgoing": out_edges,
            "incoming": in_edges,
            "doc_refs": [k for k, _ in group_docs.most_common(5)],
        })

    # Top doc headings for context (filter process docs before slicing)
    top_headings = []
    for s in sections:
        if isinstance(s, dict) and (s.get("level") or 9) <= 2 and not _is_process_doc(s.get("doc") or ""):
            top_headings.append({"doc": s.get("doc"), "title": clean_prose(s.get("title") or ""),
                                 "anchor": s.get("anchor"), "line": s.get("line")})
            if len(top_headings) >= max_docs:
                break

    crossing_sample = []
    for t in (types_cross if isinstance(types_cross, list) else [])[:15]:
        if isinstance(t, dict):
            crossing_sample.append({"type": t.get("type") or t.get("name"), "from": t.get("from"), "to": t.get("to")})

    tech_doc_paths = [
        d.get("path") for d in (docs_list if isinstance(docs_list, list) else [])
        if isinstance(d, dict) and d.get("path") and not _is_process_doc(d.get("path"))
    ][:20]

    return {
        "rule": "Multi-signal dossier joining Louvain clusters, utility hubs, test classification, centrality rank, "
                "cross-group weighted edges, entry points, build targets and document mentions.",
        "project": manifest.get("repo") or {},
        "stats": stats,
        "entry_points": eps[:20] if isinstance(eps, list) else [],
        "documents": tech_doc_paths,
        "doc_headings": top_headings,
        "types_crossing": crossing_sample,
        "groups": dossier_groups,
        "total_indexed_files": len(inv),
    }


def _py_func_statements(source, start_line, end_line):
    """Extract top-level statement spans [(a, b, kind)] inside a Python function via stdlib ast."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    target = None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.lineno == start_line or (start_line <= node.lineno <= end_line and
                                             (target is None or abs(node.lineno - start_line) < abs(target.lineno - start_line))):
                target = node
    if target is None:
        return []
    out = []
    for st in target.body:
        a = getattr(st, "lineno", None)
        b = getattr(st, "end_lineno", None) or a
        if a is None:
            continue
        if isinstance(st, (ast.For, ast.AsyncFor, ast.While)):
            k = "loop"
        elif isinstance(st, (ast.If, ast.Try, ast.Assert)):
            k = "check"
        elif isinstance(st, (ast.Return, ast.Raise, ast.Yield)):
            k = "return"
        else:
            k = "stmt"
        out.append((max(start_line, a), min(end_line, b), k))
    return sorted(out)


def _cpp_func_statements(con, cid, fid, start_line, end_line):
    """Extract outermost statement spans [(a, b, kind)] inside a C/C++ function from statements table."""
    rows = con.execute(
        "SELECT idx, parent_idx, kind, start_line, end_line FROM statements "
        "WHERE commit_id=? AND file_id=? AND start_line>=? AND end_line<=? "
        "ORDER BY start_line, -end_line",
        (cid, fid, start_line, end_line),
    ).fetchall()
    if not rows:
        return []
    # Keep outermost statements (not nested inside another non-compound statement in rows)
    by_idx = {r[0]: r for r in rows}
    out = []
    for sidx, pidx, kind, a, b in rows:
        if kind in ("compound",):
            continue
        cur = pidx
        nested = False
        while cur is not None and cur in by_idx:
            if by_idx[cur][2] not in ("compound",):
                nested = True
                break
            cur = by_idx[cur][1]
        if nested:
            continue
        if kind in ("for", "range_for", "while", "do", "loop"):
            sk = "loop"
        elif kind in ("if", "switch", "match", "try", "catch", "throw"):
            sk = "check"
        elif kind in ("return",):
            sk = "return"
        else:
            sk = "stmt"
        out.append((a, b, sk))
    # Deduplicate overlapping spans (keep outer)
    out.sort(key=lambda x: (x[0], -x[1]))
    clean = []
    for a, b, sk in out:
        if clean and a <= clean[-1][1]:
            continue
        clean.append((a, b, sk))
    return clean


def _tile_function(lines, path, a, b, stmts, max_sections=6, code_tag=""):
    """Deterministically partition lines [a, b] into 2..max_sections contiguous non-overlapping sections.

    Returns list of dicts: {lines: [sa, sb], kind, code_lines, evidence: [...]}.
    Guarantees strict tiling from a to b with zero gaps or overlaps.
    """
    line_kinds = comments.scan(lines, path)
    tag_rx = re.compile(r"\[" + re.escape(code_tag) + r"\s+([^\]]+)\]") if code_tag else None

    total_code = code_lines(lines, a, b, path, kinds=line_kinds)
    if total_code <= 1 or a >= b:
        return []

    # Candidate interior split lines (1-based line where a new section starts, strictly inside (a, b])
    scored = {}  # line -> (score, [reasons])

    def add_score(ln, pts, reason):
        if not (a < ln <= b):
            return
        cur_pts, reasons = scored.get(ln, (0, []))
        scored[ln] = (cur_pts + pts, reasons + [reason])

    # Score statement boundaries
    for idx, (sa, sb, sk) in enumerate(stmts):
        if sa <= a:
            continue
        # Pull section start up over immediately preceding comment lines (rule: comments belong to next region)
        start = sa
        comment_lines = []
        p = sa - 1
        while p > a and line_kinds[p - 1] == "comment":
            comment_lines.append(p)
            start = p
            p -= 1
        if start <= a:
            continue
        if comment_lines and any(is_signal_comment_line(lines[ln - 1], path) for ln in comment_lines):
            add_score(start, 4, f"comment_header@L{min(comment_lines)}")
        if start > a + 1 and line_kinds[start - 2] == "blank":
            add_score(start, 2, f"blank_gap@L{start - 1}")
        if sk == "loop":
            add_score(start, 3, f"loop@L{sa}-{sb}")
        elif sk == "check":
            add_score(start, 2, f"check@L{sa}-{sb}")
        elif sk == "return" and idx >= len(stmts) - 2:
            add_score(start, 2, f"return@L{sa}")
        else:
            add_score(start, 1, f"stmt@L{sa}")
        if tag_rx:
            for ln in range(start, min(sb, b) + 1):
                if tag_rx.search(lines[ln - 1]):
                    add_score(start, 3, f"math_tag@L{ln}")
                    break

    # Also score blank+comment transitions even without statement rows
    for ln in range(a + 2, b):
        if line_kinds[ln - 2] == "blank" and line_kinds[ln - 1] in ("comment", "code"):
            add_score(ln, 2, f"blank_transition@L{ln - 1}")

    # Target section count based on function size
    target_n = min(max_sections, max(2, (total_code + 14) // 15))
    min_sec_code = max(2, min(4, total_code // (target_n + 1)))

    # Greedily select highest-scoring split points keeping sections balanced
    chosen = []
    chosen_reasons = {}
    for ln, (pts, reasons) in sorted(scored.items(), key=lambda kv: (-kv[1][0], kv[0])):
        if len(chosen) >= target_n - 1:
            break
        # Check minimum code lines on both sides against existing splits
        bounds = sorted([a] + chosen + [ln, b + 1])
        ok = True
        for x, y in zip(bounds, bounds[1:]):
            if y - 1 < x or code_lines(lines, x, y - 1, path, kinds=line_kinds) < min_sec_code:
                ok = False
                break
        if ok:
            chosen.append(ln)
            chosen_reasons[ln] = reasons

    # Fallback: guarantee at least 1 split (2 sections) by midpoint of code lines
    if not chosen:
        code_pos = [ln for ln in range(a, b + 1) if code_lines(lines, ln, ln, path, kinds=line_kinds) > 0]
        if len(code_pos) >= 2:
            mid = code_pos[len(code_pos) // 2]
            if a < mid <= b:
                chosen = [mid]
                chosen_reasons[mid] = [f"code_midpoint@L{mid}"]
        elif b > a:
            mid = (a + b + 1) // 2
            chosen = [mid]
            chosen_reasons[mid] = [f"line_midpoint@L{mid}"]

    chosen.sort()
    edges = [a] + chosen + [b + 1]
    sections = []
    for idx, (sa, next_a) in enumerate(zip(edges, edges[1:])):
        sb = next_a - 1
        # Infer dominant kind for this section
        sec_stmts = [sk for x, y, sk in stmts if x >= sa and y <= sb]
        has_math = bool(tag_rx and any(tag_rx.search(lines[ln - 1]) for ln in range(sa, sb + 1)))
        if has_math:
            kind = "math"
        elif sec_stmts and all(sk == "loop" for sk in sec_stmts):
            kind = "loop"
        elif sec_stmts and all(sk == "check" for sk in sec_stmts):
            kind = "check"
        else:
            kind = "section"
        ev = list(chosen_reasons.get(sa, ["function_start@L" + str(a)]))
        if has_math:
            ev.append("contains_math_tag")
        sections.append({
            "lines": [sa, sb],
            "kind": kind,
            "code_lines": code_lines(lines, sa, sb, path),
            "evidence": ev,
        })
    return sections


def preslice_functions(index_path, repo, files=None, min_code_lines=FUNCTION_SECTIONS_OVER,
                       max_sections=6, cfg=None):
    """Deterministically pre-slice long defined functions into gap-free candidate section tiles.

    Supports both C/C++ (via index statements table) and Python (via stdlib ast).
    Every returned function satisfies check.py's partition, range and >= 2 section rules.
    """
    cfg = cfg or resolve_config(None, repo=repo)
    code_tag = (cfg.math.get("code_tag") or "") if cfg and isinstance(cfg.math, dict) else ""
    wanted = set(files) if files is not None else None

    con = sqlite3.connect(f"file:{index_path}?mode=ro", uri=True)
    try:
        row = con.execute("SELECT id FROM commits ORDER BY id DESC LIMIT 1").fetchone()
        if not row:
            return []
        cid = row[0]
        file_rows = con.execute(
            "SELECT id, path, language, text FROM files WHERE commit_id=? ORDER BY path",
            (cid,),
        ).fetchall()

        results = []
        for fid, path, lang, db_text in file_rows:
            if wanted is not None and path not in wanted:
                continue
            disk_path = os.path.join(repo, path)
            if os.path.isfile(disk_path):
                with open(disk_path, "rb") as f:
                    text = f.read().decode("utf-8", "replace")
            else:
                text = db_text or ""
            lines = text.split("\n")
            max_ln = len(lines) - (1 if lines and lines[-1] == "" else 0)

            sym_rows = con.execute(
                "SELECT qualified_name, name, kind, signature, start_line, end_line "
                "FROM symbols WHERE commit_id=? AND file_id=? AND is_defined=1 "
                "AND start_line IS NOT NULL AND end_line IS NOT NULL "
                "ORDER BY start_line, -end_line",
                (cid, fid),
            ).fetchall()

            # Skip nested functions inside an already-selected outer function range
            taken_ranges = []
            for qname, name, kind, sig, a, b in sym_rows:
                if kind not in FUNC_KINDS:
                    continue
                if a < 1 or b > max_ln or a >= b:
                    continue
                if any(ta <= a and b <= tb for ta, tb in taken_ranges):
                    continue
                cl = code_lines(lines, a, b, path)
                if cl <= min_code_lines:
                    continue
                stmts = _cpp_func_statements(con, cid, fid, a, b)
                if not stmts and lang == "python":
                    stmts = _py_func_statements(text, a, b)
                sections = _tile_function(lines, path, a, b, stmts, max_sections=max_sections, code_tag=code_tag)
                if len(sections) < 2:
                    continue
                taken_ranges.append((a, b))
                results.append({
                    "path": path,
                    "language": lang,
                    "symbol": qname,
                    "name": name,
                    "signature": sig or "",
                    "lines": [a, b],
                    "code_lines": cl,
                    "sections": sections,
                    "rule": f"defined function with {cl} code lines (> {min_code_lines}); tiled deterministically",
                })
        return results
    finally:
        con.close()


def _is_process_doc(rel):
    """True for hidden/tool directories, review logs, changelogs, and workflow templates."""
    if not rel:
        return True
    parts = [p.lower() for p in rel.replace("\\", "/").split("/") if p]
    if any(p.startswith(".") for p in parts):
        return True
    if parts[-1] in PROCESS_DOC_NAMES:
        return True
    if any(p in PROCESS_DOC_DIRS for p in parts[:-1]):
        return True
    return False


def _split_camel(name):
    """Split CamelCase identifier into space-separated words."""
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name)
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", s)
    return s.replace("_", " ").strip()


def extract_glossary_candidates(pkg_dir, index_path, limit=60):
    """Extract candidate domain terms from docs, math labels and code symbols with traceable evidence."""
    sections = load_pkg(pkg_dir, "docs/sections.jsonl")
    labels = load_pkg(pkg_dir, "docs/labels.jsonl")
    docs = load_pkg(pkg_dir, "docs/documents.json")
    inv_rows = load_pkg(pkg_dir, "skeleton/inventory.json")
    test_paths = {r["path"] for r in inv_rows if (r.get("class") or "code") == "test"}
    manifest = load_pkg(pkg_dir, "MANIFEST.json")
    repo_meta = manifest.get("repo") or {}
    repo = repo_meta.get("path") or repo_meta.get("root") or ""

    scores = Counter()
    evidence = {}

    def record(term, weight, ev):
        t = clean_prose(term).strip(".,;:()[]{}\"'`")
        if len(t) < 2 or len(t) > 45:
            return
        if t.upper() in COMMON_ACRONYMS:
            return
        if t.lower() in GENERIC_CODE_TERMS:
            return
        key = t.lower()
        scores[key] += weight
        cur = evidence.setdefault(key, {"term": t, "sources": []})
        if len(cur["sources"]) < 5 and ev not in cur["sources"]:
            cur["sources"].append(ev)

    # 1. Explicit bold definitions and acronyms in technical/architecture docs (skip process/log/dot docs)
    tech_docs = [
        d for d in (docs if isinstance(docs, list) else [])
        if isinstance(d, dict) and d.get("path") and not _is_process_doc(d["path"])
    ]
    # Prefer root README and shallower architecture/design docs over deep subdirectory READMEs
    tech_docs.sort(key=lambda d: (
        0 if "/" not in d["path"] and d["path"].upper().startswith("README") else 1,
        d["path"].count("/"),
        d["path"],
    ))
    for d in tech_docs[:40]:
        rel = d["path"]
        if not repo:
            continue
        full = os.path.join(repo, rel)
        if not os.path.isfile(full):
            continue
        doc_acr_hits = Counter()
        try:
            with open(full, encoding="utf-8", errors="replace") as f:
                for ln, line in enumerate(f, 1):
                    for m in BOLD_TERM_RE.finditer(line):
                        record(m.group(1), 5, f"{rel}:{ln}")
                    for m in ACRONYM_RE.finditer(line):
                        tok = m.group(1)
                        # Cap per-doc acronym weight so one table/log file cannot dominate
                        if doc_acr_hits[tok] < 3:
                            doc_acr_hits[tok] += 1
                            record(tok, 1, f"{rel}:{ln}")
        except OSError:
            continue

    # 2. Math labels (label suffix often names a domain concept)
    for lb in (labels if isinstance(labels, list) else [])[:200]:
        if isinstance(lb, dict) and lb.get("label"):
            lbl = lb["label"]
            part = lbl.split(":")[-1].replace("_", " ").strip()
            if len(part) >= 3:
                record(part, 3, f"label:{lbl}")

    # 3. Recurring capitalized phrases in technical doc section headings
    for s in (sections if isinstance(sections, list) else [])[:250]:
        doc_rel = s.get("doc") or ""
        if _is_process_doc(doc_rel):
            continue
        title = clean_prose(s.get("title") or "")
        if 3 <= len(title) <= 35 and not title.lower().startswith(("step ", "section ", "chapter ")):
            record(title, 2, f"{doc_rel}:{s.get('line')}")

    # 4. Recurring documented or cross-file referenced domain types from core source files in index.sqlite
    core_paths = {r["path"] for r in inv_rows if (r.get("class") or "code") == "code"}
    if not core_paths and inv_rows:
        core_paths = {r["path"] for r in inv_rows if (r.get("class") or "code") != "test"}
    if index_path and os.path.isfile(index_path):
        con = sqlite3.connect(f"file:{index_path}?mode=ro", uri=True)
        try:
            row = con.execute("SELECT id FROM commits ORDER BY id DESC LIMIT 1").fetchone()
            if row:
                cid = row[0]
                fpaths = {fid: p for fid, p in con.execute(
                    "SELECT id, path FROM files WHERE commit_id=?", (cid,)
                )}
                if not core_paths:
                    core_paths = set(fpaths.values()) - test_paths
                type_kinds = tuple(sorted(TYPE_SYMBOL_KINDS))
                placeholders = ",".join("?" for _ in type_kinds)
                sym_rows = con.execute(
                    f"SELECT id, name, qualified_name, file_id, documentation FROM symbols "
                    f"WHERE commit_id=? AND is_defined=1 AND kind IN ({placeholders})",
                    (cid, *type_kinds),
                ).fetchall()
                type_by_id = {sid: (name, qname, fpaths.get(fid, ""), doc) for sid, name, qname, fid, doc in sym_rows}
                # Roll member symbol ids up to their parent type so calls to methods count as type references
                member_to_type = {}
                for m_sid, pid in con.execute(
                    "SELECT id, parent_id FROM symbols WHERE commit_id=? AND parent_id IS NOT NULL", (cid,)
                ):
                    if pid in type_by_id:
                        member_to_type[m_sid] = pid
                type_ref_files = {sid: set() for sid in type_by_id}
                ref_q = (
                    "SELECT coalesce(r.site_file_id, sa.file_id), r.dst_symbol_id "
                    "FROM relationships r LEFT JOIN symbols sa ON sa.id = r.src_symbol_id "
                    "WHERE r.commit_id=? AND r.kind IN ('uses', 'calls', 'inherits', 'overrides') "
                    "AND r.dst_symbol_id IS NOT NULL"
                )
                for src_fid, dst_sid in con.execute(ref_q, (cid,)):
                    src_p = fpaths.get(src_fid, "")
                    if src_p not in core_paths:
                        continue
                    tid = dst_sid if dst_sid in type_by_id else member_to_type.get(dst_sid)
                    if tid is not None and src_p != type_by_id[tid][2]:
                        type_ref_files[tid].add(src_p)

                phrase_files = {}
                phrase_refs = {}
                phrase_ev = {}
                for sid, (name, qname, p, doc) in type_by_id.items():
                    if not p or p not in core_paths or not name or "(anonymous" in (qname or ""):
                        continue
                    words = _split_camel(name)
                    wparts = [w for w in words.split() if len(w) >= 2]
                    if len(wparts) < 2 or len(wparts) > 4:
                        continue
                    if all(w.lower() in GENERIC_CODE_TERMS for w in wparts):
                        continue
                    key = words.lower()
                    phrase_files.setdefault(key, set()).add(p)
                    phrase_refs.setdefault(key, set()).update(type_ref_files.get(sid) or ())
                    if key not in phrase_ev:
                        phrase_ev[key] = (words, qname or name, substantive_doc(doc, name))
                    elif substantive_doc(doc, name):
                        phrase_ev[key] = (phrase_ev[key][0], phrase_ev[key][1], True)
                for key, pset in sorted(phrase_files.items()):
                    words, qname, has_doc = phrase_ev[key]
                    n_refs = len(phrase_refs.get(key) or ())
                    if len(pset) >= 2 or n_refs >= 2 or has_doc:
                        record(words, 3 + min(5, max(len(pset), n_refs)), f"symbol:{qname}")
        except sqlite3.Error:
            pass
        finally:
            con.close()

    # Reserve balanced slots for acronyms vs multi-word/non-acronym domain terms so acronyms never crowd out concepts
    acro_cap = max(5, limit // 3)
    concept_cap = max(5, limit - acro_cap)
    acros, concepts = [], []
    for key, score in scores.most_common():
        item = evidence[key]
        term = item["term"]
        # Skip short requirement/ticket codes like D37 or A14
        if re.fullmatch(r"[A-Z]\d{1,4}", term):
            continue
        entry = {"term": term, "score": score, "evidence": item["sources"]}
        if term.isupper() and " " not in term:
            if len(acros) < acro_cap:
                acros.append(entry)
        else:
            if len(concepts) < concept_cap:
                concepts.append(entry)
        if len(acros) >= acro_cap and len(concepts) >= concept_cap:
            break
    ranked = sorted(acros + concepts, key=lambda x: (-x["score"], x["term"]))
    return ranked[:limit]


REL_WEIGHTS = {
    "calls": 1.0,
    "overrides": 1.0,
    "inherits": 0.75,
    "includes": 0.3,
    "uses": 0.2,
}


def select_by_mass_and_tokens(ranked, fmt_fn, edge_mass=0.70, min_k=2, max_tokens=80):
    """Select top scored items covering ``edge_mass`` of total score (with ``min_k`` floor) under ``max_tokens``."""
    if not ranked or max_tokens <= 0:
        return []
    total = sum(max(0.0, float(item[1])) for item in ranked)
    out = []
    acc_score = 0.0
    used_toks = 0
    for item in ranked:
        s = fmt_fn(item)
        t = max(1, tokens(s))
        if out and used_toks + t > max_tokens:
            break
        out.append(s)
        used_toks += t
        acc_score += max(0.0, float(item[1]))
        if len(out) >= min_k and total > 0 and (acc_score / total) >= edge_mass:
            break
    return out


def compute_unit_graph_signals(pkg_dir, unit_of_path, core_paths, ep_files=None):
    """Compute specificity-weighted symbol+type graph signals between arbitrary units (files or cards).

    - Excludes non-core (test and generated) files from N_units, weights, and df_in.
    - Weights relationships explicitly (calls=1.0, overrides=1.0, inherits=0.75, includes=0.3, uses=0.2).
    - Rolls member calls/uses up to parent class/struct/class_template via symbols.parent_id for crossing types.
    - Outgoing specificity: log(1 + w(A->B)) * log(1 + N / (1 + df_in(B))) (strictly positive, sublinear TF).
    - Incoming caller score: log(1 + w(A->B)) * (1.25 if A has entry_point else 1.0).
    """
    core_set = set(core_paths)
    ep_files = set(ep_files or ())
    ep_units = {unit_of_path[p] for p in ep_files if p in unit_of_path and p in core_set}
    active_units = {unit_of_path[p] for p in core_set if p in unit_of_path}
    n_units = max(1, len(active_units))

    pair_w = {}
    type_unit_counts = {}  # unit -> Counter(type_name)
    type_df = {}           # type_name -> set(units)
    file_callers_sym = {}  # dst_path -> Counter(src_qname)
    file_callees_sym = {}  # src_path -> Counter(dst_qname)
    sym_df_in = {}         # dst_qname -> set(src_paths)

    ix = IndexView(os.path.join(pkg_dir, "index.sqlite"))
    try:
        # Map symbols to their parent type (for crossing types)
        parent_type_name = {}
        for sid, s in ix.symbols.items():
            if s["kind"] in TYPE_SYMBOL_KINDS and "(anonymous" not in (s["qualified_name"] or ""):
                parent_type_name[sid] = s["qualified_name"] or s["name"]
        for sid, s in ix.symbols.items():
            pid = s.get("parent_id")
            if sid not in parent_type_name and pid in parent_type_name:
                parent_type_name[sid] = parent_type_name[pid]

        # 1. File-level includes (weight 0.3)
        inc_q = (
            "SELECT fa.path, fb.path FROM relationships r "
            "JOIN files fa ON fa.id = r.src_file_id "
            "JOIN files fb ON fb.id = r.dst_file_id "
            "WHERE r.kind = 'includes' AND r.commit_id=?1"
        )
        for pa, pb in ix.db.execute(inc_q, (ix.cid,)):
            if pa == pb or pa not in core_set or pb not in core_set:
                continue
            ua, ub = unit_of_path.get(pa), unit_of_path.get(pb)
            if ua is not None and ub is not None and ua != ub:
                pair_w[(ua, ub)] = pair_w.get((ua, ub), 0.0) + REL_WEIGHTS["includes"]

        # 2. Symbol-level calls, overrides, inherits, uses (matching check.py site_file_id)
        sym_q = (
            "SELECT r.kind, r.src_symbol_id, r.dst_symbol_id, "
            "fa.path, fb.path "
            "FROM relationships r "
            "JOIN symbols sa ON sa.id = r.src_symbol_id "
            "JOIN symbols sb ON sb.id = r.dst_symbol_id "
            "JOIN files fa ON fa.id = coalesce(r.site_file_id, sa.file_id) "
            "JOIN files fb ON fb.id = sb.file_id "
            "WHERE r.kind IN ('calls', 'overrides', 'inherits', 'uses') AND r.commit_id=?1"
        )
        for kind, src_id, dst_id, pa, pb in ix.db.execute(sym_q, (ix.cid,)):
            if pa not in core_set or pb not in core_set or pa == pb:
                continue
            w = REL_WEIGHTS.get(kind, 0.2)
            # For overrides, base -> derived dispatch direction complements derived -> base
            ua, ub = unit_of_path.get(pa), unit_of_path.get(pb)
            if ua is not None and ub is not None and ua != ub:
                pair_w[(ua, ub)] = pair_w.get((ua, ub), 0.0) + w
                tname = parent_type_name.get(dst_id)
                if tname:
                    short_t = trim_templates(tname, max_len=48)
                    type_unit_counts.setdefault(ua, Counter())[short_t] += 1
                    type_unit_counts.setdefault(ub, Counter())[short_t] += 1
                    type_df.setdefault(short_t, set()).update((ua, ub))
            # Track cross-file symbol callers/callees for file evidence packets
            if kind in ("calls", "overrides", "inherits"):
                sa = ix.symbols.get(src_id)
                sb = ix.symbols.get(dst_id)
                if sa and sb:
                    qa = trim_templates(sa["qualified_name"] or sa["name"], max_len=56)
                    qb = trim_templates(sb["qualified_name"] or sb["name"], max_len=56)
                    if "(anonymous" not in qb:
                        file_callees_sym.setdefault(pa, Counter())[qb] += w
                        sym_df_in.setdefault(qb, set()).add(pa)
                    if "(anonymous" not in qa:
                        file_callers_sym.setdefault(pb, Counter())[qa] += w
    finally:
        ix.db.close()

    # Document frequency df_in(v) = distinct non-test, non-generated source units referencing v
    df_in = Counter()
    for ua, ub in pair_w:
        df_in[ub] += 1

    out_ranked = {u: [] for u in active_units}
    in_ranked = {u: [] for u in active_units}
    sym_weights = {}
    for (ua, ub), w in pair_w.items():
        s_out = math.log(1.0 + w) * math.log(1.0 + n_units / (1.0 + df_in[ub]))
        s_in = math.log(1.0 + w) * (1.25 if ua in ep_units else 1.0)
        out_ranked[ua].append((ub, s_out, w))
        in_ranked[ub].append((ua, s_in, w))
        a, b = (ua, ub) if str(ua) < str(ub) else (ub, ua)
        sym_weights[(a, b)] = sym_weights.get((a, b), 0.0) + s_out

    for u in active_units:
        out_ranked[u].sort(key=lambda x: (-x[1], -x[2], str(x[0])))
        in_ranked[u].sort(key=lambda x: (-x[1], -x[2], str(x[0])))

    crossing_ranked = {}
    for u, ctr in type_unit_counts.items():
        items = []
        for tname, cnt in ctr.items():
            sc = math.log(1.0 + cnt) * math.log(1.0 + n_units / (1.0 + len(type_df.get(tname) or ())))
            items.append((tname, sc, cnt))
        items.sort(key=lambda x: (-x[1], -x[2], x[0]))
        crossing_ranked[u] = items

    n_files = max(1, len(core_set))
    file_callees_ranked = {}
    for pa, ctr in file_callees_sym.items():
        items = [(qb, math.log(1.0 + w) * math.log(1.0 + n_files / (1.0 + len(sym_df_in.get(qb) or ()))), w)
                 for qb, w in ctr.items()]
        items.sort(key=lambda x: (-x[1], -x[2], x[0]))
        file_callees_ranked[pa] = items

    file_callers_ranked = {}
    for pb, ctr in file_callers_sym.items():
        items = [(qa, math.log(1.0 + w), w) for qa, w in ctr.items()]
        items.sort(key=lambda x: (-x[1], -x[2], x[0]))
        file_callers_ranked[pb] = items

    return {
        "out_edges": out_ranked,
        "in_edges": in_ranked,
        "crossing_types": crossing_ranked,
        "sym_weights": sym_weights,
        "file_callees": file_callees_ranked,
        "file_callers": file_callers_ranked,
    }


_RUNPATH_LINE_RE = re.compile(
    r"^(?P<indent>[ \t]*)(?:\[(?P<site>[^\]]+)\]\s+)?(?P<sym>.+?)\s{2,}(?P<path>[^:\s]+):(?P<line>\d+)"
)


def extract_runpath_stages(pkg_dir, concepts, cfg=None):
    """Extract ordered concept-to-concept execution transitions from prepare skeleton/runpaths/*.txt.

    Prefers non-test, non-auxiliary production entry points and falls back to non-test auxiliary
    entry points only if no production entry points exist. Returns:
      - transitions: {(cid_a, cid_b): {"count": int, "entries": [str], "calls": [str]}}
      - sequences: [{"entry": str, "path": str, "stages": [cid, ...]}]
    """
    eps_path = os.path.join(pkg_dir, "skeleton", "entry_points.json")
    if not os.path.isfile(eps_path) or not concepts:
        return {"transitions": {}, "sequences": []}
    try:
        eps = load_pkg(pkg_dir, "skeleton/entry_points.json") or []
    except Exception:
        return {"transitions": {}, "sequences": []}

    from lantern.prepare.util import DEFAULTS as PREP_DEFAULTS, is_auxiliary_path, settings as prep_settings
    ps = prep_settings(cfg) if cfg is not None else PREP_DEFAULTS

    non_test = [e for e in eps if isinstance(e, dict) and not e.get("test") and e.get("runpath")]
    prod_eps = [e for e in non_test if not is_auxiliary_path(e.get("path") or "", ps)]
    chosen_eps = prod_eps or non_test
    if not chosen_eps:
        return {"transitions": {}, "sequences": []}

    by_id = {c["id"]: c for c in concepts if isinstance(c, dict) and c.get("id")}
    file_to_cid = {}
    for c in concepts:
        cid = c.get("id")
        if not cid:
            continue
        for m in c.get("members") or []:
            file_to_cid[m] = cid

    def _ancestors(cid):
        chain = []
        cur = cid
        seen = set()
        while cur and cur in by_id and cur not in seen:
            seen.add(cur)
            chain.append(cur)
            cur = by_id[cur].get("parent")
        return chain

    def _is_side(cid):
        return any(by_id[a].get("side") for a in _ancestors(cid))

    transitions = {}
    sequences = []
    seen_seq = set()

    def _rec(a, b, ep_label, call_sym):
        if not a or not b or a == b or _is_side(a) or _is_side(b):
            return
        st = transitions.setdefault((a, b), {"count": 0, "entries": [], "calls": []})
        st["count"] += 1
        if ep_label and ep_label not in st["entries"] and len(st["entries"]) < 4:
            st["entries"].append(ep_label)
        if call_sym and call_sym not in st["calls"] and len(st["calls"]) < 4:
            st["calls"].append(call_sym)

    for ep in chosen_eps:
        rp_rel = ep.get("runpath") or ""
        rp_abs = os.path.join(pkg_dir, rp_rel)
        if not os.path.isfile(rp_abs):
            continue
        try:
            with open(rp_abs, encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
        except OSError:
            continue

        ep_label = f"{ep.get('name') or 'main'} ({os.path.basename(ep.get('path') or '')})"
        stages = []
        stack = []  # (indent_len, cid)
        for line in lines:
            m = _RUNPATH_LINE_RE.match(line)
            if not m:
                continue
            ind = len(m.group("indent").expandtabs(2))
            sym = m.group("sym")
            fpath = m.group("path")
            cid = file_to_cid.get(fpath)
            while stack and stack[-1][0] >= ind:
                stack.pop()
            parent_cid = stack[-1][1] if stack else None
            if cid:
                # Parent -> callee transition across concepts (exact call-tree edge)
                if parent_cid and parent_cid != cid:
                    _rec(parent_cid, cid, ep_label, sym.split("::")[-1].split(".")[-1])
                    # Also lift to matching sibling ancestor level when parent & callee are in different subtrees
                    pa = _ancestors(parent_cid)
                    ca = _ancestors(cid)
                    pa_set = set(pa)
                    lca = next((x for x in ca if x in pa_set), None)
                    if lca:
                        p_branch = pa[pa.index(lca) - 1] if pa.index(lca) > 0 else None
                        c_branch = ca[ca.index(lca) - 1] if ca.index(lca) > 0 else None
                        if p_branch and c_branch and p_branch != c_branch:
                            _rec(p_branch, c_branch, ep_label, sym.split("::")[-1].split(".")[-1])
                if not _is_side(cid) and (not stages or stages[-1] != cid):
                    stages.append(cid)
            stack.append((ind, cid or parent_cid))

        # Record sequential stage transitions along the entry point's observed call order
        for i in range(len(stages) - 1):
            _rec(stages[i], stages[i + 1], ep_label, "")
        if len(stages) >= 2:
            key = tuple(stages[:8])
            if key not in seen_seq and len(sequences) < 8:
                seen_seq.add(key)
                sequences.append({"entry": ep_label, "path": ep.get("path") or "", "stages": stages[:8]})

    return {"transitions": transitions, "sequences": sequences}
