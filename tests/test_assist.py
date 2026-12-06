"""Unit tests for Lantern Assist context packing, harnesses, HTTP/SSE bridge, bundling, and CLI.

Run from the repository root:
    python3 -W ignore -m unittest tests/test_assist.py
"""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any

from lantern import knowledge as K
from lantern.assist.context import MAX_CODE_LINES, ContextBuilder
from lantern.assist.harnesses import ACPHarness, BaseHarness, extract_actions
from lantern.assist.server import (
    AssistHTTPServer,
    _AssistHandler,
    _AssistState,
    _generate_pair_code,
    create_server,
)
from lantern.build import build
from lantern.index import run_index
from lantern.kdb import build_db

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
SCHEMA_SQL = (REPO_ROOT / "lantern" / "schema.sql").read_text(encoding="utf-8")
KNOWLEDGE_SCHEMA_SQL = (REPO_ROOT / "lantern" / "knowledge_schema.sql").read_text(encoding="utf-8")
NODE = shutil.which("node")


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _create_sample_db(db_path: str, repo_root: str) -> dict[str, Any]:
    """Build a synthetic SQLite knowledge DB with real Lantern schemas."""
    conn = sqlite3.connect(db_path)
    conn.executescript(SCHEMA_SQL)
    conn.execute("ALTER TABLE facts RENAME TO plugin_facts")
    conn.executescript(KNOWLEDGE_SCHEMA_SQL)

    conn.execute(
        "INSERT INTO projects(id, name, root, config) VALUES(1, 'Sample Engine', ?, '{}')",
        (repo_root,),
    )
    conn.execute(
        "INSERT INTO commits(id, project_id, hash, dirty, branch, indexed_at, indexer) "
        "VALUES(1, 1, 'abc1234', 0, 'main', '2026-01-01T00:00:00Z', 'python-test')"
    )
    conn.execute("INSERT INTO knowledge_meta(key, value) VALUES('commit_id', '1')")

    app_text = (
        '"""HTTP entrypoints."""\n'
        "from src.core import compute\n"
        "\n"
        "def handle(req):\n"
        '    """Handle an incoming request."""\n'
        "    return compute(req.value)"
    )
    core_text = (
        '"""Core computation module."""\n'
        "from src.util import helper\n"
        "\n"
        "def compute(x):\n"
        '    """Compute normalized energy."""\n'
        "    # [IM eq:energy]\n"
        "    scaled = helper(x)\n"
        "    return scaled * scaled\n"
        "\n"
        "def summarize(vals):\n"
        "    return sum(vals)"
    )
    util_lines = [
        "\"\"\"Low-level numeric helpers.\"\"\"",
        "def helper(v):",
        "    \"\"\"Normalize value v.\"\"\"",
        "    return v * 0.5",
    ]
    for i in range(5, 181):
        util_lines.append(f"CONST_{i} = {i}")
    util_text = "\n".join(util_lines)

    files_data = [
        (1, "src/app.py", "python", app_text),
        (2, "src/core.py", "python", core_text),
        (3, "src/util.py", "python", util_text),
    ]
    for fid, fpath, lang, ftext in files_data:
        conn.execute(
            "INSERT INTO files(id, commit_id, path, language, sha256, modified, line_count, text) "
            "VALUES(?, 1, ?, ?, ?, 0, ?, ?)",
            (fid, fpath, lang, _sha256(ftext), len(ftext.split("\n")), ftext),
        )

    symbols_data = [
        (10, "sym:handle", "handle", "app.handle", "def handle(req)", "function", 1, 4, 6, "Handle request."),
        (20, "sym:compute", "compute", "core.compute", "def compute(x)", "function", 2, 4, 8, "Compute energy."),
        (21, "sym:summarize", "summarize", "core.summarize", "def summarize(vals)", "function", 2, 10, 11, ""),
        (30, "sym:helper", "helper", "util.helper", "def helper(v)", "function", 3, 2, 4, "Normalize value."),
    ]
    for sid, key, name, qname, sig, kind, fid, sl, el, doc in symbols_data:
        conn.execute(
            "INSERT INTO symbols(id, commit_id, key, name, qualified_name, display_name, kind, "
            "file_id, start_line, end_line, is_defined, signature, documentation) "
            "VALUES(?, 1, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)",
            (sid, key, name, qname, sig, kind, fid, sl, el, sig, doc),
        )

    # Relationships:
    # app.handle -> core.compute (downward: api -> engine)
    # core.compute -> util.helper (downward: engine -> base)
    # util.helper -> app.handle (upward layer break: base -> api)
    rels = [
        ("calls", 10, 20, 1, 2, 1, 6),
        ("calls", 20, 30, 2, 3, 2, 7),
        ("uses", 30, 10, 3, 1, 3, 4),
    ]
    for kind, s_sym, d_sym, s_file, d_file, site_f, site_l in rels:
        conn.execute(
            "INSERT INTO relationships(commit_id, kind, src_symbol_id, dst_symbol_id, "
            "src_file_id, dst_file_id, site_file_id, site_line) "
            "VALUES(1, ?, ?, ?, ?, ?, ?, ?)",
            (kind, s_sym, d_sym, s_file, d_file, site_f, site_l),
        )

    # Project note
    conn.execute(
        "INSERT INTO project_note(target, title, plain, item) VALUES('top', 'Sample Engine', ?, '{}')",
        ("Sample Engine processes requests through a layered computation pipeline. It isolates low-level helpers.",),
    )

    # Concepts & flows
    concepts = [
        ("concept:frontend", "frontend", 0, None, "Frontend", "Handles external requests.", 0.0),
        ("concept:compute", "compute", 1, None, "Compute", "Runs the core energy calculation.", 1.0),
        ("concept:compute.inner", "compute.inner", 2, "compute", "Inner Kernel", "Inner step of compute.", 1.5),
        ("concept:support", "support", 3, None, "Support", "Shared numeric utilities.", 2.0),
    ]
    for target, cid, seq, parent, title, plain, sorder in concepts:
        conn.execute(
            "INSERT INTO concepts(target, id, seq, parent, title, plain, sort_order, item) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, '{}')",
            (target, cid, seq, parent, title, plain, sorder),
        )
    conn.execute("INSERT INTO concept_members(concept_id, path, seq) VALUES('frontend', 'src/app.py', 0)")
    conn.execute("INSERT INTO concept_members(concept_id, path, seq) VALUES('compute', 'src/core.py', 0)")
    conn.execute("INSERT INTO concept_members(concept_id, path, seq) VALUES('support', 'src/util.py', 0)")
    conn.execute(
        "INSERT INTO flows(target, seq, src, dst, label, item) "
        "VALUES('flow:frontend>compute', 0, 'frontend', 'compute', 'parsed request values', '{}')"
    )

    # Layers
    layers = [
        ("layer:api", "api", 0, "API Layer", "Public request handlers.", 0.0, 0),
        ("layer:engine", "engine", 1, "Engine Layer", "Core calculation routines.", 1.0, 0),
        ("layer:base", "base", 2, "Base Layer", "Low-level numeric primitives.", 2.0, 0),
        ("layer:tooling", "tooling", 3, "Tooling", "Auxiliary scripts.", 3.0, 1),
    ]
    for target, lid, seq, title, plain, sorder, side in layers:
        conn.execute(
            "INSERT INTO layers(target, id, seq, title, plain, sort_order, side, item) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, '{}')",
            (target, lid, seq, title, plain, sorder, side),
        )
    conn.execute("INSERT INTO layer_members(layer_id, path, seq) VALUES('api', 'src/app.py', 0)")
    conn.execute("INSERT INTO layer_members(layer_id, path, seq) VALUES('engine', 'src/core.py', 0)")
    conn.execute("INSERT INTO layer_members(layer_id, path, seq) VALUES('base', 'src/util.py', 0)")

    # File notes & symbol notes
    conn.execute(
        "INSERT INTO file_notes(target, path, plain, item) VALUES('file:src/app.py', 'src/app.py', ?, '{}')",
        ("Receives requests and forwards them to compute.",),
    )
    conn.execute(
        "INSERT INTO file_notes(target, path, plain, item) VALUES('file:src/core.py', 'src/core.py', ?, '{}')",
        ("Implements the squared energy model.",),
    )
    conn.execute(
        "INSERT INTO file_notes(target, path, plain, item) VALUES('file:src/util.py', 'src/util.py', ?, '{}')",
        ("Provides scaling helper and numeric constants.",),
    )
    conn.execute(
        "INSERT INTO symbol_notes(target, key, qualified_name, path, symbol_id, plain, math, item) "
        "VALUES('symbol:core.compute@src/core.py', 'core.compute', 'core.compute', 'src/core.py', 20, ?, ?, '{}')",
        ("Computes normalized quadratic energy from input x.", json.dumps(["energy"])),
    )

    # Math tables
    conn.execute(
        "INSERT INTO math_labels(label, kind, env, body, title, section, tex_file) "
        "VALUES('energy', 'equation', 'equation', 'E = (0.5 x)^2', 'Energy Equation', 'Model', 'notes/model.tex')"
    )
    conn.execute(
        "INSERT INTO math_aux(label, number, page, dest) VALUES('energy', '2.1', '4', 'equation.2.1')"
    )
    conn.execute(
        "INSERT INTO math_anchors(seq, label, symbols, path, note) "
        "VALUES(0, 'energy', ?, 'src/core.py', 'Implemented in core.compute')",
        (json.dumps(["core.compute"]),),
    )
    conn.execute("INSERT INTO im_tags(label, path, line) VALUES('energy', 'src/core.py', 6)")
    conn.execute(
        "INSERT INTO symbol_math(path, sec_path, label, identifier, short, code, role, math, "
        "symbol_cell, paired, meaning, found, tex_file, seq) "
        "VALUES('src/core.py', 'src/core.py', 'energy', 'scaled', 'scaled', 'scaled', 'primary', "
        "'0.5 x', '$0.5 x$', 1, 'normalized amplitude', 'exact', 'notes/model.tex', 0)"
    )

    # FTS5 search index
    search_rows = [
        ("symbol:core.compute@src/core.py", "symbol", "core.compute", "Computes normalized quadratic energy"),
        ("file:src/core.py", "file", "src/core.py", "Implements the squared energy model"),
        ("concept:compute", "concept", "Compute", "Runs the core energy calculation"),
        ("file:src/util.py", "file", "src/util.py", "Provides scaling helper and constants"),
    ]
    conn.executemany(
        "INSERT INTO search(target, kind, title, body) VALUES(?, ?, ?, ?)",
        search_rows,
    )

    conn.commit()
    conn.close()
    return {
        "handle_id": 10,
        "compute_id": 20,
        "helper_id": 30,
    }


def _create_sample_knowledge_dir(kdir: str) -> None:
    """Create a valid minimal knowledge directory for save-note tests."""
    os.makedirs(os.path.join(kdir, "files", "src"), exist_ok=True)
    prov = K.provenance(model="seed", prompt="seed", version="1", date="2026-01-01", inputs={})
    (Path(kdir) / "project.json").write_text(
        K.dumps({"format": K.FORMAT, "project": {"title": "Sample Engine", "plain": "Old summary.", K.PROV: prov}, "settings": {}}),
        encoding="utf-8",
    )
    (Path(kdir) / "concepts.json").write_text(
        K.dumps({"concepts": [{"id": "compute", "title": "Compute", "plain": "Old concept note.", K.PROV: prov}], "flows": []}),
        encoding="utf-8",
    )
    (Path(kdir) / "layers.json").write_text(
        K.dumps({"layers": [{"id": "engine", "title": "Engine", "plain": "Old layer note.", K.PROV: prov}]}),
        encoding="utf-8",
    )
    (Path(kdir) / "files" / "src" / "core.py.json").write_text(
        K.dumps({"path": "src/core.py", "note": {"plain": "Old file note.", K.PROV: prov}, "symbols": {}, "regions": []}),
        encoding="utf-8",
    )


# ----------------------------------------------------------------------
# 1. ContextBuilder tests


class TestContextBuilder(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.mkdtemp(prefix="lantern-assist-ctx-")
        cls.db_path = os.path.join(cls.tmp, "lantern.sqlite")
        cls.ids = _create_sample_db(cls.db_path, cls.tmp)
        cls.ctx = ContextBuilder(cls.db_path, repo=cls.tmp)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.ctx.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_tier0_and_tier1_focus_modes_within_budget(self) -> None:
        budget = 1400

        # 1. Code selection focus
        pack_sel = self.ctx.build_context(
            state={
                "intent": "explain",
                "selection": {"path": "src/core.py", "start_line": 4, "end_line": 8},
            },
            budget_tokens=budget,
        )
        self.assertIn("Project: Sample Engine", pack_sel["context_text"])
        self.assertIn("Active symbol: core.compute", pack_sel["context_text"])
        self.assertIn("Source:", pack_sel["context_text"])
        self.assertIn("def compute(x):", pack_sel["context_text"])
        self.assertIn("concept: compute", pack_sel["context_text"])
        self.assertIn("layer: engine", pack_sel["context_text"])
        self.assertLessEqual(pack_sel["est_tokens"], budget)
        self.assertIn("Current user intent: explain.", pack_sel["system_prompt"])

        # 2. Symbol focus with 1-hop callers/callees and linked equation
        pack_sym = self.ctx.build_context(
            state={"route": {"t": "s", "id": self.ids["compute_id"]}},
            budget_tokens=budget,
        )
        txt = pack_sym["context_text"]
        self.assertIn("Active symbol: core.compute (#s/20", txt)
        self.assertIn("Callers:", txt)
        self.assertIn("app.handle", txt)
        self.assertIn("Callees:", txt)
        self.assertIn("util.helper", txt)
        self.assertIn("Linked equations:", txt)
        self.assertIn("eq:energy", txt)
        self.assertLessEqual(pack_sym["est_tokens"], budget)

        # 3. File view focus
        pack_file = self.ctx.build_context(
            state={
                "route": {"t": "f", "path": "src/core.py"},
                "visible_lines": {"path": "src/core.py", "start_line": 1, "end_line": 11},
            },
            budget_tokens=budget,
        )
        txt = pack_file["context_text"]
        self.assertIn("Active file: #f/src/core.py", txt)
        self.assertIn("Symbols outline:", txt)
        self.assertIn("core.summarize", txt)
        self.assertIn("File callers:", txt)
        self.assertIn("#f/src/app.py", txt)
        self.assertIn("File callees:", txt)
        self.assertIn("#f/src/util.py", txt)
        self.assertLessEqual(pack_file["est_tokens"], budget)

        # 4. Layer focus (and architecture overview)
        pack_layer = self.ctx.build_context(state={"hash": "#l/base"}, budget_tokens=budget)
        txt = pack_layer["context_text"]
        self.assertIn("Active layer: #l/base (Base Layer)", txt)
        self.assertIn("#f/src/util.py", txt)
        self.assertIn("Layer breaks involving base", txt)
        self.assertIn("#f/src/util.py (base) -> #f/src/app.py (api)", txt)
        self.assertLessEqual(pack_layer["est_tokens"], budget)

        pack_arch = self.ctx.build_context(state={"hash": "#arch"}, budget_tokens=budget)
        self.assertIn("Active view: Architecture layers", pack_arch["context_text"])
        self.assertIn("Layer breaks (1 total", pack_arch["context_text"])

        # 5. Concept focus
        pack_concept = self.ctx.build_context(state={"hash": "#c/compute"}, budget_tokens=budget)
        txt = pack_concept["context_text"]
        self.assertIn("Active concept: #c/compute (Compute)", txt)
        self.assertIn("Child concepts:", txt)
        self.assertIn("#c/compute.inner", txt)
        self.assertIn("Member files:", txt)
        self.assertIn("#f/src/core.py", txt)
        self.assertIn("Cross-concept flows:", txt)
        self.assertIn("#c/frontend -> #c/compute", txt)
        self.assertLessEqual(pack_concept["est_tokens"], budget)

        # 6. Tight budget enforcement
        tight_budget = 600
        pack_tight = self.ctx.build_context(
            state={"route": {"t": "f", "path": "src/util.py"}},
            budget_tokens=tight_budget,
        )
        self.assertLessEqual(pack_tight["est_tokens"], tight_budget)

    def test_tier2_recency_attention_and_friction_signals(self) -> None:
        now = 1_700_000_000.0
        events = [
            # Old high-weight view on src/util.py (30 min ago -> decayed heavily)
            {"type": "view", "target": "#f/src/util.py", "time": now - 1800, "dwell": 30},
            # Recent oscillation between src/app.py and src/core.py (3 switches)
            {"type": "view", "target": "#f/src/app.py", "time": now - 40},
            {"type": "view", "target": "#f/src/core.py", "time": now - 30},
            {"type": "view", "target": "#f/src/app.py", "time": now - 20},
            {"type": "view", "target": "#f/src/core.py", "time": now - 10},
            # Failed search
            {"type": "search", "query": "missing_solver", "hits": 0, "time": now - 5},
            # Rapid escapes
            {"type": "escape", "time": now - 4},
            {"type": "escape", "time": now - 2},
            {"type": "escape", "time": now - 1},
        ]

        pack = self.ctx.build_context(
            state={"hash": "#l/api", "pinned": ["#c/support"]},
            events=events,
            budget_tokens=2000,
        )
        txt = pack["context_text"]
        self.assertIn("## Attention Trail & Context", txt)
        self.assertIn("Recent trail:", txt)
        self.assertIn("Oscillating between src/app.py and src/core.py (3 switches)", txt)
        self.assertIn("Failed search: 'missing_solver'", txt)
        self.assertIn("Repeated rapid escapes (3 recent)", txt)

        # Verify ranking: pinned target comes first, and recent src/core.py / src/app.py outrank decayed src/util.py
        t2_ids = [it["id"] for it in pack["items"] if it["tier"] == 2]
        self.assertGreaterEqual(len(t2_ids), 3)
        self.assertEqual(t2_ids[0], "concept:support")
        self.assertIn("file:src/core.py", t2_ids)
        self.assertIn("file:src/app.py", t2_ids)
        if "file:src/util.py" in t2_ids:
            self.assertLess(t2_ids.index("file:src/core.py"), t2_ids.index("file:src/util.py"))

    def test_tier3_delta_compression_and_focus_change(self) -> None:
        events = [{"type": "view", "target": "#f/src/app.py", "time": 1_700_000_000.0}]

        # Turn 1: full sections sent
        p1 = self.ctx.build_context(
            state={"hash": "#s/20"},
            events=events,
            sent_hashes=None,
        )
        self.assertIn("## Project Orientation", p1["context_text"])
        self.assertIn("## Active Focus", p1["context_text"])
        self.assertIn("def compute(x):", p1["context_text"])
        self.assertIn("tier0", p1["sent_hashes"])
        self.assertIn("tier1", p1["sent_hashes"])

        # Turn 2: identical focus + sent_hashes compresses unchanged sections
        p2 = self.ctx.build_context(
            state={"hash": "#s/20"},
            events=events,
            sent_hashes=p1["sent_hashes"],
        )
        self.assertIn("[Tier 0: Project orientation unchanged since prior turn]", p2["context_text"])
        self.assertIn("[Tier 1: Active focus", p2["context_text"])
        self.assertIn("unchanged since prior turn", p2["context_text"])
        self.assertNotIn("def compute(x):", p2["context_text"])
        self.assertLess(p2["est_tokens"], p1["est_tokens"])

        # Turn 3: focus changes -> Tier 0 remains compressed, Tier 1 re-sends full focus
        p3 = self.ctx.build_context(
            state={"hash": "#s/30"},
            events=events,
            sent_hashes=p2["sent_hashes"],
        )
        self.assertIn("[Tier 0: Project orientation unchanged since prior turn]", p3["context_text"])
        self.assertIn("## Active Focus", p3["context_text"])
        self.assertIn("Active symbol: util.helper", p3["context_text"])
        self.assertNotEqual(p3["sent_hashes"]["tier1"], p2["sent_hashes"]["tier1"])

    def test_read_only_tools(self) -> None:
        # 1. search_index (FTS5 + kind filter + limit)
        res_search = self.ctx.run_tool("search_index", {"query": "energy", "limit": 5})
        self.assertGreaterEqual(res_search["count"], 2)
        targets = {r["target"] for r in res_search["results"]}
        self.assertIn("symbol:core.compute@src/core.py", targets)

        res_filtered = self.ctx.run_tool("search_index", {"query": "energy", "kind": "concept", "limit": 5})
        self.assertEqual(res_filtered["count"], 1)
        self.assertEqual(res_filtered["results"][0]["target"], "concept:compute")

        # 2. get_symbol (by id and by qualified name)
        res_sym_id = self.ctx.run_tool("get_symbol", {"id_or_name": 20})
        self.assertTrue(res_sym_id["found"])
        self.assertEqual(res_sym_id["qualified_name"], "core.compute")
        self.assertEqual([c["name"] for c in res_sym_id["callers"]], ["app.handle"])
        self.assertEqual([c["name"] for c in res_sym_id["callees"]], ["util.helper"])
        self.assertIn("energy", res_sym_id["equations"])

        res_sym_name = self.ctx.run_tool("get_symbol", {"id_or_name": "util.helper"})
        self.assertTrue(res_sym_name["found"])
        self.assertEqual(res_sym_name["id"], 30)

        # 3. read_lines capped at MAX_CODE_LINES (120)
        res_lines = self.ctx.run_tool("read_lines", {"path": "src/util.py", "start_line": 1, "end_line": 180})
        self.assertTrue(res_lines["found"])
        self.assertEqual(res_lines["total_lines"], 180)
        self.assertEqual(res_lines["start_line"], 1)
        self.assertEqual(res_lines["end_line"], MAX_CODE_LINES)
        self.assertEqual(len(res_lines["text"].splitlines()), MAX_CODE_LINES)
        self.assertIn("1| ", res_lines["text"])

        # 4. get_graph_neighbors across symbol, file, layer, concept
        gn_sym = self.ctx.run_tool("get_graph_neighbors", {"target": "#s/20"})
        self.assertTrue(gn_sym["found"])
        self.assertEqual(gn_sym["kind"], "symbol")
        self.assertEqual(gn_sym["callers"][0]["qualified_name"], "app.handle")
        self.assertEqual(gn_sym["callees"][0]["qualified_name"], "util.helper")

        gn_file = self.ctx.run_tool("get_graph_neighbors", {"target": "file:src/util.py"})
        self.assertTrue(gn_file["found"])
        self.assertEqual(len(gn_file["layer_breaks"]), 1)
        self.assertEqual(gn_file["layer_breaks"][0]["from"], "src/util.py")
        self.assertEqual(gn_file["layer_breaks"][0]["to"], "src/app.py")

        gn_layer = self.ctx.run_tool("get_graph_neighbors", {"target": "#l/base"})
        self.assertTrue(gn_layer["found"])
        self.assertEqual(len(gn_layer["layer_breaks"]), 1)

        gn_concept = self.ctx.run_tool("get_graph_neighbors", {"target": "#c/compute"})
        self.assertTrue(gn_concept["found"])
        self.assertEqual(gn_concept["callers"][0]["src"], "frontend")

        # 5. get_equation
        res_eq = self.ctx.run_tool("get_equation", {"label": "eq:energy"})
        self.assertTrue(res_eq["found"])
        self.assertEqual(res_eq["label"], "energy")
        self.assertEqual(res_eq["number"], "2.1")
        self.assertIn("0.5 x", res_eq["body"])
        self.assertEqual(res_eq["code_tags"], [{"path": "src/core.py", "line": 6}])
        self.assertEqual(res_eq["identifiers"][0]["identifier"], "scaled")
        self.assertEqual(res_eq["anchors"][0]["symbols"], ["core.compute"])

        # Unknown tool
        self.assertIn("error", self.ctx.run_tool("drop_table", {}))


# ----------------------------------------------------------------------
# 2. extract_actions & ACPHarness tests


MOCK_ACP_AGENT_SCRIPT = r"""
import json
import sys

next_srv_id = 100
seen_methods = []


def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def read_msg():
    line = sys.stdin.readline()
    if not line:
        return None
    return json.loads(line)


while True:
    msg = read_msg()
    if msg is None:
        break
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}
    if method:
        seen_methods.append(method)

    if method == "initialize":
        send({"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": 1, "agentInfo": {"name": "mock-acp"}}})
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": req_id, "result": {"sessionId": "acp-sess-1"}})
    elif method == "session/prompt":
        prompt_items = params.get("prompt") or []
        text = "".join(p.get("text", "") for p in prompt_items if isinstance(p, dict))
        sid = params.get("sessionId")

        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "tc-1",
                    "title": "read_lines",
                    "status": "in_progress",
                    "rawInput": {"path": "src/core.py"},
                },
            },
        })

        outcome_tag = "no-perm"
        if "REQ_PERM" in text:
            perm_req_id = next_srv_id
            next_srv_id += 1
            send({
                "jsonrpc": "2.0",
                "id": perm_req_id,
                "method": "session/request_permission",
                "params": {
                    "sessionId": sid,
                    "toolCall": {"title": "Run check", "kind": "execute", "rawInput": {"cmd": "check"}},
                    "options": [
                        {"optionId": "allow_once", "kind": "allow_once", "name": "Allow once"},
                        {"optionId": "reject_once", "kind": "reject_once", "name": "Reject once"},
                    ],
                },
            })
            while True:
                resp = read_msg()
                if resp is None:
                    sys.exit(0)
                if resp.get("id") == perm_req_id and "result" in resp:
                    outcome = (resp["result"] or {}).get("outcome") or {}
                    outcome_tag = f"{outcome.get('outcome')}:{outcome.get('optionId', '')}"
                    break

        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "tc-1",
                    "title": "read_lines",
                    "status": "completed",
                },
            },
        })

        reply = f"methods={','.join(seen_methods)} perm={outcome_tag}"
        half = len(reply) // 2
        for piece in (reply[:half], reply[half:]):
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": piece},
                    },
                },
            })
        send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
"""


class TestHarnesses(unittest.TestCase):
    def test_extract_actions_valid_unknown_and_clean_reply(self) -> None:
        raw_reply = (
            "Here is the explanation for `core.compute`.\n\n"
            "```python\n"
            "x = compute(2)\n"
            "```\n\n"
            "```lantern-actions\n"
            "{\n"
            '  "actions": [\n'
            '    {"type": "annotate", "path": "src/core.py", "start_line": 4, "end_line": 8, "title": "Energy", "text": "Squares scaled input."},\n'
            '    {"type": "highlight", "targets": ["#f/src/core.py", "#s/20"], "caption": "Call path"},\n'
            '    {"type": "tour", "title": "Flow", "steps": [{"target": "#f/src/app.py", "title": "Start", "caption": "Entry."}]},\n'
            '    {"type": "replace_note", "target": "file:src/core.py", "text": "Plain summary."},\n'
            '    {"type": "navigate", "hash": "#f/src/util.py"},\n'
            '    {"type": "exec_shell", "cmd": "rm -rf /"},\n'
            '    {"type": "unknown_kind", "foo": "bar"}\n'
            "  ]\n"
            "}\n"
            "```\n"
        )
        actions, cleaned = extract_actions(raw_reply)
        self.assertEqual(
            [a["type"] for a in actions],
            ["annotate", "highlight", "tour", "replace_note", "navigate"],
        )
        self.assertNotIn("lantern-actions", cleaned)
        self.assertNotIn("exec_shell", cleaned)
        self.assertIn("Here is the explanation", cleaned)
        self.assertIn("```python\nx = compute(2)\n```", cleaned)

        # Block containing only unknown action types is not extracted
        only_unknown = "Text.\n\n```lantern-actions\n{\"actions\": [{\"type\": \"nope\"}]}\n```"
        u_actions, u_clean = extract_actions(only_unknown)
        self.assertEqual(u_actions, [])
        self.assertIn("Text.", u_clean)

    def test_acp_harness_protocol_streaming_permissions_and_cleanup(self) -> None:
        tmp = tempfile.mkdtemp(prefix="lantern-acp-mock-")
        script_path = os.path.join(tmp, "mock_acp.py")
        Path(script_path).write_text(MOCK_ACP_AGENT_SCRIPT, encoding="utf-8")

        harness = ACPHarness(cmd=[sys.executable, "-u", script_path], cwd=tmp, permission_timeout=10.0)
        try:
            # Turn 1: permission allowed
            events_1: list[dict[str, Any]] = []

            def on_event_1(ev: dict[str, Any]) -> None:
                events_1.append(ev)
                if ev.get("type") == "permission":
                    threading.Thread(
                        target=harness.resolve_permission,
                        args=(ev["id"], True),
                        daemon=True,
                    ).start()

            out_1 = harness.stream_prompt(
                session_id="s1",
                system_prompt="System rules.",
                prompt_text="Please REQ_PERM now.",
                on_event=on_event_1,
            )
            self.assertIn("methods=initialize,session/new,session/prompt", out_1)
            self.assertIn("perm=selected:allow_once", out_1)

            types_1 = [e["type"] for e in events_1]
            self.assertIn("tool", types_1)
            self.assertIn("permission", types_1)
            self.assertIn("delta", types_1)
            tool_statuses = [e["status"] for e in events_1 if e["type"] == "tool"]
            self.assertEqual(tool_statuses, ["running", "done"])
            streamed_text = "".join(e["text"] for e in events_1 if e["type"] == "delta")
            self.assertEqual(streamed_text, out_1)

            # Turn 2: same session reuses initialize + session/new, and denies permission
            events_2: list[dict[str, Any]] = []

            def on_event_2(ev: dict[str, Any]) -> None:
                events_2.append(ev)
                if ev.get("type") == "permission":
                    threading.Thread(
                        target=harness.resolve_permission,
                        args=(ev["id"], False),
                        daemon=True,
                    ).start()

            out_2 = harness.stream_prompt(
                session_id="s1",
                system_prompt="System rules.",
                prompt_text="Second turn REQ_PERM.",
                on_event=on_event_2,
            )
            self.assertIn("methods=initialize,session/new,session/prompt,session/prompt", out_2)
            self.assertIn("perm=selected:reject_once", out_2)

            # Unknown permission id returns False
            self.assertFalse(harness.resolve_permission("nonexistent-perm", True))

            proc = harness._proc
            self.assertIsNotNone(proc)
            assert proc is not None
            self.assertIsNone(proc.poll())
        finally:
            proc_ref = harness._proc
            harness.close()
            shutil.rmtree(tmp, ignore_errors=True)

        assert proc_ref is not None
        self.assertIsNotNone(proc_ref.poll())


# ----------------------------------------------------------------------
# 3. create_server security & endpoint tests


class _MockServerHarness(BaseHarness):
    """Deterministic in-memory harness for HTTP/SSE server tests."""

    kind = "mock"
    label = "Mock Harness"

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._perms: dict[str, dict[str, Any]] = {}
        self.last_prompt: str = ""

    def stream_prompt(
        self,
        session_id: str,
        system_prompt: str,
        prompt_text: str,
        on_event: Any,
        cancel_event: threading.Event | None = None,
    ) -> str:
        self.last_prompt = prompt_text
        on_event({"type": "tool", "name": "read_lines", "status": "running", "detail": "src/core.py"})

        decision_str = "none"
        if "NEED_APPROVAL" in prompt_text:
            perm_id = "perm-test-1"
            ev = threading.Event()
            entry: dict[str, Any] = {"event": ev, "allow": False}
            with self._lock:
                self._perms[perm_id] = entry
            on_event({"type": "permission", "id": perm_id, "title": "Inspect code", "detail": "read"})
            ev.wait(timeout=5.0)
            with self._lock:
                self._perms.pop(perm_id, None)
            decision_str = "allowed" if entry["allow"] else "denied"

        on_event({"type": "tool", "name": "read_lines", "status": "done", "detail": ""})

        chunks = [
            f"Explained `core.compute` (approval={decision_str}).\n\n",
            "```lantern-actions\n",
            json.dumps({
                "actions": [
                    {
                        "type": "annotate",
                        "path": "src/core.py",
                        "start_line": 4,
                        "end_line": 8,
                        "title": "Energy",
                        "text": "Squares scaled value.",
                    },
                    {"type": "bogus_action"},
                ]
            }),
            "\n```",
        ]
        for ch in chunks:
            on_event({"type": "delta", "text": ch})
        return "".join(chunks)

    def resolve_permission(self, perm_id: str, allow: bool) -> bool:
        with self._lock:
            entry = self._perms.get(perm_id)
            if entry is None:
                return False
            entry["allow"] = bool(allow)
            entry["event"].set()
            return True


class _SocketPairHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection backed by AF_UNIX socketpair driving the real _AssistHandler."""

    def __init__(self, srv: Any, port: int, timeout: float = 10.0) -> None:
        super().__init__("127.0.0.1", port, timeout=timeout)
        self._srv = srv

    def connect(self) -> None:
        client_sock, server_sock = socket.socketpair()
        client_sock.settimeout(self.timeout)
        server_sock.settimeout(self.timeout)
        self.sock = client_sock

        def _serve_one() -> None:
            try:
                _AssistHandler(server_sock, ("127.0.0.1", 0), self._srv)
                with contextlib.suppress(OSError):
                    server_sock.shutdown(socket.SHUT_WR)
                    while server_sock.recv(4096):
                        pass
            finally:
                with contextlib.suppress(OSError):
                    server_sock.close()

        threading.Thread(target=_serve_one, daemon=True).start()


class _UnboundAssistServer:
    """Fallback server holder used only when even localhost bind raises PermissionError."""

    def __init__(self, state: _AssistState) -> None:
        self.assist_state = state
        self.server_port = 8766

    @property
    def token(self) -> str:
        return self.assist_state.token

    @property
    def pair_code(self) -> str:
        return self.assist_state.pair_code

    def shutdown(self) -> None:
        return None

    def server_close(self) -> None:
        with contextlib.suppress(OSError, RuntimeError):
            self.assist_state.harness.close()
        with contextlib.suppress(OSError, sqlite3.Error):
            self.assist_state.ctx.close()


def _open_conn(srv: Any, port: int, use_tcp: bool, timeout: float = 10.0) -> http.client.HTTPConnection:
    if use_tcp:
        return http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    return _SocketPairHTTPConnection(srv, port, timeout=timeout)


def _http_request(
    srv: Any,
    port: int,
    use_tcp: bool,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = _open_conn(srv, port, use_tcp, timeout=10.0)
    try:
        hdrs = {"Connection": "close"}
        hdrs.update(headers or {})
        raw_body: bytes | None = None
        if body is not None:
            raw_body = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=raw_body, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, data
    finally:
        conn.close()


class TestAssistServer(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="lantern-assist-srv-")
        self.db_path = os.path.join(self.tmp, "lantern.sqlite")
        self.kdir = os.path.join(self.tmp, "knowledge")
        _create_sample_db(self.db_path, self.tmp)
        _create_sample_knowledge_dir(self.kdir)
        self.harness = _MockServerHarness()
        self.srv: AssistHTTPServer | _UnboundAssistServer | None = None
        self.thread: threading.Thread | None = None
        self.use_tcp = False

        try:
            self.srv = create_server(
                db_path=self.db_path,
                knowledge_dir=self.kdir,
                repo=self.tmp,
                host="127.0.0.1",
                port=0,
                harness=self.harness,
            )
            self.port = self.srv.server_port
            self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
            self.thread.start()
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=1.0):
                    self.use_tcp = True
            except PermissionError:
                self.use_tcp = False
        except PermissionError:
            ctx = ContextBuilder(db_path=self.db_path, repo=self.tmp)
            state = _AssistState(
                ctx=ctx,
                harness=self.harness,
                host="127.0.0.1",
                serve_path=None,
                knowledge_dir=self.kdir,
                token="test-bearer-token-value",
                pair_code=_generate_pair_code(),
            )
            self.srv = _UnboundAssistServer(state)
            self.port = self.srv.server_port
            self.use_tcp = False

    def tearDown(self) -> None:
        if self.srv is not None:
            self.srv.shutdown()
            self.srv.server_close()
        if self.thread is not None:
            self.thread.join(timeout=3.0)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _req(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        return _http_request(self.srv, self.port, self.use_tcp, method, path, body=body, headers=headers)

    def _auth_headers(self, token: str | None = None) -> dict[str, str]:
        assert self.srv is not None
        tok = self.srv.token if token is None else token
        return {"Authorization": f"Bearer {tok}"}

    def test_unauthenticated_and_security_guards(self) -> None:
        # Unauthenticated requests to protected endpoints must return 401
        for route, payload in (
            ("/api/chat", {"message": "hi"}),
            ("/api/tool", {"name": "read_lines", "args": {"path": "src/core.py"}}),
            ("/api/save-note", {"target": "file:src/core.py", "text": "note"}),
            ("/api/context", {"state": {}}),
            ("/api/approve", {"id": "p1", "allow": True}),
            ("/api/events", {"events": []}),
        ):
            status, _, _ = self._req("POST", route, payload)
            self.assertEqual(status, 401, f"Expected 401 for missing auth on {route}")

            status_bad, _, _ = self._req(
                "POST", route, payload, headers=self._auth_headers("wrong-token")
            )
            self.assertEqual(status_bad, 401, f"Expected 401 for bad token on {route}")

        # DNS rebinding Host guard and disallowed CORS Origin guard return 403
        st_host, _, _ = self._req("GET", "/api/health", headers={"Host": "evil.example:8766"})
        self.assertEqual(st_host, 403)

        st_origin, _, _ = self._req("GET", "/api/health", headers={"Origin": "https://evil.example"})
        self.assertEqual(st_origin, 403)

    def test_pair_success_wrong_code_and_lockout(self) -> None:
        assert self.srv is not None

        # Exact pairing code succeeds (whitespace/case normalized)
        st_ok, _, raw_ok = self._req(
            "POST", "/api/pair", {"code": f" {self.srv.pair_code.lower()} "}
        )
        self.assertEqual(st_ok, 200)
        body_ok = json.loads(raw_ok.decode("utf-8"))
        self.assertTrue(body_ok["ok"])
        self.assertEqual(body_ok["token"], self.srv.token)

        # Wrong codes fail on attempts 1..4 (403) and lock out on attempt 5 (429)
        for attempt in range(1, 5):
            st_bad, _, raw_bad = self._req("POST", "/api/pair", {"code": "ZZZ-000"})
            self.assertEqual(st_bad, 403, f"Expected 403 on wrong code attempt {attempt}")
            self.assertFalse(json.loads(raw_bad.decode("utf-8"))["ok"])

        st_lock, _, raw_lock = self._req("POST", "/api/pair", {"code": "ZZZ-000"})
        self.assertEqual(st_lock, 429)
        self.assertIn("locked", json.loads(raw_lock.decode("utf-8"))["error"].lower())

        # Even the exact valid code is rejected once locked
        st_after, _, _ = self._req("POST", "/api/pair", {"code": self.srv.pair_code})
        self.assertEqual(st_after, 429)

    def test_health_events_context_and_tools(self) -> None:
        # GET /api/health
        st, _, raw = self._req("GET", "/api/health")
        self.assertEqual(st, 200)
        health = json.loads(raw.decode("utf-8"))
        self.assertTrue(health["ok"])
        self.assertEqual(health["harness_kind"], "mock")
        self.assertEqual(health["project"], "Sample Engine")
        self.assertTrue(health["requires_pair"])
        self.assertTrue(health["can_save_notes"])

        # POST /api/events + POST /api/context
        st_ev, _, raw_ev = self._req(
            "POST",
            "/api/events",
            {"session_id": "s-ctx", "events": [{"type": "view", "target": "#f/src/app.py"}]},
            headers=self._auth_headers(),
        )
        self.assertEqual(st_ev, 200)
        self.assertEqual(json.loads(raw_ev.decode("utf-8"))["count"], 1)

        st_ctx, _, raw_ctx = self._req(
            "POST",
            "/api/context",
            {"session_id": "s-ctx", "state": {"hash": "#s/20"}, "budget_tokens": 1800},
            headers=self._auth_headers(),
        )
        self.assertEqual(st_ctx, 200)
        ctx_body = json.loads(raw_ctx.decode("utf-8"))
        self.assertIn("summary_pill", ctx_body)
        self.assertIn("core.compute", ctx_body["context_text"])
        self.assertIn("src/app.py", ctx_body["context_text"])

        # POST /api/tool (valid + disallowed)
        st_tool, _, raw_tool = self._req(
            "POST",
            "/api/tool",
            {"name": "get_symbol", "args": {"id_or_name": 20}},
            headers=self._auth_headers(),
        )
        self.assertEqual(st_tool, 200)
        tool_res = json.loads(raw_tool.decode("utf-8"))
        self.assertTrue(tool_res["ok"])
        self.assertEqual(tool_res["result"]["qualified_name"], "core.compute")

        st_bad_tool, _, _ = self._req(
            "POST",
            "/api/tool",
            {"name": "write_file", "args": {}},
            headers=self._auth_headers(),
        )
        self.assertEqual(st_bad_tool, 400)

        # GET /api/search (unauthenticated rejected; mode=index and mode=code return real hits)
        st_unauth, _, _ = self._req("GET", "/api/search?q=compute")
        self.assertEqual(st_unauth, 401)

        st_sidx, _, raw_sidx = self._req("GET", "/api/search?mode=index&q=compute", headers=self._auth_headers())
        self.assertEqual(st_sidx, 200)
        sidx = json.loads(raw_sidx.decode("utf-8"))
        self.assertGreater(len(sidx["hits"]), 0)

        st_scode, _, raw_scode = self._req("GET", "/api/search?mode=code&q=def%20compute", headers=self._auth_headers())
        self.assertEqual(st_scode, 200)
        scode = json.loads(raw_scode.decode("utf-8"))
        self.assertGreater(len(scode["hits"]), 0)
        self.assertEqual(scode["hits"][0]["path"], "src/core.py")

    def test_chat_sse_stream_actions_and_approve(self) -> None:
        # Unknown/missing permission id checks on /api/approve
        st_missing, _, _ = self._req(
            "POST", "/api/approve", {"allow": True}, headers=self._auth_headers()
        )
        self.assertEqual(st_missing, 400)

        st_unknown, _, _ = self._req(
            "POST",
            "/api/approve",
            {"id": "unknown-perm", "allow": True},
            headers=self._auth_headers(),
        )
        self.assertEqual(st_unknown, 404)

        # Streaming /api/chat with blocking permission approved mid-stream via /api/approve
        conn = _open_conn(self.srv, self.port, self.use_tcp, timeout=10.0)
        events: list[dict[str, Any]] = []
        approve_status: list[int] = []
        try:
            payload = json.dumps({
                "session_id": "s-chat",
                "message": "NEED_APPROVAL explain compute",
                "state": {"hash": "#s/20", "intent": "explain"},
            }).encode("utf-8")
            headers = self._auth_headers()
            headers["Content-Type"] = "application/json"
            conn.request("POST", "/api/chat", body=payload, headers=headers)
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            self.assertIn("text/event-stream", resp.getheader("Content-Type") or "")

            while True:
                raw_line = resp.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line.startswith("data:"):
                    continue
                ev = json.loads(line[5:].strip())
                events.append(ev)
                if ev.get("type") == "permission":
                    st_ap, _, _ = self._req(
                        "POST",
                        "/api/approve",
                        {"id": ev["id"], "allow": True},
                        headers=self._auth_headers(),
                    )
                    approve_status.append(st_ap)
        finally:
            conn.close()

        self.assertEqual(approve_status, [200])
        ev_types = [e["type"] for e in events]
        self.assertEqual(ev_types[0], "context")
        self.assertIn("permission", ev_types)
        self.assertIn("tool", ev_types)
        self.assertIn("delta", ev_types)
        self.assertIn("action", ev_types)
        self.assertEqual(ev_types[-1], "done")

        action_ev = next(e for e in events if e["type"] == "action")
        self.assertEqual(len(action_ev["actions"]), 1)
        self.assertEqual(action_ev["actions"][0]["type"], "annotate")

        done_ev = events[-1]
        self.assertIn("approval=allowed", done_ev["text"])
        self.assertNotIn("lantern-actions", done_ev["text"])

    def test_save_note_atomic_provenance_and_traversal_guard(self) -> None:
        # Save file, symbol, region, concept, layer, project notes
        cases = [
            ("file:src/core.py", "Updated file summary.", "files/src/core.py.json"),
            ("symbol:core.compute@src/core.py", "Updated symbol summary.", "files/src/core.py.json"),
            ("region:src/core.py:4-8", "Updated region summary.", "files/src/core.py.json"),
            ("concept:compute", "Updated concept summary.", "concepts.json"),
            ("layer:engine", "Updated layer summary.", "layers.json"),
            ("#top", "Updated project summary.", "project.json"),
        ]
        for target, text, expected_file in cases:
            st, _, raw = self._req(
                "POST",
                "/api/save-note",
                {"target": target, "text": text},
                headers=self._auth_headers(),
            )
            self.assertEqual(st, 200, f"save-note failed for {target}: {raw!r}")
            body = json.loads(raw.decode("utf-8"))
            self.assertTrue(body["ok"])
            self.assertEqual(body["file"], expected_file)

        # Verify persisted JSON and reviewed provenance on disk + no leftover .tmp files
        file_doc = json.loads((Path(self.kdir) / "files" / "src" / "core.py.json").read_text(encoding="utf-8"))
        self.assertEqual(file_doc["note"]["plain"], "Updated file summary.")
        self.assertEqual(file_doc["note"][K.PROV]["generated_by"]["model"], "lantern-assist")
        self.assertEqual(file_doc["note"][K.PROV]["reviewed"]["by"], "user")
        self.assertIn("date", file_doc["note"][K.PROV]["reviewed"])

        sym_entry = file_doc["symbols"]["core.compute"]
        self.assertEqual(sym_entry["plain"], "Updated symbol summary.")
        self.assertEqual(sym_entry[K.PROV]["reviewed"]["by"], "user")

        self.assertEqual(file_doc["regions"][0]["lines"], [4, 8])
        self.assertEqual(file_doc["regions"][0]["plain"], "Updated region summary.")
        self.assertEqual(file_doc["regions"][0][K.PROV]["reviewed"]["by"], "user")

        leftover_tmp = list(Path(self.kdir).rglob("*.tmp"))
        self.assertEqual(leftover_tmp, [])

        # Path traversal must be rejected with 400 and write nothing outside knowledge/
        for bad_target in (
            "file:../../escaped",
            "region:../../escaped:1-3",
            "symbol:bad@../../escaped",
        ):
            st_bad, _, raw_bad = self._req(
                "POST",
                "/api/save-note",
                {"target": bad_target, "text": "should fail"},
                headers=self._auth_headers(),
            )
            self.assertEqual(st_bad, 400, f"Expected 400 for traversal target {bad_target}")
            self.assertIn("escapes", json.loads(raw_bad.decode("utf-8"))["error"].lower())

        self.assertFalse(os.path.exists(os.path.join(self.tmp, "escaped.json")))


# ----------------------------------------------------------------------
# 4. Bundling & CLI tests


class TestAssistBundlingAndCLI(unittest.TestCase):
    def test_cli_assist_help(self) -> None:
        res = subprocess.run(
            [sys.executable, "-m", "lantern", "assist", "--help"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        out = res.stdout
        for flag in ("--db", "--serve", "--knowledge", "--harness", "--agent", "--host", "--port"):
            self.assertIn(flag, out)

    def test_build_bundles_assistant_and_passes_viewer_smoke(self) -> None:
        tmp = tempfile.mkdtemp(prefix="lantern-assist-bundle-")
        try:
            repo = os.path.join(tmp, "repo")
            os.makedirs(os.path.join(repo, "src"))
            (Path(repo) / "src" / "calc.py").write_text(
                "def add(a, b):\n    return a + b\n\ndef run(x):\n    return add(x, 1)\n",
                encoding="utf-8",
            )
            (Path(repo) / "lantern.toml").write_text(
                '[project]\nname = "demo"\n\n[index]\nlanguages = ["python"]\ninclude = ["src/**/*.py"]\n',
                encoding="utf-8",
            )
            kdir = os.path.join(repo, "docs", "lantern")
            os.makedirs(kdir, exist_ok=True)
            prov = K.provenance(model="test", prompt="test", version="1", date="2026-01-01", inputs={})
            (Path(kdir) / "project.json").write_text(
                K.dumps({"format": K.FORMAT, "project": {"title": "Demo", "plain": "Small demo app.", K.PROV: prov}, "settings": {}}),
                encoding="utf-8",
            )
            (Path(kdir) / "concepts.json").write_text(
                K.dumps({"concepts": [{"id": "core", "title": "Core", "plain": "Core helpers.", "members": ["src/calc.py"], K.PROV: prov}], "flows": []}),
                encoding="utf-8",
            )
            (Path(kdir) / "layers.json").write_text(
                K.dumps({"layers": [{"id": "core", "title": "Core", "plain": "Core layer.", "members": ["src/calc.py"], K.PROV: prov}]}),
                encoding="utf-8",
            )

            idx_db = os.path.join(tmp, "index.sqlite")
            kdb = os.path.join(tmp, "lantern.sqlite")
            out_html = os.path.join(tmp, "out.html")

            run_index(repo, None, idx_db, log=lambda *a: None)
            build_db(idx_db, kdir, kdb, log=lambda *a: None)
            build(kdb, out_html, dot=False, render_math=False, log=lambda *a: None)

            html_text = Path(out_html).read_text(encoding="utf-8")
            # Verify assistant.css and assistant.js were bundled into built HTML
            self.assertIn(".ai-selpill", html_text)
            self.assertIn("Lantern AI assistant UI", html_text)
            self.assertIn("Lantern AI assistant:", html_text)
            self.assertIn("window.__LANTERN_API__", html_text)

            if NODE:
                js = html_text.split("<script>")[-1].split("</script>")[0]
                js_path = os.path.join(tmp, "bundled_viewer.js")
                Path(js_path).write_text(js, encoding="utf-8")
                chk = subprocess.run(
                    [NODE, "--check", js_path], capture_output=True, text=True, check=False, timeout=15
                )
                self.assertEqual(chk.returncode, 0, chk.stderr)

                smoke = subprocess.run(
                    [NODE, str(HERE / "viewer_smoke.js"), out_html],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=30,
                )
                self.assertEqual(smoke.returncode, 0, smoke.stdout + smoke.stderr)
                report = json.loads(smoke.stdout)
                self.assertEqual(report["empty"], [])
                self.assertEqual(report["errors"], [])
                self.assertEqual(report["bad"], [])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
