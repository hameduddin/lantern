"""Comprehensive unit tests for pure-stdlib Swift backend (`lantern/backends/swift_backend.py`)."""

from __future__ import annotations

import json
import os
import tempfile
import unittest

from lantern.backends import swift_backend


def _write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


class SwiftLexerTests(unittest.TestCase):
    def test_nested_comments_strings_interpolations_raw_and_backticks(self):
        src = (
            "/* outer /* nested /* deep */ still */ outer */\n"
            "/// Doc line 1\n"
            "/** Block doc */\n"
            'let s1 = "hello \\(greet("world \\(1 + 2)"))!"\n'
            'let raw1 = #"no \\(interp) and \\#(real("ok")) and "quotes""#\n'
            'let raw2 = ##"has "# inside"##\n'
            'let multi = #"""\n'
            'line "one"\n'
            '\\#(foo(1, 2))\n'
            '"""#\n'
            "@MainActor func `default`() -> Int { let r = 0..<10; return 1...5; }\n"
            "#if DEBUG\n"
            "#endif\n"
        )
        toks = swift_backend.tokenize_swift(src)
        comments = [t for t in toks if t.kind == "COMMENT"]
        self.assertEqual(len(comments), 3)
        self.assertIn("/* deep */", comments[0].val)
        self.assertEqual(comments[0].line, 1)

        strs = [t for t in toks if t.kind == "STR"]
        self.assertEqual(len(strs), 4)
        self.assertIn("greet", strs[0].val)
        self.assertTrue(strs[1].val.startswith('#"') and strs[1].val.endswith('"#'))
        self.assertTrue(strs[2].val.startswith('##"') and strs[2].val.endswith('"##'))
        self.assertTrue(strs[3].val.startswith('#"""') and strs[3].val.endswith('"""#'))

        # Backtick-escaped `default` must lex as IDENT with unescaped val "default"
        bt = [t for t in toks if t.val == "default"]
        self.assertEqual(len(bt), 1)
        self.assertEqual(bt[0].kind, "IDENT")

        # @MainActor and #if / #endif
        attrs = [t.val for t in toks if t.kind == "ATTR"]
        self.assertIn("@MainActor", attrs)
        hashes = [t.val for t in toks if t.kind == "HASH"]
        self.assertEqual(hashes, ["#if", "#endif"])

        # Numbers must not swallow `..<` or `...`
        ops = [t.val for t in toks if t.kind == "OP"]
        self.assertIn("..<", ops)
        self.assertIn("...", ops)
        nums = [t.val for t in toks if t.kind == "NUM"]
        self.assertEqual(nums, ["0", "10", "1", "5"])


class SwiftBackendTests(unittest.TestCase):
    def _build_multi_target_repo(self, root: str) -> list[str]:
        _write(
            os.path.join(root, "Package.swift"),
            (
                "// swift-tools-version: 5.9\n"
                "import PackageDescription\n\n"
                "let package = Package(\n"
                '    name: "SamplePkg",\n'
                "    targets: [\n"
                '        .target(name: "CoreKit"),\n'
                '        .executableTarget(\n'
                '            name: "AppCLI",\n'
                '            dependencies: ["CoreKit"],\n'
                '            path: "CustomApp"\n'
                "        ),\n"
                '        .macro(name: "MyMacros", path: "Macros/MyMacros"),\n'
                '        .testTarget(name: "CoreKitTests", dependencies: ["CoreKit"]),\n'
                "    ]\n"
                ")\n"
            ),
        )
        # Should be skipped by Package.swift walker
        _write(os.path.join(root, ".build", "Package.swift"), '.target(name: "Ignored")\n')

        _write(
            os.path.join(root, "Sources", "CoreKit", "Models.swift"),
            (
                "import Foundation\n\n"
                "/// A persistence protocol.\n"
                "public protocol Storable {\n"
                "    associatedtype ID\n"
                "    var id: ID { get }\n"
                "    func save() throws\n"
                "}\n\n"
                "/// Alias for record identifiers.\n"
                "public typealias RecordID = String\n\n"
                "/// Status of a record.\n"
                "public enum Status: String {\n"
                "    case active = \"active\"\n"
                "    case failed(RecordID)\n"
                "}\n\n"
                "/** Base entity class. */\n"
                "open class Entity {\n"
                "    public let id: RecordID\n"
                "    public init(id: RecordID) {\n"
                "        self.id = id\n"
                "    }\n"
                "    public init?(rawId: String) {\n"
                "        self.id = rawId\n"
                "    }\n"
                "    deinit {}\n"
                "    open func describe() -> String {\n"
                "        return id\n"
                "    }\n"
                "}\n\n"
                "/// Thread-safe cache actor.\n"
                "public actor Cache<T: Storable> where T.ID == RecordID {\n"
                "    private var items: [RecordID: T] = [:]\n"
                "    public private(set) var count: Int = 0\n"
                "    public init() {}\n"
                "    public subscript(key: RecordID) -> T? {\n"
                "        return items[key]\n"
                "    }\n"
                "    public func store(_ item: T) async throws {\n"
                "        try item.save()\n"
                "        items[item.id] = item\n"
                "        count += 1\n"
                "    }\n"
                "    internal func internalHelper() -> Int {\n"
                "        return count\n"
                "    }\n"
                "    private func secretHelper() {}\n"
                "}\n\n"
                "public struct Record: Storable {\n"
                "    public typealias ID = RecordID\n"
                "    public let id: RecordID\n"
                "    public var status: Status\n"
                "    public init(id: RecordID, status: Status) {\n"
                "        self.id = id\n"
                "        self.status = status\n"
                "    }\n"
                "    public func save() throws {}\n"
                "}\n\n"
                "public func makeRecord(id: RecordID) -> Record {\n"
                "    return Record(id: id, status: .active)\n"
                "}\n\n"
                "public func makeRecord(id: RecordID, status: Status) -> Record {\n"
                "    return Record(id: id, status: status)\n"
                "}\n"
            ),
        )

        # Extension in a separate file of the same module adding conformance + methods
        _write(
            os.path.join(root, "Sources", "CoreKit", "Entity+Ext.swift"),
            (
                "public protocol Printable {\n"
                "    func render() -> String\n"
                "}\n\n"
                "public extension Entity: Printable {\n"
                "    func render() -> String {\n"
                "        return self.describe()\n"
                "    }\n"
                "    func `default`() -> RecordID {\n"
                "        return self.id\n"
                "    }\n"
                "}\n\n"
                "extension String {\n"
                "    func trimmed() -> String { return self }\n"
                "}\n"
            ),
        )

        # Macro target
        _write(
            os.path.join(root, "Macros", "MyMacros", "Macros.swift"),
            (
                "@freestanding(expression)\n"
                "public macro stringify<T>(_ value: T) -> (T, String) = #externalMacro(module: \"M\", type: \"S\")\n"
            ),
        )

        # Executable target using custom path + @main
        _write(
            os.path.join(root, "CustomApp", "AppEntry.swift"),
            (
                "import CoreKit\n"
                "import struct CoreKit.Record\n\n"
                "@main\n"
                "struct MyApp {\n"
                "    let entity: Entity\n"
                "    static func main() async throws {\n"
                "        let rec = makeRecord(id: \"1\")\n"
                "        try rec.save()\n"
                "        let ent = Entity(id: \"e1\")\n"
                "        let rendered = ent.render()\n"
                "        let cache = Cache<Record>()\n"
                "        try await cache.store(rec)\n"
                "        _ = rendered\n"
                "    }\n"
                "    func inspect(e: Entity) -> String {\n"
                "        let local: Record = Record(id: e.id, status: .active)\n"
                "        _ = self.entity.render()\n"
                "        return e.describe() + local.id\n"
                "    }\n"
                "}\n"
            ),
        )

        # Test target with both XCTestCase (including transitive subclass) and Swift Testing @Suite/@Test
        _write(
            os.path.join(root, "Tests", "CoreKitTests", "CoreKitTests.swift"),
            (
                "import XCTest\n"
                "import Testing\n"
                "@testable import CoreKit\n\n"
                "class BaseTestCase: XCTestCase {}\n\n"
                "final class CacheTests: BaseTestCase {\n"
                "    func testCacheStoresRecord() async throws {\n"
                "        let cache = Cache<Record>()\n"
                "        let rec = makeRecord(id: \"42\")\n"
                "        try await cache.store(rec)\n"
                "        _ = await cache.internalHelper()\n"
                "    }\n"
                "    func helperNotATest(x: Int) {}\n"
                "}\n\n"
                "@Suite\n"
                "struct ModernRecordTests {\n"
                '    @Test("saves record cleanly")\n'
                "    func checkSave() throws {\n"
                "        let r = Record(id: \"1\", status: .active)\n"
                "        try r.save()\n"
                "    }\n"
                "}\n"
            ),
        )

        return [
            "Sources/CoreKit/Models.swift",
            "Sources/CoreKit/Entity+Ext.swift",
            "Macros/MyMacros/Macros.swift",
            "CustomApp/AppEntry.swift",
            "Tests/CoreKitTests/CoreKitTests.swift",
        ]

    def test_package_targets_symbols_extensions_relations_and_facts(self):
        with tempfile.TemporaryDirectory() as td:
            files = self._build_multi_target_repo(td)
            data = swift_backend.run(td, None, files, log=lambda _m: None)

            self.assertEqual(data.indexer, "swift-stdlib")
            self.assertEqual(data.paths, set(files))

            # Package.swift targets mapped to modules
            self.assertIn("swift:CoreKit:Storable", data.symbols)
            self.assertIn("swift:AppCLI:MyApp", data.symbols)
            self.assertIn("swift:MyMacros:stringify", data.symbols)
            self.assertIn("swift:CoreKitTests:CacheTests", data.symbols)

            # Kinds check
            self.assertEqual(data.symbols["swift:CoreKit:Storable"].kind, "trait")
            self.assertEqual(data.symbols["swift:CoreKit:RecordID"].kind, "type_alias")
            self.assertEqual(data.symbols["swift:CoreKit:Status"].kind, "enum")
            self.assertEqual(data.symbols["swift:CoreKit:Status.active"].kind, "enumerator")
            self.assertEqual(data.symbols["swift:CoreKit:Status.failed"].kind, "enumerator")
            self.assertEqual(data.symbols["swift:CoreKit:Entity"].kind, "class")
            self.assertEqual(data.symbols["swift:CoreKit:Entity.deinit"].kind, "destructor")
            self.assertEqual(data.symbols["swift:CoreKit:Cache"].kind, "class")  # actor -> class
            self.assertEqual(data.symbols["swift:CoreKit:Cache.subscript"].kind, "method")
            self.assertEqual(data.symbols["swift:CoreKit:Cache.items"].kind, "field")
            self.assertEqual(data.symbols["swift:CoreKit:Record"].kind, "struct")
            self.assertEqual(data.symbols["swift:MyMacros:stringify"].kind, "macro")
            self.assertEqual(data.symbols["swift:CoreKit:makeRecord"].kind, "function")

            # Doc comments preserved
            self.assertIn("persistence protocol", (data.symbols["swift:CoreKit:Storable"].documentation or "").lower())
            self.assertIn("base entity class", (data.symbols["swift:CoreKit:Entity"].documentation or "").lower())
            self.assertIn("thread-safe cache", (data.symbols["swift:CoreKit:Cache"].documentation or "").lower())

            # Protocol requirements are declarations (is_definition=False)
            self.assertFalse(data.symbols["swift:CoreKit:Storable.save"].is_definition)
            self.assertTrue(data.symbols["swift:CoreKit:Record.save"].is_definition)

            # Collision disambiguation for overloaded functions & multiple inits
            init_keys = [k for k in data.symbols if k.startswith("swift:CoreKit:Entity.init")]
            self.assertEqual(len(init_keys), 2)
            self.assertTrue(any("@Sources/CoreKit/Models.swift:" in k for k in init_keys))
            self.assertTrue(all(data.symbols[k].kind == "constructor" for k in init_keys))

            make_keys = [k for k in data.symbols if k.startswith("swift:CoreKit:makeRecord")]
            self.assertEqual(len(make_keys), 2)
            self.assertTrue(any("@Sources/CoreKit/Models.swift:" in k for k in make_keys))

            # Extension members attached to resolved parent_key + backtick method `default`
            self.assertIn("swift:CoreKit:Entity.render", data.symbols)
            self.assertEqual(data.symbols["swift:CoreKit:Entity.render"].parent_key, "swift:CoreKit:Entity")
            self.assertIn("swift:CoreKit:Entity.default", data.symbols)
            self.assertEqual(data.symbols["swift:CoreKit:Entity.default"].parent_key, "swift:CoreKit:Entity")
            # Extension on external String still registered cleanly
            self.assertIn("swift:CoreKit:String.trimmed", data.symbols)

            # Every definition/declaration occurrence must be single-line
            def_occs = [o for o in data.occurrences if o.role in ("definition", "declaration")]
            self.assertGreater(len(def_occs), 15)
            for o in def_occs:
                self.assertEqual(o.start_line, o.end_line, f"Multi-line def occ: {o}")
                self.assertGreater(o.end_col, o.start_col)

            # Relationships: includes
            inc_pairs = {(r.src_path, r.dst_path) for r in data.relationships if r.kind == "includes"}
            self.assertIn(("CustomApp/AppEntry.swift", "Sources/CoreKit/Entity+Ext.swift"), inc_pairs)
            self.assertIn(("Tests/CoreKitTests/CoreKitTests.swift", "Sources/CoreKit/Entity+Ext.swift"), inc_pairs)

            # Relationships: inherits (direct + via extension!)
            inh_pairs = {(r.src_key, r.dst_key) for r in data.relationships if r.kind == "inherits"}
            self.assertIn(("swift:CoreKit:Record", "swift:CoreKit:Storable"), inh_pairs)
            self.assertIn(("swift:CoreKit:Entity", "swift:CoreKit:Printable"), inh_pairs)
            self.assertIn(("swift:CoreKitTests:CacheTests", "swift:CoreKitTests:BaseTestCase"), inh_pairs)

            # Relationships: calls (local var tracking, self., cross-module, @testable internal, extension method)
            call_pairs = {(r.src_key, r.dst_key) for r in data.relationships if r.kind == "calls"}
            self.assertIn(("swift:CoreKit:Entity.render", "swift:CoreKit:Entity.describe"), call_pairs)
            self.assertIn(("swift:AppCLI:MyApp.main", "swift:CoreKit:makeRecord"), call_pairs)
            self.assertIn(("swift:AppCLI:MyApp.main", "swift:CoreKit:Record.save"), call_pairs)
            self.assertIn(("swift:AppCLI:MyApp.main", "swift:CoreKit:Entity.render"), call_pairs)
            self.assertIn(("swift:AppCLI:MyApp.main", "swift:CoreKit:Cache.store"), call_pairs)
            self.assertIn(("swift:AppCLI:MyApp.inspect", "swift:CoreKit:Entity.describe"), call_pairs)
            self.assertIn(("swift:AppCLI:MyApp.inspect", "swift:CoreKit:Entity.render"), call_pairs)
            # @testable import CoreKit lets CacheTests resolve internal method `internalHelper`
            self.assertIn(("swift:CoreKitTests:CacheTests.testCacheStoresRecord", "swift:CoreKit:Cache.internalHelper"), call_pairs)

            # Relationships: uses (signature type refs, field types, generic bounds, etc.)
            use_pairs = {(r.src_key, r.dst_key) for r in data.relationships if r.kind == "uses"}
            self.assertIn(("swift:CoreKit:Cache", "swift:CoreKit:Storable"), use_pairs)
            self.assertIn(("swift:CoreKit:Cache", "swift:CoreKit:RecordID"), use_pairs)
            self.assertIn(("swift:CoreKit:Status.failed", "swift:CoreKit:RecordID"), use_pairs)
            self.assertIn(("swift:AppCLI:MyApp.entity", "swift:CoreKit:Entity"), use_pairs)

            # Facts: all must set source="swift-stdlib"
            self.assertTrue(data.facts)
            self.assertTrue(all(f.source == "swift-stdlib" for f in data.facts))

            # Visibility facts
            vis_by_key = {f.symbol_key: f.value for f in data.facts if f.kind == "visibility"}
            self.assertEqual(vis_by_key["swift:CoreKit:Entity"], "public")            # open -> public
            self.assertEqual(vis_by_key["swift:CoreKit:Storable.save"], "public")     # protocol req -> public
            self.assertEqual(vis_by_key["swift:CoreKit:Cache.count"], "public")       # public private(set) -> public
            self.assertEqual(vis_by_key["swift:CoreKit:Cache.items"], "private")      # private -> private
            self.assertEqual(vis_by_key["swift:CoreKit:Cache.internalHelper"], "internal")
            self.assertEqual(vis_by_key["swift:CoreKit:Entity.render"], "public")     # inherited from `public extension`

            # Entry point facts
            ep_keys = {f.symbol_key for f in data.facts if f.kind == "entry_point"}
            self.assertIn("swift:AppCLI:MyApp", ep_keys)

            # External use facts
            ext_mods = {f.value for f in data.facts if f.kind == "external_use"}
            self.assertIn("Foundation", ext_mods)
            self.assertIn("XCTest", ext_mods)
            self.assertIn("Testing", ext_mods)
            self.assertNotIn("CoreKit", ext_mods)

            # Test scope & test case facts
            test_scope_keys = {f.symbol_key for f in data.facts if f.kind == "test_scope"}
            self.assertIn("swift:CoreKitTests:CacheTests", test_scope_keys)
            self.assertIn("swift:CoreKitTests:CacheTests.testCacheStoresRecord", test_scope_keys)
            self.assertIn("swift:CoreKitTests:ModernRecordTests", test_scope_keys)
            self.assertIn("swift:CoreKitTests:ModernRecordTests.checkSave", test_scope_keys)
            self.assertNotIn("swift:CoreKit:Cache", test_scope_keys)

            tc_by_key = {
                f.symbol_key: json.loads(f.value)
                for f in data.facts
                if f.kind == "test_case"
            }
            self.assertIn("swift:CoreKitTests:CacheTests.testCacheStoresRecord", tc_by_key)
            self.assertEqual(tc_by_key["swift:CoreKitTests:CacheTests.testCacheStoresRecord"]["macro"], "XCTest")
            self.assertIn("swift:CoreKit:Cache.store", tc_by_key["swift:CoreKitTests:CacheTests.testCacheStoresRecord"]["callees"])
            self.assertNotIn("swift:CoreKitTests:CacheTests.helperNotATest", tc_by_key)

            self.assertIn("swift:CoreKitTests:ModernRecordTests.checkSave", tc_by_key)
            self.assertEqual(tc_by_key["swift:CoreKitTests:ModernRecordTests.checkSave"]["macro"], "@Test")
            self.assertEqual(tc_by_key["swift:CoreKitTests:ModernRecordTests.checkSave"]["name"], "saves record cleanly")
            self.assertIn("swift:CoreKit:Record.save", tc_by_key["swift:CoreKitTests:ModernRecordTests.checkSave"]["callees"])

    def test_entry_points_main_swift_and_ui_ns_application_main_and_fallback_modules(self):
        with tempfile.TemporaryDirectory() as td:
            _write(os.path.join(td, "main.swift"), "let greeting = \"hi\"\nprint(greeting)\n")
            _write(
                os.path.join(td, "Sources", "LegacyApp", "Delegate.swift"),
                (
                    "@UIApplicationMain\n"
                    "class AppDelegate {\n"
                    "    func boot() {}\n"
                    "}\n"
                    "@NSApplicationMain\n"
                    "class MacDelegate {}\n"
                ),
            )
            _write(os.path.join(td, "Utils", "Helper.swift"), "func helper() {}\n")
            _write(
                os.path.join(td, "Tests", "UnitSuite", "MyTests.swift"),
                "import Testing\n@Test func quickCheck() {}\n",
            )
            files = [
                "main.swift",
                "Sources/LegacyApp/Delegate.swift",
                "Utils/Helper.swift",
                "Tests/UnitSuite/MyTests.swift",
            ]
            data = swift_backend.run(td, None, files, log=lambda _m: None)

            # Fallback module names
            self.assertIn("swift:LegacyApp:AppDelegate", data.symbols)
            self.assertIn("swift:Utils:helper", data.symbols)
            self.assertIn("swift:UnitSuite:quickCheck", data.symbols)

            # Entry points: main.swift (symbol_key=None), @UIApplicationMain, @NSApplicationMain
            eps = [f for f in data.facts if f.kind == "entry_point"]
            self.assertTrue(any(f.path == "main.swift" and f.symbol_key is None for f in eps))
            self.assertTrue(any(f.symbol_key == "swift:LegacyApp:AppDelegate" for f in eps))
            self.assertTrue(any(f.symbol_key == "swift:LegacyApp:MacDelegate" for f in eps))

    def test_cfg_statements_control_flow_and_cap(self):
        with tempfile.TemporaryDirectory() as td:
            _write(
                os.path.join(td, "Sources", "Flow", "Flow.swift"),
                (
                    "enum FlowErr: Error { case bad }\n"
                    "func runFlow(items: [Int], mode: Int) throws -> Int {\n"
                    "    guard !items.isEmpty else {\n"
                    "        return 0\n"
                    "    }\n"
                    "    var total = 0\n"
                    "    if mode == 1 {\n"
                    "        total = compute(1)\n"
                    "    } else if mode == 2 {\n"
                    "        total = compute(2)\n"
                    "    } else {\n"
                    "        total = compute(3)\n"
                    "    }\n"
                    "    for x in items {\n"
                    "        if x < 0 { continue }\n"
                    "        total += x\n"
                    "    }\n"
                    "    while total > 100 {\n"
                    "        total -= 10\n"
                    "        if total == 50 { break }\n"
                    "    }\n"
                    "    repeat {\n"
                    "        total += 1\n"
                    "    } while total < 5\n"
                    "    switch mode {\n"
                    "    case 1:\n"
                    "        logStep(1)\n"
                    "    case 2:\n"
                    "        logStep(2)\n"
                    "    default:\n"
                    "        logStep(0)\n"
                    "    }\n"
                    "    do {\n"
                    "        try riskyOp()\n"
                    "    } catch FlowErr.bad {\n"
                    "        throw FlowErr.bad\n"
                    "    } catch {\n"
                    "        return -1\n"
                    "    }\n"
                    "    return total\n"
                    "}\n"
                    "func compute(_ v: Int) -> Int { return v }\n"
                    "func logStep(_ v: Int) {}\n"
                    "func riskyOp() throws {}\n"
                ),
            )
            # Also generate a huge function to test the 200-statement cap
            many_calls = "\n".join(f"    logStep({i})" for i in range(250))
            _write(
                os.path.join(td, "Sources", "Flow", "Huge.swift"),
                f"func hugeFunc() {{\n{many_calls}\n}}\n",
            )
            files = ["Sources/Flow/Flow.swift", "Sources/Flow/Huge.swift"]
            data = swift_backend.run(td, None, files, log=lambda _m: None)

            stmts = data.statements[("Sources/Flow/Flow.swift", "swift:Flow:runFlow")]
            kinds = [s[2] for s in stmts]

            # Guard emitted as "if" with "guard ..." in head and direct early-exit child `return`
            guard_idxs = [
                idx for idx, s in enumerate(stmts)
                if s[2] == "if" and (s[4].get("head") or "").startswith("guard ")
            ]
            self.assertEqual(len(guard_idxs), 1)
            g_idx = guard_idxs[0]
            g_children = [s for s in stmts if s[3] == g_idx]
            self.assertEqual(len(g_children), 1)
            self.assertEqual(g_children[0][2], "return")
            self.assertEqual(g_children[0][4].get("expr"), "0")

            # if / else / else if chain
            self.assertIn("else", kinds)
            # for ... in ... -> range_for with head
            rfor = [s for s in stmts if s[2] == "range_for"]
            self.assertEqual(len(rfor), 1)
            self.assertIn("in items", rfor[0][4].get("head", ""))
            # while with head
            wh = [s for s in stmts if s[2] == "while"]
            self.assertEqual(len(wh), 1)
            self.assertIn("total > 100", wh[0][4].get("head", ""))
            # repeat ... while -> "do" with head
            rep = [s for s in stmts if s[2] == "do"]
            self.assertEqual(len(rep), 1)
            self.assertIn("total < 5", rep[0][4].get("head", ""))
            # switch + child cases (including default)
            sw_idxs = [idx for idx, s in enumerate(stmts) if s[2] == "switch"]
            self.assertEqual(len(sw_idxs), 1)
            sw_idx = sw_idxs[0]
            self.assertEqual(stmts[sw_idx][4].get("head"), "mode")
            sw_cases = [s for s in stmts if s[3] == sw_idx and s[2] == "case"]
            self.assertEqual(len(sw_cases), 3)
            self.assertEqual([c[4].get("head") for c in sw_cases], ["1", "2", "default"])
            # do / catch -> "try" + child "catch"
            try_idxs = [idx for idx, s in enumerate(stmts) if s[2] == "try"]
            self.assertEqual(len(try_idxs), 1)
            t_idx = try_idxs[0]
            catches = [s for s in stmts if s[3] == t_idx and s[2] == "catch"]
            self.assertEqual(len(catches), 2)
            self.assertIn("FlowErr", catches[0][4].get("head", ""))
            # Exits and call statements
            self.assertIn("continue", kinds)
            self.assertIn("break", kinds)
            self.assertIn("throw", kinds)
            self.assertIn("return", kinds)
            callees = {s[4].get("callee") for s in stmts if s[2] == "call"}
            self.assertIn("compute", callees)
            self.assertIn("logStep", callees)
            self.assertIn("riskyOp", callees)

            # Cap at 200 statements
            huge_stmts = data.statements[("Sources/Flow/Huge.swift", "swift:Flow:hugeFunc")]
            self.assertEqual(len(huge_stmts), 200)

    def test_swift_edge_cases_nested_types_class_members_visibility_and_directives(self):
        with tempfile.TemporaryDirectory() as td:
            _write(
                os.path.join(td, "Package.swift"),
                (
                    "import PackageDescription\n"
                    "let package = Package(\n"
                    '    name: "EdgePkg",\n'
                    "    targets: [\n"
                    '        .target(name: "LibA"),\n'
                    '        .target(name: "LibB", dependencies: ["LibA", .target(name: "LibA"), .product(name: "Ext", package: "ExtPkg")]),\n'
                    "    ]\n"
                    ")\n"
                ),
            )
            _write(
                os.path.join(td, "Sources", "LibA", "Outer.swift"),
                (
                    "#if DEBUG\n"
                    "public protocol Tagging {\n"
                    "    func tag() -> String\n"
                    "}\n"
                    "#endif\n\n"
                    "public class Outer {\n"
                    "    public struct Inner {\n"
                    "        public let label: String\n"
                    "        public init(label: String) { self.label = label }\n"
                    "    }\n"
                    "    public class var version: Int { return 1 }\n"
                    "    public class func makeInner() -> Inner {\n"
                    "        return Inner(label: \"v\")\n"
                    "    }\n"
                    "    public static func == (lhs: Outer, rhs: Outer) -> Bool {\n"
                    "        return true\n"
                    "    }\n"
                    "    fileprivate func onlyInFile() {}\n"
                    "}\n\n"
                    "extension Outer.Inner: Tagging {\n"
                    "    public func tag() -> String {\n"
                    "        return self.label\n"
                    "    }\n"
                    "}\n\n"
                    "internal func internalOnly() {}\n"
                    "private func privateOnly() {}\n"
                ),
            )
            _write(
                os.path.join(td, "Sources", "LibB", "Consumer.swift"),
                (
                    "import LibA\n\n"
                    "public func useLibA(opt: Outer.Inner?) -> String {\n"
                    "    let inner = Outer.makeInner()\n"
                    "    _ = opt?.tag()\n"
                    "    internalOnly()\n"
                    "    privateOnly()\n"
                    "    return inner.tag()\n"
                    "}\n"
                ),
            )

            targets = swift_backend._discover_swift_targets(td)
            tmap = {t.name: t for t in targets}
            self.assertEqual(tmap["LibB"].deps, ["LibA", "LibA", "Ext"])

            files = ["Sources/LibA/Outer.swift", "Sources/LibB/Consumer.swift"]
            data = swift_backend.run(td, None, files, log=lambda _m: None)

            # #if DEBUG protocol indexed; nested struct; class var & class func NOT misparsed as nested class
            self.assertIn("swift:LibA:Tagging", data.symbols)
            self.assertIn("swift:LibA:Outer.Inner", data.symbols)
            self.assertEqual(data.symbols["swift:LibA:Outer.Inner"].kind, "struct")
            self.assertEqual(data.symbols["swift:LibA:Outer.Inner"].parent_key, "swift:LibA:Outer")
            self.assertEqual(data.symbols["swift:LibA:Outer.version"].kind, "field")
            self.assertEqual(data.symbols["swift:LibA:Outer.makeInner"].kind, "method")
            self.assertIn("swift:LibA:Outer.==", data.symbols)

            # Extension on nested type `Outer.Inner: Tagging`
            self.assertIn("swift:LibA:Outer.Inner.tag", data.symbols)
            self.assertEqual(data.symbols["swift:LibA:Outer.Inner.tag"].parent_key, "swift:LibA:Outer.Inner")
            inh_pairs = {(r.src_key, r.dst_key) for r in data.relationships if r.kind == "inherits"}
            self.assertIn(("swift:LibA:Outer.Inner", "swift:LibA:Tagging"), inh_pairs)

            # Visibility: fileprivate -> private
            vis_by_key = {f.symbol_key: f.value for f in data.facts if f.kind == "visibility"}
            self.assertEqual(vis_by_key["swift:LibA:Outer.onlyInFile"], "private")

            # Cross-module non-@testable import resolves public Outer.makeInner & Outer.Inner.tag (via optional chaining & return type inference),
            # but does NOT leak LibA's internalOnly or privateOnly!
            call_pairs = {(r.src_key, r.dst_key) for r in data.relationships if r.kind == "calls"}
            self.assertIn(("swift:LibB:useLibA", "swift:LibA:Outer.makeInner"), call_pairs)
            self.assertIn(("swift:LibB:useLibA", "swift:LibA:Outer.Inner.tag"), call_pairs)
            self.assertNotIn(("swift:LibB:useLibA", "swift:LibA:internalOnly"), call_pairs)
            self.assertNotIn(("swift:LibB:useLibA", "swift:LibA:privateOnly"), call_pairs)


if __name__ == "__main__":
    unittest.main()
