"""Offline provider-stop and cleanup-unknown checkpoint routing."""

import hashlib
from copy import deepcopy
from pathlib import Path

import pytest

import cre_checkpoint_refresh as refresh

EVIDENCE = '{"runMeta":{"evidenceOnly":true},"listings":[]}'


def collect(root, manifest, source):
    return refresh.collect_source(
        root,
        manifest,
        source,
        transactions=("sale", "lease"),
        page_cap=0,
        concurrency=2,
        attempts_this_run=3,
    )


def stopped_worker(monkeypatch, code):
    calls = []

    def run(argv, _log, **_kwargs):
        calls.append(argv)
        output = next(
            arg.removeprefix("--out=") for arg in argv if arg.startswith("--out=")
        )
        Path(output).write_text(EVIDENCE)
        return code

    monkeypatch.setattr(refresh, "run_command", run)
    return calls


def assert_rejected(root, attempt, source):
    assert attempt["rejected_artifact"] == f"rejected/{source}-attempt-1.json"
    rejected = root / attempt["rejected_artifact"]
    assert rejected.read_text() == EVIDENCE
    assert rejected.stat().st_mode & 0o777 == 0o600
    assert (
        attempt["rejected_artifact_sha256"]
        == hashlib.sha256(EVIDENCE.encode()).hexdigest()
    )
    assert not (root / "sources" / f"{source}.json").exists()


@pytest.mark.parametrize(
    "source",
    [
        "foundry-commercial",
        "matthews",
        "colliers-main",
        "essex-realty",
        "daum-commercial",
        "33-realty",
        "lee-associates",
        "franklin-street",
        "svn",
    ],
)
def test_settled_stop_archives_evidence_and_blocks_resume_in_generation(
    tmp_path, monkeypatch, source
):
    manifest = refresh.new_manifest(
        tmp_path,
        git_sha="synthetic",
        git_dirty=False,
        sources=(source,),
        page_cap=0,
        concurrency=2,
    )
    calls = stopped_worker(monkeypatch, refresh.SETTLED_PROVIDER_STOP_EXIT)
    assert collect(tmp_path, manifest, source) is None
    assert collect(tmp_path, manifest, source) is None
    assert len(calls) == 1
    checkpoint = manifest["sources"][source]
    (attempt,) = checkpoint["attempts"]
    assert checkpoint["state"] == "collect_failed"
    assert checkpoint["artifact"] is None
    assert refresh.has_terminal_collection_failure(source, checkpoint)
    assert_rejected(tmp_path, attempt, source)

    stale = deepcopy(checkpoint)
    stale["attempts"].append({"number": 2, "rc": 1})
    assert not refresh.has_terminal_collection_failure(source, stale)
    other_source = "essex-realty" if source != "essex-realty" else "foundry-commercial"
    assert not refresh.has_terminal_collection_failure(other_source, checkpoint)


@pytest.mark.parametrize(
    "source",
    ["essex-realty", "daum-commercial", "lee-associates", "franklin-street", "svn", "kidder-mathews", "colliers-main", "nai-global"],
)
def test_unknown_cleanup_preserves_rejected_bytes_but_refuses_settlement(
    tmp_path, monkeypatch, source
):
    manifest = refresh.new_manifest(
        tmp_path,
        git_sha="synthetic",
        git_dirty=False,
        sources=(source,),
        page_cap=0,
        concurrency=2,
    )
    calls = stopped_worker(
        monkeypatch,
        refresh.KIDDER_CLEANUP_UNKNOWN_EXIT
        if source == "kidder-mathews"
        else refresh.PROVIDER_CLEANUP_UNKNOWN_EXIT,
    )
    with pytest.raises(
        refresh.ProcessCleanupUnknown, match="provider response cleanup unknown"
    ):
        collect(tmp_path, manifest, source)

    assert len(calls) == 1
    checkpoint = manifest["sources"][source]
    (attempt,) = checkpoint["attempts"]
    assert checkpoint["state"] == "collect_infrastructure_failed"
    assert checkpoint["artifact"] is None
    assert "terminal_collection_failure" not in checkpoint
    assert "document_collection_settlement" not in attempt
    assert_rejected(tmp_path, attempt, source)


@pytest.mark.parametrize("source", ["cbre", "nai-global"])
def test_outside_registry_exit_is_ordinary_failure(tmp_path, monkeypatch, source):
    manifest = refresh.new_manifest(
        tmp_path,
        git_sha="synthetic",
        git_dirty=False,
        sources=(source,),
        page_cap=0,
        concurrency=2,
    )
    calls = []
    monkeypatch.setattr(
        refresh,
        "run_command",
        lambda *a, **kw: calls.append(a) or refresh.SETTLED_PROVIDER_STOP_EXIT,
    )
    assert collect(tmp_path, manifest, source) is None
    assert len(calls) == 3
    assert not refresh.has_terminal_collection_failure(
        source, manifest["sources"][source]
    )


@pytest.mark.parametrize(
    "source,in_scope",
    [
        ("foundry-commercial", True),
        ("colliers-main", True),
        ("matthews", True),
        ("essex-realty", True),
        ("daum-commercial", True),
        ("mcgraw-commercial", True),
        ("franklin-street", True),
        ("lee-associates", True),
        ("svn", True),
        ("nai-global", False),
        ("cbre", False),
    ],
)
@pytest.mark.parametrize(
    "code", [refresh.SETTLED_PROVIDER_STOP_EXIT, refresh.PROVIDER_CLEANUP_UNKNOWN_EXIT]
)
def test_cohort_worker_preserves_only_scoped_signals(
    tmp_path, monkeypatch, source, in_scope, code
):
    monkeypatch.setattr(
        refresh, "run_cohort_collection_worker", lambda *args, **kwargs: code
    )
    argv = refresh.build_cohort_collect_worker_argv(
        source,
        tmp_path / "out",
        run_dir=tmp_path,
        attempt_log=tmp_path / "worker.log",
        attempt_number=1,
        generation_started_at="2026-12-13T14:47:00+00:00",
        page_cap=0,
        concurrency=2,
        transactions=("sale", "lease"),
    )
    assert refresh.main(argv[2:]) == (
        code if in_scope or (source == "nai-global" and code == refresh.PROVIDER_CLEANUP_UNKNOWN_EXIT)
        else refresh.COHORT_SETTLED_FAILURE_EXIT
    )
    assert refresh.cohort_exit_proves_settlement(source, code) == (
        in_scope and code == refresh.SETTLED_PROVIDER_STOP_EXIT
    )
