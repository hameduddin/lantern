import unittest

from lantern import readability as R


class Mentions(unittest.TestCase):
    def setUp(self):
        content = {"concepts": [{"id": "solve", "title": "Solve the eigenproblem"}, {"id": "in", "title": "Inputs"}],
                   "layers": [{"id": "asm", "title": "Problem assembly"}]}
        folders = [{"path": "src/solvers", "title": "Solver back ends"}]
        paths = ["src/solvers/dense.cpp", "src/a/dense.cpp", "src/solvers/slepc_eps.cpp"]
        syms = [(1, "eps_solve", "cs::eps_solve", "function", "src/solvers/slepc_eps.cpp"),
                (2, "helper_x", "cs::a::helper_x", "function", "src/a/dense.cpp"),
                (3, "helper_x", "cs::b::helper_x", "function", "src/solvers/dense.cpp")]
        self.cat, self.amb = R.mention_catalogue(content, folders, paths, syms)
        self.comp = R.compile_mentions(self.cat)

    def rows(self, target, text):
        return [(r[4], r[5], r[6]) for r in R.match_mentions(target, {"plain": text}, self.comp, {})]

    def test_blocks_and_code(self):
        got = self.rows("concept:x", 'Runs after the "solve the eigenproblem" stage; see slepc_eps.cpp and eps_solve, '
                                     "in src/solvers/ (Solver back ends). Inputs here is a word.")
        self.assertIn(("concept:solve", "block", "solve the eigenproblem"), got)
        self.assertIn(("file:src/solvers/slepc_eps.cpp", "code", "slepc_eps.cpp"), got)
        self.assertIn(("symbol:1", "code", "eps_solve"), got)
        self.assertIn(("folder:src/solvers", "code", "src/solvers/"), got)
        self.assertIn(("folder:src/solvers", "block", "Solver back ends"), got)
        self.assertFalse(any(r[0] == "concept:in" for r in got))  # one-word titles stay text

    def test_ambiguous_and_scoped(self):
        self.assertFalse(any(t == "dense.cpp" for t, *_ in self.cat))  # two files share the base name
        self.assertEqual(self.rows("concept:x", "calls helper_x"), [])
        self.assertEqual(self.rows("file:src/a/dense.cpp", "calls helper_x"), [("symbol:2", "code", "helper_x")])

    def test_not_in_code_or_self(self):
        self.assertEqual(self.rows("concept:x", "see `eps_solve` here"), [])
        self.assertEqual(self.rows("concept:solve", "Solve the eigenproblem"), [])

    def test_check_folders(self):
        fd = {"format": 1, "folders": [{"path": ".", "title": "Top", "summary": "s", "provenance": {"generated_by": {"model": "m"}}},
                                       {"path": "src", "title": "Src", "summary": "s", "provenance": {"generated_by": {"model": "m"}}}]}
        errs = R.check_folders(fd, ["src/a/x.cpp", "README.md"])
        self.assertEqual(errs, ["folders: no entry for src/a/ (it holds indexed files)"])


if __name__ == "__main__":
    unittest.main()
