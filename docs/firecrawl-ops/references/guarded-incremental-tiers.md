Governed by [AGENTIC-3752](https://linear.app/agenticassets/issue/AGENTIC-3752), implementation [AGENTIC-4141](https://linear.app/agenticassets/issue/AGENTIC-4141) and [AGENTIC-4154](https://linear.app/agenticassets/issue/AGENTIC-4154).

# Guarded incremental CRE trials

## Operational priority

Keep the supported Windows pipeline running from current, healthy state. Check
for an active local owner, target and service health, and unresolved write
outcomes before dispatch. A source-local failure or denial should hold or skip
that source while eligible sources continue on a supported runner; report the
partial outcome. A global target, ownership, integrity or unknown-write problem
still stops the affected write. The full 51-source acceptance program is not a
prerequisite for routine operation. No Mac readback is required to resume this
Windows pipeline, and its setup remains unchanged.

Saved incident packets and the 900-second rule are specific to the legacy
held-task recovery path, not a standing condition for ordinary resume. Existing
commands still enforce their implemented checks; this guidance does not bypass
them. For routine reviewed code updates, follow the current-state procedure in
[Development and Runtime Checkouts](development-and-runtime-checkouts.md).

The Windows desktop uses Docker Desktop with the existing WSL2 backend and an
ext4 Ubuntu checkout. `cre_guarded_tier.py` adds a foreground trial entrypoint
for explicit-source inventory observation and small enrichment batches. It
does not install or enable a scheduler. Existing Mac launchd commands retain
their behavior; they do not acquire these new protections automatically.

## What each mode does

| Invocation | Provider work | Database work |
| --- | --- | --- |
| `monitor --source KEY` | Current inventory for that source, collector concurrency1 | None; monitor transforms the artifact in dry-run mode |
| `monitor --source KEY --apply` | Same complete inventory check | Existing monitor audit job, index observations, events, neutral listing metadata and eligible enrichment queue entries |
| `enrich --source KEY` | None | None; prints the proposed queue claim SQL |
| `enrich --source KEY --apply` | Details for an exact-source queue batch | Claims, additive listing ingest, queue completion/retry accounting |

JLL, JLL Investor, CBRE Deal Flow and Colliers
SalesTracker are excluded from inventory monitoring; use separately admitted
checkpoint runs. The default inventory trial does not enqueue work. Neither
inventory mode refreshes listing detail. The enrichment SQL dry-run does not
test rendering.

Explicit monitor apply reuses the existing transactional worker. It updates
source-index observations/presence, records its audit job and events, and may
update existing listings' `source_lastmod` and `canonical_key`. Those neutral
updates can advance trigger-managed `updated_at`; that timestamp is not proof
of fresh listing detail. It does not change listing status or deletion.

Queueing has a narrower scope than general discovery: a first-ever source-index
seed emits no events or queue entries. A newly enumerated identity without an
existing listing row is counted as `enumerated_unmatched` and is not queued,
even on later monitor passes. For existing listings, observed status and price
fingerprint changes can queue enrichment; revision-only, text/image/document-only
changes and reappearance alone do not automatically queue it. Full acquisition
remains responsible for creating previously un-ingested listings.

An unchanged monitor fingerprint covers the observed price and status fields.
If detail age or a reliable change signal is unknown, use the existing guarded
source refresh to obtain current detail evidence. A fresh
`cre_checkpoint_series.py --sources all --page-cap 0` is a manual full-scope
backstop. A finite scope can reverify a source between full runs. Scope is
independent of Windows Task Scheduler cadence. Both invocations require their
ordinary additive write and readback gates. Strict JLL can reuse a detail from
the same generation only with a current detail observation timestamp. A stale,
missing or malformed detail clock takes the ordinary uncached acquisition path.

Unbound Matthews enrichment is refused before listing ingestion or claim
completion. Its caller-bound targeted contract requires a current sitemap,
genuine detail observations and the existing Linux/WSL guarded owner, with a
work deadline of at most 600 seconds. The source-specific
[Matthews admission reference](matthews-enrichment-admission.md) records the
contract and its acceptance status. A source adapter registration or successful
partial detail fetch alone does not grant queue-write authority.

An applied enrichment uses the existing worker semantics, with an additional
database target fingerprint checked before claims and passed to the ingest
child. An uncertain bound-ingest failure retains claims for reconciliation.
Applied monitor work similarly binds the database target before loading prior
state or executing its transaction. Its summary is emitted before SQL execution:
enqueue counts are proposed candidates, not committed inserts or net queue
growth. Require terminal success and exact database readback for that proof.

No mode enables status activation, listing mark-missing, coverage-baseline updates, OM extraction
or DDL. No-write inventory success does not admit a source through the strict
coverage gate or certify a full refresh.

## Run a supervised trial

From the deployed Ubuntu collector directory, read the existing diagnostic with
its approved private environment-file reference. Replace `REVIEWED_SHA` below
with the full approved commit; use the configured environment-file path on
another host, never a database URL on the command line:

```bash
REVIEWED_SHA='replace-with-full-approved-commit'
CRE_ENV_FILE="$HOME/.config/cre/equire.env" bash cre_status.sh --scheduler external --expected-sha "$REVIEWED_SHA"
```

External mode does not discover the Windows task's explicit Linux environment
file. It still checks legacy monitor/enrich/weekly artifacts: retain stale or
missing-marker warnings, but do not treat them alone as a failed current Windows
Task Scheduler/checkpoint-series refresh. Check the current configured task,
source scope, local owner/recovery state and applicable queue gates. Consult
prior receipts when needed to resolve an actual uncertain operation; never launch
legacy tiers merely to clear their warnings. The current entrypoint requires a
clean checkout, expected SHA and matching local `origin` tracking tip; it does
not fetch or pull. For a reviewed update, select the merged commit first and
update tracking and runtime at an idle boundary.

From PowerShell, sample Windows without starting WSL or writing files:

```powershell
pwsh -NoProfile -File scripts/firecrawl-ops/cre_collector/windows/Invoke-CreGuardedTier.ps1 -CheckOnly
```

Run a bounded no-write inventory trial after deploying the reviewed commit to
the existing Ubuntu checkout:

```powershell
pwsh -NoProfile -File scripts/firecrawl-ops/cre_collector/windows/Invoke-CreGuardedTier.ps1 `
  -Tier monitor -Source interra-realty -ExpectedSha <full-reviewed-sha> `
  -DeadlineSeconds 600
```

The defaults select `Ubuntu-24.04`, Linux user `cayman`,
`/home/cayman/code/firecrawl`, and the private
`/home/cayman/.config/cre/equire.env`. Override the explicit parameters on
another host. Never pass a database URL or password on the command line.
The Windows launcher explicitly pins Firecrawl to `http://127.0.0.1:3002`
inside Ubuntu; it does not inherit a hosted Firecrawl endpoint.

Linux operators can invoke the same foreground entrypoint directly:

```bash
python3 cre_guarded_tier.py monitor --source interra-realty \
  --expected-sha <full-reviewed-sha> --deadline-seconds 600
python3 cre_guarded_tier.py enrich --source hanley --batch 2 \
  --expected-sha <full-reviewed-sha> --deadline-seconds 600
```

Adding `--apply` to the enrichment command performs real queue and listing
writes. Adding it to monitor performs the observation, neutral metadata and
queue transaction described above. Require a permitted supervised trial, approved target,
healthy existing services and exact artifact/database readback before doing
that. Use the real generation artifact to assess data freshness and quality;
a successful worker exit alone is not a production acceptance certificate.
Do not run an applied trial while a full refresh owns the canonical lock.

## Protection and operator controls

The Linux owner arms the existing canonical recovery fence before any native
child, reuses checkpoint CPU/memory watchdogs and owns each subprocess group.
Enrichment claims are capped at50; monitor checks the complete selected-source
inventory and its transaction is not limited by that batch parameter. The work
deadline is30 to14400 seconds. Applied Matthews enrichment is limited to600
seconds and its one-shot Linux/WSL ownership contract; a longer generic deadline
is refused before claims. Cleanup
has the checkpoint's separate grace/join budgets; the work deadline does not
preempt a blocked kernel call or certify cancellation of remote work.

The PowerShell launcher measures whole-Windows CPU and physical memory using
Microsoft's native APIs. It refuses admission at90% CPU or below8GiB available
physical memory, and refuses missing, invalid, stale or unsupported-topology
evidence. These are conservative local admission settings, not Microsoft
standards. The Linux owner rejects stale/future Windows admission timestamps
before work. This is start-time host admission. Later native Windows load is
not monitored; Linux watchdogs observe the VM and visible cgroups. Retain the
current WSL ceiling and reassess from measured runs.

Linux receipts and guard journals are under `out/guarded-tiers/<run>/`.
Windows launch audit receipts are under `out/windows-launcher/` in the Windows
checkout. They are audit artifacts, not locks or scheduling authority. Receipt
paths and exit status are returned in the foreground.

### Windows output and audit

For Windows output capture, start the launcher in a fresh PowerShell process,
using `pwsh.exe -NoProfile -File <launcher-path> ...` or
`powershell.exe -NoProfile -File <launcher-path> ...`. Before admission sampling,
a normal invocation publishes an atomic `admission_pending` audit and prints
its audit, stdout and stderr paths. Read a running stream with
`Get-Content -LiteralPath <stdout-path> -Wait`; stderr has its own file. The
helper flushes retained chunks while the native process runs. Custom .NET
readers must open with `FileAccess.Read` and `FileShare.ReadWrite` to coexist
with the writer; `File.ReadAllLines` uses incompatible sharing on an active log.
Read-only readers of atomically replaced JSON audit/control files must also grant
`FileShare.Delete`; denying it can block `File.Replace` and fail the producer's
publication. Keep `FileAccess.Read`, bounded complete-JSON handling, and the
existing private-control authority checks.
Treat only complete lines as output, and keep reads bounded. A live reference is
a locator, not owner or settlement authority. The
sidecars share the existing flat audit basename. `-CheckOnly` writes none of
these files. Parser and parameter-binding failures occur before the script body
and therefore cannot publish an audit.

Each stream stores at most1MiB of raw bytes, including UTF8 output. The helper
continues draining and discarding after that cap or a sink-write failure.
Counts, truncation, EOF and read/write/flush/close failures are recorded in the
audit, which has its own64KiB publication cap. `CapturedBytes` counts completed
writes; a partial failed write has uncertain retention. A capped file can end
within a UTF8 character. Intentional truncation
alone preserves the native exit code; an actual capture failure makes the
wrapper nonzero even when the native exit was0. Output is retained in files
rather than echoed without a bound into the foreground console.

The native process remains foreground for its whole lifetime. Only the drain
after native exit is time bounded: up to2 seconds for EOF, then up to1 second
per reader to join after cancelling that reader's pending Windows IO. A
descendant retaining a pipe can produce incomplete capture. An unjoined reader
or start-attempt/post-start helper uncertainty permanently refuses subsequent
captures in that loaded helper; use a fresh `-File` host. This does not kill processes,
terminate WSL, or establish Linux settlement. Once native exit is observed, a
reader that cannot join is reported as incomplete. A blocked sink can also
fill a pipe and prevent native exit; this wrapper has no outer hard deadline.
The Linux owner's independent work deadline remains a separate boundary.

Audit `dispatch=pending` means the helper may have attempted dispatch if it
subsequently threw or disappeared. `attempted` records a returned start-attempt
result; `returned` records an observed native exit. `nativeExitCode` and
`wrapperExitCode` are separate; existing `exitCode` remains the observed native
code when available. Terminal-audit failure returns1 and by default leaves the previous
valid receipt, which may still show pending work. Admission refusal keeps
ordinary launcher exit1; CheckOnly resource refusal uses75. These audit statuses
never certify a refresh or clear a Linux fence.

`captureHelperSha256` identifies the exact helper bytes decoded and compiled;
a mismatched cached helper type refuses dispatch. `launcherFileSha256Observed`
is an informational disk-file observation, not proof of the bytes previously
parsed by PowerShell. An exact early Linux run-directory line in stdout is
retained as `ObservedRunDirectory`, with conflicting references flagged. It is
only an operator correlation hint. The owner-bound stop helper still validates
the selected run independently, and `linuxSettlement` always remains
`unverified` in the Windows launcher audit. Logs retain child output locally;
the launcher does not dump environment values or exception details into audits.
Child stdout/stderr can contain business data or diagnostics. Keep these ignored
local artifacts private and review/redact them before sharing.

The capture helper leaves ordinary argument atoms unquoted so actual WSL
recognizes options such as `-d` and `--exec`; empty arguments, whitespace and
embedded quotes retain Windows argument escaping. The opt-in
[`Test-CreWslCapture.ps1`](../../../scripts/firecrawl-ops/cre_collector/windows/Test-CreWslCapture.ps1)
checks the shipped helper against the System32 WSL executable using only a
synthetic environment value and literal arguments. Run it in fresh Windows
PowerShell 5.1 and installed PowerShell 7 hosts with `-NoProfile -File` and
`-RunWslRoundTrip`. Without that switch it creates no files and dispatches
nothing. This proof establishes argument transport; it does not run a CRE tier
or establish provider, database or Linux-owner settlement.

### Optional Windows notifications

`-AlertWebhookFile <absolute-Windows-path>` optionally enables one failure-only
notification per launcher invocation by default (`-NotificationMode Failure`).
Provision the endpoint file outside every
Git checkout, under the scheduled Windows user's ownership. Its Windows ACL
must grant access only to that user, SYSTEM and Administrators. The helper
validates the actual opened handle before reading: a local fixed-drive regular
file, no reparse point or additional hardlinks, at most 4096 bytes, with the
required owner/ACL. Use UTF8 without a BOM, containing one well-formed HTTPS
URL and optionally one final newline. Broad ACLs, alternate streams, multiline
input, URL credentials/fragments and invalid endpoints refuse notification.
Do not put the endpoint itself in task arguments, environment values or Git.

For example, add only the file reference to the existing foreground command:

```powershell
-AlertWebhookFile 'C:\Users\<user>\.config\cre\failure-webhook.url'
```

The default is unconfigured and quiet. In `Failure` mode, successful work does not read the file
or send, and `-CheckOnly` never initializes notification, reads its secret or
sends, including when admission fails. Ordinary admission, native-start,
capture and initial/terminal audit failures can attempt a notification while
the script body still has control. The fixed payload contains the Windows
attempt ID, tier/source and observed exit codes, and explicitly says Linux
settlement is unverified. It includes no environment, argv, business output
or exception text. The endpoint and payload reach curl only through stdin;
curl output is discarded except for its three-byte HTTP status.

Curl has a 10-second request timeout, no retries, no redirects, no URL globbing,
verified TLS, and its default config file disabled. The local helper waits up
to 11 seconds for native exit plus up to 1.5 seconds of IO join/cancellation;
filesystem/setup or kernel stalls are not a hard total-duration guarantee.
An unexited curl or unjoined IO is `unverified`, retains unknown evidence as
applicable and refuses further sends in that loaded helper; use a fresh
`-File` shell. Start-attempt or IO-setup uncertainty uses the same conservative
status and fresh-host requirement. No process is killed or claimed settled by
a timeout.

To request a concise start and terminal success/failure pair, add
`-NotificationMode StartFinish` alongside the private file reference. The
scheduled-task installer accepts and forwards both options; its preview/action
contains only the file path. `StartFinish` requires a valid private endpoint
file, checked before actual task registration and before launcher readiness or
Linux dispatch. A missing, empty, malformed or unsafe file refuses that
configured invocation. Preview and `CheckOnly` remain secret-free. Use
`windows/Test-CreNotificationConfig.ps1` from the collector directory for an
explicit per-machine no-network check; exit `0` proves valid local configuration,
not endpoint authorization or Slack delivery. The
[Slack setup guide](../../../scripts/firecrawl-ops/cre_collector/slack-setup.md)
records the default file location and exact command.
The start message identifies a **Windows attempt**, after option validation and
the initial durable audit, before API readiness and fresh Windows admission.
It explicitly says collection has not started. A later readiness or
resource refusal therefore produces a terminal failure for the same locally
audited attempt; technical IDs are kept out of ordinary channel text.
An initial audit or option failure can send only the terminal failure. Parameter
binding failures cannot send. There are no progress or per-listing messages.

Terminal notification follows terminal audit publication, or explicitly reports
that publication failed. The existing `notification` audit field remains the
terminal outcome; `notificationStart` independently records the start outcome,
and `notificationMode` records the selected behavior. Each phase is attempted
at most once. Notification failure preserves the operation's exit code and
never retries the collector or its database writes. Human-readable messages
name the brokerage and report verified listings only after the read-only
`cre_notification_summary.py` checks exact owner-bound terminal series/child
receipts and generation readback. A stdout reference is only a locator; any
stdout/stderr conflict refuses the summary. Missing or unverified evidence
produces a count-unavailable message, never an inferred database success.
The [summary metric contract](../../../scripts/firecrawl-ops/cre_collector/slack-setup.md#what-the-summary-means)
explains transaction scope, duration, count limits and unmeasured insert/update
categories. Technical evidence stays in the audit. No extra database query or
Slack transport is introduced. The separate read-only frontend has a
twelve-second native deadline, a ten-second Linux budget and bounded stream
cleanup. Only that optional frontend may be terminated on expiry; foreground
pipeline capture retains its original wait and never uses this deadline.
`CheckOnly` remains quiet and never reads the endpoint in either mode.

For Slack, provision an [Incoming Webhook](https://docs.slack.dev/messaging/sending-messages-using-incoming-webhooks/)
bound to the intended channel, then
verify one authorized delivery by reading that exact channel. A Codex Slack
connector session is not an unattended Task Scheduler credential. The generic
sender records HTTP acceptance only, not Slack message readback; it does not
implement the authenticated `chat.postMessage` API. No Slack credential or
channel is provisioned by installing these scripts. The native
`Test-CreLifecycleNotification.ps1`, `Test-CreReadableNotification.ps1` and
`Test-CreScheduledTask.ps1` fixtures cover phase ordering, private audit IDs,
readable metrics, audit faults, quiet defaults and action serialization
without contacting Slack, providers or the database.

The recommended Windows location is
`$env:USERPROFILE\.config\cre\cre-pipeline.webhook`, containing only the URL.
Keep the file private as described above. The root `.env` configures Docker
Compose; the native scheduled launcher does not load it. Document the file
reference in the task configuration rather than placing the URL in Git. For
another Windows computer, provision its private file and use the same
`$env:USERPROFILE` expression; no hardcoded username or repository edit is needed.

### Credential layout across Windows and Mac

Use `~/.config/cre/` as the private CRE credential directory on each host.
Keep setup instructions and non-secret examples in this repository; provision
the actual values separately on each computer. Do not synchronize credentials
through Git, copy them into `local/machine.md`, or collect unrelated service
keys into one shared environment file.

| File | Format and consumer |
| --- | --- |
| `~/.config/cre/cre-pipeline.webhook` | One URL only, UTF8 without a BOM; Windows uses `-AlertWebhookFile`, while the existing Mac tier wrapper uses `CRE_ALERT_WEBHOOK_FILE`. |
| `~/.config/cre/equire.env` | Approved database `KEY=value` settings; select explicitly with the collector's `--env-file` or `CRE_ENV_FILE`. |
| Repository root `.env` | Optional Docker Compose settings, kept out of Git; this does not configure the native Windows task or automatically load CRE credentials. |

On Windows, `~` means `$env:USERPROFILE`. The database consumer runs inside
Ubuntu, so its `equire.env` belongs in the Linux user's home, currently
`/home/cayman/.config/cre/equire.env`; the Windows notification file belongs in
the Windows user's home. Do not move or replace an existing database file while
adding Slack. Windows webhook files require the owner/ACL checks above. On Mac,
use the Mac user's own home directory, an owned private directory (mode `700`)
and an owned webhook file with mode `600` (or read-only `400`). Preserve existing
values when creating files; never use a setup command that truncates them.

The existing Mac wrapper supports failure alerts through this file format;
Windows `StartFinish` behavior is specific to the native Windows launcher.
Setting a path does not install or enable a Mac schedule. For migration,
provision the needed credentials privately on the destination, update only
non-secret file references, and verify delivery and database identity before
changing the active writer.

The audit records `not_configured`, `not_attempted`, `http_accepted`, `failed`
or `unverified` notification status when writable. Exact HTTP 2xx with native
exit 0 and completed IO means HTTP acceptance, **not destination delivery or
readback**. Notification failure never changes the original launcher exit.
An audit failure still returns its original failure code; when notification
is configured, a later best-effort audit write may retain its explicit
audit-failed status and notification result. Missing initial evidence or a
failed metadata update remains incomplete evidence.

This is not outage paging or cross-run deduplication. Parser/binding failure,
forced launcher death, logout/reboot or an unavailable Windows/network host
can prevent sending. Exact authorized destination binding, scheduled-user
access and an approved delivery/readback test remain operational acceptance
on AGENTIC-3752; no endpoint is configured and no message is sent by installing
this code.

A known, locally settled checkout or credential-file admission refusal can
publish `preflight_refused` and clear its barrier after guards stop and the
terminal receipt is durable, provided no tier worker or uncertain native
command remains. It did not collect or write data. A failure or interruption
after tier dispatch retains the barrier for reconciliation; a busy host or
stale checkout must never be reported as a successful refresh.

| Exit | Meaning |
| --- | --- |
| `0` | Selected trial completed; inspect its scope and receipt |
| `1` | Refusal/failure; inspect receipt and canonical recovery state |
| `73` | Active owner or recovery barrier prevented dispatch |
| `75` | Required resource evidence or pressure prevented/interrupts work |
| `124` | Work deadline expired; inspect settlement and recovery state |
| `130` | Operator interruption; inspect settlement and recovery state |

For a direct Linux foreground trial, use Ctrl+C for cooperative cancellation.
Do not delete lock files or retry around an armed recovery barrier. Follow the
existing checkpoint recovery procedure and reconcile uncertain provider/DB
work before a successor. The Windows launcher's disappearance or Task
Scheduler's **End** action does not prove Linux work stopped:
[Microsoft documents that wslhost can retain its lifetime](https://github.com/microsoft/WSL/blob/master/doc/docs/technical-documentation/wslhost.exe.md).
The independent Linux deadline still applies to a surviving owner. Abrupt
Linux owner death leaves the durable fence armed.

### Cooperative stop for one exact Linux incremental run

Part of [AGENTIC-4163](https://linear.app/agenticassets/issue/AGENTIC-4163).
After a reviewed deployment containing this helper, the one-shot Linux CLI
prints its run directory before starting native work. Copy that exact run ID;
there is no "latest run" selector. Request a stop from Windows with:

```powershell
& .\scripts\firecrawl-ops\cre_collector\windows\Stop-CreGuardedTier.ps1 `
  -RunId '2026-10-13T230000Z-0123456789ab' -WaitSeconds 45
```

The example ID is a placeholder. `-CheckOnly` prints the invocation without
starting WSL or validating an owner. The wrapper forwards to
`python3 cre_stop_guarded_tier.py --run-id ID --wait-seconds 45` in the selected
Ubuntu clone. Stop requests skip Windows CPU admission. Wait is bounded to
1–120 seconds; this does not preempt a blocked kernel call.

New canonical lock directories and their immediate authority parents are
created with owner-only mode 0700, independently of ordinary inherited umasks.
Existing safe parents, including mode 0755, keep their mode and identity.
A symlink, different owner, or group/world-writable immediate parent refuses
before authority files are created or updated; existing unsafe directories are
never chmodded into admission. This boundary covers the immediate parent, not
a recursive permission change to outer ancestors.

The helper checks the private receipt, process birth/boot/namespace/user,
canonical lease and authority inode/token/generation, and the owner's actual
held flock descriptor. It sends one cooperative SIGTERM through a Linux pidfd,
then waits on the same handle for owner exit and matching terminal evidence.
It never signals a bare numeric PID or process group, escalates to SIGKILL,
stops Docker, or changes a recovery barrier. The existing owner remains
responsible for its bounded child-group cleanup and watchdog shutdown.

JSON output distinguishes `completed` from
`terminal_local_settlement_confirmed`, with the actual `terminal_status`,
`signal_sent`, `owner_exited`, `local_settlement`, and `recovery_fence` fields.
Exit 0 requires a matching terminal receipt, stopped watchdogs, and confirmed
local settlement or a verified pre-native `not_started` state. Natural completion racing the request is reported
as completion, without claiming that the request caused cancellation. Exit 1
means refusal before a verified stop; exit 2 means timeout or unverified
terminal/settlement evidence. Inspect the retained receipt and recovery state.
Known interrupted work retains its recovery fence even when local child groups
settled. Local settlement does not prove remote provider cancellation or SQL
rollback, and the helper never clears a fence or authorizes a retry.

Only the actual one-shot Linux process entrypoint publishes this capability.
This capability handles incremental runs only. Imported/library calls, Mac
runs, old receipts and legacy checkpoint series have no retrofitted stop
capability. New opt-in controlled series use the separate
`Stop-CreCheckpointSeries.ps1` helper and the
[series control contract](../../../scripts/firecrawl-ops/cre_collector/START_HERE.md).
Missing pidfd support,
stale or malformed evidence, ownership changes and permission failures refuse
the request. Keep the direct foreground Ctrl+C procedure for Mac; Task Scheduler
End and forced `wsl.exe` termination remain insufficient settlement evidence.

## Windows Task Scheduler installation and acceptance

Before dispatch, the launcher shares one 90-second startup budget between
anonymous HTTP 200 readiness at `http://127.0.0.1:3002/` and fresh Windows
memory admission. For a series, a short probe that gets no HTTP response
allows one `docker desktop start --detach` request if no Desktop or backend
process exists and Docker's standard Windows installation is present. This
uses the existing containers and their restart policies. The launcher waits
for API readiness within the original budget even if the start command has
returned. It records the request outcome when considered. Low memory, invalid
telemetry, or budget expiry still prevents dispatch. Once dispatch begins,
startup admission never replays the Linux invocation.
`-CheckOnly` remains a one-shot resource-telemetry check with no API request or
audit write. This behavior does not create or enable a scheduler.

The opt-in installer from [AGENTIC-4265](https://linear.app/agenticassets/issue/AGENTIC-4265)
creates a visible task under `\Agentic Assets\CRE\`, calling the existing
foreground launcher. It uses the current signed-in user's SID, an interactive
token and least privilege, with `IgnoreNew`, missed-start catchup, no wake and
no hard termination. Linux owns the finite work deadline and settlement;
Task Scheduler has no competing execution timeout. The task cannot run while
this user is logged out. Readiness still depends on the existing reviewed
Firecrawl containers coming up within the startup budget.
`IgnoreNew` applies only to repeated instances of the same task. Late catchup
can collide with another CRE task; the shared owner must refuse overlapping
work, not force-clear a lock or promise a queued retry.

Run the installer from the **operational native launcher checkout**, for both
preview and registration. The installer derives both the task's launcher path
and working directory from its own location; invoking the copy in
`firecrawl-dev` would bind the task to the development checkout. On this
workstation the operational checkout is `$env:USERPROFILE\GitHub\firecrawl`;
use the actual reviewed native checkout on other installations.

Preview an exact source and reviewed, deployed SHA from PowerShell:

```powershell
$taskOptions = @{
    TaskName = 'Interra Refresh'
    Tier = 'series'
    Source = 'interra-realty'
    ExpectedSha = '<full-reviewed-deployed-sha>'
    WorkDeadlineSeconds = 3600
    AcknowledgeDatabaseWrites = $true
    AdmitCurrentInventorySource = 'interra-realty'
    DailyAt = '08:00,20:00'
}
# Optional, after provisioning the private channel webhook file:
# $taskOptions.AlertWebhookFile = (Join-Path $env:USERPROFILE '.config\cre\cre-pipeline.webhook')
# $taskOptions.NotificationMode = 'StartFinish'
$nativeRoot = Join-Path $env:USERPROFILE 'GitHub\firecrawl'
$installer = Join-Path $nativeRoot 'scripts\firecrawl-ops\cre_collector\windows\Install-CreScheduledTask.ps1'
& $installer @taskOptions
```

Preview starts no task, WSL, provider or database work. Inspect its action and
confirm that the `-File` launcher is in the operational native checkout and
`WorkingDirectory` is its root before using the same installer for registration.
After registration or an action change, read back both paths and the task state:

```powershell
$task = Get-ScheduledTask -TaskPath '\Agentic Assets\CRE\' -TaskName $taskOptions.TaskName -ErrorAction Stop
$task.Actions | Format-List Execute, Arguments, WorkingDirectory
$task | Get-ScheduledTaskInfo | Format-List LastRunTime, LastTaskResult, NextRunTime
Get-ScheduledTask -TaskPath '\Agentic Assets\CRE\' | Format-Table TaskName, State
```

Compare the launcher path and working directory with the reviewed operational
root, and check the full CRE fleet, enabled states and pins through the
[reviewed updater procedure](development-and-runtime-checkouts.md).
A registration readback or a task's Ready state does not establish a successful
pipeline run. `DailyAt` accepts one
to four distinct local `HH:mm` values in a single comma-separated string.
Add `WeeklyOn = 'Saturday'` and use, for example, `DailyAt = '03:00'` for a
weekly task. A task can select one `Source`, or a finite comma-separated
`Sources` list with `Tier = 'series'`, `Pipeline = $true` and
`SourceWorkers = 2`. `Sources` conflicts with `Source`; each required
current-inventory admission must name an exact selected, supported key in
`AdmitCurrentInventorySources`. The singular admission option remains available
for its selected source. `Source = 'all'` never grants admissions. A schedule
does not expand source eligibility or remove baseline and quality requirements.

The installer can preview a separate `DAUM Verified Subset` series task with
`Source = 'daum-commercial'` and `AdmitDaumVerifiedSubset = $true`. The name,
singleton source and admission are bound together; other admissions and
pipeline mode are refused. The reviewed updater discovers that exact optional
task and checks its source, admission and pin when updating the existing fleet.
The optional `DaumSubsetPolicy = 'tenure-and-empty-title-v2'` forwards that
reviewed policy; omission retains the launcher's existing default. The subset
remains partial and does not establish whole-source coverage.

A failed Colliers source attempt can process one rotating partial window of up
to 100 eligible cards. Its authenticated cursor advances only after a settled
commit and verified readback; later attempts resume from that cursor. Other
cards remain outside that window, so the outcome remains partial and does not
establish inventory coverage. Detail requests retain the existing serial pacing.

A separate optional task named `Colliers Partial Refresh` can select
`Tier = 'series'`, `Source = 'colliers'` and `Pipeline = $true` with the
installer's explicit work budget and deployed SHA. The reviewed fleet updater
discovers this exact singleton task and includes it in hold, pin and restore.
Choose its existing daily triggers around the rest of the CRE fleet. It shares
the same writer lock: a conflicting task is refused, not queued, and a missed
or refused start does not count as progress. Each successful partial attempt
uses a newly observed source; rotating positions across changed source results
do not prove exhaustive coverage. Creating or enabling a task remains a
separate operator action; preview does not register it.

The installer accepts explicit series-only `Concurrency = 1..6` and forwards
it through the fixed action. If omitted, action bytes are unchanged and inherit
concurrency **1**. An explicit positive `AttemptsPerSource` is forwarded for a
series; when omitted, the launcher retains its existing default of **3 whole-source
attempts**, within the explicit work deadline. Provider
per-request retries and pacing remain separate. Qualify the actual scheduled
action, not a manual command with different attempt limits.

After the supervised source pilot, record the exact scheduling decision and
planned/disabled registry scope on
[AGENTIC-3752](https://linear.app/agenticassets/issue/AGENTIC-3752).
Then register a disabled task and read back its complete definition:

```powershell
& $installer @taskOptions -Register
```

Run the exact disabled task's action as a supervised pilot at a settled owner
boundary. After its full validation, generation readbacks, settlement and
notification delivery qualify, record bounded enablement for a natural clock.
Enable before observing that clock; a disabled task cannot prove a trigger.
The natural run must qualify separately before unattended acceptance is claimed.
Include the new task in the
[whole-CRE handoff inventory](development-and-runtime-checkouts.md#moving-a-reviewed-build-to-a-runtime)
before enabling it. Standing maintenance approval does not replace these
recorded scope and acceptance checks.

The installer also supports `-Register -Enable`, enabling only that newly
created task after disabled-definition readback; that flag combination alone
does not qualify a pilot or natural clock. Registration is create-only:
any existing task collision refuses rather than replacing a definition. To
change cadence, disable the exact old task, settle any active Linux work,
inspect and unregister that exact task, then preview and register its
replacement. For an approved code-only handoff, update the existing task's
expected SHA while preserving its settings as described in the
[development and runtime checkout guide](development-and-runtime-checkouts.md).
Never auto-fetch/pull code from a scheduled action.

Inspect the actual definition, status and last result from Task Scheduler or
PowerShell:

```powershell
Get-ScheduledTask -TaskPath '\Agentic Assets\CRE\' -TaskName 'Interra Refresh'
Export-ScheduledTask -TaskPath '\Agentic Assets\CRE\' -TaskName 'Interra Refresh'
Get-ScheduledTaskInfo -TaskPath '\Agentic Assets\CRE\' -TaskName 'Interra Refresh'
Disable-ScheduledTask -TaskPath '\Agentic Assets\CRE\' -TaskName 'Interra Refresh'
```

For read-only COM inspection, traverse the task folder with the maintained
installer's component-by-component `GetFolder` pattern; normalize a folder path
without a trailing `\` before passing it to COM. A proposed XML definition can
be parsed in memory with `Schedule.Service.NewTask(0).XmlText` before any
registration call. This checks the COM definition parser only; it is not task
registration, runtime, or acceptance proof. Keep any held task disabled until
the reviewed update procedure authorizes its exact replacement.

When comparing a saved definition before and after a handoff, use the same
PowerShell version and this exact `-TaskPath`/`-TaskName` export form. Exporting
with `-InputObject` reserializes the CIM task and can change XML length,
identity representation, defaults and context even when the maintained task
definition is unchanged. Do not normalize those differences or re-register a
task solely to make the exported formats match.

Disabling prevents future launches. For active work, correlate the task run
with `out/windows-launcher/` audit and stream paths, then use the exact
`Stop-CreGuardedTier.ps1` run ID or `Stop-CreCheckpointSeries.ps1` series
directory and invocation ID described above. Task Scheduler **End**, a killed
PowerShell process or a terminated `wsl.exe` does not establish Linux process
settlement or database rollback. Optional failure notifications retain the
separate private-webhook contract above; Task Scheduler history alone is not
an external alert.

Run `Test-CreScheduledTask.ps1` in a fresh PowerShell 7 `-NoProfile` process for
offline definition, quoting and mutation-boundary tests. Its explicit
`-NativeFixture` switch additionally creates and removes one GUID-named local
synthetic task, proving native disabled readback, actual exit propagation and
`IgnoreNew`; it never runs CRE, WSL or a provider. This fixture is not a
production pipeline, login, reboot or notification acceptance test.

### Unattended operating goal

The target is a deterministic Windows Task Scheduler clock trigger through the
existing PowerShell launcher to the shared WSL2 ext4 checkpoint-series runner.
A scheduled attempt should finish collection, validation and source/aggregate
gates, additive writes, full post-write audit, exact-generation database
readback, local settlement and concise start/finish/error notification without
requiring an active Codex, ChatGPT or coding session. This means unattended
while the scheduled Windows user is logged in; the registered task uses that
user's interactive token. It does not establish sign-out, headless boot or
logged-out execution.

This is the operating goal, not a claim that every source is accepted or every
recovery path is qualified. Use [AGENTIC-3752](https://linear.app/agenticassets/issue/AGENTIC-3752)
for the goal and host operation, [AGENTIC-4265](https://linear.app/agenticassets/issue/AGENTIC-4265)
for task installation and clock evidence, and [AGENTIC-2902](https://linear.app/agenticassets/issue/AGENTIC-2902)
for full-registry source acceptance. A clock run qualifies only the exact task
definition, pin and settings it exercised. A later code pin, task edit, reboot,
login recovery, closed application, missed-start catch-up or delayed Docker
startup needs its own observed evidence. StartWhenAvailable requests catch-up;
it does not prove that Docker or the local API is ready. The series launcher
can request startup of a stopped Desktop. It fails before dispatch if the API
stays unavailable.

Each result must be bound to the exact scheduled attempt and source receipts.
Only report verified current inventory or sale/lease breakdowns when those
counts match the successful generation readback; do not call them new database
rows. Keep provider bodies, credentials, raw IDs and detailed audit data in the
existing private run artifacts. Slack should show status and affected
brokerages, with sale/lease or current-inventory totals only when bound to the
exact successful generation readback. Partial/error alerts must keep failures
and partial status visible rather than implying a whole-series success. A
missing webhook or failed send must remain visible without hiding the
collector's original result. The existing sender's HTTP acceptance is not
channel readback; verify actual delivery through the authorized channel when
qualifying a configuration. See the [notification setup and summary contract](../../../scripts/firecrawl-ops/cre_collector/slack-setup.md).

Handle expected provider throttling through the adapter's existing bounded
retry and failure rules. An unexpected schema or identity change should hold
the affected source, preserve its previous good state and produce a useful
error notification; do not promise zero external failures or add blind retries.
Continue after source-local failures only on a supported runner path. Ownership,
target, integrity, global validation and resource failures stop dispatch. An
uncertain write remains fenced until the exact attempt is reconciled; never
replay it just because a scheduler result is missing.

Before treating the schedule as unattended-ready, qualify a real clock trigger
with the assistant applications closed, a missed-start catch-up, IgnoreNew
overlap behavior, finite work timeout and cleanup, Docker/API unavailable and
recovery, and logged-on startup after reboot. Exercise source 429, schema
failure, missing/unsafe webhook, sender failure and uncertain-write refusal at
their existing test boundaries. Require native Task Scheduler event/PID
correlation, the exact native audit and WSL series/control settlement, full
validation/readback, and actual Slack channel readback for a successful delivery.
The offline task fixtures do not prove these host behaviors. On login or reboot,
check Docker/API readiness, the canonical owner/lock and pending-write fences
before dispatch or recovery; do not infer settlement from Task Scheduler's End
action or a killed client process.

A future agent may triage saved failures into a deduplicated Linear issue or a
reviewable PR for a human. It is optional follow-up, never normal runtime
control, production repair, replay approval or schedule mutation. Do not add a
resident agent, queue or background service. Do not schedule the legacy
monitor/enrich/weekly shell commands as a shortcut. Full51-source acceptance
remains AGENTIC-2902; an installed task does not resolve missing baselines,
historical quality findings or a source's legitimate low inventory count.
This Windows installer makes no Mac scheduler or configuration change.

## Opt-in pipeline source selection

The portable `--pipeline` mode uses one refresh owner on macOS and Linux/WSL;
serial behavior remains the default. Windows series launchers and task previews
forward `-Pipeline -SourceWorkers 2 -Sources interra-realty,faris-lee` and explicit
`-AdmitCurrentInventorySources interra-realty,faris-lee`. `-Sources` accepts finite
comma-separated exact keys only and conflicts with singleton `-Source`.
The guarded launcher accepts `-Concurrency` to forward the shared series
`--concurrency` setting (1–6); its Windows default stays 1. It controls per-source
acquisition capacity where the source adapter uses that shared setting. An explicit value
is valid only with `-Tier series`; monitor/enrich refuse it before effects.
Its `-AttemptsPerSource` forwards the shared series `--attempts-per-source`
budget and defaults to 3. Use `-AttemptsPerSource 1` for one complete fresh
source attempt when separately authorized; native positive integers (1–2147483647)
are accepted. Explicit use requires `-Tier series` and rejects `-CheckOnly` before
admission. It changes no per-item retry, pacing, resource guard or write policy.

`-SourceWorkers` controls the number of collecting brokerages, independently.
Provider-specific caps and pacing still apply. Changing either knob does not
admit a source, change resource guards or prove a performance gain; use a matched
fidelity-preserving calibration before selecting a higher operational value.
Existing scheduled task definitions and Mac/shared defaults are unchanged.

`-SourceWorkers` supports 1–4 and defaults to 2 only with `-Pipeline`; changing that
one value controls acquisition capacity without changing database concurrency.
Keep the existing reviewed SHA, finite work budget, database-write acknowledgement,
readiness and private credential gates. Installer preview still creates no task;
registration/activation and cadence changes remain separate operator actions.

The full [pipeline contract](../../../scripts/firecrawl-ops/cre_collector/START_HERE.md#opt-in-stage-overlap)
owns provider lanes, byte/disk backpressure, single-source units, per-source audit
semantics, exact evidence paths and hard-stop reconciliation. Terminal Slack
summaries list qualified brokerages and counts, with honest partial outcomes.

## Linux VPS (systemd)

A cloud Ubuntu 24.04 host can run the same checkpoint series through
`scripts/firecrawl-ops/cre_collector/linux/`. The kit is reviewable code with
offline tests; nothing is deployed, enabled or scheduled by it. **Activation
needs Cayman's recorded approval of the host, the service owner, the
credentials, the observation window and the rollback.**

**Sole writer.** The collector lock is local to one machine. The cloud host and
the Windows desktop must never both be active writers. Before any production
run or `--enable`, verify Windows scheduled tasks are disabled, drain Windows
and WSL workers including manual starts, and confirm no writer locks remain
held or unsettled. Reconcile the last generation and possible writes against
receipts, database jobs and listing readback. Keep new starts off if any
outcome is uncertain. Record proof and the sole writer on the live refresh
issue before enabling a timer. `Persistent=true` can trigger immediate catch-up.
Reverse those steps before Windows resumes.

`linux/cre_series_launcher.py` keeps the Windows series contract: one 90-second
startup budget for anonymous HTTP 200 readiness at `http://127.0.0.1:3002/` and
a start-time memory floor, no Docker start or restart, a required reviewed
`--expected-sha` verified by the runner, an explicit owner-only `--env-file`
that the launcher never reads, `--work-deadline-seconds` 30 to 86400, an
overlap refusal (exit 73) equivalent to `IgnoreNew`, the same per-source
environment and guard pins, and the runner's exit code returned unchanged.
Eight sources that block cloud IP ranges (`cbre`, `colliers`, `colliers-main`,
`daum-commercial`, `jll`, `jll-investor`, `kidder-mathews`, `newmark`) are
excluded by default. Never route around a bot check. The separate publisher
hold on `marcus-millichap` also excludes it from the pilot and cannot be
lifted by an IP exception.

`linux/install_systemd.py` renders a oneshot service and timer (plus a data-age
pair), previewing by default. `--install` copies them create-only and reloads
systemd; only `--install --enable` enables and starts the timers. The service
has no `Restart=` loop and `TimeoutStartSec` is the work deadline plus a settle
margin. `Persistent=true` gives one catch-up start after downtime; a trigger
during an active run is skipped, not queued.

`linux/cre_data_age_check.py` reports the newest successful series result per
source from existing manifests, by hand or from its timer; pair it with
`cre_status.sh --scheduler external` for the database view. Bootstrap (Docker
Engine and compose plugin, Node 24, a non-root service user outside the docker
group, `~/.config/cre/equire.env` at mode 0600, ufw with port 3002 bound to
loopback through `docker-compose.loopback.yaml`), usage and rollback:
[linux/README.md](../../../scripts/firecrawl-ops/cre_collector/linux/README.md).
