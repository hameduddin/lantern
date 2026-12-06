"""Plain-English rewrite pass over Lantern knowledge prose.

Rewrites human-facing prose across a knowledge directory (project.json,
concepts.json, layers.json, folders.json, glossary.json, and files/*.json)
into clear, direct plain English while strictly preserving [[...]] citations,
$...$/$$...$$ math spans, human-reviewed items, and staleness provenance.
"""

import concurrent.futures
import datetime
import hashlib
import json
import os
import re
import threading
import time
from collections import Counter
from dataclasses import dataclass

from lantern import knowledge as K
from lantern.config import Config, resolve_config
from lantern.generate.llm import LLMError, ResponseCache, make_backend
from lantern.generate.settings import resolve_generate_settings
from lantern.globs import match_any

VERSION = "1"
CIT_RE = re.compile(r"\[\[([^\[\]]+?)\]\]")
MATH_RE = re.compile(r"\$\$.+?\$\$|\$[^$]+\$", re.DOTALL)
ALPHA_WORD_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]{2,}(?![A-Za-z0-9_])")
MULTI_SENTENCE_RE = re.compile(r"[.!?][\"')]*\s+[A-Z]")
DASH_TRANS = str.maketrans({0x2014: "-", 0x2013: "-"})

CATEGORY_ORDER = (
    "project",
    "concepts",
    "layers",
    "folders",
    "glossary",
    "files",
    "symbols",
    "regions",
)
KNOWN_CATEGORIES = frozenset(CATEGORY_ORDER) | frozenset(("flows",))
STRUCTURAL_REGION_KINDS = frozenset(("preamble", "using"))
SKIP_REASONS = ("reviewed", "already_plain", "trivial", "filtered")

PLAIN_SCHEMA = {
    "type": "object",
    "required": ["items"],
    "additionalProperties": False,
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["id", "text"],
                "additionalProperties": False,
                "properties": {
                    "id": {"type": "string"},
                    "text": {"type": "string"},
                },
            },
        },
    },
}

SYSTEM_PROMPT = (
    "You rewrite technical codebase notes into clear, natural, direct plain English "
    "for an engineer who is unfamiliar with the codebase.\n"
    "Rules:\n"
    "1. Remove raw doc-comment markers, markdown noise, Doxygen/Javadoc tags, "
    "telegraphic fragments, and unnecessary jargon.\n"
    "2. Never use analogies or metaphors.\n"
    "3. Never use em dashes or en dashes (use commas, colons, parentheses, or plain hyphens).\n"
    "4. Preserve every [[...]] citation token verbatim (exact text, spelling, and count; "
    "do not add, remove, or alter any [[...]] token).\n"
    "5. Preserve every $...$ and $$...$$ math expression verbatim (exact text, delimiters, and count; "
    "do not add, remove, or alter any math expression).\n"
    "6. Preserve technical accuracy and stay concise (1 to 3 clear sentences; "
    "glossary entries must be strictly one sentence; flow labels must stay a concise phrase).\n"
    "7. Return strictly valid JSON matching the schema with every input id preserved."
)


@dataclass
class _Candidate:
    file_rel: str
    category: str
    subkind: str
    item: dict
    field: str
    multi_field: bool
    context: str
    source_path: str | None
    original: str


@dataclass
class _Batch:
    batch_id: str
    category: str
    candidates: list
    system: str
    prompt: str
    est_tokens: int
    cache_key: str


def _sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _tokens(text):
    return len(text) // 4


def _sanitize_dashes(text):
    return text.translate(DASH_TRANS)


def _parse_only(only):
    """Parse --only into (match_all, category_set, glob_list)."""
    if not only or not str(only).strip():
        return True, set(), []
    cats = set()
    globs = []
    for raw in str(only).split(","):
        tok = raw.strip()
        if not tok:
            continue
        low = tok.lower()
        if low == "all":
            return True, set(), []
        if low in KNOWN_CATEGORIES:
            cats.add(low)
        else:
            globs.append(tok)
    if not cats and not globs:
        return True, set(), []
    return False, cats, globs


def _matches_only(cand, match_all, categories, globs):
    if match_all:
        return True
    if cand.category in categories:
        return True
    if cand.subkind == "flow" and "flows" in categories:
        return True
    return bool(globs and cand.source_path and match_any(cand.source_path, globs))


def _is_reviewed(item):
    prov = item.get(K.PROV)
    return isinstance(prov, dict) and bool(prov.get("reviewed"))


def _is_already_plain(item, field, cur_sha):
    prov = item.get(K.PROV)
    if not isinstance(prov, dict):
        return False
    pp = prov.get("plain_pass")
    if not isinstance(pp, dict):
        return False
    fields_map = pp.get("fields")
    if isinstance(fields_map, dict) and field in fields_map:
        finfo = fields_map[field]
        return isinstance(finfo, dict) and finfo.get("output_sha256") == cur_sha
    return pp.get("output_sha256") == cur_sha


def _is_trivial(text, subkind, item):
    if not isinstance(text, str):
        return True
    stripped = text.strip()
    if not stripped:
        return True
    if len(re.sub(r"\s+", "", stripped)) < 12:
        return True
    if subkind == "region":
        rkind = str(item.get("kind") or "").lower()
        if rkind in STRUCTURAL_REGION_KINDS and len(stripped.split()) <= 6:
            return True
    prose_only = MATH_RE.sub(" ", CIT_RE.sub(" ", stripped))
    if not ALPHA_WORD_RE.search(prose_only):
        return True
    return len(ALPHA_WORD_RE.findall(stripped)) < 3


def validate_rewrite(original, rewritten, category=""):
    """Validate one rewritten prose string against its original.

    Returns (cleaned_text, None) on acceptance, or (None, reason) on rejection.
    """
    if not isinstance(rewritten, str):
        return None, "non-string"
    cleaned = _sanitize_dashes(rewritten).strip()
    if not cleaned:
        return None, "empty"
    if len(cleaned) > max(600, 3 * len(original)):
        return None, "bloated"
    if Counter(CIT_RE.findall(cleaned)) != Counter(CIT_RE.findall(original)):
        return None, "citation-mismatch"
    if Counter(MATH_RE.findall(cleaned)) != Counter(MATH_RE.findall(original)):
        return None, "math-mismatch"
    if category == "glossary" and MULTI_SENTENCE_RE.search(cleaned):
        return None, "glossary-multi-sentence"
    return cleaned, None


def _load_knowledge_parts(knowledge_dir):
    if not knowledge_dir or not os.path.isdir(knowledge_dir):
        raise ValueError(f"knowledge directory does not exist: {knowledge_dir!r}")
    parts = K.read_dir(knowledge_dir)
    for extra in ("folders.json", "glossary.json"):
        p = os.path.join(knowledge_dir, extra)
        if os.path.isfile(p):
            with open(p, encoding="utf-8") as f:
                parts[extra] = json.load(f)
    return parts


def _collect_targets(parts):
    """Collect all human-facing prose fields in deterministic order."""
    out = []

    # project.json
    pdoc = parts.get("project.json")
    if isinstance(pdoc, dict):
        proj = pdoc.get("project")
        if isinstance(proj, dict):
            title = str(proj.get("title") or "overview")
            has_summary = isinstance(proj.get("summary"), str) and bool(proj["summary"].strip())
            if "plain" in proj and (proj["plain"] is None or isinstance(proj["plain"], str)):
                out.append(_Candidate(
                    file_rel="project.json",
                    category="project",
                    subkind="project",
                    item=proj,
                    field="plain",
                    multi_field=has_summary,
                    context=f"project ({title})",
                    source_path=None,
                    original=proj["plain"] or "",
                ))
            if has_summary:
                out.append(_Candidate(
                    file_rel="project.json",
                    category="project",
                    subkind="project",
                    item=proj,
                    field="summary",
                    multi_field=True,
                    context=f"project summary ({title})",
                    source_path=None,
                    original=proj["summary"],
                ))
        loose_syms = pdoc.get("symbols")
        if isinstance(loose_syms, dict):
            for key in sorted(loose_syms):
                entry = loose_syms[key]
                if isinstance(entry, dict) and "plain" in entry and (
                    entry["plain"] is None or isinstance(entry["plain"], str)
                ):
                    out.append(_Candidate(
                        file_rel="project.json",
                        category="symbols",
                        subkind="symbol",
                        item=entry,
                        field="plain",
                        multi_field=False,
                        context=f"symbol:{key}",
                        source_path=K.symbol_file(key, entry),
                        original=entry["plain"] or "",
                    ))

    # concepts.json
    cdoc = parts.get("concepts.json")
    if isinstance(cdoc, dict):
        for c in cdoc.get("concepts") or []:
            if isinstance(c, dict) and "plain" in c and (c["plain"] is None or isinstance(c["plain"], str)):
                cid = str(c.get("id") or "")
                ctitle = str(c.get("title") or "")
                ctx = f"concept:{cid} ({ctitle})" if ctitle else f"concept:{cid}"
                out.append(_Candidate(
                    file_rel="concepts.json",
                    category="concepts",
                    subkind="concept",
                    item=c,
                    field="plain",
                    multi_field=False,
                    context=ctx,
                    source_path=None,
                    original=c["plain"] or "",
                ))
        for fl in cdoc.get("flows") or []:
            if isinstance(fl, dict) and isinstance(fl.get("label"), str) and fl["label"].strip():
                out.append(_Candidate(
                    file_rel="concepts.json",
                    category="concepts",
                    subkind="flow",
                    item=fl,
                    field="label",
                    multi_field=False,
                    context=f"flow:{fl.get('from') or ''}->{fl.get('to') or ''}",
                    source_path=None,
                    original=fl["label"],
                ))

    # layers.json
    ldoc = parts.get("layers.json")
    if isinstance(ldoc, dict):
        for lay in ldoc.get("layers") or []:
            if isinstance(lay, dict) and "plain" in lay and (lay["plain"] is None or isinstance(lay["plain"], str)):
                lid = str(lay.get("id") or "")
                ltitle = str(lay.get("title") or "")
                ctx = f"layer:{lid} ({ltitle})" if ltitle else f"layer:{lid}"
                out.append(_Candidate(
                    file_rel="layers.json",
                    category="layers",
                    subkind="layer",
                    item=lay,
                    field="plain",
                    multi_field=False,
                    context=ctx,
                    source_path=None,
                    original=lay["plain"] or "",
                ))

    # folders.json
    fdoc = parts.get("folders.json")
    if isinstance(fdoc, dict):
        for fld in fdoc.get("folders") or []:
            if not isinstance(fld, dict):
                continue
            fpath = str(fld.get("path") or "")
            ftitle = str(fld.get("title") or fpath)
            for field_name in ("summary", "description"):
                if field_name in fld and (fld[field_name] is None or isinstance(fld[field_name], str)):
                    out.append(_Candidate(
                        file_rel="folders.json",
                        category="folders",
                        subkind="folder",
                        item=fld,
                        field=field_name,
                        multi_field=True,
                        context=f"folder {field_name}:{fpath} ({ftitle})",
                        source_path=None,
                        original=fld[field_name] or "",
                    ))

    # glossary.json
    gdoc = parts.get("glossary.json")
    if isinstance(gdoc, dict):
        entries = gdoc.get("terms")
        if not isinstance(entries, list):
            entries = gdoc.get("entries") or []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            field_name = "plain" if "plain" in entry else ("definition" if "definition" in entry else None)
            if field_name is None:
                continue
            val = entry[field_name]
            if val is not None and not isinstance(val, str):
                continue
            tname = str(entry.get("term") or entry.get("id") or "")
            out.append(_Candidate(
                file_rel="glossary.json",
                category="glossary",
                subkind="glossary",
                item=entry,
                field=field_name,
                multi_field=False,
                context=f"glossary:{tname}",
                source_path=None,
                original=val or "",
            ))

    # files/<path>.json
    file_rels = sorted(rel for rel in parts if rel.startswith("files/") and rel.endswith(".json"))
    for rel in file_rels:
        doc = parts[rel]
        if not isinstance(doc, dict):
            continue
        path = doc.get("path") or rel[len("files/"):-len(".json")]

        note = doc.get("note")
        if isinstance(note, dict) and "plain" in note and (note["plain"] is None or isinstance(note["plain"], str)):
            out.append(_Candidate(
                file_rel=rel,
                category="files",
                subkind="file",
                item=note,
                field="plain",
                multi_field=False,
                context=f"file:{path}",
                source_path=path,
                original=note["plain"] or "",
            ))

        syms = doc.get("symbols")
        if isinstance(syms, dict):
            for key in sorted(syms):
                entry = syms[key]
                if isinstance(entry, dict) and "plain" in entry and (
                    entry["plain"] is None or isinstance(entry["plain"], str)
                ):
                    out.append(_Candidate(
                        file_rel=rel,
                        category="symbols",
                        subkind="symbol",
                        item=entry,
                        field="plain",
                        multi_field=False,
                        context=f"symbol:{key}",
                        source_path=path,
                        original=entry["plain"] or "",
                    ))

        regs = doc.get("regions")
        if isinstance(regs, list):
            for reg in regs:
                if isinstance(reg, dict) and "plain" in reg and (
                    reg["plain"] is None or isinstance(reg["plain"], str)
                ):
                    rkind = str(reg.get("kind") or "")
                    rtitle = str(reg.get("title") or "")[:60]
                    out.append(_Candidate(
                        file_rel=rel,
                        category="regions",
                        subkind="region",
                        item=reg,
                        field="plain",
                        multi_field=False,
                        context=f"region:{path}:{rkind}:{rtitle}",
                        source_path=path,
                        original=reg["plain"] or "",
                    ))

    return out


def _build_batch_prompt(category, entries):
    extra_hint = ""
    if category == "glossary":
        extra_hint = " Each glossary definition MUST be strictly a single sentence."
    elif category == "concepts":
        extra_hint = " Keep flow labels as concise phrases and concept notes to 1 to 3 sentences."
    return (
        f"Category: {category}\n"
        f"Rewrite each item below into clear, natural plain English.{extra_hint}\n"
        "Preserve every [[...]] citation and every $...$ or $$...$$ math span verbatim.\n"
        "Items:\n"
        + json.dumps(entries, indent=1, ensure_ascii=False)
    )


def _pack_batches(candidates, batch_tokens, max_items_per_batch, cache, backend_name, model_name):
    by_cat = {cat: [] for cat in CATEGORY_ORDER}
    for cand in candidates:
        by_cat.setdefault(cand.category, []).append(cand)

    batches = []
    sys_toks = _tokens(SYSTEM_PROMPT)
    max_toks = max(256, int(batch_tokens or 8000))
    max_items = max(1, int(max_items_per_batch or 40))

    for cat in CATEGORY_ORDER:
        items = by_cat.get(cat) or []
        if not items:
            continue
        base_toks = sys_toks + _tokens(_build_batch_prompt(cat, []))
        cur_cands = []
        cur_entries = []
        cur_toks = base_toks
        bidx = 0

        def _make_batch(cat_name, idx_num, cands, entries):
            prompt = _build_batch_prompt(cat_name, entries)
            ckey = cache.key_for("plain_rewrite", SYSTEM_PROMPT, prompt, PLAIN_SCHEMA, backend_name, model_name)
            return _Batch(
                batch_id=f"{cat_name}-{idx_num:03d}",
                category=cat_name,
                candidates=cands,
                system=SYSTEM_PROMPT,
                prompt=prompt,
                est_tokens=sys_toks + _tokens(prompt),
                cache_key=ckey,
            )

        for cand in items:
            probe_entry = {
                "id": str(len(cur_entries)),
                "context": cand.context,
                "text": cand.original,
            }
            item_toks = _tokens(json.dumps(probe_entry, ensure_ascii=False))
            if cur_cands and (len(cur_cands) >= max_items or cur_toks + item_toks > max_toks):
                bidx += 1
                batches.append(_make_batch(cat, bidx, cur_cands, cur_entries))
                cur_cands = []
                cur_entries = []
                cur_toks = base_toks
            entry = {
                "id": str(len(cur_entries)),
                "context": cand.context,
                "text": cand.original,
            }
            cur_cands.append(cand)
            cur_entries.append(entry)
            cur_toks += _tokens(json.dumps(entry, ensure_ascii=False))

        if cur_cands:
            bidx += 1
            batches.append(_make_batch(cat, bidx, cur_cands, cur_entries))

    return batches


def _extract_batch_map(data):
    """Extract {id_str: text} from a model response matching PLAIN_SCHEMA."""
    if not isinstance(data, dict):
        return {}
    raw_items = data.get("items")
    out = {}
    if isinstance(raw_items, list):
        for entry in raw_items:
            if isinstance(entry, dict) and "id" in entry and "text" in entry:
                key = str(entry["id"])
                if key not in out:
                    out[key] = entry["text"]
    elif isinstance(raw_items, dict):
        for k, v in raw_items.items():
            out[str(k)] = v
    return out


def _stamp_plain_pass(cand, orig_sha, new_sha, model_used, today):
    prov = cand.item.setdefault(K.PROV, {})
    if not isinstance(prov, dict):
        prov = {}
        cand.item[K.PROV] = prov
    pp = prov.get("plain_pass")
    if not isinstance(pp, dict):
        pp = {}
        prov["plain_pass"] = pp
    pp["model"] = model_used
    pp["version"] = VERSION
    pp["date"] = today
    if cand.multi_field:
        fields_map = pp.get("fields")
        if not isinstance(fields_map, dict):
            fields_map = {}
            pp["fields"] = fields_map
        fields_map[cand.field] = {"input_sha256": orig_sha, "output_sha256": new_sha}
        if cand.field in ("plain", "summary") or "output_sha256" not in pp:
            pp["input_sha256"] = orig_sha
            pp["output_sha256"] = new_sha
    else:
        pp["input_sha256"] = orig_sha
        pp["output_sha256"] = new_sha


def _write_json_atomic(path, value):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(K.dumps(value))
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise


def _format_skipped(skipped):
    parts = [f"{k}={skipped[k]}" for k in SKIP_REASONS if skipped.get(k)]
    return ", ".join(parts) if parts else "none"


def run_plain(
    knowledge_dir,
    backend_name="claude-cli",
    model=None,
    cmd=None,
    base_url=None,
    api_key_env=None,
    cache_dir=None,
    workers=4,
    only=None,
    dry_run=False,
    batch_tokens=8000,
    max_items_per_batch=40,
    timeout=240,
    config=None,
    log=print,
    backend=None,
) -> dict:
    """Rewrite human-facing prose in knowledge_dir into clear plain English.

    Preserves reviewed items, staleness provenance, [[...]] citations, and math spans.
    """
    parts = _load_knowledge_parts(knowledge_dir)

    cfg = config if isinstance(config, Config) else resolve_config(config, knowledge=knowledge_dir)
    gs = resolve_generate_settings(cfg)
    max_tokens = int(gs["llm_max_tokens"])

    if backend is None:
        backend = make_backend(
            backend_name,
            model_fast=model,
            cmd=cmd,
            base_url=base_url,
            api_key_env=api_key_env,
            timeout=int(timeout or 240),
            max_tokens=max_tokens,
        )
    if backend is None:
        raise LLMError("plain-English pass requires an LLM backend (got 'none')")

    resolved_cache_dir = cache_dir or os.path.join(
        os.path.dirname(os.path.abspath(knowledge_dir)), ".lantern-cache", "llm"
    )
    cache = ResponseCache(resolved_cache_dir)

    match_all, only_cats, only_globs = _parse_only(only)
    all_targets = _collect_targets(parts)

    skipped = {reason: 0 for reason in SKIP_REASONS}
    eligible = []
    for cand in all_targets:
        if not _matches_only(cand, match_all, only_cats, only_globs):
            skipped["filtered"] += 1
            continue
        if _is_reviewed(cand.item):
            skipped["reviewed"] += 1
            continue
        cur_sha = _sha256(cand.original)
        if _is_already_plain(cand.item, cand.field, cur_sha):
            skipped["already_plain"] += 1
            continue
        if _is_trivial(cand.original, cand.subkind, cand.item):
            skipped["trivial"] += 1
            continue
        eligible.append(cand)

    model_id = backend.model_for("fast") or ""
    batch_list = _pack_batches(
        eligible,
        batch_tokens=batch_tokens,
        max_items_per_batch=max_items_per_batch,
        cache=cache,
        backend_name=backend.name,
        model_name=model_id,
    )
    est_input_tokens = sum(b.est_tokens for b in batch_list)
    cached_plan = sum(1 for b in batch_list if cache.has(b.cache_key))

    if dry_run:
        if log:
            log(
                f"plain plan: {len(eligible)} candidates in {len(batch_list)} batches "
                f"({cached_plan} cached, {len(batch_list) - cached_plan} to run), "
                f"est {est_input_tokens:,} input tokens "
                f"[backend={backend.name}, model={model_id or 'default'}]"
            )
            log(f"  skipped: {_format_skipped(skipped)}")
        return {
            "candidates": len(eligible),
            "rewritten": 0,
            "skipped": skipped,
            "rejected": 0,
            "batches": len(batch_list),
            "cached_batches": cached_plan,
            "est_input_tokens": est_input_tokens,
            "dry_run": True,
        }

    if not batch_list:
        if log:
            log(f"plain: 0 candidates (skipped: {_format_skipped(skipped)})")
        return {
            "candidates": 0,
            "rewritten": 0,
            "skipped": skipped,
            "rejected": 0,
            "batches": 0,
            "cached_batches": 0,
            "est_input_tokens": 0,
            "dry_run": False,
        }

    cache_lock = threading.Lock()
    t_start = time.monotonic()

    def _run_one(batch):
        cached = cache.get(batch.cache_key)
        if isinstance(cached, dict) and isinstance(cached.get("result"), dict):
            return batch, cached["result"], cached.get("usage") or {}, True
        data, usage = backend.call(batch.system, batch.prompt, PLAIN_SCHEMA, tier="fast")
        if isinstance(data, dict) and "items" in data:
            with cache_lock:
                cache.put(batch.cache_key, data, usage or {})
        return batch, data, usage or {}, False

    max_workers = max(1, int(workers or 1))
    batch_results = []
    if max_workers > 1 and len(batch_list) > 1:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as ex:
            futs = [ex.submit(_run_one, b) for b in batch_list]
            for fut in futs:
                batch_results.append(fut.result())
    else:
        for b in batch_list:
            batch_results.append(_run_one(b))

    today = datetime.date.today().isoformat()
    rewritten = 0
    rejected = 0
    cached_batches = 0
    dirty_files = set()

    for batch, data, usage, was_cached in batch_results:
        if was_cached:
            cached_batches += 1
        by_id = _extract_batch_map(data)
        model_used = (usage or {}).get("model") or model_id or backend.name
        for idx, cand in enumerate(batch.candidates):
            raw_new = by_id.get(str(idx))
            cleaned, _ = validate_rewrite(cand.original, raw_new, category=cand.category)
            if cleaned is None:
                rejected += 1
                continue
            orig_sha = _sha256(cand.original)
            new_sha = _sha256(cleaned)
            cand.item[cand.field] = cleaned
            _stamp_plain_pass(cand, orig_sha, new_sha, model_used, today)
            dirty_files.add(cand.file_rel)
            rewritten += 1

    for rel in sorted(dirty_files):
        _write_json_atomic(os.path.join(knowledge_dir, rel), parts[rel])

    elapsed = time.monotonic() - t_start
    if log:
        log(
            f"plain done: {rewritten}/{len(eligible)} rewritten, {rejected} rejected, "
            f"{len(dirty_files)} files updated in {elapsed:.1f}s "
            f"({len(batch_list)} batches, {cached_batches} cached; skipped: {_format_skipped(skipped)})"
        )

    return {
        "candidates": len(eligible),
        "rewritten": rewritten,
        "skipped": skipped,
        "rejected": rejected,
        "batches": len(batch_list),
        "cached_batches": cached_batches,
        "est_input_tokens": est_input_tokens,
        "dry_run": False,
    }
