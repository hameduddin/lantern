"""Tests for offline multi-hop impact & path explorer (`lantern/trace.py` and `lantern trace`)."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

from lantern.cli import main as cli_main
from lantern.index import run_index
from lantern.trace import TraceError, TraceGraph, format_impact_text, format_paths_text


def _write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


class TraceTests(unittest.TestCase):
    def _make_chain_repo(self, root: str) -> str:
        """Create a 4-hop Python call chain: cli.py -> service.py -> engine.py -> storage.py,
        plus an alternate 2-hop path cli.py -> engine.py -> storage.py."""
        _write(os.path.join(root, "lantern.toml"), '[project]\nname = "chain"\n\n[index]\nlanguages = ["python"]\n')
        _write(os.path.join(root, "storage.py"), "def save(v: int) -> int:\n    return v + 1\n")
        _write(
            os.path.join(root, "engine.py"),
            "from storage import save\n\ndef compute(v: int) -> int:\n    return save(v * 2)\n",
        )
        _write(
            os.path.join(root, "service.py"),
            "from engine import compute\n\ndef handle(v: int) -> int:\n    return compute(v)\n",
        )
        _write(
            os.path.join(root, "cli.py"),
            (
                "from service import handle\n"
                "from engine import compute\n\n"
                "def main(v: int) -> int:\n"
                "    return handle(v) + compute(v)\n"
            ),
        )
        db = os.path.join(root, "index.sqlite")
        run_index(root, db_path=db, log=lambda _m: None)
        return db

    def test_file_impact_multi_hop_and_direction(self):
        with tempfile.TemporaryDirectory() as td:
            db = self._make_chain_repo(td)
            g = TraceGraph(db)

            # Upstream blast radius of storage.py (3 hops reaches engine, service, cli)
            imp = g.impact("storage.py", direction="callers", max_depth=3)
            self.assertEqual(imp["kind"], "file")
            by_id = {n["id"]: n["depth"] for n in imp["nodes"]}
            self.assertEqual(by_id["engine.py"], 1)
            self.assertEqual(by_id["service.py"], 2)
            self.assertEqual(by_id["cli.py"], 2)  # cli -> engine -> storage is 2 hops!
            self.assertEqual(imp["summary"]["direct"], 1)
            self.assertEqual(imp["summary"]["transitive"], 2)

            # Downstream dependencies of cli.py
            down = g.impact("cli.py", direction="callees", max_depth=3)
            down_ids = {n["id"] for n in down["nodes"]}
            self.assertEqual(down_ids, {"service.py", "engine.py", "storage.py"})

            txt = format_impact_text(imp)
            self.assertIn("storage.py", txt)
            self.assertIn("Depth 1", txt)

    def test_symbol_paths_and_reverse_hint_and_cli(self):
        with tempfile.TemporaryDirectory() as td:
            db = self._make_chain_repo(td)
            g = TraceGraph(db)

            # Shortest paths from main -> save (both 2-hop and 3-hop paths exist)
            res = g.paths("main", "save", kind="symbol", max_depth=5, max_paths=5)
            self.assertGreaterEqual(len(res["paths"]), 2)
            self.assertEqual(res["paths"][0]["hops"], 2)
            self.assertEqual([n["name"] for n in res["paths"][0]["nodes"]], ["main", "compute", "save"])
            self.assertEqual([n["name"] for n in res["paths"][1]["nodes"]], ["main", "handle", "compute", "save"])

            # Reverse direction (save -> main) has no directed path, but flags reverse_exists=True
            rev = g.paths("save", "main", kind="symbol")
            self.assertEqual(rev["paths"], [])
            self.assertTrue(rev["reverse_exists"])
            self.assertIn("reverse path exists", format_paths_text(rev))

            # CLI JSON & text modes
            out = io.StringIO()
            with redirect_stdout(out), redirect_stderr(io.StringIO()):
                rc = cli_main(["trace", "storage.py", "--db", db, "--json"])
            self.assertEqual(rc, 0)
            data = json.loads(out.getvalue())
            self.assertEqual(data["mode"], "impact")
            self.assertEqual(data["summary"]["total"], 3)

            out2 = io.StringIO()
            with redirect_stdout(out2), redirect_stderr(io.StringIO()):
                rc2 = cli_main(["trace", "cli.py", "storage.py", "--db", db])
            self.assertEqual(rc2, 0)
            self.assertIn("cli.py -> engine.py -> storage.py", out2.getvalue())

            # Unknown target raises TraceError cleanly
            with self.assertRaises(TraceError):
                g.impact("does_not_exist.py")


if __name__ == "__main__":
    unittest.main()
