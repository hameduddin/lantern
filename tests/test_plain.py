"""Tests for the plain-English rewrite pass (lantern.generate.plain and CLI paths)."""

import contextlib
import copy
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest

from lantern import check as check_mod
from lantern import knowledge as K
from lantern.cli import main as cli_main
from lantern.generate import plain as plain_mod
from lantern.generate.llm import LLMBackend


def _prov(model="gen-model", prompt="gen-prompt", target="item:1", sha="abc123", reviewed=None):
    return K.provenance(
        model=model,
        prompt=prompt,
        version="1",
        date="2026-01-15",
        inputs={target: sha},
        reviewed=reviewed,
    )


def _extract_prompt_items(prompt):
    marker = "Items:\n"
    idx = prompt.find(marker)
    if idx == -1:
        return []
    return json.loads(prompt[idx + len(marker):])


def _extract_prompt_category(prompt):
    for line in prompt.splitlines():
        if line.startswith("Category: "):
            return line[len("Category: "):].strip()
    return ""


class _MockPlainBackend(LLMBackend):
    """Fast deterministic mock backend for plain-English batch rewrites."""

    name = "mock"

    def __init__(self, transform=None, model_fast="mock-fast"):
        super().__init__(model_high="mock-high", model_fast=model_fast)
        self.transform = transform or (lambda item, _cat: f"Plain rewrite: {item['text']}")
        self.calls = []

    def call(self, system, prompt, schema, tier="fast", model=None):
        self.calls.append((system, prompt, schema, tier))
        cat = _extract_prompt_category(prompt)
        items = _extract_prompt_items(prompt)
        out = [{"id": str(it["id"]), "text": self.transform(it, cat)} for it in items]
        return {"items": out}, {"model": model or self.model_fast, "input_tokens": 20, "output_tokens": 20}


def _inline_cmd_backend():
    """Return a shell command invoking a tiny inline Python script for --backend cmd."""
    code = (
        "import json, sys; "
        "req = json.loads(sys.stdin.read()); "
        "items = json.loads(req['prompt'].split('Items:\\n', 1)[1]); "
        "out = [{'id': str(it['id']), 'text': 'Plain: ' + it['text']} for it in items]; "
        "print(json.dumps({'items': out}))"
    )
    return f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"


def _write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(K.dumps(data))


def _read_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _build_full_knowledge(kdir):
    """Populate a knowledge directory covering every prose category."""
    _write_json(
        os.path.join(kdir, "project.json"),
        {
            "format": K.FORMAT,
            "project": {
                "title": "Demo Toolkit",
                "plain": "Raw overview referencing [[file:src/core.py]] with energy $E = mc^2$ for callers.",
                "summary": "Compact summary describing core numerical orchestration utilities.",
                K.PROV: _prov(target="top", sha="sha-project"),
            },
            "settings": {},
        },
    )
    _write_json(
        os.path.join(kdir, "concepts.json"),
        {
            "concepts": [
                {
                    "id": "pipeline",
                    "title": "Processing Pipeline",
                    "plain": "Coordinates staged transforms in [[src/core.py]] using $$a + b = c$$ invariants.",
                    K.PROV: _prov(target="concept:pipeline", sha="sha-concept"),
                }
            ],
            "flows": [
                {
                    "from": "ingest",
                    "to": "pipeline",
                    "label": "Streams normalized numeric batches into downstream aggregation",
                    K.PROV: _prov(target="flow:ingest>pipeline", sha="sha-flow"),
                }
            ],
        },
    )
    _write_json(
        os.path.join(kdir, "layers.json"),
        {
            "layers": [
                {
                    "id": "compute",
                    "title": "Compute Layer",
                    "plain": "Houses deterministic numeric kernels without external side effects.",
                    K.PROV: _prov(target="layer:compute", sha="sha-layer"),
                }
            ]
        },
    )
    _write_json(
        os.path.join(kdir, "folders.json"),
        {
            "folders": [
                {
                    "path": "src",
                    "title": "Source Modules",
                    "summary": "Contains primary processing and formatting modules for the library.",
                    "description": "Holds core execution entry points and shared formatting helpers.",
                    K.PROV: _prov(target="folder:src", sha="sha-folder"),
                }
            ]
        },
    )
    _write_json(
        os.path.join(kdir, "glossary.json"),
        {
            "terms": [
                {
                    "id": "batch",
                    "term": "Batch",
                    "plain": "A fixed-size collection of numeric records processed together.",
                    K.PROV: _prov(target="glossary:batch", sha="sha-g1"),
                },
                {
                    "id": "kernel",
                    "term": "Kernel",
                    "definition": "A self-contained calculation step applied across each input slice.",
                    K.PROV: _prov(target="glossary:kernel", sha="sha-g2"),
                },
            ]
        },
    )
    _write_json(
        os.path.join(kdir, "files", "src", "core.py.json"),
        {
            "path": "src/core.py",
            "note": {
                "plain": "Core execution module exposing aggregation routines for callers.",
                K.PROV: _prov(target="file:src/core.py", sha="sha-core-file"),
            },
            "symbols": {
                "compute@src/core.py": {
                    "plain": "Computes scaled running totals over an ordered sequence of floats.",
                    K.PROV: _prov(target="symbol:compute@src/core.py", sha="sha-core-sym"),
                }
            },
            "regions": [
                {
                    "kind": "auto",
                    "lines": [1, 12],
                    "title": "compute",
                    "plain": "Loops across input samples and accumulates bounded running sums.",
                    K.PROV: _prov(target="region:src/core.py:1-12", sha="sha-core-reg"),
                }
            ],
        },
    )
    _write_json(
        os.path.join(kdir, "files", "src", "util.py.json"),
        {
            "path": "src/util.py",
            "note": {
                "plain": "Formatting helper module turning numeric outputs into clean strings.",
                K.PROV: _prov(target="file:src/util.py", sha="sha-util-file"),
            },
            "symbols": {
                "format_val@src/util.py": {
                    "plain": "Formats a floating-point metric with fixed decimal precision.",
                    K.PROV: _prov(target="symbol:format_val@src/util.py", sha="sha-util-sym"),
                }
            },
            "regions": [
                {
                    "kind": "auto",
                    "lines": [1, 8],
                    "title": "format_val",
                    "plain": "Clamps NaN values and renders rounded string representations.",
                    K.PROV: _prov(target="region:src/util.py:1-8", sha="sha-util-reg"),
                }
            ],
        },
    )


class TestPlainRewriteCategories(unittest.TestCase):
    def test_rewrites_all_categories_and_preserves_provenance(self):
        with tempfile.TemporaryDirectory() as tmp:
            kdir = os.path.join(tmp, "knowledge")
            cache = os.path.join(tmp, "cache")
            _build_full_knowledge(kdir)
            before = {
                rel: _read_json(os.path.join(kdir, rel))
                for rel in (
                    "project.json",
                    "concepts.json",
                    "layers.json",
                    "folders.json",
                    "glossary.json",
                    "files/src/core.py.json",
                    "files/src/util.py.json",
                )
            }

            backend = _MockPlainBackend()
            res = plain_mod.run_plain(kdir, backend=backend, cache_dir=cache, workers=2, log=None)

            self.assertFalse(res["dry_run"])
            self.assertEqual(res["candidates"], 15)
            self.assertEqual(res["rewritten"], 15)
            self.assertEqual(res["rejected"], 0)

            after = {rel: _read_json(os.path.join(kdir, rel)) for rel in before}

            # Every target item is rewritten and preserves generated_by + inputs intact.
            checks = [
                (before["project.json"]["project"], after["project.json"]["project"], ("plain", "summary")),
                (before["concepts.json"]["concepts"][0], after["concepts.json"]["concepts"][0], ("plain",)),
                (before["concepts.json"]["flows"][0], after["concepts.json"]["flows"][0], ("label",)),
                (before["layers.json"]["layers"][0], after["layers.json"]["layers"][0], ("plain",)),
                (before["folders.json"]["folders"][0], after["folders.json"]["folders"][0], ("summary", "description")),
                (before["glossary.json"]["terms"][0], after["glossary.json"]["terms"][0], ("plain",)),
                (before["glossary.json"]["terms"][1], after["glossary.json"]["terms"][1], ("definition",)),
                (before["files/src/core.py.json"]["note"], after["files/src/core.py.json"]["note"], ("plain",)),
                (
                    before["files/src/core.py.json"]["symbols"]["compute@src/core.py"],
                    after["files/src/core.py.json"]["symbols"]["compute@src/core.py"],
                    ("plain",),
                ),
                (before["files/src/core.py.json"]["regions"][0], after["files/src/core.py.json"]["regions"][0], ("plain",)),
                (before["files/src/util.py.json"]["note"], after["files/src/util.py.json"]["note"], ("plain",)),
                (
                    before["files/src/util.py.json"]["symbols"]["format_val@src/util.py"],
                    after["files/src/util.py.json"]["symbols"]["format_val@src/util.py"],
                    ("plain",),
                ),
                (before["files/src/util.py.json"]["regions"][0], after["files/src/util.py.json"]["regions"][0], ("plain",)),
            ]

            for old_item, new_item, fields in checks:
                for field in fields:
                    self.assertTrue(new_item[field].startswith("Plain rewrite: "), msg=f"{field} not rewritten")
                    self.assertIn(old_item[field], new_item[field])
                self.assertEqual(new_item[K.PROV]["generated_by"], old_item[K.PROV]["generated_by"])
                self.assertEqual(new_item[K.PROV]["inputs"], old_item[K.PROV]["inputs"])
                pp = new_item[K.PROV]["plain_pass"]
                self.assertEqual(pp["version"], plain_mod.VERSION)
                self.assertEqual(pp["model"], "mock-fast")
                if len(fields) > 1:
                    self.assertEqual(set(pp["fields"].keys()), set(fields))


class TestPlainExceptionsAndIdempotency(unittest.TestCase):
    def test_skips_reviewed_and_trivial_items(self):
        with tempfile.TemporaryDirectory() as tmp:
            kdir = os.path.join(tmp, "knowledge")
            cache = os.path.join(tmp, "cache")
            _write_json(
                os.path.join(kdir, "concepts.json"),
                {
                    "concepts": [
                        {
                            "id": "editable",
                            "title": "Editable",
                            "plain": "Unreviewed concept prose that should be rewritten cleanly.",
                            K.PROV: _prov(target="concept:editable"),
                        },
                        {
                            "id": "reviewed",
                            "title": "Reviewed",
                            "plain": "Human reviewed prose that must remain completely untouched.",
                            K.PROV: _prov(
                                target="concept:reviewed",
                                reviewed={"by": "alice", "date": "2026-01-20"},
                            ),
                        },
                    ],
                    "flows": [],
                },
            )
            _write_json(
                os.path.join(kdir, "files", "src", "mod.py.json"),
                {
                    "path": "src/mod.py",
                    "note": {
                        "plain": "Reviewed file note that must never be modified by automation.",
                        K.PROV: _prov(
                            target="file:src/mod.py",
                            reviewed={"by": "bob", "date": "2026-01-21"},
                        ),
                    },
                    "symbols": {
                        "empty@src/mod.py": {"plain": "", K.PROV: _prov(target="symbol:empty@src/mod.py")},
                        "short@src/mod.py": {"plain": "OK value", K.PROV: _prov(target="symbol:short@src/mod.py")},
                        "digits@src/mod.py": {
                            "plain": "123456789012345",
                            K.PROV: _prov(target="symbol:digits@src/mod.py"),
                        },
                    },
                    "regions": [
                        {
                            "kind": "preamble",
                            "lines": [1, 3],
                            "title": "Preamble",
                            "plain": "Imports standard library modules.",
                            K.PROV: _prov(target="region:src/mod.py:1-3"),
                        },
                        {
                            "kind": "using",
                            "lines": [4, 5],
                            "title": "Aliases",
                            "plain": "Aliases helper types from core.",
                            K.PROV: _prov(target="region:src/mod.py:4-5"),
                        },
                        {
                            "kind": "auto",
                            "lines": [6, 15],
                            "title": "worker",
                            "plain": "Validates incoming payloads and returns normalized records.",
                            K.PROV: _prov(target="region:src/mod.py:6-15"),
                        },
                    ],
                },
            )

            backend = _MockPlainBackend()
            res = plain_mod.run_plain(kdir, backend=backend, cache_dir=cache, log=None)

            self.assertEqual(res["skipped"]["reviewed"], 2)
            self.assertEqual(res["skipped"]["trivial"], 5)
            self.assertEqual(res["candidates"], 2)
            self.assertEqual(res["rewritten"], 2)

            concepts = _read_json(os.path.join(kdir, "concepts.json"))["concepts"]
            self.assertTrue(concepts[0]["plain"].startswith("Plain rewrite: "))
            self.assertEqual(concepts[1]["plain"], "Human reviewed prose that must remain completely untouched.")
            self.assertNotIn("plain_pass", concepts[1][K.PROV])

            fdoc = _read_json(os.path.join(kdir, "files", "src", "mod.py.json"))
            self.assertEqual(fdoc["note"]["plain"], "Reviewed file note that must never be modified by automation.")
            self.assertEqual(fdoc["symbols"]["empty@src/mod.py"]["plain"], "")
            self.assertEqual(fdoc["symbols"]["short@src/mod.py"]["plain"], "OK value")
            self.assertEqual(fdoc["regions"][0]["plain"], "Imports standard library modules.")
            self.assertEqual(fdoc["regions"][1]["plain"], "Aliases helper types from core.")
            self.assertTrue(fdoc["regions"][2]["plain"].startswith("Plain rewrite: "))

    def test_only_category_and_glob_filters(self):
        with tempfile.TemporaryDirectory() as tmp:
            kdir = os.path.join(tmp, "knowledge")
            cache = os.path.join(tmp, "cache")
            _build_full_knowledge(kdir)

            backend = _MockPlainBackend()
            res_cat = plain_mod.run_plain(
                kdir, backend=backend, cache_dir=cache, only="layers,glossary", log=None
            )
            self.assertEqual(res_cat["rewritten"], 3)
            self.assertEqual(res_cat["skipped"]["filtered"], 12)
            self.assertTrue(_read_json(os.path.join(kdir, "layers.json"))["layers"][0]["plain"].startswith("Plain rewrite: "))
            self.assertFalse(_read_json(os.path.join(kdir, "project.json"))["project"]["plain"].startswith("Plain rewrite: "))
            self.assertFalse(
                _read_json(os.path.join(kdir, "files", "src", "core.py.json"))["note"]["plain"].startswith("Plain rewrite: ")
            )

            res_glob = plain_mod.run_plain(
                kdir, backend=backend, cache_dir=cache, only="src/core.*", log=None
            )
            self.assertEqual(res_glob["rewritten"], 3)
            self.assertEqual(res_glob["skipped"]["filtered"], 12)
            self.assertTrue(
                _read_json(os.path.join(kdir, "files", "src", "core.py.json"))["note"]["plain"].startswith("Plain rewrite: ")
            )
            self.assertFalse(
                _read_json(os.path.join(kdir, "files", "src", "util.py.json"))["note"]["plain"].startswith("Plain rewrite: ")
            )

    def test_second_run_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            kdir = os.path.join(tmp, "knowledge")
            cache = os.path.join(tmp, "cache")
            _build_full_knowledge(kdir)

            backend = _MockPlainBackend()
            first = plain_mod.run_plain(kdir, backend=backend, cache_dir=cache, log=None)
            self.assertEqual(first["rewritten"], 15)
            self.assertGreater(len(backend.calls), 0)

            backend.calls.clear()
            second = plain_mod.run_plain(kdir, backend=backend, cache_dir=cache, log=None)
            self.assertEqual(second["candidates"], 0)
            self.assertEqual(second["rewritten"], 0)
            self.assertEqual(second["batches"], 0)
            self.assertEqual(second["skipped"]["already_plain"], first["rewritten"])
            self.assertEqual(len(backend.calls), 0)


class TestPlainValidationGuardrails(unittest.TestCase):
    def test_rejects_dropped_or_mutated_citations_and_math(self):
        with tempfile.TemporaryDirectory() as tmp:
            kdir = os.path.join(tmp, "knowledge")
            cache = os.path.join(tmp, "cache")
            _write_json(
                os.path.join(kdir, "concepts.json"),
                {
                    "concepts": [
                        {
                            "id": "drop-cit",
                            "title": "Drop Citation",
                            "plain": "Delegates execution to [[file:src/core.py]] after validation.",
                            K.PROV: _prov(target="concept:drop-cit"),
                        },
                        {
                            "id": "mutate-cit",
                            "title": "Mutate Citation",
                            "plain": "Calls [[compute@src/core.py]] to produce bounded totals.",
                            K.PROV: _prov(target="concept:mutate-cit"),
                        },
                    ],
                    "flows": [],
                },
            )
            _write_json(
                os.path.join(kdir, "files", "src", "math.py.json"),
                {
                    "path": "src/math.py",
                    "note": {
                        "plain": "Evaluates the linear blend $x_i + y_i$ across vector lanes.",
                        K.PROV: _prov(target="file:src/math.py"),
                    },
                    "symbols": {
                        "norm@src/math.py": {
                            "plain": "Computes the exact relation $$a^2 + b^2 = c^2$$ for each pair.",
                            K.PROV: _prov(target="symbol:norm@src/math.py"),
                        }
                    },
                },
            )

            orig_concepts = copy.deepcopy(_read_json(os.path.join(kdir, "concepts.json")))
            orig_file = copy.deepcopy(_read_json(os.path.join(kdir, "files", "src", "math.py.json")))

            def bad_transform(item, _cat):
                ctx = item["context"]
                if "drop-cit" in ctx:
                    return "Delegates execution after validation without any reference."
                if "mutate-cit" in ctx:
                    return "Calls [[other@src/core.py]] to produce bounded totals."
                if ctx.startswith("file:"):
                    return "Evaluates the linear blend across vector lanes."
                return "Computes the exact relation $$a^2 - b^2 = c^2$$ for each pair."

            backend = _MockPlainBackend(transform=bad_transform)
            res = plain_mod.run_plain(kdir, backend=backend, cache_dir=cache, log=None)

            self.assertEqual(res["candidates"], 4)
            self.assertEqual(res["rewritten"], 0)
            self.assertEqual(res["rejected"], 4)
            self.assertEqual(_read_json(os.path.join(kdir, "concepts.json")), orig_concepts)
            self.assertEqual(_read_json(os.path.join(kdir, "files", "src", "math.py.json")), orig_file)

    def test_sanitizes_em_and_en_dashes_in_llm_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            kdir = os.path.join(tmp, "knowledge")
            cache = os.path.join(tmp, "cache")
            _write_json(
                os.path.join(kdir, "layers.json"),
                {
                    "layers": [
                        {
                            "id": "io",
                            "title": "IO Layer",
                            "plain": "Reads records via [[file:src/core.py]] for indices $0 <= i < n$.",
                            K.PROV: _prov(target="layer:io"),
                        }
                    ]
                },
            )

            def dash_transform(_item, _cat):
                return (
                    "Reads records via [[file:src/core.py]] \u2014 fast path "
                    "for indices $0 <= i < n$ (rows 1\u201310)."
                )

            backend = _MockPlainBackend(transform=dash_transform)
            res = plain_mod.run_plain(kdir, backend=backend, cache_dir=cache, log=None)

            self.assertEqual(res["rewritten"], 1)
            self.assertEqual(res["rejected"], 0)
            text = _read_json(os.path.join(kdir, "layers.json"))["layers"][0]["plain"]
            self.assertNotIn("\u2014", text)
            self.assertNotIn("\u2013", text)
            self.assertIn(" - fast path ", text)
            self.assertIn("(rows 1-10)", text)
            self.assertIn("[[file:src/core.py]]", text)
            self.assertIn("$0 <= i < n$", text)


class TestPlainCLIEndToEnd(unittest.TestCase):
    def test_cli_plain_dry_run_json_and_cmd_backend(self):
        with tempfile.TemporaryDirectory() as tmp:
            kdir = os.path.join(tmp, "knowledge")
            cache = os.path.join(tmp, "cache")
            _build_full_knowledge(kdir)
            cmd = _inline_cmd_backend()

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main([
                    "plain", kdir,
                    "--backend", "cmd",
                    "--backend-cmd", cmd,
                    "--cache", cache,
                    "--dry-run", "--json",
                ])
            self.assertEqual(rc, 0)
            plan = json.loads(buf.getvalue())
            self.assertTrue(plan["dry_run"])
            self.assertEqual(plan["candidates"], 15)
            self.assertEqual(plan["rewritten"], 0)
            self.assertGreater(plan["batches"], 0)
            self.assertFalse(
                _read_json(os.path.join(kdir, "project.json"))["project"]["plain"].startswith("Plain: ")
            )

            with contextlib.redirect_stdout(io.StringIO()):
                rc = cli_main([
                    "plain", kdir,
                    "--backend", "cmd",
                    "--backend-cmd", cmd,
                    "--cache", cache,
                    "--workers", "2",
                ])
            self.assertEqual(rc, 0)

            proj = _read_json(os.path.join(kdir, "project.json"))["project"]
            self.assertTrue(proj["plain"].startswith("Plain: "))
            self.assertTrue(proj["summary"].startswith("Plain: "))
            self.assertIn("plain_pass", proj[K.PROV])
            core_doc = _read_json(os.path.join(kdir, "files", "src", "core.py.json"))
            self.assertTrue(core_doc["note"]["plain"].startswith("Plain: "))
            self.assertTrue(core_doc["regions"][0]["plain"].startswith("Plain: "))

    def test_cli_run_level0_plain_rewrites_auto_regions_and_passes_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "repo")
            os.makedirs(os.path.join(repo, "pkg"), exist_ok=True)
            with open(os.path.join(repo, "lantern.toml"), "w", encoding="utf-8") as f:
                f.write(
                    '[project]\nname = "mini"\n\n'
                    '[index]\nlanguages = ["python"]\n\n'
                    '[index.python]\npaths = ["pkg/*.py"]\n'
                )
            with open(os.path.join(repo, "README.md"), "w", encoding="utf-8") as f:
                f.write("# Mini\n\nSmall numeric helper package for testing.\n")
            with open(os.path.join(repo, "pkg", "calc.py"), "w", encoding="utf-8") as f:
                f.write(
                    '"""Numeric helper routines for vector scaling."""\n\n'
                    "def scale_values(values, factor):\n"
                    '    """Multiply each finite value by a positive factor."""\n'
                    "    result = []\n"
                    "    for val in values:\n"
                    "        if val is None:\n"
                    "            continue\n"
                    "        result.append(val * factor)\n"
                    "    return result\n\n"
                    "def total_scaled(values, factor):\n"
                    '    """Return the sum of scaled values for a sequence."""\n'
                    "    scaled = scale_values(values, factor)\n"
                    "    acc = 0.0\n"
                    "    for item in scaled:\n"
                    "        acc += item\n"
                    "    return acc\n"
                )
            for git_cmd in (
                ["git", "-C", repo, "init", "-q"],
                ["git", "-C", repo, "config", "user.name", "Test"],
                ["git", "-C", repo, "config", "user.email", "test@example.com"],
                ["git", "-C", repo, "add", "."],
                ["git", "-C", repo, "commit", "-q", "-m", "initial"],
            ):
                subprocess.run(git_cmd, check=True, capture_output=True)

            work = os.path.join(tmp, "work")
            out_html = os.path.join(tmp, "viewer.html")
            cmd = _inline_cmd_backend()

            with contextlib.redirect_stdout(io.StringIO()):
                rc = cli_main([
                    "run", repo,
                    "--out", out_html,
                    "--work", work,
                    "--level", "0",
                    "--plain",
                    "--backend", "cmd",
                    "--backend-cmd", cmd,
                    "--workers", "2",
                ])
            self.assertEqual(rc, 0)
            self.assertTrue(os.path.isfile(out_html))

            kdir = os.path.join(work, "knowledge")
            idx_db = os.path.join(work, "index.sqlite")
            calc_doc = _read_json(os.path.join(kdir, "files", "pkg", "calc.py.json"))
            auto_regions = [
                r for r in calc_doc.get("regions", [])
                if (r.get(K.PROV) or {}).get("generated_by", {}).get("model") == "lantern fill-regions"
            ]
            self.assertGreater(len(auto_regions), 0)
            rewritten_auto = [
                r for r in auto_regions
                if r.get("plain", "").startswith("Plain: ") and "plain_pass" in (r.get(K.PROV) or {})
            ]
            self.assertGreater(len(rewritten_auto), 0)

            errors = check_mod.check(kdir, idx_db, repo, log=lambda _: None)
            self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
