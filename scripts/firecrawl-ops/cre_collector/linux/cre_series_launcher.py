#!/usr/bin/env python3
"""Admit one foreground CRE checkpoint series on a Linux host.

Linux counterpart of ``windows/Invoke-CreGuardedTier.ps1 -Tier series``. It
creates no scheduler, starts or restarts no Docker service, never reads the
credential file and never prints environment values. The series runner keeps
ownership of the canonical lock, the reviewed-checkout identity check, CPU and
memory watchdogs, the work deadline and settlement. This launcher only admits
the start, pins the runner's per-source environment and guard settings, and
propagates the runner's exit code.

Exit codes: runner code when dispatched; 1 refusal before dispatch; 2 invalid
arguments; 73 another launcher holds the overlap lock; 75 ``--check-only``
resource refusal; 128 + signal for an interruption before dispatch.
"""

from __future__ import annotations

import argparse
import fcntl
import http.client
import json
import math
import os
import re
import secrets
import signal
import stat
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

LINUX_DIR = Path(__file__).resolve().parent
COLLECTOR_DIR = LINUX_DIR.parent
if str(COLLECTOR_DIR) not in sys.path:
    sys.path.insert(0, str(COLLECTOR_DIR))

from cre_linux_telemetry import (
    LinuxMemorySampler,
    LinuxTelemetryError,
    cpu_percent,
    effective_available_bytes,
    read_cpu_ticks,
)
from cre_platform import default_pipeline_workers
from scheduling.source_dependencies import requires_scraping_stack

SERIES_ENTRYPOINT = "cre_checkpoint_series.py"
SOURCE_POLICY_RELATIVE = Path("data") / "cre-source-policy.json"
AUDIT_RELATIVE = Path("out") / "linux-launcher"
OVERLAP_LOCK_NAME = ".launcher.lock"
PROC_ROOT = Path("/proc")

# ---------------------------------------------------------------------------
# Cloud source eligibility (platform policy).
#
# Most of these sites block cloud and datacenter IP ranges, so a
# cloud host excludes them by default. Never route around such a block with
# proxies, stealth or anti-detection tooling, header spoofing or any other
# evasion: a blocked source stays excluded and keeps running from a host the
# site does not block. Selecting one here requires --allow-cloud-blocked-source
# for that exact key plus a written --cloud-blocked-override-reason, which the
# launcher records in its audit. An IP exception cannot lift a publisher
# restriction. Every other key in the source registry
# (cre_ingest.SOURCE_TO_BROKERAGE, mirrored by data/cre-source-policy.json) is
# eligible.
# ---------------------------------------------------------------------------
PUBLISHER_HOLD = "marcus-millichap"
# Feeds whose registered source no longer exists. A scheduled series skips them
# so one retired feed cannot end every daily run with an error. Existing rows
# are untouched and nothing is retired or marked missing. Remove a key here when
# its replacement adapter is admitted (berger-commercial: AGENTIC-4285).
RETIRED_FEED_HOLDS = frozenset({"berger-commercial"})
CLOUD_BLOCKED_SOURCE_KEYS = frozenset(
    {
        "cbre",
        "colliers",
        "colliers-main",
        "daum-commercial",
        "jll",
        "jll-investor",
        "kidder-mathews",
        PUBLISHER_HOLD,
        "newmark",
    }
)

# ---------------------------------------------------------------------------
# Launcher platform policy. Identical for every invocation and not
# overridable; the values mirror the series dispatch in
# windows/Invoke-CreGuardedTier.ps1 so both hosts run the same contract.
# ---------------------------------------------------------------------------
LOCAL_API_URL = "http://127.0.0.1:3002/"
STARTUP_BUDGET_SECONDS = 90.0  # shared by API readiness and host admission
READINESS_REQUEST_TIMEOUT_SECONDS = 2.0
READINESS_RETRY_DELAY_SECONDS = 1.0
CPU_DIAGNOSTIC_SAMPLE_SECONDS = 1.0
# Runner guard settings. The runner enforces CPU and memory pressure for the
# whole run; the launcher only checks start-time memory headroom.
SERIES_GUARD_ARGUMENTS = (
    "--nice", "15",
    "--max-resource-recoveries-per-source", "0",
    "--max-host-cpu-percent", "95",
    "--cpu-sustain-seconds", "60",
    "--cpu-sample-seconds", "2",
    "--memory-sustain-seconds", "30",
    "--memory-sample-seconds", "2",
)
# Variables never inherited by the runner. The database target comes only from
# the explicit --env-file; the Firecrawl endpoint is pinned below.
STRIPPED_ENVIRONMENT = (
    "POSTGRES_URL",
    "POSTGRES_URL_NON_POOLING",
    "CRE_ENV_FILE",
    "FIRECRAWL_API_URL",
    "SLACK_WEBHOOK_URL",
    "SLACK_BOT_TOKEN",
)
AUDIT_BYTE_LIMIT = 65536

# Per-instance bounds: an invocation (or a rendered systemd unit) may choose a
# value only inside these limits.
WORK_DEADLINE_BOUNDS = (30, 86400)  # matches the runner's control budget
CONCURRENCY_BOUNDS = (1, 6)
DEFAULT_CONCURRENCY = 1
SOURCE_WORKER_BOUNDS = (1, 4)
DEFAULT_ATTEMPTS_PER_SOURCE = 3
MAX_ATTEMPTS_PER_SOURCE = 2147483647
MEMORY_FLOOR_GIB_BOUNDS = (1.0, 64.0)
DEFAULT_MIN_AVAILABLE_MEMORY_GIB = 4.0
OVERRIDE_REASON_LENGTH_BOUNDS = (20, 500)

EXIT_REFUSED = 1
EXIT_USAGE = 2
EXIT_OVERLAP = 73
EXIT_RESOURCE_CHECK_ONLY = 75

SOURCE_LIST_PATTERN = re.compile(r"[a-z0-9][a-z0-9-]*(,[a-z0-9][a-z0-9-]*)*")
SOURCE_KEY_PATTERN = re.compile(r"[a-z0-9][a-z0-9-]*")
SHA_PATTERN = re.compile(r"[0-9a-f]{40}")


class LauncherUsageError(ValueError):
    """The invocation is invalid; nothing was admitted or dispatched."""


class LauncherRefusal(RuntimeError):
    """A preflight refused dispatch; ``status`` names the audit outcome."""

    def __init__(self, status: str, message: str):
        super().__init__(message)
        self.status = status


def pinned_series_environment(concurrency: int) -> dict[str, str]:
    """Per-source pins identical to the Windows series dispatch."""
    detail = str(min(concurrency, 2))
    return {
        "FIRECRAWL_API_URL": LOCAL_API_URL.rstrip("/"),
        "JLL_DETAIL_CONCURRENCY": detail,
        "JLL_INVESTOR_DETAIL_CONCURRENCY": detail,
        "CUSHMAN_DETAIL_CONCURRENCY": "1",
        "COLLIERS_MAIN_COVEO_ENABLE": "1",
        "COLLIERS_MAIN_DETAIL_CONCURRENCY": "1",
        "COLLIERS_MAIN_DETAIL_START_INTERVAL_MS": "3000",
        "COLLIERS_MAIN_CHALLENGE_COOLDOWN_MS": "60000",
        "NAI_ENUMERATION_CONCURRENCY": "1",
    }


def registry_source_keys(collector_dir: Path | None = None) -> tuple[str, ...]:
    """Registry order from the declarative source policy (no runner import)."""
    path = (collector_dir or COLLECTOR_DIR) / SOURCE_POLICY_RELATIVE
    policy = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(policy, dict) or not policy or not all(
        isinstance(key, str) and SOURCE_KEY_PATTERN.fullmatch(key) for key in policy
    ):
        raise LauncherUsageError("source policy registry is malformed")
    return tuple(policy)


def cloud_eligible_source_keys(collector_dir: Path | None = None) -> tuple[str, ...]:
    return tuple(
        key
        for key in registry_source_keys(collector_dir)
        if key not in CLOUD_BLOCKED_SOURCE_KEYS and key not in RETIRED_FEED_HOLDS
    )


def monitored_source_keys(path: Path | None = None) -> tuple[str, ...]:
    """Monitor explicit additions without granting the launcher write authority."""
    if path is None:
        directory = Path("/etc/cre") if sys.platform.startswith("linux") else Path.home() / ".config/cre"
        path = directory / "monitored-sources"
    default = cloud_eligible_source_keys()
    try:
        additions = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return default
    allowed = CLOUD_BLOCKED_SOURCE_KEYS - {PUBLISHER_HOLD}
    if not additions or len(set(additions)) != len(additions) or not set(additions) <= allowed:
        raise LauncherUsageError("invalid monitored cloud source additions")
    return (*default, *additions)


@dataclass(frozen=True)
class Invocation:
    sources: tuple[str, ...]
    expected_sha: str
    work_deadline_seconds: int
    env_file: str
    concurrency: int
    page_cap: int
    attempts_per_source: int
    pipeline: bool
    source_workers: int
    admissions: tuple[str, ...]
    admit_baseline_hold_additively: bool
    cloud_blocked_overrides: tuple[str, ...]
    cloud_blocked_override_reason: str | None
    min_available_memory_gib: float
    check_only: bool = False
    sources_defaulted: bool = field(default=False)
    duration_priority: bool = False
    daum_subset_policy: str | None = None
    retired_feeds_skipped: tuple[str, ...] = ()
    admit_foundry_first_seen: bool = False

    def series_command(self, python: str, collector_dir: Path) -> list[str]:
        command = [
            python,
            str(collector_dir / SERIES_ENTRYPOINT),
            "--sources", ",".join(self.sources),
            "--concurrency", str(self.concurrency),
            *SERIES_GUARD_ARGUMENTS,
            "--page-cap", str(self.page_cap),
            "--attempts-per-source", str(self.attempts_per_source),
            "--expected-sha", self.expected_sha,
            "--work-deadline-seconds", str(self.work_deadline_seconds),
            "--env-file", self.env_file,
        ]
        if self.pipeline:
            command += ["--pipeline", "--source-workers", str(self.source_workers)]
        if self.duration_priority:
            command.append("--duration-priority")
        if self.admit_baseline_hold_additively:
            command.append("--admit-baseline-hold-additively")
        if self.admit_foundry_first_seen:
            command.append("--admit-foundry-first-seen")
        for key in self.admissions:
            command += ["--admit-current-inventory-source", key]
        if self.daum_subset_policy:
            command += ["--admit-daum-verified-subset", "--daum-subset-policy", self.daum_subset_policy]
        return command

    def audit_fields(self) -> dict:
        return {
            "sources": list(self.sources),
            "sourcesDefaultedToCloudEligible": self.sources_defaulted,
            "pipeline": self.pipeline,
            "sourceWorkers": self.source_workers,
            "durationPriority": self.duration_priority,
            "concurrency": self.concurrency,
            "pageCap": self.page_cap,
            "attemptsPerSource": self.attempts_per_source,
            "expectedSha": self.expected_sha,
            "workDeadlineSeconds": self.work_deadline_seconds,
            "acknowledgeDatabaseWrites": True,
            "currentInventoryAdmissions": list(self.admissions),
            "daumSubsetPolicy": self.daum_subset_policy,
            "admitBaselineHoldAdditively": self.admit_baseline_hold_additively,
            "admitFoundryFirstSeen": self.admit_foundry_first_seen,
            "cloudBlockedOverride": (
                {
                    "sources": list(self.cloud_blocked_overrides),
                    "reason": self.cloud_blocked_override_reason,
                }
                if self.cloud_blocked_overrides
                else None
            ),
            "minAvailableMemoryGiB": self.min_available_memory_gib,
            "retiredFeedsSkipped": list(self.retired_feeds_skipped),
        }


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):
        raise LauncherUsageError(message)


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="cre_series_launcher.py",
        description=__doc__.split("\n\n")[0],
    )
    parser.add_argument("--sources", help="exact comma-separated keys; default: every cloud-eligible key")
    parser.add_argument("--expected-sha")
    parser.add_argument("--work-deadline-seconds", type=int)
    parser.add_argument("--acknowledge-database-writes", action="store_true")
    parser.add_argument("--env-file", help="absolute path to the private credential file (never read here)")
    parser.add_argument("--concurrency", type=int)
    parser.add_argument("--page-cap", type=int, default=0)
    parser.add_argument("--attempts-per-source", type=int)
    parser.add_argument("--pipeline", action="store_true")
    parser.add_argument("--source-workers", type=int,
                        help="collection ceiling 1-4 (native Linux pipeline default 4, duration comparison 2)")
    parser.add_argument("--duration-priority", action="store_true",
                        help="use prior collection times to order a fresh uncapped two-worker pipeline")
    parser.add_argument("--admit-current-inventory-source", action="append", default=[])
    parser.add_argument("--admit-daum-verified-subset", action="store_true")
    parser.add_argument("--daum-subset-policy")
    parser.add_argument("--admit-baseline-hold-additively", action="store_true")
    parser.add_argument("--admit-foundry-first-seen", action="store_true",
                        help="add qualified new Foundry listings instead of holding every first sighting")
    parser.add_argument("--allow-cloud-blocked-source", action="append", default=[])
    parser.add_argument("--cloud-blocked-override-reason")
    parser.add_argument("--min-available-memory-gib", type=float)
    parser.add_argument("--check-only", action="store_true",
                        help="sample host memory/CPU only; no API request, audit or dispatch")
    return parser


def _bounded(name: str, value: float, bounds: tuple) -> None:
    if not bounds[0] <= value <= bounds[1]:
        raise LauncherUsageError(f"{name} must be between {bounds[0]} and {bounds[1]}")


def parse_invocation(argv: list[str] | None, collector_dir: Path | None = None) -> Invocation:
    """Pure validation shared by the launcher and the systemd renderer."""
    args = build_parser().parse_args(argv)
    memory_floor = (
        DEFAULT_MIN_AVAILABLE_MEMORY_GIB
        if args.min_available_memory_gib is None
        else args.min_available_memory_gib
    )
    if not math.isfinite(memory_floor):
        raise LauncherUsageError("min-available-memory-gib must be finite")
    _bounded("min-available-memory-gib", memory_floor, MEMORY_FLOOR_GIB_BOUNDS)
    if args.check_only:
        execution_only = (
            args.sources, args.expected_sha, args.work_deadline_seconds, args.env_file,
            args.concurrency, args.attempts_per_source, args.source_workers,
            args.cloud_blocked_override_reason,
        )
        if (
            any(value is not None for value in execution_only)
            or args.acknowledge_database_writes or args.pipeline or args.page_cap
            or args.duration_priority
            or args.admit_current_inventory_source or args.admit_baseline_hold_additively
            or args.admit_foundry_first_seen
            or args.admit_daum_verified_subset or args.daum_subset_policy is not None
            or args.allow_cloud_blocked_source
        ):
            raise LauncherUsageError("--check-only accepts only --min-available-memory-gib")
        return Invocation((), "", 0, "", DEFAULT_CONCURRENCY, 0, DEFAULT_ATTEMPTS_PER_SOURCE,
                          False, 1, (), False, (), None, memory_floor, check_only=True)

    if not args.expected_sha or not SHA_PATTERN.fullmatch(args.expected_sha):
        raise LauncherUsageError("--expected-sha must be a lowercase full 40-character commit")
    if args.work_deadline_seconds is None or not args.acknowledge_database_writes:
        raise LauncherUsageError(
            "a series requires --work-deadline-seconds and --acknowledge-database-writes"
        )
    _bounded("work-deadline-seconds", args.work_deadline_seconds, WORK_DEADLINE_BOUNDS)
    env_file = args.env_file or ""
    if not env_file.startswith("/") or any(ord(ch) < 32 or ord(ch) == 127 for ch in env_file):
        raise LauncherUsageError("--env-file must be an absolute path without control characters")
    concurrency = DEFAULT_CONCURRENCY if args.concurrency is None else args.concurrency
    _bounded("concurrency", concurrency, CONCURRENCY_BOUNDS)
    if args.page_cap < 0:
        raise LauncherUsageError("page-cap must be nonnegative")
    attempts = (
        DEFAULT_ATTEMPTS_PER_SOURCE if args.attempts_per_source is None else args.attempts_per_source
    )
    _bounded("attempts-per-source", attempts, (1, MAX_ATTEMPTS_PER_SOURCE))
    if args.source_workers is not None and not args.pipeline:
        raise LauncherUsageError("--source-workers requires --pipeline")
    workers = 1
    if args.pipeline:
        workers = (
            default_pipeline_workers(duration_priority=args.duration_priority)
            if args.source_workers is None else args.source_workers
        )
        _bounded("source-workers", workers, SOURCE_WORKER_BOUNDS)
    if args.duration_priority and (not args.pipeline or args.page_cap or workers != 2):
        raise LauncherUsageError("--duration-priority requires a fresh uncapped two-worker pipeline")

    registry = registry_source_keys(collector_dir)
    defaulted = args.sources is None
    if defaulted:
        sources = tuple(
            key for key in registry
            if key not in CLOUD_BLOCKED_SOURCE_KEYS and key not in RETIRED_FEED_HOLDS
        )
    else:
        if args.sources == "all":
            raise LauncherUsageError(
                "omit --sources for the cloud-eligible set; 'all' would include blocked sources"
            )
        if not SOURCE_LIST_PATTERN.fullmatch(args.sources):
            raise LauncherUsageError("--sources must be exact comma-separated registry keys")
        sources = tuple(args.sources.split(","))
        if len(set(sources)) != len(sources):
            raise LauncherUsageError("duplicate source keys")
        unknown = [key for key in sources if key not in registry]
        if unknown:
            raise LauncherUsageError("unknown source key(s): " + ", ".join(unknown))

    if PUBLISHER_HOLD in sources:
        raise LauncherUsageError(f"{PUBLISHER_HOLD} requires publisher authorization")
    # An installed unit that still names a retired feed keeps starting: the feed
    # and its admission are dropped and recorded instead of refusing the series.
    retired_skipped = tuple(key for key in sources if key in RETIRED_FEED_HOLDS)
    if retired_skipped:
        sources = tuple(key for key in sources if key not in RETIRED_FEED_HOLDS)
        if not sources:
            raise LauncherUsageError("every selected source is a retired feed")
    overrides = tuple(args.allow_cloud_blocked_source)
    if len(set(overrides)) != len(overrides):
        raise LauncherUsageError("duplicate --allow-cloud-blocked-source keys")
    for key in overrides:
        if key not in CLOUD_BLOCKED_SOURCE_KEYS or key not in sources:
            raise LauncherUsageError(
                "--allow-cloud-blocked-source must name a selected cloud-blocked key"
            )
    blocked = [key for key in sources if key in CLOUD_BLOCKED_SOURCE_KEYS and key not in overrides]
    if blocked:
        raise LauncherUsageError(
            "cloud-blocked source(s) selected without an override: " + ", ".join(blocked)
        )
    reason = args.cloud_blocked_override_reason
    if overrides:
        low, high = OVERRIDE_REASON_LENGTH_BOUNDS
        if (
            reason is None
            or not low <= len(reason.strip()) <= high
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in reason)
        ):
            raise LauncherUsageError(
                f"a cloud-blocked override needs a single-line reason of {low}-{high} characters"
            )
        reason = reason.strip()
    elif reason is not None:
        raise LauncherUsageError("--cloud-blocked-override-reason requires an override key")

    admissions = tuple(
        key for key in args.admit_current_inventory_source
        if key not in retired_skipped
    )
    if len(set(admissions)) != len(admissions):
        raise LauncherUsageError("duplicate admission keys")
    if any(key not in sources for key in admissions):
        raise LauncherUsageError("each admission must name an exact selected source")
    if len(admissions) > 1 and not args.pipeline:
        raise LauncherUsageError("multiple admissions require --pipeline")
    daum_policy = None
    if args.admit_daum_verified_subset or args.daum_subset_policy is not None:
        if not args.admit_daum_verified_subset or args.page_cap:
            raise LauncherUsageError("DAUM subset requires explicit uncapped subset admission")
        from cre_current_inventory_admission import (
            invocation_subset_policy,
            validate_options,
        )

        try:
            daum_policy = invocation_subset_policy(args.daum_subset_policy, True)
            validate_options(
                admissions, sources, ("sale", "lease"), pipeline=args.pipeline,
                daum_verified_subset=True, daum_subset_policy=daum_policy,
            )
        except ValueError as exc:
            raise LauncherUsageError("invalid DAUM subset scope or policy") from exc
    if args.admit_foundry_first_seen and "foundry-commercial" not in sources:
        raise LauncherUsageError("--admit-foundry-first-seen requires foundry-commercial in --sources")
    if args.admit_baseline_hold_additively and (
        sources != ("savills",) or args.pipeline or admissions
    ):
        raise LauncherUsageError(
            "--admit-baseline-hold-additively requires a Savills-only serial series without other admissions"
        )

    return Invocation(
        sources=sources,
        expected_sha=args.expected_sha,
        work_deadline_seconds=args.work_deadline_seconds,
        env_file=env_file,
        concurrency=concurrency,
        page_cap=args.page_cap,
        attempts_per_source=attempts,
        pipeline=args.pipeline,
        source_workers=workers,
        admissions=admissions,
        daum_subset_policy=daum_policy,
        admit_baseline_hold_additively=args.admit_baseline_hold_additively,
        cloud_blocked_overrides=overrides,
        cloud_blocked_override_reason=reason,
        min_available_memory_gib=memory_floor,
        sources_defaulted=defaulted,
        duration_priority=args.duration_priority,
        retired_feeds_skipped=retired_skipped,
        admit_foundry_first_seen=args.admit_foundry_first_seen,
    )


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def validate_endpoint(endpoint: str) -> tuple[str, int]:
    parts = urlsplit(endpoint)
    try:
        port = parts.port
    except ValueError:
        port = None
    if (
        port is None
        or parts.scheme != "http"
        or parts.hostname != "127.0.0.1"
        or parts.username is not None
        or parts.password is not None
        or parts.path != "/"
        or parts.query
        or parts.fragment
        or "@" in parts.netloc
    ):
        raise LauncherUsageError("local API probe endpoint is invalid")
    return "127.0.0.1", port


def wait_local_api(
    budget_seconds: float = STARTUP_BUDGET_SECONDS,
    *,
    request_timeout_seconds: float = READINESS_REQUEST_TIMEOUT_SECONDS,
    retry_delay_seconds: float = READINESS_RETRY_DELAY_SECONDS,
    endpoint: str = LOCAL_API_URL,
    stop_requested=None,
) -> dict:
    """Anonymous GET / until HTTP 200 inside one finite budget.

    No proxy, redirect, cookie or credential is ever used: http.client talks
    to the loopback socket directly and does not follow redirects.
    """
    if not 0 < budget_seconds <= STARTUP_BUDGET_SECONDS:
        raise LauncherUsageError("readiness budget is out of bounds")
    if not 0 < request_timeout_seconds <= READINESS_REQUEST_TIMEOUT_SECONDS:
        raise LauncherUsageError("readiness request timeout is out of bounds")
    if not 0 < retry_delay_seconds <= READINESS_RETRY_DELAY_SECONDS:
        raise LauncherUsageError("readiness retry delay is out of bounds")
    host, port = validate_endpoint(endpoint)
    started = time.monotonic()
    attempts = 0
    last_status = None
    ready = False
    while True:
        remaining = budget_seconds - (time.monotonic() - started)
        if remaining <= 0 or (stop_requested is not None and stop_requested()):
            break
        attempts += 1
        connection = http.client.HTTPConnection(
            host, port, timeout=max(0.001, min(request_timeout_seconds, remaining))
        )
        try:
            connection.request("GET", "/", headers={"Connection": "close"})
            response = connection.getresponse()
            last_status = response.status
            ready = last_status == 200 and time.monotonic() - started <= budget_seconds
        except (OSError, http.client.HTTPException):
            # A startup transport failure is retried inside the same budget.
            last_status = None
        finally:
            connection.close()
        if ready:
            break
        delay = min(retry_delay_seconds, budget_seconds - (time.monotonic() - started))
        if delay > 0:
            time.sleep(delay)
    return {
        "ready": ready,
        "observedAt": _utc_now(),
        "attempts": attempts,
        "elapsedMilliseconds": round((time.monotonic() - started) * 1000),
        "budgetSeconds": budget_seconds,
        "requestTimeoutSeconds": request_timeout_seconds,
        "lastHttpStatus": last_status,
        "scope": "local_api_root_only",
    }


def sample_host_admission(min_available_gib: float, *, cpu_sample_seconds: float = CPU_DIAGNOSTIC_SAMPLE_SECONDS) -> dict:
    """Use the runner's Linux evidence, including every visible cgroup limit."""
    sampler = LinuxMemorySampler(proc=PROC_ROOT)
    sampler()
    sample = sampler.last_sample
    if sample is None:
        raise LinuxTelemetryError("Linux memory sample missing")
    available = sample["host"]["memory_available_bytes"]
    headroom = effective_available_bytes(sample)
    cpu = None
    if cpu_sample_seconds > 0:
        first = read_cpu_ticks(PROC_ROOT / "stat")
        time.sleep(cpu_sample_seconds)
        cpu = round(cpu_percent(first, read_cpu_ticks(PROC_ROOT / "stat")), 1)
    admitted = headroom >= min_available_gib * 1024**3
    return {
        "observedAt": _utc_now(),
        "scope": "linux_host_start_time_only",
        "availablePhysicalGiB": round(available / 1024**3, 2),
        "effectiveAvailableGiB": round(headroom / 1024**3, 2),
        "minAvailablePhysicalGiB": min_available_gib,
        "cpuPercentDiagnostic": cpu,
        "cpuPolicy": "diagnostic_only_runner_enforces_max_host_cpu_percent",
        "admitted": admitted,
        "admissionReason": "admitted" if admitted else "memory_pressure",
    }


def validate_env_file(path: str) -> None:
    """Owner-only regular file check by metadata; the contents are never read."""
    try:
        info = os.lstat(path)
    except OSError:
        raise LauncherRefusal("env_file_refused_no_dispatch", "credential file is missing") from None
    if not stat.S_ISREG(info.st_mode):
        raise LauncherRefusal("env_file_refused_no_dispatch", "credential file must be a regular file, not a link")
    if info.st_uid != os.geteuid():
        raise LauncherRefusal("env_file_refused_no_dispatch", "credential file must be owned by the service user")
    if info.st_mode & 0o077:
        raise LauncherRefusal("env_file_refused_no_dispatch", "credential file must be mode 0600 or 0400")


def write_audit(path: Path, record: dict) -> None:
    data = (json.dumps(record, indent=2, sort_keys=True) + "\n").encode("utf-8")
    if len(data) > AUDIT_BYTE_LIMIT:
        raise LauncherRefusal("audit_failed", "launcher audit exceeds its byte limit")
    temporary = path.with_name(f"{path.name}.{secrets.token_hex(8)}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def _private_directory(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise LauncherRefusal("audit_directory_refused", "launcher audit directory is not private to this user")


# Linux host policy, not a per-source pin (so it is kept apart from the
# Windows-identical pins above). The service user is deliberately not in the
# docker group, so the shared healthcheck skips its two Docker diagnostics and
# gates only on the loopback API root and the scrape smoke test.
LINUX_HOST_ENVIRONMENT = {"FIRECRAWL_HEALTHCHECK_DOCKER": "skip"}


def _child_environment(concurrency: int) -> dict[str, str]:
    environment = {
        key: value for key, value in os.environ.items() if key not in STRIPPED_ENVIRONMENT
    }
    environment.update(pinned_series_environment(concurrency))
    environment.update(LINUX_HOST_ENVIRONMENT)
    return environment


def _record_runner_owner(record: dict, pid: int) -> None:
    """Bind optional reporting to this child without changing its supervision."""
    try:
        import cre_stop_guarded_tier as safe

        record["runnerOwner"] = safe._process_identity(pid)
    except (ImportError, OSError, RuntimeError, ValueError):
        # The runner may already have exited. Missing identity means unverified
        # results, never a reason to skip wait() or log process details.
        return


class _SignalRelay:
    """Before dispatch, record the stop; afterwards forward it to the runner once."""

    def __init__(self):
        self.received: int | None = None
        self.child: subprocess.Popen | None = None
        self.forwarded = False
        self.previous = {}

    def install(self):
        for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            self.previous[signum] = signal.signal(signum, self._handle)

    def restore(self):
        for signum, handler in self.previous.items():
            signal.signal(signum, handler)

    def _handle(self, signum, _frame):
        if self.received is None:
            self.received = signum
        child = self.child
        if child is not None and not self.forwarded and child.poll() is None:
            self.forwarded = True
            # The runner owns cooperative cancellation and its child cleanup.
            child.send_signal(signal.SIGTERM if signum == signal.SIGHUP else signum)


def _startup_admission(invocation: Invocation, record: dict, audit_path: Path, relay: _SignalRelay) -> bool:
    started = time.monotonic()
    startup = {"budgetSeconds": STARTUP_BUDGET_SECONDS, "startedAt": _utc_now(), "reason": "readiness_pending"}
    record["startupAdmission"] = startup
    record["status"] = "startup_admission_pending"
    write_audit(audit_path, record)
    try:
        required_sources = [source for source in invocation.sources if requires_scraping_stack(source)]
        defer_api = bool(invocation.sources) and len(required_sources) < len(invocation.sources)
        if defer_api:
            # The child owns exact source holds and write settlement.
            # Preserve the requested scope rather than filtering to direct feeds.
            readiness = {
                "ready": None,
                "status": "per_source" if required_sources else "not_required",
                "scope": "source_dependency_policy",
                "requiredSources": required_sources,
            }
        else:
            readiness = wait_local_api(
                STARTUP_BUDGET_SECONDS,
                endpoint=LOCAL_API_URL,
                stop_requested=lambda: relay.received is not None,
            )
        record["localApiReadiness"] = readiness
        if relay.received is not None:
            raise LauncherRefusal("interrupted_no_dispatch", "interrupted before dispatch")
        if not defer_api and not readiness["ready"]:
            startup["reason"] = "api_not_ready"
            raise LauncherRefusal(
                "local_api_not_ready_no_dispatch",
                "local Firecrawl API was not ready within the startup budget; nothing was dispatched",
            )
        remaining = STARTUP_BUDGET_SECONDS - (time.monotonic() - started)
        if remaining <= 0:
            startup["reason"] = "startup_deadline"
            raise LauncherRefusal("startup_admission_deadline_no_dispatch", "startup budget exhausted")
        try:
            admission = sample_host_admission(
                invocation.min_available_memory_gib,
                cpu_sample_seconds=min(CPU_DIAGNOSTIC_SAMPLE_SECONDS, max(0.0, remaining - 0.1)),
            )
        except LinuxTelemetryError:
            startup["reason"] = "telemetry_invalid"
            raise LauncherRefusal("telemetry_invalid_no_dispatch", "host telemetry is unavailable or invalid") from None
        record["hostAdmission"] = admission
        if time.monotonic() - started > STARTUP_BUDGET_SECONDS:
            startup["reason"] = "startup_deadline"
            raise LauncherRefusal("startup_admission_deadline_no_dispatch", "startup budget exhausted")
        if relay.received is not None:
            raise LauncherRefusal("interrupted_no_dispatch", "interrupted before dispatch")
        if not admission["admitted"]:
            startup["reason"] = admission["admissionReason"]
            raise LauncherRefusal("admission_refused", "available memory is below the start floor")
        startup["reason"] = "admitted"
        return True
    finally:
        startup["elapsedMilliseconds"] = round((time.monotonic() - started) * 1000)


# Scripts the pipeline starts as subprocesses with only the collector directory
# on sys.path. A deploy that breaks their imports passes unit tests (pytest adds
# more paths) and fails only at the next scheduled start, as #689 did on
# 2026-12-21. --check-only runs inside `cre-ops deploy`, which reverts the pin
# when it exits other than 0 or 75, so a broken import never reaches a run.
ENTRYPOINT_SMOKE_SCRIPTS = ("cre_validate.py", "cre_ingest.py", "cre_checkpoint_refresh.py")
ENTRYPOINT_SMOKE_TIMEOUT_SECONDS = 60


def entrypoint_smoke(collector_dir: Path | None = None) -> list[str]:
    """Return one line per pipeline entry point whose ``--help`` does not run clean."""
    directory = COLLECTOR_DIR if collector_dir is None else collector_dir
    failures: list[str] = []
    for name in ENTRYPOINT_SMOKE_SCRIPTS:
        try:
            result = subprocess.run(
                [sys.executable, str(directory / name), "--help"],
                cwd=directory, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                timeout=ENTRYPOINT_SMOKE_TIMEOUT_SECONDS, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            failures.append(f"{name}: {type(exc).__name__}")
            continue
        if result.returncode != 0:
            lines = (result.stderr or "").strip().splitlines()
            failures.append(f"{name}: rc={result.returncode} {lines[-1][:200] if lines else ''}".strip())
    return failures


def _check_only(invocation: Invocation) -> int:
    try:
        admission = sample_host_admission(invocation.min_available_memory_gib)
    except LinuxTelemetryError:
        print("cre-linux-launcher: host telemetry failed (check Linux PSI and cgroup v2)", file=sys.stderr)
        return EXIT_REFUSED
    print(json.dumps(admission, indent=2, sort_keys=True))
    broken = entrypoint_smoke()
    if broken:
        for line in broken:
            print(f"cre-linux-launcher: entry point import failed: {line}", file=sys.stderr)
        return EXIT_REFUSED
    return 0 if admission["admitted"] else EXIT_RESOURCE_CHECK_ONLY


def main(argv: list[str] | None = None) -> int:
    try:
        invocation = parse_invocation(argv)
    except LauncherUsageError as exc:
        print(f"cre-linux-launcher: {exc}", file=sys.stderr)
        return EXIT_USAGE
    if sys.platform != "linux":
        print("cre-linux-launcher: run this launcher on Linux", file=sys.stderr)
        return EXIT_REFUSED
    if invocation.check_only:
        return _check_only(invocation)
    if os.geteuid() == 0:
        print("cre-linux-launcher: refusing to run the collector as root", file=sys.stderr)
        return EXIT_REFUSED

    audit_dir = COLLECTOR_DIR / AUDIT_RELATIVE
    try:
        _private_directory(audit_dir)
    except (OSError, LauncherRefusal):
        print("cre-linux-launcher: launcher audit directory unavailable; nothing dispatched", file=sys.stderr)
        return EXIT_REFUSED
    basename = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(16)
    audit_path = audit_dir / f"{basename}.json"
    record = {
        "schemaVersion": 1,
        "createdAt": _utc_now(),
        "launcher": "linux_checkpoint_series",
        **invocation.audit_fields(),
        "status": "admission_pending",
        "dispatch": "not_attempted",
        "nativeExitCode": None,
        "wrapperExitCode": None,
        "settlement": "owned_by_series_runner_not_verified_by_launcher",
    }
    invocation_id = os.environ.get("INVOCATION_ID", "")
    if re.fullmatch(r"[0-9a-f]{32}", invocation_id):
        record["systemdInvocationId"] = invocation_id
    relay = _SignalRelay()
    relay.install()
    lock_descriptor = None
    result = EXIT_REFUSED
    try:
        lock_descriptor = os.open(audit_dir / OVERLAP_LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(lock_descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            record["status"] = "overlap_refused_no_dispatch"
            result = EXIT_OVERLAP
            print("cre-linux-launcher: another launcher is active; nothing dispatched", file=sys.stderr)
            return result
        write_audit(audit_path, record)
        print(f"Linux launcher audit: {audit_path}", flush=True)
        validate_env_file(invocation.env_file)
        _startup_admission(invocation, record, audit_path, relay)
        record["status"] = "admitted"
        record["dispatch"] = "pending"
        write_audit(audit_path, record)
        command = invocation.series_command(sys.executable, COLLECTOR_DIR)
        record["dispatchUnixMs"] = time.time_ns() // 1_000_000
        # Own session: a terminal Ctrl+C reaches the runner once, via the relay.
        relay.child = subprocess.Popen(
            command,
            cwd=COLLECTOR_DIR,
            env=_child_environment(invocation.concurrency),
            start_new_session=True,
        )
        record["dispatch"] = "attempted"
        record["dispatchedAt"] = _utc_now()
        if relay.received is not None and not relay.forwarded and relay.child.poll() is None:
            relay.forwarded = True
            relay.child.send_signal(signal.SIGTERM if relay.received == signal.SIGHUP else relay.received)
        _record_runner_owner(record, relay.child.pid)
        if "runnerOwner" in record and "systemdInvocationId" in record:
            # Allow the separate notifier to identify this live runner. A
            # failed progress snapshot must never leave the child unsupervised.
            try:
                write_audit(audit_path, record)
            except (OSError, LauncherRefusal):
                pass
        code = relay.child.wait()
        native = code if code >= 0 else 128 - code
        record.update(
            dispatch="returned",
            status="returned",
            nativeExitCode=native,
            returnedAt=_utc_now(),
            signalForwarded=relay.forwarded,
        )
        result = native
    except LauncherRefusal as exc:
        record["status"] = exc.status
        result = 128 + relay.received if exc.status == "interrupted_no_dispatch" else EXIT_REFUSED
        print(f"cre-linux-launcher: {exc}", file=sys.stderr)
    except OSError:
        # Popen failing means no runner started; any later failure leaves the
        # runner's own settlement to its manifest and recovery state.
        record["status"] = (
            "launcher_failed_no_dispatch"
            if record["dispatch"] in {"not_attempted", "pending"}
            else "launcher_failed_runner_settlement_unverified"
        )
        print("cre-linux-launcher: launcher failed; inspect the audit and series recovery state", file=sys.stderr)
        result = EXIT_REFUSED
    finally:
        record["wrapperExitCode"] = result
        try:
            write_audit(audit_path, record)
        except (OSError, LauncherRefusal):
            print("cre-linux-launcher: terminal audit publication failed", file=sys.stderr)
            if result == 0:
                result = EXIT_REFUSED
        if lock_descriptor is not None:
            os.close(lock_descriptor)
        relay.restore()
    return result


if __name__ == "__main__":
    raise SystemExit(main())
