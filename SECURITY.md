# Security Policy

## Defense-in-Depth Architecture
- **Hard Execution Lock:** `LIVE_EXECUTION_ENABLED=false` is enforced by `extensions/sebi_compliance_guard.py`, `extensions/broker_adapter.py`, and `CHECK (mode = 'SHADOW')` in PostgreSQL `execution_audit_log`.
- **Strictly Read-Only `kite-cli` Wrapper:** `extensions/kite_reader.py` enforces an explicit allowlist of read-only subcommands and raises `PermissionError` on `--confirm`, `orders`, `gtt`, `alerts`, `request`, `auth`, `place`, `modify`, `cancel`, `delete`, or `convert`.
- **Prompt-Injection Isolation:** External articles returned by `get_fresh_catalysts(...)` are HTML-escaped and wrapped inside `<untrusted_news>...</untrusted_news>` delimiters with embedded closing tags neutralized.
- **Read-Only Observability:** `extensions/dashboard.py` binds to `127.0.0.1` only and runs `SET default_transaction_read_only = on` on every snapshot connection.
- **Tamper-Evident Audit Chain:** Every order validation event in `execution_audit_log` is SHA-256 hash-chained from genesis (`"0" * 64`) and verified by `verify_audit_chain()`.
- **Secret Hygiene:** `.env`, raw broker tokens, DB dumps, logs, and personal reports are excluded via `.gitignore`.

## Reporting a Vulnerability
Do **not** open a public GitHub issue for security vulnerabilities. Report privately via GitHub Security Advisories or contact the repository maintainer directly with reproduction steps.
