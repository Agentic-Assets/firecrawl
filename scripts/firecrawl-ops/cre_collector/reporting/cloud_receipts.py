"""Stream redaction-safe checkpoint receipts from a cloud collector checkout.

The Mac invokes this from the collector directory with the target and limits. The independent monitor matches these receipts to database jobs.
"""

from __future__ import annotations

import json
import re
import shutil
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5

from cre_checkpoint_refresh import (
    COHORT_SETTLED_FAILURE_EXIT,
    FRESHNESS_EVIDENCE_CONTRACT,
)
from cre_checkpoint_series import (
    _exact_json_equal,
    _pipeline_member_report_matches,
    pipeline_source_qualified,
)
from cre_ingest import (
    _RUN_UUID_NAMESPACE,
    SOURCE_TO_BROKERAGE,
    artifact_run_identity_from_digests,
)
from cre_series_status import _checkpoint_run, load_manifest
from cre_source_policy import load_source_policy
from cre_validate import require_full_validation_report
from linux import cre_series_launcher as launcher
from reporting.partial_qualification import (
    interra_partial_child,
    interra_readback_matches,
)
from reporting.series_activity import read_local_file
from reporting.source_health import (
    TERMINAL_SUCCESS,
    _mapping,
    _parse_timestamp,
    _safe_count,
    _whole_source_observation,
)

# A streamed reader may arrive before its paired launcher upgrade. The observer
# still rejects the old roster as soon as it expects any extra feeds.
monitored_source_keys = getattr(launcher, "monitored_source_keys", launcher.cloud_eligible_source_keys)

# The monitor streams the policy with this script to older pinned runtimes.
if __name__ == "__main__":
    if len(sys.argv) != 5:
        sys.exit("Use reporting.cloud_freshness on the observer")
    days, MANIFEST_LIMIT, VALIDATION_LIMIT = map(int, sys.argv[2:])
else:
    import limits_and_budgets as limits

    days = limits.CRE_MONITOR_HISTORY_DAYS
    MANIFEST_LIMIT = limits.CRE_NOTIFICATION_PIPELINE_CHILD_MANIFEST_MAX_BYTES
    VALIDATION_LIMIT = limits.CRE_MONITOR_VALIDATION_BYTES
LOOKBACK = timedelta(days=days)
ACTIVE_STAGES = {
    "collecting",
    "fetching",
    "candidate",
    "collected",
    "validating_artifact",
    "validating",
    "validated",
    "gated",
    "dry_run_passed",
    "committing",
    "ingesting",
}
JOB_ATTEMPT_SCOPES = {
    "avison_positive": "avison-partial:",
    "foundry_active_peers": "foundry-active-peers:",
    "dealflow_shortfall": None,
    "lyon_partial": None,
    "colliers_partial": None,
    "nai_post_partial": None,
}


def _job_identity(source, checkpoint, generation, target):
    artifact = checkpoint["artifact"]
    digest = artifact["sha256"]
    key, _ = artifact_run_identity_from_digests([digest])
    if artifact.get("matthews_partial") is True:
        key = "matthews-partial-v1:" + digest
        return key, str(uuid5(NAMESPACE_URL, key))
    for marker, prefix in JOB_ATTEMPT_SCOPES.items():
        if artifact.get(marker) is not True:
            continue
        attempt = checkpoint.get("subset_ingest_attempt_id")
        if not isinstance(attempt, str) or not re.fullmatch(r"[0-9a-f]{32}", attempt):
            raise ValueError("partial job attempt identity missing")
        if marker == "nai_post_partial":
            identity = (
                f"nai-public-post-partial/v1/{target}/{generation}/{digest}/{attempt}"
            )
            return None, str(uuid5(NAMESPACE_URL, identity))
        return (prefix + attempt if prefix else None), str(UUID(attempt))
    slug = SOURCE_TO_BROKERAGE[source][0]
    return key, str(uuid5(_RUN_UUID_NAMESPACE, f"{key}:{slug}"))


def _qualified_serial_audit(series_dir, relative, child, source, slot):
    """Return the terminal serial audit only when its source readback matches."""
    validation = _mapping(child.get("validation"))
    checkpoint = child["sources"][source]
    readback = _mapping(checkpoint.get("readback"))
    if (
        slot.get("state") not in {"complete", "qualified_partial_subset"}
        or slot.get("checkpoint_status") != child.get("status")
        or child.get("status") not in {TERMINAL_SUCCESS, "qualified_partial_subset"}
        or child["config"]["sources"] != [source]
        or readback.get("ok") is not True
        or any(
            validation.get(flag) is not True
            for flag in (
                "query_execution_ok",
                "quality_no_regression",
                "readback_ok",
            )
        )
        or validation.get("quality_failures") != []
        or validation.get("failed_readback_sources") != []
        or validation.get("path") != "validation.json"
    ):
        return None
    report = json.loads(
        read_local_file(
            series_dir, relative / "validation.json", limit=VALIDATION_LIMIT
        )
    )
    require_full_validation_report(report)
    start, audit, end = map(
        _parse_timestamp,
        (child["started_at"], report["generated_at"], child["finished_at"]),
    )
    if (
        report.get("ok") is not True
        or None in (start, audit, end)
        or not start <= audit <= end
    ):
        return None
    if source == "interra-realty" and "interra_identity_proof" in readback:
        proof = report.get("interra_identity_readback")
        qualified = interra_readback_matches(child, proof) and _exact_json_equal(
            proof, readback["interra_identity_proof"]
        )
    else:
        qualified = _pipeline_member_report_matches(
            report, checkpoint, source, child["run_id"]
        )
    return report if qualified else None


def _serial_partial_counts(source, checkpoint, slot):
    """Read saved and held counts from the already-qualified source audit."""
    artifact = checkpoint["artifact"]
    readback = checkpoint["readback"]
    observed = _mapping(readback.get("observation"))
    if source == "nai-global" and artifact.get("nai_post_partial") is True:
        saved, held = observed.get("emitted_count"), observed.get("held_count")
    elif source == "lyon-stahl" and artifact.get("lyon_partial") is True:
        binding = _mapping(
            _mapping(checkpoint.get("gate")).get("current_inventory_proof")
        )
        saved, held = observed.get("expected"), binding.get("held_count")
        if (
            not isinstance(observed.get("held"), list)
            or _safe_count(held) is None
            or held < len(observed["held"])
        ):
            return {}
    elif source == "matthews" and artifact.get("matthews_partial") is True:
        if not all(isinstance(observed.get(key), list) for key in ("updated", "held")):
            return {}
        saved, held = len(observed["updated"]), len(observed["held"])
    else:
        counts = _mapping(slot.get("subset_counts"))
        saved, held = counts.get("emitted"), counts.get("held")
        if (
            _safe_count(saved) is None
            or _safe_count(held) is None
            or _safe_count(counts.get("inventory")) != saved + held
            or saved != readback.get("expected_staged_unique")
        ):
            return {}
    return (
        {"emitted_count": saved, "held_count": held}
        if _safe_count(saved) is not None and _safe_count(held) is not None
        else {}
    )


def _receipt(child, source, result, target, now, *, serial_partial=False, audit=None):
    checkpoint = child["sources"][source]
    readback = _mapping(checkpoint.get("readback"))
    publication = _mapping(readback.get("inventory_fingerprint")).get(
        "publicationStatus"
    )
    partial = (
        serial_partial
        or result.get("baseline_hold_retained") is True
        or result.get("partial") is True
        or publication == "partial"
        or readback.get("whole_source_coverage") is False
        or result.get("whole_source_coverage") is False
    )
    saved = result.get("emitted_count", readback.get("expected_staged_unique"))
    held = _safe_count(result.get("held_count"))
    if source == "interra-realty" and (
        "interra_identity_proof" in readback
        or "interra_identity_readback" in _mapping(audit)
        or "interra_identity_binding" in _mapping(checkpoint.get("ingest"))
    ):
        interra = readback.get("interra_identity_proof")
        if not (
            interra_readback_matches(child, interra)
            and _exact_json_equal(interra, _mapping(audit).get("interra_identity_readback"))
            and _exact_json_equal(interra["emitted_count"], readback.get("expected_staged_unique"))
        ):
            return None
        pipeline = child["config"].get("pipeline") is True
        if pipeline:
            # A matched pipeline proof requires an audit-aware runtime. Older
            # pins still qualify their serial Interra receipts without this API.
            from reporting.partial_qualification import interra_ingest_settled

            if not interra_ingest_settled(checkpoint):
                return None
        saved, held = interra["emitted_count"], len(interra["held_external_ids"])
        if held:
            # The observer also runs this reader against older pinned runtimes.
            qualified = (
                interra_partial_child(child, result=result)
                if pipeline
                else interra_partial_child(child)
            )
            if not qualified:
                return None
            partial = True
    if _safe_count(saved) is None:
        return None
    excluded = None
    if source == "daum-commercial" and partial:
        binding = _mapping(_mapping(checkpoint.get("gate")).get("current_inventory_proof"))
        if "inventory_excluded_count" in binding:
            # Older pinned hosts have no stable gate or projection helper.
            from cre_daum_current_inventory import stable_exclusions

            excluded = stable_exclusions(checkpoint, saved)
            if excluded:
                held = binding["held_count"]
    key, job = _job_identity(source, checkpoint, child["run_id"], target)
    complete = (
        _complete_at(child, checkpoint, source, now, audit=audit)
        if publication == "complete" and not partial
        else None
    )
    return {
        "artifactKey": key,
        "jobId": job,
        "completeAt": complete,
        "savedCount": saved,
        "heldCount": held,
        **({"inventoryExcludedCount": excluded} if excluded else {}),
        "partial": partial,
    }


def _namespace_complete_at(checkpoint, source, now, audit):
    """Require exact, authoritative namespace counts and both bound clocks."""
    policy = load_source_policy().get(source, {})
    readback = checkpoint["readback"]
    if (
        not policy.get("inventory_only_namespace")
        or policy.get("evidence_class") != "authoritative_inventory_feed"
        or readback.get("evidence_class") != policy["evidence_class"]
        or readback.get("ok") is not True
        or _safe_count(readback.get("expected_staged_unique")) != 0
    ):
        return None
    artifact = checkpoint["artifact"]
    expected = _safe_count(artifact.get("inventory_only"))
    inventory = _mapping(readback.get("inventory_only"))
    rows = [
        row
        for row in _mapping(audit.get("queries")).get("inventory_only_index", [])
        if row.get("source_key") == source
    ]
    if (
        not expected
        or inventory.get("ok") is not True
        or inventory.get("expected_active") != expected
        or len(rows) != 1
        or any(
            inventory.get(field) != expected or rows[0].get(field) != str(expected)
            for field in ("active", "latest_batch_active")
        )
    ):
        return None
    artifact_finished = _parse_timestamp(artifact.get("finished_at"))
    if artifact_finished is None:
        return None
    boundary = artifact_finished.replace(microsecond=0)
    clocks = []
    for field in ("latest_enumerated_at", "scope_watermark_at"):
        clock = _parse_timestamp(inventory.get(field))
        if (
            clock is None
            or not boundary <= clock <= now
            or clock != _parse_timestamp(rows[0].get(field))
        ):
            return None
        clocks.append(clock)
    return min(clocks).isoformat()


def _complete_at(child, checkpoint, source, now, *, audit=None):
    readback = checkpoint["readback"]
    if audit is not None and readback.get("generation_id") is None:
        return _namespace_complete_at(checkpoint, source, now, audit)
    contract = FRESHNESS_EVIDENCE_CONTRACT.get(readback.get("evidence_class"), {})
    if contract.get("requires_detail") is False:
        # psql null fields are empty strings. Only the evidence classes that
        # permit absent detail clocks can treat those cells as missing.
        readback = {**readback}
        for key in ("earliest_detail_observed_at", "latest_detail_observed_at"):
            if readback.get(key) == "":
                readback[key] = None
        child = {**child, "sources": {source: {**checkpoint, "readback": readback}}}
    value = _parse_timestamp(
        _whole_source_observation(child, source, computed_at=now.isoformat())
    )
    return value.isoformat() if value is not None else None


def read_cloud_receipts(
    series_root: Path, target_id: str, *, now: datetime | None = None
):
    """Read every monitored source without collecting, querying or writing."""
    if not re.fullmatch(r"[0-9a-f]{64}", target_id):
        raise ValueError("target must be a lowercase SHA-256 fingerprint")
    now = now or datetime.now(UTC)
    roster = set(monitored_source_keys())
    sources = {
        key: {"lastAttemptAt": None, "inProgress": False, "awaitingAudit": False, "receipts": []}
        for key in sorted(roster)
    }
    target = {"algorithm": "sha256", "value": target_id}
    latest_full = None
    latest_full_id = None
    for path in sorted(series_root.glob("*/manifest.json"), reverse=True):
        try:
            parent = load_manifest(path)
            started = _parse_timestamp(parent.get("started_at"))
            if (
                parent.get("series_id") != path.parent.name
                or parent.get("database_target") != target
                or parent.get("collector_git_dirty") is not False
                or started is None
                or not now - LOOKBACK <= started <= now
            ):
                continue
            if (
                set(parent["sources"]) == roster
                and parent["config"].get("transactions") == ["sale", "lease"]
                and parent["config"].get("page_cap") == 0
                and (latest_full is None or started > latest_full)
            ):
                latest_full = started
                latest_full_id = parent["series_id"]
            _read_series(path.parent, parent, sources, target, started, now)
        except (
            OSError,
            KeyError,
            TypeError,
            ValueError,
            AttributeError,
            OverflowError,
        ):
            continue
    return {
        "targetId": target_id,
        "observedAt": now.isoformat(),
        "freeBytes": shutil.disk_usage(series_root).free,
        "latestFullStartAt": latest_full.isoformat() if latest_full else None,
        "latestFullSeriesId": latest_full_id,
        "sources": sources,
    }


def _awaiting_partial_review(child, source, checkpoint):
    """A settled search can still be queued for foreground partial admission."""
    attempts = checkpoint.get("attempts") or []
    if (
        source not in {"lyon-stahl", "colliers"}
        or not attempts
        or checkpoint.get("state") != "collect_failed"
        or checkpoint.get("pipeline_stage") == "failed"
        or checkpoint.get("terminal_collection_failure")
    ):
        return False
    pipeline = _mapping(child.get("pipeline"))
    attempt = attempts[-1]
    seal = _mapping(attempt.get(f"{source}_partial"))
    return bool(
        pipeline
        and source not in _mapping(pipeline.get("source_results"))
        and attempt.get("rc") == COHORT_SETTLED_FAILURE_EXIT
        and not attempt.get("clock_order_refused")
        and seal.get("state") == "sealed_local"
        and seal.get("outcome") == "source_error"
    )


def _awaiting_batch_audit(child, checkpoint):
    """A saved batch load has no receipt until the batch's one full audit passes."""
    audit = _mapping(_mapping(child.get("pipeline")).get("batch_audit"))
    return audit.get("status") == "pending" and checkpoint.get("state") == "ingested"


def _live_batch_owner(directory, parent):
    """A running manifest can survive a kill or reboot; check the held series lock."""
    from cre_series_control import SeriesControlError, read_receipt, validate_live_owner
    from cre_stop_guarded_tier import StopRefused

    invocation = _mapping(parent.get("latest_invocation_control")).get("invocation_id")
    try:
        receipt = read_receipt(directory, invocation)
        if (
            receipt.get("status") != "running"
            or receipt.get("finished_unix_ms") is not None
        ):
            return False
        validate_live_owner(directory, receipt)
    except (OSError, KeyError, TypeError, ValueError, SeriesControlError, StopRefused):
        return False
    return True


def _read_series(directory, parent, sources, target, started, now):
    children, unit_cache = {}, {}
    batch_owner_live = None
    for source in sorted(sources.keys() & parent["sources"].keys()):
        slot = parent["sources"][source]
        relative = _checkpoint_run(slot.get("checkpoint_run"))
        if relative is None:
            continue
        try:
            if relative not in children:
                children[relative] = json.loads(
                    read_local_file(
                        directory, relative / "manifest.json", limit=MANIFEST_LIMIT
                    )
                )
            child = children[relative]
            if (
                child.get("schema_version") != 2
                or child.get("run_id") != relative.name
                or child.get("collector_git_dirty") is not False
                or child.get("collector_git_sha") != parent.get("collector_git_sha")
                or _mapping(child.get("preflight")).get("database_target") != target
            ):
                continue
            checkpoint = child["sources"][source]
            row = sources[source]
            state = checkpoint.get("state")
            running = (
                parent["status"]
                == child.get("status")
                == slot.get("state")
                == "running"
                and parent.get("finished_at") is None
                and child.get("finished_at") is None
            )
            audit_owed = _awaiting_batch_audit(child, checkpoint)
            audit_can_run = (
                running
                and audit_owed
                and _mapping(child.get("pipeline")).get("status") != "reconciliation_required"
            )
            if audit_can_run and batch_owner_live is None:
                batch_owner_live = _live_batch_owner(directory, parent)
            awaiting_audit = audit_can_run and batch_owner_live is True
            active = (
                awaiting_audit
                if audit_owed
                else running and (
                    (
                        state in ACTIVE_STAGES | {"ingested"}
                        and checkpoint.get("pipeline_stage", state) in ACTIVE_STAGES
                    )
                    or _awaiting_partial_review(child, source, checkpoint)
                )
            )
            for attempt in checkpoint.get("attempts", []):
                at = _parse_timestamp(attempt.get("started_at"))
                previous = _parse_timestamp(row["lastAttemptAt"])
                if at and started <= at <= now and (previous is None or at > previous):
                    row["lastAttemptAt"] = at.isoformat()
                    row["inProgress"] = active
                    row["awaitingAudit"] = awaiting_audit
            _append_receipt(
                directory,
                parent,
                relative,
                child,
                source,
                slot,
                row,
                target,
                now,
                unit_cache,
            )
        except (
            OSError,
            KeyError,
            TypeError,
            ValueError,
            AttributeError,
            OverflowError,
        ):
            continue


def _append_receipt(
    directory, parent, relative, child, source, slot, row, target, now, unit_cache
):
    config = child["config"]
    if (
        config.get("transactions") != ["sale", "lease"]
        or config.get("max_items") != 0
        or config.get("additive") is not True
        or config.get("mark_missing") is not False
        or config.get("status_activation") is not False
        or source not in config.get("sources", [])
    ):
        return
    pipeline = _mapping(child.get("pipeline"))
    serial_partial = not pipeline and slot.get("state") == "qualified_partial_subset"
    if pipeline:
        if not pipeline_source_qualified(
            child,
            source,
            run_dir=directory / relative,
            parent_started_at=parent["started_at"],
            parent_finished_at=parent.get("finished_at") or now.isoformat(),
            parent_attempts=slot.get("attempts"),
            unit_cache=unit_cache,
            allow_running=True,
        ):
            return
        if source == "colliers" and child["sources"][source].get("partial_windows"):
            # Qualify the complete journal above before exposing any individual
            # commit. The current checkpoint can describe a later held tail.
            for window in child["sources"][source]["partial_windows"]:
                if window["state"] != "verified":
                    continue
                projected = {
                    **child,
                    "sources": {**child["sources"], source: window["checkpoint"]},
                    "pipeline": {
                        **pipeline,
                        "units": [unit for unit in pipeline["units"]
                                  if unit["unit_id"] == window["unit_id"]],
                        "source_results": {**pipeline["source_results"], source: window["result"]},
                    },
                }
                _append_receipt(directory, parent, relative, projected, source, slot,
                                row, target, now, unit_cache)
            return
        result = pipeline["source_results"][source]
        # Qualification caches the byte-verified audit under its original unit binding.
        audit = unit_cache.get(
            (
                str(directory / relative),
                result["unit_id"],
                result["validation_path"],
                result["validation_sha256"],
            )
        )
    else:
        audit = _qualified_serial_audit(directory, relative, child, source, slot)
        if audit is None:
            return
        result = (
            _serial_partial_counts(source, child["sources"][source], slot)
            if serial_partial
            else {}
        )
    receipt = _receipt(
        child,
        source,
        result,
        target["value"],
        now,
        serial_partial=serial_partial,
        audit=audit,
    )
    if receipt is not None:
        receipt["seriesId"] = directory.name
        if receipt not in row["receipts"]:
            row["receipts"].append(receipt)


if __name__ == "__main__":
    print(json.dumps(read_cloud_receipts(Path("out/checkpoint-series"), sys.argv[1])))
