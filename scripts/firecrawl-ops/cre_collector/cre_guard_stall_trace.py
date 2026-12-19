"""Capture every thread's stack when the resource guard thread stalls.

The guard samplers run as threads inside the coordinator. When a sample is late,
the coordinator process (or the host) was blocked, and the guard log alone cannot
say what the main thread was doing. `faulthandler` dumps all thread stacks from
its own C watchdog thread without needing the GIL, so a re-armed timer fires
exactly when the guard thread fails to tick in time, even while another thread
holds the GIL in a long C call. Evidence only: every failure is swallowed.
"""
from __future__ import annotations

import faulthandler
from pathlib import Path
from typing import IO

MAX_TRACE_BYTES = 1_048_576  # stop re-arming once the file reaches 1 MiB


class StallStackTracer:
    def __init__(self, path: Path, *, stall_seconds: float) -> None:
        self.path = path
        self.stall_seconds = stall_seconds
        self._handle: IO[str] | None = None
        self._armed = False

    def arm(self, extra_seconds: float = 0.0) -> None:
        """Start or restart the timer; call once per healthy guard tick.

        `extra_seconds` widens one window for work known to be slow, such as the
        two-second incident snapshot.
        """
        try:
            if self._handle is None:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self._handle = self.path.open("a", encoding="utf-8")
            if self._handle.tell() >= MAX_TRACE_BYTES:
                self.disarm()
                return
            faulthandler.dump_traceback_later(
                self.stall_seconds + extra_seconds, repeat=False, file=self._handle, exit=False)
            self._armed = True
        except Exception:  # noqa: BLE001 - evidence only
            self._armed = False

    def disarm(self) -> None:
        try:
            if self._armed:
                faulthandler.cancel_dump_traceback_later()
        except Exception:  # noqa: BLE001
            pass
        self._armed = False

    def close(self) -> None:
        self.disarm()
        try:
            if self._handle is not None:
                self._handle.close()
        except Exception:  # noqa: BLE001
            pass
        self._handle = None
