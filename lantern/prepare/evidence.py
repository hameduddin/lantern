"""evidence/: utility hubs, the weighted file graph without them, graph clusters (Louvain), change coupling
without mass commits, test co-coverage, centrality (PageRank) and reachability from entry points."""

import os
from itertools import combinations

from lantern.globs import match_any
from lantern.prepare.util import folder_of, is_function, write_json, write_jsonl

COCOVERAGE_MAX_FILES = 200  # a test case reaching more files gives no co-coverage pairs


def pagerank(nodes, out_edges, damping=0.85, iters=60):
    """Weighted PageRank; out_edges: {node: {node: weight}}. Deterministic (fixed order, fixed iterations)."""
    nodes = sorted(nodes)
    n = len(nodes)
    if not n:
        return {}
    pr = {v: 1.0 / n for v in nodes}
    tot = {v: sum(out_edges.get(v, {}).values()) for v in nodes}
    for _ in range(iters):
        nxt = {v: (1.0 - damping) / n for v in nodes}
        dangling = sum(pr[v] for v in nodes if not tot[v])
        for v in nodes:
            if tot[v]:
                for w, x in sorted(out_edges[v].items()):
                    nxt[w] += damping * pr[v] * x / tot[v]
        share = damping * dangling / n
        pr = {v: nxt[v] + share for v in nodes}
    return pr


def louvain(nodes, weights):
    """Louvain community detection on an undirected weighted graph, deterministic: nodes are visited in
    sorted order and ties go to the smallest community id. weights: {(a, b): w} with a < b.
    Returns {node: community index}, communities numbered by size then first member."""
    nodes = sorted(nodes)
    member = {v: [v] for v in nodes}  # super node -> original nodes
    adj = {v: {} for v in nodes}
    for (a, b), w in weights.items():
        adj[a][b] = adj[a].get(b, 0) + w
        adj[b][a] = adj[b].get(a, 0) + w
    while True:
        m2 = sum(sum(x.values()) for x in adj.values())
        if m2 == 0:
            break
        deg = {v: sum(adj[v].values()) for v in adj}
        comm = {v: v for v in adj}
        ctot = dict(deg)
        moved_any = False
        for _ in range(20):
            moved = False
            for v in sorted(adj):
                cv = comm[v]
                links = {}
                for u, w in adj[v].items():
                    if u != v:
                        links[comm[u]] = links.get(comm[u], 0) + w
                ctot[cv] -= deg[v]
                best, gain = cv, links.get(cv, 0) - ctot[cv] * deg[v] / m2
                for c in sorted(links, key=str):
                    g = links[c] - ctot[c] * deg[v] / m2
                    if g > gain + 1e-12:
                        best, gain = c, g
                ctot[best] += deg[v]
                if best != cv:
                    comm[v] = best
                    moved = moved_any = True
            if not moved:
                break
        if not moved_any:
            break
        groups = {}
        for v in sorted(adj, key=str):
            groups.setdefault(comm[v], []).append(v)
        new_adj, new_member = {}, {}
        for c, vs in groups.items():
            key = min(x for v in vs for x in member[v])
            new_member[key] = sorted(x for v in vs for x in member[v])
            for v in vs:
                comm[v] = key
            new_adj[key] = {}
        for v in adj:
            for u, w in adj[v].items():
                a, b = comm[v], comm[u]
                new_adj[a][b] = new_adj[a].get(b, 0) + w
        if len(new_adj) == len(adj):
            break
        adj, member = new_adj, new_member
    comms = sorted(member.values(), key=lambda m: (-len(m), m[0]))
    return {v: i for i, m in enumerate(comms) for v in m}


def file_edges(ix, s, virtual=False):
    """{(src path, dst path): weight} over calls, includes and uses, with the [prepare] edge_weights. With
    virtual, also a calls edge from each file that calls a base method to each file overriding it."""
    w = s["edge_weights"]
    out = {}
    base_callers, overriders = {}, {}
    for r in ix.rels:
        if virtual and r["kind"] == "calls" and r["dst"] is not None and r["sf"] is not None:
            base_callers.setdefault(r["dst"], set()).add(ix.path(r["sf"]))
        if virtual and r["kind"] == "overrides" and r["dst"] is not None and r["sf"] is not None:
            overriders.setdefault(r["dst"], set()).add(ix.path(r["sf"]))
        if r["kind"] not in w or r["sf"] is None or r["df"] is None or r["sf"] == r["df"]:
            continue
        k = (ix.path(r["sf"]), ix.path(r["df"]))
        out[k] = out.get(k, 0.0) + w[r["kind"]]
    for base, files in overriders.items():
        for a in base_callers.get(base, ()):
            for b in files:
                if a != b:
                    out[(a, b)] = out.get((a, b), 0.0) + w["calls"]
    return out


def build(out_dir, ix, g, s, hist, cases, eps, log):
    d = os.path.join(out_dir, "evidence")
    paths = sorted(ix.file_by_path)
    cls = {ix.files[fid]["path"]: c for fid, c in g.cls.items()}
    edges = file_edges(ix, s)

    # utility hubs: used by many files, from [prepare] hubs, never from [prepare] not_hubs
    fan_in, fan_out = {}, {}
    for (a, b) in edges:
        if cls[a] != "test" and cls[b] != "test":
            fan_in.setdefault(b, set()).add(a)
            fan_out.setdefault(a, set()).add(b)
    active = {p for e in edges for p in e if cls[p] != "test"}
    need = max(s["hub_min_fan_in"], s["hub_fan_in_fraction"] * len(active))
    hubs = []
    for p in paths:
        fi, fo = len(fan_in.get(p, ())), len(fan_out.get(p, ()))
        rule = "configured" if match_any(p, s["hubs"]) else (
            "fan-in" if fi >= need and fo <= s["hub_max_fan_out"] else None)
        if rule and not match_any(p, s["not_hubs"]):
            hubs.append({"path": p, "fan_in": fi, "fan_out": fo, "rule": rule,
                         "used_by": sorted(fan_in.get(p, ())), "uses": sorted(fan_out.get(p, ()))})
    hub_set = {h["path"] for h in hubs}
    write_json(os.path.join(d, "hubs.json"), {"rule": f"used by at least {need:g} files (of {len(active)} non-test "
                                                      f"files with edges) and using at most {s['hub_max_fan_out']}, "
                                                      "or listed in [prepare] hubs", "hubs": hubs})

    # change coupling, without mass and merge commits, between indexed files
    indexed = set(paths)
    changes, pair = {}, {}
    for c in hist["commits"]:
        if c["mass"] or c["merge"]:
            continue
        fs = sorted(set(c["files"]) & indexed)
        for p in fs:
            changes[p] = changes.get(p, 0) + 1
        for a, b in combinations(fs, 2):
            pair[(a, b)] = pair.get((a, b), 0) + 1
    coupling = []
    for (a, b), n in pair.items():
        if n >= s["coupling_min"]:
            coupling.append({"a": a, "b": b, "commits": n, "changes_a": changes[a], "changes_b": changes[b],
                             "confidence": n / min(changes[a], changes[b]), "hub": a in hub_set or b in hub_set})
    coupling.sort(key=lambda e: (-e["commits"], -e["confidence"], e["a"], e["b"]))
    write_jsonl(os.path.join(d, "coupling.jsonl"), coupling)

    # test co-coverage: test cases that reach both files
    cov, wide = {}, 0
    for c in cases:
        fs = [p for p in c["reaches_files"] if p not in hub_set]
        if len(fs) > COCOVERAGE_MAX_FILES:  # reaches too much to say what belongs together (and pairs grow as n^2)
            wide += 1
            continue
        for a, b in combinations(sorted(fs), 2):
            cov[(a, b)] = cov.get((a, b), 0) + 1
    cocov = [{"a": a, "b": b, "cases": n} for (a, b), n in cov.items() if n >= 2]
    cocov.sort(key=lambda e: (-e["cases"], e["a"], e["b"]))
    write_jsonl(os.path.join(d, "cocoverage.jsonl"), cocov)

    # the file graph without hubs and test files, coupling added; clusters
    und = {}
    for (a, b), w in edges.items():
        if a in hub_set or b in hub_set or cls[a] == "test" or cls[b] == "test":
            continue
        k = (min(a, b), max(a, b))
        und[k] = und.get(k, 0.0) + w
    for e in coupling:
        if e["hub"] or cls[e["a"]] == "test" or cls[e["b"]] == "test":
            continue
        k = (e["a"], e["b"])
        und[k] = und.get(k, 0.0) + s["edge_weights"].get("coupling", 0.5) * e["commits"]
    write_jsonl(os.path.join(d, "file_graph.jsonl"),
                [{"a": a, "b": b, "weight": w} for (a, b), w in sorted(und.items())])
    gnodes = sorted({p for k in und for p in k})
    comm = louvain(gnodes, und)
    clusters = {}
    for p, c in comm.items():
        clusters.setdefault(c, []).append(p)
    w_in, w_border, coup_in, tests_in = {}, {}, {}, {}
    for (a, b), w in und.items():
        ca, cb = comm.get(a), comm.get(b)
        if ca == cb:
            w_in[ca] = w_in.get(ca, 0.0) + w
        else:
            w_border[ca] = w_border.get(ca, 0.0) + w
            w_border[cb] = w_border.get(cb, 0.0) + w
    for rows_, acc, key in ((coupling, coup_in, "commits"), (cocov, tests_in, "cases")):
        for e in rows_:
            if comm.get(e["a"]) is not None and comm.get(e["a"]) == comm.get(e["b"]):
                acc[comm[e["a"]]] = acc.get(comm[e["a"]], 0) + e[key]
    rows = []
    for c in sorted(clusters):
        fs = sorted(clusters[c])
        mods, fold = {}, {}
        for p in fs:
            m = ix.file_by_path[p]["module"] or "(none)"
            mods[m] = mods.get(m, 0) + 1
            fold[folder_of(p)] = fold.get(folder_of(p), 0) + 1
        inside, border = w_in.get(c, 0.0), w_border.get(c, 0.0)
        ccoup, ctests = coup_in.get(c, 0), tests_in.get(c, 0)
        top_m = max(sorted(mods), key=lambda k: mods[k])
        top_f = max(sorted(fold), key=lambda k: fold[k])
        rows.append({"cluster": c, "files": fs, "size": len(fs), "weight_inside": inside, "weight_border": border,
                     "modules": dict(sorted(mods.items())), "folders": dict(sorted(fold.items())),
                     "signals": {"module_share": mods[top_m] / len(fs), "module": top_m,
                                 "folder_share": fold[top_f] / len(fs), "folder": top_f,
                                 "coupling_commits_inside": ccoup, "test_cases_inside": ctests}})
    # per module: how the clusters split it (agreement of signal C with signal G)
    split = {}
    for r in rows:
        for m, n in r["modules"].items():
            split.setdefault(m, {})[str(r["cluster"])] = n
    write_json(os.path.join(d, "clusters.json"), {
        "method": "Louvain modularity on the file graph (calls, includes, uses weighted by [prepare] edge_weights, "
                  "change coupling added), utility hubs and test files removed; deterministic order",
        "clusters": rows, "modules_split": dict(sorted(split.items()))})

    # centrality: PageRank on the call graph (functions) and on the file graph; reachability from entry points
    out_e = {}
    fnodes = [sid for sid, sym in ix.symbols.items() if is_function(sym)]
    for src, calls in g.calls.items():
        for _, _, dst in calls:
            out_e.setdefault(src, {})
            out_e[src][dst] = out_e[src].get(dst, 0) + 1
    pr = pagerank(set(fnodes) | set(out_e) | {d for v in out_e.values() for d in v}, out_e)
    prod = [e for e in eps if not e["test"]]
    reach_by = {}
    for e in prod:
        sid = next((i for i, sym in ix.symbols.items() if sym["qualified_name"] == e["name"]
                    and ix.sym_path(i) == e["path"]), None)
        if sid is None:
            continue
        for x in g.reach([sid]):
            reach_by.setdefault(x, set()).add(e["path"])
    rank_cls = {"code": 0, "generated": 1, "test": 2}
    from lantern.prepare.util import is_auxiliary_path
    aux_map = {p: is_auxiliary_path(p, s) for p in paths}
    funcs = []
    for sid in pr:
        sym = ix.symbols[sid]
        p = ix.sym_path(sid)
        funcs.append({"name": sym["qualified_name"], "path": p, "line": sym["start_line"], "pagerank": pr[sid],
                      "fan_in": len(g.callers.get(sid, ())), "fan_out": len({d for _, _, d in g.calls.get(sid, ())}),
                      "reached_from": len(reach_by.get(sid, ())), "class": cls.get(p, "code"),
                      "auxiliary": aux_map.get(p, False), "hub_file": p in hub_set})
    funcs.sort(key=lambda r: (rank_cls[r["class"]], r["auxiliary"], r["hub_file"], -r["pagerank"], r["path"],
                              r["line"] or 0, r["name"]))
    for i, r in enumerate(funcs, 1):
        r["rank"] = i
    write_jsonl(os.path.join(d, "centrality_functions.jsonl"), funcs)
    fe = {}
    for (a, b), w in edges.items():
        fe.setdefault(a, {})[b] = w
    fpr = pagerank(paths, fe)
    reached = {}
    for x in reach_by:
        reached[ix.sym_path(x)] = reached.get(ix.sym_path(x), 0) + 1
    # Excess call-graph PageRank mass above the uncalled-node floor (teleportation + dangling share),
    # so standalone files with many uncalled functions do not outrank heavily called core modules.
    base_pr = min((v for sid, v in pr.items() if not g.callers.get(sid)), default=0.0)
    fmass = {}
    for sid, v in pr.items():
        if not g.callers.get(sid):
            continue
        q = ix.sym_path(sid)
        excess = max(0.0, v - base_pr)
        if excess > 0.0:
            fmass[q] = fmass.get(q, 0.0) + excess
    files = [{"path": p, "function_pagerank": fmass.get(p, 0.0), "pagerank": fpr[p], "fan_in": len(fan_in.get(p, ())), "fan_out": len(fan_out.get(p, ())),
              "class": cls[p], "auxiliary": aux_map.get(p, False), "hub": p in hub_set,
              "reached_functions": reached.get(p, 0)} for p in paths]
    files.sort(key=lambda r: (rank_cls[r["class"]], r["auxiliary"], r["hub"], -r["function_pagerank"], -r["pagerank"], r["path"]))
    for i, r in enumerate(files, 1):
        r["rank"] = i
    write_json(os.path.join(d, "centrality_files.json"), files)
    log(f"evidence: {len(hubs)} hubs, {len(rows)} clusters, {len(coupling)} coupled pairs, "
        f"{len(cocov)} co-covered pairs ({wide} test cases reaching more than {COCOVERAGE_MAX_FILES} files left out), "
        f"{len(funcs)} functions ranked")
    return {"hubs": hubs, "clusters": rows, "coupling": coupling, "cocoverage": cocov, "functions": funcs,
            "files": files, "split": split}
