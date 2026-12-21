"""AGENTIC-7238: a transient database failure must not end the series.

The exact-outcome readback after a nonzero Avison or Deal Flow write is
read-only, so it is retried. Only transport failures are retried.
"""
import io
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

import cre_checkpoint_refresh as refresh
from recovery.settlement_retry import (
    EXIT_DATABASE_UNREACHABLE,
    PSQL_CONNECT_RETRY_DELAYS_SECONDS,
    SETTLEMENT_READBACK_DELAYS_SECONDS,
    DatabaseUnreachable,
    psql_initial_connection_failed,
    repeat_while_unreachable,
    retry_settlement_readback,
    run_psql_with_connect_retry,
)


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


# --- psql initial-connection retry (AGENTIC-7238, 2026-12-19 Avison write) ---

CONNECT_TIMEOUT = ('psql: error: connection to server at "db.example.supabase.co" '
                   '(2600:1f18::1), port 5432 failed: timeout expired\n')


def scripted(*outcomes):
    calls = []

    def run(argv, **kwargs):
        calls.append(kwargs)
        rc, err = outcomes[min(len(calls), len(outcomes)) - 1]
        return subprocess.CompletedProcess(argv, rc, stdout="", stderr=err)

    return run, calls


@pytest.mark.parametrize(("rc", "stderr", "expected"), [
    (2, CONNECT_TIMEOUT, True),
    (2, 'psql: error: connection to server on socket "/tmp/.s.PGSQL.5432" failed: No such file\n', True),
    (2, "psql: error: could not connect to server: Connection refused\n", True),
    # Lost after connecting: statements may have run, so never retried.
    (2, "server closed the connection unexpectedly\n\tThis probably means the server terminated abnormally\n", False),
    (2, "psql:/tmp/x.sql:3: SSL SYSCALL error: EOF detected\nconnection to server was lost\n", False),
    (3, 'psql:/tmp/x.sql:9: ERROR:  duplicate key value violates unique constraint "k"\n', False),
    (1, CONNECT_TIMEOUT, False),
])
def test_only_a_failed_first_connection_counts(rc, stderr, expected):
    assert psql_initial_connection_failed(rc, stderr) is expected
    assert psql_initial_connection_failed(rc, stderr.encode()) is expected


def test_real_psql_refused_connection_is_classified_as_never_connected():
    psql = shutil.which("psql") or next(
        (p for p in ("/opt/homebrew/opt/libpq/bin/psql", "/usr/local/opt/libpq/bin/psql") if os.path.exists(p)), None)
    if psql is None:
        pytest.skip("psql is not installed")
    result = subprocess.run([psql, "host=127.0.0.1 port=1 dbname=x user=x connect_timeout=3", "-X", "-c", "select 1"],
                            capture_output=True, text=True, timeout=30, check=False)
    assert psql_initial_connection_failed(result.returncode, result.stderr), result.stderr


def test_write_is_replayed_after_a_failed_first_connection_and_stderr_is_kept():
    run, calls = scripted((2, CONNECT_TIMEOUT), (0, ""))
    waits, err = [], io.StringIO()
    result = run_psql_with_connect_retry(["psql", "-f", "-"], input="BEGIN; ... COMMIT;", text=True,
                                         stderr=err, run=run, sleep=waits.append)
    assert result.returncode == 0
    assert [c["input"] for c in calls] == ["BEGIN; ... COMMIT;"] * 2
    assert waits == [PSQL_CONNECT_RETRY_DELAYS_SECONDS[0]]
    assert err.getvalue() == CONNECT_TIMEOUT


def test_failure_after_connecting_is_returned_without_a_second_run():
    lost = "server closed the connection unexpectedly\n"
    run, calls = scripted((2, lost), (0, ""))
    result = run_psql_with_connect_retry(["psql"], text=True, capture_output=True, run=run, sleep=lambda _s: None)
    assert (result.returncode, result.stderr, len(calls)) == (2, lost, 1)


def test_persistent_connection_failure_returns_the_last_result():
    run, calls = scripted((2, CONNECT_TIMEOUT))
    waits = []
    result = run_psql_with_connect_retry(["psql"], text=True, capture_output=True, run=run, sleep=waits.append)
    assert result.returncode == 2 and result.stderr == CONNECT_TIMEOUT
    assert len(calls) == len(PSQL_CONNECT_RETRY_DELAYS_SECONDS) + 1
    assert waits == list(PSQL_CONNECT_RETRY_DELAYS_SECONDS)


def test_timeout_bounds_all_attempts_together():
    now = [0.0]
    run, calls = scripted((2, CONNECT_TIMEOUT))
    result = run_psql_with_connect_retry(
        ["psql"], text=True, capture_output=True, timeout=10, run=run,
        sleep=lambda s: now.__setitem__(0, now[0] + s), clock=lambda: now[0])
    # 2 s wait fits inside 10 s, the 5 s wait would end at 7 s (fits), 15 s does not.
    assert result.returncode == 2 and len(calls) == 3
    assert calls[0]["timeout"] == 10 and calls[1]["timeout"] == 8


def test_shared_validation_runner_survives_a_failed_first_connection(tmp_path, monkeypatch):
    """End to end through cre_validate._run_psql_script with a fake psql binary."""
    import cre_validate
    counter = tmp_path / "attempts"
    fake = tmp_path / "psql"
    fake.write_text(
        "#!/bin/sh\n"
        f'n=$(cat "{counter}" 2>/dev/null || echo 0); n=$((n+1)); echo $n > "{counter}"\n'
        f'if [ "$n" = 1 ]; then printf %s \'{CONNECT_TIMEOUT}\' >&2; exit 2; fi\n'
        'echo "result"; echo "ok"\n')
    fake.chmod(stat.S_IRWXU)
    monkeypatch.setattr("recovery.settlement_retry.time.sleep", lambda _s: None)
    result = cre_validate._run_psql_script(str(fake), "postgresql://u:p@db.example.supabase.co:5432/postgres",
                                           "select 1;", timeout=30)
    assert result.returncode == 0 and result.stdout == "result\nok\n"
    assert counter.read_text().strip() == "2"


# --- waiting out a database outage (AGENTIC-7238 follow-up) ---

def test_owner_waits_out_an_unreachable_database_then_settles(tmp_path, monkeypatch):
    # More unreachable answers than the short schedule allows: the owner keeps
    # waiting instead of leaving an unknown write and a latched lock.
    run_dir, manifest = avison_manifest(tmp_path, monkeypatch)
    calls = []

    def readback(*_args, **_kwargs):
        calls.append(1)
        if len(calls) <= len(SETTLEMENT_READBACK_DELAYS_SECONDS) + 3:
            raise DatabaseUnreachable("Avison positive readback could not reach the database")
        return {"ok": True, "outcome": "exact_commit"}

    monkeypatch.setattr(refresh, "avison_positive_readback", readback)
    refresh.ingest_source(run_dir, manifest, "svn", Path(run_dir / "sources" / "svn.json"), None)
    assert manifest["sources"]["svn"]["state"] == "ingested"
    assert len(calls) == len(SETTLEMENT_READBACK_DELAYS_SECONDS) + 4


class FakeClock:
    def __init__(self):
        self.now, self.waits = 0.0, []

    def sleep(self, seconds):
        self.waits.append(seconds)
        self.now += seconds


def test_outage_patience_is_bounded_and_ordinary_failures_keep_the_short_schedule():
    clock = FakeClock()
    readback, calls = flaky(10_000, DatabaseUnreachable("unreachable"))
    with pytest.raises(DatabaseUnreachable):
        retry_settlement_readback(readback, patience=1800, poll=60, sleep=clock.sleep, clock=lambda: clock.now)
    assert set(clock.waits) == {60} and sum(clock.waits) == 1800 and len(calls) == 31

    clock = FakeClock()
    readback, calls = flaky(10_000, RuntimeError("did not settle"))
    with pytest.raises(RuntimeError):
        retry_settlement_readback(readback, patience=1800, poll=60, sleep=clock.sleep, clock=lambda: clock.now)
    assert clock.waits == list(SETTLEMENT_READBACK_DELAYS_SECONDS)


def test_read_only_probe_repeats_only_while_the_database_is_unreachable():
    clock = FakeClock()
    codes = iter([EXIT_DATABASE_UNREACHABLE, EXIT_DATABASE_UNREACHABLE, 0])
    assert repeat_while_unreachable(lambda: next(codes), poll=60, sleep=clock.sleep, clock=lambda: clock.now) == 0
    assert clock.waits == [60, 60]
    clock = FakeClock()
    assert repeat_while_unreachable(lambda: 1, sleep=clock.sleep, clock=lambda: clock.now) == 1
    assert clock.waits == []
    clock = FakeClock()
    assert repeat_while_unreachable(lambda: EXIT_DATABASE_UNREACHABLE, patience=300, poll=60,
                                    sleep=clock.sleep, clock=lambda: clock.now) == EXIT_DATABASE_UNREACHABLE
    assert sum(clock.waits) == 300


@pytest.mark.parametrize(("stderr", "code"), [
    (CONNECT_TIMEOUT, EXIT_DATABASE_UNREACHABLE),
    ("server closed the connection unexpectedly\n", "psql exited 2"),
])
def test_validator_reports_an_unreachable_database_with_its_own_exit(tmp_path, monkeypatch, stderr, code):
    import cre_validate
    fake = tmp_path / "psql"
    fake.write_text(f"#!/bin/sh\nprintf %s '{stderr}' >&2\nexit 2\n")
    fake.chmod(stat.S_IRWXU)
    monkeypatch.setattr("recovery.settlement_retry.time.sleep", lambda _s: None)
    with pytest.raises(SystemExit) as stop:
        cre_validate.run_query(str(fake), "postgresql://u:p@db.example.supabase.co:5432/postgres", "select 1")
    assert stop.value.code == code


def test_settlement_retry_imports_in_a_script_started_from_the_collector_directory():
    """2026-12-21: cre_validate.py runs with only the collector directory on sys.path.

    recovery.settlement_retry imported limits_and_budgets (one directory up) and
    failed there, so every pre-refresh validation exited 1 and the 03:00 UTC
    series stopped before collecting. The pytest process hides this because its
    conftest puts the parent on sys.path, so run a clean interpreter.
    """
    import os
    import sys

    collector = Path(__file__).resolve().parents[1]
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    result = subprocess.run(
        [sys.executable, "-c",
         "import recovery.settlement_retry as m; import cre_validate; print(m.EXIT_DATABASE_UNREACHABLE)"],
        cwd=collector, env=env, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr[-800:]
    assert result.stdout.strip() == "69"
