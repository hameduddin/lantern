#!/usr/bin/env python3
"""Split a legacy single content.json file into a knowledge directory (docs/lantern) and verify round-trip fidelity.

Usage: split_content.py CONTENT.json OUT_DIR [--model M] [--model-layers M] [--version V] [--date YYYY-MM-DD]

Each item receives a provenance record backed by its existing sha256 input hash. After writing,
the directory is read back and compared against the input (with provenance removed); the script
exits 1 if any key differs.
"""
import argparse
import datetime
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from lantern import knowledge as K  # noqa: E402

PROMPTS = {
    "project": "content",
    "concept": "content",
    "flow": "content",
    "file": "content",
    "symbol": "content",
    "region": "regions",
    "layer": "layers",
}


def main():
    ap = argparse.ArgumentParser(description="Split a legacy single content.json into a knowledge directory.")
    ap.add_argument("content", help="Path to legacy content.json")
    ap.add_argument("out", help="Destination knowledge directory (e.g. docs/lantern)")
    ap.add_argument("--model", default="manual", help="Model name recorded in provenance")
    ap.add_argument("--model-layers", default="", help="Optional separate model name for layer items")
    ap.add_argument("--version", default="v1", help="Prompt version recorded in provenance")
    ap.add_argument("--date", default=datetime.date.today().isoformat(), help="ISO date recorded in provenance")
    a = ap.parse_args()
    with open(a.content, encoding="utf-8") as f:
        content = json.load(f)

    def backfill(kind, item, target):
        inputs = {target: item["sha256"]} if item.get("sha256") else {}
        model = (a.model_layers or a.model) if kind == "layer" else a.model
        return K.provenance(model, PROMPTS[kind], a.version, a.date, inputs)

    parts = K.split(content, backfill)
    K.write_dir(parts, a.out)
    back = K.strip_provenance(K.load(a.out))
    want = K.strip_provenance(content)
    diff = sorted(k for k in set(back) | set(want) if back.get(k) != want.get(k))
    n = len(K.items(K.load(a.out)))
    print(f"wrote {len(parts)} files to {a.out}: {n} knowledge items with provenance")
    if diff:
        print("reverse check FAILED: these keys differ after reading back:", diff)
        return 1
    print("reverse check passed: the directory reads back to the same content")
    return 0


if __name__ == "__main__":
    sys.exit(main())
