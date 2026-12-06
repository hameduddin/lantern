"""Level 0 deterministic baseline knowledge generator (0 LLM calls).

Builds a complete, check-passing knowledge directory purely from index.sqlite,
lantern prepare outputs, existing doc comments, SCC layer bands, and fill-regions.
Existing non-baseline notes (LLM-generated or human-reviewed) are preserved.
"""

import datetime
import json
import os
import re

from lantern import fill as fill_mod
from lantern import knowledge as K
from lantern import reanchor as reanchor_mod
from lantern.config import resolve_config
from lantern.generate.precompute import (
    clean_prose,
    concept_dossier,
    load_pkg,
    scc_layers,
    substantive_doc,
)
from lantern.kinds import PUBLIC_KINDS
from lantern.prepare.util import IndexView
from lantern.readability import folder_dirs

MODEL = "lantern-baseline"
PROMPT = "baseline-level-0"
VERSION = "1"
_GENERIC_DIRS = frozenset({
    "src", "lib", "include", "inc", "source", "sources",
    "tests", "test", "spec", "benches", "bench", "examples", "example",
    "internal", "pkg", "cmd",
})


def _folder_label(folder, fallback="Root"):
    """Human-readable label for a folder path, skipping generic leaf segments like src/ or tests/."""
    raw = (folder or "").strip().strip("/")
    if not raw or raw in (".", "(root)"):
        return fallback
    parts = [p for p in raw.split("/") if p and p not in (".", "(root)")]
    chosen = None
    for seg in reversed(parts):
        if seg.lower() not in _GENERIC_DIRS:
            chosen = seg
            break
    if chosen is None:
        return fallback
    return chosen.replace("_", " ").replace("-", " ").title() or fallback


def _slug(text):
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return s or "part"


def _is_baseline(item):
    if not isinstance(item, dict):
        return True
    p = item.get(K.PROV)
    if not isinstance(p, dict):
        return True
    if p.get("reviewed"):
        return False
    m = (p.get("generated_by") or {}).get("model") or ""
    return m in ("", MODEL, "lantern fill-regions")


def _prov(date, prompt=PROMPT, inputs=None):
    return K.provenance(MODEL, prompt, VERSION, date, inputs=inputs, reviewed=None)


def _readme_summary(repo, project_name, stats):
    """Extract a clean first prose paragraph from README if present, else synthesize from stats."""
    for cand in ("README.md", "README.rst", "README.txt", "README"):
        p = os.path.join(repo, cand)
        if not os.path.isfile(p):
            continue
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            continue
        paras = []
        buf = []
        in_code = False
        for line in text.splitlines():
            s = line.strip()
            if s.startswith("```"):
                in_code = not in_code
                continue
            if in_code:
                continue
            if not s:
                if buf:
                    paras.append(" ".join(buf))
                    buf = []
                continue
            if s.startswith(("#", "!", "[", "|", "===", "---", "<", ".. ")):
                if buf:
                    paras.append(" ".join(buf))
                    buf = []
                continue
            buf.append(s)
        if buf:
            paras.append(" ".join(buf))
        for para in paras:
            # Strip markdown links [text](url) -> text and inline formatting
            para = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", para)
            para = para.replace("**", "").replace("__", "")
            para = clean_prose(para)
            if len(para) >= 30:
                if len(para) > 420:
                    para = para[:417].rsplit(" ", 1)[0] + "."
                return para
    files_raw = (stats or {}).get("files")
    if isinstance(files_raw, dict):
        by_lang = files_raw.get("by_language") or {}
        if isinstance(by_lang, dict) and by_lang:
            files_n = sum(int(v.get("files") or 0) for v in by_lang.values() if isinstance(v, dict))
            lines_n = sum(int(v.get("lines") or 0) for v in by_lang.values() if isinstance(v, dict))
        else:
            files_n = int(files_raw.get("total") or 0)
            lines_n = int(files_raw.get("lines") or 0)
    else:
        files_n = int(files_raw or 0)
        lines_n = int((stats or {}).get("lines") or 0)
    return f"{project_name} contains {files_n} indexed source files ({lines_n} lines)."


def _baseline_concepts(dossier, project_name, date):
    """Build a valid concept tree (2..9 children per parent, every indexed file in one leaf) + flows."""
    groups = dossier.get("groups") or []
    core_groups = [g for g in groups if g["kind"] != "tests"]
    test_groups = [g for g in groups if g["kind"] == "tests"]

    concepts = [{
        "id": "system",
        "title": project_name,
        "parent": None,
        "order": 0,
        "kind": "program",
        "plain": f"Top-level deterministic grouping of {project_name} built from dependency clusters and folders.",
        "provenance": _prov(date, inputs={"dossier": "clusters"}),
    }]

    # Group leaf concepts so parent never exceeds 9 children (or has 1 child if avoidable)
    used_titles_by_parent = {}

    def make_leaf(g, parent_id, order):
        cid = _slug(g["id"])
        folders_list = g.get("folders") or []
        folders = ", ".join(folders_list[:3]) or "."
        f0 = folders_list[0] if folders_list else ""
        seen = used_titles_by_parent.setdefault(parent_id, set())
        if g["kind"] == "hubs":
            title = "Shared utilities"
        elif g["id"] == "config":
            title = "Build and Config"
        elif g["kind"] == "tests":
            if len(test_groups) == 1:
                title = "Tests"
            else:
                lbl = _folder_label(f0, fallback="Top-level")
                title = f"Tests: {lbl}"
        else:
            title = _folder_label(f0, fallback="Root")
            if title in seen:
                for cand in folders_list[1:]:
                    alt = _folder_label(cand, fallback="")
                    if alt and alt not in seen:
                        title = alt
                        break
        if title in seen and f0 and f0 not in (".", "(root)"):
            parts = [p for p in f0.strip("/").split("/") if p and p not in (".", "(root)")]
            if len(parts) >= 2:
                title = " / ".join(p.replace("_", " ").replace("-", " ").title() for p in parts[-2:])
        if title in seen:
            k = 2
            while f"{title} ({k})" in seen:
                k += 1
            title = f"{title} ({k})"
        seen.add(title)
        plain = (f"Deterministic group of {g['file_count']} files (mainly under {folders}), "
                 f"grouped by: {clean_prose(g['rule'])}.")
        return {
            "id": cid,
            "title": clean_prose(title),
            "parent": parent_id,
            "order": order,
            "plain": clean_prose(plain),
            "members": [f["path"] for f in g["files"]],
            "provenance": _prov(date, inputs={"rule": g["rule"]}),
        }

    id_map = {}  # dossier group id -> concept id
    # If core + test groups fit directly under system (<= 9 and >= 2), place directly; else add stages
    total_groups = len(core_groups) + (1 if test_groups else 0)
    if len(core_groups) == 1 and not test_groups:
        # Single leaf concept directly holds members under system if only 1 group exists
        concepts[0]["members"] = [f["path"] for f in core_groups[0]["files"]]
        id_map[core_groups[0]["id"]] = "system"
    elif total_groups <= 9:
        order = 0
        used_ids = {"system"}
        for g in core_groups:
            leaf = make_leaf(g, "system", order)
            while leaf["id"] in used_ids:
                leaf["id"] += f"-{order}"
            used_ids.add(leaf["id"])
            id_map[g["id"]] = leaf["id"]
            concepts.append(leaf)
            order += 1
        if len(test_groups) == 1:
            leaf = make_leaf(test_groups[0], "system", order)
            while leaf["id"] in used_ids:
                leaf["id"] += f"-{order}"
            used_ids.add(leaf["id"])
            id_map[test_groups[0]["id"]] = leaf["id"]
            concepts.append(leaf)
        elif len(test_groups) > 1:
            concepts.append({
                "id": "tests",
                "title": "Tests",
                "parent": "system",
                "order": order,
                "plain": "Automated test suites grouped by folder.",
                "provenance": _prov(date, inputs={"rule": "test groups"}),
            })
            used_ids.add("tests")
            for idx, g in enumerate(test_groups):
                leaf = make_leaf(g, "tests", idx)
                while leaf["id"] in used_ids:
                    leaf["id"] += f"-{idx}"
                used_ids.add(leaf["id"])
                id_map[g["id"]] = leaf["id"]
                concepts.append(leaf)
    else:
        # Bucket core groups into up to 7 stages so every parent has <= 9 children
        used_ids = {"system"}
        n_stages = min(7, max(2, (len(core_groups) + 6) // 7))
        buckets = [[] for _ in range(n_stages)]
        for i, g in enumerate(core_groups):
            buckets[i * n_stages // len(core_groups)].append(g)
        for s_idx, b in enumerate(buckets):
            if not b:
                continue
            sid = f"stage-{s_idx + 1}"
            used_ids.add(sid)
            if len(b) == 1:
                leaf = make_leaf(b[0], "system", s_idx)
                while leaf["id"] in used_ids:
                    leaf["id"] += f"-{s_idx}"
                used_ids.add(leaf["id"])
                id_map[b[0]["id"]] = leaf["id"]
                concepts.append(leaf)
            else:
                top_f = b[0]["folders"][0] if b[0]["folders"] else sid
                concepts.append({
                    "id": sid,
                    "title": clean_prose(f"Part {s_idx + 1}: {top_f}"),
                    "parent": "system",
                    "order": s_idx,
                    "plain": f"Deterministic stage grouping {len(b)} related clusters.",
                    "provenance": _prov(date, inputs={"rule": "centrality-ordered stage bucket"}),
                })
                for idx, g in enumerate(b):
                    leaf = make_leaf(g, sid, idx)
                    while leaf["id"] in used_ids:
                        leaf["id"] += f"-{idx}"
                    used_ids.add(leaf["id"])
                    id_map[g["id"]] = leaf["id"]
                    concepts.append(leaf)
        if test_groups:
            if len(test_groups) == 1:
                leaf = make_leaf(test_groups[0], "system", len(buckets))
                while leaf["id"] in used_ids:
                    leaf["id"] += "-t"
                id_map[test_groups[0]["id"]] = leaf["id"]
                concepts.append(leaf)
            else:
                concepts.append({
                    "id": "tests",
                    "title": "Tests",
                    "parent": "system",
                    "order": len(buckets),
                    "plain": "Automated test suites grouped by folder.",
                    "provenance": _prov(date, inputs={"rule": "test groups"}),
                })
                used_ids.add("tests")
                for idx, g in enumerate(test_groups):
                    leaf = make_leaf(g, "tests", idx)
                    while leaf["id"] in used_ids:
                        leaf["id"] += f"-{idx}"
                    used_ids.add(leaf["id"])
                    id_map[g["id"]] = leaf["id"]
                    concepts.append(leaf)

    # Evidence-backed flows from top cross-group edges
    flows = []
    seen_flows = set()
    for g in groups:
        src = id_map.get(g["id"])
        for edge in g.get("outgoing") or []:
            dst = id_map.get(edge["to"])
            if not src or not dst or src == dst or (src, dst) in seen_flows:
                continue
            if edge["weight"] < 1.0:
                continue
            seen_flows.add((src, dst))
            flows.append({
                "from": src,
                "to": dst,
                "label": f"calls and references (weight {edge['weight']})",
                "provenance": _prov(date, inputs={"edge_weight": str(edge["weight"])}),
            })
    return concepts, flows


def _baseline_layers(layer_draft, date):
    """Turn scc_layers() output into valid layers.json entries."""
    layers = []
    bands = layer_draft.get("bands") or []
    n = len(bands)
    used_layer_folders = set()
    for b in bands:
        ord_ = b["order"]
        band_folders = b.get("folders") or []
        folders = ", ".join(band_folders[:3]) or "."
        if ord_ == 0 and b.get("has_entry_points"):
            title = "Entry points and top layer"
        elif ord_ == n - 1 and n > 1:
            title = "Foundation layer"
        else:
            pick = next((f for f in band_folders if f not in used_layer_folders and f not in (".", "(root)")), None)
            if pick is None:
                pick = band_folders[0] if band_folders else "core"
            used_layer_folders.add(pick)
            title = f"Layer {ord_}: {pick}"
        uses = sorted(b["uses_bands"])
        used_by = sorted(b["used_by_bands"])
        parts = [f"Topological band {ord_} holding {b['file_count']} files (mainly under {folders})."]
        if uses:
            parts.append(f"Depends on lower bands {', '.join(str(x) for x in uses)}.")
        if used_by:
            parts.append(f"Used by upper bands {', '.join(str(x) for x in used_by)}.")
        layers.append({
            "id": f"layer-{ord_}",
            "title": clean_prose(title),
            "order": ord_,
            "plain": clean_prose(" ".join(parts)),
            "members": b["members"],
            "provenance": _prov(date, inputs={"rule": layer_draft["rule"]}),
        })
    next_ord = n
    if layer_draft.get("external"):
        layers.append({
            "id": "external",
            "title": "External libraries",
            "order": next_ord,
            "plain": "External libraries referenced through includes or imports.",
            "members": [],
            "external": layer_draft["external"],
            "provenance": _prov(date, inputs={"rule": "detected external includes/imports"}),
        })
        next_ord += 1
    for sid, sdata in sorted((layer_draft.get("side") or {}).items()):
        layers.append({
            "id": sdata["id"],
            "title": sdata["title"],
            "order": next_ord,
            "side": True,
            "plain": f"Side layer holding {len(sdata['members'])} files ({sdata['rule']}).",
            "members": sdata["members"],
            "provenance": _prov(date, inputs={"rule": sdata["rule"]}),
        })
        next_ord += 1
    return layers


def _baseline_folders(inv, date):
    """Build valid folders.json covering folder_dirs(indexed) deterministically."""
    paths = sorted(inv)
    dirs = sorted(folder_dirs(paths))
    folders = []
    for d in dirs:
        if d == ".":
            direct = [p for p in paths if "/" not in p]
            subtree = paths
            title = "Repository root"
        else:
            prefix = d + "/"
            direct = [p for p in paths if p.startswith(prefix) and "/" not in p[len(prefix):]]
            subtree = [p for p in paths if p.startswith(prefix)]
            title = d.split("/")[-1].replace("_", " ").replace("-", " ").title()
        langs = sorted({(inv[p].get("language") or "code") for p in subtree})
        total_lines = sum((inv[p].get("lines") or 0) for p in subtree)
        summary = f"{len(subtree)} indexed files ({total_lines} lines; {', '.join(langs)})."
        samples = [os.path.basename(p) for p in (direct or subtree)[:5]]
        desc = f"Contains {len(direct)} direct files and {len(subtree)} files in subtree (including {', '.join(samples)})."
        folders.append({
            "path": d,
            "title": clean_prose(title),
            "summary": clean_prose(summary),
            "description": clean_prose(desc),
            "provenance": _prov(date, inputs={"files": str(len(subtree))}),
        })
    return {"format": 1, "folders": folders}


def _baseline_file_note(path, meta, sym_names, date):
    lead = clean_prose(meta.get("leading_comment") or "")
    lang = meta.get("language") or "source"
    lines = meta.get("lines") or 0
    parts = []
    if len(lead) >= 15:
        if not lead.endswith((".", "!", "?")):
            lead += "."
        parts.append(lead)
    sym_part = f" Defines {', '.join(sym_names[:5])}." if sym_names else ""
    parts.append(f"Indexed {lang} file ({lines} lines).{sym_part}")
    return {
        "plain": clean_prose(" ".join(parts)),
        "sha256": meta.get("sha256") or "",
        "provenance": _prov(date, prompt="extracted-file", inputs={"file:" + path: meta.get("sha256") or ""}),
    }


def build_baseline(pkg_dir, knowledge_dir, repo, cfg=None, log=print, date=None):
    """Write a complete Level 0 deterministic knowledge directory (0 LLM calls).

    Preserves any existing non-baseline items (reviewed or LLM-written).
    Returns summary dict of what was written.
    """
    date = date or datetime.date.today().isoformat()
    cfg = cfg or resolve_config(None, repo=repo, knowledge=knowledge_dir if os.path.isdir(knowledge_dir) else None)
    index_path = os.path.join(pkg_dir, "index.sqlite")
    os.makedirs(knowledge_dir, exist_ok=True)

    inv_rows = load_pkg(pkg_dir, "skeleton/inventory.json")
    inv = {r["path"]: r for r in inv_rows}
    stats = load_pkg(pkg_dir, "stats.json")
    project_name = cfg.name or os.path.basename(os.path.abspath(repo))

    existing = K.read_dir(knowledge_dir) if os.path.isdir(knowledge_dir) else {}

    # 1. project.json
    proj_doc = existing.get("project.json") or {}
    if _is_baseline(proj_doc.get("project")):
        proj_doc = {
            "format": K.FORMAT,
            "project": {
                "title": clean_prose(project_name),
                "plain": _readme_summary(repo, project_name, stats),
                "provenance": _prov(date, inputs={"stats": str(len(inv))}),
            },
            "settings": proj_doc.get("settings") or {},
        }
        if existing.get("project.json", {}).get("facts"):
            proj_doc["facts"] = existing["project.json"]["facts"]
        K.write_dir({"project.json": proj_doc}, knowledge_dir)

    # 2. concepts.json (only write if absent or all existing concepts are baseline)
    dossier = concept_dossier(pkg_dir)
    cj = existing.get("concepts.json")
    if not cj or not cj.get("concepts") or all(_is_baseline(c) for c in cj.get("concepts") or []):
        concepts, flows = _baseline_concepts(dossier, project_name, date)
        K.write_dir({"concepts.json": {"concepts": concepts, "flows": flows}}, knowledge_dir)

    # 3. layers.json (only write if absent or all existing layers are baseline)
    layer_draft = scc_layers(pkg_dir, cfg=cfg)
    lj = existing.get("layers.json")
    if not lj or not lj.get("layers") or all(_is_baseline(x) for x in lj.get("layers") or []):
        layers = _baseline_layers(layer_draft, date)
        K.write_dir({"layers.json": {"layers": layers}}, knowledge_dir)

    # 4. folders.json
    fd_path = os.path.join(knowledge_dir, "folders.json")
    fd_old = None
    if os.path.exists(fd_path):
        with open(fd_path, encoding="utf-8") as f:
            fd_old = json.load(f)
    if not fd_old or not fd_old.get("folders") or all(_is_baseline(x) for x in fd_old.get("folders") or []):
        fd = _baseline_folders(inv, date)
        with open(fd_path, "w", encoding="utf-8") as f:
            f.write(K.dumps(fd))

    # 5. files/<path>.json (file notes + extracted doc comments for symbols)
    ix = IndexView(index_path)
    files_written = 0
    syms_extracted = 0
    try:
        # Count qualified_name occurrences across files to know when @path is needed
        q_files = {}
        for s in ix.symbols.values():
            q_files.setdefault(s["qualified_name"], set()).add(ix.path(s["file_id"]))

        syms_by_path = {}
        for s in ix.symbols.values():
            if s["kind"] in PUBLIC_KINDS and s["is_defined"]:
                syms_by_path.setdefault(ix.path(s["file_id"]), []).append(s)

        parts_out = {}
        for path, meta in sorted(inv.items()):
            rel = f"files/{path}.json"
            doc = dict(existing.get(rel) or {"path": path})
            doc["path"] = path
            file_syms = sorted(syms_by_path.get(path, []), key=lambda x: (x["start_line"] or 0, x["qualified_name"]))
            if _is_baseline(doc.get("note")):
                doc["note"] = _baseline_file_note(path, meta, [s["name"] for s in file_syms], date)
                files_written += 1

            sym_notes = dict(doc.get("symbols") or {})
            for s in file_syms:
                raw_doc = clean_prose(s.get("documentation") or s.get("doc") or "")
                if not substantive_doc(raw_doc, s.get("name") or ""):
                    continue
                if len(raw_doc) > 360:
                    raw_doc = raw_doc[:357].rsplit(" ", 1)[0] + "."
                q = s["qualified_name"]
                key = f"{q}@{path}" if len(q_files.get(q, ())) > 1 else q
                if key in sym_notes and not _is_baseline(sym_notes[key]):
                    continue
                sym_notes[key] = {
                    "plain": raw_doc,
                    "sha256": s.get("code_hash") or "",
                    "provenance": _prov(date, prompt="extracted-doc",
                                        inputs={K.symbol_target(key, path): s.get("code_hash") or ""}),
                }
                syms_extracted += 1
            if sym_notes:
                doc["symbols"] = sym_notes
            parts_out[rel] = doc
        K.write_dir(parts_out, knowledge_dir)
    finally:
        ix.db.close()

    # 6. Auto-regions for C++ files via fill-regions
    fill_mod.run(knowledge_dir, index_path, repo, write=True, date=date, log=lambda _: None, config=cfg.source)

    # 7. Stamp sha256 hashes cleanly
    reanchor_mod.stamp(knowledge_dir, repo, index_path, write=True, log=lambda _: None)

    summary = {
        "level": 0,
        "files_written": files_written,
        "symbols_extracted": syms_extracted,
        "concepts": len((K.read_dir(knowledge_dir).get("concepts.json") or {}).get("concepts") or []),
        "layers": len((K.read_dir(knowledge_dir).get("layers.json") or {}).get("layers") or []),
    }
    log(f"baseline (level 0): {summary['concepts']} concepts, {summary['layers']} layers, "
        f"{files_written} file notes, {syms_extracted} extracted symbol docs")
    return summary
