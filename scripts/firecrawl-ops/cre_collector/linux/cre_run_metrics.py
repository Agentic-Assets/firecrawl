"""Optional numeric diagnostics for one already verified Linux checkpoint."""

from __future__ import annotations

import json
import os
from contextlib import ExitStack
from pathlib import Path

import cre_notification_summary as proof
import cre_run_insights as insights
import cre_stop_guarded_tier as safe


def _samples(raw: bytes, child: dict) -> list[str]:
    start = proof.timestamp(child["started_at"])
    end = proof.timestamp(child["finished_at"])
    cpus, rss = [], []
    for index, line in enumerate(raw.splitlines(), 1):
        proof.require(
            index <= insights.MAX_SAMPLES and len(line) <= insights.MAX_RECORD_BYTES
        )
        record = json.loads(line)
        proof.require(
            record["kind"] == "cre_resource_usage"
            and type(record["schema_version"]) is int
            and record["schema_version"] == 1
            and record["run_id"] == child["run_id"]
            and proof.HEX_ID.fullmatch(record["session_id"])
            and start <= proof.timestamp(record["observed_at"]) <= end
        )
        cpu = insights.number(record["host"].get("cpu_percent"))
        if cpu is not None and cpu <= 100:
            cpus.append(cpu)
        memory = insights.number(record["processes"].get("rss_bytes"))
        if memory is not None:
            rss.append(memory)
    lines = []
    if cpus:
        lines.append(f"Average sampled host CPU  ·  {sum(cpus) / len(cpus):.1f}%")
    if rss:
        lines.append(
            f"Peak sampled collector memory (RSS)  ·  {max(rss) / 2**20:,.1f} MiB"
        )
    return lines


def metric_lines(series_path: Path, result: dict) -> list[str]:
    """Omit missing or untrusted telemetry without affecting verified feed results."""
    try:
        series, run = result["series_id"], result["run_id"]
        proof.require(
            result["verified"] is True
            and proof.SERIES_ID.fullmatch(series)
            and proof.RUN_ID.fullmatch(run)
            and series_path == proof.COLLECTOR / "out/checkpoint-series" / series
        )
        with ExitStack() as stack:
            fd = proof._collector_root(stack, linux_owner=True)
            for part in ("out", "checkpoint-series", series, "runs", run):
                fd = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd
                )
                stack.callback(os.close, fd)
                safe._safe_stat(fd, directory=True)
            manifest, _ = safe._read_at(
                fd,
                "manifest.json",
                proof.CRE_NOTIFICATION_PIPELINE_CHILD_MANIFEST_MAX_BYTES,
            )
            child = json.loads(manifest)
            proof.require(
                child["run_id"] == run
                and child["collector_git_sha"] == result["collector_git_sha"]
                and child["collector_git_dirty"] is False
            )
            raw, _ = safe._read_at(
                fd, "resource-usage.jsonl", insights.MAX_EVIDENCE_BYTES
            )
            return _samples(raw, child)
    except (
        OSError,
        ValueError,
        RuntimeError,
        TypeError,
        AttributeError,
        OverflowError,
        KeyError,
    ):
        return []
