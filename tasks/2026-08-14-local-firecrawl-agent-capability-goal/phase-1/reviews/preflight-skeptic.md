# AGENTIC-2277 Preflight Skeptic Review

**Review date:** 2026-08-14
**Role:** independent skeptic. I attempted to refute every candidate in
`preflight-contract-finder.md` and `preflight-test-finder.md` against the live
Linear issue, the active goal, Phase 1 safety contract, and the uncommitted
implementation in `/private/tmp/firecrawl-agent-capability-preflight`.

## Evidence checked

- Live AGENTIC-2277 requires local static reads plus API GET checks only,
  body-free fixture evidence for pilot eligibility, and fail-closed invalid
  evidence; the active goal separately stops on an active/unknown queue state
  or an unauthorized fixture.
- The Phase 1 safety review requires an active/unknown state to block a
  pilot and explicitly calls for the evidence digest to change with input.
- Focused tests pass (`8` tests), as do `py_compile` and `git diff --check`.
  Those baseline checks do not cover the behavioral gaps below.
- In an isolated process with only `http_proxy=http://127.0.0.1:9`, the
  production opener contained `ProxyHandler` and
  `proxy_bypass("localhost:3002")` returned `False`. A no-network direct
  call parsed both `2026-08-14 11:59:30Z` and the canonical `T` form.

## Verdicts

### PSC-01 — P1 — Proxy-mediated loopback checks

**Verdict: CONFIRMED.** `build_opener(NoRedirectHandler())` at
`local_agent_preflight.py:56` lets urllib add its default `ProxyHandler`.
The isolated environment reproduction above proves that, absent `NO_PROXY`,
`localhost:3002` is eligible for the configured proxy. Redirect refusal does
not prevent the initial loopback request from being proxied, so the command
does not uphold the local-only contract.

**Narrow remediation:** construct the opener with an explicit empty
`ProxyHandler({})` before `NoRedirectHandler`, and add a regression test that
sets a proxy environment and asserts the preflight's opener has no configured
proxy route.

### PSC-02 — P1 — An active crawl still yields `async_jobs: ready`

**Verdict: CONFIRMED.** `active_ready` at lines 353-355 requires only the
presence of `active_crawl_count`; the ready branch at 375-378 never requires
that count to be zero. The current happy-path test deliberately supplies one
active crawl (test lines 103-107), asserts `async_jobs == "ready"` (123), and
records the count as one (146). This conflicts with the goal and Phase 1
safety matrix, both of which stop pilots for active/unknown queue state.

**Narrow remediation:** require a successful active-crawl observation with
`active_crawl_count == 0` before `async_jobs` can be ready; use a distinct
non-ready reason for an active crawl and add a `--require async_jobs` negative
fixture.

### PSC-03 — P1 — Space-separated ISO timestamp accepted as fresh

**Verdict: CONFIRMED.** `parse_timestamp` (83-90) only requires a trailing
`Z`, then delegates to permissive `datetime.fromisoformat`. It accepts the
space-separated sample above, although it is not RFC3339 date-time syntax.
The live issue says invalid evidence time is `unknown`, and the existing
negative fixture covers only a compact unparseable string (test lines 148-160).

**Narrow remediation:** enforce RFC3339 UTC lexical syntax (including `T`,
with optional fractional seconds) before semantic parsing, and add the
space-separated sample as an `unknown` regression fixture. Preserve the
current canonical `Z` emission.

### PSC-04 — P2 — Digest omits redacted environment-derived evidence

**Verdict: CONFIRMED.** `read_redacted_environment` at lines 169-196 controls
the AI/OCR capability states at 397-413, but the final digest hashes only
static source bytes plus smoke digest (the static source list ends at line
165; digest assembly follows the document construction). Thus identical
digest values can describe different `ai_formats`/`pdf_ocr` evidence states.
This is not a secret-exposure requirement: the Phase 1 contract calls for the
digest to change with input, while the output already limits environment
evidence to non-secret configuration state.

**Narrow remediation:** include a canonical JSON projection of
`EnvEvidence.state`, `model_configured`, and `pdf_ocr_configured` in the
digest inputs, never the `.env` bytes or values; test that toggling each
redacted flag changes the digest without leaking a sentinel secret.

### PSC-05 — P1 — Arbitrary hand-authored smoke JSON can authorize async work

**Verdict: CONFIRMED.** `select_smoke_evidence` accepts any ordinary mapping
with a parseable `observed_at` and passed result names (211-242); it checks no
artifact type, schema version, producer contract, complete body-free summary,
or failure status. The helper in the test suite writes precisely such a
hand-authored two-field JSON document (95-101), which then drives the ready
branch (377-378). The actual smoke producer emits the incompatible legacy
`timestamp` envelope and raw responses, so no recognized production producer
currently supplies the claimed trusted evidence. This violates the goal's
stop condition for an unauthorized fixture.

**Narrow remediation:** do not permit a supplied arbitrary smoke file to set
`async_jobs` ready. Keep it non-ready until a separately specified, versioned,
body-free producer artifact and its required result set are available; then
validate that envelope completely and add negatives for arbitrary, incomplete,
failed, and legacy artifacts.

### PSC-06 — P2 — Substring root identity accepts another local service

**Verdict: CONFIRMED.** A successful root response is considered Firecrawl if
its `message` merely contains `"Firecrawl"` (275-278). The checked API root
returns the exact `"Firecrawl API"` message in
`apps/api/src/index.ts:127-131`; the tests exercise only positive identity
strings (105 and 167). Therefore an unrelated port-3002 JSON service that
mentions Firecrawl would set `base_http` ready and satisfy `--require`.

**Narrow remediation:** require the exact known root message `"Firecrawl API"`
(without exposing it from the response) and add a misleading-substring
negative fixture that leaves `base_http` non-ready.

### PSC-07 — P3 — No-mutation/no-resolution safety property lacks a regression test

**Verdict: CONFIRMED.** Current source inspection finds no process or write
call, but the test at lines 205-224 only mocks `open_get` and asserts that the
already-imported module lacks a `subprocess` attribute. It neither snapshots
the fixture `.env` nor rejects writes, Docker/process invocation, registry
resolution, or alternate network entry points. A future mutation can therefore
be added without invalidating the stated test property.

**Narrow remediation:** during both offline and normal mocked runs, snapshot
the test `.env` and patch file mutation/process/package-resolution entry
points to fail on invocation; retain the existing GET request assertion and
add a specific no-mutation/no-resolution assertion rather than relying on an
absence-of-import check.

## Disposition

All seven finder candidates survived the attempted refutation. Fix only these
confirmed items before treating AGENTIC-2277 as forward-tested. No source,
runtime, configuration, CRE path, Linear record, or Git state was changed by
this skeptic pass.
