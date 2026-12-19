# AGENTIC-2277 Preflight Implementation Report

## Implemented

Implemented the fork-only, stdlib read-only preflight in isolated worktree
`/private/tmp/firecrawl-agent-capability-preflight` on branch
`feat/agentic-2277-capability-preflight`.

- Added `scripts/firecrawl-ops/local_agent_preflight.py`.
  - Emits a compact schema-versioned, body-free JSON document for exactly
    `base_http`, `async_jobs`, `cli`, `mcp`, `ai_formats`, and `pdf_ocr`.
  - Performs only static reads and bounded loopback `GET /`,
    `GET /v2/team/queue-status`, and `GET /v2/crawl/active` observations.
    Redirects are denied so a local probe cannot leave loopback.
  - Projects only HTTP status classes and safe counts/booleans; it never emits
    response bodies, URLs, headers, environment values, tokens, or errors.
  - Validates RFC3339 smoke timestamps, reports invalid/missing/future evidence
    as `unknown`, reports expired evidence as `stale`, and implements strict
    fail-closed repeated `--require`.
  - Accepts only immutable declared CLI/MCP package specifications and never
    resolves a package, runs Docker, switches a model, or mutates configuration.
- Added `scripts/firecrawl-ops/local_agent_preflight.schema.json` and an
  in-process stdlib validator used before output.
- Added focused deterministic tests in
  `scripts/firecrawl-ops/tests/test_local_agent_preflight.py`.
- Documented the command and safety contract in
  `docs/firecrawl-ops/references/tools-capabilities.md`.

## Verification

- `python3 -m py_compile scripts/firecrawl-ops/local_agent_preflight.py scripts/firecrawl-ops/tests/test_local_agent_preflight.py` — pass.
- `python3 -m unittest scripts/firecrawl-ops/tests/test_local_agent_preflight.py -v` — 8 tests passed.
- `python3 -m pytest scripts/firecrawl-ops/tests/test_local_agent_preflight.py -q` — 8 passed, 13 subtests passed.
- `python3 scripts/firecrawl-ops/local_agent_preflight.py --offline --max-evidence-age-seconds 60` — pass; schema-valid static-only JSON.
- Bounded live read-only probe (2026-08-14 16:13:53Z) observed HTTP 200 Firecrawl root, queue status, and active-crawl status with no active crawl. It did not establish fresh smoke, AI, OCR, CLI, or MCP readiness.
- `git diff --check` — pass.

## Limitations and next gate

Ruff and Python coverage tooling are not installed on this host, so targeted
Ruff and coverage reports could not run. No runtime, configuration, API/SDK,
Linear, CRE collector, or database path changed. The worktree is intentionally
uncommitted and unpushed for primary-agent review.
