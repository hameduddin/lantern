"""Tests for Lantern Commit Diffs (`lantern diff`, `commit_diffs`, chunking, and assistant context)."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

from lantern.assist.context import ContextBuilder
from lantern.build import page_data, split_chunks
from lantern.cli import main as cli_main
from lantern.diff import (
    DEFAULT_MAX_PATCH_FILE_LINES,
    DiffError,
    compute_diff,
    format_diff_markdown,
    format_diff_text,
    parse_rev_args,
    resolve_and_compute_diff,
)
from lantern.export import make_exports
from lantern.index import run_index
from lantern.kdb import build_db, read_diff
from lantern.reviews import merge_reviews


def _git(repo: str, *args: str) -> str:
    env = dict(os.environ)
    env["GIT_AUTHOR_NAME"] = "Test"
    env["GIT_AUTHOR_EMAIL"] = "test@example.com"
    env["GIT_COMMITTER_NAME"] = "Test"
    env["GIT_COMMITTER_EMAIL"] = "test@example.com"
    r = subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True, text=True, env=env)
    return r.stdout.strip()


def _write(path: str, content: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)


class CommitDiffTests(unittest.TestCase):
    def _make_git_repo(self, root: str) -> tuple[str, str]:
        _git(root, "init", "-q")
        _write(
            os.path.join(root, "lantern.toml"),
            '[project]\nname = "demo"\n\n[index]\nlanguages = ["python"]\n',
        )
        _write(
            os.path.join(root, "core.py"),
            (
                "def compute(x: int) -> int:\n"
                "    return x + 1\n\n"
                "def portable_helper(a: int, b: int) -> int:\n"
                "    total = a + b\n"
                "    scaled = total * 2\n"
                "    return scaled - 1\n\n"
                "def legacy_fn() -> int:\n"
                "    return 42\n"
            ),
        )
        _write(
            os.path.join(root, "keep_rename.py"),
            "def stable_util(v: int) -> int:\n    a = v * 3\n    b = a + 10\n    c = b - 2\n    return c\n",
        )
        _write(
            os.path.join(root, "obsolete.py"),
            "def gone() -> None:\n    pass\n",
        )
        _write(
            os.path.join(root, "app.py"),
            "from core import compute\n\ndef run(v: int) -> int:\n    return compute(v)\n",
        )
        _git(root, "add", ".")
        _git(root, "commit", "-q", "-m", "v1")
        sha1 = _git(root, "rev-parse", "HEAD")

        # v2: modify core.py (sig + body change, remove legacy_fn, move portable_helper -> helpers.py),
        #     rename AND modify keep_rename.py -> renamed_util.py (exercises git diff -M on clean archived commits!),
        #     remove obsolete.py, add helpers.py, and add new file edge app.py -> helpers.py
        _write(
            os.path.join(root, "core.py"),
            (
                "def compute(x: int, factor: int = 1) -> int:\n"
                "    return (x + 1) * factor\n"
            ),
        )
        _write(
            os.path.join(root, "helpers.py"),
            (
                "def portable_helper(a: int, b: int) -> int:\n"
                "    total = a + b\n"
                "    scaled = total * 2\n"
                "    return scaled - 1\n\n"
                "def brand_new(n: int) -> int:\n"
                "    return n * n\n"
            ),
        )
        os.remove(os.path.join(root, "keep_rename.py"))
        _write(
            os.path.join(root, "renamed_util.py"),
            "def stable_util(v: int) -> int:\n    a = v * 3\n    b = a + 10\n    c = b - 1\n    return c\n",
        )
        os.remove(os.path.join(root, "obsolete.py"))
        _write(
            os.path.join(root, "app.py"),
            (
                "from core import compute\n"
                "from helpers import brand_new\n\n"
                "def run(v: int) -> int:\n"
                "    return compute(v, 2) + brand_new(v)\n"
            ),
        )
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "-m", "v2")
        sha2 = _git(root, "rev-parse", "HEAD")
        return sha1, sha2

    def test_parse_rev_args(self):
        self.assertEqual(parse_rev_args("HEAD~1..HEAD", None), ("HEAD~1", "HEAD", False))
        self.assertEqual(parse_rev_args("main...feat", None), ("main", "feat", True))
        self.assertEqual(parse_rev_args("v1", "v2"), ("v1", "v2", False))
        self.assertEqual(parse_rev_args("HEAD~1", None), ("HEAD~1", None, False))
        self.assertEqual(parse_rev_args("..HEAD", None), (None, "HEAD", False))

    def test_git_archive_diff_preserves_index_and_detects_all_changes(self):
        with tempfile.TemporaryDirectory() as td:
            sha1, sha2 = self._make_git_repo(td)
            # Build v2 at level 0
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["build", td, "--level", "0", "--dot", "false"])
            self.assertEqual(rc, 0)

            idx_db = os.path.join(td, ".lantern", "index.sqlite")
            conn = sqlite3.connect(idx_db)
            before_root = conn.execute("SELECT root FROM projects").fetchone()[0]
            before_commits = conn.execute("SELECT id, hash FROM commits ORDER BY id").fetchall()
            conn.close()
            self.assertEqual(len(before_commits), 1)
            self.assertEqual(before_commits[0][1], sha2)

            # Compute diff against HEAD~1 via isolated git archive + diff-cache
            diff = resolve_and_compute_diff(repo=td, rev_a="HEAD~1", log=lambda _m: None)

            # Main index DB must be completely untouched (projects.root and commits rows preserved)
            conn = sqlite3.connect(idx_db)
            after_root = conn.execute("SELECT root FROM projects").fetchone()[0]
            after_commits = conn.execute("SELECT id, hash FROM commits ORDER BY id").fetchall()
            conn.close()
            self.assertEqual(before_root, after_root)
            self.assertEqual(before_commits, after_commits)

            # Isolated cache DB exists under .lantern/diff-cache/
            cache_dir = os.path.join(td, ".lantern", "diff-cache")
            self.assertTrue(any(n.startswith(sha1[:12]) and n.endswith(".sqlite") for n in os.listdir(cache_dir)))

            # Verify archived commit is NOT marked dirty and renamed-AND-modified file was detected via git diff -M
            self.assertFalse(diff["from"]["dirty"])
            self.assertNotIn("(dirty)", diff["from"]["label"])
            self.assertEqual([f["path"] for f in diff["files"]["added"]], ["helpers.py"])
            self.assertEqual([f["path"] for f in diff["files"]["removed"]], ["obsolete.py"])
            self.assertEqual([(f["old_path"], f["path"]) for f in diff["files"]["renamed"]], [("keep_rename.py", "renamed_util.py")])
            self.assertTrue(diff["files"]["renamed"][0]["modified"])
            self.assertIn("@@", diff["files"]["renamed"][0]["patch"])
            mod_by_path = {f["path"]: f for f in diff["files"]["modified"]}
            self.assertEqual(sorted(mod_by_path), ["app.py", "core.py"])
            self.assertIn("@@", mod_by_path["core.py"]["patch"])

            # Verify symbols diff: compute modified (sig + code), legacy_fn & gone removed,
            # brand_new added, portable_helper detected as moved core.py -> helpers.py
            mod_syms = {s["name"]: s for s in diff["symbols"]["modified"]}
            self.assertIn("compute", mod_syms)
            self.assertTrue(mod_syms["compute"]["signature_changed"])
            self.assertTrue(mod_syms["compute"]["code_changed"])

            moved_syms = {s["name"]: s for s in diff["symbols"]["moved"]}
            self.assertIn("portable_helper", moved_syms)
            self.assertEqual(moved_syms["portable_helper"]["old_path"], "core.py")
            self.assertEqual(moved_syms["portable_helper"]["path"], "helpers.py")

            added_names = {s["name"] for s in diff["symbols"]["added"]}
            removed_names = {s["name"] for s in diff["symbols"]["removed"]}
            self.assertIn("brand_new", added_names)
            self.assertIn("legacy_fn", removed_names)
            self.assertIn("gone", removed_names)
            self.assertNotIn("portable_helper", added_names)
            self.assertNotIn("portable_helper", removed_names)

            # Verify file-edge delta: app.py -> helpers.py added
            added_edges = {(e["from"], e["to"]) for e in diff["dependencies"]["edges_added"]}
            self.assertIn(("app.py", "helpers.py"), added_edges)

            # Terminal formatter produces non-empty output
            txt = format_diff_text(diff)
            self.assertIn("core.py", txt)
            self.assertIn("portable_helper", txt)

    def test_update_auto_diff_same_head_dirty_reviews_chunking_export_and_context(self):
        with tempfile.TemporaryDirectory() as td:
            self._make_git_repo(td)
            with redirect_stdout(io.StringIO()):
                cli_main(["build", td, "--level", "0", "--dot", "false"])

            kdb_path = os.path.join(td, ".lantern", "lantern.sqlite")
            # Add a reader review note on core.py:2 before making a dirty edit
            conn = sqlite3.connect(kdb_path)
            merge_reviews(
                conn,
                [
                    {
                        "id": "rev-core-1",
                        "target": "file:core.py:2",
                        "status": "suspect",
                        "body": "Check factor edge case",
                        "tags": ["math"],
                        "updated_at": "2026-12-06T12:00:00Z",
                    }
                ],
            )
            conn.commit()
            conn.close()

            # Make a dirty edit on the SAME HEAD (no new git commit!)
            _write(
                os.path.join(td, "core.py"),
                (
                    "def compute(x: int, factor: int = 1) -> int:\n"
                    "    if factor == 0:\n"
                    "        return 0\n"
                    "    return (x + 1) * factor\n"
                ),
            )

            with redirect_stdout(io.StringIO()):
                rc = cli_main(["update", td, "--level", "0", "--dot", "false"])
            self.assertEqual(rc, 0)

            # commit_diffs row should exist and detect the dirty edit + affected review
            conn = sqlite3.connect(kdb_path)
            diff = read_diff(conn)
            conn.close()
            self.assertIsNotNone(diff)
            assert diff is not None
            self.assertEqual([f["path"] for f in diff["files"]["modified"]], ["core.py"])
            aff_ids = [r["id"] for r in diff["knowledge"]["affected_reviews"]]
            self.assertIn("rev-core-1", aff_ids)

            # Chunking places patches into single data/diff_patches.js
            pd = page_data(kdb_path, dot=False, render_math=False, log=lambda _m: None)
            self.assertIsNotNone(pd["diff"])
            shell, chunks = split_chunks(pd)
            self.assertIn("data/diff_patches.js", chunks)
            self.assertEqual(chunks["data/diff_patches.js"]["kind"], "diff")
            self.assertIn("core.py", chunks["data/diff_patches.js"]["patches"])
            self.assertEqual(shell["diff"]["_c"], "data/diff_patches.js")
            self.assertNotIn("patch", shell["diff"]["files"]["modified"][0])

            # Built site contains data/diff_patches.js
            self.assertTrue(os.path.isfile(os.path.join(td, ".lantern", "site", "data", "diff_patches.js")))

            # Database export produces ZERO absolute-path warnings even with commit_diffs populated
            logs: list[str] = []
            make_exports(kdb_path, ["database"], repo=td, log=logs.append)
            self.assertFalse(any("warning:" in m for m in logs), f"unexpected export warnings: {logs}")

            # Diffing clean committed HEAD against the dirty index must NOT collide with dirty HEAD row
            head_diff = resolve_and_compute_diff(repo=td, rev_a="HEAD", log=lambda _m: None)
            self.assertFalse(head_diff["from"]["dirty"])
            self.assertTrue(head_diff["to"]["dirty"])
            self.assertEqual([f["path"] for f in head_diff["files"]["modified"]], ["core.py"])

            # Invalid '..HEAD' raises DiffError cleanly
            with self.assertRaises(DiffError):
                resolve_and_compute_diff(repo=td, rev_a="..HEAD", log=lambda _m: None)

            # Live assistant ContextBuilder includes diff context for #diff and for modified file
            cb = ContextBuilder(kdb_path, repo=td)
            try:
                ctx_diff = cb.build_context({"route": {"t": "diff"}, "intent": "ask"})
                self.assertIn("Commit Diff (#diff)", ctx_diff["context_text"])
                self.assertIn("core.py", ctx_diff["context_text"])

                ctx_file = cb.build_context({"route": {"t": "file", "path": "core.py"}, "intent": "ask"})
                self.assertIn("Recent commit diff", ctx_file["context_text"])
                self.assertIn("if factor == 0", ctx_file["context_text"])
            finally:
                cb.close()

    def test_cli_diff_build_mismatch_guard_and_stat_and_legacy_reject(self):
        with tempfile.TemporaryDirectory() as td:
            sha1, sha2 = self._make_git_repo(td)
            with redirect_stdout(io.StringIO()):
                cli_main(["build", td, "--level", "0", "--dot", "false"])

            # --stat --json skips patch generation
            out = io.StringIO()
            with redirect_stdout(out), redirect_stderr(io.StringIO()):
                rc = cli_main(["diff", "HEAD~1..HEAD", "--repo", td, "--stat", "--json"])
            self.assertEqual(rc, 0)
            parsed = json.loads(out.getvalue())
            self.assertNotIn("patch", parsed["files"]["modified"][0])

            # --build refuses when target commit differs from lantern.sqlite (sha1 != sha2)
            with self.assertRaises(SystemExit) as cm, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                cli_main(["diff", sha2, sha1, "--repo", td, "--build"])
            self.assertIn("--force", str(cm.exception))

            # --build succeeds when target matches HEAD (sha2)
            out2 = io.StringIO()
            with redirect_stdout(out2), redirect_stderr(io.StringIO()):
                rc = cli_main(["diff", "HEAD~1", "--repo", td, "--build", "--dot", "false"])
            self.assertEqual(rc, 0)
            conn = sqlite3.connect(os.path.join(td, ".lantern", "lantern.sqlite"))
            stored = read_diff(conn)
            conn.close()
            self.assertIsNotNone(stored)
            assert stored is not None
            self.assertEqual(stored["from"]["hash"], sha1)
            self.assertEqual(stored["to"]["hash"], sha2)

            # Legacy `lantern build --db ... --diff HEAD~1` is rejected
            with self.assertRaises(SystemExit):
                cli_main(["build", "--db", os.path.join(td, ".lantern", "lantern.sqlite"), "--out", os.path.join(td, "x.html"), "--diff", "HEAD~1"])

    def test_layer_breaks_added_and_side_layer_excluded_and_large_patch_skip(self):
        with tempfile.TemporaryDirectory() as td:
            # Build two standalone DBs (v1 and v2) with layers (core order=2, app order=1, side_util side=1)
            r1 = os.path.join(td, "r1")
            r2 = os.path.join(td, "r2")
            for r in (r1, r2):
                _write(os.path.join(r, "lantern.toml"), '[project]\nname = "ly"\n\n[index]\nlanguages = ["python"]\n')
                _write(os.path.join(r, "docs", "lantern", "project.json"), json.dumps({"title": "ly", "plain": "demo"}))
                _write(os.path.join(r, "docs", "lantern", "concepts.json"), json.dumps({"concepts": [], "flows": []}))
                _write(
                    os.path.join(r, "docs", "lantern", "layers.json"),
                    json.dumps(
                        {
                            "layers": [
                                {"id": "app", "title": "App", "order": 1, "members": ["app.py"]},
                                {"id": "core", "title": "Core", "order": 2, "members": ["core.py"]},
                                {"id": "util", "title": "Util", "order": 3, "side": True, "members": ["util.py"]},
                            ]
                        }
                    ),
                )
            big_lines = "\n".join(f"x_{i} = {i}" for i in range(DEFAULT_MAX_PATCH_FILE_LINES + 5)) + "\n"
            _write(os.path.join(r1, "app.py"), "def top() -> int:\n    return 1\n")
            _write(os.path.join(r1, "core.py"), "def base() -> int:\n    return 2\n")
            _write(os.path.join(r1, "util.py"), "def helper() -> int:\n    return 3\n")
            _write(os.path.join(r1, "big.py"), big_lines)

            # In v2: core.py calls app.top() (NEW layer break: order 2 -> order 1) AND util.py calls app.top() (side=True: NOT a break)
            _write(os.path.join(r2, "app.py"), "def top() -> int:\n    return 1\n")
            _write(os.path.join(r2, "core.py"), "from app import top\n\ndef base() -> int:\n    return top() + 2\n")
            _write(os.path.join(r2, "util.py"), "from app import top\n\ndef helper() -> int:\n    return top() + 3\n")
            _write(os.path.join(r2, "big.py"), big_lines + "x_extra = 999\n")

            ix1 = os.path.join(td, "ix1.sqlite")
            ix2 = os.path.join(td, "ix2.sqlite")
            kdb1 = os.path.join(td, "kdb1.sqlite")
            kdb2 = os.path.join(td, "kdb2.sqlite")
            run_index(r1, db_path=ix1, log=lambda _m: None)
            run_index(r2, db_path=ix2, log=lambda _m: None)
            build_db(ix1, os.path.join(r1, "docs", "lantern"), kdb1, log=lambda _m: None)
            build_db(ix2, os.path.join(r2, "docs", "lantern"), kdb2, log=lambda _m: None)
            diff = compute_diff(kdb1, kdb2, kdb_path=kdb2, old_kdb_path=kdb1)

            breaks_added = [(b["from"], b["to"]) for b in diff["dependencies"]["layer_breaks_added"]]
            self.assertEqual(breaks_added, [("core.py", "app.py")])
            # side=1 layer util.py -> app.py must NOT be counted as a layer break
            self.assertNotIn(("util.py", "app.py"), breaks_added)

            mod_by_path = {f["path"]: f for f in diff["files"]["modified"]}
            self.assertEqual(mod_by_path["big.py"].get("patch_skipped"), "too_large")
            self.assertEqual(mod_by_path["big.py"].get("patch"), "")

            # Pre-existing layer break when old_kdb_path is an index-only DB (no layers table) must
            # fall back to kdb_path layers rather than reporting every existing break as newly added.
            same_diff = compute_diff(ix2, kdb2, kdb_path=kdb2, old_kdb_path=ix2)
            self.assertEqual(same_diff["dependencies"]["layer_breaks_added"], [])
            self.assertEqual(same_diff["dependencies"]["layer_breaks_removed"], [])

            # Markdown formatter + CI gate (--fail-on-layer-break returns 2 when new break added, 0 when none)
            md = format_diff_markdown(diff)
            self.assertIn("## Lantern Architecture Diff", md)
            self.assertIn("### New Layer Breaks (1)", md)
            self.assertIn("`core.py`", md)
            self.assertIn("<details><summary>Changed files", md)

            md_out = os.path.join(td, "pr-summary.md")
            err = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(err):
                rc_fail = cli_main([
                    "diff", "--from-db", kdb1, "--to-db", kdb2, "--kdb", kdb2,
                    "--markdown", "--out", md_out, "--fail-on-layer-break",
                ])
            self.assertEqual(rc_fail, 2)
            self.assertIn("CI gate failed: 1 new layer break", err.getvalue())
            with open(md_out, encoding="utf-8") as f:
                written_md = f.read()
            self.assertIn("### New Layer Breaks (1)", written_md)

            # Same DB vs same DB has 0 new breaks -> CI gate passes (exit 0)
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                rc_ok = cli_main([
                    "diff", "--from-db", kdb2, "--to-db", kdb2, "--kdb", kdb2,
                    "--markdown", "--fail-on-layer-break",
                ])
            self.assertEqual(rc_ok, 0)

            # --json and --markdown together must be rejected
            with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                cli_main(["diff", "--from-db", kdb1, "--to-db", kdb2, "--json", "--markdown"])


if __name__ == "__main__":
    unittest.main()
