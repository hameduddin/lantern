"""Budgeted 5-tier context builder and read-only Lantern tool executor.

Reads a Lantern SQLite database (lantern.sqlite or an index database) strictly
read-only via per-thread sqlite3 connections and produces token-budgeted context
packs with per-thread delta compression and recency-weighted attention trails.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import math
import os
import re
import sqlite3
import threading
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

HALF_LIFE_SEC = 300.0
MAX_CODE_LINES = 120
DEFAULT_BUDGET_TOKENS = 3500

EVENT_WEIGHTS = {
    "pin": 5.0,
    "lookup": 3.0,
    "lookup-go": 3.0,
    "jump": 3.0,
    "dive": 2.0,
    "view": 2.0,
    "open": 2.0,
    "navigate": 2.0,
    "equation": 2.0,
    "preview": 1.0,
    "hover": 1.0,
}

NAV_EVENT_TYPES = frozenset({
    "view",
    "dive",
    "open",
    "navigate",
    "lookup",
    "lookup-go",
    "jump",
    "preview",
    "pin",
    "equation",
})

SYSTEM_PROMPT_TEMPLATE = """You are Lantern Assist, a concise code-exploration assistant embedded inside the Lantern spatial viewer.

Rules:
- Be direct, factual, and concise. Use plain language.
- Do not use analogies. Do not use em dashes or en dashes.
- Ground every claim in the provided code, graph edges, notes, and equations.
- Cite real targets from context using Lantern links like `#f/<path>`, `#s/<id>`, `#c/<concept_id>`, or `#l/<layer_id>`.
- If deeper code, graph neighbors, or equations are needed, rely on the read-only Lantern tools (search_index, get_symbol, read_lines, get_graph_neighbors, get_equation).

Spatial viewer actions:
When the user's intent fits an in-viewer spatial action, append ONE fenced JSON block at the end of your reply using the exact tag `lantern-actions`:
```lantern-actions
{{"actions": [...]}}
```
Supported action objects:
1. `annotate` (best for intent=explain on a code block or symbol):
   {{"type": "annotate", "path": "src/a.py", "start_line": 10, "end_line": 20, "title": "Short title", "text": "Concise explanation."}}
2. `highlight` (best for intent=trace or "what depends on X"):
   {{"type": "highlight", "targets": ["#f/src/a.py", "#s/123"], "caption": "Short caption"}}
3. `tour` (best for "walk me through" or multi-step traces):
   {{"type": "tour", "title": "Short title", "steps": [{{"target": "#f/src/a.py", "title": "Step 1", "caption": "1-2 sentences.", "path": "src/a.py", "start_line": 1, "end_line": 20}}]}}
4. `replace_note` (best for intent=plain or "rewrite in plain English"):
   {{"type": "replace_note", "target": "file:src/a.py", "text": "Plain English note."}}
5. `navigate` (jump the viewer to a target):
   {{"type": "navigate", "hash": "#f/src/a.py"}}

Current user intent: {intent}.
{intent_hint}"""

INTENT_HINTS = {
    "explain": "Prefer an `annotate` action anchored to the active code range or symbol, paired with a brief reply.",
    "trace": "Prefer a `highlight` or `tour` action covering the concrete call/dependency path, citing real targets.",
    "plain": "Prefer a `replace_note` action with clear plain English for the focused target.",
    "ask": "Give a direct reply; include a spatial action only when it genuinely clarifies the answer.",
}


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, len(text) // 4)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _truncate_tokens(text: str, max_tokens: int) -> str:
    if max_tokens <= 0 or not text:
        return ""
    limit = max_tokens * 4
    if len(text) <= limit:
        return text
    cut = text[:limit]
    nl = cut.rfind("\n")
    if nl > limit // 2:
        cut = cut[:nl]
    return cut.rstrip() + "\n... [truncated]"


def _first_sentences(text: str | None, count: int = 2, max_chars: int = 280) -> str:
    if not text:
        return ""
    cleaned = " ".join(text.split())
    parts = re.split(r"(?<=[.!?])\s+", cleaned)
    joined = " ".join(parts[:count])
    if len(joined) > max_chars:
        joined = joined[: max_chars - 3].rstrip() + "..."
    return joined


def _one_line(text: str | None, max_chars: int = 140) -> str:
    if not text:
        return ""
    s = " ".join(text.split())
    if len(s) > max_chars:
        return s[: max_chars - 3].rstrip() + "..."
    return s


def _parse_ts(raw: Any) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        v = float(raw)
        return v / 1000.0 if v > 1e11 else v
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        try:
            v = float(s)
            return v / 1000.0 if v > 1e11 else v
        except ValueError:
            pass
        try:
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            return datetime.datetime.fromisoformat(s).timestamp()
        except ValueError:
            return None
    return None


def _number_lines(lines: list[str], start: int, end: int) -> str:
    total = len(lines)
    if total == 0:
        return ""
    a = max(1, start)
    b = min(total, end)
    if b < a:
        return ""
    if b - a + 1 > MAX_CODE_LINES:
        b = a + MAX_CODE_LINES - 1
    width = len(str(b))
    return "\n".join(f"{i:>{width}}| {lines[i - 1]}" for i in range(a, b + 1))


def _sanitize_fts_query(query: str) -> str:
    tokens = re.findall(r"[A-Za-z0-9_./:-]+", query or "")
    if not tokens:
        return ""
    return " ".join('"' + t.replace('"', '""') + '"' for t in tokens[:10])


class ContextBuilder:
    """Thread-safe read-only context packer and tool runner for a Lantern DB."""

    def __init__(self, db_path: str, repo: str | None = None):
        self.db_path = os.path.abspath(db_path)
        self.repo = repo
        self._uri = Path(self.db_path).as_uri() + "?mode=ro"
        self._local = threading.local()
        self._conns: list[sqlite3.Connection] = []
        self._conns_lock = threading.Lock()
        self._tables: set[str] = set()
        self.commit_id: int | None = None
        self.project_title: str = ""
        self.project_plain: str = ""
        self.top_concepts: list[dict[str, Any]] = []
        self.all_concepts: dict[str, dict[str, Any]] = {}
        self.layers: list[dict[str, Any]] = []
        self.layers_by_id: dict[str, dict[str, Any]] = {}
        self.file_to_concepts: dict[str, list[str]] = defaultdict(list)
        self.file_to_layer: dict[str, str] = {}
        self._layer_breaks_cache: list[dict[str, Any]] | None = None
        self._diff_cache: dict[str, Any] | None = None
        self._diff_loaded: bool = False
        self._cache_lock = threading.Lock()

        self._load_orientation()

    def _conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = sqlite3.connect(self._uri, uri=True, check_same_thread=False)
            c.row_factory = sqlite3.Row
            self._local.conn = c
            with self._conns_lock:
                self._conns.append(c)
        return c

    def close(self) -> None:
        with self._conns_lock:
            conns = list(self._conns)
            self._conns.clear()
        for c in conns:
            try:
                c.close()
            except sqlite3.Error:
                pass
        if hasattr(self._local, "conn"):
            self._local.conn = None

    def _has(self, table: str) -> bool:
        return table in self._tables

    def _q(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        return [dict(r) for r in self._conn().execute(sql, params).fetchall()]

    def _one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        row = self._conn().execute(sql, params).fetchone()
        return dict(row) if row is not None else None

    def _load_orientation(self) -> None:
        rows = self._conn().execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
        ).fetchall()
        self._tables = {r[0] for r in rows}

        if self._has("knowledge_meta"):
            row = self._one("SELECT value FROM knowledge_meta WHERE key='commit_id'")
            if row and row.get("value"):
                try:
                    self.commit_id = int(row["value"])
                except ValueError:
                    self.commit_id = None

        if self.commit_id is None and self._has("commits"):
            row = self._one("SELECT id FROM commits ORDER BY id DESC LIMIT 1")
            if row:
                self.commit_id = int(row["id"])

        if self._has("projects"):
            prow = self._one("SELECT name, root FROM projects ORDER BY id DESC LIMIT 1")
            if prow:
                self.project_title = prow.get("name") or ""
                if not self.repo and prow.get("root"):
                    self.repo = prow["root"]

        if self._has("project_note"):
            pn = self._one("SELECT title, plain FROM project_note WHERE target='top'")
            if pn:
                if pn.get("title"):
                    self.project_title = pn["title"]
                self.project_plain = pn.get("plain") or ""

        if self._has("concepts"):
            crows = self._q(
                "SELECT id, parent, title, plain, sort_order, seq FROM concepts "
                "ORDER BY coalesce(sort_order, seq), seq"
            )
            for c in crows:
                self.all_concepts[c["id"]] = c
                if not c.get("parent"):
                    self.top_concepts.append(c)

        if self._has("concept_members"):
            for r in self._q("SELECT concept_id, path FROM concept_members ORDER BY seq"):
                self.file_to_concepts[r["path"]].append(r["concept_id"])

        if self._has("layers"):
            lrows = self._q(
                "SELECT id, title, plain, sort_order, seq, side FROM layers "
                "ORDER BY coalesce(sort_order, seq), seq"
            )
            members_by_layer: dict[str, list[str]] = defaultdict(list)
            if self._has("layer_members"):
                for r in self._q("SELECT layer_id, path FROM layer_members ORDER BY seq"):
                    members_by_layer[r["layer_id"]].append(r["path"])
                    self.file_to_layer[r["path"]] = r["layer_id"]
            for i, lyr in enumerate(lrows):
                entry = {
                    "id": lyr["id"],
                    "title": lyr.get("title") or lyr["id"],
                    "plain": lyr.get("plain") or "",
                    "order": lyr["sort_order"] if lyr.get("sort_order") is not None else float(i),
                    "side": bool(lyr.get("side")),
                    "members": members_by_layer.get(lyr["id"], []),
                }
                self.layers.append(entry)
                self.layers_by_id[entry["id"]] = entry

    # ------------------------------------------------------------------
    # Internal DB helpers

    def _file_row(self, path: str) -> dict[str, Any] | None:
        if not path:
            return None
        norm = path.lstrip("/")
        if self._has("files"):
            if self.commit_id is not None:
                r = self._one(
                    "SELECT id, path, language, line_count, text FROM files "
                    "WHERE commit_id=? AND path=?",
                    (self.commit_id, norm),
                )
            else:
                r = self._one(
                    "SELECT id, path, language, line_count, text FROM files WHERE path=?",
                    (norm,),
                )
            if r:
                return r
        if self._has("extra_files"):
            r = self._one("SELECT path, text FROM extra_files WHERE path=?", (norm,))
            if r and r.get("text") is not None:
                return {
                    "id": None,
                    "path": r["path"],
                    "language": None,
                    "line_count": len(r["text"].split("\n")),
                    "text": r["text"],
                }
        return None

    def _file_note(self, path: str) -> str:
        if not self._has("file_notes") or not path:
            return ""
        r = self._one("SELECT plain FROM file_notes WHERE path=?", (path,))
        return (r or {}).get("plain") or ""

    def _symbol_note(self, sym: dict[str, Any]) -> str:
        if not self._has("symbol_notes"):
            return ""
        sid = sym.get("id")
        if sid is not None:
            r = self._one("SELECT plain FROM symbol_notes WHERE symbol_id=?", (sid,))
            if r and r.get("plain"):
                return r["plain"]
        qname = sym.get("qualified_name") or ""
        path = sym.get("path") or ""
        if qname and path:
            r = self._one(
                "SELECT plain FROM symbol_notes WHERE qualified_name=? AND path=?",
                (qname, path),
            )
            if r and r.get("plain"):
                return r["plain"]
        if qname:
            r = self._one("SELECT plain FROM symbol_notes WHERE qualified_name=?", (qname,))
            if r and r.get("plain"):
                return r["plain"]
        return ""

    def _symbol_math_labels(self, sym: dict[str, Any]) -> list[str]:
        labels: list[str] = []
        seen: set[str] = set()

        def add(lab: str | None) -> None:
            if lab and lab not in seen:
                seen.add(lab)
                labels.append(lab)

        if self._has("symbol_notes"):
            sid = sym.get("id")
            r = self._one("SELECT math FROM symbol_notes WHERE symbol_id=?", (sid,)) if sid else None
            if r and r.get("math"):
                try:
                    for x in json.loads(r["math"]):
                        add(str(x))
                except (ValueError, TypeError):
                    pass
        path = sym.get("path")
        a, b = sym.get("start_line"), sym.get("end_line")
        if self._has("im_tags") and path and a and b:
            for r in self._q(
                "SELECT DISTINCT label FROM im_tags WHERE path=? AND line BETWEEN ? AND ? LIMIT 6",
                (path, a, b),
            ):
                add(r["label"])
        if self._has("math_anchors") and sym.get("qualified_name"):
            q = sym["qualified_name"]
            for r in self._q("SELECT label, symbols FROM math_anchors"):
                try:
                    syms = json.loads(r["symbols"] or "[]")
                except (ValueError, TypeError):
                    syms = []
                if q in syms:
                    add(r["label"])
        return labels[:6]

    def _resolve_symbol(self, ref: Any) -> dict[str, Any] | None:
        if not self._has("symbols") or ref is None:
            return None
        base_sql = (
            "SELECT s.id, s.name, s.qualified_name, s.display_name, s.kind, "
            "s.start_line, s.end_line, s.signature, s.documentation, s.file_id, f.path "
            "FROM symbols s JOIN files f ON f.id=s.file_id "
        )
        cclause = "s.commit_id=? AND " if self.commit_id is not None else ""
        cparam = (self.commit_id,) if self.commit_id is not None else ()

        if isinstance(ref, int) or (isinstance(ref, str) and ref.isdigit()):
            return self._one(base_sql + f"WHERE {cclause}s.id=?", cparam + (int(ref),))

        s = str(ref).strip()
        if s.startswith("#s/"):
            s = s[3:]
        elif s.startswith("symbol:"):
            s = s[7:]
        if s.isdigit():
            return self._one(base_sql + f"WHERE {cclause}s.id=?", cparam + (int(s),))

        if "@" in s:
            qname, path = s.split("@", 1)
            row = self._one(
                base_sql + f"WHERE {cclause}s.qualified_name=? AND f.path=? ORDER BY s.is_defined DESC LIMIT 1",
                cparam + (qname, path),
            )
            if row:
                return row
            s = qname

        row = self._one(
            base_sql + f"WHERE {cclause}s.qualified_name=? ORDER BY s.is_defined DESC LIMIT 1",
            cparam + (s,),
        )
        if row:
            return row
        return self._one(
            base_sql + f"WHERE {cclause}s.name=? ORDER BY s.is_defined DESC LIMIT 1",
            cparam + (s,),
        )

    def _symbol_at_line(self, path: str, start_line: int, end_line: int | None = None) -> dict[str, Any] | None:
        if not self._has("symbols") or not path:
            return None
        end = end_line or start_line
        cclause = "s.commit_id=? AND " if self.commit_id is not None else ""
        cparam = (self.commit_id,) if self.commit_id is not None else ()
        return self._one(
            "SELECT s.id, s.name, s.qualified_name, s.display_name, s.kind, "
            "s.start_line, s.end_line, s.signature, s.documentation, s.file_id, f.path "
            "FROM symbols s JOIN files f ON f.id=s.file_id "
            f"WHERE {cclause}f.path=? AND s.kind != 'namespace' "
            "AND s.start_line <= ? AND s.end_line >= ? "
            "ORDER BY (s.end_line - s.start_line) ASC LIMIT 1",
            cparam + (path, end, start_line),
        )

    def _symbol_neighbors(self, symbol_id: int, limit: int = 8) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        if not self._has("relationships") or not self._has("symbols"):
            return [], []
        cclause = "r.commit_id=? AND " if self.commit_id is not None else ""
        cparam = (self.commit_id,) if self.commit_id is not None else ()
        callers = self._q(
            "SELECT DISTINCT s.id, s.qualified_name, s.kind, f.path, s.start_line, r.kind AS rel_kind, "
            "s.documentation "
            "FROM relationships r JOIN symbols s ON s.id=r.src_symbol_id "
            "JOIN files f ON f.id=s.file_id "
            f"WHERE {cclause}r.dst_symbol_id=? AND r.src_symbol_id IS NOT NULL "
            "AND r.src_symbol_id != r.dst_symbol_id "
            "ORDER BY CASE r.kind WHEN 'calls' THEN 0 ELSE 1 END, f.path, s.start_line LIMIT ?",
            cparam + (symbol_id, limit),
        )
        callees = self._q(
            "SELECT DISTINCT s.id, s.qualified_name, s.kind, f.path, s.start_line, r.kind AS rel_kind, "
            "s.documentation "
            "FROM relationships r JOIN symbols s ON s.id=r.dst_symbol_id "
            "JOIN files f ON f.id=s.file_id "
            f"WHERE {cclause}r.src_symbol_id=? AND r.dst_symbol_id IS NOT NULL "
            "AND r.src_symbol_id != r.dst_symbol_id "
            "ORDER BY CASE r.kind WHEN 'calls' THEN 0 ELSE 1 END, f.path, s.start_line LIMIT ?",
            cparam + (symbol_id, limit),
        )
        for group in (callers, callees):
            for item in group:
                note = self._symbol_note(item) or item.get("documentation") or ""
                item["note"] = _one_line(note, 110)
        return callers, callees

    def _file_neighbors(self, path: str, limit: int = 8) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        if not self._has("relationships") or not self._has("files"):
            return [], []
        frow = self._file_row(path)
        if not frow or frow.get("id") is None:
            return [], []
        fid = frow["id"]
        cclause = "r.commit_id=? AND " if self.commit_id is not None else ""
        cparam = (self.commit_id,) if self.commit_id is not None else ()
        callers = self._q(
            "SELECT f.path, COUNT(*) AS weight FROM relationships r "
            "LEFT JOIN symbols ss ON ss.id=r.src_symbol_id "
            "LEFT JOIN symbols ds ON ds.id=r.dst_symbol_id "
            "JOIN files f ON f.id=coalesce(r.src_file_id, ss.file_id) "
            f"WHERE {cclause}coalesce(r.dst_file_id, ds.file_id)=? "
            "AND coalesce(r.src_file_id, ss.file_id) != ? "
            "GROUP BY f.path ORDER BY weight DESC, f.path LIMIT ?",
            cparam + (fid, fid, limit),
        )
        callees = self._q(
            "SELECT f.path, COUNT(*) AS weight FROM relationships r "
            "LEFT JOIN symbols ss ON ss.id=r.src_symbol_id "
            "LEFT JOIN symbols ds ON ds.id=r.dst_symbol_id "
            "JOIN files f ON f.id=coalesce(r.dst_file_id, ds.file_id) "
            f"WHERE {cclause}coalesce(r.src_file_id, ss.file_id)=? "
            "AND coalesce(r.dst_file_id, ds.file_id) != ? "
            "GROUP BY f.path ORDER BY weight DESC, f.path LIMIT ?",
            cparam + (fid, fid, limit),
        )
        for group in (callers, callees):
            for item in group:
                item["note"] = _one_line(self._file_note(item["path"]), 100)
        return callers, callees

    def _all_layer_breaks(self) -> list[dict[str, Any]]:
        with self._cache_lock:
            if self._layer_breaks_cache is not None:
                return self._layer_breaks_cache
        breaks: list[dict[str, Any]] = []
        if not self.layers or not self._has("relationships") or not self._has("files"):
            with self._cache_lock:
                self._layer_breaks_cache = breaks
            return breaks

        cclause = "r.commit_id=? AND " if self.commit_id is not None else ""
        cparam = (self.commit_id,) if self.commit_id is not None else ()
        rows = self._q(
            "SELECT fs.path AS src_path, fd.path AS dst_path, COUNT(*) AS weight "
            "FROM relationships r "
            "LEFT JOIN symbols ss ON ss.id=r.src_symbol_id "
            "LEFT JOIN symbols ds ON ds.id=r.dst_symbol_id "
            "JOIN files fs ON fs.id=coalesce(r.src_file_id, ss.file_id) "
            "JOIN files fd ON fd.id=coalesce(r.dst_file_id, ds.file_id) "
            f"WHERE {cclause}fs.id != fd.id "
            "GROUP BY fs.path, fd.path",
            cparam,
        )
        for r in rows:
            pa, pb = r["src_path"], r["dst_path"]
            la_id = self.file_to_layer.get(pa)
            lb_id = self.file_to_layer.get(pb)
            if not la_id or not lb_id or la_id == lb_id:
                continue
            la = self.layers_by_id.get(la_id)
            lb = self.layers_by_id.get(lb_id)
            if not la or not lb or la["side"] or lb["side"]:
                continue
            if la["order"] > lb["order"]:
                breaks.append({
                    "from": pa,
                    "to": pb,
                    "lfrom": la_id,
                    "lto": lb_id,
                    "weight": r["weight"],
                })
        breaks.sort(key=lambda x: (-x["weight"], x["from"], x["to"]))
        with self._cache_lock:
            self._layer_breaks_cache = breaks
        return breaks

    def _enclosing_info(self, path: str) -> str:
        parts = []
        cids = self.file_to_concepts.get(path, [])
        if cids:
            ctitles = [
                f"{cid} ({self.all_concepts[cid]['title']})"
                if cid in self.all_concepts and self.all_concepts[cid].get("title")
                else cid
                for cid in cids[:3]
            ]
            parts.append("concept: " + ", ".join(ctitles))
        lid = self.file_to_layer.get(path)
        if lid and lid in self.layers_by_id:
            parts.append(f"layer: {lid} ({self.layers_by_id[lid]['title']})")
        return " | ".join(parts)

    # ------------------------------------------------------------------
    # Target parsing & normalization

    def _parse_target(self, raw: str | None) -> tuple[str, str]:
        if not raw:
            return "", ""
        s = str(raw).strip()
        if not s:
            return "", ""
        if s.startswith("#"):
            h = s[1:]
            if h.startswith("f/"):
                rest = h[2:]
                path = rest.split(":", 1)[0]
                return "file", path
            if h.startswith("code/"):
                rest = h[5:]
                path, sep, line_s = rest.rpartition(":")
                if sep and line_s.isdigit():
                    return "region", f"{path}:{line_s}-{line_s}"
                return "file", rest
            if h.startswith("raw/"):
                return "file", h[4:]
            if h.startswith("s/"):
                return "symbol", h[2:]
            if h.startswith("c/"):
                return "concept", h[2:]
            if h.startswith("l/"):
                return "layer", h[2:]
            if h.startswith("eq/"):
                return "eq", h[3:]
            if h in ("arch", "layers", "L") or h.startswith("L/"):
                return "arch", "arch"
            if h == "diff":
                return "diff", "diff"
            if h in ("top", "home", ""):
                return "top", "top"
            return "unknown", h
        if s == "diff":
            return "diff", "diff"
        if s.startswith("symbol:"):
            return "symbol", s[7:]
        if s.startswith("file:"):
            rest = s[5:]
            head, sep, tail = rest.rpartition(":")
            if sep and tail.isdigit():
                return "region", f"{head}:{tail}-{tail}"
            return "file", rest
        if s.startswith("region:"):
            return "region", s[7:]
        if s.startswith("layer:"):
            return "layer", s[6:]
        if s.startswith("concept:"):
            return "concept", s[8:]
        if s.startswith("eq:"):
            return "eq", s[3:]
        if s.startswith("break:"):
            return "break", s[6:]
        if s in ("layers", "arch"):
            return "arch", "arch"
        if s in self.layers_by_id:
            return "layer", s
        if s in self.all_concepts:
            return "concept", s
        if self._file_row(s):
            return "file", s
        if self._resolve_symbol(s):
            return "symbol", s
        return "unknown", s

    def _normalize_target_id(self, raw: str | None) -> str:
        kind, val = self._parse_target(raw)
        if not kind or kind == "unknown":
            return str(raw or "").strip()
        if kind == "arch":
            return "arch"
        if kind == "top":
            return "top"
        return f"{kind}:{val}"

    def _resolve_region_owner(self, val: str) -> tuple[str, str]:
        rpath, _, rng = val.rpartition(":")
        if rpath and "-" in rng:
            a_s = rng.split("-", 1)[0]
            if a_s.isdigit():
                sym = self._symbol_at_line(rpath, int(a_s), int(a_s))
                if sym:
                    return "symbol", str(sym["id"])
        if rpath:
            return "file", rpath
        return "region", val

    def _target_label(self, tid: str) -> str:
        kind, val = self._parse_target(tid)
        if kind == "symbol":
            sym = self._resolve_symbol(val)
            if sym:
                return sym["qualified_name"]
        if kind == "concept" and val in self.all_concepts:
            return self.all_concepts[val].get("title") or val
        if kind == "layer" and val in self.layers_by_id:
            return self.layers_by_id[val]["title"]
        if kind == "file":
            return val
        if kind == "region":
            return val
        return val or tid

    # ------------------------------------------------------------------
    # Tier 0: Project orientation (~120 tokens)

    def _build_tier0(self) -> str:
        lines = [f"Project: {self.project_title or 'Unknown'}"]
        summary = _first_sentences(self.project_plain, count=2, max_chars=240)
        if summary:
            lines.append(f"Summary: {summary}")
        if self.top_concepts:
            c_str = ", ".join(
                f"{c['id']} ({c.get('title') or c['id']})" for c in self.top_concepts[:8]
            )
            lines.append(f"Top concepts: {c_str}")
        if self.layers:
            main_l = [l for l in self.layers if not l["side"]]
            side_l = [l for l in self.layers if l["side"]]
            order_str = " -> ".join(f"{l['id']} ({l['title']})" for l in main_l)
            if side_l:
                order_str += " | side: " + ", ".join(l["id"] for l in side_l)
            lines.append(f"Layers (top to bottom): {order_str}")
        return _truncate_tokens("\n".join(lines), 150)

    # ------------------------------------------------------------------
    # Tier 1: Active focus (~45% of budget)

    def _render_selection_or_symbol_focus(
        self,
        *,
        path: str | None = None,
        start_line: int | None = None,
        end_line: int | None = None,
        sel_text: str | None = None,
        sym: dict[str, Any] | None = None,
        budget: int,
    ) -> tuple[str, str, str]:
        if sym is None and path and start_line:
            sym = self._symbol_at_line(path, start_line, end_line)
        if path is None and sym is not None:
            path = sym.get("path")
        if start_line is None and sym is not None:
            start_line = sym.get("start_line")
            end_line = sym.get("end_line")

        lines_out: list[str] = []
        if sym:
            label = f"{sym['qualified_name']} ({sym['path']}:{sym['start_line']}-{sym['end_line']})"
            fid = f"symbol:{sym['id']}"
            lines_out.append(f"Active symbol: {sym['qualified_name']} (#s/{sym['id']}, kind={sym['kind']})")
            lines_out.append(f"Location: #f/{sym['path']} lines {sym['start_line']}-{sym['end_line']}")
            if sym.get("signature"):
                lines_out.append(f"Signature: {sym['signature']}")
            note = self._symbol_note(sym) or sym.get("documentation") or ""
            if note:
                lines_out.append(f"Note: {_one_line(note, 360)}")
        else:
            a = start_line or 1
            b = end_line or a
            label = f"{path}:{a}-{b}"
            fid = f"selection:{path}:{a}-{b}"
            lines_out.append(f"Active selection: #f/{path} lines {a}-{b}")

        if path:
            enc = self._enclosing_info(path)
            if enc:
                lines_out.append(f"Enclosing: {enc}")

        # Exact numbered source lines (+/-10 context lines, capped at 120 lines)
        code_block = ""
        if path:
            frow = self._file_row(path)
            if frow and frow.get("text"):
                flines = frow["text"].split("\n")
                a = max(1, (start_line or 1) - 10)
                b = min(len(flines), (end_line or start_line or 1) + 10)
                if b - a + 1 > MAX_CODE_LINES:
                    if start_line and end_line and (end_line - start_line + 1) <= MAX_CODE_LINES:
                        pad = (MAX_CODE_LINES - (end_line - start_line + 1)) // 2
                        a = max(1, start_line - pad)
                        b = min(len(flines), a + MAX_CODE_LINES - 1)
                    else:
                        a = max(1, start_line or 1)
                        b = min(len(flines), a + MAX_CODE_LINES - 1)
                code_block = _number_lines(flines, a, b)
        if not code_block and sel_text:
            slines = sel_text.splitlines()
            base = start_line or 1
            width = len(str(base + len(slines)))
            code_block = "\n".join(
                f"{base + i:>{width}}| {ln}" for i, ln in enumerate(slines[:MAX_CODE_LINES])
            )
        if code_block:
            lines_out.append("Source:")
            lines_out.append(_truncate_tokens(code_block, int(budget * 0.58)))

        # 1-hop neighborhood + linked equations
        if sym and sym.get("id") is not None:
            callers, callees = self._symbol_neighbors(sym["id"], limit=6)
            if callers:
                lines_out.append("Callers:")
                for c in callers:
                    extra = f" - {c['note']}" if c["note"] else ""
                    lines_out.append(f"  - {c['qualified_name']} (#s/{c['id']} in #f/{c['path']}:{c['start_line']}){extra}")
            if callees:
                lines_out.append("Callees:")
                for c in callees:
                    extra = f" - {c['note']}" if c["note"] else ""
                    lines_out.append(f"  - {c['qualified_name']} (#s/{c['id']} in #f/{c['path']}:{c['start_line']}){extra}")
            eqs = self._symbol_math_labels(sym)
            if eqs and self._has("math_labels"):
                eq_lines = []
                for lab in eqs[:4]:
                    m = self._one(
                        "SELECT label, kind, body, title FROM math_labels WHERE label=?", (lab,)
                    )
                    if m:
                        snippet = _one_line(m.get("body") or m.get("title") or "", 120)
                        eq_lines.append(f"  - eq:{lab}: {snippet}")
                if eq_lines:
                    lines_out.append("Linked equations:")
                    lines_out.extend(eq_lines)

        return fid, label, _truncate_tokens("\n".join(lines_out), budget)

    def _render_file_focus(
        self, path: str, visible: dict[str, Any] | None, budget: int
    ) -> tuple[str, str, str]:
        frow = self._file_row(path)
        lines_out = [f"Active file: #f/{path}"]
        enc = self._enclosing_info(path)
        if enc:
            lines_out.append(f"Enclosing: {enc}")
        fnote = self._file_note(path)
        if fnote:
            lines_out.append(f"File note: {_one_line(fnote, 320)}")

        # Visible viewport lines (~60 lines)
        if frow and frow.get("text"):
            flines = frow["text"].split("\n")
            v_start = 1
            v_end = min(len(flines), 60)
            if visible and (visible.get("path") in (None, "", path)):
                vs = visible.get("start_line") or visible.get("start")
                ve = visible.get("end_line") or visible.get("end")
                if isinstance(vs, int) and vs >= 1:
                    v_start = vs
                    v_end = min(len(flines), ve if isinstance(ve, int) and ve >= vs else vs + 59)
                    if v_end - v_start + 1 > 60:
                        v_end = v_start + 59
            lines_out.append(f"Visible lines ({v_start}-{v_end} of {len(flines)}):")
            lines_out.append(_truncate_tokens(_number_lines(flines, v_start, v_end), int(budget * 0.48)))

        # Symbol outline
        if frow and frow.get("id") is not None and self._has("symbols"):
            cclause = "commit_id=? AND " if self.commit_id is not None else ""
            cparam = (self.commit_id,) if self.commit_id is not None else ()
            syms = self._q(
                f"SELECT id, qualified_name, kind, start_line, end_line, signature FROM symbols "
                f"WHERE {cclause}file_id=? AND kind != 'namespace' "
                f"ORDER BY start_line LIMIT 25",
                cparam + (frow["id"],),
            )
            if syms:
                lines_out.append("Symbols outline:")
                for s in syms:
                    sig = f": {_one_line(s['signature'], 90)}" if s.get("signature") else ""
                    lines_out.append(
                        f"  - {s['qualified_name']} (#s/{s['id']}, {s['kind']} L{s['start_line']}-{s['end_line']}){sig}"
                    )

        callers, callees = self._file_neighbors(path, limit=6)
        if callers:
            lines_out.append("File callers:")
            for c in callers:
                extra = f" - {c['note']}" if c["note"] else ""
                lines_out.append(f"  - #f/{c['path']} (refs={c['weight']}){extra}")
        if callees:
            lines_out.append("File callees:")
            for c in callees:
                extra = f" - {c['note']}" if c["note"] else ""
                lines_out.append(f"  - #f/{c['path']} (refs={c['weight']}){extra}")

        diff_excerpt = self._file_diff_snippet(path)
        if diff_excerpt:
            lines_out.append(diff_excerpt)

        return f"file:{path}", path, _truncate_tokens("\n".join(lines_out), budget)

    def _get_diff(self) -> dict[str, Any] | None:
        with self._cache_lock:
            if self._diff_loaded:
                return self._diff_cache
        res: dict[str, Any] | None = None
        if self._has("commit_diffs"):
            try:
                row = self._one("SELECT payload FROM commit_diffs WHERE id='latest'")
                if row and row.get("payload"):
                    res = json.loads(row["payload"])
            except (sqlite3.Error, ValueError):
                res = None
        with self._cache_lock:
            self._diff_cache = res
            self._diff_loaded = True
        return res

    def _file_diff_snippet(self, path: str) -> str:
        df = self._get_diff()
        if not df or not isinstance(df.get("files"), dict):
            return ""
        dfiles = df["files"]
        cf = (df.get("from") or {}).get("label") or "prev"
        ct = (df.get("to") or {}).get("label") or "cur"
        for item in dfiles.get("modified") or []:
            if item.get("path") == path:
                out = [
                    f"Recent commit diff ({cf} -> {ct}): modified (+{item.get('added_lines', 0)}/-{item.get('removed_lines', 0)} lines)"
                ]
                patch = item.get("patch") or ""
                if patch:
                    out.append("Patch excerpt:\n" + "\n".join(patch.splitlines()[:35]))
                return "\n".join(out)
        for item in dfiles.get("added") or []:
            if item.get("path") == path:
                return f"Recent commit diff ({cf} -> {ct}): file added (+{item.get('lines', 0)} lines)"
        for item in dfiles.get("renamed") or []:
            if item.get("path") == path:
                delta = f" (+{item.get('added_lines', 0)}/-{item.get('removed_lines', 0)})" if item.get("modified") else " (unchanged)"
                return f"Recent commit diff ({cf} -> {ct}): renamed from {item.get('old_path')}{delta}"
        return ""

    def _render_diff_focus(self, budget: int) -> tuple[str, str, str]:
        df = self._get_diff()
        if not df:
            return "diff", "Commit Diff", "Viewing #diff (no commit diff embedded in this knowledge database)."
        cf = (df.get("from") or {}).get("label") or "from"
        ct = (df.get("to") or {}).get("label") or "to"
        s = df.get("summary") or {}
        dfiles = df.get("files") or {}
        dsyms = df.get("symbols") or {}
        ddeps = df.get("dependencies") or {}
        dkn = df.get("knowledge") or {}
        lines_out = [
            f"Active view: Commit Diff (#diff): {cf} -> {ct}",
            (f"Files: +{s.get('files_added', 0)} added, ~{s.get('files_modified', 0)} modified, "
            f"-{s.get('files_removed', 0)} removed, R{s.get('files_renamed', 0)} renamed "
            f"(+{s.get('lines_added', 0)}/-{s.get('lines_removed', 0)} lines)"),
            (f"Symbols: +{s.get('symbols_added', 0)} added, ~{s.get('symbols_modified', 0)} modified, "
            f"-{s.get('symbols_removed', 0)} removed, >{s.get('symbols_moved', 0)} moved"),
            (f"Dependencies: +{s.get('edges_added', 0)}/-{s.get('edges_removed', 0)} file edges; "
            f"Layer breaks: +{s.get('layer_breaks_added', 0)}/-{s.get('layer_breaks_removed', 0)}"),
        ]
        if dfiles.get("modified"):
            lines_out.append(
                "Modified files: "
                + ", ".join(
                    f"#f/{f['path']} (+{f.get('added_lines', 0)}/-{f.get('removed_lines', 0)})"
                    for f in dfiles["modified"][:15]
                )
            )
        if dfiles.get("added"):
            lines_out.append("Added files: " + ", ".join(f"#f/{f['path']}" for f in dfiles["added"][:10]))
        if dfiles.get("removed"):
            lines_out.append("Removed files: " + ", ".join(f["path"] for f in dfiles["removed"][:10]))
        if dsyms.get("modified"):
            lines_out.append(
                "Modified symbols: "
                + "; ".join(f"{x['qualified_name']} ({x['path']})" for x in dsyms["modified"][:15])
            )
        if ddeps.get("layer_breaks_added"):
            lines_out.append(
                "New layer breaks: "
                + "; ".join(
                    f"{b['from']} ({b['lfrom']}) -> {b['to']} ({b['lto']})"
                    for b in ddeps["layer_breaks_added"][:8]
                )
            )
        if dkn.get("affected_reviews"):
            lines_out.append(f"Affected review notes: {len(dkn['affected_reviews'])}")
        return "diff", "Commit Diff", _truncate_tokens("\n".join(lines_out), budget)

    def _render_layer_focus(self, lid: str, budget: int) -> tuple[str, str, str]:
        lyr = self.layers_by_id.get(lid)
        breaks = self._all_layer_breaks()
        if lyr is None:
            # Architecture overview (all layers + all breaks)
            lines_out = ["Active view: Architecture layers"]
            for l_item in self.layers:
                side_tag = " [side]" if l_item["side"] else ""
                lines_out.append(
                    f"  - #l/{l_item['id']} ({l_item['title']}{side_tag}, {len(l_item['members'])} files): "
                    f"{_one_line(l_item['plain'], 120)}"
                )
            if breaks:
                lines_out.append(f"Layer breaks ({len(breaks)} total, showing top 15):")
                for b in breaks[:15]:
                    lines_out.append(
                        f"  - #f/{b['from']} ({b['lfrom']}) -> #f/{b['to']} ({b['lto']}) [refs={b['weight']}]"
                    )
            else:
                lines_out.append("Layer breaks: none")
            return "arch", "Architecture", _truncate_tokens("\n".join(lines_out), budget)

        lines_out = [f"Active layer: #l/{lid} ({lyr['title']})"]
        if lyr["plain"]:
            lines_out.append(f"Summary: {_one_line(lyr['plain'], 360)}")
        lines_out.append(f"Member files ({len(lyr['members'])}):")
        for m in lyr["members"][:20]:
            note = _one_line(self._file_note(m), 95)
            extra = f" - {note}" if note else ""
            lines_out.append(f"  - #f/{m}{extra}")

        # Downward and upward cross-layer links
        down_counts: dict[str, int] = defaultdict(int)
        up_counts: dict[str, int] = defaultdict(int)
        for m in lyr["members"]:
            _, callees = self._file_neighbors(m, limit=20)
            for c in callees:
                ol = self.file_to_layer.get(c["path"])
                if not ol or ol == lid:
                    continue
                other = self.layers_by_id.get(ol)
                if not other:
                    continue
                if other["order"] > lyr["order"]:
                    down_counts[ol] += c["weight"]
                elif other["order"] < lyr["order"]:
                    up_counts[ol] += c["weight"]
        if down_counts:
            d_str = ", ".join(f"#l/{k} ({v})" for k, v in sorted(down_counts.items(), key=lambda x: -x[1]))
            lines_out.append(f"Downward layer dependencies: {d_str}")
        if up_counts:
            u_str = ", ".join(f"#l/{k} ({v})" for k, v in sorted(up_counts.items(), key=lambda x: -x[1]))
            lines_out.append(f"Upward layer dependencies: {u_str}")

        rel_breaks = [b for b in breaks if b["lfrom"] == lid or b["lto"] == lid]
        if rel_breaks:
            lines_out.append(f"Layer breaks involving {lid} ({len(rel_breaks)}):")
            for b in rel_breaks[:12]:
                lines_out.append(
                    f"  - #f/{b['from']} ({b['lfrom']}) -> #f/{b['to']} ({b['lto']}) [refs={b['weight']}]"
                )
        return f"layer:{lid}", f"layer {lyr['title']}", _truncate_tokens("\n".join(lines_out), budget)

    def _render_concept_focus(self, cid: str, budget: int) -> tuple[str, str, str]:
        c = self.all_concepts.get(cid)
        if not c:
            return f"concept:{cid}", cid, f"Concept not found: {cid}"
        lines_out = [f"Active concept: #c/{cid} ({c.get('title') or cid})"]
        if c.get("parent"):
            lines_out.append(f"Parent concept: #c/{c['parent']}")
        if c.get("plain"):
            lines_out.append(f"Summary: {_one_line(c['plain'], 380)}")

        children = [x for x in self.all_concepts.values() if x.get("parent") == cid]
        if children:
            lines_out.append("Child concepts:")
            for ch in children[:12]:
                lines_out.append(
                    f"  - #c/{ch['id']} ({ch.get('title') or ch['id']}): {_one_line(ch.get('plain'), 110)}"
                )

        if self._has("concept_members"):
            mrows = self._q(
                "SELECT path FROM concept_members WHERE concept_id=? ORDER BY seq LIMIT 20",
                (cid,),
            )
            if mrows:
                lines_out.append("Member files:")
                for r in mrows:
                    note = _one_line(self._file_note(r["path"]), 100)
                    extra = f" - {note}" if note else ""
                    lines_out.append(f"  - #f/{r['path']}{extra}")

        if self._has("flows"):
            frows = self._q(
                "SELECT src, dst, label FROM flows WHERE src=? OR dst=? ORDER BY seq LIMIT 12",
                (cid, cid),
            )
            if frows:
                lines_out.append("Cross-concept flows:")
                for fl in frows:
                    lbl = f": {_one_line(fl['label'], 100)}" if fl.get("label") else ""
                    lines_out.append(f"  - #c/{fl['src']} -> #c/{fl['dst']}{lbl}")

        return f"concept:{cid}", c.get("title") or cid, _truncate_tokens("\n".join(lines_out), budget)

    def _render_equation_focus(self, label: str, budget: int) -> tuple[str, str, str]:
        eq = self.run_tool("get_equation", {"label": label})
        lines_out = [f"Active equation: eq:{label}"]
        if eq.get("found"):
            if eq.get("title"):
                lines_out.append(f"Title: {eq['title']}")
            if eq.get("section"):
                lines_out.append(f"Section: {eq['section']}")
            if eq.get("body"):
                lines_out.append(f"LaTeX: {eq['body']}")
            if eq.get("identifiers"):
                lines_out.append("Mapped code identifiers:")
                for m in eq["identifiers"][:10]:
                    lines_out.append(
                        f"  - {m['identifier']} ({m['path']}): {m['math']} ({_one_line(m.get('meaning'), 80)})"
                    )
            if eq.get("code_tags"):
                lines_out.append(
                    "Code tags: " + ", ".join(f"#f/{t['path']}:{t['line']}" for t in eq["code_tags"][:8])
                )
        else:
            lines_out.append("Equation not found in math_labels.")
        return f"eq:{label}", f"eq:{label}", _truncate_tokens("\n".join(lines_out), budget)

    def _build_tier1(self, state: dict[str, Any], budget: int) -> tuple[str, str, str]:
        sel = state.get("selection")
        if isinstance(sel, dict) and (sel.get("path") or sel.get("text")):
            s_start = sel.get("start_line") or sel.get("start") or 1
            s_end = sel.get("end_line") or sel.get("end") or s_start
            return self._render_selection_or_symbol_focus(
                path=sel.get("path"),
                start_line=int(s_start),
                end_line=int(s_end),
                sel_text=sel.get("text"),
                budget=budget,
            )

        # Resolve target priority: explicit target > route/hash > visible_lines
        candidates: list[str] = []
        if state.get("target"):
            candidates.append(str(state["target"]))
        route = state.get("route")
        if isinstance(route, dict):
            rt = route.get("t") or route.get("k")
            if rt in ("s", "symbol") and route.get("id") is not None:
                candidates.append(f"#s/{route['id']}")
            elif rt == "code" and route.get("path"):
                ln = route.get("line")
                if isinstance(ln, int) and ln > 0:
                    candidates.append(f"#code/{route['path']}:{ln}")
                else:
                    candidates.append(f"#f/{route['path']}")
            elif rt in ("f", "file", "raw") and route.get("path"):
                candidates.append(f"#f/{route['path']}")
            elif rt in ("l", "layer") and route.get("id"):
                candidates.append(f"#l/{route['id']}")
            elif rt in ("c", "concept") and route.get("id"):
                candidates.append(f"#c/{route['id']}")
            elif rt in ("arch", "layers"):
                candidates.append("#arch")
            elif rt == "diff":
                candidates.append("#diff")
        elif isinstance(route, str) and route:
            candidates.append(route)
        if state.get("hash"):
            candidates.append(str(state["hash"]))

        vis = state.get("visible_lines") if isinstance(state.get("visible_lines"), dict) else None
        if vis and vis.get("path"):
            candidates.append(f"#f/{vis['path']}")

        for raw in candidates:
            kind, val = self._parse_target(raw)
            if kind == "symbol":
                sym = self._resolve_symbol(val)
                if sym:
                    return self._render_selection_or_symbol_focus(sym=sym, budget=budget)
            elif kind == "region":
                parts = val.rsplit(":", 1)
                if len(parts) == 2 and "-" in parts[1]:
                    rpath, rng = parts
                    a_s, b_s = rng.split("-", 1)
                    if a_s.isdigit() and b_s.isdigit():
                        return self._render_selection_or_symbol_focus(
                            path=rpath, start_line=int(a_s), end_line=int(b_s), budget=budget
                        )
            elif kind == "file":
                if self._file_row(val):
                    return self._render_file_focus(val, vis, budget)
            elif kind == "layer":
                return self._render_layer_focus(val, budget)
            elif kind == "break":
                # break:a->b or break:layer_id
                if "->" in val:
                    pa, pb = val.split("->", 1)
                    la = self.file_to_layer.get(pa.strip()) or ""
                    lb = self.file_to_layer.get(pb.strip()) or ""
                    body = [
                        f"Active layer break: #f/{pa.strip()} ({la}) -> #f/{pb.strip()} ({lb})",
                        f"Source file note: {_one_line(self._file_note(pa.strip()), 200)}",
                        f"Target file note: {_one_line(self._file_note(pb.strip()), 200)}",
                    ]
                    return f"break:{val}", f"break {pa.strip()} -> {pb.strip()}", _truncate_tokens("\n".join(body), budget)
                return self._render_layer_focus(val, budget)
            elif kind == "arch":
                return self._render_layer_focus("", budget)
            elif kind == "concept":
                return self._render_concept_focus(val, budget)
            elif kind == "eq":
                return self._render_equation_focus(val, budget)
            elif kind == "diff":
                return self._render_diff_focus(budget)

        # Fallback: project top overview
        return "top", self.project_title or "Project", _truncate_tokens(self._build_tier0(), budget)

    # ------------------------------------------------------------------
    # Tier 2: Recency-weighted attention trail & friction signals (~25% of budget)

    def _summarize_background_target(self, tid: str) -> tuple[str, str]:
        kind, val = self._parse_target(tid)
        if kind == "region":
            kind, val = self._resolve_region_owner(val)
        if kind == "symbol":
            sym = self._resolve_symbol(val)
            if sym:
                note = _one_line(self._symbol_note(sym) or sym.get("documentation") or "", 180)
                sig = f" ({_one_line(sym.get('signature'), 80)})" if sym.get("signature") else ""
                txt = f"Symbol {sym['qualified_name']} (#s/{sym['id']} in #f/{sym['path']}:{sym['start_line']}){sig}"
                if note:
                    txt += f"\n  Note: {note}"
                return sym["qualified_name"], txt
        if kind == "file":
            note = _one_line(self._file_note(val), 220)
            enc = self._enclosing_info(val)
            txt = f"File #f/{val}"
            if enc:
                txt += f" [{enc}]"
            if note:
                txt += f"\n  Note: {note}"
            return val, txt
        if kind == "concept" and val in self.all_concepts:
            c = self.all_concepts[val]
            txt = f"Concept #c/{val} ({c.get('title') or val}): {_one_line(c.get('plain'), 200)}"
            return c.get("title") or val, txt
        if kind == "layer" and val in self.layers_by_id:
            lyr = self.layers_by_id[val]
            txt = f"Layer #l/{val} ({lyr['title']}): {_one_line(lyr['plain'], 200)}"
            return lyr["title"], txt
        if kind == "eq":
            eq = self.run_tool("get_equation", {"label": val})
            if eq.get("found"):
                txt = f"Equation eq:{val}: {_one_line(eq.get('body') or eq.get('title'), 160)}"
                return f"eq:{val}", txt
        return tid, ""

    def _rollup_ancestors(self, tid: str) -> list[tuple[str, float]]:
        kind, val = self._parse_target(tid)
        out: list[tuple[str, float]] = []
        path = None
        if kind == "region":
            rpath = val.rsplit(":", 1)[0]
            path = rpath
            out.append((f"file:{rpath}", 0.6))
        elif kind == "symbol":
            sym = self._resolve_symbol(val)
            if sym and sym.get("path"):
                path = sym["path"]
                out.append((f"file:{path}", 0.6))
        elif kind == "file":
            path = val
        if path:
            for cid in self.file_to_concepts.get(path, []):
                out.append((f"concept:{cid}", 0.3))
        return out

    def _detect_friction_signals(self, events: list[dict[str, Any]], now_ts: float) -> list[str]:
        signals: list[str] = []
        # 1. Back-and-forth oscillation between 2 navigation targets (>= 3 switches)
        nav_targets: list[str] = []
        for ev in events[-25:]:
            etype = str(ev.get("type") or "").lower()
            if etype not in NAV_EVENT_TYPES:
                continue
            if etype == "pin" and ev.get("on") is False:
                continue
            raw = ev.get("target") or ev.get("route")
            if not raw:
                continue
            tid = self._normalize_target_id(str(raw))
            if not nav_targets or nav_targets[-1] != tid:
                nav_targets.append(tid)
        if len(nav_targets) >= 4:
            # Find longest alternating ABAB run near the tail
            best_pair: tuple[str, str] | None = None
            best_switches = 0
            for i in range(len(nav_targets) - 3):
                a, b = nav_targets[i], nav_targets[i + 1]
                if a == b:
                    continue
                switches = 1
                j = i + 2
                while j < len(nav_targets) and nav_targets[j] == (a if (j - i) % 2 == 0 else b):
                    switches += 1
                    j += 1
                if switches >= 3 and switches > best_switches:
                    best_switches = switches
                    best_pair = (a, b)
            if best_pair:
                la = self._target_label(best_pair[0])
                lb = self._target_label(best_pair[1])
                signals.append(f"Oscillating between {la} and {lb} ({best_switches} switches)")

        # 2. Failed searches
        failed_queries: list[str] = []
        for ev in events[-20:]:
            etype = str(ev.get("type") or "").lower()
            if etype in ("search", "lookup"):
                hits = ev.get("hits")
                if hits is None:
                    hits = ev.get("count")
                is_empty = ev.get("empty") is True or hits == 0
                q = str(ev.get("query") or ev.get("target") or "").strip()
                if is_empty and q and q not in failed_queries:
                    failed_queries.append(q)
        if failed_queries:
            signals.append("Failed search: " + ", ".join(repr(q) for q in failed_queries[-3:]))

        # 3. Repeated rapid escapes
        esc_times: list[float] = []
        for i, ev in enumerate(events[-20:]):
            etype = str(ev.get("type") or "").lower()
            if etype in ("escape", "esc", "back", "close"):
                ts = _parse_ts(ev.get("time"))
                esc_times.append(ts if ts is not None else now_ts - (len(events) - i))
        if len(esc_times) >= 3 and (esc_times[-1] - esc_times[-3]) <= 30.0:
            signals.append(f"Repeated rapid escapes ({len(esc_times)} recent)")

        return signals

    def _build_tier2(
        self,
        events: list[dict[str, Any]],
        pinned: list[str],
        active_id: str,
        budget: int,
        sent_hashes: dict[str, str],
        new_hashes: dict[str, str],
        excluded_ids: set[str],
    ) -> tuple[str, list[dict[str, Any]], int]:
        if not events and not pinned:
            return "", [], 0

        parsed_ts = [_parse_ts(ev.get("time")) for ev in events]
        valid_ts = [t for t in parsed_ts if t is not None]
        now_ts = max(valid_ts) if valid_ts else time.time()

        scores: dict[str, float] = defaultdict(float)
        trail_raw: list[str] = []

        for idx, ev in enumerate(events):
            etype = str(ev.get("type") or "").lower()
            if etype not in NAV_EVENT_TYPES:
                continue
            if etype == "pin" and ev.get("on") is False:
                continue
            raw_t = ev.get("target") or ev.get("route")
            if not raw_t:
                continue
            tid = self._normalize_target_id(str(raw_t))
            ts = parsed_ts[idx]
            if ts is None:
                age = float(max(0, len(events) - 1 - idx)) * 10.0
            else:
                age = max(0.0, now_ts - ts)
            decay = math.pow(0.5, age / HALF_LIFE_SEC)

            base = EVENT_WEIGHTS.get(etype, 1.0)
            if etype in ("dive", "view", "open", "navigate"):
                dwell = ev.get("dwell")
                if dwell is None and ts is not None and idx + 1 < len(events) and parsed_ts[idx + 1] is not None:
                    dwell = max(0.0, parsed_ts[idx + 1] - ts)
                if isinstance(dwell, (int, float)) and dwell > 0:
                    base += min(4.0, float(dwell) / 15.0)

            w = base * decay
            scores[tid] += w
            for anc_id, factor in self._rollup_ancestors(tid):
                scores[anc_id] += w * factor

            lbl = self._target_label(tid)
            if lbl and (not trail_raw or trail_raw[-1] != lbl):
                trail_raw.append(lbl)

        for p in pinned:
            pid = self._normalize_target_id(p)
            scores[pid] += 10.0

        parts: list[str] = []
        items: list[dict[str, Any]] = []
        used_tokens = 0

        if trail_raw:
            trail_line = "Recent trail: " + " -> ".join(trail_raw[-10:])
            parts.append(trail_line)
            used_tokens += estimate_tokens(trail_line)

        signals = self._detect_friction_signals(events, now_ts)
        if signals:
            sig_line = "Signals: " + "; ".join(signals)
            parts.append(sig_line)
            used_tokens += estimate_tokens(sig_line)

        # Rank background targets (pinned first, then highest attention score)
        pinned_norm = [self._normalize_target_id(p) for p in pinned if p]
        ranked = [
            tid for tid, _ in sorted(scores.items(), key=lambda kv: -kv[1])
            if tid != active_id and tid not in ("top", "arch", "") and tid not in excluded_ids
        ]
        ordered_bg: list[str] = []
        for pid in pinned_norm:
            if pid != active_id and pid not in excluded_ids and pid not in ordered_bg:
                ordered_bg.append(pid)
        for tid in ranked:
            if tid not in ordered_bg:
                ordered_bg.append(tid)

        expanded_count = 0
        max_bg = max(3, len(pinned_norm) + 2)
        for tid in ordered_bg:
            if expanded_count >= max_bg:
                break
            if used_tokens >= budget - 30:
                break
            lbl, summary = self._summarize_background_target(tid)
            if not summary:
                continue
            hkey = f"t2:{tid}"
            hval = _sha(summary)
            new_hashes[hkey] = hval
            if sent_hashes.get(hkey) == hval:
                block = f"- {lbl} [unchanged since prior turn]"
            else:
                block = _truncate_tokens(summary, max(40, min(220, budget - used_tokens)))
            tok = estimate_tokens(block)
            parts.append(block)
            used_tokens += tok
            items.append({"id": tid, "label": lbl, "tokens": tok, "tier": 2})
            expanded_count += 1

        return "\n".join(parts), items, expanded_count

    # ------------------------------------------------------------------
    # Public API: build_context

    def build_context(
        self,
        state: dict[str, Any] | None,
        events: list[dict[str, Any]] | None = None,
        sent_hashes: dict[str, str] | None = None,
        budget_tokens: int = DEFAULT_BUDGET_TOKENS,
        excluded_ids: set[str] | list[str] | None = None,
    ) -> dict[str, Any]:
        st = state if isinstance(state, dict) else {}
        ev_list = list(events or [])
        prior_hashes = dict(sent_hashes or {})
        new_hashes = dict(prior_hashes)
        excluded = set(excluded_ids or ())

        budget = max(400, int(budget_tokens or DEFAULT_BUDGET_TOKENS))
        intent = str(st.get("intent") or "ask").lower()
        if intent not in INTENT_HINTS:
            intent = "ask"

        pinned_raw = st.get("pinned") or []
        if isinstance(pinned_raw, str):
            pinned = [pinned_raw] if pinned_raw else []
        elif isinstance(pinned_raw, list):
            pinned = [str(x) for x in pinned_raw if x]
        else:
            pinned = []

        sections: list[str] = []
        items: list[dict[str, Any]] = []

        # Tier 0: Project orientation (~120 tokens, delta-compressed)
        if "tier0" not in excluded:
            t0_text = self._build_tier0()
            t0_hash = _sha(t0_text)
            new_hashes["tier0"] = t0_hash
            if prior_hashes.get("tier0") == t0_hash:
                t0_out = "[Tier 0: Project orientation unchanged since prior turn]"
            else:
                t0_out = "## Project Orientation\n" + t0_text
            t0_tok = estimate_tokens(t0_out)
            sections.append(t0_out)
            items.append({"id": "tier0", "label": self.project_title or "Project", "tokens": t0_tok, "tier": 0})

        # Tier 1: Active focus (~45% of budget)
        t1_budget = max(300, int(budget * 0.45))
        t1_id, t1_label, t1_raw = self._build_tier1(st, t1_budget)
        if t1_id not in excluded and t1_raw:
            t1_hash = _sha(t1_id + "\n" + t1_raw)
            new_hashes["tier1"] = t1_hash
            if prior_hashes.get("tier1") == t1_hash:
                t1_out = f"[Tier 1: Active focus ({t1_label}) unchanged since prior turn]"
            else:
                t1_out = "## Active Focus\n" + t1_raw
            t1_tok = estimate_tokens(t1_out)
            sections.append(t1_out)
            items.append({"id": t1_id, "label": t1_label, "tokens": t1_tok, "tier": 1})

        # Tier 2: Attention trail & background targets (~25% of budget)
        t2_budget = max(180, int(budget * 0.25))
        t2_text, t2_items, trail_count = self._build_tier2(
            ev_list, pinned, t1_id, t2_budget, prior_hashes, new_hashes, excluded
        )
        if t2_text:
            sections.append("## Attention Trail & Context\n" + t2_text)
            items.extend(t2_items)

        context_text = "\n\n".join(sections)
        est_tokens = sum(it["tokens"] for it in items)
        if not est_tokens and context_text:
            est_tokens = estimate_tokens(context_text)

        trail_suffix = f" (+{trail_count} trail)" if trail_count else ""
        summary_pill = f"{t1_label}{trail_suffix} ~{est_tokens} tok"

        system_prompt = SYSTEM_PROMPT_TEMPLATE.format(
            intent=intent,
            intent_hint=INTENT_HINTS[intent],
        )

        return {
            "system_prompt": system_prompt,
            "context_text": context_text,
            "summary_pill": summary_pill,
            "items": items,
            "sent_hashes": new_hashes,
            "est_tokens": est_tokens,
        }

    # ------------------------------------------------------------------
    # Public API: Read-only Lantern tools

    def run_tool(self, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        a = args if isinstance(args, dict) else {}
        if name == "search_index":
            return self._tool_search_index(
                query=str(a.get("query") or ""),
                kind=a.get("kind"),
                limit=int(a.get("limit") or 12),
            )
        if name == "get_symbol":
            return self._tool_get_symbol(a.get("id_or_name") or a.get("id") or a.get("name") or "")
        if name == "read_lines":
            return self._tool_read_lines(
                path=str(a.get("path") or ""),
                start_line=int(a.get("start_line") or 1),
                end_line=int(a["end_line"]) if a.get("end_line") is not None else None,
            )
        if name == "get_graph_neighbors":
            return self._tool_get_graph_neighbors(str(a.get("target") or ""))
        if name == "get_equation":
            return self._tool_get_equation(str(a.get("label") or ""))
        return {"error": f"unknown tool: {name}"}

    def _tool_search_index(self, query: str, kind: str | None = None, limit: int = 12) -> dict[str, Any]:
        q = query.strip()
        lim = max(1, min(50, limit))
        if not q:
            return {"results": [], "count": 0}

        results: list[dict[str, Any]] = []
        if self._has("search"):
            fts_q = _sanitize_fts_query(q)
            if fts_q:
                try:
                    if kind:
                        rows = self._q(
                            "SELECT target, kind, title, snippet(search, 3, '', '', '...', 18) AS snippet "
                            "FROM search WHERE search MATCH ? AND kind=? LIMIT ?",
                            (fts_q, kind, lim),
                        )
                    else:
                        rows = self._q(
                            "SELECT target, kind, title, snippet(search, 3, '', '', '...', 18) AS snippet "
                            "FROM search WHERE search MATCH ? LIMIT ?",
                            (fts_q, lim),
                        )
                    results = rows
                except sqlite3.Error:
                    results = []

        if not results:
            like = f"%{q}%"
            if (not kind or kind in ("symbol", "symbol_note")) and self._has("symbols"):
                cclause = "s.commit_id=? AND " if self.commit_id is not None else ""
                cparam = (self.commit_id,) if self.commit_id is not None else ()
                for r in self._q(
                    f"SELECT s.id, s.qualified_name, s.kind, f.path, s.signature "
                    f"FROM symbols s JOIN files f ON f.id=s.file_id "
                    f"WHERE {cclause}(s.qualified_name LIKE ? OR s.name LIKE ?) "
                    f"ORDER BY s.is_defined DESC LIMIT ?",
                    cparam + (like, like, lim),
                ):
                    results.append({
                        "target": f"symbol:{r['qualified_name']}@{r['path']}",
                        "kind": "symbol",
                        "title": r["qualified_name"],
                        "snippet": _one_line(r.get("signature") or f"{r['kind']} in {r['path']}", 120),
                    })
            if len(results) < lim and (not kind or kind in ("file", "code", "file_note")) and self._has("files"):
                cclause = "commit_id=? AND " if self.commit_id is not None else ""
                cparam = (self.commit_id,) if self.commit_id is not None else ()
                for r in self._q(
                    f"SELECT path FROM files WHERE {cclause}path LIKE ? LIMIT ?",
                    cparam + (like, lim - len(results)),
                ):
                    results.append({
                        "target": f"file:{r['path']}",
                        "kind": "file",
                        "title": r["path"],
                        "snippet": _one_line(self._file_note(r["path"]), 120),
                    })

        return {"results": results[:lim], "count": len(results[:lim])}

    def _tool_get_symbol(self, id_or_name: Any) -> dict[str, Any]:
        sym = self._resolve_symbol(id_or_name)
        if not sym:
            return {"found": False, "query": str(id_or_name)}
        callers, callees = self._symbol_neighbors(sym["id"], limit=10)
        return {
            "found": True,
            "id": sym["id"],
            "hash": f"#s/{sym['id']}",
            "name": sym["name"],
            "qualified_name": sym["qualified_name"],
            "kind": sym["kind"],
            "path": sym["path"],
            "start_line": sym["start_line"],
            "end_line": sym["end_line"],
            "signature": sym.get("signature") or "",
            "documentation": sym.get("documentation") or "",
            "note": self._symbol_note(sym),
            "callers": [
                {"id": c["id"], "hash": f"#s/{c['id']}", "name": c["qualified_name"],
                 "path": c["path"], "line": c["start_line"], "note": c["note"]}
                for c in callers
            ],
            "callees": [
                {"id": c["id"], "hash": f"#s/{c['id']}", "name": c["qualified_name"],
                 "path": c["path"], "line": c["start_line"], "note": c["note"]}
                for c in callees
            ],
            "equations": self._symbol_math_labels(sym),
        }

    def _tool_read_lines(self, path: str, start_line: int = 1, end_line: int | None = None) -> dict[str, Any]:
        frow = self._file_row(path)
        if not frow or frow.get("text") is None:
            return {"found": False, "path": path}
        flines = frow["text"].split("\n")
        total = len(flines)
        a = max(1, start_line)
        b = min(total, end_line if end_line is not None else a + MAX_CODE_LINES - 1)
        b = max(b, a)
        if b - a + 1 > MAX_CODE_LINES:
            b = a + MAX_CODE_LINES - 1
        return {
            "found": True,
            "path": frow["path"],
            "start_line": a,
            "end_line": b,
            "total_lines": total,
            "text": _number_lines(flines, a, b),
        }

    def _tool_get_graph_neighbors(self, target: str) -> dict[str, Any]:
        kind, val = self._parse_target(target)
        breaks = self._all_layer_breaks()
        if kind == "region":
            kind, val = self._resolve_region_owner(val)

        if kind == "symbol":
            sym = self._resolve_symbol(val)
            if not sym:
                return {"found": False, "target": target}
            callers, callees = self._symbol_neighbors(sym["id"], limit=10)
            rel_breaks = [b for b in breaks if b["from"] == sym["path"] or b["to"] == sym["path"]][:10]
            return {
                "found": True,
                "kind": "symbol",
                "target": f"symbol:{sym['qualified_name']}@{sym['path']}",
                "callers": callers,
                "callees": callees,
                "layer_breaks": rel_breaks,
            }

        if kind == "file":
            if not self._file_row(val):
                return {"found": False, "target": target}
            callers, callees = self._file_neighbors(val, limit=12)
            rel_breaks = [b for b in breaks if b["from"] == val or b["to"] == val][:12]
            return {
                "found": True,
                "kind": "file",
                "target": f"file:{val}",
                "callers": callers,
                "callees": callees,
                "layer_breaks": rel_breaks,
            }

        if kind == "layer":
            lyr = self.layers_by_id.get(val)
            if not lyr:
                return {"found": False, "target": target}
            in_layers: dict[str, int] = defaultdict(int)
            out_layers: dict[str, int] = defaultdict(int)
            for m in lyr["members"]:
                cs, ces = self._file_neighbors(m, limit=25)
                for c in cs:
                    ol = self.file_to_layer.get(c["path"])
                    if ol and ol != val:
                        in_layers[ol] += c["weight"]
                for c in ces:
                    ol = self.file_to_layer.get(c["path"])
                    if ol and ol != val:
                        out_layers[ol] += c["weight"]
            rel_breaks = [b for b in breaks if b["lfrom"] == val or b["lto"] == val][:15]
            return {
                "found": True,
                "kind": "layer",
                "target": f"layer:{val}",
                "callers": [{"layer": k, "weight": v} for k, v in sorted(in_layers.items(), key=lambda x: -x[1])],
                "callees": [{"layer": k, "weight": v} for k, v in sorted(out_layers.items(), key=lambda x: -x[1])],
                "layer_breaks": rel_breaks,
            }

        if kind == "concept":
            c = self.all_concepts.get(val)
            if not c:
                return {"found": False, "target": target}
            flows_in = (
                self._q("SELECT src, label FROM flows WHERE dst=? ORDER BY seq", (val,))
                if self._has("flows")
                else []
            )
            flows_out = (
                self._q("SELECT dst, label FROM flows WHERE src=? ORDER BY seq", (val,))
                if self._has("flows")
                else []
            )
            members = (
                [r["path"] for r in self._q("SELECT path FROM concept_members WHERE concept_id=?", (val,))]
                if self._has("concept_members")
                else []
            )
            mset = set(members)
            rel_breaks = [b for b in breaks if b["from"] in mset or b["to"] in mset][:15]
            return {
                "found": True,
                "kind": "concept",
                "target": f"concept:{val}",
                "callers": flows_in,
                "callees": flows_out,
                "members": members[:25],
                "layer_breaks": rel_breaks,
            }

        return {"found": False, "target": target}

    def _tool_get_equation(self, label: str) -> dict[str, Any]:
        lab = label.strip().removeprefix("eq:")
        if not lab:
            return {"found": False, "label": label}

        row = None
        if self._has("math_labels"):
            row = self._one(
                "SELECT label, kind, env, body, title, section, tex_file FROM math_labels WHERE label=?",
                (lab,),
            )
            if row is None:
                row = self._one(
                    "SELECT label, kind, env, body, title, section, tex_file FROM math_labels "
                    "WHERE label LIKE ? LIMIT 1",
                    (f"%{lab}%",),
                )
        resolved = row["label"] if row else lab

        aux = (
            self._one("SELECT number, page, dest FROM math_aux WHERE label=?", (resolved,))
            if self._has("math_aux")
            else None
        )
        anchors = (
            self._q("SELECT symbols, path, note FROM math_anchors WHERE label=? ORDER BY seq", (resolved,))
            if self._has("math_anchors")
            else []
        )
        for an in anchors:
            try:
                an["symbols"] = json.loads(an.get("symbols") or "[]")
            except (ValueError, TypeError):
                an["symbols"] = []
        tags = (
            self._q("SELECT path, line FROM im_tags WHERE label=? ORDER BY path, line LIMIT 20", (resolved,))
            if self._has("im_tags")
            else []
        )
        idents = (
            self._q(
                "SELECT path, identifier, short, math, meaning, code FROM symbol_math "
                "WHERE label=? ORDER BY seq LIMIT 25",
                (resolved,),
            )
            if self._has("symbol_math")
            else []
        )

        found = bool(row or anchors or tags or idents)
        return {
            "found": found,
            "label": resolved,
            "kind": (row or {}).get("kind"),
            "env": (row or {}).get("env"),
            "body": (row or {}).get("body") or "",
            "title": (row or {}).get("title") or "",
            "section": (row or {}).get("section") or "",
            "number": (aux or {}).get("number"),
            "anchors": anchors,
            "code_tags": tags,
            "identifiers": idents,
        }
