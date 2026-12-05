"""Four-regime deterministic file evidence extraction and natural file-atom pairing.

Regimes (every decision records its rule and measured numbers):
  1. multi_role : disconnected internal function groups called by multiple distinct clusters
                  -> signatures + per-function caller clusters + bounded excerpts.
  2. small      : code_lines <= small_file_lines -> whole file text.
  3. documented : leading comment + high doc-comment or comment ratio -> comments + signatures only.
  4. opaque     : start + end + sublinearly scaled stratified interior slices aligned to symbols.

File atoms pair matching header + implementation files (e.g. foo.h + foo.cc) into integer-indexed
units (0..M-1) so LLM queries reference compact integer atom_ids instead of copying long paths.
"""

import ast
import math
import os
import re
from collections import Counter

from lantern import comments
from lantern.generate.precompute import (
    FUNC_KINDS,
    _is_process_doc,
    clean_prose,
    compute_unit_graph_signals,
    is_limitation_comment,
    is_signal_comment_line,
    load_pkg,
    select_by_mass_and_tokens,
    strip_comment_prefix,
    substantive_doc,
    trim_templates,
)
from lantern.generate.settings import resolve_generate_settings
from lantern.prepare.util import HEADER_EXTS, IndexView, folder_of

IMPL_EXTS = {"c", "cc", "cpp", "cxx", "cu", "m", "mm"}


def sample_budget(total_lines, gs):
    """Sublinear line budget for opaque files: min(max, base + int(coeff * sqrt(lines)))."""
    n = max(1, int(total_lines))
    raw = int(gs["sample_base_lines"]) + int(float(gs["sample_sqrt_coeff"]) * math.sqrt(n))
    return min(int(gs["sample_max_lines"]), max(int(gs["sample_base_lines"]), raw))


def _ext(path):
    _, e = os.path.splitext(path)
    return e.lstrip(".").lower()


def _stem(path):
    return os.path.splitext(os.path.basename(path))[0]


def _python_docstring_spans(text, n_lines):
    """Return sorted 1-based [(a, b)] spans of Python module/class/function docstrings via stdlib ast."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    spans = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", None) or []
            if body and isinstance(body[0], ast.Expr):
                val = body[0].value
                if isinstance(val, ast.Constant) and isinstance(val.value, str):
                    a = max(1, int(getattr(body[0], "lineno", 1)))
                    b = min(n_lines, int(getattr(body[0], "end_lineno", a) or a))
                    if a <= b:
                        spans.append((a, b))
    return sorted(spans)


def _line_kinds_with_docstrings(lines, text, path, n_lines):
    """Scan line kinds and reclassify Python AST docstring lines as 'comment' for evidence extraction."""
    kinds = comments.scan(lines[:n_lines], path) if n_lines > 0 else []
    doc_spans = []
    if n_lines > 0 and _ext(path) in ("py", "pyi"):
        doc_spans = _python_docstring_spans(text, n_lines)
        for a, b in doc_spans:
            for ln in range(a, b + 1):
                if 1 <= ln <= len(kinds):
                    kinds[ln - 1] = "comment"
    return kinds, doc_spans


def _count_code_from_kinds(lines, kinds, n_lines):
    """Count non-blank, non-comment code lines from precomputed line kinds."""
    return sum(
        1 for i in range(n_lines)
        if lines[i].strip()
        and (i >= len(kinds) or kinds[i] != "comment")
        and not re.match(r"\s*(inline\s+)?namespace\b.*\{\s*$", lines[i])
        and not re.match(r"\s*[})\]]+[\s;,)]*$", lines[i])
    )


def _extract_bounded_comments(lines, path, line_kinds, fsyms, func_in_deg, budget):
    """Extract signal comment/docstring blocks within ``budget`` lines, prioritizing lead + high-centrality symbols."""
    n = min(len(lines), len(line_kinds))
    raw_blocks = []
    cur = []
    for i in range(1, n + 1):
        if line_kinds[i - 1] == "comment":
            cur.append((i, lines[i - 1].rstrip()))
        else:
            if cur:
                raw_blocks.append(cur)
                cur = []
    if cur:
        raw_blocks.append(cur)

    signal_blocks = []
    for blk in raw_blocks:
        raw_text = "\n".join(txt for _, txt in blk)
        if comments.is_licence(raw_text):
            continue
        kept = [(i, txt) for i, txt in blk if is_signal_comment_line(txt, path)]
        if kept:
            signal_blocks.append(kept)

    if not signal_blocks:
        return ""

    first_def = min((s["start_line"] for s in fsyms if s.get("start_line")), default=n + 1)
    scored = []
    for idx, blk in enumerate(signal_blocks):
        ba, bb = blk[0][0], blk[-1][0]
        score = 10000 if (idx == 0 and ba <= first_def) else 0
        for s in fsyms:
            sa = s.get("start_line") or 0
            sb = s.get("end_line") or sa
            if (sa <= ba <= sb) or (bb < sa <= bb + 3):
                score = max(score, 10 + func_in_deg.get(s["id"], 0) * 5 + (1 if s.get("is_defined") else 0))
        scored.append((score, ba, idx, blk))

    scored.sort(key=lambda x: (-x[0], x[1]))
    chosen = []
    used = 0
    cap = max(8, int(budget))
    for _, _, idx, blk in scored:
        if used >= cap:
            break
        take = blk[:max(1, cap - used)]
        chosen.append((idx, take))
        used += len(take)

    chosen.sort(key=lambda x: x[0])
    out_lines = []
    for _, blk in chosen:
        for i, txt in blk:
            out_lines.append(f"{i}: {txt}")
        out_lines.append("")
    return "\n".join(out_lines).strip()


def _code_verification_slice(lines, n_lines, fsyms, func_in_deg, verify_lines):
    """Extract up to ``verify_lines`` lines from the top 1-2 highest-centrality defined functions."""
    cap = int(verify_lines or 0)
    if cap <= 0 or n_lines <= 0:
        return ""
    defined = [
        s for s in fsyms
        if s.get("is_defined") and s.get("start_line") and s.get("end_line")
        and s["kind"] in FUNC_KINDS
        and 1 <= s["start_line"] <= s["end_line"] <= n_lines
    ]
    if not defined:
        return ""
    defined.sort(key=lambda s: (-func_in_deg.get(s["id"], 0), -(s["end_line"] - s["start_line"]), s["start_line"]))
    picks = defined[:2]
    per_fn = max(6, cap // len(picks))
    parts = []
    used = 0
    for s in picks:
        if used >= cap:
            break
        sa, sb = s["start_line"], s["end_line"]
        rem = min(per_fn, cap - used)
        if sb - sa + 1 <= rem:
            parts.append(f"--- lines {sa}-{sb} (verify:{s['name']}) ---")
            for ln in range(sa, sb + 1):
                parts.append(f"{ln}: {lines[ln - 1].rstrip()}")
            used += sb - sa + 1
        else:
            head = max(4, (rem * 2) // 3)
            tail = max(2, rem - head)
            hb = min(sb, sa + head - 1)
            ta = max(hb + 1, sb - tail + 1)
            parts.append(f"--- lines {sa}-{hb} (verify_head:{s['name']}) ---")
            for ln in range(sa, hb + 1):
                parts.append(f"{ln}: {lines[ln - 1].rstrip()}")
            used += hb - sa + 1
            if ta <= sb and used < cap:
                tb = min(sb, ta + (cap - used) - 1)
                parts.append(f"--- lines {ta}-{tb} (verify_tail:{s['name']}) ---")
                for ln in range(ta, tb + 1):
                    parts.append(f"{ln}: {lines[ln - 1].rstrip()}")
                used += tb - ta + 1
    return "\n".join(parts)


def _extract_comments_only(lines, path):
    """Compatibility helper: extract signal comment blocks (skipping licences, directives, and dead code)."""
    n = len(lines)
    kinds, _ = _line_kinds_with_docstrings(lines, "\n".join(lines), path, n)
    return _extract_bounded_comments(lines, path, kinds, [], {}, max(40, n))


def _detect_multi_role(fid, path, ix, cluster_of, inv, gs):
    """Detect whether a file holds disconnected function groups called by distinct external clusters."""
    funcs = [s for s in ix.symbols.values()
             if s["file_id"] == fid and s["is_defined"] and s["kind"] in FUNC_KINDS]
    min_funcs = int(gs["multi_role_min_funcs"])
    min_clusters = int(gs["multi_role_min_caller_clusters"])
    if len(funcs) < min_funcs:
        return False, {}, ""

    fids_in_file = {s["id"] for s in funcs}
    adj = {sid: set() for sid in fids_in_file}
    ext_callers = {sid: set() for sid in fids_in_file}

    for r in ix.rels:
        if r["kind"] not in ("calls", "uses") or r["src"] is None or r["dst"] is None:
            continue
        src, dst = r["src"], r["dst"]
        if src in fids_in_file and dst in fids_in_file and src != dst:
            adj[src].add(dst)
            adj[dst].add(src)
        elif dst in fids_in_file and src not in fids_in_file and r["sf"] is not None:
            cp = ix.path(r["sf"])
            if (inv.get(cp) or {}).get("class") == "test":
                continue
            cl = cluster_of.get(cp)
            if cl:
                ext_callers[dst].add(cl)

    # Connected components of internal functions
    seen = set()
    comps = []
    for sid in sorted(fids_in_file):
        if sid in seen:
            continue
        comp = []
        stack = [sid]
        seen.add(sid)
        while stack:
            u = stack.pop()
            comp.append(u)
            for v in adj[u]:
                if v not in seen:
                    seen.add(v)
                    stack.append(v)
        comps.append(comp)

    comp_clusters = []
    all_clusters = set()
    for comp in comps:
        cs = set()
        for sid in comp:
            cs |= ext_callers[sid]
        if cs:
            comp_clusters.append(cs)
            all_clusters |= cs

    # Multi-role when >= 2 disconnected internal components serve distinct external clusters
    distinct_pairs = False
    for i in range(len(comp_clusters)):
        for j in range(i + 1, len(comp_clusters)):
            if not (comp_clusters[i] <= comp_clusters[j] or comp_clusters[j] <= comp_clusters[i]):
                distinct_pairs = True
                break
        if distinct_pairs:
            break

    per_fn = {}
    for s in sorted(funcs, key=lambda x: (x["start_line"] or 0, x["qualified_name"])):
        cs = sorted(ext_callers[s["id"]])
        if cs:
            per_fn[s["qualified_name"]] = cs

    if len(comps) >= 2 and len(all_clusters) >= min_clusters and distinct_pairs:
        why = (f"{len(funcs)} defined functions split into {len(comps)} disconnected internal groups "
               f"called by {len(all_clusters)} distinct clusters ({', '.join(sorted(all_clusters)[:5])})")
        return True, per_fn, why
    return False, per_fn, ""


def _slice_opaque(lines, path, syms, func_in_deg, gs):
    """Build start + end + stratified interior slices within the sublinear line budget.

    Returns (text, budget_lines, sampled_spans) where sampled_spans is [[a, b, reason], ...].
    """
    n = len(lines)
    if n > 0 and lines[-1] == "":
        n -= 1
    if n == 0:
        return "", 0, []

    # Skip leading licence/directive boilerplate so copyright headers do not consume file_start
    start_line = 1
    try:
        ev_lead = comments.leading_evidence(lines[:n], path)
        skipped = ev_lead.get("skipped") or []
        if skipped:
            max_end = max(int(s.get("end") or 0) for s in skipped)
            if 1 <= max_end < n:
                start_line = max_end + 1
    except Exception:
        start_line = 1

    eff_n = n - start_line + 1
    budget = sample_budget(eff_n, gs)
    if eff_n <= budget:
        txt = "\n".join(f"{i}: {lines[i - 1]}" for i in range(start_line, n + 1))
        return txt, budget, [[start_line, n, "whole_within_budget"]]

    strata = max(1, int(gs["sample_strata"]))
    start_n = max(8, int(budget * 0.25))
    end_n = max(6, int(budget * 0.20))
    mid_budget = max(strata * 4, budget - start_n - end_n)
    per_stratum = max(4, mid_budget // strata)

    spans = []  # (a, b, reason)
    start_b = min(n, start_line + start_n - 1)
    end_a = max(start_b + 1, n - end_n + 1)
    spans.append((start_line, start_b, "file_start"))

    interior_a = start_b + 1
    interior_b = end_a - 1
    if interior_b >= interior_a:
        interior_len = interior_b - interior_a + 1
        defined_syms = [
            s for s in syms
            if s["is_defined"] and s["start_line"] and s["end_line"]
            and s["kind"] in FUNC_KINDS | {"class", "struct", "class_template"}
        ]
        used_sym_ids = set()
        for k in range(strata):
            ba = interior_a + (k * interior_len) // strata
            bb = interior_a + ((k + 1) * interior_len) // strata - 1
            if bb < ba:
                continue
            # Pick highest-centrality (then longest) symbol starting in or overlapping [ba, bb]
            cands = [
                s for s in defined_syms
                if s["id"] not in used_sym_ids and s["start_line"] <= bb and s["end_line"] >= ba
                and s["end_line"] > start_b and s["start_line"] < end_a
            ]
            if cands:
                cands.sort(key=lambda s: (
                    -func_in_deg.get(s["id"], 0),
                    -(s["end_line"] - s["start_line"]),
                    s["start_line"],
                ))
                pick = cands[0]
                used_sym_ids.add(pick["id"])
                sa = max(interior_a, pick["start_line"])
                sb = min(interior_b, pick["end_line"])
                if sb - sa + 1 <= per_stratum:
                    spans.append((sa, sb, f"stratum_{k + 1}:symbol:{pick['name']}"))
                else:
                    # Head + tail of the chosen symbol
                    head_len = max(3, (per_stratum * 2) // 3)
                    tail_len = max(2, per_stratum - head_len)
                    spans.append((sa, min(sb, sa + head_len - 1), f"stratum_{k + 1}:symbol_head:{pick['name']}"))
                    ta = max(sa + head_len, sb - tail_len + 1)
                    if ta <= sb:
                        spans.append((ta, sb, f"stratum_{k + 1}:symbol_tail:{pick['name']}"))
            else:
                # Fallback: deterministic window centered in the band, nudged to a blank line if nearby
                mid = (ba + bb) // 2
                wa = max(interior_a, mid - per_stratum // 2)
                wb = min(interior_b, wa + per_stratum - 1)
                for probe in range(max(interior_a, wa - 2), min(interior_b, wa + 3)):
                    if probe > 1 and not lines[probe - 2].strip():
                        wa = probe
                        wb = min(interior_b, wa + per_stratum - 1)
                        break
                spans.append((wa, wb, f"stratum_{k + 1}:window"))

    spans.append((end_a, n, "file_end"))

    # Merge overlapping or adjacent spans cleanly in line order
    spans.sort(key=lambda x: (x[0], x[1]))
    merged = []
    for a, b, reason in spans:
        if not merged or a > merged[-1][1] + 1:
            merged.append([a, b, reason])
        else:
            if b > merged[-1][1]:
                merged[-1][1] = b
                merged[-1][2] += "+" + reason

    parts = []
    for a, b, reason in merged:
        parts.append(f"--- lines {a}-{b} ({reason}) ---")
        for ln in range(a, b + 1):
            parts.append(f"{ln}: {lines[ln - 1].rstrip()}")
    return "\n".join(parts), budget, merged


def extract_file_evidence(pkg_dir, repo, paths=None, gs=None, cfg=None):
    """Build deterministic 4-regime evidence packets for indexed files.

    Returns {path: packet_dict} where each packet contains regime, regime_why, signatures,
    evidence_text, sample_budget_lines, sampled_spans and metadata.
    """
    gs = resolve_generate_settings(cfg, gs)
    inv_rows = load_pkg(pkg_dir, "skeleton/inventory.json")
    inv = {r["path"]: r for r in inv_rows}
    rank_of = {r["path"]: r["rank"] for r in load_pkg(pkg_dir, "evidence/centrality_files.json")}
    clusters_raw = load_pkg(pkg_dir, "evidence/clusters.json")
    cluster_items = clusters_raw.get("clusters") if isinstance(clusters_raw, dict) else (clusters_raw or [])
    cluster_of = {f: f"cluster-{i}" for i, cl in enumerate(cluster_items) for f in (cl.get("files") or [])}
    mentions_by_file = {}
    for m in load_pkg(pkg_dir, "docs/mentions.jsonl"):
        if m.get("kind") == "path" and m.get("target") in inv and not _is_process_doc(m.get("doc") or ""):
            mentions_by_file.setdefault(m["target"], set()).add(f"{m.get('doc')}:{m.get('line')}")

    wanted = sorted(set(paths) & set(inv)) if paths is not None else sorted(inv)
    core_paths = [p for p, r in inv.items() if (r.get("class") or "code") == "code"]
    if not core_paths:
        core_paths = [p for p, r in inv.items() if (r.get("class") or "code") != "test"]
    eps = load_pkg(pkg_dir, "skeleton/entry_points.json")
    ep_files = {e.get("path") for e in eps if isinstance(e, dict) and e.get("path")}
    file_signals = compute_unit_graph_signals(
        pkg_dir, {p: p for p in core_paths}, core_paths, ep_files=ep_files
    ) if core_paths else {"file_callers": {}, "file_callees": {}}
    edge_mass = float(gs["edge_mass"])
    file_call_toks = int(gs["file_call_tokens"])

    ix = IndexView(os.path.join(pkg_dir, "index.sqlite"))
    try:
        # Compute symbol in-degree (calls) for stratified symbol selection
        func_in_deg = Counter()
        for r in ix.rels:
            if r["kind"] == "calls" and r["dst"] is not None:
                func_in_deg[r["dst"]] += 1

        syms_by_fid = {}
        for s in ix.symbols.values():
            syms_by_fid.setdefault(s["file_id"], []).append(s)

        out = {}
        for p in wanted:
            meta = inv[p]
            frow = ix.file_by_path.get(p)
            fid = frow["id"] if frow else None
            disk_p = os.path.join(repo, p)
            if os.path.isfile(disk_p):
                with open(disk_p, "rb") as f:
                    text = f.read().decode("utf-8", "replace")
            else:
                text = (frow or {}).get("text") or ""
            lines = text.split("\n")
            n_lines = len(lines) - (1 if lines and lines[-1] == "" else 0)
            line_kinds, _ = _line_kinds_with_docstrings(lines, text, p, n_lines)
            clines = _count_code_from_kinds(lines, line_kinds, n_lines) if n_lines > 0 else 0
            signal_comment_lines = sum(
                1 for i in range(n_lines)
                if line_kinds[i] == "comment" and is_signal_comment_line(lines[i], p)
            )
            comment_ratio = (signal_comment_lines / clines) if clines > 0 else 0.0
            limitations = [
                clean_prose(strip_comment_prefix(lines[i], p))[:160]
                for i in range(n_lines)
                if line_kinds[i] == "comment" and is_limitation_comment(lines[i], p)
            ][:6]

            fsyms = sorted(syms_by_fid.get(fid, []), key=lambda s: (s["start_line"] or 0, s["qualified_name"]))
            top_syms = [
                s for s in fsyms
                if s["kind"] in FUNC_KINDS | {"class", "struct", "enum", "union", "class_template"}
            ]
            sigs = [
                f"{s['kind']} {trim_templates(s['qualified_name'], 64)}"
                + (f" {trim_templates(s['signature'], 64)}" if s.get("signature") else "")
                for s in top_syms[:25]
            ]
            doc_syms = [s for s in top_syms if substantive_doc(s.get("documentation") or "", s.get("name") or "")]
            doc_sym_ratio = (len(doc_syms) / len(top_syms)) if top_syms else 0.0
            lead = clean_prose(meta.get("leading_comment") or "")
            has_lead = substantive_doc(lead)

            callers_list = select_by_mass_and_tokens(
                file_signals["file_callers"].get(p, []),
                lambda it: it[0],
                edge_mass=edge_mass,
                min_k=2,
                max_tokens=file_call_toks // 2 if file_call_toks > 0 else 0,
            )
            callees_list = select_by_mass_and_tokens(
                file_signals["file_callees"].get(p, []),
                lambda it: it[0],
                edge_mass=edge_mass,
                min_k=2,
                max_tokens=file_call_toks // 2 if file_call_toks > 0 else 0,
            )
            call_ctx = ""
            if callers_list or callees_list:
                parts_c = []
                if callers_list:
                    parts_c.append("Called by: " + ", ".join(callers_list))
                if callees_list:
                    parts_c.append("Calls: " + ", ".join(callees_list))
                call_ctx = "\n".join(parts_c) + "\n\n"

            is_multi, fn_callers, multi_why = (
                _detect_multi_role(fid, p, ix, cluster_of, inv, gs) if fid is not None else (False, {}, "")
            )

            sampled_spans = []
            budget_used = 0
            if is_multi:
                regime = "multi_role"
                regime_why = multi_why
                caller_lines = [f"{fn} <- called by {', '.join(cs)}" for fn, cs in list(fn_callers.items())[:20]]
                slice_txt, budget_used, sampled_spans = _slice_opaque(lines, p, fsyms, func_in_deg, gs)
                ev_text = (
                    "Caller cluster breakdown:\n" + "\n".join(caller_lines)
                    + "\n\nSignatures:\n" + "\n".join(sigs[:20])
                    + "\n\nSampled code:\n" + slice_txt
                )
            elif clines <= int(gs["small_file_lines"]):
                regime = "small"
                regime_why = f"code_lines={clines} <= small_file_lines={gs['small_file_lines']}"
                ev_text = call_ctx + "\n".join(f"{i}: {lines[i - 1].rstrip()}" for i in range(1, n_lines + 1))
                sampled_spans = [[1, n_lines, "whole_small_file"]] if n_lines else []
                budget_used = n_lines
            elif has_lead and (doc_sym_ratio >= float(gs["doc_symbol_ratio"])
                               or comment_ratio >= float(gs["doc_comment_ratio"])):
                regime = "documented"
                regime_why = (f"leading_comment=yes; doc_symbol_ratio={doc_sym_ratio:.2f} "
                              f"(min {gs['doc_symbol_ratio']}), signal_comment_ratio={comment_ratio:.2f} "
                              f"(min {gs['doc_comment_ratio']})")
                c_budget = sample_budget(n_lines, gs)
                c_only = _extract_bounded_comments(lines, p, line_kinds, fsyms, func_in_deg, c_budget)
                v_slice = _code_verification_slice(lines, n_lines, fsyms, func_in_deg, gs["doc_verify_lines"])
                ev_parts = []
                if call_ctx:
                    ev_parts.append(call_ctx.strip())
                if sigs:
                    ev_parts.append("Signatures:\n" + "\n".join(sigs))
                if c_only:
                    ev_parts.append("Comments:\n" + c_only)
                if v_slice:
                    ev_parts.append("Code verification slice:\n" + v_slice)
                ev_text = "\n\n".join(ev_parts)
                budget_used = len(ev_text.splitlines())
            else:
                regime = "opaque"
                regime_why = (f"code_lines={clines} > {gs['small_file_lines']}; "
                              f"leading_comment={'yes' if has_lead else 'no'}, "
                              f"doc_symbol_ratio={doc_sym_ratio:.2f}, signal_comment_ratio={comment_ratio:.2f}")
                slice_txt, budget_used, sampled_spans = _slice_opaque(lines, p, fsyms, func_in_deg, gs)
                ev_text = call_ctx + ("Signatures:\n" + "\n".join(sigs[:20]) + "\n\n" if sigs else "") + slice_txt

            out[p] = {
                "path": p,
                "language": meta.get("language") or "",
                "class": meta.get("class") or "code",
                "lines": n_lines,
                "code_lines": clines,
                "rank": rank_of.get(p),
                "louvain_cluster": cluster_of.get(p),
                "build_targets": list(meta.get("targets") or [])[:5],
                "doc_mentions": sorted(mentions_by_file.get(p, ()))[:6],
                "leading_comment": lead[:200],
                "top_symbols": [s["qualified_name"] for s in top_syms[:6]],
                "callers": callers_list,
                "callees": callees_list,
                "limitations": limitations,
                "regime": regime,
                "regime_why": regime_why,
                "multi_role": is_multi,
                "sample_budget_lines": budget_used,
                "sampled_spans": sampled_spans,
                "evidence_text": ev_text,
            }
        return out
    finally:
        ix.db.close()


def build_file_atoms(pkg_dir, paths=None):
    """Pair matching header + implementation files into compact integer-indexed atoms (0..M-1).

    Pairing rule (deterministic):
      - A header (.h/.hpp/...) and an implementation (.c/.cc/.cpp/...) with the same basename stem
        are paired when they sit in the same folder OR the implementation includes that header
        (and neither is a test file paired with a non-test file).
      - Every remaining file is a single-file atom.
    """
    inv_rows = load_pkg(pkg_dir, "skeleton/inventory.json")
    inv = {r["path"]: r for r in inv_rows}
    rank_of = {r["path"]: r["rank"] for r in load_pkg(pkg_dir, "evidence/centrality_files.json")}
    clusters_raw = load_pkg(pkg_dir, "evidence/clusters.json")
    cluster_items = clusters_raw.get("clusters") if isinstance(clusters_raw, dict) else (clusters_raw or [])
    cluster_of = {f: f"cluster-{i}" for i, cl in enumerate(cluster_items) for f in (cl.get("files") or [])}
    mentions_by_file = {}
    for m in load_pkg(pkg_dir, "docs/mentions.jsonl"):
        if m.get("kind") == "path" and m.get("target") in inv and not _is_process_doc(m.get("doc") or ""):
            mentions_by_file.setdefault(m["target"], set()).add(f"{m.get('doc')}:{m.get('line')}")

    decls_by_file = {}
    for d in load_pkg(pkg_dir, "skeleton/declarations.jsonl"):
        if d.get("kind") in FUNC_KINDS | {"class", "struct", "enum", "class_template"}:
            decls_by_file.setdefault(d["path"], []).append(d.get("qualified_name") or d.get("name"))

    wanted = sorted(set(paths) & set(inv)) if paths is not None else sorted(inv)
    wanted_set = set(wanted)

    ix = IndexView(os.path.join(pkg_dir, "index.sqlite"))
    includes = set()
    try:
        for r in ix.rels:
            if r["kind"] == "includes" and r["sf"] is not None and r["df"] is not None:
                a, b = ix.path(r["sf"]), ix.path(r["df"])
                if a in wanted_set and b in wanted_set:
                    includes.add((a, b))
    finally:
        ix.db.close()

    headers = [p for p in wanted if _ext(p) in HEADER_EXTS]
    impls = [p for p in wanted if _ext(p) in IMPL_EXTS]

    paired = set()
    raw_atoms = []
    # 1. Exact same folder + stem
    by_folder_stem = {}
    for h in headers:
        by_folder_stem.setdefault((folder_of(h), _stem(h)), []).append(h)
    for impl in impls:
        if impl in paired:
            continue
        cls_i = (inv[impl].get("class") or "code")
        cands = [h for h in by_folder_stem.get((folder_of(impl), _stem(impl)), [])
                 if h not in paired and (inv[h].get("class") or "code") == cls_i]
        if cands:
            h = cands[0]
            paired.update((h, impl))
            raw_atoms.append(([h, impl], f"same folder and stem ({_stem(impl)})"))

    # 2. Cross-folder stem match backed by an #include edge (e.g. include/pkg/foo.h + src/foo.cc)
    by_stem = {}
    for h in headers:
        if h not in paired:
            by_stem.setdefault(_stem(h), []).append(h)
    for impl in impls:
        if impl in paired:
            continue
        cls_i = (inv[impl].get("class") or "code")
        cands = [h for h in by_stem.get(_stem(impl), [])
                 if h not in paired and (inv[h].get("class") or "code") == cls_i and (impl, h) in includes]
        if len(cands) == 1:
            h = cands[0]
            paired.update((h, impl))
            raw_atoms.append(([h, impl], f"matching stem ({_stem(impl)}) with #include edge"))

    # 3. Remaining single files
    for p in wanted:
        if p not in paired:
            raw_atoms.append(([p], "single file"))

    # Sort deterministically: non-test first, then centrality rank, then path
    raw_atoms.sort(key=lambda pair: (
        0 if (inv[pair[0][0]].get("class") or "code") != "test" else 1,
        min((rank_of.get(f, 999999) for f in pair[0]), default=999999),
        pair[0][0],
    ))

    atoms = []
    for aid, (files, pair_rule) in enumerate(raw_atoms):
        targets = sorted({t for f in files for t in (inv[f].get("targets") or [])})[:5]
        clusters = sorted({cluster_of[f] for f in files if f in cluster_of})
        docs = sorted({d for f in files for d in mentions_by_file.get(f, ())})[:5]
        syms = []
        for f in files:
            for s in decls_by_file.get(f, [])[:4]:
                if s not in syms and len(syms) < 6:
                    syms.append(s)
        leads = [clean_prose(inv[f].get("leading_comment") or "")[:120] for f in files if inv[f].get("leading_comment")]
        atoms.append({
            "atom_id": aid,
            "files": sorted(files),
            "pair_rule": pair_rule,
            "class": inv[files[0]].get("class") or "code",
            "lines": sum(inv[f].get("lines") or 0 for f in files),
            "rank": min((rank_of.get(f, 999999) for f in files), default=999999),
            "louvain_hints": clusters,
            "build_targets": targets,
            "top_symbols": syms,
            "doc_mentions": docs,
            "leading_comment": leads[0] if leads else "",
        })
    return atoms
