"""Tests for the data for readability: codemap symbols, glossary and its matches, boilerplate spans.

Run from the repository root:  python3 -m unittest -v tests.test_readability
The last class builds the knowledge database of a copy of tests/sample (needs libclang, as test_lantern).
"""

import copy
import json
import os
import shutil
import sqlite3
import tempfile
import unittest

from lantern import readability as R
from lantern.check import check
from lantern.index import run_index
from lantern.kdb import build_db
from tests.test_lantern import SAMPLE, SAMPLE_MATH, git

PROV = {"generated_by": {"model": "claude-sonnet-5-5", "prompt": "glossary-2026-12-03", "version": "1",
                         "date": "2026-12-03"}, "inputs": {}, "reviewed": None}


def term(tid, name, plain, **kw):
    t = {"id": tid, "term": name, "plain": plain, "provenance": copy.deepcopy(PROV)}
    t.update(kw)
    return t


# ---------------------------------------------------------------------------------------------
class Codemaps(unittest.TestCase):
    TEX = r"""
\section{x}\label{sec:x}
% \filesec{ignored.cpp}{x.ignored} and \codemap{ $q$ & \code{ghost} & int\\ } are comments
\filesec{solvers/dense.cpp}{solvers.dense}
\codemap{
$\omega$ & \code{opt.tol} (\code{double}) & \code{double}\\
$\kx$, $\kz$ & \code{a.kx}, \code{a.kz} & \code{double}\\
$k_{x,\mathrm e}$ & \code{kx\_end} & \code{double}\\
$\conf_{ab}$ & \code{cb[a][b]} (from \code{ViscoBase}) & \code{Series}\\
$h$ & \code{h} $=$ \code{fd\_rel} $\cdot$ \code{re} & \code{double}\\
$u,v,w$; $\eta$ & \code{u1}, \code{v1}, \code{w1}, \code{eta} & field index\\
$\Rey_b,\Rey_{cl}$ & \code{re\_b}, \code{re\_cl} (and \code{\_s}) & \code{double}\\
$\mathbf{J}$ & \code{j11}, \code{j12} & \code{double}\\
$d\omega/d\kx$ & \code{domega\_dkx(op, kx, ep)} & \code{cplx}\\
$s$ & \code{NeutralOptions::ds} & \code{double}\\
$f$ & \code{"u"}, \code{\dots} & text\\
$z$ & \code{missing\_name} & \code{int}\\
$y$ & \code{hdr\_only} & \code{int}\\
bad & row\\
}
\filesec{nowhere.cpp}{x.nowhere}
\codemap{ $q$ & \code{q} & \code{int}\\ }
"""
    TEXTS = {
        "src/solvers/dense.cpp": "double tol = opt.tol; a.kx + a.kz; int kx_end; cb[0][1]; h = fd_rel * re;\n"
                                 "u1 v1 w1 eta; re_b re_cl; j11 j12; domega_dkx(op, 1, ep); o.ds; double x;",
        "include/cs/solvers/dense.hpp": "int hdr_only;",
    }

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="lantern-codemap-")
        with open(os.path.join(cls.tmp, "a.tex"), "w") as f:
            f.write(cls.TEX)
        with open(os.path.join(cls.tmp, "macros.tex"), "w") as f:
            f.write(r"\newcommand{\codemap}[1]{#1}" + "\n")
        cls.rows, cls.problems = R.parse_codemaps(cls.tmp, set(cls.TEXTS), cls.TEXTS.get)
        cls.by = {}
        for r in cls.rows:
            cls.by.setdefault(r["identifier"], r)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_section_and_path(self):
        self.assertNotIn("ghost", self.by)  # in a comment
        self.assertEqual(self.by["opt.tol"]["path"], "src/solvers/dense.cpp")  # solvers/dense.cpp ends the path
        self.assertEqual(self.by["opt.tol"]["label"], "solvers.dense")
        self.assertEqual(self.by["opt.tol"]["sec_path"], "solvers/dense.cpp")

    def test_dotted_and_member_identifiers(self):
        r = self.by["opt.tol"]
        self.assertEqual((r["math"], r["role"], r["short"], r["found"]), (r"\omega", "primary", "tol", "exact"))
        self.assertEqual(self.by["a.kx"]["math"], r"\kx")
        self.assertEqual(self.by["a.kz"]["math"], r"\kz")
        self.assertEqual(self.by["a.kx"]["paired"], 1)
        r = self.by["NeutralOptions::ds"]
        self.assertEqual((r["short"], r["found"]), ("ds", "member"))  # only ds is in the file

    def test_comma_in_braces_is_one_symbol(self):
        self.assertEqual(self.by["kx_end"]["math"], r"k_{x,\mathrm e}")

    def test_arrays_calls_and_roles(self):
        r = self.by["cb"]
        self.assertEqual((r["code"], r["role"], r["math"]), ("cb[a][b]", "primary", r"\conf_{ab}"))
        self.assertEqual(self.by["ViscoBase"]["role"], "related")
        self.assertEqual(self.by["double"]["role"], "related")  # in parentheses
        self.assertEqual(self.by["domega_dkx"]["code"], "domega_dkx(op, kx, ep)")
        self.assertEqual([self.by[x]["role"] for x in ("h", "fd_rel", "re")], ["primary", "part", "part"])
        self.assertEqual(self.by["re"]["math"], "h")

    def test_pairing(self):
        self.assertEqual([self.by[x]["math"] for x in ("u1", "v1", "w1", "eta")], ["u", "v", "w", r"\eta"])
        self.assertEqual([self.by[x]["math"] for x in ("re_b", "re_cl")], [r"\Rey_b", r"\Rey_{cl}"])
        self.assertEqual(self.by["j11"]["math"], r"\mathbf{J}")  # one symbol for two identifiers: not paired
        self.assertEqual(self.by["j11"]["paired"], 0)

    def test_found(self):
        self.assertEqual(self.by["missing_name"]["found"], "none")
        self.assertEqual(self.by["hdr_only"]["found"], "companion")  # in dense.hpp, not dense.cpp
        self.assertEqual(self.by["q"]["found"], "nofile")
        self.assertEqual(self.by["q"]["path"], "nowhere.cpp")

    def test_problems(self):
        kinds = {(p[3]) for p in self.problems}
        self.assertEqual(kinds, {"skipped", "file", "row"})
        skipped = {p[4] for p in self.problems if p[3] == "skipped"}
        self.assertTrue(any(s.startswith('"u"') for s in skipped))
        self.assertTrue(any(s.startswith("_s") for s in skipped))
        self.assertFalse(any("dots" in s for s in skipped))

    def test_helpers(self):
        self.assertEqual(R.split_commas(r"a_{b,c}, (d,e), f"), [r"a_{b,c}", "(d,e)", "f"])
        self.assertEqual(R.plain_cell(r"\code{Series} in $\xi$ and \code{a\_b}"), r"Series in $\xi$ and a_b")
        self.assertEqual(R.occurs("a.b", "x a.b y"), "exact")
        self.assertEqual(R.occurs("A::b", "x b y"), "member")
        self.assertEqual(R.occurs("a_b", "x a_bc y"), "none")  # whole words only


# ---------------------------------------------------------------------------------------------
class Glossary(unittest.TestCase):
    def compiled(self, *terms):
        return R.compile_glossary({"format": 1, "terms": list(terms)})

    def test_longest_match_wins(self):
        c = self.compiled(term("k", "Krylov", "x."), term("ks", "Krylov-Schur", "x."))
        text = "Krylov-Schur and Krylov."
        self.assertEqual([(text[a:b], t) for a, b, t in R.find_matches(text, c)],
                         [("Krylov-Schur", "ks"), ("Krylov", "k")])

    def test_case_rules(self):
        c = self.compiled(term("m", "MUMPS", "x.", case="exact"),
                          term("w", "Wi", "x.", case="exact", aliases=[{"text": "weissenberg number", "case": "fold"}]),
                          term("p", "pencil", "x."))
        text = "mumps MUMPS wi Wi Weissenberg Number Pencil pencils"
        self.assertEqual([text[a:b] for a, b, t in R.find_matches(text, c)],
                         ["MUMPS", "Wi", "Weissenberg Number", "Pencil", "pencils"])

    def test_whole_words_only(self):
        c = self.compiled(term("f", "Floquet", "x."))
        for text in ("floquet.cpp", "src/floquet", "cs::floquet", "floquet::Geometry", "floquets_x", "xfloquet"):
            self.assertEqual(R.find_matches(text, c), [], text)
        self.assertEqual(len(R.find_matches("a Floquet. Then floquet-like", c)), 2)

    def test_hyphen_and_space_are_interchangeable(self):
        c = self.compiled(term("s", "shift-invert", "x."))
        text = "shift invert, shift-invert, shift  -  invert"
        self.assertEqual(len(R.find_matches(text, c)), 3)

    def test_never_inside_code_links_or_math(self):
        c = self.compiled(term("p", "pencil", "x."))
        text = "a `pencil` b [[the pencil|x]] $pencil$ c pencil d"
        got = R.find_matches(text, c)
        self.assertEqual([(text[a:b]) for a, b, _ in got], ["pencil"])
        self.assertEqual(got[0][0], text.rindex("pencil"))

    def test_first_occurrence_per_item(self):
        c = self.compiled(term("p", "pencil", "x."), term("t", "total area", "x."), term("a", "area", "x."))
        item = {"title": "the pencil", "plain": "A pencil, the total area and the area again, then area."}
        rows = R.match_item("file:x", item, c)
        self.assertEqual([(r[1], r[2], r[5]) for r in rows],
                         [("title", "p", "pencil"), ("plain", "t", "total area"), ("plain", "a", "area")])
        a = [r for r in rows if r[2] == "a"][0]
        self.assertEqual(item["plain"][a[3]:a[3] + a[4]], "area")
        self.assertEqual(a[3], item["plain"].index("area again"))  # the first area is inside 'total area'

    def test_offsets_are_utf16_units(self):
        c = self.compiled(term("p", "pencil", "x."))
        text = "\U0001F600 pencil"  # one code point, two UTF-16 units
        (row,) = R.match_item("t", {"plain": text}, c)
        self.assertEqual((row[3], row[4]), (3, 6))

    def test_plural_and_flag(self):
        c = self.compiled(term("p", "pencil", "x."), term("q", "QZ", "x.", case="exact", plural=False))
        self.assertEqual([m[2] for m in R.find_matches("pencils QZs", c)], ["p"])

    def test_check_glossary(self):
        ok = {"format": 1, "terms": [term("a", "alpha", "A definition.", label="l1", symbol="ns::f")]}
        self.assertEqual(R.check_glossary(ok, {"l1"}, {"ns::f"}), [])
        self.assertEqual(R.check_glossary(ok, None, None), [])

        def errs(**kw):
            t = term("a", "alpha", "A definition.")
            t.update(kw)
            return R.check_glossary({"format": 1, "terms": [t, term("b", "beta", "Fine.")]}, {"l1"}, {"ns::f"})
        self.assertTrue(any("math label" in e for e in errs(label="nope")))
        self.assertTrue(any("matches no indexed symbol" in e for e in errs(symbol="ns::g")))
        self.assertTrue(any("one sentence" in e for e in errs(plain="One. Two.")))
        self.assertTrue(any("em or en dash" in e for e in errs(plain="Bad " + chr(0x2014) + " dash.")))
        self.assertTrue(any("provenance" in e for e in errs(provenance=None)))
        self.assertTrue(any("also an alias of" in e for e in errs(aliases=["Beta"])))
        self.assertTrue(any("bad alias" in e for e in errs(aliases=[{"text": "x", "case": "loose"}])))
        self.assertTrue(any("case must be" in e for e in errs(case="loose")))
        self.assertTrue(any("no plain" in e for e in errs(plain="")))
        self.assertTrue(R.check_glossary({"format": 2, "terms": []}))
        dup = {"format": 1, "terms": [term("a", "alpha", "A."), term("a", "other", "B.")]}
        self.assertTrue(any("duplicate id" in e for e in R.check_glossary(dup)))


# ---------------------------------------------------------------------------------------------
class Boilerplate(unittest.TestCase):
    CPP = "\n".join([
        '#include <cstdio>',                          # 1
        '#include "a.hpp"',                           # 2
        '',                                           # 3
        '// comment one',                             # 4
        '// comment two',                             # 5
        'int f(int n) {',                             # 6
        '  check(Foo(n), "Foo");',                    # 7
        '  check(Bar(n),',                            # 8
        '        "Bar");',                            # 9
        '',                                           # 10
        '  if (rank == 0) {',                         # 11
        '    std::printf("hi\\n");',                  # 12
        '    std::fflush(stdout);',                   # 13
        '  }',                                        # 14
        '  if (info != 0) {',                         # 15
        '    throw std::runtime_error("x");',         # 16
        '  }',                                        # 17
        '  std::fprintf(stderr, "e\\n");',            # 18
        '  if (rank == 0) {',                         # 19
        '    work();',                                # 20
        '    std::cerr << "x";',                      # 21
        '  }',                                        # 22
        '  /* a block',                               # 23
        '     comment */',                            # 24
        '  return n;',                                # 25
        '}',                                          # 26
        ''])
    # (idx, symbol, start, end, kind, parent idx)
    STMTS = [(0, 1, 7, 7, "call", None), (1, 1, 8, 9, "call", None), (2, 1, 11, 14, "if", None),
             (3, 1, 12, 12, "call", 2), (4, 1, 13, 13, "call", 2), (5, 1, 15, 17, "if", None),
             (6, 1, 16, 16, "throw", 5), (7, 1, 18, 18, "call", None), (8, 1, 19, 22, "if", None),
             (9, 1, 20, 20, "call", 8), (10, 1, 21, 21, "expr", 8), (11, 1, 25, 25, "return", None)]

    def test_cpp(self):
        got = R.classify_boilerplate("src/a.cpp", self.CPP, self.STMTS)
        self.assertEqual(got, [
            (1, 2, "include", 2),
            (3, 5, "blank_comment", 3),          # the blank line and the two comment lines before f
            (7, 9, "check", 2),                  # two checks, the second over two lines
            (11, 14, "log", 2),                  # rank 0 prints and flushes: one wrapper
            (15, 17, "check", 1),                # if (info != 0) { throw }
            (18, 18, "log", 1),
            (21, 21, "log", 1),                  # a print inside a rank 0 block that also computes
            (23, 24, "blank_comment", 2)])       # a block comment

    def test_spans_never_overlap_and_are_sorted(self):
        got = R.classify_boilerplate("src/a.cpp", self.CPP, self.STMTS)
        last = 0
        for a, b, kind, n in got:
            self.assertGreater(a, last)
            self.assertGreaterEqual(b, a)
            last = b

    def test_include_block_absorbs_blank_and_comment_lines(self):
        text = "#include <a>\n\n// the second group\n#include <b>\n#include <c>\n\nint x;\n"
        self.assertEqual(R.classify_boilerplate("a.hpp", text, []), [(1, 5, "include", 3)])

    def test_single_blank_line_is_not_a_run(self):
        self.assertEqual(R.classify_boilerplate("a.cpp", "int a;\n\nint b;\n", []), [])
        self.assertEqual(R.classify_boilerplate("a.cpp", "int a;\n\n\nint b;\n", []), [(2, 3, "blank_comment", 2)])

    def test_without_statements_prints_are_found_by_line(self):
        got = R.classify_boilerplate("a.cpp", 'void g() {\n  std::fprintf(stderr, "x");\n  printf("y");\n}\n', [])
        self.assertEqual(got, [(2, 3, "log", 2)])

    def test_not_boilerplate(self):
        text = "void g(FILE* f) {\n  std::fprintf(f, \"x\");\n  CHECK(a == b);\n  std::snprintf(b, 4, \"y\");\n}\n"
        st = [(0, 1, 2, 2, "call", None), (1, 1, 3, 3, "macro", None), (2, 1, 4, 4, "call", None)]
        self.assertEqual(R.classify_boilerplate("a.cpp", text, st), [])  # a file, Catch2 CHECK, snprintf

    def test_python(self):
        text = ("import os\nfrom a import (\n    b,\n    c,\n)\n\nimport sys\n\n\n"
                "def f():\n    print('x', file=sys.stderr)\n    print('result')\n")
        self.assertEqual(R.classify_boilerplate("t.py", text, []),
                         [(1, 7, "include", 3), (8, 9, "blank_comment", 2), (11, 11, "log", 1)])


# ---------------------------------------------------------------------------------------------
class ReadabilityInDatabase(unittest.TestCase):
    """build-db on a copy of tests/sample with a glossary and a codemap added."""

    CODEMAP = r"""
\filesec{shape.cpp}{geometry.shape_codemap}
\codemap{
$A$ & \code{total\_area(shapes)} & \code{double}\\
$\Sigma$ & \code{sum} & \code{double}\\
$s$ & \code{GEO\_SCALE} & \code{double}\\
$r$ & \code{r\_}, \code{not\_there} & \code{double}\\
}
"""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="lantern-readability-")
        cls.repo = os.path.realpath(os.path.join(cls.tmp, "sample"))
        shutil.copytree(SAMPLE, cls.repo)
        os.makedirs(os.path.join(cls.repo, "build"))
        with open(os.path.join(SAMPLE, "compile_commands.json.in")) as f:
            cc = f.read().replace("@ROOT@", cls.repo)
        with open(os.path.join(cls.repo, "build", "compile_commands.json"), "w") as f:
            f.write(cc)
        git(cls.repo, "init", "-q", "-b", "main")
        git(cls.repo, "add", "-A")
        git(cls.repo, "commit", "-q", "-m", "sample")
        cls.db_path = os.path.join(cls.tmp, "sample.sqlite")
        run_index(cls.repo, None, cls.db_path, log=lambda m: None)
        cls.knowledge = os.path.join(cls.repo, "docs", "lantern")
        cls.math = os.path.join(cls.tmp, "math")
        shutil.copytree(SAMPLE_MATH, cls.math)
        with open(os.path.join(cls.math, "codemap.tex"), "w") as f:
            f.write(cls.CODEMAP)
        cls.gloss = {"format": 1, "terms": [
            term("area", "area", "The size of a surface."),
            term("total-area", "total area", "The sum of the areas.", label="geometry.shape:area",
                 symbol="geo::total_area"),
            term("twice", "twice", "Two times."),
            term("sum", "running sum", "A sum kept while looping.")]}
        with open(os.path.join(cls.knowledge, "glossary.json"), "w") as f:
            json.dump(cls.gloss, f)
        cls.kdb_path = os.path.join(cls.tmp, "sample.lantern.sqlite")
        cls.log = []
        cls.counts = build_db(cls.db_path, cls.knowledge, cls.kdb_path, math_dir=cls.math, log=cls.log.append)
        cls.k = sqlite3.connect(cls.kdb_path)

    @classmethod
    def tearDownClass(cls):
        cls.k.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def q(self, sql, *a):
        return self.k.execute(sql, a).fetchall()

    def test_symbol_math(self):
        self.assertEqual(self.counts["symbol_math"], 5)
        v = {r[0]: r for r in self.q("SELECT identifier, math, meaning, label, found, path FROM symbol_math_by_identifier")}
        self.assertEqual(v["total_area"][1:], (r"A", "double", "geometry.shape_codemap", "exact", "src/shape.cpp"))
        self.assertEqual(v["GEO_SCALE"][1], "s")
        self.assertEqual(v["r_"][4], "exact")
        self.assertEqual([r[0] for r in self.q("SELECT identifier FROM symbol_math_unmatched")], ["not_there"])
        self.assertTrue(any("not_there does not occur in src/shape.cpp" in m for m in self.log))
        self.assertEqual(self.q("SELECT sql FROM sqlite_master WHERE name='symbol_math_by_identifier'")[0][0][:19],
                         "CREATE VIEW symbol_")

    def test_glossary_tables(self):
        self.assertEqual(self.counts["glossary"], 4)
        self.assertEqual(self.q("SELECT math_label, symbol FROM glossary WHERE id='total-area'"),
                         [("geometry.shape:area", "geo::total_area")])
        self.assertEqual(json.loads(self.q("SELECT aliases FROM glossary WHERE id='area'")[0][0]), [["area", "fold"]])
        self.assertEqual(self.q("SELECT model, prompt, reviewed_by FROM provenance WHERE target='glossary:area'"),
                         [("claude-sonnet-5-5", "glossary-2026-12-03", None)])

    def test_glossary_matches(self):
        m = self.q("SELECT target, field, term_id, offset_utf16, length_utf16, text FROM glossary_matches")
        by = {(r[0], r[2]): r for r in m}
        # longest match: 'total area' in the main note, and then no separate 'area' in that item
        self.assertIn(("concept:system", "total-area"), by)
        self.assertNotIn(("concept:system", "area"), by)
        self.assertEqual(by[("flow:system>outputs", "total-area")][1], "label")
        # the first occurrence only, over the fields in order: the region's title has 'areas', so its plain does not
        self.assertEqual(by[("region:src/shape.cpp:9-15", "area")][1], "title")
        per_item = {}
        for t, f, tid, *_ in m:
            per_item.setdefault((t, tid), []).append(f)
        self.assertTrue(all(len(v) == 1 for v in per_item.values()))
        # never inside a code span or a [[link]]: 'twice' is backticked, total_area is a link
        self.assertFalse([x for x in m if x[2] == "twice"])
        # offsets index the stored text
        text = {t: p for t, p in self.q("SELECT target, plain FROM symbol_notes")}
        for t, f, tid, off, ln, s in m:
            if f == "plain" and t in text:
                self.assertEqual(text[t][off:off + ln], s)

    def test_boilerplate(self):
        rows = self.q("SELECT path, start_line, end_line, kind, count FROM boilerplate WHERE path='src/main.cpp' "
                      "ORDER BY start_line")
        kinds = [(r[3], r[4]) for r in rows]
        self.assertIn(("include", 2), kinds)  # <cstdio> and "geo/shape.hpp", blank line between
        self.assertIn(("log", 1), kinds)      # std::printf
        for p in {r[0] for r in self.q("SELECT path FROM boilerplate")}:
            last = 0
            for a, b in self.q("SELECT start_line, end_line FROM boilerplate WHERE path=? ORDER BY start_line", p):
                self.assertGreater(a, last)
                last = b
        self.assertEqual(self.counts["boilerplate"], self.q("SELECT COUNT(*) FROM boilerplate")[0][0])

    def test_check_validates_the_glossary(self):
        errs = []
        check(self.knowledge, self.db_path, self.repo, self.math, log=errs.append)
        self.assertFalse([e for e in errs if "glossary" in e and e.startswith("ERROR")], errs)
        bad = copy.deepcopy(self.gloss)
        bad["terms"][1]["label"] = "no.such.label"
        path = os.path.join(self.knowledge, "glossary.json")
        with open(path, "w") as f:
            json.dump(bad, f)
        try:
            errs = []
            check(self.knowledge, self.db_path, self.repo, self.math, log=errs.append)
            self.assertTrue([e for e in errs if e.startswith("ERROR") and "no.such.label" in e], errs)
        finally:
            with open(path, "w") as f:
                json.dump(self.gloss, f)

    def test_no_glossary_no_codemap_is_fine(self):
        kdir = os.path.join(self.tmp, "k2")
        shutil.copytree(self.knowledge, kdir)
        os.remove(os.path.join(kdir, "glossary.json"))
        c = build_db(self.db_path, kdir, os.path.join(self.tmp, "k2.sqlite"), math_dir=SAMPLE_MATH, log=lambda m: None)
        self.assertEqual((c["glossary"], c["glossary_matches"], c["symbol_math"]), (0, 0, 0))
        self.assertGreater(c["boilerplate"], 0)


if __name__ == "__main__":
    unittest.main()
