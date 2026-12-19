"""Required platform-selected memory pressure guard for foreground checkpoints.

The guard owns no child or database operation. Its injected trip callback uses
the checkpoint's existing signal/owned-process cleanup protocol. Free pages,
old swap usage and Docker's cache-adjusted memory display are not stop signals.
"""

from __future__ import annotations

import math
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cre_linux_telemetry import (
    LinuxMemorySampler,
    LinuxTelemetryError,
    effective_available_bytes,
    memory_policy,
)
from cre_performance import utc_now
from cre_platform import windows_wsl
from cre_resource_usage import _append_record
from cre_runtime_observability import sanitize_context

DEFAULT_MEMORY_SUSTAIN_SECONDS = 20.0
DEFAULT_MEMORY_SAMPLE_SECONDS = 2.0
# The Linux sampler reads procfs and cgroup files, so a slow read or late tick
# means the coordinator or host was briefly blocked, not that the reading is
# wrong: pressure values are current at read time. Accept such a sample up to
# these caps. Critical pressure still trips immediately, and a longer blind
# period is still treated as failed telemetry.
LINUX_MEMORY_READ_TOLERANCE_SECONDS = 10.0
LINUX_MEMORY_GAP_TOLERANCE_SECONDS = 120.0
PRESSURE_NORMAL = 1
PRESSURE_WARNING = 2
PRESSURE_CRITICAL = 4


class MemoryTelemetryError(RuntimeError):
    """Required memory safety evidence is unavailable or stale."""


class MemoryEvidenceError(MemoryTelemetryError):
    """A required memory safety journal record could not be saved."""


def memory_guard_config(
    sustain_seconds: float = DEFAULT_MEMORY_SUSTAIN_SECONDS,
    sample_seconds: float = DEFAULT_MEMORY_SAMPLE_SECONDS,
) -> dict[str, Any]:
    for value in (sustain_seconds, sample_seconds):
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
        ):
            raise ValueError("memory guard intervals must be finite numbers")
    if not 0 < sustain_seconds <= 30 or not 0.25 <= sample_seconds <= min(
        5, sustain_seconds
    ):
        raise ValueError(
            "memory sustain must be within (0,30]s; sample within [0.25,5]s and no greater than sustain"
        )
    config = {
        "warning_sustain_seconds": sustain_seconds,
        "sample_seconds": sample_seconds,
        "continuity_gap_seconds": max(1.0, sample_seconds * 1.5),
        "max_sample_gap_seconds": max(sustain_seconds, sample_seconds * 3),
        "critical_action": "interrupt_immediately",
        "preflight": "require_normal_pressure",
        "action": "interrupt_and_checkpoint",
        "telemetry_failure_action": "interrupt_and_checkpoint",
        "basis": "darwin_dispatch_pressure_level_1_normal_2_warning_4_critical",
    }
    if sys.platform.startswith("linux"):
        config.update(memory_policy())
    if windows_wsl():
        config["telemetry_failure_action"] = "diagnostic_only"
    return config


def read_darwin_memory_pressure(*, timeout: float = 1.0) -> int:
    """Read only the userspace dispatch level, never the kernel's internal enum."""
    try:
        result = subprocess.run(
            ["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
        if (
            result.returncode != 0
            or result.stdout.strip() not in {"1", "2", "4"}
            or len(result.stdout) > 32
        ):
            raise MemoryTelemetryError("host memory pressure unavailable")
        return int(result.stdout.strip())
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise MemoryTelemetryError("host memory pressure unavailable") from exc


def read_memory_pressure(
    *, timeout: float = 1.0, linux_sampler: LinuxMemorySampler | None = None
) -> int:
    if sys.platform == "darwin":
        return read_darwin_memory_pressure(timeout=timeout)
    if sys.platform.startswith("linux"):
        try:
            return (linux_sampler or LinuxMemorySampler())()
        except LinuxTelemetryError as exc:
            raise MemoryTelemetryError(str(exc)) from exc
    raise MemoryTelemetryError("host memory telemetry unsupported on this platform")


@dataclass
class HostMemoryGuard:
    log_path: Path
    on_trip: Callable[..., None]
    sustain_seconds: float = DEFAULT_MEMORY_SUSTAIN_SECONDS
    sample_seconds: float = DEFAULT_MEMORY_SAMPLE_SECONDS
    sampler: Callable[[], int] | None = None
    context_provider: Callable[[], Mapping[str, Any]] | None = None
    advisory_failures: bool | None = None
    failure_reported: bool = field(default=False, init=False)
    failure_reports: int = field(default=0, init=False)
    degradation_recorded: bool = field(default=False, init=False)
    last_degradation: dict[str, Any] | None = field(default=None, init=False)
    high_since: float | None = field(default=None, init=False)
    previous_observed: float | None = field(default=None, init=False)
    tripped: bool = field(default=False, init=False)
    stop_event: threading.Event = field(default_factory=threading.Event, init=False)
    thread: threading.Thread | None = field(default=None, init=False)
    linux_sampler: LinuxMemorySampler = field(default_factory=LinuxMemorySampler, init=False)
    linux_sample_evidence: dict[str, object] | None = field(default=None, init=False)
    dispatch_memory: tuple[float, int] | None = field(default=None, init=False)

    telemetry_failure: dict[str, Any] | None = field(default=None, init=False)
    sample_read_seconds: float | None = field(default=None, init=False)
    sample_gap_seconds: float | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        if self.advisory_failures is None:
            self.advisory_failures = windows_wsl()

    def config(self) -> dict[str, Any]:
        return memory_guard_config(self.sustain_seconds, self.sample_seconds)

    def observe(
        self, pressure: int, *, observed_monotonic: float,
        started_monotonic: float | None = None,
    ) -> str | None:
        if type(pressure) is not int or pressure not in (
            PRESSURE_NORMAL,
            PRESSURE_WARNING,
            PRESSURE_CRITICAL,
        ):
            raise MemoryTelemetryError("host memory pressure invalid")
        if not math.isfinite(observed_monotonic) or (
            self.previous_observed is not None
            and observed_monotonic <= self.previous_observed
        ):
            raise MemoryTelemetryError("host memory pressure sample stale")
        previous_observed = self.previous_observed
        gap = (
            observed_monotonic - previous_observed
            if self.previous_observed is not None
            else None
        )
        self.previous_observed = observed_monotonic
        # A fresh critical observation must stop immediately, even after a gap.
        if pressure == PRESSURE_CRITICAL:
            return "host_memory_critical"
        max_gap = max(self.sustain_seconds, self.sample_seconds * 3)
        if self.sampler is None and sys.platform.startswith("linux"):
            max_gap = max(max_gap, LINUX_MEMORY_GAP_TOLERANCE_SECONDS)
        if gap is not None and gap > max_gap:
            raise MemoryTelemetryError("host memory pressure sample stale")
        # Count the entire interval between the last observation and the
        # next read start, including journal and scheduling time. The current
        # read is bounded separately and is not a scheduling delay.
        continuity_gap = gap
        if started_monotonic is not None and previous_observed is not None:
            continuity_gap = started_monotonic - previous_observed
            if not math.isfinite(continuity_gap) or continuity_gap < 0:
                raise MemoryTelemetryError("host memory pressure sample stale")
        if continuity_gap is not None and continuity_gap > max(1.0, self.sample_seconds * 1.5):
            # No evidence exists between observations; restart warning timing.
            self.high_since = None
        if pressure == PRESSURE_NORMAL:
            self.high_since = None
            return None
        if self.high_since is None:
            self.high_since = observed_monotonic
        if observed_monotonic - self.high_since >= self.sustain_seconds:
            return "host_memory_warning_sustained"
        return None

    def _write(self, *, pressure: int | None, reason_code: str | None) -> None:
        context = sanitize_context(
            self.context_provider() if self.context_provider else None
        )
        diagnostics: dict[str, Any] = {}
        if (
            pressure in (PRESSURE_WARNING, PRESSURE_CRITICAL)
            and self.sampler is None
            and sys.platform.startswith("linux")
            and self.linux_sample_evidence is not None
            and self.linux_sample_evidence["pressure_level"] == pressure
        ):
            diagnostics["linux_memory_sample"] = self.linux_sample_evidence
        elif pressure == PRESSURE_CRITICAL and self.linux_sampler.partial_critical_cause:
            diagnostics["partial_critical_cause"] = self.linux_sampler.partial_critical_cause
        _append_record(
            self.log_path,
            {
                "schema_version": 1,
                "kind": "cre_host_memory_guard",
                "observed_at": utc_now(),
                "pressure_level": pressure,
                "state": "tripped"
                if reason_code
                else "recovered"
                if self.failure_reported
                else "warning"
                if self.high_since is not None
                else "ok",
                "reason_code": reason_code,
                # Policy lives in the manifest/preflight. Compact ticks leave
                # room for >24h at the default 2s cadence within the 16MiB cap.
                "context": {
                    key: value[:32]
                    for key, value in context.items()
                    if key in {"phase", "source"} and isinstance(value, str)
                },
                **(
                    {"sample_read_seconds": round(self.sample_read_seconds, 3)}
                    if self.sample_read_seconds is not None
                    and self.sample_read_seconds > min(1.0, self.sample_seconds)
                    else {}
                ),
                **(
                    {"sample_gap_seconds": self.sample_gap_seconds}
                    if self.sample_gap_seconds is not None
                    and self.sample_gap_seconds > max(1.0, self.sample_seconds * 1.5)
                    else {}
                ),
                **diagnostics,
                **(
                    {"preceding_telemetry_failure": self.last_degradation}
                    if self.failure_reported and self.last_degradation else {}
                ),
                **(
                    {"telemetry_failure": self.telemetry_failure}
                    if reason_code and self.telemetry_failure
                    else {}
                ),
            },
        )

    def _trip(
        self,
        code: str,
        *,
        pressure: int | None,
        telemetry_valid: bool,
        evidence_valid: bool = True,
    ) -> None:
        # A stop request prevents the next tick, but must not discard a danger
        # decision already observed by an in-flight sample during quiescence.
        if self.tripped:
            return
        self.dispatch_memory = None
        self.tripped = True
        try:
            self._write(pressure=pressure, reason_code=code)
        except Exception:  # noqa: BLE001 - stopping must survive required-log failure
            evidence_valid = False
        self.on_trip(
            reason_code=code,
            pressure=pressure,
            telemetry_valid=telemetry_valid,
            evidence_valid=evidence_valid,
        )

    def sample_once(self, *, admission: bool = False) -> int:
        self.linux_sample_evidence = None
        linux_sample = self.sampler is None and sys.platform.startswith("linux")
        if linux_sample:
            self.linux_sampler.last_sample = None
            self.linux_sampler.partial_critical = False
            self.linux_sampler.partial_critical_cause = None
        started = time.monotonic()
        self.telemetry_failure = None
        self.sample_read_seconds = None
        self.sample_gap_seconds = None
        try:
            try:
                pressure = (
                    self.sampler()
                    if self.sampler
                    else read_memory_pressure(
                        timeout=min(1.0, self.sample_seconds),
                        linux_sampler=self.linux_sampler,
                    )
                )
            except Exception:
                if not (self.advisory_failures and linux_sample):
                    raise
                if not self.linux_sampler.partial_critical:
                    cause = self.linux_sampler.critical_cgroup_after_failure()
                    if cause is None:
                        raise
                    self.linux_sampler.partial_critical = True
                    self.linux_sampler.partial_critical_cause = cause
                self._trip("host_memory_critical", pressure=PRESSURE_CRITICAL, telemetry_valid=False)
                return PRESSURE_CRITICAL
        finally:
            observed = time.monotonic()
            elapsed = observed - started
            gap = (
                observed - self.previous_observed
                if self.previous_observed is not None
                else None
            )
            self.sample_read_seconds = elapsed if math.isfinite(elapsed) else None
            self.sample_gap_seconds = (
                gap if gap is not None and math.isfinite(gap) else None
            )
        read_budget = min(1.0, self.sample_seconds)
        if linux_sample:
            read_budget = max(read_budget, LINUX_MEMORY_READ_TOLERANCE_SECONDS)
        if not math.isfinite(elapsed) or elapsed < 0 or elapsed > read_budget:
            if self.advisory_failures and type(pressure) is int and pressure == PRESSURE_CRITICAL:
                self.linux_sample_evidence = self.linux_sampler.last_sample if linux_sample else None
                self._trip("host_memory_critical", pressure=pressure, telemetry_valid=False)
                return pressure
            raise MemoryTelemetryError("host memory pressure read stale")
        code = self.observe(
            pressure, observed_monotonic=observed, started_monotonic=started
        )
        if linux_sample:
            self.linux_sample_evidence = self.linux_sampler.last_sample
        if pressure != PRESSURE_NORMAL:
            self.dispatch_memory = None
        if admission and pressure != PRESSURE_NORMAL:
            code = "host_memory_start_blocked"
        if code:
            self._trip(code, pressure=pressure, telemetry_valid=True)
        else:
            try:
                self._write(pressure=pressure, reason_code=None)
            except Exception as exc:
                raise MemoryEvidenceError(
                    "host memory guard evidence unavailable"
                ) from exc
            if pressure == PRESSURE_NORMAL and self.linux_sample_evidence is not None:
                self.dispatch_memory = observed, effective_available_bytes(self.linux_sample_evidence)
        return pressure

    def _record_failure(self, error: Exception) -> None:
        """Bounded diagnostic enums only: no arbitrary exception text or paths."""
        classes = (
            MemoryEvidenceError,
            MemoryTelemetryError,
            LinuxTelemetryError,
            FileNotFoundError,
            PermissionError,
            TimeoutError,
            OSError,
            UnicodeDecodeError,
            UnicodeError,
            subprocess.TimeoutExpired,
            ValueError,
            TypeError,
            KeyError,
        )
        chain = []
        current: BaseException | None = error
        for _ in range(3):
            if current is None:
                break
            chain.append(
                next(
                    (kind.__name__ for kind in classes if isinstance(current, kind)),
                    "other",
                )
            )
            current = current.__cause__
        message = error.args[0] if error.args and type(error.args[0]) is str else None
        category = {
            "host memory pressure sample stale": "sample_gap",
            "host memory pressure read stale": "read_stale",
            "host memory pressure invalid": "invalid_sample",
        }.get(message)
        if category is None:
            if isinstance(error, MemoryEvidenceError):
                category = "evidence_write"
            elif any(kind in chain for kind in (
                "OSError", "FileNotFoundError", "PermissionError", "TimeoutError"
            )):
                category = "read_unavailable"
            elif "LinuxTelemetryError" in chain:
                category = "linux_telemetry"
            elif isinstance(error, MemoryTelemetryError):
                category = "telemetry_unavailable"
            else:
                category = "unexpected"
        self.telemetry_failure = {
            "category": category,
            "exception_classes": chain,
            "read_seconds": self.sample_read_seconds,
            "sample_gap_seconds": self.sample_gap_seconds,
        }

    def _degrade(self, exc: Exception) -> None:
        self._record_failure(exc)
        self.last_degradation = dict(self.telemetry_failure)
        if not self.degradation_recorded:
            try:
                _append_record(self.log_path, {
                    "schema_version": 1,
                    "kind": "cre_host_memory_guard",
                    "observed_at": utc_now(),
                    "pressure_level": None,
                    "state": "degraded",
                    "reason_code": None,
                    "context": {},
                    "telemetry_failure": self.last_degradation,
                })
                self.degradation_recorded = True
            except Exception:  # journal itself may be unavailable
                pass
        # Reset once per degradation episode; repeated journal failures must not
        # prevent continuous valid warning samples from triggering a stop.
        if not isinstance(exc, MemoryEvidenceError) or not self.failure_reported:
            self.high_since = None
        if not isinstance(exc, MemoryEvidenceError):
            self.previous_observed = None
        if not self.failure_reported and self.failure_reports < 5:
            try:
                print(f"host memory monitoring degraded: {self.telemetry_failure['category']}",
                      file=sys.stderr, flush=True)
            except (OSError, ValueError):
                pass
            self.failure_reports += 1
        self.failure_reported = True

    def _run(self) -> None:
        while not self.stop_event.wait(self.sample_seconds):
            try:
                self.sample_once()
                self.failure_reported = False
                self.degradation_recorded = False
            except Exception as exc:  # classify all monitoring failures
                if self.tripped:
                    raise
                if self.advisory_failures:
                    self._degrade(exc)
                    continue
                self._record_failure(exc)
                self._trip(
                    "host_memory_evidence_failed"
                    if isinstance(exc, MemoryEvidenceError)
                    else "host_memory_telemetry_failed",
                    pressure=None,
                    telemetry_valid=isinstance(exc, MemoryEvidenceError),
                )
            if self.tripped:
                return

    def preflight(self) -> int | None:
        self.config()
        try:
            return self.sample_once(admission=True)
        except Exception as exc:
            if self.tripped:
                raise
            if self.advisory_failures:
                self._degrade(exc)
                return None
            self._record_failure(exc)
            self._trip(
                "host_memory_evidence_failed"
                if isinstance(exc, MemoryEvidenceError)
                else "host_memory_telemetry_failed",
                pressure=None,
                telemetry_valid=isinstance(exc, MemoryEvidenceError),
            )
            raise

    def start(self) -> None:
        self.config()
        if self.tripped or self.thread is not None:
            raise RuntimeError("host memory guard cannot be restarted")
        self.thread = threading.Thread(
            target=self._run, name="cre-host-memory-guard", daemon=True
        )
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        if self.thread is not None and self.thread is not threading.current_thread():
            self.thread.join(timeout=max(1.0, self.sample_seconds + 1.5))
