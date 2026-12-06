"""Index the tiny C++ sample in tests/sample and check what lands in SQLite.

Run from the repository root:  python3 -m unittest -v
Needs git and the Homebrew LLVM (libclang) under /opt/homebrew/opt/llvm (or index.llvm_prefix).
"""

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import unittest
import urllib.request

from lantern import globs
from lantern.backends import libclang_backend, scip_backend
from lantern import knowledge as K
from lantern.backends import python_backend
from lantern.build import Builder, build, catch2_name
from lantern.check import check
from lantern.config import load_config
from lantern.index import run_index
from lantern.kdb import build_db
from lantern.reanchor import reanchor
from lantern.server import Store, dispatch, host_allowed, make_server

HERE = os.path.dirname(os.path.abspath(__file__))
SAMPLE = os.path.join(HERE, "sample")
SAMPLE_MATH = os.path.join(HERE, "sample_math")
NODE = shutil.which("node")
DOT = shutil.which("dot") or ("/opt/homebrew/bin/dot" if os.path.exists("/opt/homebrew/bin/dot") else None)
TEXBIN = "/Library/TeX/texbin"
LATEX = shutil.which("latex", path=TEXBIN) or shutil.which("latex")


def page_data(html):
    i = html.index('id="lantern-data"')
    j = html.index(">", i) + 1
    return json.loads(html[j:html.index("</script>", j)])


def git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=lantern", "-c", "user.email=lantern@example.invalid",
                    "-c", "commit.gpgsign=false", *args], cwd=cwd, check=True, capture_output=True)


class SampleIndex(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="lantern-test-")
        cls.repo = os.path.realpath(os.path.join(cls.tmp, "sample"))
        shutil.copytree(SAMPLE, cls.repo)
        os.makedirs(os.path.join(cls.repo, "build"))
        with open(os.path.join(SAMPLE, "compile_commands.json.in")) as f:
            cc = f.read().replace("@ROOT@", cls.repo)
        with open(os.path.join(cls.repo, "build", "compile_commands.json"), "w") as f:
            f.write(cc)
        git(cls.repo, "init", "-q", "-b", "main")
        git(cls.repo, "add", "-A")
        git(cls.repo, "commit", "-q", "-m", "sample")
        cls.head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=cls.repo, capture_output=True,
                                  text=True, check=True).stdout.strip()
        cls.db_path = os.path.join(cls.tmp, "sample.sqlite")
        cls.log = []
        cls.counts = run_index(cls.repo, None, cls.db_path, log=cls.log.append)
        cls.db = sqlite3.connect(cls.db_path)
        cls.db.row_factory = sqlite3.Row
        cls.knowledge = os.path.join(cls.repo, "docs", "lantern")
        cls.kdb_path = os.path.join(cls.tmp, "sample.lantern.sqlite")
        cls.kcounts = build_db(cls.db_path, cls.knowledge, cls.kdb_path, math_dir=SAMPLE_MATH, log=lambda m: None)

    @classmethod
    def tearDownClass(cls):
        cls.db.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def one(self, sql, *args):
        return self.db.execute(sql, args).fetchone()

    def sym(self, qname, kind=None):
        q = ("SELECT s.*, f.path FROM symbols s JOIN files f ON f.id=s.file_id WHERE s.qualified_name=?"
             + (" AND s.kind=?" if kind else ""))
        rows = self.db.execute(q, (qname, kind) if kind else (qname,)).fetchall()
        self.assertEqual(len(rows), 1, f"{qname}: {len(rows)} rows")
        return rows[0]

    def rels(self, kind):
        return {(r[0], r[1]) for r in self.db.execute(
            "SELECT a.qualified_name, b.qualified_name FROM relationships r JOIN symbols a ON a.id=r.src_symbol_id "
            "JOIN symbols b ON b.id=r.dst_symbol_id WHERE r.kind=?", (kind,))}

    # ------------------------------------------------------------------------------------------
    def test_tables(self):
        names = {r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for t in ("projects", "commits", "modules", "files", "symbols", "occurrences", "relationships",
                  "facts", "plain_names", "explainers", "annotations", "flowcharts"):
            self.assertIn(t, names)
        for t in ("plain_names", "explainers", "annotations", "flowcharts"):
            self.assertEqual(self.one(f"SELECT COUNT(*) FROM {t}")[0], 0)

    def test_commit(self):
        c = self.one("SELECT c.*, p.name FROM commits c JOIN projects p ON p.id=c.project_id")
        self.assertEqual(c["hash"], self.head)
        self.assertEqual(c["dirty"], 0)
        self.assertEqual(c["branch"], "main")
        self.assertEqual(c["name"], "sample")
        self.assertTrue(c["indexer"].startswith("libclang"))

    def test_files_and_modules(self):
        files = {r["path"]: r for r in self.db.execute(
            "SELECT f.*, m.name AS module FROM files f JOIN modules m ON m.id=f.module_id")}
        self.assertEqual(set(files), {"include/geo/shape.hpp", "src/shape.cpp", "src/main.cpp"})
        self.assertEqual(files["src/shape.cpp"]["module"], "geometry")
        self.assertEqual(files["include/geo/shape.hpp"]["module"], "geometry")
        self.assertEqual(files["src/main.cpp"]["module"], "app")
        with open(os.path.join(self.repo, "src", "main.cpp")) as f:
            self.assertEqual(files["src/main.cpp"]["text"], f.read())
        self.assertEqual(files["src/main.cpp"]["modified"], 0)
        self.assertEqual(files["src/main.cpp"]["language"], "cpp")

    def test_excluded_code_has_no_symbols(self):
        self.assertIsNone(self.one("SELECT 1 FROM symbols WHERE qualified_name LIKE 'fake%'"))
        self.assertIsNone(self.one("SELECT 1 FROM symbols WHERE qualified_name LIKE 'std::%'"))

    def test_symbols(self):
        area = self.sym("geo::Circle::area")
        self.assertEqual((area["path"], area["start_line"], area["end_line"]), ("src/shape.cpp", 5, 7))
        self.assertEqual((area["name_line"], area["name_col"]), (5, 16))
        self.assertEqual(area["kind"], "method")
        self.assertEqual(area["is_defined"], 1)
        circle = self.sym("geo::Circle")
        self.assertEqual(area["parent_id"], circle["id"])
        self.assertEqual((circle["path"], circle["start_line"], circle["kind"]), ("include/geo/shape.hpp", 18, "class"))
        shape_area = self.sym("geo::Shape::area")
        self.assertEqual(shape_area["is_defined"], 0)  # pure virtual: declaration only
        total = self.sym("geo::total_area")
        self.assertEqual((total["path"], total["start_line"]), ("src/shape.cpp", 9))
        self.assertIn("Sum of the areas", total["documentation"])
        self.assertEqual(self.sym("geo::twice")["kind"], "function_template")
        self.assertEqual(self.sym("GEO_SCALE")["kind"], "macro")
        self.assertEqual(self.sym("geo::Circle::r_")["kind"], "field")
        self.assertIsNotNone(total["code_hash"])

    def test_occurrences(self):
        total = self.sym("geo::total_area")
        occ = {(r["path"], r["start_line"], r["start_col"], r["end_col"], r["role"]) for r in self.db.execute(
            "SELECT f.path, o.* FROM occurrences o JOIN files f ON f.id=o.file_id WHERE symbol_id=?", (total["id"],))}
        self.assertEqual(occ, {
            ("include/geo/shape.hpp", 34, 8, 18, "declaration"),
            ("src/shape.cpp", 9, 8, 18, "definition"),
            ("src/main.cpp", 8, 21, 31, "reference"),
        })
        main = self.sym("main")
        enc = self.one("SELECT enclosing_id FROM occurrences WHERE symbol_id=? AND role='reference'", total["id"])
        self.assertEqual(enc[0], main["id"])
        # the macro use inside Circle::area is attributed to it by extent
        m = self.one("SELECT o.enclosing_id FROM occurrences o JOIN symbols s ON s.id=o.symbol_id "
                     "WHERE s.name='GEO_SCALE' AND o.role='reference'")
        self.assertEqual(m[0], self.sym("geo::Circle::area")["id"])

    def test_relationships(self):
        calls = self.rels("calls")
        for pair in [("main", "geo::total_area"), ("main", "geo::Circle::Circle"), ("main", "geo::Circle::radius"),
                     ("geo::total_area", "geo::Shape::area"), ("geo::total_area", "geo::twice")]:
            self.assertIn(pair, calls)
        self.assertEqual(self.rels("inherits"), {("geo::Circle", "geo::Shape")})
        self.assertEqual(self.rels("overrides"), {("geo::Circle::area", "geo::Shape::area")})
        self.assertIn(("geo::Circle::area", "geo::Circle::r_"), self.rels("uses"))
        self.assertIn(("geo::Circle::area", "GEO_SCALE"), self.rels("uses"))
        inc = {(r[0], r[1]) for r in self.db.execute(
            "SELECT a.path, b.path FROM relationships r JOIN files a ON a.id=r.src_file_id "
            "JOIN files b ON b.id=r.dst_file_id WHERE r.kind='includes'")}
        self.assertEqual(inc, {("src/main.cpp", "include/geo/shape.hpp"), ("src/shape.cpp", "include/geo/shape.hpp")})

    def test_plugin_facts(self):
        facts = {(r["kind"], r["value"], r["source"], r["symbol_id"]) for r in self.db.execute("SELECT * FROM facts")}
        self.assertIn(("greeting", "hello", "sample-plugin", None), facts)
        self.assertIn(("entry_point", "program entry", "sample-plugin", self.sym("main")["id"]), facts)

    def test_server_endpoints(self):
        st = Store(self.db_path)

        def get(url):
            code, ctype, body = dispatch(st, url)
            self.assertEqual(code, 200, url)
            return body

        self.assertEqual(get("/api/meta")["commit"], self.head)
        g = get("/api/graph")
        names = {s["qualified_name"] for s in g["symbols"]}
        # outline symbols: top level, plus out-of-line member definitions; inline members fold into their class
        self.assertTrue({"geo::Shape", "geo::Circle", "geo::Circle::area", "geo::total_area", "main"} <= names)
        self.assertNotIn("geo::Circle::radius", names)
        self.assertTrue(any(e[3] == "include" for e in g["edges"]))
        hits = get("/api/search?q=total")
        self.assertEqual(hits[0]["qualified_name"], "geo::total_area")
        s = get(f"/api/symbol?id={hits[0]['id']}")
        self.assertEqual([c["qualified_name"] for c in s["callers"]], ["main"])
        self.assertEqual(len(s["references"]), 1)
        self.assertEqual(s["references"][0]["text"], "double a = geo::total_area(shapes) + fake::helper();")
        f = get("/api/file?path=src/main.cpp")
        self.assertEqual(f["working_copy"], "same")
        self.assertTrue(any(o[7] == "geo::total_area" for o in f["occurrences"]))
        with open(os.path.join(self.repo, "src", "main.cpp")) as fh:
            self.assertEqual(get("/raw/src/main.cpp"), fh.read())
        self.assertIn(b"cytoscape", get("/"))
        self.assertEqual(dispatch(st, "/static/../server.py")[0], 404)
        # only local host names: a rebound outside name pointing at 127.0.0.1 is refused
        for h in ("localhost:8765", "127.0.0.1", "[::1]:8765", "LOCALHOST"):
            self.assertTrue(host_allowed(h, "127.0.0.1"), h)
        for h in ("evil.example:8765", "", None, "127.0.0.1.evil.example"):
            self.assertFalse(host_allowed(h, "127.0.0.1"), h)

    def test_http_roundtrip(self):
        try:
            httpd = make_server(self.db_path, "127.0.0.1", 0)
        except PermissionError as e:
            self.skipTest(f"cannot bind a local port here: {e}")
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            url = f"http://127.0.0.1:{httpd.server_port}/api/meta"
            with urllib.request.urlopen(url, timeout=10) as r:
                self.assertEqual(json.load(r)["commit"], self.head)
        finally:
            httpd.shutdown()
            httpd.server_close()

    # ------------------------------------------------------------------------------------------
    # lantern build: the self-contained page

    def build_page(self, name, **kw):
        out = os.path.join(self.tmp, name)
        log = []
        data = build(self.kdb_path, out, cache_dir=os.path.join(self.tmp, "cache"), log=log.append, **kw)
        with open(out, encoding="utf-8") as f:
            html = f.read()
        return data, html, out, log

    def test_build_page_from_knowledge_db_alone(self):
        # lantern build reads only --db: with the knowledge directory, the repo and the index
        # database moved out of reach, the page from a copy of the knowledge database is the same
        _, before, _, _ = self.build_page("alone-a.html", dot=False, render_math=False)
        away = tempfile.mkdtemp(prefix="lantern-away-")
        alone = tempfile.mkdtemp(prefix="lantern-alone-")
        moved = [(self.repo, os.path.join(away, "repo")), (self.db_path, os.path.join(away, "index.sqlite"))]
        kdb = os.path.join(alone, os.path.basename(self.kdb_path))
        shutil.copy(self.kdb_path, kdb)
        cwd = os.getcwd()
        try:
            for a, b in moved:
                os.rename(a, b)
            os.chdir(alone)
            out = os.path.join(alone, "page.html")
            build(kdb, out, cache_dir=os.path.join(alone, "cache"), dot=False, render_math=False,
                  log=lambda m: None)
            with open(out, encoding="utf-8") as f:
                after = f.read()
        finally:
            os.chdir(cwd)
            for a, b in moved:
                os.rename(b, a)
            shutil.rmtree(away, ignore_errors=True)
            shutil.rmtree(alone, ignore_errors=True)
        self.assertEqual(before, after)

    def test_exports_round_trip(self):
        # --snapshot, --snapshot-git, --embed-db: lantern extract gives back the tree of the commit,
        # a bundle that clones to it, and the knowledge database with the checkout's root taken out
        from lantern.export import ExportError, extract

        _, html, out, _ = self.build_page("exports.html", dot=False, render_math=False,
                                          exports=["files", "history", "database"])
        self.assertEqual(html.count('<script type="application/x-lantern-export"'), 3)
        dest = tempfile.mkdtemp(prefix="lantern-extract-")
        try:
            extract(out, dest, log=lambda m: None)
            tree = subprocess.run(["git", "ls-tree", "-r", "-z", "--name-only", self.head], cwd=self.repo,
                                  capture_output=True, check=True).stdout.decode().split("\0")
            tree = sorted(p for p in tree if p)
            got = sorted(os.path.relpath(os.path.join(d, f), os.path.join(dest, "files")).replace(os.sep, "/")
                         for d, _, fs in os.walk(os.path.join(dest, "files")) for f in fs)
            self.assertEqual(got, tree)
            for p in tree:
                with open(os.path.join(self.repo, p), "rb") as a, open(os.path.join(dest, "files", p), "rb") as b:
                    self.assertEqual(hashlib.sha256(a.read()).hexdigest(), hashlib.sha256(b.read()).hexdigest(), p)
            with open(os.path.join(dest, "manifest-files.json")) as f:
                man = json.load(f)
            self.assertEqual(man["commit"], self.head)
            self.assertEqual(sorted(x["path"] for x in man["files"]), tree)
            clone = os.path.join(dest, "clone")
            subprocess.run(["git", "clone", "-q", os.path.join(dest, "sample.bundle"), clone], check=True)
            head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=clone, capture_output=True, text=True, check=True)
            self.assertEqual(head.stdout.strip(), self.head)
            got_db = os.path.join(dest, os.path.basename(self.kdb_path))
            with open(got_db, "rb") as f:
                raw = f.read()
            # no folder of the build machine: the checkout, the scratch folder that holds the index and
            # the knowledge database, the test sources (the math notes); the statistics tables included
            for d in (self.repo, os.path.realpath(self.tmp), os.path.realpath(os.path.dirname(SAMPLE))):
                self.assertNotIn(d.encode(), raw, d)
            a, b = sqlite3.connect(self.kdb_path), sqlite3.connect(got_db)
            try:
                self.assertEqual(b.execute("SELECT root FROM projects").fetchall(), [("",)])
                tables = a.execute("SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()
                virtual = [t for t, sql in tables if sql.upper().startswith("CREATE VIRTUAL")]
                for t, _ in tables:
                    if any(t.startswith(v + "_") for v in virtual):
                        continue  # a full-text index's own tables: merged in the copy
                    q = 'SELECT count(*) FROM "' + t + '"'
                    self.assertEqual(a.execute(q).fetchone(), b.execute(q).fetchone(), t)
                q = "SELECT path, text FROM files ORDER BY path"
                self.assertEqual(a.execute(q).fetchall(), b.execute(q).fetchall())
            finally:
                a.close()
                b.close()
            # a folder that is not empty is refused unless --force
            with self.assertRaises(ExportError) as cm:
                extract(out, dest, log=lambda m: None)
            self.assertIn("--force", str(cm.exception))
            extract(out, dest, log=lambda m: None, force=True)
        finally:
            shutil.rmtree(dest, ignore_errors=True)
        self.exports_are_safe()

    def exports_are_safe(self):
        # a crafted page cannot make lantern extract write through a symbolic link or write an entry
        # its manifest does not name; a name with quotes and markup is escaped in the page
        import io
        import zipfile
        from lantern.export import ExportError, export_tags, extract, make_exports, read_exports

        def page(entries, man_files):
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as z:
                z.writestr("manifest-files.json", json.dumps({"files": man_files}))
                for name, mode, data in entries:
                    zi = zipfile.ZipInfo(name)
                    zi.create_system = 3
                    zi.external_attr = mode << 16
                    z.writestr(zi, data)
            p = os.path.join(self.tmp, "crafted.html")
            with open(p, "w", encoding="utf-8") as f:
                f.write(export_tags([{"kind": "files", "name": "x.zip", "data": buf.getvalue()}]))
            return p

        def sha(b):
            return hashlib.sha256(b).hexdigest()

        outside = tempfile.mkdtemp(prefix="lantern-outside-")
        dest = tempfile.mkdtemp(prefix="lantern-extract-")
        try:
            link, evil = outside.encode(), b"pwned"
            crafted = page([("files/a", 0o120777, link), ("files/a/x", 0o100644, evil)],
                           [{"path": "a", "mode": "120000", "sha256": sha(link)}, {"path": "a/x", "sha256": sha(evil)}])
            with self.assertRaises(ExportError) as cm:
                extract(crafted, dest, log=lambda m: None)
            self.assertIn("symbolic link", str(cm.exception))
            self.assertEqual(os.listdir(outside), [])
            self.assertEqual(os.listdir(dest), [])
            # a link that ends outside the folder is not written, also when it gets there through
            # another link; the log lists it and the rest is written
            up, deep, via, ok, ab = b"../../x", b"../..", b"x/y/z/../../..", b"x/y", b"/etc/hosts"
            side = b"../manifest-files.json"  # inside the output folder but outside the extracted tree
            got, logs = os.path.join(dest, "links"), []
            extract(page([("files/l", 0o120777, up), ("files/x/y/z", 0o120777, deep), ("files/q", 0o120777, via),
                          ("files/r", 0o120777, ok), ("files/h", 0o120777, ab), ("files/o", 0o120777, side)],
                         [{"path": p, "mode": "120000", "sha256": sha(d)}
                          for p, d in (("l", up), ("x/y/z", deep), ("q", via), ("r", ok), ("h", ab), ("o", side))]),
                    got, log=logs.append)
            self.assertTrue(any("files/h, files/l, files/o, files/q" in m for m in logs), logs)
            for n in ("h", "l", "o", "q"):
                self.assertFalse(os.path.lexists(os.path.join(got, "files", n)), n)
            self.assertEqual(os.readlink(os.path.join(got, "files", "x", "y", "z")), "../..")
            self.assertEqual(os.readlink(os.path.join(got, "files", "r")), "x/y")
            # two names that differ only in case: on a disk that ignores case both are left out and
            # listed, the rest is written; on one that does not, all are written
            from lantern.export import _ignores_case
            got, logs = os.path.join(dest, "case"), []
            extract(page([("files/A", 0o100644, evil), ("files/a/b", 0o100644, evil), ("files/c", 0o100644, evil)],
                         [{"path": p, "sha256": sha(evil)} for p in ("A", "a/b", "c")]), got, log=logs.append)
            self.assertTrue(os.path.exists(os.path.join(got, "files", "c")))
            if _ignores_case(got):
                self.assertTrue(any("files/A, files/a/b" in m for m in logs), logs)
                self.assertEqual(sorted(os.listdir(os.path.join(got, "files"))), ["c"])
            else:
                self.assertTrue(os.path.exists(os.path.join(got, "files", "a", "b")))
                self.assertTrue(os.path.exists(os.path.join(got, "files", "A")))
            # an entry the manifest does not name, and one whose hash differs, are not written
            for man in ([], [{"path": "b", "sha256": sha(b"other")}]):
                with self.assertRaises(ExportError):
                    extract(page([("files/b", 0o100644, evil)], man), os.path.join(dest, "two"), log=lambda m: None)
                self.assertFalse(os.path.exists(os.path.join(dest, "two", "files", "b")))
            # quotes and markup in a name stay inside the attribute and come back unchanged
            name = 'x"><' + '/script><script>alert(1)<' + '/script>.zip'
            tags = export_tags([{"kind": "files", "name": name, "data": b"zz"}])
            self.assertEqual(tags.count("<script"), 1)
            p = os.path.join(self.tmp, "named.html")
            with open(p, "w", encoding="utf-8") as f:
                f.write(tags)
            self.assertEqual(read_exports(p)[0]["name"], name)
            # --snapshot takes the files only from the commit: without it, an error, not the working tree
            with self.assertRaises(ExportError) as cm:
                make_exports(self.kdb_path, ["files"], repo=outside, log=lambda m: None)
            self.assertIn("--snapshot-worktree", str(cm.exception))
            # a project that is a folder of a larger repository: only that folder, paths relative to
            # it; the working tree leaves out a page with exports and names the untracked files
            from lantern import export as X
            outer = os.path.join(outside, "outer")
            os.makedirs(os.path.join(outer, "proj", "src"))
            for rel, text in (("TOPSECRET.txt", "s"), ("proj/src/a.c", "int a;"), ("proj/README", "r")):
                with open(os.path.join(outer, rel), "w") as f:
                    f.write(text)
            git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", outer]
            subprocess.run(git + ["init", "-q"], check=True)
            subprocess.run(git + ["add", "-A"], check=True)
            subprocess.run(git + ["commit", "-qm", "x"], check=True)
            proj = os.path.join(outer, "proj")
            self.assertEqual([t[0] for t in X._tree(proj, "HEAD", X._prefix(proj))], ["README", "src/a.c"])
            # --snapshot-git from the folder: the bundle is fetched from the repository's top level
            outer_head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=outer, capture_output=True, text=True,
                                        check=True).stdout.strip()
            self.assertTrue(X._bundle(proj, outer_head, X._Budget(50)).startswith(b"# v"))
            # --snapshot-git from a shallow clone stops before any work and says how to get the history
            shallow = os.path.join(outside, "shallow")
            subprocess.run(["git", "clone", "-q", "--depth", "1", "file://" + self.repo, shallow], check=True)
            with self.assertRaises(ExportError) as cm:
                make_exports(self.kdb_path, ["history"], repo=shallow, log=lambda m: None)
            self.assertIn("git fetch --unshallow", str(cm.exception))
            # an absolute path in the database's own records becomes a file name, spaces and file:// included
            self.assertEqual([X._no_abs(v) for v in ("/a b/idx dir/s.index.sqlite", "file:///k dir/n.pdf", "rel/x", "")],
                             ["s.index.sqlite", "n.pdf", "rel/x", ""])
            self.assertEqual(json.loads(X._no_abs('{"source": "/My Projects/p/lantern.toml", "n": 1}')),
                             {"source": "lantern.toml", "n": 1})
            with open(os.path.join(proj, "old.html"), "w") as f:
                f.write(tags)
            with open(os.path.join(proj, "new.txt"), "w") as f:
                f.write("n")
            items, _, untracked = X._worktree(proj, [])
            self.assertEqual([t[0] for t in items], ["README", "new.txt", "src/a.c"])
            self.assertEqual(untracked, ["new.txt"])
        finally:
            shutil.rmtree(outside, ignore_errors=True)
            shutil.rmtree(dest, ignore_errors=True)

    def test_build_is_deterministic(self):
        # the same database gives a byte-identical page, with and without the exports
        for kw in ({}, {"exports": ["files", "history", "database"]}):
            _, a, _, _ = self.build_page("det-a.html", dot=False, render_math=False, **kw)
            _, b, _, _ = self.build_page("det-b.html", dot=False, render_math=False, **kw)
            self.assertEqual(a, b)

    def test_exports_cap_and_absence(self):
        from lantern.export import ExportError

        with self.assertRaises(ExportError) as cm:
            self.build_page("cap.html", dot=False, render_math=False, exports=["database"], max_mb=0.001)
        self.assertIn("MB", str(cm.exception))
        self.assertIn("--snapshot-max-mb", str(cm.exception))
        _, html, _, _ = self.build_page("none.html", dot=False, render_math=False)
        self.assertNotIn('<script type="application/x-lantern-export"', html)

    def test_code_tag_and_root_left_out(self):
        from lantern.build import _drop_root, code_tag_re
        self.assertEqual(code_tag_re("IM").findall("x // [IM a.b:c-d] [EQ e]"), ["a.b:c-d"])
        self.assertEqual(code_tag_re().findall("x // [IM a.b:c-d]"), [])  # no code tag unless [math] sets one
        self.assertEqual(code_tag_re("EQ").findall("x // [IM a] [EQ e.f]"), ["e.f"])
        d = {"text": "/r/x/a.cpp", "n": ["(lambda at /r/x/a.cpp:3)"], "k": {"v": "/r/x/b"}}
        self.assertEqual(_drop_root(d, "/r/x/"), {"text": "/r/x/a.cpp", "n": ["(lambda at a.cpp:3)"], "k": {"v": "b"}})
        # the bare root, the dash Graphviz escapes, and a longer name that only starts like the root
        s = ["under /r/a-b.", "<text>/r/a&#45;b/c.h</text>", "/r/a-bc/d"]
        self.assertEqual(_drop_root(s, "/r/a-b"), ["under ..", "<text>c.h</text>", "/r/a-bc/d"])
        # a short root is taken out only where a path starts: URLs and neighbouring paths stay
        for root, text, want in (("/leveldb", "see https://github.com/google/leveldb", None),
                                 ("/src", "/usr/src/lib", None), ("/home/u/leveldb", "/home/u/leveldb.old/a", None),
                                 ("/home/u/leveldb", "/home/u/leveldb-build/cc.json", None),
                                 ("/src", "file:///src/notes.pdf", None), ("/src", "at /src/a.c:3", "at a.c:3"),
                                 ("/src", "(lambda at /src/a.c:3)", "(lambda at a.c:3)")):
            self.assertEqual(_drop_root(text, root), want or text, (root, text))
        # Other files under a top concept with files of its own is not a mix the knowledge made
        from lantern.build import Content
        w = []
        Content({"concepts": [{"id": "a", "members": ["src/a.py"]}]}, {"src/a.py", "src/b.py"}, w.append)
        self.assertFalse([m for m in w if "both sub-concepts and files" in m], w)
        # a title that holds a placeholder of the template stays text
        from lantern.build import render_page
        page = render_page({"project": {"title": "T /*DATA*/ /*JS*/ <!--TITLE--> T"}})
        self.assertIn("<title>T /*DATA*/ /*JS*/ &lt;!--TITLE--&gt; T | Lantern</title>", page)
        self.assertIn('<script id="lantern-data" type="application/json">{"project"', page)

    def test_build_page_without_tools(self):
        data, html, out, log = self.build_page("plain.html", dot=False, render_math=False)
        self.assertEqual(page_data(html)["project"]["commit"], self.head)
        # core page (CSS, viewer.js, data) carries zero remote URLs; bundled opt-in assistant.js loads zero remote assets
        core_html = html.split("\n/* lantern-assistant */\n", 1)[0]
        self.assertNotIn("http://", core_html.replace("http://www.w3.org", ""))
        self.assertNotIn("https://", core_html)
        self.assertIsNone(re.search(r'<(?:script|link|img|iframe)\b[^>]*\b(?:src|href)\s*=\s*["\']https?://|url\(\s*["\']?https?://', html, re.I))
        # the absolute path of the checkout stays out of the page unless --keep-root asks for it
        root = os.path.realpath(self.repo)
        self.assertNotIn(root, html)
        self.assertNotIn("root", page_data(html)["project"])
        _, kept, _, _ = self.build_page("kept.html", dot=False, render_math=False, keep_root=True)
        self.assertEqual(os.path.realpath(page_data(kept)["project"]["root"]), root)
        # the concept tree: three roots, files only in leaf concepts
        self.assertEqual(data["roots"], ["inputs", "system", "outputs"])
        self.assertEqual(data["concepts"]["system"]["children"], ["app", "geometry"])
        self.assertEqual(data["concepts"]["geometry.area"]["members"], ["src/shape.cpp"])
        # no Graphviz: lists, and a warning that says so
        self.assertTrue(all(v.get("svg") is None for v in data["views"].values()))
        self.assertTrue(any("Graphviz" in w for w in data["warnings"]))
        # the app concept calls into geometry: an edge in the system view with the flow label and counts
        sysv = data["views"]["c/system"]
        link = [l for l in sysv["links"] if l.get("from") == "app" and l.get("to") == "geometry"]
        self.assertEqual(link[0]["flows"], ["a list of shapes"])
        self.assertGreater(link[0]["calls"], 0)
        # inside geometry, the calls from main are listed under the diagram ("Used by"), not drawn
        stubs = [l for l in data["views"]["c/geometry"]["links"] if l.get("stub") == "in"]
        self.assertTrue(any(l["outer"] == "app" for l in stubs))
        self.assertTrue(any(s["href"] == "#c/app" for s in data["views"]["c/geometry"]["ends"]["usedby"]))
        self.assertFalse(any(n.get("style") == "stub" for n in data["views"]["c/geometry"]["nodes"]))
        # explanations, stale flags, unindexed members as text
        files = {f["path"]: f for f in data["files"]}
        self.assertEqual(files["src/main.cpp"].get("stale"), 1)
        self.assertNotIn("stale", files["src/shape.cpp"])
        self.assertTrue(files["README.md"]["unindexed"])
        # analogies never reach the page
        self.assertNotIn("An empty order form", html)
        self.assertNotIn("analogy", data["concepts"]["inputs"])
        self.assertIn("adds up the areas", files["README.md"]["text"])
        syms = {s["q"]: s for s in data["symbols"].values()}
        self.assertEqual(syms["geo::total_area"]["p"], "Adds up the areas of all shapes.")
        self.assertEqual(syms["main"].get("stale"), 1)
        self.assertIn("geometry.shape:area", syms["geo::Circle::area"]["m"])  # from anchors.tsv
        # math: the label cited in the code comment is collected, shown as LaTeX without rendering
        eq = data["math"]["geometry.shape:area"]
        self.assertIn("pi r^2", eq["tex"])
        self.assertNotIn("img", eq)
        self.assertEqual((eq["number"], eq["dest"]), ("1", "equation.1.1"))
        self.assertEqual(data["math"]["geometry.shape"]["kind"], "section")
        # the structure: every file in one layer, the views, outside libraries and the layer break
        self.assertEqual(data["layer_order"], ["program", "types", "formulas", "external", "docs"])
        self.assertEqual(files["src/shape.cpp"]["layer"], "formulas")
        self.assertEqual(files["README.md"]["layer"], "docs")
        self.assertIn("L", data["views"])
        self.assertTrue(all("l/" + l in data["views"] for l in data["layer_order"]))
        brk = [(b["from"], b["to"]) for b in data["layer_breaks"]]
        self.assertIn(("src/shape.cpp", "include/geo/shape.hpp"), brk)
        self.assertTrue(all(data["layers"][b["lfrom"]]["order"] > data["layers"][b["lto"]]["order"] for b in data["layer_breaks"]))
        self.assertEqual(data["ext_use"]["src/main.cpp"], {"external": ["C library"]})
        self.assertEqual(data["ext_use"]["include/geo/shape.hpp"], {"external": ["Containers"]})
        top = data["views"]["L"]
        red = [e for e in top["edges"] if e.get("brk")]
        self.assertEqual(len(red), 1)
        self.assertTrue(any(n.get("brk") for n in data["views"]["l/formulas"]["nodes"]))

    def test_catch2_names(self):
        lines = ['TEST_CASE("Blasius \\"similarity\\" solution", "[blasius][slow]") {',
                 'TEST_CASE_METHOD(Fixture,', '                 "with a fixture") {']
        self.assertEqual(catch2_name("CATCH2_INTERNAL_TEST_0", lines, 1), 'Blasius "similarity" solution [blasius][slow]')
        self.assertEqual(catch2_name("CATCH2_INTERNAL_TEST_3", lines, 2), "with a fixture")
        self.assertIsNone(catch2_name("solve", lines, 1))

    @unittest.skipUnless(NODE, "node is not installed")
    def test_page_script(self):
        _, html, out, _ = self.build_page("script.html", dot=False, render_math=False)
        js = html.split("<script>")[-1].split("</script>")[0]
        path = os.path.join(self.tmp, "viewer.js")
        with open(path, "w", encoding="utf-8") as f:
            f.write(js)
        subprocess.run([NODE, "--check", path], check=True, capture_output=True)
        r = subprocess.run([NODE, os.path.join(HERE, "viewer_smoke.js"), out], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(json.loads(r.stdout)["empty"], [])

    @unittest.skipUnless(DOT and LATEX, "needs Graphviz dot and latex")
    def test_build_page_with_tools(self):
        data, html, _, log = self.build_page("full.html", dot=DOT, texbin=TEXBIN)
        svg = data["views"]["c/geometry"]["svg"]
        self.assertTrue(svg.startswith("<svg"))
        self.assertNotIn('href="#c/app"', svg)  # links that leave the level are listed, not drawn
        self.assertIn('href="#c/geometry.area"', svg)
        # dark mode: the build writes theme variables, not colours, into a diagram, and gives every
        # text a fill (Graphviz leaves black text without one)
        svgs = [v["svg"] for v in data["views"].values() if v.get("svg")]
        self.assertTrue(any("var(--g-" in s for s in svgs))
        self.assertEqual({c for s in svgs for c in re.findall(r'(?:fill|stroke)="(#[0-9a-fA-F]{3,6}|black)"', s)}, set())
        self.assertFalse([t for s in svgs for t in re.findall(r"<text\b[^>]*>", s) if " fill=" not in t])
        self.assertIn("--g-ink:", html)
        self.assertNotIn("invert(.92)", html)
        area = data["math"]["geometry.shape:area"]
        # a breakable equation comes as pieces, each its own image on the baseline
        imgs = [p["img"] for p in area["pieces"]] if area.get("pieces") else [area["img"]]
        self.assertTrue(imgs and all(i.startswith("data:image/svg+xml,") for i in imgs))
        broken = data["math"]["geometry.shape:broken"]
        self.assertNotIn("img", broken)  # did not render: the LaTeX source stays
        self.assertIn("undefinedmacro", broken["tex"])
        # cached: a second build renders nothing
        log2 = []
        build(self.kdb_path, os.path.join(self.tmp, "again.html"), cache_dir=os.path.join(self.tmp, "cache"),
              dot=DOT, texbin=TEXBIN, log=log2.append)
        self.assertFalse(any("rendering" in m for m in log2))

    # ------------------------------------------------------------------------------------------
    # knowledge files and the knowledge database

    def test_knowledge_roundtrip(self):
        parts = K.read_dir(self.knowledge)
        content = K.join(parts)
        self.assertEqual(K.join(K.split(content)), content)
        self.assertEqual(set(parts), {"project.json", "concepts.json", "layers.json",
                                      "files/src/main.cpp.json", "files/src/shape.cpp.json"})
        self.assertEqual(content["symbols"]["geo::total_area"]["file"], "src/shape.cpp")  # implied by its file
        for kind, target, item in K.items(content):
            self.assertIn("reviewed", item[K.PROV], target)
            self.assertTrue(item[K.PROV]["generated_by"]["model"], target)

    def test_knowledge_db(self):
        k = sqlite3.connect(self.kdb_path)
        one = lambda sql, *a: k.execute(sql, a).fetchone()
        # the index tables come along, one commit, the plugin's facts renamed
        self.assertEqual(one("SELECT COUNT(*) FROM symbols")[0], self.counts["symbols"])
        self.assertEqual(one("SELECT COUNT(*) FROM commits")[0], 1)
        self.assertGreater(one("SELECT COUNT(*) FROM plugin_facts")[0], 0)
        self.assertEqual(one("SELECT COUNT(*) FROM facts WHERE source != 'knowledge'")[0],
                         one("SELECT COUNT(*) FROM plugin_facts")[0])
        self.assertEqual(one("SELECT COUNT(*) FROM concepts")[0], 7)
        self.assertEqual(one("SELECT path FROM concept_members WHERE concept_id='geometry.area'")[0], "src/shape.cpp")
        self.assertEqual(one("SELECT COUNT(*) FROM regions WHERE path='src/shape.cpp'")[0], 4)
        self.assertEqual(one("SELECT text IS NOT NULL FROM extra_files WHERE path='README.md'")[0], 1)
        # provenance on every item; none reviewed
        self.assertEqual(one("SELECT COUNT(*) FROM provenance")[0], 24)
        self.assertEqual(one("SELECT COUNT(*) FROM unreviewed_items")[0], 24)
        # views: main.cpp's note and main's note are stale (sample written that way); regions are not
        stale = {r[0] for r in k.execute("SELECT target FROM stale_items")}
        self.assertIn("file:src/main.cpp", stale)
        self.assertIn("symbol:main@src/main.cpp", stale)
        self.assertFalse(any(t.startswith("region:") for t in stale))
        nofn = {r[0] for r in k.execute("SELECT qualified_name FROM functions_without_regions")}
        self.assertIn("geo::Circle::area", nofn)
        self.assertNotIn("geo::total_area", nofn)
        # links: the [[reference]] and the backticked name in the regions resolve to stable ids
        links = {(r[1], r[2], r[3]) for r in k.execute("SELECT * FROM links")}
        self.assertIn(("geo::total_area", "symbol:geo::total_area@src/shape.cpp", "ref"), links)
        self.assertIn(("twice", "symbol:geo::twice@include/geo/shape.hpp", "auto"), links)
        self.assertEqual(one("SELECT COUNT(*) FROM unresolved_links")[0], 0)
        # math: labels from the .tex, numbers from the .aux, [IM] tags from the code
        self.assertEqual(one("SELECT kind FROM math_labels WHERE label='geometry.shape:area'")[0], "equation")
        self.assertEqual(one("SELECT number FROM math_aux WHERE label='geometry.shape:area'")[0], "1")
        self.assertEqual(one("SELECT path FROM im_tags WHERE label='geometry.shape:area'")[0], "src/shape.cpp")
        # full-text search over notes, regions, math and code
        hits = {r[0] for r in k.execute("SELECT target FROM search WHERE search MATCH 'running'")}
        self.assertIn("region:src/shape.cpp:9-10", hits)
        hits = {r[0] for r in k.execute("SELECT target FROM search WHERE search MATCH 'GEO_SCALE'")}
        self.assertIn("file:src/shape.cpp", hits)
        k.close()

    def test_check(self):
        out = []
        errors = check(self.knowledge, self.db_path, self.repo, SAMPLE_MATH, log=out.append)
        # the sample's stale notes are reported; nothing else is wrong
        self.assertTrue(errors)
        self.assertTrue(all("sha256 does not match" in e or "incomplete" in e for e in errors), errors)
        # the sample keeps one analogy: a warning, not an error
        self.assertIn("warning: concept:inputs: non-empty analogy (never shown; write the point into plain instead)", out)

    def test_reanchor(self):
        tmp = tempfile.mkdtemp(prefix="lantern-reanchor-")
        try:
            repo = os.path.join(tmp, "sample")
            shutil.copytree(self.repo, repo)
            path = os.path.join(repo, "src", "shape.cpp")
            with open(path) as f:
                lines = f.read().split("\n")
            # a tag above the function and one inside the loop: everything below moves
            lines.insert(10, "        // [IM geometry.shape:area]")
            lines.insert(7, "// [IM geometry.shape]")
            with open(path, "w") as f:
                f.write("\n".join(lines))
            git(repo, "commit", "-q", "-am", "tags")
            kdir = os.path.join(repo, "docs", "lantern")
            out = []
            rep = reanchor(kdir, repo, write=True, log=out.append, today="2026-12-04")
            self.assertEqual(rep["failed"], [])
            # the start section and the return move as they are; the function and the loop take the tag in
            self.assertEqual((rep["exact"], rep["comments"]), (2, 2))
            regs = K.load(kdir)["regions"]["src/shape.cpp"]
            self.assertEqual([r["lines"] for r in regs], [[10, 17], [10, 11], [12, 15], [16, 17]])
            self.assertEqual(regs[2]["provenance"]["reanchored"]["from"], [11, 13])
            self.assertEqual(regs[2]["provenance"]["reanchored"]["method"], "comments")
            # a moved region holds only its new region:<path>:<a>-<b> input, so fill keeps updating it
            self.assertEqual([[k for k in (r.get("provenance") or {}).get("inputs") or {} if k.startswith("region:")]
                              for r in regs if (r.get("provenance") or {}).get("reanchored")],
                             [[K.region_target("src/shape.cpp", r)] for r in regs if (r.get("provenance") or {}).get("reanchored")])
            # the moved regions pass the checks (hashes, partition)
            db = os.path.join(tmp, "i.sqlite")
            run_index(repo, None, db, log=lambda m: None)
            errs = []
            check(kdir, db, repo, SAMPLE_MATH, log=errs.append)
            self.assertFalse([e for e in errs if e.startswith("ERROR regions")], errs)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_reanchor_citations(self):
        """Each line citation has its own record of the cited text (lantern stamp writes it). reanchor and check
        never move a citation: one whose lines with their neighbours are not where they were recorded (or were
        not unique then or now) is reported with the reason, and the agent fixes it. Stable after the first
        run; nothing depends on another citation; no citation is ever silently on the wrong code."""
        from lantern.citations import line_citations
        from lantern.reanchor import stamp

        A1 = "int f() {\n  a();\n}\n\nint g() {\n  b();\n}\n"
        INC = "#include <x>\n" + A1  # every line one down
        X1 = "void f() {\n  init();\n}\nvoid g() {\n  init();\n  run();\n}\n"
        tmp = tempfile.mkdtemp(prefix="lantern-cite-")
        stamped_log = []
        index = os.path.join(tmp, "i.db")
        db = sqlite3.connect(index)
        db.executescript("CREATE TABLE commits(id INTEGER); CREATE TABLE files(id INTEGER, path TEXT, sha256 TEXT, "
                         "commit_id INTEGER); CREATE TABLE symbols(qualified_name TEXT, file_id INTEGER, start_line "
                         "INT, end_line INT, is_defined INT, commit_id INT); INSERT INTO commits VALUES(1);")
        db.close()

        def H(s):
            return hashlib.sha256(s.encode()).hexdigest()

        def commit(repo, files):
            for p, t in files.items():
                with open(os.path.join(repo, p), "w") as f:
                    f.write(t)
            git(repo, "add", "-A")
            git(repo, "-c", "user.name=x", "-c", "user.email=x@y", "commit", "-qm", "c")

        def case(name, v1, notes, concepts=None, stamped=True, inputs=None):
            repo, kdir = os.path.join(tmp, name), os.path.join(tmp, name + "-k")
            os.makedirs(repo)
            git(repo, "init", "-q")
            commit(repo, dict({"c.cc": "x\n"}, **v1))
            parts = {"project.json": {"format": 1, "project": {"title": "t", "plain": "t"}}}
            for p, t in notes.items():
                parts[f"files/{p}.json"] = {"path": p, "note": {"plain": t, "sha256": H(dict({"c.cc": "x\n"}, **v1)[p])}}
                if inputs:
                    parts[f"files/{p}.json"]["note"]["provenance"] = {"inputs": dict(inputs)}
            if concepts:
                parts["concepts.json"] = concepts
            K.write_dir(parts, kdir)
            if stamped:
                stamp(kdir, repo, index, log=stamped_log.append)
            return repo, kdir

        def edit(kdir, path, old, new):
            d = K.read_dir(kdir)[f"files/{path}.json"]
            d["note"]["plain"] = d["note"]["plain"].replace(old, new)
            K.write_dir({f"files/{path}.json": d}, kdir)

        def runs(repo, kdir):
            seen = []
            for _ in range(3):
                rep = reanchor(kdir, repo, log=lambda m: None, today="2026-12-05")
                seen.append((json.dumps(K.read_dir(kdir), sort_keys=True),
                             sorted((t, c, why.split(":")[0]) for t, c, why in rep["citations_reported"])))
            self.assertEqual(seen[1], seen[2])  # nothing changes after the first run
            self.assertEqual(seen[0], seen[1])
            data = K.read_dir(kdir)
            return {k[6:-5]: v["note"]["plain"] for k, v in data.items() if k.startswith("files/")}, seen[0][1], data

        try:
            # A2: the cited line's function is deleted; the same text now sits on another function's line
            repo, k = case("a2", {"a.cc": X1}, {"c.cc": "f calls [[a.cc:2]]"})
            commit(repo, {"a.cc": X1.split("}\n", 1)[1]})
            got, bad, _ = runs(repo, k)
            self.assertEqual(got["c.cc"], "f calls [[a.cc:2]]")
            self.assertEqual(bad, [("file:c.cc", "a.cc:2", "the lines around the cited text changed (the text is at a.cc")])
            # A3: the closing brace of a deleted function
            repo, k = case("a3", {"a.cc": A1}, {"c.cc": "f ends at [[a.cc:3]]"})
            commit(repo, {"a.cc": "int g() {\n  b();\n}\n"})
            got, bad, _ = runs(repo, k)
            self.assertEqual((got["c.cc"], [x[:2] for x in bad]), ("f ends at [[a.cc:3]]", [("file:c.cc", "a.cc:3")]))
            # C: a citation added after the file changed, against the current file, then stamp; the old one moves
            repo, k = case("c", {"a.cc": A1}, {"c.cc": "g at [[a.cc:5-7]]"})
            commit(repo, {"a.cc": INC})
            edit(k, "c.cc", "]]", "]] and f at [[a.cc:2-4]]")
            stamp(k, repo, index, log=lambda m: None)
            got, bad, _ = runs(repo, k)
            self.assertEqual((got["c.cc"], bad), ("g at [[a.cc:5-7]] and f at [[a.cc:2-4]]",
                                                  [("file:c.cc", "a.cc:5-7", "the record at a.cc")]))  # text and file changed
            # C2: the agent fixes a citation by hand and stamps: the old record goes, the new one is checked
            repo, k = case("c2", {"a.cc": A1}, {"c.cc": "g at [[a.cc:5-7]]"})
            commit(repo, {"a.cc": INC})
            edit(k, "c.cc", "5-7", "6-8")
            stamp(k, repo, index, log=lambda m: None)
            got, bad, data = runs(repo, k)
            self.assertEqual((got["c.cc"], bad), ("g at [[a.cc:6-8]]", []))
            self.assertEqual(sorted(data["files/c.cc.json"]["note"]["provenance"]["inputs"]), ["cite-file:a.cc", "cite-ok", "cite-own", "cite-text", "cite:a.cc:6-8"])
            # P: one citation's line changed, the other moves on its own; after the fix both hold
            repo, k = case("p", {"a.cc": A1}, {"c.cc": "f [[a.cc:2]] and g [[a.cc:6]]"})
            commit(repo, {"a.cc": INC.replace("a();", "a(1);")})
            got, bad, _ = runs(repo, k)
            self.assertEqual((got["c.cc"], bad), ("f [[a.cc:2]] and g [[a.cc:6]]", [
                ("file:c.cc", "a.cc:2", "the cited text is no longer in the file (changed or deleted)"),
                ("file:c.cc", "a.cc:6", "the cited lines with their neighbours are now at a.cc")]))
            edit(k, "c.cc", "[[a.cc:2]]", "[[a.cc:3]]")
            edit(k, "c.cc", "[[a.cc:6]]", "[[a.cc:7]]")
            stamp(k, repo, index, log=lambda m: None)
            got, bad, _ = runs(repo, k)
            self.assertEqual((got["c.cc"], bad), ("f [[a.cc:3]] and g [[a.cc:7]]", []))
            # M2: knowledge written before records existed: reported, never moved by guess
            repo, k = case("m2", {"a.cc": A1}, {"c.cc": "g at [[a.cc:5-7]]"}, stamped=False)
            commit(repo, {"a.cc": INC})
            got, bad, _ = runs(repo, k)
            self.assertEqual((got["c.cc"], bad), ("g at [[a.cc:5-7]]", [("file:c.cc", "a.cc:5-7", "no record of the cited text")]))
            # OWN: a file note citing its own file; its own sha256 refresh is separate from its citations
            repo, k = case("own", {"a.cc": A1}, {"a.cc": "g [[a.cc:5-7]] and [[a.cc:40]]"})
            commit(repo, {"a.cc": "// c\n" + A1})
            got, bad, data = runs(repo, k)
            self.assertEqual((got["a.cc"], [x[:2] for x in bad]), ("g [[a.cc:5-7]] and [[a.cc:40]]",
                                                                   [("file:a.cc", "a.cc:40"), ("file:a.cc", "a.cc:5-7")]))
            self.assertEqual(data["files/a.cc.json"]["note"]["sha256"], H("// c\n" + A1))
            # KINDS: only line citations are recorded and moved, written as the resolver reads them
            repo, k = case("kinds", {"a.cc": A1}, {"c.cc": "[[eq:12]] [[commit:1234567]] [[record:5]] [[calls:f]] "
                                                           "[[doc:README.md#a]] [[a.cc:5 ]] [[a.cc:5-7 | g]] [[f@a.cc]]"})
            commit(repo, {"a.cc": "// c\n" + A1})
            got, bad, data = runs(repo, k)
            self.assertEqual(got["c.cc"], "[[eq:12]] [[commit:1234567]] [[record:5]] [[calls:f]] [[doc:README.md#a]] "
                                          "[[a.cc:5 ]] [[a.cc:5-7 | g]] [[f@a.cc]]")
            self.assertEqual((bad, sorted(data["files/c.cc.json"]["note"]["provenance"]["inputs"])),
                             ([("file:c.cc", "a.cc:5 ", "the cited lines with their neighbours are now at a.cc"), ("file:c.cc", "a.cc:5-7 | g", "the cited lines with their neighbours are now at a.cc")],
                              ["cite-file:a.cc", "cite-ok", "cite-own", "cite-text", "cite:a.cc:5-5", "cite:a.cc:5-7"]))
            # concept titles and flow labels carry citations too
            repo, k = case("flow", {"a.cc": A1}, {}, concepts={
                "concepts": [{"id": "k", "title": "K [[a.cc:2]]", "plain": "see [[a.cc:5-7]]"}],
                "flows": [{"from": "k", "to": "k", "label": "via [[a.cc:6]]"}]})
            commit(repo, {"a.cc": INC})
            _, bad, data = runs(repo, k)
            c = data["concepts.json"]
            self.assertEqual((c["concepts"][0]["title"], c["concepts"][0]["plain"], c["flows"][0]["label"], len(bad)),
                             ("K [[a.cc:2]]", "see [[a.cc:5-7]]", "via [[a.cc:6]]", 3))
            self.assertTrue(all(why == "the cited lines with their neighbours are now at a.cc" for _, _, why in bad), bad)
            # D1 to D3: the cited lines with their neighbours occur twice when stamped (two identical
            # functions): never passed or moved, whatever happens later; stamp says so when it records
            DUP = "int f() {\n  init();\n  return 0;\n}\nint g() {\n  init();\n  return 0;\n}\n"
            G = DUP.split("}\n", 1)[1]
            for name, v2 in (("d1", DUP.replace("  return 0;", "  // done\n  return 0;", 1)), ("d2", G),
                             ("d3", "#include <a>\n#include <b>\n" + G)):
                del stamped_log[:]
                repo, k = case(name, {"a.cc": DUP}, {"c.cc": "f returns at [[a.cc:3]]"})
                self.assertTrue(any("ambiguous" in m and "a.cc:7" in m for m in stamped_log), stamped_log)
                commit(repo, {"a.cc": v2})
                got, bad, _ = runs(repo, k)
                self.assertEqual((got["c.cc"], bad), ("f returns at [[a.cc:3]]", [(
                    "file:c.cc", "a.cc:3", "the cited lines with their neighbours occurred 2 times when recorded, so "
                    "the citation cannot be checked")]), name)
            # X/Y: X's lines move to where Y was cited and Y's lines are deleted: X does not take Y's record
            XY = "a\nX1\nX2\nb\nc\nY1\nY2\nd\n"
            repo, k = case("xy", {"a.cc": XY}, {"c.cc": "X at [[a.cc:2-3]] and Y at [[a.cc:6-7]]"})
            commit(repo, {"a.cc": "n1\nn2\nn3\nn4\na\nX1\nX2\nb\nc\nd\n"})
            got, bad, _ = runs(repo, k)
            self.assertEqual((got["c.cc"], [x[:2] for x in bad]), ("X at [[a.cc:2-3]] and Y at [[a.cc:6-7]]",
                                                                   [("file:c.cc", "a.cc:2-3"), ("file:c.cc", "a.cc:6-7")]))
            # the agent drops Y and points X at 6-7, the range Y's record still holds: stamp keeps that record
            # and says it cannot be taken as this citation's (never re-recorded silently); the agent deletes it as told
            edit(k, "c.cc", " and Y at [[a.cc:6-7]]", "")
            edit(k, "c.cc", "2-3", "6-7")
            del stamped_log[:]
            stamp(k, repo, index, log=stamped_log.append)
            self.assertTrue(any("cannot be taken as this citation's" in m for m in stamped_log), stamped_log)
            got, bad, data = runs(repo, k)
            self.assertEqual([x[:2] for x in bad], [("file:c.cc", "a.cc:6-7")])
            d = data["files/c.cc.json"]
            del d["note"]["provenance"]["inputs"]["cite:a.cc:6-7"]
            K.write_dir({"files/c.cc.json": d}, k)
            stamp(k, repo, index, log=lambda m: None)
            got, bad, _ = runs(repo, k)
            self.assertEqual((got["c.cc"], bad), ("X at [[a.cc:6-7]]", []))
            # M1: an earlier lantern's file:<path> record that no longer matches the file: stamp does not
            # record the citation (it may predate the change) until the agent checks it and removes the record
            del stamped_log[:]
            repo, k = case("m1", {"a.cc": A1}, {"c.cc": "g at [[a.cc:5-7]]"}, stamped=False, inputs={"file:a.cc": H(A1)})
            commit(repo, {"a.cc": INC})
            stamp(k, repo, index, log=stamped_log.append)
            self.assertTrue(any("changed since this was written" in m for m in stamped_log), stamped_log)
            got, bad, data = runs(repo, k)
            self.assertEqual((got["c.cc"], [x[:2] for x in bad]), ("g at [[a.cc:5-7]]", [("file:c.cc", "a.cc:5-7")]))
            self.assertEqual(sorted(data["files/c.cc.json"]["note"]["provenance"]["inputs"]), ["cite-file:a.cc", "cite-ok", "cite-own", "cite-text", "file:a.cc"])
            edit(k, "c.cc", "5-7", "6-8")
            d = K.read_dir(k)["files/c.cc.json"]
            del d["note"]["provenance"]["inputs"]["file:a.cc"]
            K.write_dir({"files/c.cc.json": d}, k)
            stamp(k, repo, index, log=lambda m: None)
            got, bad, data = runs(repo, k)
            self.assertEqual((got["c.cc"], bad, sorted(data["files/c.cc.json"]["note"]["provenance"]["inputs"])),
                             ("g at [[a.cc:6-8]]", [], ["cite-file:a.cc", "cite-ok", "cite-own", "cite-text", "cite:a.cc:6-8"]))
            # an earlier record that still matches the file: the citation is recorded and the old record dropped
            repo, k = case("m1b", {"a.cc": A1}, {"c.cc": "g at [[a.cc:5-7]]"}, inputs={"file:a.cc": H(A1)})
            self.assertEqual(sorted(K.read_dir(k)["files/c.cc.json"]["note"]["provenance"]["inputs"]), ["cite-file:a.cc", "cite-ok", "cite-own", "cite-text", "cite:a.cc:5-7"])
            # E1: lines at the file's start whose text ends up at its end are never taken for each other
            repo, k = case("e1", {"a.cc": "import os\nimport sys\n\ndef f():\n    return 1\n"}, {"c.cc": "imports [[a.cc:1-2]]"})
            commit(repo, {"a.cc": "def f():\n    return 1\n\nimport os\nimport sys\n"})
            got, bad, _ = runs(repo, k)
            self.assertEqual((got["c.cc"], [x[:2] for x in bad]), ("imports [[a.cc:1-2]]", [("file:c.cc", "a.cc:1-2")]))
            repo, k = case("e2", {"a.cc": "A\nB\nC"}, {"c.cc": "first [[a.cc:1]]"})
            commit(repo, {"a.cc": "Q\nR\nS\nA\nB"})
            got, bad, _ = runs(repo, k)
            self.assertEqual((got["c.cc"], [x[:2] for x in bad]), ("first [[a.cc:1]]", [("file:c.cc", "a.cc:1")]))
            # a two-line file: its first line is not ambiguous, and it checks
            del stamped_log[:]
            repo, k = case("e3", {"a.cc": "s1\ns2"}, {"c.cc": "first [[a.cc:1]]"})
            self.assertFalse([m for m in stamped_log if "ambiguous" in m], stamped_log)
            self.assertEqual(runs(repo, k)[1], [])
            # R: the agent reuses a cited range for new text after the code changed: stamp keeps the old
            # record and says so; check and reanchor report it; nothing is moved onto the old code
            repo, k = case("r", {"a.cc": "a\ninit0\ninit1\nb\nc\nd\ne\nf\n"}, {"c.cc": "init at [[a.cc:2-3]]"})
            commit(repo, {"a.cc": "a\nclean0\nclean1\nb\nc\na\ninit0\ninit1\nb\n"})
            edit(k, "c.cc", "init at", "cleanup at")
            del stamped_log[:]
            stamp(k, repo, index, log=stamped_log.append)
            self.assertTrue(any("cannot be taken as this citation's" in m for m in stamped_log), stamped_log)
            got, bad, _ = runs(repo, k)
            self.assertEqual((got["c.cc"], [x[:2] for x in bad]), ("cleanup at [[a.cc:2-3]]", [("file:c.cc", "a.cc:2-3")]))
            # H1: two citations swap ranges after the code moved. The first suggestions are right (the text is as
            # stamped); once the agent has edited the citations, a record at a range may be the other citation's,
            # so no place is suggested: the agent checks against the file and deletes the record
            HX = "h\nX\nm\nY\nt\n"
            repo, k = case("h1", {"a.cc": HX}, {"c.cc": "X [[a.cc:2]] and Y [[a.cc:4]]"})
            commit(repo, {"a.cc": "n1\nn2\n" + HX})
            got, bad, _ = runs(repo, k)
            self.assertEqual(bad, [("file:c.cc", "a.cc:2", "the cited lines with their neighbours are now at a.cc"), ("file:c.cc", "a.cc:4", "the cited lines with their neighbours are now at a.cc")])
            edit(k, "c.cc", "[[a.cc:4]]", "[[a.cc:6]]")
            edit(k, "c.cc", "[[a.cc:2]]", "[[a.cc:4]]")
            stamp(k, repo, index, log=lambda m: None)
            got, bad, data = runs(repo, k)
            self.assertEqual([x[:2] for x in bad], [("file:c.cc", "a.cc:4")])
            self.assertEqual(bad[0][2], "the record at a.cc", bad)
            d = data["files/c.cc.json"]
            del d["note"]["provenance"]["inputs"]["cite:a.cc:4-4"]
            K.write_dir({"files/c.cc.json": d}, k)
            stamp(k, repo, index, log=lambda m: None)
            got, bad, data = runs(repo, k)
            self.assertEqual((got["c.cc"], bad), ("X [[a.cc:4]] and Y [[a.cc:6]]", []))
            self.assertIn("cite-text", data["files/c.cc.json"]["note"]["provenance"]["inputs"])
            # H1c: after the same edits and stamp the code goes back to where it was: Y's record at the range X
            # now cites matches again, and is still never taken as X's. (When the code goes back before stamp, the
            # file is byte for byte as stamped and the record is what stamp would record now: the agent edited
            # against a file that changed before stamp, which no record can tell.)
            for name, revert_first in (("h1c", False),):
                repo, k = case(name, {"a.cc": HX}, {"c.cc": "X [[a.cc:2]] and Y [[a.cc:4]]"})
                commit(repo, {"a.cc": "n1\nn2\n" + HX})
                edit(k, "c.cc", "[[a.cc:4]]", "[[a.cc:6]]")
                edit(k, "c.cc", "[[a.cc:2]]", "[[a.cc:4]]")
                if not revert_first:
                    stamp(k, repo, index, log=lambda m: None)
                commit(repo, {"a.cc": HX})
                stamp(k, repo, index, log=lambda m: None)
                got, bad, data = runs(repo, k)
                self.assertIn(("file:c.cc", "a.cc:4"), [x[:2] for x in bad], name)
            # H3: a removed citation's range is taken by the next one (the previous review's case): never its record
            repo, k = case("h3", {"a.cc": HX}, {"c.cc": "A is X [[a.cc:2]]. B is Y [[a.cc:4]]."})
            commit(repo, {"a.cc": "h\nY\nt\n"})
            edit(k, "c.cc", "A is X [[a.cc:2]]. ", "")
            edit(k, "c.cc", "[[a.cc:4]]", "[[a.cc:2]]")
            stamp(k, repo, index, log=lambda m: None)
            commit(repo, {"a.cc": HX})
            got, bad, data = runs(repo, k)
            self.assertEqual(bad, [("file:c.cc", "a.cc:2", "the record at a.cc")])
            # H4: with the code unchanged, fixing an ambiguous citation as told leaves the other citations of the file ok
            repo, k = case("h4", {"a.cc": "h\nX\nm\nq\nq\nq\nq\nt\n"}, {"c.cc": "X [[a.cc:2]] and q [[a.cc:5]]"})
            edit(k, "c.cc", "[[a.cc:5]]", "[[a.cc:4-7]]")
            stamp(k, repo, index, log=lambda m: None)
            self.assertEqual(runs(repo, k)[1], [])
            # H1b: the agent drops Y and moves X onto Y's old range in one edit: no suggestion either
            repo, k = case("h1b", {"a.cc": HX}, {"c.cc": "X [[a.cc:2]] and Y [[a.cc:4]]"})
            commit(repo, {"a.cc": "n1\nn2\n" + HX})
            edit(k, "c.cc", " and Y [[a.cc:4]]", "")
            edit(k, "c.cc", "[[a.cc:2]]", "[[a.cc:4]]")
            stamp(k, repo, index, log=lambda m: None)
            got, bad, _ = runs(repo, k)
            self.assertEqual([x[:2] for x in bad], [("file:c.cc", "a.cc:4")])
            self.assertNotIn("now at", bad[0][2])
            # H2: reanchor refreshing a note keeps its earlier file:<path> records, so stamp still refuses
            Q1 = "h\nOLD\nt\n"
            repo, k = case("h2", {"a.cc": A1, "q.cc": Q1}, {"a.cc": "uses [[q.cc:2]]"}, stamped=False,
                           inputs={"file:a.cc": H(A1), "file:q.cc": H(Q1)})
            commit(repo, {"q.cc": "h\nNEW\nOLD\nt\n", "a.cc": "// c\n" + A1})
            for _ in range(2):
                del stamped_log[:]
                stamp(k, repo, index, log=stamped_log.append)
                self.assertTrue(any("changed since this was written" in m for m in stamped_log), stamped_log)
                reanchor(k, repo, log=lambda m: None, today="2026-12-05")
                inp = K.read_dir(k)["files/a.cc.json"]["note"]["provenance"]["inputs"]
                self.assertEqual((inp.get("file:q.cc"), [x for x in inp if x.startswith("cite:")]), (H(Q1), []))
            # an earlier file:<path> record of an item that cites nothing in that file is kept
            repo, k = case("keep", {"a.cc": A1, "b.cc": "b\n"}, {"c.cc": "about b, no citation"},
                           inputs={"file:b.cc": H("b\n"), "file:a.cc": "deadbeef"})
            self.assertEqual(sorted(K.read_dir(k)["files/c.cc.json"]["note"]["provenance"]["inputs"]),
                             ["file:a.cc", "file:b.cc"])
            # a label shaped like a line citation is not one
            self.assertEqual([x[1] for x in line_citations("[[sec:2]] [[a.cc:3]]")], ["a.cc"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_fill_regions(self):
        from lantern.fill import run as fill_run, uncovered

        tmp = tempfile.mkdtemp(prefix="lantern-fill-")
        try:
            kdir = os.path.join(tmp, "lantern")
            shutil.copytree(self.knowledge, kdir)
            rep = fill_run(kdir, self.db_path, self.repo, date="2026-12-04", log=lambda m: None)
            self.assertGreater(rep["added"], 0)
            self.assertEqual(rep["after"], 0)
            data = K.load(kdir)
            for path, regs in data["regions"].items():
                with open(os.path.join(self.repo, path)) as f:
                    lines = f.read().split("\n")
                if lines[-1] == "":
                    lines.pop()
                self.assertEqual(uncovered(lines, regs)[0], [], path)
            auto = [r for regs in data["regions"].values() for r in regs if r["kind"] == "auto"]
            self.assertTrue(auto and all(r["provenance"]["generated_by"]["model"] == "lantern fill-regions" for r in auto))
            # a second run replaces the auto regions instead of adding to them
            again = fill_run(kdir, self.db_path, self.repo, date="2026-12-04", log=lambda m: None)
            self.assertEqual(again["added"], rep["added"])
            errs = []
            check(kdir, self.db_path, self.repo, SAMPLE_MATH, log=errs.append)
            self.assertFalse([e for e in errs if e.startswith("ERROR regions")], errs)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    DEMO_CPP = """// Demo solver file.
// [IM demo.solve]
#include "solve.hpp"

#include <cmath>
#include <vector>

// Everything lives in demo.
namespace demo {

// Doubles x.
double twice(double x) {
  return 2.0 * x;
}
// Only used by total.

// Sums the doubled entries.
double total(const std::vector<double>& v) {
  double s = 0.0;
  for (double x : v) {
    s += twice(x);
  }
  return std::sqrt(s * s);
}

}  // namespace demo
"""

    def test_fill_rules(self):
        """Comments, namespace edges and the preamble fold into regions; notes never repeat code or title."""
        from lantern.fill import run as fill_run, uncovered, _h

        tmp = tempfile.mkdtemp(prefix="lantern-fillrules-")
        try:
            repo = os.path.realpath(os.path.join(tmp, "demo"))
            os.makedirs(os.path.join(repo, "src"))
            os.makedirs(os.path.join(repo, "include"))
            os.makedirs(os.path.join(repo, "build"))
            os.makedirs(os.path.join(repo, "docs", "lantern", "files", "src"))
            with open(os.path.join(repo, "src", "solve.cpp"), "w") as f:
                f.write(self.DEMO_CPP)
            with open(os.path.join(repo, "include", "solve.hpp"), "w") as f:
                f.write("#pragma once\n#include <vector>\n\nnamespace demo {\ndouble twice(double x);\n"
                        "double total(const std::vector<double>& v);\n}  // namespace demo\n")
            with open(os.path.join(repo, "lantern.toml"), "w") as f:
                f.write('[project]\nname = "demo"\n[index]\nlanguages = ["cpp"]\nindexer = "libclang"\n'
                        'compdb = "build/compile_commands.json"\n')
            with open(os.path.join(repo, "build", "compile_commands.json"), "w") as f:
                json.dump([{"directory": repo + "/build", "file": repo + "/src/solve.cpp",
                            "arguments": ["clang++", "-std=c++17", "-I" + repo + "/include", "-c",
                                          repo + "/src/solve.cpp", "-o", "solve.o"]}], f)
            lines = self.DEMO_CPP.split("\n")[:-1]

            def at(text):
                return next(i for i, x in enumerate(lines, 1) if x.startswith(text))

            a, e = at("double total"), at("}  // namespace")
            mid = at("  for (double")
            cut = [("function", a, e - 2, None, "Sum of doubles"), ("section", a, mid - 1, 0, "Setup"),
                   ("section", mid, e - 2, 0, "Accumulate")]
            regs = []
            for kind, x, y, par, title in cut:
                sha = _h("\n".join(lines[x - 1:y]))
                regs.append({"lines": [x, y], "kind": kind, "title": title, "plain": "Adds the doubled entries.",
                             "math": [], "parent": par, "sha256": sha,
                             "provenance": {"generated_by": {"model": "test", "prompt": "t", "version": "1", "date": "2026-12-04"},
                                            "inputs": {f"region:src/solve.cpp:{x}-{y}": sha}, "reviewed": None}})
            kdir = os.path.join(repo, "docs", "lantern")
            for name, val in (("project.json", {"name": "demo", "plain": "A demo."}),):
                with open(os.path.join(kdir, name), "w") as f:
                    json.dump(val, f)
            with open(os.path.join(kdir, "files", "src", "solve.cpp.json"), "w") as f:
                json.dump({"path": "src/solve.cpp", "regions": regs}, f)
            git(repo, "init", "-q", "-b", "main")
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "demo")
            db = os.path.join(tmp, "demo.sqlite")
            run_index(repo, None, db, log=lambda m: None)
            fill_run(kdir, db, repo, date="2026-12-04", log=lambda m: None)
            out = K.read_dir(kdir)["files/src/solve.cpp.json"]["regions"]
            tops = [r for r in out if r.get("parent") is None]
            self.assertEqual(uncovered(lines, out)[0], [])
            # rule 3: one preamble holding the header comment and the includes, with a note that adds something
            pre = tops[0]
            self.assertEqual((pre["title"], pre["lines"][0], pre["lines"][1]), ("Preamble", 1, at("#include <vector>")))
            self.assertIn("own header", pre["plain"])
            self.assertIn("standard library", pre["plain"])
            # rules 2 and 4: the comment and the namespace opener join the first region; the trailing comment
            # joins the previous region; the namespace closer joins the last one
            twice = tops[1]
            self.assertEqual(twice["lines"], [at("// Everything lives"), at("// Only used by total.")])
            total = tops[2]
            self.assertEqual(total["lines"], [at("// Sums the"), e])
            self.assertEqual(len(tops), 3)
            # the written partition follows the extension (first child with the start, last with the end)
            kids = [r for r in out if r.get("parent") is not None]
            self.assertEqual((kids[0]["lines"][0], kids[-1]["lines"][1]), tuple(total["lines"]))
            self.assertEqual(total["sha256"], _h("\n".join(lines[total["lines"][0] - 1:total["lines"][1]])))
            self.assertEqual(total["kind"], "function")
            # rule 1: no note repeats its title or opens with the code-echo forms
            for r in out:
                self.assertNotIn(r["title"].lower(), r["plain"].lower(), r["title"])
                for bad in ("Includes", "Preprocessor:", "Comment:", "Opens namespace", "Closes namespace", "Declares:"):
                    self.assertFalse(r["plain"].startswith(bad), r["plain"])
                self.assertFalse(r["title"].startswith(("Comment", "Includes", "Namespace", "Macro Preprocessor")), r["title"])
            errs = []
            check(kdir, db, repo, SAMPLE_MATH, log=errs.append)
            self.assertFalse([x for x in errs if x.startswith("ERROR regions")], errs)
            # a second run changes nothing
            before = json.dumps(out, sort_keys=True)
            fill_run(kdir, db, repo, date="2026-12-04", log=lambda m: None)
            self.assertEqual(json.dumps(K.read_dir(kdir)["files/src/solve.cpp.json"]["regions"], sort_keys=True), before)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_reindex_replaces_commit(self):
        db2 = os.path.join(self.tmp, "again.sqlite")
        run_index(self.repo, None, db2, log=lambda m: None)
        run_index(self.repo, None, db2, log=lambda m: None)
        con = sqlite3.connect(db2)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM commits").fetchone()[0], 1)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM symbols").fetchone()[0], self.counts["symbols"])
        con.close()


# ---------------------------------------------------------------------------------------------
# SCIP reader, on a hand-made index (scip-clang itself is not needed)


def _varint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _field(num, value):
    if isinstance(value, int):
        return _varint(num << 3) + _varint(value)
    if isinstance(value, str):
        value = value.encode()
    return _varint(num << 3 | 2) + _varint(len(value)) + value


def _packed(num, ints):
    return _field(num, b"".join(_varint(i) for i in ints))


class PythonIndex(unittest.TestCase):
    def test_python_backend(self):
        tmp = tempfile.mkdtemp(prefix="lantern-py-")
        try:
            os.makedirs(os.path.join(tmp, "tools"))
            with open(os.path.join(tmp, "tools", "util.py"), "w") as f:
                f.write('"""Helpers."""\n\n\ndef square(x):\n    """x squared."""\n    return x * x\n\n\n'
                        'class Box:\n    def __init__(self, s):\n        self.s = s\n\n'
                        '    def area(self):\n        return square(self.s)\n')
            with open(os.path.join(tmp, "tools", "main.py"), "w") as f:
                f.write('import util\nfrom util import Box as B\n\n\ndef main():\n'
                        '    print(util.square(2), B(3).area())\n\n\nif __name__ == "__main__":\n    main()\n')
            data = python_backend.run(tmp, None, ["tools/main.py", "tools/util.py"], lambda m: None)
            syms = {s.qualified_name: s for s in data.symbols.values()}
            self.assertEqual(set(syms), {"util.square", "util.Box", "util.Box.__init__", "util.Box.area", "main.main"})
            self.assertEqual(syms["util.Box.area"].kind, "method")
            self.assertEqual(syms["util.square"].documentation, "x squared.")
            self.assertEqual(syms["util.square"].signature, "def square(x)")
            self.assertEqual((syms["util.square"].start, syms["util.square"].end), ((4, 1), (6, 17)))
            calls = {(r.src_key, r.dst_key) for r in data.relationships if r.kind == "calls"}
            self.assertIn(("py:tools/main.py:main", "py:tools/util.py:square"), calls)  # util.square()
            self.assertIn(("py:tools/main.py:main", "py:tools/util.py:Box"), calls)  # B(3), imported under a new name
            self.assertIn(("py:tools/util.py:Box.area", "py:tools/util.py:square"), calls)
            inc = {(r.src_path, r.dst_path) for r in data.relationships if r.kind == "includes"}
            self.assertEqual(inc, {("tools/main.py", "tools/util.py")})
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_python_paths_in_config(self):
        from lantern.config import Config, apply
        cfg = Config()
        apply(cfg, {"index": {"languages": ["cpp", "python"], "python": {"paths": ["tools/*.py"]}}})
        self.assertTrue(cfg.wanted("tools/x.py"))
        self.assertFalse(cfg.wanted("scripts/y.py"))
        self.assertTrue(cfg.wanted("src/a.cpp"))


class ScipReader(unittest.TestCase):
    NS = "cxx . . $ geo/"
    AREA = "cxx . . $ geo/Circle#area(9a1b)."
    CIRCLE = "cxx . . $ geo/Circle#"
    SHAPE = "cxx . . $ geo/Shape#"
    R = "cxx . . $ geo/Circle#r_."

    def index(self):
        occ = lambda rng, sym, roles=0, enc=None: _field(2, _packed(1, rng) + _field(2, sym) + (
            _field(3, roles) if roles else b"") + (_packed(7, enc) if enc else b""))
        info = _field(3, _field(1, self.CIRCLE) + _field(3, "A circle.") + _field(4, _field(1, self.SHAPE) + _field(3, 1)))
        doc = (_field(1, "src/shape.cpp") + _field(4, "CPP")
               + occ([4, 15, 19], self.AREA, 1, [4, 0, 6, 1])
               + occ([4, 7, 13], self.CIRCLE)
               + occ([5, 21, 23], self.R)
               + occ([5, 3, 4], "local 3")
               + info)
        hdr = _field(1, "include/geo/shape.hpp") + occ([17, 6, 12], self.CIRCLE, 1, [17, 0, 25, 2])
        return _field(1, _field(3, "file:///repo")) + _field(2, doc) + _field(2, hdr)

    def test_parse_symbol(self):
        self.assertEqual(scip_backend.parse_symbol(self.AREA), [("geo", "/"), ("Circle", "#"), ("area", "().")])
        self.assertEqual(scip_backend.parse_symbol("cxx . . $ " + chr(96) + "operator()" + chr(96) + "."),
                         [("operator()", ".")])
        self.assertIsNone(scip_backend.parse_symbol("local 4"))

    def test_load(self):
        data = scip_backend.load_index(self.index(), {"src/shape.cpp", "include/geo/shape.hpp"})
        area = data.symbols[self.AREA]
        self.assertEqual((area.qualified_name, area.kind, area.path), ("geo::Circle::area", "method", "src/shape.cpp"))
        self.assertEqual((area.start, area.end, area.name_pos), ((5, 1), (7, 2), (5, 16)))
        self.assertEqual(area.parent_key, self.CIRCLE)
        circle = data.symbols[self.CIRCLE]
        self.assertEqual((circle.kind, circle.path, circle.documentation), ("class", "include/geo/shape.hpp", "A circle."))
        self.assertIn(("uses", self.AREA, self.R), {(r.kind, r.src_key, r.dst_key) for r in data.relationships})
        self.assertIn(("inherits", self.CIRCLE, self.SHAPE), {(r.kind, r.src_key, r.dst_key) for r in data.relationships})
        self.assertEqual(sum(1 for o in data.occurrences if o.role == "reference"), 2)  # 'local' is dropped


class Placement(unittest.TestCase):
    def test_place(self):
        here = ["system", "solve"]
        self.assertEqual(Builder.place(["system", "solve", "solve.eps", "file:a.cpp"], here), ("in", "solve.eps"))
        self.assertEqual(Builder.place(["system", "physics", "physics.base"], here), ("out", "physics"))
        self.assertEqual(Builder.place(["inputs"], here), ("out", "inputs"))
        self.assertEqual(Builder.place(["system"], here), (None, None))  # an ancestor of the view

    def test_split_duplicate_definitions(self):
        def tu(path):
            return {"symbols": [{"key": "c:@F@main", "path": path, "is_definition": True, "kind": "function",
                                 "parent_key": None},
                                {"key": "c:@F@helper", "path": "lib.hpp", "is_definition": True, "kind": "function",
                                 "parent_key": None}],
                    "occurrences": [["c:@F@main", path, 1, 5, 1, 9, "definition", None]],
                    "relationships": [["calls", "c:@F@main", "c:@F@helper", None, None, path, 2, 3]]}

        res = [tu("a.cpp"), tu("b.cpp")]
        self.assertEqual(libclang_backend.split_duplicate_definitions(res), {"c:@F@main"})
        self.assertEqual(res[1]["symbols"][0]["key"], "c:@F@main@b.cpp")
        self.assertEqual(res[1]["symbols"][1]["key"], "c:@F@helper")  # one file, many units: unchanged
        self.assertEqual(res[0]["occurrences"][0][0], "c:@F@main@a.cpp")
        self.assertEqual(res[0]["relationships"][0][1], "c:@F@main@a.cpp")


class ConfigAndGlobs(unittest.TestCase):
    def test_globs(self):
        self.assertTrue(globs.match_any("third_party/a/b.hpp", ["third_party/**"]))
        self.assertTrue(globs.match_any("build-check/gen/x.h", ["build-*/**"]))
        self.assertTrue(globs.match_any("include/cs/x.hpp", ["include/cs/*.hpp"]))
        self.assertFalse(globs.match_any("include/cs/solvers/x.hpp", ["include/cs/*.hpp"]))
        self.assertTrue(globs.match_any("deep/dir/file.cpp", ["*.cpp"]))

    def test_sample_config(self):
        cfg = load_config(SAMPLE)
        self.assertEqual(cfg.name, "sample")
        self.assertEqual(cfg.module_of("src/main.cpp"), "app")
        self.assertEqual(cfg.module_of("other/dir/x.cpp"), "other/dir")
        self.assertTrue(cfg.excluded("third_party/fake/lib.hpp"))
        self.assertTrue(cfg.excluded("build/x.cpp"))  # default exclusions are kept
        self.assertEqual(cfg.plugin_options, {"greeting": "hello"})


class MathBreaks(unittest.TestCase):
    def test_split_pieces(self):
        from lantern.build import split_pieces

        p = split_pieces("equation", r"\alpha_{ab}=b+c-\frac{d}{e+f},\quad (x+y)_{kk}=-z, \qquad n-1\,q_{ij}=m")
        self.assertEqual([x[0] for x in p], ["first", "rel", "bin", "bin", "sep", "rel", "sep", "rel"])
        self.assertEqual(p[3][2], r"-\frac{d}{e+f},")  # nothing breaks inside braces
        self.assertEqual(p[4][1:], (1.0, "(x+y)_{kk}"))  # nor inside brackets; \quad is a 1 em gap
        self.assertEqual(p[6][2], r"n-1\,q_{ij}")       # a sign before a number stays
        self.assertIsNone(split_pieces("equation", "i=lo"))  # a short symbol keeps its relation
        lines = split_pieces("equation", "\\begin{gathered} a=b+c \\\\ c=d-e \\end{gathered}")
        self.assertEqual([x[0] for x in lines], ["first", "bin", "line", "bin"])
        self.assertIsNone(split_pieces("equation", "a+b"[:1]))        # nothing to break
        self.assertIsNone(split_pieces("align", "a&=b"))              # alignment stays whole

    def test_split_pieces_rules(self):
        """Each break rule and each place that never breaks, on synthetic LaTeX."""
        from lantern.build import split_pieces

        def kinds(tex, env="equation"):
            p = split_pieces(env, tex)
            return p and [x[0] for x in p]

        def texs(tex):
            return [x[2] for x in split_pieces("equation", tex)]

        def texs_env(env, tex):
            return [x[2] for x in split_pieces(env, tex)]

        # the three strengths: relation, binary plus or minus, comma and quad
        self.assertEqual(kinds(r"\alpha_{ab}+\beta_{cd}=x_{1}\le y_{2}"), ["first", "bin", "rel", "rel"])
        self.assertEqual(kinds(r"g_{ij}(x)=u_{1},u_{2},\dots,u_{n}"), ["first", "rel", "comma", "comma", "comma"])
        self.assertEqual(texs(r"g_{ij}(x)=u_{1},u_{2}"), ["g_{ij}(x)", "=u_{1},", "u_{2}"])
        self.assertEqual([x[:2] for x in split_pieces("equation", r"p_{\mathrm{in}}=1\quad q=2\qquad r=3")],
                         [("first", 0.0), ("rel", 0.0), ("sep", 1.0), ("sep", 2.0)])
        self.assertEqual(kinds(r"v_{i}\gets s_{i}v_{i}\to w_{longer}\Longrightarrow z"), ["first", "rel", "rel"])
        # a comma between two relations is a separator with a thin gap
        self.assertEqual(split_pieces("equation", r"a_{longer}=b, c_{longer}=d")[2][:2], ("sep", 0.17))
        # equations come apart first: a comma or semicolon separates equations when the whole clause
        # before it (not only the last piece) and the clause after it each hold a relation, so the
        # left side of the next equation starts its own part instead of ending the previous one
        self.assertEqual(kinds(r"\Delta\omega_{i}=10^{-3}(1+|w|), k_{x}^{\pm}=k_{x}^{s}\pm\delta k"),
                         ["first", "rel", "sep", "rel", "bin"])
        self.assertEqual(texs(r"\Delta\omega_{i}=10^{-3}(1+|w|), k_{x}^{\pm}=k_{x}^{s}\pm\delta k")[2], r"k_{x}^{\pm}")
        self.assertEqual(kinds(r"a_{longer}=b+c; d_{longer}=e-f"), ["first", "rel", "bin", "sep", "rel", "bin"])
        self.assertEqual(kinds(r"a_{longer}=f(x); g(y)"), ["first", "rel", "comma"])
        self.assertEqual(kinds(r"b_{kk}^{(1)}=a_{k}-c_{k}\ (k=1,\dots,n),\quad b_{nn}^{(1)}=b_{n+2}=0"),
                         ["first", "rel", "bin", "sep", "rel", "rel"])
        # a quad after a label that ends in a colon keeps the label with its equation (lab, the
        # weakest break, with the quad's gap)
        self.assertEqual([x[:2] for x in split_pieces("equation", r"\lambda=0:\quad a_{longer}=b,\qquad \lambda=1:\quad c_{longer}=d")],
                         [("first", 0.0), ("lab", 1.0), ("rel", 0.0), ("sep", 2.0), ("lab", 1.0), ("rel", 0.0)])
        # never inside braces: fractions, scripts, \text
        self.assertEqual(texs(r"\frac{a=b}{c+d}+e_{i,j=1}+x^{k-1,m}+\text{if a, b = c}"),
                         [r"\frac{a=b}{c+d}", "+e_{i,j=1}", "+x^{k-1,m}", r"+\text{if a, b = c}"])
        # nor inside brackets, \left...\right pairs, absolute values or environments
        self.assertEqual(texs(r"\left(a+b=c,d\right)+[e-f,g=h]+(i, j)+|k_{1}+l_{2}=m|"),
                         [r"\left(a+b=c,d\right)", "+[e-f,g=h]", "+(i, j)", "+|k_{1}+l_{2}=m|"])
        self.assertEqual(texs(r"\begin{cases}a=b,&x>0\\c+d,&\text{else}\end{cases}+y_{1}"),
                         [r"\begin{cases}a=b,&x>0\\c+d,&\text{else}\end{cases}", "+y_{1}"])
        self.assertIsNone(split_pieces("equation", r"\begin{pmatrix}a&b\\c&d\end{pmatrix}"))
        # only a bare | opens or closes an absolute value; a sized delimiter (\right|, \Big|) takes
        # its bar, and norms, \lvert...\rvert and \langle...\rangle are pairs never broken inside
        self.assertEqual(texs(r"\left| u_{long} \right| + |a - b| = c"), [r"\left| u_{long} \right|", "+ |a - b|", "= c"])
        self.assertEqual(texs(r"G_{long}(x) = f \Big|_{0}^{1} + |a - b| + c"),
                         [r"G_{long}(x)", r"= f \Big|_{0}^{1}", "+ |a - b|", "+ c"])
        self.assertEqual(texs(r"F_{longer} = \Big[ g + h \Big] + c"), ["F_{longer}", r"= \Big[ g + h \Big]", "+ c"])
        for t in (r"\|u - v\|", r"\lvert u - v \rvert", r"\lVert u - v \rVert", r"\langle u + v, w \rangle"):
            self.assertEqual(texs(t + r" \le \epsilon_{long}")[0], t)
        # an unmatched bar (an evaluation bar) keeps the line whole
        self.assertIsNone(split_pieces("equation", r"F_{long}(x) = f|_{0}^{1} + g"))
        # := and ::= are one relation
        self.assertEqual(texs(r"\mathcal{L}(u, v) := \int u + v"), [r"\mathcal{L}(u, v)", r":= \int u", "+ v"])
        self.assertEqual(texs(r"\mathcal{L}(u, v) ::= w")[1], "::= w")
        # a sign before a number stays, and so does the relation after a short left side
        self.assertEqual(texs(r"x_{longname}+n-1=q"), ["x_{longname}", "+n-1", "=q"])
        self.assertIsNone(split_pieces("equation", r"i=lo"))
        # a line break's star and spacing belong to the break
        self.assertEqual(texs_env("gather", r"a_{long} = b + c \\[1ex] d_{long} = e - f \\* g_{long} = h"),
                         ["a_{long} = b", "+ c", "d_{long} = e", "- f", "g_{long} = h"])
        # a gathered block line by line, cases inside it whole
        self.assertEqual(kinds(r"\begin{gathered}\text{side}=\begin{cases}a,&b\\c,&d\end{cases},\\ e_{long}+f\end{gathered}"),
                         ["first", "rel", "line", "bin"])
        # an aligned block line by line, without its alignment marks
        p = split_pieces("equation", r"\begin{aligned}a_{longer}&=b+c\\&=d,\quad e\end{aligned}")
        self.assertEqual([x[0] for x in p], ["first", "rel", "bin", "line", "sep"])
        self.assertFalse(any("&" in x[2] for x in p))
        # an alignment mark outside an aligned block keeps the equation whole
        self.assertIsNone(split_pieces("equation", r"a_{longer}&=b+c"))


if __name__ == "__main__":
    unittest.main()
