# AGENTIC-2277 Preflight Design Review

## Scope and evidence

Read-only review on 2026-08-14. I inspected the live AGENTIC-2277 acceptance
contract, the active goal, `local_capability_matrix.py`, its unit tests, the
smoke matrix, the direct helper, local wrappers, routes, and the fork-only ops
guidance. No runtime, configuration, Linear, API/SDK, or CRE path was changed.

## Confirmed gaps

1. There is no machine-readable agent preflight. The current matrix produces a
   human Markdown table (`scripts/firecrawl-ops/local_capability_matrix.py:148-203`)
   from routes, docs, and the latest smoke artifact. It has no versioned schema,
   named capability contract, maximum-evidence-age control, or `--require`.
2. The existing smoke artifact is unsafe as preflight output: it stores each
   raw response (`local_api_smoke_matrix.py:451-478`) and its normal probes send
   POSTs, upload a file, and enqueue/poll jobs (`:254-340`, `:403-413`). It is
   useful historical evidence only, never a preflight action.
3. Current smoke selection is mtime-only (`local_capability_matrix.py:63-79`).
   The checked-in generated matrix cites a legacy timestamp without a timezone
   (`docs/firecrawl-ops/references/local-capability-matrix.md:3-6`), so it must
   be reported as `unknown`, never fresh, under the issue contract.
4. `firecrawl_request.py health --metrics-only` already makes only `GET /` and
   `GET /v2/team/queue-status` (`firecrawl_request.py:565-593`), but its main
   path can apply a model profile and run Docker when that separate option is
   supplied (`:143-161`, `:833-838`). A preflight must not reuse its general
   argument parser or profile machinery.
5. The wrapper defaults remain mutable `@latest`
   (`firecrawl_cli.sh:5-8`, `firecrawl_mcp.sh:4-7`). Package availability or
   version cannot be inferred safely without resolution. This is intentionally
   a declared-spec input for 2277 and an exact-pin/doctor change for 2278.

## Recommended minimal contract

Add a new fork-only stdlib script,
`scripts/firecrawl-ops/local_agent_preflight.py`, with a focused unittest file
`scripts/firecrawl-ops/tests/test_local_agent_preflight.py` and a checked-in
JSON Schema beside the script. Keep `local_capability_matrix.py` as the human
route report. Reuse only its static `extract_routes`, smoke-file discovery, and
smoke-result parsing after extracting those pure functions to a small shared
module (or importing them directly if that remains testable); do not make the
preflight write the matrix.

The JSON document should have `schema_version: "1"`, UTC RFC3339
`observed_at`, positive caller-visible `max_evidence_age_seconds`, and a
SHA-256 `evidence_digest` over the selected source bytes. It must contain these
exact capability keys: `base_http`, `async_jobs`, `cli`, `mcp`, `ai_formats`,
and `pdf_ocr`. Each contains only `state`, `evidence_kind`, `checked_at`,
`route_class`, redacted/projection-only observations, and a short
non-sensitive reason. The closed state set is exactly `ready`, `degraded`,
`unavailable`, `stale`, `unknown`; reject all other values in the validator.

Use a strict semantic rule: a `--require` succeeds only for `ready`; it exits
nonzero for `degraded`, `unknown`, `stale`, `unavailable`, or an unknown name.
This is stricter than the minimum fixture list and avoids allowing a degraded
AI/OCR path by accident. Accept repeated `--require`, validate names before
network use, and emit the same schema-valid body-free document on a capability
failure. Argument misuse may exit 2 with a one-line stderr error.

Static route class and host observation must stay distinct. Permit only
`http://localhost`, `http://127.0.0.1`, or `http://[::1]` API origins (default
`http://localhost:3002`), and only `GET /`, `GET /v2/team/queue-status`, and
`GET /v2/crawl/active`, each with an explicit short timeout. Project results to
HTTP status/success, queue count fields, and active-crawl count only. Never
print a response/error body, URL list, header, token, environment value, path,
or exception text. No `subprocess`, Docker, npx, profile switch, or registry
access is permitted.

Freshness must use a schema-valid RFC3339-with-offset evidence timestamp,
rather than file mtime. A missing, malformed, or materially future timestamp
is `unknown`; a valid age above the emitted maximum is `stale`. Legacy smoke
evidence therefore remains evidence-digest-only and `unknown` until the smoke
producer is updated in a later compatible packet. A host GET observation may
make `base_http` ready; it cannot make async work, AI, or OCR ready by itself.
`async_jobs` requires fresh matching smoke evidence plus current queue/active
GET projections. `ai_formats` and `pdf_ocr` may report a redacted static
configuration indication as `degraded`, but remain non-ready without a
capability-specific approved canary. `cli`/`mcp` are `unknown` absent an exact
declared immutable package spec; a valid supplied spec is evidence only and
must not cause package resolution. Explicitly reject `latest`, ranges, tags,
and package names other than the two supported Firecrawl packages.

## Required focused tests

- Every named-capability fixture validates against the checked-in JSON Schema;
  test required keys, closed enum, deterministic digest, and no extra/raw-body
  fields.
- Test valid fresh evidence, expired evidence, missing/malformed timestamp,
  and future clock skew. The latter three must not become fresh from mtime.
- Test `--require` for each requested name and all non-ready states, including
  the required unknown/stale/unavailable cases and an unknown capability name.
- Mock `urlopen` and assert every request has `GET`, `data is None`, the three
  allowlisted paths only, and a bounded timeout. Patch subprocess/package
  operations to fail if touched.
- Put a fake secret, markdown, URL list, and HTTP error body in mocked payloads;
  assert stdout/stderr and saved JSON contain none of them, retaining only safe
  counts/status classes.
- Test loopback-origin rejection, unavailable optional/model/OCR evidence,
  malformed declared package specs, and that the preflight makes no `.env`
  mutation or package-resolution call.

Run `python3 -m py_compile scripts/firecrawl-ops/local_agent_preflight.py`,
the focused unittest, and Ruff on only changed Python. A separate host-local
test may use mocked evidence plus real GETs, but must not invoke the healthcheck
or smoke matrix because those perform POST work.

## Refuted approaches and safety notes

- Do not extend `firecrawl_healthcheck.sh` or `local_api_smoke_matrix.py` into
  preflight: their intended validation includes mutating work.
- Do not alter `apps/api`, SDKs, wrappers, model/OCR profiles, root `.env`, or
  any `cre_collector/` path for this issue. The preflight is a fork-only ops
  reader, not a new client, daemon, scheduler, database, or telemetry service.
- Do not call the OCR adapter `/settings`; it may expose configuration details.
  A fixed loopback `GET /health` can be projected to booleans only if needed,
  but it still cannot prove Firecrawl-to-adapter wiring or OCR quality.

## Implementation order

First lock schema/negative fixtures and GET-only request capture, then add the
small script, docs/skill reference, and one host-local read-only observation.
Only after 2277's evidence is reviewed should 2278 pin/doctor the CLI and MCP
packages or 2279 run POST-capable pilots.
