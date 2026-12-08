"""Secure 127.0.0.1 HTTP + SSE bridge server for Lantern Assist.

Exposes bearer-authenticated endpoints for interaction events, context preview,
read-only Lantern tools, streaming AI chat (SSE), ACP permission approval, and
user-approved note persistence back into a Lantern knowledge directory.
"""

from __future__ import annotations

import contextlib
import datetime
import json
import mimetypes
import os
import secrets
import sqlite3
import string
import threading
import time
import urllib.error
import webbrowser
from collections import deque
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from lantern import knowledge as K
from lantern.assist.context import INTENT_HINTS, ContextBuilder
from lantern.assist.harnesses import BaseHarness, extract_actions, select_harness

MAX_EVENT_BUFFER = 500
MAX_PAIR_FAILURES = 5
MAX_REQUEST_BYTES = 2 * 1024 * 1024
READ_ONLY_TOOLS = frozenset({
    "search_index",
    "get_symbol",
    "read_lines",
    "get_graph_neighbors",
    "get_equation",
})


def _generate_pair_code() -> str:
    letters = "".join(secrets.choice(string.ascii_uppercase) for _ in range(3))
    digits = "".join(secrets.choice(string.digits) for _ in range(3))
    return f"{letters}-{digits}"


def _atomic_write_json(path: str, data: Any) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{secrets.token_hex(4)}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(K.dumps(data))
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise


class _AssistState:
    """Shared thread-safe runtime state attached to the ThreadingHTTPServer."""

    def __init__(
        self,
        *,
        ctx: ContextBuilder,
        harness: BaseHarness,
        host: str,
        serve_path: str | None,
        knowledge_dir: str | None,
        token: str,
        pair_code: str,
    ):
        self.ctx = ctx
        self.harness = harness
        self.host = host
        self.serve_path = os.path.abspath(serve_path) if serve_path else None
        self.knowledge_dir = os.path.abspath(knowledge_dir) if knowledge_dir else None
        self.token = token
        self.pair_code = pair_code

        self.lock = threading.Lock()
        self.write_lock = threading.Lock()
        self.failed_pairs = 0
        self.pair_locked = False
        self.events_by_session: dict[str, deque[dict[str, Any]]] = {}
        self.hashes_by_session: dict[str, dict[str, str]] = {}

    def allowed_hosts(self) -> set[str]:
        return {"127.0.0.1", "localhost", "::1", self.host}

    def allowed_origins(self, port: int) -> set[str]:
        origins = {
            f"http://127.0.0.1:{port}",
            f"http://localhost:{port}",
            f"http://{self.host}:{port}",
        }
        if self.serve_path is None:
            origins.add("null")
        return origins

    def append_events(self, session_id: str, events: list[dict[str, Any]]) -> int:
        with self.lock:
            buf = self.events_by_session.setdefault(session_id, deque(maxlen=MAX_EVENT_BUFFER))
            for ev in events:
                if isinstance(ev, dict):
                    buf.append(ev)
            return len(buf)

    def get_events(self, session_id: str) -> list[dict[str, Any]]:
        with self.lock:
            buf = self.events_by_session.get(session_id)
            return list(buf) if buf else []

    def get_sent_hashes(self, session_id: str) -> dict[str, str]:
        with self.lock:
            return dict(self.hashes_by_session.get(session_id) or {})

    def set_sent_hashes(self, session_id: str, hashes: dict[str, str]) -> None:
        with self.lock:
            self.hashes_by_session[session_id] = dict(hashes)

    def reset_session(self, session_id: str) -> None:
        with self.lock:
            self.hashes_by_session.pop(session_id, None)

    def verify_pair_code(self, code: str) -> tuple[bool, str | None]:
        provided = (code or "").strip().upper()
        with self.lock:
            if self.pair_locked:
                return False, "pairing locked after too many failed attempts"
            if secrets.compare_digest(provided, self.pair_code):
                self.failed_pairs = 0
                return True, None
            self.failed_pairs += 1
            if self.failed_pairs >= MAX_PAIR_FAILURES:
                self.pair_locked = True
                return False, "pairing locked after too many failed attempts"
            return False, "invalid pairing code"

    def save_note(self, target: str, text: str, kind: str | None = None) -> dict[str, Any]:
        if not self.knowledge_dir:
            raise ValueError("knowledge_dir is not configured for this server")
        if not os.path.isdir(self.knowledge_dir):
            raise ValueError(f"knowledge directory does not exist: {self.knowledge_dir}")

        clean_text = (text or "").strip()
        if not clean_text:
            raise ValueError("note text must not be empty")

        parsed_kind, parsed_val = self.ctx._parse_target(target)
        resolved_kind = (kind or parsed_kind or "").strip().lower()
        if resolved_kind == "top":
            resolved_kind = "project"

        today = datetime.date.today().isoformat()

        def _stamp(existing: dict[str, Any]) -> dict[str, Any]:
            old_prov = existing.get(K.PROV) if isinstance(existing.get(K.PROV), dict) else {}
            inputs = old_prov.get("inputs") if isinstance(old_prov.get("inputs"), dict) else {}
            return K.provenance(
                model="lantern-assist",
                prompt="assist-save-note",
                version="1",
                date=today,
                inputs=inputs,
                reviewed={"by": "user", "date": today},
            )

        with self.write_lock:
            parts = K.read_dir(self.knowledge_dir)

            if resolved_kind == "project":
                rel = "project.json"
                doc = parts.get(rel) or {"format": K.FORMAT, "project": {}, "settings": {}}
                proj = doc.setdefault("project", {})
                proj["plain"] = clean_text
                proj[K.PROV] = _stamp(proj)
                _atomic_write_json(self._safe_kpath(rel), doc)
                return {"ok": True, "target": "top", "kind": "project", "file": rel}

            if resolved_kind == "concept":
                rel = "concepts.json"
                doc = parts.get(rel)
                if not isinstance(doc, dict):
                    raise ValueError("concepts.json not found in knowledge directory")
                for c in doc.get("concepts") or []:
                    if isinstance(c, dict) and c.get("id") == parsed_val:
                        c["plain"] = clean_text
                        c[K.PROV] = _stamp(c)
                        _atomic_write_json(self._safe_kpath(rel), doc)
                        return {"ok": True, "target": f"concept:{parsed_val}", "kind": "concept", "file": rel}
                raise ValueError(f"concept not found: {parsed_val}")

            if resolved_kind == "layer":
                rel = "layers.json"
                doc = parts.get(rel)
                if not isinstance(doc, dict):
                    raise ValueError("layers.json not found in knowledge directory")
                for lyr in doc.get("layers") or []:
                    if isinstance(lyr, dict) and lyr.get("id") == parsed_val:
                        lyr["plain"] = clean_text
                        lyr[K.PROV] = _stamp(lyr)
                        _atomic_write_json(self._safe_kpath(rel), doc)
                        return {"ok": True, "target": f"layer:{parsed_val}", "kind": "layer", "file": rel}
                raise ValueError(f"layer not found: {parsed_val}")

            if resolved_kind == "file":
                raw_path = parsed_val.rsplit(":", 1)[0] if parsed_kind == "region" else parsed_val
                fpath = self._validate_source_relpath(raw_path, target)
                rel = f"files/{fpath}.json"
                dest = self._safe_kfile_path(fpath)
                doc = parts.get(rel) or {"path": fpath}
                note = doc.setdefault("note", {})
                note["plain"] = clean_text
                note[K.PROV] = _stamp(note)
                _atomic_write_json(dest, doc)
                return {"ok": True, "target": f"file:{fpath}", "kind": "file", "file": rel}

            if resolved_kind == "symbol":
                sym = self.ctx._resolve_symbol(parsed_val)
                if sym:
                    qname = sym["qualified_name"]
                    raw_path = sym["path"]
                elif "@" in parsed_val:
                    qname, raw_path = parsed_val.split("@", 1)
                else:
                    raise ValueError(f"cannot resolve symbol target: {target}")
                fpath = self._validate_source_relpath(raw_path, target)
                rel = f"files/{fpath}.json"
                dest = self._safe_kfile_path(fpath)
                doc = parts.get(rel) or {"path": fpath}
                syms = doc.setdefault("symbols", {})
                key = f"{qname}@{fpath}" if f"{qname}@{fpath}" in syms else qname
                entry = syms.setdefault(key, {})
                entry["plain"] = clean_text
                entry[K.PROV] = _stamp(entry)
                _atomic_write_json(dest, doc)
                return {
                    "ok": True,
                    "target": f"symbol:{qname}@{fpath}",
                    "kind": "symbol",
                    "file": rel,
                }

            if resolved_kind == "region":
                if ":" not in parsed_val:
                    raise ValueError(f"invalid region target: {target}")
                raw_path, rng = parsed_val.rsplit(":", 1)
                if "-" not in rng:
                    raise ValueError(f"invalid region line range: {target}")
                a_s, b_s = rng.split("-", 1)
                if not (a_s.isdigit() and b_s.isdigit()):
                    raise ValueError(f"invalid region line numbers: {target}")
                a, b = int(a_s), int(b_s)
                fpath = self._validate_source_relpath(raw_path, target)
                rel = f"files/{fpath}.json"
                dest = self._safe_kfile_path(fpath)
                doc = parts.get(rel) or {"path": fpath}
                regs = doc.setdefault("regions", [])
                updated = False
                for reg in regs:
                    if isinstance(reg, dict) and reg.get("lines") == [a, b]:
                        reg["plain"] = clean_text
                        reg[K.PROV] = _stamp(reg)
                        updated = True
                        break
                if not updated:
                    new_reg: dict[str, Any] = {"lines": [a, b], "plain": clean_text}
                    new_reg[K.PROV] = _stamp(new_reg)
                    regs.append(new_reg)
                _atomic_write_json(dest, doc)
                return {"ok": True, "target": f"region:{fpath}:{a}-{b}", "kind": "region", "file": rel}

            raise ValueError(f"unsupported note kind/target: kind={kind!r}, target={target!r}")

    @staticmethod
    def _validate_source_relpath(raw_path: str, target: str) -> str:
        norm = (raw_path or "").replace("\\", "/").lstrip("/")
        if not norm or "\x00" in norm:
            raise ValueError(f"invalid file target: {target}")
        parts = [p for p in norm.split("/") if p]
        if not parts or any(p in (".", "..") for p in parts):
            raise ValueError("path escapes knowledge files directory")
        return "/".join(parts)

    def _safe_kpath(self, rel: str) -> str:
        assert self.knowledge_dir is not None
        root = os.path.realpath(self.knowledge_dir)
        dest = os.path.realpath(os.path.join(root, rel))
        if dest != root and not dest.startswith(root + os.sep):
            raise ValueError("path escapes knowledge directory")
        return dest

    def _safe_kfile_path(self, fpath: str) -> str:
        assert self.knowledge_dir is not None
        files_root = os.path.realpath(os.path.join(self.knowledge_dir, "files"))
        dest = os.path.realpath(os.path.join(files_root, f"{fpath}.json"))
        if not dest.startswith(files_root + os.sep):
            raise ValueError("path escapes knowledge files directory")
        return dest


class AssistHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], state: _AssistState):
        self.assist_state = state
        super().__init__(server_address, _AssistHandler)

    @property
    def token(self) -> str:
        return self.assist_state.token

    @property
    def pair_code(self) -> str:
        return self.assist_state.pair_code

    def server_close(self) -> None:
        super().server_close()
        with contextlib.suppress(OSError, RuntimeError):
            self.assist_state.harness.close()
        with contextlib.suppress(OSError, sqlite3.Error):
            self.assist_state.ctx.close()


class _AssistHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    @property
    def _state(self) -> _AssistState:
        return self.server.assist_state  # type: ignore[attr-defined]

    def _check_host(self) -> bool:
        host_hdr = (self.headers.get("Host") or "").strip()
        if not host_hdr:
            return True
        if host_hdr.startswith("["):
            host_only = host_hdr[1:].split("]", 1)[0]
        else:
            host_only = host_hdr.split(":", 1)[0]
        return host_only.lower() in self._state.allowed_hosts()

    def _cors_origin(self, *, allow_null: bool = False) -> str | None:
        origin = self.headers.get("Origin")
        if not origin:
            return None
        if allow_null and origin == "null":
            return "null"
        port = self.server.server_port
        if origin in self._state.allowed_origins(port):
            return origin
        return None

    def _check_cors_strict(self, *, allow_null: bool = False) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True
        return self._cors_origin(allow_null=allow_null) is not None

    def _check_bearer(self) -> bool:
        auth = self.headers.get("Authorization") or ""
        if not auth.startswith("Bearer "):
            return False
        provided = auth[7:].strip()
        return bool(provided) and secrets.compare_digest(provided, self._state.token)

    def _write_cors_headers(self, *, allow_null: bool = False) -> None:
        origin = self._cors_origin(allow_null=allow_null)
        if origin is not None:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    def _send_json(self, status: int, payload: Any, *, allow_null_origin: bool = False) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._write_cors_headers(allow_null=allow_null_origin)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any] | None:
        raw_len = self.headers.get("Content-Length")
        if not raw_len:
            return {}
        try:
            length = int(raw_len)
        except ValueError:
            self._send_json(400, {"error": "invalid Content-Length"})
            return None
        if length < 0 or length > MAX_REQUEST_BYTES:
            self._send_json(413, {"error": "request body too large"})
            return None
        raw = self.rfile.read(length)
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._send_json(400, {"error": "invalid JSON body"})
            return None
        if not isinstance(data, dict):
            self._send_json(400, {"error": "JSON body must be an object"})
            return None
        return data

    # ------------------------------------------------------------------
    # HTTP verbs

    def do_OPTIONS(self) -> None:
        route = urlparse(self.path).path
        allow_null = route == "/api/health"
        if not self._check_host() or not self._check_cors_strict(allow_null=allow_null):
            self._send_json(403, {"error": "forbidden origin"})
            return
        self.send_response(204)
        self._write_cors_headers(allow_null=allow_null)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        if not self._check_host():
            self._send_json(403, {"error": "forbidden host"})
            return
        parsed = urlparse(self.path)
        route = parsed.path

        if route == "/api/health":
            if not self._check_cors_strict(allow_null=True):
                self._send_json(403, {"error": "forbidden origin"})
                return
            st = self._state
            from lantern.assist.harnesses import probe_local_harnesses
            probed = [{"id": p["id"], "kind": p["kind"], "label": p["label"], "healthy": p.get("healthy", True)}
                      for p in probe_local_harnesses() if p.get("available")]
            serve_url = f"http://{st.host}:{self.server.server_port}/" if st.serve_path else ""
            self._send_json(200, {
                "ok": True,
                "harness": st.harness.label,
                "harness_kind": st.harness.kind,
                "model": getattr(st.harness, "model", None) or "",
                "detected_agents": probed,
                "serve_url": serve_url,
                "project": st.ctx.project_title,
                "requires_pair": True,
                "can_save_notes": bool(st.knowledge_dir),
                "can_export_db": bool(st.ctx.db_path and os.path.isfile(st.ctx.db_path)),
            }, allow_null_origin=True)
            return

        if route == "/api/reviews":
            if not self._check_cors_strict():
                self._send_json(403, {"error": "forbidden origin"})
                return
            if not self._check_bearer():
                self._send_json(401, {"error": "unauthorized"})
                return
            self._handle_get_reviews()
            return

        if route == "/api/export-codebase":
            if not self._check_cors_strict():
                self._send_json(403, {"error": "forbidden origin"})
                return
            if not self._check_bearer():
                self._send_json(401, {"error": "unauthorized"})
                return
            self._handle_export_codebase()
            return

        if route == "/api/search":
            if not self._check_cors_strict():
                self._send_json(403, {"error": "forbidden origin"})
                return
            if not self._check_bearer():
                self._send_json(401, {"error": "unauthorized"})
                return
            self._handle_search(parsed.query)
            return

        if self._state.serve_path:
            self._serve_static(route)
            return

        self._send_json(404, {"error": "not found"})

    def do_POST(self) -> None:
        if not self._check_host():
            self._send_json(403, {"error": "forbidden host"})
            return
        if not self._check_cors_strict():
            self._send_json(403, {"error": "forbidden origin"})
            return

        route = urlparse(self.path).path

        if route == "/api/pair":
            body = self._read_json_body()
            if body is None:
                return
            ok, err = self._state.verify_pair_code(str(body.get("code") or ""))
            if ok:
                self._send_json(200, {"ok": True, "token": self._state.token})
            else:
                status = 429 if self._state.pair_locked else 403
                self._send_json(status, {"ok": False, "error": err})
            return

        if not self._check_bearer():
            self._send_json(401, {"error": "unauthorized"})
            return

        body = self._read_json_body()
        if body is None:
            return

        if route == "/api/events":
            self._handle_events(body)
        elif route == "/api/context":
            self._handle_context(body)
        elif route == "/api/tool":
            self._handle_tool(body)
        elif route == "/api/chat":
            self._handle_chat(body)
        elif route == "/api/approve":
            self._handle_approve(body)
        elif route == "/api/save-note":
            self._handle_save_note(body)
        elif route == "/api/reviews":
            self._handle_post_reviews(body)
        elif route == "/api/export-db":
            self._handle_export_db(body)
        elif route == "/api/switch-agent":
            self._handle_switch_agent(body)
        else:
            self._send_json(404, {"error": "not found"})

    def _handle_switch_agent(self, body: dict[str, Any]) -> None:
        agent_id = str(body.get("agent") or "").strip().lower()
        if not agent_id:
            self._send_json(400, {"ok": False, "error": "agent id is required"})
            return
        from lantern.assist.harnesses import select_harness_by_id
        try:
            new_h = select_harness_by_id(agent_id, cwd=self._state.ctx.repo)
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        with self._state.lock:
            old_h = self._state.harness
            self._state.harness = new_h
            self._state.hashes_by_session.clear()
        with contextlib.suppress(OSError, RuntimeError):
            old_h.close()
        self._send_json(200, {
            "ok": True,
            "agent": agent_id,
            "harness": new_h.label,
            "harness_kind": new_h.kind,
            "model": getattr(new_h, "model", None) or "",
        })

    # ------------------------------------------------------------------
    # Endpoint handlers

    def _handle_events(self, body: dict[str, Any]) -> None:
        sid = str(body.get("session_id") or body.get("thread_id") or "default")
        incoming: list[dict[str, Any]] = []
        if isinstance(body.get("events"), list):
            incoming.extend(e for e in body["events"] if isinstance(e, dict))
        if isinstance(body.get("event"), dict):
            incoming.append(body["event"])
        count = self._state.append_events(sid, incoming)
        self._send_json(200, {"ok": True, "session_id": sid, "count": count})

    def _handle_context(self, body: dict[str, Any]) -> None:
        sid = str(body.get("session_id") or body.get("thread_id") or "default")
        state = body.get("state") if isinstance(body.get("state"), dict) else {}
        events = body.get("events") if isinstance(body.get("events"), list) else self._state.get_events(sid)
        budget = int(body.get("budget_tokens") or 3500)
        excluded = body.get("excluded_ids") if isinstance(body.get("excluded_ids"), list) else None
        pack = self._state.ctx.build_context(
            state=state,
            events=events,
            sent_hashes=None,
            budget_tokens=budget,
            excluded_ids=excluded,
        )
        self._send_json(200, {
            "summary_pill": pack["summary_pill"],
            "items": pack["items"],
            "est_tokens": pack["est_tokens"],
            "context_text": pack["context_text"],
        })

    def _handle_tool(self, body: dict[str, Any]) -> None:
        name = str(body.get("name") or "")
        if name not in READ_ONLY_TOOLS:
            self._send_json(400, {"error": f"tool not allowed: {name}"})
            return
        args = body.get("args") if isinstance(body.get("args"), dict) else {}
        try:
            result = self._state.ctx.run_tool(name, args)
        except (OSError, ValueError, TypeError, sqlite3.Error) as exc:
            self._send_json(500, {"error": str(exc)})
            return
        self._send_json(200, {"ok": True, "name": name, "result": result})

    def _handle_approve(self, body: dict[str, Any]) -> None:
        perm_id = str(body.get("id") or body.get("perm_id") or "")
        allow = bool(body.get("allow"))
        if not perm_id:
            self._send_json(400, {"error": "missing permission id"})
            return
        resolved = self._state.harness.resolve_permission(perm_id, allow)
        if not resolved:
            self._send_json(404, {"ok": False, "error": "permission request not found or expired"})
            return
        self._send_json(200, {"ok": True, "id": perm_id, "allow": allow})

    def _handle_save_note(self, body: dict[str, Any]) -> None:
        target = str(body.get("target") or "")
        text = str(body.get("text") or "")
        kind = body.get("kind")
        try:
            res = self._state.save_note(target=target, text=text, kind=str(kind) if kind else None)
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        except OSError as exc:
            self._send_json(500, {"ok": False, "error": str(exc)})
            return
        self._send_json(200, res)

    def _handle_chat(self, body: dict[str, Any]) -> None:
        sid = str(body.get("session_id") or body.get("thread_id") or "default")
        message = str(body.get("message") or "").strip()
        if not message:
            self._send_json(400, {"error": "message must not be empty"})
            return

        if body.get("reset"):
            self._state.reset_session(sid)

        state = body.get("state") if isinstance(body.get("state"), dict) else {}
        if isinstance(body.get("events"), list):
            events = body["events"]
        else:
            events = self._state.get_events(sid)
        budget = int(body.get("budget_tokens") or 3500)
        excluded = body.get("excluded_ids") if isinstance(body.get("excluded_ids"), list) else None

        is_stateful = bool(getattr(self._state.harness, "stateful", False))
        prior_hashes = self._state.get_sent_hashes(sid) if is_stateful else None
        pack = self._state.ctx.build_context(
            state=state,
            events=events,
            sent_hashes=prior_hashes,
            budget_tokens=budget,
            excluded_ids=excluded,
        )

        intent = str(state.get("intent") or "ask").lower()
        if intent not in INTENT_HINTS:
            intent = "ask"

        prompt_parts = []
        if pack["context_text"]:
            prompt_parts.append(pack["context_text"])
        prompt_parts.append(f"Current user intent: {intent}. {INTENT_HINTS[intent]}")
        prompt_parts.append(f"## User Request\n{message}")
        prompt_text = "\n\n".join(prompt_parts)

        # Start SSE response stream
        self.send_response(200)
        self._write_cors_headers()
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True

        cancel_event = threading.Event()
        write_lock = threading.Lock()

        def _send_sse(evt: dict[str, Any]) -> None:
            if cancel_event.is_set():
                return
            frame = f"data: {json.dumps(evt, ensure_ascii=False)}\n\n".encode()
            with write_lock:
                try:
                    self.wfile.write(frame)
                    self.wfile.flush()
                except OSError:
                    cancel_event.set()

        _send_sse({
            "type": "context",
            "summary_pill": pack["summary_pill"],
            "items": pack["items"],
            "est_tokens": pack["est_tokens"],
        })

        try:
            full_text = self._state.harness.stream_prompt(
                session_id=sid,
                system_prompt=pack["system_prompt"],
                prompt_text=prompt_text,
                on_event=_send_sse,
                cancel_event=cancel_event,
            )
            if not cancel_event.is_set():
                if is_stateful:
                    self._state.set_sent_hashes(sid, pack["sent_hashes"])
                actions, clean_text = extract_actions(full_text)
                if actions:
                    _send_sse({"type": "action", "actions": actions})
                _send_sse({"type": "done", "text": clean_text})
        except (OSError, RuntimeError, TimeoutError, ValueError, urllib.error.URLError) as exc:
            _send_sse({"type": "error", "message": str(exc)})

    # ------------------------------------------------------------------
    # Static file serving for --serve mode

    def _send_binary(self, filename: str, data: bytes, content_type: str = "application/zip") -> None:
        self.send_response(200)
        self._write_cors_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _handle_get_reviews(self) -> None:
        import sqlite3

        from lantern import reviews as REV

        db_path = self._state.ctx.db_path
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            payload = REV.export_reviews_payload(conn, include_deleted=True)
        finally:
            conn.close()
        self._send_json(200, payload)

    def _handle_post_reviews(self, body: dict[str, Any]) -> None:
        import sqlite3

        from lantern import reviews as REV

        incoming = body.get("reviews")
        if not isinstance(incoming, list):
            self._send_json(400, {"error": "reviews list required"})
            return
        db_path = self._state.ctx.db_path
        with self._state.write_lock:
            conn = sqlite3.connect(db_path)
            try:
                res = REV.merge_reviews(conn, incoming)
                conn.commit()
                payload = REV.export_reviews_payload(conn, include_deleted=True)
            finally:
                conn.close()
        self._send_json(200, {"ok": True, **res, "reviews": payload["reviews"]})

    def _handle_export_db(self, body: dict[str, Any]) -> None:
        from lantern import reviews as REV

        include_reviews = bool(body.get("include_reviews", True))
        extra = body.get("reviews") if isinstance(body.get("reviews"), list) else None
        try:
            name, blob = REV.build_database_export_zip(
                self._state.ctx.db_path,
                extra_reviews=extra if include_reviews else None,
                include_reviews=include_reviews,
                log=lambda _m: None,
            )
        except (OSError, ValueError) as exc:
            self._send_json(500, {"error": str(exc)})
            return
        self._send_binary(name, blob)

    def _handle_export_codebase(self) -> None:
        from lantern.export import ExportError, make_exports

        db_path = self._state.ctx.db_path
        repo = self._state.ctx.repo
        try:
            xs = make_exports(db_path, ["files"], repo=repo, max_mb=200, worktree=False, log=lambda _m: None)
        except ExportError:
            try:
                xs = make_exports(db_path, ["files"], repo=repo, max_mb=200, worktree=True, log=lambda _m: None)
            except ExportError as exc:
                self._send_json(400, {"error": str(exc)})
                return
        if not xs:
            self._send_json(404, {"error": "no codebase export available"})
            return
        self._send_binary(xs[0]["name"], xs[0]["data"])

    def _handle_search(self, query_str: str) -> None:
        qs = parse_qs(query_str or "", keep_blank_values=False)
        q = (qs.get("q", [""])[0] or "").strip()[:200]
        mode = (qs.get("mode", ["index"])[0] or "index").strip().lower()
        try:
            limit = max(1, min(50, int(qs.get("limit", ["30"])[0])))
        except ValueError:
            limit = 30
        if not q:
            self._send_json(200, {"mode": mode, "query": "", "hits": []})
            return

        ctx = self._state.ctx
        if mode == "code":
            if not ctx._has("files"):
                self._send_json(200, {"mode": "code", "query": q, "hits": []})
                return
            needle = q.lower()
            hits: list[dict[str, Any]] = []
            deadline = time.monotonic() + 2.0
            cur = None
            try:
                if ctx.commit_id is not None:
                    cur = ctx._conn().execute(
                        "SELECT path, text FROM files WHERE commit_id=? AND instr(lower(text), ?) > 0 ORDER BY path",
                        (ctx.commit_id, needle),
                    )
                else:
                    cur = ctx._conn().execute(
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
                            hits.append({
                                "path": p,
                                "line": lno,
                                "text": ln.strip()[:160],
                                "href": f"#code/{p}:{lno}",
                            })
                            if len(hits) >= limit:
                                break
                    if len(hits) >= limit:
                        break
            except sqlite3.Error as exc:
                self._send_json(500, {"error": str(exc)})
                return
            finally:
                if cur is not None:
                    cur.close()
            self._send_json(200, {"mode": "code", "query": q, "hits": hits})
            return

        kind = (qs.get("kind", [""])[0] or "").strip() or None
        try:
            res = ctx.run_tool("search_index", {"query": q, "kind": kind, "limit": limit})
        except sqlite3.Error as exc:
            self._send_json(500, {"error": str(exc)})
            return
        self._send_json(200, {"mode": "index", "query": q, "hits": res.get("results", [])})

    def _serve_static(self, route: str) -> None:
        sp = self._state.serve_path
        assert sp is not None
        clean = unquote(route).lstrip("/")

        if os.path.isfile(sp):
            base_dir = os.path.realpath(os.path.dirname(sp))
            if clean in ("", "index.html", os.path.basename(sp)):
                target = os.path.realpath(sp)
            elif clean.startswith(("data/", "chunks/", "exports/")):
                subdir = clean.split("/", 1)[0]
                allowed_root = os.path.realpath(os.path.join(base_dir, subdir))
                target = os.path.realpath(os.path.join(base_dir, clean))
                if not target.startswith(allowed_root + os.sep):
                    self._send_json(403, {"error": "forbidden path"})
                    return
            else:
                self._send_json(403, {"error": "forbidden path"})
                return
        elif os.path.isdir(sp):
            base_dir = os.path.realpath(sp)
            rel = "index.html" if clean == "" else clean
            target = os.path.realpath(os.path.join(base_dir, rel))
            if target != base_dir and not target.startswith(base_dir + os.sep):
                self._send_json(403, {"error": "forbidden path"})
                return
        else:
            self._send_json(404, {"error": "served path not found"})
            return

        if not os.path.isfile(target):
            self._send_json(404, {"error": "file not found"})
            return

        ctype, _ = mimetypes.guess_type(target)
        if not ctype:
            ctype = "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype = f"{ctype}; charset=utf-8"

        try:
            with open(target, "rb") as fh:
                data = fh.read()
        except OSError:
            self._send_json(500, {"error": "unable to read static file"})
            return

        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def create_server(
    db_path: str,
    serve_path: str | None = None,
    knowledge_dir: str | None = None,
    repo: str | None = None,
    harness_kind: str = "auto",
    agent_cmd: str | list[str] | None = None,
    model: str | None = None,
    host: str = "127.0.0.1",
    port: int = 8766,
    harness: BaseHarness | None = None,
) -> AssistHTTPServer:
    """Create and bind an AssistHTTPServer (use port=0 in tests for an ephemeral port)."""
    ctx = ContextBuilder(db_path=db_path, repo=repo)
    active_harness = harness or select_harness(
        harness_kind=harness_kind,
        agent_cmd=agent_cmd,
        model=model,
        cwd=repo or ctx.repo,
    )
    state = _AssistState(
        ctx=ctx,
        harness=active_harness,
        host=host,
        serve_path=serve_path,
        knowledge_dir=knowledge_dir,
        token=secrets.token_urlsafe(18),
        pair_code=_generate_pair_code(),
    )
    return AssistHTTPServer((host, int(port)), state)


def run_assist_server(
    db_path: str,
    serve_path: str | None = None,
    knowledge_dir: str | None = None,
    repo: str | None = None,
    harness_kind: str = "auto",
    agent_cmd: str | list[str] | None = None,
    model: str | None = None,
    host: str = "127.0.0.1",
    port: int = 8766,
    open_browser: bool = False,
    log: Callable[[str], None] = print,
    harness: BaseHarness | None = None,
) -> None:
    """Start the local Lantern Assist bridge server and block until Ctrl-C."""
    srv = create_server(
        db_path=db_path,
        serve_path=serve_path,
        knowledge_dir=knowledge_dir,
        repo=repo,
        harness_kind=harness_kind,
        agent_cmd=agent_cmd,
        model=model,
        host=host,
        port=port,
        harness=harness,
    )
    actual_port = srv.server_port
    base_url = f"http://{host}:{actual_port}"
    log(f"lantern assist listening on {base_url}")
    log(f"  harness:      {srv.assist_state.harness.label}")
    log(f"  project:      {srv.assist_state.ctx.project_title or db_path}")
    log(f"  pairing code: {srv.pair_code}")
    if knowledge_dir:
        log(f"  save notes:   {os.path.abspath(knowledge_dir)}")
    if serve_path:
        pair_url = f"{base_url}/#assist_token={srv.token}"
        log(f"  viewer URL:   {pair_url}")
        if open_browser:
            webbrowser.open(pair_url)
    else:
        log("  open your Lantern HTML page, click AI -> Local Harness, and enter the pairing code above.")

    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        log("\nlantern assist stopped.")
    finally:
        srv.server_close()
