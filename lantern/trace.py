"""Offline multi-hop impact analysis (blast radius) and shortest-path explorer (`lantern trace`).

Reads any Lantern index or knowledge database read-only and computes:
  - Impact / blast radius: multi-hop upstream callers/dependents or downstream callees/dependencies
    for a file or symbol, grouped by hop depth with fan-out capping.
  - Path finder: shortest directed dependency or call paths between two files or two symbols.
"""

from __future__ import annotations

import itertools
import os
import sqlite3
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

LINK_KINDS = ("calls", "uses", "inherits", "overrides")


class TraceError(Exception):
    """User-facing error raised when a trace target or database cannot be resolved."""


def _open_ro(db_path: str) -> sqlite3.Connection:
    if not db_path or not os.path.isfile(db_path):
        raise TraceError(f"database not found: {db_path}")
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error as e:
        raise TraceError(f"cannot open SQLite database {db_path}: {e}") from e


def _table_names(db: sqlite3.Connection) -> set[str]:
    return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


class TraceGraph:
    """In-memory file and symbol dependency graphs loaded from a Lantern SQLite database."""

    def __init__(self, db_path: str):
        self.db_path = os.path.abspath(db_path)
        self.files: dict[str, dict[str, Any]] = {}
        self.file_out: dict[str, dict[str, list[int]]] = defaultdict(dict)  # a -> {b: [inc, calls, other]}
        self.file_in: dict[str, dict[str, list[int]]] = defaultdict(dict)  # b -> {a: [inc, calls, other]}
        self.file_concept: dict[str, str] = {}
        self.file_layer: dict[str, str] = {}

        self.symbols: dict[int, dict[str, Any]] = {}
        self.sym_out: dict[int, dict[int, int]] = defaultdict(dict)  # src_id -> {dst_id: weight}
        self.sym_in: dict[int, dict[int, int]] = defaultdict(dict)   # dst_id -> {src_id: weight}

        self._load()

    def _load(self) -> None:
        conn = _open_ro(self.db_path)
        try:
            tables = _table_names(conn)
            if "commits" not in tables or "files" not in tables:
                raise TraceError(f"{self.db_path} is not a Lantern index or knowledge database")
            cid = None
            if "knowledge_meta" in tables:
                row = conn.execute("SELECT value FROM knowledge_meta WHERE key='commit_id'").fetchone()
                if row and row[0]:
                    try:
                        cid = int(row[0])
                    except ValueError:
                        cid = None
            if cid is None:
                row = conn.execute("SELECT id FROM commits ORDER BY id DESC LIMIT 1").fetchone()
                if row is None:
                    raise TraceError("database holds no indexed commits")
                cid = int(row[0])

            fid_to_path: dict[int, str] = {}
            for r in conn.execute(
                "SELECT id, path, language, line_count FROM files WHERE commit_id=?",
                (cid,),
            ):
                p = r["path"]
                fid_to_path[r["id"]] = p
                self.files[p] = {
                    "id": p,
                    "path": p,
                    "language": r["language"] or "",
                    "lines": int(r["line_count"] or 0),
                }

            if "concept_members" in tables:
                for r in conn.execute("SELECT concept_id, path FROM concept_members ORDER BY seq"):
                    if r["path"] not in self.file_concept:
                        self.file_concept[r["path"]] = r["concept_id"]
            if "layer_members" in tables:
                for r in conn.execute("SELECT layer_id, path FROM layer_members ORDER BY seq"):
                    if r["path"] not in self.file_layer:
                        self.file_layer[r["path"]] = r["layer_id"]

            sym_file_id: dict[int, int] = {}
            for r in conn.execute(
                "SELECT id, name, qualified_name, kind, file_id, start_line, signature "
                "FROM symbols WHERE commit_id=?",
                (cid,),
            ):
                fid = r["file_id"]
                if fid is not None:
                    sym_file_id[r["id"]] = fid
                if fid is None or r["kind"] == "namespace":
                    continue
                p = fid_to_path.get(fid)
                if not p:
                    continue
                self.symbols[r["id"]] = {
                    "id": r["id"],
                    "name": r["name"] or "",
                    "qualified_name": r["qualified_name"] or "",
                    "kind": r["kind"] or "",
                    "path": p,
                    "line": int(r["start_line"] or 0),
                    "signature": r["signature"] or "",
                }

            placeholders = ",".join("?" * len(LINK_KINDS))
            for r in conn.execute(
                f"SELECT kind, src_symbol_id, dst_symbol_id, site_file_id FROM relationships "
                f"WHERE commit_id=? AND kind IN ({placeholders})",
                (cid, *LINK_KINDS),
            ):
                sa = r["src_symbol_id"]
                sb = r["dst_symbol_id"]
                fa = r["site_file_id"] or sym_file_id.get(sa)
                fb = sym_file_id.get(sb)
                if fa is not None and fb is not None and fa != fb:
                    pa, pb = fid_to_path.get(fa), fid_to_path.get(fb)
                    if pa and pb and pa != pb:
                        w = self.file_out[pa].setdefault(pb, [0, 0, 0])
                        if r["kind"] == "calls":
                            w[1] += 1
                        else:
                            w[2] += 1
                        self.file_in[pb][pa] = w
                if sa in self.symbols and sb in self.symbols and sa != sb:
                    self.sym_out[sa][sb] = self.sym_out[sa].get(sb, 0) + 1
                    self.sym_in[sb][sa] = self.sym_in[sb].get(sa, 0) + 1

            for r in conn.execute(
                "SELECT src_file_id, dst_file_id FROM relationships WHERE commit_id=? AND kind='includes'",
                (cid,),
            ):
                fa, fb = r["src_file_id"], r["dst_file_id"]
                if fa is None or fb is None or fa == fb:
                    continue
                pa, pb = fid_to_path.get(fa), fid_to_path.get(fb)
                if pa and pb and pa != pb:
                    w = self.file_out[pa].setdefault(pb, [0, 0, 0])
                    w[0] += 1
                    self.file_in[pb][pa] = w
        except sqlite3.Error as e:
            raise TraceError(f"failed reading database {self.db_path}: {e}") from e
        finally:
            conn.close()

    def resolve_target(self, raw: str, kind: str = "auto") -> tuple[str, Any]:
        """Resolve a user target string to `('file', path)` or `('symbol', sym_id)`."""
        q = (raw or "").strip()
        if not q:
            raise TraceError("empty target")

        # Explicit Lantern hash or prefix
        if q.startswith("#f/"):
            q = q[3:].split(":", 1)[0]
            kind = "file"
        elif q.startswith("file:"):
            q = q[5:].split(":", 1)[0]
            kind = "file"
        elif q.startswith("#s/"):
            q = q[3:]
            kind = "symbol"
        elif q.startswith("symbol:"):
            q = q[7:]
            kind = "symbol"

        ambiguous_files: list[str] = []
        if kind in ("auto", "file"):
            if q in self.files:
                return "file", q
            # Unique basename or suffix match
            base_hits = [p for p in sorted(self.files) if os.path.basename(p) == q or p.endswith("/" + q)]
            if len(base_hits) == 1:
                return "file", base_hits[0]
            if len(base_hits) > 1:
                if kind == "file":
                    raise TraceError(f"ambiguous file {raw!r}; matches: {', '.join(base_hits[:8])}")
                ambiguous_files = base_hits

        if kind in ("auto", "symbol"):
            def _fmt_ambig(hits: list[int]) -> str:
                labels = [f"{self.symbols[i]['qualified_name']}@{self.symbols[i]['path']}" for i in hits[:6]]
                if len(set(labels)) < len(labels):
                    return ", ".join(
                        f"{self.symbols[i]['qualified_name']}@{self.symbols[i]['path']} (id={i})" for i in hits[:6]
                    )
                return ", ".join(labels)

            if q.isdigit() and int(q) in self.symbols:
                return "symbol", int(q)
            if "@" in q:
                name_part, path_part = q.rsplit("@", 1)
                in_path = [
                    sid for sid, s in self.symbols.items()
                    if s["path"] == path_part or s["path"].endswith("/" + path_part)
                ]
                hits = [sid for sid in in_path if self.symbols[sid]["qualified_name"] == name_part]
                if not hits and ("." in name_part or "::" in name_part):
                    hits = [
                        sid for sid in in_path
                        if self.symbols[sid]["qualified_name"].endswith("." + name_part)
                        or self.symbols[sid]["qualified_name"].endswith("::" + name_part)
                    ]
                if not hits:
                    hits = [sid for sid in in_path if self.symbols[sid]["name"] == name_part]
                if len(hits) == 1:
                    return "symbol", hits[0]
                if len(hits) > 1:
                    raise TraceError(f"ambiguous symbol {raw!r}; matches (use numeric id): {_fmt_ambig(hits)}")
            q_hits = [sid for sid, s in self.symbols.items() if s["qualified_name"] == q]
            if len(q_hits) == 1:
                return "symbol", q_hits[0]
            if len(q_hits) > 1:
                raise TraceError(f"ambiguous symbol {raw!r}; disambiguate with name@path or id: {_fmt_ambig(q_hits)}")
            if "." in q or "::" in q:
                suf_hits = [
                    sid for sid, s in self.symbols.items()
                    if s["qualified_name"].endswith("." + q) or s["qualified_name"].endswith("::" + q)
                ]
                if len(suf_hits) == 1:
                    return "symbol", suf_hits[0]
                if len(suf_hits) > 1:
                    raise TraceError(f"ambiguous symbol {raw!r}; disambiguate with name@path or id: {_fmt_ambig(suf_hits)}")
            n_hits = [sid for sid, s in self.symbols.items() if s["name"] == q]
            if len(n_hits) == 1:
                return "symbol", n_hits[0]
            if len(n_hits) > 1:
                raise TraceError(f"ambiguous symbol {raw!r}; disambiguate with name@path or id: {_fmt_ambig(n_hits)}")

        if ambiguous_files:
            raise TraceError(f"ambiguous file {raw!r}; matches: {', '.join(ambiguous_files[:8])}")
        raise TraceError(f"target not found in index: {raw!r}")

    def _node_info(self, kind: str, nid: Any) -> dict[str, Any]:
        if kind == "file":
            f = self.files[nid]
            return {
                "kind": "file",
                "id": nid,
                "label": nid,
                "path": nid,
                "language": f["language"],
                "lines": f["lines"],
                "concept": self.file_concept.get(nid, ""),
                "layer": self.file_layer.get(nid, ""),
            }
        s = self.symbols[nid]
        return {
            "kind": "symbol",
            "id": nid,
            "label": s["qualified_name"] or s["name"],
            "name": s["name"],
            "sym_kind": s["kind"],
            "path": s["path"],
            "line": s["line"],
            "concept": self.file_concept.get(s["path"], ""),
            "layer": self.file_layer.get(s["path"], ""),
        }

    def _neighbors(self, kind: str, nid: Any, direction: str) -> list[tuple[Any, dict[str, int]]]:
        """Return sorted [(neighbor_id, edge_meta)] for direction 'callers' (in) or 'callees' (out)."""
        if kind == "file":
            adj = self.file_in.get(nid, {}) if direction == "callers" else self.file_out.get(nid, {})
            return [
                (nb, {"includes": w[0], "calls": w[1], "other": w[2], "weight": w[0] + w[1] + w[2]})
                for nb, w in sorted(adj.items(), key=lambda kv: (-(kv[1][0] + kv[1][1] + kv[1][2]), kv[0]))
            ]
        adj_s = self.sym_in.get(nid, {}) if direction == "callers" else self.sym_out.get(nid, {})
        return [
            (nb, {"weight": w})
            for nb, w in sorted(adj_s.items(), key=lambda kv: (-kv[1], self.symbols[kv[0]]["qualified_name"], kv[0]))
        ]

    def impact(
        self,
        target: str,
        *,
        kind: str = "auto",
        direction: str = "callers",
        max_depth: int = 3,
        max_nodes: int = 200,
    ) -> dict[str, Any]:
        """Compute multi-hop impact (blast radius) for a file or symbol."""
        if direction not in ("callers", "callees", "both"):
            raise TraceError(f"invalid direction {direction!r} (expected callers, callees, or both)")
        max_depth = max(1, min(10, int(max_depth)))
        max_nodes = max(1, int(max_nodes))
        tkind, tid = self.resolve_target(target, kind=kind)
        root_info = self._node_info(tkind, tid)

        def _bfs(one_dir: str) -> tuple[list[dict[str, Any]], bool]:
            visited = {tid}
            q: deque[tuple[Any, int]] = deque([(tid, 0)])
            reached: list[dict[str, Any]] = []
            truncated = False
            while q:
                cur, d = q.popleft()
                if d >= max_depth:
                    continue
                cur_label = self._node_info(tkind, cur)["label"]
                for nb, edge in self._neighbors(tkind, cur, one_dir):
                    if nb in visited:
                        continue
                    if len(reached) >= max_nodes:
                        truncated = True
                        return reached, truncated
                    visited.add(nb)
                    info = self._node_info(tkind, nb)
                    info["depth"] = d + 1
                    info["direction"] = one_dir
                    info["via"] = cur_label
                    info["via_id"] = cur
                    info["edge"] = edge
                    reached.append(info)
                    q.append((nb, d + 1))
            return reached, truncated

        if direction == "both":
            up, t_up = _bfs("callers")
            down, t_down = _bfs("callees")
            nodes = up + down
            truncated = t_up or t_down
        else:
            nodes, truncated = _bfs(direction)

        by_depth: dict[int, list[dict[str, Any]]] = defaultdict(list)
        concepts: set[str] = set()
        layers: set[str] = set()
        files_touched: set[str] = set()
        for n in nodes:
            by_depth[n["depth"]].append(n)
            if n.get("concept"):
                concepts.add(n["concept"])
            if n.get("layer"):
                layers.add(n["layer"])
            if n.get("path"):
                files_touched.add(n["path"])

        return {
            "mode": "impact",
            "kind": tkind,
            "direction": direction,
            "max_depth": max_depth,
            "target": root_info,
            "truncated": truncated,
            "summary": {
                "total": len(nodes),
                "direct": len(by_depth.get(1, [])),
                "transitive": len(nodes) - len(by_depth.get(1, [])),
                "affected_files": len(files_touched),
                "affected_concepts": sorted(concepts),
                "affected_layers": sorted(layers),
            },
            "nodes": nodes,
        }

    def paths(
        self,
        src: str,
        dst: str,
        *,
        kind: str = "auto",
        max_depth: int = 6,
        max_paths: int = 5,
    ) -> dict[str, Any]:
        """Find up to `max_paths` shortest directed paths from `src` to `dst`."""
        max_depth = max(1, min(12, int(max_depth)))
        max_paths = max(1, min(20, int(max_paths)))
        skind, sid = self.resolve_target(src, kind=kind)
        dkind, did = self.resolve_target(dst, kind=skind if kind == "auto" else kind)
        if skind != dkind:
            raise TraceError(f"source ({skind}) and destination ({dkind}) must be the same kind (both files or both symbols)")

        def _search(start: Any, goal: Any) -> list[list[Any]]:
            if start == goal:
                return [[start]]
            found: list[list[Any]] = []
            best_len: int | None = None
            q: deque[list[Any]] = deque([[start]])
            # Bounded expansions to stay instant even on dense graphs
            expansions = 0
            max_expansions = 10_000
            while q and len(found) < max_paths and expansions < max_expansions:
                path = q.popleft()
                if best_len is not None and len(path) > best_len + 1:
                    break
                if len(path) - 1 >= max_depth:
                    continue
                expansions += 1
                last = path[-1]
                for nb, _edge in self._neighbors(skind, last, "callees"):
                    if nb in path:
                        continue
                    nxt = [*path, nb]
                    if nb == goal:
                        if best_len is None:
                            best_len = len(nxt)
                        found.append(nxt)
                        if len(found) >= max_paths:
                            break
                    elif best_len is None or len(nxt) <= best_len:
                        q.append(nxt)
            return found

        raw_paths = _search(sid, did)
        reverse_exists = False
        if not raw_paths and sid != did:
            reverse_exists = bool(_search(did, sid))

        formatted_paths = []
        for p in raw_paths:
            steps = [self._node_info(skind, nid) for nid in p]
            edges = []
            for a, b in itertools.pairwise(p):
                if skind == "file":
                    w = self.file_out.get(a, {}).get(b, [0, 0, 0])
                    edges.append({"includes": w[0], "calls": w[1], "other": w[2], "weight": w[0] + w[1] + w[2]})
                else:
                    w_s = self.sym_out.get(a, {}).get(b, 0)
                    edges.append({"weight": w_s})
            formatted_paths.append({"hops": len(p) - 1, "nodes": steps, "edges": edges})

        return {
            "mode": "paths",
            "kind": skind,
            "max_depth": max_depth,
            "src": self._node_info(skind, sid),
            "dst": self._node_info(skind, did),
            "paths": formatted_paths,
            "reverse_exists": reverse_exists,
        }


def format_impact_text(res: dict[str, Any], *, max_items: int = 50) -> str:
    t = res["target"]
    s = res["summary"]
    dir_lbl = {"callers": "Upstream impact (who depends on this)", "callees": "Downstream dependencies (what this uses)", "both": "Upstream + downstream"}[res["direction"]]
    lines = [
        f"Trace Impact [{res['kind']}]: {t['label']}",
        f"Direction: {dir_lbl} (max depth {res['max_depth']})",
        f"Summary: {s['total']} reached ({s['direct']} direct, {s['transitive']} transitive) across {s['affected_files']} files"
        + (" [truncated]" if res.get("truncated") else ""),
    ]
    if s.get("affected_layers"):
        lines.append("Affected layers: " + ", ".join(s["affected_layers"]))
    if s.get("affected_concepts"):
        lines.append("Affected concepts: " + ", ".join(s["affected_concepts"][:12]))

    nodes = res.get("nodes") or []
    if not nodes:
        lines.append("\nNo connected nodes found in this direction.")
        return "\n".join(lines)

    by_depth: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for n in nodes:
        by_depth[n["depth"]].append(n)

    shown = 0
    for depth in sorted(by_depth):
        lines.append(f"\nDepth {depth} ({len(by_depth[depth])}):")
        for n in by_depth[depth]:
            if shown >= max_items:
                lines.append(f"  ... and {len(nodes) - shown} more")
                return "\n".join(lines)
            arrow = "<-" if n["direction"] == "callers" else "->"
            loc = f" ({n['path']}:{n['line']})" if res["kind"] == "symbol" else ""
            lines.append(f"  {arrow} {n['label']}{loc}  [via {n['via']}]")
            shown += 1
    return "\n".join(lines)


def format_paths_text(res: dict[str, Any]) -> str:
    src = res["src"]["label"]
    dst = res["dst"]["label"]
    lines = [
        f"Trace Path [{res['kind']}]: {src} -> {dst} (max depth {res['max_depth']})",
    ]
    paths = res.get("paths") or []
    if not paths:
        lines.append("No directed path found within max depth.")
        if res.get("reverse_exists"):
            lines.append(f"Note: a reverse path exists from {dst} -> {src}.")
        return "\n".join(lines)

    lines.append(f"Found {len(paths)} path{'s' if len(paths) != 1 else ''}:")
    for idx, p in enumerate(paths, 1):
        chain = " -> ".join(n["label"] for n in p["nodes"])
        lines.append(f"  {idx}. ({p['hops']} hop{'s' if p['hops'] != 1 else ''}) {chain}")
    return "\n".join(lines)
