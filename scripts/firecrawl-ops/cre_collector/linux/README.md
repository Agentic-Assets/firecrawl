# Linux VPS checkpoint-series launcher

The Linux collector runs the checkpoint series as an unprivileged systemd
service. See [AGENTIC-6915](https://linear.app/agenticassets/issue/AGENTIC-6915)
for the current host, release, enabled timers, production receipts and holds.
Verify live state before a handoff. The standard Firecrawl stack runs separately.

For the [production dashboard](../README.md#watch-production-in-color), use
`./scripts/firecrawl-ops/cre-watch.command --cloud` on the authorized Mac.
It reads the working directory of `cre-series-daily.service` at SSH connection
time and runs the viewer as `cre`. Reconnect after changing the service directory.
If an older pinned runtime lacks the board, the launcher uses a read-only
release in `/opt/cre-watch` with the same repository layout, including the
collector package and its parent limits module. Keep the release root-owned
and readable by `cre`. The service checkout takes precedence after upgrade.

Use the [restricted role migration](../../sql/022_cre_cloud_collector.sql)
only on the reviewed shared target with explicit approval. It creates a
NOLOGIN role. Provision credentials separately and check the full validator.
The cloud login cannot read downstream market classifications, so its market
summary count reads `not granted`. Listing and source checks still run.
A verified full refresh can replace child rows. The worker owns the eligibility
checks, and the credential has DELETE on those five child tables. Keep it private.
The [rollback](../../sql/022_cre_cloud_collector_rollback.sql) disables login
before revoking permissions. It does not reverse listing changes.

**Activation needs Cayman's recorded approval of the host, the service owner,
the credentials, the observation window and the rollback.** Until that approval
is recorded on the live refresh issue, use only the preview, `--output-dir`
and `--check-only` modes below.

**Sole writer.** The collector lock is local to one machine, so it cannot
serialize a cloud host and the Windows desktop. Exactly one of them may be an
active writer to the CRE database at any time. Before any production run
or `--enable`, disable and verify all Windows collection tasks. Drain active
Windows and WSL workers, including manual launches. Verify their process
groups are empty and no writer lock is held or unsettled. Never delete a
lock to clear this check. Match the last generation and all possible writes
to database jobs, listing readback and local receipts. Keep new starts off
while any outcome is uncertain. Record proof and the sole writer on the live
refresh issue first, since `Persistent=true` can trigger an immediate catch-up.
Reverse the same steps before Windows resumes.

| File | Role |
|---|---|
| `cre_series_launcher.py` | Admits one foreground series and dispatches `cre_checkpoint_series.py` |
| `install_systemd.py` | Renders the oneshot service and timer; installs or enables only on request |
| `cre_data_age_check.py` | Read-only age of the newest successful series result per source |
| `cre_failure_notify.py` | Sends an optional start post, terminal report or freshness alert |
| `provision_host.sh` | Prepares a fresh Ubuntu 24.04 server; stops short of activation |
| `verify_host.sh` | Read-only readiness check of a provisioned server |

## What the launcher reproduces from Windows

The contract is `windows/Invoke-CreGuardedTier.ps1 -Tier series`; the runner
keeps every guard it already owns.

| Behavior | Linux implementation |
|---|---|
| Startup budget | One 90-second budget for API readiness and host admission. Direct scopes skip the API wait; mixed scopes defer source readiness to the child. |
| Readiness | Anonymous `GET http://127.0.0.1:3002/`, 2-second request limit, 1-second retry, no redirect, proxy, cookie or credential. Failure records `local_api_not_ready_no_dispatch`. Docker is never started or restarted |
| Resource admission | Start-time floor on the smaller of host `MemAvailable` and all visible finite cgroup v2 memory headrooms (default 4 GiB, `--min-available-memory-gib` 1 to 64); CPU is sampled as a diagnostic only. The runner enforces `--max-host-cpu-percent 95` (sustained 60 seconds) and memory pressure for the whole run |
| Runner guards | Same pins as Windows: `--nice 15`, no resource recoveries, CPU 90% over 30 s sampled every 2 s, memory sustain 20 s sampled every 2 s |
| Per-source environment | Same pins as Windows (`FIRECRAWL_API_URL`, JLL, Cushman, Colliers and NAI pacing). `POSTGRES_URL*`, `CRE_ENV_FILE` and any inherited `FIRECRAWL_API_URL` are removed from the runner environment |
| Checkout identity | `--expected-sha` is required; the runner refuses a dirty checkout, a different HEAD or a SHA that is not an `origin` tip |
| Credentials | Explicit absolute `--env-file`. The launcher checks only that it is a regular file owned by the service user with mode 0600 or 0400; it never reads or prints it. No database URL appears on a command line |
| Work deadline | `--work-deadline-seconds` 30 to 86400, enforced by the runner |
| Overlap | A non-blocking `flock` refuses a second launcher with exit 73 (IgnoreNew). systemd also skips a timer trigger while the service is active |
| Exit codes | The runner's code is returned unchanged (124 deadline, 130 interrupt, 73 owner busy, 75 resource). Refusal before dispatch is 1, bad arguments 2 |
| Audit | `out/linux-launcher/<utc>-<id>.json`, mode 0600, atomic, at most 64 KiB, no environment values |

Source dependency policy is shared with the checkpoint runner. An all-direct
scope records API readiness as `not_required`; a mixed scope records `per_source`
and dispatches the complete requested scope. The child holds feeds that need an
unavailable scraper while eligible peers continue. Stack-only scopes retain the
90-second API wait. Host, credential and settlement controls still apply. This
requires the matching shared runner release and does not establish scheduled Linux
acceptance or activate a host.

`--check-only` takes one memory and CPU sample with no API request, audit or
dispatch. Check it as the service user after the stack has warmed up. It exits
75 below the floor and refuses admission if the runner's Linux pressure (PSI)
or cgroup v2 evidence is unavailable. The launcher refuses root.

## Source eligibility on a cloud host

`CLOUD_BLOCKED_SOURCE_KEYS` in `cre_series_launcher.py` excludes eight feeds
by IP policy (`cbre`, `colliers`, `colliers-main`, `daum-commercial`, `jll`,
`jll-investor`, `kidder-mathews`, `newmark`) and `marcus-millichap` pending
publisher authorization. An IP exception cannot lift the publisher hold.
Omitting `--sources` selects the remaining registry keys in registry order.
The launcher rejects `--sources all`. An IP exception requires `--allow-cloud-blocked-source KEY`
for that key and a one-line `--cloud-blocked-override-reason`, both recorded in
the audit. Never add proxies, stealth tooling, header spoofing or any other way
around a site's bot check: a blocked source stays excluded on the cloud host.

What the shared stack already does, on every host including Windows: the
Playwright service loads the `playwright-extra` stealth plugin for every page
(`apps/playwright-service-ts/browser_context.ts`), `sources/hanley.ts` falls
back to a scrape with `proxy: "stealth"`, and `hanley.ts` and
`lib/matthews-transport.ts` send a browser User-Agent. This kit adds none of
these and configures no proxy (`PROXY_SERVER` stays unset), so `proxy:
"stealth"` reaches the same local browser. Whether the server keeps the shared
plugin is an owner decision recorded on the live refresh issue.

### Adding productive feeds

Keep the default exclusions in place. For each permitted addition, record the
decision on AGENTIC-6915, verify ordinary source access and include the key in
the explicit daily `--sources` roster with its own
`--allow-cloud-blocked-source KEY` and the recorded override reason.
The installer derives the age unit from the same roster. Check both rendered
units and synchronize the [observer additions](../reporting/independent-freshness.md)
on both machines. A monitoring entry grants no collection rights.

For an approved DAUM subset, add `--admit-daum-verified-subset`. The launcher
resolves the shared runner's policy (default `tenure-and-empty-title-v2`) and
records the exact policy in its audit. Use uncapped sale and lease collection.
Omit DAUM's complete admission flag. Mixed feeds require pipeline mode.
Use [`--daum-subset-policy stable-cards-v3`](../../../../docs/firecrawl-ops/references/daum-verified-subset.md#repeated-public-search-cards)
to admit verified stable cards after three duplicate-only public inventories.
Keep inconsistent cards as private review evidence. A verified subset never
establishes disappearance or complete inventory.

## Automated provisioning

Use a fresh Ubuntu 24.04 x86_64 VM with systemd, Linux PSI, cgroup v2 and at
least 40 GiB free on the root disk. Allow 12 to 16 GB of RAM for the first
trial. The 8 GB minimum may leave less than the 4 GiB startup floor after the
stack starts. Keep the baseline until the comparison below passes.

Copy the reviewed script to the administrator account. Use the complete SHA
of a reviewed branch tip. The plan makes no changes.

```bash
bash provision_host.sh --sha "$SHA" --plan
# On the approved fresh trial host only
sudo bash provision_host.sh --sha "$SHA"
sudo bash /srv/cre/firecrawl/scripts/firecrawl-ops/cre_collector/linux/verify_host.sh --sha "$SHA"
```

The public fork uses HTTPS without a GitHub credential. An offline copy can
use `--bundle /root/firecrawl.bundle` with the reviewed branch tip. For a
private fork, pass an explicit GitHub SSH URL via `--repo-url`. On exit 3,
register only the printed public key for read-only repository access and
rerun. The administrator controls the deployment files in `/etc/cre-provision`.

Provisioning installs Docker Engine, Compose, Node 24 and the Slack chart
dependencies (`librsvg2-bin` and `fonts-dejavu-core`). Verification reports
missing chart support without blocking collection or text delivery. Provisioning enables
security updates, prepares swap, enables ufw for SSH and starts the five-service
Firecrawl stack at boot with the API bound to loopback. Confirm the provider firewall allows
SSH on TCP port 22 and test that port before provisioning. Never expose the API on the public network.

The administrator owns `/srv/cre`, its Git configuration and the clean
`/srv/cre/firecrawl` checkout. The unprivileged `cre` account has no sudo or
Docker access. It can write the npm cache, collector `node_modules` and `out`,
the unit review directory and its private configuration. Provisioning creates
an empty mode-0600 `/srv/cre/.config/cre/equire.env` if absent. It only renders
collector units to `/srv/cre/units-review/<reviewed-sha>/daily`. Inspect these as untrusted
review copies and regenerate from the reviewed checkout for any approved install.

Verification checks the running API build against the checkout, loopback
ingress, resources and absence of installed collector schedules. It tests a real
`/v2/scrape` separately from the direct Interra sample and its
`cre_ingest.py --dry-run`. Neither needs database access. A verification
with `--skip-stack` or `--no-probe` is partial (exit 3 if otherwise clean).
Only full verification with all checks passed exits 0.

## Manual use

The review units and lean comparison pin the three eligible pilot feeds.
Keep the list explicit in manual commands too. Without it the launcher selects
every eligible feed. Record Marcus & Millichap as held against the four-feed
pilot and hold any other feed that denies access.
The write example below requires a separately approved supervised trial with
a disposable database. Supply `POSTGRES_URL_NON_POOLING` through the approved
credential channel only after that decision.
The lean comparison samples sales only. Check leases separately where supported.
Neither the plan nor a passing comparison authorizes a production run.

```bash
sudo -iu cre
cd /srv/cre/firecrawl/scripts/firecrawl-ops/cre_collector
python3 linux/cre_series_launcher.py --check-only
# Stop here unless a disposable database trial has been approved.
python3 linux/cre_series_launcher.py --expected-sha <full-reviewed-sha> \
  --work-deadline-seconds 21600 --acknowledge-database-writes \
  --env-file /srv/cre/.config/cre/equire.env \
  --sources cushman-wakefield,lee-associates,svn --pipeline
```

On native Linux, `--pipeline` defaults to **four collection slots and one
database writer**. The [resource checks](../START_HERE.md#opt-in-stage-overlap)
can limit new starts to three or two. The launcher audit records the ceiling
as `sourceWorkers`. Check observed overlap and sampled available memory in the
run report. To return to two on a fresh run, use `--pipeline --source-workers 2`.
Already running work and explicit unit settings stay unchanged.

The other controls are `--source-workers 1-4`, `--concurrency 1-6` (default 1
per source), `--page-cap`, `--attempts-per-source` (default 3), repeatable
`--admit-current-inventory-source KEY`, the Savills-only
`--admit-baseline-hold-additively` and `--admit-foundry-first-seen`.

`--admit-foundry-first-seen` is off by default. It adds qualified new Foundry
listings that a partial run otherwise holds. Before turning it on, read what it
would add from a finished run, without writing anything:
`python3 -m foundry.preview --run-dir RUN_DIR --env-file ENV_FILE`.
In that preview, look for the same building under another spelling: "100 Sample
St" and "100 Sample Street", or an address with and without a suite, are not
matched, and neither is a stored row with no address.
Remove the flag to stop adding; the run receipt names every added row.

### Keeping long feeds off the end of the queue

Workers pull from one queue. When a slot opens, the dispatcher picks the next
eligible feed. Shared providers can make more workers idle. For example, Lee
and SVN both use Buildout, so the three-feed pilot can occupy at most two
collection slots. Writes stay serial.

For a fresh comparison, keep exactly the approved keys in `--sources`. Put a
known slow feed first, a short independent feed second, then the next long
independent feed. This also works when historical timing is missing or a
previous job failed. Never alter an in-progress generation or replay a
committed job to change its position.

For a supervised dispatch comparison on the approved disposable target, add
`--duration-priority` to a fresh `--pipeline` run without a page cap. This
experiment defaults to two slots and rejects other explicit widths. The
launcher records the choice as `durationPriority` in its audit. The
runner moves the longest measured feed forward and favors short work next.
It uses only matching settled history with verified, single-attempt timings.
Unknown feeds keep their positions, so a failed slow feed at the end can
still finish last. Check the parent manifest's `pipeline_dispatch.order` and
`duration_history` to verify a reorder. A true audit flag alone only records
the request. Compare first and last verified writes, coverage, resource use
and provider refusals with the same inputs before promotion. Deadline recovery still
takes precedence, and provider pacing, host guards, source admission and
serial writes with exact readback still apply. Omit the flag on the next run
to restore the usual dispatch policy.

## systemd units

```bash
# Preview (writes nothing)
python3 linux/install_systemd.py --name daily --user cre --on-calendar '*-*-* 07:30:00 UTC' \
  -- --expected-sha <sha> --work-deadline-seconds 21600 --acknowledge-database-writes \
  --env-file /srv/cre/.config/cre/equire.env \
  --sources cushman-wakefield,lee-associates,svn --pipeline
# Review copy, then after approval: --install (copies + daemon-reload only),
# and --install --enable to enable and start both timers.
```

The installer validates the launcher arguments with the launcher's own parser,
writes create-only (an existing unit with different content is refused) and
derives the checkout path from its own location, so run it from the administrator-owned
checkout. The series service uses `Type=oneshot` with `Restart=no`,
`TimeoutStartSec` equal to the work deadline plus a settle margin (default 900
seconds, 60 to 3600), `KillMode=mixed` and `TimeoutStopSec=120`. A stop sends
SIGTERM to the launcher, which forwards it once to the runner for cooperative
cancellation.

Missed starts: `Persistent=true` (the default, matching the Windows catch-up)
runs one start after the host was down at a scheduled time; several missed
times collapse into that one run. `--no-persistent` drops missed starts. A
trigger that fires while the previous run is still active is skipped, never
queued.

Stop one run with `sudo systemctl stop cre-series-<name>.service`, or with the
runner's stop helper using the `series_dir` and `invocation_id` it printed to
the journal (`journalctl -u cre-series-<name>`):
`python3 cre_stop_checkpoint_series.py --series-dir <dir> --invocation-id <id> --wait-seconds 300`.

## Slack results

For `#cre-pipeline`, include `--notify-env-file /srv/cre/.config/cre/notify-bot.env`
before the installer's `--` separator. Use `--pipeline` after the separator for
multiple feeds. See [Slack setup](../slack-setup.md#linux-cloud-results).
The series unit starts a separate Slack service in parallel with preflight.
Its start post means startup checks are beginning. It does not guarantee
collection or a database write. With the matching bot notifier, `--starting --follow`
edits that post in place using local evidence from the same invocation.
The launcher publishes the runner identity before waiting. If that optional
snapshot fails, collection and terminal reporting still proceed. The
`cre-start@cre-series-<name>.service.service` instance uses `Type=exec` and
`RuntimeMaxSec` equal to the series budget. Terminal hooks order after exec
and do not wait for the progress loop. No timer is added.

Review the generated instance and install only with the matching notifier
after host approval. The named instance takes precedence over the older
shared start template. To roll back, drain the run and restore the prior
unit set and notifier together.

The terminal service posts a summary with
replies for exceptions, brokerages and measured diagnostics when available.
List every brokerage on its own bullet with its count or status. Show
unverified, pending and partial feeds first. Never combine multiple brokerages
on a line or omit a feed to shorten a long summary.
“Finished with partial coverage” means the run exited successfully and
every selected feed had verified saves, but some inventories were incomplete.
Unverified feeds, failed runs and partial feeds with zero saves still warn.
The data-age service reports failures only. Keep raw errors, secrets and
individual listing data out of the channel. Notification failure
leaves the collector exit unchanged. Without this option no Slack message is sent.

The notifier matches the triggering systemd invocation to the launcher audit
and the exact child process, then checks its settled receipt and database
readback evidence. Exit zero alone cannot produce a green result. A verified
subset stays partial. Counts are per brokerage and cannot be summed as unique
properties. An interrupted, failed or unsupported run can leave valid writes.
Reconcile the specific run before retrying. Serial mode supports counts for
one feed only. Use the series report for other serial runs.

Preview a specific supervised result within five minutes of completion. Pass
the basename from `out/linux-launcher/` and never select a file by recency.
The preview needs no credential. Manual reviews are labeled separately.

```bash
python3 linux/cre_failure_notify.py --unit cre-series-daily.service --starting --dry-run
python3 linux/cre_failure_notify.py --unit cre-series-daily.service --audit "$AUDIT_NAME" --thread-preview
```

For a missing post inspect the collector and notification journals with
`journalctl -u cre-start@cre-series-daily.service.service -u cre-result@cre-series-daily.service.service -u cre-notify@cre-series-daily.service.service`.
The repeated suffix comes from passing the full service name as the instance.
Keep the success and failure templates distinct. On systemd 255 a shared target for both
outcomes lost the triggering invocation ID in the host test. A missing credential causes a notifier
failure. Check the intended channel after transport acceptance. A machine
that never starts cannot alert on its own outage.

## Claude runner operations (`cre-ops`)

Claude Code runner threads on vps-cre (Linux users `claude-runner-*`, group
`claude-runners`) have no general sudo. [`cre-ops`](cre-ops) is the one root
command they may run, installed at `/usr/local/sbin/cre-ops` with
`/etc/sudoers.d/claude-runner-ops`
(`%claude-runners ALL=(root) NOPASSWD: /usr/local/sbin/cre-ops, /usr/local/sbin/cre-ops *`).
`sudo cre-ops help` lists the commands:

- Read-only: `status`, `logs <series|data-age|stack|notify|result>`, `stack-logs <service>`,
  `series [id]`, `check` and `history`. Output is redacted.
- Changes, refused while a series runs: `deploy <sha>`, `rollback`, `start` and `restart-stack`.
  `deploy` accepts only a commit on `origin/main`. It moves the `cre-series-daily`
  pin, reloads and runs `--check-only`, and reverts if that check cannot run.
  While a batch audit is pending it only moves forward.

It never stops a running series, edits locks or prints secrets. Actions are logged
to `/var/log/cre-ops.log`, and deploy history and unit backups are kept in `/var/lib/cre-ops`.
To change it, edit this file, review it, then
`sudo install -o root -g root -m 755 cre-ops /usr/local/sbin/cre-ops`.

## Rollback and writer handoff

1. Disable new starts. For the daily example use
   `sudo systemctl disable --now cre-series-daily.timer cre-data-age-daily.timer`.
   Confirm both timers are disabled and inactive. Check any other scheduled
   instances and manual launches too. Disabling a timer leaves a running
   service alone.
2. Let any active series finish. Inspect
   `systemctl show cre-series-daily.service cre-data-age-daily.service -p ActiveState -p SubState -p MainPID -p Result`
   and the journal. A oneshot can still be running while activating. If a stop
   is unavoidable, use the approved interruption procedure and treat its last
   write as unresolved until checked. Preserve the launcher audit and runner
   receipts. Never delete a lock to make a handoff appear safe.
3. Confirm both services have stopped, their worker groups are empty, and no
   collector or writer owns the host locks. Reconcile the last generation
   against database jobs and listing readback, including interrupted sources.
   Keep other writers disabled while settlement is uncertain. Check for
   `.batch-audit-pending.json` beside the canonical collector lock, including
   a broken symlink or unreadable record. If present, keep the audit-aware
   version and resolve the outstanding full audit before rolling back. An older
   version cannot enforce this check. Never remove the record by hand.
4. Remove only the reviewed units for this instance. Keep a shared notifier
   used elsewhere. Run `sudo systemctl daemon-reload` and recheck the timers.
   Record the evidence and sole writer on the recovery issue before the next
   host starts. Reversing the schedule cannot undo database writes.

## Data age

```bash
python3 linux/cre_data_age_check.py                      # cloud-eligible sources, 36 h limit
python3 linux/cre_data_age_check.py --sources svn,srs --max-age-hours 24 --json
CRE_ENV_FILE=/srv/cre/.config/cre/equire.env bash cre_status.sh --scheduler external --expected-sha <sha>
```

The check reads existing series manifests only. Stale, future-dated or
missing successful receipts trigger exit 1 and a failed timer service in
`systemctl --failed`. Verify database freshness separately.
On an age warning, Slack shows a new read of the monitored roster at
the default 36-hour threshold. A custom unit can use a different roster or
threshold. “Freshness unknown” means the notifier could not confirm a gap.
Neither message establishes a collector outage. Check the timer and the
latest database receipts before retrying.
`cre_status.sh --scheduler external` adds the database, lock, API and checkout
view; its legacy monitor/enrich/weekly warnings are expected on a series-only
host and are not by themselves a failed series refresh.

## Lean profile (opt-in, trial only)

On a dedicated synchronous scrape stack, test only one change at a time.
`docker-compose.lean.yaml` sets `NUQ_WORKER_COUNT=0`. The collector uses
synchronous `/v2/scrape`. Keep browser capacity, the other workers and all five
services unchanged. Never use this profile on a shared API with queued jobs.
Provisioning always uses the baseline.

```bash
python3 linux/lean_ab_trial.py                         # plan only
python3 linux/lean_ab_trial.py --sources cushman-wakefield,interra-realty
```

Add `--run` as administrator only on a supervised, idle trial host. Use the
default local Docker context and socket at `/var/run/docker.sock`. The trial
pins that socket for all changes, inspections and restoration. It checks both
resolved API port mappings before changing the stack and verifies the running
API publishes only `127.0.0.1:3002` over TCP.
The tool checks for active collectors, scheduled services and writer locks before
changing the stack. It runs baseline, lean and baseline again, collecting
bounded sales as the service user without database credentials. It attempts
to restore the baseline while idle. SIGINT and SIGTERM let the current
collection finish within its 30-minute deadline and 10-second stop grace,
then prevent further collection. After a profile change the trial attempts to restore the
baseline and verifies API readiness, pinned configuration and containers.
A successful profile check writes `baseline-restore.json` even if the
comparison stops early. This alone does not qualify a profile. If Compose
fails or times out, a daemon operation may remain outstanding. No
competing restore is started. If the receipt is missing after a change,
keep the trial stopped, confirm the operation has settled and check the
active profile before restoring the baseline on an idle host.
Evidence defaults to `/var/lib/cre-lean-trial` under an administrator-owned path.

Each profile must return the IANA reference in a fresh loopback `/v2/scrape`
request, even when testing direct feeds only. The lean comparison requires all
three eligible pilot feeds and exactly the requested sample size per feed,
even if a site exhausts its inventory. Smaller scopes are diagnostic only.
Each pilot sample has its own generation and private Buildout cache.
The comparison checks unique IDs and observation times within that sample.
Lee and SVN fetch the paginated inventory before the output cap applies.
For a quick first-page check use `python3 cre_sample.py lee-associates svn`
instead. The full comparison does not retry a failed collector in later
profiles. A settled Buildout stop (104) holds the shared Buildout feeds
for the rest of that trial. Independent feeds continue. Unknown provider
cleanup (105) stops all further trial collections.
Check `held_by` in `report.json` for the triggering source and its run for the
exit code. Either provider exit can leave a private `.rejected.json`
artifact, never used for comparison. If every feed is held, the trial skips
the remaining profile changes and restores baseline. A held trial cannot pass.

Direct requests can bypass Firecrawl. Service totals cover the five
containers, while host memory also reflects the collector. Cushman requests uncached
search and rendered detail, so switching to inventory only cannot pass.
A pass also requires matching listings and broker fields, no failed details,
complete memory samples for all five services, no restarts
and at least 4 GiB of host memory available throughout sampling.
Before changing the stack, the trial pins both API configuration hashes. It
verifies the running API matches its profile and keeps the same image across three distinct API
containers, with five workers (default or explicit), zero, then five. The four
dependencies must retain their container, image and start time across rounds.
A changed stack or missing telemetry invalidates the comparison. A failed
container check can abort before a report is written. Check the terminal
error and confirm restoration before trying again. A failed
probe or nonmatching output produces `not_comparable` even if the raw peak
figures look favorable.

The trial reads Linux cgroup v2 `memory.current` for all five full container
IDs and host `MemAvailable` at a nominal 100 ms interval. Use rootful Docker
with the default cgroupfs or systemd parent. Missing or ambiguous paths
invalidate the trial. Each source needs two or more complete sweeps while its
collection command is running. Setup and artifact copying do not count. The report
records the interval and metric. These are sampled charged bytes including
file cache. Compare only within this run because older Docker CLI results
discounted cache. The peak sum from a single sweep must fall below both
baselines by more than their spread. The report preserves source data and
ignores collector clocks only in comparisons. Baseline drift or an otherwise passing subset exits 3.
Invalid evidence, mismatches or insufficient savings fail (exit 1). The
report's `pilot_qualified` field covers only this bounded comparison of sales.
Check leases, coverage and host capacity separately.

## Not ported

- Monitor and enrich incremental tiers: series only.
- Windows stdout/stderr capture files: journald captures the runner output.
