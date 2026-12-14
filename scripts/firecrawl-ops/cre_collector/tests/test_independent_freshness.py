"""Offline off-host detection with fixed clocks and a fake notification sink."""

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest
from reporting import independent_freshness
from reporting.independent_freshness import DATABASE_SQL, check, evaluate

NOW = datetime(2026, 12, 13, 12, tzinfo=timezone.utc)
RECENT = "2026-12-13T11:00:00Z"
OLD = "2026-12-08T08:04:00Z"
CONFIG = {
    "targetId": "test-db",
    "sources": {
        key: {"expectedStartAt": "2026-12-13T09:00:00Z"} for key in ("alpha", "beta")
    },
}


def fixture():
    return {
        "database": {
            "targetId": "test-db",
            "checkedAt": NOW.isoformat(),
            "lastPositiveSaveAt": RECENT,
            "sources": {
                key: {
                    "lastVerifiedWriteAt": RECENT,
                    "evidenceId": "readback-1",
                    "completeEvidenceId": "complete-1",
                    "lastCompleteObservationAt": RECENT,
                }
                for key in CONFIG["sources"]
            },
        },
        "sources": {
            key: {
                "lastAttemptAt": RECENT,
                "savedCount": 3,
                "heldCount": 0,
                "unverifiedCount": 0,
            }
            for key in CONFIG["sources"]
        },
        "disk": {"observedAt": RECENT, "freeBytes": 1000, "growthBytesPerHour": 1},
    }


def test_healthy_and_one_partial_peer():
    evidence = fixture()
    assert evaluate(CONFIG, evidence, now=NOW)[0]["status"] == "healthy"
    evidence["database"]["sources"]["alpha"]["lastCompleteObservationAt"] = OLD
    evidence["sources"]["alpha"]["heldCount"] = 7
    report, _ = evaluate(CONFIG, evidence, now=NOW)
    assert report["sources"]["alpha"]["coverage"] == "stale"
    assert report["sources"]["alpha"]["heldCount"] == 7
    assert report["sources"]["beta"]["coverage"] == "fresh"


def test_dead_host_snapshot_is_irrelevant_and_incidents_deduplicate():
    evidence = fixture()
    evidence["snapshotAt"] = NOW.isoformat()
    evidence["database"]["lastPositiveSaveAt"] = OLD
    for source in CONFIG["sources"]:
        evidence["sources"][source]["lastAttemptAt"] = OLD
        evidence["database"]["sources"][source]["lastCompleteObservationAt"] = OLD
        evidence["database"]["sources"][source]["lastVerifiedWriteAt"] = OLD
    sink = Mock()
    report, state = check(CONFIG, evidence, {}, now=NOW, sink=sink)
    assert "pipeline:no_positive_save" in report["activeIncidentIds"]
    assert "alpha:missed_start" in report["activeIncidentIds"]
    assert sink.call_count == len(report["events"])
    assert check(CONFIG, evidence, state, now=NOW, sink=sink)[0]["events"] == []
    # Receipt-only recovery cannot clear incidents without matching new DB writes.
    recovered = fixture()
    assert evaluate(CONFIG, recovered, state, now=NOW)[0]["events"] == []
    later = datetime(2026, 12, 13, 14, tzinfo=timezone.utc)
    recovered["database"]["checkedAt"] = later.isoformat()
    recovered["database"]["lastPositiveSaveAt"] = "2026-12-13T13:00:00Z"
    for row in recovered["database"]["sources"].values():
        row["lastVerifiedWriteAt"] = "2026-12-13T13:00:00Z"
        row["lastCompleteObservationAt"] = "2026-12-13T13:00:00Z"
    final, _ = evaluate(CONFIG, recovered, state, now=later)
    assert final["status"] == "healthy"
    assert all(event["kind"] == "recovered" for event in final["events"])


@pytest.mark.parametrize(
    "mutation", ["missing", "future", "foreign", "stale", "unbound"]
)
def test_unknown_evidence_never_freshens(mutation):
    evidence = fixture()
    if mutation == "missing":
        evidence["database"] = {}
    elif mutation == "future":
        evidence["database"]["checkedAt"] = (
            NOW + timedelta(milliseconds=37)
        ).isoformat()
    elif mutation == "foreign":
        evidence["database"]["targetId"] = "wrong-db"
    elif mutation == "stale":
        evidence["database"]["checkedAt"] = OLD
    else:
        evidence["database"]["sources"]["alpha"].pop("completeEvidenceId")
    report, _ = evaluate(CONFIG, evidence, now=NOW)
    assert report["sources"]["alpha"]["coverage"] == "unknown"


def test_disk_projection_and_redaction_and_sink_failure():
    evidence = fixture()
    evidence["disk"]["growthBytesPerHour"] = 100
    evidence["secret"] = "NEVER-OUTPUT"
    report, _ = evaluate(CONFIG, evidence, now=NOW)
    assert "pipeline:disk_exhaustion" in report["activeIncidentIds"]
    assert "NEVER-OUTPUT" not in json.dumps(report)
    with pytest.raises(RuntimeError):
        check(
            CONFIG,
            evidence,
            {},
            now=NOW,
            sink=Mock(side_effect=RuntimeError("offline")),
        )


def test_cli_runs_without_collector_host_or_network(tmp_path):
    # No runtime files, Docker, provider, database connection, or credentials.
    config, evidence, state = (
        tmp_path / name for name in ("config.json", "input.json", "state.json")
    )
    config.write_text(json.dumps(CONFIG))
    evidence.write_text(json.dumps({"snapshotAt": NOW.isoformat()}))
    root = Path(__file__).resolve().parents[1]
    command = [
        sys.executable,
        "-m",
        "reporting.independent_freshness",
        "--config",
        str(config),
        "--input",
        str(evidence),
        "--state",
        str(state),
        "--now",
        NOW.isoformat(),
    ]
    first = subprocess.run(
        command,
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": "/usr/bin:/bin"},
    )
    assert first.returncode == 1
    assert "pipeline:unknown_database" in json.loads(first.stdout)["activeIncidentIds"]
    second = subprocess.run(
        command,
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": "/usr/bin:/bin"},
    )
    assert json.loads(second.stdout)["events"] == []


def test_sql_is_read_only_and_job_table_only():
    assert "BEGIN READ ONLY;" in DATABASE_SQL
    assert "credeals.cre_scrape_jobs" in DATABASE_SQL
    assert "cre_listings" not in DATABASE_SQL
    assert "listings_saved > 0" in DATABASE_SQL
    assert "statement_timeout" in DATABASE_SQL
    assert "interval '14 days'" in DATABASE_SQL


def advance_database(evidence):
    later = datetime(2026, 12, 13, 14, tzinfo=timezone.utc)
    evidence["database"]["checkedAt"] = later.isoformat()
    evidence["database"]["lastPositiveSaveAt"] = "2026-12-13T13:00:00Z"
    for row in evidence["database"]["sources"].values():
        row["lastVerifiedWriteAt"] = "2026-12-13T13:00:00Z"
        row["lastCompleteObservationAt"] = "2026-12-13T13:00:00Z"
    return later


def test_disk_forecast_consumes_elapsed_sample_time():
    evidence = fixture()
    evidence["disk"] = {
        "observedAt": "2026-12-12T13:00:00Z",
        "freeBytes": 6000,
        "growthBytesPerHour": 100,
    }
    report, _ = evaluate(CONFIG, evidence, now=NOW)
    assert "pipeline:disk_exhaustion" in report["activeIncidentIds"]


def test_unknown_disk_cannot_recover_exhaustion_on_new_database_write():
    evidence = fixture()
    evidence["disk"]["freeBytes"] = 0
    _, state = evaluate(CONFIG, evidence, now=NOW)
    later = advance_database(evidence)
    evidence.pop("disk")
    report, state = evaluate(CONFIG, evidence, state, now=later)
    assert "pipeline:disk_exhaustion" in report["activeIncidentIds"]
    assert not any(event["kind"] == "recovered" for event in report["events"])
    evidence["disk"] = {
        "observedAt": later.isoformat(),
        "freeBytes": 1000,
        "growthBytesPerHour": 1,
    }
    report, _ = evaluate(CONFIG, evidence, state, now=later)
    assert "pipeline:disk_exhaustion" not in report["activeIncidentIds"]


def test_unknown_schedule_cannot_recover_missed_start_on_new_database_write():
    import copy

    evidence = fixture()
    evidence["sources"]["alpha"]["lastAttemptAt"] = OLD
    _, state = evaluate(CONFIG, evidence, now=NOW)
    later = advance_database(evidence)
    unknown = copy.deepcopy(CONFIG)
    unknown["sources"]["alpha"].pop("expectedStartAt")
    evidence["sources"]["alpha"]["lastAttemptAt"] = "2026-12-13T13:00:00Z"
    report, _ = evaluate(unknown, evidence, state, now=later)
    assert "alpha:missed_start" in report["activeIncidentIds"]
    assert not any(event["kind"] == "recovered" for event in report["events"])


def test_daily_anchor_rolls_forward_without_config_rewrite():
    evidence = fixture()
    tomorrow = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)
    evidence["database"]["checkedAt"] = tomorrow.isoformat()
    report, _ = evaluate(CONFIG, evidence, now=tomorrow)
    assert report["sources"]["alpha"]["expectedStartAt"] == "2026-12-14T09:00:00Z"
    assert "alpha:missed_start" in report["activeIncidentIds"]


@pytest.mark.parametrize("mutation", ["key", "scope", "extra", "future", "version"])
def test_cached_incidents_reject_forged_or_raw_fields(mutation):
    evidence = fixture()
    evidence.pop("disk")
    _, state = evaluate(CONFIG, evidence, now=NOW)
    raw = state["incidents"]["pipeline:disk_unknown"]
    if mutation == "key":
        state["incidents"]["PRIVATE://RAW"] = raw
    elif mutation == "scope":
        state["scope"] = "pipeline"
    elif mutation == "extra":
        raw["scope"] = "PRIVATE://RAW"
    elif mutation == "future":
        raw["openedAt"] = "2027-01-01T00:00:00Z"
    else:
        state["version"] = 1
    with pytest.raises(ValueError):
        evaluate(CONFIG, evidence, state, now=NOW)


def test_cache_atomic_write_avoids_predictable_tmp_symlink_and_is_private(tmp_path):
    import os
    import stat

    from reporting.independent_freshness import atomic_cache, read_cache

    victim = tmp_path / "victim"
    victim.write_text("preserve")
    path = tmp_path / "state.json"
    (tmp_path / "state.json.tmp").symlink_to(victim)
    atomic_cache(path, {"safe": True})
    assert victim.read_text() == "preserve"
    assert read_cache(path) == {"safe": True}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    path.unlink()
    path.symlink_to(victim)
    with pytest.raises(ValueError):
        atomic_cache(path, {})
    with pytest.raises(OSError):
        read_cache(path)
    assert os.readlink(path) == str(victim)


def test_pipeline_only_cli_accepts_direct_sql_envelope_without_feed_claims(tmp_path):
    config, evidence, state = (
        tmp_path / name for name in ("config.json", "sql-output.json", "state.json")
    )
    config.write_text(json.dumps({"targetId": "test-db"}))
    evidence.write_text(
        json.dumps(
            {
                "database": {
                    "targetId": "test-db",
                    "checkedAt": NOW.isoformat(),
                    "lastPositiveSaveAt": RECENT,
                }
            }
        )
    )
    root = Path(__file__).resolve().parents[1]
    command = [
        sys.executable,
        "-m",
        "reporting.independent_freshness",
        "--pipeline-only",
        "--config",
        str(config),
        "--input",
        str(evidence),
        "--state",
        str(state),
        "--now",
        NOW.isoformat(),
    ]
    result = subprocess.run(
        command,
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": "/usr/bin:/bin"},
    )
    assert result.returncode == 0
    report = json.loads(result.stdout)
    assert report["scope"] == "pipeline"
    assert report["sources"] == {}
    assert report["notEvaluated"] == [
        "feed_coverage",
        "expected_starts",
        "disk_capacity",
    ]
    # Corrupted cache cannot copy a raw key into stdout or acknowledge recovery.
    cache = json.loads(state.read_text())
    cache["incidents"]["PRIVATE://RAW"] = {"openedAt": RECENT, "baselineWriteAt": None}
    state.write_text(json.dumps(cache))
    result = subprocess.run(
        command,
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": "/usr/bin:/bin"},
    )
    assert result.returncode == 2
    assert "PRIVATE" not in result.stdout
    assert "PRIVATE://RAW" in state.read_text()


@pytest.fixture
def pipeline_cli(tmp_path, monkeypatch, capsys):
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"targetId": "test-db"}))
    evidence = tmp_path / "input.json"
    state = tmp_path / "state.json"
    args = [
        "independent_freshness",
        "--pipeline-only",
        "--config",
        str(config),
        "--input",
        str(evidence),
        "--state",
        str(state),
    ]

    def run(database, *extra_args):
        evidence.write_text(json.dumps({"database": database}))
        monkeypatch.setattr(sys, "argv", [*args, *extra_args])
        code = independent_freshness.main()
        return code, json.loads(capsys.readouterr().out)

    return run


@pytest.fixture
def cli_wall_clock(monkeypatch):
    fake_datetime = Mock(wraps=datetime)
    sleep = Mock()
    monkeypatch.setattr(independent_freshness, "datetime", fake_datetime)
    monkeypatch.setattr(independent_freshness, "time", Mock(sleep=sleep))
    return fake_datetime.now, sleep


MAC_NOW = datetime(2026, 12, 14, 9, 24, 36, 215289, tzinfo=timezone.utc)
DATABASE_NOW = datetime(2026, 12, 14, 9, 24, 36, 252123, tzinfo=timezone.utc)
RECHECKED_NOW = datetime(2026, 12, 14, 9, 24, 36, 260000, tzinfo=timezone.utc)


@pytest.mark.parametrize("stale_save", [False, True])
def test_cli_rechecks_small_database_clock_lead(
    pipeline_cli, cli_wall_clock, stale_save
):
    saved_at = OLD if stale_save else MAC_NOW.isoformat()
    database = {
        "targetId": "test-db",
        "checkedAt": DATABASE_NOW.isoformat(),
        "lastPositiveSaveAt": saved_at,
    }
    now, sleep = cli_wall_clock
    now.side_effect = [MAC_NOW, RECHECKED_NOW, RECHECKED_NOW]

    code, first = pipeline_cli(database)
    second_code, second = pipeline_cli(database)

    sleep.assert_called_once_with(0.036834)
    assert code == second_code == (1 if stale_save else 0)
    assert first["checkedAt"] == "2026-12-14T09:24:36.260000Z"
    assert first["databaseEvidenceAt"] == "2026-12-14T09:24:36.252123Z"
    assert first["activeIncidentIds"] == (
        ["pipeline:no_positive_save"] if stale_save else []
    )
    assert second["activeIncidentIds"] == first["activeIncidentIds"]
    assert second["events"] == []


@pytest.mark.parametrize(
    ("target", "captured", "observed_clocks", "expected_waits"),
    [
        ("foreign-db", DATABASE_NOW, [MAC_NOW], 0),
        ("test-db", MAC_NOW + timedelta(minutes=1), [MAC_NOW], 0),
        ("test-db", MAC_NOW - timedelta(hours=1), [MAC_NOW], 0),
        ("test-db", DATABASE_NOW, [MAC_NOW, MAC_NOW], 1),
    ],
)
def test_cli_rejects_future_foreign_or_stale_database_capture(
    pipeline_cli, cli_wall_clock, target, captured, observed_clocks, expected_waits
):
    now, sleep = cli_wall_clock
    now.side_effect = observed_clocks

    code, report = pipeline_cli(
        {
            "targetId": target,
            "checkedAt": captured.isoformat(),
            "lastPositiveSaveAt": MAC_NOW.isoformat(),
        }
    )

    assert sleep.call_count == expected_waits
    assert now.call_count == len(observed_clocks)
    assert code == 1
    assert report["databaseEvidenceAt"] is None
    assert report["activeIncidentIds"] == [
        "pipeline:no_positive_save",
        "pipeline:unknown_database",
    ]


def test_cli_explicit_now_does_not_recheck_clock(pipeline_cli, cli_wall_clock):
    now, sleep = cli_wall_clock

    code, report = pipeline_cli(
        {
            "targetId": "test-db",
            "checkedAt": DATABASE_NOW.isoformat(),
            "lastPositiveSaveAt": MAC_NOW.isoformat(),
        },
        "--now",
        MAC_NOW.isoformat(),
    )

    now.assert_not_called()
    sleep.assert_not_called()
    assert code == 1
    assert report["checkedAt"] == "2026-12-14T09:24:36.215289Z"
    assert report["databaseEvidenceAt"] is None


def test_cli_rejects_empty_explicit_now(pipeline_cli, capsys):
    with pytest.raises(SystemExit) as error:
        pipeline_cli({}, "--now", "")
    assert error.value.code == 2
    assert "--now requires an ISO timestamp with timezone" in capsys.readouterr().err
