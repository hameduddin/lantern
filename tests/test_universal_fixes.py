"""Unit tests for universal pipeline fixes:
- root concept & stats summary formatting
- recursive LaTeX math discovery, preamble macros, and zero-config code-tag linking
- debiased function PageRank, auxiliary-path tiering in centrality/select_scope/scc_layers
- entry-point runpath execution stage extraction
"""

import json
import os
import re
import shutil
import sqlite3
import tempfile
import unittest

from lantern import build as B
from lantern import kdb
from lantern.generate.baseline import _readme_summary
from lantern.generate.driver import run_generation, select_scope
from lantern.generate.precompute import extract_runpath_stages, scc_layers
from lantern.index import run_index
from lantern.prepare.run import prepare
from tests.test_generate import MockGenerateBackend

TEXBIN = "/Library/TeX/texbin"


def _has_tex():
    return all(shutil.which(t, path=TEXBIN) or shutil.which(t) for t in ("latex", "dvisvgm"))


class TestUniversalFixes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lantern_univ_test_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_readme_summary_handles_nested_stats_dict(self):
        empty_repo = os.path.join(self.tmp, "empty_repo")
        os.makedirs(empty_repo)
        stats = {
            "files": {
                "by_language": {
                    "cpp": {"files": 12, "lines": 2400},
                    "python": {"files": 5, "lines": 600},
                }
            }
        }
        summary = _readme_summary(empty_repo, "myproj", stats)
        self.assertNotIn("{", summary)
        self.assertIn("17 indexed source files", summary)
        self.assertIn("3000 lines", summary)

    def test_recursive_tex_preamble_macros_and_auto_code_tag(self):
        repo = os.path.join(self.tmp, "math_repo")
        os.makedirs(os.path.join(repo, "src"))
        math_dir = os.path.join(self.tmp, "math_notes")
        os.makedirs(os.path.join(math_dir, "sections"))

        with open(os.path.join(repo, "lantern.toml"), "w", encoding="utf-8") as f:
            f.write('[project]\nname = "mathdemo"\n[index]\nlanguages = ["python"]\n')
        with open(os.path.join(repo, "src", "kernel.py"), "w", encoding="utf-8") as f:
            f.write(
                'def step(x):\n'
                '    # Implements [EQ model:update] and [EQ sec:theory]\n'
                '    # Unrelated [NOTE not-a-label] must be ignored\n'
                '    return x + 1\n'
            )

        with open(os.path.join(math_dir, "notes.tex"), "w", encoding="utf-8") as f:
            f.write(
                "\\documentclass{article}\n"
                "\\newcommand{\\dt}{\\Delta t}\n"
                "\\newcommand{\\mysec}[2]{\\section{#1}\\label{#2}}\n"
                "\\begin{document}\n"
                "\\input{sections/model}\n"
                "\\end{document}\n"
            )
        with open(os.path.join(math_dir, "sections", "model.tex"), "w", encoding="utf-8") as f:
            f.write(
                "\\section{Model Theory}\\label{sec:theory}\n"
                "\\begin{equation}\\label{model:update}\n"
                "x_{n+1} = x_n + \\dt\n"
                "\\end{equation}\n"
                "\\begin{theorem}\\label{thm:stable}\n"
                "Stable.\n"
                "\\end{theorem}\n"
            )
        with open(os.path.join(math_dir, "notes.pdf"), "wb") as f:
            f.write(b"%PDF-1.4\n")

        tex = B.read_tex(math_dir)
        self.assertIn("model:update", tex)
        self.assertIn("sec:theory", tex)
        self.assertIn("thm:stable", tex)
        self.assertNotIn("#2", tex)
        self.assertEqual(tex["model:update"]["tex"], "sections/model.tex")

        macros = B.read_tex_macros(math_dir)
        self.assertIn("\\newcommand{\\dt}{\\Delta t}", macros)
        self.assertNotIn("\\label{#2}", macros)

        idx = os.path.join(self.tmp, "idx.sqlite")
        pkg = os.path.join(self.tmp, "pkg")
        kdir = os.path.join(self.tmp, "knowledge")
        db_out = os.path.join(self.tmp, "out.lantern.sqlite")
        run_index(repo, db_path=idx, log=lambda _: None)
        prepare(repo, pkg, index=idx, log=lambda _: None)
        run_generation(pkg, kdir, repo, level=0, backend=MockGenerateBackend(), log=lambda _: None)
        kdb.build_db(idx, kdir, db_out, math_dir=math_dir, log=lambda _: None)

        con = sqlite3.connect(db_out)
        try:
            labels = {r[0] for r in con.execute("SELECT label FROM math_labels")}
            tags = {r[0] for r in con.execute("SELECT label FROM im_tags")}
            meta = kdb.meta(con)
        finally:
            con.close()

        self.assertIn("model:update", labels)
        self.assertIn("thm:stable", labels)
        self.assertEqual(tags, {"model:update", "sec:theory"})
        self.assertEqual(meta.get("code_tag"), "EQ")
        self.assertTrue(meta.get("pdf_url", "").endswith("notes.pdf"))
        self.assertIn("\\newcommand{\\dt}", meta.get("math_macros", ""))

    def test_debiased_centrality_auxiliary_tiering_layers_and_runpaths(self):
        repo = os.path.join(self.tmp, "app_repo")
        os.makedirs(os.path.join(repo, "src"))
        os.makedirs(os.path.join(repo, "verification"))
        os.makedirs(os.path.join(repo, "tests"))

        with open(os.path.join(repo, "lantern.toml"), "w", encoding="utf-8") as f:
            f.write('[project]\nname = "appdemo"\n[index]\nlanguages = ["python"]\n')
        with open(os.path.join(repo, "src", "low.py"), "w", encoding="utf-8") as f:
            f.write("def core_op(v):\n    return v * 2\n")
        with open(os.path.join(repo, "src", "mid.py"), "w", encoding="utf-8") as f:
            f.write("from src.low import core_op\n\ndef compute(v):\n    return core_op(v) + 1\n")
        with open(os.path.join(repo, "src", "main.py"), "w", encoding="utf-8") as f:
            f.write(
                "from src.mid import compute\n\n"
                "def run_app():\n"
                "    return compute(5)\n\n"
                'if __name__ == "__main__":\n'
                "    run_app()\n"
            )
        # Standalone auxiliary verification script with 25 uncalled helper functions
        aux_lines = [f"def helper_{i}(x):\n    return x + {i}\n" for i in range(25)]
        aux_lines.append('if __name__ == "__main__":\n    helper_0(1)\n')
        with open(os.path.join(repo, "verification", "oracle.py"), "w", encoding="utf-8") as f:
            f.write("\n".join(aux_lines))
        with open(os.path.join(repo, "tests", "test_app.py"), "w", encoding="utf-8") as f:
            f.write("from src.mid import compute\n\ndef test_compute():\n    assert compute(2) == 5\n")

        idx = os.path.join(self.tmp, "app_idx.sqlite")
        pkg = os.path.join(self.tmp, "app_pkg")
        kdir = os.path.join(self.tmp, "app_know")
        run_index(repo, db_path=idx, log=lambda _: None)
        prepare(repo, pkg, index=idx, log=lambda _: None)

        # 1. Debiased centrality: production code outranks 25-function standalone verification script
        with open(os.path.join(pkg, "evidence", "centrality_files.json"), encoding="utf-8") as f:
            cent = json.load(f)
        by_path = {r["path"]: r for r in cent}
        self.assertTrue(by_path["verification/oracle.py"]["auxiliary"])
        self.assertFalse(by_path["src/low.py"]["auxiliary"])
        self.assertLess(by_path["src/low.py"]["rank"], by_path["verification/oracle.py"]["rank"])
        self.assertEqual(by_path["verification/oracle.py"]["function_pagerank"], 0.0)

        # 2. select_scope top:2 selects production files, not verification/oracle.py
        top2 = select_scope(pkg, None, only="top:2")
        self.assertNotIn("verification/oracle.py", top2)
        self.assertTrue(all(p.startswith("src/") for p in top2))

        # 3. scc_layers puts unreferenced verification/oracle.py into side["auxiliary"], keeping main stack clean
        draft = scc_layers(pkg)
        self.assertIn("auxiliary", draft["side"])
        self.assertIn("verification/oracle.py", draft["side"]["auxiliary"]["members"])
        main_members = {p for b in draft["bands"] for p in b["members"]}
        self.assertNotIn("verification/oracle.py", main_members)
        self.assertEqual(draft["breaks"], [])

        # 4. Runpath stage extraction finds production execution sequence src/main.py -> src/mid.py -> src/low.py
        concepts = [
            {"id": "system", "title": "App", "parent": None, "members": []},
            {"id": "entry", "title": "Entry", "parent": "system", "members": ["src/main.py"]},
            {"id": "logic", "title": "Logic", "parent": "system", "members": ["src/mid.py"]},
            {"id": "core", "title": "Core", "parent": "system", "members": ["src/low.py"]},
        ]
        rp = extract_runpath_stages(pkg, concepts)
        self.assertTrue(rp["transitions"])
        self.assertIn(("entry", "logic"), rp["transitions"])
        self.assertIn(("logic", "core"), rp["transitions"])

        # 5. Full L1 generation syncs root concept plain text from project_goals (no raw dict)
        st = run_generation(pkg, kdir, repo, level=1, backend=MockGenerateBackend(),
                            cache_dir=os.path.join(self.tmp, "cache"), log=lambda _: None)
        self.assertEqual(st["check_errors"], 0, st.get("check_error_samples"))
        with open(os.path.join(kdir, "concepts.json"), encoding="utf-8") as f:
            cons = json.load(f)["concepts"]
        root = next(c for c in cons if c.get("parent") is None)
        self.assertNotIn("{", root["plain"])

    def test_review_edge_cases_check_math_macros_aux_only_repo_and_runpaths(self):
        from lantern.check import check as run_check

        # 1. check.py recognizes nested .tex labels and .aux-only labels, and filters empty/# .aux labels
        repo = os.path.join(self.tmp, "edge_repo")
        os.makedirs(os.path.join(repo, "tools"))
        math_dir = os.path.join(self.tmp, "edge_math")
        os.makedirs(os.path.join(math_dir, "sections"))

        with open(os.path.join(repo, "lantern.toml"), "w", encoding="utf-8") as f:
            f.write('[project]\nname = "tooldemo"\n[index]\nlanguages = ["python"]\n')
        with open(os.path.join(repo, "tools", "cli.py"), "w", encoding="utf-8") as f:
            f.write(
                "def run_tool():\n"
                "    # [NOTE state] should not hijack tag; [EQ core:rule] should win\n"
                "    return 1\n\n"
                'if __name__ == "__main__":\n'
                "    run_tool()\n"
            )

        with open(os.path.join(math_dir, "preamble.tex"), "w", encoding="utf-8") as f:
            f.write(
                "\\newcommand{\\dt}{\\Delta t}\n"
                "\\newcommand{\\dt}{\\delta t}\n"  # duplicate name must be deduplicated
                "\\renewcommand{\\headrulewidth}{0pt}\n"  # renewcommand must be skipped
            )
        with open(os.path.join(math_dir, "sections", "s1.tex"), "w", encoding="utf-8") as f:
            f.write(
                "\\section{State}\\label{state}\n"
                "\\begin{equation}\\label{core:rule}\n"
                "y = \\dt\n"
                "\\end{equation}\n"
            )
        with open(os.path.join(math_dir, "doc.aux"), "w", encoding="utf-8") as f:
            f.write(
                "\\newlabel{}{{1}{1}{}{section.1}{}}\n"
                "\\newlabel{#bad}{{1}{1}{}{section.1}{}}\n"
                "\\newlabel{aux:only}{{2.1}{5}{}{equation.2.1}{}}\n"
            )

        macros = B.read_tex_macros(math_dir)
        self.assertEqual(macros.count("\\dt"), 1)
        self.assertNotIn("headrulewidth", macros)

        idx = os.path.join(self.tmp, "edge_idx.sqlite")
        pkg = os.path.join(self.tmp, "edge_pkg")
        kdir = os.path.join(self.tmp, "edge_know")
        db_out = os.path.join(self.tmp, "edge.lantern.sqlite")
        run_index(repo, db_path=idx, log=lambda _: None)
        prepare(repo, pkg, index=idx, log=lambda _: None)

        # Repo living ONLY under tools/: scc_layers must keep it in main bands, NOT side["auxiliary"]
        draft = scc_layers(pkg)
        self.assertNotIn("auxiliary", draft["side"])
        self.assertTrue(draft["bands"])

        run_generation(pkg, kdir, repo, level=0, backend=MockGenerateBackend(), log=lambda _: None)
        # Cite nested .tex label and .aux-only label in a file note, then run lantern check
        fjson = os.path.join(kdir, "files", "tools", "cli.py.json")
        with open(fjson, encoding="utf-8") as f:
            doc = json.load(f)
        doc["note"]["plain"] = "Implements [[core:rule]] and [[aux:only]]."
        with open(fjson, "w", encoding="utf-8") as f:
            json.dump(doc, f, indent=2)
        errs = run_check(kdir, idx, repo, math_dir=math_dir, log=lambda _: None)
        self.assertEqual(errs, [])

        kdb.build_db(idx, kdir, db_out, math_dir=math_dir, log=lambda _: None)
        con = sqlite3.connect(db_out)
        try:
            labels = {r[0] for r in con.execute("SELECT label FROM math_labels")}
            tags = {r[0] for r in con.execute("SELECT label FROM im_tags")}
            meta = kdb.meta(con)
        finally:
            con.close()
        self.assertIn("aux:only", labels)
        self.assertNotIn("", labels)
        self.assertNotIn("#bad", labels)
        self.assertEqual(meta.get("code_tag"), "EQ")
        self.assertEqual(tags, {"core:rule"})

        # 2. Tab-indented runpaths and C++ names with spaces parse cleanly
        rp_pkg = os.path.join(self.tmp, "rp_pkg")
        os.makedirs(os.path.join(rp_pkg, "skeleton", "runpaths"))
        with open(os.path.join(rp_pkg, "skeleton", "entry_points.json"), "w", encoding="utf-8") as f:
            json.dump([{"name": "main", "path": "src/a.cpp", "test": False, "runpath": "skeleton/runpaths/main.txt"}], f)
        with open(os.path.join(rp_pkg, "skeleton", "runpaths", "main.txt"), "w", encoding="utf-8") as f:
            f.write(
                "main  src/a.cpp:10\n"
                "\t[12] (anonymous namespace)::Foo::operator new  src/b.cpp:20\n"
                "\t\t[25] core::helper  src/c.cpp:30\n"
            )
        concepts = [
            {"id": "root", "title": "Root", "parent": None, "members": []},
            {"id": "ca", "title": "A", "parent": "root", "members": ["src/a.cpp"]},
            {"id": "cb", "title": "B", "parent": "root", "members": ["src/b.cpp"]},
            {"id": "cc", "title": "C", "parent": "root", "members": ["src/c.cpp"]},
        ]
        rp = extract_runpath_stages(rp_pkg, concepts)
        self.assertIn(("ca", "cb"), rp["transitions"])
        self.assertIn(("cb", "cc"), rp["transitions"])

    def test_l4_region_merge_drops_shifted_overlapping_families_atomically(self):
        repo = os.path.join(self.tmp, "l4_repo")
        os.makedirs(os.path.join(repo, "src"))
        with open(os.path.join(repo, "lantern.toml"), "w", encoding="utf-8") as f:
            f.write('[project]\nname = "l4demo"\n[index]\nlanguages = ["python"]\n')
        # A 35-line function so preslice_functions slices it at Level 4
        body = ["def big_fn(x):"] + [f"    x = x + {i}" for i in range(1, 35)] + ["    return x"]
        with open(os.path.join(repo, "src", "big.py"), "w", encoding="utf-8") as f:
            f.write("\n".join(body) + "\n")

        idx = os.path.join(self.tmp, "l4_idx.sqlite")
        pkg = os.path.join(self.tmp, "l4_pkg")
        kdir = os.path.join(self.tmp, "l4_know")
        run_index(repo, db_path=idx, log=lambda _: None)
        prepare(repo, pkg, index=idx, log=lambda _: None)
        st1 = run_generation(pkg, kdir, repo, level=4, backend=MockGenerateBackend(),
                             cache_dir=os.path.join(self.tmp, "l4_c1"), log=lambda _: None)
        self.assertEqual(st1["check_errors"], 0, st1.get("check_error_samples"))

        # Insert 2 leading lines so function shifts down by 2 (partial overlap with previous L4 regions!)
        with open(os.path.join(repo, "src", "big.py"), "w", encoding="utf-8") as f:
            f.write("# header 1\n# header 2\n" + "\n".join(body) + "\n")
        idx2 = os.path.join(self.tmp, "l4_idx2.sqlite")
        pkg2 = os.path.join(self.tmp, "l4_pkg2")
        run_index(repo, db_path=idx2, log=lambda _: None)
        prepare(repo, pkg2, index=idx2, log=lambda _: None)
        st2 = run_generation(pkg2, kdir, repo, level=4, backend=MockGenerateBackend(),
                             cache_dir=os.path.join(self.tmp, "l4_c2"), log=lambda _: None)
        self.assertEqual(st2["check_errors"], 0, st2.get("check_error_samples"))

    def test_multiline_tex_macros_inline_mask_and_binary_split(self):
        math_dir = os.path.join(self.tmp, "ml_math")
        os.makedirs(math_dir)
        with open(os.path.join(math_dir, "main.tex"), "w", encoding="utf-8") as f:
            f.write(
                "\\documentclass{article}\n"
                "\\usepackage{amsmath, mathtools}\n"
                "\\newcommand{\\tensorsym}[1]{%\n"
                "  \\bm{#1}%\n"
                "}\n"
                "\\DeclarePairedDelimiter{\\norm}{\\lVert}{\\rVert}\n"
                "\\newcommand{\\SIGMA}{\\Sigma}\n"
                "\\providecommand{\\diag}{\\operatorname{diag}}\n"
                "\\newcommand{\\badref}[1]{\\ref{#1}}\n"
                "\\begin{document}\n"
                "\\begin{equation}\\label{e:1}\\tensorsym{A} = \\norm{x}\\end{equation}\n"
                "\\end{document}\n"
            )
        macros = B.read_tex_macros(math_dir)
        self.assertIn("\\tensorsym", macros)
        self.assertIn("\\DeclarePairedDelimiter{\\norm}{\\lVert}{\\rVert}", macros)
        self.assertIn("\\SIGMA", macros)
        self.assertNotIn("\\badref", macros)
        self.assertIn("\\providecommand{\\diag}{\\operatorname{diag}}", macros)
        self.assertIn("\\providecommand{\\code}[1]{\\text{\\ttfamily", macros)

        # Every equation renders: \providecommand macros, packages and code names with raw or escaped specials
        if B._kpse_has("isomath") and _has_tex():
            iso_dir = os.path.join(self.tmp, "iso_math")
            os.makedirs(iso_dir)
            with open(os.path.join(iso_dir, "main.tex"), "w", encoding="utf-8") as f:
                f.write("\\documentclass{article}\n\\usepackage{amsmath}\n\\usepackage{isomath}\n"
                        "\\newcommand{\\tsr}[1]{\\tensorsym{#1}}\n\\providecommand{\\diag}{\\operatorname{diag}}\n"
                        "\\begin{document}\n\\end{document}\n")
            eqs = {
                "package": ("equation", r"\tsr{A} = \diag(a)"),
                "raw": ("align", r"a &= \code{wall_rate} + \code{f<T&>} + \code{x^2}"),
                "escaped": ("equation", r"\code{wall\_rate} + \code{f<T\&>} + \code{a\{i\}\%\#\$}"),
                "inline": ("$", r"\code{wall_rate}"),
            }
            rendered = B.MathRenderer(B.read_tex_macros(iso_dir), None, TEXBIN, lambda _: None).render(eqs)
            self.assertEqual([k for k, v in rendered.items() if not v], [])
            # the raw and the escaped form print the same glyphs
            same = B.MathRenderer(B.read_tex_macros(iso_dir), None, TEXBIN, lambda _: None).render(
                {"a": ("equation", r"\code{a_b\&}"), "b": ("equation", r"\code{a\_b&}")})
            a, b = (re.sub(r"<!--.*?-->|'page\d+'", "", same[k]) for k in "ab")
            self.assertEqual(a, b)

        # Comment stripping must preserve \% and strip \\%
        self.assertEqual(B._strip_comments(r"50\% ok \\% trailing comment"), r"50\% ok \\")

        # INLINE_MASK skips backtick code and [[...]] links
        masked = B.INLINE_MASK.sub(" ", "Use `$x$` and [[a$b]] and $y + 1$ here.")
        self.assertEqual(B.INLINE_MATH.findall(masked), ["y + 1"])

        # Binary split isolates 1 failing equation in O(log N) calls instead of N serial calls
        mr = B.MathRenderer("", None, None, lambda _: None)
        calls = []

        def fake_run(bodies, wd):
            calls.append(len(bodies))
            if any(b == "BAD" for _, b in bodies):
                return [None] * len(bodies)
            return [f"<svg>{b}</svg>" for _, b in bodies]

        mr._run = fake_run
        items = [("$", f"ok{i}") for i in range(15)] + [("$", "BAD")]
        res = mr._render_split(items, None)
        self.assertEqual(sum(1 for x in res if x is not None), 15)
        self.assertIsNone(res[-1])
        self.assertLess(len(calls), 12)  # far fewer than 16 serial calls

    def test_unified_statements_python_ts_and_entry_flows(self):
        # 1. Python statements: break, continue, try/except/else/finally, await, assign callee
        py_repo = os.path.join(self.tmp, "py_cfg_repo")
        os.makedirs(os.path.join(py_repo, "src"))
        with open(os.path.join(py_repo, "lantern.toml"), "w", encoding="utf-8") as f:
            f.write('[project]\nname = "pycfg"\n[index]\nlanguages = ["python"]\n')
        with open(os.path.join(py_repo, "src", "flow.py"), "w", encoding="utf-8") as f:
            f.write(
                "def helper(x):\n"
                "    return x + 1\n\n"
                "async def run(items):\n"
                "    for it in items:\n"
                "        if it < 0:\n"
                "            continue\n"
                "        if it == 99:\n"
                "            break\n"
                "        try:\n"
                "            val = helper(it)\n"
                "            await fetch(val)\n"
                "        except ValueError:\n"
                "            return -1\n"
                "        else:\n"
                "            helper(val)\n"
                "        finally:\n"
                "            cleanup()\n"
                "    else:\n"
                "        return 0\n"
                "    return 1\n"
            )
        idx = os.path.join(self.tmp, "py_idx.sqlite")
        pkg = os.path.join(self.tmp, "py_pkg")
        kdir = os.path.join(self.tmp, "py_know")
        db_out = os.path.join(self.tmp, "py.lantern.sqlite")
        run_index(py_repo, db_path=idx, log=lambda _: None)
        con = sqlite3.connect(idx)
        try:
            rows = list(con.execute(
                "SELECT st.kind, st.parts FROM statements st JOIN symbols s ON s.id = st.symbol_id WHERE s.name = 'run' ORDER BY st.idx"
            ))
        finally:
            con.close()
        kinds = [r[0] for r in rows]
        for expected in ("for", "if", "continue", "break", "try", "catch", "else", "finally", "assign", "call", "return"):
            self.assertIn(expected, kinds)
        assign_parts = [json.loads(r[1]) for r in rows if r[0] == "assign"]
        self.assertTrue(any(p.get("callee") == "helper" for p in assign_parts))

        # Check build.py entry_flows includes `run`
        prepare(py_repo, pkg, index=idx, log=lambda _: None)
        run_generation(pkg, kdir, py_repo, level=0, backend=MockGenerateBackend(), log=lambda _: None)
        kdb.build_db(idx, kdir, db_out, log=lambda _: None)
        data = B.page_data(db_out, render_math=False, log=lambda _: None)
        self.assertTrue(data["entry_flows"])
        ef_names = [data["symbols"][sid]["q"].split(".")[-1] for sid in data["entry_flows"]]
        self.assertIn("run", ef_names)

        # 2. TS/JS statements: if/else if/else, unbraced if, do-while, switch/case/default, try/catch/finally, decl/assign/call
        ts_repo = os.path.join(self.tmp, "ts_cfg_repo")
        os.makedirs(os.path.join(ts_repo, "src"))
        with open(os.path.join(ts_repo, "lantern.toml"), "w", encoding="utf-8") as f:
            f.write('[project]\nname = "tscfg"\n[index]\nlanguages = ["typescript"]\n')
        with open(os.path.join(ts_repo, "src", "engine.ts"), "w", encoding="utf-8") as f:
            f.write(
                "export function run(mode: number): number {\n"
                "  if (mode < 0) return -1;\n"
                "  const base = initBase(mode);\n"
                "  let total = base;\n"
                "  if (mode === 1) {\n"
                "    total += stepOne(base);\n"
                "  } else if (mode === 2) {\n"
                "    do {\n"
                "      total = stepTwo(total);\n"
                "    } while (total < 10);\n"
                "  } else {\n"
                "    switch (mode) {\n"
                "      case 3:\n"
                "        runThree();\n"
                "        break;\n"
                "      default:\n"
                "        try { fallback(); } catch (e) { throw e; } finally { done(); }\n"
                "    }\n"
                "  }\n"
                "  return total;\n"
                "}\n"
            )
        ts_idx = os.path.join(self.tmp, "ts_idx.sqlite")
        run_index(ts_repo, db_path=ts_idx, log=lambda _: None)
        con = sqlite3.connect(ts_idx)
        try:
            trows = list(con.execute(
                "SELECT st.kind, st.parts FROM statements st JOIN symbols s ON s.id = st.symbol_id WHERE s.name = 'run' ORDER BY st.idx"
            ))
        finally:
            con.close()
        tkinds = [r[0] for r in trows]
        for expected in ("if", "else", "decl", "assign", "do", "switch", "case", "call", "break", "try", "catch", "finally", "throw", "return"):
            self.assertIn(expected, tkinds, f"missing {expected} in {tkinds}")
        if_heads = [json.loads(r[1]).get("head", "") for r in trows if r[0] == "if"]
        self.assertTrue(any("mode < 0" in h for h in if_heads), if_heads)


if __name__ == "__main__":
    unittest.main()
