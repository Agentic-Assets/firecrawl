"""Mac-side check of the approved CRE cloud deployment. No Slack or VPS writes."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import cre_ingest as ingest
from cre_posix import fcntl
from linux.cre_series_launcher import monitored_source_keys
from reporting import independent_freshness as monitor

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import limits_and_budgets as limits

CONFIG = Path.home() / ".config/cre"
STATE = Path.home() / ".local/state/firecrawl/independent-freshness"
# Do not send the credential to the VPS. Only the local psql process receives it.
JOBS = f"""BEGIN READ ONLY;
SET LOCAL statement_timeout = '5s';
SET LOCAL lock_timeout = '1s';
SELECT json_build_object('checkedAt', now(), 'jobs', coalesce(json_agg(json_build_object(
  'slug', b.slug, 'id', j.id, 'key', j.artifact_run_key, 'status', j.status,
  'saved', j.listings_saved, 'completed', j.completed_at)), '[]'))
FROM credeals.cre_scrape_jobs j JOIN credeals.cre_brokerages b ON b.id=j.brokerage_id
WHERE j.started_at >= now() - interval '{limits.CRE_MONITOR_HISTORY_DAYS} days'
  AND j.listings_saved >= 0 AND j.status IN ('completed','partial')
  AND j.completed_at <= now();
ROLLBACK;
"""


def connection(url, target):
    # Bind the Mac's session pooler to the same Supabase tenant as the direct writer.
    ingest.database_target_fingerprint_from_url(url)
    env = ingest.psql_connection_env(url)
    host = env["PGHOST"]
    if host.endswith(".pooler.supabase.com"):
        tenant = env["PGUSER"].split(".")[-1]
        if not re.fullmatch("[a-z0-9]{20}", tenant):
            raise ValueError("invalid project")
        host = f"db.{tenant}.supabase.co"
    ingest.assert_expected_database_target(
        f"postgresql://{host}:{env['PGPORT']}/{env['PGDATABASE']}", target
    )
    keys = {"PGHOST", "PGPORT", "PGUSER", "PGPASSWORD", "PGDATABASE", "PATH"}
    return {k: env[k] for k in keys} | {
        "PGSSLMODE": "verify-full",
        "PGSSLROOTCERT": str(CONFIG / "supabase-ca.crt"),
        "PGAPPNAME": "cre-independent-freshness",
        "PGOPTIONS": "-c default_transaction_read_only=on",
    }


def database(target):
    url, _ = ingest.load_db_url(str(CONFIG / "equire.env"))
    result = subprocess.run(
        ["psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-f", "-"],
        input=JOBS,
        text=True,
        capture_output=True,
        check=True,
        env=connection(url, target),
        timeout=limits.CRE_MONITOR_DB_TIMEOUT_SECONDS,
    )
    return json.loads(result.stdout)


def host_receipts(target):
    if not re.fullmatch("[a-f0-9]{64}", target):
        raise ValueError("invalid target")
    result = subprocess.run(
        [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "cre-ovh",
            (
                "sudo -nHu cre sh -c 'cd /srv/cre/production-6915/scripts/firecrawl-ops/cre_collector && "
                f"exec python3 -B - {target} {limits.CRE_MONITOR_HISTORY_DAYS} "
                f"{limits.CRE_NOTIFICATION_PIPELINE_CHILD_MANIFEST_MAX_BYTES} "
                f"{limits.CRE_MONITOR_VALIDATION_BYTES}'"
            ),
        ],
        input=Path(__file__).with_name("cloud_receipts.py").read_text(),
        text=True,
        capture_output=True,
        check=True,
        timeout=limits.CRE_MONITOR_HOST_TIMEOUT_SECONDS,
    )
    return json.loads(result.stdout)


def bind_jobs(sources, jobs, *, full_series=None):
    """One qualified receipt plus one matching job, never sibling totals."""
    bound, attempts = {}, {}
    for source, info in sources.items():
        attempts[source] = {
            "lastAttemptAt": info.get("lastAttemptAt"),
            "inProgress": info.get("inProgress") is True,
            "awaitingAudit": info.get("awaitingAudit") is True,
        }
        slug = ingest.SOURCE_TO_BROKERAGE[source][0]
        latest = None
        for receipt in info["receipts"]:
            key, uid = receipt.get("artifactKey"), receipt.get("jobId")
            if not key and not uid:
                continue
            matches = [
                j
                for j in jobs
                if j["slug"] == slug
                and (not key or j["key"] == key)
                and (not uid or j["id"] == uid)
            ]
            if len(matches) != 1:
                continue
            job = matches[0]
            written = monitor.clock(job["completed"])
            if not written or job["saved"] != receipt["savedCount"] or job["saved"] < 0:
                continue
            if latest is None or written > latest:
                latest = written
                attempts[source].update(
                    savedCount=job["saved"], heldCount=receipt.get("heldCount"),
                    inventoryExcludedCount=receipt.get("inventoryExcludedCount"),
                )
            proof = bound.setdefault(source, {})
            identity = hashlib.sha256(job["id"].encode()).hexdigest()
            if (
                job["saved"]
                and full_series
                and receipt.get("seriesId") == full_series
                and (
                    "fullSeriesWriteAt" not in proof
                    or written > monitor.clock(proof["fullSeriesWriteAt"])
                )
            ):
                proof.update(
                    fullSeriesWriteAt=monitor.stamp(written),
                    fullSeriesEvidenceId=identity,
                )
            if job["saved"] and (
                "evidenceId" not in proof
                or written > monitor.clock(proof["lastVerifiedWriteAt"])
            ):
                proof.update(
                    lastVerifiedWriteAt=monitor.stamp(written), evidenceId=identity
                )
            whole = monitor.clock(receipt.get("completeAt"))
            if (
                job["status"] == "completed"
                and receipt.get("partial") is False
                and whole
                and whole <= written
                and not receipt.get("heldCount")
                and not receipt.get("inventoryExcludedCount")
                and (
                    "completeEvidenceId" not in proof
                    or whole > monitor.clock(proof["lastCompleteObservationAt"])
                )
            ):
                proof.update(
                    lastCompleteObservationAt=monitor.stamp(whole),
                    completeEvidenceId=identity,
                    completeJobAt=monitor.stamp(written),
                )
    return bound, attempts


def observe(target, host, db, prior_disk, now):
    sources = monitored_source_keys()
    today = now.replace(hour=3, minute=0, second=0, microsecond=0)
    due = (
        today
        if now >= today + timedelta(seconds=limits.CRE_MONITOR_START_GRACE_SECONDS)
        else today - timedelta(days=1)
    )
    sample = monitor.clock(host.get("observedAt"))
    available = bool(
        host.get("targetId") == target
        and sample
        and timedelta(0) <= now - sample < timedelta(minutes=15)
        and set(host.get("sources", {})) == set(sources)
    )
    if not available:
        host = {}
    config = {
        "targetId": target,
        "dailyStartAt": monitor.stamp(due),
        "sources": {
            s: {
                "expectedStartAt": monitor.stamp(due),
                "queueGrace": True,
                "startGraceSeconds": limits.CRE_MONITOR_QUEUE_GRACE_SECONDS,
            }
            for s in sources
        },
    }
    jobs = db.get("jobs", [])
    proof, attempts = bind_jobs(
        host.get("sources", {}), jobs, full_series=host.get("latestFullSeriesId")
    )
    last = max(
        (monitor.clock(j["completed"]) for j in jobs if j["saved"] > 0), default=None
    )
    disk = {}
    if available:
        disk = {"observedAt": host["observedAt"], "freeBytes": host["freeBytes"]}
        earlier = monitor.clock(prior_disk.get("observedAt"))
        if earlier and earlier <= sample and prior_disk.get("targetId") == target:
            age = (sample - earlier).total_seconds()
            if age < limits.CRE_MONITOR_DISK_MIN_SECONDS:
                disk = {
                    key: prior_disk[key]
                    for key in ("freeBytes", "observedAt", "growthBytesPerHour")
                    if key in prior_disk
                }
            elif age <= limits.CRE_MONITOR_DISK_MAX_SECONDS:
                disk["growthBytesPerHour"] = (
                    max(0, prior_disk["freeBytes"] - host["freeBytes"]) * 3600 / age
                )
    evidence = {
        "hostAvailable": available,
        "latestFullStartAt": host.get("latestFullStartAt"),
        "disk": disk,
        "sources": attempts,
        "database": {
            "targetId": target,
            "checkedAt": db.get("checkedAt"),
            "lastPositiveSaveAt": monitor.stamp(last),
            "sources": proof,
        },
    }
    return config, evidence


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--ack", help="acknowledge a delivered batch by its printed hash"
    )
    args = parser.parse_args()
    target = (CONFIG / "monitor-target.sha256").read_text().strip()
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = os.open(STATE / ".check.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(lock, "r+"):
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return run_check(target, args.ack)


def evaluate_monitored_roster(config, evidence, previous, *, now):
    """Keep removed feeds' existing incidents visible without scheduling them."""
    retained = {}
    if isinstance(previous, dict) and isinstance(previous.get("incidents"), dict):
        for key, incident in previous["incidents"].items():
            if not isinstance(key, str):
                continue
            source, _, reason = key.partition(":")
            if (
                source in ingest.SOURCE_TO_BROKERAGE
                and source not in config["sources"]
                and reason in {"unknown_attempt", "missed_start", "coverage"}
            ):
                retained[key] = incident
    if retained:
        # Reuse the strict cache validator, including target, scope and clocks.
        # A removed feed gets neither current evidence nor a recovery event.
        retained = monitor.load_incidents(
            {**previous, "incidents": retained}, config["targetId"], "feeds", retained, now
        )
        previous = {
            **previous,
            "incidents": {
                key: value
                for key, value in previous["incidents"].items()
                if key not in retained
            },
        }
    report, state = monitor.evaluate(config, evidence, previous, now=now)
    if retained:
        state["incidents"].update(retained)
        report.update(
            status="attention",
            activeIncidentIds=sorted(state["incidents"]),
            retainedOutOfScopeIncidentIds=sorted(retained),
        )
    return report, state


def run_check(target, ack):
    pending, active, disk = (
        STATE / name for name in ("pending.json", "active.json", "disk.json")
    )
    outbox = monitor.read_cache(pending)
    batches = outbox.get("batches", [])
    if outbox and outbox["state"]["targetId"] != target:
        raise ValueError("unexpected pending target")
    if ack:
        batch = batches[0] if batches else None
        if not batch or ack != batch["batchId"]:
            raise ValueError("no matching delivery")
        batches.pop(0)
        if batches:
            monitor.atomic_cache(pending, outbox)
        else:
            monitor.atomic_cache(active, outbox["state"])
            pending.unlink()
        return 0
    host, db = {}, {}
    try:
        host = host_receipts(target)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    try:
        db = database(target)
    except (OSError, ValueError, subprocess.SubprocessError, SystemExit):
        pass
    now = monitor._live_now(
        {"targetId": target},
        {"database": {"targetId": target, "checkedAt": db.get("checkedAt")}},
    )
    prior = monitor.read_cache(disk)
    try:
        config, evidence = observe(target, host, db, prior, now)
    except (OSError, ValueError):
        if not batches:
            raise
        # An unreadable roster cannot prove freshness or erase earlier alerts.
        batch = batches[0]
        digest = hashlib.sha256(json.dumps(batch["events"], sort_keys=True).encode())
        if digest.hexdigest()[:20] != batch["batchId"]:
            raise ValueError("invalid pending delivery") from None
        print(json.dumps({
            "status": "unknown", "error": "check_failed", "deliveryPending": True,
            "batchId": batch["batchId"], "events": batch["events"],
        }))
        return 2
    report, state = evaluate_monitored_roster(
        config,
        evidence,
        outbox["state"] if outbox else monitor.read_cache(active),
        now=now,
    )
    if evidence["disk"]:
        monitor.atomic_cache(disk, evidence["disk"] | {"targetId": target})
    report.update(
        hostAvailable=evidence["hostAvailable"],
        latestFullStartAt=monitor.stamp(monitor.clock(evidence["latestFullStartAt"])),
        disk=evidence["disk"],
    )
    if report["events"]:
        batch_id = hashlib.sha256(
            json.dumps(report["events"], sort_keys=True).encode()
        ).hexdigest()[:20]
        batches.append({"batchId": batch_id, "events": report["events"]})
        monitor.atomic_cache(pending, {"state": state, "batches": batches})
    if batches:
        report.update(**batches[0], deliveryPending=bool(outbox))
    print(json.dumps(report, sort_keys=True))
    return int(report["status"] != "healthy" or bool(report["events"]))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        print('{"status":"unknown","error":"check_failed"}')
        sys.exit(2)
