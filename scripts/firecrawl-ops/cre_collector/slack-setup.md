Governed by [AGENTIC-3752](https://linear.app/agenticassets/issue/AGENTIC-3752), [AGENTIC-4270](https://linear.app/agenticassets/issue/AGENTIC-4270) and [AGENTIC-4279](https://linear.app/agenticassets/issue/AGENTIC-4279).

# CRE pipeline Slack setup

The destination is **Agentic Assets / `#cre-pipeline`** (workspace
`T0AFPVB3HU2`, channel `C0C9K5SCWRY`), using the **Agentic Assets Alerts**
Slack app. The intended Windows task behavior is one start and one terminal
success/failure message per scheduled invocation, with no per-listing chatter
or continuous ChatGPT monitor. Channel existence and a working webhook do not
by themselves prove that a scheduled task is configured or enabled.

In Slack and chat run reports, give each brokerage its own bullet or table
row with its count, coverage or failure. Never group several brokerages on
one line. Keep unknown counts distinct from a verified zero.

## Linux cloud results

The Linux notifier in `linux/cre_failure_notify.py` supports a separate
startup post and one results thread per cloud series. The scheduler must
invoke it separately from the collector. Merging the notifier does not
enable any service or grant authority to write to the database.

Use the **Agentic Assets Alerts** bot with `chat:write` and membership in
`#cre-pipeline`. Put only `SLACK_BOT_TOKEN=<bot user OAuth token>` in
`/srv/cre/.config/cre/notify-bot.env`, mode `0600`, owned by root or the
service account. Pass the file to the notifier service via `EnvironmentFile`.
Never load it into the collector, Docker, shell history or repository.
The sender checks the workspace, pins the channel and uses the parent
timestamp returned by [chat.postMessage](https://docs.slack.dev/reference/methods/chat.postMessage/)
for each reply. Never use a personal Slack token.

### Live progress on Linux

The Linux launcher's bot start service uses `--starting --follow`. It posts
once, keeps the acknowledged Slack timestamp in memory and edits that message
with [chat.update](https://docs.slack.dev/reference/methods/chat.update/).
The bot uses the same `chat:write` scope. There is no progress timer to install.

```text
☁️ CRE listings | Running 🔄
██████████████░░░░░░░░░░   58%
28 of 48 selected feeds finished
24 complete  ·  3 partial  ·  1 failed
Last verified  ·  SVN (partial)
Collecting  ·  Cushman & Wakefield
Checking  ·  Lee & Associates
30 min elapsed  ·  Checked 15:51 UTC
```

The percentage rounds down and reaches 100% only when every selected feed
has an outcome. Partial and failed outcomes advance the bar. It measures
feed outcomes, not listing totals or time remaining.
The observer checks local run records once a minute and combines changes
into one edit. It refreshes the check time after 15 quiet minutes. The time
shows when the observer checked, not when the last listing was saved.
The last verified feed is the latest successful readback, including labeled
partial results. A failure advances the counts without replacing that name.
Missing or tied completion times hide the name. Up to two feeds appear on
separate lines with their current stages, plus a count of any others.
Missing evidence is reported as unavailable. On exit, look for the separate
chart or warning and the verified breakdown in its thread.

Use the matching Linux launcher and rendered start service in
[PR #579](https://github.com/Agentic-Assets/firecrawl/pull/579). The start
service runs alongside collection, pins the producer with a Linux process
descriptor and uses the invocation ID, private receipt and lock to check
ownership. No database, listing artifacts or external feed requests are needed.
If the run ends before binding, only the result is expected. If the observer
fails, check its journal and the independent result. A stale edit is never
a reason to replay a write. For an immediate manual restart, let the prior
observer exit first if you need a new progress post.

To roll back, omit `--follow` from the start service for future runs.
Plain `--starting` and webhook-only delivery retain one start post.
Verify an authorized run by checking that the start timestamp stays the same
through edits and that the final result has its own thread. Preview offline
from the collector directory with synthetic counts.

```sh
PYTHONPATH=linux:.. python3 -c 'from cre_run_progress import card; from cre_progress_evidence import Progress; print(card(Progress(48,24,3,1,("svn",True),(("cushman-wakefield","Collecting"),("lee-associates","Checking"))), 1800)["text"])'
```

### Delivery fallbacks

For legacy single-message delivery, use a different file containing only
`SLACK_WEBHOOK_URL=<incoming webhook for the intended channel>`. The bot
takes priority when configured. A bot error never triggers a webhook repost.
Check the target channel and replies for partial delivery before retrying.
Keep the Windows and Mac URL-only setup below separate.

For the Linux chart, give the notifier's bot `files:write` and retain
`chat:write`. Install `rsvg-convert` and DejaVu Sans on the notifier host
(`librsvg2-bin` and `fonts-dejavu-core` on Ubuntu). Put only trusted
directories on the notifier's `PATH`. The collector does not need these
dependencies. The regular channel post shows the chart below the result
summary and any warning. Replies carry the complete feed names, per-feed
counts and coverage, and run diagnostics. Every chart uses two balanced rows
with a common scale and one legend. An odd roster puts its extra feed in the
first row. A single-feed roster leaves the second row empty.

The bot [uploads privately](https://docs.slack.dev/reference/methods/files.completeUploadExternal/)
and adds the Slack file ID to the regular message. Keep Slack credentials in
the notifier's private `EnvironmentFile`. A renderer or private upload
failure leaves text delivery available. If Slack explicitly rejects the chart
parent with `invalid_blocks`, the notifier reuses the private file after waits
of two and then four seconds when the delivery budget permits. Continued
rejection leaves one text-only parent attempt. An unconfirmed parent or reply
requires channel reconciliation before any manual retry. To roll back chart
delivery, remove the renderer from the notifier's `PATH` or restore the
previous reviewed notifier revision. Neither step requires a collector run.

For a local image preview, run this from the collector directory. Use
synthetic counts in shared previews.

```bash
PYTHONPATH=.:.. python3 - <<'PYTHON'
from pathlib import Path
from linux.cre_run_chart import build_chart_rows, render_png

rows = build_chart_rows(
    ["cbre", "cbre-dealflow", "jll", "jll-investor"],
    {"cbre": (18, 21, 2, 1), "jll-investor": (0, 0, 0, 0)},
    partial={"cbre"}, pending={"cbre-dealflow"}, held={"jll"},
)
Path("/tmp/cre-chart-preview.png").write_bytes(
    render_png(rows, caption="Synthetic preview")
)
PYTHON
```

For a managed one-time result, supply the current registry's keys and a mapping
from feed key to the four disjoint verified counts in the same order as
above. Use `linux.cre_run_result.verified_chart_counts(result)` from the
normal notifier import path when the exact receipt verifier supplied the
result. Keys in `pending`, `failed`, `unverified`, and `held` have no counts.
Pass the resulting PNG bytes to `linux.cre_slack_bot.send_thread(token, cards, chart_png=png)`.
Put the accessible summary and major warnings in the first card. Keep the
original audit and delivery pins for a supervised invocation.

The summary counts verified brokerage listings. A property represented
by multiple firms may occur more than once. Sale only, lease only, both
and unknown are disjoint. Type information that cannot be verified stays
unknown. Partial feeds retain qualified counts. Missing readback is never
reported as zero. Put actionable issues first in the thread, then one
bullet per remaining brokerage and optional sampled metrics. Attach
short notes only from verified fields. Memory covers the sampled collector
processes, not the whole Docker stack.

Preview without a Slack connection from the collector directory.

```bash
python3 linux/cre_failure_notify.py --unit cre-series-daily.service --starting --dry-run
python3 linux/cre_failure_notify.py --unit cre-series-daily.service --audit "$AUDIT_NAME" --thread-preview
```

Use the exact private launcher audit filename within five minutes of
settlement. A manual review does not confirm a production update. Missing
or mismatched receipts produce an unverified alert. Never run a database
refresh solely to test a notification.

## Private credential file

Save **only the Incoming Webhook URL** on the first line of this file:

| Host and consumer | File |
| --- | --- |
| Windows native scheduled launcher | `%USERPROFILE%\.config\cre\cre-pipeline.webhook` |
| Mac tier wrapper, if separately configured | `$HOME/.config/cre/cre-pipeline.webhook` |

Do not add a variable name, `KEY=`, quotes, a JSON wrapper, or additional
credentials. Save as UTF8 without a BOM, with at most one final newline.
On Windows the file must be owned by the scheduled user and grant access only
to that user, SYSTEM and Administrators. On Mac the existing wrapper requires
an owned readable file with mode `600` or `400`; use a private directory.
The [notification contract](../../../docs/firecrawl-ops/references/guarded-incremental-tiers.md#optional-windows-notifications)
documents the exact Windows checks, transport bounds and audit fields.

The webhook is a credential. Keep it outside every Git checkout and out of
task arguments, screenshots, logs and documentation. Store only its file path
in configuration. Docker's root `.env` is a separate consumer and does not
configure the Windows task. Database credentials stay in the existing private
`equire.env`; on this Windows PC that file is inside the Ubuntu user's home.
See the [credential layout](../../../docs/firecrawl-ops/references/guarded-incremental-tiers.md#credential-layout-across-windows-and-mac).

## Check configuration before scheduling

From the repository root on Windows, run the explicit no-network check:

```powershell
pwsh -NoProfile -File scripts/firecrawl-ops/cre_collector/windows/Test-CreNotificationConfig.ps1
```

This computer-specific check must fail for a missing, empty, invalid or unsafe
webhook file. It must not print the URL or send a message. Passing proves local
configuration only. Ordinary offline unit tests use private synthetic files
and do not require a real Slack credential.

For a reviewed Windows task configuration, provide the **path**, not the URL:

```powershell
$taskOptions.AlertWebhookFile = Join-Path $env:USERPROFILE '.config\cre\cre-pipeline.webhook'
$taskOptions.NotificationMode = 'StartFinish'
```

Use the existing [guarded task installation procedure](../../../docs/firecrawl-ops/references/guarded-incremental-tiers.md#windows-task-scheduler-installation-and-acceptance)
for the other required options and exact reviewed SHA. These two assignments
alone do not install, enable or run a task. The existing Mac wrapper accepts
`CRE_ALERT_WEBHOOK_FILE` and supports failure alerts; Windows `StartFinish`
behavior is not automatically added to Mac schedules. Preserve the sole-writer
handoff and leave the Mac disabled while Windows owns production.

## Verify delivery and interpret messages

Provision the destination through Slack's [Incoming Webhook setup](https://docs.slack.dev/messaging/sending-messages-using-incoming-webhooks/).
The connector used for interactive chat is separate from the credential an
unattended Windows task needs. For another computer, provision a private file
under that computer's own user account, update its non-secret file reference,
and repeat local configuration and authorized delivery checks.

A successful HTTP response is transport acceptance. Read the exact intended
channel and match the test's unique identifier before claiming delivery. The
local audit retains the Windows attempt ID and technical run references;
ordinary channel messages lead with the brokerage name and readable outcome.
Wrapper exit zero or an observed stdout reference alone never supplies a
verified listing count.

### Manual formatting preview

For quick message iteration, use
`windows/Send-CreNotificationPreview.ps1`. It defaults to preview-only and
formats the five named scenarios with the same brokerage and message formatter
used by the guarded launcher. Its completed sample replaces the production
database-readback sentence with a truthful sample-only note. Every preview
begins with `FORMAT TEST | SAMPLE DATA | NO PIPELINE OR DB READBACK`; counts are
illustrative. Preview mode does not read a webhook file and does not call WSL,
a provider, the database, or Slack.

From the repository root, preview the default mixed-count completion message:

```powershell
pwsh -NoProfile -File .\scripts\firecrawl-ops\cre_collector\windows\Send-CreNotificationPreview.ps1
```

Choose `-Scenario Started`, `-Scenario NeedsAttention`, or
`-Scenario Unverified` for other states. Adjust the safe `-Source` key and
`-Total`, `-ForSale`, `-ForLease`, and `-Both` values for a completion sample;
the tool refuses inconsistent counts. For typography-only iteration, provide a
UTF-8 `-TextFile` (up to 3,500 bytes); the sample prefix remains on every
message. Example:

```powershell
$samplePath = Join-Path $env:TEMP 'cre-notification-sample.txt'
[IO.File]::WriteAllText($samplePath, "*Test heading*`n• Test bullet", (New-Object Text.UTF8Encoding($false)))
pwsh -NoProfile -File .\scripts\firecrawl-ops\cre_collector\windows\Send-CreNotificationPreview.ps1 -TextFile $samplePath
```

Preview DAUM's distinct partial outcome with synthetic counts, without sending:

```powershell
pwsh -NoProfile -File .\scripts\firecrawl-ops\cre_collector\windows\Send-CreNotificationPreview.ps1 -Scenario VerifiedSubset -Source daum-commercial -Total 560 -ForSale 374 -ForLease 372 -Both 186 -HeldCount 2
```

This shows verified emitted properties separately from held properties and
keeps the whole brokerage incomplete, even with `-HeldCount 0`. For the actual
admission and preservation rules, see the
[DAUM subset contract](../../../docs/firecrawl-ops/references/daum-verified-subset.md).

Only an explicit `-Mode Send` invokes the existing private sender, once, using
the configured private webhook file (default
`%USERPROFILE%\.config\cre\cre-pipeline.webhook`). It sends the clearly marked
sample message, not a pipeline notification. The sender's 4,096-byte cap and
private-file checks still apply. A successful HTTP response is transport
acceptance only; verify the exact labeled message in the channel before
claiming delivery. This utility does not create a pipeline audit or imply that
a collection or database readback occurred. To deliberately send the default
labeled completion sample:

```powershell
pwsh -NoProfile -File .\scripts\firecrawl-ops\cre_collector\windows\Send-CreNotificationPreview.ps1 -Mode Send -Scenario Completed
```

### What the summary means

`StartFinish` still sends at most two channel messages per Windows attempt.
For a single-source attempt, the start message names the brokerage and says
preparation checks precede collection. A multi-source pipeline start uses a
generic heading.
A qualified single-source series can finish in this form (placeholders):

```text
✅ *Newmark | Completed*
• *Duration:* {duration}
• *Listings verified:* {verified_count} unique properties
• *For sale:* {sale_count} | *For lease:* {lease_count}
• *Both:* {both_count} (included in For sale and For lease)
• *Database readback:* passed; no quality regression.
```

**Listings verified** counts normalized unique listings in that run's committed
generation with exact database readback, not raw provider cards, attempted
requests or newly inserted rows. The notification performs no database query.
Its read-only Linux helper checks safe owned files, matching series/child
control identities, exact Windows admission timestamp, source and reviewed
SHA, successful ingest, final query/readback and no-regression outcomes, and
confirmed local process cleanup. Evidence must be stable and no more than five
minutes past terminal control publication. Missing or zero canonical counts currently fall back to an unavailable summary.

Optional **For sale** and **For lease** figures count unique canonical property
IDs by their normalized staged `transaction_type`. Current producers compute
these counts from canonical staged rows with the same `cre_ingest.to_row`,
duplicate-identity validation and `merge_rows` semantics, then stores them in
checkpoint artifact metadata bound to the source key, generation, source
artifact SHA-256 and byte size. The read-only notification helper checks those
bindings and count consistency against the staged-unique count and committed
generation-exact readback. For older artifacts without producer statistics,
the helper may make a bounded read and reconstruct the counts from the exact
hashed, generation-bound source artifact. An explicit sale-and-lease offering counts
in both categories even if it appeared in only one transaction pass. A property
present in both passes also counts in both; **Both** reports either kind of
overlap. These values describe the current artifact's staged offering
classification, not price availability or fresh property-detail counts. If
the optional artifact data is missing, unsafe, stale, oversized, or
inconsistent, the split is reported unavailable while the independently
verified total remains. Older schema-v1
summary readers without this optional field remain compatible. **New**,
**updated** and **unchanged** are omitted because the current upsert does not
measure those categories. The duration measures elapsed Windows attempt time,
including startup checks and summary qualification; it is not a source-stage
benchmark. The message makes no full-registry freshness or absolute
database-health claim.

An explicitly admitted DAUM subset instead says **Verified subset refreshed**,
shows inventory/emitted/held counts and verified sale/lease/both counts, and
states that whole-brokerage coverage is incomplete. Held records never
count as refreshed records. Zero emitted leases with holds means zero verified
subset leases and unknown whole-brokerage lease coverage. Pipeline summaries
count qualified subsets separately from complete brokerages; neither this
message nor an empty held set grants a full-source certificate.

When evidence is missing, stale or contradictory, a zero-returning Windows run
says that the listing refresh could not be verified and points to the local
audit. Failures say the run needs attention; audit publication failure is
identified explicitly. Existing forensic fields remain in
`out/windows-launcher/`, alongside bounded summary-reader output and the
`notificationSummary`/`notificationSummaryStatus` fields when applicable.
Notification or summary-reader failure never retries data work or changes its
exit code. The distinct read-only frontend has a twelve-second native deadline
and the Linux reader a ten-second budget. On expiry, only that separately
spawned read-only frontend can be terminated; the original pipeline frontend is
never terminated or treated as settled by this mechanism. Existing bounded
stream cleanup follows the deadline. Other tiers retain a readable
count-unavailable fallback.

The existing private sender's entire UTF8 JSON payload remains capped at 4096
bytes. There are no progress posts, per-listing logs, automatic alert retries or
extra persistent workers. Technical details stay local. An Incoming Webhook
does not return a message timestamp, so automatic threads need an additional
authorized read/API capability; files also need a separate upload capability.
This implementation adds neither credential nor OAuth scope. See Slack's
[webhook thread contract](https://docs.slack.dev/messaging/sending-messages-using-incoming-webhooks/#posting-your-message-as-a-reply-in-a-thread).

The first private-file delivery was verified on October 15, 2026: the sender
returned HTTP `200`, exited normally, and the exact unique test message was
read back in `#cre-pipeline` through the Slack connector. [Delivery receipt](https://agentic-assets.slack.com/archives/C0C9K5SCWRY/p1792082430340859).
This is a dated setup result, not evidence of current task enablement or a
completed scheduled pipeline run. Current operational acceptance lives on
[AGENTIC-3752](https://linear.app/agenticassets/issue/AGENTIC-3752).

If configuration fails, fix the private file and its permissions without
relaxing the checks. If delivery fails, inspect the redacted notification
audit and Slack app/channel authorization. Never rerun database work merely
to retry an alert. Forced process death, logout, reboot or a network outage
can prevent a terminal notification; Slack is concise visibility, not a
guaranteed outage-paging service.

## Pipeline terminal counts

Opt-in pipeline invocations emit one terminal summary listing only brokerages whose sealed database unit passed its audit and exact member readback. In a batch of several sources the batch's one full audit must also have passed. A settled failed pipeline, including a controlled deadline (124) or operator interruption (130), can retain independently verified brokerage totals and sale/lease breakdowns while its overall status remains **Needs attention**. Controlled startup publishes a plain series-directory locator alongside its JSON handshake; this only selects the bounded reader and supplies no success authority. Interrupted parent attempts bind the exact child/control; the verified child unit remains the count authority. Failed and pending brokerages are named with verified counts unavailable; collected counts are never substituted. Unknown commit outcomes, unfinished units or unconfirmed cleanup keep the summary unavailable. Partial results never claim all-source completion or sum brokerage counts into a global unique-property total. See [Start Here](START_HERE.md#opt-in-stage-overlap).

Policy-supported inventory-only index entries are verified separately by their exact generation-bound readback. Canonical property totals and sale/lease counts exclude those entries; index entries make no parent-detail refresh claim. Missing or failed index evidence keeps the summary unavailable.
