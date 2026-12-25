"""Real private-file receipt qualification; no provider or database access."""

import copy
import hashlib
import json
import os
import subprocess
import time
from datetime import datetime, timezone

import cre_notification_summary as summary
import cre_validate
import pytest

SHA = "a" * 40
SOURCE = "svn"
INVOCATION = "b" * 32
CHILD = "c" * 32
SERIES = "2026-10-15T172000Z"
RUN = "2026-10-15T172001Z-123456abcdef"
REFUSED = (
    summary.SummaryUnavailable,
    OSError,
    ValueError,
    KeyError,
    TypeError,
    IndexError,
    summary.safe.StopRefused,
)


def iso(milliseconds):
    return datetime.fromtimestamp(milliseconds / 1000, timezone.utc).isoformat()


@pytest.fixture
def evidence(tmp_path, monkeypatch):
    collector = tmp_path / "collector"
    series = collector / "out/checkpoint-series" / SERIES
    child = series / "runs" / RUN
    for directory in (
        series / ".series-control",
        child / ".series-control",
        child / "sources",
    ):
        directory.mkdir(parents=True, mode=0o700)
        directory.chmod(0o700)
    monkeypatch.setattr(summary, "COLLECTOR", collector)
    now = int(time.time() * 1000)
    admission = now - 20000
    target = {"sha256": "d" * 64}
    files = {
        "parent": series / "manifest.json",
        "control": series / ".series-control" / (INVOCATION + ".json"),
        "child": child / "manifest.json",
        "settlement": child / ".series-control" / (CHILD + ".json"),
        "artifact": child / "sources" / (SOURCE + ".json"),
    }
    inventory = [
        {
            "sourceKey": SOURCE,
            "transactionMode": "sale",
            "transactionType": "Sale/Lease",
            "id": "sale-1",
            "url": "https://example.test/sale-1",
        },
        {
            "sourceKey": SOURCE,
            "transactionMode": "lease",
            "id": "lease-1",
            "url": "https://example.test/lease-1",
        },
        {
            "sourceKey": SOURCE,
            "transactionMode": "sale",
            "id": "both-1",
            "url": "https://example.test/both-1",
        },
        {
            "sourceKey": SOURCE,
            "transactionMode": "lease",
            "id": "both-1",
            "url": "https://example.test/both-1",
        },
    ]
    artifact_value = {
        "runMeta": {
            "mode": "full",
            "transactions": ["sale", "lease"],
            "finishedAt": iso(now - 3000),
            "freshness": {"generationId": RUN},
        },
        "listings": inventory,
        "brokers": [],
    }
    artifact_raw = json.dumps(artifact_value, separators=(",", ":")).encode()
    artifact_sha = hashlib.sha256(artifact_raw).hexdigest()
    values = {
        "parent": {
            "schema_version": 1,
            "series_id": SERIES,
            "status": "complete",
            "error": None,
            "collector_git_sha": SHA,
            "collector_git_dirty": False,
            "started_at": iso(admission),
            "finished_at": iso(now - 1000),
            "config": {"sources": [SOURCE], "transactions": ["sale", "lease"]},
            "database_target": target,
            "latest_invocation_admission": {
                "expected_sha": SHA,
                "windows_admission_unix_ms": admission,
            },
            "latest_invocation_control": {
                "invocation_id": INVOCATION,
                "receipt": f".series-control/{INVOCATION}.json",
            },
            "sources": {
                SOURCE: {
                    "state": "complete",
                    "checkpoint_run": "runs/" + RUN,
                    "checkpoint_status": "supported_scope_complete",
                    "attempts": [{"rc": 0, "series_control_child_id": CHILD}],
                }
            },
        },
        "control": {
            "stop_owner": {
                "schema_version": 1,
                "owner_role": "checkpoint_series_one_shot_cli",
                "invocation_id": INVOCATION,
                "uid": os.geteuid(),
                "series_directory_identity": summary.safe._identity(series.stat()),
                "control_directory_identity": summary.safe._identity(
                    (series / ".series-control").stat()
                ),
            },
            "status": "complete",
            "local_settlement": "confirmed",
            "started_unix_ms": admission + 100,
            "finished_unix_ms": now - 900,
            "last_checkpoint": {
                "run_id": RUN,
                "child_invocation_id": CHILD,
                "pid": 12345,
            },
        },
        "child": {
            "schema_version": 2,
            "run_id": RUN,
            "collector_git_sha": SHA,
            "collector_git_dirty": False,
            "status": "supported_scope_complete",
            "error": None,
            "started_at": iso(admission + 1000),
            "finished_at": iso(now - 2000),
            "config": {"sources": [SOURCE], "transactions": ["sale", "lease"]},
            "preflight": {"database_target": target},
            "validation": {
                "rc": 0,
                "query_execution_ok": True,
                "quality_no_regression": True,
                "readback_ok": True,
                "failed_readback_sources": [],
            },
            "sources": {
                SOURCE: {
                    "state": "ingested",
                    "ingest": {"rc": 0},
                    "artifact": {
                        "path": f"sources/{SOURCE}.json",
                        "sha256": artifact_sha,
                        "bytes": len(artifact_raw),
                        "staged_unique": 3,
                        "inventory_only": 0,
                        "rejected_by_ingest": 0,
                    },
                    "readback": {
                        "ok": True,
                        "expected_staged_unique": 3,
                        "latest_inventory_batch_active": 3,
                        "generation_id": RUN,
                    },
                }
            },
        },
        "settlement": {
            "schema_version": 1,
            "invocation_id": INVOCATION,
            "child_invocation_id": CHILD,
            "run_id": RUN,
            "collector_git_sha": SHA,
            "pid": 12345,
            "guards_stopped": True,
            "nested_cleanup_confirmed": True,
            "terminal_evidence_saved": True,
        },
    }

    def save():
        for name, path in files.items():
            if name == "artifact":
                path.write_bytes(
                    json.dumps(artifact_value, separators=(",", ":")).encode()
                )
            else:
                path.write_text(json.dumps(values[name]))
            path.chmod(0o600)

    save()
    return {
        "series": series,
        "admission": admission,
        "values": values,
        "files": files,
        "artifact": artifact_value,
        "artifact_raw": artifact_raw,
        "artifact_sha": artifact_sha,
        "save": save,
    }


def read(evidence, **changes):
    args = {
        "series_directory": evidence["series"],
        "source": SOURCE,
        "expected_sha": SHA,
        "windows_admission_ms": evidence["admission"],
    }
    args.update(changes)
    return summary.verified_summary(**args)


@pytest.mark.parametrize(
    ("source", "database_held"), [("avison-young", 0), ("avison-young", 2), ("foundry-commercial", 0)]
)
def test_singleton_active_subset_reports_exact_counts_and_separate_holds(evidence, source, database_held):
    from cre_checkpoint_series import _expected_child_config

    foundry = source == "foundry-commercial"
    if foundry:
        from foundry.partition import SCHEMA, SCOPE, VERDICT
    else:
        from avison.partition import SCHEMA, SCOPE, VERDICT
    active = 2 - database_held
    parent, child, control = (evidence["values"][name] for name in ("parent", "child", "control"))
    parent["config"].update(
        sources=[source], page_cap=0, concurrency=1, source_workers=1,
        host_cpu_guard={"max_host_cpu_percent": 80, "sustain_seconds": 10, "sample_seconds": 1},
    )
    if foundry:
        parent["config"]["admit_foundry_first_seen"] = True
    parent["status"] = control["status"] = child["status"] = "qualified_partial_subset"
    entry = parent["sources"].pop(SOURCE)
    parent["sources"][source] = dict(entry, state="qualified_partial_subset", checkpoint_status=child["status"])
    child["config"] = _expected_child_config(source, parent["config"])
    child["scope"] = {"kind": "collector_registry_verified_subset", "whole_source_coverage": False}
    target = {"algorithm": "sha256", "value": "d" * 64}
    parent["database_target"] = child["preflight"]["database_target"] = target
    checkpoint = child["sources"].pop(SOURCE)
    child["sources"][source] = checkpoint
    attempt = "f" * 32
    digest = checkpoint["artifact"]["sha256"]
    checkpoint["artifact"].update(staged_unique=2)
    checkpoint["artifact"]["foundry_active_peers" if foundry else "avison_positive"] = True
    checkpoint["subset_ingest_attempt_id"] = attempt
    checkpoint["ingest"].update(
        attempt_id=attempt, finished_at=child["finished_at"],
        additive=True, mark_missing=False, status_activation=False,
    )
    checkpoint["gate"] = {
        "verdict": VERDICT, "mark_missing_safe": False,
        "current_inventory_proof": {
            "schema": SCHEMA, "scope": SCOPE, "source_key": source, "whole_source_coverage": False,
            "artifact_sha256": digest, "database_target_sha256": target["value"], "generation_id": RUN,
            "candidate_count": 2, "held_count": 3,
        },
    }
    observation = {
        "ok": True, "kind": SCOPE, "whole_source_coverage": False,
        "artifact_sha256": digest, "database_target_sha256": target["value"],
        "generation_id": RUN, "attempt_id": attempt,
        "active_count": active, "sale_count": active, "lease_count": 0, "both_count": 0,
        "held_count": 3, "database_held_count": database_held,
    }
    admission = {"added_count": 1, "topped_up_count": 1} if foundry else {}
    observation.update(admission)
    if foundry:
        checkpoint["gate"]["current_inventory_proof"]["admit_first_seen"] = True
    checkpoint["readback"] = {"ok": True, "kind": SCOPE, "observation": observation}
    report_path = evidence["files"]["child"].parent / "validation.json"
    report_key = "foundry_active_peers_readback" if foundry else "avison_positive_readback"
    report_path.write_text(json.dumps({report_key: observation}), encoding="utf-8")
    report_path.chmod(0o600)
    child["validation"]["path"] = report_path.name
    evidence["save"]()

    result = read(evidence, source=source)
    assert result["verified_listings"] == result["emitted_count"] == active
    assert result["partial"] is True and result["whole_source_coverage"] is False
    assert result["held_count"] == 3 and result["database_held_count"] == database_held
    assert result["transaction_breakdown"] == {
        "sale": active, "lease": 0, "both": 0, "measurement": "database_readback_transaction_types",
    }
    assert {key: value for key, value in result.items() if key in ("added_count", "topped_up_count")} == admission

    observation["added_count" if foundry else "database_held_count"] = 2 if foundry else database_held + 1
    report_path.write_text(json.dumps({report_key: observation}), encoding="utf-8")
    evidence["save"]()
    with pytest.raises(REFUSED):
        read(evidence, source=source)


def bind_staged_breakdown(
    evidence,
    source=SOURCE,
    *,
    sale=2,
    lease=3,
    both=2,
    artifact_bytes=None,
    generation_id=RUN,
):
    artifact = evidence["values"]["child"]["sources"][source]["artifact"]
    artifact["freshness_generation_id"] = generation_id
    artifact["finished_at"] = evidence["artifact"]["runMeta"]["finishedAt"]
    stats = {
        "sale": sale,
        "lease": lease,
        "both": both,
        "measurement": "current_staged_inventory_transaction_types",
        "source_key": source,
        "artifact_sha256": artifact["sha256"],
        "artifact_bytes": artifact_bytes or artifact["bytes"],
        "generation_id": generation_id,
    }
    artifact["transaction_breakdown"] = stats
    if artifact_bytes is not None:
        artifact["bytes"] = artifact_bytes
    evidence["save"]()
    return stats


def pipeline_evidence(evidence, primary_source=SOURCE, second_source="cbre"):
    """Bind two source entries to one child and one verified validation unit."""
    source2 = second_source
    parent = evidence["values"]["parent"]
    child = evidence["values"]["child"]
    if primary_source != SOURCE:
        parent["sources"][primary_source] = parent["sources"].pop(SOURCE)
        child["sources"][primary_source] = child["sources"].pop(SOURCE)
        parent["config"]["sources"] = [primary_source, source2]
        child["config"]["sources"] = [primary_source, source2]
        artifact_path = evidence["files"]["artifact"]
        artifact_path.rename(artifact_path.with_name(f"{primary_source}.json"))
        evidence["files"]["artifact"] = artifact_path.with_name(
            f"{primary_source}.json"
        )
        for listing in evidence["artifact"]["listings"]:
            listing["sourceKey"] = primary_source
        evidence["artifact_raw"] = json.dumps(
            evidence["artifact"], separators=(",", ":")
        ).encode()
        evidence["artifact_sha"] = hashlib.sha256(evidence["artifact_raw"]).hexdigest()
        artifact = child["sources"][primary_source]["artifact"]
        artifact.update(
            path=f"sources/{primary_source}.json",
            sha256=evidence["artifact_sha"],
            bytes=len(evidence["artifact_raw"]),
        )
        (evidence["files"]["artifact"]).write_bytes(evidence["artifact_raw"])
        evidence["files"]["artifact"].chmod(0o600)
    parent["config"].update(
        pipeline=True,
        sources=[primary_source, source2],
        current_inventory_admissions={},
    )
    parent["status"] = "failed"
    if evidence["values"]["control"]["status"] == "complete":
        evidence["values"]["control"]["status"] = "failed"
    parent["sources"][primary_source]["state"] = "complete"
    parent["sources"][primary_source]["pipeline_result"] = {
        "state": "verified",
        "unit_id": "unit-0001",
        "validation_path": "pipeline/unit-0001/validation.json",
        "validation_sha256": "0" * 64,
        "readback_ok": True,
        "generation_id": RUN,
        "artifact_sha256": evidence["artifact_sha"],
    }
    parent["sources"][primary_source]["attempts"][-1]["checkpoint_run"] = "runs/" + RUN
    parent["sources"][source2] = {
        "state": "failed_source",
        "checkpoint_run": "runs/" + RUN,
        "checkpoint_status": child["status"],
        "attempts": [
            {
                "rc": 1,
                "checkpoint_run": "runs/" + RUN,
                "series_control_child_id": CHILD,
            }
        ],
    }
    child["status"] = "failed"
    child["config"].update(
        pipeline=True,
        sources=[primary_source, source2],
        current_inventory_admissions=parent["config"]["current_inventory_admissions"],
    )
    child["sources"][source2] = {"state": "collect_failed"}
    child["pipeline"] = {
        "status": "partial",
        "source_results": {
            primary_source: parent["sources"][primary_source]["pipeline_result"],
            source2: {"state": "failed", "reason": "bounded test fixture"},
        },
        "units": [
            {
                "unit_id": "unit-0001",
                "sources": [primary_source],
                "state": "verified",
                "validation_path": "pipeline/unit-0001/validation.json",
                "validation_sha256": "0" * 64,
            }
        ],
    }
    parent["sources"][primary_source]["checkpoint_status"] = child["status"]
    validation_dir = evidence["series"] / "runs" / RUN / "pipeline" / "unit-0001"
    validation_dir.mkdir(parents=True, mode=0o700)
    validation_dir.chmod(0o700)
    validation_value = {
        "ok": True,
        "validation_profile": cre_validate.FULL_VALIDATION_PROFILE,
        "audit_scope": cre_validate.VALIDATION_AUDIT_SCOPES[
            cre_validate.FULL_VALIDATION_PROFILE
        ],
        "queries": {name: [] for name in cre_validate.QUERIES},
        "historical_primary_child_conflicts": [],
    }
    validation_raw = json.dumps(validation_value, separators=(",", ":")).encode()
    digest = hashlib.sha256(validation_raw).hexdigest()
    child["pipeline"]["units"][0]["validation_sha256"] = digest
    parent["sources"][primary_source]["pipeline_result"]["validation_sha256"] = digest
    child["pipeline"]["source_results"][primary_source]["validation_sha256"] = digest
    (validation_dir / "validation.json").write_bytes(validation_raw)
    (validation_dir / "validation.json").chmod(0o600)
    evidence["save"]()
    return {"source": primary_source, "source2": source2, "parent": parent, "child": child}


def bind_interra_pipeline_proof(child, *, held=("101",)):
    from cre_current_inventory_admission import SCHEMA, SCOPE, configuration

    source = "interra-realty"
    admission = configuration(source)
    child["config"].update(
        additive=True, mark_missing=False, status_activation=False, max_items=0,
        current_inventory_admissions={source: admission},
    )
    checkpoint = child["sources"][source]
    artifact = checkpoint["artifact"]
    target = child["preflight"]["database_target"]["value"]
    unit = child["pipeline"]["units"][0]
    unit_id = unit["unit_id"]
    unit.update(candidate_sources=[source], state="verified")
    unit["aggregate_gate"] = {
        "path": f"pipeline/{unit_id}/aggregate-gate.json",
        "sha256": "e" * 64, "rc": 0, "non_ok_sources": [],
    }
    checkpoint["gate"] = {
        "path": "gates/interra-realty.json", "sha256": "f" * 64,
        "verdict": "ok_additive_current_inventory", "mark_missing_safe": False,
        "current_inventory_proof": {
            "schema": SCHEMA,
            "scope": SCOPE,
            "artifact_sha256": artifact["sha256"],
            "collector_git_sha": child["collector_git_sha"],
            "database_target_sha256": target,
            "source_policy_sha256": admission["source_policy_sha256"],
            "generation_id": child["run_id"],
            "generation_started_at": child["started_at"],
            "emitted_count": artifact["staged_unique"],
        },
    }
    binding = {
        "schema": "interra-identity-partial-v1",
        "generation_id": child["run_id"],
        "artifact_sha256": artifact["sha256"],
        "database_target_sha256": target,
        "attempt_id": "d" * 32,
        "producer_sha": child["collector_git_sha"],
    }
    checkpoint["ingest"].update(
        attempt_id=binding["attempt_id"], interra_identity_binding=binding,
        interra_pipeline_unit_id=unit_id,
    )
    count = artifact["staged_unique"] - len(held)
    proof = {**binding, "outcome": "exact_commit", "staged_count": artifact["staged_unique"],
             "emitted_count": count, "held_external_ids": list(held)}
    checkpoint["readback"].update(
        expected_staged_unique=count, latest_inventory_batch_active=count,
        interra_identity_proof=proof,
    )
    if held:
        checkpoint["readback"].update(kind="interra_identity_partial", whole_source_coverage=False)
        child["pipeline"]["source_results"][source].update(
            qualification="qualified_partial_subset", partial=True, whole_source_coverage=False,
            emitted_count=count, held_count=len(held),
        )
    return proof


def bind_interra_commit_recovery(checkpoint, *, proved=True):
    checkpoint["ingest"].update(rc=9, recovered_from_exact_readback=True)
    checkpoint["ingest_recovery"] = {
        "reason": "settled_ingest_failure",
        "subprocess_rc": 9,
        "rc": 0,
        "artifact_run_job_match_ok": proved,
        "readback_ok": True,
    }


def qualify_pipeline_second_source(evidence, setup):
    """Turn the second fixture source into a peer verified by the same unit."""
    source = setup["source2"]
    parent, child = setup["parent"], setup["child"]
    primary = setup["source"]
    second_artifact_value = copy.deepcopy(evidence["artifact"])
    for listing in second_artifact_value["listings"]:
        listing["sourceKey"] = source
    second_raw = json.dumps(second_artifact_value, separators=(",", ":")).encode()
    second_sha = hashlib.sha256(second_raw).hexdigest()
    second_path = evidence["series"] / "runs" / RUN / "sources" / f"{source}.json"
    second_path.write_bytes(second_raw)
    second_path.chmod(0o600)
    checkpoint = copy.deepcopy(child["sources"][primary])
    checkpoint["artifact"].update(
        path=f"sources/{source}.json",
        sha256=second_sha,
        bytes=len(second_raw),
        freshness_generation_id=RUN,
        finished_at=second_artifact_value["runMeta"]["finishedAt"],
        transaction_breakdown={
            "sale": 2,
            "lease": 3,
            "both": 2,
            "measurement": "current_staged_inventory_transaction_types",
            "source_key": source,
            "artifact_sha256": second_sha,
            "artifact_bytes": len(second_raw),
            "generation_id": RUN,
        },
    )
    checkpoint["readback"]["generation_id"] = RUN
    child["sources"][source] = checkpoint
    child["pipeline"]["units"][0]["sources"].append(source)
    result = copy.deepcopy(parent["sources"][primary]["pipeline_result"])
    result["artifact_sha256"] = second_sha
    child["pipeline"]["source_results"][source] = result
    entry = {
        "state": "complete",
        "checkpoint_run": "runs/" + RUN,
        "checkpoint_status": "supported_scope_complete",
        "pipeline_result": result,
        "attempts": [
            {
                "rc": 0,
                "checkpoint_run": "runs/" + RUN,
                "series_control_child_id": CHILD,
            }
        ],
    }
    parent["sources"][source] = entry
    parent["sources"][primary]["checkpoint_status"] = "supported_scope_complete"
    child["status"] = "supported_scope_complete"
    parent["status"] = "complete"
    if evidence["values"]["control"]["status"] == "failed":
        evidence["values"]["control"]["status"] = "complete"
    child["pipeline"]["status"] = "complete"
    evidence["save"]()
    return second_path


def rewrite_pipeline_validation(evidence, setup, mutate):
    path = evidence["series"] / "runs" / RUN / "pipeline" / "unit-0001" / "validation.json"
    report = json.loads(path.read_text(encoding="utf-8"))
    mutate(report)
    raw = json.dumps(report, separators=(",", ":")).encode()
    path.write_bytes(raw)
    digest = hashlib.sha256(raw).hexdigest()
    unit = setup["child"]["pipeline"]["units"][0]
    unit["validation_sha256"] = digest
    for source in unit["sources"]:
        setup["child"]["pipeline"]["source_results"][source]["validation_sha256"] = digest
        setup["parent"]["sources"][source]["pipeline_result"]["validation_sha256"] = digest
    evidence["save"]()


def read_pipeline(evidence, source_keys=None):
    args = {
        "series_directory": evidence["series"],
        "source_keys": source_keys or [SOURCE, "cbre"],
        "expected_sha": SHA,
        "windows_admission_ms": evidence["admission"],
    }
    return summary.verified_pipeline_summary(**args)


def test_real_private_receipts_prove_only_exact_current_inventory(
    evidence, monkeypatch
):
    def forbidden(*args, **kwargs):
        raise AssertionError("summary must not execute a provider/database command")

    monkeypatch.setattr(subprocess, "run", forbidden)
    manifest = evidence["files"]["child"]
    manifest.write_bytes(manifest.read_bytes().ljust(6_572_037))
    result = read(evidence)
    assert result["verified"] is True
    assert result["verified_listings"] == 3
    assert result["transaction_scope"] == ["sale", "lease"]
    assert result["measurement"] == "generation_exact_current_inventory"
    assert result["invocation_id"] == INVOCATION
    assert result["transaction_breakdown"] == {
        "sale": 2,
        "lease": 3,
        "both": 2,
        "measurement": "current_staged_inventory_transaction_types",
    }
    assert not (
        {"new", "updated", "sale_count", "lease_count", "whole_source_coverage"}
        & result.keys()
    )


def test_large_bound_staging_stats_avoid_reading_artifact_payload(evidence, monkeypatch):
    bind_staged_breakdown(evidence, artifact_bytes=20 * 1024 * 1024)
    original = summary.safe._read_at

    def forbid_artifact_read(descriptor, name, limit=16384):
        if name == f"{SOURCE}.json":
            raise AssertionError("bound staging statistics should not open the payload")
        return original(descriptor, name, limit)

    monkeypatch.setattr(summary.safe, "_read_at", forbid_artifact_read)
    result = read(evidence)
    assert result["verified_listings"] == 3
    assert result["transaction_breakdown"] == {
        "sale": 2,
        "lease": 3,
        "both": 2,
        "measurement": "current_staged_inventory_transaction_types",
    }
    assert result["transaction_breakdown_status"]["basis"] == (
        "artifact_staging_statistics"
    )


@pytest.mark.parametrize(
    ("field", "value", "outer_field"),
    [
        ("source_key", "cbre", None),
        ("artifact_sha256", "f" * 64, None),
        ("artifact_bytes", 999, None),
        ("generation_id", "stale-generation", None),
        ("measurement", "raw_cards", None),
        ("sale", True, None),
        ("both", 4, None),
        ("sale", 1, None),
        ("generation_id", RUN, "freshness_generation_id"),
    ],
)
def test_invalid_staging_stats_omit_breakdown_and_preserve_total(
    evidence, field, value, outer_field
):
    stats = bind_staged_breakdown(evidence)
    if outer_field:
        evidence["values"]["child"]["sources"][SOURCE]["artifact"][
            outer_field
        ] = "stale-generation"
    else:
        stats[field] = value
    evidence["save"]()
    result = read(evidence)
    assert result["verified_listings"] == 3
    assert "transaction_breakdown" not in result
    assert result["transaction_breakdown_status"]["status"] == "unavailable"
    assert result["transaction_breakdown_status"]["reason"] == (
        "staging_stats_invalid"
    )


def test_staging_stats_reject_unknown_fields(evidence):
    stats = bind_staged_breakdown(evidence)
    stats["raw_cards"] = 4
    evidence["save"]()
    result = read(evidence)
    assert result["verified_listings"] == 3
    assert "transaction_breakdown" not in result


def test_all_held_daum_is_reported_failed_not_complete(evidence):
    setup = pipeline_evidence(evidence, second_source="daum-commercial")
    child = evidence["values"]["child"]
    child["sources"]["daum-commercial"] = {
        "state": "gate_blocked", "partial_probe_hold": "all_emitted_target_held"
    }
    child["pipeline"]["source_results"]["daum-commercial"] = {
        "state": "failed", "reason": "all emitted observations held by target checks"
    }
    evidence["save"]()
    result = read_pipeline(evidence, source_keys=[SOURCE, setup["source2"]])
    assert result["complete"] is False
    assert result["failed_source_keys"] == ["daum-commercial"]
    assert "daum-commercial" not in result["qualified_subset_source_keys"]
    assert [row["source_key"] for row in result["per_source_summaries"]] == [SOURCE]


def test_pipeline_reports_only_qualified_source_from_one_shared_child(evidence):
    setup = pipeline_evidence(evidence)
    result = read_pipeline(evidence)
    assert result["verified"] is True
    assert result["complete"] is False
    assert result["selected_source_keys"] == [SOURCE, setup["source2"]]
    assert result["failed_source_keys"] == [setup["source2"]]
    assert result["pending_source_keys"] == []
    assert len(result["per_source_summaries"]) == 1
    row = result["per_source_summaries"][0]
    assert row["source_key"] == SOURCE
    assert row["verified_listings"] == 3
    assert row["transaction_breakdown_status"]["status"] == "verified"
    assert type(row["transaction_breakdown_status"]["elapsed_ms"]) is int
    assert row["transaction_breakdown"] == {
        "sale": 2,
        "lease": 3,
        "both": 2,
        "measurement": "current_staged_inventory_transaction_types",
    }
    assert "verified_listings" not in result
    assert "total_verified_listings" not in result


@pytest.mark.parametrize(
    ("manifest_bytes", "accepted"),
    [(6_572_037, True), (summary.CRE_NOTIFICATION_PIPELINE_CHILD_MANIFEST_MAX_BYTES + 1, False)],
    ids=["observed-broad-run-size", "over-child-manifest-budget"],
)
def test_pipeline_child_manifest_has_its_own_bounded_budget(evidence, manifest_bytes, accepted):
    setup = pipeline_evidence(evidence)
    child_manifest = evidence["files"]["child"]
    raw = child_manifest.read_bytes()
    child_manifest.write_bytes(raw.ljust(manifest_bytes, b" "))
    assert child_manifest.stat().st_size == manifest_bytes

    if not accepted:
        with pytest.raises(summary.safe.StopRefused, match="oversized local evidence"):
            read_pipeline(evidence)
        return

    result = read_pipeline(evidence)
    assert result["verified"] is True
    assert result["complete"] is False
    assert result["failed_source_keys"] == [setup["source2"]]
    assert [(row["source_key"], row["verified_listings"]) for row in result["per_source_summaries"]] == [
        (SOURCE, 3)
    ]


def test_pipeline_uses_large_bound_staging_stats_without_reading_payload(
    evidence, monkeypatch
):
    setup = pipeline_evidence(evidence)
    bind_staged_breakdown(evidence, source=SOURCE, artifact_bytes=20 * 1024 * 1024)
    original = summary.safe._read_at

    def forbid_artifact_read(descriptor, name, limit=16384):
        if name == f"{SOURCE}.json":
            raise AssertionError("pipeline stats should not open the artifact payload")
        return original(descriptor, name, limit)

    monkeypatch.setattr(summary.safe, "_read_at", forbid_artifact_read)
    result = read_pipeline(evidence)
    row = result["per_source_summaries"][0]
    assert row["source_key"] == SOURCE
    assert row["verified_listings"] == 3
    assert row["transaction_breakdown"]["sale"] == 2
    assert row["transaction_breakdown"]["lease"] == 3
    assert row["transaction_breakdown"]["both"] == 2
    assert row["transaction_breakdown_status"]["basis"] == (
        "artifact_staging_statistics"
    )
    assert setup["child"]["sources"][SOURCE]["artifact"]["bytes"] > (
        summary.MAX_TRANSACTION_ARTIFACT_BYTES
    )


@pytest.mark.parametrize(
    ("field", "value", "outer_stale"),
    [
        ("source_key", "foreign", False),
        ("artifact_sha256", "f" * 64, False),
        ("artifact_bytes", 1, False),
        ("generation_id", "stale-generation", False),
        ("measurement", "raw_cards", False),
        ("sale", True, False),
        ("both", 4, False),
        ("sale", 1, False),
        ("freshness_generation_id", "stale-generation", True),
    ],
)
def test_pipeline_invalid_staging_stats_omit_breakdown_but_keep_source_total(
    evidence, field, value, outer_stale
):
    setup = pipeline_evidence(evidence)
    stats = bind_staged_breakdown(evidence, source=SOURCE)
    if outer_stale:
        setup["child"]["sources"][SOURCE]["artifact"][field] = value
    else:
        stats[field] = value
    evidence["save"]()
    result = read_pipeline(evidence)
    row = result["per_source_summaries"][0]
    assert row["verified_listings"] == 3
    assert "transaction_breakdown" not in row
    assert row["transaction_breakdown_status"]["status"] == "unavailable"
    assert row["transaction_breakdown_status"]["reason"] == (
        "staging_stats_invalid"
    )
    assert setup["child"]["pipeline"]["source_results"][SOURCE]["state"] == (
        "verified"
    )


def test_empty_admission_map_qualifies_normal_hanley_and_srs(evidence):
    setup = pipeline_evidence(evidence, "hanley", "srs")
    qualify_pipeline_second_source(evidence, setup)
    result = read_pipeline(evidence, ["hanley", "srs"])
    assert result["complete"] is True
    assert result["selected_source_keys"] == ["hanley", "srs"]
    assert [row["source_key"] for row in result["per_source_summaries"]] == [
        "hanley",
        "srs",
    ]
    assert [row["verified_listings"] for row in result["per_source_summaries"]] == [
        3,
        3,
    ]
    assert setup["parent"]["config"]["current_inventory_admissions"] == {}


def test_mixed_admitted_and_normal_sources_use_only_the_admitted_subset(evidence):
    from cre_current_inventory_admission import configuration

    setup = pipeline_evidence(evidence, "hanley", "interra-realty")
    qualify_pipeline_second_source(evidence, setup)
    admissions = {"interra-realty": configuration("interra-realty")}
    setup["parent"]["config"]["current_inventory_admissions"] = admissions
    setup["child"]["config"]["current_inventory_admissions"] = admissions
    evidence["save"]()
    result = read_pipeline(evidence, ["hanley", "interra-realty"])
    assert result["complete"] is True
    assert [row["source_key"] for row in result["per_source_summaries"]] == [
        "hanley",
        "interra-realty",
    ]
    assert setup["parent"]["config"]["current_inventory_admissions"] == admissions


@pytest.mark.parametrize("invalid_map", [None, {"foreign-source": {}}])
def test_pipeline_rejects_missing_or_foreign_admission_map(evidence, invalid_map):
    setup = pipeline_evidence(evidence)
    if invalid_map is None:
        setup["parent"]["config"].pop("current_inventory_admissions")
        setup["child"]["config"].pop("current_inventory_admissions")
    else:
        setup["parent"]["config"]["current_inventory_admissions"] = invalid_map
        setup["child"]["config"]["current_inventory_admissions"] = invalid_map
    evidence["save"]()
    with pytest.raises(REFUSED):
        read_pipeline(evidence)


@pytest.mark.parametrize(
    ("target", "value"),
    [
        ("validation_hash", "f" * 64),
        ("source_map", "foreign"),
        ("unit_state", "failed"),
        ("terminal_age", -600000),
    ],
)
def test_pipeline_tampered_or_unsettled_evidence_never_supplies_counts(
    evidence, target, value
):
    setup = pipeline_evidence(evidence)
    if target == "validation_hash":
        setup["child"]["pipeline"]["source_results"][SOURCE][
            "validation_sha256"
        ] = value
        evidence["save"]()
    elif target == "source_map":
        setup["child"]["pipeline"]["source_results"][value] = setup[
            "child"
        ]["pipeline"]["source_results"].pop(SOURCE)
        evidence["save"]()
    elif target == "unit_state":
        setup["child"]["pipeline"]["units"][0]["state"] = value
        evidence["save"]()
    else:
        evidence["values"]["control"]["finished_unix_ms"] += value
        evidence["save"]()
    with pytest.raises(REFUSED):
        read_pipeline(evidence)


@pytest.mark.parametrize(
    "field",
    [
        "validation_profile",
        "audit_scope",
        "queries",
        "historical_primary_child_conflicts",
    ],
)
def test_pipeline_requires_explicit_complete_full_audit_report(evidence, field):
    setup = pipeline_evidence(evidence)
    rewrite_pipeline_validation(evidence, setup, lambda report: report.pop(field))
    with pytest.raises(REFUSED):
        read_pipeline(evidence)


@pytest.mark.parametrize("status", ["passed", "failed", "pending", "absent"])
def test_batch_load_is_reported_only_with_the_batch_full_audit(evidence, status):
    from test_pipeline_configuration import as_batch_load

    setup = pipeline_evidence(evidence)
    rewrite_pipeline_validation(
        evidence, setup, lambda report: report.update(generated_at=setup["child"]["finished_at"])
    )
    as_batch_load(evidence["series"] / "runs" / RUN, setup["child"], status)
    setup["parent"]["sources"][SOURCE]["pipeline_result"] = setup["child"]["pipeline"]["source_results"][SOURCE]
    evidence["save"]()
    if status == "absent":
        # One brokerage's report alone can never stand in for a full audit.
        with pytest.raises(REFUSED):
            read_pipeline(evidence)
        return
    result = read_pipeline(evidence)
    reported = [row["source_key"] for row in result["per_source_summaries"]]
    assert reported == ([SOURCE] if status == "passed" else [])
    assert (SOURCE in result["failed_source_keys"]) is (status != "passed")


@pytest.mark.parametrize("missing_side", ["artifact", "source_result", "both"])
def test_pipeline_requires_independently_present_artifact_hashes(
    evidence, missing_side
):
    setup = pipeline_evidence(evidence)
    artifact = setup["child"]["sources"][SOURCE]["artifact"]
    source_result = setup["child"]["pipeline"]["source_results"][SOURCE]
    if missing_side in {"artifact", "both"}:
        artifact.pop("sha256")
    if missing_side in {"source_result", "both"}:
        source_result.pop("artifact_sha256")
    evidence["save"]()
    with pytest.raises(REFUSED):
        read_pipeline(evidence)


@pytest.mark.parametrize("bytes_value", [None, True, 0, -1, 1.5])
def test_pipeline_requires_positive_finite_artifact_byte_binding(evidence, bytes_value):
    setup = pipeline_evidence(evidence)
    artifact = setup["child"]["sources"][SOURCE]["artifact"]
    if bytes_value is None:
        artifact.pop("bytes")
    else:
        artifact["bytes"] = bytes_value
    evidence["save"]()
    with pytest.raises(REFUSED):
        read_pipeline(evidence)


def test_pipeline_rejects_child_outside_parent_temporal_chain(evidence):
    setup = pipeline_evidence(evidence)
    setup["child"]["started_at"] = "2000-01-01T00:00:00+00:00"
    setup["child"]["finished_at"] = "2000-01-01T00:01:00+00:00"
    evidence["save"]()
    with pytest.raises(REFUSED):
        read_pipeline(evidence)


def test_pipeline_rejects_traversal_unit_path(evidence):
    setup = pipeline_evidence(evidence)
    unit = setup["child"]["pipeline"]["units"][0]
    result = setup["child"]["pipeline"]["source_results"][SOURCE]
    unit["unit_id"] = ".."
    unit["validation_path"] = "pipeline/../validation.json"
    result["unit_id"] = ".."
    result["validation_path"] = "pipeline/../validation.json"
    setup["parent"]["sources"][SOURCE]["pipeline_result"] = result
    evidence["save"]()
    with pytest.raises(REFUSED):
        read_pipeline(evidence)


def test_pipeline_distinguishes_pending_from_failed(evidence):
    setup = pipeline_evidence(evidence)
    source2 = setup["source2"]
    setup["parent"]["sources"][source2]["state"] = "pending"
    setup["child"]["pipeline"]["status"] = "partial"
    setup["child"]["sources"][source2] = {"state": "pending"}
    setup["child"]["pipeline"]["source_results"].pop(source2)
    evidence["save"]()
    result = read_pipeline(evidence)
    assert result["verified"] is True
    assert result["complete"] is False
    assert result["failed_source_keys"] == []
    assert result["pending_source_keys"] == [source2]


def test_pipeline_marks_complete_only_when_every_selected_source_qualifies(evidence):
    setup = pipeline_evidence(evidence)
    source2 = setup["source2"]
    parent, child = setup["parent"], setup["child"]
    parent["config"]["sources"] = [SOURCE]
    parent["sources"].pop(source2)
    parent["status"] = "complete"
    evidence["values"]["control"]["status"] = "complete"
    child["config"]["sources"] = [SOURCE]
    child["sources"].pop(source2)
    child["pipeline"]["source_results"].pop(source2)
    child["pipeline"]["status"] = "complete"
    child["status"] = "supported_scope_complete"
    parent["sources"][SOURCE]["checkpoint_status"] = child["status"]
    evidence["save"]()
    result = read_pipeline(evidence, [SOURCE])
    assert result["verified"] is True
    assert result["complete"] is True
    assert result["failed_source_keys"] == []
    assert result["pending_source_keys"] == []
    assert [row["source_key"] for row in result["per_source_summaries"]] == [SOURCE]


def test_legacy_cli_contract_remains_single_source(evidence, capsys):
    status = summary.main(
        [
            "--series-directory",
            str(evidence["series"]),
            "--source",
            SOURCE,
            "--expected-sha",
            SHA,
            "--windows-admission-unix-ms",
            str(evidence["admission"]),
        ]
    )
    assert status == 0
    output = json.loads(capsys.readouterr().out)
    assert output["source"] == SOURCE
    assert output["verified_listings"] == 3
    assert "per_source_summaries" not in output


def test_breakdown_proof_failures_preserve_exact_verified_total(evidence):
    evidence["files"]["artifact"].write_text("tampered", encoding="utf-8")
    result = read(evidence)
    assert result["verified"] is True
    assert result["verified_listings"] == 3
    assert "transaction_breakdown" not in result


@pytest.mark.parametrize(
    "failure", ["missing", "oversized", "stale_generation", "identity_mismatch"]
)
def test_optional_breakdown_unavailable_does_not_discard_total(evidence, failure):
    artifact_meta = evidence["values"]["child"]["sources"][SOURCE]["artifact"]
    artifact_value = evidence["artifact"]
    if failure == "missing":
        evidence["files"]["artifact"].unlink()
    elif failure == "oversized":
        artifact_meta["bytes"] = summary.MAX_TRANSACTION_ARTIFACT_BYTES + 1
        evidence["save"]()
    elif failure == "stale_generation":
        artifact_value["runMeta"]["freshness"]["generationId"] = "stale-generation"
        evidence["artifact_raw"] = json.dumps(
            artifact_value, separators=(",", ":")
        ).encode()
        artifact_meta["sha256"] = hashlib.sha256(evidence["artifact_raw"]).hexdigest()
        artifact_meta["bytes"] = len(evidence["artifact_raw"])
        evidence["save"]()
    else:
        artifact_value["listings"].append(
            {
                "sourceKey": SOURCE,
                "transactionMode": "sale",
                "id": "extra",
                "url": "https://example.test/extra",
            }
        )
        evidence["artifact_raw"] = json.dumps(
            artifact_value, separators=(",", ":")
        ).encode()
        artifact_meta["sha256"] = hashlib.sha256(evidence["artifact_raw"]).hexdigest()
        artifact_meta["bytes"] = len(evidence["artifact_raw"])
        evidence["save"]()
    result = read(evidence)
    assert result["verified"] is True
    assert result["verified_listings"] == 3
    assert "transaction_breakdown" not in result


def test_zero_count_transaction_pass_is_a_verified_breakdown(evidence):
    lease = {
        "sourceKey": SOURCE,
        "transactionMode": "lease",
        "id": "lease-only",
        "url": "https://example.test/lease-only",
    }
    evidence["artifact"]["listings"] = [lease]
    evidence["artifact_raw"] = json.dumps(
        evidence["artifact"], separators=(",", ":")
    ).encode()
    digest = hashlib.sha256(evidence["artifact_raw"]).hexdigest()
    meta = evidence["values"]["child"]["sources"][SOURCE]
    meta["artifact"].update(
        staged_unique=1, sha256=digest, bytes=len(evidence["artifact_raw"])
    )
    meta["readback"].update(expected_staged_unique=1, latest_inventory_batch_active=1)
    evidence["save"]()
    result = read(evidence)
    assert result["verified_listings"] == 1
    assert result["transaction_breakdown"] == {
        "sale": 0,
        "lease": 1,
        "both": 0,
        "measurement": "current_staged_inventory_transaction_types",
    }


def test_explicit_interra_additive_scope_is_qualified_without_whole_source_claim(
    evidence,
):
    import cre_checkpoint_series as series

    source = "interra-realty"
    parent, child = evidence["values"]["parent"], evidence["values"]["child"]
    config = series.series_config(
        sources=[source],
        page_cap=400,
        concurrency=1,
        attempts_per_source=3,
        max_resume_age_hours=24,
        max_host_cpu_percent=90,
        cpu_sustain_seconds=30,
        cpu_sample_seconds=2,
        nice=15,
        admit_current_inventory_source=source,
    )
    parent["config"] = config
    parent["sources"][source] = parent["sources"].pop(SOURCE)
    status = "additive_scope_complete_current_inventory"
    parent["sources"][source]["checkpoint_status"] = status
    child["status"] = status
    child["config"] = series._expected_child_config(source, config)
    child["sources"][source] = child["sources"].pop(SOURCE)
    child["scope"] = {
        "kind": "collector_registry_additive_current_inventory",
        "whole_source_coverage": False,
    }
    evidence["save"]()
    result = read(evidence, source=source)
    assert result["source"] == source and result["verified_listings"] == 3
    assert "whole_source_coverage" not in result


@pytest.mark.parametrize("fault", [None, "recovered", "unproved_recovery", "readback", "counts", "gate", "parent_coverage"])
def test_pipeline_interra_reports_only_the_verified_partition(evidence, fault):
    source = "interra-realty"
    setup = pipeline_evidence(evidence, primary_source=source)
    parent, child = setup["parent"], setup["child"]
    peer = setup["source2"]
    qualify_pipeline_second_source(evidence, setup)
    target = {"algorithm": "sha256", "value": "d" * 64}
    parent["database_target"] = child["preflight"]["database_target"] = target
    child["status"] = parent["status"] = evidence["values"]["control"]["status"] = "qualified_partial_subset"
    child["pipeline"]["status"] = "partial"
    for checkpoint in parent["sources"].values():
        checkpoint["checkpoint_status"] = child["status"]
    unit = child["pipeline"]["units"][0]
    unit["sources"] = [source]
    run = evidence["files"]["child"].parent
    second_path = "pipeline/unit-0002/validation.json"
    peer_report = run / second_path
    peer_report.parent.mkdir()
    peer_report.write_bytes((run / unit["validation_path"]).read_bytes())
    peer_report.chmod(0o600)
    child["pipeline"]["units"].append({
        **unit, "sources": [peer], "unit_id": "unit-0002", "validation_path": second_path,
    })
    child["pipeline"]["source_results"][peer].update(unit_id="unit-0002", validation_path=second_path)
    proof = bind_interra_pipeline_proof(child)
    if fault in {"recovered", "unproved_recovery"}:
        bind_interra_commit_recovery(child["sources"][source], proved=fault == "recovered")
    parent["config"]["current_inventory_admissions"] = child["config"]["current_inventory_admissions"]
    parent["sources"][source]["state"] = "qualified_partial_subset" if fault != "parent_coverage" else "complete"
    source_gate = child["sources"][source]["gate"]
    gate_raw = json.dumps({"per_source": {source: source_gate}}).encode()
    for gate in (source_gate, unit["aggregate_gate"]):
        gate_path = run / gate["path"]
        gate_path.parent.mkdir(exist_ok=True)
        gate_path.write_bytes(gate_raw)
        gate_path.chmod(0o600)
        gate["sha256"] = hashlib.sha256(gate_raw).hexdigest()
    if fault == "gate":
        (run / unit["aggregate_gate"]["path"]).write_bytes(gate_raw + b"\n")
    path = run / unit["validation_path"]
    report = json.loads(path.read_bytes())
    report["interra_identity_readback"] = dict(proof)
    if fault == "readback":
        report["interra_identity_readback"]["held_external_ids"] = ["102"]
    if fault == "counts":
        child["pipeline"]["source_results"][source]["held_count"] = 2
    raw = json.dumps(report).encode()
    path.write_bytes(raw)
    unit["validation_sha256"] = hashlib.sha256(raw).hexdigest()
    child["pipeline"]["source_results"][source]["validation_sha256"] = unit["validation_sha256"]
    evidence["save"]()

    result = read_pipeline(evidence, [source, setup["source2"]])
    assert result["complete"] is False
    rows = {row["source_key"]: row for row in result["per_source_summaries"]}
    assert rows[peer]["verified_listings"] == 3
    if fault not in {None, "recovered"}:
        assert result["unverifiable_source_keys"] == [source]
        assert source not in rows
        return
    assert result["qualified_subset_source_keys"] == [source]
    row = rows[source]
    assert row["source_key"] == source and row["partial"] is True
    assert row["whole_source_coverage"] is False
    assert (row["verified_listings"], row["held_count"], row["inventory_count"]) == (2, 1, 3)
    assert row["transaction_breakdown"] == {
        "sale": 2, "lease": 0, "both": 0,
        "measurement": "current_staged_inventory_transaction_types",
    }


@pytest.mark.parametrize(
    ("document", "path", "value"),
    [
        ("parent", ("status",), "complete_with_source_failures"),
        ("parent", ("collector_git_dirty",), True),
        ("parent", ("collector_git_sha",), "e" * 40),
        ("parent", ("latest_invocation_admission", "windows_admission_unix_ms"), 1),
        ("parent", ("config", "sources"), ["interra-realty"]),
        ("parent", ("sources", SOURCE, "state"), "failed_source"),
        ("parent", ("sources", SOURCE, "attempts"), []),
        ("parent", ("sources", SOURCE, "checkpoint_run"), "runs/../escape"),
        ("control", ("status",), "cleanup_unknown"),
        ("control", ("local_settlement",), "unknown"),
        ("control", ("stop_owner", "invocation_id"), "e" * 32),
        ("control", ("stop_owner", "series_directory_identity"), [1, 2]),
        ("control", ("stop_owner", "control_directory_identity"), [1, 2]),
        ("control", ("last_checkpoint", "child_invocation_id"), "e" * 32),
        ("child", ("status",), "failed"),
        ("child", ("collector_git_sha",), "e" * 40),
        ("child", ("preflight", "database_target"), {"sha256": "e" * 64}),
        ("child", ("config", "transactions"), ["sale"]),
        ("child", ("validation", "query_execution_ok"), False),
        ("child", ("validation", "quality_no_regression"), False),
        ("child", ("validation", "readback_ok"), False),
        ("child", ("sources", SOURCE, "ingest", "rc"), 23),
        ("child", ("sources", SOURCE, "readback", "ok"), False),
        ("child", ("sources", SOURCE, "readback", "expected_staged_unique"), 0),
        ("child", ("sources", SOURCE, "readback", "expected_staged_unique"), True),
        ("child", ("sources", SOURCE, "readback", "latest_inventory_batch_active"), 40),
        ("child", ("sources", SOURCE, "artifact", "staged_unique"), 42),
        ("child", ("sources", SOURCE, "artifact", "inventory_only"), 1),
        ("settlement", ("invocation_id",), "e" * 32),
        ("settlement", ("child_invocation_id",), "e" * 32),
        ("settlement", ("guards_stopped",), False),
        ("settlement", ("nested_cleanup_confirmed",), False),
        ("settlement", ("terminal_evidence_saved",), False),
    ],
)
def test_bad_or_incomplete_proof_never_supplies_counts(evidence, document, path, value):
    current = evidence["values"][document]
    for key in path[:-1]:
        current = current[key]
    current[path[-1]] = copy.deepcopy(value)
    evidence["save"]()
    with pytest.raises(REFUSED):
        read(evidence)


@pytest.mark.parametrize("document", ["parent", "control", "child", "settlement"])
@pytest.mark.parametrize("unsafe", ["symlink", "hardlink", "public", "missing"])
def test_unsafe_evidence_refuses(evidence, document, unsafe):
    path = evidence["files"][document]
    if unsafe == "public":
        path.chmod(0o644)
    elif unsafe == "missing":
        path.unlink()
    else:
        original = path.with_suffix(".original")
        path.rename(original)
        if unsafe == "symlink":
            path.symlink_to(original)
        else:
            os.link(original, path)
    with pytest.raises(REFUSED):
        read(evidence)


def test_runtime_locator_cannot_escape_or_follow_directory_link(evidence):
    with pytest.raises(REFUSED):
        read(
            evidence,
            series_directory=evidence["series"].parent / "../elsewhere" / SERIES,
        )
    original = evidence["series"].with_name("retained")
    evidence["series"].rename(original)
    evidence["series"].symlink_to(original, target_is_directory=True)
    with pytest.raises(REFUSED):
        read(evidence)


def test_stale_and_future_control_receipts_refuse(evidence):
    evidence["values"]["control"]["finished_unix_ms"] -= 600000
    evidence["save"]()
    with pytest.raises(REFUSED):
        read(evidence)


def test_changed_receipt_during_read_refuses(evidence, monkeypatch):
    original = summary.safe._read_at
    count = 0

    def changing(descriptor, name, limit=16384):
        nonlocal count
        count += 1
        if count == 5:
            evidence["values"]["parent"]["error"] = "changed"
            evidence["save"]()
        return original(descriptor, name, limit)

    monkeypatch.setattr(summary.safe, "_read_at", changing)
    with pytest.raises(REFUSED):
        read(evidence)


def test_cli_outputs_only_fixed_unavailable_result(evidence, capsys):
    evidence["files"]["control"].write_text('{"credential":"SECRET_CANARY"')
    result = summary.main(
        [
            "--series-directory",
            str(evidence["series"]),
            "--source",
            SOURCE,
            "--expected-sha",
            SHA,
            "--windows-admission-unix-ms",
            str(evidence["admission"]),
        ]
    )
    assert result == 1
    output = capsys.readouterr()
    assert json.loads(output.out) == {"schema_version": 1, "verified": False}
    assert not output.err and "SECRET_CANARY" not in output.out

def test_actual_pipeline_producer_attempt_and_report_feed_strict_summary(evidence, monkeypatch):
    from pathlib import Path
    import cre_checkpoint_series as series
    import cre_checkpoint_refresh as refresh
    from test_pipeline_configuration import config

    setup = pipeline_evidence(evidence)
    qualify_pipeline_second_source(evidence, setup)
    parent, child = setup["parent"], setup["child"]
    parent["config"] = config(sources=[SOURCE, "cbre"], pipeline=True)
    parent["database_target"] = {"algorithm": "sha256", "value": "d" * 64}
    child["preflight"]["database_target"] = parent["database_target"]
    parent_finish = parent["finished_at"]
    for row in parent["sources"].values():
        row.update(checkpoint_run=None, attempts=[])
    monkeypatch.setattr(series, "allocate_run_id", lambda: RUN)
    times = iter([child["started_at"]])
    monkeypatch.setattr(series, "utc_now", lambda: next(times, parent_finish))
    monkeypatch.setattr(series, "_load_child_manifest", lambda *a, **k: (Path("manifest.json"), child))
    # DB qualification has its own tests; retain the fixture's qualified child.
    monkeypatch.setattr(series, "pipeline_source_qualified", lambda *a, **k: True)

    class Process:
        pid = 12345
        def wait(self):
            return 0

    class Control:
        pre_acquisition_refusal = False
        invocation_id = INVOCATION
        child_invocation_id = CHILD
        def prepare_checkpoint(self, *a):
            pass
        def spawn(self, *a, **k):
            return Process()
        def check(self):
            pass
        def observe_exit(self, *a):
            pass

    assert series.run_pipeline_series(evidence["series"], parent, env_file=None, control=Control()) == 0
    for row in parent["sources"].values():
        assert row["attempts"][-1]["checkpoint_run"] == "runs/" + RUN
    child_dir = evidence["series"] / "runs" / RUN
    output = child_dir / "pipeline/unit-0001/validation.json"
    validation_bytes = output.read_bytes()
    child["preflight"]["validation_path"] = "pipeline/unit-0001/validation.json"
    monkeypatch.setattr(refresh, "save_manifest", lambda *a: None)
    monkeypatch.setattr(refresh, "verify_validation_readback", lambda *a, **k: {"ok": True, "failed_sources": []})

    def validator(argv, log, **kwargs):
        output.write_bytes(validation_bytes)
        output.chmod(0o644)  # Actual standalone validator output under normal umask.
        return 0

    monkeypatch.setattr(refresh, "run_command", validator)
    refresh.run_final_validation(child_dir, child, None, sources=[SOURCE, "cbre"], evidence_dir=output.parent, before_path=output)
    assert output.stat().st_mode & 0o777 == 0o600
    evidence["save"]()
    assert read_pipeline(evidence)["complete"] is True


@pytest.mark.parametrize(
    "outcome", ["failed", "interrupted", "cleanup_unknown", "write_unknown"]
)
def test_real_main_terminal_metadata_keeps_verified_partial_summary(
    evidence, monkeypatch, outcome
):
    """Real terminal producer and private-file reader; commands/telemetry are fake."""
    from contextlib import nullcontext

    import cre_checkpoint_refresh as refresh

    setup = pipeline_evidence(evidence)
    child = setup["child"]
    expected_finish = child["finished_at"]
    child["pipeline"]["commit_outcome_unknown"] = outcome == "write_unknown"
    cleared = []
    commands = []
    template = refresh.new_manifest(
        evidence["files"]["child"].parent,
        git_sha=SHA,
        git_dirty=False,
        sources=[SOURCE, "cbre"],
        page_cap=400,
        concurrency=1,
        pipeline=True,
        database_target=child["preflight"]["database_target"],
    )
    child["config"] = template["config"]
    child["config"]["current_inventory_admissions"] = {}
    child["scope"] = template["scope"]
    child["schema_version"] = template["schema_version"]

    class OwnedLock:
        held = False

        def __init__(self, path, *, recovery_required, allow_pending_batch_audit):
            assert recovery_required

        def __enter__(self):
            self.held = True
            return self

        def clear_recovery_requirement(self):
            cleared.append(True)

        def __exit__(self, *args):
            self.held = False

    def fail_command(*args, **kwargs):
        commands.append(args)
        # main's actual resume path must clear the previous terminal timestamp
        # before any next command; the new failure must publish a new timestamp.
        saved = json.loads(evidence["files"]["child"].read_text())
        assert saved["finished_at"] is None
        if outcome == "interrupted":
            raise KeyboardInterrupt
        if outcome == "cleanup_unknown":
            raise refresh.ProcessCleanupUnknown("synthetic unsettled child")
        raise refresh.RefreshError("synthetic source acquisition failure")

    monkeypatch.setattr(refresh, "load_resume_manifest", lambda *a, **k: child)
    monkeypatch.setattr(refresh, "git_identity", lambda: (SHA, False))
    monkeypatch.setattr(
        refresh,
        "database_target_fingerprint",
        lambda *a: child["preflight"]["database_target"],
    )
    monkeypatch.setattr(
        refresh, "checkpoint_lock_dir", lambda *a: evidence["series"] / "private-lock"
    )
    monkeypatch.setattr(refresh, "SharedLock", OwnedLock)
    monkeypatch.setattr(
        refresh, "observe_resource_usage", lambda *a, **k: nullcontext()
    )
    monkeypatch.setattr(refresh, "utc_now", lambda: expected_finish)
    monkeypatch.setattr(refresh, "run_cpu_guard_preflight", lambda *a: 10.0)
    for guard in (refresh.HostCpuGuard, refresh.HostMemoryGuard):
        monkeypatch.setattr(guard, "start", lambda *a: None)
        monkeypatch.setattr(guard, "stop", lambda *a: None)
    monkeypatch.setattr(refresh.HostMemoryGuard, "preflight", lambda *a: 0)
    monkeypatch.setattr(refresh, "run_command", fail_command)
    monkeypatch.setattr(refresh, "save_report", lambda *a: None)
    argv = [
        "--resume",
        str(evidence["files"]["child"].parent),
        "--sources",
        SOURCE + ",cbre",
        "--pipeline",
    ]
    if outcome == "interrupted":
        assert refresh.main(argv) == 130
    else:
        with pytest.raises(refresh.RefreshError, match="synthetic"):
            refresh.main(argv)
    assert len(commands) == 1
    saved = json.loads(evidence["files"]["child"].read_text())
    assert saved["finished_at"] == expected_finish
    assert saved["status"] == ("interrupted" if outcome == "interrupted" else "failed")
    assert saved["pipeline"]["units"][0]["state"] == "verified"
    assert bool(cleared) is (outcome not in {"cleanup_unknown", "write_unknown"})
    evidence["values"]["child"] = saved
    for item in setup["parent"]["sources"].values():
        item["checkpoint_status"] = saved["status"]
    if outcome in {"cleanup_unknown", "write_unknown"}:
        # A terminal timestamp is not proof of settlement. Keep the independently
        # required cleanup confirmation false for uncertain child/write outcomes.
        evidence["values"]["settlement"]["nested_cleanup_confirmed"] = False
    evidence["save"]()
    if outcome in {"interrupted", "cleanup_unknown", "write_unknown"}:
        with pytest.raises(REFUSED):
            read_pipeline(evidence)
    else:
        result = read_pipeline(evidence)
        assert result["verified"] is True and result["complete"] is False
        assert result["per_source_summaries"][0]["verified_listings"] == 3
        assert result["failed_source_keys"] == ["cbre"]
        output = evidence["series"] / "produced-partial-summary.json"
        output.write_text(json.dumps(result))
        output.chmod(0o600)


def settled_global_failure(evidence):
    """Real terminal shapes from a verified unit followed by a pre-write stop."""
    setup = pipeline_evidence(evidence)
    evidence["values"]["control"]["status"] = "failed"
    setup["child"]["pipeline"].update(
        status="reconciliation_required", commit_outcome_unknown=False, active_unit=None
    )
    evidence["save"]()
    return setup


def test_settled_global_failure_retains_only_verified_brokerage(evidence):
    settled_global_failure(evidence)
    result = read_pipeline(evidence)
    assert result["verified"] is True and result["complete"] is False
    assert result["failed_source_keys"] == ["cbre"]
    assert [row["source_key"] for row in result["per_source_summaries"]] == [SOURCE]
    assert result["per_source_summaries"][0]["verified_listings"] == 3
    assert result["per_source_summaries"][0]["transaction_breakdown"]["sale"] == 2
    assert "verified_listings" not in result


def set_rolled_back_checkpoint(checkpoint):
    from cre_ingest import artifact_run_identity_from_digests

    digest = "e" * 64
    artifact_key, _ = artifact_run_identity_from_digests([digest])
    checkpoint.update(
        artifact={"sha256": digest},
        ingest={"started_at": "2026-10-15T17:20:01Z", "rc": 1},
        ingest_recovery={
            "outcome": "exact_rollback", "rc": 0, "replay_safe": True,
            "generation_id": RUN,
            "artifact_run_key_sha256": hashlib.sha256(artifact_key.encode()).hexdigest(),
        },
    )


@pytest.mark.parametrize("checkpoint_state", [
    "pending", "collecting", "candidate", "validated", "gated", "dry_run_passed", "rollback", "mixed",
])
def test_actual_failed_pipeline_producer_preserves_settled_sibling_summary(
    evidence, monkeypatch, checkpoint_state
):
    import cre_checkpoint_series as series
    from test_pipeline_configuration import config

    setup = settled_global_failure(evidence)
    parent, child = setup["parent"], setup["child"]
    stopped = {"cbre": "dry_run_passed" if checkpoint_state == "rollback" else checkpoint_state}
    if checkpoint_state == "mixed":
        stopped = {"cbre": "dry_run_passed", "jll-investor": "collecting", "colliers": "pending", "prepared": "dry_run_passed"}
    selected = [SOURCE, *stopped]
    for source, state in stopped.items():
        child["sources"][source] = {"state": state, "attempts": []}
        child["pipeline"]["source_results"][source] = {
            "state": "failed", "reason": "global pipeline stop",
        }
        parent["sources"][source] = {"state": "pending"}
    rollback = checkpoint_state in {"rollback", "mixed"}
    if rollback:
        set_rolled_back_checkpoint(child["sources"]["cbre"])
    parent["config"] = config(sources=selected, pipeline=True)
    child["config"]["sources"] = selected
    parent["database_target"] = {"algorithm": "sha256", "value": "d" * 64}
    child["preflight"]["database_target"] = parent["database_target"]
    for row in parent["sources"].values():
        row.update(checkpoint_run=None, attempts=[])
    monkeypatch.setattr(series, "allocate_run_id", lambda: RUN)
    times = iter([child["started_at"]])
    monkeypatch.setattr(series, "utc_now", lambda: next(times, parent["finished_at"]))
    monkeypatch.setattr(series, "_load_child_manifest", lambda *a, **k: (None, child))
    # The reader still verifies the sibling's real full-profile report and readback.
    monkeypatch.setattr(series, "pipeline_source_qualified", lambda _, key, **k: key == SOURCE)

    class Process:
        pid = 12345

        def wait(self):
            return 1

    class Control:
        pre_acquisition_refusal = False
        invocation_id = INVOCATION
        child_invocation_id = CHILD
        work_deadline_monotonic_ns = None

        def prepare_checkpoint(self, *a):
            pass

        def spawn(self, *a, **k):
            return Process()

        def check(self):
            pass

        def observe_exit(self, *a):
            pass

    assert series.run_pipeline_series(
        evidence["series"], parent, env_file=None, control=Control()
    ) == 1
    for source in stopped:
        assert parent["sources"][source]["state"] == "pending"
        assert parent["sources"][source]["attempts"][-1]["rc"] == 1
    evidence["save"]()
    result = read_pipeline(evidence, source_keys=selected)
    assert result["verified"] is True and result["complete"] is False
    assert result["failed_source_keys"] == [
        source for source in stopped if rollback and source == "cbre"
    ]
    assert result["pending_source_keys"] == [
        source for source in stopped if not rollback or source != "cbre"
    ]
    assert [row["source_key"] for row in result["per_source_summaries"]] == [SOURCE]
    assert result["per_source_summaries"][0]["verified_listings"] == 3
    assert "verified_listings" not in result


@pytest.mark.parametrize("fault", [
    "reason", "parent_state", "checkpoint_state", "pipeline_status", "child_status",
    "parent_status", "write_unknown", "active_unit", "cleanup_unknown", "owner_unsettled",
    "artifact_hash", "report_hash", "generation", "stale", "active_ingest",
    "missing_recovery", "missing_ingest", "empty_ingest", "rollback_outcome",
    "rollback_rc", "rollback_bool_rc", "rollback_safe", "rollback_generation", "rollback_artifact",
    "missing_result_rollback", "missing_result_unstarted",
])
def test_pending_global_stop_requires_exact_settled_producer_shape(evidence, fault):
    setup = settled_global_failure(evidence)
    parent, child = setup["parent"], setup["child"]
    parent["sources"]["cbre"]["state"] = "pending"
    child["sources"]["cbre"]["state"] = "dry_run_passed"
    set_rolled_back_checkpoint(child["sources"]["cbre"])
    result = child["pipeline"]["source_results"]["cbre"]
    result["reason"] = "global pipeline stop"
    if fault == "reason":
        result["reason"] += "?"
    elif fault == "parent_state":
        parent["sources"]["cbre"]["state"] = "collecting"
    elif fault == "checkpoint_state":
        child["sources"]["cbre"]["state"] = "unknown"
    elif fault == "pipeline_status":
        child["pipeline"]["status"] = "partial"
    elif fault == "child_status":
        child["status"] = "supported_scope_complete"
    elif fault == "parent_status":
        parent["status"] = "complete"
    elif fault == "write_unknown":
        child["pipeline"]["commit_outcome_unknown"] = True
    elif fault == "active_unit":
        child["pipeline"]["active_unit"] = "unit-0002"
    elif fault == "cleanup_unknown":
        evidence["values"]["settlement"]["nested_cleanup_confirmed"] = False
    elif fault == "owner_unsettled":
        evidence["values"]["control"]["local_settlement"] = "unknown"
    elif fault == "artifact_hash":
        child["sources"][SOURCE]["artifact"]["sha256"] = "f" * 64
    elif fault == "report_hash":
        child["pipeline"]["source_results"][SOURCE]["validation_sha256"] = "f" * 64
    elif fault == "generation":
        child["pipeline"]["source_results"][SOURCE]["generation_id"] = "stale"
    elif fault == "stale":
        evidence["values"]["control"]["finished_unix_ms"] -= 600000
    elif fault == "active_ingest":
        child["sources"]["cbre"]["state"] = "ingest_recovery_required"
    elif fault.startswith("missing_result_"):
        child["pipeline"]["source_results"].pop("cbre")
        if fault == "missing_result_unstarted":
            child["sources"]["cbre"] = {"state": "pending", "ingest": None}
    elif fault == "missing_recovery":
        child["sources"]["cbre"].pop("ingest_recovery")
    elif fault == "missing_ingest":
        child["sources"]["cbre"].pop("ingest")
    elif fault == "empty_ingest":
        child["sources"]["cbre"]["ingest"] = {}
    elif fault.startswith("rollback_"):
        field, value = {
            "rollback_outcome": ("outcome", "unknown"),
            "rollback_rc": ("rc", 1),
            "rollback_bool_rc": ("rc", False),
            "rollback_safe": ("replay_safe", 1),
            "rollback_generation": ("generation_id", "stale"),
            "rollback_artifact": ("artifact_run_key_sha256", "f" * 64),
        }[fault]
        child["sources"]["cbre"]["ingest_recovery"][field] = value
    evidence["save"]()
    with pytest.raises(REFUSED):
        read_pipeline(evidence)


@pytest.mark.parametrize("fault", [
    "write_unknown", "missing_write_outcome", "numeric_write_outcome", "active_unit",
    "cleanup_unknown", "owner_mismatch", "interrupted", "ingesting", "generation",
    "report_hash", "stale", "artifact_hash", "owner_unsettled", "active_ingest",
])
def test_global_failure_requires_known_settlement_and_unchanged_unit(evidence, fault):
    setup = settled_global_failure(evidence)
    pipeline = setup["child"]["pipeline"]
    control = evidence["values"]["control"]
    if fault == "write_unknown":
        pipeline["commit_outcome_unknown"] = True
    elif fault == "missing_write_outcome":
        pipeline.pop("commit_outcome_unknown")
    elif fault == "numeric_write_outcome":
        pipeline["commit_outcome_unknown"] = 0
    elif fault == "active_unit":
        pipeline["active_unit"] = "unit-0002"
    elif fault == "cleanup_unknown":
        evidence["values"]["settlement"]["nested_cleanup_confirmed"] = False
    elif fault == "owner_mismatch":
        control["status"] = "complete"
    elif fault == "interrupted":
        control["status"] = "interrupted"
    elif fault == "ingesting":
        setup["child"]["sources"]["cbre"]["state"] = "ingest_recovery_required"
    elif fault == "generation":
        pipeline["source_results"][SOURCE]["generation_id"] = "stale"
    elif fault == "report_hash":
        pipeline["source_results"][SOURCE]["validation_sha256"] = "f" * 64
    elif fault == "stale":
        control["finished_unix_ms"] -= 600000
    elif fault == "artifact_hash":
        setup["child"]["sources"][SOURCE]["artifact"]["sha256"] = "f" * 64
    elif fault == "owner_unsettled":
        control["local_settlement"] = "unknown"
    elif fault == "active_ingest":
        setup["child"]["sources"]["cbre"]["state"] = "ingesting"
    evidence["save"]()
    with pytest.raises(REFUSED):
        read_pipeline(evidence)


@pytest.mark.parametrize("pipeline_status", ["complete", "partial", "failed"])
def test_other_pipeline_terminal_states_cannot_hide_unknown_commit(evidence, pipeline_status):
    setup = pipeline_evidence(evidence)
    setup["child"]["pipeline"].update(status=pipeline_status, commit_outcome_unknown=True)
    evidence["save"]()
    with pytest.raises(REFUSED):
        read_pipeline(evidence)


def interrupted_pipeline(evidence, kind="deadline"):
    """Controlled producer shape: parent attempts stop before reconciliation."""
    setup = settled_global_failure(evidence)
    parent, child = setup["parent"], setup["child"]
    rc = 124 if kind == "deadline" else 130
    parent.update(status="interrupted", error=(
        "series work deadline expired" if rc == 124 else "operator interruption"
    ))
    child["status"] = "interrupted"
    evidence["values"]["control"]["status"] = (
        "deadline_interrupted" if rc == 124 else "interrupted"
    )
    for entry in parent["sources"].values():
        entry.update(state="interrupted", checkpoint_status=None)
        entry.pop("pipeline_result", None)
        entry["attempts"][-1]["rc"] = rc
    child["sources"]["cbre"]["state"] = "collecting"
    evidence["save"]()
    return setup


@pytest.mark.parametrize("kind", ["deadline", "operator"])
def test_settled_interruption_uses_verified_child_not_parent_success(evidence, kind):
    setup = interrupted_pipeline(evidence, kind)
    before = copy.deepcopy(setup["parent"])
    result = read_pipeline(evidence)
    assert result["verified"] is True and result["complete"] is False
    assert result["failed_source_keys"] == ["cbre"]
    assert result["pending_source_keys"] == []
    assert [r["source_key"] for r in result["per_source_summaries"]] == [SOURCE]
    assert result["per_source_summaries"][0]["verified_listings"] == 3
    assert "verified_listings" not in result
    assert setup["parent"] == before


@pytest.mark.parametrize("fault", [
    "exit", "bool_exit", "control_kind", "child_terminal", "parent_state",
    "locator", "child_id", "write_unknown", "write_absent", "write_numeric",
    "active_unit", "ingesting", "recovery", "cleanup", "guards", "receipt",
    "settlement", "generation", "artifact", "validation", "stale", "target",
])
def test_interrupted_pipeline_keeps_every_settlement_and_unit_guard(evidence, fault):
    setup = interrupted_pipeline(evidence)
    parent, child = setup["parent"], setup["child"]
    pipeline = child["pipeline"]
    entry = parent["sources"][SOURCE]
    receipt = evidence["values"]["settlement"]
    if fault == "exit":
        entry["attempts"][-1]["rc"] = 130
    elif fault == "bool_exit":
        entry["attempts"][-1]["rc"] = True
    elif fault == "control_kind":
        evidence["values"]["control"]["status"] = "interrupted"
    elif fault == "child_terminal":
        child["status"] = "failed"
    elif fault == "parent_state":
        entry["state"] = "complete"
    elif fault == "locator":
        entry["attempts"][-1]["checkpoint_run"] += "0"
    elif fault == "child_id":
        entry["attempts"][-1]["series_control_child_id"] = "f" * 32
    elif fault == "write_unknown":
        pipeline["commit_outcome_unknown"] = True
    elif fault == "write_absent":
        pipeline.pop("commit_outcome_unknown")
    elif fault == "write_numeric":
        pipeline["commit_outcome_unknown"] = 0
    elif fault == "active_unit":
        pipeline["active_unit"] = "unit-0002"
    elif fault == "ingesting":
        child["sources"]["cbre"]["state"] = "ingesting"
    elif fault == "recovery":
        child["sources"]["cbre"]["state"] = "ingest_recovery_required"
    elif fault in {"cleanup", "guards", "receipt"}:
        receipt[{"cleanup": "nested_cleanup_confirmed", "guards": "guards_stopped",
                 "receipt": "terminal_evidence_saved"}[fault]] = False
    elif fault == "settlement":
        evidence["values"]["control"]["local_settlement"] = "unknown"
    elif fault == "generation":
        pipeline["source_results"][SOURCE]["generation_id"] = "stale"
    elif fault == "artifact":
        child["sources"][SOURCE]["artifact"]["sha256"] = "f" * 64
    elif fault == "validation":
        pipeline["source_results"][SOURCE]["validation_sha256"] = "f" * 64
    elif fault == "stale":
        evidence["values"]["control"]["finished_unix_ms"] -= 600000
    elif fault == "target":
        child["preflight"]["database_target"] = {"sha256": "f" * 64}
    evidence["save"]()
    with pytest.raises(REFUSED):
        read_pipeline(evidence)


@pytest.mark.parametrize("tamper", [None, "generation", "held", "cursor", "target"])
def test_pipeline_colliers_partial_summary_preserves_verified_peer(evidence, tamper):
    setup = pipeline_evidence(evidence, primary_source="colliers")
    parent, child = setup["parent"], setup["child"]
    qualify_pipeline_second_source(evidence, setup)
    source = "colliers"
    checkpoint = child["sources"][source]
    artifact = checkpoint["artifact"]
    target = {"algorithm": "sha256", "value": "d" * 64}
    child["preflight"]["database_target"] = parent["database_target"] = target
    child["scope"] = {"kind": "collector_registry_verified_subset", "whole_source_coverage": False}
    artifact.update(colliers_partial=True, staged_unique=5, path="colliers-partial/window-1-artifact.json")
    binding = {"schema": "colliers-partial-window-v1", "scope": "colliers_partial_window_v1",
        "source_key": source, "artifact_sha256": artifact["sha256"], "generation_id": RUN,
        "generation_started_at": child["started_at"], "producer_sha": SHA, "database_target_sha256": "d" * 64,
        "staged_sha256": "e" * 64, "evidence_sha256": "1" * 64, "source_sha256": "2" * 64,
        "source_main_sha256": "3" * 64, "preimage_sha256": "4" * 64, "attempt": 1,
        "held": ["held"], "history_holds": {"unknown": "unknown history"}, "held_count": 2,
        "emitted_count": 3, "cursor": 1, "next_cursor": 6,
        "original_source_outcome": "source_error", "whole_source_coverage": False}
    observed = {"ok": True, "outcome": "exact_commit", "artifact_sha256": artifact["sha256"],
        "generation_id": RUN, "attempt_id": "f" * 32, "database_target_sha256": "d" * 64,
        "expected": 3, "held": binding["held"], "history_holds": binding["history_holds"],
        "staged_sha256": "e" * 64, "child_collections_verified": False}
    checkpoint.update(gate={"verdict": "ok_additive_verified_subset", "mark_missing_safe": False,
        "admission_scope": "colliers_partial_window_v1", "current_inventory_proof": binding},
        subset_ingest_attempt_id="f" * 32,
        partial_cursor_settlement={"state": "settled", "attempt_id": "f" * 32, "cursor": 1,
            "next_cursor": 6, "artifact_sha256": artifact["sha256"]},
        readback={"ok": True, "kind": "colliers_partial_window", "whole_source_coverage": False, "observation": observed})
    result = child["pipeline"]["source_results"][source]
    result.update(qualification="qualified_partial_subset", partial=True, whole_source_coverage=False,
                  emitted_count=3, held_count=2)
    parent["sources"][source]["state"] = "qualified_partial_subset"
    validation_path = evidence["series"] / "runs" / RUN / "pipeline/unit-0001/validation.json"
    validation = json.loads(validation_path.read_text())
    validation["colliers_partial_readback"] = copy.deepcopy(observed)
    raw = json.dumps(validation, separators=(",", ":")).encode()
    validation_path.write_bytes(raw)
    digest = hashlib.sha256(raw).hexdigest()
    child["pipeline"]["units"][0]["validation_sha256"] = digest
    for key in (source, setup["source2"]):
        child["pipeline"]["source_results"][key]["validation_sha256"] = digest
        parent["sources"][key]["pipeline_result"]["validation_sha256"] = digest
    if tamper == "generation": checkpoint["readback"]["observation"]["generation_id"] = "other"
    elif tamper == "held": binding["held_count"] = 1
    elif tamper == "cursor": checkpoint["partial_cursor_settlement"]["state"] = "publishing"
    elif tamper == "target": binding["database_target_sha256"] = "0" * 64
    evidence["save"]()
    result = read_pipeline(evidence, source_keys=[source, setup["source2"]])
    assert result["complete"] is False
    rows = {row["source_key"]: row for row in result["per_source_summaries"]}
    assert setup["source2"] in rows
    if tamper is None:
        assert rows[source]["partial"] is True and rows[source]["whole_source_coverage"] is False
        assert rows[source]["verified_listings"] == 3 and rows[source]["held_count"] == 2
    else:
        assert source not in rows and source in result["unverifiable_source_keys"]


@pytest.mark.parametrize("tamper", [None, "generation", "held", "worker", "target"])
def test_pipeline_lyon_partial_summary_preserves_verified_peer(evidence, tamper):
    setup = pipeline_evidence(evidence, primary_source="lyon-stahl")
    parent, child = setup["parent"], setup["child"]
    qualify_pipeline_second_source(evidence, setup)
    source = "lyon-stahl"
    checkpoint = child["sources"][source]
    artifact = checkpoint["artifact"]
    target = {"algorithm": "sha256", "value": "d" * 64}
    child["preflight"]["database_target"] = parent["database_target"] = target
    artifact.update(lyon_partial=True, staged_unique=4, path="lyon-stahl-partial/candidate-1.json")
    binding = {"schema": "lyon-search-partial-v1", "scope": "lyon_partial_search_v1", "source_key": source,
        "artifact_sha256": artifact["sha256"], "generation_id": RUN, "generation_started_at": child["started_at"],
        "producer_sha": SHA, "database_target_sha256": "d" * 64, "staged_sha256": "e" * 64,
        "source_sha256": "2" * 64, "source_main_sha256": "3" * 64, "preimage_sha256": "4" * 64,
        "attempt": 1, "held": ["held"], "held_count": 2, "emitted_count": 3,
        "original_source_outcome": "source_error", "whole_source_coverage": False}
    observed = {"ok": True, "outcome": "exact_commit", "artifact_sha256": artifact["sha256"],
        "generation_id": RUN, "attempt_id": "f" * 32, "database_target_sha256": "d" * 64,
        "expected": 3, "held": binding["held"], "staged_sha256": "e" * 64, "child_collections_verified": True}
    checkpoint.update(gate={"verdict": "ok_additive_verified_subset", "mark_missing_safe": False,
        "admission_scope": "lyon_partial_search_v1", "current_inventory_proof": binding},
        subset_ingest_attempt_id="f" * 32,
        lyon_partial_worker={"state": "settled", "attempt": 1, "sha256": artifact["sha256"]},
        lyon_identity_probe={"artifact_sha256": artifact["sha256"], "generation_id": RUN,
            "producer_sha": SHA, "database_target_sha256": "d" * 64, "staged_sha256": "e" * 64,
            "preimage_sha256": "4" * 64, "held": ["held"]},
        readback={"ok": True, "kind": "lyon_partial_search", "whole_source_coverage": False, "observation": observed})
    result = child["pipeline"]["source_results"][source]
    result.update(qualification="qualified_partial_subset", partial=True, whole_source_coverage=False,
                  emitted_count=3, held_count=2)
    parent["sources"][source]["state"] = "qualified_partial_subset"
    validation_path = evidence["series"] / "runs" / RUN / "pipeline/unit-0001/validation.json"
    validation = json.loads(validation_path.read_text())
    validation["lyon_partial_readback"] = copy.deepcopy(observed)
    raw = json.dumps(validation, separators=(",", ":")).encode()
    validation_path.write_bytes(raw)
    digest = hashlib.sha256(raw).hexdigest()
    child["pipeline"]["units"][0]["validation_sha256"] = digest
    for key in (source, setup["source2"]):
        child["pipeline"]["source_results"][key]["validation_sha256"] = digest
        parent["sources"][key]["pipeline_result"]["validation_sha256"] = digest
    if tamper == "generation": checkpoint["readback"]["observation"]["generation_id"] = "other"
    elif tamper == "held": binding["held_count"] = 0
    elif tamper == "worker": checkpoint["lyon_partial_worker"]["state"] = "publishing"
    elif tamper == "target": binding["database_target_sha256"] = "0" * 64
    evidence["save"]()
    result = read_pipeline(evidence, source_keys=[source, setup["source2"]])
    assert result["complete"] is False
    rows = {row["source_key"]: row for row in result["per_source_summaries"]}
    assert setup["source2"] in rows
    if tamper is None:
        assert rows[source]["partial"] is True and rows[source]["whole_source_coverage"] is False
        assert rows[source]["verified_listings"] == 3 and rows[source]["held_count"] == 2
        assert "transaction_breakdown" not in rows[source]
        assert rows[source]["transaction_breakdown_status"]["reason"] == "source_membership_not_transaction_authority"
    else:
        assert source not in rows and source in result["unverifiable_source_keys"]


def test_foreign_lyon_partial_marker_is_never_reported_as_complete(evidence):
    setup = pipeline_evidence(evidence)
    qualify_pipeline_second_source(evidence, setup)
    setup["child"]["sources"][SOURCE]["artifact"]["lyon_partial"] = True
    evidence["save"]()
    result = read_pipeline(evidence, source_keys=[SOURCE, setup["source2"]])
    assert SOURCE in result["unverifiable_source_keys"]
    assert [row["source_key"] for row in result["per_source_summaries"]] == [setup["source2"]]


def test_foreign_colliers_partial_marker_is_never_reported_as_complete(evidence):
    setup = pipeline_evidence(evidence)
    qualify_pipeline_second_source(evidence, setup)
    setup["child"]["sources"][SOURCE]["artifact"]["colliers_partial"] = True
    evidence["save"]()
    result = read_pipeline(evidence, source_keys=[SOURCE, setup["source2"]])
    assert SOURCE in result["unverifiable_source_keys"]
    assert [row["source_key"] for row in result["per_source_summaries"]] == [setup["source2"]]


def test_pyramid_singleton_hold_notifies_verified_peer_without_whole_watermark(evidence):
    setup = pipeline_evidence(evidence, second_source="pyramid-brokerage")
    child = setup["child"]
    child["sources"]["pyramid-brokerage"]["state"] = "pyramid_historical_guard_refused"
    child["pipeline"]["source_results"]["pyramid-brokerage"] = {
        "state": "failed", "reason": "pyramid_historical_identity_guard", "unit_id": "unit-0002"}
    child["pipeline"]["units"].append({"unit_id": "unit-0002", "sources": ["pyramid-brokerage"], "state": "source_held"})
    evidence["save"]()
    result = read_pipeline(evidence, source_keys=[SOURCE, "pyramid-brokerage"])
    assert result["verified"] is True and result["complete"] is False
    assert result["failed_source_keys"] == ["pyramid-brokerage"]
    assert [row["source_key"] for row in result["per_source_summaries"]] == [SOURCE]
    assert "verified_listings" not in result


@pytest.mark.parametrize("tamper", ["staged", "artifact", "generation", "held", "invalid", "coverage", "missing",
                                    "artifact_missing", "artifact_malformed", "readback_missing", "readback_malformed",
                                    "parent_complete", "parent_complete_bad_report", "zero_held_readback_marker",
                                    "zero_held_gate_marker", "zero_held_report_marker", "excluded_identities",
                                    "inventory_malformed", "inventory_readback_bad", "source_state", "ingest_rc"])
def test_pipeline_jll_partial_receipt_reports_only_qualified_peers(evidence, tamper):
    setup = pipeline_evidence(evidence, primary_source="jll-investor")
    source = "jll-investor"
    parent, child = setup["parent"], setup["child"]
    checkpoint = child["sources"][source]
    artifact = checkpoint["artifact"]
    child["preflight"]["database_target"] = {"algorithm": "sha256", "value": "d" * 64}
    parent["database_target"] = child["preflight"]["database_target"]
    artifact.update(jll_partial=True, staged_unique=4)
    binding = {"schema": "jll-investor-partial-v1", "scope": "jll_investor_partial_v1",
               "artifact_sha256": artifact["sha256"], "generation_id": RUN,
               "collector_git_sha": SHA, "database_target_sha256": "d" * 64,
               "staged_sha256": "e" * 64, "held": ["investor:held"], "held_count": 1,
               "emitted_count": 3, "excluded_source_identities": "unknown",
               "whole_source_coverage": False}
    observation = {"artifact_sha256": artifact["sha256"], "generation_id": RUN,
                   "staged_sha256": "e" * 64, "expected": 3, "held": ["investor:held"],
                   "invalid": [], "ok": True}
    checkpoint["gate"] = {"verdict": "ok_additive_verified_subset", "mark_missing_safe": False,
                          "current_inventory_proof": binding}
    checkpoint["readback"].update(kind="jll_investor_partial", observation=observation,
                                  whole_source_coverage=False)
    qualify_pipeline_second_source(evidence, setup)
    peer = child["sources"][setup["source2"]]
    peer["artifact"].pop("jll_partial", None)
    peer["artifact"]["staged_unique"] = 3
    parent["sources"][source]["state"] = "qualified_partial_subset"
    validation_path = evidence["series"] / "runs" / RUN / "pipeline/unit-0001/validation.json"
    validation = json.loads(validation_path.read_text())
    validation["jll_partial_readback"] = observation
    raw = json.dumps(validation, separators=(",", ":")).encode()
    validation_path.write_bytes(raw)
    digest = hashlib.sha256(raw).hexdigest()
    child["pipeline"]["units"][0]["validation_sha256"] = digest
    for key in (source, setup["source2"]):
        child["pipeline"]["source_results"][key]["validation_sha256"] = digest
        parent["sources"][key]["pipeline_result"]["validation_sha256"] = digest
    evidence["save"]()
    result = read_pipeline(evidence, source_keys=[source, setup["source2"]])
    jll = next(row for row in result["per_source_summaries"] if row["source_key"] == source)
    assert jll["partial"] is True
    assert jll["whole_source_coverage"] is False
    assert jll["verified_listings"] == 3
    assert jll["held_count"] == 1
    assert jll["excluded_source_identities"] == "unknown"
    assert result["complete"] is False
    assert result["qualified_subset_source_keys"] == [source]
    assert any(row["source_key"] == setup["source2"] for row in result["per_source_summaries"])
    if tamper in {"zero_held_readback_marker", "zero_held_gate_marker", "zero_held_report_marker"}:
        parent["sources"][source]["state"] = "complete"
        artifact["jll_partial"] = False
        artifact["staged_unique"] = 3
        binding.update(held=[], held_count=0)
        observation["held"] = []
        if tamper == "zero_held_readback_marker":
            checkpoint["gate"] = {}
        else:
            checkpoint["readback"].pop("kind")
            if tamper == "zero_held_report_marker":
                checkpoint["gate"] = {}
        raw = json.dumps(validation, separators=(",", ":")).encode()
        validation_path.write_bytes(raw)
        digest = hashlib.sha256(raw).hexdigest()
        child["pipeline"]["units"][0]["validation_sha256"] = digest
        for key in (source, setup["source2"]):
            child["pipeline"]["source_results"][key]["validation_sha256"] = digest
            parent["sources"][key]["pipeline_result"]["validation_sha256"] = digest
    elif tamper in {"parent_complete", "parent_complete_bad_report"}:
        parent["sources"][source]["state"] = "complete"
        if tamper == "parent_complete_bad_report":
            validation["jll_partial_readback"] = {**observation, "generation_id": "other"}
            raw = json.dumps(validation, separators=(",", ":")).encode()
            validation_path.write_bytes(raw)
            digest = hashlib.sha256(raw).hexdigest()
            child["pipeline"]["units"][0]["validation_sha256"] = digest
            for key in (source, setup["source2"]):
                child["pipeline"]["source_results"][key]["validation_sha256"] = digest
                parent["sources"][key]["pipeline_result"]["validation_sha256"] = digest
    elif tamper == "coverage":
        binding["whole_source_coverage"] = True
    elif tamper == "excluded_identities":
        binding["excluded_source_identities"] = "none"
    elif tamper == "inventory_malformed":
        artifact["inventory_only"] = "malformed"
    elif tamper == "inventory_readback_bad":
        checkpoint["readback"]["inventory_only"] = {"expected_active": 1, "ok": True}
    elif tamper == "source_state":
        checkpoint["state"] = "gated"
    elif tamper == "ingest_rc":
        checkpoint["ingest"] = {"rc": "bad"}
    elif tamper in {"artifact_missing", "artifact_malformed", "readback_missing", "readback_malformed"}:
        key, variant = tamper.split("_")
        if variant == "missing":
            checkpoint.pop(key)
        else:
            checkpoint[key] = "malformed"
    else:
        if tamper == "missing":
            del validation["jll_partial_readback"]
        else:
            field, value = {"staged": ("staged_sha256", "f" * 64),
                            "artifact": ("artifact_sha256", "f" * 64),
                            "generation": ("generation_id", "other"),
                            "held": ("held", []), "invalid": ("invalid", ["bad"])}[tamper]
            validation["jll_partial_readback"] = {**observation, field: value}
        raw = json.dumps(validation, separators=(",", ":")).encode()
        validation_path.write_bytes(raw)
        digest = hashlib.sha256(raw).hexdigest()
        child["pipeline"]["units"][0]["validation_sha256"] = digest
        for key in (source, setup["source2"]):
            child["pipeline"]["source_results"][key]["validation_sha256"] = digest
            parent["sources"][key]["pipeline_result"]["validation_sha256"] = digest
    evidence["save"]()
    result = read_pipeline(evidence, source_keys=[source, setup["source2"]])
    assert result["complete"] is False
    assert result["unverifiable_source_keys"] == [source]
    assert result["failed_source_keys"] == [source]
    assert [row["source_key"] for row in result["per_source_summaries"]] == [setup["source2"]]
    # A corrupted unit report is shared evidence failure and remains global.
    validation_path.write_bytes(b"{}")
    with pytest.raises(REFUSED):
        read_pipeline(evidence, source_keys=[source, setup["source2"]])


def test_pipeline_legacy_complete_jll_keeps_normal_qualification(evidence):
    setup = pipeline_evidence(evidence, primary_source="jll-investor")
    qualify_pipeline_second_source(evidence, setup)
    result = read_pipeline(evidence, source_keys=["jll-investor", setup["source2"]])
    assert result["complete"] is True
    assert result["failed_source_keys"] == []
    assert result["unverifiable_source_keys"] == []
    assert [row["source_key"] for row in result["per_source_summaries"]] == ["jll-investor", setup["source2"]]


def test_jll_singleton_hold_notifies_verified_peer_without_whole_watermark(evidence):
    setup = pipeline_evidence(evidence, second_source="jll")
    child = setup["child"]
    child["sources"]["jll"]["state"] = "jll_image_guard_refused"
    child["pipeline"]["source_results"]["jll"] = {
        "state": "failed", "reason": "jll_image_guard_refusal", "unit_id": "unit-0002"}
    child["pipeline"]["units"].append({"unit_id": "unit-0002", "sources": ["jll"], "state": "source_held"})
    evidence["save"]()
    result = read_pipeline(evidence, source_keys=[SOURCE, "jll"])
    assert result["verified"] is True and result["complete"] is False
    assert result["failed_source_keys"] == ["jll"]
    assert [row["source_key"] for row in result["per_source_summaries"]] == [SOURCE]
    assert "verified_listings" not in result


@pytest.mark.parametrize("tamper", [None, "attempt", "target", "pending", "identity_type", "binding_type", "ingest_type"])
def test_pipeline_franklin_partial_summary_preserves_verified_peer(evidence, tamper):
    setup = pipeline_evidence(evidence, primary_source="franklin-street")
    parent, child = setup["parent"], setup["child"]
    qualify_pipeline_second_source(evidence, setup)
    source = "franklin-street"
    checkpoint = child["sources"][source]
    artifact = checkpoint["artifact"]
    target = {"algorithm": "sha256", "value": "d" * 64}
    child["preflight"]["database_target"] = parent["database_target"] = target
    artifact.update(franklin_partial=True, staged_unique=4, path="franklin-site.json")
    binding = {"schema": "franklin-site-partial-v1", "scope": "franklin_site_partial_v1", "source_key": source,
        "artifact_sha256": artifact["sha256"], "source_artifact_sha256": "1" * 64, "generation_id": RUN,
        "collector_git_sha": SHA, "producer_sha": SHA, "database_target_sha256": "d" * 64, "staged_sha256": "e" * 64,
        "held": ["held"], "held_count": 1, "emitted_count": 3, "buildout_pending": 2,
        "held_observations": 1, "identity_uncertainty": {"siteToBuildout": "unresolved"},
        "whole_source_coverage": False}
    observed = {"ok": True, "invalid": [], "expected": 3, "held": binding["held"],
        "artifact_sha256": artifact["sha256"], "generation_id": RUN, "attempt_id": "f" * 32,
        "database_target_sha256": "d" * 64, "staged_sha256": "e" * 64, "matching_jobs": 1}
    checkpoint.update(gate={"verdict": "ok_additive_verified_subset", "mark_missing_safe": False,
        "admission_scope": "franklin_site_partial_v1", "current_inventory_proof": binding},
        franklin_original={"sha256": "1" * 64}, subset_ingest_attempt_id="f" * 32,
        readback={"ok": True, "kind": "franklin_site_partial", "whole_source_coverage": False,
                  "observation": observed})
    result = child["pipeline"]["source_results"][source]
    result.update(qualification="qualified_partial_subset", partial=True, whole_source_coverage=False,
                  emitted_count=3, held_count=1, buildout_pending=2, held_observations=1,
                  identity_uncertainty={"siteToBuildout": "unresolved"})
    parent["sources"][source]["state"] = "qualified_partial_subset"
    validation_path = evidence["series"] / "runs" / RUN / "pipeline/unit-0001/validation.json"
    validation = json.loads(validation_path.read_text())
    validation["franklin_partial_readback"] = copy.deepcopy(observed)
    raw = json.dumps(validation, separators=(",", ":")).encode()
    validation_path.write_bytes(raw)
    digest = hashlib.sha256(raw).hexdigest()
    child["pipeline"]["units"][0]["validation_sha256"] = digest
    for key in (source, setup["source2"]):
        child["pipeline"]["source_results"][key]["validation_sha256"] = digest
        parent["sources"][key]["pipeline_result"]["validation_sha256"] = digest
    if tamper == "attempt": checkpoint["subset_ingest_attempt_id"] = "0" * 32
    elif tamper == "target": binding["database_target_sha256"] = "0" * 64
    elif tamper == "pending": result["buildout_pending"] = 0
    elif tamper == "identity_type": binding["identity_uncertainty"] = 1
    elif tamper == "binding_type": checkpoint["gate"]["current_inventory_proof"] = 1
    elif tamper == "ingest_type": checkpoint["ingest"] = 1
    evidence["save"]()
    result = read_pipeline(evidence, source_keys=[source, setup["source2"]])
    rows = {row["source_key"]: row for row in result["per_source_summaries"]}
    assert setup["source2"] in rows and result["complete"] is False
    if tamper is None:
        assert rows[source]["partial"] is True and rows[source]["whole_source_coverage"] is False
        assert rows[source]["verified_listings"] == 3 and rows[source]["buildout_pending"] == 2
        assert "transaction_breakdown" not in rows[source]
    else:
        assert source not in rows and source in result["unverifiable_source_keys"]


def test_colliers_multiwindow_notification_counts_verified_units_and_keeps_peer(evidence, monkeypatch):
    import cre_checkpoint_series as series

    test_pipeline_colliers_partial_summary_preserves_verified_peer(evidence, None)
    parent = evidence["values"]["parent"]
    child = evidence["values"]["child"]
    checkpoint = child["sources"]["colliers"]
    pipeline = child["pipeline"]
    original = pipeline["units"][0]
    original["sources"] = ["cbre"]
    source_result = pipeline["source_results"]["colliers"]
    validation_raw = (evidence["series"] / "runs" / RUN / original["validation_path"]).read_bytes()
    entries = []
    for index, unit_num in ((1, 2), (2, 3)):
        unit = copy.deepcopy(original)
        unit.update(unit_id=f"unit-{unit_num:04d}", sources=["colliers"],
                    validation_path=f"pipeline/unit-{unit_num:04d}/validation.json")
        path = evidence["series"] / "runs" / RUN / unit["validation_path"]
        path.parent.mkdir(parents=True, mode=0o700)
        path.write_bytes(validation_raw)
        path.chmod(0o600)
        pipeline["units"].append(unit)
        result = copy.deepcopy(source_result)
        result.update(unit_id=unit["unit_id"], validation_path=unit["validation_path"])
        entries.append({"state": "verified", "unit_id": unit["unit_id"], "result": result})
    checkpoint["partial_windows"] = entries
    checkpoint["colliers_partial_worker"] = {"window_index": 2}
    checkpoint["artifact"]["path"] = "colliers-partial/window-1-2-artifact.json"
    pipeline["source_results"]["colliers"] = entries[-1]["result"]
    parent["sources"]["colliers"]["pipeline_result"] = entries[-1]["result"]
    monkeypatch.setattr(series, "pipeline_source_qualified", lambda *_args, **_kwargs: True)
    evidence["save"]()
    result = read_pipeline(evidence, source_keys=["colliers", "cbre"])
    rows = {row["source_key"]: row for row in result["per_source_summaries"]}
    assert rows["colliers"]["verified_listings"] == 6
    assert rows["colliers"]["held_count"] == 4
    assert rows["colliers"]["whole_source_coverage"] is False
    assert "cbre" in rows
    checkpoint["partial_window_terminal"] = {"colliers_partial_worker": {"state": "failed", "rc": 1}}
    pipeline["source_results"]["colliers"]["terminal_stop"] = "worker_failed"
    parent["sources"]["colliers"]["pipeline_result"]["terminal_stop"] = "worker_failed"
    evidence["save"]()
    result = read_pipeline(evidence, source_keys=["colliers", "cbre"])
    rows = {row["source_key"]: row for row in result["per_source_summaries"]}
    assert rows["colliers"]["terminal_stop"] == "worker_failed"
    assert rows["colliers"]["verified_listings"] == 6 and "cbre" in rows
    monkeypatch.setattr(series, "pipeline_source_qualified", lambda *_args, **_kwargs: False)
    result = read_pipeline(evidence, source_keys=["colliers", "cbre"])
    rows = {row["source_key"]: row for row in result["per_source_summaries"]}
    assert "colliers" not in rows and "colliers" in result["unverifiable_source_keys"]
    assert "cbre" in rows


@pytest.mark.parametrize("tamper", [
    "none", "complete", "missing_reproof", "stale_reproof", "missing_report", "complete_claim", "missing_gate",
    "unconfirmed", "unconfirmed_mismatch", "unconfirmed_overclaim", "unconfirmed_injection",
])
def test_colliers_main_summary_requires_exact_unavailable_reproof(evidence, tamper):
    source = "colliers-main"
    setup = pipeline_evidence(evidence, primary_source=source)
    parent, child = setup["parent"], setup["child"]
    checkpoint = child["sources"][source]
    artifact, readback = checkpoint["artifact"], checkpoint["readback"]
    result = child["pipeline"]["source_results"][source]
    held = {"artifact_sha256": artifact["sha256"], "generation_id": RUN, "unavailable_count": 2, "identity_conflict_count": 1}
    is_unconfirmed = tamper in {"unconfirmed", "unconfirmed_mismatch", "unconfirmed_overclaim"}
    if is_unconfirmed:
        held.update(unavailable_count=0, unconfirmed_count=17)
    if tamper != "complete":
        artifact["colliers_main_held"] = held
        checkpoint["gate"] = {"verdict": "ok", "mark_missing_safe": False, "baseline_update_safe": False}
        readback["colliers_main_held"] = dict(held)
        readback["whole_source_coverage"] = False
        result.update(qualification="qualified_partial_subset", partial=True, whole_source_coverage=False,
                      emitted_count=3, unavailable_count=held["unavailable_count"], identity_conflict_count=1,
                      held_count=18 if is_unconfirmed else 3)
        if is_unconfirmed:
            result["unconfirmed_count"] = 17
        parent["sources"][source]["state"] = "qualified_partial_subset"
        clock = child["started_at"]
        clocks = {key: clock for key in ("earliest_inventory_observed_at", "latest_inventory_observed_at",
                                         "earliest_detail_observed_at", "latest_detail_observed_at")}
        readback.update(clocks, evidence_class="strict_detail")
        readback["inventory_fingerprint"] = {"sourceId": source, "publicationStatus": "partial", "rowCount": 3,
                                             "maxRowUpdatedAt": clock, "maxObservationAt": clock}
        path = evidence["series"] / "runs" / RUN / result["validation_path"]
        report = json.loads(path.read_text())
        report["queries"]["freshness_generations"] = [{
            "source_key": source, "generation_id": RUN, "active": "3", "persisted_inventory_observed": "3",
            "evidence_class": "strict_detail", **clocks,
        }]
        report["queries"]["inventory_generation_fingerprints"] = [{
            "source_key": source, "row_count": "3", "max_row_updated_at": clock, "max_observation_at": clock,
        }]
        if tamper == "missing_report":
            report["queries"]["freshness_generations"] = []
        raw = json.dumps(report, separators=(",", ":")).encode()
        path.write_bytes(raw)
        digest = hashlib.sha256(raw).hexdigest()
        result["validation_sha256"] = digest
        child["pipeline"]["units"][0]["validation_sha256"] = digest
    if tamper == "missing_reproof":
        del readback["colliers_main_held"]
    elif tamper == "stale_reproof":
        readback["colliers_main_held"]["generation_id"] = "stale"
    elif tamper == "complete_claim":
        parent["sources"][source]["state"] = "complete"
    elif tamper == "missing_gate":
        del checkpoint["gate"]["baseline_update_safe"]
    elif tamper == "unconfirmed_mismatch":
        readback["colliers_main_held"]["unconfirmed_count"] = 18
    elif tamper == "unconfirmed_overclaim":
        result["unconfirmed_count"] = 18
    elif tamper == "unconfirmed_injection":
        result["unconfirmed_count"] = None
    evidence["save"]()
    observed = read_pipeline(evidence, source_keys=[source, setup["source2"]])
    by_source = {row["source_key"]: row for row in observed["per_source_summaries"]}
    if tamper in {"none", "complete", "unconfirmed"}:
        assert by_source[source]["verified_listings"] == 3
        if tamper in {"none", "unconfirmed"}:
            assert observed["qualified_subset_source_keys"] == [source]
            assert by_source[source]["partial"] is True
            assert by_source[source]["whole_source_coverage"] is False
            assert by_source[source]["unavailable_count"] == (0 if is_unconfirmed else 2)
            assert by_source[source]["identity_conflict_count"] == 1
            if is_unconfirmed:
                assert by_source[source]["unconfirmed_count"] == 17
                assert by_source[source]["held_count"] == 18
        else:
            assert observed["qualified_subset_source_keys"] == []
            assert not by_source[source].get("partial")
    else:
        assert source in observed["failed_source_keys"]
        assert source in observed["unverifiable_source_keys"]
        assert source not in by_source


@pytest.mark.parametrize("parent_state", ["qualified_partial_subset", "complete"])
def test_cushman_pipeline_summary_requires_partial_parent_and_exact_readback(evidence, parent_state):
    from cushman.partial import SCHEMA, SCOPE, SOURCE as cushman, VERDICT

    setup = pipeline_evidence(evidence, primary_source=cushman)
    parent, child = setup["parent"], setup["child"]
    checkpoint = child["sources"][cushman]
    artifact, readback = checkpoint["artifact"], checkpoint["readback"]
    result = child["pipeline"]["source_results"][cushman]
    clock = child["started_at"]
    clocks = {"earliest_inventory_observed_at": clock, "latest_inventory_observed_at": clock,
              "earliest_detail_observed_at": None, "latest_detail_observed_at": None}
    artifact.update(cushman_partial=True, freshness_generation_id=RUN)
    binding = {"schema": SCHEMA, "scope": SCOPE, "source_key": cushman, "generation_id": RUN,
               "artifact_sha256": artifact["sha256"], "whole_source_coverage": False,
               "emitted_count": 3, "held_count": 2}
    checkpoint["gate"] = {"verdict": VERDICT, "admission_scope": SCOPE,
                          "mark_missing_safe": False, "current_inventory_proof": binding}
    readback.update(clocks, kind=SCOPE, evidence_class="authoritative_inventory_feed",
                    whole_source_coverage=False, latest_inventory_batch_active=3, generation_id=RUN,
                    inventory_fingerprint={"sourceId": cushman, "publicationStatus": "partial", "rowCount": 3,
                                           "maxRowUpdatedAt": clock, "maxObservationAt": clock})
    result.update(qualification="qualified_partial_subset", partial=True, whole_source_coverage=False,
                  emitted_count=3, held_count=2)
    parent["sources"][cushman]["state"] = parent_state
    path = evidence["series"] / "runs" / RUN / result["validation_path"]
    report = json.loads(path.read_text())
    report["queries"]["freshness_generations"] = [{
        "source_key": cushman, "generation_id": RUN, "active": "3", "persisted_inventory_observed": "3",
        "evidence_class": "authoritative_inventory_feed", **clocks,
    }]
    report["queries"]["inventory_generation_fingerprints"] = [{
        "source_key": cushman, "row_count": "3", "max_row_updated_at": clock, "max_observation_at": clock,
    }]
    raw = json.dumps(report, separators=(",", ":")).encode()
    path.write_bytes(raw)
    digest = hashlib.sha256(raw).hexdigest()
    result["validation_sha256"] = digest
    child["pipeline"]["units"][0]["validation_sha256"] = digest
    evidence["save"]()
    observed = read_pipeline(evidence, source_keys=[cushman, setup["source2"]])
    rows = {row["source_key"]: row for row in observed["per_source_summaries"]}
    if parent_state == "complete":
        assert cushman in observed["unverifiable_source_keys"]
        assert cushman not in rows
    else:
        assert observed["qualified_subset_source_keys"] == [cushman]
        assert rows[cushman]["verified_listings"] == 3
        assert rows[cushman]["held_count"] == 2
        assert "transaction_breakdown" not in rows[cushman]


@pytest.mark.parametrize("tamper", [None, "foreign_attempt", "lost_scope", "overreported_provisional", "false_complete"])
def test_dealflow_shortfall_exposes_only_exact_positives_and_keeps_peer(evidence, tamper):
    from source_fields.cbre_dealflow_checkpoint import REPORT_KEY, SCOPE, VERDICT

    source = "cbre-dealflow"
    setup = pipeline_evidence(evidence, primary_source=source)
    qualify_pipeline_second_source(evidence, setup)
    parent, child = setup["parent"], setup["child"]
    checkpoint = child["sources"][source]
    artifact = checkpoint["artifact"]
    target = {"algorithm": "sha256", "value": "d" * 64}
    child["preflight"]["database_target"] = parent["database_target"] = target
    artifact.update(dealflow_shortfall=True, staged_unique=4)
    binding = {"schema": SCOPE, "scope": SCOPE, "source_key": source, "artifact_sha256": artifact["sha256"],
               "generation_id": RUN, "database_target_sha256": target["value"], "canonical_count": 4,
               "provisional_count": 2, "whole_source_coverage": False, "collector_git_sha": SHA}
    observed = {"kind": SCOPE, "ok": True, "outcome": "exact_commit", "artifact_sha256": artifact["sha256"],
                "generation_id": RUN, "attempt_id": "f" * 32, "database_target_sha256": target["value"],
                "whole_source_coverage": False, "expected": 4, "emitted": 3, "held": 1, "provisional_held": 2,
                "sale": 3, "lease": 1, "both": 1, "inserted": 1}
    checkpoint.update(gate={"verdict": VERDICT, "raw_verdict": "hold", "mark_missing_safe": False,
                           "admission_scope": SCOPE, "current_inventory_proof": binding}, subset_ingest_attempt_id="f" * 32,
                      readback={"ok": True, "kind": SCOPE, "whole_source_coverage": False, "observation": observed})
    result = child["pipeline"]["source_results"][source]
    result.update(qualification="qualified_partial_subset", partial=True, whole_source_coverage=False,
                  emitted_count=3, held_count=3)
    parent["sources"][source]["state"] = "qualified_partial_subset"
    rewrite_pipeline_validation(evidence, setup, lambda report: report.update({REPORT_KEY: copy.deepcopy(observed)}))
    if tamper == "foreign_attempt":
        observed["attempt_id"] = "e" * 32
    elif tamper == "lost_scope":
        observed["whole_source_coverage"] = True
    elif tamper == "overreported_provisional":
        observed["provisional_held"] = 3
    elif tamper == "false_complete":
        parent["sources"][source]["state"] = "complete"
    evidence["save"]()
    summary = read_pipeline(evidence, source_keys=[source, setup["source2"]])
    rows = {row["source_key"]: row for row in summary["per_source_summaries"]}
    assert summary["complete"] is False
    assert setup["source2"] in rows
    if tamper is None:
        assert rows[source]["verified_listings"] == rows[source]["emitted_count"] == 3
        assert rows[source]["held_count"] == 3 and rows[source]["inventory_count"] == 6
        assert rows[source]["partial"] is True and rows[source]["whole_source_coverage"] is False
        assert rows[source]["transaction_breakdown"] == {
            "sale": 3, "lease": 1, "both": 1, "measurement": "current_staged_inventory_transaction_types"}
    else:
        assert source not in rows and source in summary["unverifiable_source_keys"]


@pytest.mark.parametrize("tamper", [None, "protected", "false_complete"])
def test_pipeline_essex_hold_keeps_exact_peer_count(evidence, tamper):
    from cre_current_inventory_admission import configuration
    from cre_essex_identity import POSITIVE_SCHEMA, POSITIVE_SCOPE

    source = "essex-realty"
    setup = pipeline_evidence(evidence, primary_source=source)
    qualify_pipeline_second_source(evidence, setup)
    parent, child = setup["parent"], setup["child"]
    for manifest in (parent, child):
        manifest["config"].update(page_cap=0, max_items=0, additive=True, mark_missing=False, status_activation=False,
                                  current_inventory_admissions={source: configuration(source)})
    child["preflight"]["database_target"] = {"algorithm": "sha256", "value": "d"*64}
    parent["database_target"] = child["preflight"]["database_target"]
    checkpoint = child["sources"][source]
    artifact = checkpoint["artifact"]
    artifact.update(essex_positive_partial=True, staged_unique=5)
    partition = {"artifact_sha256": artifact["sha256"], "generation_id": RUN, "producer_sha": SHA,
                 "database_target_sha256": "d"*64, "staged_count": 5, "staged_sha256": "e"*64,
                 "held_count": 2, "peer_count": 3, "partner_witness_sha256": "f"*64,
                 "peer_staged_sha256": "0"*64, "preseal_report_sha256": "1"*64, "coverage_gate_sha256": "2"*64}
    checkpoint["identity_preseal"] = {"sha256": "1"*64, "peer_partition": partition}
    binding = {**{k: v for k, v in partition.items() if k != "peer_count"},
               "schema": POSITIVE_SCHEMA, "scope": POSITIVE_SCOPE, "source_key": source, "base_inventory_sha256": "3"*64,
               "emitted_count": 3, "whole_source_coverage": False}
    attempt = checkpoint["subset_ingest_attempt_id"] = "a"*32
    observation = {"binding": binding, "attempt_id": attempt, "expected": 3,
                   "invalid": [], "protected_unchanged": tamper != "protected", "ok": True}
    checkpoint["gate"] = {"verdict": "ok_additive_verified_subset", "mark_missing_safe": False,
                          "admission_scope": POSITIVE_SCOPE, "current_inventory_proof": binding}
    checkpoint["readback"].update(kind="essex_positive_peers", observation=observation, whole_source_coverage=False)
    result = child["pipeline"]["source_results"][source]
    result.update(qualification="qualified_partial_subset", partial=True, whole_source_coverage=False,
                  emitted_count=3, held_count=2)
    parent["sources"][source]["state"] = "complete" if tamper == "false_complete" else "qualified_partial_subset"
    validation_path = evidence["series"] / "runs" / RUN / "pipeline/unit-0001/validation.json"
    validation = json.loads(validation_path.read_bytes())
    validation["essex_positive_readback"] = observation
    raw = json.dumps(validation, separators=(",", ":")).encode()
    validation_path.write_bytes(raw)
    digest = hashlib.sha256(raw).hexdigest()
    child["pipeline"]["units"][0]["validation_sha256"] = digest
    for key in (source, setup["source2"]):
        child["pipeline"]["source_results"][key]["validation_sha256"] = digest
        parent["sources"][key]["pipeline_result"]["validation_sha256"] = digest
    evidence["save"]()
    from cre_essex_identity import (
        positive_binding_matches,
        positive_child,
        positive_readback_matches,
    )

    assert positive_binding_matches(checkpoint, child["run_id"])
    assert positive_child(child)
    assert positive_readback_matches(checkpoint, child["run_id"], observation) is (tamper != "protected")
    notification = read_pipeline(evidence, source_keys=[source, setup["source2"]])
    peers = {row["source_key"]: row for row in notification["per_source_summaries"]}
    assert setup["source2"] in peers and notification["complete"] is False
    if tamper is None:
        assert peers[source]["verified_listings"] == 3 and peers[source]["held_count"] == 2
        assert peers[source]["transaction_breakdown"]["sale"] == 3
    else:
        assert source not in peers and source in notification["unverifiable_source_keys"]


@pytest.mark.parametrize("tamper", [None, "attempt", "target", "count", "readback", "legacy", "types", "bool", "overlap", "stale"])
def test_pipeline_matthews_partial_summary_preserves_verified_peer(evidence, tamper):
    setup = pipeline_evidence(evidence, primary_source="matthews")
    parent, child = setup["parent"], setup["child"]
    qualify_pipeline_second_source(evidence, setup)
    source = "matthews"
    checkpoint = child["sources"][source]
    artifact = checkpoint["artifact"]
    target = {"algorithm": "sha256", "value": "d" * 64}
    child["preflight"]["database_target"] = parent["database_target"] = target
    artifact.update(matthews_partial=True, staged_unique=3)
    binding = {"schema": "matthews-existing-parent-partial-v1", "scope": "matthews_existing_parent_partial_v1",
        "source_key": source, "artifact_sha256": artifact["sha256"], "candidate_sha256": "2" * 64,
        "source_artifact_sha256": "1" * 64, "generation_id": RUN, "producer_sha": SHA,
        "database_target_sha256": "d" * 64, "candidate_count": 3, "source_held_count": 1,
        "whole_source_coverage": False}
    warning = [{"transaction":"sale","reason":"held_receipt_counts_unverified","reported":[0,0,0],"verified":[1,0,0]}]
    binding["receipt_warnings"] = warning
    observed = {"occupied_jobs":1,"matching_jobs":1,"verified_jobs":1,"held":["held"],"updated":["saved"],
        "held_reasons":{"held":"identity_conflict_or_unknown"},"artifact_sha256":artifact["sha256"],
        "generation_id":RUN,"attempt_id":"f"*32,"database_target_sha256":"d"*64,
        "candidate_count":3,"source_held_count":1,"whole_source_coverage":False}
    artifact["finished_at"] = child["finished_at"]
    if tamper != "legacy":
        observed["updated_transactions"] = {"sale": 0, "lease": 1}
    if tamper == "types":
        observed["updated_transactions"]["sale"] = 2
    elif tamper == "bool":
        observed["updated_transactions"]["lease"] = True
    elif tamper == "overlap":
        observed["updated"] = ["held"]
    elif tamper == "stale":
        artifact["finished_at"] = "2020-01-01T00:00:00Z"
    checkpoint.update(gate={"verdict":"ok_additive_verified_subset","mark_missing_safe":False,
        "admission_scope":"matthews_existing_parent_partial_v1","current_inventory_proof":binding},
        attempts=[{"rejected_artifact_sha256":"1"*64,"matthews_partial_candidate":{"gate_sha256":artifact["sha256"],
            "sha256":"2"*64,"original_sha256":"1"*64,"candidate_count":3,"held_count":1,"receipt_warnings":warning}}],
        subset_ingest_attempt_id="f"*32,
        readback={"ok":True,"kind":"matthews_existing_parent_partial","whole_source_coverage":False,"observation":observed})
    result=child["pipeline"]["source_results"][source]
    result.update(qualification="qualified_partial_subset",partial=True,whole_source_coverage=False,
                  emitted_count=1,held_count=1,unchanged_count=1,candidate_count=3,source_held_count=1,receipt_warnings=warning)
    parent["sources"][source]["state"]="qualified_partial_subset"
    validation_path=evidence["series"]/"runs"/RUN/"pipeline/unit-0001/validation.json"
    validation=json.loads(validation_path.read_text()); validation["matthews_partial_readback"]=copy.deepcopy(observed)
    raw=json.dumps(validation,separators=(",", ":")).encode(); validation_path.write_bytes(raw)
    digest=hashlib.sha256(raw).hexdigest(); child["pipeline"]["units"][0]["validation_sha256"]=digest
    for key in (source,setup["source2"]):
        child["pipeline"]["source_results"][key]["validation_sha256"]=digest
        parent["sources"][key]["pipeline_result"]["validation_sha256"]=digest
    if tamper=="attempt": checkpoint["subset_ingest_attempt_id"]="0"*32
    elif tamper=="target": binding["database_target_sha256"]="0"*64
    elif tamper=="count": result["emitted_count"]=3
    elif tamper=="readback": observed["verified_jobs"]=0
    evidence["save"]()
    summary=read_pipeline(evidence,source_keys=[source,setup["source2"]])
    rows={row["source_key"]:row for row in summary["per_source_summaries"]}
    assert setup["source2"] in rows and summary["complete"] is False
    if tamper in ("legacy", "types", "bool", "overlap", "stale"):
        assert rows[source]["verified_listings"] == 1
        assert rows[source]["transaction_breakdown_status"]["status"] == "unavailable"
        assert "transaction_breakdown" not in rows[source]
    elif tamper is None:
        assert rows[source]["transaction_breakdown_status"]["status"] == "verified"
        assert rows[source]["transaction_breakdown"] == {
            "sale": 0, "lease": 1, "both": 0, "measurement": "current_staged_inventory_transaction_types",
        }
        assert rows[source]["partial"] is True and rows[source]["whole_source_coverage"] is False
        assert rows[source]["verified_listings"]==1
        assert rows[source]["receipt_warnings"] == warning
    else:
        assert source not in rows and source in summary["unverifiable_source_keys"]


@pytest.mark.parametrize("tamper", [None, "receipt", "target", "attempt"])
def test_serial_matthews_notification_requires_bound_receipt_and_discloses_scope(evidence, monkeypatch, tamper):
    import cre_checkpoint_series

    monkeypatch.setattr(cre_checkpoint_series, "_child_succeeded", lambda child, config: True)
    values = evidence["values"]
    parent, child = values["parent"], values["child"]
    source = "matthews"
    parent["config"]["sources"] = child["config"]["sources"] = [source]
    parent["status"] = child["status"] = values["control"]["status"] = "qualified_partial_subset"
    parent["sources"][source] = parent["sources"].pop(SOURCE)
    child["sources"][source] = child["sources"].pop(SOURCE)
    parent["sources"][source].update(state="qualified_partial_subset", checkpoint_status=child["status"])
    target = {"algorithm": "sha256", "value": "d" * 64}
    parent["database_target"] = child["preflight"]["database_target"] = target
    checkpoint = child["sources"][source]
    artifact = checkpoint["artifact"]
    artifact.update(matthews_partial=True, staged_unique=3)
    binding = {"schema": "matthews-existing-parent-partial-v1", "scope": "matthews_existing_parent_partial_v1",
        "source_key": source, "artifact_sha256": artifact["sha256"], "candidate_sha256": "2" * 64,
        "source_artifact_sha256": "1" * 64, "generation_id": RUN, "producer_sha": SHA,
        "database_target_sha256": "d" * 64, "candidate_count": 3, "source_held_count": 1,
        "whole_source_coverage": False}
    warning = [{"transaction":"sale","reason":"held_receipt_counts_unverified","reported":[0,0,0],"verified":[1,0,0]}]
    binding["receipt_warnings"] = warning
    observed = {"occupied_jobs": 1, "matching_jobs": 1, "verified_jobs": 1, "held": ["new"],
        "updated": ["saved"], "held_reasons": {"new": "identity_conflict_or_unknown"},
        "artifact_sha256": artifact["sha256"], "generation_id": RUN, "attempt_id": "f" * 32,
        "database_target_sha256": "d" * 64, "candidate_count": 3, "source_held_count": 1,
        "whole_source_coverage": False}
    artifact["finished_at"] = child["finished_at"]
    observed["updated_transactions"] = {"sale": 1, "lease": 0}
    checkpoint.update(gate={"verdict": "ok_additive_verified_subset", "mark_missing_safe": False,
        "admission_scope": "matthews_existing_parent_partial_v1", "current_inventory_proof": binding},
        attempts=[{"rejected_artifact_sha256": "1" * 64, "matthews_partial_candidate": {
            "gate_sha256": artifact["sha256"], "sha256": "2" * 64, "original_sha256": "1" * 64,
            "candidate_count": 3, "held_count": 1, "receipt_warnings": warning}}], subset_ingest_attempt_id="f" * 32,
        readback={"ok": True, "kind": "matthews_existing_parent_partial",
                  "whole_source_coverage": False, "observation": observed})
    child["validation"]["path"] = "validation.json"
    report = {"ok": True, "validation_profile": cre_validate.FULL_VALIDATION_PROFILE,
        "audit_scope": cre_validate.VALIDATION_AUDIT_SCOPES[cre_validate.FULL_VALIDATION_PROFILE],
        "queries": {name: [] for name in cre_validate.QUERIES},
        "historical_primary_child_conflicts": [], "matthews_partial_readback": copy.deepcopy(observed)}
    if tamper == "receipt":
        report["matthews_partial_readback"]["verified_jobs"] = 0
    elif tamper == "target":
        binding["database_target_sha256"] = "0" * 64
    elif tamper == "attempt":
        checkpoint["subset_ingest_attempt_id"] = "0" * 32
    path = evidence["series"] / "runs" / RUN / "validation.json"
    path.write_text(json.dumps(report)); path.chmod(0o600)
    evidence["save"]()
    if tamper:
        with pytest.raises(REFUSED):
            read(evidence, source=source)
    else:
        result = read(evidence, source=source)
        assert result["partial"] is True and result["whole_source_coverage"] is False
        assert result["verified_listings"] == 1 and result["held_count"] == 1
        assert result["receipt_warnings"] == warning
        assert result["transaction_breakdown_status"]["status"] == "verified"
        assert result["transaction_breakdown"]["sale"] == 1
        assert result["transaction_breakdown"]["lease"] == 0
        limitation = result["visibility_limitation"]
        assert all(term in limitation for term in ("12 fields", "pricing", "new children", "unsupported fields", "new listing IDs", "not a durable history"))


@pytest.mark.parametrize("fault", [None, "uncertain", "unit", "failed_command", "recovery"])
def test_failed_post_write_check_does_not_erase_independent_units(evidence, fault):
    setup = pipeline_evidence(evidence, second_source="matthews")
    pipeline = setup["child"]["pipeline"]
    pipeline.update(status="reconciliation_required", commit_outcome_unknown=fault == "uncertain")
    pipeline["units"].append({"unit_id": "unit-0002", "state": "failed",
                              "sources": [] if fault == "unit" else ["matthews"]})
    pipeline["source_results"]["matthews"]["reason"] = "global pipeline stop"
    setup["parent"]["sources"]["matthews"]["state"] = "failed_global"
    checkpoint = setup["child"]["sources"]["matthews"]
    checkpoint.update(state="ingested", pipeline_stage="failed", ingest={"rc": int(fault == "failed_command")})
    if fault == "recovery":
        checkpoint["ingest_recovery"] = {"outcome": "unknown"}
    evidence["save"]()
    if fault:
        with pytest.raises(summary.SummaryUnavailable):
            read_pipeline(evidence, [SOURCE, "matthews"])
        return
    result = read_pipeline(evidence, [SOURCE, "matthews"])
    assert not result["complete"]
    assert result["failed_source_keys"] == result["unverifiable_source_keys"] == ["matthews"]
    assert [(r["source_key"], r["verified_listings"]) for r in result["per_source_summaries"]] == [(SOURCE, 3)]
def test_settled_atomic_ingest_failure_notifies_only_verified_peer(evidence):
    setup = pipeline_evidence(evidence, second_source="daum-commercial")
    child = setup["child"]
    child["sources"]["daum-commercial"]["state"] = "settled_ingest_failed"
    child["pipeline"]["source_results"]["daum-commercial"] = {
        "state": "failed", "reason": "settled_ingest_failure", "unit_id": "unit-0002"}
    child["pipeline"]["units"].append({"unit_id": "unit-0002", "sources": ["daum-commercial"], "state": "source_held"})
    evidence["save"]()
    result = read_pipeline(evidence, source_keys=[SOURCE, "daum-commercial"])
    assert result["verified"] is True and result["complete"] is False
    assert result["failed_source_keys"] == ["daum-commercial"]
    assert [row["source_key"] for row in result["per_source_summaries"]] == [SOURCE]
    assert "verified_listings" not in result


@pytest.mark.parametrize("case", ["valid", "tampered", "oversized", "first_recheck", "final_recheck"])
def test_pipeline_many_singleton_validation_reports_are_bounded_and_verified(evidence, monkeypatch, case):
    setup = pipeline_evidence(evidence)
    qualify_pipeline_second_source(evidence, setup)
    parent, child = setup["parent"], setup["child"]
    sources = [SOURCE, "cbre"] + [f"peer-{index:02d}" for index in range(50)]
    for source in sources[2:]:
        setup["source2"] = source
        qualify_pipeline_second_source(evidence, setup)
    parent["config"]["sources"] = sources
    child["config"]["sources"] = sources
    pipeline = child["pipeline"]
    template = pipeline["units"][0]
    report_path = evidence["series"] / "runs" / RUN / template["validation_path"]
    report = json.loads(report_path.read_bytes())
    # Model a report near the observed 538–797 kB range using synthetic
    # historical diagnostic rows, rather than an opaque padding field.
    report["historical_primary_child_conflicts"] = [
        {"source_key": f"peer-{index % 50:02d}", "external_id": f"listing-{index:06d}",
         "child_type": "images", "primary_count": "2", "listing_status": "inactive"}
        for index in range(5400)
    ]
    raw = json.dumps(report, separators=(",", ":")).encode()
    assert 538398 <= len(raw) <= 797116
    assert len(raw) * len(sources) > 32 * 1024 * 1024
    digest = hashlib.sha256(raw).hexdigest()
    pipeline["units"] = []
    for index, source in enumerate(sources, 1):
        unit_id = f"unit-{index:04d}"
        relative = f"pipeline/{unit_id}/validation.json"
        unit = copy.deepcopy(template)
        unit.update(unit_id=unit_id, sources=[source], validation_path=relative, validation_sha256=digest)
        pipeline["units"].append(unit)
        path = evidence["series"] / "runs" / RUN / relative
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        path.write_bytes(raw)
        path.chmod(0o600)
        result = pipeline["source_results"][source]
        result.update(unit_id=unit_id, validation_path=relative, validation_sha256=digest)
        parent["sources"][source]["pipeline_result"] = copy.deepcopy(result)
    last_path = evidence["series"] / "runs" / RUN / pipeline["units"][-1]["validation_path"]
    if case == "tampered":
        last_path.write_bytes(raw + b" ")
    elif case == "oversized":
        last_path.write_bytes(raw + b" " * summary.MAX_VALIDATION_REPORT_BYTES)
    evidence["save"]()
    if case in {"first_recheck", "final_recheck"}:
        original_read = summary.safe._read_at
        validation_reads = 0
        first_path = evidence["series"] / "runs" / RUN / pipeline["units"][0]["validation_path"]

        def change_after_validation(descriptor, name, limit=16384):
            nonlocal validation_reads
            value = original_read(descriptor, name, limit)
            if name == "validation.json":
                validation_reads += 1
                boundary = len(sources) * (2 if case == "final_recheck" else 1)
                if validation_reads == boundary:
                    first_path.write_bytes(raw + b" ")
            return value

        monkeypatch.setattr(summary.safe, "_read_at", change_after_validation)
    if case != "valid":
        with pytest.raises(REFUSED):
            read_pipeline(evidence, source_keys=sources)
        if case in {"first_recheck", "final_recheck"}:
            assert validation_reads >= len(sources) * (2 if case == "final_recheck" else 1)
            assert first_path.read_bytes() == raw + b" "
        return
    import tracemalloc

    tracemalloc.start()
    try:
        result = read_pipeline(evidence, source_keys=sources)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert result["verified"] is True
    assert {row["source_key"] for row in result["per_source_summaries"]} == set(sources)
    # The existing child-manifest reader temporarily reserves its 32 MiB cap.
    # Completed validation reports must not accumulate beyond that fixed cost.
    assert peak < 48 * 1024 * 1024


def test_pipeline_interleaved_grouped_reports_remain_supported(evidence):
    setup = pipeline_evidence(evidence)
    qualify_pipeline_second_source(evidence, setup)
    setup["source2"] = "hanley"
    qualify_pipeline_second_source(evidence, setup)
    parent, child = setup["parent"], setup["child"]
    sources = [SOURCE, "cbre", "hanley"]
    parent["config"]["sources"] = child["config"]["sources"] = sources
    pipeline = child["pipeline"]
    grouped = pipeline["units"][0]
    grouped["sources"].remove("cbre")
    singleton = copy.deepcopy(grouped)
    singleton.update(unit_id="unit-0002", sources=["cbre"],
                     validation_path="pipeline/unit-0002/validation.json")
    pipeline["units"].append(singleton)
    root = evidence["series"] / "runs" / RUN
    path = root / singleton["validation_path"]
    path.parent.mkdir(mode=0o700)
    path.write_bytes((root / grouped["validation_path"]).read_bytes())
    path.chmod(0o600)
    result = pipeline["source_results"]["cbre"]
    result.update(unit_id=singleton["unit_id"], validation_path=singleton["validation_path"])
    parent["sources"]["cbre"]["pipeline_result"] = copy.deepcopy(result)
    evidence["save"]()
    result = read_pipeline(evidence, source_keys=sources)
    assert result["complete"] is True
    assert {row["source_key"] for row in result["per_source_summaries"]} == set(sources)
