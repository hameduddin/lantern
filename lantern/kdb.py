"""'lantern build-db': the knowledge database.

index database (lantern index) + knowledge files (docs/lantern) + math notes (docs/math)
-> one SQLite file that 'lantern build' renders from and that can be queried for staleness,
coverage, review state and text (FTS5). See lantern/knowledge_schema.sql for the tables.
"""

import datetime
import hashlib
import json
import os
import re
import shutil
import sqlite3
from collections import defaultdict

from lantern import knowledge as K
from lantern import readability as R
from lantern.config import resolve_config

SCHEMA = os.path.join(os.path.dirname(__file__), "knowledge_schema.sql")
FUNCTION_KINDS = ("function", "method", "constructor", "destructor")


def sha256_text(s):
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _j(v):
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"))


def _item(x):
    return _j({k: v for k, v in x.items() if k != K.PROV})


def _now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def line_hashes(lines, a, b):
    """The hashes a knowledge item may hold for lines a..b: joined with newlines, with or without a
    final newline (the same rule in the build, check and reanchor)."""
    block = "\n".join(lines[a - 1:b])
    return sha256_text(block), sha256_text(block + "\n")


def _keep_one_commit(db, commit):
    q = "SELECT id FROM commits " + ("WHERE hash LIKE ? " if commit else "") + "ORDER BY id DESC LIMIT 1"
    row = db.execute(q, (commit + "%",) if commit else ()).fetchone()
    if row is None:
        raise SystemExit("the index holds no indexed commit" + (f" matching {commit}" if commit else ""))
    db.execute("DELETE FROM commits WHERE id != ?", (row[0],))
    return row[0]


def build_db(index_path, knowledge_dir, out_path, math_dir=None, pdf=None, commit=None, log=print, config=None,
             reviews_path=None, diff_payload=None, diff_from_db=None, diff_from_commit=None,
             diff_from_label=None, diff_to_label=None, diff_repo=None, diff_skip_empty=False):
    """Write the knowledge database to out_path. Returns counts per table."""
    from lantern import build as B  # the math readers and the link resolver live with the renderer

    if os.path.abspath(index_path) == os.path.abspath(out_path):
        raise SystemExit("--out must differ from --index")
    from lantern.knowledge import require_dir

    require_dir(knowledge_dir, "lantern build-db")
    tmp = out_path + ".tmp"
    if os.path.exists(tmp):
        os.remove(tmp)
    shutil.copyfile(index_path, tmp)
    db = sqlite3.connect(tmp)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    cid = _keep_one_commit(db, commit)
    db.execute("ALTER TABLE facts RENAME TO plugin_facts")
    with open(SCHEMA, encoding="utf-8") as f:
        db.executescript(f.read())

    content = K.load(knowledge_dir)
    root = db.execute("SELECT p.root FROM commits c JOIN projects p ON p.id=c.project_id WHERE c.id=?",
                      (cid,)).fetchone()[0]
    cfg = resolve_config(config, repo=root, knowledge=knowledge_dir)
    R.configure(cfg)  # [conventions] and [math]
    files = {r["path"]: r for r in db.execute("SELECT id, path, sha256, text FROM files WHERE commit_id=?", (cid,))}
    lines_of = {p: r["text"].split("\n") for p, r in files.items()}
    meta = {"format": str(K.FORMAT), "built_at": _now(), "knowledge_dir": os.path.abspath(knowledge_dir),
            "index": os.path.abspath(index_path), "math_dir": os.path.abspath(math_dir) if math_dir else "",
            "commit_id": str(cid)}

    # ---- provenance
    prov_rows = []
    for kind, target, item in K.items(content):
        p = item.get(K.PROV) or {}
        g = p.get("generated_by") or {}
        r = p.get("reviewed") or {}
        extra = {k: v for k, v in p.items() if k not in ("generated_by", "inputs", "reviewed")}
        prov_rows.append((target, kind, g.get("model"), g.get("prompt"), g.get("version"), g.get("date"),
                          _j(p.get("inputs") or {}), r.get("by"), r.get("date"), _j(extra) if extra else None))
    db.executemany("INSERT INTO provenance VALUES (?,?,?,?,?,?,?,?,?,?)", prov_rows)

    # ---- project, concepts, flows, layers
    proj = content.get("project") or {}
    db.execute("INSERT INTO project_note VALUES ('top',?,?,?)", (proj.get("title"), proj.get("plain"), _item(proj)))
    meta["settings"] = _j(content.get("settings") or {})
    from lantern.prepare.util import settings as prepare_settings

    ps = prepare_settings(cfg)
    meta["test_settings"] = _j({"tests": ps["tests"], "test_macros": ps["test_macros"]})  # test cases on the page
    for i, c in enumerate(content.get("concepts") or []):
        db.execute("INSERT INTO concepts VALUES (?,?,?,?,?,?,?,?,?,?)",
                   ("concept:" + str(c.get("id")), c.get("id"), i, c.get("parent"), c.get("title"), c.get("plain"),
                    c.get("analogy"), c.get("order"), _j(c.get("math") or []), _item(c)))
        db.executemany("INSERT INTO concept_members VALUES (?,?,?)",
                       [(c.get("id"), m, j) for j, m in enumerate(c.get("members") or [])])
    for i, f in enumerate(content.get("flows") or []):
        db.execute("INSERT INTO flows VALUES (?,?,?,?,?,?)",
                   (f"flow:{f.get('from')}>{f.get('to')}", i, f.get("from"), f.get("to"), f.get("label"), _item(f)))
    meta["has_layers"] = "1" if "layers" in content else "0"
    for i, l in enumerate(content.get("layers") or []):
        db.execute("INSERT INTO layers VALUES (?,?,?,?,?,?,?,?,?,?)",
                   ("layer:" + str(l.get("id")), l.get("id"), i, l.get("title"), l.get("plain"), l.get("analogy"),
                    l.get("order"), 1 if l.get("side") else 0, _j(l.get("external") or {}), _item(l)))
        db.executemany("INSERT INTO layer_members VALUES (?,?,?)",
                       [(l.get("id"), m, j) for j, m in enumerate(l.get("members") or [])])

    # ---- members that are not indexed: their text, read now from the working copy
    members = {m for c in content.get("concepts") or [] for m in c.get("members") or []}
    members |= {m for l in content.get("layers") or [] for m in l.get("members") or []}
    extra = {}
    for p in sorted(members - set(files)):
        try:
            with open(os.path.join(root, p), encoding="utf-8", errors="replace", newline="") as fh:
                extra[p] = fh.read()
        except OSError:
            extra[p] = None
        db.execute("INSERT INTO extra_files VALUES (?,?,?)",
                   (p, sha256_text(extra[p]) if extra[p] is not None else None, extra[p]))

    # ---- file notes
    for path, e in (content.get("files") or {}).items():
        if path in files:
            cur = files[path]["sha256"]
        elif extra.get(path) is not None:
            cur = sha256_text(extra[path])
        else:
            cur = None
        stale = 1 if e.get("sha256") and cur and e["sha256"] != cur else 0
        db.execute("INSERT INTO file_notes VALUES (?,?,?,?,?,?,?,?)",
                   ("file:" + path, path, e.get("plain"), _j(e.get("math") or []), e.get("sha256"), cur, stale, _item(e)))

    # ---- symbol notes: matched to indexed symbols as the renderer does (name@path, or name and file)
    syms = db.execute("SELECT s.id, s.qualified_name, s.start_line, s.end_line, s.code_hash, f.path "
                      "FROM symbols s JOIN files f ON f.id=s.file_id WHERE s.commit_id=?", (cid,)).fetchall()
    by_q = defaultdict(list)
    for s in syms:
        by_q[s["qualified_name"]].append(s)
    cache = {}

    def case_rows():
        if "rows" not in cache:
            from lantern.citations import index_case_rows
            from lantern.prepare.util import IndexView

            ixv = IndexView(index_path)
            cache["rows"] = index_case_rows(ixv, cfg)
            ixv.db.close()
        return cache["rows"]
    from lantern.citations import case_of_key

    for key, e in (content.get("symbols") or {}).items():
        q, _, at = key.partition("@")
        cands = by_q.get(q, [])
        if at:
            cands = [s for s in cands if s["path"] == at]
        elif e.get("file") and any(s["path"] == e["file"] for s in cands):
            cands = [s for s in cands if s["path"] == e["file"]]
        hashes = set()
        for s in cands:
            if s["code_hash"]:
                hashes.add(s["code_hash"])
            if s["start_line"] and s["end_line"]:
                hashes |= set(line_hashes(lines_of[s["path"]], s["start_line"], s["end_line"]))
        if not cands and e.get("sha256"):  # a test case's note: its lines as tests/cases.jsonl gives them
            c = case_of_key(key, e, case_rows())
            if c:
                cl = lines_of.get(c["path"])
                hashes = set(line_hashes(cl, c["line"], c["end_line"])) if cl else set()
                stale = 1 if hashes and e["sha256"] not in hashes else 0
                path = c["path"]
                db.execute("INSERT INTO symbol_notes VALUES (?,?,?,?,?,?,?,?,?,?)",
                           (K.symbol_target(key, path), key, q, path, None, e.get("plain"),
                            _j(e.get("math") or []), e.get("sha256"), stale, _item(e)))
                continue
        stale = 1 if e.get("sha256") and cands and e["sha256"] not in hashes else 0
        path = at or e.get("file") or (cands[0]["path"] if cands else None)
        db.execute("INSERT INTO symbol_notes VALUES (?,?,?,?,?,?,?,?,?,?)",
                   (K.symbol_target(key, path), key, q, path, cands[0]["id"] if cands else None, e.get("plain"),
                    _j(e.get("math") or []), e.get("sha256"), stale, _item(e)))

    # ---- regions
    rows = []
    for path, regs in (content.get("regions") or {}).items():
        text = files[path]["text"] if path in files else extra.get(path)
        lines = (text or "").split("\n")
        for i, r in enumerate(regs):
            try:
                a, b = int(r["lines"][0]), int(r["lines"][1])
            except (KeyError, TypeError, ValueError, IndexError):
                a = b = None
            cur = line_hashes(lines, a, b)[0] if a and b and 1 <= a <= b <= len(lines) else None
            ok = cur is not None and r.get("sha256") in line_hashes(lines, a, b)
            stale = 0 if ok or not r.get("sha256") else 1
            rows.append((f"region:{path}:{a}-{b}", path, i, a, b, r.get("kind"), r.get("title"), r.get("plain"),
                         _j(r.get("math") or []), r.get("parent"), r.get("sha256"), cur, stale, _item(r)))
    db.executemany("INSERT INTO regions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)

    # ---- math
    known_math_labels = set()
    eq_math_labels = set()
    if math_dir:
        tex = B.read_tex(math_dir)
        aux = {}
        for root, dirs, fnames in os.walk(math_dir):
            dirs[:] = sorted(d for d in dirs if not d.startswith("."))
            for n in sorted(fnames):
                if n.endswith(".aux"):
                    for lab, val in B.read_aux(os.path.join(root, n)).items():
                        if B._valid_label(lab):
                            aux[lab] = val
        # Backfill any valid .aux-only labels not found directly in .tex
        for lab, a in aux.items():
            if lab not in tex and B._valid_label(lab):
                tex[lab] = {"kind": "section", "title": a.get("number") or lab, "tex": ""}
        known_math_labels = set(tex) | set(aux)
        eq_math_labels = {lab for lab, t in tex.items() if t.get("kind") == "equation"}
        db.executemany("INSERT INTO math_labels VALUES (?,?,?,?,?,?,?)",
                       [(lab, t["kind"], t.get("env"), t.get("body"), t.get("title"), t.get("section"), t.get("tex"))
                        for lab, t in tex.items()])
        db.executemany("INSERT INTO math_aux VALUES (?,?,?,?)",
                       [(lab, a["number"], a["page"], a["dest"]) for lab, a in aux.items()])
        anchors = B.read_anchors(os.path.join(math_dir, R.MATH["anchors_file"]))
        db.executemany("INSERT INTO math_anchors VALUES (?,?,?,?,?)",
                       [(i, a["label"], _j(a["symbols"]), a["file"], a["note"]) for i, a in enumerate(anchors)])
        macros_txt = B.read_tex_macros(math_dir, R.MATH["macros_file"])
        if macros_txt:
            meta["math_macros"] = macros_txt
        if pdf is None and R.MATH.get("pdf"):  # [math] pdf: the notes PDF, relative to the math directory
            cand = os.path.join(math_dir, R.MATH["pdf"])
            pdf = cand if os.path.exists(cand) else None
        elif pdf is None and os.path.isdir(math_dir):
            pdfs = sorted(n for n in os.listdir(math_dir) if n.lower().endswith(".pdf"))
            if len(pdfs) == 1:
                pdf = os.path.join(math_dir, pdfs[0])
    meta["pdf_url"] = "file://" + os.path.abspath(pdf) if pdf and os.path.exists(pdf) else ""
    tags = []
    code_tag = R.MATH["code_tag"]
    if code_tag:
        tag_re = B.code_tag_re(code_tag)
        for path, text in [(p, r["text"]) for p, r in files.items()] + list(extra.items()):
            for n, line in enumerate((text or "").split("\n"), 1):
                for lab in tag_re.findall(line):
                    tags.append((lab, path, n))
    elif known_math_labels:
        # Auto-discover [<TAG> <label>] references matching structured parsed LaTeX labels,
        # excluding common prose comment markers (NOTE, TODO, FIXME, etc.) to avoid collisions.
        any_tag_re = re.compile(r"\[([A-Za-z][A-Za-z0-9_]{0,11}) ([A-Za-z0-9_.:\-]+)\]")
        ignore_words = {"NOTE", "TODO", "FIXME", "WARN", "WARNING", "HACK", "XXX", "BUG", "INFO"}
        by_word = defaultdict(list)
        eq_hits = defaultdict(int)
        for path, text in [(p, r["text"]) for p, r in files.items()] + list(extra.items()):
            for n, line in enumerate((text or "").split("\n"), 1):
                for word, lab in any_tag_re.findall(line):
                    if word.upper() in ignore_words:
                        continue
                    if lab in known_math_labels and re.search(r"[:._\-]", lab):
                        by_word[word].append((lab, path, n))
                        if lab in eq_math_labels:
                            eq_hits[word] += 1
        if by_word:
            # Prefer tag with most equation hits, then total matched labels, deterministic tie-break
            code_tag = max(by_word, key=lambda w: (eq_hits[w], len(by_word[w]), w))
            tags = by_word[code_tag]
    meta["code_tag"] = code_tag  # the page links the same comments
    db.executemany("INSERT INTO im_tags VALUES (?,?,?)", tags)

    # ---- facts: from the knowledge files and from the index plugin
    frows = [(x["target"], x["kind"], _j(x.get("payload")), x.get("source") or "knowledge", x.get("produced_at"),
              x.get("input_sha256")) for x in content.get("facts") or []
             if isinstance(x, dict) and x.get("target") and x.get("kind")]
    for r in db.execute("SELECT f.kind, f.value, f.source, f.line, s.qualified_name, sf.path AS spath, ff.path AS fpath "
                        "FROM plugin_facts f LEFT JOIN symbols s ON s.id=f.symbol_id LEFT JOIN files sf ON sf.id=s.file_id "
                        "LEFT JOIN files ff ON ff.id=f.file_id WHERE f.commit_id=?", (cid,)).fetchall():
        if r["qualified_name"]:
            target = f"symbol:{r['qualified_name']}@{r['spath']}"
        elif r["fpath"]:
            target = f"file:{r['fpath']}" + (f":{r['line']}" if r["line"] else "")
        else:
            target = "top"
        frows.append((target, r["kind"], r["value"], r["source"] or "plugin", None, None))
    db.executemany("INSERT INTO facts (target, kind, payload, source, produced_at, input_sha256) VALUES (?,?,?,?,?,?)",
                   frows)

    # ---- data for readability: math symbols of code identifiers, glossary and its matches, boilerplate
    _, unmatched = R.write_readability(db, cid, files, content, knowledge_dir, math_dir, log=log)
    if unmatched:
        log(f"codemap: {len(unmatched)} identifiers do not occur in their file (view symbol_math_unmatched)")

    # ---- repository documentation files (README, docs/*.md, etc.)
    _collect_project_docs(db, root)

    # ---- optional carried-over review notes (from prior DB or JSON export)
    if reviews_path:
        from lantern import reviews as REV

        csha = db.execute("SELECT hash FROM commits WHERE id=?", (cid,)).fetchone()[0]
        REV.merge_reviews(db, REV.load_reviews_source(reviews_path), default_commit=csha)

    db.executemany("INSERT INTO knowledge_meta VALUES (?,?)", sorted(meta.items()))
    db.commit()

    # ---- links: resolve the references with the renderer's own resolver, on the page data
    data = B.page_data(tmp, dot=False, render_math=False, log=lambda m: None)
    _links(db, data, content, root, cfg, index_path)
    _compute_statistics(db, cid, data)
    _write_tours(db, knowledge_dir, data, log=log)
    _search(db, cid)
    db.commit()

    # ---- optional commit diff (written AFTER internal page_data so we never double-parse diff JSON,
    #      and computed against `tmp` so new layers, staleness, and carried-over reviews are reflected)
    final_diff = diff_payload
    if final_diff is None and diff_from_db and os.path.isfile(diff_from_db):
        from lantern.diff import DiffError, compute_diff

        try:
            computed = compute_diff(
                diff_from_db,
                tmp,
                from_commit=diff_from_commit,
                from_label=diff_from_label,
                to_label=diff_to_label,
                kdb_path=tmp,
                old_kdb_path=diff_from_db,
                repo=diff_repo,
            )
            s = computed.get("summary") or {}
            has_changes = any(
                s.get(k, 0) > 0
                for k in (
                    "files_added", "files_removed", "files_modified", "files_renamed",
                    "symbols_added", "symbols_removed", "symbols_modified", "symbols_moved",
                    "edges_added", "edges_removed",
                )
            )
            same_commit = (computed.get("from", {}).get("hash") or "") == (computed.get("to", {}).get("hash") or "")
            if not diff_skip_empty or has_changes or not same_commit:
                final_diff = computed
        except (DiffError, sqlite3.Error) as e:
            log(f"warning: skipping commit diff ({e})")

    if final_diff is not None:
        cf = final_diff.get("from") or {}
        ct = final_diff.get("to") or {}
        db.execute(
            "INSERT OR REPLACE INTO commit_diffs (id, from_hash, to_hash, from_label, to_label, computed_at, payload) "
            "VALUES ('latest', ?, ?, ?, ?, ?, ?)",
            (
                cf.get("hash") or "",
                ct.get("hash") or "",
                cf.get("label") or "",
                ct.get("label") or "",
                final_diff.get("computed_at") or _now(),
                _j(final_diff),
            ),
        )
        db.commit()

    db.execute("VACUUM")
    db.close()
    os.replace(tmp, out_path)
    db = sqlite3.connect(out_path)
    counts = {t: db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in (
        "files", "symbols", "concepts", "flows", "layers", "file_notes", "symbol_notes", "regions", "statements",
        "links", "math_labels", "im_tags", "provenance", "facts", "search", "stale_items", "unreviewed_items",
        "functions_without_regions", "unresolved_links", "symbol_math", "glossary", "glossary_matches", "boilerplate",
        "folders", "mentions", "project_docs", "review_notes")}
    db.close()
    log(f"wrote {out_path}: " + ", ".join(f"{k} {v}" for k, v in counts.items()))
    return counts


def _stable(ref, data):
    """A resolved citation as a stable target id (symbol:q@path, concept:id, file:path, doc:path#anchor, ...)."""
    k, t = ref.kind, ref.target
    if k in ("symbol", "calls", "called-by"):
        s = data["symbols"].get(t[0]) if t else None
        return f"symbol:{s['q']}@{data['files'][s['f']]['path']}" if s else None
    if k == "lines":
        return f"lines:{t[0]}:{t[1]}-{t[2]}"
    if k == "case":
        return f"case:{t[0]}@{t[1]}"
    if k == "doc":
        return f"doc:{t[0]}" + (f"#{t[1]}" if t[1] else "")
    return {"label": "eq:"}.get(k, k + ":") + str(t)


def _links(db, data, content, root=None, cfg=None, index_path=None):
    from lantern import build as B
    from lantern.citations import repo_sources

    class C:
        concepts = data["concepts"]
        layers = data["layers"]
    docs, records, commits = repo_sources(root, cfg) if cfg is not None else (None, None, None)
    cases = []
    if index_path and cfg is not None:
        from lantern.citations import index_cases
        from lantern.prepare.util import IndexView

        ix = IndexView(index_path)
        cases = index_cases(ix, cfg)
        ix.db.close()
    res = B.citation_resolver(C, data["symbols"], data["files"], data["math"], cases, docs, records, commits)
    texts = [("top", (content.get("project") or {}).get("plain", ""))]
    for c in content.get("concepts") or []:
        texts.append(("concept:" + str(c.get("id")), (c.get("plain") or "") + " " + (c.get("analogy") or "")))
    for f in content.get("flows") or []:
        texts.append((f"flow:{f.get('from')}>{f.get('to')}", f.get("label") or ""))
    for l in content.get("layers") or []:
        texts.append(("layer:" + str(l.get("id")), (l.get("plain") or "") + " " + (l.get("analogy") or "")))
    for p, e in (content.get("files") or {}).items():
        texts.append(("file:" + p, e.get("plain") or ""))
    for k, e in (content.get("symbols") or {}).items():
        texts.append((K.symbol_target(k, K.symbol_file(k, e)), e.get("plain") or ""))
    for p, regs in (content.get("regions") or {}).items():
        for r in regs:
            if isinstance(r, dict) and r.get("lines"):
                texts.append((K.region_target(p, r), (r.get("title") or "") + " " + (r.get("plain") or "")))
    rows, seen = [], set()
    for src, t in texts:
        for m in B.REF.finditer(t or ""):
            name = (m.group(1) or m.group(2)).split("|")[0]
            kind = "ref" if m.group(1) else "auto"
            ref = res.resolve(name)
            if kind == "auto" and (not ref.ok or ref.kind in ("doc", "record", "commit")):
                continue
            row = (src, name, _stable(ref, data) if ref.ok else None, kind)
            if row not in seen:
                seen.add(row)
                rows.append(row)
    db.executemany("INSERT INTO links VALUES (?,?,?,?)", rows)


def _search(db, cid):
    ins = "INSERT INTO search (target, kind, title, body) "
    db.execute(ins + "SELECT 'top', 'project', title, plain FROM project_note")
    db.execute(ins + "SELECT target, 'concept', title, coalesce(plain,'') || ' ' || coalesce(analogy,'') FROM concepts")
    db.execute(ins + "SELECT target, 'flow', src || ' > ' || dst, label FROM flows")
    db.execute(ins + "SELECT target, 'layer', title, coalesce(plain,'') || ' ' || coalesce(analogy,'') FROM layers")
    db.execute(ins + "SELECT target, 'file_note', path, plain FROM file_notes")
    db.execute(ins + "SELECT target, 'symbol_note', key, plain FROM symbol_notes")
    db.execute(ins + "SELECT target, 'region', title, plain FROM regions")
    db.execute(ins + "SELECT 'eq:' || label, 'math', coalesce(title, section, label), coalesce(body, '') FROM math_labels")
    db.execute(ins + "SELECT 'file:' || path, 'code', path, text FROM files WHERE commit_id=?", (cid,))
    db.execute(ins + "SELECT 'file:' || path, 'text', path, coalesce(text, '') FROM extra_files")
    db.execute(ins + "SELECT 'doc:' || path, 'doc', title, text FROM project_docs")
    db.execute(ins + "SELECT 'symbol:' || s.qualified_name || '@' || f.path, 'symbol', s.qualified_name, "
               "coalesce(s.signature, '') || ' ' || coalesce(s.documentation, '') FROM symbols s "
               "JOIN files f ON f.id=s.file_id WHERE s.commit_id=? AND s.kind != 'namespace'", (cid,))


_DOC_SKIP_DIRS = {
    ".git", ".hg", ".svn", ".venv", "venv", "node_modules", "target", "build", "dist",
    "__pycache__", ".lantern", ".lantern-work", ".lantern-cache", ".mypy_cache", ".pytest_cache", ".ruff_cache",
}
_DOC_ROOT_PREFIXES = (
    "readme", "changelog", "changes", "history", "contributing", "architecture",
    "design", "guide", "faq", "security", "overview", "manual", "install", "usage", "license",
)
_DOC_EXTS = {".md", ".markdown", ".rst", ".txt", ".adoc"}


_MD_BADGE_RE = re.compile(
    r"\[!\[[^\]]*\]\([^)]*\)\]\([^)]*\)"
    r"|\[!\[[^\]]*\]\[[^\]]*\]\]\[[^\]]*\]"
    r"|\[!\[[^\]]*\]\([^)]*\)\]\[[^\]]*\]"
    r"|\[!\[[^\]]*\]\[[^\]]*\]\]\([^)]*\)"
    r"|!\[[^\]]*\]\([^)]*\)"
    r"|!\[[^\]]*\]\[[^\]]*\]"
)
_MD_LINK_RE = re.compile(r"\[([^\]]+)\](?:\([^)]*\)|\[[^\]]*\])")
_MD_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MD_RULE_RE = re.compile(r"^[-=*_~#\s]+$")
_MD_LINK_REF_RE = re.compile(r"^\[[^\]]+\]:")
_MD_SETEXT_H1_RE = re.compile(r"^={3,}[ \t]*$")
_MD_ATX_H1_RE = re.compile(r"^#[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*$")


def _clean_doc_heading(raw):
    """Strip inline badges/images and HTML tags from a candidate H1 heading; return '' if not genuine prose."""
    s = raw.strip()
    if not s or _MD_RULE_RE.match(s) or _MD_LINK_REF_RE.match(s):
        return ""
    cleaned = _MD_BADGE_RE.sub("", s)
    cleaned = _MD_HTML_TAG_RE.sub("", cleaned).strip()
    if not cleaned or _MD_RULE_RE.match(cleaned):
        return ""
    # Reject badge/link-only lines (e.g. `[CHANGELOG](CHANGELOG.md)` or `[Docs](...) | [FAQ](...)`)
    without_links = _MD_LINK_RE.sub("", cleaned)
    if not any(ch.isalnum() for ch in without_links):
        return ""
    cleaned = _MD_LINK_RE.sub(r"\1", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned or not any(ch.isalnum() for ch in cleaned):
        return ""
    return cleaned[:140]


def _doc_title(rel_path, text):
    all_lines = text.splitlines()
    start = 0
    # Skip leading YAML frontmatter (`---` ... `---` / `...`)
    if all_lines and all_lines[0].strip() == "---":
        for j in range(1, min(len(all_lines), 60)):
            if all_lines[j].strip() in ("---", "..."):
                start = j + 1
                break
    lines = all_lines[start:start + 40]
    in_fence = None
    in_html_cmt = False
    for i, line in enumerate(lines):
        s = line.strip()
        if in_html_cmt:
            if "-->" in s:
                in_html_cmt = False
            continue
        if s.startswith("<!--"):
            if "-->" not in s[4:]:
                in_html_cmt = True
            continue
        if in_fence:
            if s.startswith(in_fence):
                in_fence = None
            continue
        if s.startswith(("```", "~~~")):
            in_fence = s[:3]
            continue
        if not s:
            continue
        # ATX H1 only: `# Title` (never `##` / `###`)
        m_atx = _MD_ATX_H1_RE.match(s)
        if m_atx:
            title = _clean_doc_heading(m_atx.group(1))
            if title:
                return title
            continue
        # Setext H1 only: `Title\n===` where `Title` is genuine prose (never `---` H2 / horizontal rule)
        if (
            i + 1 < len(lines)
            and _MD_SETEXT_H1_RE.match(lines[i + 1].strip())
            and not s.startswith(("#", ">", "|", "<", "![", "[!["))
            and not re.match(r"^(?:[-*+]\s|\d+\.\s)", s)
        ):
            title = _clean_doc_heading(s)
            if title:
                return title
    stem = os.path.splitext(os.path.basename(rel_path))[0]
    return stem or os.path.basename(rel_path)


def _doc_kind(rel_path):
    ext = os.path.splitext(rel_path)[1].lower()
    if ext in (".md", ".markdown"):
        return "markdown"
    if ext == ".rst":
        return "rst"
    return "text"


def _collect_project_docs(db, root, max_files=60, max_bytes=512 * 1024):
    """Collect existing repository documentation files (README, docs/*.md, etc.) into project_docs."""
    if not root or not os.path.isdir(root):
        return
    found = []
    # Top-level standard doc files
    try:
        entries = sorted(os.listdir(root))
    except OSError:
        return
    for name in entries:
        full = os.path.join(root, name)
        if not os.path.isfile(full) or os.path.islink(full):
            continue
        low = name.lower()
        stem, ext = os.path.splitext(low)
        if (ext in _DOC_EXTS or (not ext and stem in _DOC_ROOT_PREFIXES)) and (
            stem.startswith(_DOC_ROOT_PREFIXES) or ext in (".md", ".markdown", ".rst")
        ):
            found.append((name, full))
    # docs/ or doc/ subdirectories (excluding docs/lantern)
    for dname in ("docs", "doc", "documentation"):
        dpath = os.path.join(root, dname)
        if not os.path.isdir(dpath) or os.path.islink(dpath):
            continue
        for cur, dirs, filenames in os.walk(dpath):
            rel_dir = os.path.relpath(cur, root).replace(os.sep, "/")
            dirs[:] = sorted(
                d for d in dirs
                if d not in _DOC_SKIP_DIRS and not (rel_dir == "docs" and d == "lantern")
            )
            for fn in sorted(filenames):
                ext = os.path.splitext(fn)[1].lower()
                if ext not in _DOC_EXTS:
                    continue
                full = os.path.join(cur, fn)
                if os.path.islink(full):
                    continue
                rel = os.path.relpath(full, root).replace(os.sep, "/")
                found.append((rel, full))
    # Deduplicate and rank README first, then top-level, then docs/
    seen = set()
    rows = []
    for rel, full in found:
        if rel in seen or len(rows) >= max_files:
            continue
        seen.add(rel)
        try:
            st = os.stat(full)
            if st.st_size <= 0 or st.st_size > max_bytes:
                continue
            with open(full, "rb") as f:
                raw = f.read()
            if b"\x00" in raw:
                continue
            text = raw.decode("utf-8", "replace")
        except OSError:
            continue
        rows.append((rel, _doc_title(rel, text), _doc_kind(rel), len(raw), sha256_text(text), text))
    rows.sort(key=lambda r: (0 if os.path.basename(r[0]).lower().startswith("readme") and "/" not in r[0] else (1 if "/" not in r[0] else 2), r[0].lower()))
    db.executemany("INSERT OR REPLACE INTO project_docs VALUES (?,?,?,?,?,?)", rows)


def _compute_statistics(db, cid, data):
    """Compute deterministic project, dependency, and knowledge coverage statistics into statistics table."""
    files = data.get("files") or []
    symbols = data.get("symbols") or {}
    concepts = data.get("concepts") or {}
    layers = data.get("layers") or {}
    fdeps = data.get("fdeps") or []
    layer_breaks = data.get("layer_breaks") or []

    total_lines = 0
    total_code_lines = 0
    total_blank_lines = 0
    by_lang = defaultdict(lambda: {"files": 0, "lines": 0})
    by_layer = defaultdict(lambda: {"id": "", "title": "", "files": 0, "lines": 0})
    by_concept = defaultdict(lambda: {"id": "", "title": "", "files": 0, "lines": 0})
    file_sizes = []
    for f in files:
        txt = f.get("text") or ""
        lines = txt.splitlines() if txt else []
        nlines = len(lines) if lines else int(f.get("lines") or 0)
        nblank = sum(1 for ln in lines if not ln.strip())
        total_lines += nlines
        total_blank_lines += nblank
        total_code_lines += max(0, nlines - nblank)
        lang = f.get("lang") or "other"
        by_lang[lang]["files"] += 1
        by_lang[lang]["lines"] += nlines
        lid = f.get("layer") or "(unassigned)"
        ltitle = (layers.get(lid) or {}).get("title") or lid
        by_layer[lid]["id"] = lid
        by_layer[lid]["title"] = ltitle
        by_layer[lid]["files"] += 1
        by_layer[lid]["lines"] += nlines
        cid_key = f.get("concept") or "(unassigned)"
        ctitle = (concepts.get(cid_key) or {}).get("title") or cid_key
        by_concept[cid_key]["id"] = cid_key
        by_concept[cid_key]["title"] = ctitle
        by_concept[cid_key]["files"] += 1
        by_concept[cid_key]["lines"] += nlines
        file_sizes.append({"path": f["path"], "lines": nlines, "lang": lang})

    sym_by_kind = defaultdict(int)
    sym_defs = 0
    sym_decls = 0
    for s in symbols.values():
        k = s.get("k") or "other"
        sym_by_kind[k] += 1
        if s.get("o") or s.get("p"):
            sym_defs += 1
        else:
            sym_decls += 1

    fan_in = defaultdict(int)
    fan_out = defaultdict(int)
    edge_total = 0
    for a, b, inc, calls, other in fdeps:
        w = int(inc) + int(calls) + int(other)
        if w > 0:
            fan_out[a] += 1
            fan_in[b] += 1
            edge_total += 1

    fn_count = db.execute("SELECT COUNT(*) FROM file_notes").fetchone()[0]
    sn_count = db.execute("SELECT COUNT(*) FROM symbol_notes").fetchone()[0]
    reg_count = db.execute("SELECT COUNT(*) FROM regions").fetchone()[0]
    stale_count = db.execute("SELECT COUNT(*) FROM stale_items").fetchone()[0]
    unrev_count = db.execute("SELECT COUNT(*) FROM unreviewed_items").fetchone()[0]
    doc_count = db.execute("SELECT COUNT(*) FROM project_docs").fetchone()[0]
    eq_count = db.execute("SELECT COUNT(*) FROM math_labels").fetchone()[0]
    rel_count = db.execute("SELECT COUNT(*) FROM relationships WHERE commit_id=?", (cid,)).fetchone()[0]

    stats = {
        "summary": {
            "files": len(files),
            "lines": total_lines,
            "non_blank_lines": total_code_lines,
            "blank_lines": total_blank_lines,
            "symbols": len(symbols),
            "definitions": sym_defs,
            "declarations": sym_decls,
            "relationships": rel_count,
            "file_edges": edge_total,
            "concepts": len(concepts),
            "layers": len(layers),
            "layer_breaks": len(layer_breaks),
            "docs": doc_count,
            "equations": eq_count,
        },
        "coverage": {
            "file_notes": fn_count,
            "symbol_notes": sn_count,
            "regions": reg_count,
            "stale_items": stale_count,
            "unreviewed_items": unrev_count,
        },
        "languages": sorted(
            [{"lang": k, "files": v["files"], "lines": v["lines"]} for k, v in by_lang.items()],
            key=lambda x: (-x["lines"], -x["files"], x["lang"]),
        ),
        "layers": sorted(by_layer.values(), key=lambda x: (-x["lines"], -x["files"], x["id"])),
        "concepts": sorted(by_concept.values(), key=lambda x: (-x["lines"], -x["files"], x["id"]))[:30],
        "symbols_by_kind": sorted(
            [{"kind": k, "count": v} for k, v in sym_by_kind.items()],
            key=lambda x: (-x["count"], x["kind"]),
        ),
        "largest_files": sorted(file_sizes, key=lambda x: (-x["lines"], x["path"]))[:15],
        "top_fan_in": sorted(
            [{"path": p, "count": c} for p, c in fan_in.items()],
            key=lambda x: (-x["count"], x["path"]),
        )[:15],
        "top_fan_out": sorted(
            [{"path": p, "count": c} for p, c in fan_out.items()],
            key=lambda x: (-x["count"], x["path"]),
        )[:15],
    }
    db.executemany(
        "INSERT OR REPLACE INTO statistics VALUES (?,?)",
        [(k, _j(v)) for k, v in stats.items()],
    )


# ---------------------------------------------------------------------------------------------
# reading it back (the renderer)


def read_content(db):
    """The content dict as the renderer reads it, rebuilt from the item columns."""
    one = lambda sql: [json.loads(r[0]) for r in db.execute(sql)]
    proj = one("SELECT item FROM project_note")
    c = {"project": proj[0] if proj else {}, "concepts": one("SELECT item FROM concepts ORDER BY seq"),
         "flows": one("SELECT item FROM flows ORDER BY seq")}
    if (meta(db).get("has_layers") or "0") == "1":
        c["layers"] = one("SELECT item FROM layers ORDER BY seq")
    c["files"] = {p: json.loads(i) for p, i in db.execute("SELECT path, item FROM file_notes ORDER BY path")}
    c["symbols"] = {k: json.loads(i) for k, i in db.execute("SELECT key, item FROM symbol_notes ORDER BY path, key")}
    regs = defaultdict(list)
    for p, i in db.execute("SELECT path, item FROM regions ORDER BY path, seq"):
        regs[p].append(json.loads(i))
    c["regions"] = dict(regs)
    facts = [{"target": t, "kind": k, "payload": json.loads(p) if p else None}
             for t, k, p in db.execute("SELECT target, kind, payload FROM facts WHERE source='knowledge' ORDER BY id")]
    if facts:
        c["facts"] = facts
    return c


def meta(db):
    return {k: v for k, v in db.execute("SELECT key, value FROM knowledge_meta")}


def read_math(db):
    tex = {}
    for r in db.execute("SELECT label, kind, env, body, title, section, tex_file FROM math_labels"):
        t = {"kind": r[1], "tex": r[6]}
        if r[1] == "equation":
            t.update({"env": r[2], "body": r[3], "section": r[5]})
        else:
            t["title"] = r[4]
        tex[r[0]] = t
    aux = {r[0]: {"number": r[1], "page": r[2], "dest": r[3]} for r in db.execute("SELECT * FROM math_aux")}
    anchors = [{"label": r[0], "symbols": json.loads(r[1] or "[]"), "file": r[2], "note": r[3]}
               for r in db.execute("SELECT label, symbols, path, note FROM math_anchors ORDER BY seq")]
    m = meta(db)
    return {"tex": tex, "aux": aux, "anchors": anchors, "macros": m.get("math_macros", ""),
            "pdf_url": m.get("pdf_url", ""), "present": bool(m.get("math_dir"))}


def read_extra(db):
    return {p: t for p, t in db.execute("SELECT path, text FROM extra_files ORDER BY path")}


def read_docs(db):
    try:
        rows = db.execute("SELECT path, title, kind, size, sha256, text FROM project_docs ORDER BY rowid").fetchall()
    except sqlite3.OperationalError:
        return []
    return [
        {"path": r[0], "title": r[1], "kind": r[2], "size": r[3], "sha256": r[4], "text": r[5]}
        for r in rows
    ]


def read_statistics(db):
    try:
        rows = db.execute("SELECT key, payload FROM statistics ORDER BY key").fetchall()
    except sqlite3.OperationalError:
        return {}
    out = {}
    for k, p in rows:
        try:
            out[k] = json.loads(p)
        except ValueError:
            pass
    return out


def read_reviews(db):
    from lantern import reviews as REV

    return REV.read_reviews(db)


def _write_tours(db, knowledge_dir, data, log=print):
    """Populate `tours` from optional `<knowledge_dir>/tours.json` plus deterministic auto tours."""
    rows = []
    seen_ids = set()

    def _short_sym_name(s):
        q = str((s or {}).get("q") or "")
        return q.split("::")[-1].split(".")[-1]

    tours_file = os.path.join(knowledge_dir, "tours.json")
    if os.path.isfile(tours_file):
        try:
            with open(tours_file, encoding="utf-8") as f:
                raw = json.load(f)
            raw_list = raw.get("tours") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
            for idx, t in enumerate(raw_list or []):
                if not isinstance(t, dict) or not t.get("title") or not isinstance(t.get("steps"), list):
                    continue
                tid = str(t.get("id") or f"tour-{idx + 1}")
                steps = [s for s in t["steps"] if isinstance(s, dict) and (s.get("target") or s.get("path"))]
                if not steps or tid in seen_ids:
                    continue
                seen_ids.add(tid)
                rows.append((tid, len(rows), str(t["title"]), str(t.get("summary") or ""), str(t.get("source") or "curated"), _j(steps)))
        except (OSError, ValueError) as e:
            log(f"warning: could not read {tours_file}: {e}")

    # Auto tour 1: Architecture walkthrough across top concepts or layers
    concepts = data.get("concepts") or {}
    roots = data.get("roots") or []
    files_by_path = {f["path"]: f for f in (data.get("files") or [])}
    arch_steps = []
    if len(roots) >= 2:
        for cid in roots[:6]:
            c = concepts.get(cid)
            if not c:
                continue
            first_file = next((m for m in (c.get("members") or []) if m in files_by_path), None)
            arch_steps.append({
                "target": f"#c/{cid}",
                "path": first_file or "",
                "title": c.get("title") or cid,
                "caption": (c.get("plain") or f"Concept group {c.get('title') or cid}.")[:280],
            })
    elif len(data.get("layer_order") or []) >= 2:
        layers = data.get("layers") or {}
        for lid in (data.get("layer_order") or [])[:6]:
            ly = layers.get(lid)
            if not ly or ly.get("side") or ly.get("external"):
                continue
            first_file = next((m for m in (ly.get("members") or []) if m in files_by_path), None)
            arch_steps.append({
                "target": f"#l/{lid}",
                "path": first_file or "",
                "title": ly.get("title") or lid,
                "caption": (ly.get("plain") or f"Architectural layer {ly.get('title') or lid}.")[:280],
            })
    if len(arch_steps) >= 2 and "auto-architecture" not in seen_ids:
        seen_ids.add("auto-architecture")
        rows.append((
            "auto-architecture",
            len(rows),
            "Architecture walkthrough",
            "Top-down overview of the main modules and layers in this codebase.",
            "auto",
            _j(arch_steps),
        ))

    # Auto tour 2: Call-chain walkthrough from the strongest entry flow (with root-function fallback)
    syms = data.get("symbols") or {}
    files_list = data.get("files") or []
    roots_fn = [
        (sid, s) for sid, s in syms.items()
        if s.get("d") and s.get("k") in FUNCTION_KINDS and not (s.get("cr") or []) and (s.get("ce") or [])
    ]
    roots_fn.sort(
        key=lambda item: (
            0 if _short_sym_name(item[1]).lower() in ("main", "run", "cli") else 1,
            -len(item[1].get("ce") or []),
            item[1].get("q") or "",
        )
    )
    entry_cands = []
    for cand_id in list(data.get("entry_flows") or [])[:6] + [sid for sid, _ in roots_fn[:6]]:
        if cand_id not in entry_cands:
            entry_cands.append(cand_id)
    best_chain = None
    for idx_c, ef_id in enumerate(entry_cands):
        s0 = syms.get(ef_id) or syms.get(str(ef_id))
        if not s0:
            continue
        chain = [(ef_id, s0)]
        visited = {str(ef_id)}
        cur = s0
        while len(chain) < 5:
            callees = cur.get("ce") or []
            nxt = None
            for cid_s, _w in callees:
                cand = syms.get(cid_s) or syms.get(str(cid_s))
                if cand and str(cid_s) not in visited and cand.get("d"):
                    nxt = (cid_s, cand)
                    break
            if not nxt:
                break
            visited.add(str(nxt[0]))
            chain.append(nxt)
            cur = nxt[1]
        if len(chain) >= 2:
            is_ep = 1 if _short_sym_name(s0).lower() in ("main", "run", "cli") else 0
            score = (len(chain), is_ep, -idx_c)
            if best_chain is None or score > best_chain[0]:
                best_chain = (score, ef_id, s0, chain)
    if best_chain is not None:
        _, ef_id, s0, chain = best_chain
        steps = []
        for sy_id, sy in chain:
            fpath = files_list[sy["f"]]["path"] if 0 <= sy["f"] < len(files_list) else ""
            steps.append({
                "target": f"#s/{sy_id}",
                "path": fpath,
                "start_line": sy.get("l") or 1,
                "end_line": sy.get("e") or sy.get("l") or 1,
                "title": sy.get("q") or f"symbol #{sy_id}",
                "caption": (sy.get("p") or f"Defined in {fpath} (lines {sy.get('l')}-{sy.get('e')}).")[:280],
            })
        tid = f"auto-entry-{ef_id}"
        short0 = _short_sym_name(s0) or str(ef_id)
        if tid not in seen_ids:
            seen_ids.add(tid)
            rows.append((
                tid,
                len(rows),
                f"Execution trace: {short0}",
                f"Follows the call path starting from {s0.get('q') or short0}.",
                "auto",
                _j(steps),
            ))

    if rows:
        db.executemany("INSERT OR REPLACE INTO tours VALUES (?,?,?,?,?,?)", rows)


def read_diff(db):
    """Read the latest precomputed commit diff payload from commit_diffs, or None."""
    try:
        row = db.execute("SELECT payload FROM commit_diffs WHERE id = 'latest'").fetchone()
    except sqlite3.OperationalError:
        return None
    if not row or not row[0]:
        return None
    try:
        return json.loads(row[0])
    except ValueError:
        return None


def read_tours(db):
    """Read guided tours from the `tours` table, or [] on older databases."""
    try:
        rows = db.execute("SELECT id, title, summary, source, steps FROM tours ORDER BY seq").fetchall()
    except sqlite3.OperationalError:
        return []
    out = []
    for tid, title, summary, source, steps_json in rows:
        try:
            steps = json.loads(steps_json or "[]")
        except ValueError:
            steps = []
        if steps:
            out.append({"id": tid, "title": title, "summary": summary, "source": source, "steps": steps})
    return out
