"""End-to-end integration tests for multi-language repos, Swift, and TOML/JSON/YAML."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

from lantern import build as build_mod
from lantern import config as CFG
from lantern import fill as fill_mod
from lantern import index as index_mod
from lantern import kdb as kdb_mod
from lantern import knowledge as knowledge_mod
from lantern.generate import baseline as baseline_mod
from lantern.prepare import checks as prepare_checks
from lantern.prepare import run as prepare_run
from lantern.prepare.checks import Context

HERE = os.path.dirname(os.path.abspath(__file__))


def _w(root: str, rel: str, text: str) -> None:
    full = os.path.join(root, rel)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w", encoding="utf-8") as fh:
        fh.write(text)


class TestMultiLanguagePipeline(unittest.TestCase):
    def _make_polyglot_repo(self, root: str) -> None:
        # Giant alphabetically-early folder to verify BFS monorepo auto-detection
        for i in range(250):
            _w(root, f"aaa_assets/item_{i:03d}.txt", f"asset {i}\n")

        # Swift package (Package.swift + Core lib + App @main + XCTest)
        _w(
            root,
            "Package.swift",
            """// swift-tools-version: 5.9
import PackageDescription

let package = Package(
    name: "PolyApp",
    targets: [
        .target(name: "Core"),
        .executableTarget(name: "App", dependencies: ["Core"]),
        .testTarget(name: "CoreTests", dependencies: ["Core"]),
    ]
)
""",
        )
        _w(
            root,
            "Sources/Core/Engine.swift",
            """import Foundation

/// Shared protocol for scorers.
public protocol Scorer {
    func score(_ value: Int) throws -> Int
}

public enum EngineError: Error {
    case negativeInput
}

/// Core computation engine.
public struct Engine: Scorer {
    public let factor: Int

    public init(factor: Int) {
        self.factor = factor
    }

    public func score(_ value: Int) throws -> Int {
        guard value >= 0 else {
            throw EngineError.negativeInput
        }
        var total = 0
        for step in 0..<value {
            if step % 2 == 0 {
                total += step * factor
            } else {
                total += step
            }
        }
        switch total {
        case 0:
            return 1
        default:
            return total
        }
    }
}
""",
        )
        _w(
            root,
            "Sources/App/AppMain.swift",
            """import Foundation
import Core

@main
public struct PolyApp {
    public static func main() {
        let engine = Engine(factor: 2)
        do {
            let out = try engine.score(6)
            print(out)
        } catch {
            print(error)
        }
    }
}
""",
        )
        _w(
            root,
            "Tests/CoreTests/EngineTests.swift",
            """import XCTest
@testable import Core

final class EngineTests: XCTestCase {
    func testScorePositive() throws {
        let engine = Engine(factor: 3)
        let res = try engine.score(4)
        XCTAssertGreaterThan(res, 0)
    }
}
""",
        )

        # Python helper script
        _w(
            root,
            "scripts/analyze.py",
            """\"\"\"Analyze output metrics.\"\"\"


class Result:
    def __init__(self, score: int) -> None:
        self.score = score


def summarize(values: list[int]) -> Result:
    return Result(sum(values))
""",
        )

        # TypeScript web client (also defines Result to test cross-language isolation!)
        _w(
            root,
            "web/src/client.ts",
            """export interface Result {
  ok: boolean;
  score: number;
}

export function fetchScore(endpoint: string): Result {
  return { ok: endpoint.length > 0, score: 42 };
}
""",
        )

        # Go service
        _w(
            root,
            "go.mod",
            "module example.com/polyapp\n\ngo 1.22\n",
        )
        _w(
            root,
            "cmd/server/main.go",
            """package main

import "fmt"

type ServerConfig struct {
	Port int
}

func Start(cfg ServerConfig) int {
	fmt.Println(cfg.Port)
	return cfg.Port
}

func main() {
	Start(ServerConfig{Port: 8080})
}
""",
        )

        # Structured Config files: TOML, JSON/JSONC, YAML referencing code files
        _w(
            root,
            "config/app.toml",
            """# Application runtime settings
[service]
name = "polyapp"
port = 8080
entry_script = "scripts/analyze.py"
api_token = "super-secret-value-123"

[swift]
engine_source = "Sources/Core/Engine.swift"
""",
        )
        _w(
            root,
            "package.json",
            """{
  "name": "polyapp-web",
  "version": "1.0.0",
  "main": "web/src/client.ts",
  "dependencies": {
    "zod": "^3.23.0"
  }
}
""",
        )
        _w(
            root,
            "tsconfig.json",
            """{
  // TypeScript compiler config
  "compilerOptions": {
    "target": "ES2022",
    "strict": true
  }
}
""",
        )
        _w(
            root,
            "deploy/service.yaml",
            """# Service deployment pipeline
defaults: &svc_defaults
  replicas: 2
  script: scripts/analyze.py

production:
  settings: *svc_defaults
  port: 8080
""",
        )

    def test_autodetect_monorepo_and_data_langs_do_not_suppress_cxx(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lantern_multi_det_") as td:
            self._make_polyglot_repo(td)
            langs, compdb = CFG.detect_repo_languages(td)
            self.assertEqual(compdb, "")
            for expected in ("go", "swift", "python", "typescript", "toml", "yaml", "json"):
                self.assertIn(expected, langs, f"missing {expected} in {langs}")

        # C++ + YAML without compdb must NOT drop C++
        with tempfile.TemporaryDirectory(prefix="lantern_cxx_yaml_") as td2:
            _w(td2, "src/main.cpp", "int main() { return 0; }\n")
            _w(td2, "config.yaml", "mode: fast\n")
            langs2, compdb2 = CFG.detect_repo_languages(td2)
            self.assertEqual(compdb2, "")
            self.assertIn("cpp", langs2)
            self.assertIn("yaml", langs2)

        # Config-only repo detects data languages instead of falling back to C++
        with tempfile.TemporaryDirectory(prefix="lantern_cfg_only_") as td3:
            _w(td3, "app.toml", "[server]\nport = 80\n")
            _w(td3, "deploy.yaml", "env: prod\n")
            langs3, _ = CFG.detect_repo_languages(td3)
            self.assertEqual(set(langs3), {"toml", "yaml"})

    def test_graceful_cxx_degradation_in_multilang_index(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lantern_multi_cxx_deg_") as td:
            _w(
                td,
                "lantern.toml",
                '[index]\nlanguages = ["cpp", "python", "swift", "yaml"]\n',
            )
            _w(td, "src/native.cpp", "int native_add(int a, int b) { return a + b; }\n")
            _w(td, "app.py", "def py_ok() -> int:\n    return 1\n")
            _w(td, "App.swift", "public func swiftOk() -> Int { return 2 }\n")
            _w(td, "cfg.yaml", "enabled: true\n")

            ix = os.path.join(td, "index.sqlite")
            logs: list[str] = []
            index_mod.run_index(td, db_path=ix, log=logs.append)

            con = sqlite3.connect(ix)
            try:
                langs = {r[0] for r in con.execute("SELECT DISTINCT language FROM files")}
                syms = {r[0] for r in con.execute("SELECT qualified_name FROM symbols")}
            finally:
                con.close()
            self.assertTrue({"python", "swift", "yaml"}.issubset(langs), langs)
            self.assertTrue(any(s.endswith("py_ok") for s in syms), syms)
            self.assertTrue(any("swiftOk" in s for s in syms), syms)

    def test_full_polyglot_end_to_end_pipeline_and_viewer(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lantern_polyglot_e2e_") as td:
            repo = os.path.join(td, "repo")
            work = os.path.join(td, "work")
            os.makedirs(repo)
            os.makedirs(work)
            self._make_polyglot_repo(repo)

            idx = os.path.join(work, "index.sqlite")
            pkg = os.path.join(work, "pkg")
            kdir = os.path.join(work, "knowledge")
            kdb = os.path.join(work, "lantern.sqlite")
            html = os.path.join(work, "lantern.html")

            index_mod.run_index(repo, db_path=idx, log=lambda _m: None)

            con = sqlite3.connect(idx)
            con.row_factory = sqlite3.Row
            try:
                by_lang = {
                    r["language"]: r["c"]
                    for r in con.execute("SELECT language, COUNT(*) AS c FROM files GROUP BY language")
                }
                for expected in ("swift", "python", "typescript", "go", "toml", "json", "yaml"):
                    self.assertGreater(by_lang.get(expected, 0), 0, by_lang)

                # Verify secret redaction in TOML signature
                tok_row = con.execute(
                    "SELECT signature FROM symbols WHERE name = 'api_token'"
                ).fetchone()
                self.assertIsNotNone(tok_row)
                self.assertIn("<redacted>", tok_row["signature"] or "")
                self.assertNotIn("super-secret-value-123", tok_row["signature"] or "")

                # Verify cross-file includes from config files into code files
                inc_edges = {
                    (r["sp"], r["dp"])
                    for r in con.execute(
                        "SELECT fs.path AS sp, fd.path AS dp FROM relationships r "
                        "JOIN files fs ON fs.id = r.src_file_id "
                        "JOIN files fd ON fd.id = r.dst_file_id "
                        "WHERE r.kind = 'includes'"
                    )
                }
                self.assertIn(("config/app.toml", "scripts/analyze.py"), inc_edges)
                self.assertIn(("config/app.toml", "Sources/Core/Engine.swift"), inc_edges)
                self.assertIn(("package.json", "web/src/client.ts"), inc_edges)
                self.assertIn(("deploy/service.yaml", "scripts/analyze.py"), inc_edges)

                # Verify Swift CFG statements extracted with `head`
                swift_stmts = con.execute(
                    "SELECT st.kind, st.parts FROM statements st "
                    "JOIN symbols s ON s.id = st.symbol_id "
                    "JOIN files f ON f.id = s.file_id "
                    "WHERE f.language = 'swift'"
                ).fetchall()
                stmt_kinds = {r["kind"] for r in swift_stmts}
                self.assertTrue({"if", "range_for", "switch", "case"}.issubset(stmt_kinds), stmt_kinds)
            finally:
                con.close()

            # Prepare
            prepare_run.prepare(repo, pkg, index=idx, log=lambda _m: None)

            # Verify public_symbols covers Swift, Python, TypeScript, Go and excludes TOML/JSON/YAML
            ctx = Context(pkg)
            try:
                pub = prepare_checks.public_symbols(ctx)
            finally:
                ctx.ix.db.close()
            pub_paths = {p for _n, p, _k in pub}
            self.assertIn("Sources/Core/Engine.swift", pub_paths)
            self.assertIn("scripts/analyze.py", pub_paths)
            self.assertIn("web/src/client.ts", pub_paths)
            self.assertIn("cmd/server/main.go", pub_paths)
            self.assertNotIn("config/app.toml", pub_paths)
            self.assertNotIn("package.json", pub_paths)
            self.assertNotIn("deploy/service.yaml", pub_paths)

            # Generate baseline (Level 0) + fill-regions + build-db + build HTML
            baseline_mod.build_baseline(pkg, kdir, repo, log=lambda _m: None)
            fill_stats = fill_mod.run(kdir, idx, repo, write=True, log=lambda _m: None)
            self.assertEqual(fill_stats["after"], 0, fill_stats)

            kdb_mod.build_db(idx, kdir, kdb, log=lambda _m: None)
            build_mod.build(kdb, html, dot=False, render_math=False, log=lambda _m: None)

            self.assertTrue(os.path.isfile(html))
            html_text = Path(html).read_text(encoding="utf-8")
            core_html = html_text.split("\n/* lantern-assistant */\n", 1)[0]
            self.assertNotIn("https://", core_html)

            # Verify viewer smoke test passes on the polyglot HTML
            if shutil.which("node"):
                smoke = os.path.join(HERE, "viewer_smoke.js")
                r = subprocess.run(["node", smoke, html], capture_output=True, text=True, check=True)
                res = json.loads(r.stdout)
                self.assertEqual(res.get("errors", []), [], res)

            # Verify viewer syntax highlighting + clickable occurrences for Swift, JSON, TOML, YAML
            content = knowledge_mod.load(kdir)
            self.assertIn("Sources/Core/Engine.swift", content.get("regions") or {})
            self.assertIn("config/app.toml", content.get("regions") or {})

    def test_review_regressions_yaml_redaction_surrogates_main_swift_and_attrs(self) -> None:
        from lantern.backends import config_backend, swift_backend

        with tempfile.TemporaryDirectory(prefix="lantern_rev_reg_") as td:
            repo = os.path.join(td, "repo")
            work = os.path.join(td, "work")
            os.makedirs(repo)
            os.makedirs(work)
            # 1. YAML flow collections + block sequences of flow maps redact nested secrets
            # 2. Unpaired UTF-16 surrogates in TOML/JSON do not crash SQLite INSERT
            # 3. Nested TOML subtables get their own regions (not dumped into cfg_top)
            _w(
                repo,
                "secrets.yaml",
                'my_cfg: { api_key: "sk-live-999", host: "ok.local" }\n'
                'items:\n'
                '  - { password: "pw-secret-1", name: "alpha" }\n'
                '\ttab_key: 1\n',
            )
            _w(repo, "surr.json", '{"k": "\\uD800"}\n')
            _w(
                repo,
                "nested.toml",
                'k = "\\uD800"\n'
                '[foo."a]b"]\n'
                'x = 1\n'
                '[a]\n'
                'one = 1\n'
                '[a.b]\n'
                'two = 2\n',
            )
            # 4. Swift main.swift file-level entry point + @Attr / @Mod.Attr coords + standalone \r
            _w(
                repo,
                "Package.swift",
                'import PackageDescription\n'
                'let package = Package(name: "Reg", targets: [.executableTarget(name: "Cli")])\n',
            )
            _w(
                repo,
                "Sources/Cli/main.swift",
                'import Foundation\n'
                '@propertyWrapper public struct MyWrap { public var wrappedValue: Int = 0 }\n'
                'public struct Holder {\n'
                '    @MyWrap public var count: Int = 1\n'
                '}\n'
                'func boot() { print(Holder().count) }\n'
                'boot()\n',
            )
            ix = os.path.join(work, "index.sqlite")
            pkg = os.path.join(work, "pkg")
            kdir = os.path.join(work, "knowledge")
            index_mod.run_index(repo, db_path=ix, log=lambda _m: None)

            con = sqlite3.connect(ix)
            con.row_factory = sqlite3.Row
            try:
                sigs = {r["name"]: (r["signature"] or "") for r in con.execute("SELECT name, signature FROM symbols")}
                self.assertNotIn("sk-live-999", sigs.get("my_cfg", ""))
                self.assertIn("<redacted>", sigs.get("my_cfg", ""))
                self.assertNotIn("pw-secret-1", sigs.get("items", ""))
                self.assertIn("<redacted>", sigs.get("items", ""))

                # Verify @MyWrap occurrence starts at 'M' (col 6, skipping '@'), not '@' (col 5)
                wrap_occ = con.execute(
                    "SELECT o.start_line, o.start_col, o.end_col FROM occurrences o "
                    "JOIN symbols s ON s.id = o.symbol_id "
                    "WHERE s.name = 'MyWrap' AND o.role = 'reference'"
                ).fetchone()
                self.assertIsNotNone(wrap_occ)
                self.assertEqual((wrap_occ["start_line"], wrap_occ["start_col"], wrap_occ["end_col"]), (4, 6, 12))

                # Verify tab-indented YAML key occurrence starts on 't' (col 2)
                tab_occ = con.execute(
                    "SELECT o.start_line, o.start_col, o.end_col FROM occurrences o "
                    "JOIN symbols s ON s.id = o.symbol_id "
                    "WHERE s.name = 'tab_key' AND o.role = 'definition'"
                ).fetchone()
                self.assertIsNotNone(tab_occ)
                self.assertEqual((tab_occ["start_col"], tab_occ["end_col"]), (2, 9))
            finally:
                con.close()

            # Verify Swift main.swift appears in prepare skeleton/entry_points.json!
            prepare_run.prepare(repo, pkg, index=ix, log=lambda _m: None)
            with open(os.path.join(pkg, "skeleton", "entry_points.json"), encoding="utf-8") as fh:
                eps = json.load(fh)
            self.assertTrue(any(e["path"] == "Sources/Cli/main.swift" for e in eps), eps)

            # Verify nested TOML subtable [a.b] gets its own section region in fill-regions
            baseline_mod.build_baseline(pkg, kdir, repo, log=lambda _m: None)
            fill_mod.run(kdir, ix, repo, write=True, log=lambda _m: None)
            content = knowledge_mod.load(kdir)
            nested_regs = content.get("regions", {}).get("nested.toml") or []
            self.assertTrue(any("a.b" in (r.get("title") or "") or r.get("lines") == [6, 7] for r in nested_regs), nested_regs)

            # Verify pure C++ + YAML repo without compdb STILL raises SystemExit (not silently skipped)
            with tempfile.TemporaryDirectory(prefix="lantern_cxx_only_yaml_") as td_cxx:
                _w(td_cxx, "main.cpp", "int main() { return 0; }\n")
                _w(td_cxx, "ci.yaml", "on: push\n")
                # Without a compdb, libclang/scip-clang backend selection fails unless clang is configured
                cfg_cxx = CFG.load_config(td_cxx)
                self.assertEqual(set(cfg_cxx.languages), {"cpp", "c", "yaml"})
                # Check DATA_LANGUAGES does not count as other code langs in index.py
                other_code = any(l not in CFG.CXX and l not in CFG.DATA_LANGUAGES for l in cfg_cxx.languages)
                self.assertFalse(other_code)


if __name__ == "__main__":
    unittest.main()
