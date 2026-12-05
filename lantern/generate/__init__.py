"""Deterministic knowledge generation driver (lantern generate).

Lantern owns the entire control flow, graph analysis, evidence slicing, schema validation,
caching and retry limits. The LLM is polled only with stateless, self-contained queries that
return strict JSON; no general exploration, shell access or subagent spawning is needed.
The user chooses the exploration depth (--level 0..4) and optional scope (--only).
"""

from lantern.generate.driver import LEVELS, plan_generation, run_generation

__all__ = ["LEVELS", "plan_generation", "run_generation"]
