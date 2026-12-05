"""User-configurable parameters for lantern generate (defaults, lantern.toml [generate], CLI overrides).

Every heuristic parameter (small-file threshold, documented-file ratios, sublinear opaque-sampling
formula, multi-role detection thresholds, edge-budget caps, multi-stage reduce thresholds, backend
limits, and summarizer backend) is exposed here so users can tune them without editing Lantern's code.
"""

GENERATE_DEFAULTS = {
    # File regime classification
    "small_file_lines": 80,            # code_lines <= this: 'small' regime (send full file text)
    "doc_symbol_ratio": 0.5,           # documented public/defined symbols >= this (with leading comment) -> 'documented'
    "doc_comment_ratio": 0.20,         # OR signal comment_lines / code_lines >= this (with leading comment) -> 'documented'
    "doc_verify_lines": 30,            # code verification slice appended to 'documented' packets (additive to comment budget)
    # Sublinear opaque-file sampling: budget = min(sample_max_lines, sample_base_lines + int(sample_sqrt_coeff * sqrt(lines)))
    "sample_base_lines": 30,
    "sample_sqrt_coeff": 3.0,
    "sample_max_lines": 140,
    "sample_strata": 3,                # number of interior positional bands sampled between start and end
    # Multi-role ("grab-bag") file detection
    "multi_role_min_funcs": 4,         # minimum defined functions inside a file to test cohesion
    "multi_role_min_caller_clusters": 3,  # distinct external caller clusters across disconnected internal groups
    # Parsimonious symbol+type enrichment budgets
    "file_call_tokens": 80,            # token cap per file for specificity-ranked callers/callees
    "card_edge_tokens": 80,            # token cap per card for specificity-ranked calls/called_by cards
    "edge_mass": 0.70,                 # cumulative specificity mass retained (with min_k=2 floor)
    # Batching & hierarchy
    "batch_tokens": 14000,             # Level 3 (file + symbol notes with source)
    "batch_files": 8,
    "file_note_batch_tokens": 14000,   # Level 2 (metadata-only file notes)
    "file_note_batch_files": 24,
    "descriptor_batch_tokens": 24000,  # Level 1 4-regime file descriptors
    "descriptor_batch_files": 24,
    "card_batch_tokens": 8000,
    "card_batch_groups": 6,
    "map_reduce_threshold": 250,       # gated on len(core_atoms) (excluding tests and generated files)
    # Top-down multi-stage reduce (Pass B)
    "reduce_max_cards": 80,            # max cards for flat-leaf reduce (auto-scaled under small llm_context_tokens)
    "reduce_batch_cards": 35,          # Pass 2 classification max cards per batch
    "reduce_batch_tokens": 10000,      # Pass 2 classification token budget per batch
    "skeleton_max_tokens": 16000,      # Pass 1 global skeleton input token budget
    "reduce_max_depth": 4,             # matches Lantern's depth_max=4 below system
    "leaf_max_files": 40,              # matches prepare/checks.py Gate 2 files_max=40 per leaf
    # Backend & context limits
    "llm_timeout": 240,                # per-call timeout in seconds
    "llm_max_tokens": 8192,            # max output tokens for API / OpenAI-compat backends
    "llm_context_tokens": 0,           # 0 = use standard budgets; >0 (e.g. 8192) auto-scales batch budgets idempotently
    # Summarizer stage (runs on tier='fast' or a dedicated local/cheap backend)
    "use_descriptors": True,
    "summarizer_backend": "",          # empty = reuse main backend at tier='fast'
    "summarizer_model": "",            # empty = reuse backend.model_fast
    "summarizer_base_url": "",         # optional e.g. http://localhost:11434/v1 for local Ollama/vLLM
    "summarizer_api_key_env": "",      # optional env var name for OpenAI-compatible providers
    "summarizer_cmd": "",              # optional command when summarizer_backend == 'cmd'
}

_CTX_SCALED_TOKEN_KEYS = (
    "batch_tokens",
    "file_note_batch_tokens",
    "descriptor_batch_tokens",
    "card_batch_tokens",
    "reduce_batch_tokens",
    "skeleton_max_tokens",
)
_REFERENCE_INPUT_BUDGET = 24000.0


def resolve_generate_settings(cfg=None, overrides=None):
    """Merge GENERATE_DEFAULTS <- cfg.generate ([generate] in lantern.toml) <- CLI overrides (ignoring None).

    When ``llm_context_tokens > 0`` is configured, any batch token budget not explicitly overridden
    is scaled idempotently from ``GENERATE_DEFAULTS`` so small-context local models (8k-32k) fit safely.
    """
    out = dict(GENERATE_DEFAULTS)
    explicit = set()
    if cfg and isinstance(getattr(cfg, "generate", None), dict):
        unknown = sorted(set(cfg.generate) - set(GENERATE_DEFAULTS))
        if unknown:
            raise ValueError(f"lantern.toml [generate]: unknown keys {unknown}")
        for k, v in cfg.generate.items():
            if v is not None:
                out[k] = v
                explicit.add(k)
    if overrides:
        for k, v in overrides.items():
            if v is not None and k in out:
                out[k] = v
                explicit.add(k)

    # Idempotent context-window auto-scaling for local/small-context models
    ctx_toks = int(out["llm_context_tokens"] or 0)
    if ctx_toks > 0:
        if ctx_toks < 2048:
            raise ValueError("llm_context_tokens must be 0 or >= 2048")
        out_reserve = min(int(out["llm_max_tokens"]), max(1024, ctx_toks // 4))
        if "llm_max_tokens" not in explicit or int(out["llm_max_tokens"]) > out_reserve:
            out["llm_max_tokens"] = out_reserve
        sys_reserve = min(1500, ctx_toks // 5)
        avail = max(1024, ctx_toks - out_reserve - sys_reserve)
        scale = min(1.0, avail / _REFERENCE_INPUT_BUDGET)
        for k in _CTX_SCALED_TOKEN_KEYS:
            if k not in explicit:
                out[k] = max(1024, min(avail, int(GENERATE_DEFAULTS[k] * scale)))
        if "reduce_max_cards" not in explicit:
            out["reduce_max_cards"] = max(12, int(GENERATE_DEFAULTS["reduce_max_cards"] * scale))
        if "reduce_batch_cards" not in explicit:
            out["reduce_batch_cards"] = max(8, int(GENERATE_DEFAULTS["reduce_batch_cards"] * scale))

    # Validate numeric bounds
    if out["small_file_lines"] < 0:
        raise ValueError("small_file_lines must be >= 0")
    if not (0.0 <= out["doc_symbol_ratio"] <= 1.0):
        raise ValueError("doc_symbol_ratio must be between 0.0 and 1.0")
    if not (0.0 <= out["doc_comment_ratio"] <= 5.0):
        raise ValueError("doc_comment_ratio must be >= 0.0")
    if out["doc_verify_lines"] < 0:
        raise ValueError("doc_verify_lines must be >= 0")
    if out["sample_base_lines"] < 4 or out["sample_max_lines"] < out["sample_base_lines"]:
        raise ValueError("sample_max_lines must be >= sample_base_lines >= 4")
    if out["sample_sqrt_coeff"] < 0:
        raise ValueError("sample_sqrt_coeff must be >= 0")
    if out["sample_strata"] < 1:
        raise ValueError("sample_strata must be >= 1")
    if not (0.1 <= float(out["edge_mass"]) <= 1.0):
        raise ValueError("edge_mass must be between 0.1 and 1.0")
    if out["file_call_tokens"] < 0 or out["card_edge_tokens"] < 0:
        raise ValueError("file_call_tokens and card_edge_tokens must be >= 0")
    if out["reduce_max_cards"] < 4:
        raise ValueError("reduce_max_cards must be >= 4")
    if out["reduce_batch_cards"] < 2:
        raise ValueError("reduce_batch_cards must be >= 2")
    if out["reduce_batch_tokens"] < 512 or out["skeleton_max_tokens"] < 512:
        raise ValueError("reduce_batch_tokens and skeleton_max_tokens must be >= 512")
    if out["reduce_max_depth"] < 2:
        raise ValueError("reduce_max_depth must be >= 2")
    if out["leaf_max_files"] < 5:
        raise ValueError("leaf_max_files must be >= 5")
    if out["llm_timeout"] < 5:
        raise ValueError("llm_timeout must be >= 5")
    if out["llm_max_tokens"] < 256:
        raise ValueError("llm_max_tokens must be >= 256")
    return out
