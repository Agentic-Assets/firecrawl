#!/usr/bin/env python3
"""Before-and-after check of the lean Firecrawl profile, for the trial server.

Runs the same cloud-eligible sources three times, back to back:

    baseline  ->  lean  ->  baseline again

For each run it brings the stack up with that profile's compose files, waits
for the loopback API, collects every source as the service user without a
database (``collect.ts --out``), and samples container memory (``docker
stats``) and host MemAvailable every few seconds. It then compares the
normalized listings: lean must match baseline. The second baseline measures
how much the live sites changed on their own; when the two baselines differ,
the result for those sources is "inconclusive", never "same".

It writes report.json and prints a summary. Exit 0 requires every selected
source to match with valid collection and memory evidence. Exit 1 means invalid
evidence or a mismatch. Exit 3 means at least one source was inconclusive.

Without ``--run`` it only prints the plan. It never touches the database, the
series units or the credentials file, and it leaves the stack on the baseline
profile when it finishes. Run it only during the supervised trial, before any
series timer is enabled (it restarts the stack).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

LINUX_DIR = Path(__file__).resolve().parent
COLLECTOR_DIR = LINUX_DIR.parent
REPO_ROOT = COLLECTOR_DIR.parents[2]
sys.path.insert(0, str(LINUX_DIR))

import cre_series_launcher as launcher

API_URL = "http://127.0.0.1:3002"
BASE_FILES = ("docker-compose.yaml", "docker-compose.loopback.yaml")
LEAN_FILE = str((LINUX_DIR / "docker-compose.lean.yaml").relative_to(REPO_ROOT))
PROFILES = (
    ("baseline", BASE_FILES),
    ("lean", (*BASE_FILES, LEAN_FILE)),
    ("baseline-repeat", BASE_FILES),
)
DEFAULT_SOURCES = ("cushman-wakefield", "lee-associates", "marcus-millichap", "svn")
# Run-specific fields that differ between two identical collections.
VOLATILE_KEY = re.compile(
    r"(At|_at|Time|time|timestamp|Timestamp|generation|Generation|duration|Duration|elapsed|"
    r"Elapsed|runId|run_id|requestId|request_id|generationId|generation_id|apiUrl|attempt)$"
)
UNITS = {"B": 1, "KiB": 2**10, "MiB": 2**20, "GiB": 2**30, "kB": 10**3, "MB": 10**6, "GB": 10**9}


# --------------------------------------------------------------------------- pure helpers
def parse_mem_usage(text: str) -> int:
    """Bytes used from a ``docker stats`` MemUsage cell such as '1.2GiB / 8GiB'."""
    used = text.split("/", 1)[0].strip()
    match = re.fullmatch(r"([0-9.]+)\s*([A-Za-z]+)", used)
    if not match or match.group(2) not in UNITS:
        raise ValueError(f"unparseable memory usage: {text!r}")
    return int(float(match.group(1)) * UNITS[match.group(2)])


def normalize(value: Any) -> Any:
    """Drop run-specific keys recursively; keep everything that describes a listing."""
    if isinstance(value, dict):
        return {k: normalize(v) for k, v in sorted(value.items()) if not VOLATILE_KEY.search(k)}
    if isinstance(value, list):
        return [normalize(v) for v in value]
    return value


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
class Sampler(threading.Thread):
    def __init__(self, interval: float) -> None:
        super().__init__(daemon=True)
        self.interval, self.stop_event = interval, threading.Event()
        self.peaks: dict[str, int] = {}
        self.min_available: int | None = None
        self.errors = 0

    def run(self) -> None:
        while not self.stop_event.is_set():
            try:
                out = subprocess.run(
                    ["docker", "stats", "--no-stream", "--format", "{{.Name}}\t{{.MemUsage}}"],
                    capture_output=True, text=True, timeout=30, check=True,
                ).stdout
                for line in out.splitlines():
                    name, usage = line.split("\t", 1)
                    self.peaks[name] = max(self.peaks.get(name, 0), parse_mem_usage(usage))
                available = mem_available()
                self.min_available = available if self.min_available is None else min(self.min_available, available)
            except (subprocess.SubprocessError, ValueError, OSError):
                self.errors += 1
            self.stop_event.wait(self.interval)


def mem_available() -> int:
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) * 1024
    raise OSError("MemAvailable missing")


def compose(files: tuple[str, ...], *args: str) -> None:
    argv = ["docker", "compose"]
    for name in files:
        argv += ["-f", name]
    subprocess.run([*argv, *args], cwd=REPO_ROOT, check=True, timeout=900)


def wait_for_api(timeout: float = 240.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(API_URL + "/", timeout=5):
                return
        except OSError:
            time.sleep(3)
    raise SystemExit("API did not answer on 127.0.0.1:3002")


def collect(source: str, out: Path, user: str, max_items: int) -> dict[str, Any]:
    started = time.monotonic()
    cmd = (
        f"cd {COLLECTOR_DIR} && FIRECRAWL_API_URL={API_URL} timeout 1800 npx tsx collect.ts "
        f"--source={source} --transaction=sale --max-items={max_items} --out={out}"
    )
    result = subprocess.run(["runuser", "-u", user, "--", "bash", "-c", cmd],
                            capture_output=True, text=True, check=False)
    (out.parent / f"{source}.log").write_text(result.stdout + result.stderr)
    return {"rc": result.returncode, "seconds": round(time.monotonic() - started, 1)}


def run_profile(name: str, files: tuple[str, ...], sources: list[str], out_dir: Path,
                user: str, max_items: int, interval: float) -> dict[str, Any]:
    compose((*BASE_FILES, LEAN_FILE), "stop")
    compose(files, "up", "-d", "--no-build", "api")
    wait_for_api()
    profile_dir = out_dir / name
    profile_dir.mkdir(parents=True, exist_ok=True)
    os.chown(profile_dir, *_ids(user))
    runs, peaks, available_samples = {}, {}, []
    errors = 0
    for source in sources:
        sampler = Sampler(interval)
        sampler.start()
        try:
            run = collect(source, profile_dir / f"{source}.json", user, max_items)
        finally:
            sampler.stop_event.set()
            sampler.join()
        run.update(peak_bytes=sampler.peaks, min_host_available_bytes=sampler.min_available,
                   sample_errors=sampler.errors)
        runs[source] = run
        for container, peak in sampler.peaks.items():
            peaks[container] = max(peaks.get(container, 0), peak)
        if sampler.min_available is not None:
            available_samples.append(sampler.min_available)
        errors += sampler.errors
    return {"compose_files": list(files), "runs": runs, "peak_bytes": peaks,
            "peak_total_bytes": sum(peaks.values()),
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
    # An intentional max-items sample is allowed, a short partial result is not.
    if type(record.get("truncated")) is not bool or (record["truncated"] and count != max_items):
        return False
    if type(record.get("listingsCollected")) is not int or record["listingsCollected"] != count:
        return False
    freshness = record.get("freshness")
    return (
        isinstance(freshness, dict)
        and type(freshness.get("listings")) is int and freshness["listings"] == count
        and all(type(freshness.get(k)) is int and freshness[k] == 0
                for k in ("detailErrors", "staleInventoryObservations", "staleDetailObservations"))
    )


def valid_rows(rows: list[Any], source: str) -> bool:
    urls: set[str] = set()
    for row in rows:
        if not isinstance(row, dict) or row.get("sourceKey") != source or row.get("transactionMode") != "sale":
            return False
        if row.get("detailError") or row.get("inventoryOnly") is not None:
            return False
        url = row.get("url")
        if not isinstance(url, str) or not url.strip() or url in urls:
            return False
        urls.add(url)
    return True


def load(path: Path, source: str, max_items: int, rc: int) -> list[str] | None:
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
        return listing_fingerprints(artifact) if valid_rows(rows, source) else None
    except (OSError, ValueError):
        return None


def trial_exit_code(results: dict[str, str], profiles: dict[str, Any]) -> int:
    """Partial comparisons and absent/error memory observations cannot pass."""
    for name, _ in PROFILES:
        profile = profiles.get(name, {})
        runs = profile.get("runs", {})
        if set(runs) != set(results):
            return 1
        observations = [profile, *runs.values()]
        if any(not memory_evidence_valid(observation) for observation in observations):
            return 1
    if not results or any(value not in ("same", "inconclusive") for value in results.values()):
        return 1
    return 3 if "inconclusive" in results.values() else 0


def memory_evidence_valid(profile: dict[str, Any]) -> bool:
    available, peaks = profile.get("min_host_available_bytes"), profile.get("peak_bytes")
    return (
        type(available) is int and available >= 4 * 2**30
        and isinstance(peaks, dict) and bool(peaks)
        and all(type(value) is int and value > 0 for value in peaks.values())
        and type(profile.get("sample_errors")) is int and profile["sample_errors"] == 0
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sources", default=",".join(DEFAULT_SOURCES))
    parser.add_argument("--max-items", type=int, default=10)
    parser.add_argument("--user", default="cre")
    parser.add_argument("--out-dir", type=Path, default=Path("/srv/cre/lean-ab"))
    parser.add_argument("--interval", type=float, default=2.0)
    parser.add_argument("--run", action="store_true", help="execute (default prints the plan)")
    args = parser.parse_args(argv)
    if not 0 < args.interval < float("inf"):
        raise SystemExit("--interval must be finite and positive")
    if not 1 <= args.max_items <= 200:
        raise SystemExit("--max-items must be 1..200")
    sources = validate_sources(args.sources.split(","), launcher.cloud_eligible_source_keys())

    plan = [f"{name}: docker compose {' '.join('-f ' + f for f in files)} up -d --no-build api; "
            f"collect {', '.join(sources)} (max {args.max_items} each) as {args.user}" for name, files in PROFILES]
    print("Plan (stack restarts between steps; no database, no series units):")
    for step in plan:
        print("  " + step)
    if not args.run:
        print("Plan only. Re-run with --run on the trial server.")
        return 0
    if os.geteuid() != 0:
        raise SystemExit("run as root (it restarts the stack)")

    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    out_dir = args.out_dir / stamp
    out_dir.mkdir(parents=True)
    report: dict[str, Any] = {"sources": sources, "max_items": args.max_items, "profiles": {}}
    try:
        for name, files in PROFILES:
            report["profiles"][name] = run_profile(name, files, sources, out_dir, args.user,
                                                   args.max_items, args.interval)
    finally:
        compose(BASE_FILES + (LEAN_FILE,), "stop")
        compose(BASE_FILES, "up", "-d", "--no-build", "api")

    results = {}
    for source in sources:
        samples = [load(out_dir / name / f"{source}.json", source, args.max_items,
                        report["profiles"][name]["runs"][source]["rc"]) for name, _ in PROFILES]
        results[source] = "invalid" if any(sample is None for sample in samples) else verdict(*samples)
    report["exit_code"] = trial_exit_code(results, report["profiles"])
    report["output"] = results
    (out_dir / "report.json").write_text(json.dumps(report, indent=2))
    for name, _ in PROFILES:
        prof = report["profiles"][name]
        print(f"{name}: peak total {prof['peak_total_bytes'] / 2**30:.2f} GiB, "
              f"min host available {(prof['min_host_available_bytes'] or 0) / 2**30:.2f} GiB")
    for source, outcome in results.items():
        print(f"  {source}: {outcome}")
    print(f"report: {out_dir / 'report.json'}")
    return report["exit_code"]


if __name__ == "__main__":
    sys.exit(main())
