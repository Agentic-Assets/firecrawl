"""Pin the already-settled provider-rate-limit path without further requests."""

import hashlib
import json
from datetime import UTC, datetime

import pytest
from avison.partition import SOURCE, project, stage
from avison.settled_rate_limit import RATE_LIMIT_DETAIL_ERROR
from avison.sql import _payload


def spool_from_fixture(data, generation, attempt):
    """Represent completed and interrupted positions using the collector's spool format."""
    records = [{"schema": "avison-young-partial-pages/v1", "sourceKey": SOURCE,
                "generation": generation, "attempt": attempt["number"]}]
    for entry in data["sources"]:
        tx = entry["transaction"]
        receipt, = entry["retainedObservations"]
        rows = [row for row in data["listings"] if row["transactionMode"] == tx]
        common = {"transaction": tx, "pass": 1, "observedAt": data["runMeta"]["finishedAt"]}
        for position, row in enumerate(rows, 1):
            records.append({**common, "kind": "validated_detail", "page": position, "documents": [row]})
        validated = [{"id": native, "sourceOrdinal": ordinal, "state": "validated"}
                     for native, ordinal in zip(receipt["validatedIds"], receipt["validatedOrdinals"], strict=True)]
        records.append({**common, "kind": "detail_outcomes", "page": 1, "documents": validated + receipt["held"]})
    rejected = {**data, "listings": [], "totalListings": 0,
                "sources": [{"sourceKey": SOURCE, "transaction": tx, "supported": True,
                             "error": RATE_LIMIT_DETAIL_ERROR if tx == "lease" else "Error: incomplete detail pass"}
                            for tx in ("sale", "lease")]}
    return rejected, records


def bind_capture(rejected, records, attempt):
    raw = json.dumps(rejected).encode()
    spool = b"".join((json.dumps(record) + "\n").encode() for record in records)
    attempt["rejected_artifact_sha256"] = hashlib.sha256(raw).hexdigest()
    attempt["avison-young_partial"] = {
        "state": "sealed_local", "coverage": "unverified", "outcome": "source_error",
        "main_sha256": attempt["rejected_artifact_sha256"], "bytes": len(spool),
        "sha256": hashlib.sha256(spool).hexdigest(), "observationRecords": len(records) - 1,
        "path": f"avison-young-partial/attempt-{attempt['number']}.jsonl",
    }
    return raw, spool


@pytest.fixture
def capture():
    generation = "2026-12-08T075000Z-123456789abc"
    start, observed = "2026-12-08T07:50:00Z", "2026-12-08T07:50:06Z"
    finish = "2026-12-08T07:51:00Z"
    listings, sources = [], []
    for tx, native, held_native in (("sale", "9101", "9102"), ("lease", "9201", "9202")):
        url = f"https://example.sharplaunch.com/{native}"
        listings.append({"sourceKey": SOURCE, "transactionMode": tx, "id": native,
                         "rawSharpLaunch": {"id": int(native), "url": url, "status": "active"},
                         "url": url, "canonicalUrl": url, "name": "Verified property", "transactionType": tx,
                         "inventoryObservedAt": observed, "detailObservedAt": observed,
                         "freshnessProvenance": {"generationId": generation, "detailScope": "detail_page",
                                                 "cacheDisposition": "live"}})
        held = {"id": held_native, "state": "unattempted", "sourceOrdinal": 2,
                "feedObservation": {"sourceKey": SOURCE, "qualification": "unverified", "observedAt": observed,
                                    "sourceRowJson": json.dumps({"id": int(held_native), "status": "active"})}}
        sources.append({"transaction": tx, "retainedObservations": [
            {"validatedIds": [native], "validatedOrdinals": [0], "held": [held]},
        ]})
    data = {"sources": sources, "listings": listings, "totalListings": len(listings), "brokers": [],
            "runMeta": {"mode": "partial", "evidenceOnly": True, "evidencePurpose": "avison_young_inventory_holds",
                        "transactions": ["sale", "lease"], "startedAt": start, "finishedAt": finish,
                        "freshness": {"requireFreshDetails": False, "requireFreshPropertyDetails": True,
                                      "generationId": generation, "generationStartedAt": start}}}
    manifest = {"run_id": generation, "started_at": start, "collector_git_sha": "a" * 40,
                "collector_git_dirty": False, "config": {"additive": True, "mark_missing": False,
                "status_activation": False, "transactions": ["sale", "lease"], "max_items": 0, "sources": [SOURCE]}}
    attempt = {"rc": 100, "number": 1, "started_at": start, "finished_at": finish,
               "rejected_artifact": f"rejected/{SOURCE}-attempt-1.json"}
    return (*spool_from_fixture(data, generation, attempt), manifest, attempt)


NOW = datetime(2026, 12, 8, 8, tzinfo=UTC)


@pytest.mark.parametrize("rc", [74, 100])
def test_rate_limit_preserves_verified_peers_without_claiming_coverage(capture, rc):
    rejected, records, manifest, attempt = capture
    attempt["rc"] = rc
    raw, spool = bind_capture(rejected, records, attempt)
    proof = project(raw, manifest, attempt, now=NOW, spool=spool)
    assert proof["sourceRateLimited"] is True and proof["sourceHeldOccurrences"] == 2
    assert proof["sourceSpoolSha256"] == attempt["avison-young_partial"]["sha256"]
    assert {row["external_id"] for row in stage(proof)} == {"9101", "9201"}
    assert all(entry["truncated"] for entry in proof["sources"])


@pytest.mark.parametrize(("source_units", "staged_units"), [(9, 9), (9.0, 9), (9.5, None)])
def test_positive_sql_stages_integer_units_and_preserves_source_evidence(
    capture, source_units, staged_units
):
    rejected, records, manifest, attempt = capture
    detail = next(
        item["documents"][0]
        for item in records
        if item.get("kind") == "validated_detail" and item["transaction"] == "sale"
    )
    detail.update(units=source_units, parkingRatio=1.25)
    raw, spool = bind_capture(rejected, records, attempt)
    proof = project(raw, manifest, attempt, now=NOW, spool=spool)

    staged = {row["external_id"]: row for row in stage(proof)}
    payload = {
        item["row"]["external_id"]: item
        for item in _payload(proof, manifest["run_id"], "a" * 64, "1" * 32)
    }

    assert staged.keys() == payload.keys() == {"9101", "9201"}
    assert staged["9101"]["units"] == staged_units
    assert type(staged["9101"]["units"]) is type(staged_units)
    assert payload["9101"]["row"]["units"] == staged_units
    assert type(payload["9101"]["row"]["units"]) is type(staged_units)
    assert payload["9101"]["row"]["parking_ratio"] == 1.25
    recorded_units = payload["9101"]["evidence"]["listings"][0]["units"]
    assert recorded_units == source_units
    assert type(recorded_units) is type(source_units)


def test_same_position_tenure_hold_excludes_only_its_identity(capture):
    rejected, records, manifest, attempt = capture
    sale_detail = records[1]["documents"][0]
    records[2]["documents"].append({"id": sale_detail["id"], "sourceOrdinal": 0, "state": "failed",
                                   "reason": "selection_unclassified", "feedObservation": {
                                       "sourceKey": SOURCE, "qualification": "unverified",
                                       "observedAt": sale_detail["inventoryObservedAt"],
                                       "sourceRowJson": json.dumps(sale_detail["rawSharpLaunch"])}})
    raw, spool = bind_capture(rejected, records, attempt)
    proof = project(raw, manifest, attempt, now=NOW, spool=spool)
    assert {row["external_id"] for row in stage(proof)} == {"9201"}
    assert proof["sourceHeldOccurrences"] == 3


@pytest.mark.parametrize("fault", ["403", "unsettled", "bad hash", "omitted peer", "wrong identity", "unsettled position",
                                   "wrong transaction", "future detail", "record after outcomes", "clock reversal"])
def test_rate_limit_refuses_changed_or_unsettled_evidence(capture, fault):
    rejected, records, manifest, attempt = capture
    if fault == "403":
        rejected["sources"][1]["error"] = "Error: Avison Young detail returned HTTP 403"
    elif fault == "unsettled":
        attempt["rc"] = 101
    elif fault == "omitted peer":
        del records[1]
    elif fault == "wrong identity":
        records[2]["documents"][0]["id"] = "9999"
    elif fault == "unsettled position":
        records[2]["documents"][1]["state"] = "started"
    elif fault == "wrong transaction":
        records[1]["documents"][0]["transactionMode"] = "lease"
    elif fault == "future detail":
        records[1]["observedAt"] = "2026-12-08T07:50:04Z"
    elif fault == "record after outcomes":
        records[1], records[2] = records[2], records[1]
    elif fault == "clock reversal":
        records[2]["observedAt"] = "2026-12-08T07:50:30Z"
    raw, spool = bind_capture(rejected, records, attempt)
    if fault == "bad hash":
        spool += b"\n"
    with pytest.raises(ValueError):
        project(raw, manifest, attempt, now=NOW, spool=spool)
