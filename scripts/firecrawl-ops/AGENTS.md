READ ~/AGENTS.md FIRST (skip if missing).

# AGENTS.md - scripts/firecrawl-ops/

## CRE run visibility

Before starting feed checks, share the matching [terminal dashboard command](cre_collector/AGENTS.md#show-the-terminal-dashboard-when-checking-feeds)
with the user. Keep reruns on the same board so the viewer stays useful.

## Operating priority

Keep the Windows CRE pipeline running when its current target is healthy and no
local writer or unresolved write outcome makes dispatch unsafe. A failed or
unavailable source should be held or skipped while eligible sources continue on
a supported runner; report a partial result honestly. Acceptance of all 51
sources is a separate goal, not a prerequisite for normal operation. Windows
resume does not require a Mac readback or a change to the Mac setup. Use saved
incident packets only when needed to resolve that incident, not as a standing
requirement for an otherwise settled current-state resume.

Agent routing for this folder. This file stays compact; use `README.md` for
the longer human guide and runbook.

For listing work, isolate record-local errors and continue eligible peers,
preserving partial data and reporting incomplete coverage. Retain prior listing
details and record source disappearance and reappearance when a complete,
source-appropriate inventory supports that observation. Do not infer a sale or
lease from absence. These are operating goals, not claims that every path is
implemented: see [AGENTIC-5337](https://linear.app/agenticassets/issue/AGENTIC-5337)
for scheduled disappearance tracking and
[AGENTIC-5255](https://linear.app/agenticassets/issue/AGENTIC-5255) for history.

Parent context: repo `AGENTS.md`, root `CLAUDE.md`, and
`.agents/skills/firecrawl-ops/SKILL.md`.

> **Historical runtime snapshot, 2026-07-11:** The Mac mini audit found no active
> CRE launchd labels, plists, cron entries, markers, or collector artifacts.
> Treat dated run-health and schedule claims below as historical evidence. For
> current supervised refresh procedures, use the
> [strict listing refresh](cre_collector/START_HERE.md#strict-listing-refresh)
> and applicable recovery/resource sections. [AGENTIC-3752](https://linear.app/agenticassets/issue/AGENTIC-3752)
> owns current runtime, task and operation settlement evidence;
> [AGENTIC-2902](https://linear.app/agenticassets/issue/AGENTIC-2902) owns
> source blockers and remaining-source acceptance.
> Windows task installation and activation follow the
> [guarded tier guide](../../docs/firecrawl-ops/references/guarded-incremental-tiers.md#windows-task-scheduler-installation-and-acceptance).
> The [July operator runbook](../../tasks/2026-07-10-cre-consolidation-review/2026-07-11-firecrawl-operator-runbook.md)
> is historical scheduler-recovery and OM-canary context; consult it only when
> that history or recovery path is in scope, not as the current scheduler contract.

## Scope

Two systems live here. **Agents: default to `cre_collector/` for any listing work.**

| System | Path | Status |
|--------|------|--------|
| CRE listing intelligence (EQUIRE board) | `cre_collector/` | **ACTIVE** — source adapters, shared checkpoint refresh/series, ingest, and monitor tooling |
| Legacy Python probes + archives | `cre_scrapers/`, `cre_scrapers/brokers/` | **STALE** — manual experiments and README notes only |
| Local Firecrawl ops | `firecrawl_*.sh`, `set_model_profile.sh`, etc. | **ACTIVE** — stack health and API |

Do not commit secrets, local artifacts, `out/`, `node_modules/`,
`__pycache__/`, generated SQL, API keys, service-role keys, or database URLs.

For supervised refresh and series procedures, including opt-in stage overlap and
the Windows wrapper to the shared WSL checkpoint runner, use
[`cre_collector/START_HERE.md`](cre_collector/START_HERE.md) and the guarded tier
guide below. `cre_daily_update.sh` and launchd material are legacy/host-specific
references, not the default current route.

## Start Here

For CRE listing work, use the applicable current procedure in
[`cre_collector/START_HERE.md`](cre_collector/START_HERE.md); for refresh work,
start with [Strict listing refresh](cre_collector/START_HERE.md#strict-listing-refresh).
For collector execution or test work on a fresh machine or clone, follow
[`cre_collector/SETUP.md`](cre_collector/SETUP.md) first and use its standalone
verification requirements. Documentation-only work needs no environment setup
or provider smoke.

1. Read [`cre_collector/AGENTS.md`](cre_collector/AGENTS.md) for current
   implementation and ownership gates. For source work, read
   [`cre_collector/sources/AGENTS.md`](cre_collector/sources/AGENTS.md) and the
   affected source contract; read other module guides only for the subsystem
   being changed.
2. For brokerage coverage or website variation, use the
   [completion playbook](../../docs/firecrawl-ops/references/cre-brokerage-completion-playbook.md)
   and its current-blocker path. [AGENTIC-2902](https://linear.app/agenticassets/issue/AGENTIC-2902)
   owns source blockers and remaining-source acceptance;
   [AGENTIC-3752](https://linear.app/agenticassets/issue/AGENTIC-3752) owns
   current runtime/task pins and operation settlement. Use
   [AGENTIC-2895](https://linear.app/agenticassets/issue/AGENTIC-2895) for
   measurements and the learning log.
3. Follow the collector's [conditional guide routing](cre_collector/AGENTS.md#read-order)
   for architecture, consumer, monitor, DAUM, enrichment, scheduler, telemetry
   and notification work. Read those guides only when their boundary is in scope.

The June brokerage snapshot and dated handoffs are historical evidence. Consult
them only to resolve a specific historical discrepancy, recover a legacy path,
or work on the subsystem they document; do not use them as current source or
runtime status.

For local Firecrawl stack work, read:

1. `../../.agents/skills/firecrawl-ops/SKILL.md`
2. `../../LOCAL_DEVELOPMENT_GUIDE.md`
3. `../../docs/firecrawl-ops/references/ops-playbook.md`
4. `../../docs/firecrawl-ops/references/tools-capabilities.md`
5. `../../docs/firecrawl-ops/references/model-routing.md`

## Directory Map

```text
scripts/firecrawl-ops/
  AGENTS.md                    Agent routing, compact
  CLAUDE.md                    Compatibility pointer to AGENTS.md
  README.md                    Human guide, fuller runbook

  cre_collector/               Production CRE collector, Supabase ingestor, monitor,
                               gate, and Tier-B enrich worker
                               (cre_monitor.py, cre_gate.py, cre_enrich.py, collect.ts)
                               Full file table: `cre_collector/AGENTS.md`
  cre_scrapers/                Legacy Python probes and detail enrichment
  sql/                         Idempotent credeals schema migrations
  prometheus/                  Original Prometheus CBRE reference dataset
  tests/                       Local ops wrapper tests + OCR service tests

  firecrawl_healthcheck.sh     Local stack smoke test
  firecrawl_cli.sh             Firecrawl CLI pinned to local API
  firecrawl_request.py         Stdlib HTTP helper for saved artifacts and parse options
  firecrawl_mcp.sh             MCP wrapper pinned to local API
  set_model_profile.sh         Retired direct writer; use operator handoff
  sync_agent_skills.sh         Copies repo skills into user-level skill folders
  sync_upstream_main.sh        Safe upstream merge helper on a branch
  install_git_hooks.sh         Installs advisory git hooks

  local_firepdf_ocr.sh         Docling OCR adapter lifecycle and smoke tests
  local_firepdf_ocr_service.py Fire PDF compatible /ocr adapter
  local-firepdf-adapter.Dockerfile
  pdf_ocr_benchmark.py         PDF mode/profile benchmark runner
  pdf_ocr_profiles.json        Named OCR profile configs

  cre_pipeline.py              Legacy CRE scraper CLI
  cbre_scrape.py               Original standalone CBRE scraper
  cre_access_matrix.py         Platform access probe
  bulk_triage_runner.py        Budget-first triage workflow
  crawl_swarm.py               Batch crawl helper
  firecrawl_swarm_pipeline.py  Multi-source scrape pipeline example
  platform_access_probe.py     Web platform probe
  artificialanalysis_snapshot.py
  google_flights_scrape.py
  parse_flight_deals.py
```

## CRE Production Path

Use `cre_collector/` for current listing data. It collects public sale and
lease inventory, writes JSON artifacts, then ingests into the EQUIRE Supabase
project `fhqycqubkkrdgzswccwd`, schema `credeals`.

Core commands:

```bash
cd scripts/firecrawl-ops/cre_collector
npm run typecheck
npx tsx collect.ts --source=svn --transaction=both --max-items=6 --out=/tmp/probe.json
python3 cre_ingest.py --in /tmp/probe.json --dry-run
bash cre_status.sh               # run-health heartbeat
```

For supervised refresh and series commands, including opt-in stage overlap and
the native Windows wrapper to the shared WSL checkpoint-series runner, follow
[`cre_collector/START_HERE.md`](cre_collector/START_HERE.md) and the
[guarded tier guide](../../docs/firecrawl-ops/references/guarded-incremental-tiers.md).
These procedures define the current path and its separate source, write, and
scheduling acceptance gates; they do not claim all registered sources are
accepted. `cre_daily_update.sh` remains a legacy backstop and is not the default
supervised or scheduled route. Use it only for an explicitly approved legacy
recovery described in [`cre_collector/START_HERE.md`](cre_collector/START_HERE.md).

Change tracking (007 tables) runs through a separate observe-only path:
`collect.ts --monitor` produces a cheap enumeration artifact consumed by
`cre_monitor.py` and `cre_gate.py`, never by `cre_ingest.py`. NEVER feed a
`--monitor` artifact to `cre_ingest.py` (it is sparse and the upsert would erase
enriched prices, `raw_data`, and child rows). See
`../../docs/firecrawl-ops/references/cre-monitor-subsystem.md` for the full run
model and gotchas.

Historical all-source artifact baseline: 2026-06-12. Use fresh
`cre_validate.py` output and exact checkpoint readback for current per-source
counts and board totals. `cre_collector/START_HERE.md` owns procedures; its
dated count tables are historical snapshots.

Supabase objects live under `credeals`, not `public`:

- `cre_brokerages`
- `cre_listings`
- `cre_listing_contacts`
- `cre_listing_documents`
- `cre_listing_images`
- `cre_scrape_jobs`
- `cre_scrape_log`
- `cre_listing_events` (change ledger, 007)
- `cre_source_index` (enumeration snapshot + prior price columns, 007+009)
- `cre_enrichment_queue` (detail-render work queue, 007)
- `cre_source_baseline` (coverage health baseline, 007)
- `cre_listing_price_history` (append-only watched-field snapshots, 009; APPLIED)
- `cre_listing_contacts_archive` (contacts snapshot at retirement, 009; APPLIED)
- `cre_listing_documents_archive` (documents snapshot at retirement, 009; APPLIED)
- `cre_listing_media`, `cre_listing_links` (detail media/link capture, 011; + `*_archive`; applied to prod, ingest writes gated)
- `cre_listing_om_facts` (shared OM/PDF underwriting facts, 013; production
  writer is GetCREdata; local `om_parse.py --apply` is fail-closed)
- `cre_zip_cbsa_crosswalk` (offline ZIP->county+CBSA reference, 014; loaded 33,791 rows)
- `v_cre_enrichment_queue_pending`, `v_cre_enrichment_dead` (enrichment health, 010)
- `v_cre_listings_full`
- `v_cre_active_for_sale`
- `v_cre_active_for_lease`
- `v_cre_market_summary`
- `v_cre_recent_changes` (7-day change ledger feed, 007+005)
- `search_cre_listings(query, p_city, p_state, p_type, p_transaction)`

Document and image tables store source URLs only. Do not download public PDFs
or images into Supabase storage for the bulk collector.

## Monitor, enrichment, and automation

The collector registers **51 source keys** in `types.ts` / `collect.ts`. Live
counts, per-source status, and run-health require fresh validation/checkpoint
readback; Markdown snapshots are history. Use `cre_collector/START_HERE.md`
for procedure and AGENTIC-2902 for execution evidence. Run `bash cre_status.sh`
on macOS, or `bash cre_status.sh --scheduler external` on Ubuntu/WSL, before
quoting scheduler or last-run state; external mode does not verify a scheduler.

**Shipped architecture:**
- Observe-only monitor (007): `collect.ts --monitor` → `cre_monitor.py` only;
  never ingest monitor artifacts. Four sources return `[]` on monitor because
  `external_id` is detail-derived (`jll`, `jll-investor`, `cbre-dealflow`,
  `colliers` SalesTracker).
- Coverage gate: `cre_gate.py` wired into `cre_daily_update.sh` step [3/4]
  (`--strict` auto-downgrades to `--no-mark-missing` on partial sources).
- Tier-B enrichment: `cre_enrich.py` + `collect.ts --enrich-input` + `sql/010`
  health views. Additive by construction (never `--mark-missing` /
  `--activate-status`).
- Status activation is OPT-IN default-off in `cre_ingest.py` (`--activate-status`
  or `CRE_ACTIVATE_STATUS=1` required).
- Migrations `009` through `014` are APPLIED to prod. Phase-2 backfills
  (`cre_backfill_raw_data`, `om_classify_existing`, `cre_geo_backfill`) ran
  additively; `status` was never touched.

**Historical runtime, audited 2026-07-11:** no CRE scheduler was installed or
running on the Mac mini at that time. The 2026-07-05 launchd cutover text does
not authorize a reload or establish present scheduler state. **aa-hub is
decommissioned and must never be revived**, per canonical company AGENTS.md.
Any scheduling follows the current visible-surface approval and registry
rules; this historical note authorizes no replacement scheduler.

**Still gated for explicit go-ahead:** live status activation, consumer
board-gate deploy + widened `005`/`006` views, media backfill
(`backfill_media_from_raw_data.py`), and weekly mark-missing escalation
(`CRE_WEEKLY_MARK_MISSING=1`). `om_parse.py` is a retired local writer and must
remain fail-closed.

| Module | Role |
|---|---|
| `collect.ts` | CLI entry; orchestrates source runs, `--monitor`, `--enrich-input` |
| `types.ts` | Shared listing types and `SourceResult` contract |
| `lib/` | `config`, `scrape`, `harvest`, `parse`, `geo`, `enrich`, `broker`, `html`, `util` |
| `sources/*.ts` | Per-broker adapters (one file per source key) |
| `cre_ingest.py` | Full artifact upsert into `cre_listings` (+ children) |
| `cre_monitor.py` | Observe-only diff/events/index (007 tables) |
| `cre_gate.py` | Per-source coverage baseline and `mark_missing_safe` rollup |
| `cre_enrich.py` | Tier-B queue worker: targeted detail collect + additive re-ingest |
| `cre_daily_update.sh` | Healthcheck → full collect → gate → ingest → prune |
| `cre_status.sh` | Read-only run-health heartbeat (schedules, staleness, locks) |
| `launchd/` | macOS tier schedules (`install_launchd.sh`, `cre_run_tier.sh`) |

## Broker Status Rules

Current per-source status and counts require fresh validation and checkpoint
readback. `cre_collector/START_HERE.md` owns procedures, while
`cre_collector/BROKERAGE_STATUS_2026-06-12.md` retains a historical snapshot.
Do not restate counts here or treat legacy `cre_scrapers/config.py` active
flags as production coverage.

Durable cautions:

- Colliers has two folded sources under the `colliers` brokerage: `colliers`
  (SalesTracker investment-sale subset) and `colliers-main` (full public site
  with `main:` ids). The June 14, 2026 main-site sitemap run is historical,
  not current acceptance. Follow `cre_collector/sources/AGENTS.md` for the
  configured transport and terminal bootstrap-denial behavior; current
  main-site acceptance remains on [AGENTIC-2902](https://linear.app/agenticassets/issue/AGENTIC-2902).
- Keep daily ingest additive (`cre_daily_update.sh --no-mark-missing`) while
  Savills sale remains structurally capped (no public US commercial-sale feed).
  Use `--mark-missing` only after a clean all-source run and explicit go-ahead.

## Local Firecrawl Ops

Run from repo root unless a command says otherwise.

```bash
bash scripts/firecrawl-ops/firecrawl_healthcheck.sh
docker compose ps
```

On macOS, use OrbStack. On Windows, use Docker Desktop with Linux containers
and the WSL2 backend; run the CRE collector from its separate Ubuntu ext4
checkout. Expected local API on either host:

```text
http://localhost:3002
```

Use the wrapper for local calls:

```bash
scripts/firecrawl-ops/firecrawl_cli.sh scrape https://example.com --format markdown,links --json --pretty
scripts/firecrawl-ops/firecrawl_cli.sh parse ./report.pdf --json --pretty
scripts/firecrawl-ops/firecrawl_cli.sh search "Dallas office for sale" --limit 5 --json
```

Use `firecrawl_request.py` when an agent needs bounded HTTP crawl polling,
metrics-only output, advanced `/v2/parse` PDF options, or split saved
artifacts. Do not use CLI `crawl --wait` for agent automation.

Helper contract: `crawl --wait` and `crawl-status --wait` accept only finite
poll controls and keep each status request and sleep within the remaining
deadline. With `--metrics-only`, response and HTTP error bodies stay out of
terminal output; `--headers-file` must contain a JSON object before a
`--user-agent` overlay is applied.

```bash
scripts/firecrawl-ops/firecrawl_request.py parse ./report.pdf \
  --formats markdown,html --pdf-mode ocr --max-pages 25 --out-dir ./out/report

scripts/firecrawl-ops/firecrawl_request.py crawl https://example.com \
  --limit 1 --scrape-formats markdown,links --wait --metrics-only
```

## Model Profiles

`set_model_profile.sh` and wrapper profile flags are retired. Agents may only
request a dry-run plan and must never pass `--apply`:

```bash
scripts/firecrawl-ops/firecrawl_operator_handoff.py model --profile gateway
```

After the dry-run is reviewed, a human operator may apply the matching
attested transition. The gateway profile remains
`deepseek/deepseek-v4-flash-0731` and sets
`MODEL_NAME_STRUCTURED_OUTPUT_FALLBACK=deepseek/deepseek-v4-pro-0813` (one
bounded retry for missing, schema-invalid, or truncated structured output);
`gateway-pro` remains `deepseek/deepseek-v4-pro-0813` with no fallback.

## PDF OCR

Use the local Docling adapter for scanned, image-only, slide-style, or
layout-heavy PDFs only through a guarded plan:

```bash
# Agent-safe planning only; a human handles any attested apply.
scripts/firecrawl-ops/firecrawl_operator_handoff.py \
  ocr-adapter --profile research-page-aware
scripts/firecrawl-ops/local_firepdf_ocr.sh health
scripts/firecrawl-ops/local_firepdf_ocr.sh doctor --smoke-pdf ./report.pdf
```

Use `fast` for born-digital text PDFs first, `ocr` for scanned or image-only
files, and `pdf_ocr_benchmark.py` when quality matters.

## Sync And Branch Safety

Never push to `main`. For upstream Firecrawl sync:

```bash
scripts/firecrawl-ops/sync_upstream_main.sh
```

After editing repo skills or their source docs:

```bash
scripts/firecrawl-ops/sync_agent_skills.sh
```

Keep fork-owned ops assets in `.agents/`, `docs/firecrawl-ops/`,
`scripts/firecrawl-ops/`, `LOCAL_DEVELOPMENT_GUIDE.md`, and `AGENTS.md`.
