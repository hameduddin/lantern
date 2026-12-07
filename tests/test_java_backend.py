"""Tests for pure-stdlib Java language backend (`lantern/backends/java_backend.py`)."""

from __future__ import annotations

import io
import os
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

from lantern.cli import main as cli_main
from lantern.comments import scan as scan_comments
from lantern.config import Config, detect_repo_languages
from lantern.fill import standard_function_note
from lantern.index import run_index
from lantern.readability import classify_boilerplate as compute_boilerplate
from lantern.readability import configure as configure_readability
from lantern.trace import TraceError, TraceGraph


def _write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


class JavaBackendTests(unittest.TestCase):
    def _make_java_repo(self, root: str) -> None:
        _write(
            os.path.join(root, "pom.xml"),
            "<project><modelVersion>4.0.0</modelVersion><artifactId>demo</artifactId></project>\n",
        )
        _write(
            os.path.join(root, "src/main/java/com/example/util/Ids.java"),
            (
                "package com.example.util;\n\n"
                "import java.lang.annotation.Retention;\n"
                "import java.lang.annotation.RetentionPolicy;\n\n"
                "/** Marks audited operations. */\n"
                "@Retention(RetentionPolicy.RUNTIME)\n"
                "public @interface Audited {\n"
                "    String value() default \"default\";\n"
                "}\n\n"
                "public final class Ids {\n"
                "    public static final String PREFIX = \"usr_\";\n"
                "    private static int seq = 0;\n\n"
                "    public static String nextId() {\n"
                "        seq++;\n"
                "        return PREFIX + seq;\n"
                "    }\n"
                "}\n"
            ),
        )
        _write(
            os.path.join(root, "src/main/java/com/example/model/Status.java"),
            (
                "package com.example.model;\n\n"
                "/** Lifecycle state of a user. */\n"
                "public enum Status {\n"
                "    ACTIVE(1),\n"
                "    DISABLED(0);\n\n"
                "    private final int code;\n\n"
                "    Status(int code) {\n"
                "        this.code = code;\n"
                "    }\n\n"
                "    public int code() {\n"
                "        return code;\n"
                "    }\n"
                "}\n"
            ),
        )
        _write(
            os.path.join(root, "src/main/java/com/example/model/UserRecord.java"),
            (
                "package com.example.model;\n\n"
                "/** Immutable user record. */\n"
                "public record UserRecord(String id, String name, Status status) {\n"
                "    public UserRecord {\n"
                "        if (id == null || id.isEmpty()) {\n"
                "            throw new IllegalArgumentException(\"missing id\");\n"
                "        }\n"
                "    }\n\n"
                "    public String banner() {\n"
                "        return \"\"\"\n"
                "            user=%s\n"
                "            \"\"\".formatted(name);\n"
                "    }\n"
                "}\n"
            ),
        )
        _write(
            os.path.join(root, "src/main/java/com/example/repo/Repository.java"),
            (
                "package com.example.repo;\n\n"
                "import java.util.Optional;\n\n"
                "/** Generic persistence contract. */\n"
                "public interface Repository<T> {\n"
                "    Optional<T> find(String id);\n\n"
                "    default boolean exists(String id) {\n"
                "        return find(id).isPresent();\n"
                "    }\n"
                "}\n"
            ),
        )
        _write(
            os.path.join(root, "src/main/java/com/example/repo/InMemoryUserRepo.java"),
            (
                "package com.example.repo;\n\n"
                "import com.example.model.*;\n"
                "import com.example.util.Audited;\n"
                "import java.util.HashMap;\n"
                "import java.util.Map;\n"
                "import java.util.Optional;\n\n"
                "/** In-memory user store. */\n"
                "@Audited(\"repo\")\n"
                "public class InMemoryUserRepo implements Repository<UserRecord> {\n"
                "    public static class Entry {\n"
                "        public final UserRecord user;\n"
                "        public Entry(UserRecord user) {\n"
                "            this.user = user;\n"
                "        }\n"
                "    }\n\n"
                "    private final Map<String, Entry> items = new HashMap<>();\n"
                "    private int hits, misses;\n\n"
                "    static {\n"
                "        System.out.println(\"repo class loaded\");\n"
                "    }\n\n"
                "    public InMemoryUserRepo() {\n"
                "        this.hits = 0;\n"
                "        this.misses = 0;\n"
                "    }\n\n"
                "    public void save(UserRecord user) {\n"
                "        items.put(user.id(), new Entry(user));\n"
                "    }\n\n"
                "    /** Lookup user by id. */\n"
                "    @Override\n"
                "    public Optional<UserRecord> find(String id) {\n"
                "        return find(id, false);\n"
                "    }\n\n"
                "    /** Lookup user by id with optional active filter. */\n"
                "    public Optional<UserRecord> find(String id, boolean activeOnly) {\n"
                "        Entry e = items.get(id);\n"
                "        if (e == null) {\n"
                "            misses++;\n"
                "            return Optional.empty();\n"
                "        }\n"
                "        if (activeOnly && e.user.status() != Status.ACTIVE) {\n"
                "            return Optional.empty();\n"
                "        }\n"
                "        hits++;\n"
                "        return Optional.of(e.user);\n"
                "    }\n"
                "}\n"
            ),
        )
        _write(
            os.path.join(root, "src/main/java/com/example/service/UserService.java"),
            (
                "package com.example.service;\n\n"
                "import com.example.model.*;\n"
                "import com.example.repo.InMemoryUserRepo;\n"
                "import static com.example.util.Ids.nextId;\n"
                "import java.util.List;\n"
                "import java.util.Optional;\n\n"
                "/** Application service coordinating user operations. */\n"
                "public class UserService {\n"
                "    private final InMemoryUserRepo repo;\n\n"
                "    public UserService() {\n"
                "        this.repo = new InMemoryUserRepo();\n"
                "    }\n\n"
                "    public UserRecord register(String name) {\n"
                "        validate(name);\n"
                "        UserRecord u = new UserRecord(nextId(), name, Status.ACTIVE);\n"
                "        repo.save(u);\n"
                "        System.out.println(\"registered \" + u.banner());\n"
                "        return u;\n"
                "    }\n\n"
                "    public Optional<UserRecord> lookupActive(String id) {\n"
                "        try {\n"
                "            return repo.find(id, true);\n"
                "        } catch (RuntimeException ex) {\n"
                "            System.err.println(ex.getMessage());\n"
                "            return Optional.empty();\n"
                "        }\n"
                "    }\n\n"
                "    public int countAll(List<String> ids) {\n"
                "        int total = 0;\n"
                "        for (String id : ids) {\n"
                "            if (repo.find(id).isPresent()) {\n"
                "                total++;\n"
                "            }\n"
                "        }\n"
                "        return total;\n"
                "    }\n\n"
                "    private void validate(String name) {\n"
                "        if (name == null || name.isBlank()) {\n"
                "            throw new IllegalArgumentException(\"empty name\");\n"
                "        }\n"
                "    }\n"
                "}\n"
            ),
        )

    def test_java_autodetect_index_relations_statements_readability_and_build(self):
        with tempfile.TemporaryDirectory() as td:
            self._make_java_repo(td)
            langs, _ = detect_repo_languages(td)
            self.assertIn("java", langs)

            ix = os.path.join(td, "index.sqlite")
            run_index(td, db_path=ix, log=lambda _m: None)

            conn = sqlite3.connect(ix)
            conn.row_factory = sqlite3.Row
            syms_by_key = {r["key"]: dict(r) for r in conn.execute("SELECT * FROM symbols")}

            # Types: @interface, class, enum, record, interface, nested class
            self.assertIn("java:com.example.util:Audited", syms_by_key)
            self.assertEqual(syms_by_key["java:com.example.util:Audited"]["kind"], "interface")
            self.assertIn("java:com.example.model:Status", syms_by_key)
            self.assertEqual(syms_by_key["java:com.example.model:Status"]["kind"], "enum")
            self.assertEqual(syms_by_key["java:com.example.model:Status.ACTIVE"]["kind"], "enumerator")
            self.assertEqual(syms_by_key["java:com.example.model:Status.DISABLED"]["kind"], "enumerator")
            self.assertIn("java:com.example.model:UserRecord", syms_by_key)
            self.assertEqual(syms_by_key["java:com.example.model:UserRecord"]["kind"], "class")
            self.assertEqual(syms_by_key["java:com.example.model:UserRecord.id"]["kind"], "field")
            self.assertEqual(syms_by_key["java:com.example.model:UserRecord.UserRecord"]["kind"], "constructor")
            self.assertIn("java:com.example.repo:Repository", syms_by_key)
            self.assertEqual(syms_by_key["java:com.example.repo:Repository"]["kind"], "interface")
            self.assertIn("java:com.example.repo:InMemoryUserRepo.Entry", syms_by_key)
            self.assertEqual(
                syms_by_key["java:com.example.repo:InMemoryUserRepo.Entry"]["parent_id"],
                syms_by_key["java:com.example.repo:InMemoryUserRepo"]["id"],
            )

            # Multi-declarator fields (`private int hits, misses;`)
            self.assertIn("java:com.example.repo:InMemoryUserRepo.hits", syms_by_key)
            self.assertIn("java:com.example.repo:InMemoryUserRepo.misses", syms_by_key)

            # Overloaded methods both preserved with distinct keys & Javadoc attached above @Override
            find1 = "java:com.example.repo:InMemoryUserRepo.find(String)"
            find2 = "java:com.example.repo:InMemoryUserRepo.find(String,boolean)"
            self.assertIn(find1, syms_by_key)
            self.assertIn(find2, syms_by_key)
            self.assertIn("lookup user by id", (syms_by_key[find1]["documentation"] or "").lower())

            # Relationships
            rels = conn.execute(
                "SELECT r.kind, s1.key AS sk, s2.key AS dk, f1.path AS fp1, f2.path AS fp2 "
                "FROM relationships r "
                "LEFT JOIN symbols s1 ON s1.id = r.src_symbol_id "
                "LEFT JOIN symbols s2 ON s2.id = r.dst_symbol_id "
                "LEFT JOIN files f1 ON f1.id = r.src_file_id "
                "LEFT JOIN files f2 ON f2.id = r.dst_file_id"
            ).fetchall()

            inc_pairs = {(r["fp1"], r["fp2"]) for r in rels if r["kind"] == "includes"}
            self.assertIn(
                ("src/main/java/com/example/service/UserService.java",
                 "src/main/java/com/example/repo/InMemoryUserRepo.java"),
                inc_pairs,
            )
            self.assertIn(
                ("src/main/java/com/example/service/UserService.java",
                 "src/main/java/com/example/util/Ids.java"),
                inc_pairs,
            )

            inh_pairs = {(r["sk"], r["dk"]) for r in rels if r["kind"] == "inherits"}
            self.assertIn(("java:com.example.repo:InMemoryUserRepo", "java:com.example.repo:Repository"), inh_pairs)

            call_pairs = {(r["sk"], r["dk"]) for r in rels if r["kind"] == "calls"}
            # new InMemoryUserRepo() -> constructor
            self.assertIn(
                ("java:com.example.service:UserService.UserService",
                 "java:com.example.repo:InMemoryUserRepo.InMemoryUserRepo"),
                call_pairs,
            )
            # register() -> validate(), nextId(), repo.save(), u.banner()
            self.assertIn(
                ("java:com.example.service:UserService.register",
                 "java:com.example.service:UserService.validate"),
                call_pairs,
            )
            self.assertIn(
                ("java:com.example.service:UserService.register",
                 "java:com.example.util:Ids.nextId"),
                call_pairs,
            )
            self.assertIn(
                ("java:com.example.service:UserService.register",
                 "java:com.example.repo:InMemoryUserRepo.save"),
                call_pairs,
            )
            self.assertIn(
                ("java:com.example.service:UserService.register",
                 "java:com.example.model:UserRecord.banner"),
                call_pairs,
            )
            # Arity-aware overload resolution: lookupActive -> find(String,boolean), countAll -> find(String)
            self.assertIn(("java:com.example.service:UserService.lookupActive", find2), call_pairs)
            self.assertIn(("java:com.example.service:UserService.countAll", find1), call_pairs)

            # Uses edge for custom annotation @Audited
            use_pairs = {(r["sk"], r["dk"]) for r in rels if r["kind"] == "uses"}
            self.assertIn(("java:com.example.repo:InMemoryUserRepo", "java:com.example.util:Audited"), use_pairs)

            # Statements in lookupActive (try, catch, return, call) and countAll (for, if, return)
            la_kinds = {
                r["kind"]
                for r in conn.execute(
                    "SELECT kind FROM statements WHERE symbol_id=?",
                    (syms_by_key["java:com.example.service:UserService.lookupActive"]["id"],),
                )
            }
            self.assertTrue({"try", "catch", "return"}.issubset(la_kinds), la_kinds)
            ca_kinds = {
                r["kind"]
                for r in conn.execute(
                    "SELECT kind FROM statements WHERE symbol_id=?",
                    (syms_by_key["java:com.example.service:UserService.countAll"]["id"],),
                )
            }
            self.assertTrue({"for", "if", "return"}.issubset(ca_kinds), ca_kinds)

            # External JDK imports recorded as external_use facts
            ext_vals = {r[0] for r in conn.execute("SELECT value FROM facts WHERE kind='external_use'")}
            self.assertIn("java.util.Optional", ext_vals)
            self.assertIn("java.util.List", ext_vals)

            # Readability boilerplate (import block + System.out.println log call)
            svc_path = "src/main/java/com/example/service/UserService.java"
            with open(os.path.join(td, svc_path), encoding="utf-8") as f:
                svc_text = f.read()
            bp = compute_boilerplate(svc_path, svc_text, [], language="java")
            bp_kinds = {b[2] for b in bp}
            self.assertIn("include", bp_kinds)
            self.assertIn("log", bp_kinds)
            conn.close()

            # Full level-0 build + fill-regions + viewer_smoke.js + lantern trace
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                rc = cli_main(["build", td, "--level", "0", "--dot", "false"])
            self.assertEqual(rc, 0)

            kconn = sqlite3.connect(os.path.join(td, ".lantern", "lantern.sqlite"))
            java_reg_n = kconn.execute("SELECT COUNT(*) FROM regions WHERE path LIKE '%.java'").fetchone()[0]
            preamble_n = kconn.execute(
                "SELECT COUNT(*) FROM regions WHERE path LIKE '%.java' AND title='Preamble' AND plain LIKE '%declares package%'"
            ).fetchone()[0]
            kconn.close()
            self.assertGreater(java_reg_n, 0)
            self.assertGreater(preamble_n, 0)

            smoke = subprocess.run(
                ["node", "tests/viewer_smoke.js", os.path.join(td, ".lantern", "site", "index.html")],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(smoke.returncode, 0, smoke.stderr or smoke.stdout)

            # Trace impact from InMemoryUserRepo.save should reach UserService.register
            buf = io.StringIO()
            with redirect_stdout(buf), redirect_stderr(io.StringIO()):
                rc_tr = cli_main(["trace", "InMemoryUserRepo.save", "--work", os.path.join(td, ".lantern")])
            self.assertEqual(rc_tr, 0)
            self.assertIn("UserService.register", buf.getvalue())

    def test_java_review_edge_cases(self):
        # 1. comments.scan with Java text blocks containing `/*` and `//`
        tb_lines = [
            "class Tb {",
            '    String s = """',
            "        /* not a comment",
            "        // still inside text block",
            '        """;',
            "    int realCode = 1;",
            "}",
        ]
        kinds = scan_comments(tb_lines, "Tb.java", language="java")
        self.assertEqual(kinds[4], "code")
        self.assertEqual(kinds[5], "code")

        # 2. fill.standard_function_note Java edge cases
        n1 = standard_function_note(
            {"kind": "method", "sig": "public <T> Map<String, List<T>> compute(Map<String, List<T>> input, int limit)"},
            lang="java",
        )
        self.assertEqual(n1, "A member function that takes 2 parameters and returns a value.")
        n2 = standard_function_note(
            {"kind": "method", "sig": '@com.example.Audited("repo") public void run(int x)'},
            lang="java",
        )
        self.assertEqual(n2, "A member function that takes one parameter and returns nothing.")
        n3 = standard_function_note(
            {"kind": "method", "sig": 'String value() default "default";'},
            lang="java",
        )
        self.assertEqual(n3, "A member function that takes no parameters and returns a value.")

        # 3. Full parser / resolver / trace / readability edge-case repo
        with tempfile.TemporaryDirectory() as td:
            _write(
                os.path.join(td, "src/p/Base.java"),
                (
                    "package p;\n"
                    "public @interface Audited { String value() default \"\"; }\n"
                    "public @interface Nullable {}\n"
                    "public class Record {}\n"
                    "public class Outer<T> {\n"
                    "    public static class Inner {\n"
                    "        public static void foo() {}\n"
                    "    }\n"
                    "}\n"
                    "public class Helper {\n"
                    "    public void help() {}\n"
                    "    public void overloaded(int a) {}\n"
                    "    public void overloaded(int a, int b) {}\n"
                    "}\n"
                ),
            )
            _write(
                os.path.join(td, "src/q/Edge.java"),
                (
                    "package q;\n"
                    "import p.Helper;\n"
                    "import p.Nullable;\n"
                    "import p.Outer;\n"
                    "import p.Record;\n"
                    "import java.util.HashMap;\n"
                    "import java.util.List;\n"
                    "import java.util.Map;\n\n"
                    "@p.Audited(\"cls\")\n"
                    "public class Edge {\n"
                    "    private Helper helper;\n"
                    "    private Record rec;\n"
                    "    private Map<String, Integer> map1 = new HashMap<String, Integer>(), map2 = null;\n"
                    "    public int dup() { return 1; }\n"
                    "    private int dup;\n"
                    "    private int beforeInline; // trailing inline comment\n\n"
                    "    public Edge() { this(1); }\n"
                    "    public Edge(int x) { this.dup = x; }\n\n"
                    "    public <T extends Helper> @Nullable T genericBound(Map<String, List<T>> m) { return null; }\n"
                    "    public void afterGeneric() {}\n\n"
                    "    public void takeInner(Outer<String>.Inner inner) {\n"
                    "        Outer.Inner.foo();\n"
                    "    }\n\n"
                    "    public void callEdge() {\n"
                    "        this.helper.help();\n"
                    "        helper.overloaded(1 < 2, 3 > 4);\n"
                    "        helper.overloaded(1 << 2, 3 >> 1);\n"
                    "        var localH = new Helper();\n"
                    "        localH.help();\n"
                    "        Runnable r = helper::help;\n"
                    "        int y = 0x1e+afterGenericInt();\n"
                    "        if (y > 0) if (y > 1) { afterGeneric(); }\n"
                    "        dup();\n"
                    "    }\n\n"
                    "    private int afterGenericInt() { return 1; }\n"
                    "    public void run() {}\n"
                    "    public void anonTest() {\n"
                    "        Runnable r = new Runnable() {\n"
                    "            public void run() {}\n"
                    "        };\n"
                    "    }\n"
                    "}\n"
                ),
            )
            # Multi-module duplicate FQN
            _write(os.path.join(td, "modA/dup/Same.java"), "package dup;\npublic class Same { public void m() {} }\n")
            _write(os.path.join(td, "modB/dup/Same.java"), "package dup;\npublic class Same { public void m() {} }\n")

            ix = os.path.join(td, "ix.sqlite")
            run_index(td, db_path=ix, log=lambda _m: None)
            conn = sqlite3.connect(ix)
            conn.row_factory = sqlite3.Row
            syms = {r["key"]: dict(r) for r in conn.execute("SELECT * FROM symbols")}

            # P0 #1: method after `<T extends Helper> @Nullable T` is intact
            self.assertIn("java:q:Edge.genericBound", syms)
            self.assertIn("java:q:Edge.afterGeneric", syms)
            # P1 #2: no phantom `Integer` field from `new HashMap<String, Integer>()`
            self.assertIn("java:q:Edge.map1", syms)
            self.assertIn("java:q:Edge.map2", syms)
            self.assertNotIn("java:q:Edge.Integer", syms)
            # P2 #14: trailing inline comment not attached to next decl
            edge_ctor0 = "java:q:Edge.Edge#0"
            self.assertNotIn("trailing inline", (syms[edge_ctor0]["documentation"] or "").lower())
            # P2 #21: both duplicate-FQN modules retain their own class + method
            same_m = [k for k in syms if k.startswith("java:dup:Same") and k.endswith(".m")]
            self.assertEqual(len(same_m), 2)

            rels = conn.execute(
                "SELECT r.kind, s1.key AS sk, s2.key AS dk FROM relationships r "
                "JOIN symbols s1 ON s1.id = r.src_symbol_id "
                "JOIN symbols s2 ON s2.id = r.dst_symbol_id"
            ).fetchall()
            rel_set = {(r["kind"], r["sk"], r["dk"]) for r in rels}

            # P1 #8: qualified annotation `@p.Audited`
            self.assertIn(("uses", "java:q:Edge", "java:p:Audited"), rel_set)
            # P2 #12: generic bound `<T extends Helper>`
            self.assertIn(("uses", "java:q:Edge.genericBound", "java:p:Helper"), rel_set)
            # P2 #13: project type named `Record`
            self.assertIn(("uses", "java:q:Edge.rec", "java:p:Record"), rel_set)
            # P1 #9: chained calls, var local, method ref, this(1)
            self.assertIn(("calls", "java:q:Edge.takeInner", "java:p:Outer.Inner.foo"), rel_set)
            self.assertIn(("calls", "java:q:Edge.callEdge", "java:p:Helper.help"), rel_set)
            self.assertIn(("uses", "java:q:Edge.callEdge", "java:p:Helper.help"), rel_set)
            self.assertIn(("calls", "java:q:Edge.Edge#0", "java:q:Edge.Edge(int)"), rel_set)
            # P1 #7: `1 < 2, 3 > 4` and `1 << 2, 3 >> 1` resolve to 2-arg overload, not 1-arg
            self.assertIn(("calls", "java:q:Edge.callEdge", "java:p:Helper.overloaded(int,int)"), rel_set)
            self.assertNotIn(("calls", "java:q:Edge.callEdge", "java:p:Helper.overloaded(int)"), rel_set)
            # P1 #10: `this.dup = x;` resolves to field `dup`, not method `dup()`
            dup_field_keys = [k for k in syms if k.startswith("java:q:Edge.dup") and syms[k]["kind"] == "field"]
            self.assertEqual(len(dup_field_keys), 1)
            self.assertIn(("uses", "java:q:Edge.Edge(int)", dup_field_keys[0]), rel_set)
            self.assertNotIn(("uses", "java:q:Edge.Edge(int)", "java:q:Edge.dup"), rel_set)
            # P2 #16: anonymous inner class `public void run() {}` must NOT emit false call to Edge.run
            self.assertNotIn(("calls", "java:q:Edge.anonTest", "java:q:Edge.run"), rel_set)
            # P2 #18: `0x1e+afterGenericInt()` resolves call to `afterGenericInt`
            self.assertIn(("calls", "java:q:Edge.callEdge", "java:q:Edge.afterGenericInt"), rel_set)
            # P2 #17: `if (y > 0) if (y > 1) { afterGeneric(); }` does not swallow `dup();`
            ce_stmts = conn.execute(
                "SELECT kind, parent_idx, parts FROM statements WHERE symbol_id=?",
                (syms["java:q:Edge.callEdge"]["id"],),
            ).fetchall()
            dup_calls = [r for r in ce_stmts if r["kind"] == "call" and "dup" in (r["parts"] or "")]
            self.assertTrue(dup_calls and dup_calls[0]["parent_idx"] is None)
            conn.close()

            # P1 #11: trace suffix@path & overload disambiguation ID hint
            tg = TraceGraph(ix)
            rk, rid = tg.resolve_target("Helper.help@src/p/Base.java")
            self.assertEqual(rk, "symbol")
            self.assertEqual(tg.symbols[rid]["qualified_name"], "p.Helper.help")
            with self.assertRaises(TraceError) as ctx:
                tg.resolve_target("Helper.overloaded")
            self.assertIn("id=", str(ctx.exception))

            # P2 #19: custom log_calls applied to Java
            cfg = Config(log_calls=["myCustomLog"])
            configure_readability(cfg)
            try:
                bp = compute_boilerplate("A.java", "class A {\n    void f() {\n        myCustomLog(\"hi\");\n    }\n}\n", [], language="java")
                self.assertIn("log", {b[2] for b in bp})
            finally:
                configure_readability(Config())


if __name__ == "__main__":
    unittest.main()
