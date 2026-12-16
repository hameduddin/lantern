"""The plugin hook: project-specific facts without touching Lantern itself.

A plugin is a Python module named in lantern.toml:

    [plugin]
    module = "tools/lantern_plugin.py"   # a file (relative to the repo) or a dotted module name
    any_option = "passed to the plugin as ctx.options"

It may define any of these (all optional):

    NAME = "myproject"                    # recorded as facts.source

    def module_of(path: str) -> str | None
        Module for a relative file path; None falls back to lantern.toml grouping.

    def facts(ctx: Context) -> Iterable[dict]
        Called after the index is loaded. Each dict has 'kind' (str) and 'value' (str, or anything
        JSON serialisable) and optionally 'symbol' (qualified name or symbol key), 'file' (relative
        path) and 'line'. Example: {'kind': 'cli_flag', 'value': '--timeout', 'symbol': 'app::Args::parse'}.
"""

import importlib
import importlib.util
import json
import os
import sys


class Context:
    def __init__(self, repo, config, db, commit_id):
        self.repo = repo
        self.config = config
        self.db = db
        self.commit_id = commit_id
        self.options = dict(config.plugin_options)

    def files(self):
        return self.db.execute("SELECT id, path, language, text FROM files WHERE commit_id=?",
                               (self.commit_id,)).fetchall()

    def symbols(self, kind=None):
        q = "SELECT * FROM symbols WHERE commit_id=?"
        args = [self.commit_id]
        if kind:
            q += " AND kind=?"
            args.append(kind)
        return self.db.execute(q, args).fetchall()

    def symbol(self, name_or_key):
        return self.db.execute(
            "SELECT * FROM symbols WHERE commit_id=? AND (qualified_name=? OR key=?) "
            "ORDER BY is_defined DESC LIMIT 1", (self.commit_id, name_or_key, name_or_key)).fetchone()


def load(spec, repo, config_dir=None):
    """The project's plugin module; importing it writes no bytecode (__pycache__) into the project."""
    if not spec:
        return None
    before = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        return _load(spec, repo, config_dir)
    finally:
        sys.dont_write_bytecode = before


def _load(spec, repo, config_dir=None):
    if spec.endswith(".py") or "/" in spec:
        for base in (repo, config_dir or repo):
            path = spec if os.path.isabs(spec) else os.path.join(base, spec)
            if os.path.exists(path):
                s = importlib.util.spec_from_file_location("lantern_plugin", path)
                mod = importlib.util.module_from_spec(s)
                s.loader.exec_module(mod)
                return mod
        raise SystemExit(f"plugin file not found: {spec}")
    return importlib.import_module(spec)


def run_facts(plugin, ctx, log):
    fn = getattr(plugin, "facts", None) if plugin else None
    if fn is None:
        return 0
    source = getattr(plugin, "NAME", plugin.__name__)
    files = {r["path"]: r["id"] for r in ctx.files()}
    rows = []
    for f in fn(ctx) or []:
        sym_id = None
        if f.get("symbol"):
            s = ctx.symbol(f["symbol"])
            if s is None:
                log(f"plugin {source}: unknown symbol {f['symbol']!r}, fact kept without symbol")
            else:
                sym_id = s["id"]
        val = f.get("value")
        if not isinstance(val, str):
            val = json.dumps(val)
        rows.append((ctx.commit_id, sym_id, files.get(f.get("file")), f.get("line"), f["kind"], val, source))
    ctx.db.executemany("INSERT INTO facts (commit_id, symbol_id, file_id, line, kind, value, source) "
                       "VALUES (?,?,?,?,?,?,?)", rows)
    return len(rows)
