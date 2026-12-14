"""Diagnostics use only private telemetry from the verified checkpoint."""

import json

import pytest

import cre_notification_summary as proof
from linux.cre_run_metrics import metric_lines


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.setattr(proof, "COLLECTOR", tmp_path)
    result = {
        "series_id": "2026-12-14T061943Z",
        "run_id": "2026-12-14T061943Z-aaaaaaaaaaaa",
        "collector_git_sha": "a" * 40,
        "verified": True,
    }
    series = tmp_path / "out/checkpoint-series" / result["series_id"]
    folder = series / "runs" / result["run_id"]
    folder.mkdir(parents=True)
    child = {
        "run_id": result["run_id"],
        "collector_git_sha": result["collector_git_sha"],
        "collector_git_dirty": False,
        "started_at": "2026-12-14T06:19:43Z",
        "finished_at": "2026-12-14T06:20:41Z",
    }
    manifest = folder / "manifest.json"
    manifest.write_text(json.dumps(child))
    manifest.chmod(0o600)
    path = folder / "resource-usage.jsonl"
    records = [
        {
            "schema_version": 1,
            "kind": "cre_resource_usage",
            "run_id": result["run_id"],
            "session_id": "a" * 32,
            "observed_at": f"2026-12-14T06:19:4{i}Z",
            "host": {"cpu_percent": i * 10},
            "processes": {"rss_bytes": i * 2**20},
            "error": "private detail",
        }
        for i in (4, 6)
    ]
    path.write_text("\n".join(map(json.dumps, records)))
    path.chmod(0o600)
    return series, result, path


def test_exact_run_reports_sampled_values_only(run):
    series, result, _ = run
    assert metric_lines(series, result) == [
        "Average sampled host CPU  ·  50.0%",
        "Peak sampled collector memory (RSS)  ·  6.0 MiB",
    ]


@pytest.mark.parametrize(
    "case",
    ["id", "scope", "sha", "permissions", "symlink", "mismatch", "date", "missing"],
)
def test_bad_evidence_omits_diagnostics(run, case):
    series, result, path = run
    if case == "id":
        result["run_id"] = "../other"
    elif case == "scope":
        result["verified"] = False
    elif case == "sha":
        result["collector_git_sha"] = "b" * 40
    elif case == "permissions":
        path.chmod(0o644)
    elif case == "symlink":
        moved = path.parent.rename(series / "moved")
        path.parent.symlink_to(moved)
    elif case == "mismatch":
        path.write_text(path.read_text().replace(result["run_id"], "wrong", 1))
    elif case == "date":
        path.write_text(path.read_text().replace("06:19:44Z", "06:00:00Z"))
    else:
        path.unlink()
    assert metric_lines(series, result) == []
