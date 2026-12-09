"""Unit tests for the pure-stdlib structured config backend (`lantern/backends/config_backend.py`)."""

from __future__ import annotations

import os
import tempfile
import unittest

from lantern.backends import config_backend
from lantern.config import Config
from lantern.index import connect, load
from lantern.model import RelRec


def _write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def _occ_slice(lines: list[str], occ) -> str:
    assert occ.start_line == occ.end_line
    return lines[occ.start_line - 1][occ.start_col - 1 : occ.end_col - 1]


class TomlConfigBackendTests(unittest.TestCase):
    def test_toml_tables_aot_comments_redaction_and_positions(self):
        with tempfile.TemporaryDirectory() as td:
            toml_text = (
                "# Top-level service metadata\n"
                "[package]\n"
                "# Human-readable app name\n"
                'name = "my-app"\n'
                'authors = ["Alice <alice@example.com>"]\n'
                "ports = [\n"
                "    80, # HTTP\n"
                "    443, # HTTPS\n"
                "]\n"
                'description = """\n'
                "Line one with [not_a_table]\n"
                'key = "not_a_key"\n'
                '"""\n'
                "raw_note = '''literal 'text''''\n"
                '"quoted.key" = "ok"\n\n'
                "# Secret credentials section\n"
                "[auth]\n"
                'api_key = "sk-live-12345"\n'
                'db_password = "super-secret-password"\n'
                'access_token = "tok-999"\n'
                'private_key = "-----BEGIN KEY-----"\n'
                'oauth_credential = "cred-abc"\n\n'
                "# First binary target\n"
                "[[bin]]\n"
                'name = "cli"\n'
                'path = "src/cli.rs"\n\n'
                "# Second binary target\n"
                "[[bin]]\n"
                'name = "server"\n'
                'path = "src/server.rs"\n'
            )
            _write(os.path.join(td, "app.toml"), toml_text)
            _write(os.path.join(td, "src", "cli.rs"), "fn main() {}\n")
            _write(os.path.join(td, "src", "server.rs"), "fn main() {}\n")

            data = config_backend.run(td, None, ["app.toml"], log=None)
            self.assertEqual(data.indexer, "config-stdlib")
            self.assertEqual(data.warnings, [])
            self.assertIn("app.toml", data.paths)

            # Tables and variables
            pkg = data.symbols["toml:app.toml:package"]
            self.assertEqual(pkg.kind, "namespace")
            self.assertEqual(pkg.documentation, "Top-level service metadata")

            pkg_name = data.symbols["toml:app.toml:package.name"]
            self.assertEqual(pkg_name.kind, "variable")
            self.assertEqual(pkg_name.parent_key, pkg.key)
            self.assertEqual(pkg_name.documentation, "Human-readable app name")
            self.assertEqual(pkg_name.signature, 'name = "my-app"')

            # Multiline string contents must NOT leak as fake tables/keys
            self.assertNotIn("toml:app.toml:not_a_table", data.symbols)
            self.assertNotIn("toml:app.toml:package.key", data.symbols)

            # Quoted key and array preview
            self.assertIn("toml:app.toml:package.quoted.key", data.symbols)
            ports = data.symbols["toml:app.toml:package.ports"]
            self.assertEqual(ports.signature, "ports = [80, 443]")

            # Authors must NOT be redacted, secrets MUST be redacted
            authors = data.symbols["toml:app.toml:package.authors"]
            self.assertIn("Alice", authors.signature)
            self.assertNotIn("<redacted>", authors.signature)

            for sk in ("api_key", "db_password", "access_token", "private_key", "oauth_credential"):
                sym = data.symbols[f"toml:app.toml:auth.{sk}"]
                self.assertEqual(sym.signature, f'{sk} = "<redacted>"')
                self.assertNotIn("sk-live", sym.signature)
                self.assertNotIn("super-secret", sym.signature)

            # Array-of-tables [[bin]] collision handling with @<line>
            bin1 = data.symbols["toml:app.toml:bin"]
            self.assertEqual(bin1.kind, "namespace")
            self.assertEqual(bin1.signature, "[[bin]]")
            bin_keys = [k for k in data.symbols if k.startswith("toml:app.toml:bin") and data.symbols[k].kind == "namespace"]
            self.assertEqual(len(bin_keys), 2)
            bin2_key = [k for k in bin_keys if k != "toml:app.toml:bin"][0]
            self.assertRegex(bin2_key, r"^toml:app\.toml:bin@\d+$")

            bin2_children = [s for s in data.symbols.values() if s.parent_key == bin2_key]
            self.assertEqual({s.name for s in bin2_children}, {"name", "path"})

            # Cross-file includes from [[bin]] paths
            inc_dsts = {r.dst_path for r in data.relationships if r.kind == "includes" and r.src_path == "app.toml"}
            self.assertEqual(inc_dsts, {"src/cli.rs", "src/server.rs"})

            # Verify every definition OccRec is single-line and slices exact key/table text
            lines = toml_text.split("\n")
            def_occs = {o.key: o for o in data.occurrences if o.role == "definition"}
            self.assertEqual(_occ_slice(lines, def_occs["toml:app.toml:package"]), "package")
            self.assertEqual(_occ_slice(lines, def_occs["toml:app.toml:package.name"]), "name")
            self.assertEqual(_occ_slice(lines, def_occs["toml:app.toml:package.quoted.key"]), "quoted.key")
            self.assertEqual(_occ_slice(lines, def_occs["toml:app.toml:bin"]), "bin")

    def test_cargo_workspace_path_refs_and_external_deps(self):
        with tempfile.TemporaryDirectory() as td:
            _write(
                os.path.join(td, "Cargo.toml"),
                (
                    "[workspace]\n"
                    'members = ["crates/core", "crates/app"]\n'
                ),
            )
            _write(
                os.path.join(td, "crates", "core", "Cargo.toml"),
                (
                    "[package]\n"
                    'name = "core"\n'
                    'version = "0.1.0"\n'
                ),
            )
            _write(
                os.path.join(td, "crates", "app", "Cargo.toml"),
                (
                    "[package]\n"
                    'name = "app"\n'
                    'build = "build.rs"\n\n'
                    "[dependencies]\n"
                    'serde = { version = "1.0", features = ["derive"] }\n'
                    'core = { path = "../core" }\n'
                    'tokio = "1.37"\n\n'
                    "[dependencies.tracing]\n"
                    'version = "0.1"\n\n'
                    "[dependencies.local_sub]\n"
                    'path = "../core"\n\n'
                    "[dev-dependencies]\n"
                    'insta = "1.38"\n\n'
                    "[build-dependencies]\n"
                    'cc = "1.0"\n'
                ),
            )
            _write(os.path.join(td, "crates", "app", "build.rs"), "fn main() {}\n")

            files = ["Cargo.toml", "crates/core/Cargo.toml", "crates/app/Cargo.toml"]
            data = config_backend.run(td, None, files, log=None)
            self.assertEqual(data.warnings, [])

            inc = {(r.src_path, r.dst_path) for r in data.relationships if r.kind == "includes"}
            self.assertIn(("Cargo.toml", "crates/core/Cargo.toml"), inc)
            self.assertIn(("Cargo.toml", "crates/app/Cargo.toml"), inc)
            self.assertIn(("crates/app/Cargo.toml", "crates/core/Cargo.toml"), inc)
            self.assertIn(("crates/app/Cargo.toml", "crates/app/build.rs"), inc)

            ext_deps = {f.value for f in data.facts if f.kind == "external_use" and f.path == "crates/app/Cargo.toml"}
            self.assertEqual(ext_deps, {"serde", "tokio", "tracing", "insta", "cc"})
            self.assertNotIn("core", ext_deps)
            self.assertNotIn("local_sub", ext_deps)
            for f in data.facts:
                self.assertEqual(f.source, "config-stdlib")

    def test_pyproject_external_deps_and_invalid_toml_warning(self):
        with tempfile.TemporaryDirectory() as td:
            _write(
                os.path.join(td, "pyproject.toml"),
                (
                    "[project]\n"
                    'name = "demo"\n'
                    "dependencies = [\n"
                    '  "requests>=2.31",\n'
                    '  "pydantic[email]~=2.7",\n'
                    '  "click ; python_version >= \'3.11\'",\n'
                    "]\n\n"
                    "[project.optional-dependencies]\n"
                    'dev = ["pytest>=8.0", "ruff"]\n'
                ),
            )
            _write(
                os.path.join(td, "broken.toml"),
                (
                    "[section]\n"
                    'good = "value"\n'
                    "bad = [1, 2\n"
                ),
            )

            data = config_backend.run(td, None, ["pyproject.toml", "broken.toml"], log=None)
            deps = {f.value for f in data.facts if f.kind == "external_use" and f.path == "pyproject.toml"}
            self.assertEqual(deps, {"requests", "pydantic", "click", "pytest", "ruff"})

            # Broken TOML warns non-fatally and still parses valid symbols
            self.assertTrue(any("broken.toml" in w and "invalid TOML" in w for w in data.warnings))
            self.assertIn("toml:broken.toml:section.good", data.symbols)


class JsonConfigBackendTests(unittest.TestCase):
    def test_jsonc_tsconfig_comments_depth_cap_and_extends_ref(self):
        with tempfile.TemporaryDirectory() as td:
            tsconfig = (
                "{\n"
                "  // Inherit base compiler settings\n"
                '  "extends": "./base.json",\n'
                "  /* Compiler configuration block\n"
                "   * used by tsc\n"
                "   */\n"
                '  "compilerOptions": {\n'
                '    "strict": true,\n'
                '    "paths": {\n'
                '      "@core/*": ["src/core/*"],\n'
                '      "deepObj": {\n'
                '        "level4": "excluded-from-symbols"\n'
                "      }\n"
                "    },\n"
                "  },\n"
                "}\n"
            )
            _write(os.path.join(td, "tsconfig.json"), tsconfig)
            _write(os.path.join(td, "base.json"), '{"compilerOptions": {"target": "ES2022"}}\n')

            data = config_backend.run(td, None, ["tsconfig.json", "base.json"], log=None)
            self.assertEqual(data.warnings, [])

            ext_sym = data.symbols["json:tsconfig.json:extends"]
            self.assertEqual(ext_sym.kind, "variable")
            self.assertEqual(ext_sym.documentation, "Inherit base compiler settings")
            self.assertEqual(ext_sym.signature, 'extends = "./base.json"')

            co_sym = data.symbols["json:tsconfig.json:compilerOptions"]
            self.assertEqual(co_sym.kind, "namespace")
            self.assertIn("Compiler configuration block", co_sym.documentation)

            strict_sym = data.symbols["json:tsconfig.json:compilerOptions.strict"]
            self.assertEqual(strict_sym.parent_key, co_sym.key)
            self.assertEqual(strict_sym.signature, "strict = true")

            # Depth 3 included, depth 4 excluded
            self.assertIn("json:tsconfig.json:compilerOptions.paths.@core/*", data.symbols)
            self.assertIn("json:tsconfig.json:compilerOptions.paths.deepObj", data.symbols)
            self.assertNotIn("json:tsconfig.json:compilerOptions.paths.deepObj.level4", data.symbols)

            # Cross-file includes from tsconfig extends
            self.assertIn(
                RelRec("includes", src_path="tsconfig.json", dst_path="base.json", site_path="tsconfig.json", site_line=3),
                data.relationships,
            )

            # Exact 1-based line/col verification
            lines = tsconfig.split("\n")
            def_occs = {o.key: o for o in data.occurrences if o.role == "definition"}
            self.assertEqual(_occ_slice(lines, def_occs["json:tsconfig.json:extends"]), "extends")
            self.assertEqual(_occ_slice(lines, def_occs["json:tsconfig.json:compilerOptions"]), "compilerOptions")
            self.assertEqual(_occ_slice(lines, def_occs["json:tsconfig.json:compilerOptions.strict"]), "strict")

    def test_package_json_main_ref_scripts_and_external_deps(self):
        with tempfile.TemporaryDirectory() as td:
            _write(
                os.path.join(td, "package.json"),
                (
                    "{\n"
                    '  "name": "web-app",\n'
                    '  "author": "Bob",\n'
                    '  "main": "src/index.ts",\n'
                    '  "scripts": {\n'
                    '    "build": "node scripts/build.js --prod"\n'
                    "  },\n"
                    '  "dependencies": {\n'
                    '    "react": "^18.2.0",\n'
                    '    "local-pkg": "file:./packages/local"\n'
                    "  },\n"
                    '  "devDependencies": {\n'
                    '    "typescript": "^5.4.0"\n'
                    "  },\n"
                    '  "peerDependencies": {\n'
                    '    "react-dom": "^18.2.0"\n'
                    "  }\n"
                    "}\n"
                ),
            )
            _write(os.path.join(td, "src", "index.ts"), "export const x = 1;\n")
            _write(os.path.join(td, "scripts", "build.js"), "console.log('build');\n")
            _write(os.path.join(td, "packages", "local", "package.json"), '{"name": "local-pkg"}\n')

            data = config_backend.run(td, None, ["package.json", "packages/local/package.json"], log=None)
            self.assertEqual(data.warnings, [])

            inc = {(r.src_path, r.dst_path) for r in data.relationships if r.kind == "includes"}
            self.assertIn(("package.json", "src/index.ts"), inc)
            self.assertIn(("package.json", "scripts/build.js"), inc)
            self.assertIn(("package.json", "packages/local/package.json"), inc)

            ext_deps = {f.value for f in data.facts if f.kind == "external_use" and f.path == "package.json"}
            self.assertEqual(ext_deps, {"react", "typescript", "react-dom"})
            self.assertNotIn("local-pkg", ext_deps)

            # author is not redacted
            self.assertEqual(data.symbols["json:package.json:author"].signature, 'author = "Bob"')

    def test_minified_large_and_symbol_cap_guards(self):
        with tempfile.TemporaryDirectory() as td:
            # Minified JSON (> 2500 chars on one line)
            minified = "{" + ",".join(f'"k{i}":"val{i}"' for i in range(400)) + "}\n"
            self.assertGreater(len(minified), config_backend.MAX_LINE_LEN)
            _write(os.path.join(td, "minified.json"), minified)

            # Large JSON (> 512 KB)
            large_lines = ["{"] + [f'  "key_{i}": "{"x" * 200}",' for i in range(2800)] + ['  "last": "ok"', "}"]
            large_text = "\n".join(large_lines) + "\n"
            self.assertGreater(len(large_text.encode("utf-8")), config_backend.MAX_FILE_BYTES)
            _write(os.path.join(td, "large.json"), large_text)

            # Medium JSON with 250 top-level keys (under size & line limits, tests 200 symbol cap)
            many_lines = ["{"] + [f'  "k{i}": {i},' for i in range(249)] + ['  "k249": 249', "}"]
            _write(os.path.join(td, "many.json"), "\n".join(many_lines) + "\n")

            data = config_backend.run(td, None, ["minified.json", "large.json", "many.json"], log=None)

            # All three files recorded in data.paths
            self.assertEqual(data.paths, {"minified.json", "large.json", "many.json"})

            # Minified & large skipped with concise warnings and zero noisy symbols
            self.assertEqual([s for s in data.symbols.values() if s.path == "minified.json"], [])
            self.assertEqual([s for s in data.symbols.values() if s.path == "large.json"], [])
            self.assertTrue(any("minified.json" in w and "minified" in w for w in data.warnings))
            self.assertTrue(any("large.json" in w and "size" in w for w in data.warnings))

            # Symbol cap at 200
            many_syms = [s for s in data.symbols.values() if s.path == "many.json"]
            self.assertEqual(len(many_syms), config_backend.MAX_SYMBOLS_PER_FILE)

    def test_jsonc_file_redaction_extensionless_extends_and_invalid_json(self):
        with tempfile.TemporaryDirectory() as td:
            _write(
                os.path.join(td, "settings.jsonc"),
                (
                    "{\n"
                    "  // API credentials\n"
                    '  "apiKey": "secret-key-999",\n'
                    '  "nested": {\n'
                    '    "passwd": "p@ss",\n'
                    '    "author_name": "Carol",\n'
                    "  },\n"
                    "}\n"
                ),
            )
            _write(os.path.join(td, "tsconfig.json"), '{"extends": "./base"}\n')
            _write(os.path.join(td, "base.json"), '{"compilerOptions": {"target": "ES2022"}}\n')
            _write(os.path.join(td, "broken.json"), '{"a": [1, 2}\n')

            data = config_backend.run(td, None, ["settings.jsonc", "tsconfig.json", "base.json", "broken.json"], log=None)

            self.assertEqual(data.symbols["json:settings.jsonc:apiKey"].signature, 'apiKey = "<redacted>"')
            self.assertEqual(data.symbols["json:settings.jsonc:apiKey"].documentation, "API credentials")
            self.assertEqual(data.symbols["json:settings.jsonc:nested.passwd"].signature, 'passwd = "<redacted>"')
            self.assertEqual(data.symbols["json:settings.jsonc:nested.author_name"].signature, 'author_name = "Carol"')

            inc = {(r.src_path, r.dst_path) for r in data.relationships if r.kind == "includes"}
            self.assertIn(("tsconfig.json", "base.json"), inc)
            self.assertTrue(any("broken.json" in w and "invalid JSON" in w for w in data.warnings))


class YamlConfigBackendTests(unittest.TestCase):
    def test_yaml_nested_multidoc_block_scalars_anchors_aliases_and_refs(self):
        with tempfile.TemporaryDirectory() as td:
            yaml_text = (
                "# Shared service defaults\n"
                "defaults: &default_service\n"
                "  restart: always\n"
                "  port: &app_port 8080\n\n"
                "# Application services\n"
                "services:\n"
                "  # Primary API server\n"
                "  api:\n"
                "    <<: *default_service\n"
                "    listen_port: *app_port\n"
                "    secret_token: super-secret-xyz\n"
                "    volumes:\n"
                "      - ./config/prod.yaml:/etc/app/prod.yaml:ro\n"
                "    command: |\n"
                "      echo starting\n"
                "      python3 scripts/run.py --config config/prod.yaml\n"
                "      fake_key: not_a_yaml_symbol\n\n"
                "steps:\n"
                "  - name: lint\n"
                "    script: scripts/run.py\n"
                "  - id: deploy\n"
                "    script: config/prod.yaml\n"
                "---\n"
                "# Second YAML document\n"
                "services:\n"
                "  worker:\n"
                "    image: python:3.12\n"
                "    bad_traversal: ../../../../etc/passwd\n"
                "    self_ref: ./deploy.yml\n"
            )
            _write(os.path.join(td, "deploy.yml"), yaml_text)
            _write(os.path.join(td, "scripts", "run.py"), "print('ok')\n")
            _write(os.path.join(td, "config", "prod.yaml"), "env: prod\n")

            data = config_backend.run(td, None, ["deploy.yml", "config/prod.yaml"], log=None)
            self.assertEqual(data.warnings, [])

            # Nested mappings & docs
            defaults = data.symbols["yaml:deploy.yml:defaults"]
            self.assertEqual(defaults.kind, "namespace")
            self.assertEqual(defaults.documentation, "Shared service defaults")

            services = data.symbols["yaml:deploy.yml:services"]
            self.assertEqual(services.kind, "namespace")
            self.assertEqual(services.documentation, "Application services")

            api = data.symbols["yaml:deploy.yml:services.api"]
            self.assertEqual(api.kind, "namespace")
            self.assertEqual(api.parent_key, services.key)
            self.assertEqual(api.documentation, "Primary API server")

            # Secret redaction in YAML
            sec = data.symbols["yaml:deploy.yml:services.api.secret_token"]
            self.assertEqual(sec.signature, 'secret_token = "<redacted>"')
            self.assertNotIn("super-secret-xyz", sec.signature)

            # Block scalar body must NOT be parsed as YAML symbols
            self.assertNotIn("yaml:deploy.yml:services.api.fake_key", data.symbols)
            self.assertIn("yaml:deploy.yml:services.api.command", data.symbols)

            # List items (`- name: lint` / `- id: deploy`)
            lint = data.symbols["yaml:deploy.yml:steps.lint"]
            self.assertEqual(lint.kind, "namespace")
            self.assertEqual(lint.parent_key, "yaml:deploy.yml:steps")
            self.assertIn("yaml:deploy.yml:steps.lint.script", data.symbols)

            deploy = data.symbols["yaml:deploy.yml:steps.deploy"]
            self.assertEqual(deploy.kind, "namespace")
            self.assertIn("yaml:deploy.yml:steps.deploy.script", data.symbols)

            # Multi-document `---` collision creates unique `@<line>` key for second `services`
            services_keys = [
                k for k in data.symbols
                if k.startswith("yaml:deploy.yml:services") and data.symbols[k].name == "services"
            ]
            self.assertEqual(len(services_keys), 2)
            doc2_services_key = [k for k in services_keys if k != "yaml:deploy.yml:services"][0]
            self.assertRegex(doc2_services_key, r"^yaml:deploy\.yml:services@\d+$")

            # YAML anchors & aliases -> `uses` RelRec + reference OccRec
            uses_edges = {(r.src_key, r.dst_key) for r in data.relationships if r.kind == "uses"}
            self.assertIn(("yaml:deploy.yml:services.api", "yaml:deploy.yml:defaults"), uses_edges)
            self.assertIn(("yaml:deploy.yml:services.api.listen_port", "yaml:deploy.yml:defaults.port"), uses_edges)

            lines = yaml_text.split("\n")
            ref_occs = [o for o in data.occurrences if o.role == "reference" and o.path == "deploy.yml"]
            ref_by_key = {o.key: o for o in ref_occs}
            self.assertIn("yaml:deploy.yml:defaults", ref_by_key)
            self.assertEqual(_occ_slice(lines, ref_by_key["yaml:deploy.yml:defaults"]), "*default_service")
            self.assertIn("yaml:deploy.yml:defaults.port", ref_by_key)
            self.assertEqual(_occ_slice(lines, ref_by_key["yaml:deploy.yml:defaults.port"]), "*app_port")

            # Cross-file includes (scripts/run.py and config/prod.yaml), no traversal, no self-ref
            inc_dsts = {r.dst_path for r in data.relationships if r.kind == "includes" and r.src_path == "deploy.yml"}
            self.assertEqual(inc_dsts, {"scripts/run.py", "config/prod.yaml"})
            self.assertNotIn("deploy.yml", inc_dsts)

    def test_yaml_edge_cases_flow_merge_depth_cap_quotes_and_symlink_safety(self):
        with tempfile.TemporaryDirectory() as outer:
            repo = os.path.join(outer, "repo")
            os.makedirs(repo)
            outside_file = os.path.join(outer, "outside.txt")
            _write(outside_file, "secret outside repo\n")
            os.symlink(outside_file, os.path.join(repo, "escape_link.txt"))

            _write(os.path.join(repo, "scripts", "deep.py"), "print(1)\n")
            _write(
                os.path.join(repo, "edge.yaml"),
                (
                    "a: &anc_a\n"
                    '  pattern: "*.py # not a comment"\n'
                    "b: &anc_b\n"
                    "  ports:\n"
                    "  - 80\n"
                    "  - 443\n"
                    "merged:\n"
                    "  <<: [*anc_a, *anc_b]\n"
                    "  escape: escape_link.txt\n"
                    "  lvl2:\n"
                    "    lvl3:\n"
                    "      lvl4: scripts/deep.py\n"
                    "---\n"
                    "doc2:\n"
                    "  orphan_alias: *anc_a\n"
                ),
            )

            data = config_backend.run(repo, None, ["edge.yaml"], log=None)
            self.assertEqual(data.warnings, [])

            # Quoted `#` and `*` preserved without false alias or comment truncation
            self.assertEqual(
                data.symbols["yaml:edge.yaml:a.pattern"].signature,
                'pattern = "*.py # not a comment"',
            )
            # Zero-indented scalar list preview
            self.assertEqual(data.symbols["yaml:edge.yaml:b.ports"].signature, "ports = [80, 443]")

            # Flow merge `<<: [*anc_a, *anc_b]` emits both uses edges
            uses_edges = {(r.src_key, r.dst_key) for r in data.relationships if r.kind == "uses"}
            self.assertIn(("yaml:edge.yaml:merged", "yaml:edge.yaml:a"), uses_edges)
            self.assertIn(("yaml:edge.yaml:merged", "yaml:edge.yaml:b"), uses_edges)
            # Doc 2 must NOT resolve doc 1's anchor `&anc_a`
            self.assertNotIn(("yaml:edge.yaml:doc2.orphan_alias", "yaml:edge.yaml:a"), uses_edges)

            # Depth 4 not emitted as symbol, but cross-file ref inside depth 4 IS still emitted
            self.assertIn("yaml:edge.yaml:merged.lvl2.lvl3", data.symbols)
            self.assertNotIn("yaml:edge.yaml:merged.lvl2.lvl3.lvl4", data.symbols)
            inc_dsts = {r.dst_path for r in data.relationships if r.kind == "includes"}
            self.assertEqual(inc_dsts, {"scripts/deep.py"})
            # Symlink pointing outside repo must NOT be included
            self.assertNotIn("escape_link.txt", inc_dsts)


class SqliteLoadIntegrationTests(unittest.TestCase):
    def test_index_data_loads_cleanly_into_sqlite(self):
        with tempfile.TemporaryDirectory() as td:
            _write(os.path.join(td, "Cargo.toml"), '[package]\nname = "demo"\n[dependencies]\nserde = "1.0"\n')
            _write(os.path.join(td, "tsconfig.json"), '{\n  // base\n  "extends": "./base.json"\n}\n')
            _write(os.path.join(td, "base.json"), '{"compilerOptions": {"strict": true}}\n')
            _write(
                os.path.join(td, "ci.yml"),
                "base: &b\n  env: prod\njob:\n  <<: *b\n  cfg: base.json\n",
            )
            files = ["Cargo.toml", "tsconfig.json", "base.json", "ci.yml"]
            data = config_backend.run(td, None, files, log=None)

            db_path = os.path.join(td, "lantern.sqlite")
            db = connect(db_path)
            cfg = Config(name="demo")
            with db:
                pid = db.execute("INSERT INTO projects (name, root, config) VALUES (?,?,?)", ("demo", td, "{}")).lastrowid
                cid = db.execute(
                    "INSERT INTO commits (project_id, hash, dirty, branch, indexed_at, indexer) VALUES (?,?,?,?,?,?)",
                    (pid, "", 0, None, "2026-01-01T00:00:00+00:00", data.indexer),
                ).lastrowid
                counts = load(db, cid, td, cfg, None, files, None, data)
            db.close()

            self.assertEqual(counts["files"], 4)
            self.assertGreater(counts["symbols"], 5)
            self.assertGreater(counts["occurrences"], 5)
            self.assertGreaterEqual(counts["relationships"], 3)  # 2 includes + 1 uses
            self.assertEqual(counts["facts"], 1)  # serde


if __name__ == "__main__":
    unittest.main()
