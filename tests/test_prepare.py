"""Smoke test of lantern prepare on the tiny C++ sample in tests/sample."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest

from lantern.prepare import prepare

HERE = os.path.dirname(os.path.abspath(__file__))


def git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=lantern", "-c", "user.email=lantern@example.invalid",
                    "-c", "commit.gpgsign=false", *args], cwd=cwd, check=True, capture_output=True)


class Prepare(unittest.TestCase):
    def test_package(self):
        tmp = tempfile.mkdtemp(prefix="lantern-prepare-")
        try:
            repo = os.path.realpath(os.path.join(tmp, "sample"))
            shutil.copytree(os.path.join(HERE, "sample"), repo)
            os.makedirs(os.path.join(repo, "build"))
            with open(os.path.join(HERE, "sample", "compile_commands.json.in")) as f:
                cc = f.read().replace("@ROOT@", repo)
            with open(os.path.join(repo, "build", "compile_commands.json"), "w") as f:
                f.write(cc)
            git(repo, "init", "-q", "-b", "main")
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "sample")
            a, b = os.path.join(tmp, "a"), os.path.join(tmp, "b")
            m = prepare(repo, a, log=lambda s: None)
            for part in ("index.sqlite", "skeleton", "docs", "history", "tests", "evidence", "digest", "stats.json",
                         "estimate.json", "build"):
                self.assertIn(part, m["parts"])
                self.assertTrue(m["parts"][part]["outputs"], part)
            self.assertIn("checks/checks.json", m["parts"]["checks"]["outputs"])
            self.assertIn("packs", m["later"])
            # --out must not be the repository or a directory that is not a package (nothing is deleted)
            with self.assertRaises(SystemExit):
                prepare(repo, repo, log=lambda s: None)
            with self.assertRaises(SystemExit):
                prepare(repo, os.path.join(repo, ".."), log=lambda s: None)
            self.assertTrue(os.path.exists(os.path.join(repo, "README.md")))
            with open(os.path.join(a, "skeleton", "entry_points.json")) as f:
                self.assertEqual([e["path"] for e in json.load(f)], ["src/main.cpp"])
            with open(os.path.join(a, "docs", "documents.json")) as f:
                self.assertIn("README.md", [d["path"] for d in json.load(f)])
            with open(os.path.join(a, "history", "files.json")) as f:
                self.assertEqual(json.load(f)["src/main.cpp"]["commits"][0]["subject"], "sample")
            # a second run against the first: index reused, nothing stale, every output byte-identical
            m2 = prepare(repo, b, since=a, log=lambda s: None)
            self.assertEqual(m2["parts"]["index.sqlite"]["made"]["how"], "reused --since")
            self.assertEqual(m2["since"]["parts_changed"], [])
            self.assertFalse(any(m2["since"]["stale"].values()))
            for part in m["parts"]:
                if part != "index.sqlite":
                    self.assertEqual(m["parts"][part]["outputs"], m2["parts"][part]["outputs"], part)
            # --index may name the package's own index, which is read before the package is cleaned
            m3 = prepare(repo, a, index=os.path.join(a, "index.sqlite"), log=lambda s: None)
            self.assertEqual(m3["parts"]["index.sqlite"]["made"]["how"], "reused --index")
            self._packs_and_checks(a)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


    def _packs_and_checks(self, pkg):
        from lantern.prepare import checks, packs

        with open(os.path.join(pkg, "skeleton", "inventory.json")) as f:
            paths = [r["path"] for r in json.load(f)]
        know = os.path.join(pkg, "..", "knowledge")
        os.makedirs(know)
        half = len(paths) // 2
        with open(os.path.join(know, "concepts.json"), "w") as f:
            json.dump({"concepts": [{"id": "top", "title": "Top", "parent": None, "plain": "All of it."},
                                    {"id": "a", "title": "A", "parent": "top", "plain": "First.", "members": paths[:half]},
                                    {"id": "b", "title": "B", "parent": "top", "plain": "Second.", "members": paths[half:]}],
                       "flows": [{"from": "a", "to": "b", "label": "data"}]}, f)
        run = packs.run(pkg, knowledge=know, pack_tokens=400, log=lambda s: None)
        self.assertEqual(sorted(p for b in run["batches"] for p in b["files"]), sorted(paths))
        self.assertTrue(all(b["tokens"] <= 400 for b in run["batches"]))
        self.assertTrue(os.path.exists(os.path.join(pkg, "packs", "digest", "10.md")))
        r = checks.concepts(pkg, know)
        self.assertTrue(r["gates"]["1 coverage"]["pass"])
        self.assertTrue(r["gates"]["2 size"]["pass"])
        cov = checks.coverage(pkg, know)
        self.assertEqual(cov["gates"]["file notes"]["numbers"]["with_note"], 0)



class CommentsAndCitations(unittest.TestCase):
    def test_comment_table(self):
        from lantern import comments as C

        C.configure()
        self.assertEqual(C.type_of("CMakeLists.txt"), "cmake")
        self.assertEqual(C.type_of("a.json"), "json")  # a type without comments
        self.assertEqual(C.scan(["// a", "x"], "a.json"), ["code", "code"])
        self.assertIsNone(C.type_of("x.unknown"))
        self.assertIsNone(C.type_of("a.pl"))  # Perl or Prolog: the #! line decides
        self.assertEqual(C.type_of("b.pl", None, "#!/usr/bin/env perl"), "perl")
        self.assertEqual(C.scan(["(* a (* b *) c", "*)", "x"], "a.ml"), ["comment", "comment", "code"])
        text = "// Copyright 2020 X. All rights reserved.\n\n#ifndef A_H_\n#define A_H_\n// Reads tables. More.\n"
        self.assertEqual(C.leading_comment(text, "a.h"), "Reads tables.")
        self.assertEqual(C.include_guard(text, "a.h"), "A_H_")
        # a block is split at an empty comment line: only the licence paragraph is skipped
        lic = "// Copyright 2011 X. All rights reserved.\n// Use of this source code is governed by a BSD-style license.\n//\n// Maps keys to values.\n"
        self.assertEqual(C.leading_evidence(lic, "a.h"), {"text": "Maps keys to values.", "lines": [4, 4],
                                                          "skipped": [{"lines": [1, 2], "why": "licence"}]})
        from lantern.prepare.util import is_generated
        self.assertEqual(is_generated("// x\n// Generated by protoc. DO NOT EDIT!\n"), (2, "// Generated by protoc. DO NOT EDIT!"))
        self.assertIsNone(is_generated("// Decodes the blocks generated by block_builder.cc\n"))  # prose, no banner
        # the comment of a template or a return type on its own line is found at the declaration's first line
        src = ["// Clips a value.", "template <class T>", "static void", "Clip(T* p) {}"]
        self.assertEqual(C.declaration_start(src, 4, "a.cc"), 2)
        # round-trip scrubbing: whole path tokens, case-sensitive, never inside a word or as a plain word
        from lantern.prepare.checks import _token_re
        self.assertEqual(_token_re("db").sub("<p>", "leveldb, A DB, the db, db/x.cc, `db`"), "leveldb, A DB, the db, <p>/x.cc, `<p>`")
        self.assertEqual(_token_re("db/x.cc").sub("<p>", "see db/x.cc. Not mydb/x.cc"), "see <p>. Not mydb/x.cc")
        self.assertEqual(C.labelled("x = 1  # TODO(me): later\n# FIXME\n", "a.py"), [(1, "TODO", "(me): later"), (2, "FIXME", "")])
        C.configure({"mine": {"extensions": ["foo"], "line": [";;"]}}, {"DECISION": "a decision"})
        self.assertEqual(C.labelled(";; DECISION: keep it", "a.foo"), [(1, "DECISION", "keep it")])
        C.configure()

    def test_citation_resolver(self):
        from lantern.citations import Resolver

        syms = [(1, "ns::DBImpl::Write", "Write", "db/impl.cc", 1), (2, "ns::Other::Write", "Write", "db/o.cc", 1),
                (3, "ns::Helper", "Helper", "util/h.h", 1)]
        r = Resolver(syms, {"db/impl.cc": 50, "db/o.cc": 9, "util/h.h": 5}, labels={"eq:x"}, concepts={"g_db"},
                     cases=[("Suite.Case", "db/t.cc")])
        self.assertTrue(r.resolve("DBImpl::Write").ok)  # the end of exactly one qualified name
        self.assertFalse(r.resolve("Write").ok)  # a plain name of two symbols
        self.assertTrue(r.resolve("Helper").short)  # a plain name of one: the page links it, checks ask for more
        self.assertTrue(r.resolve("Write@db/o.cc").ok)
        self.assertEqual(r.resolve("Suite.Case").kind, "case")
        self.assertFalse(r.resolve("db/impl.cc:40-60").ok)
        self.assertEqual(r.resolve("db").kind, "folder")
        self.assertTrue(r.resolve("g_db").ok)
        # one overload set of a class member, declared in a header and defined in a source file
        r = Resolver([(1, "ns::A::f", "f", "a.h", 0, "method"), (2, "ns::A::f", "f", "a.cc", 1, "method"),
                      (3, "ns::A::f", "f", "a2.cc", 1, "method"), (4, "ns::g", "g", "x.cc", 1, "function"),
                      (5, "ns::g", "g", "y.cc", 1, "function")], {})
        self.assertTrue(r.resolve("ns::A::f").ok)
        self.assertFalse(r.resolve("ns::g").ok)  # free functions of one name in two files stay ambiguous

    def test_reanchor_shifts_citations(self):
        from lantern.reanchor import shift_citations

        text = "[[a.cc:3-4]] [[a.cc:9]] [[b.cc:1-3|x]] [[b.cc:2]] [[c.cc:5]] [[d.cc:7]]"
        new, n, bad = shift_citations(text, {"a.cc": {3: 4, 4: 5, 9: 11}},
                                      {"b.cc": [(1, 3, 6, 8)], "c.cc": [(1, 3, 1, 3)]}, {"b.cc", "c.cc"})
        self.assertEqual(new, "[[a.cc:4-5]] [[a.cc:11]] [[b.cc:6-8|x]] [[b.cc:7]] [[c.cc:5]] [[d.cc:7]]")
        self.assertEqual((n, bad), (4, ["c.cc:5"]))  # c.cc changed and no region holds line 5; d.cc did not change

    def test_knowledge_dir_required(self):
        from lantern.knowledge import require_dir

        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(SystemExit):
                require_dir(os.path.join(d, "nope"), "t")
            with self.assertRaises(SystemExit):
                require_dir(d, "t")  # a directory without knowledge files
            os.mkdir(os.path.join(d, "files"))
            require_dir(d, "t")


if __name__ == "__main__":
    unittest.main()
