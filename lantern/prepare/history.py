"""history/: the commits (hash, date, message), mass commits marked, and per file its commits without
mass commits, with the records and documents that name the file."""

import os

from lantern.prepare.util import git, write_json, write_jsonl

SEP = "\x1e"
FS = "\x1f"


def collect(repo, tracked, s):
    """Parse git log once. Returns commits, per-file commit lists, first and last dates per file,
    and which files differ from HEAD."""
    out = git(repo, "log", "--no-renames", "--name-only", "--format=" + SEP + "%H" + FS + "%aI" + FS + "%P" + FS
              + "%s" + FS + "%b" + FS)
    commits = []
    if out:
        for chunk in out.split(SEP)[1:]:
            parts = chunk.split(FS)
            if len(parts) < 6:
                continue
            h, date, parents, subject, body, rest = parts[:6]
            files = sorted({x.strip() for x in rest.split("\n") if x.strip()})
            commits.append({"hash": h, "date": date, "merge": len(parents.split()) > 1, "subject": subject.strip(),
                            "body": body.strip()[:4000], "files": files})
    n_tracked = max(1, len(tracked))
    limit = max(int(s["mass_commit_files"]), int(s["mass_commit_fraction"] * n_tracked))
    per_file, dates = {}, {}
    for c in commits:
        c["mass"] = len(c["files"]) > limit
        for p in c["files"]:
            d = dates.setdefault(p, {"first": c["date"][:10], "last": c["date"][:10]})
            d["first"] = min(d["first"], c["date"][:10])
            d["last"] = max(d["last"], c["date"][:10])
            if not c["mass"]:
                per_file.setdefault(p, []).append(c)
    status = git(repo, "status", "--porcelain", "-z", "--untracked-files=no") or ""
    modified = {}
    for item in status.split("\0"):
        if len(item) > 3:
            modified[item[3:]] = item[:2].strip()
    committed = set((git(repo, "ls-files", "-z") or "").split("\0")) - {""}
    shallow = (git(repo, "rev-parse", "--is-shallow-repository") or "").strip() == "true"
    return {"commits": commits, "per_file": per_file, "file_dates": dates, "modified": modified,
            "committed": committed, "mass_limit": limit, "shallow": shallow}


def write(out_dir, h, docs, tracked, log):
    d = os.path.join(out_dir, "history")
    rows = [{"hash": c["hash"], "date": c["date"], "merge": c["merge"], "mass": c["mass"], "subject": c["subject"],
             "body": c["body"], "files": len(c["files"])} for c in h["commits"]]
    write_jsonl(os.path.join(d, "commits.jsonl"), rows)
    named_by_rec, named_by_doc = {}, {}
    for r in docs["records"]:
        for p in r["files"]:
            named_by_rec.setdefault(p, set()).add(r["id"])
    for m in docs["mentions"]:
        if m["kind"] == "path" and m["target"]:
            named_by_doc.setdefault(m["target"], set()).add(m["doc"])
    # a folder named by a document counts for the files under it, as documents_of_folder
    folder_docs = {k: v for k, v in named_by_doc.items() if k not in set(tracked)}
    files = {}
    for p in tracked:
        cs = h["per_file"].get(p, [])
        fd = sorted({doc for f, ds in folder_docs.items() if p.startswith(f + "/") for doc in ds})
        files[p] = {
            "commits": [{"hash": c["hash"][:12], "date": c["date"][:10], "subject": c["subject"]} for c in cs],
            "first": h["file_dates"].get(p, {}).get("first"), "last": h["file_dates"].get(p, {}).get("last"),
            "mass_commits": sum(1 for c in h["commits"] if c["mass"] and p in c["files"]),
            "records": sorted(named_by_rec.get(p, ())),
            "documents": sorted(named_by_doc.get(p, ())),
            "documents_of_folder": fd,
            "modified": h["modified"].get(p),
        }
    write_json(os.path.join(d, "files.json"), files)
    write_json(os.path.join(d, "summary.json"), {
        "commits": len(rows), "merges": sum(r["merge"] for r in rows), "mass_commits": sum(r["mass"] for r in rows),
        "mass_rule": f"a commit touching more than {h['mass_limit']} files",
        "shallow": h["shallow"],
        "first": min((r["date"] for r in rows), default=None), "last": max((r["date"] for r in rows), default=None),
        "renames": "not followed (git log --no-renames): a renamed file's history starts at the rename",
        "merge_files": "merge commits list no files; their changes are in the merged commits",
    })
    log(f"history: {len(rows)} commits, {sum(r['mass'] for r in rows)} mass (more than {h['mass_limit']} files)"
        + (", shallow clone" if h["shallow"] else ""))
    return files
