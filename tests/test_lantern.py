"""Index the tiny C++ sample in tests/sample and check what lands in SQLite.

Run from the repository root:  python3 -m unittest -v
Needs git and the Homebrew LLVM (libclang) under /opt/homebrew/opt/llvm (or index.llvm_prefix).
"""

import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import unittest
import urllib.request

from lantern import globs
from lantern.backends import scip_backend
from lantern.config import load_config
from lantern.index import run_index
from lantern.server import Store, dispatch, make_server

HERE = os.path.dirname(os.path.abspath(__file__))
SAMPLE = os.path.join(HERE, "sample")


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


if __name__ == "__main__":
    unittest.main()
