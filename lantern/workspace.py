"""Workspace layout (.lantern/), shared build/update pipeline, level estimator, doctor, and config helpers."""

from __future__ import annotations

import json
import os
import shutil
import sys
import webbrowser
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from lantern import __version__
from lantern.config import detect_repo_languages, load_config, resolve_config
from lantern.llm_config import (
    PROVIDERS,
    ResolvedLLM,
    load_user_config,
    no_llm_hint,
    probe_all_llms,
    resolve_llm,
    user_config_path,
)

CACHEDIR_TAG_CONTENT = (
    "Signature: 8a477f597d28d172789f06886806bc55\n"
    "# Created by Lantern. Contains regenerable index, cache, and built viewer files.\n"
)


@dataclass
class Workspace:
    repo: str
    work: str
    index_db: str
    pkg_dir: str
    knowledge_dir: str
    llm_cache_dir: str
    math_cache_dir: str
    kdb_path: str
    site_dir: str
    single_file_html: str


def ensure_work_dir(work: str) -> None:
    os.makedirs(work, exist_ok=True)
    tag = os.path.join(work, "CACHEDIR.TAG")
    if not os.path.exists(tag):
        try:
            with open(tag, "w", encoding="utf-8") as f:
                f.write(CACHEDIR_TAG_CONTENT)
        except OSError:
            pass


def resolve_workspace(
    repo: str = ".",
    *,
    work: str | None = None,
    knowledge: str | None = None,
    out_dir: str | None = None,
    out_file: str | None = None,
) -> Workspace:
    """Resolve canonical paths inside <repo>/.lantern/ (or explicit --work / LANTERN_WORK)."""
    repo_abs = os.path.abspath(repo or ".")
    env_work = (os.environ.get("LANTERN_WORK") or "").strip()
    work_abs = os.path.abspath(work or env_work or os.path.join(repo_abs, ".lantern"))
    docs_kdir = os.path.join(repo_abs, "docs", "lantern")
    if knowledge:
        kdir = os.path.abspath(knowledge)
    elif os.path.isdir(docs_kdir):
        kdir = docs_kdir
    else:
        kdir = os.path.join(work_abs, "knowledge")
    site_dir = os.path.abspath(out_dir) if out_dir else os.path.join(work_abs, "site")
    single_html = os.path.abspath(out_file) if out_file else os.path.join(work_abs, "lantern.html")
    return Workspace(
        repo=repo_abs,
        work=work_abs,
        index_db=os.path.join(work_abs, "index.sqlite"),
        pkg_dir=os.path.join(work_abs, "pkg"),
        knowledge_dir=kdir,
        llm_cache_dir=os.path.join(work_abs, "llm-cache"),
        math_cache_dir=os.path.join(work_abs, "math-cache"),
        kdb_path=os.path.join(work_abs, "lantern.sqlite"),
        site_dir=site_dir,
        single_file_html=single_html,
    )


def find_built_viewer(ws: Workspace) -> str | None:
    """Return the most recently built viewer (site/index.html or lantern.html), or None."""
    cands = [os.path.join(ws.site_dir, "index.html"), ws.single_file_html]
    existing = [p for p in cands if os.path.isfile(p)]
    if not existing:
        return None
    return max(existing, key=lambda p: os.path.getmtime(p))


def _fmt_toks(n: int) -> str:
    if n <= 0:
        return "0"
    if n >= 1_000_000:
        return f"~{n / 1_000_000:.1f}M"
    if n >= 1000:
        return f"~{round(n / 1000)}k"
    return f"~{n}"


_LEVEL_SHORT = {
    0: ("Structure only", "Instant, deterministic map only"),
    1: ("Architecture map", "Concepts, layers, flows, glossary"),
    2: ("+ File summaries", "Recommended: architecture + every file explained"),
    3: ("+ Symbol docs", "Adds public functions and types"),
    4: ("+ Line regions", "Adds fine-grained code walkthrough notes"),
}


def format_level_table(plans: dict[int, dict[str, Any]], project_name: str, llm: ResolvedLLM) -> str:
    n_files = plans[0].get("indexed_files", 0)
    lines = [
        f"LLM: {llm.display()} (via {llm.source})",
        "",
        f"Explanation depth for {project_name} ({n_files} indexed files):",
    ]
    for lv in range(5):
        p = plans[lv]
        name, desc = _LEVEL_SHORT[lv]
        calls = p["queries_to_run"]
        cached = p["cached_queries"]
        toks = _fmt_toks(p["estimated_input_tokens"])
        c_note = f" ({cached} cached)" if cached else ""
        lines.append(f"  [{lv}] {name:<18s} {calls:>4d} calls  {toks:>6s} tok  {desc}{c_note}")
    return "\n".join(lines)


def format_stage_breakdown(plans: dict[int, dict[str, Any]], level: int | None = None) -> str:
    targets = [level] if level is not None else [1, 2, 3, 4]
    out = []
    for lv in targets:
        p = plans[lv]
        out.append(f"Level {lv} ({p['queries_to_run']} calls to run, {_fmt_toks(p['estimated_input_tokens'])} input tok):")
        for st in p["stages"]:
            out.append(
                f"  - {st['stage']:<28s} {st['to_run']:>3d}/{st['queries']:<3d} calls  "
                f"{_fmt_toks(st['input_tokens']):>6s} tok  [{st['tier']}]"
            )
    return "\n".join(out)


def prompt_for_level(
    plans: dict[int, dict[str, Any]],
    project_name: str,
    llm: ResolvedLLM,
    default_level: int | None = None,
) -> int | None:
    """Interactively prompt user for level 0..4 with live call/token counts. Returns None on cancel."""
    has_llm = llm.provider_id != "none"
    dflt = default_level if default_level is not None else (2 if has_llm else 0)
    print("\n" + format_level_table(plans, project_name, llm), flush=True)
    if not has_llm:
        print("\nNote: no LLM detected, so levels 1-4 require setting up an LLM first.", flush=True)
        print(no_llm_hint(), flush=True)
    while True:
        try:
            ans = input(f"\nChoose level [0-4] (default {dflt}, 'e' for breakdown, 'q' to quit): ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print(flush=True)
            return None
        if ans == "":
            return dflt
        if ans in ("q", "quit", "exit"):
            return None
        if ans in ("e", "est", "estimate", "details"):
            print("\n" + format_stage_breakdown(plans), flush=True)
            continue
        if ans in ("0", "1", "2", "3", "4"):
            lv = int(ans)
            if lv > 0 and not has_llm:
                print("\nLevel > 0 requires an LLM. Pass --llm <provider> or choose 0.\n" + no_llm_hint(), flush=True)
                continue
            return lv
        print("Enter 0, 1, 2, 3, 4, 'e' for breakdown, or 'q' to cancel.", flush=True)


def run_pipeline(
    repo: str,
    *,
    work: str | None = None,
    knowledge: str | None = None,
    out_file: str | None = None,
    out_dir: str | None = None,
    single_file: bool = False,
    level: int | None = None,
    only: str | None = None,
    update: bool = False,
    estimate_only: bool = False,
    json_output: bool = False,
    yes: bool = False,
    cli_llm: str | None = None,
    cli_backend: str | None = None,
    cli_llm_fast: str | None = None,
    model_high: str | None = None,
    model_fast: str | None = None,
    backend_cmd: str | None = None,
    base_url: str | None = None,
    api_key_env: str | None = None,
    workers: int | None = None,
    skip_documented: bool = False,
    plain: bool = False,
    no_fill: bool = False,
    embed_db: bool = False,
    snapshot: bool = False,
    snapshot_worktree: bool = False,
    snapshot_git: bool = False,
    no_exports: bool = False,
    snapshot_max_mb: float = 50,
    keep_root: bool = False,
    math_dir: str | None = None,
    compdb: str | None = None,
    config_path: str | None = None,
    jobs: int | None = None,
    dot: str | None = None,
    reviews_path: str | None = None,
    diff_from: str | None = None,
    log=None,
) -> tuple[int, Workspace]:
    """Shared end-to-end pipeline for `lantern build`, `lantern update`, and `lantern run`."""
    from lantern.build import build, build_dir
    from lantern.export import ExportError
    from lantern.fill import run as fill_run
    from lantern.generate.driver import plan_all_levels, run_generation
    from lantern.generate.llm import LLMError
    from lantern.index import run_index
    from lantern.kdb import build_db
    from lantern.prepare import prepare

    if log is None:
        log = (lambda m: print(m, file=sys.stderr, flush=True)) if (estimate_only and json_output) else (lambda m: print(m, flush=True))
    if not os.path.isdir(repo):
        raise SystemExit(f"no such directory: {repo}")
    if snapshot and snapshot_worktree:
        raise SystemExit("cannot pass both --snapshot and --snapshot-worktree")

    ws = resolve_workspace(repo, work=work, knowledge=knowledge, out_dir=out_dir, out_file=out_file)
    ensure_work_dir(ws.work)
    cfg = load_config(ws.repo, config_path=config_path, compdb=compdb)
    user_cfg = load_user_config()
    u_llm = user_cfg.get("llm") if isinstance(user_cfg.get("llm"), dict) else {}
    u_build = user_cfg.get("build") if isinstance(user_cfg.get("build"), dict) else {}
    r_build = cfg.build if isinstance(cfg.build, dict) else {}

    eff_workers = workers if workers is not None else int(cfg.llm.get("workers") or u_llm.get("workers") or 4)
    eff_timeout = int(cfg.llm.get("timeout") or u_llm.get("timeout") or 240)
    cfg_single = r_build["single_file"] if "single_file" in r_build else u_build.get("single_file", False)
    eff_single = bool(single_file or out_file or (not out_dir and cfg_single))

    # Resolve LLM early (without probing network if strictly level 0 + not estimating)
    need_llm_probe = estimate_only or level is None or level > 0 or plain
    try:
        llm = resolve_llm(
            cli_llm=cli_llm,
            cli_backend=cli_backend,
            cli_llm_fast=cli_llm_fast,
            model_high=model_high,
            model_fast=model_fast,
            base_url=base_url,
            api_key_env=api_key_env,
            cmd=backend_cmd,
            repo_cfg=cfg,
            check_network=need_llm_probe,
        )
    except ValueError as e:
        raise SystemExit(f"lantern: {e}") from e

    if plain and llm.provider_id == "none":
        raise SystemExit("lantern: --plain requires an LLM backend.\n" + no_llm_hint())
    if level is not None and level > 0 and llm.provider_id == "none" and not estimate_only:
        raise SystemExit(f"lantern: --level {level} requires an LLM backend.\n" + no_llm_hint())

    # Validate --diff revision upfront so invalid revs or shallow clones fail fast before indexing
    if diff_from:
        from lantern.diff import DiffError, resolve_git_rev

        try:
            resolve_git_rev(ws.repo, diff_from)
        except DiffError as e:
            raise SystemExit(f"lantern: --diff {diff_from}: {e}") from e

    # Step 1: index
    overrides = {}
    if jobs is not None:
        overrides["jobs"] = jobs
    log(f"==> [1/6] index ({', '.join(cfg.languages)})")
    run_index(ws.repo, compdb=compdb, db_path=ws.index_db, config_path=config_path, log=log, overrides=overrides)

    # Step 2: prepare (stage pkg.next with --since on update; swap ONLY after execution is confirmed!)
    log("==> [2/6] prepare")
    prev_manifest = os.path.join(ws.pkg_dir, "MANIFEST.json")
    staged_next_pkg = None
    if update and os.path.isfile(prev_manifest):
        staged_next_pkg = ws.pkg_dir + ".next"
        if os.path.exists(staged_next_pkg):
            shutil.rmtree(staged_next_pkg)
        prepare(ws.repo, staged_next_pkg, config_path=config_path, since=ws.pkg_dir, index=ws.index_db,
                log=log, compdb=compdb)
        active_pkg = staged_next_pkg
    else:
        prepare(ws.repo, ws.pkg_dir, config_path=config_path, index=ws.index_db, log=log, compdb=compdb)
        active_pkg = ws.pkg_dir

    def _cleanup_staged():
        if staged_next_pkg and os.path.exists(staged_next_pkg):
            shutil.rmtree(staged_next_pkg, ignore_errors=True)

    # Interactive level choice or --estimate / --plan
    if estimate_only or level is None:
        plans = plan_all_levels(
            active_pkg, ws.knowledge_dir, ws.repo, only=only, skip_documented=skip_documented,
            cache_dir=ws.llm_cache_dir, backend_name=llm.backend_name,
            model_high=llm.model_high, model_fast=llm.model_fast, cfg=cfg, update=update,
        )
        if estimate_only:
            _cleanup_staged()
            if json_output:
                print(json.dumps({"project": cfg.name, "llm": llm.display(), "levels": plans}, indent=2))
            else:
                print(format_level_table(plans, cfg.name, llm))
                print("\n" + format_stage_breakdown(plans, level=level))
            return 0, ws

        cfg_dflt_level = r_build.get("default_level")
        if cfg_dflt_level is None:
            cfg_dflt_level = u_build.get("default_level")
        if cli_llm == "none" or cli_backend == "none":
            level = 0
        elif yes:
            level = int(cfg_dflt_level) if cfg_dflt_level is not None else (2 if llm.provider_id != "none" else 0)
        elif sys.stdin.isatty() and sys.stdout.isatty():
            chosen = prompt_for_level(
                plans, cfg.name, llm,
                default_level=int(cfg_dflt_level) if cfg_dflt_level is not None else None,
            )
            if chosen is None:
                _cleanup_staged()
                log("cancelled.")
                return 0, ws
            level = chosen
        else:
            level = int(cfg_dflt_level) if cfg_dflt_level is not None else 0
            log(f"note: non-interactive mode with no --level given; using level {level} (pass --level 0..4 to change)")

    if level > 0 and llm.provider_id == "none":
        _cleanup_staged()
        raise SystemExit(f"lantern: level {level} requires an LLM backend.\n" + no_llm_hint())

    # Now that execution is confirmed, atomically swap staged pkg.next -> ws.pkg_dir
    if staged_next_pkg and os.path.isdir(staged_next_pkg):
        old_pkg = ws.pkg_dir + ".old"
        if os.path.exists(old_pkg):
            shutil.rmtree(old_pkg)
        os.replace(ws.pkg_dir, old_pkg)
        os.replace(staged_next_pkg, ws.pkg_dir)
        shutil.rmtree(old_pkg, ignore_errors=True)

    if level > 0:
        log(f"llm: using {llm.display()} (from {llm.source})")

    # Step 3: generate
    log(f"==> [3/6] generate (level {level}{', --update' if update else ''})")
    gen_ov = {"llm_timeout": eff_timeout}
    if llm.api_key_env:
        gen_ov["summarizer_api_key_env"] = llm.api_key_env
    try:
        run_generation(
            ws.pkg_dir, ws.knowledge_dir, ws.repo, level=level, only=only,
            backend_name="none" if level == 0 else llm.backend_name,
            model_high=llm.model_high, model_fast=llm.model_fast,
            cmd=llm.cmd, base_url=llm.base_url, api_key_env=llm.api_key_env,
            cache_dir=ws.llm_cache_dir, skip_documented=skip_documented,
            workers=eff_workers, config=config_path, update=update, log=log,
            settings_overrides=gen_ov,
        )
    except (LLMError, ValueError) as e:
        raise SystemExit(f"lantern: {e}") from e

    # Step 4: fill-regions
    if not no_fill:
        log("==> [4/6] fill-regions")
        fill_run(ws.knowledge_dir, ws.index_db, ws.repo, write=True, log=log, config=config_path)

    # Step 4b: optional plain-English rewrite
    if plain:
        from lantern.generate.plain import run_plain

        log("==> [4b/6] plain-english pass")
        try:
            run_plain(
                ws.knowledge_dir,
                backend_name=llm.backend_name,
                model=llm.model_fast or llm.model_high,
                cmd=llm.cmd,
                base_url=llm.base_url,
                api_key_env=llm.api_key_env,
                cache_dir=ws.llm_cache_dir,
                workers=eff_workers,
                timeout=eff_timeout,
                config=config_path,
                log=log,
            )
        except (LLMError, ValueError) as e:
            raise SystemExit(f"lantern: {e}") from e

    # Step 5: build-db (automatically preserve existing review_notes across rebuilds,
    #         and compute commit diff against prior kdb on update or against --diff <rev>)
    diff_from_db = None
    diff_from_commit = None
    diff_from_label = None
    diff_to_label = None
    diff_skip_empty = False
    if diff_from:
        from lantern.diff import (
            DiffError,
            _has_commit_in_db,
            index_git_revision_cached,
            resolve_git_rev,
        )

        try:
            sha_a = resolve_git_rev(ws.repo, diff_from)
            diff_from_label = f"{diff_from} ({sha_a[:12]})" if not sha_a.startswith(diff_from) else sha_a[:12]
            if _has_commit_in_db(ws.index_db, sha_a):
                diff_from_db = ws.index_db
                diff_from_commit = sha_a
            else:
                diff_from_db, diff_from_commit = index_git_revision_cached(
                    ws.repo,
                    diff_from,
                    os.path.join(ws.work, "diff-cache"),
                    config_path=config_path,
                    compdb=compdb,
                    jobs=jobs,
                    log=log,
                )
        except DiffError as e:
            raise SystemExit(f"lantern: --diff {diff_from}: {e}") from e
    elif update and os.path.isfile(ws.kdb_path):
        diff_from_db = ws.kdb_path
        diff_from_label = "previous build"
        diff_skip_empty = True

    eff_reviews = reviews_path or (ws.kdb_path if os.path.isfile(ws.kdb_path) else None)
    log("==> [5/6] build-db" + (" (preserving review notes)" if eff_reviews else ""))
    build_db(
        ws.index_db,
        ws.knowledge_dir,
        ws.kdb_path,
        math_dir=math_dir,
        log=log,
        config=config_path,
        reviews_path=eff_reviews,
        diff_from_db=diff_from_db,
        diff_from_commit=diff_from_commit,
        diff_from_label=diff_from_label,
        diff_to_label=diff_to_label,
        diff_repo=ws.repo,
        diff_skip_empty=diff_skip_empty,
    )

    # Step 6: build viewer
    log("==> [6/6] build")
    kinds = [k for k, on in (
        ("files", snapshot or snapshot_worktree),
        ("history", snapshot_git),
        ("database", embed_db),
    ) if on]
    try:
        if eff_single:
            build(ws.kdb_path, ws.single_file_html, cache_dir=ws.math_cache_dir, dot=dot, log=log,
                  exports=kinds, repo=ws.repo, max_mb=snapshot_max_mb, worktree=snapshot_worktree,
                  keep_root=keep_root)
            viewer_target = ws.single_file_html
        else:
            dir_exports = () if no_exports else (kinds if kinds else None)
            build_dir(ws.kdb_path, ws.site_dir, cache_dir=ws.math_cache_dir, dot=dot, log=log,
                      exports=dir_exports, repo=ws.repo, max_mb=snapshot_max_mb,
                      worktree=snapshot_worktree, keep_root=keep_root)
            viewer_target = os.path.join(ws.site_dir, "index.html")
    except ExportError as e:
        raise SystemExit(f"lantern: {e}") from e

    log(f"\nViewer ready: {viewer_target}")
    if level == 0:
        if llm.provider_id != "none":
            log(f"Tip: run 'lantern build --level 2' to add AI architecture and file explanations (detected: {llm.display()}).")
        log("Open with: lantern open")
    else:
        log("Open with: lantern open   (or 'lantern assist' for the live AI assistant)")
    return 0, ws


def open_viewer(
    target: str = ".",
    *,
    work: str | None = None,
    use_assist: bool = False,
    llm_spec: str | None = None,
    port: int = 8766,
    no_open: bool = False,
) -> int:
    """Open an existing Lantern viewer (file, site dir, or repo workspace)."""
    abs_target = os.path.abspath(target or ".")
    if os.path.isfile(abs_target) and abs_target.endswith(".html"):
        if use_assist:
            raise SystemExit("lantern open --assist requires a repository workspace (or use 'lantern assist --db <db> --serve <html_file>')")
        uri = Path(abs_target).resolve().as_uri()
        print(f"Opening {uri}", flush=True)
        if not no_open:
            webbrowser.open(uri)
        return 0
    if os.path.isfile(os.path.join(abs_target, "index.html")) and os.path.isdir(os.path.join(abs_target, "data")):
        if use_assist:
            parent_db = os.path.join(os.path.dirname(abs_target), "lantern.sqlite")
            if os.path.isfile(parent_db):
                ws_inferred = resolve_workspace(os.path.dirname(os.path.dirname(abs_target)), work=os.path.dirname(abs_target))
                return launch_assist_for_workspace(ws_inferred, llm_spec=llm_spec, port=port, open_browser=not no_open)
            raise SystemExit("lantern open --assist requires a repository workspace (or use 'lantern assist --db <db> --serve <dir>')")
        idx = os.path.join(abs_target, "index.html")
        uri = Path(idx).resolve().as_uri()
        print(f"Opening {uri}", flush=True)
        if not no_open:
            webbrowser.open(uri)
        return 0

    ws = resolve_workspace(abs_target, work=work)
    built = find_built_viewer(ws)
    if not built:
        if sys.stdin.isatty() and sys.stdout.isatty():
            try:
                ans = input(f"No Lantern build found in {ws.work}. Build a quick Level 0 map now? [Y/n]: ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                return 0
            if ans in ("", "y", "yes"):
                rc, ws = run_pipeline(ws.repo, work=ws.work, level=0)
                if rc != 0:
                    return rc
                built = find_built_viewer(ws)
            else:
                return 0
        else:
            raise SystemExit(f"No built viewer found in {ws.work}. Run 'lantern build {target}' first.")

    if use_assist:
        return launch_assist_for_workspace(ws, llm_spec=llm_spec, port=port, open_browser=not no_open)

    uri = Path(built).resolve().as_uri()
    print(f"Opening {uri}", flush=True)
    if not no_open:
        webbrowser.open(uri)
    return 0


def build_assist_harness_from_llm(llm: ResolvedLLM, cwd: str | None = None, model_override: str | None = None):
    """Map a ResolvedLLM onto an assist BaseHarness (or None to let select_harness auto-probe)."""
    from lantern.assist.harnesses import select_harness

    m = model_override or llm.model_high or llm.model_fast
    if llm.provider_id == "none":
        return None
    if llm.assist_harness == "claude":
        return select_harness(harness_kind="claude", model=m, cwd=cwd)
    if llm.assist_harness == "opencode":
        from lantern.assist.harnesses import probe_local_harnesses

        probed = {p["id"]: p for p in probe_local_harnesses()}
        if "opencode-serve" in probed and probed["opencode-serve"].get("healthy"):
            return select_harness(harness_kind="opencode", model=m, cwd=cwd)
        exe = shutil.which("opencode")
        if exe:
            return select_harness(harness_kind="acp", agent_cmd=[exe, "acp"], model=m, cwd=cwd)
        return select_harness(harness_kind="opencode", model=m, cwd=cwd)
    if llm.assist_harness == "acp" and llm.assist_acp_cmd:
        return select_harness(harness_kind="acp", agent_cmd=llm.assist_acp_cmd, model=m, cwd=cwd)
    if llm.assist_harness == "openai-compat":
        return select_harness(
            harness_kind="openai-compat",
            model=m,
            cwd=cwd,
            base_url=llm.base_url,
            api_key_env=llm.api_key_env,
            label=llm.label,
        )
    return None


def launch_assist_for_workspace(
    ws: Workspace,
    *,
    llm_spec: str | None = None,
    harness_kind: str = "auto",
    agent_cmd: str | None = None,
    model: str | None = None,
    host: str = "127.0.0.1",
    port: int = 8766,
    open_browser: bool = True,
) -> int:
    from lantern.assist.server import run_assist_server

    if not os.path.isfile(ws.kdb_path):
        raise SystemExit(f"No knowledge database found at {ws.kdb_path}. Run 'lantern build {ws.repo}' first.")
    serve_path = ws.site_dir if os.path.isfile(os.path.join(ws.site_dir, "index.html")) else (
        ws.single_file_html if os.path.isfile(ws.single_file_html) else None
    )
    kdir = ws.knowledge_dir if os.path.isdir(ws.knowledge_dir) else None
    cfg = resolve_config(repo=ws.repo, knowledge=kdir)

    custom_harness = None
    if not agent_cmd and harness_kind == "auto":
        try:
            llm = resolve_llm(cli_llm=llm_spec, model_high=model, repo_cfg=cfg)
        except ValueError as e:
            raise SystemExit(f"lantern assist: {e}") from e
        custom_harness = build_assist_harness_from_llm(llm, cwd=ws.repo, model_override=model)
        if llm_spec and custom_harness is None and llm.provider_id != "none":
            print(
                f"note: {llm.label} does not have a native live-assist harness; falling back to local harness auto-probe",
                flush=True,
            )

    run_assist_server(
        db_path=ws.kdb_path,
        serve_path=serve_path,
        knowledge_dir=kdir,
        repo=ws.repo,
        harness_kind=harness_kind,
        agent_cmd=agent_cmd,
        model=model,
        host=host,
        port=port,
        open_browser=open_browser,
        log=lambda m: print(m, flush=True),
        harness=custom_harness,
    )
    return 0


def run_doctor(repo: str = ".", *, check_network: bool = True, as_json: bool = False) -> int:
    """Inspect tools, repo language detection, config files, and available LLM backends."""
    repo_abs = os.path.abspath(repo or ".")
    dot = shutil.which("dot") or ("/opt/homebrew/bin/dot" if os.path.isfile("/opt/homebrew/bin/dot") else None)
    latex = shutil.which("latex") or ("/Library/TeX/texbin/latex" if os.path.isfile("/Library/TeX/texbin/latex") else None)
    dvisvgm = shutil.which("dvisvgm") or ("/Library/TeX/texbin/dvisvgm" if os.path.isfile("/Library/TeX/texbin/dvisvgm") else None)
    scip_clang = shutil.which("scip-clang")
    langs, compdb = detect_repo_languages(repo_abs) if os.path.isdir(repo_abs) else ([], "")
    cfg = load_config(repo_abs) if os.path.isdir(repo_abs) else None
    probed = probe_all_llms(check_network=check_network)
    eff_llm = resolve_llm(repo_cfg=cfg, check_network=check_network)
    u_path = user_config_path()

    report = {
        "lantern_version": __version__,
        "python": sys.version.split()[0],
        "tools": {
            "graphviz_dot": dot or "",
            "latex": latex or "",
            "dvisvgm": dvisvgm or "",
            "scip_clang": scip_clang or "",
        },
        "configs": {
            "global": u_path if os.path.isfile(u_path) else "",
            "global_path": u_path,
            "repo": cfg.source if (cfg and cfg.source) else "",
        },
        "repo": {
            "path": repo_abs,
            "languages": cfg.languages if cfg else langs,
            "compdb": (cfg.compdb if cfg else compdb) or "",
        },
        "effective_llm": {
            "provider": eff_llm.provider_id,
            "display": eff_llm.display(),
            "source": eff_llm.source,
        },
        "llms": probed,
    }
    if as_json:
        print(json.dumps(report, indent=2))
        return 0

    print(f"Lantern {__version__}  (Python {report['python']})")
    print("\nTools:")
    print(f"  Graphviz dot : {dot or 'not found (diagrams will fall back to lists; install graphviz)'}")
    print(f"  LaTeX        : {latex or 'not found (optional, for [IM] math equations)'}")
    print(f"  dvisvgm      : {dvisvgm or 'not found (optional, for [IM] math equations)'}")
    print(f"  scip-clang   : {scip_clang or 'not found (C/C++ uses libclang + compile_commands.json)'}")
    print("  Built-in     : Python, Rust, TypeScript/JavaScript, Go, Java, Swift, TOML/JSON/YAML (zero external deps)")

    print("\nConfiguration:")
    print(f"  Global config: {u_path} ({'found' if os.path.isfile(u_path) else 'not created yet'})")
    print(f"  Repo config  : {(cfg.source if cfg and cfg.source else 'none (using auto-detected defaults)')}")
    if os.path.isdir(repo_abs):
        print(f"  Repo languages: {', '.join(cfg.languages if cfg else langs)}")
        if cfg and cfg.compdb:
            print(f"  compile_commands: {cfg.compdb}")

    print(f"\nEffective LLM: {eff_llm.display()} (from {eff_llm.source})")
    print("\nAvailable LLM backends:")
    for item in probed:
        mark = "OK  " if item["available"] else " -- "
        print(f"  [{mark}] {item['id']:<12s} {item['label']:<28s} {item['detail']}")
    if not any(x["available"] for x in probed):
        print("\n" + no_llm_hint())
    return 0


def starter_repo_toml(repo: str) -> str:
    langs, compdb = detect_repo_languages(repo)
    name = os.path.basename(os.path.abspath(repo))
    lang_list = ", ".join(f'"{x}"' for x in langs)
    compdb_line = f'compdb = "{compdb}"\n' if compdb else '# compdb = "build/compile_commands.json"\n'
    return (
        f"[project]\n"
        f'name = "{name}"\n\n'
        f"[index]\n"
        f"languages = [{lang_list}]\n"
        f"{compdb_line}\n"
        f"[llm]\n"
        f'# default = "claude:sonnet"       # or "openrouter", "ollama:qwen2.5-coder:14b", "openai:gpt-4.1"\n'
        f'# fast = "claude:haiku"           # optional cheaper/faster model for bulk passes\n'
        f"# workers = 4\n\n"
        f"[build]\n"
        f"# default_level = 2               # 0..4 (used when --level is omitted)\n"
        f"# single_file = false             # true to output a single HTML file instead of .lantern/site/\n"
    )


def starter_global_toml() -> str:
    known = ", ".join(p.id for p in PROVIDERS if p.category != "cmd")
    return (
        "# User-global Lantern defaults (overridden by repo lantern.toml, LANTERN_LLM, and CLI flags)\n\n"
        "[llm]\n"
        f"# Providers: {known}\n"
        '# default = "auto"\n'
        '# fast = ""\n'
        "# workers = 4\n"
        "# timeout = 240\n\n"
        "[build]\n"
        "# default_level = 2\n"
        "# single_file = false\n"
    )
