import copy
import hashlib
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from cre_checkpoint_refresh import ArtifactValidationError, validate_source_artifact
from cushman.partial import SOURCE, VERDICT, admit, identity, ingest_context, qualified_summary, verify_partition


def fixture(tmp_path):
    generation = "cushman-test-generation"
    now = datetime.now(UTC)
    generation_start = (now - timedelta(minutes=1)).isoformat()
    observed = (now - timedelta(seconds=5)).isoformat()
    started = (now - timedelta(seconds=15)).isoformat()
    root = tmp_path / generation
    path = root / "sources" / f"{SOURCE}.json"
    path.parent.mkdir(parents=True)
    data = {
        "runMeta": {"mode": "full", "transactions": ["sale", "lease"], "maxItemsPerSource": None,
                    "pageCap": 0, "startedAt": started, "finishedAt": now.isoformat(),
                    "freshness": {"requireFreshDetails": True, "generationId": generation,
                                  "generationStartedAt": generation_start}},
        "totalListings": 2, "sources": [], "listings": [], "brokers": [],
    }
    for tx in ("sale", "lease"):
        url = f"https://www.cushmanwakefield.com/property/{tx}"
        row = {"id": f"{tx}-provider", "url": url, "status_note": None, "is_sublease": False}
        listing = {"sourceKey": SOURCE, "transactionMode": tx, "transactionType": tx.capitalize(),
                   "id": identity(row), "name": tx, "url": url, "canonicalUrl": url,
                   "rawCushmanApi": row, "preserveChildCollections": True, "inventoryObservedAt": observed,
                   "freshnessProvenance": {"detailScope": "authoritative_inventory_feed", "generationId": generation,
                                           "method": "cushman_search_api", "cacheDisposition": "live"}}
        entry = {
            "sourceKey": SOURCE, "transaction": tx, "supported": True, "truncated": False,
            "listingsCollected": 1, "totalAvailableOnSource": 1,
            "freshness": {"listings": 1, "inventoryObserved": 1, "detailObserved": 0,
                          "authoritativeInventoryFeed": 1, "detailErrors": 0, "childPreservationRows": 1,
                          "staleInventoryObservations": 0, "staleDetailObservations": 0},
        }
        if tx == "sale":
            listing["cushmanInventoryPosition"] = 0
            entry.update(truncated=True, totalAvailableOnSource=2, retainedObservations=[{
                "schema": "cushman-inventory-holds-v1", "total": 2,
                "held": [{"position": 1, "reason": "invalid_canonical_url",
                          "row": {"id": "bad", "url": "https://other.example/property/bad", "price": 1}}],
            }])
        data["listings"].append(listing)
        data["sources"].append(entry)
    write(path, data)
    stats = validate_source_artifact(path, SOURCE, started, require_strict_freshness=True,
                                     expected_generation_id=generation, expected_generation_started_at=generation_start)
    source = {"artifact": {**stats, "path": f"sources/{SOURCE}.json"}, "subset_ingest_attempt_id": "c" * 32}
    manifest = {
        "run_id": generation, "started_at": generation_start, "collector_git_sha": "a" * 40,
        "collector_git_dirty": False, "sources": {SOURCE: source},
        "config": {"pipeline": True, "transactions": ["sale", "lease"], "additive": True,
                   "mark_missing": False, "status_activation": False, "max_items": 0, "sources": [SOURCE]},
        "preflight": {"database_target": {"algorithm": "sha256", "value": "b" * 64}},
        "scope": {"source_keys": [SOURCE], "whole_source_coverage": True},
    }
    report = {"generated_for_artifact": str(path), "per_source": {SOURCE: {
        "verdict": "hold", "reason": "source pass error: source pass truncated",
        "mark_missing_safe": False, "current_active": 2,
    }}, "summary": {"mode": "live", "torow_errors": 0, "baseline_updated": False,
                    "baseline_update_sources": [], "hold_sources": [SOURCE]}}
    return path, data, manifest, report


def write(path, data):
    path.write_bytes(json.dumps(data).encode())
    path.chmod(0o600)


def test_both_gates_admit_only_proven_peers_without_completeness(tmp_path):
    path, _, manifest, raw_gate = fixture(tmp_path)
    source_gate, aggregate_gate = copy.deepcopy(raw_gate), copy.deepcopy(raw_gate)
    bind = admit(path, manifest, source_gate, code_sha="a" * 40, dirty=False, phase="source")
    manifest["sources"][SOURCE]["gate"] = source_gate["per_source"][SOURCE]
    assert bind == admit(path, manifest, aggregate_gate, code_sha="a" * 40, dirty=False, phase="aggregate")
    assert bind["emitted_count"] == 2 and bind["held_count"] == 1
    assert bind["artifact_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert aggregate_gate["per_source"][SOURCE]["verdict"] == VERDICT
    assert aggregate_gate["summary"]["hold_sources"] == []
    assert manifest["scope"]["whole_source_coverage"] is False
    envelope = {"manifest": manifest, "source_report": source_gate, "aggregate_report": aggregate_gate,
                "binding": bind, "attempt_id": "c" * 32}
    assert ingest_context(path, envelope, code_sha="a" * 40, dirty=False, target="b" * 64, attempt="c" * 32) == bind
    envelope["aggregate_report"]["per_source"][SOURCE]["current_inventory_proof"] = {**bind, "held_count": 2}
    with pytest.raises(ValueError, match="claims changed"):
        ingest_context(path, envelope, code_sha="a" * 40, dirty=False, target="b" * 64, attempt="c" * 32)


@pytest.mark.parametrize("damage,reason", [
    ("duplicate_position", "Cushman partial partition refused: Cushman partial inventory positions differ"),
    ("foreign_identity", "Cushman partial partition refused: Cushman partial peer identity differs"),
    ("httperror", "cushman-wakefield/lease reported an error: HTTP 403"),
    ("missing_sources", "Cushman partial partition refused: Cushman partial requires both source transactions"),
    ("omitted_mate", "Cushman partial partition refused: Cushman held inventory partition differs"),
    ("unknown_url_changed", "Cushman partial partition refused: Cushman held identity reason differs"),
    ("stripped_holds", "Cushman partial partition refused: Cushman complete pass is not reconciled"),
    ("canonical_alias", "Cushman partial partition refused: Cushman held canonical identity partition differs"),
])
def test_unsafe_or_unproven_projection_is_refused_with_its_reason(tmp_path, damage, reason):
    path, data, manifest, _ = fixture(tmp_path)
    hold = data["sources"][0]["retainedObservations"][0]["held"][0]
    if damage == "duplicate_position":
        hold["position"] = 0
    elif damage == "foreign_identity":
        data["listings"][0]["url"] = "https://other.example/property/else"
    elif damage == "httperror":
        data["sources"][1]["error"] = "HTTP 403"
    elif damage == "missing_sources":
        del data["sources"]
    elif damage == "omitted_mate":
        data["sources"][0]["totalAvailableOnSource"] += 1
    elif damage == "stripped_holds":
        data["sources"][0]["truncated"] = False
        del data["sources"][0]["retainedObservations"]
    elif damage == "canonical_alias":
        hold.update(reason="missing_provider_id", row={"url": data["listings"][1]["url"]})
    else:
        hold["row"]["url"] = "https://www.cushmanwakefield.com/property/known"
    write(path, data)
    with pytest.raises(ArtifactValidationError, match=f"^{reason}$"):
        validate_source_artifact(path, SOURCE, data["runMeta"]["startedAt"],
                                 expected_generation_id=manifest["run_id"])


@pytest.mark.parametrize("alias", ["primary_url", "native_id", "relative_url"])
def test_cross_pass_alias_is_held_without_losing_unrelated_peers(tmp_path, alias):
    _, data, _, _ = fixture(tmp_path)
    lease = data["listings"].pop()
    sale, lease_pass = data["sources"]
    seed = sale["retainedObservations"][0]["held"][0]
    if alias == "primary_url":
        seed.update(reason="missing_provider_id", row={"url": lease["url"]})
    elif alias == "native_id":
        seed["row"]["id"] = lease["rawCushmanApi"]["id"]
    else:
        seed["row"]["relative_url"] = "/property/lease"
    lease_pass.update(truncated=True, listingsCollected=0, retainedObservations=[{
        "schema": "cushman-inventory-holds-v1", "total": 1,
        "held": [{"position": 0, "row": lease["rawCushmanApi"], "reason": "held_identity_alias"}],
    }])
    assert verify_partition(data) == 2


def test_transitive_held_alias_cannot_update_through_a_healthy_looking_row(tmp_path):
    _, data, _, _ = fixture(tmp_path)
    sale, lease = data["listings"]
    held = data["sources"][0]["retainedObservations"][0]["held"][0]
    held["row"]["id"] = lease["rawCushmanApi"]["id"]
    lease["rawCushmanApi"]["relative_url"] = "/property/sale"
    data["listings"].remove(lease)
    data["sources"][1].update(truncated=True, listingsCollected=0, retainedObservations=[{
        "schema": "cushman-inventory-holds-v1", "total": 1,
        "held": [{"position": 0, "row": lease["rawCushmanApi"], "reason": "held_identity_alias"}],
    }])
    assert sale in data["listings"]
    with pytest.raises(ValueError, match="held canonical identity partition"):
        verify_partition(data)


def test_direct_writer_refuses_without_the_guarded_claim(tmp_path):
    path, _, _, _ = fixture(tmp_path)
    result = subprocess.run(
        [sys.executable, "cre_ingest.py", "--in", str(path), "--dry-run", "--require-strict-freshness"],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=20,
    )
    assert result.returncode != 0
    assert "Cushman partial artifact without guarded checkpoint admission" in result.stderr


def test_summary_requires_partial_generation_readback(tmp_path):
    path, _, manifest, report = fixture(tmp_path)
    bind = admit(path, manifest, report, code_sha="a" * 40, dirty=False, phase="source")
    checkpoint = manifest["sources"][SOURCE]
    checkpoint["gate"] = report["per_source"][SOURCE]
    checkpoint["readback"] = {
        "ok": True, "kind": bind["scope"], "whole_source_coverage": False, "generation_id": manifest["run_id"],
        "expected_staged_unique": 2, "latest_inventory_batch_active": 2, "inventory_fingerprint": {"publicationStatus": "partial"},
    }
    assert qualified_summary(checkpoint, manifest["run_id"]) == {
        "qualification": "qualified_partial_subset", "partial": True, "whole_source_coverage": False,
        "emitted_count": 2, "held_count": 1,
    }
    checkpoint["readback"]["latest_inventory_batch_active"] = 1
    assert qualified_summary(checkpoint, manifest["run_id"]) is None
