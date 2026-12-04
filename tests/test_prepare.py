"""Smoke test of lantern prepare on the tiny C++ sample in tests/sample."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest

from lantern.prepare import prepare

HERE = os.path.dirname(os.path.abspath(__file__))


def git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=lantern", "-c", "user.email=lantern@example.invalid",
                    "-c", "commit.gpgsign=false", *args], cwd=cwd, check=True, capture_output=True)


class Prepare(unittest.TestCase):
    def test_package(self):
        tmp = tempfile.mkdtemp(prefix="lantern-prepare-")
        try:
            repo = os.path.realpath(os.path.join(tmp, "sample"))
            shutil.copytree(os.path.join(HERE, "sample"), repo)
            os.makedirs(os.path.join(repo, "build"))
            with open(os.path.join(HERE, "sample", "compile_commands.json.in")) as f:
                cc = f.read().replace("@ROOT@", repo)
            with open(os.path.join(repo, "build", "compile_commands.json"), "w") as f:
                f.write(cc)
            git(repo, "init", "-q", "-b", "main")
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "sample")
            a, b = os.path.join(tmp, "a"), os.path.join(tmp, "b")
            m = prepare(repo, a, log=lambda s: None)
            for part in ("index.sqlite", "skeleton", "docs", "history", "tests", "evidence", "digest", "stats.json",
                         "estimate.json", "build"):
                self.assertIn(part, m["parts"])
                self.assertTrue(m["parts"][part]["outputs"], part)
            self.assertIn("checks/checks.json", m["parts"]["checks"]["outputs"])
            self.assertIn("packs", m["later"])
            # --out must not be the repository or a directory that is not a package (nothing is deleted)
            with self.assertRaises(SystemExit):
                prepare(repo, repo, log=lambda s: None)
            with self.assertRaises(SystemExit):
                prepare(repo, os.path.join(repo, ".."), log=lambda s: None)
            self.assertTrue(os.path.exists(os.path.join(repo, "README.md")))
            with open(os.path.join(a, "skeleton", "entry_points.json")) as f:
                self.assertEqual([e["path"] for e in json.load(f)], ["src/main.cpp"])
            with open(os.path.join(a, "docs", "documents.json")) as f:
                self.assertIn("README.md", [d["path"] for d in json.load(f)])
            with open(os.path.join(a, "history", "files.json")) as f:
                self.assertEqual(json.load(f)["src/main.cpp"]["commits"][0]["subject"], "sample")
            # a second run against the first: index reused, nothing stale, every output byte-identical
            m2 = prepare(repo, b, since=a, log=lambda s: None)
            self.assertEqual(m2["parts"]["index.sqlite"]["made"]["how"], "reused --since")
            self.assertEqual(m2["since"]["parts_changed"], [])
            self.assertFalse(any(m2["since"]["stale"].values()))
            for part in m["parts"]:
                if part != "index.sqlite":
                    self.assertEqual(m["parts"][part]["outputs"], m2["parts"][part]["outputs"], part)
            # --index may name the package's own index, which is read before the package is cleaned
            m3 = prepare(repo, a, index=os.path.join(a, "index.sqlite"), log=lambda s: None)
            self.assertEqual(m3["parts"]["index.sqlite"]["made"]["how"], "reused --index")
            self._packs_and_checks(a)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


    def _packs_and_checks(self, pkg):
        from lantern.prepare import checks, packs

        with open(os.path.join(pkg, "skeleton", "inventory.json")) as f:
            paths = [r["path"] for r in json.load(f)]
        know = os.path.join(pkg, "..", "knowledge")
        os.makedirs(know)
        half = len(paths) // 2
        with open(os.path.join(know, "concepts.json"), "w") as f:
            json.dump({"concepts": [{"id": "top", "title": "Top", "parent": None, "plain": "All of it."},
                                    {"id": "a", "title": "A", "parent": "top", "plain": "First.", "members": paths[:half]},
                                    {"id": "b", "title": "B", "parent": "top", "plain": "Second.", "members": paths[half:]}],
                       "flows": [{"from": "a", "to": "b", "label": "data"}]}, f)
        run = packs.run(pkg, knowledge=know, pack_tokens=400, log=lambda s: None)
        self.assertEqual(sorted(p for b in run["batches"] for p in b["files"]), sorted(paths))
        self.assertTrue(all(b["tokens"] <= 400 for b in run["batches"]))
        self.assertTrue(os.path.exists(os.path.join(pkg, "packs", "digest", "10.md")))
        r = checks.concepts(pkg, know)
        self.assertTrue(r["gates"]["1 coverage"]["pass"])
        self.assertTrue(r["gates"]["2 size"]["pass"])
        cov = checks.coverage(pkg, know)
        self.assertEqual(cov["gates"]["file notes"]["numbers"]["with_note"], 0)


if __name__ == "__main__":
    unittest.main()
