"""Observe feed stages for one live Linux invocation. Never infer listing counts."""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import NamedTuple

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


class Progress(NamedTuple):
    total: int
    complete: int
    partial: int
    failed: int
    latest: tuple[str, bool] | None = None
    active: tuple[tuple[str, str], ...] = ()
    awaiting_audit: int = 0


def _progress(manifest, verified, failed, members=(), *, awaiting_audit=0):
    """Use only this manifest. Never infer completion order from JSON key order."""
    pipeline = manifest.get("pipeline") or {}
    started = proof.timestamp(manifest["started_at"])
    now = time.time()
    times = {}
    active = []
    for key in manifest["config"]["sources"]:
        row = manifest["sources"][key]
        attempts = row.get("attempts") or []
        last = attempts[-1] if attempts else {}
        stage = row.get("pipeline_stage") or row["state"]
        if key in verified:
            try:
                stamp = (
                    pipeline["source_timings"][key]["verified_at"]
                    if pipeline
                    else last["finished_at"]
                )
                when = proof.timestamp(stamp)
                if started <= when <= now:
                    times[key] = when
            except _UNAVAILABLE:
                pass
        elif stage in ("collecting", "fetching", "running"):
            try:
                if (
                    last["finished_at"] is None
                    and last["rc"] is None
                    and started <= proof.timestamp(last["started_at"]) <= now
                ):
                    active.append((key, "Collecting" if pipeline else "Running"))
            except _UNAVAILABLE:
                pass
        elif key in members and stage in ("validating", "committing"):
            active.append((key, "Saving" if stage == "committing" else "Checking"))

    latest = None
    if times and len(times) == len(verified):
        key = max(times, key=times.get)
        if list(times.values()).count(times[key]) == 1:
            latest = (key, verified[key])
    partial = sum(verified.values())
    return Progress(
        len(manifest["sources"]),
        len(verified) - partial,
        partial,
        failed,
        latest,
        tuple(active),
        awaiting_audit,
    )


def _pipeline_progress(path: Path, parent, audit):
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
    current = units.get(pipeline.get("active_unit"), {})
    members = current.get(
        "candidate_sources" if current.get("state") == "preparing" else "sources", []
    )
    require(isinstance(members, list))
    verified = {}
    failed = 0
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
            or key in members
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
        verified[key] = bool(report._partial(result))
    if "batch_audit" in pipeline:
        if pipeline["batch_audit"]["status"] == "pending":
            return _progress(child, {}, failed, members, awaiting_audit=len(verified))

        from recovery.batch_audit import passed_audit

        passed_audit(path / run, child)
    return _progress(child, verified, failed, members)


def snapshot(invocation_id: str) -> Progress | None:
    """Return settled feed counts and current activity or no live evidence."""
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
            return _pipeline_progress(path, parent, audit)
        baseline = parent["config"].get("admit_baseline_hold_additively")
        verified = {
            key: bool(baseline or row["state"] == "qualified_partial_subset")
            for key, row in parent["sources"].items()
            if row["state"] in ("complete", "qualified_partial_subset")
        }
        failed = sum(
            row["state"] == "failed_source" for row in parent["sources"].values()
        )
        return _progress(parent, verified, failed)
    except _UNAVAILABLE:
        return None
