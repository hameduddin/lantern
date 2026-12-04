"""digest/digest.md (a ranked summary capped near [prepare] digest_tokens, every item with a pointer into the
data), stats.json (project statistics) and estimate.json (items and estimated tokens per step)."""

import os

from lantern.prepare.util import CHARS_PER_TOKEN, TYPE_KINDS, is_function, tokens, write_text


def count_lines(text, path):
    """(code, comment, blank) lines, comments by the file's type (lantern/comments.py)."""
    from lantern.comments import scan

    kinds = scan(text.split("\n"), path)
    return kinds.count("code"), kinds.count("comment"), kinds.count("blank")

def stats(ix, sk, ev, docs, hist, cases, binfo):
    by_lang, by_mod = {}, {}
    for f in ix.files.values():
        c, m, b = count_lines(f["text"], f["path"])
        for tbl, k in ((by_lang, f["language"] or "other"), (by_mod, f["module"] or "(none)")):
            e = tbl.setdefault(k, {"files": 0, "lines": 0, "code": 0, "comment": 0, "blank": 0})
            e["files"] += 1
            e["lines"] += f["line_count"]
            e["code"] += c
            e["comment"] += m
            e["blank"] += b
    kinds = {}
    for sym in ix.symbols.values():
        kinds[sym["kind"]] = kinds.get(sym["kind"], 0) + 1
    funcs = [s for s in ix.symbols.values() if is_function(s)]
    rels = {}
    for r in ix.rels:
        rels[r["kind"]] = rels.get(r["kind"], 0) + 1
    longest = sorted((s for s in funcs if s["is_defined"]),
                     key=lambda s: (-((s["end_line"] or 0) - (s["start_line"] or 0)), s["qualified_name"]))[:10]
    code_funcs = [r for r in ev["functions"] if r["class"] == "code"]
    return {
        "files": {"total": len(ix.files), "lines": sum(f["line_count"] for f in ix.files.values()),
                  "by_language": by_lang, "by_module": by_mod,
                  "largest": [{"path": f["path"], "lines": f["line_count"]} for f in
                              sorted(ix.files.values(), key=lambda f: (-f["line_count"], f["path"]))[:10]]},
        "symbols": {"total": len(ix.symbols), "by_kind": kinds, "functions": len(funcs),
                    "functions_defined": sum(1 for s in funcs if s["is_defined"]),
                    "types": sum(1 for s in ix.symbols.values() if s["kind"] in TYPE_KINDS),
                    "longest_functions": [{"name": s["qualified_name"], "path": ix.sym_path(s["id"]),
                                           "lines": (s["end_line"] or 0) - (s["start_line"] or 0) + 1}
                                          for s in longest]},
        "relationships": rels,
        "fan": {"most_called": [{"name": r["name"], "path": r["path"], "fan_in": r["fan_in"]} for r in
                                sorted(code_funcs, key=lambda r: (-r["fan_in"], r["name"], r["path"]))[:10]],
                "most_calling": [{"name": r["name"], "path": r["path"], "fan_out": r["fan_out"]} for r in
                                 sorted(code_funcs, key=lambda r: (-r["fan_out"], r["name"], r["path"]))[:10]],
                "files_most_used": [{"path": r["path"], "fan_in": r["fan_in"]} for r in
                                    sorted(ev["files"], key=lambda r: (-r["fan_in"], r["path"]))[:10]]},
        "cycles": {"modules": len(sk["deps"]["module"]["cycles"]), "folders": len(sk["deps"]["folder"]["cycles"]),
                   "file_includes": len(sk["deps"]["file_include_cycles"])},
        "entry_points": {"production": sum(1 for e in sk["entry_points"] if not e["test"]),
                         "test": sum(1 for e in sk["entry_points"] if e["test"])},
        "tests": {"cases": len(cases), "files": len({c["path"] for c in cases}), "ctest": len(binfo.get("ctest", [])),
                  "functions_reached": len({n for c in cases for n in c["calls"]})},
        "history": {"commits": len(hist["commits"]), "mass_commits": sum(1 for c in hist["commits"] if c["mass"]),
                    "first": min((c["date"][:10] for c in hist["commits"]), default=None),
                    "last": max((c["date"][:10] for c in hist["commits"]), default=None), "shallow": hist["shallow"]},
        "documents": {"documents": len(docs["documents"]), "sections": len(docs["sections"]),
                      "labels": len(docs["labels"]),
                      "equations": sum(1 for r in docs["labels"] if r["kind"] == "equation"),
                      "code_tags": len(docs["tags"]), "records": len(docs["records"]),
                      "names": len(docs["names"]),
                      "names_unresolved": sum(1 for e in docs["names"].values() if e["how"] is None),
                      "paths": len(docs["paths"]),
                      "paths_unresolved": sum(1 for e in docs["paths"].values() if e["how"] in (None, "ambiguous"))},
    }


# ---------------------------------------------------------------------------------------------
# estimate: items and tokens per step, by fixed rules (see "method")

def estimate(ix, sk, docs, cases, digest_tokens):
    code_files = [r for r in sk["inventory"] if r["class"] != "test"]
    text_tok = sum(tokens(ix.file_by_path[r["path"]]["text"]) for r in code_files)
    doc_tok = sum(r["lines"] * 12 for r in docs["documents"]) // CHARS_PER_TOKEN
    defined = sum(1 for s in ix.symbols.values() if is_function(s) and s["is_defined"]) + \
        sum(1 for s in ix.symbols.values() if s["kind"] in TYPE_KINDS)
    mods = len(sk["deps"]["module"]["nodes"])
    steps = {
        "2": {"items": len(sk["inventory"]), "tokens": digest_tokens + 20000, "basis": "digest plus queries"},
        "3": {"items": len(sk["entry_points"]), "tokens": digest_tokens + 40000 + 2000 * len(sk["entry_points"]),
              "basis": "digest, run paths, design documents"},
        "4": {"items": len(docs["sections"]), "tokens": digest_tokens + doc_tok + 30000,
              "basis": "digest, evidence, every document once"},
        "5-8": {"items": mods, "tokens": 60000 + 8000 * mods, "basis": "concepts, tests, layers, titles"},
        "9": {"items": 20, "tokens": 2 * (10 * 15000 + 10 * 40000 + 20 * 6000),
              "basis": "pilot of 20 files (ten with 15,000-token packs, ten with 40,000) through steps 10, 11 and 14, "
                       "two rounds"},
        "10": {"items": len(code_files) + defined, "tokens": text_tok * 2 + 1500 * len(code_files) + 300 * defined,
               "basis": "each file read once with its pack, notes written"},
        "11": {"items": len(code_files), "tokens": text_tok * 2, "basis": "each file read once, regions written"},
        "12-13": {"items": len(docs["names"]), "tokens": 30000, "basis": "glossary, mechanical checks"},
        "14": {"items": len(code_files) + defined, "tokens": text_tok + 800 * (len(code_files) + defined) // 2,
               "basis": "verification of every note"},
        "15-16": {"items": 1, "tokens": 40000, "basis": "build, look, report"},
    }
    return {"method": f"tokens are characters / {CHARS_PER_TOKEN}; document lines count 12 characters; per-item "
                      "overheads are fixed constants of lantern/prepare/digest.py",
            "steps": steps, "total": sum(v["tokens"] for v in steps.values()),
            "split_check": "compare with the budget split of section 6.3"}


# ---------------------------------------------------------------------------------------------
# digest

def _sec(title, pointer, lines):
    return {"title": title, "pointer": pointer, "lines": lines}


def digest(ix, sk, ev, docs, hist, cases, binfo, st, cap, outdir):
    S = []
    proj = ix.commit
    S.append(_sec("Project", "stats.json", [
        f"- commit {proj['hash'][:12]}, indexer {ix.indexer}",
        f"- {st['files']['total']} files, {st['files']['lines']} lines; {st['symbols']['functions_defined']} functions "
        f"defined, {st['symbols']['types']} types; relationships {st['relationships']}",
        f"- languages: " + ", ".join(f"{k} {v['files']} files {v['lines']} lines"
                                     for k, v in sorted(st["files"]["by_language"].items())),
        f"- tests: {st['tests']['cases']} cases in {st['tests']['files']} files; CTest {st['tests']['ctest']}",
        f"- history: {st['history']['commits']} commits ({st['history']['mass_commits']} mass), "
        f"{st['history']['first']} to {st['history']['last']}" + (", shallow" if st['history']['shallow'] else ""),
        f"- documents: {st['documents']['documents']} with {st['documents']['sections']} sections, "
        f"{st['documents']['equations']} labelled equations, {st['documents']['records']} records",
    ]))
    lines = []
    for e in sorted(sk["entry_points"], key=lambda e: (e["test"], e["path"])):
        lines.append(f"- {e['name']} at {e['path']}:{e['line']} ({'test, ' if e['test'] else ''}{e['kind']}; "
                     f"run path: {e['runpath']}, {e['runpath_lines']} lines)")
        if not e["test"]:
            with open(os.path.join(outdir, e["runpath"])) as f:
                rp = f.read().split("\n")
            lines += ["      " + x for x in rp[:25] if x]
    S.append(_sec("Entry points and the start of their run paths", "skeleton/entry_points.json", lines))
    mods = sorted(st["files"]["by_module"].items(), key=lambda kv: (-kv[1]["lines"], kv[0]))
    lines = [f"- {m}: {v['files']} files, {v['lines']} lines" for m, v in mods]
    edges = sorted(sk["deps"]["module"]["edges"], key=lambda e: (-(e["calls"] + e["includes"]), e["from"], e["to"]))
    lines += ["", "Module edges (calls, includes, uses):"] + [
        f"- {e['from']} -> {e['to']}: {e['calls']}, {e['includes']}, {e['uses']}" for e in edges[:60]]
    cyc = sk["deps"]["module"]["cycles"]
    lines += ["", "Module cycles: " + ("; ".join(" <-> ".join(c) for c in cyc) if cyc else "none")]
    S.append(_sec("Modules and their dependencies", "skeleton/deps.json", lines))
    fn = [r for r in ev["functions"] if r["class"] == "code" and not r["hub_file"]]
    S.append(_sec("Most central functions (PageRank on calls; code before tests)", "evidence/centrality_functions.jsonl",
                  [f"{r['rank']}. {r['name']}  {r['path']}:{r['line']}  in {r['fan_in']} out {r['fan_out']}"
                   + (f" reached from {r['reached_from']} entry points" if r["reached_from"] else "") for r in fn[:80]]))
    by_label = {}
    for r in sk.get("labels") or []:
        by_label[r["label"]] = by_label.get(r["label"], 0) + 1
    S.append(_sec("Labelled comments", "skeleton/labels.jsonl",
                  [f"{len(sk.get('labels') or [])} comments start with a label: " + (", ".join(
                      f"{k} {v}" for k, v in sorted(by_label.items(), key=lambda kv: (-kv[1], kv[0]))) or "none")]))
    S.append(_sec("Most central files", "evidence/centrality_files.json",
                  [f"{r['rank']}. {r['path']}  in {r['fan_in']} out {r['fan_out']} {r['class']}"
                   for r in ev["files"] if not r["hub"]][:50]))
    lines = []
    for c in ev["clusters"]:
        sg = c["signals"]
        lines.append(f"- cluster {c['cluster']}: {c['size']} files; module {sg['module']} {sg['module_share']:.0%}, "
                     f"folder {sg['folder']} {sg['folder_share']:.0%}; coupling inside {sg['coupling_commits_inside']}, "
                     f"tests inside {sg['test_cases_inside']}: " + ", ".join(c["files"][:8])
                     + (f" and {c['size'] - 8} more" if c["size"] > 8 else ""))
    split = [(m, v) for m, v in sorted(ev["split"].items()) if len(v) > 1]
    if split:
        lines += ["", "Modules split across clusters (signals C and G disagree):"] + [
            f"- {m}: " + ", ".join(f"cluster {k} has {n}" for k, n in sorted(v.items(), key=lambda kv: -kv[1]))
            for m, v in split]
    S.append(_sec("Graph clusters with their signals", "evidence/clusters.json", lines))
    lines, secs_of = [], {}
    for x in docs["sections"]:
        secs_of.setdefault(x["doc"], []).append(x)
    for r in sorted(docs["documents"], key=lambda r: (r["authority"] if r["authority"] is not None else 1e9, r["path"])):
        lines.append(f"- {r['path']} ({r['kind']}, {r['lines']} lines, {r['sections']} sections, last {r['last_date']}"
                     + (", modified" if r["modified"] else "") + (f", authority {r['authority']}" if r["authority"]
                                                                 is not None else "") + ")"
                     + (f": {r['title']}" if r["title"] else ""))
        for sc in [x for x in secs_of.get(r["path"], []) if 1 <= x["level"] <= 2][:12]:
            lines.append(f"      #{sc['anchor']} {sc['title']} (line {sc['line']}, {sc['date']})")
    S.append(_sec("Documents and their top sections", "docs/documents.json, docs/sections.jsonl", lines))
    un = sorted((e for e in docs["names"].values() if e["how"] is None), key=lambda e: (-e["mentions"], e["text"]))
    up = sorted((e for e in docs["paths"].values() if e["how"] in (None, "ambiguous")),
                key=lambda e: (-e["mentions"], e["text"]))
    S.append(_sec("Drift: names and paths documents mention that do not resolve", "docs/names.json, docs/paths.json",
                  [f"- path {e['text']} ({e['how'] or 'not found'}; {', '.join(e['docs'][:3])})" for e in up[:40]]
                  + [f"- name {e['text']} ({e['mentions']}x; {', '.join(e['docs'][:3])})" for e in un[:150]]))
    if docs["records"]:
        S.append(_sec("Records", "docs/records.json",
                      [f"- {r['id']} {r['title'] or ''} ({r['date']}, {r['status'] or 'no status'}): "
                       f"{len(r['files'])} files, {len(r['symbols'])} symbols" for r in docs["records"]]))
    tf = {}
    for c in cases:
        e = tf.setdefault(c["path"], {"n": 0, "tags": set(), "calls": set(), "helpers": set(), "reach": set()})
        e["n"] += 1
        e["tags"].update(c["tags"])
        e["calls"].update(c["calls"])
        e["helpers"].update(c.get("calls_in_tests") or [])
        e["reach"].update(c["reaches_files"])
    nocmd = set((binfo or {}).get("without_command") or [])

    def why0(p, e):
        if e["reach"] or e["calls"] or e["helpers"]:
            return ""
        if p in nocmd:
            return (" (no compile command, so libclang did not parse it: build/build.json "
                    "compile_commands.indexed_sources_without_command)")
        return " (its cases call nothing the index resolves)"
    S.append(_sec("Tests (calls: functions outside test files called directly; through helpers: functions of the "
                  "test files, such as fixture methods; reach: files reached through both, virtual calls included)",
                  "tests/cases.jsonl, build/build.json",
                  [f"- {p}: {e['n']} cases; tags {', '.join(sorted(e['tags'])[:8]) or 'none'}; calls "
                   f"{len(e['calls'])} functions directly, {len(e['helpers'])} through helpers; reaches "
                   f"{len(e['reach'])} files{why0(p, e)}" for p, e in sorted(tf.items())]))
    S.append(_sec("Change coupling (no mass commits) and test co-coverage", "evidence/coupling.jsonl, evidence/cocoverage.jsonl",
                  [f"- {e['a']} + {e['b']}: {e['commits']} commits, confidence {e['confidence']:.2f}"
                   for e in ev["coupling"][:40]]
                  + [f"- tested together: {e['a']} + {e['b']}: {e['cases']} cases" for e in ev["cocoverage"][:30]]))
    S.append(_sec("Utility hubs (left out of clusters and coupling)", "evidence/hubs.json",
                  [f"- {h['path']}: used by {h['fan_in']} files ({h['rule']})" for h in ev["hubs"]]))
    kinds = {}
    for c in sk["missing_edges"]:
        kinds.setdefault(c["kind"], []).append(c)
    lines = []
    for k, cs in sorted(kinds.items()):
        lines.append(f"- {k}: {len(cs)}")
        lines += [f"      {c['path']}:{c['line']} {c.get('from') or ''} -> {c.get('to') or ''}".rstrip() for c in cs[:15]]
    S.append(_sec("Candidate edges the index lacks", "skeleton/missing_edges.jsonl", lines))
    S.append(_sec("Long functions (outlines in the data)", "skeleton/long_functions.txt",
                  [f"- {ix.symbols[i]['qualified_name']} {ix.sym_path(i)}:{ix.symbols[i]['start_line']}-"
                   f"{ix.symbols[i]['end_line']}" for i in sorted(sk["long"], key=lambda i: (
                       -(ix.symbols[i]["end_line"] - ix.symbols[i]["start_line"]), ix.symbols[i]["qualified_name"]))]))
    tg = sorted(binfo.get("targets", []), key=lambda t: (t.get("excluded", False), t["name"]))
    S.append(_sec("Build", "build/build.json", [f"- status: {binfo.get('status')}"] + [
        f"- {t['name']} ({t['type']}{', excluded folder' if t.get('excluded') else ''}): {len(t['sources'])} sources" + (f", depends {', '.join(t['depends'][:6])}"
                                                                     if t["depends"] else "") for t in tg[:60]]))
    # budget: shortest sections first, each at most an equal share of what is left
    head = f"# Input package digest\n\nRanked summary; each section names the data it comes from. Cap: {cap} tokens.\n"
    left = cap - tokens(head)
    full = [tokens(_render(sc, len(sc["lines"]))) for sc in S]
    order = sorted(range(len(S)), key=lambda i: (full[i], i))
    keep = {}
    for k, i in enumerate(order):
        share = left // (len(order) - k)
        n = len(S[i]["lines"])
        while n > 0 and tokens(_render(S[i], n)) > share:
            n = max(0, n - max(1, n // 10))
        keep[i] = n
        left -= tokens(_render(S[i], n))
    text = head + "".join(_render(S[i], keep[i]) for i in range(len(S)))
    write_text(os.path.join(outdir, "digest", "digest.md"), text)
    return tokens(text)


def _render(sc, n):
    more = len(sc["lines"]) - n
    body = "\n".join(sc["lines"][:n])
    tail = f"\n... {more} more lines in the data" if more > 0 else ""
    return f"\n## {sc['title']}\n\nData: {sc['pointer']}\n\n{body}{tail}\n"
