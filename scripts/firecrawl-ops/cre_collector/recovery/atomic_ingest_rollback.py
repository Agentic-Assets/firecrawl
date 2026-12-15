"""Verify a settled ordinary ingest rollback before peers may continue."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from cre_image_transition_log import _unique_object, artifact_binding, valid_binding
from cre_series_status import _read_regular_file
from cre_validate import FULL_VALIDATION_PROFILE, VALIDATION_AUDIT_SCOPES


def fenced_counts(report, source, generation, artifact_probe):
    """Validate the target/attempt-bound lock-first footprint, or return None."""
    if not isinstance(artifact_probe, dict) or report.get("atomic_settlement_probe") != {
            **artifact_probe, "source": source, "generation_id": generation}:
        return None
    fenced = report.get("queries", {}).get("atomic_settlement")
    if (not isinstance(fenced, list) or len(fenced) != 1 or not isinstance(fenced[0], dict)
            or set(fenced[0]) != {"matching_jobs", "matching_generations"}):
        return None
    values = []
    for key in ("matching_jobs", "matching_generations"):
        value = fenced[0][key]
        if isinstance(value, bool) or not (isinstance(value, int) and value >= 0
                or isinstance(value, str) and value.isdecimal()):
            return None
        values.append(int(value))
    return tuple(values)


def eligible(manifest, source):
    """Only regular atomic writers; special partial writers keep their fences."""
    import cre_checkpoint_refresh as refresh

    if source not in refresh.SOURCE_KEYS or source in {
        "pyramid-brokerage", "transwestern", "jll", "colliers-main"
    }:
        return False
    if any(check(manifest, source) for check in (
        refresh.jll_partial_candidate, refresh.franklin_partial_candidate,
        refresh.colliers_partial_candidate, refresh.lyon_partial_candidate,
        refresh.nai_post_partial_candidate,
    )):
        return False
    return (source == "daum-commercial" or refresh.cushman_partial_candidate(manifest, source)
            or refresh.essex_positive_candidate(manifest, source)
            or not refresh.verified_subset_candidate(manifest, source))


def verified_rollback(run_dir, manifest, source):
    """Recheck the actual artifact, attempt, validation report and zero-write proof."""
    import cre_checkpoint_refresh as refresh

    try:
        if refresh.matthews_partial_candidate(manifest, source):
            checkpoint = manifest["sources"][source]
            return (checkpoint.get("state") == "settled_ingest_failed"
                    and refresh.verified_matthews_partial_rollback(Path(run_dir), manifest))
        if refresh.dealflow_shortfall_candidate(manifest, source):
            from source_fields.cbre_dealflow_checkpoint import verify_rollback
            return verify_rollback(run_dir, manifest)
        if refresh.avison_positive_candidate(manifest, source):
            from avison.partition import SCOPE
            return verified_subset_rollback(run_dir, manifest, source, SCOPE, "positive")
        if not eligible(manifest, source):
            return False
        root = Path(run_dir)
        checkpoint = manifest["sources"][source]
        ingest, recovery = checkpoint["ingest"], checkpoint["ingest_recovery"]
        if (checkpoint.get("state") != "settled_ingest_failed"
                or checkpoint["artifact"].get("path") != f"sources/{source}.json"
                or any(path.is_symlink() for path in (root, root / "sources", root / "logs", root / "recovery"))
                or type(ingest.get("rc")) is not int or ingest["rc"] == 0
                or ingest.get("log") != f"logs/{source}-ingest.log"
                or ingest.get("additive") is not True or ingest.get("mark_missing") is not False
                or ingest.get("status_activation") is not False
                or recovery.get("reason") != "settled_ingest_failure"
                or recovery.get("outcome") != "exact_rollback" or recovery.get("replay_safe") is not True
                or recovery.get("readback_ok") is not False or recovery.get("artifact_run_job_match_ok") is not False
                or type(recovery.get("rc")) is not int or recovery["rc"] != 0
                or recovery.get("subprocess_rc") != ingest["rc"]
                or recovery.get("validation_path") != f"recovery/{source}-validation.json"):
            return False
        binding = artifact_binding(root, manifest, source, ingest["attempt_id"], include_collector_git_sha=True)
        if not valid_binding(binding, require_collector_git_sha=True):
            return False
        if (recovery.get("generation_id") != binding["generation_id"]
                or recovery.get("artifact_run_key_sha256") != hashlib.sha256(binding["artifact_run_key"].encode()).hexdigest()):
            return False
        path = root / recovery["validation_path"]
        if path.is_symlink():
            return False
        raw = _read_regular_file(path, limit=32 * 1024 * 1024)
        if hashlib.sha256(raw).hexdigest() != recovery.get("validation_sha256"):
            return False
        report = json.loads(raw, object_pairs_hook=_unique_object)
        if (not isinstance(report, dict) or report.get("validation_profile") != FULL_VALIDATION_PROFILE
                or report.get("audit_scope") != VALIDATION_AUDIT_SCOPES[FULL_VALIDATION_PROFILE]
                or report.get("artifact_run_probe") != {
                    "database_target_sha256": binding["database_target_sha256"],
                    "artifact_run_key_sha256": recovery["artifact_run_key_sha256"],
                    "attempt_id": binding["attempt_id"],
                }):
            return False
        if fenced_counts(report, source, binding["generation_id"], report["artifact_run_probe"]) != (0, 0):
            return False
        times = [refresh.parse_iso8601(value, field="rollback evidence time") for value in (
            ingest["started_at"], ingest["finished_at"], recovery["probe_started_at"],
            report["generated_at"], recovery["probe_finished_at"])]
        if times != sorted(times):
            return False
        refresh.require_full_validation_report(report)
        if report.get("ok") is not True or not refresh._artifact_run_job_probe_is_exact(report, expected_matching_jobs=0):
            return False
        rows = report["queries"]["freshness_generations"]
        return isinstance(rows, list) and all(
            isinstance(row, dict) and isinstance(row.get("source_key"), str) and row["source_key"]
            and isinstance(row.get("generation_id"), str) and row["generation_id"]
            and (row["source_key"], row["generation_id"]) != (source, binding["generation_id"])
            for row in rows
        )
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, refresh.RefreshError):
        return False


def verified_subset_rollback(run_dir, manifest, source, scope, label):
    """Requalify the coordinator's sealed zero-write proof after a settled error."""
    from cre_checkpoint_refresh import (
        manifest_database_target_sha256,
        subset_ingest_arguments,
    )
    from source_evidence.automatic import _read_private

    try:
        checkpoint = manifest["sources"][source]
        recovery, ingest = checkpoint["ingest_recovery"], checkpoint["ingest"]
        relative = f"recovery/{source}-{label}-settlement.json"
        if (ingest.get("additive") is not True or ingest.get("status_activation") is not False
                or ingest.get("mark_missing") is not False or checkpoint["state"] != "settled_ingest_failed" or recovery.get("validation_path") != relative
                or recovery.get("reason") != "settled_ingest_failure" or recovery.get("outcome") != "exact_rollback"
                or recovery.get("replay_safe") is not True or type(ingest.get("rc")) is not int
                or type(recovery.get("subprocess_rc")) is not int or recovery.get("readback_ok") is not False
                or ingest["rc"] == 0 or ingest["rc"] != recovery.get("subprocess_rc")
                or not ingest.get("finished_at") or ingest.get("attempt_id") != checkpoint.get("subset_ingest_attempt_id")
                or not subset_ingest_arguments(run_dir, manifest, source)):
            return False
        raw = _read_private(run_dir / relative, 16384)
        if len(raw) > 16384 or hashlib.sha256(raw).hexdigest() != recovery.get("validation_sha256"):
            return False
        report = json.loads(raw, object_pairs_hook=_unique_object)
        if not isinstance(report, dict) or report.get("ok") is not False or report.get("whole_source_coverage") is not False:
            return False
        return report == {"kind": scope, "artifact_sha256": checkpoint["artifact"]["sha256"],
            "generation_id": manifest["run_id"], "database_target_sha256": manifest_database_target_sha256(manifest),
            "attempt_id": ingest["attempt_id"], "whole_source_coverage": False, "ok": False, "outcome": "exact_rollback"}
    except (KeyError, TypeError, OSError, ValueError, RuntimeError):
        return False
