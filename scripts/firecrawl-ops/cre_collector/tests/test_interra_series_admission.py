"""Interra opt-in propagation and terminal child reconciliation, offline only."""

import hashlib
import json

import cre_checkpoint_series as series
import pytest


def config(enabled=True, *, sources=None, pipeline=False):
    return series.series_config(
        sources=["interra-realty"] if sources is None else sources,
        page_cap=400,
        concurrency=1,
        attempts_per_source=1,
        max_resume_age_hours=24,
        max_host_cpu_percent=90,
        cpu_sustain_seconds=30,
        cpu_sample_seconds=2,
        nice=15,
        pipeline=pipeline,
        admit_current_inventory_source="interra-realty" if enabled else None,
    )


def child(parent_config, run_id="child"):
    return {
        "run_id": run_id,
        "collector_git_sha": "a" * 40,
        "status": "additive_scope_complete_current_inventory",
        "error": None,
        "config": series._expected_child_config("interra-realty", parent_config),
        "scope": {
            "kind": "collector_registry_additive_current_inventory",
            "whole_source_coverage": False,
        },
        "started_at": "2026-10-15T12:00:01Z",
        "finished_at": "2026-10-15T12:00:02Z",
    }


def interra_pipeline_checkpoint(run, manifest, unit, *, held=True):
    """Attach the synthetic official gate and exact commit proof to a singleton unit."""
    source = "interra-realty"
    artifact = {"sha256": "b" * 64, "bytes": 400, "staged_unique": 3}
    attempt = "d" * 32
    target = manifest["preflight"]["database_target"]["value"]
    policy = manifest["config"]["current_inventory_admissions"][source]
    binding = {
        "schema": "interra-identity-partial-v1",
        "generation_id": manifest["run_id"],
        "producer_sha": manifest["collector_git_sha"],
        "attempt_id": attempt,
        "artifact_sha256": artifact["sha256"],
        "database_target_sha256": target,
    }
    gate_report = {"per_source": {source: {
        "verdict": "ok_additive_current_inventory",
        "mark_missing_safe": False,
        "current_inventory_proof": {
            "schema": "interra-current-inventory-v1",
            "scope": "additive_current_inventory",
            "artifact_sha256": artifact["sha256"],
            "collector_git_sha": manifest["collector_git_sha"],
            "database_target_sha256": target,
            "source_policy_sha256": policy["source_policy_sha256"],
            "generation_id": manifest["run_id"],
            "generation_started_at": manifest["started_at"],
            "emitted_count": 3,
        },
    }}}
    raw = json.dumps(gate_report).encode()
    digest = hashlib.sha256(raw).hexdigest()
    gate_path = f"gates/{source}.json"
    aggregate_path = f"pipeline/{unit['unit_id']}/aggregate-gate.json"
    for path in (gate_path, aggregate_path):
        output = run / path
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(raw)
    unit["aggregate_gate"] = {"path": aggregate_path, "sha256": digest, "rc": 0, "non_ok_sources": []}
    proof = {
        **binding, "outcome": "exact_commit", "staged_count": 3,
        "emitted_count": 2 if held else 3, "held_external_ids": ["101"] if held else [],
    }
    return {
        "state": "ingested",
        "artifact": artifact,
        "gate": {**gate_report["per_source"][source], "path": gate_path, "sha256": digest},
        "ingest": {"rc": 0, "attempt_id": attempt, "interra_identity_binding": binding,
                   "interra_pipeline_unit_id": unit["unit_id"]},
        "readback": {
            "ok": True,
            "expected_staged_unique": proof["emitted_count"],
            "interra_identity_proof": proof,
            **({"kind": "interra_identity_partial", "whole_source_coverage": False} if held else {}),
        },
    }


def test_opt_in_only_configuration_and_real_child_argv(tmp_path):
    ordinary, enabled = config(False), config()
    assert "current_inventory_admission" not in ordinary
    assert {
        k: v for k, v in enabled.items() if k != "current_inventory_admission"
    } == ordinary
    for cfg, expected in [(ordinary, False), (enabled, True)]:
        argv = series.build_checkpoint_argv(
            "interra-realty",
            child_out_root=tmp_path / "runs",
            env_file=None,
            config=cfg,
        )
        assert ("--admit-current-inventory-source" in argv) is expected
        if expected:
            assert argv[-2:] == ["--admit-current-inventory-source", "interra-realty"]
    parent = series.new_manifest(tmp_path, git_sha="a" * 40, config=enabled)
    assert parent["scope"] == child(enabled)["scope"]
    assert "scope" not in series.new_manifest(
        tmp_path, git_sha="a" * 40, config=ordinary
    )


@pytest.mark.parametrize(
    "mutation",
    [
        "legacy_status",
        "whole_coverage",
        "wrong_scope",
        "missing_admission",
        "policy_drift",
        "wrong_source",
        "wrong_transactions",
        "malformed_scope",
    ],
)
def test_terminal_admission_rejects_mismatched_child(mutation):
    cfg = config()
    value = child(cfg)
    if mutation == "legacy_status":
        value["status"] = series.SUCCESS_STATUS
    elif mutation == "whole_coverage":
        value["scope"]["whole_source_coverage"] = True
    elif mutation == "wrong_scope":
        value["scope"]["kind"] = "collector_registry"
    elif mutation == "missing_admission":
        value["config"].pop("current_inventory_admission")
    elif mutation == "policy_drift":
        value["config"]["current_inventory_admission"] = {
            "source_key": "interra-realty",
            "source_policy_sha256": "0" * 64,
        }
    elif mutation == "wrong_source":
        value["config"]["sources"] = ["hanley"]
    elif mutation == "wrong_transactions":
        value["config"]["transactions"] = ["sale"]
    elif mutation == "malformed_scope":
        value["scope"] = []
    assert not series._child_succeeded(value, cfg)
    assert series._reconciled_state(value, cfg) == "failed_global"


def test_additive_success_cannot_be_imported_into_ordinary_parent():
    assert series._child_succeeded(child(config()), config())
    assert not series._child_succeeded(child(config()), config(False))
    assert series._child_succeeded({"status": series.SUCCESS_STATUS}, config(False))


@pytest.mark.parametrize("fault", [None, "attempt", "target", "held_count", "whole_source"])
def test_mixed_interra_readback_stays_partial(fault):
    from cre_notification_summary import _artifact_expected_count, _subset_summary_fields

    cfg = config()
    value = child(cfg)
    binding = {
        "schema": "interra-identity-partial-v1",
        "generation_id": value["run_id"],
        "artifact_sha256": "b" * 64,
        "database_target_sha256": "c" * 64,
        "attempt_id": "d" * 32,
        "producer_sha": value["collector_git_sha"],
    }
    proof = {**binding, "outcome": "exact_commit", "staged_count": 3,
             "emitted_count": 2, "held_external_ids": ["101"]}
    readback = {
        "kind": "interra_identity_partial",
        "ok": True,
        "whole_source_coverage": False,
        "expected_staged_unique": 2,
        "interra_identity_proof": proof,
    }
    value.update(
        status="qualified_partial_subset",
        scope={"kind": "collector_registry_verified_subset", "whole_source_coverage": False},
        preflight={"database_target": {"value": binding["database_target_sha256"]}},
        sources={"interra-realty": {
            "artifact": {"sha256": binding["artifact_sha256"], "staged_unique": 3},
            "gate": {"verdict": "ok_additive_current_inventory"},
            "ingest": {"attempt_id": binding["attempt_id"], "interra_identity_binding": binding},
            "readback": readback,
        }},
    )
    if fault == "attempt":
        proof["attempt_id"] = "e" * 32
    elif fault == "target":
        proof["database_target_sha256"] = "e" * 64
    elif fault == "held_count":
        proof["held_external_ids"] = ["101", "102"]
    elif fault == "whole_source":
        readback["whole_source_coverage"] = True

    assert series._child_succeeded(value, cfg) == (fault is None)
    assert series._reconciled_state(value, cfg) == (
        "qualified_partial_subset" if fault is None else "failed_global"
    )
    if fault is None:
        assert _artifact_expected_count(value, "interra-realty", 2) == 3
        summary = _subset_summary_fields(value, "interra-realty", 2)
        assert summary["emitted_count"] == 2 and summary["held_count"] == 1
        assert summary["partial"] is True and summary["whole_source_coverage"] is False


def interra_qualified_inputs(tmp_path, *, held):
    from test_pipeline_configuration import RUN_ID, qualified_child

    source = "interra-realty"
    cfg = config(sources=[source, "cbre"], pipeline=True)
    run = tmp_path / RUN_ID
    value = qualified_child(run)
    value.update(
        config=series._expected_child_config(f"{source},cbre", cfg),
        collector_git_sha="a" * 40,
        collector_git_dirty=False,
        preflight={"database_target": {"algorithm": "sha256", "value": "c" * 64}},
    )
    (unit,) = value["pipeline"]["units"]
    unit.update(sources=[source], candidate_sources=[source])
    checkpoint = interra_pipeline_checkpoint(run, value, unit, held=held)
    db_proof = checkpoint["readback"]["interra_identity_proof"]
    emitted = db_proof["emitted_count"]
    common_readback = value["sources"]["cbre"]["readback"]
    checkpoint["readback"] = {**common_readback, **checkpoint["readback"],
                              "latest_inventory_batch_active": emitted}
    checkpoint["readback"]["inventory_fingerprint"] = {
        **common_readback["inventory_fingerprint"], "sourceId": source, "rowCount": emitted,
        "publicationStatus": "partial" if held else "complete",
    }
    value["sources"][source] = checkpoint
    result = value["pipeline"]["source_results"].pop("cbre")
    value["pipeline"]["source_results"][source] = result
    result["artifact_sha256"] = checkpoint["artifact"]["sha256"]
    if held:
        result.update(qualification="qualified_partial_subset", partial=True,
                      whole_source_coverage=False, emitted_count=emitted, held_count=1)
    path = run / unit["validation_path"]
    report = json.loads(path.read_bytes())
    report["queries"]["freshness_generations"][0].update(
        source_key=source, active=str(emitted), persisted_inventory_observed=str(emitted)
    )
    report["queries"]["inventory_generation_fingerprints"][0].update(
        source_key=source, row_count=str(emitted)
    )
    report["interra_identity_readback"] = dict(db_proof)
    return run, value, unit, report


@pytest.mark.parametrize(
    ("held", "fault"),
    [(False, None), (True, None), (True, "mixed_unit"), (True, "foreign_unit"),
     (True, "gate_changed"), (True, "aggregate_changed"), (True, "no_admission"),
     (True, "changed_policy"), (True, "wrong_source"),
     (True, "result_downgrade"), (True, "held_count"), (False, "missing_proof")],
)
def test_pipeline_interra_qualifies_only_exact_singleton_evidence(tmp_path, held, fault, monkeypatch):
    from test_pipeline_configuration import qualification_context

    source = "interra-realty"
    run, value, unit, report = interra_qualified_inputs(tmp_path, held=held)
    checkpoint = value["sources"][source]
    result = value["pipeline"]["source_results"][source]
    if fault == "mixed_unit":
        unit["sources"].append("cbre")
    elif fault == "foreign_unit":
        checkpoint["ingest"]["interra_pipeline_unit_id"] = "unit-0002"
    elif fault in {"gate_changed", "aggregate_changed"}:
        entry = checkpoint["gate"] if fault == "gate_changed" else unit["aggregate_gate"]
        (run / entry["path"]).write_text("{}", encoding="utf-8")
    elif fault == "no_admission":
        value["config"].pop("current_inventory_admissions")
    elif fault == "changed_policy":
        value["config"]["current_inventory_admissions"][source]["source_policy_sha256"] = "e" * 64
    elif fault == "wrong_source":
        value["config"]["current_inventory_admissions"][source]["source_key"] = "cbre"
    elif fault == "result_downgrade":
        for key in ("qualification", "partial", "whole_source_coverage", "emitted_count", "held_count"):
            result.pop(key)
    elif fault == "held_count":
        result["held_count"] = True  # bool aliases int 1 without an exact JSON comparison
    elif fault == "missing_proof":
        report.pop("interra_identity_readback")
    raw = json.dumps(report).encode()
    (run / unit["validation_path"]).write_bytes(raw)
    result["validation_sha256"] = unit["validation_sha256"] = hashlib.sha256(raw).hexdigest()

    # A later source policy revision cannot rewrite a historical receipt.
    with monkeypatch.context() as patch:
        patch.setattr("cre_current_inventory_admission.configuration",
                      lambda key: {"source_key": key, "source_policy_sha256": "f" * 64})
        assert series.pipeline_source_qualified(value, source, **qualification_context(run)) is (fault is None)
    if fault is None:
        assert series._verified_pipeline_source_state(value, source, config(sources=[source, "cbre"], pipeline=True)) == (
            "qualified_partial_subset" if held else "complete"
        )


@pytest.mark.parametrize(("held", "corrupt"), [(True, False), (False, False), (True, True)])
def test_reconciled_pipeline_board_shows_only_bound_interra_holds(tmp_path, held, corrupt):
    from cre_series_status import build_snapshot
    from test_pipeline_configuration import PARENT_START

    source = "interra-realty"
    selected = [source, "cbre"]
    run, value, unit, report = interra_qualified_inputs(tmp_path / "runs", held=held)
    value.update(status="failed", error="Other source did not collect")
    value["sources"]["cbre"] = {"state": "collect_failed"}
    value["pipeline"]["source_results"]["cbre"] = {"state": "failed"}
    result = value["pipeline"]["source_results"][source]
    raw = json.dumps(report).encode()
    result["validation_sha256"] = unit["validation_sha256"] = hashlib.sha256(raw).hexdigest()
    (run / unit["validation_path"]).write_bytes(raw + b" " if corrupt else raw)
    (run / "manifest.json").write_text(json.dumps(value))
    parent = series.new_manifest(tmp_path, git_sha="a" * 40,
                                 config=config(sources=selected, pipeline=True),
                                 database_target=value["preflight"]["database_target"])
    parent["started_at"] = PARENT_START
    for key in selected:
        parent["sources"][key].update(
            state="running", checkpoint_run=f"runs/{run.name}",
            attempts=[{"started_at": value["started_at"]}],
        )

    series.reconcile_pipeline_series(tmp_path, parent)

    expected = {"inventory": 3, "emitted": 2, "held": 1} if held and not corrupt else None
    assert parent["sources"][source].get("subset_counts") == expected
    assert "subset_counts" not in parent["sources"]["cbre"]
    assert build_snapshot(parent, tmp_path / "manifest.json")["partial_subset_counts"] == (
        [{"source": source, **expected}] if expected else []
    )


@pytest.mark.parametrize("enabled", [True, False])
def test_stale_reconciliation_preserves_explicit_admission(tmp_path, enabled):
    cfg = config(enabled)
    parent = series.new_manifest(tmp_path, git_sha="a" * 40, config=cfg)
    checkpoint = parent["sources"]["interra-realty"]
    checkpoint.update(
        state="running",
        checkpoint_run="runs/child",
        attempts=[{"started_at": "2026-10-15T12:00:00Z"}],
    )
    value = child(cfg)
    if not enabled:
        value["status"] = series.SUCCESS_STATUS
    path = tmp_path / "runs/child/manifest.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(value))
    series.reconcile_stale_running_sources(tmp_path, parent)
    assert checkpoint["state"] == "complete"
    assert checkpoint["checkpoint_status"] == value["status"]


def test_run_series_accepts_only_exact_opt_in_child(tmp_path, monkeypatch):
    cfg = config()
    parent = series.new_manifest(tmp_path, git_sha="a" * 40, config=cfg)

    class Process:
        pid = 999999

        def wait(self, timeout=None):
            return 0

        def poll(self):
            return 0

    monkeypatch.setattr(series.subprocess, "Popen", lambda *_a, **_k: Process())
    monkeypatch.setattr(
        series,
        "_load_child_manifest",
        lambda *_a, **_k: (tmp_path / "runs/child/manifest.json", child(cfg)),
    )
    assert series.run_series(tmp_path, parent, env_file=None, retry_failed=False) == 0
    assert parent["status"] == "complete"
    assert parent["scope"]["whole_source_coverage"] is False
