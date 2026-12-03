"""compile_commands.json reading and argument clean-up for libclang."""

import json
import os
import shlex
import subprocess
from functools import lru_cache

# Flags (with their value) that make no sense when parsing for an index.
_DROP_WITH_VALUE = {"-o", "-MF", "-MT", "-MQ", "-Xlinker", "--serialize-diagnostics"}
_DROP = {"-c", "-MD", "-MMD", "-MP", "-M", "-MM", "-Werror", "-pipe"}


def load(path):
    with open(path) as f:
        entries = json.load(f)
    seen = {}
    for e in entries:
        src = os.path.normpath(os.path.join(e["directory"], e["file"]))
        if src in seen:
            continue  # one parse per source file is enough for an index
        args = e.get("arguments") or shlex.split(e["command"])
        seen[src] = {"directory": e["directory"], "file": src, "arguments": args}
    return list(seen.values())


@lru_cache(maxsize=None)
def wrapper_flags(compiler):
    """Compile flags an MPI compiler wrapper adds (Open MPI --showme:compile, MPICH -show)."""
    base = os.path.basename(compiler)
    if not base.startswith("mpi"):
        return ()
    for probe in (["--showme:compile"], ["-show"]):
        try:
            out = subprocess.run([compiler] + probe, capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if out.returncode == 0 and out.stdout.strip():
            toks = shlex.split(out.stdout)
            if probe == ["-show"]:
                toks = toks[1:]
            return tuple(t for t in toks if t.startswith(("-I", "-D", "-isystem", "-pthread", "-std")))
    return ()


def clean_args(entry, extra=()):
    """Arguments for clang_parseTranslationUnit: no compiler, no source, no output flags."""
    args = list(entry["arguments"])
    compiler, rest = args[0], args[1:]
    out = []
    skip = False
    for a in rest:
        if skip:
            skip = False
            continue
        if a in _DROP_WITH_VALUE:
            skip = True
            continue
        if a in _DROP or a.startswith("-Werror"):
            continue
        if os.path.normpath(os.path.join(entry["directory"], a)) == entry["file"]:
            continue
        out.append(a)
    return list(wrapper_flags(compiler)) + out + list(extra)
