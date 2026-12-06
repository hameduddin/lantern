"""'lantern check': validate the knowledge files against the index, the working copy and the math.

Errors (exit 1): concept tree, flows, layers, unknown math labels, symbol notes that match no
indexed symbol, region rules (lines in range, nesting, partitions, depth), [[references]] that
resolve to nothing, sha256 that no longer match the text (file notes, symbol notes, regions),
items without provenance, em or en dashes, and the glossary (glossary.json: ids, aliases, one-sentence
definitions, math labels and symbols that exist, provenance).
Gaps (printed, not errors): indexed files without a note, a concept or a layer.
Warnings (printed, not errors): a non-empty "analogy" field (the field is kept so that older knowledge
files still load, but the page never shows it; the owner's rule is plain technical text, no analogies).

The sha256 rule is the same everywhere (build-db, build, reanchor, here): a file note holds the
sha256 of the file's bytes; a symbol note or a region holds the sha256 of its lines joined with
newlines (with or without a final newline), and a symbol note may instead hold the index's code_hash.
Files are read as bytes and decoded as UTF-8 without newline translation, as the indexer does.
"""

import hashlib
import json
import os
import re
import sqlite3

from lantern import comments
from lantern import knowledge as K
from lantern.citations import (CIT, body_of, case_of_key, cite_check, cite_owner, cite_positions, index_case_rows,
                               index_resolver, lines_outside, read_cited)
from lantern.build import read_anchors
from lantern import readability as R
from lantern.config import resolve_config
from lantern.readability import check_folders, check_glossary, load_folders, load_glossary
from lantern.reanchor import comment_only

RKINDS = {"auto", "fgroup", "function", "section", "math", "check", "loop", "group", "line"}
LV1 = {"section", "loop", "check", "math"}
LV2 = {"group", "loop", "check", "math"}


def _h(s):
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def code_lines(lines, a, b, path, kinds=None):
    """Code lines of lines a..b (1-based) as the region rules count them: blank lines, comment-only lines (such as
    equation tags), lone closing braces, and namespace or module openers do not count.

    Pass precomputed ``kinds = comments.scan(lines, path)`` when calling repeatedly on the same file.
    """
    if not lines:
        return 0
    a = max(1, int(a))
    b = min(len(lines), int(b))
    if b < a:
        return 0
    if kinds is None:
        kinds = comments.scan(lines[:b], path)
    return sum(
        1 for i in range(a - 1, b)
        if lines[i].strip()
        and (i >= len(kinds) or kinds[i] != "comment")
        and not re.match(r"\s*(inline\s+)?namespace\b.*\{\s*$", lines[i])
        and not re.match(r"\s*(?:pub(?:\([^)]*\))?\s+)?mod\s+\w+\s*\{\s*$", lines[i])
        and not re.match(r"\s*[})\]]+[\s;,)]*$", lines[i])
    )


FUNCTION_SECTIONS_OVER = 15  # step 11: functions over this many code lines need written sections
STAMP_HINT = " (lantern stamp --knowledge <dir> --repo <repo> --index <db> writes it)"


def _tex_labels(math_dir):
    """Labels of the LaTeX notes in math_dir (recursive .tex equation/section labels plus .aux labels)."""
    if not math_dir or not os.path.isdir(math_dir):
        return set()
    from lantern import build as B

    out = set(B.read_tex(math_dir))
    for root, dirs, fnames in os.walk(math_dir):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for n in sorted(fnames):
            if n.endswith(".aux"):
                for lab in B.read_aux(os.path.join(root, n)):
                    if B._valid_label(lab):
                        out.add(lab)
    return out


def check(knowledge_dir, index, repo, math_dir=None, log=print, config=None):
    K.require_dir(knowledge_dir, "lantern check")
    cfg = resolve_config(config, repo=repo, knowledge=knowledge_dir)
    R.configure(cfg)  # [conventions], [math] and the comment types
    data = K.load(knowledge_dir)
    con = sqlite3.connect(index)
    cid = con.execute("SELECT id FROM commits ORDER BY id DESC LIMIT 1").fetchone()[0]
    indexed = {r[0]: r[1] for r in con.execute("SELECT path, sha256 FROM files WHERE commit_id=?", (cid,))}
    symrows = con.execute("SELECT s.qualified_name, f.path, s.start_line, s.end_line, s.code_hash FROM symbols s "
                          "JOIN files f ON f.id=s.file_id WHERE s.commit_id=?", (cid,)).fetchall()
    names = {r[0] for r in symrows}
    anchors = read_anchors(os.path.join(math_dir, R.MATH["anchors_file"])) if math_dir else []
    labels = {a["label"] for a in anchors} | _tex_labels(math_dir)
    cites = index_resolver(index, cfg, repo, labels, data)
    errors, gaps = [], []
    err = errors.append
    texts = {}

    def lines_of(path):
        if path not in texts:
            try:
                with open(os.path.join(repo, path), "rb") as f:
                    texts[path] = f.read().decode("utf-8", "replace").split("\n")
            except OSError:
                texts[path] = None
        return texts[path]

    def math_ok(where, ms):
        if math_dir:
            for m in ms or []:
                if m not in labels:
                    err(f"{where}: unknown math label {m}")

    concepts, children = {}, {}
    for c in data.get("concepts", []):
        if c["id"] in concepts:
            err("duplicate concept id " + c["id"])
        concepts[c["id"]] = c
    for c in concepts.values():
        p = c.get("parent")
        if p is not None and p not in concepts:
            err(f"concept {c['id']} has unknown parent {p}")
        children.setdefault(p, []).append(c["id"])
        if not c.get("plain") or not c.get("title"):
            err(f"concept {c['id']} lacks title or plain")
        if "kind" in c and c["kind"] != "program":
            err(f"concept {c['id']}: kind must be \"program\" or left out")
        math_ok("concept " + c["id"], c.get("math"))
    owner = {}
    for c in concepts.values():
        if c["id"] in children and c.get("members"):
            err(f"non-leaf concept {c['id']} has members")
        for f in c.get("members", []):
            if f in owner:
                err(f"file {f} in two concepts: {owner[f]} and {c['id']}")
            owner[f] = c["id"]
            if f not in indexed and lines_of(f) is None:
                err(f"member {f} is neither indexed nor in the repo")
    gaps += ["indexed file in no leaf concept: " + f for f in sorted(set(indexed) - set(owner))]
    for fl in data.get("flows", []):
        for k in ("from", "to"):
            if fl.get(k) not in concepts:
                err(f"flow endpoint missing: {fl.get(k)}")
        if not fl.get("label"):
            err(f"flow without label: {fl.get('from')} -> {fl.get('to')}")
    layers, layer_of = {}, {}
    for l in data.get("layers", []):
        lid = l.get("id")
        if not lid or lid in layers:
            err(f"layer without id or duplicate: {lid!r}")
            continue
        layers[lid] = l
        if not l.get("title") or not l.get("plain"):
            err(f"layer {lid} lacks title or plain")
        if not isinstance(l.get("order"), (int, float)):
            err(f"layer {lid}: order must be a number")
        if "side" in l and not isinstance(l["side"], bool):
            err(f"layer {lid}: side must be true or false")
        ext = l.get("external", {})
        if not isinstance(ext, dict) or any(not isinstance(v, list) or not v for v in ext.values()):
            err(f"layer {lid}: external must map a library name to a list of include prefixes")
        if ext and l.get("members"):
            err(f"layer {lid} has both members and external libraries")
        for f in l.get("members", []):
            if f in layer_of:
                err(f"file {f} in two layers: {layer_of[f]} and {lid}")
            layer_of[f] = lid
            if f not in indexed and lines_of(f) is None:
                err(f"layer member {f} is neither indexed nor in the repo")
    main_orders = [l["order"] for l in layers.values() if not l.get("side") and isinstance(l.get("order"), (int, float))]
    if len(main_orders) != len(set(main_orders)):
        err("two layers of the stack share an order")
    if layers:
        gaps += ["indexed file in no layer: " + f for f in sorted(set(indexed) - set(layer_of))]
    breaks = []
    if layers:
        q = ("SELECT fa.path, fb.path FROM relationships r JOIN files fa ON fa.id = r.src_file_id "
             "JOIN files fb ON fb.id = r.dst_file_id WHERE r.kind = 'includes' AND r.commit_id=?1 UNION ALL "
             "SELECT fa.path, fb.path FROM relationships r JOIN symbols sa ON sa.id = r.src_symbol_id "
             "JOIN symbols sb ON sb.id = r.dst_symbol_id JOIN files fa ON fa.id = coalesce(r.site_file_id, sa.file_id) "
             "JOIN files fb ON fb.id = sb.file_id WHERE r.kind IN ('calls', 'uses') AND r.commit_id=?1")
        seen = set()
        for a, b in con.execute(q, (cid,)):
            la, lb = layers.get(layer_of.get(a)), layers.get(layer_of.get(b))
            if a == b or not la or not lb or la.get("side") or lb.get("side") or (a, b) in seen:
                continue
            if la["order"] > lb["order"]:
                seen.add((a, b))
                breaks.append(f"{a} ({la['id']}) uses {b} ({lb['id']})")
    for f, v in data.get("files", {}).items():
        if f not in indexed:
            err("file note for a file that is not indexed: " + f)
        elif v.get("sha256") and v["sha256"] != indexed[f]:
            err(f"file note {f}: sha256 does not match the indexed file")
        miss = [k for k in ("plain", "sha256") if not v.get(k)]
        if miss:
            err(f"file note {f} incomplete: missing {', '.join(miss)}" + STAMP_HINT * ("sha256" in miss))
        math_ok("file " + f, v.get("math"))
    gaps += ["indexed file without a note: " + f for f in sorted(set(indexed) - set(data.get("files", {})))]
    cache = {}

    def case_rows():
        if "rows" not in cache:
            from lantern.prepare.util import IndexView

            ixv = IndexView(index)
            cache["rows"] = index_case_rows(ixv, cfg)
            ixv.db.close()
        return cache["rows"]
    by_q = {}
    for r in symrows:
        by_q.setdefault(r[0], []).append(r)
    for key, v in data.get("symbols", {}).items():
        q, _, at = key.partition("@")
        path = at or v.get("file")
        if q not in names and q in cites.cases:  # a test case's note, keyed by its name
            cpath = at or (sorted(cites.cases[q])[0] if len(cites.cases[q]) == 1 else None)
            if cpath not in cites.cases[q]:
                err(f"test case note {key}: name@path needed, the name is a case of several files")
                continue
            if not v.get("plain"):
                err(f"test case note {key} incomplete: missing plain")
            c = case_of_key(key, v, case_rows())  # its lines as tests/cases.jsonl gives them
            ls = lines_of(cpath) or []
            if c and v.get("sha256") and v["sha256"] not in {_h("\n".join(ls[c["line"] - 1:c["end_line"]])),
                                                              _h("\n".join(ls[c["line"] - 1:c["end_line"]]) + "\n")}:
                err(f"test case note {key}: sha256 does not match the case's lines ({cpath}:{c['line']}-{c['end_line']})")
            elif c and not v.get("sha256"):
                err(f"test case note {key} incomplete: missing sha256" + STAMP_HINT)
            continue
        if q not in names:
            err("symbol note matches no indexed symbol: " + key)
            continue
        if path not in indexed:
            err(f"symbol {key}: file not indexed: {path}")
        miss = [k for k in ("plain", "sha256") if not v.get(k)]
        if miss:
            err(f"symbol note {key} incomplete: missing {', '.join(miss)}" + STAMP_HINT * ("sha256" in miss))
        cands = [r for r in by_q[q] if r[1] == path] or by_q[q]
        hs = set()
        for _, p, a, b, ch in cands:
            hs.add(ch)
            ls = lines_of(p) or []
            block = "\n".join(ls[a - 1:b])
            hs |= {_h(block), _h(block + "\n")}
        if v.get("sha256") and v["sha256"] not in hs:
            err(f"symbol note {key}: sha256 does not match the symbol's lines")
        math_ok("symbol " + key, v.get("math"))
    nreg = 0

    def check_refs(where, txt, extents=()):
        for m in CIT.finditer(txt or ""):
            ref = cites.resolve(m.group(1))
            if not ref.ok and body_of(m.group(1)) in data.get("symbols", {}):
                continue  # names a symbol note: the note's own check reports it when it matches nothing
            if not ref.ok or ref.short:
                err(f"{where}: unresolved [[{m.group(1)}]]: {ref.why}")
            elif lines_outside(ref, extents):
                err(f"{where}: [[{m.group(1)}]]: {lines_outside(ref, extents)}")

    for cid_, v in concepts.items():
        check_refs(f"concept {cid_}: plain", v.get("plain", ""))
    for f, v in data.get("files", {}).items():
        check_refs(f"file note {f}: plain", v.get("plain", ""))
    for key, v in data.get("symbols", {}).items():
        q, _, at = key.partition("@")
        path = at or v.get("file")
        ext = [(r[1], r[2], r[3]) for r in by_q.get(q, []) if not path or r[1] == path]
        check_refs(f"symbol note {key}: plain", v.get("plain", ""), ext)
    for v in data.get("layers", []):
        check_refs(f"layer {v.get('id')}: plain", v.get("plain", ""))
    # each line citation against its own record of the cited text (lantern stamp writes it; nothing moves it)
    from lantern.reanchor import _texted, tracked

    parts, cur, is_file = K.read_dir(knowledge_dir), {}, tracked(repo)
    for rel in sorted(parts):
        for target, item in _texted(parts[rel], rel):
            inputs = (item.get(K.PROV) or {}).get("inputs") or {}
            for field, m, p, a, b, key in cite_positions(item, is_file):
                if p not in cur:
                    cur[p] = read_cited(repo, p)
                state, where, why = cite_check(cur[p][0], p, a, b, inputs, key, *cite_owner(item, inputs, key, p, cur[p][1]))
                if state != "ok":
                    err(f"{target}: {field}: [[{m.group(1)}]]: {why}")
    for f, regs in data.get("regions", {}).items():
        flines = lines_of(f)
        if flines is None:
            err("regions: file not in the repo: " + f)
            continue
        n = len(flines) - (1 if flines and flines[-1] == "" else 0)
        kids = {}
        for i, r in enumerate(regs):
            nreg += 1
            w = f"regions {f} #{i}"
            a, b = r["lines"]
            k = r.get("kind")
            if not (1 <= a <= b <= n):
                err(w + ": lines out of range")
                continue
            if k not in RKINDS:
                err(w + ": bad kind")
            if not r.get("title") or not r.get("plain"):
                err(w + ": lacks title or plain")
            check_refs(w, r.get("plain", "") + " " + r.get("title", ""))
            block = "\n".join(flines[a - 1:b])
            if r.get("sha256") not in (_h(block), _h(block + "\n")):
                err(w + f": sha256 mismatch (lines {a}-{b})")
            math_ok(w, r.get("math"))
            p = r.get("parent")
            if p is None:
                if k not in ("function", "fgroup", "auto", "group"):
                    err(w + ": top-level region must be a function, fgroup, group or auto")
            elif not (isinstance(p, int) and 0 <= p < i):
                err(w + ": parent must be an earlier index")
                continue
            else:
                pk = regs[p]["kind"]
                pa, pb = regs[p]["lines"]
                if not (pa <= a and b <= pb):
                    err(w + ": lines outside parent")
                kids.setdefault(p, []).append(r)
                if k != "line":
                    if pk == "fgroup" and k != "function":
                        err(w + ": fgroup children must be functions")
                    elif pk == "function" and k not in LV1:
                        err(w + ": under a function only section/loop/check/math")
                    elif pk in LV1 and k not in LV2:
                        err(w + ": under a section only group/loop/check/math")
                    elif (pk in LV2 and pk not in LV1) or (pk in LV1 and regs[p].get("parent") is not None
                                                          and regs[regs[p]["parent"]]["kind"] in LV1):
                        err(w + ": too deep (function > section > group)")
            if k == "line" and a != b:
                err(w + ": line region spans lines")
        for i, r in enumerate(regs):
            a, b = r["lines"]
            k = r.get("kind")
            ks = sorted((c for c in kids.get(i, []) if c["kind"] != "line"), key=lambda c: c["lines"][0])
            is_section = k in LV1 and r.get("parent") is not None and regs[r["parent"]]["kind"] == "function"
            # the size rule counts code lines: comment-only lines (such as [IM] tags) do not make a
            # section long enough to need groups
            # blank lines, lone closing braces and namespace openers (which fill-regions folds into the
            # neighbouring region) do not count either
            code = code_lines(flines, a, b, f)
            # step 11: no level with a single child; a function over 15 code lines has sections; a shorter
            # function's region may stand alone; groups only in sections over about 8 code lines
            if k == "function" and not ks and code > FUNCTION_SECTIONS_OVER:
                err(f"regions {f} #{i} ({a}-{b}): a function of {code} code lines (over {FUNCTION_SECTIONS_OVER}) "
                    "needs sections with written notes")
            if (k == "function" or is_section) and ks:
                pos = a
                for c in ks:
                    if c["lines"][0] != pos:
                        err(f"regions {f} #{i} ({a}-{b}): partition gap or overlap before line {c['lines'][0]}")
                    pos = c["lines"][1] + 1
                if pos != b + 1:
                    err(f"regions {f} #{i} ({a}-{b}): partition does not reach the end")
                if len(ks) < 2:
                    err(f"regions {f} #{i} ({a}-{b}): a single child (no level with a single child)")
                if is_section and code <= 8:
                    err(f"regions {f} #{i} ({a}-{b}): groups only in sections over about 8 code lines ({code} here)")
    warnings = []
    for kind, target, item in K.items(data):
        if isinstance(item.get("analogy"), str) and item["analogy"].strip():
            warnings.append(f"{target}: non-empty analogy (never shown; write the point into plain instead)")
        p = item.get(K.PROV)
        if not isinstance(p, dict) or not (p.get("generated_by") or {}).get("model") or "reviewed" not in p:
            err(f"{target}: no provenance (generated_by.model and reviewed)")
    text = json.dumps(data, ensure_ascii=False)
    if chr(0x2014) in text or chr(0x2013) in text:
        err("em or en dash present")
    gl = load_glossary(knowledge_dir)
    if gl is not None:
        for e in check_glossary(gl, labels if math_dir else None, names):
            err(e)
    fd = load_folders(knowledge_dir)
    if fd is not None:
        for e in check_folders(fd, list(indexed)):
            err(e)
    tops = [c for c in concepts.values() if c.get("parent") is None]
    log(f"regions {nreg}")
    log(f"concepts {len(concepts)} (top {len(tops)}), flows {len(data.get('flows', []))}, layers {len(layers)}, "
        f"files {len(data.get('files', {}))}, symbols {len(data.get('symbols', {}))}, "
        f"glossary terms {len((gl or {}).get('terms') or [])}")
    for b in sorted(breaks):
        log("layer break: " + b)
    for g in gaps:
        log("gap: " + g)
    for w in warnings:
        log("warning: " + w)
    for e in errors:
        log("ERROR " + e)
    log(f"{len(errors)} errors, {len(gaps)} gaps, {len(warnings)} warnings")
    return errors
