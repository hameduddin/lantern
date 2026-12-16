"""Local ACP and CLI harness drivers for Lantern Assist.

Provides a uniform streaming interface across:
- ACPHarness: JSON-RPC 2.0 over stdio for ACP-compatible local coding agents
- ClaudeStreamHarness: Claude CLI stream-json subprocess in read-only mode
- OpenCodeHarness: HTTP/SSE client for a running `opencode serve` daemon
- probe_local_harnesses(): fast, non-blocking local CLI and loopback port probe
- extract_actions(): parser and validator for fenced `lantern-actions` JSON blocks
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

from lantern import __version__ as _LANTERN_VERSION

VALID_ACTION_TYPES = ("annotate", "highlight", "tour", "replace_note", "navigate")

_ACTION_FENCE_RE = re.compile(
    r"```[ \t]*lantern-actions[ \t]*\r?\n(.*?)\r?\n```",
    re.DOTALL | re.IGNORECASE,
)

EventCallback = Callable[[dict[str, Any]], None]


def extract_actions(full_text: str) -> tuple[list[dict[str, Any]], str]:
    """Extract validated Lantern spatial actions from fenced ```lantern-actions``` blocks.

    Returns (actions, clean_reply_text).
    """
    if not full_text:
        return [], ""

    actions: list[dict[str, Any]] = []

    def _collect(match: re.Match[str]) -> str:
        raw = match.group(1).strip()
        if not raw:
            return ""
        try:
            parsed = json.loads(raw)
        except ValueError:
            return match.group(0)

        candidates: list[Any]
        if isinstance(parsed, dict) and isinstance(parsed.get("actions"), list):
            candidates = parsed["actions"]
        elif isinstance(parsed, list):
            candidates = parsed
        elif isinstance(parsed, dict) and parsed.get("type"):
            candidates = [parsed]
        else:
            return match.group(0)

        found_valid = False
        for item in candidates:
            if isinstance(item, dict) and item.get("type") in VALID_ACTION_TYPES:
                actions.append(item)
                found_valid = True
        return "" if found_valid else match.group(0)

    cleaned = _ACTION_FENCE_RE.sub(_collect, full_text)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return actions, cleaned


def _terminate_proc(proc: subprocess.Popen[Any] | None) -> None:
    """Safely terminate, kill if needed, and reap a child subprocess."""
    if proc is None:
        return
    if proc.stdin is not None:
        with contextlib.suppress(OSError):
            proc.stdin.close()
    if proc.poll() is None:
        with contextlib.suppress(OSError):
            proc.terminate()
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                proc.kill()
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                proc.wait(timeout=2.0)
    else:
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            proc.wait(timeout=0.5)


class BaseHarness:
    """Common interface for all local assistant harnesses."""

    kind: str = "base"
    label: str = "Base"
    stateful: bool = False

    def stream_prompt(
        self,
        session_id: str,
        system_prompt: str,
        prompt_text: str,
        on_event: EventCallback,
        cancel_event: threading.Event | None = None,
    ) -> str:
        raise NotImplementedError

    def resolve_permission(self, perm_id: str, allow: bool) -> bool:
        return False

    def close(self) -> None:
        return None


# ----------------------------------------------------------------------
# 1. ACPHarness: JSON-RPC 2.0 over newline-delimited stdio


def _extract_acp_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        if content.get("type") == "text" and isinstance(content.get("text"), str):
            return content["text"]
        if isinstance(content.get("text"), str):
            return content["text"]
    if isinstance(content, list):
        return "".join(_extract_acp_text(item) for item in content)
    return ""


class ACPHarness(BaseHarness):
    """Spawns an ACP-speaking local agent subprocess and communicates over JSON-RPC 2.0 stdio."""

    kind = "acp"
    stateful = True

    def __init__(
        self,
        cmd: list[str],
        cwd: str | None = None,
        permission_timeout: float = 120.0,
        cancel_grace: float = 3.0,
        label: str | None = None,
    ):
        if not cmd:
            raise ValueError("ACPHarness requires a non-empty command list")
        self.cmd = list(cmd)
        self.label = label or f"ACP ({os.path.basename(self.cmd[0])})"
        self.cwd = os.path.abspath(cwd) if cwd else os.getcwd()
        self.permission_timeout = float(permission_timeout)
        self.cancel_grace = float(cancel_grace)

        self._proc: subprocess.Popen[str] | None = None
        self._reader_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._stderr_tail: list[str] = []

        self._write_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._turn_lock = threading.Lock()

        self._next_id = 1
        self._initialized = False
        self._closed = False
        self._sessions: dict[str, str] = {}
        self._pending_rpc: dict[int, dict[str, Any]] = {}
        self._pending_perms: dict[str, dict[str, Any]] = {}
        self._active_callback: EventCallback | None = None
        self._active_cancel: threading.Event | None = None
        self._active_chunks: list[str] = []

    def _ensure_started(self) -> None:
        with self._state_lock:
            if self._closed:
                raise RuntimeError("ACPHarness is closed")
            if self._proc is not None and self._proc.poll() is None:
                return
            self._initialized = False
            self._sessions.clear()
            self._stderr_tail.clear()
            cmd = list(self.cmd)
            if cmd and os.sep not in cmd[0]:
                resolved_bin = _find_cli_binary(cmd[0])
                if resolved_bin:
                    cmd[0] = resolved_bin
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=self.cwd,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            self._proc = proc
            self._reader_thread = threading.Thread(
                target=self._read_stdout_loop,
                args=(proc,),
                name="lantern-acp-stdout",
                daemon=True,
            )
            self._reader_thread.start()
            self._stderr_thread = threading.Thread(
                target=self._read_stderr_loop,
                args=(proc,),
                name="lantern-acp-stderr",
                daemon=True,
            )
            self._stderr_thread.start()

    def _read_stderr_loop(self, proc: subprocess.Popen[str]) -> None:
        if proc.stderr is None:
            return
        try:
            for line in proc.stderr:
                s = line.rstrip()
                if s:
                    with self._state_lock:
                        if self._proc is proc:
                            self._stderr_tail.append(s)
                            if len(self._stderr_tail) > 20:
                                del self._stderr_tail[:-20]
        except OSError:
            pass

    def _read_stdout_loop(self, proc: subprocess.Popen[str]) -> None:
        if proc.stdout is None:
            return
        try:
            for raw in proc.stdout:
                line = raw.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if isinstance(msg, dict):
                    with self._state_lock:
                        still_active = self._proc is proc
                    if not still_active:
                        break
                    self._handle_incoming(msg)
        except OSError:
            pass
        finally:
            with self._state_lock:
                is_current = self._proc is proc
            if is_current:
                self._fail_all_pending("ACP agent process exited unexpectedly")

    def _recycle_proc(self) -> None:
        with self._state_lock:
            proc = self._proc
            self._proc = None
            self._initialized = False
            self._sessions.clear()
        self._fail_all_pending("ACP agent recycled after cancel")
        _terminate_proc(proc)

    def _fail_all_pending(self, reason: str) -> None:
        with self._state_lock:
            rpcs = list(self._pending_rpc.values())
            self._pending_rpc.clear()
            perms = list(self._pending_perms.values())
            self._pending_perms.clear()
        for entry in rpcs:
            entry["error"] = {"code": -32000, "message": reason}
            entry["event"].set()
        for p in perms:
            p["allow"] = False
            p["event"].set()

    def _send_json(self, payload: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            raise RuntimeError("ACP subprocess is not running")
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._write_lock:
            proc.stdin.write(line)
            proc.stdin.flush()

    def _send_request(
        self,
        method: str,
        params: dict[str, Any],
        timeout: float | None = 60.0,
        cancel_event: threading.Event | None = None,
        on_cancel: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        with self._state_lock:
            req_id = self._next_id
            self._next_id += 1
            waiter: dict[str, Any] = {"event": threading.Event(), "result": None, "error": None}
            self._pending_rpc[req_id] = waiter

        self._send_json({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})

        waited = 0.0
        cancel_at: float | None = None
        step = 0.1
        while not waiter["event"].wait(timeout=step):
            waited += step
            if cancel_event is not None and cancel_event.is_set():
                if cancel_at is None:
                    cancel_at = time.monotonic()
                    if on_cancel is not None:
                        with contextlib.suppress(OSError, RuntimeError):
                            on_cancel()
                    self._cancel_pending_permissions()
                elif (time.monotonic() - cancel_at) >= self.cancel_grace:
                    with self._state_lock:
                        self._pending_rpc.pop(req_id, None)
                    self._recycle_proc()
                    return {}
            if timeout is not None and waited >= timeout:
                with self._state_lock:
                    self._pending_rpc.pop(req_id, None)
                raise TimeoutError(f"ACP request {method} timed out after {timeout:.0f}s")

        if waiter["error"] is not None:
            err = waiter["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            raise RuntimeError(f"ACP {method} error: {msg}")
        return waiter["result"] if isinstance(waiter["result"], dict) else {}

    def _cancel_pending_permissions(self) -> None:
        with self._state_lock:
            perms = list(self._pending_perms.values())
        for p in perms:
            p["cancelled"] = True
            p["event"].set()

    def _handle_incoming(self, msg: dict[str, Any]) -> None:
        # 1. Response to a client->server request
        if "id" in msg and "method" not in msg:
            req_id = msg.get("id")
            with self._state_lock:
                waiter = self._pending_rpc.pop(req_id, None)
            if waiter is not None:
                if "error" in msg and msg["error"] is not None:
                    waiter["error"] = msg["error"]
                else:
                    waiter["result"] = msg.get("result")
                waiter["event"].set()
            return

        method = msg.get("method")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        # 2. Server->client request requiring a response (permission request)
        if "id" in msg and method:
            req_id = msg["id"]
            if method == "session/request_permission":
                threading.Thread(
                    target=self._handle_permission_request,
                    args=(req_id, params),
                    name="lantern-acp-perm",
                    daemon=True,
                ).start()
            else:
                try:
                    self._send_json({
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32601, "message": f"Method not supported: {method}"},
                    })
                except OSError:
                    pass
            return

        # 3. Server->client notification (session/update)
        if method == "session/update":
            self._handle_session_update(params)

    def _handle_session_update(self, params: dict[str, Any]) -> None:
        cb = self._active_callback
        if cb is None:
            return
        update = params.get("update") if isinstance(params.get("update"), dict) else params
        kind = str(update.get("sessionUpdate") or update.get("type") or "")

        if kind == "agent_message_chunk":
            chunk = _extract_acp_text(update.get("content"))
            if chunk:
                self._active_chunks.append(chunk)
                cb({"type": "delta", "text": chunk})
        elif kind in ("tool_call", "tool_call_update"):
            name = str(
                update.get("title")
                or update.get("name")
                or update.get("kind")
                or update.get("toolCallId")
                or "tool"
            )
            raw_status = str(update.get("status") or "running").lower()
            status = "done" if raw_status in ("completed", "done", "failed", "cancelled", "error") else "running"
            detail = ""
            if isinstance(update.get("rawInput"), dict):
                detail = json.dumps(update["rawInput"], ensure_ascii=False)[:180]
            elif isinstance(update.get("detail"), str):
                detail = update["detail"][:180]
            cb({"type": "tool", "name": name, "status": status, "detail": detail})

    def _handle_permission_request(self, req_id: Any, params: dict[str, Any]) -> None:
        tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
        options = params.get("options") if isinstance(params.get("options"), list) else []
        title = str(tool_call.get("title") or params.get("title") or "Agent requested permission")
        detail_parts = []
        if tool_call.get("kind"):
            detail_parts.append(str(tool_call["kind"]))
        if tool_call.get("rawInput"):
            detail_parts.append(json.dumps(tool_call["rawInput"], ensure_ascii=False)[:240])
        elif params.get("detail"):
            detail_parts.append(str(params["detail"])[:240])
        detail = " - ".join(detail_parts)

        perm_id = secrets.token_hex(8)
        entry: dict[str, Any] = {
            "event": threading.Event(),
            "allow": None,
            "cancelled": False,
        }
        with self._state_lock:
            self._pending_perms[perm_id] = entry

        cb = self._active_callback
        if cb is not None:
            cb({"type": "permission", "id": perm_id, "title": title, "detail": detail})

        # Wait up to permission_timeout for POST /api/approve or cancellation
        waited = 0.0
        cancel_ev = self._active_cancel
        while not entry["event"].wait(timeout=0.1):
            waited += 0.1
            if cancel_ev is not None and cancel_ev.is_set():
                entry["cancelled"] = True
                break
            if waited >= self.permission_timeout:
                entry["cancelled"] = True
                break

        with self._state_lock:
            self._pending_perms.pop(perm_id, None)

        outcome = self._select_permission_outcome(options, entry["allow"], entry["cancelled"])
        try:
            self._send_json({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"outcome": outcome},
            })
        except (OSError, RuntimeError):
            pass

    @staticmethod
    def _select_permission_outcome(
        options: list[Any], allow: bool | None, cancelled: bool
    ) -> dict[str, Any]:
        if cancelled or allow is None:
            return {"outcome": "cancelled"}

        def _find_opt(preferred_kinds: tuple[str, ...]) -> str | None:
            for k in preferred_kinds:
                for opt in options:
                    if isinstance(opt, dict) and opt.get("kind") == k and opt.get("optionId"):
                        return str(opt["optionId"])
            return None

        if allow:
            opt_id = _find_opt(("allow_once", "allow_always")) or "allow_once"
            return {"outcome": "selected", "optionId": opt_id}
        rej_id = _find_opt(("reject_once", "reject_always"))
        if rej_id:
            return {"outcome": "selected", "optionId": rej_id}
        return {"outcome": "cancelled"}

    def resolve_permission(self, perm_id: str, allow: bool) -> bool:
        with self._state_lock:
            entry = self._pending_perms.get(perm_id)
            if entry is None:
                return False
            entry["allow"] = bool(allow)
            entry["event"].set()
            return True

    def _ensure_session(self, session_id: str) -> tuple[str, bool]:
        self._ensure_started()
        if not self._initialized:
            self._send_request(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {
                        "fs": {"readTextFile": False, "writeTextFile": False},
                        "terminal": False,
                    },
                    "clientInfo": {"name": "lantern-assist", "version": _LANTERN_VERSION},
                },
                timeout=30.0,
            )
            self._initialized = True

        if session_id in self._sessions:
            return self._sessions[session_id], False

        res = self._send_request(
            "session/new",
            {"cwd": self.cwd, "mcpServers": []},
            timeout=30.0,
        )
        acp_sid = str(res.get("sessionId") or session_id)
        self._sessions[session_id] = acp_sid
        return acp_sid, True

    def stream_prompt(
        self,
        session_id: str,
        system_prompt: str,
        prompt_text: str,
        on_event: EventCallback,
        cancel_event: threading.Event | None = None,
    ) -> str:
        with self._turn_lock:
            self._active_callback = on_event
            self._active_cancel = cancel_event
            self._active_chunks = []
            try:
                acp_sid, is_new = self._ensure_session(session_id)
                if is_new and system_prompt:
                    combined = f"{system_prompt}\n\n{prompt_text}"
                elif system_prompt and "Current user intent:" in system_prompt and "Current user intent:" not in prompt_text:
                    idx = system_prompt.rfind("Current user intent:")
                    intent_block = system_prompt[idx:].strip()
                    combined = f"{intent_block}\n\n{prompt_text}"
                else:
                    combined = prompt_text

                def _send_cancel() -> None:
                    self._send_json({
                        "jsonrpc": "2.0",
                        "method": "session/cancel",
                        "params": {"sessionId": acp_sid},
                    })

                res = self._send_request(
                    "session/prompt",
                    {
                        "sessionId": acp_sid,
                        "prompt": [{"type": "text", "text": combined}],
                    },
                    timeout=300.0,
                    cancel_event=cancel_event,
                    on_cancel=_send_cancel,
                )
                full_text = "".join(self._active_chunks)
                if not full_text and isinstance(res, dict):
                    fallback = _extract_acp_text(res.get("content") or res.get("text"))
                    if fallback:
                        full_text = fallback
                        on_event({"type": "delta", "text": fallback})
                return full_text
            finally:
                self._active_callback = None
                self._active_cancel = None

    def close(self) -> None:
        with self._state_lock:
            self._closed = True
            proc = self._proc
            self._proc = None
        self._fail_all_pending("ACPHarness closed")
        _terminate_proc(proc)


# ----------------------------------------------------------------------
# 2. ClaudeStreamHarness: `claude -p --output-format stream-json --verbose`


class ClaudeStreamHarness(BaseHarness):
    """Runs the local Claude CLI in non-interactive read-only streaming JSON mode."""

    kind = "claude"
    stateful = False

    def __init__(
        self,
        binary: str = "claude",
        model: str | None = None,
        cwd: str | None = None,
    ):
        self.binary = binary
        self.model = model
        self.cwd = os.path.abspath(cwd) if cwd else os.getcwd()
        self.label = f"Claude CLI ({model})" if model else "Claude CLI"
        self._active_procs: set[subprocess.Popen[str]] = set()
        self._lock = threading.Lock()

    def stream_prompt(
        self,
        session_id: str,
        system_prompt: str,
        prompt_text: str,
        on_event: EventCallback,
        cancel_event: threading.Event | None = None,
    ) -> str:
        resolved = _find_cli_binary(self.binary) or self.binary
        cmd = [
            resolved,
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--permission-mode",
            "plan",
            "--tools",
            "",
        ]
        if self.model:
            cmd.extend(["--model", self.model])

        stdin_payload = prompt_text
        if system_prompt:
            if len(system_prompt) <= 8000:
                cmd.extend(["--append-system-prompt", system_prompt])
            else:
                stdin_payload = f"{system_prompt}\n\n{prompt_text}"

        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=self.cwd,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        with self._lock:
            self._active_procs.add(proc)

        # Feed prompt on stdin and close stdin so CLI begins streaming immediately.
        def _feed_stdin() -> None:
            try:
                if proc.stdin is not None:
                    proc.stdin.write(stdin_payload)
                    proc.stdin.close()
            except OSError:
                pass

        threading.Thread(target=_feed_stdin, daemon=True).start()

        # Drain stderr continuously so --verbose logs cannot fill the OS pipe buffer.
        stderr_lines: list[str] = []

        def _drain_stderr() -> None:
            if proc.stderr is None:
                return
            try:
                for ln in proc.stderr:
                    s = ln.rstrip()
                    if s:
                        stderr_lines.append(s)
                        if len(stderr_lines) > 200:
                            del stderr_lines[:-200]
            except OSError:
                pass

        stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
        stderr_thread.start()

        # Monitor cancel_event asynchronously so blocking readline unblocks cleanly.
        stop_watch = threading.Event()
        if cancel_event is not None:
            def _watch_cancel() -> None:
                while not stop_watch.wait(0.1):
                    if cancel_event.is_set():
                        if proc.poll() is None:
                            try:
                                proc.terminate()
                            except OSError:
                                pass
                        return
            threading.Thread(target=_watch_cancel, daemon=True).start()

        accumulated = ""
        emitted_stream_deltas = False
        tool_names: dict[str, str] = {}

        try:
            assert proc.stdout is not None
            for raw in proc.stdout:
                if cancel_event is not None and cancel_event.is_set():
                    break
                line = raw.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                etype = ev.get("type")

                if etype == "stream_event":
                    inner = ev.get("event") if isinstance(ev.get("event"), dict) else {}
                    delta = inner.get("delta") if isinstance(inner.get("delta"), dict) else {}
                    if delta.get("type") == "text_delta" and isinstance(delta.get("text"), str):
                        chunk = delta["text"]
                        emitted_stream_deltas = True
                        accumulated += chunk
                        on_event({"type": "delta", "text": chunk})

                elif etype == "assistant":
                    msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
                    blocks = msg.get("content") if isinstance(msg.get("content"), list) else []
                    for blk in blocks:
                        if not isinstance(blk, dict):
                            continue
                        btype = blk.get("type")
                        if btype == "text" and isinstance(blk.get("text"), str) and not emitted_stream_deltas:
                            txt = blk["text"]
                            if txt.startswith(accumulated):
                                chunk = txt[len(accumulated):]
                                if chunk:
                                    accumulated = txt
                                    on_event({"type": "delta", "text": chunk})
                            else:
                                accumulated += txt
                                on_event({"type": "delta", "text": txt})
                        elif btype == "tool_use":
                            tid = str(blk.get("id") or "")
                            name = str(blk.get("name") or "tool")
                            if tid:
                                tool_names[tid] = name
                            detail = json.dumps(blk.get("input") or {}, ensure_ascii=False)[:180]
                            on_event({"type": "tool", "name": name, "status": "running", "detail": detail})

                elif etype == "user":
                    msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
                    blocks = msg.get("content") if isinstance(msg.get("content"), list) else []
                    for blk in blocks:
                        if isinstance(blk, dict) and blk.get("type") == "tool_result":
                            tid = str(blk.get("tool_use_id") or "")
                            name = tool_names.get(tid, "tool")
                            on_event({"type": "tool", "name": name, "status": "done", "detail": ""})

                elif etype == "result":
                    if ev.get("is_error"):
                        err_msg = str(ev.get("result") or "Claude CLI reported an error")
                        raise RuntimeError(err_msg)
                    res_text = ev.get("result")
                    if isinstance(res_text, str) and res_text and not accumulated:
                        accumulated = res_text
                        on_event({"type": "delta", "text": res_text})

            rc = proc.wait(timeout=10.0)
            stderr_thread.join(timeout=1.0)
            if rc != 0 and not (cancel_event is not None and cancel_event.is_set()):
                stderr_text = "\n".join(stderr_lines[-20:]).strip()
                if not accumulated:
                    raise RuntimeError(stderr_text or f"claude exited with status {rc}")
            return accumulated
        finally:
            stop_watch.set()
            with self._lock:
                self._active_procs.discard(proc)
            _terminate_proc(proc)

    def close(self) -> None:
        with self._lock:
            procs = list(self._active_procs)
            self._active_procs.clear()
        for p in procs:
            _terminate_proc(p)


# ----------------------------------------------------------------------
# 3. OpenCodeHarness: HTTP / SSE bridge to `opencode serve`


class OpenCodeHarness(BaseHarness):
    """Connects over loopback HTTP to a running `opencode serve` server."""

    kind = "opencode"
    stateful = True

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:4096",
        model: str | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.label = f"OpenCode ({self.base_url})"
        self._sessions: dict[str, str] = {}
        self._lock = threading.Lock()

    def _http_json(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        timeout: float = 30.0,
    ) -> Any:
        url = self.base_url + path
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {}

    def _ensure_session(self, session_id: str) -> str:
        with self._lock:
            existing = self._sessions.get(session_id)
        if existing:
            return existing
        res = self._http_json("POST", "/session", {"title": f"Lantern Assist ({session_id[:8]})"})
        oc_id = str(res.get("id") or res.get("sessionID") or "")
        if not oc_id:
            raise RuntimeError("OpenCode /session did not return a session id")
        with self._lock:
            self._sessions[session_id] = oc_id
        return oc_id

    def stream_prompt(
        self,
        session_id: str,
        system_prompt: str,
        prompt_text: str,
        on_event: EventCallback,
        cancel_event: threading.Event | None = None,
    ) -> str:
        oc_sid = self._ensure_session(session_id)
        payload: dict[str, Any] = {
            "parts": [{"type": "text", "text": prompt_text}],
        }
        if system_prompt:
            payload["system"] = system_prompt
        if self.model:
            if "/" in self.model:
                prov, mid = self.model.split("/", 1)
                payload["model"] = {"providerID": prov, "modelID": mid}
            else:
                payload["model"] = self.model

        url = f"{self.base_url}/session/{oc_sid}/message"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "text/event-stream, application/json",
            },
        )

        accumulated = ""
        try:
            with urllib.request.urlopen(req, timeout=180.0) as resp:
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if "text/event-stream" in ctype:
                    for raw_line in resp:
                        if cancel_event is not None and cancel_event.is_set():
                            self._abort_session(oc_sid)
                            break
                        line = raw_line.decode("utf-8", errors="replace").strip()
                        if not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if not data_str or data_str == "[DONE]":
                            continue
                        try:
                            ev = json.loads(data_str)
                        except ValueError:
                            continue
                        chunk = self._extract_sse_delta(ev)
                        if chunk:
                            accumulated += chunk
                            on_event({"type": "delta", "text": chunk})
                else:
                    raw_body = resp.read().decode("utf-8", errors="replace")
                    parsed = json.loads(raw_body) if raw_body.strip() else {}
                    parts = parsed.get("parts") if isinstance(parsed, dict) else None
                    if isinstance(parts, list):
                        for p in parts:
                            if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str):
                                accumulated += p["text"]
                                on_event({"type": "delta", "text": p["text"]})
                    elif isinstance(parsed, dict) and isinstance(parsed.get("text"), str):
                        accumulated = parsed["text"]
                        on_event({"type": "delta", "text": accumulated})
        except urllib.error.URLError as exc:
            raise RuntimeError(f"OpenCode request failed: {exc}") from exc

        return accumulated

    @staticmethod
    def _extract_sse_delta(ev: Any) -> str:
        if not isinstance(ev, dict):
            return ""
        if isinstance(ev.get("delta"), str):
            return ev["delta"]
        if isinstance(ev.get("text"), str):
            return ev["text"]
        props = ev.get("properties")
        if isinstance(props, dict):
            if isinstance(props.get("delta"), str):
                return props["delta"]
            part = props.get("part")
            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                return part["text"]
        return ""

    def _abort_session(self, oc_sid: str) -> None:
        with contextlib.suppress(OSError, urllib.error.URLError, ValueError):
            self._http_json("POST", f"/session/{oc_sid}/abort", {}, timeout=2.0)


# ----------------------------------------------------------------------
# 4. Local harness probe and factory


def _tcp_open(host: str, port: int, timeout: float = 0.15) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _http_probe(url: str, timeout: float = 0.15) -> bool:
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= resp.status < 500
    except (OSError, urllib.error.URLError, ValueError):
        return False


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


def probe_local_harnesses() -> list[dict[str, Any]]:
    """Fast non-blocking probe of local CLI harnesses and loopback AI servers."""
    found: list[dict[str, Any]] = []

    cli_specs = [
        ("claude", "claude", "Claude CLI"),
        ("agy", "acp", "Antigravity CLI"),
        ("codex", "acp", "Codex CLI"),
        ("gemini", "acp", "Gemini CLI"),
        ("opencode", "opencode", "OpenCode CLI"),
    ]
    for binary, kind, label in cli_specs:
        path = _find_cli_binary(binary)
        if path:
            found.append({
                "id": binary,
                "kind": kind,
                "label": label,
                "available": True,
                "path": path,
            })

    http_specs = [
        ("opencode-serve", "opencode", "OpenCode Server", "127.0.0.1", 4096, "/global/health"),
        ("ollama", "openai-local", "Ollama", "127.0.0.1", 11434, "/v1/models"),
        ("lmstudio", "openai-local", "LM Studio", "127.0.0.1", 1234, "/v1/models"),
    ]
    for hid, kind, label, host, port, path in http_specs:
        if _tcp_open(host, port, timeout=0.15):
            url = f"http://{host}:{port}"
            ok = _http_probe(url + path, timeout=0.15)
            found.append({
                "id": hid,
                "kind": kind,
                "label": label,
                "available": True,
                "healthy": ok,
                "url": url,
            })

    return found


class OpenAICompatStreamHarness(BaseHarness):
    """Streaming OpenAI-compatible HTTP SSE harness (Ollama, LM Studio, OpenRouter, OpenAI, DeepSeek)."""

    kind = "openai-compat"

    def __init__(
        self,
        base_url: str,
        model: str | None = None,
        api_key_env: str | None = None,
        label: str | None = None,
        timeout: int = 180,
    ):
        self.base_url = (base_url or "http://127.0.0.1:11434/v1").rstrip("/")
        if self.base_url.endswith("/chat/completions"):
            self.base_url = self.base_url[: -len("/chat/completions")].rstrip("/")
        self.model = model or ""
        self.api_key_env = api_key_env or ""
        self.label = label or f"OpenAI-compatible ({self.base_url})"
        self.timeout = timeout

    def _resolve_model(self) -> str:
        if self.model:
            return self.model
        from lantern.llm_config import _probe_models_url

        models = _probe_models_url(f"{self.base_url}/models", timeout=2.0)
        if models:
            self.model = models[0]
            return self.model
        return "openrouter/free" if "openrouter.ai" in self.base_url else "gpt-4.1-mini"

    def stream_prompt(
        self,
        session_id: str,
        system_prompt: str,
        prompt_text: str,
        on_event: EventCallback,
        cancel_event: threading.Event | None = None,
    ) -> str:
        import urllib.error
        import urllib.request

        api_key = os.environ.get(self.api_key_env, "") if self.api_key_env else ""
        model = self._resolve_model()
        body = {
            "model": model,
            "stream": True,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": prompt_text},
            ],
        }
        headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        if "openrouter.ai" in self.base_url:
            headers["X-Title"] = "Lantern"
        req = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        acc: list[str] = []
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                for raw_line in resp:
                    if cancel_event is not None and cancel_event.is_set():
                        break
                    line = raw_line.decode("utf-8", "replace").strip()
                    if not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if not data_str or data_str == "[DONE]":
                        continue
                    try:
                        chunk = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    delta = (((chunk.get("choices") or [{}])[0].get("delta")) or {}).get("content") or ""
                    if delta:
                        acc.append(delta)
                        on_event({"type": "delta", "text": delta})
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", "replace")[:300]
            except OSError:
                pass
            raise RuntimeError(f"{self.label} HTTP {exc.code}: {err_body or exc}") from exc
        except (urllib.error.URLError, OSError) as exc:
            raise RuntimeError(f"{self.label} connection error: {exc}") from exc
        return "".join(acc)


def select_harness(
    harness_kind: str = "auto",
    agent_cmd: str | list[str] | None = None,
    model: str | None = None,
    cwd: str | None = None,
    opencode_url: str = "http://127.0.0.1:4096",
    base_url: str | None = None,
    api_key_env: str | None = None,
    label: str | None = None,
) -> BaseHarness:
    """Instantiate the requested harness or auto-select the best local one."""
    if agent_cmd:
        cmd = shlex.split(agent_cmd) if isinstance(agent_cmd, str) else list(agent_cmd)
        return ACPHarness(cmd=cmd, cwd=cwd)

    kind = (harness_kind or "auto").lower().strip()
    if kind == "claude":
        return ClaudeStreamHarness(binary=_find_cli_binary("claude") or "claude", model=model, cwd=cwd)
    if kind in ("agy", "agy-cli"):
        return ACPHarness(cmd=[_find_cli_binary("agy") or "agy", "acp"], cwd=cwd, label=label or "Antigravity CLI")
    if kind in ("codex", "codex-cli"):
        return ACPHarness(cmd=[_find_cli_binary("codex") or "codex", "--acp"], cwd=cwd, label=label or "Codex CLI")
    if kind in ("gemini", "gemini-cli"):
        return ACPHarness(cmd=[_find_cli_binary("gemini") or "gemini", "--experimental-acp"], cwd=cwd, label=label or "Gemini CLI")
    if kind == "opencode":
        return OpenCodeHarness(base_url=opencode_url, model=model)
    if kind == "openai-compat":
        return OpenAICompatStreamHarness(
            base_url=base_url or "http://127.0.0.1:11434/v1",
            model=model,
            api_key_env=api_key_env,
            label=label,
        )
    if kind == "acp":
        raise ValueError("harness_kind='acp' requires agent_cmd")

    if kind == "auto":
        probed = probe_local_harnesses()
        by_id = {p["id"]: p for p in probed}
        if "opencode-serve" in by_id and by_id["opencode-serve"].get("healthy"):
            return OpenCodeHarness(base_url=by_id["opencode-serve"]["url"], model=model)
        if "claude" in by_id:
            return ClaudeStreamHarness(binary=by_id["claude"]["path"], model=model, cwd=cwd)
        if "agy" in by_id:
            return ACPHarness(cmd=[by_id["agy"]["path"], "acp"], cwd=cwd, label="Antigravity CLI")
        if "codex" in by_id:
            return ACPHarness(cmd=[by_id["codex"]["path"], "--acp"], cwd=cwd, label="Codex CLI")
        if "opencode" in by_id:
            return ACPHarness(cmd=[by_id["opencode"]["path"], "acp"], cwd=cwd, label="OpenCode CLI")
        if "gemini" in by_id:
            return ACPHarness(cmd=[by_id["gemini"]["path"], "--experimental-acp"], cwd=cwd, label="Gemini CLI")
        if "ollama" in by_id and by_id["ollama"].get("healthy"):
            return OpenAICompatStreamHarness(base_url=by_id["ollama"]["url"] + "/v1", model=model, label="Ollama")
        if "lmstudio" in by_id and by_id["lmstudio"].get("healthy"):
            return OpenAICompatStreamHarness(base_url=by_id["lmstudio"]["url"] + "/v1", model=model, label="LM Studio")
        # Fallback to Claude CLI (will report clean error if invoked when uninstalled)
        return ClaudeStreamHarness(binary="claude", model=model, cwd=cwd)

    raise ValueError(f"Unsupported harness_kind: {harness_kind!r}")


def select_harness_by_id(agent_id: str, *, cwd: str | None = None, model: str | None = None) -> BaseHarness:
    """Instantiate a specific detected local agent by its probe id."""
    aid = (agent_id or "").strip().lower()
    probed = {p["id"]: p for p in probe_local_harnesses() if p.get("available")}
    if aid not in probed:
        raise ValueError(f"Local agent {agent_id!r} is not currently available")
    info = probed[aid]
    if aid == "claude":
        return ClaudeStreamHarness(binary=info["path"], model=model, cwd=cwd)
    if aid == "agy":
        return ACPHarness(cmd=[info["path"], "acp"], cwd=cwd, label="Antigravity CLI")
    if aid == "codex":
        return ACPHarness(cmd=[info["path"], "--acp"], cwd=cwd, label="Codex CLI")
    if aid == "gemini":
        return ACPHarness(cmd=[info["path"], "--experimental-acp"], cwd=cwd, label="Gemini CLI")
    if aid == "opencode":
        return ACPHarness(cmd=[info["path"], "acp"], cwd=cwd, label="OpenCode CLI")
    if aid == "opencode-serve":
        return OpenCodeHarness(base_url=info.get("url") or "http://127.0.0.1:4096", model=model)
    if aid == "ollama":
        return OpenAICompatStreamHarness(base_url=(info.get("url") or "http://127.0.0.1:11434") + "/v1", model=model, label="Ollama")
    if aid == "lmstudio":
        return OpenAICompatStreamHarness(base_url=(info.get("url") or "http://127.0.0.1:1234") + "/v1", model=model, label="LM Studio")
    raise ValueError(f"Unsupported local agent id: {agent_id!r}")
