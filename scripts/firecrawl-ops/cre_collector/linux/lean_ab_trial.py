#!/usr/bin/env python3
"""Before-and-after check of the lean Firecrawl profile, for the trial server.

Runs the same cloud-eligible sources three times, back to back:

    baseline  ->  lean  ->  baseline again

For each run it brings the stack up with that profile's compose files, waits
for the loopback API, collects every source as the service user without a
database (``collect.ts --out``), and samples cgroup v2 memory.current
and host MemAvailable while the collection command runs. It then compares the
normalized listings: lean must match baseline. The second baseline measures
how much the live sites changed on their own; when the two baselines differ,
the result for those sources is "inconclusive", never "same".

It writes report.json and prints a summary. Exit 0 requires the pilot feeds,
fresh API scrapes, matching full-size samples and lower observed peak memory
than both baseline runs, beyond their spread.
Exit 1 means invalid evidence, a mismatch, or savings not demonstrated.
Exit 3 means inconclusive evidence or a diagnostic subset of the pilot.

Without ``--run`` it only prints the plan. It never writes to the database or
changes series units. It restores and verifies the baseline profile if the
stack is still idle, including after SIGINT or SIGTERM. Run it only during
the supervised trial, before any series timer is enabled (it restarts the
stack).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request
from collections.abc import Callable
from datetime import datetime
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

LINUX_DIR = Path(__file__).resolve().parent
COLLECTOR_DIR = LINUX_DIR.parent
REPO_ROOT = COLLECTOR_DIR.parents[2]
sys.path.insert(0, str(COLLECTOR_DIR.parent))
sys.path.insert(0, str(LINUX_DIR))

import cre_series_launcher as launcher
import scrape_probe
from limits_and_budgets import CRE_TRIAL_MIN_MEMORY_SAMPLES, CRE_TRIAL_SAMPLE_SECONDS

from checkpoint.artifact_io import atomic_write_json
from cre_checkpoint_refresh import (
    BUILDOUT_SOURCE_KEYS,
    PROVIDER_CLEANUP_UNKNOWN_EXIT,
    SETTLED_PROVIDER_STOP_EXIT,
)
from scheduling.lock_status import observe as observe_writer_lock

API_URL = "http://127.0.0.1:3002"
LOCAL_DOCKER_HOST = "unix:///var/run/docker.sock"
DOCKER = ("docker", "--host", LOCAL_DOCKER_HOST)
BASE_FILES = ("docker-compose.yaml", "docker-compose.loopback.yaml")
LEAN_FILE = str((LINUX_DIR / "docker-compose.lean.yaml").relative_to(REPO_ROOT))
PROFILES = (
    ("baseline", BASE_FILES),
    ("lean", (*BASE_FILES, LEAN_FILE)),
    ("baseline-repeat", BASE_FILES),
)
DEFAULT_SOURCES = ("cushman-wakefield", "lee-associates", "svn")
EXPECTED_SERVICES = frozenset({"api", "playwright-service", "rabbitmq", "redis", "nuq-postgres"})
CGROUP_ROOT = Path("/sys/fs/cgroup")
MAX_SAMPLE_BYTES = 64 * 2**20
STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM)
READ_STAGED_ARTIFACT = """\
import os, stat, sys

directory = os.open(sys.argv[1], os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
descriptor = os.open('artifact.json', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
with os.fdopen(descriptor, 'rb') as artifact:
    before = os.fstat(artifact.fileno())
    limit = int(sys.argv[2])
    if not stat.S_ISREG(before.st_mode) or before.st_uid != os.geteuid() or before.st_nlink != 1:
        sys.exit(1)
    if not 0 < before.st_size <= limit:
        sys.exit(1)
    payload = artifact.read(limit + 1)
    after = os.fstat(artifact.fileno())
    if len(payload) != before.st_size or (after.st_mtime_ns, after.st_ctime_ns) != (before.st_mtime_ns, before.st_ctime_ns):
        sys.exit(1)
sys.stdout.buffer.write(payload)
"""


# --------------------------------------------------------------------------- pure helpers
def normalize(row: dict[str, Any]) -> dict[str, Any]:
    """Remove collector clocks without removing source facts or nested raw fields."""
    normalized = {k: v for k, v in row.items() if k not in {"inventoryObservedAt", "detailObservedAt"}}
    provenance = normalized.get("freshnessProvenance")
    if isinstance(provenance, dict):
        normalized["freshnessProvenance"] = {
            k: v for k, v in provenance.items() if k not in {"generationId", "validatedAt", "observedAt"}
        }
    raw_receipt = normalized.get("buildoutRawRetention")
    if isinstance(raw_receipt, dict) and raw_receipt.get("schema") == "buildout-raw-retention-v1":
        normalized["buildoutRawRetention"] = {
            k: v for k, v in raw_receipt.items() if k != "inventoryObservedAt"
        }
    return normalized


def listing_fingerprints(artifact: dict[str, Any]) -> list[str]:
    # brokerIds are offsets into a run-local table. Compare the referenced
    # contact fields, since offsets can stay the same even when data is lost.
    brokers = artifact.get("brokers", [])
    if not isinstance(brokers, list) or not all(isinstance(b, dict) and b for b in brokers):
        raise ValueError("invalid broker table")
    rows = []
    for row in artifact["listings"]:
        ids = row.get("brokerIds", [])
        if not isinstance(ids, list) or any(type(i) is not int or not 0 <= i < len(brokers) for i in ids):
            raise ValueError("invalid broker reference")
        resolved = {**row, "brokerIds": [brokers[i] for i in ids]}
        rows.append(json.dumps(normalize(resolved), sort_keys=True))
    return sorted(rows)


def compare(first: list[str] | None, second: list[str] | None) -> str:
    if first is None or second is None:
        return "missing"
    return "same" if first == second else "different"


def verdict(baseline: list[str] | None, lean: list[str] | None, repeat: list[str] | None) -> str:
    drift = compare(baseline, repeat)
    if drift != "same":
        return "inconclusive"  # the sites changed (or a run failed) between baselines
    return compare(baseline, lean)


def validate_sources(sources: list[str], eligible: tuple[str, ...]) -> list[str]:
    bad = [s for s in sources if s not in eligible]
    if bad:
        raise SystemExit(f"not cloud-eligible: {', '.join(bad)}")
    if not sources:
        raise SystemExit("at least one source is required")
    if len(set(sources)) != len(sources):
        raise SystemExit("duplicate sources would overwrite trial evidence")
    return sources


# --------------------------------------------------------------------------- host side
def memory_files(containers: dict[str, str]) -> dict[str, Path]:
    """Bind standard local Docker cgroup v2 paths to the inspected full IDs."""
    if len(containers) != len(EXPECTED_SERVICES) or set(containers.values()) != EXPECTED_SERVICES:
        raise ValueError("missing or duplicate trial service")
    paths = {}
    for container, service in containers.items():
        if not re.fullmatch(r"[0-9a-f]{64}", container):
            raise ValueError("expected full Docker container ID")
        groups = (CGROUP_ROOT / "docker" / container, CGROUP_ROOT / "system.slice" / f"docker-{container}.scope")
        matches = [group / "memory.current" for group in groups if (group / "memory.current").is_file()]
        if len(matches) != 1:
            raise ValueError(f"missing or ambiguous Docker cgroup v2 for {service}")
        paths[service] = matches[0]
    return paths


class Sampler:
    def __init__(self, interval: float, files: dict[str, Path]) -> None:
        self.interval = interval
        self.files = files
        self.peaks: dict[str, int] = {}
        self.peak_total_bytes = 0
        self.min_available: int | None = None
        self.errors = 0
        self.samples = 0

    def measure(self, worker: subprocess.Popen) -> None:
        # No background poller. Only count complete sweeps inside the collector
        # lifetime, never staging, artifact copying or the next source.
        while True:
            try:
                worker.wait(timeout=self.interval)
                return
            except subprocess.TimeoutExpired:
                pass
            try:
                usage = {name: int(path.read_text()) for name, path in self.files.items()}
                available = mem_available()
                if any(value <= 0 for value in usage.values()) or available <= 0:
                    raise ValueError("invalid memory observation")
            except (OSError, ValueError, IndexError):
                self.errors += 1
                continue
            if worker.poll() is not None:
                return
            for service, value in usage.items():
                self.peaks[service] = max(self.peaks.get(service, 0), value)
            self.peak_total_bytes = max(self.peak_total_bytes, sum(usage.values()))
            self.min_available = available if self.min_available is None else min(self.min_available, available)
            self.samples += 1


def mem_available() -> int:
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) * 1024
    raise OSError("MemAvailable missing")


def require_local_docker() -> None:
    error = "trial requires the default Docker context at unix:///var/run/docker.sock"
    if (os.environ.get("DOCKER_CONTEXT", "") not in ("", "default")
            or os.environ.get("DOCKER_HOST", "") not in ("", LOCAL_DOCKER_HOST)):
        raise SystemExit(error)
    try:
        context = subprocess.check_output(
            ["docker", "context", "inspect", "--format", "{{.Name}}\t{{.Endpoints.docker.Host}}"],
            cwd=REPO_ROOT, text=True, timeout=30, stderr=subprocess.DEVNULL,
        ).strip()
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise SystemExit(error) from None
    if context != f"default\t{LOCAL_DOCKER_HOST}":
        raise SystemExit(error)


def compose_argv(files: tuple[str, ...]) -> list[str]:
    argv = [*DOCKER, "compose", "--project-name", "firecrawl"]
    for name in files:
        argv += ["-f", name]
    return argv


class ComposeUnsettled(RuntimeError):
    """A daemon-side change might still be active. Do not race it with a restore."""


def compose(files: tuple[str, ...], *args: str) -> None:
    command = [*compose_argv(files), *args]
    with subprocess.Popen(command, cwd=REPO_ROOT, start_new_session=True) as proc:
        try:
            code = proc.wait(timeout=900)
        except subprocess.TimeoutExpired as error:
            # The CLI can have a separate Compose plugin process in this group.
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            raise ComposeUnsettled("Compose timed out; verify the stack manually before restarting") from error
        if code:
            # A plugin or transport failure can follow an accepted daemon request.
            raise ComposeUnsettled(f"Compose exited {code}; verify the stack manually before restarting")


def api_config_hash(files: tuple[str, ...]) -> str:
    # Check both resolved mappings before the first stack change. Never log
    # or persist the full Compose config, which can contain environment values.
    config = subprocess.check_output(
        [*compose_argv(files), "config", "--format", "json", "api"], cwd=REPO_ROOT, timeout=30,
    )
    ports = json.loads(config)["services"]["api"].get("ports", [])
    if len(ports) != 1 or (ports[0].get("host_ip"), str(ports[0].get("published")), ports[0].get("protocol")) != (
        "127.0.0.1", "3002", "tcp",
    ):
        raise ValueError("trial Compose API must publish TCP at 127.0.0.1:3002")
    output = subprocess.check_output(
        [*compose_argv(files), "config", "--hash", "api"], cwd=REPO_ROOT, text=True, timeout=30,
    )
    match = re.fullmatch(r"api\s+([a-f0-9]{64})", output.strip())
    if not match:
        raise ValueError("could not pin trial API configuration")
    return match[1]


def running_containers(files: tuple[str, ...], api_hash: str) -> dict[str, tuple[str, str, str, str, str]]:
    ids = subprocess.check_output(
        [*compose_argv(files), "ps", "--quiet", "--status", "running", *sorted(EXPECTED_SERVICES)],
        cwd=REPO_ROOT, text=True, timeout=30,
    ).splitlines()
    if len(ids) != len(EXPECTED_SERVICES) or len(set(ids)) != len(ids):
        raise ValueError("trial requires one running container for each of its five services")
    output = subprocess.check_output(
        [*DOCKER, "inspect", "--format",
         ('{{.Id}}\t{{index .Config.Labels "com.docker.compose.service"}}\t'
          '{{.State.Running}}\t{{index .Config.Labels "com.docker.compose.config-hash"}}\t'
          '{{.State.StartedAt}}\t{{.RestartCount}}\t{{.State.OOMKilled}}\t{{.Image}}\t'
          '{{json .NetworkSettings.Ports}}\t'
          '{{range .Config.Env}}{{if eq (index (split . "=") 0) "NUQ_WORKER_COUNT"}}'
          '{{if eq . "NUQ_WORKER_COUNT=0"}}0{{else if eq . "NUQ_WORKER_COUNT=5"}}5'
          '{{else}}invalid{{end}}{{end}}{{end}}'), *ids],
        cwd=REPO_ROOT, text=True, timeout=30,
    )
    containers = {}
    for line in output.splitlines():
        container, service, running, config, started, restarts, oom, image, ports, workers = line.split("\t")
        if running != "true" or oom != "false" or restarts != "0" or container in containers:
            raise ValueError("trial container failed or appeared more than once")
        if service == "api":
            if config != api_hash or not expected_workers(files, workers):
                raise ValueError("trial API configuration or worker count changed")
            published = json.loads(ports)
            if not isinstance(published, dict) or [
                (port.endswith("/tcp"), bindings)
                for port, bindings in published.items() if bindings is not None
            ] != [(True, [{"HostIp": "127.0.0.1", "HostPort": "3002"}])]:
                raise ValueError("trial API must publish TCP at 127.0.0.1:3002")
        containers[container] = (service, started, restarts, image, workers)
    if set(containers) != set(ids) or {value[0] for value in containers.values()} != EXPECTED_SERVICES:
        raise ValueError("running containers do not match the five expected Compose services")
    return containers


def expected_workers(files: tuple[str, ...], workers: str) -> bool:
    # An absent override uses apps/api/src/config.ts's default of five.
    return workers == "0" if LEAN_FILE in files else workers in ("", "5")


def comparable_containers(profiles: dict[str, Any]) -> bool:
    """Only the API container and its worker setting may change between rounds."""
    api_ids, images = set(), set()
    dependencies = None
    for name, files in PROFILES:
        containers = profiles.get(name, {}).get("containers", {})
        if len(containers) != len(EXPECTED_SERVICES):
            return False
        services = {}
        for container, state in containers.items():
            if not isinstance(state, (list, tuple)) or len(state) != 5:
                return False
            service, started, restarts, image, workers = state
            if not container or not started or restarts != "0" or not image:
                return False
            services[service] = (container, state)
            if service == "api":
                if not expected_workers(files, workers):
                    return False
                api_ids.add(container)
                images.add(image)
        if services.keys() != EXPECTED_SERVICES:
            return False
        del services["api"]
        if dependencies is not None and services != dependencies:
            return False
        dependencies = services
    return len(api_ids) == len(PROFILES) and len(images) == 1


def ensure_idle() -> None:
    # systemd 255 can exit 1 when a list-unit-files pattern matches nothing.
    # Read the full inventories and match locally so command failures still stop the trial.
    units = subprocess.check_output(
        ["systemctl", "list-units", "--all", "--plain", "--full", "--no-legend", "--no-pager"],
        text=True, timeout=15,
    )
    for fields in (line.split() for line in units.splitlines() if line.strip()):
        if fnmatchcase(fields[0], "cre-series-*.service") or fnmatchcase(fields[0], "cre-series-*.timer"):
            _, _, active, *_ = fields
            if active not in {"inactive", "failed"}:
                raise SystemExit("stop the CRE series and its timers before restarting the trial stack")
    timers = subprocess.check_output(
        ["systemctl", "list-unit-files", "--full", "--no-legend", "--no-pager"], text=True, timeout=15,
    )
    for fields in (line.split() for line in timers.splitlines() if line.strip()):
        if fnmatchcase(fields[0], "cre-series-*.timer"):
            _, state, *_ = fields
            if state in {"enabled", "enabled-runtime"}:
                raise SystemExit("disable the CRE series timers before restarting the trial stack")
    processes = subprocess.check_output(["ps", "-eo", "args="], text=True, timeout=15)
    if re.search(r"(?:^|[/\s])(?:cre_series_launcher\.py|cre_checkpoint_(?:series|refresh)\.py|"
                 r"cre_daily_update\.sh|cre_ingest\.py|collect\.ts)(?:\s|$)",
                 processes, re.MULTILINE):
        raise SystemExit("an active CRE launcher or collector owns the trial stack")
    authority = COLLECTOR_DIR / "out/daily/.cre.lock.authority"
    if observe_writer_lock(authority) not in {"absent", "neutral"}:
        raise SystemExit("CRE writer lock is held or its settlement is uncertain")


def replace_stack(files: tuple[str, ...], before_change: Callable[[], None] | None = None) -> None:
    ensure_idle()
    if before_change:
        before_change()
    # Compose reconciles the changed API environment. Keep the other four
    # services up and avoid a redundant restart after the final baseline.
    compose(files, "up", "-d", "--no-build", "api")


def restore_baseline(api_hash: str, original: dict | None) -> dict:
    replace_stack(BASE_FILES)
    wait_for_api()
    containers = running_containers(BASE_FILES, api_hash)
    if original is not None:
        old_dependencies = {key: state for key, state in original.items() if state[0] != "api"}
        dependencies = {key: state for key, state in containers.items() if state[0] != "api"}
        old_image = next(state[3] for state in original.values() if state[0] == "api")
        image = next(state[3] for state in containers.values() if state[0] == "api")
        if dependencies != old_dependencies or image != old_image:
            raise ValueError("restored stack differs from the initial baseline containers")
    return {"api_config_hash": api_hash, "containers": containers,
            "compared_to_initial_baseline": original is not None}


def prepare_out_dir(path: Path) -> Path:
    """Create evidence under directories whose path the service user cannot replace."""
    path = path.absolute()
    if ".." in path.parts:
        raise SystemExit("trial evidence path cannot contain parent-directory traversal")
    for directory in [*reversed(path.parents), path]:
        directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise SystemExit(f"trial evidence path must be administrator-owned: {directory}")
    return path


def wait_for_api(timeout: float = 240.0) -> None:
    deadline = time.monotonic() + timeout
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    while time.monotonic() < deadline:
        try:
            with opener.open(API_URL + "/", timeout=5):
                return
        except OSError:
            time.sleep(3)
    raise SystemExit("API did not answer on 127.0.0.1:3002")


def collect(source: str, out: Path, user: str, max_items: int, sampler: Sampler) -> dict[str, Any]:
    started = time.monotonic()
    as_user = ["runuser", "-u", user, "--"]
    with tempfile.TemporaryDirectory(prefix="cre-lean-", dir="/tmp") as staging:
        os.chown(staging, *_ids(user))
        staged = Path(staging) / "artifact.json"
        generation = staged.parent.name
        # Strict Cushman uses only the inventory API. Exercise rendered detail
        # in this comparison, but bypass Firecrawl response caching.
        flags = []
        if source == "cushman-wakefield":
            flags.append("CRE_REQUIRE_FRESH_PROPERTY_DETAILS=1")
        elif source in DEFAULT_SOURCES:
            flags.append("CRE_REQUIRE_FRESH_DETAILS=1")
        with (
            out.with_suffix(".log").open("xb") as log,
            subprocess.Popen(
                [*as_user, "env", "-i", "PATH=/opt/node/bin:/usr/local/bin:/usr/bin:/bin",
                 f"CRE_REFRESH_GENERATION={generation}", f"BUILDOUT_CACHE_DIR={staging}/cache", *flags,
                 f"FIRECRAWL_API_URL={API_URL}", "timeout", "--kill-after=10s", "1800",
                 "node", "--import", "tsx", "collect.ts",
                 f"--source={source}", "--transaction=sale", f"--max-items={max_items}", f"--out={staged}"],
                cwd=COLLECTOR_DIR, stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
            ) as result,
        ):
            sampler.measure(result)
        rejected_saved = False
        if result.returncode in (0, SETTLED_PROVIDER_STOP_EXIT, PROVIDER_CLEANUP_UNKNOWN_EXIT):
            # Read the handoff with the collector's privileges and a bounded byte budget.
            copied = subprocess.run(
                [*as_user, "/usr/bin/timeout", "10", "/usr/bin/python3", "-I", "-c", READ_STAGED_ARTIFACT,
                 staging, str(MAX_SAMPLE_BYTES)],
                capture_output=True, check=False, start_new_session=True,
            )
            if copied.returncode == 0 and len(copied.stdout) <= MAX_SAMPLE_BYTES:
                if result.returncode == 0:
                    out.write_bytes(copied.stdout)
                else:
                    # A failed evidence copy must not erase the provider stop.
                    try:
                        out.with_suffix(".rejected.json").write_bytes(copied.stdout)
                        rejected_saved = True
                    except OSError:
                        print(f"{source}: could not retain rejected evidence")
    run = {"rc": result.returncode, "generation": generation, "seconds": round(time.monotonic() - started, 1)}
    if result.returncode in (SETTLED_PROVIDER_STOP_EXIT, PROVIDER_CLEANUP_UNKNOWN_EXIT):
        run["rejected_saved"] = rejected_saved
    return run


def run_profile(name: str, files: tuple[str, ...], sources: list[str], out_dir: Path,
                user: str, max_items: int, interval: float, api_hash: str,
                check_stop: Callable[[], None], holds: dict[str, str]) -> dict[str, Any]:
    check_stop()
    wait_for_api()
    check_stop()
    container_state = running_containers(files, api_hash)
    counters = memory_files({container: state[0] for container, state in container_state.items()})
    check_stop()
    scrape_ok = scrape_probe.check()
    profile_dir = out_dir / name
    profile_dir.mkdir(mode=0o700)
    runs, peaks, available_samples = {}, {}, []
    errors = 0
    for source in sources:
        check_stop()
        if source in holds:
            runs[source] = {"held_by": holds[source]}
            continue
        sampler = Sampler(interval, counters)
        run = collect(source, profile_dir / f"{source}.json", user, max_items, sampler)
        if run["rc"] != 0:
            # Later profiles cannot qualify a failed triplet. A shared transport
            # stop also rules out other feeds on that endpoint in this trial.
            affected = {source}
            if run["rc"] == PROVIDER_CLEANUP_UNKNOWN_EXIT:
                print(f"{name} / {source}: provider cleanup unknown, stopping trial collections")
                affected.update(sources)
            elif source in BUILDOUT_SOURCE_KEYS and run["rc"] == SETTLED_PROVIDER_STOP_EXIT:
                affected.update(BUILDOUT_SOURCE_KEYS.intersection(sources))
            for key in affected:
                holds.setdefault(key, source)
            print(f"{name} / {source}: collector exit {run['rc']}, holding affected feeds for this trial")
        run.update(peak_bytes=sampler.peaks, min_host_available_bytes=sampler.min_available,
                   sample_errors=sampler.errors, samples=sampler.samples, peak_total_bytes=sampler.peak_total_bytes)
        runs[source] = run
        for container, peak in sampler.peaks.items():
            peaks[container] = max(peaks.get(container, 0), peak)
        if sampler.min_available is not None:
            available_samples.append(sampler.min_available)
        errors += sampler.errors
    check_stop()
    if running_containers(files, api_hash) != container_state:
        errors += 1
    return {"compose_files": list(files), "containers": container_state, "scrape_ok": scrape_ok,
            "runs": runs, "peak_bytes": peaks,
            "peak_total_bytes": max(run.get("peak_total_bytes", 0) for run in runs.values()),
            "samples": sum(run.get("samples", 0) for run in runs.values()),
            "min_host_available_bytes": min(available_samples) if available_samples else None,
            "sample_errors": errors}


def _ids(user: str) -> tuple[int, int]:
    import pwd
    entry = pwd.getpwnam(user)
    return entry.pw_uid, entry.pw_gid


def valid_source(record: Any, source: str, count: int, max_items: int) -> bool:
    if not isinstance(record, dict) or record.get("sourceKey") != source or record.get("transaction") != "sale":
        return False
    if record.get("supported") is not True or any(
        record.get(key) for key in ("error", "retainedObservations", "partialCapture")
    ):
        return False
    # An exhausted site can be a useful diagnostic but cannot certify a larger sample.
    if type(record.get("truncated")) is not bool or count != max_items:
        return False
    if type(record.get("listingsCollected")) is not int or record["listingsCollected"] != count:
        return False
    freshness = record.get("freshness")
    if source in DEFAULT_SOURCES:
        rendered = source == "cushman-wakefield"
        expected = {"inventoryObserved": count, "detailObserved": count if rendered else 0,
                    "authoritativeInventoryFeed": 0 if rendered else count}
        if not isinstance(freshness, dict) or any(
            type(freshness.get(k)) is not int or freshness[k] != v for k, v in expected.items()
        ):
            return False
    return (
        isinstance(freshness, dict)
        and type(freshness.get("listings")) is int and freshness["listings"] == count
        and all(type(freshness.get(k)) is int and freshness[k] == 0
                for k in ("detailErrors", "staleInventoryObservations", "staleDetailObservations"))
    )


def _instant(value: Any) -> datetime:
    if not isinstance(value, str) or not value:
        raise ValueError("missing observation time")
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("observation time missing timezone")
    return stamp


def valid_rows(rows: list[Any], source: str, meta: dict, generation: str) -> bool:
    urls: set[str] = set()
    ids: set[str] = set()
    pilot = source in DEFAULT_SOURCES
    if pilot:
        started, finished = _instant(meta.get("startedAt")), _instant(meta.get("finishedAt"))
        fresh = meta.get("freshness")
        rendered = source == "cushman-wakefield"
        flag = "requireFreshPropertyDetails" if rendered else "requireFreshDetails"
        if (not generation or not isinstance(fresh, dict) or fresh.get("generationId") != generation
                or fresh.get(flag) is not True):
            return False
    for row in rows:
        if not isinstance(row, dict) or row.get("sourceKey") != source or row.get("transactionMode") != "sale":
            return False
        if row.get("detailError") or row.get("inventoryOnly") is not None:
            return False
        if pilot:
            identity = row.get("id")
            key = str(identity).strip() if type(identity) in (str, int) else ""
            if not key or key in ids:
                return False
            ids.add(key)
            provenance = row.get("freshnessProvenance")
            if (not isinstance(provenance, dict) or provenance.get("generationId") != generation
                    or provenance.get("cacheDisposition") != "live"
                    or provenance.get("detailScope") != ("detail_page" if rendered else "authoritative_inventory_feed")):
                return False
            inventory = _instant(row.get("inventoryObservedAt"))
            if not started <= inventory <= finished:
                return False
            if rendered and not inventory <= _instant(row.get("detailObservedAt")) <= finished:
                return False
        url = row.get("url")
        if not isinstance(url, str) or not url.strip() or url.strip() in urls:
            return False
        urls.add(url.strip())
    return True


def load(path: Path, source: str, max_items: int, rc: int, generation: str) -> list[str] | None:
    """Admit only successful, source-bound full-mode bounded samples."""
    if type(rc) is not int or rc != 0:
        return None
    try:
        artifact = json.loads(path.read_text())
        if not isinstance(artifact, dict):
            return None
        meta, rows, sources = artifact.get("runMeta"), artifact.get("listings"), artifact.get("sources")
        if not isinstance(meta, dict) or not isinstance(rows, list) or not 0 < len(rows) <= max_items:
            return None
        if (meta.get("mode") != "full" or meta.get("transactions") != ["sale"]
                or type(meta.get("maxItemsPerSource")) is not int
                or meta["maxItemsPerSource"] != max_items
                or meta.get("evidenceOnly") or meta.get("terminalCaptureFailure")):
            return None
        if not isinstance(sources, list) or len(sources) != 1 or not valid_source(sources[0], source, len(rows), max_items):
            return None
        if type(artifact.get("totalListings")) is not int or artifact["totalListings"] != len(rows):
            return None
        return listing_fingerprints(artifact) if valid_rows(rows, source, meta, generation) else None
    except (OSError, ValueError):
        return None


def trial_exit_code(results: dict[str, str], profiles: dict[str, Any]) -> int:
    """Partial comparisons and absent/error memory observations cannot pass."""
    outcome = memory_comparison(profiles, results)["verdict"]
    if (
        outcome == "not_comparable"
        and set(results.values()) <= {"same", "inconclusive"}
        and all(profiles[name].get("scrape_ok") is True for name, _ in PROFILES)
    ):
        return 3
    if outcome != "lower":
        return 1
    return 0 if set(DEFAULT_SOURCES) <= results.keys() else 3


def memory_evidence_valid(profile: dict[str, Any]) -> bool:
    available, peaks = profile.get("min_host_available_bytes"), profile.get("peak_bytes")
    samples, total = profile.get("samples"), profile.get("peak_total_bytes")
    return (
        type(available) is int and available >= 4 * 2**30
        and isinstance(peaks, dict) and set(peaks) == EXPECTED_SERVICES
        and all(type(value) is int and value > 0 for value in peaks.values())
        and type(samples) is int and samples >= CRE_TRIAL_MIN_MEMORY_SAMPLES
        and type(total) is int and max(peaks.values()) <= total <= sum(peaks.values())
        and type(profile.get("sample_errors")) is int and profile["sample_errors"] == 0
    )


def memory_comparison(profiles: dict[str, Any], results: dict[str, str]) -> dict[str, Any]:
    if not comparable_containers(profiles):
        return {"verdict": "invalid"}
    matched = bool(results) and all(value == "same" for value in results.values())
    for name, _ in PROFILES:
        profile = profiles.get(name, {})
        runs = profile.get("runs", {})
        matched = matched and profile.get("scrape_ok") is True
        if not runs or set(runs) != set(results) or not all(
            memory_evidence_valid(item) for item in [profile, *runs.values()]
        ):
            return {"verdict": "invalid"}
    baseline = profiles["baseline"]["peak_total_bytes"]
    repeat = profiles["baseline-repeat"]["peak_total_bytes"]
    lean = profiles["lean"]["peak_total_bytes"]
    minimum_savings = min(baseline, repeat) - lean
    baseline_spread = abs(baseline - repeat)
    outcome = "lower" if minimum_savings > baseline_spread else "savings_not_demonstrated"
    return {
        "verdict": outcome if matched else "not_comparable",
        "minimum_observed_savings_bytes": minimum_savings,
        "baseline_spread_bytes": baseline_spread,
    }


class TrialInterrupted(Exception):
    """Stop the measurement and unwind to a verified baseline."""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sources", default=",".join(DEFAULT_SOURCES))
    parser.add_argument("--max-items", type=int, default=10)
    parser.add_argument("--user", default="cre")
    parser.add_argument("--out-dir", type=Path, default=Path("/var/lib/cre-lean-trial"))
    parser.add_argument("--interval", type=float, default=CRE_TRIAL_SAMPLE_SECONDS)
    parser.add_argument("--run", action="store_true", help="execute (default prints the plan)")
    args = parser.parse_args(argv)
    if not 0 < args.interval < float("inf"):
        raise SystemExit("--interval must be finite and positive")
    if not 1 <= args.max_items <= 200:
        raise SystemExit("--max-items must be 1..200")
    sources = validate_sources(args.sources.split(","), launcher.cloud_eligible_source_keys())

    plan = [f"{name}: {' '.join(DOCKER)} compose {' '.join('-f ' + f for f in files)} up -d --no-build api; "
            f"collect {', '.join(sources)} (max {args.max_items} each) as {args.user}" for name, files in PROFILES]
    missing = sorted(set(DEFAULT_SOURCES) - set(sources))
    if missing:
        print("Diagnostic only. Missing pilot feeds: " + ", ".join(missing))
    print("Plan (fresh /v2/scrape per profile, no database or series units):")
    for step in plan:
        print("  " + step)
    if not args.run:
        print("Plan only. Re-run with --run on the trial server.")
        return 0
    if os.geteuid() != 0:
        raise SystemExit("run as root (it restarts the stack)")
    if _ids(args.user)[0] == 0:
        raise SystemExit("the test collector needs an unprivileged service user")
    require_local_docker()
    ensure_idle()

    hashes = {files: api_config_hash(files) for files in dict.fromkeys(files for _, files in PROFILES)}
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    out_dir = prepare_out_dir(args.out_dir) / stamp
    out_dir.mkdir(mode=0o700)
    report: dict[str, Any] = {
        "sources": sources, "max_items": args.max_items, "profiles": {},
        "memory_metric": "cgroup_v2_memory.current", "sample_interval_seconds": args.interval,
    }
    interrupted = None

    def interrupt(signum, _frame):
        nonlocal interrupted
        if interrupted is None:
            interrupted = signum

    def check_stop():
        if interrupted is not None:
            raise TrialInterrupted

    restore_needed = False

    def begin_change():
        nonlocal restore_needed
        check_stop()
        restore_needed = True

    handlers = {signum: signal.getsignal(signum) for signum in STOP_SIGNALS}
    try:
        for signum in STOP_SIGNALS:
            signal.signal(signum, interrupt)
        try:
            holds: dict[str, str] = {}
            for name, files in PROFILES:
                check_stop()
                if len(holds) == len(sources):
                    break
                replace_stack(files, begin_change)
                report["profiles"][name] = run_profile(name, files, sources, out_dir, args.user,
                                                       args.max_items, args.interval, hashes[files], check_stop, holds)
        except TrialInterrupted:
            pass
        except ComposeUnsettled:
            restore_needed = False
            raise
        finally:
            if restore_needed:
                # Protect restore subprocesses even after a foreground-group stop.
                mask = signal.pthread_sigmask(signal.SIG_BLOCK, STOP_SIGNALS)
                try:
                    original = report["profiles"].get("baseline", {}).get("containers")
                    restored = restore_baseline(hashes[BASE_FILES], original)
                    receipt = out_dir / "baseline-restore.json"
                    atomic_write_json(receipt, restored)
                    print(f"baseline restoration verified: {receipt}")
                except (Exception, SystemExit) as error:
                    reason = f" after {signal.Signals(interrupted).name}" if interrupted else ""
                    raise RuntimeError(f"baseline restoration could not be verified{reason}; keep the trial stopped") from error
                finally:
                    signal.pthread_sigmask(signal.SIG_SETMASK, mask)
    finally:
        for signum, handler in handlers.items():
            signal.signal(signum, handler)

    if interrupted is not None:
        print(f"trial interrupted by {signal.Signals(interrupted).name}", file=sys.stderr)
        return 128 + interrupted

    results = {}
    for source in sources:
        samples = []
        for name, _ in PROFILES:
            if name not in report["profiles"]:
                break
            run = report["profiles"][name]["runs"][source]
            if "held_by" in run or run["rc"] != 0:
                break
            samples.append(load(out_dir / name / f"{source}.json", source, args.max_items,
                                run["rc"], run["generation"]))
        results[source] = (
            verdict(*samples) if len(samples) == len(PROFILES) and None not in samples else "invalid"
        )
    report["exit_code"] = trial_exit_code(results, report["profiles"])
    report["missing_pilot_sources"] = missing
    report["pilot_qualified"] = report["exit_code"] == 0
    report["output"] = results
    report["held_by"] = holds
    report["memory_comparison"] = memory_comparison(report["profiles"], results)
    atomic_write_json(out_dir / "report.json", report)
    for name, prof in report["profiles"].items():
        print(f"{name}: scrape {prof['scrape_ok']}, peak simultaneous total {prof['peak_total_bytes'] / 2**30:.2f} GiB, "
              f"min host available {(prof['min_host_available_bytes'] or 0) / 2**30:.2f} GiB")
    for source, outcome in results.items():
        print(f"  {source}: {outcome}")
    print(f"memory: {report['memory_comparison']['verdict']}")
    print(f"pilot qualified: {report['pilot_qualified']}")
    print(f"report: {out_dir / 'report.json'}")
    return report["exit_code"]


if __name__ == "__main__":
    sys.exit(main())
