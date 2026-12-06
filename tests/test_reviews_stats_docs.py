"""Tests for review notes/flags, project statistics, project docs, and sidecar/live exports."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import tempfile
import unittest
import urllib.request
import zipfile
from pathlib import Path

from lantern import build as B
from lantern import export as EXP
from lantern import index as IX
from lantern import kdb as KDB
from lantern import reviews as REV
from lantern.assist.harnesses import BaseHarness
from lantern.assist.server import create_server
from lantern.generate import run_generation
from lantern.prepare import prepare


class _StubHarness(BaseHarness):
    kind = "stub"
    label = "Stub Harness"

    def stream_turn(self, **_kwargs):
        yield {"type": "done", "reply": "ok", "actions": []}


def _make_demo_repo(root: Path) -> None:
    (root / "src").mkdir(parents=True)
    (root / "docs" / "guides").mkdir(parents=True)
    (root / "lantern.toml").write_text('[project]\nname = "demo"\n[index]\nlanguages = ["python"]\n', encoding="utf-8")
    (root / "README.md").write_text("# Demo Project\n\nOverview of demo project.\n", encoding="utf-8")
    (root / "docs" / "guides" / "design.md").write_text("# Design\n\nSee [README](../../README.md).\n", encoding="utf-8")
    (root / "src" / "math_ops.py").write_text(
        '"""Math helpers."""\n\ndef add(a, b):\n    return a + b\n',
        encoding="utf-8",
    )
    (root / "src" / "app.py").write_text(
        '"""App entry."""\nfrom src.math_ops import add\n\ndef main():\n    return add(1, 2)\n',
        encoding="utf-8",
    )


class TestReviewsStatsDocsExports(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory(prefix="lantern_rsd_")
        self.root = Path(self.td.name) / "repo"
        self.root.mkdir()
        _make_demo_repo(self.root)
        self.work = Path(self.td.name) / "work"
        self.work.mkdir()
        self.idx_db = str(self.work / "index.sqlite")
        self.kdir = str(self.root / "docs" / "lantern")
        self.kdb_path = str(self.work / "lantern.sqlite")

        IX.run_index(str(self.root), None, self.idx_db, None, log=lambda _m: None)
        pkg_dir = str(self.work / "pkg")
        prepare(str(self.root), pkg_dir, index=self.idx_db, log=lambda _m: None)
        run_generation(pkg_dir, self.kdir, str(self.root), level=0, log=lambda _m: None)
        KDB.build_db(self.idx_db, self.kdir, self.kdb_path, log=lambda _m: None)

    def tearDown(self) -> None:
        self.td.cleanup()

    def test_project_docs_and_statistics_populated(self) -> None:
        conn = sqlite3.connect(self.kdb_path)
        try:
            docs = KDB.read_docs(conn)
            stats = KDB.read_statistics(conn)
            doc_hits = conn.execute("SELECT target, title FROM search WHERE kind='doc'").fetchall()
        finally:
            conn.close()

        paths = [d["path"] for d in docs]
        self.assertIn("README.md", paths)
        self.assertIn("docs/guides/design.md", paths)
        self.assertFalse(any(p.startswith("docs/lantern/") for p in paths))
        self.assertEqual(docs[0]["path"], "README.md")
        self.assertEqual(docs[0]["title"], "Demo Project")
        self.assertGreaterEqual(len(doc_hits), 2)

        self.assertEqual(stats["summary"]["files"], 2)
        self.assertEqual(stats["summary"]["docs"], 2)
        self.assertGreater(stats["summary"]["lines"], 0)
        self.assertTrue(any(x["lang"] == "python" for x in stats["languages"]))
        self.assertIn("largest_files", stats)
        self.assertIn("coverage", stats)

    def test_reviews_merge_staleness_and_carryover(self) -> None:
        conn = sqlite3.connect(self.kdb_path)
        try:
            res = REV.merge_reviews(
                conn,
                [
                    {
                        "id": "rev-1",
                        "target": "file:src/app.py",
                        "status": "question",
                        "tags": ["clarity", "perf"],
                        "body": "Check error handling.",
                        "target_sha256": "old-hash-mismatch",
                        "created_at": "2026-01-01T00:00:00Z",
                        "updated_at": "2026-01-01T00:00:00Z",
                    },
                    {
                        "id": "rev-2",
                        "target": "file:src/math_ops.py",
                        "status": "reviewed",
                        "body": "Looks good.",
                        "created_at": "2026-01-01T00:00:00Z",
                        "updated_at": "2026-01-01T00:00:00Z",
                    },
                ],
            )
            conn.commit()
            self.assertEqual(res["inserted"], 2)

            # Older update must be skipped; newer update must win
            res2 = REV.merge_reviews(
                conn,
                [
                    {
                        "id": "rev-1",
                        "target": "file:src/app.py",
                        "status": "reviewed",
                        "body": "Stale older edit",
                        "updated_at": "2025-12-31T00:00:00Z",
                    },
                    {
                        "id": "rev-1",
                        "target": "file:src/app.py",
                        "status": "suspect",
                        "body": "Updated note.",
                        "target_sha256": "old-hash-mismatch",
                        "updated_at": "2026-01-02T00:00:00Z",
                    },
                ],
            )
            conn.commit()
            self.assertEqual(res2["skipped"], 1)
            self.assertEqual(res2["updated"], 1)

            rows = {r["id"]: r for r in REV.read_reviews(conn)}
            self.assertEqual(rows["rev-1"]["status"], "suspect")
            self.assertEqual(rows["rev-1"]["body"], "Updated note.")
            self.assertTrue(rows["rev-1"]["stale"])

            # Export to JSON and carry over into a fresh build-db
            rev_json = str(self.work / "reviews.json")
            with open(rev_json, "w", encoding="utf-8") as f:
                json.dump(REV.export_reviews_payload(conn, include_deleted=True), f)
        finally:
            conn.close()

        kdb2 = str(self.work / "lantern2.sqlite")
        KDB.build_db(self.idx_db, self.kdir, kdb2, log=lambda _m: None, reviews_path=rev_json)
        conn2 = sqlite3.connect(kdb2)
        try:
            carried = {r["id"]: r for r in REV.read_reviews(conn2)}
        finally:
            conn2.close()
        self.assertEqual(set(carried.keys()), {"rev-1", "rev-2"})
        self.assertEqual(carried["rev-1"]["status"], "suspect")

    def test_line_anchor_reanchor_and_staleness(self) -> None:
        import hashlib

        snippet = "def main():\n    return add(1, 2)"
        want_sha = hashlib.sha256(snippet.encode("utf-8")).hexdigest()
        conn = sqlite3.connect(self.kdb_path)
        try:
            # Anchor claimed lines 1-2, but snippet actually lives at lines 4-5 in src/app.py
            REV.merge_reviews(
                conn,
                [
                    {
                        "id": "line-moved",
                        "target": "file:src/app.py:1",
                        "status": "question",
                        "body": "Check return value",
                        "line_anchor": {"path": "src/app.py", "start_line": 1, "end_line": 2, "snippet_sha": want_sha},
                        "updated_at": "2026-01-01T00:00:00Z",
                    },
                    {
                        "id": "line-edited",
                        "target": "file:src/app.py:4",
                        "status": "suspect",
                        "body": "Old code gone",
                        "line_anchor": {"path": "src/app.py", "start_line": 4, "end_line": 5, "snippet_sha": "deadbeef"},
                        "updated_at": "2026-01-01T00:00:00Z",
                    },
                ],
            )
            conn.commit()
            rows = {r["id"]: r for r in REV.read_reviews(conn)}
        finally:
            conn.close()

        self.assertFalse(rows["line-moved"]["stale"])
        self.assertEqual(rows["line-moved"]["reanchored_to"]["start_line"], 4)
        self.assertEqual(rows["line-moved"]["reanchored_to"]["from_line"], 1)
        self.assertTrue(rows["line-edited"]["stale"])
        self.assertIsNone(rows["line-edited"]["reanchored_to"])

    def test_dir_build_sidecar_exports_and_chunked_docs(self) -> None:
        out_dir = str(self.work / "html_dir")
        B.build_dir(self.kdb_path, out_dir, dot=False, render_math=False, log=lambda _m: None)
        index_html = os.path.join(out_dir, "index.html")
        exp_dir = os.path.join(out_dir, "exports")
        self.assertTrue(os.path.isdir(exp_dir))
        zips = sorted(os.listdir(exp_dir))
        self.assertTrue(any(z.endswith("-database.zip") for z in zips), zips)
        self.assertTrue(any(z.endswith("-files.zip") for z in zips), zips)

        # index.html uses sidecar data-href tags, not huge base64 blobs
        html_txt = Path(index_html).read_text(encoding="utf-8")
        self.assertIn('data-href="exports/', html_txt)
        xs = EXP.read_exports(index_html)
        self.assertEqual({x["kind"] for x in xs}, {"database", "files"})

        # Docs chunked cleanly into data/d_*.js
        data_files = os.listdir(os.path.join(out_dir, "data"))
        self.assertTrue(any(fn.startswith("d_") and fn.endswith(".js") for fn in data_files))

    def test_assist_live_reviews_and_export_db_endpoints(self) -> None:
        srv = create_server(
            db_path=self.kdb_path,
            repo=str(self.root),
            harness=_StubHarness(),
            port=0,
        )
        host, port = srv.server_address
        base = f"http://{host}:{port}"
        tok = srv.token
        import threading

        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            # POST /api/reviews
            req = urllib.request.Request(
                base + "/api/reviews",
                data=json.dumps(
                    {
                        "reviews": [
                            {
                                "id": "live-1",
                                "target": "file:src/app.py",
                                "status": "reviewed",
                                "body": "Verified main.",
                                "updated_at": "2026-02-01T00:00:00Z",
                            }
                        ]
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {tok}"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(body["ok"])
            self.assertEqual(body["inserted"], 1)

            # POST /api/export-db with an extra unsynced review note
            req2 = urllib.request.Request(
                base + "/api/export-db",
                data=json.dumps(
                    {
                        "include_reviews": True,
                        "reviews": [
                            {
                                "id": "live-2",
                                "target": "file:src/math_ops.py",
                                "status": "question",
                                "body": "Overflow check?",
                                "updated_at": "2026-02-02T00:00:00Z",
                            }
                        ],
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {tok}"},
                method="POST",
            )
            with urllib.request.urlopen(req2, timeout=10) as resp2:
                zbytes = resp2.read()
            zf = zipfile.ZipFile(io.BytesIO(zbytes))
            db_names = [n for n in zf.namelist() if n.endswith(".sqlite")]
            self.assertEqual(len(db_names), 1)
            tmp_sqlite = str(self.work / "exported.sqlite")
            Path(tmp_sqlite).write_bytes(zf.read(db_names[0]))
            conn = sqlite3.connect(tmp_sqlite)
            try:
                exported_ids = {r["id"] for r in REV.read_reviews(conn)}
            finally:
                conn.close()
            self.assertEqual(exported_ids, {"live-1", "live-2"})

            # GET /api/export-codebase
            req3 = urllib.request.Request(
                base + "/api/export-codebase",
                headers={"Authorization": f"Bearer {tok}"},
                method="GET",
            )
            with urllib.request.urlopen(req3, timeout=10) as resp3:
                czbytes = resp3.read()
            czf = zipfile.ZipFile(io.BytesIO(czbytes))
            self.assertIn("files/src/app.py", czf.namelist())
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
