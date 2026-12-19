READ ~/AGENTS.md FIRST (skip if missing).

# AGENTS.md - cre_collector/

## Show the terminal dashboard when checking feeds

When starting local feed samples, give the user the exact shell command to
follow the run in a Codex terminal. From the repository root use
`./scripts/firecrawl-ops/cre-watch.command` for registered feeds or add
`--candidates` for the separate candidate board. If you run in an isolated
clone, publish with `--board` to the corresponding stable board in the user's
checkout. Quote paths with spaces. Give the user a command that points at
that board and survives clone removal. Reuse an open viewer on reruns.
Keep one publisher per board. Never commit board contents or raw artifacts.
For production cloud runs share `./scripts/firecrawl-ops/cre-watch.command --cloud`
from the repository root. It [follows the production series](README.md#watch-production-in-color).
For local checkpoint diagnostics, give the user `python3 cre_series_status.py --watch 5`
from this directory. See [Watch local feed checks](README.md#watch-local-feed-checks).

## Current-state operation

Prioritize an available, healthy pipeline. Resume from the current runtime and
task state when the local owner is settled, target and services are healthy, and
there is no unresolved write outcome. Preserve data ownership and never overlap
local writers. Hold or skip an individual failed source and continue eligible
siblings on a supported runner, reporting partial results. Verify the sole writer
and scheduled scope in [AGENTIC-6915](https://linear.app/agenticassets/issue/AGENTIC-6915)
and follow the [Linux controls](linux/AGENTS.md). Historical packets
and 900-second catch-up rules describe their specific legacy recovery path, not
normal resume. Existing executable checks still apply until the maintained
runner is simplified; do not misrepresent a documentation change as a bypass.

## Listing continuity and source absence

An individual malformed, unavailable or redirected listing should not discard
valid peers. Diagnose the actual response, hold the affected record and retain
its source evidence, continue eligible records through a tested partial path,
and report partial coverage. A source-wide denial, unsettled write or other
unresolved shared failure must not be disguised as a record-local success.

Retain existing listing fields and related contacts, documents and images when
later observations omit or replace them; preserve source and observation time
for historical values and contradictions. A complete, source-specific inventory
can show that a previously observed identity is absent; record this as a
disappearance with unknown cause, and record a later reappearance. A partial,
failed or ambiguous inventory cannot establish disappearance. Do not infer sale,
lease or withdrawal from absence alone, delete the listing, or assume a changed
URL proves a different identity.

These are required outcomes, not current guarantees. The scheduled additive
series does not automatically record every disappearance and routine refreshes
can replace prior raw data and child rows. Implement and verify the missing
paths in [AGENTIC-5337](https://linear.app/agenticassets/issue/AGENTIC-5337)
and [AGENTIC-5255](https://linear.app/agenticassets/issue/AGENTIC-5255).

> **ACTIVE production collector and ingest implementation.** The supervised
> refresh and series entrypoints are `cre_checkpoint_refresh.py` and
> `cre_checkpoint_series.py`; the Windows task wrapper and its acceptance gates
> are documented in the [guarded tier guide](../../../docs/firecrawl-ops/references/guarded-incremental-tiers.md).
> Scheduler state requires live readback. Do **not** implement daily
> collection in `../cre_scrapers/` (legacy
> Python probes/archives only).

> **Historical runtime source, 2026-07-11:** The Mac mini audit found no CRE
> launchd jobs, markers, or collector artifacts at that point in time. For
> current supervised refresh procedure, use the
> [Strict listing refresh](START_HERE.md#strict-listing-refresh) section and
> obtain current runtime/task/settlement evidence from
> [AGENTIC-6915](https://linear.app/agenticassets/issue/AGENTIC-6915). Current
> source blockers and remaining-source acceptance live on
> [AGENTIC-2902](https://linear.app/agenticassets/issue/AGENTIC-2902). The July 11
> operator runbook is historical scheduler-recovery and OM-canary context; use
> it only when that history or recovery path is in scope. For the target of unattended
> scheduled operation and its unproven acceptance cases, use the
> [operating goal](../../../docs/firecrawl-ops/references/guarded-incremental-tiers.md#unattended-operating-goal).

Multi-source CRE listing collector + Supabase ingestor. This is the
**production path** for building and refreshing the `credeals` listing
database (EQUIRE feed). It supersedes the per-broker Python scrapers in
`../cre_scrapers/` for bulk collection (`../cre_scrapers/brokers/*/scraper.py`
is **stale** for production; README/archive there is reference-only).

For a compact directory map and links to the active entrypoints, see [README.md](README.md).

## Agent routing: where to edit

| Task | Edit here (ACTIVE) | Do NOT use (STALE) |
|------|-------------------|-------------------|
| New/changed broker collect logic | `sources/<broker>.ts`, `collect.ts` | `../cre_scrapers/brokers/*/scraper.py` |
| Ingest / board upsert | `cre_ingest.py` | `../cre_pipeline.py`, `../cre_scrapers/pipeline.py` |
| Supervised refresh / series | `cre_checkpoint_refresh.py`, `cre_checkpoint_series.py`; Windows wrapper in `START_HERE.md` and the guarded tier guide | `cre_daily_update.sh` (legacy), `launchd/` (host-specific/historical), `../cre_scrapers/config.py` |
| Live counts / source status | fresh `cre_validate.py` output + checkpoint manifest | dated docs or `../cre_scrapers/config.py` `active` flags |
| Broker endpoint research notes | read `../cre_scrapers/brokers/*/README.md` | do not treat as runtime code |

Adapted from the Prometheus cloud collector reference in `../prometheus/`.
Uses source-specific public feeds and direct HTTP where configured, and the
local self-hosted Firecrawl API where required. No hosted Firecrawl API key is
required for the collector.

## Live counts and run-health (agents)

No Markdown file is a live-count source. For live operating claims such as
scheduler state or index size, use current runtime/scheduler observations and
artifact readback. For listing counts, use a current `cre_validate.py` result or
generation-exact checkpoint readback; saved results support only their recorded
time and scope. When reporting tests, include the exact command and output,
candidate SHA, code/input/dependency bindings, and scope. Reuse unchanged,
hash-bound results only within their declared scope and freshness limits; rerun
when relevant changes, failures, or unresolved risks invalidate prior proof, or
required final-candidate checks remain. Never present an older result as a new
candidate pass.

For independent captures, use a new output directory for every observation, even
of the same build; reuse capture code, never frozen output paths. Follow the
[capture evidence rules](../../../docs/firecrawl-ops/references/development-and-runtime-checkouts.md#independent-verification-captures).

New source attempts make retained rejected artifacts private and record
`rejected_artifact_sha256` beside the existing `rejected_artifact` path. No
output means no digest. Older records may lack this field; a later hash cannot
retroactively attest their original bytes or reconstruct missing HTTP bodies.

## Architecture and ownership map

`collect.ts` dispatches source adapters in `sources/`. Each adapter owns its
source-specific enumeration and detail qualification; shared fetch, parsing and
bounded context helpers live in `lib/`. Enumeration identifies candidates; detail
collection can enrich or reject them. Neither an observed candidate nor retained
source context alone establishes a canonical listing or complete coverage.

Supervised refresh and series entrypoints own operational checkpoints, receipts,
locks and recovery. `source_evidence/` owns private acquisition observations,
planning and admitted evidence append, with its own custody and replay contracts;
it does not own canonical ingest. `document_text/` converts caller-supplied local
files and reports extraction outcomes, while the source-evidence bridge owns
bounded document acquisition and sealing. The canonical path remains validation
and source/aggregate admission followed by `cre_ingest.py` and exact readback.
Monitor artifacts are sparse and follow their separate observe-only path, never
canonical ingest. Each module's scoped instructions and README own its details.
This map describes code boundaries, not deployment or production acceptance.

`reporting/partial_qualification.py` owns shared source-bound partial
qualification and readback comparisons; `reporting/source_health.py` projects
source-health receipts. Keep new reusable modules in an owned folder. The root
layout baseline in `tests/fixtures/collector-root-layout.json` records existing
legacy modules and explicitly classified entrypoints; remove moved modules
from it and add a root entrypoint only when it is a genuine direct CLI. Run
`tests/test_reporting_architecture.py` for the dependency and layout rules.

## Read order

For collector execution or test work on a fresh machine or clone, follow
[`SETUP.md`](SETUP.md) before collection or testing. Run collector suites only
from the standalone `git clone --no-hardlinks` described in its
[isolated verification recipe](SETUP.md#isolated-verification). Documentation-only
work needs no environment setup or provider smoke.

Normally run full CPU-heavy suites one carrier at a time while the live guarded
pipeline is idle. An urgent single carrier may run during a healthy live
pipeline with explicit one-CPU affinity, lowest practical priority, measured
host CPU headroom, and immediate suspension of the owned QA process tree on
sustained pressure. Affinity and low scheduling priority alone do not prevent
an absolute host-wide CPU guard from stopping the pipeline. Preserve logs and
treat an interrupted test as incomplete until verified or rerun.

The supervised refresh path is `collect.ts` and the relevant `sources/` adapter
→ artifact validation → source coverage gate and ingest dry run → aggregate
coverage gate → admitted `cre_ingest.py` write → generation-exact validation
readback. Some admission paths require an additional sealed dry run.
`cre_checkpoint_refresh.py` coordinates these stages; pipeline mode can overlap
collection with serial, separately gated writes. This map describes code flow,
not source acceptance or permission to run it. Use `START_HERE.md` for the
procedure and gates, `sources/AGENTS.md` for adapter contracts,
`lib/AGENTS.md` for shared primitives, and `tests/AGENTS.md` for test boundaries.

1. Use the applicable current procedure in [`START_HERE.md`](START_HERE.md); for
   refresh work, start with [Strict listing refresh](START_HERE.md#strict-listing-refresh).
   Read [bounded resource recovery](START_HERE.md#bounded-resource-recovery) and
   [freshness evidence SLO](START_HERE.md#freshness-evidence-slo) only when those
   procedures are relevant. Its [Operational Recovery](START_HERE.md#operational-recovery)
   section is gated Mac-tier recovery guidance; consult it only for that host
   path and use current host and task evidence before acting.
2. Read this file for collector, ingest, data-ownership and lifecycle contracts.
   For source work, read [`sources/AGENTS.md`](sources/AGENTS.md) and the
   affected source contract. Read `lib/AGENTS.md` or `tests/AGENTS.md` only when
   changing those modules.
3. For brokerage coverage or website variation, follow the
   [completion playbook](../../../docs/firecrawl-ops/references/cre-brokerage-completion-playbook.md),
   especially its [current-blocker path](../../../docs/firecrawl-ops/references/cre-brokerage-completion-playbook.md#choose-the-next-step-from-the-current-blocker)
   and [listing-fidelity standard](../../../docs/firecrawl-ops/references/cre-brokerage-completion-playbook.md#comprehensive-listing-fidelity).
   Use the [`cre-source-investigation` skill](../../../.agents/skills/cre-source-investigation/SKILL.md)
   to investigate failed, stale or incomplete feeds, including changed URLs and
   the gap between source observations and actual database readback.
4. Read the current owning Linear records for nontrivial work:
   [AGENTIC-2902](https://linear.app/agenticassets/issue/AGENTIC-2902) owns source
   blockers and remaining-source acceptance; [AGENTIC-6915](https://linear.app/agenticassets/issue/AGENTIC-6915)
   owns current runtime/task pins and operation settlement. Use
   [AGENTIC-2895](https://linear.app/agenticassets/issue/AGENTIC-2895) for the
   parent plan, measurements and learning log; reuse its existing experiment
   and acceptance children.
5. Use subsystem guides only when relevant:

   | Work area | Guide |
   | --- | --- |
   | Collector architecture or EQUIRE consumption | [CRE system design](../../../docs/firecrawl-ops/references/cre-intelligence-system-design.md); [EQUIRE consumer API](../../../docs/firecrawl-ops/references/cre-equire-consumer-api.md) |
   | Monitor or gate work | [Monitor subsystem](../../../docs/firecrawl-ops/references/cre-monitor-subsystem.md); [historical first-apply handoff](HANDOFF_MONITOR_FIRST_APPLY_2026-06-13.md) only for that legacy history |
   | DAUM partial acceptance | [DAUM verified subset](../../../docs/firecrawl-ops/references/daum-verified-subset.md); a subset never proves complete brokerage coverage |
   | Private acquisition evidence and extracted listing-document text | [`source_evidence/AGENTS.md`](source_evidence/AGENTS.md), [`source_evidence/README.md`](source_evidence/README.md); local conversion: [`document_text/AGENTS.md`](document_text/AGENTS.md) |
   | Throughput or matched measurements | [CRE performance telemetry](../../../docs/firecrawl-ops/references/cre-performance-telemetry.md); distinguish staged from verified counts and use AGENTIC-2895, not an issue per run |
   | Enrichment worker or legacy Mac tiers | [Historical enrichment worker design](ENRICHMENT_WORKER_DESIGN_2026-06-15.md); [`launchd/AGENTS.md`](launchd/AGENTS.md) for that host path |
   | Cloud scheduling and handoff | [Linux controls](linux/AGENTS.md) and [production verification](https://linear.app/agenticassets/issue/AGENTIC-6915) |
   | Historical Windows scheduling | [Guarded tier guide](../../../docs/firecrawl-ops/references/guarded-incremental-tiers.md#windows-task-scheduler-installation-and-acceptance) and AGENTIC-3752 history |
   | CRE notifications | [`slack-setup.md`](slack-setup.md) for the private webhook and delivery checks; root Docker `.env` does not configure native Windows task notifications |
   | Host/platform history | [June hosting options](../../../docs/firecrawl-ops/references/cre-cloud-hosting-options-2026-06-14.md), a historical decision aid |
   | Phase-2 status-activation history | [Phase-2 board impact](../../../docs/firecrawl-ops/references/cre-phase2-board-impact-2026-06-13.md) |

   Read other architecture, consumer, or host guides only when that boundary is
   in scope.

`BROKERAGE_STATUS_2026-06-12.md` and dated handoffs are historical evidence.
Consult them only for a specific historical discrepancy, legacy recovery, or
the subsystem they document; use current START_HERE procedures and Linear
evidence for present operation and source status.

## Standing execution priorities

Use the [parallel-work and throughput instructions](../../../docs/firecrawl-ops/references/cre-performance-telemetry.md#standing-parallel-work-and-throughput-instructions)
on every substantial CRE phase: delegate independent work, test in parallel,
keep collection moving while database units run, and avoid repeating verified
work. Investigate shared provider/adapter families before writing brokerage-only
fixes; follow `sources/AGENTS.md` for the scope and regression checks.
For delegated work, use Sol at medium reasoning and Luna at high or extra-high
for smaller bounded tasks, unless the user explicitly chooses another setting.
After major code phases, use the repository's
[thermo-nuclear code-quality review](../../../.agents/skills/thermo-nuclear-code-quality-review/SKILL.md)
and resolve confirmed findings before shipping.

## Files

| File / dir | Purpose |
|------------|---------|
| `collect.ts` | Orchestrator: 51 sources, CLI, broker merge, artifact write |
| `types.ts` | Shared listing vocabulary + `SourceResult` (`truncated?`, etc.) |
| `sources/` | Per-broker adapters - see `sources/AGENTS.md` |
| `lib/` | Shared scrape/config/util - see `lib/AGENTS.md` |
| `reporting/` | Source-bound partial qualification and source-health receipt projection; no write admission |
| `scheduling/` | Fresh-generation source ordering after an exactly settled deadline; never changes source scope or authorizes writes |
| `source_evidence/` | Private append-only capture planning, admitted append and text search; no canonical listing, lifecycle, normalized fact or OM-fact writes |
| `document_text/` | Pinned local AnyDoc adapter with explicit extraction/OCR-needed/failure artifacts; no automatic download or hosted upload |
| `cre_ingest.py` | Collector JSON → `credeals` upsert (stdlib + psql) |
| `cre_document_boilerplate.py` | Host-scoped site-boilerplate rules as one SQL predicate; `cre_ingest.py` and `cre_validate.py` leave matching documents out of the child-loss `documents` count. Mirrors `lib/document-boilerplate.ts` through `tests/fixtures/document_boilerplate_rules.json` (which records where the two read a URL differently: the SQL does not normalize); PG17 proof in `tests/run_document_boilerplate_guard_postgres_contract.py` |
| `cre_image_transition_log.py` | Shared stable-file/hash mechanics for post-commit image receipts; no source qualification policy |
| `cre_colliers_image_transition.py` | Existing Colliers-main seven-field-bound image receipt and source-specific qualification |
| `cre_transwestern_image_roles.py` | Validate Transwestern raw role evidence against final staged images |
| `cre_transwestern_image_sql.py` | Transwestern in-transaction prior-image checks/projection and full image-state digest query |
| `cre_transwestern_image_outcome.py` | Validate the eight-field-bound Transwestern receipt, raw reports and image-state readback |
| `cre_monitor.py` | Observe-only diff/event runner (007 tables); never writes `status`/`deleted_at`; enqueues new/changed into `cre_enrichment_queue` |
| `cre_gate.py` | Per-source coverage gate (`cre_source_baseline`); emits `mark_missing_safe` rollup |
| `cre_enrich.py` | Tier-B queue worker: claims a batch from `cre_enrichment_queue`, runs `collect.ts --enrich-input` (targeted detail), re-ingests additively (`cre_ingest.py --in`), deletes done rows. Additive by construction (never `--mark-missing`/`--activate-status`); URL-matched, id-keyed completion; pure builders + thin `run()`. Manual recovery may use `--source SOURCE_KEY` for an exact queue-claim filter: only that source can be claimed, retried, or have attempts incremented. Draft guarded runs bind fixed private output paths in their existing receipt; direct runs use unique private directories. See `source_evidence/AGENTS.md` for local custody, separate from database retention. Requires separate production acceptance. |
| `cre_daily_update.sh` | Legacy monolithic backstop: healthcheck → full collect → gate [3/4] → ingest → prune `out/daily/` artifacts; not the default supervised or scheduled route |
| `cre_status.sh` | Read-only run-health heartbeat: launchd state, per-tier staleness vs cadence, last-run verdict (from `out/daily/last_run_<tier>.json`), last-ingest counts, checkout branch/HEAD/dirty state, per-tier rendered-plist drift, `out/` footprint + lock state (hung/stale), stack/env/TCC. Exits nonzero if unhealthy. `--full-health` runs the full healthcheck; `--expected-sha <commit>` enforces the clean deployment identity gate |
| `cre_code_handoff.py`, `cre_code_restoration_evidence.py`, `cre_code_restoration_successor.py` | Reviewed code handoff and finite held-task restoration. Restoration preserves failed-A provenance, binds the one-time catch-up decision/current fleet, and separates maintenance release from scheduled execution. After release-start, failures are observation-only; an active scheduled owner needs an authentic native/WSL/Linux/control/authority join. See the development/runtime checkout guide. |
| `cre_setup.sh` | One-command preflight + bootstrap for a fresh clone (toolchain, deps, env, optional network smoke); run first. See `SETUP.md` |
| `cre_validate.py` | Post-ingest Supabase validation (`npm run validate:supabase`); not in daily script |
| `cre_repair_colliers_derived_psf.py` | One-row, exact-generation repair for the 2026-09-10 Colliers derived-PSF regression. Read-only by default; apply requires the canonical filesystem and database lifecycle locks, a rollback-proved transaction, and owner-only pre/post/rollback evidence. |
| `cre_repair_jll_images.py` | Dedicated exact-manifest JLL malformed image-reference repair and restoration. Default read-only; [operator guide](../../../docs/firecrawl-ops/references/jll-image-reference-repair.md) covers private evidence, transaction checks and recovery. |
| `backfill_media_from_raw_data.py` | One-time additive lift of media/docs already stranded in `raw_data` into `cre_listing_media`/`cre_listing_links`/`cre_listing_documents`; `--dry-run` default, `--apply` gated on go-ahead; `011` DDL now applied 2026-06-15 (only the media backfill RUN remains gated). See `HANDOFF_MEDIA_CAPTURE_2026-06-15.md` |
| `cre_parse.py` | Python mirror of `lib/parse.ts`: shared CRE text parsers (price/sqft/cap-rate/address). Imported by `cre_ingest.py` and the raw_data backfill; verifiably identical to the TS side via a shared golden test-vector table |
| `cre_geo.py` | Offline ZIP->county+CBSA crosswalk resolver (`data/zip_cbsa_crosswalk.csv`). `ZipCbsaCrosswalk` + `derive_geo()`; used by `cre_geo_backfill.py` and by `cre_ingest.py` for every staged row. Pure, stdlib-only, no network |
| `cre_backfill_raw_data.py` | One-time additive/idempotent Class-1 scalar backfill from `raw_data` into `cre_listings` (canonical_url + institutional cols). `--dry-run` default, `--apply` gated; APPLIED 2026-06-15 (canonical_url 0->87,324, 0 decode failures). Never touches `status`/`deleted_at` |
| `cre_geo_backfill.py` | Additive/idempotent geo derivation (county/cbsa/geo_source) for existing rows via `cre_geo`. `--dry-run` default, `--apply` gated; APPLIED 2026-06-15 (85,618 of 87,328 rows) |
| `om_classify_existing.py` | One-time additive re-classification of `doc_type='brochure'` rows into flyer/floor_plan/om/financials. `--dry-run` default; APPLIED 2026-06-15 (14,087 of 70,414 upgraded). Upgrade-only, never downgrades |
| `om_url_resolver.py` | Resolves viewer-wrapped / non-`.pdf` brochure URLs (Buildout iframe, DocumentCloud, etc.) to the real `.pdf` document URL for parser regression coverage |
| `om_parse.py` | Retired Firecrawl OM writer. Pure extractors and dry-run artifacts remain for regression coverage; `--apply` exits `78`. GetCREdata is the sole production OM extraction writer, and (AGENTIC-5136) the migration home for `cre_listing_om_facts` and `cre_listing_om_facts_archive`: Firecrawl only acknowledges that move, authors no om_facts DDL, and `cre_ingest.py` no longer writes the table. `sql/013` created the tables and `sql/015` is superseded. |
| `run_colliers_main_full.sh` | Resumable colliers-main batch driver (~15,896 URLs) |
| `launchd/` | Legacy macOS tier templates and installer (`*.plist.template`, `install_launchd.sh`); scheduler state is host-local and must be freshly verified - see `launchd/AGENTS.md` |
| `linux/` | Linux VPS checkpoint-series launcher, systemd unit renderer and data-age check. Activation and sole-writer gates in `linux/AGENTS.md` |
| `tests/` | pytest contracts - see `tests/AGENTS.md` |
| `SETUP.md` | Fresh-clone setup runbook for macOS and Ubuntu/WSL2: `cre_setup.sh`, env, macOS launchd generator |
| `START_HERE.md` | Current procedures and new-session runbook |
| `BROKERAGE_STATUS_2026-06-12.md` | Historical per-broker coverage snapshot |
| `HANDOFF_COLLIERS_MAIN_2026-06-13.md` | colliers-main full detail run handoff |
| `HANDOFF_MONITOR_FIRST_APPLY_2026-06-13.md` | Monitor hardening, module split, first `--apply` seed |
| `archive/SECURITY_REVIEW_2026-06-14.md` | Branch security review: verdict, the `standard_conforming_strings` pin fix, deferred base-table REVOKE |
| `ENRICHMENT_WORKER_DESIGN_2026-06-15.md` | Tier-B enrichment-queue worker + cadence restructure (monitor 2x/day, enrich every 4h, weekly additive full backstop, daily retained for rollback). Implemented in code; live scheduler recovery remains gated. |
| `HANDOFF_MEDIA_CAPTURE_2026-06-15.md` | Capture all videos/links/docs/images + full markdown + stranded structured fields. Generic harvester (`lib/harvest.ts`), richer scrape formats, NEW `cre_listing_media`/`cre_listing_links` tables (`sql/011`), Buildout-iframe Tier-B detail for lee/svn, raw_data backfill. BUILT + verified in code; live apply GATED |
| `PHASE2_DATA_LIFT_CONTRACT_2026-06-15.md` | Phase-2 data-lift implementation contract: the spec the `011`-`014` DDL, the backfills, and the `cre_parse`/`cre_geo`/`om_*` modules implement |
| `archive/HANDOFF_DATA_LIFT_2026-06-15.md` | Phase-2 data-lift handoff: what shipped (DDL, three additive backfills, OM-parse tier), the prod apply log, and test counts |
| `RAW_DATA_GAP_CLASSIFICATION_2026-06-15.md` | Which structured fields/media/docs are stranded in `raw_data`, plus the document-corpus audit that scopes the backfills |
| `archive/CRE_LISTINGS_COLUMN_COVERAGE_2026-06-15.md` | Historical per-column fill-rate snapshot for `cre_listings`; the tracked summary JSON is in `reports/` |
| `FRESHNESS_HISTORY_REVIEW_2026-06-15.md` | Freshness/accuracy/historic-retention review (the H/M/L findings behind `009` and the ingest-written price history) |
| `archive/2026-06-15-collector-workstream-ideas.md` | Historical ideas only; current work and decisions are tracked in [Linear](https://linear.app/agenticassets/project/firecrawl-ops-and-automation-f13a738a83bf) |
| `data/` | Geo crosswalk reference (`zip_cbsa_crosswalk.csv` consumed by `cre_geo.py`) + `build_zip_cbsa_crosswalk.py` builder and `README.md` |
| `reports/` | Historical coverage summary JSON; see `archive/CRE_LISTINGS_COLUMN_COVERAGE_2026-06-15.md` |
| `workflows/` | Historical Workflow scripts; `cre_enrichment_worker.workflow.js` preserves build/test/review provenance and refuses database or scheduler cutover |
| `archive/` | Dated buildout history (see `archive/README.md`) |
| `../../../docs/firecrawl-ops/references/cre-intelligence-system-design.md` | Architecture + go-forward plan (§14) |
| `../../../docs/firecrawl-ops/references/cre-monitor-subsystem.md` | Monitor run model and operational gotchas |
| `../../../docs/firecrawl-ops/references/cre-equire-consumer-api.md` | How EQUIRE reads the data |
| `../../../docs/firecrawl-ops/references/cre-brokerage-completion-playbook.md` | Brokerage upgrade process |
| `../../../docs/firecrawl-ops/references/cre-cloud-hosting-options-2026-06-14.md` | Where to run the pipeline (cloud vs Mac mini): platform comparison, anti-bot IP risk, recommendation (decision aid, not actioned) |
| `out/` | Run artifacts (gitignored) |

## Quick start

```bash
cd scripts/firecrawl-ops/cre_collector
bash cre_setup.sh                # fresh clone: preflight + bootstrap (deps, checks, smoke). See SETUP.md
npm run typecheck                # TypeScript validation
bash cre_status.sh               # macOS scheduler/artifact preflight
# Ubuntu/WSL: use bash cre_status.sh --scheduler external instead.
```

Setup's default smoke is a bounded public Interra inventory GET followed by
database-free dry-run ingestion; it is not an offline or full-refresh test.
Run Python and TypeScript suites only in a genuine standalone
`git clone --no-hardlinks`, following
[SETUP's isolated verification recipe](SETUP.md#isolated-verification).
Use [START_HERE](START_HERE.md) for the supervised checkpoint path; raw
`--source=all` and the legacy daily script are not routine setup checks.

## collect.ts

Flags: `--source=all|csv` `--transaction=sale|lease|both` (default `both`)
`--max-items` (0 = unlimited) `--page-cap` (full mode default 0 = unlimited; monitor default 60; set a positive limit for diagnostics)
`--concurrency` (1–6, default 3) `--out=path` `--monitor` (enumeration-only pass)
`--enrich-input` (targeted detail enrichment from `cre_enrich.py` queue batch).

Env: `FIRECRAWL_API_URL` (default `http://localhost:3002`);
`FIRECRAWL_API_KEY` (optional; defaults to `local-self-hosted` when unset).

**51 source keys** (sale/lease support, methods, monitor matrix, Buildout rules,
`external_id` gotchas, per-source env vars): `sources/AGENTS.md`. Obtain current
row counts from a fresh validator or exact checkpoint readback. The matrices in
`START_HERE.md` and `BROKERAGE_STATUS_2026-06-12.md` are dated history.

**`--page-cap`** bounds pagination on `jll`, `cbre-dealflow`, `colliers`
(SalesTracker), and `nai-global` (page count times feed page size). A value of
`0` removes this configured cap; each adapter must still stop on its
source-defined exhaustion or report a failure/incomplete result on repeated
pages, missing progress or malformed responses. Other source-specific limits
and the pipeline work deadline still apply. A partial result is never evidence
of whole-source coverage or permission to retire absent records.

The Windows series installer and launcher accept `-PageCap 0`; the series launcher
default is 0. Deploy the reviewed launcher before registering a task
with this option, so both current and selected launcher metadata accept it.
This option is code capability only: production uses unlimited mode only after
the reviewed code and task/default configuration are deployed and read back.
The cap does not govern API-paginated or sitemap-driven sources such as
`cushman-wakefield`, `transwestern`, `marcus-millichap`, `colliers-main`
and Buildout.

**Scrape primitives** (`scrapeJson`, `brokerRef`, `pmap`, `prune`): `lib/AGENTS.md`.

## cre_ingest.py

For common source-field qualification and atomic value/provenance updates,
read [`source_fields/AGENTS.md`](source_fields/AGENTS.md) and its README before
changing field mappings, conflict resolution or freshness behavior.

Maps collector JSON to `credeals.cre_listings` (+ contacts/documents/images
children, + `cre_scrape_jobs` row per brokerage). Stdlib only; talks to Postgres
via psql (`PSQL_BIN`, else `/opt/homebrew/opt/libpq/bin/psql`,
`/usr/local/opt/libpq/bin/psql`, then `PATH`). Document and image child rows
store external URLs only.

Credentials: reads `POSTGRES_URL_NON_POOLING` (preferred) or `POSTGRES_URL`.
Discovery order: `--env-file` flag, then `CRE_ENV_FILE` env var, then the
`~/Documents/GitHub/agentic-assets/dynamically-display-cre-listing-data/.env.local`
default (fallback `~/Documents/GitHub/agentic-assets/CRE_EQUIRE/.env.local`).
Set `CRE_ENV_FILE` on any machine where the EQUIRE repo is not at the default
`~/Documents` path (production Mac mini uses `~/.config/cre/equire.env` via
launchd). `cre_monitor.py` and `cre_gate.py` import the same loader.
Live runs print only the env file path, never the URL.

Key behavior:
- Dedup key `(brokerage_id, external_id)`; sub-sources fold into the parent
  brokerage with prefixed ids (`dealflow:`, `investor:`, `main:`). Missing ids get
  `url:<sha1-16>` from the listing URL; Buildout (`svn`, `lee-associates`)
  prefers URL `propertyId` with `-sale`/`-lease` stripped first. Buildout source definitions live in `sources/buildout-registry.ts` and the
  existing `BUILDOUT_SOURCE_INVENTORY_OPTS` in `sources/buildout.ts`.
- Sale + lease passes merge to `transaction_type='sale_or_lease'`.
- Provider cards without a canonical listing URL are not written to
  `cre_listings`. Complete CBRE Deal Flow and Colliers SalesTracker snapshots
  persist them as explicitly provisional `cre_source_index` rows under
  source-specific namespaces and watermarks. Colliers canonical ProjectIds are
  one-to-one and never merge, including identical duplicates.
- `cap_rate` stored as a decimal fraction (e.g. `0.065`); `norm_cap_rate` drops
  non-numeric, `<= 0`, percent inputs `>= 30`, `>= 0.5`, and fractions below
  `MIN_PLAUSIBLE_CAP_RATE` (`0.02`, so a raw M&M `1` or `1.00%` never lands);
  the backfill shares the function. Upsert uses
  `COALESCE` so a null new cap rate keeps the existing DB value. Price columns
  (`sale_price_usd`, `sale_price_per_sf`, `lease_rate_min`, `lease_rate_max`)
  also COALESCE-keep: a transient parse miss does not blank a previously-good
  numeric price. Prior price/SF must remain in `(0, 10000]` and prior lease
  rates in `(0, 500]`, matching their existing forward-normalization bounds.
- **Forward geo:** `to_row` stages `county`/`cbsa_code`/`cbsa_name`/`geo_source`
  from `cre_geo.derive_geo` (source county, then ZIP, then lat/lng; none for an
  explicit non-US country); `merge_rows` re-derives on the merged row. The
  institutional UPDATE writes them keep-wins (the backfill's rule; CBSA code and
  name only as a pair), so a stored value is never overwritten and a later ZIP
  correction does not re-derive. `market` is not derived. A source county is
  stored as `"<County>, <ST>"` (the crosswalk form EQUIRE's county filter
  matches) only when the ZIP resolves to that county in the listing's state;
  otherwise verbatim. `cre_validate.py` `quality_by_source` reports `geo_inputs_without_cbsa`
  and `geo_inputs_underived` (report-only).
- **Partial inserts:** Deal Flow and Colliers use the stored ZIP. NAI and
  Lyon use the location admitted by their source-specific checks. These paths
  derive geography only for eligible new parents and verify it on readback.
  They leave prior geography intact. A missing CBSA can be valid outside a
  metro area. Historical corrections are a separate operation (AGENTIC-5133).
- **NAI partial history (AGENTIC-4284):** Keep prior raw observations in
  PostgreSQL. The identity probe hashes the full original and expected
  appended JSONB, repeats the check under lock and verifies the result on
  readback. Never copy growing history into the shared admission request.
  An `identity_probe_too_large` hold retains private evidence before a write.
  Check the bound receipt and repair that source while peers continue.
- **Coordinate guard:** before geo derives, `guard_row_coordinates` drops lat/lng
  on a provider default pin (`cre_geo.PLACEHOLDER_POINTS`) or in another state
  (nearest centroid within 50 km is elsewhere, none of the listing's state is,
  and the ZIP does not agree with the point). The pair and reason ride
  `extra_facts.coordinates_rejected`; `raw_data` keeps the source values. The
  upsert keeps a stored lat/lng when the new one is null, so legacy rows need a
  repair; `coordinate_conflicts` in `cre_validate.py` (full profile) counts them
  with the same rule.
- **Source controls are source facts.** New Avison public-feed rows carry
  `avison-public-facts-retention/v2`: retain reported asking values, prose and
  original controls without inferring currency, unit, publisher UI visibility or
  source authentication. Prior `avison-asking-price-v1` rows keep their legacy
  projection and replay behavior. A later legacy input cannot erase a
  prior v2 source: the locked upsert retains prior and current prose, uses
  additive children, and stores the prior source as a bounded inert JSON string
  with its prior listing clock. If the snapshot exceeds its bound, retain the
  prior raw object and mark the transition incomplete. JLL retains its separate
  withholding boundary. Do not borrow another brokerage's marker or promote
  failed detail as fresh.
- Upsert sets `status='active'`, resurrects soft-deleted rows (`deleted_at=NULL`),
  but only resets status to `'active'` when the prior status was `'inactive'` (a
  mark-missing soft-delete); a real terminal (`sold`/`leased`/`off_market`) that
  flickered back into a feed keeps its prior status label. Wholesale-replaces
  contacts/documents/images **unless**
  `jsonb_path_exists(raw_data, '$.**.detailError')` (preserves children on
  transient detail failures). For an existing Buildout listing, an empty staged
  contact set also preserves prior contacts; those contacts have unverified
  current freshness. Nonempty contact sets retain the existing replacement and
  first-contact primary behavior; document and image refresh is unchanged.
- **Bulk lifecycle locking:** every generated ingest transaction takes exactly
  one transaction-wide lifecycle advisory lock, then locks existing source-index
  rows before listing rows in deterministic order. Never add one transaction
  advisory lock per listing identity: high-volume sources exhaust PostgreSQL's
  shared lock table before mutation. The global lock also serializes the bounded
  reviewed reconciliation path; unique identity constraints serialize new-row
  conflicts.
- **Transwestern image transition:** the source-specific
  opt-in path binds one strict-fresh full-source artifact, generation/start,
  database target, ingest attempt and clean collector code SHA. Its single
  ingest transaction snapshots prior image rows, preserves each protected
  URL occurrence and multiplicity, and permits only source-proved role changes
  plus narrow established template/tile exclusions. Primary selection prefers
  a retained current feed/gallery witness, otherwise keeps the prior primary
  only if that exact image remains; absence of a witness does not invent one.
  The receipt is emitted only after `COMMIT` and carries a full physical image
  count/digest for subsequent readback. This exception applies only to
  Transwestern's image-count comparison: the normal full-14 validation queries
  and all other quality/source/lifecycle guards remain in force. Code merge
  and isolated QA do not establish runtime promotion or full-source production
  acceptance; use the current evidence on
  [AGENTIC-4576](https://linear.app/agenticassets/issue/AGENTIC-4576).
- **Protected lifecycle reconciliation:** use the optional finite four-parent
  JLL Investor contract in the [lifecycle runbook](../../../docs/firecrawl-ops/references/cre-listing-lifecycle-runbook.md#optional-four-parent-jll-investor-protection).
  Its context is part of the exact plan hash and must never be ignored or
  downgraded. Compare all protected objects and catalog before job DML, and
  finalize the two actions and job in one transaction. Ordinary multi-batch
  reconciliation retains its existing behavior. A stale preimage or uncertain
  commit requires read-only diagnosis, not blind replay or a replacement runner.
- **Dead-owner recovery:** an exited PID never makes an armed recovery fence
  safe to clear. Follow [lock authority and recovery](LOCK_AUTHORITY_RECOVERY.md)
  for the explicit known-settled operator procedure. Reconcile database and
  remote outcomes, prove descendant settlement, and bind the exact filesystem
  state before recovery; preserve its forensic evidence and persistent authority
  inode. Recovery does not retry an apply or certify source freshness.
- **Newmark generic detail is sparse.** Generic JSON-LD enrichment sets
  `preserveChildCollections` for Newmark so existing children are not erased;
  separately observed new child records remain eligible for additive insertion.
  Empty generic output remains unadmitted. This does not establish source or
  queue acceptance, inventory freshness, lifecycle authority, or a prior-history archive.
  A new parent from generic or published Newmark detail stores its detail without inventing
  an inventory observation or clock; a later admitted inventory may add both.
  The guarded Newmark-only batch-one worker can additionally retain a
  source-bound property-page observation and add contacts when a unique URL and
  exact single non-unit native address match. Existing prose and populated
  contact fields remain unchanged. The ingest transaction rechecks the full
  brokerage URL association and the exact queue claim generation under the
  lifecycle lock. Early collection and rejection outcomes update only that
  generation; superseded claims are left untouched. A bound explicit rollback
  plus zero-job check permits retry; missing/invalid outcomes or uncertain
  queue disposition retain the recovery fence. This is not inventory
  freshness or lifecycle authority, and unsupported or ambiguous pages remain
  held.
- **Status activation is OPT-IN and default-OFF.** Source-derived statuses are
  suppressed unless `--activate-status` is passed on the CLI or
  `CRE_ACTIVATE_STATUS=1` is set in the environment. New helpers:
  `_status_activation_enabled()` and `apply_status_activation_gate()`. When off,
  the upsert inserts `COALESCE->'active'` and the activation UPDATE is a no-op.
  Do NOT assume status activation fires on the next daily/manual full ingest;
  it requires the explicit flag plus consumer-side gate deploy first.
- **Ingest-written value history (2026-06-15, applied to prod):**
  `build_sql()` now captures a `_prior_vals` temp table of watched fields BEFORE
  the upsert, then writes one row to `cre_listing_price_history` per listing
  where a watched field (`sale_price_usd`, `sale_price_per_sf`, `lease_rate_min`,
  `lease_rate_max`, `status`, `cap_rate`) IS DISTINCT FROM its prior value.
  First-ever inserts produce no history row (history starts at the first CHANGE).
  The INSERT is existence-guarded via `to_regclass` (no-op if `009` is absent).
  Dry-run emits the plain unguarded INSERT so tests can assert the shape.
- **Contacts + documents archived at retirement (2026-06-15, applied to prod):**
  When `--mark-missing` fires, the soft-delete block first captures retired rows
  in a `_retired` temp table (with `prior_status`), then runs the UPDATE, then
  INSERTs one `cre_listing_events` row per retired listing with
  `event_type='disappeared'` / `source_value='mark_missing'`, and then (guarded)
  snapshots the retired listings' final contacts and documents into
  `cre_listing_contacts_archive` and `cre_listing_documents_archive`. Images are
  excluded (high volume, low historical value). These tables have no FK to
  `cre_listings` so they survive a future hard delete of the source row.
- **`--mark-missing`: soft-deletes unseen rows (`status='inactive'`,
  `deleted_at=now()`).** Per brokerage, only when every source pass for that
  brokerage ran error-free, the brokerage staged at least one row and
  `>= --mark-missing-floor` (default 100; a floor of 0 never lets an empty pass
  reconcile), and
  **folded coverage is count-aware and complete**: every folded key (e.g. `cbre` +
  `cbre-dealflow`, `jll` + `jll-investor`, `colliers` + `colliers-main`) must
  appear in the artifact AND have a nonzero `listingsCollected` count
  (`discovered_by_source_key` dict built from `source_entries`). Singletons still
  short-circuit on `len(known_keys) == 1`. Every source key of the brokerage
  must also pass `strict_full_source_scope()` in every input that carries it
  (mode `full`, `transactions == ["sale","lease"]`, no `maxItemsPerSource`,
  per-pass count parity), so sale-only, capped or undercounted artifacts and
  hand-edited copies are refused. Split sale-only and lease-only artifacts are
  refused too, even when passed together, because each input must carry both
  passes. The production `--transaction=both --max-items=0` artifact satisfies
  it. The staged-row and floor checks count the whole brokerage, not each
  source key: a folded key that stages no listing rows (for example an
  inventory-only `cbre-dealflow` pass) does not block its brokerage when a
  sibling key stages rows and the folded `listingsCollected` count is nonzero.
  Every refused brokerage and its reasons are printed to stderr, and also go
  in its `_jobmeta` note when it has a job row; a brokerage that staged,
  discovered and errored nothing has no job row unless it has an
  inventory-only scope.
  Never use on partial/subset runs.
- **Staged value domains:** before COPY, `clear_out_of_domain_stage_values()`
  clears a value in a `STAGE_VALUE_DOMAINS` column that the database would
  reject (a fraction in an integer column, an int4 overflow, a non-finite
  number, a value outside a numeric CHECK bound) to NULL, keeps the row and its
  other fields, never rounds, and prints one per-source warning count to
  stderr. `merge_rows` never lets such a value from one pass shadow a valid
  value for the same listing from the other pass, in either order. The source
  value stays in `raw_data` and the COALESCE upsert keeps a stored value.
  `STAGE_VALUE_DOMAINS` is the one table of those types and bounds;
  `tests/test_ingest_stage_contract.py` fails when it drifts from `../sql/`,
  including a bare or `NOT VALID` CHECK, an `ALTER COLUMN ... TYPE`, or a
  staged column type the table does not model (`smallint`, `bigint`,
  `numeric(p,s)`). `to_row` truncation of `num_rooms`, `dock_doors`,
  `drive_in_doors` and `year_built` is unchanged. Guarded partial and subset
  transactions that cast a domain column out of a jsonb payload (Colliers
  `units`, NAI `year_built`) take the same check through `stage_json_value()`,
  which also turns a whole float into an int for an `integer` cast; never copy
  the bounds into a partial module. JLL, DAUM and Pyramid stage values through
  the main COPY, and Lyon and Franklin carry no domain column.
  `tests/test_ingest_partial_stage_domains.py` pins which payloads do.
- **Other staged inputs PostgreSQL rejects:** `copy_field()` replaces U+0000
  with U+FFFD in every staged COPY text value and in every jsonb string and
  key, including `raw_data`; `iso_date_or_none()` stages `updated_date` only
  for a real calendar date; `parse_source_lastmod()` returns None for a UTC
  offset PostgreSQL rejects (fractional seconds, or beyond 15:59:59), so
  `source_lastmod` falls through to the next valid source date (such as
  `dateModified`) or stays NULL, and `scraped_at` falls back to the next
  valid observation time, ending at the artifact clock. `copy_field()` and
  `parse_source_lastmod()` are shared, so this also applies to
  `cre_monitor.py` and the backfill scripts that call them. It does not cover
  the guarded partial payloads or run-level `runMeta` timestamps. Unlike the
  domain clears, these replacements print no warning, and the replaced NUL
  is not kept in `raw_data`. Other values outside these cases are not
  cleared; a lone UTF-16 surrogate in listing text still fails the ingest
  before COPY (known gap).
- `--dry-run --keep-artifacts DIR` writes SQL without connecting.

Date semantics (ingest scope):
- `listing_date`: not populated by bulk collector; leave null unless a source
  proves a true first-listed/on-market field.
- `updated_date` ← `listing.lastUpdated` (YYYY-MM-DD prefix only, and only
  when it is a real calendar date).
- `scraped_at` prefers the admitted `detailObservedAt`; a
  source-revision-cache row uses its current-generation `validatedAt`; an
  authoritative-inventory-feed row uses `inventoryObservedAt`. Artifact
  `finishedAt` is a legacy fallback only. Generation-exact readback, not
  `scraped_at` alone, proves current-source freshness.
- `created_at`, `updated_at`, `deleted_at`: database lifecycle fields.

Supabase access: `credeals.cre_*` tables and `v_cre_*` views are service-role
only. Read `archive/SUPABASE_SECURITY_NOTE_2026-06-12.md` before changing grants
or view privileges. Consumer API details: `cre-equire-consumer-api.md`.

Phase-2 data-lift applied to prod 2026-06-15 (all additive, board-unchanged):
DDL `011`-`014` (media/links tables, institutional + geo columns, OM-facts and
zip/CBSA crosswalk tables) plus three additive backfills (`cre_backfill_raw_data`,
`om_classify_existing`, `cre_geo_backfill`); `status` was never touched. Current
coverage requires fresh validation and exact checkpoint-manifest readback; record
execution evidence on [AGENTIC-2902](https://linear.app/agenticassets/issue/AGENTIC-2902).

OM facts ownership (AGENTIC-5136/5137): the DDL home for `credeals.cre_listing_om_facts`
and `credeals.cre_listing_om_facts_archive` is GetCREdata
(`sql/migrations/20261101_om_fact_run_lineage*.sql`, `sql/contracts/om_fact_run_lineage_v2.schema.json`).
The retired five-column `ON CONFLICT` upsert and the `om_facts` staging column are
removed from `cre_ingest.py`. The retire-time archive snapshot carries
`extraction_run_id` once it exists on both tables (a guarded `EXECUTE`), so it runs
unchanged before and after the GetCREdata DDL. `sql/013` creates the five-column
index and table comment only while `extraction_run_id` is absent, so a rerun cannot
recreate the retired index. Do not add om_facts writes or DDL here.

## Authorized maintenance

Cayman's [standing CRE maintenance direction](https://linear.app/agenticassets/issue/AGENTIC-2895#comment-e988227e-0ff0-482b-941b-5d4220d3921c)
authorizes well-researched, well-tested fixes within this pipeline task. Proceed
through implementation, meaningful regression tests, independent review and the
normal release procedure without repeatedly asking for routine design approval.
Keep exact production target/manifest/preimage and recovery checks, source/data
ownership, and the instruction to leave the Mac setup unchanged. This does not
authorize a broader deletion predicate, relaxed validation or unrelated work.

## Major-phase code quality review

After a major implementation or phase completes, have a separate agent apply
the [thermo-nuclear code quality review skill](../../../.agents/skills/thermo-nuclear-code-quality-review/SKILL.md)
before merge or deployment. Prioritize high-conviction structural simplification,
decomposition and canonical helper reuse. Fix substantive findings with focused
regression proof; do not substitute cosmetic rewrites or relax tests.
Record confirmed/refuted findings and rationale on the owning Linear issue or PR,
with learning pointers in [AGENTIC-2895](https://linear.app/agenticassets/issue/AGENTIC-2895).
Small mechanical edits need a focused review, not a repeated major-phase ceremony.

## Monitor mode (hard rules)

`collect.ts --monitor` writes the same artifact shape with `runMeta.mode="monitor"`.
**Never feed a monitor artifact to `cre_ingest.py` (especially not with
`--mark-missing`).** Monitor artifacts go to `cre_monitor.py` only;
`cre_gate.py` reads baselines for weekly `mark_missing_safe`.

- Enumeration `external_id` must match full-collect / ingest keys (enforced by
  `tests/test_enum_key_invariant.py`).
- **`cre_monitor.py`** refuses disappearance events for sources whose enumeration
  pass reported `error` or `truncated` (not overridable by `--force-disappear`).
- Per-source monitor behavior (excluded sources, supersets, detail skips):
  `sources/AGENTS.md` + `cre-monitor-subsystem.md`.
- The legacy macOS monitor tier uses default `--page-cap=60` unless overridden;
  see `launchd/AGENTS.md`. Keep legacy Mac scheduling disabled while Linux owns writes.
  Scheduler state is host-local and can change without a repository commit.
  Run `bash cre_status.sh` as the read-only preflight, then follow the current
  operator procedure before a recovery attempt. `cre_gate.py` is wired into
  `cre_daily_update.sh` as observe-only step [3/4]
  (`--in RUN --apply --strict --out gate.json`); if the strict gate detects any
  partial/regressed source, the script auto-downgrades to `--no-mark-missing`.

## Legacy daily-update backstop

`cre_daily_update.sh` is retained for explicitly approved legacy recovery; it
is not the default supervised refresh or scheduled entrypoint. Its behavior is
healthcheck → full collect (sale+lease, unlimited,
`CRE_PAGE_CAP` default 0, meaning unlimited) → observe-only gate [3/4] → ingest → prune (EXIT
trap; keeps 14 `run_*.json`, 29 `run_*.log`, 14 `gate_*.json` under
`out/daily/`). Script default includes `--mark-missing`; use
`bash cre_daily_update.sh --no-mark-missing` for additive legacy recovery. The
supervised serial checkpoint-series path, opt-in pipeline mode, and guarded
Windows wrapper are documented in `START_HERE.md` and the
[guarded tier guide](../../../docs/firecrawl-ops/references/guarded-incremental-tiers.md).
Use `--mark-missing` only under the separate coverage and lifecycle conditions
in [`START_HERE.md`'s legacy backstop guidance](START_HERE.md#legacy-scheduled-backstop).

Historical macOS tier schedules: `launchd/AGENTS.md`. Never infer whether they
are loaded from this file; use `bash cre_status.sh` and `launchctl list` on the
target host. Step [3/4] runs `cre_gate.py` observe-only.

For an operator-requested full freshness sweep, prefer
`cre_checkpoint_refresh.py` over the monolithic daily runner. It checkpoints
each source, binds observations to an immutable generation, bypasses Firecrawl
response caches for strict source reads, expires resumable generations after
24 hours and validates artifact provenance. Serial mode stops on a refused
source gate; all configured artifacts must pass their source gates
and the aggregate gate before live ingest begins. In opt-in pipeline mode,
each source seals separately and passes its own source and aggregate gates.
Verify its transaction before the next write. Collection can overlap.
Before sealing, exactly bound standard `hold`/`first_seen` refusals become
terminal source failures while other eligible sources continue. Invalid or
uncertain evidence stops new writes. Continue after an ingest refusal only
with confirmed settlement and exact rollback evidence. See `START_HERE.md`.
Ordinary `first_seen` requires an explicit
reviewed baseline seed and readback before resuming the same immutable run.
Explicit current-inventory admission preserves the absent baseline and raw
verdict while requiring each source's complete fresh proof. Interra, registered
Buildout feeds and DAUM support exact source-keyed pipeline admission; serial
admission stays singleton. Pyramid and Essex also allow explicit source-bound
entries in the original flat pipeline owner; serial admission remains singleton.
Each requires its own complete fresh proof and absent-baseline checks. Mixed
code support does not establish fresh mixed-run acceptance or inherit another
member's authority.
This grants additive inventory scope, never historical-baseline certification
or lifecycle authority. Follow the source contracts in [START_HERE.md](START_HERE.md)
and [sources/AGENTS.md](sources/AGENTS.md); Buildout details remain in the
[admission reference](../../../docs/firecrawl-ops/references/buildout-current-inventory-admission.md).

The checkpoint runner stops on observed critical or sustained warning memory pressure.
Windows/WSL memory telemetry failures are diagnostic; other platforms remain fail-closed.
The runner has platform-specific CPU guards and writes resumable
evidence. For exact thresholds, resource-profile setup, guard and incident
logs, full-registry commands, and stale-parent recovery, follow
`START_HERE.md` rather than duplicating operational settings here. Serial
mode uses one collection slot. For pipeline defaults see [Start Here](START_HERE.md#opt-in-stage-overlap).
`--source-workers` adjusts its collection slots independently of the single
database lane. Preserve provider pacing and source-specific admission gates.
`cre_checkpoint_series.py --sources all` is the serial full-registry path;
source-local failures may continue, while resource-guard and global failures
stop the series. Every listing write remains inside
`cre_checkpoint_refresh.py`.

The strict source set is `cbre`, `jll`, `jll-investor`, `colliers-main`,
`cushman-wakefield`, `svn`, `lee-associates`, `franklin-street`, `newmark`, `savills`,
`transwestern`, `marcus-millichap`, `nai-global`, `matthews`, `srs`, `hanley`,
and `kidder-mathews`. `cbre-dealflow` and `colliers` may emit explicitly
inventory-only provider cards. `avison-young` proves inventory and property
detail freshness while preserving existing contacts when its supplemental team
feed is unavailable; do not claim fresh contacts in that state.

Child admission has explicit source classes. CBRE replaces its
collector-owned children. All Buildout feeds, Interra Realty, Cushman &
Wakefield, SRS, Hanley, Kidder Mathews, and Newmark preserve existing children.
Every other strict source must provide an admitted current detail observation
and must not preserve children after a detail failure. The precommit child
guard compares only the same pre-existing parents that remain active, so
legitimate mark-missing retirement is not mistaken for physical child loss;
less than 70% retained for a child type with a baseline of at least 10 aborts
the transaction. The `documents` count leaves out host-scoped site boilerplate
(`cre_document_boilerplate.py`, AGENTIC-5143) on both sides of that guard and in
`cre_validate.py` `child_counts`, so the collector dropping those rows reads as
cleanup and not as a parser collapse; the post-commit comparison stays symmetric.

Use the checkpoint runner's generation-exact database readback as the write
admission proof. `cre_refresh_report.py --since <run-start>` is the broader
scope report; neither that report nor a fresh `scraped_at` proves that an old
detail cache was refreshed.

The checkpoint-series publisher advances
`out/checkpoint-series/producer-source-health.json` only after a complete
all-source series. Its `producer-freshness-v2` inventory generation binds each
required source to the post-ingest readback of active row count, maximum
`cre_listings.updated_at`, maximum observation/enumeration clock, and complete
publication status. Partial, failed, running, and interrupted series never
replace the last-good receipt. The generation ID is derived from the canonical
fingerprint digest, so an exact retry reuses it and any changed tuple does not.

## Adding a source

1. Implement `srcNewSource(tx, max, monitor)` in `sources/<name>.ts` returning
   `SourceResult`; register in `collect.ts` (`SOURCE_KEYS` + `runSource`).
2. Map its key in `cre_ingest.py` `SOURCE_TO_BROKERAGE` (add seed row in
   `../sql/001_cre_brokerages.sql` and apply).
3. Probe: `npx tsx collect.ts --source=<key> --transaction=both --max-items=6`,
   then `cre_ingest.py --dry-run`. Adapter contract, monitor support, env vars:
   `sources/AGENTS.md`.

## Supported execution environments

CRE runtime: macOS or Linux (including Ubuntu WSL2); native Windows Python is
unsupported because lock/process-group semantics are required. Use the separate
ext4 WSL clone, never Windows node_modules or a worktree sharing a live lock.
Firecrawl API helpers can run from native Windows. Linux telemetry support does
not grant scheduler, production-write or sole-writer cutover approval. Follow
START_HERE.md for the current guard contract and SETUP.md for installation.

## Opt-in pipeline contract

Use [Start Here](START_HERE.md#opt-in-stage-overlap) for the shared macOS/Linux foreground pipeline. `--source-workers` controls brokerage collection slots (1–4), separately from acquisition concurrency; one refresh owner and serial database transactions remain mandatory. Windows only forwards these portable settings. Serial resume requires identical configuration and admissions. Recorded pipeline state refuses mixed-stage resume; reconcile the exact generation and any uncertain writes before another invocation.
