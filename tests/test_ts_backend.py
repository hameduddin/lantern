"""End-to-end tests for the stdlib-only TypeScript and JavaScript indexer backend."""

import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest

from lantern import check as check_mod
from lantern import fill as fill_mod
from lantern.build import build
from lantern.generate.driver import run_generation
from lantern.index import run_index
from lantern.kdb import build_db
from lantern.prepare import prepare

HERE = os.path.dirname(os.path.abspath(__file__))


class TestTypeScriptBackend(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lantern_ts_test_")
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(os.path.join(self.repo, "src", "core"), exist_ok=True)
        os.makedirs(os.path.join(self.repo, "src", "web"), exist_ok=True)
        with open(os.path.join(self.repo, "lantern.toml"), "w", encoding="utf-8") as f:
            f.write('[project]\nname = "tsdemo"\n[index]\nlanguages = ["typescript", "javascript"]\n')

        with open(os.path.join(self.repo, "src", "core", "types.ts"), "w", encoding="utf-8") as f:
            f.write(
                "/** Core item descriptor. */\n"
                "export interface Item {\n"
                "  id: string;\n"
                "  weight: number;\n"
                "}\n\n"
                "export type ScoreMap = Record<string, number>;\n\n"
                "export enum Mode {\n"
                "  Fast = 1,\n"
                "  Accurate = 2,\n"
                "}\n\n"
                "/** Base processor contract. */\n"
                "export class BaseProcessor {\n"
                "  normalize(value: number): number {\n"
                "    if (value < 0) {\n"
                "      return 0;\n"
                "    }\n"
                "    return value;\n"
                "  }\n"
                "}\n"
            )

        with open(os.path.join(self.repo, "src", "core", "engine.ts"), "w", encoding="utf-8") as f:
            f.write(
                'import { BaseProcessor, Item, Mode } from "./types.js";\n\n'
                "/** Computes weighted scores for items. */\n"
                "export class ScoreEngine extends BaseProcessor {\n"
                "  constructor(private mode: Mode) {\n"
                "    super();\n"
                "  }\n\n"
                "  scoreAll(items: Item[]): number {\n"
                "    let total = 0;\n"
                "    for (const item of items) {\n"
                "      total += this.normalize(item.weight);\n"
                "    }\n"
                "    return total;\n"
                "  }\n"
                "}\n\n"
                "/** Helper arrow function creating a default engine. */\n"
                "export const createEngine = (mode: Mode): ScoreEngine => {\n"
                "  return new ScoreEngine(mode);\n"
                "};\n"
            )

        with open(os.path.join(self.repo, "src", "web", "app.js"), "w", encoding="utf-8") as f:
            f.write(
                'import { createEngine } from "../core/engine";\n'
                'import { Mode } from "../core/types";\n\n'
                "/** Entry point running a sample batch. */\n"
                "export function runApp(items) {\n"
                "  const engine = createEngine(Mode.Fast);\n"
                "  return engine.scoreAll(items);\n"
                "}\n"
            )

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_ts_js_index_prepare_fill_check_build_and_smoke(self):
        idx = os.path.join(self.tmp, "index.sqlite")
        pkg = os.path.join(self.tmp, "pkg")
        kdir = os.path.join(self.tmp, "knowledge")
        kdb = os.path.join(self.tmp, "tsdemo.lantern.sqlite")
        html = os.path.join(self.tmp, "tsdemo.html")

        counts = run_index(self.repo, db_path=idx, log=lambda _: None)
        self.assertEqual(counts["files"], 3)
        self.assertGreaterEqual(counts["symbols"], 8)

        con = sqlite3.connect(idx)
        try:
            syms = {r[0]: (r[1], r[2]) for r in con.execute("SELECT qualified_name, kind, documentation FROM symbols")}
            self.assertIn("types.Item", syms)
            self.assertIn("types.ScoreMap", syms)
            self.assertIn("types.Mode", syms)
            self.assertIn("types.BaseProcessor", syms)
            self.assertIn("engine.ScoreEngine", syms)
            self.assertIn("engine.ScoreEngine.scoreAll", syms)
            self.assertIn("engine.createEngine", syms)
            self.assertIn("app.runApp", syms)
            self.assertIn("Core item descriptor", syms["types.Item"][1] or "")
            self.assertIn("Computes weighted scores", syms["engine.ScoreEngine"][1] or "")

            rels = set(con.execute("SELECT kind FROM relationships").fetchall())
            rel_kinds = {r[0] for r in rels}
            self.assertIn("includes", rel_kinds)
            self.assertIn("inherits", rel_kinds)
            self.assertIn("calls", rel_kinds)
        finally:
            con.close()

        prepare(self.repo, pkg, index=idx, log=lambda _: None)
        st = run_generation(pkg, kdir, self.repo, level=0, log=lambda _: None)
        self.assertEqual(st["check_errors"], 0, st.get("check_error_samples"))

        fill_mod.run(kdir, idx, self.repo, write=True, log=lambda _: None)
        errs = check_mod.check(kdir, idx, self.repo, log=lambda _: None)
        self.assertEqual(errs, [])

        build_db(idx, kdir, kdb, log=lambda _: None)
        build(kdb, html, dot=False, render_math=False, log=lambda _: None)
        self.assertTrue(os.path.isfile(html))

        if shutil.which("node"):
            smoke = os.path.join(HERE, "viewer_smoke.js")
            r = subprocess.run(["node", smoke, html], capture_output=True, text=True, check=True)
            res = json.loads(r.stdout)
            self.assertEqual(res["nerrors"], 0, res)
            self.assertEqual(res["bad"], [], res)

    def test_cli_run_one_command(self):
        from lantern.cli import main
        out_dir = os.path.join(self.tmp, "run_out")
        work = os.path.join(self.tmp, "run_work")
        rc = main(["run", self.repo, "--dir", out_dir, "--work", work, "--level", "0", "--embed-db"])
        self.assertEqual(rc, 0)
        self.assertTrue(os.path.isfile(os.path.join(out_dir, "index.html")))
        self.assertTrue(os.path.isdir(os.path.join(out_dir, "data")))

    def test_ts_tsx_corner_cases_and_snap_rounded_odd_paths(self):
        from lantern.build import _snap_rounded_edges
        corner_repo = os.path.join(self.tmp, "corner_repo")
        os.makedirs(os.path.join(corner_repo, "sub"), exist_ok=True)
        with open(os.path.join(corner_repo, "lantern.toml"), "w", encoding="utf-8") as f:
            f.write('[project]\nname = "corners"\n[index]\nlanguages = ["typescript"]\n')
        with open(os.path.join(corner_repo, "index.ts"), "w", encoding="utf-8") as f:
            f.write(
                "function helper(x: string): string { return x; }\n"
                "export default helper;\n"
            )
        with open(os.path.join(corner_repo, "sub", "widget.tsx"), "w", encoding="utf-8") as f:
            f.write(
                'import helper from "..";\n'
                'export const handler: (x: number) => string = (x) => `val=${helper("}")}`;\n'
                'export function renderBox<T extends { id: string }>(item: T): null | { a: number } {\n'
                '  const el = <><div>{item.id}</div><span>{handler(1)}</span></>;\n'
                '  return el ? { a: 1 } : null;\n'
                '}\n'
                'export class Store {\n'
                '  get(key: string): string { return helper(key); }\n'
                '  set(key: string, val: string): void { void key; void val; }\n'
                '  async(fn: () => void): void { fn(); }\n'
                '}\n'
            )
        idx = os.path.join(self.tmp, "corners.sqlite")
        run_index(corner_repo, db_path=idx, log=lambda _: None)
        con = sqlite3.connect(idx)
        try:
            qnames = {r[0] for r in con.execute("SELECT qualified_name FROM symbols")}
            self.assertIn("widget.handler", qnames)
            self.assertIn("widget.renderBox", qnames)
            self.assertIn("widget.Store.get", qnames)
            self.assertIn("widget.Store.set", qnames)
            self.assertIn("widget.Store.async", qnames)
            rels = {(r[0], r[1]) for r in con.execute(
                "SELECT r.kind, f2.path FROM relationships r LEFT JOIN files f2 ON f2.id = r.dst_file_id"
            )}
            self.assertIn(("includes", "index.ts"), rels)
            calls = {r[0] for r in con.execute(
                "SELECT s.qualified_name FROM relationships r JOIN symbols s ON s.id = r.dst_symbol_id WHERE r.kind='calls'"
            )}
            self.assertIn("index.helper", calls)
            self.assertIn("widget.handler", calls)
        finally:
            con.close()

        # _snap_rounded_edges must never crash on odd-arg SVG path commands (H/V/A)
        odd_svg = (
            '<svg><g id="n1" class="node"><path d="M0,0 C1,1 2,2 3,3 H10"/></g>'
            '<g id="e0" class="edge"><path d="M0,0 L10,10 V20"/></g></svg>'
        )
        self.assertIsInstance(_snap_rounded_edges(odd_svg), str)


if __name__ == "__main__":
    unittest.main()
