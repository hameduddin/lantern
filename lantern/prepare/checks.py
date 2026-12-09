"""The package's checks (docs/knowledge-agent-instructions.md sections 6.2, 8 and 11 item 2).

Fixed rules the knowledge agent runs on its own outputs: the step 6 gates, the step 13 cross-checks,
the step 10 symbol coverage, the step 14 audit sampler and scorer, the step 15 question generator and
scorer. Thresholds, weights and formulas are code (THRESHOLDS below); lantern prepare writes them to
checks/checks.json with the hash of this module. Every check returns a machine-readable result
{"check", "pass", "gates" or "numbers", "misses", "thresholds", ...} and the command exits 0 when it
passes, 1 when it fails.

Findings: a miss may be recorded as a finding about the project instead of fixed (section 6.2) by
listing its id in a findings file (JSON: a list of ids or {id: reason}). A gate passes when every
miss is fixed or recorded, and recorded misses are at most finding_cap of the items the gate checks.
"""

import hashlib
import json
import math
import os
import random
import re

from lantern import comments
from lantern.citations import case_of_key, lines_outside
from lantern.config import DATA_LANGUAGES
from lantern.kinds import PUBLIC_KINDS, TYPE_NOTE_KINDS
from lantern.prepare.packs import HEADER_EXTS, Context, concept_tree
from lantern.prepare.util import (FUNCTION_KINDS, IndexView, dumps, folder_of, is_function, symbol_comment,
                                  write_json)

THRESHOLDS = {
    "finding_cap": 0.02,  # section 6.2: findings at most 2 percent of the items a gate checks
    "weights": {"calls": 1.0, "includes": 0.5, "uses": 0.25, "coupling": 0.5},  # step 6 gate 3
    "size": {"children_min": 2, "children_max": 9, "depth_max": 4, "files_max": 40},
    "cohesion": {"conductance_max": 0.5, "exempt_files_max": 2},  # provisional
    "flows": {"top_share": 0.10},
    "roundtrip": {"sample": 200, "agreement_min": 0.90, "agreement_off_folder_min": 0.75,  # provisional
                  "description_names_max": 3},
    "crosscheck": {"existence_ratio_target": 1.0},
    "audit": {"share": 0.05, "min": 30, "error_max": 0.05, "omission_max": 0.20,  # provisional
              "central_share": 0.02, "random_share": 0.03},
    "questions": {"count": 40, "score_min": 0.80},  # provisional
}
SECTION_KINDS_CITED = ("rationale", "limitation", "validation")  # step 13 document coverage
BT = chr(96)  # backtick
NAME = r"[A-Za-z_~][A-Za-z0-9_]*(?:(?:::|\.)~?[A-Za-z_][A-Za-z0-9_]*)*"
CIT_RE = re.compile(r"\[\[([^\[\]]+?)\]\]")
TICK_RE = re.compile("(" + BT + r"+)(.+?)\1")
MATH_RE = re.compile(r"\$\$.+?\$\$|\$[^$]+\$", re.S)
LINES_RE = re.compile(r"^(.+):(\d+)(?:-(\d+))?$")


def code_hash():
    with open(__file__, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


# ---------------------------------------------------------------- shared

def _read_any(path):
    """JSON, or JSON lines, or one value per line (a list of strings)."""
    with open(path, encoding="utf-8") as f:
        text = f.read()
    try:
        return json.loads(text)
    except ValueError:
        pass
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            rows.append(line)
    return rows


def _findings(path):
    if not path:
        return {}
    v = _read_any(path)
    return {str(k): "" for k in v} if isinstance(v, list) else {str(k): r for k, r in v.items()}


def _gate(name, items, misses, findings, numbers=None):
    """A gate's result: misses split into open and recorded; pass when none open and recorded within the cap."""
    rec = [m for m in misses if m["id"] in findings]
    open_ = [m for m in misses if m["id"] not in findings]
    allowed = max(1, math.floor(THRESHOLDS["finding_cap"] * items))
    return {"gate": name, "pass": not open_ and len(rec) <= allowed, "items": items, "misses": open_,
            "recorded": [dict(m, reason=findings[m["id"]]) for m in rec], "findings_allowed": allowed,
            "numbers": numbers or {}}


def _result(check, gates=None, numbers=None, inputs=None, extra=None):
    out = {"check": check, "thresholds": THRESHOLDS, "code_sha256": code_hash(), "inputs": inputs or {}}
    if gates is not None:
        out["gates"] = {g["gate"]: g for g in gates}
        out["pass"] = all(g["pass"] for g in gates if g["pass"] is not None)  # a gate not run (pass None) is listed
        out["not_run"] = sorted(g["gate"] for g in gates if g["pass"] is None)
    if numbers is not None:
        out["numbers"] = numbers
    out.update(extra or {})
    return out


def _ctx(package, knowledge):
    return Context(os.path.abspath(package), knowledge)


def _hubs(ctx):
    p = os.path.join(ctx.pkg, "evidence", "hubs.json")
    if not os.path.exists(p):
        return set()
    with open(p, encoding="utf-8") as f:
        return {h["path"] for h in json.load(f).get("hubs", [])}


def _cases(ctx):
    cp = os.path.join(ctx.pkg, "tests", "cases.jsonl")
    if not os.path.exists(cp):
        return []
    with open(cp, encoding="utf-8") as f:
        return [json.loads(x) for x in f if x.strip()]


def graph(ctx, coupling=True):
    """Undirected file graph {(a, b): weight}, a < b, utility hubs removed: calls 1.0, includes 0.5, uses
    0.25 per relationship, change coupling 0.5 x the pair's shared commit share (commits changing both
    divided by the changes of the less changed file)."""
    w, hubs = THRESHOLDS["weights"], _hubs(ctx)
    ix = ctx.ix
    out = {}
    for r in ix.rels:
        if r["kind"] not in w or r["sf"] is None or r["df"] is None or r["sf"] == r["df"]:
            continue
        a, b = ix.path(r["sf"]), ix.path(r["df"])
        if a in hubs or b in hubs:
            continue
        k = (min(a, b), max(a, b))
        out[k] = out.get(k, 0.0) + w[r["kind"]]
    if coupling:
        p = os.path.join(ctx.pkg, "evidence", "coupling.jsonl")
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                for line in f:
                    e = json.loads(line)
                    if e["a"] in hubs or e["b"] in hubs or e["a"] not in ctx.inv or e["b"] not in ctx.inv:
                        continue
                    k = (min(e["a"], e["b"]), max(e["a"], e["b"]))
                    out[k] = out.get(k, 0.0) + w["coupling"] * e["confidence"]
    return out


class Tree:
    """The concept tree with the indexed files of each concept's subtree."""

    def __init__(self, ctx):
        self.cons, self.kids, self.group, self.chain = concept_tree(ctx.content)
        self.roots = self.kids.get(None, [])
        self.leaves = sorted(c for c in self.cons if not self.kids.get(c))
        self.files = {}
        for c in self.cons:
            self._collect(c, ctx, {c})

    def _collect(self, cid, ctx, seen):
        if cid not in self.files:
            s = {m for m in self.cons[cid].get("members") or [] if m in ctx.inv}
            for k in self.kids.get(cid, []):
                if k not in seen:
                    s |= self._collect(k, ctx, seen | {k})
            self.files[cid] = s
        return self.files[cid]

    def parents(self):
        """(concept, children) for every concept with children, and the implicit root when there are several
        top concepts."""
        out = [(c, self.kids[c]) for c in sorted(self.cons) if self.kids.get(c)]
        if len(self.roots) > 1:
            out.append(("(root)", self.roots))
        return out

    def depth(self, cid):
        """Levels below the root: with one top concept it is the root (0); with several, the root is implicit and
        the top concepts are at 1."""
        return len(self.chain(cid)) - 1 + (1 if len(self.roots) > 1 else 0)


# ---------------------------------------------------------------- step 6 gates 1 to 4

def concepts(package, knowledge, added_edges=None, findings=None):
    ctx = _ctx(package, knowledge)
    if ctx.content is None or not ctx.content.get("concepts"):
        raise SystemExit("lantern checks concepts: no concepts in --knowledge")
    fnd = _findings(findings)
    t = Tree(ctx)
    T = THRESHOLDS
    paths = sorted(ctx.inv)
    gates = []

    # 1. coverage: every indexed file in exactly one group
    misses = []
    for p in paths:
        gs = [g for g in t.group.get(p, []) if g in t.leaves]
        if not gs:
            misses.append({"id": f"coverage:unplaced:{p}", "what": "in no group", "path": p})
        elif len(gs) > 1:
            misses.append({"id": f"coverage:several:{p}", "what": "in several groups", "path": p, "groups": sorted(gs)})
    for c in sorted(t.cons):
        if t.kids.get(c) and t.cons[c].get("members"):
            misses.append({"id": f"coverage:parent-members:{c}", "what": "a concept with children has members",
                           "concept": c})
    not_indexed = sorted({m for c in t.cons.values() for m in c.get("members") or [] if m not in ctx.inv})
    gates.append(_gate("1 coverage", len(paths), misses, fnd, {"files": len(paths), "groups": len(t.leaves),
                                                                  "members_not_indexed": len(not_indexed)}))

    # 2. size: children per parent, depth, files per group
    S, misses = T["size"], []
    parents = t.parents()
    if len(t.roots) > 1:
        misses.append({"id": "size:roots", "what": f"{len(t.roots)} concepts without a parent; section 2 has one root",
                       "roots": t.roots})
    for c, ks in parents:
        if not S["children_min"] <= len(ks) <= S["children_max"]:
            misses.append({"id": f"size:children:{c}", "what": f"{len(ks)} children", "concept": c})
    depth = {c: t.depth(c) for c in t.cons}
    for c in sorted(t.cons):
        if depth[c] > S["depth_max"]:
            misses.append({"id": f"size:depth:{c}", "what": f"depth {depth[c]}", "concept": c})
    for c in t.leaves:
        if len(t.files[c]) > S["files_max"]:
            misses.append({"id": f"size:files:{c}", "what": f"{len(t.files[c])} files", "concept": c})
    gates.append(_gate("2 size", len(t.cons), misses, fnd, {
        "concepts": len(t.cons), "parents": len(parents), "max_depth": max(depth.values()),
        "max_children": max((len(k) for _, k in parents), default=0),
        "max_files_per_group": max((len(t.files[c]) for c in t.leaves), default=0)}))

    # 3. cohesion: conductance of every group of three or more files
    g = graph(ctx)
    deg = {}
    for (a, b), w in g.items():
        deg[a] = deg.get(a, 0.0) + w
        deg[b] = deg.get(b, 0.0) + w
    total = sum(deg.values())
    hubs = _hubs(ctx)
    rows, misses, apart = [], [], []
    for c in t.leaves:
        if len(t.files[c]) <= T["cohesion"]["exempt_files_max"]:
            continue
        why = _cohesion_exempt(ctx, t, c)
        fs = t.files[c] - hubs
        vol = sum(deg.get(p, 0.0) for p in fs)
        cut = sum(w for (a, b), w in g.items() if (a in fs) != (b in fs))
        den = min(vol, total - vol)
        phi = cut / den if den > 0 else 0.0
        row = {"concept": c, "files": len(t.files[c]), "cut": cut, "volume": vol, "conductance": phi}
        if why:  # measured, reported, not gated
            apart.append(dict(row, exempt=why, rule=COHESION_EXEMPT_RULE, files_list=sorted(t.files[c])))
            continue
        rows.append(row)
        if phi >= T["cohesion"]["conductance_max"]:
            misses.append({"id": f"cohesion:{c}", "what": f"conductance {phi:.3f}", "concept": c})
    rows.sort(key=lambda r: (-r["conductance"], r["concept"]))
    apart.sort(key=lambda r: (-r["conductance"], r["concept"]))
    gates.append(_gate("3 cohesion", len(rows), misses, fnd, {"groups_checked": len(rows),
                                                               "hubs_removed": len(hubs), "conductance": rows,
                                                               "exempt_test_and_side": apart}))
    gates.append(_flow_gate(ctx, t, added_edges, fnd))
    gates.append(_descriptions(ctx, t, fnd))
    return _result("concepts", gates, inputs={"knowledge": os.path.abspath(knowledge), "added_edges": added_edges,
                                              "findings": findings})


def _added(ctx, path):
    """Added edges (step 3): rows {"from": path or symbol, "to": path or symbol} -> file pairs."""
    if not path:
        return set()
    out = set()
    for r in _read_any(path):
        ends = []
        for k in ("from", "to"):
            v = r.get(k) if isinstance(r, dict) else None
            ends.append({v} if v in ctx.inv else {x for x in ctx.sym_file.get(v, ()) if x})
        out |= {(a, b) for a in ends[0] for b in ends[1] if a != b}
    return out


def _flow_gate(ctx, t, added_edges, fnd):
    ix = ctx.ix
    hubs = _hubs(ctx)
    directed = {}
    for r in ix.rels:
        if r["kind"] in THRESHOLDS["weights"] and r["sf"] is not None and r["df"] is not None and r["sf"] != r["df"]:
            k = (ix.path(r["sf"]), ix.path(r["df"]))
            directed.setdefault(k, {}).setdefault(r["kind"], 0)
            directed[k][r["kind"]] += 1
    added = _added(ctx, added_edges)
    flows = ctx.content.get("flows") or []
    misses, unchecked, rows = [], [], []
    for f in flows:
        a, b = f.get("from"), f.get("to")
        fid = f"flow:{a}>{b}"
        if a not in t.cons or b not in t.cons:
            misses.append({"id": fid, "what": "an end is not a concept"})
            continue
        A, B = t.files[a] - t.files[b], t.files[b] - t.files[a]
        if not A or not B:
            unchecked.append({"id": fid, "what": "an end holds no indexed file"})
            continue
        kinds = ("calls", "includes", "uses")
        ab = {k: sum(directed.get((x, y), {}).get(k, 0) for x in A for y in B) for k in kinds}
        ba = {k: sum(directed.get((y, x), {}).get(k, 0) for x in A for y in B) for k in kinds}
        add = sum(1 for x in A for y in B if (x, y) in added or (y, x) in added)
        rows.append({"flow": fid, "from_uses_to": ab, "to_uses_from": ba, "added_edges": add})
        if not any(ab.values()) and not any(ba.values()) and not add:
            misses.append({"id": fid, "what": "no calls, includes, uses or added edges between the two"})
    # sibling pairs whose traffic is in the top share among the children of one parent need a flow
    und = graph(ctx, coupling=False)
    ends = [(f.get("from"), f.get("to")) for f in flows]
    need = 0
    for c, ks in t.parents():
        pairs = []
        for i in range(len(ks)):
            for j in range(i + 1, len(ks)):
                A, B = t.files[ks[i]] - hubs, t.files[ks[j]] - hubs
                tr = sum(w for (x, y), w in und.items() if (x in A and y in B) or (x in B and y in A))
                pairs.append((tr, ks[i], ks[j]))
        pairs.sort(key=lambda p: (-p[0], p[1], p[2]))
        k = math.ceil(THRESHOLDS["flows"]["top_share"] * len(pairs))
        if not k:
            continue
        cutoff = pairs[k - 1][0]
        for tr, x, y in pairs:
            if tr <= 0 or tr < cutoff:
                continue
            need += 1
            sub_x = {n for n in t.cons if x in t.chain(n)}
            sub_y = {n for n in t.cons if y in t.chain(n)}
            if not any((u in sub_x and v in sub_y) or (u in sub_y and v in sub_x) for u, v in ends):
                misses.append({"id": f"traffic:{x}|{y}", "what": f"traffic {tr:g} in the top share under {c}, no flow",
                               "parent": c})
    return _gate("4 flow evidence", len(flows) + need, misses, fnd, {
        "flows": len(flows), "flows_checked": len(rows), "flows_unchecked": unchecked,
        "sibling_pairs_needing_flow": need, "direction": rows})


def _coded(text):
    """Names written as code: citations (without |shown) and backticked spans."""
    return {m.group(1).split("|")[0].strip() for m in CIT_RE.finditer(text)} | \
        {m.group(2).strip() for m in TICK_RE.finditer(CIT_RE.sub(" ", text))}


def _parents(p):
    parts = p.split("/")[:-1]
    return ["/".join(parts[:k]) for k in range(1, len(parts) + 1)]


def _descriptions(ctx, t, fnd):
    """Gate 5, its rule on descriptions: no folder or namespace, at most three files or symbols."""
    ix = ctx.ix
    namespaces = {s["qualified_name"] for s in ix.symbols.values() if s["kind"] == "namespace"}
    qn = {s["qualified_name"] for s in ix.symbols.values()}
    dirs = {d for p in ctx.inv for d in _parents(p)}
    misses = []
    for c in sorted(t.cons):
        text = t.cons[c].get("plain") or ""
        coded = _coded(text)
        plain = TICK_RE.sub(" ", CIT_RE.sub(" ", MATH_RE.sub(" ", text)))
        words = {m.group(1).rstrip(".") for m in re.finditer(r"(?<![\w./-])(" + NAME + r"(?:/[\w.+-]*)*/?)", plain)}
        names = coded | words
        folders = sorted({n.rstrip("/") for n in names if n.rstrip("/") in dirs and ("/" in n or n in coded)})
        ns = sorted({n.rstrip(":") for n in names if (n in namespaces and n in coded)
                     or (n.endswith("::") and n.rstrip(":") in namespaces)})
        things = sorted({n for n in names if n in ctx.inv or (n in qn and n not in namespaces and (
            n in coded or re.search(r"::|_|[a-z][A-Z]", n)))})
        if folders or ns or len(things) > THRESHOLDS["roundtrip"]["description_names_max"]:
            misses.append({"id": f"description:{c}", "concept": c, "folders": folders, "namespaces": ns,
                           "files_or_symbols": things})
    return _gate("5 descriptions", len(t.cons), misses, fnd)


# ---------------------------------------------------------------- step 6 gate 5: blind round trip

COHESION_EXEMPT_RULE = ("exempt from gate 3: every file of the group has class test in skeleton/inventory.json, "
                        "or the group or a concept above it has side: true, or most of its files sit in layers with side")


def _cohesion_exempt(ctx, t, c):
    """Why a group is exempt from gate 3, or None: a group of test files only, or a side group (the group or a
    concept above it has side: true, or most of its files sit in side layers). Such groups are tied to the code
    they exercise by design, so their conductance is reported apart."""
    fs = t.files[c]
    if fs and all((ctx.inv.get(p) or {}).get("class") == "test" for p in fs):
        return "test files only"
    if any(t.cons[x].get("side") for x in t.chain(c)):
        return "side concept"
    if fs and sum(1 for p in fs if (ctx.layer.get(p) or {}).get("side")) * 2 > len(fs):
        return "side layers"
    return None


SCRUB_RULE = ("indexed paths, their folders and module names are replaced by <path> or <module> only as whole path "
              "tokens, case-sensitive: not after a letter, digit, _, /, . or -, and not before a letter, digit, _ or -; "
              "a bare name without / or . only where a path starts with it (db/...) or quoted; a path with / or . "
              "also in its include-guard form (upper case, / and . as _); never inside a word or a plain English word")


def _token_re(x):
    """SCRUB_RULE as a pattern: a name with / or . as a whole token; a bare name (db, table) only where it is
    part of a path (followed by /) or quoted, since as a plain word it is English, not a path."""
    e = re.escape(x)
    if re.search(r"[/.]", x):
        return re.compile(r"(?<![\w/.\-])" + e + r"(?![\w\-])")
    return re.compile(r"(?<![\w/.\-])" + e + r"(?=/)|(?<=[`'\"])" + e + r"(?=[`'\"])")


def _roundtrip_evidence(ctx):
    """Per file what the goldfish sees: its declarations (those the index files under it, and prototypes declared
    there of symbols defined elsewhere) with their comments, and its test case names. {path: {...}} only for
    files with a leading comment, a declaration or a test case."""
    ix = ctx.ix
    out = {}
    protos = {}
    for sid, fid, line in ix.db.execute("SELECT symbol_id, file_id, start_line FROM occurrences "
                                        "WHERE role='declaration' AND commit_id=?", (ix.cid,)):
        s = ix.symbols.get(sid)
        if s is None or s["file_id"] == fid or ix.files.get(fid) is None or not (is_function(s) or s["kind"] == "variable"):
            continue  # prototypes and extern declarations; a forward class declaration says nothing
        protos.setdefault(ix.files[fid]["path"], {}).setdefault(sid, line)
    cases = {}
    for c in _cases(ctx):
        cases.setdefault(c["path"], []).append(c["name"])
    for p in ctx.inv:
        f = ix.file_by_path.get(p) or {}
        guard = comments.include_guard(f.get("text"), p)
        decl = [{"kind": d["kind"], "name": d["name"], "signature": d.get("signature"), "doc": d.get("doc")}
                for d in sorted(ctx.decls.get(p, []), key=lambda d: (d["line"], d["name"])) if d["name"] != guard]
        lines = (f.get("text") or "").split("\n")
        for sid, line in sorted(protos.get(p, {}).items(), key=lambda kv: (kv[1], kv[0])):
            s = ix.symbols[sid]
            ev = comments.evidence(lines, comments.declaration_start(lines, line, p), p)
            decl.append({"kind": s["kind"], "name": s["qualified_name"], "signature": s["signature"],
                         "doc": ev["text"], "declared_here": True})
        tc = sorted(cases.get(p, []))
        if decl or tc or ctx.inv[p].get("leading_comment"):
            out[p] = {"declarations": decl, "test_cases": tc, "guard": guard}
    return out


ROUNDTRIP_BATCH = 50  # files per goldfish (the groups are repeated in each batch)


def roundtrip_sample(package, knowledge, seed, out, batch=None):
    """Writes <out>/goldfish-NNN.json (the groups and up to batch anonymous files each, one goldfish per batch) and
    <out>/key.json (the answers)."""
    ctx = _ctx(package, knowledge)
    t = Tree(ctx)
    assign = {}
    for g in t.leaves:
        for p in t.files[g]:
            assign.setdefault(p, []).append(g)
    one = sorted(p for p, gs in assign.items() if len(gs) == 1)
    evid = _roundtrip_evidence(ctx)
    no_evidence = [{"path": p, "why": "no leading comment, no declarations or prototypes, no test case names"}
                   for p in one if not evid.get(p)]
    one = [p for p in one if evid.get(p)]
    rng = random.Random(seed)
    n = min(THRESHOLDS["roundtrip"]["sample"], len(one))
    sample = rng.sample(one, n)
    main_folder = {}
    for g in t.leaves:
        c = {}
        for p in t.files[g]:
            c[folder_of(p)] = c.get(folder_of(p), 0) + 1
        if c:
            main_folder[g] = max(sorted(c), key=lambda k: c[k])
    hide = sorted(set(ctx.inv) | {d for p in ctx.inv for d in _parents(p)}, key=lambda x: (-len(x), x))
    mods = sorted({(i.get("module") or "") for i in ctx.inv.values()} - {"", "(none)"}, key=lambda x: (-len(x), x))

    hide_re = [(x, _token_re(x)) for x in hide + [m for m in mods if m not in hide]]
    hide_re += [(x, re.compile(r"(?<![A-Za-z0-9])" + re.escape(re.sub(r"[/.]", "_", x).upper()) + r"(?![A-Za-z0-9])"))
                for x in hide if re.search(r"[/.]", x)]  # as in include guards: DB_BUILDER_H

    def scrub(s, seen):
        """SCRUB_RULE; what was replaced goes into seen."""
        if not s:
            return s
        for x, rx in hide_re:
            s, n = rx.subn("<module>" if x in mods and x not in hide else "<path>", s)
            if n:
                seen.add(x)
        return s
    files, key = [], {}
    for i, p in enumerate(sample, 1):
        fid = f"F{i:03d}"
        seen = set()
        e = evid[p]
        decl = [dict(d, doc=scrub(d.get("doc"), seen)) for d in e["declarations"]]
        files.append({"id": fid, "language": ctx.inv[p].get("language"),
                      "leading_comment": scrub(ctx.inv[p].get("leading_comment"), seen), "declarations": decl,
                      "test_cases": [scrub(c, seen) for c in e["test_cases"]]})
        g = assign[p][0]
        key[fid] = {"path": p, "group": g, "folder_matches_group": folder_of(p) == main_folder.get(g),
                    "left_out": {"include_guard": e["guard"]} if e["guard"] else {}, "scrubbed": sorted(seen)}
    groups = [{"id": g, "title": t.cons[g].get("title"), "plain": t.cons[g].get("plain"),
               "under": [t.cons[x].get("title") for x in t.chain(g)[:-1]]} for g in t.leaves]
    os.makedirs(out, exist_ok=True)
    for old in os.listdir(out):  # the batches of an earlier sample
        if re.fullmatch(r"goldfish(-\d+)?\.json", old):
            os.remove(os.path.join(out, old))
    size = max(1, int(batch or ROUNDTRIP_BATCH))
    gold = []
    for bi in range(0, len(files), size):  # one goldfish per batch; every batch repeats the groups
        g = os.path.join(out, f"goldfish-{bi // size + 1:03d}.json")
        write_json(g, {"task": "Assign each file to the one group whose description fits it best. Answer with JSON "
                               "{file id: group id} for every file.", "groups": groups, "files": files[bi:bi + size]})
        gold.append(g)
    write_json(os.path.join(out, "key.json"), {"seed": seed, "scrub_rule": SCRUB_RULE, "files": key,
                                                "left_out_no_evidence": no_evidence})
    return _result("roundtrip-sample", numbers={"files": n, "groups": len(groups), "seed": seed, "off_folder": sum(
        1 for v in key.values() if not v["folder_matches_group"]), "left_out_no_evidence": len(no_evidence)}, extra={
        "pass": True, "goldfish": gold, "key": os.path.join(out, "key.json"), "left_out_no_evidence": no_evidence,
        "how": f"one fresh goldfish per file of goldfish ({len(gold)} runs); merge their answers into one JSON "
               "object (file ids are unique across the batches) or give the answer files to roundtrip-score "
               "--answers separated by commas"})


def roundtrip_score(key, answers):
    with open(key, encoding="utf-8") as f:
        k = json.load(f)["files"]
    a = {}
    for p in str(answers).split(","):  # one answer file per goldfish batch, merged
        a.update(_read_any(p.strip()))
    R = THRESHOLDS["roundtrip"]
    ok = {fid for fid, v in k.items() if a.get(fid) == v["group"]}
    off = [fid for fid, v in k.items() if not v["folder_matches_group"]]
    agree = len(ok) / len(k) if k else 0.0
    agree_off = sum(1 for fid in off if fid in ok) / len(off) if off else 1.0
    misses = [{"id": f"roundtrip:{fid}", "path": v["path"], "group": v["group"], "answer": a.get(fid),
               "folder_matches_group": v["folder_matches_group"]} for fid, v in sorted(k.items()) if fid not in ok]
    return _result("roundtrip-score", numbers={"files": len(k), "agreement": agree, "off_folder_files": len(off),
                                               "agreement_off_folder": agree_off},
                   extra={"pass": bool(k) and agree >= R["agreement_min"] and agree_off >= R["agreement_off_folder_min"],
                          "misses": misses})


# ---------------------------------------------------------------- step 13 cross-checks

def generated_text(kind, x):
    """True for text Lantern wrote, not the agent: a region of kind auto or with fill-regions provenance. The
    checks never count it (it would grade Lantern's own output)."""
    if kind != "region" or not isinstance(x, dict):
        return False
    gen = ((x.get("provenance") or {}).get("generated_by") or {}).get("model") or ""
    return x.get("kind") == "auto" or str(gen).startswith("lantern")


def _texts(content):
    """[(item id, kind, item, text)] of every text the agent wrote (generated regions left out)."""
    from lantern.knowledge import items

    out = []
    for kind, target, x in items(content):
        if not isinstance(x, dict) or generated_text(kind, x):
            continue
        for field in ("plain", "label", "title", "why", "limits"):
            v = x.get(field)
            if isinstance(v, str) and v.strip() and not (kind == "region" and field == "title"):
                out.append((target, kind, x, v))
    for f in content.get("folders") or []:
        for field in ("title", "summary", "description"):
            if f.get(field):
                out.append((f"folder:{f.get('path')}", "folder", f, f[field]))
    return out


class Names:
    """The shared citation resolver (lantern/citations.py) over the package, with lookups the checks need."""

    def __init__(self, ctx):
        from lantern.citations import Resolver

        ix = self.ix = ctx.ix
        self.ctx = ctx
        self.labels = set(ctx.labels) | {r.get("label") for v in ctx.symtab.values() for r in v}
        docs = {}
        for d, a in ctx.sections:
            docs.setdefault(d, set()).add(a)
        records, commits = set(), []
        rp = os.path.join(ctx.pkg, "docs", "records.json")
        if os.path.exists(rp):
            with open(rp, encoding="utf-8") as f:
                records = {str(r.get("id")) for r in json.load(f)}
        cp = os.path.join(ctx.pkg, "history", "commits.jsonl")
        if os.path.exists(cp):
            with open(cp, encoding="utf-8") as f:
                commits = sorted(json.loads(x)["hash"] for x in f if x.strip())
        cons = concept_tree(ctx.content)[0]
        layers = [lay.get("id") for lay in (ctx.content or {}).get("layers") or []]
        self.res = Resolver([(sid, s["qualified_name"], s["name"], ix.sym_path(sid), s["is_defined"], s["kind"])
                             for sid, s in ix.symbols.items()], {p: r["lines"] for p, r in ctx.inv.items()},
                            self.labels, cons, layers, [(c["name"], c["path"]) for c in ctx.case_rows], docs, records,
                            lambda h: any(c.startswith(h) for c in commits))
        self.by_q, self.by_name = self.res.by_q, self.res.by_name
        self.bases = {}  # method -> the base methods it overrides (all levels)
        direct = {}
        for r in ix.rels:
            if r["kind"] == "overrides" and r["src"] is not None and r["dst"] is not None:
                direct.setdefault(r["src"], set()).add(r["dst"])
        for m in direct:
            seen, todo = set(), list(direct[m])
            while todo:
                x = todo.pop()
                if x not in seen:
                    seen.add(x)
                    todo += list(direct.get(x, ()))
            self.bases[m] = seen
        self.functions = {}  # path -> function symbol ids
        self.by_q_path = {}
        for sid, s in ix.symbols.items():
            p = ix.sym_path(sid)
            self.by_q_path.setdefault((s["qualified_name"], p), []).append(sid)
            if is_function(s):
                self.functions.setdefault(p, []).append(sid)

    def symbols(self, name):
        return self.res.symbols(name)

    def identifier(self, tok):
        """True when a word shaped like code names an indexed symbol: a qualified name, a name, or (with ::)
        the end of exactly one qualified name."""
        return tok in self.by_q or ("." not in tok and tok in self.by_name) or (
            ("::" in tok or "." in tok) and len(self.res.tails.get(tok, ())) == 1)

    def resolve(self, body):
        """(kind, ok, why) for the text inside [[...]]; a plain name is not accepted."""
        r = self.res.resolve(body)
        return r.kind, r.ok and not r.short, r.why


def _symbol_ids(names, item, target):
    """Every symbol id a symbol note's key names (any kind)."""
    n, _, p = target.split(":", 1)[1].partition("@")
    path = p or item.get("file")
    return names.by_q_path.get((n, path), []) if path else names.by_q.get(n, [])


def _subject_functions(names, kind, item, target):
    """Function symbol ids a note speaks for: a symbol note's symbol, a region's innermost enclosing function,
    a file note's functions."""
    ix = names.ix
    if kind == "symbol":
        n, _, p = target.split(":", 1)[1].partition("@")
        path = p or item.get("file")
        return names.by_q_path.get((n, path), []) if path else names.by_q.get(n, [])
    if kind not in ("region", "file"):
        return []
    path = target[5:] if kind == "file" else item.get("_path")
    fns = names.functions.get(path, [])
    if kind == "file":
        return fns
    a, b = item["lines"][0], item["lines"][-1]
    inside = [s for s in fns if (ix.symbols[s]["start_line"] or 0) <= a and b <= (ix.symbols[s]["end_line"] or 0)]
    inside.sort(key=lambda s: ix.symbols[s]["end_line"] - ix.symbols[s]["start_line"])
    return inside[:1]


def crosscheck(package, knowledge, sections=None, added_edges=None, findings=None):
    ctx = _ctx(package, knowledge)
    if ctx.content is None:
        raise SystemExit("lantern checks crosscheck: needs --knowledge")
    fnd = _findings(findings)
    names = Names(ctx)
    ix = ctx.ix
    for p, regs in (ctx.content.get("regions") or {}).items():
        for r in regs:
            if isinstance(r, dict):
                r["_path"] = p
    texts = _texts(ctx.content)
    if not any(kind in ("file", "symbol", "concept", "region") for _, kind, _, _ in texts):
        raise SystemExit(f"lantern checks crosscheck: the knowledge in {knowledge} has no written file note, symbol "
                         "note, concept or region (the project text alone is not enough): nothing to check is a "
                         "failure, not a pass")
    calls, names.sites = {}, {}
    for r in ix.rels:
        if r["kind"] == "calls" and r["src"] is not None:
            calls.setdefault(r["src"], set()).add(r["dst"])
            if r["site_file"] is not None:
                names.sites.setdefault((r["src"], r["dst"]), f"{ix.path(r['site_file'])}:{r['site_line']}")
    added = _added(ctx, added_edges)
    cit, claims, idents, cited_docs, by_kind = [], [], [], set(), {}
    for target, kind, item, text in texts:
        for m in CIT_RE.finditer(text):
            body = m.group(1).split("|")[0].strip()
            k, ok, why = names.resolve(body)
            if k == "lines" and ok and kind == "symbol":
                ext = [(ix.sym_path(s), ix.symbols[s]["start_line"], ix.symbols[s]["end_line"])
                       for s in _symbol_ids(names, item, target)]
                bad = lines_outside(names.res.resolve(body), ext)
                if bad:
                    ok, why = False, bad
            bk = by_kind.setdefault(k, [0, 0])
            bk[0] += 1
            bk[1] += ok
            if k == "doc" and ok:
                cited_docs.add(body[4:])
            if not ok:
                cit.append({"id": f"citation:{target}:{body}", "item": target, "citation": body, "why": why})
            if k in ("calls", "called-by") and ok:
                claims.append(_claim(ctx, names, calls, added, kind, item, target, body, k))
        plain = TICK_RE.sub(" ", CIT_RE.sub(" ", MATH_RE.sub(" ", text)))
        for m in re.finditer(r"(?<![\w.:/-])(" + NAME + r")(?![\w:])", plain):
            tok = m.group(1).rstrip(".")
            shaped = "::" in tok or "_" in tok.strip("_") or re.search(r"[a-z][A-Z]", tok) or "." in tok
            if shaped and names.identifier(tok):
                idents.append({"id": f"identifier:{target}:{tok}", "item": target, "name": tok})
    seen = set()
    idents = [x for x in idents if not (x["id"] in seen or seen.add(x["id"]))]
    n_cit = sum(v[0] for v in by_kind.values())
    n_ok = sum(v[1] for v in by_kind.values())
    gates = [
        _gate("citations", n_cit, cit, fnd, {"citations": n_cit, "resolved": n_ok,
                                              "existence_ratio": n_ok / n_cit if n_cit else None,
                                              "by_kind": {k: {"all": v[0], "resolved": v[1]} for k, v in sorted(by_kind.items())}}),
        _gate("call claims", sum(1 for c in claims if c["status"] != "unchecked"),
              [dict(c, id=f"call:{c['item']}:{c['claim']}") for c in claims if c["status"] == "miss"], fnd,
              {"claims": len(claims), "matched": sum(1 for c in claims if c["status"] == "ok"),
               "matched_with_evidence": [c for c in claims if c["status"] == "ok"],
               "unchecked": [c for c in claims if c["status"] == "unchecked"]}),
        _gate("identifiers outside citations", len(texts), idents, fnd, {"texts": len(texts)}),
    ]
    if sections:
        rows = [r for r in _read_any(sections) if isinstance(r, dict)]
        need = [r for r in rows if r.get("kind") in SECTION_KINDS_CITED]
        miss = [{"id": f"document:{r['doc']}#{r['anchor']}", "kind": r["kind"]} for r in need
                if not r.get("no_code") and f"{r['doc']}#{r['anchor']}" not in cited_docs]
        gates.append(_gate("document coverage", len(need), miss, fnd, {"sections": len(rows), "need_citation": len(need)}))
    else:
        gates.append({"gate": "document coverage", "pass": None, "items": 0, "misses": [], "recorded": [],
                      "findings_allowed": 0, "numbers": {}, "not_run": "give --sections: the section table of step 4b "
                      "as JSON rows {doc, anchor, kind, no_code}"})
    gates.append(_math_gate(ctx, names, fnd))
    return _result("crosscheck", gates, inputs={"knowledge": os.path.abspath(knowledge), "sections": sections,
                                                "added_edges": added_edges, "findings": findings})


def _claim(ctx, names, calls, added, kind, item, target, body, k):
    ix = names.ix
    row = {"item": target, "claim": body}
    subj = _subject_functions(names, kind, item, target)
    if not subj:
        return dict(row, status="unchecked", why="the note speaks for no function")
    n = body.split(":", 1)[1].strip()
    other = names.symbols(n)
    if not other:
        return dict(row, status="miss", why="not a qualified name of the index: write the qualified name")
    if k == "calls":
        pairs = [(s, o) for s in subj for o in other]
    else:
        pairs = [(o, s) for s in subj for o in other]  # (caller, callee)
    hit = next(((a, b) for a, b in pairs if b in calls.get(a, ())), None)
    if hit:
        return dict(row, status="ok", evidence="a call in the index at " + names.sites.get(hit, "an unknown line"))
    bases = names.bases
    for a, b in pairs:  # a calls a method that b overrides: a virtual call that may run b
        hit = sorted(x for x in bases.get(b, ()) if x in calls.get(a, ()))
        if hit:
            return dict(row, status="ok", evidence=f"virtual: {ix.symbols[a]['qualified_name']} calls "
                        f"{ix.symbols[hit[0]]['qualified_name']} at {names.sites.get((a, hit[0]), 'an unknown line')}, "
                        f"which {ix.symbols[b]['qualified_name']} overrides")
    pa, pb = {ix.sym_path(s) for s in subj}, {ix.sym_path(o) for o in other}
    if any((a, b) in added or (b, a) in added for a in pa for b in pb):
        return dict(row, status="ok", evidence="an added edge")
    langs = {(ctx.inv.get(p) or {}).get("language") for p in pa | pb}
    if "python" in langs:
        return dict(row, status="unchecked", why="Python: calls through objects are not in the index")
    if "rust" in langs:
        return dict(row, status="unchecked", why="Rust: trait, closure and macro calls may not be in the index")
    if langs & {"typescript", "javascript", "go", "java", "swift"}:
        return dict(row, status="unchecked", why="dynamic, interface, protocol, or closure calls may not be in the index")
    return dict(row, status="miss", why="no such call in the index or the added edges")


def _math_gate(ctx, names, fnd):
    """Symbols the math notes map to code occur in the file their row names; every equation tag resolves."""
    ix = ctx.ix
    misses, n = [], 0
    for path, rows in sorted(ctx.symtab.items(), key=lambda kv: str(kv[0])):
        f = ix.file_by_path.get(path)
        for r in rows:
            text = re.sub(r"\([^()]*\)?", " ", r.get("symbol") or "")  # a note in parentheses is not a name
            for sym in [x.strip() for x in re.split(r"[,;]", text) if re.fullmatch(NAME, x.strip())]:
                n += 1
                last = re.split(r"::|\.", sym)[-1]
                if f is None or last not in (f.get("text") or ""):
                    misses.append({"id": f"math-map:{r.get('label')}:{sym}", "label": r.get("label"), "symbol": sym,
                                   "file": path, "why": "file not indexed" if f is None else "name not in the file"})
    for path, tags in sorted(ctx.tags.items()):
        for t in tags:
            n += 1
            if t["label"] not in names.labels:
                misses.append({"id": f"math-tag:{path}:{t['line']}:{t['label']}", "label": t["label"],
                               "file": path, "line": t["line"], "why": "label not in the notes"})
    return _gate("math", n, misses, fnd, {"items": n})


# ---------------------------------------------------------------- step 10 symbol coverage

def public_symbols(ctx):
    """[(qualified name, path, kind)] of the symbols that need a note (step 10)."""
    ix = ctx.ix
    decl_files, used_in = {}, {}
    for sid, path, role in ix.db.execute("SELECT o.symbol_id, f.path, o.role FROM occurrences o JOIN files f ON "
                                         "f.id=o.file_id WHERE o.commit_id=?", (ix.cid,)):
        (decl_files if role in ("declaration", "definition") else used_in).setdefault(sid, set()).add(path)
    eps = set()
    p = os.path.join(ctx.pkg, "skeleton", "entry_points.json")
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            eps = {(e["name"], e["path"]) for e in json.load(f)}
    test_scope_sids = {ft["symbol_id"] for ft in ix.facts("test_scope") if ft["symbol_id"] is not None}
    vis_by_sid = {ft["symbol_id"]: ft["value"] for ft in ix.facts("visibility") if ft["symbol_id"] is not None}
    vis_langs = {
        (ctx.inv.get(ix.sym_path(s_id)) or {}).get("language")
        or (ix.files.get(ix.symbols[s_id]["file_id"]) or {}).get("language")
        for s_id in vis_by_sid if s_id in ix.symbols
    }
    out, plain, sets = set(), [], {}
    for sid, s in ix.symbols.items():
        path = ix.sym_path(sid)
        inv = ctx.inv.get(path) or {}
        lang = inv.get("language") or (ix.files.get(s["file_id"]) or {}).get("language")
        name, kind = s["qualified_name"] or s["name"], s["kind"]
        parent = ix.symbols.get(s["parent_id"]) if s["parent_id"] else None
        if not name or "(anonymous" in name or "(unnamed" in name or "(lambda" in name:  # unnamed entities
            continue
        if lang in DATA_LANGUAGES:
            continue
        if (name, path) in eps:
            out.add((name, path, kind))
        elif inv.get("class") == "test" or sid in test_scope_sids:
            continue
        elif lang == "python":
            if name.split(".")[-1].startswith("_"):
                continue
            if kind in ("function", "class") and (parent is None or parent["kind"] == "module"):
                out.add((name, path, kind))
            elif kind == "method" and parent and parent["kind"] == "class" and not parent["name"].startswith("_"):
                out.add((name, path, kind))
        elif lang == "rust":
            if s["is_defined"] and kind in PUBLIC_KINDS and vis_by_sid.get(sid) == "pub":
                out.add((name, path, kind))
        elif lang == "swift":
            if not s["is_defined"] or kind not in PUBLIC_KINDS:
                continue
            vis = vis_by_sid.get(sid)
            if vis is not None:
                if vis in ("public", "open"):
                    out.add((name, path, kind))
            elif "swift" not in vis_langs:
                short = s["name"] or name.rsplit(".", 1)[-1]
                if not short.startswith("_") and (parent is None or parent["kind"] in ("namespace", "module")):
                    out.add((name, path, kind))
        elif lang == "go":
            short = s["name"] or name.rsplit(".", 1)[-1]
            if not s["is_defined"] or not short or short in ("main", "init") or not short[0].isupper():
                continue
            if kind in PUBLIC_KINDS or kind == "interface":
                if parent is None or parent["kind"] in ("namespace", "module") or (parent["name"] and parent["name"][0].isupper()):
                    out.add((name, path, kind))
        elif lang == "java":
            if not s["is_defined"] or (kind not in PUBLIC_KINDS and kind != "interface"):
                continue
            vis = vis_by_sid.get(sid)
            sig = s["signature"] or ""
            if vis is not None:
                if vis == "public":
                    out.add((name, path, kind))
            elif re.search(r"\bpublic\b", sig):
                out.add((name, path, kind))
            elif "java" not in vis_langs and not re.search(r"\b(?:private|protected)\b", sig) and (
                parent is None or parent["kind"] in ("namespace", "module")
            ):
                out.add((name, path, kind))
        elif lang in ("typescript", "javascript"):
            if not s["is_defined"] or (kind not in PUBLIC_KINDS and kind != "interface"):
                continue
            short = s["name"] or name.rsplit(".", 1)[-1]
            if short.startswith("_"):
                continue
            sig = s["signature"] or ""
            if re.search(r"\bexport\b", sig) or parent is None or parent["kind"] in ("namespace", "module"):
                out.add((name, path, kind))
        elif kind == "macro":
            if (used_in.get(sid) or set()) - {path}:
                out.add((name, path, kind))
        elif any(f.rsplit(".", 1)[-1].lower() in HEADER_EXTS for f in (decl_files.get(sid) or set()) | {path}):
            if kind in FUNCTION_KINDS:  # one overload set per qualified name, wherever its members sit
                sets.setdefault(name, []).append((_deleted(ix, sid), not s["is_defined"], path, kind, s["start_line"]))
            elif kind in TYPE_NOTE_KINDS \
                    or (kind == "variable" and (parent is None or parent["kind"] == "namespace")) \
                    or (kind in ("field", "enumerator") and s["documentation"] and _doc_form(ix, sid, path)):
                out.add((name, path, kind))
            elif kind in ("field", "enumerator") and s["documentation"]:
                ev = _evidence(ix, sid, path)
                plain.append({"name": name, "kind": kind, "at": f"{path}:{s['name_line'] or s['start_line']}",
                              "comment": f"{ev['file']}:{ev['lines'][0]}-{ev['lines'][1]}" if ev["lines"] else None,
                              "comment_text": ev["text"], "why": "plain comment, not counted"})
    ctx.plain_not_counted = sorted(plain, key=lambda r: r["at"])
    ctx.overload_sets, ctx.deleted_left_out = {}, []
    for name, ms in sets.items():
        live = sorted(m for m in ms if not m[0])
        ctx.deleted_left_out += [f"{name} at {m[2]}:{m[4]}" for m in ms if m[0]]
        if not live:
            continue  # only = delete declarations: nothing to describe
        out.add((name, live[0][2], live[0][3]))  # the non-deleted definition first
        if len({m[2] for m in ms}) > 1:
            ctx.overload_sets[name] = sorted({m[2] for m in ms})
    ctx.deleted_left_out = sorted(set(ctx.deleted_left_out))
    return sorted(out)


DELETED = re.compile(r"=\s*delete\s*(?:;|$)")


def _deleted(ix, sid):
    """A function declared = delete (its text, from its first to its last line, ends so)."""
    s = ix.symbols[sid]
    f = ix.files.get(s["file_id"]) or {}
    if "_lines" not in f:
        f["_lines"] = (f.get("text") or "").split("\n")
    a, b = s["start_line"] or 0, s["end_line"] or 0
    return bool(a and DELETED.search(" ".join(f["_lines"][a - 1:b]).rstrip()[-200:]))


PUBLIC_RULE = ("C and C++: functions, classes, structs, unions, enums and namespace variables declared or defined "
               "in a header, macros used in another file; Python: module-level functions and classes and methods of "
               "public classes without a leading underscore; Rust: defined pub items outside #[cfg(test)] "
               "(module re-exports are approximated by item-level pub, excluding pub(crate), pub(super) and pub(in)); "
               "Swift: public/open items (or top-level non-_ when visibility is absent); Go: exported uppercase items "
               "(excluding main/init); Java: public items; TypeScript/JavaScript: exported or top-level non-_ items; "
               "config files (TOML/JSON/YAML) excluded; entry points always; test files only their test cases")
OVERLOAD_RULE = ("functions are grouped by qualified name across files: one note (name or name@path, in any of "
                 "the set's files) serves the set; the set is listed under its non-deleted definition; functions "
                 "declared = delete need no note (deleted_left_out lists them)")
DOC_RULE = ("a field or enumerator needs a note only when a documentation comment form of its file type "
            "(/// or /** */ in C and C++) documents it; a plain comment does not count")


def _evidence(ix, sid, path):
    """The comment evidence of a symbol with its file (lantern.prepare.util.symbol_comment)."""
    return symbol_comment(ix, sid)


def _doc_form(ix, sid, path):
    """A field or enumerator documented in a doc comment form of its file type (DOC_RULE)."""
    return _evidence(ix, sid, path)["kind"] == "doc-form"


def coverage(package, knowledge, only=None, findings=None):
    ctx = _ctx(package, knowledge)
    if ctx.content is None:
        raise SystemExit("lantern checks coverage: needs --knowledge")
    fnd = _findings(findings)
    keep = set(_read_any(only)) if only else None
    files = [p for p in sorted(ctx.inv) if keep is None or p in keep]
    fset = set(files)
    notes = ctx.content.get("files") or {}
    have = set()
    for k, e in (ctx.content.get("symbols") or {}).items():
        if (e.get("plain") or "").strip():
            n, _, p = k.partition("@")
            have.add((n, p or e.get("file")))
    fmiss = [{"id": f"file:{p}", "path": p} for p in files if not (notes.get(p) or {}).get("plain", "").strip()]
    pub = [x for x in public_symbols(ctx) if x[1] in fset]
    sid_of = {(s["qualified_name"] or s["name"], ctx.ix.sym_path(i)): i for i, s in ctx.ix.symbols.items()}
    def _lang_of_path(p):
        if not p:
            return None
        f = ctx.ix.file_by_path.get(p)
        return (ctx.inv.get(p) or {}).get("language") or (f.get("language") if f else None)

    smiss = []
    have_names = {(_lang_of_path(p), n) for n, p in have}
    for n, p, k in pub:
        plang = _lang_of_path(p)
        if (n, p) not in have and not (k in FUNCTION_KINDS and ((plang, n) in have_names or (None, n) in have_names)):  # one note serves an overload set
            i = sid_of.get((n, p))
            ev = _evidence(ctx.ix, i, p) if i is not None else {"kind": "none", "lines": None, "text": None}
            line = (ctx.ix.symbols[i]["name_line"] or ctx.ix.symbols[i]["start_line"]) if i is not None else None
            smiss.append({"id": f"symbol:{n}@{p}", "name": n, "path": p, "kind": k, "at": f"{p}:{line}",
                          "comment": dict(ev, lines=f"{ev['file']}:{ev['lines'][0]}-{ev['lines'][1]}" if ev["lines"] else None)})
    plain = [r for r in getattr(ctx, "plain_not_counted", []) if r["at"].split(":")[0] in fset]
    cases = [c for c in _cases(ctx) if c.get("macro") and c["path"] in fset]
    cmiss = [{"id": f"test:{c['name']}@{c['path']}", "name": c["name"], "path": c["path"]} for c in cases
             if (c["name"], c["path"]) not in have]
    rmiss, rnum = _region_misses(ctx, files)
    gates = [_gate("file notes", len(files), fmiss, fnd, {"files": len(files), "with_note": len(files) - len(fmiss)}),
             _gate("regions", rnum["functions_checked"], rmiss, fnd, rnum),
             _gate("public symbol notes", len(pub), smiss, fnd, {"symbols": len(pub), "with_note": len(pub) - len(smiss),
                                                                  "by_kind": _count(k for _, _, k in pub),
                                                                  "rule": PUBLIC_RULE, "rule_fields": DOC_RULE,
                                                                  "rule_overloads": OVERLOAD_RULE,
                                                                  "overload_sets_across_files": getattr(ctx, "overload_sets", {}),
                                                                  "deleted_left_out": getattr(ctx, "deleted_left_out", []),
                                                                  "plain_comment_not_counted": plain}),
             _gate("test case notes", len(cases), cmiss, fnd, {"cases": len(cases), "with_note": len(cases) - len(cmiss)})]
    return _result("coverage", gates, inputs={"knowledge": os.path.abspath(knowledge), "only": only, "findings": findings})


REGION_RULE = ("step 11: a function of more than 15 code lines (blank, comment-only and lone-brace lines not counted) "
               "needs a written function region (title and plain, not generated by fill-regions) covering it, with "
               "written sections under it; in C and Python every function needs a function region (generated ones "
               "count); generated regions never count as written")


def _region_misses(ctx, files):
    """Step 11's done-when as a gate: (misses with file:line, numbers)."""
    from lantern.check import FUNCTION_SECTIONS_OVER, code_lines

    ix = ctx.ix
    regs_of = (ctx.content.get("regions") or {})
    misses, checked = [], 0
    by_file = {}
    for s, x in ix.symbols.items():
        by_file.setdefault(x["file_id"], []).append(s)
    for path in files:
        inv = ctx.inv.get(path) or {}
        f = ix.file_by_path.get(path)
        if f is None or inv.get("class") != "code":
            continue
        lines = (f.get("text") or "").split("\n")
        regs = [r for r in regs_of.get(path) or [] if isinstance(r, dict) and r.get("lines")]
        lang = inv.get("language")
        for sid in sorted(by_file.get(f["id"], [])):
            s = ix.symbols[sid]
            if not (is_function(s) and s["is_defined"] and s["start_line"] and s["end_line"]):
                continue
            first, last = s["start_line"], s["end_line"]
            n = code_lines(lines, first, last, path)
            fr = [(i, r) for i, r in enumerate(regs) if r.get("kind") in ("function", "auto")
                  and r["lines"][0] <= (s["name_line"] or first) and r["lines"][1] >= last]
            written = [(i, r) for i, r in fr if r.get("kind") == "function" and not generated_text("region", r)
                       and (r.get("plain") or "").strip() and (r.get("title") or "").strip()]
            at = f"{path}:{first}"
            if lang in ("c", "python"):
                checked += 1
                if not fr:
                    misses.append({"id": f"region:function:{s['qualified_name']}@{path}", "at": at,
                                   "code_lines": n, "why": "no function region"})
                    continue
            if n > FUNCTION_SECTIONS_OVER:
                checked += lang not in ("c", "python")
                if not written:
                    misses.append({"id": f"region:written:{s['qualified_name']}@{path}", "at": at, "code_lines": n,
                                   "why": f"over {FUNCTION_SECTIONS_OVER} code lines, no written function region"})
                elif not any(r.get("parent") == i and r.get("kind") != "line" and (r.get("plain") or "").strip()
                             and not generated_text("region", r) for i, _ in written for r in regs):
                    misses.append({"id": f"region:sections:{s['qualified_name']}@{path}", "at": at, "code_lines": n,
                                   "why": f"over {FUNCTION_SECTIONS_OVER} code lines, no written sections"})
    return misses, {"functions_checked": checked, "missing": len(misses), "rule": REGION_RULE}


def _count(it):
    out = {}
    for x in it:
        out[x] = out.get(x, 0) + 1
    return dict(sorted(out.items()))


# ---------------------------------------------------------------- step 14 audit sampler and scorer

def _written_notes(ctx, verified=None):
    """[{id, kind, path, lines, text, verified}] of written notes (file, symbol and region notes with text);
    only the verified ones when any is marked verified (provenance.verified or the --verified list)."""
    from lantern.knowledge import items

    ix = ctx.ix
    by_q_path = {}
    for s, sym in ix.symbols.items():
        by_q_path.setdefault((sym["qualified_name"], ix.sym_path(s)), []).append(s)
    cases = _cases(ctx)
    rows = []
    for kind, target, x in items(ctx.content):
        if kind not in ("file", "symbol", "region") or not isinstance(x, dict) or not (x.get("plain") or "").strip() \
                or generated_text(kind, x):
            continue
        if kind == "file":
            path = target[5:]
            lines = [1, (ctx.inv.get(path) or {}).get("lines") or 1]
        elif kind == "symbol":
            n, _, p = target[7:].partition("@")
            path = p or x.get("file")
            sids = by_q_path.get((n, path), [])
            lines = [ix.symbols[sids[0]]["start_line"], ix.symbols[sids[0]]["end_line"]] if sids else None
            if not sids:  # a test case's note: its lines from tests/cases.jsonl
                c = case_of_key(target[7:], x, cases)
                if c:
                    path, lines = c["path"], [c["line"], c["end_line"]]
        else:
            path = target[7:].rsplit(":", 1)[0] if target.startswith("region:") else None
            lines = list(x["lines"])[:2]
        v = (x.get("provenance") or {}).get("verified")
        rows.append({"id": target, "kind": kind, "path": path, "lines": lines, "text": x["plain"],
                     "verified": bool(v) or (verified is not None and target in verified)})
    if any(r["verified"] for r in rows):
        rows = [r for r in rows if r["verified"]]
    return sorted(rows, key=lambda r: r["id"])


def _note_id(ctx, key):
    """The note id (file:..., symbol:...@..., region:...) of a key as written in the knowledge files or as an id."""
    from lantern.knowledge import symbol_file, symbol_target

    if key.split(":", 1)[0] in ("file", "symbol", "region"):
        return key
    if key in (ctx.content.get("files") or {}) or key in ctx.inv:
        return "file:" + key
    syms = ctx.content.get("symbols") or {}
    if key in syms:
        return symbol_target(key, symbol_file(key, syms[key]))
    q, _, at = key.partition("@")  # name@path for a note keyed by its name alone
    if at and q in syms:
        return symbol_target(q, at)
    return "symbol:" + key if at else key


def audit_sample(package, knowledge, seed, verified=None):
    ctx = _ctx(package, knowledge)
    A = THRESHOLDS["audit"]
    ver = None
    if verified:
        v = _read_any(verified)
        v = v if isinstance(v, list) else v.get("notes", [])
        given = [str(r.get("key") if isinstance(r, dict) else r) for r in v]
        ver = {_note_id(ctx, k) for k in given}
    notes = _written_notes(ctx, ver)
    if not notes:
        raise SystemExit(f"lantern checks audit-sample: the knowledge in {knowledge} has no written notes to audit")
    if verified:
        known = {r["id"] for r in notes}
        bad = sorted(k for k in given if _note_id(ctx, k) not in known)
        if bad:
            raise SystemExit(f"lantern checks audit-sample: {len(bad)} of the {len(given)} entries of --verified {verified} "
                             f"name no written note: {', '.join(bad[:20])}{' ...' if len(bad) > 20 else ''}. Use the ids "
                             "of 'lantern checks' (file:<path>, symbol:<qualified name>@<path>, region:<path>:<a>-<b>) or "
                             "the keys of the knowledge files (a file path, a symbol key such as ns::Class::method or "
                             "ns::f@path); a generated region is not a written note")
    rng = random.Random(seed)
    n = min(len(notes), max(A["min"], math.ceil(A["share"] * len(notes))))
    sample = sorted(rng.sample(notes, n), key=lambda r: r["id"])
    ranked = sorted((p for p in ctx.rank if p in ctx.inv), key=lambda p: ctx.rank[p])
    k1 = math.ceil(A["central_share"] * len(ranked))
    rest = sorted(ranked[k1:])
    k2 = min(len(rest), math.ceil(A["random_share"] * len(ranked)))
    two = [{"path": p, "central": True} for p in ranked[:k1]] + \
        [{"path": p, "central": False} for p in sorted(rng.sample(rest, k2))]
    return _result("audit-sample", numbers={"notes": len(notes), "sampled": n, "two_sided_files": len(two),
                                            "only_verified": any(r["verified"] for r in notes), "seed": seed},
                   extra={"pass": True, "sample": sample, "two_sided": two})


def audit_score(verdicts, claims=None, sample=None):
    """verdicts: {note id: "correct" | "error"}; claims: {path: [{"claim": text, "stated": bool}]}; sample: the
    audit-sample result. Fails when a sampled id has no verdict, a verdict names an id outside the sample, the
    sample is below its minimum, or a two-sided file has no claims."""
    A = THRESHOLDS["audit"]
    if not sample:
        raise SystemExit("lantern checks audit-score: give --sample, the audit-sample result the verdicts answer")
    s = _read_any(sample)
    ids = [r["id"] for r in s.get("sample") or []]
    v = _read_any(verdicts)
    unknown = sorted(k for k in v if k not in set(ids))
    missing = sorted(k for k in ids if k not in v)
    bad_value = sorted(k for k, x in v.items() if str(x).lower() not in ("correct", "ok", "error"))
    need = min(A["min"], (s.get("numbers") or {}).get("notes", len(ids)))
    errors = sorted(k for k, x in v.items() if k in set(ids) and str(x).lower() not in ("correct", "ok"))
    judged = [k for k in ids if k in v]
    rate = len(errors) / len(judged) if judged else 0.0
    nums = {"sampled": len(ids), "audited": len(judged), "minimum": need, "errors": len(errors), "error_rate": rate,
            "omission_rate": None}
    problems = ([f"no verdict for sampled id {k}" for k in missing] + [f"verdict for {k}, which is not in the sample"
                                                                        for k in unknown]
                + [f"verdict for {k} is neither correct nor error" for k in bad_value]
                + ([f"{len(judged)} notes audited, fewer than the minimum {need}"] if len(judged) < need else []))
    ok = bool(judged) and not problems and rate < A["error_max"]
    if claims:
        rows = [x for r in _read_any(claims).values() for x in r]
        missed = sum(1 for x in rows if not x.get("stated"))
        nums |= {"claims": len(rows), "not_stated": missed, "omission_rate": missed / len(rows) if rows else 0.0}
        ok = ok and bool(rows) and nums["omission_rate"] < A["omission_max"]
    else:
        ok = False
    if claims:
        two = {r["path"] for r in s.get("two_sided") or []}
        cl = _read_any(claims)
        problems += [f"two-sided file {p} has no claims" for p in sorted(two - set(cl))]
        problems += [f"claims for {p}, which is not a two-sided file of the sample" for p in sorted(set(cl) - two)]
        ok = ok and not problems
    return _result("audit-score", numbers=nums, extra={"pass": ok, "errors": errors, "problems": problems,
                                                       "not_run": None if claims else "give --claims for the omission rate"})


# ---------------------------------------------------------------- step 15 questions

def _enclosing(ix, path, line):
    """The innermost defined function around a line of a file, or None."""
    if not hasattr(ix, "_functions_of"):
        ix._functions_of = {}
        for sid, s in ix.symbols.items():
            if is_function(s) and s["is_defined"]:
                ix._functions_of.setdefault(ix.sym_path(sid), []).append(sid)
    best = None
    for sid in ix._functions_of.get(path, []):
        s = ix.symbols[sid]
        if (s["start_line"] or 0) <= line <= (s["end_line"] or 0):
            if best is None or s["end_line"] - s["start_line"] < ix.symbols[best]["end_line"] - ix.symbols[best]["start_line"]:
                best = sid
    return best


QUESTION_KINDS = ("caller", "document", "equation", "input", "test")


def questions(package, seed, inputs=None, count=None):
    """The newcomer test's questions, each with the ids that answer it, from sources the notes do not control:
    equation tags, the input table of step 2 (--inputs: rows {key, path, line}), test calls, the files documents
    name, the index's callers. Kinds take turns; a kind without a source is skipped and listed."""
    ctx = _ctx(package, None)
    ix = ctx.ix
    count = count or THRESHOLDS["questions"]["count"]
    pools = {k: [] for k in QUESTION_KINDS}
    by_label = {}
    for path, tags in ctx.tags.items():
        for t in tags:
            if t.get("label_kind") == "equation":
                sid = _enclosing(ix, path, t["line"])
                if sid is not None:
                    by_label.setdefault(t["label"], set()).add(ctx.shown(ix.symbols[sid], path))
    pools["equation"] = [(f"Which function carries out equation {lab} of the mathematical notes?", sorted(a))
                         for lab, a in sorted(by_label.items())]
    if inputs:
        by_key = {}
        for r in _read_any(inputs):
            sid = _enclosing(ix, r["path"], int(r["line"]))
            by_key.setdefault(r["key"], set()).add(ctx.shown(ix.symbols[sid], r["path"]) if sid is not None else r["path"])
        pools["input"] = [(f"Which function reads the input key {k}?", sorted(a)) for k, a in sorted(by_key.items())]
    tested, virt = {}, {}
    for c in _cases(ctx):
        for fn in c.get("calls") or []:  # the answer key: direct calls only
            if any((ctx.inv.get(p) or {}).get("class") == "code" for p in ctx.sym_file.get(fn, ())):
                tested.setdefault(fn, set()).add(c["name"])
        for fn in c.get("calls_virtual") or []:  # evidence only: a virtual call may run another override
            virt.setdefault(fn, set()).add(c["name"])
    pools["test"] = [(f"Which test case checks {fn}?", sorted(a),
                      {"through_virtual_calls_not_accepted": sorted(virt[fn] - a)} if virt.get(fn, set()) - a else None)
                     for fn, a in sorted(tested.items())]
    named = {}
    for p, ms in ctx.mentions.items():
        for m in ms:
            if m["kind"] == "path" and (ctx.inv.get(p) or {}).get("class") == "code":
                named.setdefault((m["doc"], m.get("section") or ""), set()).add(p)
    for (d, a), ps in sorted(named.items()):
        if len(ps) <= 3:
            title = (ctx.sections.get((d, a)) or {}).get("title") or a
            pools["document"].append((f"Which source file does {d}, section \"{title}\", name for what it describes?",
                                      sorted(ps)))
    callers = {}
    for path, tab in ctx.callers.items():
        if (ctx.inv.get(path) or {}).get("class") == "code":
            for name, refs in tab.items():
                if (name, path) not in ctx.case_names:  # a test macro's generated symbol is no function to ask about
                    callers.setdefault(name, set()).update(r[0] for r in refs)
    pools["caller"] = [(f"Name a function that calls {n}.", sorted(a)) for n, a in sorted(callers.items())]
    rng = random.Random(seed)
    for k in QUESTION_KINDS:
        rng.shuffle(pools[k])
    qs = []
    while len(qs) < count and any(pools.values()):
        for k in QUESTION_KINDS:
            if pools[k] and len(qs) < count:
                q, a, *ev = pools[k].pop()
                qs.append({"id": f"Q{len(qs) + 1:02d}", "kind": k, "question": q, "answers": a,
                           **({"evidence": ev[0]} if ev and ev[0] else {})})
    return _result("questions", numbers={"questions": len(qs), "by_kind": _count(q["kind"] for q in qs), "seed": seed,
                                         "kinds_without_source": sorted(k for k in QUESTION_KINDS
                                                                        if not any(q["kind"] == k for q in qs))},
                   extra={"pass": len(qs) == count, "questions": qs,
                          "goldfish": [{"id": q["id"], "question": q["question"]} for q in qs]})


def _norm(s):
    return str(s).strip().strip(" " + BT).split("@")[0].replace("()", "")


def _accepted(got, accepted, tails):
    """An answer is right when it is an accepted answer, or a partly qualified name (with :: or .) that is the end
    of exactly one qualified name of the index and of an accepted answer."""
    acc = {_norm(x) for x in accepted}
    g = _norm(got)
    if g in acc:
        return True
    if "::" not in g and "." not in g:
        return False
    qs = tails.get(g) if tails is not None else {x for x in acc if x.endswith("::" + g) or x.endswith("." + g)}
    return bool(qs) and len(qs) == 1 and next(iter(qs)) in acc


def questions_score(questions_file, answers, package=None):
    with open(questions_file, encoding="utf-8") as f:
        qs = json.load(f)
    qs = qs.get("questions", qs) if isinstance(qs, dict) else qs
    a = _read_any(answers)
    tails = None
    if package:
        tails = {}
        for s in IndexView(os.path.join(package, "index.sqlite")).symbols.values():
            q = s["qualified_name"] or ""
            for m in re.finditer(r"::|\.", q):
                tails.setdefault(q[m.end():], set()).add(q)
    miss = []
    for q in qs:
        got = a.get(q["id"])
        if got is None or not _accepted(got, q["answers"], tails):
            miss.append({"id": q["id"], "question": q["question"], "answer": got, "accepted": q["answers"]})
    score = 1 - len(miss) / len(qs) if qs else 0.0
    return _result("questions-score", numbers={"questions": len(qs), "correct": len(qs) - len(miss), "score": score},
                   extra={"pass": bool(qs) and score >= THRESHOLDS["questions"]["score_min"], "misses": miss})


# ---------------------------------------------------------------- the package's checks/ part

COMMANDS = {
    "concepts": ("6", "gates 1 to 4 and the description rule of gate 5",
                 "lantern checks <package> concepts --knowledge <dir> [--added-edges <file>] [--findings <file>]"),
    "roundtrip-sample": ("6", "gate 5: the goldfish's input and the answer key",
                         "lantern checks <package> roundtrip-sample --knowledge <dir> --seed <n> --dir <out> [--goldfish-files 50]"),
    "roundtrip-score": ("6", "gate 5: agreement of the goldfish's assignment with the key",
                        "lantern checks <package> roundtrip-score --key <key.json> --answers <file>"),
    "coverage": ("10", "file, public symbol and test case notes",
                 "lantern checks <package> coverage --knowledge <dir> [--only <files>] [--findings <file>]"),
    "crosscheck": ("13", "citations, call claims, identifiers outside citations, document coverage, math maps and tags",
                   "lantern checks <package> crosscheck --knowledge <dir> [--sections <file>] [--added-edges <file>] "
                   "[--findings <file>]"),
    "audit-sample": ("14", "the audit sample and the files of the two-sided check",
                     "lantern checks <package> audit-sample --knowledge <dir> --seed <n> [--verified <file>]"),
    "audit-score": ("14", "audit error rate and omission rate",
                    "lantern checks <package> audit-score --sample <audit-sample result> --verdicts <file> --claims <file>"),
    "questions": ("15", "the newcomer test's questions with their answers",
                  "lantern checks <package> questions --seed <n> [--inputs <file>]"),
    "questions-score": ("15", "the newcomer test's score",
                        "lantern checks <package> questions-score --questions <file> --answers <file>"),
}


def write(out_dir):
    """checks/checks.json in the package: thresholds, the commands, and the hash of the code that applies them."""
    write_json(os.path.join(out_dir, "checks", "checks.json"), {
        "thresholds": THRESHOLDS, "code": "lantern/prepare/checks.py", "code_sha256": code_hash(),
        "findings": "a miss is recorded as a finding by listing its id in --findings (JSON list of ids, or {id: "
                    "reason}); a gate passes when every miss is fixed or recorded and recorded misses are at most "
                    "finding_cap of the gate's items",
        "commands": {k: {"step": v[0], "checks": v[1], "usage": v[2]} for k, v in COMMANDS.items()},
        "exit": "0 when the check passes, 1 when it fails"})


def main(package, name, a):
    pk = os.path.abspath(package)
    cj = os.path.join(pk, "checks", "checks.json")
    warn = None
    if os.path.exists(cj):
        with open(cj, encoding="utf-8") as f:
            rec = json.load(f)
        if rec.get("code_sha256") != code_hash() or rec.get("thresholds") != json.loads(dumps(THRESHOLDS)):
            warn = "the checks code or thresholds differ from those the package was prepared with"
    else:
        warn = "the package has no checks/checks.json (prepared by an older lantern)"
    run = {
        "concepts": lambda: concepts(pk, a.knowledge, a.added_edges, a.findings),
        "roundtrip-sample": lambda: roundtrip_sample(pk, a.knowledge, a.seed, a.dir, getattr(a, "goldfish_files", None)),
        "roundtrip-score": lambda: roundtrip_score(a.key, a.answers),
        "coverage": lambda: coverage(pk, a.knowledge, a.only, a.findings),
        "crosscheck": lambda: crosscheck(pk, a.knowledge, a.sections, a.added_edges, a.findings),
        "audit-sample": lambda: audit_sample(pk, a.knowledge, a.seed, a.verified),
        "audit-score": lambda: audit_score(a.verdicts, a.claims, getattr(a, "sample", None)),
        "questions": lambda: questions(pk, a.seed, a.inputs),
        "questions-score": lambda: questions_score(a.questions, a.answers, package),
    }
    r = run[name]()
    if warn:
        r["warning"] = warn
    return r
