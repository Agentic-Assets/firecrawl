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
