"""lantern packs: phase 2 of the input package (docs/knowledge-agent-instructions.md section 7).

One context pack per batch of files: the style card, each file's concept and layer (when knowledge
exists), its declarations, callers and callees, document and math references, tests and history, cut to
the pack size. Entries are ranked (tier, then the file's centrality, then their order) and taken greedily
until the pack is full, so the most useful context survives the cut. The files' own text is not in the
pack: the worker reads the files the pack lists, by path and sha256.
"""

import datetime
import json
import os

from lantern.prepare.util import HEADER_EXTS, IndexView, dumps, sha256_file, sha256_json, tokens, tree_hashes, write_json, write_text

BATCH_FILES = 20  # files per batch (step 10: batches of 10 to 20 files by group)
NOTE_KINDS_LOW = {"field", "enumerator", "namespace", "namespace_alias", "parameter"}
MAX_REFS = 8  # callers or callees listed per symbol before the rest go to tier 3
MAX_CASES = 12  # test cases named per file


def _load(pkg, rel):
    p = os.path.join(pkg, rel)
    if not os.path.exists(p):
        return [] if rel.endswith(".jsonl") else {}
    with open(p, encoding="utf-8") as f:
        if rel.endswith(".jsonl"):
            return [json.loads(x) for x in f if x.strip()]
        return json.load(f)


def load_knowledge(root):
    """The knowledge directory as one content object, with folders.json added (None when root is None)."""
    if not root:
        return None
    from lantern.knowledge import load, require_dir

    require_dir(root, "lantern")
    c = load(root)
    p = os.path.join(root, "folders.json")
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            c["folders"] = json.load(f).get("folders") or []
    return c


def knowledge_hash(root):
    if not root:
        return None
    rows = []
    for d, dirs, names in os.walk(root):
        dirs[:] = sorted(x for x in dirs if x != "work")
        for n in sorted(names):
            if n.endswith(".json"):
                p = os.path.join(d, n)
                rows.append([os.path.relpath(p, root).replace(os.sep, "/"), sha256_file(p)])
    return sha256_json(rows)


def concept_tree(content):
    """(by id, children by parent id, group of each member path, ancestors chain of each id)."""
    cons = {c["id"]: c for c in (content or {}).get("concepts") or [] if c.get("id")}
    kids = {}
    for c in cons.values():
        kids.setdefault(c.get("parent"), []).append(c["id"])
    for k in kids:
        kids[k].sort(key=lambda i: (cons[i].get("order") or 0, i))
    group = {}
    for c in cons.values():
        for m in c.get("members") or []:
            group.setdefault(m, []).append(c["id"])

    def chain(i):
        out, seen = [], set()
        while i is not None and i in cons and i not in seen:
            seen.add(i)
            out.append(i)
            i = cons[i].get("parent")
        return out[::-1]
    return cons, kids, group, chain


class Context:
    """Everything a pack needs about the package, loaded once."""

    def __init__(self, pkg, knowledge=None):
        self.pkg = pkg
        with open(os.path.join(pkg, "MANIFEST.json"), encoding="utf-8") as f:
            self.manifest = json.load(f)
        self.inv = {r["path"]: r for r in _load(pkg, "skeleton/inventory.json")}
        self.rank = {r["path"]: r["rank"] for r in _load(pkg, "evidence/centrality_files.json")}
        self.decls = {}
        for d in _load(pkg, "skeleton/declarations.jsonl"):
            self.decls.setdefault(d["path"], []).append(d)
        self.ix = IndexView(os.path.join(pkg, "index.sqlite"), self.manifest.get("repo", {}).get("commit"))
        ix = self.ix
        self.case_rows = _load(pkg, "tests/cases.jsonl")
        # symbols a test macro generates go by their case's name
        self.generated = {(q, c["path"]): c["name"] for c in self.case_rows for q in c.get("symbols") or []}

        def shown(sym, path):
            return self.generated.get((sym["qualified_name"], path)) or sym["qualified_name"]
        self.shown = shown
        self.case_names = {(c["name"], c["path"]) for c in self.case_rows}
        self.callers, self.callees = {}, {}  # path -> {symbol name: {(other name, path, line)}}
        for r in ix.rels:
            if r["kind"] != "calls" or r["src"] is None or r["sf"] == r["df"]:
                continue
            a, b = ix.symbols[r["src"]], ix.symbols[r["dst"]]
            pa, pb = ix.path(r["sf"]), ix.path(r["df"])
            site = (ix.path(r["site_file"]) or pa, r["site_line"] or a["start_line"])
            na, nb = shown(a, pa), shown(b, pb)
            self.callees.setdefault(pa, {}).setdefault(na, set()).add((nb, pb, b["start_line"]))
            self.callers.setdefault(pb, {}).setdefault(nb, set()).add((na,) + site)
        self.sym_file = {}
        for s in ix.symbols.values():
            self.sym_file.setdefault(s["qualified_name"], set()).add(ix.path(s["file_id"]))
        self.mentions = {}
        for m in _load(pkg, "docs/mentions.jsonl"):
            if m["kind"] == "path" and m.get("target") in self.inv:
                self.mentions.setdefault(m["target"], []).append(m)
            elif m["kind"] == "name" and m.get("how") == "qualified":
                for q in m.get("symbols") or []:
                    for p in self.sym_file.get(q, ()):
                        self.mentions.setdefault(p, []).append(m)
        self.sections = {(s["doc"], s["anchor"]): s for s in _load(pkg, "docs/sections.jsonl")}
        self.labels = {r["label"]: r for r in _load(pkg, "docs/labels.jsonl")}
        self.tags = {}
        for t in _load(pkg, "docs/code_tags.jsonl"):
            self.tags.setdefault(t["path"], []).append(t)
        self.symtab = {}
        for t in _load(pkg, "docs/symbol_tables.jsonl"):
            self.symtab.setdefault(t.get("file"), []).append(t)
        self.cases = {}
        for c in self.case_rows:
            for p in sorted(set(c["reaches_files"]) | {c["path"]}):
                self.cases.setdefault(p, []).append(c)
        self.history = _load(pkg, "history/files.json")
        self.content = load_knowledge(knowledge)
        self.cons, self.kids, self.group, self.chain = concept_tree(self.content)
        self.layer = {}
        for lay in (self.content or {}).get("layers") or []:
            for m in lay.get("members") or []:
                self.layer.setdefault(m, lay)

    def order(self, paths):
        return sorted(paths, key=lambda p: (self.rank.get(p, 10 ** 9), p))


def _sym_line(d):
    sig = f" {d['signature']}" if d.get("signature") else ""
    rng = f"{d['line']}-{d['end_line']}" if d.get("end_line") and d["end_line"] != d["line"] else f"{d['line']}"
    doc = f": {' '.join(d['doc'].split())[:300]}" if d.get("doc") else ""
    c = d.get("comment") or {}
    at = f"{c['file']}:" if c.get("file") and c["file"] != d.get("path") else "lines "
    ev = f" (comment {c['kind']}, {at}{c['lines'][0]}-{c['lines'][1]})" if c.get("lines") else " (no comment)"
    return f"- {d['kind']} {d['name']}{sig} [{rng}]{ev}{doc}"


def file_entries(ctx, path, central):
    """[(tier, section, text, id)] for one file. Tier 1 survives cuts first, tier 3 last. The id names the entry
    in the package's data (CUT_SOURCES), so a worker can fetch an entry the pack had to cut."""
    return [e if len(e) == 4 else e + (None,) for e in _entries(ctx, path, central)]


CUT_SOURCES = {"concept": "concepts.json (concept id)", "layer": "layers.json (layer id)",
               "declarations": "skeleton/declarations.jsonl (key)",
               "callers": "index.sqlite relationships of kind calls, by this file's called symbol",
               "callees": "index.sqlite relationships of kind calls, by this file's calling symbol",
               "math": "docs/code_tags.jsonl and docs/symbol_tables.jsonl (label)",
               "documents": "docs/mentions.jsonl (doc:line)", "tests": "tests/cases.jsonl (reaches_files holds the path)",
               "history": "history/files.json (commit hash or record)"}


def _entries(ctx, path, central):
    out = []
    inv = ctx.inv.get(path, {})
    cons = ctx.group.get(path, [])
    for cid in cons:
        chain = " > ".join(ctx.cons[i].get("title") or i for i in ctx.chain(cid))
        out.append((1, "concept", f"- {cid} ({chain}): {ctx.cons[cid].get('plain') or ''}", cid))
    if ctx.content is not None and not cons:
        out.append((1, "concept", "- not placed in any concept"))
    lay = ctx.layer.get(path)
    if lay:
        out.append((1, "layer", f"- {lay.get('id')} ({lay.get('title') or ''}): {lay.get('plain') or ''}", lay.get("id")))
    for d in sorted(ctx.decls.get(path, []), key=lambda d: (d["line"], d["name"])):
        out.append((3 if d["kind"] in NOTE_KINDS_LOW else 1, "declarations", _sym_line(d), d.get("key") or d["name"]))
    for sec, table, arrow in (("callers", ctx.callers, "called by"), ("callees", ctx.callees, "calls")):
        for name, refs in sorted(table.get(path, {}).items()):
            refs = sorted(refs, key=lambda r: (ctx.rank.get(r[1], 10 ** 9), r[1], r[2] or 0, r[0]))
            head = ", ".join(f"{r[0]} ({r[1]}:{r[2]})" for r in refs[:MAX_REFS])
            out.append((2, sec, f"- {name} {arrow} {head}", name))
            if refs[MAX_REFS:]:
                out.append((3, sec, f"- {name} {arrow} also " + ", ".join(f"{r[0]} ({r[1]}:{r[2]})" for r in refs[MAX_REFS:]),
                            name + " (beyond the first " + str(MAX_REFS) + ")"))
    for t in sorted(ctx.tags.get(path, []), key=lambda t: (t["line"], t["label"])):
        lab = ctx.labels.get(t["label"]) or {}
        text = f": {' '.join(lab['text'].split())[:400]}" if lab.get("text") else ""
        where = f" ({lab['path']}:{lab['line']})" if lab.get("path") else ""
        out.append((2, "math", f"- line {t['line']} cites {t['label']}{where}{text}", t["label"]))
    for t in sorted(ctx.symtab.get(path, []), key=lambda t: (t.get("label") or "", t.get("symbol") or "")):
        out.append((2, "math", f"- table {t.get('_table')}: {t.get('label')} maps {t.get('symbol')}"
                    + (f" ({t['note']})" if t.get("note") else ""), t.get("label")))
    seen = set()
    for m in sorted(ctx.mentions.get(path, []), key=lambda m: (m["doc"], m["line"], m["text"])):
        k = (m["doc"], m.get("section"), m["text"])
        if k in seen:
            continue
        seen.add(k)
        sec = ctx.sections.get((m["doc"], m.get("section"))) or {}
        out.append((2, "documents", f"- {m['doc']}#{m.get('section')} ({sec.get('title', '')}, {sec.get('date', '')}) "
                    f"line {m['line']} names {m['text']}", f"{m['doc']}:{m['line']}"))
    cases = sorted(ctx.cases.get(path, []), key=lambda c: (c["path"] != path, c["path"], c["line"]))
    if cases:  # one entry: the cases in the file itself first, then those that reach it from other files
        shown = "; ".join(f"{c['name']} ({c['path']}:{c['line']})" for c in cases[:MAX_CASES])
        more = f"; and {len(cases) - MAX_CASES} more" if len(cases) > MAX_CASES else ""
        out.append((3, "tests", f"- {len(cases)} test cases: {shown}{more}", path))
    h = ctx.history.get(path) or {}
    for i, c in enumerate(h.get("commits") or []):
        out.append((2 if central and i < 3 else 3, "history", f"- {c['hash']} {c['date']} {c['subject']}", c["hash"]))
    for r in h.get("records") or []:
        out.append((2, "history", f"- record {r}", f"record {r}"))
    return out


SECTIONS = ["concept", "layer", "declarations", "callers", "callees", "math", "documents", "tests", "history"]
TITLES = {"concept": "Concept", "layer": "Layer", "declarations": "Declarations (kind, name, signature, lines, comment kind and lines, doc)",
          "callers": "Callers in other files", "callees": "Callees in other files",
          "math": "Math references", "documents": "Document references", "tests": "Tests that reach it",
          "history": "History (commits without mass commits, records)"}


CUT_RESERVE = 80  # tokens kept for the cut summary at the end


def render_head(ctx, batch, files, budget, style):
    head = [f"# Context pack {batch}", "",
            f"Pack size {budget} tokens (characters / 4). The files' text is not in this pack: read each file "
            "at the path given and check its sha256.", ""]
    if style:
        head += ["## Style card", "", style.strip(), ""]
    head += ["## Files", ""]
    for p in files:
        i = ctx.inv.get(p, {})
        lead = f" {i['leading_comment']}" if i.get("leading_comment") else ""
        head.append(f"- {p} ({i.get('language')}, {i.get('lines')} lines, {i.get('class')}, centrality rank "
                    f"{ctx.rank.get(p)}, sha256 {(i.get('sha256') or '')[:16]}){lead}")
    head.append("")
    return "\n".join(head)


def render_pack(ctx, batch, files, budget, style):
    """(text, tokens, cut counts per section) for one batch."""
    head_text = render_head(ctx, batch, files, budget, style)
    left = budget - tokens(head_text) - CUT_RESERVE
    if left < 0:
        raise SystemExit(f"lantern packs: the style card and file list of {batch} need {tokens(head_text)} tokens, "
                         f"more than the pack size {budget}")
    n_central = max(1, len(ctx.rank) // 20)  # the 5 percent most central files get their history in tier 2
    cand = []
    for fi, p in enumerate(files):
        for seq, (tier, sec, text, eid) in enumerate(file_entries(ctx, p, ctx.rank.get(p, 10 ** 9) <= n_central)):
            cand.append((tier, ctx.rank.get(p, 10 ** 9), fi, seq, p, sec, text, eid))
    cand.sort(key=lambda e: e[:4])
    chosen, opened, cut, cut_ids = [], set(), {}, {}
    for e in cand:
        tier, _, fi, seq, p, sec, text, eid = e
        cost = tokens(text + "\n")
        if p not in opened:
            cost += tokens(f"\n## {p}\n\n")
        if (p, sec) not in opened:
            cost += tokens(f"### {TITLES[sec]}\n\n")
        if cost <= left:
            left -= cost
            chosen.append(e)
            opened |= {p, (p, sec)}
        else:
            cut[sec] = cut.get(sec, 0) + 1
            cut_ids.setdefault(p, {}).setdefault(sec, []).append(eid)
    body = []
    by_file = {}
    for e in chosen:
        by_file.setdefault(e[4], {}).setdefault(e[5], []).append(e)
    for p in files:
        if p not in by_file:
            continue
        body += [f"## {p}", ""]
        for sec in SECTIONS:
            rows = sorted(by_file[p].get(sec, []), key=lambda e: e[3])
            if rows:
                body += [f"### {TITLES[sec]}", ""] + [e[6] for e in rows] + [""]
    tail = ["## Cut", ""]
    if cut:
        tail += ["Entries left out to fit the pack size, per section: " + ", ".join(f"{k} {v}" for k, v in sorted(cut.items()))
                 + ". Each is listed by id; fetch it from the data named after its section.", ""]
        for p in files:
            for sec in SECTIONS:
                ids = cut_ids.get(p, {}).get(sec)
                if ids:
                    tail.append(f"- {p}, {sec} ({CUT_SOURCES[sec]}): " + "; ".join(str(x) for x in ids))
        tail.append("")
    else:
        tail += ["Nothing was cut.", ""]
    text = head_text + "\n" + "\n".join(body) + "\n".join(tail)
    return text, tokens(text), dict(sorted(cut.items()))


def file_tokens(ctx, path):
    """The tokens one file takes in a pack with nothing cut: its line in the file list, its heading, its section
    headings and every entry."""
    n_central = max(1, len(ctx.rank) // 20)
    es = file_entries(ctx, path, ctx.rank.get(path, 10 ** 9) <= n_central)
    i = ctx.inv.get(path, {})
    n = tokens(f"- {path} ({i.get('language')}, {i.get('lines')} lines, {i.get('class')}, centrality rank "
               f"{ctx.rank.get(path)}, sha256 {'0' * 16}) {i.get('leading_comment') or ''}\n") + tokens(f"\n## {path}\n\n")
    n += sum(tokens(f"### {TITLES[s]}\n\n") for s in {e[1] for e in es})
    return n + sum(tokens(e[2] + "\n") for e in es)


def batches_by_group(ctx, paths, batch_files, budget=None, base=0):
    """Files grouped by leaf concept in tree order (by module without knowledge). Groups are joined while the
    batch fits the token budget (base: the pack's own head, style card included) and has at most batch_files
    files; a group that does not fit one pack is split by tokens. Only a file larger than a pack alone is cut.
    Batches in order of their most central file."""
    groups = []
    if ctx.content is not None:
        def walk(pid):
            for cid in ctx.kids.get(pid, []):
                if not ctx.kids.get(cid):
                    yield cid
                yield from walk(cid)
        placed = set()
        for cid in walk(None):
            fs = [m for m in ctx.cons[cid].get("members") or [] if m in paths and m not in placed]
            placed |= set(fs)
            if fs:
                groups.append((cid, ctx.order(fs)))
        rest = [p for p in paths if p not in placed]
        if rest:
            groups.append(("(not placed)", ctx.order(rest)))
    else:
        mods = {}
        for p in paths:
            mods.setdefault(ctx.inv.get(p, {}).get("module") or "(none)", []).append(p)
        groups = [(m, ctx.order(fs)) for m, fs in sorted(mods.items())]
    out = split_by_tokens(ctx, groups, batch_files, budget, base)
    out.sort(key=lambda b: (min(ctx.rank.get(p, 10 ** 9) for p in b[1]), b[1]))
    return out


def split_by_tokens(ctx, groups, batch_files, budget=None, base=0):
    """[(group ids, files)]: groups in order, joined while the files fit the pack with nothing cut (budget less
    base) and number at most batch_files; a group that does not fit one pack is split in its own order."""
    cap = (budget - base) if budget else None
    size = {p: file_tokens(ctx, p) for _, fs in groups for p in fs} if cap else {}

    def fits(fs):
        return len(fs) <= batch_files and (cap is None or sum(size[p] for p in fs) <= cap)
    out, cur, cur_g = [], [], []
    for gid, fs in groups:
        if fits(cur + fs):
            cur, cur_g = cur + fs, cur_g + [gid]
            continue
        if cur:
            out.append((cur_g, cur))
            cur, cur_g = [], []
        if fits(fs):
            cur, cur_g = fs, [gid]
            continue
        part = []
        for p in fs:  # a group larger than a pack: split by tokens, in centrality order
            if part and not fits(part + [p]):
                out.append(([gid], part))
                part = []
            part.append(p)
        cur, cur_g = part, [gid]
    if cur:
        out.append((cur_g, cur))
    return out


def run(package, knowledge=None, style=None, pack_tokens=15000, files=None, pilot=False, batch_files=BATCH_FILES,
        log=print):
    package = os.path.abspath(package)
    if not pilot and not knowledge:
        raise SystemExit("lantern packs: give --knowledge (phase 2), or --pilot with --files (step 9)")
    if pilot and not files:
        raise SystemExit("lantern packs: --pilot needs --files")
    ctx = Context(package, knowledge)
    style_text = None
    if style:
        with open(style, encoding="utf-8") as f:
            style_text = f.read()
    if pilot:
        missing = [p for p in files if p not in ctx.inv]
        if missing:
            raise SystemExit(f"lantern packs: not indexed: {', '.join(missing)}")
        base = tokens(render_head(ctx, "batch-000", [], pack_tokens, style_text)) + CUT_RESERVE
        plan = split_by_tokens(ctx, [("pilot", list(files))], batch_files, pack_tokens, base)
        sub = f"pilot-{pack_tokens}"
    else:
        base = tokens(render_head(ctx, "batch-000", [], pack_tokens, style_text)) + CUT_RESERVE
        plan = batches_by_group(ctx, sorted(ctx.inv), batch_files, pack_tokens, base)
        sub = "batches"
    d = os.path.join(package, "packs", sub)
    if os.path.isdir(d):
        import shutil

        shutil.rmtree(d)
    rows = []
    for i, (groups, fs) in enumerate(plan, 1):
        name = f"batch-{i:03d}"
        text, n, cut = render_pack(ctx, name, fs, pack_tokens, style_text)
        rel = f"packs/{sub}/{name}.md"
        write_text(os.path.join(package, rel), text)
        rows.append({"batch": name, "pack": rel, "groups": groups, "files": fs, "tokens": n, "cut": cut})
    index_path = os.path.join(package, "packs", "index.json")
    index = _load(package, "packs/index.json") or {}
    index[sub] = {"pack_tokens": pack_tokens, "style": os.path.abspath(style) if style else None,
                  "style_sha256": sha256_file(style) if style else None,
                  "knowledge": os.path.abspath(knowledge) if knowledge else None,
                  "knowledge_sha256": knowledge_hash(knowledge), "batches": rows}
    write_json(index_path, index)
    if not pilot:
        from lantern.prepare import digest2

        digest2.write(ctx, rows, package, log)
    _manifest(package, ctx, index)
    tok = [r["tokens"] for r in rows]
    log(f"packs: {len(rows)} packs in packs/{sub}, {sum(len(r['files']) for r in rows)} files, tokens "
        f"min {min(tok)} max {max(tok)} (size {pack_tokens}); {sum(1 for r in rows if r['cut'])} packs cut")
    ctx.ix.db.close()
    return index[sub]


def _manifest(package, ctx, index):
    m = ctx.manifest
    outs = tree_hashes(package, "packs")
    m.setdefault("parts", {})["packs"] = {
        "what": "context packs per batch (lantern packs), index.json with each run's settings, and with --knowledge "
                "the digests for steps 10 to 16 in packs/digest/",
        "steps": [9, 10, 11, 14, 15, 16],
        "inputs": {"index": ctx.ix.fingerprint(),
                   "runs": {k: {x: v[x] for x in ("pack_tokens", "style_sha256", "knowledge_sha256")}
                            for k, v in sorted(index.items())}},
        "outputs": outs, "hash": sha256_json(outs)}
    m.get("later", {}).pop("packs", None)
    m.setdefault("packs_written", {})
    m["packs_written"] = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    with open(os.path.join(package, "MANIFEST.json"), "w", encoding="utf-8") as f:
        f.write(dumps(m))
