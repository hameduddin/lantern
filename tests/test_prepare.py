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
            self.assertIn("checks", m["later"])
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
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
