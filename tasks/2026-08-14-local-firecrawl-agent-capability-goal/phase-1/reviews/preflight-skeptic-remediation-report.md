# AGENTIC-2277 Preflight Skeptic Remediation

## Scope

Applied only the seven confirmed narrow findings from
`preflight-skeptic.md` in the isolated worktree
`/private/tmp/firecrawl-agent-capability-preflight`. No runtime, Docker,
configuration, Linear, API/SDK, or CRE collector path was changed.

## Remediated findings

1. The read-only urllib opener now explicitly uses `ProxyHandler({})` and the
   existing no-redirect handler. A regression test sets ambient proxy variables
   and verifies the empty proxy handler construction and absence of an opener
   proxy route.
2. Root identity now requires the exact safe boolean projection of
   `message == "Firecrawl API"`; a misleading substring cannot satisfy
   `--require base_http`.
3. Smoke evidence accepts only strict RFC3339 UTC lexical timestamps with `T`
   and terminal `Z`. A space-separated timestamp is `unknown`.
4. The evidence digest now incorporates only canonical, redacted
   `EnvEvidence` fields: state, model-configured, and OCR-configured. Tests
   prove each configuration-state change alters the digest without rendering
   sentinel secrets or model values.
5. Fresh caller-supplied smoke is deliberately insufficient for
   `async_jobs: ready`. Until a separately authorized, versioned body-free
   producer contract exists, it is `degraded` with
   `smoke_producer_contract_untrusted`; any active crawl remains non-ready
   with `active_crawls_present`. Stale and unknown evidence distinctions are
   unchanged.
6. The no-mutation/no-resolution test now snapshots `.env`, refuses common
   `Path` mutation methods during normal and offline builds, mocks all local
   HTTP, and uses AST guards against process/package-resolution imports and
   calls.

## Verification

- `python3 -m unittest scripts/firecrawl-ops/tests/test_local_agent_preflight.py -v`:
  13 tests passed.
- `python3 -m pytest scripts/firecrawl-ops/tests/test_local_agent_preflight.py -q`:
  13 passed, 17 subtests passed.
- `python3 -m py_compile scripts/firecrawl-ops/local_agent_preflight.py scripts/firecrawl-ops/tests/test_local_agent_preflight.py`:
  pass.
- `git diff --check`: pass.
- Targeted Ruff could not run because `ruff` is not installed on this host.

Generated Python cache directories were removed from the isolated worktree
after validation. The worktree remains uncommitted and unpushed for parent
integration.
