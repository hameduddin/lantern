"""Project configuration: lantern.toml.

Looked up in this order: --config on the command line, <repo>/lantern.toml,
<repo>/docs/lantern/lantern.toml, built-in defaults.
Command-line options (--compdb) override the file. See README.md for the format.
"""

import json
import os
import tomllib
from dataclasses import dataclass, field

from lantern.globs import match_any

LANGUAGE_EXTENSIONS = {
    "cpp": [".cpp", ".cc", ".cxx", ".c++", ".hpp", ".hh", ".hxx", ".h", ".ipp", ".tpp", ".inl", ".cu", ".cuh"],
    "c": [".c"],
    "python": [".py"],
    "typescript": [".ts", ".tsx", ".mts", ".cts"],
    "javascript": [".js", ".jsx", ".mjs", ".cjs"],
    "rust": [".rs"],
}
CXX = ("cpp", "c")
TS_JS = ("typescript", "javascript")

DEFAULT_EXCLUDE = [
    "third_party/**", "thirdparty/**", "external/**", "extern/**", "vendor/**",
    "node_modules/**", "dist/**", ".next/**",
    "build/**", "build-*/**", "build_*/**", "cmake-build-*/**", ".git/**",
]


@dataclass
class Module:
    name: str
    paths: list  # globs


@dataclass
class Config:
    name: str = ""
    languages: list = field(default_factory=lambda: ["cpp"])
    indexer: str = "auto"  # auto, scip-clang, libclang
    compdb: str = ""  # path to compile_commands.json (relative to the repo or absolute)
    extra_args: list = field(default_factory=list)  # appended to every compile command
    scip_clang: str = "scip-clang"  # executable used when indexer is scip-clang or auto
    llvm_prefix: str = "/opt/homebrew/opt/llvm"  # where libclang and its python bindings live
    jobs: int = 0  # parallel parse workers, 0 = cpu count
    language_paths: dict = field(default_factory=dict)  # language -> globs that limit which files of it are indexed
    include: list = field(default_factory=list)  # extra file globs to store (no symbols)
    exclude: list = field(default_factory=lambda: list(DEFAULT_EXCLUDE))
    modules: list = field(default_factory=list)  # list of Module, first match wins
    module_depth: int = 2  # fallback: module = first N directories of the path
    plugin: str = ""  # python module path or file implementing the hook
    plugin_options: dict = field(default_factory=dict)
    # [conventions]: names Lantern cannot know in general; each extends the built-in defaults
    libraries: dict = field(default_factory=dict)  # display name -> regex on an <include> path
    check_calls: list = field(default_factory=list)  # regex alternatives for error-check calls (boilerplate)
    log_calls: list = field(default_factory=list)  # regex alternatives for logging calls (boilerplate)
    comments: dict = field(default_factory=dict)  # comment types added or overridden (lantern/comments.py)
    comment_labels: dict = field(default_factory=dict)  # comment labels added: label -> meaning
    # [math]: the LaTeX conventions of the project's math notes
    math: dict = field(default_factory=dict)  # file_macro, map_macro, code_macro, code_tag, skip_files, prefer_paths
    # [prepare]: settings of lantern prepare (defaults in lantern/prepare/util.py DEFAULTS)
    prepare: dict = field(default_factory=dict)
    # [generate]: settings of lantern generate (defaults in lantern/generate/settings.py GENERATE_DEFAULTS)
    generate: dict = field(default_factory=dict)
    source: str = ""  # file the config came from

    def extensions(self):
        exts = []
        for lang in self.languages:
            exts += LANGUAGE_EXTENSIONS.get(lang, [])
        return exts

    def language_of(self, path):
        ext = os.path.splitext(path)[1].lower()
        for lang, exts in LANGUAGE_EXTENSIONS.items():
            if ext in exts:
                return lang
        return {".py": "python", ".cmake": "cmake", ".toml": "toml", ".md": "markdown",
                ".sh": "shell", ".txt": "text"}.get(ext, "text")

    def excluded(self, rel):
        return match_any(rel, self.exclude)

    def wanted(self, rel):
        if self.excluded(rel):
            return False
        if "rust" in self.languages and (rel == "Cargo.toml" or rel.endswith("/Cargo.toml")):
            return True
        if os.path.splitext(rel)[1].lower() in self.extensions():
            limit = self.language_paths.get(self.language_of(rel))
            if limit is None or match_any(rel, limit):
                return True
        return bool(self.include) and match_any(rel, self.include)

    def module_of(self, rel):
        for m in self.modules:
            if match_any(rel, m.paths):
                return m.name
        parts = rel.split("/")[:-1]
        if not parts:
            return "(root)"
        return "/".join(parts[: self.module_depth])

    def to_json(self):
        d = dict(self.__dict__)
        d["modules"] = [m.__dict__ for m in self.modules]
        return json.dumps(d, indent=1, sort_keys=True)


def config_near(path):
    """The configuration for a knowledge directory or a repository: <path>/lantern.toml, else
    <path>/docs/lantern/lantern.toml, else the defaults."""
    for p in (os.path.join(path, "lantern.toml"), os.path.join(path, "docs", "lantern", "lantern.toml")):
        if os.path.exists(p):
            return load_config(path, p)
    return Config()


def resolve_config(config=None, repo=None, knowledge=None):
    """The one lookup every command uses: --config when given, else the repository's lantern.toml
    (<repo>/lantern.toml, <repo>/docs/lantern/lantern.toml), else the knowledge directory's, else the
    defaults."""
    if config:
        if not os.path.exists(config):
            raise SystemExit(f"config file not found: {config}")
        return load_config(repo or os.path.dirname(os.path.abspath(config)), config)
    for d in (repo, knowledge):
        if d and os.path.isdir(d):
            for p in (os.path.join(d, "lantern.toml"), os.path.join(d, "docs", "lantern", "lantern.toml")):
                if os.path.exists(p):
                    return load_config(repo or d, p)
    return Config()


def load_config(repo, config_path=None, compdb=None):
    cfg = Config(name=os.path.basename(os.path.abspath(repo)))
    path = config_path or next((p for p in (os.path.join(repo, "lantern.toml"),
                                            os.path.join(repo, "docs", "lantern", "lantern.toml"))
                                if os.path.exists(p)), os.path.join(repo, "lantern.toml"))
    if os.path.exists(path):
        with open(path, "rb") as f:
            data = tomllib.load(f)
        cfg.source = os.path.abspath(path)
        apply(cfg, data)
    elif config_path:
        raise SystemExit(f"config file not found: {config_path}")
    if compdb:
        cfg.compdb = compdb
    return cfg


def apply(cfg, data):
    known = {"project", "index", "paths", "modules", "plugin", "conventions", "math", "prepare", "generate"}
    unknown = set(data) - known
    if unknown:
        raise SystemExit(f"lantern.toml: unknown sections {sorted(unknown)}")
    p = data.get("project", {})
    cfg.name = p.get("name", cfg.name)
    i = data.get("index", {})
    for key in ("languages", "indexer", "compdb", "extra_args", "scip_clang", "llvm_prefix", "jobs"):
        if key in i:
            setattr(cfg, key, i[key])
    for lang in LANGUAGE_EXTENSIONS:  # [index.python] paths = [...]: index only these files of the language
        if isinstance(i.get(lang), dict) and "paths" in i[lang]:
            cfg.language_paths[lang] = list(i[lang]["paths"])
    unknown = set(cfg.languages) - set(LANGUAGE_EXTENSIONS)
    if unknown:
        raise SystemExit(f"lantern.toml: unknown languages {sorted(unknown)}; known: {sorted(LANGUAGE_EXTENSIONS)}")
    paths = data.get("paths", {})
    if "exclude" in paths:
        cfg.exclude = list(paths["exclude"]) + (DEFAULT_EXCLUDE if paths.get("keep_default_exclude", True) else [])
    cfg.include = list(paths.get("include", []))
    mods = data.get("modules", [])
    if isinstance(mods, dict):  # [modules] depth = 2 style
        cfg.module_depth = mods.get("depth", cfg.module_depth)
        mods = mods.get("group", [])
    cfg.modules = [Module(m["name"], list(m["paths"])) for m in mods]
    conv = data.get("conventions", {})
    cfg.libraries = dict(conv.get("libraries", {}))
    cfg.check_calls = list(conv.get("check_calls", []))
    cfg.log_calls = list(conv.get("log_calls", []))
    cfg.comments = {k: dict(v) for k, v in (conv.get("comments") or {}).items()}
    cfg.comment_labels = dict(conv.get("comment_labels") or {})
    cfg.math = dict(data.get("math", {}))
    cfg.prepare = dict(data.get("prepare", {}))
    cfg.generate = dict(data.get("generate", {}))
    plug = data.get("plugin", {})
    cfg.plugin = plug.get("module", "")
    cfg.plugin_options = {k: v for k, v in plug.items() if k != "module"}
    if cfg.indexer not in ("auto", "scip-clang", "libclang"):
        raise SystemExit(f"lantern.toml: index.indexer must be auto, scip-clang or libclang, not {cfg.indexer!r}")
