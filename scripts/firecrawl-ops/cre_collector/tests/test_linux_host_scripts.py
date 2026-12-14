"""Offline tests for linux/provision_host.sh and linux/verify_host.sh.

Only syntax, argument validation and --plan run here: each case exits before
the scripts touch the host (both refuse non-root before any change). The full
provisioning path is exercised in a disposable Ubuntu 24.04 container and on
the supervised server trial, not in this suite. The static checks pin the
activation boundary: neither script may install or enable a series unit, write
a database credential, or read the credentials file.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

LINUX_DIR = Path(__file__).resolve().parents[1] / "linux"
REPO_ROOT = Path(__file__).resolve().parents[4]
HEALTHCHECK = REPO_ROOT / "scripts" / "firecrawl-ops" / "firecrawl_healthcheck.sh"
PROVISION = LINUX_DIR / "provision_host.sh"
VERIFY = LINUX_DIR / "verify_host.sh"
SHA = "0123456789abcdef0123456789abcdef01234567"
BASH = shutil.which("bash")

pytestmark = pytest.mark.skipif(BASH is None, reason="bash is required")


def run(script: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [BASH, str(script), *args], capture_output=True, text=True, timeout=30, check=False
    )


@pytest.mark.parametrize("script", [PROVISION, VERIFY])
def test_scripts_parse(script: Path) -> None:
    result = subprocess.run([BASH, "-n", str(script)], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_plan_lists_every_step_and_changes_nothing(tmp_path: Path) -> None:
    result = run(PROVISION, "--sha", SHA, "--plan", "--skip-stack", "--swap-gib", "0")
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("Plan (nothing changed):")
    steps = re.findall(r"^\s*(\d+)\. ", result.stdout, flags=re.MULTILINE)
    assert steps == [str(n) for n in range(1, 13)]
    assert "cushman-wakefield,lee-associates,marcus-millichap,svn" in result.stdout
    assert "(SKIPPED)" in result.stdout
    assert "not installed or enabled" in result.stdout


@pytest.mark.parametrize(
    "args, message",
    [
        ([], "--sha must be a full 40-character commit"),
        (["--sha", SHA[:39]], "--sha must be a full 40-character commit"),
        (["--sha", SHA.upper()], "--sha must be a full 40-character commit"),
        (["--sha", SHA, "--swap-gib", "x"], "--swap-gib must be 0 to 99"),
        (["--sha", SHA, "--bundle", "relative.bundle"], "--bundle must be an absolute path"),
        (["--sha", SHA, "--repo-url", "https://github.com/a/b.git"], "github.com SSH URL"),
        (["--sha", SHA, "--repo-url", "git@evil.example:a/b.git"], "github.com SSH URL"),
        (["--sha", SHA, "--surprise"], "unknown argument"),
    ],
)
def test_provision_rejects_bad_arguments(args: list[str], message: str) -> None:
    result = run(PROVISION, *args, "--plan")
    assert result.returncode == 2
    assert message in result.stderr
    assert result.stdout == ""


@pytest.mark.skipif(os.geteuid() == 0, reason="checks the non-root refusal")
def test_provision_refuses_non_root_before_any_change() -> None:
    result = run(PROVISION, "--sha", SHA)
    assert result.returncode == 2
    assert "run as root" in result.stderr


@pytest.mark.parametrize("args", [[], ["--sha", "abc"], ["--sha", SHA, "--surprise"]])
def test_verify_rejects_bad_arguments(args: list[str]) -> None:
    result = run(VERIFY, *args)
    assert result.returncode == 2


@pytest.mark.skipif(os.geteuid() == 0, reason="checks the non-root refusal")
def test_verify_refuses_non_root() -> None:
    result = run(VERIFY, "--sha", SHA)
    assert result.returncode == 2
    assert "run as root" in result.stderr


@pytest.mark.parametrize("script", [PROVISION, VERIFY])
def test_scripts_stop_short_of_activation(script: Path) -> None:
    text = script.read_text(encoding="utf-8")
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    # No series unit install or enable, and no systemctl call on a series timer.
    assert not re.search(r"install_systemd\.py[^\n]*--(install|enable)\b", code)
    assert not re.search(r"--install\b", code)
    assert not re.search(r"systemctl[^\n]*(enable|start)[^\n]*cre-(series|data-age)", code)
    # No database credential written, and the credentials file is never read.
    assert "POSTGRES_URL" not in code
    assert not re.search(r"(cat|head|tail|grep|source|\.)\s+[\"']?\$CRED", code)
    # No production launcher run: only --check-only may call the launcher.
    for match in re.finditer(r"cre_series_launcher\.py([^\n]*)", code):
        assert "--check-only" in match.group(1)


def test_provision_pins_github_and_docker_keys() -> None:
    text = PROVISION.read_text(encoding="utf-8")
    assert "ssh-keyscan" not in text
    assert (
        'GITHUB_HOST_KEY="github.com ssh-ed25519 '
        'AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"'
    ) in text
    assert 'DOCKER_KEY_FPR="9DC858229FC7DD38854AE2D88D81803C0EBFCD88"' in text
    assert "StrictHostKeyChecking=yes" in text


def test_provision_renders_units_into_review_folder_only() -> None:
    text = PROVISION.read_text(encoding="utf-8")
    render = re.search(r"install_systemd\.py\"(.*?)--pipeline", text, flags=re.DOTALL)
    assert render is not None
    assert '--output-dir "$REVIEW_DIR/daily"' in render.group(1)
    assert '--sources "$PILOT_SOURCES"' in render.group(1)


def test_stack_unit_starts_only_api_and_its_dependencies() -> None:
    text = PROVISION.read_text(encoding="utf-8")
    [start] = re.findall(r"^ExecStart=/usr/bin/docker compose (.*)$", text, flags=re.MULTILINE)
    # Naming `api` brings up exactly its depends_on set; an unnamed `up` would
    # also start the unused experimental FoundationDB services.
    assert start.split()[-1] == "api", start
    compose = (REPO_ROOT / "docker-compose.yaml").read_text(encoding="utf-8")
    api_section = re.search(r"^  api:\n(.*?)(?=^  [a-z][\w-]*:\n)", compose, flags=re.MULTILINE | re.DOTALL)
    assert api_section is not None
    deps = re.search(r"depends_on:\n((?:\s{6}[\w-]+:\n(?:\s{8}.*\n)*)+)", api_section.group(1))
    assert deps is not None
    names = sorted(re.findall(r"^\s{6}([\w-]+):$", deps.group(1), flags=re.MULTILINE))
    assert names == ["nuq-postgres", "playwright-service", "rabbitmq", "redis"]
    assert "foundationdb" not in api_section.group(1)
    verify = VERIFY.read_text(encoding="utf-8")
    assert '"api nuq-postgres playwright-service rabbitmq redis"' in verify


def _healthcheck_stubs(tmp_path: Path) -> tuple[dict[str, str], Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "docker-calls.log"
    (bin_dir / "docker").write_text(
        f'#!/bin/sh\necho "$*" >> "{calls}"\necho "permission denied" >&2\nexit 1\n', encoding="utf-8"
    )
    (bin_dir / "curl").write_text(
        '#!/bin/sh\ncase "$*" in\n'
        '  */v2/scrape*) printf \'{"success":true,"data":{"markdown":"Example Domain"}}\' ;;\n'
        '  *) printf \'Firecrawl API\' ;;\nesac\n',
        encoding="utf-8",
    )
    for stub in bin_dir.iterdir():
        stub.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if not k.startswith("FIRECRAWL_HEALTHCHECK")}
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    env["API_URL"] = "http://127.0.0.1:3002"
    env["FIRECRAWL_HEALTHCHECK_RETRY_DELAY"] = "0"
    return env, calls


def _run_healthcheck(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [BASH, str(HEALTHCHECK)], capture_output=True, text=True, timeout=60, check=False, env=env
    )


def test_healthcheck_skip_mode_passes_without_docker_access(tmp_path: Path) -> None:
    env, calls = _healthcheck_stubs(tmp_path)
    env["FIRECRAWL_HEALTHCHECK_DOCKER"] = "skip"
    result = _run_healthcheck(env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "skipped: FIRECRAWL_HEALTHCHECK_DOCKER=skip" in result.stdout
    logged = calls.read_text(encoding="utf-8") if calls.exists() else ""
    # Only the informational ingress diagnostic may still try Docker.
    assert "--no-trunc" not in logged and "image inspect" not in logged and "images api" not in logged


def test_healthcheck_default_still_requires_docker(tmp_path: Path) -> None:
    env, _ = _healthcheck_stubs(tmp_path)
    result = _run_healthcheck(env)
    assert result.returncode == 1
    assert "permission denied" in result.stdout


def test_healthcheck_skip_mode_still_gates_on_the_scrape(tmp_path: Path) -> None:
    env, _ = _healthcheck_stubs(tmp_path)
    (tmp_path / "bin" / "curl").write_text(
        '#!/bin/sh\ncase "$*" in\n  */v2/scrape*) printf \'{"success":false}\' ;;\n'
        '  *) printf \'Firecrawl API\' ;;\nesac\n',
        encoding="utf-8",
    )
    env["FIRECRAWL_HEALTHCHECK_DOCKER"] = "skip"
    result = _run_healthcheck(env)
    assert result.returncode == 1
    assert '"success": false' in result.stdout


def test_healthcheck_rejects_unknown_docker_mode(tmp_path: Path) -> None:
    env, _ = _healthcheck_stubs(tmp_path)
    env["FIRECRAWL_HEALTHCHECK_DOCKER"] = "off"
    result = _run_healthcheck(env)
    assert result.returncode == 2
    assert "must be require or skip" in result.stderr
