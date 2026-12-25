"""Offline contract tests for linux/cre_series_launcher.py.

Linux counterpart of windows/Test-CreCheckpointSeriesLauncher.ps1 and
windows/Test-CreLocalApiReadiness.ps1: a synthetic series worker, owned
loopback HTTP fixtures and a fake /proc. No provider, database or Docker call.
"""

from __future__ import annotations

import fcntl
import json
import os
import signal
import socket
import subprocess
import sys
import textwrap
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

COLLECTOR_DIR = Path(__file__).resolve().parents[1]
LINUX_DIR = COLLECTOR_DIR / "linux"
sys.path.insert(0, str(LINUX_DIR))

import cre_series_launcher as launcher

import cre_stop_guarded_tier as safe
from cre_ingest import SOURCE_TO_BROKERAGE

SHA = "0123456789abcdef0123456789abcdef01234567"
NON_ROOT = pytest.mark.skipif(
    os.geteuid() == 0, reason="collector runtime tests run as a non-root user (tests/AGENTS.md)"
)


def _series_argv(env_file: str = "/home/cre/.config/cre/equire.env", *extra: str) -> list[str]:
    return [
        "--expected-sha", SHA,
        "--work-deadline-seconds", "3600",
        "--acknowledge-database-writes",
        "--env-file", env_file,
        *extra,
    ]


# --- cloud source eligibility ------------------------------------------------


def test_blocked_keys_are_registry_keys_and_default_selection_excludes_them():
    registry = launcher.registry_source_keys()
    assert registry == tuple(SOURCE_TO_BROKERAGE)
    # Reviewed policy pin: changing the cloud-blocked set must change this test.
    assert launcher.CLOUD_BLOCKED_SOURCE_KEYS == {
        "cbre", "colliers", "colliers-main", "daum-commercial",
        "jll", "jll-investor", "kidder-mathews", "marcus-millichap", "newmark",
    }
    assert launcher.CLOUD_BLOCKED_SOURCE_KEYS <= set(registry)
    invocation = launcher.parse_invocation(_series_argv())
    assert invocation.sources_defaulted
    assert invocation.source_workers == 1
    assert "--source-workers" not in invocation.series_command(sys.executable, COLLECTOR_DIR)
    assert invocation.sources == tuple(
        k for k in registry
        if k not in launcher.CLOUD_BLOCKED_SOURCE_KEYS and k not in launcher.RETIRED_FEED_HOLDS
    )
    assert not set(invocation.sources) & launcher.CLOUD_BLOCKED_SOURCE_KEYS


def test_retired_feed_is_skipped_so_an_installed_unit_still_starts():
    # The installed unit names berger-commercial in --sources and in its admissions.
    # The launcher must drop both and record it, not refuse the whole series.
    assert launcher.RETIRED_FEED_HOLDS == {"berger-commercial"}
    assert launcher.RETIRED_FEED_HOLDS <= set(launcher.registry_source_keys())
    assert "berger-commercial" not in launcher.cloud_eligible_source_keys()
    invocation = launcher.parse_invocation(_series_argv(
        "/home/cre/.config/cre/equire.env",
        "--sources", "matthews,berger-commercial,nai-bergman",
        "--pipeline",
        "--admit-current-inventory-source", "berger-commercial",
        "--admit-current-inventory-source", "nai-bergman",
    ))
    assert invocation.sources == ("matthews", "nai-bergman")
    assert invocation.admissions == ("nai-bergman",)
    assert invocation.retired_feeds_skipped == ("berger-commercial",)
    assert invocation.audit_fields()["retiredFeedsSkipped"] == ["berger-commercial"]
    command = invocation.series_command(sys.executable, COLLECTOR_DIR)
    assert "berger-commercial" not in " ".join(command)


def test_series_of_only_a_retired_feed_is_refused():
    with pytest.raises(launcher.LauncherUsageError, match="retired feed"):
        launcher.parse_invocation(_series_argv(
            "/home/cre/.config/cre/equire.env", "--sources", "berger-commercial",
        ))


REASON = "supervised residential-IP comparison approved for this one run"


def test_monitor_additions_are_exact_and_never_authorize_a_writer(tmp_path):
    path = tmp_path / "monitored-sources"
    default = launcher.cloud_eligible_source_keys()
    assert launcher.monitored_source_keys(path) == default
    path.write_text("newmark\ndaum-commercial\n")
    assert launcher.monitored_source_keys(path) == (*default, "newmark", "daum-commercial")
    assert launcher.parse_invocation(_series_argv()).sources == default
    for invalid in ("", "svn", "unknown", "marcus-millichap", "newmark\nnewmark"):
        path.write_text(invalid)
        with pytest.raises(launcher.LauncherUsageError):
            launcher.monitored_source_keys(path)


def test_daum_subset_requires_exact_uncapped_scope_and_records_forwarded_policy():
    args = _series_argv("/x", "--sources", "daum-commercial",
                        "--allow-cloud-blocked-source", "daum-commercial",
                        "--cloud-blocked-override-reason", REASON)
    subset = "--admit-daum-verified-subset"
    for requested in ([], ["--daum-subset-policy", "tenure-only-v1"]):
        invocation = launcher.parse_invocation([*args, subset, *requested])
        expected = requested[-1] if requested else "tenure-and-empty-title-v2"
        assert invocation.audit_fields()["daumSubsetPolicy"] == expected
        assert invocation.series_command("python3", COLLECTOR_DIR)[-3:] == [
            subset, "--daum-subset-policy", expected,
        ]
    for invalid in (
        [*args, "--daum-subset-policy", "tenure-only-v1"],
        [*args, subset, "--page-cap", "1"],
        [*args, subset, "--admit-current-inventory-source", "daum-commercial"],
        [*_series_argv(), subset],
        ["--check-only", subset],
    ):
        with pytest.raises(launcher.LauncherUsageError):
            launcher.parse_invocation(invalid)


@pytest.mark.parametrize(
    "extra, message",
    [
        (("--sources", "svn,jll"), "without an override"),
        (("--sources", "all"), "cloud-eligible"),
        (("--sources", "svn,marcus-millichap"), "publisher"),
        (("--sources", "marcus-millichap", "--allow-cloud-blocked-source", "marcus-millichap",
          "--cloud-blocked-override-reason", REASON), "publisher"),
        (("--sources", "jll", "--allow-cloud-blocked-source", "jll"), "single-line reason"),
        (("--sources", "jll", "--allow-cloud-blocked-source", "jll",
          "--cloud-blocked-override-reason", "too short"), "single-line reason"),
        (("--sources", "jll", "--allow-cloud-blocked-source", "jll",
          "--cloud-blocked-override-reason", REASON + "\nsecond line"), "single-line reason"),
        (("--sources", "svn", "--allow-cloud-blocked-source", "jll",
          "--cloud-blocked-override-reason", REASON), "selected cloud-blocked key"),
        (("--sources", "svn", "--allow-cloud-blocked-source", "svn",
          "--cloud-blocked-override-reason", REASON), "selected cloud-blocked key"),
        (("--sources", "svn", "--cloud-blocked-override-reason", REASON), "requires an override key"),
    ],
)
def test_blocked_source_needs_an_explicit_reasoned_override(extra, message):
    with pytest.raises(launcher.LauncherUsageError, match=message):
        launcher.parse_invocation(_series_argv("/x/equire.env", *extra))


def test_reasoned_override_admits_only_the_named_blocked_key():
    invocation = launcher.parse_invocation(
        _series_argv("/x/equire.env", "--sources", "svn,jll", "--pipeline",
                     "--allow-cloud-blocked-source", "jll", "--cloud-blocked-override-reason", REASON)
    )
    assert invocation.sources == ("svn", "jll")
    assert invocation.audit_fields()["cloudBlockedOverride"] == {"sources": ["jll"], "reason": REASON}


@pytest.mark.parametrize(
    "argv",
    [
        ["--expected-sha", SHA, "--work-deadline-seconds", "60", "--env-file", "/x"],
        _series_argv()[:2] + ["--work-deadline-seconds", "29", "--acknowledge-database-writes", "--env-file", "/x"],
        _series_argv()[:2] + ["--work-deadline-seconds", "86401", "--acknowledge-database-writes", "--env-file", "/x"],
        ["--expected-sha", SHA.upper(), *_series_argv()[2:]],
        ["--expected-sha", SHA[:12], *_series_argv()[2:]],
        _series_argv("relative/equire.env"),
        _series_argv("/x", "--concurrency", "0"),
        _series_argv("/x", "--concurrency", "7"),
        _series_argv("/x", "--page-cap", "-1"),
        _series_argv("/x", "--attempts-per-source", "0"),
        _series_argv("/x", "--source-workers", "2"),
        _series_argv("/x", "--pipeline", "--source-workers", "5"),
        _series_argv("/x", "--pipeline", "--duration-priority", "--resume"),
        _series_argv("/x", "--sources", "svn,svn"),
        _series_argv("/x", "--sources", "not-a-source"),
        _series_argv("/x", "--sources", "svn", "--admit-current-inventory-source", "srs"),
        _series_argv("/x", "--sources", "svn,srs", "--admit-current-inventory-source", "svn",
                     "--admit-current-inventory-source", "srs"),
        _series_argv("/x", "--sources", "svn", "--admit-baseline-hold-additively"),
        _series_argv("/x", "--sources", "savills", "--pipeline", "--admit-baseline-hold-additively"),
        _series_argv("/x", "--sources", "svn", "--admit-foundry-first-seen"),
        ["--check-only", "--admit-foundry-first-seen"],
        ["--check-only", "--sources", "svn"],
        ["--check-only", "--min-available-memory-gib", "0.5"],
        ["--check-only", "--duration-priority"],
    ],
)
def test_invalid_invocations_refuse_before_any_side_effect(argv):
    with pytest.raises(launcher.LauncherUsageError):
        launcher.parse_invocation(argv)


@pytest.mark.parametrize("extra", [
    (),
    ("--pipeline", "--page-cap", "1"),
    ("--pipeline", "--source-workers", "1"),
    ("--pipeline", "--source-workers", "3"),
    ("--pipeline", "--source-workers", "4"),
])
def test_duration_priority_requires_an_uncapped_two_worker_pipeline(extra):
    with pytest.raises(launcher.LauncherUsageError, match="fresh uncapped two-worker pipeline"):
        launcher.parse_invocation(_series_argv("/x", "--duration-priority", *extra))


@pytest.mark.parametrize("slots", [1, 2, 3, 4])
def test_explicit_ceiling_reaches_runner_and_audit(slots):
    invocation = launcher.parse_invocation(
        _series_argv("/x", "--pipeline", "--source-workers", str(slots))
    )
    command = invocation.series_command(sys.executable, COLLECTOR_DIR)
    assert command[command.index("--source-workers") + 1] == str(slots)
    assert invocation.audit_fields()["sourceWorkers"] == slots


@pytest.mark.parametrize("extra", [(), ("--admit-foundry-first-seen",)])
def test_foundry_first_seen_switch_is_off_unless_requested(extra):
    invocation = launcher.parse_invocation(_series_argv("/x", *extra))
    command = invocation.series_command(sys.executable, COLLECTOR_DIR)
    assert command.count("--admit-foundry-first-seen") == len(extra)
    assert invocation.audit_fields()["admitFoundryFirstSeen"] is bool(extra)


def test_series_guard_pins_use_the_relaxed_ceiling():
    """The unattended series stops at 95% CPU for a minute, not on a boot spike."""
    guards = dict(zip(launcher.SERIES_GUARD_ARGUMENTS[::2],
                      launcher.SERIES_GUARD_ARGUMENTS[1::2], strict=True))
    assert guards["--max-host-cpu-percent"] == "95"
    assert guards["--cpu-sustain-seconds"] == "60"
    assert guards["--memory-sustain-seconds"] == "30"


def test_dispatch_pins_match_the_windows_series_launcher():
    """The Linux pins must stay byte-identical to the Windows dispatch."""
    windows = (COLLECTOR_DIR / "windows" / "Invoke-CreGuardedTier.ps1").read_text(encoding="utf-8")
    for name, value in launcher.pinned_series_environment(1).items():
        if name == "FIRECRAWL_API_URL":
            continue
        if name.startswith("JLL"):
            assert f'"{name}=$([Math]::Min($Concurrency, 2))"' in windows
        else:
            assert f"'{name}={value}'" in windows
    guards = launcher.SERIES_GUARD_ARGUMENTS
    for flag, value in zip(guards[::2], guards[1::2], strict=True):
        assert f"'{flag}', '{value}'" in windows
    assert launcher.pinned_series_environment(6)["JLL_DETAIL_CONCURRENCY"] == "2"
    assert launcher.pinned_series_environment(1)["JLL_INVESTOR_DETAIL_CONCURRENCY"] == "1"


# --- loopback readiness fixture ---------------------------------------------


class _Fixture:
    def __init__(self, mode: str, location: str = ""):
        self.mode = mode
        self.requests: list[dict] = []
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                fixture.requests.append({"path": self.path, "headers": dict(self.headers)})
                seen = len(fixture.requests)
                if fixture.mode == "hang":
                    time.sleep(0.6)
                    return
                if fixture.mode == "drop":
                    self.close_connection = True
                    self.connection.shutdown(socket.SHUT_RDWR)
                    return
                status = {
                    "redirect": 302, "unauthorized": 401, "error": 500,
                }.get(fixture.mode, 503 if fixture.mode == "delayed" and seen <= 2 else 200)
                self.send_response(status)
                if fixture.mode == "redirect":
                    self.send_header("Location", location)
                if fixture.mode == "unauthorized":
                    self.send_header("WWW-Authenticate", 'Basic realm="fixture"')
                if fixture.mode == "delayed":
                    self.send_header("Set-Cookie", "synthetic=must-not-be-reused")
                self.send_header("Content-Length", "10000" if fixture.mode == "body" else "0")
                self.end_headers()
                if fixture.mode == "body":
                    self.wfile.write(b"x" * 16)
                    self.wfile.flush()
                    time.sleep(0.6)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}/"

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        assert not self.thread.is_alive()


@pytest.fixture
def api():
    fixtures = []

    def start(mode: str, location: str = "") -> _Fixture:
        fixtures.append(_Fixture(mode, location))
        return fixtures[-1]

    yield start
    for fixture in fixtures:
        fixture.close()


@pytest.mark.parametrize(
    "mode, ready, status, minimum",
    [
        ("healthy", True, 200, 1),
        ("delayed", True, 200, 3),
        ("error", False, 500, 2),
        ("unauthorized", False, 401, 2),
        ("drop", False, None, 2),
        ("hang", False, None, 1),
        ("body", True, 200, 1),
    ],
)
def test_readiness_is_an_anonymous_bounded_root_probe(api, mode, ready, status, minimum):
    fixture = api(mode)
    started = time.monotonic()
    result = launcher.wait_local_api(
        0.6, request_timeout_seconds=0.12, retry_delay_seconds=0.025, endpoint=fixture.url
    )
    assert time.monotonic() - started < 1.6
    assert (result["ready"], result["lastHttpStatus"]) == (ready, status)
    assert len(fixture.requests) >= minimum
    for request in fixture.requests:
        assert request["path"] == "/"
        assert not {"Authorization", "Proxy-Authorization", "Cookie"} & set(request["headers"])


def test_readiness_never_follows_a_redirect(api):
    destination = api("healthy")
    redirect = api("redirect", destination.url)
    result = launcher.wait_local_api(
        0.3, request_timeout_seconds=0.12, retry_delay_seconds=0.025, endpoint=redirect.url
    )
    assert not result["ready"] and result["lastHttpStatus"] == 302
    assert redirect.requests and not destination.requests


@pytest.mark.parametrize(
    "endpoint, budget, timeout",
    [
        ("https://127.0.0.1:3002/", 1, 1),
        ("http://localhost:3002/", 1, 1),
        ("http://[::1]:3002/", 1, 1),
        ("http://127.0.0.1:3002/v1/health", 1, 1),
        ("http://127.0.0.1:3002/?probe=1", 1, 1),
        ("http://127.0.0.1:3002/#fragment", 1, 1),
        ("http://user:pass@127.0.0.1:3002/", 1, 1),
        ("http://127.0.0.1:99999/", 1, 1),
        ("http://127.0.0.1/", 1, 1),
        ("http://127.0.0.1:3002/", 0, 1),
        ("http://127.0.0.1:3002/", 91, 1),
        ("http://127.0.0.1:3002/", 1, 2.5),
    ],
)
def test_invalid_probe_refuses_before_network(monkeypatch, endpoint, budget, timeout):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("network attempted")

    monkeypatch.setattr(launcher.http.client, "HTTPConnection", forbidden)
    with pytest.raises(launcher.LauncherUsageError):
        launcher.wait_local_api(budget, request_timeout_seconds=timeout, endpoint=endpoint)


# --- end-to-end launcher runs with a synthetic series worker -----------------

WORKER = textwrap.dedent(
    """
    import json, os, signal, sys, time
    record = {"argv": sys.argv[1:], "pid": os.getpid(), "started": time.time_ns() // 1_000_000,
              "env": {k: v for k, v in os.environ.items()
              if k.endswith(("_CONCURRENCY", "_MS", "_ENABLE")) or k in
              ("FIRECRAWL_API_URL", "FIRECRAWL_HEALTHCHECK_DOCKER", "POSTGRES_URL", "POSTGRES_URL_NON_POOLING",
               "CRE_ENV_FILE", "SLACK_BOT_TOKEN", "SLACK_WEBHOOK_URL")}}
    path = os.environ["SYNTHETIC_RECORD"]
    with open(path, "w") as handle:
        json.dump(record, handle)
    if os.environ.get("SYNTHETIC_WAIT"):
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(130))
        open(path + ".started", "w").close()
        time.sleep(30)
    sys.exit(int(os.environ.get("SYNTHETIC_EXIT", "0")))
    """
)
GIB_KB = 1024 * 1024


def test_non_linux_is_refused_before_telemetry(monkeypatch, capsys):
    monkeypatch.setattr(launcher, "sys", SimpleNamespace(platform="darwin", stderr=sys.stderr))
    assert launcher.main(["--check-only"]) == 1
    assert "run this launcher on Linux" in capsys.readouterr().err


@pytest.fixture
def collector(tmp_path, monkeypatch):
    # Match the synthetic /proc below on macOS without changing the real interpreter.
    if sys.platform != "linux":
        monkeypatch.setattr(launcher, "sys", SimpleNamespace(
            platform="linux", executable=sys.executable, stderr=sys.stderr,
        ))
    root = tmp_path / "collector"
    (root / "data").mkdir(parents=True)
    (root / "data" / "cre-source-policy.json").write_bytes(
        (COLLECTOR_DIR / "data" / "cre-source-policy.json").read_bytes()
    )
    (root / "cre_checkpoint_series.py").write_text(WORKER, encoding="utf-8")
    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / "pressure").mkdir()
    (proc / "pressure/memory").write_text(
        "some avg10=0 avg60=0 avg300=0 total=0\nfull avg10=0 avg60=0 avg300=0 total=0\n"
    )
    (proc / "self").mkdir()
    (proc / "self/cgroup").write_text("0::/\n")
    (proc / "self/mountinfo").write_text(f"30 20 0:26 / {proc} rw - cgroup2 cgroup rw\n")
    (proc / "cgroup.controllers").write_text("memory cpu\n")
    env_file = tmp_path / "equire.env"
    env_file.write_text("POSTGRES_URL_NON_POOLING=synthetic-secret-value\n", encoding="utf-8")
    env_file.chmod(0o600)
    record = tmp_path / "worker.json"
    monkeypatch.setattr(launcher, "COLLECTOR_DIR", root)
    monkeypatch.setattr(launcher, "PROC_ROOT", proc)
    monkeypatch.setattr(launcher, "CPU_DIAGNOSTIC_SAMPLE_SECONDS", 0.0)
    monkeypatch.setenv("SYNTHETIC_RECORD", str(record))
    monkeypatch.setenv("POSTGRES_URL", "inherited-secret-must-not-reach-runner")
    monkeypatch.setenv("CRE_ENV_FILE", "/inherited/env")

    def set_memory(available_gib: float, total_gib: float = 32):
        (proc / "meminfo").write_text(
            f"MemTotal: {int(total_gib * GIB_KB)} kB\nMemAvailable: {int(available_gib * GIB_KB)} kB\n"
            "SwapTotal: 0 kB\nSwapFree: 0 kB\n",
            encoding="ascii",
        )

    set_memory(16)

    class Collector:
        pass

    state = Collector()
    state.root, state.env_file, state.record, state.set_memory = root, env_file, record, set_memory
    state.audit_dir = root / launcher.AUDIT_RELATIVE

    def audits():
        return [json.loads(path.read_text()) for path in sorted(state.audit_dir.glob("*.json"))]

    state.audits = audits
    return state


def _point_at(monkeypatch, fixture: _Fixture | None, budget: float = 0.4):
    url = fixture.url if fixture else "http://127.0.0.1:9/"
    monkeypatch.setattr(launcher, "LOCAL_API_URL", url)
    # A short startup budget also caps each request and retry delay.
    monkeypatch.setattr(launcher, "STARTUP_BUDGET_SECONDS", budget)


@NON_ROOT
@pytest.mark.parametrize("code,duration_priority", [(0, False), (0, True), (1, False), (124, False)])
def test_admitted_series_dispatches_pinned_runner_and_propagates_exit(
    api, collector, monkeypatch, code, duration_priority,
):
    _point_at(monkeypatch, api("healthy"))
    monkeypatch.setenv("SYNTHETIC_EXIT", str(code))
    monkeypatch.setenv("INVOCATION_ID", "a" * 32)
    monkeypatch.setenv("SLACK_BOT_TOKEN", "private-notifier")
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "inherited-secret-notifier")
    monkeypatch.setattr(safe, "_process_identity", lambda pid: {"pid": pid, "start_ticks": 123})
    argv = _series_argv(str(collector.env_file), "--sources", "svn,srs", "--pipeline", "--concurrency", "4")
    monkeypatch.setattr("cre_platform.sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr("cre_platform.windows_wsl", lambda: False)
    if duration_priority:
        argv.append("--duration-priority")
    assert launcher.main(argv) == code
    worker = json.loads(collector.record.read_text())
    invocation = launcher.parse_invocation(argv)
    assert worker["argv"] == invocation.series_command(sys.executable, collector.root)[2:]
    assert "--windows-admission-unix-ms" not in worker["argv"]
    assert ("--duration-priority" in worker["argv"]) is duration_priority
    assert {k: worker["env"][k] for k in launcher.pinned_series_environment(4)} == {
        **launcher.pinned_series_environment(4), "FIRECRAWL_API_URL": launcher.LOCAL_API_URL.rstrip("/"),
    }
    assert not {"POSTGRES_URL", "POSTGRES_URL_NON_POOLING", "CRE_ENV_FILE", "SLACK_BOT_TOKEN", "SLACK_WEBHOOK_URL"} & set(worker["env"])
    # The service user has no Docker access, so the per-child healthcheck runs
    # with its Docker diagnostics skipped (API root and scrape smoke still gate).
    assert worker["env"]["FIRECRAWL_HEALTHCHECK_DOCKER"] == "skip"
    assert "FIRECRAWL_HEALTHCHECK_DOCKER" not in launcher.pinned_series_environment(4)
    [audit] = collector.audits()
    assert (audit["status"], audit["nativeExitCode"], audit["wrapperExitCode"]) == ("returned", code, code)
    assert audit["durationPriority"] is duration_priority
    slots = 2 if duration_priority else 4
    assert audit["sourceWorkers"] == slots
    assert worker["argv"][worker["argv"].index("--source-workers") + 1] == str(slots)
    assert audit["systemdInvocationId"] == "a" * 32
    assert audit["runnerOwner"] == {"pid": worker["pid"], "start_ticks": 123}
    assert 0 < audit["dispatchUnixMs"] <= worker["started"]
    serialized = json.dumps(audit)
    assert "synthetic-secret-value" not in serialized and "inherited-secret" not in serialized
    assert collector.audit_dir.stat().st_mode & 0o077 == 0


@NON_ROOT
@pytest.mark.parametrize("error", [None, OSError("secret"), launcher.LauncherRefusal("audit_failed", "secret")])
def test_live_audit_is_optional_and_never_skips_wait(collector, monkeypatch, capsys, error):
    monkeypatch.setenv("INVOCATION_ID", "b" * 32)
    monkeypatch.setenv("SYNTHETIC_EXIT", "124")
    monkeypatch.setattr(safe, "_process_identity", lambda pid: {"pid": pid, "start_ticks": 123})
    write = launcher.write_audit
    wait = subprocess.Popen.wait
    seen = []

    def publish(path, record):
        if record["dispatch"] == "attempted" and error:
            seen.append("refused")
            raise error
        write(path, record)

    def observe(child, *args, **kwargs):
        seen.append((child.pid, collector.audits()))
        return wait(child, *args, **kwargs)

    monkeypatch.setattr(launcher, "write_audit", publish)
    monkeypatch.setattr(subprocess.Popen, "wait", observe)
    assert launcher.main(_series_argv(str(collector.env_file), "--sources", "matthews")) == 124
    if error:
        assert seen.pop(0) == "refused"
    [(pid, [live])] = seen
    assert live["systemdInvocationId"] == "b" * 32
    assert live["wrapperExitCode"] is None
    if error:
        assert live["dispatch"] == "pending"
    else:
        assert live["dispatch"] == "attempted" and live["dispatchUnixMs"] > 0
        assert live["runnerOwner"] == {"pid": pid, "start_ticks": 123}
    [terminal] = collector.audits()
    assert terminal["dispatch"] == "returned" and terminal["nativeExitCode"] == 124
    assert "secret" not in capsys.readouterr().err


@NON_ROOT
def test_missing_runner_identity_does_not_change_exit_or_log_errors(collector, monkeypatch, capsys):
    def unavailable(_pid):
        raise safe.StopRefused("sensitive process details")

    monkeypatch.setattr(safe, "_process_identity", unavailable)
    monkeypatch.setenv("INVOCATION_ID", "unsafe-value")
    monkeypatch.setenv("SYNTHETIC_EXIT", "124")
    assert launcher.main(_series_argv(str(collector.env_file), "--sources", "matthews")) == 124
    [audit] = collector.audits()
    assert "systemdInvocationId" not in audit and "runnerOwner" not in audit
    assert audit["nativeExitCode"] == audit["wrapperExitCode"] == 124
    captured = capsys.readouterr()
    output = json.dumps(audit) + captured.out + captured.err
    assert "sensitive process details" not in output and "unsafe-value" not in output


@NON_ROOT
def test_unready_api_refuses_without_dispatch(collector, monkeypatch):
    _point_at(monkeypatch, None, budget=0.3)
    monkeypatch.setenv("INVOCATION_ID", "f" * 32)
    assert launcher.main(_series_argv(str(collector.env_file), "--sources", "svn")) == 1
    assert not collector.record.exists()
    [audit] = collector.audits()
    assert (audit["status"], audit["dispatch"]) == ("local_api_not_ready_no_dispatch", "not_attempted")
    assert audit["systemdInvocationId"] == "f" * 32
    assert "dispatchUnixMs" not in audit and "runnerOwner" not in audit
    assert audit["startupAdmission"]["reason"] == "api_not_ready"


@NON_ROOT
def test_memory_floor_refuses_without_dispatch(api, collector, monkeypatch):
    _point_at(monkeypatch, api("healthy"))
    collector.set_memory(2)
    assert launcher.main(_series_argv(str(collector.env_file), "--sources", "svn")) == 1
    assert not collector.record.exists()
    [audit] = collector.audits()
    assert audit["status"] == "admission_refused"
    assert audit["hostAdmission"]["admissionReason"] == "memory_pressure"


@NON_ROOT
@pytest.mark.parametrize("problem", ["mode", "symlink", "missing"])
def test_credential_file_metadata_refuses_without_reading_it(api, collector, monkeypatch, problem):
    _point_at(monkeypatch, api("healthy"))
    path = collector.env_file
    if problem == "mode":
        path.chmod(0o640)
    elif problem == "symlink":
        link = path.with_name("linked.env")
        link.symlink_to(path)
        path = link
    else:
        path = path.with_name("absent.env")
    assert launcher.main(_series_argv(str(path), "--sources", "svn")) == 1
    assert not collector.record.exists()
    assert collector.audits()[0]["status"] == "env_file_refused_no_dispatch"


@NON_ROOT
def test_overlap_is_refused_like_ignore_new(api, collector, monkeypatch):
    fixture = api("healthy")
    _point_at(monkeypatch, fixture)
    collector.audit_dir.mkdir(parents=True, mode=0o700)
    holder = os.open(collector.audit_dir / launcher.OVERLAP_LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(holder, fcntl.LOCK_EX)
        assert launcher.main(_series_argv(str(collector.env_file), "--sources", "svn")) == 73
    finally:
        os.close(holder)
    assert not collector.record.exists() and not fixture.requests
    assert collector.audits()[0]["status"] == "overlap_refused_no_dispatch"


def test_root_is_refused_before_any_write(collector, monkeypatch):
    monkeypatch.setattr(launcher.os, "geteuid", lambda: 0)
    assert launcher.main(_series_argv(str(collector.env_file), "--sources", "svn")) == 1
    assert not collector.audit_dir.exists() and not collector.record.exists()


@pytest.mark.parametrize("available, code", [(16, 0), (2, 75)])
def test_check_only_samples_host_without_api_or_audit(collector, monkeypatch, capsys, available, code):
    ticks = iter([(100, 0, 100, 800, 0), (130, 0, 130, 840, 0)])
    monkeypatch.setattr(launcher, "read_cpu_ticks", lambda _path: next(ticks))
    monkeypatch.setattr(launcher.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(launcher.http.client, "HTTPConnection", None)
    monkeypatch.setattr(launcher, "entrypoint_smoke", lambda: [])  # the fake collector has no scripts
    collector.set_memory(available)
    assert launcher.main(["--check-only"]) == code
    report = json.loads(capsys.readouterr().out)
    assert report["cpuPercentDiagnostic"] == 60.0 and report["admitted"] is (code == 0)
    assert not collector.audit_dir.exists()


def test_parent_cgroup_limit_can_refuse_admission(collector):
    proc = launcher.PROC_ROOT
    (proc / "self/cgroup").write_text("0::/slice/user\n")
    for key, limit in (("slice", str(5 * 1024**3)), ("slice/user", "max")):
        group = proc / key
        group.mkdir()
        (group / "memory.max").write_text(limit)
        (group / "memory.current").write_text(str(2 * 1024**3))
        (group / "memory.events").write_text("high 0\nmax 0\noom 0\noom_kill 0\n")
        (group / "memory.pressure").write_bytes((proc / "pressure/memory").read_bytes())
    (proc / "stat").write_text("cpu 1 2 3 4 5 6 7 8 9 10\n")
    result = launcher.sample_host_admission(4, cpu_sample_seconds=0)
    assert result["availablePhysicalGiB"] == 16
    assert result["effectiveAvailableGiB"] == 3
    assert not result["admitted"]


def test_entrypoint_smoke_passes_on_the_real_collector():
    assert launcher.entrypoint_smoke() == []


def test_entrypoint_smoke_names_a_broken_entry_point(tmp_path):
    # Same shape as the 2026-12-21 outage: an import that only resolves when
    # pytest has widened sys.path fails in the pipeline's own subprocess.
    for name in launcher.ENTRYPOINT_SMOKE_SCRIPTS:
        (tmp_path / name).write_text("print('ok')\n")
    (tmp_path / "cre_ingest.py").write_text("import module_that_is_not_on_the_path\n")
    failures = launcher.entrypoint_smoke(tmp_path)
    assert len(failures) == 1
    assert failures[0].startswith("cre_ingest.py: rc=1") and "module_that_is_not_on_the_path" in failures[0]


def test_check_only_refuses_when_an_entry_point_is_broken(collector, monkeypatch, capsys):
    ticks = iter([(100, 0, 100, 800, 0), (130, 0, 130, 840, 0)])
    monkeypatch.setattr(launcher, "read_cpu_ticks", lambda _path: next(ticks))
    monkeypatch.setattr(launcher.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(launcher, "entrypoint_smoke", lambda: ["cre_validate.py: rc=1 boom"])
    collector.set_memory(16)
    assert launcher.main(["--check-only"]) == 1
    assert "entry point import failed: cre_validate.py" in capsys.readouterr().err


def test_missing_psi_prevents_false_ready(collector, capsys, monkeypatch):
    # The macOS fixture snapshots stderr before pytest starts call-phase capture.
    monkeypatch.setattr(launcher.sys, "stderr", sys.stderr)
    (launcher.PROC_ROOT / "pressure/memory").unlink()
    assert launcher.main(["--check-only"]) == 1
    assert "PSI" in capsys.readouterr().err
    assert not collector.audit_dir.exists()


@NON_ROOT
def test_sigterm_is_forwarded_once_and_runner_code_returned(api, collector, tmp_path):
    fixture = api("healthy")
    driver = tmp_path / "driver.py"
    driver.write_text(
        textwrap.dedent(
            f"""
            import sys
            sys.path.insert(0, {str(LINUX_DIR)!r})
            from pathlib import Path
            import cre_series_launcher as launcher
            if sys.platform != "linux":
                from types import SimpleNamespace
                launcher.sys = SimpleNamespace(platform="linux", executable=sys.executable, stderr=sys.stderr)
            launcher.COLLECTOR_DIR = Path({str(collector.root)!r})
            launcher.PROC_ROOT = Path({str(tmp_path / "proc")!r})
            launcher.LOCAL_API_URL = {fixture.url!r}
            launcher.CPU_DIAGNOSTIC_SAMPLE_SECONDS = 0.0
            sys.exit(launcher.main(sys.argv[1:]))
            """
        ),
        encoding="utf-8",
    )
    environment = {**os.environ, "SYNTHETIC_WAIT": "1"}
    process = subprocess.Popen(
        [sys.executable, str(driver), *_series_argv(str(collector.env_file), "--sources", "svn")],
        env=environment,
    )
    started = Path(str(collector.record) + ".started")
    deadline = time.monotonic() + 20
    while not started.exists() and time.monotonic() < deadline and process.poll() is None:
        time.sleep(0.05)
    assert started.exists()
    process.send_signal(signal.SIGTERM)
    assert process.wait(timeout=20) == 130
    [audit] = collector.audits()
    assert audit["signalForwarded"] is True and audit["nativeExitCode"] == 130


@NON_ROOT
@pytest.mark.parametrize("sources,status,required", [
    ("matthews,essex-realty,foundry-commercial,cbre-dealflow", "not_required", []),
    ("svn,matthews", "per_source", ["svn"]),
])
def test_direct_scope_defers_api_readiness_without_changing_dispatch(
    collector, monkeypatch, sources, status, required,
):
    _point_at(monkeypatch, None)
    monkeypatch.setattr(launcher, "wait_local_api", lambda *a, **k: pytest.fail("API probe"))
    argv = _series_argv(str(collector.env_file), "--sources", sources)
    invocation = launcher.parse_invocation(argv)
    assert launcher.main(argv) == 0
    worker = json.loads(collector.record.read_text())
    assert worker["argv"] == invocation.series_command(sys.executable, collector.root)[2:]
    [audit] = collector.audits()
    assert audit["localApiReadiness"] == {
        "ready": None, "status": status, "scope": "source_dependency_policy",
        "requiredSources": required,
    }
    assert audit["hostAdmission"]["admitted"] is True


@NON_ROOT
@pytest.mark.parametrize("sources", ["matthews", "svn,matthews"])
def test_direct_scope_keeps_memory_pressure_fence(collector, monkeypatch, sources):
    _point_at(monkeypatch, None)
    collector.set_memory(2)
    monkeypatch.setattr(launcher, "wait_local_api", lambda *a, **k: pytest.fail("API probe"))
    assert launcher.main(_series_argv(str(collector.env_file), "--sources", sources)) == 1
    assert not collector.record.exists()
    [audit] = collector.audits()
    assert audit["status"] == "admission_refused"
    assert audit["hostAdmission"]["admissionReason"] == "memory_pressure"
