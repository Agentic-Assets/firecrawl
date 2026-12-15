Linear parent: [AGENTIC-2895](https://linear.app/agenticassets/issue/AGENTIC-2895); implementation: [AGENTIC-4151](https://linear.app/agenticassets/issue/AGENTIC-4151).

# CRE validation profiles

The checkpoint runs a database audit before collection and a full audit after
ingest, or after the last ingest of a multi-source batch. The before-collection
profile executes the eight query families its consumers need, avoiding repeated
diagnostics that are only used after ingest. Every profile uses one repeatable-read, read-only transaction. Credentials,
database target binding and query-result parsing follow the same path.

| Profile | Use | Evidence |
|---|---|---|
| `full` (default) | Standalone validation, post-ingest audit and recovery | All normal validation queries, historical child diagnostic and optional exact artifact-job query |
| `brokerage` | Before and after one load of a multi-source batch | Families attributable to the brokerage named in `audit_brokerage`, plus the lifecycle schema check and applicable exact artifact probes |
| `checkpoint-preflight` | Checkpoint before collection only | Lifecycle schema contract, source counts, duplicates, bad child URLs, primary child conflicts, orphans, quality by source and child counts |

The SQL of a family is identical in the full and preflight profiles. Lifecycle admission, unsupported
active-source detection and before/after regression comparisons still receive
their required query families. Inventory fingerprints, freshness generations,
queue health, search smoke, totals and historical diagnostics remain in the
full audit. A preflight report cannot replace that audit or certify freshness.

## One full audit per batch

A run with several sources audits only the loaded brokerage around each load and
runs one full audit after the last load
([AGENTIC-7028](https://linear.app/agenticassets/issue/AGENTIC-7028)). The scope is
the brokerage, not the feed, because CBRE, JLL and Colliers each hold two feeds
that share identities. The brokerage predicate is added to the full audit's own
SQL, so there is no second copy of a family. The lifecycle schema check still
runs for each load. Orphan counts are compared between the startup and final
audits. Search smoke runs in the final audit.

The full audit is compared with the batch's starting report plus the change each
load's own check already judged. An improvement from one load therefore cannot
hide a regression somewhere else. A finding fails the batch. A run with one
source, recovery and rollback keep a full audit.

A brokerage report uses scope `one_brokerage_around_one_batch_load_only`. Every
reader that needs a full report uses the batch's passed audit or refuses. A
stopped batch leaves a pending record beside the writer lock. It identifies the
run directory, target and original startup report digest. If the comparison
evidence is missing or has changed, the debt stays pending and the next writer
cannot proceed. A completed comparison that finds a regression fails the run
and records the finding before clearing the pending record.

An uncatchable stop can also leave the separate owner recovery fence active.
Resolve the original writer's settlement through the existing recovery procedure
before a fresh owner can perform the full audit. The simulated debt test does
not exercise recovery of a killed lock holder. Before restoring a checkout or
timer pin that predates this protocol, verify under writer exclusion that no
pending debt remains. Older code cannot enforce this fence. Keep the scheduled
writer held until the debt is settled by a compatible checkout. See the
[stage overlap procedure](../../../scripts/firecrawl-ops/cre_collector/START_HERE.md#opt-in-stage-overlap).

`tests/run_brokerage_audit_postgres_contract.py` plants one fault per family in a
disposable PostgreSQL database and requires the same finding from both scopes.

Reusable SQL helpers can return fragments intended for nesting. A standalone
validation caller must terminate each statement before the timing frames and
transaction rollback. Keep the optional Transwestern image-state fragment
unterminated for ingest embedding; its validator caller adds the terminator.
The disposable PostgreSQL timing contract exercises that actual CLI composition,
result-like timing text, image count/digest, and terminal rollback. See
[AGENTIC-4576](https://linear.app/agenticassets/issue/AGENTIC-4576).

From `scripts/firecrawl-ops/cre_collector/`, inspect the explicit profile with:

```bash
python3 cre_validate.py --env-file "$HOME/.config/cre/equire.env" \
  --profile checkpoint-preflight --format json

# Normal standalone and post-ingest validation retain the full default.
python3 cre_validate.py --env-file "$HOME/.config/cre/equire.env" --format json
```

The checkpoint selects the reduced profile automatically only for its initial
pre-validation call. Do not manually substitute a reduced report into final or
recovery evidence. JSON declares `validation_profile` and `audit_scope`; reduced
reports use `checkpoint_before_collection_only`. Missing required query families
are rejected. Existing hash-bound full preflight snapshots remain compatible.

[AGENTIC-4186](https://linear.app/agenticassets/issue/AGENTIC-4186) optimizes
the shared source-attribution SQL to avoid reading raw JSON for non-folded brokerages when the governed
brokerage mapping has exactly one source key equal to its legacy slug fallback.
Multi-source brokerages retain prefix and nested-payload precedence. This changes
neither query families nor snapshot, target, quality or freshness requirements.
The opt-in `tests/run_source_key_postgres_contract.py --out <new-private-file>`
compares a frozen pre-optimization SQL oracle with current attribution and grouped
validator queries on synthetic data, then measures three counterbalanced runs.
It requires the pinned cached PostgreSQL image and uses an isolated, bounded
container with no ports or network; synthetic timings are not production gains.

[AGENTIC-4281](https://linear.app/agenticassets/issue/AGENTIC-4281) reuses one
per-row decompressed JSON root in the full freshness-generation query. Its
empty-path JSONB extraction and lateral fences retain the existing payload
precedence, SQL/JSON null handling, timestamp errors and complete output. The
fingerprint query, validation profiles and single read-only snapshot are
unchanged. Synthetic PostgreSQL parity and timings do not establish a production
speedup; compare a later admitted run before making that claim.

## Measure the effect

Compare `query_timings` and command duration from saved reports. Timings are
psql client elapsed values, including result handling. Profile selection does
not change individual SQL text or promise an identical query plan, cache state
or elapsed time on a subsequent run.

The first two pre-validation reports in Windows series
`2026-10-13T183401Z` recorded 153.63 and 135.60 seconds of query timings.
The seven omitted diagnostics accounted for 76.79 and 71.21 seconds respectively.
These are historical full-profile measurements, not a measured reduced-profile
speedup. Benchmark a later immutable deployment before claiming wall-clock gains;
do not change an active series or run competing database benchmarks during it.

For rollback, deploy the previous tested commit after the active run has settled.
Never edit an active runtime checkout or rewrite its validation artifacts.
