# CRE listings collector

This directory contains the active collector and ingestor for the shared CRE listing database. Use this map to find the right code; use fresh run receipts and scheduler readback for current operating status.

## Watch production in color

From the repository root in a Codex terminal on an authorized Mac, run

```sh
./scripts/firecrawl-ops/cre-watch.command --cloud
```

The read-only board uses the local `cre-ovh` SSH alias, follows the daily
service's latest series every five seconds and retries a dropped SSH session.
Use **N** and **P** to page, **Q** to quit, or **Ctrl+C** during reconnection.
Closing it leaves the service running. A new series resets to page one.

Each brokerage gets one row. Cyan shows collection, yellow marks checks,
writes or verified subsets, green marks verified results and red flags issues.
Rows come from qualified readbacks. A dash means no verified count. Detail
counters show work attempted and may include cached items or failures.
The denominator is the scheduled run's scope. Worker slots are a ceiling.
See [Linux operations](linux/README.md) for installation and runtime selection.

For hourly off-host monitoring, incident delivery and recovery, see the
[Mac freshness check](reporting/independent-freshness.md#hourly-check-from-the-authorized-mac).

## Watch local feed checks

From the repository root, open a **Codex terminal** and leave one of these
commands running. Use a shell prompt, not a browser address bar.

```sh
./scripts/firecrawl-ops/cre-watch.command
./scripts/firecrawl-ops/cre-watch.command --candidates
```

The first command follows registered feed samples. The second follows
candidate brokerages in a separate terminal. The [launcher](../cre-watch.command)
runs the [Python dashboard](reporting/fleet_watch.py). Both are tracked in Git.
The dashboard only needs Python 3. It reads the local summary once a second
and follows later runs on the same board. Leave it open between runs. In a
noninteractive shell, or with `--once`, it prints a single snapshot.

To compare the last ten matching runs, use the same board with `--history`.
Omit `--feed` for all feeds in the last ten runs.

```sh
./scripts/firecrawl-ops/cre-watch.command --history --feed colliers-main
./scripts/firecrawl-ops/cre-watch.command /path/to/board --history
```

History reads run summaries only. It excludes earlier results carried forward
on the dashboard. Times are UTC. The revision is the collector checkout HEAD
and does not certify a clean tree or an API image. Older runs can lack a
revision or platform. The private run's `summary.json` also records the sample
cap, mode, exit codes and any recognized failure stage, status or retry count.
A missing diagnostic means unknown. Colliers sitemap retries distinguish a
slow response from an explicit refusal. Inspect the same run's private
`<feed>/log` for details. Keep logs and evidence out of public issue comments.
External `--out` runs leave a compact summary on the board when finished.
History lasts as long as these local directories are retained.

If the agent runs the [sampler](cre_sample.py) in a separate clone or uses
`--board`, run its **Watch with** command from your permanent checkout's
repository root. Only the board path is absolute. To keep using an
already open viewer, have that sampler publish to the same board using its
absolute path. A timestamped run directory pins the view to that single run.
The dashboard does not start a collection or monitor production. For a
checkpoint series use [the series watcher](START_HERE.md) instead.

From the collector directory, the equivalent registered-feed command is

```sh
python3 -m reporting.fleet_watch
```

The display waits for the first summary, then shows the latest update time.
Use **n** and **p** for pages, **q** to leave, or add `--once` for a snapshot.
The progress bar and counts cover only the latest run. “Returned rows” includes
flagged samples with data. Earlier results marked with `*` are listed separately.
Pass a specific run directory to pin the display to it.

To start a check, follow [local setup](SETUP.md) in a standalone test clone.
Use the local Firecrawl stack for adapters that need it. In a second terminal
in the same collector directory, choose eligible keys. Use `--all` only when every site permits the check.

```sh
python3 cre_sample.py svn pyramid-brokerage
python3 cre_sample.py --max-items 6 lyon-stahl
python3 cre_sample.py --inventory berger-commercial franklin-street daum-commercial newmark
```

To sample the additional brokerages without changing the registered feed
dashboard, use the separate candidate board. These commands keep first-page
evidence for review. They do not register sources or ingest listings.

```sh
python3 cre_sample.py --candidates tok-commercial blanca-commercial bwe dahlem
python3 -m reporting.fleet_watch --candidates
```

The default is six rows per transaction where supported. Use `--max-items 1`
through `10`. Buildout reads one shared page per brokerage, DAUM, Pyramid and
JLL Investor check details from the first page, and Lyon Stahl checks up to six
details per public sale and lease filter with ten seconds between starts.
The Lyon check keeps returned cards beyond the detail cap and separates identity-matched page observations, visible terms
and structured offers. A lease filter can include a sale investment.
Franklin checks public cards and Berger
observes one whole public page. Other adapters run the capped collector and may still
enumerate inventory or use cached Firecrawl responses. Allow up to 210 seconds
per feed (240 for Lyon Stahl). The sampler runs up to five checks at once. Two workers handle known
direct feeds and two handle the remaining sites, including Firecrawl users.
Sister feeds for CBRE, Colliers and JLL stay together in sequence. One dedicated
worker handles Buildout serially. A connection timeout on the first direct
inventory request gets one retry within the same 15-second page budget.
The dashboard reports recovery or failure. Provider backoff is counted separately.
Long provider holds defer the remaining shared requests. Run one sampler at a time per dashboard.

Use `--inventory` separately from `--max-items` for deeper local diagnosis.
Berger and Franklin Street use the published IntellCRE inventory request.
Berger compares up to three ACTIVE and three CLOSED cards against their
detail pages, ten seconds apart. A matched ID connects only the two IntellCRE
observations. Each original label stays separate from the detail deal stage.
Only selected public fields are retained. Filter labels and numeric sort
values do not establish market status, pricing units, or historical identity.
DAUM retains at most 12 pages per pass. When page boundaries repeat listings
it can read up to three passes at the normal pace. The dashboard counts
distinct URLs across passes and flags the result for review even when it
matches the advertised total. Newmark already enumerates every inventory
page, so this option keeps all mapped rows. Website identity conflicts and
staging links stay separate. These checks produce private observations only.

| Status | Meaning |
| --- | --- |
| Sample | The selected path returned rows. A row can represent a sold listing. |
| Review | Partial evidence or a mapping issue needs attention. See the private artifact. |
| Check | No usable sample, interrupted check or provider deferral. Inspect the local log. |

The sampler exits with 1 when any selected feed needs attention. It keeps the
private artifacts and logs under a fresh timestamped directory in
`.scratch/cre-feed-watch` at the repo root. Override the run path with
`--out NEW_DIRECTORY` or point a test clone at an existing local display with
`--board DASHBOARD_DIRECTORY`. The viewer reads only the compact summary.
This tool does not start scheduled jobs, write to the database, certify full
coverage, or establish disappearance. Keep raw observations private.

## Find the right area

| Work | Start here |
| --- | --- |
| Brokerage inventory and listing detail | [sources/](sources/) and [collect.ts](collect.ts); shared scraping and parsing live in [lib/](lib/) |
| Find brokerages to test | [Candidate brokerage catalog](../../../docs/firecrawl-ops/references/cre-brokerage-candidates.md) |
| Normalize and save listings | [cre_ingest.py](cre_ingest.py); existing listing validation is in [cre_validate.py](cre_validate.py) |
| Checkpoint file integrity | [checkpoint/](checkpoint/) owns file digests, atomic JSON writes and shared errors. The [isolated worker](cre_pipeline_artifact_worker.py) rereads files on every check and loads collector code only for operations that need it. |
| Run a refresh on Windows | [guarded incremental tiers and Windows launcher](../../../docs/firecrawl-ops/references/guarded-incremental-tiers.md); the shared refresh and series entrypoints are [cre_checkpoint_refresh.py](cre_checkpoint_refresh.py) and [cre_checkpoint_series.py](cre_checkpoint_series.py) |
| Source health and partial-result qualification | [reporting/](reporting/); series, health, and notification code share source-bound proof checks |
| Detail enrichment | [cre_guarded_tier.py](cre_guarded_tier.py) and [cre_enrich.py](cre_enrich.py) |
| Source observations and document text | [source_evidence/](source_evidence/) and [document_text/](document_text/); GetCREdata owns the listing document archive |
| Windows launcher and task tools | [windows/](windows/) |
| Tests and local setup | [tests/](tests/) and [SETUP.md](SETUP.md); collector suites require a separate standalone clone |
| Historical reviews and retired examples | [archive/](archive/); [launchd/](launchd/) is host-specific or historical, not the default Windows route |

## Root-level code by task

The root holds operational entrypoints and existing legacy modules. Put new
reusable modules in their owned area rather than adding them at the root. A new
root entrypoint must be explicitly listed in
[the root layout baseline](tests/fixtures/collector-root-layout.json); when a
legacy module moves, remove it from that baseline. The
[architecture test](tests/test_reporting_architecture.py) enforces this layout.

Start with the entrypoint, then follow its imports and the applicable guide:

| Work | Start here |
| --- | --- |
| Refresh orchestration and recovery | [cre_checkpoint_refresh.py](cre_checkpoint_refresh.py), [cre_checkpoint_series.py](cre_checkpoint_series.py), and [cre_refresh_pipeline.py](cre_refresh_pipeline.py) |
| Admission, ingest, and readback | [cre_gate.py](cre_gate.py), [cre_ingest.py](cre_ingest.py), and [cre_validate.py](cre_validate.py) |
| Observe changes separately from ingest | [cre_monitor.py](cre_monitor.py) and [monitor subsystem guide](../../../docs/firecrawl-ops/references/cre-monitor-subsystem.md) |
| Evidence and source-specific fields | [source_evidence/](source_evidence/), [source_fields/](source_fields/), and [document_text/](document_text/) |
| Runtime handoff and maintenance | [cre_code_handoff.py](cre_code_handoff.py), [cre_runtime_maintenance.py](cre_runtime_maintenance.py), and [windows/](windows/) |
| Run measurements and capacity | [cre_performance.py](cre_performance.py), [cre_resource_usage.py](cre_resource_usage.py), [capacity_c10/](capacity_c10/), and the [telemetry guide](../../../docs/firecrawl-ops/references/cre-performance-telemetry.md) |
| Source-specific repair or backfill | Search root `cre_repair_*` and `*_backfill*` files for the source, then read the corresponding operator guide before use |

[AGENTS.md](AGENTS.md) is the canonical agent guidance; [CLAUDE.md](CLAUDE.md) points to it. [START_HERE.md](START_HERE.md) contains detailed procedures and historical context. Use the [Windows runtime and checkout guide](../../../docs/firecrawl-ops/references/development-and-runtime-checkouts.md) for development, launcher, and WSL checkout roles.

Generated run data, credentials, and private receipts are not source code. Preserve their existing locations and ownership, keep them out of Git, and use ignored `.scratch/` directories for temporary agent work. The neighboring `../cre_scrapers/` tree contains legacy research and probes rather than the active collection path.
