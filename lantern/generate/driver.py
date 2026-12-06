"""Deterministic driver for lantern generate.

Lantern owns control flow, scoping, batching, caching, schema/domain validation and a hard
max-1 repair limit per query. The LLM is polled only via stateless queries (queries.py).
The user selects depth (--level 0..4) and optional scope (--only).
"""

import concurrent.futures
import datetime
import json
import math
import os
import re
import time

from lantern import check as check_mod
from lantern import fill as fill_mod
from lantern import knowledge as K
from lantern import reanchor as reanchor_mod
from lantern.citations import CIT, NOT_LINES, index_resolver
from lantern.config import resolve_config
from lantern.generate.baseline import MODEL as BASELINE_MODEL
from lantern.generate.baseline import _readme_summary, build_baseline
from lantern.generate.evidence_extract import _slice_opaque, build_file_atoms, extract_file_evidence
from lantern.generate.llm import LLMError, ResponseCache, make_backend
from lantern.generate.precompute import (
    _is_process_doc,
    clean_prose,
    compute_unit_graph_signals,
    concept_dossier,
    extract_glossary_candidates,
    extract_runpath_stages,
    load_pkg,
    preslice_functions,
    scc_layers,
    select_by_mass_and_tokens,
    substantive_doc,
)
from lantern.prepare import evidence as pkg_evidence
from lantern.generate.queries import (
    build_area_leaves_query,
    build_audit_notes_query,
    build_classify_cards_query,
    build_cluster_cards_batch_query,
    build_concept_tree_atoms_query,
    build_concept_tree_from_cards_query,
    build_file_descriptors_query,
    build_file_notes_query,
    build_file_symbol_notes_query,
    build_function_regions_query,
    build_glossary_query,
    build_label_flows_query,
    build_layers_bands_query,
    build_project_goals_query,
    build_repair_prompt,
    build_skeleton_areas_query,
    build_title_leaves_query,
    sanitize_dashes,
    validate_json,
)
from lantern.generate.settings import GENERATE_DEFAULTS, resolve_generate_settings
from lantern.globs import match_any
from lantern.prepare import checks as pkg_checks
from lantern.prepare import packs as packs_mod
from lantern.prepare.util import IndexView, tokens
from lantern.readability import check_folders, check_glossary, folder_dirs

LEVELS = {
    0: "Deterministic baseline (0 LLM calls): clusters, SCC layers, folders, extracted docs, auto-regions",
    1: "Conceptual and architectural map (O(1) calls): project summary, concept tree, flows, layers, folders, glossary",
    2: "File-level understanding (O(files/batch) calls): Level 1 + file notes",
    3: "Public symbols and API (O(files/batch) calls): Level 1 + file and public symbol notes in one pass",
    4: "Code-block region ladders (O(long functions) calls): Level 3 + pre-sliced function section annotations",
}

MAX_REPAIRS = 1  # hard cap on retries per query
VERSION = "1"
DEFAULT_BATCH_TOKENS = 14000
DEFAULT_BATCH_FILES = 8
DEFAULT_FUNC_BATCH_TOKENS = 12000
DEFAULT_CARD_BATCH_TOKENS = 8000
DEFAULT_CARD_BATCH_GROUPS = 6
DEFAULT_MAP_REDUCE_THRESHOLD = 250


def _normalize_citations(text, resolver, context_paths=None):
    """Deterministically upgrade unambiguous short/local [[...]] citations and unwrap broken ones.

    - Valid full citations are preserved unchanged.
    - Short plain-name citations resolving to a single symbol are upgraded to [[qualified|shown]].
    - Unresolved citations that match a symbol inside context_paths are upgraded to
      [[qualified|shown]] (if globally unique) or [[qualified@path|shown]].
    - Still-unresolved citations (template parameters, ambiguous names, non-existent targets)
      are unwrapped to their plain display text so Lantern's mention linker handles them cleanly.
    """
    if not text or not resolver or "[[" not in text:
        return text

    def repl(match):
        raw = match.group(1)
        body, sep, shown = raw.partition("|")
        body = body.strip()
        display = shown.strip() if sep else body
        ref = resolver.resolve(raw)
        if ref.ok and not ref.short:
            return match.group(0)

        # Upgrade unambiguous plain name (including calls:/called-by: prefix)
        if ref.ok and ref.short and ref.target:
            prefix = ""
            for pre in ("calls:", "called-by:"):
                if body.startswith(pre):
                    prefix = pre
                    break
            q = resolver.qualified(ref.target[0])
            if q:
                q_ref = resolver.resolve(prefix + q)
                if q_ref.ok and not q_ref.short:
                    full = prefix + q
                    return f"[[{full}]]" if display == full else f"[[{full}|{display}]]"

        # Try resolving within the current file(s) via name@path
        if context_paths and not body.startswith(NOT_LINES) and "@" not in body:
            q_body = body[:-2] if body.endswith("()") else body
            for p in context_paths:
                cand = f"{q_body}@{p}"
                c_ref = resolver.resolve(cand)
                if c_ref.ok and not c_ref.short:
                    if c_ref.kind == "symbol" and c_ref.target:
                        q = resolver.qualified(c_ref.target[0])
                        if q:
                            q_ref = resolver.resolve(q)
                            if q_ref.ok and not q_ref.short:
                                return f"[[{q}]]" if display == q else f"[[{q}|{display}]]"
                            qp = f"{q}@{p}"
                            qp_ref = resolver.resolve(qp)
                            if qp_ref.ok and not qp_ref.short:
                                return f"[[{qp}]]" if display == qp else f"[[{qp}|{display}]]"
                    return f"[[{cand}]]" if display == cand else f"[[{cand}|{display}]]"

        return display

    return CIT.sub(repl, text)


def _normalize_file_batch_citations(data, resolver):
    """Normalize [[...]] citations across all file and symbol notes in a Level 2/3 response."""
    if not isinstance(data, dict) or not resolver:
        return data
    files = data.get("files")
    if not isinstance(files, list):
        return data
    out_files = []
    for fobj in files:
        if not isinstance(fobj, dict):
            out_files.append(fobj)
            continue
        p = fobj.get("path")
        ctx = [p] if p else None
        nf = dict(fobj)
        if isinstance(nf.get("plain"), str):
            nf["plain"] = _normalize_citations(nf["plain"], resolver, context_paths=ctx)
        if isinstance(nf.get("symbols"), list):
            nsyms = []
            for sobj in nf["symbols"]:
                if isinstance(sobj, dict) and isinstance(sobj.get("plain"), str):
                    ns = dict(sobj)
                    ns["plain"] = _normalize_citations(ns["plain"], resolver, context_paths=ctx)
                    nsyms.append(ns)
                else:
                    nsyms.append(sobj)
            nf["symbols"] = nsyms
        out_files.append(nf)
    out = dict(data)
    out["files"] = out_files
    return out


def _seed_project_info(repo, project_name, existing_proj=None, stats=None):
    """Deterministic project context used by descriptors/cards before L1:project_goals runs."""
    plain = ((existing_proj or {}).get("plain") or "").strip()
    if not plain:
        plain = clean_prose(_readme_summary(repo, project_name, stats or {}))[:400]
    return {"title": (existing_proj or {}).get("title") or project_name, "plain": plain}


def _batch_descriptor_queries(atoms, evidence_by_path, project_info, gs):
    """Pack 4-regime file evidence packets into deterministic batches for the summarizer backend."""
    max_toks = int(gs["descriptor_batch_tokens"])
    max_items = int(gs["descriptor_batch_files"])
    queries = []
    cur = []
    cur_toks = 0
    bidx = 0
    for a in atoms:
        ev_parts = []
        regimes = []
        for f in a["files"]:
            fe = evidence_by_path.get(f) or {}
            regimes.append(fe.get("regime") or "small")
            txt = fe.get("evidence_text") or ""
            ev_parts.append(f"=== {f} [{fe.get('regime')}: {fe.get('regime_why', '')}] ===\n{txt}")
        joined = "\n\n".join(ev_parts)
        max_chars = max_toks * 3
        if len(joined) > max_chars:
            joined = joined[:max_chars] + "\n...[truncated]"
        pkt = {
            "atom_id": a["atom_id"],
            "files": a["files"],
            "class": a["class"],
            "build_targets": a["build_targets"],
            "doc_mentions": a["doc_mentions"],
            "regimes": regimes,
            "evidence": joined,
        }
        pt = tokens(json.dumps(pkt))
        if cur and (len(cur) >= max_items or cur_toks + pt > max_toks):
            bidx += 1
            queries.append(build_file_descriptors_query(f"batch-{bidx:02d}", cur, project_info))
            cur, cur_toks = [], 0
        cur.append(pkt)
        cur_toks += pt
    if cur:
        bidx += 1
        queries.append(build_file_descriptors_query(f"batch-{bidx:02d}", cur, project_info))
    return queries


def _validate_descriptors_batch(data, expected_atom_ids):
    errs = []
    got = {d["atom_id"]: d for d in (data.get("descriptors") or []) if isinstance(d, dict) and "atom_id" in d}
    for aid in expected_atom_ids:
        if aid not in got:
            errs.append(f"missing descriptor for atom_id {aid}")
    for aid in sorted(set(got) - set(expected_atom_ids)):
        errs.append(f"unexpected atom_id {aid}")
    return errs


def _louvain_groups(nodes, weights):
    """Run deterministic Louvain and return list of sorted node lists (one per community)."""
    if not nodes:
        return []
    if not weights:
        return [[n] for n in sorted(nodes)]
    cmap = pkg_evidence.louvain(nodes, weights)
    by_comm = {}
    for node, cid in cmap.items():
        by_comm.setdefault(cid, []).append(node)
    return [sorted(members) for _, members in sorted(by_comm.items())]


def _partition_atoms_sub_louvain(atom_rows, atom_sym_weights, max_tokens=None, max_files=None, atom_map=None):
    """Deterministically split an oversized atom group via sub-Louvain (balanced fallback if disconnected)."""
    def _group_files(rows):
        if atom_map is None:
            return len(rows)
        return sum(len(atom_map.get(r["atom_id"]) or []) for r in rows)

    def _fits(rows):
        if len(rows) <= 1:
            return True
        if max_files is not None and _group_files(rows) > max_files:
            return False
        if max_tokens is not None and tokens(json.dumps(rows)) > max_tokens:
            return False
        return True

    if _fits(atom_rows):
        return [atom_rows]

    by_id = {r["atom_id"]: r for r in atom_rows}
    aids = sorted(by_id)
    aid_set = set(aids)
    sub_w = {}
    for (u, v), w in (atom_sym_weights or {}).items():
        if u in aid_set and v in aid_set and u != v and w > 0:
            a, b = (u, v) if u < v else (v, u)
            sub_w[(a, b)] = sub_w.get((a, b), 0.0) + w

    parts = []
    if sub_w:
        comms = _louvain_groups(aids, sub_w)
        if len(comms) > 1:
            # Pack small communities together while respecting limits
            comms.sort(key=lambda c: (-len(c), c[0]))
            cur = []
            for c in comms:
                c_rows = [by_id[a] for a in c]
                if cur and not _fits(cur + c_rows):
                    parts.append(cur)
                    cur = list(c_rows)
                else:
                    cur.extend(c_rows)
            if cur:
                parts.append(cur)
    if len(parts) <= 1:
        # Balanced deterministic split when Louvain could not separate further
        mid = max(1, len(atom_rows) // 2)
        parts = [atom_rows[:mid], atom_rows[mid:]]

    out = []
    for pt in parts:
        if not pt:
            continue
        if _fits(pt) or len(pt) <= 1:
            out.append(pt)
        else:
            out.extend(_partition_atoms_sub_louvain(pt, atom_sym_weights, max_tokens=max_tokens,
                                                    max_files=max_files, atom_map=atom_map))
    return out


def _cluster_atom_groups(dossier, atoms, descriptors, max_tokens=None, max_files=None,
                         atom_sym_weights=None, atom_map=None):
    """Group atoms by their primary dossier cluster id, pre-splitting oversized clusters via sub-Louvain."""
    file_to_gid = {f["path"]: g["id"] for g in (dossier.get("groups") or []) for f in (g.get("files") or [])}
    by_gid = {}
    for a in atoms:
        gid = file_to_gid.get(a["files"][0]) or "other"
        desc = (descriptors or {}).get(a["atom_id"]) or {}
        row = {
            "atom_id": a["atom_id"],
            "files": a["files"],
            "class": a["class"],
            "build_targets": a["build_targets"],
            "top_symbols": a["top_symbols"][:4],
            "doc_mentions": a["doc_mentions"][:3],
        }
        if desc:
            row["role"] = desc.get("role") or ""
            if desc.get("multi_role"):
                row["multi_role"] = True
        elif a.get("leading_comment"):
            row["leading_comment"] = a["leading_comment"]
        by_gid.setdefault(gid, []).append(row)

    raw_groups = []
    for g in dossier.get("groups") or []:
        if g["id"] in by_gid:
            raw_groups.append((g["id"], g["kind"], by_gid.pop(g["id"])))
    for gid in sorted(by_gid):
        raw_groups.append((gid, "other", by_gid[gid]))

    out = []
    for gid, kind, rows in raw_groups:
        sub_parts = _partition_atoms_sub_louvain(
            rows, atom_sym_weights, max_tokens=max_tokens, max_files=max_files, atom_map=atom_map
        )
        if len(sub_parts) == 1:
            out.append({"id": gid, "kind": kind, "atoms": sub_parts[0]})
        else:
            for idx, sp in enumerate(sub_parts, 1):
                out.append({"id": f"{gid}-p{idx}", "kind": kind, "atoms": sp})
    return out


def _batch_cluster_card_queries(cluster_groups, project_info, max_tokens=DEFAULT_CARD_BATCH_TOKENS,
                                max_groups=DEFAULT_CARD_BATCH_GROUPS):
    """Pack cluster-atom groups into deterministic multi-cluster batches for semantic card/sub-split queries."""
    queries = []
    cur = []
    cur_toks = 0
    bidx = 0
    for g in cluster_groups:
        gt = tokens(json.dumps(g))
        if cur and (len(cur) >= max_groups or cur_toks + gt > max_tokens):
            bidx += 1
            queries.append(build_cluster_cards_batch_query(f"batch-{bidx:02d}", cur, project_info))
            cur, cur_toks = [], 0
        cur.append(g)
        cur_toks += gt
    if cur:
        bidx += 1
        queries.append(build_cluster_cards_batch_query(f"batch-{bidx:02d}", cur, project_info))
    return queries


def _validate_cluster_cards_batch(data, expected_atom_ids):
    errs = []
    seen = {}
    card_ids = set()
    for c in data.get("cards") or []:
        cid = c.get("id")
        if cid in card_ids:
            errs.append(f"duplicate card id {cid!r}")
        card_ids.add(cid)
        for aid in c.get("atom_ids") or []:
            if aid not in set(expected_atom_ids):
                errs.append(f"card {cid!r} lists unknown atom_id {aid}")
            elif aid in seen:
                errs.append(f"atom_id {aid} placed in two cards: {seen[aid]!r} and {cid!r}")
            seen[aid] = cid
    missing = sorted(set(expected_atom_ids) - set(seen))
    if missing:
        errs.append(f"{len(missing)} atom_ids missing from cards: {missing}")
    return errs


def _stale_files(pkg_dir, knowledge_dir, inv, repo=None, level=2, skip_documented=False, cfg=None):
    """Determine stale files from MANIFEST.json --since info plus existing knowledge hashes and depth gaps."""
    stale = set()
    manifest = load_pkg(pkg_dir, "MANIFEST.json")
    since = (manifest.get("since") or {}).get("stale") or {}
    for k in ("files_changed", "files_added", "files_depending_on_them"):
        for p in since.get(k) or []:
            if p in inv:
                stale.add(p)

    # Also check existing knowledge directory for missing, baseline-only, or hash-mismatched file notes/regions
    if knowledge_dir and os.path.isdir(knowledge_dir):
        parts = K.read_dir(knowledge_dir)
        # Pre-load public symbols using the exact same selector as Level 3
        syms_by_file = {}
        if level >= 3:
            syms_by_file, _ = _public_symbols_for_files(pkg_dir, sorted(inv), skip_documented=skip_documented)
        # Pre-load qualifying long functions if checking for missing Level 4 regions
        l4_funcs_by_file = {}
        if level >= 4 and repo:
            index_path = os.path.join(pkg_dir, "index.sqlite")
            if os.path.isfile(index_path):
                for fn in preslice_functions(index_path, repo, files=sorted(inv), cfg=cfg):
                    l4_funcs_by_file.setdefault(fn["path"], []).append(tuple(fn["lines"]))

        for p, meta in inv.items():
            cur_sha = meta.get("sha256") or ""
            doc = parts.get(f"files/{p}.json") or {}
            note = doc.get("note")
            if not note or _is_baseline_or_empty(note):
                stale.add(p)
                continue
            if not _is_reviewed(note) and cur_sha and (not note.get("sha256") or note.get("sha256") != cur_sha):
                stale.add(p)
                continue
            # Check if upgrading to Level 3 needs symbol notes for this file
            if level >= 3 and p in syms_by_file:
                sym_map = doc.get("symbols") or {}
                for d in syms_by_file[p]:
                    sn = sym_map.get(d["key"])
                    if not sn or _is_baseline_or_empty(sn):
                        stale.add(p)
                        break
                if p in stale:
                    continue
            # Check if upgrading to Level 4 needs LLM function regions for this file
            if level >= 4 and p in l4_funcs_by_file:
                existing_llm_ranges = [
                    tuple(r["lines"]) for r in (doc.get("regions") or [])
                    if r.get("kind") == "function" and not _is_baseline_or_empty(r) and len(r.get("lines") or []) == 2
                ]
                for a, b in l4_funcs_by_file[p]:
                    if not any(ra <= a and b <= rb for ra, rb in existing_llm_ranges):
                        stale.add(p)
                        break
                if p in stale:
                    continue
            # Check if any existing non-baseline region hash no longer matches current source lines
            if repo and doc.get("regions"):
                fpath = os.path.join(repo, p)
                if os.path.isfile(fpath):
                    with open(fpath, "rb") as rf:
                        flines = rf.read().decode("utf-8", "replace").split("\n")
                    for r in doc.get("regions") or []:
                        rsha = r.get("sha256")
                        rng = r.get("lines") or []
                        if rsha and len(rng) == 2 and not _is_baseline_or_empty(r) and not _is_reviewed(r):
                            a, b = rng
                            if a < 1 or b > len(flines) or rsha not in reanchor_mod.line_hashes(flines, a, b):
                                stale.add(p)
                                break
    elif not stale:
        # No knowledge dir and no --since: every indexed file needs initial notes
        stale.update(inv)
    return sorted(stale)


def _prepare_incremental_update(pkg_dir, knowledge_dir, repo, inv, log=print):
    """Prepare an existing knowledge directory for incremental --update regeneration.

    1. Re-anchors shifted regions and refreshes comment-only edits without LLM calls.
    2. Prunes files removed from the index from files/, concepts.json, and layers.json.
    3. Places newly added files into the best-matching existing leaf concept and layer
       (by neighbor edge votes, then sibling folder votes) when structure is unchanged.
    """
    summary = {
        "reanchored_regions": 0,
        "reanchored_notes": 0,
        "pruned_files": [],
        "placed_files": [],
        "structure_changed": _structure_changed(pkg_dir, knowledge_dir),
    }
    if not knowledge_dir or not os.path.isdir(knowledge_dir):
        return summary

    index_path = os.path.join(pkg_dir, "index.sqlite")
    # 1. Re-anchor existing notes & regions first so pure line shifts need 0 LLM calls
    try:
        rep = reanchor_mod.reanchor(knowledge_dir, repo, index=index_path, write=True, log=lambda _: None)
        summary["reanchored_regions"] = (
            rep.get("exact", 0) + rep.get("comments", 0) + rep.get("absorbed", 0) + rep.get("window", 0)
        )
        summary["reanchored_notes"] = rep.get("file_notes_refreshed", 0) + rep.get("symbol_notes_refreshed", 0)
    except Exception as exc:
        log(f"warning: reanchor skipped during incremental update: {exc}")

    parts = K.read_dir(knowledge_dir)
    valid_paths = set(inv)
    pruned = set()

    # 2. Prune deleted file docs from knowledge_dir/files/
    for rel in list(parts.keys()):
        if rel.startswith("files/") and rel.endswith(".json"):
            p = rel[6:-5]
            if p not in valid_paths:
                fp = os.path.join(knowledge_dir, rel)
                if os.path.isfile(fp):
                    os.remove(fp)
                parts.pop(rel, None)
                pruned.add(p)

    # Prune deleted members from concepts.json and layers.json
    cdoc = parts.get("concepts.json")
    cons = (cdoc or {}).get("concepts") or []
    cons_dirty = False
    for c in cons:
        old_m = c.get("members") or []
        new_m = [m for m in old_m if m in valid_paths]
        if len(new_m) != len(old_m):
            pruned.update(set(old_m) - set(new_m))
            c["members"] = new_m
            cons_dirty = True

    ldoc = parts.get("layers.json")
    lays = (ldoc or {}).get("layers") or []
    lays_dirty = False
    for lay in lays:
        old_m = lay.get("members") or []
        new_m = [m for m in old_m if m in valid_paths]
        if len(new_m) != len(old_m):
            pruned.update(set(old_m) - set(new_m))
            lay["members"] = new_m
            lays_dirty = True

    summary["pruned_files"] = sorted(pruned)

    # 3. Place newly added files into existing concepts & layers when structure did not change
    if not summary["structure_changed"] and cons:
        placed_in_concepts = {m for c in cons for m in (c.get("members") or [])}
        placed_in_layers = {m for lay in lays for m in (lay.get("members") or [])}
        unplaced_c = sorted(valid_paths - placed_in_concepts)
        unplaced_l = sorted(valid_paths - placed_in_layers)

        if unplaced_c or unplaced_l:
            # Build undirected inter-file adjacency weights from index.sqlite
            adj = {}
            if os.path.isfile(index_path):
                import sqlite3
                con = sqlite3.connect(f"file:{index_path}?mode=ro", uri=True)
                try:
                    row = con.execute("SELECT id FROM commits ORDER BY id DESC LIMIT 1").fetchone()
                    if row:
                        cid = row[0]
                        fmap = {fid: fp for fid, fp in con.execute("SELECT id, path FROM files WHERE commit_id=?", (cid,))}
                        for fa, fb, w in con.execute(
                            "SELECT src_file_id, dst_file_id, COUNT(*) FROM relationships "
                            "WHERE commit_id=? AND src_file_id IS NOT NULL AND dst_file_id IS NOT NULL "
                            "GROUP BY src_file_id, dst_file_id",
                            (cid,),
                        ):
                            pa, pb = fmap.get(fa), fmap.get(fb)
                            if pa and pb and pa != pb:
                                adj.setdefault(pa, {})[pb] = adj.get(pa, {}).get(pb, 0) + w
                                adj.setdefault(pb, {})[pa] = adj.get(pb, {}).get(pa, 0) + w
                finally:
                    con.close()

            def _best_bucket(path, owner_map, fallback_id):
                votes = {}
                for nb, w in (adj.get(path) or {}).items():
                    b = owner_map.get(nb)
                    if b:
                        votes[b] = votes.get(b, 0) + w * 10
                d = os.path.dirname(path)
                for other, b in owner_map.items():
                    if os.path.dirname(other) == d:
                        votes[b] = votes.get(b, 0) + 3
                if not votes and d:
                    top_d = d.split("/")[0]
                    for other, b in owner_map.items():
                        if other.split("/")[0] == top_d:
                            votes[b] = votes.get(b, 0) + 1
                if votes:
                    return max(sorted(votes), key=lambda k: votes[k])
                return fallback_id

            if unplaced_c:
                parent_ids = {c.get("parent") for c in cons if c.get("parent")}
                leaves = [c for c in cons if c.get("id") not in parent_ids] or cons
                populated_leaves = [c for c in leaves if c.get("members")] or leaves
                c_owner = {m: c["id"] for c in cons for m in (c.get("members") or [])}
                c_by_id = {c["id"]: c for c in cons}
                fallback_c = populated_leaves[0]["id"]
                for p in unplaced_c:
                    cid = _best_bucket(p, c_owner, fallback_c)
                    c_by_id[cid].setdefault("members", []).append(p)
                    c_by_id[cid]["members"] = sorted(set(c_by_id[cid]["members"]))
                    c_owner[p] = cid
                    cons_dirty = True

            if unplaced_l and lays:
                l_owner = {m: lay["id"] for lay in lays for m in (lay.get("members") or [])}
                l_by_id = {lay["id"]: lay for lay in lays}
                non_side = [lay for lay in lays if not lay.get("side")]
                fallback_l = (non_side[-1] if non_side else lays[0])["id"]
                for p in unplaced_l:
                    lid = _best_bucket(p, l_owner, fallback_l)
                    l_by_id[lid].setdefault("members", []).append(p)
                    l_by_id[lid]["members"] = sorted(set(l_by_id[lid]["members"]))
                    l_owner[p] = lid
                    lays_dirty = True

            summary["placed_files"] = sorted(set(unplaced_c) | set(unplaced_l))

    if cons_dirty and cdoc is not None:
        with open(os.path.join(knowledge_dir, "concepts.json"), "w", encoding="utf-8") as f:
            f.write(K.dumps(cdoc))
    if lays_dirty and ldoc is not None:
        with open(os.path.join(knowledge_dir, "layers.json"), "w", encoding="utf-8") as f:
            f.write(K.dumps(ldoc))

    if summary["reanchored_regions"] or summary["pruned_files"] or summary["placed_files"]:
        log(f"incremental update: reanchored {summary['reanchored_regions']} regions / {summary['reanchored_notes']} notes, "
            f"pruned {len(summary['pruned_files'])} deleted files, placed {len(summary['placed_files'])} new files")
    return summary


def _structure_changed(pkg_dir, knowledge_dir):
    """True when Level 1 architecture should run (missing/baseline concepts or --since reports structure change)."""
    if not knowledge_dir or not os.path.isdir(knowledge_dir):
        return True
    parts = K.read_dir(knowledge_dir)
    cons = (parts.get("concepts.json") or {}).get("concepts") or []
    if not cons or all(_is_baseline_or_empty(c) for c in cons):
        return True
    manifest = load_pkg(pkg_dir, "MANIFEST.json")
    since = (manifest.get("since") or {}).get("stale")
    if isinstance(since, dict):
        return bool(since.get("structure_changed"))
    return False


def _is_reviewed(item):
    return isinstance(item, dict) and bool((item.get(K.PROV) or {}).get("reviewed"))


def _is_baseline_or_empty(item):
    if not isinstance(item, dict):
        return True
    p = item.get(K.PROV)
    if not isinstance(p, dict):
        return True
    if p.get("reviewed"):
        return False
    m = (p.get("generated_by") or {}).get("model") or ""
    return m in ("", BASELINE_MODEL, "lantern fill-regions")


def _concept_subtree_files(content, concept_id):
    cons, kids, _, _ = packs_mod.concept_tree(content)
    if concept_id not in cons:
        return set()
    out = set()
    stack = [concept_id]
    seen = set()
    while stack:
        cid = stack.pop()
        if cid in seen:
            continue
        seen.add(cid)
        out.update(cons[cid].get("members") or [])
        stack.extend(kids.get(cid, []))
    return out


def select_scope(pkg_dir, knowledge_dir, only=None, repo=None, level=2, skip_documented=False, cfg=None):
    """Resolve --only selector into a sorted list of indexed file paths.

    Supported forms (comma-separated, unioned):
      - None or 'all': all indexed files
      - 'core': non-test, non-generated files (class == 'code')
      - 'top:N%' or 'top:N': top N% or top N files prioritized by tier (production code, auxiliary, generated, tests)
      - 'top-all:N%' or 'top-all:N': raw top N% or top N files by centrality rank across all classes
      - 'concept:<id>': files in concept <id> and its descendants
      - 'layer:<id>': files in layer <id>
      - '<glob>': path glob matched via lantern.globs
    """
    inv_rows = load_pkg(pkg_dir, "skeleton/inventory.json")
    inv = {r["path"]: r for r in inv_rows}
    all_paths = sorted(inv)
    if not only or only.strip().lower() == "all":
        return all_paths

    cent_rows = load_pkg(pkg_dir, "evidence/centrality_files.json")
    cent_by_path = {r["path"]: r for r in cent_rows if r.get("path") in inv}
    ranked_raw = [r["path"] for r in sorted(cent_rows, key=lambda r: (r.get("rank", 999999), r["path"])) if r["path"] in inv]
    ranked_raw_set = set(ranked_raw)
    for p in all_paths:
        if p not in ranked_raw_set:
            ranked_raw.append(p)
    # Tiered ranking for top:N / top:N%: production code before auxiliary scripts, generated, and tests
    from lantern.prepare.util import DEFAULTS as PREP_DEFAULTS, is_auxiliary_path, settings as prep_settings
    ps = prep_settings(cfg) if cfg is not None else PREP_DEFAULTS
    cls_tier = {"code": 0, "generated": 2, "test": 3}

    def _scope_tier(p):
        cls = (inv[p].get("class") or "code")
        if cls != "code":
            return cls_tier.get(cls, 2)
        cr = cent_by_path.get(p) or {}
        is_aux = bool(cr["auxiliary"]) if "auxiliary" in cr else is_auxiliary_path(p, ps)
        return 1 if is_aux else 0

    ranked = sorted(ranked_raw, key=lambda p: (_scope_tier(p), (cent_by_path.get(p) or {}).get("rank", 999999), p))

    content = None
    if knowledge_dir and os.path.isdir(knowledge_dir):
        try:
            content = K.load(knowledge_dir)
        except Exception:
            content = None

    chosen = set()
    globs = []
    for raw_tok in only.split(","):
        tok = raw_tok.strip()
        if not tok:
            continue
        low = tok.lower()
        if low == "all":
            chosen.update(all_paths)
        elif low == "core":
            chosen.update(p for p in all_paths if (inv[p].get("class") or "code") == "code")
        elif low == "stale":
            chosen.update(_stale_files(pkg_dir, knowledge_dir, inv, repo=repo, level=level,
                                       skip_documented=skip_documented, cfg=cfg))
        elif low.startswith("top:") or low.startswith("top-all:"):
            pool = ranked_raw if low.startswith("top-all:") else ranked
            val = tok.split(":", 1)[1].strip()
            if val.endswith("%"):
                pct = max(1.0, min(100.0, float(val[:-1])))
                n = max(1, int((len(pool) * pct + 99.9) // 100))
            else:
                n = max(1, int(val))
            chosen.update(pool[:n])
        elif low.startswith("concept:"):
            cid = tok[8:].strip()
            if content:
                chosen.update(p for p in _concept_subtree_files(content, cid) if p in inv)
        elif low.startswith("layer:"):
            lid = tok[6:].strip()
            if content:
                for l in content.get("layers") or []:
                    if l.get("id") == lid:
                        chosen.update(p for p in (l.get("members") or []) if p in inv)
        else:
            globs.append(tok)

    if globs:
        chosen.update(p for p in all_paths if match_any(p, globs))
    return sorted(chosen)


def _read_lines(repo, path):
    p = os.path.join(repo, path)
    if not os.path.isfile(p):
        return []
    with open(p, "rb") as f:
        return f.read().decode("utf-8", "replace").split("\n")


def _file_group_map(pkg_dir, knowledge_dir):
    """Map each file path -> (group_id, group_title) using knowledge concepts if present, else dossier."""
    if knowledge_dir and os.path.isdir(knowledge_dir):
        try:
            c = K.load(knowledge_dir)
            cons, _, group, _ = packs_mod.concept_tree(c)
            if cons and group:
                return {p: (gids[0], cons[gids[0]].get("title") or gids[0]) for p, gids in group.items() if gids}
        except Exception:
            pass
    dossier = concept_dossier(pkg_dir)
    out = {}
    for g in dossier.get("groups") or []:
        title = g["folders"][0] if g.get("folders") else g["id"]
        for f in g.get("files") or []:
            out[f["path"]] = (g["id"], title)
    return out


def _build_l2_queries(pkg_dir, knowledge_dir, selected_paths, batch_tokens=DEFAULT_BATCH_TOKENS,
                      batch_files=DEFAULT_BATCH_FILES, repo=None, gs=None):
    """Build deterministic Level 2 (file_notes) query batches grouped by concept."""
    inv = {r["path"]: r for r in load_pkg(pkg_dir, "skeleton/inventory.json")}
    rank = {r["path"]: r["rank"] for r in load_pkg(pkg_dir, "evidence/centrality_files.json")}
    decls_by_file = {}
    for d in load_pkg(pkg_dir, "skeleton/declarations.jsonl"):
        decls_by_file.setdefault(d["path"], []).append(d)
    mentions_by_file = {}
    for m in load_pkg(pkg_dir, "docs/mentions.jsonl"):
        if m.get("kind") == "path" and m.get("target") in inv and not _is_process_doc(m.get("doc") or ""):
            mentions_by_file.setdefault(m["target"], []).append(f"{m.get('doc')}:{m.get('line')}")

    # Compute specificity-ranked callers/callees and optional code excerpt for comment-free files
    core_paths = [p for p, r in inv.items() if (r.get("class") or "code") == "code"]
    eps = load_pkg(pkg_dir, "skeleton/entry_points.json")
    ep_files = {e.get("path") for e in eps if isinstance(e, dict) and e.get("path")}
    sig_map = compute_unit_graph_signals(
        pkg_dir, {p: p for p in core_paths}, core_paths, ep_files=ep_files
    ) if core_paths else {"file_callers": {}, "file_callees": {}}
    edge_mass = float((gs or GENERATE_DEFAULTS)["edge_mass"])
    call_toks = int((gs or GENERATE_DEFAULTS)["file_call_tokens"])

    ix_texts = None

    def _post_header_excerpt(path, max_lines=25):
        nonlocal ix_texts
        lines = _read_lines(repo, path) if repo else []
        if not lines:
            if ix_texts is None:
                ix = IndexView(os.path.join(pkg_dir, "index.sqlite"))
                try:
                    ix_texts = {fp: (f.get("text") or "") for fp, f in ix.file_by_path.items()}
                finally:
                    ix.db.close()
            lines = (ix_texts.get(path) or "").split("\n")
        if not lines:
            return ""
        n = len(lines) - (1 if lines and lines[-1] == "" else 0)
        start = 1
        try:
            from lantern import comments as _comments
            sk = (_comments.leading_evidence(lines[:n], path) or {}).get("skipped") or []
            if sk:
                me = max(int(s.get("end") or 0) for s in sk)
                if 1 <= me < n:
                    start = me + 1
        except Exception:
            pass
        end = min(n, start + max_lines - 1)
        return "\n".join(f"{ln}: {lines[ln - 1].rstrip()}" for ln in range(start, end + 1))

    gmap = _file_group_map(pkg_dir, knowledge_dir)
    by_group = {}
    for p in selected_paths:
        gid, gtitle = gmap.get(p, ("other", "Other files"))
        by_group.setdefault((gid, gtitle), []).append(p)

    queries = []
    bidx = 0
    for (gid, gtitle), paths in sorted(by_group.items(), key=lambda kv: (min((rank.get(p, 999999) for p in kv[1]), default=999999), kv[0][0])):
        paths.sort(key=lambda p: (rank.get(p, 999999), p))
        cur, cur_toks = [], 0
        for p in paths:
            meta = inv.get(p) or {}
            raw_decls = decls_by_file.get(p, [])
            non_anon = [d for d in raw_decls if "(anonymous" not in (d.get("qualified_name") or d.get("name") or "")]
            if non_anon:
                top_decls = [f"{d.get('kind')} {d.get('qualified_name') or d.get('name')} {d.get('signature') or ''}".strip()
                             for d in non_anon[:15]]
            else:
                top_decls = [f"{d.get('kind')} {d.get('name') or ''} {d.get('signature') or ''}".strip()
                             for d in raw_decls[:15]]
            lead = clean_prose(meta.get("leading_comment") or "")[:240]
            dm = sorted(set(mentions_by_file.get(p, [])))[:8]
            pkt = {
                "path": p,
                "language": meta.get("language") or "",
                "lines": meta.get("lines") or 0,
                "class": meta.get("class") or "code",
                "leading_comment": lead,
                "declarations": top_decls,
                "doc_mentions": dm,
            }
            if not substantive_doc(lead) and not dm:
                ex = _post_header_excerpt(p, 25)
                if ex:
                    pkt["code_excerpt"] = ex
                clrs = select_by_mass_and_tokens(sig_map["file_callers"].get(p, []), lambda it: it[0],
                                                 edge_mass=edge_mass, min_k=2, max_tokens=call_toks // 2)
                cles = select_by_mass_and_tokens(sig_map["file_callees"].get(p, []), lambda it: it[0],
                                                 edge_mass=edge_mass, min_k=2, max_tokens=call_toks // 2)
                if clrs:
                    pkt["callers"] = clrs
                if cles:
                    pkt["callees"] = cles
            pt = tokens(json.dumps(pkt))
            if cur and (len(cur) >= batch_files or cur_toks + pt > batch_tokens):
                bidx += 1
                queries.append(build_file_notes_query(f"batch-{bidx:03d}-{gid}", gtitle, cur))
                cur, cur_toks = [], 0
            cur.append(pkt)
            cur_toks += pt
        if cur:
            bidx += 1
            queries.append(build_file_notes_query(f"batch-{bidx:03d}-{gid}", gtitle, cur))
    return queries


def _public_symbols_for_files(pkg_dir, selected_paths, skip_documented=False):
    """Return {path: [{key, qualified_name, kind, signature, lines, existing_doc}]} and skipped count."""
    ctx = packs_mod.Context(pkg_dir)
    skipped_doc = 0
    try:
        ix = ctx.ix
        pub = pkg_checks.public_symbols(ctx)
        q_files = {}
        for s in ix.symbols.values():
            q_files.setdefault(s["qualified_name"], set()).add(ix.path(s["file_id"]))

        sel_set = set(selected_paths)
        by_path = {p: [] for p in selected_paths}
        seen_keys = set()
        for q, p, kind in pub:
            if p not in sel_set or not q:
                continue
            key = f"{q}@{p}" if len(q_files.get(q, ())) > 1 else q
            if (p, key) in seen_keys:
                continue
            seen_keys.add((p, key))
            srow = None
            for s in ix.symbols.values():
                if s["qualified_name"] == q and ix.path(s["file_id"]) == p and s["is_defined"]:
                    srow = s
                    break
            if srow is None:
                for s in ix.symbols.values():
                    if s["qualified_name"] == q and ix.path(s["file_id"]) == p:
                        srow = s
                        break
            raw_doc = clean_prose((srow or {}).get("documentation") or (srow or {}).get("doc") or "")
            if skip_documented and substantive_doc(raw_doc, q):
                skipped_doc += 1
                continue
            by_path[p].append({
                "key": key,
                "qualified_name": q,
                "kind": (srow or {}).get("kind") or kind or "",
                "signature": (srow or {}).get("signature") or "",
                "lines": [(srow or {}).get("start_line") or 0, (srow or {}).get("end_line") or 0],
                "existing_doc": raw_doc[:200],
            })
        for p in by_path:
            by_path[p].sort(key=lambda x: (x["lines"][0], x["key"]))
        return by_path, skipped_doc
    finally:
        ctx.ix.db.close()


def _build_l3_queries(pkg_dir, knowledge_dir, repo, selected_paths, skip_documented=False,
                      batch_tokens=DEFAULT_BATCH_TOKENS, batch_files=DEFAULT_BATCH_FILES):
    """Build deterministic Level 3 (file + public symbol notes in one pass) query batches."""
    inv = {r["path"]: r for r in load_pkg(pkg_dir, "skeleton/inventory.json")}
    rank = {r["path"]: r["rank"] for r in load_pkg(pkg_dir, "evidence/centrality_files.json")}
    code_tags = {}
    for t in load_pkg(pkg_dir, "docs/code_tags.jsonl"):
        if t.get("path") and t.get("label"):
            code_tags.setdefault(t["path"], set()).add(t["label"])
    mentions = {}
    for m in load_pkg(pkg_dir, "docs/mentions.jsonl"):
        if m.get("kind") == "path" and m.get("target") in inv and not _is_process_doc(m.get("doc") or ""):
            mentions.setdefault(m["target"], set()).add(f"{m.get('doc')}:{m.get('line')}")

    # Cross-file callers/callees summary (specificity-ranked using site_file_id)
    core_paths = [p for p, r in inv.items() if (r.get("class") or "code") == "code"]
    eps = load_pkg(pkg_dir, "skeleton/entry_points.json")
    ep_files = {e.get("path") for e in eps if isinstance(e, dict) and e.get("path")}
    l3_sig = compute_unit_graph_signals(
        pkg_dir, {p: p for p in core_paths}, core_paths, ep_files=ep_files
    ) if core_paths else {"file_callers": {}, "file_callees": {}}
    callers = {p: [it[0] for it in items[:10]] for p, items in l3_sig["file_callers"].items()}
    callees = {p: [it[0] for it in items[:10]] for p, items in l3_sig["file_callees"].items()}

    syms_by_path, skipped_doc = _public_symbols_for_files(pkg_dir, selected_paths, skip_documented=skip_documented)
    gmap = _file_group_map(pkg_dir, knowledge_dir)
    by_group = {}
    for p in selected_paths:
        gid, gtitle = gmap.get(p, ("other", "Other files"))
        by_group.setdefault((gid, gtitle), []).append(p)

    queries = []
    bidx = 0
    for (gid, gtitle), paths in sorted(by_group.items(), key=lambda kv: (min((rank.get(p, 999999) for p in kv[1]), default=999999), kv[0][0])):
        paths.sort(key=lambda p: (rank.get(p, 999999), p))
        cur, cur_toks = [], 0
        for p in paths:
            lines = _read_lines(repo, p)
            # Number lines and cap huge single files cleanly while preserving public symbol lines
            numbered = [f"{i}: {ln}" for i, ln in enumerate(lines, 1)]
            source_text = "\n".join(numbered)
            max_chars = batch_tokens * 3
            if len(source_text) > max_chars:
                source_text = source_text[:max_chars] + "\n...[truncated]"
            pkt = {
                "path": p,
                "language": (inv.get(p) or {}).get("language") or "",
                "symbols_needed": syms_by_path.get(p, []),
                "callers": sorted(callers.get(p, ()))[:10],
                "callees": sorted(callees.get(p, ()))[:10],
                "math_tags": sorted(code_tags.get(p, ()))[:12],
                "doc_mentions": sorted(mentions.get(p, ()))[:6],
                "source": source_text,
            }
            pt = tokens(json.dumps(pkt))
            if cur and (len(cur) >= batch_files or cur_toks + pt > batch_tokens):
                bidx += 1
                queries.append(build_file_symbol_notes_query(f"batch-{bidx:03d}-{gid}", gtitle, cur))
                cur, cur_toks = [], 0
            cur.append(pkt)
            cur_toks += pt
        if cur:
            bidx += 1
            queries.append(build_file_symbol_notes_query(f"batch-{bidx:03d}-{gid}", gtitle, cur))
    return queries, skipped_doc


def _build_l4_queries(pkg_dir, repo, selected_paths, cfg=None,
                      batch_tokens=DEFAULT_FUNC_BATCH_TOKENS, max_funcs_per_batch=6):
    """Build deterministic Level 4 (pre-sliced function regions) query batches."""
    index_path = os.path.join(pkg_dir, "index.sqlite")
    sliced = preslice_functions(index_path, repo, files=selected_paths, cfg=cfg)
    code_tags = {}
    for t in load_pkg(pkg_dir, "docs/code_tags.jsonl"):
        if t.get("path") and t.get("label"):
            code_tags.setdefault(t["path"], []).append((t.get("line") or 0, t["label"]))

    lines_cache = {}
    queries = []
    cur, cur_toks = [], 0
    bidx = 0
    for fn in sliced:
        p = fn["path"]
        if p not in lines_cache:
            lines_cache[p] = _read_lines(repo, p)
        flines = lines_cache[p]
        a, b = fn["lines"]
        numbered = "\n".join(f"{ln}: {flines[ln - 1]}" for ln in range(a, min(b, len(flines)) + 1))
        fn_tags = sorted({lbl for ln, lbl in code_tags.get(p, []) if a <= ln <= b})
        pkt = {
            "path": p,
            "symbol": fn["symbol"],
            "signature": fn["signature"],
            "lines": [a, b],
            "math_tags": fn_tags,
            "proposed_sections": fn["sections"],
            "source": numbered,
        }
        pt = tokens(json.dumps(pkt))
        if cur and (len(cur) >= max_funcs_per_batch or cur_toks + pt > batch_tokens):
            bidx += 1
            queries.append(build_function_regions_query(f"funcs-{bidx:03d}", cur))
            cur, cur_toks = [], 0
        cur.append(pkt)
        cur_toks += pt
    if cur:
        bidx += 1
        queries.append(build_function_regions_query(f"funcs-{bidx:03d}", cur))
    return queries, sliced


# ---- Domain validators per query kind ----

def _clean_side_label(raw_label):
    """Turn a folder/group slug into plain prose with no '/' characters (satisfies Gate 5)."""
    parts = [p.replace("_", " ").replace("-", " ").strip() for p in str(raw_label).split("/") if p and p != "."]
    return " ".join(parts).strip() or "root"


def _bucket_side_groups(named_groups, max_children=9, max_files=40):
    """Split oversized groups > max_files and merge small groups down to <= max_children cleanly."""
    # First split any single group > max_files into balanced chunks <= max_files
    split_groups = []
    for label, files in sorted(named_groups, key=lambda x: x[0]):
        fs = sorted(files)
        if len(fs) <= max_files:
            split_groups.append((label, fs))
        else:
            n_parts = (len(fs) + max_files - 1) // max_files
            sz = (len(fs) + n_parts - 1) // n_parts
            for i in range(n_parts):
                chunk = fs[i * sz:(i + 1) * sz]
                if chunk:
                    split_groups.append((f"{label} part {i + 1}", chunk))

    if len(split_groups) <= max_children:
        return [(lbl, fs, None) for lbl, fs in split_groups]

    # When total files <= max_children * max_files, try packing whole groups into <= max_children leaves <= max_files
    total_files = sum(len(fs) for _, fs in split_groups)
    if total_files <= max_children * max_files:
        bins = [[] for _ in range(max_children)]
        bin_labels = [[] for _ in range(max_children)]
        ok = True
        for lbl, fs in sorted(split_groups, key=lambda x: (-len(x[1]), x[0])):
            best = min(range(max_children), key=lambda i: (len(bins[i]) + len(fs) > max_files, len(bins[i]), i))
            if len(bins[best]) + len(fs) > max_files:
                ok = False
                break
            bins[best].extend(fs)
            bin_labels[best].append(lbl)
        if ok:
            out = []
            for idx, (lbls, fs) in enumerate(zip(bin_labels, bins), 1):
                if not fs:
                    continue
                name = lbls[0] if len(lbls) == 1 else f"group {idx}"
                out.append((name, sorted(fs), None))
            if len(out) >= 2:
                return out

    # Otherwise create balanced 2-level sub-buckets (2..max_children groups, each holding >= 2 items)
    n_buckets = max(2, min(max_children, len(split_groups) // 2))
    q, rem = divmod(len(split_groups), n_buckets)
    out = []
    pos = 0
    for bidx in range(n_buckets):
        sz = q + (1 if bidx < rem else 0)
        sub = split_groups[pos:pos + sz]
        pos += sz
        sub_norm = _bucket_side_groups(sub, max_children=max_children, max_files=max_files)
        if len(sub_norm) == 1 and sub_norm[0][2] is None:
            out.append(sub_norm[0])
        else:
            out.append((f"suite {bidx + 1}", [], sub_norm))
    return out


def _attach_side_concepts(res_c, side_atoms, base_id, base_title, kind_noun, max_children=9, max_files=40):
    """Deterministically attach a side subtree (tests or generated) respecting Gate 2 and Gate 5."""
    side_files = sorted(f for a in side_atoms for f in a["files"])
    if not side_files or not res_c or not res_c.get("concepts"):
        return res_c
    concepts = [dict(c) for c in res_c["concepts"]]
    flows = list(res_c.get("flows") or [])
    existing_ids = {c["id"] for c in concepts}
    roots = [c for c in concepts if c.get("parent") is None]
    root = roots[0] if roots else concepts[0]
    root_id = root["id"]

    # If root currently holds direct members, move them into a 'core' leaf child so root stays a non-leaf
    if root.get("members"):
        core_id = "core"
        while core_id in existing_ids:
            core_id += "-code"
        existing_ids.add(core_id)
        concepts.append({
            "id": core_id,
            "title": "Core implementation",
            "parent": root_id,
            "order": 0,
            "kind": None,
            "plain": f"Core source files implementing primary behavior ({len(root['members'])} files).",
            "members": list(root["members"]),
        })
        root["members"] = []

    next_ord = max((int(c.get("order") or 0) for c in concepts if c.get("parent") == root_id), default=-1) + 1
    by_folder = {}
    for f in side_files:
        fld = f.rsplit("/", 1)[0] if "/" in f else "."
        by_folder.setdefault(_clean_side_label(fld), []).append(f)

    tid = base_id
    while tid in existing_ids:
        tid += "-suite"
    existing_ids.add(tid)

    if len(side_files) <= max_files and (len(by_folder) <= 1 or len(side_files) <= 12):
        concepts.append({
            "id": tid, "title": base_title, "parent": root_id, "order": next_ord, "kind": None, "side": True,
            "plain": f"{base_title} holding {len(side_files)} {kind_noun} files.",
            "members": side_files,
        })
        return {"concepts": concepts, "flows": flows}

    concepts.append({
        "id": tid, "title": base_title, "parent": root_id, "order": next_ord, "kind": None, "side": True,
        "plain": f"{base_title} covering {len(side_files)} {kind_noun} files organized into cohesive groups.",
        "members": [],
    })

    buckets = _bucket_side_groups(list(by_folder.items()), max_children=max_children, max_files=max_files)

    def _emit(parent_id, items):
        for idx, (lbl, fs, kids) in enumerate(items):
            slug = re.sub(r"[^a-z0-9]+", "-", lbl.lower()).strip("-") or f"group-{idx + 1}"
            cid = f"{parent_id}-{slug}"
            while cid in existing_ids:
                cid += f"-{idx + 1}"
            existing_ids.add(cid)
            clean_t = f"{base_title}: {lbl}"
            if kids:
                concepts.append({
                    "id": cid, "title": clean_t, "parent": parent_id, "order": idx, "kind": None, "side": True,
                    "plain": f"Grouped {kind_noun} modules for {lbl}.",
                    "members": [],
                })
                _emit(cid, kids)
            else:
                concepts.append({
                    "id": cid, "title": clean_t, "parent": parent_id, "order": idx, "kind": None, "side": True,
                    "plain": f"Collection of {len(fs)} {kind_noun} files covering {lbl}.",
                    "members": sorted(fs),
                })

    _emit(tid, buckets)
    return {"concepts": concepts, "flows": flows}


def _attach_test_concepts(res_c, test_atoms, max_files=40):
    """Deterministically attach test files under a Gate-compliant 'tests' side subtree."""
    return _attach_side_concepts(res_c, test_atoms, "tests", "Tests", "automated test",
                                 max_children=9, max_files=max_files)


def _attach_generated_concepts(res_c, gen_atoms, max_files=40):
    """Deterministically attach generated files under a Gate-compliant 'generated' side subtree."""
    return _attach_side_concepts(res_c, gen_atoms, "generated", "Generated code", "generated",
                                 max_children=9, max_files=max_files)


def _expand_concept_atoms(data, atom_map):
    """Expand integer atom_ids on leaf concepts into exact sorted file path lists."""
    out_concepts = []
    for c in data.get("concepts") or []:
        members = []
        for aid in c.get("atom_ids") or []:
            members.extend(atom_map.get(aid) or [])
        out_concepts.append({
            "id": c["id"],
            "title": c["title"],
            "parent": c["parent"],
            "order": c["order"],
            "kind": c.get("kind"),
            "plain": c["plain"],
            "members": sorted(set(members)),
        })
    return {"concepts": out_concepts, "flows": data.get("flows") or []}


def _validate_concept_atoms(data, atom_map):
    errs = []
    cons = {c["id"]: c for c in data.get("concepts") or [] if isinstance(c, dict) and c.get("id")}
    if len(cons) != len(data.get("concepts") or []):
        errs.append("duplicate or empty concept id")
    children = {}
    for c in cons.values():
        p = c.get("parent")
        if p is not None and p not in cons:
            errs.append(f"concept {c['id']} has unknown parent {p!r}")
        children.setdefault(p, []).append(c["id"])
        k = c.get("kind")
        if k is not None and k != "program":
            errs.append(f"concept {c['id']}: kind must be 'program' or null, got {k!r}")
    seen = {}
    for c in cons.values():
        if c["id"] in children and c.get("atom_ids"):
            errs.append(f"non-leaf concept {c['id']} must have atom_ids=[]")
        for aid in c.get("atom_ids") or []:
            if aid not in atom_map:
                errs.append(f"concept {c['id']} lists unknown atom_id {aid}")
            elif aid in seen:
                errs.append(f"atom_id {aid} placed in two concepts: {seen[aid]} and {c['id']}")
            seen[aid] = c["id"]
    missing = sorted(set(atom_map) - set(seen))
    if missing:
        errs.append(f"{len(missing)} atom_ids missing from leaf concepts: {missing}")
    for fl in data.get("flows") or []:
        if fl.get("from") not in cons or fl.get("to") not in cons:
            errs.append(f"flow {fl.get('from')} -> {fl.get('to')} names unknown concept")
    return errs


def _expand_concept_cards(data, card_atom_map, atom_map):
    """Expand group_ids (card ids) -> atom_ids -> exact file paths."""
    out_concepts = []
    for c in data.get("concepts") or []:
        members = []
        for cid in c.get("group_ids") or []:
            for aid in card_atom_map.get(cid) or []:
                members.extend(atom_map.get(aid) or [])
        out_concepts.append({
            "id": c["id"],
            "title": c["title"],
            "parent": c["parent"],
            "order": c["order"],
            "kind": c.get("kind"),
            "plain": c["plain"],
            "members": sorted(set(members)),
        })
    return {"concepts": out_concepts, "flows": data.get("flows") or []}


def _validate_concept_cards(data, group_map):
    errs = []
    cons = {c["id"]: c for c in data.get("concepts") or [] if isinstance(c, dict) and c.get("id")}
    if len(cons) != len(data.get("concepts") or []):
        errs.append("duplicate or empty concept id")
    children = {}
    for c in cons.values():
        p = c.get("parent")
        if p is not None and p not in cons:
            errs.append(f"concept {c['id']} has unknown parent {p!r}")
        children.setdefault(p, []).append(c["id"])
    seen = {}
    for c in cons.values():
        if c["id"] in children and c.get("group_ids"):
            errs.append(f"non-leaf concept {c['id']} must have group_ids=[]")
        for gid in c.get("group_ids") or []:
            if gid not in group_map:
                errs.append(f"concept {c['id']} lists unknown group_id {gid!r}")
            elif gid in seen:
                errs.append(f"group_id {gid!r} placed in two concepts: {seen[gid]} and {c['id']}")
            seen[gid] = c["id"]
    missing = sorted(set(group_map) - set(seen))
    if missing:
        errs.append(f"{len(missing)} cluster group_ids missing from leaf concepts (e.g. {', '.join(missing[:6])})")
    for fl in data.get("flows") or []:
        if fl.get("from") not in cons or fl.get("to") not in cons:
            errs.append(f"flow {fl.get('from')} -> {fl.get('to')} names unknown concept")
    return errs


def _expand_layer_bands(data, band_map):
    """Expand band_ids on layers into exact members file lists."""
    out_layers = []
    for l in data.get("layers") or []:
        members = []
        for bid in l.get("band_ids") or []:
            members.extend(band_map.get(bid) or [])
        out_layers.append({
            "id": l["id"],
            "title": l["title"],
            "order": l["order"],
            "plain": l["plain"],
            "members": sorted(set(members)),
            "side": bool(l.get("side")),
        })
    return {"layers": out_layers, "folders": data.get("folders") or []}


def _validate_layer_bands(data, band_map, expected_files, expected_folders, external):
    errs = []
    seen = {}
    main_band_spans = []
    for l in data.get("layers") or []:
        lid = l.get("id")
        band_nums = []
        for bid in l.get("band_ids") or []:
            if bid not in band_map:
                errs.append(f"layer {lid} lists unknown band_id {bid!r}")
            elif bid in seen:
                errs.append(f"band_id {bid!r} placed in two layers: {seen[bid]} and {lid}")
            seen[bid] = lid
            if not l.get("side") and isinstance(bid, str) and bid.startswith("band-"):
                try:
                    band_nums.append(int(bid.split("-", 1)[1]))
                except ValueError:
                    pass
        if not l.get("side") and band_nums:
            main_band_spans.append((l.get("order", 0), lid, min(band_nums), max(band_nums)))
    missing = sorted(set(band_map) - set(seen))
    if missing:
        errs.append(f"missing band_ids: {', '.join(missing)}")
    # Ensure non-side layers preserve monotonic topological band ordering (prevents layer breaks)
    main_band_spans.sort(key=lambda x: x[0])
    for i in range(len(main_band_spans) - 1):
        ord_a, lid_a, _, max_a = main_band_spans[i]
        ord_b, lid_b, min_b, _ = main_band_spans[i + 1]
        if max_a >= min_b:
            errs.append(
                f"layer order breaks topological band order: layer {lid_a!r} (order {ord_a}, max band-{max_a}) "
                f"must sit strictly above layer {lid_b!r} (order {ord_b}, min band-{min_b})"
            )
    if not errs:
        expanded = _expand_layer_bands(data, band_map)
        errs.extend(_validate_layers_folders(expanded, expected_files, expected_folders, external))
    return errs


def _validate_concept_tree(data, expected_files):
    errs = []
    cons = {c["id"]: c for c in data.get("concepts") or [] if isinstance(c, dict) and c.get("id")}
    if len(cons) != len(data.get("concepts") or []):
        errs.append("duplicate or empty concept id")
    children = {}
    for c in cons.values():
        p = c.get("parent")
        if p is not None and p not in cons:
            errs.append(f"concept {c['id']} has unknown parent {p!r}")
        children.setdefault(p, []).append(c["id"])
        k = c.get("kind")
        if k is not None and k != "program":
            errs.append(f"concept {c['id']}: kind must be 'program' or null, got {k!r}")
    seen = {}
    exp_set = set(expected_files)
    for c in cons.values():
        if c["id"] in children and c.get("members"):
            errs.append(f"non-leaf concept {c['id']} must have members=[]")
        for f in c.get("members") or []:
            if f not in exp_set:
                errs.append(f"concept {c['id']} lists unknown file {f!r}")
            elif f in seen:
                errs.append(f"file {f!r} placed in two concepts: {seen[f]} and {c['id']}")
            seen[f] = c["id"]
    missing = sorted(exp_set - set(seen))
    if missing:
        errs.append(f"{len(missing)} indexed files missing from leaf concepts: {', '.join(missing)}")
    for fl in data.get("flows") or []:
        if fl.get("from") not in cons or fl.get("to") not in cons:
            errs.append(f"flow {fl.get('from')} -> {fl.get('to')} names unknown concept")
    return errs


def _validate_layers_folders(data, expected_files, expected_folders, external):
    errs = []
    layers = data.get("layers") or []
    ids = set()
    main_orders = []
    seen = {}
    exp_set = set(expected_files)
    for l in layers:
        lid = l.get("id")
        if lid in ids:
            errs.append(f"duplicate layer id {lid!r}")
        ids.add(lid)
        if not l.get("side"):
            main_orders.append(l.get("order"))
        for f in l.get("members") or []:
            if f not in exp_set:
                errs.append(f"layer {lid} lists unknown file {f!r}")
            elif f in seen:
                errs.append(f"file {f!r} in two layers: {seen[f]} and {lid}")
            seen[f] = lid
    if len(main_orders) != len(set(main_orders)):
        errs.append("non-side layers must have distinct integer orders")
    missing = sorted(exp_set - set(seen))
    if missing:
        errs.append(f"{len(missing)} indexed files missing from layers (e.g. {', '.join(missing[:6])})")
    # Validate folders via check_folders (attach temporary provenance)
    fd_tmp = {"format": 1, "folders": [
        {**x, "provenance": K.provenance("check", "check", "1", "2026-01-01")}
        for x in (data.get("folders") or [])
    ]}
    errs.extend(check_folders(fd_tmp, expected_files))
    return errs


def _validate_glossary(data):
    gl_tmp = {"format": 1, "terms": [
        {**t, "provenance": K.provenance("check", "check", "1", "2026-01-01")}
        for t in (data.get("terms") or [])
    ]}
    return check_glossary(gl_tmp)


def _validate_file_batch(data, expected_paths, expected_symbols=None, resolver=None):
    errs = []
    got = {f["path"]: f for f in (data.get("files") or []) if isinstance(f, dict) and f.get("path")}
    for p in expected_paths:
        if p not in got:
            errs.append(f"missing file note for {p!r}")
    for p, fobj in got.items():
        if p not in set(expected_paths):
            errs.append(f"unexpected file path {p!r}")
            continue
        if resolver:
            for m in CIT.finditer(fobj.get("plain") or ""):
                ref = resolver.resolve(m.group(1))
                if not ref.ok or ref.short:
                    errs.append(f"file {p}: unresolved citation [[{m.group(1)}]]: {ref.why}")
        if expected_symbols is not None:
            want_keys = expected_symbols.get(p) or []
            got_syms = {s["key"]: s for s in (fobj.get("symbols") or []) if isinstance(s, dict) and s.get("key")}
            for k in want_keys:
                if k not in got_syms:
                    errs.append(f"file {p}: missing symbol note for {k!r}")
            for k, sobj in got_syms.items():
                if k not in set(want_keys):
                    errs.append(f"file {p}: unexpected symbol key {k!r}")
                elif resolver:
                    for m in CIT.finditer(sobj.get("plain") or ""):
                        ref = resolver.resolve(m.group(1))
                        if not ref.ok or ref.short:
                            errs.append(f"symbol {k}: unresolved citation [[{m.group(1)}]]: {ref.why}")
    return errs


def _validate_region_batch(data, expected_funcs):
    errs = []
    exp_map = {(f["path"], tuple(f["lines"])): f for f in expected_funcs}
    got_keys = set()
    for fn in data.get("functions") or []:
        key = (fn.get("path"), tuple(fn.get("lines") or ()))
        if key not in exp_map:
            errs.append(f"unexpected function range {fn.get('path')}:{fn.get('lines')}")
            continue
        got_keys.add(key)
        a, b = key[1]
        secs = sorted(fn.get("sections") or [], key=lambda s: s["lines"][0])
        if len(secs) < 2:
            errs.append(f"{fn['path']}:{a}-{b}: needs at least 2 sections")
            continue
        pos = a
        for s in secs:
            sa, sb = s["lines"]
            if sa != pos or sb < sa or sb > b:
                errs.append(f"{fn['path']}:{a}-{b}: section [{sa}, {sb}] breaks contiguous tiling at line {pos}")
                break
            pos = sb + 1
        if pos != b + 1:
            errs.append(f"{fn['path']}:{a}-{b}: sections end at {pos - 1}, expected {b}")
    for key in sorted(set(exp_map) - got_keys):
        errs.append(f"missing function regions for {key[0]}:{key[1][0]}-{key[1][1]}")
    return errs


# ---- Query execution helper (cache + strict max-1 repair) ----

def _enrich_cards_with_graph(cards, core_atom_map, inv, pkg_dir, layer_draft, gs, atom_sym_weights=None):
    """Split any card > leaf_max_files via sub-Louvain and attach specificity-weighted symbol+type graph signals."""
    max_files = int(gs["leaf_max_files"])
    split_cards = []
    used_ids = set()
    for card in cards:
        aids = list(card.get("atom_ids") or [])
        n_files = sum(len(core_atom_map.get(a) or []) for a in aids)
        if n_files <= max_files or len(aids) <= 1:
            cid = str(card["id"])
            while cid in used_ids:
                cid += "-x"
            used_ids.add(cid)
            split_cards.append(dict(card, id=cid, atom_ids=aids))
        else:
            rows = [{"atom_id": a} for a in aids]
            parts = _partition_atoms_sub_louvain(rows, atom_sym_weights, max_files=max_files, atom_map=core_atom_map)
            for idx, pt in enumerate(parts, 1):
                cid = f"{card['id']}-s{idx}"
                while cid in used_ids:
                    cid += "-x"
                used_ids.add(cid)
                title = f"{card['title']} ({idx})" if len(parts) > 1 else card["title"]
                split_cards.append(dict(card, id=cid, title=title, atom_ids=[r["atom_id"] for r in pt]))

    path_to_card = {}
    core_paths = []
    for c in split_cards:
        for aid in c["atom_ids"]:
            for fp in core_atom_map.get(aid) or []:
                path_to_card[fp] = c["id"]
                core_paths.append(fp)

    eps = load_pkg(pkg_dir, "skeleton/entry_points.json")
    ep_files = {e.get("path") for e in eps if isinstance(e, dict) and e.get("path")}
    ep_by_file = {}
    for e in eps if isinstance(eps, list) else []:
        if isinstance(e, dict) and e.get("path"):
            ep_by_file.setdefault(e["path"], []).append(e.get("name") or e.get("symbol") or "main")

    file_band = {}
    for b in (layer_draft or {}).get("bands") or []:
        for fp in b.get("members") or []:
            file_band[fp] = b["order"]

    # Distinctive external libraries per card via IDF across cards
    ext_ev = (layer_draft or {}).get("external_evidence") or {}
    ext_by_card = {}
    ext_df = {}
    for lib, sample_files in ext_ev.items():
        for fp in sample_files or []:
            cid = path_to_card.get(fp)
            if cid:
                ext_by_card.setdefault(cid, set()).add(lib)
                ext_df.setdefault(lib, set()).add(cid)

    sig = compute_unit_graph_signals(pkg_dir, path_to_card, core_paths, ep_files=ep_files) if core_paths else {
        "out_edges": {}, "in_edges": {}, "crossing_types": {}, "sym_weights": {},
    }
    edge_mass = float(gs["edge_mass"])
    card_toks = int(gs["card_edge_tokens"])
    n_cards = max(1, len(split_cards))

    for c in split_cards:
        cid = c["id"]
        files = [fp for aid in c["atom_ids"] for fp in (core_atom_map.get(aid) or [])]
        c["file_count"] = len(files)
        langs = sorted({(inv.get(fp) or {}).get("language") or "" for fp in files} - {""})
        if langs:
            c["languages"] = langs
        bands = [file_band[fp] for fp in files if fp in file_band]
        if bands:
            c["band"] = min(bands)
        targs = sorted({t for fp in files for t in ((inv.get(fp) or {}).get("targets") or [])})
        if targs:
            c["build_targets"] = targs[:3]
        c_eps = sorted({nm for fp in files for nm in ep_by_file.get(fp, [])})
        if c_eps:
            c["entry_points"] = c_eps[:3]
        calls_list = select_by_mass_and_tokens(
            sig["out_edges"].get(cid, []),
            lambda it: f"{it[0]} ({int(round(it[2]))})",
            edge_mass=edge_mass, min_k=2, max_tokens=card_toks // 2 if card_toks > 0 else 0,
        )
        cby_list = select_by_mass_and_tokens(
            sig["in_edges"].get(cid, []),
            lambda it: f"{it[0]} ({int(round(it[2]))})",
            edge_mass=edge_mass, min_k=2, max_tokens=card_toks // 2 if card_toks > 0 else 0,
        )
        if calls_list:
            c["calls_cards"] = calls_list
        if cby_list:
            c["called_by_cards"] = cby_list
        ctypes = select_by_mass_and_tokens(
            sig["crossing_types"].get(cid, []),
            lambda it: it[0],
            edge_mass=edge_mass, min_k=2, max_tokens=40,
        )
        if ctypes:
            c["crossing_types"] = ctypes
        # Keep distinctive external libs (appearing in <= 40% of cards)
        dist_libs = [
            lib for lib in sorted(ext_by_card.get(cid, ()))
            if len(ext_df.get(lib, ())) <= max(2, int(n_cards * 0.4))
        ]
        if dist_libs:
            c["external_libs"] = dist_libs[:3]

    return split_cards, sig


def _execute_query(qspec, backend, cache, validator, stats, log=None, normalizer=None, missing_context_fn=None):
    """Execute one stateless query with cache lookup, schema + domain check, and at most 1 repair."""
    model = backend.model_for(qspec.tier)
    ckey = cache.key_for(qspec.kind, qspec.system, qspec.prompt, qspec.schema, backend.name, model)
    cached = cache.get(ckey)
    if cached is not None:
        stats["cache_hits"] += 1
        if log:
            log(f"  {qspec.id}: cached ({model or backend.name})")
        res = cached["result"]
        if normalizer:
            res = normalizer(res)
        return res, cached.get("usage") or {"model": model or backend.name}, []

    t0 = time.monotonic()
    stats["llm_calls"] += 1
    raw, usage = backend.call(qspec.system, qspec.prompt, qspec.schema, tier=qspec.tier, model=model)
    raw = sanitize_dashes(raw)
    if normalizer:
        raw = normalizer(raw)
    stats["input_tokens"] += int(usage.get("input_tokens") or qspec.input_tokens)
    stats["output_tokens"] += int(usage.get("output_tokens") or 0)

    errs = validate_json(raw, qspec.schema)
    if not errs and validator:
        errs = validator(raw)

    repaired = False
    if errs and MAX_REPAIRS > 0:
        repaired = True
        stats["repairs"] += 1
        stats["llm_calls"] += 1
        miss_ctx = missing_context_fn(raw, errs) if missing_context_fn else None
        rprompt = build_repair_prompt(qspec.prompt, raw, errs, missing_context=miss_ctx)
        raw2, usage2 = backend.call(qspec.system, rprompt, qspec.schema, tier=qspec.tier, model=model)
        raw2 = sanitize_dashes(raw2)
        if normalizer:
            raw2 = normalizer(raw2)
        stats["input_tokens"] += int(usage2.get("input_tokens") or tokens(rprompt))
        stats["output_tokens"] += int(usage2.get("output_tokens") or 0)
        errs2 = validate_json(raw2, qspec.schema)
        if not errs2 and validator:
            errs2 = validator(raw2)
        if len(errs2) <= len(errs):
            raw, usage, errs = raw2, usage2, errs2

    elapsed = time.monotonic() - t0
    if not errs:
        cache.put(ckey, raw, usage)
    if log:
        status = "ok" if not errs else f"finding ({len(errs)} err)"
        rep_tag = ", repaired" if repaired and not errs else (", after repair" if repaired else "")
        log(f"  {qspec.id}: {status}{rep_tag} ({elapsed:.1f}s, {usage.get('model') or model or backend.name})")
    return raw, usage, errs


# ---- Pass B: Unified Top-Down Multi-Stage Reduce & Gate-4-Verified Flows ----

def _first_sentence(text, max_chars=110):
    s = clean_prose(text or "")
    if not s:
        return ""
    m = re.search(r"^(.+?[.!?])(?:\s|$)", s)
    sent = m.group(1) if m else s
    if len(sent) > max_chars:
        return sent[:max_chars - 3].rstrip() + "..."
    return sent


def _slug_unique(raw_id, used_ids, fallback_prefix="group"):
    slug = re.sub(r"[^a-z0-9_.-]+", "-", str(raw_id or "").lower()).strip("-._")
    if not slug or not slug[0].isalnum():
        slug = fallback_prefix
    cand = slug
    i = 2
    while cand in used_ids:
        cand = f"{slug}-{i}"
        i += 1
    used_ids.add(cand)
    return cand


def _coarsen_cards_for_skeleton(cards, sym_weights, max_tokens):
    """Format cards into compact 1-line overview strings bounded by max_tokens (coarsening via Louvain if needed)."""
    def _fmt_full(c):
        parts = [f"{c['id']}: {c['title']} ({c.get('file_count', 1)}f"]
        if c.get("band") is not None:
            parts[0] += f", b{c['band']}"
        parts[0] += ")"
        role1 = _first_sentence(c.get("role") or "", 110)
        if role1:
            parts.append(f"- {role1}")
        if c.get("crossing_types"):
            parts.append(f"[types: {', '.join(c['crossing_types'][:3])}]")
        if c.get("build_targets"):
            parts.append(f"[targets: {', '.join(c['build_targets'][:2])}]")
        if c.get("entry_points"):
            parts.append(f"[entry: {', '.join(c['entry_points'][:2])}]")
        return " ".join(parts)

    def _fmt_terse(c):
        parts = [f"{c['id']}: {c['title']} ({c.get('file_count', 1)}f"]
        if c.get("band") is not None:
            parts[0] += f", b{c['band']}"
        parts[0] += ")"
        if c.get("crossing_types"):
            parts.append(f"[types: {', '.join(c['crossing_types'][:2])}]")
        if c.get("calls_cards"):
            parts.append(f"[calls: {', '.join(c['calls_cards'][:2])}]")
        return " ".join(parts)

    lines = [_fmt_full(c) for c in cards]
    if tokens("\n".join(lines)) <= max_tokens:
        return lines

    lines = [_fmt_terse(c) for c in cards]
    if tokens("\n".join(lines)) <= max_tokens:
        return lines

    # Coarsen into super-cards via symmetrized Louvain + greedy merge (soft build_targets preference)
    by_id = {c["id"]: c for c in cards}
    cids = [c["id"] for c in cards]
    cid_set = set(cids)

    def _targets_compatible(u, v):
        tu = set(by_id[u].get("build_targets") or [])
        tv = set(by_id[v].get("build_targets") or [])
        return (not tu) or (not tv) or bool(tu & tv)

    def _super_lines(groups):
        out = []
        for idx, grp in enumerate(groups, 1):
            n_files = sum(by_id[g].get("file_count", 1) for g in grp)
            titles = [by_id[g]["title"] for g in grp[:4]]
            more = f" +{len(grp) - 4} more" if len(grp) > 4 else ""
            ctypes = []
            for g in grp:
                for t in by_id[g].get("crossing_types") or []:
                    if t not in ctypes:
                        ctypes.append(t)
                    if len(ctypes) >= 3:
                        break
                if len(ctypes) >= 3:
                    break
            line = f"sc-{idx}: {'; '.join(titles)}{more} ({len(grp)} cards, {n_files}f)"
            if ctypes:
                line += f" [types: {', '.join(ctypes)}]"
            out.append(line)
        return out

    def _run_coarsen(soft_targets):
        sub_w = {}
        for (u, v), w in (sym_weights or {}).items():
            if u in cid_set and v in cid_set and u != v and w > 0:
                if soft_targets and not _targets_compatible(u, v):
                    continue
                a, b = (u, v) if u < v else (v, u)
                sub_w[(a, b)] = sub_w.get((a, b), 0.0) + w
        if sub_w:
            comms = _louvain_groups(cids, sub_w)
        else:
            comms = [[cid] for cid in cids]
        comms.sort(key=lambda g: (-len(g), g[0]))

        # Greedy merge smallest adjacent/coupled groups until within budget
        while len(comms) > 2 and tokens("\n".join(_super_lines(comms))) > max_tokens:
            # Find smallest group and merge with strongest coupled partner (or next smallest)
            i = min(range(len(comms)), key=lambda idx: (len(comms[idx]), comms[idx][0]))
            grp_i = set(comms[i])
            best_j = None
            best_score = (-1.0, 0)
            for j in range(len(comms)):
                if j == i:
                    continue
                if soft_targets:
                    ti = {t for c in comms[i] for t in (by_id[c].get("build_targets") or [])}
                    tj = {t for c in comms[j] for t in (by_id[c].get("build_targets") or [])}
                    if ti and tj and not (ti & tj):
                        continue
                w_ij = sum(
                    sub_w.get((min(u, v), max(u, v)), 0.0)
                    for u in grp_i for v in comms[j]
                )
                sc = (w_ij, -len(comms[j]))
                if sc > best_score:
                    best_score = sc
                    best_j = j
            if best_j is None:
                break
            lo, hi = (i, best_j) if i < best_j else (best_j, i)
            comms[lo] = sorted(comms[lo] + comms[hi])
            comms.pop(hi)
        return _super_lines(comms)

    lines = _run_coarsen(soft_targets=True)
    if tokens("\n".join(lines)) <= max_tokens:
        return lines
    return _run_coarsen(soft_targets=False)


def _partition_cards_deterministic(cards, sym_weights, max_groups=9, max_files=40, min_groups=2):
    """Deterministically partition cards into min_groups..max_groups cohesive groups respecting max_files when feasible."""
    if not cards:
        return []
    if len(cards) == 1:
        return [list(cards)]
    by_id = {c["id"]: c for c in cards}
    cids = sorted(by_id)
    cid_set = set(cids)
    total_files = sum(int(c.get("file_count") or 1) for c in cards)
    sub_w = {}
    for (u, v), w in (sym_weights or {}).items():
        if u in cid_set and v in cid_set and u != v and w > 0:
            a, b = (u, v) if u < v else (v, u)
            sub_w[(a, b)] = sub_w.get((a, b), 0.0) + w

    if sub_w:
        comms = _louvain_groups(cids, sub_w)
    else:
        comms = [[cid] for cid in cids]

    # Split any single community that exceeds max_files into smaller sub-communities
    sized_comms = []
    for comm in comms:
        c_files = sum(int(by_id[cid].get("file_count") or 1) for cid in comm)
        if c_files <= max_files or len(comm) <= 1:
            sized_comms.append(comm)
        else:
            # Greedily chunk ordered by internal connectivity / id
            cur, cur_f = [], 0
            for cid in comm:
                cf = int(by_id[cid].get("file_count") or 1)
                if cur and cur_f + cf > max_files:
                    sized_comms.append(cur)
                    cur, cur_f = [], 0
                cur.append(cid)
                cur_f += cf
            if cur:
                sized_comms.append(cur)

    # Ensure at least min_groups if we have >= min_groups cards
    while len(sized_comms) < min(min_groups, len(cards)):
        idx = max(range(len(sized_comms)), key=lambda i: (len(sized_comms[i]), -i))
        big = sized_comms.pop(idx)
        if len(big) <= 1:
            sized_comms.append(big)
            break
        mid = len(big) // 2
        sized_comms.append(big[:mid])
        sized_comms.append(big[mid:])

    # Merge smallest/most-coupled communities down to <= max_groups respecting max_files when feasible
    while len(sized_comms) > max_groups:
        # Try merging a pair whose combined file_count <= max_files first (prefer highest coupling)
        best_pair = None
        best_key = None
        for i in range(len(sized_comms)):
            fi = sum(int(by_id[c].get("file_count") or 1) for c in sized_comms[i])
            for j in range(i + 1, len(sized_comms)):
                fj = sum(int(by_id[c].get("file_count") or 1) for c in sized_comms[j])
                over = 1 if (fi + fj > max_files) else 0
                w_ij = sum(sub_w.get((min(u, v), max(u, v)), 0.0) for u in sized_comms[i] for v in sized_comms[j])
                key = (over, -w_ij, fi + fj, i, j)
                if best_key is None or key < best_key:
                    best_key = key
                    best_pair = (i, j)
        i, j = best_pair
        sized_comms[i] = sorted(sized_comms[i] + sized_comms[j])
        sized_comms.pop(j)

    # If any group exceeded max_files even though total_files <= max_groups * max_files, repack individual cards via FFD
    if total_files <= max_groups * max_files and any(
        sum(int(by_id[c].get("file_count") or 1) for c in g) > max_files for g in sized_comms
    ):
        n_bins = min(max_groups, max(min_groups, math.ceil(total_files / max(1, max_files))))
        for trial_bins in range(n_bins, max_groups + 1):
            bins = [[] for _ in range(trial_bins)]
            bin_f = [0] * trial_bins
            ok = True
            for c in sorted(cards, key=lambda x: (-int(x.get("file_count") or 1), x["id"])):
                cf = int(c.get("file_count") or 1)
                best_b = min(range(trial_bins), key=lambda b: (bin_f[b] + cf > max_files, bin_f[b], b))
                if bin_f[best_b] + cf > max_files:
                    ok = False
                    break
                bins[best_b].append(c["id"])
                bin_f[best_b] += cf
            if ok:
                sized_comms = [sorted(b) for b in bins if b]
                break

    sized_comms.sort(key=lambda g: (min((by_id[c].get("band", 99) for c in g), default=99), g[0]))
    return [[by_id[cid] for cid in grp] for grp in sized_comms if grp]


def _validate_skeleton_areas(data, min_areas, max_areas):
    errs = []
    areas = data.get("areas") or []
    if len(areas) < min_areas or len(areas) > max_areas:
        errs.append(f"expected {min_areas} to {max_areas} areas, got {len(areas)}")
    seen = set()
    for a in areas:
        aid = a.get("id")
        if aid in seen:
            errs.append(f"duplicate area id {aid!r}")
        if aid in ("system", "unassigned"):
            errs.append(f"reserved area id {aid!r}")
        seen.add(aid)
    return errs


def _validate_classify_cards(data, expected_card_ids, valid_area_ids):
    errs = []
    exp_set = set(expected_card_ids)
    valid_set = set(valid_area_ids) | {"unassigned"}
    seen = {}
    for row in data.get("assignments") or []:
        cid = row.get("card_id")
        aid = row.get("area_id")
        if cid not in exp_set:
            errs.append(f"unknown card_id {cid!r}")
        elif cid in seen:
            errs.append(f"duplicate assignment for card_id {cid!r}")
        seen[cid] = aid
        if aid not in valid_set:
            errs.append(f"card {cid!r} assigned to unknown area_id {aid!r}")
    missing = sorted(exp_set - set(seen))
    if missing:
        errs.append(f"{len(missing)} card_ids missing from assignments: {', '.join(missing[:10])}")
    return errs


def _validate_area_leaves(data, expected_card_ids, card_files, max_leaves, max_files):
    errs = []
    leaves = data.get("leaves") or []
    if len(leaves) < 1 or len(leaves) > max_leaves:
        errs.append(f"expected 1 to {max_leaves} leaves, got {len(leaves)}")
    exp_set = set(expected_card_ids)
    seen_ids = set()
    seen_cards = {}
    for lf in leaves:
        lid = lf.get("id")
        if lid in seen_ids:
            errs.append(f"duplicate leaf id {lid!r}")
        seen_ids.add(lid)
        lf_files = 0
        for cid in lf.get("card_ids") or []:
            if cid not in exp_set:
                errs.append(f"leaf {lid!r} lists unknown card_id {cid!r}")
            elif cid in seen_cards:
                errs.append(f"card_id {cid!r} placed in two leaves: {seen_cards[cid]!r} and {lid!r}")
            else:
                seen_cards[cid] = lid
                lf_files += card_files.get(cid, 1)
        if lf_files > max_files and len(lf.get("card_ids") or []) > 1:
            errs.append(f"leaf {lid!r} has {lf_files} files, exceeding max {max_files}")
    missing = sorted(exp_set - set(seen_cards))
    if missing:
        errs.append(f"{len(missing)} card_ids missing from leaves: {', '.join(missing[:10])}")
    return errs


def _validate_title_leaves(data, expected_group_ids):
    errs = []
    exp_set = set(expected_group_ids)
    seen_g = set()
    seen_id = set()
    for lf in data.get("leaves") or []:
        gid = lf.get("group_id")
        lid = lf.get("id")
        if gid not in exp_set:
            errs.append(f"unknown group_id {gid!r}")
        elif gid in seen_g:
            errs.append(f"duplicate group_id {gid!r}")
        seen_g.add(gid)
        if lid in seen_id:
            errs.append(f"duplicate leaf id {lid!r}")
        seen_id.add(lid)
    missing = sorted(exp_set - seen_g)
    if missing:
        errs.append(f"missing group_ids: {', '.join(missing)}")
    return errs


def _validate_label_flows(data, expected_pairs):
    errs = []
    valid_und = {(min(a, b), max(a, b)) for a, b in expected_pairs}
    for fl in data.get("flows") or []:
        a, b = fl.get("from"), fl.get("to")
        if (min(a or "", b or ""), max(a or "", b or "")) not in valid_und:
            errs.append(f"flow {a} -> {b} not in requested measured edge pairs")
    return errs


def _normalize_concept_tree(concepts, n_side=0, max_files=40):
    """Collapse single-child wrappers, fix single-child root when n_side==0, and enforce clean ordering."""
    by_id = {c["id"]: dict(c) for c in concepts}

    def _kids_map():
        km = {}
        for cid, c in by_id.items():
            km.setdefault(c.get("parent"), []).append(cid)
        for k in km:
            km[k].sort(key=lambda x: (int(by_id[x].get("order") or 0), x))
        return km

    # Collapse any non-root parent with exactly 1 child
    changed = True
    while changed:
        changed = False
        km = _kids_map()
        for cid in list(by_id):
            if cid not in by_id or by_id[cid].get("parent") is None:
                continue
            ks = km.get(cid) or []
            if len(ks) == 1:
                child_id = ks[0]
                child = by_id.pop(child_id)
                grandkids = km.get(child_id) or []
                if grandkids:
                    for gk in grandkids:
                        by_id[gk]["parent"] = cid
                    by_id[cid]["members"] = []
                else:
                    by_id[cid]["members"] = sorted(set(child.get("members") or []))
                    if child.get("title") and len(child.get("plain") or "") >= 12:
                        # Keep parent title/plain if substantive, else adopt child's
                        if not by_id[cid].get("plain"):
                            by_id[cid]["plain"] = child["plain"]
                changed = True
                break

    # If root has only 1 child and no side subtrees will be attached, promote or collapse cleanly
    if n_side == 0:
        km = _kids_map()
        roots = km.get(None) or []
        if len(roots) == 1:
            root_id = roots[0]
            r_kids = km.get(root_id) or []
            if len(r_kids) == 1:
                only_id = r_kids[0]
                gks = km.get(only_id) or []
                if 2 <= len(gks) <= 9:
                    by_id.pop(only_id)
                    for gk in gks:
                        by_id[gk]["parent"] = root_id
                elif not gks and len(by_id[only_id].get("members") or []) <= max_files:
                    only = by_id.pop(only_id)
                    by_id[root_id]["members"] = sorted(set(only.get("members") or []))

    # Enforce non-leaf members == [] and clean contiguous sibling order 0..k-1
    km = _kids_map()
    for parent, ks in km.items():
        if parent is not None and parent in by_id:
            by_id[parent]["members"] = []
        for idx, cid in enumerate(ks):
            by_id[cid]["order"] = idx
            if cid not in km:
                by_id[cid]["members"] = sorted(set(by_id[cid].get("members") or []))

    # Return in deterministic BFS order
    out = []
    roots = sorted((km.get(None) or []), key=lambda x: (by_id[x].get("order", 0), x))
    queue = list(roots)
    seen = set()
    while queue:
        cid = queue.pop(0)
        if cid in seen or cid not in by_id:
            continue
        seen.add(cid)
        out.append(by_id[cid])
        queue.extend(km.get(cid) or [])
    return out


def _run_top_down_reduce(cards, card_sig, core_atom_map, dossier, seed_proj, n_side, gs,
                         backend, summarizer_backend, cache, stats, log, run_batch_queries):
    """Unified Pass 1-3 top-down multi-stage concept tree builder (scales smoothly from medium to 2000+ file repos)."""
    leaf_max_files = int(gs["leaf_max_files"])
    reduce_max_cards = int(gs["reduce_max_cards"])
    reduce_batch_cards = int(gs["reduce_batch_cards"])
    reduce_batch_tokens = int(gs["reduce_batch_tokens"])
    skeleton_max_tokens = int(gs["skeleton_max_tokens"])
    reduce_max_depth = int(gs["reduce_max_depth"])
    sym_w = (card_sig or {}).get("sym_weights") or {}
    card_files = {c["id"]: int(c.get("file_count") or sum(len(core_atom_map.get(a) or []) for a in c.get("atom_ids") or [])) for c in cards}

    def _cards_to_files(card_list):
        fs = set()
        for c in card_list:
            for aid in c.get("atom_ids") or []:
                fs.update(core_atom_map.get(aid) or [])
        return sorted(fs)

    root_plain = _first_sentence(seed_proj.get("plain") or "", 260) or "Top-level software system organizing its core functional subsystems."
    # Avoid inheriting folder-like slash tokens (e.g. 'bench/analysis') from README text into system plain (Gate 5)
    root_plain = re.sub(r"\b([A-Za-z0-9_.-]+)/([A-Za-z0-9_./-]+)\b", lambda m: m.group(0).replace("/", " and "), root_plain)
    if len(root_plain) < 12:
        root_plain = "Top-level software system organizing its core functional subsystems."
    root_concept = {
        "id": "system",
        "title": (seed_proj.get("title") or "System").strip() or "System",
        "parent": None,
        "order": 0,
        "kind": "program",
        "plain": root_plain,
        "members": [],
    }
    if not cards:
        return {"concepts": [root_concept], "flows": []}, {"model": backend.model_for("high") or backend.name}
    if len(cards) == 1:
        c0 = cards[0]
        root_concept["members"] = _cards_to_files([c0])
        return {"concepts": [root_concept], "flows": []}, {"model": backend.model_for("high") or backend.name}

    used_ids = {"system"}
    if n_side >= 1:
        used_ids.update({"tests", "generated"})
    concepts = [root_concept]
    last_usage = {"model": backend.model_for("high") or backend.name}

    def _classify_into_areas(area_defs, sub_cards, stage_tag):
        """Pass 2: batch-classify sub_cards into area_defs with order-independent unassigned fallback."""
        area_def_toks = tokens(json.dumps([
            {"id": a["id"], "title": a["title"], "plain": a["plain"],
             "includes": a.get("includes") or "", "excludes": a.get("excludes") or ""}
            for a in area_defs
        ]))
        avail_toks = max(1500, reduce_batch_tokens - area_def_toks)
        batches = []
        cur, cur_t = [], 0
        for c in sub_cards:
            ct = tokens(json.dumps(c))
            if cur and (len(cur) >= reduce_batch_cards or cur_t + ct > avail_toks):
                batches.append(cur)
                cur, cur_t = [], 0
            cur.append(c)
            cur_t += ct
        if cur:
            batches.append(cur)

        q_cls = [
            build_classify_cards_query(f"L1:classify:{stage_tag}-b{i:02d}", area_defs, b, seed_proj)
            for i, b in enumerate(batches, 1)
        ]
        valid_aids = {a["id"] for a in area_defs}
        cls_out = run_batch_queries(
            q_cls,
            lambda q: (lambda d, _q=q: _validate_classify_cards(d, _q.meta["card_ids"], _q.meta["area_ids"])),
            use_backend=summarizer_backend,
            missing_context_fn_factory=lambda q: (
                lambda raw, _errs, _q=q: sorted(
                    set(_q.meta["card_ids"]) - {r.get("card_id") for r in (raw.get("assignments") or []) if isinstance(r, dict)}
                )
            ),
        )
        assigned = {}  # card_id -> area_id
        for q, rc, _, ec in cls_out:
            if ec:
                stats["findings"].append({"query": q.id, "errors": ec})
            if isinstance(rc, dict):
                for row in rc.get("assignments") or []:
                    if not isinstance(row, dict):
                        continue
                    cid, aid = row.get("card_id"), row.get("area_id")
                    if cid in set(q.meta["card_ids"]) and cid not in assigned and aid in valid_aids:
                        assigned[cid] = aid

        by_area = {a["id"]: [] for a in area_defs}
        card_by_id = {c["id"]: c for c in sub_cards}
        for cid, aid in assigned.items():
            if cid in card_by_id:
                by_area[aid].append(card_by_id[cid])

        active_areas = [a for a in area_defs if by_area[a["id"]]]
        unassigned_ids = sorted(set(card_by_id) - set(assigned))

        if not active_areas:
            # Degenerate fallback: partition deterministically via Louvain across original area defs
            parts = _partition_cards_deterministic(sub_cards, sym_w, max_groups=len(area_defs),
                                                   max_files=max(leaf_max_files, sum(card_files[c["id"]] for c in sub_cards)),
                                                   min_groups=min(2, len(sub_cards)))
            active_areas = []
            by_area = {}
            for idx, pt in enumerate(parts):
                base_a = area_defs[idx] if idx < len(area_defs) else {
                    "id": f"area-{idx + 1}", "title": f"Subsystem group {idx + 1}",
                    "plain": "Cohesive collection of related source modules.", "includes": "", "excludes": "",
                }
                active_areas.append(base_a)
                by_area[base_a["id"]] = pt
            return active_areas, by_area

        if unassigned_ids:
            # Single-pass order-independent scoring against FIXED assigned-only snapshot
            assigned_snap = {a["id"]: {c["id"] for c in by_area[a["id"]]} for a in active_areas}
            area_types = {
                a["id"]: {t for c in by_area[a["id"]] for t in (c.get("crossing_types") or [])}
                for a in active_areas
            }
            area_targets = {
                a["id"]: {t for c in by_area[a["id"]] for t in (c.get("build_targets") or [])}
                for a in active_areas
            }
            placements = {}
            for cid in unassigned_ids:
                c = card_by_id[cid]
                c_types = set(c.get("crossing_types") or [])
                c_targs = set(c.get("build_targets") or [])
                best_aid = None
                best_score = None
                for a in active_areas:
                    aid = a["id"]
                    gw = sum(sym_w.get((min(cid, other), max(cid, other)), 0.0) for other in assigned_snap[aid])
                    st = len(c_types & area_types[aid])
                    sbt = len(c_targs & area_targets[aid]) if (c_targs and area_targets[aid]) else 0
                    sc = (gw, st, sbt, -len(assigned_snap[aid]), aid)
                    if best_score is None or sc > best_score:
                        best_score = sc
                        best_aid = aid
                placements[cid] = best_aid
            for cid, aid in placements.items():
                by_area[aid].append(card_by_id[cid])

        for aid in by_area:
            by_area[aid].sort(key=lambda c: (c.get("band", 99), c["id"]))
        return active_areas, by_area

    def _emit_deterministic_leaves(parent_id, sub_cards, depth_tag):
        """Partition sub_cards via Louvain <= 9 groups <= leaf_max_files and title with 1 fast LLM call."""
        groups = _partition_cards_deterministic(sub_cards, sym_w, max_groups=9, max_files=leaf_max_files,
                                                min_groups=min(2, len(sub_cards)))
        leaf_groups = []
        for idx, grp in enumerate(groups, 1):
            leaf_groups.append({
                "group_id": f"g{idx}",
                "file_count": sum(card_files[c["id"]] for c in grp),
                "cards": [
                    {
                        "id": c["id"],
                        "title": c["title"],
                        "role": _first_sentence(c.get("role") or "", 120),
                        "crossing_types": (c.get("crossing_types") or [])[:4],
                    }
                    for c in grp[:12]
                ],
            })
        parent_obj = next((x for x in concepts if x["id"] == parent_id), {"id": parent_id, "title": parent_id, "plain": ""})
        q_tl = build_title_leaves_query(f"L1:title:{depth_tag}", parent_obj, leaf_groups, seed_proj)
        res_tl, usage_tl, errs_tl = _execute_query(
            q_tl, summarizer_backend, cache,
            lambda d: _validate_title_leaves(d, q_tl.meta["group_ids"]),
            stats, log,
        )
        titled = {}
        if not errs_tl and isinstance(res_tl, dict):
            for lf in res_tl.get("leaves") or []:
                titled[lf["group_id"]] = lf
        elif errs_tl:
            stats["findings"].append({"query": q_tl.id, "errors": errs_tl})

        for idx, grp in enumerate(groups):
            gid = f"g{idx + 1}"
            meta = titled.get(gid) or {}
            lid = _slug_unique(meta.get("id") or f"{parent_id}-part-{idx + 1}", used_ids, f"{parent_id}-part")
            title = (meta.get("title") or (grp[0]["title"] if len(grp) == 1 else f"Subsystem part {idx + 1}")).strip()
            plain = (meta.get("plain") or f"Cohesive group of {len(grp)} subsystem modules implementing related behavior.").strip()
            concepts.append({
                "id": lid,
                "title": title,
                "parent": parent_id,
                "order": int(meta.get("order") if meta.get("order") is not None else idx),
                "kind": None,
                "plain": plain,
                "members": _cards_to_files(grp),
            })

    def _expand_level(parent_id, parent_obj, sub_cards, depth, max_children, tag):
        """Recursively partition sub_cards under parent_id (parent is at `depth`, children will sit at `depth + 1`)."""
        nonlocal last_usage
        if not sub_cards:
            return
        if len(sub_cards) == 1:
            c0 = sub_cards[0]
            if parent_id == "system":
                lid = _slug_unique(c0["id"], used_ids, "module")
                concepts.append({
                    "id": lid, "title": c0["title"], "parent": parent_id, "order": 0, "kind": None,
                    "plain": clean_prose(c0.get("role") or "Core module implementation."),
                    "members": _cards_to_files([c0]),
                })
            else:
                parent_obj["members"] = _cards_to_files([c0])
            return

        # Pass 1: Skeleton areas for this level
        card_lines = _coarsen_cards_for_skeleton(sub_cards, sym_w, skeleton_max_tokens)
        sub_files = sum(card_files[c["id"]] for c in sub_cards)
        child_cap = leaf_max_files * (9 ** max(0, reduce_max_depth - (depth + 1)))
        min_areas = min(max_children, max(2, math.ceil(sub_files / max(1, child_cap))))
        max_areas = min(max_children, len(sub_cards))
        if min_areas > max_areas:
            min_areas = max(2, max_areas)

        q_sk = build_skeleton_areas_query(
            f"L1:skeleton:{tag}", card_lines, max_areas=max_areas, min_areas=min_areas,
            dossier=dossier, project_info=seed_proj,
            parent_context=None if parent_id == "system" else parent_obj,
        )
        res_sk, usage_sk, errs_sk = _execute_query(
            q_sk, backend, cache,
            lambda d: _validate_skeleton_areas(d, min_areas, max_areas),
            stats, log,
        )
        last_usage = usage_sk or last_usage

        if not errs_sk and isinstance(res_sk, dict) and (res_sk.get("areas") or []):
            raw_areas = list(res_sk["areas"])
            active_areas, by_area = _classify_into_areas(raw_areas, sub_cards, tag)
        else:
            if errs_sk:
                stats["findings"].append({"query": q_sk.id, "errors": errs_sk})
            parts = _partition_cards_deterministic(sub_cards, sym_w, max_groups=max_areas,
                                                   max_files=child_cap, min_groups=min_areas)
            active_areas, by_area = [], {}
            for idx, pt in enumerate(parts, 1):
                aid = f"{tag}-area-{idx}"
                a = {"id": aid, "title": f"Functional area {idx}",
                     "plain": f"Cohesive architectural area grouping {len(pt)} related modules.",
                     "includes": "", "excludes": ""}
                active_areas.append(a)
                by_area[aid] = pt

        # Guard against degenerate single-area classification or child exceeding subtree capacity
        if len(active_areas) == 1 and len(sub_cards) >= 2 and (
            sub_files > leaf_max_files or len(sub_cards) > 2
        ):
            parts = _partition_cards_deterministic(sub_cards, sym_w, max_groups=max_areas,
                                                   max_files=child_cap, min_groups=min_areas)
            if len(parts) >= 2:
                base_title = active_areas[0]["title"]
                active_areas, by_area = [], {}
                for idx, pt in enumerate(parts, 1):
                    aid = f"{tag}-part-{idx}"
                    a = {"id": aid, "title": f"{base_title} part {idx}",
                         "plain": f"Cohesive partition of {len(pt)} modules within this architectural area.",
                         "includes": "", "excludes": ""}
                    active_areas.append(a)
                    by_area[aid] = pt

        # Enforce child_cap on every child area so Gate 2 files_max is guaranteed downstream
        balanced_areas = []
        balanced_by_area = {}
        for a in active_areas:
            acards = by_area[a["id"]]
            afiles = sum(card_files[c["id"]] for c in acards)
            if afiles > child_cap and len(acards) >= 2:
                k_split = min(max_areas - len(balanced_areas), max(2, math.ceil(afiles / max(1, child_cap))))
                if k_split >= 2:
                    sub_pts = _partition_cards_deterministic(acards, sym_w, max_groups=k_split,
                                                             max_files=child_cap, min_groups=2)
                    for idx, pt in enumerate(sub_pts, 1):
                        sub_id = f"{a['id']}-g{idx}"
                        sub_a = dict(a, id=sub_id, title=f"{a['title']} group {idx}")
                        balanced_areas.append(sub_a)
                        balanced_by_area[sub_id] = pt
                    continue
            balanced_areas.append(a)
            balanced_by_area[a["id"]] = acards
        if len(balanced_areas) <= max_children:
            active_areas, by_area = balanced_areas, balanced_by_area

        # Emit area concept nodes at depth + 1, and queue flat-leaf queries in parallel!
        area_nodes = []
        flat_leaf_tasks = []  # (area_node, acards, qspec)
        recursive_tasks = []  # (area_node, acards)
        overflow_tasks = []   # (area_node, acards)

        for idx, a in enumerate(active_areas):
            acards = by_area[a["id"]]
            cid = _slug_unique(a["id"], used_ids, f"{tag}-area")
            node = {
                "id": cid,
                "title": a["title"].strip(),
                "parent": parent_id,
                "order": idx,
                "kind": None,
                "plain": a["plain"].strip(),
                "members": [],
            }
            concepts.append(node)
            area_nodes.append((node, acards))

            afiles = sum(card_files[c["id"]] for c in acards)
            next_depth = depth + 1
            if len(acards) == 1:
                # 0-call shortcut: single card becomes the leaf directly
                node["members"] = _cards_to_files(acards)
            elif next_depth <= reduce_max_depth - 2 and (
                len(acards) > reduce_max_cards or math.ceil(afiles / max(1, leaf_max_files)) > 9
            ):
                recursive_tasks.append((node, acards))
            elif len(acards) <= reduce_max_cards and math.ceil(afiles / max(1, leaf_max_files)) <= 9:
                q_lf = build_area_leaves_query(
                    f"L1:leaves:{cid}", node, acards,
                    max_leaves=9, max_files=leaf_max_files, project_info=seed_proj,
                )
                flat_leaf_tasks.append((node, acards, q_lf))
            else:
                # Depth-3 (reduce_max_depth - 1) overflow base case
                overflow_tasks.append((node, acards))

        # Execute all flat-leaf queries at this level in parallel!
        if flat_leaf_tasks:
            task_by_qid = {q.id: (node, acards) for node, acards, q in flat_leaf_tasks}
            leaf_out = run_batch_queries(
                [q for _, _, q in flat_leaf_tasks],
                lambda q: (lambda d, _q=q: _validate_area_leaves(
                    d, _q.meta["card_ids"], card_files, _q.meta["max_leaves"], _q.meta["max_files"]
                )),
                use_backend=backend,
                missing_context_fn_factory=lambda q: (
                    lambda raw, _errs, _q=q: sorted(
                        set(_q.meta["card_ids"]) - {
                            cid for lf in (raw.get("leaves") or []) if isinstance(lf, dict)
                            for cid in (lf.get("card_ids") or [])
                        }
                    )
                ),
            )
            for q, rl, u_lf, el in leaf_out:
                node, acards = task_by_qid[q.id]
                acard_by_id = {c["id"]: c for c in acards}
                if not el and isinstance(rl, dict) and (rl.get("leaves") or []):
                    last_usage = u_lf or last_usage
                    for idx, lf in enumerate(rl["leaves"]):
                        lcards = [acard_by_id[cid] for cid in lf["card_ids"] if cid in acard_by_id]
                        if not lcards:
                            continue
                        lid = _slug_unique(lf["id"], used_ids, f"{node['id']}-leaf")
                        concepts.append({
                            "id": lid,
                            "title": lf["title"].strip(),
                            "parent": node["id"],
                            "order": int(lf.get("order") if lf.get("order") is not None else idx),
                            "kind": None,
                            "plain": lf["plain"].strip(),
                            "members": _cards_to_files(lcards),
                        })
                else:
                    if el:
                        stats["findings"].append({"query": q.id, "errors": el})
                    # Deterministic fallback: partition via Louvain <= 9 leaves <= leaf_max_files
                    _emit_deterministic_leaves(node["id"], acards, f"{node['id']}-fb")

        # Execute depth-3 overflow base cases
        for node, acards in overflow_tasks:
            _emit_deterministic_leaves(node["id"], acards, f"{node['id']}-d{depth + 1}")

        # Recurse into oversized sub-areas
        for node, acards in recursive_tasks:
            afiles = sum(card_files[c["id"]] for c in acards)
            need_c = math.ceil(len(acards) / max(1, reduce_max_cards))
            need_f = math.ceil(afiles / max(1, leaf_max_files * 9))
            sub_max = min(9, max(4, max(need_c, need_f) + 2))
            _expand_level(node["id"], node, acards, depth=depth + 1, max_children=sub_max, tag=node["id"])

    max_root_areas = max(2, 9 - n_side)
    _expand_level("system", root_concept, cards, depth=0, max_children=max_root_areas, tag="root")
    norm_concepts = _normalize_concept_tree(concepts, n_side=n_side, max_files=leaf_max_files)
    return {"concepts": norm_concepts, "flows": []}, last_usage


def _run_grounded_flows(pkg_dir, concepts, existing_flows, seed_proj, gs, backend, cache,
                        stats, log, run_batch_queries, run_llm=True, cfg=None):
    """Pass 4: compute Gate-4-required & high-traffic flows directly from prepare/checks.py graph and label core pairs."""
    ctx = packs_mod.Context(pkg_dir)
    try:
        ctx.content = {"concepts": concepts, "flows": []}
        t = pkg_checks.Tree(ctx)
        hubs = pkg_checks._hubs(ctx)
        und = pkg_checks.graph(ctx, coupling=False)
        ix = ctx.ix

        # Directed edge counts (calls, includes, uses) and top crossing symbol names between indexed files
        directed = {}
        dir_syms = {}
        flow_kinds = ("calls", "includes", "uses")
        for r in ix.rels:
            rk = r["kind"]
            if rk not in flow_kinds or r["sf"] is None or r["df"] is None or r["sf"] == r["df"]:
                continue
            sp, dp = ix.path(r["sf"]), ix.path(r["df"])
            k = (sp, dp)
            d = directed.setdefault(k, {"calls": 0, "includes": 0, "uses": 0})
            d[rk] += 1
            if r["dst"] is not None and r["dst"] in ix.symbols:
                sname = ix.symbols[r["dst"]].get("name") or ""
                if sname and len(sname) <= 48:
                    dir_syms.setdefault(k, []).append(sname)

        def _is_side(cid):
            return any(t.cons[x].get("side") for x in t.chain(cid))

        def _pair_stats(a, b, force_dir=False):
            A = t.files[a] - t.files[b]
            B = t.files[b] - t.files[a]
            if not A or not B:
                return None
            ab = {"calls": 0, "includes": 0, "uses": 0}
            ba = {"calls": 0, "includes": 0, "uses": 0}
            sym_counts_ab = {}
            sym_counts_ba = {}
            for x in A:
                for y in B:
                    dab = directed.get((x, y))
                    if dab:
                        for k in flow_kinds:
                            ab[k] += dab[k]
                        for sn in dir_syms.get((x, y), ()):
                            sym_counts_ab[sn] = sym_counts_ab.get(sn, 0) + 1
                    dba = directed.get((y, x))
                    if dba:
                        for k in flow_kinds:
                            ba[k] += dba[k]
                        for sn in dir_syms.get((y, x), ()):
                            sym_counts_ba[sn] = sym_counts_ba.get(sn, 0) + 1
            if not any(ab.values()) and not any(ba.values()):
                return None
            w_ab = ab["calls"] * 1.0 + ab["includes"] * 0.5 + ab["uses"] * 0.25
            w_ba = ba["calls"] * 1.0 + ba["includes"] * 0.5 + ba["uses"] * 0.25
            if force_dir or w_ab >= w_ba:
                src, dst, counts, sc = a, b, ab, sym_counts_ab
                w = w_ab if force_dir else max(w_ab, w_ba)
            else:
                src, dst, counts, sc = b, a, ba, sym_counts_ba
                w = max(w_ab, w_ba)
            top_s = [nm for nm, _ in sorted(sc.items(), key=lambda kv: (-kv[1], kv[0]))[:4]]
            return {"from": src, "to": dst, "calls": counts["calls"], "includes": counts["includes"],
                    "uses": counts["uses"], "weight": w, "top_symbols": top_s}

        def _det_label(src, dst, st):
            stitle = (t.cons[src].get("title") or src).replace("/", " ")
            dtitle = (t.cons[dst].get("title") or dst).replace("/", " ")
            if _is_side(src) and not _is_side(dst):
                return f"Test cases exercising {dtitle.lower()}"
            if _is_side(dst) and not _is_side(src):
                return f"Interfaces verified by {dtitle.lower()}"
            if _is_side(src) and _is_side(dst):
                return "Shared test helpers and fixtures"
            if st["calls"] > 0:
                if st["top_symbols"]:
                    return f"Calls {', '.join(st['top_symbols'][:2])} operations"
                return f"Invokes {dtitle.lower()} routines"
            if st["includes"] > 0:
                return f"Shared headers and types from {dtitle.lower()}"
            return f"Data structures and types from {dtitle.lower()}"

        # 1. Keep any valid existing flows (for non-map-reduce small-repo path)
        kept_flows = []
        covered_und = set()
        for fl in existing_flows or []:
            a, b = fl.get("from"), fl.get("to")
            if a in t.cons and b in t.cons and a != b:
                st = _pair_stats(a, b)
                if st is not None:
                    uk = (min(a, b), max(a, b))
                    if uk not in covered_und:
                        covered_und.add(uk)
                        kept_flows.append({"from": a, "to": b, "label": fl["label"]})

        # 2. Identify every Gate-4-required sibling pair (exact mirror of checks._flow_gate) + top extra core pairs
        required_pairs = {}  # (min, max) -> (parent_id, stats)
        extra_core_pairs = {}  # (min, max) -> (parent_id, stats)

        for parent_id, ks in t.parents():
            pairs = []
            for i in range(len(ks)):
                for j in range(i + 1, len(ks)):
                    A, B = t.files[ks[i]] - hubs, t.files[ks[j]] - hubs
                    tr = sum(w for (x, y), w in und.items() if (x in A and y in B) or (x in B and y in A))
                    pairs.append((tr, ks[i], ks[j]))
            pairs.sort(key=lambda p: (-p[0], p[1], p[2]))
            k = math.ceil(pkg_checks.THRESHOLDS["flows"]["top_share"] * len(pairs))
            if not k:
                continue
            cutoff = pairs[k - 1][0]
            extra_added = 0
            for tr, x, y in pairs:
                if tr <= 0:
                    continue
                uk = (min(x, y), max(x, y))
                if tr >= cutoff:
                    # Check if already satisfied by an existing flow in kept_flows
                    sub_x = {n for n in t.cons if x in t.chain(n)}
                    sub_y = {n for n in t.cons if y in t.chain(n)}
                    already = any(
                        (f["from"] in sub_x and f["to"] in sub_y) or (f["from"] in sub_y and f["to"] in sub_x)
                        for f in kept_flows
                    )
                    if not already and uk not in required_pairs:
                        st = _pair_stats(x, y)
                        if st is not None:
                            required_pairs[uk] = (parent_id, st)
                elif run_llm and extra_added < 2 and not _is_side(x) and not _is_side(y):
                    if uk not in covered_und and uk not in required_pairs and uk not in extra_core_pairs:
                        st = _pair_stats(x, y)
                        if st is not None and st["calls"] >= 2:
                            extra_core_pairs[uk] = (parent_id, st)
                            extra_added += 1

        # 3. Also select up to 6 strong cross-branch core leaf pairs when run_llm=True
        if run_llm:
            core_leaves = [c for c in t.leaves if not _is_side(c)]
            cross_cands = []
            for i in range(len(core_leaves)):
                for j in range(i + 1, len(core_leaves)):
                    u, v = core_leaves[i], core_leaves[j]
                    if t.cons[u].get("parent") == t.cons[v].get("parent"):
                        continue
                    uk = (min(u, v), max(u, v))
                    if uk in covered_und or uk in required_pairs or uk in extra_core_pairs:
                        continue
                    st = _pair_stats(u, v)
                    if st is not None and st["calls"] >= 3:
                        cross_cands.append((st["calls"], st["weight"], uk, st))
            cross_cands.sort(key=lambda x: (-x[0], -x[1], x[2]))
            for _, _, uk, st in cross_cands[:6]:
                extra_core_pairs[uk] = ("cross-branch", st)

        # 3b. Extract observed runtime execution transitions from entry-point runpaths
        rp_info = extract_runpath_stages(pkg_dir, concepts, cfg=cfg)
        rp_trans = rp_info.get("transitions") or {}
        if run_llm and rp_trans:
            rp_cands = []
            for (u, v), rmeta in rp_trans.items():
                if u not in t.cons or v not in t.cons or _is_side(u) or _is_side(v):
                    continue
                uk = (min(u, v), max(u, v))
                if uk in covered_und or uk in required_pairs or uk in extra_core_pairs:
                    continue
                st = _pair_stats(u, v, force_dir=True)
                if st is not None:
                    rp_cands.append((rmeta["count"], st["weight"], uk, st))
            rp_cands.sort(key=lambda x: (-x[0], -x[1], x[2]))
            for _, _, uk, st in rp_cands[:8]:
                extra_core_pairs[uk] = ("runpath", st)

        # 4. Separate side-involving pairs (deterministic) from core-to-core pairs (LLM labeled when run_llm)
        core_to_label = []  # (uk, parent_id, st)
        for uk, (pid, st) in sorted(required_pairs.items()):
            a, b = uk
            if _is_side(a) or _is_side(b) or not run_llm:
                kept_flows.append({"from": st["from"], "to": st["to"], "label": _det_label(st["from"], st["to"], st)})
                covered_und.add(uk)
            else:
                core_to_label.append((uk, pid, st))
        for uk, (pid, st) in sorted(extra_core_pairs.items()):
            if uk not in covered_und:
                core_to_label.append((uk, pid, st))

        # 5. Batch core-to-core pairs to fast LLM flow labeler
        if run_llm and core_to_label:
            flow_queries = []
            pair_lookup = {}
            for bidx in range(0, len(core_to_label), 20):
                chunk = core_to_label[bidx:bidx + 20]
                c_summaries = {}
                edges = []
                for uk, pid, st in chunk:
                    pair_lookup[uk] = st
                    for cid in (st["from"], st["to"]):
                        if cid not in c_summaries:
                            c_summaries[cid] = {
                                "title": t.cons[cid].get("title") or cid,
                                "plain": (t.cons[cid].get("plain") or "")[:180],
                            }
                    edge_obj = {
                        "from": st["from"],
                        "to": st["to"],
                        "calls": st["calls"],
                        "includes": st["includes"],
                        "uses": st["uses"],
                        "top_symbols": st["top_symbols"],
                    }
                    rmeta = rp_trans.get((st["from"], st["to"])) or rp_trans.get((st["to"], st["from"]))
                    if rmeta:
                        if rmeta.get("entries"):
                            edge_obj["runpath_entries"] = rmeta["entries"]
                        if rmeta.get("calls"):
                            edge_obj["runpath_calls"] = rmeta["calls"]
                    edges.append(edge_obj)
                flow_queries.append(build_label_flows_query(
                    f"b{bidx // 20 + 1:02d}", None, c_summaries, edges, seed_proj
                ))

            fl_out = run_batch_queries(
                flow_queries,
                lambda q: (lambda d, _q=q: _validate_label_flows(d, _q.meta["pairs"])),
                use_backend=backend,
            )
            for q, rf, _, ef in fl_out:
                if ef:
                    stats["findings"].append({"query": q.id, "errors": ef})
                if isinstance(rf, dict):
                    for fl in rf.get("flows") or []:
                        if not isinstance(fl, dict):
                            continue
                        a, b, lbl = fl.get("from"), fl.get("to"), (fl.get("label") or "").strip()
                        uk = (min(a or "", b or ""), max(a or "", b or ""))
                        if uk in pair_lookup and uk not in covered_und and lbl:
                            # Verify real edge exists
                            if _pair_stats(a, b) is not None:
                                kept_flows.append({"from": a, "to": b, "label": lbl.replace("/", " ")})
                                covered_und.add(uk)

        # 6. Deterministic backfill for any required Gate-4 pair omitted by LLM
        for uk, (_, st) in sorted(required_pairs.items()):
            if uk not in covered_und:
                kept_flows.append({"from": st["from"], "to": st["to"], "label": _det_label(st["from"], st["to"], st)})
                covered_und.add(uk)

        # Prioritize runtime execution flows first (stable sort preserves deterministic order within each group)
        if rp_trans:
            kept_flows.sort(key=lambda fl: (0 if (fl["from"], fl["to"]) in rp_trans else 1))

        # 7. Self-verify Gate 4 via checks._flow_gate
        ctx.content = {"concepts": concepts, "flows": kept_flows}
        g4 = pkg_checks._flow_gate(ctx, t, None, {})
        if not g4["pass"]:
            stats["findings"].append({"query": "L1:flow_gate_check", "errors": [m["id"] for m in g4["misses"][:20]]})
        return kept_flows
    finally:
        ctx.ix.db.close()


# ---- Public API: plan_generation & run_generation ----

def plan_generation(pkg_dir, knowledge_dir, repo, level=1, only=None, skip_documented=False,
                    audit_n=0, cache_dir=None, backend_name="claude-cli",
                    model_high=None, model_fast=None, batch_tokens=None,
                    batch_files=None, map_reduce_threshold=None,
                    settings_overrides=None, cfg=None, update=False):
    """Build the exact deterministic work plan before any LLM call (used by --dry-run and reporting)."""
    if level not in LEVELS:
        raise ValueError(f"level must be 0..4, got {level}")
    if update and not only:
        only = "stale"
    cfg = cfg or resolve_config(None, repo=repo, knowledge=knowledge_dir if os.path.isdir(knowledge_dir) else None)
    ov = dict(settings_overrides or {})
    if batch_tokens is not None:
        ov["batch_tokens"] = batch_tokens
    if batch_files is not None:
        ov["batch_files"] = batch_files
    if map_reduce_threshold is not None:
        ov["map_reduce_threshold"] = map_reduce_threshold
    gs = resolve_generate_settings(cfg, ov)

    inv_rows = load_pkg(pkg_dir, "skeleton/inventory.json")
    inv = {r["path"]: r for r in inv_rows}
    selected = select_scope(pkg_dir, knowledge_dir, only=only, repo=repo, level=level,
                            skip_documented=skip_documented, cfg=cfg)
    cache = ResponseCache(cache_dir) if cache_dir else ResponseCache(None)
    project_name = cfg.name or os.path.basename(os.path.abspath(repo))
    atoms_all = build_file_atoms(pkg_dir) if inv else []
    core_atoms_plan = [a for a in atoms_all if a["class"] == "code"]
    if not core_atoms_plan:
        core_atoms_plan = [a for a in atoms_all if a["class"] != "test"] or atoms_all
    use_map_reduce = len(core_atoms_plan) > int(gs["map_reduce_threshold"])
    stale_only = bool(update or (only and only.strip().lower() == "stale"))
    run_l1 = level >= 1 and bool(atoms_all) and (not stale_only or _structure_changed(pkg_dir, knowledge_dir))

    stages = []
    total_calls = 0
    total_cached = 0
    total_input_tokens = 0
    skipped_doc = 0
    regime_counts = {}

    def add_stage(name, queries, bname=None, m_override=None):
        nonlocal total_calls, total_cached, total_input_tokens
        hits = 0
        toks = 0
        for q in queries:
            m = m_override if m_override is not None else (model_high if q.tier == "high" else model_fast)
            ckey = cache.key_for(q.kind, q.system, q.prompt, q.schema, bname or backend_name, m)
            if cache.has(ckey):
                hits += 1
            toks += q.input_tokens
        total_calls += len(queries)
        total_cached += hits
        total_input_tokens += toks
        stages.append({
            "stage": name,
            "queries": len(queries),
            "cached": hits,
            "to_run": len(queries) - hits,
            "input_tokens": toks,
            "tier": queries[0].tier if queries else "none",
        })

    stages.append({"stage": "L0:baseline", "queries": 0, "cached": 0, "to_run": 0, "input_tokens": 0, "tier": "deterministic"})

    if run_l1:
        dossier = concept_dossier(pkg_dir)
        layer_draft = scc_layers(pkg_dir, cfg=cfg)
        stats_pkg = load_pkg(pkg_dir, "stats.json")
        seed_proj = _seed_project_info(repo, project_name, stats=stats_pkg)
        q_proj = build_project_goals_query(pkg_dir, repo, project_name)
        cands = extract_glossary_candidates(pkg_dir, os.path.join(pkg_dir, "index.sqlite"))
        q_gloss = build_glossary_query(cands, [], seed_proj)
        q_lay = build_layers_bands_query(layer_draft, inv, seed_proj)
        if gs["use_descriptors"]:
            ev = extract_file_evidence(pkg_dir, repo, gs=gs, cfg=cfg)
            for item in ev.values():
                r = item["regime"]
                regime_counts[r] = regime_counts.get(r, 0) + 1
            q_desc = _batch_descriptor_queries(core_atoms_plan, ev, seed_proj, gs)
            sum_b = gs["summarizer_backend"] or backend_name
            sum_m = gs["summarizer_model"] or model_fast
            add_stage("L1:descriptors", q_desc, bname=sum_b, m_override=sum_m)
        if use_map_reduce:
            core_atom_map_plan = {a["atom_id"]: list(a["files"]) for a in core_atoms_plan}
            c_groups = _cluster_atom_groups(
                dossier, core_atoms_plan, {},
                max_tokens=int(gs["card_batch_tokens"]),
                max_files=int(gs["leaf_max_files"]) * 3,
                atom_map=core_atom_map_plan,
            )
            q_cards = _batch_cluster_card_queries(c_groups, seed_proj,
                                                  max_tokens=int(gs["card_batch_tokens"]),
                                                  max_groups=int(gs["card_batch_groups"]))
            add_stage("L1:cluster_cards", q_cards)
            est_cards = max(1, len(c_groups))
            est_cls_batches = max(1, math.ceil(est_cards / max(1, int(gs["reduce_batch_cards"]))))
            est_areas = min(7, max(2, math.ceil(est_cards / max(1, int(gs["reduce_max_cards"]) // 2))))
            stages.append({
                "stage": "L1:top_down_reduce",
                "queries": 1 + est_cls_batches + est_areas + 1,
                "cached": 0,
                "to_run": 1 + est_cls_batches + est_areas + 1,
                "input_tokens": min(int(gs["skeleton_max_tokens"]), est_cards * 35) + est_cards * 140 + 2500,
                "tier": "high+fast",
            })
            total_calls += 1 + est_cls_batches + est_areas + 1
            total_input_tokens += min(int(gs["skeleton_max_tokens"]), est_cards * 35) + est_cards * 140 + 2500
            add_stage("L1:project_layers_glossary", [q_proj, q_lay, q_gloss])
        else:
            q_conc = build_concept_tree_atoms_query(core_atoms_plan, {}, dossier, seed_proj)
            add_stage("L1:architecture", [q_conc, q_proj, q_lay, q_gloss])

    if level == 2:
        # When Level 1 descriptors run in this plan, core files already get fresh file notes from descriptors
        desc_covered = set()
        if run_l1 and gs["use_descriptors"]:
            for a in core_atoms_plan:
                desc_covered.update(a["files"])
        l2_paths = [p for p in selected if p not in desc_covered]
        q_l2 = _build_l2_queries(
            pkg_dir, knowledge_dir, l2_paths,
            batch_tokens=int(gs["file_note_batch_tokens"]),
            batch_files=int(gs["file_note_batch_files"]),
            repo=repo, gs=gs,
        ) if l2_paths else []
        add_stage("L2:file_notes", q_l2)

    if level >= 3:
        q_l3, skipped_doc = _build_l3_queries(pkg_dir, knowledge_dir, repo, selected,
                                              skip_documented=skip_documented,
                                              batch_tokens=int(gs["batch_tokens"]),
                                              batch_files=int(gs["batch_files"]))
        add_stage("L3:file_symbol_notes", q_l3)

    if level >= 4:
        q_l4, sliced = _build_l4_queries(pkg_dir, repo, selected, cfg=cfg)
        add_stage("L4:function_regions", q_l4)
    else:
        sliced = []

    if audit_n and audit_n > 0:
        n_batches = max(1, (audit_n + 9) // 10)
        stages.append({"stage": f"AUDIT:{audit_n}_notes", "queries": n_batches, "cached": 0,
                       "to_run": n_batches, "input_tokens": audit_n * 450, "tier": "fast"})
        total_calls += n_batches
        total_input_tokens += audit_n * 450

    return {
        "level": level,
        "level_description": LEVELS[level],
        "scope": only or "all",
        "map_reduce": use_map_reduce,
        "use_descriptors": bool(gs["use_descriptors"]),
        "regimes": regime_counts,
        "settings": gs,
        "indexed_files": len(inv),
        "selected_files": len(selected),
        "long_functions_selected": len(sliced),
        "skipped_documented_symbols": skipped_doc,
        "stages": stages,
        "total_queries": total_calls,
        "cached_queries": total_cached,
        "queries_to_run": total_calls - total_cached,
        "estimated_input_tokens": total_input_tokens,
        "max_possible_calls_with_repairs": (total_calls - total_cached) * (1 + MAX_REPAIRS),
    }


def plan_all_levels(pkg_dir, knowledge_dir, repo, only=None, skip_documented=False,
                    cache_dir=None, backend_name="claude-cli", model_high=None, model_fast=None,
                    cfg=None, update=False):
    """Compute exact plans for levels 0..4 in a single pass (for interactive level picker and --estimate)."""
    p4 = plan_generation(
        pkg_dir, knowledge_dir, repo, level=4, only=only, skip_documented=skip_documented,
        cache_dir=cache_dir, backend_name=backend_name, model_high=model_high, model_fast=model_fast,
        cfg=cfg, update=update,
    )
    # Level 2 is the only stage not included in level 4's stage list (L3 supersedes L2 file notes).
    gs = p4["settings"]
    inv_rows = load_pkg(pkg_dir, "skeleton/inventory.json")
    inv = {r["path"]: r for r in inv_rows}
    eff_only = "stale" if (update and not only) else only
    selected = select_scope(pkg_dir, knowledge_dir, only=eff_only, repo=repo, level=2,
                            skip_documented=skip_documented, cfg=cfg)
    l1_stages = [s for s in p4["stages"] if s["stage"].startswith("L1:")]
    l3_stages = [s for s in p4["stages"] if s["stage"].startswith("L3:")]
    l4_stages = [s for s in p4["stages"] if s["stage"].startswith("L4:")]
    l0_stages = [s for s in p4["stages"] if s["stage"].startswith("L0:")]

    # Estimate L2 file_notes stage once (files not already covered by L1 descriptors)
    desc_covered = set()
    if l1_stages and gs.get("use_descriptors") and inv:
        atoms_all = build_file_atoms(pkg_dir)
        core_atoms = [a for a in atoms_all if a["class"] == "code"]
        if not core_atoms:
            core_atoms = [a for a in atoms_all if a["class"] != "test"] or atoms_all
        for a in core_atoms:
            desc_covered.update(a["files"])
    l2_paths = [p for p in selected if p not in desc_covered]
    if l2_paths:
        q_l2 = _build_l2_queries(
            pkg_dir, knowledge_dir, l2_paths,
            batch_tokens=int(gs["file_note_batch_tokens"]),
            batch_files=int(gs["file_note_batch_files"]),
            repo=repo, gs=gs,
        )
        cache = ResponseCache(cache_dir) if cache_dir else ResponseCache(None)
        cached_n = 0
        toks = 0
        for q in q_l2:
            toks += q.input_tokens
            ckey = cache.key_for(q.kind, q.system, q.prompt, q.schema, backend_name, model_fast)
            if cache.has(ckey):
                cached_n += 1
        l2_stages = [{
            "stage": "L2:file_notes",
            "queries": len(q_l2),
            "cached": cached_n,
            "to_run": len(q_l2) - cached_n,
            "input_tokens": toks,
            "tier": "fast",
        }]
    else:
        l2_stages = []

    def _pack(lv, st_list):
        tot = sum(s["queries"] for s in st_list)
        cac = sum(s["cached"] for s in st_list)
        tok = sum(s["input_tokens"] for s in st_list)
        return {
            "level": lv,
            "level_description": LEVELS[lv],
            "indexed_files": p4["indexed_files"],
            "selected_files": p4["selected_files"],
            "stages": st_list,
            "total_queries": tot,
            "cached_queries": cac,
            "queries_to_run": tot - cac,
            "estimated_input_tokens": tok,
        }

    return {
        0: _pack(0, l0_stages),
        1: _pack(1, l0_stages + l1_stages),
        2: _pack(2, l0_stages + l1_stages + l2_stages),
        3: _pack(3, l0_stages + l1_stages + l3_stages),
        4: _pack(4, l0_stages + l1_stages + l3_stages + l4_stages),
    }


def run_generation(pkg_dir, knowledge_dir, repo, level=0, only=None, backend=None,
                   summarizer_backend=None, backend_name="claude-cli", model_high=None, model_fast=None,
                   cmd=None, base_url=None, api_key_env=None, cache_dir=None, skip_documented=False,
                   audit_n=0, workers=1, batch_tokens=None, batch_files=None,
                   map_reduce_threshold=None, settings_overrides=None,
                   dry_run=False, config=None, log=print, date=None, update=False):
    """Run the deterministic knowledge generator at the chosen exploration level (0..4)."""
    if level not in LEVELS:
        raise ValueError(f"level must be 0..4, got {level}")
    if update and not only:
        only = "stale"
    date = date or datetime.date.today().isoformat()
    cfg = resolve_config(config, repo=repo, knowledge=knowledge_dir if os.path.isdir(knowledge_dir) else None)
    ov = dict(settings_overrides or {})
    if batch_tokens is not None:
        ov["batch_tokens"] = batch_tokens
    if batch_files is not None:
        ov["batch_files"] = batch_files
    if map_reduce_threshold is not None:
        ov["map_reduce_threshold"] = map_reduce_threshold
    gs = resolve_generate_settings(cfg, ov)
    if cache_dir is None:
        cache_dir = os.path.join(os.path.dirname(os.path.abspath(knowledge_dir)), ".lantern-cache", "llm")

    if dry_run:
        plan = plan_generation(
            pkg_dir, knowledge_dir, repo, level=level, only=only,
            skip_documented=skip_documented, audit_n=audit_n, cache_dir=cache_dir,
            backend_name=backend.name if backend else backend_name,
            model_high=model_high, model_fast=model_fast,
            settings_overrides=ov, cfg=cfg, update=update,
        )
        log(f"generate plan (level {level}: {plan['level_description']})")
        log(f"  scope: {plan['scope']} ({plan['selected_files']} of {plan['indexed_files']} indexed files)")
        if plan["regimes"]:
            log(f"  file regimes: {plan['regimes']}")
        for st in plan["stages"]:
            log(f"  {st['stage']:22s} queries={st['queries']:3d} (cached={st['cached']}, to_run={st['to_run']}) "
                f"est_in_tokens={st['input_tokens']:,} tier={st['tier']}")
        log(f"  TOTAL: {plan['queries_to_run']} LLM calls to run ({plan['cached_queries']} cached), "
            f"est {plan['estimated_input_tokens']:,} input tokens "
            f"(hard ceiling with repairs: {plan['max_possible_calls_with_repairs']} calls)")
        return plan

    # Incremental update: re-anchor, prune deleted files, and place new files BEFORE baseline/L1
    t_run_start = time.monotonic()
    update_summary = None
    if update and os.path.isdir(knowledge_dir):
        inv_pre = {r["path"]: r for r in load_pkg(pkg_dir, "skeleton/inventory.json")}
        update_summary = _prepare_incremental_update(pkg_dir, knowledge_dir, repo, inv_pre, log=log)

    # Always ensure Level 0 baseline exists first (0 LLM calls, preserves non-baseline items)
    t_l0 = time.monotonic()
    baseline_summary = build_baseline(pkg_dir, knowledge_dir, repo, cfg=cfg, log=log, date=date)
    t_l0_secs = round(time.monotonic() - t_l0, 2)

    stats = {
        "level": level,
        "scope": only or "all",
        "update": update_summary,
        "settings": gs,
        "regimes": {},
        "llm_calls": 0,
        "cache_hits": 0,
        "repairs": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "wall_seconds": 0.0,
        "stage_seconds": {"baseline": t_l0_secs},
        "findings": [],
        "audit": [],
        "baseline": baseline_summary,
    }

    if level == 0:
        errs = check_mod.check(knowledge_dir, os.path.join(pkg_dir, "index.sqlite"), repo, log=lambda _: None, config=config)
        stats["check_errors"] = len(errs)
        stats["check_error_samples"] = errs[:20]
        stats["wall_seconds"] = round(time.monotonic() - t_run_start, 2)
        _write_report(knowledge_dir, stats)
        log(f"generate done (level 0): {stats['wall_seconds']:.1f}s wall, {len(errs)} check errors")
        return stats

    if backend is None:
        backend = make_backend(
            backend_name, model_high=model_high, model_fast=model_fast,
            cmd=cmd, base_url=base_url, api_key_env=api_key_env,
            timeout=int(gs["llm_timeout"]), max_tokens=int(gs["llm_max_tokens"]),
        )
    if backend is None:
        raise LLMError(f"level {level} requires an LLM backend (got 'none')")

    if summarizer_backend is None:
        if gs["summarizer_backend"]:
            summarizer_backend = make_backend(
                gs["summarizer_backend"],
                model_high=gs["summarizer_model"] or None,
                model_fast=gs["summarizer_model"] or None,
                cmd=gs["summarizer_cmd"] or None,
                base_url=gs["summarizer_base_url"] or None,
                api_key_env=gs["summarizer_api_key_env"] or None,
                timeout=int(gs["llm_timeout"]),
                max_tokens=int(gs["llm_max_tokens"]),
            )
        else:
            summarizer_backend = backend

    cache = ResponseCache(cache_dir)
    index_path = os.path.join(pkg_dir, "index.sqlite")
    inv = {r["path"]: r for r in load_pkg(pkg_dir, "skeleton/inventory.json")}
    project_name = cfg.name or os.path.basename(os.path.abspath(repo))

    def prov(usage, prompt_name, inputs=None):
        return K.provenance(usage.get("model") or backend.name, prompt_name, VERSION, date, inputs=inputs)

    def run_batch_queries(queries, validator_fn, use_backend=None, normalizer_fn=None, missing_context_fn_factory=None):
        be = use_backend or backend
        results = []
        if workers > 1 and len(queries) > 1:
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
                futs = {
                    ex.submit(
                        _execute_query, q, be, cache, validator_fn(q), stats, log,
                        normalizer_fn(q) if normalizer_fn else None,
                        missing_context_fn_factory(q) if missing_context_fn_factory else None,
                    ): q
                    for q in queries
                }
                for fut in concurrent.futures.as_completed(futs):
                    q = futs[fut]
                    res, usage, errs = fut.result()
                    results.append((q, res, usage, errs))
            results.sort(key=lambda x: x[0].id)
        else:
            for q in queries:
                norm = normalizer_fn(q) if normalizer_fn else None
                mcf = missing_context_fn_factory(q) if missing_context_fn_factory else None
                res, usage, errs = _execute_query(q, be, cache, validator_fn(q), stats, log,
                                                  normalizer=norm, missing_context_fn=mcf)
                results.append((q, res, usage, errs))
        return results

    # ---- Level 1: Descriptors (4-regime), Concepts, Project Summary, Layers, Glossary ----
    stale_only = bool(update or (only and only.strip().lower() == "stale"))
    atoms = build_file_atoms(pkg_dir) if inv else []
    core_atoms = [a for a in atoms if a["class"] == "code"]
    test_atoms = [a for a in atoms if a["class"] == "test"]
    gen_atoms = [a for a in atoms if a["class"] == "generated"]
    if not core_atoms and atoms:
        core_atoms = [a for a in atoms if a["class"] != "test"] or atoms
        gen_atoms = [a for a in gen_atoms if a not in core_atoms]
        test_atoms = [a for a in test_atoms if a not in core_atoms]

    run_l1 = level >= 1 and bool(atoms) and (not stale_only or _structure_changed(pkg_dir, knowledge_dir))
    use_map_reduce = len(core_atoms) > int(gs["map_reduce_threshold"])
    stats["map_reduce"] = use_map_reduce
    l1_resolver = index_resolver(index_path, cfg, repo, set(), K.load(knowledge_dir))
    if run_l1:
        log(f"level 1: querying {'descriptors + ' if gs['use_descriptors'] else ''}"
            f"concept tree ({'map-reduce' if use_map_reduce else 'atom_ids'}), "
            "project summary, layers/folders (band_ids) and glossary...")
        existing = K.read_dir(knowledge_dir)
        existing_proj = (existing.get("project.json") or {}).get("project") or {}
        stats_pkg = load_pkg(pkg_dir, "stats.json")
        seed_proj = _seed_project_info(
            repo, project_name, existing_proj if _is_reviewed(existing_proj) else None, stats=stats_pkg
        )

        # 1a. File atoms + optional 4-regime descriptor summarizer stage
        dossier = concept_dossier(pkg_dir)
        layer_draft = scc_layers(pkg_dir, cfg=cfg)
        core_atom_map = {a["atom_id"]: list(a["files"]) for a in core_atoms}
        descriptors = {}
        desc_written_files = set()
        if gs["use_descriptors"]:
            ev = extract_file_evidence(pkg_dir, repo, gs=gs, cfg=cfg)
            for item in ev.values():
                r = item["regime"]
                stats["regimes"][r] = stats["regimes"].get(r, 0) + 1
            q_desc = _batch_descriptor_queries(core_atoms, ev, seed_proj, gs)
            desc_out = run_batch_queries(
                q_desc,
                lambda q: (lambda d, _q=q: _validate_descriptors_batch(d, _q.meta["atom_ids"])),
                use_backend=summarizer_backend,
            )
            parts = K.read_dir(knowledge_dir)
            desc_updates = {}
            for q, rd, d_usage, ed in desc_out:
                if not ed:
                    for item in rd.get("descriptors") or []:
                        aid = item["atom_id"]
                        descriptors[aid] = item
                        atom_files = core_atom_map.get(aid) or []
                        # Persist descriptor role directly as file note (normalized citations; avoids duplicate L2 query)
                        for p in atom_files:
                            rel = f"files/{p}.json"
                            doc = dict(parts.get(rel) or {"path": p})
                            if _is_baseline_or_empty(doc.get("note")):
                                sha = (inv.get(p) or {}).get("sha256") or ""
                                clean_role = _normalize_citations(item["role"].strip(), l1_resolver, context_paths=[p] + atom_files)
                                doc["note"] = {
                                    "plain": clean_role,
                                    "sha256": sha,
                                    "provenance": prov(d_usage, "generate:file_descriptors", {"file:" + p: sha}),
                                }
                                desc_updates[rel] = doc
                                parts[rel] = doc
                                desc_written_files.add(p)
                            elif not _is_reviewed(doc.get("note")) and (doc.get("note") or {}).get("sha256") == (inv.get(p) or {}).get("sha256"):
                                desc_written_files.add(p)
                else:
                    stats["findings"].append({"query": q.id, "errors": ed})
            if desc_updates:
                K.write_dir(desc_updates, knowledge_dir)

        # 1b. concept_tree (direct core atom_ids OR batched semantic sub-split map-reduce; tests/generated deterministic)
        leaf_max_files = int(gs["leaf_max_files"])
        if use_map_reduce:
            core_path_to_aid = {fp: aid for aid, fps in core_atom_map.items() for fp in fps}
            atom_sig = compute_unit_graph_signals(pkg_dir, core_path_to_aid, list(core_path_to_aid))
            atom_sym_w = atom_sig["sym_weights"]
            c_groups = _cluster_atom_groups(
                dossier, core_atoms, descriptors,
                max_tokens=int(gs["card_batch_tokens"]),
                max_files=leaf_max_files * 3,
                atom_sym_weights=atom_sym_w,
                atom_map=core_atom_map,
            )
            q_cards = _batch_cluster_card_queries(c_groups, seed_proj,
                                                  max_tokens=int(gs["card_batch_tokens"]),
                                                  max_groups=int(gs["card_batch_groups"]))
            card_out = run_batch_queries(
                q_cards,
                lambda q: (lambda d, _q=q: _validate_cluster_cards_batch(d, _q.meta["atom_ids"])),
                use_backend=summarizer_backend,
            )
            cards = []
            seen_aids = set()
            seen_cids = set()

            def _harvest_card(card):
                aids = [a for a in (card.get("atom_ids") or []) if a in core_atom_map and a not in seen_aids]
                if not aids:
                    return None
                cid = str(card.get("id") or "card")
                while cid in seen_cids:
                    cid += "-x"
                seen_cids.add(cid)
                seen_aids.update(aids)
                return dict(card, id=cid, atom_ids=aids)

            for q, rc, _, ec in card_out:
                if ec:
                    stats["findings"].append({"query": q.id, "errors": ec})
                if isinstance(rc, dict):
                    for card in rc.get("cards") or []:
                        if isinstance(card, dict):
                            hc = _harvest_card(card)
                            if hc:
                                cards.append(hc)
            missing_aids = sorted(set(core_atom_map) - seen_aids)
            if missing_aids:
                # Attach missing atoms to their strongest graph-coupled harvested card, else partition via sub-Louvain
                aid_to_card = {a: c for c in cards for a in c["atom_ids"]}
                still_missing = []
                for aid in missing_aids:
                    best_c = None
                    best_w = 0.0
                    for (u, v), w in atom_sym_w.items():
                        other = v if u == aid else (u if v == aid else None)
                        if other is not None and other in aid_to_card and w > best_w:
                            best_w = w
                            best_c = aid_to_card[other]
                    if best_c is not None:
                        best_c["atom_ids"].append(aid)
                        seen_aids.add(aid)
                    else:
                        still_missing.append({"atom_id": aid})
                if still_missing:
                    sub_parts = _partition_atoms_sub_louvain(
                        still_missing, atom_sym_w, max_files=leaf_max_files, atom_map=core_atom_map
                    )
                    for idx, pt in enumerate(sub_parts, 1):
                        aids = [r["atom_id"] for r in pt]
                        roles = [((descriptors or {}).get(a) or {}).get("role") or "" for a in aids[:3]]
                        role = " ".join(r for r in roles if r)[:280] or "Supporting module files."
                        hc = _harvest_card({
                            "id": f"rec-group-{idx}",
                            "title": f"Supporting group {idx}",
                            "role": role,
                            "atom_ids": aids,
                            "inputs": "",
                            "outputs": "",
                        })
                        if hc:
                            cards.append(hc)
            cards, card_sig = _enrich_cards_with_graph(
                cards, core_atom_map, inv, pkg_dir, layer_draft, gs, atom_sym_weights=atom_sym_w
            )
            n_side = (1 if test_atoms else 0) + (1 if gen_atoms else 0)
            res_c, usage_c = _run_top_down_reduce(
                cards, card_sig, core_atom_map, dossier, seed_proj, n_side, gs,
                backend, summarizer_backend, cache, stats, log, run_batch_queries,
            )
            errs_c = []
            c_prov_inputs = {"stage": "top_down_reduce", "cards": len(cards)}
        else:
            q_conc = build_concept_tree_atoms_query(core_atoms, descriptors, dossier, seed_proj)
            res_raw, usage_c, errs_c = _execute_query(
                q_conc, backend, cache,
                lambda d: _validate_concept_atoms(d, core_atom_map),
                stats, log,
                missing_context_fn=lambda raw, _errs: sorted(
                    set(core_atom_map) - {
                        aid for c in (raw.get("concepts") or []) if isinstance(c, dict)
                        for aid in (c.get("atom_ids") or [])
                    }
                ),
            )
            res_c = _expand_concept_atoms(res_raw, core_atom_map) if not errs_c else None
            c_prov_inputs = {"query": q_conc.digest()}
        if not errs_c and res_c is not None:
            res_c = _attach_test_concepts(res_c, test_atoms, max_files=leaf_max_files)
            res_c = _attach_generated_concepts(res_c, gen_atoms, max_files=leaf_max_files)
            res_c["flows"] = _run_grounded_flows(
                pkg_dir, res_c["concepts"], res_c.get("flows"), seed_proj, gs,
                summarizer_backend, cache, stats, log, run_batch_queries, run_llm=use_map_reduce, cfg=cfg,
            )
            c_prov = prov(usage_c, "generate:concept_tree", c_prov_inputs)
            concepts_out = []
            for c in res_c["concepts"]:
                item = {
                    "id": c["id"],
                    "title": c["title"],
                    "parent": c["parent"],
                    "order": c["order"],
                    "plain": _normalize_citations(c["plain"], l1_resolver),
                    "provenance": dict(c_prov),
                }
                if c.get("kind") == "program":
                    item["kind"] = "program"
                if c.get("side"):
                    item["side"] = True
                if c.get("members"):
                    item["members"] = c["members"]
                if c.get("math"):
                    item["math"] = c["math"]
                concepts_out.append(item)
            flows_out = [
                {"from": fl["from"], "to": fl["to"], "label": _normalize_citations(fl["label"], l1_resolver), "provenance": dict(c_prov)}
                for fl in res_c.get("flows") or []
            ]
            K.write_dir({"concepts.json": {"concepts": concepts_out, "flows": flows_out}}, knowledge_dir)
        else:
            stats["findings"].append({"query": "L1:concept_tree", "errors": errs_c})

        # Refresh resolver now that concepts.json is written
        l1_resolver = index_resolver(index_path, cfg, repo, set(), K.load(knowledge_dir))
        cur_cons = (K.read_dir(knowledge_dir).get("concepts.json") or {}).get("concepts") or []

        # 1c. project_goals (runs after concept_tree so summary reflects actual discovered subsystems)
        proj_info = existing_proj
        if not _is_reviewed(proj_info):
            q = build_project_goals_query(pkg_dir, repo, project_name, concepts=cur_cons)
            res, usage, errs = _execute_query(q, backend, cache, None, stats, log)
            if not errs:
                proj_doc = existing.get("project.json") or {"format": K.FORMAT, "settings": {}}
                proj_doc["project"] = {
                    "title": res["title"].strip(),
                    "plain": _normalize_citations(res["plain"].strip(), l1_resolver),
                    "provenance": prov(usage, "generate:project_goals", {"query": q.digest()}),
                }
                K.write_dir({"project.json": proj_doc}, knowledge_dir)
                proj_info = {"title": res["title"], "plain": proj_doc["project"]["plain"]}
                # Sync root concept summary from generated project_goals (unless human-reviewed)
                cdoc_sync = (K.read_dir(knowledge_dir).get("concepts.json") or {})
                cons_sync = list(cdoc_sync.get("concepts") or [])
                root_updated = False
                for c in cons_sync:
                    if c.get("parent") is None and not _is_reviewed(c):
                        rp = _first_sentence(proj_info["plain"], 260)
                        # Rewrite bare folder-like slash tokens outside [[...]] citations and URLs (keep I/O, C/C++)
                        parts_rp = re.split(r"(\[\[[^\]]+\]\]|https?://\S+)", rp)
                        for pi in range(0, len(parts_rp), 2):
                            parts_rp[pi] = re.sub(
                                r"\b([a-z0-9_.-]{2,})/([a-z0-9_./-]{2,})\b",
                                lambda m: m.group(0).replace("/", " and "),
                                parts_rp[pi],
                            )
                        rp = "".join(parts_rp)
                        if len(rp) >= 12:
                            c["plain"] = rp
                            if proj_info["title"].strip():
                                c["title"] = proj_info["title"].strip()
                            root_updated = True
                        break
                if root_updated:
                    cdoc_sync["concepts"] = cons_sync
                    K.write_dir({"concepts.json": cdoc_sync}, knowledge_dir)
            else:
                stats["findings"].append({"query": q.id, "errors": errs})
                proj_info = seed_proj

        # 1d. layers_folders (always uses band_ids indirection at every repo size)
        q_lay = build_layers_bands_query(layer_draft, inv, proj_info)
        res_l_raw, usage_l, errs_l = _execute_query(
            q_lay, backend, cache,
            lambda d: _validate_layer_bands(d, q_lay.meta["band_map"], q_lay.meta["expected_files"],
                                            q_lay.meta["expected_folders"], q_lay.meta["external"]),
            stats, log,
        )
        res_l = _expand_layer_bands(res_l_raw, q_lay.meta["band_map"]) if not errs_l else None
        if not errs_l and res_l is not None:
            l_prov = prov(usage_l, "generate:layers_folders", {"query": q_lay.digest()})
            layers_out = []
            max_main_ord = -1
            for l in res_l["layers"]:
                item = {
                    "id": l["id"],
                    "title": l["title"],
                    "order": l["order"],
                    "plain": _normalize_citations(l["plain"], l1_resolver),
                    "members": l["members"],
                    "provenance": dict(l_prov),
                }
                if l.get("side"):
                    item["side"] = True
                else:
                    max_main_ord = max(max_main_ord, int(l["order"]))
                layers_out.append(item)
            if layer_draft.get("external"):
                layers_out.append({
                    "id": "external",
                    "title": "External libraries",
                    "order": max_main_ord + 1,
                    "plain": "External libraries referenced through includes or imports.",
                    "members": [],
                    "external": layer_draft["external"],
                    "provenance": dict(l_prov),
                })
            K.write_dir({"layers.json": {"layers": layers_out}}, knowledge_dir)
            folders_out = {
                "format": 1,
                "folders": [
                    {
                        "path": f["path"],
                        "title": f["title"],
                        "summary": _normalize_citations(f["summary"], l1_resolver),
                        "description": _normalize_citations(f.get("description") or "", l1_resolver),
                        "provenance": dict(l_prov),
                    }
                    for f in res_l["folders"]
                ],
            }
            with open(os.path.join(knowledge_dir, "folders.json"), "w", encoding="utf-8") as f:
                f.write(K.dumps(folders_out))
        else:
            stats["findings"].append({"query": q_lay.id, "errors": errs_l})

        # 1e. glossary
        l1_resolver = index_resolver(index_path, cfg, repo, set(), K.load(knowledge_dir))
        cands = extract_glossary_candidates(pkg_dir, index_path)
        if cands:
            q_gl = build_glossary_query(cands, cur_cons, proj_info)
            res_g, usage_g, errs_g = _execute_query(q_gl, backend, cache, _validate_glossary, stats, log)
            if not errs_g and res_g.get("terms"):
                g_prov = prov(usage_g, "generate:glossary", {"query": q_gl.digest()})
                gl_out = {
                    "format": 1,
                    "terms": [
                        {
                            "id": t["id"],
                            "term": t["term"],
                            "aliases": t.get("aliases") or [],
                            "case": t.get("case") or "fold",
                            "plain": _normalize_citations(t["plain"], l1_resolver),
                            "provenance": dict(g_prov),
                        }
                        for t in res_g["terms"]
                    ],
                }
                with open(os.path.join(knowledge_dir, "glossary.json"), "w", encoding="utf-8") as f:
                    f.write(K.dumps(gl_out))
            elif errs_g:
                stats["findings"].append({"query": q_gl.id, "errors": errs_g})

    selected = select_scope(pkg_dir, knowledge_dir, only=only, repo=repo, level=level,
                            skip_documented=skip_documented, cfg=cfg)
    if update_summary is not None:
        update_summary["stale_files"] = list(selected)
        update_summary["preserved_files"] = max(0, len(inv) - len(selected))
    resolver = index_resolver(index_path, cfg, repo, set(), K.load(knowledge_dir))

    # ---- Level 2: File Notes (only when level == 2; skips files already populated by descriptors) ----
    if level == 2 and selected:
        cur_parts = K.read_dir(knowledge_dir)
        l2_needed = []
        for p in selected:
            doc = cur_parts.get(f"files/{p}.json") or {}
            note = doc.get("note")
            cur_sha = (inv.get(p) or {}).get("sha256") or ""
            # Skip if reviewed, or already populated by a fresh non-baseline note (e.g. from L1:descriptors)
            if _is_reviewed(note):
                continue
            if note and not _is_baseline_or_empty(note) and (not cur_sha or note.get("sha256") == cur_sha):
                continue
            l2_needed.append(p)
        q_l2 = _build_l2_queries(
            pkg_dir, knowledge_dir, l2_needed,
            batch_tokens=int(gs["file_note_batch_tokens"]),
            batch_files=int(gs["file_note_batch_files"]),
            repo=repo, gs=gs,
        ) if l2_needed else []
        if q_l2:
            log(f"level 2: running {len(q_l2)} file-note batches for {len(l2_needed)} files "
                f"({len(selected) - len(l2_needed)} already covered by fresh notes/descriptors)...")
        else:
            log(f"level 2: all {len(selected)} selected files already have fresh notes from descriptors")
        batch_out = run_batch_queries(
            q_l2,
            lambda q: (lambda d, _q=q: _validate_file_batch(d, _q.meta["paths"], resolver=resolver)),
            normalizer_fn=lambda q: (lambda d: _normalize_file_batch_citations(d, resolver)),
        ) if q_l2 else []
        parts = K.read_dir(knowledge_dir)
        updates = {}
        for q, res, usage, errs in batch_out:
            if errs:
                stats["findings"].append({"query": q.id, "errors": errs})
                continue
            for fobj in res["files"]:
                p = fobj["path"]
                rel = f"files/{p}.json"
                doc = dict(parts.get(rel) or {"path": p})
                if _is_reviewed(doc.get("note")):
                    continue
                sha = (inv.get(p) or {}).get("sha256") or ""
                doc["note"] = {
                    "plain": fobj["plain"].strip(),
                    "sha256": sha,
                    "provenance": prov(usage, "generate:file_notes", {"file:" + p: sha}),
                }
                updates[rel] = doc
                parts[rel] = doc
        if updates:
            K.write_dir(updates, knowledge_dir)

    # ---- Level 3: File + Public Symbol Notes in one pass ----
    if level >= 3 and selected:
        q_l3, skipped_doc = _build_l3_queries(pkg_dir, knowledge_dir, repo, selected,
                                              skip_documented=skip_documented,
                                              batch_tokens=int(gs["batch_tokens"]),
                                              batch_files=int(gs["batch_files"]))
        stats["skipped_documented_symbols"] = skipped_doc
        log(f"level 3: running {len(q_l3)} file+symbol batches for {len(selected)} files "
            f"(skipped {skipped_doc} documented symbols)...")
        batch_out = run_batch_queries(
            q_l3,
            lambda q: (lambda d, _q=q: _validate_file_batch(d, _q.meta["paths"],
                                                            expected_symbols=_q.meta["expected_symbols"],
                                                            resolver=resolver)),
            normalizer_fn=lambda q: (lambda d: _normalize_file_batch_citations(d, resolver)),
        )
        parts = K.read_dir(knowledge_dir)
        updates = {}
        for q, res, usage, errs in batch_out:
            if errs:
                stats["findings"].append({"query": q.id, "errors": errs})
                continue
            for fobj in res["files"]:
                p = fobj["path"]
                rel = f"files/{p}.json"
                doc = dict(parts.get(rel) or {"path": p})
                sha = (inv.get(p) or {}).get("sha256") or ""
                if not _is_reviewed(doc.get("note")):
                    doc["note"] = {
                        "plain": fobj["plain"].strip(),
                        "sha256": sha,
                        "provenance": prov(usage, "generate:file_symbol_notes", {"file:" + p: sha}),
                    }
                sym_map = dict(doc.get("symbols") or {})
                for sobj in fobj.get("symbols") or []:
                    key = sobj["key"]
                    if _is_reviewed(sym_map.get(key)):
                        continue
                    entry = {
                        "plain": sobj["plain"].strip(),
                        "provenance": prov(usage, "generate:file_symbol_notes", {K.symbol_target(key, p): q.digest()}),
                    }
                    if sobj.get("math"):
                        entry["math"] = sobj["math"]
                    sym_map[key] = entry
                if sym_map:
                    doc["symbols"] = sym_map
                updates[rel] = doc
                parts[rel] = doc
        if updates:
            K.write_dir(updates, knowledge_dir)

    # ---- Level 4: Function Regions (pre-sliced) ----
    if level >= 4 and selected:
        q_l4, sliced = _build_l4_queries(pkg_dir, repo, selected, cfg=cfg)
        log(f"level 4: running {len(q_l4)} region batches for {len(sliced)} long functions...")
        batch_out = run_batch_queries(
            q_l4, lambda q: (lambda d, _q=q: _validate_region_batch(d, _q.meta["functions"]))
        )
        parts = K.read_dir(knowledge_dir)
        by_file_new = {}
        for q, res, usage, errs in batch_out:
            if errs:
                stats["findings"].append({"query": q.id, "errors": errs})
                continue
            r_prov = prov(usage, "generate:function_regions", {"query": q.digest()})
            for fn in res["functions"]:
                by_file_new.setdefault(fn["path"], []).append((fn, r_prov))

        updates = {}
        for p, fn_list in sorted(by_file_new.items()):
            rel = f"files/{p}.json"
            doc = dict(parts.get(rel) or {"path": p})
            orig_regs = doc.get("regions") or []
            # Keep reviewed regions plus non-baseline region families that do not overlap any new range.
            # Drop overlapping non-reviewed families atomically (root + descendants) so parents never lose children.
            new_ranges = [tuple(fn["lines"]) for fn, _ in fn_list]
            reviewed_idx = set()
            reviewed_ranges = []
            for idx, r in enumerate(orig_regs):
                if _is_reviewed(r):
                    reviewed_idx.add(idx)
                    reviewed_ranges.append((r["lines"][0], r["lines"][1]))

            def _root_of(idx):
                cur = idx
                seen_r = set()
                while cur is not None and cur not in seen_r and 0 <= cur < len(orig_regs):
                    seen_r.add(cur)
                    par = orig_regs[cur].get("parent")
                    if par is None or par == cur:
                        return cur
                    cur = par
                return idx

            bad_roots = set()
            for idx, r in enumerate(orig_regs):
                if idx in reviewed_idx:
                    continue
                if _is_baseline_or_empty(r):
                    bad_roots.add(_root_of(idx))
                    continue
                ra, rb = r["lines"][0], r["lines"][1]
                if any(not (rb < a or b < ra) for a, b in new_ranges):
                    bad_roots.add(_root_of(idx))

            kept_idx = [
                idx for idx, r in enumerate(orig_regs)
                if idx in reviewed_idx or (not _is_baseline_or_empty(r) and _root_of(idx) not in bad_roots)
            ]
            old_to_new = {old_i: new_i for new_i, old_i in enumerate(kept_idx)}
            merged = []
            for old_i in kept_idx:
                r = dict(orig_regs[old_i])
                par = r.get("parent")
                r["parent"] = old_to_new.get(par) if par is not None else None
                merged.append(r)
            # Build clean parent/child list for newly generated functions not overlapping reviewed regions
            for fn, r_prov in sorted(fn_list, key=lambda x: x[0]["lines"][0]):
                fa, fb = fn["lines"][0], fn["lines"][1]
                if any(not (rb < fa or fb < ra) for ra, rb in reviewed_ranges):
                    continue
                parent_idx = len(merged)
                merged.append({
                    "lines": fn["lines"],
                    "kind": "function",
                    "title": fn["title"].strip(),
                    "plain": _normalize_citations(fn["plain"].strip(), resolver, context_paths=[p]),
                    "parent": None,
                    "provenance": dict(r_prov),
                })
                for sec in sorted(fn["sections"], key=lambda s: s["lines"][0]):
                    item = {
                        "lines": sec["lines"],
                        "kind": sec["kind"],
                        "title": sec["title"].strip(),
                        "plain": _normalize_citations(sec["plain"].strip(), resolver, context_paths=[p]),
                        "parent": parent_idx,
                        "provenance": dict(r_prov),
                    }
                    if sec.get("math"):
                        item["math"] = sec["math"]
                    merged.append(item)
            doc["regions"] = merged
            updates[rel] = doc
            parts[rel] = doc
        if updates:
            K.write_dir(updates, knowledge_dir)
        # Re-run fill-regions to cover remaining non-function C++ lines cleanly
        fill_mod.run(knowledge_dir, index_path, repo, write=True, date=date, log=lambda _: None, config=config)

    # Stamp all sha256 hashes and citation records
    reanchor_mod.stamp(knowledge_dir, repo, index_path, write=True, log=lambda _: None)

    # Optional bounded semantic audit (--audit N)
    if audit_n and audit_n > 0:
        stats["audit"] = _run_bounded_audit(pkg_dir, knowledge_dir, repo, audit_n, backend, cache, stats, log, gs=gs, cfg=cfg)

    # Mechanical check summary
    errs = check_mod.check(knowledge_dir, index_path, repo, log=lambda _: None, config=config)
    stats["check_errors"] = len(errs)
    stats["check_error_samples"] = errs[:20]
    stats["wall_seconds"] = round(time.monotonic() - t_run_start, 2)
    _write_report(knowledge_dir, stats)
    log(f"generate done (level {level}): {stats['wall_seconds']:.1f}s wall, {stats['llm_calls']} LLM calls, "
        f"{stats['cache_hits']} cache hits, {stats['repairs']} repairs, "
        f"{len(stats['findings'])} query findings, {len(errs)} check errors")
    return stats


def _run_bounded_audit(pkg_dir, knowledge_dir, repo, audit_n, backend, cache, stats, log, gs=None, cfg=None):
    """Stateless semantic audit of at most audit_n written notes, prioritizing documented-regime files."""
    rank = {r["path"]: r["rank"] for r in load_pkg(pkg_dir, "evidence/centrality_files.json")}
    content = K.load(knowledge_dir)
    gs = gs or resolve_generate_settings(cfg)
    ev = extract_file_evidence(pkg_dir, repo, gs=gs, cfg=cfg)
    ix = IndexView(os.path.join(pkg_dir, "index.sqlite"))
    try:
        from collections import Counter as _Counter
        func_in_deg = _Counter()
        for r in ix.rels:
            if r["kind"] == "calls" and r["dst"] is not None:
                func_in_deg[r["dst"]] += 1
        syms_by_path = {}
        for s in ix.symbols.values():
            syms_by_path.setdefault(ix.path(s["file_id"]), []).append(s)
    finally:
        ix.db.close()

    def _audit_key(kv):
        p = kv[0]
        is_doc = 0 if (ev.get(p) or {}).get("regime") == "documented" else 1
        return (is_doc, rank.get(p, 999999), p)

    candidates = []
    for p, note in sorted((content.get("files") or {}).items(), key=_audit_key):
        if _is_baseline_or_empty(note):
            continue
        lines = _read_lines(repo, p)
        snippet, _, _ = _slice_opaque(lines, p, syms_by_path.get(p, []), func_in_deg, gs)
        candidates.append({"target": "file:" + p, "note": note.get("plain") or "", "code": snippet})
        if len(candidates) >= audit_n:
            break
    if not candidates:
        return []
    log(f"audit: checking {len(candidates)} notes against source...")
    verdicts = []
    for i in range(0, len(candidates), 10):
        batch = candidates[i:i + 10]
        q = build_audit_notes_query(f"batch-{i // 10 + 1:02d}", batch)
        res, _, errs = _execute_query(q, backend, cache, None, stats, log)
        if not errs:
            verdicts.extend(res.get("verdicts") or [])
        else:
            stats["findings"].append({"query": q.id, "errors": errs})
    return verdicts


def _write_report(knowledge_dir, stats):
    work_dir = os.path.join(knowledge_dir, "work")
    os.makedirs(work_dir, exist_ok=True)
    p = os.path.join(work_dir, "generate-report.json")
    with open(p, "w", encoding="utf-8") as f:
        json.dump(stats, f, indent=2, sort_keys=True, ensure_ascii=False)
        f.write("\n")
