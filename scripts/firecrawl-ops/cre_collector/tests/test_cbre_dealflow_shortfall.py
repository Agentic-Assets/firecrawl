"""Binding and partition regression for the Deal Flow count-only gate."""
from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path

import pytest

from source_fields.cbre_dealflow_checkpoint import ingest_context, matches_observation, qualified_summary
from source_fields.cbre_dealflow_shortfall import SOURCE, SCOPE, VERDICT, _LANDING_URL, admit, project_settled_source

SHA = "a" * 40
TARGET = "b" * 64
START = "2026-12-07T15:00:00Z"
END = "2026-12-07T15:06:00Z"
NOW = datetime(2026, 12, 7, 15, 7, tzinfo=UTC)


def test_singleton_final_validation_preserves_dealflow_readback_on_disk(tmp_path, monkeypatch):
    import cre_checkpoint_refresh as refresh
    import cre_validate
    from source_fields import cbre_dealflow_checkpoint
    from tests.test_cre_checkpoint_refresh import absolute_quality_report

    run = tmp_path / "run"
    (run / "logs").mkdir(parents=True)
    before = run / "before.json"
    report = absolute_quality_report(source=SOURCE)
    before.write_text(json.dumps(report), encoding="utf-8")
    report.update(validation_profile=refresh.FULL_VALIDATION_PROFILE,
                  audit_scope=refresh.VALIDATION_AUDIT_SCOPES[refresh.FULL_VALIDATION_PROFILE],
                  historical_primary_child_conflicts=[])
    for query in cre_validate.QUERIES:
        report["queries"].setdefault(query, [])
    manifest = refresh.new_manifest(
        run, git_sha=SHA, git_dirty=False, sources=(SOURCE,), page_cap=0, concurrency=1,
        database_target={"algorithm": "sha256", "value": TARGET},
    )
    manifest["config"]["pipeline"] = True
    manifest["sources"][SOURCE]["artifact"] = {"dealflow_shortfall": True}
    unit = run / "pipeline" / "unit-0001"
    observation = {"kind": SCOPE, "ok": True, "outcome": "exact_commit"}

    def write_validation(argv, _log, env):
        Path(argv[argv.index("--out") + 1]).write_text(json.dumps(report), encoding="utf-8")
        return 0

    monkeypatch.setattr(refresh, "run_command", write_validation)
    monkeypatch.setattr(cbre_dealflow_checkpoint, "run_readback", lambda *_: observation)
    monkeypatch.setattr(refresh, "verify_validation_readback", lambda *_, **__: {"ok": True, "failed_sources": []})
    refresh.run_final_validation(run, manifest, None, sources=[SOURCE], evidence_dir=unit, before_path=before)
    assert json.loads((unit / "validation.json").read_bytes())[cbre_dealflow_checkpoint.REPORT_KEY] == observation


@pytest.fixture
def case(tmp_path):
    run = tmp_path / "generation"
    artifact = run / "sources" / f"{SOURCE}.json"
    gate = run / "gates" / f"{SOURCE}.json"
    artifact.parent.mkdir(parents=True)
    gate.parent.mkdir()
    pv = "x" * 64
    positive = {"sourceKey": SOURCE,"id": pv,"name": "Synthetic property","url": _LANDING_URL + pv,
                "canonicalUrl": _LANDING_URL + pv,"urlKind": "detail","listingPv": pv,"transactionMode": "sale",
                "transactionType": "Investment Sale","inventoryObservedAt": END,"preserveChildCollections": True,
                "cbreDealflowCard": {"listingPv": pv},"freshnessProvenance": {
                    "detailScope":"authoritative_inventory_feed","generationId":run.name,
                    "method":"cbre_dealflow_public_inventory","cacheDisposition":"live"}}
    provisional = {"sourceKey": SOURCE,"id": "card:pv:separate","transactionMode": "sale",
                   "inventoryOnly": {"indexUrl": "https://www.cbredealflow.com/"},"name":"Synthetic card"}
    payload = {"runMeta": {"mode": "full", "transactions": ["sale", "lease"], "maxItemsPerSource": None,
                           "startedAt": START,"finishedAt": END,"freshness": {"generationId": run.name,
                           "generationStartedAt": START,"requireFreshDetails": True,"requireFreshPropertyDetails": False}},
               "totalListings": 2,"listings": [positive, provisional],"brokers": [],
               "sources": [{"sourceKey": SOURCE,"transaction": tx,"supported": True,"truncated": False,
                            "listingsCollected": count} for tx, count in (("sale", 2), ("lease", 0))]}
    reason = "current_active 1 below 70% of baseline median 4 (threshold 2)"
    report = {"generated_for_artifact": str(artifact),"per_source": {SOURCE: {"verdict": "hold", "reason": reason,
              "effective_floor": 1,"baseline_median": 4,"current_active": 1,"mark_missing_safe": False}},
              "summary": {"mode": "live","torow_errors": 0,"baseline_updated": False,
                          "baseline_update_sources": [],"hold_sources": [SOURCE],"drop_threshold": 0.3}}
    manifest = {"run_id": run.name,"collector_git_sha": SHA,"collector_git_dirty": False,"started_at": START,
                "config": {"pipeline": True,"additive": True,"mark_missing": False,"status_activation": False,
                           "transactions": ["sale", "lease"],"sources": [SOURCE],"max_items": 0},
                "preflight": {"database_target": {"algorithm": "sha256", "value":TARGET}},"sources": {SOURCE: {
                "artifact":{"path":str(artifact.relative_to(run)),"strict_freshness": True,"detail_errors": 0,
                            "rejected_by_ingest": 0,"freshness_generation_id":run.name,
                            "freshness_generation_started_at":START,"staged_unique":1},
                "gate":{"path":str(gate.relative_to(run)),"rc":2,"verdict":"hold","reason":reason,
                        "mark_missing_safe":False}}}}

    def seal():
        input_raw, gate_raw = (json.dumps(value).encode() for value in (payload, report))
        artifact.write_bytes(input_raw)
        gate.write_bytes(gate_raw)
        source = manifest["sources"][SOURCE]
        artifact_sha = hashlib.sha256(input_raw).hexdigest()
        source["artifact"].update(bytes=len(input_raw), sha256=artifact_sha)
        source["gate"].update(sha256=hashlib.sha256(gate_raw).hexdigest(), preseal_binding={
            "database_target_sha256":TARGET,"generation_id":run.name,"artifact_sha256":artifact_sha,
            "collector_git_sha":SHA})

    seal()
    return run, artifact, gate, manifest, payload, report, seal


def test_only_canonical_record_enters_the_projection(case):
    run, _, _, manifest, _, _, _ = case
    proof = project_settled_source(run, manifest, producer_sha=SHA, now=NOW)
    assert proof["binding"]["whole_source_coverage"] is False
    assert proof["binding"]["canonical_count"] == proof["binding"]["provisional_count"] == 1
    assert [row["external_id"] for row in proof["rows"]] == ["dealflow:" + "x" * 64]


def test_detail_request_failure_preserves_other_canonical_candidates(case):
    from cre_gate import verdict_for

    run, _, _, manifest, payload, report, seal = case
    failed = deepcopy(payload["listings"][0])
    pv = "y" * 64
    failed.update(id=pv, listingPv=pv, url=_LANDING_URL + pv, canonicalUrl=_LANDING_URL + pv,
                  cbreDealflowCard={"listingPv": pv},
                  detailUnavailable={"reason": "detail_request_failed", "publicCardObserved": True})
    payload["listings"].append(failed)
    payload["totalListings"] = payload["sources"][0]["listingsCollected"] = 3
    reason = verdict_for(2, False, None, {"median": 4}, 1, 0.3)[1]
    checkpoint = manifest["sources"][SOURCE]
    checkpoint["artifact"]["staged_unique"] = 2
    checkpoint["gate"]["reason"] = reason
    report["per_source"][SOURCE].update(current_active=2, reason=reason)
    seal()

    proof = project_settled_source(run, manifest, producer_sha=SHA, now=NOW)
    healthy, held = proof["rows"]
    assert proof["binding"]["canonical_count"] == 2
    assert healthy["external_id"] == "dealflow:" + "x" * 64
    assert held["external_id"] == "dealflow:" + pv
    assert held["raw_data"]["detailUnavailable"] == failed["detailUnavailable"]


@pytest.mark.parametrize("fault", ["target", "artifact", "gate", "source_error", "pv", "provisional", "lifecycle",
                                   "unbounded_detail"])
def test_refuses_other_errors_or_changed_authority(case, fault):
    run, artifact, gate, manifest, payload, report, seal = case
    if fault == "target":
        manifest["preflight"]["database_target"]["value"] = "c" * 64
    elif fault == "artifact":
        artifact.write_bytes(artifact.read_bytes() + b" ")
    elif fault == "gate":
        gate.write_bytes(gate.read_bytes() + b" ")
    elif fault == "lifecycle":
        manifest["config"]["mark_missing"] = True
    else:
        if fault == "source_error":
            payload["sources"][0]["error"] = "unavailable source pass"
        elif fault == "pv":
            payload["listings"][0]["cbreDealflowCard"]["listingPv"] = "y" * 64
        elif fault == "unbounded_detail":
            payload["listings"][0]["detailUnavailable"] = {
                "reason": "detail_request_failed", "publicCardObserved": True, "publicPageObserved": True}
        else:
            payload["listings"].append(deepcopy(payload["listings"][1]))
            payload["totalListings"] = payload["sources"][0]["listingsCollected"] = 3
        seal()
    with pytest.raises(ValueError):
        project_settled_source(run, manifest, producer_sha=SHA, now=NOW)


def test_source_hold_stays_partial_when_baseline_changes_between_gates(case):
    run, artifact, _, manifest, _, report, _ = case
    checkpoint = manifest["sources"][SOURCE]
    checkpoint["artifact"]["dealflow_shortfall"] = True
    checkpoint["subset_ingest_attempt_id"] = "c" * 32
    manifest["scope"] = {"source_keys": [SOURCE], "kind": "collector_registry", "whole_source_coverage": True}
    aggregate = deepcopy(report)
    aggregate["per_source"][SOURCE].update(baseline_median=1, verdict="ok", reason="within coverage baseline", mark_missing_safe=True)
    from cre_gate import verdict_for

    _, reason, _, _ = verdict_for(1, False, None, {"median": 1}, 1, 0.3)
    aggregate["per_source"][SOURCE]["reason"] = reason
    aggregate["summary"]["hold_sources"] = []
    binding = admit(artifact, manifest, report, producer_sha=SHA, dirty=False, phase="source", now=NOW)["binding"]
    checkpoint["gate"].update(verdict=VERDICT, raw_verdict="hold", admission_scope=SCOPE, current_inventory_proof=binding)
    assert admit(artifact, manifest, aggregate, producer_sha=SHA, dirty=False, phase="aggregate", now=NOW)["binding"] == binding
    assert aggregate["per_source"][SOURCE]["raw_verdict"] == "ok"
    assert aggregate["per_source"][SOURCE]["mark_missing_safe"] is False
    assert aggregate["scope"]["whole_source_coverage"] is False
    envelope = {"manifest": manifest, "source_report": report, "aggregate_report": aggregate,
                "binding": binding, "attempt_id": "c" * 32}
    assert ingest_context(artifact, envelope, code_sha=SHA, dirty=False, target=TARGET,
                          attempt="c" * 32)["binding"] == binding
    envelope["source_report"]["per_source"][SOURCE]["raw_reason"] = "source pass error: missing page"
    with pytest.raises(ValueError):
        ingest_context(artifact, envelope, code_sha=SHA, dirty=False, target=TARGET, attempt="c" * 32)


def test_only_exact_readback_emitted_partition_is_reportable(case):
    run, _, _, manifest, _, _, _ = case
    checkpoint = manifest["sources"][SOURCE]
    checkpoint["artifact"]["dealflow_shortfall"] = True
    checkpoint["subset_ingest_attempt_id"] = "c" * 32
    binding = {"schema": SCOPE, "artifact_sha256": checkpoint["artifact"]["sha256"],
               "generation_id": run.name, "database_target_sha256": TARGET, "canonical_count": 1, "provisional_count": 1}
    checkpoint["gate"].update(verdict=VERDICT, raw_verdict="hold", admission_scope=SCOPE, current_inventory_proof=binding)
    observed = {"kind": SCOPE, "artifact_sha256": binding["artifact_sha256"], "generation_id": run.name,
                "database_target_sha256": TARGET, "attempt_id": "c" * 32, "whole_source_coverage": False,
                "ok": True, "outcome": "exact_commit", "expected": 1, "emitted": 1, "held": 0,
                "provisional_held": 1, "sale": 1, "lease": 0, "both": 0, "inserted": 0}
    checkpoint["readback"] = {"ok": True, "observation": observed}
    assert matches_observation(checkpoint, run.name, observed)
    assert qualified_summary(checkpoint, run.name) == {
        "qualification": "qualified_partial_subset", "partial": True, "whole_source_coverage": False,
        "emitted_count": 1, "held_count": 1}
    assert not matches_observation(checkpoint, run.name, {**observed, "attempt_id": "d" * 32})
    assert not matches_observation(checkpoint, run.name, {**observed, "sale": 2})
    assert not matches_observation(checkpoint, run.name, {**observed, "provisional_held": 0})
