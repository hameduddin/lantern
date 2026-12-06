"""Tests for persistent guided tours (`tours.json`, auto tours, `kdb.read_tours`, and viewer)."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

from lantern.build import build_dir, page_data
from lantern.index import run_index
from lantern.kdb import build_db, read_tours


def _write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


class GuidedToursTests(unittest.TestCase):
    def test_curated_and_auto_tours_in_kdb_and_viewer(self):
        with tempfile.TemporaryDirectory() as td:
            _write(os.path.join(td, "lantern.toml"), '[project]\nname = "tourdemo"\n\n[index]\nlanguages = ["python"]\n')
            _write(os.path.join(td, "entry.py"), "from worker import step_one\n\ndef main(x: int) -> int:\n    return step_one(x)\n")
            _write(os.path.join(td, "worker.py"), "from store import write_val\n\ndef step_one(x: int) -> int:\n    return write_val(x + 1)\n")
            _write(os.path.join(td, "store.py"), "def write_val(v: int) -> int:\n    return v * 2\n")

            kdir = os.path.join(td, "docs", "lantern")
            _write(os.path.join(kdir, "project.json"), json.dumps({"title": "TourDemo", "plain": "A tiny pipeline."}))
            _write(
                os.path.join(kdir, "concepts.json"),
                json.dumps({
                    "concepts": [
                        {"id": "cli", "title": "CLI", "plain": "Entry point.", "members": ["entry.py"]},
                        {"id": "core", "title": "Core", "plain": "Processing.", "members": ["worker.py", "store.py"]},
                    ],
                    "flows": [{"from": "cli", "to": "core", "label": "runs"}],
                }),
            )
            _write(
                os.path.join(kdir, "tours.json"),
                json.dumps({
                    "tours": [
                        {
                            "id": "onboarding",
                            "title": "New Engineer Onboarding",
                            "summary": "Start at main and follow to store.",
                            "steps": [
                                {"target": "#f/entry.py", "path": "entry.py", "start_line": 3, "end_line": 4, "title": "Entry", "caption": "Main calls step_one."},
                                {"target": "#f/store.py", "path": "store.py", "start_line": 1, "end_line": 2, "title": "Store", "caption": "Final write."},
                            ],
                        }
                    ]
                }),
            )

            ix = os.path.join(td, "index.sqlite")
            kdb = os.path.join(td, "lantern.sqlite")
            run_index(td, db_path=ix, log=lambda _m: None)
            build_db(ix, kdir, kdb, log=lambda _m: None)

            conn = sqlite3.connect(kdb)
            tours = read_tours(conn)
            conn.close()
            by_id = {t["id"]: t for t in tours}
            self.assertIn("onboarding", by_id)
            self.assertEqual(by_id["onboarding"]["source"], "curated")
            self.assertEqual(len(by_id["onboarding"]["steps"]), 2)
            # Auto architecture tour and auto entry-flow execution trace should also be synthesized
            self.assertIn("auto-architecture", by_id)
            self.assertTrue(any(tid.startswith("auto-entry-") for tid in by_id))

            pd = page_data(kdb, dot=False, render_math=False, log=lambda _m: None)
            self.assertEqual(len(pd["tours"]), len(tours))

            out_dir = os.path.join(td, "site")
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                build_dir(kdb, out_dir, dot=False, render_math=False, log=lambda _m: None)
            r = subprocess.run(["node", "tests/viewer_smoke.js", os.path.join(out_dir, "index.html")], check=False, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr or r.stdout)


if __name__ == "__main__":
    unittest.main()
