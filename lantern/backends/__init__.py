"""Indexer backends. Each one turns a repository plus config into lantern.model.IndexData.

Interface (duck typed):
    name: str
    available(cfg) -> (bool, reason)
    run(repo, cfg, files, log) -> IndexData
'files' is the list of relative paths Lantern will store; backends must drop everything else.
"""

from lantern.backends import libclang_backend, scip_backend

BACKENDS = {"scip-clang": scip_backend, "libclang": libclang_backend}


def choose(cfg, log):
    order = ["scip-clang", "libclang"] if cfg.indexer == "auto" else [cfg.indexer]
    reasons = []
    for name in order:
        ok, why = BACKENDS[name].available(cfg)
        if ok:
            return BACKENDS[name]
        reasons.append(f"{name}: {why}")
        log(f"indexer {name} not available: {why}")
    raise SystemExit("no indexer available:\n  " + "\n  ".join(reasons))
