"""The digests for steps 10 to 16 (docs/knowledge-agent-instructions.md section 7, phase 2), written by
lantern packs with --knowledge into packs/digest/<step>.md: ranked, capped, with pointers into the data."""

import json
import os

from lantern.prepare.util import is_function, tokens, write_text


def _cap(lines, cap):
    out, n = [], 0
    for i, line in enumerate(lines):
        n += tokens(line + "\n")
        if n > cap:
            out.append(f"(cut at {cap} tokens: {len(lines) - i} more lines)")
            break
        out.append(line)
    return "\n".join(out) + "\n"


def _functions(ctx):
    """{path: [(name, start, end, lines)]} of defined functions."""
    ix = ctx.ix
    out = {}
    for sid, s in ix.symbols.items():
        if is_function(s) and s["is_defined"] and s["start_line"] and s["end_line"]:
            out.setdefault(ix.sym_path(sid), []).append((s["qualified_name"], s["start_line"], s["end_line"],
                                                         s["end_line"] - s["start_line"] + 1))
    return {p: sorted(v, key=lambda f: (f[1], f[0])) for p, v in out.items()}


def write(ctx, rows, package, log):
    from lantern.prepare import checks

    cap = (ctx.manifest.get("config", {}).get("prepare_settings") or {}).get("digest_tokens", 20000)
    d = os.path.join(package, "packs", "digest")
    T = checks.THRESHOLDS
    n_files = len(ctx.inv)
    ranked = sorted((p for p in ctx.rank if p in ctx.inv), key=lambda p: ctx.rank[p])
    central = ranked[:max(1, -(-n_files // 20))]
    pub = checks.public_symbols(ctx)
    pub_by = {}
    for n, p, k in pub:
        pub_by[p] = pub_by.get(p, 0) + 1
    notes = (ctx.content or {}).get("files") or {}
    syms = (ctx.content or {}).get("symbols") or {}
    fns = _functions(ctx)
    batch_of = {p: r["batch"] for r in rows for p in r["files"]}
    est = {}
    ep = os.path.join(package, "estimate.json")
    if os.path.exists(ep):
        with open(ep, encoding="utf-8") as f:
            est = json.load(f)

    def head(step, title, data):
        return [f"# Step {step} digest: {title}", "", f"Data: {data}. Cap: {cap} tokens.", ""]

    # 10
    L = head(10, "file and symbol notes", "packs/index.json, packs/batches/, skeleton/declarations.jsonl")
    L[1:1] = ["", "Rule: " + checks.DOC_RULE + "; each declaration carries its comment evidence (kind doc-form, plain "
              "or none, the comment's lines, its first line) in skeleton/declarations.jsonl, and lantern checks "
              "coverage lists the fields and enumerators with only a plain comment as plain_comment_not_counted."]
    documented = set()
    for sid, s in ctx.ix.symbols.items():
        if (s["documentation"] or "").strip():
            documented.add((s["qualified_name"], ctx.ix.sym_path(sid)))
    n_doc = sum(1 for n, p, _ in pub if (n, p) in documented)
    cases = [c for c in checks._cases(ctx) if c.get("macro")]  # as lantern checks coverage counts them
    L += [f"- {n_files} indexed files; {len(pub)} public symbols and {len(cases)} test cases (tests/cases.jsonl) need "
          f"a note (rule: lantern checks coverage); the knowledge has {len(notes)} file notes and {len(syms)} symbol "
          "and test case notes now",
          f"- documentation in the code: {n_doc} of {len(pub)} public symbols have a doc comment "
          f"({(100 * n_doc // len(pub)) if pub else 0} percent); the others are read from their code",
          f"- {len(rows)} batches in centrality order; work them in this order and stop when the step's budget is spent", "",
          "## Batches", "", "| batch | groups | files | public symbols | pack tokens | entries cut |", "| --- | --- | --- | --- | --- | --- |"]
    for r in rows:
        L.append(f"| {r['batch']} | {', '.join(r['groups'])} | {len(r['files'])} | {sum(pub_by.get(p, 0) for p in r['files'])} "
                 f"| {r['tokens']} | {sum(r['cut'].values())} |")
    L += ["", "## The 5 percent most central files (why, limits and history of at most three commits or records)", ""]
    L += [f"- {p} ({batch_of.get(p)})" for p in central]
    write_text(os.path.join(d, "10.md"), _cap(L, cap))

    # 11
    L = head(11, "code regions", "index.sqlite (statements), docs/code_tags.jsonl, packs/batches/")
    tagged = {}
    for p, tags in ctx.tags.items():
        for t in tags:
            for f in fns.get(p, []):
                if f[1] <= t["line"] <= f[2]:
                    tagged.setdefault((p, f[0]), set()).add(t["label"])
    long_ = sorted(((p, f) for p, fs in fns.items() for f in fs if f[3] > 250), key=lambda x: (-x[1][3], x[0]))
    need = sum(1 for fs in fns.values() for f in fs if f[3] > 15)
    L += [f"- {sum(len(v) for v in fns.values())} defined functions; {need} span over 15 lines (written notes on the function "
          f"region and its sections); {len(long_)} over 250 lines (list them in 11-regions.md)",
          f"- {len(tagged)} kernels: functions holding equation tags; their regions follow the math's operation order", "",
          "## Kernels by batch", ""]
    for (p, name), labs in sorted(tagged.items(), key=lambda kv: (batch_of.get(kv[0][0]) or "", kv[0])):
        L.append(f"- {batch_of.get(p)} {name} ({p}): {', '.join(sorted(labs))}")
    L += ["", "## Functions over 250 lines", ""] + [f"- {p}:{f[1]}-{f[2]} {f[0]} ({f[3]} lines)" for p, f in long_]
    write_text(os.path.join(d, "11.md"), _cap(L, cap))

    # 12
    refs = {}
    for c in checks._cases(ctx):
        for r in c.get("reference_files") or []:
            refs.setdefault(r, []).append(c["name"])
    L = head(12, "glossary and facts", "docs/labels.jsonl, docs/symbol_tables.jsonl, docs/code_tags.jsonl, tests/cases.jsonl")
    L += [f"- {len(ctx.labels)} labels in the notes; {sum(len(v) for v in ctx.tags.values())} code lines cite a label "
          f"in {len(ctx.tags)} files; {sum(len(v) for v in ctx.symtab.values())} symbol table rows",
          "- input parameters: from 02-inputs.md (the package does not find run-file keys)", "",
          "## Reference files and the test cases that use them", ""]
    L += [f"- {r}: {', '.join(sorted(set(v))[:5])}" for r, v in sorted(refs.items())]
    write_text(os.path.join(d, "12.md"), _cap(L, cap))

    # 13 to 16: what to run and where the numbers go
    cmds = checks.COMMANDS
    L = head(13, "cross-checks", "checks/checks.json")
    L += [f"- {cmds['crosscheck'][2]}", "- --sections: the section table of 04b as JSON rows {doc, anchor, kind, no_code}; "
          "--added-edges: 03-added-edges as JSON rows {from, to} (paths or qualified names)",
          f"- target existence ratio {T['crosscheck']['existence_ratio_target']}; findings at most "
          f"{T['finding_cap']:.0%} of each gate's items", "- run again after step 14"]
    write_text(os.path.join(d, "13.md"), _cap(L, cap))
    k1 = -(-n_files * 2 // 100)
    L = head(14, "verification", "packs/batches/ (one verification batch per pack), checks/checks.json")
    L += [f"- verify in the batches of step 10 ({len(rows)}), each with its pack",
          f"- audit: {cmds['audit-sample'][2]}; sample {T['audit']['share']:.0%} of the verified notes, at least "
          f"{T['audit']['min']}; errors under {T['audit']['error_max']:.0%}",
          f"- two-sided check: the {k1} most central files plus a random {T['audit']['random_share']:.0%}; omission rate "
          f"under {T['audit']['omission_max']:.0%}; score with {cmds['audit-score'][2]}", "", "## The 2 percent most central files", ""]
    L += [f"- {p}" for p in ranked[:k1]]
    write_text(os.path.join(d, "14.md"), _cap(L, cap))
    L = head(15, "build, look, test", "checks/checks.json")
    L += [f"- questions: {cmds['questions'][2]} ({T['questions']['count']} questions; kinds take turns: caller, document, "
          "equation, input (needs --inputs from 02-inputs), test)",
          f"- score: {cmds['questions-score'][2]}; at least {T['questions']['score_min']:.0%}"]
    write_text(os.path.join(d, "15.md"), _cap(L, cap))
    L = head(16, "report", "estimate.json, the results of lantern checks")
    L += ["- numbers: the JSON results of concepts, roundtrip-score, coverage, crosscheck, audit-score and questions-score",
          "- estimated tokens per step (estimate.json):"]
    for k, v in sorted((est.get("steps") or {}).items(), key=lambda kv: str(kv[0])):
        L.append(f"  - {k}: {v if not isinstance(v, dict) else v.get('tokens', v)}")
    write_text(os.path.join(d, "16.md"), _cap(L, cap))
    log(f"packs: digests for steps 10 to 16 in {d}")
