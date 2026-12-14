"""Offline tests for linux/lean_ab_trial.py (the trial-server lean check).

Run the comparison helpers, the plan and a simulated trial. Real stack
restarts and collections belong on the supervised trial server.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

LINUX_DIR = Path(__file__).resolve().parents[1] / "linux"
sys.path.insert(0, str(LINUX_DIR))

import lean_ab_trial as ab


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


def valid_sample():
    return {
        "runMeta": {"mode": "full", "transactions": ["sale"], "maxItemsPerSource": 2},
        "sources": [{"sourceKey": "svn", "transaction": "sale", "supported": True,
                     "listingsCollected": 2, "truncated": True,
                     "freshness": {"listings": 2, "detailErrors": 0, "staleInventoryObservations": 0,
                                   "staleDetailObservations": 0}}],
        "listings": [{"sourceKey": "svn", "transactionMode": "sale", "id": n, "url": f"https://example.org/{n}"} for n in range(2)],
        "totalListings": 2,
    }


def test_load_accepts_intentional_bounded_sample(tmp_path):
    path = tmp_path / "sample.json"
    path.write_text(json.dumps(valid_sample()))
    assert len(ab.load(path, "svn", 2, 0)) == 2


@pytest.mark.parametrize("mutation", [
    lambda a: a.update(listings=[]),
    lambda a: a["listings"][0].update(brokerIds=[0]),
    lambda a: a["listings"][0].update(inventoryOnly=True),
    lambda a: a["sources"][0]["freshness"].update(detailErrors=1),
    lambda a: a["sources"][0]["freshness"].update(staleDetailObservations=1),
    lambda a: a.update(sources=[]),
    lambda a: a.update(totalListings=99),
    lambda a: a["runMeta"].update(evidenceOnly=True),
    lambda a: a["runMeta"].update(terminalCaptureFailure=True),
    lambda a: a["runMeta"].update(mode="monitor"),
    lambda a: a["runMeta"].update(maxItemsPerSource=3),
    lambda a: a["sources"][0].update(error="failed"),
    lambda a: a["sources"][0].update(supported=False),
    lambda a: a["sources"][0].update(sourceKey="other"),
    lambda a: a["sources"][0].update(listingsCollected=1),
    lambda a: a["sources"][0].update(retainedObservations=[{}]),
    lambda a: a["listings"][0].update(sourceKey="other"),
    lambda a: a.update(listings=[{}]),
    lambda a: a["listings"][0].pop("url"),
    lambda a: a["listings"][0].update(url=a["listings"][1]["url"]),
])
def test_load_rejects_invalid_or_partial_artifacts(tmp_path, mutation):
    sample = valid_sample()
    mutation(sample)
    path = tmp_path / "sample.json"
    path.write_text(json.dumps(sample))
    assert ab.load(path, "svn", 2, 0) is None


@pytest.mark.parametrize("payload", ["{}", "[]", "null", "{invalid"])
def test_load_rejects_malformed_payload(tmp_path, payload):
    path = tmp_path / "sample.json"
    path.write_text(payload)
    assert ab.load(path, "svn", 2, 0) is None


@pytest.mark.parametrize("rc", [1, -9, None, False])
def test_load_rejects_unsuccessful_exit_even_with_matching_output(tmp_path, rc):
    path = tmp_path / "sample.json"
    path.write_text(json.dumps(valid_sample()))
    assert ab.load(path, "svn", 2, rc) is None


def profiles_with_memory(sources=("svn",)):
    def observation():
        return {"min_host_available_bytes": 4 * 2**30, "peak_bytes": {"api": 100}, "sample_errors": 0}
    return {name: {**observation(), "runs": {source: observation() for source in sources}}
            for name, _ in ab.PROFILES}


def test_one_match_and_five_inconclusive_cannot_pass():
    results = {"svn": "same", **{f"other-{n}": "inconclusive" for n in range(5)}}
    assert ab.trial_exit_code(results, profiles_with_memory(results)) == 3
    assert ab.trial_exit_code({"svn": "same"}, profiles_with_memory()) == 0


@pytest.mark.parametrize("change", [
    {"min_host_available_bytes": None}, {"min_host_available_bytes": 4 * 2**30 - 1},
    {"min_host_available_bytes": float("nan")}, {"peak_bytes": {}},
    {"peak_bytes": {"api": None}}, {"peak_bytes": {"api": 0}}, {"sample_errors": 1}, {"sample_errors": None},
])
def test_missing_or_invalid_memory_cannot_pass(change):
    profiles = profiles_with_memory()
    profiles["lean"].update(change)
    assert ab.trial_exit_code({"svn": "same"}, profiles) == 1


@pytest.mark.parametrize("results", [{}, {"svn": "different"}, {"svn": "invalid"}])
def test_failed_results_cannot_pass(results):
    assert ab.trial_exit_code(results, profiles_with_memory()) == 1


def test_each_selected_source_requires_telemetry():
    profiles = profiles_with_memory()
    profiles["lean"]["runs"]["svn"]["peak_bytes"] = {}
    assert ab.trial_exit_code({"svn": "same"}, profiles) == 1


def test_short_partial_sample_rejected(tmp_path):
    sample = valid_sample()
    sample["listings"] = sample["listings"][:1]
    sample["sources"][0]["listingsCollected"] = 1
    sample["sources"][0]["freshness"]["listings"] = 1
    sample["totalListings"] = 1
    path = tmp_path / "sample.json"
    path.write_text(json.dumps(sample))
    assert ab.load(path, "svn", 2, 0) is None


def test_pilot_plan_is_pinned_and_repeated_sources_are_refused():
    assert ab.DEFAULT_SOURCES == ("cushman-wakefield", "lee-associates", "marcus-millichap", "svn")
    with pytest.raises(SystemExit, match="duplicate"):
        ab.main(["--sources", "svn,svn"])


def test_failed_marcus_detail_is_invalid_even_when_the_collector_exits_zero(tmp_path):
    sample = valid_sample()
    sample["sources"][0]["sourceKey"] = "marcus-millichap"
    for row in sample["listings"]:
        row["sourceKey"] = "marcus-millichap"
    sample["listings"][0].update(name="Example", detailError="detail failed")
    path = tmp_path / "sample.json"
    path.write_text(json.dumps(sample))
    assert ab.load(path, "marcus-millichap", 2, 0) is None


def test_broker_table_order_is_immaterial_but_lost_phone_is_visible():
    sample = valid_sample()
    sample["brokers"] = [{"name": "One", "phone": "555-0100"}, {"name": "Two"}]
    sample["listings"][0]["brokerIds"] = [0]
    baseline = ab.listing_fingerprints(sample)
    sample["brokers"].reverse()
    sample["listings"][0]["brokerIds"] = [1]
    assert ab.listing_fingerprints(sample) == baseline
    del sample["brokers"][1]["phone"]
    assert ab.listing_fingerprints(sample) != baseline


@pytest.mark.parametrize(("fault", "expected"), [(None, 0), ("drift", 3), ("rc", 1), ("memory", 1)])
def test_simulated_trial_records_decision_and_restores_stack(monkeypatch, tmp_path, fault, expected):
    commands = []
    monkeypatch.setattr(ab.os, "geteuid", lambda: 0)
    monkeypatch.setattr(ab, "compose", lambda *args: commands.append(args))

    def simulate(name, files, sources, out_dir, user, max_items, interval):
        profile = profiles_with_memory(sources)[name]
        profile["peak_total_bytes"] = 100
        folder = out_dir / name
        folder.mkdir()
        for source in sources:
            run = profile["runs"][source]
            run["rc"] = 0
            sample = valid_sample()
            sample["sources"][0]["sourceKey"] = source
            for row in sample["listings"]:
                row["sourceKey"] = source
            if source == "svn":
                if fault == "drift" and name == "baseline-repeat":
                    sample["listings"][0]["price"] = 500
                if fault == "rc" and name == "lean":
                    run["rc"] = 1
                if fault == "memory" and name == "baseline":
                    run["sample_errors"] = 1
            (folder / f"{source}.json").write_text(json.dumps(sample))
        return profile

    monkeypatch.setattr(ab, "run_profile", simulate)
    assert ab.main(["--run", "--out-dir", str(tmp_path), "--max-items", "2"]) == expected
    report = json.loads(next(tmp_path.glob("*/report.json")).read_text())
    assert report["exit_code"] == expected
    assert set(report["output"]) == set(ab.DEFAULT_SOURCES)
    assert commands[-1] == (ab.BASE_FILES, "up", "-d", "--no-build", "api")
