Part of AGENTIC-6914 / AGENTIC-6912.

# Independent freshness check

## Hourly check from the authorized Mac

The Codex app heartbeat **Check CRE cloud freshness and alert on incidents**
runs hourly while the Mac is awake. It is independent of the VPS scheduler.
The Mac can still check Supabase during an SSH outage. Sleep, loss of network
on the Mac or a stopped Codex app can delay detection. The VPS continues to run.

From this collector directory, check once with `python3 -B -m reporting.cloud_freshness`.
Exit 0 means healthy, 1 means attention or pending delivery, and 2 means the
check itself failed. Use the current operator account with its trusted SSH alias
`cre-ovh`, system `psql`, and private files under `~/.config/cre/`. The files
are `equire.env` (existing PostgreSQL connection), `supabase-ca.crt` (verified
CA) and `monitor-target.sha256` (reviewed direct writer target fingerprint).
Obtain the fingerprint independently from the approved deployment. Never
accept a changed target automatically. The observer binds the Supabase session
pooler to the same tenant, enforces TLS hostname verification and uses a
read-only transaction over recent jobs and brokerage keys. No secret goes
to Slack, SSH, command arguments or Git. The connection can have broader
privileges than the read-only transaction. No grant changes are needed.

- The Mac streams [the receipt reader](cloud_receipts.py) to the pinned
  checkout as the collector account. Exact job IDs, artifact keys where
  applicable, brokerage, saved counts and qualified audit records must agree.
  A partial can advance verified writes. Only a whole-source observation can
  renew coverage. Zero saves cannot reset the pipeline positive-save clock.
- The daily full roster is due at 03:00 UTC with a one-hour start grace.
  A missed launch clears only after the latest full series has its own
  matching positive database write after the incident opened. A manual
  subset can renew its feed without clearing that launch alert. Check the
  systemd timer history separately to verify automatic dispatch. Newly queued feeds
  have up to 20 hours to start. Already stale coverage alerts at 24 hours.
  A saved feed in a multi-source batch can defer a coverage alert until its
  full audit, within the same 20 hours. The host must confirm the series
  process identity and its held lock. A failed or stopped batch ends that
  hold on the next check, even if its manifest still says `running`.
  Check the [Linux launcher](../linux/cre_series_launcher.py) for eligibility.
  Review clock, scope, SSH directory and cache on intentional schedule or
  roster changes. Never silently clear an incident on a removed feed.
- Both receipt collection and the observer use the launcher's
  `monitored_source_keys()`: the default cloud roster plus exact approved
  additions from `/etc/cre/monitored-sources` on Linux and
  `~/.config/cre/monitored-sources` on the observer. Keep file content identical,
  with one added source key per line. This monitoring scope does not authorize
  collection or change default cloud eligibility. Host receipts must contain
  exactly the observer's monitored roster; missing or extra keys leave host and
  feed evidence unknown. A series covering only the previous roster cannot
  establish a full-roster start after an addition. Stage the two files outside
  those paths and activate both when the expanded series first starts. Changing
  the monitored roster earlier would incorrectly flag the preceding daily run
  as missed. Verify the exact new scope and the timer independently.
- During SSH loss, report the host outage and retain open feed incidents.
  Feed status stays unknown until receipts return. Keep checking Supabase
  independently, without sending a missed-start alert for each feed.
- Disk projection needs two samples at least 15 minutes and at most a day
  apart. A 48-hour exhaustion forecast is a warning. An unknown signal
  cannot prove recovery. The observation and job timestamps refer to the
  source and job clocks, never the time of a database commit.

### Delivery and rollback

The CLI writes private incident and disk state under
`~/.local/state/firecrawl/independent-freshness/`. Only one check or
acknowledgment should run at once. The Slack connector handles delivery.
Send only returned `events` to the designated CRE channel, with one concise
summary and one feed per line in the thread. Search for the exact `batchId`
first, include it in the message and verify the delivered text. Only then run
`python3 -B -m reporting.cloud_freshness --ack BATCH_ID` with that ID.
On a delivery failure leave the batch pending. On retry, deliver the oldest
pending transitions first, then recheck for newer events. Do not republish
the list of open incidents. This is at-least-once delivery with a channel
lookup for duplicate suppression. Never acknowledge on a timeout alone.

To stop this watch, pause the heartbeat in Codex and retain its private
state. This has no effect on the VPS timers, credentials or data. For a
fixed-clock test, use a separate no-hardlinks clone and run
`python3 -m pytest -q tests/test_cloud_freshness.py tests/test_cloud_receipts.py tests/test_independent_freshness.py tests/test_cre_source_health.py`.
The tests simulate losing SSH with an independent job query, held and stale
feeds, delivery failures and recovery. Keep test incidents out of Slack.

## Offline evaluator

`python3 -m reporting.independent_freshness` is a stdlib-only check that can run
on an approved existing monitoring surface outside the collector host. It reads
explicit JSON files and writes a thin local incident cache. It never imports
collector runtime modules, connects to a provider/database, sends notifications,
or installs a schedule. The CLI returns 0 healthy, 1 attention, 2 invalid input.
A missing input file returns unknown and preserves the cache. The calling surface
must treat exit 2 and missing checker execution as failures too.

Run the check on demand from Codex on the Mac and retain the cache in a
private local directory. Codex reads the JSON report and exit status. Scheduling,
external delivery, new credentials and product integration require owner
approval. Run the database query from the Mac so the result reflects independent
database reachability even during a collector outage.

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

Use an existing approved read-only PostgreSQL service with TLS verification.
Confirm the selected service points to the intended database before assigning
its public-safe target label. Keep the service configuration and password out
of shell arguments, reports and Git. From the collector directory on the Mac,
create one private directory per target and persist the pipeline-only
configuration there:

```sh
cd scripts/firecrawl-ops/cre_collector
umask 077
monitor_dir="$HOME/.local/state/firecrawl/independent-freshness/approved-db"
mkdir -p "$monitor_dir"
printf '%s\n' '{"targetId":"approved-db"}' > "$monitor_dir/config.json"
```

On each manual check, use a fresh export file and the same incident cache.
Replace the example service and target label with the approved values across
the commands and configuration.

```sh
(
  umask 077
  monitor_dir="$HOME/.local/state/firecrawl/independent-freshness/approved-db"
  python3 -m reporting.independent_freshness --sql > "$monitor_dir/check.sql" || exit 2
  input_file=$(mktemp "$monitor_dir/input.XXXXXX") || exit 2
  if PGSERVICE=approved-cre-readonly psql -XqAt -v ON_ERROR_STOP=1 \
      -v target_id=approved-db -f "$monitor_dir/check.sql" > "$input_file"; then
    python3 -m reporting.independent_freshness --pipeline-only \
      --config "$monitor_dir/config.json" --input "$input_file" \
      --state "$monitor_dir/pipeline-incidents.json"
  else
    printf '%s\n' '{"status":"unknown","error":"database_export_failed"}'
    exit 2
  fi
)
```

When the matching database capture leads the Mac clock by at most one second,
the CLI waits once for the observed difference and re-reads the actual clock.
Evidence still in the future is unknown. Explicit `--now` is for deterministic
replay and disables the recheck. After an export failure, keep the existing
incident cache and acquire fresh evidence on the next check.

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
The cloud adapter performs this join. The offline evaluator cannot authenticate caller-supplied files.

Build each feed policy from the exact registered source key in `types.ts`
and the approved task's current trigger and source selection. Verify these against
the [Windows Task Scheduler readback](../../../../docs/firecrawl-ops/references/guarded-incremental-tiers.md#windows-task-scheduler-installation-and-acceptance).
Task history records task-level starts. For each feed, use its own attempt
clock from a bound series checkpoint or source-health receipt. Leave absent
evidence as unknown.

Configuration example (one policy per registered feed):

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
operation, bounded clock recheck, and database-bound recovery.

To stop the on-demand check, stop invoking it and retain the local cache and
reports for diagnosis. A code rollback can revert the checker revision and reuse
the version-2 cache. The on-demand check uses only local files and the approved
read-only query. See AGENTIC-6914 for the separate Mac and Slack delivery evidence.
