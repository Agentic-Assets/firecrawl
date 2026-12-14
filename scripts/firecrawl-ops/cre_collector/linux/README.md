# Linux VPS checkpoint-series launcher

Code and offline tests for running the CRE checkpoint series on an Ubuntu 24.04
host under systemd. Nothing in this folder is deployed, enabled or scheduled.

**Activation needs Cayman's recorded approval of the host, the service owner,
the credentials, the observation window and the rollback.** Until that approval
is recorded on the live refresh issue, use only the preview, `--output-dir`
and `--check-only` modes below.

**Sole writer.** The collector lock is local to one machine, so it cannot
serialize a cloud host and the Windows desktop. Exactly one of them may be an
active writer to the CRE database at any time. Before any production run on
this host, freeze and verify the Windows scheduled tasks (disabled, not only
idle) and record the sole writer on the live refresh issue. Reverse the same
steps before Windows resumes.

| File | Role |
|---|---|
| `cre_series_launcher.py` | Admits one foreground series and dispatches `cre_checkpoint_series.py` |
| `install_systemd.py` | Renders the oneshot service and timer; installs or enables only on request |
| `cre_data_age_check.py` | Read-only age of the newest successful series result per source |
| `cre_failure_notify.py` | Optional Slack alert started by `OnFailure=` when a series or data-age run fails |
| `provision_host.sh` | Prepares a fresh Ubuntu 24.04 server; stops short of activation |
| `verify_host.sh` | Read-only readiness check of a provisioned server |

## What the launcher reproduces from Windows

The contract is `windows/Invoke-CreGuardedTier.ps1 -Tier series`; the runner
keeps every guard it already owns.

| Behavior | Linux implementation |
|---|---|
| Startup budget | One 90-second budget for API readiness and host admission. Direct scopes skip the API wait; mixed scopes defer source readiness to the child. |
| Readiness | Anonymous `GET http://127.0.0.1:3002/`, 2-second request limit, 1-second retry, no redirect, proxy, cookie or credential. Failure records `local_api_not_ready_no_dispatch`. Docker is never started or restarted |
| Resource admission | Start-time `MemAvailable` floor (default 4 GiB, `--min-available-memory-gib` 1 to 64); CPU is sampled as a diagnostic only. The runner enforces `--max-host-cpu-percent 90` and memory pressure for the whole run |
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
dispatch, and exits 75 when the floor is not met. The launcher refuses to run
the collector as root.

## Source eligibility on a cloud host

`CLOUD_BLOCKED_SOURCE_KEYS` in `cre_series_launcher.py` is the one list of
sources that block cloud IP ranges: `cbre`, `colliers`, `colliers-main`,
`daum-commercial`, `jll`, `jll-investor`, `kidder-mathews`, `newmark`. Omitting
`--sources` selects every other registry key in registry order; `--sources all`
is refused. Selecting a blocked key requires `--allow-cloud-blocked-source KEY`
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

## Automated provisioning

`provision_host.sh` performs the bootstrap below on a fresh Ubuntu 24.04 x86_64
server (8 GB memory, 40 GB free disk or more) and stops short of activation:

```bash
# Copy linux/provision_host.sh to the server first, then as root:
sudo bash provision_host.sh --sha <full-reviewed-sha>            # GitHub (read-only deploy key)
sudo bash provision_host.sh --sha <sha> --bundle /root/firecrawl.bundle   # or a git bundle
sudo bash linux/verify_host.sh --sha <sha>                       # from /srv/cre/firecrawl/scripts/firecrawl-ops/cre_collector
```

It installs Docker from Docker's signed apt repository (key fingerprint
checked), Node 24 from nodejs.org (SHA-256 checked), a swap file and ufw;
creates the `cre` user; checks out the reviewed SHA; runs `cre_setup.sh
--no-smoke`; builds the Firecrawl stack and starts it through
`cre-firecrawl-stack.service` (loopback only, starts at boot); creates an
empty 0600 `equire.env`; and renders the series units into
`/srv/cre/units-review/daily` without installing them. On the GitHub path the
first run prints a public key and exits 3: add it as a read-only deploy key and
rerun. GitHub's host key is pinned, not scanned. Every step is idempotent, and
`--plan` lists the steps without changing anything. It never writes a database
credential, installs or enables a series timer, or runs a collection that
writes to the database.

`verify_host.sh` is read-only. It checks the host, the clean checkout at the
SHA, the credential file's mode and owner (never its contents), that the units
are rendered and not installed, the launcher's `--check-only` admission, the
stack unit, the loopback-only API, the ingress check, and a no-database probe:
three `interra-realty` listings collected through the local API and passed to
`cre_ingest.py --dry-run`, which builds the SQL without connecting. It exits 0
only when every check passes.

## Ubuntu 24.04 bootstrap

These are the manual steps `provision_host.sh` automates. Run them as the
administrator account. They pull public packages only; never
copy production Firecrawl configuration onto the host.

1. Base packages: `sudo apt-get update && sudo apt-get install -y ca-certificates curl git python3 postgresql-client ufw`.
2. Docker Engine and the compose plugin from Docker's apt repository
   (docs.docker.com/engine/install/ubuntu): install `docker-ce docker-ce-cli
   containerd.io docker-buildx-plugin docker-compose-plugin`, then confirm
   `docker compose version` is 2.24.4 or newer (the loopback override needs it).
   The packaged `docker.service` starts the daemon at boot; the launcher only
   waits for the API.
3. Node 24 from the official Node.js distribution or NodeSource, because the
   collector runs `collect.ts` through `npx tsx`. Pass node's directory to the
   unit with `--path` if it is not under `/usr/bin`.
4. Firewall: `sudo ufw default deny incoming`, `sudo ufw default allow outgoing`,
   `sudo ufw allow OpenSSH`, `sudo ufw enable`. Docker-published ports bypass
   ufw, so the loopback binding below is the control that keeps port 3002
   private.
5. Firecrawl stack from the operational checkout, bound to loopback:
   `docker compose -f docker-compose.yaml -f docker-compose.loopback.yaml config`
   to check, then the same files with `up -d api`. Confirm with
   `ss -ltnp | grep 3002` (only `127.0.0.1:3002`) and
   `python3 scripts/firecrawl-ops/firecrawl_ingress_check.py --api-url http://127.0.0.1:3002`.
6. Service user without sudo and outside the `docker` group (that group is
   root-equivalent and the series never calls Docker):
   `sudo adduser --system --group --home /srv/cre --shell /bin/bash cre`.
7. As `cre`, clone the repository into `/srv/cre/firecrawl`, check out the
   reviewed SHA on `main`, keep the tree clean, and run the collector setup from
   [SETUP.md](../SETUP.md#cre_setupsh-run-this-first).
8. Credentials as `cre`: `install -d -m 0700 ~/.config/cre` and
   `install -m 0600 /dev/null ~/.config/cre/equire.env`, then provision the
   value through the approved credential channel. The file holds one key; this
   template shows the name only:

   ```dotenv
   # ~/.config/cre/equire.env  (mode 0600, owner cre, never committed or printed)
   POSTGRES_URL_NON_POOLING=
   ```

## Manual use

The review units and lean comparison default to the four proposed pilot feeds.
Keep this list explicit in manual commands too. Without it the launcher selects
every eligible feed. Use a disposable database for the supervised trial.
The lean comparison samples sales only. Check leases separately where supported.
Neither the plan nor a passing comparison authorizes a production run.

```bash
cd /srv/cre/firecrawl/scripts/firecrawl-ops/cre_collector
python3 linux/cre_series_launcher.py --check-only
python3 linux/cre_series_launcher.py --expected-sha <full-reviewed-sha> \
  --work-deadline-seconds 21600 --acknowledge-database-writes \
  --env-file /srv/cre/.config/cre/equire.env \
  --sources cushman-wakefield,lee-associates,marcus-millichap,svn --pipeline
```

Pipeline options match Windows: `--pipeline`, `--source-workers 1-4` (default
2), `--concurrency 1-6` (default 1), `--page-cap`, `--attempts-per-source`
(default 3), repeatable `--admit-current-inventory-source KEY` and the
Savills-only `--admit-baseline-hold-additively`.

## systemd units

```bash
# Preview (writes nothing)
python3 linux/install_systemd.py --name daily --user cre --on-calendar '*-*-* 07:30:00 UTC' \
  -- --expected-sha <sha> --work-deadline-seconds 21600 --acknowledge-database-writes \
  --env-file /srv/cre/.config/cre/equire.env \
  --sources cushman-wakefield,lee-associates,marcus-millichap,svn --pipeline
# Review copy, then after approval: --install (copies + daemon-reload only),
# and --install --enable to enable and start both timers.
```

The installer validates the launcher arguments with the launcher's own parser,
writes create-only (an existing unit with different content is refused) and
derives the checkout path from its own location, so run it from the service
user's checkout. Rendered units are `Type=oneshot` with `Restart=no`,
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

Failure alert (optional): pass `--notify-env-file /srv/cre/.config/cre/notify.env`
to the installer. Both services then get `OnFailure=cre-notify@%n.service`, and
the installer also installs the `cre-notify@.service` template, which is never
enabled. When the series or data-age service fails, `linux/cre_failure_notify.py`
posts one Slack message naming the host, the failed unit and the UTC time, with
a `journalctl -u <unit>` hint. It never sends the webhook URL, environment
values or any journal or collector output. The file holds one key,
`SLACK_WEBHOOK_URL=https://hooks.slack.com/services/...`, must be mode 0600
(owner root or `cre`), and must not be the database credential file. A missing
file makes the alert unit fail rather than skip the alert. Check the wording
with `python3 linux/cre_failure_notify.py --unit cre-series-daily.service --dry-run`;
after `--install`, test delivery with
`sudo systemctl start cre-notify@cre-series-daily.service`. Without the flag,
the journal and the data-age unit's failed state are the only visible signal.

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
   Keep other writers disabled while settlement is uncertain.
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

The check reads existing series manifests only and exits 1 when a source is
stale or has no successful result; its timer unit then shows as failed in
`systemctl --failed`. It reports local artifact age, not database readback.
`cre_status.sh --scheduler external` adds the database, lock, API and checkout
view; its legacy monitor/enrich/weekly warnings are expected on a series-only
host and are not by themselves a failed series refresh.

## Lean profile (opt-in, trial only)

The collector calls only synchronous `POST /v2/scrape`, which runs inside the
api process with `skipNuq`. `docker-compose.lean.yaml` therefore drops the five
NuQ queue workers, lowers browser pages from 4 to 3, shrinks the unused 8G `/dev/shm`
and swaps the RabbitMQ management image for the core one. `provision_host.sh`
does not use it. Adopt it only after this passes on the trial server:

```bash
sudo python3 linux/lean_ab_trial.py            # prints the plan only
sudo python3 linux/lean_ab_trial.py --run      # baseline, lean, baseline again
```

It records peak memory per container and the host's lowest MemAvailable for
each run, and compares normalized listings. Exit 0 requires every selected
source to match, successful collection exits, valid source-bound artifacts and
error-free memory observations with at least 4 GiB host MemAvailable in every
profile and for each source. The check compares referenced broker fields and
rejects failed details, duplicate listing URLs, and empty or short partial
samples. An intentional max-items cap is allowed. Baseline drift makes the
trial inconclusive (exit 3) even if other sources match. Invalid evidence or
mismatches return 1. This compares only the selected bounded sale samples.
It restarts the stack, so run it before any
series timer is enabled. The stack unit already starts only `api` and its four
dependencies; the experimental FoundationDB services stay down. The queue,
extract, prefetch and reconciler processes in the api container also go unused
by this collector, but the harness always starts them; removing them needs a
harness change and is not attempted here. Because the service user has no
Docker access, a refresh's resource and observability evidence records Docker
gaps instead of container figures; those calls never fail the run.

## Not ported

- The Windows Slack sender and its admission binding: Linux uses the optional
  `OnFailure=` alert above instead.
- DAUM verified-subset admission: `daum-commercial` is cloud-blocked.
- Monitor and enrich incremental tiers: series only.
- Windows stdout/stderr capture files: journald captures the runner output.
