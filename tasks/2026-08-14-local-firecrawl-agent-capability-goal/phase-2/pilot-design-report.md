# AGENTIC-2279 Pilot and Agent-Safe Interface Design

## Scope and current evidence

Read-only design review on 2026-08-14. I read the live AGENTIC-2279 record,
the active goal, current wrappers, helper, healthcheck, agent-tooling docs,
Cursor adapter, and Phase 1 design reports. No API, Docker, `.env`, Linear,
MCP configuration, or CRE path was changed.

The existing helper is the right narrow implementation substrate, not yet an
agent-safe interface. It has correctly deadline-bounded crawl polling
(`scripts/firecrawl-ops/firecrawl_request.py:639-699`) and body-free metrics
(`:252-292`, `:359-395`), but its common options accept an arbitrary API URL
(`:405-438`), model-profile code rewrites `.env` and can recreate Docker
(`:143-161`), and `main()` invokes that code before dispatch (`:833-838`). Its
generic `post` command permits arbitrary methods and paths (`:557-562`,
`:821-828`), while crawl accepts missing, zero, negative, or unbounded
`--limit`/`--max-concurrency` values (`:596-617`, `:781-797`). The normal CLI
has the same operator-only profile path (`firecrawl_cli.sh:64-107`), and both
CLI and MCP currently default to `@latest` (`firecrawl_cli.sh:5-8`,
`firecrawl_mcp.sh:4-11`). Therefore 2279 must depend on reviewed 2277
preflight and 2278 exact-pin/doctor evidence.

## Recommended interface ladder

| Need | Existing interface | Agent-safe rule |
| --- | --- | --- |
| Eligibility and current queue state | 2277 preflight, then restricted helper health | Require fresh `base_http` and `async_jobs` evidence; stop if queue/active state is non-idle or unknown. |
| Tool discovery only | pinned MCP wrapper after 2278 doctor | `initialize` and `tools/list` only; it is not the first POST-capable pilot. |
| Normal human/operator command | pinned upstream CLI wrapper | Keep normal CLI broad and separate; never use `crawl --wait` in agent automation. |
| Bounded agent scrape/map/crawl/parse | `firecrawl_request.py` safe mode | This is the sole POST-capable agent path; it forces local-only policy and body-free evidence. |
| Application integration | official Firecrawl SDKs | Application code should not shell out to the helper. |
| Wire troubleshooting | direct HTTP/curl | Human/operator debugging only, outside safe mode and not a pilot interface. |

This reuses the documented layer split in
`docs/firecrawl-ops/references/agent-tooling-firecrawl.md:12-27,50-70` and the
existing Cursor MCP adapter (`.cursor/mcp.json:15-21`) without creating a
parallel client, daemon, scheduler, remote runner, or service.

## Safe-mode implementation contract

Add `--agent-safe` to the helper's common options, retaining all present
commands unchanged when it is absent. Immediately after parse, call a pure
`validate_agent_safe_args(args)` **before** `apply_model_profile(args)` and
before any request, subprocess, package resolution, Docker call, `.env` write,
or output write. Keep policy constants and validation in this helper rather
than making another general client.

Safe mode must:

1. Accept only canonical `http://localhost:3002`, `http://127.0.0.1:3002`, and
   `http://[::1]:3002` origins. Require HTTP, no credentials/query/fragment or
   path prefix, and reject all other ports, names, absolute endpoint paths, and
   environment-derived remote values. Set the chosen validated origin for the
   request only after validation.
2. Reject `post`, every profile/recreation flag (`--model-profile`,
   `--firecrawl-dir`, `--no-recreate-api`, `--healthcheck`), and any future
   option that mutates configuration. A rejection exits 2 with an actionable
   safe-mode example and must prove zero calls to HTTP, `npx`, Docker, profile
   scripts, and environment/config writes. Normal operator modes retain their
   documented behavior.
3. Permit only `health`, `scrape`, `map`, `crawl`, `crawl-status`, and
   non-AI `parse`; reject summary/query/schema, OCR/profile controls,
   `--save-fields`, `--unwrap`, raw `--out`, and arbitrary headers in this
   initial mode. Add a safe-only `--receipt-dir` rather than reusing raw-output
   options; require it with `--metrics-only` so source bodies cannot enter
   terminal output or pilot artifacts. Safe parse requires `--pdf-mode fast`
   and an explicit positive `--max-pages`.
4. For `crawl`, require explicit `--limit 1` and `--max-concurrency 1` in the
   first release, plus one explicit `--include-paths` value. Reject absent,
   non-positive, or greater values before `request_json()`; do not silently
   supply defaults. Retain finite poll timeout/interval validation and never
   retry a submit whose response/id is unknown. A known id may be polled; an
   uncertain submit is a body-free `unknown` outcome and stops.
5. Limit `--receipt-dir` writes to a caller-selected relative task evidence
   directory under `tasks/`, reject `..` and absolute paths, and write only
   projected metrics plus a manifest. The manifest records `schema_version`, run/recipe id,
   validated origin, interface and 2278 manifest digest, input reference or
   fixture digest, bounds, elapsed time, terminal disposition, zero
   `body_retained_bytes`, and an `artifact_ref` plus SHA-256. It contains no
   response body, token, header, environment value, raw URL list, or absolute
   host path. AGENTIC-2281 may generalize receipts later; 2279 needs only this
   narrow pilot shape.

The existing `firecrawl_healthcheck.sh` is not itself a safe-mode primitive:
it runs `docker compose ps`, can retry for far longer than an agent window,
and performs a scrape POST (`firecrawl_healthcheck.sh:58-123`). A pilot runner
may invoke it only as a captured child with a hard 45-second outer
`subprocess` deadline and conservative child values (connect 2s, max-time 5s,
three retries, one-second delay); discard child stdout/stderr and project only
exit class and elapsed time to the manifest. If the platform cannot enforce
that outer deadline, stop before every POST-capable recipe. The GET-only 2277
preflight remains the first network check.

## Bounded non-AI pilot recipes

Run each only after the exact 2277/2278 evidence is fresh, queue state is
idle, the 45-second health prerequisite passes, and `sync_agent_skills.sh
--dry-run` has been separately recorded for an installed-skill trial. Keep
live proof under `tasks/2026-08-14-local-firecrawl-agent-capability-goal/phase-2/evidence/<utc-run-id>/`.

1. **Public scrape and map.** Use `https://example.com/`, markdown/links only,
   map `--limit 1`, safe mode, metrics-only output, and no saved fields. Accept
   a successful scrape with positive `markdownChars`; accept a successful map
   even when its bounded link count is zero. Any HTTP/contract failure rejects;
   a changed but successful result is manual review, not a retry with broader
   scope.
2. **Crawl submit and poll.** Use that exact domain and `/` path with
   `--limit 1 --max-concurrency 1 --include-paths / --scrape-formats markdown
   --wait --poll-timeout 30 --poll-interval 1 --metrics-only`. Accept only a
   known job id reaching `completed`; failed, cancelled, timeout, duplicate or
   unknown-submit outcomes reject and are never automatically resubmitted.
3. **Synthetic born-digital parse.** Use the tracked one-page fixture
   `apps/test-site/public/example.pdf` (SHA-256
   `f6edcd8a1b4f7cb85486d0c6777f9174eadbc4d1d0d9e5aeba7132f30b34bc3e`),
   `--formats markdown --pdf-mode fast --max-pages 1`, safe mode, and
   metrics-only receipt. Accept only HTTP success with positive markdown
   length; zero-length success is manual review, and all errors reject. Do not
   use a CRE report, a downloaded partner file, OCR, a query, or AI format.

Each recipe receives an explicit `accept`, `manual_review`, or `reject`
disposition in its manifest. Persist response metrics only; a later human can
reproduce a reviewable source body separately under its own authority.

## Required proof and tests

- Unit-test canonical loopback acceptance and remote, wrong-port,
  credential/path/query, `post`, profile-flag, raw-output, AI/OCR, and escaped
  `--receipt-dir` rejection. Patch `request_json`, `urlopen`,
  `subprocess.run`, `os.environ` mutation helpers, and output writers to fail
  if a rejected invocation touches one.
- Test every crawl boundary: missing/zero/negative/over-one limit or
  concurrency, missing include path, and unknown submit id all make zero POSTs;
  a permitted submission sends exactly one bounded body. Preserve existing
  completed/failed/cancelled/timeout polling tests at
  `scripts/firecrawl-ops/tests/test_firecrawl_request.py:564-597`.
- Test body-free output with fake markdown, raw HTML, headers, and secrets:
  stdout, stderr, metrics, manifest, and `artifact_ref` SHA must retain none of
  them. Verify an interrupted health child is killed and emits only a timeout
  class.
- Use a loopback fake server for deterministic happy/failure pilot tests. On a
  healthy authorized host, execute the three recipes once after preflight and
  doctor, inspect each manifest, and retain only projected evidence. Run
  `python3 -m py_compile`, focused unittest(s), Ruff for changed Python, and
  `git diff --check`.

## CRE and operational boundary

Do not modify or invoke `scripts/firecrawl-ops/cre_collector/`, CRE SQL,
Supabase/EQUIRE, launchd, OM facts, root `.env`, model/OCR scripts, or provider
keys. Do not use CRE URLs, reports, queues, or source-specific contracts as
pilot fixtures. A non-idle or unknown shared queue is a stop condition, not an
invitation to drain, cancel, reconfigure, or test around existing work. This
keeps the local agent surface complementary to, never a replacement for, the
governed collector described in `scripts/firecrawl-ops/CLAUDE.md:18-26,77-83`.

## Implementation sequence

Use separate subagents for: (1) safe-mode policy and negative-test design,
(2) narrow helper/docs implementation, (3) adversarial review of side-effect
ordering and artifact redaction, and (4) independent fake-server plus
healthy-host verification. The integrator resolves only confirmed findings,
saves each report under this task directory, adds the required Linear evidence
comment without changing routing/state, and writes closeout plus forward-queue
artifacts. Stop for stale/missing 2277 evidence, failed 2278 doctor, absent
outer deadline, non-idle queue, unauthorized fixture, or any request to cross
the CRE/operator boundary.
