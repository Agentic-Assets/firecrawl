"""No-network contracts for the read-only CRE freshness certificate."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone

import pytest

import cre_freshness_certificate as certificate
import cre_source_policy as source_policy

NOW = datetime(2026, 7, 31, 12, tzinfo=timezone.utc)
DATABASE_TARGET = {"algorithm": "sha256", "value": "a" * 64}


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _run(
    tmp_path,
    source_key,
    *,
    finished_at=NOW - timedelta(hours=1),
    name=None,
    mutate=None,
):
    policy = source_policy.load_source_policy()[source_key]
    run_dir = tmp_path / (name or f"run-{source_key}")
    artifact_path = run_dir / "sources" / f"{source_key}.json"
    artifact_path.parent.mkdir(parents=True)
    evidence_class = policy["evidence_class"]
    preserve_children = policy["child_contract"] == "preserve_existing_children"
    inventory_namespace = policy["inventory_only_namespace"]
    detail_scope = (
        "authoritative_inventory_feed"
        if evidence_class == "authoritative_inventory_feed"
        else "detail_page"
    )
    freshness = {
        "generationId": "certificate-test-generation",
        "generationStartedAt": (NOW - timedelta(hours=2)).isoformat(),
        "requireFreshDetails": evidence_class in {"strict_detail", "authoritative_inventory_feed"},
        "requireFreshPropertyDetails": evidence_class == "property_detail",
    }
    listing = {
        "sourceKey": source_key,
        "id": f"{source_key}-1",
        "inventoryObservedAt": (NOW - timedelta(hours=1)).isoformat(),
        "freshnessProvenance": {
            "detailScope": detail_scope,
            "generationId": "certificate-test-generation",
            "cacheDisposition": "live",
        },
    }
    if detail_scope == "detail_page":
        listing["detailObservedAt"] = (NOW - timedelta(hours=1)).isoformat()
    if preserve_children:
        listing["preserveChildCollections"] = True
    if source_key == "jll-investor":
        listing.update(
            {
                "id": "00608000010RMQHAA4",
                "preserveChildCollections": True,
                "detailObservedWithChildPreservation": True,
                "jllInvestorDetail": {
                    "id": "00608000010RMQHAA4",
                    "scrape": {
                        "rawHtmlLength": 0,
                        "markdownLength": 0,
                        "linkCount": 0,
                    },
                },
            }
        )
        listing["freshnessProvenance"]["method"] = (
            "jll_investor_next_data_detail"
        )
    if evidence_class == "property_detail":
        # Avison may preserve existing contacts when its supplemental team feed
        # is unavailable, but only with an admitted current detail observation.
        listing["preserveChildCollections"] = True
        listing["detailObservedWithChildPreservation"] = True
    listings = [listing]
    if evidence_class == "inventory_only_namespace":
        listings = [
            {
                "sourceKey": source_key,
                "id": f"{source_key}-source-index-1",
                "inventoryOnly": {"reason": "provider card"},
                "provisionalIdentity": {"reason": "provider card is not canonical"},
            }
        ]
    elif inventory_namespace is not None:
        listings.append(
            {
                "sourceKey": source_key,
                "id": f"{source_key}-source-index-1",
                "inventoryOnly": {"reason": "provider card"},
                "provisionalIdentity": {"reason": "provider card is not canonical"},
            }
        )
    artifact_path.write_text(
        json.dumps({"runMeta": {"freshness": freshness}, "listings": listings}),
        encoding="utf-8",
    )
    artifact = {
        "path": str(artifact_path.relative_to(run_dir)),
        "sha256": _sha(artifact_path),
        "bytes": artifact_path.stat().st_size,
        "staged_unique": 1,
        "inventory_only": 1 if inventory_namespace is not None else 0,
        "strict_freshness": evidence_class in {"strict_detail", "authoritative_inventory_feed"},
        "property_detail_freshness": evidence_class == "property_detail",
    }
    manifest = {
        "schema_version": 2,
        "status": "supported_scope_complete",
        "error": None,
        "config": {
            "sources": [source_key],
            "transactions": ["sale", "lease"],
            "max_items": 0,
            "additive": True,
            "status_activation": False,
            "mark_missing": False,
            "admit_baseline_hold_additively": False,
        },
        "scope": {"kind": "collector_registry", "source_keys": [source_key]},
        "preflight": {
            "healthcheck_rc": 0,
            "validation_rc": 0,
            "database_target": dict(DATABASE_TARGET),
        },
        "aggregate_gate": {
            "rc": 0,
            "non_ok_sources": [],
            "hold_sources": [],
            "baseline_advisory_holds": [],
        },
        "validation": {
            "query_execution_ok": True,
            "quality_no_regression": True,
            "readback_ok": True,
            "absolute_quality_ok": True,
            "absolute_quality_failures": [],
            "failed_readback_sources": [],
            "quality_failures": [],
        },
        "sources": {
            source_key: {
                "state": "ingested",
                "artifact": artifact,
                "gate": {"rc": 0, "verdict": "ok", "raw_verdict": None},
                "dry_run": {"rc": 0},
                "ingest": {
                    "rc": 0,
                    "additive": True,
                    "status_activation": False,
                    "mark_missing": False,
                    "finished_at": finished_at.isoformat(),
                },
                "readback": {"ok": True},
            }
        },
    }
    if mutate:
        mutate(manifest, artifact_path)
    (run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return run_dir


def _valid_runs(tmp_path):
    return [_run(tmp_path, source_key) for source_key in certificate.SOURCE_KEYS]


def _codes(result):
    return {failure["code"] for failure in result["failures"]}


def test_certificate_accepts_exact_52_source_union_and_reports_policy_evidence(tmp_path):
    result = certificate.build_freshness_certificate(
        _valid_runs(tmp_path), max_source_age_hours=2, now=NOW
    )

    assert result["status"] == "valid"
    assert result["certified_source_count"] == 52
    assert result["failures"] == []
    evidence = {row["source_key"]: row["evidence"]["evidence_class"] for row in result["sources"]}
    assert evidence["jll"] == "strict_detail"
    assert evidence["avison-young"] == "property_detail"
    assert evidence["svn"] == "authoritative_inventory_feed"
    assert evidence["mcgraw-commercial"] == "authoritative_inventory_feed"
    assert evidence["cbre-dealflow"] == "authoritative_inventory_feed"
    assert evidence["colliers"] == "strict_detail"


def test_certificate_binds_the_exact_source_union_to_one_database(tmp_path):
    result = certificate.build_freshness_certificate(
        _valid_runs(tmp_path), max_source_age_hours=2, now=NOW
    )

    assert result["status"] == "valid"
    assert result["certificate_version"] == 3
    assert result["database_target"] == DATABASE_TARGET


@pytest.mark.parametrize(
    "target",
    [
        None,
        [],
        {},
        {"algorithm": "sha512", "value": "a" * 64},
        {"algorithm": "sha256", "value": "A" * 64},
        {"algorithm": "sha256", "value": "SECRET_CANARY_NOT_A_TARGET"},
    ],
)
def test_certificate_rejects_unbound_or_malformed_database_target(tmp_path, target):
    runs = _valid_runs(tmp_path)
    manifest_path = runs[0] / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    if target is None:
        manifest["preflight"].pop("database_target")
    else:
        manifest["preflight"]["database_target"] = target
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    result = certificate.build_freshness_certificate(
        runs, max_source_age_hours=2, now=NOW
    )

    assert result["status"] == "invalid"
    assert "database_target" in _codes(result)
    assert result["database_target"] is None
    assert "SECRET_CANARY" not in json.dumps(result)


def test_certificate_rejects_fresh_sources_from_distinct_databases(tmp_path):
    runs = _valid_runs(tmp_path)
    manifest_path = runs[-1] / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["preflight"]["database_target"]["value"] = "b" * 64
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    result = certificate.build_freshness_certificate(
        runs, max_source_age_hours=2, now=NOW
    )

    assert result["status"] == "invalid"
    assert "database_target_mismatch" in _codes(result)
    assert result["database_target"] is None


def test_certificate_accepts_colliers_main_first_party_detail_api_only(tmp_path):
    def use_coveo_scope(manifest, artifact_path):
        artifact = json.loads(artifact_path.read_text())
        artifact["listings"][0]["freshnessProvenance"]["detailScope"] = (
            "first_party_detail_api"
        )
        artifact_path.write_text(json.dumps(artifact), encoding="utf-8")
        manifest["sources"]["colliers-main"]["artifact"].update(
            sha256=_sha(artifact_path), bytes=artifact_path.stat().st_size
        )

    runs = [
        _run(tmp_path, source_key, mutate=use_coveo_scope if source_key == "colliers-main" else None)
        for source_key in certificate.SOURCE_KEYS
    ]
    result = certificate.build_freshness_certificate(
        runs, max_source_age_hours=2, now=NOW
    )
    assert result["status"] == "valid"


def test_certificate_accepts_colliers_contact_only_preservation(tmp_path):
    def use_contact_preservation(manifest, artifact_path):
        artifact = json.loads(artifact_path.read_text())
        listing = artifact["listings"][0]
        listing["freshnessProvenance"]["detailScope"] = "first_party_detail_api"
        listing["preserveContactCollections"] = True
        listing["detailObservedWithContactPreservation"] = True
        listing["colliersMain"] = {
            "unresolvedExpertIds": ["3d072913f9fb4ec6bc739cf35e6b3120"]
        }
        artifact_path.write_text(json.dumps(artifact), encoding="utf-8")
        manifest["sources"]["colliers-main"]["artifact"].update(
            sha256=_sha(artifact_path), bytes=artifact_path.stat().st_size
        )

    runs = [
        _run(
            tmp_path,
            source_key,
            mutate=use_contact_preservation
            if source_key == "colliers-main"
            else None,
        )
        for source_key in certificate.SOURCE_KEYS
    ]

    result = certificate.build_freshness_certificate(
        runs, max_source_age_hours=2, now=NOW
    )

    assert result["status"] == "valid"


def test_certificate_rejects_unproved_contact_preservation(tmp_path):
    def misuse_contact_preservation(manifest, artifact_path):
        artifact = json.loads(artifact_path.read_text())
        artifact["listings"][0]["preserveContactCollections"] = True
        artifact_path.write_text(json.dumps(artifact), encoding="utf-8")
        manifest["sources"]["jll"]["artifact"].update(
            sha256=_sha(artifact_path), bytes=artifact_path.stat().st_size
        )

    runs = [
        _run(
            tmp_path,
            source_key,
            mutate=misuse_contact_preservation if source_key == "jll" else None,
        )
        for source_key in certificate.SOURCE_KEYS
    ]

    result = certificate.build_freshness_certificate(
        runs, max_source_age_hours=2, now=NOW
    )

    assert result["status"] == "invalid"
    assert "artifact_evidence" in _codes(result)


def test_certificate_rejects_missing_jll_child_preservation_proof(tmp_path):
    def remove_preservation_proof(manifest, artifact_path):
        artifact = json.loads(artifact_path.read_text())
        artifact["listings"][0].pop("detailObservedWithChildPreservation")
        artifact_path.write_text(json.dumps(artifact), encoding="utf-8")
        manifest["sources"]["jll-investor"]["artifact"].update(
            sha256=_sha(artifact_path), bytes=artifact_path.stat().st_size
        )

    runs = [
        _run(
            tmp_path,
            source_key,
            mutate=(
                remove_preservation_proof
                if source_key == "jll-investor"
                else None
            ),
        )
        for source_key in certificate.SOURCE_KEYS
    ]
    result = certificate.build_freshness_certificate(
        runs, max_source_age_hours=2, now=NOW
    )

    assert result["status"] == "invalid"
    assert "artifact_evidence" in _codes(result)


def test_certificate_rejects_first_party_detail_api_for_other_sources(tmp_path):
    def misuse_scope(manifest, artifact_path):
        artifact = json.loads(artifact_path.read_text())
        artifact["listings"][0]["freshnessProvenance"]["detailScope"] = (
            "first_party_detail_api"
        )
        artifact_path.write_text(json.dumps(artifact), encoding="utf-8")
        manifest["sources"]["jll"]["artifact"].update(
            sha256=_sha(artifact_path), bytes=artifact_path.stat().st_size
        )

    runs = [
        _run(tmp_path, source_key, mutate=misuse_scope if source_key == "jll" else None)
        for source_key in certificate.SOURCE_KEYS
    ]
    result = certificate.build_freshness_certificate(
        runs, max_source_age_hours=2, now=NOW
    )
    assert result["status"] == "invalid"
    assert "artifact_evidence" in _codes(result)


def test_certificate_rejects_subset_union(tmp_path):
    result = certificate.build_freshness_certificate(
        [_run(tmp_path, "jll")], max_source_age_hours=2, now=NOW
    )

    assert result["status"] == "invalid"
    assert "source_union" in _codes(result)


def test_certificate_verifies_the_batch_report_instead_of_trusting_a_passed_flag(tmp_path):
    from cre_validate import QUERIES, VALIDATION_AUDIT_SCOPES

    runs = _valid_runs(tmp_path)
    path = runs[0] / "manifest.json"
    manifest = json.loads(path.read_text())
    report = runs[0] / "batch-audit.json"
    at = (NOW - timedelta(minutes=30)).isoformat()
    report.write_text(json.dumps({
        "ok": True, "generated_at": at, "validation_profile": "full",
        "audit_scope": VALIDATION_AUDIT_SCOPES["full"], "historical_primary_child_conflicts": [],
        "queries": {name: [] for name in QUERIES},
    }))
    binding = {"path": report.name, "sha256": _sha(report)}
    manifest["validation"].update(binding)
    manifest["pipeline"] = {
        "units": [{"finished_at": at}], "commit_sequence": 1,
        "batch_audit": {**binding, "status": "passed", "commit_sequence": 1, "failures": []},
    }
    path.write_text(json.dumps(manifest))
    assert certificate.build_freshness_certificate(runs, max_source_age_hours=2, now=NOW)["status"] == "valid"
    report.write_text("{}")
    assert "full_audit" in _codes(certificate.build_freshness_certificate(runs, max_source_age_hours=2, now=NOW))
    report.unlink()
    assert "full_audit" in _codes(certificate.build_freshness_certificate(runs, max_source_age_hours=2, now=NOW))


@pytest.mark.parametrize(
    "mutation,expected",
    [
        (lambda manifest, _path: manifest["config"].update(additive=False), "non_additive"),
        (lambda manifest, _path: manifest["config"].update(status_activation=True), "status_activation"),
        (lambda manifest, _path: manifest["config"].update(mark_missing=True), "mark_missing"),
        (lambda manifest, _path: manifest["config"].update(transactions=["sale"]), "subset_scope"),
        (lambda manifest, _path: manifest["aggregate_gate"].update(hold_sources=["jll"]), "baseline_hold"),
        (lambda manifest, _path: manifest.update(status="additive_scope_complete_coverage_hold"), "run_not_terminal"),
        (lambda manifest, _path: manifest["validation"].update(audit_brokerage="cbre"), "full_audit"),
        (lambda manifest, _path: manifest.update(pipeline={"batch_audit": {"status": "pending"}}), "full_audit"),
    ],
)
def test_certificate_rejects_nonadmissible_run_contracts(tmp_path, mutation, expected):
    runs = _valid_runs(tmp_path)
    manifest_path = runs[0] / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    mutation(manifest, runs[0] / "sources" / "cbre.json")
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    result = certificate.build_freshness_certificate(runs, max_source_age_hours=2, now=NOW)

    assert result["status"] == "invalid"
    assert expected in _codes(result)


def test_certificate_rejects_artifact_integrity_failure(tmp_path):
    runs = _valid_runs(tmp_path)
    artifact = runs[0] / "sources" / "cbre.json"
    artifact.write_text('{"tampered":true}', encoding="utf-8")

    result = certificate.build_freshness_certificate(runs, max_source_age_hours=2, now=NOW)

    assert result["status"] == "invalid"
    assert "artifact_sha256_mismatch" in _codes(result)


def test_certificate_rejects_missing_absolute_quality_proof(tmp_path):
    runs = _valid_runs(tmp_path)
    manifest_path = runs[0] / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["validation"]["absolute_quality_ok"] = False
    manifest["validation"]["absolute_quality_failures"] = ["duplicate canonical identity"]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    result = certificate.build_freshness_certificate(runs, max_source_age_hours=2, now=NOW)

    assert result["status"] == "invalid"
    assert "absolute_quality" in _codes(result)


def test_certificate_checks_artifact_provenance_not_only_manifest_summary(tmp_path):
    runs = _valid_runs(tmp_path)
    jll_run = next(path for path in runs if path.name == "run-jll")
    artifact_path = jll_run / "sources" / "jll.json"
    artifact = json.loads(artifact_path.read_text())
    artifact["listings"][0]["freshnessProvenance"]["detailScope"] = "inventory_only"
    artifact_path.write_text(json.dumps(artifact), encoding="utf-8")
    manifest_path = jll_run / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["sources"]["jll"]["artifact"].update(
        sha256=_sha(artifact_path), bytes=artifact_path.stat().st_size
    )
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    result = certificate.build_freshness_certificate(runs, max_source_age_hours=2, now=NOW)

    assert result["status"] == "invalid"
    assert "artifact_evidence" in _codes(result)


def test_certificate_separates_mixed_canonical_and_provisional_rows(tmp_path, monkeypatch):
    policy = source_policy.load_source_policy()
    policy["colliers"] = {
        "evidence_class": "strict_detail",
        "canonical_claim": "canonical_listing",
        "detail_claim": "current_strict_detail",
        "child_contract": "replace_from_fresh_detail",
        "inventory_only_namespace": "salestracker:card:%",
        "lifecycle_reconciliation_eligible": True,
    }
    monkeypatch.setattr(source_policy, "load_source_policy", lambda: policy)
    monkeypatch.setattr(certificate, "load_source_policy", lambda: policy)

    result = certificate.build_freshness_certificate(
        _valid_runs(tmp_path), max_source_age_hours=2, now=NOW
    )

    assert result["status"] == "valid"
    colliers = next(row for row in result["sources"] if row["source_key"] == "colliers")
    assert colliers["evidence"]["canonical_claim"] == "canonical_listing"
    assert colliers["provisional_source_index_count"] == 1


def test_certificate_rejects_duplicate_terminal_source_and_stale_source(tmp_path):
    runs = _valid_runs(tmp_path)
    cbre_manifest_path = runs[0] / "manifest.json"
    cbre_manifest = json.loads(cbre_manifest_path.read_text())
    cbre_manifest["sources"]["cbre"]["ingest"]["finished_at"] = (
        NOW - timedelta(hours=4)
    ).isoformat()
    cbre_manifest_path.write_text(json.dumps(cbre_manifest), encoding="utf-8")
    runs.append(_run(tmp_path, "jll", name="run-jll-duplicate"))

    result = certificate.build_freshness_certificate(runs, max_source_age_hours=2, now=NOW)

    assert result["status"] == "invalid"
    assert {"duplicate_terminal_source", "source_age"} <= _codes(result)


def test_certificate_rejects_observations_older_than_the_row_freshness_slo(tmp_path):
    runs = _valid_runs(tmp_path)
    jll_run = next(path for path in runs if path.name == "run-jll")
    artifact_path = jll_run / "sources" / "jll.json"
    artifact = json.loads(artifact_path.read_text())
    artifact["listings"][0]["inventoryObservedAt"] = (
        NOW - timedelta(hours=3)
    ).isoformat()
    artifact["listings"][0]["detailObservedAt"] = (
        NOW - timedelta(hours=3)
    ).isoformat()
    artifact_path.write_text(json.dumps(artifact), encoding="utf-8")
    manifest_path = jll_run / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["sources"]["jll"]["artifact"].update(
        sha256=_sha(artifact_path), bytes=artifact_path.stat().st_size
    )
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    result = certificate.build_freshness_certificate(
        runs,
        max_source_age_hours=2,
        max_observation_age_hours=2,
        now=NOW,
    )

    assert result["status"] == "invalid"
    assert "observation_age" in _codes(result)


def test_certificate_rejects_future_observations_even_when_they_clear_age_cutoff(tmp_path):
    runs = _valid_runs(tmp_path)
    jll_run = next(path for path in runs if path.name == "run-jll")
    artifact_path = jll_run / "sources" / "jll.json"
    artifact = json.loads(artifact_path.read_text())
    artifact["listings"][0]["inventoryObservedAt"] = (
        NOW + timedelta(minutes=6)
    ).isoformat()
    artifact["listings"][0]["detailObservedAt"] = (
        NOW + timedelta(minutes=6)
    ).isoformat()
    artifact_path.write_text(json.dumps(artifact), encoding="utf-8")
    manifest_path = jll_run / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["sources"]["jll"]["artifact"].update(
        sha256=_sha(artifact_path), bytes=artifact_path.stat().st_size
    )
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    result = certificate.build_freshness_certificate(
        runs, max_source_age_hours=2, now=NOW
    )

    assert result["status"] == "invalid"
    assert "observation_age" in _codes(result)


def test_certificate_uses_fresh_revision_validation_for_cached_detail_evidence(tmp_path):
    runs = _valid_runs(tmp_path)
    jll_run = next(path for path in runs if path.name == "run-jll")
    artifact_path = jll_run / "sources" / "jll.json"
    artifact = json.loads(artifact_path.read_text())
    listing = artifact["listings"][0]
    listing["detailObservedAt"] = (NOW - timedelta(days=2)).isoformat()
    listing["freshnessProvenance"].update(
        cacheDisposition="source_revision_cache",
        validatedAt=(NOW - timedelta(hours=1)).isoformat(),
    )
    artifact_path.write_text(json.dumps(artifact), encoding="utf-8")
    manifest_path = jll_run / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["sources"]["jll"]["artifact"].update(
        sha256=_sha(artifact_path), bytes=artifact_path.stat().st_size
    )
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    result = certificate.build_freshness_certificate(
        runs, max_source_age_hours=2, now=NOW
    )

    assert result["status"] == "valid"
