"""Stateless query catalog, evidence packet builders and strict JSON schemas for lantern generate.

Every query is self-contained: Lantern constructs the full prompt from deterministic inputs
(index.sqlite, prepare package, source slices) and validates the JSON response against a strict
schema plus domain checks. No tool use or general repository exploration is assumed.
"""

import json
import os
import re
from dataclasses import dataclass, field

from lantern.generate.precompute import _is_process_doc, clean_prose, load_pkg
from lantern.prepare.util import sha256_json, tokens

STYLE_RULES = (
    "Style rules: plain, precise technical English for a reader who knows software and the domain "
    "but not this codebase. Never use analogies, cute titles or baby talk. Never use em dashes or "
    "en dashes (use commas, colons, parentheses or plain hyphens instead). Never repeat code text "
    "or restate a title in the description. If executable code and comments or docstrings disagree, "
    "trust the executable code and ignore commented-out code, licence notices and TODO noise. "
    "Write symbol and type names in plain text unless you have the exact fully-qualified symbol name "
    "(like ns::Name or mod.Name), file path, concept id, or label present in the input packet; never "
    "wrap unqualified short names, local helpers, or template parameters in [[...]]. "
    "Return strictly valid JSON matching the schema."
)

DASH_TRANS = {0x2014: "-", 0x2013: "-"}


@dataclass
class QuerySpec:
    id: str
    kind: str
    tier: str  # "high" | "fast"
    system: str
    prompt: str
    schema: dict
    targets: list = field(default_factory=list)
    meta: dict = field(default_factory=dict)

    @property
    def input_tokens(self):
        return tokens(self.system) + tokens(self.prompt)

    @property
    def cache_key_payload(self):
        return {
            "kind": self.kind,
            "system": self.system,
            "prompt": self.prompt,
            "schema": self.schema,
        }

    def digest(self):
        return sha256_json(self.cache_key_payload)


def sanitize_dashes(obj):
    """Recursively replace em/en dashes with plain hyphens in any JSON value."""
    if isinstance(obj, str):
        return obj.translate(DASH_TRANS)
    if isinstance(obj, list):
        return [sanitize_dashes(x) for x in obj]
    if isinstance(obj, dict):
        return {k: sanitize_dashes(v) for k, v in obj.items()}
    return obj


def validate_json(obj, schema, path="$"):
    """Pure-stdlib subset JSON Schema validator. Returns list of error strings."""
    errs = []
    if not isinstance(schema, dict):
        return errs
    t = schema.get("type")
    if isinstance(t, list):
        ok = False
        for opt in t:
            if not validate_json(obj, {**schema, "type": opt}, path):
                ok = True
                break
        if not ok:
            errs.append(f"{path}: expected one of types {t}, got {type(obj).__name__}")
        return errs
    if t == "null":
        if obj is not None:
            errs.append(f"{path}: expected null, got {type(obj).__name__}")
        return errs
    if t == "object":
        if not isinstance(obj, dict):
            return [f"{path}: expected object, got {type(obj).__name__}"]
        props = schema.get("properties") or {}
        for req in schema.get("required") or []:
            if req not in obj:
                errs.append(f"{path}: missing required key {req!r}")
        if schema.get("additionalProperties") is False:
            extra = sorted(set(obj) - set(props))
            if extra:
                errs.append(f"{path}: unexpected keys {extra}")
        for k, v in obj.items():
            if k in props:
                errs.extend(validate_json(v, props[k], f"{path}.{k}"))
            elif isinstance(schema.get("additionalProperties"), dict):
                errs.extend(validate_json(v, schema["additionalProperties"], f"{path}.{k}"))
    elif t == "array":
        if not isinstance(obj, list):
            return [f"{path}: expected array, got {type(obj).__name__}"]
        if "minItems" in schema and len(obj) < schema["minItems"]:
            errs.append(f"{path}: expected at least {schema['minItems']} items, got {len(obj)}")
        if "maxItems" in schema and len(obj) > schema["maxItems"]:
            errs.append(f"{path}: expected at most {schema['maxItems']} items, got {len(obj)}")
        item_schema = schema.get("items")
        if item_schema:
            for idx, item in enumerate(obj):
                errs.extend(validate_json(item, item_schema, f"{path}[{idx}]"))
    elif t == "string":
        if not isinstance(obj, str):
            return [f"{path}: expected string, got {type(obj).__name__}"]
        if "minLength" in schema and len(obj.strip()) < schema["minLength"]:
            errs.append(f"{path}: string too short (min {schema['minLength']})")
        if "enum" in schema and obj not in schema["enum"]:
            errs.append(f"{path}: value {obj!r} not in {schema['enum']}")
    elif t == "integer":
        if not isinstance(obj, int) or isinstance(obj, bool):
            return [f"{path}: expected integer, got {type(obj).__name__}"]
    elif t == "number":
        if not isinstance(obj, (int, float)) or isinstance(obj, bool):
            return [f"{path}: expected number, got {type(obj).__name__}"]
    elif t == "boolean":
        if not isinstance(obj, bool):
            return [f"{path}: expected boolean, got {type(obj).__name__}"]
    return errs


# ---- Schemas (array-of-objects style for cross-provider strict JSON schema compatibility) ----

SCHEMA_PROJECT_GOALS = {
    "type": "object",
    "additionalProperties": False,
    "required": ["title", "plain"],
    "properties": {
        "title": {"type": "string", "minLength": 1},
        "plain": {"type": "string", "minLength": 20},
    },
}

SCHEMA_CONCEPT_TREE = {
    "type": "object",
    "additionalProperties": False,
    "required": ["concepts", "flows"],
    "properties": {
        "concepts": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "title", "parent", "order", "plain", "members"],
                "properties": {
                    "id": {"type": "string", "minLength": 1},
                    "title": {"type": "string", "minLength": 1},
                    "parent": {"type": ["string", "null"]},
                    "order": {"type": "integer"},
                    "kind": {"type": ["string", "null"]},
                    "plain": {"type": "string", "minLength": 10},
                    "members": {"type": "array", "items": {"type": "string"}},
                    "math": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
        "flows": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["from", "to", "label"],
                "properties": {
                    "from": {"type": "string", "minLength": 1},
                    "to": {"type": "string", "minLength": 1},
                    "label": {"type": "string", "minLength": 2},
                },
            },
        },
    },
}

SCHEMA_LAYERS_FOLDERS = {
    "type": "object",
    "additionalProperties": False,
    "required": ["layers", "folders"],
    "properties": {
        "layers": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "title", "order", "plain", "members", "side"],
                "properties": {
                    "id": {"type": "string", "minLength": 1},
                    "title": {"type": "string", "minLength": 1},
                    "order": {"type": "integer"},
                    "plain": {"type": "string", "minLength": 10},
                    "members": {"type": "array", "items": {"type": "string"}},
                    "side": {"type": "boolean"},
                },
            },
        },
        "folders": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["path", "title", "summary", "description"],
                "properties": {
                    "path": {"type": "string", "minLength": 1},
                    "title": {"type": "string", "minLength": 1},
                    "summary": {"type": "string", "minLength": 5},
                    "description": {"type": "string"},
                },
            },
        },
    },
}

SCHEMA_FILE_DESCRIPTORS = {
    "type": "object",
    "additionalProperties": False,
    "required": ["descriptors"],
    "properties": {
        "descriptors": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["atom_id", "role", "multi_role"],
                "properties": {
                    "atom_id": {"type": "integer"},
                    "role": {"type": "string", "minLength": 10},
                    "multi_role": {"type": "boolean"},
                },
            },
        },
    },
}

SCHEMA_CONCEPT_TREE_ATOMS = {
    "type": "object",
    "additionalProperties": False,
    "required": ["concepts", "flows"],
    "properties": {
        "concepts": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "title", "parent", "order", "plain", "atom_ids"],
                "properties": {
                    "id": {"type": "string", "minLength": 1},
                    "title": {"type": "string", "minLength": 1},
                    "parent": {"type": ["string", "null"]},
                    "order": {"type": "integer"},
                    "kind": {"type": ["string", "null"]},
                    "plain": {"type": "string", "minLength": 10},
                    "atom_ids": {"type": "array", "items": {"type": "integer"}},
                },
            },
        },
        "flows": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["from", "to", "label"],
                "properties": {
                    "from": {"type": "string", "minLength": 1},
                    "to": {"type": "string", "minLength": 1},
                    "label": {"type": "string", "minLength": 2},
                },
            },
        },
    },
}

SCHEMA_CLUSTER_CARD = {
    "type": "object",
    "additionalProperties": False,
    "required": ["id", "title", "role", "atom_ids", "inputs", "outputs"],
    "properties": {
        "id": {"type": "string", "minLength": 1},
        "title": {"type": "string", "minLength": 2},
        "role": {"type": "string", "minLength": 12},
        "atom_ids": {"type": "array", "minItems": 1, "items": {"type": "integer"}},
        "inputs": {"type": "string"},
        "outputs": {"type": "string"},
    },
}

SCHEMA_CLUSTER_CARDS_BATCH = {
    "type": "object",
    "additionalProperties": False,
    "required": ["cards"],
    "properties": {
        "cards": {
            "type": "array",
            "minItems": 1,
            "items": SCHEMA_CLUSTER_CARD,
        },
    },
}

SCHEMA_CONCEPT_TREE_CARDS = {
    "type": "object",
    "additionalProperties": False,
    "required": ["concepts", "flows"],
    "properties": {
        "concepts": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "title", "parent", "order", "plain", "group_ids"],
                "properties": {
                    "id": {"type": "string", "minLength": 1},
                    "title": {"type": "string", "minLength": 1},
                    "parent": {"type": ["string", "null"]},
                    "order": {"type": "integer"},
                    "kind": {"type": ["string", "null"]},
                    "plain": {"type": "string", "minLength": 10},
                    "group_ids": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
        "flows": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["from", "to", "label"],
                "properties": {
                    "from": {"type": "string", "minLength": 1},
                    "to": {"type": "string", "minLength": 1},
                    "label": {"type": "string", "minLength": 2},
                },
            },
        },
    },
}

SCHEMA_TOP_AREAS = {
    "type": "object",
    "additionalProperties": False,
    "required": ["areas"],
    "properties": {
        "areas": {
            "type": "array",
            "minItems": 2,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "title", "plain", "includes", "excludes"],
                "properties": {
                    "id": {"type": "string", "minLength": 1},
                    "title": {"type": "string", "minLength": 2},
                    "plain": {"type": "string", "minLength": 12},
                    "includes": {"type": "string", "minLength": 5},
                    "excludes": {"type": "string"},
                },
            },
        },
    },
}

SCHEMA_CLASSIFY_CARDS = {
    "type": "object",
    "additionalProperties": False,
    "required": ["assignments"],
    "properties": {
        "assignments": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["card_id", "area_id"],
                "properties": {
                    "card_id": {"type": "string", "minLength": 1},
                    "area_id": {"type": "string", "minLength": 1},
                },
            },
        },
    },
}

SCHEMA_AREA_LEAVES = {
    "type": "object",
    "additionalProperties": False,
    "required": ["leaves"],
    "properties": {
        "leaves": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "title", "order", "plain", "card_ids"],
                "properties": {
                    "id": {"type": "string", "minLength": 1},
                    "title": {"type": "string", "minLength": 2},
                    "order": {"type": "integer"},
                    "plain": {"type": "string", "minLength": 12},
                    "card_ids": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                },
            },
        },
    },
}

SCHEMA_TITLE_LEAVES = {
    "type": "object",
    "additionalProperties": False,
    "required": ["leaves"],
    "properties": {
        "leaves": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["group_id", "id", "title", "order", "plain"],
                "properties": {
                    "group_id": {"type": "string", "minLength": 1},
                    "id": {"type": "string", "minLength": 1},
                    "title": {"type": "string", "minLength": 2},
                    "order": {"type": "integer"},
                    "plain": {"type": "string", "minLength": 12},
                },
            },
        },
    },
}

SCHEMA_LABEL_FLOWS = {
    "type": "object",
    "additionalProperties": False,
    "required": ["flows"],
    "properties": {
        "flows": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["from", "to", "label"],
                "properties": {
                    "from": {"type": "string", "minLength": 1},
                    "to": {"type": "string", "minLength": 1},
                    "label": {"type": "string", "minLength": 2},
                },
            },
        },
    },
}

SCHEMA_LAYERS_BANDS_FOLDERS = {
    "type": "object",
    "additionalProperties": False,
    "required": ["layers", "folders"],
    "properties": {
        "layers": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "title", "order", "plain", "band_ids", "side"],
                "properties": {
                    "id": {"type": "string", "minLength": 1},
                    "title": {"type": "string", "minLength": 1},
                    "order": {"type": "integer"},
                    "plain": {"type": "string", "minLength": 10},
                    "band_ids": {"type": "array", "items": {"type": "string"}},
                    "side": {"type": "boolean"},
                },
            },
        },
        "folders": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["path", "title", "summary", "description"],
                "properties": {
                    "path": {"type": "string", "minLength": 1},
                    "title": {"type": "string", "minLength": 1},
                    "summary": {"type": "string", "minLength": 5},
                    "description": {"type": "string"},
                },
            },
        },
    },
}

SCHEMA_GLOSSARY = {
    "type": "object",
    "additionalProperties": False,
    "required": ["terms"],
    "properties": {
        "terms": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "term", "aliases", "case", "plain"],
                "properties": {
                    "id": {"type": "string", "minLength": 1},
                    "term": {"type": "string", "minLength": 1},
                    "aliases": {"type": "array", "items": {"type": "string"}},
                    "case": {"type": "string", "enum": ["fold", "exact"]},
                    "plain": {"type": "string", "minLength": 8},
                },
            },
        },
    },
}

SCHEMA_FILE_NOTES = {
    "type": "object",
    "additionalProperties": False,
    "required": ["files"],
    "properties": {
        "files": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["path", "plain"],
                "properties": {
                    "path": {"type": "string", "minLength": 1},
                    "plain": {"type": "string", "minLength": 15},
                },
            },
        },
    },
}

SCHEMA_FILE_SYMBOL_NOTES = {
    "type": "object",
    "additionalProperties": False,
    "required": ["files"],
    "properties": {
        "files": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["path", "plain", "symbols"],
                "properties": {
                    "path": {"type": "string", "minLength": 1},
                    "plain": {"type": "string", "minLength": 15},
                    "symbols": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["key", "plain"],
                            "properties": {
                                "key": {"type": "string", "minLength": 1},
                                "plain": {"type": "string", "minLength": 8},
                                "math": {"type": "array", "items": {"type": "string"}},
                            },
                        },
                    },
                },
            },
        },
    },
}

SCHEMA_FUNCTION_REGIONS = {
    "type": "object",
    "additionalProperties": False,
    "required": ["functions"],
    "properties": {
        "functions": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["path", "symbol", "lines", "title", "plain", "sections"],
                "properties": {
                    "path": {"type": "string", "minLength": 1},
                    "symbol": {"type": "string", "minLength": 1},
                    "lines": {"type": "array", "minItems": 2, "maxItems": 2, "items": {"type": "integer"}},
                    "title": {"type": "string", "minLength": 2},
                    "plain": {"type": "string", "minLength": 10},
                    "sections": {
                        "type": "array",
                        "minItems": 2,
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["lines", "kind", "title", "plain"],
                            "properties": {
                                "lines": {"type": "array", "minItems": 2, "maxItems": 2, "items": {"type": "integer"}},
                                "kind": {"type": "string", "enum": ["section", "loop", "check", "math"]},
                                "title": {"type": "string", "minLength": 2},
                                "plain": {"type": "string", "minLength": 8},
                                "math": {"type": "array", "items": {"type": "string"}},
                            },
                        },
                    },
                },
            },
        },
    },
}

SCHEMA_AUDIT_NOTES = {
    "type": "object",
    "additionalProperties": False,
    "required": ["verdicts"],
    "properties": {
        "verdicts": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["target", "status", "issue"],
                "properties": {
                    "target": {"type": "string", "minLength": 1},
                    "status": {"type": "string", "enum": ["ok", "error"]},
                    "issue": {"type": "string"},
                },
            },
        },
    },
}


# ---- Prompt builders ----

def _read_doc_excerpt(repo, rel, max_chars=4000):
    p = os.path.join(repo, rel)
    if not os.path.isfile(p):
        return ""
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return ""
    return text[:max_chars] + ("\n...[truncated]" if len(text) > max_chars else "")


def _sort_concepts_bfs(concepts):
    """Order concepts breadth-first (depth, order, id) so top-level areas are never truncated out."""
    by_id = {c["id"]: c for c in (concepts or []) if isinstance(c, dict) and c.get("id")}
    depth_cache = {}

    def depth(cid):
        if cid in depth_cache:
            return depth_cache[cid]
        cur = cid
        d = 0
        seen = set()
        while cur in by_id and by_id[cur].get("parent") and cur not in seen:
            seen.add(cur)
            cur = by_id[cur]["parent"]
            d += 1
        depth_cache[cid] = d
        return d

    return sorted(by_id.values(), key=lambda c: (depth(c["id"]), c.get("order") or 0, c["id"]))


def build_project_goals_query(pkg_dir, repo, project_name, concepts=None):
    """Query 1 (Level 1): project title and 3-6 sentence plain summary (grounded in docs and discovered concepts)."""
    stats = load_pkg(pkg_dir, "stats.json")
    eps = load_pkg(pkg_dir, "skeleton/entry_points.json")
    docs = load_pkg(pkg_dir, "docs/documents.json")
    excerpts = []
    budget = 10000
    for cand in ("README.md", "README.rst", "README.txt", "README"):
        ex = _read_doc_excerpt(repo, cand, 5000)
        if ex:
            excerpts.append(f"### {cand}\n{ex}")
            budget -= len(ex)
            break
    tech_docs = [
        d.get("path") for d in (docs if isinstance(docs, list) else [])
        if isinstance(d, dict) and d.get("path")
        and not d["path"].upper().startswith("README")
        and not _is_process_doc(d["path"])
    ]
    for rel in tech_docs[:6]:
        if budget <= 1000:
            break
        ex = _read_doc_excerpt(repo, rel, min(2500, budget))
        if ex:
            excerpts.append(f"### {rel}\n{ex}")
            budget -= len(ex)

    concept_summary = ""
    if concepts:
        rows = []
        for c in _sort_concepts_bfs(concepts):
            cid = c.get("id") or ""
            if cid in ("tests", "generated") or cid.startswith(("tests-", "generated-")) or c.get("side"):
                continue
            rows.append({
                "id": cid,
                "parent": c.get("parent"),
                "title": c.get("title") or "",
                "plain": (c.get("plain") or "")[:200],
            })
        if rows:
            concept_summary = (
                "\n\nDiscovered subsystems (verified from the source files; rely on these rather than "
                "guessing abbreviations from folder names):\n"
                + json.dumps(rows[:35], indent=1, sort_keys=True)
            )

    prompt = (
        f"Project name: {project_name}\n"
        f"Stats: {json.dumps(stats, sort_keys=True)}\n"
        f"Entry points: {json.dumps((eps or [])[:20], sort_keys=True)}\n\n"
        "Documents:\n" + ("\n\n".join(excerpts) or "(no README or top documents found)")
        + concept_summary + "\n\n"
        "Task: Write the project title and a 3 to 6 sentence plain technical summary stating what the "
        "software computes or does, for whom, its inputs and its outputs."
    )
    return QuerySpec(
        id="L1:project_goals",
        kind="project_goals",
        tier="high",
        system="You write concise technical summaries for Lantern.\n" + STYLE_RULES,
        prompt=prompt,
        schema=SCHEMA_PROJECT_GOALS,
        targets=["top"],
    )


def build_concept_tree_query(dossier, project_info):
    """Query 2 (Level 1): role-based concept tree and data flows from the multi-signal dossier."""
    compact_dossier = {
        "project": project_info,
        "entry_points": dossier.get("entry_points", [])[:15],
        "doc_headings": dossier.get("doc_headings", [])[:20],
        "types_crossing": dossier.get("types_crossing", [])[:15],
        "total_indexed_files": dossier.get("total_indexed_files"),
        "groups": dossier.get("groups", []),
    }
    prompt = (
        "Input dossier (every indexed file appears in exactly one candidate group below):\n"
        + json.dumps(compact_dossier, indent=1, sort_keys=True)
        + "\n\nTask: Design Lantern's conceptual pipeline tree (concepts and flows) for this codebase.\n"
        "Hard rules:\n"
        "1. Create one root concept (parent: null) with id 'system' and kind 'program' (or a top root "
        "with inputs, a kind='program' concept, and outputs).\n"
        "2. Organize children by functional role and execution pipeline order, not just folder names. "
        "Keep 2 to 9 children per parent and depth at most 4 below root.\n"
        "3. Non-leaf concepts MUST have members: []. Every indexed file from the dossier MUST appear "
        "in members of EXACTLY ONE leaf concept. Do not invent file paths.\n"
        "4. Each concept description (plain) is 2 to 4 plain technical sentences, naming no folder "
        "paths or namespaces and at most three file/symbol names.\n"
        "5. Flows join concept ids that actually exchange calls/includes/data according to the "
        "dossier's outgoing/incoming edges; each label names the concrete data or control passed."
    )
    all_files = [f["path"] for g in dossier.get("groups", []) for f in g.get("files", [])]
    return QuerySpec(
        id="L1:concept_tree",
        kind="concept_tree",
        tier="high",
        system="You design clean conceptual abstractions of software systems for Lantern.\n" + STYLE_RULES,
        prompt=prompt,
        schema=SCHEMA_CONCEPT_TREE,
        targets=["concepts"],
        meta={"expected_files": sorted(all_files)},
    )


def build_layers_folders_query(layer_draft, inv, project_info):
    """Query 3 (Level 1): name/merge SCC layer bands and describe every indexed folder."""
    from lantern.readability import folder_dirs

    paths = sorted(inv)
    dirs = sorted(folder_dirs(paths))
    folder_table = []
    for d in dirs:
        if d == ".":
            direct = [p for p in paths if "/" not in p]
            sub = paths
        else:
            pref = d + "/"
            direct = [p for p in paths if p.startswith(pref) and "/" not in p[len(pref):]]
            sub = [p for p in paths if p.startswith(pref)]
        leads = []
        for p in (direct or sub)[:4]:
            lc = clean_prose((inv[p] or {}).get("leading_comment") or "")[:90]
            leads.append({"path": p, "lead": lc})
        folder_table.append({"path": d, "direct_files": len(direct), "subtree_files": len(sub), "samples": leads})

    payload = {
        "project": project_info,
        "scc_layer_draft": {
            "rule": layer_draft.get("rule"),
            "bands": layer_draft.get("bands"),
            "side": layer_draft.get("side"),
            "external_libraries": sorted((layer_draft.get("external") or {}).keys()),
        },
        "folders": folder_table,
    }
    prompt = (
        "Topological layer draft and folder table:\n"
        + json.dumps(payload, indent=1, sort_keys=True)
        + "\n\nTask:\n"
        "1. Turn the SCC bands into 2 to 8 architectural layers ordered top-to-bottom (order 0 = closest "
        "to user/entry points; largest order = lowest foundation). You may merge adjacent bands if they "
        "share a role, but keep every indexed file in EXACTLY ONE layer. Put test files in a side layer "
        "(side: true). Do NOT include an 'external' layer (Lantern adds the external libraries layer "
        "automatically from the detected includes). Non-side layers must have distinct integer orders.\n"
        "2. Write title, one-sentence summary, and a brief 1 to 2 sentence description for EVERY folder "
        "path in the folders list (exact path strings, including '.')."
    )
    return QuerySpec(
        id="L1:layers_folders",
        kind="layers_folders",
        tier="high",
        system="You write precise architectural layer and folder descriptions for Lantern.\n" + STYLE_RULES,
        prompt=prompt,
        schema=SCHEMA_LAYERS_FOLDERS,
        targets=["layers", "folders"],
        meta={"expected_files": paths, "expected_folders": dirs, "external": layer_draft.get("external") or {}},
    )


def build_cluster_card_query(group, project_info):
    """Map step of hierarchical Level 1: summarize one Louvain/folder cluster into a compact card."""
    payload = {
        "project": project_info,
        "group": {
            "id": group["id"],
            "kind": group["kind"],
            "file_count": group["file_count"],
            "folders": group.get("folders") or [],
            "build_targets": group.get("build_targets") or [],
            "entry_points": group.get("entry_points") or [],
            "top_symbols": group.get("top_symbols") or [],
            "doc_refs": group.get("doc_refs") or [],
            "files": (group.get("files") or [])[:40],
            "outgoing": group.get("outgoing") or [],
            "incoming": group.get("incoming") or [],
        },
    }
    prompt = (
        "Cluster summary input:\n"
        + json.dumps(payload, indent=1, sort_keys=True)
        + "\n\nTask: Summarize this cluster in a short card: keep its exact id, give a 2 to 6 word "
        "functional title, a 1 to 2 sentence plain technical role, and concise inputs/outputs."
    )
    return QuerySpec(
        id=f"L1:card:{group['id']}",
        kind="cluster_card",
        tier="fast",
        system="You summarize code clusters into concise architectural cards for Lantern.\n" + STYLE_RULES,
        prompt=prompt,
        schema=SCHEMA_CLUSTER_CARD,
        targets=["cluster:" + group["id"]],
        meta={"group_id": group["id"]},
    )


def build_file_descriptors_query(batch_id, atom_packets, project_info):
    """Summarizer query (tier='fast' or local model): turn 4-regime file evidence into concise descriptors."""
    payload = {"project": project_info, "atoms": atom_packets}
    prompt = (
        "File atoms with pre-extracted deterministic evidence (small = full text, documented = bounded "
        "comments + signatures + code verification slice, opaque = start/end/stratified slices + calls, "
        "multi_role = caller-cluster breakdown):\n"
        + json.dumps(payload, indent=1, sort_keys=True)
        + "\n\nTask: For EVERY atom_id above, write a concise technical descriptor:\n"
        "1. role: 2 to 4 plain technical sentences stating what this unit does, key inputs/outputs or "
        "invariants, and why it exists (this also serves directly as the file-level note). Write "
        "symbol and type names in plain text rather than wrapping unqualified names in [[...]].\n"
        "2. multi_role: true if the evidence shows unrelated utilities mixed in one file, else false.\n"
        "Return every atom_id verbatim."
    )
    return QuerySpec(
        id=f"L1:desc:{batch_id}",
        kind="file_descriptors",
        tier="fast",
        system="You summarize code files from pre-extracted evidence into crisp technical descriptors.\n" + STYLE_RULES,
        prompt=prompt,
        schema=SCHEMA_FILE_DESCRIPTORS,
        targets=[f"atom:{p['atom_id']}" for p in atom_packets],
        meta={"atom_ids": [p["atom_id"] for p in atom_packets]},
    )


def build_concept_tree_atoms_query(atoms, descriptors, dossier, project_info):
    """Direct Level 1 concept tree using compact integer atom_ids (Louvain clusters are hints, not cages)."""
    atom_rows = []
    for a in atoms:
        aid = a["atom_id"]
        desc = (descriptors or {}).get(aid) or {}
        row = {
            "atom_id": aid,
            "files": a["files"],
            "class": a["class"],
            "build_targets": a["build_targets"],
            "louvain_hints": a["louvain_hints"],
            "top_symbols": a["top_symbols"][:4],
            "doc_mentions": a["doc_mentions"][:3],
        }
        if desc:
            row["role"] = desc.get("role") or ""
            if desc.get("multi_role"):
                row["multi_role"] = True
        elif a.get("leading_comment"):
            row["leading_comment"] = a["leading_comment"]
        atom_rows.append(row)

    payload = {
        "project": project_info,
        "entry_points": dossier.get("entry_points", [])[:15],
        "doc_headings": dossier.get("doc_headings", [])[:20],
        "types_crossing": dossier.get("types_crossing", [])[:15],
        "atoms": atom_rows,
    }
    atom_map = {a["atom_id"]: list(a["files"]) for a in atoms}
    id_list = sorted(atom_map)
    prompt = (
        "Project core file atoms (header+implementation pairs indexed by integer atom_id; louvain_hints are "
        "dependency hints only, you should split mixed clusters by actual subsystem responsibility; test "
        "files are handled separately by Lantern):\n"
        + json.dumps(payload, indent=1, sort_keys=True)
        + "\n\nTask: Design Lantern's conceptual pipeline tree (concepts and flows).\n"
        "Hard rules:\n"
        "1. Create one root concept (parent: null) with id 'system' and kind 'program'.\n"
        "2. Group atoms by domain responsibility and execution pipeline order, not just folders or "
        "raw Louvain clusters. Keep 2 to 9 children per parent and depth at most 4 below root.\n"
        "3. Non-leaf concepts MUST have atom_ids: []. Every integer atom_id listed above "
        f"({id_list[0]}..{id_list[-1]}, {len(id_list)} total) MUST appear in atom_ids of EXACTLY ONE leaf concept.\n"
        "4. Separate benchmarks, CLI tools and helper scripts from core library subsystems.\n"
        "5. Each plain description is 2 to 4 plain technical sentences without folder paths or namespaces.\n"
        "6. Flows connect concept ids that exchange data/control; each label names what passes."
    )
    return QuerySpec(
        id="L1:concept_tree",
        kind="concept_tree_atoms",
        tier="high",
        system="You design clean conceptual abstractions of software systems for Lantern.\n" + STYLE_RULES,
        prompt=prompt,
        schema=SCHEMA_CONCEPT_TREE_ATOMS,
        targets=["concepts"],
        meta={"atom_map": atom_map},
    )


def build_cluster_cards_batch_query(batch_id, cluster_atom_groups, project_info):
    """Map step of hierarchical Level 1: summarize clusters, semantically sub-splitting mixed clusters by atom_ids."""
    payload = {"project": project_info, "clusters": cluster_atom_groups}
    all_aids = [a["atom_id"] for c in cluster_atom_groups for a in c.get("atoms") or []]
    prompt = (
        "Dependency clusters with their member file atoms:\n"
        + json.dumps(payload, indent=1, sort_keys=True)
        + "\n\nTask: Summarize each cluster into one card if all its atoms share one subsystem responsibility, "
        "OR split a cluster into 2 or more sub-cards (with distinct ids like '<cluster_id>-a', "
        "'<cluster_id>-b') whenever it mixes distinct subsystems or distinct module directories with "
        "different responsibilities (for example, benchmarks mixed with library code, or separate "
        "numerical/runtime/data/I/O modules coupled by dependency edges). Keep tightly paired files "
        "of the same subsystem together.\n"
        "Hard rule: EVERY atom_id present in the input clusters MUST appear in atom_ids of EXACTLY ONE "
        "returned card. Each card needs id, 2 to 6 word title, 1 to 2 sentence role, atom_ids, inputs, outputs."
    )
    return QuerySpec(
        id=f"L1:cards:{batch_id}",
        kind="cluster_cards_batch",
        tier="fast",
        system="You summarize and semantically separate code clusters into crisp cards for Lantern.\n" + STYLE_RULES,
        prompt=prompt,
        schema=SCHEMA_CLUSTER_CARDS_BATCH,
        targets=["cluster:" + c["id"] for c in cluster_atom_groups],
        meta={"atom_ids": sorted(all_aids)},
    )


def _compact_card_payload(c):
    """Serialize one enriched card compactly for Pass 2/3 queries."""
    row = {
        "id": c["id"],
        "title": c["title"],
        "role": c["role"],
        "inputs": c.get("inputs") or "",
        "outputs": c.get("outputs") or "",
        "atom_count": len(c.get("atom_ids") or []),
    }
    if c.get("file_count"):
        row["file_count"] = c["file_count"]
    if c.get("languages"):
        row["languages"] = c["languages"]
    if c.get("band") is not None:
        row["band"] = c["band"]
    if c.get("build_targets"):
        row["build_targets"] = c["build_targets"]
    if c.get("entry_points"):
        row["entry_points"] = c["entry_points"]
    if c.get("calls_cards"):
        row["calls_cards"] = c["calls_cards"]
    if c.get("called_by_cards"):
        row["called_by_cards"] = c["called_by_cards"]
    if c.get("crossing_types"):
        row["crossing_types"] = c["crossing_types"]
    if c.get("external_libs"):
        row["external_libs"] = c["external_libs"]
    return row


def build_concept_tree_from_cards_query(cards, dossier, project_info):
    """Reduce step of hierarchical Level 1: organize (possibly sub-split) cards into concepts and flows."""
    payload = {
        "project": project_info,
        "entry_points": dossier.get("entry_points", [])[:15],
        "doc_headings": dossier.get("doc_headings", [])[:20],
        "cards": [_compact_card_payload(c) for c in cards],
    }
    card_atom_map = {c["id"]: list(c.get("atom_ids") or []) for c in cards}
    prompt = (
        "Summarized subsystem cards (each card represents a fixed set of file atoms):\n"
        + json.dumps(payload, indent=1, sort_keys=True)
        + "\n\nTask: Design Lantern's conceptual pipeline tree from these cards.\n"
        "Hard rules:\n"
        "1. Create one root concept (parent: null) with id 'system' and kind 'program'.\n"
        "2. Organize into 4 to 8 high-level domain parent concepts, with distinct functional subsystems "
        "kept as separate leaf concepts underneath them (depth at most 4 below root, 2 to 9 children "
        "per parent). Do not merge distinct modules with different responsibilities into one broad leaf "
        "just to reduce concept count, and avoid creating catch-all 'other' concepts when cards fit a subsystem.\n"
        "3. Non-leaf concepts MUST have group_ids: []. Every card id above MUST appear in "
        "group_ids of EXACTLY ONE leaf concept. Lantern expands group_ids to exact file lists.\n"
        "4. Each plain description is 2 to 4 plain sentences without folder paths or namespaces.\n"
        "5. Flows connect concept ids that exchange data/control; label names the data passed."
    )
    return QuerySpec(
        id="L1:concept_tree_reduce",
        kind="concept_tree_cards",
        tier="high",
        system="You assemble high-level conceptual architectures from subsystem cards for Lantern.\n" + STYLE_RULES,
        prompt=prompt,
        schema=SCHEMA_CONCEPT_TREE_CARDS,
        targets=["concepts"],
        meta={"card_atom_map": card_atom_map},
    )


def build_skeleton_areas_query(query_id, card_lines, max_areas, min_areas, dossier, project_info,
                               parent_context=None):
    """Pass 1 of top-down reduce: define mutually exclusive functional areas from compact card summaries."""
    payload = {
        "project": project_info,
        "entry_points": (dossier.get("entry_points") or [])[:15],
        "doc_headings": (dossier.get("doc_headings") or [])[:20],
        "cards": card_lines,
    }
    if parent_context:
        payload["parent_area"] = {
            "id": parent_context["id"],
            "title": parent_context["title"],
            "plain": parent_context["plain"],
        }
        scope_text = f"the sub-areas inside parent area '{parent_context['title']}'"
    else:
        scope_text = "the top-level architectural areas of the whole codebase"
    prompt = (
        "Compact subsystem card overview:\n"
        + json.dumps(payload, indent=1, sort_keys=True)
        + f"\n\nTask: Define {min_areas} to {max_areas} mutually exclusive functional domain areas "
        f"partitioning {scope_text}.\n"
        "Hard rules:\n"
        f"1. Return between {min_areas} and {max_areas} areas ordered by execution pipeline or architectural tier.\n"
        "2. Group by domain responsibility and data/call flow, not just folder layout. Separate CLI drivers, "
        "benchmarks, and auxiliary scripts from core library subsystems when present.\n"
        "3. Avoid vague catch-all areas like 'misc' or 'other'; every area needs a clear scope.\n"
        "4. For each area return: unique lowercase slug id, 2 to 6 word title, 2 to 4 plain technical sentences "
        "in plain (naming NO folder paths or namespaces and at most 3 file/symbol names), concise 'includes' "
        "criteria, and 'excludes' boundary rules so cards can be classified unambiguously."
    )
    return QuerySpec(
        id=query_id,
        kind="skeleton_areas",
        tier="high",
        system="You design clean top-down software architecture taxonomies for Lantern.\n" + STYLE_RULES,
        prompt=prompt,
        schema=SCHEMA_TOP_AREAS,
        targets=["concepts"],
        meta={"min_areas": min_areas, "max_areas": max_areas},
    )


def build_classify_cards_query(query_id, areas, cards, project_info=None):
    """Pass 2 of top-down reduce: assign each card in one bounded batch to the single best area."""
    area_defs = [
        {
            "id": a["id"],
            "title": a["title"],
            "plain": a["plain"],
            "includes": a.get("includes") or "",
            "excludes": a.get("excludes") or "",
        }
        for a in areas
    ]
    payload = {
        "areas": area_defs,
        "cards": [_compact_card_payload(c) for c in cards],
    }
    if project_info:
        payload["project"] = project_info
    area_ids = [a["id"] for a in areas]
    prompt = (
        "Target areas and subsystem cards to classify:\n"
        + json.dumps(payload, indent=1, sort_keys=True)
        + "\n\nTask: Assign EVERY card_id in 'cards' to the SINGLE best matching area_id from: "
        + ", ".join(area_ids)
        + ".\nHard rules:\n"
        "1. Base the assignment on functional responsibility, call graph neighbors (calls_cards/called_by_cards), "
        "crossing_types, build_targets, and the area includes/excludes rules.\n"
        "2. Return EVERY card_id exactly once. Use 'unassigned' ONLY if a card genuinely matches none of the areas."
    )
    return QuerySpec(
        id=query_id,
        kind="classify_cards",
        tier="fast",
        system="You classify subsystem cards into architectural areas accurately for Lantern.\n" + STYLE_RULES,
        prompt=prompt,
        schema=SCHEMA_CLASSIFY_CARDS,
        targets=[f"card:{c['id']}" for c in cards],
        meta={"card_ids": [c["id"] for c in cards], "area_ids": area_ids},
    )


def build_area_leaves_query(query_id, area, cards, max_leaves=9, max_files=40, project_info=None):
    """Pass 3 of top-down reduce: group one area's cards into flat leaf concepts (<= max_files each)."""
    payload = {
        "area": {"id": area["id"], "title": area["title"], "plain": area["plain"]},
        "cards": [_compact_card_payload(c) for c in cards],
    }
    if project_info:
        payload["project"] = project_info
    total_files = sum(int(c.get("file_count") or len(c.get("atom_ids") or [])) for c in cards)
    min_leaves = 2 if (len(cards) >= 2 and total_files > 12) else 1
    prompt = (
        "Parent area and its assigned subsystem cards:\n"
        + json.dumps(payload, indent=1, sort_keys=True)
        + f"\n\nTask: Organize these {len(cards)} cards ({total_files} total files) into {min_leaves} to "
        f"{max_leaves} flat leaf concepts directly under '{area['title']}'.\n"
        "Hard rules:\n"
        f"1. Keep distinct functional modules as separate leaves; do NOT merge unrelated modules just to "
        f"reduce count, and keep every leaf's combined file_count at most {max_files}.\n"
        "2. EVERY card_id listed above MUST appear in card_ids of EXACTLY ONE leaf. Do not invent or drop card_ids.\n"
        "3. Give each leaf a unique lowercase slug id, a 2 to 6 word title, integer order (0, 1, ...), and "
        "2 to 4 plain technical sentences in plain naming NO folder paths or namespaces and at most 3 file/symbol names."
    )
    return QuerySpec(
        id=query_id,
        kind="area_leaves",
        tier="high",
        system="You group related subsystem cards into cohesive leaf concepts for Lantern.\n" + STYLE_RULES,
        prompt=prompt,
        schema=SCHEMA_AREA_LEAVES,
        targets=[f"area:{area['id']}"],
        meta={
            "card_ids": [c["id"] for c in cards],
            "area_id": area["id"],
            "max_leaves": max_leaves,
            "max_files": max_files,
        },
    )


def build_title_leaves_query(query_id, area, leaf_groups, project_info=None):
    """Pass 3 depth-limit base case: title and describe pre-partitioned leaf card groups."""
    payload = {
        "area": {"id": area["id"], "title": area["title"], "plain": area["plain"]},
        "groups": leaf_groups,
    }
    if project_info:
        payload["project"] = project_info
    prompt = (
        "Pre-partitioned leaf groups inside parent area:\n"
        + json.dumps(payload, indent=1, sort_keys=True)
        + "\n\nTask: For EVERY group_id above, write a unique lowercase slug id, a 2 to 6 word functional title, "
        "an integer order (0, 1, ...), and 2 to 4 plain technical sentences in plain summarizing what the group's "
        "cards compute or provide (naming NO folder paths or namespaces and at most 3 file/symbol names). "
        "Return every group_id verbatim."
    )
    return QuerySpec(
        id=query_id,
        kind="title_leaves",
        tier="fast",
        system="You name and summarize pre-partitioned subsystem leaf groups for Lantern.\n" + STYLE_RULES,
        prompt=prompt,
        schema=SCHEMA_TITLE_LEAVES,
        targets=[f"area:{area['id']}"],
        meta={"group_ids": [g["group_id"] for g in leaf_groups]},
    )


def build_label_flows_query(batch_id, parent_info, concept_summaries, edge_pairs, project_info=None):
    """Pass 4 of top-down reduce: label measured call/include/use traffic edges between concepts."""
    payload = {
        "parent": parent_info,
        "concepts": concept_summaries,
        "measured_edges": edge_pairs,
    }
    if project_info:
        payload["project"] = project_info
    prompt = (
        "Measured dependency edges between concepts (each pair has verified calls, includes, or uses in the index):\n"
        + json.dumps(payload, indent=1, sort_keys=True)
        + "\n\nTask: Return one flow object {from, to, label} for EVERY pair in measured_edges.\n"
        "Hard rules:\n"
        "1. Use the exact concept ids from each pair (you may swap from and to only if data flows opposite "
        "to the call direction, otherwise keep from -> to).\n"
        "2. Each label must be 2 to 8 plain technical words naming the concrete data, types, or control passed "
        "(no folder paths or '/' characters).\n"
        "3. When runpath_entries or runpath_calls are present on an edge, name the runtime execution stage or "
        "data handed off along that entry-point call path."
    )
    return QuerySpec(
        id=f"L1:flows:{batch_id}",
        kind="label_flows",
        tier="fast",
        system="You write concise technical data-flow labels grounded in measured code dependencies for Lantern.\n"
        + STYLE_RULES,
        prompt=prompt,
        schema=SCHEMA_LABEL_FLOWS,
        targets=["flows"],
        meta={"pairs": [(p["from"], p["to"]) for p in edge_pairs]},
    )


def build_layers_bands_query(layer_draft, inv, project_info):
    """Compact Level 1 layers+folders query for large repos: references SCC band ids instead of file lists."""
    from lantern.readability import folder_dirs

    paths = sorted(inv)
    dirs = sorted(folder_dirs(paths))
    folder_table = []
    for d in dirs:
        if d == ".":
            direct = [p for p in paths if "/" not in p]
            sub = paths
        else:
            pref = d + "/"
            direct = [p for p in paths if p.startswith(pref) and "/" not in p[len(pref):]]
            sub = [p for p in paths if p.startswith(pref)]
        samples = [os.path.basename(p) for p in (direct or sub)[:4]]
        folder_table.append({"path": d, "direct_files": len(direct), "subtree_files": len(sub), "samples": samples})

    band_map = {}
    compact_bands = []
    for b in layer_draft.get("bands") or []:
        bid = f"band-{b['order']}"
        band_map[bid] = list(b["members"])
        compact_bands.append({
            "band_id": bid,
            "order": b["order"],
            "file_count": b["file_count"],
            "folders": b.get("folders") or [],
            "modules": b.get("modules") or [],
            "has_entry_points": (b.get("has_entry_points") or [])[:5],
            "uses_bands": b.get("uses_bands") or {},
            "used_by_bands": b.get("used_by_bands") or {},
        })
    for sid, sdata in sorted((layer_draft.get("side") or {}).items()):
        bid = f"side-{sid}"
        band_map[bid] = list(sdata["members"])
        compact_bands.append({
            "band_id": bid,
            "side": True,
            "file_count": len(sdata["members"]),
            "rule": sdata.get("rule") or "",
        })

    payload = {
        "project": project_info,
        "bands": compact_bands,
        "external_libraries": sorted((layer_draft.get("external") or {}).keys()),
        "folders": folder_table,
    }
    prompt = (
        "Compact topological bands and folder table:\n"
        + json.dumps(payload, indent=1, sort_keys=True)
        + "\n\nTask:\n"
        "1. Map EVERY band_id above into EXACTLY ONE architectural layer (merging adjacent bands only when "
        "they share a role; keep distinct architectural tiers separate). Never reorder non-side bands out of "
        "their numeric band-N order (order 0 = top, largest order = lowest foundation). Put side-* bands in "
        "side layers (side: true). Non-side layers must have distinct integer orders. Lantern expands band_ids "
        "to exact file lists and adds the external layer.\n"
        "2. Write title, one-sentence summary, and a brief description for EVERY folder path (including '.')."
    )
    return QuerySpec(
        id="L1:layers_bands_folders",
        kind="layers_bands_folders",
        tier="high",
        system="You write precise architectural layer and folder descriptions for Lantern.\n" + STYLE_RULES,
        prompt=prompt,
        schema=SCHEMA_LAYERS_BANDS_FOLDERS,
        targets=["layers", "folders"],
        meta={"band_map": band_map, "expected_files": paths, "expected_folders": dirs,
              "external": layer_draft.get("external") or {}},
    )


def build_glossary_query(candidates, concepts, project_info):
    """Query 4 (Level 1): curated domain glossary from extracted candidates."""
    bfs_cons = _sort_concepts_bfs(concepts)
    payload = {
        "project": project_info,
        "concept_titles": [{"id": c["id"], "title": c["title"]} for c in bfs_cons[:40]],
        "candidates": candidates,
    }
    prompt = (
        "Candidate domain terms with doc/label evidence:\n"
        + json.dumps(payload, indent=1, sort_keys=True)
        + "\n\nTask: Select the genuinely project-specific or domain-specific terms (skip generic "
        "programming words) and write a glossary.\n"
        "Hard rules:\n"
        "1. Each id is a lowercase slug matching [a-z0-9][a-z0-9_.-]*, unique.\n"
        "2. Each plain definition MUST be strictly ONE plain sentence (no second sentence).\n"
        "3. Use case='exact' for acronyms or words common in ordinary English; 'fold' otherwise.\n"
        "4. No two terms may share the same alias (case-insensitive).\n"
        "5. Keep only technical, algorithmic, mathematical, or architectural domain concepts of the "
        "software itself; omit repository workflow, review-verdict, status, and doc-filename terms."
    )
    return QuerySpec(
        id="L1:glossary",
        kind="glossary",
        tier="fast",
        system="You write one-sentence technical glossary definitions for Lantern.\n" + STYLE_RULES,
        prompt=prompt,
        schema=SCHEMA_GLOSSARY,
        targets=["glossary"],
    )


def build_file_notes_query(batch_id, concept_title, file_packets):
    """Level 2 query: file notes for one batch of files (without full source bodies unless short)."""
    prompt = (
        f"Concept group: {concept_title}\n"
        "Files in this batch:\n"
        + json.dumps(file_packets, indent=1, sort_keys=True)
        + "\n\nTask: For EVERY file path listed above, write a 3 to 5 sentence plain technical note "
        "explaining what the file is responsible for, how it fits its concept and layer, and key "
        "inputs/outputs or invariants. Return every path verbatim."
    )
    return QuerySpec(
        id=f"L2:{batch_id}",
        kind="file_notes",
        tier="fast",
        system="You write file-level technical notes for Lantern.\n" + STYLE_RULES,
        prompt=prompt,
        schema=SCHEMA_FILE_NOTES,
        targets=["file:" + p["path"] for p in file_packets],
        meta={"paths": [p["path"] for p in file_packets]},
    )


def build_file_symbol_notes_query(batch_id, concept_title, file_packets):
    """Level 3 query: file notes + public symbol notes in a single pass per batch."""
    prompt = (
        f"Concept group: {concept_title}\n"
        "Files in this batch (each includes its source lines, callers/callees, math tags and the exact "
        "symbol keys that need notes):\n"
        + json.dumps(file_packets, indent=1, sort_keys=True)
        + "\n\nTask: For EVERY file path listed above:\n"
        "1. Write a 3 to 5 sentence file note (plain) explaining its role, mechanics and boundaries.\n"
        "2. For EVERY symbol key listed in that file's symbols_needed list, write a 1 to 3 sentence "
        "note (plain) stating what it computes or enforces, why it exists and what it hands on. "
        "Include math labels only from math_tags present in the packet.\n"
        "Return exact path strings and exact symbol key strings."
    )
    expected_syms = {p["path"]: [s["key"] for s in p.get("symbols_needed") or []] for p in file_packets}
    return QuerySpec(
        id=f"L3:{batch_id}",
        kind="file_symbol_notes",
        tier="fast",
        system="You write accurate file and public-symbol notes from source code for Lantern.\n" + STYLE_RULES,
        prompt=prompt,
        schema=SCHEMA_FILE_SYMBOL_NOTES,
        targets=["file:" + p["path"] for p in file_packets],
        meta={"paths": [p["path"] for p in file_packets], "expected_symbols": expected_syms},
    )


def build_function_regions_query(batch_id, func_packets):
    """Level 4 query: write titles and explanations for pre-sliced function section tiles."""
    prompt = (
        "Pre-sliced functions (each function has numbered source lines and deterministic candidate "
        "section line ranges that already tile the function with no gaps):\n"
        + json.dumps(func_packets, indent=1, sort_keys=True)
        + "\n\nTask: For EVERY function above:\n"
        "1. Write a short title (2 to 6 words) and 1 to 2 sentence plain summary for the whole function.\n"
        "2. For its sections, keep the EXACT line tiling from start to end of the function (contiguous, "
        "no gaps, no overlaps, at least 2 sections; you should normally keep the proposed section line "
        "ranges unchanged). For each section write kind (section|loop|check|math), a 2 to 6 word title, "
        "and 1 to 2 plain sentences explaining what those lines accomplish and why (never repeat code)."
    )
    return QuerySpec(
        id=f"L4:{batch_id}",
        kind="function_regions",
        tier="fast",
        system="You write concise code-region annotations on pre-sliced function blocks for Lantern.\n" + STYLE_RULES,
        prompt=prompt,
        schema=SCHEMA_FUNCTION_REGIONS,
        targets=[f"region:{fn['path']}:{fn['lines'][0]}-{fn['lines'][1]}" for fn in func_packets],
        meta={"functions": [{"path": fn["path"], "symbol": fn["symbol"], "lines": fn["lines"],
                             "sections": [s["lines"] for s in fn["proposed_sections"]]} for fn in func_packets]},
    )


def build_audit_notes_query(batch_id, items):
    """Optional bounded audit query: check sampled notes against their exact source code."""
    prompt = (
        "Notes to audit against their exact source code:\n"
        + json.dumps(items, indent=1, sort_keys=True)
        + "\n\nTask: For each target, check whether the note's factual claims accurately match the "
        "provided source code. Mark status='ok' with issue='' if accurate, or status='error' with a "
        "concise factual description of what the code actually does."
    )
    return QuerySpec(
        id=f"AUDIT:{batch_id}",
        kind="audit_notes",
        tier="fast",
        system="You audit code documentation strictly against source code for Lantern.\n" + STYLE_RULES,
        prompt=prompt,
        schema=SCHEMA_AUDIT_NOTES,
        targets=[it["target"] for it in items],
    )


def build_repair_prompt(orig_prompt, bad_output, errors, missing_context=None, max_bad_chars=48000):
    """Single bounded repair prompt listing exact validation failures and preserving missing items."""
    err_lines = "\n".join(f"- {e}" for e in errors[:40])
    bad_json = json.dumps(bad_output, indent=1, ensure_ascii=False)
    if len(bad_json) > max_bad_chars:
        bad_json = bad_json[:max_bad_chars] + "\n...[truncated]"
    missing_block = ""
    if missing_context:
        missing_block = (
            "\n\nExact missing items that must be included in the repaired response:\n"
            + json.dumps(missing_context, indent=1, ensure_ascii=False)
        )
    # Keep task tail instructions + head context if original prompt is long
    if len(orig_prompt) <= 12000:
        reminder = orig_prompt
    else:
        reminder = orig_prompt[:6000] + "\n...[middle omitted]...\n" + orig_prompt[-4000:]
    return (
        "Your previous JSON response failed mechanical validation:\n"
        f"{err_lines}\n\n"
        "Previous response:\n"
        f"{bad_json}"
        f"{missing_block}\n\n"
        "Original task reminder (fix ONLY the validation errors above while keeping all valid content):\n"
        + reminder
    )
