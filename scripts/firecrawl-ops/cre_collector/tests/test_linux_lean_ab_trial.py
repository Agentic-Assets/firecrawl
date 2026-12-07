"""Offline tests for linux/lean_ab_trial.py (the trial-server lean check).

Only the pure comparison helpers and the plan-only path run here; the stack
restarts and collections run on the supervised trial server.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

LINUX_DIR = Path(__file__).resolve().parents[1] / "linux"
sys.path.insert(0, str(LINUX_DIR))

import lean_ab_trial as ab  # noqa: E402


@pytest.mark.parametrize(
    ("cell", "expected"),
    [("1.5GiB / 8GiB", int(1.5 * 2**30)), ("512MiB / 16GiB", 512 * 2**20), ("900kB / 1GB", 900_000), ("0B / 0B", 0)],
)
def test_parse_mem_usage(cell: str, expected: int) -> None:
    assert ab.parse_mem_usage(cell) == expected


def test_parse_mem_usage_rejects_garbage() -> None:
    with pytest.raises(ValueError):
        ab.parse_mem_usage("-- / --")


def test_normalize_drops_only_run_specific_keys() -> None:
    row = {"address": "1 Main St", "price": 100, "scrapedAt": "x", "detail": {"fetchedAt": "y", "sqft": 5},
           "generationId": "g", "photos": [{"url": "u", "capturedTime": 1}]}
    assert ab.normalize(row) == {"address": "1 Main St", "detail": {"sqft": 5}, "photos": [{"url": "u"}], "price": 100}


def test_fingerprints_ignore_order_and_run_metadata() -> None:
    a = {"runMeta": {"startedAt": "1"}, "listings": [{"id": 1, "seenAt": "a"}, {"id": 2}]}
    b = {"runMeta": {"startedAt": "2"}, "listings": [{"id": 2}, {"id": 1, "seenAt": "b"}]}
    assert ab.listing_fingerprints(a) == ab.listing_fingerprints(b)
    assert ab.listing_fingerprints(a) != ab.listing_fingerprints({"listings": [{"id": 1}, {"id": 3}]})


@pytest.mark.parametrize(
    ("baseline", "lean", "repeat", "expected"),
    [
        (["a"], ["a"], ["a"], "same"),
        (["a"], ["b"], ["a"], "different"),
        (["a"], None, ["a"], "missing"),
        (["a"], ["a"], ["b"], "inconclusive"),  # the site changed between baselines
        (None, ["a"], ["a"], "inconclusive"),
    ],
)
def test_verdict(baseline, lean, repeat, expected) -> None:
    assert ab.verdict(baseline, lean, repeat) == expected


def test_sources_must_be_cloud_eligible() -> None:
    eligible = ab.launcher.cloud_eligible_source_keys()
    assert set(ab.DEFAULT_SOURCES) <= set(eligible)
    for blocked in sorted(ab.launcher.CLOUD_BLOCKED_SOURCE_KEYS):
        with pytest.raises(SystemExit, match="not cloud-eligible"):
            ab.validate_sources([blocked], eligible)


def test_plan_only_touches_nothing(monkeypatch, capsys) -> None:
    def refuse(*args, **kwargs):
        raise AssertionError(f"plan mode ran a command: {args}")

    monkeypatch.setattr(subprocess, "run", refuse)
    assert ab.main(["--sources", "svn,savills"]) == 0
    out = capsys.readouterr().out
    assert "Plan only" in out and "docker-compose.lean.yaml" in out
    assert out.count("up -d --no-build api") == 3


def test_lean_overlay_keeps_to_reviewed_settings() -> None:
    text = (LINUX_DIR / "docker-compose.lean.yaml").read_text(encoding="utf-8")
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert "NUQ_WORKER_COUNT" in code and "MAX_CONCURRENT_PAGES" in code
    # colliers-main is the only source that calls the browser directly; the lean
    # page count assumes it never runs on the cloud host.
    assert "colliers-main" in ab.launcher.CLOUD_BLOCKED_SOURCE_KEYS
    assert "CRE_LEAN_PLAYWRIGHT_PAGES:-3}" in code
    assert "proxy" not in code.lower() and "ports" not in code
    assert "foundationdb" not in code
    assert "docker-compose.lean" not in (LINUX_DIR / "provision_host.sh").read_text(encoding="utf-8")


def test_trial_script_never_touches_database_or_units() -> None:
    text = (LINUX_DIR / "lean_ab_trial.py").read_text(encoding="utf-8")
    for forbidden in ("POSTGRES", "install_systemd", "cre_ingest", "systemctl", "credentials"):
        assert forbidden not in text.split('"""', 2)[2]
