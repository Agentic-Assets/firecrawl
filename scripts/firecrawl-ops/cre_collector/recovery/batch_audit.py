"""One full database audit per multi-source batch, and the debt a stopped batch leaves.

Each load in a batch is checked only for its own brokerage. The batch then owes
one full audit. The debt is a private record beside the owner lock, published
before the first write, so a crash, a kill or a reboot cannot lose it.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path

from cre_ingest import SOURCE_TO_BROKERAGE
from cre_partial_cursor import publish_record, read_record
from cre_validate import (
    BROKERAGE_PROFILE,
    FULL_VALIDATION_PROFILE,
    require_brokerage_validation_report,
    require_full_validation_report,
)

SCHEMA = "cre-batch-audit-pending/v1"
AUDIT_NAME = "batch-audit"
_KEYS = {"schema", "runId", "runDirectory", "targetSha256"}


def is_batch(manifest):
    """Only a pipeline run that selected several sources shares one audit."""
    config = manifest["config"]
    return config.get("pipeline") is True and len(config["sources"]) > 1


def brokerage_for(sources):
    """CBRE, JLL and Colliers each hold two feeds, so the scope is the brokerage."""
    brokerages = {SOURCE_TO_BROKERAGE[source][0] for source in sources}
    if len(brokerages) != 1:
        raise ValueError("a brokerage audit covers exactly one brokerage")
    return brokerages.pop()


def read_pending(lock_path):
    """Return the debt a stopped batch left; an unreadable record blocks every write."""
    import cre_checkpoint_refresh as refresh

    try:
        record = read_record(lock_path, refresh.PENDING_BATCH_AUDIT)
        if record is not None and (
            set(record) != _KEYS or record["schema"] != SCHEMA
            or not isinstance(record["runId"], str) or not record["runId"]
            or not Path(record["runDirectory"]).is_absolute()
        ):
            raise ValueError("unexpected fields")
    except (OSError, TypeError, ValueError) as exc:
        raise refresh.GlobalStageError("pending batch audit record is invalid") from exc
    return record


def owe(run_dir, manifest, owner_check):
    """Record the debt before this batch's first write; later loads add nothing."""
    import cre_checkpoint_refresh as refresh

    state = manifest["pipeline"]
    if "batch_audit" in state:
        return
    if read_pending(manifest["preflight"]["shared_lock"]) is not None:
        raise refresh.GlobalStageError("a stopped batch still owes its full audit")
    state["batch_audit"] = {"status": "pending"}
    refresh.save_manifest(run_dir, manifest)
    publish_record(manifest["preflight"]["shared_lock"], refresh.PENDING_BATCH_AUDIT, {
        "schema": SCHEMA, "runId": manifest["run_id"], "runDirectory": str(Path(run_dir).resolve()),
        "targetSha256": refresh.manifest_database_target_sha256(manifest),
    }, owner_check)


def _bound_report(run_dir, relative, digest):
    raw = (run_dir / relative).read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("batch evidence changed")
    return json.loads(raw)


def expected_report(run_dir, manifest):
    """The batch's starting report plus exactly what its own checks already judged.

    Comparing the full audit with this, not with the starting report alone, stops
    an improvement made by one load from hiding a regression somewhere else. A
    failed check has already failed its batch, so it does not stop the next one too.
    """
    import cre_checkpoint_refresh as refresh

    preflight = manifest["preflight"]
    start = _bound_report(run_dir, preflight["validation_path"], preflight["validation_sha256"])
    refresh.require_checkpoint_preflight_report(start)
    queries = dict(start["queries"])
    judged = manifest.get("validation") or {}
    loads = []
    for unit in manifest["pipeline"]["units"]:
        if judged.get("path") == f"pipeline/{unit['unit_id']}/validation.json":
            after = judged["path"], judged["sha256"]
        elif unit.get("state") == "verified":
            after = unit["validation_path"], unit["validation_sha256"]
        else:
            continue
        pair = [_bound_report(run_dir, unit["before_path"], unit["before_sha256"]),
                _bound_report(run_dir, *after)]
        for report in pair:
            require_brokerage_validation_report(report, brokerage_for(unit["sources"]))
        loads.append([report["queries"] for report in pair])
    for query, keys, fields in (*refresh.REGRESSION_COUNTS, refresh.CHILD_COUNTS):
        totals = refresh._rows_by(queries[query], keys)
        for before, after in loads:
            old, new = (refresh._rows_by(side[query], keys) for side in (before, after))
            for identity in old.keys() | new.keys():
                row = {**dict(zip(keys, identity)), **totals.get(identity, {})}
                for field in fields:
                    row[field] = (refresh._int_value(row.get(field))
                                  + refresh._int_value(new.get(identity, {}).get(field))
                                  - refresh._int_value(old.get(identity, {}).get(field)))
                totals[identity] = row
        queries[query] = list(totals.values())
    return {**start, "queries": queries}


def _audit(run_dir, manifest, env_file, name, batch_dir, batch_manifest):
    """Run one full audit and judge it against what the batch should have left."""
    import cre_checkpoint_refresh as refresh
    from cre_refresh_pipeline import require_pipeline_full_report

    output, log = run_dir / f"{name}.json", run_dir / "logs" / f"{name}.log"
    rc = refresh.run_command(
        refresh.build_validate_argv(
            output, env_file,
            expected_db_target_sha256=refresh.manifest_database_target_sha256(manifest)),
        log, env=refresh.safe_process_env())
    if rc != 0:
        raise refresh.GlobalStageError(f"full batch audit did not complete (rc={rc})")
    refresh.make_private_artifact(output)
    report = refresh._load_json(output)
    require_pipeline_full_report(report)
    failures = []
    try:
        expected = expected_report(
            batch_dir, refresh._load_json(batch_dir / "manifest.json")
            if batch_manifest is None else batch_manifest)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, refresh.RefreshError):
        failures.append("the batch's own comparison evidence is missing or changed")
    else:
        failures.extend(refresh.compare_validation_quality(expected, report)["failures"])
    coverage = refresh.inventory_coverage_error(report["queries"]["inventory_generation_fingerprints"])
    if coverage:
        failures.append(coverage)
    try:
        refresh.require_lifecycle_schema_contract(report)
    except refresh.GlobalStageError as exc:
        failures.append(str(exc))
    absolute = refresh.verify_absolute_validation_quality(report)
    verdict = {
        "status": "failed" if failures else "passed",
        "path": refresh._relative_to_run(output, run_dir),
        "sha256": refresh.sha256_file(output),
        "log": refresh._relative_to_run(log, run_dir),
        "failures": failures,
    }
    return verdict, {
        **{key: verdict[key] for key in ("path", "sha256", "log")}, "rc": rc,
        "query_execution_ok": report.get("ok") is True,
        "quality_no_regression": not failures, "quality_failures": failures,
        "absolute_quality_ok": absolute["ok"], "absolute_quality_failures": absolute["failures"],
        "readback_ok": coverage is None, "failed_readback_sources": [],
    }


def settle(run_dir, manifest, env_file, owner_check):
    """Pay this batch's debt once, after its last load and before its result."""
    import cre_checkpoint_refresh as refresh

    state = manifest["pipeline"]
    if "batch_audit" not in state:
        return
    owner_check()
    verdict, manifest["validation"] = _audit(run_dir, manifest, env_file, AUDIT_NAME, run_dir, manifest)
    state["batch_audit"] = {**verdict, "commit_sequence": state["commit_sequence"]}
    refresh.save_manifest(run_dir, manifest)
    publish_record(manifest["preflight"]["shared_lock"], refresh.PENDING_BATCH_AUDIT, None, owner_check)
    if verdict["status"] != "passed":
        raise refresh.GlobalStageError("full batch audit failed")


def settle_stopped_batch(run_dir, manifest, env_file, owner_check):
    """Before any other write, run the full audit a stopped batch still owes.

    A completed audit pays the debt whether it passes or fails, as a failed
    audit always has: this run stops and the next one starts from a new report.
    """
    import cre_checkpoint_refresh as refresh

    lock_path = manifest["preflight"]["shared_lock"]
    pending = read_pending(lock_path)
    if pending is None:
        return
    owner_check()
    if pending["targetSha256"] != refresh.manifest_database_target_sha256(manifest):
        raise refresh.GlobalStageError("a stopped batch owes a full audit of another database target")
    verdict, _ = _audit(run_dir, manifest, env_file, "stopped-batch-audit", Path(pending["runDirectory"]), None)
    manifest["preflight"]["stopped_batch_audit"] = {**verdict, "run_id": pending["runId"]}
    refresh.save_manifest(run_dir, manifest)
    publish_record(lock_path, refresh.PENDING_BATCH_AUDIT, None, owner_check)
    if verdict["status"] != "passed":
        raise refresh.GlobalStageError(f"stopped batch {pending['runId']} failed its full audit")


def batch_load_report(report, sources):
    """Tell a batch load's own brokerage report from a full one; refuse a wrong scope."""
    if report.get("validation_profile") != BROKERAGE_PROFILE:
        return False
    require_brokerage_validation_report(report, brokerage_for(sources))
    return True


def passed_audit(run_dir, child):
    """Return the full report that covers every load of this batch, or refuse."""
    from cre_series_status import _contained_path, _read_regular_file

    pipeline = child["pipeline"]
    audit = pipeline.get("batch_audit")
    if (not isinstance(audit, dict) or audit.get("status") != "passed"
            or audit.get("failures") != [] or audit.get("path") != f"{AUDIT_NAME}.json"
            or type(audit.get("commit_sequence")) is not int
            or audit["commit_sequence"] != pipeline.get("commit_sequence")):
        raise ValueError("the batch has no passed full audit")
    if _contained_path(run_dir, audit["path"]) is None:
        raise ValueError("the batch full audit is outside its run")
    raw = _read_regular_file(Path(run_dir) / audit["path"], limit=32 * 1024 * 1024)
    if hashlib.sha256(raw).hexdigest() != audit.get("sha256"):
        raise ValueError("the batch full audit changed")
    report = json.loads(raw)
    if report.get("validation_profile") != FULL_VALIDATION_PROFILE:
        raise ValueError("the batch audit is not a full audit")
    require_full_validation_report(report)
    audited = datetime.fromisoformat(report["generated_at"])
    if (report.get("ok") is not True
            or any(datetime.fromisoformat(unit["finished_at"]) > audited for unit in pipeline["units"])
            or (child.get("finished_at") is not None and audited > datetime.fromisoformat(child["finished_at"]))):
        raise ValueError("the batch full audit does not follow every load")
    return report
