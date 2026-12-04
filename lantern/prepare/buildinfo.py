"""build/: targets and their sources, tests and their targets, generated files and their templates, from a
CMake build tree (File API reply and CTestTestfile.cmake files) and the compile commands. Read only: the
build tree is never configured or changed here."""

import glob
import json
import os
import shlex
import re

from lantern.prepare.util import write_json


def find_build_dir(repo, cfg, s):
    if s["build_dir"]:
        p = s["build_dir"] if os.path.isabs(s["build_dir"]) else os.path.join(repo, s["build_dir"])
        return os.path.realpath(p)
    if cfg.compdb:
        p = cfg.compdb if os.path.isabs(cfg.compdb) else os.path.join(repo, cfg.compdb)
        if os.path.exists(p):
            return os.path.dirname(os.path.realpath(p))
    return None


def _rel(repo, path):
    real = os.path.realpath(path)
    if real.startswith(repo + os.sep):
        return os.path.relpath(real, repo).replace(os.sep, "/")
    return None


def file_api(repo, bdir):
    reply = os.path.join(bdir, ".cmake", "api", "v1", "reply")
    idx = sorted(glob.glob(os.path.join(reply, "index-*.json")))
    if not idx:
        return None
    with open(idx[-1]) as f:
        index = json.load(f)
    objs = {}
    for o in index.get("objects", []):
        objs[o["kind"]] = o
    out = {"cmake": index.get("cmake", {}).get("version", {}).get("string"), "targets": [], "inputs": []}
    cm = objs.get("codemodel")
    if cm:
        with open(os.path.join(reply, cm["jsonFile"])) as f:
            model = json.load(f)
        src_root = model["paths"]["source"]
        conf = model["configurations"][0] if model.get("configurations") else {"targets": []}
        ids = {}
        raw = []
        for t in conf.get("targets", []):
            with open(os.path.join(reply, t["jsonFile"])) as f:
                tj = json.load(f)
            ids[tj["id"]] = tj["name"]
            raw.append(tj)
        for tj in raw:
            srcs, gen = [], []
            for sdesc in tj.get("sources", []):
                p = sdesc["path"]
                ap = p if os.path.isabs(p) else os.path.join(src_root, p)
                rel = _rel(repo, ap)
                if sdesc.get("isGenerated") or rel is None:
                    gen.append(os.path.relpath(ap, bdir).replace(os.sep, "/") if ap.startswith(bdir) else ap)
                else:
                    srcs.append(rel)
            tdir = _rel(repo, os.path.join(src_root, tj.get("paths", {}).get("source", ".")))
            out["targets"].append({
                "name": tj["name"], "type": tj.get("type"), "dir": tdir or ".",
                "sources": sorted(set(srcs)), "generated_sources": sorted(set(gen)),
                "depends": sorted({ids.get(dd["id"], dd["id"]) for dd in tj.get("dependencies", [])}),
                "artifacts": sorted(os.path.basename(a["path"]) for a in tj.get("artifacts", []))})
        out["targets"].sort(key=lambda t: t["name"])
    cf = objs.get("cmakeFiles")
    if cf:
        with open(os.path.join(reply, cf["jsonFile"])) as f:
            files = json.load(f)
        for i in files.get("inputs", []):
            if i.get("isExternal") or i.get("isCMake"):
                continue
            out["inputs"].append({"path": i["path"], "generated": bool(i.get("isGenerated"))})
        out["inputs"].sort(key=lambda i: i["path"])
    return out


def _cmake_args(s):
    """Arguments of one CMake command call: bracket arguments [=[...]=], quoted and plain ones."""
    out, i = [], 0
    while i < len(s):
        c = s[i]
        if c.isspace():
            i += 1
            continue
        m = re.match(r"\[(=*)\[", s[i:])
        if m:
            end = s.find("]" + m.group(1) + "]", i + m.end())
            if end < 0:  # unterminated: the argument runs to the end
                end = len(s)
            out.append(s[i + m.end():end])
            i = end + len(m.group(1)) + 2
        elif c == '"':
            j = i + 1
            while j < len(s) and s[j] != '"':
                j += 2 if s[j] == "\\" else 1
            out.append(s[i + 1:j].replace('\\"', '"'))
            i = j + 1
        else:
            j = i
            while j < len(s) and not s[j].isspace():
                j += 1
            out.append(s[i:j])
            i = j
    return out


def ctest(bdir, repo):
    """Tests from CTestTestfile.cmake files: name, command, labels, working directory."""
    tests, todo, seen = {}, [bdir], set()
    while todo:
        d = todo.pop()
        p = os.path.join(d, "CTestTestfile.cmake")
        if p in seen or not os.path.exists(p):
            continue
        seen.add(p)
        with open(p) as f:
            text = f.read()
        for m in re.finditer(r"(?m)^\s*(add_test|set_tests_properties|subdirs)\s*\((.*)\)\s*$", text):
            args = _cmake_args(m.group(2))
            if m.group(1) == "subdirs":
                todo += [os.path.join(d, a) for a in args]
            elif m.group(1) == "add_test" and args:
                tests.setdefault(args[0], {"name": args[0]})["command"] = [os.path.basename(args[1])] + args[2:] \
                    if len(args) > 1 else []
                tests[args[0]]["dir"] = _rel(repo, d) or os.path.relpath(d, bdir).replace(os.sep, "/")
            elif m.group(1) == "set_tests_properties" and args:
                props = args[args.index("PROPERTIES") + 1:] if "PROPERTIES" in args else []
                e = tests.setdefault(args[0], {"name": args[0]})
                for k in range(0, len(props) - 1, 2):
                    if props[k] == "LABELS":
                        e["labels"] = sorted(x for x in props[k + 1].split(";") if x)
                    elif props[k] == "WORKING_DIRECTORY":
                        e["working_directory"] = _rel(repo, props[k + 1]) or props[k + 1]
    return sorted(tests.values(), key=lambda t: t["name"])


def build(repo, out_dir, cfg, s, ix, tracked, log):
    d = os.path.join(out_dir, "build")
    bdir = find_build_dir(repo, cfg, s)
    info = {"build_dir": bdir, "status": {}}
    if not bdir or not os.path.isdir(bdir):
        info["status"]["build_tree"] = "none found: set [prepare] build_dir or [index] compdb"
        write_json(os.path.join(d, "build.json"), info)
        log("build: no build tree")
        return {"status": info["status"], "targets_of": {}, "ctest": []}
    api = file_api(repo, bdir)
    if api is None:
        q = os.path.join(bdir, ".cmake", "api", "v1", "query")
        cmd = (f"mkdir -p {shlex.quote(q)} && touch {shlex.quote(os.path.join(q, 'codemodel-v2'))} && "
               f"cmake -S {shlex.quote(os.path.abspath(repo))} -B {shlex.quote(bdir)}")
        info["status"]["file_api"] = ("no CMake File API reply in the build tree: targets unknown. Lantern never "
                                      "writes into the build tree; to get a reply run: " + cmd + " and prepare again")
        info["file_api_command"] = cmd
        log("build: no CMake File API reply; run: " + cmd)
        info["targets"] = []
    else:
        info["status"]["file_api"] = "read"
        info["cmake"] = api["cmake"]
        info["targets"] = api["targets"]
        for t in info["targets"]:  # targets of excluded folders (vendored code) are kept, marked
            t["excluded"] = t["dir"] != "." and cfg.excluded(t["dir"] + "/CMakeLists.txt")
        info["cmake_inputs"] = api["inputs"]
    tests = ctest(bdir, repo)
    info["status"]["ctest"] = f"{len(tests)} tests" if tests else "no CTestTestfile.cmake with tests"
    art = {a: t["name"] for t in info["targets"] for a in t["artifacts"]}
    for t in tests:
        cmd = (t.get("command") or [None])[0]
        t["target"] = art.get(cmd)
    info["tests"] = tests
    # compile commands: translation units, indexed files without one, include directories inside the build tree
    tus, bincs = set(), set()
    cpath = cfg.compdb if os.path.isabs(cfg.compdb or "") else os.path.join(repo, cfg.compdb or "")
    if cfg.compdb and os.path.exists(cpath):
        with open(cpath) as f:
            for e in json.load(f):
                src = os.path.normpath(os.path.join(e["directory"], e["file"]))
                rel = _rel(repo, src)
                if rel:
                    tus.add(rel)
                try:  # shell quoting as the compile command writes it (paths with spaces)
                    args = e.get("arguments") or shlex.split(e.get("command", ""))
                except ValueError:
                    args = e.get("command", "").split()
                for k, a in enumerate(args):
                    inc = a[2:] if a.startswith("-I") and len(a) > 2 else (args[k + 1] if a in ("-I", "-isystem")
                                                                           and k + 1 < len(args) else None)
                    if inc:
                        ap = os.path.realpath(os.path.join(e["directory"], inc))
                        if ap.startswith(os.path.realpath(bdir) + os.sep) or ap == os.path.realpath(bdir):
                            bincs.add(ap)
    generated = []
    for inc in sorted(bincs):
        for root, dirs, names in os.walk(inc):
            dirs[:] = sorted(x for x in dirs if x not in ("CMakeFiles", "_deps")
                             and os.path.join(root, x) not in bincs)  # nested include dirs: walked once
            for n in sorted(names):
                if os.path.splitext(n)[1] in (".h", ".hpp", ".hh", ".hxx", ".inc", ".inl"):
                    p = os.path.join(root, n)
                    rel_b = os.path.relpath(p, bdir).replace(os.sep, "/")
                    generated.append({"path": rel_b, "include_as": os.path.relpath(p, inc).replace(os.sep, "/")})
    # templates: repository files named like a generated file plus a suffix (.in, .cmake, ...)
    by_prefix = {}  # every part of a file name before one of its dots -> (name, path)
    for f in tracked:
        n = os.path.basename(f)
        for i in [i for i, ch in enumerate(n) if ch == "."]:
            by_prefix.setdefault(n[:i], []).append((n, f))
    for g in generated:
        base = os.path.basename(g["path"])
        g["templates"] = sorted(p for n, p in by_prefix.get(base, []) if n != base) or sorted(
            p for n, p in by_prefix.get(os.path.splitext(base)[0], []) if n.endswith(".in"))
    info["generated_headers"] = generated
    indexed_cxx = sorted(p for p, f in ix.file_by_path.items() if f["language"] in ("cpp", "c")
                         and os.path.splitext(p)[1] in (".c", ".cc", ".cpp", ".cxx", ".c++", ".cu"))
    info["compile_commands"] = {"path": cfg.compdb or None, "translation_units": len(tus),
                                "indexed_sources_without_command": [p for p in indexed_cxx if p not in tus]}
    targets_of = {}
    for t in info["targets"]:
        for p in t["sources"]:
            targets_of.setdefault(p, []).append(t["name"])
    write_json(os.path.join(d, "build.json"), info)
    log(f"build: {len(info['targets'])} targets, {len(tests)} CTest tests, {len(generated)} generated headers"
        + ("" if api else " (no File API reply)"))
    return {"status": info["status"], "targets_of": {k: sorted(v) for k, v in targets_of.items()}, "ctest": tests,
            "targets": info["targets"], "without_command": info["compile_commands"]["indexed_sources_without_command"]}

