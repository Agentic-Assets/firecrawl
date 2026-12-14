"""Offline status fixtures with the current checkpoint and telemetry contracts."""

import json
import os
from datetime import datetime, timedelta, timezone

import cre_checkpoint_series as series
import cre_series_status as status
import pytest
from reporting.series_activity import MAX_ACTIVITY_BYTES
from test_pipeline_configuration import config


def write_json(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")


def write_jsonl(path, *rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


@pytest.fixture
def active_pipeline(tmp_path):
    now = datetime.now(timezone.utc)
    started = now - timedelta(seconds=30)
    sources = ["transwestern", "matthews", "jll", "cbre"]
    settings = config(pipeline=True, sources=sources, source_workers=3)
    directory = tmp_path / "series"
    run = directory / "runs" / started.strftime("%Y-%m-%dT%H%M%SZ")
    (run / "logs").mkdir(parents=True)
    (run / "matthews-partial").mkdir()
    relative_run = str(run.relative_to(directory))
    manifest = series.new_manifest(directory, git_sha="a" * 40, config=settings)
    manifest.update(started_at=started.isoformat(), updated_at=started.isoformat())
    for row in manifest["sources"].values():
        row.update(
            state="running",
            checkpoint_run=relative_run,
            attempts=[
                {
                    "number": 1,
                    "started_at": (started + timedelta(seconds=1)).isoformat(),
                    "checkpoint_run": relative_run,
                    "finished_at": None,
                    "rc": None,
                }
            ],
        )
    child = {
        "schema_version": 2,
        "collector_git_sha": manifest["collector_git_sha"],
        "run_id": run.name,
        "started_at": (started + timedelta(seconds=2)).isoformat(),
        "status": "running",
        "finished_at": None,
        "config": series._expected_child_config(",".join(sources), settings),
        "preflight": {"database_target": manifest.get("database_target")},
        "sources": {},
    }
    for source in sources:
        child["sources"][source] = {
            "state": "collecting",
            "attempts": [
                {
                    "number": 1,
                    "started_at": (started + timedelta(seconds=3)).isoformat(),
                    "finished_at": None,
                    "rc": None,
                    "log": f"logs/{source}-collect-attempt-1.log",
                }
            ],
        }
    child["sources"]["cbre"]["pipeline_stage"] = "validating"
    child["sources"]["matthews"]["attempts"][0]["matthews_partial"] = {
        "path": "matthews-partial/attempt-1.jsonl",
        "state": "pending",
    }
    observed_at = (now - timedelta(seconds=4)).isoformat()
    write_jsonl(
        run / "resource-usage.jsonl",
        {
            "schema_version": 1,
            "kind": "cre_resource_usage",
            "run_id": run.name,
            "observed_at": observed_at,
            "host": {"cpu_percent": 30, "memory_available_bytes": 6 * 1024**3},
            "context": {"private": "private capture detail"},
        },
    )
    (run / "logs/transwestern-collect-attempt-1.log").write_text(
        "private capture detail\n"
        "  transwestern/sale: detail enriched 200/534\n"
        "  transwestern/sale: detail enriched 534/534\n"
        "  transwestern/lease: detail enriched 39/1120\n"
        "  others/lease: detail enriched 100/200\n"
        "  transwestern/lease: detail enriched 100/10\n"
        "  transwestern/lease: detail enriched 400/1120",
        encoding="utf-8",
    )
    write_jsonl(
        run / "matthews-partial/attempt-1.jsonl",
        {
            "schema": "matthews-partial-pages/v1",
            "sourceKey": "matthews",
            "generation": run.name,
            "attempt": 1,
        },
        *(
            {
                "kind": "matthews_detail_outcome",
                "transaction": transaction,
                "observedAt": observed_at,
                "pass": 1,
                "page": 0,
                "documents": [{"private": "private capture detail"}],
            }
            for transaction in ("sale", "lease")
        ),
    )
    write_json(directory / "manifest.json", manifest)
    write_json(run / "manifest.json", child)
    return directory, run, manifest, child, now


def snapshot(active_pipeline):
    directory, _, _, _, now = active_pipeline
    path = directory / "manifest.json"
    return status.build_snapshot(status.load_manifest(path), path, now=now)


def activity(active_pipeline):
    progress = snapshot(active_pipeline)["pipeline_progress"]
    return progress.get("active_collection") if progress else None


def test_names_active_sources_and_shows_counts_without_crediting_completion(
    active_pipeline, capsys
):
    directory, run, _, _, _ = active_pipeline
    partial = run / "matthews-partial/attempt-1.jsonl"
    with partial.open("ab") as handle:
        handle.write(b'{"unfinished":')
    result = snapshot(active_pipeline)
    progress = result["pipeline_progress"]
    assert progress["fetching"] == 3
    assert progress["validating"] == 1
    assert progress["verified"] == result["complete"] == result["handled"] == 0
    rows = progress["active_collection"]["fetching_sources"]
    assert rows == [
        {
            "source": "transwestern",
            "attempt": 1,
            "detail_passes": {
                "sale": {"completed": 534, "total": 534},
                "lease": {"completed": 39, "total": 1120},
            },
        },
        {"source": "matthews", "attempt": 1, "observation_records": 2},
        {"source": "jll", "attempt": 1},
    ]
    assert "private capture detail" not in json.dumps(result)
    rendered = status.render(result, color=False)
    assert "0/4 qualified by audit/readback" in rendered
    assert "sale detail 534/534 / lease detail 39/1,120" in rendered
    assert "matthews (attempt 1)    2 partial observation records" in rendered
    assert "Fetching               jll (attempt 1)" in rendered
    assert "Recent host samples    CPU 30.0% / available memory 6.00 GiB" in rendered
    assert "private capture detail" not in rendered

    assert status.main([str(directory), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["pipeline_progress"] == progress


@pytest.mark.parametrize(
    "drift",
    [
        "next-attempt",
        "wrong-log",
        "stale-mtime",
        "file-link",
        "log-dir-link",
        "oversized",
    ],
)
def test_rejects_unbound_transwestern_log_but_keeps_fetching_row(
    active_pipeline, drift
):
    _, run, _, child, now = active_pipeline
    log = run / "logs/transwestern-collect-attempt-1.log"
    attempt = child["sources"]["transwestern"]["attempts"][0]
    if drift == "next-attempt":
        child["sources"]["transwestern"]["attempts"].append(
            dict(attempt, number=2, log="logs/transwestern-collect-attempt-2.log")
        )
    elif drift == "wrong-log":
        attempt["log"] = "logs/jll-collect-attempt-1.log"
        log.rename(run / attempt["log"])
    elif drift == "stale-mtime":
        stale = (now - timedelta(minutes=2)).timestamp()
        os.utime(log, (stale, stale))
    elif drift == "file-link":
        target = log.with_name("alternate.log")
        log.rename(target)
        log.symlink_to(target)
    elif drift == "log-dir-link":
        target = run / "alternate-logs"
        log.parent.rename(target)
        log.parent.symlink_to(target)
    elif drift == "oversized":
        with log.open("ab") as handle:
            handle.truncate(MAX_ACTIVITY_BYTES + 1)
    write_json(run / "manifest.json", child)
    rows = activity(active_pipeline)["fetching_sources"]
    assert rows[0] == {
        "source": "transwestern",
        "attempt": 2 if drift == "next-attempt" else 1,
    }
    assert rows[1]["observation_records"] == 2


@pytest.mark.parametrize(
    "drift",
    ["wrong-run", "wrong-attempt", "old-clock", "malformed", "file-link", "oversized"],
)
def test_rejects_unbound_matthews_observations_but_keeps_fetching_row(
    active_pipeline, drift
):
    _, run, _, _, now = active_pipeline
    partial = run / "matthews-partial/attempt-1.jsonl"
    header, *rows = [json.loads(line) for line in partial.read_bytes().splitlines()]
    if drift == "wrong-run":
        header["generation"] = "previous"
    elif drift == "wrong-attempt":
        header["attempt"] = True
    elif drift == "old-clock":
        rows[0]["observedAt"] = (now - timedelta(minutes=2)).isoformat()
    write_jsonl(partial, header, *rows)
    if drift == "malformed":
        with partial.open("ab") as handle:
            handle.write(b"{invalid}\n")
    elif drift == "file-link":
        target = partial.with_name("alternate.jsonl")
        partial.rename(target)
        partial.symlink_to(target)
    elif drift == "oversized":
        with partial.open("ab") as handle:
            handle.truncate(MAX_ACTIVITY_BYTES + 1)
    rows = activity(active_pipeline)["fetching_sources"]
    assert rows[1] == {"source": "matthews", "attempt": 1}


def test_host_guard_samples_are_used_only_when_recent_and_numerical(active_pipeline):
    _, run, _, _, now = active_pipeline
    cpu = run / "logs/host-cpu-guard.jsonl"
    memory = run / "logs/host-memory-guard.jsonl"
    guard_at = (now - timedelta(seconds=2)).isoformat()
    write_jsonl(
        cpu,
        {"observed_at": guard_at, "state": "healthy", "host_cpu_percent": 43},
    )
    write_jsonl(
        memory,
        {
            "schema_version": 1,
            "kind": "cre_host_memory_guard",
            "observed_at": guard_at,
            "linux_memory_sample": {"host": {"memory_available_bytes": 2 * 1024**3}},
        },
    )
    resources = activity(active_pipeline)["host_resources"]
    assert resources == {
        "cpu_percent": {"value": 43, "observed_at": guard_at},
        "memory_available_bytes": {"value": 2 * 1024**3, "observed_at": guard_at},
    }

    usage = run / "resource-usage.jsonl"
    old = json.loads(usage.read_bytes())
    old["run_id"] = "wrong-run"
    write_jsonl(usage, old)
    write_jsonl(
        cpu,
        {"observed_at": guard_at, "host_cpu_percent": 101},
    )
    old = json.loads(memory.read_bytes())
    old["observed_at"] = (now - timedelta(minutes=2)).isoformat()
    write_jsonl(memory, old)
    assert activity(active_pipeline)["host_resources"] == {}


@pytest.mark.parametrize(
    "drift", ["old-owner", "different-owner", "settled", "symlink"]
)
def test_stale_or_unsafe_pipeline_owner_has_no_activity(active_pipeline, drift):
    directory, run, parent, child, now = active_pipeline
    if drift == "old-owner":
        child["started_at"] = (now - timedelta(hours=1)).isoformat()
        write_json(run / "manifest.json", child)
    elif drift == "different-owner":
        for row in parent["sources"].values():
            row["attempts"][-1]["checkpoint_run"] = "runs/old"
        write_json(directory / "manifest.json", parent)
    elif drift == "settled":
        child.update(status="failed", finished_at=now.isoformat())
        write_json(run / "manifest.json", child)
    elif drift == "symlink":
        alternate = directory / "alternate-runs"
        run.parent.rename(alternate)
        run.parent.symlink_to(alternate)
    assert activity(active_pipeline) is None


def test_current_owner_with_no_fetching_still_shows_host_resources(active_pipeline):
    _, run, _, child, _ = active_pipeline
    for row in child["sources"].values():
        row["pipeline_stage"] = "validating"
    write_json(run / "manifest.json", child)

    collection = activity(active_pipeline)
    assert collection["fetching_sources"] == []
    assert collection["host_resources"]["cpu_percent"]["value"] == 30


def test_watch_prints_current_rows_and_uses_same_read_only_snapshot(
    active_pipeline, capsys, monkeypatch
):
    directory, _, _, _, _ = active_pipeline

    def stop_after_snapshot(_):
        raise KeyboardInterrupt

    monkeypatch.setattr(status.time, "sleep", stop_after_snapshot)
    assert status.main([str(directory), "--watch", "0.5", "--no-color"]) == 0
    output = capsys.readouterr().out
    assert "Fetching               transwestern (attempt 1)" in output
    assert "0/4 qualified by audit/readback" in output


@pytest.mark.parametrize(
    "drift", ["none", "next-attempt", "stale-mtime", "unterminated", "unbound-owner"]
)
def test_serial_detail_pass_requires_current_attempt_and_complete_counter(
    active_pipeline, drift
):
    directory, run, parent, child, now = active_pipeline
    source = "transwestern"
    parent["sources"] = {source: parent["sources"][source]}
    parent["config"] = {"sources": [source]}
    child["sources"] = {source: child["sources"][source]}
    attempts = child["sources"][source]["attempts"]
    log = run / attempts[0]["log"]
    if drift == "next-attempt":
        attempts[0]["finished_at"] = attempts[0]["started_at"]
        attempts.append(
            dict(
                attempts[0],
                number=2,
                finished_at=None,
                log="logs/transwestern-collect-attempt-2.log",
            )
        )
    elif drift == "stale-mtime":
        stale = (now - timedelta(minutes=2)).timestamp()
        os.utime(log, (stale, stale))
    elif drift == "unterminated":
        log.write_text("  transwestern/sale: detail enriched 534/534", encoding="utf-8")
    elif drift == "unbound-owner":
        parent["sources"][source]["attempts"][-1]["checkpoint_run"] = "runs/old"
    write_json(directory / "manifest.json", parent)
    write_json(run / "manifest.json", child)

    result = snapshot(active_pipeline)
    assert result["pipeline_progress"] is None
    rendered = status.render(result, color=False)
    assert "Reported detail pass" not in rendered
    if drift == "none":
        assert result["child_progress"]["detail_pass"] == {
            "transaction": "lease",
            "completed": 39,
            "total": 1120,
            "attempt": 1,
        }
        assert "sale detail 534/534 / lease detail 39/1,120" in rendered
        assert "lease detail 400/" not in rendered
    else:
        assert result["child_progress"]["detail_pass"] is None
        assert "534/534" not in rendered


def test_completed_row_appended_after_snapshot_does_not_hide_previous_rows(
    active_pipeline,
):
    _, run, _, _, now = active_pipeline
    partial = run / "matthews-partial/attempt-1.jsonl"
    row = json.loads(partial.read_bytes().splitlines()[-1])
    row["observedAt"] = (now + timedelta(milliseconds=20)).isoformat()
    with partial.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")

    assert activity(active_pipeline)["fetching_sources"][1]["observation_records"] == 2


@pytest.mark.parametrize(
    "field,value", [("pass", None), ("page", None), ("pass", 1.0), ("page", False)]
)
def test_rejects_valid_json_with_invalid_matthews_envelope(
    active_pipeline, field, value
):
    _, run, _, _, _ = active_pipeline
    partial = run / "matthews-partial/attempt-1.jsonl"
    header, row, peer = [json.loads(line) for line in partial.read_bytes().splitlines()]
    if value is None:
        del row[field]
    else:
        row[field] = value
    write_jsonl(partial, header, row, peer)

    assert activity(active_pipeline)["fetching_sources"][1] == {
        "source": "matthews",
        "attempt": 1,
    }


def test_uses_latest_eligible_host_sample_independently_per_metric(active_pipeline):
    _, run, _, _, now = active_pipeline
    journal = run / "resource-usage.jsonl"
    initial = json.loads(journal.read_bytes())
    latest = (now - timedelta(milliseconds=200)).isoformat()
    write_jsonl(
        journal,
        initial,
        dict(initial, observed_at=latest, host={"memory_available_bytes": 5 * 1024**3}),
        dict(
            initial,
            observed_at=(now + timedelta(milliseconds=20)).isoformat(),
            host={"cpu_percent": 95, "memory_available_bytes": 1024},
        ),
    )

    assert activity(active_pipeline)["host_resources"] == {
        "cpu_percent": {"value": 30, "observed_at": initial["observed_at"]},
        "memory_available_bytes": {"value": 5 * 1024**3, "observed_at": latest},
    }


def test_rejects_explicit_series_through_symlinked_ancestor(active_pipeline, capsys):
    directory, _, _, _, _ = active_pipeline
    ancestor = directory.parent / "ancestor-link"
    ancestor.symlink_to(directory.parent, target_is_directory=True)
    via_link = ancestor / directory.name
    assert not via_link.is_symlink()
    assert (via_link / "manifest.json").is_file()

    with pytest.raises(OSError):
        status.load_manifest(via_link / "manifest.json")
    assert status.main([str(via_link), "--json"]) == 2
    assert capsys.readouterr().out == ""


def test_cli_pins_series_directory_across_parent_and_child_reads(
    active_pipeline, capsys, monkeypatch
):
    directory, _, _, _, _ = active_pipeline
    load = status.load_manifest

    def load_and_swap(path, *, series_fd=None):
        parent = load(path, series_fd=series_fd)
        directory.rename(directory.with_name("original-series"))
        directory.mkdir()
        return parent

    monkeypatch.setattr(status, "load_manifest", load_and_swap)
    assert status.main([str(directory), "--json"]) == 0
    progress = json.loads(capsys.readouterr().out)["pipeline_progress"]
    assert progress["fetching"] == 3
    assert (
        progress["active_collection"]["fetching_sources"][0]["source"] == "transwestern"
    )


def test_small_current_counter_replaces_large_capture_reads(active_pipeline, monkeypatch):
    from reporting import series_activity

    _, run, _, _, now = active_pipeline
    partial = run / "matthews-partial/attempt-1.jsonl"
    with partial.open("ab") as handle:
        handle.truncate(MAX_ACTIVITY_BYTES + 1)
    original = series_activity.read_local_file

    def bounded(root, relative, **options):
        assert relative.name != partial.name
        return original(root, relative, **options)

    monkeypatch.setattr(series_activity, "read_local_file", bounded)
    path = partial.with_name(partial.name + ".progress")
    record = {"schema": "partial-progress/v1", "generation": run.name, "attempt": 1,
              "sourceKey": "matthews", "observedAt": now.isoformat(), "observationRecords": 4822}
    write_json(path, record)
    assert activity(active_pipeline)["fetching_sources"][1]["observation_records"] == 4822
    record["observationRecords"] = 866  # two verified aliases have no spool entry
    record["detail"] = {"transaction": "lease", "completed": 868, "total": 868}
    write_json(path, record)
    assert "lease detail 868/868" in status.render(snapshot(active_pipeline), color=False)
    for change in ({"detail": {"transaction": "sale", "completed": 21, "total": 20}},
                   {"generation": "old"}, {"attempt": True}, {"sourceKey": "cbre"},
                   {"observationRecords": False}, {"observationRecords": -1},
                   {"observedAt": (now - timedelta(minutes=2)).isoformat()},
                   {"observedAt": (now + timedelta(seconds=1)).isoformat()}):
        write_json(path, record | change)
        assert activity(active_pipeline)["fetching_sources"][1] == {"source": "matthews", "attempt": 1}
    path.write_text("{")
    assert "observation_records" not in activity(active_pipeline)["fetching_sources"][1]
