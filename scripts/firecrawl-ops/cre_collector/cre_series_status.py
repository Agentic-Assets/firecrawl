#!/usr/bin/env python3
"""Render a read-only terminal view of a checkpoint-series manifest."""

from __future__ import annotations

import argparse
import json
import math
import os
import stat
import sys
import time
from collections import Counter
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from reporting.series_activity import (
    CHILD_MANIFEST_LIMIT,
    DETAIL_PROGRESS,
    FETCHING_STATES,
    LOG_TAIL_BYTES,
    MAX_ACTIVITY_BYTES,
    active_collection,
    open_series_directory,
    read_local_file,
)

COLLECTOR_DIR = Path(__file__).resolve().parent
DEFAULT_SERIES_ROOT = COLLECTOR_DIR / "out" / "checkpoint-series"
SCHEMA_VERSION = 1
CLEANUP_UNKNOWN = "owned process cleanup_unknown; manual settlement required"
HANDLED_STATES = {"complete", "failed_source", "qualified_partial_subset"}
SOURCE_STATES = {
    "pending",
    "running",
    "complete",
    "qualified_partial_subset",
    "failed_source",
    "failed_global",
    "interrupted",
    "resource_guard_interrupted",
}
SERIES_STATES = {
    "running",
    "cooling_down",
    "complete",
    "qualified_partial_subset",
    "complete_with_source_failures",
    "failed",
    "interrupted",
    "resource_guard_interrupted",
}
FAILURE_STATES = {
    "failed_source",
    "failed_global",
    "interrupted",
    "resource_guard_interrupted",
}
RESOURCE_REASONS = {
    "host_cpu_sustained": "Sustained host CPU pressure",
    "host_cpu_start_blocked": "Host CPU above the start limit",
}
RESOURCE_PHASES = {"preflight", "collect", "collection"}
CHILD_STATES = {
    "pending",
    "collecting",
    "collected",
    "validated",
    "gated",
    "dry_run_passed",
    "ingesting",
    "ingest_recovery_required",
    "settled_ingest_failed",
    "pyramid_historical_guard_refused",
    "transwestern_image_guard_refused", "jll_image_guard_refused",
    "ingested",
    "complete",
    "qualified_partial_subset",
    "failed",
    "collect_infrastructure_failed",
    "collect_failed",
    "artifact_rejected",
    "gate_failed",
    "gate_blocked",
    "baseline_seed_required",
    "dry_run_failed",
}


def _read_regular_file(path: Path, *, limit: int, tail: bool = False) -> bytes:
    """Bound reads and reject special files without blocking on a FIFO open."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("status artifact is not a regular file")
        if tail:
            os.lseek(descriptor, max(0, info.st_size - limit), os.SEEK_SET)
        elif info.st_size > limit:
            raise OSError("status artifact exceeds the read limit")
        return os.read(descriptor, limit)
    finally:
        os.close(descriptor)


def _contained_path(root: Path, value: object) -> Path | None:
    if not isinstance(value, str) or Path(value).is_absolute():
        return None
    try:
        target = (root / value).resolve()
        if target.is_symlink():
            # Non-strict resolution can return the original path for a cycle.
            return None
        return target if target.is_relative_to(root.resolve()) else None
    except (OSError, ValueError, RuntimeError):
        return None


def _checkpoint_run(value: object) -> Path | None:
    if not isinstance(value, str):
        return None
    run = Path(value)
    if (
        len(run.parts) == 2
        and run.parts[0] == "runs"
        and run.name != ".."
        and str(run) == value
    ):
        return run
    return None


def child_progress(
    manifest: Mapping[str, Any],
    path: Path,
    source: str,
    *,
    now: datetime | None = None,
    series_fd: int | None = None,
) -> dict[str, Any] | None:
    """Read bounded local evidence, never execute a child or query the database."""
    checkpoint = manifest["sources"][source]
    run = _checkpoint_run(checkpoint.get("checkpoint_run"))
    if run is None:
        return None
    root = path.parent if series_fd is None else series_fd
    try:
        child = json.loads(
            read_local_file(root, run / "manifest.json", limit=CHILD_MANIFEST_LIMIT)
        )
        if (
            not isinstance(child, Mapping)
            or child.get("schema_version") != 2
            or child.get("collector_git_sha") != manifest.get("collector_git_sha")
            or child.get("run_id") != run.name
            or not isinstance(child.get("sources"), Mapping)
            or set(child["sources"]) != {source}
        ):
            return None
        record = child["sources"][source]
        if not isinstance(record, Mapping) or record.get("state") not in CHILD_STATES:
            return None
        progress = {"state": record["state"], "detail_pass": None}
        if record["state"] in FETCHING_STATES:
            activity = active_collection(
                root,
                run,
                manifest,
                child,
                {source},
                now or datetime.now(timezone.utc),
            )
            if activity is not None:
                progress["active_collection"] = activity
            if source == "transwestern":
                # The first retained pass is from the last valid, complete log line.
                rows = activity["fetching_sources"] if activity else []
                for row in rows:
                    passes = row.get("detail_passes", {})
                    if passes:
                        transaction, counts = next(iter(passes.items()))
                        progress["detail_pass"] = {
                            "transaction": transaction,
                            **counts,
                            "attempt": row["attempt"],
                        }
                return progress
        attempts = record.get("attempts")
        if not isinstance(attempts, list) or not attempts:
            return progress
        for attempt in reversed(attempts[-8:]):
            relative = attempt.get("log") if isinstance(attempt, Mapping) else None
            if not isinstance(relative, str):
                continue
            log = Path(relative)
            if log.is_absolute() or ".." in log.parts:
                continue
            try:
                lines = (
                    read_local_file(
                        root,
                        run / log,
                        limit=MAX_ACTIVITY_BYTES,
                        tail=LOG_TAIL_BYTES,
                    )
                    .decode("utf-8", errors="replace")
                    .splitlines()
                )
            except (OSError, ValueError):
                continue
            for line in reversed(lines):
                match = DETAIL_PROGRESS.fullmatch(line)
                if match and match[1] == source:
                    completed, total = int(match[3]), int(match[4])
                    if 0 <= completed <= total and total > 0:
                        progress["detail_pass"] = {
                            "transaction": match[2],
                            "completed": completed,
                            "total": total,
                            "attempt": _finite_nonnegative(attempt.get("number")),
                        }
                        return progress
        return progress
    except (OSError, ValueError, TypeError, RecursionError):
        return None


def _board_row(phase, checkpoint, result, *, source=None):
    """Project only bounded counts and flags after the normal qualification check."""
    row = {"phase": phase}
    recovery = checkpoint.get("ingest_recovery")
    if phase == "failed" and isinstance(recovery, Mapping) and recovery.get("outcome") == "exact_rollback":
        row["rolled_back"] = True
    if phase != "verified":
        return row
    count, partial = verified_pipeline_counts(source, checkpoint, result)
    if partial:
        row["partial"] = True
        if source == "daum-commercial" and isinstance(result, Mapping):
            excluded = result.get("inventory_excluded_count")
            if type(excluded) is int and 0 < excluded <= 999_999_999:
                row["inventory_excluded_count"] = excluded
    if count is not None:
        row["count"] = count
    return row


def verified_pipeline_counts(source, checkpoint, result, *, unique=False):
    """Project saved rows and partial coverage only after pipeline_source_qualified."""
    windows = checkpoint.get("partial_windows")
    if source == "colliers" and windows:
        # Qualification checks each archived window, not the last-result pointer.
        counts = [item["result"].get("emitted_count") for item in windows
                  if item["state"] == "verified"]
        # Multiple writes alone do not prove distinct identities across windows.
        if not counts or (unique and len(counts) > 1) or any(
            type(n) is not int or n < 0 for n in counts
        ):
            return None, True
        total = sum(counts)
        return (total if total <= 999_999_999 else None), True
    readback = checkpoint.get("readback")
    if not isinstance(readback, Mapping):
        readback = {}
    if not isinstance(result, Mapping):
        result = {}
    partial = (
        result.get("partial") is True or result.get("whole_source_coverage") is False
        or readback.get("whole_source_coverage") is False
        or result.get("baseline_hold_retained") is True
    )
    expected = readback.get("expected_staged_unique")
    count = expected
    if result.get("partial") is True:
        # Older DAUM receipts bind the count only through the qualified readback.
        count = result.get("emitted_count", expected)
        if expected is not None and (type(expected) is not int or count != expected):
            return None, True
    if type(count) is not int or not 0 <= count <= 999_999_999:
        count = None
    return count, partial


def pipeline_progress(
    manifest: Mapping[str, Any],
    path: Path,
    *,
    now: datetime | None = None,
    series_fd: int | None = None,
) -> dict | None:
    """Read one bounded original owner manifest for observational stage counts."""
    now = now or datetime.now(timezone.utc)
    config = manifest.get("config") or {}
    if config.get("pipeline") is not True:
        return None
    root = path.parent if series_fd is None else series_fd
    try:
        references = {row.get("checkpoint_run") for row in manifest["sources"].values()}
        run = _checkpoint_run(next(iter(references))) if len(references) == 1 else None
        if run is None:
            return None
        child = json.loads(
            read_local_file(root, run / "manifest.json", limit=CHILD_MANIFEST_LIMIT)
        )
        if not isinstance(child, Mapping):
            return None
        child_config = child.get("config")
        preflight = child.get("preflight")
        if (
            child.get("collector_git_sha") != manifest.get("collector_git_sha")
            or child.get("run_id") != run.name
            or not isinstance(child_config, Mapping)
            or child_config.get("sources") != config.get("sources")
            or child_config.get("source_workers") != config.get("source_workers")
            or child_config.get("pipeline") is not True
            or not isinstance(preflight, Mapping)
            or not isinstance(child.get("sources"), Mapping)
            or set(child["sources"]) != set(config["sources"])
        ):
            return None
        from cre_checkpoint_series import (
            _exact_json_equal,
            _expected_child_config,
            pipeline_source_qualified,
        )

        if not _exact_json_equal(
            child_config,
            _expected_child_config(",".join(config["sources"]), config),
        ) or not _exact_json_equal(
            preflight.get("database_target"),
            manifest.get("database_target"),
        ):
            return None
        counts = dict.fromkeys(
            ("fetching", "pending", "validating", "committing", "verified", "failed"), 0
        )
        unit_cache = {}
        fetching = set()
        rows = {}
        pipeline = child.get("pipeline")
        results = pipeline.get("source_results") if isinstance(pipeline, Mapping) else None
        if not isinstance(results, Mapping):
            results = {}
        audit_status = None
        if isinstance(pipeline, Mapping) and "batch_audit" in pipeline:
            audit = pipeline["batch_audit"]
            audit_status = audit.get("status") if isinstance(audit, Mapping) else None
            if audit_status == "pending":
                if (
                    manifest.get("status") != "running"
                    or child.get("status") != "running"
                    or pipeline.get("status") == "reconciliation_required"
                ):
                    audit_status = "owed_after_stop"
            elif audit_status == "passed":
                from recovery.batch_audit import passed_audit

                try:
                    passed_audit(path.parent / run, child)
                except (OSError, ValueError, KeyError, TypeError, AttributeError):
                    audit_status = "unverifiable"
            elif audit_status != "failed":
                audit_status = "unverifiable"
        for key, checkpoint in child["sources"].items():
            if not isinstance(checkpoint, Mapping):
                return None
            state = checkpoint.get("pipeline_stage") or checkpoint.get("state")
            if state is not None and not isinstance(state, str):
                return None
            if audit_status in (None, "passed") and pipeline_source_qualified(
                child,
                key,
                run_dir=path.parent / run,
                parent_started_at=manifest["started_at"],
                parent_finished_at=manifest.get("finished_at")
                or datetime.now(timezone.utc).isoformat(),
                unit_cache=unit_cache,
                allow_running=True,
                parent_attempts=manifest["sources"][key].get("attempts"),
            ):
                phase = "verified"
            elif state in FETCHING_STATES:
                phase = "fetching"
                fetching.add(key)
            elif state in {"ingesting", "committing", "ingest_recovery_required"}:
                phase = "committing"
            elif state in {"validating", "validating_artifact"}:
                phase = "validating"
            elif state == "verified" and audit_status in (
                "pending", "owed_after_stop", "failed", "unverifiable"
            ):
                phase = "validating" if audit_status == "pending" else "failed"
            elif state in {
                "failed",
                "collect_failed",
                "settled_ingest_failed",
                "collect_infrastructure_failed",
                "artifact_rejected",
                "gate_failed",
                "gate_blocked",
                "dry_run_failed",
                "pyramid_historical_guard_refused",
                "transwestern_image_guard_refused", "jll_image_guard_refused",
            }:
                phase = "failed"
            else:
                phase = "pending"
            counts[phase] += 1
            rows[key] = _board_row(phase, checkpoint, results.get(key), source=key)
        progress = {"source_workers": config["source_workers"], "rows": rows, **counts}
        if audit_status is not None:
            progress["batch_audit"] = audit_status
        if type(child.get("schema_version")) is int and child["schema_version"] == 2:
            activity = active_collection(root, run, manifest, child, fetching, now)
            if activity is not None:
                progress["active_collection"] = activity
        return progress
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return None


def _finite_nonnegative(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        converted = float(value)
    except OverflowError:
        return None
    return converted if math.isfinite(converted) and converted >= 0 else None


def recovery_snapshot(manifest: Mapping[str, Any]) -> dict[str, Any] | None:
    """Project only defined, body-free recovery fields from the parent."""
    recovery = manifest.get("resource_recovery")
    if not isinstance(recovery, Mapping):
        return None
    active = recovery.get("active")
    if not isinstance(active, Mapping):
        return None
    source = active.get("source")
    sources = manifest.get("sources")
    if (
        not isinstance(source, str)
        or not isinstance(sources, Mapping)
        or source not in sources
    ):
        return None
    config = manifest.get("config")
    recovery_config = (
        config.get("resource_recovery") if isinstance(config, Mapping) else None
    )
    low_target = (
        recovery_config.get("low_cpu_percent")
        if isinstance(recovery_config, Mapping)
        else None
    )
    reason_code = active.get("reason_code")
    phase = active.get("phase")
    numeric = {
        name: _finite_nonnegative(active.get(name))
        for name in (
            "waited_seconds",
            "current_host_cpu_percent",
            "low_cpu_seconds",
            "required_low_cpu_seconds",
            "remaining_cooldown_seconds",
            "source_recoveries",
            "max_source_recoveries",
            "remaining_series_wait_seconds",
            "preserved_detail_count",
        )
    }
    # Unknown enum values or arbitrary messages never reach the terminal/JSON.
    return {
        **numeric,
        "source": source,
        "reason": RESOURCE_REASONS.get(reason_code)
        if isinstance(reason_code, str)
        else None,
        "phase": phase if isinstance(phase, str) and phase in RESOURCE_PHASES else None,
        "low_cpu_percent": _finite_nonnegative(low_target),
        "cumulative_wait_seconds": _finite_nonnegative(
            recovery.get("cumulative_wait_seconds")
        ),
    }


def _parse_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def resolve_series_path(value: str | None, root: Path = DEFAULT_SERIES_ROOT) -> Path:
    if value:
        supplied = Path(value).expanduser().absolute()
        manifest = (
            supplied if supplied.name == "manifest.json" else supplied / "manifest.json"
        )
        if (
            manifest.is_symlink()
            or manifest.parent.is_symlink()
            or not manifest.is_file()
        ):
            raise FileNotFoundError(f"series manifest not found: {manifest}")
        return manifest

    candidates = [
        path
        for path in root.glob("*/manifest.json")
        if not path.is_symlink() and not path.parent.is_symlink() and path.is_file()
    ]
    if not candidates:
        raise FileNotFoundError(f"no checkpoint series found under {root}")
    return max(candidates, key=lambda path: (path.stat().st_mtime_ns, path.parent.name))


def load_manifest(path: Path, *, series_fd: int | None = None) -> dict[str, Any]:
    root = path.parent if series_fd is None else series_fd
    value = json.loads(
        read_local_file(root, Path(path.name), limit=4 * 1024 * 1024).decode("utf-8")
    )
    if not isinstance(value, dict) or value.get("schema_version") != SCHEMA_VERSION:
        raise TypeError(f"unsupported checkpoint-series manifest: {path}")
    sources = value.get("sources")
    config = value.get("config")
    configured_sources = config.get("sources") if isinstance(config, Mapping) else None
    if (
        not isinstance(sources, dict)
        or not isinstance(configured_sources, list)
        or len(configured_sources) != len(sources)
        or set(configured_sources) != set(sources)
    ):
        raise TypeError(f"invalid checkpoint-series manifest: {path}")
    states = []
    for checkpoint in sources.values():
        if not isinstance(checkpoint, Mapping):
            raise TypeError(f"invalid source checkpoint in series manifest: {path}")
        state = checkpoint.get("state")
        if state not in SOURCE_STATES:
            raise TypeError(f"invalid source state in series manifest: {path}")
        states.append(state)
    series_state = value.get("status")
    if series_state not in SERIES_STATES:
        raise TypeError(f"invalid series state in manifest: {path}")
    unsettled_pipeline = False
    # Controlled cleanup can fail before the shared child results reach the parent.
    if (
        series_state == "failed"
        and config.get("pipeline") is True
        and value.get("error") == CLEANUP_UNKNOWN
        and _parse_timestamp(value.get("finished_at")) is not None
        and isinstance(value.get("latest_invocation_control"), Mapping)
        and states
        and set(states) in ({"running"}, {"interrupted"})
    ):
        owner = next(iter(sources.values())).get("checkpoint_run")
        unsettled_pipeline = _checkpoint_run(owner) is not None and all(
            checkpoint.get("checkpoint_run") == owner
            and checkpoint.get("checkpoint_status") is None
            for checkpoint in sources.values()
        )
    inconsistent = (
        (series_state == "qualified_partial_subset" and ("qualified_partial_subset" not in states or any(state not in HANDLED_STATES for state in states))) or
        (series_state == "complete" and any(state != "complete" for state in states))
        or (
            series_state == "complete_with_source_failures"
            and (
                "failed_source" not in states
                or any(state not in HANDLED_STATES for state in states)
            )
        )
        or (
            series_state == "failed" and "failed_global" not in states
            and not unsettled_pipeline
            and not (
                config.get("pipeline") is True
                and bool(states)
                and all(state in HANDLED_STATES | {"pending"} for state in states)
            )
        )
        or (series_state == "interrupted" and "interrupted" not in states)
        or (
            series_state == "resource_guard_interrupted"
            and "resource_guard_interrupted" not in states
        )
    )
    if inconsistent:
        raise TypeError(f"inconsistent checkpoint-series manifest: {path}")
    if series_state == "cooling_down":
        recovery = recovery_snapshot(value)
        if (
            recovery is None
            or value["resource_recovery"].get("state") != "cooling_down"
            or sources[recovery["source"]].get("state") != "resource_guard_interrupted"
        ):
            raise TypeError(f"inconsistent cooling-down manifest: {path}")
    return value


def build_snapshot(
    manifest: Mapping[str, Any],
    manifest_path: Path,
    *,
    now: datetime | None = None,
    series_fd: int | None = None,
) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    sources = manifest["sources"]
    counts = Counter(
        str(value.get("state", "unknown"))
        for value in sources.values()
        if isinstance(value, Mapping)
    )
    total = len(sources)
    complete = counts["complete"]
    qualified_partial_subsets = counts["qualified_partial_subset"]
    handled = sum(counts[state] for state in HANDLED_STATES)
    running = [
        name
        for name, value in sources.items()
        if isinstance(value, Mapping) and value.get("state") == "running"
    ]
    failed = sum(counts[state] for state in FAILURE_STATES)
    recovery = recovery_snapshot(manifest)
    cooling = (
        manifest.get("status") == "cooling_down"
        and recovery is not None
        and manifest["resource_recovery"].get("state") == "cooling_down"
        and isinstance(sources[recovery["source"]], Mapping)
        and sources[recovery["source"]].get("state") == "resource_guard_interrupted"
    )
    if cooling:
        failed = max(0, failed - 1)
    started = _parse_timestamp(manifest.get("started_at"))
    updated = _parse_timestamp(manifest.get("updated_at"))
    finished = _parse_timestamp(manifest.get("finished_at"))
    stopped = [
        name
        for name, value in sources.items()
        if isinstance(value, Mapping)
        and value.get("state")
        in {"failed_global", "interrupted", "resource_guard_interrupted"}
    ]
    current_source = (
        running[0]
        if running
        else recovery["source"]
        if cooling
        else stopped[-1]
        if stopped
        else None
    )
    current_attempt = None
    attempt_log = None

    if current_source:
        source_state = sources[current_source]
        attempts = source_state.get("attempts")
        if isinstance(attempts, list) and attempts:
            latest_attempt = attempts[-1]
            if isinstance(latest_attempt, Mapping):
                current_attempt = latest_attempt.get("number")
                relative_log = latest_attempt.get("log")
                if isinstance(relative_log, str):
                    log_path = _contained_path(manifest_path.parent, relative_log)
                    if log_path is not None and log_path.is_relative_to(
                        (manifest_path.parent / "logs").resolve()
                    ):
                        attempt_log = str(log_path)

    end = finished or now
    return {
        "series_id": manifest.get("series_id") or manifest_path.parent.name,
        "series_path": str(manifest_path.parent.resolve()),
        "status": str(manifest.get("status", "unknown")),
        "collector_sha": manifest.get("collector_git_sha"),
        "pipeline_progress": pipeline_progress(
            manifest, manifest_path, now=now, series_fd=series_fd
        ),
        "total": total,
        "complete": complete,
        "qualified_partial_subsets": qualified_partial_subsets,
        "partial_subset_counts": [
            {"source": name, **value["subset_counts"]}
            for name, value in sources.items()
            if isinstance(value, Mapping) and value.get("state") == "qualified_partial_subset"
            and isinstance(value.get("subset_counts"), Mapping)
            and set(value["subset_counts"]) == {"inventory", "emitted", "held"}
            and all(type(value["subset_counts"][key]) is int and value["subset_counts"][key] >= 0
                    for key in ("inventory", "emitted", "held"))
            and value["subset_counts"]["inventory"] == value["subset_counts"]["emitted"] + value["subset_counts"]["held"]
        ],
        "handled": handled,
        "failed": failed,
        "running": counts["running"],
        "pending": counts["pending"],
        "cooling_down": int(cooling),
        "recovery": recovery,
        "percent_complete": (complete / total * 100) if total else 0.0,
        "percent_handled": (handled / total * 100) if total else 0.0,
        "elapsed_seconds": (end - started).total_seconds() if started else None,
        "updated_age_seconds": (now - updated).total_seconds() if updated else None,
        "current_source": current_source,
        "child_progress": child_progress(
            manifest, manifest_path, current_source, now=now, series_fd=series_fd
        )
        if current_source and not (total > 1 and (manifest.get("config") or {}).get("pipeline"))
        else None,
        "current_attempt": current_attempt,
        "attempt_log": attempt_log,
        # Exception text can contain request URLs or other provider context.
        # The viewer reports its presence without echoing raw artifact text.
        "error_recorded": bool(manifest.get("error")),
        "cleanup_unknown": manifest.get("error") == CLEANUP_UNKNOWN,
    }


def _bar(value: int, total: int, width: int = 30) -> str:
    filled = round(width * value / total) if total else 0
    return "[" + "#" * filled + "-" * (width - filled) + "]"


def _safe_text(value: object) -> str:
    return "".join(
        character if character.isprintable() else "?" for character in str(value)
    )


def _activity_lines(activity: Mapping[str, Any] | None) -> list[str]:
    if not activity:
        return []
    lines = []
    for row in activity["fetching_sources"]:
        details = []
        passes = row.get("detail_passes", {})
        for transaction in ("sale", "lease"):
            progress = passes.get(transaction)
            if progress is not None:
                details.append(
                    f"{transaction} detail {progress['completed']:,}/{progress['total']:,}"
                )
        if "observation_records" in row:
            details.append(f"{row['observation_records']:,} partial observation records")
        evidence = "    " + " / ".join(details) if details else ""
        lines.append(
            f"Fetching               {row['source']} (attempt {row['attempt']}){evidence}"
        )
    if any(row.get("detail_passes") for row in activity["fetching_sources"]):
        lines.append("                       Detail counters can include cached or failed items")
    resources = activity["host_resources"]
    samples = []
    if cpu := resources.get("cpu_percent"):
        samples.append(f"CPU {cpu['value']:.1f}%")
    if memory := resources.get("memory_available_bytes"):
        samples.append(f"available memory {memory['value'] / 1024**3:.2f} GiB")
    if samples:
        lines.append("Recent host samples    " + " / ".join(samples))
    return lines


def render(snapshot: Mapping[str, Any], *, color: bool) -> str:
    def paint(code: str, value: object) -> str:
        text = _safe_text(value)
        return f"\033[{code}m{text}\033[0m" if color else text

    status = _safe_text(snapshot["status"])
    status_color = "32" if status in {"complete", "supported_scope_complete"} else "36"
    if snapshot["failed"] or status == "failed":
        status_color = "31"
    elif status == "cooling_down":
        status_color = "33"
    pipeline = snapshot.get("pipeline_progress")
    lines = [
        f"CRE checkpoint series  {paint('1', snapshot['series_id'])}",
        f"{'Parent recorded status' if pipeline else 'Recorded status       '} {paint(status_color, status)}",
        "",
    ]
    if pipeline:
        verified = int(pipeline["verified"])
        total = int(snapshot["total"])
        percent = verified / total * 100 if total else 0.0
        lines.append(
            f"{_bar(verified, total)} {verified}/{total} "
            f"qualified by audit/readback ({percent:.1f}%)"
        )
    lines.extend([
        (
            f"Parent complete        {snapshot['complete']}/{snapshot['total']} "
            f"({snapshot['percent_complete']:.1f}%)"
            if pipeline else
            f"{_bar(int(snapshot['complete']), int(snapshot['total']))} "
            f"{snapshot['complete']}/{snapshot['total']} complete "
            f"({snapshot['percent_complete']:.1f}%)"
        ),
        (
            f"{'Parent handled        ' if pipeline else 'Handled               '} "
            f"{snapshot['handled']}/{snapshot['total']} "
            f"({snapshot['percent_handled']:.1f}%)"
        ),
        (
            f"{'Parent pending/running' if pipeline else 'Pending / running     '} "
            f"{snapshot['pending']} / {snapshot['running']}"
            f"    Failed/interrupted {snapshot['failed']}"
        ),
    ])
    for item in snapshot.get("partial_subset_counts", []):
        lines.append(f"Partial source         {_safe_text(item['source'])}: {item['emitted']} refreshed, {item['held']} held (inventory {item['inventory']})")
    if pipeline:
        lines.append(f"Collection workers     {pipeline['source_workers']}")
        lines.append("Pipeline stages        " + " / ".join(
            f"{key} {pipeline[key]}" for key in
            ("fetching", "pending", "validating", "committing", "verified", "failed")))
        audit = pipeline.get("batch_audit")
        if audit is not None:
            lines.append(f"Batch full audit       {_safe_text(audit).replace('_', ' ')}")
        lines.extend(_activity_lines(pipeline.get("active_collection")))
    if snapshot["elapsed_seconds"] is not None:
        lines.append(
            f"{'Parent elapsed        ' if pipeline else 'Elapsed               '} "
            f"{_duration(snapshot['elapsed_seconds'])}"
        )
    if snapshot["updated_age_seconds"] is not None:
        lines.append(
            f"{'Parent manifest updated' if pipeline else 'Manifest updated      '} "
            f"{_duration(snapshot['updated_age_seconds'])} ago"
        )
    lines.append(f"Collector SHA          {paint('0', snapshot['collector_sha'])}")

    recovery = snapshot.get("recovery")
    if snapshot.get("cooling_down") and isinstance(recovery, Mapping):
        lines.extend(["", "Recovery               Waiting for host CPU to cool"])
        if recovery.get("reason"):
            lines.append(f"Reason                 {paint('33', recovery['reason'])}")
        if recovery.get("phase"):
            lines.append(f"Interrupted phase      {paint('0', recovery['phase'])}")
        cpu, target = (
            recovery.get("current_host_cpu_percent"),
            recovery.get("low_cpu_percent"),
        )
        if cpu is not None and target is not None:
            lines.append(
                f"Host CPU               {cpu:.1f}%  (resume below {target:.1f}%)"
            )
        low, required = (
            recovery.get("low_cpu_seconds"),
            recovery.get("required_low_cpu_seconds"),
        )
        if low is not None and required is not None:
            lines.append(
                f"Stable cool window     {_duration(low)} / {_duration(required)}"
            )
        waited, remaining = (
            recovery.get("waited_seconds"),
            recovery.get("remaining_cooldown_seconds"),
        )
        if waited is not None and remaining is not None:
            lines.append(
                f"Cooldown               {_duration(waited)} elapsed; {_duration(remaining)} left"
            )
        series_remaining = recovery.get("remaining_series_wait_seconds")
        if series_remaining is not None:
            lines.append(
                f"Series recovery budget {_duration(series_remaining)} remaining"
            )
        count, limit = (
            recovery.get("source_recoveries"),
            recovery.get("max_source_recoveries"),
        )
        if count is not None and limit is not None:
            lines.append(f"Source recoveries      {int(count)} / {int(limit)}")
        preserved = recovery.get("preserved_detail_count")
        if preserved is not None:
            lines.append(
                f"Preserved details      {int(preserved):,}  (original observation times)"
            )

    if snapshot["current_source"] and not pipeline:
        lines.extend(
            [
                "",
                f"Recorded source        {paint('33', snapshot['current_source'])}",
                f"Outer attempt          {paint('0', snapshot['current_attempt'])}",
            ]
        )
        progress = snapshot.get("child_progress")
        if isinstance(progress, Mapping):
            lines.append(f"Checkpoint phase       {paint('0', progress['state'])}")
            activity = progress.get("active_collection")
            lines.extend(_activity_lines(activity))
            detail = progress.get("detail_pass")
            if isinstance(detail, Mapping) and (
                activity is None or snapshot["current_source"] != "transwestern"
            ):
                lines.append(
                    f"Reported detail pass   {paint('0', detail['transaction'])}: "
                    f"{detail['completed']:,}/{detail['total']:,} in this pass"
                )
                if detail.get("attempt") is not None:
                    lines.append(
                        f"Detail attempt         {int(detail['attempt'])}  (last recorded counter)"
                    )
                lines.append(
                    "                       May include cache/errors or item positions; "
                    "not listing completion"
                )
        if snapshot["attempt_log"]:
            lines.append(
                f"Attempt log            {paint('0', snapshot['attempt_log'])}"
            )

    if snapshot["error_recorded"] and not snapshot.get("cooling_down"):
        lines.extend(
            [
                "",
                "Latest error           " + paint(
                    "31", "Cleanup unconfirmed at exit. Check settlement before retry."
                    if snapshot.get("cleanup_unknown") else "recorded in manifest"
                ),
            ]
        )
    lines.extend(["", f"Artifacts              {paint('0', snapshot['series_path'])}"])
    return "\n".join(lines)


def parser() -> argparse.ArgumentParser:
    value = argparse.ArgumentParser(
        description="Show progress from durable CRE checkpoint-series artifacts."
    )
    value.add_argument(
        "series",
        nargs="?",
        help="series directory or manifest.json (default: newest series)",
    )
    value.add_argument(
        "--watch",
        nargs="?",
        const=5.0,
        type=float,
        metavar="SECONDS",
        help="refresh every 0.5-3600 seconds (default: 5; incompatible with --json)",
    )
    value.add_argument("--board", action="store_true", help="color brokerage board, following new series by default")
    value.add_argument("--board-root", type=Path, help="follow series under this directory with --board")
    value.add_argument("--json", action="store_true", help="print one JSON snapshot")
    value.add_argument("--no-color", action="store_true", help="disable ANSI color")
    return value


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if args.watch is not None and (
        not math.isfinite(args.watch) or not 0.5 <= args.watch <= 3600
    ):
        raise SystemExit(
            "--watch interval must be finite and between 0.5 and 3600 seconds"
        )
    if args.json and args.watch is not None:
        raise SystemExit("--json cannot be combined with --watch")
    if args.board_root and (not args.board or args.series):
        raise SystemExit("--board-root requires --board without a pinned series")
    if args.board:
        if args.json or args.no_color:
            raise SystemExit("--board uses terminal output. Use NO_COLOR to disable color.")
        from reporting.series_board import show

        return show(args.series, args.watch or 5, args.board_root or DEFAULT_SERIES_ROOT)
    try:
        manifest_path = resolve_series_path(args.series)
    except FileNotFoundError as exc:
        print(exc, file=sys.stderr)
        return 2

    ansi = (
        sys.stdout.isatty()
        and os.environ.get("TERM", "") != "dumb"
        and not args.no_color
        and "NO_COLOR" not in os.environ
    )
    try:
        with open_series_directory(manifest_path.parent) as series_fd:
            while True:
                manifest = load_manifest(manifest_path, series_fd=series_fd)
                snapshot = build_snapshot(manifest, manifest_path, series_fd=series_fd)
                if args.json:
                    print(json.dumps(snapshot, sort_keys=True))
                    return 0
                if args.watch is not None and ansi:
                    print("\033[2J\033[H", end="")
                print(render(snapshot, color=ansi), flush=True)
                if args.watch is None:
                    return 0
                time.sleep(args.watch)
    except KeyboardInterrupt:
        return 0
    except (OSError, TypeError, ValueError, RecursionError) as exc:
        print(f"cannot render series status: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
