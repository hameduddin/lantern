#!/usr/bin/env python3
"""Validate content.json against the Lantern index and the math anchors.

Usage: check_content.py [content.json] [vesuvius.sqlite] [anchors.tsv]
Checks: regions (lines in range, parent nesting, sha256 of the lines, math labels), concept tree, every indexed file in exactly one leaf concept, flow endpoints exist,
layers (unique ids, title and plain, numeric order, every indexed file in exactly one layer,
external libraries as name -> include prefixes), math labels exist in anchors.tsv, symbol names
and files exist in the index, sha256 fields present, no em or en dashes. Prints the layer breaks
(a lower layer using a higher one) found from includes, calls and references in the index.
"""
import json, os, sqlite3, sys

here = os.path.dirname(os.path.abspath(__file__))
content_path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(here, "content.json")
db_path = sys.argv[2] if len(sys.argv) > 2 else os.path.join(here, "..", "..", "vesuvius.sqlite")
anchors_path = sys.argv[3] if len(sys.argv) > 3 else (
    "/private/tmp/claude-501/s/662711548226/scratchpad/notes/docs/math/anchors.tsv")
repo = "/Users/ismail/Developer/vesuvius"

text = open(content_path, encoding="utf-8").read()
data = json.loads(text)
con = sqlite3.connect(db_path)
indexed = {r[0] for r in con.execute("select path from files")}
names = {r[0] for r in con.execute("select qualified_name from symbols")}
labels = {l.split(chr(9))[0] for l in open(anchors_path, encoding="utf-8").read().splitlines()[1:]}
errors = []

def err(msg):
    errors.append(msg)

concepts = {}
for c in data["concepts"]:
    if c["id"] in concepts:
        err("duplicate concept id " + c["id"])
    concepts[c["id"]] = c
children = {}
for c in concepts.values():
    p = c.get("parent")
    if p is not None and p not in concepts:
        err("concept %s has unknown parent %s" % (c["id"], p))
    children.setdefault(p, []).append(c["id"])
    if not c.get("plain") or not c.get("title"):
        err("concept %s lacks title or plain" % c["id"])
    for m in c.get("math", []):
        if m not in labels:
            err("concept %s: unknown math label %s" % (c["id"], m))
owner = {}
for c in concepts.values():
    leaf = c["id"] not in children
    if not leaf and c.get("members"):
        err("non-leaf concept %s has members" % c["id"])
    for f in c.get("members", []):
        if f in owner:
            err("file %s in two concepts: %s and %s" % (f, owner[f], c["id"]))
        owner[f] = c["id"]
        if f not in indexed and not os.path.exists(os.path.join(repo, f)):
            err("member %s is neither indexed nor in the repo" % f)
for f in sorted(indexed - set(owner)):
    err("indexed file in no leaf concept: " + f)
for fl in data["flows"]:
    for k in ("from", "to"):
        if fl[k] not in concepts:
            err("flow endpoint missing: %s" % fl[k])
    if not fl.get("label"):
        err("flow without label: %s -> %s" % (fl["from"], fl["to"]))
layers = {}
layer_of = {}
for l in data.get("layers", []):
    lid = l.get("id")
    if not lid or lid in layers:
        err("layer without id or duplicate: %r" % lid)
        continue
    layers[lid] = l
    if not l.get("title") or not l.get("plain"):
        err("layer %s lacks title or plain" % lid)
    if not isinstance(l.get("order"), (int, float)):
        err("layer %s: order must be a number" % lid)
    if "side" in l and not isinstance(l["side"], bool):
        err("layer %s: side must be true or false" % lid)
    ext = l.get("external", {})
    if not isinstance(ext, dict) or any(not isinstance(v, list) or not v for v in ext.values()):
        err("layer %s: external must map a library name to a list of include prefixes" % lid)
    if ext and l.get("members"):
        err("layer %s has both members and external libraries" % lid)
    for f in l.get("members", []):
        if f in layer_of:
            err("file %s in two layers: %s and %s" % (f, layer_of[f], lid))
        layer_of[f] = lid
        if f not in indexed and not os.path.exists(os.path.join(repo, f)):
            err("layer member %s is neither indexed nor in the repo" % f)
main_orders = [l["order"] for l in layers.values() if not l.get("side") and isinstance(l.get("order"), (int, float))]
if len(main_orders) != len(set(main_orders)):
    err("two layers of the stack share an order")
if layers:
    for f in sorted(indexed - set(layer_of)):
        err("indexed file in no layer: " + f)
breaks = []
if layers:
    q = ("select fa.path, fb.path from relationships r join files fa on fa.id = r.src_file_id "
         "join files fb on fb.id = r.dst_file_id where r.kind = 'includes' union all "
         "select fa.path, fb.path from relationships r join symbols sa on sa.id = r.src_symbol_id "
         "join symbols sb on sb.id = r.dst_symbol_id join files fa on fa.id = coalesce(r.site_file_id, sa.file_id) "
         "join files fb on fb.id = sb.file_id where r.kind in ('calls', 'uses')")
    seen = set()
    for a, b in con.execute(q):
        la, lb = layers.get(layer_of.get(a)), layers.get(layer_of.get(b))
        if a == b or not la or not lb or la.get("side") or lb.get("side") or (a, b) in seen:
            continue
        if la["order"] > lb["order"]:
            seen.add((a, b))
            breaks.append("%s (%s) uses %s (%s)" % (a, la["id"], b, lb["id"]))
for f, v in data["files"].items():
    if f not in indexed:
        err("file entry not indexed: " + f)
    if not v.get("plain") or not v.get("sha256"):
        err("file entry incomplete: " + f)
    for m in v.get("math", []):
        if m not in labels:
            err("file %s: unknown math label %s" % (f, m))
for f in sorted(indexed - set(data["files"])):
    err("indexed file without explanation: " + f)
for q, v in data["symbols"].items():
    if q not in names:
        err("symbol not in index: " + q)
    if v.get("file") not in indexed:
        err("symbol %s: file not indexed: %s" % (q, v.get("file")))
    if not v.get("plain") or not v.get("sha256"):
        err("symbol entry incomplete: " + q)
    for m in v.get("math", []):
        if m not in labels:
            err("symbol %s: unknown math label %s" % (q, m))
import hashlib, re
RKINDS = {"fgroup", "function", "section", "math", "check", "loop", "group", "line"}
LV1 = {"section", "loop", "check", "math"}
LV2 = {"group", "loop", "check", "math"}
refs = names | indexed | set(concepts) | labels
nreg = 0

def check_refs(where, txt):
    for ref in re.findall(r"\[\[([^\]]+)\]\]", txt):
        if ref not in refs:
            err("%s: unresolved [[%s]]" % (where, ref))

for group in (concepts.values(), data["files"].values(), data["symbols"].values(), data.get("layers", [])):
    for v in group:
        check_refs("plain of " + str(v.get("id") or v.get("title") or v.get("file")), v.get("plain", ""))
for f, regs in data.get("regions", {}).items():
    if f not in indexed:
        err("regions: file not indexed: " + f)
        continue
    flines = open(os.path.join(repo, f), encoding="utf-8").read().split("\n")
    if flines and flines[-1] == "":
        flines.pop()
    kids = {}
    for i, r in enumerate(regs):
        nreg += 1
        w = "regions %s #%d" % (f, i)
        a, b = r["lines"]
        k = r.get("kind")
        if not (1 <= a <= b <= len(flines)):
            err(w + ": lines out of range")
            continue
        if k not in RKINDS:
            err(w + ": bad kind")
        if not r.get("title") or not r.get("plain"):
            err(w + ": lacks title or plain")
        check_refs(w, r.get("plain", "") + " " + r.get("title", ""))
        if hashlib.sha256("\n".join(flines[a - 1:b]).encode()).hexdigest() != r.get("sha256"):
            err(w + ": sha256 mismatch (lines %d-%d)" % (a, b))
        for m in r.get("math", []):
            if m not in labels:
                err(w + ": unknown math label " + m)
        p = r.get("parent")
        pk = None
        if p is None:
            if k not in ("function", "fgroup"):
                err(w + ": top-level region must be a function or fgroup")
        elif not (isinstance(p, int) and 0 <= p < i):
            err(w + ": parent must be an earlier index")
            continue
        else:
            pk = regs[p]["kind"]
            pa, pb = regs[p]["lines"]
            if not (pa <= a and b <= pb):
                err(w + ": lines outside parent")
            kids.setdefault(p, []).append(r)
            if k != "line":
                if pk == "fgroup" and k != "function":
                    err(w + ": fgroup children must be functions")
                elif pk == "function" and k not in LV1:
                    err(w + ": under a function only section/loop/check/math")
                elif pk in LV1 and k not in LV2:
                    err(w + ": under a section only group/loop/check/math")
                elif pk in LV2 and pk not in LV1 or (pk in LV1 and regs[p].get("parent") is not None and regs[regs[p]["parent"]]["kind"] in LV1):
                    err(w + ": too deep (function > section > group)")
        if k == "line" and a != b:
            err(w + ": line region spans lines")
    # partition: a function tiles by its non-line children; a section over 8 lines likewise
    depth = {}
    for i, r in enumerate(regs):
        p = r.get("parent")
        depth[i] = 0 if p is None else depth.get(p, 0) + 1
    for i, r in enumerate(regs):
        a, b = r["lines"]
        k = r.get("kind")
        ks = sorted((c for c in kids.get(i, []) if c["kind"] != "line"), key=lambda c: c["lines"][0])
        is_section = k in LV1 and r.get("parent") is not None and regs[r["parent"]]["kind"] == "function"
        if k == "function" or (is_section and (b - a + 1 > 8 or ks)):
            pos = a
            for c in ks:
                if c["lines"][0] != pos:
                    err("regions %s #%d (%d-%d): partition gap or overlap before line %d" % (f, i, a, b, c["lines"][0]))
                pos = c["lines"][1] + 1
            if pos != b + 1:
                err("regions %s #%d (%d-%d): partition does not reach the end" % (f, i, a, b))
            if len(ks) < 2:
                err("regions %s #%d (%d-%d): needs at least 2 partition children" % (f, i, a, b))
if chr(0x2014) in text or chr(0x2013) in text:
    err("em or en dash present")
tops = [c for c in concepts.values() if c.get("parent") is None]
print("regions %d" % nreg)
print("concepts %d (top %d), flows %d, layers %d, files %d, symbols %d" % (
    len(concepts), len(tops), len(data["flows"]), len(layers), len(data["files"]), len(data["symbols"])))
for b in sorted(breaks):
    print("layer break:", b)
for e in errors:
    print("ERROR", e)
sys.exit(1 if errors else 0)
