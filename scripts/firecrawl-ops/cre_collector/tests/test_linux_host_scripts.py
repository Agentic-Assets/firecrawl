"""Offline tests for linux/provision_host.sh and linux/verify_host.sh.

Syntax, argument validation and --plan run without touching the host. The
scheduler and dry-run checks use a stubbed systemctl and local artifacts. The
static checks pin the activation boundary: neither script may install or enable
a series unit, write a database credential, or read the credentials file.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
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
    assert "cushman-wakefield,lee-associates,svn" in result.stdout
    assert "https://github.com/Agentic-Assets/firecrawl.git" in result.stdout
    assert "(SKIPPED)" in result.stdout
    assert "not installed or enabled" in result.stdout


@pytest.mark.parametrize(
    "args, message",
    [
        ([], "--sha must be a full 40-character commit"),
        (["--sha"], "--sha needs a value"),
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
    result = run(PROVISION, "--plan", *args)
    assert result.returncode == 2
    assert message in result.stderr
    assert result.stdout == ""


@pytest.mark.skipif(os.geteuid() == 0, reason="checks the non-root refusal")
def test_provision_refuses_non_root_before_any_change() -> None:
    result = run(PROVISION, "--sha", SHA)
    assert result.returncode == 2
    assert "run as root" in result.stderr


@pytest.mark.parametrize("args", [[], ["--sha"], ["--sha", "abc"], ["--sha", SHA, "--surprise"]])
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


def test_private_checkout_is_still_explicitly_supported():
    url = "git@github.com:example/private.git"
    result = run(PROVISION, "--sha", SHA, "--repo-url", url, "--plan")
    assert result.returncode == 0 and url in result.stdout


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
    assert '--output-dir "$REVIEW_DIR/$SHA/daily"' in render.group(1)
    assert 'REVIEW_DIR="$SERVICE_HOME/units-review/$SHA/daily"' in VERIFY.read_text(encoding="utf-8")
    assert '--sources "$PILOT_SOURCES"' in render.group(1)


def test_chart_dependencies_are_provisioned_and_optional_at_verification() -> None:
    assert "librsvg2-bin fonts-dejavu-core" in PROVISION.read_text(encoding="utf-8")
    check = VERIFY.read_text(encoding="utf-8").split('section "Slack chart support"', 1)[1].split('section "', 1)[0]
    assert "as_user rsvg-convert --version" in check and "DejaVuSans.ttf" in check
    assert 'info "Slack charts need' in check and "fail " not in check


def test_stack_and_systemd_inputs_are_administrator_controlled() -> None:
    provision = PROVISION.read_text(encoding="utf-8")
    assert 'install -d -m 0750 -o root -g "$SERVICE_USER" "$SERVICE_HOME"' in provision
    assert 'PROVISION_DIR="/etc/cre-provision"' in provision
    assert 'as_user git clone' not in provision
    assert 'require_admin_checkout\ngit config' in provision
    assert 'for name in node_modules out; do' in provision
    verify = VERIFY.read_text(encoding="utf-8")
    assert 'for path in "$SERVICE_HOME" "$CHECKOUT" "$CHECKOUT/.git"' in verify
    assert '! -user root' in verify


def test_provision_and_verify_require_a_matching_origin_tip() -> None:
    ref_namespace = "refs/remotes/origin/"
    provision = PROVISION.read_text(encoding="utf-8")
    assert ref_namespace in provision
    assert 'at_origin_tip || die' in provision
    verify = VERIFY.read_text(encoding="utf-8")
    assert ref_namespace in verify
    assert 'fail "reviewed SHA has no matching local origin tracking tip"' in verify


def test_verify_requires_positive_ingress_and_a_real_scrape() -> None:
    verify = VERIFY.read_text(encoding="utf-8")
    assert re.search(r'if ingress=\$\([^\n]+firecrawl_ingress_check\.py[^\n]+\) &&', verify)
    assert '^Ingress: inspected API publications are loopback-only' in verify
    assert 'as_user python3 -I "$COLLECTOR/linux/scrape_probe.py"' in verify
    assert 'cre_ingest.py' in verify and '--dry-run' in verify
    assert './node_modules/.bin/tsx collect.ts' in verify


@pytest.mark.parametrize("success, status, markdown, expected", [
    (True, 200, "IANA domains\n[ RFC 2606 ]", 0),
    (True, 403, "IANA RFC 2606", 1),
    (False, 200, "IANA RFC 2606", 1),
    (True, 200, "IANA - access denied", 1),
    (True, 200, None, 1),
])
def test_scrape_probe_checks_page_evidence(monkeypatch, success, status, markdown, expected):
    from linux import scrape_probe

    payload = {"success": success, "data": {"metadata": {"statusCode": status}, "markdown": markdown}}

    def capture(argv, **kwargs):
        assert argv[-1] == "http://127.0.0.1:3002/v2/scrape"
        body = json.loads(argv[argv.index("-d") + 1])
        assert body["maxAge"] == 0 and body["url"] == "https://www.iana.org/domains/reserved"
        return subprocess.CompletedProcess(argv, 0, json.dumps(payload).encode() + b"200")

    monkeypatch.setattr(scrape_probe.subprocess, "run", capture)
    assert scrape_probe.check() is (expected == 0)


def test_scrape_probe_rejects_redirect_without_following_it(monkeypatch):
    from linux import scrape_probe

    def redirect(argv, **kwargs):
        assert not set(argv) & {"--location", "-L"}
        return subprocess.CompletedProcess(
            argv, 0, b'{"success":true,"data":{"metadata":{"statusCode":200},"markdown":"IANA RFC 2606"}}302',
        )

    monkeypatch.setattr(scrape_probe.subprocess, "run", redirect)
    assert not scrape_probe.check()


@pytest.mark.parametrize(("skipped", "probe", "failures", "expected"), [
    (0, 1, 0, 0), (1, 1, 0, 3), (0, 0, 0, 3), (1, 0, 1, 1),
])
def test_host_review_requires_complete_verification(skipped, probe, failures, expected):
    summary = VERIFY.read_text(encoding="utf-8").rsplit("# ---", 1)[1].split("\n", 1)[1]
    command = f"PASS=8 FAIL={failures} SKIP_STACK={skipped} PROBE={probe}\n" + summary
    result = subprocess.run([BASH, "-c", command], capture_output=True, text=True, timeout=3, check=False)
    assert result.returncode == expected
    assert ("Ready for activation review" in result.stdout) is (expected == 0)


@pytest.mark.parametrize("script", [PROVISION, VERIFY])
def test_running_api_has_to_report_the_reviewed_build_sha(script: Path) -> None:
    text = script.read_text(encoding="utf-8")
    assert re.search(r'if !? ?built_sha=\$\([^\n]+exec -T api cat /app/BUILD_SHA\)', text)
    assert re.search(r'\[ "\$built_sha" [!=]=? "\$SHA" \]', text)
    if script == PROVISION:
        assert 'build --build-arg "GIT_SHA=$SHA" api)' in text
        assert 'up -d --no-build api)' in text


def _bash_function(script: Path, name: str) -> str:
    text = script.read_text(encoding="utf-8")
    match = re.search(rf"^{name}\(\) \{{.*?^\}}$", text, flags=re.MULTILINE | re.DOTALL)
    assert match is not None
    return match[0]


@pytest.mark.parametrize("script, function", [
    (PROVISION, "require_no_series_units"),
    (VERIFY, "verify_no_series_units"),
])
@pytest.mark.parametrize("systemd_state, want", [
    ("clear", 0), ("installed", 1), ("loaded", 1), ("disabled-age", 1),
    ("files-query-failed", 1), ("units-query-failed", 1),
])
def test_scheduler_check_requires_successful_empty_queries(
    script: Path, function: str, systemd_state: str, want: int,
) -> None:
    stub = """
systemctl() {
    # Ubuntu 24.04 systemd 255 reports a nonzero status for unmatched globs.
    case "$*" in *cre-*) return 1 ;; esac
    printf 'cre-firecrawl-stack.service enabled enabled\\n'
    printf 'other.timer loaded active waiting cre-series-daily.timer\\n'
    case "$1:$SYSTEMD_STATE" in
        list-unit-files:disabled-age) printf 'cre-data-age-check.timer disabled enabled\\n' ;;
        list-unit-files:installed) printf 'cre-series-daily.timer enabled enabled\\n' ;;
        list-units:loaded) printf 'cre-series-daily.service loaded active running\\n' ;;
        list-unit-files:files-query-failed|list-units:units-query-failed) return 1 ;;
    esac
}
pass() { return 0; }
fail() { failed=1; }
die() { exit 1; }
failed=0
"""
    wrapped = f'set -o pipefail\n{stub}\n{_bash_function(script, function)}\n{function}\nexit "$failed"'
    env = {**os.environ, "SYSTEMD_STATE": systemd_state}
    result = subprocess.run(
        [BASH, "-c", wrapped], capture_output=True, text=True, timeout=5, check=False, env=env,
    )
    assert result.returncode == want, result.stdout + result.stderr


def test_probe_binds_interra_listing_identity_to_actual_ingest_dry_run(tmp_path: Path) -> None:
    source = "interra-realty"
    artifact = tmp_path / "probe.json"
    artifact.write_text(json.dumps({
        "runMeta": {"mode": "full", "transactions": ["sale"], "maxItemsPerSource": 3},
        "sources": [{"sourceKey": source, "transaction": "sale", "supported": True, "listingsCollected": 1}],
        "listings": [{
            "sourceKey": source, "transactionMode": "sale", "id": "123", "name": "Fixture property",
            "url": "https://interrarealty.com/listings/fixture/",
        }],
    }), encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(LINUX_DIR.parent / "cre_ingest.py"), "--in", str(artifact),
         "--dry-run", "--keep-artifacts", str(tmp_path)],
        capture_output=True, text=True, timeout=15, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "dry run: not connecting" in result.stderr

    sql = tmp_path / "ingest.sql"
    wrapped = (
        'as_user() { shift; "$TEST_PYTHON" "$@"; }\n'
        + _bash_function(VERIFY, "validate_interra_staging")
        + '\nPROBE_SOURCE=interra-realty PROBE_LIMIT=3 validate_interra_staging "$@"'
    )
    command = [BASH, "-c", wrapped, "validate-probe", str(artifact), str(sql)]
    env = {**os.environ, "TEST_PYTHON": sys.executable}
    result = subprocess.run(command, capture_output=True, text=True, timeout=5, check=False, env=env)
    assert result.returncode == 0, result.stderr
    assert "1 identified Interra sale listings staged" in result.stdout

    sql.write_text(sql.read_text(encoding="utf-8").replace(f"{source}\t123\t", f"{source}\t456\t", 1), encoding="utf-8")
    result = subprocess.run(command, capture_output=True, text=True, timeout=5, check=False, env=env)
    assert result.returncode == 1
    assert "did not stage exactly the collected Interra listing IDs" in result.stderr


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
