"""Exercise the off-host check without invoking SSH, psql or Slack."""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from reporting import cloud_freshness as cloud

NOW = datetime(2026, 12, 15, 7, tzinfo=timezone.utc)
TARGET = "a" * 64
EARLIER = (NOW - timedelta(hours=1)).isoformat()


def inputs():
    job = {
        "slug": "svn",
        "id": "unique",
        "key": "opaque",
        "saved": 5,
        "status": "completed",
        "completed": EARLIER,
    }
    receipt = {
        "artifactKey": "opaque",
        "jobId": "unique",
        "savedCount": 5,
        "heldCount": 0,
        "partial": False,
        "completeAt": EARLIER,
    }
    host = {
        "targetId": TARGET,
        "observedAt": NOW.isoformat(),
        "freeBytes": 100,
        "latestFullStartAt": EARLIER,
        "sources": {"svn": {"lastAttemptAt": EARLIER, "receipts": [receipt]}},
    }
    return host, {"checkedAt": NOW.isoformat(), "jobs": [job]}


def test_exact_job_partial_and_old_complete():
    host, db = inputs()
    sources = host["sources"]
    jobs = db["jobs"]
    for wrong in ({"id": "other"}, {"slug": "other"}, {"key": "other"}, {"saved": 4}):
        assert not cloud.bind_jobs(sources, [jobs[0] | wrong])[0]
    assert not cloud.bind_jobs(sources, jobs * 2)[0]
    sources["svn"]["receipts"].append(
        {
            "jobId": "partial",
            "savedCount": 2,
            "partial": True,
            "heldCount": 3,
            "completeAt": NOW.isoformat(),
        }
    )
    jobs.append(
        jobs[0]
        | {
            "id": "partial",
            "saved": 2,
            "completed": NOW.isoformat(),
            "status": "partial",
        }
    )
    proof, attempts = cloud.bind_jobs(sources, jobs)
    assert attempts["svn"]["heldCount"] == 3
    assert proof["svn"]["lastVerifiedWriteAt"] == cloud.monitor.stamp(NOW)
    assert proof["svn"]["lastCompleteObservationAt"] == cloud.monitor.stamp(
        cloud.monitor.clock(EARLIER)
    )


def test_probe_batch_requires_delivery_and_recovery_requires_new_write(
    monkeypatch, tmp_path, capsys
):
    host, db = inputs()
    monkeypatch.setattr(cloud, "CONFIG", tmp_path)
    monkeypatch.setattr(cloud, "STATE", tmp_path)
    monkeypatch.setattr(cloud, "cloud_eligible_source_keys", lambda: ["svn"])
    (tmp_path / "monitor-target.sha256").write_text(TARGET)
    with (
        patch.object(cloud, "host_receipts", side_effect=TimeoutError),
        patch.object(cloud, "database", return_value=db) as query,
        patch.object(cloud.monitor, "_live_now", return_value=NOW),
    ):

        def invoke(*args):
            monkeypatch.setattr("sys.argv", ["check", *args])
            cloud.main()
            return json.loads(capsys.readouterr().out or "{}")

        outage = invoke()
        query.assert_called_once_with(TARGET)
        assert outage["lastPositiveSaveAt"] and not outage["hostAvailable"]
        assert "pipeline:host" in outage["activeIncidentIds"]
        assert invoke()["batchId"] == outage["batchId"]
        with pytest.raises(ValueError):
            invoke("--ack", "wrong")
        invoke("--ack", outage["batchId"])
        assert not invoke()["events"]
        with patch.object(cloud, "host_receipts", return_value=host):
            assert not invoke()["events"]
            later = NOW + timedelta(hours=1)
            db["checkedAt"] = host["observedAt"] = db["jobs"][0]["completed"] = (
                later.isoformat()
            )
            with patch.object(cloud.monitor, "_live_now", return_value=later):
                report = invoke()
                assert {e["incidentId"] for e in report["events"]} == {
                    "pipeline:host",
                    "pipeline:disk_unknown",
                }
                assert all(e["kind"] == "recovered" for e in report["events"])
                invoke("--ack", report["batchId"])
                assert invoke()["status"] == "healthy"


def test_daily_launch_recovery_requires_a_write_from_that_full_series(monkeypatch):
    monkeypatch.setattr(cloud, "cloud_eligible_source_keys", lambda: ["svn"])
    host, db = inputs()
    host["latestFullStartAt"] = None
    cfg, ev = cloud.observe(TARGET, host, db, {}, NOW)
    _, state = cloud.monitor.evaluate(cfg, ev, now=NOW)
    assert "pipeline:launch" in state["incidents"]

    later = NOW + timedelta(hours=1)
    start = NOW + timedelta(minutes=20)
    host.update(latestFullStartAt=start.isoformat(), latestFullSeriesId="full")
    db["checkedAt"] = host["observedAt"] = later.isoformat()
    receipt = host["sources"]["svn"]["receipts"][0]
    for series, minutes in [("subset", 10), ("subset", 30), ("full", 10)]:
        receipt["seriesId"] = series
        db["jobs"][0]["completed"] = (NOW + timedelta(minutes=minutes)).isoformat()
        cfg, ev = cloud.observe(TARGET, host, db, {}, later)
        report, state = cloud.monitor.evaluate(cfg, ev, state, now=later)
        assert report["sources"]["svn"]["lastVerifiedWriteAt"]
        assert "pipeline:launch" in report["activeIncidentIds"]
    db["jobs"][0]["completed"] = later.isoformat()
    cfg, ev = cloud.observe(TARGET, host, db, {}, later)
    report, state = cloud.monitor.evaluate(cfg, ev, state, now=later)
    assert [(e["incidentId"], e["kind"]) for e in report["events"]] == [
        ("pipeline:launch", "recovered")
    ]
    assert not cloud.monitor.evaluate(cfg, ev, state, now=later)[0]["events"]


def test_ssh_loss_after_queue_grace_preserves_only_existing_feed_incidents(monkeypatch):
    monkeypatch.setattr(cloud, "cloud_eligible_source_keys", lambda: ["svn"])
    host, db = inputs()
    late = NOW.replace(hour=23, minute=30)
    db["checkedAt"] = host["observedAt"] = late.isoformat()
    host["sources"]["svn"]["receipts"][0]["partial"] = True
    cfg, ev = cloud.observe(TARGET, host, db, {}, late)
    _, before = cloud.monitor.evaluate(cfg, ev, now=late)
    cfg, ev = cloud.observe(TARGET, {}, db, {}, late)
    offline, state = cloud.monitor.evaluate(cfg, ev, before, now=late)
    assert offline["sources"]["svn"]["coverage"] == "unknown"
    assert [e["incidentId"] for e in offline["events"]] == ["pipeline:host"]
    assert state["incidents"]["svn:coverage"] == before["incidents"]["svn:coverage"]
    assert not cloud.monitor.evaluate(cfg, ev, state, now=late)[0]["events"]
    cfg, ev = cloud.observe(TARGET, host, db, {}, late)
    assert not cloud.monitor.evaluate(cfg, ev, state, now=late)[0]["events"]


def test_pin_missing_start_and_empty_queue(monkeypatch):
    monkeypatch.setattr(cloud, "cloud_eligible_source_keys", lambda: ["svn"])
    host, db = inputs()
    host["latestFullStartAt"] = None
    host["sources"]["svn"] = {"receipts": []}
    cfg, obs = cloud.observe(TARGET, host, db, {}, NOW)
    assert cloud.monitor.evaluate(cfg, obs, now=NOW)[0]["activeIncidentIds"] == [
        "pipeline:disk_unknown",
        "pipeline:launch",
    ]
    host["targetId"] = "b" * 64
    assert not cloud.observe(TARGET, host, db, {}, NOW)[1]["hostAvailable"]
    with pytest.raises(SystemExit):
        cloud.connection(
            "postgresql://owner.aaaaaaaaaaaaaaaaaaaa:unused@pool.pooler.supabase.com:5432/postgres",
            TARGET,
        )


def test_partial_cannot_recover_coverage_and_unmatched_job_cannot_recover_host(
    monkeypatch,
):
    monkeypatch.setattr(cloud, "cloud_eligible_source_keys", lambda: ["svn"])
    host, db = inputs()
    cfg, ev = cloud.observe(TARGET, host, {}, {}, NOW)
    _, state = cloud.monitor.evaluate(cfg, ev, now=NOW)
    cfg, ev = cloud.observe(TARGET, {}, db, {}, NOW)
    _, offline = cloud.monitor.evaluate(cfg, ev, now=NOW)
    later = NOW + timedelta(hours=1)
    db["checkedAt"] = host["observedAt"] = later.isoformat()
    db["jobs"].append(
        db["jobs"][0]
        | {
            "id": "other",
            "key": "fresh",
            "completed": later.isoformat(),
            "status": "partial",
        }
    )
    cfg, ev = cloud.observe(TARGET, host, db, {}, later)
    assert (
        "pipeline:host"
        in cloud.monitor.evaluate(cfg, ev, offline, now=later)[0]["activeIncidentIds"]
    )
    host["sources"]["svn"]["receipts"].append(
        {"jobId": "other", "partial": True, "savedCount": 5}
    )
    cfg, ev = cloud.observe(TARGET, host, db, {}, later)
    assert (
        "svn:coverage"
        in cloud.monitor.evaluate(cfg, ev, state, now=later)[0]["activeIncidentIds"]
    )


def test_zero_save_holds_are_visible_but_never_renew_freshness(monkeypatch):
    monkeypatch.setattr(cloud, "cloud_eligible_source_keys", lambda: ["svn"])
    host, db = inputs()
    host["sources"]["svn"]["receipts"].append(
        {"jobId": "zero", "savedCount": 0, "heldCount": 4820, "partial": True}
    )
    db["jobs"].append(
        db["jobs"][0]
        | {"id": "zero", "completed": NOW.isoformat(), "saved": 0, "status": "partial"}
    )
    cfg, ev = cloud.observe(TARGET, host, db, {}, NOW)
    report, _ = cloud.monitor.evaluate(cfg, ev, now=NOW)
    assert report["sources"]["svn"]["heldCount"] == 4820
    assert report["sources"]["svn"]["savedCount"] == 0
    assert (
        report["sources"]["svn"]["lastVerifiedWriteAt"]
        == report["lastPositiveSaveAt"]
        == cloud.monitor.stamp(cloud.monitor.clock(EARLIER))
    )


def test_saved_feed_is_not_stale_while_its_batch_audit_is_owed(monkeypatch):
    monkeypatch.setattr(cloud, "cloud_eligible_source_keys", lambda: ["svn"])
    host, db = inputs()
    old = (NOW - timedelta(hours=25)).isoformat()
    db["jobs"][0]["completed"] = host["sources"]["svn"]["receipts"][0]["completeAt"] = old

    def incidents(now, awaiting, *, in_progress):
        db["checkedAt"] = host["observedAt"] = now.isoformat()
        host["sources"]["svn"].update(inProgress=in_progress, awaitingAudit=awaiting)
        cfg, ev = cloud.observe(TARGET, host, db, {}, now)
        return cloud.monitor.evaluate(cfg, ev, now=now)[0]["activeIncidentIds"]

    assert "svn:coverage" not in incidents(NOW, True, in_progress=True)
    assert "svn:coverage" in incidents(NOW, True, in_progress=False)
    assert "svn:coverage" in incidents(NOW, False, in_progress=False)
    # The 03:00 UTC start plus the 20-hour grace bounds an audit that never ends.
    assert "svn:coverage" in incidents(NOW.replace(hour=23), True, in_progress=True)


def test_pending_delivery_keeps_intervening_incident(monkeypatch, tmp_path, capsys):
    host, db = inputs()
    monkeypatch.setattr(cloud, "CONFIG", tmp_path)
    monkeypatch.setattr(cloud, "STATE", tmp_path)
    monkeypatch.setattr(cloud, "cloud_eligible_source_keys", lambda: ["svn"])
    monkeypatch.setattr(cloud, "host_receipts", lambda _: host)
    monkeypatch.setattr(cloud, "database", lambda _: db)
    monkeypatch.setattr(cloud.monitor, "_live_now", lambda *_: NOW)
    (tmp_path / "monitor-target.sha256").write_text(TARGET)

    def run(*args):
        monkeypatch.setattr("sys.argv", ["check", *args])
        cloud.main()
        return json.loads(capsys.readouterr().out or "{}")

    first = run()
    host["latestFullStartAt"] = None
    assert run()["batchId"] == first["batchId"]
    host["latestFullStartAt"] = EARLIER
    run("--ack", first["batchId"])
    second = run()
    assert second["batchId"] != first["batchId"]
    assert [e["incidentId"] for e in second["events"]] == ["pipeline:launch"]


def test_authoritative_zero_inventory_is_separate_from_positive_write(monkeypatch):
    monkeypatch.setattr(cloud, "cloud_eligible_source_keys", lambda: ["svn"])
    host, db = inputs()
    db["jobs"][0]["saved"] = host["sources"]["svn"]["receipts"][0]["savedCount"] = 0
    cfg, ev = cloud.observe(TARGET, host, db, {}, NOW)
    report, _ = cloud.monitor.evaluate(cfg, ev, now=NOW)
    assert report["sources"]["svn"]["coverage"] == "fresh"
    assert report["sources"]["svn"]["lastVerifiedWriteAt"] is None
    assert "pipeline:no_positive_save" in report["activeIncidentIds"]

    # A retry can't extend the previous inventory's 24-hour coverage.
    later = NOW + timedelta(hours=23)
    db["checkedAt"] = host["observedAt"] = host["latestFullStartAt"] = later.isoformat()
    host["sources"]["svn"].update(lastAttemptAt=later.isoformat(), inProgress=True)
    cfg, ev = cloud.observe(TARGET, host, db, {}, later)
    report, state = cloud.monitor.evaluate(cfg, ev, now=later)
    assert report["sources"]["svn"]["coverage"] == "stale"
    assert "svn:coverage" in report["activeIncidentIds"]
    assert not cloud.monitor.evaluate(cfg, ev, state, now=later)[0]["events"]
