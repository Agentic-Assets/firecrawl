"""Read-only cloud checkpoint receipt tests with frozen audit files."""

import hashlib
import json
from datetime import UTC, datetime

import pytest

import cre_series_control
from reporting import cloud_receipts
from tests.test_notification_summary import bind_interra_commit_recovery, bind_interra_pipeline_proof
from tests.test_pipeline_configuration import (
    PARENT_ATTEMPTS,
    PARENT_END,
    PARENT_START,
    RUN_ID,
    as_batch_load,
    qualified_child,
)

TARGET = "b" * 64
NOW = datetime(2026, 10, 15, 13, tzinfo=UTC)


def _save(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


@pytest.fixture
def series_root(monkeypatch, tmp_path):
    monkeypatch.setattr(
        cloud_receipts,
        "cloud_eligible_source_keys",
        lambda: ("cbre", "foundry-commercial"),
    )
    return tmp_path


def _pipeline(series_root, *, running=False):
    directory = series_root / "2026-10-15T120000Z"
    run = directory / "runs" / RUN_ID
    target = {"algorithm": "sha256", "value": TARGET}
    parent_state = "running" if running else "failed_global"
    parent = {
        "schema_version": 1,
        "series_id": directory.name,
        "started_at": PARENT_START,
        "finished_at": None if running else PARENT_END,
        "database_target": target,
        "collector_git_sha": "2" * 40,
        "collector_git_dirty": False,
        "status": "running" if running else "failed",
        "sources": {
            source: {
                "state": parent_state,
                "checkpoint_run": f"runs/{RUN_ID}",
                "attempts": PARENT_ATTEMPTS,
            }
            for source in ("cbre", "foundry-commercial")
        },
        "config": {
            "sources": ["cbre", "foundry-commercial"],
            "transactions": ["sale", "lease"],
            "pipeline": True,
            "page_cap": 0,
        },
    }
    child = qualified_child(run)
    child.update(
        schema_version=2,
        collector_git_sha=parent["collector_git_sha"],
        collector_git_dirty=False,
        preflight={"database_target": target},
        status=parent["status"],
        finished_at=parent["finished_at"],
        config={
            "pipeline": True,
            "sources": parent["config"]["sources"],
            "transactions": ["sale", "lease"],
            "max_items": 0,
            "additive": True,
            "mark_missing": False,
            "status_activation": False,
        },
    )
    child["sources"]["cbre"]["attempts"] = [{"started_at": "2026-10-15T12:00:05Z"}]
    child["sources"]["foundry-commercial"] = {
        "state": "collecting",
        "pipeline_stage": "fetching",
        "attempts": [{"started_at": "2026-10-15T12:00:50Z"}],
    }
    _save(directory / "manifest.json", parent)
    _save(run / "manifest.json", child)
    return run


@pytest.mark.parametrize("running", [False, True])
def test_verified_receipts_survive_active_and_failed_parents(series_root, running):
    run = _pipeline(series_root, running=running)
    if running:
        path = run / "manifest.json"
        path.write_bytes(path.read_bytes().ljust(6_572_037))
    summary = cloud_receipts.read_cloud_receipts(series_root, TARGET, now=NOW)
    assert summary["latestFullStartAt"] == "2026-10-15T12:00:00+00:00"
    assert summary["observedAt"] == NOW.isoformat() and summary["freeBytes"] > 0
    assert summary["sources"]["foundry-commercial"] == {
        "lastAttemptAt": "2026-10-15T12:00:50+00:00",
        "inProgress": running,
        "awaitingAudit": False,
        "receipts": [],
    }
    (saved,) = summary["sources"]["cbre"]["receipts"]
    assert saved["seriesId"] == summary["latestFullSeriesId"] == run.parent.parent.name
    assert (
        saved["artifactKey"]
        == "ingest:v1:ffe054fe7ae0cb6dc65c3af9b61d5209f439851db43d0ba5997337df154668eb"
    )
    assert (
        saved["savedCount"] == 1 and saved["heldCount"] is None and not saved["partial"]
    )
    assert saved["completeAt"] == "2026-10-15T12:00:15+00:00"


@pytest.mark.parametrize(
    ("status", "owner_live"),
    [("pending", True), ("pending", False), ("failed", False), ("passed", False)],
)
def test_batch_load_supplies_a_receipt_only_after_the_full_audit(series_root, monkeypatch, status, owner_live):
    run = _pipeline(series_root, running=status == "pending")
    directory = run.parent.parent
    parent_path = directory / "manifest.json"
    parent = json.loads(parent_path.read_text())
    invocation = "a" * 32
    parent["latest_invocation_control"] = {"invocation_id": invocation}
    _save(parent_path, parent)
    receipt = {"status": "running", "finished_unix_ms": None}

    def read_receipt(series_dir, invocation_id):
        assert (series_dir, invocation_id) == (directory, invocation)
        return receipt

    def validate_live_owner(series_dir, control):
        assert series_dir == directory and control is receipt
        if not owner_live:
            raise ProcessLookupError

    monkeypatch.setattr(cre_series_control, "read_receipt", read_receipt)
    monkeypatch.setattr(cre_series_control, "validate_live_owner", validate_live_owner)
    path = run / "manifest.json"
    child = as_batch_load(run, json.loads(path.read_text()), status)
    child["sources"]["cbre"].update(state="ingested", pipeline_stage="verified")
    _save(path, child)
    row = cloud_receipts.read_cloud_receipts(series_root, TARGET, now=NOW)["sources"]["cbre"]
    assert len(row["receipts"]) == (status == "passed")
    # A killed owner can leave the same running manifests as a live owner.
    assert row["inProgress"] is row["awaitingAudit"] is owner_live


def test_unverified_audit_and_other_target_do_not_supply_receipts(series_root):
    run = _pipeline(series_root, running=True)
    path = run / "pipeline/unit-0001/validation.json"
    path.write_bytes(path.read_bytes() + b" ")
    assert (
        cloud_receipts.read_cloud_receipts(series_root, TARGET, now=NOW)["sources"][
            "cbre"
        ]["receipts"]
        == []
    )
    foreign = cloud_receipts.read_cloud_receipts(series_root, "1" * 64, now=NOW)
    assert foreign["latestFullStartAt"] is None
    assert all(item["lastAttemptAt"] is None for item in foreign["sources"].values())


def test_active_pipeline_stage_cannot_hide_failed_source(series_root):
    child_path = _pipeline(series_root, running=True) / "manifest.json"
    child = json.loads(child_path.read_text())
    child["sources"]["foundry-commercial"]["state"] = "collect_failed"
    _save(child_path, child)
    report = cloud_receipts.read_cloud_receipts(series_root, TARGET, now=NOW)
    assert report["sources"]["foundry-commercial"]["inProgress"] is False


def test_foundry_partial_receipt_keeps_exact_job_identity_without_coverage():
    source = "foundry-commercial"
    checkpoint = {
        "artifact": {"sha256": "a" * 64, "foundry_active_peers": True},
        "subset_ingest_attempt_id": "c" * 32,
        "readback": {
            "whole_source_coverage": False,
            "inventory_fingerprint": {"publicationStatus": "complete"},
        },
    }
    child = {"run_id": RUN_ID, "sources": {source: checkpoint}}
    got = cloud_receipts._receipt(
        child, source, {"emitted_count": 4, "held_count": 2}, TARGET, NOW
    )
    assert got == {
        "artifactKey": "foundry-active-peers:" + "c" * 32,
        "jobId": "cccccccc-cccc-cccc-cccc-cccccccccccc",
        "completeAt": None,
        "savedCount": 4,
        "heldCount": 2,
        "partial": True,
    }


@pytest.mark.parametrize(
    "case", ["partial", "clean", "all_held", "audit", "count", "legacy_serial", "recovered", "unproved_recovery"]
)
def test_interra_receipt_uses_exact_job_without_crediting_held_rows(series_root, case, monkeypatch):
    from interra.identity_sql import _job_identity

    source = "interra-realty"
    run = _pipeline(series_root)
    child = json.loads((run / "manifest.json").read_bytes())
    child["config"]["sources"][0] = source
    checkpoint = child["sources"][source] = child["sources"].pop("cbre")
    result = child["pipeline"]["source_results"]
    result[source] = result.pop("cbre")
    child["pipeline"]["units"][0]["sources"] = [source]
    checkpoint["artifact"]["staged_unique"] = 3
    checkpoint["ingest"] = {"rc": 0}
    held = {"clean": (), "all_held": ("101", "102", "103")}.get(case, ("101",))
    proof = bind_interra_pipeline_proof(child, held=held)
    checkpoint["readback"]["inventory_fingerprint"]["publicationStatus"] = "complete"
    audit = {"interra_identity_readback": dict(proof)}
    if case == "audit":
        audit["interra_identity_readback"]["held_external_ids"] = ["102"]
    if case == "count":
        result[source]["emitted_count"] = 3
    if case in {"recovered", "unproved_recovery"}:
        bind_interra_commit_recovery(checkpoint, proved=case == "recovered")

    serial = case == "legacy_serial"
    if serial:
        config = child["config"]
        config.update(
            pipeline=False,
            sources=[source],
            current_inventory_admission=config.pop("current_inventory_admissions")[source],
        )
        qualify = cloud_receipts.interra_partial_child

        def qualify_legacy(child):
            return qualify(child)

        monkeypatch.setattr(cloud_receipts, "interra_partial_child", qualify_legacy)
    receipt = cloud_receipts._receipt(
        child, source, {} if serial else result[source], TARGET, NOW, serial_partial=serial, audit=audit
    )
    if case in {"all_held", "audit", "count", "unproved_recovery"}:
        assert receipt is None
        return
    assert (receipt["artifactKey"], receipt["jobId"]) == _job_identity(
        checkpoint["ingest"]["interra_identity_binding"]
    )
    assert (receipt["savedCount"], receipt["heldCount"]) == (3 - len(held), len(held))
    assert receipt["partial"] is bool(held)
    assert receipt["completeAt"] == (None if held else "2026-10-15T12:00:15+00:00")


def test_detail_required_clock_does_not_treat_missing_detail_as_complete():
    readback = {
        "evidence_class": "strict_detail",
        "earliest_inventory_observed_at": PARENT_START,
        "latest_inventory_observed_at": PARENT_END,
        "earliest_detail_observed_at": "",
        "latest_detail_observed_at": "",
    }
    checkpoint = {"readback": readback}
    assert (
        cloud_receipts._complete_at(
            {"sources": {"cbre": checkpoint}}, checkpoint, "cbre", NOW
        )
        is None
    )


@pytest.mark.parametrize("audit_agrees", [True, False])
def test_namespace_only_coverage_requires_bound_enumeration_and_scope_clock(
    series_root, monkeypatch, audit_agrees
):
    source = "cbre-dealflow"
    monkeypatch.setattr(
        cloud_receipts,
        "cloud_eligible_source_keys",
        lambda: (source, "foundry-commercial"),
    )
    run = _pipeline(series_root, running=True)
    parent = run.parents[1] / "manifest.json"
    manifest = json.loads(parent.read_text())
    manifest["sources"][source] = manifest["sources"].pop("cbre")
    manifest["config"]["sources"][0] = source
    _save(parent, manifest)

    path = run / "manifest.json"
    child = json.loads(path.read_text())
    child["config"]["sources"][0] = source
    checkpoint = child["sources"][source] = child["sources"].pop("cbre")
    observed_at = "2026-10-15T12:00:15Z"
    scope_at = "2026-10-15T12:00:16Z"
    checkpoint["artifact"].update(
        staged_unique=0, inventory_only=2, finished_at=observed_at
    )
    readback = checkpoint["readback"]
    readback.update(
        generation_id=None,
        expected_staged_unique=0,
        earliest_inventory_observed_at=None,
        latest_inventory_observed_at=None,
        inventory_only={
            "expected_active": 2,
            "active": 2,
            "latest_batch_active": 2,
            "latest_enumerated_at": observed_at,
            "scope_watermark_at": scope_at,
            "ok": True,
        },
    )
    readback["inventory_fingerprint"]["sourceId"] = source

    pipeline = child["pipeline"]
    result = pipeline["source_results"][source] = pipeline["source_results"].pop("cbre")
    (unit,) = pipeline["units"]
    unit["sources"] = [source]
    audit = run / unit["validation_path"]
    report = json.loads(audit.read_text())
    report["queries"]["freshness_generations"] = []
    report["queries"]["inventory_generation_fingerprints"][0]["source_key"] = source
    report["queries"]["inventory_only_index"] = [
        {
            "source_key": source,
            "active": "2",
            "latest_batch_active": "2",
            "latest_enumerated_at": observed_at,
            "scope_watermark_at": scope_at if audit_agrees else "2026-10-15T12:00:17Z",
        }
    ]
    _save(audit, report)
    result["validation_sha256"] = unit["validation_sha256"] = hashlib.sha256(
        audit.read_bytes()
    ).hexdigest()
    _save(path, child)

    (receipt,) = cloud_receipts.read_cloud_receipts(series_root, TARGET, now=NOW)[
        "sources"
    ][source]["receipts"]
    assert receipt["savedCount"] == 0
    assert receipt["partial"] is False
    assert receipt["completeAt"] == (
        "2026-10-15T12:00:15+00:00" if audit_agrees else None
    )


@pytest.mark.parametrize(
    ("source", "marker", "observation", "binding", "saved", "held"),
    [
        (
            "lyon-stahl",
            "lyon_partial",
            {"expected": 4, "held": ["identity"]},
            {"held_count": 3},
            4,
            3,
        ),
        (
            "nai-global",
            "nai_post_partial",
            {"emitted_count": 3, "held_count": 1},
            {},
            3,
            1,
        ),
        (
            "matthews",
            "matthews_partial",
            {"updated": [], "held": ["first", "second"]},
            {},
            0,
            2,
        ),
    ],
)
def test_serial_partial_receipt_uses_source_specific_qualified_audit(
    tmp_path, monkeypatch, source, marker, observation, binding, saved, held
):
    checkpoint = {
        "artifact": {"sha256": "a" * 64, marker: True},
        "subset_ingest_attempt_id": "c" * 32,
        "readback": {"observation": observation, "whole_source_coverage": False},
        "gate": {"current_inventory_proof": binding},
    }
    child = {
        "run_id": RUN_ID,
        "config": {
            "transactions": ["sale", "lease"],
            "max_items": 0,
            "additive": True,
            "mark_missing": False,
            "status_activation": False,
            "sources": [source],
        },
        "sources": {source: checkpoint},
    }
    monkeypatch.setattr(cloud_receipts, "_qualified_serial_audit", lambda *_args: {})
    row = {"receipts": []}
    cloud_receipts._append_receipt(
        tmp_path,
        {},
        tmp_path,
        child,
        source,
        {"state": "qualified_partial_subset"},
        row,
        {"value": TARGET},
        NOW,
        {},
    )

    (receipt,) = row["receipts"]
    assert receipt["savedCount"] == saved and receipt["heldCount"] == held
    assert receipt["partial"] is True and receipt["completeAt"] is None


@pytest.mark.parametrize("source", ["lyon-stahl", "colliers"])
def test_sealed_partial_is_pending_only_until_foreground_decision(source):
    checkpoint = {
        "state": "collect_failed",
        "attempts": [
            {
                "rc": 80,
                f"{source}_partial": {
                    "state": "sealed_local",
                    "outcome": "source_error",
                },
            }
        ],
    }
    child = {"pipeline": {"source_results": {}}}
    assert cloud_receipts._awaiting_partial_review(child, source, checkpoint)
    assert not cloud_receipts._awaiting_partial_review(
        child, source, checkpoint | {"terminal_collection_failure": True}
    )
    child["pipeline"]["source_results"][source] = {"state": "failed", "partial": True}
    assert not cloud_receipts._awaiting_partial_review(child, source, checkpoint)
