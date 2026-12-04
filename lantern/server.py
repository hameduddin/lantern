"""'lantern serve': JSON endpoints plus the static page, on python's http.server.

GET /                     the page (lantern/static/index.html)
GET /static/<file>        page assets
GET /api/meta             project, commit, counts
GET /api/graph            modules, files, outline symbols, aggregated edges
GET /api/file?path=P      full text of a file at the indexed commit, its occurrences and outline
GET /api/symbol?id=N      one symbol: definition, declarations, references, callers, callees, members
GET /api/search?q=TEXT    symbols by name
GET /raw/<path>           the stored file text, exactly as indexed, as text/plain

Every request must name a local host in its Host header (localhost, 127.0.0.1, ::1, or the address
the server is bound to): a page on another site cannot reach the server by pointing its own name at
127.0.0.1 (DNS rebinding). Other requests get 403.
"""

import hashlib
import json
import mimetypes
import os
import sqlite3
import threading
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

STATIC = os.path.join(os.path.dirname(__file__), "static")


class Store:
    """Read-only view of one commit in a Lantern database."""

    def __init__(self, path, commit=None):
        self.path = path
        self.local = threading.local()
        db = self.db()
        q = "SELECT c.*, p.name AS project, p.root FROM commits c JOIN projects p ON p.id=c.project_id "
        row = (db.execute(q + "WHERE c.hash LIKE ? ORDER BY c.id DESC LIMIT 1", (commit + "%",)).fetchone()
               if commit else db.execute(q + "ORDER BY c.id DESC LIMIT 1").fetchone())
        if row is None:
            raise SystemExit("the database holds no indexed commit")
        self.commit = dict(row)
        self.cid = row["id"]
        self._graph = None
        self._owner = None

    def db(self):
        c = getattr(self.local, "db", None)
        if c is None:
            c = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)
            c.row_factory = sqlite3.Row
            self.local.db = c
        return c

    def q(self, sql, *args):
        return [dict(r) for r in self.db().execute(sql, args)]

    def close(self):
        c = getattr(self.local, "db", None)
        if c is not None:
            c.close()
            self.local.db = None

    # ------------------------------------------------------------------------------------------
    def meta(self):
        db = self.db()
        have = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        # in a knowledge database (lantern build-db) the plugin's facts are in plugin_facts
        facts = "plugin_facts" if "plugin_facts" in have else "facts"
        counts = {t: db.execute(f"SELECT COUNT(*) FROM {facts if t == 'facts' else t} WHERE commit_id=?",
                                (self.cid,)).fetchone()[0]
                  for t in ("modules", "files", "symbols", "occurrences", "relationships", "facts")}
        c = self.commit
        return {"project": c["project"], "root": c["root"], "commit": c["hash"], "branch": c["branch"],
                "dirty": bool(c["dirty"]), "indexed_at": c["indexed_at"], "indexer": c["indexer"],
                "counts": counts}

    def owners(self):
        """Map every symbol id to the symbol that represents it on the map ('outline' symbol):
        a non-namespace symbol whose parent is a namespace, nothing, or lives in another file
        (an out-of-line member definition). Members defined inside a class map to the class."""
        if self._owner is not None:
            return self._owner
        rows = {r["id"]: r for r in self.q(
            "SELECT id, parent_id, file_id, kind FROM symbols WHERE commit_id=?", self.cid)}
        outline = set()
        for r in rows.values():
            if r["kind"] == "namespace":
                continue
            p = rows.get(r["parent_id"])
            if p is None or p["kind"] == "namespace" or p["file_id"] != r["file_id"]:
                outline.add(r["id"])
        owner = {}
        for sid in rows:
            cur, seen = sid, 0
            while cur is not None and cur not in outline and seen < 50:
                cur = rows[cur]["parent_id"] if cur in rows else None
                seen += 1
            if cur in outline:
                owner[sid] = cur
        self._owner = owner
        self.outline = outline
        return owner

    def graph(self):
        if self._graph is not None:
            return self._graph
        owner = self.owners()
        modules = self.q("SELECT id, name FROM modules WHERE commit_id=? ORDER BY name", self.cid)
        files = self.q("SELECT id, module_id, path, language, modified, line_count FROM files "
                       "WHERE commit_id=? ORDER BY path", self.cid)
        syms = self.q("SELECT id, name, qualified_name, display_name, kind, file_id, start_line, end_line "
                      "FROM symbols WHERE commit_id=? ORDER BY file_id, start_line", self.cid)
        syms = [s for s in syms if s["id"] in self.outline]
        w = defaultdict(int)
        for r in self.db().execute("SELECT src_symbol_id, dst_symbol_id FROM relationships "
                                   "WHERE commit_id=? AND kind IN ('calls','uses','inherits','overrides')",
                                   (self.cid,)):
            a, b = owner.get(r[0]), owner.get(r[1])
            if a and b and a != b:
                w[(a, b)] += 1
        inc = defaultdict(int)
        for r in self.db().execute("SELECT src_file_id, dst_file_id FROM relationships "
                                   "WHERE commit_id=? AND kind='includes'", (self.cid,)):
            inc[(r[0], r[1])] += 1
        self._graph = {
            "modules": modules, "files": files, "symbols": syms,
            "edges": [[f"s{a}", f"s{b}", n, "ref"] for (a, b), n in w.items()]
            + [[f"f{a}", f"f{b}", n, "include"] for (a, b), n in inc.items()],
        }
        return self._graph

    def file(self, path):
        rows = self.q("SELECT f.*, m.name AS module FROM files f LEFT JOIN modules m ON m.id=f.module_id "
                      "WHERE f.commit_id=? AND f.path=?", self.cid, path)
        if not rows:
            return None
        f = rows[0]
        occ = self.db().execute(
            "SELECT o.start_line, o.start_col, o.end_line, o.end_col, o.symbol_id, o.role, s.kind, "
            "s.qualified_name FROM occurrences o JOIN symbols s ON s.id=o.symbol_id "
            "WHERE o.file_id=? ORDER BY o.start_line, o.start_col", (f["id"],)).fetchall()
        f["occurrences"] = [list(r) for r in occ]
        self.owners()
        f["outline"] = [s for s in self.q(
            "SELECT id, name, qualified_name, display_name, kind, start_line, end_line FROM symbols "
            "WHERE file_id=? ORDER BY start_line", f["id"]) if s["id"] in self.outline]
        f["working_copy"] = self.working_copy(path, f["sha256"])
        f["commit"] = self.commit["hash"]
        return f

    def working_copy(self, path, sha):
        p = os.path.join(self.commit["root"], path)
        try:
            with open(p, "rb") as fh:
                return "same" if hashlib.sha256(fh.read()).hexdigest() == sha else "changed"
        except OSError:
            return "missing"

    def raw(self, path):
        r = self.db().execute("SELECT text FROM files WHERE commit_id=? AND path=?", (self.cid, path)).fetchone()
        return None if r is None else r[0]

    def line_texts(self, file_id, lines):
        r = self.db().execute("SELECT text FROM files WHERE id=?", (file_id,)).fetchone()
        all_lines = r[0].split("\n") if r else []
        return {n: all_lines[n - 1].strip()[:200] for n in lines if 0 < n <= len(all_lines)}

    def symbol(self, sid):
        rows = self.q("SELECT s.*, f.path FROM symbols s LEFT JOIN files f ON f.id=s.file_id "
                      "WHERE s.id=? AND s.commit_id=?", sid, self.cid)
        if not rows:
            return None
        s = rows[0]
        if s["parent_id"]:
            p = self.q("SELECT id, qualified_name, kind FROM symbols WHERE id=?", s["parent_id"])
            s["parent"] = p[0] if p else None
        s["members"] = self.q("SELECT s.id, s.name, s.display_name, s.kind, f.path, s.start_line FROM symbols s "
                              "JOIN files f ON f.id=s.file_id WHERE s.parent_id=? ORDER BY s.start_line", sid)
        occ = self.q("SELECT o.role, o.start_line, o.start_col, o.end_col, f.path, f.id AS file_id, "
                     "e.qualified_name AS enclosing, e.id AS enclosing_id FROM occurrences o "
                     "JOIN files f ON f.id=o.file_id LEFT JOIN symbols e ON e.id=o.enclosing_id "
                     "WHERE o.symbol_id=? ORDER BY f.path, o.start_line, o.start_col", sid)
        by_file = defaultdict(list)
        for o in occ:
            by_file[o["file_id"]].append(o["start_line"])
        for fid, lines in by_file.items():
            texts = self.line_texts(fid, set(lines))
            for o in occ:
                if o["file_id"] == fid:
                    o["text"] = texts.get(o["start_line"], "")
        s["definitions"] = [o for o in occ if o["role"] == "definition"]
        s["declarations"] = [o for o in occ if o["role"] == "declaration"]
        s["references"] = [o for o in occ if o["role"] == "reference"]

        def rel(sql_side, other, kinds):
            return self.q(
                f"SELECT r.kind, x.id, x.qualified_name, x.display_name, x.kind AS symbol_kind, "
                f"COUNT(*) AS count, MIN(sf.path) AS site_path, MIN(r.site_line) AS site_line "
                f"FROM relationships r JOIN symbols x ON x.id=r.{other} LEFT JOIN files sf ON sf.id=r.site_file_id "
                f"WHERE r.{sql_side}=? AND r.kind IN ({','.join('?' * len(kinds))}) "
                f"GROUP BY r.kind, x.id ORDER BY r.kind, x.qualified_name", sid, *kinds)

        s["callers"] = rel("dst_symbol_id", "src_symbol_id", ["calls"])
        s["callees"] = rel("src_symbol_id", "dst_symbol_id", ["calls"])
        s["uses"] = rel("src_symbol_id", "dst_symbol_id", ["uses"])
        s["used_by"] = rel("dst_symbol_id", "src_symbol_id", ["uses"])
        s["bases"] = rel("src_symbol_id", "dst_symbol_id", ["inherits", "overrides"])
        s["derived"] = rel("dst_symbol_id", "src_symbol_id", ["inherits", "overrides"])
        s["facts"] = self.q("SELECT kind, value, source FROM facts WHERE symbol_id=?", sid)
        return s

    def search(self, text, limit=60):
        if not text:
            return []
        like = "%" + text.replace("%", r"\%").replace("_", r"\_") + "%"
        rows = self.q(
            "SELECT s.id, s.name, s.qualified_name, s.display_name, s.kind, f.path, s.start_line, s.is_defined "
            "FROM symbols s JOIN files f ON f.id=s.file_id WHERE s.commit_id=? AND s.kind != 'namespace' "
            "AND (s.qualified_name LIKE ? ESCAPE '\\' OR s.name LIKE ? ESCAPE '\\') LIMIT 2000",
            self.cid, like, like)
        t = text.lower()
        rows.sort(key=lambda r: (r["name"].lower() != t, r["qualified_name"].lower() != t,
                                 not r["name"].lower().startswith(t), not r["is_defined"],
                                 len(r["qualified_name"]), r["qualified_name"]))
        return rows[:limit]


def static_file(name):
    path = os.path.realpath(os.path.join(STATIC, name))
    if not path.startswith(os.path.realpath(STATIC) + os.sep) or not os.path.isfile(path):
        return 404, "application/json; charset=utf-8", {"error": "not found"}
    ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
    if ctype.startswith("text/") or ctype.endswith("javascript"):
        ctype += "; charset=utf-8"
    with open(path, "rb") as f:
        return 200, ctype, f.read()


def dispatch(st, url):
    """Answer one GET. Returns (status, content type, body); body is bytes, str or a JSON value.
    Kept apart from the socket handler so tests can call it without binding a port."""
    u = urlparse(url)
    qs = {k: v[0] for k, v in parse_qs(u.query).items()}
    js = "application/json; charset=utf-8"
    try:
        if u.path in ("/", "/index.html"):
            return static_file("index.html")
        if u.path.startswith("/static/"):
            return static_file(unquote(u.path[len("/static/"):]))
        if u.path == "/api/meta":
            return 200, js, st.meta()
        if u.path == "/api/graph":
            return 200, js, st.graph()
        if u.path == "/api/file":
            f = st.file(qs.get("path", ""))
            return (200, js, f) if f else (404, js, {"error": "no such file"})
        if u.path == "/api/symbol":
            s = st.symbol(int(qs.get("id", "0")))
            return (200, js, s) if s else (404, js, {"error": "no such symbol"})
        if u.path == "/api/search":
            return 200, js, st.search(qs.get("q", "").strip())
        if u.path.startswith("/raw/"):
            text = st.raw(unquote(u.path[len("/raw/"):]))
            if text is None:
                return 404, "text/plain; charset=utf-8", "no such file\n"
            return 200, "text/plain; charset=utf-8", text
        return 404, js, {"error": "not found"}
    except (ValueError, sqlite3.Error) as e:
        return 400, js, {"error": str(e)}


LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def host_allowed(header, bound=None):
    """Whether a Host header names this machine: a local name or the address the server is bound
    to (not a wildcard), with or without a port."""
    h = (header or "").strip().lower()
    if h.startswith("["):
        h = h[1:h.find("]")] if "]" in h else ""
    elif h.count(":") == 1:
        h = h.split(":")[0]
    ok = set(LOCAL_HOSTS)
    if bound and bound not in ("0.0.0.0", "::", ""):
        ok.add(bound.lower().strip("[]"))
    return h in ok


class Handler(BaseHTTPRequestHandler):
    store = None  # set by make_server()

    def log_message(self, fmt, *args):  # quieter than the default
        pass

    def do_GET(self):  # noqa: N802
        if not host_allowed(self.headers.get("Host"), self.server.server_address[0]):
            code, ctype, body = 403, "text/plain; charset=utf-8", "only local host names are served\n"
        else:
            code, ctype, body = dispatch(self.store, self.path)
        if not isinstance(body, (bytes, str)):
            body = json.dumps(body)
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


def make_server(db_path, host="127.0.0.1", port=8765, commit=None):
    Handler.store = Store(db_path, commit)
    Handler.store.graph()  # warm the cache before the first request
    return ThreadingHTTPServer((host, port), Handler)


def serve(db_path, host="127.0.0.1", port=8765, commit=None):
    try:
        httpd = make_server(db_path, host, port, commit)
    except PermissionError as e:
        raise SystemExit(f"cannot bind {host}:{port}: {e}. A sandbox may forbid local ports.")
    m = Handler.store.meta()
    print(f"Lantern: {m['project']} at {m['commit'][:12]} on http://{host}:{httpd.server_port}/", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
