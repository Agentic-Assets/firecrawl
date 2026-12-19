# CRE lock authority and recovery

`out/daily/.cre.lock` remains the compatibility directory for the legacy lease,
PID, and benchmark markers. Its sibling `.cre.lock.authority` is now a
**persistent** regular file, not an artifact to delete during normal release or
stale-directory reclaim.

Each `SharedLock` opens the sidecar with `O_CREAT|O_NOFOLLOW`, takes an
exclusive nonblocking `fcntl.flock`, and retains that file descriptor until the
lock instance exits. The sidecar's versioned owner, token, generation, and
recovery-required state are read and written only through that held descriptor;
each state write is file-fsynced. Every directory mutation, interlock action,
partial recovery, rollback, recovery clear, and release also verifies that the
canonical authority pathname still names the held regular-file inode. A path or
inode mismatch is a fail-closed stop and never modifies the replacement.

The advisory flock is released automatically if the owner process exits or
crashes. A successor may then take the same persistent authority and reclaim a
dead, unmarked ordinary directory lock. It must not reclaim a
recovery-required authority state, a corrupt authority state, an active or
quarantined directory, or a live/starting directory owner. Recovery-required
content is durable and intentionally blocks automatic acquisition even after
the original process dies; an operator must inspect and recover it.

Legacy directory-only locks remain compatible. A stale, non-recovery legacy
directory can be reclaimed after the existing dead-owner checks and is then
migrated into the persistent sidecar format while the caller holds its flock.
The prior three-field sidecar format is read only for that controlled migration.
Malformed, empty, or replacement sidecars are not rewritten automatically.

When a caller first encounters a legacy directory, it fsyncs a versioned
`v1 neutral` sidecar before returning any live-owner or starting-owner stop.
That neutral state is reusable and never changes the legacy directory. For a
verified stale directory, the flock holder completes the durable reclaim
handoff first, then writes the successor generation to the held sidecar. A
crash or injected failure before that generation fsync therefore leaves either
the prior generation and a resumable reclaim state, or a fail-closed sidecar,
never a new generation that claims an old directory. Sidecar creation and
generation writes are fault-tested; a failed fsync is not represented as a
durability success.

Stale reclamation itself is a versioned, fsynced `v1 reclaiming` sidecar state,
not a best-effort recursive deletion. The record binds the old authority and
the stale directory's device/inode before the canonical directory is renamed
to `.cre.lock.reclaim` and the parent is fsynced. A new flock holder resumes
only that recorded inode: canonical source before rename, exact tombstone after
rename, a partially deleted exact tombstone, or neither after deletion. It
then fsyncs, restores the prior authority state, and only afterwards commits a
successor generation. A foreign, replaced, malformed, live, interlocked, or
recovery-required path fails closed untouched. The older empty `.reclaim`
sentinel is recognized only for a dead, authority-matching partial legacy
directory with no entries except safe matching `pid` and `lease` files. Its
transition has two durable prefixes: the reclaim record first marks the
original sentinel pending, then after its parent-fsynced rename to a
token-derived forensic name records that moved phase before the canonical
handoff. A successor accepts only the matching pending sentinel or matching
forensic guard for that exact stale source, so a crash in the guard-move window
resumes safely and a foreign guard is never deleted.

If initialization of a newly created sidecar fails after exclusive creation,
the same process retains the descriptor, inode, token, and generation. It can
finish the exact sidecar and obtain the directory lock for mandatory rollback.
Other processes are excluded by the flock. If that process dies before a
durable authority write, the resulting empty or corrupt sidecar is a manual
recovery stop rather than a reason to unlink it.

`fcntl.flock` is supported on the macOS and Linux local filesystems used by the
collector. It coordinates cooperating processes that use this protocol. It is
not a distributed lock and does not defend against a malicious same-UID actor
with direct filesystem access who can replace paths outside the protocol. In
that case, or after any authority mismatch, stop the collector and perform
manual recovery. Never delete the sidecar as an automated repair step.

## Contention classification

`LockFlockBusyError` is a `LockHeldError` raised only when the recovery
synchronizer or authority nonblocking advisory flock reports contention. Its
`lock_object` identifies which flock refused. This does not identify the
holder or even prove that it is another process. It cannot identify a writer:
an operator recovery can hold the same synchronizer. It does not establish
that the authority or any previous write is settled, and it grants no retry or
recovery permission. A recovery-required, malformed, unsafe or changed
authority remains a separate `LockHeldError`.

## Ordinary checkpoint crash fence

The ordinary `cre_checkpoint_refresh.py execute` owner arms the existing
recovery-required authority before publishing its directory lease or dispatching
any child. Its lease also carries the existing operator-recovery prefix. A
containing-directory fsync acknowledges the new authority/lock pathnames before
admission. A refused acquisition does not publish a manifest or report, including
when the caller requested `--resume`; the original run evidence stays intact. A
SIGKILL, `os._exit`, or host termination can release the advisory flock while
detached children continue running; the durable recovery state still rejects
a successor. A dead coordinator PID alone never authorizes reclaiming that run.

The exact held owner clears the fence only after local command/cohort groups
have settled, both watchdog threads have stopped, and its terminal manifest and
`report.md` have been persisted. This includes a known, settled failure,
operator interruption, or CPU stop; automatic CPU recovery still has its
separate manifest and generation checks. Optional performance reporting remains
best effort. A completed leader whose process group is still visible after a
one-second passive window (`COMPLETED_GROUP_EXIT_SECONDS`) is uncertain and
retains the fence; the window lets short-lived descendants such as tsx's
esbuild service exit on their own. The post-reap check only observes group
disappearance: it never signals a numeric PGID after the leader has been reaped.

Concurrent cohort workers own a second boundary: their commands start separate
sessions. The outer worker group's disappearance alone cannot prove those
nested groups settled. Internal worker success remains exit 0; a known-settled
collection failure exits 80 and a known-settled operator interruption exits 81.
Both normal finalization and interrupted outer-worker cleanup reject every
other exit as cleanup-unknown. Known failure retries remain available; an
unhandled worker error or signal death requires operator investigation even
when the outer group is gone. Original collector exit codes remain in command
logs; the attempt's `rc` records the worker completion code.
This is a trusted internal-worker contract, not an attestation against hostile
worker code deliberately forging a completion exit.

Publication, terminal evidence, shutdown, or recovery-clear failures retain a
fail-closed authority/lease state. Complete storage failure cannot guarantee
durability. Existing exact-owner partial-acquire recovery and clear operations
remain descriptor, inode, token, and generation bound. They do not authorize a
different process to clear an abruptly terminated owner's fence.

After abrupt owner death, retain the original manifests, logs, authority and
lease for operator investigation. Establish local descendant settlement and
any outstanding remote or database outcome before a separately reviewed
operator recovery. The historic `recover-quarantine` command below deliberately
rejects this recovery-required state; it is not a crash-fence reset command.
There is no automatic dead-PID waiver or shell-removal recovery procedure.

## Interrupted process settlement

The foreground checkpoint owner records each new-session process group at
spawn. During interrupted cleanup it reserves the unreaped leader's PID through
the last group signal. A reaped leader with a still-present group has ambiguous
ownership and is never signalled. Repeated SIGINT/SIGTERM signals are deferred
through bounded cleanup and required logging; the original interruption and
resource classification remain available afterwards.

Command, cohort, and series cleanup share their groups' grace deadline, followed
by at most five seconds of bounded reaping and disappearance checks. Their
respective grace periods remain 15, 30, and 45 seconds. On Darwin an exited,
unreaped leader can keep its group observable for the full grace period. A
permission-denied signal never proves settlement: fresh group disappearance
and leader reaping are both required. Signal warnings are saved with settlement
details. These bounds assume native calls return.

Unknown settlement fences the authority as recovery-required before replacing
its lease. The lease fence is attempted independently if authority writing fails;
required recovery evidence failures are reported as cleanup-unknown. Complete
local storage failure prevents a durability guarantee. A later interrupt during
terminal logging or watchdog quiescence cannot erase recorded uncertainty.
The affected checkpoint or series cannot resume automatically. Inspect the recorded group IDs and live processes,
establish that all owned work has stopped, and use the governed operator
recovery procedure. Never delete the authority sidecar or remove an uncertain
lease to admit another run. Detached sessions, remote API/browser work, and
database rollback are outside local process-group settlement.

## Historic pytest quarantine residue

`cre_capacity_runtime.py recover-quarantine` is the only operator path for the
historic pre-persistent-authority pytest residue. Its CLI wrapper injects live
runtime observation into the dedicated `cre_quarantine_recovery.py` archive and
replay module, which owns the filesystem state machine and forensic receipt
contract. It is dry-run by default,
accepts no alternate lock path, and requires the exact canonical directory and
its legacy two-field authority sibling, coherent active/quarantine marker
hashes, a dead matching owner, a fresh 90-percent/30-second CPU observation,
exact baseline resources, and idle API, browser, RabbitMQ, NuQ, crawl, and
collector evidence. It rejects malformed, live, recovery-required, replaced,
or non-pytest residue.

With `--execute`, it first creates the private
`.cre-quarantine-recovery.json` guard with `O_EXCL|O_NOFOLLOW`, then retains
its verified file descriptor, owner, mode, link count, and inode for the whole
operation. Phase changes are append-only, checksum-linked journal records
written and fsynced through that descriptor; a torn final record resumes from
the longest valid prefix, while a complete malformed or substituted journal is
an operator stop. The guard pathname is never replaced or unlinked. Before
that claim, and throughout archive/replay, it holds the
stable private `.cre.lock.recovery-sync` flock. Every normal
`SharedLock.acquire` holds that same flock for its own lifetime before it can
inspect a guard or create an authority, so a recovery cannot archive the old
authority while a cooperating acquisition creates a new canonical lock. The
synchronizer is never moved or replaced by the protocol.

The launchd/manual tier entrypoint, `cre_tier_dispatch.py`, is also a normal
`SharedLock` owner. It forks `cre_run_tier.sh` only after taking both flocks and
passes the descriptor-bound authority to that child for the complete tier
lifetime. The child first creates a dedicated session/process group, then
execs the shell. SIGINT and SIGTERM are forwarded only while the unreaped
session leader proves that exact owned group. A bounded KILL escalation uses
the same proof before the leader is reaped. Afterwards the dispatcher keeps
both flocks until the group is absent but never signals a bare numeric PGID,
which could have been reused by an unrelated process group. The shell verifies
inherited proof before any collector work; it never creates, reclaims, or
removes the canonical lock namespace itself. That proof reasserts a
nonblocking exclusive flock on both inherited open file descriptions, so a
separately opened same-UID descriptor with copied metadata is rejected while
the real owner remains active.
Manual repair entrypoints are also ordinary `SharedLock` callers. They reject a
legacy file at the canonical lock path rather than unlinking or migrating it;
only the explicit governed quarantine recovery may handle that forensic
residue.

It then archives the directory and authority as an exact retained mode-0700
pair, fsyncing each namespace transition and advancing the guard through
`prepared`, `lock-renaming`, `lock-archived`, `authority-renaming`,
`pair-archived`, `receipt-written`, and terminal `completed`. Each phase accepts only its exact
top-level archive entries; the nested lock accepts only the bound active and
quarantine markers, and the final root adds only the bound receipt. Re-running
the same explicit command resumes only the recorded matching inode/hash pair;
a malformed, replaced, concurrent, or unexpected phase remains blocked. Only
after the immutable hashed receipt and the complete archive root are
revalidated does it append the immutable `completed` journal record. A normal
acquire may proceed only when that exact completed record still binds the
receipt, archive, and original pair and both canonical source names remain
absent. The guard remains as retained forensic evidence; a later exact residue
starts a new append-only operation record rather than overwriting prior proof.
It never unlinks or recursively deletes lock artifacts. Any interrupted or
uncertain recovery is a stop, not permission for shell removal.

The journal has a fixed 64-KiB cap. Every encoded record reserves its complete
byte length before the write; an over-cap append leaves the prior verified
prefix untouched and stops for operator review. Recovery deliberately does not
compact, overwrite, or delete prior forensic records to make space. A future
operator procedure must archive and attest the completed journal as evidence
before any separately reviewed retention change can reclaim capacity.

A guard phase records a completed durable archive prefix and the next intended
operation. It is not a perpetual assertion that a third party will keep a
canonical source pathname absent after the phase's check. Every phase that
would mutate another member, write the receipt, or clear the guard rechecks the
canonical sources it expects to be absent. A noncooperating same-UID writer can
therefore cause at most one intent-phase advance after a check; the next
destructive phase stops with the guard and all forensic evidence retained. The
protocol cannot atomically couple absence of an unrelated pathname with a
separate guard write on both supported platforms. That direct-filesystem writer
is outside the cooperative-process boundary above and requires manual recovery.


## Explicit recovery of a known-settled dead owner

[AGENTIC-4607](https://linear.app/agenticassets/issue/AGENTIC-4607) adds
`cre_recover_settled_owner.py` for an operator-reviewed, exact dead armed owner.
It does not make a dead PID sufficient for reclaim, infer database rollback,
resume a failed command, or weaken ordinary `SharedLock` admission. Default
inspection reads the canonical lock only and creates no synchronizer or archive:

```bash
umask 077
python3 cre_recover_settled_owner.py > /private/new/expected-state.json
```

The inspection object is the private expected-state input, preserving its
fingerprint. Input files must be owned mode600 regular singleton files under
private directories. Before explicit recovery, the
operator must establish the exact database outcome, remote-work settlement and
fresh complete owned-descendant settlement. Bind three private immutable files
in an evidence JSON object with keys `known_outcome`, `remote_settlement` and
`descendant_settlement`; each value is exactly `{ "path": "/private/file",
"sha256": "<64-lowercase-hex>" }`. The operator reviews actual content and
freshness; the maintenance tool verifies those file bindings, not a
source-specific success claim or a caller Boolean. This is maintenance evidence,
not a new approval contract for already approved database work.
The operator identifier records who performed the review: use `codex` or `claude` for
an authorized Codex or Claude agent, rather than attributing the action to a person.

```bash
python3 cre_recover_settled_owner.py --execute \
  --expected-state /private/expected-state.json --evidence /private/evidence.json \
  --operator cayman --reference AGENTIC-4607 \
  --confirm 'RECOVER CRE OWNER <exact-state-fingerprint>'
```

Execute holds the existing recovery synchronizer and authority flocks, rechecks
raw authority/PID/lease hashes and inodes, owner death and absence of interlocks.
It saves original authority bytes, evidence copies and a prepared receipt in a
new private `.cre-owner-recovery-forensics/<fingerprint>/` directory. It archives
the exact canonical pid/lease directory with atomic no-replace rename, fsyncs
the destination and original parent, then publishes `v1 neutral` through the
**same persistent authority inode**. Neither persistent sidecar is removed or
replaced. No task, provider, database or original operation is invoked.

Unknown archive prefixes are not automatically resumed. Before neutral
publication, faults leave an armed or malformed state blocked. Once in-place
neutral publication begins, a short write or fsync/receipt failure is
**ambiguous**: valid neutral bytes may already permit admission, but only after
the forensic archive was made durable. Do not claim every failure preserves a
fence, retry blindly, remove lock files or fabricate a `SharedLock` owner.
Preserve exact evidence and inspect filesystem truth before a separately
reviewed recovery decision. A successful recovery receipt is not a source
refresh, natural-clock or database-quality certificate.

For a SalesTracker partial window interrupted during ingest by the controlled
series deadline, retain the earlier committed cursor and the original manifests.
The next controlled pipeline can qualify an operator-archived exact rollback
when the three bound JSON evidence files also identify the exact generation,
ingest UUID, owner fingerprint and post-settlement observation time. The
`cre-colliers-exact-outcome/v1` evidence binds the database target and original
parent, child, artifact and claims hashes to the zero-job and exact preimage
result. The `cre-colliers-remote-settlement/v1` evidence binds that result to
zero surviving, matching, obscured or prepared database work and no separate
provider work at interruption. The `cre-owned-descendant-settlement/v1`
evidence binds the original terminal control receipts to confirmed local
settlement and absent process groups. Recovery rechecks the archive and
reads back the original staged preimage on the same database target before
allowing a fresh window. The original write and cursor are preserved.

For bootstrap when the reviewed new tool is merged but an older runtime is
fenced, the operator may stage that exact merged tool as a private file and bind
its imports using `PYTHONPATH=<reviewed-ext4-runtime>/scripts/firecrawl-ops/cre_collector`.
Review the existing helper byte hashes and canonical path before inspection or
execution. The tool deliberately has no arbitrary lock-path/import-resolver
option; running it from a development or QA checkout normally targets that
checkout's own canonical lock, not production. Never edit the fenced runtime or
repin schedules just to load this maintenance entrypoint.
