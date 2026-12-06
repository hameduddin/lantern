"""Reader review notes and flags: storage, deterministic merge, staleness checks, and export."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import uuid
from datetime import UTC, datetime
from typing import Any

VALID_STATUSES = ("reviewed", "question", "suspect", "follow_up")
REVIEWS_FORMAT = "lantern-reviews-v1"

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS review_notes (
    id            TEXT PRIMARY KEY,
    target        TEXT NOT NULL,
    reviewer      TEXT NOT NULL DEFAULT 'local',
    status        TEXT,
    tags          TEXT NOT NULL DEFAULT '[]',
    body          TEXT NOT NULL DEFAULT '',
    commit_sha    TEXT,
    target_sha256 TEXT,
    line_anchor   TEXT,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    deleted       INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS review_notes_by_target ON review_notes(target);
CREATE INDEX IF NOT EXISTS review_notes_by_status ON review_notes(status);
"""


def _utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def ensure_table(db: sqlite3.Connection) -> None:
    db.executescript(_SCHEMA_SQL)


def normalize_review(raw: dict[str, Any], default_commit: str | None = None) -> dict[str, Any] | None:
    """Validate and normalize one review record into the canonical dict shape."""
    if not isinstance(raw, dict):
        return None
    target = str(raw.get("target") or "").strip()
    if not target:
        return None
    rid = str(raw.get("id") or "").strip() or uuid.uuid4().hex
    reviewer = str(raw.get("reviewer") or "local").strip() or "local"
    status = raw.get("status")
    if status is not None:
        status = str(status).strip().lower() or None
        if status and status not in VALID_STATUSES:
            status = None
    tags_raw = raw.get("tags")
    if isinstance(tags_raw, str):
        try:
            tags_raw = json.loads(tags_raw)
        except ValueError:
            tags_raw = [t.strip() for t in tags_raw.split(",") if t.strip()]
    tags = []
    if isinstance(tags_raw, list):
        seen = set()
        for t in tags_raw:
            s = str(t or "").strip()
            if s and s not in seen:
                seen.add(s)
                tags.append(s)
    body = str(raw.get("body") or "")
    commit_sha = str(raw.get("commit_sha") or default_commit or "").strip() or None
    target_sha256 = str(raw.get("target_sha256") or "").strip() or None
    line_anchor = raw.get("line_anchor")
    if isinstance(line_anchor, str):
        try:
            line_anchor = json.loads(line_anchor)
        except ValueError:
            line_anchor = None
    if not isinstance(line_anchor, dict):
        line_anchor = None
    now = _utc_now()
    created_at = str(raw.get("created_at") or now)
    updated_at = str(raw.get("updated_at") or created_at)
    deleted = 1 if raw.get("deleted") else 0
    return {
        "id": rid,
        "target": target,
        "reviewer": reviewer,
        "status": status,
        "tags": tags,
        "body": body,
        "commit_sha": commit_sha,
        "target_sha256": target_sha256,
        "line_anchor": line_anchor,
        "created_at": created_at,
        "updated_at": updated_at,
        "deleted": deleted,
    }


def compute_target_hashes(db: sqlite3.Connection) -> dict[str, str]:
    """Return {target_id: sha256} for files, symbols, and regions in a knowledge database."""
    hashes: dict[str, str] = {}
    try:
        for path, cur_sha, sha in db.execute(
            "SELECT path, current_sha256, sha256 FROM file_notes"
        ):
            h = cur_sha or sha
            if h:
                hashes[f"file:{path}"] = h
    except sqlite3.OperationalError:
        pass
    try:
        for path, text in db.execute("SELECT path, text FROM files"):
            k = f"file:{path}"
            if k not in hashes and text is not None:
                hashes[k] = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()
    except sqlite3.OperationalError:
        pass
    try:
        for target, sha in db.execute("SELECT target, sha256 FROM symbol_notes WHERE sha256 IS NOT NULL"):
            if sha:
                hashes[target] = sha
    except sqlite3.OperationalError:
        pass
    try:
        for target, cur_sha, sha in db.execute("SELECT target, current_sha256, sha256 FROM regions"):
            h = cur_sha or sha
            if h:
                hashes[target] = h
    except sqlite3.OperationalError:
        pass
    return hashes


def _snippet_sha(lines: list[str], start_line: int, end_line: int) -> str:
    lo = max(1, int(start_line))
    hi = max(lo, int(end_line))
    chunk = "\n".join(ln.rstrip() for ln in lines[lo - 1 : hi])
    return hashlib.sha256(chunk.encode("utf-8", "replace")).hexdigest()


def _reanchor_line(
    file_lines: dict[str, list[str]], target: str, anchor: dict[str, Any] | None
) -> tuple[bool, dict[str, Any] | None]:
    """Check whether a line/region anchor still matches, or find its moved line range."""
    if not anchor or not isinstance(anchor, dict):
        return False, None
    path = anchor.get("path")
    if not path:
        if target.startswith("file:"):
            parts = target[5:].rsplit(":", 1)
            path = parts[0] if len(parts) == 2 and parts[1].isdigit() else None
        elif target.startswith("region:"):
            parts = target[7:].rsplit(":", 1)
            path = parts[0] if len(parts) == 2 else None
    if not path or path not in file_lines:
        return False, None
    lines = file_lines[path]
    s_line = int(anchor.get("start_line") or 0)
    e_line = int(anchor.get("end_line") or s_line)
    want_sha = str(anchor.get("snippet_sha") or "").strip()
    if not want_sha and anchor.get("snippet"):
        norm_snip = "\n".join(ln.rstrip() for ln in str(anchor["snippet"]).splitlines())
        if norm_snip:
            want_sha = hashlib.sha256(norm_snip.encode("utf-8", "replace")).hexdigest()
    if s_line <= 0 or not want_sha:
        return False, None
    span = max(1, e_line - s_line + 1)
    if e_line <= len(lines) and _snippet_sha(lines, s_line, e_line) == want_sha:
        return False, None
    # Scan file for moved block matching want_sha (closest to original start_line wins)
    best: tuple[int, int] | None = None
    for idx in range(1, len(lines) - span + 2):
        if _snippet_sha(lines, idx, idx + span - 1) == want_sha:
            dist = abs(idx - s_line)
            if best is None or dist < best[0]:
                best = (dist, idx)
    if best is not None:
        ns = best[1]
        return False, {"path": path, "from_line": s_line, "start_line": ns, "end_line": ns + span - 1}
    return True, None


def read_reviews(db: sqlite3.Connection, include_deleted: bool = False) -> list[dict[str, Any]]:
    """Read review_notes rows from a knowledge database (empty list on older DBs)."""
    try:
        sql = (
            "SELECT id, target, reviewer, status, tags, body, commit_sha, target_sha256, "
            "line_anchor, created_at, updated_at, deleted FROM review_notes"
        )
        if not include_deleted:
            sql += " WHERE deleted = 0"
        sql += " ORDER BY updated_at DESC, id ASC"
        rows = db.execute(sql).fetchall()
    except sqlite3.OperationalError:
        return []
    current_hashes = compute_target_hashes(db)
    file_lines: dict[str, list[str]] = {}
    if any(r[8] for r in rows):
        try:
            for p, txt in db.execute("SELECT path, text FROM files"):
                if txt is not None:
                    file_lines[p] = txt.splitlines()
        except sqlite3.OperationalError:
            pass
    out = []
    for r in rows:
        try:
            tags = json.loads(r[4] or "[]")
        except ValueError:
            tags = []
        try:
            anchor = json.loads(r[8]) if r[8] else None
        except ValueError:
            anchor = None
        target = r[1]
        saved_sha = r[7]
        cur_sha = current_hashes.get(target)
        line_stale, moved = _reanchor_line(file_lines, target, anchor)
        stale = bool((saved_sha and cur_sha and saved_sha != cur_sha) or line_stale)
        out.append({
            "id": r[0],
            "target": target,
            "reviewer": r[2],
            "status": r[3],
            "tags": tags if isinstance(tags, list) else [],
            "body": r[5] or "",
            "commit_sha": r[6],
            "target_sha256": saved_sha,
            "line_anchor": anchor,
            "reanchored_to": moved,
            "created_at": r[9],
            "updated_at": r[10],
            "deleted": int(r[11] or 0),
            "stale": stale,
        })
    return out


def merge_reviews(
    db: sqlite3.Connection,
    incoming: list[dict[str, Any]],
    default_commit: str | None = None,
) -> dict[str, int]:
    """Deterministic last-write-wins merge by id into db.review_notes."""
    ensure_table(db)
    existing = {
        r[0]: r[1]
        for r in db.execute("SELECT id, updated_at FROM review_notes").fetchall()
    }
    inserted = 0
    updated = 0
    skipped = 0
    for raw in incoming or []:
        rec = normalize_review(raw, default_commit=default_commit)
        if rec is None:
            skipped += 1
            continue
        prev_ts = existing.get(rec["id"])
        if prev_ts is not None and prev_ts > rec["updated_at"]:
            skipped += 1
            continue
        db.execute(
            """
            INSERT INTO review_notes
                (id, target, reviewer, status, tags, body, commit_sha, target_sha256,
                 line_anchor, created_at, updated_at, deleted)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                target=excluded.target,
                reviewer=excluded.reviewer,
                status=excluded.status,
                tags=excluded.tags,
                body=excluded.body,
                commit_sha=excluded.commit_sha,
                target_sha256=excluded.target_sha256,
                line_anchor=excluded.line_anchor,
                created_at=excluded.created_at,
                updated_at=excluded.updated_at,
                deleted=excluded.deleted
            """,
            (
                rec["id"],
                rec["target"],
                rec["reviewer"],
                rec["status"],
                json.dumps(rec["tags"], ensure_ascii=False),
                rec["body"],
                rec["commit_sha"],
                rec["target_sha256"],
                json.dumps(rec["line_anchor"], ensure_ascii=False) if rec["line_anchor"] else None,
                rec["created_at"],
                rec["updated_at"],
                rec["deleted"],
            ),
        )
        if prev_ts is None:
            inserted += 1
        else:
            updated += 1
        existing[rec["id"]] = rec["updated_at"]
    return {"inserted": inserted, "updated": updated, "skipped": skipped}


def load_reviews_source(path: str) -> list[dict[str, Any]]:
    """Load review records from either a JSON export file or an existing .lantern.sqlite DB."""
    if not path or not os.path.exists(path):
        raise FileNotFoundError(f"reviews source not found: {path}")
    with open(path, "rb") as f:
        head = f.read(16)
    if head.startswith(b"SQLite format 3\x00"):
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            return read_reviews(conn, include_deleted=True)
        finally:
            conn.close()
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict) and isinstance(data.get("reviews"), list):
        return [x for x in data["reviews"] if isinstance(x, dict)]
    raise ValueError(f"unrecognized reviews JSON format in {path}")


def export_reviews_payload(db: sqlite3.Connection, include_deleted: bool = False) -> dict[str, Any]:
    """Build a portable JSON envelope for review_notes."""
    project = ""
    commit = ""
    try:
        row = db.execute("SELECT name FROM projects LIMIT 1").fetchone()
        if row:
            project = row[0] or ""
        crow = db.execute("SELECT hash FROM commits ORDER BY id DESC LIMIT 1").fetchone()
        if crow:
            commit = crow[0] or ""
    except sqlite3.OperationalError:
        pass
    return {
        "format": REVIEWS_FORMAT,
        "exported_at": _utc_now(),
        "project": project,
        "commit": commit,
        "reviews": read_reviews(db, include_deleted=include_deleted),
    }


def build_database_export_zip(
    db_path: str,
    extra_reviews: list[dict[str, Any]] | None = None,
    include_reviews: bool = True,
    log=print,
) -> tuple[str, bytes]:
    """Build a sanitized knowledge database zip, optionally merging extra browser review notes."""
    from lantern import export as EXP

    info = EXP.db_info(db_path)
    tag = info["name"] + ("-" + info["commit"][:12] if info["commit"] else "")
    raw_db = EXP._db_without_root(db_path, info["root"], log)
    if extra_reviews is not None or not include_reviews:
        with tempfile.TemporaryDirectory(prefix="lantern_revexp_") as td:
            tmp_db = os.path.join(td, "db.sqlite")
            with open(tmp_db, "wb") as f:
                f.write(raw_db)
            conn = sqlite3.connect(tmp_db)
            try:
                ensure_table(conn)
                if not include_reviews:
                    conn.execute("DELETE FROM review_notes")
                elif extra_reviews:
                    merge_reviews(conn, extra_reviews, default_commit=info.get("commit"))
                conn.commit()
                conn.execute("VACUUM")
            finally:
                conn.close()
            with open(tmp_db, "rb") as f:
                raw_db = f.read()
    dn = os.path.basename(db_path)
    man = EXP._manifest(
        "database",
        info,
        None,
        "database",
        [{"path": dn, "sha256": EXP._sha(raw_db), "size": len(raw_db)}],
        {"includes_reviews": bool(include_reviews)},
    )
    budget = EXP._Budget(500)
    z = EXP._Zip("database", info["built_at"], budget)
    z.add("manifest-database.json", 0o100644, man)
    z.add(dn, 0o100644, raw_db)
    suffix = "-database-reviewed.zip" if (include_reviews and extra_reviews) else "-database.zip"
    return tag + suffix, z.close()
