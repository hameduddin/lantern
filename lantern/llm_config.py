"""Unified LLM provider registry, user-global config, spec parser, and environment prober.

Precedence for LLM selection:
  1. Explicit CLI flag (--llm / --backend)
  2. LANTERN_LLM environment variable
  3. Repository lantern.toml [llm] section
  4. User-global config (~/.config/lantern/config.toml, honoring XDG_CONFIG_HOME / LANTERN_CONFIG)
  5. Auto-detection (installed CLI agents -> running local LLM servers -> present cloud API keys)
"""

from __future__ import annotations

import json
import os
import shutil
import tomllib
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit, urlunsplit


@dataclass(frozen=True)
class ProviderSpec:
    id: str                      # user-facing short id (e.g. "claude", "openrouter", "ollama")
    backend_name: str            # canonical name passed to generate.llm.make_backend (preserves cache keys)
    label: str                   # human-readable name
    category: str                # "cli" | "local" | "api" | "cmd"
    aliases: tuple[str, ...] = ()
    default_high: str = ""
    default_fast: str = ""
    base_url: str = ""
    api_key_env: str = ""
    require_api_key: bool = False
    binary: str = ""
    probe_url: str = ""
    assist_harness: str = ""     # "claude" | "opencode" | "acp" | "openai-compat" | ""
    assist_acp_cmd: str = ""     # e.g. "codex --acp"


PROVIDERS: tuple[ProviderSpec, ...] = (
    # Local CLI agents (reuse existing subscriptions)
    ProviderSpec(
        id="claude", backend_name="claude-cli", label="Claude Code CLI (claude)", category="cli",
        aliases=("claude-cli", "claude-code"), default_high="sonnet", default_fast="haiku",
        binary="claude", assist_harness="claude",
    ),
    ProviderSpec(
        id="codex", backend_name="codex-cli", label="Codex CLI (codex)", category="cli",
        aliases=("codex-cli",), default_high="", default_fast="",
        binary="codex", assist_harness="acp", assist_acp_cmd="codex --acp",
    ),
    ProviderSpec(
        id="gemini-cli", backend_name="gemini-cli", label="Gemini CLI (gemini)", category="cli",
        aliases=(), default_high="", default_fast="",
        binary="gemini", assist_harness="acp", assist_acp_cmd="gemini --experimental-acp",
    ),
    ProviderSpec(
        id="agy", backend_name="agy-cli", label="Antigravity CLI (agy)", category="cli",
        aliases=("agy-cli",), default_high="gemini-4-carbon-medium", default_fast="gemini-4-hydrogen-low",
        binary="agy", assist_harness="acp", assist_acp_cmd="agy acp",
    ),
    ProviderSpec(
        id="opencode", backend_name="opencode", label="OpenCode (opencode)", category="cli",
        aliases=("opencode-cli",), default_high="", default_fast="",
        binary="opencode", probe_url="http://127.0.0.1:4096/global/health", assist_harness="opencode",
    ),
    # Local desktop model servers (offline HTTP)
    ProviderSpec(
        id="ollama", backend_name="ollama", label="Ollama (127.0.0.1:11434)", category="local",
        aliases=(), default_high="", default_fast="",
        base_url="http://127.0.0.1:11434/v1", probe_url="http://127.0.0.1:11434/v1/models",
        require_api_key=False, assist_harness="openai-compat",
    ),
    ProviderSpec(
        id="lmstudio", backend_name="lmstudio", label="LM Studio (127.0.0.1:1234)", category="local",
        aliases=("lm-studio",), default_high="", default_fast="",
        base_url="http://127.0.0.1:1234/v1", probe_url="http://127.0.0.1:1234/v1/models",
        require_api_key=False, assist_harness="openai-compat",
    ),
    # Cloud APIs
    ProviderSpec(
        id="openrouter", backend_name="openrouter", label="OpenRouter API", category="api",
        aliases=("openrouter-api",), default_high="openrouter/free", default_fast="openrouter/free",
        base_url="https://openrouter.ai/api/v1", api_key_env="OPENROUTER_API_KEY",
        require_api_key=True, assist_harness="openai-compat",
    ),
    ProviderSpec(
        id="anthropic", backend_name="anthropic-api", label="Anthropic API", category="api",
        aliases=("anthropic-api",), default_high="claude-sonnet-4-5", default_fast="claude-haiku-4-5",
        api_key_env="ANTHROPIC_API_KEY", require_api_key=True, assist_harness="",
    ),
    ProviderSpec(
        id="openai", backend_name="openai", label="OpenAI API", category="api",
        aliases=("openai-api", "openai-compat"), default_high="gpt-4.1", default_fast="gpt-4.1-mini",
        base_url="https://api.openai.com/v1", api_key_env="OPENAI_API_KEY",
        require_api_key=True, assist_harness="openai-compat",
    ),
    ProviderSpec(
        id="gemini", backend_name="gemini-api", label="Gemini API", category="api",
        aliases=("gemini-api",), default_high="gemini-2.5-pro", default_fast="gemini-2.5-flash",
        api_key_env="GEMINI_API_KEY", require_api_key=True, assist_harness="",
    ),
    ProviderSpec(
        id="deepseek", backend_name="deepseek", label="DeepSeek API", category="api",
        aliases=("deepseek-api",), default_high="deepseek-chat", default_fast="deepseek-chat",
        base_url="https://api.deepseek.com/v1", api_key_env="DEEPSEEK_API_KEY",
        require_api_key=True, assist_harness="openai-compat",
    ),
    # Custom shell command
    ProviderSpec(
        id="cmd", backend_name="cmd", label="Custom shell command", category="cmd",
        aliases=(), default_high="", default_fast="",
    ),
)

PROVIDER_BY_KEY: dict[str, ProviderSpec] = {}
for _p in PROVIDERS:
    PROVIDER_BY_KEY[_p.id] = _p
    PROVIDER_BY_KEY[_p.backend_name] = _p
    for _a in _p.aliases:
        PROVIDER_BY_KEY[_a] = _p


@dataclass
class ResolvedLLM:
    provider_id: str        # e.g. "claude", "ollama", "openrouter", "openai-compat", "cmd", "none"
    backend_name: str       # canonical generate.llm.make_backend name
    label: str
    category: str           # "cli" | "local" | "api" | "cmd" | "none"
    model_high: str | None = None
    model_fast: str | None = None
    base_url: str | None = None
    api_key_env: str | None = None
    cmd: str | None = None
    source: str = "auto"    # "cli" | "env" | "repo-config" | "global-config" | "auto" | "none"
    assist_harness: str = ""
    assist_acp_cmd: str = ""

    def display(self) -> str:
        if self.provider_id == "none":
            return "none (offline deterministic)"
        models = []
        if self.model_high:
            models.append(self.model_high)
        if self.model_fast and self.model_fast != self.model_high:
            models.append(self.model_fast)
        ms = f" [{' / '.join(models)}]" if models else ""
        return f"{self.label}{ms}"


def user_config_path() -> str:
    """Return path to user-global Lantern config (honors LANTERN_CONFIG and XDG_CONFIG_HOME)."""
    explicit = os.environ.get("LANTERN_CONFIG")
    if explicit:
        return os.path.expanduser(explicit)
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = os.path.expanduser(xdg) if xdg else os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "lantern", "config.toml")


def load_user_config() -> dict[str, Any]:
    """Load user-global ~/.config/lantern/config.toml if present; returns dict (never exits)."""
    p = user_config_path()
    if not os.path.isfile(p):
        return {}
    try:
        with open(p, "rb") as f:
            data = tomllib.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def _probe_models_url(url: str, timeout: float = 0.6) -> list[str]:
    """Return model ids from an OpenAI-compatible /v1/models endpoint, or [] if offline."""
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return []
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except (urllib.error.URLError, OSError, ValueError):
        return []
    items = data.get("data") or data.get("models") or []
    out = []
    for it in items:
        if isinstance(it, dict):
            mid = it.get("id") or it.get("name")
            if mid:
                out.append(str(mid))
    return out


def _find_cli_binary(binary: str) -> str | None:
    if not binary:
        return None
    found = shutil.which(binary)
    if found:
        return found
    home = os.path.expanduser("~")
    for d in (
        os.path.join(home, ".local", "bin"),
        os.path.join(home, ".gemini", "antigravity-cli", "bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
    ):
        cand = os.path.join(d, binary)
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def _probe_ok(url: str, timeout: float = 0.5) -> bool:
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except (urllib.error.URLError, OSError):
        return False


def probe_all_llms(check_network: bool = True) -> list[dict[str, Any]]:
    """Probe installed CLI agents, running local LLM servers, and configured cloud API keys.

    Never exposes raw API key values.
    """
    results: list[dict[str, Any]] = []
    for p in PROVIDERS:
        if p.category == "cmd":
            continue
        entry: dict[str, Any] = {
            "id": p.id,
            "backend_name": p.backend_name,
            "label": p.label,
            "category": p.category,
            "available": False,
            "detail": "",
            "models": [],
        }
        if p.category == "cli":
            found = _find_cli_binary(p.binary) if p.binary else None
            if found:
                entry["available"] = True
                entry["detail"] = found
            elif check_network and p.probe_url and _probe_ok(p.probe_url):
                entry["available"] = True
                entry["detail"] = p.probe_url
            else:
                entry["detail"] = f"{p.binary} not on PATH"
        elif p.category == "local":
            if check_network and p.probe_url:
                models = _probe_models_url(p.probe_url)
                entry["models"] = models
                if models:
                    entry["available"] = True
                    entry["detail"] = f"{len(models)} model(s): {', '.join(models[:3])}"
                else:
                    entry["detail"] = "not running (or no models loaded)"
            else:
                entry["detail"] = "skipped"
        elif p.category == "api":
            has_key = bool(p.api_key_env and os.environ.get(p.api_key_env))
            entry["available"] = has_key
            entry["detail"] = f"{p.api_key_env} set" if has_key else f"{p.api_key_env} not set"
        results.append(entry)
    return results


def _normalize_openai_base_url(url: str) -> str:
    u = url.strip().rstrip("/")
    if u.endswith("/chat/completions"):
        u = u[: -len("/chat/completions")].rstrip("/")
    return u


def parse_llm_spec(
    spec: str,
    *,
    model_high: str | None = None,
    model_fast: str | None = None,
    base_url: str | None = None,
    api_key_env: str | None = None,
    cmd: str | None = None,
    source: str = "cli",
) -> ResolvedLLM:
    """Parse a unified --llm spec such as 'claude:opus', 'ollama:qwen2.5-coder:14b', 'openrouter',
    'http://127.0.0.1:8080/v1@my-model', 'cmd:my-script', 'auto', or 'none'."""
    raw = (spec or "").strip()
    low = raw.lower()
    if low in ("", "none"):
        return ResolvedLLM(provider_id="none", backend_name="none", label="none", category="none", source=source)
    if low == "auto":
        return resolve_auto_llm(
            model_high=model_high, model_fast=model_fast, base_url=base_url,
            api_key_env=api_key_env, cmd=cmd, source=source,
        )

    # Custom shell command: "cmd:<command>"
    if low.startswith("cmd:"):
        shell_cmd = raw[4:].strip()
        return ResolvedLLM(
            provider_id="cmd", backend_name="cmd", label="Custom shell command", category="cmd",
            model_high=model_high, model_fast=model_fast, cmd=shell_cmd or cmd, source=source,
        )

    # Custom HTTP(S) OpenAI-compatible URL: "http(s)://host[:port]/path[@model]"
    if low.startswith(("http://", "https://")):
        parts = urlsplit(raw)
        path = parts.path or ""
        inline_model = None
        if "@" in path:
            path, inline_model = path.rsplit("@", 1)
            inline_model = inline_model.strip() or None
        clean_url = _normalize_openai_base_url(
            urlunsplit((parts.scheme, parts.netloc, path, parts.query, ""))
        )
        mh = model_high or inline_model
        mf = model_fast or inline_model
        return ResolvedLLM(
            provider_id="openai-compat", backend_name="openai-compat",
            label=f"OpenAI-compatible ({parts.netloc})", category="local",
            model_high=mh, model_fast=mf, base_url=clean_url,
            api_key_env=api_key_env, source=source, assist_harness="openai-compat",
        )

    # Provider or provider:model (split only on FIRST colon so ollama:qwen2.5-coder:14b works!)
    if ":" in raw:
        head, tail = raw.split(":", 1)
        head_low = head.strip().lower()
        prov = PROVIDER_BY_KEY.get(head_low)
        inline_model = tail.strip() or None
    else:
        head_low = low
        prov = PROVIDER_BY_KEY.get(low)
        inline_model = None

    if prov is None:
        known = ", ".join(p.id for p in PROVIDERS)
        raise ValueError(
            f"unknown LLM spec {raw!r}; expected auto, none, a URL, cmd:<command>, "
            f"or <provider>[:<model>] where provider is one of: {known}"
        )

    if prov.id == "cmd":
        return ResolvedLLM(
            provider_id="cmd", backend_name="cmd", label=prov.label, category="cmd",
            model_high=model_high or inline_model, model_fast=model_fast or inline_model,
            cmd=cmd, source=source,
        )

    is_compat_alias = head_low == "openai-compat"
    # Explicit inline model wins over defaults; CLI --model-high/--model-fast override inline
    if is_compat_alias:
        mh = model_high or inline_model or None
        mf = model_fast or inline_model or None
        eff_url = _normalize_openai_base_url(base_url) if base_url else None
        backend_name = "openai-compat"
        provider_id = "openai-compat"
    else:
        mh = model_high or inline_model or (prov.default_high or None)
        mf = model_fast or inline_model or (prov.default_fast or None)
        eff_url = _normalize_openai_base_url(base_url) if base_url else (prov.base_url or None)
        backend_name = prov.backend_name
        provider_id = prov.id
    eff_env = api_key_env or (prov.api_key_env or None)

    # For bare ollama / lmstudio with no explicit model, pick the first loaded model if server is up
    if prov.category == "local" and not mh and not mf and prov.probe_url:
        models = _probe_models_url(prov.probe_url)
        if models:
            mh = mf = models[0]

    return ResolvedLLM(
        provider_id=provider_id,
        backend_name=backend_name,
        label=prov.label,
        category=prov.category,
        model_high=mh,
        model_fast=mf,
        base_url=eff_url,
        api_key_env=eff_env,
        cmd=cmd,
        source=source,
        assist_harness=prov.assist_harness,
        assist_acp_cmd=prov.assist_acp_cmd,
    )


def resolve_auto_llm(
    *,
    model_high: str | None = None,
    model_fast: str | None = None,
    base_url: str | None = None,
    api_key_env: str | None = None,
    cmd: str | None = None,
    source: str = "auto",
    check_network: bool = True,
) -> ResolvedLLM:
    """Pick the first available LLM (installed CLI -> local server -> cloud API key), or 'none'."""
    for item in probe_all_llms(check_network=check_network):
        if not item["available"]:
            continue
        prov = PROVIDER_BY_KEY[item["id"]]
        mh = model_high or (item["models"][0] if item["models"] else (prov.default_high or None))
        mf = model_fast or (item["models"][0] if item["models"] else (prov.default_fast or None))
        return ResolvedLLM(
            provider_id=prov.id,
            backend_name=prov.backend_name,
            label=prov.label,
            category=prov.category,
            model_high=mh,
            model_fast=mf,
            base_url=_normalize_openai_base_url(base_url) if base_url else (prov.base_url or None),
            api_key_env=api_key_env or (prov.api_key_env or None),
            cmd=cmd,
            source=source,
            assist_harness=prov.assist_harness,
            assist_acp_cmd=prov.assist_acp_cmd,
        )
    return ResolvedLLM(provider_id="none", backend_name="none", label="none", category="none", source=source)


def resolve_llm(
    *,
    cli_llm: str | None = None,
    cli_backend: str | None = None,
    cli_llm_fast: str | None = None,
    model_high: str | None = None,
    model_fast: str | None = None,
    base_url: str | None = None,
    api_key_env: str | None = None,
    cmd: str | None = None,
    repo_cfg: Any = None,
    check_network: bool = True,
) -> ResolvedLLM:
    """Resolve effective LLM using full precedence:
    CLI (--llm / --backend) > LANTERN_LLM env > repo lantern.toml [llm] > global config.toml [llm] > auto.
    """
    global_cfg = load_user_config()
    g_llm = global_cfg.get("llm") if isinstance(global_cfg.get("llm"), dict) else {}
    r_llm = getattr(repo_cfg, "llm", None) if repo_cfg is not None else None
    r_llm = r_llm if isinstance(r_llm, dict) else {}

    # Determine primary spec and source first so lower-precedence config never leaks across providers
    env_llm = (os.environ.get("LANTERN_LLM") or "").strip()
    if cli_llm:
        spec, src, cfg_tier = cli_llm, "cli", {}
    elif cli_backend:
        spec, src, cfg_tier = cli_backend, "cli", {}
    elif env_llm:
        spec, src, cfg_tier = env_llm, "env", {}
    elif r_llm.get("default"):
        spec, src, cfg_tier = str(r_llm["default"]), "repo-config", r_llm
    elif g_llm.get("default"):
        spec, src, cfg_tier = str(g_llm["default"]), "global-config", g_llm
    else:
        spec, src, cfg_tier = "auto", "auto", {**g_llm, **r_llm}

    eff_base_url = base_url or cfg_tier.get("base_url")
    eff_api_env = api_key_env or cfg_tier.get("api_key_env")
    eff_cmd = cmd or cfg_tier.get("cmd")
    eff_mh = model_high or cfg_tier.get("model_high")
    eff_mf = model_fast or cfg_tier.get("model_fast")
    eff_fast_spec = cli_llm_fast or cfg_tier.get("fast")

    if spec.strip().lower() == "auto":
        res = resolve_auto_llm(
            model_high=eff_mh, model_fast=eff_mf, base_url=eff_base_url,
            api_key_env=eff_api_env, cmd=eff_cmd, source=src, check_network=check_network,
        )
    else:
        res = parse_llm_spec(
            spec, model_high=eff_mh, model_fast=eff_mf, base_url=eff_base_url,
            api_key_env=eff_api_env, cmd=eff_cmd, source=src,
        )

    # Apply --llm-fast / [llm].fast only when bare model name or matching provider (never cross-provider)
    if eff_fast_spec and not model_fast and res.provider_id != "none":
        fs = str(eff_fast_spec).strip()
        if ":" in fs:
            fh, ft = fs.split(":", 1)
            fprov = PROVIDER_BY_KEY.get(fh.strip().lower())
            if fprov is not None:
                if fprov.id == res.provider_id or fprov.backend_name == res.backend_name:
                    res.model_fast = ft.strip() or res.model_fast
            else:
                res.model_fast = fs
        elif fs not in PROVIDER_BY_KEY:
            res.model_fast = fs
    return res


def no_llm_hint() -> str:
    return (
        "No LLM backend detected. Connect one in any of these ways:\n"
        "  1. Log in to a local CLI agent: claude, codex, gemini, agy, or opencode\n"
        "  2. Run a local model server: ollama serve (then e.g. --llm ollama:qwen2.5-coder:14b)\n"
        "  3. Export a cloud API key: OPENROUTER_API_KEY, ANTHROPIC_API_KEY, OPENAI_API_KEY, GEMINI_API_KEY, or DEEPSEEK_API_KEY\n"
        "Run 'lantern doctor' to check what is available, or 'lantern help llm' for details."
    )
