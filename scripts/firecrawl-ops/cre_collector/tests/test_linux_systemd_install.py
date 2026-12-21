"""Offline tests for linux/install_systemd.py and linux/cre_data_age_check.py.

Rendering and create-only installation run against temporary directories and a
recording stand-in for systemctl; nothing is enabled, started or reloaded on
the host.
"""

from __future__ import annotations

import json
import os
import pwd
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

COLLECTOR_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(COLLECTOR_DIR / "linux"))

import cre_data_age_check as data_age
import install_systemd as installer

SHA = "0123456789abcdef0123456789abcdef01234567"
LAUNCHER_ARGS = [
    "--expected-sha", SHA,
    "--work-deadline-seconds", "21600",
    "--acknowledge-database-writes",
    "--env-file", "/home/cre/.config/cre/equire.env",
    "--sources", "svn,srs",
    "--pipeline",
]
BASE = ["--name", "daily", "--user", "cre", "--on-calendar", "*-*-* 02:30:00",
        "--path", "/opt/node/bin:/usr/bin:/bin"]


@pytest.fixture(autouse=True)
def no_host_systemd(monkeypatch, tmp_path):
    """Every systemctl call goes to a recorder; calendar checks stay offline."""
    log = tmp_path / "systemctl.log"
    recorder = tmp_path / "systemctl"
    recorder.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{log}"\n', encoding="utf-8")
    recorder.chmod(0o755)
    monkeypatch.setattr(installer, "SYSTEMCTL", str(recorder))
    monkeypatch.setattr(installer, "SYSTEMD_ANALYZE", "cre-test-no-systemd-analyze")
    return log


def _units(*extra: str, launcher_args=LAUNCHER_ARGS) -> dict[str, str]:
    plan, _ = installer.plan_from_args([*BASE, *extra, "--", *launcher_args])
    return installer.render_units(plan)


def _directives(text: str) -> list[str]:
    return [line for line in text.splitlines() if "=" in line and not line.startswith("#")]


def test_partial_cloud_additions_reach_daily_and_age_units():
    roster = "svn,daum-commercial,newmark"
    units = _units(launcher_args=[
        *LAUNCHER_ARGS[:-3], "--sources", roster, "--pipeline",
        "--allow-cloud-blocked-source", "daum-commercial",
        "--allow-cloud-blocked-source", "newmark",
        "--cloud-blocked-override-reason", "Approved recurring inventory checks",
        "--admit-daum-verified-subset", "--daum-subset-policy", "tenure-and-empty-title-v2",
    ])
    daily = units["cre-series-daily.service"]
    assert '"--admit-daum-verified-subset" "--daum-subset-policy" "tenure-and-empty-title-v2"' in daily
    assert daily.count('"--allow-cloud-blocked-source"') == 2
    for unit in (daily, units["cre-data-age-daily.service"]):
        assert f'"--sources" "{roster}"' in unit


def test_series_unit_is_a_bounded_oneshot_without_restart_loops():
    service = _units()["cre-series-daily.service"]
    directives = _directives(service)
    assert "Type=oneshot" in directives and "Restart=no" in directives
    assert not any(line.startswith("Restart=") and line != "Restart=no" for line in directives)
    assert f"TimeoutStartSec={21600 + installer.DEFAULT_SETTLE_MARGIN_SECONDS}" in directives
    assert "User=cre" in directives and "Group=cre" in directives
    assert not any(line.startswith(("Requires=", "BindsTo=")) for line in directives)
    assert not any("docker" in line.lower() for line in directives if line.startswith("ExecStart"))
    exec_start = next(line for line in directives if line.startswith("ExecStart="))
    for word in ["--expected-sha", SHA, "--env-file", "/home/cre/.config/cre/equire.env"]:
        assert f'"{word}"' in exec_start
    assert "POSTGRES" not in service
    assert '"--pipeline"' in exec_start and "--source-workers" not in exec_start
    rollback = _units(launcher_args=[*LAUNCHER_ARGS, "--source-workers", "2"])
    assert '"--source-workers" "2"' in rollback["cre-series-daily.service"]


@pytest.mark.parametrize("extra, persistent", [((), "true"), (("--no-persistent",), "false")])
def test_timer_catch_up_is_explicit(extra, persistent):
    timer = _units(*extra)["cre-series-daily.timer"]
    assert f"Persistent={persistent}" in _directives(timer)
    assert "OnCalendar=*-*-* 02:30:00" in timer and "Unit=cre-series-daily.service" in timer


def test_data_age_unit_checks_the_same_sources():
    service = _units()["cre-data-age-daily.service"]
    assert '"--sources" "svn,srs"' in service and "cre_data_age_check.py" in service


@pytest.mark.parametrize(
    "value, quoted",
    [
        ("plain", '"plain"'),
        ('a "quoted" word', '"a \\"quoted\\" word"'),
        ("100% and $HOME and \\n", '"100%% and $$HOME and \\\\n"'),
    ],
)
def test_systemd_quoting_disables_specifiers_and_variables(value, quoted):
    assert installer.systemd_quote(value) == quoted


@pytest.mark.parametrize(
    "argv",
    [
        [*BASE, "--", *LAUNCHER_ARGS[:-3], "--sources", "svn,jll"],  # blocked key, no override
        [*BASE, "--", "--check-only"],
        [*BASE, *LAUNCHER_ARGS],  # launcher args without --
        ["--name", "Daily", *BASE[2:], "--", *LAUNCHER_ARGS],
        [*BASE[:2], "--user", "root", *BASE[4:], "--", *LAUNCHER_ARGS],
        [*BASE, "--on-calendar", "daily\nExecStartPre=/bin/sh", "--", *LAUNCHER_ARGS],
        [*BASE, "--settle-margin-seconds", "30", "--", *LAUNCHER_ARGS],
        [*BASE, "--python", "python3", "--", *LAUNCHER_ARGS],
        [*BASE, "--enable", "--", *LAUNCHER_ARGS],
    ],
)
def test_invalid_requests_render_nothing(argv, capsys):
    assert installer.main(argv) == 2
    assert capsys.readouterr().out == ""


def test_preview_and_output_dir_never_touch_systemd(no_host_systemd, tmp_path, capsys):
    assert installer.main([*BASE, "--", *LAUNCHER_ARGS]) == 0
    assert "nothing was written, installed, enabled or started" in capsys.readouterr().out
    output = tmp_path / "rendered"
    assert installer.main([*BASE, "--output-dir", str(output), "--", *LAUNCHER_ARGS]) == 0
    assert sorted(path.name for path in output.iterdir()) == sorted(_units())
    # Re-rendering identical content is idempotent; a changed unit is refused.
    assert installer.main([*BASE, "--output-dir", str(output), "--", *LAUNCHER_ARGS]) == 0
    before = (output / "cre-series-daily.service").read_text()
    assert installer.main([*BASE, "--settle-margin-seconds", "600", "--output-dir", str(output),
                           "--", *LAUNCHER_ARGS]) == 2
    assert (output / "cre-series-daily.service").read_text() == before
    assert not no_host_systemd.exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="the service account must be non-root")
@pytest.mark.parametrize("enable", [False, True])
def test_install_reloads_and_enables_only_on_request(no_host_systemd, tmp_path, enable):
    user = pwd.getpwuid(os.geteuid()).pw_name
    argv = [*BASE[:2], "--user", user, *BASE[4:], "--install", "--systemd-dir", str(tmp_path / "units")]
    if enable:
        argv.append("--enable")
    assert installer.main([*argv, "--", *LAUNCHER_ARGS]) == 0
    calls = no_host_systemd.read_text().splitlines()
    expected = ["daemon-reload"]
    if enable:
        expected.append("enable --now cre-series-daily.timer cre-data-age-daily.timer")
    assert calls == expected


# --- failure alert (--notify-env-file) -----------------------------------------

NOTIFY_ENV = "/home/cre/.config/cre/notify.env"
ON_FAILURE = "OnFailure=cre-notify@%n.service"
ON_SUCCESS = "OnSuccess=cre-result@%n.service"
ON_START = "Wants=cre-start@%n.service"


def _section(text: str, name: str) -> list[str]:
    lines, inside = [], False
    for line in text.splitlines():
        if line.startswith("["):
            inside = line == f"[{name}]"
        elif inside and line:
            lines.append(line)
    return lines


def test_notify_flag_reports_series_results_and_only_failed_age_checks():
    plain = _units()
    alerted = _units("--notify-env-file", NOTIFY_ENV)
    assert "cre-notify@.service" not in plain
    assert not any("OnFailure" in text or "OnSuccess" in text for text in plain.values())
    starter = "cre-start@cre-series-daily.service.service"
    assert set(alerted) == set(plain) | {"cre-notify@.service", "cre-result@.service", starter}
    assert alerted["cre-notify@.service"] == alerted["cre-result@.service"]
    for unit in ("cre-series-daily.service", "cre-data-age-daily.service"):
        headers = _section(alerted[unit], "Unit")
        assert headers.count(ON_FAILURE) == 1
        assert headers.count(ON_SUCCESS) == (1 if unit == "cre-series-daily.service" else 0)
        assert headers.count(ON_START) == (1 if unit == "cre-series-daily.service" else 0)
        stripped = alerted[unit]
        for hook in (ON_START, ON_FAILURE, ON_SUCCESS):
            stripped = stripped.replace(hook + "\n", "")
        assert stripped == plain[unit]
    assert "After=network-online.target docker.service" in alerted[starter]
    assert '"%i" --starting --follow' in alerted[starter]
    assert {
        "Type=exec", "User=cre", "Group=cre", "Restart=no", "NoNewPrivileges=yes",
        f"EnvironmentFile={NOTIFY_ENV}", f"RuntimeMaxSec={21600 + installer.DEFAULT_SETTLE_MARGIN_SECONDS}",
    } <= set(_section(alerted[starter], "Service"))
    assert "equire.env" not in alerted[starter] and "[Install]" not in alerted[starter]
    assert "After=cre-start@%i.service" in alerted["cre-result@.service"]
    assert "After=cre-start@" not in alerted["cre-series-daily.service"]
    for unit in ("cre-series-daily.timer", "cre-data-age-daily.timer"):
        assert alerted[unit] == plain[unit]


def test_progress_lifetime_tracks_each_named_series_without_conflicting_shared_templates(tmp_path):
    for name, margin in (("daily", "120"), ("weekly", "600")):
        plan, _ = installer.plan_from_args([
            *BASE, "--name", name, "--notify-env-file", NOTIFY_ENV, "--settle-margin-seconds", margin,
            "--", *LAUNCHER_ARGS,
        ])
        units = installer.render_units(plan)
        installer.write_create_only(tmp_path, units)
        starter = (tmp_path / f"cre-start@cre-series-{name}.service.service").read_text()
        assert f"RuntimeMaxSec={21600 + int(margin)}" in _directives(starter)


def test_notify_template_is_a_bounded_oneshot_that_loads_the_webhook_file():
    template = _units("--notify-env-file", NOTIFY_ENV)["cre-notify@.service"]
    service = _section(template, "Service")
    assert f"EnvironmentFile={NOTIFY_ENV}" in service  # no "-": a missing file fails loudly
    assert {"Type=oneshot", "User=cre", "Group=cre", "TimeoutStartSec=60", "NoNewPrivileges=yes"} <= set(service)
    assert [line for line in service if line.startswith("Restart=")] in ([], ["Restart=no"])
    exec_start = next(line for line in service if line.startswith("ExecStart="))
    assert exec_start.endswith(f'"{installer.FAILURE_NOTIFY}" "--unit" "%i"')
    assert "[Install]" not in template and "OnFailure" not in template and "OnSuccess" not in template
    assert "equire.env" not in template


@pytest.mark.parametrize(
    "value",
    [
        "notify.env",                               # relative
        "/home/cre/.config/cre/my notify.env",      # whitespace splits EnvironmentFile=
        "/home/cre/%h/notify.env",                  # systemd specifier
        "/home/cre/$HOME/notify.env",
        "/home/cre/notify.env\nExecStartPre=/bin/sh",
        LAUNCHER_ARGS[LAUNCHER_ARGS.index("--env-file") + 1],  # the database credential file
    ],
)
def test_unsafe_notify_env_file_renders_nothing(value, capsys):
    assert installer.main([*BASE, "--notify-env-file", value, "--", *LAUNCHER_ARGS]) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "--notify-env-file" in captured.err


@pytest.mark.skipif(os.geteuid() == 0, reason="the service account must be non-root")
def test_install_adds_the_template_but_enable_never_enables_it(no_host_systemd, tmp_path):
    user = pwd.getpwuid(os.geteuid()).pw_name
    env_file = tmp_path / "notify.env"
    env_file.write_text("", encoding="utf-8")
    env_file.chmod(0o600)
    units_dir = tmp_path / "units"
    argv = [*BASE[:2], "--user", user, *BASE[4:], "--notify-env-file", str(env_file),
            "--install", "--enable", "--systemd-dir", str(units_dir), "--", *LAUNCHER_ARGS]
    assert installer.main(argv) == 0
    assert "cre-notify@.service" in {path.name for path in units_dir.iterdir()}
    calls = no_host_systemd.read_text().splitlines()
    assert calls == ["daemon-reload", "enable --now cre-series-daily.timer cre-data-age-daily.timer"]


@pytest.mark.skipif(os.geteuid() == 0, reason="the service account must be non-root")
@pytest.mark.parametrize("problem", ["missing", "world-readable", "executable", "unreadable", "linked"])
def test_install_refuses_an_unusable_notify_env_file(no_host_systemd, tmp_path, capsys, problem):
    user = pwd.getpwuid(os.geteuid()).pw_name
    env_file = tmp_path / "notify.env"
    if problem != "missing":
        env_file.write_text("", encoding="utf-8")
        env_file.chmod({"world-readable": 0o644, "executable": 0o700, "unreadable": 0, "linked": 0o600}[problem])
        if problem == "linked":
            os.link(env_file, tmp_path / "other")
    units_dir = tmp_path / "units"
    argv = [*BASE[:2], "--user", user, *BASE[4:], "--notify-env-file", str(env_file),
            "--install", "--systemd-dir", str(units_dir), "--", *LAUNCHER_ARGS]
    assert installer.main(argv) == 2
    assert "--notify-env-file" in capsys.readouterr().err
    assert not units_dir.exists() and not no_host_systemd.exists()


# --- data-age check ----------------------------------------------------------

NOW = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)


def _manifest(root: Path, name: str, states: dict[str, str], finished: datetime, status: str) -> None:
    directory = root / name
    directory.mkdir(parents=True)
    stamp = finished.isoformat().replace("+00:00", "Z")
    manifest = {
        "schema_version": 1,
        "status": status,
        "config": {"sources": list(states)},
        "sources": {
            key: {"state": state, "attempts": [{"finished_at": stamp}]} for key, state in states.items()
        },
    }
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def test_data_age_uses_newest_successful_series_result(tmp_path):
    _manifest(tmp_path, "old", {"svn": "complete", "srs": "complete"}, NOW - timedelta(hours=50), "complete")
    _manifest(tmp_path, "new", {"svn": "complete", "srs": "failed_source"}, NOW - timedelta(hours=2),
              "complete_with_source_failures")
    (tmp_path / "broken").mkdir()
    (tmp_path / "broken" / "manifest.json").write_text("{", encoding="utf-8")
    report = data_age.evaluate(("svn", "srs", "hanley"), max_age_hours=36, series_root=tmp_path, now=NOW)
    states = {row["source"]: (row["state"], row["series"]) for row in report["sources"]}
    assert states == {"svn": ("fresh", "new"), "srs": ("stale", "old"), "hanley": ("missing", None)}
    assert report["manifestsUnreadable"] == 1 and report["ok"] is False
    assert report["scope"] == "local_series_artifact_age_not_database_readback"


def test_data_age_ignores_a_retired_feed_named_by_the_installed_unit(tmp_path, capsys):
    # The installed unit still lists berger-commercial; it has no result and must
    # not turn the daily freshness check red.
    finished = datetime.now(timezone.utc) - timedelta(hours=3)
    _manifest(tmp_path, "run", {"svn": "complete"}, finished, "complete")
    argv = ["--sources", "svn,berger-commercial", "--series-root", str(tmp_path), "--json"]
    assert data_age.main(argv) == 0
    report = json.loads(capsys.readouterr().out)
    assert [row["source"] for row in report["sources"]] == ["svn"]
    with pytest.raises(SystemExit):
        data_age.main(["--sources", "berger-commercial", "--series-root", str(tmp_path)])


@pytest.mark.parametrize("age_hours, code", [(3, 0), (40, 1), (-24, 1)])
def test_data_age_exit_code_follows_freshness(tmp_path, capsys, age_hours, code):
    finished = datetime.now(timezone.utc) - timedelta(hours=age_hours)
    _manifest(tmp_path, "run", {"svn": "complete"}, finished, "complete")
    assert data_age.main(["--sources", "svn", "--series-root", str(tmp_path), "--json"]) == code
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is (code == 0)
    if age_hours < 0:
        assert report["sources"][0]["state"] == "future"


@pytest.mark.parametrize("tampered", [False, True])
def test_data_age_counts_verified_writes_from_an_unfinished_pipeline_series(tmp_path, monkeypatch, tampered):
    # A run that stopped before the series recorded its results still wrote and
    # read back these sources. Altered evidence is never counted.
    from tests.test_pipeline_configuration import RUN_ID
    from tests.test_scheduled_deadline_priority import case

    prior_dir, _current_dir, _current, _prior, child, _receipt = case(tmp_path, monkeypatch)
    if tampered:
        report = prior_dir / "runs" / RUN_ID / child["pipeline"]["units"][0]["validation_path"]
        report.write_bytes(report.read_bytes() + b" ")
    now = datetime.fromisoformat(child["finished_at"].replace("Z", "+00:00")) + timedelta(hours=2)
    report = data_age.evaluate(("cbre", "colliers", "savills"), max_age_hours=36, series_root=tmp_path, now=now)
    states = {row["source"]: row["state"] for row in report["sources"]}
    if tampered:
        assert states == {"cbre": "missing", "colliers": "missing", "savills": "missing"}
    else:
        assert states == {"cbre": "fresh", "colliers": "fresh", "savills": "missing"}
        assert report["sources"][0]["series"] == prior_dir.name
    assert report["manifestsUnreadable"] == 0
    assert json.loads((prior_dir / "manifest.json").read_text())["sources"]["cbre"]["state"] == "interrupted"
