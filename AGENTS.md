READ ~/AGENTS.md FIRST (skip if missing).

# AGENTS.md

This file provides guidance to Codex (Codex.ai/code) when working with code in this repository.

Firecrawl is a web scraper API. The directory you have access to is a monorepo:
- `apps/api` — the API server, queue workers, and scraping engines (TypeScript, the only place most changes land)
- `apps/*-sdk` — language SDKs (js, python, go, java, ruby, rust, php, dot-net, elixir)
- `apps/playwright-service-ts` — headless browser sidecar used by the API
- `apps/go-html-to-md-service` — Go microservice that converts HTML to Markdown
- `apps/nuq-postgres` — Postgres-backed queue (`nuq`) used alongside Redis/RabbitMQ
- `apps/redis`, `apps/test-site` — supporting infra and tests
- `apps/siem` — deployment artifacts for sending scrape activity to Microsoft Sentinel (Azure Monitor Logs Ingestion API); no runnable code
- `apps/test-suite` — legacy test data, index benchmark notebook, and saved load-test results (no runnable suite)

For local self-hosted setup, see `LOCAL_DEVELOPMENT_GUIDE.md`, `SELF_HOST.md`, and the `firecrawl-ops` skill.

## Root hygiene

Keep the root reserved for durable entrypoints, configs, and top-level context.
Put agent logs, browser captures, reviews, drafts and one-off run outputs under
ignored `.scratch/<date>-<slug>/`. Summarize proof on the Linear issue or PR.
Durable reference docs stay under `docs/`; workflow/example artifacts stay beside
the relevant script or example. Existing runtime-owned receipt/state paths keep
their current owner contracts; this process change does not migrate them.

Remove temporary clones and worktrees promptly when their work is finished so
old Firecrawl folders do not accumulate. Before removal, verify their owner,
processes, branch and dirty or ignored files; merge or preserve useful work and
proof first. Keep active development, launcher and runtime checkouts and any
checkout still needed by another agent. Follow the [checkout cleanup procedure](docs/firecrawl-ops/references/development-and-runtime-checkouts.md#checkout-cleanup).

## Linear tracking

- **Team:** `AGENTIC` (`da8832b3-3dde-416f-be01-98c76a5806c7`)
- **Project:** Firecrawl Ops & Automation (`8e2110d7-5a75-4b67-bae1-2c6e8500552d`, slug `f13a738a83bf`)
- **Repository label:** `Agentic-Assets/firecrawl`

Linear owns Firecrawl issues, plans, decisions and follow-ups. Company rules:
`$AA_CONTEXT_ROOT/reference/linear.md` and `policies/task-management.md`.

1. Read the issue, parent and canonical plan before non-trivial work; search
   before creating issues or plans. Respect `HOLD:No-Agents`.
2. Plans live in the Linear parent body or linked project document. Each phase
   or PR-sized step is a self-contained child with goal, files, acceptance and
   verification. Create no dated task plans, progress logs, closeouts or queues.
   PR-bound design/research docs name their Linear parent on the first line.
3. Agent working output and plugin specs/plans go to ignored `.scratch/`;
   publish findings and verification to the issue or PR before session end.
4. Move work In Progress on start and In Review when a PR opens. Record branch,
   SHA, PR, verification, production gates and rollback status.
5. The working agent closes verified work after a merge to `main` or a verified
   non-code result. Use `Fixes AGENTIC-123` for completed main-target children;
   partial work, parents and other targets use `Part of`. Read back issue state
   after merges; never close a parent with open children or unmet acceptance.
6. Read labels before saving and preserve the full union, including every
   applicable repository label. Use one Type and an existing area when applicable.
   `Needs Founder` marks founder decisions/approval; clear it on verified Done.
   Founders own assignee and `delegate`; labels describe, never dispatch.
7. Durable follow-ups become deduplicated Backlog children labeled
   `Agent-Created`, the repo label and one Type. No local backlog or runner.

## Integrate finished work

Merge each coherent, valuable phase into `Agentic-Assets/firecrawl` main promptly
once its applicable review, local proof, and merge gates pass. Do not merge
unnecessary or incorrect changes merely to clear a branch. For obsolete or
superseded work, check ownership and unique changes before closing its PR or
cleaning its branch; preserve valuable unmerged work and respect its ownership. Merging the fork does not authorize an upstream merge or deployment.

## Shared CRE data ownership

The governed version-5 contract tracked by
[AGENTIC-1233](https://linear.app/agenticassets/issue/AGENTIC-1233) is merged
into Context Engineering `main` through
[PR #145](https://github.com/Agentic-Assets/Agentic-Assets-Context-Engineering/pull/145).
Resolve it from
`$AA_CONTEXT_ROOT/products/equire/cre-data-object-ownership.yaml`. The merge
establishes object ownership and contract tests; it does not itself authorize
production DDL, cache refresh, scheduling, or deployment. The collector must
preserve the five-column OM-facts identity; it does not own OM extraction
writes, market-data objects, or EQUIRE product views.

The R2 listing document archive (bucket `cre-listing-documents` and the three `cre_document_*` tables, AGENTIC-5147) is GetCREdata's. The collector neither writes nor reads it.

For development, launcher, runtime, and isolated-test checkout roles—including exact-SHA
handoff and database rollback limits, see [Development and runtime checkouts](docs/firecrawl-ops/references/development-and-runtime-checkouts.md).

Keep the supported pipeline operating from healthy current state. Follow that
guide's routine operation procedure. Historical maintenance packets and full
registry acceptance are not normal restart prerequisites. Skip or hold a failed
source while eligible sources continue, preserving local writer exclusion, data
ownership and unresolved-write protections.

Use the [cloud handoff](https://linear.app/agenticassets/issue/AGENTIC-6915)
to verify the sole production writer. Keep Windows and WSL schedulers disabled
while Linux owns production. Account for every registered feed, distinguishing
scheduled sources from cloud and publisher holds. Retry eligible failures
after settlement and report incomplete coverage.

Keep identifiable listings and every available field even when optional data is
missing. Preserve the original source evidence and existing populated values;
fill gaps later. Derive a missing value when the available evidence supports it,
recording its source and derivation rather than presenting a guess as fact.
When only part of a source can be processed, retain valid peers and identify the
held records and incomplete coverage; preserve unidentifiable source observations
for later resolution without changing existing records. Do not treat a partial
result as complete or retire records based on absence from it. Avoid adding manual approvals,
historical prerequisites or operator switches to routine operation without a
concrete need. Implement and verify any missing partial path before relying on
it; guidance alone does not change runtime behavior.

Preserve listing history even when a listing is no longer visible: retain prior
fields, contacts, documents, images and source observations across refreshes.
A complete, source-appropriate inventory can support recording that a previously
observed listing disappeared, and a later sighting can support a reappearance
event. Record the source and observation time; absence alone does not establish
a sale, lease or other cause. An incomplete, failed or ambiguous inventory does
not establish disappearance. The scheduled additive refresh does not yet record
every disappearance, and ordinary refreshes do not yet preserve every prior field
or child version. Implement and verify these goals under
[AGENTIC-5337](https://linear.app/agenticassets/issue/AGENTIC-5337) and
[AGENTIC-5255](https://linear.app/agenticassets/issue/AGENTIC-5255); do not
describe them as already achieved.

Before starting CRE feed samples, share the [terminal dashboard command](scripts/firecrawl-ops/cre_collector/AGENTS.md#show-the-terminal-dashboard-when-checking-feeds) for the board you will update.

For failed, stale or incomplete brokerage feeds, use the
[`cre-source-investigation`](.agents/skills/cre-source-investigation/SKILL.md)
skill. Check current official navigation and source URLs as well as the adapter;
use browser, Firecrawl and direct/API evidence where useful. Report attempted
methods, observed results, database readback when available, and remaining
fixes on the owning Linear issue. A failed old feed is not a reason to stop
looking for the brokerage's current public listings.

## Env files (which is which)

- **`./.env`** — **primary when present.** This is the root file Docker Compose reads. It is gitignored and optional for non-AI local calls. Never commit it.
- **`apps/api/.env.example`** — upstream's canonical variable reference, not a drop-in Docker Compose contract. Do not copy it wholesale to root `.env`.
- **`apps/api/.env.local`** — tracked upstream artifact with empty values; **not** the file Docker reads despite its `.local` suffix. Ignore unless running `apps/api` directly outside Docker.
- **Fork-specific vars** (`FIRECRAWL_API_URL`, `OPENAI_API_KEY`, `OPENAI_BASE_URL`, `MODEL_NAME`, `MODEL_NAME_STRUCTURED_OUTPUT_FALLBACK`, optional `OPENROUTER_API_KEY`, `PDF_RUST_EXTRACT_ENABLE`, optional local Docling/Fire PDF/RunPod OCR vars, `SWARM_SUPABASE_*`), documented in `LOCAL_DEVELOPMENT_GUIDE.md`. The retired `set_model_profile.sh` never writes them; only a human-reviewed `firecrawl_operator_handoff.py` transition may change its allowlisted model/OCR keys.
- **Compose passthrough.** The root `.env` only reaches containers through variables that `docker-compose.yaml` references. Upstream-optional settings that compose does not pass (`HANGAR_URL` for `/v2/browser` and interact, `IMAGE_OCR_ENABLED`, `PDF_EXTRACTION_CONCURRENCY`, `DB_POOL_PROFILE`, `OTEL_*`, and the playwright sidecar's `SCRAPE_START_INTERVAL_MS`) have no effect from root `.env` until they are added to the matching service in compose. `FIRE_PDF_BY_REFERENCE_ENABLE` is passed and defaults to `false` here, because the local Docling adapter has no async jobs API. The Sentry SDK was removed upstream, so `SENTRY_DSN` and the sample-rate variables are no longer read; tracing is optional OpenTelemetry via `OTEL_EXPORTER_OTLP_ENDPOINT`.

## Working in `apps/api`

When making changes to the API:

1. Write end-to-end tests that assert your win conditions, if they don't already exist.
   - 1 happy path (more if there are multiple happy paths with significantly different code paths).
   - 1+ failure path(s).
   - E2E (called `snips` in the API) is always preferred over unit testing.
   - Always use `scrapeTimeout` from `./lib` to set the timeout you use for scrapes.
   - Tests run on a variety of configurations. Gate them:
     - Requires fire-engine: `!process.env.TEST_SUITE_SELF_HOSTED`
     - Requires AI: `!process.env.TEST_SUITE_SELF_HOSTED || process.env.OPENAI_API_KEY || process.env.OLLAMA_BASE_URL`
2. Write code to achieve your win conditions.
3. Run tests via `pnpm harness vitest run <pattern>` from `apps/api` (or `pnpm harness pnpm test:snips` for the full snips suite).
   - `pnpm harness` boots the API + workers for the test run. Don't `pnpm start` manually.
   - The full suite is slow, so run only the relevant tests locally and record exactly what you ran.
4. Push to a branch and open a PR. Hosted GitHub Actions are disabled on this fork (the repo Actions setting is off, and only five manual `workflow_dispatch` image deploy and cleanup workflows remain), so no CI runs and there is no hosted signal. Local proof is required: `pnpm build` (tsc typecheck), `pnpm knip`, and the relevant `pnpm harness vitest run <pattern>` tests for `apps/api`; `npx tsc --noEmit -p .` and `pnpm test` for `apps/playwright-service-ts`; and `python3 -m unittest discover -s scripts/firecrawl-ops/tests` for `scripts/firecrawl-ops`. The `scripts/firecrawl-ops/cre_collector` suites (`npm test`, `python3 -m pytest tests/ -q`) must run only from a separate `git clone --no-hardlinks`, never a worktree, because their lock lookup resolves to the live checkout's `out/daily/.cre.lock`. Put the commands and results under `## Proof` in the PR body.

On Windows, run the POSIX ops unit suite inside Ubuntu/WSL with Linux Python
and a POSIX `PATH`; do not mix Windows `python.exe` with WSL `bash` for shell
fixtures. For native capture changes, also run
`scripts/firecrawl-ops/cre_collector/windows/Test-CreNativeCapture.ps1` in fresh
PowerShell 7 and Windows PowerShell 5.1 processes.

Useful `apps/api` scripts (see `apps/api/package.json` for the full list):
- `pnpm test:snips` — just the snips/E2E suite
- `pnpm dev` — tsx-based dev server via the harness
- `pnpm format`, `pnpm knip` — formatting and dead-code checks

Never bypass `knip` failures, including with `git commit --no-verify`; correct
the reported unused exports or files before committing.

## Self-hosted ops layer (this fork)

This fork adds a self-hosted operations layer on top of upstream Firecrawl. It is fork-only — do not push it upstream. Keep local ops work out of upstream product, API, and SDK paths unless an explicit requirement makes that change necessary.

For GitHub CLI PR, review and merge operations, explicitly select
`--repo Agentic-Assets/firecrawl`. In a fork with an upstream remote, `gh` can
default to `firecrawl/firecrawl` even when `origin` is this fork. Inspect
`gh repo set-default --view`; a local `gh repo set-default Agentic-Assets/firecrawl`
corrects the clone's default without changing remotes or another computer.

**Stay easy to sync with upstream.** Cayman wants `firecrawl/firecrawl:main` to merge in cheaply and often; the 2026-10-09 sync of 461 commits hit 41 conflicts, mostly where fork code was woven through upstream files.
- When a fork behavior must touch an upstream-owned file (most of `apps/api`, the SDKs, upstream's tests), put the logic in a fork-owned module and leave only a small hook (an import plus a few lines) in the upstream file. The structured-output fallback still lives inline in `apps/api/src/scraper/scrapeURL/transformers/llmExtract.ts` and `apps/api/src/scraper/scrapeURL/lib/extractSmartScrape.ts`; PR #85 moves it into the fork-owned `apps/api/src/scraper/scrapeURL/lib/structuredOutputFallback.ts` behind small hooks (held for a live-model harness run). Do not widen the inline version meanwhile.
- Never reformat, re-indent, rename, or reorder upstream code to make room for a fork change; wrap or spread instead, so the upstream hunk stays byte-identical.
- Put fork-only tests in fork-owned test files, not inside upstream test files.
- Measure the fork delta in a review: `git diff --stat upstream/main -- <file>` and the hunk count. A PR that grows it in an upstream-owned file needs a stated reason.
- Sync in small, frequent steps with `scripts/firecrawl-ops/sync_upstream_main.sh` rather than letting hundreds of commits pile up. `apps/playwright-service-ts` is effectively fork-owned (upstream rarely touches it); port upstream's occasional changes there by hand. Upstream's single `api.ts` is split here into `browser_context.ts`, `scrape_route.ts`, `browser_batch_route.ts`, and `target_guard.ts`, with `api.ts` as the app factory.

**Agent skills** (canonical in `.agents/skills/`):
- `firecrawl-ops` — runtime health, Docker, model routing, endpoint selection
- `firecrawl-local-api` — calling the local API at `http://localhost:3002`
- `cre-source-investigation` — diagnose failed or incomplete brokerage feeds and trace source data to stored listings
- `slack-docs`, `slack-api`, `block-kit` — official Slack documentation, API contracts and readable notification layouts

**Every repository skill has one canonical copy in `.agents/skills/<name>/`.**
`.claude/skills` is a tracked relative directory symlink to `../.agents/skills`,
so Claude sees every skill through that same link. Preserve the directory link;
do not create separate Claude copies or per-skill links inside its target.
Install skills from the repository root in project scope, for example:

```sh
npx skills add https://github.com/slackapi/slack-skills-plugin --skill slack-docs slack-api block-kit --agent codex -y
```

Do not add `--global` or `--copy`. The existing directory symlink supplies Claude
discovery; `--agent codex` limits this install to the canonical project folder.
After any install or update, verify every canonical `SKILL.md` is readable with
identical content through `.claude/skills`, and that Git records `.claude/skills`
as mode `120000` with target `../.agents/skills`. A Windows checkout may need
`core.symlinks=true` and Windows symlink support; a text file containing the
target is not a working symlink. Keep `skills-lock.json` and source/license
provenance with vendored skills. Third-party skill guidance does not grant
credentials, OAuth scopes or permission beyond the user's authorized task.

CRE Slack notifications and private webhook setup:
[`scripts/firecrawl-ops/cre_collector/slack-setup.md`](scripts/firecrawl-ops/cre_collector/slack-setup.md).
Keep only credential-file references in the repository; the guide owns the
channel, local configuration check and delivery verification procedure.

Default model routing: Vercel AI Gateway `gateway` profile with
`deepseek/deepseek-v4-flash-0731` and a one-time
`deepseek/deepseek-v4-pro-0813` fallback only for missing, schema-invalid, or
truncated structured summary/JSON output. `budget` and `escalated` remain explicit
OpenRouter alternatives; shared profile changes require the operator procedure
in `docs/firecrawl-ops/references/model-routing.md`.
- `docs/firecrawl-ops/references/` — durable reference docs:
  - `tools-capabilities.md` — endpoint-by-endpoint capability map
  - `local-pdf-ocr-plan.md` — chosen local Docling OCR adapter plan and alternatives
  - `local-pdf-ocr-research-agent-plan.md` — profile/page-break/raw-JSON/QA roadmap for research-paper OCR agents
  - `model-routing.md` — model strategy and escalation rules
  - `ops-playbook.md` — health checks, debugging, safe ops
  - [`cre-performance-telemetry.md`](docs/firecrawl-ops/references/cre-performance-telemetry.md) — automatic run measurements, metric boundaries, matched comparisons and the central [AGENTIC-2895 learning log and scorecard](https://linear.app/agenticassets/issue/AGENTIC-2895); do not create an issue per run or a second metrics service
  - [`cre-brokerage-completion-playbook.md`](docs/firecrawl-ops/references/cre-brokerage-completion-playbook.md) — source-backed website-variation handling,
    adapter evidence, and regression-test guidance
  - `partner-orbstack-onboarding.md` — fresh-clone setup checklist for another Mac/business partner
  - `cayman-use-cases-and-playbooks.md` — mapped workflows (research/CRE/coding)
  - `cre-access-matrix.md` — CRE platform scrapability matrix (CBRE/Cushman accessible; CoStar/LoopNet blocked)
  - `google-flights-scraping.md` — Atlas travel-deal workflow
  - `supabase-schema-firecrawl-swarm.sql` — optional Supabase schema for swarm telemetry (apply, then set `SWARM_SUPABASE_URL` / `SWARM_SUPABASE_KEY`)
- `scripts/firecrawl-ops/` — runnable ops tooling:
  - `firecrawl_healthcheck.sh` — verify the local stack is up (run this first)
  - `local_api_smoke_matrix.py`, `pdf_parse_canary.py`, `local_agent_preflight.py`, `check_pnpm_docker_config.py`: local route smoke matrix, PDF parse canaries, read-only capability preflight, and the static pnpm/Docker guard; with hosted CI off these are the proof of record for ops-layer changes
  - `firecrawl_cli.sh` — wrapper for `npx firecrawl-cli` pinned to `http://localhost:3002`; preserves caller cwd so local parse file paths work
  - `firecrawl_request.py` — dependency-free direct HTTP helper for local agents when they need output/save controls or advanced `/v2/parse` PDF options not exposed by the CLI
  - `local_firepdf_ocr.sh` — start/stop/health/env/settings/profiles/doctor/smoke helper for the local Docling OCR adapter; includes local Docling profiles, `doctor --smoke-pdf`, 429 OCR backpressure, 504 timeout mapping, 422 low-quality rejection, and stable OCR metadata/fingerprints
  - `local_firepdf_ocr_service.py` — Fire PDF-compatible `/ocr` adapter used by Firecrawl when `FIRE_PDF_BASE_URL=http://host.docker.internal:31337`
  - `pdf_ocr_profiles.json` — named Docling OCR profiles such as `research-page-aware`, `tables-accurate`, and `qa-debug`
  - `pdf_ocr_benchmark.py` — repeatable local PDF parser/OCR matrix runner with preflight checks, page artifacts, QA reports, accept/reject/manual-review guidance, and per-PDF mode/profile recommendations
  - `firecrawl_mcp.sh` — wrapper for `npx firecrawl-mcp` pinned to `http://localhost:3002` for any MCP-capable agent
  - `sync_agent_skills.sh` — copy repo Firecrawl skills to `~/.agents/skills` and symlink them into user-level agent folders
  - `firecrawl_operator_handoff.py` — dry-run-first, human-attested operator handoff for allowlisted model/OCR changes; agents must never pass `--apply`
  - `set_model_profile.sh` — retired direct writer that always refuses; use the guarded operator handoff
  - `sync_upstream_main.sh` — create an upstream-sync branch, merge `firecrawl/firecrawl:main`, and show protected fork path diffs
  - Optional older workflow examples: `artificialanalysis_snapshot.py`, `platform_access_probe.py`, `cre_access_matrix.py`, `bulk_triage_runner.py`, `crawl_swarm.py`, `firecrawl_swarm_pipeline.py`, `google_flights_scrape.py`, `parse_flight_deals.py`. Prefer `firecrawl_request.py` for new local-agent scripting.
- Cross-agent integration:
  - `docs/firecrawl-ops/references/agent-tooling-firecrawl.md` — separates the Firecrawl API/CLI/MCP tool layer from Cursor Composer or any other agent model
  - `.cursor/mcp.json` — optional Cursor adapter that registers `firecrawl-local` by calling `scripts/firecrawl-ops/firecrawl_mcp.sh`
  - Cursor-native skill guidance comes from `~/.cursor/skills/firecrawl-local-api`, which `sync_agent_skills.sh` symlinks to the user-level copy of `.agents/skills/firecrawl-local-api`. The repo-level `.cursor/skills/` copy was removed in June 2026; only `.cursor/mcp.json` is tracked under `.cursor/`.
  - Cursor SDK agents should use local runtime for this Mac's `http://localhost:3002`, pass MCP inline or opt into project settings, and keep Composer 2.5 separate from Firecrawl-internal model routing.
  - `.githooks/post-commit` and `.githooks/pre-push` — advisory reminders to rerun `sync_agent_skills.sh`; enable per clone with `scripts/firecrawl-ops/install_git_hooks.sh`.

When the user asks about scraping workflows, model selection, runtime health, or self-hosted ops, prefer this skill over guessing — invoke it via the Skill tool (`firecrawl-ops`).

For CRE unattended scheduling goals and current acceptance limits, see
[the guarded incremental operating goal](docs/firecrawl-ops/references/guarded-incremental-tiers.md#unattended-operating-goal).

For Python changes under `scripts/firecrawl-ops/`, use the relevant local
Ruff skill, verify changed Python with `py_compile`, and read the
`python-testing-patterns` skill before adding or changing tests. For listing
intelligence work, read `scripts/firecrawl-ops/AGENTS.md` and then the scoped
`cre_collector/` guidance before acting; that current module contract owns
runtime, scheduler, data-write, status-activation, and soft-delete gates.

## Architecture notes worth knowing up front

- The API is queue-driven. Scrape requests land in `apps/api/src/controllers`, get enqueued (Redis/BullMQ for the legacy path, `nuq` Postgres queue for newer flows), and are picked up by workers under `apps/api/src/services/` (`queue-worker`, `nuq-worker`, `nuq-prefetch-worker`, `nuq-reconciler-worker`, `extract-worker`, `index-worker`).
- Scraping itself lives in `apps/api/src/scraper/scrapeURL/engines/` — multiple engines (fire-engine, playwright, fetch, etc.) selected per request. Tests gated on `TEST_SUITE_SELF_HOSTED` are the ones that need the proprietary fire-engine.
- E2E tests live in `apps/api/src/__tests__/snips/` — these are the canonical "did it work" check.
- HTML→Markdown conversion goes through the Go sidecar (`apps/go-html-to-md-service`), and the playwright engine goes through `apps/playwright-service-ts` (its `/scrape` deadline, status codes, page-permit and quarantine accounting, `/health` behavior, and pacer are documented in `apps/playwright-service-ts/README.md`). The `/v2/browser`, `/v2/interact`, and scrape-interact routes go to the separate Hangar service via `HANGAR_URL`, not to the sidecar.
