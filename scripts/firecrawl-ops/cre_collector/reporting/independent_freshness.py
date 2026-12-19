"""Off-host, offline-capable freshness evaluation. No collector imports or network I/O."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import stat
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from limits_and_budgets import CRE_INDEPENDENT_FRESHNESS_CLOCK_RECHECK_MAX_SECONDS

DAY = 86400
TOKEN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,127}$")
# Schema verified against ../sql/003_cre_scrape_tracking.sql. Jobs are brokerage
# scoped, so this query deliberately makes no source-completeness claim.
DATABASE_SQL = """BEGIN READ ONLY;
SET LOCAL statement_timeout = '5s';
SET LOCAL lock_timeout = '1s';
SELECT json_build_object('database', json_build_object(
  'targetId', :'target_id',
  'checkedAt', now(),
  'lastPositiveSaveAt', max(completed_at) FILTER (
    WHERE listings_saved > 0 AND status IN ('completed', 'partial')),
  'lastAttemptAt', max(started_at)
)) FROM credeals.cre_scrape_jobs
WHERE started_at >= now() - interval '14 days';
ROLLBACK;
"""


def clock(value):
    if not isinstance(value, str):
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return result.astimezone(timezone.utc) if result.tzinfo else None
    except (ValueError, OverflowError):
        return None


def stamp(value):
    return value.isoformat().replace("+00:00", "Z") if value else None


def count(value):
    return value if type(value) is int and value >= 0 else None


def _target_id(config):
    target = config.get("targetId")
    if not isinstance(target, str) or not TOKEN.fullmatch(target):
        raise ValueError("targetId must be a safe identifier")
    return target


def load_incidents(previous, target, scope, conditions, now):
    """Reject cache corruption; never copy caller-controlled cache strings to reports."""
    if previous == {} or previous is None:
        return {}
    if (
        not isinstance(previous, dict)
        or set(previous) != {"version", "targetId", "scope", "incidents"}
        or previous["version"] != 2
        or previous["targetId"] != target
        or previous["scope"] != scope
        or not isinstance(previous["incidents"], dict)
    ):
        raise ValueError("invalid incident cache")
    result = {}
    for key, raw in previous["incidents"].items():
        if (
            key not in conditions
            or not isinstance(raw, dict)
            or set(raw) != {"openedAt", "baselineWriteAt"}
        ):
            raise ValueError("invalid cached incident")
        opened = clock(raw["openedAt"])
        baseline = clock(raw["baselineWriteAt"])
        if (
            opened is None
            or opened > now
            or (
                raw["baselineWriteAt"] is not None
                and (baseline is None or baseline > opened)
            )
        ):
            raise ValueError("invalid incident clock")
        result[key] = {"openedAt": stamp(opened), "baselineWriteAt": stamp(baseline)}
    return result


def _feed_status(source, policy, raw, record, now, valid, condition):
    """Evaluate one configured feed without inheriting the brokerage's job status."""
    cadence = policy.get("cadenceSeconds", DAY)
    grace = policy.get("startGraceSeconds", 3600)
    if (
        type(cadence) is not int
        or cadence <= 0
        or type(grace) is not int
        or not 0 <= grace < cadence
    ):
        raise ValueError("invalid cadence or start grace")
    written = valid(record.get("lastVerifiedWriteAt"))
    identity = record.get("evidenceId")
    if not isinstance(identity, str) or not TOKEN.fullmatch(identity):
        written = None
    complete = valid(record.get("lastCompleteObservationAt"))
    complete_id = record.get("completeEvidenceId")
    # A qualified inventory-only job can have zero positive listing writes.
    completed = (
        valid(record.get("completeJobAt")) if "completeJobAt" in record else written
    )
    if (
        not isinstance(complete_id, str)
        or not TOKEN.fullmatch(complete_id)
        or completed is None
        or complete is None
        or complete > completed
    ):
        complete = None
    attempt, anchor = (
        clock(raw.get("lastAttemptAt")),
        clock(policy.get("expectedStartAt")),
    )
    if attempt and attempt > now:
        attempt = None
    due = (
        anchor
        + timedelta(
            seconds=max(0, int((now - anchor).total_seconds()) // cadence) * cadence
        )
        if anchor
        else None
    )
    # During initial commissioning, distinguish feeds still waiting for a
    # worker from a missed launch. Existing stale observations always alert.
    queued = (
        policy.get("queueGrace") is True
        and due is not None
        and (attempt is None or (raw.get("inProgress") is True and attempt >= due))
        and written is None
        and complete is None
        and now < due + timedelta(seconds=grace)
    )
    started = due is not None and attempt is not None and attempt >= due
    # The host only extends grace for saved feeds with a live batch owner.
    awaiting_audit = (
        raw.get("awaitingAudit") is True
        and raw.get("inProgress") is True
        and started
        and now < due + timedelta(seconds=grace)
    )
    condition(
        f"{source}:unknown_attempt",
        source,
        "unknown_attempt",
        failing=(due is None or attempt is None) and not queued,
        recovered=started,
    )
    condition(
        f"{source}:missed_start",
        source,
        "missed_start",
        failing=due is not None
        and now >= due + timedelta(seconds=grace)
        and not started,
        recovered=started,
    )
    coverage = (
        "unknown"
        if complete is None
        else ("stale" if now - complete >= timedelta(seconds=cadence) else "fresh")
    )
    condition(
        f"{source}:coverage",
        source,
        f"{coverage}_complete_coverage",
        failing=coverage != "fresh" and not queued and not awaiting_audit,
        recovered=coverage == "fresh",
    )
    return written, {
        "expectedStartAt": stamp(due),
        "lastAttemptAt": stamp(attempt),
        "lastVerifiedWriteAt": stamp(written),
        "lastCompleteObservationAt": stamp(complete),
        "completeJobAt": stamp(completed)
        if complete and "completeJobAt" in record
        else None,
        "coverage": coverage,
        "heldCount": count(raw.get("heldCount")),
        **({"inventoryExcludedCount": excluded}
           if (excluded := count(raw.get("inventoryExcludedCount"))) else {}),
        "savedCount": count(raw.get("savedCount")),
        "unverifiedCount": count(raw.get("unverifiedCount")),
    }


def _disk_conditions(disk, now, condition):
    sampled = clock(disk.get("observedAt"))
    free, rate = disk.get("freeBytes"), disk.get("growthBytesPerHour")

    def numeric(value):
        return type(value) in (int, float) and math.isfinite(value) and value >= 0

    disk_known = (
        sampled is not None
        and timedelta(0) <= now - sampled <= timedelta(hours=24)
        and numeric(free)
        and numeric(rate)
    )
    # Project from sample time to checker time before comparing the horizon.
    exhausted = disk_known and (
        free == 0
        or (rate > 0 and free / rate - (now - sampled).total_seconds() / 3600 <= 48)
    )
    disk_safe = disk_known and not exhausted
    condition(
        "pipeline:disk_unknown",
        "pipeline",
        "unknown_disk",
        failing=not disk_known,
        recovered=disk_safe,
    )
    condition(
        "pipeline:disk_exhaustion",
        "pipeline",
        "projected_disk_exhaustion_48h",
        failing=exhausted,
        recovered=disk_safe,
    )


def _reconcile(previous, target, scope, conditions, proofs, now):
    """Require both a cleared condition and newer database evidence to recover."""
    old = load_incidents(previous, target, scope, conditions, now)
    active, events = {}, []
    for key, current in conditions.items():
        prior = old.get(key)
        owner = current["scope"]
        proof = proofs.get(key, proofs.get(owner))
        if current["failing"]:
            active[key] = prior or {
                "openedAt": stamp(now),
                "baselineWriteAt": stamp(proof),
            }
            if prior is None:
                events.append(
                    {
                        "kind": "opened",
                        "incidentId": key,
                        "scope": owner,
                        "reason": current["reason"],
                        "openedAt": stamp(now),
                    }
                )
        elif prior:
            baseline, opened = clock(prior["baselineWriteAt"]), clock(prior["openedAt"])
            if (
                current["recovered"]
                and proof
                and proof > opened
                and (baseline is None or proof > baseline)
            ):
                events.append(
                    {
                        "kind": "recovered",
                        "incidentId": key,
                        "scope": owner,
                        "openedAt": stamp(opened),
                        "verifiedWriteAt": stamp(proof),
                    }
                )
            else:
                active[key] = prior
    return active, events


def evaluate(config, evidence, previous=None, *, now):
    """Project explicit signals into incidents; unknown never counts as recovery."""
    if now.tzinfo is None:
        raise ValueError("now requires timezone")
    scope = config.get("scope", "feeds")
    if scope not in {"pipeline", "feeds"}:
        raise ValueError("invalid monitoring scope")
    expected = {} if scope == "pipeline" else config.get("sources")
    if not isinstance(expected, dict) or (scope == "feeds" and not expected):
        raise ValueError("sources must be a nonempty object")
    if any(
        not isinstance(key, str) or not TOKEN.fullmatch(key) or key == "pipeline"
        for key in expected
    ):
        raise ValueError("invalid source key")
    target = _target_id(config)
    db = evidence.get("database") or {}
    captured = clock(db.get("checkedAt"))
    trusted = (
        db.get("targetId") == target
        and captured is not None
        and timedelta(0) <= now - captured <= timedelta(minutes=15)
    )
    db_sources, attempts = db.get("sources") or {}, evidence.get("sources") or {}
    conditions, rows, proofs = {}, {}, {}
    host_missing = (
        "dailyStartAt" in config and evidence.get("hostAvailable") is not True
    )

    def condition(key, owner, reason, *, failing, recovered):
        # One SSH outage leaves every feed unknown. Keep prior incidents open
        # without inventing a missed start for each unobservable worker.
        if host_missing and owner in expected:
            failing = recovered = False
        conditions[key] = {
            "scope": owner,
            "reason": reason,
            "failing": failing,
            "recovered": recovered,
        }

    def valid(value):
        parsed = clock(value)
        return parsed if trusted and parsed and parsed <= captured else None

    pipeline_save = valid(db.get("lastPositiveSaveAt"))
    proofs["pipeline"] = pipeline_save
    positive_fresh = pipeline_save is not None and now - pipeline_save < timedelta(
        seconds=DAY
    )
    condition(
        "pipeline:unknown_database",
        "pipeline",
        "unknown_database",
        failing=not trusted,
        recovered=trusted and positive_fresh,
    )
    condition(
        "pipeline:no_positive_save",
        "pipeline",
        "no_positive_save_24h" if pipeline_save else "unknown_positive_save",
        failing=not positive_fresh,
        recovered=positive_fresh,
    )

    full_save = None
    for source, policy in expected.items():
        record = db_sources.get(source) or {}
        proofs[source], rows[source] = _feed_status(
            source,
            policy,
            attempts.get(source) or {},
            record,
            now,
            valid,
            condition,
        )
        # A newer partial write cannot recover an old coverage incident.
        proofs[f"{source}:coverage"] = clock(
            rows[source]["completeJobAt"] or rows[source]["lastCompleteObservationAt"]
        )
        # A later standalone retry can advance feed freshness independently.
        saved = valid(record.get("fullSeriesWriteAt"))
        identity = record.get("fullSeriesEvidenceId")
        if (
            saved
            and proofs[source]
            and saved <= proofs[source]
            and isinstance(identity, str)
            and TOKEN.fullmatch(identity)
            and (full_save is None or saved > full_save)
        ):
            full_save = saved
    if scope == "feeds":
        if "dailyStartAt" in config:
            # Aggregate saves can come from other collectors. Require a
            # verified job from this cloud roster before declaring recovery.
            cloud_save = max(
                (proofs[key] for key in expected if proofs[key]), default=None
            )
            for key in ("host", "disk_unknown", "disk_exhaustion"):
                proofs[f"pipeline:{key}"] = cloud_save
            due = clock(config["dailyStartAt"])
            start = clock(evidence.get("latestFullStartAt"))
            alive = not host_missing
            proofs["pipeline:launch"] = (
                full_save if start and full_save and full_save >= start else None
            )
            condition(
                "pipeline:host",
                "pipeline",
                "host_telemetry_unavailable",
                failing=not alive,
                recovered=alive,
            )
            started = alive and due and start and due <= start <= now
            condition(
                "pipeline:launch",
                "pipeline",
                "missed_daily_launch",
                failing=alive and not started,
                recovered=bool(started),
            )
        _disk_conditions(evidence.get("disk") or {}, now, condition)
    active, events = _reconcile(previous, target, scope, conditions, proofs, now)
    report = {
        "version": 2,
        "scope": scope,
        "checkedAt": stamp(now),
        "databaseEvidenceAt": stamp(captured) if trusted else None,
        "lastPositiveSaveAt": stamp(pipeline_save),
        "sources": rows,
        "notEvaluated": ["feed_coverage", "expected_starts", "disk_capacity"]
        if scope == "pipeline"
        else [],
        "status": "attention" if active else "healthy",
        "events": events,
        "activeIncidentIds": sorted(active),
    }
    return report, {
        "version": 2,
        "targetId": target,
        "scope": scope,
        "incidents": active,
    }


def atomic_cache(path, state):
    """Unique private file, then atomic replace; never follow a cache symlink."""
    if path.is_symlink():
        raise ValueError("cache symlink refused")
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w") as stream:
            json.dump(state, stream, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        # os.replace replaces the directory entry rather than following its target.
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def read_cache(path):
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {}
    with os.fdopen(descriptor, "rb") as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > 1024 * 1024:
            raise ValueError("invalid cache file")
        return json.loads(stream.read())


def check(config, evidence, previous, *, now, sink):
    """A sink receives safe event dictionaries. Failure propagates before state save."""
    report, state = evaluate(config, evidence, previous, now=now)
    for event in report["events"]:
        sink(event)
    return report, state


def _live_now(config, evidence):
    target = _target_id(config)
    database = evidence.get("database") or {}
    captured = (
        clock(database.get("checkedAt")) if database.get("targetId") == target else None
    )
    now = datetime.now(timezone.utc)
    if captured is not None:
        lead = (captured - now).total_seconds()
        if 0 < lead <= CRE_INDEPENDENT_FRESHNESS_CLOCK_RECHECK_MAX_SECONDS:
            time.sleep(lead)
            now = datetime.now(timezone.utc)
    return now


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--sql", action="store_true", help="print bounded read-only pipeline query"
    )
    parser.add_argument("--config", type=Path)
    parser.add_argument("--input", type=Path)
    parser.add_argument("--state", type=Path)
    parser.add_argument("--now")
    parser.add_argument(
        "--pipeline-only",
        action="store_true",
        help="evaluate SQL positive-save signal only; no feed, start or disk claims",
    )
    args = parser.parse_args()
    if args.sql:
        print(DATABASE_SQL, end="")
        return 0
    if not all((args.config, args.input, args.state)):
        parser.error("--config, --input and --state are required")
    now = None
    if args.now is not None:
        now = clock(args.now)
        if now is None:
            parser.error("--now requires an ISO timestamp with timezone")
    try:
        previous = read_cache(args.state)
        config = json.loads(args.config.read_text())
        if args.pipeline_only:
            config["scope"] = "pipeline"
        evidence = json.loads(args.input.read_text())
        if now is None:
            now = _live_now(config, evidence)
        report, state = check(
            config,
            evidence,
            previous,
            now=now,
            sink=lambda event: None,
        )
        # This cache acknowledges local report generation only, never alert delivery.
        atomic_cache(args.state, state)
        print(json.dumps(report, sort_keys=True))
        return 0 if report["status"] == "healthy" else 1
    except (OSError, ValueError, TypeError, AttributeError, KeyError, OverflowError):
        print(
            json.dumps(
                {"status": "unknown", "error": "invalid_or_unavailable_evidence"}
            )
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
