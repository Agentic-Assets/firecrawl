"""Offline tests for linux/lean_ab_trial.py (the trial-server lean check).

Run the comparison helpers, the plan and a simulated trial. Real stack
restarts and collections belong on the supervised trial server.
"""

from __future__ import annotations

import json
import signal
import subprocess
import sys
from pathlib import Path

import pytest

LINUX_DIR = Path(__file__).resolve().parents[1] / "linux"
sys.path.insert(0, str(LINUX_DIR))

import lean_ab_trial as ab


def test_normalize_drops_only_run_specific_keys() -> None:
    row = {"address": "1 Main St", "price": 100, "inventoryObservedAt": "x", "detailObservedAt": "y",
           "freshnessProvenance": {"generationId": "g", "validatedAt": "z", "observedAt": "y",
                                   "cacheDisposition": "live"},
           "rawProvider": {"updatedAt": "source date", "observedAt": "property date", "leaseDuration": 5}}
    assert ab.normalize(row) == {"address": "1 Main St", "price": 100,
        "freshnessProvenance": {"cacheDisposition": "live"}, "rawProvider": row["rawProvider"]}


def test_fingerprints_ignore_order_and_run_metadata() -> None:
    a = {"runMeta": {"startedAt": "1"}, "listings": [{"id": 1, "inventoryObservedAt": "a"}, {"id": 2}]}
    b = {"runMeta": {"startedAt": "2"}, "listings": [{"id": 2}, {"id": 1, "inventoryObservedAt": "b"}]}
    assert ab.listing_fingerprints(a) == ab.listing_fingerprints(b)
    assert ab.listing_fingerprints(a) != ab.listing_fingerprints({"listings": [{"id": 1}, {"id": 3}]})


@pytest.mark.parametrize(
    ("baseline", "lean", "repeat", "expected"),
    [
        (["a"], ["a"], ["a"], "same"),
        (["a"], ["b"], ["a"], "different"),
        (["a"], None, ["a"], "missing"),
        (["a"], ["a"], ["b"], "inconclusive"),  # the site changed between baselines
        (None, ["a"], ["a"], "inconclusive"),
    ],
)
def test_verdict(baseline, lean, repeat, expected) -> None:
    assert ab.verdict(baseline, lean, repeat) == expected


def test_sources_must_be_cloud_eligible() -> None:
    eligible = ab.launcher.cloud_eligible_source_keys()
    assert set(ab.DEFAULT_SOURCES) <= set(eligible)
    for blocked in sorted(ab.launcher.CLOUD_BLOCKED_SOURCE_KEYS):
        with pytest.raises(SystemExit, match="not cloud-eligible"):
            ab.validate_sources([blocked], eligible)


def test_plan_only_touches_nothing(monkeypatch, capsys) -> None:
    def refuse(*args, **kwargs):
        raise AssertionError(f"plan mode ran a command: {args}")

    monkeypatch.setattr(subprocess, "run", refuse)
    assert ab.main(["--sources", "svn,savills"]) == 0
    out = capsys.readouterr().out
    assert "Plan only" in out and "docker-compose.lean.yaml" in out
    assert out.count("up -d --no-build api") == 3


def test_trial_admits_default_docker_socket(monkeypatch):
    monkeypatch.setenv("DOCKER_CONTEXT", "default")
    monkeypatch.setenv("DOCKER_HOST", ab.LOCAL_DOCKER_HOST)

    def inspect(argv, **kwargs):
        assert kwargs["cwd"] == ab.REPO_ROOT
        assert argv[:4] == ["docker", "context", "inspect", "--format"]
        return f"default\t{ab.LOCAL_DOCKER_HOST}\n"

    monkeypatch.setattr(subprocess, "check_output", inspect)
    ab.require_local_docker()


@pytest.mark.parametrize(("override", "context"), [
    (("DOCKER_HOST", "ssh://trial.example"), None),
    (("DOCKER_CONTEXT", "remote"), None),
    (None, "other-context\tunix:///var/run/docker.sock"),
    (None, "default\ttcp://127.0.0.1:2375"),
])
def test_trial_refuses_other_docker_endpoints_before_preflight(monkeypatch, override, context):
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    if override is not None:
        monkeypatch.setenv(*override)
    monkeypatch.setattr(ab.os, "geteuid", lambda: 0)
    monkeypatch.setattr(ab, "_ids", lambda user: (123, 123))
    monkeypatch.setattr(ab, "ensure_idle", lambda: pytest.fail("unsafe Docker target passed preflight"))

    def inspect(argv, **kwargs):
        assert context is not None
        assert kwargs["cwd"] == ab.REPO_ROOT
        assert argv[:4] == ["docker", "context", "inspect", "--format"]
        return context

    monkeypatch.setattr(subprocess, "check_output", inspect)
    with pytest.raises(SystemExit, match="requires the default Docker context"):
        ab.main(["--run"])


def test_lean_overlay_keeps_to_reviewed_settings() -> None:
    text = (LINUX_DIR / "docker-compose.lean.yaml").read_text(encoding="utf-8")
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert code.split() == ["services:", "api:", "environment:", "NUQ_WORKER_COUNT:", '"0"']
    assert "docker-compose.lean" not in (LINUX_DIR / "provision_host.sh").read_text(encoding="utf-8")


def test_trial_script_never_touches_database_or_units() -> None:
    text = (LINUX_DIR / "lean_ab_trial.py").read_text(encoding="utf-8")
    for forbidden in ("POSTGRES", "install_systemd", '"cre_ingest.py"', '"systemctl", "enable"',
                      '"systemctl", "start"', '"systemctl", "stop"', "credentials"):
        assert forbidden not in text.split('"""', 2)[2]


def valid_sample(source="svn", generation="test"):
    rendered = source == "cushman-wakefield"
    stamp = "2026-12-01T10:00:00Z"
    return {
        "runMeta": {"mode": "full", "transactions": ["sale"], "maxItemsPerSource": 2,
                    "startedAt": stamp, "finishedAt": "2026-12-01T10:01:00Z",
                    "freshness": {"generationId": generation, "requireFreshDetails": not rendered,
                                  "requireFreshPropertyDetails": rendered}},
        "sources": [{"sourceKey": source, "transaction": "sale", "supported": True,
                     "listingsCollected": 2, "truncated": True,
                     "freshness": {"listings": 2, "detailErrors": 0, "staleInventoryObservations": 0,
                                   "staleDetailObservations": 0, "inventoryObserved": 2,
                                   "detailObserved": 2 if rendered else 0,
                                   "authoritativeInventoryFeed": 0 if rendered else 2}}],
        "listings": [{"sourceKey": source, "transactionMode": "sale", "id": n, "url": f"https://example.org/{n}",
                      "inventoryObservedAt": stamp, "detailObservedAt": stamp if rendered else None,
                      "freshnessProvenance": {"generationId": generation, "cacheDisposition": "live",
                          "detailScope": "detail_page" if rendered else "authoritative_inventory_feed"}}
                     for n in range(2)],
        "totalListings": 2,
    }


def test_load_accepts_intentional_bounded_sample(tmp_path):
    path = tmp_path / "sample.json"
    path.write_text(json.dumps(valid_sample()))
    assert len(ab.load(path, "svn", 2, 0, "test")) == 2


@pytest.mark.parametrize("mutation", [
    lambda a: a.update(listings=[]),
    lambda a: a["listings"][0].update(id=" 1 "),
    lambda a: a["listings"][0].update(id=False),
    lambda a: a["listings"][0].pop("inventoryObservedAt"),
    lambda a: a["listings"][0].update(inventoryObservedAt="2026-12-01T09:59:59Z"),
    lambda a: a["listings"][0]["freshnessProvenance"].update(generationId="prior"),
    lambda a: a["listings"][0]["freshnessProvenance"].update(cacheDisposition="generation_cache"),
    lambda a: a["sources"][0]["freshness"].update(inventoryObserved=1),
    lambda a: a["listings"][0].update(brokerIds=[0]),
    lambda a: a["listings"][0].update(inventoryOnly=True),
    lambda a: a["sources"][0]["freshness"].update(detailErrors=1),
    lambda a: a["sources"][0]["freshness"].update(staleDetailObservations=1),
    lambda a: a.update(sources=[]),
    lambda a: a.update(totalListings=99),
    lambda a: a["runMeta"].update(evidenceOnly=True),
    lambda a: a["runMeta"].update(terminalCaptureFailure=True),
    lambda a: a["runMeta"].update(mode="monitor"),
    lambda a: a["runMeta"].update(maxItemsPerSource=3),
    lambda a: a["sources"][0].update(error="failed"),
    lambda a: a["sources"][0].update(supported=False),
    lambda a: a["sources"][0].update(sourceKey="other"),
    lambda a: a["sources"][0].update(listingsCollected=1),
    lambda a: a["sources"][0].update(retainedObservations=[{}]),
    lambda a: a["listings"][0].update(sourceKey="other"),
    lambda a: a.update(listings=[{}]),
    lambda a: a["listings"][0].pop("url"),
    lambda a: a["listings"][0].update(url=a["listings"][1]["url"]),
])
def test_load_rejects_invalid_or_partial_artifacts(tmp_path, mutation):
    sample = valid_sample()
    mutation(sample)
    path = tmp_path / "sample.json"
    path.write_text(json.dumps(sample))
    assert ab.load(path, "svn", 2, 0, "test") is None


@pytest.mark.parametrize("payload", ["{}", "[]", "null", "{invalid"])
def test_load_rejects_malformed_payload(tmp_path, payload):
    path = tmp_path / "sample.json"
    path.write_text(payload)
    assert ab.load(path, "svn", 2, 0, "test") is None


@pytest.mark.parametrize("rc", [1, -9, None, False])
def test_load_rejects_unsuccessful_exit_even_with_matching_output(tmp_path, rc):
    path = tmp_path / "sample.json"
    path.write_text(json.dumps(valid_sample()))
    assert ab.load(path, "svn", 2, rc, "test") is None


def profile_containers(name):
    api_id, workers = {"baseline": (1, ""), "lean": (2, "0"), "baseline-repeat": (3, "5")}[name]
    containers = {
        f"{number:064x}": (service, "stable-start", "0", f"sha256:{number:064x}", "")
        for number, service in enumerate(sorted(ab.EXPECTED_SERVICES - {"api"}), start=4)
    }
    containers[f"{api_id:064x}"] = ("api", f"api-start-{name}", "0", f"sha256:{1:064x}", workers)
    return containers


def profiles_with_memory(sources=("svn",)):
    def observation(name):
        peak = {"baseline": 100, "lean": 60, "baseline-repeat": 110}[name]
        return {"min_host_available_bytes": 4 * 2**30, "peak_bytes": dict.fromkeys(ab.EXPECTED_SERVICES, peak),
                "peak_total_bytes": 5 * peak, "sample_errors": 0, "samples": 2}
    return {
        name: {
            **observation(name),
            "containers": profile_containers(name),
            "scrape_ok": True,
            "runs": {source: observation(name) for source in sources},
        }
        for name, _ in ab.PROFILES
    }


def test_one_match_and_five_inconclusive_cannot_pass():
    results = {"svn": "same", **{f"other-{n}": "inconclusive" for n in range(5)}}
    assert ab.trial_exit_code(results, profiles_with_memory(results)) == 3
    assert ab.trial_exit_code({"svn": "inconclusive"}, profiles_with_memory()) == 3
    assert ab.trial_exit_code({"svn": "same"}, profiles_with_memory()) == 3
    full = dict.fromkeys(ab.DEFAULT_SOURCES, "same")
    profiles = profiles_with_memory(full)
    assert ab.trial_exit_code(full, profiles) == 0
    for name in profiles:
        profiles[name]["scrape_ok"] = False
        assert ab.trial_exit_code(full, profiles) == 1
        profiles[name]["scrape_ok"] = True


@pytest.mark.parametrize("change", [
    {"min_host_available_bytes": None}, {"min_host_available_bytes": 4 * 2**30 - 1},
    {"min_host_available_bytes": float("nan")}, {"peak_bytes": {}},
    {"peak_bytes": {"api": 10, "unrelated": 10}}, {"samples": 1}, {"peak_total_bytes": 301},
    {"peak_bytes": {"api": None}}, {"peak_bytes": {"api": 0}}, {"sample_errors": 1}, {"sample_errors": None},
])
def test_missing_or_invalid_memory_cannot_pass(change):
    profiles = profiles_with_memory()
    profiles["lean"].update(change)
    results = {"svn": "same"}
    assert ab.trial_exit_code(results, profiles) == 1
    assert ab.memory_comparison(profiles, results)["verdict"] == "invalid"


@pytest.mark.parametrize("results", [{}, {"svn": "different"}, {"svn": "invalid"}, {"svn": "missing"}])
def test_failed_results_cannot_pass(results):
    assert ab.trial_exit_code(results, profiles_with_memory()) == 1


def test_each_selected_source_requires_telemetry():
    profiles = profiles_with_memory()
    profiles["lean"]["runs"]["svn"]["peak_bytes"] = {}
    assert ab.trial_exit_code({"svn": "same"}, profiles) == 1


@pytest.mark.parametrize("fault", ["missing", "api-image", "api-id", "workers", "dependency-id", "dependency-state"])
def test_unmatched_container_profiles_invalidate_memory(fault):
    results = dict.fromkeys(ab.DEFAULT_SOURCES, "same")
    profiles = profiles_with_memory(results)
    lean = profiles["lean"]["containers"]
    api = f"{2:064x}"
    dependency = f"{4:064x}"
    if fault == "missing":
        profiles["lean"].pop("containers")
    elif fault == "api-image":
        lean[api] = (*lean[api][:3], f"sha256:{99:064x}", "0")
    elif fault == "api-id":
        lean[f"{1:064x}"] = lean.pop(api)
    elif fault == "workers":
        lean[api] = (*lean[api][:4], "5")
    elif fault == "dependency-id":
        lean[f"{99:064x}"] = lean.pop(dependency)
    else:
        service, _, restarts, image, workers = lean[dependency]
        lean[dependency] = (service, "different-start", restarts, image, workers)

    assert ab.trial_exit_code(results, profiles) == 1
    assert ab.memory_comparison(profiles, results)["verdict"] == "invalid"


def test_savings_must_exceed_baseline_run_to_run_spread():
    profiles = profiles_with_memory()
    results = {"svn": "same"}
    assert ab.memory_comparison(profiles, results) == {
        "verdict": "lower", "minimum_observed_savings_bytes": 200, "baseline_spread_bytes": 50,
    }
    profiles["lean"]["peak_total_bytes"] = 460
    profiles["lean"]["peak_bytes"] = dict.fromkeys(ab.EXPECTED_SERVICES, 100)
    assert ab.trial_exit_code(results, profiles) == 1
    assert ab.memory_comparison(profiles, results)["verdict"] == "savings_not_demonstrated"


@pytest.mark.parametrize("systemd", [True, False])
def test_live_samples_exclude_post_exit_sweeps_and_keep_simultaneous_peaks(tmp_path, monkeypatch, systemd):
    ids = {f"{n:064x}": name for n, name in enumerate(sorted(ab.EXPECTED_SERVICES))}
    paths = {}
    for container, service in ids.items():
        group = (tmp_path / "system.slice" / f"docker-{container}.scope" if systemd
                 else tmp_path / "docker" / container)
        group.mkdir(parents=True)
        paths[service] = group / "memory.current"
        paths[service].write_text("100")
    monkeypatch.setattr(ab, "CGROUP_ROOT", tmp_path)
    sampler = ab.Sampler(ab.CRE_TRIAL_SAMPLE_SECONDS, ab.memory_files(ids))
    available = iter([10, 20, 1])
    monkeypatch.setattr(ab, "mem_available", lambda: next(available))

    class Worker:
        count = 0

        def poll(self):
            return 0 if self.count == 3 else None

        def wait(self, timeout):
            assert timeout == ab.CRE_TRIAL_SAMPLE_SECONDS
            self.count += 1
            for name, path in paths.items():
                busy = ("api", "playwright-service", "redis")[self.count - 1]
                path.write_text("200" if name == busy else "100")
            raise subprocess.TimeoutExpired([], timeout)

    sampler.measure(Worker())
    assert sum(sampler.peaks.values()) == 700
    assert sampler.peak_total_bytes == 600
    assert sampler.min_available == 10
    assert sampler.samples == 2 and sampler.errors == 0
    paths["api"].unlink()
    with pytest.raises(ValueError, match="cgroup"):
        ab.memory_files(ids)


def test_missing_or_failed_live_measurement_never_counts(tmp_path, monkeypatch):
    from unittest.mock import Mock

    ids = {f"{n:064x}": name for n, name in enumerate(sorted(ab.EXPECTED_SERVICES))}
    monkeypatch.setattr(ab, "CGROUP_ROOT", tmp_path)
    for container in ids:
        path = tmp_path / "docker" / container
        path.mkdir(parents=True)
        (path / "memory.current").write_text("100")
    sampler = ab.Sampler(ab.CRE_TRIAL_SAMPLE_SECONDS, ab.memory_files(ids))
    (path / "memory.current").write_text("bad")
    worker = Mock()
    worker.wait.side_effect = [subprocess.TimeoutExpired([], 1), 0]
    worker.poll.return_value = None
    sampler.measure(worker)
    assert sampler.errors == 1 and sampler.samples == 0 and sampler.peaks == {}
    worker.wait.side_effect = [0]
    sampler.measure(worker)
    assert sampler.samples == 0


@pytest.mark.parametrize(("profile", "workers", "accepted"), [
    ("baseline", "", True), ("baseline", "5", True), ("baseline", "0", False),
    ("lean", "0", True), ("lean", "", False), ("lean", "5", False),
])
def test_container_inventory_reconciles_running_labels_and_worker_setting(monkeypatch, profile, workers, accepted):
    names = sorted(ab.EXPECTED_SERVICES)
    ids = [f"{i:064x}" for i in range(1, 6)]
    images = [f"sha256:{i:064x}" for i in range(11, 16)]
    expected = {
        container: (name, "started", "0", image, workers if name == "api" else "")
        for container, name, image in zip(ids, names, images, strict=True)
    }
    api_hash = "a" * 64
    published = '{"3002/tcp":null,"3003/tcp":[{"HostIp":"127.0.0.1","HostPort":"3002"}]}'
    inspected = [
        f"{container}\t{name}\ttrue\t{api_hash}\t{started}\t{restarts}\tfalse\t{image}"
        f"\t{published if name == 'api' else '{}'}\t{setting}"
        for container, (name, started, restarts, image, setting) in expected.items()
    ]
    outputs = iter(["\n".join(ids), "\n".join(inspected), "\n".join(ids[:-1])])
    commands = []

    def command(argv, **kwargs):
        assert kwargs["cwd"] == ab.REPO_ROOT
        commands.append(argv)
        return next(outputs)

    monkeypatch.setattr(subprocess, "check_output", command)
    files = dict(ab.PROFILES)[profile]
    if accepted:
        assert ab.running_containers(files, api_hash) == expected
    else:
        with pytest.raises(ValueError):
            ab.running_containers(files, api_hash)
    assert all(cmd[:3] == ["docker", "--host", ab.LOCAL_DOCKER_HOST] for cmd in commands)
    assert commands[0][-5:] == names
    assert commands[1][-5:] == ids
    assert "json .NetworkSettings.Ports" in commands[1][-6]
    with pytest.raises(ValueError, match="five services"):
        ab.running_containers(files, api_hash)


@pytest.mark.parametrize("fault", ["stopped", "changed-config"])
def test_trial_rejects_changed_api_after_compose_ps(monkeypatch, fault):
    ids = [f"{i:064x}" for i in range(5)]
    running = "false" if fault == "stopped" else "true"
    config = "b" * 64 if fault == "changed-config" else "a" * 64
    port = {"host_ip": "127.0.0.1", "published": "3002", "protocol": "tcp"}
    config_json = json.dumps({"services": {"api": {"ports": [port]}}})
    outputs = iter([config_json, "api " + "a" * 64, "\n".join(ids),
                    f"{ids[0]}\tapi\t{running}\t{config}\tstarted\t0\tfalse\timage\t{{}}\t5"])
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: next(outputs))
    pinned = ab.api_config_hash(ab.BASE_FILES)
    with pytest.raises(ValueError, match="trial container failed|trial API configuration"):
        ab.running_containers(ab.BASE_FILES, pinned)


def test_wrong_lean_port_stops_before_first_compose_up(monkeypatch, tmp_path):
    monkeypatch.setattr(ab.os, "geteuid", lambda: 0)
    monkeypatch.setattr(ab, "_ids", lambda user: (123, 123))
    monkeypatch.setattr(ab, "require_local_docker", lambda: None)
    monkeypatch.setattr(ab, "ensure_idle", lambda: None)
    monkeypatch.setattr(ab, "compose", lambda *args: pytest.fail("changed stack before checking lean"))

    def config(argv, **kwargs):
        assert argv[:3] == ["docker", "--host", ab.LOCAL_DOCKER_HOST]
        if "--hash" in argv:
            return "api " + "a" * 64
        port = "3003" if ab.LEAN_FILE in argv else "3002"
        mapping = {"host_ip": "127.0.0.1", "published": port, "protocol": "tcp"}
        return json.dumps({"services": {"api": {"ports": [mapping]}}})

    monkeypatch.setattr(subprocess, "check_output", config)
    with pytest.raises(ValueError, match="Compose API must publish"):
        ab.main(["--run", "--out-dir", str(tmp_path)])


@pytest.mark.parametrize(("container_port", "bindings"), [
    ("3002/tcp", None),
    ("3002/tcp", [{"HostIp": "127.0.0.1", "HostPort": "3003"}]),
    ("3002/tcp", [{"HostIp": "0.0.0.0", "HostPort": "3002"}]),
    ("3002/udp", [{"HostIp": "127.0.0.1", "HostPort": "3002"}]),
    ("3002/tcp", [{"HostIp": "127.0.0.1", "HostPort": "3002"},
                  {"HostIp": "0.0.0.0", "HostPort": "3003"}]),
])
def test_trial_rejects_api_without_exact_local_tcp_publication(monkeypatch, container_port, bindings):
    ids = [f"{i:064x}" for i in range(5)]
    pinned = "a" * 64
    ports = json.dumps({container_port: bindings})
    outputs = iter(["\n".join(ids),
                    f"{ids[0]}\tapi\ttrue\t{pinned}\tstarted\t0\tfalse\timage\t{ports}\t5"])
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: next(outputs))
    with pytest.raises(ValueError, match="must publish TCP at 127.0.0.1:3002"):
        ab.running_containers(ab.BASE_FILES, pinned)


@pytest.mark.parametrize("rc", [0, 104, 105])
def test_collection_uses_unprivileged_argv_and_private_handoff(monkeypatch, tmp_path, rc):
    from unittest.mock import MagicMock

    commands = []
    monkeypatch.setattr(ab, "_ids", lambda user: (123, 123))
    monkeypatch.setattr(ab.os, "chown", lambda *a: None)
    output = tmp_path / "path with spaces" / "sample.json"
    output.parent.mkdir()

    def command(argv, **kwargs):
        commands.append(argv)
        assert kwargs["start_new_session"] is True
        if "collect.ts" in argv:
            staged = next(arg.split("=", 1)[1] for arg in argv if arg.startswith("--out="))
            assert Path(staged).parent != output.parent
            assert kwargs["stdout"].name == str(output.with_suffix(".log"))
            return subprocess.CompletedProcess(argv, 0)
        return subprocess.CompletedProcess(argv, 0, stdout=b'{"listings":[]}')

    worker = MagicMock(returncode=rc)
    worker.__enter__.return_value = worker

    def start(argv, **kwargs):
        command(argv, **kwargs)
        return worker

    sampler = MagicMock()
    sampler.measure.side_effect = lambda proc: commands.append("measured")
    monkeypatch.setattr(subprocess, "Popen", start)
    monkeypatch.setattr(subprocess, "run", command)
    run = ab.collect("svn", output, "cre", 10, sampler)
    sampler.measure.assert_called_once_with(worker)
    assert commands.pop(1) == "measured"
    assert run["rc"] == rc
    assert f"CRE_REFRESH_GENERATION={run['generation']}" in commands[0]
    assert f"BUILDOUT_CACHE_DIR=/tmp/{run['generation']}/cache" in commands[0]
    assert "CRE_REQUIRE_FRESH_DETAILS=1" in commands[0]
    assert all(argv[:4] == ["runuser", "-u", "cre", "--"] and "bash" not in argv for argv in commands)
    saved = output if not rc else output.with_suffix(".rejected.json")
    assert bool(run.get("rejected_saved")) == (rc != 0)
    assert output.exists() == (rc == 0)
    assert saved.read_bytes() == b'{"listings":[]}'


@pytest.mark.parametrize("shape", ["regular", "symlink", "hardlink", "fifo", "directory-link", "oversize"])
def test_staged_artifact_reader_binds_directory_and_readable_regular_file(tmp_path, shape):
    staging = tmp_path / "staging"
    staging.mkdir()
    artifact = staging / "artifact.json"
    original = tmp_path / "outside.json"
    original.write_bytes(b"fixture")
    if shape == "symlink":
        artifact.symlink_to(original)
    elif shape == "hardlink":
        ab.os.link(original, artifact)
    elif shape == "fifo":
        ab.os.mkfifo(artifact)
    else:
        artifact.write_bytes(b"fixture")
    if shape == "directory-link":
        alias = tmp_path / "alias"
        alias.symlink_to(staging, target_is_directory=True)
        staging = alias
    result = subprocess.run(
        [sys.executable, "-I", "-c", ab.READ_STAGED_ARTIFACT, str(staging), "1" if shape == "oversize" else "64"],
        capture_output=True, timeout=3, check=False,
    )
    if shape == "regular":
        assert (result.returncode, result.stdout) == (0, b"fixture")
    else:
        assert result.returncode != 0 and result.stdout == b""


@pytest.mark.parametrize("installed", [False, True])
def test_idle_check_allows_no_matching_units_or_disabled_series_timer(monkeypatch, installed):
    def check_output(argv, **kwargs):
        if argv[:2] == ["systemctl", "list-units"]:
            rows = "unrelated.timer loaded active waiting Daily unrelated job\n"
            if installed:
                rows += "cre-series-pilot.service loaded inactive dead CRE series\n"
            return rows
        if argv[:2] == ["systemctl", "list-unit-files"]:
            if any(not arg.startswith("--") for arg in argv[2:]):
                # Ubuntu's systemd returns 1 for a glob with no matching rows.
                raise subprocess.CalledProcessError(1, argv)
            assert "--state=enabled,enabled-runtime" not in argv
            rows = "unrelated.timer enabled enabled\n"
            if installed:
                rows += "cre-series-pilot.service enabled enabled\ncre-series-pilot.timer disabled enabled\n"
            return rows
        assert argv == ["ps", "-eo", "args="]
        return ""

    commands = []
    monkeypatch.setattr(ab.subprocess, "check_output", check_output)
    monkeypatch.setattr(ab, "observe_writer_lock", lambda path: "absent")
    monkeypatch.setattr(ab, "compose", lambda *args: commands.append(args))
    ab.replace_stack(ab.BASE_FILES)
    assert commands == [(ab.BASE_FILES, "up", "-d", "--no-build", "api")]


@pytest.mark.parametrize("unsafe", [
    "active", "draining", "active-timer", "enabled", "enabled-runtime", "process", "locked", "uncertain",
])
def test_refuses_stack_transition_before_compose(monkeypatch, unsafe):
    units = {
        "active": "cre-series-pilot.service loaded active running\n",
        "draining": "cre-series-pilot.service loaded deactivating stop-sigterm\n",
        "active-timer": "cre-series-pilot.timer loaded active waiting\n",
    }
    timer = f"cre-series-pilot.timer {unsafe} enabled\n" if unsafe in {"enabled", "enabled-runtime"} else ""
    process = "python3 /srv/cre/firecrawl/cre_checkpoint_series.py --sources svn\n" if unsafe == "process" else ""
    responses = [units.get(unsafe, ""), timer, process]
    commands = []
    monkeypatch.setattr(ab.subprocess, "check_output", lambda *a, **kw: responses.pop(0))
    authority = {"locked": "armed-visible", "uncertain": "unsafe"}.get(unsafe, "absent")
    monkeypatch.setattr(ab, "observe_writer_lock", lambda path: authority)
    monkeypatch.setattr(ab, "compose", lambda *a: commands.append(a))
    with pytest.raises(SystemExit):
        ab.replace_stack(ab.BASE_FILES)
    assert not commands


@pytest.mark.parametrize("failed_command", ["list-units", "list-unit-files"])
def test_systemctl_failure_refuses_stack_transition(monkeypatch, failed_command):
    def check_output(argv, **kwargs):
        if argv[1] == failed_command:
            raise subprocess.CalledProcessError(1, argv)
        return ""

    commands = []
    monkeypatch.setattr(ab.subprocess, "check_output", check_output)
    monkeypatch.setattr(ab, "compose", lambda *args: commands.append(args))
    with pytest.raises(subprocess.CalledProcessError):
        ab.replace_stack(ab.BASE_FILES)
    assert not commands


@pytest.mark.parametrize("truncated", [False, True])
def test_short_sample_rejected(tmp_path, truncated):
    sample = valid_sample()
    sample["sources"][0]["truncated"] = truncated
    sample["listings"] = sample["listings"][:1]
    sample["sources"][0]["listingsCollected"] = 1
    sample["sources"][0]["freshness"]["listings"] = 1
    sample["totalListings"] = 1
    path = tmp_path / "sample.json"
    path.write_text(json.dumps(sample))
    assert ab.load(path, "svn", 2, 0, "test") is None


def test_pilot_plan_is_pinned_and_repeated_sources_are_refused():
    assert ab.DEFAULT_SOURCES == ("cushman-wakefield", "lee-associates", "svn")
    with pytest.raises(SystemExit, match="duplicate"):
        ab.main(["--sources", "svn,svn"])


def test_failed_marcus_detail_is_invalid_even_when_the_collector_exits_zero(tmp_path):
    sample = valid_sample()
    sample["sources"][0]["sourceKey"] = "marcus-millichap"
    for row in sample["listings"]:
        row["sourceKey"] = "marcus-millichap"
    sample["listings"][0].update(name="Example", detailError="detail failed")
    path = tmp_path / "sample.json"
    path.write_text(json.dumps(sample))
    assert ab.load(path, "marcus-millichap", 2, 0, "test") is None


def test_broker_table_order_is_immaterial_but_lost_phone_is_visible():
    sample = valid_sample()
    sample["brokers"] = [{"name": "One", "phone": "555-0100"}, {"name": "Two"}]
    sample["listings"][0]["brokerIds"] = [0]
    baseline = ab.listing_fingerprints(sample)
    sample["brokers"].reverse()
    sample["listings"][0]["brokerIds"] = [1]
    assert ab.listing_fingerprints(sample) == baseline
    del sample["brokers"][1]["phone"]
    assert ab.listing_fingerprints(sample) != baseline


def test_every_profile_checks_fresh_scrape_even_for_direct_subset(monkeypatch, tmp_path):
    probes = iter([True, False, True])
    containers = [profile_containers(name) for name, _ in ab.PROFILES]
    inspections = iter(state for state in containers for _ in range(2))
    monkeypatch.setattr(ab, "wait_for_api", lambda: None)
    monkeypatch.setattr(ab, "running_containers", lambda files, digest: next(inspections))
    monkeypatch.setattr(ab.scrape_probe, "check", lambda: next(probes))
    monkeypatch.setattr(ab, "memory_files", lambda containers: {})
    monkeypatch.setattr(ab, "collect", lambda *args: {"rc": 0})
    profiles = [ab.run_profile(name, files, ["svn"], tmp_path, "cre", 2, 1, "a" * 64, lambda: None, {})
                for name, files in ab.PROFILES]
    assert [p["scrape_ok"] for p in profiles] == [True, False, True]
    assert [p["containers"] for p in profiles] == containers


@pytest.fixture
def trial_host(monkeypatch):
    monkeypatch.setattr(ab.os, "geteuid", lambda: 0)
    monkeypatch.setattr(ab, "_ids", lambda user: (123, 123))
    monkeypatch.setattr(ab, "require_local_docker", lambda: None)
    monkeypatch.setattr(ab, "ensure_idle", lambda: None)
    monkeypatch.setattr(ab, "prepare_out_dir", lambda path: path)
    monkeypatch.setattr(ab, "api_config_hash", lambda files: "a" * 64 if files == ab.BASE_FILES else "b" * 64)
    monkeypatch.setattr(ab, "wait_for_api", lambda: None)
    monkeypatch.setattr(ab, "running_containers", lambda files, digest: profile_containers("baseline-repeat"))


@pytest.fixture
def simulated_trial_host(monkeypatch, trial_host):
    commands = []
    monkeypatch.setattr(ab, "compose", lambda *args: commands.append(args))
    return commands


@pytest.mark.parametrize(("fault", "expected_exit", "expected_memory"), [
    (None, 0, "lower"),
    ("drift", 3, "not_comparable"),
    ("different", 1, "not_comparable"),
    ("probe", 1, "not_comparable"),
    ("stale", 1, "not_comparable"),
    ("rc", 1, "not_comparable"),
    ("memory", 1, "invalid"),
    ("direct", 3, "lower"),
])
def test_simulated_trial_records_decision_and_restores_stack(
    monkeypatch, tmp_path, simulated_trial_host, fault, expected_exit, expected_memory,
):
    def simulate(name, files, sources, out_dir, user, max_items, interval, api_hash, check_stop, holds):
        profile = profiles_with_memory(sources)[name]
        if name == "lean" and fault == "probe":
            profile["scrape_ok"] = False
        folder = out_dir / name
        folder.mkdir()
        for source in sources:
            run = profile["runs"][source]
            run["rc"] = 0
            run["generation"] = name
            sample = valid_sample(source, name)
            if source == "cushman-wakefield" and name == "lean" and fault == "stale":
                sample["listings"][0]["detailObservedAt"] = "2026-11-30T10:00:00Z"
            if source == "svn":
                if (fault, name) in {("drift", "baseline-repeat"), ("different", "lean")}:
                    sample["listings"][0]["price"] = 500
                if fault == "rc" and name == "lean":
                    run["rc"] = 1
                if fault == "memory" and name == "baseline":
                    run["sample_errors"] = 1
            (folder / f"{source}.json").write_text(json.dumps(sample))
        return profile

    monkeypatch.setattr(ab, "run_profile", simulate)
    args = ["--sources", "svn"] if fault == "direct" else []
    assert ab.main(["--run", "--out-dir", str(tmp_path), "--max-items", "2", *args]) == expected_exit
    report = json.loads(next(tmp_path.glob("*/report.json")).read_text())
    assert report["exit_code"] == expected_exit
    assert report["pilot_qualified"] is (expected_exit == 0)
    assert set(report["output"]) == ({"svn"} if fault == "direct" else set(ab.DEFAULT_SOURCES))
    assert report["missing_pilot_sources"] == (["cushman-wakefield", "lee-associates"] if fault == "direct" else [])
    memory = report["memory_comparison"]
    assert memory["verdict"] == expected_memory
    if expected_memory == "not_comparable":
        assert memory["minimum_observed_savings_bytes"] == 200
        assert memory["baseline_spread_bytes"] == 50
    assert simulated_trial_host[-1] == (ab.BASE_FILES, "up", "-d", "--no-build", "api")
    restoration = json.loads(next(tmp_path.glob("*/baseline-restore.json")).read_text())
    assert restoration == {
        "api_config_hash": "a" * 64,
        "containers": {key: list(state) for key, state in profile_containers("baseline-repeat").items()},
        "compared_to_initial_baseline": True,
    }


@pytest.mark.parametrize(("rc", "shared"), [(104, True), (1, False)])
def test_trial_holds_failed_sources_without_repeating_refused_provider(
    monkeypatch, tmp_path, simulated_trial_host, rc, shared,
):
    calls = []

    def collect(source, out, user, max_items, sampler):
        calls.append((out.parent.name, source))
        return {"rc": rc if source == "svn" else 0, "generation": "fixture"}

    monkeypatch.setattr(ab, "collect", collect)
    monkeypatch.setattr(ab, "memory_files", lambda containers: {})
    monkeypatch.setattr(ab.scrape_probe, "check", lambda: True)
    assert ab.main(["--run", "--out-dir", str(tmp_path), "--sources",
                    "svn,lee-associates,cushman-wakefield"]) == 1
    report = json.loads(next(tmp_path.glob("*/report.json")).read_text())
    assert [name for name, key in calls if key == "svn"] == ["baseline"]
    assert [key for _, key in calls].count("lee-associates") == (0 if shared else 3)
    assert [key for _, key in calls].count("cushman-wakefield") == 3
    assert report["output"]["svn"] == "invalid" and not report["pilot_qualified"]
    assert report["profiles"]["lean"]["runs"]["svn"]["held_by"] == "svn"
    assert simulated_trial_host[-1][0] == ab.BASE_FILES


@pytest.mark.parametrize(("rc", "peer"), [(104, "lee-associates"), (105, "cushman-wakefield")])
def test_no_eligible_feeds_left_skips_profile_changes_and_restores(
    monkeypatch, tmp_path, simulated_trial_host, rc, peer,
):
    monkeypatch.setattr(ab, "collect", lambda *args: {"rc": rc})
    monkeypatch.setattr(ab, "memory_files", lambda containers: {})
    monkeypatch.setattr(ab.scrape_probe, "check", lambda: True)
    assert ab.main(["--run", "--out-dir", str(tmp_path), "--sources", f"svn,{peer}"]) == 1
    report = json.loads(next(tmp_path.glob("*/report.json")).read_text())
    assert report["held_by"] == {"svn": "svn", peer: "svn"}
    assert report["profiles"]["baseline"]["runs"][peer] == {"held_by": "svn"}
    assert report["memory_comparison"] == {"verdict": "invalid"}
    assert [c[0] for c in simulated_trial_host] == [ab.BASE_FILES, ab.BASE_FILES]


@pytest.mark.parametrize("when", ["lean", "restoring"])
def test_termination_keeps_baseline_readback_and_disqualifies_trial(monkeypatch, tmp_path, simulated_trial_host, when):
    collections = []

    def collect(source, out, user, max_items, sampler):
        name = out.parent.name
        collections.append((name, source, "started"))
        if when == name and source == ab.DEFAULT_SOURCES[0]:
            signal.raise_signal(signal.SIGTERM)
        collections.append((name, source, "finished"))
        return {"rc": 0}

    def inspect(files, api_hash):
        if set(ab.STOP_SIGNALS) <= signal.pthread_sigmask(signal.SIG_BLOCK, set()):
            assert files == ab.BASE_FILES and api_hash == "a" * 64
            # This arrives during readback, even after an initial SIGTERM under lean.
            signal.raise_signal(signal.SIGTERM)
            return profile_containers("baseline-repeat")
        name, expected_files = ab.PROFILES[len(simulated_trial_host) - 1]
        assert files == expected_files
        return profile_containers(name)

    monkeypatch.setattr(ab, "collect", collect)
    monkeypatch.setattr(ab, "memory_files", lambda containers: {})
    monkeypatch.setattr(ab.scrape_probe, "check", lambda: True)
    monkeypatch.setattr(ab, "running_containers", inspect)
    previous = signal.signal(signal.SIGTERM, signal.SIG_IGN)
    try:
        assert ab.main(["--run", "--out-dir", str(tmp_path)]) == 143
        assert signal.getsignal(signal.SIGTERM) == signal.SIG_IGN
    finally:
        signal.signal(signal.SIGTERM, previous)

    scheduled = [(name, source) for name, _ in ab.PROFILES for source in ab.DEFAULT_SOURCES]
    if when == "lean":
        scheduled = scheduled[:len(ab.DEFAULT_SOURCES) + 1]
    assert collections == [(name, source, state) for name, source in scheduled for state in ("started", "finished")]
    assert len(simulated_trial_host) == (3 if when == "lean" else 4)
    assert simulated_trial_host[-1] == (ab.BASE_FILES, "up", "-d", "--no-build", "api")
    assert len(list(tmp_path.glob("*/baseline-restore.json"))) == 1
    assert not list(tmp_path.glob("*/report.json"))


@pytest.mark.parametrize("drift", ["api-image", "dependency"])
def test_restore_drift_cannot_publish_qualification(monkeypatch, tmp_path, simulated_trial_host, drift):
    monkeypatch.setattr(ab, "run_profile", lambda name, *args: {"containers": profile_containers(name)})
    containers = profile_containers("baseline-repeat")
    if drift == "api-image":
        api = f"{3:064x}"
        service, started, restarts, _, workers = containers[api]
        containers[api] = (service, started, restarts, f"sha256:{99:064x}", workers)
    else:
        containers[f"{99:064x}"] = containers.pop(f"{4:064x}")
    monkeypatch.setattr(ab, "running_containers", lambda files, digest: containers)

    with pytest.raises(RuntimeError, match="baseline restoration could not be verified") as raised:
        ab.main(["--run", "--out-dir", str(tmp_path)])

    assert str(raised.value.__cause__) == "restored stack differs from the initial baseline containers"
    assert [call[0] for call in simulated_trial_host] == [files for _, files in ab.PROFILES] + [ab.BASE_FILES]
    assert not list(tmp_path.glob("*/baseline-restore.json"))
    assert not list(tmp_path.glob("*/report.json"))


def test_restore_failure_keeps_original_trial_error(monkeypatch, tmp_path, simulated_trial_host):
    def fail_profile(*args):
        raise SystemExit("trial API failed")

    def fail_readback():
        raise SystemExit("restored API failed")

    monkeypatch.setattr(ab, "run_profile", fail_profile)
    monkeypatch.setattr(ab, "wait_for_api", fail_readback)
    with pytest.raises(RuntimeError, match="baseline restoration could not be verified") as raised:
        ab.main(["--run", "--out-dir", str(tmp_path)])

    restore_error = raised.value.__cause__
    assert str(restore_error) == "restored API failed"
    assert str(restore_error.__context__) == "trial API failed"


@pytest.mark.parametrize("stop_at", [2, 3])
def test_stop_during_idle_check_never_starts_next_profile(monkeypatch, tmp_path, simulated_trial_host, stop_at):
    checks = []

    def check_idle():
        checks.append(True)
        if len(checks) == stop_at:
            signal.raise_signal(signal.SIGINT)

    monkeypatch.setattr(ab, "ensure_idle", check_idle)
    monkeypatch.setattr(ab, "run_profile", lambda name, *args: {"containers": profile_containers(name)})
    assert ab.main(["--run", "--out-dir", str(tmp_path)]) == 130
    expected = [] if stop_at == 2 else [ab.BASE_FILES, ab.BASE_FILES]
    assert [call[0] for call in simulated_trial_host] == expected
    assert bool(list(tmp_path.glob("*/baseline-restore.json"))) == bool(expected)
    assert not list(tmp_path.glob("*/report.json"))


@pytest.mark.parametrize("failure", [1, -9, subprocess.TimeoutExpired("docker", 900)])
def test_compose_failure_cannot_race_restore_or_issue_proof(monkeypatch, tmp_path, trial_host, failure):
    from unittest.mock import MagicMock

    proc = MagicMock(pid=123)
    proc.__enter__.return_value = proc
    proc.wait.side_effect = [0, failure]
    popen = MagicMock(return_value=proc)
    kill = MagicMock()
    monkeypatch.setattr(ab.subprocess, "Popen", popen)
    monkeypatch.setattr(ab.os, "killpg", kill)
    monkeypatch.setattr(ab, "run_profile", lambda name, *args: {"containers": profile_containers(name)})
    with pytest.raises(ab.ComposeUnsettled, match="verify the stack manually"):
        ab.main(["--run", "--out-dir", str(tmp_path)])
    assert popen.call_count == 2
    assert popen.call_args.kwargs["start_new_session"]
    if isinstance(failure, subprocess.TimeoutExpired):
        kill.assert_called_once_with(proc.pid, signal.SIGKILL)
    else:
        kill.assert_not_called()
    assert not list(tmp_path.glob("*/*.json"))
