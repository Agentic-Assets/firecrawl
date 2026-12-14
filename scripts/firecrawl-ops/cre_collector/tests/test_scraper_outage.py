"""Exercise real checkpoint startup and the series decision with isolated I/O."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

import cre_checkpoint_refresh as refresh
import cre_checkpoint_series as series
from scheduling.source_holds import settled_dependency_hold, verified_serial_refusal
from tests.test_cre_checkpoint_abrupt_owner import configure_main
from tests.test_cre_checkpoint_series import config
from tests.test_source_dependencies import receipt

TARGET = {"algorithm": "sha256", "value": "a" * 64}


def failed_child(monkeypatch, tmp_path):
    argv = configure_main(monkeypatch, tmp_path)

    def outage(command, *_args, **_kwargs):
        assert Path(command[1]).name == "firecrawl_healthcheck.sh"
        return 1

    monkeypatch.setattr(refresh, "run_command", outage)
    assert refresh.main(argv) == refresh.STACK_UNAVAILABLE_SETTLED_EXIT
    return json.loads(next((tmp_path / "runs").glob("*/manifest.json")).read_text())


@pytest.mark.parametrize(
    "case", ["settled", "wrong_target", "unsettled", "attempted", "invalid_rc"]
)
def test_serial_series_can_continue_after_prewrite_refusal(tmp_path, monkeypatch, case):
    child = failed_child(monkeypatch, tmp_path)
    assert not verified_serial_refusal(
        refresh.STACK_UNAVAILABLE_SETTLED_EXIT,
        "cbre",
        tmp_path,
        child,
        TARGET,
        fresh=False,
    )
    if case == "wrong_target":
        child["preflight"]["database_target"] = None
    if case == "attempted":
        child["sources"]["cbre"]["attempts"].append({"rc": 0})
    if case == "invalid_rc":
        child["preflight"]["healthcheck_rc"] = True

    parent = series.new_manifest(
        tmp_path,
        git_sha="b" * 40,
        config=config(("cbre", "matthews")),
        database_target=TARGET,
    )
    launched = []

    def start(argv, *args, **kwargs):
        source = argv[argv.index("--sources") + 1]
        launched.append(source)
        rc = refresh.STACK_UNAVAILABLE_SETTLED_EXIT if source == "cbre" else 0
        return Mock(pid=4321, returncode=rc, wait=Mock(return_value=rc))

    def load(root, *, source, **kwargs):
        result = (
            child
            if source == "cbre"
            else {"status": series.SUCCESS_STATUS, "error": None}
        )
        return root / source / "manifest.json", result

    monkeypatch.setattr(series.subprocess, "Popen", start)
    monkeypatch.setattr(series, "_load_child_manifest", load)
    settle = Mock(
        side_effect=refresh.ProcessCleanupUnknown("unknown")
        if case == "unsettled"
        else None
    )
    monkeypatch.setattr(refresh, "_require_completed_group_settlement", settle)
    rc = series.run_series(tmp_path, parent, env_file=None, retry_failed=False)
    settle.assert_called_once()
    if case == "settled":
        assert launched == ["cbre", "matthews"]
        assert parent["sources"]["cbre"]["state"] == "failed_source"
        assert parent["sources"]["matthews"]["state"] == "complete"
        assert rc == 2 and parent["status"] == "complete_with_source_failures"
    else:
        assert launched == ["cbre"]
        assert rc == 1 and parent["sources"]["cbre"]["state"] == "failed_global"


def test_direct_checkpoint_reaches_validation_without_scraper(tmp_path, monkeypatch):
    argv = configure_main(monkeypatch, tmp_path)
    argv[-1] = "matthews"

    def validation(command, *_args, **_kwargs):
        assert Path(command[1]).name == "cre_validate.py"
        raise refresh.GlobalStageError("validation still required")

    monkeypatch.setattr(refresh, "run_command", validation)
    with pytest.raises(refresh.GlobalStageError, match="validation still required"):
        refresh.main(argv)
    child = json.loads(next((tmp_path / "runs").glob("*/manifest.json")).read_text())
    assert child["preflight"]["healthcheck_rc"] is None
    assert child["preflight"]["scraping_stack"]["status"] == "not_required"


def test_pipeline_hold_requires_no_work_and_exact_failed_scope(tmp_path):
    child = refresh.new_manifest(
        tmp_path,
        git_sha="b" * 40,
        git_dirty=False,
        sources=["cbre", "matthews"],
        page_cap=400,
        concurrency=1,
        pipeline=True,
    )
    child["preflight"].update(receipt())
    child["pipeline"] = {
        "source_results": {"cbre": {"state": "failed"}},
        "status": "failed",
    }
    assert not refresh.source_dependency_ready(tmp_path, child, "cbre")
    assert settled_dependency_hold(child, "cbre")
    assert not settled_dependency_hold(child, "matthews")
    for key in ("commit_outcome_unknown", "cursor_recovery_outcome_unknown"):
        child["pipeline"][key] = True
        assert not settled_dependency_hold(child, "cbre")
        del child["pipeline"][key]
    child["sources"]["cbre"]["ingest"] = {"state": "running"}
    assert not settled_dependency_hold(child, "cbre")


def test_real_nonlinux_controlled_child_is_refused():
    import sys

    import cre_series_control as control

    if sys.platform == "linux":
        control.validate_child_invocation("a" * 32)
    else:
        with pytest.raises(control.SeriesControlError):
            control.validate_child_invocation("a" * 32)
