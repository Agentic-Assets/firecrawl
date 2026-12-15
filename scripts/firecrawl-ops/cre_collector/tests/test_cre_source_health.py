"""Pure, no-network contracts for the producer freshness receipt."""

from __future__ import annotations

import hashlib
import json
import multiprocessing
from pathlib import Path

import cre_checkpoint_series as series
import pytest
from reporting import source_health as health
from tests.test_notification_summary import bind_interra_pipeline_proof


def _manifest(
    *,
    state: str,
    updated_at: str,
    checkpoint_run: str | None = None,
    source: str = "cbre",
):
    return {
        "series_id": "series-1",
        "status": "complete"
        if state == "complete"
        else "complete_with_source_failures",
        "updated_at": updated_at,
        "sources": {
            source: {
                "state": state,
                "checkpoint_run": checkpoint_run,
                "attempts": [
                    {
                        "started_at": "2026-08-11T12:00:00+00:00",
                        "finished_at": updated_at,
                    }
                ],
            }
        },
    }


def _write_child(
    series_dir: Path,
    observation_at: str,
    *,
    partial: bool = False,
    source: str = "cbre",
    latest_inventory_at: str | None = None,
    earliest_detail_at: str | None = None,
    latest_detail_at: str | None = None,
    enumerated_at: str | None = None,
    scope_watermark_at: str | None = None,
    queue_health: dict | None = None,
) -> str:
    child_dir = series_dir / "runs" / "child-1"
    child_dir.mkdir(parents=True)
    child = {
        "run_id": "child-1",
        "status": health.TERMINAL_SUCCESS,
        "scope": {
            "kind": "collector_registry_additive_coverage_hold"
            if partial
            else "collector_registry",
            "whole_source_coverage": not partial,
        },
        "sources": {
            source: {
                "artifact": {
                    "sha256": "a" * 64,
                    "staged_unique": 12,
                    "inventory_only": 3,
                },
                "readback": {
                    "earliest_inventory_observed_at": observation_at,
                    "latest_inventory_observed_at": (
                        latest_inventory_at or observation_at
                    ),
                    "earliest_detail_observed_at": (
                        earliest_detail_at or observation_at
                    ),
                    "latest_detail_observed_at": (latest_detail_at or observation_at),
                    "inventory_only": {
                        "latest_enumerated_at": enumerated_at or observation_at,
                        **(
                            {"scope_watermark_at": scope_watermark_at}
                            if scope_watermark_at is not None
                            else {}
                        ),
                    },
                    "queue_health": queue_health,
                },
            }
        },
    }
    (child_dir / "manifest.json").write_text(json.dumps(child), encoding="utf-8")
    return "runs/child-1"


def _hold_canonical_lock(canonical: str, acquired, release) -> None:
    with health._canonical_lock(Path(canonical)):
        acquired.set()
        release.wait(timeout=5)


def _publish_after_lock(series_dir: str, manifest: dict, started, finished) -> None:
    started.set()
    health.publish_series_health(Path(series_dir), manifest)
    finished.set()


def test_interra_pipeline_partial_attempt_counts_no_whole_source_success():
    source = "interra-realty"
    start, observed, finish = (
        f"2026-08-11T12:00:0{second}+00:00" for second in (1, 2, 3)
    )
    child = {
        "run_id": "2026-08-11T120001Z",
        "status": "failed",
        "collector_git_sha": "a" * 40,
        "collector_git_dirty": False,
        "started_at": start,
        "finished_at": finish,
        "preflight": {"database_target": {"algorithm": "sha256", "value": "b" * 64}},
        "config": {
            "pipeline": True, "sources": [source, "svn"], "transactions": ["sale", "lease"],
            "max_items": 0, "mark_missing": False, "additive": True, "status_activation": False,
        },
        "sources": {source: {
            "state": "ingested", "artifact": {"staged_unique": 3, "sha256": "c" * 64},
            "ingest": {"rc": 0}, "readback": {"ok": True},
        }},
        "pipeline": {
            "source_results": {source: {"state": "verified"}},
            "units": [{"unit_id": "unit-0001", "sources": [source]}],
        },
    }
    bind_interra_pipeline_proof(child)
    result = child["pipeline"]["source_results"][source]
    checkpoint = {"state": "qualified_partial_subset", "pipeline_result": dict(result)}

    assert health._publication_status(
        checkpoint, child, observed, computed_at=finish, source_key=source
    ) == "partial"
    assert health._successful_values(source, checkpoint, child, observed, computed_at=finish) is None

    checkpoint["pipeline_result"]["held_count"] = 2
    assert health._publication_status(
        checkpoint, child, observed, computed_at=finish, source_key=source
    ) == "unknown"


@pytest.mark.parametrize("case", ["partial", "clean", "missing_witness", "changed_peer_audit"])
def test_whole_peer_uses_qualified_interra_witness(tmp_path, monkeypatch, case):
    from tests.test_pipeline_configuration import (
        PARENT_ATTEMPTS,
        PARENT_END,
        PARENT_START,
        RUN_ID,
        qualified_child,
    )

    source, peer = "interra-realty", "cbre"
    relative = f"runs/{RUN_ID}"
    root = tmp_path / relative
    child = qualified_child(root)
    target = {"algorithm": "sha256", "value": "b" * 64}
    clean = case == "clean"
    child_status = "additive_scope_complete_current_inventory" if clean else "qualified_partial_subset"
    child.update(
        status=child_status, collector_git_sha="a" * 40, collector_git_dirty=False,
        preflight={"database_target": target},
        config={"pipeline": True, "sources": [source, peer], "transactions": ["sale", "lease"]},
    )
    child["sources"][peer].update(state="ingested", gate={"verdict": "ok"})
    child["sources"][source] = {
        "state": "ingested", "artifact": {"sha256": "e" * 64, "staged_unique": 3},
        "ingest": {"rc": 0}, "readback": {"ok": True},
    }
    pipeline = child["pipeline"]
    pipeline["status"] = "complete" if clean else "partial"
    pipeline["source_results"][source] = {"state": "verified"}
    pipeline["units"].insert(0, {"unit_id": "unit-0002", "sources": [source]})
    bind_interra_pipeline_proof(child, held=() if clean else ("101",))
    parent = {
        "series_id": "series-1", "status": "complete" if clean else child_status,
        "started_at": PARENT_START, "finished_at": PARENT_END, "updated_at": PARENT_END,
        "collector_git_sha": child["collector_git_sha"], "database_target": target, "config": child["config"],
        "sources": {key: {
            "state": "qualified_partial_subset" if key == source and not clean else "complete",
            "checkpoint_status": child_status, "checkpoint_run": relative, "attempts": PARENT_ATTEMPTS,
            "pipeline_result": result,
        } for key, result in pipeline["source_results"].items()},
    }
    original_qualify = series.pipeline_source_qualified
    checked = []

    def qualify(manifest, key, **scope):
        checked.append(key)
        if key == source:
            return case != "missing_witness"
        return original_qualify(manifest, key, **scope)

    monkeypatch.setattr(series, "pipeline_source_qualified", qualify)
    if case == "changed_peer_audit":
        path = root / pipeline["source_results"][peer]["validation_path"]
        path.write_bytes(path.read_bytes() + b"\n")
    (root / "manifest.json").write_text(json.dumps(child))
    receipt = health.build_receipt(tmp_path, parent)["sources"][peer]

    assert source in checked
    if case in {"partial", "clean"}:
        assert receipt["publicationStatus"] == "complete"
        assert receipt["lastSuccessfulObservationAt"] == "2026-10-15T12:00:15Z"
    else:
        assert receipt["publicationStatus"] == "unknown"
        assert receipt["lastSuccessfulObservationAt"] is None


def test_current_cache_cannot_make_august_observation_fresh(tmp_path):
    run = _write_child(tmp_path, "2026-08-11T12:30:00+00:00")
    receipt = health.build_receipt(
        tmp_path,
        _manifest(
            state="complete", updated_at="2026-09-08T12:30:00+00:00", checkpoint_run=run
        ),
    )

    source = receipt["sources"]["cbre"]
    assert source["state"] == "stale"
    assert source["lastSuccessfulObservationAt"] == "2026-08-11T12:30:00+00:00"
    assert source["sourceVintage"] == "2026-08-11"
    assert source["producerComputedAt"] == "2026-09-08T12:30:00+00:00"
    assert source["publishedAt"] is None


def test_missing_observation_is_unknown(tmp_path):
    receipt = health.build_receipt(
        tmp_path,
        _manifest(state="complete", updated_at="2026-09-08T12:30:00+00:00"),
    )

    assert receipt["sources"]["cbre"]["state"] == "unknown"


def test_failed_attempt_preserves_last_good_inventory_and_marks_failure(tmp_path):
    previous = {
        "sources": {
            "cbre": {
                "lastSuccessfulObservationAt": "2026-09-07T12:30:00+00:00",
                "collectedAt": "2026-09-07T12:30:00+00:00",
                "sourceVintage": None,
                "completeness": {"runId": "good", "observedCount": 15},
            }
        }
    }
    receipt = health.build_receipt(
        tmp_path,
        _manifest(state="failed_source", updated_at="2026-09-08T12:30:00+00:00"),
        previous=previous,
    )

    source = receipt["sources"]["cbre"]
    assert source["state"] == "fresh"
    assert source["attemptStatus"] == "failed"
    assert source["publicationStatus"] == "failed"
    assert source["completeness"]["runId"] == "good"
    assert source["completeness"]["observedCount"] == 15


def test_partial_success_is_explicit_and_replay_is_idempotent(tmp_path):
    run = _write_child(tmp_path, "2026-09-08T12:00:00+00:00", partial=True)
    manifest = _manifest(
        state="complete",
        updated_at="2026-09-08T12:30:00+00:00",
        checkpoint_run=run,
    )
    first = health.build_receipt(tmp_path, manifest)
    second = health.build_receipt(tmp_path, manifest, previous=first)

    assert first == second
    assert first["sources"]["cbre"]["publicationStatus"] == "partial"
    assert first["sources"]["cbre"]["lastAttemptObservationAt"] == (
        "2026-09-08T12:00:00+00:00"
    )
    assert first["sources"]["cbre"]["lastSuccessfulObservationAt"] is None
    assert first["sources"]["cbre"]["completeness"] is None


def test_queue_snapshot_separates_retryable_and_dead_letter_work():
    result = health.summarize_queue_rows(
        [
            {"source_key": "cbre", "attempts": 0},
            {"source_key": "cbre", "attempts": 2, "failure_class": "transient"},
            {"source_key": "cbre", "attempts": 5, "failure_class": "deterministic"},
        ]
    )

    assert result["cbre"] == {
        "backlogCount": 3,
        "retryCount": 2,
        "deadLetterCount": 1,
        "deterministicFailureCount": 1,
        "transientFailureCount": 1,
        "unclassifiedFailureCount": 0,
    }


def test_validated_child_queue_health_is_published(tmp_path):
    run = _write_child(
        tmp_path,
        "2026-09-08T12:00:00+00:00",
        queue_health={
            "source_key": "cbre",
            "backlog_count": "4",
            "retry_count": "3",
            "dead_letter_count": "1",
            "deterministic_failure_count": "0",
            "transient_failure_count": "0",
            "unclassified_failure_count": "2",
        },
    )
    receipt = health.build_receipt(
        tmp_path,
        _manifest(
            state="complete",
            updated_at="2026-09-08T12:30:00+00:00",
            checkpoint_run=run,
        ),
    )

    source = receipt["sources"]["cbre"]
    assert source["backlogCount"] == 4
    assert source["retryCount"] == 3
    assert source["deadLetterCount"] == 1
    assert source["unclassifiedFailureCount"] == 2

    path = tmp_path / run / "manifest.json"
    child = json.loads(path.read_text())
    child["sources"]["cbre"]["readback"]["queue_health"]["ownership_conflict_count"] = "1"
    path.write_text(json.dumps(child))
    updated = health.build_receipt(
        tmp_path,
        _manifest(state="complete", updated_at="2026-09-08T12:31:00+00:00", checkpoint_run=run),
        previous=receipt,
    )
    assert updated["sources"]["cbre"]["deadLetterCount"] is None


def test_success_without_observation_does_not_erase_prior_success(tmp_path):
    run = _write_child(tmp_path, "not-a-timestamp")
    previous = {
        "sources": {
            "cbre": {
                "lastSuccessfulObservationAt": "2026-09-07T12:30:00+00:00",
                "collectedAt": "2026-09-07T12:30:00+00:00",
            }
        }
    }
    receipt = health.build_receipt(
        tmp_path,
        _manifest(
            state="complete",
            updated_at="2026-09-08T12:30:00+00:00",
            checkpoint_run=run,
        ),
        previous=previous,
    )

    source = receipt["sources"]["cbre"]
    assert source["lastSuccessfulObservationAt"] == "2026-09-07T12:30:00+00:00"
    assert source["publicationStatus"] == "unknown"


def test_unreadable_canonical_receipt_is_not_overwritten(tmp_path):
    series_dir = tmp_path / "series-1"
    series_dir.mkdir()
    canonical = tmp_path / "producer-source-health.json"
    canonical.write_text("not json", encoding="utf-8")

    health.publish_series_health(
        series_dir,
        _manifest(
            state="failed_source",
            updated_at="2026-09-08T12:30:00+00:00",
        ),
    )

    assert canonical.read_text(encoding="utf-8") == "not json"
    assert (series_dir / "source-health.json").is_file()
    publication = json.loads(
        (series_dir / "source-health-publication.json").read_text(encoding="utf-8")
    )
    assert publication["status"] == "degraded"
    assert publication["reason"] == "canonical_receipt_invalid"


def test_pending_source_does_not_erase_prior_attempt_or_publication(tmp_path):
    previous = {
        "sources": {
            "cbre": {
                "sourceId": "cbre",
                "lastAttemptAt": "2026-09-07T12:30:00+00:00",
                "lastSuccessfulObservationAt": "2026-09-07T12:30:00+00:00",
                "collectedAt": "2026-09-07T12:30:00+00:00",
                "attemptStatus": "succeeded",
                "publicationStatus": "complete",
            }
        }
    }
    receipt = health.build_receipt(
        tmp_path,
        _manifest(state="pending", updated_at="2026-09-08T12:30:00+00:00"),
        previous=previous,
    )

    source = receipt["sources"]["cbre"]
    assert source["lastAttemptAt"] == "2026-09-07T12:30:00+00:00"
    assert source["attemptStatus"] == "succeeded"
    assert source["publicationStatus"] == "complete"


def test_partial_success_preserves_prior_complete_observation_and_completeness(
    tmp_path,
):
    run = _write_child(tmp_path, "2026-09-08T12:00:00+00:00", partial=True)
    previous = {
        "producerComputedAt": "2026-09-07T12:30:00+00:00",
        "sources": {
            "cbre": {
                "lastAttemptAt": "2026-09-07T12:30:00+00:00",
                "lastSuccessfulObservationAt": "2026-09-07T12:00:00+00:00",
                "collectedAt": "2026-09-07T12:00:00+00:00",
                "attemptStatus": "succeeded",
                "publicationStatus": "complete",
                "completeness": {"runId": "complete-run", "observedCount": 20},
            }
        },
    }

    receipt = health.build_receipt(
        tmp_path,
        _manifest(
            state="complete",
            updated_at="2026-09-08T12:30:00+00:00",
            checkpoint_run=run,
        ),
        previous=previous,
    )

    source = receipt["sources"]["cbre"]
    assert source["lastSuccessfulObservationAt"] == "2026-09-07T12:00:00+00:00"
    assert source["completeness"]["runId"] == "complete-run"
    assert source["completeness"]["observedCount"] == 20
    assert source["lastAttemptObservationAt"] == "2026-09-08T12:00:00+00:00"
    assert source["publicationStatus"] == "partial"


@pytest.mark.parametrize("fault", [None, "missing_parent", "missing_child", "missing_held_pair",
                                   "freshness", "fingerprint", "unknown_commit",
                                   "current_inventory_admission", "baseline_coverage_hold"])
def test_complete_pipeline_peer_advances_after_buildout_identity_hold(tmp_path, fault):
    from cre_validate import FULL_VALIDATION_PROFILE, QUERIES, VALIDATION_AUDIT_SCOPES
    from source_fields.buildout_partial_receipt import _binding

    held_source, peer = "gibson-commercial", "savills"
    generation = "2026-09-08T120000Z"
    started = "2026-09-08T12:00:00Z"
    observed = "2026-09-08T12:04:00Z"
    finished = "2026-09-08T12:10:00Z"
    prior = "2026-09-07T12:00:00Z"
    sha = "c" * 40
    target = {"algorithm": "sha256", "value": "d" * 64}
    config = {
        "sources": [held_source, peer], "pipeline": True, "max_items": 0,
        "transactions": ["sale", "lease"], "additive": True, "mark_missing": False, "status_activation": False,
    }
    relative = f"runs/{generation}"
    unit_id = "unit-0002"
    report_path = f"pipeline/{unit_id}/validation.json"
    path = tmp_path / relative / report_path
    path.parent.mkdir(parents=True)
    generation_row = {
        "source_key": peer, "generation_id": generation, "evidence_class": "strict_detail",
        "active": "12", "persisted_inventory_observed": "12",
        "earliest_inventory_observed_at": observed, "latest_inventory_observed_at": observed,
        "earliest_detail_observed_at": observed, "latest_detail_observed_at": observed,
    }
    fingerprint = {
        "sourceId": peer, "publicationStatus": "complete", "rowCount": 16,
        "maxRowUpdatedAt": observed, "maxObservationAt": observed,
    }
    peer_checkpoint = {
        "state": "ingested", "artifact": {"sha256": "a" * 64, "bytes": 1200, "staged_unique": 12, "inventory_only": 0},
        "gate": {"verdict": "ok"},
        "readback": {
            **generation_row, "ok": True, "expected_staged_unique": 12, "latest_inventory_batch_active": 12,
            "inventory_fingerprint": fingerprint,
        },
    }
    if fault == "current_inventory_admission":
        peer_checkpoint["gate"]["verdict"] = "ok_additive_current_inventory"
    elif fault == "baseline_coverage_hold":
        peer_checkpoint["gate"]["verdict"] = "ok_additive_coverage_hold"
    report = {
        "ok": True, "generated_at": "2026-09-08T12:08:00Z", "validation_profile": FULL_VALIDATION_PROFILE,
        "audit_scope": VALIDATION_AUDIT_SCOPES[FULL_VALIDATION_PROFILE],
        "queries": {name: [] for name in QUERIES}, "historical_primary_child_conflicts": [],
    }
    report["queries"].update(
        freshness_generations=[dict(generation_row)],
        inventory_generation_fingerprints=[{
            "source_key": peer, "row_count": "16", "max_row_updated_at": observed, "max_observation_at": observed,
        }],
    )
    if fault == "freshness":
        report["queries"]["freshness_generations"][0]["active"] = "11"
    if fault == "fingerprint":
        report["queries"]["inventory_generation_fingerprints"][0]["row_count"] = "15"
    report_bytes = json.dumps(report).encode()
    path.write_bytes(report_bytes)
    report_hash = hashlib.sha256(report_bytes).hexdigest()
    peer_result = {
        "state": "verified", "unit_id": unit_id, "validation_path": report_path, "validation_sha256": report_hash,
        "readback_ok": True, "generation_id": generation, "artifact_sha256": "a" * 64,
    }
    unit = {
        "unit_id": unit_id, "sources": [peer], "state": "verified", "started_at": observed,
        "finished_at": "2026-09-08T12:09:00Z", "validation_path": report_path, "validation_sha256": report_hash,
        "validation": {
            "path": report_path, "rc": 0, "query_execution_ok": True, "quality_no_regression": True,
            "quality_failures": [], "readback_ok": True, "failed_readback_sources": [],
            "absolute_quality_ok": True, "absolute_quality_failures": [],
        },
    }
    scope = {
        "source_key": held_source, "generation_id": generation, "artifact_sha256": "b" * 64,
        "database_target_sha256": target["value"], "collector_git_sha": sha, "staged_external_ids": ["101", "102"],
    }
    attempt = "e" * 32
    job = _binding(scope, attempt)[-1]
    partition = {
        **{key: value for key, value in scope.items() if key != "staged_external_ids"},
        "schema": "buildout-partition-v1", "outcome": "exact_commit", "whole_source_coverage": False,
        "attempt_id": attempt, "job_id": job, "held_count": 1, "held_external_ids": ["101"],
        "emitted_count": 1, "emitted_external_ids": ["102"], "staged_count": 2,
        "sale_count": 1, "lease_count": 0, "both_count": 0,
    }
    held_result = {
        "state": "verified", "qualification": "qualified_partial_subset", "partial": True,
        "whole_source_coverage": False, "emitted_count": 1, "held_count": 1,
    }
    child = {
        "run_id": generation, "started_at": started, "finished_at": finished, "status": "qualified_partial_subset",
        "collector_git_sha": sha, "collector_git_dirty": False, "preflight": {"database_target": target},
        "scope": {"kind": "collector_registry_verified_subset", "whole_source_coverage": False}, "config": config,
        "pipeline": {"status": "partial", "units": [unit], "source_results": {peer: peer_result, held_source: held_result}},
        "sources": {
            peer: peer_checkpoint,
            held_source: {
                "state": "ingested", "artifact": {"sha256": scope["artifact_sha256"], "staged_unique": 2},
                "readback": {
                    "ok": True, "kind": "buildout_identity_partial", "whole_source_coverage": False,
                    "generation_id": generation, "buildout_partition_proof": partition, "expected_staged_unique": 1,
                    "earliest_inventory_observed_at": observed, "latest_inventory_observed_at": observed,
                },
                "ingest": {
                    "attempt_id": attempt, "buildout_partial_attempt": attempt, "buildout_partial_job_id": job,
                    "buildout_observation": {"scope": scope}, "buildout_partial_readback": partition,
                    "buildout_observation_readback": {
                        "source": held_source, "generation": generation, "artifact_sha256": scope["artifact_sha256"],
                        "identity_held": 1, "held_external_ids": ["101"], "disappeared": 0,
                    },
                },
            },
        },
    }
    parent = {
        "series_id": "series-1", "status": child["status"], "started_at": started, "finished_at": finished,
        "updated_at": finished, "collector_git_sha": sha, "database_target": target, "config": config,
        "sources": {
            source: {
                "state": state, "checkpoint_run": relative, "checkpoint_status": child["status"],
                "pipeline_result": result, "attempts": [{"started_at": started, "finished_at": finished}],
            }
            for source, state, result in (
                (held_source, "qualified_partial_subset", held_result), (peer, "complete", peer_result)
            )
        },
    }
    if fault == "missing_parent":
        parent["sources"][peer].pop("pipeline_result")
    if fault == "missing_child":
        child["pipeline"]["source_results"].pop(peer)
    if fault == "missing_held_pair":
        child["pipeline"]["source_results"].pop(held_source)
        parent["sources"][held_source].pop("pipeline_result")
    if fault == "unknown_commit":
        child["pipeline"]["commit_outcome_unknown"] = True
    (tmp_path / relative / "manifest.json").write_text(json.dumps(child), encoding="utf-8")
    previous = {"sources": {source: {"lastSuccessfulObservationAt": prior} for source in config["sources"]}}
    sources = health.build_receipt(tmp_path, parent, previous=previous)["sources"]

    assert sources[held_source]["lastSuccessfulObservationAt"] == prior
    assert sources[held_source]["publicationStatus"] == ("unknown" if fault == "missing_held_pair" else "partial")
    if fault is None or fault == "missing_held_pair":
        assert sources[peer]["publicationStatus"] == "complete"
        assert sources[peer]["lastSuccessfulObservationAt"] == observed
        assert sources[peer]["completeness"]["coverageScope"] == "collector_registry"
    else:
        assert sources[peer]["publicationStatus"] == "unknown"
        assert sources[peer]["lastSuccessfulObservationAt"] == prior


def test_whole_source_observation_uses_earliest_required_watermark(tmp_path):
    run = _write_child(
        tmp_path,
        "2026-09-08T12:04:00+00:00",
        latest_inventory_at="2026-09-08T12:09:00+00:00",
        earliest_detail_at="2026-09-08T12:02:00+00:00",
        latest_detail_at="2026-09-08T12:10:00+00:00",
        enumerated_at="2026-09-08T12:08:00+00:00",
        scope_watermark_at="2026-09-08T12:01:00+00:00",
    )

    receipt = health.build_receipt(
        tmp_path,
        _manifest(
            state="complete",
            updated_at="2026-09-08T12:30:00+00:00",
            checkpoint_run=run,
        ),
    )

    source = receipt["sources"]["cbre"]
    assert source["lastSuccessfulObservationAt"] == "2026-09-08T12:01:00+00:00"
    assert source["lastAttemptObservationAt"] == "2026-09-08T12:01:00+00:00"


def test_future_observation_beyond_five_minute_skew_is_unknown(tmp_path):
    run = _write_child(tmp_path, "2026-09-08T12:05:01+00:00")

    receipt = health.build_receipt(
        tmp_path,
        _manifest(
            state="complete",
            updated_at="2026-09-08T12:00:00+00:00",
            checkpoint_run=run,
        ),
    )

    source = receipt["sources"]["cbre"]
    assert source["state"] == "unknown"
    assert source["publicationStatus"] == "unknown"
    assert source["lastSuccessfulObservationAt"] is None
    assert source["lastAttemptObservationAt"] is None


def test_out_of_order_success_cannot_move_canonical_source_backward(tmp_path):
    newer_dir = tmp_path / "series-newer"
    older_dir = tmp_path / "series-older"
    newer_dir.mkdir()
    older_dir.mkdir()
    newer_run = _write_child(newer_dir, "2026-09-08T12:00:00+00:00")
    older_run = _write_child(older_dir, "2026-09-01T12:00:00+00:00")
    health.publish_series_health(
        newer_dir,
        _manifest(
            state="complete",
            updated_at="2026-09-08T12:30:00+00:00",
            checkpoint_run=newer_run,
        ),
    )

    health.publish_series_health(
        older_dir,
        _manifest(
            state="complete",
            updated_at="2026-09-01T12:30:00+00:00",
            checkpoint_run=older_run,
        ),
    )

    canonical = json.loads(
        (tmp_path / "producer-source-health.json").read_text(encoding="utf-8")
    )
    source = canonical["sources"]["cbre"]
    assert source["lastSuccessfulObservationAt"] == "2026-09-08T12:00:00+00:00"
    assert source["lastAttemptAt"] == "2026-09-08T12:30:00+00:00"
    assert source["publicationStatus"] == "complete"


def test_schema_invalid_prior_is_preserved_and_never_copied_to_series(tmp_path):
    series_dir = tmp_path / "series-1"
    series_dir.mkdir()
    canonical = tmp_path / "producer-source-health.json"
    invalid = {
        "contractVersion": health.CONTRACT_VERSION,
        "producerId": health.PRODUCER_ID,
        "producerComputedAt": "2026-09-07T12:30:00+00:00",
        "seriesId": "old",
        "seriesStatus": "complete",
        "sources": {
            "cbre": {
                "sourceId": "cbre",
                "secretToken": "super-secret-value",
            }
        },
    }
    canonical.write_text(json.dumps(invalid), encoding="utf-8")

    health.publish_series_health(
        series_dir,
        _manifest(
            state="failed_source",
            updated_at="2026-09-08T12:30:00+00:00",
        ),
    )

    assert json.loads(canonical.read_text(encoding="utf-8")) == invalid
    series_output = (series_dir / "source-health.json").read_text(encoding="utf-8")
    publication_output = (series_dir / "source-health-publication.json").read_text(
        encoding="utf-8"
    )
    assert "super-secret-value" not in series_output
    assert "super-secret-value" not in publication_output
    assert json.loads(publication_output)["reason"] == "canonical_receipt_invalid"


def test_atomic_write_refuses_a_preexisting_temp_symlink(tmp_path, monkeypatch):
    output = tmp_path / "health.json"
    target = tmp_path / "do-not-touch.json"
    target.write_text("protected", encoding="utf-8")
    monkeypatch.setattr(health.time, "time_ns", lambda: 123)
    temporary = output.with_name(
        f".{output.name}.{health.os.getpid()}.123.tmp"
    )
    temporary.symlink_to(target)

    try:
        health._atomic_write(output, {"status": "ok"})
    except FileExistsError:
        pass
    else:  # pragma: no cover - the exclusive create must reject this path
        raise AssertionError("preexisting temp symlink was accepted")

    assert target.read_text(encoding="utf-8") == "protected"
    assert not output.exists()


def test_receipt_output_failure_does_not_abort_manifest_save(
    tmp_path, monkeypatch, capsys
):
    secret = "postgres://user:secret@example.invalid/db"

    def fail_publication(*_args, **_kwargs):
        raise OSError(secret)

    monkeypatch.setattr(series, "publish_series_health", fail_publication)
    manifest = _manifest(state="failed_source", updated_at="2026-09-08T12:30:00+00:00")

    series.save_manifest(tmp_path, manifest)

    saved = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    assert saved["series_id"] == "series-1"
    captured = capsys.readouterr()
    assert "producer source-health publication failed (OSError)" in captured.err
    assert secret not in captured.err


def test_canonical_publication_lock_serializes_two_processes(tmp_path):
    context = multiprocessing.get_context("fork")
    acquired = context.Event()
    release = context.Event()
    started = context.Event()
    finished = context.Event()
    canonical = tmp_path / "producer-source-health.json"
    series_dir = tmp_path / "series-1"
    series_dir.mkdir()
    manifest = _manifest(state="failed_source", updated_at="2026-09-08T12:30:00+00:00")
    holder = context.Process(
        target=_hold_canonical_lock,
        args=(str(canonical), acquired, release),
    )
    publisher = context.Process(
        target=_publish_after_lock,
        args=(str(series_dir), manifest, started, finished),
    )

    holder.start()
    assert acquired.wait(timeout=2)
    publisher.start()
    assert started.wait(timeout=2)
    assert not finished.wait(timeout=0.2)
    release.set()
    holder.join(timeout=3)
    publisher.join(timeout=3)

    assert holder.exitcode == 0
    assert publisher.exitcode == 0
    assert finished.is_set()
    assert canonical.is_file()
