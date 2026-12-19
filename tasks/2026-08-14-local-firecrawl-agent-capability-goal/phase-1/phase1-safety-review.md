# Phase 1 Safety Review: AGENTIC-2277 and AGENTIC-2278

**Review date:** 2026-08-14
**Scope:** read-only design review of the live Phase 1 Linear definitions and current local-ops code. No Docker, API, package, `.env`, CRE, or Linear mutation was performed.

## Verdict

Implement the two issues as a narrow capability preflight plus a separate compatibility doctor. Reuse route parsing, GET-health composition, and the two upstream wrappers, but do **not** promote any existing general-purpose wrapper command to an agent-safe surface without a restrictive adapter. The present state does not satisfy either issue: package defaults remain `@latest`, and the matrix is a documentation generator rather than a versioned, fail-closed preflight.

## Hard boundaries

- The CRE collector is outside this work. Do not touch `scripts/firecrawl-ops/cre_collector/`, `cre_scrapers/`, `sql/`, launchd, Supabase/Postgres, EQUIRE, or OM-fact flows. The root and scoped instructions make those paths separate production systems.
- Root `.env` is operator-owned and gitignored. The existing helper can call `set_model_profile.sh` and recreate `api` (`firecrawl_request.py:143-161`, `833-838`), and the CLI wrapper does the same (`firecrawl_cli.sh:97-106`). Neither behavior is permitted in a preflight or compatibility doctor.
- Limit host observation to named loopback origins and explicit GET endpoints. Reject a remote `FIRECRAWL_API_URL`, absolute endpoint path, model-profile flag, Docker invocation, package resolution, or a request body before any network action. Existing `build_url()` permits an arbitrary absolute URL and `post` permits an arbitrary method/path (`firecrawl_request.py:119-122`, `557-562`, `821-828`); those are valid operator escape hatches, not agent-safe primitives.
- Never emit API keys, provider URLs containing credentials, source bodies, headers, raw MCP traffic, or `.env` values. Report only presence/configuration state and an allowlisted package string. `--metrics-only` is useful evidence handling, but it is not sufficient authorization for a broader command.

## Current evidence and design implications

| Area | Current evidence | Required Phase 1 response |
|---|---|---|
| Route/evidence matrix | It selects the newest filename by filesystem mtime, trusts the JSON shape, converts smoke results into prose labels, and writes a durable Markdown document (`local_capability_matrix.py:63-79`, `93-174`). It has no schema version, observation time validation, evidence digest, closed state enum, or `--require`. | Reuse route extraction only. Add a preflight-specific, stdout-JSON path with a strict schema, content digest, `observed_at`, `checked_at`, maximum age, and fail-closed capability lookup. Do not make the existing matrix command itself the preflight until it no longer writes its default docs artifact. |
| GET-only health | `cmd_health` performs only `GET /` and `GET /v2/team/queue-status` (`firecrawl_request.py:565-593`) and its metrics output is body-free. Its tests cover only a top-level queue shape (`tests/test_firecrawl_request.py:467-509`). | Extract or duplicate the minimum GET logic behind an origin allowlist. Normalize both top-level and `{data: ...}` queue fields before declaring queue observation usable; otherwise preserve `unknown`. Do not invoke the helper's `main()`, which applies model profiles before dispatch. |
| Package defaults | Normal wrapper defaults are `firecrawl-cli@latest` and `firecrawl-mcp@latest` (`firecrawl_cli.sh:5,109`; `firecrawl_mcp.sh:4-11`), and current unit tests explicitly assert those defaults (`tests/test_firecrawl_cli_wrapper.py:81-102`; `tests/test_firecrawl_mcp_wrapper.py:81-93`). | Introduce one checked-in, non-secret compatibility manifest as the sole normal default. Update wrappers and tests together so an unset override resolves an exact version and any accidental `@latest` fails. Keep `@latest` only in an explicitly human-run upgrade probe, never the doctor or normal agent wrapper. |
| Prior package observations | The 2026-08-13 local report observed CLI `1.20.0` and MCP `3.24.0`, but also found CLI option drift. That is useful candidate evidence, not a current compatibility proof. | Re-run a bounded doctor before adopting either candidate. Record exact package version, command/tool inventory, timestamp, bounded failure class, and rollback pin in the doctor result. Do not invent a version from test fixtures such as CLI `1.18.0` or MCP `1.0.0`. |
| MCP protocol | The current opt-in test uses newline-delimited JSON-RPC and verifies initialize plus `tools/list` (`tests/test_firecrawl_mcp_wrapper.py:132-198`). | Preserve clean MCP stdout: all doctor diagnostics go to a separate process/result file or stderr; no wrapper banner or JSON diagnostic may precede protocol messages. Bound startup, initialize, list, and teardown. |

## Accepted and rejected implementation options

### Accepted

1. **One small preflight command, not a client.** A focused stdlib Python command may share static route/evidence parsing with `local_capability_matrix.py`, issue two allowlisted loopback GETs, and print one JSON object. It does not expose arbitrary HTTP, scrape, parse, crawl, or model options.
2. **A checked-in compatibility manifest plus opt-in doctor.** The manifest carries package names and exact versions only. The doctor is the only Phase 1 tool allowed to resolve those packages, run one bounded non-AI CLI fixture, and perform MCP initialize/tools-list. It emits a body-free versioned result that a later preflight may read, not an assertion that packages are installed merely because a manifest exists.
3. **Capability semantics that distinguish eligibility from success.** `async_jobs: ready` may mean its static route class and queue GET allow a Phase 2279 bounded pilot; it must not claim that a crawl POST has succeeded. AI and OCR remain `unknown` unless fresh, capability-specific, redacted evidence exists.

### Rejected

1. **Run `local_api_smoke_matrix.py` from preflight.** Its public fixtures submit POST work, contrary to AGENTIC-2277. It remains later pilot evidence only.
2. **Use `firecrawl_request.py health` as a command-line dependency.** Its function-level GET logic is reusable, but its common parser exposes model-profile mutation and arbitrary outputs; the top-level command is not a safe preflight contract.
3. **Resolve packages, call `npx`, run `sync_agent_skills.sh`, or start Docker during preflight.** `sync_agent_skills.sh --dry-run` is acceptable only as a separate 2278 static installed-skill check. Non-dry-run copying/symlinking is not doctor evidence and is a host mutation.
4. **Make a static manifest equal to a healthy toolchain.** A manifest proves an intended pin only; a fresh doctor result proves the chosen pin actually resolves and speaks the expected CLI/MCP contracts.

## Evidence matrix and state rules

| Capability | Static evidence | Allowed host observation | `ready` meaning | Fail-closed outcome |
|---|---|---|---|---|
| `base_http` | Root route declaration and preflight schema | `GET /` at an allowlisted loopback origin | Current successful root GET | Any bad/missing timestamp or non-2xx is `unknown`/`unavailable` |
| `async_jobs` | Crawl/batch route class and bounded-pilot policy | `GET /v2/team/queue-status`; optional `GET /v2/crawl/active` | Queue is observed and a later bounded pilot is eligible, not POST-proven | Queue error, active/unknown safety state, stale body-free fixture, or unknown required field blocks a pilot |
| `cli` | Exact manifest entry and static wrapper path | None in 2277; 2278 doctor may perform one bounded non-AI CLI invocation | Fresh successful doctor result for exactly the manifest version | Missing manifest, `@latest`, stale/mismatched result, or command contract failure |
| `mcp` | Exact manifest entry and wrapper path | None in 2277; 2278 doctor may resolve package and use local stdio only | Fresh initialize and tools-list result with clean JSONL stdout | Missing/mismatched pin, protocol contamination, inventory failure, timeout, or stale result |
| `ai_formats` | Static route class plus redacted configuration-presence predicate | No model call in 2277 | Only a later authorized, body-free AI canary may set `ready` | Unconfigured or untested is `unknown`, never inferred from base HTTP |
| `pdf_ocr` | Static adapter/profile routing evidence | Only an allowlisted local health GET if one is already available; no OCR POST | Only a fresh dedicated OCR doctor/canary may set `ready` | Absent/invalid fresh evidence is `unknown`; do not start the adapter |

All emitted records should have `schema_version`, `observed_at`, `evidence_digest` and/or source reference, and for every named capability `state`, `evidence_kind`, and `checked_at`. Permit exactly `ready`, `degraded`, `unavailable`, `stale`, and `unknown`. Missing, malformed, future-skewed, or over-age timestamps are `unknown`; `--require` must exit nonzero for unknown, stale, or unavailable names/states, including an unknown capability name.

## Minimum proof plan

**AGENTIC-2277 static tests:** validate every capability and negative fixture against the versioned schema; verify evidence digest changes with input; test invalid/missing/future/stale observation time; require failure; remote-origin rejection; and monkeypatch all network/subprocess calls to prove only the two named GETs can occur. Inject a sentinel secret into the environment and assert it never appears in stdout/stderr/result JSON.

**AGENTIC-2277 host check:** on a deliberately selected healthy local host, cap connect/read time and write only a body-free result under the task evidence path. It must not submit any job. Treat that result as host-specific and time-bounded, not a repository truth.

**AGENTIC-2278 static tests:** fake `npx` must receive the manifest's exact packages with overrides unset; any default or accepted normal-mode package containing `@latest` fails; fake CLI/API, resolution, and inventory failures yield actionable classes; fake MCP JSONL asserts no stdout before the first protocol response. Add a test that the doctor cannot run profile, Compose, or `.env` code paths.

**AGENTIC-2278 host check:** after 2277 permits it, use the manifest pin for one bounded non-AI CLI fixture and bounded MCP initialize/tools-list. Consume output in memory and persist only status, versions, tool-name inventory/count, timings, and error class. Re-run `sync_agent_skills.sh --dry-run` only as an explicit static installed-skill distribution check.

## Handoff

Implementers should preserve the generic wrappers for explicit human/operator use while introducing their more restrictive agent-safe mode separately. Update the legacy tests that presently enshrine `@latest`; retain their cwd and environment-precedence coverage. No Phase 1 branch should modify `.env`, Compose, containers, or CRE paths. A verified review report, focused static tests, and fresh body-free host evidence are required before either issue is reported as forward-tested.
