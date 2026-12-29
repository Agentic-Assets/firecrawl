# CRE Collector Start Here

For a short map of active code, tests, operations, and historical material, see [README.md](README.md).

**Watching production?** Run `./scripts/firecrawl-ops/cre-watch.command --cloud`
from the repository root. Check [AGENTIC-6915](https://linear.app/agenticassets/issue/AGENTIC-6915)
for the sole writer, current scope and verification. Keep desktop tasks disabled
while the Linux writer is active.

**Watching local samples?** Use
`./scripts/firecrawl-ops/cre-watch.command` for local feed checks. Add
`--candidates` for the candidate board. See [the dashboard guide](README.md#watch-local-feed-checks)
for reruns, isolated clones and controls. For a checkpoint series, run
`python3 cre_series_status.py --watch 5` from the collector directory.

For a reviewed Windows/Ubuntu **code-only handoff**, follow the maintained
[checkout and runtime handoff procedure](../../../docs/firecrawl-ops/references/development-and-runtime-checkouts.md#moving-a-reviewed-build-to-a-runtime).
The foreground tooling defaults to offline preview. Observation, independent
authorization, apply and independent postreadback are distinct gates. This route
does not authorize a refresh, dependency installation, source/data acceptance,
task scope/cadence expansion or changes to another host.

> **Current ownership, 2026-07-11:** GetCREdata is the sole production OM
> extraction writer. `om_parse.py --apply` fails closed with exit `78`, and
> `cre_enrich.py` has no OM-parse invocation. The dated snapshots below are
> historical records, not authorization to reactivate that writer.
>
> **Current operational handoff:** For supervised listing refreshes, use the
> strict-refresh procedure below and the current execution evidence on
> [AGENTIC-2902](https://linear.app/agenticassets/issue/AGENTIC-2902).
> Dated files under `tasks/` are historical evidence, not a live status ledger.
> The July 11 operator runbook remains historical scheduler-recovery and
> OM-canary context only. Always obtain live scheduler, lock, manifest, and
> database readback evidence before acting.
> Unattended scheduled operation is a goal, not blanket current acceptance; see
> [the operating goal and acceptance](../../../docs/firecrawl-ops/references/guarded-incremental-tiers.md#unattended-operating-goal).

> **Collector implementation:** Source adapters and ingest implementation live
> here (`collect.ts`, `sources/*.ts`, `cre_ingest.py`). For supervised refreshes,
> use `cre_checkpoint_refresh.py` or `cre_checkpoint_series.py`; `cre_daily_update.sh`
> is a legacy backstop, not the default supervised entrypoint. `../cre_scrapers/brokers/`
> is legacy reference code, not a source of board updates.

For provider, endpoint, or page-layout variations, follow the source-backed
[brokerage completion and evidence guidance](../../../docs/firecrawl-ops/references/cre-brokerage-completion-playbook.md)
before changing an adapter. Current runtime and source-specific contracts
remain in this guide and `sources/AGENTS.md`.

For adapter completeness and reported UI data gaps, use the
[comprehensive listing fidelity standard](../../../docs/firecrawl-ops/references/cre-brokerage-completion-playbook.md#comprehensive-listing-fidelity):
trace fresh public detail through artifacts, normalized/raw fields, children and
consumer display; counts alone do not prove information fidelity.

The operating goal is to keep valid listing peers moving when an individual
record fails, retain prior listing details and record disappearance/reappearance
from a complete source inventory without guessing the reason. A partial or
failed enumeration cannot establish that a listing disappeared. The current
scheduled additive refresh does not yet record every disappearance or preserve
every prior raw field and child version. See
[AGENTIC-5337](https://linear.app/agenticassets/issue/AGENTIC-5337) and
[AGENTIC-5255](https://linear.app/agenticassets/issue/AGENTIC-5255) for the
implementation and verification work.

## Agent rule: verify counts before you quote or edit them

Board totals, source counts, test counts, and scheduler state are point-in-time
evidence. Before quoting them in docs, commits, or handoffs, run the relevant
read-only preflight and test commands, then label any refreshed snapshot with
its date. Never treat a historical launchd statement as live proof.

```bash
cd scripts/firecrawl-ops/cre_collector
bash cre_status.sh                    # read-only scheduler and marker preflight
# Ubuntu/WSL uses external scheduler mode instead of the macOS command above:
# bash cre_status.sh --scheduler external
```

Obtain test counts only from a genuine standalone `git clone --no-hardlinks`,
never the runtime checkout or its worktrees. Follow the dependency-complete
[isolated verification recipe in SETUP.md](SETUP.md#isolated-verification).

## Strict listing refresh

**When Firecrawl is unavailable.** The guarded checkpoint runner skips the
scrape probe only for an entirely direct HTTP selection. See the verified keys
in [source dependencies](scheduling/source_dependencies.py). New, mixed and
fallback adapters require a healthy scraper. Direct sources still need the
normal toolchain, resource guards, database validation and writer protection.

A mixed pipeline keeps the full requested scope. A settled scraper outage
holds dependent sources before collection while direct peers can proceed.
The job stays incomplete. A serial series may continue after a fresh child
returns exit 88 with matching pre-collection evidence and confirmed settlement.
An interrupted or uncertain write still stops the writer. A single multi-source
refresh without pipeline mode still requires the whole prepared cohort before
ingest. Rerun held sources on the next healthy cycle.

Native Windows task admission still requires the API before launching the
runner. Qualification of the Linux launcher is tracked in AGENTIC-6915.
See [prebuilt scraper releases](../../../docs/firecrawl-ops/references/prebuilt-scraper-release.md)
and the [independent freshness check](reporting/independent-freshness.md).

Use `cre_checkpoint_refresh.py` for an operator-requested full refresh. It
collects, validates, gates, and dry-runs each source into a resumable manifest.
Default serial mode stops on a refused source gate and requires the complete
prepared artifact set to pass its aggregate gate before additive live ingest.
Opt-in pipeline mode applies those gates to each sealed unit before its serial
writes and audit, while other sources may collect. The pipeline first
checks each validated artifact's source gate before sealing.
Exactly bound standard `hold` and `first_seen` refusals become terminal
`gate_blocked` and `baseline_seed_required` source failures; other eligible
sources continue. Their artifact and gate evidence remain in the checkpoint,
outside sealed membership. Malformed, foreign, changed or unknown evidence,
failed admission proof and unresolved writes stop all lanes. After sealing,
a failed ingest can release the writer only after the owner and worker have
settled and the attempt-bound rollback checks prove that nothing committed.
For Essex, an uncapped pipeline capture with matching archive and sitemap
proof can refresh a verified subset around historical identity conflicts. The
checkpoint binds the original source gate and the held parent, index and child
footprints. The writer rechecks the partition under the lifecycle locks before
writing its disjoint peers, and exact database readback qualifies those peers.
A missing witness, overlap or all-held cohort stays held. The subset carries
no baseline, lifecycle or absence authority. See
[AGENTIC-5272](https://linear.app/agenticassets/issue/AGENTIC-5272).
This adds a baseline read, artifact/report hashes and code identity checks per
candidate. The monolithic `cre_daily_update.sh` is a legacy backstop, not the proof path for a
source-fresh detail sweep or a new Windows schedule. For explicit-source,
bounded inventory/enrichment trials, see the
[guarded incremental guide](../../../docs/firecrawl-ops/references/guarded-incremental-tiers.md).
Scheduling and full-source acceptance remain separately gated.

### Opt-in stage overlap

The same foreground pipeline runs on macOS and Linux/WSL. Serial behavior is
still the default on both hosts. Opt in with `--pipeline`; its brokerage-slot
setting is `--source-workers` (1–4). Native Linux defaults to four collection
slots. macOS, Windows/WSL and the two-worker `--duration-priority` comparison
default to two. On an eligible series resume, omitting the width keeps the
recorded worker count. An explicit width must match. Database transactions
remain serial.

```bash
python3 cre_checkpoint_series.py --pipeline --source-workers 2 \
  --sources interra-realty,faris-lee \
  --admit-current-inventory-source interra-realty \
  --admit-current-inventory-source faris-lee \
  --env-file "$HOME/.config/cre/equire.env"
```

This example performs additive database writes when run. Use an explicitly
approved finite source selection and reviewed clean SHA. Every source requiring
current-inventory admission needs its own repeated exact key. Family names and
`all` never grant admission. Existing historical-baseline certificates retain
all existing requirements. Serial resume requires the identical source order,
worker setting, admissions, target and generation. Once pipeline state is
recorded, `--resume` refuses mixed-stage replay; settle and reconcile the exact
generation and any uncertain writes before deciding the next invocation.

One refresh owner keeps collecting while owned artifact inspection and database
commands wait. Buildout shares one acquisition lane; existing JLL/CBRE family
exclusions remain. Colliers Main runs alone through the complete database unit.
The writer seals one ready source at a time. It gates and dry-runs that source,
then verifies the commit with an audit and exact generation readback before
writing the next source. A confirmed rollback leaves that source failed and
preserves the last verified audit as the next comparison baseline. Never retry
an uncertain write or count an unaudited commit as verified.

A run with one source uses a full audit for that check. A run with several
audits only the loaded brokerage before and after each write, then runs one full
audit after the last write and before the batch result. `pipeline.batch_audit`
records it as `pending`, `passed` or `failed`. No load counts as verified in a
report until it passes. Before the first write the run saves
`.batch-audit-pending.json` beside the owner lock. If the batch stops early, the
next collection run settles that full audit first. Until then, any other listing
writer that takes the owner lock is refused. Never delete the record by hand.

Outside a sealed unit, ready plus in-flight reservations are capped at five.
Dispatch pauses at a 512 MiB soft pending-byte watermark, charging at least
64 MiB per active output plus actual larger temporary/retry files, and requires
1 GiB free beyond remaining reservations. These are dispatch limits: legitimate
oversized artifacts retain their unchanged acceptance checks and drain alone.
Confirmed terminal pre-seal held artifacts leave the pending-work budget but
remain on disk and count against the unchanged minimum-free-space check.
Mixed-stage resource, telemetry, ownership, evidence or database failures stop
new dispatch and settle owned groups. There is no automatic mixed-stage
cooldown/restart; uncertain writes retain existing reconciliation fences.

Evidence stays in the single refresh manifest and `pipeline/unit-0001/` etc.
Never-sealed empty preparation units are omitted; source failure evidence is
retained. Mixed and all-held runs remain failed/incomplete and never advance
all-source last-good. Partial summaries report only qualified member counts,
including no listing counts when every source is held.
The manifest records sealed membership and per-source outcomes in
`pipeline.source_results`; qualified members also carry audit/readback bindings.
Series entries point to
that same refresh run; partial completion cannot publish all-source last-good
health. `cre_series_status.py` exposes stage counts and the resolved worker
setting. For a valid pipeline child, its human progress bar counts only members
qualified by the existing audit/readback checks. Recorded parent status, counters
and update age remain separate: the parent reconciles after its child settles,
so it may still be running with zero parent-complete members while child units
are already qualified. The human pipeline view omits the arbitrary singular
parent source; JSON fields (including `current_source`) retain their recorded
parent meanings. Intermediate progress is not whole-run settlement or acceptance.
Terminal Slack messages report only qualified brokerage counts.
Supported inventory-only index records are counted separately; they do not
increase property-listing or sale/lease totals or claim refreshed parent details.
No scheduler or Mac configuration is activated by selecting this mode.

After a failed pipeline settles with a known rollback, the strict finish summary
can retain qualified siblings while an exact `global pipeline stop` leaves
prewrite members without credit. An ingest with exact rollback evidence is failed;
cancelled, unstarted or prepared-but-never-ingested members remain unfinished. This is a partial
summary, not whole-run success; unknown writes, active recovery, unsettled owners
or invalid qualification evidence still make counts unavailable.

For Linux runs with [live Slack progress](slack-setup.md#live-progress-on-linux),
watch the initial post for feed outcomes. The separate chart and thread report
verified listings. [Slack setup](slack-setup.md) also owns
the private webhook-file format, local configuration check and exact-channel
delivery verification; it does not authorize or enable a schedule.

Strict Avison generations use validated direct HTTP detail reads because the
same public static property pages can exceed the local browser-render timeout.
The direct transport pins validated public DNS addresses, converts the current
HTML to structured Markdown for new rows, and preserves an existing richer
Markdown capture on updates.
Buildout retries force a new live page snapshot after an identity/count failure
instead of replaying the failed run-local cache.

```bash
# Start one bounded source generation from a clean, pushed SHA:
python3 cre_checkpoint_refresh.py \
  --sources cbre \
  --env-file "$HOME/.config/cre/equire.env"

# Another bounded group, using exact registry keys:
python3 cre_checkpoint_refresh.py \
  --sources svn,lee-associates,franklin-street \
  --env-file "$HOME/.config/cre/equire.env"

# Resume the exact serial run after interruption. Keep the same source list, page cap,
# concurrency, source-worker count, attempts, collector SHA, and environment:
python3 cre_checkpoint_refresh.py \
  --resume out/checkpoint-refresh/<run-id> \
  --sources <same-exact-source-list> \
  --env-file "$HOME/.config/cre/equire.env"
```

Serial mode uses one worker by default. In pipeline mode the
[platform defaults](#opt-in-stage-overlap) affect how many brokerages can
run together. Each site's `--concurrency` stays independent.
`cre_checkpoint_series.py` supports the same foreground pipeline mode and worker
setting. The checkpoint coordinator remains the only manifest writer.

Serial mode waits for the selected artifacts before gates and deterministic
ingestion. Pipeline mode overlaps collection with the single-source write and
verification sequence described above.
A later pipeline failure can leave earlier source commits in place; partial
completion is not all-source success. Reconcile the exact failed attempt before
further work rather than replaying uncertain writes.

Colliers Main is exclusive; the JLL, CBRE, and Buildout source families each
share a provider lane. The worker count is a ceiling. On native Linux, the
runner uses fresh watchdog readings before admitting a third or fourth source
attempt. CPU is measured across the VM and cannot show throttling inside a
CPU-limited service. Slot admission uses a fixed 90% reference whatever the stop ceiling: four slots require CPU below
70% and at least 6 GiB available. Three require CPU below 80% and at least
5 GiB. Availability is the smaller of host available memory and unused space
under every visible finite cgroup limit. The optional resource report shows
the sampled minimum and how many readings were available.

Under pressure or with stale readings, only the first two slots refill.
Running collectors can finish and spare slots reopen on fresh healthy readings.
The watchdogs still stop unsafe runs. Set `--source-workers 2` to keep the
original ceiling. This does not change serial mode, site pacing or writes.

### CPU and memory safety and evidence

On Windows/WSL, CPU readings are diagnostic and do not block or interrupt
collection. The optional `resource-usage.jsonl` records WSL CPU samples and gaps;
the native launcher does not sample CPU during admission. Monitor and enrich
tiers do not collect CPU telemetry and record that policy as disabled. WSL VM
and Docker container limits bound CPU allocation. Memory admission, memory
pressure stops, and write/ownership safeguards remain required. Windows CPU
telemetry does not guarantee responsiveness under sustained VM saturation.
On macOS and native Linux each checkpoint has a fail-closed CPU watchdog: Darwin
Mach counters on macOS and aggregate `/proc/stat` counters on Linux. The code
defaults are 95% for 60 seconds, sampled every 2 seconds. It rejects a start
already at the ceiling and, on sustained pressure or telemetry failure,
terminates its owned collector process group, releases the canonical lock,
writes `resource_guard_interrupted`, and exits `75`. On Linux a late or slow
sample is not a failure: the `/proc/stat` percentage is a delta of cumulative
counters, so it still averages the whole gap. Such a sample is accepted, recorded
as `gap_tolerated` in `logs/host-cpu-guard.jsonl`, and judged by the normal
sustained-threshold rule. Only a gap over 120 seconds, an unreadable or
out-of-range sample, or a non-Linux sampler stops the run as telemetry failure.
`cre-ops series` prints the guard state counts, recent gaps and the records
before any trip. For look-back, `logs/host-cpu-guard.jsonl` also records a
`high_cleared` line (duration and peak) for every spike that ended inside the
sustain window, and one `summary` line at stop (samples, peak, high episodes,
longest high, tolerated gaps). `logs/cpu-incidents.jsonl` keeps the process
snapshot taken when each spike began.
When a guard tick runs late, `logs/guard-stall-stacks.txt` records every
thread's Python stack from `faulthandler`, which dumps from its own C thread
without the GIL, so it names what the coordinator's main thread was doing even
during a long C call. `cre-ops series` prints it with the guard summaries.

Every checkpoint monitors memory pressure. macOS continues to
use the Darwin userspace dispatch pressure level. Linux requires kernel memory
PSI, `MemAvailable`, swap totals, and unified cgroup v2 memory-controller
evidence. A start
requires normal pressure. Warning pressure sustained for 20 seconds (the Linux series launcher uses 30) or any
critical sample stops the checkpoint through the same owned-process cleanup
path. A combined journal and scheduling interval longer than the greater of one second
or 1.5 sample intervals resets the warning window; the one-second floor permits
ordinary journal overhead at subsecond sampling cadences; the missing interval is not treated as observed pressure. A gap
longer than the greater of the warning sustain period or three sample intervals
is a telemetry failure, except that a critical reading trips immediately. On Windows/WSL,
missing, malformed, timed-out or stale readings and memory-monitor journal failures
are reported as degraded monitoring and do not stop the run; warning continuity
resets on a telemetry gap. A persistent journal failure resets the warning window
once, while valid later readings still trigger a sustained-pressure stop. This
can leave memory pressure unobserved during a telemetry outage. Other platforms
continue to stop on these failures, with one exception: on native Linux a memory read slower than 1 second (up to 10 seconds) or a tick gap of up to 120 seconds is accepted and logged (`sample_read_seconds`, `sample_gap_seconds`), because procfs and cgroup values are current at read time and a late tick means the coordinator was briefly blocked; critical pressure still stops at once. A sampler that cannot settle at shutdown still blocks terminal publication. Exceptional sample gaps are recorded when
the guard log is available. `--memory-sustain-seconds` (maximum 30) and
`--memory-sample-seconds` (default 2, maximum 5) are recorded and passed from
series to children. `logs/host-memory-guard.jsonl` stores compact bounded samples;
policy and the terminal reason are saved in the manifest. Memory stops never
qualify for automatic CPU-only recovery. Resume only after host pressure clears.

Linux warning and trip records also retain `linux_memory_sample`, the bounded
validated inputs and cause codes from that exact guard read: VM totals and PSI,
plus visible cgroup usage, PSI and event deltas. Ancestor indices run from leaf
to root and contain no raw paths. Normal ticks stay compact; Darwin and custom
sampler records are unchanged. Nearby optional samples cannot identify or refute
a transient guard stop. See [AGENTIC-4188](https://linear.app/agenticassets/issue/AGENTIC-4188).

On Linux, policy v2 warning pressure means PSI `some avg10 >= 10%` or
`full avg10 >= 2%`, available memory
at or below 10%, a visible cgroup at or above 90% of `memory.max`, or new
cgroup `high`/`max` events. Exhausted swap (at most 10% free) warns only when
available memory is also at most 20%; historical swap use alone is not pressure.
PSI measures [time spent stalled](https://docs.kernel.org/accounting/psi.html),
not the percentage of RAM consumed. PSI-only warnings use the configured
warning sustain window (20 seconds by default); normal pressure resets it.
Critical pressure still means available memory at or below 5%, a visible cgroup
at or above 95% of its limit, or new OOM/OOM-kill events, and stops immediately.
All visible ancestor limits are checked. Cgroup usage includes page cache;
this deliberately conservative guard may stop before an OOM. Missing or
malformed PSI/controller evidence, changing cgroup membership, and decreasing
counters fail closed. Cgroup v1 is unsupported. These Linux policy values and
the measured scope are bound into the manifest; do not resume a Darwin run on
Linux or hand-edit a manifest to cross platforms.

The v2 basis applies to fresh Linux runs. New code refuses missing, v1, unknown
or mutated Linux memory policies on resume, including policy drift between a
series and child or in matched resource evidence. Keep the original pinned
code/policy for an existing generation; do not rewrite old receipts. Darwin
pressure behavior and its missing-block legacy compatibility are unchanged.
Freshness certificates retain their data contract and do not attest memory
safety. See [AGENTIC-4189](https://linear.app/agenticassets/issue/AGENTIC-4189).

Under WSL2 or Docker Desktop these CPU and memory samples measure the Linux
VM, plus the collector's visible cgroups. They do **not** measure Windows host
CPU/RAM or unrelated Windows applications, and cgroup namespaces may hide
ancestors. Keep the bounded `.wslconfig` and container hard limits, use an ext4
checkout, and supervise foreground collection. This guard port does not
authorize production cutover, simultaneous Mac/Windows writers, or scheduling.
The Linux safety port merged after founder approval in
[PR108](https://github.com/Agentic-Assets/firecrawl/pull/108); the production
handoff and scheduler gates remain separate.

Linux telemetry definitions follow the kernel's [proc filesystem](https://docs.kernel.org/filesystems/proc.html),
[PSI](https://docs.kernel.org/accounting/psi.html), and
[cgroup v2](https://docs.kernel.org/admin-guide/cgroup-v2.html) documentation.

These thresholds govern the decision to begin cleanup, not a guarantee that
CPU, memory or previously queued server work ends at that instant. For a tighter
foreground run, `--max-host-cpu-percent 90 --cpu-sustain-seconds 10
--cpu-sample-seconds 2` leaves more room for owned-process cleanup. Docker jobs
may continue after a client interrupt; verify backend settlement separately.

On macOS, memory protection uses whole-host pressure rather than free RAM
percentage or old swap occupancy. Container usage remains diagnostic on that
path; normal Mac host pressure does not predict a Docker VM/container OOM.
Linux instead uses the PSI, available-memory/swap and visible cgroup policy
above, including percentage thresholds. Under WSL those samples cover the
Linux VM and visible cgroups, not aggregate Windows memory.

The optional resource timeline uses platform-specific memory readers too:
Darwin VM categories on macOS, Linux available-memory/swap bytes and the
existing PSI/cgroup pressure policy on Linux. Linux records the VM/visible-cgroup
scope explicitly and leaves Darwin-only VM categories absent. Diagnostic gaps
remain visible and do not replace or disable the required safety guards. For
an IPv4-only loopback stack, set `FIRECRAWL_API_URL=http://127.0.0.1:3002`
before starting a fresh generation so performance diagnostics can bind to the
actual publication; do not relax the runtime identity check or rewrite an
existing generation to hide missing evidence.

This is a safe stop, not a background monitor or an automatic pause/resume
service. Serial mode retains an exact resume point; pipeline mode requires
[exact-generation reconciliation](#opt-in-stage-overlap) before another invocation. `logs/host-cpu-guard.jsonl` records samples;
`logs/cpu-incidents.jsonl` records one best-effort, sanitized process and
container snapshot when a high window begins. Incident capture is evidence
only; the watchdog makes the stop decision.

For a supervised full-registry run on a shared Mac, use the more conservative
profile below. It limits the browser to one page and gives the API and browser
sidecar one CPU each. Compose defaults are one CPU for the API and two for the
browser, so the conservative profile reduces browser capacity only after the
explicit recreate.

```bash
# From the repository root. This changes only four non-secret .env keys.
bash scripts/firecrawl-ops/set_cre_resource_profile.sh apply --with-pids
bash scripts/firecrawl-ops/set_cre_resource_profile.sh show
docker compose up -d --force-recreate api playwright-service
bash scripts/firecrawl-ops/firecrawl_healthcheck.sh
```

After the run, restore the prior values and recreate the same services:

```bash
bash scripts/firecrawl-ops/set_cre_resource_profile.sh restore
docker compose up -d --force-recreate api playwright-service
```

Do not bypass the guard with a dirty checkout or an alternate runner.

For the complete registry, use `cre_checkpoint_series.py`. It gives every
source its own checkpoint generation, so a slow provider does not age other
sources' observation windows. Source-local collection or coverage failures are
recorded and the series continues. CPU stops are terminal by default, with the
bounded opt-in recovery described below. Database, validation, infrastructure,
telemetry, evidence and operator failures still stop the series. Earlier sources may already have
completed additive ingests, so this is not an all-registry atomic transaction.

Use this conservative supervised command after applying the resource profile:

For a new series, use a normal-priority shell (coordinator niceness 0).
`--nice 15` applies the worker adjustment once. Do not also wrap the coordinator
in `nice -n 15`: its children inherit that priority before adding their own
adjustment, reaching niceness 19 on Linux.

```bash
cd scripts/firecrawl-ops/cre_collector
JLL_DETAIL_CONCURRENCY=1 \
JLL_INVESTOR_DETAIL_CONCURRENCY=1 \
CUSHMAN_DETAIL_CONCURRENCY=1 \
COLLIERS_MAIN_COVEO_ENABLE=1 \
COLLIERS_MAIN_DETAIL_CONCURRENCY=1 \
COLLIERS_MAIN_DETAIL_START_INTERVAL_MS=3000 \
COLLIERS_MAIN_CHALLENGE_COOLDOWN_MS=60000 \
NAI_ENUMERATION_CONCURRENCY=1 \
python3 cre_checkpoint_series.py \
  --sources all \
  --concurrency 1 \
  --nice 15 \
  --max-host-cpu-percent 95 \
  --cpu-sustain-seconds 60 \
  --cpu-sample-seconds 2 \
  --env-file "$HOME/.config/cre/equire.env"
```

### Supervised accelerated profile

**Historical capacity recipe, not current JLL C4 admission.** The dated
measurements and command below do not establish current listing-field fidelity
or authorize that production profile. Follow the current reviewed source and
provider settings on [AGENTIC-2895](https://linear.app/agenticassets/issue/AGENTIC-2895)
and [AGENTIC-2900](https://linear.app/agenticassets/issue/AGENTIC-2900).

The 2026-09-13 browser-only calibration below compared capacity for
supervised JLL runs at that time; conservative defaults remain available.

The conservative profile above remains the default. On 2026-09-09, supervised
production observations plus Cayman's tuning authorization established the
following evidence and decision record:

| Setting | Observed result | Operational use |
| --- | --- | --- |
| CBRE API page size 200, serial | Complete pages, but the public inventory changed faster than two full passes could finish | Superseded for strict unlimited CBRE snapshots |
| CBRE API page size 500, snapshot concurrency 2, no render wait | Live lease proof reconciled 15,044 unique IDs and URLs across two complete passes with an exact 44-row terminal page and empty sentinel; full TypeScript suite passed | Current strict unlimited CBRE profile |
| CBRE API page size 1,000 or 2,000 | High-offset requests stalled or failed transport | Rejected; do not use |
| JLL detail concurrency 1 | Exact and stable; observed cache-write interarrival mean 3.846 seconds and median 3.704 seconds over 230 current rows | Conservative fallback |
| JLL detail concurrency 4 | Bounded no-database proof completed 200/200 fresh sale details in 496.69 seconds, including enumeration, with zero detail errors and zero duplicate or missing IDs, URLs, or canonical URLs | Historical capacity result; not current production C4 admission |
| Direct JLL HTML | Exact structured property and broker payload in one sample, about 6x faster, but not yet equivalent for rendered Markdown, links, images, and attributes | Not admitted for production |
| Host CPU ceiling 55% for 10 seconds | Correctly interrupted once when unrelated local application builds sustained 65-81% total host CPU | Conservative shared-host profile |
| Host CPU ceiling 75% for 10 seconds | Cayman-authorized supervised calibration target; the guard, serial source checkpoints, and fail-closed telemetry remain enabled | Use only with live operator supervision and the constrained container profile |

The 55% and 75% rows are historical, stricter calibration profiles. New
series use the current 90%/30-second/2-second guard shown in the commands.
Resume an older series only with its exact recorded guard configuration; never
reinterpret or hand-edit an existing manifest to adopt the new default.

CBRE's strict unlimited acquisition allows up to four full snapshot passes for
typed inventory churn, with the same page-size-500/concurrency-two profile and
two consecutive complete matching snapshots required. A third pass that is the
first valid snapshot cannot qualify alone. Malformed or denied reads do not
start another snapshot pass; the existing HTTP/JSON helper policy is unchanged.
The [source contract](sources/AGENTS.md) and
[AGENTIC-4547](https://linear.app/agenticassets/issue/AGENTIC-4547) describe this
bounded recovery. It does not establish fresh source acceptance or permit
replaying a rejected artifact.

Marcus detail HTML keeps a 30-second headers-and-body deadline per attempt.
Only a typed deadline expiry permits one same-URL replacement, after the first
operation settles locally within a bounded one-second cleanup wait. An
abort-ignoring operation that remains unsettled receives no replacement;
known body cancellation must also settle, and late response headers never
permit a replacement.
HTTP refusals, arbitrary transport errors, returned challenge pages and POST requests
do not gain this retry. The existing successful-detail cache and strict
full-source artifact gate still apply. See the [source contract](sources/AGENTS.md)
and [AGENTIC-4562](https://linear.app/agenticassets/issue/AGENTIC-4562).
This recovery changes neither the guarded owner's overall deadline nor
source acceptance, and does not authorize replay of an old failed generation.

The accelerated profile changes request scheduling and throughput while the
source cardinality, identity, freshness, artifact, SQL dry-run, ingest, and
readback gates remain unchanged. Provider reliability still has to be observed
through the source checkpoint. In that historical serial runner, sources remain
serial, Colliers Main stays at concurrency 1 because of its provider challenge
behavior, and NAI enumeration
stays at concurrency 1. Start a new series when changing the global concurrency
or CPU ceiling; never resume an existing series with a different recorded
configuration.

#### Measured browser capacity, 2026-09-13

With four browser pages, a two-CPU browser cap and PID limit 384, a fresh
32-page JLL sample completed 3.26 times as fast at four clients as at one.
An isolated four-client replication completed in 27.528 seconds with 32/32
valid responses, p95 4.588 seconds, no CPU guard trip, and an idle queue after
thirty seconds of trailing monitoring. Required native assets and document
channels were preserved. Supplemental rendered link/image differences from
historic cache remain unclassified; no full harvested-field parity is claimed.
Eight clients were not admitted because of the latency/resource tradeoff.
Full evidence and limitations are in the linked evaluation document below.

The next combined capacity candidate is now prepared as the opt-in
`bold-jll-128` profile, but it is not active or a production default. Its
central settings, machine preflight, coordinating-review activation gate, exact
128-detail no-write adapter, offline comparison, and rollback procedure are in
[`cre-bold-capacity-experiment.md`](../../../docs/firecrawl-ops/references/cre-bold-capacity-experiment.md).
Do not use the older resource helper below to activate that combined profile.

The opt-in resource helper changes only three browser keys, leaving `API_CPUS`,
models, credentials and ports untouched. It saves their previous values and
never restarts a container. Use a separate explicit state path when a previous
conservative profile already has saved rollback state; do not overwrite it.

```bash
# From the repository root. Keep this same state path for show and restore.
export CRE_RESOURCE_PROFILE_STATE="$PWD/tasks/tmp/firecrawl-cre-resource-profile/cre-browser-balanced-2026-09-13.state"
bash scripts/firecrawl-ops/set_cre_resource_profile.sh apply --profile browser-balanced
bash scripts/firecrawl-ops/set_cre_resource_profile.sh show
# Roll back only these browser resource keys when needed:
# bash scripts/firecrawl-ops/set_cre_resource_profile.sh restore
```

An existing state file makes `apply` refuse; it is not a reason to delete saved
state. Inspect `show` and the running sidecar first. Container recreation is a
separate operation: preserve the observed port, image, shared-memory size,
security and proxy configuration, and recreate **only** `playwright-service`
with `--no-deps --no-build --pull never`. Resolve the API and browser loopback
ports from rendered Compose (`docker compose config --format json`); the current
central defaults are 3002 and 3003. Do not recreate `api` to apply browser capacity:
that would also apply any pending model/environment transition.

```bash
cd scripts/firecrawl-ops/cre_collector
JLL_DETAIL_CONCURRENCY=4 \
JLL_INVESTOR_DETAIL_CONCURRENCY=2 \
CUSHMAN_DETAIL_CONCURRENCY=2 \
COLLIERS_MAIN_COVEO_ENABLE=1 \
COLLIERS_MAIN_DETAIL_CONCURRENCY=1 \
COLLIERS_MAIN_DETAIL_START_INTERVAL_MS=3000 \
COLLIERS_MAIN_CHALLENGE_COOLDOWN_MS=60000 \
NAI_ENUMERATION_CONCURRENCY=1 \
python3 cre_checkpoint_series.py \
  --sources all \
  --concurrency 2 \
  --nice 15 \
  --max-host-cpu-percent 95 \
  --cpu-sustain-seconds 60 \
  --cpu-sample-seconds 2 \
  --env-file "$HOME/.config/cre/equire.env"
```

Each source attempt records the applicable allowlisted concurrency and pacing
variables in its manifest. Database URLs and all other credentials remain
excluded from that summary.

The series manifest and per-source runs live under `out/checkpoint-series/`.
For production use the [color dashboard](README.md#watch-production-in-color)
from the repository root with `./scripts/firecrawl-ops/cre-watch.command --cloud`.
For pinned local diagnostics, open a second terminal and run

```bash
cd scripts/firecrawl-ops/cre_collector
python3 cre_series_status.py --watch 5
```

Pass an explicit series directory to pin the display to one immutable run, or
use `--json` for a one-shot machine-readable snapshot. Without an explicit path,
the dashboard selects the newest series once and keeps that same run in view;
restart it to follow a newly started series. `Complete` counts sources that
passed their refresh and readback; `Handled` includes both complete sources and
recorded source-local failures, not a claim that failed sources are current.
The watch interval accepts 0.5-3600 seconds and cannot be combined with JSON.
The dashboard reads the atomic parent manifest and, when present, its exact
generation/SHA-bound child manifest. A fresh child receives a validated,
collision-resistant run ID that
the parent records before process launch; terminal handling reads only that
reserved manifest path. If startup is interrupted before that manifest becomes
readable, the next invocation fails closed for operator review instead of
assuming a fresh run or automatic replay. For a bound single-source child, it
reports the latest recognized exact-source sale/lease detail counter, with its
attempt number, from up to eight recent linked collection logs (at most 64 KiB
per log, 512 KiB total). The counter can include cached or failed items and
can fluctuate for concurrent adapters. In serial mode the main percentage
counts completed sources. A valid pipeline view counts audit/readback-qualified
child members and keeps parent completion separate.

Each `Fetching` row shows a brokerage and its current collection attempt.
Transwestern can show separate sale and lease detail counters. Matthews can
show the number of complete observation records written to the current partial
JSONL file. These records can include retries or failures. Detail and observation
counts provide visibility into collection while audit/readback is pending.
Missing, stale or invalid evidence leaves the brokerage row visible without a
counter when the current attempt is known. Each activity input is checked
against its run or attempt and limited to 16 MiB. Log and resource journal
reads inspect at most the last 64 KiB.

CPU and available memory appear when the current child has a valid sample from
the last minute. On WSL, these samples describe the Linux environment visible
to the collector. JSON includes the timestamp with each available metric.

During bounded CPU recovery the display shows `cooling_down`, the measured CPU,
the continuous low-CPU window, remaining recovery budgets and preserved cache
detail count. Cooling down is not counted as a failed source. It never infers
process liveness, scans unbound child runs, prints raw provider errors, calls
the database or alters the running series. Recorded state and manifest age
remain visible so a stopped viewer cannot imply that a process is alive.

The before-collection database audit uses the eight consumed query families.
Standalone, single-source and recovery validation retain the full audit. See
[validation profiles](../../../docs/firecrawl-ops/references/cre-validation-profiles.md)
for report scope, completeness checks and timing interpretation.

For optimization data, the checkpoint runner saves body-free command journals,
per-invocation scraper snapshots and a five-second resource timeline automatically.
Checkpoint and series exits also save `performance-report.json` and
`performance-report.md`, including interrupted and failed runs when their
manifest is available. Read their
performance report without calling the database or the scraper:

```bash
python3 cre_performance_report.py
python3 cre_performance_report.py out/checkpoint-series/SERIES_ID --json
```

The report separates source outcomes and staged rows from shared coordinator
phases and machine usage. Resource evidence includes host CPU, load, memory
pressure, compressed memory, swap and disk space; owned process RSS; and the
selected API/browser containers with their configured limits. It labels sample
coverage, gaps and sampled maxima. JSON also includes invocation identity,
retry/backoff, approximate request latency, locally awaited concurrency, accepted
JLL cache hits and sampled Node resources. Unmeasured or stale evidence is explicit, not zero.
Old runs do not gain historical timings retroactively. Request success and field
presence are not proof of accurate, complete listings or successful ingestion.
For definitions, retention, timing interpretation and the existing Linear
learning/experiment workflow, follow the
[performance evidence guide](../../../docs/firecrawl-ops/references/cre-performance-telemetry.md).

### Bounded resource recovery

On a new clean, pushed immutable series, the supervised 90% CPU profile may opt
into bounded foreground recovery with these additional flags:

```text
--max-resource-recoveries-per-source 3
--recovery-low-cpu-percent 60
--recovery-low-cpu-seconds 30
--recovery-cpu-sample-seconds 2
--max-recovery-cooldown-seconds 600
--max-series-recovery-seconds 1800
```

The default recovery count is zero. Opt-in recovery preserves the existing
90%/30-second watchdog; it does not raise or disable it. Only typed CPU pressure
in preflight or actual source collection can enter recovery. Source gates,
SQL dry runs, ingestion, readback, ambiguous writes, invalid telemetry and
failed required evidence are not automatic CPU retries.

The foreground parent retains exclusive ownership of its series while waiting
but releases the child-owned CRE lifecycle lock. CPU must remain strictly below
60% for 30 seconds. Each cooldown is limited to ten minutes, with at most three
recoveries per source and thirty minutes of total series cooldown. Consumed
counts and wait budgets survive manual resume. Original observation times,
generation age, exact SHA/configuration and database-target checks still apply.
Cancellation cannot silently restart a child. No daemon or scheduler is added.

`manifest.json` retains the authoritative recovery state and effective settings;
`resource-recovery-progress.json` provides a redaction-safe current projection.
Outer attempts have separate logs, and child runs retain collection, gate,
dry-run, ingest, readback and host-guard artifacts. Keep these run directories
for diagnosis; do not publish scraped bodies, credentials or unrestricted logs.
Within a child generation, a typed artifact-validation rejection or source-specific
terminal refusal ends automatic collection attempts for that source; ordinary
settled nonzero collector exits use
the configured retry budget. An artifact's source error may be transient after
its inner retries, so this refusal does not prohibit a separately admitted fresh run.
Recorded experiments and rejected settings are summarized in
[`cre-throughput-recovery-2026-09-13.md`](../../../docs/firecrawl-ops/references/cre-throughput-recovery-2026-09-13.md).

Colliers Main holds its source for the current generation after a confirmed
browser bootstrap HTTP 403 (`COLLIERS_MAIN_BOOTSTRAP_HTTP_403`, collector exit 79,
settled cohort marker 83) or a confirmed HTTP 429 from the browser transport,
Colliers bootstrap, or Coveo (`COLLIERS_MAIN_HTTP_429`, collector exit 88,
settled cohort marker 89). These outcomes produce no inventory or artifact.
The coordinator lets eligible peer sources continue. Untyped and transient
browser failures retain bounded retries.

Every manifest save updates `source-health-publication.json` with the attempted
publication state. While a series is incomplete it records `not_advanced` and
leaves the last-good receipt unchanged. A complete all-source series with a
generation-exact database readback also writes `source-health.json` in that
series and advances `out/checkpoint-series/producer-source-health.json`. The
latter is the stable, redaction-safe `producer-freshness-v2` handoff for
GetCREdata.
Each source binds its active row count, maximum row-update clock, maximum
observation/enumeration clock, and complete publication status. The aggregate
SHA-256 covers the canonical key-sorted fingerprint map, so an idempotent replay
reuses the generation ID while any change to the bound coverage or maximum
freshness-watermark tuple creates a new generation. This receipt is a
publication-freshness gate, not a content digest of every listing field.
Failed, partial, running, or interrupted series leave the last-good canonical
receipt unchanged. Per source the accompanying health projection
separates `lastSuccessfulObservationAt`, `lastAttemptObservationAt`,
`producerComputedAt`, and downstream `publishedAt`; `sourceVintage` is the UTC
date of the last successful observation. A successful whole-source observation
uses the oldest required inventory, detail, enumeration, or scope watermark,
never the newest clock in a mixed run. The weekly cadence, three-day grace, and
five-minute future-clock allowance are fixed policy.

Source receipts classify `fresh`, `stale`, or `unknown`; GetCREdata adds
`unavailable` when the handoff cannot be read or validated, yielding the public
four-state contract. Backlog, retry, dead-letter, deterministic, transient, and
unclassified counts come from the validator's existing single repeatable-read,
read-only database snapshot. Failed or stopped attempts retain the last-good
observation and completeness evidence. Partial attempts update attempt evidence
but cannot replace the last complete inventory. Receipt publication is atomic
and serialized; a receipt-output failure is recorded as degraded without
aborting the already-authoritative checkpoint manifest.

These receipts report state only. This change did not enable launchd, ingest,
status activation, lifecycle deletion, a scheduler, or a production canary.

Exit `0` means every selected source completed. Exit `2` means the series
finished with recorded source-local failures. Exit `75` means a required CPU or memory guard
stopped it; inspect the guard and incident evidence, let host pressure clear,
then resume the exact series:

The example below resumes a new conservative series launched from the
normal-priority shell above. Historical series must retain their original
coordinator priority/wrapper as well as their exact SHA, configuration and
environment. Resume validation binds `--nice`, but not inherited coordinator
niceness; removing an old outer wrapper would change effective worker priority
even when configuration validation passes. Do not edit saved manifests or
reinterpret an existing run's priority to match these new-run examples.

```bash
JLL_DETAIL_CONCURRENCY=1 \
JLL_INVESTOR_DETAIL_CONCURRENCY=1 \
CUSHMAN_DETAIL_CONCURRENCY=1 \
COLLIERS_MAIN_COVEO_ENABLE=1 \
COLLIERS_MAIN_DETAIL_CONCURRENCY=1 \
COLLIERS_MAIN_DETAIL_START_INTERVAL_MS=3000 \
COLLIERS_MAIN_CHALLENGE_COOLDOWN_MS=60000 \
NAI_ENUMERATION_CONCURRENCY=1 \
python3 cre_checkpoint_series.py \
  --resume out/checkpoint-series/<series-id> \
  --sources all \
  --concurrency 1 \
  --nice 15 \
  --max-host-cpu-percent 95 \
  --cpu-sustain-seconds 60 \
  --cpu-sample-seconds 2 \
  --env-file "$HOME/.config/cre/equire.env"
```

Use `--reconcile-stale-series` only when the series manifest is stale
`running` and exactly one linked child manifest is terminal. It repairs that
parent/child relationship before the resume. Do not edit manifests or locks by
hand, and do not use this flag as a normal retry mechanism.

Use `--retry-failed` only after repairing or reviewing the recorded
source-local failures. Resume configuration and collector SHA must match.

For a manual Windows/WSL resume, preserve the launcher's explicit environment,
including `FIRECRAWL_API_URL=http://127.0.0.1:3002` from
[`Invoke-CreGuardedTier.ps1`](windows/Invoke-CreGuardedTier.ps1), alongside the
original source concurrency and wait settings. Keep each Mac's admitted endpoint
when resuming there. Substituting `localhost` on an IPv4-only binding can produce
`api_port_mismatch` and unavailable optional container-usage figures even when
scraping works. See the [runtime telemetry binding contract](../../../docs/firecrawl-ops/references/cre-performance-telemetry.md)
for address-family checks; missing optional figures do not establish a required
CPU/memory guard failure or justify changing guards.

#### Optional reviewed-code and Windows startup admission

AGENTIC-4173 adds optional `--expected-sha <lowercase-full-40>` and
`--windows-admission-unix-ms <integer>` to the canonical series CLI. Omit both
to preserve the existing manual/Mac invocation and historical resume contract.
An explicit SHA must match clean current HEAD and a local origin tracking tip.
Inspection is local only: it never fetches, authenticates to a remote or proves
that tracking references are up to date. Refresh and review the deployment's
tracking state separately before using this admission.

Windows evidence requires the explicit SHA. The existing guarded-tier validator
checks the timestamp after bounded Git inspection and before credential loading
or output allocation; it must be no more than 15 seconds old and cannot be in the
future. This means whole-Windows admission at startup only. It does not establish
continuous Windows CPU/RAM safety, and the timestamp is not rechecked or relabeled
as fresh hours later at each source. Required Linux/VM CPU and memory guards stay
unchanged. The current PowerShell launcher supports foreground series mode with
an explicit work budget and database-write acknowledgement; see the
[Windows series procedure](../../../docs/firecrawl-ops/references/windows-docker-desktop-onboarding.md).
It does not enable a weekly schedule.

Custom Windows callers should pass native integer Unix milliseconds. If reading
an ISO timestamp from JSON in PowerShell 7.5 or later, preserve its UTC marker with
`ConvertFrom-Json -DateKind String` before `DateTimeOffset.Parse` and
`ToUnixTimeMilliseconds`. Parsing a `DateTime` object's implicit local string
can lose its UTC marker and introduce a timezone offset. The shipped launcher
generates Unix milliseconds directly and does not use that conversion. Keep
the existing stale/future checks; do not adjust clocks or admission evidence
to compensate for a parsing error.

PowerShell 7.5+ can deserialize ISO JSON timestamps as `DateTime` values unless
`-DateKind String` is requested; Windows PowerShell 5.1 has no such parameter
and leaves the timestamp text as a string. Test both supported shells with
serialized JSON fixtures, not only in-memory values. For Task Scheduler COM,
trim a trailing separator before `GetFolder` and traverse folder components as
`Install-CreScheduledTask.ps1` does. `Schedule.Service.NewTask(0).XmlText` can
validate proposed XML in memory without registering it; registration and task
acceptance remain separate gates.

If an update fails after a task was held, preserve the failed attempt and exact
task definition. Do not replay registration or re-enable by inference. Confirm
the owner is settled first; a remaining recovery fence follows the explicit
[settled-owner recovery procedure](LOCK_AUTHORITY_RECOVERY.md#explicit-recovery-of-a-known-settled-dead-owner)
under AGENTIC-4607.

When configured, reviewed code is checked again before every child dispatch,
including recovery retries, before an attempt counter or child log is created.
Drift refuses new child work and records a global failure. This is admission
inspection, not a race-free filesystem freeze, and does not retrofit children
already running. Local Git stdout is capped at 64 KiB per command with a 5-second
observation budget; timeout/error uses existing exact-owned process settlement.
Unresolved local cleanup remains `cleanup_unknown`. Native calls are assumed to
return, so these budgets are not kernel-call deadlines. No second canonical
CRE lock, controller or scheduler is added.

Explicit admission is recorded in top-level `latest_invocation_admission`,
separately from immutable config and resume fingerprints. It is a replaceable
observation of the current invocation, not append-only history. A later explicit
resume replaces it; a legacy resume without the options removes it rather than
presenting prior Windows evidence as current. Source artifacts, database-target
binding, resource recovery, freshness gates and data-write policy remain unchanged.

#### Optional Linux work deadline and exact invocation stop

[AGENTIC-4174](https://linear.app/agenticassets/issue/AGENTIC-4174) adds explicit
one-shot Linux CLI control through `--work-deadline-seconds`. Omit it to keep
existing manual/Mac commands unchanged. An explicit integer budget must be
30–86400 seconds; unsupported platforms refuse before credentials or output.
Add the option to a separately reviewed series command, keeping its original
source, provider, resource, environment and admission arguments.

The budget starts after initial control publication and covers foreground child
work, local Git checks and resource cooldown. It is a cooperative work deadline,
with the existing separate child cleanup budgets (45-second parent grace plus
5-second kill/reap allowance), not a kernel-call or total execution deadline.
Stop signals are briefly latched during native spawn and ownership registration;
child signal masks remain unchanged. No new source or recovery retry is dispatched
after a delivered control interruption. A resumed invocation has a fresh explicit
budget; this never extends a child generation's freshness or resume-age limits.

In a controlled pipeline, a new SalesTracker partial window needs at least
450 seconds before the Linux work deadline (`CRE_COLLIERS_WRITE_RESERVE_SECONDS`)
for two brokerage audits, the write and the batch's full audit. Full audits
averaged 133 seconds on December 15. The reserve is checked before window preparation and again before
ingest starts. Earlier verified windows remain available when admission closes.
The hard deadline and owner settlement checks still apply to admitted work.

The controlled CLI prints JSON containing the exact series directory and fresh
32-character invocation ID before native work. Its private receipt lives at
`.series-control/INVOCATION_ID.json` inside that series. Use those exact values;
there is no latest-run selector. From the selected Linux collector checkout:

```bash
# Placeholder identities only; replace both with the controlled CLI's output.
python3 cre_stop_checkpoint_series.py \
  --series-dir /absolute/path/to/out/checkpoint-series/2026-10-14T030000Z \
  --invocation-id 0123456789abcdef0123456789abcdef --wait-seconds 60
```

The stop helper checks process birth, boot, namespace and UID; series/control
inodes; and the actual held `.series.lock` descriptor and flock. It sends one
SIGTERM through a pidfd and waits on that same handle for up to 1–120 seconds.
It never signals a bare PID/group, escalates, stops Docker, clears a checkpoint
fence or authorizes a retry. The existing foreground owner handles child cleanup.
A naturally finishing owner may be reported as completed without a signal.

Exit 0 from the helper requires owner exit and matching terminal control evidence
with confirmed local settlement or verified `not_started`. This is distinct from
pipeline success: inspect `terminal_status`. Exit 1 means refusal before a verified
stop; exit 2 means timeout or an unverified outcome. A known work deadline returns
124 from the series; operator interruption returns 130. Uncertain spawn, process
cleanup, nested checkpoint work or evidence publication cannot certify settlement.

Controlled checkpoint children receive a fresh per-dispatch nonce and publish a
separate private settlement receipt only after existing guard and canonical-lock
teardown. The parent requires exact run/SHA/PID/invocation/dispatch binding and
positive guard, nested-cleanup and terminal-evidence flags. Missing, stale or false
proof remains unknown even when the coordinator group disappeared. The checkpoint's
existing recovery-fence and reconciliation behavior remains authoritative; local
settlement establishes neither remote provider cancellation nor SQL rollback.

Receipt publication uses strict fsync and a private `.pending` witness. Readers
refuse incomplete publication; do not remove a witness or rewrite a receipt to
force acceptance. Current controls are recorded separately in
`latest_invocation_control`, outside immutable config and fingerprints. A later
legacy resume removes that current-invocation observation; old receipts do not
become current authority. Library/manual/Mac calls and already-running series
receive no retrofitted stop capability. This code enables no scheduler, Windows
wrapper, deployment or supervised lifecycle acceptance.

The strict runner never passes `--monitor`, `--mark-missing`,
`--activate-status`, or `--update-baseline`. Never use `--allow-dirty` for a
supervised production refresh. Before starting, require a clean worktree and
verify that `git rev-parse HEAD` is the exact SHA pushed to the remote branch.
The runner rejects source/config/SHA drift during resume and rejects a resume
once its generation is more than 24 hours old. It also stores a credential-free
SHA-256 fingerprint of the selected PostgreSQL host, port, and database and
passes the expected fingerprint to every database child process for a
before-access check. Ambiguous multi-host or target-overriding libpq URI forms
fail closed. This prevents an environment-file change during a long run from
redirecting a gate, validation query, or write.

For Supabase shared poolers, the fingerprint also binds the project reference
in the effective `role.PROJECT_REF` username. A shared pooler host and database
alone cannot identify the project. Role/password rotation within that project
keeps its identity; conflicting or malformed user routing fails closed. Alternate
Supavisor `.cluster.` usernames and nonempty URI `options` startup parameters
are refused because they can override project routing. Direct
endpoint fingerprints retain their previous format. Start a fresh checkpoint
generation after changing between direct and pooled endpoints or upgrading a
historical pooler fingerprint; never edit a saved manifest to make resume pass.

Linux abstract Unix socket names (decoded URI hosts beginning with `@`) retain
their exact case and trailing dots in both target fingerprints and connection
parameters. Percent-encoded spellings of the same name share one identity.
Control characters in an abstract socket name, or literal controls in its URI,
are refused rather than silently changing the selected route.
[AGENTIC-4117](https://linear.app/agenticassets/issue/AGENTIC-4117) corrects the
older DNS-style folding of these names: an affected abstract-socket checkpoint
must start a fresh generation after upgrading, rather than rewriting its saved
fingerprint or historical manifest to resume. This migration affects only
abstract sockets; DNS (including Supabase poolers), absolute Unix socket paths
and IPv6 retain their existing fingerprint contracts. This does not enable
abstract sockets on macOS or change any database or scheduler configuration.

### Freshness evidence SLO

Generation membership is necessary but not sufficient: a long detail sweep can
observe its first listing long before its last. Every canonical inventory
observation and every required canonical detail observation must therefore be
no more than 24 hours old when the source artifact finishes. The post-ingest
readback proves that the persisted earliest observations still meet that same
artifact-completion bound. The read-only certificate applies a second,
independent 24-hour bound at certificate time with
`--max-observation-age-hours 24`; it also retains the separate
`--max-source-age-hours 24` ingest-completion limit. Source-index-only cards
are not canonical listing evidence and can never support a whole-source
freshness claim.

The final validation records two distinct gates. A bounded source refresh
requires successful query execution, no before/after quality regression, and
an exact source freshness readback. The whole-database absolute-quality audit
is also recorded, but pre-existing flags alone do not establish a regression
in that source's additive refresh. Unresolved absolute-quality flags do block
`cre_freshness_certificate.py`, so no whole-registry freshness certificate can
be issued until the absolute-quality backlog is clean. This separation keeps a
known legacy defect visible without making the 51-source refresh unable
to make progress.

`quality_by_source` groups all undeleted database rows by source; its SQL CTE
named `active` does not filter on listing status or the current run generation.
A flag can therefore belong to an older row from the same brokerage. Compare
the exact flagged ID and source URL with the bound current artifact and saved
readback before attributing it to the current mapper. Keep the quality check
unchanged while investigating; absence from one artifact alone does not prove
a normalization defect or authorize retirement of the stored listing.

Certificate version 3 also requires every explicit checkpoint input to carry a
valid `preflight.database_target` SHA256 fingerprint, with one identical target
across the entire source union. The certificate reports that credential-free
binding. Missing, malformed or mixed-target evidence is invalid; do not patch
historical manifests to invent a binding. Separate fresh checkpoint runs may
be combined only when all existing scope, artifact, readback, quality and age
requirements pass. Matching collector SHAs are not a certificate-union rule;
the runner's separate same-SHA resume contract remains unchanged.

### Colliers Main runtime calibration

`colliers-main` has a large sitemap. The supervised checkpoint profile
enables its first-party Coveo bulk-detail path with
`COLLIERS_MAIN_COVEO_ENABLE=1`; it does not render every listing individually.
The per-page renderer is the fallback when that path is not selected. Its
detail concurrency, start interval and challenge cooldown do not tune the
bulk-detail path. Confirm the selected transport before estimating run time.
An enabled bulk-path error fails collection. A successful Coveo batch with an
exact, bounded shortfall can proceed only when every missing sitemap ID also
returns zero in its own current Coveo query and its exact official property
URL returns a fresh final HTTP 404 property-not-found page. The collector
retains those observations with the artifact. They carry no listing, retirement
or baseline-update authority. When a unique exact Coveo native ID has two
different first-party property paths, the collector retains both paths and the
record digest and holds that listing. Valid peers retain their usual first-party
evidence requirements. A complete sitemap census with held paths can qualify
only as additive partial coverage. Targeted `--enrich-input` work still uses per-item rendered reads
and global collection concurrency, so bulk-path admission and provider-specific
detail knobs do not establish that incremental path's capacity.

For the rendered fallback, do not change detail concurrency based on a short
or cached collection. Use the no-write calibration harness first. It only reads the public sitemap and
rendered detail pages, writes a local evidence JSON file, clears database
environment variables before importing collector code, and never invokes the
collector, a gate, or ingest.

```bash
# Run from scripts/firecrawl-ops/cre_collector on a clean, pushed SHA.
# Preserve each JSON file under out/calibration/ as operational evidence.
npx tsx cre_colliers_runtime_calibration.ts \
  --count=20 --concurrency=1 --sample=baseline --max-gap-ms=60000 \
  --out="out/calibration/<timestamp>-colliers-c1.json"

# Only after the 20-item C1 run is fully terminal, test the proposed C2 rate.
npx tsx cre_colliers_runtime_calibration.ts \
  --count=200 --concurrency=2 --sample=primary --max-gap-ms=90000 \
  --out="out/calibration/<timestamp>-colliers-c2.json"
```

The C1 baseline must have 20 terminal parsed-or-tombstone outcomes, zero
errors, and no completion gap above 60 seconds. C2 is admissible only when all
200 outcomes are terminal, there are zero errors or unresolved retries, no gap
above 90 seconds, exact outcome accounting, and at least eight rows per minute
after warm-up. A calibration failure selects C1; it is never retried at a
higher concurrency. Treat a successful calibration as a transport-capacity
proof only: start a new clean strict checkpoint on the tested SHA afterward,
then require its source gate, aggregate gate, additive ingest, and generation
readback before claiming the source fresh.

C3 is permitted only after a clean C2 and must be recorded before any
collection restart. It uses 200 deterministic samples at concurrency 3, a
60-second maximum completion gap, zero errors, and exact terminal accounting.
It passes only if its p95 latency is no more than 120% of C2 and it sustains at
least 13.2 rows per minute, which targets a 20-hour acquisition window for
gates and readback. A C3 failure means
the source needs an official bulk-detail/API route or a different collection
architecture; do not ingest or claim a full fresh sweep at C1/C2 speed.

The 2026-07-31 C2 and C3 evidence is retained under `out/calibration/`.
Both samples were transport-clean, but C2 reached 8.916 rows/minute and C3
reached 9.560 rows/minute. C3 projects to about 27.5 hours for the observed
15,776-detail sitemap, so the per-page renderer remains the default fallback
but is rejected for a 24-hour all-detail baseline.

On 2026-09-09, a newly validated, default-disabled Coveo path exactly joined
15,944 unique public US sitemap IDs to 15,944 public first-party property
records in 32 read-only batches: zero missing, extra, duplicate, or canonical
path mismatches. The public endpoint requires an anonymous same-origin browser
context because direct host requests receive Cloudflare 403 responses. Set
`COLLIERS_MAIN_COVEO_ENABLE=1` for the operator-reviewed supervised refresh;
the collector then uses the loopback-only Playwright batch service, accepts no
authentication or visitor tokens, and reports `first_party_detail_api`
provenance. Property records reconcile exactly. Expert responses reject
duplicate or extra IDs; referenced profiles absent from the current public
expert index are recorded as unique unresolved IDs and trigger the narrowly
validated contact-only preservation path. Documents, images, media, and links
still refresh wholesale. The mapper also rejects sitemap path drift, unsafe
child URLs, malformed structured child payloads, and hidden sale prices while
retaining raw price, rate, unit, currency, and sizing fields for audit. Acre
values above 100 enter canonical fields only when matching acreage appears in
the current title, description, features, or specifications; an explicit
numeric mismatch suppresses canonical acreage at every magnitude. The full
strict artifact
`out/calibration/2026-09-09T105034Z-colliers-coveo-full-final-strict.json`
(`sha256:610c4bf8300744d99fe9e114f2f42df76574e45aa9acbbde7031429ebb70cd09`)
reconciled
all 15,944 current properties and carried 32,359 contacts, 12,611 classified
documents, 66,056 images, and 4,661 links; every current property had an image.
It recorded 60 unique unavailable expert IDs across 147 properties and used no
broad child-preservation marker. Its strict ingest dry run and a real
production-schema transaction ending in an explicit `ROLLBACK` passed with
zero canonical-price/rate, child-count, or contact-contract violations. The
source-specific image transition guard compares
normalized underlying assets. A checkpoint-controlled first-party ingest emits
one versioned outcome only after COMMIT; its private log and checkpoint bind
the artifact bytes/hash, generation, database target and ingest attempt. Final
validation requires that known-successful receipt and exact whole-active raw
before/after count reconciliation before using the existing semantic retention
threshold for Colliers Main images alone. Retained-old and newly active image
counts are distinguished; every current staged property still requires an
image. Raw audit counts remain intact, and all other source/child regressions
retain their ordinary checks. Missing, ambiguous, changed or uncertain evidence
cannot qualify this transition. Historical failed runs without this outcome
remain failed; old image IDs/digests cannot reconstruct old asset URLs.

The legacy 234,284 image rows include
malformed URL entities, rendition suffixes, and cross-listing carousel images.
This proof admits the opt-in path for a supervised additive refresh only; it
does not authorize scheduling, status activation, or mark-missing.

For strict sources, it binds every source artifact and listing observation to
one immutable generation and bypasses Firecrawl response caches with
`maxAge: 0`. The scoped non-strict `cbre-dealflow` and `colliers` paths do not
make the blanket strict-detail claim; `avison-young` has its separate
generation-backed inventory/property-detail contract described below. A
`first_seen` verdict normally stops at `baseline_seed_required`; a `hold`
stops at `gate_blocked`. Neither state reaches dry-run or live ingest through
the ordinary baseline-backed route. The explicit, source-specific
[current-inventory admission](#opt-in-stage-overlap) can admit supported
Interra/Buildout and DAUM sources with complete fresh proof and an absent baseline;
it does not waive a hold for a source with an existing baseline.

DAUM's `--admit-current-inventory-source daum-commercial` remains singleton
in serial mode; pipeline mode may combine its exact admitted source entry with
ordinary sources. It still requires uncapped sale+lease, two consecutive complete
matching public POST inventories, every fresh canonical detail and at least 100
unique staged identities. Raw `first_seen`, baseline absence, namespace guards
and full audit/readback remain mandatory; see [the source contract](sources/AGENTS.md).

DAUM also has a separately authorized verified-subset scope selected by
`--admit-daum-verified-subset` (`-AdmitDaumVerifiedSubset` on Windows).
It verifies the complete fresh inventory and every detail. New subset runs
default to `tenure-and-empty-title-v2`. Explicit `tenure-only-v1` remains
available. A resume preserves the recorded policy. Proven unknown-tenure
listings may retain a null transaction type. V2 accepts a missing visible
title only with corroborated card and document titles and exact identity.
Unresolved title holds stay outside the write set.
All identity, staging, lifecycle-preservation and database checks remain mandatory. The result
is explicitly partial, including when no records are held, and cannot advance
complete-source receipts or certificates. The complete admission flag above
never implies this permission. See the
[DAUM subset contract](../../../docs/firecrawl-ops/references/daum-verified-subset.md)
for counts, transaction guards and production acceptance.

Essex's explicit `--admit-current-inventory-source essex-realty`
(`-AdmitCurrentInventorySource essex-realty` on the native series launcher) uses
this same carrier for uncapped full sale+lease. It requires two matching complete
current/closed/sitemap reconciliations, every fresh current detail, historical
literal property-path keys and separate validated native IDs. Closed archive
members prove coverage only; lease is explicitly empty. Exact absent-baseline
`first_seen` proof may admit fewer than100 current rows; it neither lowers the
global floor nor waives a baseline-backed hold. Source/aggregate, staging and
summary bindings remain mandatory. The pre-upsert transaction guard checks all
historical parents, including soft-deleted rows, for contradictory URL/path and
known native-ID associations; missing old native IDs remain unknown. No aliases,
rekeys, closed-row ingestion or lifecycle authority follows. A fresh bounded
pilot still needs pre/post preservation, full audit/generation readback and
settlement; merged code and dated public observations are not that acceptance.

Pyramid's explicit `--admit-current-inventory-source pyramid-brokerage`
uses the same additive coverage scope only with complete strict details. It
requires uncapped full sale+lease, a generation-local shared REST cohort from two
consecutive identical complete passes, and a fresh identity/transaction-matched
detail response for every member. Source and aggregate gates recheck compact
receipts, policy/code/target/artifact bindings, absent baseline and the normal
source-wide observed inventory floor of 100. A fresh, identity- and tenure-validated record with
no source city is held automatically while any nonempty verified subset may be ingested. The
result reports emitted and held counts as a qualified partial subset; held rows
and children remain untouched and no complete-source watermark is advanced.
Other missing or contradictory detail, identity, transport and tenure evidence
still refuses the source. This is not inventory-only or a historical-baseline
certificate; strict-detail child replacement for emitted rows and severe-loss/quality gates remain.

Both sources also support an explicit entry in the original flat `--pipeline`
owner, including the native plural `-AdmitCurrentInventorySources` option and
installer preview. Serial admission still requires a singleton selection. Mixed
selection preserves each source's own complete fresh proof and absent-baseline
checks; another member's receipt never supplies authority. Historical singleton
acceptance is not fresh mixed-run acceptance, which still requires the full
audit, preservation, exact generation readback and settlement.

Pyramid's pre-upsert transaction guard compares the actual staged cohort against
all same-brokerage historical parents, including soft-deleted rows. It refuses
sameURL/differentID, sameID/different literal URL and contradictory incoming
claims under the existing lifecycle transaction lock. It performs no alias
normalization, changed-slug rekey or repair; Interra's separate guard is unchanged.
The operator must still obtain a fresh target-bound parent/five-child/baseline
preimage under canonical ownership for preservation acceptance, then retain the
after snapshot and all14-family/no-regression/generation-exact readback receipts.
Keep baseline writes, source-derived activation and mark-missing off. Ordinary
upsert revival remains possible and must be disclosed if observed.

Pyramid honors configured request concurrency `C`: inventory uses `min(C, 2)`
and details use `min(C, 4)`, without an RPS limiter. Thus `C=2` uses two detail
workers. Older code used literal inventory2/detail4 even when configured `C=1`;
those historical timings do not establish the runtime or deadline fit of the
current lower-fanout setting. Follow the
[standing throughput instructions](../../../docs/firecrawl-ops/references/cre-performance-telemetry.md#standing-parallel-work-and-throughput-instructions)
when choosing parallel work, effective settings and a complete-run budget.
Each source helper allows2attempts,30s per attempt,32MiB per response and up to
3followed redirects; logical fetch counts exclude these extra HTTP dispatches.
Use a finite separately reviewed pilot deadline, normal guards and no outer retry.
Merged code or an inventory/two-detail canary is not full-source acceptance.

Savills alone can request the existing additive historical-hold route through
`Invoke-CreGuardedTier.ps1 -Tier series -Source savills -AdmitBaselineHoldAdditively`
with the usual reviewed SHA, finite work budget and database-write acknowledgement.
It requires serial, uncapped full sale+lease and normal fresh strict artifacts,
source/aggregate gates, dry-run and full validation/readback. Only an exact
historical floor/drop hold is admitted; raw hold and baseline remain, absent old
listings remain untouched, and mark-missing stays off. Its terminal
`additive_scope_complete_coverage_hold` is additive row freshness, not whole-source
coverage or a full-registry certificate. No current-inventory admission flag,
pipeline selection, baseline seed or lifecycle permission is implied.

Savills baseline comparisons must use the same registered U.S. commercial
sale+lease scope. [AGENTIC-4364](https://linear.app/agenticassets/issue/AGENTIC-4364)
records the verified exact historical scope correction and subsequent ordinary
full source-native refresh. Derive a correction count from the gate's flat
`to_row`-accepted rows; reconcile raw entries and merged unique/readback
identities separately.
Bind the exact artifact clock consumed by the gate (`runMeta.finishedAt`, or
its actual `startedAt` fallback), not the correction time. A correction requires
an exact full-row preimage and one-row permitted effects; preserve historical
receipts and all protected data. It is separate from routine refresh and never
substitutes for a NEW ordinary full sale+lease run with normal gates, exact
readback and preservation. Source-native record coverage is not property-detail
freshness or a historical database census; no observed count is a permanent floor.

Baseline seeding is a separate operator procedure requiring approval for the
exact source and artifact. Routine AGENTIC-2895/2902 refreshes prohibit baseline
writes; the exact-evidence maintenance above is separate. Do not run
`cre_gate.py --apply --update-baseline` to unblock those routine refreshes.

The global admission floor is 100 listings. The sole reviewed exception is
Savills, declared in `data/cre-gate-coverage-policy.json`: its floor is one
only when exactly one Savills-contributing artifact in the gate inputs proves
uncapped, full `sale` + `lease` coverage, with provider totals, collector counts,
and artifact listings agreeing for both transactions. Unrelated brokerage
artifacts may share the batch. Any additional Savills contribution, in source
metadata or listings, refuses rather than borrowing that proof. An error,
truncation, subset, capped run, malformed
evidence, or reconciliation mismatch retains the normal floor and cannot seed
a baseline. This exception changes neither the no-schedule rule nor the
separate whole-source freshness certificate requirements.

Forty-nine of the 52 registered source keys satisfy the runner-owned strict
contract. The three remaining supported sources have deliberately narrower
claims:

- `cbre-dealflow` and `colliers` can retain current provider cards as
  inventory-only source-index rows when no canonical public detail identity is
  available.
- `avison-young` proves current inventory and property-detail observation but
  preserves existing contacts when the supplemental team feed is unavailable;
  it must not be described as a fresh-contact sweep in that state.

Child handling is source-class-specific:

- CBRE is an authoritative inventory feed and replaces its collector-owned
  child collections.
- All Buildout feeds, Interra Realty, Cushman & Wakefield, SRS, Hanley, Kidder
  Mathews, and Newmark are
  authoritative inventory feeds that must preserve existing child collections.
  Cushman's strict path uses its uncached, exactly reconciled public search API
  and makes an inventory-freshness claim only; it does not claim that challenged
  rendered detail pages or their child data were refreshed. Cushman's API GUID
  is observation-scoped, so canonical identity is `url:v1:<sha256-prefix>` from
  the normalized official property URL and the raw GUID remains provenance
  only. Ingest fails closed when a current URL-v1 row would sit beside an active
  legacy-GUID row; complete the separately reviewed identity consolidation
  before retrying that source.
- Other strict sources require an admitted current detail observation and must
  not use child preservation as a substitute for a failed detail read.

The atomic precommit child guard compares the same pre-existing parent listing
IDs that remain active after ingest. A legitimate `--mark-missing` retirement
is excluded from both sides of the comparison, while a child loss on retained
parents still aborts the entire transaction when a source/type baseline of at
least 10 rows retains less than 70%. The transaction therefore cannot confuse
soft-retiring a parent with physically deleting its children.

### Cushman URL-v1 identity consolidation

`cre_repair_cushman_identity.py` is the one-time, artifact-pinned repair for
the failed `2026-07-30T082113Z` Cushman generation. It is not a generic dedupe
tool. It preserves every listing UUID, prefers the established active UUID,
keeps older conflicting OM facts on superseded aliases, and fails if the
reviewed database, artifact, child, source-index, or queue shape has drifted.
The default mode is a locked read-only preflight.

Run it only while the canonical CRE lock is free. Retain the owner-only
preimage: explicit rollback is self-contained from that file and refuses newer
Cushman inventory, source-index activity, claimed queue work, missing parent or
child rows, and any parent or child mapping that differs from the recorded
post-repair disposition. Source-index collisions retain one coherently ranked
donor row; fields are never synthesized from independent per-column maxima.
The recorded plan covers every audited parent, including old-only targets whose
survivor keeps its existing source URL and freshness generation.
The CLI has no alternate lock-path option: every mode acquires the canonical
shared CRE lock before database access. Rollback document schema v7 binds every
parent and child to its original normalized target, requires exactly one active
survivor per target, and records the normalized expected post-apply value of
every parent field rollback can restore. Its canonical inner document has 14
independently constructed, encrypted, and read-back sections. Each section has
exact byte and SHA-256 guards, and the reconstructed whole document has its own
canonical hash. The outer chunk transport retains the historical protocol name
`cushman-preimage-chunks-v4`; that name is not the rollback document schema.
Older or malformed preimages are refused. The document also records image URL
and OM-fact identity/ranking evidence so validation recomputes the exact child
winner policy rather than trusting a stored destination ID.

```bash
ENV_FILE="$HOME/.config/cre/equire.env"
ARTIFACT="out/checkpoint-refresh/2026-07-30T082113Z/sources/cushman-wakefield.json"
install -d -m 700 "out/repair/cushman-identity/<timestamp>"
PREIMAGE="$PWD/out/repair/cushman-identity/<timestamp>/preimage.json"

# 1. Exact read-only scope.
python3 cre_repair_cushman_identity.py \
  --artifact "$ARTIFACT" --env-file "$ENV_FILE"

# 2. Exercise the complete forward transaction without persistence.
python3 cre_repair_cushman_identity.py \
  --artifact "$ARTIFACT" --env-file "$ENV_FILE" \
  --verify-apply-rollback

# 3. Prove both the forward and explicit reverse paths.
python3 cre_repair_cushman_identity.py \
  --artifact "$ARTIFACT" --env-file "$ENV_FILE" \
  --verify-rollback-roundtrip

# 4. Apply only after reviewing all three results. The absolute preimage path
# must not already exist; its parent must be owner-only and the file is created
# with mode 0600. Retain the printed exact-byte SHA-256 with the run evidence.
python3 cre_repair_cushman_identity.py \
  --artifact "$ARTIFACT" --env-file "$ENV_FILE" \
  --apply --preimage "$PREIMAGE"

# Emergency reverse path. The preimage embeds the reviewed artifact plan, so
# the original large collection artifact is not required for rollback. The
# apply writes its exact transaction timestamp into the repair marker while the
# listings trigger writes the same value to updated_at. Rollback refuses if
# those timestamps differ or any expected parent field changed afterward.
# During rollback, the trigger stamps the new transaction-start timestamp; that
# exact value, every restored parent field, and every child mapping must read
# back exactly.
python3 cre_repair_cushman_identity.py \
  --env-file "$ENV_FILE" --rollback-preimage "$PREIMAGE" \
  --expected-preimage-sha256 <printed-sha256>
```

After apply, run a new strict Cushman collection and normal ingest, then require
the complete validator to report zero active normalized identity duplicates.
Do not describe the one-time repair alone as a fresh detail sweep.

### Newmark NIM identity and unit repair

`cre_repair_newmark_nim.py` is the one-time, artifact- and database-bound repair
for the failed `2026-07-30T031805Z` Newmark generation. It is not a generic
dedupe tool. It refuses any drift from the reviewed 35-identity,
27-collision, 8-rename shape, uses one serializable transaction, and always
acquires the canonical CRE lock. The CLI deliberately has no alternate
lock-path option.

The default is a locked rollback-only preflight. Before persistent apply, run
both non-persistent verification modes. Apply requires a new owner-only
preimage path; rollback requires both the exact preimage SHA-256 and exact
postimage SHA-256 printed by the matching apply.

```bash
ENV_FILE="$HOME/.config/cre/equire.env"
ARTIFACT="out/checkpoint-refresh/2026-07-30T031805Z/sources/newmark.json"

python3 cre_repair_newmark_nim.py \
  --artifact "$ARTIFACT" --env-file "$ENV_FILE"
python3 cre_repair_newmark_nim.py \
  --artifact "$ARTIFACT" --env-file "$ENV_FILE" \
  --verify-apply-rollback
python3 cre_repair_newmark_nim.py \
  --artifact "$ARTIFACT" --env-file "$ENV_FILE" \
  --verify-rollback-roundtrip

install -d -m 700 out/repair/newmark-nim/<run-id>
python3 cre_repair_newmark_nim.py \
  --artifact "$ARTIFACT" --env-file "$ENV_FILE" \
  --apply --preimage "$PWD/out/repair/newmark-nim/<run-id>/preimage.json"
```

### Colliers derived-price-per-SF repair

`cre_repair_colliers_derived_psf.py` is a one-row repair bound to Colliers
external ID `152946` and generation `2026-09-10T043500Z`. The provider exposed
an ambiguous generic size of 857 and a $16,000,000 asking price; the old
ingestor manufactured $18,669.78/SF from those fields. The repair preserves the
provider price, size, raw payload, identity, status, and child rows, and clears
only `sale_price_per_sf`. The table's existing trigger also advances
`updated_at`; do not disable it.

The default preflight and rollback-only transaction both acquire the canonical
host lock. The transaction also acquires the same database lifecycle advisory
lock as normal ingestion. Persistent apply reserves and fsyncs an owner-only
preimage, pending postimage, and standalone guarded rollback SQL before the
database can commit, then atomically replaces the postimage after readback.

```bash
ENV_FILE="$HOME/.config/cre/equire.env"
EVIDENCE_DIR="$PWD/out/repair/colliers-derived-psf/<run-id>"

python3 cre_repair_colliers_derived_psf.py --env-file "$ENV_FILE"
python3 cre_repair_colliers_derived_psf.py \
  --env-file "$ENV_FILE" --verify-apply-rollback
python3 cre_repair_colliers_derived_psf.py \
  --env-file "$ENV_FILE" --apply \
  --preimage "$EVIDENCE_DIR/preimage.json"
```

Retain the printed SHA-256 values for `preimage.json`, `postimage.json`, and
`rollback.sql`. The generated rollback SQL is exact-row and exact-raw-data
guarded. The CLI rollback additionally requires the preimage SHA-256:

```bash
python3 cre_repair_colliers_derived_psf.py \
  --env-file "$ENV_FILE" \
  --rollback-preimage "$EVIDENCE_DIR/preimage.json" \
  --expected-preimage-sha256 <printed-sha256>
```

### SVN missing-detail shell recovery

`cre_repair_buildout_detail_shells.py` is a one-time, SVN-only correction for
the two verified Buildout "Listing not found" bodies. It does not use a broad
text match for mutation. It clears only an exact shell-valued `markdown` field
and/or the root `raw_data.markdown` key on active SVN rows. It does not change
status, deletion state, queues, events, or child tables.

Run it only after the source-scoped SVN enrichment drain has stopped and the
canonical CRE lock is free:

```bash
ENV_FILE="$HOME/.config/cre/equire.env"

# 1. Locked read-only scope and digest. Review every audit count.
python3 cre_repair_buildout_detail_shells.py \
  --env-file "$ENV_FILE"

# 2. Prove the exact transaction and post-state, then roll it back.
python3 cre_repair_buildout_detail_shells.py \
  --env-file "$ENV_FILE" \
  --expected-count <reviewed-count> \
  --expected-digest <reviewed-digest> \
  --verify-apply-rollback

# 3. Create a new owner-only directory. The tool refuses to overwrite a
#    preimage, follows the canonical lock, and rechecks the exact digest.
install -d -m 700 out/repair/buildout-shells/<run-id>
python3 cre_repair_buildout_detail_shells.py \
  --env-file "$ENV_FILE" \
  --expected-count <reviewed-count> \
  --expected-digest <reviewed-digest> \
  --preimage "$PWD/out/repair/buildout-shells/<run-id>/svn-preimage.json" \
  --apply

# 4. Repeat the locked preflight. Exact, broad, unexpected, and nested shell
#    counts must all be zero.
python3 cre_repair_buildout_detail_shells.py \
  --env-file "$ENV_FILE"
```

Keep the printed preimage SHA-256 with the run evidence. Emergency rollback
requires both the absolute owner-only preimage path and that exact digest:

```bash
python3 cre_repair_buildout_detail_shells.py \
  --env-file "$ENV_FILE" \
  --rollback-preimage "$PWD/out/repair/buildout-shells/<run-id>/svn-preimage.json" \
  --expected-preimage-sha256 <printed-sha256>
```

No retained inventory or enrichment artifact contains prior usable Markdown
for the poisoned rows, so the repair must not synthesize content from a
description. Some bad detail ingests also removed existing child collections,
but no defensible child preimage exists. Child restoration is therefore
explicitly outside this repair and must not be fabricated.

For the exceptional exact-manifest malformed image-reference repair, use the
[JLL image-reference repair guide](../../../docs/firecrawl-ops/references/jll-image-reference-repair.md)
and its current reviewed issue evidence. It is not an ordinary refresh or a
quality-guard exception; production execution and subsequent source acceptance
require their own concrete evidence.

JLL uses the public `SearchResults` GraphQL API for complete U.S. inventory
enumeration, then requires each rendered detail payload to match the enumerated
provider ID and normalized URL before detail freshness is admitted. The current
[JLL Investor adapter](sources/jll-investor.ts) uses two consecutive matching,
complete United States search snapshots, then reconciles each fresh public
Next.js structured detail against its exact Salesforce ID and URL alias. Its
search snapshot is authoritative; sitemap membership alone is insufficient.
Explicit non-U.S. search evidence is excluded before enrichment. Detail country
evidence must not conflict; missing detail country can use the exact U.S. search
membership. Unresolved detail errors, duplicate identities,
incomplete enumeration, or confirmed not-found candidates make the strict pass
truncated. This describes the adapter, not fresh whole-source acceptance or
permission to change provider access boundaries.

For an ingest that exits zero but fails generation acceptance, see
[ingest freshness troubleshooting](../../../docs/firecrawl-ops/references/cre-ingest-freshness-troubleshooting.md).
It separates missing identities from provenance lost during staging and explains
why a corrective replay differs from an ordinary checkpoint resume.

The following resume and parent-reconciliation procedure applies to serial
runs only. Recorded pipeline state refuses mixed-stage replay; follow the
[stage-overlap recovery contract](#opt-in-stage-overlap) instead.

The manifest records `ingesting` before launching a live write. If execution
stops in that window, serial resume performs a generation-exact database readback and
never automatically replays an ambiguous ingest. Recovery distinguishes an
exact committed generation from an exact rollback: rollback requires both zero
rows for the expected generation and zero scrape jobs for the immutable
artifact run key, then returns the checkpoint to `dry_run_passed` for a reviewed
resume. Any partial, conflicting, or missing probe remains
`ingest_recovery_required`. A successful live readback requires the expected
generation ID, exact canonical count with `deleted_at IS NULL`, exact
inventory-only scope count,
and observation timestamps no earlier than the generation start.

If an exact rollback makes the child replay-safe but the parent series has
already recorded `failed_global`, resume the bound child directly with its
original arguments and pinned collector SHA, from the clean pinned checkout.
Never use `--allow-dirty`. The child refuses to resume a generation older than
`--max-resume-age-hours` (default 24h); any age override needs founder sign-off
recorded on the Linear issue (AGENTIC-3045). Do not restart collection or
hand-edit either manifest. Once the child reports `supported_scope_complete`
and its final readback passes, use `cre_reconcile_series_child.py` first
without `--apply` to verify the failed parent, exact child, immutable artifact
digest, rollback evidence, and clean pinned checkout. Review that result,
then repeat with `--apply` and the same explicit expected SHA, child run ID,
source, and artifact digest. The command atomically records the reconciliation
in the parent; resume the parent series with its original configuration.
An incomplete child, changed artifact, or failed readback is not admissible,
and neither is a child whose recorded configuration or database target differs
from what the series binds for that source, or whose run span (`started_at` to
`finished_at`) exceeds the parent's recorded `max_resume_age_hours`. The helper
refuses that last case unless `--acknowledge-resume-age-override` is passed,
which is allowed only with the founder sign-off on AGENTIC-3045; the override
is recorded in the parent's `reconciliation` block. The block also keeps
`previous_state`, `previous_error`, and `previous_checkpoint_status`.

The `--series-dir` checkout must be clean at the pinned SHA. A series pinned
before this helper existed therefore needs the helper run from a separate
checkout that contains it. Series created before `b8df6e093` do not take
`.series.lock`, so the helper's lock cannot exclude their driver. The
`ai.agentic.cre-full-series` label existed only as a session-created,
unregistered LaunchAgent on Cayman's MacBook, not in git, and was unloaded and
archived on 2026-10-09. Before `--apply`, confirm with
`launchctl list | grep ai.agentic` and a process check that no scheduled or
background driver of the series is active, including Codex or Cowork
automations, and do not resume the parent until the apply has returned.

**Colliers SalesTracker identity safety (2026-07-29).** The list endpoint emits
one HTML card per project, while the map endpoint emits one row per map pin.
Never pair raw map rows to cards by array index. The adapter first groups map
rows by `ProjectId` in first-seen order, then requires
`map groups == HTML cards == numProjects` on every page, unique ProjectIds
across the run, and exact agreement between each linked card's grouped
ProjectId and SLP detail ProjectId. A multi-pin project keeps all pins in raw
metadata and gets no arbitrary scalar coordinate. Cards without a public SLP
link remain current inventory evidence in `cre_source_index` under the
`salestracker:card:` namespace; they never become fake canonical
`cre_listings` rows. Any detail request failure marks the pass truncated, and
any repeated canonical ProjectId aborts artifact validation and direct ingest.

“All” means the 51 source keys in the current TypeScript collector registry.
Older active rows whose brokerage is outside that registry are reported by
`cre_refresh_report.py`, but this runner cannot make those legacy rows
source-fresh. Add or restore a supported adapter before claiming full-database
source coverage.

The governed shared adapter contains the exact 25 historical public Buildout
definitions recovered from commit `6245a7144`. Their definitions, cache
namespaces, strict contracts, child-preservation behavior, targeted-detail
configuration, SQL seeds, and source-registry parity are covered offline. A
current live canary and guarded database readback remain required for each
source before claiming fresh production coverage.

Accordingly, a successful manifest is labeled
`supported_scope_complete`, not full-database complete.

After the run, create a date-bounded database readback from the exact run start:

```bash
python3 cre_refresh_report.py \
  --since <run-start-utc> \
  --env-file "$HOME/.config/cre/equire.env" \
  --format markdown \
  --out /tmp/cre-refresh-report.md
```

In this report, `created_since` counts currently non-deleted database rows with
`created_at` at or after the boundary. It is not a per-invocation INSERT/UPDATE
split or a count of newly marketed properties. `refreshed_since` filters
`scraped_at`, the detail-observation clock. Inventory-only updates and
child-preserving updates without admitted current detail proof can retain an
older clock, so this field does not count every inventory refresh or upsert.
Use the generation-qualified counts for verified run inventory. Each report
query uses a separate read-only transaction; live-writer reports are not one
atomic snapshot.

A strict detail-freshness claim additionally requires current source observation
provenance, the exact run generation, zero source errors or hidden truncation,
explicit handling of every listing-level `detailError`, and the
generation-exact database readback described above. Observation timestamps more
than five minutes in the future are rejected in artifact admission, ingest, and
database readback.

**2026-06-15 (Phase-2 data-lift LIVE).** DDL `011` -> `012` -> `013` -> `014`
applied to prod (project `fhqycqubkkrdgzswccwd`, schema `credeals`) in order via
psql (non-pooling, `ON_ERROR_STOP`): `011` added `cre_listing_media` +
`cre_listing_links` (+ archive mirrors) and the widening
`cre_listing_documents.doc_type` CHECK rebuild (adds `financials`, `rent_roll`);
`012` added institutional + geo scalar columns (incl. `cbsa_code`, `cbsa_name`,
`geo_source`, `extra_facts`) on `cre_listings` plus `license` on
`cre_listing_contacts`; `013` added `cre_listing_om_facts`; `014` added the
`cre_zip_cbsa_crosswalk` reference table. `cre_zip_cbsa_crosswalk` LOADED (33,791
rows; 24,734 with a CBSA, 0 NULL centroids). The three additive backfills then
ran (all COALESCE-keep, status never touched): `cre_backfill_raw_data.py --apply`
filled active-row coverage canonical_url 0 -> 87,324, cap_rate 2,235, submarket
12,465, building_class 9,138, property_subtype 8,330, year_built 13,031, plus
M&M tenant_name 823 / guarantor 833 / grm 624 (0 decode failures on all 87,328
rows); `om_classify_existing.py --apply` upgraded 14,087 of 70,414 brochure rows
(flyer 11,416, floor_plan 1,843, om 791, financials 37; upgrade-only);
`cre_geo_backfill.py --apply` derived 85,618 of 87,328 rows (county 85,618,
cbsa_code/cbsa_name 83,815, geo_source 85,618; crosswalk_zip 77,499, source
4,368, crosswalk_latlng 3,751, 1,710 no hit). Board UNCHANGED at **87,328 active**
(0 non-active, 92,699 total); status was NEVER touched (activation stays OPT-IN
default-off). Consumer views resolve unchanged (`v_cre_active_for_sale` 33,824,
`v_cre_active_for_lease` 58,727, `v_cre_listings_full` 87,328).
At that 2026-06-15 checkpoint, `cre_listing_om_facts`, `cre_listing_media`, and
`cre_listing_links` were empty. Do not treat those child-table counts as current:
a 2026-07-10 read-only contract check observed 398,040 OM-facts rows. 738 pytest
pass (code unchanged that session). STILL GATED for separate go-ahead: live status activation, the consumer
board-gate deploy + widened `005`/`006` views, the media backfill
(`backfill_media_from_raw_data.py`; no longer DDL-blocked now that `011` is
applied), `sql/010` + the enrichment-cadence cutover, and the weekly
mark-missing soft-delete escalation.

**2026-06-14 (data + automation completion).** `colliers-main` full run COMPLETE
and ingested additively: **15,829 active** (5,750 sale + 8,897 lease + 1,182
sale_or_lease), 0 soft-deleted, 0 duplicate external_ids. Live board now
**87,328 active** (0 non-active, 0 NULL status). Phase-2 status activation is now
OPT-IN in `cre_ingest.py` (default OFF; `--activate-status` / `CRE_ACTIVATE_STATUS`),
so routine and scheduled ingests refresh listing data without flipping board
state; the status-display rollout (consumer board-gate, live activation, widened
`005` views) stays deferred. Live DB hardening applied (cap_rate/occupancy range
CHECKs, 4 audit FKs `ON DELETE SET NULL`, 2 unique indexes `NULLS NOT DISTINCT`,
`v_cre_listings_full` `security_invoker`; staged at
`../sql/advisor-reports/2026-06-13-cre-live-hardening.sql`). Data-quality
cleanups: 50 board-invisible JLL rows -> `inactive`, transwestern notes restored,
Savills residential contamination removed (101 sale + 1 ghost lease soft-deleted;
2 defensible Chicago retail lease rows remain). Automation at 2026-06-14: only
`ai.agentic.cre-monitor` (every 3h) and `ai.agentic.cre-daily` (06:30) were
loaded; `cre_gate.py` was wired into `cre_daily_update.sh`. Superseded by the
2026-07-05 documentation snapshot. That snapshot is not current scheduler
evidence; use `bash cre_status.sh` and the 2026-07-11 operator runbook.

Historical snapshot last updated: 2026-07-05. Change-tracking / monitor layer (migration 007 +
`cre_monitor.py` + `cre_gate.py` + `collect.ts --monitor`) built, hardened, and
adversarially reviewed. 2026-06-13 session: `collect.ts` split into cohesive
modules (`types.ts`, `lib/`, `sources/<broker>.ts`; `collect.ts` stays the CLI
entry); monitor exclusions expanded to four (`jll`, `jll-investor`,
`cbre-dealflow`, `colliers`) for detail-derived ids; the coverage gate now
refuses disappearance on errored or truncated passes; 237 tests pass; committed
at `8d38e9cac`. The first gated `cre_monitor.py --apply` seed ran on
`avison-young` (seeded `cre_source_baseline`=1 and `cre_source_index`=2199, zero
events/queue/soft-deletes, board unchanged at 72,544). See
`HANDOFF_MONITOR_FIRST_APPLY_2026-06-13.md` and
`docs/firecrawl-ops/references/cre-monitor-subsystem.md`.
Prior listing-ingest evidence (2026-06-12 local time), from run finished at `2026-06-12T04:31:24.562Z`, validation on 2026-06-12, CBRE Deal Flow plus Colliers SalesTracker full ingests, NAI active-status-filtered ingest, Cushman full live ingest, Transwestern full live ingest, Marcus & Millichap full public sale ingest, and Lee & Associates full Buildout ingest on 2026-06-12. JLL Investor full sitemap detail ingest finished 2026-06-12 22:47 UTC (934 U.S. sale rows live); 50 stale early-probe rows soft-deleted 2026-06-12 ~23:25 UTC after user approval. Avison Young full detail-enriched ingest finished 2026-06-13 00:35 UTC and was live-ingested additively with 2,201 active rows.

This directory contains the production collector for public commercial real
estate listing inventory feeding EQUIRE. The supervised full-refresh procedure
is the checkpoint series above. The older `../cre_scrapers/` Python package is
legacy support for source probes and detail-page enrichment.

## Historical state snapshots

**Historical board and per-source counts:** the 2026-07-05 matrix records
107,783 active at that snapshot. Obtain current counts from a fresh validator
or exact checkpoint readback. The subsection below is an artifact record from
2026-06-11 through 2026-06-14.

Latest full artifact (historical):

```bash
out/full_latest_2026-06-11_230423.json
```

Latest full command:

```bash
npx tsx collect.ts --source=all --transaction=both --max-items=0 --page-cap=400 --concurrency=3 --out=out/full_latest_2026-06-11_230423.json
```

Result:

- 35,510 raw listing records.
- 33,488 unique staged upsert rows.
- 3,878 unique brokers.
- 41.6 MB artifact.
- 27:01.56 wall time.
- Live additive ingest completed through `psql`.
- `--mark-missing` was not used on that all-source run because Lee & Associates failed at the time; Lee was later completed through a source-specific cache assembly run.
- Fresh validation confirmed 33,488 latest artifact rows touched in Supabase and 34,218 active rows total because 730 older additive rows remained active before later source-specific reconciliations.
- After later source-specific ingests through JLL full detail enrichment,
  JLL Investor full sitemap detail ingest, and narrow stale-row cleanups,
  live Supabase active rows total 72,544 as of 2026-06-13 (the +944 over the
  2026-06-12 figure is the colliers-main bounded 943-row batch).
- 2026-06-14: the colliers-main full run was ingested additively (colliers
  brokerage 2,115 -> 17,001 active) and the Savills residential cleanup removed
  102 rows, so the live board reached **87,328 active** (superseded; see banner).

## Next Steps

Canonical go-forward plan: section 14 of
`docs/firecrawl-ops/references/cre-intelligence-system-design.md` (verified
per-source method audit plus the authorized build sequence in 14.4). Two tracks
are open:

1. **DONE 2026-06-14: `colliers-main` full run.** The full ~15,883-URL sitemap
   detail run converged (0 errors) against the resumable JSONL cache
   (`out/cache/colliers-main/`, 15,888 rows) and was ingested additively
   (`--no-mark-missing`, status activation OFF): 15,829 active rows (5,750 sale
   + 8,897 lease + 1,182 sale_or_lease), 0 soft-deleted, 0 duplicate
   external_ids. Colliers brokerage total is now 17,001 active (board 87,328 at
   2026-06-14; superseded). Main-site coverage is complete. See
   `HANDOFF_COLLIERS_MAIN_2026-06-13.md`.
2. **Change-tracking / monitor layer (007, observe-only) - hardened, first
   seed live.** Per section 14.4, complete and adversarially reviewed:
   - Migration 007 applied to prod (`cre_source_index`, `cre_listing_events`,
     `cre_enrichment_queue`, `cre_source_baseline`) plus the 002/004/005 ALTERs
     (widened status CHECK; neutral `source_lastmod`/`canonical_key` columns;
     `v_cre_recent_changes`). Registered in `../sql/000_run_all.sql`.
   - `collect.ts --monitor`: cheap enumeration-only pass. Four sources emit 0
     monitor rows because their persisted `external_id` is detail-derived and
     unrecoverable from cheap enumeration, so they stay on the full-sweep
     cadence: `jll` (numeric `property.id`), `jll-investor` (Salesforce
     `listing.id`), `cbre-dealflow` (`data.projectid` vs URL `listingPv`,
     ~78% mismatch), and `colliers` SalesTracker (SLP `ProjectId` vs
     index-paired map id, ~45% mismatch). `colliers-main` (sitemap `usa#####`)
     stays monitor-enabled. A 0-row monitor run writes an empty artifact instead
     of throwing.
   - `cre_monitor.py` + `cre_gate.py`: observe-only (never write
     `cre_listings.status`/`deleted_at`). Disappearance is triple-gated: the 0.7
     coverage fraction, `run_source_keys` membership, and a refusal for any
     source whose pass errored OR truncated this run (the last is not overridable
     by `--force-disappear`). Re-run `python3 -m pytest tests/ -q` for the
     current count (1402 pass as of 2026-07-05).
   - `collect.ts` is now modular (`types.ts`, `lib/`, `sources/<broker>.ts`);
     `collect.ts` stays the unchanged CLI entry. `npm run typecheck` clean.
   - Full operational rules and gotchas:
     `docs/firecrawl-ops/references/cre-monitor-subsystem.md`.

   DONE 2026-06-13 (gated, verified): the observe-only seed now spans ALL 11
   monitor-enabled sources. `cre_gate.py --apply --update-baseline` then
   `cre_monitor.py --apply` on the all-source `--monitor` artifact
   (`out/monitor/seed_all_2026-06-13.json`, mode=monitor, page-cap 60 to match
   the scheduled tier) seeded `cre_source_baseline`=11 sources and
   `cre_source_index`=73,693 rows, with 0 events / 0 queue and the board
   unchanged (72,544 live active, 0 live non-active, 0 NULL status). The 10 new
   sources were baseline-seeded silently; `avison-young` re-enumerated to the
   same 2,199 keys (0-event diff). `jll`/`jll-investor` now short-circuit their
   monitor pass before enumeration (no wasted paging). See
   `HANDOFF_MONITOR_FIRST_APPLY_2026-06-13.md` and the Phase-2 board-impact doc.

   Phase-2 status activation is now WIRED and hardened in `cre_ingest.py`
   (Choice (a) COALESCE + terminal-stickiness guard + default-off status-flip
   circuit breaker `CRE_STATUS_FLIP_MAX_FRACTION`). It activates **only** when
   `--activate-status` or `CRE_ACTIVATE_STATUS=1` is set on a daily/manual full
   ingest, NOT from the monitor path and NOT on routine scheduled ingests. The matching
   EQUIRE board-gate widening (Option B) is committed on
   `dynamically-display-cre-listing-data` branch `feat/multi-source-live-listings`
   (not deployed). Gate-0 (prod status CHECK) verified to already allow
   uc/pending/off_market.

   STILL GATED for explicit go-ahead (2026-06-13 snapshot, updated 2026-06-14):
   deploying the T3.2 consumer branch (must deploy BEFORE T3.1 activates),
   triggering the first live T3.1 activation, and applying the widened
   agent-facing `005` views (now `status IN ('active','under_contract','pending')`
   on this branch; live DDL apply gated, verified read-only as a zero-row no-op).
   NOTE: tiered schedules and `cre_gate.py` wiring shipped in code. A 2026-07-05
   document snapshot claimed an enrichment cadence cutover, but the 2026-07-11
   audit found no active CRE scheduler. See the top handoff banner.

The EQUIRE-facing view-gate / status activation (sections 12.4, Phase-2) stays
pending CRE_EQUIRE coordination and is NOT part of the additive build. Board
impact is quantified in
`docs/firecrawl-ops/references/cre-phase2-board-impact-2026-06-13.md`.

## Historical source matrix

Historical Supabase snapshot from `credeals` (2026-07-05). **Re-query before
quoting;** see **Agent rule: verify counts** at the top of this file. Board total
**107,783 active** included ~11,144 rows under additional seeded brokerages
beyond the then-20-source collector matrix (regional NAI franchises and
similar). The registry now includes all 25 recovered Buildout sources and six
dedicated restored adapters, but this historical table predates their live
canaries and should not be read as current coverage proof.

| Source | Active rows (sale / lease / sale_or_lease) | Status |
|---|---:|---|
| CBRE | 19,028 (4,222 / 13,144 / 1,662) | Internal JSON API through local Firecrawl stealth |
| CBRE Deal Flow | 1,836 (1,809 sale + 27 lease) | Public RCM ListingEngine; folded into `cbre` with `dealflow:` prefix |
| JLL | 10,741 (1,247 / 8,733 / 761) | Main public property feed with detail enrichment |
| JLL Investor | 934 sale | Folded into `jll` with `investor:` prefix; full sitemap detail run |
| Cushman & Wakefield | 11,318 (2,743 / 8,575) | Public API feed with detail enrichment |
| Newmark | 4,374 (1,123 / 3,249 / 2) | Public Algolia feed with People contacts |
| Marcus & Millichap | 3,124 sale | Public map ActivityIds + detail HTML; lease unsupported |
| Avison Young | 2,201 (636 / 1,432 / 133) | SharpLaunch feed with detail enrichment |
| Savills | 2 lease | Sale STRUCTURALLY CAPPED; 2 Chicago retail lease rows |
| SVN | 5,287 (2,660 / 2,189 / 438) | Public Buildout feed with durable page cache |
| NAI Global | 241 (183 / 58) | Infabode GraphQL; on-market labels only (leases may use `FOR_LEASE_ON_MARKET`) |
| Lee & Associates | 9,223 (2,611 / 5,691 / 921) | Public Buildout feed with durable page cache |
| Colliers (SalesTracker) | 1,172 sale | RCM investment-sale subset; folded into `colliers` |
| Colliers main (`colliers-main`) | 15,829 (5,750 / 8,897 / 1,182) | XML sitemap + JSON-LD detail; `main:` prefix |
| Transwestern | 2,021 (389 / 1,502 / 130) | Public GET feed with detail enrichment |
| Matthews | 3,563 (2,912 / 651) | Public sitemap + direct fetch (added 2026-06+) |
| Franklin Street | 413 (218 / 186 / 9) | Buildout inventory (`franklin-street`); sale/lease tokens |
| SRS | 2,122 (1,111 / 844 / 167) | SRS backend search API, paginated POST |
| Hanley | 102 sale | Embedded `rethink_properties` JSON on `/listings/` |
| Kidder Mathews | 3,108 (823 / 2,258 / 27) | Kidder backend search API, paginated POST |

## Start A New Session

Read these in order:

1. `AGENTS.md`
2. `scripts/firecrawl-ops/AGENTS.md`
3. `scripts/firecrawl-ops/cre_collector/AGENTS.md`
4. This file
5. `BROKERAGE_STATUS_2026-06-12.md` (historical per-broker snapshot; obtain current coverage/counts from live readback)
6. `docs/firecrawl-ops/references/cre-intelligence-system-design.md` (canonical architecture + go-forward monitoring plan, section 14)
7. `docs/firecrawl-ops/references/cre-equire-consumer-api.md` (how EQUIRE reads the data: views, SQL, env, quick start)
8. `docs/firecrawl-ops/references/cre-brokerage-completion-playbook.md`
   (reusable per-source completion, website-variation evidence, and fail-closed
   adapter guidance)
9. `docs/firecrawl-ops/references/cre-monitor-subsystem.md` (monitor/change-tracking layer: components, run model, hard gotchas) when touching 007, `--monitor`, `cre_monitor.py`, or `cre_gate.py`
10. `HANDOFF_COLLIERS_MAIN_2026-06-13.md` (colliers-main full run, COMPLETE 2026-06-14: converged + ingested additively, 15,829 active main-site rows)
11. `HANDOFF_MONITOR_FIRST_APPLY_2026-06-13.md` (monitor hardening + collect.ts modular refactor + first gated `--apply` seed) when touching the monitor layer or scaling the seed
12. `ENRICHMENT_WORKER_DESIGN_2026-06-15.md` (Tier-B `cre_enrich.py` queue worker + cadence restructure: monitor 2x/day, enrich every 4h, weekly additive backstop, daily retired; IMPLEMENTED in code, live cutover gated) when touching `cre_enrich.py`, `collect.ts --enrich-input`/`lib/enrich.ts`, `sql/010`, or the launchd tier set

Historical buildout/validation detail (handoff log, lessons, validation
snapshots, egress and security audits) lives in `archive/`; see
`archive/README.md` for the index and the durable nuggets each file still holds.

**Fresh machine (new clone, Mac, or Ubuntu/WSL)?** Start with
`SETUP.md` and run `bash cre_setup.sh` (one-command preflight + bootstrap:
toolchain, deps, env, API readiness, bounded public Interra inventory GET and
database-free dry-run ingestion). `--check` skips installation and collection;
its API check is GET-only readiness, not scrape or database transport proof.
Then run:

```bash
cd <repo>                         # the firecrawl clone root on this machine
bash scripts/firecrawl-ops/firecrawl_healthcheck.sh
cd scripts/firecrawl-ops/cre_collector
bash cre_setup.sh --check        # read-only health snapshot (skip if you just ran full setup)
bash cre_status.sh               # macOS scheduler/artifact preflight
# On Ubuntu/WSL, replace the command above with:
# bash cre_status.sh --scheduler external
npm run typecheck
python3 -m py_compile cre_ingest.py
npm run validate:supabase -- --out /tmp/cre_validate_latest.md
```

## Legacy scheduled backstop

`cre_daily_update.sh` is a legacy scheduled backstop. It does not use the
checkpoint CPU watchdog or create resumable per-source manifests, so it is not
the supervised full-refresh path. Use the checkpoint-series procedure above
for an operator-requested registry refresh.

When an explicitly approved legacy run is necessary, keep it additive while
any all-source errors or partial-source decisions remain:

```bash
cd <repo>/scripts/firecrawl-ops/cre_collector   # the firecrawl clone root on this machine
bash cre_daily_update.sh --no-mark-missing
```

Use default `bash cre_daily_update.sh` only after a clean all-source run has no Lee/source errors and the per-broker mark-missing guards are acceptable for that day.

## Supabase Access Model

Target project: `fhqycqubkkrdgzswccwd`, schema `credeals`.

The ingestor reads `POSTGRES_URL_NON_POOLING` or `POSTGRES_URL` from the env
file discovered by `load_db_url()` (`--env-file`, then `CRE_ENV_FILE`, then
`~/Documents/...` defaults). On this Mac, launchd sets
`CRE_ENV_FILE=~/.config/cre/equire.env`. It shells out to `psql` and prints only
the env file path, never the credential value.

The collector-owned `cre_*` base tables and `v_cre_*` views are service-role only. `anon` and `authenticated` do not have table or view `SELECT`. RLS is enabled with no public row policies by design. The display views use `security_invoker=true`, and `search_cre_listings(...)` plus `update_cre_listing_timestamp()` are executable by `service_role`, not by public browser roles.

If the UI-side live-board plan docs disagree with this posture, prefer
`archive/CONTRACT_SYNC_2026-06-12.md` plus the later UI-side hardening SQL notes.

Document and image tables store source URLs only. Do not download public PDFs or
images into Supabase storage for the bulk collector.

## Known Limits To Respect

- **Scheduler audit (2026-07-11).** No CRE launchd tier, marker, or collector
  artifact exists on the Mac mini. The 2026-07-05 document snapshot claiming
  loaded tiers and failures is historical only. Fresh-machine setup remains in
  `SETUP.md`, but runtime recovery is gated by the operator runbook.
- **Enrichment implementation.** `cre_enrich.py`, `collect.ts --enrich-input`,
  `sql/010` health views, and plist templates are implemented in code. They are
  not currently loaded on the Mac mini. See the operator runbook, not the
  historical Section 9 design, for recovery authority.
- Do not use `--mark-missing` after a run with Lee or other source errors.
- **Historical per-source evidence below:** every “was current” statement is
  bounded to its named 2026-06 artifact and is not a current freshness claim.
- Cushman & Wakefield was current for the named June snapshot from `out/cushman_full_2026-06-12_022841.json`: 11,318 active rows, 18,343 document URL rows, 24,278 image URL rows, 21,110 contact rows, 21,110 profile URLs, and 20,301 VCard URLs. Source-scoped `--mark-missing` soft-deleted 24 old probe rows.
- CBRE Deal Flow has been ingested from the public RCM endpoint. Do not use its reported 2,042 sale total as collected count; the public card pagination exposed 1,809 sale cards in the full run. A narrow cleanup soft-deleted 21 stale `dealflow:url:<sha1>` rows that duplicated newer enriched Deal Flow IDs.
- Do not store source PDF or image binaries in Supabase. Store URLs only.
- Colliers has two folded sources under the `colliers` brokerage. SalesTracker
  (`colliers`) uses the public RCM GET path. Main site (`colliers-main`) retains
  `main:` identities from the public property sitemap. The June 2026 baseline
  used per-page JSON-LD rendering; the current supervised refresh uses the
  explicit `COLLIERS_MAIN_COVEO_ENABLE=1` first-party path and exact sitemap/API
  reconciliation described above. Historical June counts are not current
  freshness evidence.
- Do not ingest NAI Global's unbounded Infabode feed as active inventory. Use only rows whose public `publicPost.listingStatus` contains `FOR_SALE_ON_MARKET` or, for leases, `FOR_LEASE_ON_MARKET`. The 2026-06-12 active artifact `out/nai_active_only_from_full_2026-06-12_044310.json` was live-ingested with source-scoped `--mark-missing`; 19 old rendered-card probe rows were soft-deleted.
- Transwestern was current for the named June snapshot from `out/transwestern_full_2026-06-12_121302_cleaned.json`: 2,021 active rows, 3,054 document URL rows, 4,838 image URL rows, 3,746 contact/profile/VCard URL rows, and 0 bad descriptions or bad asset URLs. The live DB needed the existing `sql/001_cre_brokerages.sql` Transwestern seed inserted before ingest.
- Marcus & Millichap was current for the named June snapshot from `out/marcus_full_2026-06-12_130035.json`: 3,124 active public sale rows, 16,771 image URL rows, 7,915 contact/profile URL rows, 0 document rows, and 0 final detail errors. Gated deal-room URLs stay in raw metadata only. Public lease remains unsupported.
- Lee & Associates was current for the named June snapshot from `out/lee_full_cache_2026-06-12_assembled.json`: 9,223 active rows, 9,062 image URL rows, 7,681 document URL rows, 9,223 contact rows, and 0 bad URLs, duplicate IDs, bad states, bad coordinates, or child orphans. The durable Buildout cache remains under gitignored `out/cache/buildout/lee-associates/`.
- Newmark was current for the named June snapshot from `out/newmark_full_refined_2026-06-12.json`: 4,371 active rows, 4,303 image URL rows, 3,961 contact/profile URL rows, 0 document rows, 0 missing states, and 715 old additive rows soft-deleted. Listing documents, full galleries, second/third broker joins, and VCards remain unproven.
- SVN was current for the named June snapshot from `out/svn_full_cache_2026-06-12_assembled.json`: 5,287 active rows, 5,235 image URL rows, 3,899 document URL rows, 5,287 contact rows, 0 duplicate external IDs, 0 bad URLs, 0 missing titles, 0 missing raw data, and 34 old rows soft-deleted. One active SVN row is missing state.
- JLL main property feed was current for the named June snapshot from `out/jll_full_detail_enriched_2026-06-12.json`: 11,230 collected sale/lease rows, 10,604 staged unique rows, 0 detail errors, 0 skipped missing URLs, 9,747 artifact document URLs, 28,254 artifact image URLs, and 23,801 artifact contacts/profile URLs. Live JLL main then had 10,741 active rows after 4,406 old same-URL rows were soft-deleted. Remaining duplicate source URL groups were 135 latest-batch sale/lease same-page variants.
- JLL Investor Center was current for the named June snapshot from `out/jll_investor_full_sitemap_detail_2026-06-12.json`: 934 active rows (all sale; lease not applicable for this path), 2,572 contact rows, 345 document URL rows, and 5,658 image URL rows. All jll-investor rows lack coordinates because the Investor detail path exposes none (known limitation, not a regression). Speed controls: `JLL_INVESTOR_DETAIL_WAIT_MS=1000`, `JLL_INVESTOR_DETAIL_FALLBACK_WAIT_MS=8000`, `JLL_INVESTOR_DETAIL_CONCURRENCY=4` (commit d0c9f5d63). The 50 stale early-probe rows were soft-deleted after user approval at ~23:25 UTC 2026-06-12.
- Avison Young was current for the named June snapshot from
  `out/avison_full_detail_2026-06-12.json`: 2,201 active rows, 2,571 document
  URL rows, 31,570 image URL rows, 4,128 contacts, 0 detail errors in the
  artifact field, and 0 non-property photo leaks after the Avison-specific photo
  filter fix. The full detail run used `AVISON_YOUNG_DETAIL_LIMIT=2200` and was
  live-ingested additively without `--mark-missing`. VCards remain absent from
  the public path, and broker profile URLs are sparse.
- **Historical Savills live-cap evidence (2026-07-31):** attempt
  `2026-07-31T145116Z` found three eligible lease records but the nominal U.S.
  sale endpoint exposed only two explicitly non-U.S. rows. The artifact was
  rejected before baseline, ingest, status activation, or `--mark-missing`.
  Preserve this dated failure and the old two-lease-row snapshot as history,
  not a permanent baseline or current blocked/whole-source status. Later
  like-for-like commercial-scope correction and ordinary acceptance are governed
  by [AGENTIC-4364](https://linear.app/agenticassets/issue/AGENTIC-4364); every new
  artifact must still prove complete eligible sale *and* lease coverage.
- `cre_ingest.py` now drops non-HTTP contact profile/avatar/VCard URLs and
  non-HTTP document URLs. Reingesting the complete Lee and SVN artifacts
  refreshed child rows and reduced active bad contact avatar URLs from 37 to 0.
- `cre_ingest.py --mark-missing` now refuses incomplete folded source coverage.
  For parent slugs with sub-sources, such as `cbre` plus `cbre-dealflow` or
  `jll` plus `jll-investor`, all known source keys must be present in the same
  ingest batch before parent-level soft deletes can activate.
- **Additive migrations (2026-06-15) are APPLIED to prod; history is live.**
  Migration `009_cre_history_retention.sql` (APPLIED 2026-06-15, verified) added
  `cre_listing_price_history`, `cre_listing_contacts_archive`,
  `cre_listing_documents_archive`, three `prior_*` columns on `cre_source_index`,
  and the `trg_cre_listings_block_history_delete` retention trigger; the ingestor
  writes price-history snapshots on watched-field changes (existence guards keep
  it safe regardless). Migrations `011`/`012`/`013`/`014` are ALSO applied to
  prod (2026-06-15): `011` media/links tables + widened `doc_type` CHECK, `012`
  institutional + geo columns, `013` `cre_listing_om_facts`, `014`
  `cre_zip_cbsa_crosswalk` (33,791 rows). The three additive backfills
  (`cre_backfill_raw_data.py`, `om_classify_existing.py`, `cre_geo_backfill.py`)
  also ran `--apply`, all COALESCE-keep, board unchanged at 87,328 active. See
  the 2026-06-15 banner at the top of this file.
- **Migration `016_cre_listing_lifecycle.sql` was applied on 2026-09-09 under
  Cayman's AGENTIC-1229 approval.** It remains excluded from `000_run_all.sql`.
  The exact SQL SHA-256 was
  `112e7acc30245fa90cdaffbc8b5dfa219f6ca1af07379ecd84ba4785cfba9e7e`;
  the single production transaction initialized 105,050 source-index rows and
  the runbook's 11/11 lifecycle readback checks passed. This application does
  not authorize status activation, mark-missing, or scheduling. Use
  `docs/firecrawl-ops/references/cre-listing-lifecycle-runbook.md` for the
  contract and rollback procedure.
- **Weekly mark-missing, status-activation go-live, and the consumer board-gate
  deploy remain GATED for explicit go-ahead.** Do not pass `--activate-status`,
  enable the `CRE_WEEKLY_MARK_MISSING=1` soft-delete escalation on the weekly
  tier, or apply the widened `005` views until coordinated with the EQUIRE
  CRE_EQUIRE deploy. See the phase2 board-impact doc's activation runbook. The
  weekly tier itself is now ADDITIVE by default (`--no-mark-missing`), so loading
  it as the backstop is safe; only the soft-delete escalation is held.
- **Enrichment scheduler status.** The 2026-07-05 failures are historical
  observations, not a currently running tier. Use the read-only preflight and
  operator runbook before any recovery. Weekly mark-missing escalation
  (`CRE_WEEKLY_MARK_MISSING=1`) remains gated.
- Do not treat legacy `cre_scrapers` active flags as production collector status.
- Do not stage `node_modules/`, `out/`, `__pycache__/`, or generated SQL artifacts.

## Operational Recovery

**Dormant until explicit runtime-recovery and scheduler approval.** The Mac
mini currently has no CRE scheduler installed. Start with `bash cre_status.sh`
as a read-only preflight, then follow the operator runbook. Do not use the
historical launchd recovery commands below to create or restart a job.

- **Missed or failed scheduled run.** Do not re-kick a tier or run a manual
  catch-up while the scheduler is disabled. Record the read-only preflight and
  obtain the runbook's named approval before any runtime action.
- **Clear a wedged lock.** The tiers serialize through the canonical Python
  `SharedLock` authority at `out/daily/.cre.lock`, including the persistent
  authority and recovery-sync sidecars. `cre_run_tier.sh` never reclaims or
  removes that namespace. A wedged or quarantined lock is an operator-recovery
  stop: preserve it, record `cre_status.sh` evidence, and use only the governed
  quarantine recovery procedure after its explicit runtime-recovery approval.
  Never modify lock artifacts while a real run is active; they prevent additive
  and mark-missing work from overlapping.
- **Reclaim disk.** Both runners self-prune on exit (daily keeps 14
  `run_*.json` / 29 `run_*.log` / 14 `gate_*.json` under `out/daily/`; the tier
  dispatcher keeps 24 `monitor_*.json` + 24 `monitor_*.log` under `out/monitor/`
  and caps the launchd `cre-*.{out,err}.log` files), so growth is bounded
  without intervention. `cre_status.sh` warns past ~4GB (`out/daily`) / ~8GB
  (`out/monitor`). Preserve referenced generation artifacts, source observations,
  manifests, validation/readback, audit and recovery evidence until the owner has
  reviewed reconciliation and applicable retention. Use only the existing scoped
  pruning; Git ignore status does not authorize blanket `out/` deletion.
