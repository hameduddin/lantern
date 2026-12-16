# Security Policy

## Security Boundaries

Lantern is designed for local codebase analysis and safe static publishing:

- **No persisted API keys**: LLM API keys are read strictly from process environment variables at invocation time. Configuration files store only environment variable names (`api_key_env`), never secret values.
- **Loopback-only assistant bridge**: `lantern assist` binds to `127.0.0.1` by default, validates `Host` and CORS headers, authenticates requests with a one-time pairing code and bearer token (`X-Lantern-Token` / `Authorization`), and locks out pairing after 5 failed attempts.
- **Read-only MCP server**: `lantern mcp` opens `lantern.sqlite` read-only and never modifies repository files or runs arbitrary shell commands.
- **Secret redaction in config indexing**: `lantern/backends/config_backend.py` and `lantern/build.py` redact secret-looking values (API keys, tokens, passwords, private keys) in indexed `.toml`, `.json`, and `.yaml` files.
- **Local path stripping**: Built viewer outputs omit local absolute checkout root paths by default (`--keep-root` is off unless explicitly passed).

## Reporting a Vulnerability

Please do not open public GitHub issues for security vulnerabilities.

Instead, report security issues privately using GitHub Security Advisories for this repository (`Security -> Advisories -> Report a vulnerability`), or email `ismail@benchmark.ca`.

Please include:
- A clear description of the issue and affected component (for example `lantern assist`, `lantern mcp`, `config_backend`, or viewer rendering)
- Minimal reproduction steps or proof of concept
- Any suggested remediation

You should receive an acknowledgment within 5 business days.
