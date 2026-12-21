"""Retry a read-only settlement readback through transient database failures.

AGENTIC-7238: on 2026-12-19 an Avison write exited nonzero and the single
exact-outcome readback that follows it failed to run ("did not settle"). That
one transient failure ended the whole series and left the lock authority for
operator recovery. The readback is a read-only transaction that is rolled back,
so repeating it is safe; a retry turns a database blip into either a settled
commit or a verified rollback (which holds only that source).
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from typing import Any

from pathlib import Path

# limits_and_budgets lives one level above the collector. Scripts the runner
# starts as subprocesses from the collector directory (cre_validate.py,
# cre_ingest.py) only have that directory on sys.path, so this module must not
# depend on its caller having added the parent. 2026-12-21: the missing entry
# made every pre-refresh validation exit 1 and stopped the 03:00 UTC series.
_FIREOPS_ROOT = str(Path(__file__).resolve().parents[2])
if _FIREOPS_ROOT not in sys.path:
    sys.path.insert(0, _FIREOPS_ROOT)

from limits_and_budgets import (  # noqa: E402
    CRE_DATABASE_OUTAGE_PATIENCE_SECONDS,
    CRE_DATABASE_OUTAGE_POLL_SECONDS,
)

from checkpoint.errors import RefreshError  # noqa: E402

# 4 attempts over about 85 s of waiting: long enough for a managed-database
# restart to finish crash recovery, short enough not to stall the series.
SETTLEMENT_READBACK_DELAYS_SECONDS: tuple[float, ...] = (5.0, 20.0, 60.0)
# cre_validate exits with this (EX_UNAVAILABLE) when psql never connected.
EXIT_DATABASE_UNREACHABLE = 69


class DatabaseUnreachable(RuntimeError):
    """psql never connected: the database ran nothing and answered nothing."""


def raise_if_unreachable(result: subprocess.CompletedProcess, message: str) -> None:
    if psql_initial_connection_failed(result.returncode, getattr(result, "stderr", None)):
        raise DatabaseUnreachable(message)


class _Outage:
    """One patience budget across consecutive unreachable-database answers."""

    def __init__(self, patience: float, poll: float, clock: Callable[[], float]):
        self.patience, self.poll, self.clock, self.started = patience, poll, clock, None

    def delay(self) -> float | None:
        """The next wait, or None once waiting would exceed the patience."""
        now = self.clock()
        self.started = now if self.started is None else self.started
        return None if now - self.started + self.poll > self.patience else self.poll


def repeat_while_unreachable(
    run: Callable[[], int],
    *,
    patience: float = CRE_DATABASE_OUTAGE_PATIENCE_SECONDS,
    poll: float = CRE_DATABASE_OUTAGE_POLL_SECONDS,
    sleep: Callable[[float], None] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """Rerun a read-only probe command while it reports an unreachable database."""
    pause = sleep if sleep is not None else time.sleep
    outage = _Outage(patience, poll, clock)
    while True:
        rc = run()
        delay = outage.delay() if rc == EXIT_DATABASE_UNREACHABLE else None
        if delay is None:
            return rc
        pause(delay)


def retry_settlement_readback(
    readback: Callable[[], Any],
    *,
    delays: tuple[float, ...] = SETTLEMENT_READBACK_DELAYS_SECONDS,
    patience: float = CRE_DATABASE_OUTAGE_PATIENCE_SECONDS,
    poll: float = CRE_DATABASE_OUTAGE_POLL_SECONDS,
    sleep: Callable[[float], None] | None = None,
    clock: Callable[[], float] = time.monotonic,
    on_retry: Callable[[int, BaseException], None] | None = None,
    never_retry: Callable[[BaseException], bool] | None = None,
) -> Any:
    """Run a read-only readback, repeating it when the database call fails.

    Only transport-level failures are retried: a psql that exits nonzero (the
    callers raise RuntimeError), a timeout, or an OS error. Runner errors such
    as GlobalStageError or ProcessCleanupUnknown, and ValueError-style proof
    mismatches, are never retried because repeating them cannot change the
    answer and must not hide uncertain settlement. A caller can also name
    errors that must pass straight through (``never_retry``), for example
    cleanup-unknown errors that do not derive from RefreshError.

    Worst case the coordinator waits the delays plus one psql timeout (60 s) per
    attempt, about 325 s. A ``DatabaseUnreachable`` answer instead repeats every
    ``poll`` seconds for up to ``patience`` (30 minutes): the owner stays alive
    through the outage and settles the write once the database answers.
    """
    pause = sleep if sleep is not None else time.sleep
    outage = _Outage(patience, poll, clock)
    attempt = failures = 0
    while True:
        try:
            return readback()
        except RefreshError:
            raise
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
            if never_retry is not None and never_retry(exc):
                raise
            if isinstance(exc, DatabaseUnreachable):
                delay = outage.delay()
            else:
                # One outage budget for the whole readback, even if it flaps.
                delay = delays[failures] if failures < len(delays) else None
                failures += 1
            if delay is None:
                raise
            attempt += 1
            if on_retry is not None:
                on_retry(attempt, exc)
            pause(delay)


# A psql that cannot open its first connection prints this and exits 2 before
# it reads any SQL, so nothing ran on the server. psql 14+ uses the first form
# (TCP and socket); older clients the second. A connection lost mid-session
# prints a different message and is never retried here.
_INITIAL_CONNECTION_FAILURE = re.compile(
    r"^psql: error: (?:connection to server (?:at|on socket) .*? failed: |could not connect to server: )",
    re.MULTILINE,
)
PSQL_CONNECT_RETRY_DELAYS_SECONDS: tuple[float, ...] = (2.0, 5.0, 15.0)


def psql_initial_connection_failed(returncode: int, stderr: str | bytes | None) -> bool:
    """True only when psql never connected, so no statement was sent."""
    if returncode != 2 or not stderr:
        return False
    text = stderr.decode("utf-8", "replace") if isinstance(stderr, bytes) else stderr
    return _INITIAL_CONNECTION_FAILURE.search(text) is not None


def run_psql_with_connect_retry(
    argv: list[str],
    *,
    delays: tuple[float, ...] = PSQL_CONNECT_RETRY_DELAYS_SECONDS,
    sleep: Callable[[float], None] | None = None,
    run: Callable[..., subprocess.CompletedProcess] | None = None,
    clock: Callable[[], float] = time.monotonic,
    **kwargs: Any,
) -> subprocess.CompletedProcess:
    """``subprocess.run`` for psql that repeats only a failed first connection.

    AGENTIC-7238: on 2026-12-19 one Avison write could not reach the database
    host (``connection ... failed: timeout expired``). psql exits 2 before
    sending any SQL in that case, so running the same command again cannot
    duplicate a write; any other failure is returned unchanged for the caller's
    existing reconciliation. stderr is captured to classify the failure, then
    forwarded to the caller's stream (or kept on the result for
    ``capture_output``). A ``timeout`` bounds all attempts together.
    """
    pause = sleep if sleep is not None else time.sleep
    run = run if run is not None else subprocess.run
    capture = bool(kwargs.pop("capture_output", False))
    target = kwargs.pop("stderr", None)
    streams = {"capture_output": True} if capture else {"stderr": subprocess.PIPE}
    timeout = kwargs.pop("timeout", None)
    deadline = None if timeout is None else clock() + timeout
    attempt = 0
    while True:
        remaining = None if deadline is None else max(deadline - clock(), 0.001)
        result = run(argv, **streams, **kwargs,
                     **({"timeout": remaining} if remaining is not None else {}))
        stderr = getattr(result, "stderr", None)
        if not capture:
            _forward(stderr, target)
        if (attempt >= len(delays)
                or not psql_initial_connection_failed(result.returncode, stderr)
                or (deadline is not None and deadline - clock() <= delays[attempt])):
            return result
        pause(delays[attempt])
        attempt += 1


def _forward(stderr: str | bytes | None, target: Any) -> None:
    if not stderr or target in (subprocess.DEVNULL, subprocess.PIPE):
        return
    stream = (sys.stderr if target is None
              else sys.stdout if target == subprocess.STDOUT else target)
    if isinstance(stream, int):
        os.write(stream, stderr if isinstance(stderr, bytes) else stderr.encode())
        return
    if isinstance(stderr, bytes):
        stream = getattr(stream, "buffer", stream)
    stream.write(stderr)
    stream.flush()
