"""Tests for Lantern's local Model Context Protocol (MCP) stdio server (`lantern/mcp.py`)."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

from lantern.cli import main as cli_main
from lantern.mcp import LanternMCPServer, serve_stdio
from tests import test_diff as _test_diff


class MCPServerTests(unittest.TestCase):
    def _build_repo_with_diff(self, td: str) -> str:
        _test_diff.CommitDiffTests()._make_git_repo(td)
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            rc = cli_main(["build", td, "--level", "0", "--diff", "HEAD~1", "--dot", "false", "--no-exports"])
        self.assertEqual(rc, 0)
        return os.path.join(td, ".lantern", "lantern.sqlite")

    def test_mcp_protocol_tools_resources_and_validation(self):
        with tempfile.TemporaryDirectory() as td:
            kdb = self._build_repo_with_diff(td)
            srv = LanternMCPServer(kdb, repo=td, work=os.path.join(td, ".lantern"))
            try:
                # initialize negotiates latest supported version for unknown future client versions
                init = srv.handle_message({
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2029-01-01"},
                })
                assert isinstance(init, dict)
                self.assertEqual(init["result"]["protocolVersion"], "2025-03-26")
                self.assertEqual(init["result"]["serverInfo"]["name"], "lantern")

                # notifications return None
                self.assertIsNone(srv.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}))

                # tools/list
                tlist = srv.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
                assert isinstance(tlist, dict)
                tnames = {t["name"] for t in tlist["result"]["tools"]}
                self.assertTrue({"get_architecture", "search_index", "search_code", "get_symbol", "read_lines", "trace_impact", "trace_paths", "get_diff"} <= tnames)

                def call(name, arguments=None):
                    r = srv.handle_message({
                        "jsonrpc": "2.0",
                        "id": 99,
                        "method": "tools/call",
                        "params": {"name": name, "arguments": arguments or {}},
                    })
                    assert isinstance(r, dict)
                    body = json.loads(r["result"]["content"][0]["text"])
                    return body, r["result"]["isError"]

                arch, err = call("get_architecture")
                self.assertFalse(err)
                self.assertEqual(arch["project"], "demo")
                self.assertTrue(arch["has_embedded_diff"])

                s_code, err = call("search_code", {"query": "def brand_new"})
                self.assertFalse(err)
                self.assertEqual(s_code["hits"][0]["path"], "helpers.py")

                # Missing file returns isError=True consistently
                miss_f, is_err = call("read_lines", {"path": "does_not_exist.py"})
                self.assertTrue(is_err)
                self.assertFalse(miss_f.get("found", True))

                # Boolean passed as integer or bad option-like git rev rejected cleanly
                bad_int, is_err = call("trace_impact", {"target": "core.py", "max_depth": True})
                self.assertTrue(is_err)
                self.assertIn("integer", bad_int["error"])

                bad_rev, is_err = call("get_diff", {"rev_a": "--all"})
                self.assertTrue(is_err)
                self.assertIn("invalid git revision", bad_rev["error"])

                imp, err = call("trace_impact", {"target": "core.py", "direction": "callers"})
                self.assertFalse(err)
                self.assertIn("app.py", [n["id"] for n in imp["nodes"]])

                paths, err = call("trace_paths", {"src": "app.py", "dst": "helpers.py"})
                self.assertFalse(err)
                self.assertEqual(paths["paths"][0]["hops"], 1)

                diff_res, err = call("get_diff", {"stat_only": True})
                self.assertFalse(err)
                self.assertEqual(diff_res["summary"]["files_added"], 1)
                self.assertNotIn("patch", diff_res["files"]["modified"][0])

                # Unknown tool returns JSON-RPC -32602 per MCP spec
                unk = srv.handle_message({
                    "jsonrpc": "2.0",
                    "id": 100,
                    "method": "tools/call",
                    "params": {"name": "nonexistent_tool", "arguments": {}},
                })
                assert isinstance(unk, dict)
                self.assertEqual(unk["error"]["code"], -32602)

                # resources/list + resources/read
                rlist = srv.handle_message({"jsonrpc": "2.0", "id": 3, "method": "resources/list"})
                assert isinstance(rlist, dict)
                uris = {r["uri"] for r in rlist["result"]["resources"]}
                self.assertIn("lantern://overview", uris)
                self.assertIn("lantern://diff/latest", uris)

                rread = srv.handle_message({"jsonrpc": "2.0", "id": 4, "method": "resources/read", "params": {"uri": "lantern://overview"}})
                assert isinstance(rread, dict)
                ov = json.loads(rread["result"]["contents"][0]["text"])
                self.assertEqual(ov["project"], "demo")

                # Batch array support
                batch = srv.handle_message([
                    {"jsonrpc": "2.0", "id": 10, "method": "ping"},
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    {"jsonrpc": "2.0", "id": 11, "method": "ping"},
                ])
                assert isinstance(batch, list)
                self.assertEqual([x["id"] for x in batch], [10, 11])
            finally:
                srv.close()

    def test_stdio_framing_edge_cases_and_print_config(self):
        with tempfile.TemporaryDirectory() as td:
            kdb = self._build_repo_with_diff(td)

            # 1. JSONL framing with non-dict payloads (null, 123) must NOT exit or crash
            stream = (
                "null\n"
                "123\n"
                + json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n"
            ).encode("utf-8")
            out_buf = io.BytesIO()
            rc = serve_stdio(kdb, repo=td, in_stream=io.BytesIO(stream), out_stream=out_buf)
            self.assertEqual(rc, 0)
            lines = [json.loads(x) for x in out_buf.getvalue().decode("utf-8").splitlines() if x.strip()]
            self.assertEqual(len(lines), 3)
            self.assertEqual(lines[0]["error"]["code"], -32600)
            self.assertEqual(lines[1]["error"]["code"], -32600)
            self.assertEqual(lines[2]["id"], 1)

            # 2. LSP framing with Content-Type BEFORE Content-Length
            body = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "ping"}).encode("utf-8")
            framed = (
                f"Content-Type: application/vscode-jsonrpc; charset=utf-8\r\n"
                f"Content-Length: {len(body)}\r\n\r\n"
            ).encode("ascii") + body
            out_buf2 = io.BytesIO()
            rc2 = serve_stdio(kdb, repo=td, in_stream=io.BytesIO(framed), out_stream=out_buf2)
            self.assertEqual(rc2, 0)
            raw2 = out_buf2.getvalue()
            self.assertTrue(raw2.startswith(b"Content-Length:"))
            payload2 = json.loads(raw2.split(b"\r\n\r\n", 1)[1].decode("utf-8"))
            self.assertEqual(payload2["id"], 7)

            # 3. CLI --print-config
            cli_out = io.StringIO()
            with redirect_stdout(cli_out):
                rc3 = cli_main(["mcp", td, "--print-config"])
            self.assertEqual(rc3, 0)
            cfg = json.loads(cli_out.getvalue())
            self.assertEqual(cfg["mcpServers"]["lantern"]["command"], "lantern")


if __name__ == "__main__":
    unittest.main()
