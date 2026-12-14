Part of AGENTIC-6914 / AGENTIC-6912.

# Independent freshness check

`python3 -m reporting.independent_freshness` is a stdlib-only check that can run
on an approved existing monitoring surface outside the collector host. It reads
explicit JSON files and writes a thin local incident cache. It never imports
collector runtime modules, connects to a provider/database, sends notifications,
or installs a schedule. The CLI returns 0 healthy, 1 attention, 2 invalid input.
A missing input file returns unknown and preserves the cache. The calling surface
must treat exit 2 and missing checker execution as failures too.

No off-host delivery surface has been chosen or enabled by this change. Choose
an already approved visible surface and obtain owner approval before scheduling,
delivery, credential provisioning or product integration. An independent host
must execute the query itself; a collector-exported copy alone cannot prove that
the database is currently reachable. Offline fixtures prove logic, not deployment.

## Evidence acquisition

The printed SQL uses only `credeals.cre_scrape_jobs`, the existing descending
`started_at` index, a 14-day window and a five-second statement timeout. It uses
no listing scan. Column names and `listings_saved` semantics were checked against
`sql/003_cre_scrape_tracking.sql` and `cre_ingest.py` at bf70846d2. Live schema,
query plan, privileges and target identity still require verification at rollout.
Older-than-window positive saves become unknown rather than falsely healthy.
`lastPositiveSaveAt` is the job's stored `completed_at` on a currently committed,
positive-save job row. It is the collection/job completion clock, not PostgreSQL
commit time. This query detects positive-save job recency; it cannot prove the
commit timestamp or current complete feed coverage. A read-only observer seeing
a row proves that row is committed at observation time, not when it committed.
The query's `lastAttemptAt` covers stored job rows only, not failed launch attempts.

After approval, an operator on the independent surface can use an existing
read-only PostgreSQL service configuration (TLS verification and least privilege;
no URL or password in shell arguments):

```sh
cd scripts/firecrawl-ops/cre_collector
python3 -m reporting.independent_freshness --sql > /private/output/check.sql
PGSERVICE=approved-cre-readonly psql -XqAt -v ON_ERROR_STOP=1 \
  -v target_id=approved-db -f /private/output/check.sql > /private/output/input.json
```

For an actionable pipeline-only check, save `{"targetId":"approved-db"}` as
`config.json` and use the SQL output directly:

```sh
python3 -m reporting.independent_freshness --pipeline-only \
  --config /private/output/config.json --input /private/output/input.json \
  --state /private/output/pipeline-incidents.json
```

This mode evaluates only database access and positive-save job recency. Output
has `scope: pipeline`, an empty `sources` object and an explicit `notEvaluated`
list for feed coverage, expected starts and disk. A healthy pipeline-only report
does not establish healthy feeds. Use a separate cache for each mode.

`target_id` is a public-safe deployment label bound to the verified connection
by the operator. It is not authentication. The evaluator rejects foreign labels
or database evidence more than 15 minutes old. Query output is a directly usable
input envelope for pipeline detection, including during collector-host outage.
It deliberately leaves per-feed complete coverage unknown: jobs are brokerage
scoped, and folded feeds cannot safely inherit their brokerage's success.
An acquisition error must remain unknown; do not replace it with a fresh clock.

Extend that private envelope with generation-exact readbacks already validated
by the checkpoint path. Preserve exact source keys and target binding. Feed
`lastVerifiedWriteAt` is the verified database completion time; `evidenceId` is a
safe opaque identifier for that readback. `lastCompleteObservationAt` and its
`completeEvidenceId` must refer to the last whole-source verified inventory.
Keep them unchanged after a partial/failed attempt. A partial write may advance
`lastVerifiedWriteAt` only. Neither `scraped_at`, job completion, snapshot time,
a count alone nor producer publication time proves complete per-feed coverage.
The independent acquisition/join of these exact readbacks remains a rollout
integration requirement; this checker cannot authenticate caller-supplied files.

Configuration example (one policy per registered feed, not one per brokerage):

```json
{"targetId":"approved-db","sources":{"alpha":{"cadenceSeconds":86400,"expectedStartAt":"2026-12-13T09:00:00Z","startGraceSeconds":3600}}}
```

`expectedStartAt` is a fixed timezone-aware schedule anchor. The checker rolls
it forward by whole `cadenceSeconds` periods to the latest due start, so a daily
configuration keeps detecting missed starts on later days. This is a fixed UTC
interval, not a timezone/DST calendar scheduler; regenerate the anchor when the
approved local-time schedule changes. Do not trust the collector host to advance it.
Missing schedule or attempt clocks remain unknown. Set cadence explicitly for
non-daily feeds. This operational daily check leaves producer publication's
weekly cadence, three-day grace and last-good complete receipt unchanged.

Offline input example, with synthetic data:

```json
{"database":{"targetId":"approved-db","checkedAt":"2026-12-13T12:00:00Z","lastPositiveSaveAt":"2026-12-13T11:00:00Z","sources":{"alpha":{"lastVerifiedWriteAt":"2026-12-13T11:00:00Z","evidenceId":"readback-1","lastCompleteObservationAt":"2026-12-13T10:59:00Z","completeEvidenceId":"complete-1"}}},"sources":{"alpha":{"lastAttemptAt":"2026-12-13T09:01:00Z","savedCount":10,"heldCount":2,"unverifiedCount":1}},"disk":{"observedAt":"2026-12-13T11:00:00Z","freeBytes":1000000000,"growthBytesPerHour":1000000}}
```

Attempt/held counts can be projected from existing series status or source health
receipts. Preserve unknown as null. Disk must be measured on the collector's
storage volumes, including host disks where applicable; the example supports one
volume, so invoke separately per volume with distinct caches or aggregate the
worst verified projection upstream. A stale or absent disk sample is unknown,
not a disk-recovery signal. Forecasts subtract elapsed sample age from the
remaining disk horizon: a 23-hour-old sample showing 60 hours until exhaustion
now shows 37 hours. No snapshot fields are consumed.

```sh
python3 -m reporting.independent_freshness --config /private/output/config.json \
  --input /private/output/input.json --state /private/output/incidents.json
```

Keep the output directory private and use a single checker process per cache.
Cache reads reject symlinks and nonregular files. Writes use a unique mode-0600
temporary file, flush and fsync it, then atomically replace the cache entry.
Predictable `.tmp` symlinks cannot redirect writes; cache symlinks are refused.
The report exposes only approved source keys, timestamps, counts and fixed status
codes; it never copies listings, input errors, URLs or extra input fields.
The version-2 cache deduplicates incidents until recovery and validates every
cached key, scope, timestamp and field before use. Invalid or legacy caches fail
closed with exit 2 and remain unchanged; inspect them rather than resetting an
ongoing incident. It is an input validation boundary, not an authenticity claim
for caller-owned files. Recovery requires a matching target, an explicit positive
healthy signal for that incident, and a newer positive database clock after
incident opening, beyond its baseline. Disk recovery needs a known safe forecast;
missed-start recovery needs a known current due start and a matching later attempt.
New database evidence cannot clear these incidents while their own telemetry is
unknown. SQL pipeline recovery uses positive job-completion time, not commit time. A partial feed cannot clear
its complete-coverage incident. Unknown telemetry never confirms recovery.
A changing snapshot or repeated old readback cannot clear an outage.

`check(..., sink=...)` accepts a mocked or future approved delivery adapter.
Sink exceptions propagate before callers save state. Persist state only after
successful delivery; exactly-once delivery across a process crash requires
sink-side idempotency using the incident ID and opening timestamp. The CLI's
cache acknowledges local report generation only and is not delivery proof.
Reuse of an incident key after recovery is a new incident, so delivery adapters
must include its opening time in their idempotency key.

## Verification and rollback

Run `python3 -m pytest tests/test_independent_freshness.py -q` only in a standalone
no-hardlinks clone. Tests use fixed clocks, synthetic evidence, a mocked sink
and a clean-environment subprocess with no collector host or network client.
They cover dead host, fresh snapshot over stale input, one partial peer, unknown
telemetry, repeat checks, aged disk projection, unknown-signal false recoveries,
daily-anchor rollover, poisoned caches, symlink protection, SQL-only pipeline CLI
operation and database-bound recovery.

Rollback before activation is removal of these files. After approved activation,
disable the check on its owning monitoring surface and retain its cache/report
for diagnosis. It has no database writes, publication-policy changes, host
scheduler changes or collector rollback to undo. Live acquisition, external
delivery, missed scheduler execution and real recovery remain unproven.
