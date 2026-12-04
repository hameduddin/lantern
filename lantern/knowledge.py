"""Knowledge files: the curated layer above the code, kept in the project repo (docs/lantern/).

Layout of a knowledge directory:

    project.json            {"format": 1, "project": {...}, "settings": {...}, "facts": [...]}
    concepts.json           {"concepts": [...], "flows": [...]}
    layers.json             {"layers": [...]}
    files/<source path>.json  one per source file:
                            {"path": ..., "note": {...}, "symbols": {key: {...}}, "regions": [...], "facts": [...]}
    lantern.toml            the index configuration (optional here)

Every knowledge item (project, concept, flow, layer, file note, symbol note, region) carries
"provenance": {"generated_by": {"model", "prompt", "version", "date"}, "inputs": {target id: sha256},
"reviewed": null or {"by", "date"}}.

join() turns a directory back into one content dict (the in-memory form the renderer reads);
split() does the reverse. join(split(c)) == c up to the provenance fields.
"""

import copy
import json
import os

FORMAT = 1
PROV = "provenance"


def provenance(model, prompt, version, date, inputs=None, reviewed=None):
    return {"generated_by": {"model": model, "prompt": prompt, "version": version, "date": date},
            "inputs": dict(inputs or {}), "reviewed": reviewed}


def symbol_file(key, entry):
    """The source file a symbol note belongs to: its 'file', else the path after '@' in the key."""
    if entry.get("file"):
        return entry["file"]
    if "@" in key:
        return key.split("@", 1)[1]
    return None


def symbol_target(key, path):
    q = key.split("@", 1)[0]
    return f"symbol:{q}@{path}" if path else f"symbol:{q}"


def region_target(path, r):
    return f"region:{path}:{r['lines'][0]}-{r['lines'][1]}"


def fact_path(target):
    """The source file a fact's target lives in, or None (facts then stay in project.json)."""
    t = str(target or "")
    if t.startswith("file:"):
        rest = t[5:]
        head, _, tail = rest.rpartition(":")
        return head if head and tail.isdigit() else rest
    if t.startswith("region:"):
        return t[7:].rsplit(":", 1)[0]
    if t.startswith("symbol:") and "@" in t:
        return t.rsplit("@", 1)[1]
    return None


def split(content, backfill=None):
    """content dict -> {relative path in the knowledge dir: JSON value}. backfill(kind, item, target)
    returns a provenance for items that have none (kind: project, concept, flow, layer, file,
    symbol, region)."""
    c = copy.deepcopy(content)

    def prov(kind, item, target):
        if PROV not in item and backfill:
            item[PROV] = backfill(kind, item, target)
        return item

    out = {}
    project = prov("project", c.get("project") or {}, "top")
    out["project.json"] = {"format": FORMAT, "project": project, "settings": c.get("settings") or {}}
    out["concepts.json"] = {
        "concepts": [prov("concept", x, "concept:" + str(x.get("id"))) for x in c.get("concepts") or []],
        "flows": [prov("flow", x, f"flow:{x.get('from')}>{x.get('to')}") for x in c.get("flows") or []]}
    out["layers.json"] = {"layers": [prov("layer", x, "layer:" + str(x.get("id"))) for x in c.get("layers") or []]}
    per = {}

    def doc(path):
        return per.setdefault(path, {"path": path})

    for path, note in (c.get("files") or {}).items():
        doc(path)["note"] = prov("file", note, "file:" + path)
    loose = {}
    for key, e in (c.get("symbols") or {}).items():
        path = symbol_file(key, e)
        prov("symbol", e, symbol_target(key, path))
        if path is None:
            loose[key] = e
            continue
        e = dict(e)
        if e.get("file") == path:
            del e["file"]  # implied by the file it is in
        else:
            e["file"] = None  # the key's @path names the file; the entry had none
        doc(path).setdefault("symbols", {})[key] = e
    for path, regs in (c.get("regions") or {}).items():
        doc(path)["regions"] = [prov("region", r, region_target(path, r)) for r in regs]
    other = []
    for x in c.get("facts") or []:
        p = fact_path(x.get("target")) if isinstance(x, dict) else None
        if p:
            doc(p).setdefault("facts", []).append(x)
        else:
            other.append(x)
    if other:
        out["project.json"]["facts"] = other
    if loose:
        out["project.json"]["symbols"] = loose
    for path, d in per.items():
        out[f"files/{path}.json"] = d
    return out


def dumps(value):
    """JSON with one-space indents; short lists of numbers or strings stay on one line."""
    def fmt(v, ind):
        pad = " " * (ind + 1)
        if isinstance(v, dict):
            if not v:
                return "{}"
            body = ",\n".join(pad + json.dumps(k, ensure_ascii=False) + ": " + fmt(x, ind + 1) for k, x in v.items())
            return "{\n" + body + "\n" + " " * ind + "}"
        if isinstance(v, list):
            if not v:
                return "[]"
            if all(not isinstance(x, (dict, list)) for x in v):
                flat = json.dumps(v, ensure_ascii=False, separators=(", ", ": "))
                if len(flat) <= 100:
                    return flat
            return "[\n" + ",\n".join(pad + fmt(x, ind + 1) for x in v) + "\n" + " " * ind + "]"
        return json.dumps(v, ensure_ascii=False)
    return fmt(value, 0) + "\n"


def write_dir(parts, root):
    for rel, value in sorted(parts.items()):
        p = os.path.join(root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(dumps(value))


def read_dir(root):
    """{relative path: JSON value} for the knowledge files under root."""
    parts = {}
    for name in ("project.json", "concepts.json", "layers.json"):
        p = os.path.join(root, name)
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                parts[name] = json.load(f)
    fdir = os.path.join(root, "files")
    for d, _, names in os.walk(fdir):
        for n in sorted(names):
            if n.endswith(".json"):
                p = os.path.join(d, n)
                with open(p, encoding="utf-8") as f:
                    parts[os.path.relpath(p, root).replace(os.sep, "/")] = json.load(f)
    return parts


def join(parts):
    """{relative path: JSON value} -> content dict (with the provenance fields kept on the items)."""
    proj = parts.get("project.json") or {}
    c = {"project": proj.get("project") or {}}
    if proj.get("settings"):
        c["settings"] = proj["settings"]
    cj = parts.get("concepts.json") or {}
    c["concepts"] = cj.get("concepts") or []
    c["flows"] = cj.get("flows") or []
    layers = (parts.get("layers.json") or {}).get("layers")
    if layers is not None:
        c["layers"] = layers
    files, symbols, regions, facts = {}, dict(proj.get("symbols") or {}), {}, list(proj.get("facts") or [])
    for rel in sorted(k for k in parts if k.startswith("files/")):
        d = parts[rel]
        path = d.get("path") or rel[len("files/"):-len(".json")]
        if d.get("note") is not None:
            files[path] = d["note"]
        for key, e in (d.get("symbols") or {}).items():
            e = dict(e)
            if "file" not in e:
                e["file"] = path
            elif e["file"] is None:
                del e["file"]
            symbols[key] = e
        if "regions" in d:
            regions[path] = d["regions"]
        facts += d.get("facts") or []
    c["files"], c["symbols"], c["regions"] = files, symbols, regions
    if facts:
        c["facts"] = facts
    return c


def require_dir(root, command):
    """Stops command unless root is an existing knowledge directory: a directory holding project.json,
    concepts.json, layers.json or files/. A wrong path must never read as empty knowledge (a false pass) or
    get a new tree written into it."""
    marks = ("project.json", "concepts.json", "layers.json", "files")
    if not root or not os.path.isdir(root):
        raise SystemExit(f"{command}: --knowledge {root!r} is not a directory")
    if not any(os.path.exists(os.path.join(root, m)) for m in marks):
        raise SystemExit(f"{command}: --knowledge {root!r} holds no knowledge files (none of {', '.join(marks)})")
    return root


def load(root):
    return join(read_dir(root))


def strip_provenance(content):
    """A copy without the provenance fields (for comparing with a plain content.json)."""
    c = copy.deepcopy(content)

    def strip(x):
        if isinstance(x, dict):
            x.pop(PROV, None)
            for v in x.values():
                strip(v)
        elif isinstance(x, list):
            for v in x:
                strip(v)
    strip(c)
    c.pop("settings", None)
    return c


def items(content):
    """Every knowledge item with its stable target id and kind: [(kind, target, item)]."""
    out = [("project", "top", content.get("project") or {})]
    out += [("concept", "concept:" + x["id"], x) for x in content.get("concepts") or [] if x.get("id")]
    out += [("flow", f"flow:{x.get('from')}>{x.get('to')}", x) for x in content.get("flows") or []]
    out += [("layer", "layer:" + x["id"], x) for x in content.get("layers") or [] if x.get("id")]
    out += [("file", "file:" + p, x) for p, x in (content.get("files") or {}).items()]
    out += [("symbol", symbol_target(k, symbol_file(k, x)), x) for k, x in (content.get("symbols") or {}).items()]
    for p, regs in (content.get("regions") or {}).items():
        out += [("region", region_target(p, r), r) for r in regs if isinstance(r, dict) and r.get("lines")]
    return out
