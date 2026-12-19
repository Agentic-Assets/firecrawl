"""Exercise the live reader with private, synthetic notifier fixtures."""

import json
import os
import sys
from pathlib import Path

import pytest
import test_linux_run_result as result
import test_notification_summary as support
from test_pipeline_configuration import as_batch_load

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "linux"))
import cre_progress_evidence as progress

evidence = result.evidence
binding = result.binding
record = result.record
SYSTEMD = "d" * 32


@pytest.fixture
def running(record, evidence):
    audit = json.loads(record.read_text())
    audit.update(dispatch="attempted", systemdInvocationId=SYSTEMD)
    record.write_text(json.dumps(audit))
    support.pipeline_evidence(evidence)
    data = evidence["values"]
    for key in ("parent", "child"):
        data[key].update(status="running", finished_at=None)
    data["control"].update(
        status="running", local_settlement="unknown", finished_unix_ms=None
    )
    for row in data["parent"]["sources"].values():
        row.update(state="running")
        row["attempts"][-1]["rc"] = None
    child = data["child"]
    child["pipeline"]["status"] = "running"
    child["sources"][support.SOURCE]["pipeline_stage"] = "verified"
    child["sources"]["cbre"]["pipeline_stage"] = "failed"
    evidence["save"]()
    return data


@pytest.fixture
def live(running, monkeypatch):
    # Only process identity and kernel lock inspection require Linux.
    monkeypatch.setattr(progress.control, "validate_live_owner", lambda *_: None)
    return running


def test_outcomes_are_per_feed_without_reading_listing_artifacts(live, evidence):
    child = live["child"]
    published = child.pop("pipeline")
    evidence["save"]()
    assert progress.snapshot(SYSTEMD) is None
    child["pipeline"] = published
    manifest = evidence["files"]["child"]
    evidence["save"]()
    manifest.write_bytes(manifest.read_bytes().ljust(6_572_037))
    evidence["files"]["artifact"].unlink()
    assert progress.snapshot(SYSTEMD) == progress.Progress(2, 1, 0, 1)
    results = child["pipeline"]["source_results"]
    # A transient collection error with retries left has no settled result.
    del results["cbre"]
    results[support.SOURCE].update(partial=True, whole_source_coverage=False)
    evidence["save"]()
    assert progress.snapshot(SYSTEMD) == progress.Progress(2, 0, 1, 0)
    child["sources"][support.SOURCE].update(partial_windows=[{}])
    child["pipeline"]["active_unit"] = "unit-0001"
    evidence["save"]()
    assert progress.snapshot(SYSTEMD) == progress.Progress(2, 0, 0, 0)
    child["pipeline"]["active_unit"] = None
    child["sources"][support.SOURCE].update(state="partial_window_pending")
    evidence["save"]()
    assert progress.snapshot(SYSTEMD) == progress.Progress(2, 0, 0, 0)


def test_serial_counts_use_parent_states(live, evidence, record):
    audit = json.loads(record.read_text())
    audit["pipeline"] = False
    record.write_text(json.dumps(audit))
    del live["parent"]["config"]["pipeline"]
    live["parent"]["sources"][support.SOURCE]["state"] = "qualified_partial_subset"
    evidence["save"]()
    assert progress.snapshot(SYSTEMD) == progress.Progress(2, 0, 1, 0)


@pytest.mark.parametrize(
    "fault",
    ["pid", "lock", "closed", "scope", "child", "unknown", "readback", "oversize"],
)
def test_unavailable_evidence_never_implies_zero(live, evidence, monkeypatch, fault):
    assert progress.snapshot("e" * 32) is None
    child = live["child"]
    if fault == "pid":
        live["control"]["stop_owner"]["start_ticks"] += 1
    elif fault == "lock":

        def lost_lock(*_):
            raise progress.control.SeriesControlError("lock released")

        monkeypatch.setattr(progress.control, "validate_live_owner", lost_lock)
    elif fault == "closed":
        live["control"]["local_settlement"] = "confirmed"
    elif fault == "scope":
        child["config"]["sources"] = [support.SOURCE]
    elif fault == "child":
        child["run_id"] = "2026-10-15T172001Z-111111111111"
    elif fault == "unknown":
        child["pipeline"]["commit_outcome_unknown"] = True
    elif fault == "readback":
        child["sources"][support.SOURCE]["readback"]["ok"] = False
    else:
        monkeypatch.setattr(
            progress.proof, "CRE_NOTIFICATION_PIPELINE_CHILD_MANIFEST_MAX_BYTES", 128
        )
    evidence["save"]()
    assert progress.snapshot(SYSTEMD) is None


@pytest.mark.skipif(sys.platform != "linux", reason="Linux process and flock evidence")
def test_counts_require_a_real_live_owner_and_lock(running, evidence, record):
    from cre_resource_recovery import SeriesOwnershipLock

    safe = progress.report.safe
    owner = safe._process_identity(os.getpid())
    audit = json.loads(record.read_text())
    audit["runnerOwner"] = owner
    record.write_text(json.dumps(audit))
    with SeriesOwnershipLock(evidence["series"] / ".series.lock") as lock:
        running["control"]["stop_owner"].update(
            **owner,
            series_lock_fd=lock.fileno(),
            series_lock_identity=safe._identity(os.fstat(lock.fileno())),
        )
        evidence["save"]()
        assert progress.snapshot(SYSTEMD) == progress.Progress(2, 1, 0, 1)
    assert progress.snapshot(SYSTEMD) is None


def test_activity_distinguishes_verified_partial_from_inflight_work(live, evidence):
    child = live["child"]
    pipeline = child["pipeline"]
    del pipeline["source_results"]["cbre"]
    pipeline["source_results"]["svn"]["partial"] = True
    stamp = child["started_at"]
    pipeline["source_timings"] = {"svn": {"verified_at": stamp}}
    attempt = {"started_at": stamp, "finished_at": None, "rc": None}
    child["sources"]["cbre"] = {"state": "collecting", "attempts": [attempt]}
    evidence["save"]()
    assert progress.snapshot(SYSTEMD) == progress.Progress(
        2, 0, 1, 0, ("svn", True), (("cbre", "Collecting"),)
    )
    attempt["finished_at"] = stamp
    pipeline["source_timings"]["svn"]["verified_at"] = live["parent"]["started_at"]
    evidence["save"]()
    assert progress.snapshot(SYSTEMD) == progress.Progress(2, 0, 1, 0)
    pipeline["units"].append(
        {"unit_id": "next", "sources": ["cbre"], "state": "committing"}
    )
    pipeline["active_unit"] = "next"
    child["sources"]["cbre"]["pipeline_stage"] = "committing"
    evidence["save"]()
    assert progress.snapshot(SYSTEMD).active == (("cbre", "Saving"),)
    pipeline["active_unit"] = None
    evidence["save"]()
    assert not progress.snapshot(SYSTEMD).active


def test_scoped_checks_await_the_batch_audit_before_showing_as_verified(live, evidence):
    child = live["child"]
    pipeline = child["pipeline"]
    stamp = child["started_at"]
    pipeline["units"][0]["finished_at"] = stamp
    pipeline["source_timings"] = {support.SOURCE: {"verified_at": stamp}}
    run = evidence["files"]["child"].parent
    as_batch_load(run, child, "passed")
    passed = pipeline["batch_audit"]
    pipeline["batch_audit"] = {"status": "pending"}
    evidence["save"]()

    assert progress.snapshot(SYSTEMD) == progress.Progress(2, 0, 0, 1, awaiting_audit=1)

    pipeline["batch_audit"] = passed
    evidence["save"]()
    assert progress.snapshot(SYSTEMD) == progress.Progress(2, 1, 0, 1, (support.SOURCE, False))

    (run / "batch-audit.json").unlink()
    assert progress.snapshot(SYSTEMD) is None


def test_serial_last_verified_requires_a_unique_latest_time(live, evidence, record):
    audit = json.loads(record.read_text())
    audit["pipeline"] = False
    record.write_text(json.dumps(audit))
    parent = live["parent"]
    del parent["config"]["pipeline"]
    for row in parent["sources"].values():
        row["state"] = "complete"
        row["attempts"][-1].update(rc=0, finished_at=parent["started_at"])
    evidence["save"]()
    assert progress.snapshot(SYSTEMD).latest is None
    parent["sources"]["svn"]["attempts"][-1]["finished_at"] = live["child"][
        "started_at"
    ]
    evidence["save"]()
    assert progress.snapshot(SYSTEMD).latest == ("svn", False)


def test_next_window_readback_does_not_erase_peer_outcomes(live, evidence):
    child = live["child"]
    child["sources"]["svn"].update(partial_windows=[{}], pipeline_stage="validating")
    child["pipeline"]["units"].append(
        {"unit_id": "next", "sources": ["svn"], "state": "validating"}
    )
    child["pipeline"]["active_unit"] = "next"
    evidence["save"]()
    assert progress.snapshot(SYSTEMD) == progress.Progress(
        2, 0, 0, 1, active=(("svn", "Checking"),)
    )
