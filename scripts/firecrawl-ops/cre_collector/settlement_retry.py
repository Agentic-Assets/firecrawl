"""Retry a read-only settlement readback through transient database failures.

AGENTIC-7238: on 2026-12-19 an Avison write exited nonzero and the single
exact-outcome readback that follows it failed to run ("did not settle"). That
one transient failure ended the whole series and left the lock authority for
operator recovery. The readback is a read-only transaction that is rolled back,
so repeating it is safe; a retry turns a database blip into either a settled
commit or a verified rollback (which holds only that source).
"""
from __future__ import annotations

import subprocess
import time
from collections.abc import Callable
from typing import Any

from checkpoint.errors import RefreshError

# 4 attempts over about 85 s of waiting: long enough for a managed-database
# restart to finish crash recovery, short enough not to stall the series.
SETTLEMENT_READBACK_DELAYS_SECONDS: tuple[float, ...] = (5.0, 20.0, 60.0)


def retry_settlement_readback(
    readback: Callable[[], Any],
    *,
    delays: tuple[float, ...] = SETTLEMENT_READBACK_DELAYS_SECONDS,
    sleep: Callable[[float], None] | None = None,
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
    attempt, about 325 s.
    """
    pause = sleep if sleep is not None else time.sleep
    attempt = 0
    while True:
        try:
            return readback()
        except RefreshError:
            raise
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
            if attempt >= len(delays) or (never_retry is not None and never_retry(exc)):
                raise
            attempt += 1
            if on_retry is not None:
                on_retry(attempt, exc)
            pause(delays[attempt - 1])
