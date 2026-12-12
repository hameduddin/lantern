"""'lantern build': write one self-contained HTML file that explains a code base by levels.

Input: a knowledge database (lantern build-db), which holds the index, the conceptual layers and
plain explanations (the knowledge files), and the LaTeX notes whose equation labels the code cites
in a comment tag ([math] code_tag; none by default). Nothing else is read. Output: one HTML file with inline CSS, JS and SVG.

Diagrams are laid out here with Graphviz 'dot'; equations are rendered here with latex and
dvisvgm. Either tool may be missing: the page then lists nodes and links instead of drawing them,
or shows the LaTeX source of an equation. Nothing in the page touches the network.
"""

import hashlib
import html
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

from lantern.server import Store

VIEWER = os.path.join(os.path.dirname(__file__), "viewer")
LINK_KINDS = ("calls", "uses", "inherits", "overrides")
UNPLACED = "_unplaced"
UNLAYERED = "_unlayered"
INCLUDE = re.compile(r'^[ \t]*#[ \t]*include[ \t]*[<"]([^>"]+)[>"]', re.M)
def code_tag_re(tag=""):
    """The code comment that names the equation a line implements, [<tag> <label>] ([math] code_tag); without a
    tag set in lantern.toml nothing matches."""
    if not tag:
        return re.compile(r"(?!)")
    return re.compile(r"\[" + re.escape(tag) + r" ([A-Za-z0-9_.:\-]+)\]")
BS = chr(92)


def sha256_text(s):
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------------------------
# the knowledge: conceptual layers (read from the knowledge database)


class Content:
    """A tree of concepts of any depth; files belong to leaf concepts; flows join concepts."""

    def __init__(self, data, paths, warn):
        self.project = data.get("project") or {}
        self.concepts = {}
        for c in data.get("concepts", []):
            if not c.get("id"):
                warn("a concept without an id is skipped")
                continue
            if c["id"] in self.concepts:
                warn(f"concept id {c['id']} appears twice; the second is skipped")
                continue
            self.concepts[c["id"]] = {
                "id": c["id"], "title": c.get("title") or c["id"], "plain": c.get("plain", ""),
                "parent": c.get("parent"), "order": c.get("order", 0),
                "members": list(c.get("members") or []), "math": list(c.get("math") or []), "children": []}
            if c.get("kind"):
                self.concepts[c["id"]]["kind"] = c["kind"]  # "program": the page calls its level Program
        for c in self.concepts.values():
            if c["parent"] is not None and c["parent"] not in self.concepts:
                warn(f"concept {c['id']}: parent {c['parent']} does not exist; it becomes a top concept")
                c["parent"] = None
        for c in self.concepts.values():
            seen, p = {c["id"]}, c["parent"]
            while p is not None:
                if p in seen:
                    warn(f"concept {c['id']}: its parents form a cycle; it becomes a top concept")
                    c["parent"] = None
                    break
                seen.add(p)
                p = self.concepts[p]["parent"]
        self.roots = sorted([c["id"] for c in self.concepts.values() if c["parent"] is None],
                            key=lambda i: (self.concepts[i]["order"], i))
        self.file_concept = {}
        for c in self.concepts.values():
            for m in c["members"]:
                if m in self.file_concept:
                    warn(f"{m} is a member of {self.file_concept[m]} and {c['id']}; kept in the first")
                    continue
                self.file_concept[m] = c["id"]
        unplaced = sorted(p for p in paths if p not in self.file_concept)
        if unplaced:
            warn(f"{len(unplaced)} indexed files are in no concept; they go to 'Other files'")
            host = "system" if "system" in self.concepts else (self.roots[0] if len(self.roots) == 1 else None)
            self.concepts[UNPLACED] = {
                "id": UNPLACED, "title": "Other files", "parent": host, "order": 10 ** 6,
                "plain": "Files that no stage describes yet: they are part of the code but not of the explanation.",
                "members": unplaced, "math": [], "children": []}
            if host is None:
                self.roots.append(UNPLACED)
            for p in unplaced:
                self.file_concept[p] = UNPLACED
        for c in self.concepts.values():
            c["members"] = [m for m in c["members"] if self.file_concept.get(m) == c["id"]]
            if c["parent"] is not None:
                self.concepts[c["parent"]]["children"].append(c["id"])
        for c in self.concepts.values():
            c["children"].sort(key=lambda i: (self.concepts[i]["order"], i))
            if [ch for ch in c["children"] if ch != UNPLACED] and c["members"]:  # not the Other files Lantern adds
                warn(f"concept {c['id']} has both sub-concepts and files; both are shown at its level")
        self.flows = []
        for f in data.get("flows", []):
            if f.get("from") in self.concepts and f.get("to") in self.concepts:
                self.flows.append({"from": f["from"], "to": f["to"], "label": f.get("label", "")})
            else:
                warn(f"flow {f.get('from')} -> {f.get('to')}: unknown concept; skipped")
        self.files = data.get("files") or {}
        self.symbols = data.get("symbols") or {}
        self.regions = data.get("regions") or {}
        # facts about targets by stable id ("facts": [{target, kind, payload}]); the page
        # shows them as badges; nothing produces them yet
        self.facts = defaultdict(list)
        for x in data.get("facts") or []:
            if isinstance(x, dict) and x.get("target") and x.get("kind"):
                self.facts[str(x["target"])].append({"kind": str(x["kind"]), "payload": x.get("payload")})
        self._read_layers(data.get("layers") or [], paths, warn)

    def _read_layers(self, raw, paths, warn):
        """The structure: layers stacked top (order 0, closest to the user) to bottom. A layer may
        use the layers below it; side layers (tests, tools) stand beside the stack. Every indexed
        file belongs to exactly one layer; a layer with 'external' names outside libraries by the
        start of their include names instead of holding files."""
        self.layers, self.file_layer = {}, {}
        for i, l in enumerate(raw):
            if not l.get("id") or l["id"] in self.layers:
                warn(f"layer {l.get('id')!r} has no id or appears twice; skipped")
                continue
            ext = {str(k): [str(p) for p in v] for k, v in (l.get("external") or {}).items()}
            self.layers[l["id"]] = {
                "id": l["id"], "title": l.get("title") or l["id"], "plain": l.get("plain", ""),
                "order": l.get("order", i), "side": bool(l.get("side")),
                "members": [], "external": ext}
            for m in l.get("members") or []:
                if m in self.file_layer:
                    warn(f"{m} is in layers {self.file_layer[m]} and {l['id']}; kept in the first")
                    continue
                self.file_layer[m] = l["id"]
                self.layers[l["id"]]["members"].append(m)
        if not self.layers:
            return
        left = sorted(p for p in paths if p not in self.file_layer)
        if left:
            warn(f"{len(left)} indexed files are in no layer; they go to 'Other files'")
            self.layers[UNLAYERED] = {
                "id": UNLAYERED, "title": "Other files", "plain": "Files that no layer describes yet: they are "
                "part of the code but not of the explanation.", "order": 10 ** 6, "side": True,
                "members": left, "external": {}}
            for p in left:
                self.file_layer[p] = UNLAYERED
        self.layer_order = sorted(self.layers, key=lambda i: (self.layers[i]["side"], self.layers[i]["order"], i))

    def path(self, cid):
        """Concept ids from the top down to cid, inclusive."""
        out = []
        while cid is not None:
            out.append(cid)
            cid = self.concepts[cid]["parent"]
        return out[::-1]


# ---------------------------------------------------------------------------------------------
# math notes


def _strip_comments(tex):
    # Preserve escaped \% (odd backslashes), strip comments after even backslashes (e.g. \\% or %)
    return re.sub(r"(?<!\\)((?:\\\\)*)%[^\n]*", r"\1", tex)


def read_aux(path):
    """label -> {number, page, dest} from a LaTeX .aux file written with hyperref."""
    out = {}
    if not path or not os.path.exists(path):
        return out
    pat = re.compile(r"^\\newlabel\{([^}]*)\}\{\{([^}]*)\}\{([^}]*)\}\{(.*)\}\{([^}]*)\}\{[^}]*\}\}\s*$")
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            m = pat.match(line.strip())
            if m:
                out[m.group(1)] = {"number": m.group(2), "page": m.group(3), "dest": m.group(5)}
    return out


def read_anchors(path):
    """anchors.tsv: label, symbol (comma separated, '-' for none), file, note. Lines starting with #
    and empty lines are skipped; a first row whose first cell is "label" is the header."""
    rows = []
    if not path or not os.path.exists(path):
        return rows
    with open(path, encoding="utf-8") as f:
        first = True
        for line in f:
            if line.lstrip().startswith("#") or not line.strip():
                continue
            parts = line.rstrip("\n").split("\t")
            if first and parts[0].strip() == "label":
                first = False
                continue
            first = False
            if len(parts) < 3 or not parts[0]:
                continue
            syms = [] if parts[1].strip() in ("", "-") else [s.strip() for s in parts[1].split(",") if s.strip()]
            rows.append({"label": parts[0], "symbols": syms, "file": parts[2].strip(),
                         "note": parts[3].strip() if len(parts) > 3 else ""})
    return rows


ENV = re.compile(r"\\begin\{(equation|align|gather|multline|eqnarray|flalign|alignat)(\*?)\}(.*?)\\end\{\1\2\}", re.S)
SECTION = re.compile(r"\\(?:(?:sub)*section|(?:sub)?paragraph)\*?\{((?:[^{}]|\{(?:[^{}]|\{[^{}]*\})*\})*)\}\s*\\label\{([^}]+)\}")
HEADING = re.compile(r"\\(?:(?:sub)*section|(?:sub)?paragraph)\*?\{((?:[^{}]|\{(?:[^{}]|\{[^{}]*\})*\})*)\}")
def _filesec():
    """The file-section macro of the math notes ([math] file_macro in lantern.toml; default filesec)."""
    from lantern import readability as R
    return re.compile(r"\\" + re.escape(R.MATH["file_macro"]) + r"\{((?:[^{}]|\{[^{}]*\})*)\}\{([^}]+)\}")


def _plain_title(t):
    t = re.sub(r"\\texorpdfstring\{.*?\}\{(.*?)\}", r"\1", t)
    t = t.replace(BS + "_", "_")
    t = re.sub(r"\\[A-Za-z]+\s*", "", t)
    return t.replace("{", "").replace("}", "").replace("$", "").strip()


def _valid_label(lab):
    return bool(lab) and "#" not in lab


SAFE_MATH_PACKAGES = (
    "mathtools", "mathrsfs", "stmaryrd", "braket", "esint",
    "upgreek", "dsfont", "nicefrac", "cancel", "siunitx", "isomath",
)
_BUILTIN_MATH_PACKAGES = {"amsmath", "amssymb", "bm", "booktabs", "array", "geometry", "fontenc", "preview"}
_UNSAFE_MACRO_CS = re.compile(
    r"\\(?:section|subsection|subsubsection|paragraph|chapter|label|ref|eqref|cref|Cref|autoref|pageref|"
    r"hyperref|href|url|nolinkurl|cite|citep|citet|color|textcolor|definecolor|colorbox|"
    r"includegraphics|tikz|usetikzlibrary|pgfplotsset|sisetup)\b(?![A-Za-z@])"
)
# Body of the fallback for [math] code_macro: code names are printed as they are written, so that raw
# "_", "&" and "^" (errors in LaTeX text) and their escaped forms ("\\_", "\\&") both work.
_CODE_MACRO_BODY = (
    r"\text{\ttfamily\let\allowbreak\@empty\let\-\@empty"
    r"\def\_{\string_}\def\&{\string&}\def\#{\string####}\def\${\string$}\let\%\@percentchar"
    r"\let\{\@charlb\let\}\@charrb\let\textunderscore\_\let\textbackslash\@backslashchar"
    r"\protected@edef\@tempa{#1}\expandafter\detokenize\expandafter{\@tempa}}"
)
_MACRO_HEAD_RE = re.compile(
    r"\\(?P<cmd>(?:new|provide)command\*?|DeclareMathOperator\*?|DeclarePairedDelimiterX?|NewDocumentCommand)\s*"
)


def _kpse_has(pkg, texbin="/Library/TeX/texbin"):
    """True if LaTeX package <pkg>.sty is installed (probed via kpsewhich)."""
    env = dict(os.environ)
    if texbin and os.path.isdir(texbin):
        env["PATH"] = texbin + os.pathsep + env.get("PATH", "")
    kpse = (shutil.which("kpsewhich", path=texbin) if texbin else None) or shutil.which("kpsewhich")
    if not kpse:
        return False
    try:
        r = subprocess.run([kpse, f"{pkg}.sty"], env=env, capture_output=True, text=True, timeout=10)
        return r.returncode == 0 and bool((r.stdout or "").strip())
    except (OSError, subprocess.SubprocessError):
        return False


def _read_balanced(text, pos, open_ch="{", close_ch="}"):
    """Read one balanced delimited group starting at pos; return (group_text, end_pos) or (None, pos)."""
    n = len(text)
    while pos < n and text[pos] in " \t\r\n":
        pos += 1
    if pos >= n or text[pos] != open_ch:
        return None, pos
    depth = 0
    i = pos
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return text[pos:i + 1], i + 1
        i += 1
    return None, pos


def _parse_preamble_macros(pre, seen_names):
    """Extract multi-line balanced-brace math-safe macro declarations from a comment-stripped preamble."""
    out = []
    n = len(pre)
    pos = 0
    while pos < n:
        m = _MACRO_HEAD_RE.search(pre, pos)
        if not m:
            break
        start = m.start()
        cmd = m.group("cmd")
        cur = m.end()
        # Control sequence name: either {\foo} or \foo
        if cur < n and pre[cur] == "{":
            grp, cur2 = _read_balanced(pre, cur, "{", "}")
            if not grp:
                pos = m.end()
                continue
            cs_m = re.match(r"^\{\s*(\\[A-Za-z@]+)\s*\}$", grp)
            if not cs_m:
                pos = cur2
                continue
            cs_name = cs_m.group(1)
            cur = cur2
        else:
            cs_m = re.match(r"(\\[A-Za-z@]+)", pre[cur:])
            if not cs_m:
                pos = m.end()
                continue
            cs_name = cs_m.group(1)
            cur += cs_m.end()

        # Optional [n] and [default] brackets (e.g. \newcommand{\foo}[2][opt]{...}, \DeclarePairedDelimiterX{\f}[1]...)
        while cur < n:
            ws = cur
            while ws < n and pre[ws] in " \t\r\n":
                ws += 1
            if ws < n and pre[ws] == "[":
                opt, cur2 = _read_balanced(pre, ws, "[", "]")
                if not opt:
                    break
                cur = cur2
            else:
                break

        # Required brace group count by macro command
        if cmd in ("DeclarePairedDelimiter", "DeclarePairedDelimiterX"):
            need_groups = 3 if cmd == "DeclarePairedDelimiterX" else 2
        elif cmd == "NewDocumentCommand":
            need_groups = 2
        else:
            need_groups = 1

        ok = True
        for _ in range(need_groups):
            grp, cur2 = _read_balanced(pre, cur, "{", "}")
            if not grp:
                ok = False
                break
            cur = cur2
        if not ok:
            pos = m.end()
            continue

        stmt = pre[start:cur].strip()
        pos = cur
        if cs_name in seen_names or _UNSAFE_MACRO_CS.search(stmt):
            continue
        seen_names.add(cs_name)
        out.append(stmt)
    return out


def read_tex_macros(math_dir, macros_file="macros.tex", texbin="/Library/TeX/texbin"):
    """Read custom LaTeX macros (from macros_file or multi-line preamble extraction) plus safe installed
    math packages and the configured code_macro fallback."""
    if not math_dir or not os.path.isdir(math_dir):
        return ""
    from lantern import readability as R

    # 1. Discover .tex files recursively
    tex_cands = []
    for root, dirs, files in os.walk(math_dir):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(files):
            if name.endswith(".tex"):
                full = os.path.join(root, name)
                tex_cands.append((root == math_dir, os.path.relpath(full, math_dir).replace(os.sep, "/"), full))
    tex_cands.sort(key=lambda x: (not x[0], x[1]))

    # 2. Collect allowlisted math packages referenced by any preamble and verify via kpsewhich
    req_pkgs = []
    seen_pkgs = set()
    pkg_re = re.compile(r"\\usepackage(?:\[[^\]]*\])?\{([^}]+)\}")
    preambles = []
    for is_top, rel, p in tex_cands:
        with open(p, encoding="utf-8", errors="replace") as f:
            text = f.read()
        if "\\begin{document}" in text:
            pre = _strip_comments(text.split("\\begin{document}", 1)[0])
        elif os.path.basename(p).lower() in ("preamble.tex", "defs.tex", "notation.tex"):
            pre = _strip_comments(text)
        else:
            continue
        preambles.append((rel, pre))
        for m in pkg_re.finditer(pre):
            for raw_pkg in m.group(1).split(","):
                pkg = raw_pkg.strip()
                if pkg in SAFE_MATH_PACKAGES and pkg not in _BUILTIN_MATH_PACKAGES and pkg not in seen_pkgs:
                    seen_pkgs.add(pkg)
                    req_pkgs.append(pkg)
    installed_pkgs = [pkg for pkg in req_pkgs if _kpse_has(pkg, texbin=texbin)]
    pkg_header = "".join(f"\\usepackage{{{pkg}}}\n" for pkg in installed_pkgs)

    # 3. Read explicit macros_file if present, else parse multi-line math-safe macros from preambles
    macros_body = ""
    direct = os.path.join(math_dir, macros_file)
    found_macros_path = direct if os.path.isfile(direct) else None
    if not found_macros_path:
        for _, _, p in tex_cands:
            if os.path.basename(p) == macros_file:
                found_macros_path = p
                break
    seen_names = set()
    if found_macros_path:
        with open(found_macros_path, encoding="utf-8", errors="replace") as f:
            macros_body = f.read()
        for m in re.finditer(r"\\(?:(?:new|renew|provide)command\*?|DeclareMathOperator\*?|DeclarePairedDelimiterX?|NewDocumentCommand)\s*\{?(\\[A-Za-z@]+)\}?", macros_body):
            seen_names.add(m.group(1))
    else:
        extracted = []
        for _, pre in preambles:
            extracted.extend(_parse_preamble_macros(pre, seen_names))
        if extracted:
            macros_body = "\n".join(extracted) + "\n"

    # 4. Always provide a math-safe fallback for [math] code_macro (e.g. \code{x}) if not defined
    cm = (R.MATH.get("code_macro") or "").strip()
    if cm and re.match(r"^[A-Za-z]+$", cm) and f"\\{cm}" not in seen_names:
        if macros_body and not macros_body.endswith("\n"):
            macros_body += "\n"
        macros_body += f"\\providecommand{{\\{cm}}}[1]{{{_CODE_MACRO_BODY}}}\n"

    return pkg_header + macros_body


def read_tex(math_dir):
    """label -> {kind: equation or section, env, body, section title, tex file} across math_dir recursively."""
    out = {}
    if not math_dir or not os.path.isdir(math_dir):
        return out
    from lantern import readability as R
    skip = set(R.MATH["skip_files"])
    tex_files = []
    for root, dirs, files in os.walk(math_dir):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(files):
            if not name.endswith(".tex") or name in skip:
                continue
            full = os.path.join(root, name)
            rel = os.path.relpath(full, math_dir).replace(os.sep, "/")
            tex_files.append((rel, full))
    tex_files.sort()
    for rel, full in tex_files:
        with open(full, encoding="utf-8", errors="replace") as f:
            tex = _strip_comments(f.read())
        heads = []
        for m in HEADING.finditer(tex):
            heads.append((m.start(), _plain_title(m.group(1))))
        for m in list(SECTION.finditer(tex)) + list(_filesec().finditer(tex)):
            lab = m.group(2).strip()
            title = _plain_title(m.group(1))
            heads.append((m.start(), title))
            if _valid_label(lab):
                out.setdefault(lab, {"kind": "section", "title": title, "tex": rel})
        heads.sort()
        eq_spans = []
        for m in ENV.finditer(tex):
            eq_spans.append((m.start(), m.end()))
            body = m.group(3)
            labels = [lab.strip() for lab in re.findall(r"\\label\{([^}]+)\}", body) if _valid_label(lab.strip())]
            clean = re.sub(r"\\label\{[^}]+\}", "", body).strip()
            section = ""
            for pos, t in heads:
                if pos < m.start():
                    section = t
            for lab in labels:
                out.setdefault(lab, {"kind": "equation", "env": m.group(1), "body": clean,
                                     "section": section, "tex": rel})
        # Capture any remaining standalone \label{...} (e.g. theorems, definitions, custom macros)
        for m in re.finditer(r"\\label\{([^}]+)\}", tex):
            lab = m.group(1).strip()
            if not _valid_label(lab) or lab in out:
                continue
            pos = m.start()
            if any(a <= pos <= b for a, b in eq_spans):
                continue
            section = ""
            for hpos, t in heads:
                if hpos < pos:
                    section = t
            out.setdefault(lab, {"kind": "section", "title": section or lab, "tex": rel})
    return out


# Equations are set at 10 pt, so that the page can size them in em of the text around them (10 pt of
# TeX is one em, times EQ_SCALE in the viewer). Inline math ("$" as the environment) goes through the
# preview package, which puts the baseline at y = 0 of the SVG, so its depth is known.
def _tex_doc(macros, bodies, inline=False):
    def page(env, body):
        return f"${body}$" if env == "$" else f"\\begin{{{env}*}}\n{body}\n\\end{{{env}*}}"
    pages = "\n\\newpage\n".join(page(env, body) for env, body in bodies)
    # Split leading \usepackage lines outside \makeatletter so packages load cleanly
    pkg_lines, macro_lines = [], []
    for ln in (macros or "").splitlines():
        if re.match(r"^[ \t]*\\usepackage\b", ln):
            pkg_lines.append(ln)
        else:
            macro_lines.append(ln)
    pkgs = ("\n".join(pkg_lines) + "\n") if pkg_lines else ""
    mbody = "\n".join(macro_lines)
    if "@" in mbody:
        mbody = "\\makeatletter\n" + mbody + "\n\\makeatother"
    return ("\\documentclass[10pt]{article}\n"
            "\\usepackage[paperwidth=60cm,paperheight=80cm,margin=1cm]{geometry}\n"
            "\\usepackage[T1]{fontenc}\n\\usepackage{amsmath,amssymb,bm,booktabs,array}\n"
            + pkgs
            + ("\\usepackage[active,tightpage,textmath]{preview}\n" if inline else "")
            + mbody + "\n\\pagestyle{empty}\n\\begin{document}\n" + pages + "\n\\end{document}\n")


class MathRenderer:
    """Renders display equations to SVG with latex and dvisvgm, cached by a hash of the source."""

    BATCH_SIZE = 150

    def __init__(self, macros, cache_dir, texbin, log):
        self.macros = macros
        self.cache = cache_dir
        self.log = log
        self.latex = (shutil.which("latex", path=texbin) if texbin else None) or shutil.which("latex")
        self.dvisvgm = (shutil.which("dvisvgm", path=texbin) if texbin else None) or shutil.which("dvisvgm")
        self.env = dict(os.environ)
        if texbin:
            self.env["PATH"] = texbin + os.pathsep + self.env.get("PATH", "")
        if cache_dir:
            os.makedirs(cache_dir, exist_ok=True)

    def key(self, env, body):
        return sha256_text("v4\n" + self.macros + "\n" + env + "\n" + body)

    def _run(self, bodies, workdir):
        """Render a batch in one latex run; a list of svg text (or None for all on failure)."""
        for n in os.listdir(workdir):
            os.remove(os.path.join(workdir, n))
        inline = any(env == "$" for env, _ in bodies)
        with open(os.path.join(workdir, "eq.tex"), "w", encoding="utf-8") as f:
            f.write(_tex_doc(self.macros, bodies, inline))
        try:
            r = subprocess.run([self.latex, "-interaction=nonstopmode", "-halt-on-error", "eq.tex"], cwd=workdir,
                               env=self.env, capture_output=True, timeout=300)
            if r.returncode != 0 or not os.path.exists(os.path.join(workdir, "eq.dvi")):
                return [None] * len(bodies)
            r = subprocess.run([self.dvisvgm, "--no-fonts", "--optimize", "--precision=2", "--exact-bbox"] + (["-b", "preview"] if inline else [])
                               + ["--page=1-", "-o", "eq-%4p.svg", "eq.dvi"], cwd=workdir, env=self.env, capture_output=True, timeout=300)
        except (OSError, subprocess.SubprocessError):
            return [None] * len(bodies)
        svgs = sorted(n for n in os.listdir(workdir) if n.startswith("eq-") and n.endswith(".svg"))
        if r.returncode != 0 or len(svgs) != len(bodies):
            return [None] * len(bodies)
        out = []
        for n in svgs:
            with open(os.path.join(workdir, n), encoding="utf-8") as f:
                out.append(f.read())
        return out

    def _render_split(self, bodies, wd):
        """Render a batch; on failure binary-split so isolated bad equations do not force 1-by-1 serial runs."""
        res = self._run(bodies, wd)
        if not any(s is None for s in res) or len(bodies) <= 1:
            return res
        mid = len(bodies) // 2
        return self._render_split(bodies[:mid], wd) + self._render_split(bodies[mid:], wd)

    def render(self, items):
        """items: {label: (env, body)} -> {label: svg text or None}."""
        out, todo = {}, {}
        for lab, (env, body) in items.items():
            k = self.key(env, body)
            p = os.path.join(self.cache, k) if self.cache else None
            if p and os.path.exists(p + ".svg"):
                with open(p + ".svg", encoding="utf-8") as f:
                    out[lab] = f.read()
            elif p and os.path.exists(p + ".failed"):
                out[lab] = None
            else:
                todo[lab] = (env, body, k)
        # labels with the same source share one rendering, so the page does not depend on which of
        # them was rendered in which batch
        same = {}
        for lab in sorted(todo):
            same.setdefault(todo[lab][2], []).append(lab)
        dup = {lab: labs[0] for labs in same.values() for lab in labs[1:]}
        for lab in dup:
            del todo[lab]
        if not todo:
            for lab, first in dup.items():
                out[lab] = out.get(first)
            return out
        if not (self.latex and self.dvisvgm):
            self.log("latex or dvisvgm not found: equations are shown as LaTeX source")
            return {**out, **{lab: None for lab in todo}}
        self.log(f"rendering {len(todo)} equations with latex and dvisvgm")
        labels = list(todo)
        chunks = [labels[i:i + self.BATCH_SIZE] for i in range(0, len(labels), self.BATCH_SIZE)]

        def _do_chunk(ch_labels):
            with tempfile.TemporaryDirectory(prefix="lantern-math-") as wd:
                return self._render_split([todo[lab][:2] for lab in ch_labels], wd)

        res = []
        if len(chunks) > 1:
            with ThreadPoolExecutor(max_workers=min(4, len(chunks))) as ex:
                for ch_res in ex.map(_do_chunk, chunks):
                    res.extend(ch_res)
        else:
            res = _do_chunk(chunks[0])
        failed = 0
        for lab, svg in zip(labels, res):
            out[lab] = svg
            failed += svg is None
            if self.cache:
                k = os.path.join(self.cache, todo[lab][2])
                if svg is None:
                    open(k + ".failed", "w").close()
                else:
                    with open(k + ".svg", "w", encoding="utf-8") as f:
                        f.write(svg)
        if failed:
            self.log(f"{failed} equations did not render; the page shows their LaTeX source")
        for lab, first in dup.items():
            out[lab] = out.get(first)
        return out


def _svg_size(svg):
    w = re.search(r"<svg[^>]*?\swidth=['\"]([\d.]+)pt['\"]", svg)
    h = re.search(r"<svg[^>]*?\sheight=['\"]([\d.]+)pt['\"]", svg)
    return (float(w.group(1)) if w else None), (float(h.group(1)) if h else None)


def _svg_viewbox(svg):
    m = re.search(r"<svg[^>]*?\sviewBox=['\"]([-\d.\s]+)['\"]", svg)
    return [float(x) for x in m.group(1).split()] if m else None


def _svg_uri(svg):
    """An SVG as a data URI, percent-encoding only what a URI or the page's JSON needs (smaller than base64)."""
    svg = re.sub(r"<g id='page\d+'>", "<g>", svg)
    svg = re.sub(r">\s+<", "><", svg.strip()).replace("\n", " ")
    for a, b in (("%", "%25"), ("#", "%23"), ('"', "%22"), ("&", "%26"), ("<", "%3C"), (">", "%3E")):
        svg = svg.replace(a, b)
    return "data:image/svg+xml," + svg


REL_CMDS = {"le", "ge", "leq", "geq", "leqslant", "geqslant", "ne", "neq", "approx", "sim", "simeq", "cong", "equiv",
            "doteq", "asymp", "to", "in", "notin", "ni", "propto", "mapsto", "gets", "leftarrow", "longleftarrow",
            "rightarrow", "longrightarrow", "Rightarrow", "Longrightarrow", "Leftarrow", "Leftrightarrow",
            "leftrightarrow", "iff", "implies", "ll", "gg", "subset", "subseteq", "supset", "supseteq", "prec", "succ",
            "preceq", "succeq", "perp", "parallel", "coloneqq", "eqqcolon", "lesssim", "gtrsim", "triangleq"}
RELATION = re.compile(r"(?<![\\a-zA-Z])(=|<|>)|\\(" + "|".join(sorted(REL_CMDS, key=len, reverse=True)) + r")(?![a-zA-Z])")
BIN_CMDS = {"pm", "mp"}
OPEN_CMDS = {"left", "begin", "bigl", "Bigl", "biggl", "Biggl", "lvert", "lVert", "langle", "lceil", "lfloor"}
CLOSE_CMDS = {"right", "end", "bigr", "Bigr", "biggr", "Biggr", "rvert", "rVert", "rangle", "rceil", "rfloor"}
# sizing commands take the delimiter after them (\right| closes, it does not open an absolute value)
SIZE_CMDS = {"left", "right", "middle", "big", "Big", "bigg", "Bigg", "bigl", "Bigl", "biggl", "Biggl",
             "bigr", "Bigr", "biggr", "Biggr", "bigm", "Bigm", "biggm", "Biggm"}
DELIM = re.compile(r"\s*(\\[a-zA-Z]+|\\.|[^\s\\])")
SEP_EM = {"quad": 1.0, "qquad": 2.0}


def split_pieces(env, body):
    r"""Where a display equation may break: the body cut into pieces at its top level, never inside
    braces (so never inside a fraction, a sub- or superscript or a \text), brackets, \left...\right
    and \bigl...\bigr pairs, absolute values (only a bare | opens or closes one; \right| and \Big|
    take their bar), norms (\| or \Vert), \lvert...\rvert, \langle...\rangle or environments (cases,
    matrix, ...). A line with an unmatched bar (an evaluation bar) stays whole; := is one relation. Three strengths of break, in the order
    the page uses them: before each relation (=, \le, \to, ...; kind rel), before each binary plus or
    minus (bin; a sign before a number, as in n-1, stays), and after each comma or at a \quad or \qquad
    (comma, or sep with the gap before it). A sep separates equations: every quad, and a comma or
    semicolon when the whole clause before it and the clause after it each hold a relation (it then
    gets a thin gap); the page breaks between equations first. The relation after a short left side
    (i, T_n) stays with it. A quad after a label ending in a colon (lambda = 0:) is the weakest break
    (lab), so the label stays with its equation.
    [(kind, gap_em, tex)] with kind first, line, rel, bin, comma, lab or sep (gap_em: the space before a
    separator piece, in em of the equation's 10 pt); None when there is no break point. A gathered
    block breaks line by line; an aligned block too, its rows set flush left without the alignment
    marks (the page keeps the whole block when it fits at 85 percent or more)."""
    if env not in ("equation", "displaymath", "gather"):
        return None
    # centred lines (gather, or one gathered block): each line breaks on its own
    m = re.fullmatch(r"\s*\\begin\{gathered\}(.*)\\end\{gathered\}\s*", body, re.S)
    al = re.fullmatch(r"\s*\\begin\{aligned\}(.*)\\end\{aligned\}\s*", body, re.S)
    if al:
        lines = _top_lines(al.group(1))
        if not lines:
            return None
        lines = [_drop_top_amp(ln) for ln in lines]
    elif m or env == "gather":
        lines = _top_lines(m.group(1) if m else body)
        if not lines:
            return None
    else:
        # rows at the top level (outside cases, matrices, ...) without a gathered block: kept whole
        lines = _top_lines(body)
        if not lines or len(lines) > 1:
            return None
    out = []
    for ln in lines:
        p = _line_pieces(ln)
        if p is None:
            return None
        p[0] = ("line" if out else "first",) + p[0][1:]
        out += p
    return out if len(out) >= 2 else None


def _drop_top_amp(line):
    """A row of an aligned block without its alignment marks (the & outside braces and environments)."""
    out, depth, i = [], 0, 0
    while i < len(line):
        if line[i] == "\\":
            mm = re.match(r"\\(begin|end)\b", line[i:])
            if mm:
                depth += 1 if mm.group(1) == "begin" else -1
            out.append(line[i:i + 2])
            i += 2
            continue
        if line[i] == "{":
            depth += 1
        elif line[i] == "}":
            depth -= 1
        if not (line[i] == "&" and depth == 0):
            out.append(line[i])
        i += 1
    return "".join(out)


def _top_lines(body):
    """The lines of a body at its top level (split at \\\\ outside braces and environments); None when unbalanced."""
    lines, cur, depth, i = [], [], 0, 0
    while i < len(body):
        if body.startswith("\\\\", i) and depth == 0:
            lines.append("".join(cur))
            cur = []
            # a starred break and the spacing after it (\\*, \\[2pt]) belong to the break
            m = re.match(r"\*?\s*(\[[^\]]*\])?", body[i + 2:])
            i += 2 + m.end()
            continue
        m = re.match(r"\\(begin|end)\b", body[i:])
        if m:
            depth += 1 if m.group(1) == "begin" else -1
        elif body[i] == "{" and (i == 0 or body[i - 1] != "\\"):
            depth += 1
        elif body[i] == "}" and (i == 0 or body[i - 1] != "\\"):
            depth -= 1
        cur.append(body[i])
        i += 1
    lines.append("".join(cur))
    lines = [ln.strip() for ln in lines if ln.strip()]
    return lines if depth == 0 else None


def _line_pieces(body):
    """One line of a display equation cut at its break points (see split_pieces); None when unbalanced."""
    pieces, cur, kind, gap = [], [], "first", 0.0
    depth, bars, norms, i, n = 0, False, False, 0, len(body)
    clause = []  # the text since the last comma, semicolon or quad: is the clause an equation?

    def cut(next_kind, next_gap=0.0):
        nonlocal cur, kind, gap
        if next_kind in ("sep", "comma"):
            clause.clear()
        t = "".join(cur).strip()
        if t:
            pieces.append([kind, gap, t])
        elif pieces and next_kind == "sep":
            pass
        cur, kind, gap = [], next_kind, next_gap

    def short_lhs():
        # a clause that so far is one short symbol (i, T_n, \xi T_n) keeps its relation: a line holding
        # only "i" reads badly
        return kind in ("first", "sep", "comma") and len("".join(cur).strip()) <= 8

    def operand_before():
        t = "".join(cur).rstrip()
        if not t:
            return False
        m = re.search(r"\\([a-zA-Z]+)$", t)
        if m and (m.group(1) in REL_CMDS or m.group(1) in BIN_CMDS or m.group(1) in ("cdot", "times", "quad", "qquad")):
            return False
        return t[-1] not in "=<>+-*/,([{&^_"

    while i < n:
        c = body[i]
        top = depth == 0 and not bars and not norms
        if c == "\\":
            m = re.match(r"\\([a-zA-Z]+)", body[i:])
            word = m.group(1) if m else body[i + 1:i + 2]
            tok = body[i:i + (len(word) + 1 if m else 2)]
            if m and word in SIZE_CMDS:
                d = DELIM.match(body, i + len(tok))
                if d:
                    tok = body[i:d.end()]
                    # \big, \Big, ... are neither opening nor closing: their bracket says which
                    if word not in OPEN_CMDS and word not in CLOSE_CMDS:
                        depth += 1 if d.group(1) in ("(", "[", "\\{", "\\langle", "\\lvert", "\\lVert", "\\lceil", "\\lfloor") else \
                            -1 if d.group(1) in (")", "]", "\\}", "\\rangle", "\\rvert", "\\rVert", "\\rceil", "\\rfloor") else 0
            if m and word in OPEN_CMDS:
                depth += 1
            elif m and word in CLOSE_CMDS:
                depth -= 1
            elif not m and word == "{":
                depth += 1
            elif not m and word == "}":
                depth -= 1
            elif (not m and word == "|") or (m and word == "Vert"):
                norms = not norms  # a norm, \| ... \|, is never broken inside
            elif m and word == "vert" and depth == 0:
                bars = not bars
            elif m and top and word in SEP_EM:
                # after a label ending in a colon (lambda = 0:) the quad keeps the label with its
                # equation (lab, the weakest break); otherwise it separates equations
                cut("lab" if re.search(r"(:|\\colon)\s*$", "".join(clause)) else "sep", SEP_EM[word])
                i += len(tok)
                continue
            elif m and top and word in REL_CMDS and operand_before() and not short_lhs():
                cut("rel")
            elif m and top and word in BIN_CMDS and operand_before():
                cut("bin")
            if top:
                clause.append(tok)
            cur.append(tok)
            i += len(tok)
            continue
        if c in "{([":
            depth += 1
        elif c in "})]":
            depth -= 1
        elif c == "|" and depth == 0:
            bars = not bars
        elif top and c in "=<>" and operand_before() and not short_lhs():
            # := and ::= are one relation: the colons go with the sign
            t = "".join(cur)
            col = re.search(r":+\s*$", t) if c == "=" else None
            cur = list(t[:col.start()]) if col else cur
            if not col or operand_before():
                cut("rel")
            if col:
                cur.append(t[col.start():])
        elif top and c in "+-" and operand_before() and not re.match(r"[->]|\s*\d", body[i + 1:i + 4]):
            # (a sign before a number, as in n-1, stays with what precedes it)
            cut("bin")
        elif top and c == "&":
            return None  # an alignment mark outside an aligned block: kept whole
        elif top and c in ",;":
            # between two equations (a relation on both sides) the comma or semicolon separates
            # equations (sep); otherwise it separates the items of a list (comma)
            left, right = "".join(clause), body[i + 1:]
            nxt = re.split(r"[,;]|\\q?quad(?![a-zA-Z])", right, maxsplit=1)[0]
            cur.append(c)
            cut("sep", 0.17) if RELATION.search(left) and RELATION.search(nxt) else cut("comma")
            i += 1
            continue
        if top:
            clause.append(c)
        cur.append(c)
        i += 1
    cut("end")
    pieces = [p for p in pieces if p[2] not in (",", ".", ";")]
    if not pieces or depth != 0 or bars or norms:
        return None  # unbalanced, or an unmatched | (an evaluation bar): kept whole
    pieces[0][0] = "first"
    pieces[0][1] = 0.0
    return [tuple(p) for p in pieces]


def _subst_refs(body, aux):
    def num(m):
        n = aux.get(m.group(1), {}).get("number")
        return f"({n})" if n else "(?)"

    body = re.sub(r"\\eqref\{([^}]+)\}", num, body)
    return re.sub(r"\\ref\{([^}]+)\}", lambda m: aux.get(m.group(1), {}).get("number", "?"), body)


def build_math(math, labels, cache_dir, texbin, log, render=True):
    """Records for the labels the page uses: the rendered SVG (a data URI) or the LaTeX text.
    math: the notes as read from the knowledge database (kdb.read_math)."""
    tex, aux, macros = math["tex"], math["aux"], math["macros"]

    def resolve(lab):
        # a check of one part of an equation adds a suffix after a dot: physics.x:div_stress.x
        while lab not in tex and ":" in lab and "." in lab.split(":", 1)[1]:
            lab = lab.rsplit(".", 1)[0]
        return lab if lab in tex else None

    eqs, todo, ptodo, split, wtodo = {}, {}, {}, {}, {}
    for lab in sorted(labels):
        real = resolve(lab)
        rec = {"label": lab}
        if real is None:
            rec["missing"] = True
        else:
            t = tex[real]
            a = aux.get(real, {})
            rec.update({"target": real, "kind": t["kind"], "number": a.get("number", ""), "page": a.get("page", ""),
                        "dest": a.get("dest", ""), "section": t.get("section") or t.get("title", ""),
                        "tex_file": t["tex"]})
            if t["kind"] == "equation":
                rec["tex"] = _subst_refs(t["body"], aux)
                cuts = split_pieces(t["env"], rec["tex"])
                if cuts:
                    split[lab] = cuts
                    if "\\begin{" in rec["tex"]:
                        # a block (aligned, gathered, cases): the whole block too, which the page
                        # prefers while it fits at 85 percent or more
                        wtodo[lab] = (t["env"], rec["tex"])
                    for j, (kind, _, ptex) in enumerate(cuts):
                        # a piece that starts with a relation or an operator gets an empty atom before it,
                        # so TeX spaces it as it does inside the whole equation
                        ptodo[f"{lab}\n{j}"] = ("$", "\\displaystyle " + ("{}" if kind in ("rel", "bin") else "") + ptex)
                else:
                    todo[lab] = (t["env"], rec["tex"])
        eqs[lab] = rec
    R = MathRenderer(macros, cache_dir, texbin, log)
    rendered = R.render(todo) if todo and render else {}
    for lab, svg in rendered.items():
        if svg:
            w, h = _svg_size(svg)
            eqs[lab].update({"img": _svg_uri(svg), "w": w, "h": h})
    # a breakable equation is its pieces, each on the baseline, with the space before it: the page
    # sets them in a row that wraps between pieces
    prend = R.render(ptodo) if ptodo and render else {}
    wrend = R.render(wtodo) if wtodo and render else {}
    for lab, cuts in split.items():
        out = []
        for j, (kind, gap, _) in enumerate(cuts):
            svg = prend.get(f"{lab}\n{j}")
            vb = _svg_viewbox(svg) if svg else None
            if not vb:
                out = None
                break
            out.append({"img": _svg_uri(svg), "w": round(vb[2], 3), "h": round(vb[3], 3),
                        "d": round(max(0.0, vb[1] + vb[3]), 3), "k": kind, "g": gap})
        if out:
            eqs[lab].update({"img": "pieces", "pieces": out, "w": round(sum(p["w"] + p["g"] * 10 for p in out), 3)})
            if wrend.get(lab):
                w, h = _svg_size(wrend[lab])
                eqs[lab]["whole"] = {"img": _svg_uri(wrend[lab]), "w": w, "h": h}
            if re.match(r"\s*\\begin\{aligned\}", eqs[lab]["tex"]):
                eqs[lab]["left"] = True  # the rows of an aligned block, broken, stay flush left
        elif render and R.latex and R.dvisvgm:
            # a piece failed alone: the whole equation as one image instead
            one = R.render({lab: (math["tex"][eqs[lab]["target"]]["env"], eqs[lab]["tex"])}).get(lab)
            if one:
                w, h = _svg_size(one)
                eqs[lab].update({"img": _svg_uri(one), "w": w, "h": h})
    return eqs


def build_inline_math(texs, macros, cache_dir, texbin, log, render=True):
    """Inline math (a LaTeX string each) as SVG data URIs with their size in pt: {tex: {img, w, h, d}},
    d the depth below the baseline. Strings that do not render are left out (the page shows the source)."""
    texs = sorted({t for t in texs if t and t.strip()})
    if not texs or not render:
        return {}
    rendered = MathRenderer(macros, cache_dir, texbin, log).render({t: ("$", t) for t in texs})
    out = {}
    for t, svg in rendered.items():
        vb = _svg_viewbox(svg) if svg else None
        if vb:
            out[t] = {"img": _svg_uri(svg), "w": round(vb[2], 3), "h": round(vb[3], 3), "d": round(max(0.0, vb[1] + vb[3]), 3)}
    return out


# ---------------------------------------------------------------------------------------------
# Graphviz


# Catch2 test cases are indexed as the functions their macros generate (CATCH2_INTERNAL_TEST_30);
# the page names them by the first string literal of the macro, with the tags
CATCH2_GENERATED = re.compile(r"^(?:CATCH2_INTERNAL_TEST_|____C_A_T_C_H____T_E_S_T____)\d+$")
CATCH2_MACRO = re.compile(r"\b(?:TEMPLATE_(?:PRODUCT_|LIST_)?TEST_CASE(?:_METHOD)?(?:_SIG)?|TEST_CASE(?:_METHOD)?|SCENARIO(?:_METHOD)?"
                          r"|METHOD_AS_TEST_CASE|REGISTER_TEST_CASE)\s*\(")
STRING_LIT = re.compile(r'"((?:[^"\\\n]|\\.)*)"')


def catch2_name(name, lines, line):
    """'name [tags]' of the Catch2 test case whose generated function is name, or None."""
    if not CATCH2_GENERATED.match(name or "") or not lines or not 1 <= line <= len(lines):
        return None
    text = "\n".join(lines[line - 1:line + 4])
    m = CATCH2_MACRO.search(text)
    if not m:
        return None
    depth, i = 1, m.end()
    while i < len(text) and depth:
        ch = text[i]
        if ch == '"':
            s = STRING_LIT.match(text, i)
            i = s.end() if s else i + 1
            continue
        depth += {"(": 1, ")": -1}.get(ch, 0)
        i += 1
    lits = [x.replace('\\"', '"').replace("\\\\", "\\") for x in STRING_LIT.findall(text[m.end():i])]
    if not lits or not lits[0].strip():
        return None
    tags = lits[1].strip() if len(lits) > 1 and lits[1].strip().startswith("[") else ""
    return lits[0].strip() + (" " + tags if tags else "")


def _test_cases(st):
    """{symbol id: "case name [tags]"} of the symbols test macros generate (gtest's *_Test classes and their
    members, Catch2's internal functions), read as lantern prepare reads test cases (lantern/prepare/testcases.py)
    with the test settings build-db stored; the page shows them as test cases."""
    from lantern import kdb
    from lantern.prepare.testcases import generated_symbols
    from lantern.prepare.util import DEFAULTS

    given = json.loads(kdb.meta(st.db()).get("test_settings") or "{}")
    s = {k: given.get(k, DEFAULTS[k]) for k in ("tests", "test_macros")}
    files = st.q("SELECT id, path, language, text FROM files WHERE commit_id=?", st.cid)
    syms = st.q("SELECT id, file_id, start_line, name_line, parent_id FROM symbols "
                "WHERE commit_id=? AND start_line IS NOT NULL", st.cid)
    label = {}
    for sid, c in generated_symbols(files, syms, s).items():
        parts = set(c["name"].split("."))
        tags = "".join(f"[{t}]" for t in c["tags"] if t not in parts)
        label[sid] = c["name"] + (" " + tags if tags else "")
    return label


def q(s):
    return '"' + str(s).replace(BS, BS + BS).replace('"', BS + '"').replace("\n", BS + "n") + '"'


def hl(s):
    return html.escape(str(s), quote=True)


def short(text, n=160):
    text = " ".join(str(text or "").split())
    m = re.match(r"(.+?[.!?])(\s|$)", text)
    first = m.group(1) if m else text
    return first if len(first) <= n else first[: n - 3].rstrip() + "..."


def wrap(text, width=24):
    lines, cur = [], ""
    for w in str(text).split():
        if cur and len(cur) + 1 + len(w) > width:
            lines.append(cur)
            cur = w
        else:
            cur = (cur + " " + w).strip()
    if cur:
        lines.append(cur)
    return lines or [""]


DOT_MAX_NODES = 600  # a view with more boxes is shown as a list: Graphviz would take minutes


def run_dot(dot, src, engine=None, extra=()):
    try:
        r = subprocess.run([dot, "-Tsvg"] + (["-K" + engine] if engine else []) + list(extra), input=src.encode("utf-8"),
                           capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as e:
        return None, str(e)
    if r.returncode != 0:
        return None, r.stderr.decode("utf-8", "replace")[:500]
    svg = r.stdout.decode("utf-8")
    svg = svg[svg.find("<svg"):]
    svg = re.sub(r"<!--.*?-->", "", svg, flags=re.S)
    svg = re.sub(r"<title>[^<]*</title>", "", svg)  # node ids
    svg = re.sub(r'\sxlink:title="[^"]*"', "", svg)  # the page shows its own cards instead of tooltips
    svg = _snap_rounded_edges(svg)
    return re.sub(r">\s+<", "><", svg), None


def _snap_rounded_edges(svg):
    """Graphviz clips edges to a node's sharp bounding box even when style=rounded cuts away a
    corner arc (radius ~12pt), leaving a visible gap on arrows entering/leaving rounded corners.
    Extend any edge start or arrowhead tip sitting outside a rounded corner arc collinearly onto
    the arc so every arrow touches its box cleanly."""
    if 'class="edge' not in svg or 'class="node' not in svg:
        return svg
    rboxes = []  # (x0, y0, x1, y1, r)
    for m in re.finditer(r'<g id="([^"]+)" class="node[^"]*">', svg):
        span = _svg_group(svg, m.group(1))
        if not span:
            continue
        frag = svg[span[0]:span[1]]
        pm = re.search(r'<path[^>]*?\sd="([^"]*)"', frag)
        if not pm or "C" not in pm.group(1):
            continue
        nums = [float(x) for x in _NUM.findall(pm.group(1))]
        if len(nums) < 8 or len(nums) % 2:
            continue
        xs, ys = nums[0::2], nums[1::2]
        x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
        mx, my = xs[0], ys[0]
        r = 0.0
        if abs(my - y0) < 0.5 or abs(my - y1) < 0.5:
            r = min(mx - x0, x1 - mx)
        elif abs(mx - x0) < 0.5 or abs(mx - x1) < 0.5:
            r = min(my - y0, y1 - my)
        r = min(r if r > 1.0 else 12.0, (x1 - x0) / 2.0, (y1 - y0) / 2.0)
        if r > 1.5:
            rboxes.append((x0, y0, x1, y1, r))
    if not rboxes:
        return svg

    def corner_shift(px, py, ux, uy):
        for x0, y0, x1, y1, r in rboxes:
            if not (x0 - 4.5 <= px <= x1 + 4.5 and y0 - 4.5 <= py <= y1 + 4.5):
                continue
            if px < x0 + r:
                cx = x0 + r
            elif px > x1 - r:
                cx = x1 - r
            else:
                continue
            if py < y0 + r:
                cy = y0 + r
            elif py > y1 - r:
                cy = y1 - r
            else:
                continue
            ox, oy = px - cx, py - cy
            dist = math.hypot(ox, oy)
            if dist <= r - 0.15:
                return 0.0, 0.0
            r_in = max(1.0, r - 0.6)
            if ux or uy:
                b = ox * ux + oy * uy
                c = ox * ox + oy * oy - r_in * r_in
                disc = b * b - c
                if b < 0 and disc >= 0:
                    t = -b - math.sqrt(disc)
                    if 0.0 < t <= r * 1.6:
                        return t * ux, t * uy
            scale = r_in / dist
            return (cx + ox * scale) - px, (cy + oy * scale) - py
        return 0.0, 0.0

    def fmt(v):
        return f"{v:.2f}".rstrip("0").rstrip(".") or "0"

    def shift_poly(poly_str, dx, dy):
        nums = _NUM.findall(poly_str)
        out = [fmt(float(v) + (dx if i % 2 == 0 else dy)) for i, v in enumerate(nums)]
        it = iter(_NUM.split(poly_str))
        s = next(it)
        for o, sep in zip(out, it):
            s += o + sep
        return s

    out_parts, pos = [], 0
    for m in re.finditer(r'<g id="([^"]+)" class="edge[^"]*">', svg):
        span = _svg_group(svg, m.group(1))
        if not span or span[0] < pos:
            continue
        frag = svg[span[0]:span[1]]
        pm = re.search(r'(<path[^>]*?\sd=")([^"]*)(")', frag)
        if not pm:
            continue
        pnums = [float(x) for x in _NUM.findall(pm.group(2))]
        if len(pnums) < 4 or len(pnums) % 2:
            continue
        pts = [(pnums[i], pnums[i + 1]) for i in range(0, len(pnums), 2)]
        polys = list(re.finditer(r'(<polygon[^>]*?\spoints=")([^"]*)(")', frag))
        poly_info = []
        for pm2 in polys:
            pn = [float(x) for x in _NUM.findall(pm2.group(2))]
            ppts = [(pn[i], pn[i + 1]) for i in range(0, len(pn), 2)]
            poly_info.append((pm2, ppts))

        def match_poly(end_pt):
            best, bd = None, 14.0
            for idx, (pm2, ppts) in enumerate(poly_info):
                if not ppts:
                    continue
                dmin = min(math.hypot(x - end_pt[0], y - end_pt[1]) for x, y in ppts)
                if dmin < bd:
                    bd, best = dmin, idx
            return best

        p_tail = match_poly(pts[0])
        p_head = match_poly(pts[-1])
        if p_head == p_tail:
            p_tail = None
        new_start = None
        new_end = None
        poly_shifts = {}

        # Start of edge
        if p_tail is not None:
            ppts = poly_info[p_tail][1]
            tip = max(ppts, key=lambda q: math.hypot(q[0] - pts[0][0], q[1] - pts[0][1]))
            vx, vy = tip[0] - pts[0][0], tip[1] - pts[0][1]
            vl = math.hypot(vx, vy) or 1.0
            dx, dy = corner_shift(tip[0], tip[1], vx / vl, vy / vl)
            if dx or dy:
                poly_shifts[p_tail] = (dx, dy)
                new_start = (pts[0][0] + dx, pts[0][1] + dy)
        else:
            nxt = next((q for q in pts[1:] if math.hypot(q[0] - pts[0][0], q[1] - pts[0][1]) > 0.5), pts[-1])
            vx, vy = pts[0][0] - nxt[0], pts[0][1] - nxt[1]
            vl = math.hypot(vx, vy) or 1.0
            dx, dy = corner_shift(pts[0][0], pts[0][1], vx / vl, vy / vl)
            if dx or dy:
                new_start = (pts[0][0] + dx, pts[0][1] + dy)

        # End of edge
        if p_head is not None:
            ppts = poly_info[p_head][1]
            tip = max(ppts, key=lambda q: math.hypot(q[0] - pts[-1][0], q[1] - pts[-1][1]))
            vx, vy = tip[0] - pts[-1][0], tip[1] - pts[-1][1]
            vl = math.hypot(vx, vy) or 1.0
            dx, dy = corner_shift(tip[0], tip[1], vx / vl, vy / vl)
            if dx or dy:
                poly_shifts[p_head] = (dx, dy)
                new_end = (pts[-1][0] + dx, pts[-1][1] + dy)
        else:
            prv = next((q for q in reversed(pts[:-1]) if math.hypot(q[0] - pts[-1][0], q[1] - pts[-1][1]) > 0.5), pts[0])
            vx, vy = pts[-1][0] - prv[0], pts[-1][1] - prv[1]
            vl = math.hypot(vx, vy) or 1.0
            dx, dy = corner_shift(pts[-1][0], pts[-1][1], vx / vl, vy / vl)
            if dx or dy:
                new_end = (pts[-1][0] + dx, pts[-1][1] + dy)

        if not new_start and not new_end and not poly_shifts:
            continue
        new_frag = frag
        # Apply replacements from back to front so spans stay valid
        edits = []
        if new_start or new_end:
            pstr = pm.group(2)
            raw_nums = _NUM.findall(pstr)
            if new_start:
                raw_nums[0], raw_nums[1] = fmt(new_start[0]), fmt(new_start[1])
            if new_end:
                raw_nums[-2], raw_nums[-1] = fmt(new_end[0]), fmt(new_end[1])
            it = iter(_NUM.split(pstr))
            rebuilt = next(it)
            for o, sep in zip(raw_nums, it):
                rebuilt += o + sep
            edits.append((pm.start(2), pm.end(2), rebuilt))
        for idx, (dx, dy) in poly_shifts.items():
            pm2 = poly_info[idx][0]
            edits.append((pm2.start(2), pm2.end(2), shift_poly(pm2.group(2), dx, dy)))
        for s0, s1, rep in sorted(edits, reverse=True):
            new_frag = new_frag[:s0] + rep + new_frag[s1:]
        out_parts.append(svg[pos:span[0]])
        out_parts.append(new_frag)
        pos = span[1]
    if not out_parts:
        return svg
    out_parts.append(svg[pos:])
    return "".join(out_parts)


# Diagram colours: the light value of each --g-* token. The DOT sources name these colours; once
# Graphviz has drawn a view, svg_tokens puts var(--g-name) in their place, so dark mode (viewer.css,
# html.dark) can give every token its own value. Text Graphviz leaves black (no fill) gets --g-ink.
GRAPH_COLORS = {
    "edge": "#8a94a6", "text3": "#6b7280", "text2": "#4a5568", "text2b": "#4a5565",
    "symf": "#f3faf3", "symb": "#5d9b62", "faint": "#b4bccb", "filef": "#fffaf0",
    "fileb": "#b08a4a", "white": "#ffffff", "white3": "#fff", "escb": "#9aa5b5",
    "stubb": "#a0aab8", "nodef": "#eef4ff", "nodeb": "#5b7bb0", "edge2": "#7d8796",
    "stubf": "#f6f7f9", "cluster": "#c5ccd6", "flow": "#2f5d9e", "layerf": "#f3f6fb",
    "layerb": "#8fa3c4", "brk": "#c53030", "brkt": "#9b2c2c", "brkf": "#fff5f5", "brk2": "#c0392b",
    "brk3": "#b42318", "extf": "#f4f0fb", "extb": "#7b5ea7", "faint2": "#a7b0be",
    "edge3": "#97a1b1", "nodeb2": "#7a8699", "ink": "#000000",
}
_TOKEN = {v: k for k, v in reversed(list(GRAPH_COLORS.items()))}


def svg_tokens(svg):
    """A Graphviz SVG with its known colours as CSS variables (GRAPH_COLORS) and a fill on every text."""
    def col(m):
        c = m.group(2).lower()
        name = _TOKEN.get(c) or ("ink" if c == "black" else None)
        return f'{m.group(1)}="var(--g-{name})"' if name else m.group(0)
    svg = re.sub(r'\b(fill|stroke)="(#[0-9a-fA-F]{3,6}|black)"', col, svg)
    return re.sub(r"<text\b(?![^>]*\sfill=)", '<text fill="var(--g-ink)"', svg)


def graph_css():
    """The light values of the diagram colours, as CSS variables."""
    return ":root { " + " ".join(f"--g-{k}: {v};" for k, v in GRAPH_COLORS.items()) + " }\n"


def run_dot_view(dot, view):
    """Lay out a view (a view with its own Graphviz source, dot_src, as it is). The faint code links (hidden until the reader asks for them) must not
    spread the layout: the drawing is laid out without them, then they are routed over the fixed
    positions (neato -n2)."""
    if view.get("dot_src"):
        return run_dot(dot, view["dot_src"], None)
    src = view_dot(view)
    if view.get("unflatten"):
        # a level with many boxes and few drawn links: stagger the loose boxes over a few rows
        # instead of one row as wide as all of them
        uf = os.path.join(os.path.dirname(dot), "unflatten")
        if os.path.exists(uf):
            try:
                r0 = subprocess.run([uf, "-f", "-l", "4", "-c", "5"], input=src.encode("utf-8"), capture_output=True, timeout=60)
                if r0.returncode == 0 and r0.stdout.strip():
                    src = r0.stdout.decode("utf-8")
            except (OSError, subprocess.SubprocessError):
                pass
    lines = src.split("\n")
    is_cl = [("->" in l and 'class="codelink"' in l) for l in lines]
    neato = os.path.join(os.path.dirname(dot), "neato")
    if view.get("engine") or not any(is_cl) or not os.path.exists(neato):
        return run_dot(dot, src, view.get("engine"))
    main = "\n".join(l for l, c in zip(lines, is_cl) if not c)
    try:
        r = subprocess.run([dot, "-Tdot"], input=main.encode("utf-8"), capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return run_dot(dot, src)
    if r.returncode != 0:
        return run_dot(dot, src)
    laid = r.stdout.decode("utf-8").rstrip()
    if not laid.endswith("}"):
        return run_dot(dot, src)
    merged = laid[:-1] + "\n".join(l for l, c in zip(lines, is_cl) if c) + "\n}\n"
    svg, err = run_dot(neato, merged, None, ["-n2"])
    return (svg, err) if svg else run_dot(dot, src)


def _svg_group(svg, gid):
    """(start, end) of the <g id="gid" ...> element in svg, nested groups included; None when absent."""
    a = svg.find(f'<g id="{gid}"')
    if a < 0:
        return None
    depth, i = 0, a
    for m in re.compile(r"<g\b|</g>").finditer(svg, a):
        depth += 1 if m.group(0) == "<g" else -1
        if depth == 0:
            return a, m.end()
    return None


_NUM = re.compile(r"-?\d+(?:\.\d+)?")


def _box_of(frag):
    """The outline box (x0, y0, x1, y1) of the first path or polygon in an SVG fragment."""
    m = re.search(r'<(?:path|polygon)[^>]*?\s(?:d|points)="([^"]*)"', frag)
    nums = [float(x) for x in _NUM.findall(m.group(1))] if m else []
    if len(nums) < 4:
        return None
    xs, ys = nums[0::2], nums[1::2]
    return min(xs), min(ys), max(xs), max(ys)


def _shift(frag, dx, dy):
    """An SVG fragment moved by (dx, dy): the path and polygon points and the text positions."""
    def pairs(m):
        nums = _NUM.findall(m.group(2))
        out = []
        for i, x in enumerate(nums):
            out.append(f"{float(x) + (dx if i % 2 == 0 else dy):.2f}".rstrip("0").rstrip("."))
        it = iter(_NUM.split(m.group(2)))
        s = next(it)
        for o, sep in zip(out, it):
            s += o + sep
        return m.group(1) + s + '"'
    frag = re.sub(r'(\s(?:d|points)=")([^"]*)"', pairs, frag)
    frag = re.sub(r'(<text\b[^>]*?\sx=")(-?[\d.]+)', lambda m: m.group(1) + f"{float(m.group(2)) + dx:.2f}", frag)
    return re.sub(r'(<text\b[^>]*?\sy=")(-?[\d.]+)', lambda m: m.group(1) + f"{float(m.group(2)) + dy:.2f}", frag)


def _rounded(x0, y0, x1, y1, r=6):
    """A rounded box path in the form Graphviz writes it (coordinate pairs only)."""
    p = [(x0 + r, y1), (x1 - r, y1), (x1 - r, y1), (x1, y1), (x1, y1), (x1, y1 - r),
         (x1, y1 - r), (x1, y0 + r), (x1, y0 + r), (x1, y0), (x1, y0), (x1 - r, y0),
         (x1 - r, y0), (x0 + r, y0), (x0 + r, y0), (x0, y0), (x0, y0), (x0, y0 + r),
         (x0, y0 + r), (x0, y1 - r), (x0, y1 - r), (x0, y1), (x0, y1), (x0 + r, y1)]
    f = lambda q: f"{q[0]:.2f},{q[1]:.2f}"
    return "M" + f(p[0]) + "C" + " ".join(f(q) for q in p)


def pack_chips(svg, packs, cols, gap_x=8.0, gap_y=7.0, pad=8.0):
    """'Show everything': Graphviz puts the rows of chips of a cluster on ranks shared with the whole
    drawing, so a cluster's rows sit at uneven distances. Each cluster of files only gets its chips
    again as an even grid under its title (columns as wide as their widest chip, centred), and its box
    ends under the last row. Clusters keep their top, width and place.
    In a drawing with edges the boxes keep their size and nothing else moves: Graphviz routed the
    edges between the boxes where they are, so only the chips move, and an edge that ends at a chip
    has its end bent to the chip's new place (see _follow_edges)."""
    edges = 'class="edge' in svg
    before = _item_boxes(svg)
    for gid, nids in packs.items():
        cs = _svg_group(svg, gid)
        if not cs:
            continue
        cfrag = svg[cs[0]:cs[1]]
        cb = _box_of(cfrag)
        ty = re.search(r'<text\b[^>]*?\sy="(-?[\d.]+)"', cfrag)
        chips = []
        for n in nids:
            g = _svg_group(svg, n)
            b = _box_of(svg[g[0]:g[1]]) if g else None
            if not b:
                break
            chips.append((n, b))
        if not cb or not ty or len(chips) != len(nids):
            continue
        avail = cb[2] - cb[0] - 2 * pad
        if avail <= 10:
            continue
        rows = [chips[i:i + cols] for i in range(0, len(chips), cols)]
        ncol = max(len(r) for r in rows)
        colw = [max(r[j][1][2] - r[j][1][0] for r in rows if j < len(r)) for j in range(ncol)]
        width = sum(colw) + gap_x * (ncol - 1)
        aligned = width <= avail
        if not aligned:
            # Greedily re-wrap chips into rows that actually fit inside the cluster box
            rows, cur, curw = [], [], 0.0
            for n, b in chips:
                w = b[2] - b[0]
                if cur and curw + gap_x + w > avail:
                    rows.append(cur)
                    cur, curw = [(n, b)], w
                else:
                    curw = w if not cur else curw + gap_x + w
                    cur.append((n, b))
            if cur:
                rows.append(cur)
        top = float(ty.group(1)) + 9
        moves = {}
        y = top
        overflow = False
        for r in rows:
            h = max(b[3] - b[1] for _, b in r)
            if aligned:
                x = (cb[0] + cb[2]) / 2 - width / 2
                for j, (n, b) in enumerate(r):
                    cx = x + sum(colw[:j]) + gap_x * j + colw[j] / 2
                    moves[n] = (cx - (b[0] + b[2]) / 2, y + h / 2 - (b[1] + b[3]) / 2)
            else:
                rw = sum(b[2] - b[0] for _, b in r) + gap_x * (len(r) - 1)
                if rw > avail + 0.5:
                    overflow = True
                    break
                x = (cb[0] + cb[2]) / 2 - rw / 2
                for n, b in r:
                    moves[n] = (x - b[0], y + h / 2 - (b[1] + b[3]) / 2)
                    x += b[2] - b[0] + gap_x
            y += h + gap_y
        bottom = y - gap_y + pad
        if overflow or bottom > cb[3] + 0.5:
            continue  # never overflow or grow a box
        for n, (dx, dy) in moves.items():
            a, b = _svg_group(svg, n)
            svg = svg[:a] + _shift(svg[a:b], dx, dy) + svg[b:]
        if edges:
            continue
        a, b = _svg_group(svg, gid)
        cfrag = re.sub(r'(<path\b[^>]*?\sd=")[^"]*"', lambda m: m.group(1) + _rounded(cb[0], cb[1], cb[2], bottom) + '"',
                       svg[a:b], count=1)
        svg = svg[:a] + cfrag + svg[b:]
    if edges:
        return _follow_edges(svg, before, _item_boxes(svg))
    # then each cluster, the smallest first, closes up its contents: everything it holds moves up
    # to the item above it (or to its first row) and its box ends under its lowest content
    items = {}
    for m in re.finditer(r'<g id="([^"]+)" class="(node|cluster)', svg):
        g = _svg_group(svg, m.group(1))
        b = _box_of(svg[g[0]:g[1]]) if g else None
        if b:
            items[m.group(1)] = [list(b), m.group(2) == "cluster"]
    area = lambda k: (items[k][0][2] - items[k][0][0]) * (items[k][0][3] - items[k][0][1])
    within = lambda b, c: b[0] >= c[0] - 0.5 and b[2] <= c[2] + 0.5 and b[1] >= c[1] - 0.5 and b[3] <= c[3] + 0.5
    clusters = sorted((k for k, v in items.items() if v[1]), key=area)
    parent = {}
    for k, (b, _) in items.items():
        for c in clusters:
            if c != k and within(b, items[c][0]) and area(c) > (area(k) if items[k][1] else 0):
                parent[k] = c
                break
    kids = defaultdict(list)
    for k, c in parent.items():
        kids[c].append(k)
    dy = defaultdict(float)
    old_bottom = max(v[0][3] for v in items.values())

    def move(k, d):
        items[k][0][1] += d
        items[k][0][3] += d
        dy[k] += d
        for x in kids.get(k, []):
            move(x, d)
    for c in clusters:
        ks = sorted(kids.get(c, []), key=lambda k: items[k][0][1])
        if not ks:
            continue
        floor = items[ks[0]][0][1]
        placed = []
        for k in ks:
            b = items[k][0]
            above = [p[3] for p in placed if p[0] < b[2] - 0.5 and b[0] < p[2] - 0.5]
            top = max([floor] + [y + gap_y + 3 for y in above])
            if top < b[1] - 0.5:
                move(k, top - b[1])
            placed.append(items[k][0])
        bottom = max(items[k][0][3] for k in ks) + pad
        if bottom < items[c][0][3] - 0.5:
            items[c][0][3] = bottom
    for k, (b, is_cluster) in items.items():
        if dy[k] or is_cluster:
            a, e = _svg_group(svg, k)
            frag = _shift(svg[a:e], 0, dy[k]) if dy[k] else svg[a:e]
            if is_cluster:
                frag = re.sub(r'(<path\b[^>]*?\sd=")[^"]*"', lambda m: m.group(1) + _rounded(*b) + '"', frag, count=1)
            svg = svg[:a] + frag + svg[e:]
    # the drawing ends under its new lowest content
    cut = old_bottom - max(v[0][3] for v in items.values())
    if cut > 1:
        def shorter(m):
            return m.group(1) + f"{float(m.group(2)) - cut * (0.75 if m.group(3) == 'pt' else 1):.2f}" + (m.group(3) or "")
        head = svg[:svg.find(">", svg.find("<svg")) + 1]
        vb = re.search(r'viewBox="([-\d.]+) ([-\d.]+) ([-\d.]+) ([-\d.]+)"', head)
        if vb:
            head2 = re.sub(r'(\sheight=")([\d.]+)(pt)?', lambda m: m.group(1) + f"{float(m.group(2)) - cut:.2f}" + (m.group(3) or ""), head, count=1)
            head2 = head2.replace(vb.group(0), f'viewBox="{vb.group(1)} {vb.group(2)} {vb.group(3)} {float(vb.group(4)) - cut:.2f}"')
            svg = head2 + svg[len(head):]
    return svg


def _item_boxes(svg):
    """{id: (box, is_cluster)} of every node and cluster of a Graphviz SVG."""
    out = {}
    for m in re.finditer(r'<g id="([^"]+)" class="(node|cluster)', svg):
        g = _svg_group(svg, m.group(1))
        b = _box_of(svg[g[0]:g[1]]) if g else None
        if b:
            out[m.group(1)] = (b, m.group(2) == "cluster")
    return out


def _follow_edges(svg, before, after, reach=12.0):
    """Edge ends that follow the boxes they touch: before and after are the node and cluster boxes
    ({id: (box, is_cluster)}) before and after some of them moved. Each end of an edge belongs to the
    box nearest to it within reach (the outside of a node, the border of a cluster) and keeps its
    place relative to that box; the arrowhead and the next control point move with it, the rest of
    the route stays."""
    def dist(p, b):
        return math.hypot(max(b[0] - p[0], 0, p[0] - b[2]), max(b[1] - p[1], 0, p[1] - b[3]))

    def border(p, b):
        inside = b[0] <= p[0] <= b[2] and b[1] <= p[1] <= b[3]
        return min(p[0] - b[0], b[2] - p[0], p[1] - b[1], b[3] - p[1]) if inside else dist(p, b)

    def offset(p):
        near = [((border if cl else dist)(p, b), (b[2] - b[0]) * (b[3] - b[1]), k)
                for k, (b, cl) in before.items() if k in after]
        near = [x for x in near if x[0] <= reach]
        if not near:
            return (0.0, 0.0)
        k = min(near)[2]
        (a0, a1, a2, a3), (b0, b1, b2, b3) = before[k][0], after[k][0]
        sx = (b2 - b0) / (a2 - a0) if a2 > a0 else 1.0
        sy = (b3 - b1) / (a3 - a1) if a3 > a1 else 1.0
        return (b0 + (p[0] - a0) * sx - p[0], b1 + (p[1] - a1) * sy - p[1])

    def moved(text, offs):
        nums, seps = _NUM.findall(text), _NUM.split(text)
        out = seps[0]
        for i, x in enumerate(nums):
            o = offs[min(i // 2, len(offs) - 1)]
            out += f"{float(x) + o[i % 2]:.2f}".rstrip("0").rstrip(".") + seps[i + 1]
        return out

    for eid in re.findall(r'<g id="([^"]+)" class="edge', svg):
        g = _svg_group(svg, eid)
        if not g:
            continue
        frag = svg[g[0]:g[1]]
        pm = re.search(r'(<path\b[^>]*?\sd=")([^"]*)"', frag)
        nums = [float(x) for x in _NUM.findall(pm.group(2))] if pm else []
        if len(nums) < 4:
            continue
        p0, p1 = (nums[0], nums[1]), (nums[-2], nums[-1])
        d0, d1 = offset(p0), offset(p1)
        if max(map(abs, d0 + d1)) < 0.01:
            continue
        n = len(nums) // 2
        offs = [d0 if i < 2 else d1 if i >= n - 2 else (0.0, 0.0) for i in range(n)]
        frag = frag[:pm.start(2)] + moved(pm.group(2), offs) + frag[pm.end(2):]

        def poly(m):
            q = [float(x) for x in _NUM.findall(m.group(2))]
            c = (sum(q[0::2]) / max(len(q) // 2, 1), sum(q[1::2]) / max(len(q) // 2, 1))
            return m.group(1) + moved(m.group(2), [d0 if math.dist(c, p0) <= math.dist(c, p1) else d1]) + '"'
        frag = re.sub(r'(<polygon\b[^>]*?\spoints=")([^"]*)"', poly, frag)
        svg = svg[:g[0]] + frag + svg[g[1]:]
    return svg


def svg_boxes(svg):
    """The box of every node of a Graphviz SVG, by node id: (x, y, w, h) in the drawing's own units."""
    out = {}
    for m in re.finditer(r'<g id="([^"]+)" class="node[^"]*">(.*?)</g>', svg or "", re.S):
        nums = [float(x) for x in re.findall(r'(?:points|d)="([^"]+)"', m.group(2)) for x in re.findall(r"-?\d+(?:\.\d+)?", x)]
        xs, ys = nums[0::2], nums[1::2]
        if xs and ys:
            out[m.group(1)] = (min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys))
    return out


def escape_sides(views, C):
    """Where each off-page connector's item lies, seen from this level, in the diagram of the level
    where both show (the lowest common ancestor): the vector from the centre of the box holding this
    level to the centre of the item's box, in points. The page puts the connector on that side."""
    boxes = {}
    for key, v in views.items():
        here = v.get("here")
        if here is None or not v.get("xnodes"):
            continue
        for n in v["xnodes"]:
            outer = n.get("outer")
            if not outer:
                continue
            if n.get("opath"):
                op = n["opath"]
            elif outer.startswith("file:") or outer not in C.concepts:
                continue
            else:
                op = C.path(outer)
            i = 0
            while i < min(len(op), len(here)) and op[i] == here[i]:
                i += 1
            if i >= len(here):
                continue
            if key.startswith("d/"):
                pk = "d/" + here[i - 1][4:] if i else "d/"
            else:
                pk = "c/" + here[i - 1] if i else ""
            if pk not in boxes:
                boxes[pk] = svg_boxes((views.get(pk) or {}).get("svg"))
            a, b = boxes[pk].get("n_" + _safe(here[i])), boxes[pk].get("n_" + _safe(outer))
            if a and b:
                n["vec"] = [round(b[0] + b[2] / 2 - a[0] - a[2] / 2, 1), round(b[1] + b[3] / 2 - a[1] - a[3] / 2, 1)]


def view_dot(view):
    """Graphviz source for one view. Nodes link to '#...' routes, so the SVG is clickable."""
    out = [f"digraph G {{ graph [rankdir={view.get('rankdir', 'LR')}, splines=polyline, concentrate=true, nodesep=0.5, ranksep=0.75, "
           "bgcolor=\"transparent\", fontname=\"Helvetica\", pad=0.25];",
           " node [fontname=\"Helvetica\", fontsize=13, shape=box, style=\"rounded,filled\", "
           "color=\"#7a8699\", fillcolor=\"#ffffff\", margin=\"0.22,0.16\"];",
           " edge [fontname=\"Helvetica\", fontsize=9, color=\"#8a94a6\", fontcolor=\"#4a5568\", arrowsize=0.7];"]
    groups = defaultdict(list)
    for n in view["nodes"]:
        groups[n.get("cluster", "")].append(n)
    for gi, (g, nodes) in enumerate(sorted(groups.items())):
        if g:
            out.append(f" subgraph cluster_{gi} {{ label={q(g)}; fontsize=10; fontcolor=\"#6b7280\"; "
                       "style=\"rounded,dashed\"; color=\"#c5ccd6\";")
        for n in nodes:
            lines = "<br/>".join(hl(x) for x in wrap(n["label"], n.get("wrap", 24)))
            sub = ""
            if n.get("sub"):
                sub_lines = wrap(n["sub"], n["subwrap"]) if n.get("subwrap") else [n["sub"]]
                sub = f"<br/><font point-size=\"10\" color=\"#6b7280\">{'<br/>'.join(hl(x) for x in sub_lines)}</font>"
            lab = f"<<b>{lines}</b>{sub}>" if n.get("bold", True) else f"<{lines}{sub}>"
            attrs = {"id": n["id"], "URL": n["href"], "tooltip": n.get("tip") or n["label"], "target": "_self"}
            if n.get("style") == "stub":
                attrs.update(shape="note", style="filled,dashed", fillcolor="#f6f7f9", color="#a0aab8",
                             fontsize="12", fontcolor="#4a5568")
                if n.get("brk"):
                    attrs.update(color="#c53030", fontcolor="#9b2c2c", fillcolor="#fff5f5")
            else:
                attrs.update(fillcolor=n.get("fill", "#eef4ff"), color=n.get("border", "#5b7bb0"), penwidth="1.3")
            if n.get("width"):
                attrs["width"] = str(n["width"])
            if n.get("area"):
                attrs["area"] = f"{n['area']:.3f}"
            if n.get("nolabel"):
                lab = '""'
            a = ", ".join(f"{k}={q(v)}" for k, v in attrs.items())
            out.append(f"  {q(n['id'])} [label={lab}, {a}];")
        if g:
            out.append(" }")
    if view.get("with_esc"):
        for n in view.get("xnodes") or []:
            lines = "<br/>".join(hl(x) for x in wrap(n["label"], n.get("wrap", 22)))
            attrs = {"id": n["id"], "tooltip": n.get("tip") or n["label"], "target": "_self", "shape": "box",
                     "style": "rounded,filled", "fillcolor": "#ffffff", "color": "#9aa5b5", "penwidth": "1",
                     "fontsize": "11", "margin": "0.12,0.05", "height": "0.3", "class": "esc more" if n.get("more") else "esc"}
            if n.get("href"):
                attrs["URL"] = n["href"]
            out.append(f"  {q(n['id'])} [label=<{lines}>, " + ", ".join(f"{k}={q(v)}" for k, v in attrs.items()) + "];")
        for d, rank in (("in", "source"), ("out", "sink")):
            ids = [n["id"] for n in view.get("xnodes") or [] if n["esc"] == d]
            if ids:
                out.append(f" {{ rank={rank}; " + "; ".join(q(i) for i in ids) + "; }")
        for xi, e in enumerate(view.get("xedges") or []):
            attrs = {"tooltip": e.get("tip", ""), "id": f"x{xi}", "class": "escedge", "color": "#2f5d9e" if e.get("flow") else "#a7b0be",
                     "penwidth": "1.2" if e.get("flow") else "0.9", "arrowsize": "0.6", "weight": "0"}
            if not e.get("flow"):
                attrs["style"] = "dashed"
            out.append(f"  {q(e['from'])} -> {q(e['to'])} [" + ", ".join(f"{k}={q(v)}" for k, v in attrs.items()) + "];")
    for rank in ("source", "sink"):
        ids = [n["id"] for n in view["nodes"] if n.get("rank") == rank]
        if len(ids) > 4 and view.get("rankdir", "LR") == "TB":
            # many links to other parts in a top-to-bottom view: two compact rows instead of one wide row
            half = (len(ids) + 1) // 2
            for row in (ids[:half], ids[half:]):
                out.append(f" {{ rank=same; " + "; ".join(q(i) for i in row) + "; }")
            first, second = (ids[:half], ids[half:]) if rank == "source" else (ids[half:], ids[:half])
            for a, b in zip(first, second):
                out.append(f"  {q(a)} -> {q(b)} [style=invis, weight=5];")
        elif ids:
            out.append(f" {{ rank={rank}; " + "; ".join(q(i) for i in ids) + "; }")
    for ids in view.get("same", []):
        out.append(" { rank=same; " + "; ".join(q(i) for i in ids) + "; }")
    for a, b in view.get("tier_edges", []):
        out.append(f"  {q(a)} -> {q(b)} [style=invis, weight=4];")
    if view.get("wrapcols"):
        # boxes with no drawn link would all sit in one rank as wide as the page: stack them in rows
        linked = {x for e in view["edges"] if not e.get("codelink") for x in (e["from"], e["to"])}
        loose = [n["id"] for n in view["nodes"] if n["id"] not in linked]
        if len(loose) > 4:
            cols = max(3, int(round((len(loose) * 1.8) ** 0.5)))
            rows = [loose[i:i + cols] for i in range(0, len(loose), cols)]
            for row in rows:
                out.append(" { rank=same; " + "; ".join(q(i) for i in row) + "; }")
            for r1, r2 in zip(rows, rows[1:]):
                out.append(f"  {q(r1[0])} -> {q(r2[0])} [style=invis, weight=1];")
    # parts outside a described pipeline (helper tools, tests, files not placed yet) stand in a compact
    # column beside the pipeline, starting at its first stage, instead of wherever their links pull them
    flow_ids = {x for e in view["edges"] if e.get("flow") and not e.get("codelink") for x in (e["from"], e["to"])}
    if flow_ids:
        side = [n["id"] for n in view["nodes"] if n.get("style") != "stub" and n["id"] not in flow_ids]
        heads = [n["id"] for n in view["nodes"] if n.get("style") != "stub" and n["id"] in flow_ids
                 and not any(e.get("flow") and e["to"] == n["id"] and e["from"] in flow_ids
                             and not e["from"].startswith("stub_") for e in view["edges"])]
        if side and heads and len(side) < len(flow_ids - {x for x in flow_ids if x.startswith("stub_")}):
            out.append(" { rank=same; " + q(heads[0]) + "; " + q(side[0]) + "; }")
            for a, b in zip(side, side[1:]):
                out.append(f"  {q(a)} -> {q(b)} [style=invis, weight=10];")
    chain = view.get("chain", [])
    for a, b in zip(chain, chain[1:]):
        out.append(f"  {q(a)} -> {q(b)} [style=invis, weight=20];")
    for ei, e in enumerate(view["edges"]):
        # the id ties the drawn arrow to view["edges"][ei], so the page can explain it
        attrs = {"tooltip": e.get("tip", ""), "id": f"e{ei}"}
        # no label on the arrow itself: the page shows what an arrow carries on hover
        if e.get("brk"):
            # a layer break: a lower layer uses a higher one
            attrs.update(color="#c53030", fontcolor="#c53030", penwidth="1.8")
            attrs["class"] = "brk"
            if e.get("constraint") is False:
                attrs["constraint"] = "false"
        elif e.get("flow") and not e.get("codelink"):
            attrs.update(color="#2f5d9e", fontcolor="#2f5d9e", penwidth="1.6")
        elif e.get("codelink"):
            # code links between parts that also have described flows: drawn faint, without moving
            # the layout, and hidden until the reader asks for them
            attrs.update(style="dashed", color="#b4bccb", constraint="false", weight="0", penwidth="0.8", arrowsize="0.5")
            attrs["class"] = "codelink"
            attrs.pop("label", None)
        else:
            attrs.update(style="dashed")
            if e.get("count"):
                attrs["penwidth"] = f"{min(3.5, 0.8 + 0.5 * (e['count'] ** 0.35)):.2f}"
        if e.get("both"):
            attrs["dir"] = "both"
        a = ", ".join(f"{k}={q(v)}" for k, v in attrs.items())
        out.append(f"  {q(e['from'])} -> {q(e['to'])} [{a}];")
    out.append("}")
    return "\n".join(out)


# ---------------------------------------------------------------------------------------------
# the model behind the views


def _count_text(calls, other):
    parts = []
    if calls:
        parts.append(f"{calls} call{'s' if calls != 1 else ''}")
    if other:
        parts.append(f"{other} other reference{'s' if other != 1 else ''}")
    return ", ".join(parts) or "no code links"


def _dep_text(inc, calls, other):
    parts = []
    if inc:
        parts.append(f"{inc} include{'s' if inc != 1 else ''}")
    if calls or other or not parts:
        parts.append(_count_text(calls, other))
    return ", ".join(parts)


def _href(item):
    if item.startswith("dir:"):
        return "#d/" + item[4:]
    if item.startswith("file:"):
        return "#f/" + item[5:]
    if item.startswith("s") and item[1:].isdigit():
        return "#s/" + item[1:]
    return "#c/" + item


def _safe(s):
    return re.sub(r"[^A-Za-z0-9_]", "_", s)[:40] + "_" + hashlib.md5(s.encode()).hexdigest()[:6]


def _symbol_hashes(s, lines):
    """Hashes a symbol note's sha256 may hold: the index's code_hash (the extent text),
    or its full source lines, with or without the final newline."""
    out = {s["code_hash"]} if s["code_hash"] else set()
    if s["start_line"] and s["end_line"]:
        block = "\n".join(lines[s["start_line"] - 1: s["end_line"]])
        out |= {sha256_text(block), sha256_text(block + "\n")}
    return out


class Builder:
    def __init__(self, store, content, extra_texts):
        self.st = store
        self.C = content
        cid = store.cid
        self.files = store.q("SELECT id, path, language, sha256, modified, line_count, text FROM files "
                             "WHERE commit_id=? ORDER BY path", cid)
        self.file_by_id = {f["id"]: f for f in self.files}
        self.file_by_path = {f["path"]: f for f in self.files}
        self.extra = extra_texts  # member files that are not indexed: path -> text or None
        self.syms = store.q("SELECT id, name, qualified_name, display_name, kind, parent_id, file_id, start_line, "
                            "start_col, end_line, end_col, name_line, is_defined, code_hash, signature "
                            "FROM symbols WHERE commit_id=? ORDER BY file_id, start_line", cid)
        self.sym_by_id = {s["id"]: s for s in self.syms}
        self.syms_by_file = defaultdict(list)
        self.by_qname = defaultdict(list)
        for s in self.syms:
            self.syms_by_file[s["file_id"]].append(s)
            self.by_qname[s["qualified_name"]].append(s)
        self.owner = store.owners()
        self.outline = store.outline
        self.case_label = {}  # symbols test macros generate -> test case name (page_data fills it)
        rels = store.db().execute(
            "SELECT kind, src_symbol_id, dst_symbol_id, site_file_id, site_line FROM relationships "
            f"WHERE commit_id=? AND kind IN ({','.join('?' * len(LINK_KINDS))})", (cid, *LINK_KINDS)).fetchall()
        # link counts between files and between outline symbols: (a, b) -> [calls, other]
        self.flinks = defaultdict(lambda: [0, 0])
        self.slinks = defaultdict(lambda: [0, 0])
        self.callers = defaultdict(lambda: defaultdict(int))
        self.callees = defaultdict(lambda: defaultdict(int))
        # the symbol pairs behind each file pair ("f", fa, fb) and outline symbol pair ("s", oa, ob):
        # {(src, dst, 0 for a call or 1 for another reference): count}, and one site of each
        self.pair_top = defaultdict(lambda: defaultdict(int))
        self.site = {}
        self.file_index = {f["id"]: i for i, f in enumerate(self.files)}
        for kind, a, b, site, line in rels:
            sa, sb = self.sym_by_id.get(a), self.sym_by_id.get(b)
            if not sa or not sb:
                continue
            i = 0 if kind == "calls" else 1
            fa, fb = site or sa["file_id"], sb["file_id"]
            key = (a, b, i)
            if fa != fb:
                self.flinks[(fa, fb)][i] += 1
                self.pair_top[("f", fa, fb)][key] += 1
            oa, ob = self.owner.get(a), self.owner.get(b)
            if oa and ob and oa != ob:
                self.slinks[(oa, ob)][i] += 1
                self.pair_top[("s", oa, ob)][key] += 1
            if line and (key not in self.site or line < self.site[key][1]):
                self.site[key] = (fa, line)
            if kind == "calls" and a != b:
                self.callees[a][b] += 1
                self.callers[b][a] += 1
        self.finc = defaultdict(int)
        for a, b in store.db().execute("SELECT src_file_id, dst_file_id FROM relationships "
                                       "WHERE commit_id=? AND kind='includes'", (cid,)):
            if a and b and a != b:
                self.finc[(a, b)] += 1

    def top_links(self, pairs, n=5):
        """The strongest symbol links behind a set of file or symbol pairs, calls first:
        [[src symbol id, dst symbol id, count, file index of a site, its line, "c" or "u"]]."""
        tot = defaultdict(int)
        for p in pairs or ():
            for k, c in self.pair_top.get(p, {}).items():
                tot[k] += c
        out = []
        for (a, b, i), c in sorted(tot.items(), key=lambda x: (x[0][2], -x[1], x[0][0], x[0][1]))[:n]:
            fid, line = self.site.get((a, b, i), (self.sym_by_id[a]["file_id"], self.sym_by_id[a]["start_line"]))
            out.append([a, b, c, self.file_index.get(fid, -1), line, "u" if i else "c"])
        return out

    def _fpairs(self, triples):
        out = []
        for pa, pb, _ in triples:
            a, b = self.file_by_path.get(pa), self.file_by_path.get(pb)
            if a and b:
                out.append(("f", a["id"], b["id"]))
        return out

    @staticmethod
    def _top_files(triples, n=5):
        return [[a, b, c] for a, b, c in sorted(triples, key=lambda x: (-x[2], x[0], x[1]))[:n]]

    def fpath(self, path):
        return self.C.path(self.C.file_concept[path]) + ["file:" + path]

    @staticmethod
    def place(endpoint, here):
        """Where an endpoint (ids from the top down) shows in the view of 'here' (ids from the top down):
        ('in', the visible child that holds it), ('out', the concept to name on a stub: the child of
        the lowest common ancestor on the endpoint's side), or (None, None) for an ancestor of 'here'."""
        n = len(here)
        if endpoint[:n] == here:
            return ("in", endpoint[n]) if len(endpoint) > n else (None, None)
        i = 0
        while i < min(len(endpoint), n) and endpoint[i] == here[i]:
            i += 1
        if i >= len(endpoint):
            return None, None
        return "out", endpoint[i]

    def files_under(self, cid):
        c = self.C.concepts[cid]
        out = list(c["members"])
        for ch in c["children"]:
            out += self.files_under(ch)
        return out

    def node_for(self, item):
        C = self.C
        if item.startswith("file:"):
            p = item[5:]
            f = self.file_by_path.get(p)
            plain = (C.files.get(p) or {}).get("plain", "")
            nsym = sum(1 for s in self.syms_by_file[f["id"]] if s["id"] in self.outline) if f else 0
            return {"id": "n_" + _safe(item), "label": os.path.basename(p), "wrap": 30,
                    "sub": (os.path.dirname(p) or ".") + (f" | {nsym} symbols" if f else " | text only"),
                    "href": "#f/" + p, "tip": short(plain) or p, "fill": "#fffaf0", "border": "#b08a4a"}
        c = C.concepts[item]
        nfiles = len(self.files_under(item))
        if not c["children"] and not nfiles:
            sub = "written by the programs"  # a place with no code: what the programs write
        else:
            sub = (f"{len(c['children'])} parts, " if c["children"] else "") + f"{nfiles} file{'s' if nfiles != 1 else ''}"
        return {"id": "n_" + _safe(item), "label": c["title"], "sub": sub, "href": "#c/" + item,
                "tip": short(c["plain"]) or c["title"]}

    def concept_view(self, cid):
        """The view of one concept (cid None: the top, the root concepts): its children and member
        files as nodes, flows and code links between them, and stubs for links that leave it."""
        C = self.C
        here = C.path(cid) if cid else []
        items = (C.concepts[cid]["children"] + ["file:" + m for m in C.concepts[cid]["members"]]) if cid \
            else list(C.roots)
        nodes = [self.node_for(i) for i in items]
        if cid and not C.concepts[cid]["children"]:
            dirs = {os.path.dirname(i[5:]) for i in items}
            if len(dirs) > 1:
                for n, i in zip(nodes, items):
                    n["cluster"] = (os.path.dirname(i[5:]) or ".") + "/"
        nid = {i: "n_" + _safe(i) for i in items}
        edges, stubs = {}, {}

        def add(a_end, b_end, calls, other, flow=None, pair=None):
            pa, pb = self.place(a_end, here), self.place(b_end, here)
            if pa[0] is None or pb[0] is None or (pa[0] == "out" and pb[0] == "out"):
                return
            if pa[0] == "in" and pb[0] == "in":
                if pa[1] == pb[1]:
                    return
                e = edges.setdefault((pa[1], pb[1]), {"calls": 0, "other": 0, "flows": []})
            elif pa[0] == "in":
                e = stubs.setdefault(("out", pa[1], pb[1]), {"calls": 0, "other": 0, "flows": []})
            else:
                e = stubs.setdefault(("in", pb[1], pa[1]), {"calls": 0, "other": 0, "flows": []})
            e["calls"] += calls
            e["other"] += other
            if pair:
                e.setdefault("pairs", set()).add(pair)
            if flow and flow not in e["flows"]:
                e["flows"].append(flow)

        for (fa, fb), (calls, other) in self.flinks.items():
            pa, pb = self.file_by_id[fa]["path"], self.file_by_id[fb]["path"]
            if pa in C.file_concept and pb in C.file_concept:
                add(self.fpath(pa), self.fpath(pb), calls, other, pair=("f", fa, fb))
        for fl in C.flows:
            add(C.path(fl["from"]), C.path(fl["to"]), 0, 0, fl["label"])
        v = self._assemble("c/" + cid if cid else "", nodes, nid, edges, stubs, self._title)
        v["here"] = here
        # helper tools, tests and files not described yet stand in a column at the side: their
        # links are listed, not drawn across the pipeline
        side = {nid[i] for i in items if not i.startswith("file:") and self.is_side(i)}
        if side and len(side) < len(items):
            for e in v["edges"]:
                if e["from"] in side or e["to"] in side:
                    e["codelink"] = True
            v["codelinks"] = sum(1 for e in v["edges"] if e.get("codelink"))
        # Arrange non-side child concepts into clean architectural rows by median layer rank (max 4 per row)
        core_kids = [i for i in items if not i.startswith("file:") and nid[i] not in side]
        if len(core_kids) >= 4 and v.get("rankdir") == "TB":
            layer_rank = {lid: idx for idx, lid in enumerate(C.layer_order) if not C.layers[lid].get("side")}
            def _tier_key(cid_i):
                fs = self.files_under(cid_i)
                ranks = sorted(layer_rank[C.file_layer[p]] for p in fs if C.file_layer.get(p) in layer_rank)
                med = ranks[len(ranks) // 2] if ranks else 999
                return (med, C.concepts[cid_i].get("order", 0), cid_i)
            ordered = sorted(core_kids, key=_tier_key)
            # Group into rows of at most 3 (for <=6) or 4 (for 7+) boxes preserving tier order
            per_row = 3 if len(ordered) <= 6 else 4
            rows = [ordered[i:i + per_row] for i in range(0, len(ordered), per_row)]
            if len(rows) >= 2:
                v["same"] = [[nid[x] for x in row] for row in rows]
                v["tier_edges"] = [(nid[r1[0]], nid[r2[0]]) for r1, r2 in zip(rows, rows[1:])]
        return v

    def all_view(self, by="concept"):
        """'Show everything': the whole hierarchy in one drawing, as nested clusters (stages holding
        groups holding files; or layers holding files), with the code links between groups (or
        layers) aggregated into one arrow each, between the clusters. On large repos (> 120 files),
        leaf groups/folders render as clean summary boxes instead of hundreds of microscopic file chips."""
        C = self.C
        total_files = len(self.file_by_id)
        compact_leaves = total_files > 120
        FCOLS = 3 if compact_leaves else 4
        KCOLS = 3
        nodes, lines, owner, anchors, span, packs = [], [], {}, {}, {}, {}
        is_cluster = set()

        def file_node(p, ind):
            nid = "a_" + _safe("file:" + p)
            bn = os.path.basename(p)
            lab = bn if len(bn) <= 28 else bn[:25] + "..."
            nodes.append({"id": nid, "label": bn, "href": "#f/" + p, "tip": p, "nolabel": True})
            lines.append(f'{ind}{q(nid)} [label={q(lab)}, URL={q("#f/" + p)}, id={q(nid)}, tooltip={q(p)}, '
                         'shape=box, style="rounded,filled", fillcolor="#ffffff", color="#9aa5b5", fontsize=9.5, '
                         'margin="0.22,0.08", height=0.34, target="_self", class="allf"];')
            return nid

        def group_node(key, title, href, tip, nfiles, ind):
            nid = "a_" + _safe(key)
            wtitle = "\n".join(wrap(title, 22))
            lab = f"{wtitle}\n({nfiles} {'file' if nfiles == 1 else 'files'})" if nfiles else wtitle
            nodes.append({"id": nid, "label": title, "href": href, "tip": tip, "nolabel": True})
            lines.append(f'{ind}{q(nid)} [label={q(lab)}, URL={q(href)}, id={q(nid)}, tooltip={q(tip)}, '
                         'shape=box, style="rounded,filled", fillcolor="#ffffff", color="#8fa3c4", fontsize=10, '
                         'margin="0.24,0.10", height=0.45, target="_self", class="allg"];')
            return nid

        def grid(ind, ends, cols):
            # ends: (top node, bottom node) per item; item i+cols goes under item i
            for i in range(len(ends) - cols):
                lines.append(f"{ind}{q(ends[i][1])} -> {q(ends[i + cols][0])} [style=invis];")

        def cluster(key, title, href, tip, depth, kids, files):
            ind = "  " * depth
            is_cluster.add(key)
            wtitle = "\n".join(wrap(title, 24))
            lines.append(f'{ind}subgraph {q("cluster_" + _safe(key))} {{ label={q(wtitle)}; id={q("k_" + _safe(key))}; '
                         f'URL={q(href)}; tooltip={q(tip)}; fontsize={max(11, 15 - 2 * depth)}; target="_self"; '
                         'fontname="Helvetica-Bold"; style="rounded,filled"; fillcolor="#f3f6fb"; color="#8fa3c4"; margin=18;')
            ends = []
            for k in kids:
                e = concept(k, depth + 1)
                if e:
                    ends.append(e)
            grid(ind + "  ", ends, KCOLS)
            fe = []
            if compact_leaves and not kids and len(files) > 0:
                by_dir = defaultdict(list)
                for m in files:
                    by_dir[os.path.dirname(m) or "."].append(m)
                for d in sorted(by_dir):
                    dfiles = by_dir[d]
                    dkey = f"{key}|dir:{d}"
                    dlabel = (d + "/") if d != "." else "top folder"
                    n = group_node(dkey, dlabel, "#d/" + ("" if d == "." else d), f"{dlabel}: {len(dfiles)} files", len(dfiles), ind + "  ")
                    for m in dfiles:
                        owner[m] = key
                    fe.append((n, n))
            else:
                for m in files:
                    n = file_node(m, ind + "  ")
                    owner[m] = key
                    fe.append((n, n))
            grid(ind + "  ", fe, FCOLS)
            if fe and not ends:  # a cluster of chips only: pack into an even grid after layout
                packs["k_" + _safe(key)] = [n for n, _ in fe]
            allends = ends + fe
            if fe:  # the bottom end: the first box of the last row, so the next one sits straight under
                allends = allends[:-1] + [(allends[-1][0], fe[(len(fe) - 1) // FCOLS * FCOLS][1])]
            if not allends:
                nid = "a_" + _safe(key)
                lines.append(f'{ind}  {q(nid)} [label="", shape=point, width=0.01, style=invis];')
                allends = [(nid, nid)]
            lines.append(ind + "}")
            anchors[key] = allends[0][0]
            span[key] = (allends[0][0], allends[-1][1])
            return span[key]

        def concept(cid, depth):
            c = C.concepts[cid]
            # On large repos, draw leaf concepts as clean summary nodes inside their parent stage cluster
            if compact_leaves and not c["children"] and depth >= 2:
                ind = "  " * depth
                nid = group_node(cid, c["title"], "#c/" + cid, short(c["plain"]) or c["title"], len(c["members"]), ind)
                for m in c["members"]:
                    owner[m] = cid
                anchors[cid] = nid
                span[cid] = (nid, nid)
                return span[cid]
            return cluster(cid, c["title"], "#c/" + cid, short(c["plain"]) or c["title"], depth, c["children"], c["members"])

        if by == "layer":
            name = lambda x: (C.layers.get(x) or {}).get("title", x)
            ends = []
            for lid in C.layer_order:
                l = C.layers.get(lid) or {}
                files = sorted(p for p, x in C.file_layer.items() if x == lid)
                ends.append(cluster(lid, l.get("title") or lid, "#l/" + lid, short(l.get("plain", "")) or lid, 1, [], files))
            for i in range(len(ends) - 1):  # layers top to bottom
                lines.append(f"  {q(ends[i][1])} -> {q(ends[i + 1][0])} [style=invis, weight=4];")
        else:
            name = lambda x: C.concepts[x]["title"]
            # Unwrap a single top-level root when it has children and no direct member files
            single_root = len(C.roots) == 1 and C.concepts[C.roots[0]]["children"] and not C.concepts[C.roots[0]]["members"]
            top_ids = C.concepts[C.roots[0]]["children"] if single_root else C.roots
            ends = [concept(r, 1) for r in top_ids]
            grid("  ", [e for e in ends if e], KCOLS)
        # arrows between sibling clusters, the code links summed: one thin line per pair (both ways in
        # one line), drawn at rest only between the top-level clusters; the page shows the others when
        # the pointer is on one of their clusters
        if by == "layer":
            rank = {lid: i for i, lid in enumerate(C.layer_order)}
            side = lambda x: (C.layers.get(x) or {}).get("side")
            chain_of = lambda x: [x]
        else:
            chain_of = lambda x: C.path(x)
        agg = defaultdict(lambda: [0, 0, 0, 0])  # (a, b) sorted -> calls a to b, other a to b, calls b to a, other b to a
        depth = {}
        for (fa, fb), (calls, other) in self.flinks.items():
            a, b = owner.get(self.file_by_id[fa]["path"]), owner.get(self.file_by_id[fb]["path"])
            if not a or not b or a == b:
                continue
            pa, pb = chain_of(a), chain_of(b)
            i = 0
            while i < min(len(pa), len(pb)) and pa[i] == pb[i]:
                i += 1
            if i >= len(pa) or i >= len(pb):
                continue  # one holds the other: not an arrow between clusters
            x, y = pa[i], pb[i]
            if x not in anchors or y not in anchors:
                continue
            k = (x, y) if x < y else (y, x)
            d = agg[k]
            o = 0 if k[0] == x else 2
            d[o] += calls
            d[o + 1] += other
            depth[k] = i
        edges = []
        for (a, b), (c1, o1, c2, o2) in sorted(agg.items()):
            n = c1 + o1 + c2 + o2
            brk = by == "layer" and not side(a) and not side(b) and ((c1 + o1 and rank[a] > rank[b]) or (c2 + o2 and rank[b] > rank[a]))
            parts = []
            if c1 + o1:
                parts.append(f"{name(a)} to {name(b)}: " + _count_text(c1, o1))
            if c2 + o2:
                parts.append(f"{name(b)} to {name(a)}: " + _count_text(c2, o2))
            tip = "; ".join(parts)
            rest = (depth[(a, b)] == 0 and brk) if by == "layer" else depth[(a, b)] <= 1  # stages count as top level
            ka = ("k_" if a in is_cluster else "a_") + _safe(a)
            kb = ("k_" if b in is_cluster else "a_") + _safe(b)
            fwd, back = bool(c1 + o1), bool(c2 + o2)
            src, dst = (a, b) if fwd else (b, a)
            ks = ("k_" if src in is_cluster else "a_") + _safe(src)
            edges.append({"from": anchors[src], "to": anchors[dst], "count": n, "calls": c1 + c2, "other": o1 + o2, "flow": False,
                          "tip": tip, "ka": ka, "kb": kb, "ks": ks, "rest": rest, "both": fwd and back, "brk": brk})
            tail_attr = f'ltail={q("cluster_" + _safe(src))}, ' if src in is_cluster else ""
            head_attr = f'lhead={q("cluster_" + _safe(dst))}, ' if dst in is_cluster else ""
            lines.append(f'  {q(anchors[src])} -> {q(anchors[dst])} [{tail_attr}{head_attr}'
                         f'id="e{len(edges) - 1}", class={q("allx" + ("" if rest else " later") + (" brk" if brk else ""))}, tooltip={q(tip)}, '
                         f'color={q("#c0392b" if brk else "#7d8796")}, arrowsize=0.5, penwidth=0.8, constraint=false'
                         + (', dir=both' if fwd and back else '') + '];')
        src = ('digraph G { graph [compound=true, rankdir=TB, splines=polyline, nodesep=0.25, ranksep=0.35, bgcolor="transparent", '
               'fontname="Helvetica", pad=0.35]; node [fontname="Helvetica"]; edge [fontname="Helvetica"];\n'
               + "\n".join(lines) + "\n}\n")
        return {"key": "*" if by != "layer" else "L*", "nodes": nodes, "edges": edges, "links": [], "dot_src": src,
                "rankdir": "TB", "codelinks": 0, "all": True, "packs": packs, "fcols": FCOLS}

    def is_side(self, cid):
        """A concept beside the pipeline: the files not placed yet, or one whose files mostly (three
        in four) sit in side layers (tests, tools)."""
        if cid == UNPLACED:
            return True
        files = self.files_under(cid)
        L = self.C.layers
        side = sum(1 for p in files if L.get(self.C.file_layer.get(p), {}).get("side"))
        return bool(files) and bool(L) and side * 4 >= len(files) * 3

    def _title(self, x):
        if x.startswith("file:"):
            return os.path.basename(x[5:])
        if x.startswith("s") and x[1:].isdigit():
            return self.sym_by_id[int(x[1:])]["qualified_name"]
        return self.C.concepts[x]["title"] if x in self.C.concepts else x

    def _assemble(self, key, nodes, nid, edges, stubs, title_of):
        out_edges, links = [], []
        # Record all directed links for the side panel
        for (a, b), e in sorted(edges.items()):
            links.append({"from": a, "to": b, "flows": e["flows"], "calls": e["calls"], "other": e["other"]})
        # Merge mutual non-flow pairs (A->B and B->A) into one edge (dominant direction, or dir=both when balanced)
        handled = set()
        for (a, b), e in sorted(edges.items()):
            if (a, b) in handled:
                continue
            rev = edges.get((b, a))
            n = e["calls"] + e["other"]
            flows = "; ".join(e["flows"])
            if rev and not flows and not rev["flows"]:
                handled.add((a, b))
                handled.add((b, a))
                n_rev = rev["calls"] + rev["other"]
                if n_rev > n:
                    a, b, e, rev, n, n_rev = b, a, rev, e, n_rev, n
                both = n > 0 and n_rev * 100 >= n * 35
                cnt = _count_text(e["calls"], e["other"])
                rcnt = _count_text(rev["calls"], rev["other"])
                tip = f"{title_of(a)} to {title_of(b)}: {cnt}; {title_of(b)} to {title_of(a)}: {rcnt}"
                tot = n + n_rev
                row = {"from": nid[a], "to": nid[b], "label": str(tot) if tot > 1 else "", "flow": False, "count": tot,
                       "tip": tip, "calls": e["calls"] + rev["calls"], "other": e["other"] + rev["other"],
                       "top": self.top_links((e.get("pairs") or set()) | (rev.get("pairs") or set()))}
                if both:
                    row["both"] = True
                out_edges.append(row)
                continue
            handled.add((a, b))
            cnt = _count_text(e["calls"], e["other"])
            label = (flows + (f"\n({n} code links)" if n else "")) if flows else (str(n) if n > 1 else "")
            out_edges.append({"from": nid[a], "to": nid[b], "label": label, "flow": bool(flows), "count": n,
                              "tip": f"{title_of(a)} to {title_of(b)}: " + (flows + "; " if flows else "") + cnt,
                              "calls": e["calls"], "other": e["other"], "top": self.top_links(e.get("pairs"))})
        # links that leave this level are not drawn: the page lists them in one line under the
        # diagram ("Used by: ...", "Uses: ..."), strongest first
        ext = {}
        for (d, inner, outer), e in sorted(stubs.items()):
            s = ext.setdefault((d, outer), {"target": outer, "href": _href(outer), "title": title_of(outer),
                                            "calls": 0, "other": 0, "flows": []})
            s["calls"] += e["calls"]
            s["other"] += e["other"]
            s["flows"] += [f for f in e["flows"] if f not in s["flows"]]
            links.append({"stub": d, "inner": inner, "outer": outer, "flows": e["flows"],
                          "calls": e["calls"], "other": e["other"]})
        ends = {"usedby": [], "uses": []}
        for (d, _), s in ext.items():
            ends["uses" if d == "out" else "usedby"].append(s)
        for k in ends:
            ends[k].sort(key=lambda s: (-(s["calls"] + s["other"]), s["title"]))
        flows = any(e["flow"] for e in out_edges)
        if flows:
            inner_ids = set(nid.values())
            for e in out_edges:
                if not e["flow"] and e["from"] in inner_ids and e["to"] in inner_ids:
                    e["codelink"] = True
        elif len(out_edges) > max(8, int(len(nodes) * 1.6)):
            # Dense code-only view (e.g. folder diagram): keep strongest backbone per node + top weighted edges
            cap = max(8, int(len(nodes) * 1.6))
            keep_idx = set()
            best_out, best_in = {}, {}
            for idx, e in enumerate(out_edges):
                w = e["calls"] * 2 + e["other"]
                u, v2 = e["from"], e["to"]
                if u not in best_out or w > best_out[u][0]:
                    best_out[u] = (w, idx)
                if v2 not in best_in or w > best_in[v2][0]:
                    best_in[v2] = (w, idx)
            for _, idx in best_out.values():
                keep_idx.add(idx)
            for _, idx in best_in.values():
                keep_idx.add(idx)
            ranked = sorted(range(len(out_edges)), key=lambda i: (-(out_edges[i]["calls"] * 2 + out_edges[i]["other"]), i))
            for idx in ranked:
                if len(keep_idx) >= cap:
                    break
                keep_idx.add(idx)
            for idx, e in enumerate(out_edges):
                if idx not in keep_idx:
                    e["codelink"] = True
        xnodes, xedges = self._escapes(stubs, nid, title_of)
        return {"key": key, "nodes": nodes, "edges": out_edges, "links": links, "rankdir": "TB" if flows else "LR",
                "codelinks": sum(1 for e in out_edges if e.get("codelink")), "ends": ends,
                "xnodes": xnodes, "xedges": xedges}

    ESC_CAP = 4

    def _escapes(self, stubs, nid, title_of):
        """Off-page connectors: one small box per outside item at the edge of the diagram (what uses
        this level on the incoming side, what it uses on the outgoing side), arrows from the inner
        boxes merging into it; past ESC_CAP per side the rest go into one '+N more' box."""
        per = defaultdict(lambda: defaultdict(lambda: {"calls": 0, "other": 0, "flows": [], "inner": defaultdict(lambda: [0, 0, []])}))
        for (d, inner, outer), e in sorted(stubs.items()):
            if inner not in nid:
                continue
            s = per[d][outer]
            s["calls"] += e["calls"]
            s["other"] += e["other"]
            s["flows"] += [f for f in e["flows"] if f not in s["flows"]]
            x = s["inner"][inner]
            x[0] += e["calls"]
            x[1] += e["other"]
            x[2] += [f for f in e["flows"] if f not in x[2]]
        xnodes, xedges, byid = [], [], {}
        for d in ("in", "out"):
            ranked = sorted(per[d].items(), key=lambda kv: (-(len(kv[1]["flows"]) * 1000 + kv[1]["calls"] + kv[1]["other"]), title_of(kv[0])))
            keep, rest = ranked[:self.ESC_CAP], ranked[self.ESC_CAP:]
            if rest:
                keep = ranked[:self.ESC_CAP - 1]
                rest = ranked[self.ESC_CAP - 1:]
            for outer, s in keep:
                # one connector per outside item: an item this level both uses and is used by has one box
                xid = f"x_{_safe(outer)}"
                word = "Used by" if d == "in" else "Uses"
                tip = f"{word} {title_of(outer)}: " + ("; ".join(s["flows"]) + "; " if s["flows"] else "") + _count_text(s["calls"], s["other"])
                if xid in byid:
                    byid[xid]["esc"] = "both"
                    byid[xid]["tip"] += ". " + tip
                else:
                    byid[xid] = {"id": xid, "label": title_of(outer), "href": _href(outer), "esc": d, "bold": False, "wrap": 22,
                                 "outer": outer, "tip": tip}
                    xnodes.append(byid[xid])
                # described flows each get an arrow; plain code links only one, from the inner box
                # with the most of them, so the edge of the diagram does not fill with lines
                inn = sorted(s["inner"].items())
                strongest = max(inn, key=lambda kv: kv[1][0] + kv[1][1])[0] if inn else None
                for inner, (c, o, fl) in inn:
                    if not fl and inner != strongest:
                        continue
                    a, b2 = (nid[inner], xid) if d == "out" else (xid, nid[inner])
                    ta, tb = (title_of(inner), title_of(outer)) if d == "out" else (title_of(outer), title_of(inner))
                    xedges.append({"from": a, "to": b2, "flow": bool(fl), "count": c + o, "calls": c, "other": o,
                                   "tip": f"{ta} to {tb}: " + ("; ".join(fl) + "; " if fl else "") + _count_text(c, o)})
            if rest:
                xid = f"x_{d}_more"
                names = ", ".join(title_of(o) for o, _ in rest)
                more_items = [
                    {
                        "label": title_of(o),
                        "href": _href(o),
                        "sub": ("; ".join(s["flows"]) + "; " if s["flows"] else "") + _count_text(s["calls"], s["other"]),
                    }
                    for o, s in rest
                ]
                xnodes.append({"id": xid, "label": f"+{len(rest)} more", "href": "", "esc": d, "bold": False, "more": True,
                               "items": more_items,
                               "tip": ("Also used by: " if d == "in" else "Also uses: ") + names})
                tot = defaultdict(int)
                for _, s in rest:
                    for i, (c, o, _f) in s["inner"].items():
                        tot[i] += c + o
                for inner in sorted(tot, key=lambda i: -tot[i])[:1]:
                    a, b2 = (nid[inner], xid) if d == "out" else (xid, nid[inner])
                    xedges.append({"from": a, "to": b2, "flow": False, "count": 1, "calls": 0, "other": 0,
                                   "tip": ("Also used by: " if d == "in" else "Also uses: ") + names})
        return xnodes, xedges

    # ---- where it lives: the folders

    def folder_views(self, folders):
        """The Files view: one diagram per folder (a chain of folders with one subfolder and no files is
        one box), its subfolders and files as boxes with the include and code links between them, and
        connectors for the links that leave it. folders: path -> {title, summary, description}."""
        paths = sorted({f["path"] for f in self.files} | set(self.extra))
        sub, files = defaultdict(set), defaultdict(list)
        for p in paths:
            parts = p.split("/")
            files["/".join(parts[:-1])].append(p)
            for i in range(len(parts) - 1):
                sub["/".join(parts[:i])].add("/".join(parts[: i + 1]))

        def collapse(d):
            while len(sub[d]) == 1 and not files[d]:
                d = next(iter(sub[d]))
            return d

        def count(d):
            return len(files[d]) + sum(count(s) for s in sub[d])

        chain_memo = {}

        def dchain(d):
            """The folder boxes from the top down to folder d, as items "dir:<path>"."""
            if d in chain_memo:
                return chain_memo[d]
            out, cur = [], ""
            while cur != d:
                nxt = next(s for s in sub[cur] if d == s or d.startswith(s + "/"))
                cur = collapse(nxt)
                out.append("dir:" + cur)
            chain_memo[d] = out
            return out

        def chain(p):
            return dchain(os.path.dirname(p)) + ["file:" + p]

        def title_of(item):
            if item.startswith("dir:"):
                return item[4:] + "/"
            return os.path.basename(item[5:])

        links = defaultdict(lambda: [0, 0])
        for (fa, fb), (calls, other) in self.flinks.items():
            k = (self.file_by_id[fa]["path"], self.file_by_id[fb]["path"])
            links[k][0] += calls
            links[k][1] += other
        for (fa, fb), n in self.finc.items():
            links[(self.file_by_id[fa]["path"], self.file_by_id[fb]["path"])][1] += n
        loc = {f["path"]: max(1, f["line_count"] or (f["text"] or "").count("\n") + 1) for f in self.files}
        for p, t in self.extra.items():
            loc[p] = max(1, (t or "").count("\n") + 1)

        views = {}
        todo = [""]
        while todo:
            d = todo.pop()
            here = dchain(d) if d else []
            items = []
            nodes = []
            for s in sorted(sub[d]):
                t = collapse(s)
                todo.append(t)
                items.append("dir:" + t)
                n = count(t)
                meta = folders.get(t) or {}
                rel = t[len(d) + 1 if d else 0:] + "/"
                nodes.append({"id": "n_" + _safe("dir:" + t), "label": rel, "wrap": 28,
                              "sub": (meta.get("title") + ", " if meta.get("title") else "") + f"{n} file{'s' if n != 1 else ''}",
                              "subwrap": 30, "href": "#d/" + t, "tip": meta.get("summary") or t + "/"})
            for p in sorted(files[d]):
                items.append("file:" + p)
                plain = (self.C.files.get(p) or {}).get("plain", "")
                nodes.append({"id": "n_" + _safe("file:" + p), "label": os.path.basename(p), "wrap": 30,
                              "sub": f"{loc[p]} lines", "href": "#f/" + p, "tip": short(plain) or p})
            if not nodes:
                continue
            nid = {i: "n_" + _safe(i) for i in items}
            edges, stubs = {}, {}
            for (pa, pb), (calls, other) in links.items():
                ea, eb = self.place(chain(pa), here), self.place(chain(pb), here)
                if ea[0] is None or eb[0] is None or (ea[0] == "out" and eb[0] == "out"):
                    continue
                if ea[0] == "in" and eb[0] == "in":
                    if ea[1] == eb[1]:
                        continue
                    e = edges.setdefault((ea[1], eb[1]), {"calls": 0, "other": 0, "flows": []})
                elif ea[0] == "in":
                    e = stubs.setdefault(("out", ea[1], eb[1]), {"calls": 0, "other": 0, "flows": []})
                else:
                    e = stubs.setdefault(("in", eb[1], ea[1]), {"calls": 0, "other": 0, "flows": []})
                e["calls"] += calls
                e["other"] += other
            v = self._assemble("d/" + d, nodes, nid, edges, stubs, title_of)
            v["here"] = here
            v["dir"] = d
            v["rankdir"] = "LR"
            # a crowded folder shows its strongest links at rest; the others come with "Show more links"
            # and with the pointer on a box
            if len(nodes) > 9:
                strong = sorted(v["edges"], key=lambda e: -e["count"])[:len(nodes)]
                keep = {id(e) for e in strong}
                for e in v["edges"]:
                    if id(e) not in keep:
                        e["codelink"] = True
                v["codelinks"] = sum(1 for e in v["edges"] if e.get("codelink"))
                v["wrapcols"] = True
            for n in v["xnodes"]:
                if n.get("outer"):
                    o = n["outer"]
                    n["opath"] = dchain(o[4:]) if o.startswith("dir:") else chain(o[5:])
            views["d/" + d] = v
        return views

    # ---- the structure: layers

    def layer_model(self):
        """File dependencies (includes, calls, other references) between files that have a layer,
        outside libraries each file includes, and the layer breaks: a file in a lower layer that
        uses a file in a higher one (side layers excepted)."""
        C = self.C
        deps = defaultdict(lambda: [0, 0, 0])
        for (fa, fb), (calls, other) in self.flinks.items():
            d = deps[(self.file_by_id[fa]["path"], self.file_by_id[fb]["path"])]
            d[1] += calls
            d[2] += other
        for (fa, fb), n in self.finc.items():
            deps[(self.file_by_id[fa]["path"], self.file_by_id[fb]["path"])][0] += n
        self.ldeps = {k: v for k, v in deps.items() if k[0] != k[1] and k[0] in C.file_layer and k[1] in C.file_layer}
        self.ext_use = defaultdict(dict)  # path -> {ext layer id: [library names]}
        ext_layers = [lid for lid in C.layer_order if C.layers[lid]["external"]]
        fact_uses = defaultdict(set)
        if ext_layers:
            db = self.st.db()
            have = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            ftable = "plugin_facts" if "plugin_facts" in have else ("facts" if "facts" in have else None)
            if ftable:
                try:
                    for p, val in db.execute(
                        f"SELECT f.path, pf.value FROM {ftable} pf JOIN files f ON f.id = pf.file_id "
                        "WHERE pf.commit_id=? AND pf.kind='external_use'",
                        (self.st.cid,),
                    ):
                        if p and val:
                            fact_uses[p].add(val)
                except sqlite3.OperationalError:
                    pass
        texts = {f["path"]: f["text"] for f in self.files}
        texts.update({p: t for p, t in self.extra.items() if t})

        def _fact_matches(val, prefixes):
            for x in prefixes:
                base = x.rstrip("/")
                if base and (val == base or val.startswith((base + "::", base + "/", base + "."))):
                    return True
            return False

        for p in sorted(set(texts) | set(fact_uses)):
            if p not in C.file_layer:
                continue
            incs = INCLUDE.findall(texts.get(p) or "")
            fvals = fact_uses.get(p, ())
            for lid in ext_layers:
                libs = [name for name, pre in C.layers[lid]["external"].items()
                        if any(i.startswith(x) for i in incs for x in pre)
                        or any(_fact_matches(v, pre) for v in fvals)]
                if libs:
                    self.ext_use[p][lid] = libs
        self.breaks = []
        for (pa, pb), (inc, calls, other) in sorted(self.ldeps.items()):
            la, lb = C.layers[C.file_layer[pa]], C.layers[C.file_layer[pb]]
            if not la["side"] and not lb["side"] and la["order"] > lb["order"]:
                self.breaks.append({"from": pa, "to": pb, "lfrom": la["id"], "lto": lb["id"],
                                    "includes": inc, "calls": calls, "other": other})

    def _lnode(self, lid, wide=True):
        L = self.C.layers[lid]
        stems = []
        for m in L["members"]:
            s = os.path.splitext(os.path.basename(m))[0]
            if s not in stems:
                stems.append(s)
        if L["external"]:
            sub = ", ".join(L["external"])
        else:
            sub = f"{len(L['members'])} file{'s' if len(L['members']) != 1 else ''}: " + ", ".join(stems[:14]) + \
                (", ..." if len(stems) > 14 else "")
        fill, border = ("#f6f7f9", "#8a94a6") if L["side"] else (("#f4f0fb", "#7b5ea7") if L["external"] else ("#eef4ff", "#5b7bb0"))
        return {"id": "n_L_" + _safe(lid), "label": L["title"], "sub": sub, "subwrap": 80 if wide else 40,
                "href": "#l/" + lid, "tip": short(L["plain"]) or L["title"], "fill": fill, "border": border,
                "width": 7.5 if wide and not L["side"] else None, "wrap": 60 if wide else 24}

    def layers_view(self):
        """All layers as stacked bands with the dependency arrows between them summed."""
        C = self.C
        main = [l for l in C.layer_order if not C.layers[l]["side"]]
        side = [l for l in C.layer_order if C.layers[l]["side"]]
        nodes = [self._lnode(l) for l in main] + [self._lnode(l, wide=False) for l in side]
        nid = {l: "n_L_" + _safe(l) for l in C.layer_order}
        agg = defaultdict(lambda: [0, 0, 0])
        fpairs = defaultdict(list)  # (layer, layer): [(file, file, count)]
        for (pa, pb), v in self.ldeps.items():
            la, lb = C.file_layer[pa], C.file_layer[pb]
            if la != lb:
                a = agg[(la, lb)]
                for i in range(3):
                    a[i] += v[i]
                fpairs[(la, lb)].append((pa, pb, sum(v)))
        ext = defaultdict(lambda: defaultdict(set))  # (layer, ext layer) -> library -> files
        for p, use in self.ext_use.items():
            for elid, libs in use.items():
                for lib in libs:
                    ext[(C.file_layer[p], elid)][lib].add(p)
        edges, links = [], []
        for (la, lb), (inc, calls, other) in sorted(agg.items(), key=lambda x: (C.layers[x[0][0]]["order"], C.layers[x[0][1]]["order"])):
            A, Bl = C.layers[la], C.layers[lb]
            n = inc + calls + other
            brk = not A["side"] and not Bl["side"] and A["order"] > Bl["order"]
            e = {"from": nid[la], "to": nid[lb], "label": f"{n} (layer break)" if brk else str(n), "count": n,
                 "tip": f"{A['title']} uses {Bl['title']}: " + _dep_text(inc, calls, other),
                 "includes": inc, "calls": calls, "other": other,
                 "top": self.top_links(self._fpairs(fpairs[(la, lb)])), "fp": self._top_files(fpairs[(la, lb)])}
            if brk:
                e.update(brk=True, constraint=False)
            elif A["side"] or Bl["side"] or abs(main.index(lb) - main.index(la)) > 1:
                # links that skip a layer, and the side columns, wait behind "Show all links"
                e.update(codelink=True)
            edges.append(e)
            links.append({"from": "layer:" + la, "to": "layer:" + lb, "flows": [], "includes": inc, "calls": calls,
                          "other": other, "brk": brk})
        for (la, elid), libs in sorted(ext.items()):
            nf = len(set().union(*libs.values()))
            e = {"from": nid[la], "to": nid[elid], "label": ", ".join(sorted(libs)), "count": nf,
                 "tip": f"{C.layers[la]['title']} includes " + "; ".join(f"{k} ({len(v)} files)" for k, v in sorted(libs.items()))}
            if C.layers[la]["side"] or (elid in main and abs(main.index(elid) - main.index(la)) > 1):
                e["codelink"] = True
            edges.append(e)
            links.append({"from": "layer:" + la, "to": "layer:" + elid, "flows": [], "libs": sorted(libs),
                          "files": nf})
        chain = [nid[l] for l in main]
        ranks = []
        for k, l in enumerate(side):
            if main:
                ranks.append([main[min(2 * k + 1, len(main) - 1)], l])
        return {"key": "L", "nodes": nodes, "edges": edges, "links": links, "rankdir": "TB", "chain": chain,
                "codelabel": "all links",
                "same": [[nid[a], nid[b]] for a, b in ranks], "codelinks": sum(1 for e in edges if e.get("codelink"))}

    def layer_view(self, lid):
        """One layer opened: its files and the links between them, the other layers as bands above and
        below (stubs), upward uses in red."""
        C = self.C
        L = C.layers[lid]
        if L["external"]:
            return self._external_view(lid)
        items = ["file:" + m for m in L["members"]]
        nodes = [self.node_for(i) for i in items]
        dirs = {os.path.dirname(i[5:]) for i in items}
        if len(dirs) > 1:
            for n, i in zip(nodes, items):
                n["cluster"] = (os.path.dirname(i[5:]) or ".") + "/"
        nid = {i: "n_" + _safe(i) for i in items}
        inner, stubs = {}, {}
        fpairs = defaultdict(list)
        for (pa, pb), (inc, calls, other) in self.ldeps.items():
            la, lb = C.file_layer[pa], C.file_layer[pb]
            if la == lid and lb == lid:
                k = ("file:" + pa, "file:" + pb)
                d = inner.setdefault(k, [0, 0, 0])
            elif la == lid:
                k = ("out", "file:" + pa, lb)
                d = stubs.setdefault(k, [0, 0, 0])
            elif lb == lid:
                k = ("in", "file:" + pb, la)
                d = stubs.setdefault(k, [0, 0, 0])
            else:
                continue
            d[0] += inc
            d[1] += calls
            d[2] += other
            fpairs[k].append((pa, pb, inc + calls + other))
        for p in L["members"]:
            for elid, libs in self.ext_use.get(p, {}).items():
                stubs[("out", "file:" + p, elid)] = libs
        edges, links, stub_nodes = [], [], {}
        for (a, b), (inc, calls, other) in sorted(inner.items()):
            n = inc + calls + other
            edges.append({"from": nid[a], "to": nid[b], "label": str(n) if n > 1 else "", "count": n,
                          "tip": f"{self._title(a)} uses {self._title(b)}: " + _dep_text(inc, calls, other),
                          "includes": inc, "calls": calls, "other": other,
                          "top": self.top_links(self._fpairs(fpairs[(a, b)]))})
            links.append({"from": a, "to": b, "flows": [], "includes": inc, "calls": calls, "other": other})

        def above(o):
            return C.layers[o]["order"] < L["order"]

        for (d, item, o), v in sorted(stubs.items(), key=lambda x: (C.layers[x[0][2]]["order"], x[0])):
            O = C.layers[o]
            side = L["side"] or O["side"]
            brk = not side and ((d == "out" and above(o)) or (d == "in" and not above(o)))
            sid = f"stub_{d}_{_safe(o)}"
            s = stub_nodes.setdefault(sid, {"id": sid, "dir": d, "layer": o, "n": 0, "brk": brk, "libs": set(), "files": 0})
            if O["external"]:
                s["libs"].update(v)
                s["files"] += 1
                e = {"from": nid[item], "to": sid, "label": ", ".join(v), "count": 1,
                     "tip": f"{self._title(item)} includes " + ", ".join(v)}
                links.append({"stub": d, "inner": item, "outer": "layer:" + o, "flows": [], "libs": list(v)})
            else:
                inc, calls, other = v
                n = inc + calls + other
                s["n"] += n
                e = {"from": nid[item] if d == "out" else sid, "to": sid if d == "out" else nid[item],
                     "label": (f"{n} (layer break)" if brk else (str(n) if n > 1 else "")), "count": n,
                     "tip": _dep_text(inc, calls, other), "includes": inc, "calls": calls, "other": other,
                     "top": self.top_links(self._fpairs(fpairs[(d, item, o)])), "fp": self._top_files(fpairs[(d, item, o)])}
                links.append({"stub": d, "inner": item, "outer": "layer:" + o, "flows": [], "includes": inc,
                              "calls": calls, "other": other, "brk": brk})
                if O["side"] and d == "in":
                    e["codelink"] = True
            if brk:
                e["brk"] = True
            edges.append(e)
        for s in stub_nodes.values():
            O = C.layers[s["layer"]]
            if O["external"]:
                label = "uses " + ", ".join(sorted(s["libs"]))
            elif s["dir"] == "out":
                label = f"uses {O['title']} ({s['n']})"
            else:
                label = f"used by {O['title']} ({s['n']})"
            up = s["layer"] != lid and (O["order"] < L["order"]) and not O["side"]
            nodes.append({"id": s["id"], "label": label, "wrap": 28, "bold": False, "style": "stub",
                          "href": "#l/" + s["layer"], "rank": "source" if up else "sink", "brk": s["brk"],
                          "tip": label + (": a layer break" if s["brk"] else "") + ". Click to open that layer."})
        return {"key": "l/" + lid, "nodes": nodes, "edges": edges, "links": links, "rankdir": "TB",
                "codelinks": sum(1 for e in edges if e.get("codelink"))}

    def _external_view(self, lid):
        C = self.C
        L = C.layers[lid]
        nodes, edges, links = [], [], []
        users = defaultdict(lambda: defaultdict(set))  # library -> layer -> files
        for p, use in self.ext_use.items():
            for lib in use.get(lid, []):
                users[lib][C.file_layer[p]].add(p)
        for lib in L["external"]:
            nfiles = len(set().union(*users[lib].values())) if users[lib] else 0
            nodes.append({"id": "n_lib_" + _safe(lib), "label": lib, "sub": f"included by {nfiles} files",
                          "href": "#l/" + lid, "tip": f"{lib}: include names starting with " + ", ".join(L["external"][lib]),
                          "fill": "#f4f0fb", "border": "#7b5ea7"})
        seen = set()
        for lib, by in users.items():
            for o, fs in sorted(by.items()):
                sid = "stub_in_" + _safe(o)
                if sid not in seen:
                    seen.add(sid)
                    nodes.append({"id": sid, "label": f"used by {C.layers[o]['title']}", "wrap": 28, "bold": False,
                                  "style": "stub", "href": "#l/" + o, "rank": "source", "tip": "Click to open that layer."})
                e = {"from": sid, "to": "n_lib_" + _safe(lib), "label": str(len(fs)), "count": len(fs),
                     "tip": f"{len(fs)} files of {C.layers[o]['title']} include {lib}"}
                if C.layers[o]["side"]:
                    e["codelink"] = True
                edges.append(e)
                links.append({"stub": "in", "inner": "lib:" + lib, "outer": "layer:" + o, "flows": [],
                              "libs": [lib], "files": len(fs), "list": sorted(fs)})
        return {"key": "l/" + lid, "nodes": nodes, "edges": edges, "links": links, "rankdir": "TB",
                "codelinks": sum(1 for e in edges if e.get("codelink"))}

    def sym_content(self, s):
        """The symbol note for a symbol: keyed 'qualified name@file' or 'qualified name'
        (then its 'file', when given, must be the symbol's file unless no symbol of that name lives there)."""
        path = self.file_by_id[s["file_id"]]["path"]
        e = self.C.symbols.get(f"{s['qualified_name']}@{path}")
        if e:
            return e
        e = self.C.symbols.get(s["qualified_name"])
        if not e:
            return None
        if e.get("file") and e["file"] != path:
            same = [x for x in self.by_qname[s["qualified_name"]] if self.file_by_id[x["file_id"]]["path"] == e["file"]]
            if same:
                return None
        return e

    def file_view(self, path):
        f = self.file_by_path[path]
        here = self.fpath(path)
        syms = [s for s in self.syms_by_file[f["id"]] if s["id"] in self.outline]
        linked = {x for (a, b) in self.slinks for x in (a, b)}
        hidden = 0
        if len(syms) > 45:
            keep = [s for s in syms if s["id"] in linked or self.sym_content(s)]
            hidden = len(syms) - len(keep[:80])
            syms = keep[:80]
        nodes, nid = [], {}
        for s in syms:
            item = f"s{s['id']}"
            nid[item] = f"n_{item}"
            plain = (self.sym_content(s) or {}).get("plain", "")
            q = s["qualified_name"]
            sep = "::" if "::" in q else ("." if "." in q else "::")
            parts = q.split(sep)
            label = sep.join(parts[-2:]) if s["kind"] in ("method", "constructor", "destructor") else parts[-1]
            label = self.case_label.get(s["id"]) or catch2_name(s["name"], (f["text"] or "").split("\n"),
                                                               s["start_line"]) or label
            nodes.append({"id": nid[item], "label": label, "wrap": 34,
                          "sub": f"{'test' if s['id'] in self.case_label else s['kind'].replace('_', ' ')}, "
                                 f"line {s['start_line']}", "href": f"#s/{s['id']}",
                          "tip": short(plain) or s["qualified_name"], "fill": "#f3faf3", "border": "#5d9b62"})
        edges, stubs = {}, {}
        for (a, b), (calls, other) in self.slinks.items():
            sa, sb = self.sym_by_id[a], self.sym_by_id[b]
            ina, inb = sa["file_id"] == f["id"], sb["file_id"] == f["id"]
            if not (ina or inb):
                continue
            if ina and inb:
                ka, kb = f"s{a}", f"s{b}"
                if ka in nid and kb in nid:
                    e = edges.setdefault((ka, kb), {"calls": 0, "other": 0, "flows": []})
                    e["calls"] += calls
                    e["other"] += other
                    e.setdefault("pairs", set()).add(("s", a, b))
                continue
            inner = f"s{a}" if ina else f"s{b}"
            if inner not in nid:
                continue
            other_path = self.file_by_id[sb["file_id"] if ina else sa["file_id"]]["path"]
            if other_path not in self.C.file_concept:
                continue
            ofp = self.fpath(other_path)
            if ofp[:-1] == here[:-1]:
                outer = ofp[-1]  # a file in the same concept: name the file
            else:
                d, outer = self.place(ofp, here[:-1])
                if d is None:
                    continue
            e = stubs.setdefault(("out" if ina else "in", inner, outer), {"calls": 0, "other": 0, "flows": []})
            e["calls"] += calls
            e["other"] += other
            e.setdefault("pairs", set()).add(("s", a, b))
        v = self._assemble("f/" + path, nodes, nid, edges, stubs, self._title)
        v["hidden"] = hidden
        return v


# ---------------------------------------------------------------------------------------------


def _drop_root(x, root, key=None, _pat=None):
    """x with the absolute root of the checkout taken out of every string except file texts (key
    "text"), by the rule the database export uses (export.root_pattern): only where a path starts,
    "<root>/" goes and the bare root becomes "."."""
    from lantern.export import root_pattern, strip_root

    pat = _pat or root_pattern(root)

    def walk(x, key):
        if isinstance(x, str):
            return x if key in ("text", "patch") else strip_root(x, pat)
        if isinstance(x, dict):
            return {k: walk(v, k) for k, v in x.items()}
        if isinstance(x, list):
            return [walk(v, key) for v in x]
        return x
    return walk(x, key)


def _math_count(math):
    """The build log's line on equations: how many of those that should render did; sections and
    labels missing from the notes are counted apart, not as failed renders."""
    eqs = [e for e in math.values() if e.get("kind") == "equation" and not e.get("missing")]
    secs = sum(1 for e in math.values() if e.get("kind") == "section")
    missing = sum(1 for e in math.values() if e.get("missing"))
    out = f"{sum(1 for e in eqs if e.get('img'))} of {len(eqs)} equations rendered"
    if secs:
        out += f", {secs} section labels"
    if missing:
        out += f", {missing} labels not in the notes"
    return out


def split_chunks(data, math_bucket_kb=200):
    """Split heavy view SVGs, file texts/regions and rendered math SVGs out of page data into
    on-demand JS chunk payloads: returns (shell_data, {rel_path: payload_dict})."""
    import copy

    shell = copy.deepcopy(data)
    shell["_chunked"] = True
    chunks = {}

    # 1. Views: keep lightweight metadata (key, here, nodes) in shell, move heavy svg/edge/link data to chunk
    heavy_view_keys = ("svg", "edges", "links", "xnodes", "xedges", "dot_src", "ends", "packs")
    for vk, v in sorted((shell.get("views") or {}).items()):
        moved = {}
        for k in heavy_view_keys:
            if k in v:
                moved[k] = v.pop(k)
        if moved:
            h = hashlib.sha256(vk.encode("utf-8")).hexdigest()[:12]
            rel = f"data/v_{h}.js"
            chunks[rel] = {"kind": "view", "key": vk, "fields": moved}
            v["_c"] = rel

    # 2. Files: keep stub (path, concept, layer, plain, lines, stale, hash, math) in shell,
    #    move heavy code/region/statement/occurrence/readability arrays to data/f_<hash>.js
    heavy_file_keys = ("text", "regions", "bp", "smath", "stmts", "st", "occ", "sm", "fold", "gl")
    for f in shell.get("files") or []:
        txt = f.get("text")
        if txt is not None and "lines" not in f:
            f["lines"] = txt.count("\n") + (0 if txt.endswith("\n") else 1) if txt else 0
        moved = {}
        for k in heavy_file_keys:
            if k in f:
                moved[k] = f.pop(k)
        if moved:
            h = hashlib.sha256(f["path"].encode("utf-8")).hexdigest()[:12]
            rel = f"data/f_{h}.js"
            chunks[rel] = {"kind": "file", "path": f["path"], "fields": moved}
            f["_c"] = rel

    # 3. Math: keep tiny metadata in shell, move rendered SVG images/pieces into ~math_bucket_kb buckets
    heavy_math_keys = ("img", "whole", "pieces", "lines", "w", "h")
    bucket_entries = {}
    bucket_bytes = 0
    bucket_idx = 0
    limit = max(32, int(math_bucket_kb)) * 1024

    def flush_math_bucket():
        nonlocal bucket_entries, bucket_bytes, bucket_idx
        if not bucket_entries:
            return
        rel = f"data/m_{bucket_idx:03d}.js"
        chunks[rel] = {"kind": "math", "math": bucket_entries}
        for lbl in bucket_entries:
            shell["math"][lbl]["_c"] = rel
        bucket_entries = {}
        bucket_bytes = 0
        bucket_idx += 1

    for lbl in sorted(shell.get("math") or {}):
        m = shell["math"][lbl]
        moved = {}
        for k in heavy_math_keys:
            if k in m:
                moved[k] = m.pop(k)
        if not moved:
            continue
        est = len(json.dumps(moved, separators=(",", ":"), ensure_ascii=False))
        if bucket_entries and bucket_bytes + est > limit:
            flush_math_bucket()
        bucket_entries[lbl] = moved
        bucket_bytes += est
    flush_math_bucket()

    # 4. Project docs: keep metadata in shell, move full text to data/d_<hash>.js
    for doc in shell.get("docs") or []:
        if "text" in doc:
            h = hashlib.sha256(doc["path"].encode("utf-8")).hexdigest()[:12]
            rel = f"data/d_{h}.js"
            chunks[rel] = {"kind": "doc", "path": doc["path"], "text": doc.pop("text")}
            doc["_c"] = rel

    # 5. Commit diff patches: move unified diff patches into one on-demand chunk data/diff_patches.js
    diff_obj = shell.get("diff")
    if isinstance(diff_obj, dict):
        dfiles = diff_obj.get("files") or {}
        patches = {}
        for bucket in ("modified", "renamed"):
            for item in dfiles.get(bucket) or []:
                if isinstance(item, dict) and "patch" in item:
                    p_text = item.pop("patch")
                    if p_text:
                        patches[item["path"]] = p_text
                        item["has_patch"] = True
        if patches:
            rel = "data/diff_patches.js"
            chunks[rel] = {"kind": "diff", "patches": patches}
            diff_obj["_c"] = rel

    return shell, chunks


def _escape_js_json(obj):
    blob = json.dumps(obj, separators=(",", ":"), ensure_ascii=False)
    for ch in ("<", ">", chr(0x2028), chr(0x2029)):
        blob = blob.replace(ch, BS + "u%04x" % ord(ch))
    return blob


def build_dir(db_path, out_dir, cache_dir=None, dot=None, texbin="/Library/TeX/texbin", render_math=True, log=print,
              exports=None, repo=None, max_mb=50, worktree=False, keep_root=False):
    """Write a chunked multi-file build (index.html + data/*.js + sidecar exports/*.zip) that works offline over file://."""
    from lantern.export import ExportError, make_exports

    os.makedirs(out_dir, exist_ok=True)
    if cache_dir is None:
        cache_dir = os.path.join(os.path.dirname(os.path.abspath(out_dir)), ".lantern-cache", "math")
    skip = [out_dir, cache_dir, os.path.join(os.path.dirname(os.path.abspath(out_dir)), ".lantern-cache")]
    xs = []
    if exports is None:
        # Default for --dir builds: sidecar knowledge DB and codebase zips (no index.html base64 bloat)
        for kind in ("database", "files"):
            try:
                xs.extend(make_exports(db_path, [kind], repo=repo, max_mb=max_mb, worktree=worktree, skip=skip, log=log))
            except ExportError as e:
                if kind == "files" and not worktree:
                    try:
                        xs.extend(make_exports(db_path, ["files"], repo=repo, max_mb=max_mb, worktree=True, skip=skip, log=log))
                    except ExportError as e2:
                        log(f"note: skipping default files export ({e2})")
                else:
                    log(f"note: skipping default {kind} export ({e})")
    elif exports:
        xs = make_exports(db_path, exports, repo=repo, max_mb=max_mb, worktree=worktree, skip=skip, log=log)

    sidecar_xs = []
    if xs:
        exp_dir = os.path.join(out_dir, "exports")
        os.makedirs(exp_dir, exist_ok=True)
        for x in xs:
            ep = os.path.join(exp_dir, x["name"])
            with open(ep, "wb") as f:
                f.write(x["data"])
            sidecar_xs.append({"kind": x["kind"], "name": x["name"], "size": len(x["data"]), "href": "exports/" + x["name"]})

    data = page_data(db_path, cache_dir=cache_dir, dot=dot, texbin=texbin, render_math=render_math, log=log,
                     keep_root=keep_root)
    shell, chunks = split_chunks(data)
    data_dir = os.path.join(out_dir, "data")
    os.makedirs(data_dir, exist_ok=True)
    chunk_bytes = 0
    for rel, payload in sorted(chunks.items()):
        p = os.path.join(out_dir, rel)
        js = f"window.__LANTERN_CHUNK__({json.dumps(rel)},{_escape_js_json(payload)});\n"
        with open(p, "w", encoding="utf-8") as f:
            f.write(js)
        chunk_bytes += len(js.encode("utf-8"))
    page = render_page(shell, sidecar_xs)
    index_html = os.path.join(out_dir, "index.html")
    with open(index_html, "w", encoding="utf-8") as f:
        f.write(page)
    shell_mb = len(page.encode("utf-8")) / 1e6
    total_mb = (len(page.encode("utf-8")) + chunk_bytes) / 1e6
    log(f"wrote {index_html} ({shell_mb:.2f} MB shell + {len(chunks)} chunks = {total_mb:.2f} MB total): "
        f"{len(data['concepts'])} concepts, {len(data['layers'])} layers, {len(data['files'])} files, "
        f"{len(data['views'])} views, " + _math_count(data["math"]))
    return data


def build(db_path, out_path, cache_dir=None, dot=None, texbin="/Library/TeX/texbin", render_math=True, log=print,
          exports=(), repo=None, max_mb=50, worktree=False, keep_root=False):
    """Write the page for a knowledge database to out_path and return the data embedded in it.
    dot=False skips the diagrams (lists instead); render_math=False shows every equation as its
    LaTeX source. exports names what the page's Export menu offers (files, history, database;
    see export.py); repo is where the files and history come from (default: the root recorded
    in the database); worktree takes the files from the working tree instead of the commit;
    keep_root keeps the absolute path of the indexed checkout in the page (left out by default).
    The page data itself reads only the database."""
    from lantern.export import make_exports

    if cache_dir is None:
        cache_dir = os.path.join(os.path.dirname(os.path.abspath(out_path)), ".lantern-cache", "math")
    # first, so that a missing commit or the size cap stops the build before any work
    skip = [out_path, cache_dir, os.path.join(os.path.dirname(os.path.abspath(out_path)), ".lantern-cache")]
    xs = make_exports(db_path, exports, repo=repo, max_mb=max_mb, worktree=worktree, skip=skip, log=log)
    data = page_data(db_path, cache_dir=cache_dir, dot=dot, texbin=texbin, render_math=render_math, log=log,
                     keep_root=keep_root)
    page = render_page(data, xs)
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(page)
    log(f"wrote {out_path} ({len(page) / 1e6:.1f} MB): {len(data['concepts'])} concepts, {len(data['layers'])} layers, "
        f"{len(data['layer_breaks'])} layer breaks, {len(data['files'])} files, {len(data['views'])} views, "
        + _math_count(data["math"]))
    return data


def page_data(db_path, cache_dir=None, dot=None, texbin="/Library/TeX/texbin", render_math=True, log=print,
              keep_root=True):
    """The data the page embeds, read from the knowledge database only. keep_root=False leaves the
    absolute root of the checkout out: from the views before Graphviz draws them, and from the rest
    at the end (file texts stay exactly as indexed)."""
    from lantern import kdb

    warnings = []

    def warn(msg):
        warnings.append(msg)
        log("warning: " + msg)

    st = Store(db_path)
    try:
        raw = kdb.read_content(st.db())
    except sqlite3.OperationalError:
        raise SystemExit(f"{db_path} is not a knowledge database: run lantern build-db first")
    M = kdb.read_math(st.db())
    code_tag = kdb.meta(st.db()).get("code_tag") or ""
    stored = kdb.read_extra(st.db())
    root = st.commit["root"]
    paths = {r["path"] for r in st.q("SELECT path FROM files WHERE commit_id=?", st.cid)}
    C = Content(raw, paths, warn)
    # members that are not indexed (README.md, scripts in other languages): their text as build-db read it
    extra = {}
    for p in sorted(set(C.file_concept) | set(C.file_layer)):
        if p not in paths:
            extra[p] = stored.get(p)
            if extra[p] is None:
                warn(f"{p} is a concept or layer member but is neither indexed nor readable in the checkout")
    B = Builder(st, C, extra)
    B.case_label = _test_cases(st)

    views = {"": B.concept_view(None)}
    folders = {}
    try:
        for p, t, s, d in st.db().execute("SELECT path, title, summary, description FROM folders"):
            folders["" if p == "." else p] = {"title": t or "", "summary": s or "", "description": d or ""}
    except sqlite3.OperationalError:
        pass  # a database built before folders were described
    views.update(B.folder_views(folders))
    for cid in C.concepts:
        views["c/" + cid] = B.concept_view(cid)
    for f in B.files:
        if f["path"] in C.file_concept:
            views["f/" + f["path"]] = B.file_view(f["path"])
    views["*"] = B.all_view()
    if C.layers:
        B.layer_model()
        views["L*"] = B.all_view("layer")
        views["L"] = B.layers_view()
        for lid in C.layers:
            views["l/" + lid] = B.layer_view(lid)
        if B.breaks:
            warn(f"{len(B.breaks)} layer breaks: a lower layer uses a higher one, e.g. "
                 f"{B.breaks[0]['from']} uses {B.breaks[0]['to']}")
    if not keep_root and root:
        views = _drop_root(views, root)  # before Graphviz, which escapes a dash in its output
    dot = None if dot is False else dot or shutil.which("dot") or next((p for p in ("/opt/homebrew/bin/dot", "/usr/local/bin/dot")
                                              if os.path.exists(p)), None)
    if dot:
        # no layout for a view the page never draws: a leaf concept that is the only top concept
        # (the page shows its files as a grid, e.g. "Other files" of a project without knowledge);
        # and none for a view with more boxes than DOT_MAX_NODES, which the page shows as a list
        # rather than wait minutes for Graphviz
        def undrawn(k, v):
            if k.startswith("c/") and k[2:] in C.concepts:
                c = C.concepts[k[2:]]
                if not c["children"] and c["parent"] is None and len(C.roots) == 1:
                    return "grid"
            return "big" if len(v.get("nodes") or []) > DOT_MAX_NODES else None
        skipped = {k: undrawn(k, v) for k, v in views.items()}
        skipped = {k: why for k, why in skipped.items() if why}
        for k, why in skipped.items():
            views[k].pop("packs", None)
            if why == "big":
                views[k]["big"] = len(views[k]["nodes"])
        big = sorted(k for k, why in skipped.items() if why == "big")
        if big:
            warn(f"{len(big)} views have more than {DOT_MAX_NODES} boxes and are shown as lists, e.g. {big[0] or '(top)'}")
        todo = {k: v for k, v in views.items() if k not in skipped}
        log(f"laying out {len(todo)} diagrams with {dot}")
        with ThreadPoolExecutor(max_workers=os.cpu_count() or 4) as ex:
            res = dict(zip(todo, ex.map(lambda v: run_dot_view(dot, v), todo.values())))
        bad = 0
        for k, (svg, err) in res.items():
            if svg and views[k].get("packs"):
                svg = pack_chips(svg, views[k]["packs"], views[k]["fcols"])
            views[k].pop("packs", None)
            views[k]["svg"] = svg_tokens(svg) if svg else svg
            if err:
                bad += 1
                if bad <= 3:
                    warn(f"dot failed on view {k or '(top)'}: {err.strip()[:200]}")
        escape_sides(views, C)
    else:
        warn("Graphviz 'dot' not found: the page lists nodes and links instead of drawing diagrams "
             "(brew install graphviz)")

    # ---- math labels the page will show
    labels = set()
    for c in C.concepts.values():
        labels.update(c["math"])
    anchors = M["anchors"]
    anchor_by_file, anchor_by_sym = defaultdict(list), defaultdict(list)
    for a in anchors:
        labels.add(a["label"])
        anchor_by_file[a["file"]].append(a["label"])
        for s in a["symbols"]:
            # a symbol name is not unique (every program has a main): an anchor that names its file
            # applies only to the symbol of that name in that file
            anchor_by_sym[(a["file"] if a["file"] not in ("", "-") else None, s)].append(a["label"])
    for e in C.symbols.values():
        labels.update(e.get("math") or [])
    tag_re = code_tag_re(code_tag)
    for f in B.files:
        labels.update(tag_re.findall(f["text"]))
    for t in extra.values():
        labels.update(tag_re.findall(t or ""))

    # ---- symbols
    sym_out = {}
    file_idx = {f["id"]: i for i, f in enumerate(B.files)}
    lines_of = {f["id"]: f["text"].split("\n") for f in B.files}
    used = set()
    # one explanation may cover several symbols of one name (overloads, declaration and definition):
    # it is up to date when its hash matches any of them
    entry_hashes = defaultdict(set)
    for s in B.syms:
        e = B.sym_content(s)
        if e and e.get("sha256"):
            entry_hashes[id(e)] |= _symbol_hashes(s, lines_of[s["file_id"]])
    for s in B.syms:
        path = B.file_by_id[s["file_id"]]["path"]
        e = B.sym_content(s) or {}
        if e:
            used.add(f"{s['qualified_name']}@{path}" if f"{s['qualified_name']}@{path}" in C.symbols
                     else s["qualified_name"])
        rec = {"q": s["qualified_name"], "k": s["kind"], "f": file_idx[s["file_id"]], "l": s["start_line"],
               "e": s["end_line"], "nl": s["name_line"], "d": s["is_defined"], "o": 1 if s["id"] in B.outline else 0}
        if s["signature"]:
            rec["sig"] = s["signature"]
        tc = B.case_label.get(s["id"]) or catch2_name(s["name"], lines_of[s["file_id"]], s["start_line"])
        if tc:
            rec["q"], rec["tc"] = tc, 1
        if e.get("plain"):
            rec["p"] = e["plain"]
            if e.get("sha256") and e["sha256"] not in entry_hashes[id(e)]:
                rec["stale"] = 1
        math = list(dict.fromkeys((e.get("math") or []) + anchor_by_sym.get((path, s["qualified_name"]), [])
                                  + anchor_by_sym.get((None, s["qualified_name"]), [])))
        if math:
            rec["m"] = math
        if B.callers.get(s["id"]):
            rec["cr"] = sorted(B.callers[s["id"]].items(), key=lambda x: -x[1])[:40]
        if B.callees.get(s["id"]):
            rec["ce"] = sorted(B.callees[s["id"]].items(), key=lambda x: -x[1])[:40]
        sym_out[s["id"]] = rec
    unused = [k for k in C.symbols if k not in used]
    if unused:
        warn(f"{len(unused)} symbol notes match nothing in the index, e.g. {unused[:3]}")

    occ = defaultdict(list)
    for r in st.db().execute("SELECT file_id, start_line, start_col, end_col, symbol_id, role FROM occurrences "
                             "WHERE commit_id=? AND start_line=end_line ORDER BY file_id, start_line, start_col",
                             (st.cid,)):
        occ[r[0]].append([r[1], r[2], r[3], r[4], r[5][0]])

    def noted_symbol(path, a, b):
        """(note, symbol id) of the largest symbol with a written note that starts on the first lines of a..b
        and ends inside it, or None."""
        f = B.file_by_path.get(path)
        best = None
        for s in (B.syms_by_file.get(f["id"]) or []) if f else []:
            sa, sb = s["start_line"] or 0, s["end_line"] or 0
            if a <= sa <= a + 2 and sb <= b:
                e = B.sym_content(s) or {}
                if e.get("plain") and (best is None or sb - sa > best[0]):
                    best = (sb - sa, e["plain"], s["id"])
        return (best[1], best[2]) if best else None

    def regions_of(path, text):
        """The written regions of one file: line ranges with a kind, a title
        and plain text, nested by "parent"; a range whose sha256 no longer matches is marked stale."""
        out = []
        raw = C.regions.get(path) or []
        lines = (text or "").split("\n")
        for i, g in enumerate(raw):
            try:
                a, b = int(g["lines"][0]), int(g["lines"][1])
            except (KeyError, TypeError, ValueError, IndexError):
                warn(f"region {i} of {path} has no valid lines; skipped")
                out.append(None)
                continue
            if not (1 <= a <= b <= len(lines)):
                warn(f"region {i} of {path}: lines {a}-{b} are outside the file; skipped")
                out.append(None)
                continue
            r = {"a": a, "b": b, "k": g.get("kind") or "section", "t": g.get("title") or "", "p": g.get("plain") or "",
                 "par": g.get("parent")}
            if g.get("kind") == "auto":
                own = noted_symbol(path, a, b)
                if own:  # a generated region of a symbol with a written note shows that note
                    r["p"], r["sn"] = own
            if g.get("math"):
                r["m"] = list(g["math"])
            if g.get("sha256"):
                block = "\n".join(lines[a - 1:b])
                if g["sha256"] not in (sha256_text(block), sha256_text(block + "\n")):
                    r["stale"] = 1
            out.append(r)
        for r in out:
            if r and r["par"] is not None and not (isinstance(r["par"], int) and 0 <= r["par"] < len(out) and out[r["par"]]):
                r["par"] = None
        return [r if r else {"a": 0, "b": -1, "k": "skip", "t": "", "p": "", "par": None} for r in out]

    for p in C.regions:
        if p not in B.file_by_path and p not in extra:
            warn(f"regions are given for {p}, which is not on the page")
    from lantern.backends.config_backend import redact_config_text

    files_out = []
    for f in B.files:
        e = C.files.get(f["path"]) or {}
        lang = f["language"] or ""
        display_text = (
            redact_config_text(f["text"], lang)
            if lang in ("toml", "json", "jsonc", "yaml") and f["text"]
            else f["text"]
        )
        rec = {"path": f["path"], "concept": C.file_concept.get(f["path"]), "layer": C.file_layer.get(f["path"]),
               "lang": lang, "hash": f["sha256"] or "",
               "text": display_text, "occ": occ.get(f["id"], []), "modified": f["modified"],
               "math": list(dict.fromkeys(anchor_by_file.get(f["path"], [])))}
        if f["path"] in C.regions:
            rec["regions"] = regions_of(f["path"], f["text"])
            for r in rec["regions"]:
                labels.update(r.get("m", []))
        if e.get("plain"):
            rec["plain"] = e["plain"]
            if e.get("sha256") and e["sha256"] != f["sha256"]:
                rec["stale"] = 1
        files_out.append(rec)
    for p, text in extra.items():
        e = C.files.get(p) or {}
        elang = os.path.splitext(p)[1][1:]
        display_text = (
            redact_config_text(text, elang)
            if text is not None and elang.lower() in ("toml", "json", "jsonc", "yaml", "yml")
            else text
        )
        rec = {"path": p, "concept": C.file_concept.get(p), "layer": C.file_layer.get(p),
               "lang": elang, "hash": sha256_text(text) if text is not None else "",
               "text": display_text,
               "occ": [], "math": anchor_by_file.get(p, []), "unindexed": 1, "plain": e.get("plain", "")}
        if p in C.regions:
            rec["regions"] = regions_of(p, text)
            for r in rec["regions"]:
                labels.update(r.get("m", []))
        if text is not None and e.get("sha256") and e["sha256"] != sha256_text(text):
            rec["stale"] = 1
        files_out.append(rec)

    rd = read_readability(st.db())
    for g in rd["glossary"].values():
        if g.get("m"):
            labels.add(g["m"])
    eqs = build_math(M, labels, cache_dir, texbin, log, render_math) if M["present"] else {}
    pdf_url = M["pdf_url"]
    if pdf_url and not keep_root:
        # a file:// link names the build machine's folders: link the PDF by its file name, beside the page
        from urllib.parse import quote, unquote, urlparse
        name = os.path.basename(unquote(urlparse(pdf_url).path))
        pdf_url = quote(name)
        log(f"the notes PDF is linked as {name}: put it next to the page (--keep-root links it where it is)")
    missing = [k for k, e in eqs.items() if e.get("missing")]
    if missing:
        warn(f"{len(missing)} math labels are not in the notes, e.g. {missing[:3]}")

    # statements of each function body (libclang), for the standard-form notes and the abstraction
    stmts = defaultdict(dict)
    nest = {}
    try:
        rows = st.db().execute("SELECT file_id, symbol_id, start_line, end_line, kind, parent_idx, parts FROM statements "
                               "WHERE commit_id=? ORDER BY symbol_id, idx", (st.cid,)).fetchall()
    except sqlite3.OperationalError:
        rows = []  # a database indexed before statements were recorded
    for fid, sid, a, b, kind, par, parts in rows:
        lst = stmts[fid].setdefault(str(sid), [])
        lst.append([a, b, kind, par, json.loads(parts or "{}")])
    for fid, by in stmts.items():
        for sid, lst in by.items():
            depth = [0] * len(lst)
            for i, s in enumerate(lst):
                if s[3] is not None and 0 <= s[3] < i:
                    depth[i] = depth[s[3]] + 1
            nest[int(sid)] = max(depth) + 1 if depth else 0
    for i, f in enumerate(B.files):
        if stmts.get(f["id"]):
            files_out[i]["st"] = stmts[f["id"]]
    for sid, d in nest.items():
        if sid in sym_out and d > 1:
            sym_out[sid]["nest"] = d

    # Key orchestrator / entry-point functions that have structured branching/looping control flow
    from lantern.prepare.util import DEFAULTS as _PREP_DEF, is_auxiliary_path, is_test_path
    _ctrl_kinds = {"if", "for", "range_for", "while", "do", "switch", "try"}
    _ep_names = {"main", "run", "execute", "step", "advance", "solve", "serve", "cli", "dispatch", "handle", "start", "init"}
    _flow_cands = []
    for fid, by in stmts.items():
        fpath = B.file_by_id[fid]["path"] if fid in B.file_by_id else ""
        if not fpath or is_test_path(fpath, _PREP_DEF) or is_auxiliary_path(fpath, _PREP_DEF):
            continue
        lid = C.file_layer.get(fpath)
        if lid and C.layers.get(lid, {}).get("side"):
            continue
        for sid_s, lst in by.items():
            sid = int(sid_s)
            so = sym_out.get(sid)
            if not so or not so.get("d"):
                continue
            ctrl_n = sum(1 for row in lst if row[2] in _ctrl_kinds)
            if len(lst) < 3 or (ctrl_n < 2 and len(lst) < 5):
                continue
            short = (so.get("q") or "").split("::")[-1].split(".")[-1].lower()
            is_ep = 1 if (short in _ep_names or short.startswith(("run_", "step_", "main_"))) else 0
            fan_out = len(so.get("ce") or [])
            score = (is_ep * 25.0) + min(fan_out, 20) * 1.8 + min(ctrl_n, 20) * 1.2 + min(nest.get(sid, 1), 6) * 1.5
            _flow_cands.append((score, fan_out, ctrl_n, fpath, sid))
    _flow_cands.sort(key=lambda x: (-x[0], -x[1], -x[2], x[3], x[4]))
    entry_flows = []
    _seen_ep_files = {}
    for _, _, _, fp, sid in _flow_cands:
        if _seen_ep_files.get(fp, 0) >= 2:
            continue
        _seen_ep_files[fp] = _seen_ep_files.get(fp, 0) + 1
        entry_flows.append(sid)
        if len(entry_flows) >= 8:
            break

    xref, mentions = resolve_refs(C, B, sym_out, files_out, eqs, warn)
    attach_readability(rd, C, sym_out, files_out, ref_resolver(C, B, sym_out, files_out, eqs))
    # inline math: the math symbols of code identifiers and $...$ spans of the written text
    inline = [m["tex"] for ms in rd["symmath"].values() for m in ms]
    for _, t in texts_of(C, files_out, sym_out):
        masked = INLINE_MASK.sub(" ", t or "")
        for expr in INLINE_MATH.findall(masked):
            s = expr.strip()
            # Skip whitespace-only or plain currency/prose spans
            if s and not re.match(r"^\d[\d,.\s]*$", s):
                inline.append(expr)
    imath = build_inline_math(inline, M["macros"], cache_dir, texbin, log, render_math) if M["present"] else {}

    # file to file links for the architecture views: [from, to, includes, calls, other references]
    dep = defaultdict(lambda: [0, 0, 0])
    for (fa, fb), (calls, other) in B.flinks.items():
        d = dep[(B.file_by_id[fa]["path"], B.file_by_id[fb]["path"])]
        d[1] += calls
        d[2] += other
    for (fa, fb), n in B.finc.items():
        dep[(B.file_by_id[fa]["path"], B.file_by_id[fb]["path"])][0] += n
    fdeps = [[a, b] + v for (a, b), v in sorted(dep.items()) if a != b]
    docs = kdb.read_docs(st.db())
    stats = kdb.read_statistics(st.db())
    reviews = kdb.read_reviews(st.db())
    diff = kdb.read_diff(st.db())
    tours = kdb.read_tours(st.db())
    m = st.meta()
    data = {
        "project": {"title": C.project.get("title") or m["project"], "plain": C.project.get("plain", ""),
                    "root": root, "commit": m["commit"], "branch": m["branch"], "dirty": m["dirty"],
                    "indexed_at": m["indexed_at"], "indexer": m["indexer"]},
        "concepts": C.concepts, "roots": C.roots, "flows": C.flows, "files": files_out, "symbols": sym_out,
        "views": views, "math": eqs, "pdf": pdf_url, "warnings": warnings, "code_tag": code_tag,
        "layers": C.layers, "layer_order": getattr(C, "layer_order", []),
        "layer_breaks": getattr(B, "breaks", []),
        "ext_use": {p: u for p, u in getattr(B, "ext_use", {}).items()},
        "xref": xref, "mentions": mentions, "facts": dict(C.facts),
        "folders": folders, "fdeps": fdeps, "glossary": rd["glossary"], "project_gl": rd["gm"].get("top", {}), "imath": imath,
        "entry_flows": entry_flows,
        "docs": docs, "stats": stats, "reviews": reviews, "diff": diff, "tours": tours,
    }
    st.close()
    if not keep_root:
        # the builder's own folders, also inside the indexer's names and in the diagrams
        data["project"].pop("root", None)
        if root:
            data = _drop_root(data, root)
    return data


def read_readability(db):
    """The readability data of build-db: glossary terms, where they occur in the written text, the math
    symbol of code identifiers and the boilerplate spans. Empty when the database predates them."""
    out = {"glossary": {}, "gm": defaultdict(dict), "symmath": defaultdict(list), "boiler": defaultdict(list)}

    def rows(sql):
        try:
            return db.execute(sql).fetchall()
        except sqlite3.OperationalError:
            return []
    for tid, term, aliases, plain, label, symbol in rows("SELECT id, term, aliases, plain, math_label, symbol FROM glossary ORDER BY seq"):
        g = {"t": term, "p": plain}
        al = [a[0] for a in json.loads(aliases or "[]") if a and a[0] != term]
        if al:
            g["a"] = al
        if label:
            g["m"] = label
        if symbol:
            g["s"] = symbol
        out["glossary"][tid] = g
    for target, field, off, ln, tid in rows("SELECT target, field, offset_utf16, length_utf16, term_id FROM glossary_matches "
                                            "ORDER BY target, field, offset_utf16"):
        out["gm"][target].setdefault(field, []).append([off, ln, tid])
    for path, ident, short, math, meaning, label, role, found in rows(
            "SELECT path, identifier, short, math, meaning, label, role, found FROM symbol_math_by_identifier "
            "WHERE found IN ('exact', 'member', 'companion') ORDER BY path, identifier"):
        out["symmath"][path].append({"i": ident, "s": short, "tex": math, "mean": meaning or "", "m": label or "", "role": role})
    # mentions ride along with the glossary matches: [offset, length, "@" + page key, kind]
    for target, field, off, ln, ref, kind in rows("SELECT target, field, offset_utf16, length_utf16, ref, kind FROM mentions "
                                                  "WHERE kind != 'link' ORDER BY target, field, offset_utf16"):
        k, _, a = ref.partition(":")
        key = {"concept": "c", "layer": "l", "folder": "d", "file": "f", "symbol": "s"}.get(k)
        if key:
            out["gm"][target].setdefault(field, []).append([off, ln, "@" + key + ":" + a, kind])
    for t in out["gm"].values():
        for fl in t.values():
            fl.sort(key=lambda g: g[0])
    for path, a, b, kind, count in rows("SELECT path, start_line, end_line, kind, count FROM boilerplate ORDER BY path, start_line"):
        out["boiler"][path].append([a, b, kind, count])
    return out


def attach_readability(rd, C, sym_out, files_out, resolve):
    """Glossary occurrences onto the items whose text holds them (field -> [[offset, length, term id]]),
    boilerplate spans and code symbols onto the files, and a page link onto each glossary term."""
    gm = rd["gm"]
    for cid, c in C.concepts.items():
        if gm.get("concept:" + cid):
            c["gl"] = gm["concept:" + cid]
    for lid, l in C.layers.items():
        if gm.get("layer:" + lid):
            l["gl"] = gm["layer:" + lid]
    for fl in C.flows:
        g = gm.get(f"flow:{fl.get('from')}>{fl.get('to')}")
        if g:
            fl["gl"] = g
    for f in files_out:
        p = f["path"]
        if gm.get("file:" + p):
            f["gl"] = gm["file:" + p]
        for r in f.get("regions") or []:
            g = gm.get(f"region:{p}:{r['a']}-{r['b']}")
            if g:
                r["gl"] = g
        if rd["boiler"].get(p):
            f["bp"] = rd["boiler"][p]
        if rd["symmath"].get(p):
            f["sm"] = rd["symmath"][p]
    for s in sym_out.values():
        g = gm.get(f"symbol:{s['q']}@{files_out[s['f']]['path']}")
        if g:
            s["gl"] = g
    for g in rd["glossary"].values():
        h = resolve(g["s"]) if g.get("s") else None
        if h:
            g["h"] = h


REF = re.compile(r"\[\[([^\]]+)\]\]|`([^`\n]+)`")


def citation_resolver(C, sym_out, files_out, eqs, cases=(), docs=None, records=None, commits=None):
    """The shared resolver of lantern/citations.py over the page data (symbol ids are the page's)."""
    from lantern.citations import Resolver

    syms = [(sid, s["q"], s["q"].replace(".", "::").split("::")[-1], files_out[s["f"]]["path"], s["d"], s.get("k"))
            for sid, s in sym_out.items()]
    documented = {sid for sid, s in sym_out.items() if s.get("p") or s.get("o")}
    labels = {k for k, v in eqs.items() if not v.get("missing")}
    return Resolver(syms, {f["path"]: None for f in files_out}, labels, C.concepts, C.layers, cases, docs, records,
                    commits, documented=documented)


def page_link(ref):
    """The page link of a resolved citation ("#c/id", "#l/id", "#f/path", "#d/folder", "#s/id", "#eq/label"),
    or None when it resolves to nothing the page shows (documents, records, commits)."""
    if not ref.ok:
        return None
    k, t = ref.kind, ref.target
    if k in ("symbol", "calls", "called-by"):
        return f"#s/{t[0]}" if t and (k == "symbol" or len(t) == 1) else None
    if k in ("file", "lines", "case"):
        return "#f/" + (t if k == "file" else t[0] if k == "lines" else t[1])
    prefix = {"concept": "#c/", "layer": "#l/", "folder": "#d/", "label": "#eq/", "eq": "#eq/"}.get(k)
    return prefix + t if prefix else None


def ref_resolver(C, B, sym_out, files_out, eqs):
    """name -> page link or None, by the shared citation resolver (lantern/citations.py): a concept or layer
    id, a file path, a folder, an equation label, a qualified name, 'name@path', a partly qualified name
    that ends exactly one qualified name, or a short name that only one documented symbol has."""
    res = citation_resolver(C, sym_out, files_out, eqs)

    def resolve(name):
        return page_link(res.resolve(name))
    resolve.ok = lambda name: res.resolve(name).ok  # resolves, with or without a place on the page
    return resolve


INLINE_MASK = re.compile(r"`[^`\n]*`|\[\[[^\]]+\]\]")
INLINE_MATH = re.compile(r"(?<!\\)\$([^$\n]+)\$")


def texts_of(C, files_out, sym_out):
    """Every written text the page shows, with the page it belongs to: [(href, text)]."""
    texts = [("#", C.project.get("plain", ""))]
    for cid, c in C.concepts.items():
        texts.append(("#c/" + cid, c["plain"] or ""))
    for fl in C.flows:
        texts.append(("#c/" + fl["from"], fl["label"]))
    for lid, l in C.layers.items():
        texts.append(("#l/" + lid, l["plain"] or ""))
    for f in files_out:
        texts.append(("#f/" + f["path"], f.get("plain") or ""))
        for g in f.get("regions") or []:
            texts.append(("#f/" + f["path"], (g.get("t") or "") + " " + (g.get("p") or "")))
    for sid, s in sym_out.items():
        if s.get("p"):
            texts.append((f"#s/{sid}", s["p"]))
    return texts


def resolve_refs(C, B, sym_out, files_out, eqs, warn):
    """Links for the references in the written text: [[name]] always, `name` when it resolves. Returns
    {name: link} and, for each target, the places whose text mentions it ("Mentioned in")."""
    resolve = ref_resolver(C, B, sym_out, files_out, eqs)
    texts = texts_of(C, files_out, sym_out)
    xref, mentions, missing = {}, defaultdict(list), set()
    for src, t in texts:
        for m in REF.finditer(t or ""):
            name = (m.group(1) or m.group(2)).split("|")[0]
            if name in xref:
                link = xref[name]
            else:
                link = resolve(name)
                if link:
                    xref[name] = link
                elif m.group(1) and not resolve.ok(name):
                    missing.add(name)
            if link and link != src and src not in mentions[link]:
                mentions[link].append(src)
    if missing:
        warn(f"{len(missing)} [[references]] in the knowledge resolve to nothing and show as text, e.g. {sorted(missing)[:3]}")
    return xref, dict(mentions)


def render_page(data, exports=()):
    from lantern.export import export_tags

    def read(n):
        with open(os.path.join(VIEWER, n), encoding="utf-8") as f:
            return f.read()

    def read_opt(n):
        p = os.path.join(VIEWER, n)
        if not os.path.isfile(p):
            return ""
        with open(p, encoding="utf-8") as f:
            return f.read()

    blob = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
    # safe inside <script>: no '</script>', no raw line separators
    for ch in ("<", ">", chr(0x2028), chr(0x2029)):
        blob = blob.replace(ch, BS + "u%04x" % ord(ch))
    assist_js = read_opt("assistant.js")
    fill = {"<!--TITLE-->": html.escape(data["project"]["title"]) + " | Lantern", "<!--EXPORTS-->": export_tags(exports),
            "/*CSS*/": graph_css() + read("viewer.css") + read_opt("assistant.css"),
            "/*JS*/": read("viewer.js") + ("\n/* lantern-assistant */\n" + assist_js if assist_js else ""), "/*DATA*/": blob}
    # one pass over the template only, each placeholder once: nothing filled in is searched again,
    # so a title or a project text that holds a placeholder stays text
    done = set()

    def put(m):
        if m.group(0) in done:
            return m.group(0)
        done.add(m.group(0))
        return fill[m.group(0)]
    return re.sub("|".join(map(re.escape, fill)), put, read("page.html"))

