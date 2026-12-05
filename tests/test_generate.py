"""Tests for lantern generate (precomputations, Level 0 baseline, query catalog, driver, CLI)."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest

from lantern import build as build_mod
from lantern import check as check_mod
from lantern import kdb as kdb_mod
from lantern import knowledge as K
from lantern.cli import main as cli_main
from lantern.citations import index_resolver
from lantern.config import resolve_config
from lantern.generate.driver import (
    _normalize_citations,
    plan_generation,
    run_generation,
    select_scope,
)
from lantern.generate.eval import adjusted_rand_index, mojofm, score_concepts
from lantern.generate.evidence_extract import build_file_atoms, extract_file_evidence, sample_budget
from lantern.generate.llm import LLMBackend
from lantern.generate.precompute import (
    _is_process_doc,
    concept_dossier,
    extract_glossary_candidates,
    preslice_functions,
    scc_layers,
)
from lantern.generate.queries import SCHEMA_PROJECT_GOALS, validate_json
from lantern.generate.settings import resolve_generate_settings
from lantern.prepare import prepare as prepare_run

HERE = os.path.dirname(os.path.abspath(__file__))
SAMPLE = os.path.join(HERE, "sample")


def _make_test_repo(tmp):
    """Create a small multi-language git repository (C++ + Python) with long functions and docs."""
    repo = os.path.join(tmp, "repo")
    shutil.copytree(SAMPLE, repo, ignore=shutil.ignore_patterns("docs"))

    # Add a long C++ function (> 15 code lines) so Level 4 pre-slicer exercises C++ statements
    long_cpp = os.path.join(repo, "src", "pipeline.cpp")
    with open(long_cpp, "w", encoding="utf-8") as f:
        f.write(
            "// Pipeline runner for computing scaled sums.\n"
            "#include \"math.hpp\"\n"
            "#include <vector>\n\n"
            "namespace sample {\n\n"
            "/// Run a multi-step scaling pipeline over values.\n"
            "double run_pipeline(int n, double scale) {\n"
            "  // Step 1: validate arguments\n"
            "  if (n <= 0) {\n"
            "    return 0.0;\n"
            "  }\n"
            "  if (scale == 0.0) {\n"
            "    return 0.0;\n"
            "  }\n\n"
            "  // Step 2: build work array\n"
            "  std::vector<double> vals;\n"
            "  vals.reserve(static_cast<size_t>(n));\n"
            "  for (int i = 0; i < n; ++i) {\n"
            "    double base = static_cast<double>(i + 1);\n"
            "    vals.push_back(base * scale);\n"
            "  }\n\n"
            "  // Step 3: accumulate results\n"
            "  double total = 0.0;\n"
            "  for (size_t i = 0; i < vals.size(); ++i) {\n"
            "    double item = vals[i];\n"
            "    total += add(total, item);\n"
            "  }\n\n"
            "  // Step 4: normalize output\n"
            "  double mean = total / static_cast<double>(n);\n"
            "  if (mean < 0.0) {\n"
            "    mean = -mean;\n"
            "  }\n"
            "  return mean;\n"
            "}\n\n"
            "}  // namespace sample\n"
        )

    # Add a Python script with a long function (> 15 code lines)
    os.makedirs(os.path.join(repo, "scripts"), exist_ok=True)
    with open(os.path.join(repo, "scripts", "analyze.py"), "w", encoding="utf-8") as f:
        f.write(
            '"""Analyze outputs from sample runs."""\n\n'
            "def summarize_series(values, threshold=1.0):\n"
            '    """Compute basic summary statistics for a numeric series."""\n'
            "    # Validate input\n"
            "    if not values:\n"
            "        return {'count': 0, 'above': 0, 'total': 0.0}\n"
            "    cleaned = []\n"
            "    for v in values:\n"
            "        if v is None:\n"
            "            continue\n"
            "        cleaned.append(float(v))\n\n"
            "    # Aggregate above threshold\n"
            "    total = 0.0\n"
            "    above = 0\n"
            "    for x in cleaned:\n"
            "        total += x\n"
            "        if x >= threshold:\n"
            "            above += 1\n\n"
            "    # Build result dictionary\n"
            "    count = len(cleaned)\n"
            "    avg = total / count if count else 0.0\n"
            "    peak = max(cleaned) if cleaned else 0.0\n"
            "    low = min(cleaned) if cleaned else 0.0\n"
            "    return {'count': count, 'above': above, 'total': total, 'avg': avg, 'peak': peak, 'low': low}\n"
        )

    # Extend README with a bold term for glossary extraction
    with open(os.path.join(repo, "README.md"), "a", encoding="utf-8") as f:
        f.write("\n## Concepts\n\n**Pipeline Runner**: executes multi-step arithmetic over vectors.\n")

    # Configure build/compile_commands.json including src/pipeline.cpp
    comp_in = os.path.join(repo, "compile_commands.json.in")
    with open(comp_in, encoding="utf-8") as f:
        entries = json.loads(f.read().replace("@REPO@", os.path.realpath(repo)))
    real_repo = os.path.realpath(repo)
    entries.append({
        "directory": real_repo,
        "command": f"clang++ -std=c++17 -I{real_repo}/include -c {real_repo}/src/pipeline.cpp -o /tmp/pipeline.o",
        "file": os.path.join(real_repo, "src", "pipeline.cpp"),
    })
    os.makedirs(os.path.join(repo, "build"), exist_ok=True)
    with open(os.path.join(repo, "build", "compile_commands.json"), "w", encoding="utf-8") as f:
        json.dump(entries, f, indent=2)

    # Enable Python indexing in lantern.toml
    toml_path = os.path.join(repo, "lantern.toml")
    with open(toml_path, encoding="utf-8") as f:
        t = f.read()
    t = t.replace('languages = ["cpp"]', 'languages = ["cpp", "python"]')
    if "[index.python]" not in t:
        t += '\n[index.python]\npaths = ["scripts/*.py"]\n'
    with open(toml_path, "w", encoding="utf-8") as f:
        f.write(t)

    # Init git repo so prepare works cleanly
    for cmd in (
        ["git", "-C", repo, "init", "-q"],
        ["git", "-C", repo, "config", "user.name", "Test"],
        ["git", "-C", repo, "config", "user.email", "test@example.com"],
        ["git", "-C", repo, "add", "."],
        ["git", "-C", repo, "commit", "-q", "-m", "initial"],
    ):
        subprocess.run(cmd, check=True)
    return repo


class MockGenerateBackend(LLMBackend):
    """Deterministic stateless mock backend that produces schema-valid responses from the prompt."""

    name = "mock-llm"

    def __init__(self, fail_concept_once=False):
        super().__init__(model_high="mock-high", model_fast="mock-fast")
        self.fail_concept_once = fail_concept_once
        self.calls = []

    def call(self, system, prompt, schema, tier="fast", model=None):
        self.calls.append((tier, model or self.model_for(tier), prompt[:80]))
        req = set(schema.get("required") or [])
        usage = {"model": model or self.model_for(tier), "input_tokens": len(prompt) // 4, "output_tokens": 120}

        if req == {"title", "plain"}:
            return {
                "title": "Sample Project",
                "plain": "Sample Project computes arithmetic sums and runs multi-step numeric pipelines. "
                         "It takes command-line arguments and numeric sequences and prints aggregated values.",
            }, usage

        if req == {"descriptors"}:
            payload = self._extract_json_block(prompt)
            return {
                "descriptors": [
                    {
                        "atom_id": a["atom_id"],
                        "role": f"Implements functionality of {', '.join(a['files'])}.",
                        "multi_role": "multi_role" in (a.get("regimes") or []),
                    }
                    for a in payload["atoms"]
                ]
            }, usage

        if req == {"cards"}:
            payload = self._extract_json_block(prompt)
            cards = []
            for cl in payload["clusters"]:
                aids = [a["atom_id"] for a in cl["atoms"]]
                if len(aids) >= 2:
                    # Exercise semantic sub-splitting: split one cluster into two sub-cards
                    mid = len(aids) // 2
                    cards.append({
                        "id": f"{cl['id']}-a", "title": f"Part A of {cl['id']}",
                        "role": f"First semantic role separated from {cl['id']}.",
                        "atom_ids": aids[:mid], "inputs": "inputs", "outputs": "mid",
                    })
                    cards.append({
                        "id": f"{cl['id']}-b", "title": f"Part B of {cl['id']}",
                        "role": f"Second semantic role separated from {cl['id']}.",
                        "atom_ids": aids[mid:], "inputs": "mid", "outputs": "outputs",
                    })
                else:
                    cards.append({
                        "id": cl["id"], "title": f"Cluster {cl['id']}",
                        "role": f"Cohesive role for {cl['id']}.",
                        "atom_ids": aids, "inputs": "inputs", "outputs": "outputs",
                    })
            return {"cards": cards}, usage

        if req == {"areas"}:
            payload = self._extract_json_block(prompt)
            n_cards = len(payload.get("cards") or [])
            # Parse min/max from prompt ("Define X to Y mutually exclusive")
            import re as _re
            m = _re.search(r"Define (\d+) to (\d+)", prompt)
            min_a = int(m.group(1)) if m else 2
            max_a = int(m.group(2)) if m else 4
            k = max(min_a, min(max_a, 4 if n_cards >= 8 else 2))
            parent = (payload.get("parent_area") or {}).get("id") or "top"
            return {
                "areas": [
                    {
                        "id": f"{parent}-area-{i + 1}",
                        "title": f"Functional area {i + 1}",
                        "plain": f"Handles cohesive responsibilities for architectural partition {i + 1} across modules.",
                        "includes": f"Modules assigned to partition {i + 1}.",
                        "excludes": "Unrelated external partitions.",
                    }
                    for i in range(k)
                ]
            }, usage

        if req == {"assignments"}:
            payload = self._extract_json_block(prompt)
            areas = [a["id"] for a in payload["areas"]]
            cards = payload["cards"]
            assignments = []
            for idx, c in enumerate(cards):
                # Deterministic spread across areas
                aid = areas[idx % len(areas)]
                assignments.append({"card_id": c["id"], "area_id": aid})
            return {"assignments": assignments}, usage

        if req == {"leaves"}:
            payload = self._extract_json_block(prompt)
            if "groups" in payload:
                return {
                    "leaves": [
                        {
                            "group_id": g["group_id"],
                            "id": f"{payload['area']['id']}-{g['group_id']}",
                            "title": f"Module group {idx + 1}",
                            "order": idx,
                            "plain": f"Implements cohesive operations across {g['file_count']} source files.",
                        }
                        for idx, g in enumerate(payload["groups"])
                    ]
                }, usage
            cards = payload["cards"]
            area_id = payload["area"]["id"]
            # Pack into <= 9 leaves each <= 40 files
            bins = []
            cur, cur_f = [], 0
            for c in cards:
                cf = int(c.get("file_count") or 1)
                if cur and (cur_f + cf > 40 or (len(cur) >= max(1, len(cards) // 2) and len(bins) < 3)):
                    bins.append(cur)
                    cur, cur_f = [], 0
                cur.append(c["id"])
                cur_f += cf
            if cur:
                bins.append(cur)
            if len(bins) > 9:
                merged = [[] for _ in range(9)]
                for i, b in enumerate(bins):
                    merged[i % 9].extend(b)
                bins = [b for b in merged if b]
            return {
                "leaves": [
                    {
                        "id": f"{area_id}-leaf-{idx + 1}",
                        "title": f"Subsystem component {idx + 1}",
                        "order": idx,
                        "plain": f"Implements core logic for {len(cids)} grouped subsystem cards.",
                        "card_ids": cids,
                    }
                    for idx, cids in enumerate(bins)
                ]
            }, usage

        if req == {"flows"}:
            payload = self._extract_json_block(prompt)
            return {
                "flows": [
                    {
                        "from": e["from"],
                        "to": e["to"],
                        "label": "Calls shared module interfaces and data",
                    }
                    for e in payload.get("measured_edges") or []
                ]
            }, usage

        if req == {"concepts", "flows"}:
            c_props = schema["properties"]["concepts"]["items"]["properties"]
            if "group_ids" in c_props:
                payload = self._extract_json_block(prompt)
                gids = [c["id"] for c in payload["cards"]]
                half = max(1, len(gids) // 2)
                g1, g2 = gids[:half], gids[half:]
                concepts = [
                    {"id": "system", "title": "Sample system", "parent": None, "order": 0, "kind": "program",
                     "plain": "Top-level program assembled via semantic sub-split cards.", "group_ids": []},
                    {"id": "core", "title": "Core subsystems", "parent": "system", "order": 0, "kind": None,
                     "plain": "Primary computation subsystems.", "group_ids": g1},
                    {"id": "drivers", "title": "Drivers and scripts", "parent": "system", "order": 1, "kind": None,
                     "plain": "Supporting entry points and scripts.", "group_ids": g2},
                ]
                return {"concepts": concepts, "flows": [{"from": "drivers", "to": "core", "label": "inputs"}]}, usage
            if "atom_ids" in c_props:
                aids = self._extract_atom_ids(prompt)
                if self.fail_concept_once:
                    self.fail_concept_once = False
                    aids = aids[:-1]
                half = max(1, len(aids) // 2)
                g1, g2 = aids[:half], aids[half:]
                concepts = [
                    {"id": "system", "title": "Sample system", "parent": None, "order": 0, "kind": "program",
                     "plain": "Top-level program executing arithmetic and analysis.", "atom_ids": []},
                    {"id": "core", "title": "Core operations", "parent": "system", "order": 0, "kind": None,
                     "plain": "Implements core arithmetic routines and headers.", "atom_ids": g1},
                    {"id": "drivers", "title": "Drivers and scripts", "parent": "system", "order": 1, "kind": None,
                     "plain": "Runs pipelines, entry points and analysis helpers.", "atom_ids": g2},
                ]
                return {"concepts": concepts, "flows": [{"from": "drivers", "to": "core", "label": "numeric inputs"}]}, usage

        if req == {"layers", "folders"}:
            payload = self._extract_json_block(prompt)
            l_props = schema["properties"]["layers"]["items"]["properties"]
            if "band_ids" in l_props:
                layers = []
                ord_i = 0
                for b in payload["bands"]:
                    is_side = bool(b.get("side"))
                    layers.append({
                        "id": b["band_id"],
                        "title": f"Layer {b['band_id']}",
                        "order": ord_i,
                        "plain": f"Architectural layer expanding {b['band_id']}.",
                        "band_ids": [b["band_id"]],
                        "side": is_side,
                    })
                    ord_i += 1
            else:
                bands = payload["scc_layer_draft"]["bands"]
                side = payload["scc_layer_draft"].get("side") or {}
                layers = []
                for b in bands:
                    layers.append({
                        "id": f"band-{b['order']}",
                        "title": f"Layer {b['order']}",
                        "order": b["order"],
                        "plain": f"Architectural layer {b['order']} derived from dependency ordering.",
                        "members": b["members"],
                        "side": False,
                    })
                nxt = len(layers)
                for s in side.values():
                    layers.append({
                        "id": s["id"],
                        "title": s["title"],
                        "order": nxt,
                        "plain": "Automated test files exercising the library.",
                        "members": s["members"],
                        "side": True,
                    })
                    nxt += 1
            folders = []
            for f in payload["folders"]:
                folders.append({
                    "path": f["path"],
                    "title": "Root" if f["path"] == "." else f["path"].split("/")[-1].title(),
                    "summary": f"Holds {f['subtree_files']} indexed files.",
                    "description": f"Folder {f['path']} containing {f['direct_files']} direct source files.",
                })
            return {"layers": layers, "folders": folders}, usage

        if req == {"terms"}:
            return {
                "terms": [
                    {"id": "pipeline-runner", "term": "Pipeline Runner", "aliases": ["pipeline"],
                     "case": "fold", "plain": "A multi-step numeric sequence processor over vector values."}
                ]
            }, usage

        if req == {"files"}:
            arr = self._extract_json_array(prompt)
            want_syms = "symbols" in (schema["properties"]["files"]["items"]["properties"])
            out = []
            for pkt in arr:
                entry = {
                    "path": pkt["path"],
                    "plain": f"Implements the responsibilities of {os.path.basename(pkt['path'])} "
                             f"within its module and exposes its declared interface.",
                }
                if want_syms:
                    entry["symbols"] = [
                        {"key": s["key"], "plain": f"Performs the documented operation of {s['qualified_name']}."}
                        for s in pkt.get("symbols_needed") or []
                    ]
                out.append(entry)
            return {"files": out}, usage

        if req == {"functions"}:
            arr = self._extract_json_array(prompt)
            out = []
            for fn in arr:
                secs = []
                for idx, s in enumerate(fn["proposed_sections"]):
                    secs.append({
                        "lines": s["lines"],
                        "kind": s["kind"],
                        "title": f"Phase {idx + 1}",
                        "plain": f"Executes step {idx + 1} of {fn['symbol']} over lines {s['lines'][0]} to {s['lines'][1]}.",
                    })
                out.append({
                    "path": fn["path"],
                    "symbol": fn["symbol"],
                    "lines": fn["lines"],
                    "title": f"Run {fn['symbol'].split('::')[-1]}",
                    "plain": f"Coordinates the steps of {fn['symbol']} and returns the computed result.",
                    "sections": secs,
                })
            return {"functions": out}, usage

        if req == {"verdicts"}:
            arr = self._extract_json_array(prompt)
            return {
                "verdicts": [{"target": it["target"], "status": "ok", "issue": ""} for it in arr]
            }, usage

        raise AssertionError(f"unexpected schema required={req}")

    def _extract_json_block(self, prompt):
        a = prompt.find("{")
        b = prompt.rfind("\n\nTask:")
        return json.loads(prompt[a:b])

    def _extract_json_array(self, prompt):
        a = prompt.find("[")
        b = prompt.rfind("\n\nTask:")
        return json.loads(prompt[a:b])

    def _extract_atom_ids(self, prompt):
        import re
        if "Original task reminder" in prompt:
            # Repair prompt includes missing atom_ids and previous response; extract all atom_ids
            aids = {int(x) for x in re.findall(r'"atom_id":\s*(\d+)', prompt)}
            m = re.search(r"missing from leaf concepts:\s*\[([^\]]+)\]", prompt)
            if m:
                aids |= {int(x.strip()) for x in m.group(1).split(",") if x.strip().isdigit()}
            return sorted(aids)
        data = self._extract_json_block(prompt)
        return sorted(a["atom_id"] for a in data["atoms"])

    def _extract_dossier_files(self, prompt):
        if "Original task reminder" in prompt:
            # Repair prompt includes the truncated original prompt; recover paths via regex
            import re
            paths = sorted(set(re.findall(r'"path":\s*"([^"]+)"', prompt)))
            return paths
        data = self._extract_json_block(prompt)
        return sorted(f["path"] for g in data["groups"] for f in g["files"])


class TestGenerate(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="lantern_gen_test_")
        cls.repo = _make_test_repo(cls.tmp)
        cls.pkg = os.path.join(cls.tmp, "pkg")
        prepare_run(cls.repo, cls.pkg, log=lambda _: None)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_validate_json_helper(self):
        self.assertEqual(validate_json({"title": "App", "plain": "A valid plain technical summary."}, SCHEMA_PROJECT_GOALS), [])
        errs = validate_json({"title": "", "extra": 1}, SCHEMA_PROJECT_GOALS)
        self.assertTrue(any("missing required key 'plain'" in e for e in errs))
        self.assertTrue(any("unexpected keys" in e for e in errs))

    def test_precomputations(self):
        ld = scc_layers(self.pkg)
        self.assertTrue(ld["bands"])
        self.assertEqual(ld["breaks"], [])
        all_layered = [f for b in ld["bands"] for f in b["members"]]
        for s in ld["side"].values():
            all_layered.extend(s["members"])
        dossier = concept_dossier(self.pkg)
        self.assertEqual(len(all_layered), dossier["total_indexed_files"])
        self.assertEqual(len(set(all_layered)), dossier["total_indexed_files"])

        sliced = preslice_functions(os.path.join(self.pkg, "index.sqlite"), self.repo)
        langs = {fn["language"] for fn in sliced}
        self.assertIn("cpp", langs)
        self.assertIn("python", langs)
        for fn in sliced:
            a, b = fn["lines"]
            self.assertGreaterEqual(len(fn["sections"]), 2)
            pos = a
            for s in fn["sections"]:
                self.assertEqual(s["lines"][0], pos)
                self.assertGreaterEqual(s["lines"][1], s["lines"][0])
                pos = s["lines"][1] + 1
            self.assertEqual(pos, b + 1)

        cands = extract_glossary_candidates(self.pkg, os.path.join(self.pkg, "index.sqlite"))
        self.assertTrue(any("pipeline runner" in c["term"].lower() for c in cands))

    def test_level0_baseline_passes_check_and_builds_html(self):
        kdir = os.path.join(self.tmp, "k_level0")
        stats = run_generation(self.pkg, kdir, self.repo, level=0, log=lambda _: None)
        self.assertEqual(stats["llm_calls"], 0)
        self.assertEqual(stats["check_errors"], 0, stats.get("check_error_samples"))

        # Must pass lantern check, build-db, and build end-to-end (including Python auto-regions from fill-regions)
        errs = check_mod.check(kdir, os.path.join(self.pkg, "index.sqlite"), self.repo, log=lambda _: None)
        self.assertEqual(errs, [])
        loaded_l0 = K.load(kdir)
        self.assertIn("scripts/analyze.py", loaded_l0["regions"])
        self.assertTrue(any(r.get("kind") == "auto" for r in loaded_l0["regions"]["scripts/analyze.py"]))

        kdb_path = os.path.join(self.tmp, "level0.lantern.sqlite")
        kdb_mod.build_db(os.path.join(self.pkg, "index.sqlite"), kdir, kdb_path, log=lambda _: None)
        html_path = os.path.join(self.tmp, "level0.html")
        build_mod.build(kdb_path, html_path, log=lambda _: None)
        self.assertTrue(os.path.isfile(html_path))
        self.assertGreater(os.path.getsize(html_path), 10000)

        # Human-reviewed item must survive a Level 0 re-run
        parts = K.read_dir(kdir)
        parts["project.json"]["project"]["plain"] = "Human reviewed summary."
        parts["project.json"]["project"]["provenance"]["reviewed"] = {"by": "owner", "date": "2026-12-04"}
        K.write_dir({"project.json": parts["project.json"]}, kdir)
        run_generation(self.pkg, kdir, self.repo, level=0, log=lambda _: None)
        self.assertEqual(K.load(kdir)["project"]["plain"], "Human reviewed summary.")

    def test_dry_run_plans_and_scope_selectors(self):
        kdir = os.path.join(self.tmp, "k_plan")
        p0 = plan_generation(self.pkg, kdir, self.repo, level=0)
        self.assertEqual(p0["total_queries"], 0)
        p1 = plan_generation(self.pkg, kdir, self.repo, level=1, settings_overrides={"use_descriptors": False})
        self.assertEqual(p1["total_queries"], 4)
        p1_desc = plan_generation(self.pkg, kdir, self.repo, level=1)
        self.assertGreaterEqual(p1_desc["total_queries"], 5)
        self.assertTrue(p1_desc["regimes"])
        p2 = plan_generation(self.pkg, kdir, self.repo, level=2)
        self.assertGreater(p2["total_queries"], p1["total_queries"])
        p4 = plan_generation(self.pkg, kdir, self.repo, level=4, only="scripts/*.py", audit_n=2)
        self.assertEqual(p4["selected_files"], 1)
        self.assertEqual(p4["long_functions_selected"], 1)

        core = select_scope(self.pkg, kdir, only="core")
        self.assertTrue(core)
        top1 = select_scope(self.pkg, kdir, only="top:1")
        self.assertEqual(len(top1), 1)
        py_only = select_scope(self.pkg, kdir, only="scripts/*.py")
        self.assertEqual(py_only, ["scripts/analyze.py"])

    def test_levels_1_to_4_with_mock_repair_cache_and_audit(self):
        kdir = os.path.join(self.tmp, "k_full")
        cache_dir = os.path.join(self.tmp, "llm_cache")

        # Level 1 with intentional concept_tree failure on attempt 1 -> 1 bounded repair -> passes
        mock = MockGenerateBackend(fail_concept_once=True)
        st1 = run_generation(self.pkg, kdir, self.repo, level=1, backend=mock, cache_dir=cache_dir, log=lambda _: None)
        self.assertEqual(st1["repairs"], 1)
        self.assertEqual(st1["findings"], [])
        self.assertEqual(st1["check_errors"], 0, st1.get("check_error_samples"))

        # Re-running Level 1 hits cache 100% (0 new LLM calls)
        mock2 = MockGenerateBackend()
        st1_again = run_generation(self.pkg, kdir, self.repo, level=1, backend=mock2, cache_dir=cache_dir, log=lambda _: None)
        self.assertEqual(st1_again["llm_calls"], 0)
        self.assertGreaterEqual(st1_again["cache_hits"], 4)

        # Level 2 (file notes)
        st2 = run_generation(self.pkg, kdir, self.repo, level=2, backend=mock2, cache_dir=cache_dir, log=lambda _: None)
        self.assertEqual(st2["findings"], [])
        self.assertEqual(st2["check_errors"], 0, st2.get("check_error_samples"))

        # Level 4 (file+symbol notes with --skip-documented + pre-sliced regions + bounded audit)
        st4 = run_generation(self.pkg, kdir, self.repo, level=4, backend=mock2, cache_dir=cache_dir,
                             skip_documented=True, audit_n=2, workers=2, log=lambda _: None)
        self.assertEqual(st4["findings"], [])
        self.assertEqual(st4["check_errors"], 0, st4.get("check_error_samples"))
        self.assertGreaterEqual(len(st4["audit"]), 2)
        self.assertTrue(all(v["status"] == "ok" for v in st4["audit"]))

        # Verify generated regions exist for both C++ and Python long functions and pass build-db + build
        content = K.load(kdir)
        self.assertIn("src/pipeline.cpp", content["regions"])
        self.assertIn("scripts/analyze.py", content["regions"])
        py_funcs = [r for r in content["regions"]["scripts/analyze.py"] if r["kind"] == "function"]
        self.assertEqual(len(py_funcs), 1)
        self.assertTrue(os.path.isfile(os.path.join(kdir, "work", "generate-report.json")))

        kdb_path = os.path.join(self.tmp, "full.lantern.sqlite")
        kdb_mod.build_db(os.path.join(self.pkg, "index.sqlite"), kdir, kdb_path, log=lambda _: None)
        html_path = os.path.join(self.tmp, "full.html")
        build_mod.build(kdb_path, html_path, log=lambda _: None)
        self.assertTrue(os.path.isfile(html_path))

    def test_cli_dry_run_and_level0(self):
        kdir = os.path.join(self.tmp, "k_cli")
        rc = cli_main(["generate", self.pkg, "--knowledge", kdir, "--repo", self.repo, "--level", "1", "--dry-run", "--json"])
        self.assertEqual(rc, 0)
        rc0 = cli_main(["generate", self.pkg, "--knowledge", kdir, "--repo", self.repo, "--level", "0"])
        self.assertEqual(rc0, 0)
        self.assertTrue(os.path.isfile(os.path.join(kdir, "project.json")))

    def test_hierarchical_map_reduce_level1(self):
        kdir = os.path.join(self.tmp, "k_mr")
        cache_dir = os.path.join(self.tmp, "mr_cache")
        plan = plan_generation(self.pkg, kdir, self.repo, level=1, map_reduce_threshold=2)
        self.assertTrue(plan["map_reduce"])
        self.assertTrue(any(s["stage"] == "L1:cluster_cards" for s in plan["stages"]))

        logs = []
        mock = MockGenerateBackend()
        st = run_generation(self.pkg, kdir, self.repo, level=1, backend=mock, cache_dir=cache_dir,
                            map_reduce_threshold=2, workers=2, log=logs.append)
        self.assertTrue(st["map_reduce"])
        self.assertEqual(st["findings"], [])
        self.assertEqual(st["check_errors"], 0, st.get("check_error_samples"))
        self.assertTrue(any("L1:cards:" in line and "ok" in line for line in logs))
        self.assertTrue(any("L1:layers_bands_folders: ok" in line for line in logs))

    def test_python_statements_persisted_in_index(self):
        import sqlite3
        con = sqlite3.connect(os.path.join(self.pkg, "index.sqlite"))
        try:
            rows = con.execute(
                "SELECT s.kind, s.start_line, s.end_line FROM statements s "
                "JOIN files f ON f.id = s.file_id WHERE f.path = 'scripts/analyze.py'"
            ).fetchall()
        finally:
            con.close()
        kinds = {r[0] for r in rows}
        self.assertGreaterEqual(len(rows), 10)
        self.assertTrue({"if", "for", "return", "assign"} <= kinds, f"got kinds={kinds}")

    def test_stale_scope_with_since_package(self):
        tmp2 = tempfile.mkdtemp(prefix="lantern_stale_test_")
        try:
            repo2 = _make_test_repo(tmp2)
            pkg1 = os.path.join(tmp2, "pkg1")
            prepare_run(repo2, pkg1, log=lambda _: None)
            kdir = os.path.join(tmp2, "k")
            mock = MockGenerateBackend()
            run_generation(pkg1, kdir, repo2, level=2, backend=mock, cache_dir=os.path.join(tmp2, "c"), log=lambda _: None)

            # Edit only scripts/analyze.py and commit, then prepare --since pkg1
            with open(os.path.join(repo2, "scripts", "analyze.py"), "a", encoding="utf-8") as f:
                f.write("\n# trailing comment change\n")
            subprocess.run(["git", "-C", repo2, "add", "scripts/analyze.py"], check=True)
            subprocess.run(["git", "-C", repo2, "commit", "-q", "-m", "touch analyze"], check=True)
            pkg2 = os.path.join(tmp2, "pkg2")
            prepare_run(repo2, pkg2, since=pkg1, log=lambda _: None)

            stale = select_scope(pkg2, kdir, only="stale")
            self.assertEqual(stale, ["scripts/analyze.py"])
            plan = plan_generation(pkg2, kdir, repo2, level=2, only="stale")
            # Structure did not change, so Level 1 is skipped automatically
            self.assertFalse(any(s["stage"].startswith("L1:") for s in plan["stages"]))
            self.assertEqual(plan["selected_files"], 1)
        finally:
            shutil.rmtree(tmp2, ignore_errors=True)

    def test_chunked_build_dir_and_viewer_smoke(self):
        kdir = os.path.join(self.tmp, "k_chunk")
        run_generation(self.pkg, kdir, self.repo, level=0, log=lambda _: None)
        kdb_path = os.path.join(self.tmp, "chunk.lantern.sqlite")
        kdb_mod.build_db(os.path.join(self.pkg, "index.sqlite"), kdir, kdb_path, log=lambda _: None)
        out_dir = os.path.join(self.tmp, "html_dir")
        rc = cli_main(["build", "--db", kdb_path, "--dir", out_dir])
        self.assertEqual(rc, 0)
        index_html = os.path.join(out_dir, "index.html")
        self.assertTrue(os.path.isfile(index_html))
        self.assertTrue(os.listdir(os.path.join(out_dir, "data")))
        # Verify chunked shell stubs preserve non-zero line counts when file text is moved to data/*.js
        with open(index_html, encoding="utf-8") as hf:
            html_txt = hf.read()
        self.assertIn('"lines":', html_txt)
        if shutil.which("node"):
            proc = subprocess.run(["node", os.path.join(HERE, "viewer_smoke.js"), index_html],
                                  text=True, capture_output=True)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            res = json.loads(proc.stdout)
            self.assertEqual(res["nerrors"], 0, res)
            self.assertEqual(res["empty"], [], res)

    def test_eval_mojofm_and_ari(self):
        ref = {"a": "g1", "b": "g1", "c": "g2", "d": "g2", "e": "g3", "f": "g3"}
        # Identical up to relabelling
        same = {"a": "x", "b": "x", "c": "y", "d": "y", "e": "z", "f": "z"}
        self.assertAlmostEqual(mojofm(same, ref), 100.0)
        self.assertAlmostEqual(adjusted_rand_index(same, ref), 1.0)
        # Moving one item drops scores below perfect but keeps them high
        moved = dict(same, f="y")
        self.assertGreater(mojofm(moved, ref), 50.0)
        self.assertLess(mojofm(moved, ref), 100.0)
        self.assertGreater(adjusted_rand_index(moved, ref), 0.3)
        self.assertLess(adjusted_rand_index(moved, ref), 1.0)
        sc = score_concepts([{"id": "x", "members": ["a", "b"]}, {"id": "y", "members": ["c", "d"]},
                             {"id": "z", "members": ["e", "f"]}], ref)
        self.assertEqual(sc["mojofm"], 100.0)
        self.assertEqual(sc["ari"], 1.0)

    def test_four_regime_evidence_settings_and_separate_summarizer(self):
        # Verify sublinear scaling parameters are user-tunable
        gs_default = resolve_generate_settings()
        self.assertEqual(sample_budget(100, gs_default), 60)   # 30 + 3*10
        self.assertEqual(sample_budget(10000, gs_default), 140)  # capped at 140
        gs_custom = resolve_generate_settings(overrides={"small_file_lines": 5, "sample_base_lines": 10,
                                                         "sample_sqrt_coeff": 1.0, "sample_max_lines": 20,
                                                         "sample_strata": 2})
        self.assertEqual(sample_budget(100, gs_custom), 20)

        # With small_file_lines=5, pipeline.cpp (100% documented) is 'documented'
        ev = extract_file_evidence(self.pkg, self.repo, gs=gs_custom)
        self.assertEqual(ev["src/pipeline.cpp"]["regime"], "documented")
        # With small_file_lines=2, an undocumented file enters 'opaque' with bounded sampled spans
        gs_opaque = dict(gs_custom, small_file_lines=2, doc_symbol_ratio=1.0, doc_comment_ratio=5.0)
        ev_op = extract_file_evidence(self.pkg, self.repo, gs=gs_opaque)
        opaque_files = [p for p, d in ev_op.items() if d["regime"] == "opaque"]
        self.assertTrue(opaque_files)
        self.assertTrue(ev_op[opaque_files[0]]["sampled_spans"])

        # Verify file atoms pair matching header+impl cleanly
        atoms = build_file_atoms(self.pkg)
        flat = [f for a in atoms for f in a["files"]]
        self.assertEqual(len(flat), len(set(flat)))
        self.assertEqual(len(flat), len(ev))

        # Verify separate summarizer_backend receives descriptor queries while main backend handles adjudicator
        kdir = os.path.join(self.tmp, "k_split_be")
        main_be = MockGenerateBackend()
        sum_be = MockGenerateBackend()
        sum_be.name = "local-summarizer"
        st = run_generation(self.pkg, kdir, self.repo, level=1, backend=main_be, summarizer_backend=sum_be,
                            cache_dir=os.path.join(self.tmp, "split_cache"),
                            settings_overrides=gs_custom, log=lambda _: None)
        self.assertEqual(st["findings"], [])
        self.assertEqual(st["check_errors"], 0, st.get("check_error_samples"))
        self.assertGreaterEqual(len(sum_be.calls), 1)
        self.assertGreaterEqual(len(main_be.calls), 4)

    def test_citation_normalization_project_order_and_glossary_filter(self):
        # 1. Citation normalization upgrades plain names and unwraps invalid citations
        kdir = os.path.join(self.tmp, "k_norm")
        run_generation(self.pkg, kdir, self.repo, level=0, log=lambda _: None)
        cfg = resolve_config(None, repo=self.repo)
        res = index_resolver(os.path.join(self.pkg, "index.sqlite"), cfg, self.repo, set(), K.load(kdir))
        txt = "Uses [[run_pipeline]], [[sample::run_pipeline]], and [[NotARealSymbol]]."
        fixed = _normalize_citations(txt, res, context_paths=["src/pipeline.cpp"])
        self.assertIn("[[sample::run_pipeline|run_pipeline]]", fixed)
        self.assertIn("[[sample::run_pipeline]]", fixed)
        self.assertNotIn("[[NotARealSymbol]]", fixed)
        self.assertIn("NotARealSymbol", fixed)

        # 2. Process docs and review-status acronyms are filtered out of glossary candidates
        self.assertTrue(_is_process_doc(".claude/agents/reviewer.md"))
        self.assertTrue(_is_process_doc("LOG.md"))
        self.assertTrue(_is_process_doc("PLAN.md"))
        self.assertFalse(_is_process_doc("README.md"))
        self.assertFalse(_is_process_doc("docs/architecture.md"))
        cands = extract_glossary_candidates(self.pkg, os.path.join(self.pkg, "index.sqlite"))
        terms_upper = {c["term"].upper() for c in cands}
        self.assertFalse(terms_upper & {"PASS", "FAIL", "ACCEPT", "CHANGES", "LOG", "PLAN", "SPEC"})

        # 3. project_goals runs after concept_tree and sees discovered subsystems
        kdir2 = os.path.join(self.tmp, "k_order")
        be = MockGenerateBackend()
        st = run_generation(self.pkg, kdir2, self.repo, level=1, backend=be,
                            cache_dir=os.path.join(self.tmp, "order_cache"), log=lambda _: None)
        self.assertEqual(st["check_errors"], 0, st.get("check_error_samples"))
        call_starts = [p for _, _, p in be.calls]
        conc_idx = next(i for i, p in enumerate(call_starts) if "Project core file atoms" in p)
        proj_idx = next(i for i, p in enumerate(call_starts) if p.startswith("Project name:"))
        self.assertGreater(proj_idx, conc_idx)

    def test_pass_a_comment_independence_context_scaling_and_side_gates(self):
        from lantern.generate.driver import _attach_test_concepts
        from lantern.generate.precompute import (
            compute_unit_graph_signals,
            is_commented_code,
            is_limitation_comment,
            is_signal_comment_line,
            select_by_mass_and_tokens,
            substantive_doc,
            trim_templates,
        )

        # 1. check.code_lines handles multi-line C /* ... */ opened before line a
        c_lines = [
            "/* block start",
            "   still inside comment",
            "   end of block */",
            "int x = 1;",
        ]
        self.assertEqual(check_mod.code_lines(c_lines, 2, 4, "a.cpp"), 1)
        self.assertEqual(check_mod.code_lines(c_lines, 2, 3, "a.cpp"), 0)

        # 2. Signal comment & substantive_doc filters
        self.assertFalse(is_signal_comment_line("// TODO: fix race condition", "a.cpp"))
        self.assertTrue(is_limitation_comment("// TODO: assumes single thread", "a.cpp"))
        self.assertFalse(is_signal_comment_line("// int x = foo(bar);", "a.cpp"))
        self.assertTrue(is_commented_code("// int x = foo(bar);", "a.cpp"))
        self.assertFalse(is_commented_code("// simple word", "a.cpp"))
        self.assertTrue(is_signal_comment_line("// Computes scaled residual across grid cells.", "a.cpp"))
        self.assertTrue(substantive_doc("Thread-safe LRU cache.", "Cache"))
        self.assertFalse(substantive_doc("@param x the x", "foo"))
        self.assertFalse(substantive_doc("Get foo value", "get_foo_value"))

        # 3. Balanced-bracket template trimmer handles nested <...> and << shift operators
        sig = "Solver<Grid<double, 3>, Policy<A, B, C>, 1 << 4>::step()"
        trimmed = trim_templates(sig, max_len=24)
        self.assertIn("<...>", trimmed)
        self.assertTrue(trimmed.endswith("::step()"))

        # 4. Idempotent llm_context_tokens scaling (no double-scaling)
        gs1 = resolve_generate_settings(overrides={"llm_context_tokens": 8192})
        self.assertLessEqual(gs1["llm_max_tokens"], 2048)
        self.assertLessEqual(gs1["skeleton_max_tokens"], 8192)
        self.assertGreaterEqual(gs1["reduce_max_cards"], 12)
        gs2 = resolve_generate_settings(overrides={"llm_context_tokens": 8192})
        self.assertEqual(gs1, gs2)

        # 5. Hybrid documented regime includes code verification slice and Python docstrings
        gs_doc = resolve_generate_settings(overrides={"small_file_lines": 2, "doc_verify_lines": 12})
        ev = extract_file_evidence(self.pkg, self.repo, gs=gs_doc)
        self.assertEqual(ev["scripts/analyze.py"]["regime"], "documented")
        self.assertIn("Analyze outputs", ev["scripts/analyze.py"]["evidence_text"])
        self.assertIn("Code verification slice:", ev["scripts/analyze.py"]["evidence_text"])

        # 6. Positive sublinear graph signals
        sig_res = compute_unit_graph_signals(
            self.pkg,
            {p: p for p in ev},
            [p for p, d in ev.items() if d["class"] == "code"],
        )
        for u, items in sig_res["out_edges"].items():
            for _, sc, _ in items:
                self.assertGreater(sc, 0.0)
        sel = select_by_mass_and_tokens([("a", 5.0, 10), ("b", 0.5, 1), ("c", 0.4, 1)], lambda x: x[0], edge_mass=0.70, min_k=2, max_tokens=50)
        self.assertEqual(len(sel), 2)

        # 7. _attach_test_concepts enforces <=9 children, <=40 files/leaf, side=True, no '/' in plain
        base_tree = {"concepts": [
            {"id": "system", "title": "Prog", "parent": None, "order": 0, "kind": "program", "plain": "Root.", "members": ["a.cpp"]},
        ], "flows": []}
        many_tests = [{"atom_id": i, "files": [f"tests/dir{i % 15}/t{i}.cpp"]} for i in range(120)]
        attached = _attach_test_concepts(base_tree, many_tests, max_files=40)
        by_parent = {}
        for c in attached["concepts"]:
            by_parent.setdefault(c.get("parent"), []).append(c)
            self.assertNotIn("/", c["plain"])
            if c.get("members"):
                self.assertLessEqual(len(c["members"]), 40)
        for pid, kids in by_parent.items():
            if pid is not None:
                self.assertLessEqual(len(kids), 9)
        # Root moved its direct members into a leaf child
        root_c = next(c for c in attached["concepts"] if c["parent"] is None)
        self.assertEqual(root_c["members"], [])

    def test_pass_b_top_down_reduce_coarsening_and_context_scaling(self):
        from lantern.generate.driver import (
            _coarsen_cards_for_skeleton,
            _louvain_groups,
            _normalize_concept_tree,
            _partition_atoms_sub_louvain,
            _partition_cards_deterministic,
        )

        # 0. _louvain_groups handles both int atom IDs and str card IDs cleanly
        g_int = _louvain_groups([1, 2, 3, 4], {(1, 2): 5.0, (3, 4): 5.0})
        self.assertEqual(sorted(g_int), [[1, 2], [3, 4]])
        parts_a = _partition_atoms_sub_louvain(
            [{"atom_id": i} for i in range(1, 7)],
            {(1, 2): 5.0, (2, 3): 5.0, (4, 5): 5.0, (5, 6): 5.0},
            max_files=3,
            atom_map={i: [f"f{i}.cpp"] for i in range(1, 7)},
        )
        self.assertEqual(len(parts_a), 2)

        # 1. Pass 1 coarsening stays strictly within skeleton_max_tokens even on 120 cards
        many_cards = [
            {
                "id": f"c{i:03d}",
                "title": f"Component {i} processor",
                "role": f"Processes stage {i} inputs and produces validated output buffers for downstream consumers.",
                "file_count": 3,
                "band": i % 5,
                "build_targets": [f"target_{i % 3}"],
                "crossing_types": [f"State{i}", "CommonBuf"],
                "atom_ids": [i],
            }
            for i in range(120)
        ]
        sym_w = {(f"c{i:03d}", f"c{i + 1:03d}"): 5.0 for i in range(119)}
        lines = _coarsen_cards_for_skeleton(many_cards, sym_w, max_tokens=600)
        self.assertLessEqual(sum(len(ln) for ln in lines) // 4, 650)
        self.assertGreaterEqual(len(lines), 2)

        # 2. Normalizer collapses single-child wrappers and promotes single-child root when n_side==0
        raw_tree = [
            {"id": "system", "title": "Sys", "parent": None, "order": 0, "kind": "program", "plain": "Root system.", "members": []},
            {"id": "only", "title": "Only", "parent": "system", "order": 0, "kind": None, "plain": "Single root child.", "members": []},
            {"id": "sub1", "title": "Sub 1", "parent": "only", "order": 0, "kind": None, "plain": "Sub wrapper.", "members": []},
            {"id": "leaf1", "title": "Leaf 1", "parent": "sub1", "order": 0, "kind": None, "plain": "Leaf one.", "members": ["a.cpp"]},
            {"id": "sub2", "title": "Sub 2", "parent": "only", "order": 1, "kind": None, "plain": "Leaf two.", "members": ["b.cpp"]},
        ]
        norm = _normalize_concept_tree(raw_tree, n_side=0, max_files=40)
        ids = {c["id"] for c in norm}
        self.assertNotIn("only", ids)
        self.assertNotIn("leaf1", ids)
        by_id = {c["id"]: c for c in norm}
        self.assertEqual(by_id["sub1"]["parent"], "system")
        self.assertEqual(by_id["sub1"]["members"], ["a.cpp"])
        self.assertEqual(by_id["sub2"]["parent"], "system")

        # 3. End-to-end map-reduce top-down reduce with 8k context auto-scaling on real sample repo
        kdir = os.path.join(self.tmp, "k_pass_b_8k")
        be = MockGenerateBackend()
        st = run_generation(
            self.pkg, kdir, self.repo, level=1, backend=be,
            map_reduce_threshold=1,
            settings_overrides={"llm_context_tokens": 8192},
            cache_dir=os.path.join(self.tmp, "pass_b_8k_cache"),
            log=lambda _: None,
        )
        self.assertTrue(st["map_reduce"])
        self.assertEqual(st["findings"], [])
        self.assertEqual(st["check_errors"], 0, st.get("check_error_samples"))

    def test_pass_b_large_2000_file_repo_gates_1_to_5(self):
        """Stress test: >2,000 indexed files and >9 test folders pass prepare/checks.py Gates 1-5."""
        import sqlite3
        from lantern.generate.driver import (
            _attach_generated_concepts,
            _attach_test_concepts,
            _run_grounded_flows,
            _run_top_down_reduce,
        )
        from lantern.generate.llm import ResponseCache
        from lantern.prepare import checks as pkg_checks

        big_tmp = os.path.join(self.tmp, "big_repo_stress")
        pkg = os.path.join(big_tmp, "pkg")
        kdir = os.path.join(big_tmp, "knowledge")
        os.makedirs(os.path.join(pkg, "skeleton"), exist_ok=True)
        os.makedirs(os.path.join(pkg, "evidence"), exist_ok=True)
        os.makedirs(os.path.join(pkg, "tests"), exist_ok=True)
        os.makedirs(kdir, exist_ok=True)

        # Build 2,100 core files (140 modules x 15 files) + 380 test files (14 folders) + 60 generated files (3 folders) = 2,540 files
        inv_rows = []
        core_atoms = []
        core_atom_map = {}
        cards = []
        file_ids = {}
        next_fid = 1
        next_aid = 1

        # 140 core cards of 15 files each (2,100 core files across 5 domains x 28 cards)
        for cidx in range(140):
            dom = cidx // 28
            c_aids = []
            for fidx in range(15):
                p = f"src/dom{dom}/mod{cidx:03d}/f{fidx:02d}.cpp"
                file_ids[p] = next_fid
                next_fid += 1
                inv_rows.append({"path": p, "language": "cpp", "lines": 50, "class": "code", "sha256": "0" * 64})
                core_atoms.append({"atom_id": next_aid, "files": [p], "class": "code"})
                core_atom_map[next_aid] = [p]
                c_aids.append(next_aid)
                next_aid += 1
            cards.append({
                "id": f"card-{cidx:03d}",
                "title": f"Domain {dom} module {cidx}",
                "role": f"Implements domain {dom} numerical routine {cidx} with bounded state updates.",
                "atom_ids": c_aids,
                "file_count": 15,
                "band": dom,
                "build_targets": [f"lib_dom{dom}"],
                "crossing_types": [f"Dom{dom}State"],
            })

        # 380 test files across 14 test folders (> 9 folders, > 360 files -> triggers 2-level side bucketing!)
        test_atoms = []
        for tidx in range(380):
            fld = tidx % 14
            p = f"tests/suite_{fld:02d}/test_{tidx:03d}.cpp"
            file_ids[p] = next_fid
            next_fid += 1
            inv_rows.append({"path": p, "language": "cpp", "lines": 30, "class": "test", "sha256": "0" * 64})
            test_atoms.append({"atom_id": next_aid, "files": [p], "class": "test"})
            next_aid += 1

        # 60 generated files across 3 folders
        gen_atoms = []
        for gidx in range(60):
            fld = gidx % 3
            p = f"gen/proto_{fld}/msg_{gidx:02d}.cpp"
            file_ids[p] = next_fid
            next_fid += 1
            inv_rows.append({"path": p, "language": "cpp", "lines": 25, "class": "generated", "sha256": "0" * 64})
            gen_atoms.append({"atom_id": next_aid, "files": [p], "class": "generated"})
            next_aid += 1

        self.assertGreater(len(inv_rows), 2000)

        # Write minimal prepare package files + SQLite index with strong intra-card & structured cross-module edges
        with open(os.path.join(pkg, "MANIFEST.json"), "w", encoding="utf-8") as f:
            json.dump({"format": "lantern-prepare/1", "repo": {"commit": "abc123"}}, f)
        with open(os.path.join(pkg, "skeleton", "inventory.json"), "w", encoding="utf-8") as f:
            json.dump(inv_rows, f)
        with open(os.path.join(pkg, "skeleton", "declarations.jsonl"), "w", encoding="utf-8") as f:
            f.write("")
        with open(os.path.join(pkg, "evidence", "centrality_files.json"), "w", encoding="utf-8") as f:
            json.dump([{"path": r["path"], "rank": i + 1} for i, r in enumerate(inv_rows)], f)
        with open(os.path.join(pkg, "evidence", "hubs.json"), "w", encoding="utf-8") as f:
            json.dump({"hubs": []}, f)
        with open(os.path.join(pkg, "tests", "cases.jsonl"), "w", encoding="utf-8") as f:
            f.write("")

        schema_path = os.path.join(os.path.dirname(HERE), "lantern", "schema.sql")
        conn = sqlite3.connect(os.path.join(pkg, "index.sqlite"))
        try:
            with open(schema_path, encoding="utf-8") as sf_sql:
                conn.executescript(sf_sql.read())
            conn.execute("INSERT INTO projects(id, name, root) VALUES (1, 'big', '/tmp/big')")
            conn.execute(
                "INSERT INTO commits(id, project_id, hash, dirty, indexed_at, indexer) "
                "VALUES (1, 1, 'abc123', 0, '2026-01-01T00:00:00Z', 'synthetic')"
            )
            conn.executemany(
                "INSERT INTO files(id, commit_id, path, language, sha256, line_count, text) "
                "VALUES (?, 1, ?, 'cpp', '0', 40, '')",
                [(fid, p) for p, fid in file_ids.items()],
            )
            # One defined symbol per file (sid == fid)
            conn.executemany(
                "INSERT INTO symbols(id, commit_id, key, file_id, name, qualified_name, kind, is_defined, start_line, end_line) "
                "VALUES (?, 1, ?, ?, ?, ?, 'function', 1, 1, 10)",
                [(fid, f"k{fid}", fid, f"fn_{fid}", f"fn_{fid}") for fid in file_ids.values()],
            )
            rel_rows = []
            # Dense intra-card calls (ensures low conductance < 0.5 for every core leaf!)
            for cidx in range(140):
                dom = cidx // 28
                c_paths = [f"src/dom{dom}/mod{cidx:03d}/f{fidx:02d}.cpp" for fidx in range(15)]
                for i in range(15):
                    sf = file_ids[c_paths[i]]
                    for step in (1, 2, 3):
                        df = file_ids[c_paths[(i + step) % 15]]
                        rel_rows.append((1, "calls", sf, df, None, None, sf))
                # Light inter-card edge to next card in same domain + occasional cross-domain edge
                if cidx + 1 < 140:
                    sf = file_ids[c_paths[0]]
                    nxt_dom = (cidx + 1) // 28
                    df = file_ids[f"src/dom{nxt_dom}/mod{cidx + 1:03d}/f00.cpp"]
                    rel_rows.append((1, "calls", sf, df, None, None, sf))
            # Test -> core calls and inter-test helper includes
            for tidx in range(0, 380, 5):
                tp = f"tests/suite_{tidx % 14:02d}/test_{tidx:03d}.cpp"
                sf = file_ids[tp]
                cidx = tidx % 140
                dom = cidx // 28
                df = file_ids[f"src/dom{dom}/mod{cidx:03d}/f00.cpp"]
                rel_rows.append((1, "calls", sf, df, None, None, sf))
                tp2 = f"tests/suite_{(tidx + 1) % 14:02d}/test_{(tidx + 1) % 380:03d}.cpp"
                rel_rows.append((1, "includes", None, None, sf, file_ids[tp2], sf))
            # Core -> generated includes
            for gidx in range(0, 60, 3):
                gp = f"gen/proto_{gidx % 3}/msg_{gidx:02d}.cpp"
                sf = file_ids[f"src/dom0/mod{gidx % 28:03d}/f00.cpp"]
                rel_rows.append((1, "includes", None, None, sf, file_ids[gp], sf))
            conn.executemany(
                "INSERT INTO relationships(commit_id, kind, src_symbol_id, dst_symbol_id, src_file_id, dst_file_id, site_file_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                rel_rows,
            )
            conn.commit()
        finally:
            conn.close()

        # Build card sym_weights matching intra-domain structure
        card_sym_w = {}
        for cidx in range(139):
            w = 5.0 if (cidx // 28) == ((cidx + 1) // 28) else 0.5
            card_sym_w[(f"card-{cidx:03d}", f"card-{cidx + 1:03d}")] = w

        # Use a domain-aware mock backend for Pass 1-4 so cards stay grouped by domain (low conductance!)
        class DomainMockBackend(MockGenerateBackend):
            def call(self, system, prompt, schema, tier="fast", model=None):
                req = set(schema.get("required") or [])
                usage = {"model": "mock-big", "input_tokens": 200, "output_tokens": 100}
                if req == {"areas"}:
                    payload = self._extract_json_block(prompt)
                    parent = (payload.get("parent_area") or {}).get("id") or "root"
                    if parent == "root":
                        return {
                            "areas": [
                                {"id": f"dom-{d}", "title": f"Domain {d} subsystem",
                                 "plain": f"Implements domain {d} algorithms and numeric routines.",
                                 "includes": f"Domain {d} modules.", "excludes": "Other domains."}
                                for d in range(5)
                            ]
                        }, usage
                    return {
                        "areas": [
                            {"id": f"{parent}-sub-{i}", "title": f"Sub-area {i} of {parent}",
                             "plain": f"Groups tightly coupled modules for sub-stage {i}.",
                             "includes": f"Part {i} cards.", "excludes": "Other parts."}
                            for i in range(4)
                        ]
                    }, usage
                if req == {"assignments"}:
                    payload = self._extract_json_block(prompt)
                    areas = [a["id"] for a in payload["areas"]]
                    out = []
                    for c in payload["cards"]:
                        cnum = int(c["id"].split("-")[1])
                        if "-sub-" not in areas[0]:
                            aid = f"dom-{cnum // 28}"
                        else:
                            aid = areas[(cnum % 28) // 7 % len(areas)]
                        out.append({"card_id": c["id"], "area_id": aid})
                    return {"assignments": out}, usage
                if req == {"leaves"}:
                    payload = self._extract_json_block(prompt)
                    area_id = payload["area"]["id"]
                    cards_in = payload["cards"]
                    # Group 2 cards per leaf (30 files <= 40!)
                    leaves = []
                    for i in range(0, len(cards_in), 2):
                        grp = cards_in[i:i + 2]
                        leaves.append({
                            "id": f"{area_id}-lf-{i // 2 + 1}",
                            "title": f"Module pair {i // 2 + 1}",
                            "order": i // 2,
                            "plain": f"Implements coupled routines across {len(grp)} domain modules.",
                            "card_ids": [c["id"] for c in grp],
                        })
                    return {"leaves": leaves}, usage
                return super().call(system, prompt, schema, tier=tier, model=model)

        be = DomainMockBackend()
        cache = ResponseCache(None)
        gs = resolve_generate_settings()
        stats = {"llm_calls": 0, "cache_hits": 0, "repairs": 0, "input_tokens": 0, "output_tokens": 0, "findings": []}

        def run_batch(queries, validator_fn, use_backend=None, normalizer_fn=None, missing_context_fn_factory=None):
            from lantern.generate.driver import _execute_query
            out = []
            for q in queries:
                res, u, errs = _execute_query(q, use_backend or be, cache, validator_fn(q), stats, log=None)
                out.append((q, res, u, errs))
            return out

        res_c, _ = _run_top_down_reduce(
            cards, {"sym_weights": card_sym_w}, core_atom_map,
            {"entry_points": [], "doc_headings": []},
            {"title": "Big System", "plain": "Large synthetic codebase for Gate 1 to 5 verification."},
            n_side=2, gs=gs, backend=be, summarizer_backend=be,
            cache=cache, stats=stats, log=None, run_batch_queries=run_batch,
        )
        res_c = _attach_test_concepts(res_c, test_atoms, max_files=int(gs["leaf_max_files"]))
        res_c = _attach_generated_concepts(res_c, gen_atoms, max_files=int(gs["leaf_max_files"]))
        res_c["flows"] = _run_grounded_flows(
            pkg, res_c["concepts"], [], {"title": "Big System"}, gs,
            be, cache, stats, log=None, run_batch_queries=run_batch, run_llm=True,
        )
        self.assertEqual(stats["findings"], [])

        # Write concepts.json and run real lantern/prepare/checks.py Gates 1-5!
        prov = K.provenance("mock-big", "test", "1", "2026-01-01")
        K.write_dir({
            "concepts.json": {
                "concepts": [dict(c, provenance=dict(prov)) for c in res_c["concepts"]],
                "flows": [dict(fl, provenance=dict(prov)) for fl in res_c["flows"]],
            }
        }, kdir)
        chk = pkg_checks.concepts(pkg, kdir)
        for gname, gdata in chk["gates"].items():
            self.assertTrue(gdata["pass"], f"Gate {gname} failed: {gdata['misses'][:5]}")
        self.assertTrue(chk["pass"])
        self.assertLessEqual(chk["gates"]["2 size"]["numbers"]["max_depth"], 4)
        self.assertLessEqual(chk["gates"]["2 size"]["numbers"]["max_children"], 9)
        self.assertLessEqual(chk["gates"]["2 size"]["numbers"]["max_files_per_group"], 40)

    def test_incremental_update_reanchors_prunes_places_and_preserves(self):
        """generate --update skips L1, prunes deleted files, places new files, and calls LLM only on stale files."""
        import shutil
        from lantern.index import run_index
        from lantern.prepare import prepare

        utmp = os.path.join(self.tmp, "inc_update")
        repo = os.path.join(utmp, "repo")
        os.makedirs(os.path.join(repo, "src"), exist_ok=True)
        with open(os.path.join(repo, "lantern.toml"), "w", encoding="utf-8") as f:
            f.write('[project]\nname = "incdemo"\n[index]\nlanguages = ["python"]\n')
        with open(os.path.join(repo, "src", "alpha.py"), "w", encoding="utf-8") as f:
            f.write("def alpha_fn(x):\n    return x + 1\n")
        with open(os.path.join(repo, "src", "beta.py"), "w", encoding="utf-8") as f:
            f.write("from src.alpha import alpha_fn\n\ndef beta_fn(x):\n    return alpha_fn(x) * 2\n")
        with open(os.path.join(repo, "src", "obsolete.py"), "w", encoding="utf-8") as f:
            f.write("def old_fn():\n    return 0\n")

        idx1 = os.path.join(utmp, "idx1.sqlite")
        pkg1 = os.path.join(utmp, "pkg1")
        kdir = os.path.join(utmp, "knowledge")
        run_index(repo, db_path=idx1, log=lambda _: None)
        prepare(repo, pkg1, index=idx1, log=lambda _: None)

        be1 = MockGenerateBackend()
        st1 = run_generation(
            pkg1, kdir, repo, level=3, backend=be1,
            cache_dir=os.path.join(utmp, "cache"), log=lambda _: None,
        )
        self.assertEqual(st1["check_errors"], 0, st1.get("check_error_samples"))

        # Mutate repo: modify alpha.py, add gamma.py (importing beta), delete obsolete.py; leave beta.py untouched
        with open(os.path.join(repo, "src", "alpha.py"), "w", encoding="utf-8") as f:
            f.write("def alpha_fn(x):\n    return x + 42\n")
        with open(os.path.join(repo, "src", "gamma.py"), "w", encoding="utf-8") as f:
            f.write("from src.beta import beta_fn\n\ndef gamma_fn(x):\n    return beta_fn(x) - 1\n")
        os.remove(os.path.join(repo, "src", "obsolete.py"))

        idx2 = os.path.join(utmp, "idx2.sqlite")
        pkg2 = os.path.join(utmp, "pkg2")
        run_index(repo, db_path=idx2, log=lambda _: None)
        prepare(repo, pkg2, index=idx2, log=lambda _: None)

        be2 = MockGenerateBackend()
        st2 = run_generation(
            pkg2, kdir, repo, level=3, backend=be2, update=True,
            cache_dir=os.path.join(utmp, "cache2"), log=lambda _: None,
        )
        self.assertEqual(st2["check_errors"], 0, st2.get("check_error_samples"))
        upd = st2["update"]
        self.assertIsNotNone(upd)
        self.assertIn("src/obsolete.py", upd["pruned_files"])
        self.assertIn("src/gamma.py", upd["placed_files"])
        self.assertIn("src/alpha.py", upd["stale_files"])
        self.assertIn("src/gamma.py", upd["stale_files"])
        self.assertNotIn("src/beta.py", upd["stale_files"])
        self.assertEqual(upd["preserved_files"], 1)
        # L1 did not re-run (only L3 batches for the 2 stale/new files, far fewer calls than full run)
        self.assertLess(st2["llm_calls"], st1["llm_calls"])
        self.assertLessEqual(st2["llm_calls"], 2)
        self.assertFalse(os.path.exists(os.path.join(kdir, "files", "src", "obsolete.py.json")))
        self.assertTrue(os.path.exists(os.path.join(kdir, "files", "src", "gamma.py.json")))

        # Depth upgrade via --update: L2 -> L3 --update must detect missing symbol notes and generate them without L1
        kdir2 = os.path.join(utmp, "knowledge_upgrade")
        st_l2 = run_generation(pkg2, kdir2, repo, level=2, backend=MockGenerateBackend(),
                               cache_dir=os.path.join(utmp, "cache_u1"), log=lambda _: None)
        self.assertEqual(st_l2["check_errors"], 0)
        st_l3 = run_generation(pkg2, kdir2, repo, level=3, backend=MockGenerateBackend(), update=True,
                               cache_dir=os.path.join(utmp, "cache_u2"), log=lambda _: None)
        self.assertEqual(st_l3["check_errors"], 0, st_l3.get("check_error_samples"))
        self.assertGreater(len(st_l3["update"]["stale_files"]), 0)
        self.assertGreater(st_l3["llm_calls"], 0)


if __name__ == "__main__":
    unittest.main()
