# AGENTIC-2277 Preflight Finder Review

## Scope and evidence

Independent read-only finder pass on 2026-08-14 against the live
AGENTIC-2277 definition of done, the preflight worktree
`/private/tmp/firecrawl-agent-capability-preflight` relative to `origin/main`,
and the stated 2277 design contract. I ran the focused unittest suite (8
tests), `py_compile`, an offline JSON rendering, and `git diff --check` in the
implementation worktree. The focused tests pass, but the findings below remain
falsifiable gaps in the implementation and its test proof. No source, runtime,
configuration, CRE, Linear, or branch state was changed by this review.

## Findings

### P1 - Unauthenticated smoke JSON can make `async_jobs` ready

- **Location:** `scripts/firecrawl-ops/local_agent_preflight.py:211-242`,
  `:368-380`; test fixture construction at
  `scripts/firecrawl-ops/tests/test_local_agent_preflight.py:95-100`.
- **Failure scenario:** While the three GET projections are healthy, pass
  `--smoke-file` a newly written JSON file containing only a current
  `observed_at` and `results` entries marking `v2_crawl` and
  `v2_batch_scrape` as `pass`. The implementation returns `async_jobs` as
  `ready`, and `--require async_jobs` succeeds, despite no recognized smoke
  producer having run. An agent can then submit a crawl or batch job on the
  basis of fabricated, incomplete, or incompatible evidence.
- **Primary evidence:** `select_smoke_evidence` accepts any JSON mapping with
  those two fields and does not require an artifact type/schema version,
  producer identity, complete expected result set, or a body-free summary.
  `build_document` treats the two names plus current GET counts as sufficient
  for `ready`. The existing smoke producer instead emits legacy
  `timestamp`/`api_url`/`parse_file`/raw `results` at
  `scripts/firecrawl-ops/local_api_smoke_matrix.py:463-478`, so it correctly
  remains `unknown`; the only currently compatible fixture is an unchecked
  hand-authored one. The focused test itself demonstrates that a minimal
  hand-authored fixture yields `async_jobs == ready` at `:113-126`.
- **Required correction:** Define and validate a minimal versioned,
  body-free smoke-summary envelope before it can contribute readiness (or keep
  `async_jobs` non-ready until the later producer packet emits that envelope).
  Add negative fixtures for an arbitrary JSON object, an incomplete summary,
  a summary containing failed required probes, and an old legacy artifact.

### P2 - Root identity accepts a misleading non-Firecrawl service

- **Location:** `scripts/firecrawl-ops/local_agent_preflight.py:275-278`,
  readiness use at `:353-366`; positive-only test at
  `scripts/firecrawl-ops/tests/test_local_agent_preflight.py:103-146`.
- **Failure scenario:** If another process owns port 3002 and returns HTTP 200
  JSON such as `{"message":"Not Firecrawl, but another service"}`, the probe
  sets `firecrawl_identity: true` because the message merely contains the
  substring `Firecrawl`. `base_http` becomes `ready`, so the documented
  `--require base_http` gate permits an agent to send its next request to the
  wrong local service.
- **Primary evidence:** The source uses
  `"Firecrawl" in str(payload.get("message", ""))`, whereas the checked
  Firecrawl route returns the exact message `"Firecrawl API"` at
  `apps/api/src/index.ts:127-131`. A direct mocked execution of
  `request_get` with the misleading payload produced
  `{'firecrawl_identity': True}`. The focused suite exercises only positive
  `"Firecrawl"` / `"Firecrawl API"` messages and has no negative identity
  fixture.
- **Required correction:** Match the known root contract exactly (or use an
  explicitly versioned, documented identity projection), and add a negative
  response-body fixture proving that a substring-only or unrelated JSON root
  leaves `base_http` non-ready.

### P2 - Tests do not prove the no-mutation/no-package-resolution contract

- **Location:** `scripts/firecrawl-ops/tests/test_local_agent_preflight.py:205-224`.
- **Failure scenario:** A future change could invoke `os.system`, a direct
  registry client, `Path.write_text`, or a wrapper helper during preflight.
  The current test suite would still pass as long as it does not import a
  module named `subprocess`; the assertion only checks
  `hasattr(MODULE, "subprocess")` after running the code.
- **Primary evidence:** The live issue explicitly requires no container
  mutation, package resolution, or secret output. The test patches only
  `open_get` and never patches mutation/process/package entry points or
  verifies the fake `.env` bytes/metadata are unchanged. The current source
  appears read-only, but the existing assertion is not a regression proof of
  that safety property.
- **Required correction:** Add an offline and a normal-mode guard that patches
  process/package/mutation paths used by the module (for example write and
  rename methods plus `os.system`/process execution if introduced) to fail on
  invocation, snapshots the fixture `.env` before and after, and asserts no
  registry/Docker/wrapper call occurred. Keep the existing GET-method and
  body-redaction assertions.

## No finding

The reviewed source confines its explicit HTTP path to the three allowlisted
loopback GET endpoints, disables redirects, bounds each request timeout, emits
only projected fields, and validates unknown `--require` names before document
construction. The passing tests support those claims, subject to the identity
and smoke-evidence gaps above.
