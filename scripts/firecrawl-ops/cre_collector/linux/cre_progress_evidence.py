"""Observe feed stages for one live Linux invocation. Never infer listing counts."""

from __future__ import annotations

import re
import time
from pathlib import Path

import cre_run_result as report

import cre_series_control as control
from cre_notification_summary import require

proof = report.proof
_UNAVAILABLE = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    IndexError,
    AttributeError,
    OverflowError,
    RecursionError,
    control.SeriesControlError,
    report.safe.StopRefused,
)


def _live_series(audit):
    owner = audit["runnerOwner"]
    start = proof._dispatch_floor(None, owner, audit["dispatchUnixMs"])
    matches = []
    root = report.COLLECTOR / "out/checkpoint-series"
    for path in report._candidates(root, proof.SERIES_ID):
        try:
            # Skip old manifests without deserializing them. Recheck ownership
            # every time so completion, PID reuse and duplicate bindings fail shut.
            if (path / "manifest.json").lstat().st_mtime_ns // 1_000_000 < start:
                continue
            parent = report._read(path, "manifest.json", 1048576)
            invocation = parent["latest_invocation_control"]["invocation_id"]
            receipt = control.read_receipt(path, invocation)
            proof._require_linux_binding(parent, receipt["stop_owner"], owner, start)
            matches.append((path, parent, receipt))
        except _UNAVAILABLE:
            continue
    ((path, parent, receipt),) = matches
    require(
        parent["series_id"] == path.name
        and parent["schema_version"] == 1
        and parent["latest_invocation_admission"]["expected_sha"]
        == audit["expectedSha"]
        and parent["latest_invocation_admission"]["windows_admission_unix_ms"] is None
        and parent["latest_invocation_control"]["receipt"]
        == f".series-control/{receipt['stop_owner']['invocation_id']}.json"
        and receipt["status"] == "running"
        and receipt["local_settlement"] == "unknown"
        and receipt["finished_unix_ms"] is None
        and start <= receipt["started_unix_ms"] <= time.time() * 1000
    )
    control.validate_live_owner(path, receipt)
    return path, parent


def _running(manifest, audit):
    require(
        manifest["status"] == "running"
        and manifest["finished_at"] is None
        and manifest["collector_git_sha"] == audit["expectedSha"]
        and manifest["collector_git_dirty"] is False
        and manifest["config"].get("pipeline", False) is audit["pipeline"]
        and manifest["config"]["sources"] == audit["sources"]
        and manifest["config"]["transactions"] == ["sale", "lease"]
        and set(manifest["sources"]) == set(audit["sources"])
    )


def _pipeline_counts(path: Path, parent, audit):
    # The series parent stays "running" for every feed until the child exits.
    # The child publishes source_results only after retries or unit readback.
    (relative,) = {row["checkpoint_run"] for row in parent["sources"].values()}
    run = Path(relative)
    require(proof.RUN_ID.fullmatch(run.name) and relative == f"runs/{run.name}")
    (child_id,) = {
        row["attempts"][-1]["series_control_child_id"]
        for row in parent["sources"].values()
    }
    require(proof.HEX_ID.fullmatch(child_id))
    for row in parent["sources"].values():
        attempt = row["attempts"][-1]
        require(
            row["state"] == "running"
            and attempt["checkpoint_run"] == relative
            and attempt["rc"] is None
        )
    require(not (path / "runs").is_symlink())
    child = report._read(
        path / run,
        "manifest.json",
        proof.CRE_NOTIFICATION_PIPELINE_CHILD_MANIFEST_MAX_BYTES,
    )
    _running(child, audit)
    pipeline = child["pipeline"]
    results = pipeline["source_results"]
    require(
        child["schema_version"] == 2
        and child["run_id"] == run.name
        and child["config"]["current_inventory_admissions"]
        == parent["config"]["current_inventory_admissions"]
        and proof.timestamp(parent["started_at"])
        <= proof.timestamp(child["started_at"])
        <= time.time()
        and parent["database_target"]
        and child["preflight"]["database_target"] == parent["database_target"]
        and pipeline["status"] == "running"
        and pipeline.get("commit_outcome_unknown", False) is False
        and pipeline.get("cursor_recovery_outcome_unknown", False) is False
        and results.keys() <= child["sources"].keys()
    )
    units = {unit["unit_id"]: unit for unit in pipeline["units"]}
    require(len(units) == len(pipeline["units"]))
    full = partial = failed = 0
    for key, result in results.items():
        row = child["sources"][key]
        if result["state"] == "failed":
            require(
                row["pipeline_stage"] == "failed"
                and result.get("reason") != "global pipeline stop"
            )
            failed += 1
            continue
        # A prior window's verified result can survive into the next window.
        if row.get("partial_windows") and (
            row["state"] != "ingested"
            or result["unit_id"] == pipeline.get("active_unit")
        ):
            continue
        unit = units[result["unit_id"]]
        require(
            result["state"] == row["pipeline_stage"] == unit["state"] == "verified"
            and key in unit["sources"]
            and result["generation_id"] == run.name
            and result["artifact_sha256"] == row["artifact"]["sha256"]
            and result["validation_sha256"] == unit["validation_sha256"]
            and row["state"] == "ingested"
            and row["readback"]["ok"] is result["readback_ok"] is True
        )
        if report._partial(result):
            partial += 1
        else:
            full += 1
    return full, partial, failed


def snapshot(invocation_id: str) -> tuple[int, int, int, int] | None:
    """Return selected, verified, partial, failed feed counts or no live evidence."""
    try:
        audit = report.audit_for_invocation(invocation_id)
        sources = audit["sources"]
        require(
            audit["dispatch"] == "attempted"
            and type(audit["pipeline"]) is bool
            and re.fullmatch("[0-9a-f]{40}", audit["expectedSha"])
            and isinstance(sources, list)
            and sources
            and len(set(sources)) == len(sources)
            and all(proof.PIPELINE_SOURCE_KEY.fullmatch(key) for key in sources)
        )
        path, parent = _live_series(audit)
        _running(parent, audit)
        if audit["pipeline"]:
            return len(sources), *_pipeline_counts(path, parent, audit)
        states = [row["state"] for row in parent["sources"].values()]
        complete = states.count("complete")
        partial = states.count("qualified_partial_subset")
        if parent["config"].get("admit_baseline_hold_additively"):
            partial += complete
            complete = 0
        return len(sources), complete, partial, states.count("failed_source")
    except _UNAVAILABLE:
        return None
