"""Tests for pure-stdlib Go language backend (`lantern/backends/go_backend.py`)."""

from __future__ import annotations

import io
import os
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

from lantern.cli import main as cli_main
from lantern.config import detect_repo_languages
from lantern.index import run_index


def _write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


class GoBackendTests(unittest.TestCase):
    def _make_go_repo(self, root: str) -> None:
        _write(os.path.join(root, "go.mod"), "module example.com/myservice\n\ngo 1.22\n")
        _write(
            os.path.join(root, "internal", "store", "store.go"),
            (
                "package store\n\n"
                "import \"fmt\"\n\n"
                "// BaseStore holds shared metadata.\n"
                "type BaseStore struct {\n"
                "    Name string `json:\"name\"`\n"
                "}\n\n"
                "// Reader defines read operations.\n"
                "type Reader interface {\n"
                "    Get(key string) (string, error)\n"
                "}\n\n"
                "// Store persists key-value entries.\n"
                "type Store struct {\n"
                "    BaseStore\n"
                "    data map[string]string\n"
                "}\n\n"
                "// New creates an empty Store.\n"
                "func New(name string) *Store {\n"
                "    return &Store{BaseStore: BaseStore{Name: name}, data: make(map[string]string)}\n"
                "}\n\n"
                "// Put saves a key and logs it.\n"
                "func (s *Store) Put(k, v string) {\n"
                "    if k == \"\" {\n"
                "        return\n"
                "    }\n"
                "    s.data[k] = v\n"
                "    s.audit(k)\n"
                "}\n\n"
                "func (s *Store) audit(k string) {\n"
                "    fmt.Println(k)\n"
                "}\n"
            ),
        )
        _write(
            os.path.join(root, "cmd", "app", "main.go"),
            (
                "package main\n\n"
                "import (\n"
                "    st \"example.com/myservice/internal/store\"\n"
                ")\n\n"
                "// Entry point.\n"
                "func main() {\n"
                "    db := st.New(`primary`)\n"
                "    db.Put(\"hello\", \"world\")\n"
                "}\n"
            ),
        )

    def test_go_autodetect_index_symbols_relations_and_full_build(self):
        with tempfile.TemporaryDirectory() as td:
            self._make_go_repo(td)
            langs, _ = detect_repo_languages(td)
            self.assertIn("go", langs)

            ix = os.path.join(td, "index.sqlite")
            run_index(td, db_path=ix, log=lambda _m: None)

            conn = sqlite3.connect(ix)
            conn.row_factory = sqlite3.Row
            syms = {r["qualified_name"]: dict(r) for r in conn.execute("SELECT * FROM symbols")}
            self.assertIn("store.Store", syms)
            self.assertEqual(syms["store.Store"]["kind"], "struct")
            self.assertIn("persists key-value", (syms["store.Store"]["documentation"] or "").lower())
            self.assertIn("store.Reader", syms)
            self.assertEqual(syms["store.Reader"]["kind"], "interface")
            self.assertIn("store.Reader.Get", syms)
            self.assertIn("store.New", syms)
            self.assertIn("store.Store.Put", syms)
            self.assertEqual(syms["store.Store.Put"]["kind"], "method")
            self.assertEqual(syms["store.Store.Put"]["parent_id"], syms["store.Store"]["id"])
            self.assertIn("main.main", syms)

            # Relationships: includes (cmd/app/main.go -> internal/store/store.go),
            # inherits (Store -> BaseStore), calls (main -> store.New, Store.Put -> Store.audit)
            rels = conn.execute(
                "SELECT r.kind, s1.qualified_name AS src, s2.qualified_name AS dst, f1.path AS fp1, f2.path AS fp2 "
                "FROM relationships r "
                "LEFT JOIN symbols s1 ON s1.id = r.src_symbol_id "
                "LEFT JOIN symbols s2 ON s2.id = r.dst_symbol_id "
                "LEFT JOIN files f1 ON f1.id = r.src_file_id "
                "LEFT JOIN files f2 ON f2.id = r.dst_file_id"
            ).fetchall()
            inc_pairs = {(r["fp1"], r["fp2"]) for r in rels if r["kind"] == "includes"}
            self.assertIn(("cmd/app/main.go", "internal/store/store.go"), inc_pairs)

            inh_pairs = {(r["src"], r["dst"]) for r in rels if r["kind"] == "inherits"}
            self.assertIn(("store.Store", "store.BaseStore"), inh_pairs)

            call_pairs = {(r["src"], r["dst"]) for r in rels if r["kind"] == "calls"}
            self.assertIn(("main.main", "store.New"), call_pairs)
            self.assertIn(("store.Store.Put", "store.Store.audit"), call_pairs)

            # Statements extracted for Store.Put (if + return + call)
            st_rows = conn.execute("SELECT kind FROM statements WHERE symbol_id=?", (syms["store.Store.Put"]["id"],)).fetchall()
            st_kinds = {r["kind"] for r in st_rows}
            self.assertIn("if", st_kinds)
            self.assertIn("return", st_kinds)
            self.assertIn("call", st_kinds)

            # External stdlib import recorded as external_use fact
            ext_vals = {r[0] for r in conn.execute("SELECT value FROM facts WHERE kind='external_use'")}
            self.assertIn("fmt", ext_vals)
            conn.close()

            # Full zero-flag level-0 build + viewer_smoke.js
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                rc = cli_main(["build", td, "--level", "0", "--dot", "false"])
            self.assertEqual(rc, 0)
            # Verify fill-regions populated auto regions for Go files
            kconn = sqlite3.connect(os.path.join(td, ".lantern", "lantern.sqlite"))
            go_reg_n = kconn.execute("SELECT COUNT(*) FROM regions WHERE path LIKE '%.go'").fetchone()[0]
            kconn.close()
            self.assertGreater(go_reg_n, 0)
            smoke = subprocess.run(
                ["node", "tests/viewer_smoke.js", os.path.join(td, ".lantern", "site", "index.html")],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(smoke.returncode, 0, smoke.stderr or smoke.stdout)

    def test_go_corner_cases_generics_blank_vars_return_types_and_test_pkg(self):
        with tempfile.TemporaryDirectory() as td:
            _write(os.path.join(td, "go.mod"), "module example.com/edge\n\ngo 1.22\n")
            _write(
                os.path.join(td, "pkg", "edge.go"),
                (
                    "package edge\n\n"
                    "type Reader interface { Read() error }\n"
                    "type Base[T any] struct { Val T }\n"
                    "type Child struct {\n"
                    "    Base[int]\n"
                    "    Handler func(\n"
                    "        a int,\n"
                    "        b string,\n"
                    "    ) error\n"
                    "}\n\n"
                    "var (\n"
                    "    _ Reader = (*Child)(nil)\n"
                    "    Alpha, Beta int = 1, 2\n"
                    ")\n\n"
                    "func init() {}\n"
                    "func init() {}\n\n"
                    "func (*Base[T]) Unwrap() T { var z T; return z }\n"
                    "func (c *Child) Read() error { return nil }\n"
                    "func GetAny() interface{} {\n"
                    "    if x := Alpha; x > 0 {\n"
                    "        return Transform[int](x)\n"
                    "    }\n"
                    "    return nil\n"
                    "}\n"
                    "func MakeHandler() func(int) error {\n"
                    "    return func(v int) error { return nil }\n"
                    "}\n"
                    "func Transform[T any](v T) T { return v }\n"
                ),
            )
            # External _test package in same dir must not collide with package edge
            _write(
                os.path.join(td, "pkg", "edge_test.go"),
                "package edge_test\n\ntype Reader struct{}\n",
            )

            ix = os.path.join(td, "ix.sqlite")
            run_index(td, db_path=ix, log=lambda _m: None)
            conn = sqlite3.connect(ix)
            conn.row_factory = sqlite3.Row
            syms = {r["key"]: dict(r) for r in conn.execute("SELECT * FROM symbols")}

            # Blank `_ Reader` must NOT overwrite Reader interface; Alpha and Beta both registered
            self.assertEqual(syms["go:pkg:edge:Reader"]["kind"], "interface")
            self.assertIn("go:pkg:edge:Alpha", syms)
            self.assertIn("go:pkg:edge:Beta", syms)
            self.assertNotIn("go:pkg:edge:a", syms)  # multi-line field func param must not become field
            self.assertIn("go:pkg:edge:Child.Handler", syms)

            # Separate edge_test package Reader exists independently
            self.assertEqual(syms["go:pkg:edge_test:Reader"]["kind"], "struct")

            # Unnamed generic receiver (*Base[T]) attaches to Base, not T
            self.assertIn("go:pkg:edge:Base.Unwrap", syms)
            self.assertEqual(syms["go:pkg:edge:Base.Unwrap"]["parent_id"], syms["go:pkg:edge:Base"]["id"])

            # GetAny() interface{} and MakeHandler() func(int) error parsed as full defined functions
            self.assertTrue(syms["go:pkg:edge:GetAny"]["is_defined"])
            self.assertTrue(syms["go:pkg:edge:MakeHandler"]["is_defined"])
            self.assertFalse(any("int.error" in k for k in syms))

            # Multiple init() functions both preserved
            init_keys = [k for k in syms if ":init@" in k]
            self.assertEqual(len(init_keys), 2)

            # Generic embed Base[int] -> inherits, generic call Transform[int](x) -> calls,
            # and `if x := Alpha; x > 0 { ... }` parsed with nested return statement
            rels = conn.execute(
                "SELECT r.kind, s1.key AS sk, s2.key AS dk FROM relationships r "
                "JOIN symbols s1 ON s1.id = r.src_symbol_id JOIN symbols s2 ON s2.id = r.dst_symbol_id"
            ).fetchall()
            rel_set = {(r["kind"], r["sk"], r["dk"]) for r in rels}
            self.assertIn(("inherits", "go:pkg:edge:Child", "go:pkg:edge:Base"), rel_set)
            self.assertIn(("calls", "go:pkg:edge:GetAny", "go:pkg:edge:Transform"), rel_set)

            st_rows = conn.execute(
                "SELECT kind, parent_idx FROM statements WHERE symbol_id=?",
                (syms["go:pkg:edge:GetAny"]["id"],),
            ).fetchall()
            self.assertTrue(any(r["kind"] == "if" for r in st_rows))
            self.assertTrue(any(r["kind"] == "return" and r["parent_idx"] is not None for r in st_rows))
            conn.close()


if __name__ == "__main__":
    unittest.main()
