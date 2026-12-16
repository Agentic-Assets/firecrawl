"""Exercise the off-host check without invoking SSH, psql or Slack."""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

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


@pytest.mark.parametrize("added", ["cbre", "jll-investor"])
def test_approved_roster_addition_receives_its_own_database_proof(monkeypatch, added):
    monkeypatch.setattr(cloud, "monitored_source_keys", lambda: ("svn", added))
    host, db = inputs()
    receipt = host["sources"]["svn"]["receipts"][0] | {
        "jobId": "added-job", "artifactKey": "added-key",
    }
    host["sources"][added] = {"lastAttemptAt": EARLIER, "receipts": [receipt]}
    db["jobs"].append(db["jobs"][0] | {
        "slug": cloud.ingest.SOURCE_TO_BROKERAGE[added][0],
        "id": "added-job", "key": "added-key",
    })

    config, evidence = cloud.observe(TARGET, host, db, {}, NOW)

    assert set(config["sources"]) == {"svn", added}
    assert evidence["hostAvailable"] is True
    assert evidence["database"]["sources"][added]["lastVerifiedWriteAt"] == cloud.monitor.stamp(
        cloud.monitor.clock(EARLIER)
    )
    assert evidence["sources"][added]["savedCount"] == 5


@pytest.mark.parametrize("mismatch", ["missing", "extra"])
def test_host_roster_mismatch_cannot_supply_feed_evidence(monkeypatch, mismatch):
    monkeypatch.setattr(cloud, "monitored_source_keys", lambda: ("svn", "jll-investor"))
    host, db = inputs()
    if mismatch == "extra":
        host["sources"].update({"jll-investor": {"receipts": []}, "srs": {"receipts": []}})

    config, evidence = cloud.observe(TARGET, host, db, {}, NOW)
    report, _ = cloud.monitor.evaluate(config, evidence, now=NOW)

    assert set(config["sources"]) == {"svn", "jll-investor"}
    assert evidence["hostAvailable"] is False
    assert evidence["sources"] == evidence["database"]["sources"] == {}
    assert "pipeline:host" in report["activeIncidentIds"]
    assert all(row["coverage"] == "unknown" for row in report["sources"].values())


def test_probe_batch_requires_delivery_and_recovery_requires_new_write(
    monkeypatch, tmp_path, capsys
):
    host, db = inputs()
    monkeypatch.setattr(cloud, "CONFIG", tmp_path)
    monkeypatch.setattr(cloud, "STATE", tmp_path)
    monkeypatch.setattr(cloud, "monitored_source_keys", lambda: ["svn"])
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
    monkeypatch.setattr(cloud, "monitored_source_keys", lambda: ["svn"])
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
    monkeypatch.setattr(cloud, "monitored_source_keys", lambda: ["svn"])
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
    monkeypatch.setattr(cloud, "monitored_source_keys", lambda: ["svn"])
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
    monkeypatch.setattr(cloud, "monitored_source_keys", lambda: ["svn"])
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
    monkeypatch.setattr(cloud, "monitored_source_keys", lambda: ["svn"])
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
    monkeypatch.setattr(cloud, "monitored_source_keys", lambda: ["svn"])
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
    monkeypatch.setattr(cloud, "monitored_source_keys", lambda: ["svn"])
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
    monkeypatch.setattr(cloud, "monitored_source_keys", lambda: ["svn"])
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


def test_roster_addition_and_rollback_preserve_pending_delivery(monkeypatch, tmp_path, capsys):
    host, db = inputs()
    selected = ["svn"]
    host["latestFullStartAt"] = None
    monkeypatch.setattr(cloud, "STATE", tmp_path)
    monkeypatch.setattr(cloud, "monitored_source_keys", lambda: selected)
    monkeypatch.setattr(cloud, "host_receipts", lambda _: host)
    monkeypatch.setattr(cloud, "database", lambda _: db)
    monkeypatch.setattr(cloud.monitor, "_live_now", lambda *_: NOW)

    def check(ack=None):
        cloud.run_check(TARGET, ack)
        return json.loads(capsys.readouterr().out or "{}")

    first = check()
    selected.append("jll-investor")
    host["sources"]["jll-investor"] = {"lastAttemptAt": EARLIER, "receipts": []}
    expanded = check()
    assert expanded["batchId"] == first["batchId"]
    pending = tmp_path / "pending.json"
    outbox = json.loads(pending.read_text())
    assert len(outbox["batches"]) == 2
    assert "jll-investor:coverage" in outbox["state"]["incidents"]
    incidents = outbox["state"]["incidents"]
    before = pending.read_bytes()
    with monkeypatch.context() as invalid:
        invalid.setattr(cloud, "monitored_source_keys", Mock(side_effect=ValueError()))
        assert cloud.run_check(TARGET, None) == 2
        unavailable = json.loads(capsys.readouterr().out)
        assert unavailable["status"] == "unknown"
        assert unavailable["batchId"] == first["batchId"]
        assert unavailable["events"] == first["events"]
        assert pending.read_bytes() == before

    selected.remove("jll-investor")
    host["sources"].pop("jll-investor")
    rolled_back = check()
    assert rolled_back["status"] == "attention"
    assert rolled_back["retainedOutOfScopeIncidentIds"] == ["jll-investor:coverage"]
    assert rolled_back["batchId"] == first["batchId"]
    assert pending.read_bytes() == before
    with pytest.raises(ValueError, match="unexpected pending target"):
        cloud.run_check("b" * 64, None)
    assert pending.read_bytes() == before

    for batch in outbox["batches"]:
        check(batch["batchId"])
    assert not pending.exists()
    assert json.loads((tmp_path / "active.json").read_text())["incidents"] == incidents
    assert check()["retainedOutOfScopeIncidentIds"] == ["jll-investor:coverage"]


@pytest.mark.parametrize("mutation", ["target", "scope", "unknown_source", "extra", "future"])
def test_removed_incidents_keep_strict_cache_validation(monkeypatch, mutation):
    monkeypatch.setattr(cloud, "monitored_source_keys", lambda: ("svn",))
    host, db = inputs()
    config, evidence = cloud.observe(TARGET, host, db, {}, NOW)
    key = "jll-investor:coverage"
    previous = {"version": 2, "targetId": TARGET, "scope": "feeds", "incidents": {
        key: {"openedAt": EARLIER, "baselineWriteAt": None},
    }}
    if mutation == "target":
        previous["targetId"] = "b" * 64
    elif mutation == "scope":
        previous["scope"] = "pipeline"
    elif mutation == "unknown_source":
        previous["incidents"]["unknown-feed:coverage"] = previous["incidents"].pop(key)
    elif mutation == "extra":
        previous["incidents"][key]["extra"] = "untrusted"
    else:
        previous["incidents"][key]["openedAt"] = (NOW + timedelta(hours=1)).isoformat()
    with pytest.raises(ValueError):
        cloud.evaluate_monitored_roster(config, evidence, previous, now=NOW)


def test_readded_feed_needs_new_bound_evidence_to_recover_retained_incident(monkeypatch):
    selected = ["svn"]
    monkeypatch.setattr(cloud, "monitored_source_keys", lambda: selected)
    host, db = inputs()
    key = "jll-investor:coverage"
    previous = {"version": 2, "targetId": TARGET, "scope": "feeds", "incidents": {
        key: {"openedAt": NOW.isoformat(), "baselineWriteAt": None},
    }}

    config, evidence = cloud.observe(TARGET, host, db, {}, NOW)
    held, state = cloud.evaluate_monitored_roster(config, evidence, previous, now=NOW)
    assert key in held["activeIncidentIds"] and "jll-investor" not in held["sources"]
    selected.append("jll-investor")
    host["sources"]["jll-investor"] = {"lastAttemptAt": EARLIER, "receipts": []}
    config, evidence = cloud.observe(TARGET, host, db, {}, NOW)
    unresolved, state = cloud.evaluate_monitored_roster(config, evidence, state, now=NOW)
    assert key in unresolved["activeIncidentIds"]
    assert "retainedOutOfScopeIncidentIds" not in unresolved

    later = NOW + timedelta(hours=1)
    host["observedAt"] = db["checkedAt"] = later.isoformat()
    host["sources"]["jll-investor"]["receipts"] = [{
        "jobId": "recovery", "savedCount": 2, "partial": False, "completeAt": later.isoformat(),
    }]
    db["jobs"].append({
        "slug": "jll", "id": "recovery", "key": None, "saved": 2,
        "status": "completed", "completed": later.isoformat(),
    })
    config, evidence = cloud.observe(TARGET, host, db, {}, later)
    recovered, _ = cloud.evaluate_monitored_roster(config, evidence, state, now=later)
    assert key not in recovered["activeIncidentIds"]
    assert any(event["incidentId"] == key and event["kind"] == "recovered" for event in recovered["events"])
