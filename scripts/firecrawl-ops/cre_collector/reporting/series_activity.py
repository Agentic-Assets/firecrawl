"""Bounded, read-only activity evidence for the checkpoint-series viewer."""

from __future__ import annotations

import json
import math
import os
import re
import stat
import sys
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from cre_partial_page_custody import expected_path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from limits_and_budgets import (
    CRE_NOTIFICATION_PIPELINE_CHILD_MANIFEST_MAX_BYTES,
    CRE_SERIES_ACTIVITY_FILE_MAX_BYTES,
    CRE_SERIES_ACTIVITY_LOG_TAIL_BYTES,
    CRE_SERIES_HOST_SAMPLE_MAX_AGE_SECONDS,
)

CHILD_MANIFEST_LIMIT = CRE_NOTIFICATION_PIPELINE_CHILD_MANIFEST_MAX_BYTES
MAX_ACTIVITY_BYTES = CRE_SERIES_ACTIVITY_FILE_MAX_BYTES
LOG_TAIL_BYTES = CRE_SERIES_ACTIVITY_LOG_TAIL_BYTES
HOST_SAMPLE_AGE = timedelta(seconds=CRE_SERIES_HOST_SAMPLE_MAX_AGE_SECONDS)
SOURCE_KEY = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
DETAIL_PROGRESS = re.compile(
    r"^\s*([a-z0-9]+(?:-[a-z0-9]+)*)/(sale|lease): detail enriched "
    r"([0-9]{1,9})/([0-9]{1,9})\s*$"
)
FETCHING_STATES = {"collecting", "fetching"}


DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@contextmanager
def open_series_directory(root: Path | int) -> Iterator[int]:
    """Pin the series directory without following any component from the filesystem root."""
    if isinstance(root, int):
        yield root
        return
    absolute = root.absolute()
    with ExitStack() as opened:
        directory = os.open(absolute.anchor, DIRECTORY_FLAGS)
        opened.callback(os.close, directory)
        for part in absolute.parts[1:]:
            directory = os.open(part, DIRECTORY_FLAGS, dir_fd=directory)
            opened.callback(os.close, directory)
        yield directory


def read_local_file(
    root: Path | int,
    relative: Path,
    *,
    limit: int,
    since: datetime | None = None,
    tail: int | None = None,
) -> bytes:
    """Open a regular file beneath root, refusing links in every relative component."""
    if relative.is_absolute() or not relative.parts or ".." in relative.parts:
        raise ValueError("invalid activity path")
    with open_series_directory(root) as directory, ExitStack() as opened:
        for part in relative.parts[:-1]:
            directory = os.open(part, DIRECTORY_FLAGS, dir_fd=directory)
            opened.callback(os.close, directory)
        fd = os.open(
            relative.name,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=directory,
        )
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
                raise ValueError("invalid activity file size or type")
            if since is not None and info.st_mtime < since.timestamp():
                raise ValueError("activity file predates this attempt")
            offset = max(0, info.st_size - tail) if tail is not None else 0
            handle.seek(offset)
            data = handle.read(info.st_size - offset)
            # Drop the first line when it may start in the middle of a record.
            return data.partition(b"\n")[2] if offset else data


def timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def _active_attempt(record: Mapping[str, Any]) -> Mapping[str, Any]:
    attempts = record.get("attempts")
    latest = attempts[-1] if isinstance(attempts, list) and attempts else None
    if (
        not isinstance(latest, Mapping)
        or type(latest.get("number")) is not int
        or not 0 < latest["number"] < 1_000_000
        or latest.get("finished_at") is not None
        or latest.get("rc") is not None
    ):
        return {}
    return latest


def _transwestern_passes(
    root: Path | int, run: Path, attempt: Mapping[str, Any], started_at: datetime
) -> dict[str, dict[str, int]]:
    log = Path("logs", f"transwestern-collect-attempt-{attempt['number']}.log")
    if attempt.get("log") != str(log):
        return {}
    try:
        data = read_local_file(
            root,
            run / log,
            limit=MAX_ACTIVITY_BYTES,
            since=started_at,
            tail=LOG_TAIL_BYTES,
        )
        lines = data.decode("utf-8").rpartition("\n")[0].split("\n")
    except (OSError, ValueError):
        return {}
    passes = {}
    for line in reversed(lines):
        match = DETAIL_PROGRESS.fullmatch(line)
        if match and match[1] == "transwestern" and match[2] not in passes:
            completed, total = int(match[3]), int(match[4])
            if 0 <= completed <= total and total > 0:
                passes[match[2]] = {"completed": completed, "total": total}
    return passes


def _reject_json_constant(value: str) -> None:
    raise ValueError("invalid JSON number")


def _matthews_progress(
    root: Path | int,
    run: Path,
    attempt: Mapping[str, Any],
    started_at: datetime,
    now: datetime,
) -> dict[str, Any] | None:
    sidecar = expected_path(Path(), attempt["number"], "matthews")
    pointer = attempt.get("matthews_partial")
    if (
        not isinstance(pointer, Mapping)
        or pointer.get("path") != str(sidecar)
        or pointer.get("state") != "pending"
    ):
        return None
    # Never give a missing, stale or foreign generation a zero. Old collectors
    # without a counter can still show progress from a bounded capture.
    try:
        counter = json.loads(read_local_file(
            root, run / (str(sidecar) + ".progress"), limit=LOG_TAIL_BYTES, since=started_at,
        ), parse_constant=_reject_json_constant)
        observed = timestamp(counter["observedAt"])
        count = counter["observationRecords"]
        if (counter["schema"] == "partial-progress/v1"
                and counter["sourceKey"] == "matthews"
                and counter["generation"] == run.name
                and type(counter["attempt"]) is int
                and counter["attempt"] == attempt["number"]
                and observed is not None and started_at <= observed <= now
                and now - observed <= HOST_SAMPLE_AGE
                and type(count) is int and 0 <= count <= 2**53 - 1):
            progress = {"observation_records": count}
            if (detail := counter.get("detail")) is not None:
                transaction, done, total = detail["transaction"], detail["completed"], detail["total"]
                if (transaction not in ("sale", "lease") or type(done) is not int
                        or type(total) is not int or not 0 < done <= total <= 2**53 - 1):
                    return None
                progress["detail_passes"] = {transaction: {"completed": done, "total": total}}
            return progress
        return None
    except FileNotFoundError:
        pass
    except (OSError, ValueError, RecursionError, KeyError, TypeError):
        return None
    try:
        data = read_local_file(
            root, run / sidecar, limit=MAX_ACTIVITY_BYTES, since=started_at
        )
        # A concurrent append can leave the last record incomplete at read time.
        header, *lines = data.rpartition(b"\n")[0].split(b"\n")
        binding = json.loads(header, parse_constant=_reject_json_constant)
        if (
            binding
            != {
                "schema": "matthews-partial-pages/v1",
                "sourceKey": "matthews",
                "generation": run.name,
                "attempt": attempt["number"],
            }
            or type(binding["attempt"]) is not int
        ):
            return None
        count = 0
        for line in lines:
            row = json.loads(line, parse_constant=_reject_json_constant)
            if not isinstance(row, Mapping):
                return None
            observed_at = timestamp(row.get("observedAt"))
            documents = row.get("documents")
            if (
                row.get("kind") != "matthews_detail_outcome"
                or row.get("transaction") not in ("sale", "lease")
                or type(row.get("pass")) is not int
                or row["pass"] != 1
                or type(row.get("page")) is not int
                or row["page"] != 0
                or observed_at is None
                or observed_at < started_at
                or not isinstance(documents, list)
                or len(documents) != 1
                or not isinstance(documents[0], Mapping)
            ):
                return None
            # A new, complete row can arrive after the snapshot timestamp.
            count += int(observed_at <= now)
        return {"observation_records": count}
    except (OSError, ValueError, RecursionError):
        return None


def _recent_records(
    root: Path | int, path: Path, since: datetime, now: datetime
) -> Iterator[tuple[datetime, Mapping[str, Any]]]:
    try:
        data = read_local_file(
            root, path, limit=MAX_ACTIVITY_BYTES, since=since, tail=LOG_TAIL_BYTES
        )
    except (OSError, ValueError):
        return
    for line in data.rpartition(b"\n")[0].split(b"\n"):
        try:
            record = json.loads(line, parse_constant=_reject_json_constant)
        except (ValueError, RecursionError):
            continue
        if isinstance(record, Mapping):
            observed_at = timestamp(record.get("observed_at"))
            if observed_at is not None and since <= observed_at <= now:
                yield observed_at, record


def _metric(value: object, limit: int) -> bool:
    return type(value) in (int, float) and 0 <= value <= limit and math.isfinite(value)


def _host_measurements(
    journal: str, record: Mapping[str, Any], run_id: str
) -> Mapping[str, Any]:
    if journal == "logs/host-cpu-guard.jsonl":
        return {"cpu_percent": record.get("host_cpu_percent")}
    if type(record.get("schema_version")) is not int or record["schema_version"] != 1:
        return {}
    if journal == "resource-usage.jsonl":
        if record.get("kind") != "cre_resource_usage" or record.get("run_id") != run_id:
            return {}
        host = record.get("host")
        return host if isinstance(host, Mapping) else {}
    if record.get("kind") == "cre_host_memory_guard":
        memory = record.get("linux_memory_sample")
        host = memory.get("host") if isinstance(memory, Mapping) else None
        if isinstance(host, Mapping):
            return {"memory_available_bytes": host.get("memory_available_bytes")}
    return {}


def _host_resources(
    root: Path | int, run: Path, since: datetime, now: datetime
) -> dict[str, Any]:
    samples: dict[str, tuple[datetime, int | float]] = {}
    since = max(since, now - HOST_SAMPLE_AGE)
    metrics = {"cpu_percent": 100, "memory_available_bytes": 2**63 - 1}
    for journal in (
        "resource-usage.jsonl",
        "logs/host-cpu-guard.jsonl",
        "logs/host-memory-guard.jsonl",
    ):
        for observed_at, record in _recent_records(root, run / journal, since, now):
            measurements = _host_measurements(journal, record, run.name)
            for field, limit in metrics.items():
                value = measurements.get(field)
                if _metric(value, limit) and (
                    field not in samples or observed_at > samples[field][0]
                ):
                    samples[field] = (observed_at, value)
    return {
        field: {"value": value, "observed_at": observed_at.isoformat()}
        for field, (observed_at, value) in samples.items()
    }


def active_collection(
    root: Path | int,
    run: Path,
    parent: Mapping[str, Any],
    child: Mapping[str, Any],
    fetching: set[str],
    now: datetime,
) -> dict[str, Any] | None:
    """Return fetching rows for the current run and optional latest-attempt evidence."""
    parent_started = timestamp(parent.get("started_at"))
    run_started = timestamp(child.get("started_at"))
    if (
        parent.get("status") != "running"
        or parent.get("finished_at") is not None
        or child.get("status") != "running"
        or child.get("finished_at") is not None
        or parent_started is None
        or run_started is None
        or not parent_started <= run_started <= now
    ):
        return None
    rows = []
    owner_attempts = []
    expected_run = None if parent["config"].get("pipeline") is True else str(run)
    for source in child["sources"]:
        outer = parent["sources"][source]
        if outer.get("state") != "running" or SOURCE_KEY.fullmatch(source) is None:
            continue
        attempt = _active_attempt(outer)
        owner_started = timestamp(attempt.get("started_at"))
        if (
            outer.get("checkpoint_run") != str(run)
            or attempt.get("checkpoint_run", expected_run) != str(run)
            or owner_started is None
            or not parent_started <= owner_started <= now
        ):
            continue
        owner_attempts.append(owner_started)
        if source not in fetching:
            continue
        latest = _active_attempt(child["sources"][source])
        attempt_started = timestamp(latest.get("started_at"))
        if (
            attempt_started is None
            or not max(run_started, owner_started) <= attempt_started <= now
        ):
            continue
        row: dict[str, Any] = {"source": source, "attempt": latest["number"]}
        if source == "transwestern":
            passes = _transwestern_passes(root, run, latest, attempt_started)
            if passes:
                row["detail_passes"] = passes
        elif source == "matthews":
            row.update(_matthews_progress(root, run, latest, attempt_started, now) or {})
        rows.append(row)
    if not owner_attempts:
        return None
    resources = _host_resources(root, run, max(run_started, *owner_attempts), now)
    return (
        {"fetching_sources": rows, "host_resources": resources}
        if rows or resources
        else None
    )
