"""Stateless LLM backends and content-addressed response cache for lantern generate.

All backends implement one pure function:
    call(system, prompt, schema, tier, model=None) -> (parsed_dict, usage_dict)

No backend grants filesystem, shell or subagent tools. Stdlib only.
"""

import json
import os
import re
import subprocess
import tempfile
import threading
import urllib.error
import urllib.request

from lantern.prepare.util import sha256_json


class LLMError(RuntimeError):
    pass


def _extract_json(text):
    """Parse JSON from a raw model response, tolerating a single fenced ```json block."""
    s = (text or "").strip()
    if not s:
        raise LLMError("empty response from model")
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        pass
    m = re.search(r"```(?:json)?\s*\n(.*?)\n```", s, re.S)
    if m:
        try:
            return json.loads(m.group(1).strip())
        except json.JSONDecodeError:
            pass
    # Fallback: outermost {...}
    a, b = s.find("{"), s.rfind("}")
    if a != -1 and b > a:
        try:
            return json.loads(s[a:b + 1])
        except json.JSONDecodeError as e:
            raise LLMError(f"could not parse JSON response: {e}") from e
    raise LLMError("response did not contain valid JSON")


class ResponseCache:
    """Content-addressed disk cache for stateless LLM query results."""

    def __init__(self, cache_dir):
        self.cache_dir = cache_dir

    def _path(self, key):
        return os.path.join(self.cache_dir, key[:2], key + ".json")

    def key_for(self, kind, system, prompt, schema, backend_name, model):
        return sha256_json({
            "kind": kind,
            "system": system,
            "prompt": prompt,
            "schema": schema,
            "backend": backend_name,
            "model": model or "",
        })

    def has(self, key):
        return bool(self.cache_dir) and os.path.isfile(self._path(key))

    def get(self, key):
        if not self.cache_dir:
            return None
        p = self._path(key)
        if not os.path.isfile(p):
            return None
        try:
            with open(p, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, json.JSONDecodeError):
            return None

    def put(self, key, result, usage):
        if not self.cache_dir:
            return
        p = self._path(key)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"result": result, "usage": usage}, f, indent=1, sort_keys=True, ensure_ascii=False)
        os.replace(tmp, p)


class LLMBackend:
    name = "base"

    def __init__(self, model_high=None, model_fast=None, timeout=180):
        self.model_high = model_high
        self.model_fast = model_fast
        self.timeout = timeout

    def model_for(self, tier):
        return self.model_high if tier == "high" else self.model_fast

    def call(self, system, prompt, schema, tier="fast", model=None):
        raise NotImplementedError


class ClaudeCLIBackend(LLMBackend):
    """Invoke Claude CLI in minimal single-shot, tool-less JSON mode (no exploration, no session saved)."""

    name = "claude-cli"

    def __init__(self, model_high="sonnet", model_fast="haiku", timeout=240, binary="claude"):
        super().__init__(model_high=model_high, model_fast=model_fast, timeout=timeout)
        self.binary = binary
        self._minimal_flags = None
        self._flags_lock = threading.Lock()

    def _detect_minimal_flags(self):
        """Probe supported CLI flags once to strip CLAUDE.md, plugins, hooks, skills, and MCP overhead."""
        if self._minimal_flags is not None:
            return self._minimal_flags
        with self._flags_lock:
            if self._minimal_flags is not None:
                return self._minimal_flags
            flags = []
            try:
                proc = subprocess.run([self.binary, "--help"], text=True, capture_output=True, timeout=15)
                help_text = (proc.stdout or "") + "\n" + (proc.stderr or "")
                for opt in ("--safe-mode", "--disable-slash-commands", "--strict-mcp-config", "--no-chrome"):
                    if opt in help_text:
                        flags.append(opt)
                if "--setting-sources" in help_text:
                    flags.extend(["--setting-sources", ""])
            except (OSError, subprocess.SubprocessError):
                pass
            self._minimal_flags = flags
            return flags

    def call(self, system, prompt, schema, tier="fast", model=None):
        m = model or self.model_for(tier)
        cmd = [
            self.binary, "-p",
            "--output-format", "json",
            "--no-session-persistence",
            "--tools", "",
            *self._detect_minimal_flags(),
            "--system-prompt", system,
            "--json-schema", json.dumps(schema, separators=(",", ":")),
        ]
        if m:
            cmd += ["--model", m]
        try:
            proc = subprocess.run(
                cmd, input=prompt, text=True, capture_output=True,
                cwd=tempfile.gettempdir(), timeout=self.timeout,
            )
        except (OSError, subprocess.SubprocessError) as e:
            raise LLMError(f"claude-cli invocation failed: {e}") from e
        if proc.returncode != 0:
            raise LLMError(f"claude-cli exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()[:400]}")
        env = _extract_json(proc.stdout)
        # claude -p --output-format json wraps structured_output or result
        if isinstance(env, dict) and "structured_output" in env and isinstance(env["structured_output"], dict):
            data = env["structured_output"]
        elif isinstance(env, dict) and "result" in env:
            data = env["result"] if isinstance(env["result"], dict) else _extract_json(str(env["result"]))
        else:
            data = env
        u = (env.get("usage") or {}) if isinstance(env, dict) else {}
        in_toks = (int(u.get("input_tokens") or 0) + int(u.get("cache_read_input_tokens") or 0)
                   + int(u.get("cache_creation_input_tokens") or 0))
        usage = {
            "model": m or self.name,
            "input_tokens": in_toks,
            "output_tokens": int(u.get("output_tokens") or 0),
        }
        return data, usage


class AnthropicAPIBackend(LLMBackend):
    """Direct Anthropic Messages API over stdlib urllib (requires ANTHROPIC_API_KEY)."""

    name = "anthropic-api"

    def __init__(self, model_high="claude-sonnet-4-5", model_fast="claude-haiku-4-5",
                 timeout=180, api_key=None, base_url="https://api.anthropic.com/v1/messages",
                 max_tokens=8192):
        super().__init__(model_high=model_high, model_fast=model_fast, timeout=timeout)
        self.api_key = api_key or os.environ.get("ANTHROPIC_API_KEY") or ""
        self.base_url = base_url
        self.max_tokens = int(max_tokens or 8192)

    def call(self, system, prompt, schema, tier="fast", model=None):
        if not self.api_key:
            raise LLMError("ANTHROPIC_API_KEY is not set")
        m = model or self.model_for(tier)
        body = {
            "model": m,
            "max_tokens": self.max_tokens,
            "system": system + "\nOutput ONLY valid JSON matching this schema:\n" + json.dumps(schema),
            "messages": [{"role": "user", "content": prompt}],
        }
        req = urllib.request.Request(
            self.base_url,
            data=json.dumps(body).encode("utf-8"),
            headers={
                "content-type": "application/json",
                "x-api-key": self.api_key,
                "anthropic-version": "2023-06-01",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, OSError, json.JSONDecodeError) as e:
            raise LLMError(f"anthropic-api request failed: {e}") from e
        text = "".join(c.get("text", "") for c in (raw.get("content") or []) if c.get("type") == "text")
        data = _extract_json(text)
        u = raw.get("usage") or {}
        return data, {
            "model": raw.get("model") or m,
            "input_tokens": int(u.get("input_tokens") or 0),
            "output_tokens": int(u.get("output_tokens") or 0),
        }


class OpenAICompatBackend(LLMBackend):
    """OpenAI-compatible /v1/chat/completions endpoint (OpenAI/ChatGPT, DeepSeek, Ollama, vLLM, LiteLLM)."""

    name = "openai-compat"

    def __init__(self, model_high="gpt-4.1", model_fast="gpt-4.1-mini",
                 timeout=180, api_key=None, api_key_env="OPENAI_API_KEY", base_url=None,
                 backend_name="openai-compat", max_tokens=8192):
        super().__init__(model_high=model_high, model_fast=model_fast, timeout=timeout)
        self.name = backend_name
        self.api_key_env = api_key_env or "OPENAI_API_KEY"
        self.api_key = api_key if api_key is not None else (os.environ.get(self.api_key_env) or "")
        self.base_url = (base_url or os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
        self.max_tokens = int(max_tokens or 8192)

    def call(self, system, prompt, schema, tier="fast", model=None):
        m = model or self.model_for(tier)
        body = {
            "model": m,
            "max_tokens": self.max_tokens,
            "messages": [
                {"role": "system", "content": system + "\nReturn JSON matching schema:\n" + json.dumps(schema)},
                {"role": "user", "content": prompt},
            ],
            "response_format": {"type": "json_object"},
        }
        headers = {"content-type": "application/json"}
        if self.api_key:
            headers["authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, OSError, json.JSONDecodeError) as e:
            raise LLMError(f"openai-compat request failed: {e}") from e
        text = (((raw.get("choices") or [{}])[0].get("message") or {}).get("content")) or ""
        data = _extract_json(text)
        u = raw.get("usage") or {}
        return data, {
            "model": raw.get("model") or m,
            "input_tokens": int(u.get("prompt_tokens") or 0),
            "output_tokens": int(u.get("completion_tokens") or 0),
        }


class GeminiAPIBackend(LLMBackend):
    """Gemini generateContent API over stdlib urllib (requires GEMINI_API_KEY)."""

    name = "gemini-api"

    def __init__(self, model_high="gemini-2.5-pro", model_fast="gemini-2.5-flash",
                 timeout=180, api_key=None, max_tokens=8192):
        super().__init__(model_high=model_high, model_fast=model_fast, timeout=timeout)
        self.api_key = api_key or os.environ.get("GEMINI_API_KEY") or ""
        self.max_tokens = int(max_tokens or 8192)

    def call(self, system, prompt, schema, tier="fast", model=None):
        if not self.api_key:
            raise LLMError("GEMINI_API_KEY is not set")
        m = model or self.model_for(tier)
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent?key={self.api_key}"
        body = {
            "system_instruction": {"parts": [{"text": system + "\nReturn JSON matching schema:\n" + json.dumps(schema)}]},
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json", "maxOutputTokens": self.max_tokens},
        }
        req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"),
                                     headers={"content-type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, OSError, json.JSONDecodeError) as e:
            raise LLMError(f"gemini-api request failed: {e}") from e
        parts = ((((raw.get("candidates") or [{}])[0].get("content") or {}).get("parts")) or [])
        text = "".join(p.get("text", "") for p in parts)
        data = _extract_json(text)
        u = raw.get("usageMetadata") or {}
        return data, {
            "model": m,
            "input_tokens": int(u.get("promptTokenCount") or 0),
            "output_tokens": int(u.get("candidatesTokenCount") or 0),
        }


class AgyCLIBackend(LLMBackend):
    """Calls the local `agy` CLI in stateless non-interactive print mode with JSON schema enforcement."""

    name = "agy-cli"

    def __init__(self, model_high="gemini-4-carbon-medium", model_fast="gemini-4-hydrogen-low",
                 timeout=240, binary="agy"):
        super().__init__(model_high=model_high, model_fast=model_fast, timeout=timeout)
        self.binary = binary

    def call(self, system, prompt, schema, tier="fast", model=None):
        m = model or self.model_for(tier)
        full_prompt = (
            f"{system}\n\n"
            "Do not invoke any tools. Respond directly with valid JSON matching the required schema.\n\n"
            f"{prompt}"
        )
        schema_path = None
        try:
            with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as sf:
                json.dump(schema, sf, separators=(",", ":"))
                schema_path = sf.name
            cmd = [
                self.binary,
                "--output-format", "json",
                "--disable-slash-commands",
                "--json-schema", schema_path,
            ]
            if m:
                cmd += ["--model", m]
            cmd += ["-p", full_prompt]
            proc = subprocess.run(
                cmd, text=True, capture_output=True,
                cwd=tempfile.gettempdir(), timeout=self.timeout,
            )
        except (OSError, subprocess.SubprocessError) as e:
            raise LLMError(f"agy-cli invocation failed: {e}") from e
        finally:
            if schema_path:
                try:
                    os.unlink(schema_path)
                except OSError:
                    pass
        if proc.returncode != 0:
            raise LLMError(f"agy-cli exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()[:400]}")
        env = _extract_json(proc.stdout)
        if isinstance(env, dict) and env.get("status") == "ERROR":
            raise LLMError(f"agy-cli error: {str(env.get('error') or '')[:400]}")
        if isinstance(env, dict) and isinstance(env.get("structured_output"), dict):
            data = env["structured_output"]
        elif isinstance(env, dict) and "response" in env:
            data = env["response"] if isinstance(env["response"], dict) else _extract_json(str(env["response"]))
        else:
            data = env
        u = (env.get("usage") or {}) if isinstance(env, dict) else {}
        usage = {
            "model": m or self.name,
            "input_tokens": int(u.get("input_tokens") or 0),
            "output_tokens": int(u.get("output_tokens") or 0),
        }
        return data, usage


class CommandBackend(LLMBackend):
    """Generic subprocess adapter: sends {system, prompt, schema, tier, model} JSON on stdin, reads JSON on stdout."""

    name = "cmd"

    def __init__(self, command, model_high=None, model_fast=None, timeout=240):
        super().__init__(model_high=model_high, model_fast=model_fast, timeout=timeout)
        self.command = command

    def call(self, system, prompt, schema, tier="fast", model=None):
        if not self.command:
            raise LLMError("--backend cmd requires --cmd")
        m = model or self.model_for(tier)
        payload = json.dumps({"system": system, "prompt": prompt, "schema": schema, "tier": tier, "model": m})
        try:
            proc = subprocess.run(self.command, shell=True, input=payload, text=True,
                                  capture_output=True, timeout=self.timeout)
        except (OSError, subprocess.SubprocessError) as e:
            raise LLMError(f"cmd backend failed: {e}") from e
        if proc.returncode != 0:
            raise LLMError(f"cmd backend exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()[:400]}")
        data = _extract_json(proc.stdout)
        return data, {"model": m or "cmd", "input_tokens": 0, "output_tokens": 0}


def make_backend(name, model_high=None, model_fast=None, cmd=None, base_url=None,
                 api_key_env=None, timeout=240, max_tokens=8192):
    """Instantiate a backend by name (claude-cli, agy-cli, anthropic-api, openai, deepseek, gemini-api, openai-compat, cmd)."""
    if name in (None, "none"):
        return None
    if name == "claude-cli":
        return ClaudeCLIBackend(model_high=model_high or "sonnet", model_fast=model_fast or "haiku", timeout=timeout)
    if name == "agy-cli":
        return AgyCLIBackend(model_high=model_high or "gemini-4-carbon-medium",
                             model_fast=model_fast or "gemini-4-hydrogen-low", timeout=timeout)
    if name == "anthropic-api":
        return AnthropicAPIBackend(model_high=model_high or "claude-sonnet-4-5",
                                   model_fast=model_fast or "claude-haiku-4-5",
                                   timeout=timeout, max_tokens=max_tokens)
    if name in ("openai", "openai-compat"):
        return OpenAICompatBackend(model_high=model_high or "gpt-4.1", model_fast=model_fast or "gpt-4.1-mini",
                                   timeout=timeout, api_key_env=api_key_env or "OPENAI_API_KEY",
                                   base_url=base_url, backend_name=name, max_tokens=max_tokens)
    if name == "deepseek":
        return OpenAICompatBackend(model_high=model_high or "deepseek-chat",
                                   model_fast=model_fast or "deepseek-chat",
                                   timeout=timeout, api_key_env=api_key_env or "DEEPSEEK_API_KEY",
                                   base_url=base_url or "https://api.deepseek.com/v1",
                                   backend_name="deepseek", max_tokens=max_tokens)
    if name in ("gemini", "gemini-api"):
        return GeminiAPIBackend(model_high=model_high or "gemini-2.5-pro", model_fast=model_fast or "gemini-2.5-flash",
                                timeout=timeout, max_tokens=max_tokens)
    if name == "cmd":
        return CommandBackend(cmd, model_high=model_high, model_fast=model_fast, timeout=timeout)
    raise ValueError(f"unknown backend: {name!r}")
