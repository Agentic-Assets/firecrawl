# AGENTIC-2277 Preflight Contract Finder

**Review date:** 2026-08-14  
**Role:** adversarial finder only. These are discrete candidates for an
independent skeptic, not approved fixes.

## Scope and primary evidence

Reviewed the live AGENTIC-2277 definition of done, the active goal, the Phase
1 design and implementation reports, and the uncommitted
`feat/agentic-2277-capability-preflight` diff against `origin/main`. The diff
is limited to the preflight script/schema/tests and capability documentation;
it does not touch CRE, API, database, model-profile, Docker, or `.env` paths.

## Finder candidates

### PCF-01 — P1: A configured HTTP proxy can send the loopback probes off-host

- **Location:**
  `scripts/firecrawl-ops/local_agent_preflight.py:23,49-60,93-105`
- **Failure scenario:** A local agent runs the preflight with `http_proxy` or
  `HTTP_PROXY` configured and without a matching `NO_PROXY` entry. The
  validated `http://localhost:3002` request is handed to urllib's default
  `ProxyHandler`, which proxies it to the external proxy. The command can
  therefore transmit local API-root/queue/active-crawl requests and receive a
  proxy response while claiming that it made only loopback GET checks.
- **Primary evidence:** The production opener is constructed with
  `build_opener(NoRedirectHandler())`, not an explicit empty `ProxyHandler`.
  A no-network Python probe that set only `http_proxy` before import reported
  `ProxyHandler` in `READ_ONLY_OPENER.handlers` and
  `proxy_bypass("localhost:3002") == False`. Redirect rejection does not
  disable proxy routing. The test suite mocks `open_get`
  (`tests/test_local_agent_preflight.py:109-140`), so it cannot detect this
  process-environment behavior.
- **Contract at risk:** AGENTIC-2277 permits only local static reads and API
  GET checks; the design promises an origin allowlist such that the probe
  cannot leave loopback.

### PCF-02 — P1: `async_jobs` becomes ready while another crawl is active

- **Location:**
  `scripts/firecrawl-ops/local_agent_preflight.py:353-355,375-378`; encoded in
  `scripts/firecrawl-ops/tests/test_local_agent_preflight.py:103-123,146`.
- **Failure scenario:** The current host has a valid fresh crawl/batch smoke
  record, queue status has `jobsInQueue: 0`, and `GET /v2/crawl/active` returns
  one active crawl. `active_ready` checks only that `active_crawl_count` is
  present, not that it is zero, so `--require async_jobs` exits successfully.
  A subsequent agent pilot may submit additional work while an existing local
  crawl is active.
- **Primary evidence:** The test fixture deliberately returns one crawl with
  its URL/token and asserts `async_jobs == "ready"`; the preflight safely
  projects the count but never uses that count in the ready condition. The
  Phase 1 safety review's evidence matrix states that an active or unknown
  safety state blocks a pilot, and the live issue says the body-free summary
  and GET observation determine whether the corresponding pilot may proceed.

### PCF-03 — P1: A non-RFC3339 smoke timestamp is treated as fresh evidence

- **Location:**
  `scripts/firecrawl-ops/local_agent_preflight.py:83-90,233-242`; test gap at
  `scripts/firecrawl-ops/tests/test_local_agent_preflight.py:148-160`.
- **Failure scenario:** A smoke artifact uses
  `"observed_at":"2026-08-14 11:59:30Z"` (space separator). That is not an
  RFC3339 date-time, but `datetime.fromisoformat` accepts it. When it is within
  the maximum evidence age, `select_smoke_evidence` returns `fresh`, allowing
  the downstream async readiness path rather than the required fail-closed
  `unknown` state for invalid evidence time.
- **Primary evidence:** A no-network direct call to the changed function with
  that exact artifact returned `fresh`. The implementation only requires a
  trailing `Z` before delegating to Python's broader ISO-8601 parser. The live
  issue requires missing **or invalid** evidence time to be `unknown`, never
  fresh; the supplied negative test checks an unparseable compact timestamp,
  not this accepted non-RFC3339 form.

### PCF-04 — P2: The evidence digest does not bind the model/OCR evidence that changes output state

- **Location:**
  `scripts/firecrawl-ops/local_agent_preflight.py:169-196,351,397-413,420-435`.
- **Failure scenario:** Two runs have identical routes/wrappers and smoke
  artifact, but root `.env` changes from no model/OCR configuration to one
  with configuration. The output changes `ai_formats` or `pdf_ocr` from
  `unavailable` to `degraded`, while `evidence_digest` remains unchanged.
  A receipt consumer cannot tell which redacted configuration evidence the
  claimed capability state came from.
- **Primary evidence:** `read_redacted_environment()` directly controls those
  states, but `evidence_digest` hashes only static source bytes and the smoke
  digest. The document carries neither a source reference nor a canonical,
  redacted presence/configuration projection for that omitted evidence. A
  digest over the redacted booleans/state, rather than secret `.env` bytes,
  would preserve the no-secret boundary while binding the result.
- **Contract at risk:** AGENTIC-2277 requires schema-level `evidence_digest`
  or source and requires model capability to be redacted but distinguishable.

## Explicitly refuted during this finder pass

- The script has no `subprocess` import or Docker/profile mutation path. Its
  three production request call sites use literal paths and `GET`; its output
  projects only allowlisted status/count/boolean fields, so I found no direct
  POST, response-body, header, `.env` value, token, URL, or CRE crossover in
  the changed implementation.
- The current upstream queue-status controller returns the expected top-level
  numeric fields, so a nested-envelope compatibility finding is not supported
  by this branch's primary source.

## Required skeptic checks

1. Reproduce the proxy behavior using a temporary process environment only and
   confirm whether disabling proxies is required by the local-only contract.
2. Build the exact fresh-smoke/active-crawl fixture and verify the desired
   policy is truly zero active crawls, rather than mere observation.
3. Validate RFC3339 grammar against the project's intended schema validator;
   confirm the space-separated value must be rejected.
4. Decide whether the contract's digest/source requirement applies to the
   redacted `.env`-derived state and, if so, require a non-secret binding.
