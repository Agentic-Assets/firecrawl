#!/usr/bin/env python3
"""Report how old each source's newest successful checkpoint-series result is.

Read-only and offline: it reads existing series manifests under
``out/checkpoint-series`` through ``cre_series_status.load_manifest`` and
writes nothing. A pipeline series that stopped before recording its results
(a crash, a guard stop or an unknown write elsewhere in the run) still counts
each source its run owner wrote and read back, through the series' own
read-only reconciliation. This is local series artifact age, not database
readback; pair it with ``cre_status.sh --scheduler external`` for the database
view.

Exit codes: 0 every selected source is fresh; 1 a source is stale, future-dated
or has no successful result in the scanned manifests; 2 invalid arguments.
"""

from __future__ import annotations

import argparse
import copy
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

LINUX_DIR = Path(__file__).resolve().parent
COLLECTOR_DIR = LINUX_DIR.parent
for _directory in (COLLECTOR_DIR, LINUX_DIR):
    if str(_directory) not in sys.path:
        sys.path.insert(0, str(_directory))

import cre_series_launcher

from cre_series_status import DEFAULT_SERIES_ROOT, load_manifest

# A source counts as refreshed only by a state the series treats as a usable
# result; failed_source is handled but not fresh data.
FRESH_STATES = frozenset({"complete", "qualified_partial_subset"})
DEFAULT_MAX_AGE_HOURS = 36
MAX_AGE_HOURS_BOUNDS = (1, 720)
MAX_MANIFESTS_SCANNED = 200


def _timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _newest_manifests(root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    candidates = [path for path in root.glob("*/manifest.json") if path.is_file()]
    candidates.sort(key=lambda path: path.stat().st_mtime, reverse=True)
    return candidates[:MAX_MANIFESTS_SCANNED]


def _recorded_results(path: Path, manifest: dict) -> dict:
    """Add verified owner results that an unfinished pipeline series never recorded.

    The series reconciles the same way when it orders a later dispatch: exact
    owner custody and per-source readback, without the batch audit a stopped
    run still owes. Any refusal keeps the manifest as written.
    """
    states = [checkpoint.get("state") for checkpoint in manifest["sources"].values()]
    if (
        not manifest["config"].get("pipeline")
        or manifest.get("status") == "running"
        or all(state in FRESH_STATES or state == "failed_source" for state in states)
    ):
        return manifest
    from cre_checkpoint_series import SeriesError, reconcile_pipeline_series

    candidate = copy.deepcopy(manifest)
    try:
        reconcile_pipeline_series(path.parent, candidate, publish=False, require_batch_audit=False)
    except (SeriesError, OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError, OverflowError):
        return manifest
    return candidate


def evaluate(
    sources: tuple[str, ...],
    *,
    max_age_hours: int,
    series_root: Path = DEFAULT_SERIES_ROOT,
    now: datetime | None = None,
) -> dict:
    now = now or datetime.now(timezone.utc)
    newest: dict[str, tuple[datetime, str]] = {}
    unreadable = 0
    manifests = _newest_manifests(series_root)
    for path in manifests:
        try:
            manifest = _recorded_results(path, load_manifest(path))
        except (OSError, TypeError, ValueError, KeyError):
            unreadable += 1
            continue
        for key, checkpoint in manifest["sources"].items():
            if key not in sources or checkpoint.get("state") not in FRESH_STATES:
                continue
            attempts = checkpoint.get("attempts")
            finished = (
                _timestamp(attempts[-1].get("finished_at"))
                if isinstance(attempts, list) and attempts and isinstance(attempts[-1], dict)
                else None
            )
            if finished is not None and (key not in newest or finished > newest[key][0]):
                newest[key] = (finished, path.parent.name)
    rows = []
    for key in sources:
        if key not in newest:
            rows.append({"source": key, "state": "missing", "finishedAt": None, "ageHours": None, "series": None})
            continue
        finished, series = newest[key]
        age = (now - finished).total_seconds() / 3600
        rows.append(
            {
                "source": key,
                "state": "future" if age < 0 else "fresh" if age <= max_age_hours else "stale",
                "finishedAt": finished.isoformat().replace("+00:00", "Z"),
                "ageHours": round(age, 1),
                "series": series,
            }
        )
    healthy = all(row["state"] == "fresh" for row in rows)
    return {
        "scope": "local_series_artifact_age_not_database_readback",
        "observedAt": now.isoformat().replace("+00:00", "Z"),
        "maxAgeHours": max_age_hours,
        "manifestsScanned": len(manifests),
        "manifestsUnreadable": unreadable,
        "ok": healthy,
        "sources": rows,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cre_data_age_check.py", description=__doc__.split("\n\n")[0])
    parser.add_argument("--sources", help="comma-separated keys (default: every cloud-eligible key)")
    parser.add_argument("--max-age-hours", type=int, default=DEFAULT_MAX_AGE_HOURS)
    parser.add_argument("--series-root", type=Path, default=DEFAULT_SERIES_ROOT)
    parser.add_argument("--json", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    low, high = MAX_AGE_HOURS_BOUNDS
    if not low <= args.max_age_hours <= high:
        parser.error(f"--max-age-hours must be between {low} and {high}")
    registry = cre_series_launcher.registry_source_keys()
    if args.sources is None:
        sources = cre_series_launcher.cloud_eligible_source_keys()
    else:
        sources = tuple(args.sources.split(","))
        if len(set(sources)) != len(sources) or any(key not in registry for key in sources):
            parser.error("--sources must be distinct registry keys")
        # The installed unit still names retired feeds; they have no result to age.
        sources = tuple(key for key in sources if key not in cre_series_launcher.RETIRED_FEED_HOLDS)
        if not sources:
            parser.error("--sources names only retired feeds")
    report = evaluate(sources, max_age_hours=args.max_age_hours, series_root=args.series_root)
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(f"Series artifact age (not database readback), limit {report['maxAgeHours']}h:")
        for row in report["sources"]:
            age = "no successful result" if row["ageHours"] is None else f"{row['ageHours']}h"
            print(f"  {row['state'].upper():7} {row['source']:28} {age}")
        if report["manifestsUnreadable"]:
            print(f"  {report['manifestsUnreadable']} manifest(s) could not be read")
        print("OK" if report["ok"] else "CHECK: at least one source is stale, missing or future-dated")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
