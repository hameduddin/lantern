"""Tests for the CLI overhaul, .lantern/ workspace defaults, unified LLM config, doctor, and help."""

from __future__ import annotations

import contextlib
import http.server
import io
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from lantern import config as CFG
from lantern import export as EXP
from lantern import reviews as REV
from lantern.cli import main as cli_main
from lantern.generate.llm import LLMError, make_backend
from lantern.llm_config import parse_llm_spec, resolve_llm


def _capture_cli(argv: list[str], env: dict[str, str] | None = None) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    cm = mock.patch.dict(os.environ, env, clear=False) if env else contextlib.nullcontext()
    with cm, contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = cli_main(argv)
    return rc, out.getvalue(), err.getvalue()


class TestLLMConfig(unittest.TestCase):
    def test_parse_llm_specs_and_edge_cases(self) -> None:
        r1 = parse_llm_spec("ollama:qwen2.5-coder:14b")
        self.assertEqual(r1.provider_id, "ollama")
        self.assertEqual(r1.backend_name, "ollama")
        self.assertEqual(r1.model_high, "qwen2.5-coder:14b")
        self.assertEqual(r1.model_fast, "qwen2.5-coder:14b")
        self.assertEqual(r1.base_url, "http://127.0.0.1:11434/v1")

        r2 = parse_llm_spec("openrouter:anthropic/claude-sonnet-4")
        self.assertEqual(r2.backend_name, "openrouter")
        self.assertEqual(r2.model_high, "anthropic/claude-sonnet-4")
        self.assertEqual(r2.model_fast, "anthropic/claude-sonnet-4")
        self.assertEqual(r2.api_key_env, "OPENROUTER_API_KEY")

        # Basic auth URL + trailing /chat/completions + @model in path
        r3 = parse_llm_spec("http://user:pass@127.0.0.1:8080/v1/chat/completions@local-7b")
        self.assertEqual(r3.backend_name, "openai-compat")
        self.assertEqual(r3.base_url, "http://user:pass@127.0.0.1:8080/v1")
        self.assertEqual(r3.model_high, "local-7b")
        self.assertEqual(r3.model_fast, "local-7b")

        r4 = parse_llm_spec("cmd:python3 fake.py --json")
        self.assertEqual(r4.backend_name, "cmd")
        self.assertEqual(r4.cmd, "python3 fake.py --json")

        # Legacy aliases keep canonical backend_name for ResponseCache stability
        self.assertEqual(parse_llm_spec("claude").backend_name, "claude-cli")
        self.assertEqual(parse_llm_spec("anthropic").backend_name, "anthropic-api")
        self.assertEqual(parse_llm_spec("gemini").backend_name, "gemini-api")

        with self.assertRaises(ValueError):
            parse_llm_spec("not-a-real-provider")

    def test_precedence_cli_env_repo_global(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lantern_llmprec_") as td:
            gcfg = os.path.join(td, "global.toml")
            Path(gcfg).write_text('[llm]\ndefault = "openai:gpt-global"\n', encoding="utf-8")
            repo = os.path.join(td, "repo")
            os.makedirs(repo)
            Path(os.path.join(repo, "lantern.toml")).write_text(
                '[index]\nlanguages = ["python"]\n[llm]\ndefault = "anthropic:claude-repo"\n',
                encoding="utf-8",
            )
            rcfg = CFG.load_config(repo)

            with mock.patch.dict(os.environ, {"LANTERN_CONFIG": gcfg, "LANTERN_LLM": ""}, clear=False):
                # Repo overrides global
                r_repo = resolve_llm(repo_cfg=rcfg, check_network=False)
                self.assertEqual(r_repo.source, "repo-config")
                self.assertEqual(r_repo.model_high, "claude-repo")

                # Global applies when repo has no [llm]
                r_glob = resolve_llm(repo_cfg=CFG.Config(), check_network=False)
                self.assertEqual(r_glob.source, "global-config")
                self.assertEqual(r_glob.model_high, "gpt-global")

            # LANTERN_LLM overrides both repo and global
            with mock.patch.dict(os.environ, {"LANTERN_CONFIG": gcfg, "LANTERN_LLM": "deepseek:ds-env"}, clear=False):
                r_env = resolve_llm(repo_cfg=rcfg, check_network=False)
                self.assertEqual(r_env.source, "env")
                self.assertEqual(r_env.model_high, "ds-env")

                r_cli = resolve_llm(cli_llm="claude:opus", repo_cfg=rcfg, check_network=False)
                self.assertEqual(r_cli.source, "cli")
                self.assertEqual(r_cli.model_high, "opus")

        # Cross-provider isolation: repo [llm] fast = "claude:haiku" must NOT leak onto CLI --llm openai:gpt-4.1
        with tempfile.TemporaryDirectory(prefix="lantern_llmisol_") as td2:
            repo2 = os.path.join(td2, "repo")
            os.makedirs(repo2)
            Path(os.path.join(repo2, "lantern.toml")).write_text(
                '[index]\nlanguages = ["python"]\n[llm]\ndefault = "claude:sonnet"\nfast = "claude:haiku"\nmodel_high = "claude-custom"\n',
                encoding="utf-8",
            )
            rcfg2 = CFG.load_config(repo2)
            with mock.patch.dict(os.environ, {"LANTERN_CONFIG": os.path.join(td2, "none.toml"), "LANTERN_LLM": ""}, clear=False):
                r_ov = resolve_llm(cli_llm="openai:gpt-4.1", repo_cfg=rcfg2, check_network=False)
                self.assertEqual(r_ov.provider_id, "openai")
                self.assertEqual(r_ov.model_high, "gpt-4.1")
                self.assertEqual(r_ov.model_fast, "gpt-4.1")
                r_same = resolve_llm(repo_cfg=rcfg2, check_network=False)
                self.assertEqual(r_same.provider_id, "claude")
                self.assertEqual(r_same.model_fast, "haiku")

    def test_openai_compat_stream_harness_implements_stream_prompt(self) -> None:
        from lantern.assist.harnesses import OpenAICompatStreamHarness

        class _SSEHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                if length:
                    self.rfile.read(length)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for tok in ("Hello ", "from ", "local LLM"):
                    payload = json.dumps({"choices": [{"delta": {"content": tok}}]})
                    self.wfile.write(f"data: {payload}\n\n".encode())
                self.wfile.write(b"data: [DONE]\n\n")

        srv = http.server.HTTPServer(("127.0.0.1", 0), _SSEHandler)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            h = OpenAICompatStreamHarness(base_url=f"http://127.0.0.1:{srv.server_address[1]}/v1", model="test-m")
            events = []
            text = h.stream_prompt("s1", "sys", "hi", events.append)
            self.assertEqual(text, "Hello from local LLM")
            self.assertEqual("".join(e["text"] for e in events if e["type"] == "delta"), "Hello from local LLM")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_openai_compat_require_key_and_400_fallback(self) -> None:
        with mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": ""}, clear=False):
            b = make_backend("openrouter")
            with self.assertRaises(LLMError) as ctx:
                b.call("sys", "prompt", {"type": "object"})
            self.assertIn("OPENROUTER_API_KEY", str(ctx.exception))

        # Mock HTTP server that rejects response_format with 400 and succeeds without it
        seen_bodies = []

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                seen_bodies.append(body)
                if "response_format" in body:
                    self.send_response(400)
                    self.end_headers()
                    self.wfile.write(b'{"error":"response_format unsupported"}')
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({
                    "model": body["model"],
                    "choices": [{"message": {"content": '{"ok": true}'}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                }).encode("utf-8"))

        srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}/v1"
            b = make_backend("ollama", model_high="llama3.2", model_fast="llama3.2", base_url=url)
            data, usage = b.call("sys", "hi", {"type": "object"})
            self.assertEqual(data, {"ok": True})
            self.assertEqual(usage["input_tokens"], 10)
            self.assertEqual(len(seen_bodies), 2)
            self.assertIn("response_format", seen_bodies[0])
            self.assertNotIn("response_format", seen_bodies[1])
        finally:
            srv.shutdown()
            srv.server_close()


class TestWorkspaceAndCLI(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory(prefix="lantern_clio_")
        self.repo = Path(self.td.name) / "myrepo"
        (self.repo / "src").mkdir(parents=True)
        (self.repo / "README.md").write_text("# My Repo\n\nSimple demo.\n", encoding="utf-8")
        (self.repo / "src" / "lib.py").write_text("def double(x):\n    return x * 2\n", encoding="utf-8")
        (self.repo / "src" / "main.py").write_text(
            "from src.lib import double\n\ndef main():\n    return double(21)\n", encoding="utf-8"
        )
        # Stray C++ file without compile_commands.json: must NOT crash auto-detection!
        (self.repo / "src" / "helper.cpp").write_text("int helper() { return 1; }\n", encoding="utf-8")
        self.global_cfg = str(Path(self.td.name) / "global.toml")

    def tearDown(self) -> None:
        self.td.cleanup()

    def test_language_autodetect_skips_cxx_without_compdb(self) -> None:
        langs, compdb = CFG.detect_repo_languages(str(self.repo))
        self.assertEqual(langs, ["python"])
        self.assertEqual(compdb, "")

        # Once compile_commands.json exists, cpp is included
        (self.repo / "build").mkdir()
        (self.repo / "build" / "compile_commands.json").write_text("[]", encoding="utf-8")
        langs2, compdb2 = CFG.detect_repo_languages(str(self.repo))
        self.assertIn("cpp", langs2)
        self.assertIn("python", langs2)
        self.assertEqual(compdb2, os.path.join("build", "compile_commands.json"))

    def test_dot_lantern_always_excluded_even_when_keep_default_exclude_false(self) -> None:
        (self.repo / "lantern.toml").write_text(
            '[index]\nlanguages = ["python"]\n[paths]\nkeep_default_exclude = false\nexclude = ["tmp/**"]\n',
            encoding="utf-8",
        )
        cfg = CFG.load_config(str(self.repo))
        self.assertTrue(cfg.excluded(".lantern/pkg/MANIFEST.json"))
        self.assertTrue(cfg.excluded(".lantern/llm-cache/a.json"))

        # Export worktree must also never leak .lantern/
        (self.repo / ".lantern").mkdir()
        (self.repo / ".lantern" / "secret.json").write_text("{}", encoding="utf-8")
        items, _, _ = EXP._worktree(str(self.repo), [])
        rels = {r for r, _, _ in items}
        self.assertIn("src/main.py", rels)
        self.assertFalse(any(r.startswith(".lantern/") for r in rels), rels)

    def test_zero_flag_build_estimate_update_and_review_preservation(self) -> None:
        env = {"LANTERN_CONFIG": self.global_cfg, "LANTERN_LLM": "none"}

        # Add a test file so l2_paths is non-empty (exercises L2 token estimation in plan_all_levels!)
        (self.repo / "tests").mkdir(exist_ok=True)
        (self.repo / "tests" / "test_lib.py").write_text("from src.lib import double\ndef test_d(): assert double(2) == 4\n", encoding="utf-8")

        # 1. --estimate --json works with zero LLM calls and outputs levels 0..4
        rc, out, _ = _capture_cli(["build", str(self.repo), "--estimate", "--json"], env=env)
        self.assertEqual(rc, 0)
        est = json.loads(out)
        self.assertEqual(set(est["levels"].keys()), {"0", "1", "2", "3", "4"})
        self.assertEqual(est["levels"]["0"]["queries_to_run"], 0)
        self.assertGreater(est["levels"]["2"]["estimated_input_tokens"], 0)

        # 2. Zero-flag non-TTY build defaults cleanly to level 0 -> .lantern/site/
        rc, _, _ = _capture_cli(["build", str(self.repo), "--level", "0"], env=env)
        self.assertEqual(rc, 0)
        work = self.repo / ".lantern"
        self.assertTrue((work / "CACHEDIR.TAG").is_file())
        self.assertTrue((work / "lantern.sqlite").is_file())
        self.assertTrue((work / "site" / "index.html").is_file())
        self.assertTrue((work / "site" / "exports").is_dir())

        # `lantern generate <pkg> --knowledge ... --level 0` WITHOUT --repo extracts MANIFEST dict path cleanly
        rc_gen, _, _ = _capture_cli(
            ["generate", str(work / "pkg"), "--knowledge", str(work / "k_norepo"), "--level", "0"], env=env
        )
        self.assertEqual(rc_gen, 0)

        # `lantern update --estimate` must NOT overwrite .lantern/pkg/MANIFEST.json!
        manifest_before = (work / "pkg" / "MANIFEST.json").read_text(encoding="utf-8")
        (self.repo / "src" / "lib.py").write_text("def double(x):\n    return x * 2 + 0\n", encoding="utf-8")
        rc_ue, ue_out, _ = _capture_cli(["update", str(self.repo), "--estimate", "--json"], env=env)
        self.assertEqual(rc_ue, 0)
        self.assertIn("levels", json.loads(ue_out))
        self.assertEqual((work / "pkg" / "MANIFEST.json").read_text(encoding="utf-8"), manifest_before)
        self.assertFalse((work / "pkg.next").exists())

        # Add a review note to .lantern/lantern.sqlite and confirm rebuild + update preserve it!
        conn = sqlite3.connect(str(work / "lantern.sqlite"))
        try:
            REV.merge_reviews(
                conn,
                [
                    {
                        "id": "keep-me",
                        "target": "file:src/main.py",
                        "status": "question",
                        "body": "Must survive rebuild and update",
                        "updated_at": "2026-03-01T00:00:00Z",
                    }
                ],
            )
            conn.commit()
        finally:
            conn.close()

        rc_upd, _, _ = _capture_cli(["update", str(self.repo), "--level", "0"], env=env)
        self.assertEqual(rc_upd, 0)
        conn2 = sqlite3.connect(str(work / "lantern.sqlite"))
        try:
            ids = {r["id"] for r in REV.read_reviews(conn2)}
        finally:
            conn2.close()
        self.assertIn("keep-me", ids)

        # Dual-mode conflict detection
        with self.assertRaises(SystemExit):
            _capture_cli(["build", str(self.repo), "--db", str(work / "lantern.sqlite")], env=env)

    def test_doctor_config_and_help_topics(self) -> None:
        env = {"LANTERN_CONFIG": self.global_cfg, "LANTERN_LLM": ""}

        rc, out, _ = _capture_cli(["--help"], env=env)
        self.assertEqual(rc, 0)
        self.assertIn("Everyday commands:", out)
        self.assertNotIn("Low-level plumbing commands", out)

        rc_all, out_all, _ = _capture_cli(["--help-all"], env=env)
        self.assertEqual(rc_all, 0)
        self.assertIn("Low-level plumbing commands", out_all)

        rc_llm, out_llm, _ = _capture_cli(["help", "llm"], env=env)
        self.assertEqual(rc_llm, 0)
        self.assertIn("ollama:qwen2.5-coder:14b", out_llm)
        self.assertIn("openrouter", out_llm)

        rc_man, out_man, _ = _capture_cli(["help", "--man"], env=env)
        self.assertEqual(rc_man, 0)
        self.assertIn(".TH LANTERN 1", out_man)

        rc_sub, out_sub, _ = _capture_cli(["help", "build"], env=env)
        self.assertEqual(rc_sub, 0)
        self.assertIn("--estimate", out_sub)

        rc_doc, out_doc, _ = _capture_cli(["doctor", str(self.repo), "--offline", "--json"], env=env)
        self.assertEqual(rc_doc, 0)
        doc = json.loads(out_doc)
        self.assertIn("llms", doc)
        self.assertEqual(doc["repo"]["languages"], ["python"])

        rc_init, _, _ = _capture_cli(["config", str(self.repo), "--init"], env=env)
        self.assertEqual(rc_init, 0)
        self.assertTrue((self.repo / "lantern.toml").is_file())

        rc_ginit, _, _ = _capture_cli(["config", "--init-global"], env=env)
        self.assertEqual(rc_ginit, 0)
        self.assertTrue(os.path.isfile(self.global_cfg))

    def test_cli_llm_backends_missing_binary_raises_llm_error(self) -> None:
        from lantern.generate.llm import GeminiCLIBackend, LLMError, OpenCodeCLIBackend, _extract_json

        for cls in (OpenCodeCLIBackend, GeminiCLIBackend):
            backend = cls(binary="definitely-nonexistent-lantern-binary-xyz")
            with self.assertRaises(LLMError):
                backend.call("sys", "prompt", {"type": "object"})

        # Trailing text or duplicate JSON objects should still extract the first valid object
        self.assertEqual(_extract_json('{"ok": true}\n{"extra": 1}'), {"ok": True})
        self.assertEqual(_extract_json('Here is JSON: {"ok": 2} trailing {brace}'), {"ok": 2})


if __name__ == "__main__":
    unittest.main()
