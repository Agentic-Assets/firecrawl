#!/usr/bin/env python3
"""Resumable, source-checkpointed full CRE listing refresh.

Each source is collected into its own artifact, validated fail-closed, checked
against the live read-only coverage gate, dry-run through the ingestor, and then
ingested additively.  A manifest is atomically updated after every durable
transition so an interrupted run can resume without recollecting or reingesting
already completed sources.

This runner never passes --monitor, --mark-missing, --activate-status, or
--update-baseline.  It shares the normal CRE tier lock and does not manage
launchd.
"""

from __future__ import annotations

import argparse
import ctypes
from cre_posix import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, NoReturn, Self

# Script and module consumers must share lock and exception class identity.
if __name__ == "__main__":
    sys.modules["cre_checkpoint_refresh"] = sys.modules[__name__]

from checkpoint.artifact_io import atomic_write_json, file_digest
from checkpoint.errors import (
    ArtifactValidationError,
    DaumAllTargetHeld,
    DaumPartialProbeHold,
    GlobalStageError,
    RefreshError,
    SourceGuardRefusal,
)
import cre_recovery_guard_journal as recovery_guard_journal
from checkpoint.guard_stall_trace import StallStackTracer
from cre_partial_page_custody import PARTIAL_PAGE_SOURCES, partial_env_name
import cre_current_inventory_admission as current_inventory
from cre_ingest import (
    AUTHORITATIVE_INVENTORY_FEED_SOURCE_KEYS,
    BUILDOUT_SOURCE_KEYS,
    CHILD_PRESERVING_AUTHORITATIVE_FEED_SOURCE_KEYS,
    CHILD_PRESERVING_STRICT_DETAIL_SOURCE_KEYS,
    INVENTORY_ONLY_SOURCE_DEFINITIONS,
    SOURCE_TO_BROKERAGE,
    STRICT_FRESHNESS_SOURCE_KEYS,
    artifact_run_identity_from_digests,
    child_count_regressed,
    colliers_contact_preservation_is_valid,
    database_target_fingerprint_from_url,
    jll_structured_child_preservation_is_valid,
    load_db_url,
    merge_rows,
    to_inventory_only_row,
    to_row,
)
from cre_memory_guard import (
    DEFAULT_MEMORY_SAMPLE_SECONDS,
    DEFAULT_MEMORY_SUSTAIN_SECONDS,
    HostMemoryGuard,
    memory_guard_config,
)
from cre_linux_telemetry import LinuxTelemetryError, cpu_percent as linux_cpu_percent
from cre_linux_telemetry import read_cpu_ticks as read_linux_cpu_ticks
from cre_platform import windows_wsl
from cre_owned_processes import (
    COMPLETED_GROUP_EXIT_SECONDS,
    OwnedProcessGroup,
    _defer_cleanup_signals,
    _group_alive,
    settle_owned_groups,
)
from cre_performance import capture_runtime_configuration, run_observed_command
from scheduling.source_dependencies import (
    DIRECT_HTTP_SOURCES,
    requires_scraping_stack,
    stack_receipt,
    scope_requires_scraping_stack,
)
from cre_refresh_pipeline import (artifact_compute_enabled, artifact_compute_scope, compute_root, initial_preflight_binding, poll_hook, resolve_source_workers, run_artifact_compute, run_bounded_pipeline, wait_with_poll_hook)
from cre_performance_report import save_report
from recovery.settlement_retry import repeat_while_unreachable, retry_settlement_readback
from cre_resource_usage import observe_resource_usage
from cre_runtime_observability import append_incident
from cre_source_policy import load_source_policy
from cre_validate import (
    BROKERAGE_PROFILE,
    CHECKPOINT_PREFLIGHT_PROFILE,
    FULL_VALIDATION_PROFILE,
    LIFECYCLE_SCHEMA_CONTRACT_ITEMS,
    VALIDATION_AUDIT_SCOPES,
    require_audit_report,
    require_checkpoint_preflight_report,
    require_full_validation_report,
)

COLLECTOR_DIR = Path(__file__).resolve().parent
REPO_ROOT = COLLECTOR_DIR.parents[2]
DEFAULT_OUT_ROOT = COLLECTOR_DIR / "out" / "checkpoint-refresh"
SCHEMA_VERSION = 2
DEFAULT_MAX_RESUME_AGE_HOURS = 24.0
# Version-2 manifests written before the guard block was persisted were
# interpreted with this exact profile by the base release. Keep that resume
# identity stable when the current defaults change.
LEGACY_MAX_HOST_CPU_PERCENT = 80.0
LEGACY_CPU_SUSTAIN_SECONDS = 30.0
LEGACY_CPU_SAMPLE_SECONDS = 5.0
DEFAULT_MAX_HOST_CPU_PERCENT = 95.0
DEFAULT_CPU_SUSTAIN_SECONDS = 60.0
# Extra collection slots are admitted against this fixed reference, so raising
# the stop ceiling never makes slot admission more permissive.
EXTRA_SLOT_CPU_REFERENCE_PERCENT = 90.0
DEFAULT_CPU_SAMPLE_SECONDS = 2.0
# Linux CPU percentages come from cumulative kernel tick counters, so a sample
# taken after a late or slow read still averages the whole interval since the
# previous read. A starved guard thread (GIL held by a large coordinator step,
# scheduler delay, VM pause) therefore leaves no unobserved load, and the sample
# is accepted. Only a guard that has been blind for longer than this cap is
# treated as failed telemetry.
CPU_GAP_TOLERANCE_SECONDS = 120.0
# Outer owners must leave enough time for a nested worker to stop its own
# separately-sessioned collector before the worker can be force-killed.
COMMAND_INTERRUPT_GRACE_SECONDS = 15
COHORT_INTERRUPT_GRACE_SECONDS = 30
# A source artifact is only admissible when every canonical observation is
# still within this bound at the *end of collection*.  Generation membership
# alone is not a freshness guarantee: a long serial detail sweep could observe
# its first listings days before its last while still sharing one generation.
DEFAULT_MAX_OBSERVATION_AGE_HOURS = 24.0
MAX_FUTURE_CLOCK_SKEW = timedelta(minutes=5)
SOURCE_KEYS = tuple(SOURCE_TO_BROKERAGE)
TRANSACTIONS = ("sale", "lease")
COLLIERS_MAIN_FETCHES_PER_CHUNK = 2500
COLLIERS_MAIN_DETAIL_CONCURRENCY = 1
# The main Colliers sitemap is materially larger than a single Node process can
# enrich without exhausting its heap. Keep the existing bounded-process model,
# but make completion (rather than a one-chunk artifact) the checkpoint
# admission boundary. Ten chunks cover the currently observed sitemap with
# headroom; an unexpectedly larger source fails closed and can resume from its
# run-local cache on the next checkpoint attempt.
COLLIERS_MAIN_MAX_CHUNKS_PER_ATTEMPT = 10
PROPERTY_DETAIL_FRESHNESS_SOURCE_KEYS = {"avison-young"}
COHORT_EXCLUSIVE_SOURCE_KEYS = {"colliers-main"}
COHORT_JLL_SOURCE_KEYS = {"jll", "jll-investor"}
COHORT_CBRE_SOURCE_KEYS = {"cbre", "cbre-dealflow"}
FORBIDDEN_INGEST_FLAGS = {
    "--mark-missing",
    "--activate-status",
    "--no-mark-missing",
    "--update-baseline",
}


class ProcessCleanupUnknown(RefreshError):
    """Owned local work could not be proven stopped; require manual recovery."""


# Only the internal worker's known-settled return paths emit these codes.
MATTHEWS_REDIRECT_CLEANUP_UNKNOWN_EXIT = 71
COHORT_MATTHEWS_REDIRECT_CLEANUP_UNKNOWN_EXIT = 103
SETTLED_PROVIDER_STOP_EXIT = 104
PROVIDER_CLEANUP_UNKNOWN_EXIT = 105
SETTLED_PROVIDER_STOP_CODE = "SETTLED_PROVIDER_STOP"
COHORT_SETTLED_FAILURE_EXIT = 80
COHORT_SETTLED_INTERRUPT_EXIT = 81
COHORT_SETTLED_AVISON_TERMINAL_404_EXIT = 82
COHORT_SETTLED_COLLIERS_BOOTSTRAP_DENIED_EXIT = 83
KIDDER_TERMINAL_EXITS = {401: 92, 403: 93, 429: 94}
KIDDER_CLEANUP_UNKNOWN_EXIT = 95
COHORT_SETTLED_KIDDER_EXITS = {401: 96, 403: 97, 429: 98}
COHORT_KIDDER_CLEANUP_UNKNOWN_EXIT = 99
KIDDER_TERMINAL_CODE = "KIDDER_INVENTORY_HTTP_TERMINAL"
PYRAMID_GUARD_SETTLED_EXIT = 86
DAUM_ALL_HELD_SETTLED_EXIT = 87
STACK_UNAVAILABLE_SETTLED_EXIT = 88
COHORT_SETTLED_COLLIERS_RATE_LIMIT_EXIT = 89
JLL_MAIN_SEARCH_OPERATION_REJECTED_EXIT = 90
COHORT_SETTLED_JLL_MAIN_SEARCH_OPERATION_REJECTED_EXIT = 91
JLL_MAIN_SEARCH_OPERATION_REJECTED_CODE = "JLL_MAIN_SEARCH_OPERATION_REJECTED"
PYRAMID_DENIED_EXITS = {401: 76, 403: 77}
COHORT_SETTLED_PYRAMID_DENIED_EXITS = {401: 84, 403: 85}
PYRAMID_DENIED_FAILURE_CODE = "PYRAMID_HTTP_ACCESS_DENIED"
COLLIERS_MAIN_BOOTSTRAP_DENIED_EXIT_CODE = 79
COLLIERS_MAIN_RATE_LIMIT_EXIT_CODE = 88
COLLIERS_MAIN_BOOTSTRAP_FAILURE_CODE = "COLLIERS_MAIN_BOOTSTRAP_HTTP_403"
COLLIERS_MAIN_RATE_LIMIT_FAILURE_CODE = "COLLIERS_MAIN_HTTP_429"
AVISON_YOUNG_TERMINAL_404_EXIT_CODE = 78
AVISON_YOUNG_TERMINAL_FAILURE_CODE = "AVISON_YOUNG_REQUIRED_DETAIL_HTTP_404"
AVISON_YOUNG_RAW_BLOCKED_EXITS = {74: 100, 73: 101, 72: 102}
AVISON_YOUNG_BLOCKED_CODES = {
    100: "AVISON_YOUNG_ACCESS_DENIED",
    101: "AVISON_YOUNG_READ_UNSETTLED",
    102: "AVISON_YOUNG_PRIVATE_PARTIAL",
}
COHORT_SETTLED_EXIT_CODES = frozenset(
    {
        0, COHORT_SETTLED_FAILURE_EXIT, COHORT_SETTLED_INTERRUPT_EXIT,
        COHORT_SETTLED_AVISON_TERMINAL_404_EXIT, COHORT_SETTLED_COLLIERS_BOOTSTRAP_DENIED_EXIT,
        COHORT_SETTLED_COLLIERS_RATE_LIMIT_EXIT, *COHORT_SETTLED_PYRAMID_DENIED_EXITS.values(),
        *COHORT_SETTLED_KIDDER_EXITS.values(),
    }
)


def _supports_provider_pacing_exit(source: str) -> bool:
    # Every caller of the shared transport can emit these signals, including
    # the three custom Buildout dispatch paths outside current-inventory admission.
    return source in BUILDOUT_SOURCE_KEYS or source in {
        "foundry-commercial", "essex-realty", "daum-commercial", "colliers-main", "matthews",
    }


def _provider_cleanup_unknown(source: str, rc: int | None) -> bool:
    # NAI may lose cleanup confirmation but has no settled pacing stop.
    return rc == PROVIDER_CLEANUP_UNKNOWN_EXIT and (
        source == "nai-global" or _supports_provider_pacing_exit(source)
    )


def cohort_exit_proves_settlement(source: str, rc: int | None) -> bool:
    """Require source ownership for source-specific settlement receipts."""
    if rc in AVISON_YOUNG_BLOCKED_CODES:
        return source == "avison-young"
    if rc in COHORT_SETTLED_KIDDER_EXITS.values():
        return source == "kidder-mathews"
    if rc == COHORT_SETTLED_COLLIERS_RATE_LIMIT_EXIT:
        return source == "colliers-main"
    if rc == COHORT_SETTLED_JLL_MAIN_SEARCH_OPERATION_REJECTED_EXIT:
        return source == "jll"
    if rc == SETTLED_PROVIDER_STOP_EXIT:
        return _supports_provider_pacing_exit(source)
    return rc in COHORT_SETTLED_EXIT_CODES


def _cleanup_unknown_in_chain(error: BaseException | None) -> bool:
    """A later guard or evidence failure must not erase uncertain settlement."""
    from source_evidence.document_process import DocumentProcessCleanupUnknown
    pending = [error]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, (ProcessCleanupUnknown, DocumentProcessCleanupUnknown)):
            return True
        pending.extend((current.__context__, current.__cause__))
    return False


def command_local_settlement(error: BaseException) -> dict | None:
    """Keep positive local cleanup evidence through later observer/I/O errors."""
    if _cleanup_unknown_in_chain(error):
        return None
    pending = [error]
    seen = set()
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        evidence = getattr(current, "cre_local_settlement", None)
        if isinstance(evidence, dict) and evidence.get("state") == "confirmed":
            return evidence
        pending.extend((current.__context__, current.__cause__))
    return None


def _require_completed_group_settlement(group: OwnedProcessGroup) -> None:
    """After leader reap, only observe disappearance; never signal its PGID."""
    try:
        if (
            type(group.pgid) is not int
            or group.pgid <= 1
            or group.pgid != group.process.pid
            or group.pgid == os.getpgrp()
        ):
            raise ProcessCleanupUnknown("completed command group identity changed")
        if group.process.returncode is None:
            raise ProcessCleanupUnknown("completed command leader is not reaped")
        group.reaped = True
        # Observe only: a short-lived descendant may outlive the leader by a
        # few milliseconds (tsx's esbuild service on a cold cache).
        deadline = time.monotonic() + COMPLETED_GROUP_EXIT_SECONDS
        while (alive := _group_alive(group.pgid)) and time.monotonic() < deadline:
            time.sleep(0.01)
        group.gone = not alive
    except (Exception, KeyboardInterrupt) as exc:
        raise ProcessCleanupUnknown(
            "owned process cleanup_unknown after command completion"
        ) from exc
    if not group.gone:
        raise ProcessCleanupUnknown(
            "owned process cleanup_unknown: group remains after leader reap"
        )


def _raise_unsettled_dispatch(error: BaseException) -> None:
    """Preserve interrupt classification while retaining unregistered work."""
    unknown = ProcessCleanupUnknown("child dispatch or settlement is cleanup_unknown")
    if isinstance(error, KeyboardInterrupt):
        raise error from unknown
    raise unknown from error


class LockHeldError(RefreshError):
    """Shared lock acquisition or authority verification refused."""


class LockFlockBusyError(LockHeldError):
    """A nonblocking advisory flock reported contention; retry safety is unknown."""

    def __init__(self, lock_object: str) -> None:
        super().__init__("CRE lock authority is held by another process")
        self.lock_object = lock_object


class ClockOrderingPending(RefreshError):
    """A real wall timestamp is temporarily earlier than its prior event."""


class SettledIngestFailure(SourceGuardRefusal):
    """An ordinary ingest failed but its exact transaction fully rolled back."""


class LyonPartialProbeHold(SourceGuardRefusal):
    """Settled Lyon source identity output cannot be qualified."""


class NaiPartialProbeHold(SourceGuardRefusal):
    """Settled NAI source identity output cannot be qualified."""


class NaiProbeTooLarge(NaiPartialProbeHold):
    """Verified probe retained separately because it exceeds the worker budget."""


class PyramidHistoricalGuardRefusal(SourceGuardRefusal):
    """Exact source-local guard refusal with a verified transaction rollback."""


class JllImageGuardRefusal(SourceGuardRefusal):
    pass


class TranswesternImageGuardRefusal(SourceGuardRefusal):
    """The protected image multiplicity guard refused and rolled back."""


class CpuTelemetryError(GlobalStageError):
    """Host CPU usage cannot be measured safely."""


class CpuEvidenceError(CpuTelemetryError):
    """A valid required CPU observation could not be recorded."""


class CpuGuardTrip(KeyboardInterrupt):
    """The host CPU guard interrupted the refresh before sustained saturation."""


@dataclass(frozen=True)
class CpuGuardTripDetails:
    """Typed, redaction-safe reason captured before the coordinator signal."""

    reason_code: str
    reason: str
    telemetry_valid: bool
    evidence_valid: bool
    host_cpu_percent: float | None
    occurred_at: str
    context: dict[str, Any]
    owned_processes_reaped: bool = True
    host_memory_pressure_level: int | None = None


_CPU_GUARD_TRIP_REASON: str | None = None
_CPU_GUARD_TRIP_DETAILS: CpuGuardTripDetails | None = None
_CPU_GUARD_TRIP_LOCK = threading.Lock()
_RESOURCE_GUARD_SIGNAL_CLAIMED = False
_RESOURCE_GUARD_SIGNALS_FROZEN = False
_RESOURCE_GUARD_SIGNAL_LOCK = threading.Lock()
_HOST_CPU_LOAD_INFO = 3
_HOST_CPU_LOAD_INFO_COUNT = 4
_CPU_STATE_MAX = 4


def _set_cpu_guard_trip(
    reason: str,
    *,
    reason_code: str = "host_cpu_sustained",
    telemetry_valid: bool = True,
    evidence_valid: bool = True,
    host_cpu_percent: float | None = None,
    context: Mapping[str, Any] | None = None,
    owned_processes_reaped: bool = True,
    host_memory_pressure_level: int | None = None,
) -> None:
    global _CPU_GUARD_TRIP_DETAILS, _CPU_GUARD_TRIP_REASON
    with _CPU_GUARD_TRIP_LOCK:
        existing = _CPU_GUARD_TRIP_DETAILS
        if existing is not None:
            evidence_valid = evidence_valid and existing.evidence_valid
            owned_processes_reaped = (
                owned_processes_reaped and existing.owned_processes_reaped
            )
        if (
            existing is not None
            and existing.reason_code.startswith("host_memory_")
            and not reason_code.startswith("host_memory_")
        ):
            _CPU_GUARD_TRIP_DETAILS = replace(
                existing,
                evidence_valid=evidence_valid,
                owned_processes_reaped=owned_processes_reaped,
            )
            return
        _CPU_GUARD_TRIP_REASON = reason
        _CPU_GUARD_TRIP_DETAILS = CpuGuardTripDetails(
            reason_code=reason_code,
            reason=reason,
            telemetry_valid=telemetry_valid,
            evidence_valid=evidence_valid,
            host_cpu_percent=host_cpu_percent,
            occurred_at=utc_now(),
            context=dict(context or {}),
            owned_processes_reaped=owned_processes_reaped,
            host_memory_pressure_level=host_memory_pressure_level,
        )


def _peek_cpu_guard_trip() -> str | None:
    with _CPU_GUARD_TRIP_LOCK:
        return _CPU_GUARD_TRIP_REASON


def _peek_cpu_guard_trip_details() -> CpuGuardTripDetails | None:
    with _CPU_GUARD_TRIP_LOCK:
        return _CPU_GUARD_TRIP_DETAILS


def _clear_cpu_guard_trip(*, reset_signals: bool = True) -> None:
    global \
        _CPU_GUARD_TRIP_DETAILS, \
        _CPU_GUARD_TRIP_REASON, \
        _RESOURCE_GUARD_SIGNAL_CLAIMED
    global _RESOURCE_GUARD_SIGNALS_FROZEN
    with _CPU_GUARD_TRIP_LOCK:
        _CPU_GUARD_TRIP_REASON = None
        _RESOURCE_GUARD_SIGNAL_CLAIMED = False
        _CPU_GUARD_TRIP_DETAILS = None
    if reset_signals:
        with _RESOURCE_GUARD_SIGNAL_LOCK:
            _RESOURCE_GUARD_SIGNALS_FROZEN = False


def _claim_resource_guard_signal() -> bool:
    """Only the first watchdog signals, so a second trip cannot interrupt reaping."""
    global _RESOURCE_GUARD_SIGNAL_CLAIMED
    with _CPU_GUARD_TRIP_LOCK:
        if _RESOURCE_GUARD_SIGNAL_CLAIMED:
            return False
        _RESOURCE_GUARD_SIGNAL_CLAIMED = True
        return True


def _trip_host_memory_guard(
    *,
    reason_code: str,
    pressure: int | None,
    telemetry_valid: bool,
    evidence_valid: bool,
    context: Mapping[str, Any] | None = None,
) -> None:
    should_signal = _claim_resource_guard_signal()
    _set_cpu_guard_trip(
        "host memory pressure guard stopped the checkpoint run",
        reason_code=reason_code,
        telemetry_valid=telemetry_valid,
        evidence_valid=evidence_valid,
        context=context,
        host_memory_pressure_level=pressure,
    )
    if should_signal:
        _signal_resource_guard_if_active(os.getpid())


def _signal_resource_guard_if_active(pid: int) -> None:
    with _RESOURCE_GUARD_SIGNAL_LOCK:
        if not _RESOURCE_GUARD_SIGNALS_FROZEN:
            os.kill(pid, signal.SIGTERM)


def quiesce_resource_guards(
    memory_guard: HostMemoryGuard, cpu_guard: HostCpuGuard
) -> None:
    """Drain in-flight safety decisions before any terminal manifest is saved."""
    global _RESOURCE_GUARD_SIGNALS_FROZEN
    deferred_signal = False

    def defer_sigterm(_signum: int, _frame: Any) -> None:
        nonlocal deferred_signal
        deferred_signal = True

    previous = signal.signal(signal.SIGTERM, defer_sigterm)
    try:
        with _RESOURCE_GUARD_SIGNAL_LOCK:
            _RESOURCE_GUARD_SIGNALS_FROZEN = True
        memory_guard.stop_event.set()
        cpu_guard.stop_event.set()
        memory_guard.stop()
        cpu_guard.stop()
        if any(
            guard.thread is not None and guard.thread.is_alive()
            for guard in (memory_guard, cpu_guard)
        ):
            _set_cpu_guard_trip(
                "resource guard did not stop within its bounded join",
                reason_code="host_memory_telemetry_failed",
                telemetry_valid=False,
                evidence_valid=False,
            )
    finally:
        signal.signal(signal.SIGTERM, previous)
    if _peek_cpu_guard_trip() is not None:
        raise CpuGuardTrip(_peek_cpu_guard_trip())
    if deferred_signal:
        raise KeyboardInterrupt("operator interruption during resource guard shutdown")


@contextmanager
def resource_guard_boundary(memory_guard: HostMemoryGuard, cpu_guard: HostCpuGuard):
    try:
        yield
    finally:
        quiesce_resource_guards(memory_guard, cpu_guard)


class _HostCpuLoadInfo(ctypes.Structure):
    _fields_ = [("cpu_ticks", ctypes.c_uint32 * _CPU_STATE_MAX)]


def _read_darwin_cpu_ticks() -> tuple[int, int, int, int]:
    """Read Darwin user/system/idle/nice CPU ticks through Mach."""
    if sys.platform != "darwin":
        raise CpuTelemetryError(
            "host CPU guard currently requires Darwin Mach telemetry"
        )
    try:
        libsystem = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        libsystem.mach_host_self.restype = ctypes.c_uint32
        libsystem.host_statistics.argtypes = [
            ctypes.c_uint32,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint32),
        ]
        libsystem.host_statistics.restype = ctypes.c_int
        info = _HostCpuLoadInfo()
        count = ctypes.c_uint32(_HOST_CPU_LOAD_INFO_COUNT)
        result = libsystem.host_statistics(
            libsystem.mach_host_self(),
            _HOST_CPU_LOAD_INFO,
            ctypes.byref(info),
            ctypes.byref(count),
        )
    except (AttributeError, OSError) as exc:
        raise CpuTelemetryError(f"Darwin CPU telemetry unavailable: {exc}") from exc
    if result != 0 or count.value < _HOST_CPU_LOAD_INFO_COUNT:
        raise CpuTelemetryError(
            f"Mach host_statistics failed: result={result}, count={count.value}"
        )
    return tuple(int(value) for value in info.cpu_ticks)  # type: ignore[return-value]


def cpu_percent_from_ticks(previous: Sequence[int], current: Sequence[int]) -> float:
    """Compute busy CPU percentage from wrapping 32-bit Mach tick counters."""
    if len(previous) != _CPU_STATE_MAX or len(current) != _CPU_STATE_MAX:
        raise CpuTelemetryError("Darwin CPU telemetry returned an invalid tick vector")
    deltas = [
        (int(current[index]) - int(previous[index])) & 0xFFFFFFFF
        for index in range(_CPU_STATE_MAX)
    ]
    user_delta, system_delta, idle_delta, nice_delta = deltas
    total_delta = user_delta + system_delta + idle_delta + nice_delta
    if total_delta <= 0:
        raise CpuTelemetryError("Darwin CPU tick counters did not advance")
    return 100.0 * (user_delta + system_delta + nice_delta) / total_delta


@dataclass
class DarwinCpuSampler:
    read_ticks: Callable[[], tuple[int, int, int, int]] = _read_darwin_cpu_ticks
    initial_interval_seconds: float = 0.1
    previous: tuple[int, int, int, int] | None = field(default=None, init=False)

    def __call__(self) -> float:
        previous = self.previous
        if previous is None:
            previous = self.read_ticks()
            time.sleep(self.initial_interval_seconds)
        current = self.read_ticks()
        self.previous = current
        return cpu_percent_from_ticks(previous, current)


@dataclass
class LinuxCpuSampler:
    read_ticks: Callable[[], tuple[int, ...]] = read_linux_cpu_ticks
    initial_interval_seconds: float = 0.1
    previous: tuple[int, ...] | None = field(default=None, init=False)

    def __call__(self) -> float:
        try:
            previous = self.previous
            if previous is None:
                previous = self.read_ticks()
                time.sleep(self.initial_interval_seconds)
            current = self.read_ticks()
            percent = linux_cpu_percent(previous, current)
            self.previous = current
            return percent
        except LinuxTelemetryError as exc:
            raise CpuTelemetryError(str(exc)) from exc


def host_cpu_sampler(*, initial_interval_seconds: float = 0.1) -> Callable[[], float]:
    if sys.platform == "darwin":
        return DarwinCpuSampler(initial_interval_seconds=initial_interval_seconds)
    if sys.platform.startswith("linux"):
        return LinuxCpuSampler(initial_interval_seconds=initial_interval_seconds)

    def unsupported() -> float:
        raise CpuTelemetryError("host CPU telemetry unsupported on this platform")

    return unsupported


def read_host_cpu_percent() -> float:
    """Sample the native host on Darwin, or the Linux kernel/VM on Linux."""
    return host_cpu_sampler()()


def cpu_guard_actions() -> dict[str, str]:
    action = "diagnostic_only" if windows_wsl() else "interrupt_and_checkpoint"
    return {"action": action, "telemetry_failure_action": action}


@dataclass
class HostCpuGuard:
    """Fail-closed watchdog for sustained total host CPU saturation.

    The collector's subprocesses are already placed in owned process groups.
    The watchdog terminates the coordinator with SIGTERM after a sustained
    threshold breach; the existing interrupt path then reaps the active source
    group, writes a resumable manifest, and releases the canonical CRE lock.
    """

    log_path: Path
    max_percent: float = DEFAULT_MAX_HOST_CPU_PERCENT
    sustain_seconds: float = DEFAULT_CPU_SUSTAIN_SECONDS
    sample_seconds: float = DEFAULT_CPU_SAMPLE_SECONDS
    # Required admission allows kernel counters to advance before its first read.
    sampler: Callable[[], float] = field(
        default_factory=lambda: host_cpu_sampler(initial_interval_seconds=2.0)
    )
    coordinator_pid: int = field(default_factory=os.getpid)
    incident_log_path: Path | None = None
    incident_context: dict[str, Any] = field(default_factory=dict)
    high_since: float | None = field(default=None, init=False)
    previous_observed: float | None = field(default=None, init=False)
    diagnostic_allowance_seconds: float = field(default=0.0, init=False)
    last_incident_snapshot: dict[str, Any] | None = field(default=None, init=False)
    dispatch_cpu: tuple[float, float] | None = field(default=None, init=False)
    # Look-back evidence for the run: one summary record is written at stop,
    # and each high episode that clears below the sustain window is recorded.
    samples: int = field(default=0, init=False)
    peak_percent: float = field(default=0.0, init=False)
    high_episodes: int = field(default=0, init=False)
    longest_high_seconds: float = field(default=0.0, init=False)
    episode_peak_percent: float = field(default=0.0, init=False)
    gap_count: int = field(default=0, init=False)
    max_gap_seconds: float = field(default=0.0, init=False)
    summary_written: bool = field(default=False, init=False)
    stall_tracer: StallStackTracer | None = field(default=None, init=False)
    stop_event: threading.Event = field(default_factory=threading.Event, init=False)
    thread: threading.Thread | None = field(default=None, init=False)

    def config(self) -> dict[str, float | str]:
        config = {
            "max_host_cpu_percent": self.max_percent,
            "sustain_seconds": self.sustain_seconds,
            "sample_seconds": self.sample_seconds,
            **cpu_guard_actions(),
        }
        if sys.platform.startswith("linux"):
            config["telemetry_scope"] = "linux_kernel_or_vm_not_windows_host"
        return config

    def observe(
        self,
        percent: float,
        *,
        observed_monotonic: float,
        gap_tolerated: bool = False,
    ) -> str | None:
        self._validate_clock(observed_monotonic)
        if self.previous_observed is not None and (
            observed_monotonic <= self.previous_observed
            or (
                not gap_tolerated
                and observed_monotonic - self.previous_observed
                > self.sample_seconds * 1.5 + self.diagnostic_allowance_seconds
            )
        ):
            raise CpuTelemetryError(
                "host CPU observation time stale (observe gap "
                f"{observed_monotonic - self.previous_observed:.3f}s)")
        try:
            valid = (
                not isinstance(percent, bool)
                and math.isfinite(percent)
                and 0.0 <= percent <= 100.0
            )
        except (TypeError, ValueError, OverflowError):
            valid = False
        if not valid:
            raise CpuTelemetryError(f"invalid host CPU percentage: {percent!r}")
        self.previous_observed = observed_monotonic
        self.diagnostic_allowance_seconds = 0.0
        if percent < self.max_percent:
            self.high_since = None
            return None
        if self.high_since is None:
            self.high_since = observed_monotonic
            return None
        elapsed = observed_monotonic - self.high_since
        if elapsed < self.sustain_seconds:
            return None
        return (
            f"host CPU remained at or above {self.max_percent:.1f}% for "
            f"{self.sustain_seconds:.1f} seconds; latest sample {percent:.1f}%"
        )

    @staticmethod
    def _validate_clock(value: float) -> None:
        try:
            valid = (
                not isinstance(value, bool)
                and isinstance(value, (int, float))
                and math.isfinite(value)
            )
        except (TypeError, ValueError, OverflowError):
            valid = False
        if not valid:
            raise CpuTelemetryError("host CPU observation clock invalid")

    def _write_record(
        self,
        *,
        state: str,
        percent: float | None = None,
        reason: str | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            record: dict[str, Any] = {
                "observed_at": utc_now(),
                "state": state,
                "max_host_cpu_percent": self.max_percent,
            }
            if extra:
                record.update(extra)
            if percent is not None:
                record["host_cpu_percent"] = round(percent, 2)
            if reason is not None:
                record["reason"] = reason
            if state == "tripped":
                details = _peek_cpu_guard_trip_details()
                if details is not None:
                    record.update(
                        reason_code=details.reason_code,
                        telemetry_valid=details.telemetry_valid,
                        evidence_valid=details.evidence_valid,
                    )
            if self.incident_context:
                record["context"] = dict(self.incident_context)
            if self.last_incident_snapshot is not None:
                record["incident_snapshot"] = dict(self.last_incident_snapshot)
            with self.log_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, sort_keys=True) + "\n")
                handle.flush()
        except Exception as exc:  # Required evidence must fail closed.
            raise CpuEvidenceError("host CPU guard log unavailable") from exc

    def _track_look_back(
        self,
        percent: float,
        observed: float,
        *,
        was_high: bool,
        high_started: float | None,
        gap: float | None,
    ) -> None:
        self.samples += 1
        self.peak_percent = max(self.peak_percent, percent)
        if gap is not None:
            self.gap_count += 1
            self.max_gap_seconds = max(self.max_gap_seconds, gap)
        if self.high_since is not None:
            if not was_high:
                self.high_episodes += 1
                self.episode_peak_percent = percent
            else:
                self.episode_peak_percent = max(self.episode_peak_percent, percent)
            self.longest_high_seconds = max(
                self.longest_high_seconds, observed - self.high_since)
        elif was_high and high_started is not None:
            self.longest_high_seconds = max(
                self.longest_high_seconds, observed - high_started)

    def _write_summary(self) -> None:
        """Best-effort end-of-run record; shutdown never fails on it."""
        if self.summary_written or self.samples == 0:
            return
        self.summary_written = True
        try:
            self._write_record(
                state="summary",
                extra={
                    "samples": self.samples,
                    "peak_host_cpu_percent": round(self.peak_percent, 2),
                    "high_episodes": self.high_episodes,
                    "longest_high_seconds": round(self.longest_high_seconds, 1),
                    "gap_tolerated_count": self.gap_count,
                    "max_gap_seconds": round(self.max_gap_seconds, 1),
                    "sustain_seconds": self.sustain_seconds,
                },
            )
        except Exception:  # noqa: BLE001 - evidence only; stopping must not fail
            pass

    def sample_once(self) -> float:
        was_high = self.high_since is not None
        started = time.monotonic()
        self._validate_clock(started)
        if self.previous_observed is not None and started < self.previous_observed:
            raise CpuTelemetryError("host CPU read clock moved backward")
        percent = self.sampler()
        observed = time.monotonic()
        self._validate_clock(observed)
        # The required sampler deliberately waits two seconds only on its first
        # read. These are after-return checks, not a native-call hard deadline.
        read_budget = min(1.0, self.sample_seconds)
        if self.previous_observed is None:
            read_budget += 2.0
        read_seconds = observed - started
        previous = self.previous_observed
        slow_read = read_seconds > read_budget
        if read_seconds < 0.0 or (slow_read and previous is None):
            raise CpuTelemetryError("host CPU read time stale")
        # A late or slow read on Linux is not host overload and not a telemetry
        # failure: the tick counters are cumulative, so the sample averages the
        # whole gap. Accept any valid in-range sample up to the tolerance cap,
        # record the gap, and let the normal sustained-threshold rule decide.
        # Darwin and arbitrary sampler implementations keep the strict rule.
        gap = observed - previous if previous is not None else 0.0
        limit = self.sample_seconds * 1.5 + self.diagnostic_allowance_seconds
        gap_tolerated = False
        if previous is not None and (gap > limit or slow_read):
            try:
                sample_ok = (not isinstance(percent, bool)
                             and isinstance(percent, (int, float))
                             and math.isfinite(percent)
                             and 0 <= percent <= 100)
            except (TypeError, ValueError, OverflowError):
                sample_ok = False
            refused = [
                name for name, hit in (
                    ("non_linux_sampler", not sys.platform.startswith("linux")
                     or not isinstance(self.sampler, LinuxCpuSampler)),
                    ("gap_over_cap", gap > CPU_GAP_TOLERANCE_SECONDS),
                    ("invalid_sample", not sample_ok),
                ) if hit
            ]
            if refused:
                # Name the exact refusal so a trip is diagnosable from the
                # journal alone: which rule refused, and by how much.
                raise CpuTelemetryError(
                    ("host CPU read time stale" if slow_read
                     else "host CPU observation time stale")
                    + f" (gap {gap:.3f}s, read {read_seconds:.3f}s, limit {limit:.3f}s, "
                    + f"refused_by={','.join(refused)})")
            stale = f"read {read_seconds:.3f}s" if slow_read else f"observation gap {gap:.3f}s"
            self._write_record(state="gap_tolerated", percent=percent,
                               reason=f"stale {stale}; cumulative counters cover the gap")
            gap_tolerated = True
        high_started = self.high_since
        reason = self.observe(
            percent, observed_monotonic=observed, gap_tolerated=gap_tolerated)
        self._track_look_back(
            percent, observed, was_high=was_high, high_started=high_started,
            gap=gap if gap_tolerated else None)
        if self.high_since is not None or gap_tolerated:
            self.dispatch_cpu = None
        if (
            not was_high
            and self.high_since is not None
            and self.incident_log_path is not None
        ):
            if self.stall_tracer is not None:
                self.stall_tracer.arm(extra_seconds=3.0)  # snapshot runs two subprocesses
            self.last_incident_snapshot = append_incident(
                self.incident_log_path,
                host_cpu_percent=percent,
                max_host_cpu_percent=self.max_percent,
                context=self.incident_context,
            )
            finished = time.monotonic()
            self._validate_clock(finished)
            if finished < observed:
                raise CpuTelemetryError("host CPU diagnostic clock moved backward")
            # Incident capture permits two one-second subprocesses. Allow only
            # its measured time (capped with small overhead), for the next gap.
            self.diagnostic_allowance_seconds = min(2.5, finished - observed)
        state = "high" if self.high_since is not None else "ok"
        try:
            if was_high and self.high_since is None and high_started is not None:
                self._write_record(
                    state="high_cleared", percent=percent,
                    reason=(f"high for {observed - high_started:.1f}s, "
                            f"peak {self.episode_peak_percent:.1f}%, below the "
                            f"{self.sustain_seconds:.0f}s sustain window"))
            self._write_record(state=state, percent=percent, reason=reason)
        except Exception as exc:  # Adapters must not silently end monitoring.
            raise CpuEvidenceError("host CPU guard log unavailable") from exc
        if reason is not None:
            self._trip(reason, percent=percent)
        elif self.high_since is None and not gap_tolerated:
            self.dispatch_cpu = observed, percent
        return percent

    def _trip(
        self,
        reason: str,
        *,
        percent: float | None = None,
        reason_code: str = "host_cpu_sustained",
        telemetry_valid: bool = True,
        evidence_valid: bool = True,
        signal_coordinator: bool = True,
    ) -> None:
        self.dispatch_cpu = None
        should_signal = signal_coordinator and _claim_resource_guard_signal()
        _set_cpu_guard_trip(
            reason,
            reason_code=reason_code,
            telemetry_valid=telemetry_valid,
            evidence_valid=evidence_valid,
            host_cpu_percent=percent,
            context=self.incident_context,
        )
        try:
            self._write_record(state="tripped", percent=percent, reason=reason)
        except Exception as exc:  # noqa: BLE001 - stopping must survive required-log failure
            detail = (
                str(exc) if isinstance(exc, CpuTelemetryError) else type(exc).__name__
            )
            reason = f"{reason}; {detail}"
            _set_cpu_guard_trip(
                reason,
                reason_code="host_cpu_evidence_failed",
                telemetry_valid=telemetry_valid,
                evidence_valid=False,
                host_cpu_percent=percent,
                context=self.incident_context,
            )
        finally:
            # Termination is unconditional. Evidence writes can fail under the
            # same disk-pressure conditions in which fail-closed behavior is
            # most important.
            try:
                if should_signal:
                    _signal_resource_guard_if_active(self.coordinator_pid)
            except ProcessLookupError:
                pass

    def _run(self) -> None:
        # Stacks of every thread land beside the guard log if a tick is late.
        self.stall_tracer = StallStackTracer(
            self.log_path.parent / "guard-stall-stacks.txt",
            stall_seconds=self.sample_seconds + 1.5)
        try:
            self._run_loop()
        finally:
            self.stall_tracer.close()

    def _run_loop(self) -> None:
        while True:
            self.stall_tracer.arm()
            if self.stop_event.wait(self.sample_seconds):
                return
            try:
                self.sample_once()
            except Exception as exc:  # noqa: BLE001 - every required sampler failure stops work
                evidence_failure = isinstance(exc, CpuEvidenceError)
                detail = (
                    str(exc)
                    if isinstance(exc, CpuTelemetryError)
                    else type(exc).__name__
                )
                self._trip(
                    f"host CPU telemetry failed closed: {detail}",
                    reason_code="host_cpu_evidence_failed"
                    if evidence_failure
                    else "host_cpu_telemetry_failed",
                    telemetry_valid=evidence_failure,
                    evidence_valid=not evidence_failure,
                )
                return
            if _peek_cpu_guard_trip() is not None:
                return

    def start(self) -> None:
        if self.thread is not None and self.thread.is_alive():
            raise RuntimeError("host CPU guard is already running")
        self.stop_event.clear()
        self.thread = threading.Thread(
            target=self._run,
            name="cre-host-cpu-guard",
            daemon=True,
        )
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        if self.thread is not None and self.thread is not threading.current_thread():
            self.thread.join(timeout=max(1.0, self.sample_seconds + 1.0))
        if self.thread is None or not self.thread.is_alive():
            self._write_summary()


def collection_limit(
    workers: int, cpu: HostCpuGuard, memory: HostMemoryGuard,
) -> Callable[[], int] | None:
    """Use completed guard observations for extra slots, never poll the host here."""
    if workers <= 2 or not sys.platform.startswith("linux") or windows_wsl():
        return None
    if str(COLLECTOR_DIR.parent) not in sys.path:
        sys.path.insert(0, str(COLLECTOR_DIR.parent))
    from limits_and_budgets import CRE_EXTRA_SLOT_RESERVES

    def available_slots() -> int:
        cpu_sample, memory_sample = cpu.dispatch_cpu, memory.dispatch_memory
        if cpu_sample is None or memory_sample is None:
            return 2
        now = time.monotonic()
        if not (0 <= now - cpu_sample[0] <= 1.5 * cpu.sample_seconds
                and 0 <= now - memory_sample[0] <= 1.5 * memory.sample_seconds):
            return 2
        for slots, reserve, margin in CRE_EXTRA_SLOT_RESERVES:
            if memory_sample[1] >= reserve and cpu_sample[1] < min(cpu.max_percent, EXTRA_SLOT_CPU_REFERENCE_PERCENT) - margin:
                return min(workers, slots)
        return 2

    return available_slots


def run_cpu_guard_preflight(cpu_guard: HostCpuGuard) -> float:
    """Take the admission sample and preserve resource-guard exit semantics."""
    try:
        return cpu_guard.sample_once()
    except Exception as exc:  # Admission has the same fail-closed contract.
        evidence_failure = isinstance(exc, CpuEvidenceError)
        detail = str(exc) if isinstance(exc, CpuTelemetryError) else type(exc).__name__
        reason = f"host CPU guard preflight failed closed: {detail}"
        cpu_guard._trip(
            reason,
            reason_code="host_cpu_evidence_failed"
            if evidence_failure
            else "host_cpu_telemetry_failed",
            telemetry_valid=evidence_failure,
            evidence_valid=not evidence_failure,
            signal_coordinator=False,
        )
        raise CpuGuardTrip(reason) from exc


def set_cpu_guard_context(
    cpu_guard: HostCpuGuard,
    *,
    phase: str,
    source: str | None = None,
    active_operation: str | None = None,
) -> None:
    """Attach only structured stage identifiers to incident evidence."""
    context: dict[str, Any] = {
        "phase": phase,
        "active_operation": active_operation or phase,
        "child_pid": os.getpid(),
        "process_group": os.getpgrp(),
    }
    if source is not None:
        context["source"] = source
    cpu_guard.incident_context = context


def _resource_stop_phase(
    manifest: Mapping[str, Any],
    context: Mapping[str, Any],
) -> tuple[str, str, str | None]:
    """Resolve the actual active boundary without treating `collect` broadly."""
    raw_phase = str(context.get("phase") or "unknown")
    source = context.get("source")
    source_value = source if isinstance(source, str) and source else None
    configured = (manifest.get("config") or {}).get("sources") or []
    if source_value is None and len(configured) == 1 and isinstance(configured[0], str):
        source_value = configured[0]
    if raw_phase in {"preflight", "healthcheck", "pre_validation"}:
        return (
            "preflight",
            str(context.get("active_operation") or raw_phase),
            source_value,
        )
    if raw_phase != "collect":
        return (
            raw_phase,
            str(context.get("active_operation") or raw_phase),
            source_value,
        )

    sources = manifest.get("sources")
    checkpoint = (
        sources.get(source_value)
        if isinstance(sources, Mapping) and source_value is not None
        else None
    )
    state = checkpoint.get("state") if isinstance(checkpoint, Mapping) else None
    if state == "collecting":
        return "collection", "source_collection", source_value
    if state == "validated":
        return "gate", "source_gate", source_value
    if state == "gated":
        return "dry_run", "source_dry_run", source_value
    return "preflight", "source_collection_preflight", source_value


def resource_stop_record(
    manifest: Mapping[str, Any],
    details: CpuGuardTripDetails,
) -> dict[str, Any]:
    """Build the child-to-series typed stop contract after owned cleanup."""
    phase, active_operation, source = _resource_stop_phase(manifest, details.context)
    record = {
        "schema_version": 1,
        "reason_code": details.reason_code,
        "phase": phase,
        "active_operation": active_operation,
        "source": source,
        "generation_id": manifest.get("run_id"),
        "telemetry_valid": details.telemetry_valid,
        "evidence_valid": details.evidence_valid,
        "host_cpu_percent": (
            round(details.host_cpu_percent, 2)
            if details.host_cpu_percent is not None
            else None
        ),
        "occurred_at": details.occurred_at,
        "recorded_at": utc_now(),
        "owned_processes_reaped": details.owned_processes_reaped,
    }
    if details.reason_code.startswith("host_memory_"):
        record["host_memory_pressure_level"] = details.host_memory_pressure_level
    return record


def checkpoint_sigterm_handler(_signum: int, _frame: Any) -> None:
    """Route supervisor termination through the guarded interrupt cleanup path.

    The normal SIGTERM default exits immediately and skips ``SharedLock``'s
    lease-aware release.  Raising KeyboardInterrupt lets ``run_command`` first
    reap any owned collector process group, then lets main persist an
    interrupted manifest before its lock context exits.
    """
    # A signal can interrupt the main thread while it owns the trip lock.
    # Inspect recorded resource state only after ordinary stack unwinding.
    raise KeyboardInterrupt


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def parse_iso8601(value: Any, *, field: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ArtifactValidationError(f"{field} must be a nonempty ISO-8601 timestamp")
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ArtifactValidationError(f"{field} is not valid ISO-8601") from exc
    if parsed.tzinfo is None:
        raise ArtifactValidationError(f"{field} must include a timezone")
    return parsed.astimezone(timezone.utc)


def sha256_file(path: Path) -> str:
    if poll_hook() is not None:
        return run_artifact_compute(compute_root(path), "hash", {"path": str(path)})["sha256"]
    return file_digest(path)


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, raw_tmp = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    tmp = Path(raw_tmp)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        tmp.unlink(missing_ok=True)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _lock_owner(lock_dir: Path) -> int | None:
    try:
        first = (lock_dir / "pid").read_text(encoding="utf-8").split()[0]
        return int(first)
    except (FileNotFoundError, IndexError, ValueError, OSError):
        return None


def _lock_lease(lock_dir: Path) -> str | None:
    try:
        token = (lock_dir / "lease").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return token or None


BENCHMARK_ACTIVE_MARKER = "capacity-benchmark-active.json"
BENCHMARK_QUARANTINE_MARKER = "capacity-benchmark-quarantine.json"
OPERATOR_RECOVERY_LEASE_PREFIX = "operator-recovery-required:"
LOCK_AUTHORITY_SUFFIX = ".authority"
# This guard belongs to the explicit operator-only quarantine archive protocol.
# Its mere presence blocks every normal acquire/reclaim path until the same
# protocol has durably finished or safely resumed the paired archive.
QUARANTINE_RECOVERY_GUARD = ".cre-quarantine-recovery.json"
# Kept beside the lock while a batch owes its one full audit (recovery/batch_audit.py).
PENDING_BATCH_AUDIT = ".batch-audit-pending.json"
# Unlike the authority record, this synchronizer is never archived, renamed,
# or replaced.  Every normal acquisition and the explicit quarantine recovery
# transaction holds its flock while it reasons about the canonical authority
# namespace.  That closes the otherwise unavoidable guard-check/authority-move
# handoff window.
QUARANTINE_RECOVERY_SYNC_SUFFIX = ".recovery-sync"


def quarantine_recovery_sync_path(lock_path: Path) -> Path:
    """Return the stable synchronization file for one canonical CRE lock."""
    return lock_path.with_name(f"{lock_path.name}{QUARANTINE_RECOVERY_SYNC_SUFFIX}")


def acquire_quarantine_recovery_sync(lock_path: Path) -> int:
    """Take the persistent no-follow flock shared by acquire and recovery.

    The file intentionally persists after its creator exits.  We validate the
    opened descriptor against its pathname after taking the nonblocking flock;
    a replacement is therefore a fail-closed error, not a synchronization
    object we might accidentally trust.
    """
    lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    parent = lock_path.parent.lstat()
    if (
        not stat.S_ISDIR(parent.st_mode)
        or parent.st_uid != os.geteuid()
        or parent.st_mode & 0o022
    ):
        raise LockHeldError("CRE lock parent directory is unsafe")
    sync_path = quarantine_recovery_sync_path(lock_path)
    descriptor = -1
    try:
        try:
            descriptor = os.open(
                sync_path,
                os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
            )
        except FileExistsError:
            descriptor = os.open(sync_path, os.O_RDWR | os.O_NOFOLLOW)
        observed = os.fstat(descriptor)
        if (
            not stat.S_ISREG(observed.st_mode)
            or observed.st_nlink != 1
            or observed.st_uid != os.geteuid()
            or stat.S_IMODE(observed.st_mode) != 0o600
        ):
            raise LockHeldError("CRE quarantine recovery synchronizer is unsafe")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise LockFlockBusyError("recovery_synchronizer") from exc
        named = sync_path.lstat()
        if (
            not stat.S_ISREG(named.st_mode)
            or named.st_nlink != 1
            or named.st_uid != os.geteuid()
            or stat.S_IMODE(named.st_mode) != 0o600
            or (named.st_dev, named.st_ino) != (observed.st_dev, observed.st_ino)
        ):
            raise LockHeldError("CRE quarantine recovery synchronizer changed")
        return descriptor
    except BaseException:
        if descriptor >= 0:
            os.close(descriptor)
        raise


def release_quarantine_recovery_sync(descriptor: int) -> None:
    """Release a synchronization descriptor acquired by the helper above."""
    if descriptor < 0:
        return
    try:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)


@dataclass(frozen=True)
class _AuthorityReclaimState:
    """Durable authority record for an in-progress stale-directory handoff."""

    owner: int | None
    token: str | None
    generation: str | None
    recovery_required: bool
    source_identity: tuple[int, int]
    # 0 is not legacy, 1 is the original sentinel still at `.reclaim`, and
    # 2 is the fsynced post-move state with the sentinel at its forensic path.
    legacy_guard: int = 0


def _lock_requires_operator_recovery(lock_dir: Path) -> bool:
    lease = _lock_lease(lock_dir)
    return bool(lease and lease.startswith(OPERATOR_RECOVERY_LEASE_PREFIX))


def _lock_interlocked(lock_dir: Path) -> bool:
    """Any marker entry or inspection error conservatively prevents removal."""
    for name in (BENCHMARK_ACTIVE_MARKER, BENCHMARK_QUARANTINE_MARKER):
        try:
            (lock_dir / name).lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return True
        return True
    return False


def _lock_directory_identity(lock_dir: Path) -> tuple[int, int]:
    observed = lock_dir.lstat()
    if not stat.S_ISDIR(observed.st_mode):
        raise LockHeldError("CRE lock is not a real directory")
    return observed.st_dev, observed.st_ino


def _lock_path_is_absent(lock_dir: Path) -> bool:
    """Only a missing directory entry is absent; dangling symlinks are stops."""
    try:
        lock_dir.lstat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def canonical_shared_lock_dir(repo_root: Path = REPO_ROOT) -> Path:
    """Resolve the primary checkout's CRE lock, including from a worktree."""
    common_git_dir = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    primary_checkout = Path(common_git_dir).resolve().parent
    return (
        primary_checkout
        / "scripts"
        / "firecrawl-ops"
        / "cre_collector"
        / "out"
        / "daily"
        / ".cre.lock"
    )


def checkpoint_lock_dir(lock_dir_override: str | None) -> Path:
    """Return the one shared CRE lock, rejecting split-lock overrides."""
    canonical = canonical_shared_lock_dir().resolve()
    if lock_dir_override is None:
        return canonical
    supplied = Path(lock_dir_override).expanduser().resolve()
    if supplied != canonical:
        raise RefreshError(
            "--lock-dir must resolve to the canonical shared CRE lock; "
            f"expected {canonical}, got {supplied}"
        )
    return canonical


@dataclass
class SharedLock:
    path: Path
    recovery_required: bool = False
    preserve_recovery_on_acquire_failure: bool = False
    held: bool = False
    # Only a collection run, which audits first, or a holder that writes no
    # listing data may take the lock while a stopped batch owes its full audit.
    allow_pending_batch_audit: bool = False
    lease_token: str | None = field(default=None, init=False)
    directory_identity: tuple[int, int] | None = field(default=None, init=False)
    benchmark_marker_identity: tuple[int, int] | None = field(default=None, init=False)
    retain_on_exit: bool = field(default=False, init=False)
    partial_directory_identity: tuple[int, int] | None = field(default=None, init=False)
    authority_fd: int = field(default=-1, init=False)
    authority_identity: tuple[int, int] | None = field(default=None, init=False)
    authority_token: str | None = field(default=None, init=False)
    authority_generation: str | None = field(default=None, init=False)
    authority_recovery_required: bool = field(default=False, init=False)
    authority_locked: bool = field(default=False, init=False)
    authority_initializing: bool = field(default=False, init=False)
    recovery_sync_fd: int = field(default=-1, init=False)

    @property
    def authority_path(self) -> Path:
        return self.path.with_name(f"{self.path.name}{LOCK_AUTHORITY_SUFFIX}")

    @staticmethod
    def _safe_authority_bytes(descriptor: int) -> bytes:
        """Read one bounded, regular, no-link authority record."""
        observed = os.fstat(descriptor)
        if not stat.S_ISREG(observed.st_mode) or observed.st_nlink != 1:
            raise LockHeldError("CRE lock authority is unsafe")
        raw = os.pread(descriptor, 512, 0)
        if len(raw) >= 512:
            raise LockHeldError("CRE lock authority is oversized")
        return raw

    @staticmethod
    def _authority_fields(descriptor: int) -> tuple[int, str, str, bool] | None:
        return SharedLock._authority_fields_bytes(SharedLock._safe_authority_bytes(descriptor))

    @staticmethod
    def _authority_fields_bytes(raw: bytes) -> tuple[int, str, str, bool] | None:
        if not raw.strip():
            return None
        try:
            parts = raw.decode("utf-8").strip().split()
        except UnicodeDecodeError as exc:
            raise LockHeldError("CRE lock authority is malformed") from exc
        if parts == ["v1", "neutral"]:
            return 0, "", "", False
        if len(parts) == 3:
            # The former ephemeral sidecar format. It is readable only so a
            # stale legacy directory can migrate under the new held flock.
            pid_raw, token, generation = parts
            recovery_required = generation.startswith(OPERATOR_RECOVERY_LEASE_PREFIX)
        elif len(parts) == 5 and parts[0] == "v1":
            _, pid_raw, token, generation, state = parts
            if state not in {"normal", "recovery-required"}:
                raise LockHeldError("CRE lock authority is malformed")
            recovery_required = state == "recovery-required"
        else:
            raise LockHeldError("CRE lock authority is malformed")
        try:
            pid = int(pid_raw)
        except ValueError as exc:
            raise LockHeldError("CRE lock authority has an invalid owner") from exc
        if (
            pid <= 0
            or re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token) is None
            or re.fullmatch(
                rf"(?:{re.escape(OPERATOR_RECOVERY_LEASE_PREFIX)})?[A-Za-z0-9_-]{{32,128}}",
                generation,
            )
            is None
        ):
            raise LockHeldError("CRE lock authority is malformed")
        return pid, token, generation, recovery_required

    def _authority_fd_matches_path(self) -> bool:
        if (
            self.authority_fd < 0
            or self.authority_identity is None
            or not self.authority_locked
        ):
            return False
        try:
            opened = os.fstat(self.authority_fd)
            named = self.authority_path.lstat()
            if (
                not stat.S_ISREG(named.st_mode)
                or named.st_nlink != 1
                or (opened.st_dev, opened.st_ino) != self.authority_identity
                or (named.st_dev, named.st_ino) != self.authority_identity
            ):
                return False
            return True
        except OSError:
            return False

    def _authority_is_current(self) -> bool:
        if (
            not self._authority_fd_matches_path()
            or self.authority_token is None
            or self.authority_generation is None
            or self.authority_initializing
        ):
            return False
        try:
            fields = self._authority_fields(self.authority_fd)
        except (LockHeldError, OSError):
            return False
        if fields is None:
            return False
        owner, token, generation, recovery_required = fields
        return (
            owner == os.getpid()
            and token == self.authority_token
            and generation == self.authority_generation
            and recovery_required == self.authority_recovery_required
        )

    def _require_authority(self) -> None:
        if not self._authority_is_current():
            raise LockHeldError("CRE lock authority changed before mutation")

    def _authority_payload(self) -> bytes:
        if self.authority_token is None or self.authority_generation is None:
            raise LockHeldError("CRE lock authority is not initialized")
        state = "recovery-required" if self.authority_recovery_required else "normal"
        return (
            f"v1 {os.getpid()} {self.authority_token} "
            f"{self.authority_generation} {state}\n"
        ).encode()

    def _write_owned_authority(self) -> None:
        if not self._authority_fd_matches_path():
            raise LockHeldError("CRE lock authority changed before initialization")
        os.ftruncate(self.authority_fd, 0)
        os.lseek(self.authority_fd, 0, os.SEEK_SET)
        payload = memoryview(self._authority_payload())
        while payload:
            written = os.write(self.authority_fd, payload)
            if written <= 0:
                raise OSError("CRE lock authority write was short")
            payload = payload[written:]
        os.fsync(self.authority_fd)
        self.authority_initializing = False
        self._require_authority()

    def _write_neutral_authority(self) -> None:
        """Publish a durable reusable sidecar before a legacy-contention stop."""
        if not self._authority_fd_matches_path():
            raise LockHeldError("CRE lock authority changed before initialization")
        os.ftruncate(self.authority_fd, 0)
        os.lseek(self.authority_fd, 0, os.SEEK_SET)
        payload = memoryview(b"v1 neutral\n")
        while payload:
            written = os.write(self.authority_fd, payload)
            if written <= 0:
                raise OSError("CRE lock authority write was short")
            payload = payload[written:]
        os.fsync(self.authority_fd)

    @staticmethod
    def _authority_is_neutral(fields: tuple[int, str, str, bool]) -> bool:
        return fields == (0, "", "", False)

    def _require_authority_hold(self) -> None:
        if not self._authority_fd_matches_path():
            raise LockHeldError("CRE lock authority changed before mutation")

    def _verified_interrupted_legacy_reclaim(
        self, authority: tuple[int, str, str, bool]
    ) -> bool:
        """Recognize only the old protocol's safely resumable partial residue.

        Versions before the tombstone handoff created an empty ``.reclaim``
        directory and then recursively deleted the canonical lock.  A process
        death could leave just ``pid`` or ``lease`` behind.  Accept that exact
        residue only when the held, normal authority identifies a dead owner,
        the marker is an empty real directory, and every remaining lock entry
        is a regular no-follow file consistent with that authority.  Anything
        else remains an operator stop.
        """
        owner, _token, generation, recovery_required = authority
        if (
            self._authority_is_neutral(authority)
            or recovery_required
            or _pid_alive(owner)
        ):
            return False
        legacy_guard = self.path.with_name(f"{self.path.name}.reclaim")
        try:
            guard_fd = os.open(
                legacy_guard, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            )
        except OSError:
            return False
        try:
            guard_stat = os.fstat(guard_fd)
            named_guard = legacy_guard.lstat()
            if (
                not stat.S_ISDIR(guard_stat.st_mode)
                or (guard_stat.st_dev, guard_stat.st_ino)
                != (named_guard.st_dev, named_guard.st_ino)
                or os.listdir(guard_fd)
            ):
                return False
        except OSError:
            return False
        finally:
            os.close(guard_fd)
        return self._verified_interrupted_legacy_source(authority)

    def _verified_interrupted_legacy_source(
        self, authority: tuple[int, str, str, bool]
    ) -> bool:
        """Validate the old partial pid/lease residue without its sentinel."""
        owner, _token, generation, recovery_required = authority
        if (
            self._authority_is_neutral(authority)
            or recovery_required
            or _pid_alive(owner)
        ):
            return False
        try:
            lock_fd = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            return False
        try:
            observed = os.fstat(lock_fd)
            if _lock_directory_identity(self.path) != (
                observed.st_dev,
                observed.st_ino,
            ):
                return False
            entries = set(os.listdir(lock_fd))
            if not entries.issubset({"pid", "lease"}):
                return False
            for name in entries:
                descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=lock_fd)
                try:
                    entry = os.fstat(descriptor)
                    raw_bytes = os.read(descriptor, 512)
                    raw = raw_bytes.decode("utf-8").strip()
                    if (
                        not stat.S_ISREG(entry.st_mode)
                        or entry.st_nlink != 1
                        or len(raw_bytes) >= 512
                        or os.read(descriptor, 1)
                    ):
                        return False
                except (OSError, UnicodeDecodeError):
                    return False
                finally:
                    os.close(descriptor)
                if name == "pid":
                    try:
                        if int(raw.split()[0]) != owner:
                            return False
                    except (IndexError, ValueError):
                        return False
                elif raw != generation:
                    return False
            return True
        except OSError:
            return False
        finally:
            os.close(lock_fd)

    @staticmethod
    def _authority_reclaim_state(descriptor: int) -> _AuthorityReclaimState | None:
        return SharedLock._authority_reclaim_state_bytes(SharedLock._safe_authority_bytes(descriptor))

    @staticmethod
    def _authority_reclaim_state_bytes(raw: bytes) -> _AuthorityReclaimState | None:
        try:
            parts = raw.decode("utf-8").strip().split()
        except UnicodeDecodeError as exc:
            raise LockHeldError("CRE lock authority is malformed") from exc
        if not parts or parts[:2] != ["v1", "reclaiming"]:
            return None
        if len(parts) != 9:
            raise LockHeldError("CRE lock authority reclaim state is malformed")
        _, _, mode, owner_raw, token, generation, dev_raw, ino_raw, legacy_raw = parts
        if mode == "neutral":
            if (owner_raw, token, generation) != ("-", "-", "-"):
                raise LockHeldError("CRE lock authority reclaim state is malformed")
            owner = None
            token_value = generation_value = None
        elif mode == "bound":
            try:
                owner = int(owner_raw)
            except ValueError as exc:
                raise LockHeldError(
                    "CRE lock authority reclaim state is malformed"
                ) from exc
            if (
                owner <= 0
                or re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token) is None
                or re.fullmatch(r"[A-Za-z0-9_-]{32,128}", generation) is None
            ):
                raise LockHeldError("CRE lock authority reclaim state is malformed")
            token_value, generation_value = token, generation
        else:
            raise LockHeldError("CRE lock authority reclaim state is malformed")
        try:
            identity = (int(dev_raw), int(ino_raw))
        except ValueError as exc:
            raise LockHeldError(
                "CRE lock authority reclaim state is malformed"
            ) from exc
        if identity[0] < 0 or identity[1] <= 0 or legacy_raw not in {"0", "1", "2"}:
            raise LockHeldError("CRE lock authority reclaim state is malformed")
        return _AuthorityReclaimState(
            owner=owner,
            token=token_value,
            generation=generation_value,
            recovery_required=False,
            source_identity=identity,
            legacy_guard=int(legacy_raw),
        )

    def _write_authority_bytes(self, payload: bytes) -> None:
        if not self._authority_fd_matches_path():
            raise LockHeldError("CRE lock authority changed before initialization")
        os.ftruncate(self.authority_fd, 0)
        os.lseek(self.authority_fd, 0, os.SEEK_SET)
        remaining = memoryview(payload)
        while remaining:
            written = os.write(self.authority_fd, remaining)
            if written <= 0:
                raise OSError("CRE lock authority write was short")
            remaining = remaining[written:]
        os.fsync(self.authority_fd)

    def _write_reclaim_state(self, state: _AuthorityReclaimState) -> None:
        if state.owner is None:
            mode, owner, token, generation = "neutral", "-", "-", "-"
        else:
            mode, owner, token, generation = (
                "bound",
                str(state.owner),
                state.token,
                state.generation,
            )
        payload = (
            f"v1 reclaiming {mode} {owner} {token} {generation} "
            f"{state.source_identity[0]} {state.source_identity[1]} "
            f"{int(state.legacy_guard)}\n"
        ).encode()
        self._write_authority_bytes(payload)

    def _restore_reclaim_authority(self, state: _AuthorityReclaimState) -> None:
        if state.owner is None:
            payload = b"v1 neutral\n"
        else:
            payload = (
                f"v1 {state.owner} {state.token} {state.generation} normal\n"
            ).encode()
        self._write_authority_bytes(payload)

    def _fsync_lock_parent(self) -> None:
        parent_fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(parent_fd)
        finally:
            os.close(parent_fd)

    def _legacy_guard_forensic_path(self, state: _AuthorityReclaimState) -> Path:
        if state.owner is None or state.token is None:
            raise LockHeldError("CRE legacy reclaim state is malformed")
        tombstone = self.path.with_name(f"{self.path.name}.reclaim")
        return tombstone.with_name(f"{tombstone.name}.legacy-guard.{state.token}")

    @staticmethod
    def _empty_real_directory(path: Path) -> bool:
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            return False
        try:
            opened = os.fstat(descriptor)
            named = path.lstat()
            return (
                stat.S_ISDIR(opened.st_mode)
                and (opened.st_dev, opened.st_ino) == (named.st_dev, named.st_ino)
                and not os.listdir(descriptor)
            )
        except OSError:
            return False
        finally:
            os.close(descriptor)

    def _resume_reclaim_state(self, state: _AuthorityReclaimState) -> None:
        """Finish a previously fsynced rename/delete handoff under this flock."""
        self._require_authority_hold()
        if state.recovery_required:
            raise LockHeldError("CRE recovery-required reclaim state cannot resume")
        if state.owner is not None and _pid_alive(state.owner):
            raise LockHeldError(f"CRE reclaim source has live owner pid {state.owner}")
        tombstone = self.path.with_name(f"{self.path.name}.reclaim")
        try:
            canonical_identity = _lock_directory_identity(self.path)
        except FileNotFoundError:
            canonical_identity = None
        try:
            tombstone_identity = _lock_directory_identity(tombstone)
        except FileNotFoundError:
            tombstone_identity = None

        if canonical_identity is not None:
            if canonical_identity != state.source_identity:
                raise LockHeldError("CRE reclaim source directory changed")
            if _lock_interlocked(self.path) or _lock_requires_operator_recovery(
                self.path
            ):
                raise LockHeldError("CRE reclaim source requires operator recovery")
            if state.owner is None:
                owner = _lock_owner(self.path)
                if owner is None or _pid_alive(owner):
                    raise LockHeldError("CRE reclaim source owner changed")
            elif state.legacy_guard:
                legacy_authority = (
                    state.owner,
                    state.token or "",
                    state.generation or "",
                    False,
                )
                if not self._verified_interrupted_legacy_source(legacy_authority):
                    raise LockHeldError("CRE reclaim legacy source changed")
            elif (
                _lock_owner(self.path) != state.owner
                or _lock_lease(self.path) != state.generation
            ):
                raise LockHeldError("CRE reclaim source owner or lease changed")
            if state.legacy_guard:
                forensic = self._legacy_guard_forensic_path(state)
                if state.legacy_guard == 1:
                    if tombstone_identity is not None:
                        if (
                            not self._empty_real_directory(tombstone)
                            or forensic.exists()
                        ):
                            raise LockHeldError(
                                "CRE reclaim tombstone path is occupied"
                            )
                        os.rename(tombstone, forensic)
                        self._fsync_lock_parent()
                    else:
                        if not self._empty_real_directory(forensic):
                            raise LockHeldError("CRE reclaim legacy guard changed")
                        # A predecessor may have performed this rename and
                        # crashed before its parent fsync. Acknowledge it
                        # durably before advancing the sidecar phase.
                        self._fsync_lock_parent()
                    state = replace(state, legacy_guard=2)
                    self._write_reclaim_state(state)
                elif state.legacy_guard == 2:
                    if tombstone_identity is not None or not self._empty_real_directory(
                        forensic
                    ):
                        raise LockHeldError("CRE reclaim legacy guard changed")
                else:
                    raise LockHeldError("CRE reclaim legacy state is malformed")
            elif tombstone_identity is not None:
                raise LockHeldError("CRE reclaim tombstone path is occupied")
            os.rename(self.path, tombstone)
            if _lock_directory_identity(tombstone) != state.source_identity:
                raise LockHeldError("CRE reclaim tombstone changed during handoff")
            self._fsync_lock_parent()
            tombstone_identity = state.source_identity
        elif (
            tombstone_identity is not None
            and tombstone_identity != state.source_identity
        ):
            raise LockHeldError("CRE reclaim tombstone changed")
        elif canonical_identity is not None and tombstone_identity is not None:
            raise LockHeldError("CRE reclaim has both canonical and tombstone paths")

        if tombstone_identity is not None:
            if _lock_interlocked(tombstone) or _lock_requires_operator_recovery(
                tombstone
            ):
                raise LockHeldError("CRE reclaim tombstone requires operator recovery")
            shutil.rmtree(tombstone)
            self._fsync_lock_parent()
        else:
            # A prior process can have removed the exact tombstone and died
            # before its parent fsync.  Do not clear the durable reclaim record
            # until this successor has made that deletion durable as well.
            self._fsync_lock_parent()
        self._require_authority_hold()
        self._restore_reclaim_authority(state)

    def _begin_reclaim_state(
        self,
        authority: tuple[int, str, str, bool],
        original_identity: tuple[int, int],
        *,
        legacy_guard: bool,
    ) -> None:
        tombstone = self.path.with_name(f"{self.path.name}.reclaim")
        try:
            tombstone.lstat()
        except FileNotFoundError:
            pass
        else:
            if not legacy_guard:
                raise LockHeldError("CRE reclaim tombstone path is occupied")
        if self._authority_is_neutral(authority):
            state = _AuthorityReclaimState(
                owner=None,
                token=None,
                generation=None,
                recovery_required=False,
                source_identity=original_identity,
                legacy_guard=1 if legacy_guard else 0,
            )
        else:
            state = _AuthorityReclaimState(
                owner=authority[0],
                token=authority[1],
                generation=authority[2],
                recovery_required=False,
                source_identity=original_identity,
                legacy_guard=1 if legacy_guard else 0,
            )
        if legacy_guard:
            # This sentinel originated under the pre-authority protocol. Make
            # its verified namespace presence durable before acknowledging it
            # in phase one of the persistent reclaim state.
            self._fsync_lock_parent()
        self._write_reclaim_state(state)
        self._resume_reclaim_state(state)

    def _reclaim_stale_directory_before_authority_commit(self) -> None:
        """Reclaim a verified stale directory through a durable sidecar state."""
        self._require_authority_hold()
        try:
            original_identity = _lock_directory_identity(self.path)
        except FileNotFoundError:
            prior = self._authority_fields(self.authority_fd)
            if prior is None:
                raise LockHeldError("CRE lock authority is malformed")
            if not self._authority_is_neutral(prior):
                # A prior release may have removed the directory but crashed
                # before persisting that deletion. Never publish a successor
                # generation over that observed absence until it is durable.
                # A freshly-created neutral sidecar has no prior directory to
                # acknowledge and must still be able to retain a recovery
                # stop if its initial lock write fails.
                self._fsync_lock_parent()
            return
        if _lock_interlocked(self.path):
            raise LockHeldError(
                f"CRE benchmark interlock requires operator recovery: {self.path}"
            )
        if _lock_requires_operator_recovery(self.path):
            raise LockHeldError(f"CRE lock requires operator recovery: {self.path}")
        owner = _lock_owner(self.path)
        authority = self._authority_fields(self.authority_fd)
        if authority is None:
            raise LockHeldError("CRE lock authority is malformed")
        interrupted_legacy_reclaim = self._verified_interrupted_legacy_reclaim(
            authority
        )
        if owner is None and not interrupted_legacy_reclaim:
            raise LockHeldError("CRE lock is held (owner is starting)")
        if owner is not None and _pid_alive(owner):
            raise LockHeldError(f"CRE lock is held (live owner pid {owner})")
        current = _lock_owner(self.path)
        if (
            _lock_interlocked(self.path)
            or _lock_directory_identity(self.path) != original_identity
            or (not interrupted_legacy_reclaim and current is None)
            or (
                interrupted_legacy_reclaim
                and not self._verified_interrupted_legacy_reclaim(authority)
            )
        ):
            raise LockHeldError("CRE lock changed or became interlocked during reclaim")
        if current is not None and _pid_alive(current):
            raise LockHeldError(f"CRE lock became live during reclaim (pid {current})")
        self._begin_reclaim_state(
            authority,
            original_identity,
            legacy_guard=interrupted_legacy_reclaim,
        )

    def _claim_authority(self, generation: str) -> None:
        """Take the persistent sidecar without committing a successor yet.

        A newly-created sidecar is first made durable as ``v1 neutral``.  That
        matters for a live legacy directory: we must leave a reusable,
        versioned authority behind even though no directory or sidecar state is
        ours to mutate.  A non-neutral generation is not published until any
        matching stale directory was removed and its parent directory fsynced.
        Thus a process crash in that gap leaves the *previous* generation plus
        no directory, which a later flock holder can safely supersede.
        """
        token = secrets.token_urlsafe(32)
        descriptor = -1
        created = False
        try:
            try:
                descriptor = os.open(
                    self.authority_path,
                    os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                )
                created = True
            except FileExistsError:
                descriptor = os.open(self.authority_path, os.O_RDWR | os.O_NOFOLLOW)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise LockFlockBusyError("authority") from exc
            observed = os.fstat(descriptor)
            self.authority_fd = descriptor
            self.authority_identity = (observed.st_dev, observed.st_ino)
            self.authority_locked = True
            descriptor = -1
            if not self._authority_fd_matches_path():
                raise LockHeldError("CRE lock authority changed before acquisition")
            reclaim_state = self._authority_reclaim_state(self.authority_fd)
            if reclaim_state is not None:
                self._resume_reclaim_state(reclaim_state)
            prior = self._authority_fields(self.authority_fd)
            if created:
                # Keep the exact held descriptor available to a candidate
                # controller if neutral initialization itself faults.  No other
                # process can observe or mutate it while this flock is held.
                self.authority_token = token
                self.authority_generation = generation
                self.authority_recovery_required = self.recovery_required
                self.authority_initializing = True
                self._write_neutral_authority()
                prior = self._authority_fields(self.authority_fd)
            if prior is None:
                raise LockHeldError("CRE lock authority is malformed")
            if prior is not None and prior[3]:
                raise LockHeldError("CRE lock authority requires operator recovery")
            if not self._authority_is_neutral(prior):
                try:
                    _lock_directory_identity(self.path)
                except FileNotFoundError:
                    pass
                else:
                    directory_owner = _lock_owner(self.path)
                    directory_lease = _lock_lease(self.path)
                    if (directory_owner, directory_lease) != (
                        prior[0],
                        prior[2],
                    ) and not self._verified_interrupted_legacy_reclaim(prior):
                        raise LockHeldError(
                            "CRE lock authority is not a verified stale generation"
                        )
            if not created:
                self.authority_token = token
                self.authority_generation = generation
                self.authority_recovery_required = self.recovery_required
                self.authority_initializing = True
            os.fchmod(self.authority_fd, 0o600)
        finally:
            if descriptor >= 0:
                os.close(descriptor)

    def _release_authority(self) -> None:
        try:
            if self.authority_fd >= 0 and self.authority_locked:
                fcntl.flock(self.authority_fd, fcntl.LOCK_UN)
        finally:
            if self.authority_fd >= 0:
                os.close(self.authority_fd)
            self.authority_fd = -1
            self.authority_identity = None
            self.authority_token = None
            self.authority_generation = None
            self.authority_recovery_required = False
            self.authority_locked = False
            self.authority_initializing = False

    def _record_created_directory(self) -> None:
        """Bind partial recovery to this just-created directory before I/O."""
        self._require_authority()
        directory_fd = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            observed = os.fstat(directory_fd)
            identity = (observed.st_dev, observed.st_ino)
            if _lock_directory_identity(self.path) != identity:
                raise LockHeldError("CRE newly-created lock directory changed")
            if os.listdir(directory_fd):
                raise LockHeldError("CRE newly-created lock directory is not empty")
            self.partial_directory_identity = identity
        finally:
            os.close(directory_fd)

    def acquire(self) -> None:
        # fcntl.flock does NOT coordinate between a macOS host and a
        # container reached through an OrbStack bind mount: a host process
        # and a container process have both been observed holding
        # LOCK_EX|LOCK_NB on the same file at once (see
        # LOCK_AUTHORITY_RECOVERY.md and
        # docs/firecrawl-ops/c10-live-calibration-jll-run-2026-09-16.md).
        # CRE_LOCK_DOMAIN_UNTRUSTED marks a process as running in a lock
        # domain that cannot be trusted to cooperate with the canonical
        # lock's flock protocol (e.g. the generic C10 Linux runner
        # container). Refuse before any filesystem mutation, including the
        # quarantine-recovery synchronizer flock below.
        untrusted_domain = os.environ.get("CRE_LOCK_DOMAIN_UNTRUSTED", "")
        if untrusted_domain:
            raise LockHeldError(
                "CRE lock refused: CRE_LOCK_DOMAIN_UNTRUSTED="
                f"{untrusted_domain!r} marks this process as running in an "
                "untrusted lock domain (fcntl.flock does not coordinate "
                "across a macOS host / container bind mount). Acquiring the "
                "canonical CRE lock here is unsafe; run lock-holding work "
                "only on a host in the same trusted lock domain as every "
                "other cooperating CRE process."
            )
        # Keep this flock for the full lifetime of the canonical lock.  The
        # operator-only paired archive takes the same flock before publishing
        # its guard, so no process can create a fresh authority/lock between a
        # guard observation and the authority handoff.
        self.recovery_sync_fd = acquire_quarantine_recovery_sync(self.path)
        guard_path = self.path.parent / QUARANTINE_RECOVERY_GUARD
        try:
            guard_path.lstat()
        except FileNotFoundError:
            pass
        except OSError as exc:
            release_quarantine_recovery_sync(self.recovery_sync_fd)
            self.recovery_sync_fd = -1
            raise LockHeldError("CRE quarantine recovery guard is unsafe") from exc
        else:
            # Recovery retains a completed, identity-bound journal rather than
            # unlinking evidence.  Import lazily to avoid the recovery module's
            # dependency on this canonical lock implementation at import time.
            try:
                from cre_quarantine_recovery import completed_guard_evidence_is_valid

                completed = recovery_guard_journal.completed_allows_acquire(
                    guard_path,
                    self.path,
                    validate_completed=completed_guard_evidence_is_valid,
                )
            except Exception:
                completed = False
            if not completed:
                release_quarantine_recovery_sync(self.recovery_sync_fd)
                self.recovery_sync_fd = -1
                raise LockHeldError(
                    "CRE quarantine recovery requires operator completion"
                )
        if not self.allow_pending_batch_audit and os.path.lexists(
            self.path.with_name(PENDING_BATCH_AUDIT)
        ):
            release_quarantine_recovery_sync(self.recovery_sync_fd)
            self.recovery_sync_fd = -1
            raise LockHeldError(
                "a stopped batch still owes its full database audit; "
                "the next collection run settles it before any other write"
            )
        lease_token = secrets.token_urlsafe(32)
        if self.recovery_required:
            lease_token = f"{OPERATOR_RECOVERY_LEASE_PREFIX}{lease_token}"
        self.lease_token = lease_token
        try:
            self._claim_authority(lease_token)
            self._reclaim_stale_directory_before_authority_commit()
            self._write_owned_authority()
            self._acquire_with_authority()
        except BaseException:
            if not (
                self.recovery_required
                and self.preserve_recovery_on_acquire_failure
                and (
                    self.partial_directory_identity is not None
                    or (self.authority_initializing and _lock_path_is_absent(self.path))
                )
            ):
                self._release_authority()
                release_quarantine_recovery_sync(self.recovery_sync_fd)
                self.recovery_sync_fd = -1
                self.lease_token = None
            raise

    def _acquire_with_authority(self) -> None:
        try:
            self.path.mkdir(mode=0o700)
            self._record_created_directory()
        except FileExistsError:
            raise LockHeldError("CRE lock directory changed before acquisition")
        if self.lease_token is None:
            raise LockHeldError("CRE lock has no authority-bound lease")
        lease_token = self.lease_token
        try:
            atomic_write_text(self.path / "lease", f"{lease_token}\n")
            atomic_write_text(
                self.path / "pid",
                f"{os.getpid()} {int(datetime.now(timezone.utc).timestamp())}\n",
            )
        except Exception:
            preserve = (
                self.recovery_required
                and self.preserve_recovery_on_acquire_failure
                and _lock_lease(self.path) == lease_token
            )
            if (
                not preserve
                and _lock_lease(self.path) == lease_token
                and not _lock_interlocked(self.path)
            ):
                shutil.rmtree(self.path, ignore_errors=True)
            raise
        self.directory_identity = _lock_directory_identity(self.path)
        # Persist newly created authority/lock pathnames before admission.
        # A failed acknowledgement leaves held=False and the crash fence armed.
        parent_fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(parent_fd)
        finally:
            os.close(parent_fd)
        self.partial_directory_identity = None
        self.retain_on_exit = False
        self.held = True

    def _owned_directory_fd(self) -> int:
        self._require_authority()
        if (
            not self.held
            or self.lease_token is None
            or _lock_owner(self.path) != os.getpid()
            or _lock_lease(self.path) != self.lease_token
        ):
            raise LockHeldError(
                "CRE lock ownership changed before benchmark interlock update"
            )
        fd = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        opened = os.fstat(fd)
        try:
            if (
                opened.st_dev,
                opened.st_ino,
            ) != self.directory_identity or _lock_directory_identity(
                self.path
            ) != self.directory_identity:
                raise LockHeldError(
                    "CRE lock directory changed before benchmark interlock update"
                )
        except BaseException:
            os.close(fd)
            raise
        return fd

    def arm_benchmark(self, evidence: Mapping[str, Any]) -> None:
        """Durably block reclamation before a worker can possibly start."""
        directory_fd = self._owned_directory_fd()
        try:
            marker_fd = os.open(
                BENCHMARK_ACTIVE_MARKER,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=directory_fd,
            )
            try:
                os.fchmod(marker_fd, 0o600)
                opened = os.fstat(marker_fd)
                self.benchmark_marker_identity = (opened.st_dev, opened.st_ino)
                payload = (
                    json.dumps(dict(evidence), sort_keys=True, allow_nan=False) + "\n"
                ).encode()
                remaining = memoryview(payload)
                while remaining:
                    written = os.write(marker_fd, remaining)
                    if written <= 0:
                        raise OSError("benchmark interlock write was short")
                    remaining = remaining[written:]
                os.fsync(marker_fd)
            finally:
                os.close(marker_fd)
            os.fsync(directory_fd)
            parent_fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(parent_fd)
            finally:
                os.close(parent_fd)
            if _lock_directory_identity(self.path) != self.directory_identity:
                raise LockHeldError("CRE lock directory changed while arming benchmark")
        finally:
            os.close(directory_fd)

    def disarm_benchmark(self) -> None:
        """Clear only this owner's active marker after durable idle evidence."""
        directory_fd = self._owned_directory_fd()
        try:
            try:
                os.stat(
                    BENCHMARK_QUARANTINE_MARKER,
                    dir_fd=directory_fd,
                    follow_symlinks=False,
                )
            except FileNotFoundError:
                pass
            else:
                raise LockHeldError(
                    "CRE benchmark quarantine requires operator recovery"
                )
            observed = os.stat(
                BENCHMARK_ACTIVE_MARKER, dir_fd=directory_fd, follow_symlinks=False
            )
            if (
                self.benchmark_marker_identity != (observed.st_dev, observed.st_ino)
                or not stat.S_ISREG(observed.st_mode)
                or observed.st_nlink != 1
            ):
                raise LockHeldError("CRE benchmark interlock changed before disarm")
            os.unlink(BENCHMARK_ACTIVE_MARKER, dir_fd=directory_fd)
            try:
                os.fsync(directory_fd)
            except BaseException:
                # A failed durability acknowledgement must leave a visible stop.
                marker_fd = os.open(
                    BENCHMARK_ACTIVE_MARKER,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=directory_fd,
                )
                os.close(marker_fd)
                raise
            self.benchmark_marker_identity = None
        finally:
            os.close(directory_fd)

    def retain_for_operator_recovery(self) -> None:
        """Keep this verified lease on context exit when publication has failed.

        This is deliberately process-local: an operator-visible marker remains
        the durable recovery boundary, while a dead owner without a marker can
        still use the ordinary stale-lock reclaim path.
        """
        directory_fd = self._owned_directory_fd()
        try:
            self.retain_on_exit = True
        finally:
            os.close(directory_fd)

    @staticmethod
    def _owned_lease(directory_fd: int) -> str | None:
        descriptor = os.open("lease", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory_fd)
        try:
            observed = os.fstat(descriptor)
            if not stat.S_ISREG(observed.st_mode) or observed.st_nlink != 1:
                raise LockHeldError("CRE recovery lease is unsafe")
            value = os.read(descriptor, 512).decode("utf-8").strip()
            if os.read(descriptor, 1):
                raise LockHeldError("CRE recovery lease is oversized")
            return value or None
        finally:
            os.close(descriptor)

    @staticmethod
    def _replace_owned_text(directory_fd: int, name: str, value: str) -> None:
        temporary = f".{name}.{secrets.token_urlsafe(16)}.tmp"
        descriptor = -1
        try:
            descriptor = os.open(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=directory_fd,
            )
            os.fchmod(descriptor, 0o600)
            remaining = memoryview(f"{value}\n".encode("utf-8"))
            while remaining:
                written = os.write(descriptor, remaining)
                if written <= 0:
                    raise OSError("CRE recovery lease write was short")
                remaining = remaining[written:]
            os.fsync(descriptor)
            os.close(descriptor)
            descriptor = -1
            os.replace(
                temporary,
                name,
                src_dir_fd=directory_fd,
                dst_dir_fd=directory_fd,
            )
            os.fsync(directory_fd)
        finally:
            if descriptor >= 0:
                os.close(descriptor)
            try:
                os.unlink(temporary, dir_fd=directory_fd)
            except FileNotFoundError:
                pass

    @staticmethod
    def _replace_owned_lease(directory_fd: int, value: str) -> None:
        SharedLock._replace_owned_text(directory_fd, "lease", value)

    @staticmethod
    def _owned_pid(directory_fd: int) -> int | None:
        descriptor = os.open("pid", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory_fd)
        try:
            observed = os.fstat(descriptor)
            if not stat.S_ISREG(observed.st_mode) or observed.st_nlink != 1:
                raise LockHeldError("CRE recovery pid is unsafe")
            first = os.read(descriptor, 512).decode("utf-8").split()[0]
            return int(first)
        finally:
            os.close(descriptor)

    def recover_partial_acquire(self) -> None:
        """Finish only this instance's exact, newly-created recovery lock."""
        identity = self.partial_directory_identity
        if not self.recovery_required or self.held:
            raise LockHeldError("CRE partial recovery lock is not owned")
        if identity is None:
            if not self.authority_initializing:
                raise LockHeldError("CRE partial recovery lock is not owned")
            self._write_owned_authority()
            self._acquire_with_authority()
            if not self.held:
                raise LockHeldError("CRE authority recovery did not acquire the lock")
            return
        self._require_authority()
        directory_fd = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            opened = os.fstat(directory_fd)
            if (opened.st_dev, opened.st_ino) != identity or _lock_directory_identity(
                self.path
            ) != identity:
                raise LockHeldError("CRE partial recovery lock directory changed")
            entries = os.listdir(directory_fd)
            temporary_entries: list[str] = []
            for name in entries:
                if name in {"lease", "pid"}:
                    continue
                if not (
                    name.startswith((".lease.", ".pid.")) and name.endswith(".tmp")
                ):
                    raise LockHeldError(
                        "CRE partial recovery lock contains unexpected entry"
                    )
                observed = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                if not stat.S_ISREG(observed.st_mode) or observed.st_nlink != 1:
                    raise LockHeldError(
                        "CRE partial recovery lock contains unsafe entry"
                    )
                temporary_entries.append(name)
            lease = self._owned_lease(directory_fd) if "lease" in entries else None
            if lease is None:
                lease = self.authority_generation
                if lease is None:
                    raise LockHeldError("CRE partial recovery authority is malformed")
                self._replace_owned_lease(directory_fd, lease)
            if lease != self.authority_generation or not lease.startswith(
                OPERATOR_RECOVERY_LEASE_PREFIX
            ):
                raise LockHeldError("CRE partial recovery lease is not recoverable")
            for name in temporary_entries:
                os.unlink(name, dir_fd=directory_fd)
            self.lease_token = lease
            try:
                pid = self._owned_pid(directory_fd)
            except FileNotFoundError:
                pid = None
            if pid is None:
                self._replace_owned_text(
                    directory_fd,
                    "pid",
                    f"{os.getpid()} {int(datetime.now(timezone.utc).timestamp())}",
                )
            elif pid != os.getpid():
                raise LockHeldError("CRE partial recovery lock owner changed")
            os.fsync(directory_fd)
            if _lock_directory_identity(self.path) != identity:
                raise LockHeldError("CRE partial recovery lock directory changed")
            parent_fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(parent_fd)
            finally:
                os.close(parent_fd)
            if _lock_directory_identity(self.path) != identity:
                raise LockHeldError("CRE partial recovery lock directory changed")
            self.directory_identity = identity
            self.retain_on_exit = False
            self.held = True
            self.partial_directory_identity = None
        finally:
            os.close(directory_fd)

    def _update_authority_generation(
        self, generation: str, *, recovery_required: bool
    ) -> None:
        self._require_authority()
        original_generation = self.authority_generation
        original_recovery = self.authority_recovery_required
        self.authority_generation = generation
        self.authority_recovery_required = recovery_required
        try:
            self._write_owned_authority()
        except BaseException:
            self.authority_generation = original_generation
            self.authority_recovery_required = original_recovery
            raise

    def clear_recovery_requirement(self) -> None:
        """Durably make a successfully restored candidate lease reclaimable."""
        if not self.recovery_required:
            return
        directory_fd = self._owned_directory_fd()
        try:
            replacement = secrets.token_urlsafe(32)
            self._replace_owned_lease(directory_fd, replacement)
            if self._owned_lease(directory_fd) != replacement:
                raise LockHeldError("CRE recovery lease changed while clearing")
            if _lock_directory_identity(self.path) != self.directory_identity:
                raise LockHeldError(
                    "CRE lock directory changed while clearing recovery"
                )
            self._update_authority_generation(replacement, recovery_required=False)
            self.lease_token = replacement
            self.recovery_required = False
        finally:
            os.close(directory_fd)

    def release(self) -> None:
        try:
            directory_fd = self._owned_directory_fd()
        except (LockHeldError, OSError):
            directory_fd = -1
        try:
            try:
                if (
                    directory_fd >= 0
                    and self.lease_token is not None
                    and self._owned_lease(directory_fd) == self.lease_token
                    and not _lock_interlocked(self.path)
                    and self.benchmark_marker_identity is None
                    and not self.retain_on_exit
                    and not self.recovery_required
                    and _lock_directory_identity(self.path) == self.directory_identity
                ):
                    shutil.rmtree(self.path, ignore_errors=True)
            except (LockHeldError, OSError):
                pass
        finally:
            if directory_fd >= 0:
                os.close(directory_fd)
        self.held = False
        self.lease_token = None
        self.directory_identity = None
        self._release_authority()
        release_quarantine_recovery_sync(self.recovery_sync_fd)
        self.recovery_sync_fd = -1

    def __enter__(self) -> Self:
        self.acquire()
        return self

    @_defer_cleanup_signals()
    def __exit__(self, _exc_type, _exc, _tb) -> None:
        details = _peek_cpu_guard_trip_details()
        # Finally blocks can replace an unknown-cleanup exception with an
        # operator interrupt. Retain its uncertainty across that entire chain.
        cleanup_unknown = _cleanup_unknown_in_chain(_exc)
        if cleanup_unknown or (
            details is not None and not details.owned_processes_reaped
        ):
            # Preserve the existing fail-closed operator recovery lease. A new
            # foreground owner must not overlap a possibly surviving group.
            self.retain_on_exit = True
            directory_fd = -1
            recovery_errors = []
            try:
                try:
                    directory_fd = self._owned_directory_fd()
                except Exception as exc:  # noqa: BLE001
                    recovery_errors.append(exc)
                # Fence stale reclaim before the atomic lease rename. Failure
                # of either independent record must not skip the other fence.
                try:
                    self._update_authority_generation(
                        self.lease_token, recovery_required=True
                    )
                except Exception as exc:  # noqa: BLE001
                    recovery_errors.append(exc)
                if directory_fd >= 0:
                    token = OPERATOR_RECOVERY_LEASE_PREFIX + secrets.token_urlsafe(32)
                    try:
                        self._replace_owned_lease(directory_fd, token)
                        self.lease_token = token
                        self.recovery_required = True
                        self._update_authority_generation(token, recovery_required=True)
                    except Exception as exc:  # noqa: BLE001
                        recovery_errors.append(exc)
            finally:
                if directory_fd >= 0:
                    os.close(directory_fd)
                self.release()
            if recovery_errors:
                raise ProcessCleanupUnknown(
                    "owned process cleanup_unknown; operator recovery evidence failed"
                ) from recovery_errors[0]
            return
        self.release()


def build_collect_argv(
    source: str,
    output: Path,
    *,
    page_cap: int = 0,
    concurrency: int = 3,
    transactions: Sequence[str] = TRANSACTIONS,
) -> list[str]:
    if source not in SOURCE_KEYS:
        raise ValueError(f"unknown source: {source}")
    selected_transactions = tuple(transactions)
    if not selected_transactions or any(
        transaction not in TRANSACTIONS for transaction in selected_transactions
    ):
        raise ValueError(f"invalid transaction selection: {selected_transactions}")
    transaction_arg = (
        "both"
        if selected_transactions == TRANSACTIONS
        else selected_transactions[0]
        if len(selected_transactions) == 1
        else None
    )
    if transaction_arg is None:
        raise ValueError(
            "transaction selection must be sale, lease, or canonical sale+lease"
        )
    return [
        "npx",
        "tsx",
        "collect.ts",
        f"--source={source}",
        f"--transaction={transaction_arg}",
        "--max-items=0",
        f"--page-cap={page_cap}",
        f"--concurrency={concurrency}",
        f"--out={output}",
    ]


def build_cohort_collect_worker_argv(
    source: str,
    output: Path,
    *,
    run_dir: Path,
    attempt_log: Path,
    attempt_number: int,
    generation_started_at: str,
    page_cap: int,
    concurrency: int,
    transactions: Sequence[str],
    daum_verified_subset: bool = False,
    daum_subset_policy: str = "tenure-only-v1",
) -> list[str]:
    """Build the no-manifest collection worker command for one source.

    The checkpoint coordinator is the sole manifest writer.  This child only
    collects an artifact (and writes source-local logs/cache), so a failed or
    interrupted child cannot publish a partial checkpoint transition.
    """
    return [
        sys.executable,
        str(Path(__file__).resolve()),
        "--_cohort-collect-source",
        source,
        "--_cohort-run-dir",
        str(run_dir),
        "--_cohort-output",
        str(output),
        "--_cohort-attempt-log",
        str(attempt_log),
        "--_cohort-attempt-number",
        str(attempt_number),
        "--_cohort-generation-started-at",
        generation_started_at,
        "--page-cap",
        str(page_cap),
        "--concurrency",
        str(concurrency),
        "--transactions",
        "both" if tuple(transactions) == TRANSACTIONS else transactions[0],
    ] + (["--admit-daum-verified-subset"] if daum_verified_subset else []) + (
        ["--daum-subset-policy", daum_subset_policy] if daum_verified_subset else [])


def build_gate_argv(
    artifact: Path,
    output: Path,
    env_file: str | None,
    *,
    expected_db_target_sha256: str | None = None,
) -> list[str]:
    argv = [
        sys.executable,
        "cre_gate.py",
        "--in",
        str(artifact),
        "--apply",
        "--strict",
        "--out",
        str(output),
    ]
    if env_file:
        argv.extend(["--env-file", env_file])
    if expected_db_target_sha256:
        argv.extend(["--expected-db-target-sha256", expected_db_target_sha256])
    return argv


def build_ingest_dry_run_argv(
    artifact: Path,
    sql_dir: Path,
    *,
    require_strict_freshness: bool = False,
) -> list[str]:
    argv = [
        sys.executable,
        "cre_ingest.py",
        "--in",
        str(artifact),
        "--dry-run",
        "--keep-artifacts",
        str(sql_dir),
        "--skip-post-commit-summary",
    ]
    if require_strict_freshness:
        argv.append("--require-strict-freshness")
    return argv


def build_ingest_argv(
    artifact: Path,
    env_file: str | None,
    *,
    require_strict_freshness: bool = False,
    expected_db_target_sha256: str | None = None,
) -> list[str]:
    argv = [
        sys.executable,
        "cre_ingest.py",
        "--in",
        str(artifact),
        "--skip-post-commit-summary",
    ]
    if require_strict_freshness:
        argv.append("--require-strict-freshness")
    if env_file:
        argv.extend(["--env-file", env_file])
    if expected_db_target_sha256:
        argv.extend(["--expected-db-target-sha256", expected_db_target_sha256])
    if FORBIDDEN_INGEST_FLAGS.intersection(argv):
        raise AssertionError("additive ingest argv contains a forbidden flag")
    return argv


def build_validate_argv(
    output: Path,
    env_file: str | None,
    *,
    expected_db_target_sha256: str | None = None,
    expected_artifact_run_key: str | None = None,
    expected_ingest_attempt: str | None = None,
    expected_settlement_source: str | None = None,
    expected_settlement_generation: str | None = None,
    profile: str = FULL_VALIDATION_PROFILE,
    brokerage: str | None = None,
    transwestern_image_state: bool = False,
) -> list[str]:
    if not isinstance(profile, str) or profile not in VALIDATION_AUDIT_SCOPES:
        raise ValueError("unknown validation profile")
    if (brokerage is not None) != (profile == BROKERAGE_PROFILE):
        raise ValueError("a brokerage audit must name its brokerage")
    if expected_artifact_run_key is not None and profile != FULL_VALIDATION_PROFILE and not (
        brokerage == "transwestern" and transwestern_image_state
    ):
        raise ValueError("artifact recovery requires full validation")
    if transwestern_image_state and (
        brokerage not in (None, "transwestern") or not expected_artifact_run_key
        or not expected_db_target_sha256
    ):
        raise ValueError("Transwestern image state requires bound full or Transwestern validation")
    argv = [
        sys.executable,
        "cre_validate.py",
        "--format",
        "json",
        "--out",
        str(output),
    ]
    if env_file:
        argv.extend(["--env-file", env_file])
    if expected_db_target_sha256:
        argv.extend(["--expected-db-target-sha256", expected_db_target_sha256])
    if expected_artifact_run_key:
        argv.extend(["--expected-artifact-run-key", expected_artifact_run_key])
    if expected_ingest_attempt is not None:
        if not expected_artifact_run_key or not expected_db_target_sha256:
            raise ValueError("ingest attempt requires bound recovery validation")
        argv.extend(["--expected-ingest-attempt", expected_ingest_attempt])
    if (expected_settlement_source is None) != (expected_settlement_generation is None):
        raise ValueError("settlement source and generation must be supplied together")
    if expected_settlement_source is not None:
        if expected_ingest_attempt is None:
            raise ValueError("settlement requires a bound ingest attempt")
        argv.extend(["--expected-settlement-source", expected_settlement_source,
                     "--expected-settlement-generation", expected_settlement_generation])
    if profile != FULL_VALIDATION_PROFILE:
        argv.extend(["--profile", profile])
    if brokerage is not None:
        argv.extend(["--brokerage", brokerage])
    if transwestern_image_state:
        argv.append("--transwestern-image-state")
    return argv


def safe_process_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ if base is None else base)
    env.pop("CRE_ACTIVATE_STATUS", None)
    # Collector operators use FIRECRAWL_API_URL, while the shared healthcheck
    # predates that name and reads API_URL. Keep every child on the same
    # explicitly selected endpoint so a healthy isolated Firecrawl instance is
    # not mistaken for an unrelated service on the legacy port.
    firecrawl_api_url = env.get("FIRECRAWL_API_URL")
    if firecrawl_api_url:
        env["API_URL"] = firecrawl_api_url
    return env


def fresh_source_env(
    source: str,
    run_dir: Path,
    base: Mapping[str, str] | None = None,
    generation_started_at: str | None = None,
    attempt_number: int = 1,
    collector_concurrency: int | None = None,
    daum_verified_subset: bool = False,
    daum_subset_policy: str = "tenure-only-v1",
    lyon_bounded_search: bool = False,
) -> tuple[dict[str, str], dict[str, str]]:
    """Return subprocess env plus a nonsecret manifest summary of overrides."""
    env = safe_process_env(base)
    overrides: dict[str, str] = {}

    def set_value(name: str, value: str) -> None:
        env[name] = value
        overrides[name] = value

    def clear(name: str) -> None:
        env.pop(name, None)
        overrides[name] = "<unset>"

    def record_inherited(name: str, minimum: int, maximum: int) -> None:
        """Record an allowlisted knob's bounded effective value without changing it."""
        value = env.get(name)
        if value is not None:
            normalized = value.strip()
            if not re.fullmatch(r"[0-9]{1,10}", normalized):
                overrides[name] = "<invalid>"
                return
            overrides[name] = str(max(minimum, min(maximum, int(normalized))))

    for partial_source in PARTIAL_PAGE_SOURCES:
        for partial_field in ("PATH", "ATTEMPT"):
            name = partial_env_name(partial_source, partial_field)
            if name in env:
                clear(name)
    if source in PARTIAL_PAGE_SOURCES and (source != "lyon-stahl" or lyon_bounded_search):
        from cre_partial_page_custody import expected_path
        partial = expected_path(run_dir, attempt_number, source)
        try:
            directory = partial.parent.lstat()
            if (stat.S_ISDIR(directory.st_mode) and directory.st_uid == os.getuid()
                    and stat.S_IMODE(directory.st_mode) == 0o700
                    and not os.path.lexists(partial)):
                set_value(partial_env_name(source, "PATH"), str(partial))
                set_value(partial_env_name(source, "ATTEMPT"), str(attempt_number))
        except OSError:
            pass

    current_inventory.require(daum_subset_policy in current_inventory.DAUM_SUBSET_POLICIES)
    current_inventory.require(daum_subset_policy == "tenure-only-v1" or daum_verified_subset)
    if "DAUM_SUBSET_POLICY" in env:
        clear("DAUM_SUBSET_POLICY")
    clear("DAUM_VERIFIED_SUBSET")
    if daum_verified_subset:
        if source != "daum-commercial":
            raise ValueError("DAUM subset environment requires the DAUM source")
        set_value("DAUM_VERIFIED_SUBSET", "1")
        if daum_subset_policy != "tenure-only-v1":
            set_value("DAUM_SUBSET_POLICY", daum_subset_policy)
    set_value("CRE_REFRESH_GENERATION", run_dir.name)
    if generation_started_at:
        set_value("CRE_REFRESH_STARTED_AT", generation_started_at)
    if source in STRICT_FRESHNESS_SOURCE_KEYS:
        set_value("CRE_REQUIRE_FRESH_DETAILS", "1")
    else:
        clear("CRE_REQUIRE_FRESH_DETAILS")
    if source == "avison-young":
        set_value("CRE_REQUIRE_FRESH_PROPERTY_DETAILS", "1")
    else:
        clear("CRE_REQUIRE_FRESH_PROPERTY_DETAILS")

    if source in BUILDOUT_SOURCE_KEYS:
        clear("BUILDOUT_CACHE_ONLY")
        clear("BUILDOUT_ASSEMBLE_FROM_CACHE")
        clear("BUILDOUT_USE_PAGE_CACHE")
        if attempt_number > 1:
            # A strict identity/count failure can reflect a provider feed that
            # moved across page boundaries during collection. Re-reading the
            # same generation cache would deterministically repeat the failed
            # snapshot, so bounded retries must obtain a new live snapshot.
            set_value("BUILDOUT_REFRESH_PAGE_CACHE", "1")
        else:
            clear("BUILDOUT_REFRESH_PAGE_CACHE")
        set_value("BUILDOUT_CACHE_DIR", str(run_dir / "cache" / "buildout"))
    if source == "jll":
        record_inherited("JLL_DETAIL_CONCURRENCY", 1, 10)
        set_value("JLL_DETAIL_CACHE_DIR", str(run_dir / "cache" / "jll-detail"))
        if generation_started_at:
            set_value("JLL_DETAIL_CACHE_MIN_CACHED_AT", generation_started_at)
    if source == "jll-investor":
        record_inherited("JLL_INVESTOR_DETAIL_CONCURRENCY", 1, 8)
        set_value("JLL_INVESTOR_SITEMAP_SCAN_LIMIT", "0")
    if source == "avison-young":
        set_value("AVISON_YOUNG_DETAIL_LIMIT", "1000000")
        set_value("AVISON_YOUNG_DETAIL_TRANSPORT", "direct")
    if source == "cushman-wakefield":
        if collector_concurrency is not None:
            record_inherited("CUSHMAN_DETAIL_CONCURRENCY", 1, collector_concurrency)
        clear("CUSHMAN_QUERY")
        set_value("CUSHMAN_DETAIL_MODE", "base")
    if source == "colliers-main":
        # The supervised checkpoint path pins the production-rehearsed
        # first-party API transport. Recording this override in each attempt
        # prevents a resume from silently falling back to the legacy renderer.
        set_value("COLLIERS_MAIN_COVEO_ENABLE", "1")
        set_value(
            "COLLIERS_MAIN_DETAIL_CACHE_PATH",
            str(run_dir / "cache" / "colliers-main" / "detail-cache.jsonl"),
        )
        set_value(
            "COLLIERS_MAIN_MAX_FETCHES_PER_RUN",
            str(COLLIERS_MAIN_FETCHES_PER_CHUNK),
        )
        # Colliers begins serving Cloudflare challenge shells after parallel
        # detail bursts. Keep this source serial while leaving the checkpoint's
        # global concurrency available to all other sources.
        set_value(
            "COLLIERS_MAIN_DETAIL_CONCURRENCY",
            str(COLLIERS_MAIN_DETAIL_CONCURRENCY),
        )
        record_inherited("COLLIERS_MAIN_DETAIL_START_INTERVAL_MS", 0, 30000)
        record_inherited("COLLIERS_MAIN_CHALLENGE_COOLDOWN_MS", 0, 180000)
        set_value("NODE_OPTIONS", "--max-old-space-size=6144")
    if source == "nai-global":
        record_inherited("NAI_ENUMERATION_CONCURRENCY", 1, 3)
    return env, overrides


def _load_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ArtifactValidationError(f"invalid JSON artifact: {path}") from exc
    if not isinstance(value, dict):
        raise ArtifactValidationError("artifact must be a JSON object")
    return value


def compute_staged_stats(data: Mapping[str, Any]) -> dict[str, Any]:
    run_meta = data.get("runMeta")
    if not isinstance(run_meta, dict):
        raise ArtifactValidationError("runMeta must be an object")
    scraped_at = run_meta.get("finishedAt")
    brokers = data.get("brokers")
    if not isinstance(brokers, list):
        raise ArtifactValidationError("brokers must be an array")
    brokers_by_idx = {index: broker for index, broker in enumerate(brokers)}
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    rejected = 0
    detail_errors = 0
    detail_unavailable = 0
    provisional_identities = 0
    inventory_only: set[tuple[str, str]] = set()
    listings = data.get("listings")
    if not isinstance(listings, list):
        raise ArtifactValidationError("listings must be an array")
    for index, listing in enumerate(listings):
        if not isinstance(listing, dict):
            raise ArtifactValidationError(f"listings[{index}] must be an object")
        if listing.get("detailError"):
            detail_errors += 1
        if listing.get("detailUnavailable"):
            detail_unavailable += 1
            if listing.get("preserveChildCollections") is not True:
                raise ArtifactValidationError(
                    f"listings[{index}] has detailUnavailable without child preservation"
                )
        if listing.get("provisionalIdentity"):
            provisional_identities += 1
        inventory_row = to_inventory_only_row(listing, scraped_at)
        if listing.get("inventoryOnly") is not None and inventory_row is None:
            raise ArtifactValidationError(
                f"listings[{index}] has an invalid inventoryOnly identity"
            )
        if inventory_row is not None:
            inventory_key = (
                inventory_row["slug"],
                inventory_row["external_id"],
            )
            if (
                listing.get("sourceKey") == "colliers"
                and inventory_key in inventory_only
            ):
                raise ArtifactValidationError(
                    "Colliers artifact contains duplicate provisional "
                    f"inventory identity {inventory_key[1]!r}"
                )
            inventory_only.add(inventory_key)
            continue
        try:
            row = to_row(listing, brokers_by_idx, scraped_at)
        except Exception as exc:
            raise ArtifactValidationError(
                f"listings[{index}] failed to_row: {exc}"
            ) from exc
        if row is None:
            rejected += 1
            continue
        key = (row["slug"], row["external_id"])
        if listing.get("sourceKey") in {"colliers", "newmark"} and key in merged:
            identity_label = (
                "canonical ProjectId"
                if listing.get("sourceKey") == "colliers"
                else "canonical identity"
            )
            raise ArtifactValidationError(
                f"{listing.get('sourceKey')} artifact contains duplicate "
                f"{identity_label} "
                f"{key[1]!r}"
            )
        merged[key] = merge_rows(merged[key], row) if key in merged else row
    transaction_types = [row.get("transaction_type") for row in merged.values()]
    breakdown = None
    if all(kind in {"sale", "lease", "sale_or_lease"} for kind in transaction_types):
        breakdown = {
            "sale": sum(kind in {"sale", "sale_or_lease"} for kind in transaction_types),
            "lease": sum(kind in {"lease", "sale_or_lease"} for kind in transaction_types),
            "both": sum(kind == "sale_or_lease" for kind in transaction_types),
            "measurement": "current_staged_inventory_transaction_types",
        }
    return {
        "flat_listings": len(listings),
        "staged_unique": len(merged),
        "rejected_by_ingest": rejected,
        "detail_errors": detail_errors,
        "detail_unavailable": detail_unavailable,
        "provisional_identities": provisional_identities,
        "inventory_only": len(inventory_only),
        "transaction_breakdown": breakdown,
    }


def pyramid_subset_authorized(config: Mapping[str, Any], source: str) -> bool:
    return (source == "pyramid-brokerage"
            and current_inventory.admission_configuration(config, source) == current_inventory.configuration(source))


def pyramid_subset_candidate(manifest: Mapping[str, Any], source: str) -> bool:
    return (pyramid_subset_authorized(manifest["config"], source)
            and (manifest["sources"].get(source, {}).get("artifact") or {}).get("pyramid_subset") is True)


def jll_partial_candidate(manifest: Mapping[str, Any], source: str) -> bool:
    return (source == "jll-investor"
            and (manifest["sources"].get(source, {}).get("artifact") or {}).get("jll_partial") is True)


def matthews_partial_candidate(manifest: Mapping[str, Any], source: str) -> bool:
    return (source == "matthews"
            and (manifest["sources"].get(source, {}).get("artifact") or {}).get("matthews_partial") is True)


def franklin_partial_candidate(manifest: Mapping[str, Any], source: str) -> bool:
    return (source == "franklin-street"
            and (manifest["sources"].get(source, {}).get("artifact") or {}).get("franklin_partial") is True)


def colliers_partial_candidate(manifest: Mapping[str, Any], source: str) -> bool:
    return (source == "colliers"
            and (manifest["sources"].get(source, {}).get("artifact") or {}).get("colliers_partial") is True)


def lyon_partial_candidate(manifest: Mapping[str, Any], source: str) -> bool:
    return (source == "lyon-stahl"
            and (manifest["sources"].get(source, {}).get("artifact") or {}).get("lyon_partial") is True)


def nai_post_partial_candidate(manifest: Mapping[str, Any], source: str) -> bool:
    return (source == "nai-global"
            and (manifest["sources"].get(source, {}).get("artifact") or {}).get("nai_post_partial") is True)


def cushman_partial_candidate(manifest: Mapping[str, Any], source: str) -> bool:
    return (source == "cushman-wakefield"
            and (manifest["sources"].get(source, {}).get("artifact") or {}).get("cushman_partial") is True)


def dealflow_shortfall_candidate(manifest: Mapping[str, Any], source: str) -> bool:
    return (source == "cbre-dealflow"
            and (manifest["sources"].get(source, {}).get("artifact") or {}).get("dealflow_shortfall") is True)


def foundry_active_peers_candidate(manifest: Mapping[str, Any], source: str) -> bool:
    return (source == "foundry-commercial"
            and (manifest["sources"].get(source, {}).get("artifact") or {}).get("foundry_active_peers") is True)


def avison_positive_candidate(manifest: Mapping[str, Any], source: str) -> bool:
    return (source == "avison-young"
            and (manifest["sources"].get(source, {}).get("artifact") or {}).get("avison_positive") is True)


def essex_positive_candidate(manifest: Mapping[str, Any], source: str) -> bool:
    from cre_essex_identity import positive_candidate

    return positive_candidate(manifest, source)


def verified_subset_candidate(manifest: Mapping[str, Any], source: str) -> bool:
    return (current_inventory.is_verified_subset(manifest["config"], source)
            or pyramid_subset_candidate(manifest, source) or jll_partial_candidate(manifest, source)
            or franklin_partial_candidate(manifest, source) or colliers_partial_candidate(manifest, source)
            or lyon_partial_candidate(manifest, source) or nai_post_partial_candidate(manifest, source)
            or cushman_partial_candidate(manifest, source) or dealflow_shortfall_candidate(manifest, source)
            or avison_positive_candidate(manifest, source) or foundry_active_peers_candidate(manifest, source)
            or essex_positive_candidate(manifest, source) or matthews_partial_candidate(manifest, source))


def subset_claims_key(manifest: Mapping[str, Any], source: str) -> str:
    if cushman_partial_candidate(manifest, source):
        return "cushman_partial_claims"
    if dealflow_shortfall_candidate(manifest, source):
        return "dealflow_shortfall_claims"
    if foundry_active_peers_candidate(manifest, source):
        return "foundry_active_peers_claims"
    if avison_positive_candidate(manifest, source):
        return "avison_positive_claims"
    if essex_positive_candidate(manifest, source):
        return "essex_positive_claims"
    if nai_post_partial_candidate(manifest, source):
        return "nai_post_claims"
    if lyon_partial_candidate(manifest, source):
        return "lyon_partial_claims"
    if colliers_partial_candidate(manifest, source):
        return "colliers_partial_claims"
    if jll_partial_candidate(manifest, source):
        return "jll_partial_claims"
    if franklin_partial_candidate(manifest, source):
        return "franklin_partial_claims"
    if matthews_partial_candidate(manifest, source):
        return "matthews_partial_claims"
    return "pyramid_verified_subset_claims" if pyramid_subset_candidate(manifest, source) else "daum_verified_subset_claims"


def validate_source_artifact(
    path: Path,
    expected_source: str,
    attempt_started_at: str | datetime,
    *,
    require_strict_freshness: bool = False,
    expected_generation_id: str | None = None,
    expected_generation_started_at: str | datetime | None = None,
    expected_transactions: Sequence[str] = TRANSACTIONS,
    max_observation_age_hours: float = DEFAULT_MAX_OBSERVATION_AGE_HOURS,
    now: datetime | None = None,
    daum_verified_subset: bool = False,
    pyramid_subset_allowed: bool = False,
) -> dict[str, Any]:
    if not artifact_compute_enabled():
        return _validate_source_artifact_local(
            path, expected_source, attempt_started_at,
            require_strict_freshness=require_strict_freshness,
            expected_generation_id=expected_generation_id,
            expected_generation_started_at=expected_generation_started_at,
            expected_transactions=expected_transactions,
            max_observation_age_hours=max_observation_age_hours, now=now,
            daum_verified_subset=daum_verified_subset,
            pyramid_subset_allowed=pyramid_subset_allowed,
        )
    def timestamp(value):
        return value.isoformat() if isinstance(value, datetime) else value
    return run_artifact_compute(compute_root(path), "validate", {
        "path": str(path), "source": expected_source,
        "attempt_started_at": timestamp(attempt_started_at),
        "kwargs": {
            "require_strict_freshness": require_strict_freshness,
            "expected_generation_id": expected_generation_id,
            "expected_generation_started_at": timestamp(expected_generation_started_at),
            "expected_transactions": list(expected_transactions),
            "max_observation_age_hours": max_observation_age_hours,
            "now": timestamp(now),
            "daum_verified_subset": daum_verified_subset,
            "pyramid_subset_allowed": pyramid_subset_allowed,
        },
    })


def _colliers_main_held_counts(entries, listings, *, started, finished, cutoff, staged, strict_scope):
    """Verify the held IDs cover the same omitted members in both transaction passes."""
    from urllib.parse import quote, urlsplit

    from reporting.partial_qualification import COLLIERS_MAIN_INDEX_CONFIRMATION_LIMIT, _exact_json_equal

    if not any("retainedObservations" in entry for entry in entries):
        return {}
    if not strict_scope or len(entries) != 2:
        raise ArtifactValidationError("Colliers Main held evidence requires both strict transaction passes")
    observations = entries[0].get("retainedObservations")
    if (
        not isinstance(observations, list) or not observations
        or not _exact_json_equal(observations, entries[1].get("retainedObservations"))
    ):
        raise ArtifactValidationError("Colliers Main held evidence differs between transaction passes")

    def owned_path(raw, native_id, *, inventory):
        url = urlsplit(raw)
        hosts = {"www.colliers.com"} if inventory else {"www.colliers.com", "cmimport.colliers.com"}
        segments = url.path.split("/")
        if (
            not isinstance(raw, str) or "?" in raw or "#" in raw or url.scheme != "https"
            or url.hostname not in hosts or url.port not in (None, 443)
            or url.username is not None or url.password is not None
            or not url.path.lower().startswith("/en/properties/")
            or segments[-1].lower() != native_id or any(segment in {".", ".."} for segment in segments)
        ):
            raise ValueError("URL does not identify the expected Colliers Main property")
        encoded = quote(url.path, safe="/%:@!$&'()*+,;=-._~")
        return url.hostname, encoded

    unavailable = conflicts = unconfirmed = 0
    held = set()
    omitted_batches = {}
    try:
        for row in observations:
            native_id = row["id"]
            observed = parse_iso8601(row["inventoryObservedAt"], field="inventoryObservedAt")
            schema = row["schema"]
            observation_field = (
                "indexObservedAt" if schema == "colliers-main-unconfirmed-index-omission-v1" else "detailObservedAt"
            )
            resolution_observed = parse_iso8601(row[observation_field], field=observation_field)
            if (not re.fullmatch(r"usa[0-9]{5,}", native_id) or native_id in held
                    or not max(started, cutoff) <= observed <= resolution_observed <= finished
                    or (row["sourceRevision"] is not None and not isinstance(row["sourceRevision"], str))):
                raise ValueError("held property has invalid identity or observation times")
            original = owned_path(row["url"], native_id, inventory=True)
            if schema == "colliers-main-unavailable-v1":
                if (type(row["httpStatus"]) is not int or row["httpStatus"] != 404
                        or type(row["coveoExactQueryCount"]) is not int or row["coveoExactQueryCount"] != 0
                        or original != owned_path(row["finalUrl"], native_id, inventory=True)
                        or not re.fullmatch(r"[a-f0-9]{64}", row["responseBodySha256"])):
                    raise ValueError("unavailable property lacks an exact 404 receipt")
                unavailable += 1
            elif schema == "colliers-main-path-conflict-v1":
                if (original[1] == owned_path(row["coveoUrl"], native_id, inventory=False)[1]
                        or not re.fullmatch(r"[a-f0-9]{64}", row["coveoRecordSha256"])):
                    raise ValueError("held path conflict lacks distinct owned URLs")
                conflicts += 1
            elif schema == "colliers-main-unconfirmed-index-omission-v1":
                batch = row["batchIndex"]
                requested = row["batchRequested"]
                returned = row["batchReturned"]
                if (set(row) != {"schema", "id", "url", "sourceRevision", "inventoryObservedAt",
                                 "indexObservedAt", "batchIndex", "batchRequested", "batchReturned"}
                        or type(batch) is not int or batch < 0
                        or type(requested) is not int or type(returned) is not int
                        or not 0 < returned < requested <= 250):
                    raise ValueError("unconfirmed index omission lacks a reconciled batch shortfall")
                signature = (resolution_observed, requested, returned)
                captured, omitted = omitted_batches.get(batch, (signature, 0))
                if captured != signature:
                    raise ValueError("unconfirmed index omission batch observations disagree")
                omitted_batches[batch] = (signature, omitted + 1)
                unconfirmed += 1
            else:
                raise ValueError("held receipt schema is unknown")
            held.add(native_id)
        if unconfirmed and (unconfirmed <= COLLIERS_MAIN_INDEX_CONFIRMATION_LIMIT or unavailable):
            raise ValueError("unconfirmed index omissions do not match the confirmation budget outcome")
        sitemap_count = staged + len(held)
        for batch, ((_, requested, returned), omitted) in omitted_batches.items():
            if requested != min(250, sitemap_count - batch * 250) or omitted != requested - returned:
                raise ValueError("unconfirmed index omission batch counts do not reconcile")
        positives = {row["id"].lower() for row in listings}
        if (held & positives or len(positives) != staged
                or any(type(entry.get("totalAvailableOnSource")) is not int
                       or entry["totalAvailableOnSource"] != staged + len(held) for entry in entries)):
            raise ValueError("positive and held identities do not reconcile to the sitemap count")
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise ArtifactValidationError(f"invalid Colliers Main held evidence: {exc}") from exc
    counts = {"unavailable_count": unavailable, "identity_conflict_count": conflicts}
    if unconfirmed:
        counts["unconfirmed_count"] = unconfirmed
    return counts


def _validate_source_artifact_local(
    path: Path,
    expected_source: str,
    attempt_started_at: str | datetime,
    *,
    require_strict_freshness: bool = False,
    expected_generation_id: str | None = None,
    expected_generation_started_at: str | datetime | None = None,
    expected_transactions: Sequence[str] = TRANSACTIONS,
    max_observation_age_hours: float = DEFAULT_MAX_OBSERVATION_AGE_HOURS,
    now: datetime | None = None,
    daum_verified_subset: bool = False,
    pyramid_subset_allowed: bool = False,
) -> dict[str, Any]:
    if expected_source not in SOURCE_KEYS:
        raise ArtifactValidationError(f"unknown expected source: {expected_source}")
    data = _load_json(path)
    if isinstance(data, dict) and data.get("schema") == "nai-post-inventory-recovery/v1":
        # This is structure only. The source-specific gate rederives every
        # selected and held row from the owner's sealed original before writes.
        from nai_partial.inventory_recovery import validate_structure

        try:
            if expected_source != "nai-global" or tuple(expected_transactions) != TRANSACTIONS:
                raise ValueError("NAI recovery source differs")
            current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
            generation_start = (expected_generation_started_at.isoformat()
                                if isinstance(expected_generation_started_at, datetime) else expected_generation_started_at)
            attempt_start = attempt_started_at.isoformat() if isinstance(attempt_started_at, datetime) else attempt_started_at
            started, finished = validate_structure(data, expected_generation_id, generation_start,
                attempt_start, now=current, max_age_hours=max_observation_age_hours)
            stats = compute_staged_stats(data)
            if stats["rejected_by_ingest"] or stats["staged_unique"] != len(data["listings"]):
                raise ValueError("NAI recovery selected staging differs")
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ArtifactValidationError("NAI recovery candidate invalid") from exc
        digest, size = sha256_file(path), path.stat().st_size
        if isinstance(stats.get("transaction_breakdown"), dict):
            stats["transaction_breakdown"] = {**stats["transaction_breakdown"], "source_key": expected_source,
                "artifact_sha256": digest, "artifact_bytes": size, "generation_id": expected_generation_id}
        return {**stats, "started_at": started.isoformat(), "finished_at": finished.isoformat(),
                "max_observation_age_hours": max_observation_age_hours,
                "observation_cutoff_at": (current - timedelta(hours=max_observation_age_hours)).isoformat(),
                "strict_freshness": False, "property_detail_freshness": False,
                "nai_post_partial": True, "nai_inventory_recovery": True,
                "freshness_generation_id": expected_generation_id,
                "freshness_generation_started_at": parse_iso8601(generation_start, field="generation_started_at").isoformat(),
                "sha256": digest, "bytes": size}
    if isinstance(data, dict) and data.get("schema") == "foundry-existing-active-peers/v1":
        # The source-specific gate rederives the exact owned producer bytes.
        from foundry.admission import stats as foundry_stats

        try:
            info = foundry_stats(data)
            cutoff = (now or datetime.now(timezone.utc)) - timedelta(hours=max_observation_age_hours)
            if (expected_source != "foundry-commercial" or tuple(expected_transactions) != TRANSACTIONS
                    or info["freshness_generation_id"] != expected_generation_id
                    or parse_iso8601(info["finished_at"], field="Foundry finished") < cutoff):
                raise ValueError("Foundry derived source scope differs")
            measured = compute_staged_stats(data)
            if measured["staged_unique"] != info["staged_unique"] or measured["rejected_by_ingest"]:
                raise ValueError("Foundry staging counts differ")
            return {**info, **measured, "sha256": sha256_file(path), "bytes": path.stat().st_size}
        except (OSError, TypeError, KeyError, ValueError, OverflowError) as exc:
            raise ArtifactValidationError("Foundry derived artifact invalid") from exc
    if isinstance(data, dict) and data.get("schema") == "avison-young-verified-peers-v1":
        # The source-specific gate rederives the exact owned producer bytes.
        from avison.admission import stats as avison_stats

        try:
            info = avison_stats(data)
            cutoff = (now or datetime.now(timezone.utc)) - timedelta(hours=max_observation_age_hours)
            if (expected_source != "avison-young" or tuple(expected_transactions) != TRANSACTIONS
                    or info["freshness_generation_id"] != expected_generation_id
                    or parse_iso8601(info["finished_at"], field="Avison finished") < cutoff):
                raise ValueError("Avison derived source scope differs")
            measured = compute_staged_stats(data)
            if measured["staged_unique"] != info["staged_unique"] or measured["rejected_by_ingest"]:
                raise ValueError("Avison staging counts differ")
            return {**info, **measured, "sha256": sha256_file(path), "bytes": path.stat().st_size}
        except (OSError, TypeError, KeyError, ValueError, OverflowError) as exc:
            raise ArtifactValidationError("Avison derived artifact invalid") from exc
    if isinstance(data, dict) and data.get("schema") == "lyon-search-partial/v1":
        # Structure only: source custody and database identity are independently
        # rechecked at the source-specific subset gate before any write.
        from cre_lyon_partial_checkpoint import candidate_structure

        try:
            if expected_source != "lyon-stahl" or tuple(expected_transactions) != TRANSACTIONS:
                raise ValueError("Lyon partial source scope differs")
            source = candidate_structure(data)
            started = parse_iso8601(source["started_at"], field="lyon.startedAt")
            finished = parse_iso8601(source["finished_at"], field="lyon.finishedAt")
            capture_finish = parse_iso8601(source.get("capture_finished_at", source["finished_at"]),
                                          field="lyon.captureFinishedAt")
            generation_start = parse_iso8601(data["runMeta"]["freshness"]["generationStartedAt"],
                                             field="lyon.generationStartedAt")
            expected_attempt = (attempt_started_at if isinstance(attempt_started_at, datetime)
                                else parse_iso8601(attempt_started_at, field="attempt_started_at"))
            expected_generation = (expected_generation_started_at if isinstance(expected_generation_started_at, datetime)
                                   else parse_iso8601(expected_generation_started_at, field="expected_generation_started_at"))
            current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
            cutoff = current - timedelta(hours=max_observation_age_hours)
            if (source["generation"] != expected_generation_id or started != expected_attempt
                    or generation_start != expected_generation or started < generation_start or finished < started
                    or finished > current + timedelta(minutes=5) or capture_finish < started
                    or capture_finish - finished > timedelta(minutes=5)
                    or capture_finish > current + timedelta(minutes=5)):
                raise ValueError("Lyon partial time binding differs")
            for record in source["records"]:
                for occurrence in record["occurrences"]:
                    observed = parse_iso8601(occurrence["observedAt"], field="lyon.observedAt")
                    if observed < cutoff or not started <= observed <= capture_finish:
                        raise ValueError("Lyon source observation is stale or outside its capture")
            stats = compute_staged_stats(data)
            if stats["rejected_by_ingest"] or stats["detail_errors"] or stats["staged_unique"] != len(source["staged"]):
                raise ValueError("Lyon partial staging count differs")
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ArtifactValidationError("Lyon partial artifact invalid") from exc
        artifact_sha256, artifact_bytes = sha256_file(path), path.stat().st_size
        if isinstance(stats.get("transaction_breakdown"), dict):
            stats["transaction_breakdown"] = {**stats["transaction_breakdown"], "source_key": expected_source,
                "artifact_sha256": artifact_sha256, "artifact_bytes": artifact_bytes, "generation_id": source["generation"]}
        return {**stats, "started_at": started.isoformat(), "finished_at": finished.isoformat(),
                "max_observation_age_hours": max_observation_age_hours, "observation_cutoff_at": cutoff.isoformat(),
                "strict_freshness": False, "property_detail_freshness": False, "lyon_partial": True,
                "freshness_generation_id": source["generation"], "freshness_generation_started_at": generation_start.isoformat(),
                "sha256": artifact_sha256, "bytes": artifact_bytes}
    meta = data.get("runMeta") if isinstance(data, dict) else None
    if isinstance(meta, dict) and meta.get("matthewsPartialFill") is not None:
        from cre_artifact_scope import require_canonical_artifact
        from matthews_partial.fill import stage_observations

        try:
            if expected_source != "matthews" or tuple(expected_transactions) != TRANSACTIONS or not require_strict_freshness:
                raise ValueError("Matthews partial source scope differs")
            require_canonical_artifact(data, allow_matthews_partial_gate=True)
            marker, fresh = meta["matthewsPartialFill"], meta.get("freshness") or {}
            if (not re.fullmatch(r"[a-f0-9]{64}", str(marker.get("sourceArtifactSha256") or ""))
                    or not re.fullmatch(r"[a-f0-9]{64}", str(marker.get("candidateSha256") or ""))
                    or fresh.get("generationId") != expected_generation_id or fresh.get("requireFreshDetails") is not True
                    or meta.get("mode") != "full" or meta.get("transactions") != ["sale", "lease"]
                    or meta.get("maxItemsPerSource") is not None):
                raise ValueError("Matthews partial marker differs")
            generation_start = parse_iso8601(expected_generation_started_at, field="generation_started_at") if not isinstance(expected_generation_started_at, datetime) else expected_generation_started_at
            attempt_start = parse_iso8601(attempt_started_at, field="attempt_started_at") if not isinstance(attempt_started_at, datetime) else attempt_started_at
            started = parse_iso8601(meta["startedAt"], field="startedAt")
            finished = parse_iso8601(meta["finishedAt"], field="finishedAt")
            current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
            if (parse_iso8601(fresh.get("generationStartedAt"), field="generationStartedAt") != generation_start
                    or not generation_start <= attempt_start <= started <= finished <= current + timedelta(minutes=5)
                    or started < current - timedelta(hours=max_observation_age_hours)):
                raise ValueError("Matthews partial clock differs")
            wrapped = [{"schema": "matthews-completed-parse-observation/v1", "sourceKey": "matthews", "observation": row} for row in data["listings"]]
            staged = stage_observations(wrapped, expected_generation_id, meta["startedAt"], meta["finishedAt"])
            stats = compute_staged_stats(data)
            if stats["rejected_by_ingest"] or stats["staged_unique"] != len(staged):
                raise ValueError("Matthews partial staging differs")
            digest, size = sha256_file(path), path.stat().st_size
            return {**stats, "started_at": started.isoformat(), "finished_at": finished.isoformat(),
                    "max_observation_age_hours": max_observation_age_hours, "strict_freshness": False,
                    "property_detail_freshness": False, "matthews_partial": True,
                    "freshness_generation_id": expected_generation_id,
                    "freshness_generation_started_at": generation_start.isoformat(), "sha256": digest, "bytes": size}
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ArtifactValidationError("Matthews partial structural validation refused") from exc
    if isinstance(meta, dict) and meta.get("franklinSitePartial") is not None:
        if (expected_source != "franklin-street" or not require_strict_freshness
                or tuple(expected_transactions) != TRANSACTIONS
                or not expected_generation_id or expected_generation_started_at is None):
            raise ArtifactValidationError("Franklin partial source scope invalid")
        try:
            from cre_franklin_site_partial import validate_derived
            members = validate_derived(data, expected_generation_id, expected_generation_started_at,
                                       attempt_started_at, now=now, max_age_hours=max_observation_age_hours)
            stats = compute_staged_stats(data)
            if stats["rejected_by_ingest"] or stats["staged_unique"] != len(members):
                raise ValueError("Franklin partial staged identity differs")
            artifact_sha256 = sha256_file(path)
            artifact_bytes = path.stat().st_size
            return {**stats, "started_at": meta["startedAt"], "finished_at": meta["finishedAt"],
                    "max_observation_age_hours": max_observation_age_hours,
                    "strict_freshness": False, "property_detail_freshness": False,
                    "franklin_partial": True, "freshness_generation_id": expected_generation_id,
                    "freshness_generation_started_at": expected_generation_started_at,
                    "sha256": artifact_sha256, "bytes": artifact_bytes}
        except (KeyError, TypeError, ValueError) as exc:
            raise ArtifactValidationError("Franklin partial structural validation refused") from exc
    if isinstance(data, dict) and data.get("schema") == "colliers-partial-window/v1":
        # This validates structure and freshness only. The shared subset gate
        # separately authenticates the original source, worker, target and DB
        # identity partition before any write can be admitted.
        from cre_colliers_partial_checkpoint import validate_window_artifact
        from cre_ingest import validate_strict_artifact_freshness

        if expected_source != "colliers" or tuple(expected_transactions) != TRANSACTIONS:
            raise ArtifactValidationError("Colliers partial source scope differs")
        try:
            binding = data["binding"]
            source = data["source"]
            receipt = {"generation": binding["generation"],
                       "generation_started_at": data["runMeta"]["freshness"]["generationStartedAt"],
                       "attempt": binding["attempt"], "started_at": binding["startedAt"],
                       "finished_at": binding["finishedAt"], "bytes": source["bytes"], "sha256": source["sha256"],
                       "main_sha256": source["mainSha256"], "producer_sha": data["producerSha"],
                       "database_target_sha256": data["targetSha256"]}
            staged = validate_window_artifact(data, receipt, data["evidence"])
            if not staged or binding["generation"] != expected_generation_id:
                raise ValueError("partial generation or rows differ")
            started = parse_iso8601(binding["startedAt"], field="partial.startedAt")
            expected_attempt = (attempt_started_at if isinstance(attempt_started_at, datetime)
                                else parse_iso8601(attempt_started_at, field="attempt_started_at"))
            generation_start = parse_iso8601(receipt["generation_started_at"], field="partial.generationStartedAt")
            expected_generation = (expected_generation_started_at if isinstance(expected_generation_started_at, datetime)
                                   else parse_iso8601(expected_generation_started_at, field="expected_generation_started_at"))
            if started != expected_attempt or generation_start != expected_generation:
                raise ValueError("partial time binding differs")
            clean = {**data, "listings": [
                {key: value for key, value in listing.items() if key != "preserveChildCollections"}
                for listing in data["listings"]
            ]}
            validate_strict_artifact_freshness(clean, require_strict_freshness=True, now=now)
            current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
            cutoff = current - timedelta(hours=max_observation_age_hours)
            for item in data["listings"]:
                if (parse_iso8601(item["inventoryObservedAt"], field="partial.inventoryObservedAt") < cutoff
                        or parse_iso8601(item["detailObservedAt"], field="partial.detailObservedAt") < cutoff):
                    raise ValueError("partial observation exceeds freshness SLO")
            stats = compute_staged_stats(data)
            if stats["rejected_by_ingest"] or stats["detail_errors"] or stats["staged_unique"] != len(staged):
                raise ValueError("partial staging count differs")
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ArtifactValidationError("Colliers partial artifact invalid") from exc
        artifact_sha256, artifact_bytes = sha256_file(path), path.stat().st_size
        if isinstance(stats.get("transaction_breakdown"), dict):
            stats["transaction_breakdown"] = {**stats["transaction_breakdown"], "source_key": expected_source,
                "artifact_sha256": artifact_sha256, "artifact_bytes": artifact_bytes, "generation_id": binding["generation"]}
        return {**stats, "started_at": started.isoformat(), "finished_at": parse_iso8601(data["detailFinishedAt"], field="partial.detailFinishedAt").isoformat(),
                "max_observation_age_hours": max_observation_age_hours, "observation_cutoff_at": cutoff.isoformat(),
                "strict_freshness": True, "property_detail_freshness": False, "colliers_partial": True,
                "freshness_generation_id": binding["generation"], "freshness_generation_started_at": generation_start.isoformat(),
                "sha256": artifact_sha256, "bytes": artifact_bytes}
    if type(daum_verified_subset) is not bool:
        raise ArtifactValidationError("invalid DAUM subset option")
    daum_retained_unknown_ids = frozenset()
    daum_fallback_ids = frozenset()
    if daum_verified_subset:
        if (
            expected_source != "daum-commercial"
            or tuple(expected_transactions) != TRANSACTIONS
        ):
            raise ArtifactValidationError(
                "DAUM subset requires exact DAUM both-transaction scope"
            )
        from cre_daum_current_inventory import checkpoint_retained_unknown_ids

        try:
            daum_retained_unknown_ids = checkpoint_retained_unknown_ids(data)
            if any((entry.get("currentInventoryProof") or {}).get("titleFallbackObservations") for entry in data["sources"]):
                from cre_daum_fallback_partition import staged_fallback_members
                daum_fallback_ids = frozenset(row["native_id"] for row in staged_fallback_members(data))
        except (KeyError, TypeError, ValueError) as exc:
            raise ArtifactValidationError(
                "DAUM subset structural evidence refused"
            ) from exc
    pyramid_partial = False
    pyramid_incomplete_ids = set()
    if expected_source == "pyramid-brokerage":
        from cre_pyramid_current_inventory import INCOMPLETE_SCHEMA, SUBSET_SCHEMA, subset_source_scope
        pyramid_partial = any(isinstance(entry, dict)
            and isinstance(entry.get("currentInventoryProof"), dict)
            and entry["currentInventoryProof"].get("schema") in (SUBSET_SCHEMA, INCOMPLETE_SCHEMA)
            for entry in (data.get("sources") if isinstance(data.get("sources"), list) else []))
        if pyramid_partial:
            if not pyramid_subset_allowed:
                raise ArtifactValidationError("Pyramid subset lacks current-inventory admission")
            try:
                subset_source_scope(data)
                pyramid_incomplete_ids = {item["postId"] for entry in data["sources"]
                    for item in entry["currentInventoryProof"].get("incomplete", [])}
            except (KeyError, TypeError, ValueError) as exc:
                raise ArtifactValidationError("Pyramid subset structural evidence refused") from exc
    jll_partial = expected_source == "jll-investor" and any(
        isinstance(entry, dict) and entry.get("transaction") == "sale" and entry.get("truncated") is True
        for entry in (data.get("sources") if isinstance(data.get("sources"), list) else []))
    if jll_partial:
        from cre_jll_partial import verified_members
        try:
            generation = ((data.get("runMeta") or {}).get("freshness") or {}).get("generationId")
            verified_members(data, generation)
        except (KeyError, TypeError, ValueError) as exc:
            raise ArtifactValidationError("JLL partial source identity evidence refused") from exc
    cushman_partial = False
    if expected_source == "cushman-wakefield":
        from cushman.partial import marked, verify_partition
        cushman_partial = marked(data)
        # A failed pass is refused below with the collector's own error.
        failed_pass = isinstance(data.get("sources"), list) and any(
            isinstance(entry, dict) and entry.get("error") for entry in data["sources"])
        if cushman_partial and not failed_pass:
            try:
                verify_partition(data)
            except (KeyError, TypeError, ValueError, OverflowError) as exc:
                raise ArtifactValidationError(f"Cushman partial partition refused: {exc}") from exc
    run_meta = data.get("runMeta")
    if not isinstance(run_meta, dict):
        raise ArtifactValidationError("runMeta must be an object")
    if run_meta.get("mode") != "full":
        raise ArtifactValidationError("runMeta.mode must be 'full'")
    selected_transactions = tuple(expected_transactions)
    if (
        not selected_transactions
        or any(transaction not in TRANSACTIONS for transaction in selected_transactions)
        or len(selected_transactions) != len(set(selected_transactions))
    ):
        raise ArtifactValidationError("expected transaction scope is invalid")
    if run_meta.get("transactions") != list(selected_transactions):
        raise ArtifactValidationError(
            f"runMeta.transactions must be {list(selected_transactions)!r}"
        )
    if run_meta.get("maxItemsPerSource") is not None:
        raise ArtifactValidationError(
            "full refresh requires unlimited maxItemsPerSource"
        )

    started = parse_iso8601(run_meta.get("startedAt"), field="runMeta.startedAt")
    finished = parse_iso8601(run_meta.get("finishedAt"), field="runMeta.finishedAt")
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    latest_allowed = current + MAX_FUTURE_CLOCK_SKEW
    if started > latest_allowed or finished > latest_allowed:
        raise ArtifactValidationError(
            "artifact timestamps exceed the 5-minute clock-skew allowance"
        )
    attempt = (
        attempt_started_at.astimezone(timezone.utc)
        if isinstance(attempt_started_at, datetime)
        else parse_iso8601(attempt_started_at, field="attempt_started_at")
    )
    if finished < started:
        raise ArtifactValidationError("runMeta.finishedAt precedes startedAt")
    if not math.isfinite(max_observation_age_hours) or max_observation_age_hours <= 0:
        raise ArtifactValidationError(
            "maximum artifact observation age must be finite and positive"
        )
    observation_cutoff = finished - timedelta(hours=max_observation_age_hours)
    if started.timestamp() + 5 < attempt.timestamp():
        raise ArtifactValidationError(
            "artifact predates the current collection attempt"
        )

    freshness = run_meta.get("freshness")
    strict_freshness = (
        isinstance(freshness, dict) and freshness.get("requireFreshDetails") is True
    )
    property_detail_freshness = (
        expected_source in PROPERTY_DETAIL_FRESHNESS_SOURCE_KEYS
        and isinstance(freshness, dict)
        and freshness.get("requireFreshPropertyDetails") is True
        and not strict_freshness
    )
    if (
        expected_source in PROPERTY_DETAIL_FRESHNESS_SOURCE_KEYS
        and not strict_freshness
        and not property_detail_freshness
    ):
        raise ArtifactValidationError(
            f"{expected_source} requires "
            "runMeta.freshness.requireFreshPropertyDetails=true"
        )
    if (require_strict_freshness or cushman_partial) and not strict_freshness:
        raise ArtifactValidationError(
            f"{expected_source} requires runMeta.freshness.requireFreshDetails=true"
        )
    generation_started = None
    generation_id = None
    if strict_freshness or property_detail_freshness:
        if not isinstance(freshness, dict):
            raise ArtifactValidationError(
                f"{expected_source} requires runMeta.freshness generation metadata"
            )
        generation_id = freshness.get("generationId")
        if not isinstance(generation_id, str) or not generation_id.strip():
            raise ArtifactValidationError(
                "generation-backed freshness requires runMeta.freshness.generationId"
            )
        generation_started = parse_iso8601(
            freshness.get("generationStartedAt"),
            field="runMeta.freshness.generationStartedAt",
        )
        if generation_started > latest_allowed:
            raise ArtifactValidationError(
                "refresh generation start exceeds the 5-minute clock-skew allowance"
            )
        if (
            expected_generation_id is not None
            and generation_id != expected_generation_id
        ):
            raise ArtifactValidationError(
                "runMeta.freshness.generationId does not match the checkpoint generation"
            )
        if expected_generation_started_at is not None:
            if isinstance(expected_generation_started_at, datetime):
                if expected_generation_started_at.tzinfo is None:
                    raise ArtifactValidationError(
                        "expected_generation_started_at must include a timezone"
                    )
                expected_started = expected_generation_started_at.astimezone(
                    timezone.utc
                )
            else:
                expected_started = parse_iso8601(
                    expected_generation_started_at,
                    field="expected_generation_started_at",
                )
            if generation_started != expected_started:
                raise ArtifactValidationError(
                    "runMeta.freshness.generationStartedAt does not match "
                    "the checkpoint generation"
                )

    entries = data.get("sources")
    if not isinstance(entries, list) or len(entries) != len(selected_transactions):
        if selected_transactions == TRANSACTIONS:
            raise ArtifactValidationError(
                "single-source full artifact must contain two source entries"
            )
        raise ArtifactValidationError(
            "single-source artifact must contain exactly one entry per selected transaction"
        )
    artifact_listings = data.get("listings")
    if not isinstance(artifact_listings, list):
        artifact_listings = []
    if expected_source == "newmark":
        from source_fields.newmark_mirrors import validate_mirrors

        try:
            validate_mirrors(data)
        except ValueError as exc:
            raise ArtifactValidationError("Newmark mirror evidence is not bound") from exc

    def canonical_count_for_transaction(transaction: str, total: int) -> int:
        if expected_source not in INVENTORY_ONLY_SOURCE_DEFINITIONS:
            return total
        provisional = sum(
            1
            for row in artifact_listings
            if isinstance(row, dict)
            and row.get("sourceKey") == expected_source
            and row.get("transactionMode") == transaction
            and row.get("inventoryOnly") is not None
        )
        return total - provisional

    seen_transactions: set[str] = set()
    entry_total = 0
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ArtifactValidationError(f"sources[{index}] must be an object")
        if entry.get("sourceKey") != expected_source:
            raise ArtifactValidationError(f"sources[{index}] has the wrong sourceKey")
        tx = entry.get("transaction")
        if tx not in selected_transactions or tx in seen_transactions:
            raise ArtifactValidationError(
                "source entries must match the selected transactions exactly once"
            )
        seen_transactions.add(tx)
        if entry.get("supported") is not True:
            raise ArtifactValidationError(f"{expected_source}/{tx} is not supported")
        if entry.get("error"):
            # Keep the collector's own reason: the run manifest and nightly card read only this message.
            error = entry["error"]
            detail = " ".join(error.removeprefix("Error: ").split())[:300] if isinstance(error, str) else ""
            raise ArtifactValidationError(
                f"{expected_source}/{tx} reported an error" + (f": {detail}" if detail else "")
            )
        truncated = entry.get("truncated")
        subset = daum_verified_subset or pyramid_partial or jll_partial or cushman_partial
        if truncated is True and not subset:
            raise ArtifactValidationError(
                f"{expected_source}/{tx} reported truncated=true"
            )
        if truncated is not False and not subset:
            raise ArtifactValidationError(
                f"{expected_source}/{tx} is missing explicit truncated=false"
            )
        count = entry.get("listingsCollected")
        if not isinstance(count, int) or count < 0:
            raise ArtifactValidationError(
                f"{expected_source}/{tx} has an invalid listing count"
            )
        entry_total += count
        if strict_freshness or property_detail_freshness:
            canonical_count = canonical_count_for_transaction(tx, count)
            metrics = entry.get("freshness")
            if not isinstance(metrics, dict):
                raise ArtifactValidationError(
                    f"{expected_source}/{tx} is missing freshness admission metrics"
                )
            if metrics.get("listings") != canonical_count:
                raise ArtifactValidationError(
                    f"{expected_source}/{tx} freshness listing count does not match"
                )
            for metric in (
                "detailErrors",
                "staleInventoryObservations",
                "staleDetailObservations",
            ):
                if metrics.get(metric) != 0:
                    raise ArtifactValidationError(
                        f"{expected_source}/{tx} freshness metric {metric} must be zero"
                    )
            if metrics.get("inventoryObserved") != canonical_count:
                raise ArtifactValidationError(
                    f"{expected_source}/{tx} lacks current inventory observations"
                )
            child_preservation_rows = metrics.get("childPreservationRows")
            if daum_verified_subset and type(child_preservation_rows) is not int:
                raise ArtifactValidationError(
                    f"{expected_source}/{tx} has an invalid child-preservation count"
                )
            if property_detail_freshness:
                incomplete_rows = len((entry.get("currentInventoryProof") or {}).get("incomplete", [])) if pyramid_partial else 0
                if child_preservation_rows not in ({0, canonical_count, incomplete_rows} if pyramid_partial else {0, canonical_count}):
                    raise ArtifactValidationError(
                        f"{expected_source}/{tx} has partial child-preservation coverage"
                    )
                if metrics.get("detailObserved") != canonical_count:
                    raise ArtifactValidationError(
                        f"{expected_source}/{tx} lacks current property-detail observations"
                    )
                if metrics.get("authoritativeInventoryFeed") != 0:
                    raise ArtifactValidationError(
                        f"{expected_source}/{tx} incorrectly claims authoritative inventory detail"
                    )
            elif expected_source in (
                CHILD_PRESERVING_AUTHORITATIVE_FEED_SOURCE_KEYS
                | CHILD_PRESERVING_STRICT_DETAIL_SOURCE_KEYS
            ):
                if child_preservation_rows != canonical_count:
                    raise ArtifactValidationError(
                        f"{expected_source}/{tx} must preserve every child collection"
                    )
            elif child_preservation_rows != (
                ((len(daum_retained_unknown_ids) if tx == "sale" else 0)
                 + sum(1 for listing in data["listings"]
                       if listing.get("transactionMode") == tx
                       and listing.get("daumPostId") in daum_fallback_ids))
                if daum_verified_subset
                else len((entry.get("currentInventoryProof") or {}).get("incomplete", [])) if pyramid_partial
                else 0
            ):
                raise ArtifactValidationError(
                    f"{expected_source}/{tx} must not preserve child collections"
                )
            if property_detail_freshness:
                pass
            elif expected_source in AUTHORITATIVE_INVENTORY_FEED_SOURCE_KEYS:
                if metrics.get("authoritativeInventoryFeed") != canonical_count:
                    raise ArtifactValidationError(
                        f"{expected_source}/{tx} is not proven by its authoritative inventory feed"
                    )
            elif metrics.get("detailObserved") != canonical_count:
                raise ArtifactValidationError(
                    f"{expected_source}/{tx} lacks detail observations"
                )
    if seen_transactions != set(selected_transactions):
        raise ArtifactValidationError(
            "source entries do not cover the selected transaction scope"
        )

    listings = data.get("listings")
    if not isinstance(listings, list):
        raise ArtifactValidationError("full source artifact listings must be an array")
    if not listings and expected_source not in INVENTORY_ONLY_SOURCE_DEFINITIONS:
        raise ArtifactValidationError("full source artifact must contain listings")
    if data.get("totalListings") != len(listings):
        raise ArtifactValidationError("totalListings does not match listings length")
    if entry_total != len(listings):
        raise ArtifactValidationError(
            "source entry counts do not match listings length"
        )
    for index, listing in enumerate(listings):
        if not isinstance(listing, dict):
            raise ArtifactValidationError(f"listings[{index}] must be an object")
        if listing.get("sourceKey") != expected_source:
            raise ArtifactValidationError(f"listings[{index}] has the wrong sourceKey")
        if listing.get("transactionMode") not in selected_transactions:
            raise ArtifactValidationError(
                f"listings[{index}] has an invalid transactionMode"
            )
        observation_fields = [
            ("inventoryObservedAt", listing.get("inventoryObservedAt")),
            ("detailObservedAt", listing.get("detailObservedAt")),
        ]
        listing_provenance = listing.get("freshnessProvenance")
        if isinstance(listing_provenance, dict):
            observation_fields.append(
                (
                    "freshnessProvenance.validatedAt",
                    listing_provenance.get("validatedAt"),
                )
            )
        for observation_field, value in observation_fields:
            if value is None:
                continue
            observed = parse_iso8601(
                value,
                field=f"listings[{index}].{observation_field}",
            )
            if observed > latest_allowed:
                raise ArtifactValidationError(
                    f"listings[{index}].{observation_field} exceeds "
                    "the 5-minute clock-skew allowance"
                )
        if strict_freshness or property_detail_freshness:
            if listing.get("inventoryOnly") is not None:
                # Explicit source-index-only cards are never canonical listing
                # evidence. Their identity and watermark have a separate gate.
                continue
            assert generation_started is not None
            inventory_observed = parse_iso8601(
                listing.get("inventoryObservedAt"),
                field=f"listings[{index}].inventoryObservedAt",
            )
            if inventory_observed < generation_started:
                raise ArtifactValidationError(
                    f"listings[{index}] inventory observation predates the refresh generation"
                )
            if inventory_observed < observation_cutoff:
                raise ArtifactValidationError(
                    f"listings[{index}] inventory observation exceeds the "
                    f"{max_observation_age_hours:g}-hour artifact freshness SLO"
                )
            if inventory_observed > latest_allowed:
                raise ArtifactValidationError(
                    f"listings[{index}] inventory observation exceeds "
                    "the 5-minute clock-skew allowance"
                )
            provenance = listing.get("freshnessProvenance")
            if not isinstance(provenance, dict):
                raise ArtifactValidationError(
                    f"listings[{index}] is missing freshnessProvenance"
                )
            if provenance.get("generationId") != generation_id:
                raise ArtifactValidationError(
                    f"listings[{index}] belongs to a different refresh generation"
                )
            if listing.get("detailError"):
                raise ArtifactValidationError(
                    f"listings[{index}] cannot satisfy property-detail freshness"
                )
            preserves_children = listing.get("preserveChildCollections") is True
            preserves_contacts = listing.get("preserveContactCollections") is True
            if property_detail_freshness:
                preserves_with_detail = (
                    listing.get("detailObservedWithChildPreservation") is True
                )
                if preserves_children != preserves_with_detail:
                    raise ArtifactValidationError(
                        f"listings[{index}] has inconsistent child-preservation "
                        "detail proof"
                    )
                if listing.get("detailUnavailable"):
                    raise ArtifactValidationError(
                        f"listings[{index}] has unavailable property detail"
                    )
                if provenance.get("detailScope") != "detail_page":
                    raise ArtifactValidationError(
                        f"listings[{index}] lacks property-detail provenance"
                    )
                if provenance.get("cacheDisposition") != "live":
                    raise ArtifactValidationError(
                        f"listings[{index}] property detail was not observed live"
                    )
                detail_observed = parse_iso8601(
                    listing.get("detailObservedAt"),
                    field=f"listings[{index}].detailObservedAt",
                )
                if detail_observed < generation_started:
                    raise ArtifactValidationError(
                        f"listings[{index}] detail observation predates "
                        "the refresh generation"
                    )
                if detail_observed < observation_cutoff:
                    raise ArtifactValidationError(
                        f"listings[{index}] detail observation exceeds the "
                        f"{max_observation_age_hours:g}-hour artifact freshness SLO"
                    )
                if detail_observed > latest_allowed:
                    raise ArtifactValidationError(
                        f"listings[{index}] detail observation exceeds "
                        "the 5-minute clock-skew allowance"
                    )
            elif expected_source in AUTHORITATIVE_INVENTORY_FEED_SOURCE_KEYS:
                if provenance.get("detailScope") != "authoritative_inventory_feed":
                    raise ArtifactValidationError(
                        f"listings[{index}] lacks authoritative inventory-feed provenance"
                    )
                if expected_source in CHILD_PRESERVING_AUTHORITATIVE_FEED_SOURCE_KEYS:
                    if not preserves_children:
                        raise ArtifactValidationError(
                            f"listings[{index}] must preserve child collections"
                        )
                elif preserves_children:
                    raise ArtifactValidationError(
                        f"listings[{index}] must not preserve child collections"
                    )
            else:
                if expected_source in CHILD_PRESERVING_STRICT_DETAIL_SOURCE_KEYS:
                    if not jll_structured_child_preservation_is_valid(listing):
                        raise ArtifactValidationError(
                            f"listings[{index}] must preserve child collections"
                        )
                elif preserves_children and not (
                    ((listing.get("wordpressRecord") or {}).get("id") in pyramid_incomplete_ids
                     and listing.get("detailObservedWithChildPreservation") is True
                     and bool((listing.get("missingFieldEvidence") or {}).get("fields")))
                    or (daum_verified_subset and listing.get("transactionMode") == "sale"
                        and listing.get("daumPostId") in daum_retained_unknown_ids)
                    or (daum_verified_subset and listing.get("daumPostId") in daum_fallback_ids)
                ):
                    raise ArtifactValidationError(
                        f"listings[{index}] must not preserve child collections"
                    )
                if preserves_contacts and not colliers_contact_preservation_is_valid(
                    listing
                ):
                    raise ArtifactValidationError(
                        f"listings[{index}] has invalid contact preservation"
                    )
                if provenance.get("detailScope") not in accepted_detail_scopes(
                    "strict_detail", expected_source
                ):
                    raise ArtifactValidationError(
                        f"listings[{index}] has an unaccepted strict-detail scope"
                    )
                detail_value = listing.get("detailObservedAt")
                if provenance.get(
                    "cacheDisposition"
                ) == "source_revision_cache" and provenance.get("validatedAt"):
                    detail_value = provenance.get("validatedAt")
                detail_observed = parse_iso8601(
                    detail_value,
                    field=f"listings[{index}].detailObservedAt",
                )
                if detail_observed < generation_started:
                    raise ArtifactValidationError(
                        f"listings[{index}] detail observation predates the refresh generation"
                    )
                if detail_observed < observation_cutoff:
                    raise ArtifactValidationError(
                        f"listings[{index}] detail observation exceeds the "
                        f"{max_observation_age_hours:g}-hour artifact freshness SLO"
                    )
                if detail_observed > latest_allowed:
                    raise ArtifactValidationError(
                        f"listings[{index}] detail observation exceeds "
                        "the 5-minute clock-skew allowance"
                    )

    stats = compute_staged_stats(data)
    if stats["rejected_by_ingest"]:
        raise ArtifactValidationError(
            f"{stats['rejected_by_ingest']} listing(s) would be rejected by ingest"
        )
    if stats["detail_errors"]:
        raise ArtifactValidationError(
            f"{stats['detail_errors']} listing(s) contain detailError"
        )
    if (
        expected_source in {"cbre-dealflow", "colliers", "newmark"}
        and stats["flat_listings"] != stats["staged_unique"] + stats["inventory_only"]
    ):
        raise ArtifactValidationError(
            f"{expected_source} artifact does not preserve a one-to-one provider-card "
            "identity across canonical and inventory-only rows"
        )
    if (
        stats["staged_unique"] <= 0
        and stats["inventory_only"] <= 0
        and not (expected_source in INVENTORY_ONLY_SOURCE_DEFINITIONS and not listings)
    ):
        raise ArtifactValidationError("artifact has no usable unique rows")
    artifact_sha256 = sha256_file(path)
    artifact_bytes = path.stat().st_size
    if expected_source == "colliers-main":
        held = _colliers_main_held_counts(
            entries, listings, started=started, finished=finished, cutoff=observation_cutoff,
            staged=stats["staged_unique"], strict_scope=strict_freshness and bool(generation_id),
        )
        if held:
            stats["colliers_main_held"] = {
                **held, "artifact_sha256": artifact_sha256, "generation_id": generation_id,
            }
    breakdown = stats.get("transaction_breakdown")
    if isinstance(breakdown, dict):
        stats["transaction_breakdown"] = {
            **breakdown, "source_key": expected_source,
            "artifact_sha256": artifact_sha256, "artifact_bytes": artifact_bytes,
            "generation_id": generation_id,
        }
    return {
        **stats,
        "started_at": started.isoformat(),
        "finished_at": finished.isoformat(),
        "max_observation_age_hours": max_observation_age_hours,
        "observation_cutoff_at": observation_cutoff.isoformat(),
        "strict_freshness": strict_freshness,
        "property_detail_freshness": property_detail_freshness,
        **({"pyramid_subset": True} if pyramid_partial else {}),
        **({"jll_partial": True} if jll_partial else {}),
        **({"cushman_partial": True} if cushman_partial else {}),
        "freshness_generation_id": generation_id,
        "freshness_generation_started_at": (
            generation_started.isoformat() if generation_started is not None else None
        ),
        "sha256": artifact_sha256,
        "bytes": artifact_bytes,
    }


def _mark_cpu_interrupt_evidence_failed(*, reaped: bool) -> None:
    details = _peek_cpu_guard_trip_details()
    _set_cpu_guard_trip(
        (
            details.reason
            if details is not None
            else "host CPU guard interruption evidence failed"
        ),
        reason_code=(
            "host_memory_evidence_failed"
            if details and details.reason_code.startswith("host_memory_")
            else "host_cpu_evidence_failed"
        ),
        telemetry_valid=(details.telemetry_valid if details is not None else False),
        evidence_valid=False,
        host_cpu_percent=(details.host_cpu_percent if details is not None else None),
        context=(details.context if details is not None else None),
        owned_processes_reaped=reaped,
        host_memory_pressure_level=(
            details.host_memory_pressure_level if details else None
        ),
    )


def run_command(
    argv: Sequence[str],
    log_path: Path,
    *,
    env: Mapping[str, str] | None = None,
    pass_fds: tuple[int, ...] = (),
) -> int:
    if not pass_fds:
        return run_observed_command(argv, log_path, env=env, runner=_run_logged_command)
    def inherited_runner(command, path, *, env=None):
        return _run_logged_command(command, path, env=env, pass_fds=pass_fds)
    return run_observed_command(argv, log_path, env=env, runner=inherited_runner)


def _run_logged_command(
    argv: Sequence[str],
    log_path: Path,
    *,
    env: Mapping[str, str] | None = None,
    pass_fds: tuple[int, ...] = (),
) -> int:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log = log_path.open("a", encoding="utf-8")
    reaped_after_interrupt = False
    local_settlement_proved = False
    try:
        log.write(f"[{utc_now()}] command: {' '.join(argv)}\n")
        log.flush()
        # The checkpoint runner owns the child lifetime. Put the command in a
        # fresh process group so an operator interrupt can stop an npx/Node
        # descendant too, rather than leaving a collector that keeps scraping
        # after its canonical lock and manifest have been released.
        proc = subprocess.Popen(
            list(argv),
            cwd=COLLECTOR_DIR,
            env=dict(env) if env is not None else None,
            stdout=log,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
            pass_fds=pass_fds,
        )
        owned_group = OwnedProcessGroup.from_spawn(proc)
        try:
            rc = wait_with_poll_hook(proc)
        except BaseException as interrupted:
            if not isinstance(interrupted, KeyboardInterrupt) and poll_hook() is None:
                raise
            with _defer_cleanup_signals():
                resource_reason = _peek_cpu_guard_trip()
                cleanup_interrupt = (
                    CpuGuardTrip(resource_reason)
                    if resource_reason is not None
                    else interrupted
                )
                cleanup_errors: list[Exception] = []

                def record_interrupt(message: str) -> None:
                    try:
                        log.write(message)
                        log.flush()
                    except (OSError, ValueError) as exc:
                        cleanup_errors.append(exc)

                record_interrupt(
                    f"[{utc_now()}] interrupt: terminating process group {proc.pid}\n"
                )
                settlement = settle_owned_groups(
                    [owned_group], grace_seconds=COMMAND_INTERRUPT_GRACE_SECONDS
                )
                reaped_after_interrupt = settlement.settled
                local_settlement_proved = settlement.settled
                if settlement.settled:
                    # Positive local evidence, independent of later log/observer
                    # failures. Never an assertion about remote rollback.
                    evidence = {
                        "state": "confirmed",
                        "groups": list(settlement.groups),
                        "errors": list(settlement.errors),
                    }
                    interrupted.cre_local_settlement = evidence
                    cleanup_interrupt.cre_local_settlement = evidence
                record_interrupt(
                    f"[{utc_now()}] process settlement: {json.dumps({'groups': settlement.groups, 'errors': settlement.errors})}\n"
                )
                if not settlement.settled:
                    cleanup_errors.append(
                        ProcessCleanupUnknown(
                            f"owned process cleanup_unknown: {settlement.errors}"
                        )
                    )
                if cleanup_errors:
                    if isinstance(cleanup_interrupt, CpuGuardTrip):
                        _mark_cpu_interrupt_evidence_failed(
                            reaped=reaped_after_interrupt
                        )
                    else:
                        error_type = (
                            ProcessCleanupUnknown
                            if not settlement.settled
                            else RefreshError
                        )
                        raise error_type(
                            "interrupt cleanup or required evidence failed; "
                            + (
                                "cleanup_unknown"
                                if not settlement.settled
                                else "local settlement proved"
                            )
                        ) from cleanup_errors[0]
                raise cleanup_interrupt
        _require_completed_group_settlement(owned_group)
        local_settlement_proved = True
        log.write(f"[{utc_now()}] rc={rc}\n")
        return rc
    except (Exception, KeyboardInterrupt) as exc:
        # This includes interruption inside Popen or before group registration,
        # and unexpected wait failures. No child-ID reconstruction is safe.
        if not local_settlement_proved and not _cleanup_unknown_in_chain(exc):
            _raise_unsettled_dispatch(exc)
        raise
    finally:
        with _defer_cleanup_signals():
            active_error = sys.exception()
            try:
                log.close()
            except (Exception, KeyboardInterrupt) as close_exc:
                if isinstance(active_error, ProcessCleanupUnknown):
                    raise active_error from close_exc
                if isinstance(active_error, CpuGuardTrip):
                    _mark_cpu_interrupt_evidence_failed(reaped=reaped_after_interrupt)
                    raise active_error from close_exc
                if isinstance(active_error, KeyboardInterrupt):
                    raise RefreshError(
                        "interrupt cleanup or required evidence failed"
                    ) from close_exc
                raise


def run_cohort_collection_worker(
    source: str,
    output: Path,
    *,
    run_dir: Path,
    attempt_log: Path,
    attempt_number: int,
    generation_started_at: str,
    page_cap: int,
    concurrency: int,
    transactions: Sequence[str],
    daum_verified_subset: bool = False,
    daum_subset_policy: str = "tenure-only-v1",
) -> int:
    """Collect one source without reading or writing a checkpoint manifest.

    This is intentionally a narrow internal entry point used only by the
    coordinator's bounded source-worker pool.  Validation, gates, dry-runs,
    and every manifest state transition remain in the coordinator process.
    """
    if source not in SOURCE_KEYS:
        raise ValueError(f"unknown source: {source}")
    env, _overrides = fresh_source_env(
        source,
        run_dir,
        generation_started_at=generation_started_at,
        attempt_number=attempt_number,
        collector_concurrency=concurrency,
        daum_verified_subset=daum_verified_subset,
        daum_subset_policy=daum_subset_policy,
        lyon_bounded_search=source == "lyon-stahl",
    )
    if source == "lyon-stahl" and not env.get(partial_env_name(source, "PATH")):
        attempt_log.parent.mkdir(parents=True, exist_ok=True)
        attempt_log.write_text("Lyon bounded search custody unavailable; no source request dispatched.\n", encoding="utf-8")
        return 1
    if source == "colliers-main":
        rc, _error = collect_colliers_main_chunks(
            run_dir,
            output=output,
            attempt_number=attempt_number,
            page_cap=page_cap,
            concurrency=concurrency,
            transactions=transactions,
            env=env,
        )
        attempt_log.parent.mkdir(parents=True, exist_ok=True)
        attempt_log.write_text(
            "Colliers Main cohort worker uses bounded fresh-process chunks; "
            "see sibling chunk logs for commands and output.\n",
            encoding="utf-8",
        )
        if rc == COLLIERS_MAIN_BOOTSTRAP_DENIED_EXIT_CODE:
            return COHORT_SETTLED_COLLIERS_BOOTSTRAP_DENIED_EXIT
        if rc == COLLIERS_MAIN_RATE_LIMIT_EXIT_CODE:
            return COHORT_SETTLED_COLLIERS_RATE_LIMIT_EXIT
        # The nested collector cannot emit the coordinator-only settlement code.
        if rc == COHORT_SETTLED_COLLIERS_RATE_LIMIT_EXIT:
            return 1
        return rc
    rc = run_command(
        build_collect_argv(
            source,
            output,
            page_cap=page_cap,
            concurrency=concurrency,
            transactions=transactions,
        ),
        attempt_log,
        env=env,
    )
    if source == "matthews" and rc == MATTHEWS_REDIRECT_CLEANUP_UNKNOWN_EXIT:
        return COHORT_MATTHEWS_REDIRECT_CLEANUP_UNKNOWN_EXIT
    if source == "kidder-mathews":
        for status, exit_code in KIDDER_TERMINAL_EXITS.items():
            if rc == exit_code:
                return COHORT_SETTLED_KIDDER_EXITS[status]
        if rc == KIDDER_CLEANUP_UNKNOWN_EXIT:
            return COHORT_KIDDER_CLEANUP_UNKNOWN_EXIT
        # Only this worker converts a raw result into a settlement receipt.
        if rc in COHORT_SETTLED_KIDDER_EXITS.values():
            return 1
    if source == "avison-young":
        if rc == AVISON_YOUNG_TERMINAL_404_EXIT_CODE:
            return COHORT_SETTLED_AVISON_TERMINAL_404_EXIT
        if rc in AVISON_YOUNG_RAW_BLOCKED_EXITS:
            return AVISON_YOUNG_RAW_BLOCKED_EXITS[rc]
        if rc in AVISON_YOUNG_BLOCKED_CODES:
            return 1
    if source == "jll":
        if rc == JLL_MAIN_SEARCH_OPERATION_REJECTED_EXIT:
            return COHORT_SETTLED_JLL_MAIN_SEARCH_OPERATION_REJECTED_EXIT
        if rc == COHORT_SETTLED_JLL_MAIN_SEARCH_OPERATION_REJECTED_EXIT:
            return 1
    if source == "pyramid-brokerage":
        for status, exit_code in PYRAMID_DENIED_EXITS.items():
            if rc == exit_code:
                return COHORT_SETTLED_PYRAMID_DENIED_EXITS[status]
    return rc


@dataclass
class CohortCollectionProcess:
    """A source-local collector owned and reaped by the coordinator."""

    source: str
    process: Any
    log_handle: Any
    tmp_artifact: Path
    attempt: dict[str, Any]
    attempt_started_at: str
    owned_group: OwnedProcessGroup | None = None


def source_worker_lanes(source: str) -> frozenset[str]:
    """Return conservative provider lanes for opt-in source concurrency."""
    if source not in SOURCE_KEYS:
        raise ValueError(f"unknown source: {source}")
    lanes: set[str] = set()
    if source in BUILDOUT_SOURCE_KEYS:
        lanes.add("buildout")
    if source in COHORT_JLL_SOURCE_KEYS:
        lanes.add("jll")
    if source in COHORT_CBRE_SOURCE_KEYS:
        lanes.add("cbre")
    return frozenset(lanes)


def select_cohort_sources(
    pending: Sequence[str],
    active: Sequence[str],
    *,
    source_workers: int,
) -> list[str]:
    """Choose a bounded source cohort without unsafe provider overlap.

    Colliers Main is an exclusive job because its large sitemap uses bounded
    child processes and needs predictable source pressure.  JLL/JLL Investor
    share a lane, and every Buildout source shares one lane.  The selection is
    deterministic so a resumed run has explainable scheduling behavior.
    """
    if source_workers < 1:
        raise ValueError("source_workers must be positive")
    active_sources = set(active)
    if len(active_sources) != len(active):
        raise ValueError("active cohort sources must be unique")
    if len(active) >= source_workers or active_sources & COHORT_EXCLUSIVE_SOURCE_KEYS:
        return []
    active_lanes = set().union(*(source_worker_lanes(item) for item in active))
    selected: list[str] = []
    seen = set(active_sources)
    selected_lanes: set[str] = set()
    for source in pending:
        if len(active) + len(selected) >= source_workers:
            break
        if source in seen:
            continue
        seen.add(source)
        if source in COHORT_EXCLUSIVE_SOURCE_KEYS:
            if active or selected:
                continue
            return [source]
        lanes = source_worker_lanes(source)
        if lanes & (active_lanes | selected_lanes):
            continue
        selected.append(source)
        selected_lanes.update(lanes)
    return selected


@_defer_cleanup_signals()
def _terminate_cohort_processes(active: Iterable[CohortCollectionProcess]) -> None:
    """Terminate every active source process group before releasing the lock."""
    processes = list(active)
    # A broken process adapter or evidence sink must not prevent reaping the
    # remaining children, so these cleanup boundaries are intentionally broad.
    cleanup_errors: list[Exception] = []

    def record_log(item: CohortCollectionProcess, message: str) -> None:
        # Finalization may already have written and closed this log; a closed
        # informational log is not missing process evidence.
        if getattr(item.log_handle, "closed", False):
            return
        try:
            item.log_handle.write(message)
            item.log_handle.flush()
        except Exception as exc:  # noqa: BLE001
            cleanup_errors.append(exc)

    for item in processes:
        record_log(
            item,
            f"[{utc_now()}] interrupt: terminating process group {item.process.pid}\n",
        )
    settlement = settle_owned_groups(
        [
            item.owned_group or OwnedProcessGroup.from_spawn(item.process)
            for item in processes
        ],
        grace_seconds=COHORT_INTERRUPT_GRACE_SECONDS,
    )
    nested_settlement_known = True
    for item in processes:
        try:
            nested_settlement_known &= (
                cohort_exit_proves_settlement(item.source, item.process.returncode)
            )
        except (Exception, KeyboardInterrupt):  # noqa: BLE001 - missing proof stays unknown
            nested_settlement_known = False
    for item in processes:
        record_log(
            item,
            f"[{utc_now()}] process settlement: {json.dumps({'groups': settlement.groups, 'errors': settlement.errors})}\n",
        )
        try:
            item.log_handle.close()
        except Exception as exc:  # noqa: BLE001
            cleanup_errors.append(exc)
    if not settlement.settled or not nested_settlement_known:
        _mark_cpu_interrupt_evidence_failed(reaped=False)
        cleanup_errors.append(
            ProcessCleanupUnknown(
                f"owned process cleanup_unknown: {settlement.errors}; "
                f"nested settlement known={nested_settlement_known}"
            )
        )
    if cleanup_errors:
        first_error = cleanup_errors[0]
        error_type = (
            ProcessCleanupUnknown
            if not settlement.settled or not nested_settlement_known
            else RefreshError
        )
        raise error_type(
            "cohort cleanup completed with failed process or log evidence: "
            f"{first_error}"
        ) from first_error


def source_dependency_ready(run_dir: Path, manifest: dict[str, Any], source: str) -> bool:
    """Record a source-local hold after an ordinarily settled health refusal."""
    preflight = manifest.get("preflight", {})
    failure = None
    if preflight.get("healthcheck_rc") == 1 and requires_scraping_stack(source):
        failure = {"error": "Firecrawl unavailable before collection", "dependency": "scraping_stack"}
    elif source == "colliers-main":
        runtime_error = collector_runtime_dependency_error()
        if runtime_error:
            failure = {"error": runtime_error}
    if failure is None:
        return True
    checkpoint = manifest["sources"][source]
    checkpoint["state"] = "collect_infrastructure_failed"
    checkpoint["collection_preflight"] = {"ok": False, "checked_at": utc_now(), **failure}
    save_manifest(run_dir, manifest)
    return False


def _cohort_attempt(
    run_dir: Path,
    manifest: dict[str, Any],
    source: str,
    *,
    collector_concurrency: int,
) -> tuple[dict[str, Any], Path, Path, str] | None:
    """Durably create one coordinator-owned source collection attempt."""
    checkpoint = manifest["sources"][source]
    if not source_dependency_ready(run_dir, manifest, source):
        return None
    attempt_number = len(checkpoint["attempts"]) + 1
    attempt_started = utc_now()
    if (manifest["config"].get("pipeline") is True
            and parse_iso8601(attempt_started, field="attempt start") < parse_iso8601(manifest["started_at"], field="generation start")):
        raise ClockOrderingPending("wall clock precedes generation start")
    checkpoint.pop("clock_hold", None)
    attempt_log = run_dir / "logs" / f"{source}-collect-attempt-{attempt_number}.log"
    tmp_artifact = run_dir / "sources" / f"{source}.attempt-{attempt_number}.json.tmp"
    tmp_artifact.parent.mkdir(parents=True, exist_ok=True)
    evidence_config = manifest["config"].get("automatic_source_evidence")
    evidence_enabled = bool(evidence_config and source in evidence_config["source_keys"])
    if evidence_enabled:
        if os.path.lexists(tmp_artifact):
            raise RefreshError("automatic evidence attempt path already exists")
    else:
        tmp_artifact.unlink(missing_ok=True)
    partial_state = None
    if source in PARTIAL_PAGE_SOURCES:
        from cre_partial_page_custody import prepare
        partial_state = prepare(run_dir, attempt_number, source)
    attempt = {
        "number": attempt_number,
        "started_at": attempt_started,
        "finished_at": None,
        "rc": None,
        "log": _relative_to_run(attempt_log, run_dir),
        "temporary_artifact": _relative_to_run(tmp_artifact, run_dir),
        **({f"{source}_partial": partial_state} if partial_state is not None else {}),
        "freshness_overrides": {
            key: ("<run-local-path>" if str(run_dir) in value else value)
            for key, value in fresh_source_env(
                source,
                run_dir,
                generation_started_at=manifest["started_at"],
                attempt_number=attempt_number,
                collector_concurrency=collector_concurrency,
                lyon_bounded_search=source == "lyon-stahl",
                daum_verified_subset=current_inventory.is_verified_subset(
                    manifest["config"], source
                ),
                daum_subset_policy=current_inventory.subset_policy(manifest["config"], source),
            )[1].items()
        },
        "rejected_artifact": None,
        "rejected_artifact_sha256": None,
        "error": None,
    }
    if source == "colliers-main":
        # The worker does not write the manifest, including incremental chunks.
        attempt["chunks"] = []
    if evidence_enabled:
        from source_evidence import automatic
        automatic.mark_attempt(manifest, source, attempt, _relative_to_run(tmp_artifact, run_dir))
        from source_evidence import native_pages
        native_pages.mark(run_dir, manifest, source, attempt)
    checkpoint["attempts"].append(attempt)
    checkpoint["state"] = "collecting"
    checkpoint.pop("pipeline_stage", None)
    save_manifest(run_dir, manifest)
    return attempt, tmp_artifact, attempt_log, attempt_started


def _start_cohort_collection(
    run_dir: Path,
    manifest: dict[str, Any],
    source: str,
    *,
    page_cap: int,
    concurrency: int,
) -> CohortCollectionProcess | None:
    """Start one source collection in its own process group."""
    created = _cohort_attempt(
        run_dir,
        manifest,
        source,
        collector_concurrency=concurrency,
    )
    if created is None:
        return None
    attempt, tmp_artifact, attempt_log, attempt_started = created
    argv = build_cohort_collect_worker_argv(
        source,
        tmp_artifact,
        run_dir=run_dir,
        attempt_log=attempt_log,
        attempt_number=attempt["number"],
        generation_started_at=manifest["started_at"],
        page_cap=page_cap,
        concurrency=concurrency,
        transactions=tuple(manifest["config"]["transactions"]),
        daum_verified_subset=current_inventory.is_verified_subset(
            manifest["config"], source
        ),
        daum_subset_policy=current_inventory.subset_policy(manifest["config"], source),
    )
    attempt_log.parent.mkdir(parents=True, exist_ok=True)
    log_handle = attempt_log.open("a", encoding="utf-8")
    log_handle.write(f"[{utc_now()}] coordinator worker: {' '.join(argv)}\n")
    log_handle.flush()
    try:
        worker_env = safe_process_env()
        from source_evidence import native_pages
        native_pages.configure_worker_env(worker_env, run_dir, source, attempt,
                                          manifest["config"].get("automatic_source_evidence") or {})
        process = subprocess.Popen(
            argv,
            cwd=COLLECTOR_DIR,
            env=worker_env,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
    except OSError as exc:
        log_handle.write(f"[{utc_now()}] worker start failed: {exc}\n")
        log_handle.close()
        attempt["finished_at"] = utc_now()
        attempt["error"] = f"worker start failed: {exc}"
        checkpoint = manifest["sources"][source]
        checkpoint["state"] = "collect_failed"
        save_manifest(run_dir, manifest)
        return None
    return CohortCollectionProcess(
        source=source,
        process=process,
        log_handle=log_handle,
        tmp_artifact=tmp_artifact,
        attempt=attempt,
        attempt_started_at=attempt_started,
        owned_group=OwnedProcessGroup.from_spawn(process),
    )


def make_private_artifact(path: Path) -> None:
    """Tighten only a singly linked owned regular file, without following aliases."""
    descriptor = -1
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        opened = os.fstat(descriptor)
        named = path.lstat()
        if (not stat.S_ISREG(opened.st_mode) or opened.st_uid != os.getuid()
                or opened.st_nlink != 1 or not stat.S_ISREG(named.st_mode)
                or (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino)):
            raise ArtifactValidationError("artifact publication requires an owned, singly linked regular file")
        os.fchmod(descriptor, 0o600)
        after = os.fstat(descriptor)
        named = path.lstat()
        if (after.st_nlink != 1 or (after.st_dev, after.st_ino) != (named.st_dev, named.st_ino)
                or stat.S_IMODE(after.st_mode) != 0o600):
            raise ArtifactValidationError("artifact changed during private publication")
    except OSError as exc:
        raise ArtifactValidationError("artifact private publication refused") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _finalize_cohort_collection(
    run_dir: Path,
    manifest: dict[str, Any],
    item: CohortCollectionProcess,
    *,
    candidate_only: bool = False,
    clock_expired: bool = False,
) -> bool:
    """Validate and publish a completed source worker's artifact centrally."""
    checkpoint = manifest["sources"][item.source]
    rc = item.process.poll()
    if rc is None:
        raise RuntimeError("cannot finalize a running cohort source worker")
    if item.owned_group is None:
        item.owned_group = OwnedProcessGroup.from_spawn(item.process)
    if not getattr(item.owned_group, "gone", False):
        _require_completed_group_settlement(item.owned_group)
    provider_cleanup_unknown = (
        _provider_cleanup_unknown(item.source, rc)
        or (item.source == "kidder-mathews" and rc == COHORT_KIDDER_CLEANUP_UNKNOWN_EXIT)
    )
    if not provider_cleanup_unknown and not cohort_exit_proves_settlement(item.source, rc):
        raise ProcessCleanupUnknown(
            f"cohort worker exit {rc} does not prove nested command settlement"
        )
    recorded_attempts = checkpoint.get("attempts") or []
    recorded_attempt = recorded_attempts[-1] if recorded_attempts else None
    owns_completion = (
        checkpoint.get("state") == "collecting"
        and recorded_attempt is item.attempt
        and recorded_attempt.get("number") == item.attempt.get("number")
        and recorded_attempt.get("started_at") == item.attempt_started_at
        and recorded_attempt.get("finished_at") is None
        and recorded_attempt.get("temporary_artifact")
        == _relative_to_run(item.tmp_artifact, run_dir)
    )
    if not owns_completion:
        item.log_handle.write(
            f"[{utc_now()}] coordinator rejected stale or unowned completion\n"
        )
        item.log_handle.close()
        raise RefreshError(
            "cohort completion does not own the current source attempt: "
            f"{item.source} attempt {item.attempt.get('number')}"
        )
    finished_at = utc_now()
    if provider_cleanup_unknown:
        item.log_handle.close()
        item.attempt.update(rc=rc, finished_at=finished_at)
        _refuse_unsettled_provider_collection(run_dir, manifest, item.source, item.attempt, item.tmp_artifact)
    if (manifest["config"].get("pipeline") is True
            and parse_iso8601(finished_at, field="attempt finish") < parse_iso8601(item.attempt_started_at, field="attempt start")):
        if not clock_expired:
            raise ClockOrderingPending("wall clock precedes attempt start")
        item.log_handle.write(f"[{finished_at}] coordinator refused reversed attempt clock\n")
        item.log_handle.close()
        item.attempt.update(rc=rc, finished_at=finished_at, error="wall clock did not reach attempt start",
                            clock_order_refused=True)
        mark_source_document_settlement(manifest, item.attempt)
        if item.attempt.get("native_source_evidence"):
            from source_evidence import native_pages
            native_pages.settle(run_dir, manifest, item.source, item.attempt, save_manifest)
        item.attempt["rejected_artifact"], item.attempt["rejected_artifact_sha256"] = archive_rejected_with_evidence(
            item.tmp_artifact, run_dir, manifest, item.source, item.attempt)
        rejected = item.attempt["rejected_artifact"]
        seal_source_evidence(run_dir, manifest, item.source, item.attempt,
                             run_dir / rejected if rejected else item.tmp_artifact)
        checkpoint["clock_hold"] = {"phase": "finish", "generation_id": manifest["run_id"],
                                    "attempt_count": len(checkpoint["attempts"])}
        checkpoint["state"] = "collect_infrastructure_failed"
        save_manifest(run_dir, manifest)
        return False
    item.log_handle.write(f"[{finished_at}] coordinator observed rc={rc}\n")
    item.log_handle.close()
    item.attempt["rc"] = rc
    item.attempt["finished_at"] = finished_at
    mark_source_document_settlement(manifest, item.attempt)
    if item.attempt.get("native_source_evidence"):
        from source_evidence import native_pages
        native_pages.settle(run_dir, manifest, item.source, item.attempt, save_manifest)
    if rc != 0:
        item.attempt["error"] = f"collector exited {rc}"
        (
            item.attempt["rejected_artifact"],
            item.attempt["rejected_artifact_sha256"],
        ) = archive_rejected_with_evidence(
            item.tmp_artifact, run_dir, manifest, item.source, item.attempt
        )
        seal_source_evidence(run_dir, manifest, item.source, item.attempt,
                             run_dir / item.attempt["rejected_artifact"] if item.attempt["rejected_artifact"] else item.tmp_artifact)
        if (item.source == "avison-young"
                and prepare_avison_positive_candidate(run_dir, manifest, item.attempt, candidate_only=candidate_only)):
            return True
        if item.source == "matthews":
            retain_matthews_partial_candidate(run_dir, manifest, item.attempt)
            if promote_matthews_partial_candidate(run_dir, manifest, item.attempt, candidate_only=candidate_only):
                return True
        if (item.source == "franklin-street" and rc == COHORT_SETTLED_FAILURE_EXIT
                and prepare_franklin_partial_candidate(run_dir, manifest, item.attempt, candidate_only=candidate_only)):
            return True
        checkpoint["state"] = "collect_failed"
        terminal = None
        if rc == SETTLED_PROVIDER_STOP_EXIT:
            terminal = {"code": SETTLED_PROVIDER_STOP_CODE, "source_key": item.source}
        elif item.source == "kidder-mathews":
            for status, exit_code in COHORT_SETTLED_KIDDER_EXITS.items():
                if rc == exit_code:
                    terminal = {"code": KIDDER_TERMINAL_CODE, "http_status": status}
                    break
        elif item.source == "avison-young":
            if rc == COHORT_SETTLED_AVISON_TERMINAL_404_EXIT:
                terminal = {"code": AVISON_YOUNG_TERMINAL_FAILURE_CODE, "http_status": 404}
            elif rc in AVISON_YOUNG_BLOCKED_CODES:
                terminal = {"code": AVISON_YOUNG_BLOCKED_CODES[rc]}
        elif item.source == "colliers-main" and rc == COHORT_SETTLED_COLLIERS_BOOTSTRAP_DENIED_EXIT:
            terminal = {"code": COLLIERS_MAIN_BOOTSTRAP_FAILURE_CODE, "http_status": 403}
        elif item.source == "colliers-main" and rc == COHORT_SETTLED_COLLIERS_RATE_LIMIT_EXIT:
            terminal = {"code": COLLIERS_MAIN_RATE_LIMIT_FAILURE_CODE, "http_status": 429}
        elif item.source == "jll" and rc == COHORT_SETTLED_JLL_MAIN_SEARCH_OPERATION_REJECTED_EXIT:
            terminal = {"code": JLL_MAIN_SEARCH_OPERATION_REJECTED_CODE, "http_status": 400}
        elif item.source == "pyramid-brokerage":
            for status, exit_code in COHORT_SETTLED_PYRAMID_DENIED_EXITS.items():
                if rc == exit_code:
                    terminal = {"code": PYRAMID_DENIED_FAILURE_CODE, "http_status": status}
                    break
        if terminal is not None:
            terminal["attempt_number"] = item.attempt["number"]
            item.attempt["terminal_failure"] = terminal
            checkpoint["terminal_collection_failure"] = terminal
            item.attempt["error"] = (
                f"typed terminal {SETTLED_PROVIDER_STOP_CODE}; see private attempt log"
                if rc == SETTLED_PROVIDER_STOP_EXIT
                else "typed terminal Kidder inventory response; see private attempt log"
                if item.source == "kidder-mathews"
                else f"typed terminal {terminal['code']}; see private attempt log"
                if item.source == "avison-young"
                else "typed terminal Pyramid access denial; see private attempt log"
                if item.source == "pyramid-brokerage"
                else "typed terminal JLL Main SearchResults HTTP 400; see private attempt log"
                if item.source == "jll"
                else "typed terminal Colliers Main HTTP 429; see private attempt log"
                if terminal["http_status"] == 429
                else "typed terminal browser bootstrap HTTP 403; see private attempt log"
            )
        save_manifest(run_dir, manifest)
        return False
    try:
        if not item.tmp_artifact.exists() and not item.tmp_artifact.is_symlink():
            seal_source_evidence(run_dir, manifest, item.source, item.attempt, item.tmp_artifact)
        make_private_artifact(item.tmp_artifact)
    except ArtifactValidationError as exc:
        refuse_unsafe_source_evidence(run_dir, manifest, item.source, item.attempt)
        checkpoint["state"] = "artifact_rejected"
        item.attempt["error"] = str(exc)
        save_manifest(run_dir, manifest)
        return False
    seal_source_evidence(run_dir, manifest, item.source, item.attempt, item.tmp_artifact)
    if candidate_only:
        if item.tmp_artifact.is_symlink() or not item.tmp_artifact.is_file():
            checkpoint["state"] = "artifact_rejected"
            item.attempt["error"] = "collector did not publish a regular candidate"
            save_manifest(run_dir, manifest)
            return False
        canonical = run_dir / "sources" / f"{item.source}.json"
        os.replace(item.tmp_artifact, canonical)
        make_private_artifact(canonical)
        if item.source in PARTIAL_PAGE_SOURCES:
            settle_partial_pages(run_dir, item.attempt, canonical, item.source)
        identity = canonical.stat()
        checkpoint["candidate"] = {
            "path": _relative_to_run(canonical, run_dir),
            "attempt_started_at": item.attempt_started_at,
            "attempt_number": item.attempt["number"],
            "file_identity": [identity.st_dev, identity.st_ino, identity.st_size,
                              identity.st_mtime_ns, identity.st_ctime_ns],
            "bytes": identity.st_size,
        }
        checkpoint["state"] = "candidate"
        save_manifest(run_dir, manifest)
        return True
    try:
        generation_bound = (
            item.source in STRICT_FRESHNESS_SOURCE_KEYS
            or item.source in PROPERTY_DETAIL_FRESHNESS_SOURCE_KEYS
        )
        stats = validate_source_artifact(
            item.tmp_artifact,
            item.source,
            item.attempt_started_at,
            require_strict_freshness=item.source in STRICT_FRESHNESS_SOURCE_KEYS,
            expected_generation_id=run_dir.name if generation_bound else None,
            expected_generation_started_at=(
                manifest["started_at"] if generation_bound else None
            ),
            expected_transactions=tuple(manifest["config"]["transactions"]),
            daum_verified_subset=current_inventory.is_verified_subset(
                manifest["config"], item.source
            ),
            pyramid_subset_allowed=pyramid_subset_authorized(manifest["config"], item.source),
        )
    except ArtifactValidationError as exc:
        item.attempt["error"] = str(exc)
        (
            item.attempt["rejected_artifact"],
            item.attempt["rejected_artifact_sha256"],
        ) = archive_rejected_with_evidence(
            item.tmp_artifact, run_dir, manifest, item.source, item.attempt
        )
        if item.source == "foundry-commercial" and prepare_foundry_active_peers_candidate(
                run_dir, manifest, item.attempt, candidate_only=candidate_only):
            return True
        if item.source == "matthews":
            retain_matthews_partial_candidate(run_dir, manifest, item.attempt)
            if promote_matthews_partial_candidate(run_dir, manifest, item.attempt, candidate_only=candidate_only):
                return True
        if item.source == "franklin-street" and prepare_franklin_partial_candidate(
                run_dir, manifest, item.attempt, candidate_only=candidate_only):
            return True
        checkpoint["state"] = "artifact_rejected"
        save_manifest(run_dir, manifest)
        return False
    canonical = run_dir / "sources" / f"{item.source}.json"
    os.replace(item.tmp_artifact, canonical)
    make_private_artifact(canonical)
    if item.source in PARTIAL_PAGE_SOURCES:
        settle_partial_pages(run_dir, item.attempt, canonical, item.source)
    stats["sha256"] = sha256_file(canonical)
    stats["bytes"] = canonical.stat().st_size
    checkpoint["artifact"] = {
        **stats,
        "path": _relative_to_run(canonical, run_dir),
        "attempt_started_at": item.attempt_started_at,
    }
    checkpoint["state"] = "validated"
    save_manifest(run_dir, manifest)
    return True


def collector_runtime_dependency_error() -> str | None:
    """Return a compact error when the collector checkout cannot import deps.

    A failed import is an execution-environment failure, not a source response.
    Check it before recording a bounded source attempt so an isolated worktree
    without node_modules cannot burn retries or muddy source evidence.
    """
    try:
        proc = subprocess.run(
            [
                "node",
                "--input-type=module",
                "--eval",
                "await Promise.all([import('cheerio'), import('@mendable/firecrawl-js')])",
            ],
            cwd=COLLECTOR_DIR,
            env=safe_process_env(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
    except OSError as exc:
        return f"collector runtime dependency preflight could not start: {exc}"
    if proc.returncode == 0:
        return None
    detail = (proc.stderr or "dependency import failed").strip().splitlines()[-1]
    return f"collector runtime dependencies are unavailable: {detail[:300]}"


def git_identity() -> tuple[str, bool]:
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    dirty = bool(
        subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=normal"],
            cwd=REPO_ROOT,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    )
    return sha, dirty


def database_target_fingerprint(env_file: str | None) -> dict[str, str]:
    """Return a credential-free identity for the selected PostgreSQL target."""
    db_url, _env_path = load_db_url(env_file)
    try:
        return database_target_fingerprint_from_url(db_url)
    except ValueError as exc:
        raise RefreshError(f"cannot bind database target: {exc}") from exc


def new_manifest(
    run_dir: Path,
    *,
    git_sha: str,
    git_dirty: bool,
    sources: Sequence[str],
    page_cap: int,
    concurrency: int,
    source_workers: int | None = None,
    max_host_cpu_percent: float = DEFAULT_MAX_HOST_CPU_PERCENT,
    cpu_sustain_seconds: float = DEFAULT_CPU_SUSTAIN_SECONDS,
    cpu_sample_seconds: float = DEFAULT_CPU_SAMPLE_SECONDS,
    memory_sustain_seconds: float = DEFAULT_MEMORY_SUSTAIN_SECONDS,
    memory_sample_seconds: float = DEFAULT_MEMORY_SAMPLE_SECONDS,
    transactions: Sequence[str] = TRANSACTIONS,
    admit_baseline_hold_additively: bool = False,
    admit_foundry_first_seen: bool = False,
    admit_current_inventory_source: str | None = None,
    admit_daum_verified_subset: bool = False,
    daum_subset_policy: str = "tenure-only-v1",
    pipeline: bool = False,
    admit_current_inventory_sources: Sequence[str] = (),
    database_target: Mapping[str, str] | None = None,
    automatic_source_evidence: Mapping[str, Any] | None = None,
    source_document_acquisition: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    source_workers = resolve_source_workers(pipeline, source_workers)
    now = utc_now()
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_dir.name,
        "status": "running",
        "started_at": now,
        "updated_at": now,
        "finished_at": None,
        "collector_git_sha": git_sha,
        "collector_git_dirty": git_dirty,
        "scope": {
            "kind": (
                "collector_registry"
                if tuple(transactions) == TRANSACTIONS
                else "collector_registry_transaction_subset"
            ),
            "source_keys": list(sources),
            "unsupported_active_rows_before": None,
        },
        "config": {
            "sources": list(sources),
            "transactions": list(transactions),
            "max_items": 0,
            "page_cap": page_cap,
            "concurrency": concurrency,
            "source_workers": source_workers,
            "host_cpu_guard": {
                "max_host_cpu_percent": max_host_cpu_percent,
                "sustain_seconds": cpu_sustain_seconds,
                "sample_seconds": cpu_sample_seconds,
                **cpu_guard_actions(),
            },
            "host_memory_guard": memory_guard_config(
                memory_sustain_seconds, memory_sample_seconds
            ),
            "additive": True,
            "status_activation": False,
            "mark_missing": False,
            "admit_baseline_hold_additively": admit_baseline_hold_additively,
        },
        "preflight": {
            "database_target": dict(database_target) if database_target else None,
        },
        "sources": {
            source: {
                "state": "pending",
                "attempts": [],
                "artifact": None,
                "gate": None,
                "dry_run": None,
                "ingest": None,
                "readback": None,
            }
            for source in sources
        },
        "aggregate_gate": None,
        "validation": None,
        "resource_stop": None,
        "error": None,
    }

    if admit_foundry_first_seen:
        manifest["config"]["admit_foundry_first_seen"] = True
    if pipeline:
        manifest["config"]["pipeline"] = True
        current_inventory.validate_options(
            admit_current_inventory_sources,
            sources,
            transactions,
            pipeline=True,
            daum_verified_subset=admit_daum_verified_subset,
            daum_subset_policy=daum_subset_policy,
            additive_hold=admit_baseline_hold_additively,
            allow_dirty=git_dirty,
        )
        manifest["config"]["current_inventory_admissions"] = (
            current_inventory.configuration_map(
            admit_current_inventory_sources,
                sources,
                daum_verified_subset=admit_daum_verified_subset,
                daum_subset_policy=daum_subset_policy,
            )
        )
    if admit_daum_verified_subset:
        current_inventory.validate_options(
            [admit_current_inventory_source] if admit_current_inventory_source else [],
            sources,
            transactions,
            pipeline=pipeline,
            additive_hold=admit_baseline_hold_additively,
            daum_verified_subset=True,
            daum_subset_policy=daum_subset_policy,
            allow_dirty=git_dirty,
        )
        if not pipeline:
            manifest["config"]["current_inventory_admission"] = (
                current_inventory.subset_configuration(daum_subset_policy)
            )
    if admit_current_inventory_source is not None:
        current_inventory.validate_option(
            admit_current_inventory_source,
            sources,
            transactions,
            additive_hold=admit_baseline_hold_additively,
            allow_dirty=git_dirty,
        )
        manifest["config"]["current_inventory_admission"] = (
            current_inventory.configuration(admit_current_inventory_source)
        )
    if admit_daum_verified_subset:
        manifest["scope"].update(
            kind="collector_registry_verified_subset", whole_source_coverage=False
        )
    if automatic_source_evidence is not None:
        manifest["config"]["automatic_source_evidence"] = dict(automatic_source_evidence)
    if source_document_acquisition is not None:
        manifest["config"]["source_document_acquisition"] = dict(source_document_acquisition)
    return manifest


def load_resume_manifest(
    manifest_path: Path,
    *,
    git_sha: str,
    sources: Sequence[str],
    page_cap: int,
    concurrency: int,
    source_workers: int | None = None,
    max_host_cpu_percent: float = DEFAULT_MAX_HOST_CPU_PERCENT,
    cpu_sustain_seconds: float = DEFAULT_CPU_SUSTAIN_SECONDS,
    cpu_sample_seconds: float = DEFAULT_CPU_SAMPLE_SECONDS,
    memory_sustain_seconds: float = DEFAULT_MEMORY_SUSTAIN_SECONDS,
    memory_sample_seconds: float = DEFAULT_MEMORY_SAMPLE_SECONDS,
    transactions: Sequence[str] = TRANSACTIONS,
    admit_baseline_hold_additively: bool = False,
    admit_foundry_first_seen: bool = False,
    admit_current_inventory_source: str | None = None,
    admit_daum_verified_subset: bool = False,
    daum_subset_policy: str = "tenure-only-v1",
    pipeline: bool = False,
    admit_current_inventory_sources: Sequence[str] = (),
    database_target: Mapping[str, str] | None = None,
    automatic_source_evidence: Mapping[str, Any] | None = None,
    source_document_acquisition: Mapping[str, Any] | None = None,
    max_age_hours: float = DEFAULT_MAX_RESUME_AGE_HOURS,
    now: datetime | None = None,
) -> dict[str, Any]:
    source_workers = resolve_source_workers(pipeline, source_workers)
    value = _load_json(manifest_path)
    if "cleanup_unknown" in str(value.get("error", "")) or (
        (value.get("resource_stop") or {}).get("owned_processes_reaped") is False
    ):
        raise ProcessCleanupUnknown(
            "manual owned-process settlement required before resume"
        )
    if value.get("schema_version") != SCHEMA_VERSION:
        raise RefreshError("unsupported checkpoint manifest schema")
    if value.get("collector_git_sha") != git_sha:
        raise RefreshError("cannot resume with a different collector Git SHA")
    if pipeline and value.get("pipeline"):
        raise GlobalStageError("pipeline resume requires manual exact-generation reconciliation; no mixed-stage replay")
    expected = {
        "sources": list(sources),
        "transactions": list(transactions),
        "max_items": 0,
        "page_cap": page_cap,
        "concurrency": concurrency,
        "source_workers": source_workers,
        "host_cpu_guard": {
            "max_host_cpu_percent": max_host_cpu_percent,
            "sustain_seconds": cpu_sustain_seconds,
            "sample_seconds": cpu_sample_seconds,
            **cpu_guard_actions(),
        },
        "host_memory_guard": memory_guard_config(
            memory_sustain_seconds, memory_sample_seconds
        ),
        "additive": True,
        "status_activation": False,
        "mark_missing": False,
        "admit_baseline_hold_additively": admit_baseline_hold_additively,
    }
    if admit_foundry_first_seen:
        expected["admit_foundry_first_seen"] = True
    if automatic_source_evidence is not None:
        expected["automatic_source_evidence"] = dict(automatic_source_evidence)
    if source_document_acquisition is not None:
        expected["source_document_acquisition"] = dict(source_document_acquisition)
    if pipeline:
        expected["pipeline"] = True
        current_inventory.validate_options(
            admit_current_inventory_sources,
            sources,
            transactions,
            pipeline=True,
            daum_verified_subset=admit_daum_verified_subset,
            daum_subset_policy=daum_subset_policy,
            additive_hold=admit_baseline_hold_additively,
            allow_dirty=False,
        )
        expected["current_inventory_admissions"] = current_inventory.configuration_map(
            admit_current_inventory_sources,
            sources,
            daum_verified_subset=admit_daum_verified_subset,
            daum_subset_policy=daum_subset_policy,
        )
    if admit_daum_verified_subset:
        current_inventory.validate_options(
            [admit_current_inventory_source] if admit_current_inventory_source else [],
            sources,
            transactions,
            pipeline=pipeline,
            additive_hold=admit_baseline_hold_additively,
            daum_verified_subset=True,
            daum_subset_policy=daum_subset_policy,
        )
        if not pipeline:
            expected["current_inventory_admission"] = (
                current_inventory.subset_configuration(daum_subset_policy)
            )
    if admit_current_inventory_source is not None:
        current_inventory.validate_option(
            admit_current_inventory_source,
            sources,
            transactions,
            additive_hold=admit_baseline_hold_additively,
        )
        expected["current_inventory_admission"] = current_inventory.configuration(
            admit_current_inventory_source
        )
    recorded_config = dict(value.get("config") or {})
    # Checkpoints created before these config blocks retain their exact prior
    # contracts. Normalize in memory for comparison and for the next canonical
    # save; the durable file remains untouched until a later state transition.
    recorded_config.setdefault("source_workers", 1)
    recorded_config.setdefault(
        "host_cpu_guard",
        {
            # Checkpoints old enough to omit this block ran under the last
            # fixed guard profile. Preserve that identity instead of silently
            # reinterpreting them with today's defaults.
            "max_host_cpu_percent": LEGACY_MAX_HOST_CPU_PERCENT,
            "sustain_seconds": LEGACY_CPU_SUSTAIN_SECONDS,
            "sample_seconds": LEGACY_CPU_SAMPLE_SECONDS,
            "action": "interrupt_and_checkpoint",
            "telemetry_failure_action": "interrupt_and_checkpoint",
        },
    )
    if sys.platform.startswith("linux") and "host_memory_guard" not in recorded_config:
        # An absent Linux block cannot establish which versioned policy ran.
        raise RefreshError(
            "resume configuration differs: Linux memory policy is missing"
        )
    recorded_config.setdefault("host_memory_guard", memory_guard_config())
    if recorded_config != expected:
        raise RefreshError("resume configuration differs from the manifest")
    value["config"] = recorded_config
    if database_target is not None:
        recorded_target = (value.get("preflight") or {}).get("database_target")
        if recorded_target != dict(database_target):
            raise RefreshError("cannot resume against a different database target")
    if not isinstance(value.get("sources"), dict):
        raise RefreshError("manifest sources checkpoint map is missing")
    if not math.isfinite(max_age_hours) or max_age_hours <= 0:
        raise RefreshError("maximum resume age must be finite and positive")
    started_at = parse_iso8601(
        value.get("started_at"),
        field="manifest.started_at",
    )
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    age = current - started_at
    if age < timedelta(0):
        raise RefreshError(
            "checkpoint generation starts in the future; "
            "start a new refresh generation instead of resuming"
        )
    if age > timedelta(hours=max_age_hours):
        raise RefreshError(
            f"checkpoint generation is older than {max_age_hours:g} hours; "
            "start a new refresh generation instead of resuming"
        )
    return value


def _require_canonical_manifest_identity(
    run_dir: Path,
    manifest: Mapping[str, Any],
) -> None:
    """Refuse to replace a checkpoint with a partial diagnostic projection."""
    config = manifest.get("config")
    config_sources = config.get("sources") if isinstance(config, dict) else None
    sources = manifest.get("sources")
    preflight = manifest.get("preflight")
    required_config_keys = {
        "sources",
        "transactions",
        "max_items",
        "page_cap",
        "concurrency",
        "source_workers",
        "host_cpu_guard",
        "additive",
        "status_activation",
        "mark_missing",
        "admit_baseline_hold_additively",
    }
    identity_complete = (
        manifest.get("schema_version") == SCHEMA_VERSION
        and manifest.get("run_id") == run_dir.name
        and isinstance(manifest.get("collector_git_sha"), str)
        and bool(manifest["collector_git_sha"])
        and isinstance(config, dict)
        and required_config_keys.issubset(config)
        and isinstance(config_sources, list)
        and bool(config_sources)
        and all(isinstance(source, str) and source for source in config_sources)
        and len(config_sources) == len(set(config_sources))
        and isinstance(sources, dict)
        and set(sources) == set(config_sources)
        and len(sources) == len(config_sources)
        and isinstance(preflight, dict)
        and "database_target" in preflight
    )
    if not identity_complete:
        raise GlobalStageError(
            "refusing to save incomplete checkpoint manifest identity"
        )


def save_manifest(run_dir: Path, manifest: dict[str, Any]) -> None:
    _require_canonical_manifest_identity(run_dir, manifest)
    manifest["updated_at"] = utc_now()
    atomic_write_json(run_dir / "manifest.json", manifest)


def manifest_database_target_sha256(
    manifest: Mapping[str, Any],
) -> str | None:
    """Return the bound target hash; test-only manifests may be intentionally unbound."""
    target = (manifest.get("preflight") or {}).get("database_target")
    if target is None:
        return None
    if (
        not isinstance(target, dict)
        or target.get("algorithm") != "sha256"
        or not isinstance(target.get("value"), str)
        or not re.fullmatch(r"[0-9a-f]{64}", target["value"])
    ):
        raise GlobalStageError("checkpoint database target fingerprint is malformed")
    return target["value"]


def _relative_to_run(path: Path, run_dir: Path) -> str:
    return str(path.relative_to(run_dir))


def seal_source_evidence(run_dir: Path, manifest: dict, source: str, attempt: dict, artifact: Path) -> None:
    if "automatic_source_evidence" not in manifest["config"]:
        return
    from source_evidence import automatic
    if git_identity() != (manifest["collector_git_sha"], False):
        attempt["source_evidence"] = {"state": "refused", "reason": "collector_identity_changed"}
        manifest["automatic_source_evidence_paused"] = True
    else:
        was_paused = manifest.get("automatic_source_evidence_paused", False)
        automatic.seal(run_dir, manifest, source, attempt, artifact)
        native = attempt.get("native_source_evidence") or {}
        if (not was_paused and (attempt.get("source_evidence") or {}).get("state") == "refused"
                and any(page.get("state") == "pending" for page in native.get("pages", []))):
            manifest["automatic_source_evidence_paused"] = False
    save_manifest(run_dir, manifest)


def refuse_unsafe_source_evidence(run_dir: Path, manifest: dict, source: str, attempt: dict) -> None:
    config = manifest["config"].get("automatic_source_evidence")
    state = attempt.get("source_evidence") or {}
    if not config or source not in config["source_keys"] or state.get("state") not in (None, "awaiting_artifact"):
        return
    attempt["source_evidence"] = {"state": "refused", "reason": "unsafe_artifact"}
    if not any(page.get("state") == "pending" for page in (attempt.get("native_source_evidence") or {}).get("pages", [])):
        manifest["automatic_source_evidence_paused"] = True
    manifest["automatic_source_evidence_status"] = "incomplete"
    save_manifest(run_dir, manifest)


def settle_partial_pages(run_dir: Path, attempt: dict, main: Path | None, source: str = "cbre") -> None:
    """Keep large collector JSON parsing outside a pipeline coordinator."""
    if not isinstance(attempt.get(f"{source}_partial"), dict):
        return
    from cre_partial_page_custody import settle
    if main is not None and main.is_file() and artifact_compute_enabled():
        try:
            result = run_artifact_compute(run_dir, "partial_pages", {
                "path": str(main), "run_dir": str(run_dir), "attempt": attempt, "source": source,
            })
            state = result.get(f"{source}_partial")
            if not isinstance(state, dict) or state.get("path") != attempt[f"{source}_partial"].get("path"):
                raise ValueError("partial sidecar identity changed")
            attempt[f"{source}_partial"] = state
        except CpuTelemetryError:
            raise
        except (OSError, GlobalStageError, ArtifactValidationError, ValueError, TypeError, KeyError):
            attempt[f"{source}_partial"]["state"] = "unverified"
        return
    settle(run_dir, attempt, main, source)


def archive_rejected_with_evidence(tmp_artifact: Path, run_dir: Path, manifest: dict,
                                   source: str, attempt: dict) -> tuple[str | None, str | None]:
    try:
        result = _archive_rejected(tmp_artifact, run_dir, source, attempt["number"])
        if source in PARTIAL_PAGE_SOURCES:
            settle_partial_pages(run_dir, attempt, run_dir / result[0] if result[0] else None, source)
        return result
    except ArtifactValidationError:
        refuse_unsafe_source_evidence(run_dir, manifest, source, attempt)
        raise


def prepare_foundry_active_peers_candidate(run_dir, manifest, attempt, *, candidate_only):
    from foundry.admission import prepare

    try:
        path, info = prepare(run_dir, manifest, attempt, producer=git_identity())
        measured = validate_source_artifact(
            path, "foundry-commercial", attempt["started_at"], expected_generation_id=manifest["run_id"],
            expected_generation_started_at=manifest["started_at"],
            expected_transactions=tuple(manifest["config"]["transactions"]),
        )
    except (OSError, TypeError, KeyError, ValueError, RuntimeError, ArtifactValidationError):
        return None
    checkpoint = manifest["sources"]["foundry-commercial"]
    if candidate_only:
        identity = path.stat()
        checkpoint["candidate"] = {
            "path": info["path"], "attempt_started_at": attempt["started_at"], "attempt_number": attempt["number"],
            "file_identity": [identity.st_dev, identity.st_ino, identity.st_size, identity.st_mtime_ns, identity.st_ctime_ns],
            "bytes": identity.st_size, "original_sha256": info["original_sha256"],
        }
        checkpoint["state"] = "candidate"
    else:
        checkpoint["artifact"] = {**measured, **info}
        checkpoint["state"] = "validated"
    save_manifest(run_dir, manifest)
    return path, {**measured, **info}


def prepare_avison_positive_candidate(run_dir, manifest, attempt, *, candidate_only):
    from avison.admission import prepare
    from avison.settled_rate_limit import RATE_LIMIT_EXITS

    rc = attempt.get("rc")
    if rc not in (72, 102, *RATE_LIMIT_EXITS):
        return None
    checkpoint = manifest["sources"]["avison-young"]
    if rc in RATE_LIMIT_EXITS:
        terminal = {"code": "AVISON_YOUNG_ACCESS_DENIED", "attempt_number": attempt["number"]}
        attempt["terminal_failure"] = terminal
        checkpoint["terminal_collection_failure"] = terminal
    try:
        path, info = prepare(run_dir, manifest, attempt, producer=git_identity())
        measured = validate_source_artifact(
            path, "avison-young", attempt["started_at"], expected_generation_id=manifest["run_id"],
            expected_generation_started_at=manifest["started_at"],
            expected_transactions=tuple(manifest["config"]["transactions"]),
        )
    except (OSError, TypeError, KeyError, ValueError, RuntimeError, ArtifactValidationError):
        return None
    if candidate_only:
        identity = path.stat()
        checkpoint["candidate"] = {
            "path": info["path"], "attempt_started_at": attempt["started_at"], "attempt_number": attempt["number"],
            "file_identity": [identity.st_dev, identity.st_ino, identity.st_size, identity.st_mtime_ns, identity.st_ctime_ns],
            "bytes": identity.st_size, "original_sha256": info["original_sha256"],
        }
        checkpoint["state"] = "candidate"
    else:
        checkpoint["artifact"] = {**measured, **info}
        checkpoint["state"] = "validated"
    save_manifest(run_dir, manifest)
    return path, {**measured, **info}


def retain_matthews_partial_candidate(run_dir, manifest, attempt):
    """Seal eligible peers for later admission without changing failed state."""
    if not attempt.get("rejected_artifact") or not attempt.get("rejected_artifact_sha256"):
        return
    from matthews_partial.checkpoint import prepare_candidate

    try:
        info = prepare_candidate(run_dir, manifest, attempt, git_identity=git_identity,
                                 settled_rcs=(0, 1, COHORT_SETTLED_FAILURE_EXIT))
    except (OSError, RuntimeError, ValueError, TypeError, KeyError):
        attempt["matthews_partial_candidate"] = {"state": "refused"}
        return
    attempt["matthews_partial_candidate"] = {"state": "sealed_unadmitted", **info}


def promote_matthews_partial_candidate(run_dir, manifest, attempt, *, candidate_only):
    """Promote a rechecked partial gate projection into the existing checkpoint."""
    from matthews_partial.checkpoint import recheck_candidate

    candidate = attempt.get("matthews_partial_candidate") or {}
    if candidate.get("state") != "sealed_unadmitted":
        return None
    try:
        recheck_candidate(run_dir, manifest, attempt, git_identity=git_identity,
                          target_sha256=manifest_database_target_sha256(manifest),
                          settled_rcs=(0, 1, COHORT_SETTLED_FAILURE_EXIT))
        path = run_dir / candidate["gate_path"]
        stats = validate_source_artifact(path, "matthews", attempt["started_at"],
            require_strict_freshness=True, expected_generation_id=manifest["run_id"],
            expected_generation_started_at=manifest["started_at"],
            expected_transactions=tuple(manifest["config"]["transactions"]))
    except (OSError, RuntimeError, ValueError, TypeError, KeyError) as exc:
        if _cleanup_unknown_in_chain(exc):
            raise GlobalStageError("Matthews candidate worker settlement unknown") from exc
        return None
    checkpoint = manifest["sources"]["matthews"]
    if candidate_only:
        identity = path.stat()
        checkpoint["candidate"] = {"path": candidate["gate_path"], "attempt_started_at": attempt["started_at"],
            "attempt_number": attempt["number"], "file_identity": [identity.st_dev, identity.st_ino, identity.st_size,
            identity.st_mtime_ns, identity.st_ctime_ns], "bytes": identity.st_size}
        checkpoint["state"] = "candidate"
    else:
        checkpoint["artifact"] = {**stats, "path": candidate["gate_path"], "attempt_started_at": attempt["started_at"]}
        checkpoint["state"] = "validated"
    save_manifest(run_dir, manifest)
    return path, stats


def prepare_franklin_partial_candidate(run_dir, manifest, attempt, *, candidate_only):
    """Publish preliminary Franklin cards; later gates still require exact claims."""
    relative = attempt.get("rejected_artifact")
    digest = attempt.get("rejected_artifact_sha256")
    if not relative or not digest:
        return None
    from cre_franklin_site_partial import prepare_candidate

    try:
        info = prepare_candidate(run_dir, manifest, attempt, relative, digest,
                                 safe_process_env(), git_identity=git_identity)
        path = run_dir / info["path"]
        stats = validate_source_artifact(
            path, "franklin-street", attempt["started_at"], require_strict_freshness=True,
            expected_generation_id=manifest["run_id"], expected_generation_started_at=manifest["started_at"],
            expected_transactions=tuple(manifest["config"]["transactions"]),
        )
    except (OSError, RuntimeError, ValueError, TypeError, KeyError) as exc:
        if _cleanup_unknown_in_chain(exc):
            raise GlobalStageError("Franklin candidate worker settlement unknown") from exc
        return None
    checkpoint = manifest["sources"]["franklin-street"]
    checkpoint["franklin_original"] = {
        "path": relative, "sha256": digest, "attempt_number": attempt["number"],
        "buildout_pending": info["buildout_pending"], "held_observations": info["held_observations"],
    }
    if candidate_only:
        identity = path.stat()
        checkpoint["candidate"] = {
            "path": info["path"], "attempt_started_at": attempt["started_at"],
            "attempt_number": attempt["number"],
            "file_identity": [identity.st_dev, identity.st_ino, identity.st_size,
                              identity.st_mtime_ns, identity.st_ctime_ns],
            "bytes": identity.st_size,
        }
        checkpoint["state"] = "candidate"
    else:
        checkpoint["artifact"] = {**stats, "path": info["path"],
                                   "attempt_started_at": attempt["started_at"]}
        checkpoint["state"] = "validated"
    save_manifest(run_dir, manifest)
    return path, stats


def save_foreground_evidence(run_dir: Path, manifest: dict) -> None:
    """Persist work, then honor a sticky watchdog trip before more foreground I/O.

    Owned-process cleanup briefly defers signals. Watchdogs still record their
    trip, so a signal deferred in that window must not permit another request.
    Terminal/error publication continues to use save_manifest directly.
    """
    save_manifest(run_dir, manifest)
    reason = _peek_cpu_guard_trip()
    if reason is not None:
        raise CpuGuardTrip(reason)


def pump_source_evidence(run_dir: Path, manifest: dict) -> None:
    if "automatic_source_evidence" not in manifest["config"]:
        return
    from source_evidence import automatic, guarded_fence
    try:
        guarded_fence.require_clear(canonical_shared_lock_dir())
    except (OSError, ValueError):
        manifest["automatic_source_evidence_paused"] = True
        manifest["automatic_source_evidence_status"] = "incomplete"
        save_manifest(run_dir, manifest)
        return
    if git_identity() != (manifest["collector_git_sha"], False):
        manifest["automatic_source_evidence_paused"] = True
        save_manifest(run_dir, manifest)
        return
    automatic.pump(run_dir, manifest, save_foreground_evidence)


def mark_source_document_settlement(manifest: dict, attempt: dict) -> None:
    """Record only after the owned collection command/group has actually settled."""
    if not manifest["config"].get("source_document_acquisition"):
        return
    if type(attempt.get("rc")) is not int or not attempt.get("finished_at"):
        raise GlobalStageError("document collection settlement is unavailable")
    attempt["document_collection_settlement"] = {
        "schema_version": "cre-document-collection-settlement/v1",
        "attempt_number": attempt["number"], "collector_git_sha": manifest["collector_git_sha"],
        "rc": attempt["rc"], "finished_at": attempt["finished_at"],
    }


def pump_source_documents(run_dir: Path, manifest: dict, *, owner_check) -> None:
    """Drain only on the outer foreground lane after collection/DB workers return."""
    if not manifest["config"].get("source_document_acquisition"):
        return
    owner_check()
    if git_identity() != (manifest["collector_git_sha"], False):
        manifest["source_document_acquisition_paused"] = True
        manifest["source_document_acquisition_status"] = "incomplete"
        save_manifest(run_dir, manifest)
        raise GlobalStageError("document collector identity changed")
    from source_evidence import document_automatic
    try:
        document_automatic.pump(run_dir, manifest, save_foreground_evidence)
        evidence = manifest["config"].get("automatic_source_evidence") or {}
        formats = evidence.get("document_text_formats", {})
        if formats:
            from source_evidence import document_jobs
            for source, checkpoint in manifest["sources"].items():
                if formats.get(source) != document_jobs.FORMAT:
                    continue
                for attempt in checkpoint.get("attempts", []):
                    for document in (attempt.get("document_source_evidence") or {}).get("documents", []):
                        if document.get("state") == "extraction_sealed":
                            owner_check()
                            document_jobs.mark(run_dir, manifest, source, attempt, document, save_foreground_evidence)
            owner_check()
            # Reuse the existing role/transport-guarded foreground writer. Its
            # exact replays precede all ordinary collector/native/document jobs.
            pump_source_evidence(run_dir, manifest)
    finally:
        owner_check()


def _archive_rejected(
    tmp_artifact: Path, run_dir: Path, source: str, attempt_number: int
) -> tuple[str | None, str | None]:
    if tmp_artifact.is_symlink():
        raise ArtifactValidationError("artifact private publication refused")
    if not tmp_artifact.exists():
        return None, None
    make_private_artifact(tmp_artifact)
    artifact_sha256 = sha256_file(tmp_artifact)
    rejected = run_dir / "rejected" / f"{source}-attempt-{attempt_number}.json"
    rejected.parent.mkdir(parents=True, exist_ok=True)
    os.replace(tmp_artifact, rejected)
    return _relative_to_run(rejected, run_dir), artifact_sha256


def _refuse_unsettled_provider_collection(
    run_dir: Path, manifest: dict[str, Any], source: str, attempt: dict[str, Any], tmp_artifact: Path
) -> NoReturn:
    """Keep rejected bytes private without recording provider settlement."""
    error = ProcessCleanupUnknown(f"{source} provider response cleanup unknown")
    attempt["error"] = str(error)
    manifest["sources"][source]["state"] = "collect_infrastructure_failed"
    try:
        try:
            attempt["rejected_artifact"], attempt["rejected_artifact_sha256"] = _archive_rejected(
                tmp_artifact, run_dir, source, attempt["number"]
            )
        finally:
            save_manifest(run_dir, manifest)
    except (OSError, RefreshError) as exc:
        raise error from exc
    raise error


def _checkpoint_artifact_valid(
    run_dir: Path,
    checkpoint: Mapping[str, Any],
    source: str,
    generation_started_at: str | datetime | None = None,
    *,
    transactions: Sequence[str] = TRANSACTIONS,
    daum_verified_subset: bool = False,
    pyramid_subset_allowed: bool = False,
) -> tuple[Path, dict[str, Any]] | None:
    artifact_info = checkpoint.get("artifact")
    if not isinstance(artifact_info, dict):
        return None
    rel = artifact_info.get("path")
    expected_hash = artifact_info.get("sha256")
    if not isinstance(rel, str) or not isinstance(expected_hash, str):
        return None
    path = run_dir / rel
    if not path.is_file() or sha256_file(path) != expected_hash:
        return None
    attempt_started = artifact_info.get("attempt_started_at") or artifact_info.get(
        "started_at"
    )
    generation_bound = (
        source in STRICT_FRESHNESS_SOURCE_KEYS
        or source in PROPERTY_DETAIL_FRESHNESS_SOURCE_KEYS
    )
    try:
        stats = validate_source_artifact(
            path,
            source,
            attempt_started,
            require_strict_freshness=source in STRICT_FRESHNESS_SOURCE_KEYS,
            expected_generation_id=(run_dir.name if generation_bound else None),
            expected_generation_started_at=(
                generation_started_at if generation_bound else None
            ),
            expected_transactions=transactions,
            daum_verified_subset=daum_verified_subset,
            pyramid_subset_allowed=pyramid_subset_allowed,
        )
    except ArtifactValidationError:
        return None
    if artifact_compute_enabled() and stats.get("sha256") != expected_hash:
        return None
    return path, stats


def _manifest_checkpoint_artifact_valid(
    run_dir: Path,
    manifest: Mapping[str, Any],
    source: str,
) -> tuple[Path, dict[str, Any]] | None:
    checkpoint = manifest["sources"][source]
    transactions = tuple(manifest["config"]["transactions"])
    if transactions == TRANSACTIONS:
        return _checkpoint_artifact_valid(
            run_dir,
            checkpoint,
            source,
            manifest["started_at"],
            daum_verified_subset=current_inventory.is_verified_subset(manifest["config"], source),
            pyramid_subset_allowed=pyramid_subset_authorized(manifest["config"], source),
        )
    return _checkpoint_artifact_valid(
        run_dir,
        checkpoint,
        source,
        manifest["started_at"],
        transactions=transactions,
    )


def _cache_line_count(path: Path) -> int:
    """Count durable cache records without treating an interrupted final line as progress."""
    if not path.exists():
        return 0
    rows = 0
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict):
                rows += 1
    return rows


def _artifact_reports_complete_collection(
    path: Path, transactions: Sequence[str]
) -> bool:
    """Return whether a collector artifact explicitly reports every selected pass complete.

    This is intentionally narrower than ``validate_source_artifact``: it is the
    loop-control check between bounded Colliers processes. Full artifact and
    freshness validation remains the admission boundary below.
    """
    try:
        payload = _load_json(path)
    except (OSError, json.JSONDecodeError, RefreshError):
        return False
    entries = payload.get("sources")
    selected = tuple(transactions)
    if not isinstance(entries, list) or len(entries) != len(selected):
        return False
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            return False
        transaction = entry.get("transaction")
        if transaction not in selected or transaction in seen:
            return False
        seen.add(transaction)
        if entry.get("truncated") is not False:
            return False
    return seen == set(selected)


def collect_colliers_main_chunks(
    run_dir: Path,
    *,
    output: Path,
    attempt_number: int,
    page_cap: int,
    concurrency: int,
    transactions: Sequence[str],
    env: Mapping[str, str],
    on_chunk: Any = None,
) -> tuple[int, str | None]:
    """Collect Colliers Main through bounded fresh processes until complete.

    The detail cache is run-local and shared by every chunk. A partial artifact
    is never returned as successful: only an artifact which explicitly reports
    all selected transactions ``truncated=false`` leaves this loop. The caller
    still validates its strict generation/freshness contract before admitting it.
    """
    output.parent.mkdir(parents=True, exist_ok=True)
    cache_path = Path(env["COLLIERS_MAIN_DETAIL_CACHE_PATH"])
    for chunk_number in range(1, COLLIERS_MAIN_MAX_CHUNKS_PER_ATTEMPT + 1):
        before = _cache_line_count(cache_path)
        chunk_log = (
            run_dir
            / "logs"
            / f"colliers-main-collect-attempt-{attempt_number}-chunk-{chunk_number}.log"
        )
        rc = run_command(
            build_collect_argv(
                "colliers-main",
                output,
                page_cap=page_cap,
                concurrency=concurrency,
                transactions=transactions,
            ),
            chunk_log,
            env=dict(env),
        )
        after = _cache_line_count(cache_path)
        complete = rc == 0 and _artifact_reports_complete_collection(
            output, transactions
        )
        chunk = {
            "number": chunk_number,
            "rc": rc,
            "log": _relative_to_run(chunk_log, run_dir),
            "cache_rows_before": before,
            "cache_rows_after": after,
            "artifact_complete": complete,
        }
        if on_chunk is not None:
            on_chunk(chunk)
        if rc != 0:
            return rc, None
        if complete:
            return 0, None
        if after <= before:
            return (
                75,
                "colliers-main incomplete artifact made no durable detail-cache progress",
            )
    return (
        75,
        (
            "colliers-main remained incomplete after "
            f"{COLLIERS_MAIN_MAX_CHUNKS_PER_ATTEMPT} bounded collection chunks"
        ),
    )


def has_terminal_collection_failure(source: str, checkpoint: Mapping[str, Any]) -> bool:
    terminal = checkpoint.get("terminal_collection_failure")
    if isinstance(terminal, Mapping) and terminal.get("code") == SETTLED_PROVIDER_STOP_CODE:
        attempts = checkpoint.get("attempts")
        latest = attempts[-1] if isinstance(attempts, list) and attempts else None
        return (
            terminal.get("source_key") == source
            and _supports_provider_pacing_exit(source)
            and isinstance(latest, Mapping)
            and latest.get("rc") == SETTLED_PROVIDER_STOP_EXIT
            and bool(latest.get("finished_at"))
            and latest.get("terminal_failure") == terminal
            and type(terminal.get("attempt_number")) is int
            and terminal["attempt_number"] >= 1
            and terminal["attempt_number"] == latest.get("number")
        )
    return isinstance(terminal, Mapping) and (
        (source == "kidder-mathews" and terminal.get("code") == KIDDER_TERMINAL_CODE
         and type(terminal.get("http_status")) is int and terminal["http_status"] in (401, 403, 429))
        or (source == "avison-young" and terminal.get("code") in
            (AVISON_YOUNG_TERMINAL_FAILURE_CODE, *AVISON_YOUNG_BLOCKED_CODES.values()))
        or (source == "colliers-main" and terminal.get("code") == COLLIERS_MAIN_BOOTSTRAP_FAILURE_CODE)
        or (source == "colliers-main" and terminal.get("code") == COLLIERS_MAIN_RATE_LIMIT_FAILURE_CODE
            and type(terminal.get("http_status")) is int and terminal["http_status"] == 429)
        or (source == "jll" and terminal.get("code") == JLL_MAIN_SEARCH_OPERATION_REJECTED_CODE
            and type(terminal.get("http_status")) is int and terminal["http_status"] == 400)
        or (source == "pyramid-brokerage" and terminal.get("code") == PYRAMID_DENIED_FAILURE_CODE
            and terminal.get("http_status") in (401, 403))
    )


def collect_source(
    run_dir: Path,
    manifest: dict[str, Any],
    source: str,
    *,
    transactions: Sequence[str],
    page_cap: int,
    concurrency: int,
    attempts_this_run: int,
) -> tuple[Path, dict[str, Any]] | None:
    checkpoint = manifest["sources"][source]
    if has_terminal_collection_failure(source, checkpoint):
        return None
    existing = _manifest_checkpoint_artifact_valid(run_dir, manifest, source)
    if existing:
        return existing

    if not source_dependency_ready(run_dir, manifest, source):
        return None

    canonical = run_dir / "sources" / f"{source}.json"
    canonical.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(attempts_this_run):
        attempt_number = len(checkpoint["attempts"]) + 1
        evidence_config = manifest["config"].get("automatic_source_evidence")
        evidence_enabled = bool(evidence_config and source in evidence_config["source_keys"])
        tmp_artifact = (run_dir / "sources" / f"{source}.attempt-{attempt_number}.json.tmp"
                        if evidence_enabled else canonical.with_suffix(".json.tmp"))
        attempt_started = utc_now()
        attempt_log = (
            run_dir / "logs" / f"{source}-collect-attempt-{attempt_number}.log"
        )
        if evidence_enabled:
            if os.path.lexists(tmp_artifact):
                raise RefreshError("automatic evidence attempt path already exists")
        else:
            tmp_artifact.unlink(missing_ok=True)
        partial_state = None
        if source in PARTIAL_PAGE_SOURCES and source != "lyon-stahl":
            from cre_partial_page_custody import prepare
            partial_state = prepare(run_dir, attempt_number, source)
        env, overrides = fresh_source_env(
            source,
            run_dir,
            generation_started_at=manifest["started_at"],
            attempt_number=attempt_number,
            collector_concurrency=concurrency,
            daum_verified_subset=current_inventory.is_verified_subset(
                manifest["config"], source
            ),
            daum_subset_policy=current_inventory.subset_policy(manifest["config"], source),
        )
        attempt = {
            "number": attempt_number,
            "started_at": attempt_started,
            "finished_at": None,
            "rc": None,
            "log": _relative_to_run(attempt_log, run_dir),
            "temporary_artifact": _relative_to_run(tmp_artifact, run_dir),
            "freshness_overrides": {
                key: ("<run-local-path>" if str(run_dir) in value else value)
                for key, value in overrides.items()
            },
            "rejected_artifact": None,
            "rejected_artifact_sha256": None,
            "error": None,
            **({f"{source}_partial": partial_state} if partial_state is not None else {}),
        }
        if source == "colliers-main":
            # Preserve the durable progression of each short-lived Node
            # process. The run-local detail cache makes an interrupted attempt
            # resumable even before a complete artifact exists.
            attempt["chunks"] = []
        if evidence_enabled:
            from source_evidence import automatic
            attempt["temporary_artifact"] = _relative_to_run(tmp_artifact, run_dir)
            automatic.mark_attempt(manifest, source, attempt, attempt["temporary_artifact"])
            from source_evidence import native_pages
            native_pages.mark(run_dir, manifest, source, attempt)
        from source_evidence import native_pages
        native_pages.configure_worker_env(env, run_dir, source, attempt, evidence_config or {})
        checkpoint["attempts"].append(attempt)
        checkpoint["state"] = "collecting"
        save_manifest(run_dir, manifest)
        collection_error = None
        if source == "colliers-main":

            def record_chunk(
                chunk: dict[str, Any], *, attempt_record: dict[str, Any] = attempt
            ) -> None:
                attempt_record["chunks"].append(chunk)
                save_manifest(run_dir, manifest)

            rc, collection_error = collect_colliers_main_chunks(
                run_dir,
                output=tmp_artifact,
                attempt_number=attempt_number,
                page_cap=page_cap,
                concurrency=concurrency,
                transactions=transactions,
                env=env,
                on_chunk=record_chunk,
            )
            attempt_log.parent.mkdir(parents=True, exist_ok=True)
            attempt_log.write_text(
                "Colliers Main checkpoint collection uses bounded fresh-process "
                "chunks; see attempt.chunks for per-process logs and cache progress.\n",
                encoding="utf-8",
            )
        else:
            rc = run_command(
                build_collect_argv(
                    source,
                    tmp_artifact,
                    page_cap=page_cap,
                    concurrency=concurrency,
                    transactions=transactions,
                ),
                attempt_log,
                env=env,
            )
        attempt["rc"] = rc
        attempt["finished_at"] = utc_now()
        if (
            _provider_cleanup_unknown(source, rc)
            or (source == "kidder-mathews" and rc == KIDDER_CLEANUP_UNKNOWN_EXIT)
        ):
            _refuse_unsettled_provider_collection(run_dir, manifest, source, attempt, tmp_artifact)
        if source == "matthews" and rc == MATTHEWS_REDIRECT_CLEANUP_UNKNOWN_EXIT:
            attempt["error"] = "Matthews redirect cleanup unknown"
            checkpoint["state"] = "collect_infrastructure_failed"
            save_manifest(run_dir, manifest)
            raise ProcessCleanupUnknown("Matthews redirect cleanup unknown")
        mark_source_document_settlement(manifest, attempt)
        if attempt.get("native_source_evidence"):
            from source_evidence import native_pages
            native_pages.settle(run_dir, manifest, source, attempt, save_manifest)
        if rc != 0:
            attempt["error"] = collection_error or f"collector exited {rc}"
            (
                attempt["rejected_artifact"],
                attempt["rejected_artifact_sha256"],
            ) = archive_rejected_with_evidence(
                tmp_artifact, run_dir, manifest, source, attempt
            )
            seal_source_evidence(run_dir, manifest, source, attempt,
                                 run_dir / attempt["rejected_artifact"] if attempt["rejected_artifact"] else tmp_artifact)
            pump_source_evidence(run_dir, manifest)
            if source == "avison-young":
                partial = prepare_avison_positive_candidate(run_dir, manifest, attempt, candidate_only=False)
                if partial:
                    return partial
            elif source == "matthews":
                retain_matthews_partial_candidate(run_dir, manifest, attempt)
                partial = promote_matthews_partial_candidate(run_dir, manifest, attempt, candidate_only=False)
                if partial:
                    return partial
            if source == "franklin-street" and rc == 1:
                partial = prepare_franklin_partial_candidate(run_dir, manifest, attempt, candidate_only=False)
                if partial:
                    return partial
            checkpoint["state"] = "collect_failed"
            terminal = None
            if rc == SETTLED_PROVIDER_STOP_EXIT and _supports_provider_pacing_exit(source):
                terminal = {"code": SETTLED_PROVIDER_STOP_CODE, "source_key": source}
            elif source == "kidder-mathews":
                for status, exit_code in KIDDER_TERMINAL_EXITS.items():
                    if rc == exit_code:
                        terminal = {"code": KIDDER_TERMINAL_CODE, "http_status": status}
                        break
            elif source == "avison-young":
                if rc == AVISON_YOUNG_TERMINAL_404_EXIT_CODE:
                    terminal = {"code": AVISON_YOUNG_TERMINAL_FAILURE_CODE, "http_status": 404}
                elif rc in AVISON_YOUNG_RAW_BLOCKED_EXITS:
                    terminal = {"code": AVISON_YOUNG_BLOCKED_CODES[AVISON_YOUNG_RAW_BLOCKED_EXITS[rc]]}
            elif source == "colliers-main" and rc == COLLIERS_MAIN_BOOTSTRAP_DENIED_EXIT_CODE:
                terminal = {"code": COLLIERS_MAIN_BOOTSTRAP_FAILURE_CODE, "http_status": 403}
            elif source == "colliers-main" and rc == COLLIERS_MAIN_RATE_LIMIT_EXIT_CODE:
                terminal = {"code": COLLIERS_MAIN_RATE_LIMIT_FAILURE_CODE, "http_status": 429}
            elif source == "jll" and rc == JLL_MAIN_SEARCH_OPERATION_REJECTED_EXIT:
                terminal = {"code": JLL_MAIN_SEARCH_OPERATION_REJECTED_CODE, "http_status": 400}
            elif source == "pyramid-brokerage":
                for status, exit_code in PYRAMID_DENIED_EXITS.items():
                    if rc == exit_code:
                        terminal = {"code": PYRAMID_DENIED_FAILURE_CODE, "http_status": status}
                        break
            if terminal is not None:
                terminal["attempt_number"] = attempt_number
                attempt["terminal_failure"] = terminal
                checkpoint["terminal_collection_failure"] = terminal
                attempt["error"] = (
                    f"typed terminal {SETTLED_PROVIDER_STOP_CODE}; see private attempt log"
                    if rc == SETTLED_PROVIDER_STOP_EXIT
                    else "typed terminal Kidder inventory response; see private attempt log"
                    if source == "kidder-mathews"
                    else f"typed terminal {terminal['code']}; see private attempt log"
                    if source == "avison-young"
                    else "typed terminal Pyramid access denial; see private attempt log"
                    if source == "pyramid-brokerage"
                    else "typed terminal JLL Main SearchResults HTTP 400; see private attempt log"
                    if source == "jll"
                    else "typed terminal Colliers Main HTTP 429; see private attempt log"
                    if terminal["http_status"] == 429
                    else "typed terminal browser bootstrap HTTP 403; see private attempt log"
                )
                save_manifest(run_dir, manifest)
                return None
            save_manifest(run_dir, manifest)
            continue
        try:
            if not tmp_artifact.exists() and not tmp_artifact.is_symlink():
                seal_source_evidence(run_dir, manifest, source, attempt, tmp_artifact)
            make_private_artifact(tmp_artifact)
            seal_source_evidence(run_dir, manifest, source, attempt, tmp_artifact)
            pump_source_evidence(run_dir, manifest)
            generation_bound = (
                source in STRICT_FRESHNESS_SOURCE_KEYS
                or source in PROPERTY_DETAIL_FRESHNESS_SOURCE_KEYS
            )
            stats = validate_source_artifact(
                tmp_artifact,
                source,
                attempt_started,
                require_strict_freshness=source in STRICT_FRESHNESS_SOURCE_KEYS,
                expected_generation_id=(run_dir.name if generation_bound else None),
                expected_generation_started_at=(
                    manifest["started_at"] if generation_bound else None
                ),
                expected_transactions=transactions,
                daum_verified_subset=current_inventory.is_verified_subset(
                    manifest["config"], source
                ),
                pyramid_subset_allowed=pyramid_subset_authorized(manifest["config"], source),
            )
        except ArtifactValidationError as exc:
            refuse_unsafe_source_evidence(run_dir, manifest, source, attempt)
            attempt["error"] = str(exc)
            (
                attempt["rejected_artifact"],
                attempt["rejected_artifact_sha256"],
            ) = archive_rejected_with_evidence(
                tmp_artifact, run_dir, manifest, source, attempt
            )
            if source == "foundry-commercial":
                partial = prepare_foundry_active_peers_candidate(run_dir, manifest, attempt, candidate_only=False)
                if partial:
                    return partial
            if source == "matthews":
                retain_matthews_partial_candidate(run_dir, manifest, attempt)
                partial = promote_matthews_partial_candidate(run_dir, manifest, attempt, candidate_only=False)
                if partial:
                    return partial
            if source == "franklin-street":
                partial = prepare_franklin_partial_candidate(run_dir, manifest, attempt, candidate_only=False)
                if partial:
                    return partial
            checkpoint["state"] = "artifact_rejected"
            save_manifest(run_dir, manifest)
            # The completed artifact is rejected, not a retryable process exit.
            return None
        os.replace(tmp_artifact, canonical)
        make_private_artifact(canonical)
        if source in PARTIAL_PAGE_SOURCES:
            settle_partial_pages(run_dir, attempt, canonical, source)
        stats["sha256"] = sha256_file(canonical)
        stats["bytes"] = canonical.stat().st_size
        checkpoint["artifact"] = {
            **stats,
            "path": _relative_to_run(canonical, run_dir),
            "attempt_started_at": attempt_started,
        }
        checkpoint["state"] = "validated"
        save_manifest(run_dir, manifest)
        return canonical, stats
    return None


def subset_gate_can_admit(info: Mapping[str, Any]) -> bool:
    """Allow only clean or baseline-only holds into additive subset mode."""
    verdict = info.get("verdict")
    reason = str(info.get("reason") or "")
    if verdict == "ok":
        return True
    if verdict != "hold" or not reason.startswith("current_active "):
        return False
    return " below floor " in reason or (
        " below " in reason
        and " of baseline median " in reason
        and " (threshold " in reason
    )


def gate_verdict_is_admitted(
    manifest: Mapping[str, Any], verdict: Any, *, source: str | None = None
) -> bool:
    if source is not None and verified_subset_candidate(manifest, source):
        return verdict == current_inventory.DAUM_SUBSET_VERDICT
    transactions = tuple(manifest["config"]["transactions"])
    if transactions != TRANSACTIONS:
        return verdict == "ok_additive_subset"
    if manifest["config"].get("admit_baseline_hold_additively") is True:
        return verdict in {"ok", "ok_additive_coverage_hold"}
    if manifest["config"].get("current_inventory_admissions"):
        return verdict in {"ok", current_inventory.VERDICT}
    if manifest["config"].get("current_inventory_admission"):
        return verdict == current_inventory.VERDICT
    return verdict == "ok"


def _admit_current_inventory(
    run_dir, manifest, report, artifact, phase, *, source=None, local=False
):
    source = source or manifest["config"]["current_inventory_admission"]["source_key"]
    subset = verified_subset_candidate(manifest, source)
    if subset and phase == "aggregate":
        manifest["sources"][source].setdefault("subset_ingest_attempt_id", secrets.token_hex(16))
    if not local and (artifact_compute_enabled() or subset):
        response = run_artifact_compute(run_dir, "admit", {
            "path": str(artifact), "source": source, "run_dir": str(run_dir),
            "manifest": manifest, "report": report, "phase": phase,
        })
        evidence = Path(response["report_path"])
        if sha256_file(evidence) != response["sha256"]:
            raise GlobalStageError("pipeline admission evidence changed")
        scope = response.get("scope")
        if (
            not isinstance(scope, dict)
            or scope.get("kind") != ("collector_registry_verified_subset" if subset else "collector_registry_additive_current_inventory")
            or scope.get("whole_source_coverage") is not False
            or scope.get("source_keys") != manifest["scope"]["source_keys"]
        ):
            raise GlobalStageError("pipeline admission scope changed")
        if subset and phase == "aggregate":
            claims = response.get("subset_claims")
            if not isinstance(claims, dict) or sha256_file(Path(claims["path"])) != claims["sha256"]:
                raise GlobalStageError("verified subset claims evidence changed")
            key = subset_claims_key(manifest, source)
            manifest["sources"][source][key] = claims
        manifest["scope"].update(scope)
        report.clear()
        report.update(_load_json(evidence))
        return
    info = manifest["sources"][source]["artifact"]
    try:
        validate_source_artifact(
            artifact,
            source,
            info.get("attempt_started_at") or info["started_at"],
            require_strict_freshness=(franklin_partial_candidate(manifest, source) or matthews_partial_candidate(manifest, source)),
            expected_generation_id=manifest["run_id"],
            expected_generation_started_at=manifest["started_at"],
            expected_transactions=TRANSACTIONS,
            daum_verified_subset=current_inventory.is_verified_subset(
                manifest["config"], source
            ),
            pyramid_subset_allowed=pyramid_subset_authorized(manifest["config"], source),
        )
        git_sha, git_dirty = git_identity()
        if cushman_partial_candidate(manifest, source):
            from cushman.partial import admit as admit_cushman
            return admit_cushman(artifact, manifest, report, code_sha=git_sha, dirty=git_dirty, phase=phase)
        if dealflow_shortfall_candidate(manifest, source):
            from source_fields.cbre_dealflow_shortfall import admit
            return admit(artifact, manifest, report, producer_sha=git_sha, dirty=git_dirty, phase=phase)["binding"]
        if foundry_active_peers_candidate(manifest, source):
            from foundry.admission import admit as admit_foundry

            return admit_foundry(artifact, manifest, report, code_sha=git_sha, dirty=git_dirty, phase=phase)
        if avison_positive_candidate(manifest, source):
            from avison.admission import admit as admit_avison

            return admit_avison(artifact, manifest, report, code_sha=git_sha, dirty=git_dirty, phase=phase)
        if essex_positive_candidate(manifest, source):
            from cre_essex_identity import admit_positive
            return admit_positive(run_dir, artifact, manifest, report, current_code_sha=git_sha,
                                  current_git_dirty=git_dirty, phase=phase)
        if nai_post_partial_candidate(manifest, source):
            from nai_partial.admission import admit as admit_nai_post
            return admit_nai_post(artifact, manifest, report, code_sha=git_sha, dirty=git_dirty, phase=phase)
        if lyon_partial_candidate(manifest, source):
            from cre_lyon_partial_checkpoint import admit_search
            return admit_search(artifact, manifest, report, current_code_sha=git_sha,
                                current_git_dirty=git_dirty, phase=phase)
        if colliers_partial_candidate(manifest, source):
            from cre_colliers_partial_checkpoint import admit_window
            return admit_window(artifact, manifest, report, current_code_sha=git_sha,
                                current_git_dirty=git_dirty, phase=phase)
        if jll_partial_candidate(manifest, source):
            from cre_jll_partial import admit as admit_jll_partial
            return admit_jll_partial(artifact, manifest, report, current_code_sha=git_sha,
                                     current_git_dirty=git_dirty, phase=phase)
        if matthews_partial_candidate(manifest, source):
            from matthews_partial.checkpoint import admit_gate
            return admit_gate(artifact, run_dir, manifest, report, git_identity=lambda: (git_sha, git_dirty),
                              target_sha256=manifest_database_target_sha256(manifest), phase=phase,
                              settled_rcs=(0, 1, COHORT_SETTLED_FAILURE_EXIT))
        if franklin_partial_candidate(manifest, source):
            from cre_franklin_site_admission import admit as admit_franklin
            return admit_franklin(artifact, manifest, report, code_sha=git_sha, dirty=git_dirty,
                                  env=safe_process_env(), phase=phase)
        return current_inventory.admit(
            artifact,
            manifest,
            report,
            current_code_sha=git_sha,
            current_git_dirty=git_dirty,
            phase=phase,
            source=source,
        )
    except (ArtifactValidationError, KeyError, TypeError, ValueError) as exc:
        from cre_daum_current_inventory import DaumAllIdentitiesHeld
        if (isinstance(exc, DaumAllIdentitiesHeld) and source == "daum-commercial"
                and phase == "source"):
            raise DaumAllTargetHeld("all emitted DAUM observations are held") from exc
        raise GlobalStageError("current-inventory admission refused") from exc


def _partial_window_suffix(checkpoint, source):
    """Keep per-window evidence distinct without changing ordinary source paths."""
    if source != "colliers":
        return ""
    worker = checkpoint.get("colliers_partial_worker") or {}
    index = worker.get("window_index", 1)
    if type(index) is not int or index < 1:
        raise GlobalStageError("partial window index invalid")
    return "" if index == 1 else f"-window-{index}"

def gate_source(
    run_dir: Path,
    manifest: dict[str, Any],
    source: str,
    artifact: Path,
    env_file: str | None,
) -> None:
    checkpoint = manifest["sources"][source]
    if cushman_partial_candidate(manifest, source) and manifest["config"].get("pipeline") is not True:
        checkpoint["state"] = "gate_blocked"
        checkpoint["gate"] = {"verdict": "hold", "mark_missing_safe": False,
                              "reason": "Cushman partial writes require the guarded pipeline owner"}
        save_manifest(run_dir, manifest)
        return
    full_transaction_scope = tuple(manifest["config"]["transactions"]) == TRANSACTIONS
    additive_hold_enabled = (
        manifest["config"].get("admit_baseline_hold_additively") is True
    )
    suffix = _partial_window_suffix(checkpoint, source)
    gate_path = run_dir / "gates" / f"{source}{suffix}.json"
    log_path = run_dir / "logs" / f"{source}{suffix}-gate.log"
    gate_path.parent.mkdir(parents=True, exist_ok=True)
    rc = run_command(
        build_gate_argv(
            artifact,
            gate_path,
            env_file,
            expected_db_target_sha256=manifest_database_target_sha256(manifest),
        ),
        log_path,
        env=safe_process_env(),
    )
    if rc not in (0, 2):
        checkpoint["state"] = "gate_failed"
        save_manifest(run_dir, manifest)
        raise GlobalStageError(
            f"coverage gate infrastructure failed for {source} (rc={rc})"
        )
    try:
        result = _load_json(gate_path)
        per_source = result["per_source"][source]
        config = manifest["config"]
        if (
            source == "jll-investor" and full_transaction_scope
            and not jll_partial_candidate(manifest, source)
            and config.get("pipeline") is True and config.get("additive") is True
            and config.get("mark_missing") is False and config.get("status_activation") is False
            and config.get("max_items") == 0 and config.get("page_cap") in (None, 0)
            and per_source.get("verdict") == "ok" and per_source.get("mark_missing_safe") is True
        ):
            from cre_jll_partial import run_identity_probe

            try:
                probe = run_identity_probe(
                    artifact, checkpoint["artifact"]["sha256"], manifest["run_id"],
                    manifest["collector_git_sha"], manifest_database_target_sha256(manifest), env_file,
                    complete_capture=True,
                )
            except (OSError, RuntimeError, subprocess.TimeoutExpired, ValueError, TypeError, KeyError, SystemExit):
                # Leave complete writing subject to the original transaction guard
                # when a preflight cannot prove a held partition.
                probe = None
            staged_count = checkpoint["artifact"].get("staged_unique")
            if probe is not None and type(staged_count) is int and 0 < len(probe["held"]) < staged_count:
                checkpoint["jll_identity_probe"] = probe
                checkpoint["artifact"].update(jll_partial=True, jll_db_identity_holds=True)
        if (source == "nai-global" and full_transaction_scope
                and manifest["config"].get("pipeline") is True
                and manifest["config"].get("additive") is True
                and manifest["config"].get("mark_missing") is False
                and manifest["config"].get("status_activation") is False
                and manifest["config"].get("max_items") == 0
                and per_source.get("verdict") == "hold"
                and subset_gate_can_admit(per_source)):
            checkpoint["artifact"]["nai_post_partial"] = True
            if not (checkpoint["artifact"].get("nai_inventory_recovery")
                    or checkpoint["artifact"].get("nai_coverage_partial")):
                from cre_refresh_pipeline import _OWNER_CHECK
                from nai_partial.coverage_candidate import prepare_owned
                artifact = prepare_owned(run_dir, manifest, getattr(_OWNER_CHECK.get(), "__self__", None))
        if source == "cbre-dealflow":
            from source_fields.cbre_dealflow_shortfall import count_only_gate, eligible_configuration, project_artifact
            if (eligible_configuration(manifest["config"]) and rc == 2
                    and count_only_gate(result, checkpoint["artifact"].get("staged_unique"))):
                code_sha, dirty = git_identity()
                if dirty is not False:
                    raise GlobalStageError("Deal Flow shortfall collector identity changed")
                try:
                    project_artifact(artifact, manifest, producer_sha=code_sha)
                except (KeyError, TypeError, ValueError, OverflowError):
                    # Leave the ordinary count hold when the source-specific
                    # identity or scope evidence is insufficient.
                    pass
                else:
                    checkpoint["artifact"]["dealflow_shortfall"] = True
        if (current_inventory.admission_configuration(manifest["config"], source)
                or jll_partial_candidate(manifest, source) or franklin_partial_candidate(manifest, source)
                or colliers_partial_candidate(manifest, source) or lyon_partial_candidate(manifest, source)
                or nai_post_partial_candidate(manifest, source) or cushman_partial_candidate(manifest, source)
                or dealflow_shortfall_candidate(manifest, source) or avison_positive_candidate(manifest, source)
                or foundry_active_peers_candidate(manifest, source) or matthews_partial_candidate(manifest, source)):
            if nai_post_partial_candidate(manifest, source):
                from nai_partial.admission import NaiSourceProbeRefusal, run_identity_probe
                try:
                    probe = run_identity_probe(artifact, manifest, env_file)
                except NaiSourceProbeRefusal as exc:
                    raise NaiPartialProbeHold("NAI source identity could not be qualified") from exc
                except (OSError, RuntimeError, ValueError, TypeError, KeyError, SystemExit) as exc:
                    raise GlobalStageError("NAI partial identity classification failed") from exc
                from limits_and_budgets import CRE_NAI_PROBE_MAX_BYTES

                # Keep oversized evidence out of every peer's admission request.
                if len(json.dumps(probe, indent=2)) > CRE_NAI_PROBE_MAX_BYTES:
                    evidence = run_dir / f"nai-probe-{secrets.token_hex(16)}.json"
                    atomic_write_json(evidence, probe)
                    checkpoint["oversized_probe"] = {"path": evidence.name, "sha256": sha256_file(evidence)}
                    raise NaiProbeTooLarge("NAI identity evidence exceeds admission budget")
                checkpoint["nai_post_identity_probe"] = probe
            if lyon_partial_candidate(manifest, source):
                from cre_lyon_partial_checkpoint import LyonSourceProbeRefusal, run_identity_probe
                try:
                    checkpoint["lyon_identity_probe"] = run_identity_probe(artifact, manifest, env_file)
                except LyonSourceProbeRefusal as exc:
                    raise LyonPartialProbeHold("Lyon source identity could not be qualified") from exc
                except (OSError, RuntimeError, ValueError, TypeError, KeyError, SystemExit) as exc:
                    raise GlobalStageError("Lyon partial identity classification failed") from exc
            if colliers_partial_candidate(manifest, source):
                from cre_colliers_partial_checkpoint import run_identity_probe
                try:
                    checkpoint["colliers_identity_probe"] = run_identity_probe(artifact, manifest, env_file)
                except (OSError, RuntimeError, ValueError, TypeError, KeyError, SystemExit) as exc:
                    raise GlobalStageError("Colliers partial identity classification failed") from exc
            if jll_partial_candidate(manifest, source) and checkpoint["artifact"].get("jll_db_identity_holds") is not True:
                from cre_jll_partial import run_identity_probe
                try:
                    checkpoint["jll_identity_probe"] = run_identity_probe(
                        artifact, checkpoint["artifact"]["sha256"], manifest["run_id"],
                        manifest["collector_git_sha"], manifest_database_target_sha256(manifest), env_file)
                except (OSError, RuntimeError, ValueError, TypeError, KeyError, SystemExit) as exc:
                    raise GlobalStageError("JLL partial identity classification failed") from exc
            if franklin_partial_candidate(manifest, source):
                from cre_franklin_site_admission import run_identity_probe
                try:
                    checkpoint["franklin_identity_probe"] = run_identity_probe(
                        artifact, manifest, env_file=env_file, process_env=safe_process_env())
                except (OSError, RuntimeError, ValueError, TypeError, KeyError, SystemExit) as exc:
                    raise GlobalStageError("Franklin partial identity classification failed") from exc
            if source == "daum-commercial" and current_inventory.is_verified_subset(manifest["config"], source):
                from cre_daum_fallback_partition import DaumSourceProbeRefusal, run_identity_probe
                from daum.identity_sql import run_cohort_probe
                try:
                    daum_data = _load_json(artifact)
                    checkpoint["daum_identity_probe"] = run_cohort_probe(
                        artifact, checkpoint["artifact"]["sha256"], manifest["run_id"],
                        manifest["collector_git_sha"], manifest_database_target_sha256(manifest), env_file)
                    if any((entry.get("currentInventoryProof") or {}).get("titleFallbackObservations")
                           for entry in (daum_data.get("sources") or [])):
                        checkpoint["daum_fallback_probe"] = run_identity_probe(
                            artifact, checkpoint["artifact"]["sha256"], manifest["run_id"],
                            manifest["collector_git_sha"], manifest_database_target_sha256(manifest), env_file)
                except DaumSourceProbeRefusal as exc:
                    raise DaumPartialProbeHold("DAUM source identity could not be qualified") from exc
                except (OSError, RuntimeError, ValueError, TypeError, KeyError, SystemExit) as exc:
                    raise GlobalStageError("DAUM fallback identity classification failed") from exc
            if source == "pyramid-brokerage":
                from cre_pyramid_identity_probe import run_probe
                try:
                    probe = run_probe(artifact, checkpoint["artifact"]["sha256"], manifest["run_id"],
                                      manifest["collector_git_sha"], manifest_database_target_sha256(manifest), env_file)
                except (OSError, RuntimeError, ValueError, TypeError, KeyError, SystemExit) as exc:
                    raise GlobalStageError("Pyramid identity classification failed") from exc
                checkpoint["pyramid_identity_probe"] = probe
                if probe["held"] or probe["transitions"]:
                    checkpoint["artifact"]["pyramid_subset"] = True
            _admit_current_inventory(run_dir, manifest, result, artifact, "source", source=source)
            per_source = result["per_source"][source]
            atomic_write_json(gate_path, result)
        subset_mode = not full_transaction_scope
        additive_coverage_hold = (
            full_transaction_scope
            and additive_hold_enabled
            and per_source.get("verdict") == "hold"
            and subset_gate_can_admit(per_source)
        )
        limited_admission = subset_mode or additive_coverage_hold
        if limited_admission:
            summary = result.get("summary")
            if (
                not isinstance(summary, dict)
                or _int_value(summary.get("torow_errors")) != 0
            ):
                raise GlobalStageError(
                    f"additive coverage gate reported conversion errors for {source}"
                )
            scope_kind = (
                "additive_transaction_subset"
                if subset_mode
                else "additive_coverage_hold"
            )
            result["scope"] = {
                "kind": scope_kind,
                "transactions": list(manifest["config"]["transactions"]),
                "whole_source_coverage": False,
            }
            if additive_coverage_hold:
                manifest["scope"]["kind"] = "collector_registry_additive_coverage_hold"
                manifest["scope"]["whole_source_coverage"] = False
            scoped_info = per_source
            scoped_info["raw_verdict"] = scoped_info.get("verdict")
            scoped_info["raw_reason"] = scoped_info.get("reason")
            additive_admitted = subset_gate_can_admit(scoped_info)
            if additive_admitted:
                scoped_info["verdict"] = (
                    "ok_additive_subset" if subset_mode else "ok_additive_coverage_hold"
                )
                scoped_info["reason"] = (
                    "strict artifact admitted additively; whole-source "
                    "coverage baseline is advisory only"
                )
            scoped_info["mark_missing_safe"] = False
            scoped_info["admission_scope"] = (
                scope_kind
                if additive_admitted
                else (
                    "subset_admission_blocked"
                    if subset_mode
                    else "coverage_hold_admission_blocked"
                )
            )
            summary["baseline_advisory_holds"] = (
                [source]
                if additive_admitted and scoped_info["raw_verdict"] == "hold"
                else []
            )
            summary["hold_sources"] = (
                [] if additive_admitted else list(summary.get("hold_sources") or [])
            )
            summary["mark_missing_safe_brokerages"] = []
            atomic_write_json(gate_path, result)
    except (ArtifactValidationError, KeyError, TypeError) as exc:
        checkpoint["state"] = "gate_failed"
        save_manifest(run_dir, manifest)
        raise GlobalStageError(f"coverage gate output is invalid for {source}") from exc
    checkpoint["gate"] = {
        "path": _relative_to_run(gate_path, run_dir),
        "log": _relative_to_run(log_path, run_dir),
        "rc": rc,
        "verdict": per_source.get("verdict"),
        "reason": per_source.get("reason"),
        "raw_verdict": per_source.get("raw_verdict"),
        "raw_reason": per_source.get("raw_reason"),
        "admission_scope": per_source.get("admission_scope"),
        **(
            {"current_inventory_proof": per_source["current_inventory_proof"]}
            if "current_inventory_proof" in per_source
            else {}
        ),
        **({"baseline_update_safe": False} if source == "colliers-main"
           and per_source.get("baseline_update_safe") is False else {}),
        # A transaction subset can prove additive freshness for the selected
        # rows, but can never authorize whole-source lifecycle deletion.
        "mark_missing_safe": (
            full_transaction_scope
            and not additive_coverage_hold
            and per_source.get("mark_missing_safe") is True
        ),
        "transaction_scope": list(manifest["config"]["transactions"]),
    }
    checkpoint["state"] = "gated"
    save_manifest(run_dir, manifest)


def subset_ingest_arguments(run_dir, manifest, source):
    if not verified_subset_candidate(manifest, source):
        return []
    checkpoint = manifest["sources"][source]
    pyramid = pyramid_subset_candidate(manifest, source)
    claims = checkpoint.get(subset_claims_key(manifest, source))
    if not isinstance(claims, dict):
        raise GlobalStageError("verified subset requires both sealed gate claims")
    path = Path(claims["path"])
    if not path.is_relative_to(run_dir) or path.is_symlink() or sha256_file(path) != claims["sha256"]:
        raise GlobalStageError("verified subset claims changed")
    attempt = checkpoint.get("subset_ingest_attempt_id")
    if claims.get("attempt_id") != attempt:
        raise GlobalStageError("verified subset attempt changed")
    flag = ("--essex-positive-claims" if essex_positive_candidate(manifest, source)
            else "--cushman-partial-claims" if cushman_partial_candidate(manifest, source)
            else "--dealflow-shortfall-claims" if dealflow_shortfall_candidate(manifest, source)
            else "--foundry-active-peers-claims" if foundry_active_peers_candidate(manifest, source)
            else "--avison-positive-claims" if avison_positive_candidate(manifest, source)
            else "--nai-post-claims" if nai_post_partial_candidate(manifest, source)
            else "--lyon-partial-claims" if lyon_partial_candidate(manifest, source)
            else "--colliers-partial-claims" if colliers_partial_candidate(manifest, source)
            else "--jll-partial-claims" if jll_partial_candidate(manifest, source)
            else "--franklin-site-claims" if franklin_partial_candidate(manifest, source)
            else "--matthews-partial-claims" if matthews_partial_candidate(manifest, source)
            else "--pyramid-verified-subset-claims" if pyramid else "--daum-verified-subset-claims")
    result = [flag, str(path),
              "--checkpoint-ingest-attempt", attempt,
              "--expected-db-target-sha256", manifest_database_target_sha256(manifest)]
    if matthews_partial_candidate(manifest, source):
        result.extend(["--matthews-partial-claims-sha256", claims["sha256"]])
    return result


def _run_checkpoint_owned_command(argv, log_path, manifest):
    """Inherit the actual foreground authority, never authority from claims."""
    from cre_refresh_pipeline import _OWNER_CHECK, _OWNER_LEASE, require_pipeline_owner

    owner = getattr(_OWNER_CHECK.get(), "__self__", None)
    if not isinstance(owner, SharedLock):
        raise GlobalStageError("checkpoint command lacks its coordinator owner")
    require_pipeline_owner(manifest, _OWNER_LEASE.get())
    owner._require_authority()
    directory = owner._owned_directory_fd()
    os.close(directory)
    if (owner.path.resolve() != canonical_shared_lock_dir().resolve() or owner.authority_fd < 0
            or owner.recovery_sync_fd < 0 or not owner.authority_token
            or owner.authority_generation != owner.lease_token):
        raise GlobalStageError("checkpoint command authority differs")
    env = safe_process_env()
    env.update({"CRE_TIER_LOCK_AUTHORITY_FD": str(owner.authority_fd),
                "CRE_TIER_LOCK_SYNC_FD": str(owner.recovery_sync_fd),
                "CRE_TIER_LOCK_TOKEN": owner.authority_token,
                "CRE_TIER_LOCK_GENERATION": owner.authority_generation,
                "CRE_TIER_LOCK_OWNER_PID": str(os.getpid())})
    rc = run_command(argv, log_path, env=env, pass_fds=(owner.authority_fd, owner.recovery_sync_fd))
    require_pipeline_owner(manifest, _OWNER_LEASE.get())
    return rc


def dry_run_source(
    run_dir: Path,
    manifest: dict[str, Any],
    source: str,
    artifact: Path,
) -> bool:
    checkpoint = manifest["sources"][source]
    claim_key = subset_claims_key(manifest, source)
    if verified_subset_candidate(manifest, source) and not checkpoint.get(claim_key):
        checkpoint["dry_run"] = {"deferred_until": "sealed_subset_aggregate"}
        save_manifest(run_dir, manifest)
        return True
    suffix = _partial_window_suffix(checkpoint, source)
    sql_dir = run_dir / "dry-run" / f"{source}{suffix}"
    log_path = run_dir / "logs" / f"{source}{suffix}-ingest-dry-run.log"
    shutil.rmtree(sql_dir, ignore_errors=True)
    argv = build_ingest_dry_run_argv(
            artifact,
            sql_dir,
            require_strict_freshness=source in STRICT_FRESHNESS_SOURCE_KEYS,
        ) + subset_ingest_arguments(run_dir, manifest, source)
    rc = (_run_checkpoint_owned_command(argv, log_path, manifest)
          if nai_post_partial_candidate(manifest, source) or cushman_partial_candidate(manifest, source)
          or dealflow_shortfall_candidate(manifest, source)
          or essex_positive_candidate(manifest, source)
          or matthews_partial_candidate(manifest, source)
          else run_command(argv, log_path, env=safe_process_env()))
    sql_path = sql_dir / "ingest.sql"
    sql_info = None
    if sql_path.is_file():
        sql_info = {"sha256": sha256_file(sql_path), "bytes": sql_path.stat().st_size}
        sql_path.unlink()
    checkpoint["dry_run"] = {
        "rc": rc,
        "log": _relative_to_run(log_path, run_dir),
        "sql": sql_info,
    }
    if rc != 0:
        checkpoint["state"] = "dry_run_failed"
        save_manifest(run_dir, manifest)
        return False
    checkpoint["state"] = "dry_run_passed"
    save_manifest(run_dir, manifest)
    return True


def prepare_buildout_observation(run_dir, manifest, source, artifact, env_file):
    """Select the currently supported complete source without blocking ingest."""
    from source_fields.buildout import (
        observation_sources,
        prepare_inventory_observation_scope,
    )
    if source not in observation_sources():
        return None
    from cre_refresh_pipeline import _OWNER_LEASE, require_pipeline_owner

    require_pipeline_owner(manifest, _OWNER_LEASE.get())
    sha, dirty = git_identity()
    target = manifest_database_target_sha256(manifest)
    if database_target_fingerprint(env_file).get("value") != target:
        raise GlobalStageError("Buildout observation target changed")
    try:
        scope = prepare_inventory_observation_scope(
            artifact.read_bytes(), manifest, source, current_code_sha=sha,
            current_git_dirty=dirty, current_target_sha256=target)
    except (ValueError, KeyError, TypeError, OSError):
        return None
    path = run_dir / "observations" / f"{source}-binding.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(path, {"source": source, "manifest": manifest})
    return {"path": _relative_to_run(path, run_dir), "sha256": sha256_file(path),
            "scope": scope}


def buildout_observation_readback(run_dir, manifest, source, env_file):
    from source_fields.buildout import prepare_inventory_observation_scope
    from source_fields.buildout_observation_sql import readback

    binding = manifest["sources"][source]["ingest"].get("buildout_observation")
    if not isinstance(binding, dict):
        raise ValueError("observation binding missing")  # noqa: TRY004 - recovery contract catches ValueError
    path = run_dir / binding["path"]
    if not path.is_relative_to(run_dir) or path.is_symlink() or sha256_file(path) != binding["sha256"]:
        raise ValueError("observation binding changed")
    claim = _load_json(path)
    if claim.get("source") != source:
        raise ValueError("observation source changed")
    sha, dirty = git_identity()
    artifact = run_dir / manifest["sources"][source]["artifact"]["path"]
    scope = prepare_inventory_observation_scope(
        artifact.read_bytes(), claim["manifest"], source, current_code_sha=sha,
        current_git_dirty=dirty, current_target_sha256=manifest_database_target_sha256(manifest))
    if scope != binding.get("scope") or scope["generation_id"] != manifest["run_id"]:
        raise ValueError("observation inputs changed")
    result = readback(scope, env_file)
    if (git_identity() != (sha, False) or sha256_file(path) != binding["sha256"]
            or sha256_file(artifact) != scope["artifact_sha256"]
            or manifest_database_target_sha256(manifest) != scope["database_target_sha256"]):
        raise ValueError("observation inputs changed during readback")
    return result


def record_buildout_observation(run_dir, manifest, source, env_file):
    """Independently verify the ordinary observation and any mixed commit."""
    from source_fields.buildout_partial_receipt import run_readback

    checkpoint = manifest["sources"][source]
    ingest = checkpoint["ingest"]
    receipt = buildout_observation_readback(run_dir, manifest, source, env_file)
    attempt = ingest.get("buildout_partial_attempt")
    if attempt and receipt["identity_held"]:
        artifact = run_dir / checkpoint["artifact"]["path"]
        proof = run_readback(artifact, manifest, source, attempt, env_file)
        if (receipt["disappeared"] != 0
                or proof["job_id"] != ingest["buildout_partial_job_id"]
                or set(proof["held_external_ids"]) != set(receipt["held_external_ids"])):
            raise ValueError("Buildout partial commit and observation differ")
        ingest["buildout_partial_readback"] = proof
    ingest["buildout_observation_readback"] = receipt


def ingest_source(
    run_dir: Path,
    manifest: dict[str, Any],
    source: str,
    artifact: Path,
    env_file: str | None,
) -> None:
    checkpoint = manifest["sources"][source]
    suffix = _partial_window_suffix(checkpoint, source)
    log_path = run_dir / "logs" / f"{source}{suffix}-ingest.log"
    started = utc_now()
    argv = build_ingest_argv(
        artifact,
        env_file,
        require_strict_freshness=source in STRICT_FRESHNESS_SOURCE_KEYS,
        expected_db_target_sha256=manifest_database_target_sha256(manifest),
    )
    observation = prepare_buildout_observation(run_dir, manifest, source, artifact, env_file)
    if observation is not None:
        argv.extend(["--checkpoint-buildout-observation", str(run_dir / observation["path"]),
                     "--checkpoint-buildout-observation-sha256", observation["sha256"]])
    subset = verified_subset_candidate(manifest, source)
    if subset:
        if checkpoint.get("state") != "dry_run_passed" and not dry_run_source(run_dir, manifest, source, artifact):
            raise GlobalStageError("verified subset sealed dryrun failed")
        argv.extend(subset_ingest_arguments(run_dir, manifest, source))
    attempt_id = checkpoint["subset_ingest_attempt_id"] if subset else secrets.token_hex(16)
    from recovery.atomic_ingest_rollback import eligible as atomic_failure_eligible
    target_sha = manifest_database_target_sha256(manifest)
    code_sha = manifest.get("collector_git_sha")
    atomic_recovery = (atomic_failure_eligible(manifest, source)
                       and isinstance(target_sha, str) and re.fullmatch(r"[a-f0-9]{64}", target_sha) is not None
                       and isinstance(code_sha, str) and re.fullmatch(r"[a-f0-9]{40}", code_sha) is not None)
    if atomic_recovery and not subset:
        argv.extend(["--checkpoint-ingest-attempt", attempt_id])
    from interra.checkpoint import eligible as interra_hold_eligible, ingest_binding
    from source_fields.buildout_checkpoint_partition import selected as buildout_partition_selected
    from source_fields.buildout_partial_receipt import (
        PartitionEnvelopeExceeded,
        partition_job_id,
        prepare_expected_bindings,
        staged_scope_within_bounds,
    )

    interra_binding = None
    buildout_partial_attempt = None
    buildout_partial_job_id = None
    if (observation is not None and buildout_partition_selected(manifest, source)
            and staged_scope_within_bounds(observation["scope"], checkpoint["artifact"].get("bytes"))):
        try:
            scope, _ = prepare_expected_bindings(
                artifact.read_bytes(), manifest, source, producer_sha=code_sha, target_sha=target_sha,
            )
        except PartitionEnvelopeExceeded:
            pass
        else:
            if scope != observation["scope"] or not atomic_recovery or subset:
                raise GlobalStageError("Buildout identity holds lack exact rollback recovery")
            buildout_partial_attempt = attempt_id
            buildout_partial_job_id = partition_job_id(scope, attempt_id)
            argv.append("--checkpoint-buildout-partition")
    if interra_hold_eligible(manifest, source):
        if not atomic_recovery or subset:
            raise GlobalStageError("Interra identity holds lack exact rollback recovery")
        interra_binding = ingest_binding(artifact, manifest, attempt_id)
        argv.append("--checkpoint-interra-identity-holds")
    if source == "pyramid-brokerage":
        from cre_pyramid_rollback_result import expected_binding
        if not subset:
            argv.extend(["--checkpoint-ingest-attempt", attempt_id])
        argv.extend(["--checkpoint-pyramid-code-sha", manifest["collector_git_sha"]])
        pyramid_binding = expected_binding(run_dir, manifest, attempt_id)
    if source == "jll":
        argv.extend(["--checkpoint-ingest-attempt", attempt_id,
                     "--checkpoint-jll-code-sha", manifest["collector_git_sha"],
                     "--checkpoint-jll-transactions", ",".join(manifest["config"]["transactions"])])
        from cre_jll_guard_result import expected_binding
        jll_binding = expected_binding(run_dir, manifest, attempt_id)
    if source == "colliers-main":
        argv.extend(["--checkpoint-ingest-attempt", attempt_id])
    if source == "transwestern":
        argv.extend(["--checkpoint-ingest-attempt", attempt_id,
                     "--checkpoint-collector-git-sha", manifest["collector_git_sha"]])
        from cre_transwestern_rollback_result import expected_binding
        transwestern_binding = expected_binding(run_dir, manifest, attempt_id)
    if source == "colliers" and colliers_partial_candidate(manifest, source):
        from cre_refresh_pipeline import require_colliers_work_budget

        require_colliers_work_budget()
    from source_fields.buildout import observation_sources
    checkpoint["ingest"] = {
        **({"buildout_observation": observation} if observation is not None else
           ({"buildout_observation_unavailable": True} if source in observation_sources() else {})),
        **({"attempt_id": attempt_id} if source in {"colliers-main", "transwestern", "pyramid-brokerage", "jll"} or subset or atomic_recovery else {}),
        **({"interra_identity_binding": interra_binding} if interra_binding is not None else {}),
        **({"interra_pipeline_unit_id": manifest["pipeline"]["active_unit"]}
           if interra_binding is not None and manifest["config"].get("pipeline") else {}),
        **({"buildout_partial_attempt": buildout_partial_attempt,
            "buildout_partial_job_id": buildout_partial_job_id} if buildout_partial_attempt else {}),
        "started_at": started,
        "finished_at": None,
        "rc": None,
        "log": _relative_to_run(log_path, run_dir),
        "additive": True,
        "status_activation": False,
        "mark_missing": False,
    }
    checkpoint["state"] = "ingesting"
    save_manifest(run_dir, manifest)
    rc = (_run_checkpoint_owned_command(argv, log_path, manifest)
          if interra_binding is not None or buildout_partial_attempt or nai_post_partial_candidate(manifest, source)
          or cushman_partial_candidate(manifest, source)
          or dealflow_shortfall_candidate(manifest, source)
          or foundry_active_peers_candidate(manifest, source)
          or avison_positive_candidate(manifest, source)
          or essex_positive_candidate(manifest, source)
          or matthews_partial_candidate(manifest, source)
          else run_command(argv, log_path, env=safe_process_env()))
    checkpoint["ingest"]["finished_at"] = utc_now()
    checkpoint["ingest"]["rc"] = rc
    if rc != 0 and matthews_partial_candidate(manifest, source):
        checkpoint["state"] = "ingest_recovery_required"
        checkpoint["ingest_recovery"] = {"reason": "settled_matthews_partial_ingest", "subprocess_rc": rc, "readback_ok": False}
        save_manifest(run_dir, manifest)
        try:
            observed = matthews_partial_readback(run_dir, manifest, env_file)
        except (OSError, RuntimeError, ValueError, TypeError, KeyError) as exc:
            raise GlobalStageError("Matthews partial write requires exact reconciliation") from exc
        recovery_path = run_dir / "recovery" / "matthews-partial-validation.json"
        atomic_write_json(recovery_path, observed)
        recovery = checkpoint["ingest_recovery"]
        recovery.update(validation_path=_relative_to_run(recovery_path, run_dir), validation_sha256=sha256_file(recovery_path))
        if observed.get("occupied_jobs") == observed.get("matching_jobs") == observed.get("verified_jobs") == 0:
            recovery.update(outcome="exact_rollback", readback_ok=True)
            checkpoint["state"] = "settled_ingest_failed"
            save_manifest(run_dir, manifest)
            if not verified_matthews_partial_rollback(run_dir, manifest):
                checkpoint["state"] = "ingest_recovery_required"
                save_manifest(run_dir, manifest)
                raise GlobalStageError("Matthews rollback proof changed")
            raise SettledIngestFailure("Matthews partial write failed with exact rollback")
        if observed.get("occupied_jobs") == observed.get("matching_jobs") == observed.get("verified_jobs") == 1:
            recovery.update(outcome="exact_commit", readback_ok=True)
            checkpoint["state"] = "ingested"
            save_manifest(run_dir, manifest)
            return
        save_manifest(run_dir, manifest)
        raise GlobalStageError("Matthews partial write outcome remains uncertain")
    if rc != 0:
        checkpoint["ingest_recovery"] = {
            "reason": "nonzero_live_ingest_result",
            "subprocess_rc": rc,
            "readback_ok": False,
        }
        save_manifest(run_dir, manifest)
        if dealflow_shortfall_candidate(manifest, source) or avison_positive_candidate(manifest, source):
            from recovery.atomic_ingest_rollback import verified_rollback
            from source_fields.cbre_dealflow_checkpoint import (
                run_readback as dealflow_readback,
            )

            is_avison = avison_positive_candidate(manifest, source)
            run_readback = avison_positive_readback if is_avison else dealflow_readback

            checkpoint["state"] = "ingest_recovery_required"
            save_manifest(run_dir, manifest)
            readback_retries: list[dict[str, Any]] = []
            try:
                observed = retry_settlement_readback(
                    lambda: run_readback(run_dir, manifest, env_file, allow_exact_rollback=True),
                    on_retry=lambda n, exc: (
                        readback_retries.append(
                            {"attempt": n, "error": type(exc).__name__, "at": utc_now()}),
                        checkpoint["ingest_recovery"].__setitem__("readback_retries", readback_retries),
                        save_manifest(run_dir, manifest)),
                    never_retry=_cleanup_unknown_in_chain,
                )
            except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
                if isinstance(exc, RefreshError):
                    raise
                checkpoint["ingest_recovery"]["readback_retries"] = readback_retries
                save_manifest(run_dir, manifest)
                raise GlobalStageError(
                    f"{source} write outcome could not be read back after retries"
                ) from exc
            relative = (f"recovery/{source}-positive-settlement.json" if is_avison
                        else f"recovery/{source}-shortfall-settlement.json")
            outcome_path = run_dir / relative
            outcome_path.parent.mkdir(exist_ok=True)
            atomic_write_json(outcome_path, observed)
            make_private_artifact(outcome_path)
            checkpoint["ingest_recovery"] = {
                "reason": "settled_ingest_failure", "outcome": observed["outcome"],
                "validation_path": relative, "validation_sha256": sha256_file(outcome_path),
                "subprocess_rc": rc, "replay_safe": not observed["ok"], "readback_ok": observed["ok"],
                **({"readback_retries": readback_retries} if readback_retries else {}),
            }
            if observed["ok"]:
                checkpoint["ingest"]["recovered_from_exact_readback"] = True
                checkpoint["state"] = "ingested"
                save_manifest(run_dir, manifest)
                return
            checkpoint["state"] = "settled_ingest_failed"
            if not verified_rollback(run_dir, manifest, source):
                checkpoint["state"] = "ingest_recovery_required"
                save_manifest(run_dir, manifest)
                raise GlobalStageError(f"{source} rollback evidence is not bound")
            save_manifest(run_dir, manifest)
            trip = _peek_cpu_guard_trip()
            if trip is not None:
                raise CpuGuardTrip(trip)
            raise SettledIngestFailure(f"{source} ingest failed; exact rollback verified")
        if atomic_recovery:
            if git_identity() != (code_sha, False):
                checkpoint["state"] = "ingest_recovery_required"
                save_manifest(run_dir, manifest)
                raise GlobalStageError("collector code changed before ingest reconciliation")
            checkpoint["ingest_recovery"]["reason"] = "settled_ingest_failure"
            save_manifest(run_dir, manifest)
            try:
                recover_interrupted_ingest(run_dir, manifest, source, env_file)
            except GlobalStageError as exc:
                if _cleanup_unknown_in_chain(exc):
                    raise
                recovery = checkpoint.get("ingest_recovery") or {}
                if not (recovery.get("outcome") == "exact_rollback"
                        and recovery.get("replay_safe") is True
                        and recovery.get("reason") == "settled_ingest_failure"):
                    raise
            else:
                # Existing exact-generation readback established the commit.
                return
            from recovery.atomic_ingest_rollback import verified_rollback
            try:
                recovery["validation_sha256"] = sha256_file(run_dir / recovery["validation_path"])
            except (OSError, KeyError, TypeError) as exc:
                checkpoint["state"] = "ingest_recovery_required"
                save_manifest(run_dir, manifest)
                raise GlobalStageError("ingest rollback report is unavailable") from exc
            checkpoint["state"] = "settled_ingest_failed"
            if not verified_rollback(run_dir, manifest, source):
                checkpoint["state"] = "ingest_recovery_required"
                save_manifest(run_dir, manifest)
                raise GlobalStageError("ingest rollback evidence is not bound")
            save_manifest(run_dir, manifest)
            trip = _peek_cpu_guard_trip()
            if trip is not None:
                raise CpuGuardTrip(trip)
            raise SettledIngestFailure(f"{source} ingest failed; exact rollback verified")
        if (source in {"transwestern", "pyramid-brokerage", "jll"}
                or foundry_active_peers_candidate(manifest, source)
                or franklin_partial_candidate(manifest, source) or avison_positive_candidate(manifest, source)
                or poll_hook() is not None):
            checkpoint["state"] = "ingest_recovery_required"
            save_manifest(run_dir, manifest)
            raise GlobalStageError("pipeline ingest requires manual exact-generation reconciliation")
        recover_interrupted_ingest(run_dir, manifest, source, env_file)
        return
    if source == "transwestern":
        # The existing after-commit image receipt already proves the ordinary
        # success path. Only absence of that proof needs the rollback protocol.
        from cre_transwestern_image_outcome import read_outcome, verified_checkpoint
        try:
            checkpoint["ingest"]["image_transition"] = read_outcome(log_path)
        except (OSError, ValueError, TypeError):
            checkpoint["ingest"]["image_transition"] = None
        checkpoint["state"] = "ingested"
        if verified_checkpoint(run_dir, manifest) is not None:
            save_manifest(run_dir, manifest)
            return
        checkpoint["state"] = "ingest_recovery_required"
    if source in {"pyramid-brokerage", "transwestern", "jll"}:
        if source == "pyramid-brokerage":
            from cre_pyramid_rollback_result import read_result
            binding, result_key, reason, held_state, refused, refusal = pyramid_binding, "pyramid_guard_result", "pyramid_historical_guard_refusal", "pyramid_historical_guard_refused", "historical_identity_refused", PyramidHistoricalGuardRefusal
        elif source == "jll":
            from cre_jll_guard_result import read_result
            binding, result_key, reason, held_state, refused, refusal = jll_binding, "jll_guard_result", "jll_image_guard_refusal", "jll_image_guard_refused", "image_loss_refused", JllImageGuardRefusal
        else:
            from cre_transwestern_rollback_result import read_result
            binding, result_key, reason, held_state, refused, refusal = transwestern_binding, "transwestern_guard_result", "transwestern_image_guard_refusal", "transwestern_image_guard_refused", "protected_image_multiplicity_refused", TranswesternImageGuardRefusal
        try:
            evidence = read_result(log_path, binding)
        except (OSError, ValueError, TypeError) as exc:
            checkpoint["state"] = "ingest_recovery_required"
            checkpoint["ingest_recovery"] = {"reason": "invalid_source_guard_result", "readback_ok": False}
            save_manifest(run_dir, manifest)
            raise GlobalStageError("source guard outcome requires exact reconciliation") from exc
        checkpoint["ingest"][result_key] = evidence
        if evidence["outcome"]["outcome"] == refused:
            checkpoint["state"] = "ingest_recovery_required"
            checkpoint["ingest_recovery"] = {"reason": reason, "subprocess_rc": rc, "readback_ok": False}
            save_manifest(run_dir, manifest)
            try:
                recover_interrupted_ingest(run_dir, manifest, source, env_file)
            except GlobalStageError as exc:
                if _cleanup_unknown_in_chain(exc):
                    raise
                recovery = checkpoint.get("ingest_recovery") or {}
                if not (checkpoint.get("state") == "ingest_recovery_required"
                        and recovery.get("outcome") == "exact_rollback"
                        and recovery.get("replay_safe") is True
                        and recovery.get("reason") == reason):
                    raise
            else:
                raise GlobalStageError("source refusal unexpectedly read back as committed")
            from cre_pyramid_rollback_result import verified_rollback
            try:
                recovery["validation_sha256"] = sha256_file(run_dir / recovery["validation_path"])
            except (OSError, KeyError, TypeError) as exc:
                checkpoint["state"] = "ingest_recovery_required"
                save_manifest(run_dir, manifest)
                raise GlobalStageError("source rollback report is unavailable") from exc
            checkpoint["state"] = held_state
            if not verified_rollback(run_dir, manifest, source):
                checkpoint["state"] = "ingest_recovery_required"
                save_manifest(run_dir, manifest)
                raise GlobalStageError("source rollback evidence is not bound")
            save_manifest(run_dir, manifest)
            trip = _peek_cpu_guard_trip()
            if trip is not None:
                raise CpuGuardTrip(trip)
            message = ("JLL image-loss guard refused" if source == "jll" else "Transwestern protected image multiplicity lost" if source == "transwestern"
                       else "Pyramid historical identity guard refused")
            raise refusal(message)
    if source == "colliers-main":
        from cre_colliers_image_transition import read_outcome
        try:
            checkpoint["ingest"]["image_transition"] = read_outcome(log_path)
        except (OSError, ValueError, TypeError):
            # Missing/invalid evidence never disables the raw final audit.
            checkpoint["ingest"]["image_transition"] = None
    if observation is not None:
        try:
            from cre_refresh_pipeline import _OWNER_LEASE, require_pipeline_owner
            require_pipeline_owner(manifest, _OWNER_LEASE.get())
            record_buildout_observation(run_dir, manifest, source, env_file)
            require_pipeline_owner(manifest, _OWNER_LEASE.get())
        except (OSError, ValueError, KeyError, TypeError) as exc:
            checkpoint["state"] = "ingest_recovery_required"
            checkpoint["ingest_recovery"] = {"reason": "buildout_observation_readback_failed", "readback_ok": False}
            save_manifest(run_dir, manifest)
            raise GlobalStageError("Buildout observation requires exact readback") from exc
    checkpoint["state"] = "ingested"
    save_manifest(run_dir, manifest)


def advance_source(
    run_dir: Path,
    manifest: dict[str, Any],
    source: str,
    *,
    page_cap: int,
    concurrency: int,
    attempts_this_run: int,
    env_file: str | None,
) -> bool:
    checkpoint = manifest["sources"][source]
    transactions = tuple(manifest["config"]["transactions"])
    existing = _manifest_checkpoint_artifact_valid(run_dir, manifest, source)
    if checkpoint.get("state") in {"pyramid_historical_guard_refused", "transwestern_image_guard_refused", "jll_image_guard_refused", "settled_ingest_failed"}:
        raise GlobalStageError("held source artifact cannot be replayed on resume")
    if checkpoint.get("state") == "ingest_recovery_required":
        raise GlobalStageError(
            f"source {source} requires reviewed ingest recovery before resume"
        )
    if checkpoint.get("state") == "ingesting" and not existing:
        checkpoint["state"] = "ingest_recovery_required"
        checkpoint["ingest_recovery"] = {
            "readback_ok": False,
            "reason": "invalid_or_missing_artifact",
        }
        save_manifest(run_dir, manifest)
        raise GlobalStageError(
            f"source {source} has an ambiguous interrupted ingest with an "
            "invalid or missing artifact"
        )
    if checkpoint.get("state") == "ingesting":
        recover_interrupted_ingest(run_dir, manifest, source, env_file)
    if checkpoint.get("state") == "ingested" and existing:
        prior_verdict = (checkpoint.get("gate") or {}).get("verdict")
        if gate_verdict_is_admitted(manifest, prior_verdict, source=source):
            return True
        artifact, _stats = existing
        gate_source(run_dir, manifest, source, artifact, env_file)
        verdict = (checkpoint.get("gate") or {}).get("verdict")
        if not gate_verdict_is_admitted(manifest, verdict, source=source):
            checkpoint["state"] = "ingested"
            checkpoint["admission_state"] = (
                "baseline_seed_required" if verdict == "first_seen" else "gate_blocked"
            )
            save_manifest(run_dir, manifest)
            return False
        checkpoint["state"] = "ingested"
        checkpoint.pop("admission_state", None)
        save_manifest(run_dir, manifest)
        return True
    collected = existing or collect_source(
        run_dir,
        manifest,
        source,
        transactions=transactions,
        page_cap=page_cap,
        concurrency=concurrency,
        attempts_this_run=attempts_this_run,
    )
    if not collected:
        return False
    artifact, _stats = collected
    gate_source(run_dir, manifest, source, artifact, env_file)
    verdict = (checkpoint.get("gate") or {}).get("verdict")
    if not gate_verdict_is_admitted(manifest, verdict, source=source):
        checkpoint["state"] = (
            "baseline_seed_required" if verdict == "first_seen" else "gate_blocked"
        )
        save_manifest(run_dir, manifest)
        return False
    return bool(dry_run_source(run_dir, manifest, source, artifact))


def prepare_sources(
    run_dir: Path,
    manifest: dict[str, Any],
    sources: Sequence[str],
    *,
    page_cap: int,
    concurrency: int,
    attempts_this_run: int,
    env_file: str | None,
) -> list[str]:
    """Prepare sources in order and stop at the first failed admission."""
    for source in sources:
        if not advance_source(
            run_dir,
            manifest,
            source,
            page_cap=page_cap,
            concurrency=concurrency,
            attempts_this_run=attempts_this_run,
            env_file=env_file,
        ):
            return [source]
    return []


def _cohort_needs_collection(
    run_dir: Path,
    manifest: Mapping[str, Any],
    source: str,
    *,
    attempts_before: int,
    attempts_this_run: int,
) -> bool:
    checkpoint = manifest["sources"][source]
    if _manifest_checkpoint_artifact_valid(run_dir, manifest, source):
        return False
    if has_terminal_collection_failure(source, checkpoint):
        return False
    if checkpoint.get("state") in {
        "collect_infrastructure_failed",
        "artifact_rejected",
        "ingesting",
        "ingest_recovery_required",
    }:
        return False
    attempts_used = len(checkpoint.get("attempts") or []) - attempts_before
    return attempts_used < attempts_this_run


def prepare_sources_cohort(
    run_dir: Path,
    manifest: dict[str, Any],
    sources: Sequence[str],
    *,
    page_cap: int,
    concurrency: int,
    attempts_this_run: int,
    env_file: str | None,
    source_workers: int,
) -> list[str]:
    """Collect sources concurrently, then gate/dry-run them coordinator-side.

    There is deliberately no live ingest in this phase.  Every selected source
    must have a validated artifact and a successful coordinator-side gate and
    dry-run before the existing aggregate gate may authorize serial additive
    ingestion.
    """
    if len(sources) != len(set(sources)):
        raise ValueError("cohort sources must be unique")
    if source_workers <= 1:
        return prepare_sources(
            run_dir,
            manifest,
            sources,
            page_cap=page_cap,
            concurrency=concurrency,
            attempts_this_run=attempts_this_run,
            env_file=env_file,
        )

    # Resolve every interrupted write window before any collection worker can
    # launch. This preserves advance_source's exact-readback and fail-closed
    # behavior for both valid and missing artifacts across the whole cohort.
    for source in sources:
        if manifest["sources"][source].get("state") in {
            "ingesting",
            "ingest_recovery_required",
        }:
            advance_source(
                run_dir,
                manifest,
                source,
                page_cap=page_cap,
                concurrency=concurrency,
                attempts_this_run=attempts_this_run,
                env_file=env_file,
            )

    active: list[CohortCollectionProcess] = []
    attempts_before = {
        source: len(manifest["sources"][source].get("attempts") or [])
        for source in sources
    }
    dispatch_pending = False
    try:
        while True:
            # Finalize each reaped leader before polling a sibling. If
            # finalization fails, cleanup still owns unreaped sibling leaders.
            for item in tuple(active):
                if item.process.poll() is not None:
                    _finalize_cohort_collection(run_dir, manifest, item)
                    active.remove(item)
            pump_source_evidence(run_dir, manifest)

            active_sources = {item.source for item in active}
            pending = [
                source
                for source in sources
                if source not in active_sources
                and _cohort_needs_collection(
                    run_dir,
                    manifest,
                    source,
                    attempts_before=attempts_before[source],
                    attempts_this_run=attempts_this_run,
                )
            ]
            for source in select_cohort_sources(
                pending,
                [item.source for item in active],
                source_workers=source_workers,
            ):
                # Keep the admission fence if interruption lands between the
                # spawn helper returning and enrollment in this existing list.
                dispatch_pending = True
                started = _start_cohort_collection(
                    run_dir,
                    manifest,
                    source,
                    page_cap=page_cap,
                    concurrency=concurrency,
                )
                if started is not None:
                    active.append(started)
                dispatch_pending = False

            if active:
                # Keep the coordinator responsive to operator interrupt while
                # avoiding a busy poll loop around bounded source workers.
                time.sleep(0.1)
                continue
            if not pending:
                break
            # A non-runnable pending source (for example an infrastructure
            # preflight failure) cannot make progress and must not spin.
            selectable = select_cohort_sources(
                pending, (), source_workers=source_workers
            )
            if not selectable:
                break
    except BaseException as exc:
        try:
            _terminate_cohort_processes(active)
        finally:
            if dispatch_pending and not _cleanup_unknown_in_chain(exc):
                _raise_unsettled_dispatch(exc)
        raise

    collection_failures = [
        source
        for source in sources
        if not _manifest_checkpoint_artifact_valid(run_dir, manifest, source)
    ]
    if collection_failures:
        return collection_failures

    failures: list[str] = []
    for source in sources:
        # A valid artifact suppresses new collection in advance_source; the
        # coordinator now performs its established gate and SQL dry-run.
        if not advance_source(
            run_dir,
            manifest,
            source,
            page_cap=page_cap,
            concurrency=concurrency,
            attempts_this_run=attempts_this_run,
            env_file=env_file,
        ):
            failures.append(source)
    return failures


def scoped_source_keys(manifest, sources=None):
    selected = tuple(manifest["config"]["sources"] if sources is None else sources)
    if not selected or len(selected) != len(set(selected)) or not set(selected) <= set(manifest["config"]["sources"]):
        raise GlobalStageError("invalid sealed source scope")
    return selected


def run_aggregate_gate(
    run_dir: Path,
    manifest: dict[str, Any],
    env_file: str | None,
    *,
    sources: Sequence[str] | None = None,
    evidence_dir: Path | None = None,
) -> dict[str, Any]:
    selected = scoped_source_keys(manifest, sources)
    artifacts = [
        run_dir / manifest["sources"][source]["artifact"]["path"]
        for source in selected
    ]
    output = (evidence_dir or run_dir) / "aggregate-gate.json"
    log = (run_dir / "logs" / f"{evidence_dir.name}-aggregate-gate.log") if evidence_dir else run_dir / "logs" / "aggregate-gate.log"
    output.parent.mkdir(parents=True, exist_ok=True)
    argv = [sys.executable, "cre_gate.py"]
    for artifact in artifacts:
        argv.extend(["--in", str(artifact)])
    argv.extend(["--apply", "--strict", "--out", str(output)])
    if env_file:
        argv.extend(["--env-file", env_file])
    expected_target = manifest_database_target_sha256(manifest)
    if expected_target:
        argv.extend(["--expected-db-target-sha256", expected_target])
    rc = run_command(argv, log, env=safe_process_env())
    if rc not in (0, 2):
        raise GlobalStageError(f"aggregate coverage gate failed (rc={rc})")
    result = _load_json(output)
    for source, artifact in zip(selected, artifacts):
        if (current_inventory.admission_configuration(manifest["config"], source)
                or jll_partial_candidate(manifest, source) or franklin_partial_candidate(manifest, source)
                or colliers_partial_candidate(manifest, source) or lyon_partial_candidate(manifest, source)
                or nai_post_partial_candidate(manifest, source) or cushman_partial_candidate(manifest, source)
                or dealflow_shortfall_candidate(manifest, source) or avison_positive_candidate(manifest, source)
                or foundry_active_peers_candidate(manifest, source) or matthews_partial_candidate(manifest, source)):
            _admit_current_inventory(run_dir, manifest, result, artifact, "aggregate", source=source)
            atomic_write_json(output, result)
    full_transaction_scope = tuple(manifest["config"]["transactions"]) == TRANSACTIONS
    per_source = result.get("per_source") or {}
    additive_hold_enabled = (
        manifest["config"].get("admit_baseline_hold_additively") is True
    )
    additive_coverage_holds = sorted(
        source
        for source, info in per_source.items()
        if (
            full_transaction_scope
            and additive_hold_enabled
            and isinstance(info, dict)
            and info.get("verdict") == "hold"
            and subset_gate_can_admit(info)
        )
    )
    limited_admission = not full_transaction_scope or bool(additive_coverage_holds)
    if limited_admission:
        summary = result.get("summary")
        if (
            not isinstance(summary, dict)
            or _int_value(summary.get("torow_errors")) != 0
        ):
            raise GlobalStageError(
                "additive aggregate coverage gate reported conversion errors"
            )
        scope_kind = (
            "additive_transaction_subset"
            if not full_transaction_scope
            else "additive_coverage_hold"
        )
        result["scope"] = {
            "kind": scope_kind,
            "transactions": list(manifest["config"]["transactions"]),
            "whole_source_coverage": False,
        }
        if additive_coverage_holds:
            manifest["scope"]["kind"] = "collector_registry_additive_coverage_hold"
            manifest["scope"]["whole_source_coverage"] = False
        baseline_advisory_holds: list[str] = []
        for source, info in per_source.items():
            if isinstance(info, dict):
                info["raw_verdict"] = info.get("verdict")
                info["raw_reason"] = info.get("reason")
                additive_admitted = (
                    subset_gate_can_admit(info)
                    if not full_transaction_scope
                    else source in additive_coverage_holds
                )
                if additive_admitted:
                    info["verdict"] = (
                        "ok_additive_subset"
                        if not full_transaction_scope
                        else "ok_additive_coverage_hold"
                    )
                    info["reason"] = (
                        "strict artifact admitted additively; whole-source "
                        "coverage baseline is advisory only"
                    )
                    if info["raw_verdict"] == "hold":
                        baseline_advisory_holds.append(source)
                info["mark_missing_safe"] = False
                info["admission_scope"] = (
                    scope_kind
                    if additive_admitted
                    else (
                        "subset_admission_blocked"
                        if not full_transaction_scope
                        else "additive_coverage_hold_batch"
                    )
                )
        summary["baseline_advisory_holds"] = sorted(baseline_advisory_holds)
        summary["hold_sources"] = sorted(
            source
            for source, info in per_source.items()
            if isinstance(info, dict) and info.get("verdict") == "hold"
        )
        summary["mark_missing_safe_brokerages"] = []
        atomic_write_json(output, result)
    configured_sources = set(selected)
    observed_sources = set(per_source) if isinstance(per_source, dict) else set()
    non_ok_sources = sorted(
        configured_sources ^ observed_sources
        | {
            source
            for source, info in per_source.items()
            if not isinstance(info, dict)
            or not gate_verdict_is_admitted(
                manifest, info.get("verdict"), source=source
            )
        }
    )
    manifest["aggregate_gate"] = {
        "path": _relative_to_run(output, run_dir),
        "log": _relative_to_run(log, run_dir),
        "rc": rc,
        "hold_sources": (result.get("summary") or {}).get("hold_sources") or [],
        "baseline_advisory_holds": (
            (result.get("summary") or {}).get("baseline_advisory_holds") or []
        ),
        "non_ok_sources": non_ok_sources,
        "mark_missing_safe_brokerages": (
            (result.get("summary") or {}).get("mark_missing_safe_brokerages") or []
            if not limited_admission
            else []
        ),
        "transaction_scope": list(manifest["config"]["transactions"]),
        **(
            {"admission_scope": manifest["sources"]["pyramid-brokerage"]["gate"]["current_inventory_proof"]["scope"] if pyramid_subset_candidate(manifest, "pyramid-brokerage") else current_inventory.admission_configuration(manifest["config"], "daum-commercial")["admission_scope"] if current_inventory.is_verified_subset(manifest["config"]) else current_inventory.SCOPE}
            if manifest["config"].get("current_inventory_admission")
            else {}
        ),
    }
    if selected == ("interra-realty",) and manifest["config"].get("pipeline"):
        manifest["aggregate_gate"]["sha256"] = sha256_file(output)
    save_manifest(run_dir, manifest)
    if non_ok_sources:
        raise RefreshError(
            "aggregate coverage gate is not established for source(s): "
            + ", ".join(non_ok_sources)
        )
    for source, artifact in zip(selected, artifacts):
        if verified_subset_candidate(manifest, source):
            if not dry_run_source(run_dir, manifest, source, artifact):
                raise GlobalStageError("verified subset sealed dryrun failed")
    return manifest["aggregate_gate"]


@contextmanager
def _serial_owner_scope(owner_check):
    """Expose the already-held serial lock to shared owner checks, never acquire it."""
    owner = getattr(owner_check, "__self__", None)
    method = getattr(owner_check, "__func__", None)
    if not isinstance(owner, SharedLock) or method is not SharedLock._require_authority:
        yield
        return
    from cre_refresh_pipeline import _OWNER_CHECK, _OWNER_LEASE

    if not owner.held or not owner.lease_token:
        raise GlobalStageError("serial owner authority is unavailable")
    check_token = _OWNER_CHECK.set(owner_check)
    lease_token = _OWNER_LEASE.set(owner.lease_token)
    try:
        yield
    finally:
        _OWNER_LEASE.reset(lease_token)
        _OWNER_CHECK.reset(check_token)


def run_serial_aggregate_gate(run_dir, manifest, env_file, *, owner_check):
    """Run aggregate subset dry-runs under the existing serial owner."""
    with _serial_owner_scope(owner_check):
        return run_aggregate_gate(run_dir, manifest, env_file)


def serial_write_outcome_unknown(manifest):
    """Retain global recovery authority while a serial live write is unresolved."""
    return any(checkpoint.get("state") in {"ingesting", "ingest_recovery_required"}
               for checkpoint in (manifest.get("sources") or {}).values()
               if isinstance(checkpoint, dict))


def ingest_admitted_sources(
    run_dir: Path,
    manifest: dict[str, Any],
    env_file: str | None,
    *,
    owner_check: Callable[[], None] | None = None,
) -> list[str]:
    """Ingest after every source clears the aggregate gate."""
    held = []
    for source in manifest["config"]["sources"]:
        checkpoint = manifest["sources"][source]
        existing = _manifest_checkpoint_artifact_valid(run_dir, manifest, source)
        if checkpoint.get("state") == "ingested" and existing:
            continue
        if checkpoint.get("state") == "ingesting" and existing:
            recover_interrupted_ingest(run_dir, manifest, source, env_file)
            continue
        if checkpoint.get("state") != "dry_run_passed" or not existing:
            raise GlobalStageError(f"source {source} is not prepared for admitted ingest")
        if owner_check is not None:
            owner_check()
        try:
            with _serial_owner_scope(owner_check):
                ingest_source(run_dir, manifest, source, existing[0], env_file)
        except SourceGuardRefusal as exc:
            from cre_pyramid_rollback_result import verified_rollback
            if owner_check is None:
                raise GlobalStageError("serial rollback requires owner verification") from exc
            if (manifest["config"]["sources"] != [source]
                    and (source != "jll" or not isinstance(exc, JllImageGuardRefusal))
                    and (source not in {"matthews", "avison-young"} or not isinstance(exc, SettledIngestFailure))):
                raise GlobalStageError("multi-source serial rollback requires reconciliation") from exc
            owner_check()
            if isinstance(exc, SettledIngestFailure):
                from recovery.atomic_ingest_rollback import verified_rollback as verified_atomic_rollback
                rollback_verified = verified_atomic_rollback(run_dir, manifest, source)
            else:
                rollback_verified = verified_rollback(run_dir, manifest, source)
            if not rollback_verified:
                raise GlobalStageError("source-local rollback evidence changed") from exc
            if manifest["config"]["sources"] == [source]:
                manifest["serial_guard_holds"] = [source]
                raise
            held.append(source)
            manifest["serial_guard_holds"] = list(held)
            save_manifest(run_dir, manifest)
    return held


def validate_serial_sources(run_dir: Path, manifest: dict[str, Any], env_file: str | None,
                            sources: Sequence[str], holds: Sequence[str]) -> None:
    """Validate committed peers before reporting a serial source hold as failure."""
    if holds:
        run_final_validation(run_dir, manifest, env_file,
                             sources=[source for source in sources if source not in holds])
        raise RefreshError("serial source checkpoints remain incomplete: " + ", ".join(holds))
    run_final_validation(run_dir, manifest, env_file)

def _artifact_run_job_probe_is_exact(
    validation: Mapping[str, Any],
    *,
    expected_matching_jobs: int,
) -> bool:
    queries = validation.get("queries")
    rows = queries.get("artifact_run_jobs") if isinstance(queries, dict) else None
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        return False
    raw_count = rows[0].get("matching_jobs")
    if isinstance(raw_count, bool):
        return False
    if isinstance(raw_count, int):
        count = raw_count
    elif isinstance(raw_count, str) and raw_count.isdecimal():
        count = int(raw_count)
    else:
        return False
    return count == expected_matching_jobs


def recover_interrupted_ingest(
    run_dir: Path,
    manifest: dict[str, Any],
    source: str,
    env_file: str | None,
) -> None:
    """Resolve an interrupted live-ingest window without replaying writes."""
    checkpoint = manifest["sources"][source]
    if dealflow_shortfall_candidate(manifest, source):
        checkpoint["state"] = "ingest_recovery_required"
        checkpoint["ingest_recovery"] = {"reason": "interrupted_dealflow_shortfall_ingest", "readback_ok": False}
        save_manifest(run_dir, manifest)
        raise GlobalStageError("interrupted Deal Flow shortfall ingest requires exact settlement")
    if foundry_active_peers_candidate(manifest, source):
        checkpoint["state"] = "ingest_recovery_required"
        checkpoint["ingest_recovery"] = {"reason": "interrupted_foundry_active_peers_ingest", "readback_ok": False}
        save_manifest(run_dir, manifest)
        raise GlobalStageError("interrupted Foundry ingest requires exact readback")
    if avison_positive_candidate(manifest, source):
        checkpoint["state"] = "ingest_recovery_required"
        checkpoint["ingest_recovery"] = {"reason": "interrupted_avison_positive_ingest", "readback_ok": False}
        save_manifest(run_dir, manifest)
        raise GlobalStageError("interrupted Avison ingest requires exact readback")
    if matthews_partial_candidate(manifest, source):
        checkpoint["state"] = "ingest_recovery_required"
        checkpoint["ingest_recovery"] = {"reason": "interrupted_matthews_partial_ingest", "readback_ok": False}
        save_manifest(run_dir, manifest)
        raise GlobalStageError("interrupted Matthews partial ingest requires settled-owner reconciliation")
    if nai_post_partial_candidate(manifest, source):
        checkpoint["state"] = "ingest_recovery_required"
        checkpoint["ingest_recovery"] = {"reason": "interrupted_nai_post_partial_ingest", "readback_ok": False}
        save_manifest(run_dir, manifest)
        raise GlobalStageError("interrupted NAI post partial ingest requires exact readback")
    if lyon_partial_candidate(manifest, source):
        checkpoint["state"] = "ingest_recovery_required"
        checkpoint["ingest_recovery"] = {"reason": "interrupted_lyon_partial_ingest", "readback_ok": False}
        save_manifest(run_dir, manifest)
        raise GlobalStageError("interrupted Lyon partial ingest requires exact readback")
    if (franklin_partial_candidate(manifest, source)
            and not (checkpoint.get("ingest") or {}).get("finished_at")):
        checkpoint["state"] = "ingest_recovery_required"
        checkpoint["ingest_recovery"] = {"reason": "franklin_unsettled_ingest", "readback_ok": False}
        save_manifest(run_dir, manifest)
        raise GlobalStageError("interrupted Franklin ingest requires settled-owner reconciliation")
    if colliers_partial_candidate(manifest, source):
        # A generic validation report does not prove the native partial history
        # or cursor outcome. Never replay a potentially committed write.
        checkpoint["state"] = "ingest_recovery_required"
        checkpoint["ingest_recovery"] = {"reason": "interrupted_colliers_partial_ingest", "readback_ok": False}
        save_manifest(run_dir, manifest)
        raise GlobalStageError("interrupted Colliers partial ingest requires exact readback")
    guard_reasons = {"pyramid-brokerage": "pyramid_historical_guard_refusal", "transwestern": "transwestern_image_guard_refusal"}
    if source in guard_reasons and (checkpoint.get("ingest_recovery") or {}).get("reason") != guard_reasons[source]:
        # After an interrupted parent, no persisted process-group identity proves
        # its child and descendants have settled. A receipt alone cannot do so.
        checkpoint["state"] = "ingest_recovery_required"
        checkpoint["ingest_recovery"] = {"reason": "interrupted_pyramid_ingest", "readback_ok": False}
        save_manifest(run_dir, manifest)
        raise GlobalStageError("interrupted Pyramid ingest requires reviewed recovery")
    artifact_info = checkpoint.get("artifact") or {}
    artifact_run_key, _artifact_run_uuid = artifact_run_identity_from_digests(
        [str(artifact_info.get("sha256") or "")]
    )
    output = run_dir / "recovery" / f"{source}-validation.json"
    log = run_dir / "logs" / f"{source}-ingest-recovery.log"
    output.parent.mkdir(parents=True, exist_ok=True)
    prior_recovery = checkpoint.get("ingest_recovery") or {}
    guard_attempt = (
        (checkpoint.get("ingest") or {}).get("attempt_id")
        if prior_recovery.get("reason") in {"pyramid_historical_guard_refusal", "transwestern_image_guard_refusal", "settled_ingest_failure"} else None
    )
    probe_started_at = utc_now()
    # The probe is read-only, so it waits out a database it cannot reach.
    rc = repeat_while_unreachable(lambda: run_command(
        build_validate_argv(
            output,
            env_file,
            expected_db_target_sha256=manifest_database_target_sha256(manifest),
            expected_artifact_run_key=artifact_run_key,
            **({"expected_ingest_attempt": guard_attempt} if guard_attempt is not None else {}),
            **({"expected_settlement_source": source,
                "expected_settlement_generation": manifest["run_id"]}
               if prior_recovery.get("reason") == "settled_ingest_failure" else {}),
        ),
        log,
        env=safe_process_env(),
    ))
    probe_finished_at = utc_now()
    recovery = {
        "probe_started_at": probe_started_at,
        "probe_finished_at": probe_finished_at,
        "validation_path": _relative_to_run(output, run_dir),
        "log": _relative_to_run(log, run_dir),
        "rc": rc,
        "readback_ok": False,
        "reason": (
            (checkpoint.get("ingest_recovery") or {}).get("reason")
            or "interrupted_live_ingest"
        ),
    }
    prior_recovery = checkpoint.get("ingest_recovery") or {}
    if prior_recovery.get("subprocess_rc") is not None:
        recovery["subprocess_rc"] = prior_recovery["subprocess_rc"]
    checkpoint["ingest_recovery"] = recovery
    if (recovery["reason"] == "settled_ingest_failure"
            and git_identity() != (manifest.get("collector_git_sha"), False)):
        checkpoint["state"] = "ingest_recovery_required"
        save_manifest(run_dir, manifest)
        raise GlobalStageError("collector code changed during ingest reconciliation")
    if rc != 0:
        checkpoint["state"] = "ingest_recovery_required"
        save_manifest(run_dir, manifest)
        raise GlobalStageError(
            f"interrupted ingest readback failed for {source} (rc={rc})"
        )
    fresh_commit_lease = None
    try:
        validation = _load_json(output)
        require_full_validation_report(validation)
        if recovery["reason"] == "settled_ingest_failure":
            from recovery.atomic_ingest_rollback import fenced_counts
            expected_probe = {
                "database_target_sha256": manifest_database_target_sha256(manifest),
                "artifact_run_key_sha256": hashlib.sha256(artifact_run_key.encode()).hexdigest(),
                "attempt_id": guard_attempt,
            }
            if (validation.get("artifact_run_probe") != expected_probe
                    or fenced_counts(validation, source, manifest["run_id"], expected_probe) is None):
                raise ValueError("atomic settlement fence is unavailable or unbound")
        if recovery["reason"] == "settled_ingest_failure":
            # A commit can land between the full snapshot and the later fence.
            # Re-read exactly once; this only runs the read-only validator.
            rows = validation["queries"].get("freshness_generations")
            clean_rows = isinstance(rows, list) and all(
                isinstance(row, dict) and isinstance(row.get("source_key"), str)
                and row["source_key"] and isinstance(row.get("generation_id"), str)
                and row["generation_id"] for row in rows)
            absent_generation = clean_rows and not any(
                row["source_key"] == source and row["generation_id"] == manifest["run_id"]
                for row in rows)
            if (fenced_counts(validation, source, manifest["run_id"], expected_probe) == (1, 1)
                    and _artifact_run_job_probe_is_exact(validation, expected_matching_jobs=0)
                    and absent_generation):
                from cre_refresh_pipeline import _OWNER_LEASE, require_pipeline_owner
                fresh_commit_lease = _OWNER_LEASE.get()
                require_pipeline_owner(manifest, fresh_commit_lease)
                saved_run_id = manifest["run_id"]
                saved_artifact = dict(artifact_info)
                saved_sha = manifest["collector_git_sha"]
                artifact_path = run_dir / saved_artifact["path"]
                def binding_unchanged():
                    require_pipeline_owner(manifest, fresh_commit_lease)
                    return (git_identity() == (saved_sha, False)
                            and manifest.get("collector_git_sha") == saved_sha
                            and manifest.get("collector_git_dirty") is False
                            and manifest["run_id"] == saved_run_id
                            and manifest_database_target_sha256(manifest) == expected_probe["database_target_sha256"]
                            and manifest["sources"].get(source) is checkpoint
                            and checkpoint.get("artifact") == saved_artifact
                            and checkpoint.get("ingest", {}).get("attempt_id") == guard_attempt
                            and sha256_file(artifact_path) == saved_artifact["sha256"])
                if not binding_unchanged():
                    raise ValueError("commit readback input changed")
                recovery["first_validation_path"] = recovery["validation_path"]
                recovery["first_validation_sha256"] = sha256_file(output)
                retry_output = run_dir / "recovery" / f"{source}-committed-validation.json"
                retry_log = run_dir / "logs" / f"{source}-committed-validation.log"
                recovery["validation_path"] = _relative_to_run(retry_output, run_dir)
                recovery["log"] = _relative_to_run(retry_log, run_dir)
                save_manifest(run_dir, manifest)
                retry_rc = run_command(build_validate_argv(
                    retry_output, env_file, expected_db_target_sha256=expected_probe["database_target_sha256"],
                    expected_artifact_run_key=artifact_run_key, expected_ingest_attempt=guard_attempt,
                    expected_settlement_source=source, expected_settlement_generation=saved_run_id,
                ), retry_log, env=safe_process_env())
                recovery["probe_finished_at"] = utc_now()
                recovery["rc"] = retry_rc
                if retry_rc != 0 or not binding_unchanged():
                    raise ValueError("fresh committed readback failed or changed")
                validation = _load_json(retry_output)
                require_full_validation_report(validation)
                if (validation.get("artifact_run_probe") != expected_probe
                        or fenced_counts(validation, source, saved_run_id, expected_probe) != (1, 1)):
                    raise ValueError("fresh committed readback fence differs")
        probe_manifest = {
            "config": {"sources": [source]},
            "sources": {
                source: {
                    "artifact": checkpoint.get("artifact"),
                }
            },
        }
        if source == "colliers-main":
            from reporting.partial_qualification import (
                colliers_main_held_artifact,
                colliers_main_held_candidate,
            )

            if colliers_main_held_candidate(checkpoint):
                held = colliers_main_held_artifact(artifact_info, manifest["run_id"])
                reproof = _manifest_checkpoint_artifact_valid(run_dir, manifest, source)
                gate = checkpoint.get("gate") or {}
                if (
                    held is None or reproof is None or reproof[1].get("colliers_main_held") != held
                    or gate.get("baseline_update_safe") is not False
                    or gate.get("mark_missing_safe") is not False
                ):
                    raise ValueError("Colliers Main held artifact proof changed")
                probe_manifest["run_id"] = manifest["run_id"]
                probe_manifest["sources"][source]["gate"] = gate
        if source == "daum-commercial" and current_inventory.is_verified_subset(manifest["config"], source):
            from cre_daum_current_inventory import ingest_subset_context

            claims_args = subset_ingest_arguments(run_dir, manifest, source)
            attempt = checkpoint["ingest"]["attempt_id"]
            if attempt != checkpoint["subset_ingest_attempt_id"]:
                raise ValueError("DAUM recovery attempt changed")
            code_sha, dirty = git_identity()
            if code_sha != manifest["collector_git_sha"] or dirty:
                raise ValueError("DAUM recovery code identity changed")
            context = ingest_subset_context(
                run_dir / artifact_info["path"], _load_json(Path(claims_args[1])),
                current_code_sha=code_sha, current_git_dirty=dirty,
                expected_database_target_sha256=manifest_database_target_sha256(manifest),
                attempt_id=attempt,
            )
            binding = context["binding"]
            if (binding != checkpoint["gate"]["current_inventory_proof"]
                    or binding["generation_id"] != manifest["run_id"]
                    or binding["artifact_sha256"] != artifact_info["sha256"]):
                raise ValueError("DAUM recovery binding changed")
            probe_manifest["config"] = {**manifest["config"], "sources": [source]}
            probe_manifest["sources"][source] = {"artifact": artifact_info, "gate": checkpoint["gate"]}
        if essex_positive_candidate(manifest, source):
            validation["essex_positive_readback"] = essex_positive_readback(run_dir, manifest, env_file)
            atomic_write_json(output, validation)
            probe_manifest = {**manifest, "config": {**manifest["config"], "sources": [source]},
                              "sources": {source: dict(checkpoint)}}
        if jll_partial_candidate(manifest, source):
            validation["jll_partial_readback"] = jll_partial_readback(run_dir, manifest, env_file)
            atomic_write_json(output, validation)
            probe_manifest["sources"][source] = dict(checkpoint)
        if franklin_partial_candidate(manifest, source):
            validation["franklin_partial_readback"] = franklin_partial_readback(run_dir, manifest, env_file)
            atomic_write_json(output, validation)
            probe_manifest["sources"][source] = dict(checkpoint)
        if (checkpoint.get("ingest") or {}).get("interra_identity_binding") and _artifact_run_job_probe_is_exact(
            validation, expected_matching_jobs=1
        ):
            from interra.checkpoint import run_readback

            validation["interra_identity_readback"] = run_readback(run_dir, manifest, env_file)
            atomic_write_json(run_dir / recovery["validation_path"], validation)
            probe_manifest = {**manifest, "sources": {source: dict(checkpoint)}}
        if (checkpoint.get("ingest") or {}).get("buildout_partial_attempt") and _artifact_run_job_probe_is_exact(
            validation, expected_matching_jobs=1
        ):
            record_buildout_observation(run_dir, manifest, source, env_file)
            proof = checkpoint["ingest"].get("buildout_partial_readback")
            if proof is not None:
                validation["buildout_partition_readbacks"] = {source: proof}
                atomic_write_json(run_dir / recovery["validation_path"], validation)
            probe_manifest = {**manifest, "sources": {source: dict(checkpoint)}}
        # Preserve the full admission map for proof, but reconcile only this
        # attempted transaction. Peers may still be collecting.
        readback = verify_validation_readback(
            run_dir,
            probe_manifest,
            validation,
            persist_manifest=False,
            sources=(source,),
        )
        if fresh_commit_lease is not None:
            require_pipeline_owner(manifest, fresh_commit_lease)
    except Exception as exc:
        checkpoint["state"] = "ingest_recovery_required"
        recovery["readback_error"] = str(exc)
        save_manifest(run_dir, manifest)
        raise GlobalStageError(
            f"interrupted ingest readback is invalid for {source}; "
            "manual recovery is required before replay"
        ) from exc
    checkpoint["readback"] = probe_manifest["sources"][source].get("readback")
    committed_job_exact = _artifact_run_job_probe_is_exact(
        validation,
        expected_matching_jobs=1,
    )
    recovery["artifact_run_job_match_ok"] = committed_job_exact
    recovery["readback_ok"] = readback["ok"] and committed_job_exact
    if (recovery["readback_ok"] and (checkpoint.get("ingest") or {}).get("buildout_observation")
            and not checkpoint["ingest"].get("buildout_partial_attempt")):
        try:
            checkpoint["ingest"]["buildout_observation_readback"] = buildout_observation_readback(
                run_dir, manifest, source, env_file)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            checkpoint["state"] = "ingest_recovery_required"
            recovery["readback_ok"] = False
            recovery["reason"] = "buildout_observation_readback_failed"
            save_manifest(run_dir, manifest)
            raise GlobalStageError("interrupted Buildout observation requires exact readback") from exc
    if recovery["reason"] == "settled_ingest_failure" and recovery["readback_ok"]:
        settled_counts = fenced_counts(validation, source, manifest["run_id"], expected_probe)
        allowed_counts = {(1, 1), (1, 0)} if essex_positive_candidate(manifest, source) else {(1, 1)}
    else:
        settled_counts, allowed_counts = None, {None}
    if settled_counts not in allowed_counts:
        checkpoint["state"] = "ingest_recovery_required"
        recovery["readback_ok"] = False
        save_manifest(run_dir, manifest)
        raise GlobalStageError("committed ingest and settlement fence disagree")
    if not recovery["readback_ok"] and (jll_partial_candidate(manifest, source)
                                            or franklin_partial_candidate(manifest, source)
                                            or (essex_positive_candidate(manifest, source)
                                                and recovery["reason"] != "settled_ingest_failure")
                                            or ((any((checkpoint.get("ingest") or {}).get(key) for key in
                                                     ("interra_identity_binding", "buildout_partial_attempt")))
                                                and recovery["reason"] != "settled_ingest_failure")):
        # The ordinary generation report omits deleted parents. Its absence
        # cannot establish that this partial transaction rolled back.
        checkpoint["state"] = "ingest_recovery_required"
        save_manifest(run_dir, manifest)
        raise GlobalStageError(
            f"{source} partial ingest outcome is not exact; manual reconciliation is required before replay"
        )
    if not recovery["readback_ok"]:
        generation_id, _generation_started = _generation_expectation(
            probe_manifest, artifact_info, source
        )
        queries = validation.get("queries") or {}
        generation_rows = queries.get("freshness_generations")
        if not isinstance(generation_rows, list) or any(
            not isinstance(row, dict) or not isinstance(row.get("source_key"), str)
            or not row["source_key"] or not isinstance(row.get("generation_id"), str)
            or not row["generation_id"] for row in generation_rows
        ):
            checkpoint["state"] = "ingest_recovery_required"
            save_manifest(run_dir, manifest)
            raise GlobalStageError("malformed generation evidence requires reconciliation")
        generation_matches = [
            row
            for row in generation_rows
            if isinstance(row, dict)
            and row.get("source_key") == source
            and row.get("generation_id") == generation_id
        ]
        exact_rollback_job_probe = _artifact_run_job_probe_is_exact(
            validation,
            expected_matching_jobs=0,
        )
        if recovery["reason"] == "settled_ingest_failure":
            exact_rollback_job_probe = (exact_rollback_job_probe
                and fenced_counts(validation, source, manifest["run_id"], expected_probe) == (0, 0))
        if not generation_matches and exact_rollback_job_probe:
            recovery.update(
                {
                    "outcome": "exact_rollback",
                    "replay_safe": True,
                    "artifact_run_key_sha256": hashlib.sha256(
                        artifact_run_key.encode("utf-8")
                    ).hexdigest(),
                    "generation_id": generation_id,
                }
            )
            is_guard_refusal = recovery["reason"] in {"pyramid_historical_guard_refusal", "transwestern_image_guard_refusal"}
            checkpoint["state"] = "ingest_recovery_required" if is_guard_refusal else "dry_run_passed"
            save_manifest(run_dir, manifest)
            raise GlobalStageError(
                f"interrupted ingest fully rolled back for {source}; "
                + ("source refusal requires bound settlement" if is_guard_refusal
                   else "the immutable artifact is safe to replay on reviewed resume")
            )
        checkpoint["state"] = "ingest_recovery_required"
        save_manifest(run_dir, manifest)
        raise GlobalStageError(
            f"interrupted ingest outcome is not exact for {source}; "
            "manual recovery is required before replay"
        )
    checkpoint["state"] = "ingested"
    checkpoint["ingest"]["recovered_from_exact_readback"] = True
    save_manifest(run_dir, manifest)


def _timestamp_second(value: str) -> datetime:
    return parse_iso8601(value, field="timestamp").replace(microsecond=0)


FRESHNESS_EVIDENCE_CONTRACT = {
    "strict_detail": {
        "detail_scopes": {
            "detail_page",
            "inventory_feed",
            "source_native_public_record",
        },
        # JLL's disk cache is admitted only when it was written in this exact
        # refresh generation and after its start boundary; its persisted
        # observation timestamp is therefore still current evidence.
        "cache_dispositions": {
            "live",
            "generation_cache",
            "source_revision_cache",
        },
        "requires_detail": True,
    },
    # Avison Young's property-page proof is intentionally not a claim that
    # every broker contact was refreshed.  Its supplemental team feed may be
    # degraded while the public property detail remains current.
    "property_detail": {
        "detail_scopes": {"detail_page"},
        "cache_dispositions": {"live"},
        "requires_detail": True,
    },
    "authoritative_inventory_feed": {
        "detail_scopes": {"authoritative_inventory_feed"},
        "cache_dispositions": {"live", "generation_cache"},
        "requires_detail": False,
    },
}


def accepted_detail_scopes(evidence_class: str, source: str) -> set[str]:
    """Return evidence scopes admitted for one source, including narrow overrides."""
    contract = FRESHNESS_EVIDENCE_CONTRACT.get(evidence_class)
    if contract is None:
        return set()
    accepted = set(contract["detail_scopes"])
    if source == "colliers-main" and evidence_class == "strict_detail":
        accepted.add("first_party_detail_api")
    return accepted


def _generation_expectation(
    manifest: Mapping[str, Any], artifact: Mapping[str, Any], source: str
) -> tuple[str, datetime]:
    """Return the checkpoint generation identity and its immutable boundary."""
    generation_id = artifact.get("freshness_generation_id") or manifest.get("run_id")
    generation_started_at = artifact.get(
        "freshness_generation_started_at"
    ) or manifest.get("started_at")
    if not isinstance(generation_id, str) or not generation_id:
        raise ValueError(f"{source} is missing its refresh generation id")
    return generation_id, _timestamp_second(generation_started_at)


def _generation_evidence_values(row: Mapping[str, Any], field: str) -> set[str] | None:
    """Parse the validator's JSON aggregate for one generation evidence field."""
    value = row.get(field)
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            # Fixtures and hand-authored validation evidence may provide the
            # scalar form used before cache-disposition aggregation.
            value = [value]
    if not isinstance(value, list):
        return None
    values = {item for item in value if isinstance(item, str) and item}
    return values if len(values) == len(value) and values else None


def foundry_active_peers_readback(run_dir, manifest, env_file):
    from foundry.admission import run_readback

    source = "foundry-commercial"
    checkpoint = manifest["sources"][source]
    arguments = subset_ingest_arguments(run_dir, manifest, source)
    if len(arguments) < 2:
        raise GlobalStageError("Foundry positive readback lacks sealed claims")
    result = run_readback(run_dir / checkpoint["artifact"]["path"], _load_json(Path(arguments[1])),
                          target=manifest_database_target_sha256(manifest),
                          attempt_id=checkpoint["subset_ingest_attempt_id"], env_file=env_file)
    subset_ingest_arguments(run_dir, manifest, source)
    return result


def avison_positive_readback(run_dir, manifest, env_file, *, allow_exact_rollback=False):
    from avison.admission import run_readback

    source = "avison-young"
    checkpoint = manifest["sources"][source]
    arguments = subset_ingest_arguments(run_dir, manifest, source)
    if len(arguments) < 2:
        raise GlobalStageError("Avison positive readback lacks sealed claims")
    result = run_readback(run_dir / checkpoint["artifact"]["path"], _load_json(Path(arguments[1])),
                          target=manifest_database_target_sha256(manifest),
                          attempt_id=checkpoint["subset_ingest_attempt_id"], env_file=env_file,
                          allow_exact_rollback=allow_exact_rollback)
    subset_ingest_arguments(run_dir, manifest, source)
    return result


def nai_post_partial_readback(run_dir, manifest, env_file):
    """Revalidate sealed claims and read the exact post-scoped outcome."""
    from nai_partial.admission import run_readback

    checkpoint = manifest["sources"]["nai-global"]
    arguments = subset_ingest_arguments(run_dir, manifest, "nai-global")
    if len(arguments) < 2:
        raise GlobalStageError("NAI partial readback claims are missing")
    result = run_readback(run_dir / checkpoint["artifact"]["path"], _load_json(Path(arguments[1])),
                          target_sha256=manifest_database_target_sha256(manifest),
                          attempt_id=checkpoint["subset_ingest_attempt_id"], env_file=env_file)
    subset_ingest_arguments(run_dir, manifest, "nai-global")
    return result


def matthews_partial_readback(run_dir, manifest, env_file):
    """Read exact receipt on bound target; caller must own a settled writer."""
    from matthews_partial.checkpoint import _read_private
    from matthews_partial.worker import run_readback

    source = "matthews"
    checkpoint = manifest["sources"][source]
    arguments = subset_ingest_arguments(run_dir, manifest, source)
    if len(arguments) < 2:
        raise GlobalStageError("Matthews partial readback claims are missing")
    claim_path = Path(arguments[1])
    envelope = json.loads(_read_private(claim_path))
    target = manifest_database_target_sha256(manifest)
    value = run_readback(run_dir / checkpoint["artifact"]["path"], envelope,
                         target_sha256=target, attempt_id=checkpoint["subset_ingest_attempt_id"], env_file=env_file)
    subset_ingest_arguments(run_dir, manifest, source)
    return {**value, "artifact_sha256": checkpoint["artifact"]["sha256"],
            "generation_id": manifest["run_id"], "database_target_sha256": target,
            "attempt_id": checkpoint["subset_ingest_attempt_id"],
            "source_held_count": envelope["binding"]["source_held_count"],
            "candidate_count": envelope["binding"]["candidate_count"], "whole_source_coverage": False}


def verified_matthews_partial_rollback(run_dir, manifest):
    """Recheck the settled-owner exact-rollback evidence before peers continue."""
    checkpoint = manifest["sources"]["matthews"]
    recovery, ingest = checkpoint.get("ingest_recovery") or {}, checkpoint.get("ingest") or {}
    relative = "recovery/matthews-partial-validation.json"
    if (checkpoint.get("state") != "settled_ingest_failed"
            or recovery.get("reason") != "settled_matthews_partial_ingest"
            or recovery.get("outcome") != "exact_rollback" or recovery.get("readback_ok") is not True
            or type(ingest.get("rc")) is not int or ingest["rc"] == 0 or not ingest.get("finished_at")
            or type(recovery.get("subprocess_rc")) is not int or recovery["subprocess_rc"] != ingest["rc"]
            or recovery.get("validation_path") != relative):
        return False
    try:
        from matthews_partial.checkpoint import _read_private
        from matthews_partial.worker import context
        raw = _read_private(run_dir / relative)
        if hashlib.sha256(raw).hexdigest() != recovery.get("validation_sha256"):
            return False
        evidence = json.loads(raw)
        if not isinstance(evidence, dict):
            return False
        arguments = subset_ingest_arguments(run_dir, manifest, "matthews")
        claims = _read_private(Path(arguments[1]))
        if hashlib.sha256(claims).hexdigest() != checkpoint["matthews_partial_claims"]["sha256"]:
            return False
        envelope = json.loads(claims)
        code, dirty = git_identity()
        context(run_dir / checkpoint["artifact"]["path"], envelope, code_sha=code, dirty=dirty,
                target_sha256=manifest_database_target_sha256(manifest), attempt_id=checkpoint["subset_ingest_attempt_id"])
        return (all(type(evidence.get(key)) is int and evidence[key] == 0
                    for key in ("occupied_jobs", "matching_jobs", "verified_jobs"))
                and evidence.get("artifact_sha256") == checkpoint["artifact"]["sha256"]
                and evidence.get("generation_id") == manifest["run_id"]
                and evidence.get("database_target_sha256") == manifest_database_target_sha256(manifest)
                and evidence.get("attempt_id") == ingest.get("attempt_id") == checkpoint.get("subset_ingest_attempt_id"))
    except (OSError, KeyError, IndexError, RuntimeError, TypeError, ValueError):
        return False


def franklin_partial_readback(run_dir, manifest, env_file):
    """Revalidate sealed claims and read exact site-card identities and job."""
    from cre_franklin_site_admission import ingest_subset_context, run_readback

    source = "franklin-street"
    checkpoint = manifest["sources"][source]
    arguments = subset_ingest_arguments(run_dir, manifest, source)
    if len(arguments) < 2:
        raise GlobalStageError("Franklin partial readback claims are missing")
    envelope = _load_json(Path(arguments[1]))
    code_sha, dirty = git_identity()
    target = manifest_database_target_sha256(manifest)
    path = run_dir / checkpoint["artifact"]["path"]
    claims = ingest_subset_context(path, envelope, code_sha=code_sha, dirty=dirty,
                                   target_sha256=target, attempt_id=checkpoint["subset_ingest_attempt_id"],
                                   env=safe_process_env())
    return run_readback(path, envelope["manifest"], claims, target_sha256=target,
                        env_file=env_file, process_env=safe_process_env())


def essex_positive_readback(run_dir, manifest, env_file):
    """Revalidate both Essex gates and read only the exact written members."""
    from cre_essex_identity import ingest_positive_context, run_positive_readback

    source = "essex-realty"
    checkpoint = manifest["sources"][source]
    arguments = subset_ingest_arguments(run_dir, manifest, source)
    if len(arguments) < 2:
        raise GlobalStageError("Essex positive readback claims are missing")
    artifact = run_dir / checkpoint["artifact"]["path"]
    envelope = _load_json(Path(arguments[1]))
    code_sha, dirty = git_identity()
    target = manifest_database_target_sha256(manifest)
    claims = ingest_positive_context(artifact, envelope, code_sha=code_sha, dirty=dirty,
                                     target_sha256=target, attempt_id=checkpoint["subset_ingest_attempt_id"])
    return run_positive_readback(artifact, claims, target_sha256=target, env_file=env_file)


def jll_partial_readback(run_dir, manifest, env_file):
    """Revalidate sealed claims and read exact emitted IDs on the bound target."""
    from cre_jll_partial import ingest_subset_context, run_readback

    source = "jll-investor"
    checkpoint = manifest["sources"][source]
    arguments = subset_ingest_arguments(run_dir, manifest, source)
    if len(arguments) < 2:
        raise GlobalStageError("JLL partial readback claims are missing")
    envelope = _load_json(Path(arguments[1]))
    code_sha, dirty = git_identity()
    target = manifest_database_target_sha256(manifest)
    claims = ingest_subset_context(
        run_dir / checkpoint["artifact"]["path"], envelope, current_code_sha=code_sha,
        current_git_dirty=dirty, expected_database_target_sha256=target,
        attempt_id=checkpoint["subset_ingest_attempt_id"])
    return run_readback(run_dir / checkpoint["artifact"]["path"], claims,
                        expected_database_target_sha256=target, env_file=env_file)


def colliers_partial_readback(run_dir, manifest, env_file, *, historical_producer_sha=None):
    from cre_colliers_partial_checkpoint import run_partial_readback

    checkpoint = manifest["sources"]["colliers"]
    arguments = subset_ingest_arguments(run_dir, manifest, "colliers")
    if len(arguments) < 2:
        raise GlobalStageError("Colliers partial readback claims are missing")
    code_sha, dirty = git_identity()
    if dirty:
        raise GlobalStageError("Colliers partial readback code is dirty")
    source_sha = code_sha if historical_producer_sha is None else historical_producer_sha
    result = run_partial_readback(run_dir / checkpoint["artifact"]["path"], _load_json(Path(arguments[1])),
        code_sha=source_sha, target=manifest_database_target_sha256(manifest),
        attempt_id=checkpoint["subset_ingest_attempt_id"], env_file=env_file,
        **({"verifier_sha": code_sha} if historical_producer_sha is not None else {}))
    # Recheck the claim file after the query as well as the source artifact.
    subset_ingest_arguments(run_dir, manifest, "colliers")
    return result


def lyon_partial_readback(run_dir, manifest, env_file):
    from cre_lyon_partial_checkpoint import run_partial_readback

    checkpoint = manifest["sources"]["lyon-stahl"]
    arguments = subset_ingest_arguments(run_dir, manifest, "lyon-stahl")
    if len(arguments) < 2:
        raise GlobalStageError("Lyon partial readback claims are missing")
    code_sha, dirty = git_identity()
    if dirty:
        raise GlobalStageError("Lyon partial readback code is dirty")
    result = run_partial_readback(run_dir / checkpoint["artifact"]["path"], _load_json(Path(arguments[1])),
        code_sha=code_sha, target=manifest_database_target_sha256(manifest),
        attempt_id=checkpoint["subset_ingest_attempt_id"], env_file=env_file)
    subset_ingest_arguments(run_dir, manifest, "lyon-stahl")
    return result


def inventory_coverage_error(rows: list[Any]) -> str | None:
    """Refuse unless every active listing the report covers has a known source."""
    try:
        if len(rows) != len(SOURCE_KEYS) or {row["source_key"] for row in rows} != set(SOURCE_KEYS):
            raise ValueError("fingerprint source coverage is incomplete")
        coverage = {
            (
                int(row["active_row_count"]),
                int(row["classified_row_count"]),
                int(row["unclassified_row_count"]),
            )
            for row in rows
        }
        if len(coverage) != 1:
            raise ValueError("fingerprint coverage totals disagree")
        active_rows, classified_rows, unclassified_rows = coverage.pop()
        if (
            min(active_rows, classified_rows, unclassified_rows) < 0
            or active_rows != classified_rows + unclassified_rows
            or unclassified_rows != 0
            or sum(int(row["row_count"]) for row in rows) != classified_rows
        ):
            raise ValueError("active inventory is not fully classified")
    except (KeyError, TypeError, ValueError):
        return "inventory generation does not cover every active listing"
    return None


def verify_validation_readback(
    run_dir: Path,
    manifest: dict[str, Any],
    validation: Mapping[str, Any],
    *,
    now: datetime | None = None,
    persist_manifest: bool = True,
    sources: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Evaluate generation-exact readback and optionally persist its manifest.

    Recovery probes pass a single-source projection and must disable
    persistence so only the canonical full checkpoint can replace
    ``manifest.json``. Full final validation keeps the default persistence.
    """
    selected = scoped_source_keys(manifest, sources)
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    latest_allowed = current + MAX_FUTURE_CLOCK_SKEW
    queries = validation.get("queries")
    source_policy = load_source_policy()
    generation_rows = (
        queries.get("freshness_generations") if isinstance(queries, dict) else None
    )

    def requires_canonical_generation(source: str) -> bool:
        policy = source_policy[source]
        if policy["inventory_only_namespace"] is None:
            return True
        artifact = manifest["sources"].get(source, {}).get("artifact") or {}
        try:
            return int(artifact.get("staged_unique") or 0) > 0
        except (TypeError, ValueError):
            # Let the per-source readback report the malformed expectation.
            return False

    canonical_sources = [
        source
        for source in selected
        if requires_canonical_generation(source)
    ]
    if canonical_sources and not isinstance(generation_rows, list):
        raise GlobalStageError("validation freshness_generations readback is missing")
    if not isinstance(generation_rows, list):
        generation_rows = []
    inventory_rows = (
        queries.get("inventory_only_index") if isinstance(queries, dict) else None
    )
    if not isinstance(inventory_rows, list):
        raise GlobalStageError("validation inventory_only_index readback is missing")
    inventory_by_source = {
        row.get("source_key"): row
        for row in inventory_rows
        if isinstance(row, dict) and isinstance(row.get("source_key"), str)
    }
    raw_queue_rows = (
        queries.get("enrichment_queue_health") if isinstance(queries, dict) else None
    )
    queue_health_available = isinstance(raw_queue_rows, list)
    queue_by_source = {
        row.get("source_key"): row
        for row in (raw_queue_rows or [])
        if isinstance(row, dict) and isinstance(row.get("source_key"), str)
    }
    raw_fingerprint_rows = (
        queries.get("inventory_generation_fingerprints")
        if isinstance(queries, dict)
        else None
    )
    fingerprint_rows_available = isinstance(raw_fingerprint_rows, list)
    fingerprint_by_source = {
        row.get("source_key"): row
        for row in (raw_fingerprint_rows or [])
        if isinstance(row, dict) and isinstance(row.get("source_key"), str)
    }
    coverage_error = (
        inventory_coverage_error(raw_fingerprint_rows) if fingerprint_rows_available else None
    )
    failures: list[str] = []
    for source in selected:
        checkpoint = manifest["sources"][source]
        artifact = checkpoint.get("artifact") or {}
        if dealflow_shortfall_candidate(manifest, source):
            from source_fields.cbre_dealflow_checkpoint import matches_observation
            observed = validation.get("dealflow_shortfall_readback")
            ok = matches_observation(checkpoint, manifest["run_id"], observed)
            checkpoint["readback"] = {"ok": ok, "kind": "cbre_dealflow_canonical_shortfall_v1",
                                      "whole_source_coverage": False, "observation": observed}
            if not ok:
                failures.append(source)
            continue
        if foundry_active_peers_candidate(manifest, source):
            observed = validation.get("foundry_active_peers_readback") or {}
            binding = (checkpoint.get("gate") or {}).get("current_inventory_proof") or {}
            ok = (observed.get("ok") is True and observed.get("whole_source_coverage") is False
                  and observed.get("artifact_sha256") == artifact.get("sha256") == binding.get("artifact_sha256")
                  and observed.get("generation_id") == binding.get("generation_id")
                  and observed.get("attempt_id") == checkpoint.get("subset_ingest_attempt_id")
                  and observed.get("database_target_sha256") == binding.get("database_target_sha256")
                  and type(observed.get("active_count")) is int and observed["active_count"] >= 0
                  and type(observed.get("database_held_count")) is int and observed["database_held_count"] >= 0
                  and observed["active_count"] + observed["database_held_count"] == binding.get("candidate_count")
                  and type(observed.get("held_count")) is int
                  and observed["held_count"] - observed["database_held_count"] == binding.get("held_count"))
            checkpoint["readback"] = {"ok": ok, "kind": "foundry_existing_active_verified_subset",
                                      "whole_source_coverage": False, "observation": observed}
            if not ok:
                failures.append(source)
            continue
        if avison_positive_candidate(manifest, source):
            from avison.reporting import confirmed_ingest

            observed = validation.get("avison_positive_readback") or {}
            binding = (checkpoint.get("gate") or {}).get("current_inventory_proof") or {}
            ok = (isinstance(observed, dict) and confirmed_ingest(checkpoint, observed)
                  and observed.get("ok") is True and observed.get("whole_source_coverage") is False
                  and observed.get("artifact_sha256") == artifact.get("sha256") == binding.get("artifact_sha256")
                  and observed.get("generation_id") == binding.get("generation_id")
                  and observed.get("attempt_id") == checkpoint.get("subset_ingest_attempt_id")
                  and observed.get("database_target_sha256") == binding.get("database_target_sha256")
                  and type(observed.get("active_count")) is int and observed["active_count"] >= 0
                  and type(observed.get("database_held_count")) is int and observed["database_held_count"] >= 0
                  and observed["active_count"] + observed["database_held_count"] == binding.get("candidate_count")
                  and type(observed.get("held_count")) is int and observed["held_count"] == binding.get("held_count"))
            checkpoint["readback"] = {"ok": ok, "kind": "avison_positive_only_v1",
                                      "whole_source_coverage": False, "observation": observed}
            if not ok:
                failures.append(source)
            continue
        if nai_post_partial_candidate(manifest, source):
            observed = validation.get("nai_post_partial_readback")
            binding = (checkpoint.get("gate") or {}).get("current_inventory_proof") or {}
            ok = (isinstance(observed, dict) and observed.get("ok") is True
                  and observed.get("whole_source_coverage") is False
                  and observed.get("artifact_sha256") == artifact.get("sha256") == binding.get("artifact_sha256")
                  and observed.get("generation_id") == binding.get("generation_id")
                  and observed.get("database_target_sha256") == binding.get("database_target_sha256")
                  and isinstance(checkpoint.get("subset_ingest_attempt_id"), str)
                  and re.fullmatch(r"[0-9a-f]{32}", checkpoint["subset_ingest_attempt_id"]) is not None
                  and observed.get("attempt_id") == checkpoint.get("subset_ingest_attempt_id")
                  and observed.get("partition_sha256") == binding.get("partition_sha256")
                  and observed.get("preimage_sha256") == binding.get("preimage_sha256")
                  and observed.get("children_verified") is True
                  and type(observed.get("staged_count")) is int
                  and observed.get("staged_count") == binding.get("staged_count")
                  and type(observed.get("emitted_count")) is int
                  and observed.get("emitted_count") == binding.get("emitted_count")
                  and type(observed.get("held_count")) is int
                  and observed.get("held_count") == binding.get("held_count")
                  and type(observed.get("new_missing_canonical_count")) is int
                  and 0 <= observed["new_missing_canonical_count"] <= observed["emitted_count"])
            checkpoint["readback"] = {"ok": ok, "kind": "nai_public_post_partial",
                                      "whole_source_coverage": False, "observation": observed}
            if not ok:
                failures.append(source)
            continue
        if lyon_partial_candidate(manifest, source):
            observed = validation.get("lyon_partial_readback")
            binding = (checkpoint.get("gate") or {}).get("current_inventory_proof") or {}
            ok = (isinstance(observed, dict) and observed.get("ok") is True
                  and observed.get("outcome") == "exact_commit"
                  and observed.get("artifact_sha256") == artifact.get("sha256") == binding.get("artifact_sha256")
                  and observed.get("generation_id") == binding.get("generation_id")
                  and observed.get("database_target_sha256") == binding.get("database_target_sha256")
                  and isinstance(checkpoint.get("subset_ingest_attempt_id"), str)
                  and re.fullmatch(r"[0-9a-f]{32}", checkpoint["subset_ingest_attempt_id"]) is not None
                  and observed.get("attempt_id") == checkpoint["subset_ingest_attempt_id"]
                  and observed.get("staged_sha256") == binding.get("staged_sha256")
                  and observed.get("held") == binding.get("held")
                  and observed.get("child_collections_verified") is True
                  and type(observed.get("expected")) is int and observed.get("expected") == binding.get("emitted_count")
                  and type(observed.get("new_missing_canonical_count", 0)) is int
                  and 0 <= observed.get("new_missing_canonical_count", 0) <= observed["expected"])
            checkpoint["readback"] = {"ok": ok, "kind": "lyon_partial_search",
                                      "whole_source_coverage": False, "observation": observed}
            if not ok:
                failures.append(source)
            continue
        if matthews_partial_candidate(manifest, source):
            observed = validation.get("matthews_partial_readback")
            binding = (checkpoint.get("gate") or {}).get("current_inventory_proof") or {}
            ok = (isinstance(observed, dict)
                  and all(type(observed.get(key)) is int and observed[key] == 1
                          for key in ("occupied_jobs", "matching_jobs", "verified_jobs"))
                  and observed.get("artifact_sha256") == artifact.get("sha256") == binding.get("artifact_sha256")
                  and observed.get("generation_id") == binding.get("generation_id") == manifest.get("run_id")
                  and observed.get("database_target_sha256") == binding.get("database_target_sha256")
                  and observed.get("attempt_id") == checkpoint.get("subset_ingest_attempt_id")
                  and observed.get("candidate_count") == binding.get("candidate_count")
                  and observed.get("source_held_count") == binding.get("source_held_count")
                  and observed.get("whole_source_coverage") is False)
            checkpoint["readback"] = {"ok": ok, "kind": "matthews_existing_parent_partial",
                                      "generation_id": binding.get("generation_id"),
                                      "whole_source_coverage": False, "observation": observed}
            if not ok:
                failures.append(source)
            continue
        if franklin_partial_candidate(manifest, source):
            observed = validation.get("franklin_partial_readback")
            binding = (checkpoint.get("gate") or {}).get("current_inventory_proof") or {}
            ok = (isinstance(observed, dict) and observed.get("ok") is True
                  and observed.get("invalid") == []
                  and type(observed.get("matching_jobs")) is int and observed["matching_jobs"] == 1
                  and observed.get("artifact_sha256") == artifact.get("sha256") == binding.get("artifact_sha256")
                  and observed.get("generation_id") == binding.get("generation_id")
                  and observed.get("database_target_sha256") == binding.get("database_target_sha256")
                  and isinstance(checkpoint.get("subset_ingest_attempt_id"), str)
                  and re.fullmatch(r"[0-9a-f]{32}", checkpoint["subset_ingest_attempt_id"]) is not None
                  and observed.get("attempt_id") == checkpoint["subset_ingest_attempt_id"]
                  and observed.get("staged_sha256") == binding.get("staged_sha256")
                  and observed.get("held") == binding.get("held")
                  and type(observed.get("expected")) is int
                  and observed.get("expected") == binding.get("emitted_count"))
            checkpoint["readback"] = {"ok": ok, "kind": "franklin_site_partial",
                                      "generation_id": binding.get("generation_id"),
                                      "expected_staged_unique": binding.get("emitted_count"),
                                      "whole_source_coverage": False, "observation": observed}
            if not ok:
                failures.append(source)
            continue
        if colliers_partial_candidate(manifest, source):
            observed = validation.get("colliers_partial_readback")
            binding = (checkpoint.get("gate") or {}).get("current_inventory_proof") or {}
            ok = (isinstance(observed, dict) and observed.get("ok") is True
                  and observed.get("outcome") == "exact_commit"
                  and observed.get("artifact_sha256") == artifact.get("sha256") == binding.get("artifact_sha256")
                  and observed.get("generation_id") == binding.get("generation_id")
                  and observed.get("database_target_sha256") == binding.get("database_target_sha256")
                  and observed.get("attempt_id") == checkpoint.get("subset_ingest_attempt_id")
                  and observed.get("staged_sha256") == binding.get("staged_sha256")
                  and observed.get("held") == binding.get("held")
                  and observed.get("history_holds") == binding.get("history_holds")
                  and type(observed.get("expected")) is int and observed.get("expected") == binding.get("emitted_count"))
            checkpoint["readback"] = {"ok": ok, "kind": "colliers_partial_window",
                                      "whole_source_coverage": False, "observation": observed}
            if not ok:
                failures.append(source)
            continue
        if essex_positive_candidate(manifest, source):
            from cre_essex_identity import positive_readback_matches

            observed = validation.get("essex_positive_readback")
            ok = positive_readback_matches(checkpoint, manifest["run_id"], observed)
            binding = checkpoint["gate"]["current_inventory_proof"]
            checkpoint["readback"] = {"ok": ok, "kind": "essex_positive_peers", "observation": observed,
                                      "generation_id": binding["generation_id"],
                                      "expected_staged_unique": binding["emitted_count"], "whole_source_coverage": False}
            if not ok:
                failures.append(source)
            continue
        if jll_partial_candidate(manifest, source):
            observed = validation.get("jll_partial_readback")
            binding = (checkpoint.get("gate") or {}).get("current_inventory_proof") or {}
            ok = (isinstance(observed, dict) and observed.get("ok") is True
                  and observed.get("invalid") == []
                  and observed.get("artifact_sha256") == artifact.get("sha256") == binding.get("artifact_sha256")
                  and observed.get("generation_id") == binding.get("generation_id")
                  and observed.get("staged_sha256") == binding.get("staged_sha256")
                  and observed.get("held") == binding.get("held")
                  and type(observed.get("expected")) is int
                  and observed.get("expected") == binding.get("emitted_count"))
            checkpoint["readback"] = {"ok": ok, "kind": "jll_investor_partial",
                                      "generation_id": binding.get("generation_id"),
                                      "expected_staged_unique": binding.get("emitted_count"),
                                      "whole_source_coverage": False, "observation": observed}
            if not ok:
                failures.append(source)
            continue
        interra_proof = None
        interra_partial = False
        buildout_proof = None
        colliers_main_held = None
        try:
            if source == "colliers-main":
                from reporting.partial_qualification import (
                    colliers_main_held_artifact,
                    colliers_main_held_candidate,
                )

                if colliers_main_held_candidate(checkpoint):
                    colliers_main_held = colliers_main_held_artifact(artifact, manifest["run_id"])
                    gate = checkpoint.get("gate") or {}
                    if (colliers_main_held is None or gate.get("mark_missing_safe") is not False
                            or gate.get("baseline_update_safe") is not False):
                        raise ValueError("Colliers Main held artifact or coverage proof differs")
            staged = int(artifact["staged_unique"])
            ingest = checkpoint.get("ingest") or {}
            if ingest.get("buildout_partial_attempt"):
                from reporting.partial_qualification import buildout_observation_held_count, buildout_partition_matches

                held = buildout_observation_held_count(checkpoint, source, manifest["run_id"])
                if held is None or bool(held) != (ingest.get("buildout_partial_readback") is not None):
                    raise ValueError("Buildout observation held count differs")
                if held:
                    buildout_proof = (validation.get("buildout_partition_readbacks") or {}).get(source)
                    if not buildout_partition_matches(checkpoint, source, manifest["run_id"], buildout_proof):
                        raise ValueError("Buildout write partition is unverified")
                    staged = buildout_proof["emitted_count"]
            if (checkpoint.get("ingest") or {}).get("interra_identity_binding"):
                from reporting.partial_qualification import interra_readback_matches

                interra_proof = validation.get("interra_identity_readback")
                if not interra_readback_matches(manifest, interra_proof):
                    raise ValueError("Interra write partition is unverified")
                if interra_proof["held_external_ids"]:
                    staged = interra_proof["emitted_count"]
                    interra_partial = True
            if source == "daum-commercial" and current_inventory.is_verified_subset(manifest["config"], source):
                binding = checkpoint["gate"]["current_inventory_proof"]
                if "target_held" in binding:
                    staged = int(binding["emitted_count"])
            if source == "pyramid-brokerage" and pyramid_subset_candidate(manifest, source):
                binding = checkpoint["gate"]["current_inventory_proof"]
                if binding.get("schema") == "pyramid-incomplete-v2":
                    staged = int(binding["emitted_count"])
        except (KeyError, TypeError, ValueError, ArtifactValidationError):
            checkpoint["readback"] = {
                "ok": False,
                "reason": "malformed artifact readback expectation",
            }
            failures.append(source)
            continue
        policy = source_policy[source]
        evidence_class = policy["evidence_class"]
        expected_inventory_only = int(artifact.get("inventory_only") or 0)
        generation_id = None
        generation_started = None
        observation_cutoff = None
        generation_row = None
        latest_count = 0
        detail_latest_raw = None
        detail_count = None
        reason = None
        readback_boundary = None
        canonical_readback_required = (
            staged > 0 or policy["inventory_only_namespace"] is None
        )
        if not canonical_readback_required:
            try:
                readback_boundary = _timestamp_second(artifact["finished_at"])
            except (KeyError, TypeError, ValueError, ArtifactValidationError):
                checkpoint["readback"] = {
                    "ok": False,
                    "reason": "malformed provisional-namespace readback expectation",
                }
                failures.append(source)
                continue
            if readback_boundary > latest_allowed:
                checkpoint["readback"] = {
                    "ok": False,
                    "reason": (
                        "artifact readback boundary exceeds the 5-minute "
                        "clock-skew allowance"
                    ),
                }
                failures.append(source)
                continue
            ok = True
        else:
            try:
                generation_id, generation_started = _generation_expectation(
                    manifest, artifact, source
                )
                artifact_finished = _timestamp_second(artifact["finished_at"])
            except (TypeError, ValueError, ArtifactValidationError):
                checkpoint["readback"] = {
                    "ok": False,
                    "reason": "malformed generation readback expectation",
                }
                failures.append(source)
                continue
            max_observation_age_hours = artifact.get(
                "max_observation_age_hours", DEFAULT_MAX_OBSERVATION_AGE_HOURS
            )
            if (
                not isinstance(max_observation_age_hours, (int, float))
                or isinstance(max_observation_age_hours, bool)
                or not math.isfinite(float(max_observation_age_hours))
                or float(max_observation_age_hours) <= 0
            ):
                checkpoint["readback"] = {
                    "ok": False,
                    "generation_id": generation_id,
                    "reason": "malformed artifact observation-age SLO",
                }
                failures.append(source)
                continue
            observation_cutoff = artifact_finished - timedelta(
                hours=float(max_observation_age_hours)
            )
            if generation_started > latest_allowed:
                checkpoint["readback"] = {
                    "ok": False,
                    "generation_id": generation_id,
                    "reason": (
                        "generation start exceeds the 5-minute clock-skew allowance"
                    ),
                }
                failures.append(source)
                continue
            candidates = [
                row
                for row in generation_rows
                if isinstance(row, dict)
                and row.get("source_key") == source
                and row.get("generation_id") == generation_id
            ]
            if len(candidates) != 1:
                checkpoint["readback"] = {
                    "ok": False,
                    "generation_id": generation_id,
                    "generation_started_at": generation_started.isoformat(),
                    "reason": "generation must have exactly one persisted evidence row",
                }
                failures.append(source)
                continue
            generation_row = candidates[0]
            contract = FRESHNESS_EVIDENCE_CONTRACT.get(evidence_class)
            if contract is None:
                checkpoint["readback"] = {
                    "ok": False,
                    "generation_id": generation_id,
                    "reason": "unsupported canonical source evidence class",
                }
                failures.append(source)
                continue
            if (
                generation_row.get("evidence_class") != evidence_class
                or generation_row.get("detail_claim") != policy["detail_claim"]
            ):
                checkpoint["readback"] = {
                    "ok": False,
                    "generation_id": generation_id,
                    "reason": "persisted generation evidence does not match source policy",
                }
                failures.append(source)
                continue
            detail_scopes = _generation_evidence_values(generation_row, "detail_scopes")
            accepted_scopes = accepted_detail_scopes(evidence_class, source)
            cache_dispositions = _generation_evidence_values(
                generation_row, "cache_dispositions"
            )
            if detail_scopes is None or not detail_scopes <= accepted_scopes:
                checkpoint["readback"] = {
                    "ok": False,
                    "generation_id": generation_id,
                    "reason": "persisted generation has an unaccepted detail scope",
                }
                failures.append(source)
                continue
            if (
                cache_dispositions is None
                or not cache_dispositions <= contract["cache_dispositions"]
            ):
                checkpoint["readback"] = {
                    "ok": False,
                    "generation_id": generation_id,
                    "reason": "persisted generation has an unaccepted cache disposition",
                }
                failures.append(source)
                continue
            try:
                generation_count = int(generation_row["active"])
                persisted_inventory = int(
                    generation_row["persisted_inventory_observed"]
                )
                earliest_inventory = _timestamp_second(
                    generation_row["earliest_inventory_observed_at"]
                )
                latest_inventory = _timestamp_second(
                    generation_row["latest_inventory_observed_at"]
                )
                if contract["requires_detail"]:
                    persisted_detail = int(generation_row["persisted_detail_observed"])
                    missing_detail = int(
                        generation_row["missing_persisted_detail_proof"]
                    )
                    earliest_detail = _timestamp_second(
                        generation_row["earliest_detail_observed_at"]
                    )
                    latest_detail = _timestamp_second(
                        generation_row["latest_detail_observed_at"]
                    )
                else:
                    persisted_detail = None
                    missing_detail = 0
                    earliest_detail = None
                    latest_detail = None
            except (KeyError, TypeError, ValueError, ArtifactValidationError):
                checkpoint["readback"] = {
                    "ok": False,
                    "generation_id": generation_id,
                    "reason": "malformed generation validation row",
                }
                failures.append(source)
                continue
            observed_timestamps = [earliest_inventory, latest_inventory]
            if earliest_detail is not None and latest_detail is not None:
                observed_timestamps.extend([earliest_detail, latest_detail])
            if any(timestamp > latest_allowed for timestamp in observed_timestamps):
                checkpoint["readback"] = {
                    "ok": False,
                    "generation_id": generation_id,
                    "reason": (
                        "generation readback observation exceeds the 5-minute "
                        "clock-skew allowance"
                    ),
                }
                failures.append(source)
                continue
            ok = (
                generation_count == staged
                and persisted_inventory == staged
                and earliest_inventory >= generation_started
                and earliest_inventory >= observation_cutoff
                and (
                    not contract["requires_detail"]
                    or (
                        persisted_detail == staged
                        and missing_detail == 0
                        and earliest_detail is not None
                        and earliest_detail >= generation_started
                        and earliest_detail >= observation_cutoff
                    )
                )
            )
            if generation_count != staged:
                reason = (
                    f"generation batch {generation_count} != staged unique {staged}"
                )
            elif persisted_inventory != staged:
                reason = (
                    "persisted inventory observations "
                    f"{persisted_inventory} != staged unique {staged}"
                )
            elif earliest_inventory < generation_started:
                reason = "generation inventory observation predates generation start"
            elif earliest_inventory < observation_cutoff:
                reason = (
                    "generation inventory observation exceeds artifact freshness SLO"
                )
            elif contract["requires_detail"] and persisted_detail != staged:
                reason = (
                    "persisted detail observations "
                    f"{persisted_detail} != staged unique {staged}"
                )
            elif contract["requires_detail"] and missing_detail:
                reason = "generation is missing persisted detail proof"
            elif (
                contract["requires_detail"]
                and earliest_detail is not None
                and earliest_detail < generation_started
            ):
                reason = "generation detail observation predates generation start"
            elif (
                contract["requires_detail"]
                and earliest_detail is not None
                and earliest_detail < observation_cutoff
            ):
                reason = "generation detail observation exceeds artifact freshness SLO"
            latest_count = generation_count
            detail_latest_raw = generation_row.get("latest_detail_observed_at")
            detail_count = persisted_detail
            readback_boundary = generation_started
        inventory_readback = inventory_by_source.get(source)
        inventory_ok = True
        inventory_reason = None
        inventory_details: dict[str, Any] = {
            "expected_active": expected_inventory_only,
        }
        if expected_inventory_only or policy["inventory_only_namespace"] is not None:
            if inventory_readback is None:
                inventory_ok = False
                inventory_reason = "inventory-only source-index row is missing"
            else:
                try:
                    active_inventory = int(inventory_readback["active"])
                    latest_inventory_batch = int(
                        inventory_readback["latest_batch_active"]
                    )
                    latest_inventory_at_raw = inventory_readback.get(
                        "latest_enumerated_at"
                    )
                    latest_inventory_at = (
                        _timestamp_second(latest_inventory_at_raw)
                        if latest_inventory_at_raw
                        else None
                    )
                    scope_watermark_raw = inventory_readback.get("scope_watermark_at")
                    scope_watermark = (
                        _timestamp_second(scope_watermark_raw)
                        if scope_watermark_raw
                        else None
                    )
                except (KeyError, TypeError, ValueError, ArtifactValidationError):
                    inventory_ok = False
                    inventory_reason = "malformed inventory-only source-index row"
                else:
                    inventory_details.update(
                        {
                            "active": active_inventory,
                            "latest_batch_active": latest_inventory_batch,
                            "latest_enumerated_at": latest_inventory_at_raw,
                            "scope_watermark_at": scope_watermark_raw,
                            "soft_deleted": inventory_readback.get("soft_deleted"),
                        }
                    )
                    inventory_ok = (
                        active_inventory == expected_inventory_only
                        and latest_inventory_batch == expected_inventory_only
                        and (
                            expected_inventory_only == 0
                            or (
                                latest_inventory_at is not None
                                and latest_inventory_at >= readback_boundary
                            )
                        )
                        and scope_watermark is not None
                        and scope_watermark >= readback_boundary
                        and (
                            latest_inventory_at is None
                            or latest_inventory_at <= latest_allowed
                        )
                        and scope_watermark <= latest_allowed
                    )
                    if active_inventory != expected_inventory_only:
                        inventory_reason = (
                            f"active inventory-only {active_inventory} != "
                            f"expected {expected_inventory_only}"
                        )
                    elif latest_inventory_batch != expected_inventory_only:
                        inventory_reason = (
                            f"latest inventory-only batch {latest_inventory_batch} "
                            f"!= expected {expected_inventory_only}"
                        )
                    elif (
                        latest_inventory_at is not None
                        and latest_inventory_at > latest_allowed
                    ) or (
                        scope_watermark is not None and scope_watermark > latest_allowed
                    ):
                        inventory_reason = (
                            "inventory-only readback observation exceeds "
                            "the 5-minute clock-skew allowance"
                        )
                    elif expected_inventory_only and (
                        latest_inventory_at is None
                        or latest_inventory_at < readback_boundary
                    ):
                        inventory_reason = (
                            "inventory-only latest enumeration predates artifact"
                        )
                    elif scope_watermark is None or scope_watermark < readback_boundary:
                        inventory_reason = (
                            "inventory-only scope watermark predates artifact"
                        )
        inventory_details["ok"] = inventory_ok
        inventory_details["reason"] = inventory_reason
        ok = ok and inventory_ok
        if reason is None and inventory_reason is not None:
            reason = inventory_reason
        inventory_fingerprint = None
        if fingerprint_rows_available:
            fingerprint_row = fingerprint_by_source.get(source)
            try:
                if coverage_error is not None:
                    raise ValueError(coverage_error)
                if fingerprint_row is None:
                    raise ValueError("missing fingerprint row")
                fingerprint_count = int(fingerprint_row["row_count"])
                if fingerprint_count < 0:
                    raise ValueError("negative fingerprint count")
                fingerprint_updated = _timestamp_second(
                    fingerprint_row["max_row_updated_at"]
                )
                fingerprint_observed = _timestamp_second(
                    fingerprint_row["max_observation_at"]
                )
                if (
                    fingerprint_updated > latest_allowed
                    or fingerprint_observed > latest_allowed
                ):
                    raise ValueError("fingerprint clock exceeds skew allowance")
            except (KeyError, TypeError, ValueError, ArtifactValidationError):
                ok = False
                if reason is None:
                    reason = (
                        coverage_error
                        or "inventory generation fingerprint is invalid"
                    )
            else:
                inventory_fingerprint = {
                    "sourceId": source,
                    "rowCount": fingerprint_count,
                    "maxRowUpdatedAt": fingerprint_updated.isoformat(),
                    "maxObservationAt": fingerprint_observed.isoformat(),
                    "publicationStatus": ("partial" if interra_partial or buildout_proof or colliers_main_held
                                          or cushman_partial_candidate(manifest, source) else "complete"),
                }
        checkpoint["readback"] = {
            "ok": ok,
            "generation_id": generation_id,
            "generation_started_at": (
                generation_started.isoformat()
                if generation_started is not None
                else None
            ),
            "observation_cutoff_at": (
                observation_cutoff.isoformat()
                if observation_cutoff is not None
                else None
            ),
            "earliest_inventory_observed_at": (
                generation_row.get("earliest_inventory_observed_at")
                if generation_row is not None
                else None
            ),
            "latest_inventory_observed_at": (
                generation_row.get("latest_inventory_observed_at")
                if generation_row is not None
                else None
            ),
            "latest_inventory_batch_active": latest_count,
            "earliest_detail_observed_at": (
                generation_row.get("earliest_detail_observed_at")
                if generation_row is not None
                else None
            ),
            "latest_detail_observed_at": detail_latest_raw,
            "latest_detail_batch_active": detail_count,
            "evidence_class": evidence_class,
            "detail_scopes": (
                sorted(
                    _generation_evidence_values(generation_row, "detail_scopes") or []
                )
                if generation_row is not None
                else None
            ),
            "cache_dispositions": (
                sorted(
                    _generation_evidence_values(generation_row, "cache_dispositions")
                    or []
                )
                if generation_row is not None
                else None
            ),
            "expected_staged_unique": staged,
            **({"kind": "interra_identity_partial", "whole_source_coverage": False}
               if interra_partial else {}),
            **({"interra_identity_proof": interra_proof} if interra_proof is not None else {}),
            **({"kind": "buildout_identity_partial", "whole_source_coverage": False,
                "buildout_partition_proof": buildout_proof} if buildout_proof is not None else {}),
            **({"colliers_main_held": colliers_main_held, "whole_source_coverage": False}
               if colliers_main_held is not None else {}),
            **({"kind": "cushman_inventory_partial_v1", "whole_source_coverage": False}
               if cushman_partial_candidate(manifest, source) else {}),
            "inventory_only": inventory_details,
            "inventory_fingerprint": inventory_fingerprint,
            "queue_health": (
                queue_by_source.get(source)
                or {
                    "source_key": source,
                    "backlog_count": "0",
                    "retry_count": "0",
                    "dead_letter_count": "0",
                    "deterministic_failure_count": "0",
                    "transient_failure_count": "0",
                    "unclassified_failure_count": "0",
                }
                if queue_health_available
                else None
            ),
            "reason": reason,
        }
        if not ok:
            failures.append(source)
    if persist_manifest:
        save_manifest(run_dir, manifest)
    return {"ok": not failures, "failed_sources": failures}


def run_final_validation(
    run_dir: Path,
    manifest: dict[str, Any],
    env_file: str | None,
    *, sources: Sequence[str] | None = None, evidence_dir: Path | None = None,
    before_path: Path | None = None,
    historical_colliers_producer_sha: str | None = None,
    persist_manifest: bool = True,
    brokerage: str | None = None,
) -> dict[str, Any]:
    """Audit the whole database, or only the brokerage one batch load changed."""
    if ((historical_colliers_producer_sha is not None and (sources != ["colliers"] or persist_manifest))
            or (not persist_manifest and historical_colliers_producer_sha is None)):
        raise ValueError("historical Colliers validation must be read-only and source-scoped")
    output = (evidence_dir or run_dir) / "validation.json"
    log = (run_dir / "logs" / f"{evidence_dir.name}-validation.log") if evidence_dir else run_dir / "logs" / "validation.log"
    output.parent.mkdir(parents=True, exist_ok=True)
    from cre_transwestern_image_outcome import verified_checkpoint as verified_tw_checkpoint
    tw_checkpoint = manifest["sources"].get("transwestern", {})
    tw_ingest = tw_checkpoint.get("ingest") or {}
    tw_required = (tw_checkpoint.get("state") in {
        "ingested", "ingesting", "ingest_recovery_required"
    } or bool(tw_ingest)) and (
        sources is None or "transwestern" in sources
    )
    tw_transition = verified_tw_checkpoint(run_dir, manifest) if tw_required else None
    if tw_required and tw_transition is None:
        raise GlobalStageError("Transwestern image transition evidence is missing or invalid")
    rc = run_command(
        build_validate_argv(
            output,
            env_file,
            expected_db_target_sha256=manifest_database_target_sha256(manifest),
            **({"profile": BROKERAGE_PROFILE, "brokerage": brokerage} if brokerage else {}),
            **({"expected_artifact_run_key": tw_transition["binding"]["artifact_run_key"],
                "transwestern_image_state": True} if tw_required else {}),
        ),
        log,
        env=safe_process_env(),
    )
    if rc != 0:
        raise GlobalStageError(f"final validation failed (rc={rc})")
    make_private_artifact(output)
    result = _load_json(output)
    if brokerage is None and (sources is not None or manifest["config"].get("pipeline") is True):
        from cre_refresh_pipeline import require_pipeline_full_report
        require_pipeline_full_report(result)
    try:
        require_audit_report(result, brokerage)
    except (TypeError, ValueError) as exc:
        raise GlobalStageError("final validation requires a complete report of its own scope") from exc
    before_rel = (manifest.get("preflight") or {}).get("validation_path")
    if before_path is None and not isinstance(before_rel, str):
        raise GlobalStageError("pre-refresh validation snapshot is missing")
    before = _load_json(before_path if before_path is not None else run_dir / before_rel)
    if "validation_profile" in before or "audit_scope" in before:
        try:
            require_checkpoint_preflight_report(
                before, brokerage=brokerage if historical_colliers_producer_sha is None
                else colliers_recovery_scope(before))
        except (TypeError, ValueError) as exc:
            raise GlobalStageError(
                "pre-refresh validation profile is incomplete"
            ) from exc
    from cre_colliers_image_transition import verified_checkpoint
    transition = verified_checkpoint(run_dir, manifest)
    absolute_quality = verify_absolute_validation_quality(result, brokerage=brokerage)
    if (sources is None or "essex-realty" in sources) and essex_positive_candidate(manifest, "essex-realty"):
        result["essex_positive_readback"] = essex_positive_readback(run_dir, manifest, env_file)
        atomic_write_json(output, result)
    if (sources is None or "jll-investor" in sources) and jll_partial_candidate(manifest, "jll-investor"):
        result["jll_partial_readback"] = jll_partial_readback(run_dir, manifest, env_file)
        atomic_write_json(output, result)
    if (sources is None or "cbre-dealflow" in sources) and dealflow_shortfall_candidate(manifest, "cbre-dealflow"):
        from source_fields.cbre_dealflow_checkpoint import run_readback
        result["dealflow_shortfall_readback"] = run_readback(run_dir, manifest, env_file)
        atomic_write_json(output, result)
    if (sources is None or "foundry-commercial" in sources) and foundry_active_peers_candidate(manifest, "foundry-commercial"):
        result["foundry_active_peers_readback"] = foundry_active_peers_readback(run_dir, manifest, env_file)
        atomic_write_json(output, result)
    if (sources is None or "avison-young" in sources) and avison_positive_candidate(manifest, "avison-young"):
        result["avison_positive_readback"] = avison_positive_readback(run_dir, manifest, env_file)
        atomic_write_json(output, result)
    if (sources is None or "nai-global" in sources) and nai_post_partial_candidate(manifest, "nai-global"):
        result["nai_post_partial_readback"] = nai_post_partial_readback(run_dir, manifest, env_file)
        atomic_write_json(output, result)
    if (sources is None or "lyon-stahl" in sources) and lyon_partial_candidate(manifest, "lyon-stahl"):
        result["lyon_partial_readback"] = lyon_partial_readback(run_dir, manifest, env_file)
        atomic_write_json(output, result)
    if (sources is None or "matthews" in sources) and matthews_partial_candidate(manifest, "matthews"):
        result["matthews_partial_readback"] = matthews_partial_readback(run_dir, manifest, env_file)
        atomic_write_json(output, result)
    if (sources is None or "franklin-street" in sources) and franklin_partial_candidate(manifest, "franklin-street"):
        result["franklin_partial_readback"] = franklin_partial_readback(run_dir, manifest, env_file)
        atomic_write_json(output, result)
    if (sources is None or "colliers" in sources) and colliers_partial_candidate(manifest, "colliers"):
        result["colliers_partial_readback"] = colliers_partial_readback(
            run_dir, manifest, env_file, **({"historical_producer_sha": historical_colliers_producer_sha}
                                           if historical_colliers_producer_sha is not None else {}))
        atomic_write_json(output, result)
    if (sources is None or "interra-realty" in sources) and (
        manifest["sources"].get("interra-realty", {}).get("ingest") or {}
    ).get("interra_identity_binding"):
        from interra.checkpoint import run_readback

        result["interra_identity_readback"] = run_readback(run_dir, manifest, env_file)
        atomic_write_json(output, result)
    buildout_proofs = {
        source: checkpoint["ingest"]["buildout_partial_readback"]
        for source, checkpoint in manifest["sources"].items()
        if (sources is None or source in sources)
        and (checkpoint.get("ingest") or {}).get("buildout_partial_readback") is not None
    }
    if buildout_proofs:
        result["buildout_partition_readbacks"] = buildout_proofs
        atomic_write_json(output, result)
    readback = (
        verify_validation_readback(run_dir, manifest, result, **({"persist_manifest": False} if not persist_manifest else {}))
        if sources is None else verify_validation_readback(run_dir, manifest, result, sources=sources,
            **({"persist_manifest": False} if not persist_manifest else {}))
    )
    # The exact source-bound post-write readback proves which Lyon parents were
    # absent from its sealed preimage and inserted with an unknown canonical URL.
    # Apply that count only after the readback succeeds; all other quality
    # comparisons, including the absolute audit, remain unchanged. As with the
    # existing aggregate comparison, unrelated changes by external writers can
    # offset one another; the exact readback separately checks touched parents.
    lyon_allowance = 0
    if readback["ok"] and (sources is None or "lyon-stahl" in sources) and lyon_partial_candidate(manifest, "lyon-stahl"):
        lyon_allowance = result["lyon_partial_readback"].get("new_missing_canonical_count", 0)
    nai_allowance = 0
    if readback["ok"] and (sources is None or "nai-global" in sources) and nai_post_partial_candidate(manifest, "nai-global"):
        nai_allowance = result["nai_post_partial_readback"]["new_missing_canonical_count"]
    quality = compare_validation_quality(
        before, result, image_transition=transition,
        transwestern_image_transition=tw_transition if tw_required else None,
        lyon_new_missing_canonical=lyon_allowance,
        nai_new_missing_canonical=nai_allowance,
        brokerage=brokerage,
    )
    if historical_colliers_producer_sha is not None:
        # The historical baseline predates independent source writes. Preserve
        # the global result, but do not attribute other sources' later changes
        # to this already-committed Colliers window.
        result["colliers_recovery_global_quality_diagnostic"] = quality
        quality = compare_colliers_recovery_quality(before, result)
        result["colliers_recovery_source_quality"] = quality
        atomic_write_json(output, result)
    manifest["validation"] = {
        "path": _relative_to_run(output, run_dir),
        "sha256": sha256_file(output),
        "log": _relative_to_run(log, run_dir),
        **({"audit_brokerage": brokerage} if brokerage else {}),
        "rc": rc,
        "query_execution_ok": result.get("ok") is True,
        "quality_no_regression": quality["ok"],
        "quality_failures": quality["failures"],
        **({"lyon_new_missing_canonical_count": lyon_allowance} if lyon_allowance else {}),
        **({"nai_new_missing_canonical_count": nai_allowance} if nai_allowance else {}),
        "image_transition": quality.get("image_transition"),
        **({"transwestern_image_transition": quality.get("transwestern_image_transition")}
           if tw_required else {}),
        "absolute_quality_ok": absolute_quality["ok"],
        "absolute_quality_failures": absolute_quality["failures"],
        "readback_ok": readback["ok"],
        "failed_readback_sources": readback["failed_sources"],
    }
    if persist_manifest:
        save_manifest(run_dir, manifest)
    # A bounded source generation must not be prevented from refreshing solely
    # by historical, unrelated database defects. The regression comparison and
    # exact per-source readback above remain admission-critical. The absolute
    # audit is retained verbatim in the manifest and is enforced by
    # cre_freshness_certificate.py before any whole-registry freshness claim.
    if result.get("ok") is not True or not quality["ok"] or not readback["ok"]:
        raise GlobalStageError(
            "final validation or per-source freshness readback failed"
        )
    return manifest["validation"]


def _int_value(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _rows_by(
    rows: Any, keys: Sequence[str]
) -> dict[tuple[str, ...], Mapping[str, Any]]:
    if not isinstance(rows, list):
        return {}
    return {
        tuple(str(row.get(key) or "") for key in keys): row
        for row in rows
        if isinstance(row, dict)
    }


# Counts that may not rise between two reports: (family, row identity, counts).
REGRESSION_COUNTS = (
    ("duplicates", ("check_name", "source_key"), ("groups", "rows")),
    ("bad_child_urls", ("check_name",), ("count",)),
    ("primary_child_conflicts", ("child_type",), ("listings",)),
    ("orphans", ("child_type",), ("orphan_rows",)),
    (
        "quality_by_source",
        ("source_key",),
        (
            "bad_source_url",
            "missing_canonical_url",
            "bad_canonical_url",
            "invalid_state",
            "impossible_lat",
            "impossible_lng",
            "sale_price_flags",
            "sale_psf_flags",
            "lease_rate_min_flags",
            "lease_rate_max_flags",
            "cap_rate_flags",
        ),
    ),
)
# Child totals may rise, or fall by at most 30%.
CHILD_COUNTS = ("child_counts", ("source_key", "child_type"), ("count",))


def compare_validation_quality(
    before: Mapping[str, Any], after: Mapping[str, Any], *, image_transition=None,
    transwestern_image_transition=None, lyon_new_missing_canonical=0, nai_new_missing_canonical=0,
    brokerage: str | None = None,
) -> dict[str, Any]:
    """Reject hard regressions, accounting only for verified new Lyon partial parents.

    Naming a brokerage requires both reports to be that brokerage's own audit.
    """
    if type(lyon_new_missing_canonical) is not int or lyon_new_missing_canonical < 0:
        raise ValueError("invalid Lyon new-parent quality allowance")
    if type(nai_new_missing_canonical) is not int or nai_new_missing_canonical < 0:
        raise ValueError("invalid NAI new-parent quality allowance")
    try:
        if "validation_profile" in before or "audit_scope" in before:
            require_checkpoint_preflight_report(before, brokerage=brokerage)
        require_audit_report(after, brokerage)
    except (TypeError, ValueError):
        return {
            "ok": False,
            "failures": ["validation report profile is incomplete or unsuitable"],
        }
    before_queries = (
        before.get("queries") if isinstance(before.get("queries"), dict) else {}
    )
    after_queries = (
        after.get("queries") if isinstance(after.get("queries"), dict) else {}
    )
    policy = load_source_policy()
    failures: list[str] = []
    tw_qualified = False
    if transwestern_image_transition is not None:
        from cre_transwestern_image_outcome import matches_reports, matches_readback, report_image_count
        tw_qualified = (
            matches_reports(transwestern_image_transition, report_image_count(before),
                            report_image_count(after))
            and matches_readback(transwestern_image_transition, after.get("transwestern_image_state"))
        )
        if not tw_qualified:
            failures.append("Transwestern image transition count or image-state readback mismatch")

    for query, keys, fields in REGRESSION_COUNTS:
        old = _rows_by(before_queries.get(query), keys)
        new = _rows_by(after_queries.get(query), keys)
        for identity, row in new.items():
            prior = old.get(identity, {})
            for metric_field in fields:
                if (
                    query == "quality_by_source"
                    and metric_field == "missing_canonical_url"
                    and not _source_requires_canonical_url(policy, identity[0])
                ):
                    continue
                old_value = _int_value(prior.get(metric_field))
                new_value = _int_value(row.get(metric_field))
                allowance = (
                    lyon_new_missing_canonical
                    if query == "quality_by_source" and identity == ("lyon-stahl",)
                    and metric_field == "missing_canonical_url" else
                    nai_new_missing_canonical
                    if query == "quality_by_source" and identity == ("nai-global",)
                    and metric_field == "missing_canonical_url" else 0
                )
                if new_value > old_value + allowance:
                    failures.append(
                        f"{query}/{identity}/{metric_field} increased {old_value}->{new_value}"
                    )

    old_children, new_children = (
        _rows_by(side.get(CHILD_COUNTS[0]), CHILD_COUNTS[1]) for side in (before_queries, after_queries)
    )
    for identity, prior in old_children.items():
        old_count = _int_value(prior.get("count"))
        new_count = _int_value(new_children.get(identity, {}).get("count"))
        if child_count_regressed(old_count, new_count):
            if identity == ("transwestern", "images") and tw_qualified:
                continue
            if identity == ("colliers-main", "images") and image_transition is not None:
                from cre_colliers_image_transition import matches_reports
                if matches_reports(image_transition, old_count, new_count):
                    continue
            failures.append(
                f"child_counts/{identity} fell more than 30%: {old_count}->{new_count}"
            )

    for row in after_queries.get("search_smoke") or []:
        if isinstance(row, dict) and _int_value(row.get("rows")) <= 0:
            failures.append(f"search_smoke/{row.get('smoke')} returned zero rows")
    outcome = {"ok": not failures, "failures": failures}
    if tw_qualified:
        outcome["transwestern_image_transition"] = transwestern_image_transition
    if image_transition is not None:
        from cre_colliers_image_transition import matches_reports
        key = ("colliers-main", "images")
        if matches_reports(image_transition, _int_value(old_children.get(key, {}).get("count")),
                           _int_value(new_children.get(key, {}).get("count"))):
            outcome["image_transition"] = image_transition
    return outcome


def colliers_recovery_scope(before: Mapping[str, Any]) -> str | None:
    """A batch load's before-report holds only Colliers; an older one holds everything."""
    return "colliers" if before.get("validation_profile") == BROKERAGE_PROFILE else None


def compare_colliers_recovery_quality(before: Mapping[str, Any], after: Mapping[str, Any]) -> dict[str, Any]:
    """Compare attributable Colliers measures for an already-settled window.

    The unfiltered comparison is retained separately. Global child/URL and
    search aggregates have no source key, so cannot establish this window's
    effect; the partial write does not modify children or source-index rows.
    """
    fields = ("bad_source_url", "missing_canonical_url", "bad_canonical_url", "invalid_state",
              "impossible_lat", "impossible_lng", "sale_price_flags", "sale_psf_flags",
              "lease_rate_min_flags", "lease_rate_max_flags", "cap_rate_flags")

    def count_valid(value):
        return (type(value) is int and value >= 0) or (
            isinstance(value, str) and re.fullmatch(r"[0-9]+", value) is not None)

    def scoped(report):
        queries = report.get("queries")
        if not isinstance(queries, dict):
            raise ValueError("missing quality queries")
        filtered = dict(queries)
        for name in ("duplicates", "quality_by_source", "child_counts"):
            rows = queries.get(name)
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise ValueError("invalid quality rows")
            filtered[name] = [row for row in rows if row.get("source_key") == "colliers"]
        quality_rows = filtered["quality_by_source"]
        if len(quality_rows) != 1 or any(not count_valid(quality_rows[0].get(key)) for key in fields):
            raise ValueError("Colliers quality row is incomplete")
        duplicates = filtered["duplicates"]
        if (len(duplicates) > 1 or any(row.get("check_name") != "duplicate_source_url_groups"
                or not count_valid(row.get("groups")) or not count_valid(row.get("rows")) for row in duplicates)):
            raise ValueError("Colliers duplicate rows are malformed")
        children = filtered["child_counts"]
        child_types = [row.get("child_type") for row in children]
        if (len(child_types) != 5
                or set(child_types) != {"contacts", "documents", "images", "media", "links"}
                or any(not count_valid(row.get("count")) for row in children)):
            raise ValueError("Colliers child counts are malformed")
        for name in ("bad_child_urls", "primary_child_conflicts", "orphans", "search_smoke"):
            if isinstance(queries.get(name), list):
                filtered[name] = []
        return {**report, "queries": filtered}

    try:
        if "validation_profile" in before or "audit_scope" in before:
            require_checkpoint_preflight_report(before, brokerage=colliers_recovery_scope(before))
        # Only Colliers rows remain, so either verified scope compares with the full audit.
        return compare_validation_quality({"queries": scoped(before)["queries"]}, scoped(after))
    except (AttributeError, TypeError, ValueError):
        return {"ok": False, "failures": ["Colliers recovery quality rows are incomplete or malformed"]}


ABSOLUTE_LISTING_QUALITY_FIELDS = (
    "bad_source_url",
    "missing_canonical_url",
    "bad_canonical_url",
    "invalid_state",
    "impossible_lat",
    "impossible_lng",
    "sale_price_flags",
    "sale_psf_flags",
    "lease_rate_min_flags",
    "lease_rate_max_flags",
    "cap_rate_flags",
)
ABSOLUTE_BAD_CHILD_URL_CHECKS = {
    "document_bad_url",
    "image_bad_url",
    "media_bad_url",
    "link_bad_url",
    "contact_bad_profile_url",
    "contact_bad_avatar_url",
    "contact_bad_vcard_url",
}
ABSOLUTE_ORPHAN_CHILD_TYPES = {"contacts", "documents", "images", "media", "links"}


def _source_requires_canonical_url(policy: Mapping[str, Any], source_key: str) -> bool:
    """Return whether the governed source claims a canonical property page.

    Authoritative inventory feeds can expose a stable, valid source URL without
    exposing a canonical property landing page for every row. Unknown or
    malformed policy entries fail closed by continuing to require one.
    """
    source_policy = policy.get(source_key)
    return not (
        isinstance(source_policy, dict)
        and source_policy.get("canonical_claim") == "authoritative_inventory"
    )


def _absolute_count(
    row: Mapping[str, Any], field: str, context: str, failures: list[str]
) -> int | None:
    """Return a non-negative validation count, rejecting malformed reports."""
    value = row.get(field)
    try:
        count = int(value)
    except (TypeError, ValueError):
        failures.append(f"{context}/{field} is not a non-negative integer: {value!r}")
        return None
    if count < 0:
        failures.append(f"{context}/{field} is negative: {count}")
        return None
    return count


def _absolute_rows(
    queries: Mapping[str, Any], query: str, failures: list[str]
) -> list[Mapping[str, Any]]:
    rows = queries.get(query)
    if not isinstance(rows, list):
        failures.append(f"validation report is missing list query {query}")
        return []
    invalid_rows = sum(not isinstance(row, dict) for row in rows)
    if invalid_rows:
        failures.append(
            f"validation report {query} has {invalid_rows} malformed row(s)"
        )
    return [row for row in rows if isinstance(row, dict)]


def verify_absolute_validation_quality(
    after: Mapping[str, Any], *, brokerage: str | None = None
) -> dict[str, Any]:
    """Reject any known hard CRE data defect in the final validation snapshot.

    This is deliberately absolute rather than a before/after regression check:
    a checkpoint cannot be marked complete while queryable duplicate identities,
    malformed URLs, child integrity defects, invalid geography, or impossible
    economics remain.  Missing coordinates and other source-policy-permitted
    sparse fields are informational and intentionally do not appear here.
    """
    try:
        require_audit_report(after, brokerage)
    except (TypeError, ValueError):
        return {
            "ok": False,
            "failures": ["absolute quality audit requires a full validation report"],
        }
    queries = after.get("queries")
    failures: list[str] = []
    if not isinstance(queries, dict):
        return {
            "ok": False,
            "failures": ["validation report is missing queries object"],
        }

    # The policy loader validates the complete source registry. Authoritative
    # inventory feeds must always retain a valid source URL, but some provider
    # rows expose only a brochure/agreement endpoint rather than a canonical
    # property landing page. Missing canonical URLs are therefore enforced only
    # for sources whose governed claim is `canonical_listing`; malformed
    # canonical URLs remain defects for every source.
    policy = load_source_policy()

    duplicate_rows = _absolute_rows(queries, "duplicates", failures)
    duplicate_checks = {
        row.get("check_name") for row in duplicate_rows if isinstance(row, dict)
    }
    if "duplicate_external_id_groups" not in duplicate_checks:
        failures.append("duplicates is missing duplicate_external_id_groups")
    for row in duplicate_rows:
        check_name = row.get("check_name")
        if check_name not in {
            "duplicate_external_id_groups",
            "duplicate_source_url_groups",
        }:
            failures.append(f"duplicates has unknown check_name: {check_name!r}")
            continue
        context = f"duplicates/{check_name}/{row.get('source_key') or 'all'}"
        for metric_field in ("groups", "rows"):
            count = _absolute_count(row, metric_field, context, failures)
            if count:
                failures.append(f"{context}/{metric_field} is nonzero: {count}")

    bad_child_url_rows = _absolute_rows(queries, "bad_child_urls", failures)
    bad_child_url_checks = {
        row.get("check_name") for row in bad_child_url_rows if isinstance(row, dict)
    }
    missing_bad_child_url_checks = ABSOLUTE_BAD_CHILD_URL_CHECKS - bad_child_url_checks
    if missing_bad_child_url_checks:
        failures.append(
            "bad_child_urls is missing checks: "
            + ", ".join(sorted(missing_bad_child_url_checks))
        )
    for row in bad_child_url_rows:
        identity = row.get("check_name") or "unknown"
        context = f"bad_child_urls/{identity}"
        count = _absolute_count(row, "count", context, failures)
        if count:
            failures.append(f"{context}/count is nonzero: {count}")

    for row in _absolute_rows(queries, "primary_child_conflicts", failures):
        identity = row.get("child_type") or "unknown"
        context = f"primary_child_conflicts/{identity}"
        count = _absolute_count(row, "listings", context, failures)
        if count:
            failures.append(f"{context}/listings is nonzero: {count}")

    # Orphans have no brokerage. Only the full audit can prove their absence.
    if brokerage is None:
        orphan_rows = _absolute_rows(queries, "orphans", failures)
        orphan_child_types = {
            row.get("child_type") for row in orphan_rows if isinstance(row, dict)
        }
        missing_orphan_types = ABSOLUTE_ORPHAN_CHILD_TYPES - orphan_child_types
        if missing_orphan_types:
            failures.append(
                "orphans is missing child types: " + ", ".join(sorted(missing_orphan_types))
            )
        for row in orphan_rows:
            identity = row.get("child_type") or "unknown"
            context = f"orphans/{identity}"
            count = _absolute_count(row, "orphan_rows", context, failures)
            if count:
                failures.append(f"{context}/orphan_rows is nonzero: {count}")

    for row in _absolute_rows(queries, "quality_by_source", failures):
        source_key = row.get("source_key")
        if not isinstance(source_key, str) or not source_key:
            failures.append(f"quality_by_source has invalid source_key: {source_key!r}")
            continue
        for quality_field in ABSOLUTE_LISTING_QUALITY_FIELDS:
            if (
                quality_field == "missing_canonical_url"
                and not _source_requires_canonical_url(policy, source_key)
            ):
                continue
            context = f"quality_by_source/{source_key}"
            count = _absolute_count(row, quality_field, context, failures)
            if count:
                failures.append(f"{context}/{quality_field} is nonzero: {count}")

    return {"ok": not failures, "failures": failures}


def record_scope_from_validation(
    manifest: dict[str, Any], validation: Mapping[str, Any]
) -> None:
    rows = (validation.get("queries") or {}).get("source_counts") or []
    supported = set(manifest["config"]["sources"])
    unsupported = sum(
        _int_value(row.get("active"))
        for row in rows
        if isinstance(row, dict) and row.get("source_key") not in supported
    )
    manifest["scope"]["unsupported_active_rows_before"] = unsupported


def require_lifecycle_schema_contract(
    validation: Mapping[str, Any],
) -> dict[str, Any]:
    """Fail closed unless the read-only snapshot proves migration 016."""
    rows = (validation.get("queries") or {}).get("lifecycle_schema_contract")
    if not isinstance(rows, list):
        raise GlobalStageError(
            "database migration 016 lifecycle contract evidence is missing"
        )

    observed: dict[str, str] = {}
    malformed = False
    for row in rows:
        if not isinstance(row, Mapping):
            malformed = True
            continue
        item = row.get("contract_item")
        status = row.get("status")
        if not isinstance(item, str) or not isinstance(status, str) or item in observed:
            malformed = True
            continue
        observed[item] = status

    expected = set(LIFECYCLE_SCHEMA_CONTRACT_ITEMS)
    failures = sorted(
        (expected - set(observed))
        | {item for item in expected if observed.get(item) != "ok"}
    )
    unexpected = sorted(set(observed) - expected)
    if malformed or failures or unexpected:
        detail = []
        if failures:
            detail.append("missing or invalid: " + ", ".join(failures))
        if unexpected:
            detail.append("unexpected: " + ", ".join(unexpected))
        if malformed:
            detail.append("malformed or duplicate rows")
        raise GlobalStageError(
            "database migration 016 lifecycle contract is incomplete ("
            + "; ".join(detail)
            + ")"
        )
    return {
        "ok": True,
        "contract": "016_cre_listing_lifecycle",
        "items": list(LIFECYCLE_SCHEMA_CONTRACT_ITEMS),
    }


def render_report(manifest: Mapping[str, Any]) -> str:
    lines = [
        "# CRE checkpoint refresh report",
        "",
        f"- Run: `{manifest.get('run_id')}`",
        f"- Status: `{manifest.get('status')}`",
        f"- Started: `{manifest.get('started_at')}`",
        f"- Finished: `{manifest.get('finished_at') or ''}`",
        f"- Collector SHA: `{manifest.get('collector_git_sha')}`",
        f"- Transaction scope: `{(manifest.get('config') or {}).get('transactions')}`",
        "- Write mode: additive only; status activation and mark-missing disabled.",
        (
            "- Scope admission: whole-source coverage."
            if (
                tuple((manifest.get("config") or {}).get("transactions") or ())
                == TRANSACTIONS
                and not (manifest.get("aggregate_gate") or {}).get(
                    "baseline_advisory_holds"
                )
            )
            else (
                "- Scope admission: additive transaction subset only; no whole-source coverage or lifecycle claim."
                if tuple((manifest.get("config") or {}).get("transactions") or ())
                != TRANSACTIONS
                else "- Scope admission: additive verified rows under a retained historical coverage hold; no lifecycle deletion or whole-source freshness claim."
            )
        ),
        "- Readback is source-class-aware: strict detail sources require current admitted detail observation; authoritative inventory feeds follow their explicit replace-or-preserve child contract; scoped sources never make a broader detail or contact freshness claim.",
        "",
        "| Source | State | Flat | Staged | Inventory-only | Detail unavailable | Provisional IDs | Gate | Readback |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | --- | --- |",
    ]
    if (manifest.get("config") or {}).get("automatic_source_evidence"):
        lines.insert(7, "- Private source evidence: " + (
            "paused or incomplete; inspect per-attempt receipts." if manifest.get("automatic_source_evidence_paused") or manifest.get("automatic_source_evidence_status") == "incomplete"
            else "enabled; inspect per-attempt receipts for append and no-artifact outcomes."
        ))
    if (manifest.get("config") or {}).get("source_document_acquisition"):
        lines.insert(8, "- Private document text: " + (
            "selected attempts settled; recorded outcomes may include extraction failures or OCR-needed documents; coverage remains unknown."
            if manifest.get("source_document_acquisition_status") == "settled"
            and manifest.get("source_document_acquisition_paused") is False
            else "incomplete or not started; inspect per-attempt document receipts before any resume."
        ))
        evidence = manifest["config"].get("automatic_source_evidence") or {}
        if evidence.get("document_text_formats"):
            from source_evidence import document_automatic
            lines.insert(9, "- Private document append: " + (
                "pending or unresolved sealed outcomes; exact append reconciliation is required."
                if document_automatic.append_incomplete(manifest)
                else "no pending append among recorded sealed outcomes; see separate acquisition status."
            ))
    sources = manifest.get("sources") or {}
    for source in (manifest.get("config") or {}).get("sources") or []:
        checkpoint = sources.get(source) or {}
        artifact = checkpoint.get("artifact") or {}
        gate = checkpoint.get("gate") or {}
        readback = checkpoint.get("readback") or {}
        lines.append(
            f"| {source} | {checkpoint.get('state', '')} | "
            f"{artifact.get('flat_listings', '')} | {artifact.get('staged_unique', '')} | "
            f"{artifact.get('inventory_only', '')} | "
            f"{artifact.get('detail_unavailable', '')} | "
            f"{artifact.get('provisional_identities', '')} | "
            f"{gate.get('verdict', '')} | "
            f"{'ok' if readback.get('ok') is True else (readback.get('reason') or '')} |"
        )
    aggregate = manifest.get("aggregate_gate") or {}
    validation = manifest.get("validation") or {}
    lines.extend(
        [
            "",
            "## Final gates",
            "",
            f"- Coverage holds: `{aggregate.get('hold_sources', [])}`",
            f"- Validation query execution: `{validation.get('query_execution_ok')}`",
            f"- Validation quality regression check: `{validation.get('quality_no_regression')}`",
            f"- Per-source ingest readback: `{validation.get('readback_ok')}`",
            (
                "- Unsupported active rows outside this run: "
                f"`{(manifest.get('scope') or {}).get('unsupported_active_rows_before')}`"
            ),
            "",
        ]
    )
    if manifest.get("error"):
        lines.extend(["## Error", "", str(manifest["error"]), ""])
    return "\n".join(lines)


def parse_sources(raw: str) -> tuple[str, ...]:
    if raw.strip().lower() == "all":
        return SOURCE_KEYS
    values = tuple(part.strip().lower() for part in raw.split(",") if part.strip())
    unknown = [source for source in values if source not in SOURCE_KEYS]
    if not values or unknown or len(values) != len(set(values)):
        raise ValueError(
            f"invalid source selection; unknown/duplicate values: {unknown or values}"
        )
    return values


def parse_transactions(raw: str) -> tuple[str, ...]:
    normalized = raw.strip().lower()
    if normalized in {"both", "all", "sale,lease"}:
        return TRANSACTIONS
    if normalized in TRANSACTIONS:
        return (normalized,)
    raise ValueError("invalid transaction selection; use sale, lease, or both")


_RUN_ID_PATTERN = re.compile(
    r"(?P<timestamp>\d{4}-\d{2}-\d{2}T\d{6}Z)(?:-[0-9a-f]{12})?\Z"
)


def validate_run_id(value: str) -> str:
    """Return one canonical, path-safe checkpoint generation identifier."""
    match = _RUN_ID_PATTERN.fullmatch(value)
    if match is None:
        raise ValueError(
            "run-id must be a UTC second timestamp with an optional 12-character "
            "lowercase hexadecimal suffix"
        )
    try:
        datetime.strptime(match.group("timestamp"), "%Y-%m-%dT%H%M%SZ").replace(
            tzinfo=timezone.utc
        )
    except ValueError as exc:
        raise ValueError("run-id contains an invalid UTC timestamp") from exc
    return value


def _run_id() -> str:
    """Preserve the standalone checkpoint runner's historical identifier."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H%M%SZ")


def allocate_run_id() -> str:
    """Allocate a collision-resistant fresh identifier for a parent series."""
    return f"{_run_id()}-{secrets.token_hex(6)}"


def create_fresh_run_dir(out_root: Path, *, run_id: str | None = None) -> Path:
    """Atomically create one fresh run directory without following aliases."""
    selected_run_id = validate_run_id(run_id if run_id is not None else _run_id())
    root = out_root.expanduser().resolve()
    run_dir = root / selected_run_id
    try:
        run_dir.mkdir(parents=True, exist_ok=False)
    except FileExistsError as exc:
        raise RefreshError(f"run directory already exists: {run_dir}") from exc
    return run_dir


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--resume", default=None, help="existing run directory or manifest.json"
    )
    parser.add_argument("--run-id", default=None, help=argparse.SUPPRESS)
    parser.add_argument(
        "--series-control-invocation-id", default=None, help=argparse.SUPPRESS
    )
    parser.add_argument(
        "--series-control-child-id", default=None, help=argparse.SUPPRESS
    )
    parser.add_argument(
        "--series-control-work-deadline-ns", type=int, default=None, help=argparse.SUPPRESS
    )
    parser.add_argument("--out-root", default=str(DEFAULT_OUT_ROOT))
    parser.add_argument("--env-file", default=None)
    parser.add_argument("--source-evidence-policy", default=None)
    parser.add_argument("--source-evidence-policy-sha256", default=None)
    parser.add_argument("--source-evidence-env-file", default=None)
    parser.add_argument("--source-evidence-target-sha256", default=None)
    parser.add_argument("--source-evidence-replay-unknown", action="store_true")
    parser.add_argument("--source-document-policy", default=None)
    parser.add_argument("--source-document-policy-sha256", default=None)
    parser.add_argument("--source-document-node", default=None)
    parser.add_argument("--sources", default="all")
    parser.add_argument(
        "--transactions",
        default="both",
        help=(
            "transaction scope: sale, lease, or both (default). A subset run "
            "is additive and proves only the selected transaction scope."
        ),
    )
    parser.add_argument(
        "--admit-foundry-first-seen",
        action="store_true",
        help="add qualified new Foundry listings instead of holding every first sighting; off by default",
    )
    parser.add_argument(
        "--admit-baseline-hold-additively",
        action="store_true",
        help=(
            "for a strict full-transaction artifact only, treat an exact "
            "historical floor/drop hold as an additive admission warning. "
            "Never authorizes mark-missing or whole-source lifecycle coverage."
        ),
    )
    parser.add_argument(
        "--admit-current-inventory-source",
        default=None, action="append", dest="admit_current_inventory_sources",
        help="Exact reviewed source additive current inventory; repeat only with --pipeline; no lifecycle/certificate authority",
    )
    parser.add_argument("--daum-subset-policy", choices=current_inventory.DAUM_SUBSET_POLICIES, default=None)
    parser.add_argument(
        "--admit-daum-verified-subset",
        action="store_true",
        help="Explicit DAUM verified subset with held rows; always partial, never complete-source credit",
    )
    parser.add_argument("--pipeline", action="store_true", help="overlap bounded collection with serial validation/ingest on any supported host")
    parser.add_argument("--pipeline-dispatch-order", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--page-cap", type=int, default=0)
    parser.add_argument("--concurrency", type=int, default=3)
    parser.add_argument(
        "--source-workers",
        type=int,
        default=None,
        help=(
            "collection slots (1 serial, up to 4 native Linux pipeline, 2 macOS/WSL by default). "
            "Provider lanes and coordinator-only checkpoint finalization apply."
        ),
    )
    parser.add_argument(
        "--max-host-cpu-percent",
        type=float,
        default=DEFAULT_MAX_HOST_CPU_PERCENT,
        help=(
            "fail-closed host CPU ceiling (default: "
            f"{DEFAULT_MAX_HOST_CPU_PERCENT:g}%%)"
        ),
    )
    parser.add_argument(
        "--cpu-sustain-seconds",
        type=float,
        default=DEFAULT_CPU_SUSTAIN_SECONDS,
        help=(
            "interrupt after host CPU stays at the ceiling for this long "
            f"(default: {DEFAULT_CPU_SUSTAIN_SECONDS:g}s)"
        ),
    )
    parser.add_argument(
        "--cpu-sample-seconds",
        type=float,
        default=DEFAULT_CPU_SAMPLE_SECONDS,
        help=(f"host CPU sampling interval (default: {DEFAULT_CPU_SAMPLE_SECONDS:g}s)"),
    )
    parser.add_argument(
        "--memory-sustain-seconds", type=float, default=DEFAULT_MEMORY_SUSTAIN_SECONDS
    )
    parser.add_argument(
        "--memory-sample-seconds", type=float, default=DEFAULT_MEMORY_SAMPLE_SECONDS
    )
    parser.add_argument("--attempts-per-source", type=int, default=3)
    parser.add_argument(
        "--_cohort-collect-source",
        default=None,
        help=argparse.SUPPRESS,
    )
    parser.add_argument("--_cohort-run-dir", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--_cohort-output", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--_cohort-attempt-log", default=None, help=argparse.SUPPRESS)
    parser.add_argument(
        "--_cohort-attempt-number",
        type=int,
        default=None,
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--_cohort-generation-started-at",
        default=None,
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--max-resume-age-hours",
        type=float,
        default=DEFAULT_MAX_RESUME_AGE_HOURS,
        help=(
            "reject resumed refresh generations older than this many hours "
            f"(default: {DEFAULT_MAX_RESUME_AGE_HOURS:g})"
        ),
    )
    parser.add_argument(
        "--lock-dir",
        default=None,
        help="must resolve to the canonical shared CRE lock; retained for explicit test injection",
    )
    parser.add_argument("--allow-dirty", action="store_true")
    args = parser.parse_args(argv)
    try:
        args.daum_subset_policy = current_inventory.invocation_subset_policy(
            args.daum_subset_policy, args.admit_daum_verified_subset, args.resume)
    except (OSError, TypeError, ValueError, KeyError) as exc:
        parser.error(f"DAUM subset resume policy unavailable: {exc}")
    try:
        args.source_workers = resolve_source_workers(args.pipeline, args.source_workers)
    except ValueError as exc:
        parser.error(str(exc))
    args.admit_current_inventory_sources = tuple(args.admit_current_inventory_sources or ())
    args.admit_current_inventory_source = (
        args.admit_current_inventory_sources[0]
        if not args.pipeline and len(args.admit_current_inventory_sources) == 1 else None
    )

    if (args.series_control_invocation_id is None) != (
        args.series_control_child_id is None
    ):
        parser.error("series control requires both exact invocation identities")
    if args.series_control_work_deadline_ns is not None and (
        args.series_control_invocation_id is None
        or not args.pipeline
        or args.series_control_work_deadline_ns <= 0
    ):
        parser.error("a monotonic work deadline requires a controlled pipeline invocation")
    if args.series_control_invocation_id is not None:
        from cre_series_control import SeriesControlError, validate_child_invocation

        try:
            validate_child_invocation(args.series_control_invocation_id)
            validate_child_invocation(args.series_control_child_id)
        except SeriesControlError as exc:
            parser.error(str(exc))

    internal_worker_requested = any(
        value is not None
        for value in (
            args._cohort_collect_source,
            args._cohort_run_dir,
            args._cohort_output,
            args._cohort_attempt_log,
            args._cohort_attempt_number,
            args._cohort_generation_started_at,
        )
    )
    if args.series_control_invocation_id is not None and internal_worker_requested:
        parser.error("series control cannot be combined with internal worker arguments")
    if args.run_id is not None and args.resume:
        parser.error("--run-id cannot be combined with --resume")
    if args.run_id is not None and internal_worker_requested:
        parser.error(
            "--run-id cannot be combined with internal cohort worker arguments"
        )
    if args.run_id is not None:
        try:
            validate_run_id(args.run_id)
        except ValueError as exc:
            parser.error(str(exc))

    if args._cohort_collect_source is not None:
        if (
            args._cohort_run_dir is None
            or args._cohort_output is None
            or args._cohort_attempt_log is None
            or args._cohort_attempt_number is None
            or args._cohort_generation_started_at is None
        ):
            parser.error("incomplete internal cohort collection worker arguments")
        try:
            worker_transactions = parse_transactions(args.transactions)
            worker_rc = run_cohort_collection_worker(
                args._cohort_collect_source,
                Path(args._cohort_output),
                run_dir=Path(args._cohort_run_dir),
                attempt_log=Path(args._cohort_attempt_log),
                attempt_number=args._cohort_attempt_number,
                generation_started_at=args._cohort_generation_started_at,
                page_cap=args.page_cap,
                concurrency=args.concurrency,
                transactions=worker_transactions,
                daum_verified_subset=args.admit_daum_verified_subset,
                daum_subset_policy=args.daum_subset_policy,
            )
            if (_provider_cleanup_unknown(args._cohort_collect_source, worker_rc)
                    or (worker_rc == SETTLED_PROVIDER_STOP_EXIT
                        and _supports_provider_pacing_exit(args._cohort_collect_source))):
                return worker_rc
            if (args._cohort_collect_source == "matthews"
                    and worker_rc == COHORT_MATTHEWS_REDIRECT_CLEANUP_UNKNOWN_EXIT):
                return worker_rc
            if (args._cohort_collect_source == "kidder-mathews"
                    and worker_rc in {*COHORT_SETTLED_KIDDER_EXITS.values(), COHORT_KIDDER_CLEANUP_UNKNOWN_EXIT}):
                return worker_rc
            if (args._cohort_collect_source == "avison-young" and worker_rc in
                    (COHORT_SETTLED_AVISON_TERMINAL_404_EXIT, *AVISON_YOUNG_BLOCKED_CODES)):
                return worker_rc
            if (args._cohort_collect_source == "jll"
                    and worker_rc == COHORT_SETTLED_JLL_MAIN_SEARCH_OPERATION_REJECTED_EXIT):
                return worker_rc
            if (
                args._cohort_collect_source == "colliers-main"
                and worker_rc in (COHORT_SETTLED_COLLIERS_BOOTSTRAP_DENIED_EXIT,
                                  COHORT_SETTLED_COLLIERS_RATE_LIMIT_EXIT)
            ):
                return worker_rc
            if (args._cohort_collect_source == "pyramid-brokerage"
                    and worker_rc in COHORT_SETTLED_PYRAMID_DENIED_EXITS.values()):
                return worker_rc
            return 0 if worker_rc == 0 else COHORT_SETTLED_FAILURE_EXIT
        except KeyboardInterrupt as exc:
            if _cleanup_unknown_in_chain(exc):
                raise
            return COHORT_SETTLED_INTERRUPT_EXIT
        except ValueError as exc:
            parser.error(str(exc))

    if args.page_cap < 0 or args.page_cap > 9007199254740991 or not 1 <= args.concurrency <= 6:
        parser.error(
            "page-cap must be a nonnegative safe integer and concurrency must be between 1 and 6"
        )
    # Wider pools are opt-in for supervised calibration. Provider lanes,
    # exclusive sources, and coordinator-only admission still constrain them.
    if not 1 <= args.source_workers <= 4:
        parser.error("source-workers must be between 1 and 4")
    if args.attempts_per_source < 1:
        parser.error("attempts-per-source must be positive")
    if (
        not math.isfinite(args.max_host_cpu_percent)
        or not 0 < args.max_host_cpu_percent < 100
    ):
        parser.error("max-host-cpu-percent must be finite and between 0 and 100")
    if not math.isfinite(args.cpu_sustain_seconds) or args.cpu_sustain_seconds <= 0:
        parser.error("cpu-sustain-seconds must be finite and positive")
    if (
        not math.isfinite(args.cpu_sample_seconds)
        or args.cpu_sample_seconds <= 0
        or args.cpu_sample_seconds > args.cpu_sustain_seconds
    ):
        parser.error(
            "cpu-sample-seconds must be finite, positive, and no greater than "
            "cpu-sustain-seconds"
        )
    try:
        memory_guard_config(args.memory_sustain_seconds, args.memory_sample_seconds)
    except ValueError as exc:
        parser.error(str(exc))
    if not math.isfinite(args.max_resume_age_hours) or args.max_resume_age_hours <= 0:
        parser.error("max-resume-age-hours must be finite and positive")
    try:
        sources = parse_sources(args.sources)
        transactions = parse_transactions(args.transactions)
    except ValueError as exc:
        parser.error(str(exc))
    dispatch_sources = sources
    if args.pipeline_dispatch_order is not None:
        if not args.pipeline or args.resume:
            parser.error("pipeline dispatch order requires a fresh pipeline")
        try:
            dispatch_sources = parse_sources(args.pipeline_dispatch_order)
        except ValueError as exc:
            parser.error(str(exc))
        if len(dispatch_sources) != len(sources) or set(dispatch_sources) != set(sources):
            parser.error("pipeline dispatch order differs from source scope")
    if args.admit_foundry_first_seen and ("foundry-commercial" not in sources or transactions != TRANSACTIONS):
        parser.error("--admit-foundry-first-seen requires foundry-commercial and --transactions both")
    if args.admit_baseline_hold_additively and transactions != TRANSACTIONS:
        parser.error(
            "--admit-baseline-hold-additively is only valid with --transactions both"
        )

    try:
        current_inventory.validate_options(
            args.admit_current_inventory_sources,
            sources,
            transactions,
            pipeline=args.pipeline,
            daum_verified_subset=args.admit_daum_verified_subset,
            daum_subset_policy=args.daum_subset_policy,
            additive_hold=args.admit_baseline_hold_additively,
            allow_dirty=args.allow_dirty,
        )
    except ValueError as exc:
        parser.error(str(exc))
    lock_dir = checkpoint_lock_dir(args.lock_dir)
    database_target = database_target_fingerprint(args.env_file)
    git_sha, git_dirty = git_identity()
    if git_dirty and not args.allow_dirty:
        raise RefreshError("refusing operational refresh from a dirty checkout")
    evidence_options = (args.source_evidence_policy, args.source_evidence_policy_sha256,
                        args.source_evidence_env_file, args.source_evidence_target_sha256)
    automatic_source_evidence = None
    if any(evidence_options):
        if git_dirty:
            raise RefreshError("automatic evidence requires a clean collector checkout")
        from source_evidence.automatic import configuration
        automatic_source_evidence = configuration(*evidence_options, git_sha, sources)
    if args.source_evidence_replay_unknown and (not args.resume or automatic_source_evidence is None):
        raise RefreshError("evidence replay requires an opted-in checkpoint resume")
    source_document_acquisition = None
    document_options = (args.source_document_policy, args.source_document_policy_sha256,
                        args.source_document_node)
    if any(document_options):
        from source_evidence import document_automatic
        try:
            source_document_acquisition = document_automatic.configuration(
                *document_options, automatic_source_evidence, git_sha, sources)
        except (OSError, ValueError) as exc:
            raise RefreshError("source document acquisition configuration refused") from exc
    if args.resume:
        supplied = Path(args.resume).expanduser().resolve()
        manifest_path = (
            supplied if supplied.name == "manifest.json" else supplied / "manifest.json"
        )
        run_dir = manifest_path.parent
        manifest = load_resume_manifest(
            manifest_path,
            git_sha=git_sha,
            sources=sources,
            page_cap=args.page_cap,
            concurrency=args.concurrency,
            source_workers=args.source_workers,
            max_host_cpu_percent=args.max_host_cpu_percent,
            cpu_sustain_seconds=args.cpu_sustain_seconds,
            cpu_sample_seconds=args.cpu_sample_seconds,
            memory_sustain_seconds=args.memory_sustain_seconds,
            memory_sample_seconds=args.memory_sample_seconds,
            transactions=transactions,
            admit_baseline_hold_additively=args.admit_baseline_hold_additively,
            admit_foundry_first_seen=args.admit_foundry_first_seen,
            admit_current_inventory_source=args.admit_current_inventory_source,
            admit_daum_verified_subset=args.admit_daum_verified_subset,
            daum_subset_policy=args.daum_subset_policy,
            pipeline=args.pipeline,
            admit_current_inventory_sources=args.admit_current_inventory_sources
            if args.pipeline
            else (),
            database_target=database_target,
            automatic_source_evidence=automatic_source_evidence,
            source_document_acquisition=source_document_acquisition,
            max_age_hours=args.max_resume_age_hours,
        )
        if source_document_acquisition is not None:
            from source_evidence import document_automatic
            try:
                document_automatic.require_resume(manifest, replay_unknown=args.source_evidence_replay_unknown)
            except ValueError as exc:
                raise RefreshError("source document acquisition requires prior-run reconciliation") from exc
        manifest["status"] = "running"
        manifest["resource_stop"] = None
        manifest["error"] = None
        manifest["finished_at"] = None
    else:
        run_dir = create_fresh_run_dir(Path(args.out_root), run_id=args.run_id)
        manifest = new_manifest(
            run_dir,
            git_sha=git_sha,
            git_dirty=git_dirty,
            sources=sources,
            page_cap=args.page_cap,
            concurrency=args.concurrency,
            source_workers=args.source_workers,
            max_host_cpu_percent=args.max_host_cpu_percent,
            cpu_sustain_seconds=args.cpu_sustain_seconds,
            cpu_sample_seconds=args.cpu_sample_seconds,
            memory_sustain_seconds=args.memory_sustain_seconds,
            memory_sample_seconds=args.memory_sample_seconds,
            transactions=transactions,
            admit_baseline_hold_additively=args.admit_baseline_hold_additively,
            admit_foundry_first_seen=args.admit_foundry_first_seen,
            admit_current_inventory_source=args.admit_current_inventory_source,
            admit_daum_verified_subset=args.admit_daum_verified_subset,
            daum_subset_policy=args.daum_subset_policy,
            pipeline=args.pipeline,
            admit_current_inventory_sources=args.admit_current_inventory_sources
            if args.pipeline
            else (),
            database_target=database_target,
            automatic_source_evidence=automatic_source_evidence,
            source_document_acquisition=source_document_acquisition,
        )
    # Publish the existing durable recovery barrier before any native child can
    # escape an uncatchable coordinator exit. Only this exact held owner may
    # clear it after local settlement, guard quiescence and terminal evidence.
    lock = SharedLock(lock_dir, recovery_required=True, allow_pending_batch_audit=True)
    ownership = ExitStack()
    terminal_evidence_saved = False
    terminal_publication_failed = False
    settlement_unknown = False
    guards_stopped = False
    local_refusal = False
    pre_acquisition_refusal = False
    local_refusal_settled = False
    details = None

    def persist_terminal() -> None:
        nonlocal terminal_evidence_saved, terminal_publication_failed
        terminal_evidence_saved = False
        try:
            save_manifest(run_dir, manifest)
            atomic_write_text(run_dir / "report.md", render_report(manifest))
        except BaseException:
            terminal_publication_failed = True
            raise
        terminal_evidence_saved = True

    cpu_guard = HostCpuGuard(
        log_path=run_dir / "logs" / "host-cpu-guard.jsonl",
        max_percent=args.max_host_cpu_percent,
        sustain_seconds=args.cpu_sustain_seconds,
        sample_seconds=args.cpu_sample_seconds,
        incident_log_path=run_dir / "logs" / "cpu-incidents.jsonl",
    )
    memory_guard = HostMemoryGuard(
        log_path=run_dir / "logs" / "host-memory-guard.jsonl",
        sustain_seconds=args.memory_sustain_seconds,
        sample_seconds=args.memory_sample_seconds,
        context_provider=lambda: dict(cpu_guard.incident_context),
        on_trip=lambda **values: _trip_host_memory_guard(
            **values, context=cpu_guard.incident_context
        ),
    )
    set_cpu_guard_context(
        cpu_guard,
        phase="preflight",
        active_operation="host_cpu_admission",
    )
    _clear_cpu_guard_trip()
    previous_sigterm = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGTERM, checkpoint_sigterm_handler)
    try:
        try:
            ownership.enter_context(lock)
        except LockFlockBusyError as exc:
            # Only synchronizer contention occurs before any lock ownership or work.
            pre_acquisition_refusal = exc.lock_object == "recovery_synchronizer" and not args.resume
            raise
        if args.resume and automatic_source_evidence is not None:
            from source_evidence import automatic
            automatic.prepare_resume(manifest, replay_unknown=args.source_evidence_replay_unknown)
        save_manifest(run_dir, manifest)
        with (
            artifact_compute_scope(run_dir),
            resource_guard_boundary(memory_guard, cpu_guard),
            observe_resource_usage(
                run_dir,
                env=safe_process_env(),
                cpu_sampler=host_cpu_sampler(),
                context_provider=lambda: dict(cpu_guard.incident_context),
            ),
        ):
            if not args.resume:
                capture_runtime_configuration(run_dir)
            memory_pressure = memory_guard.preflight()
            if memory_guard.tripped:
                raise CpuGuardTrip("host memory pressure prevented admission")
            memory_guard.start()
            manifest["preflight"]["host_memory_guard"] = {
                **memory_guard.config(),
                "pressure_level": memory_pressure,
                "log": "logs/host-memory-guard.jsonl",
            }
            if windows_wsl():
                # ResourceUsageSampler is optional and records CPU gaps; CPU
                # diagnostics must never prevent this Windows-owned run.
                manifest["preflight"]["host_cpu_guard"] = {
                    **cpu_guard.config(),
                    "log": "resource-usage.jsonl",
                    "started_at": utc_now(),
                }
                save_manifest(run_dir, manifest)
            else:
                initial_host_cpu_percent = run_cpu_guard_preflight(cpu_guard)
                manifest["preflight"]["host_cpu_guard"] = {
                    **cpu_guard.config(),
                    "log": _relative_to_run(cpu_guard.log_path, run_dir),
                    "initial_host_cpu_percent": round(initial_host_cpu_percent, 2),
                    "started_at": utc_now(),
                }
                save_manifest(run_dir, manifest)
                if initial_host_cpu_percent >= args.max_host_cpu_percent:
                    reason = (
                        "host CPU is already at or above the guarded ceiling; "
                        "refusing to start source work"
                    )
                    _set_cpu_guard_trip(
                        reason,
                        reason_code="host_cpu_start_blocked",
                        telemetry_valid=True,
                        host_cpu_percent=initial_host_cpu_percent,
                        context=cpu_guard.incident_context,
                    )
                    try:
                        cpu_guard._write_record(
                            state="tripped",
                            percent=initial_host_cpu_percent,
                            reason=reason,
                        )
                    except CpuTelemetryError:
                        _set_cpu_guard_trip(
                            reason,
                            reason_code="host_cpu_evidence_failed",
                            telemetry_valid=True,
                            evidence_valid=False,
                            host_cpu_percent=initial_host_cpu_percent,
                            context=cpu_guard.incident_context,
                        )
                    raise CpuGuardTrip(reason)
                cpu_guard.start()
            set_cpu_guard_context(
                cpu_guard,
                phase="healthcheck",
                active_operation="healthcheck",
            )
            health_log = run_dir / "logs" / "healthcheck.log"
            health_rc = None
            if scope_requires_scraping_stack(sources):
                health_rc = run_command(
                    ["bash", str(REPO_ROOT / "scripts/firecrawl-ops/firecrawl_healthcheck.sh")],
                    health_log,
                    env=safe_process_env(),
                )
            manifest["preflight"].update({
                "healthcheck_rc": health_rc,
                "healthcheck_log": _relative_to_run(health_log, run_dir) if health_rc is not None else None,
                "shared_lock": str(lock_dir),
                "scraping_stack": stack_receipt(sources, health_rc),
            })
            save_manifest(run_dir, manifest)
            if health_rc not in (None, 0):
                # Only an ordinary, settled health-script refusal is source-local.
                # Signals, unexpected exits, resource trips and cleanup uncertainty
                # retain their existing global failure path.
                if health_rc == 1 and not args.resume and not args.pipeline and len(sources) == 1:
                    lock._require_authority()
                    manifest.update(status="failed", resource_stop=None,
                                    error="Firecrawl unavailable before collection", finished_at=utc_now())
                    persist_terminal()
                    local_refusal = True
                    return STACK_UNAVAILABLE_SETTLED_EXIT
                if health_rc != 1 or DIRECT_HTTP_SOURCES.isdisjoint(sources):
                    raise GlobalStageError(f"Firecrawl healthcheck failed (rc={health_rc})")

            set_cpu_guard_context(
                cpu_guard,
                phase="pre_validation",
                active_operation="pre_validation",
            )
            from recovery.batch_audit import settle_stopped_batch
            settle_stopped_batch(run_dir, manifest, args.env_file, lock._require_authority)
            pre_validation = run_dir / "pre-validation.json"
            pre_validation_log = run_dir / "logs" / "pre-validation.log"
            recorded_pre_hash = manifest["preflight"].get("validation_sha256")
            if recorded_pre_hash:
                if (
                    not pre_validation.is_file()
                    or sha256_file(pre_validation) != recorded_pre_hash
                ):
                    raise GlobalStageError("pre-refresh validation snapshot changed")
                pre_result = _load_json(pre_validation)
            else:
                pre_rc = run_command(
                    build_validate_argv(
                        pre_validation,
                        args.env_file,
                        expected_db_target_sha256=(
                            manifest_database_target_sha256(manifest)
                        ),
                        profile=CHECKPOINT_PREFLIGHT_PROFILE,
                    ),
                    pre_validation_log,
                    env=safe_process_env(),
                )
                if pre_rc != 0:
                    raise GlobalStageError(
                        f"pre-refresh validation failed (rc={pre_rc})"
                    )
                pre_result = _load_json(pre_validation)
                manifest["preflight"].update(
                    {
                        "validation_rc": pre_rc,
                        "validation_path": _relative_to_run(pre_validation, run_dir),
                        "validation_log": _relative_to_run(pre_validation_log, run_dir),
                        "validation_sha256": sha256_file(pre_validation),
                    }
                )
            try:
                profile = require_checkpoint_preflight_report(
                    pre_result,
                    expected_profile=None
                    if recorded_pre_hash
                    else CHECKPOINT_PREFLIGHT_PROFILE,
                )
            except (TypeError, ValueError) as exc:
                raise GlobalStageError(
                    "pre-refresh validation profile is incomplete"
                ) from exc
            manifest["preflight"]["validation_profile"] = profile
            manifest["preflight"]["validation_audit_scope"] = VALIDATION_AUDIT_SCOPES[
                profile
            ]
            manifest["preflight"]["lifecycle_schema_contract"] = (
                require_lifecycle_schema_contract(pre_result)
            )
            record_scope_from_validation(manifest, pre_result)
            save_manifest(run_dir, manifest)

            set_cpu_guard_context(
                cpu_guard,
                phase="collect",
                source=sources[0] if len(sources) == 1 else None,
                active_operation="source_collection_preflight",
            )
            if args.resume:
                from cre_partial_page_custody import reconcile
                lock._require_authority()
                for partial_source in PARTIAL_PAGE_SOURCES:
                    reconcile(run_dir, manifest, partial_source)
                save_manifest(run_dir, manifest)
                lock._require_authority()
            if args.resume and automatic_source_evidence is not None and not args.pipeline:
                from source_evidence import automatic
                lock._require_authority()
                if git_identity() != (manifest["collector_git_sha"], False):
                    manifest["automatic_source_evidence_paused"] = True
                    manifest["automatic_source_evidence_status"] = "incomplete"
                    save_manifest(run_dir, manifest)
                else:
                    automatic.recover_unsealed(run_dir, manifest, save_manifest,
                                               make_private=make_private_artifact)
                lock._require_authority()
            pump_source_evidence(run_dir, manifest)
            if source_document_acquisition is not None:
                from source_evidence import document_automatic
                # An explicit DB replay can reconcile a prior sealed document
                # even when acquisition is incomplete. It cannot authorize a
                # new fetch or collector pass until that uncertainty is gone.
                try:
                    document_automatic.require_resume(manifest)
                except ValueError as exc:
                    raise RefreshError("document reconciliation remains incomplete after evidence replay") from exc
            if args.pipeline:
                set_cpu_guard_context(cpu_guard, phase="pipeline", active_operation="bounded_pipeline_manual_reconciliation")
                if args.pipeline_dispatch_order is not None:
                    manifest["pipeline_dispatch_order"] = list(dispatch_sources)
                    save_manifest(run_dir, manifest)
                source_failures = run_bounded_pipeline(
                    run_dir, manifest, dispatch_sources,
                    page_cap=args.page_cap, concurrency=args.concurrency,
                    attempts_this_run=args.attempts_per_source, env_file=args.env_file,
                    source_workers=args.source_workers,
                    collection_limit=collection_limit(args.source_workers, cpu_guard, memory_guard),
                    owner_check=lock._require_authority,
                    **({"work_deadline_ns": args.series_control_work_deadline_ns}
                       if args.series_control_work_deadline_ns is not None else {}),
                    initial_before=initial_preflight_binding(
                        run_dir, manifest, fresh=not bool(recorded_pre_hash),
                        resumed=bool(args.resume), owner_check=lock._require_authority,
                    ),
                )
                if source_document_acquisition is not None:
                    set_cpu_guard_context(cpu_guard, phase="source_documents", active_operation="private_document_acquisition")
                    pump_source_documents(run_dir, manifest, owner_check=lock._require_authority)
                if source_failures:
                    raise RefreshError("pipeline source checkpoints remain incomplete: " + ", ".join(source_failures))
            else:
                source_failures = prepare_sources_cohort(
                    run_dir,
                    manifest,
                    sources,
                    page_cap=args.page_cap,
                    concurrency=args.concurrency,
                    attempts_this_run=args.attempts_per_source,
                    env_file=args.env_file,
                    source_workers=args.source_workers,
                )
                if source_document_acquisition is not None:
                    set_cpu_guard_context(cpu_guard, phase="source_documents", active_operation="private_document_acquisition")
                    pump_source_documents(run_dir, manifest, owner_check=lock._require_authority)
                if source_failures:
                    raise RefreshError(
                        "source checkpoints remain incomplete: "
                        + ", ".join(source_failures)
                    )
                set_cpu_guard_context(
                    cpu_guard,
                    phase="aggregate_gate",
                    active_operation="aggregate_gate",
                )
                run_serial_aggregate_gate(run_dir, manifest, args.env_file, owner_check=lock._require_authority)
                set_cpu_guard_context(
                    cpu_guard,
                    phase="ingest",
                    active_operation="serial_additive_ingest",
                )
                serial_holds = ingest_admitted_sources(
                    run_dir, manifest, args.env_file, owner_check=lock._require_authority
                )
                set_cpu_guard_context(
                    cpu_guard,
                    phase="readback",
                    active_operation="generation_exact_readback",
                )
                validate_serial_sources(run_dir, manifest, args.env_file, sources, serial_holds)
            quiesce_resource_guards(memory_guard, cpu_guard)
            manifest["status"] = (
                "additive_scope_complete_current_inventory"
                if manifest["config"].get("current_inventory_admission") or manifest["config"].get("current_inventory_admissions")
                else (
                    "selected_transaction_scope_complete"
                    if transactions != TRANSACTIONS
                    else (
                        "additive_scope_complete_coverage_hold"
                        if (manifest.get("aggregate_gate") or {}).get(
                            "baseline_advisory_holds"
                        )
                        else "supported_scope_complete"
                    )
                )
            )
            from reporting.partial_qualification import (
                buildout_partial_child,
                colliers_main_held_summary,
                interra_partial_child,
            )

            if (interra_partial_child(manifest)
                    or colliers_main_held_summary(manifest["sources"].get("colliers-main", {}), manifest["run_id"])
                    or any(buildout_partial_child(manifest, source) for source in manifest["config"]["sources"])
                    or any(verified_subset_candidate(manifest, source) for source in manifest["config"]["sources"])):
                manifest["status"] = current_inventory.DAUM_SUBSET_STATUS
                manifest["scope"].update(kind="collector_registry_verified_subset", whole_source_coverage=False)
            manifest["finished_at"] = utc_now()
            manifest["resource_stop"] = None
            manifest["error"] = None
            evidence_incomplete = bool(manifest.get("automatic_source_evidence_paused")) or bool(
                automatic_source_evidence and any(
                    ((attempt.get("source_evidence") or {}).get("state") != "appended"
                     or (source in automatic_source_evidence.get("native_source_formats", {}) and
                         ((attempt.get("native_source_evidence") or {}).get("state") != "settled"
                          or any(page.get("state") != "appended" for page in
                                 (attempt.get("native_source_evidence") or {}).get("pages", [])))))
                    for source, checkpoint in manifest["sources"].items()
                    if source in automatic_source_evidence["source_keys"]
                    for attempt in checkpoint.get("attempts", [])
                )
            )
            if source_document_acquisition is not None:
                evidence_incomplete = evidence_incomplete or document_automatic.append_incomplete(manifest)
            if automatic_source_evidence is not None:
                manifest["automatic_source_evidence_status"] = "incomplete" if evidence_incomplete else "settled"
            documents_incomplete = bool(source_document_acquisition and (
                manifest.get("source_document_acquisition_paused")
                or manifest.get("source_document_acquisition_status") != "settled"
                or document_automatic.append_incomplete(manifest)))
            persist_terminal()
            print(run_dir)
            return 1 if evidence_incomplete or documents_incomplete else 0
    except CpuGuardTrip as exc:
        if not lock.held:
            raise
        settlement_unknown = _cleanup_unknown_in_chain(exc)
        details = _peek_cpu_guard_trip_details()
        if details is None:
            details = CpuGuardTripDetails(
                reason_code="host_cpu_telemetry_failed",
                reason=str(exc),
                telemetry_valid=False,
                evidence_valid=False,
                host_cpu_percent=None,
                occurred_at=utc_now(),
                context=dict(cpu_guard.incident_context),
            )
        manifest["status"] = "resource_guard_interrupted"
        manifest["resource_stop"] = resource_stop_record(manifest, details)
        manifest["error"] = (
            "host memory pressure guard stopped the checkpoint run"
            if details.reason_code.startswith("host_memory_")
            else "host CPU guard stopped the checkpoint run"
        )
        manifest["finished_at"] = utc_now()
        persist_terminal()
        return 75
    except KeyboardInterrupt as exc:
        if not lock.held:
            raise
        settlement_unknown = _cleanup_unknown_in_chain(exc)
        manifest["status"] = "interrupted"
        manifest["resource_stop"] = None
        manifest["error"] = "operator interruption"
        manifest["finished_at"] = utc_now()
        persist_terminal()
        return 130
    except DaumAllTargetHeld as exc:
        if not lock.held:
            raise
        from daum.serial_hold import binding as serial_daum_hold_binding
        try:
            if _cleanup_unknown_in_chain(exc):
                raise GlobalStageError("DAUM serial all-held process settlement is unknown")
            lock._require_authority()
            held_binding = serial_daum_hold_binding(run_dir, manifest)
            lock._require_authority()
        except (OSError, ValueError, TypeError, KeyError, RuntimeError) as error:
            manifest["status"] = "failed"
            manifest["error"] = "DAUM serial all-held evidence could not be verified"
            manifest["finished_at"] = utc_now()
            persist_terminal()
            raise GlobalStageError("DAUM serial all-held evidence could not be verified") from error
        checkpoint = manifest["sources"]["daum-commercial"]
        checkpoint.update(state="gate_blocked", partial_probe_hold="all_emitted_target_held",
                          serial_all_held=held_binding)
        manifest["status"] = "failed"
        manifest["resource_stop"] = None
        manifest["error"] = "all emitted DAUM observations held by target checks"
        manifest["finished_at"] = utc_now()
        persist_terminal()
        local_refusal = True
        return DAUM_ALL_HELD_SETTLED_EXIT
    except SourceGuardRefusal as exc:
        if not lock.held:
            raise
        lock._require_authority()
        manifest["status"] = "failed"
        manifest["resource_stop"] = None
        manifest["error"] = f"{type(exc).__name__}: {str(exc)[:500]}"
        manifest["finished_at"] = utc_now()
        persist_terminal()
        local_refusal = True
        return PYRAMID_GUARD_SETTLED_EXIT
    except Exception as exc:
        if not lock.held:
            raise
        settlement_unknown = _cleanup_unknown_in_chain(exc)
        manifest["status"] = "failed"
        manifest["resource_stop"] = None
        manifest["error"] = f"{type(exc).__name__}: {str(exc)[:500]}"
        manifest["finished_at"] = utc_now()
        persist_terminal()
        raise
    finally:
        try:
            memory_guard.stop()
            cpu_guard.stop()
            details = _peek_cpu_guard_trip_details()
            guards_stopped = all(
                guard.thread is None or not guard.thread.is_alive()
                for guard in (memory_guard, cpu_guard)
            )
            settlement_unknown |= _cleanup_unknown_in_chain(sys.exception())
            _clear_cpu_guard_trip(reset_signals=False)
            signal.signal(signal.SIGTERM, previous_sigterm)
            if lock.held:
                save_report(run_dir)
            from interra.checkpoint import write_outcome_unresolved
            from source_fields.buildout_checkpoint_partition import write_outcome_unresolved as buildout_outcome_unresolved

            if (
                lock.held
                and terminal_evidence_saved
                and not terminal_publication_failed
                and guards_stopped
                and not settlement_unknown
                and not serial_write_outcome_unknown(manifest)
                and not (manifest.get("pipeline") or {}).get("commit_outcome_unknown", False)
                and not (manifest.get("pipeline") or {}).get("cursor_recovery_outcome_unknown", False)
                and not write_outcome_unresolved(run_dir, manifest)
                and not buildout_outcome_unresolved(run_dir, manifest)
                and (details is None or details.owned_processes_reaped)
            ):
                lock.clear_recovery_requirement()
                local_refusal_settled = details is None
        finally:
            # This runs even if final evidence, guard teardown or fence clearing
            # fails. A still-armed authority/lease is preserved by SharedLock.
            ownership.__exit__(*sys.exc_info())
            if args.series_control_invocation_id is not None:
                from cre_series_control import publish_checkpoint_settlement

                publish_checkpoint_settlement(
                    run_dir,
                    args.series_control_invocation_id,
                    manifest,
                    child_invocation_id=args.series_control_child_id,
                    guards_stopped=guards_stopped,
                    nested_cleanup_confirmed=(
                        not settlement_unknown
                        and not serial_write_outcome_unknown(manifest)
                        and not _cleanup_unknown_in_chain(sys.exception())
                        and (details is None or details.owned_processes_reaped)
                    ),
                    terminal_evidence_saved=terminal_evidence_saved
                    and not terminal_publication_failed,
                    pre_acquisition_refusal=pre_acquisition_refusal,
                )
            if local_refusal and not local_refusal_settled and sys.exception() is None:
                raise GlobalStageError("source refusal local settlement is unknown")


if __name__ == "__main__":
    raise SystemExit(main())
