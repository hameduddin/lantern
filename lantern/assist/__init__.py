"""Lantern Assist: local AI bridge, budgeted 5-tier context builder, and harness drivers."""

from lantern.assist.context import ContextBuilder, estimate_tokens
from lantern.assist.harnesses import (
    VALID_ACTION_TYPES,
    ACPHarness,
    BaseHarness,
    ClaudeStreamHarness,
    OpenCodeHarness,
    extract_actions,
    probe_local_harnesses,
    select_harness,
)
from lantern.assist.server import AssistHTTPServer, create_server, run_assist_server

__all__ = [
    "VALID_ACTION_TYPES",
    "ACPHarness",
    "AssistHTTPServer",
    "BaseHarness",
    "ClaudeStreamHarness",
    "ContextBuilder",
    "OpenCodeHarness",
    "create_server",
    "estimate_tokens",
    "extract_actions",
    "probe_local_harnesses",
    "run_assist_server",
    "select_harness",
]
