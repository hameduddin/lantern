"""'lantern reanchor': re-attach knowledge to the code after lines moved.

For every region whose sha256 no longer matches its lines, find the text it described and move the
region there: first the exact text (anywhere in the current file, nearest to the old place), then the
same text with added comment-only lines inside it (such as [IM label] tags). The old text comes from
git: the given revisions, else the file's recent history, taking the version whose lines hash to the
stored sha256. When the file has no such version, an exact window of the same length with the same
hash is looked for in the current file. Regions that cannot be re-attached are reported, not changed.

After moving, comment-only lines that fall between a region's partition children (or between its
start and its first child) are given to the following child, so sections still tile their function.

File and symbol notes: when the current file differs from the version the note was written against
only by added comment-only lines, the note's sha256 is refreshed (symbol notes need --index for the
current extents). Every change is recorded in the item's provenance under "reanchored".
"""

import datetime
import hashlib
import difflib
import os
import re
import sqlite3
import subprocess
from collections import defaultdict

from lantern import knowledge as K
from lantern.citations import case_of_key, index_case_rows


def _h(s):
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def line_hashes(lines, a, b):
    block = "\n".join(lines[a - 1:b])
    return _h(block), _h(block + "\n")


def comment_only(line, path):
    """A line that holds only a comment, by the file's type (lantern/comments.py)."""
    from lantern.comments import comment_only as only

    return only(line, path)


def _git(repo, *args):
    try:
        return subprocess.run(["git", "-C", repo, *args], capture_output=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return None


class History:
    """Old versions of a file: (revision, raw bytes), the given revisions first, then the history."""

    def __init__(self, repo, revs, depth=40):
        self.repo, self.revs, self.depth = repo, list(revs), depth
        self.cache = {}

    def versions(self, path):
        if path in self.cache:
            return self.cache[path]
        out, seen = [], set()
        log = _git(self.repo, "log", "--format=%H", f"-n{self.depth}", "--", path) or b""
        for rev in self.revs + log.decode().split():
            raw = _git(self.repo, "show", f"{rev}:{path}")
            if raw is None or raw in seen:
                continue
            seen.add(raw)
            out.append((rev, raw))
        self.cache[path] = out
        return out


def walk_match(old, cur, i, path):
    """Match the old lines against the current ones from cur[i], skipping comment-only current lines
    between them. Returns the index after the last matched line, or None."""
    j, k = 0, i
    while j < len(old):
        if k < len(cur) and cur[k] == old[j]:
            j += 1
            k += 1
        elif k < len(cur) and j > 0 and comment_only(cur[k], path):
            k += 1
        else:
            return None
    return k


def align(old, cur, path):
    """When cur is old plus added comment-only lines: {new line number: old line number} for the lines
    kept (1-based); otherwise None."""
    m, j, k = {}, 0, 0
    while j < len(old) or k < len(cur):
        if j < len(old) and k < len(cur) and cur[k] == old[j]:
            m[k + 1] = j + 1
            j += 1
            k += 1
        elif k < len(cur) and comment_only(cur[k], path):
            k += 1
        else:
            return None
    return m


def find_block(old_block, cur, near, path):
    """(start, end, method) of old_block in cur (1-based, inclusive), nearest to line near."""
    n = len(old_block)
    exact = [i for i in range(len(cur) - n + 1) if cur[i] == old_block[0] and cur[i:i + n] == old_block]
    if exact:
        i = min(exact, key=lambda x: (abs(x + 1 - near), x))
        return i + 1, i + n, "exact"
    hits = []
    for i in range(len(cur)):
        if cur[i] == old_block[0]:
            k = walk_match(old_block, cur, i, path)
            if k is not None:
                hits.append((i, k))
    if hits:
        i, k = min(hits, key=lambda x: (abs(x[0] + 1 - near), x[0]))
        return i + 1, k, "comments"
    return None


def _fix_partitions(regs, cur, path, moved):
    """Give comment-only gap lines inside a region to the following partition child."""
    kids = defaultdict(list)
    for i, r in enumerate(regs):
        p = r.get("parent")
        if isinstance(p, int) and 0 <= p < len(regs) and r.get("kind") != "line":
            kids[p].append(i)
    for p in range(len(regs)):
        ks = sorted(kids.get(p, []), key=lambda i: regs[i]["lines"][0])
        if not ks:
            continue
        pos = regs[p]["lines"][0]
        for i in ks:
            a, b = regs[i]["lines"]
            if a > pos and all(comment_only(cur[x - 1], path) for x in range(pos, a)):
                regs[i]["lines"] = [pos, b]
                moved[i] = "comments" if i in moved else "absorbed"
            pos = regs[i]["lines"][1] + 1
        last = ks[-1]
        a, b = regs[last]["lines"]
        end = regs[p]["lines"][1]
        if b < end and all(comment_only(cur[x - 1], path) for x in range(b + 1, end + 1)):
            regs[last]["lines"] = [a, end]
            moved[last] = "comments" if last in moved else "absorbed"


def reanchor(knowledge_dir, repo, index=None, revs=(), write=True, log=print, today=None):
    K.require_dir(knowledge_dir, "lantern reanchor")
    today = today or datetime.date.today().isoformat()
    head = (_git(repo, "rev-parse", "HEAD") or b"").decode().strip()
    parts = K.read_dir(knowledge_dir)
    hist = History(repo, revs)
    rep = {"regions": 0, "ok": 0, "exact": 0, "comments": 0, "absorbed": 0, "window": 0, "failed": [],
           "file_notes_refreshed": 0, "file_notes_stale": [], "symbol_notes_refreshed": 0, "symbol_notes_stale": []}
    syms = defaultdict(list)
    if index:
        db = sqlite3.connect(index)
        cid = db.execute("SELECT id FROM commits ORDER BY id DESC LIMIT 1").fetchone()[0]
        for q, p, a, b, h in db.execute("SELECT s.qualified_name, f.path, s.start_line, s.end_line, s.code_hash "
                                        "FROM symbols s JOIN files f ON f.id=s.file_id WHERE s.commit_id=?", (cid,)):
            syms[q].append((p, a, b, h))
        db.close()

    def stamp(item, frm, method, target, sha):
        """The item's own refresh: its input becomes the new hash; the records of the files its citations
        cite (provenance.inputs "file:<path>") are left to the citation pass, which ran first."""
        p = item.setdefault(K.PROV, {})
        cited = {"file:" + c for c in cited_paths(item)}
        inputs = {k: v for k, v in (p.get("inputs") or {}).items() if k in cited}
        if target not in cited:
            inputs[target] = sha
        p["inputs"] = inputs
        p["reanchored"] = {"date": today, "commit": head, "from": frm, "method": method}

    changed = set()
    # ---- [[path:a-b]] citations, each on its own, before any note is refreshed: see move_item_citations
    move_all_citations(parts, repo, hist, rep, changed)
    for rel in sorted(k for k in parts if k.startswith("files/")):
        doc = parts[rel]
        path = doc.get("path") or rel[6:-5]
        try:
            with open(os.path.join(repo, path), "rb") as f:
                raw = f.read()
        except OSError:
            for i, r in enumerate(doc.get("regions") or []):
                rep["regions"] += 1
                rep["failed"].append((path, i, r.get("lines"), "the file is gone"))
            continue
        cur = raw.decode("utf-8", "replace").split("\n")
        versions = None
        inverses = {}

        def inverse(rev, old):
            """{old line: new line} when the current file is this version plus comment lines, else None."""
            if rev not in inverses:
                m = align(old, cur, path)
                inverses[rev] = {o: n for n, o in m.items()} if m is not None else None
            return inverses[rev]

        def old_versions():
            nonlocal versions
            if versions is None:
                versions = [(rev, b.decode("utf-8", "replace").split("\n"), b) for rev, b in hist.versions(path)]
            return versions

        # ---- regions
        regs = doc.get("regions") or []
        orig = [list(r["lines"]) for r in regs]
        moved = {}
        for i, r in enumerate(regs):
            rep["regions"] += 1
            a, b = r["lines"]
            sha = r.get("sha256")
            if 1 <= a <= b <= len(cur) and sha in line_hashes(cur, a, b):
                rep["ok"] += 1
                continue
            old_block, inv = None, None
            for rev, old, _ in old_versions():
                if 1 <= a <= b <= len(old) and sha in line_hashes(old, a, b):
                    old_block = old[a - 1:b]
                    inv = inverse(rev, old)
                    break
            hit = None
            if inv and a in inv and b in inv:
                # the whole file is the old one plus comment lines: map the ends through the alignment
                na, nb = inv[a], inv[b]
                hit = (na, nb, "exact" if nb - na == b - a else "comments")
            elif old_block is not None:
                # search near the old place, inside the parent's new range when it has one
                p = r.get("parent")
                lo, hi = (regs[p]["lines"] if isinstance(p, int) and 0 <= p < i else (1, len(cur)))
                found = find_block(old_block, cur[lo - 1:hi], a - lo + 1, path)
                if found:
                    hit = (found[0] + lo - 1, found[1] + lo - 1, found[2])
            else:
                n = b - a + 1
                wins = [i0 for i0 in range(1, len(cur) - n + 2) if sha in line_hashes(cur, i0, i0 + n - 1)]
                if wins:
                    i0 = min(wins, key=lambda x: (abs(x - a), x))
                    hit = (i0, i0 + n - 1, "window")
            if hit is None:
                why = "the old text is not in the file's history" if old_block is None else "the text changed"
                rep["failed"].append((path, i, [a, b], why))
                continue
            r["lines"] = [hit[0], hit[1]]
            moved[i] = hit[2]
        _fix_partitions(regs, cur, path, moved)
        for i, method in sorted(moved.items()):
            r = regs[i]
            rep[method] += 1
            r["sha256"] = line_hashes(cur, *r["lines"])[0]
            stamp(r, orig[i], method, K.region_target(path, r), r["sha256"])
            changed.add(rel)

        # ---- the version the notes were written against, and whether only comments were added since
        note = doc.get("note")
        file_sha = hashlib.sha256(raw).hexdigest()
        base = None
        if note and note.get("sha256") and note["sha256"] != file_sha:
            base = next((v for v in old_versions() if hashlib.sha256(v[2]).hexdigest() == note["sha256"]), None)
            amap = align(base[1], cur, path) if base else None
            if amap is not None:
                old_sha = note["sha256"]
                note["sha256"] = file_sha
                stamp(note, old_sha, "comments", "file:" + path, file_sha)
                rep["file_notes_refreshed"] += 1
                changed.add(rel)
            else:
                rep["file_notes_stale"].append(path)
        # ---- symbol notes: the current extent, minus added comment lines, hashes as before
        for key, e in (doc.get("symbols") or {}).items():
            q, _, at = key.partition("@")
            cands = [s for s in syms.get(q, []) if s[0] == path]
            if not index or not cands or not e.get("sha256"):
                continue
            hashes = {s[3] for s in cands} | {h for s in cands for h in line_hashes(cur, s[1], s[2])}
            if e["sha256"] in hashes:
                continue
            done = False
            for rev, old, _ in old_versions():
                amap = align(old, cur, path)
                if amap is None:
                    continue
                for p_, s0, s1, _h0 in cands:
                    kept = [amap[n] for n in range(s0, s1 + 1) if n in amap]
                    if kept and kept == list(range(kept[0], kept[-1] + 1)) and \
                            e["sha256"] in line_hashes(old, kept[0], kept[-1]):
                        new_sha = line_hashes(cur, s0, s1)[0]
                        old_sha = e["sha256"]
                        e["sha256"] = new_sha
                        stamp(e, old_sha, "comments", K.symbol_target(key, path), new_sha)
                        done = True
                        break
                if done:
                    break
            if done:
                rep["symbol_notes_refreshed"] += 1
                changed.add(rel)
            else:
                rep["symbol_notes_stale"].append(key)

    if write:
        for rel in sorted(changed):
            fn, text = os.path.join(knowledge_dir, rel), K.dumps(parts[rel])
            with open(fn, encoding="utf-8") as f:
                if f.read() == text:  # a refresh that was undone leaves the file as it was
                    changed.discard(rel)
                    continue
            with open(fn, "w", encoding="utf-8") as f:
                f.write(text)
    log(f"regions: {rep['regions']}, already in place {rep['ok']}, moved: exact {rep['exact']}, "
        f"with added comment lines {rep['comments']}, by hash window {rep['window']}, "
        f"widened over comment lines {rep['absorbed']}; not re-attached {len(rep['failed'])}")
    for path, i, lines, why in rep["failed"][:50]:
        log(f"  not re-attached: {path} region {i} lines {lines}: {why}")
    log(f"file notes refreshed {rep['file_notes_refreshed']}, still stale {len(rep['file_notes_stale'])}; "
        f"symbol notes refreshed {rep['symbol_notes_refreshed']}, still stale {len(rep['symbol_notes_stale'])}")
    for p in rep["file_notes_stale"][:30]:
        log(f"  file note stale (code changed): {p}")
    for k in rep["symbol_notes_stale"][:30]:
        log(f"  symbol note stale (code changed): {k}")
    log(f"line citations moved {rep['citations_shifted']}, not moved {len(rep['citations_not_shifted'])}")
    for t, c, why in rep["citations_not_shifted"][:50]:
        log(f"  {t}: [[{c}]] not moved: {why}")
    if write:
        log(f"wrote {len(changed)} knowledge files")
    return rep


CITE_LINES = re.compile(r"\[\[(?!(?:calls|called-by|eq|doc|record|commit):)([^\]|:]+):(\d+)(?:-(\d+))?((?:\|[^\]]*)?)\]\]")


def cited_paths(item):
    """The paths the [[path:a-b]] citations in an item's text cite."""
    return sorted({m.group(1) for f in ("plain", "title") if isinstance(item.get(f), str)
                   for m in CITE_LINES.finditer(item[f])})


def citation_mapper(old, cur, path):
    """A function (a, b) -> (new a, new b) or None for lines a..b of the old version of a file, or None when the
    versions cannot be compared. Lines move when the file is the old one plus comment-only lines (through that
    alignment), or when the cited lines are unchanged in one run of lines the two versions share (difflib), or
    when the cited text, with comment-only lines added inside it, is found exactly once."""
    amap = align(old, cur, path)
    inv = {o: n for n, o in amap.items()} if amap is not None else None
    blocks = difflib.SequenceMatcher(None, old, cur, autojunk=False).get_matching_blocks()

    def place(a, b):
        if not (1 <= a <= b <= len(old)):
            return None
        if inv is not None:
            return (inv[a], inv[b]) if a in inv and b in inv else None
        for i, j, n in blocks:
            if i < a and b <= i + n:
                return a + j - i, b + j - i
        block = old[a - 1:b]
        hits = [k for k in range(len(cur)) if cur[k] == block[0] and walk_match(block, cur, k, path) is not None]
        if len(hits) == 1:
            return hits[0] + 1, walk_match(block, cur, hits[0], path)
        return None
    return place


def move_item_citations(item, path, place):
    """Move every citation of path in item's text with place; all or none: when one cannot move, nothing in
    the item moves for that path. Returns (moved, citations that cannot move)."""
    new, moved, bad = {}, 0, []
    for f in ("plain", "title"):
        txt = item.get(f)
        if not isinstance(txt, str) or "[[" not in txt:
            continue

        def sub(m):
            nonlocal moved
            if m.group(1) != path:
                return m.group(0)
            a = int(m.group(2))
            b = int(m.group(3) or a)
            to = place(a, b)
            if to is None:
                bad.append(m.group(0)[2:-2])
                return m.group(0)
            if to == (a, b):
                return m.group(0)
            moved += 1
            return f"[[{path}:{to[0]}" + (f"-{to[1]}" if m.group(3) else "") + f"{m.group(4)}]]"
        new[f] = CITE_LINES.sub(sub, txt)
    if bad:
        return 0, bad
    item.update(new)
    return moved, []


def move_all_citations(parts, repo, hist, rep, changed):
    """Each item records, per file its citations cite, the sha256 of that file when the citations were written
    or last moved (provenance.inputs "file:<path>"). A file unchanged since that hash: nothing to do. Changed:
    the recorded version (the blob with that hash in the file's history) is compared with the current file and
    the item's citations of that file move, and the record becomes the current hash; when one cannot move,
    none of that file's citations in the item move, the record stays, and it is reported. A citation without a
    record is reported, never moved by guess. No line map is shared between items."""
    rep["citations_shifted"], rep["citations_not_shifted"] = 0, []
    cur, mappers = {}, {}

    def current(p):
        if p not in cur:
            try:
                with open(os.path.join(repo, p), "rb") as f:
                    raw = f.read()
                cur[p] = (hashlib.sha256(raw).hexdigest(), raw.decode("utf-8", "replace").split("\n"))
            except OSError:
                cur[p] = None
        return cur[p]

    def mapper(p, sha):
        if (p, sha) not in mappers:
            old = next((b for _, b in hist.versions(p) if hashlib.sha256(b).hexdigest() == sha), None)
            mappers[p, sha] = (citation_mapper(old.decode("utf-8", "replace").split("\n"), current(p)[1], p)
                               if old is not None else None)
        return mappers[p, sha]

    for rel in sorted(parts):
        for target, item in _texted(parts[rel], rel):
            for p in cited_paths(item):
                inputs = (item.get(K.PROV) or {}).get("inputs") or {}
                rec, now = inputs.get("file:" + p), current(p)

                def report(why):
                    for f in ("plain", "title"):
                        for m in CITE_LINES.finditer(item.get(f) or ""):
                            if m.group(1) == p:
                                rep["citations_not_shifted"].append((target, m.group(0)[2:-2], why))
                if now is None:
                    report("the cited file is not in the repository")
                elif rec is None:
                    report(f"no recorded sha256 of {p} (provenance.inputs file:{p}); lantern stamp records it")
                elif rec != now[0]:
                    place = mapper(p, rec)
                    if place is None:
                        report(f"the recorded version of {p} is not in its git history")
                        continue
                    n, bad = move_item_citations(item, p, place)
                    if bad:
                        report(f"the cited lines of {p} changed since the recorded version")
                        continue
                    item[K.PROV]["inputs"]["file:" + p] = now[0]
                    rep["citations_shifted"] += n
                    changed.add(rel)
    return rep


def _texted(doc, rel):
    """(note id, item) of every item with text in one knowledge file."""
    out = []
    if rel.startswith("files/") and isinstance(doc, dict):
        path = doc.get("path") or rel[6:-5]
        if isinstance(doc.get("note"), dict):
            out.append(("file:" + path, doc["note"]))
        for key, e in (doc.get("symbols") or {}).items():
            if isinstance(e, dict):
                out.append((K.symbol_target(key, path), e))
        for r in doc.get("regions") or []:
            if isinstance(r, dict) and "lines" in r:
                out.append((K.region_target(path, r), r))
    elif isinstance(doc, dict):
        if isinstance(doc.get("project"), dict):
            out.append(("top", doc["project"]))
        for k in ("concepts", "flows", "layers"):
            for x in doc.get(k) or []:
                if isinstance(x, dict):
                    out.append((f"{k[:-1]}:{x.get('id') or x.get('from')}", x))
    return out


def stamp(knowledge_dir, repo, index, write=True, log=print):
    """Write the sha256 that lantern check compares on every written note that has none: a file note gets the
    indexed file's sha256, a symbol note the sha256 of its symbol's lines (the definition in that file, else
    the first declaration), a written region the sha256 of its lines. A hash already present is never changed
    (a mismatch means the code moved or changed: reanchor or review the note). Logs each stamp with what it
    hashed. Each item's line citations [[path:a-b]] get the sha256 of every file they cite recorded in
    provenance.inputs ("file:<path>") when there is none, which lantern reanchor moves them from. Returns the
    number stamped."""
    import sqlite3

    K.require_dir(knowledge_dir, "lantern stamp")
    db = sqlite3.connect(index)
    cid = db.execute("SELECT id FROM commits ORDER BY id DESC LIMIT 1").fetchone()[0]
    file_sha = dict(db.execute("SELECT path, sha256 FROM files WHERE commit_id=?", (cid,)))
    syms = defaultdict(list)
    for q, p, a, b, d in db.execute("SELECT s.qualified_name, f.path, s.start_line, s.end_line, s.is_defined FROM "
                                    "symbols s JOIN files f ON f.id=s.file_id WHERE s.commit_id=?", (cid,)):
        syms[q].append((p, a, b, d))
    db.close()
    texts = {}

    def lines(path):
        if path not in texts:
            try:
                with open(os.path.join(repo, path), "rb") as f:
                    texts[path] = f.read().decode("utf-8", "replace").split("\n")
            except OSError:
                texts[path] = None
        return texts[path]

    parts = K.read_dir(knowledge_dir)
    n, changed = 0, {}
    cache = {}

    def case_rows():
        if "rows" not in cache:
            from lantern.config import resolve_config
            from lantern.prepare.util import IndexView

            ixv = IndexView(index)
            cache["rows"] = index_case_rows(ixv, resolve_config(None, repo=repo, knowledge=knowledge_dir))
            ixv.db.close()
        return cache["rows"]
    for rel, doc in sorted(parts.items()):
        if not rel.startswith("files/") or not isinstance(doc, dict):
            continue
        path = doc.get("path") or rel[len("files/"):-len(".json")]
        note = doc.get("note")
        if isinstance(note, dict) and note.get("plain") and not note.get("sha256") and path in file_sha:
            note["sha256"] = file_sha[path]
            log(f"file:{path}: sha256 of the indexed file")
            n, changed[rel] = n + 1, doc
        for key, e in (doc.get("symbols") or {}).items():
            if not isinstance(e, dict) or not e.get("plain") or e.get("sha256"):
                continue
            q, _, at = key.partition("@")
            p = at or e.get("file") or path
            cands = sorted((r for r in syms.get(q, []) if r[0] == p), key=lambda r: (not r[3], r[1] or 0))
            if not cands:  # a test case's note: its lines as tests/cases.jsonl gives them
                c = case_of_key(key, e, case_rows())
                if c:
                    cands, p = [(c["path"], c["line"], c["end_line"], True)], c["path"]
            ls = lines(p)
            if not cands or ls is None:
                log(f"symbol:{key}: not stamped (no symbol or test case {q} in {p})")
                continue
            _, a, b, _ = cands[0]
            e["sha256"] = _h("\n".join(ls[a - 1:b]))
            log(f"symbol:{q}@{p}: sha256 of lines {a}-{b}")
            n, changed[rel] = n + 1, doc
        ls = lines(path)
        for r in doc.get("regions") or []:
            if isinstance(r, dict) and r.get("kind") != "auto" and r.get("plain") and not r.get("sha256") and ls:
                a, b = r["lines"]
                r["sha256"] = _h("\n".join(ls[a - 1:b]))
                log(f"{K.region_target(path, r)}: sha256 of lines {a}-{b}")
                n, changed[rel] = n + 1, doc
    # the sha256 of each file an item's [[path:a-b]] citations cite, as it is now: what reanchor moves them from
    shas, nrec = {}, 0
    for rel, doc in sorted(parts.items()):
        for target, item in _texted(doc, rel):
            for p in cited_paths(item):
                inputs = item.setdefault(K.PROV, {}).setdefault("inputs", {})
                if "file:" + p in inputs:
                    continue
                if p not in shas:
                    try:
                        with open(os.path.join(repo, p), "rb") as f:
                            shas[p] = hashlib.sha256(f.read()).hexdigest()
                    except OSError:
                        shas[p] = None
                if shas[p] is None:
                    log(f"{target}: cites {p}, which is not in the repository: no record")
                    continue
                inputs["file:" + p] = shas[p]
                log(f"{target}: recorded the sha256 of {p} for its line citations")
                nrec, changed[rel] = nrec + 1, doc
    if write and changed:
        K.write_dir(changed, knowledge_dir)
    log(f"stamp: {n} hashes written, {nrec} cited-file hashes recorded" + ("" if write else " (dry run: nothing written)"))
    n += nrec
    return n
