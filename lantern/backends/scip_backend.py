"""scip-clang (github.com/sourcegraph/scip-clang) plus a small SCIP protobuf reader.

scip-clang writes index.scip; this module decodes it with a minimal protobuf decoder (no
dependencies) and maps SCIP documents, occurrences and symbol information onto Lantern records.
SCIP has no call graph, so 'calls' and 'uses' come from occurrences that fall inside the
enclosing_range of a definition when the indexer provides one.
"""

import os
import shutil
import subprocess
import tempfile

from lantern.model import IndexData, OccRec, RelRec, SymbolRec

name = "scip-clang"

# SymbolRole bits (scip.proto)
ROLE_DEFINITION = 0x1
ROLE_FORWARD_DEFINITION = 0x40
BT = chr(96)  # backtick, the SCIP escape character for descriptor names


def available(cfg):
    exe = shutil.which(cfg.scip_clang) or (cfg.scip_clang if os.path.isfile(cfg.scip_clang) else None)
    if not exe:
        return False, f"'{cfg.scip_clang}' not found on PATH"
    if not cfg.compdb:
        return False, "no compile_commands.json given"
    try:
        subprocess.run([exe, "--version"], capture_output=True, timeout=30, check=True)
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"{exe} does not run: {e}"
    return True, ""


def run(repo, cfg, files, log):
    exe = shutil.which(cfg.scip_clang) or cfg.scip_clang
    compdb = cfg.compdb if os.path.isabs(cfg.compdb) else os.path.join(repo, cfg.compdb)
    with tempfile.TemporaryDirectory(prefix="lantern-scip-") as tmp:
        out = os.path.join(tmp, "index.scip")
        cmd = [exe, f"--compdb-path={os.path.abspath(compdb)}", f"--index-output-path={out}"]
        if cfg.jobs:
            cmd.append(f"-j={cfg.jobs}")
        log("running " + " ".join(cmd))
        r = subprocess.run(cmd, cwd=repo, capture_output=True, text=True, check=False)
        if r.returncode != 0:
            err = (r.stderr or r.stdout or "").strip()
            raise RuntimeError(f"scip-clang failed (exit {r.returncode}): {err[:400]}")
        with open(out, "rb") as f:
            raw = f.read()
    data = load_index(raw, set(files))
    ver = subprocess.run([exe, "--version"], capture_output=True, text=True).stdout.strip()
    data.indexer = f"scip-clang ({ver.splitlines()[0] if ver else 'unknown version'})"
    return data


# ---------------------------------------------------------------------------------------------
# Minimal protobuf decoding


def _varint(buf, i):
    shift = 0
    out = 0
    while True:
        b = buf[i]
        i += 1
        out |= (b & 0x7F) << shift
        if b < 0x80:
            return out, i
        shift += 7


def fields(buf):
    """Yield (field_number, wire_type, value) for one message. Length-delimited values are
    memoryview slices; varints are ints; fixed32/64 are raw bytes."""
    i, n = 0, len(buf)
    while i < n:
        key, i = _varint(buf, i)
        fn, wt = key >> 3, key & 7
        if wt == 0:
            v, i = _varint(buf, i)
        elif wt == 2:
            ln, i = _varint(buf, i)
            v = buf[i: i + ln]
            i += ln
        elif wt == 1:
            v = bytes(buf[i: i + 8])
            i += 8
        elif wt == 5:
            v = bytes(buf[i: i + 4])
            i += 4
        else:
            raise ValueError(f"unsupported wire type {wt}")
        yield fn, wt, v


def _packed_ints(v, wt):
    if wt == 0:
        return [v]
    out, i = [], 0
    while i < len(v):
        x, i = _varint(v, i)
        out.append(x)
    return out


def _str(v):
    return bytes(v).decode("utf-8", "replace")


def decode_symbol_info(buf):
    d = {"symbol": "", "documentation": [], "relationships": [], "kind": 0, "display_name": "",
         "enclosing_symbol": ""}
    for fn, wt, v in fields(buf):
        if fn == 1:
            d["symbol"] = _str(v)
        elif fn == 3:
            d["documentation"].append(_str(v))
        elif fn == 4:
            r = {"symbol": "", "is_reference": False, "is_implementation": False,
                 "is_type_definition": False, "is_definition": False}
            for f2, _, v2 in fields(v):
                if f2 == 1:
                    r["symbol"] = _str(v2)
                elif f2 == 2:
                    r["is_reference"] = bool(v2)
                elif f2 == 3:
                    r["is_implementation"] = bool(v2)
                elif f2 == 4:
                    r["is_type_definition"] = bool(v2)
                elif f2 == 5:
                    r["is_definition"] = bool(v2)
            d["relationships"].append(r)
        elif fn == 5:
            d["kind"] = v
        elif fn == 6:
            d["display_name"] = _str(v)
        elif fn == 8:
            d["enclosing_symbol"] = _str(v)
    return d


def decode_occurrence(buf):
    d = {"range": [], "symbol": "", "roles": 0, "enclosing_range": []}
    for fn, wt, v in fields(buf):
        if fn == 1:
            d["range"] += _packed_ints(v, wt)
        elif fn == 2:
            d["symbol"] = _str(v)
        elif fn == 3:
            d["roles"] = v
        elif fn == 7:
            d["enclosing_range"] += _packed_ints(v, wt)
    return d


def decode_index(raw):
    """Returns {'project_root': str, 'documents': [{'path', 'language', 'occurrences', 'symbols'}],
    'external_symbols': [...]}."""
    buf = memoryview(raw)
    out = {"project_root": "", "documents": [], "external_symbols": []}
    for fn, _, v in fields(buf):
        if fn == 1:
            for f2, _, v2 in fields(v):
                if f2 == 3:
                    out["project_root"] = _str(v2)
        elif fn == 2:
            doc = {"path": "", "language": "", "occurrences": [], "symbols": []}
            for f2, _, v2 in fields(v):
                if f2 == 1:
                    doc["path"] = _str(v2)
                elif f2 == 2:
                    doc["occurrences"].append(decode_occurrence(v2))
                elif f2 == 3:
                    doc["symbols"].append(decode_symbol_info(v2))
                elif f2 == 4:
                    doc["language"] = _str(v2)
            out["documents"].append(doc)
        elif fn == 3:
            out["external_symbols"].append(decode_symbol_info(v))
    return out


# ---------------------------------------------------------------------------------------------
# SCIP symbol strings: '<scheme> <manager> <package> <version> <descriptors>' or 'local <id>'.


def parse_symbol(sym):
    """Split a SCIP symbol into its descriptors: list of (name, suffix) where suffix is one of
    '/' namespace, '#' type, '.' term, '().' method, '!' macro, '[]' type parameter, '()' parameter."""
    if sym.startswith("local "):
        return None
    # the first four fields are space separated; a double space escapes a space
    parts, cur, i, n = [], [], 0, len(sym)
    while i < n and len(parts) < 4:
        c = sym[i]
        if c == " ":
            if i + 1 < n and sym[i + 1] == " ":
                cur.append(" ")
                i += 2
                continue
            parts.append("".join(cur))
            cur = []
            i += 1
            continue
        cur.append(c)
        i += 1
    desc = sym[i:]
    out, i = [], 0
    while i < len(desc):
        if desc[i] == BT:
            j = desc.index(BT, i + 1)
            while j + 1 < len(desc) and desc[j + 1] == BT:
                j = desc.index(BT, j + 2)
            nm = desc[i + 1: j].replace(BT + BT, BT)
            i = j + 1
        elif desc[i] in "[(":
            close = "]" if desc[i] == "[" else ")"
            j = desc.index(close, i)
            out.append((desc[i + 1: j], "[]" if close == "]" else "()"))
            i = j + 1
            continue
        else:
            j = i
            while j < len(desc) and (desc[j].isalnum() or desc[j] in "_+-$"):
                j += 1
            nm = desc[i:j]
            i = j
        if i < len(desc) and desc[i] == "(":
            j = desc.index(")", i)
            i = j + 1
            suffix = "()."
            if i < len(desc) and desc[i] == ".":
                i += 1
        elif i < len(desc):
            suffix = desc[i]
            i += 1
        else:
            suffix = ""
        out.append((nm, suffix))
    return out


_SUFFIX_KIND = {"/": "namespace", "#": "class", ".": "variable", "().": "function", "!": "macro"}
_SCIP_KIND = {7: "class", 11: "enum", 12: "enumerator", 15: "field", 17: "function", 25: "macro",
              26: "method", 30: "namespace", 9: "constructor"}


def _qualified(descs):
    return "::".join(n for n, s in descs if s in ("/", "#", ".", "().", "!"))


def load_index(raw, wanted):
    idx = decode_index(raw)
    data = IndexData()
    info = {}
    for doc in idx["documents"]:
        for s in doc["symbols"]:
            info[s["symbol"]] = s
    for doc in idx["documents"]:
        path = doc["path"]
        if path not in wanted:
            continue
        data.paths.add(path)
        defs = []  # (enclosing range, symbol, kind) of definitions that carry an enclosing_range
        doc_occs = []
        for o in doc["occurrences"]:
            sym = o["symbol"]
            descs = parse_symbol(sym)
            if not descs:
                continue
            r = _range(o["range"])
            role = "reference"
            if o["roles"] & ROLE_DEFINITION:
                role = "definition"
            elif o["roles"] & ROLE_FORWARD_DEFINITION:
                role = "declaration"
            if role != "reference":
                si = info.get(sym, {})
                er = _range(o["enclosing_range"]) if o["enclosing_range"] else r
                parent_descs = descs[:-1]
                kind = _SCIP_KIND.get(si.get("kind", 0)) or _SUFFIX_KIND.get(descs[-1][1], "symbol")
                if kind == "function" and parent_descs and parent_descs[-1][1] == "#":
                    kind = "method"
                data.add_symbol(SymbolRec(
                    key=sym, name=descs[-1][0], qualified_name=_qualified(descs), kind=kind,
                    path=path, start=(er[0], er[1]), end=(er[2], er[3]), name_pos=(r[0], r[1]),
                    is_definition=role == "definition",
                    parent_key=si.get("enclosing_symbol") or _parent_symbol(sym, descs),
                    display_name=si.get("display_name") or descs[-1][0],
                    documentation="\n".join(si.get("documentation", [])) or None))
                if o["enclosing_range"] and role == "definition":
                    defs.append((er, sym, kind))
            occ = OccRec(sym, path, r[0], r[1], r[2], r[3], role, None)
            doc_occs.append(occ)
            data.occurrences.add(occ)
        for s in doc["symbols"]:
            for rel in s["relationships"]:
                if rel["is_implementation"]:
                    k = "overrides" if s["symbol"].endswith(").") else "inherits"
                    data.relationships.add(RelRec(k, s["symbol"], rel["symbol"], site_path=path))
        # references inside a definition's body: calls for functions, uses otherwise
        for o in doc_occs:
            if o.role != "reference":
                continue
            enc = _innermost(defs, o.start_line, o.start_col)
            if enc is None or enc[1] == o.key:
                continue
            k = "calls" if o.key.endswith(").") else "uses"
            data.relationships.add(RelRec(k, enc[1], o.key, site_path=path, site_line=o.start_line,
                                          site_col=o.start_col))
    return data


def _range(r):
    """SCIP ranges are 0-based [line, char, end_line, end_char] or [line, char, end_char]."""
    if len(r) == 3:
        return (r[0] + 1, r[1] + 1, r[0] + 1, r[2] + 1)
    if len(r) == 4:
        return (r[0] + 1, r[1] + 1, r[2] + 1, r[3] + 1)
    return (1, 1, 1, 1)


def _innermost(defs, line, col):
    best = None
    for er, sym, kind in defs:
        if (er[0], er[1]) <= (line, col) <= (er[2], er[3]):
            if best is None or (er[0], er[1]) >= (best[0][0], best[0][1]):
                best = (er, sym, kind)
    return best


def _parent_symbol(sym, descs):
    """Drop the last descriptor from a SCIP symbol string (best effort)."""
    if len(descs) < 2:
        return None
    last, suffix = descs[-1]
    if suffix == "().":
        i = sym.rfind(last + "(")
        if i > 0:
            return sym[:i]
    for cand in (last + suffix, BT + last + BT + suffix):
        if sym.endswith(cand):
            return sym[: -len(cand)]
    return None
