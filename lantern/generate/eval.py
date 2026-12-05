"""Generic clustering evaluation metrics (MoJoFM and Adjusted Rand Index) for concept trees.

Compares a generated concept grouping (leaf concepts -> member files) against a reference
grouping (e.g. hand-labelled groups or folder baseline) on their shared files. Pure stdlib.
"""

from math import comb


def _bipartite_max_matching(left_adj):
    """Exact maximum cardinality bipartite matching via DFS augmenting paths."""
    match_r = {}

    def dfs(u, seen):
        for v in sorted(left_adj.get(u, ())):
            if v in seen:
                continue
            seen.add(v)
            if v not in match_r or dfs(match_r[v], seen):
                match_r[v] = u
                return True
        return False

    for u in sorted(left_adj):
        dfs(u, set())
    return len(match_r)


def adjusted_rand_index(pred, ref):
    """Adjusted Rand Index (ARI) between two {item: group_id} mappings over their shared keys.

    Returns float in [-1.0, 1.0] (1.0 = exact match, 0.0 = random agreement).
    """
    common = sorted(set(pred) & set(ref))
    n = len(common)
    if n < 2:
        return 1.0 if n == 1 else 0.0

    table = {}
    row_sums = {}
    col_sums = {}
    for item in common:
        a, b = pred[item], ref[item]
        table[(a, b)] = table.get((a, b), 0) + 1
        row_sums[a] = row_sums.get(a, 0) + 1
        col_sums[b] = col_sums.get(b, 0) + 1

    index = sum(comb(v, 2) for v in table.values())
    sum_a = sum(comb(v, 2) for v in row_sums.values())
    sum_b = sum(comb(v, 2) for v in col_sums.values())
    total_pairs = comb(n, 2)
    expected = (sum_a * sum_b) / total_pairs if total_pairs else 0.0
    max_index = 0.5 * (sum_a + sum_b)
    denom = max_index - expected
    if abs(denom) < 1e-12:
        return 1.0 if abs(index - expected) < 1e-12 else 0.0
    return (index - expected) / denom


def mojofm(pred, ref):
    """MoJoFM score in [0.0, 100.0] (Wen & Tzerpos, IWPC 2004) between {item: group_id} mappings.

    Measures minimum Move + Join operations to transform pred into ref, normalized by the
    maximum possible operations for ref. 100.0 means identical partitions.
    """
    common = sorted(set(pred) & set(ref))
    n = len(common)
    if n == 0:
        return 0.0

    # Group items by pred cluster and ref cluster
    clusters_a = {}
    clusters_b = {}
    for item in common:
        clusters_a.setdefault(pred[item], []).append(item)
        clusters_b.setdefault(ref[item], []).append(item)

    if len(clusters_b) >= n:
        # Reference has all singletons: max_mno is 0 unless pred merges them
        return 100.0 if len(clusters_a) == n else 0.0

    # For each pred cluster A_i, find its max-overlap ref clusters B_j
    left_adj = {}
    max_overlap_sum = 0
    for ca, items in clusters_a.items():
        counts = {}
        for item in items:
            cb = ref[item]
            counts[cb] = counts.get(cb, 0) + 1
        best = max(counts.values())
        max_overlap_sum += best
        left_adj[ca] = [cb for cb, c in counts.items() if c == best]

    g_match = _bipartite_max_matching(left_adj)
    moves = n - max_overlap_sum
    joins = len(clusters_a) - g_match
    mno = moves + joins
    max_mno = n - len(clusters_b)
    if max_mno <= 0:
        return 100.0 if mno == 0 else 0.0
    return max(0.0, min(100.0, (1.0 - mno / max_mno) * 100.0))


def concepts_to_map(concepts):
    """Extract {file_path: leaf_concept_id} from a concepts.json list."""
    out = {}
    for c in concepts or []:
        cid = c.get("id")
        for m in c.get("members") or []:
            out[m] = cid
    return out


def score_concepts(concepts, ref_map):
    """Score a concepts list against a reference {path: group_id} mapping."""
    pred = concepts_to_map(concepts)
    common = sorted(set(pred) & set(ref_map))
    return {
        "shared_files": len(common),
        "pred_groups": len(set(pred[f] for f in common)),
        "ref_groups": len(set(ref_map[f] for f in common)),
        "mojofm": round(mojofm(pred, ref_map), 2),
        "ari": round(adjusted_rand_index(pred, ref_map), 4),
    }
