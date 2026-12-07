"""Read-only local Model Context Protocol (MCP) stdio server for Lantern (`lantern mcp`).

Exposes Lantern's precomputed architecture map, symbol index, code search, multi-hop
impact/path tracer, guided tours, and commit diff engine over JSON-RPC 2.0 stdio
(pure Python stdlib, supporting both newline-delimited JSON and Content-Length framing,
strictly read-only with zero workspace writes).
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import time
from typing import Any, BinaryIO

from lantern import __version__
from lantern.assist.context import ContextBuilder
from lantern.diff import DiffError, resolve_and_compute_diff
from lantern.trace import TraceError, TraceGraph

SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = SUPPORTED_PROTOCOL_VERSIONS[0]
MAX_MESSAGE_BYTES = 16 * 1024 * 1024
MAX_HEADER_LINES = 32

TOOLS: list[dict[str, Any]] = [
    {
        "name": "get_architecture",
        "description": "Get project summary, top-level concepts, architectural layers, active layer breaks, and guided tours.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_breaks": {"type": "boolean", "description": "Include layer break list (default true)."},
            },
        },
    },
    {
        "name": "search_index",
        "description": "Search Lantern concepts, layers, files, symbols, and written notes.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query terms."},
                "kind": {"type": "string", "description": "Optional filter: concept, layer, file, symbol, region."},
                "limit": {"type": "integer", "description": "Maximum results (default 15, max 50)."},
            },
            "required": ["query"],
        },
    },
    {
        "name": "search_code",
        "description": "Case-insensitive line-level substring search across indexed source files.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Substring to search for."},
                "limit": {"type": "integer", "description": "Maximum matching lines (default 30, max 50)."},
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_symbol",
        "description": "Get symbol signature, plain-English note, source location, callers, callees, and linked equations.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id_or_name": {"type": "string", "description": "Symbol ID, qualified name, or name@path."},
            },
            "required": ["id_or_name"],
        },
    },
    {
        "name": "read_lines",
        "description": "Read 1-based numbered source code lines from an indexed file (up to 120 lines per call).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Repo-relative file path."},
                "start_line": {"type": "integer", "description": "1-based start line (default 1)."},
                "end_line": {"type": "integer", "description": "1-based inclusive end line."},
            },
            "required": ["path"],
        },
    },
    {
        "name": "get_graph_neighbors",
        "description": "Get direct callers/callees or incoming/outgoing dependencies for a file, symbol, concept, or layer.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Target path, symbol, concept ID, layer ID, or Lantern hash (#f/..., #s/...)."},
            },
            "required": ["target"],
        },
    },
    {
        "name": "trace_impact",
        "description": "Compute multi-hop blast radius (upstream callers/dependents, downstream dependencies, or both) for a file or symbol.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "File path, symbol name, #f/<path>, or #s/<id>."},
                "kind": {"type": "string", "enum": ["auto", "file", "symbol"], "description": "Target kind (default auto)."},
                "direction": {"type": "string", "enum": ["callers", "callees", "both"], "description": "Traversal direction (default callers)."},
                "max_depth": {"type": "integer", "description": "Max hop depth 1..10 (default 3)."},
                "max_nodes": {"type": "integer", "description": "Cap reached nodes 1..2000 (default 200)."},
            },
            "required": ["target"],
        },
    },
    {
        "name": "trace_paths",
        "description": "Find shortest directed dependency or call paths from source to destination (both files or both symbols).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "src": {"type": "string", "description": "Source file path or symbol."},
                "dst": {"type": "string", "description": "Destination file path or symbol."},
                "kind": {"type": "string", "enum": ["auto", "file", "symbol"], "description": "Target kind (default auto)."},
                "max_depth": {"type": "integer", "description": "Max hops 1..12 (default 6)."},
                "max_paths": {"type": "integer", "description": "Max paths to return 1..20 (default 5)."},
            },
            "required": ["src", "dst"],
        },
    },
    {
        "name": "get_diff",
        "description": "Read the latest embedded commit diff, or compute a structural diff for git revisions (files, symbols, edges, layer breaks).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "rev_a": {"type": "string", "description": "Optional base git revision or A..B range (omit to return latest embedded diff)."},
                "rev_b": {"type": "string", "description": "Optional target git revision."},
                "stat_only": {"type": "boolean", "description": "Omit unified diff patches for a compact response (default true)."},
            },
        },
    },
]

_TOOL_NAMES = frozenset(t["name"] for t in TOOLS)


def _as_int(val: Any, default: int, lo: int, hi: int, name: str) -> int:
    if val is None:
        return default
    if isinstance(val, bool):
        raise TypeError(f"parameter {name!r} must be an integer, not boolean")
    if isinstance(val, float) and not val.is_integer():
        raise ValueError(f"parameter {name!r} must be an integer")
    try:
        n = int(val)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"parameter {name!r} must be an integer") from exc
    return max(lo, min(hi, n))


def _as_bool(val: Any, default: bool, name: str) -> bool:
    if val is None:
        return default
    if not isinstance(val, bool):
        raise TypeError(f"parameter {name!r} must be a boolean")
    return val


def _json_loads_strict(raw: str) -> Any:
    def _reject_const(token: str) -> Any:
        raise ValueError(f"non-standard JSON constant not allowed: {token}")

    return json.loads(raw, parse_constant=_reject_const)


def _db_stat_sig(path: str) -> tuple[int, int, int] | None:
    try:
        st = os.stat(path)
        return (st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        return None


class LanternMCPServer:
    """Read-only JSON-RPC 2.0 MCP handler over Lantern's SQLite database (auto-reloads on DB replacement)."""

    def __init__(self, db_path: str, *, repo: str | None = None, work: str | None = None):
        if not db_path or not os.path.isfile(db_path):
            raise FileNotFoundError(f"Lantern database not found: {db_path}")
        self.db_path = os.path.abspath(db_path)
        self.repo = os.path.abspath(repo) if repo else None
        self.work = os.path.abspath(work) if work else None
        self.ctx = ContextBuilder(self.db_path, repo=self.repo)
        self._db_sig = _db_stat_sig(self.db_path)
        self._trace_graph: TraceGraph | None = None

    def close(self) -> None:
        self.ctx.close()

    def _ensure_fresh(self) -> None:
        """Reload ContextBuilder and TraceGraph if the underlying SQLite file was replaced or updated."""
        sig = _db_stat_sig(self.db_path)
        if sig is not None and sig != self._db_sig:
            old_ctx = self.ctx
            self.ctx = ContextBuilder(self.db_path, repo=self.repo)
            self._db_sig = sig
            self._trace_graph = None
            old_ctx.close()

    def _get_trace_graph(self) -> TraceGraph:
        if self._trace_graph is None:
            self._trace_graph = TraceGraph(self.db_path)
        return self._trace_graph

    def _read_tours(self) -> list[dict[str, Any]]:
        if not self.ctx._has("tours"):
            return []
        try:
            rows = self.ctx._q("SELECT id, title, summary, source, steps FROM tours ORDER BY seq")
        except sqlite3.Error:
            return []
        out = []
        for r in rows:
            try:
                steps = json.loads(r.get("steps") or "[]")
            except ValueError:
                steps = []
            out.append({
                "id": r["id"],
                "title": r["title"],
                "summary": r["summary"],
                "source": r["source"],
                "step_count": len(steps),
                "steps": steps,
            })
        return out

    def _tool_get_architecture(self, args: dict[str, Any]) -> dict[str, Any]:
        include_breaks = _as_bool(args.get("include_breaks"), True, "include_breaks")
        breaks = self.ctx._all_layer_breaks()[:50] if include_breaks else []
        tours = [{"id": t["id"], "title": t["title"], "summary": t["summary"], "steps": t["step_count"]} for t in self._read_tours()]
        return {
            "project": self.ctx.project_title,
            "summary": self.ctx.project_plain,
            "concepts": [
                {"id": c["id"], "title": c["title"], "plain": c.get("plain") or ""}
                for c in self.ctx.top_concepts
            ],
            "layers": [
                {
                    "id": ly["id"],
                    "title": ly["title"],
                    "order": ly.get("order"),
                    "side": bool(ly.get("side")),
                    "plain": ly.get("plain") or "",
                }
                for ly in self.ctx.layers
            ],
            "layer_breaks": breaks,
            "tours": tours,
            "has_embedded_diff": self.ctx._get_diff() is not None,
        }

    def _tool_search_code(self, args: dict[str, Any]) -> dict[str, Any]:
        q = str(args.get("query") or "").strip()[:200]
        if not q:
            return {"query": "", "hits": []}
        limit = _as_int(args.get("limit"), 30, 1, 50, "limit")
        if not self.ctx._has("files"):
            return {"query": q, "hits": []}
        needle = q.lower()
        hits: list[dict[str, Any]] = []
        deadline = time.monotonic() + 2.0
        cur = None
        try:
            if self.ctx.commit_id is not None:
                cur = self.ctx._conn().execute(
                    "SELECT path, text FROM files WHERE commit_id=? AND instr(lower(text), ?) > 0 ORDER BY path",
                    (self.ctx.commit_id, needle),
                )
            else:
                cur = self.ctx._conn().execute(
                    "SELECT path, text FROM files WHERE instr(lower(text), ?) > 0 ORDER BY path",
                    (needle,),
                )
            for row in cur:
                if time.monotonic() > deadline:
                    break
                p = row["path"]
                txt = row["text"] or ""
                for lno, ln in enumerate(txt.split("\n"), 1):
                    if needle in ln.lower():
                        hits.append({"path": p, "line": lno, "text": ln.strip()[:160]})
                        if len(hits) >= limit:
                            break
                if len(hits) >= limit:
                    break
        finally:
            if cur is not None:
                cur.close()
        return {"query": q, "hits": hits}

    def _tool_get_diff(self, args: dict[str, Any]) -> dict[str, Any]:
        rev_a = args.get("rev_a")
        rev_b = args.get("rev_b")
        stat_only = _as_bool(args.get("stat_only"), True, "stat_only")
        if not rev_a and not rev_b:
            embedded = self.ctx._get_diff()
            if embedded is None:
                return {"error": "No embedded diff found in this database. Pass rev_a (e.g. 'HEAD~1') to compute an on-demand diff."}
            if stat_only:
                return {
                    "from": embedded.get("from"),
                    "to": embedded.get("to"),
                    "warnings": embedded.get("warnings") or [],
                    "summary": embedded.get("summary"),
                    "files": {
                        "added": (embedded.get("files") or {}).get("added") or [],
                        "removed": (embedded.get("files") or {}).get("removed") or [],
                        "renamed": [{k: v for k, v in f.items() if k != "patch"} for f in ((embedded.get("files") or {}).get("renamed") or [])],
                        "modified": [{k: v for k, v in f.items() if k != "patch"} for f in ((embedded.get("files") or {}).get("modified") or [])],
                    },
                    "symbols": embedded.get("symbols"),
                    "dependencies": embedded.get("dependencies"),
                    "knowledge": embedded.get("knowledge"),
                }
            return embedded
        eff_repo = self.repo
        if not eff_repo and self.ctx._has("projects"):
            prow = self.ctx._one("SELECT root FROM projects LIMIT 1")
            if prow and prow.get("root") and os.path.isdir(prow["root"]):
                eff_repo = prow["root"]
        if not eff_repo:
            raise DiffError("repository path is required for on-demand revision diffs (launch with 'lantern mcp <repo>')")
        # Strictly read-only workspace guarantee: compute on-demand revision indexes in an ephemeral temp dir
        with tempfile.TemporaryDirectory(prefix="lantern-mcp-diff-") as tmp_work:
            return resolve_and_compute_diff(
                repo=eff_repo,
                rev_a=str(rev_a) if rev_a else None,
                rev_b=str(rev_b) if rev_b else None,
                db_path=self.db_path,
                kdb_path=self.db_path,
                work=tmp_work,
                include_patches=not stat_only,
                log=lambda _m: None,
            )

    def call_tool(self, name: str, args: dict[str, Any] | None) -> tuple[dict[str, Any], bool]:
        """Execute a read-only MCP tool; returns `(result_dict, is_error)`."""
        a = args if isinstance(args, dict) else {}
        try:
            self._ensure_fresh()
            if name == "get_architecture":
                return self._tool_get_architecture(a), False
            if name == "search_index":
                lim = _as_int(a.get("limit"), 15, 1, 50, "limit")
                res = self.ctx.run_tool("search_index", {"query": str(a.get("query") or ""), "kind": a.get("kind"), "limit": lim})
                return res, ("error" in res)
            if name == "search_code":
                return self._tool_search_code(a), False
            if name == "get_symbol":
                raw_id = a.get("id_or_name")
                if isinstance(raw_id, bool) or raw_id is None or str(raw_id).strip() == "":
                    raise ValueError("parameter 'id_or_name' must be a non-empty string or integer")
                res = self.ctx.run_tool("get_symbol", {"id_or_name": raw_id})
                return res, bool("error" in res or res.get("found") is False)
            if name == "read_lines":
                sl = _as_int(a.get("start_line"), 1, 1, 10_000_000, "start_line")
                el = _as_int(a.get("end_line"), sl + 59, sl, 10_000_000, "end_line") if a.get("end_line") is not None else None
                res = self.ctx.run_tool("read_lines", {"path": str(a.get("path") or ""), "start_line": sl, "end_line": el})
                return res, bool("error" in res or res.get("found") is False)
            if name == "get_graph_neighbors":
                res = self.ctx.run_tool("get_graph_neighbors", {"target": str(a.get("target") or "")})
                return res, bool("error" in res or res.get("found") is False)
            if name == "trace_impact":
                g = self._get_trace_graph()
                return g.impact(
                    str(a.get("target") or ""),
                    kind=str(a.get("kind") or "auto"),
                    direction=str(a.get("direction") or "callers"),
                    max_depth=_as_int(a.get("max_depth"), 3, 1, 10, "max_depth"),
                    max_nodes=_as_int(a.get("max_nodes"), 200, 1, 2000, "max_nodes"),
                ), False
            if name == "trace_paths":
                g = self._get_trace_graph()
                return g.paths(
                    str(a.get("src") or ""),
                    str(a.get("dst") or ""),
                    kind=str(a.get("kind") or "auto"),
                    max_depth=_as_int(a.get("max_depth"), 6, 1, 12, "max_depth"),
                    max_paths=_as_int(a.get("max_paths"), 5, 1, 20, "max_paths"),
                ), False
            if name == "get_diff":
                res = self._tool_get_diff(a)
                return res, ("error" in res)
            return {"error": f"unknown tool: {name}"}, True
        except (TraceError, DiffError, ValueError, TypeError, OverflowError, sqlite3.Error, RuntimeError, SystemExit) as exc:
            return {"error": str(exc)}, True

    def list_resources(self) -> list[dict[str, Any]]:
        self._ensure_fresh()
        out = [
            {
                "uri": "lantern://overview",
                "name": "Architecture Overview",
                "description": "Project summary, top concepts, architectural layers, and layer breaks.",
                "mimeType": "application/json",
            },
            {
                "uri": "lantern://tours",
                "name": "Guided Tours",
                "description": "Curated and auto-generated codebase walkthrough tours.",
                "mimeType": "application/json",
            },
        ]
        if self.ctx._get_diff() is not None:
            out.append({
                "uri": "lantern://diff/latest",
                "name": "Latest Commit Diff",
                "description": "Latest embedded structural commit diff.",
                "mimeType": "application/json",
            })
        return out

    def read_resource(self, uri: str) -> dict[str, Any] | None:
        self._ensure_fresh()
        if uri == "lantern://overview":
            text = json.dumps(self._tool_get_architecture({}), indent=2, ensure_ascii=False, allow_nan=False)
            return {"uri": uri, "mimeType": "application/json", "text": text}
        if uri == "lantern://tours":
            text = json.dumps({"tours": self._read_tours()}, indent=2, ensure_ascii=False, allow_nan=False)
            return {"uri": uri, "mimeType": "application/json", "text": text}
        if uri == "lantern://diff/latest":
            d = self.ctx._get_diff()
            if d is None:
                return None
            return {"uri": uri, "mimeType": "application/json", "text": json.dumps(d, indent=2, ensure_ascii=False, allow_nan=False)}
        return None

    def handle_message(self, msg: Any) -> dict[str, Any] | list[dict[str, Any]] | None:
        """Process one JSON-RPC 2.0 request, notification, or batch array."""
        if isinstance(msg, list):
            if not msg:
                return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
            responses = []
            for item in msg:
                r = self._handle_single(item)
                if r is not None:
                    responses.append(r)
            return responses if responses else None
        return self._handle_single(msg)

    def _handle_single(self, msg: Any) -> dict[str, Any] | None:
        if not isinstance(msg, dict):
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}

        is_notification = "id" not in msg
        req_id = msg.get("id")
        if not is_notification and (isinstance(req_id, bool) or not isinstance(req_id, (str, int, type(None)))):
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request: bad id"}}
        if msg.get("jsonrpc") != "2.0":
            if is_notification:
                return None
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32600, "message": "Invalid Request: jsonrpc must be '2.0'"}}

        method = msg.get("method")
        if not isinstance(method, str) or not method:
            if is_notification:
                return None
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32600, "message": "Invalid Request"}}

        raw_params = msg.get("params")
        if raw_params is not None and not isinstance(raw_params, dict):
            if is_notification:
                return None
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "Invalid params: object expected"}}
        params = raw_params or {}

        if method.startswith("notifications/"):
            if is_notification:
                return None
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}

        if method == "initialize":
            if is_notification:
                return None
            client_v = str(params.get("protocolVersion") or "")
            ver = client_v if client_v in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": ver,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                    },
                    "serverInfo": {"name": "lantern", "version": __version__},
                },
            }

        if method == "ping":
            return None if is_notification else {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return None if is_notification else {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

        if method == "tools/call":
            if is_notification:
                return None
            tname = params.get("name")
            if not isinstance(tname, str) or not tname:
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "tool name required"}}
            raw_args = params.get("arguments")
            if raw_args is not None and not isinstance(raw_args, dict):
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "arguments must be an object"}}
            if tname not in _TOOL_NAMES:
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": f"unknown tool: {tname}"}}
            res, is_err = self.call_tool(tname, raw_args)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, allow_nan=False)}],
                    "isError": is_err,
                },
            }

        if method == "resources/list":
            return None if is_notification else {"jsonrpc": "2.0", "id": req_id, "result": {"resources": self.list_resources()}}

        if method == "resources/read":
            if is_notification:
                return None
            uri = str(params.get("uri") or "")
            item = self.read_resource(uri)
            if item is None:
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32002, "message": f"resource not found: {uri}"}}
            return {"jsonrpc": "2.0", "id": req_id, "result": {"contents": [item]}}

        if is_notification:
            return None
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def _read_exact(stream: BinaryIO, length: int) -> bytes | None:
    chunks: list[bytes] = []
    remaining = length
    while remaining > 0:
        buf = stream.read(remaining)
        if not buf:
            return None
        chunks.append(buf)
        remaining -= len(buf)
    return b"".join(chunks)


def _read_stdio_message(stream: BinaryIO) -> tuple[bool, Any, str, str | None]:
    """Read one JSON-RPC message from `stream`, supporting both newline-delimited JSON and
    LSP-style header framing (any header order, e.g. Content-Type before Content-Length).
    Returns `(eof, payload, framing, parse_error)`."""
    while True:
        line = stream.readline(MAX_MESSAGE_BYTES + 1)
        if not line:
            return True, None, "jsonl", None
        if len(line) > MAX_MESSAGE_BYTES and not line.endswith(b"\n"):
            # Drain oversized line until newline or EOF
            while True:
                extra = stream.readline(65536)
                if not extra or extra.endswith(b"\n"):
                    break
            return False, None, "jsonl", "message exceeds size limit"
        stripped = line.strip()
        if not stripped:
            continue

        # Detect header-framed (LSP) message: e.g. Content-Length or Content-Type header line
        low = stripped.lower()
        if low.startswith((b"content-length:", b"content-type:")):
            headers: dict[bytes, bytes] = {}
            cur_line = stripped
            hdr_count = 0
            while True:
                if b":" in cur_line:
                    k, v = cur_line.split(b":", 1)
                    headers[k.strip().lower()] = v.strip()
                hdr_count += 1
                if hdr_count > MAX_HEADER_LINES:
                    return False, None, "lsp", "too many headers"
                nxt = stream.readline(8192)
                if not nxt:
                    return True, None, "lsp", None
                if nxt in (b"\r\n", b"\n"):
                    break
                cur_line = nxt.strip()
            cl_raw = headers.get(b"content-length")
            if cl_raw is None:
                return False, None, "lsp", "missing Content-Length header"
            try:
                length = int(cl_raw)
            except ValueError:
                return False, None, "lsp", "invalid Content-Length header"
            if length < 0 or length > MAX_MESSAGE_BYTES:
                return False, None, "lsp", f"Content-Length out of range: {length}"
            body = _read_exact(stream, length)
            if body is None:
                return True, None, "lsp", None
            try:
                return False, _json_loads_strict(body.decode("utf-8")), "lsp", None
            except (UnicodeDecodeError, ValueError) as exc:
                return False, None, "lsp", str(exc)

        # Newline-delimited JSON-RPC framing (MCP stdio default)
        try:
            return False, _json_loads_strict(stripped.decode("utf-8")), "jsonl", None
        except (UnicodeDecodeError, ValueError) as exc:
            return False, None, "jsonl", str(exc)


def _write_stdio_message(stream: BinaryIO, payload: dict[str, Any] | list[dict[str, Any]], framing: str) -> None:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if framing == "lsp":
        header = f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii")
        stream.write(header + raw)
    else:
        stream.write(raw + b"\n")
    stream.flush()


def serve_stdio(
    db_path: str,
    *,
    repo: str | None = None,
    work: str | None = None,
    in_stream: BinaryIO | None = None,
    out_stream: BinaryIO | None = None,
) -> int:
    """Run the MCP JSON-RPC 2.0 server loop over stdio until EOF or client disconnect."""
    inp = in_stream if in_stream is not None else sys.stdin.buffer
    out = out_stream if out_stream is not None else sys.stdout.buffer
    orig_stdout = sys.stdout
    if out_stream is None:
        # Guarantee no stray print() in any helper/plugin can ever corrupt the JSON-RPC stdout pipe
        sys.stdout = sys.stderr
    srv = LanternMCPServer(db_path, repo=repo, work=work)
    try:
        while True:
            eof, msg, framing, parse_err = _read_stdio_message(inp)
            if eof:
                break
            if parse_err is not None:
                resp: dict[str, Any] | list[dict[str, Any]] | None = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {parse_err}"},
                }
            else:
                resp = srv.handle_message(msg)
            if resp is not None:
                _write_stdio_message(out, resp, framing)
        return 0
    except (BrokenPipeError, ConnectionResetError, KeyboardInterrupt):
        return 0
    finally:
        srv.close()
        sys.stdout = orig_stdout
