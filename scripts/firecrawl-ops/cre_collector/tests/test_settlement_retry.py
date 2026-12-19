"""AGENTIC-7238: a transient database failure must not end the series.

The exact-outcome readback after a nonzero Avison or Deal Flow write is
read-only, so it is retried. Only transport failures are retried.
"""
import subprocess
from pathlib import Path

import cre_checkpoint_refresh as refresh
import pytest
from settlement_retry import SETTLEMENT_READBACK_DELAYS_SECONDS, retry_settlement_readback


def flaky(failures, error):
    calls = []

    def readback():
        calls.append(1)
        if len(calls) <= failures:
            raise error
        return {"ok": True, "outcome": "exact_commit"}

    return readback, calls


def test_transient_runtime_error_is_retried_until_it_settles():
    readback, calls = flaky(2, RuntimeError("Avison positive readback did not settle"))
    waits, notes = [], []
    result = retry_settlement_readback(
        readback, sleep=waits.append, on_retry=lambda n, exc: notes.append((n, type(exc).__name__))
    )
    assert result == {"ok": True, "outcome": "exact_commit"}
    assert len(calls) == 3
    assert waits == list(SETTLEMENT_READBACK_DELAYS_SECONDS[:2])
    assert notes == [(1, "RuntimeError"), (2, "RuntimeError")]


@pytest.mark.parametrize("error", [
    subprocess.TimeoutExpired("psql", 60), OSError("connection reset"),
])
def test_timeouts_and_os_errors_are_retried(error):
    readback, calls = flaky(1, error)
    assert retry_settlement_readback(readback, sleep=lambda _s: None)["ok"] is True
    assert len(calls) == 2


def test_persistent_failure_is_raised_after_the_last_delay():
    readback, calls = flaky(99, RuntimeError("did not settle"))
    waits = []
    with pytest.raises(RuntimeError, match="did not settle"):
        retry_settlement_readback(readback, sleep=waits.append)
    assert len(calls) == len(SETTLEMENT_READBACK_DELAYS_SECONDS) + 1
    assert waits == list(SETTLEMENT_READBACK_DELAYS_SECONDS)


@pytest.mark.parametrize("error", [
    refresh.GlobalStageError("sealed claims missing"),
    refresh.ProcessCleanupUnknown("owned process cleanup_unknown"),
    ValueError("Avison exact committed partition differs"),
    KeyError("receipt"),
])
def test_runner_errors_and_proof_mismatches_are_never_retried(error):
    readback, calls = flaky(99, error)
    waits = []
    with pytest.raises(type(error)):
        retry_settlement_readback(readback, sleep=waits.append)
    assert len(calls) == 1 and waits == []


def avison_manifest(tmp_path, monkeypatch):
    run_dir = tmp_path / "run"
    manifest = refresh.new_manifest(
        run_dir, git_sha="abc", git_dirty=False, sources=("svn",), page_cap=400, concurrency=3,
    )
    from tests.test_cre_checkpoint_refresh import strict_artifact_info
    manifest["sources"]["svn"]["artifact"] = strict_artifact_info()
    monkeypatch.setattr(refresh, "avison_positive_candidate", lambda *_: True)
    monkeypatch.setattr(refresh, "verified_subset_candidate", lambda *_: False)
    monkeypatch.setattr(refresh, "_run_checkpoint_owned_command", lambda *_a, **_k: 7)
    monkeypatch.setattr(refresh.time, "sleep", lambda _s: None)
    return run_dir, manifest


def test_ingest_source_settles_after_a_transient_readback_failure(tmp_path, monkeypatch):
    run_dir, manifest = avison_manifest(tmp_path, monkeypatch)
    calls = []

    def readback(*_args, **_kwargs):
        calls.append(1)
        if len(calls) < 3:
            raise RuntimeError("Avison positive readback did not settle")
        return {"ok": True, "outcome": "exact_commit"}

    monkeypatch.setattr(refresh, "avison_positive_readback", readback)
    refresh.ingest_source(run_dir, manifest, "svn", Path(run_dir / "sources" / "svn.json"), None)
    checkpoint = manifest["sources"]["svn"]
    assert len(calls) == 3
    assert checkpoint["state"] == "ingested"
    assert [r["attempt"] for r in checkpoint["ingest_recovery"]["readback_retries"]] == [1, 2]


def test_ingest_source_stops_in_order_when_the_readback_never_settles(tmp_path, monkeypatch):
    run_dir, manifest = avison_manifest(tmp_path, monkeypatch)

    def readback(*_args, **_kwargs):
        raise RuntimeError("Avison positive readback did not settle")

    monkeypatch.setattr(refresh, "avison_positive_readback", readback)
    with pytest.raises(refresh.GlobalStageError, match="could not be read back after retries"):
        refresh.ingest_source(run_dir, manifest, "svn", Path(run_dir / "sources" / "svn.json"), None)
    checkpoint = manifest["sources"]["svn"]
    assert checkpoint["state"] == "ingest_recovery_required"
    assert len(checkpoint["ingest_recovery"]["readback_retries"]) == len(SETTLEMENT_READBACK_DELAYS_SECONDS)


def test_never_retry_predicate_passes_errors_straight_through():
    readback, calls = flaky(99, RuntimeError("cleanup unknown"))
    waits = []
    with pytest.raises(RuntimeError):
        retry_settlement_readback(readback, sleep=waits.append, never_retry=lambda exc: "cleanup" in str(exc))
    assert len(calls) == 1 and waits == []


def test_keyboard_interrupt_is_not_swallowed():
    readback, calls = flaky(99, KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        retry_settlement_readback(readback, sleep=lambda _s: None)
    assert len(calls) == 1


def test_retries_are_saved_to_the_manifest_while_waiting(tmp_path, monkeypatch):
    run_dir, manifest = avison_manifest(tmp_path, monkeypatch)
    saved = []
    real_save = refresh.save_manifest
    monkeypatch.setattr(refresh, "save_manifest", lambda rd, m: (saved.append(
        list((m["sources"]["svn"].get("ingest_recovery") or {}).get("readback_retries", []))), real_save(rd, m))[1])
    calls = []

    def readback(*_a, **_k):
        calls.append(1)
        if len(calls) < 2:
            raise RuntimeError("did not settle")
        return {"ok": True, "outcome": "exact_commit"}

    monkeypatch.setattr(refresh, "avison_positive_readback", readback)
    refresh.ingest_source(run_dir, manifest, "svn", Path(run_dir / "sources" / "svn.json"), None)
    assert any(len(entries) == 1 for entries in saved)
