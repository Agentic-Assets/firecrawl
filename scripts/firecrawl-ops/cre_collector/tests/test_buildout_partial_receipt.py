"""Exact partition checks refuse same-count identity swaps and binding drift."""

import copy
from uuid import uuid5

import pytest
from cre_ingest import (
    _RUN_UUID_NAMESPACE,
    artifact_run_identity_from_digests,
    build_sql,
    to_row,
)
from source_fields.buildout_partial_receipt import (
    MAX_ARTIFACT_BYTES,
    MAX_MEMBERS,
    PartitionEnvelopeExceeded,
    prepare_expected_bindings,
    staged_scope_within_bounds,
    validate_partial_readback,
    validate_partition_consistency,
)
from test_buildout_current_inventory import CODE, TARGET, setup


@pytest.fixture
def evidence():
    scope = {
        "source_key": "greysteel",
        "generation_id": "run-1",
        "artifact_sha256": "a" * 64,
        "database_target_sha256": "b" * 64,
        "collector_git_sha": "c" * 40,
        "staged_external_ids": ["Alpha", "beta", "Cobblestone-Village"],
    }
    emitted = [
        {"external_id": "Alpha", "listing_id": "11111111-1111-4111-8111-111111111111"},
        {"external_id": "beta", "listing_id": "22222222-2222-4222-8222-222222222222"},
    ]
    receipt = {
        "schema": "buildout-partition-v1",
        "source_key": "greysteel",
        "generation_id": "run-1",
        "artifact_sha256": "a" * 64,
        "database_target_sha256": "b" * 64,
        "collector_git_sha": "c" * 40,
        "attempt_id": "d" * 32,
        "job_id": str(
            uuid5(
                _RUN_UUID_NAMESPACE,
                f"{artifact_run_identity_from_digests(['a' * 64])[0]}:greysteel",
            )
        ),
        "held": ["Cobblestone-Village"],
        "held_related_ids": ["Cobblestone-Village", "old-key"],
        "held_preimage_sha256": "e" * 64,
        "witness_xid": "500",
        "emitted": emitted,
    }
    return scope, "d" * 32, receipt, copy.deepcopy(emitted)


def test_exact_subset_qualifies_and_all_held_is_refused(evidence):
    scope, attempt, receipt, rows = evidence
    result = validate_partition_consistency(
        scope, attempt, receipt, list(reversed(rows))
    )
    assert result == {
        "schema": receipt["schema"],
        "source_key": "greysteel",
        "generation_id": "run-1",
        "artifact_sha256": scope["artifact_sha256"],
        "database_target_sha256": scope["database_target_sha256"],
        "collector_git_sha": scope["collector_git_sha"],
        "attempt_id": attempt,
        "job_id": receipt["job_id"],
        "staged_count": 3,
        "emitted_count": 2,
        "held_count": 1,
        "held_external_ids": ["Cobblestone-Village"],
        "emitted_external_ids": ["Alpha", "beta"],
        "whole_source_coverage": False,
    }
    receipt["held"] = list(scope["staged_external_ids"])
    receipt["held_related_ids"] = list(scope["staged_external_ids"])
    receipt["emitted"] = []
    with pytest.raises(TypeError, match="partition readback is invalid"):
        validate_partition_consistency(scope, attempt, receipt, [])


@pytest.mark.parametrize(
    "mutation", ["swap", "missing", "extra", "parent", "duplicate", "held_overlap"]
)
def test_same_count_or_other_partition_mismatch_is_refused(evidence, mutation):
    scope, attempt, receipt, rows = evidence
    if mutation == "swap":
        rows[0]["external_id"] = "foreign"
    elif mutation == "missing":
        rows.pop()
    elif mutation == "extra":
        rows.append(
            {
                "external_id": "foreign",
                "listing_id": "44444444-4444-4444-8444-444444444444",
            }
        )
    elif mutation == "parent":
        rows[0]["listing_id"] = "44444444-4444-4444-8444-444444444444"
    elif mutation == "duplicate":
        rows.append(copy.deepcopy(rows[0]))
    else:
        receipt["held"].append("Alpha")
    with pytest.raises(ValueError):
        validate_partition_consistency(scope, attempt, receipt, rows)


@pytest.mark.parametrize(
    "field",
    [
        "source_key",
        "generation_id",
        "artifact_sha256",
        "database_target_sha256",
        "collector_git_sha",
        "attempt_id",
        "job_id",
    ],
)
def test_wrong_receipt_binding_is_refused(evidence, field):
    scope, attempt, receipt, rows = evidence
    receipt[field] = "wrong"
    with pytest.raises(ValueError):
        validate_partition_consistency(scope, attempt, receipt, rows)


def test_other_well_formed_job_is_refused(evidence):
    scope, attempt, receipt, rows = evidence
    receipt["job_id"] = "33333333-3333-4333-8333-333333333333"
    with pytest.raises(ValueError, match="receipt binding differs"):
        validate_partition_consistency(scope, attempt, receipt, rows)


def test_no_hold_cannot_be_reported_as_partial(evidence):
    scope, attempt, receipt, rows = evidence
    receipt["held"] = []
    with pytest.raises(ValueError, match="not a held partial"):
        validate_partition_consistency(scope, attempt, receipt, rows)


def test_partial_builder_requires_exactly_one_job():
    row = to_row(
        {"sourceKey": "greysteel", "id": "123", "url": "https://example.test/123"},
        {},
        "2026-11-11T00:00:00Z",
    )
    job = {
        "slug": "greysteel",
        "discovered": 1,
        "saved": 1,
        "errors": 0,
        "notes": "fixture",
    }
    for jobs in ([], [job, job]):
        with pytest.raises(
            ValueError, match="observation context does not match ingest scope"
        ):
            build_sql(
                [row],
                jobs,
                "2026-11-11T00:00:00Z",
                set(),
                buildout_observation_context={
                    "scope": {
                        "source_key": "greysteel",
                        "staged_external_ids": [row["external_id"]],
                    },
                    "prior": None,
                },
                buildout_partial_attempt="a" * 32,
            )


def test_partial_builder_requires_bound_observation():
    row = to_row(
        {"sourceKey": "greysteel", "id": "123", "url": "https://example.test/123"},
        {},
        "2026-11-11T00:00:00Z",
    )
    job = {
        "slug": "greysteel",
        "discovered": 1,
        "saved": 1,
        "errors": 0,
        "notes": "fixture",
    }
    with pytest.raises(ValueError, match="requires its admitted observation"):
        build_sql(
            [row],
            [job],
            "2026-11-11T00:00:00Z",
            set(),
            buildout_partial_attempt="a" * 32,
        )


@pytest.mark.parametrize("source", ["greysteel", "metro-commercial", "nai-hallmark", "nai-isaac", "nai-martens"])
def test_expected_bindings_derive_from_the_sealed_original_artifact(tmp_path, source):
    _run, path, _artifact, manifest, _report = setup(tmp_path, source=source)
    raw = path.read_bytes()
    scope, expected = prepare_expected_bindings(
        raw, manifest, source, producer_sha=CODE, target_sha=TARGET
    )
    assert set(expected) == set(scope["staged_external_ids"])
    assert set(expected["dual"]["native_ids"]) == {"10", "20"}
    assert expected["dual"]["transaction_type"] == "sale_or_lease"
    assert expected["dual"]["native_transactions"] == {
        "10": ["sale", "Sale"],
        "20": ["lease", "Lease"],
    }
    with pytest.raises(ValueError):
        prepare_expected_bindings(
            raw + b" ", manifest, source, producer_sha=CODE, target_sha=TARGET
        )


def test_partition_selection_preserves_ordinary_path_for_out_of_bounds_scope():
    allowed = {"staged_external_ids": [str(n) for n in range(MAX_MEMBERS)]}
    assert staged_scope_within_bounds(allowed, MAX_ARTIFACT_BYTES)
    assert not staged_scope_within_bounds(allowed, MAX_ARTIFACT_BYTES + 1)
    assert not staged_scope_within_bounds({"staged_external_ids": []}, 1)
    assert not staged_scope_within_bounds(
        {"staged_external_ids": [*allowed["staged_external_ids"], "extra"]}, 1
    )


def test_ordinary_artifact_can_exceed_partition_url_bound(tmp_path, monkeypatch):
    from source_fields import buildout_partial_receipt
    from source_fields.buildout import prepare_inventory_observation_scope

    source = "nai-isaac"
    _run, path, _artifact, manifest, _report = setup(tmp_path, source=source)
    raw = path.read_bytes()
    scope = prepare_inventory_observation_scope(
        raw, manifest, source, current_code_sha=CODE,
        current_git_dirty=False, current_target_sha256=TARGET,
    )
    monkeypatch.setattr(buildout_partial_receipt, "MAX_URL_BYTES", 4)
    assert staged_scope_within_bounds(scope, len(raw))
    with pytest.raises(PartitionEnvelopeExceeded, match="URL exceeds partition bound"):
        prepare_expected_bindings(raw, manifest, source, producer_sha=CODE, target_sha=TARGET)


@pytest.fixture
def readback_evidence(evidence):
    scope, attempt, receipt, rows = evidence
    members = {
        "Alpha": {"1": ["sale", "Sale"]},
        "beta": {"2": ["sale", "Sale"], "4": ["lease", "Lease"]},
        "Cobblestone-Village": {"3": ["sale", "Sale"]},
    }
    bindings = {
        key: {
            "source_url": f"https://example.test/{key}",
            "native_ids": list(native),
            "native_urls": {
                native_id: f"https://example.test/{key}" for native_id in native
            },
            "native_transactions": native,
            "transaction_type": "sale_or_lease" if key == "beta" else "sale",
            "scraped_at": "2026-11-11T12:00:00.123456Z",
        }
        for key, native in members.items()
    }
    actual = [
        {
            **row,
            "source_url": bindings[row["external_id"]]["source_url"],
            "native_ids": bindings[row["external_id"]]["native_ids"],
            "native_members": [
                {
                    "id": native_id,
                    "url": bindings[row["external_id"]]["source_url"],
                    "source": scope["source_key"],
                    "generation": scope["generation_id"],
                    "transaction_mode": mode,
                    "transaction_type": transaction,
                }
                for native_id, (mode, transaction) in members[
                    row["external_id"]
                ].items()
            ],
            "raw_shape_valid": True,
            "generation_id": scope["generation_id"],
            "transaction_type": bindings[row["external_id"]]["transaction_type"],
            "row_source": scope["source_key"],
            "index_source": scope["source_key"],
            "index_url": bindings[row["external_id"]]["source_url"],
            "index_present": True,
            "index_at": "2026-11-11T07:00:00.123456-05:00",
        }
        for row in rows
    ]
    snapshot = {
        "job_status": "partial",
        "job_saved": 2,
        "disappeared_events": 0,
        "held_preimage_sha256": "e" * 64,
        "rows": actual,
        "snapshot_xmax": "501",
        "partition_markers": 1,
        "observation_markers": 1,
    }
    return scope, attempt, bindings, receipt, snapshot


def test_source_native_index_and_held_preimage_are_compared(readback_evidence):
    result = validate_partial_readback(*readback_evidence)
    assert result["outcome"] == "exact_commit"
    assert result["emitted_count"] == 2 and result["whole_source_coverage"] is False
    assert (result["sale_count"], result["lease_count"], result["both_count"]) == (
        2,
        1,
        1,
    )


def test_preserved_canonical_type_counts_the_current_observation(readback_evidence):
    scope, attempt, bindings, receipt, snapshot = readback_evidence
    snapshot["rows"][0]["transaction_type"] = "sale_or_lease"
    result = validate_partial_readback(scope, attempt, bindings, receipt, snapshot)
    assert (result["sale_count"], result["lease_count"], result["both_count"]) == (
        2,
        1,
        1,
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("source_url", "https://example.test/wrong"),
        ("native_ids", ["999"]),
        ("generation_id", "older"),
        ("row_source", "foreign"),
        ("raw_shape_valid", False),
        ("index_source", "foreign"),
        ("index_url", "https://example.test/other"),
        ("index_present", False),
        ("index_at", "2026-11-11T12:00:00.123457Z"),
        ("transaction_type", "lease"),
    ],
)
def test_changed_source_native_or_index_is_not_accepted(
    readback_evidence, field, value
):
    scope, attempt, bindings, receipt, snapshot = readback_evidence
    snapshot["rows"][0][field] = value
    with pytest.raises(ValueError):
        validate_partial_readback(scope, attempt, bindings, receipt, snapshot)


@pytest.mark.parametrize(
    "field,value",
    [
        ("source", "foreign"),
        ("url", "https://example.test/wrong"),
        ("generation", "older"),
        ("id", "999"),
        ("transaction_mode", "lease"),
        ("transaction_type", "Lease"),
    ],
)
def test_changed_native_member_is_not_accepted(readback_evidence, field, value):
    scope, attempt, bindings, receipt, snapshot = readback_evidence
    snapshot["rows"][0]["native_members"][0][field] = value
    with pytest.raises(ValueError):
        validate_partial_readback(scope, attempt, bindings, receipt, snapshot)


@pytest.mark.parametrize(
    "field,value",
    [
        ("job_status", "completed"),
        ("job_saved", True),
        ("disappeared_events", 1),
        ("held_preimage_sha256", "f" * 64),
        ("snapshot_xmax", "500"),
        ("snapshot_xmax", "2147484148"),
        ("snapshot_xmax", True),
        ("partition_markers", 2),
        ("observation_markers", 0),
    ],
)
def test_job_event_or_preimage_drift_is_not_accepted(readback_evidence, field, value):
    scope, attempt, bindings, receipt, snapshot = readback_evidence
    snapshot[field] = value
    with pytest.raises(ValueError):
        validate_partial_readback(scope, attempt, bindings, receipt, snapshot)


@pytest.mark.parametrize("xid", ["0", "0500", "5e2", False])
def test_malformed_witness_xid_is_refused(readback_evidence, xid):
    scope, attempt, bindings, receipt, snapshot = readback_evidence
    receipt["witness_xid"] = xid
    with pytest.raises(ValueError, match="held preimage binding"):
        validate_partial_readback(scope, attempt, bindings, receipt, snapshot)
