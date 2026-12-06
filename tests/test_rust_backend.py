"""Focused invariant tests for Lantern's stdlib-only Rust backend and pipeline."""

import contextlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import unittest

from lantern import check as check_mod
from lantern import fill as fill_mod
from lantern import knowledge as knowledge_mod
from lantern.backends.rust.cargo import discover_workspace
from lantern.backends.rust.lexer import (
    find_matching,
    skip_generics,
    strip_raw,
    tokenize,
)
from lantern.backends.rust.statements import extract_statements
from lantern.build import page_data
from lantern.cli import main as cli_main
from lantern.config import load_config
from lantern.generate.precompute import _detect_externals
from lantern.index import collect_files, run_index
from lantern.kdb import build_db
from lantern.kinds import VIEWER_CL_KINDS, VIEWER_FN_KINDS
from lantern.prepare import checks as prepare_checks
from lantern.prepare import prepare
from lantern.prepare.packs import Context
from lantern.prepare.testcases import cases_of
from lantern.prepare.util import IndexView
from lantern.prepare.util import settings as prepare_settings
from lantern.readability import classify_boilerplate
from lantern.reanchor import line_hashes, reanchor, stamp

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(HERE)


def _write_files(root: str, mapping: dict[str, str]) -> None:
    for rel, content in mapping.items():
        full = os.path.join(root, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as fh:
            fh.write(content)


def _extract_js_object_keys(js_text: str, var_name: str) -> frozenset[str]:
    m = re.search(rf"\bvar\s+{re.escape(var_name)}\s*=\s*\{{([^}}]*)\}}", js_text)
    if not m:
        raise AssertionError(f"Could not find `var {var_name} = {{...}}` in viewer.js")
    keys = re.findall(r'(?:"([^"]+)"|([A-Za-z_][A-Za-z0-9_]*))\s*:', m.group(1))
    return frozenset(q or u for q, u in keys)


class TestKindsParity(unittest.TestCase):
    def test_viewer_kinds_match_kinds_module(self):
        viewer_js = os.path.join(REPO_ROOT, "lantern", "viewer", "viewer.js")
        with open(viewer_js, encoding="utf-8") as fh:
            js_text = fh.read()
        self.assertEqual(_extract_js_object_keys(js_text, "FN"), VIEWER_FN_KINDS)
        self.assertEqual(_extract_js_object_keys(js_text, "CL"), VIEWER_CL_KINDS)


class TestRustLexerAndCargo(unittest.TestCase):
    def test_lexer_raw_strings_idents_comments_chars_lifetimes_and_generics(self):
        # Raw strings vs raw identifiers
        src = 'let r#type = r#"raw "str""#; let r#match = br#"bytes"#; let plain = r"ok";'
        toks = tokenize(src)
        pairs = [(t.kind, t.text) for t in toks]
        self.assertIn(("IDENT", "r#type"), pairs)
        self.assertIn(("IDENT", "r#match"), pairs)
        self.assertIn(("STRING", 'r#"raw "str""#'), pairs)
        self.assertIn(("STRING", 'br#"bytes"#'), pairs)
        self.assertIn(("STRING", 'r"ok"'), pairs)
        self.assertEqual(strip_raw("r#type"), "type")
        self.assertEqual(strip_raw("plain"), "plain")

        # Nested block comments
        nested = "/* outer /* inner /* deep */ still outer */ done */ fn ok() -> i32 { 1 }"
        ntoks = tokenize(nested)
        self.assertEqual([(t.kind, t.text) for t in ntoks[:4]], [
            ("IDENT", "fn"),
            ("IDENT", "ok"),
            ("PUNCT", "("),
            ("PUNCT", ")"),
        ])

        # Char literals vs lifetimes
        char_life = "fn pick<'a, 'r#async>(s: &'a str) -> (char, char) { ('a', '\\'') }"
        cl_toks = tokenize(char_life)
        cl_pairs = [(t.kind, t.text) for t in cl_toks]
        self.assertIn(("LIFETIME", "'a"), cl_pairs)
        self.assertIn(("LIFETIME", "'r#async"), cl_pairs)
        self.assertIn(("CHAR", "'a'"), cl_pairs)
        self.assertIn(("CHAR", "'\\''"), cl_pairs)

        # Nested generics: '<' and '>' must always be single-char PUNCT tokens
        gen_toks = tokenize("Vec<Vec<T>>")
        self.assertEqual(
            [(t.kind, t.text) for t in gen_toks],
            [
                ("IDENT", "Vec"),
                ("PUNCT", "<"),
                ("IDENT", "Vec"),
                ("PUNCT", "<"),
                ("IDENT", "T"),
                ("PUNCT", ">"),
                ("PUNCT", ">"),
            ],
        )
        self.assertEqual(find_matching(gen_toks, 1, "<", ">"), 6)
        self.assertEqual(find_matching(gen_toks, 3, "<", ">"), 5)
        self.assertEqual(skip_generics(gen_toks, 1), 7)

    def test_cargo_workspace_targets_aliases_and_cachedir_skip(self):
        tmp = tempfile.mkdtemp(prefix="lantern_rust_cargo_")
        try:
            _write_files(tmp, {
                "lantern.toml": '[project]\nname = "wsdemo"\n[index]\nlanguages = ["rust"]\n',
                "Cargo.toml": (
                    '[workspace]\n'
                    'members = ["crates/*"]\n'
                    '[workspace.dependencies]\n'
                    'ext-pkg = "1.0"\n'
                ),
                "crates/core/Cargo.toml": (
                    '[package]\nname = "alpha-core"\nversion = "0.1.0"\nedition = "2021"\n'
                ),
                "crates/core/src/lib.rs": "pub fn seed() -> i32 { 1 }\n",
                "crates/app/Cargo.toml": (
                    '[package]\nname = "beta-app"\nversion = "0.1.0"\nedition = "2021"\n\n'
                    '[[bin]]\nname = "custom-cli"\npath = "src/cli_entry.rs"\n\n'
                    '[dependencies]\n'
                    'core_alias = { package = "alpha-core", path = "../core" }\n'
                    'ext_alias = { package = "ext-pkg", version = "1.0" }\n'
                ),
                "crates/app/build.rs": "fn main() {}\n",
                "crates/app/src/lib.rs": "pub fn run() -> i32 { core_alias::seed() }\n",
                "crates/app/src/cli_entry.rs": "fn main() { let _ = beta_app::run(); }\n",
                "crates/app/tests/integration.rs": (
                    "mod common;\n#[test]\nfn works() { assert_eq!(common::one(), 1); }\n"
                ),
                "crates/app/tests/common/mod.rs": "pub fn one() -> i32 { 1 }\n",
                "build_cache/CACHEDIR.TAG": "Signature: 8a477f597d28d172789f06886806bc55\n",
                "build_cache/generated.rs": "pub fn should_be_skipped() {}\n",
            })

            cfg = load_config(tmp)
            files = collect_files(tmp, cfg)
            self.assertNotIn("build_cache/generated.rs", files)
            rs_files = [p for p in files if p.endswith(".rs")]
            self.assertIn("crates/app/tests/common/mod.rs", rs_files)

            warnings: list[str] = []
            graph = discover_workspace(tmp, rs_files, {}, warnings)
            self.assertEqual(warnings, [])

            crates = {c.name: c for c in graph.crates}
            self.assertEqual(set(crates), {"alpha_core", "beta_app"})

            app = crates["beta_app"]
            self.assertEqual(app.deps["core_alias"], "alpha_core")
            self.assertEqual(app.deps["ext_alias"], "ext_pkg")

            target_tuples = {(t.name, t.kind, t.root_path) for t in app.targets}
            self.assertIn(("beta_app", "lib", "crates/app/src/lib.rs"), target_tuples)
            self.assertIn(("custom_cli", "bin", "crates/app/src/cli_entry.rs"), target_tuples)
            self.assertIn(("beta_app", "build", "crates/app/build.rs"), target_tuples)
            self.assertIn(("integration", "test", "crates/app/tests/integration.rs"), target_tuples)

            # tests/common/mod.rs must not be treated as a separate test target root
            target_roots = {t.root_path for t in app.targets}
            self.assertNotIn("crates/app/tests/common/mod.rs", target_roots)
            common_mod = graph.modules["crates/app/tests/common/mod.rs"]
            self.assertEqual(common_mod.parent_path, "crates/app/tests/integration.rs")
            self.assertTrue(common_mod.is_test_scope)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestRustSymbolsDocsAndGraph(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lantern_rust_graph_")
        self.repo = os.path.join(self.tmp, "repo")
        _write_files(self.repo, {
            "lantern.toml": '[project]\nname = "graphdemo"\n[index]\nlanguages = ["rust"]\n',
            "Cargo.toml": '[workspace]\nmembers = ["crates/*"]\n',
            "crates/core/Cargo.toml": (
                '[package]\nname = "alpha-core"\nversion = "0.1.0"\nedition = "2021"\n'
            ),
            "crates/core/src/lib.rs": (
                "pub mod deep;\n"
                "pub mod mid;\n"
                "pub mod child;\n\n"
                "pub use mid::CoreItem;\n\n"
                "pub fn root_helper() -> i32 {\n"
                "    7\n"
                "}\n"
            ),
            "crates/core/src/deep.rs": (
                "/// Core item docs across derive attribute.\n"
                "#[derive(Debug, Clone)]\n"
                "pub struct CoreItem {\n"
                "    pub value: i32,\n"
                "}\n\n"
                "impl CoreItem {\n"
                "    pub fn compute(&self) -> i32 {\n"
                "        self.value * 2\n"
                "    }\n"
                "}\n"
            ),
            "crates/core/src/mid.rs": "pub use crate::deep::CoreItem;\n",
            "crates/core/src/child.rs": (
                "use crate::root_helper;\n"
                "use crate::CoreItem;\n\n"
                "pub fn run_child(v: i32) -> i32 {\n"
                "    let item = CoreItem { value: v + root_helper() };\n"
                "    item.compute()\n"
                "}\n\n"
                "#[cfg(test)]\n"
                "mod tests {\n"
                "    use super::*;\n"
                "    use ext_only_in_test::Mock;\n\n"
                "    fn test_helper() -> i32 {\n"
                "        run_child(3)\n"
                "    }\n\n"
                "    #[test]\n"
                "    fn child_works() {\n"
                "        let _ = test_helper();\n"
                "        let _ = Mock::init();\n"
                "    }\n"
                "}\n"
            ),
            "crates/app/Cargo.toml": (
                '[package]\nname = "beta-app"\nversion = "0.1.0"\nedition = "2021"\n\n'
                '[dependencies]\n'
                'core_alias = { package = "alpha-core", path = "../core" }\n'
                'ext_alias = { package = "ext-pkg", version = "1.0" }\n'
            ),
            "crates/app/src/lib.rs": (
                "use core_alias::CoreItem;\n"
                "use ext_alias::Client;\n\n"
                "pub fn execute(v: i32) -> i32 {\n"
                "    let _ = Client::connect();\n"
                "    let item = CoreItem { value: v };\n"
                "    item.compute()\n"
                "}\n"
            ),
        })

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_docs_reexports_cycles_test_isolation_and_externals(self):
        idx = os.path.join(self.tmp, "index.sqlite")
        pkg = os.path.join(self.tmp, "pkg")
        run_index(self.repo, db_path=idx, log=lambda _: None)
        prepare(self.repo, pkg, index=idx, log=lambda _: None)

        con = sqlite3.connect(idx)
        try:
            # 1. Attribute-aware doc comment across #[derive(...)]
            row = con.execute(
                "SELECT s.start_line, s.documentation "
                "FROM symbols s JOIN files f ON f.id = s.file_id "
                "WHERE f.path = 'crates/core/src/deep.rs' AND s.name = 'CoreItem'"
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row[0], 2)  # #[derive(Debug, Clone)] line sits immediately below ///
            self.assertIn("Core item docs across derive attribute.", row[1] or "")

            # 2. Fixed-point pub use re-exports resolve directly to defining file; no mod edge
            includes = set(con.execute(
                "SELECT f1.path, f2.path FROM relationships r "
                "JOIN files f1 ON f1.id = r.src_file_id "
                "JOIN files f2 ON f2.id = r.dst_file_id "
                "WHERE r.kind = 'includes'"
            ).fetchall())
            self.assertNotIn(("crates/core/src/lib.rs", "crates/core/src/child.rs"), includes)
            self.assertIn(("crates/core/src/child.rs", "crates/core/src/deep.rs"), includes)
            self.assertIn(("crates/app/src/lib.rs", "crates/core/src/deep.rs"), includes)
            self.assertNotIn(("crates/app/src/lib.rs", "crates/core/src/lib.rs"), includes)
            self.assertNotIn(("crates/app/src/lib.rs", "crates/core/src/mid.rs"), includes)

            # 3. Inline #[cfg(test)] zero-edge isolation
            test_sids = {
                r[0] for r in con.execute(
                    "SELECT symbol_id FROM facts WHERE kind = 'test_scope' AND symbol_id IS NOT NULL"
                )
            }
            self.assertGreaterEqual(len(test_sids), 2)
            placeholders = ",".join("?" * len(test_sids))
            leaked = con.execute(
                f"SELECT kind, src_symbol_id, dst_symbol_id FROM relationships "
                f"WHERE src_symbol_id IN ({placeholders}) OR dst_symbol_id IN ({placeholders})",
                (*test_sids, *test_sids),
            ).fetchall()
            self.assertEqual(leaked, [])

            # External use inside #[cfg(test)] must not leak; production external_use resolves alias
            ext_facts = set(con.execute(
                "SELECT f.path, ft.value FROM facts ft JOIN files f ON f.id = ft.file_id "
                "WHERE ft.kind = 'external_use'"
            ).fetchall())
            self.assertIn(("crates/app/src/lib.rs", "ext_pkg"), ext_facts)
            self.assertNotIn(("crates/core/src/child.rs", "ext_only_in_test"), ext_facts)
        finally:
            con.close()

        # Zero lib.rs <-> child mod SCC cycles in prepared skeleton dependencies
        with open(os.path.join(pkg, "skeleton", "deps.json"), encoding="utf-8") as fh:
            deps = json.load(fh)
        self.assertEqual(deps["module"]["cycles"], [])
        self.assertEqual(deps["file_include_cycles"], [])

        # test_case facts carry production callees via cases_of() into tests/cases.jsonl
        ix = IndexView(idx)
        try:
            child_file = ix.file_by_path["crates/core/src/child.rs"]
            s = prepare_settings(load_config(self.repo))
            found_cases = cases_of(ix, child_file, s)
            self.assertEqual([c["name"] for c in found_cases], ["tests::child_works"])
            self.assertTrue(
                any("run_child" in key for key in found_cases[0].get("_callee_keys", [])),
                found_cases[0],
            )

            # external_use reaches precompute._detect_externals
            cfg = load_config(self.repo)
            external_libs, ext_ev = _detect_externals(ix, cfg)
            self.assertIn("ext_pkg", external_libs)
            self.assertIn("crates/app/src/lib.rs", ext_ev.get("ext_pkg", []))
        finally:
            ix.db.close()

        with open(os.path.join(pkg, "tests", "cases.jsonl"), encoding="utf-8") as fh:
            case_rows = [json.loads(line) for line in fh if line.strip()]
        by_name = {c["name"]: c for c in case_rows}
        self.assertIn("tests::child_works", by_name)
        self.assertTrue(
            any(q.endswith("run_child") for q in by_name["tests::child_works"]["calls"]),
            by_name["tests::child_works"],
        )
        self.assertIn("crates/core/src/child.rs", by_name["tests::child_works"]["reaches_files"])

        # external_use reaches build.py layer_model -> ext_use
        kdir = os.path.join(self.tmp, "knowledge_layers")
        kdb = os.path.join(self.tmp, "graphdemo.lantern.sqlite")
        _write_files(kdir, {
            "project.json": json.dumps({
                "name": "graphdemo",
                "title": "Graph Demo",
                "summary": "Demo project.",
            }),
            "concepts.json": json.dumps({
                "concepts": [
                    {
                        "id": "app",
                        "title": "App",
                        "order": 0,
                        "members": ["crates/app/src/lib.rs"],
                    }
                ],
                "flows": [],
            }),
            "layers.json": json.dumps({
                "layers": [
                    {
                        "id": "app",
                        "title": "App Layer",
                        "order": 0,
                        "members": ["crates/app/src/lib.rs"],
                    },
                    {
                        "id": "external",
                        "title": "External Crates",
                        "order": 1,
                        "members": [],
                        "external": {"ExtPkg": ["ext_pkg"]},
                    },
                ]
            }),
        })
        build_db(idx, kdir, kdb, log=lambda _: None)
        pdata = page_data(kdb, dot=False, render_math=False, log=lambda _: None)
        self.assertEqual(
            pdata["ext_use"].get("crates/app/src/lib.rs"),
            {"external": ["ExtPkg"]},
        )

    def test_inner_cfg_test_crate_macro_non_lib_target_and_url_boilerplate(self):
        repo = os.path.join(self.tmp, "reg_repo")
        idx = os.path.join(self.tmp, "reg_index.sqlite")
        _write_files(repo, {
            "lantern.toml": '[project]\nname = "regdemo"\n[index]\nlanguages = ["rust"]\n',
            "Cargo.toml": (
                '[package]\nname = "reg-demo"\nversion = "0.1.0"\nedition = "2021"\n\n'
                '[dependencies]\n'
                'ext-pkg = "1.0"\n'
            ),
            "src/lib.rs": (
                "use ext_pkg::Client;\n\n"
                "crate::wrap_items! {\n"
                "    pub mod wrapped;\n"
                "    pub fn macro_item() -> i32 { 1 }\n"
                "}\n\n"
                "mod inner_test;\n\n"
                "pub fn call_ext() -> i32 {\n"
                "    let _ = Client::ping();\n"
                "    wrapped::from_macro() + macro_item()\n"
                "}\n"
            ),
            "src/wrapped.rs": "pub fn from_macro() -> i32 { 42 }\n",
            "src/inner_test.rs": (
                "#![cfg(test)]\n\n"
                "use crate::wrapped::from_macro;\n\n"
                "#[test]\n"
                "fn inner_cfg_case() {\n"
                "    let _ = from_macro();\n"
                "}\n"
            ),
            "tests/ext_pkg.rs": "#[test]\nfn ext_smoke() {}\n",
        })

        run_index(repo, db_path=idx, log=lambda _: None)
        con = sqlite3.connect(idx)
        try:
            # 1. crate:: item-level macro descent discovers pub mod wrapped and inline items + calls
            calls = set(con.execute(
                "SELECT s1.name, s2.name FROM relationships r "
                "JOIN symbols s1 ON s1.id = r.src_symbol_id "
                "JOIN symbols s2 ON s2.id = r.dst_symbol_id "
                "WHERE r.kind = 'calls'"
            ).fetchall())
            self.assertIn(("call_ext", "from_macro"), calls)
            self.assertIn(("call_ext", "macro_item"), calls)

            # 2. Inner #![cfg(test)] isolates symbols, relationships, and statements
            inner_row = con.execute(
                "SELECT s.id FROM symbols s JOIN files f ON f.id = s.file_id "
                "WHERE f.path = 'src/inner_test.rs' AND s.name = 'inner_cfg_case'"
            ).fetchone()
            self.assertIsNotNone(inner_row)
            inner_sid = inner_row[0]
            test_scope_sids = {
                r[0] for r in con.execute(
                    "SELECT symbol_id FROM facts WHERE kind = 'test_scope' AND symbol_id IS NOT NULL"
                )
            }
            self.assertIn(inner_sid, test_scope_sids)
            leaked_rels = con.execute(
                "SELECT COUNT(*) FROM relationships "
                "WHERE src_symbol_id = ? OR dst_symbol_id = ? "
                "OR src_file_id = (SELECT id FROM files WHERE path = 'src/inner_test.rs')",
                (inner_sid, inner_sid),
            ).fetchone()[0]
            self.assertEqual(leaked_rels, 0)
            inner_stmts = con.execute(
                "SELECT COUNT(*) FROM statements WHERE symbol_id = ?",
                (inner_sid,),
            ).fetchone()[0]
            self.assertEqual(inner_stmts, 0)

            # 3. Non-lib test target tests/ext_pkg.rs does not suppress external_use for ext_pkg
            ext_facts = set(con.execute(
                "SELECT f.path, ft.value FROM facts ft JOIN files f ON f.id = ft.file_id "
                "WHERE ft.kind = 'external_use'"
            ).fetchall())
            self.assertIn(("src/lib.rs", "ext_pkg"), ext_facts)
        finally:
            con.close()

        # 4. readability.classify_boilerplate does not split on '//' inside URL string literal
        url_src = (
            "fn log_url() {\n"
            '    println!("http://example.com");\n'
            "    let keep = compute();\n"
            "    use_val(keep);\n"
            "}\n"
        )
        spans = classify_boilerplate("tests/url_log.rs", url_src, [], language="rust")
        self.assertEqual(spans, [(2, 2, "log", 1)])

    def test_macro_use_mod_resolves_calls_and_isolates_test_scope(self):
        repo = os.path.join(self.tmp, "macro_use_repo")
        idx = os.path.join(self.tmp, "macro_use_index.sqlite")
        _write_files(repo, {
            "lantern.toml": '[project]\nname = "macdemo"\n[index]\nlanguages = ["rust"]\n',
            "Cargo.toml": '[package]\nname = "macdemo"\nversion = "0.1.0"\nedition = "2021"\n',
            "src/lib.rs": (
                "#[macro_use]\n"
                "mod macros;\n"
                "#[macro_use(picked_mac)]\n"
                "mod selective;\n"
                "#[macro_use]\n"
                "mod inline_macs {\n"
                "    macro_rules! inline_mac {\n"
                "        ($v:expr) => { $v + 3 };\n"
                "    }\n"
                "}\n"
                "#[cfg(test)]\n"
                "#[macro_use]\n"
                "mod test_macros;\n"
                "mod worker;\n\n"
                "pub fn from_root(x: i32) -> i32 {\n"
                "    let a = shared_mac!(x);\n"
                "    let b = picked_mac!(a);\n"
                "    let c = inline_mac!(b);\n"
                "    let _ = hidden_mac!(c);\n"
                "    let _ = test_only_mac!(c);\n"
                "    c\n"
                "}\n"
            ),
            "src/macros.rs": (
                "macro_rules! shared_mac {\n"
                "    ($v:expr) => { $v + 1 };\n"
                "}\n\n"
                "#[cfg(test)]\n"
                "macro_rules! cfg_test_mac {\n"
                "    ($v:expr) => { $v };\n"
                "}\n"
            ),
            "src/selective.rs": (
                "macro_rules! picked_mac {\n"
                "    ($v:expr) => { $v * 2 };\n"
                "}\n\n"
                "macro_rules! hidden_mac {\n"
                "    ($v:expr) => { $v };\n"
                "}\n"
            ),
            "src/test_macros.rs": (
                "macro_rules! test_only_mac {\n"
                "    ($v:expr) => { $v };\n"
                "}\n"
            ),
            "src/worker.rs": (
                "pub fn from_sibling(v: i32) -> i32 {\n"
                "    let _ = cfg_test_mac!(v);\n"
                "    shared_mac!(v)\n"
                "}\n"
            ),
        })

        run_index(repo, db_path=idx, log=lambda _: None)
        con = sqlite3.connect(idx)
        try:
            calls = set(con.execute(
                "SELECT s1.name, f1.path, s2.name, f2.path FROM relationships r "
                "JOIN symbols s1 ON s1.id = r.src_symbol_id "
                "JOIN files f1 ON f1.id = s1.file_id "
                "JOIN symbols s2 ON s2.id = r.dst_symbol_id "
                "JOIN files f2 ON f2.id = s2.file_id "
                "WHERE r.kind = 'calls'"
            ).fetchall())
            self.assertIn(("from_root", "src/lib.rs", "shared_mac", "src/macros.rs"), calls)
            self.assertIn(("from_root", "src/lib.rs", "picked_mac", "src/selective.rs"), calls)
            self.assertIn(("from_root", "src/lib.rs", "inline_mac", "src/lib.rs"), calls)
            self.assertIn(("from_sibling", "src/worker.rs", "shared_mac", "src/macros.rs"), calls)
            self.assertFalse(any(dst == "hidden_mac" for _, _, dst, _ in calls), calls)
            self.assertFalse(any(dst == "test_only_mac" for _, _, dst, _ in calls), calls)
            self.assertFalse(any(dst == "cfg_test_mac" for _, _, dst, _ in calls), calls)
        finally:
            con.close()

        ix = IndexView(idx)
        try:
            file_calls = {
                (ix.path(r["sf"]), ix.path(r["df"]))
                for r in ix.rels
                if r["kind"] == "calls" and r["sf"] is not None and r["df"] is not None
            }
            self.assertIn(("src/lib.rs", "src/macros.rs"), file_calls)
            self.assertIn(("src/worker.rs", "src/macros.rs"), file_calls)
        finally:
            ix.db.close()

    def test_anonymous_const_block_indexes_impl_without_underscore_symbol(self):
        repo = os.path.join(self.tmp, "anon_const_repo")
        idx = os.path.join(self.tmp, "anon_const_index.sqlite")
        _write_files(repo, {
            "lantern.toml": '[project]\nname = "constdemo"\n[index]\nlanguages = ["rust"]\n',
            "Cargo.toml": '[package]\nname = "constdemo"\nversion = "0.1.0"\nedition = "2021"\n',
            "src/lib.rs": (
                "pub trait Runner {\n"
                "    fn run(&self) -> i32;\n"
                "}\n\n"
                "pub struct Worker {\n"
                "    pub base: i32,\n"
                "}\n\n"
                "const _: () = {\n"
                "    fn const_helper(x: i32) -> i32 {\n"
                "        x + 1\n"
                "    }\n\n"
                "    impl Runner for Worker {\n"
                "        fn run(&self) -> i32 {\n"
                "            const_helper(self.base)\n"
                "        }\n"
                "    }\n"
                "};\n\n"
                "#[cfg(test)]\n"
                "const _: () = {\n"
                "    pub struct TestWorker;\n\n"
                "    impl Runner for TestWorker {\n"
                "        fn run(&self) -> i32 {\n"
                "            0\n"
                "        }\n"
                "    }\n"
                "};\n"
            ),
        })

        run_index(repo, db_path=idx, log=lambda _: None)
        con = sqlite3.connect(idx)
        try:
            underscore_rows = con.execute("SELECT id, kind FROM symbols WHERE name = '_'").fetchall()
            self.assertEqual(underscore_rows, [])

            worker_id = con.execute(
                "SELECT id FROM symbols WHERE name = 'Worker' AND kind = 'struct'"
            ).fetchone()[0]
            runner_id = con.execute(
                "SELECT id FROM symbols WHERE name = 'Runner' AND kind = 'trait'"
            ).fetchone()[0]
            worker_run_id = con.execute(
                "SELECT id FROM symbols WHERE name = 'run' AND kind = 'method' AND parent_id = ?",
                (worker_id,),
            ).fetchone()[0]
            trait_run_id = con.execute(
                "SELECT id FROM symbols WHERE name = 'run' AND kind = 'method' AND parent_id = ?",
                (runner_id,),
            ).fetchone()[0]
            helper_id = con.execute(
                "SELECT id FROM symbols WHERE name = 'const_helper' AND kind = 'function'"
            ).fetchone()[0]

            rels = set(con.execute(
                "SELECT kind, src_symbol_id, dst_symbol_id FROM relationships"
            ).fetchall())
            self.assertIn(("inherits", worker_id, runner_id), rels)
            self.assertIn(("overrides", worker_run_id, trait_run_id), rels)
            self.assertIn(("calls", worker_run_id, helper_id), rels)

            # #[cfg(test)] const _: () = { ... } preserves test_scope isolation
            test_worker_id = con.execute(
                "SELECT id FROM symbols WHERE name = 'TestWorker' AND kind = 'struct'"
            ).fetchone()[0]
            test_sids = {
                r[0] for r in con.execute(
                    "SELECT symbol_id FROM facts WHERE kind = 'test_scope' AND symbol_id IS NOT NULL"
                )
            }
            self.assertIn(test_worker_id, test_sids)
            self.assertNotIn(("inherits", test_worker_id, runner_id), rels)
        finally:
            con.close()

    def test_foreign_type_extension_trait_impl_has_no_backwards_cycle(self):
        repo = os.path.join(self.tmp, "ext_trait_repo")
        idx = os.path.join(self.tmp, "ext_trait_index.sqlite")
        pkg = os.path.join(self.tmp, "ext_trait_pkg")
        _write_files(repo, {
            "lantern.toml": '[project]\nname = "extdemo"\n[index]\nlanguages = ["rust"]\n',
            "Cargo.toml": '[workspace]\nmembers = ["crates/*"]\n',
            "crates/upstream/Cargo.toml": (
                '[package]\nname = "upstream"\nversion = "0.1.0"\nedition = "2021"\n'
            ),
            "crates/upstream/src/lib.rs": (
                "pub struct UpstreamType {\n"
                "    pub val: i32,\n"
                "}\n"
            ),
            "crates/downstream/Cargo.toml": (
                '[package]\nname = "downstream"\nversion = "0.1.0"\nedition = "2021"\n\n'
                '[dependencies]\n'
                'upstream = { path = "../upstream" }\n'
            ),
            "crates/downstream/src/lib.rs": (
                "use upstream::UpstreamType;\n\n"
                "pub trait LocalTrait {\n"
                "    fn ext(&self) -> i32;\n"
                "}\n\n"
                "pub trait LocalMarker {}\n\n"
                "impl LocalTrait for UpstreamType {\n"
                "    fn ext(&self) -> i32 {\n"
                "        self.val + 1\n"
                "    }\n"
                "}\n\n"
                "impl LocalMarker for UpstreamType {}\n\n"
                "pub struct LocalType {\n"
                "    pub val: i32,\n"
                "}\n\n"
                "impl LocalTrait for LocalType {\n"
                "    fn ext(&self) -> i32 {\n"
                "        self.val\n"
                "    }\n"
                "}\n"
            ),
        })

        run_index(repo, db_path=idx, log=lambda _: None)
        prepare(repo, pkg, index=idx, log=lambda _: None)

        con = sqlite3.connect(idx)
        try:
            up_type_id = con.execute(
                "SELECT s.id FROM symbols s JOIN files f ON f.id = s.file_id "
                "WHERE f.path = 'crates/upstream/src/lib.rs' AND s.name = 'UpstreamType'"
            ).fetchone()[0]
            local_trait_id = con.execute(
                "SELECT s.id FROM symbols s JOIN files f ON f.id = s.file_id "
                "WHERE f.path = 'crates/downstream/src/lib.rs' AND s.name = 'LocalTrait'"
            ).fetchone()[0]
            local_marker_id = con.execute(
                "SELECT s.id FROM symbols s JOIN files f ON f.id = s.file_id "
                "WHERE f.path = 'crates/downstream/src/lib.rs' AND s.name = 'LocalMarker'"
            ).fetchone()[0]
            local_type_id = con.execute(
                "SELECT s.id FROM symbols s JOIN files f ON f.id = s.file_id "
                "WHERE f.path = 'crates/downstream/src/lib.rs' AND s.name = 'LocalType'"
            ).fetchone()[0]
            trait_ext_id = con.execute(
                "SELECT id FROM symbols WHERE name = 'ext' AND parent_id = ?",
                (local_trait_id,),
            ).fetchone()[0]
            up_ext_id = con.execute(
                "SELECT id FROM symbols WHERE name = 'ext' AND parent_id = ?",
                (up_type_id,),
            ).fetchone()[0]

            rels = set(con.execute(
                "SELECT kind, src_symbol_id, dst_symbol_id FROM relationships"
            ).fetchall())
            self.assertNotIn(("inherits", up_type_id, local_trait_id), rels)
            self.assertNotIn(("inherits", up_type_id, local_marker_id), rels)
            self.assertIn(("inherits", local_type_id, local_trait_id), rels)
            self.assertIn(("overrides", up_ext_id, trait_ext_id), rels)
            self.assertIn(("uses", up_ext_id, up_type_id), rels)
            self.assertIn(("uses", up_ext_id, local_trait_id), rels)

            # No symbol- or file-level edge may point backwards from upstream to downstream
            backwards = con.execute(
                "SELECT r.kind, sf.path, df.path FROM relationships r "
                "LEFT JOIN symbols ss ON ss.id = r.src_symbol_id "
                "LEFT JOIN symbols ds ON ds.id = r.dst_symbol_id "
                "JOIN files sf ON sf.id = COALESCE(r.src_file_id, ss.file_id) "
                "JOIN files df ON df.id = COALESCE(r.dst_file_id, ds.file_id) "
                "WHERE sf.path = 'crates/upstream/src/lib.rs' "
                "AND df.path = 'crates/downstream/src/lib.rs'"
            ).fetchall()
            self.assertEqual(backwards, [])
        finally:
            con.close()

        with open(os.path.join(pkg, "skeleton", "deps.json"), encoding="utf-8") as fh:
            deps = json.load(fh)
        self.assertEqual(deps["module"]["cycles"], [])
        self.assertEqual(deps["folder"]["cycles"], [])
        self.assertEqual(deps["file_include_cycles"], [])


class TestRustStatements(unittest.TestCase):
    def test_structured_statement_constructs(self):
        src = (
            "fn process(cfg: Config, items: &[Item]) -> Result<i32, Err> {\n"
            "    if let Config { enabled: true, .. } = cfg {\n"
            "        notify();\n"
            "    }\n"
            "    let Some(val) = load()? else {\n"
            "        return Err(fail());\n"
            "    };\n"
            "    match val {\n"
            "        Some(v) if v > 0 => handle(v)?,\n"
            "        _ => fallback(),\n"
            "    }\n"
            "    let out = step_a()?.step_b()?;\n"
            "    let _ = items.iter().map(|x| parse(x)?);\n"
            "    a <= b;\n"
            "    match val {\n"
            "        Some(v) => run_async(v),\n"
            "        None => run_default(),\n"
            "    }.await?;\n"
            "    Ok(out)\n"
            "}\n"
        )
        toks = tokenize(src)
        lines = src.splitlines()
        lbrace = next(i for i, t in enumerate(toks) if t.text == "{")
        rbrace = find_matching(toks, lbrace, "{", "}")
        self.assertIsNotNone(rbrace)

        stmts = extract_statements(toks, lbrace, rbrace, lines)

        # 1. if let with struct pattern before '='
        if_let = next(
            (i, row) for i, row in enumerate(stmts)
            if row[2] == "if" and "Config { enabled: true, .. } = cfg" in row[4].get("head", "")
        )
        if_let_idx, _ = if_let
        if_children = [row for row in stmts if row[3] == if_let_idx]
        self.assertEqual(len(if_children), 1)
        self.assertEqual(if_children[0][4].get("callee"), "notify")

        # 2. let ... else guard with try_ops and child return
        let_else = next(
            (i, row) for i, row in enumerate(stmts)
            if row[2] == "if" and row[4].get("head", "").startswith("let Some(val) else")
        )
        let_else_idx, let_else_row = let_else
        self.assertEqual(let_else_row[4].get("try_ops"), 1)
        guard_children = [row for row in stmts if row[3] == let_else_idx]
        self.assertEqual([c[2] for c in guard_children], ["return"])

        # 3. match arms with guard and try_ops
        sw_idx, _ = next((i, row) for i, row in enumerate(stmts) if row[2] == "switch")
        cases = [(i, row) for i, row in enumerate(stmts) if row[2] == "case" and row[3] == sw_idx]
        self.assertEqual(len(cases), 2)
        guarded_idx, guarded_row = cases[0]
        self.assertIn("Some(v) if v > 0", guarded_row[4].get("head", ""))
        guarded_body = [row for row in stmts if row[3] == guarded_idx]
        self.assertEqual(len(guarded_body), 1)
        self.assertEqual(guarded_body[0][4].get("try_ops"), 1)

        # 4. '?' try_ops counting (2 in chained call; 0 for '?' inside closure)
        decls = [row for row in stmts if row[2] == "decl"]
        chained = next(row for row in decls if row[4].get("lhs") == "out")
        self.assertEqual(chained[4].get("try_ops"), 2)
        closure_decl = next(row for row in decls if "map(|x| parse(x)?)" in row[4].get("head", ""))
        self.assertNotIn("try_ops", closure_decl[4])

        # 5. Comparison 'a <= b;' is not misparsed as assignment
        cmp_stmt = next(
            row for row in stmts if row[2] == "expr" and row[4].get("text") == "a <= b"
        )
        self.assertNotIn("lhs", cmp_stmt[4])

        # 6. Postfix '.await?;' after match folds into switch with no bogus trailing expr
        switches = [row for row in stmts if row[2] == "switch"]
        self.assertEqual(len(switches), 2)
        self.assertEqual(switches[1][4].get("try_ops"), 1)
        self.assertFalse(
            any(row[4].get("text", "").startswith(".await") for row in stmts),
            stmts,
        )

        # 7. Depth-0 implicit tail return
        self.assertEqual(stmts[-1][2], "return")
        self.assertEqual(stmts[-1][3], None)
        self.assertEqual(stmts[-1][4].get("expr"), "Ok(out)")

    def test_zero_statements_emitted_inside_test_scope(self):
        tmp = tempfile.mkdtemp(prefix="lantern_rust_stmts_")
        try:
            _write_files(tmp, {
                "lantern.toml": '[project]\nname = "stmtdemo"\n[index]\nlanguages = ["rust"]\n',
                "Cargo.toml": '[package]\nname = "stmtdemo"\nversion = "0.1.0"\nedition = "2021"\n',
                "src/lib.rs": (
                    "pub fn prod(x: i32) -> i32 {\n"
                    "    if x > 0 {\n"
                    "        return x;\n"
                    "    }\n"
                    "    0\n"
                    "}\n\n"
                    "#[cfg(test)]\n"
                    "mod tests {\n"
                    "    use super::*;\n"
                    "    #[test]\n"
                    "    fn check_prod() {\n"
                    "        let y = prod(1);\n"
                    "        assert_eq!(y, 1);\n"
                    "    }\n"
                    "}\n"
                ),
                "tests/smoke.rs": (
                    "#[test]\n"
                    "fn smoke_case() {\n"
                    "    let v = stmtdemo::prod(2);\n"
                    "    assert_eq!(v, 2);\n"
                    "}\n"
                ),
            })
            idx = os.path.join(tmp, "index.sqlite")
            run_index(tmp, db_path=idx, log=lambda _: None)

            con = sqlite3.connect(idx)
            try:
                prod_stmts = con.execute(
                    "SELECT COUNT(*) FROM statements st JOIN symbols s ON s.id = st.symbol_id "
                    "WHERE s.name = 'prod'"
                ).fetchone()[0]
                self.assertGreater(prod_stmts, 0)

                test_stmts = con.execute(
                    "SELECT COUNT(*) FROM statements st "
                    "JOIN facts ft ON ft.symbol_id = st.symbol_id "
                    "WHERE ft.kind = 'test_scope'"
                ).fetchone()[0]
                self.assertEqual(test_stmts, 0)

                integ_stmts = con.execute(
                    "SELECT COUNT(*) FROM statements st "
                    "JOIN files f ON f.id = st.file_id "
                    "WHERE f.path = 'tests/smoke.rs'"
                ).fetchone()[0]
                self.assertEqual(integ_stmts, 0)
            finally:
                con.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestRustEndToEndPipeline(unittest.TestCase):
    def test_end_to_end_lantern_run_level_0(self):
        tmp = tempfile.mkdtemp(prefix="lantern_rust_e2e_")
        try:
            repo = os.path.join(tmp, "repo")
            work = os.path.join(tmp, "work")
            html = os.path.join(tmp, "demo.html")

            _write_files(repo, {
                "lantern.toml": '[project]\nname = "ruste2e"\n[index]\nlanguages = ["rust"]\n',
                "Cargo.toml": '[workspace]\nmembers = ["crates/*"]\n',
                "crates/core/Cargo.toml": (
                    '[package]\nname = "alpha-core"\nversion = "0.1.0"\nedition = "2021"\n'
                ),
                "crates/core/src/lib.rs": (
                    "/// Public score accumulator.\n"
                    "#[derive(Debug, Default)]\n"
                    "pub struct Engine {\n"
                    "    pub base: i32,\n"
                    "}\n\n"
                    "impl Engine {\n"
                    "    /// Compute adjusted score.\n"
                    "    pub fn score(&self, delta: i32) -> i32 {\n"
                    "        internal_mix(self.base, delta)\n"
                    "    }\n"
                    "}\n\n"
                    "pub(crate) fn internal_mix(a: i32, b: i32) -> i32 {\n"
                    "    if b > 0 {\n"
                    "        a + b\n"
                    "    } else {\n"
                    "        a\n"
                    "    }\n"
                    "}\n\n"
                    "#[cfg(test)]\n"
                    "mod tests {\n"
                    "    use super::*;\n"
                    "    #[test]\n"
                    "    pub fn test_engine() {\n"
                    "        let e = Engine { base: 4 };\n"
                    "        assert_eq!(e.score(2), 6);\n"
                    "    }\n"
                    "}\n"
                ),
                "crates/cli/Cargo.toml": (
                    '[package]\nname = "beta-cli"\nversion = "0.1.0"\nedition = "2021"\n\n'
                    '[dependencies]\n'
                    'alpha-core = { path = "../core" }\n'
                ),
                "crates/cli/build.rs": (
                    "fn main() {\n"
                    "    println!(\"cargo:rerun-if-changed=build.rs\");\n"
                    "}\n"
                ),
                "crates/cli/src/main.rs": (
                    "use alpha_core::Engine;\n\n"
                    "fn main() {\n"
                    "    let engine = Engine { base: 10 };\n"
                    "    let _ = engine.score(5);\n"
                    "}\n"
                ),
            })

            with contextlib.redirect_stdout(io.StringIO()):
                rc = cli_main(["run", repo, "--out", html, "--work", work, "--level", "0"])
            self.assertEqual(rc, 0)

            idx = os.path.join(work, "index.sqlite")
            pkg = os.path.join(work, "pkg")
            kdir = os.path.join(work, "knowledge")

            # 1. Zero check errors
            errs = check_mod.check(kdir, idx, repo, log=lambda _: None)
            self.assertEqual(errs, [])

            # 2. Zero uncovered non-blank lines across all indexed Rust files after fill-regions
            content = knowledge_mod.load(kdir)
            regions_by_file = content.get("regions") or {}
            con = sqlite3.connect(idx)
            try:
                rust_files = con.execute(
                    "SELECT path, text FROM files WHERE language = 'rust' ORDER BY path"
                ).fetchall()
            finally:
                con.close()
            self.assertEqual(len(rust_files), 3)
            for rel_path, text in rust_files:
                unc, _ = fill_mod.uncovered(text.splitlines(), regions_by_file.get(rel_path) or [])
                self.assertEqual(unc, [], f"Uncovered non-blank lines in {rel_path}: {unc}")
            fill_stats = fill_mod.run(kdir, idx, repo, write=False, log=lambda _: None)
            self.assertEqual(fill_stats["after"], 0)

            # 3. entry_points includes binary main and excludes build.rs
            with open(os.path.join(pkg, "skeleton", "entry_points.json"), encoding="utf-8") as fh:
                eps = json.load(fh)
            ep_paths = {e["path"] for e in eps}
            self.assertIn("crates/cli/src/main.rs", ep_paths)
            self.assertNotIn("crates/cli/build.rs", ep_paths)

            # 4. public_symbols includes pub items and excludes pub(crate) and #[cfg(test)]
            ctx = Context(pkg)
            try:
                pub = prepare_checks.public_symbols(ctx)
            finally:
                ctx.ix.db.close()
            pub_names = {name for name, _path, _kind in pub}
            self.assertTrue(any(n.endswith("Engine") for n in pub_names), pub_names)
            self.assertTrue(any(n.endswith("score") for n in pub_names), pub_names)
            self.assertFalse(any("internal_mix" in n for n in pub_names), pub_names)
            self.assertFalse(any("test_engine" in n for n in pub_names), pub_names)

            # 4b. Cargo.toml manifests attach to their crate's cluster rather than spawning manifest-only concepts
            by_cid = {c["id"]: set(c.get("members") or []) for c in (content.get("concepts") or [])}
            self.assertIn("crates/core/Cargo.toml", by_cid.get("cluster-0", set()), by_cid)
            self.assertIn("crates/cli/Cargo.toml", by_cid.get("cluster-0", set()), by_cid)
            # 4c. Baseline concept titles skip generic 'src' leaf segments and stay unique among siblings
            sib_titles = {}
            for c in content.get("concepts") or []:
                self.assertNotEqual(c.get("title"), "Src", c)
                sib_titles.setdefault(c.get("parent"), []).append(c.get("title"))
            for parent_id, titles in sib_titles.items():
                self.assertEqual(len(titles), len(set(titles)), (parent_id, titles))

            # 5. Generated HTML builds cleanly
            self.assertTrue(os.path.isfile(html))
            self.assertGreater(os.path.getsize(html), 1024)
            if shutil.which("node"):
                smoke = os.path.join(HERE, "viewer_smoke.js")
                r = subprocess.run(["node", smoke, html], capture_output=True, text=True, check=True)
                res = json.loads(r.stdout)
                self.assertEqual(res["nerrors"], 0, res)
                self.assertEqual(res["bad"], [], res)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_reanchor_shifts_rust_regions_and_coverage_passes(self):
        tmp = tempfile.mkdtemp(prefix="lantern_rust_reanchor_")
        try:
            repo = os.path.join(tmp, "repo")
            idx = os.path.join(tmp, "index.sqlite")
            pkg = os.path.join(tmp, "pkg")
            kdir = os.path.join(tmp, "knowledge")

            lib_src = (
                "pub struct Counter {\n"
                "    pub value: i32,\n"
                "}\n\n"
                "impl Counter {\n"
                "    pub fn inc(&self, step: i32) -> i32 {\n"
                "        self.value + step\n"
                "    }\n"
                "}\n\n"
                "#[cfg(test)]\n"
                "mod tests {\n"
                "    use super::*;\n\n"
                "    #[test]\n"
                "    fn counts() {\n"
                "        let c = Counter { value: 1 };\n"
                "        assert_eq!(c.inc(2), 3);\n"
                "    }\n"
                "}\n"
            )
            _write_files(repo, {
                "lantern.toml": '[project]\nname = "reanchordemo"\n[index]\nlanguages = ["rust"]\n',
                "Cargo.toml": '[package]\nname = "reanchordemo"\nversion = "0.1.0"\nedition = "2021"\n',
                "src/lib.rs": lib_src,
            })

            run_index(repo, db_path=idx, log=lambda _: None)
            prepare(repo, pkg, index=idx, log=lambda _: None)

            src_lines = lib_src.split("\n")
            regions = [
                {
                    "lines": [1, 3],
                    "kind": "group",
                    "title": "Counter type",
                    "plain": "Holds the integer counter state.",
                    "sha256": line_hashes(src_lines, 1, 3)[0],
                },
                {
                    "lines": [6, 8],
                    "kind": "function",
                    "title": "Increment counter",
                    "plain": "Adds the requested step to the current value.",
                    "sha256": line_hashes(src_lines, 6, 8)[0],
                },
            ]
            _write_files(kdir, {
                "project.json": json.dumps({
                    "name": "reanchordemo",
                    "title": "Reanchor Demo",
                    "summary": "Small Rust crate for reanchor and coverage checks.",
                }),
                "concepts.json": json.dumps({
                    "concepts": [
                        {
                            "id": "root",
                            "title": "Root",
                            "plain": "Crate implementation and manifest.",
                            "members": ["Cargo.toml", "src/lib.rs"],
                        }
                    ],
                    "flows": [],
                }),
                "files/Cargo.toml.json": json.dumps({
                    "path": "Cargo.toml",
                    "note": {"plain": "Package manifest for the demo crate."},
                }),
                "files/src/lib.rs.json": json.dumps({
                    "path": "src/lib.rs",
                    "note": {"plain": "Counter struct, increment method, and unit test."},
                    "symbols": {
                        "reanchordemo::Counter@src/lib.rs": {
                            "plain": "Integer counter state holder."
                        },
                        "reanchordemo::Counter::inc@src/lib.rs": {
                            "plain": "Returns value plus step."
                        },
                        "tests::counts@src/lib.rs": {
                            "plain": "Verifies Counter::inc adds step to value."
                        },
                    },
                    "regions": regions,
                }),
            })

            stamp(kdir, repo, index=idx, log=lambda _: None)

            cov = prepare_checks.coverage(pkg, kdir)
            self.assertTrue(cov["pass"], cov)
            for gate_name in ("file notes", "regions", "public symbol notes", "test case notes"):
                self.assertTrue(cov["gates"][gate_name]["pass"], cov["gates"][gate_name])

            # Insert 3 lines at the top of src/lib.rs and reanchor regions
            prefix = "// Top banner line 1\n// Top banner line 2\n\n"
            with open(os.path.join(repo, "src", "lib.rs"), "w", encoding="utf-8") as fh:
                fh.write(prefix + lib_src)

            rep = reanchor(kdir, repo, write=True, log=lambda _: None, today="2026-12-06")
            self.assertEqual(rep["failed"], [])
            shifted = knowledge_mod.load(kdir)["regions"]["src/lib.rs"]
            self.assertEqual([r["lines"] for r in shifted], [[4, 6], [9, 11]])

            # Re-index after edit and confirm moved regions pass check without region errors
            run_index(repo, db_path=idx, log=lambda _: None)
            errs = check_mod.check(kdir, idx, repo, log=lambda _: None)
            region_errs = [e for e in errs if e.startswith("regions ")]
            self.assertEqual(region_errs, [], errs)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
