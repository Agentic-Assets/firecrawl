"""Read-only status for a controlled pipeline whose owner could not settle."""

import json

import pytest

import cre_series_status as status


@pytest.fixture
def unsettled_pipeline():
    checkpoint = {
        "state": "running",
        "checkpoint_run": "runs/2026-12-15T032838Z-abc123",
        "checkpoint_status": None,
    }
    return {
        "schema_version": 1,
        "status": "failed",
        "config": {"pipeline": True, "sources": ["srs", "hanley"]},
        "sources": {"srs": checkpoint.copy(), "hanley": checkpoint.copy()},
        "error": "owned process cleanup_unknown; manual settlement required",
        "finished_at": "2026-12-15T03:38:00+00:00",
        "latest_invocation_control": {"work_deadline_seconds": 600},
    }


@pytest.mark.parametrize("state", ["running", "interrupted"])
def test_controlled_pipeline_cleanup_failure_remains_observable(
    tmp_path, unsettled_pipeline, state
):
    from reporting.series_board import render

    for item in unsettled_pipeline["sources"].values():
        item["state"] = state
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(unsettled_pipeline), encoding="utf-8")

    assert status.load_manifest(path) == unsettled_pipeline
    snapshot = status.build_snapshot(unsettled_pipeline, path)
    assert "Check settlement" in render(snapshot, 84, 20, 0)[0][1][0]


@pytest.mark.parametrize(
    "section,field,value",
    [
        (None, "error", "another error"),
        (None, "finished_at", None),
        (None, "latest_invocation_control", None),
        ("config", "pipeline", False),
        ("srs", "state", "complete"),
        ("srs", "checkpoint_status", "resource_guard_interrupted"),
        ("srs", "checkpoint_run", "runs/other-owner"),
    ],
)
def test_cleanup_failure_allowance_refuses_inconsistent_manifest(
    tmp_path, unsettled_pipeline, section, field, value
):
    if section is None:
        changed = unsettled_pipeline
    elif section == "config":
        changed = unsettled_pipeline[section]
    else:
        changed = unsettled_pipeline["sources"][section]
    changed[field] = value
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(unsettled_pipeline), encoding="utf-8")

    with pytest.raises(TypeError, match="inconsistent checkpoint-series manifest"):
        status.load_manifest(path)
