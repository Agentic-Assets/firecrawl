"""Read-only cloud checkpoint receipt tests with frozen audit files."""

import copy
import hashlib
import json
from datetime import UTC, datetime
from uuid import UUID

import pytest

import cre_series_control
from reporting import cloud_receipts
from tests.test_notification_summary import (
    bind_interra_commit_recovery,
    bind_interra_pipeline_proof,
)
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
        "monitored_source_keys",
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


def test_monitored_addition_remains_visible_without_a_successful_receipt(series_root, monkeypatch):
    monkeypatch.setattr(
        cloud_receipts, "monitored_source_keys",
        lambda: ("cbre", "foundry-commercial", "jll-investor"),
    )
    _pipeline(series_root)

    summary = cloud_receipts.read_cloud_receipts(series_root, TARGET, now=NOW)

    assert set(summary["sources"]) == {"cbre", "foundry-commercial", "jll-investor"}
    assert summary["sources"]["jll-investor"] == {
        "lastAttemptAt": None, "inProgress": False, "awaitingAudit": False, "receipts": [],
    }
    assert len(summary["sources"]["cbre"]["receipts"]) == 1
    assert summary["latestFullStartAt"] is summary["latestFullSeriesId"] is None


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
        "monitored_source_keys",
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


def _colliers_windows(series_root, monkeypatch, *, tail="gate_blocked", batch=None):
    import cre_colliers_partial_checkpoint as partial
    from cre_validate import BROKERAGE_QUERY_NAMES, VALIDATION_AUDIT_SCOPES
    from tests.test_colliers_partial_series import mixed_child

    monkeypatch.setattr(cloud_receipts, "monitored_source_keys", lambda: ("colliers",))
    run = _pipeline(series_root)
    parent_path = run.parent.parent / "manifest.json"
    parent = json.loads(parent_path.read_text())
    child = mixed_child(run)
    child.update(schema_version=2, collector_git_dirty=False,
                 status="interrupted" if tail == "partial_window_pending" else "failed",
                 config={"pipeline": True, "sources": ["colliers"],
                         "transactions": ["sale", "lease"], "max_items": 0,
                         "additive": True, "mark_missing": False, "status_activation": False})
    child["preflight"]["database_target"]["value"] = TARGET
    first = copy.deepcopy(child["sources"]["colliers"])
    first_result = copy.deepcopy(child["pipeline"]["source_results"]["colliers"])
    first_unit = copy.deepcopy(child["pipeline"]["units"][0])
    full = json.loads((run / first_unit["validation_path"]).read_text())
    windows, units = [], []
    private = run / "colliers-partial"
    private.mkdir(mode=0o700)
    for index, cursor, next_cursor in ((1, 1, 4), (2, 4, 7)):
        checkpoint = copy.deepcopy(first)
        digest = str(index) * 64
        attempt = str(index) * 32
        base = "colliers-partial/window-1" + (f"-{index}" if index > 1 else "")
        checkpoint["artifact"].update(path=base + "-artifact.json", sha256=digest)
        binding = checkpoint["gate"]["current_inventory_proof"]
        binding.update(cursor=cursor, next_cursor=next_cursor, artifact_sha256=digest,
                       database_target_sha256=TARGET)
        checkpoint["subset_ingest_attempt_id"] = attempt
        checkpoint["partial_cursor_settlement"].update(
            cursor=cursor, next_cursor=next_cursor, artifact_sha256=digest, attempt_id=attempt)
        observed = checkpoint["readback"]["observation"]
        observed.update(artifact_sha256=digest, attempt_id=attempt, database_target_sha256=TARGET)
        receipt = {"artifact": {"sha256": digest}, "proposedCursor": next_cursor,
                   "firstPosition": cursor, "sourceStopped": False, "rotationComplete": False,
                   "admitted": 1, "held": 2, "unattempted": 0}
        if index > 1:
            receipt["stopBeforePosition"] = 1
        receipt_path = run / (base + "-receipt.json")
        _save(receipt_path, receipt)
        receipt_path.chmod(0o600)
        receipt_digest = hashlib.sha256(receipt_path.read_bytes()).hexdigest()
        checkpoint["colliers_partial_worker"] = {
            "state": "settled", "attempt": 1, "window_index": index, "cursor": cursor,
            "receipt_path": base + "-receipt.json", "receipt_sha256": receipt_digest,
            "artifact_path": checkpoint["artifact"]["path"],
            "completion": {key: receipt[key] for key in ("firstPosition", "rotationComplete",
                "sourceStopped", "proposedCursor", "admitted", "held", "unattempted")},
        }
        unit = copy.deepcopy(first_unit)
        unit.update(unit_id=f"unit-{index:04d}", sources=["colliers"],
                    validation_path=f"pipeline/unit-{index:04d}/validation.json")
        unit["validation"]["path"] = unit["validation_path"]
        if index > 1:
            unit.update(started_at="2026-10-15T12:01:01Z", finished_at="2026-10-15T12:01:50Z")
        report = {**full, "colliers_partial_readback": copy.deepcopy(observed),
                  "generated_at": "2026-10-15T12:00:30Z" if index == 1 else "2026-10-15T12:01:10Z"}
        if batch is not None:
            report.update(validation_profile="brokerage", audit_brokerage="colliers",
                          audit_scope=VALIDATION_AUDIT_SCOPES["brokerage"],
                          queries={key: full["queries"][key] for key in BROKERAGE_QUERY_NAMES})
        _save(run / unit["validation_path"], report)
        unit["validation_sha256"] = hashlib.sha256((run / unit["validation_path"]).read_bytes()).hexdigest()
        result = {**first_result, "unit_id": unit["unit_id"], "artifact_sha256": digest,
                  "validation_path": unit["validation_path"], "validation_sha256": unit["validation_sha256"]}
        windows.append({"index": index, "state": "verified", "unit_id": unit["unit_id"],
                        "first_position": 1, "cursor": cursor, "next_cursor": next_cursor,
                        "artifact_sha256": digest, "attempt_id": attempt, "outcome": "exact_commit",
                        "receipt_path": base + "-receipt.json", "receipt_sha256": receipt_digest,
                        "checkpoint": checkpoint, "result": result})
        units.append(unit)
    current = copy.deepcopy(windows[-1]["checkpoint"])
    current.update(state=tail, attempts=[{"started_at": "2026-10-15T12:00:05Z"}],
                   partial_windows=windows)
    child["sources"] = {"colliers": current}
    child["pipeline"].update(units=units, source_results={"colliers": {"state": "failed"}},
                             status="reconciliation_required", commit_outcome_unknown=False)
    if batch is not None:
        _save(run / "batch-audit.json", {**full, "generated_at": "2026-10-15T12:01:51Z"})
        child["pipeline"].update(commit_sequence=2, batch_audit={
            "status": batch, "path": "batch-audit.json", "commit_sequence": 2,
            "sha256": hashlib.sha256((run / "batch-audit.json").read_bytes()).hexdigest(),
            "failures": [] if batch == "passed" else ["unpassed"],
        })
    parent.update(collector_git_sha=child["collector_git_sha"], status=child["status"],
                  config={"sources": ["colliers"], "transactions": ["sale", "lease"], "pipeline": True, "page_cap": 0},
                  sources={"colliers": {"state": "interrupted" if child["status"] == "interrupted" else "failed_global", "checkpoint_run": f"runs/{RUN_ID}",
                                        "attempts": copy.deepcopy(PARENT_ATTEMPTS)}})
    _save(parent_path, parent)
    _save(run / "manifest.json", child)

    def verified(path, projected, **_kwargs):
        checkpoint = projected["sources"]["colliers"]
        assert path == run / checkpoint["colliers_partial_worker"]["artifact_path"]
        return {"receipt": json.loads((run / checkpoint["colliers_partial_worker"]["receipt_path"]).read_bytes()),
                "staged": []}

    monkeypatch.setattr(partial, "verify_worker_artifact", verified)
    return run, child


@pytest.mark.parametrize("tail", ["gate_blocked", "partial_window_pending"])
@pytest.mark.parametrize("batch", [None, "passed", "pending", "failed"])
def test_colliers_receipts_bind_each_committed_window_after_a_later_stop(series_root, monkeypatch, tail, batch):
    _colliers_windows(series_root, monkeypatch, tail=tail, batch=batch)
    receipts = cloud_receipts.read_cloud_receipts(series_root, TARGET, now=NOW)["sources"]["colliers"]["receipts"]
    if batch in {"pending", "failed"}:
        assert receipts == []
    else:
        assert receipts == [{"artifactKey": None, "jobId": str(UUID(str(index) * 32)),
                             "completeAt": None, "savedCount": 1, "heldCount": 2, "partial": True,
                             "seriesId": "2026-10-15T120000Z"} for index in (1, 2)]


@pytest.mark.parametrize("fault", ["audit", "receipt", "clock", "cursor", "attempt", "unknown_write", "unknown_cursor"])
def test_colliers_windows_refuse_changed_or_unsettled_proof(series_root, monkeypatch, fault):
    run, child = _colliers_windows(series_root, monkeypatch)
    window = child["sources"]["colliers"]["partial_windows"][0]
    if fault == "audit":
        path = run / window["result"]["validation_path"]
        path.write_bytes(path.read_bytes() + b" ")
    elif fault == "receipt":
        path = run / window["receipt_path"]
        path.write_bytes(path.read_bytes() + b" ")
    elif fault == "clock":
        child["pipeline"]["units"][0]["finished_at"] = "2026-10-15T12:10:00Z"
    elif fault == "cursor":
        child["sources"]["colliers"]["partial_windows"][1]["cursor"] = 8
    elif fault == "attempt":
        window["checkpoint"]["subset_ingest_attempt_id"] = "f" * 32
    elif fault == "unknown_write":
        child["pipeline"]["commit_outcome_unknown"] = True
    else:
        child["sources"]["colliers"]["colliers_partial_worker"]["state"] = "settlement_unknown"
    _save(run / "manifest.json", child)
    assert cloud_receipts.read_cloud_receipts(series_root, TARGET, now=NOW)["sources"]["colliers"]["receipts"] == []


@pytest.mark.parametrize("sibling_finished, expected_count", [
    ("2026-10-15T12:01:50Z", 2),
    ("2026-10-15T12:01:52Z", 0),
])
def test_colliers_batch_audit_covers_unprojected_sibling_loads(
    series_root, monkeypatch, sibling_finished, expected_count
):
    run, child = _colliers_windows(series_root, monkeypatch, batch="passed")
    child["config"]["sources"].append("foundry-commercial")
    child["sources"]["foundry-commercial"] = {"state": "verified"}
    child["pipeline"]["units"].append({
        "unit_id": "unit-0003", "sources": ["foundry-commercial"], "state": "verified",
        "started_at": "2026-10-15T12:01:50Z", "finished_at": sibling_finished,
    })
    child["pipeline"]["commit_sequence"] = 3
    child["pipeline"]["batch_audit"]["commit_sequence"] = 3
    _save(run / "manifest.json", child)
    receipts = cloud_receipts.read_cloud_receipts(series_root, TARGET, now=NOW)["sources"]["colliers"]["receipts"]
    assert len(receipts) == expected_count


def test_colliers_no_write_window_adds_no_receipt_and_preserves_committed_windows(series_root, monkeypatch):
    run, child = _colliers_windows(series_root, monkeypatch)
    windows = child["sources"]["colliers"]["partial_windows"]
    checkpoint = copy.deepcopy(windows[-1]["checkpoint"])
    worker = checkpoint["colliers_partial_worker"]
    path = "colliers-partial/window-1-3-receipt.json"
    receipt = {"artifact": {"sha256": "3" * 64}, "proposedCursor": 9, "firstPosition": 7,
               "stopBeforePosition": 1, "sourceStopped": True, "rotationComplete": False,
               "admitted": 0, "held": 2, "unattempted": 0}
    _save(run / path, receipt)
    (run / path).chmod(0o600)
    digest = hashlib.sha256((run / path).read_bytes()).hexdigest()
    worker.update(state="settled_no_write", window_index=3, cursor=7, cursor_attempt_id="3" * 32,
                  receipt_path=path, receipt_sha256=digest,
                  artifact_path="colliers-partial/window-1-3-artifact.json",
                  completion={key: receipt[key] for key in ("firstPosition", "rotationComplete",
                      "sourceStopped", "proposedCursor", "admitted", "held", "unattempted")})
    windows.append({"index": 3, "state": "settled_no_write", "first_position": 1,
                    "cursor": 7, "next_cursor": 9, "artifact_sha256": "3" * 64,
                    "attempt_id": "3" * 32, "outcome": "settled_no_write",
                    "receipt_path": path, "receipt_sha256": digest, "checkpoint": checkpoint})
    _save(run / "manifest.json", child)
    receipts = cloud_receipts.read_cloud_receipts(series_root, TARGET, now=NOW)["sources"]["colliers"]["receipts"]
    assert [receipt["jobId"] for receipt in receipts] == [str(UUID(str(index) * 32)) for index in (1, 2)]
