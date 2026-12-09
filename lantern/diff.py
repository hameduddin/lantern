"""Structural commit diff engine for Lantern (`lantern diff` and viewer `#diff`).

Compares two indexed snapshots (from the same index DB, two separate SQLite DBs, or ad-hoc git
revisions materialized via `git archive` into `.lantern/diff-cache/<sha12>.sqlite`). Produces a
compact, deterministic JSON diff covering files, symbols, file dependencies, layer breaks,
knowledge staleness, and affected reader review notes.
"""

from __future__ import annotations

import datetime
import difflib
import hashlib
import io
import json
import os
import re
import sqlite3
import subprocess
import tarfile
import tempfile
from collections import defaultdict
from pathlib import Path
from typing import Any

from lantern.config import CXX, DATA_LANGUAGES, load_config

LINK_KINDS = ("calls", "uses", "inherits", "overrides")
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()

DEFAULT_MAX_PATCH_FILE_LINES = 5000
DEFAULT_MAX_PATCH_FILE_BYTES = 300_000
DEFAULT_MAX_PATCH_LINES = 200
DEFAULT_MAX_TOTAL_PATCH_BYTES = 1_500_000


class DiffError(Exception):
    """User-facing error raised when diff inputs cannot be resolved or indexed."""


def _now() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds")


def _short_hash(h: str | None) -> str:
    return (h or "")[:12]


def _git(repo: str, *args: str, binary: bool = False) -> str | bytes:
    r = subprocess.run(["git", "-C", repo, *args], check=False, capture_output=True)
    if r.returncode != 0:
        err = r.stderr.decode("utf-8", "replace").strip()
        raise DiffError(f"git {' '.join(args[:2])} failed in {repo}: {err}")
    return r.stdout if binary else r.stdout.decode("utf-8", "replace")


def _is_git_repo(repo: str | None) -> bool:
    if not repo or not os.path.isdir(repo):
        return False
    r = subprocess.run(["git", "-C", repo, "rev-parse", "--git-dir"], check=False, capture_output=True)
    return r.returncode == 0


def _validate_rev_token(rev: str) -> str:
    """Reject empty, option-like ('-...'), whitespace, or control-char git rev tokens."""
    s = (rev or "").strip()
    if not s or len(s) > 256 or s.startswith("-") or any(c.isspace() or ord(c) < 32 for c in s):
        raise DiffError(f"invalid git revision: {rev!r}")
    return s


def resolve_git_rev(repo: str, rev: str) -> str:
    """Resolve a git revspec (branch, tag, HEAD~1, short SHA) to a full 40-char commit SHA."""
    rev = _validate_rev_token(rev)
    if not _is_git_repo(repo):
        raise DiffError(f"{repo} is not a git repository; pass --from-db / --to-db instead")
    try:
        out = _git(repo, "rev-parse", "--verify", f"{rev}^{{commit}}")
        return str(out).strip()
    except DiffError as e:
        sh = subprocess.run(
            ["git", "-C", repo, "rev-parse", "--is-shallow-repository"],
            check=False,
            capture_output=True,
            text=True,
        )
        if sh.returncode == 0 and sh.stdout.strip() == "true":
            raise DiffError(
                f"{e} (repository is a shallow clone; run 'git fetch --unshallow' or pass an available commit)"
            ) from e
        raise


def git_head_sha(repo: str | None) -> str | None:
    if not _is_git_repo(repo):
        return None
    r = subprocess.run(["git", "-C", repo, "rev-parse", "--verify", "HEAD^{commit}"], check=False, capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None


def _git_prefix(repo: str) -> str:
    r = subprocess.run(["git", "-C", repo, "rev-parse", "--show-prefix"], check=False, capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else ""


def _git_toplevel(repo: str) -> str:
    return str(_git(repo, "rev-parse", "--show-toplevel")).strip()


def _git_archive_to_dir(repo: str, sha: str, dest_dir: str) -> None:
    """Extract commit `sha` (scoped to `repo` subdir if inside a larger git repo) into `dest_dir`."""
    toplevel = _git_toplevel(repo)
    prefix = _git_prefix(repo)
    args = ["archive", "--format=tar", sha]
    if prefix:
        args += ["--", prefix.rstrip("/")]
    raw = _git(toplevel, *args, binary=True)
    assert isinstance(raw, bytes)
    dest_real = os.path.realpath(dest_dir)
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tf:
        for member in tf.getmembers():
            name = member.name
            while name.startswith("./"):
                name = name[2:]
            name = name.lstrip("/")
            if prefix:
                if name == prefix.rstrip("/"):
                    continue
                if not name.startswith(prefix):
                    continue
                rel = name[len(prefix):]
            else:
                rel = name
            if not rel or rel.startswith("/") or ".." in rel.split("/"):
                continue
            target = os.path.realpath(os.path.join(dest_real, rel))
            if not (target == dest_real or target.startswith(dest_real + os.sep)):
                continue
            if member.isdir():
                os.makedirs(target, exist_ok=True)
            elif member.isfile():
                os.makedirs(os.path.dirname(target), exist_ok=True)
                src_f = tf.extractfile(member)
                if src_f is not None:
                    with src_f, open(target, "wb") as out_f:
                        out_f.write(src_f.read())
            # Symlinks and special device entries are skipped for safety.


def _rewrite_compdb(compdb_path: str, real_repo: str, tmp_dir: str, dest_path: str) -> str | None:
    """Write a temporary compile_commands.json rewriting repo paths to tmp_dir, or None on error."""
    if not compdb_path or not os.path.isfile(compdb_path):
        return None
    try:
        with open(compdb_path, encoding="utf-8") as f:
            entries = json.load(f)
        if not isinstance(entries, list):
            return None
    except (OSError, ValueError):
        return None

    roots = sorted(
        {r.rstrip("/") for r in (os.path.abspath(real_repo), os.path.realpath(real_repo)) if r},
        key=len,
        reverse=True,
    )
    tmp_abs = os.path.realpath(tmp_dir).rstrip("/")
    root_rx = (
        re.compile(r"(?<![\w.-])(?:" + "|".join(re.escape(r) for r in roots) + r")(?=/|$|[\s\"',;:])")
        if roots
        else None
    )

    def _sub(s: str) -> str:
        return root_rx.sub(lambda _m: tmp_abs, s) if root_rx else s

    rewritten = []
    for e in entries:
        if not isinstance(e, dict):
            continue
        ne = dict(e)
        for k in ("directory", "file", "command"):
            if isinstance(ne.get(k), str):
                ne[k] = _sub(ne[k])
        if isinstance(ne.get("arguments"), list):
            ne["arguments"] = [_sub(x) if isinstance(x, str) else x for x in ne["arguments"]]
        # Only keep translation units that actually exist in the archived revision; normalize
        # relative paths like ../src/foo.cpp against build/ dirs that are gitignored in tmp_src.
        dir_val = ne.get("directory") if isinstance(ne.get("directory"), str) else tmp_abs
        fpath = ne.get("file")
        if isinstance(fpath, str):
            full = os.path.normpath(fpath if os.path.isabs(fpath) else os.path.join(dir_val, fpath))
            if not os.path.isfile(full):
                continue
        if isinstance(dir_val, str) and (dir_val == tmp_abs or dir_val.startswith(tmp_abs + os.sep)):
            os.makedirs(dir_val, exist_ok=True)
        rewritten.append(ne)
    with open(dest_path, "w", encoding="utf-8") as f:
        json.dump(rewritten, f)
    return dest_path


def _sqlite_ro_uri(db_path: str) -> str:
    return Path(db_path).resolve().as_uri() + "?mode=ro"


def index_git_revision_cached(
    repo: str,
    rev: str,
    cache_dir: str,
    *,
    config_path: str | None = None,
    compdb: str | None = None,
    jobs: int | None = None,
    log=print,
) -> tuple[str, str]:
    """Index git revision `rev` into an isolated SQLite DB under `cache_dir` (cached by sha+config).

    Never modifies the main `.lantern/index.sqlite` and never creates a git worktree inside `repo`.
    Returns `(sqlite_db_path, full_sha)`.
    """
    from lantern.index import run_index

    repo_abs = os.path.realpath(repo)
    sha = resolve_git_rev(repo_abs, rev)
    cfg = load_config(repo_abs, config_path=config_path, compdb=compdb)
    cfg_sig = hashlib.sha256(cfg.to_json().encode("utf-8")).hexdigest()[:8]
    os.makedirs(cache_dir, exist_ok=True)
    cache_db = os.path.join(cache_dir, f"{sha[:12]}-{cfg_sig}.sqlite")

    # Fast cache hit check (must be a clean snapshot of sha)
    if os.path.isfile(cache_db):
        try:
            conn = sqlite3.connect(_sqlite_ro_uri(cache_db), uri=True)
            try:
                row = conn.execute(
                    "SELECT hash FROM commits WHERE hash=? AND dirty=0 ORDER BY id DESC LIMIT 1",
                    (sha,),
                ).fetchone()
                if row and row[0] == sha:
                    return cache_db, sha
            finally:
                conn.close()
        except sqlite3.Error:
            pass

    log(f"diff: indexing revision {rev} ({sha[:12]}) into isolated cache...")
    tmp_db = cache_db + f".tmp.{os.getpid()}"
    if os.path.exists(tmp_db):
        os.remove(tmp_db)

    eff_config = os.path.abspath(config_path) if config_path else (cfg.source if cfg.source and os.path.isfile(cfg.source) else None)
    if compdb:
        eff_compdb = os.path.abspath(compdb)
    elif cfg.compdb:
        eff_compdb = cfg.compdb if os.path.isabs(cfg.compdb) else os.path.abspath(os.path.join(repo_abs, cfg.compdb))
    else:
        eff_compdb = None

    degraded = False
    with tempfile.TemporaryDirectory(prefix="lantern-diff-src-") as tmp_src:
        _git_archive_to_dir(repo_abs, sha, tmp_src)
        tmp_compdb = None
        if eff_compdb and any(lang in CXX for lang in cfg.languages):
            tmp_compdb = _rewrite_compdb(
                eff_compdb, repo_abs, tmp_src, os.path.join(tmp_src, ".lantern_compdb.json")
            )
        overrides: dict[str, Any] = {}
        if jobs is not None:
            overrides["jobs"] = jobs
        # Ensure we use the same language list as the current repo config even if an older commit
        # lacked lantern.toml or had different auto-detection.
        overrides["languages"] = list(cfg.languages)
        try:
            run_index(
                tmp_src,
                compdb=tmp_compdb,
                db_path=tmp_db,
                config_path=eff_config,
                log=lambda _m: None,
                overrides=overrides,
                commit_hash=sha,
                commit_branch=rev if rev != sha else None,
                project_root="",
            )
        except Exception as exc:
            # If C/C++ indexing fails on an older revision due to changed build/header layout,
            # degrade gracefully to non-CXX languages if available, else raise DiffError.
            non_cxx = [lang for lang in cfg.languages if lang not in CXX and lang not in DATA_LANGUAGES]
            if any(lang in CXX for lang in cfg.languages) and non_cxx:
                log(f"warning: C/C++ indexing failed on {sha[:12]} ({exc}); indexing {', '.join(non_cxx)} only")
                if os.path.exists(tmp_db):
                    os.remove(tmp_db)
                overrides["languages"] = non_cxx
                degraded = True
                try:
                    run_index(
                        tmp_src,
                        compdb=None,
                        db_path=tmp_db,
                        config_path=eff_config,
                        log=lambda _m: None,
                        overrides=overrides,
                        commit_hash=sha,
                        commit_branch=rev if rev != sha else None,
                        project_root="",
                    )
                except Exception as exc2:
                    if os.path.exists(tmp_db):
                        os.remove(tmp_db)
                    raise DiffError(f"failed to index revision {rev} ({sha[:12]}): {exc2}") from exc2
            else:
                if os.path.exists(tmp_db):
                    os.remove(tmp_db)
                raise DiffError(f"failed to index revision {rev} ({sha[:12]}): {exc}") from exc

    # Never poison the primary cfg_sig cache slot with a degraded non-CXX fallback run
    target_db = os.path.join(cache_dir, f"{sha[:12]}-{cfg_sig}-nocxx.sqlite") if degraded else cache_db
    os.replace(tmp_db, target_db)
    return target_db, sha


# ---------------------------------------------------------------------------------------------
# Snapshot readers


def _open_ro(db_path: str) -> sqlite3.Connection:
    if not db_path or not os.path.isfile(db_path):
        raise DiffError(f"database not found: {db_path}")
    conn = sqlite3.connect(_sqlite_ro_uri(db_path), uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _table_names(db: sqlite3.Connection) -> set[str]:
    return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _resolve_commit_row(db: sqlite3.Connection, rev: str | None = None) -> sqlite3.Row:
    if not rev:
        row = db.execute("SELECT * FROM commits ORDER BY id DESC LIMIT 1").fetchone()
        if row is None:
            raise DiffError("database holds no indexed commits")
        return row
    row = db.execute("SELECT * FROM commits WHERE hash LIKE ? ORDER BY id DESC LIMIT 1", (rev + "%",)).fetchone()
    if row is not None:
        return row
    if rev.isdigit():
        row = db.execute("SELECT * FROM commits WHERE id = ?", (int(rev),)).fetchone()
        if row is not None:
            return row
    raise DiffError(f"no indexed commit matching {rev!r} in database")


def _has_commit_in_db(db_path: str, sha: str) -> bool:
    if not db_path or not os.path.isfile(db_path) or not sha:
        return False
    try:
        conn = _open_ro(db_path)
        try:
            row = conn.execute(
                "SELECT 1 FROM commits WHERE hash LIKE ? AND dirty = 0 LIMIT 1",
                (sha + "%",),
            ).fetchone()
            return row is not None
        finally:
            conn.close()
    except (sqlite3.Error, DiffError):
        return False


def _read_snapshot(db: sqlite3.Connection, commit_rev: str | None = None) -> dict[str, Any]:
    crow = _resolve_commit_row(db, commit_rev)
    cid = crow["id"]
    files: dict[str, dict[str, Any]] = {}
    file_id_to_path: dict[int, str] = {}
    for r in db.execute(
        "SELECT id, path, language, sha256, line_count, text, modified FROM files WHERE commit_id = ?",
        (cid,),
    ):
        fid = r["id"]
        path = r["path"]
        file_id_to_path[fid] = path
        files[path] = {
            "id": fid,
            "path": path,
            "language": r["language"] or "",
            "sha256": r["sha256"] or "",
            "lines": int(r["line_count"] or 0),
            "text": r["text"] or "",
            "modified": bool(r["modified"]),
        }

    # Symbols (filter out namespaces and rows without a file_id)
    syms_by_file: dict[str, list[dict[str, Any]]] = defaultdict(list)
    sym_file_by_id: dict[int, int] = {}
    sym_count = 0
    for r in db.execute(
        "SELECT id, key, name, qualified_name, kind, file_id, start_line, end_line, is_defined, signature, code_hash "
        "FROM symbols WHERE commit_id = ?",
        (cid,),
    ):
        fid = r["file_id"]
        if fid is not None:
            sym_file_by_id[r["id"]] = fid
        if fid is None or r["kind"] == "namespace":
            continue
        path = file_id_to_path.get(fid)
        if not path:
            continue
        sym_count += 1
        syms_by_file[path].append(
            {
                "id": r["id"],
                "key": r["key"] or "",
                "name": r["name"] or "",
                "qualified_name": r["qualified_name"] or "",
                "kind": r["kind"] or "",
                "path": path,
                "start_line": int(r["start_line"] or 0),
                "end_line": int(r["end_line"] or 0),
                "is_defined": bool(r["is_defined"]),
                "signature": r["signature"] or "",
                "code_hash": r["code_hash"] or "",
            }
        )

    # File-to-file edges (exact parity with build.py: all LINK_KINDS + includes, site_file_id fallback, no self-loops)
    edges: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0, 0])  # [includes, calls, other]
    placeholders = ",".join("?" * len(LINK_KINDS))
    for r in db.execute(
        f"SELECT kind, src_symbol_id, dst_symbol_id, site_file_id FROM relationships "
        f"WHERE commit_id = ? AND kind IN ({placeholders})",
        (cid, *LINK_KINDS),
    ):
        fa = r["site_file_id"] or sym_file_by_id.get(r["src_symbol_id"])
        fb = sym_file_by_id.get(r["dst_symbol_id"])
        if fa is None or fb is None or fa == fb:
            continue
        pa, pb = file_id_to_path.get(fa), file_id_to_path.get(fb)
        if not pa or not pb or pa == pb:
            continue
        if r["kind"] == "calls":
            edges[(pa, pb)][1] += 1
        else:
            edges[(pa, pb)][2] += 1

    for r in db.execute(
        "SELECT src_file_id, dst_file_id FROM relationships WHERE commit_id = ? AND kind = 'includes'",
        (cid,),
    ):
        fa, fb = r["src_file_id"], r["dst_file_id"]
        if fa is None or fb is None or fa == fb:
            continue
        pa, pb = file_id_to_path.get(fa), file_id_to_path.get(fb)
        if not pa or not pb or pa == pb:
            continue
        edges[(pa, pb)][0] += 1

    return {
        "commit": {
            "id": cid,
            "hash": crow["hash"] or "",
            "short": _short_hash(crow["hash"]),
            "branch": crow["branch"] or "",
            "dirty": bool(crow["dirty"]),
            "indexed_at": crow["indexed_at"] or "",
            "indexer": crow["indexer"] or "",
            "file_count": len(files),
            "symbol_count": sym_count,
        },
        "files": files,
        "syms_by_file": dict(syms_by_file),
        "edges": dict(edges),
    }


def _read_layers_from_db(db: sqlite3.Connection) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """Return (layers_by_id, file_path -> layer_id) if knowledge tables exist, else ({}, {})."""
    tables = _table_names(db)
    if "layers" not in tables or "layer_members" not in tables:
        return {}, {}
    layers: dict[str, dict[str, Any]] = {}
    for r in db.execute("SELECT id, title, sort_order, side FROM layers ORDER BY seq"):
        layers[r["id"]] = {
            "id": r["id"],
            "title": r["title"] or r["id"],
            "order": float(r["sort_order"]) if r["sort_order"] is not None else 0.0,
            "side": bool(r["side"]),
        }
    file_layer: dict[str, str] = {}
    for r in db.execute("SELECT layer_id, path FROM layer_members ORDER BY seq"):
        if r["layer_id"] in layers and r["path"] not in file_layer:
            file_layer[r["path"]] = r["layer_id"]
    return layers, file_layer


def _compute_layer_breaks(
    edges: dict[tuple[str, str], list[int]],
    layers: dict[str, dict[str, Any]],
    file_layer: dict[str, str],
) -> dict[tuple[str, str], dict[str, Any]]:
    """Exact parity with build.py: lower layer (higher sort_order) using higher layer (lower sort_order),
    excluding side=1 layers and unlayered files."""
    if not layers or not file_layer:
        return {}
    breaks: dict[tuple[str, str], dict[str, Any]] = {}
    for (pa, pb), (inc, calls, other) in sorted(edges.items()):
        if pa == pb or pa not in file_layer or pb not in file_layer:
            continue
        la = layers[file_layer[pa]]
        lb = layers[file_layer[pb]]
        if not la["side"] and not lb["side"] and la["order"] > lb["order"]:
            breaks[(pa, pb)] = {
                "from": pa,
                "to": pb,
                "lfrom": la["id"],
                "lto": lb["id"],
                "includes": inc,
                "calls": calls,
                "other": other,
            }
    return breaks


# ---------------------------------------------------------------------------------------------
# Rename detection & patch generation


def _detect_git_renames(
    repo: str | None,
    from_hash: str,
    to_hash: str,
    only_old: set[str],
    only_new: set[str],
) -> list[tuple[str, str]]:
    if not repo or not from_hash or not to_hash or not only_old or not only_new or not _is_git_repo(repo):
        return []
    prefix = _git_prefix(repo)
    r = subprocess.run(
        ["git", "-C", repo, "diff", "-M", "--name-status", "-z", from_hash, to_hash, "--", "."],
        check=False,
        capture_output=True,
    )
    if r.returncode != 0:
        return []
    parts = [p.decode("utf-8", "surrogateescape") for p in r.stdout.split(b"\0") if p]
    out: list[tuple[str, str]] = []
    used_old: set[str] = set()
    used_new: set[str] = set()
    i = 0
    while i < len(parts):
        status = parts[i]
        i += 1
        if status.startswith(("R", "C")):
            if i + 1 >= len(parts):
                break
            old_p, new_p = parts[i], parts[i + 1]
            i += 2
            if prefix:
                old_p = old_p.removeprefix(prefix)
                new_p = new_p.removeprefix(prefix)
            if status.startswith("R") and old_p in only_old and new_p in only_new and old_p not in used_old and new_p not in used_new:
                out.append((old_p, new_p))
                used_old.add(old_p)
                used_new.add(new_p)
        else:
            i += 1
    return out


def _detect_sha_renames(
    old_files: dict[str, dict[str, Any]],
    new_files: dict[str, dict[str, Any]],
    only_old: set[str],
    only_new: set[str],
) -> list[tuple[str, str]]:
    """Deterministic 1-to-1 sha256 rename fallback (skips empty files, prefers same basename/dir)."""
    old_by_sha: dict[str, list[str]] = defaultdict(list)
    new_by_sha: dict[str, list[str]] = defaultdict(list)
    for p in sorted(only_old):
        sha = old_files[p]["sha256"]
        if sha and sha != EMPTY_SHA256 and old_files[p]["lines"] > 0:
            old_by_sha[sha].append(p)
    for p in sorted(only_new):
        sha = new_files[p]["sha256"]
        if sha and sha != EMPTY_SHA256 and new_files[p]["lines"] > 0:
            new_by_sha[sha].append(p)

    pairs: list[tuple[str, str]] = []
    for sha in sorted(set(old_by_sha) & set(new_by_sha)):
        olds = list(old_by_sha[sha])
        news = list(new_by_sha[sha])
        # Score candidates: same basename, then shared directory components, then lexicographic
        while olds and news:
            best: tuple[tuple[int, int, str, str], str, str] | None = None
            for op in olds:
                obase = os.path.basename(op)
                odirs = op.split("/")[:-1]
                for np in news:
                    nbase = os.path.basename(np)
                    ndirs = np.split("/")[:-1]
                    same_base = 0 if obase == nbase else 1
                    common = 0
                    for a, b in zip(odirs, ndirs):
                        if a == b:
                            common += 1
                        else:
                            break
                    key = (same_base, -common, op, np)
                    if best is None or key < best[0]:
                        best = (key, op, np)
            assert best is not None
            _, op, np = best
            pairs.append((op, np))
            olds.remove(op)
            news.remove(np)
    return pairs


def _diff_file_text(
    old_path: str,
    new_path: str,
    old_text: str,
    new_text: str,
    *,
    include_patch: bool,
    max_patch_lines: int,
    remaining_budget: int,
) -> tuple[int, int, str, bool, str | None, int]:
    """Return (added_lines, removed_lines, patch_text, patch_truncated, patch_skipped, bytes_used)."""
    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    too_large = (
        len(old_lines) > DEFAULT_MAX_PATCH_FILE_LINES
        or len(new_lines) > DEFAULT_MAX_PATCH_FILE_LINES
        or len(old_text.encode("utf-8", "replace")) > DEFAULT_MAX_PATCH_FILE_BYTES
        or len(new_text.encode("utf-8", "replace")) > DEFAULT_MAX_PATCH_FILE_BYTES
    )
    if too_large:
        added = max(0, len(new_lines) - len(old_lines))
        removed = max(0, len(old_lines) - len(new_lines))
        return added, removed, "", False, ("too_large" if include_patch else None), 0

    if not include_patch:
        sm = difflib.SequenceMatcher(None, old_lines, new_lines)
        added = 0
        removed = 0
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if tag in ("replace", "delete"):
                removed += i2 - i1
            if tag in ("replace", "insert"):
                added += j2 - j1
        return added, removed, "", False, None, 0

    diff_lines = list(
        difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile=f"a/{old_path}",
            tofile=f"b/{new_path}",
            n=3,
            lineterm="",
        )
    )
    added = 0
    removed = 0
    for ln in diff_lines:
        if ln.startswith("+") and not ln.startswith("+++"):
            added += 1
        elif ln.startswith("-") and not ln.startswith("---"):
            removed += 1

    if remaining_budget <= 0:
        return added, removed, "", False, "budget_exceeded", 0

    truncated = False
    if len(diff_lines) > max_patch_lines:
        diff_lines = diff_lines[:max_patch_lines]
        truncated = True
    patch = "\n".join(diff_lines)
    patch_bytes = len(patch.encode("utf-8"))
    if patch_bytes > remaining_budget:
        # Trim lines to fit remaining budget if at least header+few lines fit, else skip
        if remaining_budget < 256:
            return added, removed, "", False, "budget_exceeded", 0
        kept: list[str] = []
        used = 0
        for ln in diff_lines:
            nb = len(ln.encode("utf-8")) + (1 if kept else 0)
            if used + nb > remaining_budget:
                truncated = True
                break
            kept.append(ln)
            used += nb
        patch = "\n".join(kept)
        patch_bytes = len(patch.encode("utf-8"))
    return added, removed, patch, truncated, None, patch_bytes


# ---------------------------------------------------------------------------------------------
# Symbol diffing


def _sym_entry(s: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": s["name"],
        "qualified_name": s["qualified_name"],
        "kind": s["kind"],
        "path": s["path"],
        "line": s["start_line"],
        "signature": s["signature"],
    }


def _match_file_symbols(
    old_syms: list[dict[str, Any]],
    new_syms: list[dict[str, Any]],
) -> tuple[list[tuple[dict[str, Any], dict[str, Any]]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Match symbols 1-to-1 within a (old_path, new_path) file pair without colliding overloads."""
    matched: list[tuple[dict[str, Any], dict[str, Any]]] = []
    rem_old = list(old_syms)
    rem_new = list(new_syms)

    # Pass 1: exact backend key (1-to-1)
    old_by_key = {s["key"]: s for s in rem_old if s["key"]}
    new_by_key = {s["key"]: s for s in rem_new if s["key"]}
    matched_old_ids: set[int] = set()
    matched_new_ids: set[int] = set()
    for k in sorted(set(old_by_key) & set(new_by_key)):
        osym, nsym = old_by_key[k], new_by_key[k]
        matched.append((osym, nsym))
        matched_old_ids.add(osym["id"])
        matched_new_ids.add(nsym["id"])

    rem_old = [s for s in rem_old if s["id"] not in matched_old_ids]
    rem_new = [s for s in rem_new if s["id"] not in matched_new_ids]

    # Pass 2: unique (qualified_name, kind) 1-to-1
    old_by_qk: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    new_by_qk: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for s in rem_old:
        old_by_qk[(s["qualified_name"], s["kind"])].append(s)
    for s in rem_new:
        new_by_qk[(s["qualified_name"], s["kind"])].append(s)
    for qk in sorted(set(old_by_qk) & set(new_by_qk)):
        if len(old_by_qk[qk]) == 1 and len(new_by_qk[qk]) == 1:
            osym, nsym = old_by_qk[qk][0], new_by_qk[qk][0]
            matched.append((osym, nsym))
            matched_old_ids.add(osym["id"])
            matched_new_ids.add(nsym["id"])

    rem_old = [s for s in rem_old if s["id"] not in matched_old_ids]
    rem_new = [s for s in rem_new if s["id"] not in matched_new_ids]

    # Pass 3: unique (name, kind, code_hash) 1-to-1 (catches renamed file/module prefix with identical code)
    old_by_nkh: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    new_by_nkh: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for s in rem_old:
        if s["code_hash"]:
            old_by_nkh[(s["name"], s["kind"], s["code_hash"])].append(s)
    for s in rem_new:
        if s["code_hash"]:
            new_by_nkh[(s["name"], s["kind"], s["code_hash"])].append(s)
    for nkh in sorted(set(old_by_nkh) & set(new_by_nkh)):
        if len(old_by_nkh[nkh]) == 1 and len(new_by_nkh[nkh]) == 1:
            osym, nsym = old_by_nkh[nkh][0], new_by_nkh[nkh][0]
            matched.append((osym, nsym))
            matched_old_ids.add(osym["id"])
            matched_new_ids.add(nsym["id"])

    rem_old = [s for s in rem_old if s["id"] not in matched_old_ids]
    rem_new = [s for s in rem_new if s["id"] not in matched_new_ids]
    return matched, rem_old, rem_new


# ---------------------------------------------------------------------------------------------
# Knowledge & review impact


def extract_target_path(target: str, line_anchor: str | None = None) -> str | None:
    """Extract repo-relative file path from a Lantern target ID or review line_anchor."""
    if not target:
        return None
    if target.startswith("file:"):
        rest = target[5:]
        m = re.match(r"^(.+?):\d+$", rest)
        return m.group(1) if m else rest
    if target.startswith("region:"):
        rest = target[7:]
        m = re.match(r"^(.+?):\d+(?:-\d+)?$", rest)
        return m.group(1) if m else rest
    if target.startswith("symbol:") and "@" in target:
        return target.rsplit("@", 1)[1]
    if line_anchor:
        try:
            la = json.loads(line_anchor) if isinstance(line_anchor, str) else line_anchor
            if isinstance(la, dict) and isinstance(la.get("path"), str) and la["path"]:
                return la["path"]
        except ValueError:
            pass
    return None


def _compute_knowledge_impact(
    kdb: sqlite3.Connection | None,
    to_files: dict[str, dict[str, Any]],
    added_paths: set[str],
    removed_paths: set[str],
    modified_paths: set[str],
    renamed_pairs: list[tuple[str, str]],
    modified_symbols: list[dict[str, Any]],
) -> dict[str, Any]:
    empty = {
        "stale_files": [],
        "stale_symbols": [],
        "stale_regions": [],
        "orphaned_file_notes": [],
        "orphaned_symbol_notes": [],
        "affected_concepts": [],
        "affected_layers": [],
        "affected_reviews": [],
    }
    if kdb is None:
        return empty
    tables = _table_names(kdb)
    if "file_notes" not in tables:
        return empty

    renamed_old = {a for a, _ in renamed_pairs}
    renamed_new = {b for _, b in renamed_pairs}
    touched_all = added_paths | removed_paths | modified_paths | renamed_old | renamed_new
    mod_sym_qnames = {(s["path"], s["qualified_name"]) for s in modified_symbols}

    # Check which files in `kdb` are behind `to_files` (e.g., `lantern diff` run before `lantern update`)
    kdb_file_shas: dict[str, str] = {}
    if "files" in tables:
        cid_row = kdb.execute("SELECT value FROM knowledge_meta WHERE key='commit_id'").fetchone() if "knowledge_meta" in tables else None
        if cid_row and cid_row[0]:
            for r in kdb.execute("SELECT path, sha256 FROM files WHERE commit_id=?", (int(cid_row[0]),)):
                kdb_file_shas[r["path"]] = r["sha256"] or ""

    extra_valid: set[str] = set()
    if "extra_files" in tables:
        for r in kdb.execute("SELECT path FROM extra_files WHERE text IS NOT NULL"):
            extra_valid.add(r["path"])
    valid_paths = set(to_files) | extra_valid

    stale_files: set[str] = set()
    orphaned_file_notes: list[str] = []
    for r in kdb.execute("SELECT path, sha256, stale FROM file_notes ORDER BY path"):
        p = r["path"]
        if p in removed_paths or p not in valid_paths:
            orphaned_file_notes.append(p)
        elif r["stale"] or (p in to_files and p in kdb_file_shas and kdb_file_shas[p] != to_files[p]["sha256"]):
            stale_files.add(p)

    stale_symbols: list[dict[str, Any]] = []
    orphaned_symbol_notes: list[dict[str, Any]] = []
    if "symbol_notes" in tables:
        for r in kdb.execute("SELECT key, qualified_name, path, symbol_id, stale FROM symbol_notes ORDER BY path, key"):
            p = r["path"] or ""
            entry = {"key": r["key"], "qualified_name": r["qualified_name"], "path": p}
            file_behind = bool(p and p in to_files and p in kdb_file_shas and kdb_file_shas[p] != to_files[p]["sha256"])
            if p and (p in removed_paths or p not in valid_paths):
                orphaned_symbol_notes.append(entry)
            elif r["stale"] or (file_behind and (p, r["qualified_name"]) in mod_sym_qnames):
                stale_symbols.append(entry)

    stale_regions: list[dict[str, Any]] = []
    if "regions" in tables:
        for r in kdb.execute(
            "SELECT path, title, start_line, end_line, stale FROM regions WHERE stale = 1 ORDER BY path, start_line"
        ):
            stale_regions.append(
                {
                    "path": r["path"],
                    "title": r["title"] or "",
                    "start_line": int(r["start_line"] or 0),
                    "end_line": int(r["end_line"] or 0),
                }
            )

    affected_concepts: list[dict[str, Any]] = []
    if "concepts" in tables and "concept_members" in tables:
        ctitles = {r["id"]: (r["title"] or r["id"]) for r in kdb.execute("SELECT id, title FROM concepts")}
        cmem: dict[str, list[str]] = defaultdict(list)
        for r in kdb.execute("SELECT concept_id, path FROM concept_members ORDER BY seq"):
            if r["path"] in touched_all:
                cmem[r["concept_id"]].append(r["path"])
        for cid, paths in sorted(cmem.items()):
            affected_concepts.append({"id": cid, "title": ctitles.get(cid, cid), "changed_files": sorted(set(paths))})

    affected_layers: list[dict[str, Any]] = []
    if "layers" in tables and "layer_members" in tables:
        ltitles = {r["id"]: (r["title"] or r["id"]) for r in kdb.execute("SELECT id, title FROM layers")}
        lmem: dict[str, list[str]] = defaultdict(list)
        for r in kdb.execute("SELECT layer_id, path FROM layer_members ORDER BY seq"):
            if r["path"] in touched_all:
                lmem[r["layer_id"]].append(r["path"])
        for lid, paths in sorted(lmem.items()):
            affected_layers.append({"id": lid, "title": ltitles.get(lid, lid), "changed_files": sorted(set(paths))})

    affected_reviews: list[dict[str, Any]] = []
    if "review_notes" in tables:
        for r in kdb.execute(
            "SELECT id, target, reviewer, status, body, line_anchor, updated_at "
            "FROM review_notes WHERE deleted = 0 ORDER BY updated_at DESC"
        ):
            p = extract_target_path(r["target"], r["line_anchor"])
            reason = None
            if p:
                if p in removed_paths:
                    reason = "file_removed"
                elif p in renamed_old or p in renamed_new:
                    reason = "file_renamed"
                elif p in modified_paths:
                    reason = "file_modified"
            if reason:
                affected_reviews.append(
                    {
                        "id": r["id"],
                        "target": r["target"],
                        "path": p,
                        "reviewer": r["reviewer"] or "local",
                        "status": r["status"] or "",
                        "body": (r["body"] or "")[:240],
                        "reason": reason,
                    }
                )

    return {
        "stale_files": sorted(stale_files),
        "stale_symbols": stale_symbols,
        "stale_regions": stale_regions,
        "orphaned_file_notes": sorted(orphaned_file_notes),
        "orphaned_symbol_notes": orphaned_symbol_notes,
        "affected_concepts": affected_concepts,
        "affected_layers": affected_layers,
        "affected_reviews": affected_reviews,
    }


# ---------------------------------------------------------------------------------------------
# Main diff computation


def compute_diff(
    from_db: str,
    to_db: str,
    *,
    from_commit: str | None = None,
    to_commit: str | None = None,
    from_label: str | None = None,
    to_label: str | None = None,
    kdb_path: str | None = None,
    old_kdb_path: str | None = None,
    repo: str | None = None,
    include_patches: bool = True,
    max_patch_lines: int = DEFAULT_MAX_PATCH_LINES,
    max_total_patch_bytes: int = DEFAULT_MAX_TOTAL_PATCH_BYTES,
) -> dict[str, Any]:
    """Compute a complete structural diff between two indexed snapshots."""
    db_from = _open_ro(from_db)
    db_to = db_from if os.path.abspath(from_db) == os.path.abspath(to_db) else _open_ro(to_db)
    kdb_conn = None
    old_kdb_conn = None
    try:
        snap_a = _read_snapshot(db_from, from_commit)
        snap_b = _read_snapshot(db_to, to_commit)

        # Open knowledge DB(s) for layer breaks and knowledge/review impact
        if kdb_path and os.path.isfile(kdb_path):
            if os.path.abspath(kdb_path) == os.path.abspath(to_db):
                kdb_conn = db_to
            elif os.path.abspath(kdb_path) == os.path.abspath(from_db):
                kdb_conn = db_from
            else:
                kdb_conn = _open_ro(kdb_path)
        elif "layers" in _table_names(db_to) or "file_notes" in _table_names(db_to):
            kdb_conn = db_to

        if old_kdb_path and os.path.isfile(old_kdb_path):
            if os.path.abspath(old_kdb_path) == os.path.abspath(from_db):
                cand_old = db_from
            elif kdb_conn is not None and os.path.abspath(old_kdb_path) == os.path.abspath(kdb_path or ""):
                cand_old = kdb_conn
            else:
                cand_old = _open_ro(old_kdb_path)
            if "layers" in _table_names(cand_old):
                old_kdb_conn = cand_old
            else:
                if cand_old not in (db_from, db_to, kdb_conn):
                    cand_old.close()
                old_kdb_conn = kdb_conn
        elif "layers" in _table_names(db_from):
            old_kdb_conn = db_from
        else:
            old_kdb_conn = kdb_conn

        warnings: list[str] = []
        idx_a = snap_a["commit"]["indexer"]
        idx_b = snap_b["commit"]["indexer"]
        if idx_a and idx_b and idx_a != idx_b:
            warnings.append(f"indexer mismatch: from={idx_a!r} vs to={idx_b!r}; symbol deltas may reflect indexer differences")

        files_a = snap_a["files"]
        files_b = snap_b["files"]
        paths_a = set(files_a)
        paths_b = set(files_b)
        only_old = paths_a - paths_b
        only_new = paths_b - paths_a
        common = paths_a & paths_b

        # Rename detection: git diff -M when clean git commits match, then deterministic sha256 fallback
        renamed_pairs: list[tuple[str, str]] = []
        if (
            repo
            and snap_a["commit"]["hash"]
            and snap_b["commit"]["hash"]
            and not snap_a["commit"]["dirty"]
            and not snap_b["commit"]["dirty"]
            and snap_a["commit"]["hash"] != snap_b["commit"]["hash"]
        ):
            renamed_pairs.extend(
                _detect_git_renames(repo, snap_a["commit"]["hash"], snap_b["commit"]["hash"], only_old, only_new)
            )
        rem_old_paths = only_old - {a for a, _ in renamed_pairs}
        rem_new_paths = only_new - {b for _, b in renamed_pairs}
        renamed_pairs.extend(_detect_sha_renames(files_a, files_b, rem_old_paths, rem_new_paths))
        renamed_pairs.sort()

        renamed_old_set = {a for a, _ in renamed_pairs}
        renamed_new_set = {b for _, b in renamed_pairs}
        removed_paths = sorted(only_old - renamed_old_set)
        added_paths = sorted(only_new - renamed_new_set)

        files_added = [
            {"path": p, "language": files_b[p]["language"], "lines": files_b[p]["lines"]}
            for p in added_paths
        ]
        files_removed = [
            {"path": p, "language": files_a[p]["language"], "lines": files_a[p]["lines"]}
            for p in removed_paths
        ]

        total_lines_added = sum(files_b[p]["lines"] for p in added_paths)
        total_lines_removed = sum(files_a[p]["lines"] for p in removed_paths)
        remaining_patch_budget = max_total_patch_bytes

        files_renamed: list[dict[str, Any]] = []
        for op, np in renamed_pairs:
            fa, fb = files_a[op], files_b[np]
            changed = fa["sha256"] != fb["sha256"]
            add_l = rem_l = 0
            patch = ""
            trunc = False
            skipped = None
            if changed:
                add_l, rem_l, patch, trunc, skipped, used = _diff_file_text(
                    op, np, fa["text"], fb["text"],
                    include_patch=include_patches,
                    max_patch_lines=max_patch_lines,
                    remaining_budget=remaining_patch_budget,
                )
                remaining_patch_budget = max(0, remaining_patch_budget - used)
                total_lines_added += add_l
                total_lines_removed += rem_l
            entry: dict[str, Any] = {
                "old_path": op,
                "path": np,
                "language": fb["language"],
                "lines": fb["lines"],
                "modified": changed,
                "added_lines": add_l,
                "removed_lines": rem_l,
            }
            if include_patches and changed:
                entry["patch"] = patch
                entry["patch_truncated"] = trunc
                if skipped:
                    entry["patch_skipped"] = skipped
            files_renamed.append(entry)

        files_modified: list[dict[str, Any]] = []
        modified_paths: set[str] = set()
        for p in sorted(common):
            fa, fb = files_a[p], files_b[p]
            if fa["sha256"] == fb["sha256"]:
                continue
            modified_paths.add(p)
            add_l, rem_l, patch, trunc, skipped, used = _diff_file_text(
                p, p, fa["text"], fb["text"],
                include_patch=include_patches,
                max_patch_lines=max_patch_lines,
                remaining_budget=remaining_patch_budget,
            )
            remaining_patch_budget = max(0, remaining_patch_budget - used)
            total_lines_added += add_l
            total_lines_removed += rem_l
            entry = {
                "path": p,
                "language": fb["language"],
                "old_lines": fa["lines"],
                "lines": fb["lines"],
                "added_lines": add_l,
                "removed_lines": rem_l,
            }
            if include_patches:
                entry["patch"] = patch
                entry["patch_truncated"] = trunc
                if skipped:
                    entry["patch_skipped"] = skipped
            files_modified.append(entry)

        # ---- Symbol diffing
        syms_a_by_file = snap_a["syms_by_file"]
        syms_b_by_file = snap_b["syms_by_file"]
        raw_removed_syms: list[dict[str, Any]] = []
        raw_added_syms: list[dict[str, Any]] = []
        syms_modified: list[dict[str, Any]] = []

        for p in removed_paths:
            raw_removed_syms.extend(syms_a_by_file.get(p, []))
        for p in added_paths:
            raw_added_syms.extend(syms_b_by_file.get(p, []))

        # Compare symbols inside modified files and renamed files
        file_pairs = [(p, p) for p in sorted(modified_paths)] + renamed_pairs
        for op, np in file_pairs:
            matched, rem_o, rem_n = _match_file_symbols(
                syms_a_by_file.get(op, []),
                syms_b_by_file.get(np, []),
            )
            raw_removed_syms.extend(rem_o)
            raw_added_syms.extend(rem_n)
            for osym, nsym in matched:
                sig_changed = (osym["signature"] or "") != (nsym["signature"] or "")
                code_changed = (osym["code_hash"] or "") != (nsym["code_hash"] or "")
                if sig_changed or code_changed:
                    syms_modified.append(
                        {
                            "name": nsym["name"],
                            "qualified_name": nsym["qualified_name"],
                            "kind": nsym["kind"],
                            "path": np,
                            "old_line": osym["start_line"],
                            "line": nsym["start_line"],
                            "signature_changed": sig_changed,
                            "code_changed": code_changed,
                            "old_signature": osym["signature"],
                            "signature": nsym["signature"],
                        }
                    )

        # Cross-file moved symbols: match unique (name, kind, code_hash) across unmatched removed/added
        # Require span >= 3 lines so trivial identical 1-liners (__init__, pass) don't false-match.
        rem_by_move: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
        add_by_move: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
        for s in raw_removed_syms:
            span = max(0, s["end_line"] - s["start_line"] + 1)
            if s["code_hash"] and span >= 3:
                rem_by_move[(s["name"], s["kind"], s["code_hash"])].append(s)
        for s in raw_added_syms:
            span = max(0, s["end_line"] - s["start_line"] + 1)
            if s["code_hash"] and span >= 3:
                add_by_move[(s["name"], s["kind"], s["code_hash"])].append(s)

        moved_old_ids: set[int] = set()
        moved_new_ids: set[int] = set()
        syms_moved: list[dict[str, Any]] = []
        for k in sorted(set(rem_by_move) & set(add_by_move)):
            if len(rem_by_move[k]) == 1 and len(add_by_move[k]) == 1:
                osym = rem_by_move[k][0]
                nsym = add_by_move[k][0]
                if osym["path"] != nsym["path"]:
                    moved_old_ids.add(osym["id"])
                    moved_new_ids.add(nsym["id"])
                    syms_moved.append(
                        {
                            "name": nsym["name"],
                            "old_qualified_name": osym["qualified_name"],
                            "qualified_name": nsym["qualified_name"],
                            "kind": nsym["kind"],
                            "old_path": osym["path"],
                            "path": nsym["path"],
                            "old_line": osym["start_line"],
                            "line": nsym["start_line"],
                            "signature_changed": (osym["signature"] or "") != (nsym["signature"] or ""),
                            "code_changed": False,
                        }
                    )

        syms_removed = sorted(
            [_sym_entry(s) for s in raw_removed_syms if s["id"] not in moved_old_ids],
            key=lambda x: (x["path"], x["line"], x["qualified_name"]),
        )
        syms_added = sorted(
            [_sym_entry(s) for s in raw_added_syms if s["id"] not in moved_new_ids],
            key=lambda x: (x["path"], x["line"], x["qualified_name"]),
        )
        syms_modified.sort(key=lambda x: (x["path"], x["line"], x["qualified_name"]))
        syms_moved.sort(key=lambda x: (x["path"], x["line"], x["qualified_name"]))

        # ---- File dependencies & layer breaks
        edges_a = snap_a["edges"]
        edges_b = snap_b["edges"]
        edges_added = [
            {"from": pa, "to": pb, "includes": v[0], "calls": v[1], "other": v[2]}
            for (pa, pb), v in sorted(edges_b.items())
            if (pa, pb) not in edges_a
        ]
        edges_removed = [
            {"from": pa, "to": pb, "includes": v[0], "calls": v[1], "other": v[2]}
            for (pa, pb), v in sorted(edges_a.items())
            if (pa, pb) not in edges_b
        ]

        old_layers, old_file_layer = _read_layers_from_db(old_kdb_conn) if old_kdb_conn else ({}, {})
        new_layers, new_file_layer = _read_layers_from_db(kdb_conn) if kdb_conn else ({}, {})
        breaks_a = _compute_layer_breaks(edges_a, old_layers, old_file_layer)
        breaks_b = _compute_layer_breaks(edges_b, new_layers, new_file_layer)
        layer_breaks_added = [v for k, v in sorted(breaks_b.items()) if k not in breaks_a]
        layer_breaks_removed = [v for k, v in sorted(breaks_a.items()) if k not in breaks_b]

        # ---- Knowledge & review impact
        knowledge = _compute_knowledge_impact(
            kdb_conn,
            files_b,
            set(added_paths),
            set(removed_paths),
            modified_paths,
            renamed_pairs,
            syms_modified,
        )

        # ---- Labels
        c_from = dict(snap_a["commit"])
        c_to = dict(snap_b["commit"])
        c_from["label"] = from_label or c_from["short"] or c_from["branch"] or f"commit#{c_from['id']}"
        c_to["label"] = to_label or c_to["short"] or c_to["branch"] or f"commit#{c_to['id']}"
        if c_from["dirty"] and "(dirty)" not in c_from["label"]:
            c_from["label"] += " (dirty)"
        if c_to["dirty"] and "(dirty)" not in c_to["label"]:
            c_to["label"] += " (dirty)"

        stale_total = (
            len(knowledge["stale_files"])
            + len(knowledge["stale_symbols"])
            + len(knowledge["stale_regions"])
        )
        orphaned_total = len(knowledge["orphaned_file_notes"]) + len(knowledge["orphaned_symbol_notes"])

        return {
            "version": 1,
            "computed_at": _now(),
            "from": c_from,
            "to": c_to,
            "warnings": warnings,
            "summary": {
                "files_added": len(files_added),
                "files_removed": len(files_removed),
                "files_modified": len(files_modified),
                "files_renamed": len(files_renamed),
                "lines_added": total_lines_added,
                "lines_removed": total_lines_removed,
                "symbols_added": len(syms_added),
                "symbols_removed": len(syms_removed),
                "symbols_modified": len(syms_modified),
                "symbols_moved": len(syms_moved),
                "edges_added": len(edges_added),
                "edges_removed": len(edges_removed),
                "layer_breaks_added": len(layer_breaks_added),
                "layer_breaks_removed": len(layer_breaks_removed),
                "stale_items": stale_total,
                "orphaned_notes": orphaned_total,
                "affected_reviews": len(knowledge["affected_reviews"]),
            },
            "files": {
                "added": files_added,
                "removed": files_removed,
                "renamed": files_renamed,
                "modified": files_modified,
            },
            "symbols": {
                "added": syms_added,
                "removed": syms_removed,
                "modified": syms_modified,
                "moved": syms_moved,
            },
            "dependencies": {
                "edges_added": edges_added,
                "edges_removed": edges_removed,
                "layer_breaks_added": layer_breaks_added,
                "layer_breaks_removed": layer_breaks_removed,
            },
            "knowledge": knowledge,
        }
    finally:
        closed: set[int] = set()
        for conn in (old_kdb_conn, kdb_conn, db_to, db_from):
            if conn is not None and id(conn) not in closed:
                closed.add(id(conn))
                conn.close()


# ---------------------------------------------------------------------------------------------
# Persistence into knowledge database


def write_diff_to_kdb(kdb_path: str, diff_payload: dict[str, Any]) -> None:
    """Persist `diff_payload` as the single 'latest' row in `commit_diffs` of `kdb_path`."""
    conn = sqlite3.connect(kdb_path)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS commit_diffs (
                id          TEXT PRIMARY KEY,
                from_hash   TEXT,
                to_hash     TEXT,
                from_label  TEXT,
                to_label    TEXT,
                computed_at TEXT NOT NULL,
                payload     TEXT NOT NULL
            )
            """
        )
        blob = json.dumps(diff_payload, ensure_ascii=False, separators=(",", ":"))
        cf = diff_payload.get("from") or {}
        ct = diff_payload.get("to") or {}
        conn.execute(
            "INSERT OR REPLACE INTO commit_diffs (id, from_hash, to_hash, from_label, to_label, computed_at, payload) "
            "VALUES ('latest', ?, ?, ?, ?, ?, ?)",
            (
                cf.get("hash") or "",
                ct.get("hash") or "",
                cf.get("label") or "",
                ct.get("label") or "",
                diff_payload.get("computed_at") or _now(),
                blob,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def kdb_commit_hash(kdb_path: str) -> str:
    """Return the commit hash stored in `kdb_path` (or '')."""
    conn = _open_ro(kdb_path)
    try:
        row = conn.execute("SELECT hash FROM commits ORDER BY id DESC LIMIT 1").fetchone()
        return (row["hash"] or "") if row else ""
    finally:
        conn.close()


# ---------------------------------------------------------------------------------------------
# High-level CLI resolver


def parse_rev_args(rev_a: str | None, rev_b: str | None) -> tuple[str | None, str | None, bool]:
    """Support `lantern diff A B`, `lantern diff A..B`, and `lantern diff A...B` (merge-base).
    Returns `(rev_a, rev_b, use_merge_base)`."""
    if rev_a and not rev_b:
        if "..." in rev_a:
            left, right = rev_a.split("...", 1)
            return (left or None), (right or None), True
        if ".." in rev_a:
            left, right = rev_a.split("..", 1)
            return (left or None), (right or None), False
    return rev_a, rev_b, False


def resolve_and_compute_diff(
    *,
    repo: str = ".",
    rev_a: str | None = None,
    rev_b: str | None = None,
    db_path: str | None = None,
    from_db: str | None = None,
    to_db: str | None = None,
    kdb_path: str | None = None,
    work: str | None = None,
    config_path: str | None = None,
    compdb: str | None = None,
    jobs: int | None = None,
    include_patches: bool = True,
    log=print,
) -> dict[str, Any]:
    """Resolve user-supplied revisions / DB paths and compute the structural diff."""
    from lantern.workspace import resolve_workspace

    rev_a, rev_b, use_merge_base = parse_rev_args(rev_a, rev_b)
    if rev_b and not rev_a and not (from_db and to_db):
        raise DiffError("missing base revision before '..' (e.g. pass 'HEAD~1..HEAD' instead of '..HEAD')")
    ws = resolve_workspace(repo, work=work)
    cache_dir = os.path.join(ws.work, "diff-cache")
    eff_kdb = kdb_path or (ws.kdb_path if os.path.isfile(ws.kdb_path) else None)
    eff_index = db_path or (ws.index_db if os.path.isfile(ws.index_db) else None) or eff_kdb

    # Case 1: explicit --from-db and --to-db
    if from_db or to_db:
        if not (from_db and to_db):
            raise DiffError("pass both --from-db and --to-db (or use --db / git revisions)")
        return compute_diff(
            from_db,
            to_db,
            from_commit=rev_a,
            to_commit=rev_b,
            kdb_path=eff_kdb,
            old_kdb_path=from_db,
            repo=ws.repo if _is_git_repo(ws.repo) else None,
            include_patches=include_patches,
        )

    # Case 2: single DB with >= 2 commits and no explicit git revisions
    if not rev_a and not rev_b:
        if eff_index and os.path.isfile(eff_index):
            conn = _open_ro(eff_index)
            try:
                rows = conn.execute("SELECT id, hash FROM commits ORDER BY id DESC LIMIT 2").fetchall()
            finally:
                conn.close()
            if len(rows) >= 2:
                return compute_diff(
                    eff_index,
                    eff_index,
                    from_commit=str(rows[1]["id"]),
                    to_commit=str(rows[0]["id"]),
                    kdb_path=eff_kdb,
                    repo=ws.repo if _is_git_repo(ws.repo) else None,
                    include_patches=include_patches,
                )
        # Fallback: compare HEAD~1 -> current index (or HEAD) in a git repo
        if _is_git_repo(ws.repo):
            rev_a = "HEAD~1"
        else:
            raise DiffError(
                "need two commits to diff: pass <revA> [revB] in a git repo, or --from-db <A.sqlite> --to-db <B.sqlite>"
            )

    # Case 3: git revisions (one or two)
    # Default rev_b to current indexed commit if available, else HEAD
    to_db_eff: str
    to_commit_eff: str | None = None
    to_label: str | None = None
    extra_warnings: list[str] = []

    if rev_b:
        sha_b = resolve_git_rev(ws.repo, rev_b)
        to_label = f"{rev_b} ({sha_b[:12]})" if not sha_b.startswith(rev_b) else sha_b[:12]
        if eff_index and _has_commit_in_db(eff_index, sha_b):
            to_db_eff = eff_index
            to_commit_eff = sha_b
        else:
            to_db_eff, to_commit_eff = index_git_revision_cached(
                ws.repo, rev_b, cache_dir, config_path=config_path, compdb=compdb, jobs=jobs, log=log
            )
    else:
        head = git_head_sha(ws.repo)
        if eff_index and os.path.isfile(eff_index):
            to_db_eff = eff_index
            to_commit_eff = None
            conn = _open_ro(eff_index)
            try:
                top_row = conn.execute("SELECT hash, dirty FROM commits ORDER BY id DESC LIMIT 1").fetchone()
            finally:
                conn.close()
            if top_row:
                idx_hash = top_row["hash"] or ""
                if head and idx_hash and idx_hash != head:
                    extra_warnings.append(
                        f"current index is at {idx_hash[:12]} while repo HEAD is {head[:12]} "
                        f"(run 'lantern update' or pass '{rev_a} HEAD')"
                    )
                to_label = f"HEAD ({idx_hash[:12]})" if head and idx_hash == head else (idx_hash[:12] or "current")
        elif head:
            to_db_eff, to_commit_eff = index_git_revision_cached(
                ws.repo, "HEAD", cache_dir, config_path=config_path, compdb=compdb, jobs=jobs, log=log
            )
            to_label = f"HEAD ({head[:12]})"
        else:
            raise DiffError("no indexed database found and repository has no HEAD commit")

    assert rev_a is not None
    if use_merge_base:
        mb_left = _validate_rev_token(rev_a)
        mb_target = _validate_rev_token(rev_b or "HEAD")
        sha_a = str(_git(ws.repo, "merge-base", mb_left, mb_target)).strip()
        from_label = f"merge-base({mb_left}, {mb_target}) ({sha_a[:12]})"
        rev_a_eff = sha_a
    else:
        sha_a = resolve_git_rev(ws.repo, rev_a)
        from_label = f"{rev_a} ({sha_a[:12]})" if not sha_a.startswith(rev_a) else sha_a[:12]
        rev_a_eff = rev_a
    if eff_index and _has_commit_in_db(eff_index, sha_a):
        from_db_eff = eff_index
        from_commit_eff: str | None = sha_a
    else:
        from_db_eff, from_commit_eff = index_git_revision_cached(
            ws.repo, rev_a_eff, cache_dir, config_path=config_path, compdb=compdb, jobs=jobs, log=log
        )

    res = compute_diff(
        from_db_eff,
        to_db_eff,
        from_commit=from_commit_eff,
        to_commit=to_commit_eff,
        from_label=from_label,
        to_label=to_label,
        kdb_path=eff_kdb,
        repo=ws.repo if _is_git_repo(ws.repo) else None,
        include_patches=include_patches,
    )
    if extra_warnings:
        res["warnings"] = extra_warnings + res.get("warnings", [])
    return res


# ---------------------------------------------------------------------------------------------
# Terminal formatting


def format_diff_text(diff: dict[str, Any], *, stat_only: bool = False, max_items: int = 40) -> str:
    """Format a diff payload into a clean, readable terminal summary."""
    cf = diff.get("from") or {}
    ct = diff.get("to") or {}
    s = diff.get("summary") or {}
    files = diff.get("files") or {}
    syms = diff.get("symbols") or {}
    deps = diff.get("dependencies") or {}
    kn = diff.get("knowledge") or {}

    lines = [
        f"Diff: {cf.get('label') or cf.get('short') or '(from)'} -> {ct.get('label') or ct.get('short') or '(to)'}",
    ]
    for w in diff.get("warnings") or []:
        lines.append(f"warning: {w}")

    lines.append(
        f"Files: +{s.get('files_added', 0)} added, ~{s.get('files_modified', 0)} modified, "
        f"-{s.get('files_removed', 0)} removed, R{s.get('files_renamed', 0)} renamed "
        f"(+{s.get('lines_added', 0)} / -{s.get('lines_removed', 0)} lines)"
    )
    lines.append(
        f"Symbols: +{s.get('symbols_added', 0)} added, ~{s.get('symbols_modified', 0)} modified, "
        f"-{s.get('symbols_removed', 0)} removed, >{s.get('symbols_moved', 0)} moved"
    )
    lines.append(
        f"Dependencies: +{s.get('edges_added', 0)} / -{s.get('edges_removed', 0)} file edges; "
        f"Layer breaks: +{s.get('layer_breaks_added', 0)} / -{s.get('layer_breaks_removed', 0)}"
    )
    if s.get("stale_items") or s.get("orphaned_notes") or s.get("affected_reviews"):
        lines.append(
            f"Knowledge: {s.get('stale_items', 0)} stale, {s.get('orphaned_notes', 0)} orphaned, "
            f"{s.get('affected_reviews', 0)} affected reviews"
        )

    if stat_only:
        return "\n".join(lines)

    # Files section
    file_rows: list[str] = []
    for f in files.get("added") or []:
        file_rows.append(f"  + {f['path']} (+{f['lines']})")
    for f in files.get("modified") or []:
        file_rows.append(f"  ~ {f['path']} (+{f['added_lines']} / -{f['removed_lines']})")
    for f in files.get("renamed") or []:
        delta = f" (+{f['added_lines']} / -{f['removed_lines']})" if f.get("modified") else ""
        file_rows.append(f"  R {f['old_path']} -> {f['path']}{delta}")
    for f in files.get("removed") or []:
        file_rows.append(f"  - {f['path']} (-{f['lines']})")
    if file_rows:
        lines.append("")
        lines.append("Changed files:")
        lines.extend(file_rows[:max_items])
        if len(file_rows) > max_items:
            lines.append(f"  ... and {len(file_rows) - max_items} more files")

    # Symbols section
    sym_rows: list[str] = []
    for x in syms.get("added") or []:
        sym_rows.append(f"  + [{x['kind']}] {x['qualified_name']} ({x['path']}:{x['line']})")
    for x in syms.get("modified") or []:
        why = []
        if x.get("signature_changed"):
            why.append("sig")
        if x.get("code_changed"):
            why.append("code")
        tag = ",".join(why) or "changed"
        sym_rows.append(f"  ~ [{x['kind']}] {x['qualified_name']} ({x['path']}:{x['line']}) [{tag}]")
    for x in syms.get("moved") or []:
        sym_rows.append(f"  > [{x['kind']}] {x['qualified_name']} ({x['old_path']} -> {x['path']}:{x['line']})")
    for x in syms.get("removed") or []:
        sym_rows.append(f"  - [{x['kind']}] {x['qualified_name']} ({x['path']}:{x['line']})")
    if sym_rows:
        lines.append("")
        lines.append("Changed symbols:")
        lines.extend(sym_rows[:max_items])
        if len(sym_rows) > max_items:
            lines.append(f"  ... and {len(sym_rows) - max_items} more symbols")

    # Layer breaks
    if deps.get("layer_breaks_added") or deps.get("layer_breaks_removed"):
        lines.append("")
        lines.append("Layer break changes:")
        for b in deps.get("layer_breaks_added") or []:
            lines.append(f"  + {b['from']} ({b['lfrom']}) -> {b['to']} ({b['lto']})")
        for b in deps.get("layer_breaks_removed") or []:
            lines.append(f"  - {b['from']} ({b['lfrom']}) -> {b['to']} ({b['lto']})")

    # Knowledge & Reviews
    if kn.get("affected_reviews"):
        lines.append("")
        lines.append("Affected review notes:")
        for r in (kn.get("affected_reviews") or [])[:max_items]:
            st = f"[{r['status']}] " if r.get("status") else ""
            lines.append(f"  ! {st}{r['target']} ({r['reason']}): {r['body'][:100]}")

    return "\n".join(lines)


def _md_cell(text: Any) -> str:
    """Escape text safely for a Markdown table cell."""
    raw = "" if text is None else str(text)
    return raw.replace("\r", " ").replace("\n", " ").replace("|", "\\|").strip()


def _md_code(text: Any, *, in_table: bool = True) -> str:
    """Wrap text in an inline Markdown code span safe against backticks (and pipes in tables)."""
    raw = "" if text is None else str(text)
    s = _md_cell(raw) if in_table else raw.replace("\r", " ").replace("\n", " ").strip()
    if not s:
        return "` `"
    # Use a backtick fence longer than any backtick run inside s
    runs = re.findall(r"`+", s)
    fence = "`" * (max((len(r) for r in runs), default=0) + 1)
    pad = " " if s.startswith("`") or s.endswith("`") else ""
    return f"{fence}{pad}{s}{pad}{fence}"


def format_diff_markdown(
    diff: dict[str, Any],
    *,
    stat_only: bool = False,
    max_items: int = 30,
    title: str = "Lantern Architecture Diff",
) -> str:
    """Format a diff payload as a GitHub/GitLab-ready Markdown PR summary."""
    cf = diff.get("from") or {}
    ct = diff.get("to") or {}
    s = diff.get("summary") or {}
    files = diff.get("files") or {}
    syms = diff.get("symbols") or {}
    deps = diff.get("dependencies") or {}
    kn = diff.get("knowledge") or {}

    from_lbl = cf.get("label") or cf.get("short") or "(from)"
    to_lbl = ct.get("label") or ct.get("short") or "(to)"

    out = [
        f"## {title}",
        "",
        f"**Range:** {_md_code(from_lbl, in_table=False)} -> {_md_code(to_lbl, in_table=False)}",
        "",
    ]

    for w in diff.get("warnings") or []:
        out.append(f"> **Warning:** {_md_cell(w)}")
    if diff.get("warnings"):
        out.append("")

    # Compact summary table
    out += [
        "| Metric | Change |",
        "| --- | --- |",
        (
            f"| Files | +{s.get('files_added', 0)} added, ~{s.get('files_modified', 0)} modified, "
            f"-{s.get('files_removed', 0)} removed, R{s.get('files_renamed', 0)} renamed |"
        ),
        f"| Lines | +{s.get('lines_added', 0)} / -{s.get('lines_removed', 0)} |",
        (
            f"| Symbols | +{s.get('symbols_added', 0)} added, ~{s.get('symbols_modified', 0)} modified, "
            f"-{s.get('symbols_removed', 0)} removed, >{s.get('symbols_moved', 0)} moved |"
        ),
        f"| File edges | +{s.get('edges_added', 0)} / -{s.get('edges_removed', 0)} |",
        f"| Layer breaks | +{s.get('layer_breaks_added', 0)} added / -{s.get('layer_breaks_removed', 0)} resolved |",
    ]
    if s.get("stale_items") or s.get("orphaned_notes") or s.get("affected_reviews"):
        out.append(
            f"| Knowledge & reviews | {s.get('stale_items', 0)} stale, "
            f"{s.get('orphaned_notes', 0)} orphaned, {s.get('affected_reviews', 0)} affected reviews |"
        )
    out.append("")

    # Prominent layer break section (always shown even under --stat if any changed!)
    breaks_add = deps.get("layer_breaks_added") or []
    breaks_rem = deps.get("layer_breaks_removed") or []
    if breaks_add:
        out += [
            f"### New Layer Breaks ({len(breaks_add)})",
            "",
            "| From | Source Layer | To | Target Layer | Refs |",
            "| --- | --- | --- | --- | --- |",
        ]
        for b in breaks_add[:max_items]:
            refs = f"{b.get('includes', 0)} inc, {b.get('calls', 0)} calls, {b.get('other', 0)} other"
            out.append(
                f"| {_md_code(b.get('from'))} | {_md_cell(b.get('lfrom'))} | "
                f"{_md_code(b.get('to'))} | {_md_cell(b.get('lto'))} | {refs} |"
            )
        if len(breaks_add) > max_items:
            out.append(f"\n*... and {len(breaks_add) - max_items} more new layer breaks.*")
        out.append("")

    if breaks_rem:
        out += [
            f"### Resolved Layer Breaks ({len(breaks_rem)})",
            "",
            "| From | Source Layer | To | Target Layer |",
            "| --- | --- | --- | --- |",
        ]
        for b in breaks_rem[:max_items]:
            out.append(
                f"| {_md_code(b.get('from'))} | {_md_cell(b.get('lfrom'))} | "
                f"{_md_code(b.get('to'))} | {_md_cell(b.get('lto'))} |"
            )
        if len(breaks_rem) > max_items:
            out.append(f"\n*... and {len(breaks_rem) - max_items} more resolved layer breaks.*")
        out.append("")

    if stat_only:
        return "\n".join(out).rstrip() + "\n"

    # Signature changes (high-signal API diff)
    sig_changes = [x for x in (syms.get("modified") or []) if x.get("signature_changed")]
    if sig_changes:
        out += [
            f"### Signature Changes ({len(sig_changes)})",
            "",
            "| Symbol | Kind | File | Old Signature | New Signature |",
            "| --- | --- | --- | --- | --- |",
        ]
        for x in sig_changes[:max_items]:
            out.append(
                f"| {_md_code(x.get('qualified_name') or x.get('name'))} | {_md_cell(x.get('kind'))} | "
                f"{_md_code(x.get('path'))} | {_md_code(x.get('old_signature') or '-')} | "
                f"{_md_code(x.get('signature') or '-')} |"
            )
        if len(sig_changes) > max_items:
            out.append(f"\n*... and {len(sig_changes) - max_items} more signature changes.*")
        out.append("")

    # Collapsible changed files
    file_rows: list[tuple[str, str, str]] = []
    for f in files.get("added") or []:
        file_rows.append(("Added", _md_code(f["path"]), f"+{f.get('lines', 0)}"))
    for f in files.get("modified") or []:
        file_rows.append(("Modified", _md_code(f["path"]), f"+{f.get('added_lines', 0)} / -{f.get('removed_lines', 0)}"))
    for f in files.get("renamed") or []:
        delta = f"+{f.get('added_lines', 0)} / -{f.get('removed_lines', 0)}" if f.get("modified") else "unchanged"
        file_rows.append(("Renamed", f"{_md_code(f['old_path'])} -> {_md_code(f['path'])}", delta))
    for f in files.get("removed") or []:
        file_rows.append(("Removed", _md_code(f["path"]), f"-{f.get('lines', 0)}"))
    if file_rows:
        out += [
            f"<details><summary>Changed files ({len(file_rows)})</summary>",
            "",
            "| Status | Path | Lines |",
            "| --- | --- | --- |",
        ]
        for status, path_md, delta in file_rows[:max_items]:
            out.append(f"| {status} | {path_md} | {delta} |")
        if len(file_rows) > max_items:
            out.append(f"\n*... and {len(file_rows) - max_items} more files.*")
        out += ["", "</details>", ""]

    # Collapsible changed symbols
    sym_rows: list[tuple[str, str, str, str]] = []
    for x in syms.get("added") or []:
        sym_rows.append(("Added", _md_cell(x.get("kind")), _md_code(x.get("qualified_name")), _md_code(f"{x['path']}:{x.get('line', 0)}")))
    for x in syms.get("modified") or []:
        why = []
        if x.get("signature_changed"):
            why.append("sig")
        if x.get("code_changed"):
            why.append("code")
        sym_rows.append((f"Modified ({','.join(why) or 'changed'})", _md_cell(x.get("kind")), _md_code(x.get("qualified_name")), _md_code(f"{x['path']}:{x.get('line', 0)}")))
    for x in syms.get("moved") or []:
        sym_rows.append(("Moved", _md_cell(x.get("kind")), _md_code(x.get("qualified_name")), f"{_md_code(x['old_path'])} -> {_md_code(x['path'])}"))
    for x in syms.get("removed") or []:
        sym_rows.append(("Removed", _md_cell(x.get("kind")), _md_code(x.get("qualified_name")), _md_code(f"{x['path']}:{x.get('line', 0)}")))
    if sym_rows:
        out += [
            f"<details><summary>Changed symbols ({len(sym_rows)})</summary>",
            "",
            "| Status | Kind | Symbol | Location |",
            "| --- | --- | --- | --- |",
        ]
        for status, kind, qname, loc in sym_rows[:max_items]:
            out.append(f"| {status} | {kind} | {qname} | {loc} |")
        if len(sym_rows) > max_items:
            out.append(f"\n*... and {len(sym_rows) - max_items} more symbols.*")
        out += ["", "</details>", ""]

    # Knowledge & Review impact
    aff_concepts = kn.get("affected_concepts") or []
    aff_layers = kn.get("affected_layers") or []
    aff_reviews = kn.get("affected_reviews") or []
    if aff_concepts or aff_layers or aff_reviews:
        out.append("### Architecture & Review Impact")
        out.append("")
        if aff_concepts:
            c_list = ", ".join(f"**{_md_cell(c.get('title') or c.get('id'))}** ({len(c.get('changed_files') or [])})" for c in aff_concepts[:12])
            out.append(f"- **Affected concepts:** {c_list}")
        if aff_layers:
            l_list = ", ".join(f"**{_md_cell(layer.get('title') or layer.get('id'))}** ({len(layer.get('changed_files') or [])})" for layer in aff_layers[:12])
            out.append(f"- **Affected layers:** {l_list}")
        if aff_reviews:
            out.append(f"- **Affected review notes ({len(aff_reviews)}):**")
            for r in aff_reviews[:10]:
                st = f"[{_md_cell(r.get('status'))}] " if r.get("status") else ""
                body = _md_cell((r.get("body") or "")[:120])
                out.append(f"  - {st}{_md_code(r.get('target'), in_table=False)} ({_md_cell(r.get('reason'))})" + (f": {body}" if body else ""))
        out.append("")

    return "\n".join(out).rstrip() + "\n"
