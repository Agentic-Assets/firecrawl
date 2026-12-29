"""Pure, no-network contracts for cre_checkpoint_series.py."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import cre_checkpoint_refresh as refresh
import cre_checkpoint_series as series


def config(sources=("cbre", "jll"), **changes):
    return series.series_config(
        sources=sources,
        page_cap=400,
        concurrency=3,
        attempts_per_source=3,
        max_resume_age_hours=24.0,
        max_host_cpu_percent=90.0,
        cpu_sustain_seconds=30.0,
        cpu_sample_seconds=2.0,
        nice=10,
        **changes,
    )


def test_parse_all_uses_current_complete_registry():
    parsed = series.parse_sources("all")

    assert parsed == series.SOURCE_KEYS
    assert len(parsed) == 52
    assert parsed[0] == "cbre"
    assert "mcgraw-commercial" in parsed
    assert tuple(key for key in parsed if key != "mcgraw-commercial")[-1] == "nai-dominion"


@pytest.mark.parametrize(
    "stale_readback", [False, True], ids=["current", "prior-generation"]
)
def test_fresh_full_series_dispatches_uncapped_jll_and_requires_current_readback(
    tmp_path, monkeypatch, stale_readback
):
    from tests.test_cre_checkpoint_refresh import (
        ATTEMPT,
        freshness_generation_row,
        strict_artifact,
    )
    from tests.test_cre_preflight_validation_profile import (
        configure_checkpoint,
        declared_full,
        reduced,
    )

    prepare = refresh.prepare_sources_cohort
    validate = refresh.run_final_validation
    before = reduced()
    configure_checkpoint(monkeypatch, tmp_path, before)
    monkeypatch.setattr(refresh, "prepare_sources_cohort", prepare)
    monkeypatch.setattr(refresh, "run_final_validation", validate)
    monkeypatch.setattr(refresh, "artifact_compute_enabled", lambda: False)

    # Run the actual child CLI, source artifact admission and exact readback.
    # Stub provider access and database work.
    def gate(_run_dir, manifest, source, *_args):
        manifest["sources"][source]["gate"] = {"verdict": "ok"}

    monkeypatch.setattr(refresh, "gate_source", gate)
    monkeypatch.setattr(refresh, "dry_run_source", lambda *_a: True)
    monkeypatch.setattr(refresh, "utc_now", lambda: ATTEMPT)
    monkeypatch.setattr(series, "git_identity", refresh.git_identity)
    monkeypatch.setattr(
        series, "database_target_fingerprint", refresh.database_target_fingerprint
    )
    prior_id = "2026-07-22T120000Z-0123456789ab"
    monkeypatch.setenv("CRE_REFRESH_GENERATION", prior_id)
    monkeypatch.setenv("JLL_DETAIL_CACHE_DIR", str(tmp_path / prior_id / "cache"))
    monkeypatch.setenv("JLL_DETAIL_CACHE_MIN_CACHED_AT", "2026-07-22T12:00:00+00:00")

    def option(argv, name):
        return argv[argv.index(name) + 1]

    def command(argv, _log_path, *, env):
        if argv[0] == "bash":
            assert Path(argv[1]).name == "firecrawl_healthcheck.sh"
            return 0
        if argv[0] == "npx":
            assert {
                "--source=jll",
                "--transaction=both",
                "--page-cap=0",
                "--max-items=0",
            } <= set(argv)
            output = Path(
                next(
                    arg.removeprefix("--out=")
                    for arg in argv
                    if arg.startswith("--out=")
                )
            )
            run_dir = output.parent.parent
            assert env["CRE_REFRESH_GENERATION"] == run_dir.name != prior_id
            assert env["CRE_REQUIRE_FRESH_DETAILS"] == "1"
            assert env["JLL_DETAIL_CACHE_DIR"] == str(run_dir / "cache" / "jll-detail")
            assert (
                env["JLL_DETAIL_CACHE_MIN_CACHED_AT"]
                == env["CRE_REFRESH_STARTED_AT"]
                == ATTEMPT
            )
            report = strict_artifact(
                "jll",
                "detail_page",
                generation=run_dir.name,
                generation_started_at=ATTEMPT,
            )
        else:
            assert argv[1] == "cre_validate.py"
            assert option(argv, "--expected-db-target-sha256") == "b" * 64
            output = Path(option(argv, "--out"))
            if "--profile" in argv:
                report = before
            else:
                report = declared_full()
                report["queries"]["freshness_generations"] = [
                    freshness_generation_row(
                        source="jll",
                        generation_id=prior_id
                        if stale_readback
                        else output.parent.name,
                    )
                ]
                report["queries"]["inventory_generation_fingerprints"] = [
                    {
                        "source_key": source,
                        "row_count": "2" if source == "jll" else "0",
                        "active_row_count": "2",
                        "classified_row_count": "2",
                        "unclassified_row_count": "0",
                        "max_row_updated_at": "2026-07-29T12:01:00+00:00",
                        "max_observation_at": ATTEMPT,
                    }
                    for source in series.SOURCE_KEYS
                ]
        output.write_text(json.dumps(report), encoding="utf-8")
        return 0

    def exited(rc):
        return SimpleNamespace(pid=4321, returncode=rc, wait=lambda: rc)

    dispatched = []

    def spawn(argv, **_kwargs):
        assert "--resume" not in argv
        assert option(argv, "--page-cap") == "0"
        assert option(argv, "--transactions") == "both"
        source = option(argv, "--sources")
        dispatched.append(source)
        run_id = option(argv, "--run-id")
        assert run_id != prior_id
        child_root = Path(option(argv, "--out-root"))
        if source == "jll":
            assert Path(argv[4]).name == "cre_checkpoint_refresh.py"
            try:
                return exited(refresh.main(argv[5:]))
            except refresh.GlobalStageError as exc:
                assert stale_readback and "per-source freshness readback failed" in str(
                    exc
                )
                return exited(1)

        # The series still hands off all 52 registered sources on success.
        # Other children's terminal fixtures keep this test scoped to JLL.
        child = child_root / run_id
        child.mkdir()
        parent = json.loads((child_root.parent / "manifest.json").read_text())
        (child / "manifest.json").write_text(
            json.dumps(
                {
                    "status": series.SUCCESS_STATUS,
                    "run_id": run_id,
                    "collector_git_sha": parent["collector_git_sha"],
                    "config": series._expected_child_config(source, parent["config"]),
                }
            )
        )

        return exited(0)

    monkeypatch.setattr(refresh, "run_command", command)
    monkeypatch.setattr(series.subprocess, "Popen", spawn)
    rc = series.main(
        ["--sources", "all", "--page-cap", "0", "--out-root", str(tmp_path)]
    )
    (parent_path,) = tmp_path.glob("*/manifest.json")
    parent = json.loads(parent_path.read_text())
    checkpoint = parent["sources"]["jll"]
    child_path = parent_path.parent / checkpoint["checkpoint_run"] / "manifest.json"
    child = json.loads(child_path.read_text())
    readback = child["sources"]["jll"]["readback"]
    assert child["validation"]["readback_ok"] is not stale_readback
    assert readback["ok"] is not stale_readback

    if stale_readback:
        assert (
            readback["reason"]
            == "generation must have exactly one persisted evidence row"
        )
        assert rc == 1
        assert parent["status"] == "failed"
        assert checkpoint["state"] == "failed_global"
        assert dispatched[-1] == "jll"
    else:
        assert rc == 0
        assert parent["status"] == "complete"
        assert checkpoint["state"] == "complete"
        assert readback["generation_id"] == child["run_id"]
        assert dispatched == list(series.SOURCE_KEYS)


def test_historical_non_daum_readback_survives_admission_registry_drift(tmp_path):
    from cre_current_inventory_admission import configuration_map
    from tests.test_colliers_partial_series import mixed_child
    from tests.test_pipeline_configuration import RUN_ID, qualification_context

    run = tmp_path / RUN_ID
    child = mixed_child(run)
    sources = ["cbre", "colliers", "faris-lee", "daum-commercial"]
    admissions = configuration_map(["faris-lee"], sources, daum_verified_subset=True)
    child["config"].update(
        sources=sources,
        transactions=["sale", "lease"],
        current_inventory_admissions=admissions,
    )
    assert series.current_subset(child["config"]) is True

    admissions["faris-lee"]["buildout_registry_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="Current-inventory admission evidence"):
        series.current_subset(child["config"])

    for source in ("colliers", "cbre"):
        assert series.pipeline_source_qualified(child, source, **qualification_context(run))


def test_build_checkpoint_argv_is_serial_nice_and_cpu_guarded(tmp_path):
    argv = series.build_checkpoint_argv(
        "cbre",
        child_out_root=tmp_path / "runs",
        env_file="/private/equire.env",
        config=config(("cbre",)),
    )

    assert argv[:4] == ["/usr/bin/nice", "-n", "10", series.sys.executable]
    assert argv[argv.index("--sources") + 1] == "cbre"
    assert argv[argv.index("--source-workers") + 1] == "1"
    assert argv[argv.index("--max-host-cpu-percent") + 1] == "90.0"
    assert argv[argv.index("--cpu-sustain-seconds") + 1] == "30.0"
    assert argv[argv.index("--cpu-sample-seconds") + 1] == "2.0"
    assert argv[-2:] == ["--env-file", "/private/equire.env"]


def test_build_checkpoint_argv_resumes_exact_resource_guard_run(tmp_path):
    resume_run = tmp_path / "runs" / "2026-08-02T010000Z"
    argv = series.build_checkpoint_argv(
        "cbre",
        child_out_root=tmp_path / "runs",
        env_file=None,
        config=config(("cbre",)),
        resume_run=resume_run,
    )

    assert argv[argv.index("--resume") + 1] == str(resume_run)


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        ("RefreshError: source checkpoints remain incomplete: cbre", True),
        (
            "RefreshError: aggregate coverage gate is not established for source(s): cbre",
            True,
        ),
        ("GlobalStageError: final validation failed", False),
        (None, False),
    ],
)
def test_source_local_failure_classification(error, expected):
    assert (
        series.source_local_failure({"status": "failed", "error": error})
        is expected
    )


def test_resume_rejects_config_or_sha_drift(tmp_path):
    manifest = series.new_manifest(tmp_path, git_sha="a" * 40, config=config())
    series.save_manifest(tmp_path, manifest)

    with pytest.raises(series.SeriesError, match="different collector Git SHA"):
        series.load_resume_manifest(
            tmp_path / "manifest.json",
            git_sha="b" * 40,
            config=config(),
        )
    with pytest.raises(series.SeriesError, match="configuration differs"):
        series.load_resume_manifest(
            tmp_path / "manifest.json",
            git_sha="a" * 40,
            config=config(("cbre",)),
        )


def test_series_continues_source_local_failure_then_completes(tmp_path, monkeypatch):
    manifest = series.new_manifest(tmp_path, git_sha="a" * 40, config=config())
    processes = []
    returns = iter([1, 0])
    child_manifests = iter(
        [
            {
                "status": "failed",
                "error": "RefreshError: source checkpoints remain incomplete: cbre",
            },
            {"status": series.SUCCESS_STATUS, "error": None},
        ]
    )

    class FakeProcess:
        def __init__(self, *_args, **_kwargs):
            self.pid = 4321
            self.rc = next(returns)
            processes.append(self)

        def wait(self, timeout=None):
            return self.rc

        def poll(self):
            return self.rc

    monkeypatch.setattr(series.subprocess, "Popen", FakeProcess)

    def fake_child(_root, *, source, **_kwargs):
        return (
            tmp_path / "runs" / source / "manifest.json",
            next(child_manifests),
        )

    monkeypatch.setattr(series, "_load_child_manifest", fake_child)

    rc = series.run_series(tmp_path, manifest, env_file=None, retry_failed=False)

    assert rc == 2
    assert len(processes) == 2
    assert manifest["status"] == "complete_with_source_failures"
    assert manifest["sources"]["cbre"]["state"] == "failed_source"
    assert manifest["sources"]["jll"]["state"] == "complete"


def test_series_stops_immediately_on_resource_guard(tmp_path, monkeypatch):
    manifest = series.new_manifest(tmp_path, git_sha="a" * 40, config=config())
    starts = []

    class FakeProcess:
        pid = 4321

        def __init__(self, *_args, **_kwargs):
            starts.append(True)

        def wait(self, timeout=None):
            return 75

        def poll(self):
            return 75

    monkeypatch.setattr(series.subprocess, "Popen", FakeProcess)
    monkeypatch.setattr(
        series,
        "_load_child_manifest",
        lambda *_args, **_kwargs: (
            tmp_path / "runs" / "cbre" / "manifest.json",
            {
                "status": series.RESOURCE_GUARD_STATUS,
                "error": "host CPU guard tripped",
            },
        ),
    )

    rc = series.run_series(tmp_path, manifest, env_file=None, retry_failed=False)

    assert rc == 75
    assert len(starts) == 1
    assert manifest["status"] == "resource_guard_interrupted"
    assert manifest["sources"]["jll"]["state"] == "pending"


def test_series_resumes_exact_interrupted_child_checkpoint(tmp_path, monkeypatch):
    manifest = series.new_manifest(
        tmp_path,
        git_sha="a" * 40,
        config=config(("cbre",)),
    )
    checkpoint = manifest["sources"]["cbre"]
    checkpoint["state"] = "resource_guard_interrupted"
    checkpoint["checkpoint_run"] = "runs/2026-08-02T010000Z"
    resume_run = tmp_path / checkpoint["checkpoint_run"]
    resume_run.mkdir(parents=True)
    (resume_run / "manifest.json").write_text(
        '{"status":"supported_scope_complete","error":null}',
        encoding="utf-8",
    )
    started_argv = []

    class FakeProcess:
        pid = 4321

        def __init__(self, argv, **_kwargs):
            started_argv.append(argv)

        def wait(self, timeout=None):
            return 0

        def poll(self):
            return 0

    monkeypatch.setattr(series.subprocess, "Popen", FakeProcess)

    rc = series.run_series(tmp_path, manifest, env_file=None, retry_failed=False)

    assert rc == 0
    assert started_argv[0][started_argv[0].index("--resume") + 1] == str(
        resume_run
    )
    assert manifest["sources"]["cbre"]["state"] == "complete"


def test_reconcile_stale_running_source_binds_exact_interrupted_child(tmp_path):
    manifest = series.new_manifest(tmp_path, git_sha="a" * 40, config=config(("jll",)))
    checkpoint = manifest["sources"]["jll"]
    checkpoint["state"] = "running"
    checkpoint["attempts"] = [{"number": 1, "started_at": "2026-08-11T00:00:00+00:00"}]
    child = tmp_path / "runs" / "2026-08-11T000001Z"
    child.mkdir(parents=True)
    (child / "manifest.json").write_text(
        '{"collector_git_sha":"' + "a" * 40 + '","started_at":"2026-08-11T00:00:01+00:00","finished_at":"2026-08-11T00:00:02+00:00","status":"interrupted","error":"operator interruption","config":{"sources":["jll"]}}',
        encoding="utf-8",
    )

    series.reconcile_stale_running_sources(tmp_path, manifest)

    assert checkpoint["state"] == "interrupted"
    assert checkpoint["checkpoint_run"] == "runs/2026-08-11T000001Z"
    assert checkpoint["checkpoint_status"] == "interrupted"


def test_historical_memory_policy_reconciles_but_cannot_resume(tmp_path):
    current = config(("jll",))
    manifest = series.new_manifest(tmp_path, git_sha="a" * 40, config=current)
    historical = manifest["config"]["host_memory_guard"]
    historical.pop("continuity_gap_seconds")
    historical.pop("max_sample_gap_seconds")
    checkpoint = manifest["sources"]["jll"]
    checkpoint["state"] = "running"
    checkpoint["attempts"] = [{"number": 1, "started_at": "2026-08-11T00:00:00+00:00"}]
    child = tmp_path / "runs" / "2026-08-11T000001Z"
    child.mkdir(parents=True)
    child_manifest = {
        "collector_git_sha": "a" * 40,
        "run_id": child.name,
        "started_at": "2026-08-11T00:00:01+00:00",
        "finished_at": "2026-08-11T00:00:02+00:00",
        "status": "interrupted",
        "config": series._expected_child_config("jll", manifest["config"]),
    }
    (child / "manifest.json").write_text(json.dumps(child_manifest), encoding="utf-8")
    series.reconcile_stale_running_sources(tmp_path, manifest)
    assert checkpoint["state"] == "interrupted"
    series.save_manifest(tmp_path, manifest)
    with pytest.raises(series.SeriesError, match="configuration differs"):
        series.load_resume_manifest(tmp_path / "manifest.json", git_sha="a" * 40,
                                    config=config(("jll",)))


def test_reconcile_stale_running_source_refuses_ambiguous_children(tmp_path):
    manifest = series.new_manifest(tmp_path, git_sha="a" * 40, config=config(("jll",)))
    checkpoint = manifest["sources"]["jll"]
    checkpoint["state"] = "running"
    checkpoint["attempts"] = [{"number": 1, "started_at": "2026-08-11T00:00:00+00:00"}]
    for suffix in ("01", "02"):
        child = tmp_path / "runs" / suffix
        child.mkdir(parents=True)
        (child / "manifest.json").write_text(
            '{"collector_git_sha":"' + "a" * 40 + '","started_at":"2026-08-11T00:00:01+00:00","status":"interrupted","config":{"sources":["jll"]}}',
            encoding="utf-8",
        )

    with pytest.raises(series.SeriesError, match="exactly one terminal child"):
        series.reconcile_stale_running_sources(tmp_path, manifest)
    assert checkpoint["state"] == "running"


@pytest.mark.parametrize("case", ["local", "bad_evidence", "unsettled"])
def test_serial_series_pyramid_guard_only_continues_after_bound_settlement(tmp_path, monkeypatch, case):
    import cre_checkpoint_refresh as refresh
    import cre_pyramid_rollback_result as outcome

    target = {"algorithm": "sha256", "value": "d" * 64}
    manifest = series.new_manifest(tmp_path, git_sha="a" * 40,
                                   config=config(("pyramid-brokerage", "jll")), database_target=target)
    started = []
    returns = iter([refresh.PYRAMID_GUARD_SETTLED_EXIT, 0])
    child_manifests = iter([
        {"status": "failed", "serial_guard_holds": ["pyramid-brokerage"],
         "preflight": {"database_target": target}},
        {"status": series.SUCCESS_STATUS, "error": None},
    ])
    class FakeProcess:
        def __init__(self, *_args, **_kwargs):
            self.pid = 4321
            self.rc = next(returns)
            started.append(self)
        def wait(self, timeout=None):
            return self.rc
        def poll(self):
            return self.rc
    monkeypatch.setattr(series.subprocess, "Popen", FakeProcess)
    monkeypatch.setattr(series, "_load_child_manifest", lambda root, **kwargs: (root / "child" / "manifest.json", next(child_manifests)))
    monkeypatch.setattr(outcome, "verified_rollback", lambda *a: case != "bad_evidence")
    def settlement(*args):
        if case == "unsettled":
            raise refresh.ProcessCleanupUnknown("unknown")
    monkeypatch.setattr(refresh, "_require_completed_group_settlement", settlement)
    rc = series.run_series(tmp_path, manifest, env_file=None, retry_failed=False)
    if case == "local":
        assert rc == 2 and len(started) == 2
        assert manifest["status"] == "complete_with_source_failures"
        assert manifest["sources"]["pyramid-brokerage"]["state"] == "failed_source"
        assert manifest["sources"]["jll"]["state"] == "complete"
    else:
        assert rc == 1 and len(started) == 1
        assert manifest["status"] == "failed"
        assert manifest["sources"]["pyramid-brokerage"]["state"] == "failed_global"


def test_foreign_source_cannot_use_pyramid_settled_exit_as_local(tmp_path, monkeypatch):
    import cre_checkpoint_refresh as refresh

    target = {"algorithm": "sha256", "value": "d" * 64}
    manifest = series.new_manifest(tmp_path, git_sha="a" * 40,
                                   config=config(("cbre", "jll")), database_target=target)
    class FakeProcess:
        pid = 4321
        def __init__(self, *_args, **_kwargs):
            pass
        def wait(self, timeout=None):
            return refresh.PYRAMID_GUARD_SETTLED_EXIT
        def poll(self):
            return refresh.PYRAMID_GUARD_SETTLED_EXIT
    child = {"status": "failed", "error": "RefreshError: source checkpoints remain incomplete: cbre",
             "serial_guard_holds": ["cbre"], "preflight": {"database_target": target}}
    monkeypatch.setattr(series.subprocess, "Popen", FakeProcess)
    monkeypatch.setattr(series, "_load_child_manifest", lambda root, **kwargs: (root / "child" / "manifest.json", child))
    monkeypatch.setattr(refresh, "_require_completed_group_settlement", lambda *a: None)
    assert series.run_series(tmp_path, manifest, env_file=None, retry_failed=False) == 1
    assert manifest["sources"]["cbre"]["state"] == "failed_global"
    assert manifest["sources"]["jll"]["state"] == "pending"


@pytest.mark.parametrize("case", ["local", "bad_evidence", "unsettled"])
def test_serial_series_transwestern_guard_only_continues_after_bound_settlement(tmp_path, monkeypatch, case):
    import cre_checkpoint_refresh as refresh
    import cre_pyramid_rollback_result as outcome

    target = {"algorithm": "sha256", "value": "d" * 64}
    manifest = series.new_manifest(tmp_path, git_sha="a" * 40,
                                   config=config(("transwestern", "jll")), database_target=target)
    started = []
    returns = iter([refresh.PYRAMID_GUARD_SETTLED_EXIT, 0])
    child_manifests = iter([
        {"status": "failed", "serial_guard_holds": ["transwestern"],
         "preflight": {"database_target": target}},
        {"status": series.SUCCESS_STATUS, "error": None},
    ])
    class FakeProcess:
        def __init__(self, *_args, **_kwargs):
            self.pid = 4321
            self.rc = next(returns)
            started.append(self)
        def wait(self, timeout=None):
            return self.rc
        def poll(self):
            return self.rc
    monkeypatch.setattr(series.subprocess, "Popen", FakeProcess)
    monkeypatch.setattr(series, "_load_child_manifest", lambda root, **kwargs: (root / "child" / "manifest.json", next(child_manifests)))
    monkeypatch.setattr(outcome, "verified_rollback", lambda *a: case != "bad_evidence")
    def settlement(*args):
        if case == "unsettled":
            raise refresh.ProcessCleanupUnknown("unknown")
    monkeypatch.setattr(refresh, "_require_completed_group_settlement", settlement)
    rc = series.run_series(tmp_path, manifest, env_file=None, retry_failed=False)
    if case == "local":
        assert rc == 2 and len(started) == 2
        assert manifest["status"] == "complete_with_source_failures"
        assert manifest["sources"]["transwestern"]["state"] == "failed_source"
        assert manifest["sources"]["jll"]["state"] == "complete"
    else:
        assert rc == 1 and len(started) == 1
        assert manifest["status"] == "failed"
        assert manifest["sources"]["transwestern"]["state"] == "failed_global"


@pytest.mark.parametrize("case", ["local", "bad_evidence", "unsettled"])
def test_serial_series_jll_guard_only_continues_after_bound_settlement(tmp_path, monkeypatch, case):
    import cre_checkpoint_refresh as refresh
    import cre_pyramid_rollback_result as outcome

    target = {"algorithm": "sha256", "value": "d" * 64}
    manifest = series.new_manifest(tmp_path, git_sha="a" * 40,
                                   config=config(("jll", "svn")), database_target=target)
    started = []
    returns = iter([refresh.PYRAMID_GUARD_SETTLED_EXIT, 0])
    child_manifests = iter([
        {"status": "failed", "serial_guard_holds": ["jll"],
         "preflight": {"database_target": target}},
        {"status": series.SUCCESS_STATUS, "error": None},
    ])
    class FakeProcess:
        def __init__(self, *_args, **_kwargs):
            self.pid = 4321
            self.rc = next(returns)
            started.append(self)
        def wait(self, timeout=None):
            return self.rc
        def poll(self):
            return self.rc
    monkeypatch.setattr(series.subprocess, "Popen", FakeProcess)
    monkeypatch.setattr(series, "_load_child_manifest", lambda root, **kwargs: (root / "child" / "manifest.json", next(child_manifests)))
    monkeypatch.setattr(outcome, "verified_rollback", lambda *a: case != "bad_evidence")
    def settlement(*args):
        if case == "unsettled":
            raise refresh.ProcessCleanupUnknown("unknown")
    monkeypatch.setattr(refresh, "_require_completed_group_settlement", settlement)
    rc = series.run_series(tmp_path, manifest, env_file=None, retry_failed=False)
    if case == "local":
        assert rc == 2 and len(started) == 2
        assert manifest["status"] == "complete_with_source_failures"
        assert manifest["sources"]["jll"]["state"] == "failed_source"
        assert manifest["sources"]["svn"]["state"] == "complete"
    else:
        assert rc == 1 and len(started) == 1
        assert manifest["status"] == "failed"
        assert manifest["sources"]["jll"]["state"] == "failed_global"


def test_unlimited_page_cap_serializes_and_forwards_as_zero(tmp_path):
    settings = config(("cbre",))
    settings["page_cap"] = 0
    decoded = json.loads(json.dumps(settings))
    assert decoded["page_cap"] == 0
    argv = series.build_checkpoint_argv(
        "cbre", child_out_root=tmp_path / "runs", env_file=None, config=decoded
    )
    assert argv[argv.index("--page-cap") + 1] == "0"
    assert series._expected_child_config("cbre", decoded)["page_cap"] == 0


def test_windows_series_and_child_bind_same_advisory_cpu_policy(monkeypatch):
    import cre_checkpoint_refresh as refresh
    monkeypatch.setattr(refresh, "windows_wsl", lambda: True)
    settings = config(("cbre",))
    child = series._expected_child_config("cbre", settings)
    assert settings["host_cpu_guard"]["action"] == "diagnostic_only"
    assert child["host_cpu_guard"]["action"] == "diagnostic_only"
    assert child["host_cpu_guard"]["telemetry_failure_action"] == "diagnostic_only"


def test_historical_series_still_expects_guarded_child():
    settings = config(("cbre",))
    settings["host_cpu_guard"].pop("action", None)
    settings["host_cpu_guard"].pop("telemetry_failure_action", None)
    child = series._expected_child_config("cbre", settings)
    assert child["host_cpu_guard"]["action"] == "interrupt_and_checkpoint"


def test_non_wsl_series_preserves_historical_cpu_config_shape(monkeypatch):
    import cre_checkpoint_refresh as refresh
    monkeypatch.setattr(refresh, "windows_wsl", lambda: False)
    settings = config(("cbre",))
    assert set(settings["host_cpu_guard"]) == {
        "max_host_cpu_percent", "sustain_seconds", "sample_seconds"
    }
    child = series._expected_child_config("cbre", settings)
    assert child["host_cpu_guard"]["action"] == "interrupt_and_checkpoint"
    assert child["host_cpu_guard"]["telemetry_failure_action"] == "interrupt_and_checkpoint"


@pytest.mark.parametrize("case", ["local", "bad_evidence", "unsettled"])
def test_serial_settled_atomic_failure_continues_only_with_bound_evidence(tmp_path, monkeypatch, case):
    import cre_checkpoint_refresh as refresh
    import recovery.atomic_ingest_rollback as atomic

    target = {"algorithm": "sha256", "value": "d" * 64}
    manifest = series.new_manifest(tmp_path, git_sha="a" * 40,
                                   config=config(("daum-commercial", "cbre")), database_target=target)
    started = []
    returns = iter([refresh.PYRAMID_GUARD_SETTLED_EXIT, 0])
    children = iter([
        {"status": "failed", "serial_guard_holds": ["daum-commercial"], "preflight": {"database_target": target}},
        {"status": series.SUCCESS_STATUS, "error": None},
    ])
    class FakeProcess:
        def __init__(self, *_args, **_kwargs):
            self.pid = 4321
            self.rc = next(returns)
            started.append(self)
        def wait(self, timeout=None): return self.rc
        def poll(self): return self.rc
    monkeypatch.setattr(series.subprocess, "Popen", FakeProcess)
    monkeypatch.setattr(series, "_load_child_manifest", lambda root, **kw: (root / "child" / "manifest.json", next(children)))
    monkeypatch.setattr(atomic, "verified_rollback", lambda *a: case != "bad_evidence")
    def settle(*args):
        if case == "unsettled": raise refresh.ProcessCleanupUnknown("unknown")
    monkeypatch.setattr(refresh, "_require_completed_group_settlement", settle)
    rc = series.run_series(tmp_path, manifest, env_file=None, retry_failed=False)
    if case == "local":
        assert rc == 2 and len(started) == 2
        assert manifest["status"] == "complete_with_source_failures"
        assert manifest["sources"]["daum-commercial"]["state"] == "failed_source"
        assert manifest["sources"]["cbre"]["state"] == "complete"
    else:
        assert rc == 1 and len(started) == 1
        assert manifest["sources"]["daum-commercial"]["state"] == "failed_global"


@pytest.mark.parametrize("admit", [False, True])
def test_foundry_first_seen_switch_reaches_only_the_foundry_child(tmp_path, admit):
    sources = ("cbre", "foundry-commercial")
    cfg = config(sources, **({"admit_foundry_first_seen": True} if admit else {}))
    for source in sources:
        wanted = admit and source == "foundry-commercial"
        argv = series.build_checkpoint_argv(source, child_out_root=tmp_path, env_file=None, config=cfg)
        assert ("--admit-foundry-first-seen" in argv) is wanted
        expected = series._expected_child_config(source, cfg)
        assert ("admit_foundry_first_seen" in expected) is wanted
        manifest = refresh.new_manifest(
            tmp_path / source, git_sha="a" * 40, git_dirty=False, sources=(source,), page_cap=400, concurrency=3,
            admit_foundry_first_seen=wanted,
        )
        assert ("admit_foundry_first_seen" in manifest["config"]) is wanted
        path = tmp_path / source / "manifest.json"
        refresh.atomic_write_json(path, manifest)
        resume = dict(git_sha="a" * 40, sources=(source,), page_cap=400, concurrency=3)
        refresh.load_resume_manifest(path, **resume, admit_foundry_first_seen=wanted)
        if source == "foundry-commercial":
            with pytest.raises(refresh.RefreshError):
                refresh.load_resume_manifest(path, **resume, admit_foundry_first_seen=not wanted)
