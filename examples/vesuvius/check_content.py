#!/usr/bin/env python3
"""Validate content.json against the Lantern index and the math anchors.

Usage: check_content.py [content.json] [vesuvius.sqlite] [anchors.tsv]
Checks: concept tree, every indexed file in exactly one leaf concept, flow endpoints exist,
math labels exist in anchors.tsv, symbol names and files exist in the index, sha256 fields present,
no em or en dashes.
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
if chr(0x2014) in text or chr(0x2013) in text:
    err("em or en dash present")
tops = [c for c in concepts.values() if c.get("parent") is None]
print("concepts %d (top %d), flows %d, files %d, symbols %d" % (
    len(concepts), len(tops), len(data["flows"]), len(data["files"]), len(data["symbols"])))
for e in errors:
    print("ERROR", e)
sys.exit(1 if errors else 0)
