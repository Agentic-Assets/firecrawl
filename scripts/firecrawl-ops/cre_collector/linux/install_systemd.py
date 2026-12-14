#!/usr/bin/env python3
"""Render, and only on request install, systemd units for the Linux collector.

Default output is a preview on stdout. ``--output-dir`` writes the rendered
files for review. ``--install`` copies them create-only into the systemd
directory and reloads systemd; it still enables and starts nothing.
``--enable`` (only with ``--install``) runs ``systemctl enable --now`` on the
timer. Activation needs the approvals in linux/README.md.
``--notify-env-file`` (optional) reports series starts, outcomes and data-age failures.
Both services gain OnFailure and only the series gains OnSuccess. The
notification template is installed, never enabled.

Units:
  cre-series-<name>.service   Type=oneshot launcher run, no Restart= loop,
                              TimeoutStartSec = work deadline + settle margin
  cre-series-<name>.timer     OnCalendar schedule, Persistent= catch-up
  cre-data-age-<name>.service read-only series artifact age check
  cre-data-age-<name>.timer   its schedule
  cre-notify@.service         optional failure notice
  cre-result@.service         optional terminal series result
  cre-start@cre-series-<name>.service.service  optional progress observer
"""

from __future__ import annotations

import argparse
import os
import pwd
import re
import shutil
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

LINUX_DIR = Path(__file__).resolve().parent
COLLECTOR_DIR = LINUX_DIR.parent
if str(LINUX_DIR) not in sys.path:
    sys.path.insert(0, str(LINUX_DIR))

import cre_data_age_check
import cre_series_launcher

LAUNCHER = LINUX_DIR / "cre_series_launcher.py"
DATA_AGE_CHECK = LINUX_DIR / "cre_data_age_check.py"
FAILURE_NOTIFY = LINUX_DIR / "cre_failure_notify.py"
NOTIFY_TEMPLATE = "cre-notify@"
RESULT_TEMPLATE = "cre-result@"
START_TEMPLATE = "cre-start@"
SYSTEMCTL = "systemctl"
SYSTEMD_ANALYZE = "systemd-analyze"
DEFAULT_SYSTEMD_DIR = Path("/etc/systemd/system")

# Installer policy. The settle margin is time after the runner's own work
# deadline for cooperative cancellation and settlement before systemd stops
# the unit; the stop timeout bounds the final SIGTERM-to-SIGKILL window.
SETTLE_MARGIN_BOUNDS = (60, 3600)
DEFAULT_SETTLE_MARGIN_SECONDS = 900
STOP_TIMEOUT_SECONDS = 120
DATA_AGE_TIMEOUT_SECONDS = 300
NOTIFY_TIMEOUT_SECONDS = 60
MAX_CALENDAR_ENTRIES = 4
DEFAULT_PYTHON = "/usr/bin/python3"
DEFAULT_PATH = "/usr/local/bin:/usr/bin:/bin"
NAME_PATTERN = re.compile(r"[a-z0-9][a-z0-9-]{0,48}")
ACCOUNT_PATTERN = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
CALENDAR_PATTERN = re.compile(r"[A-Za-z0-9 :*,./~+-]{1,120}")


class InstallerError(ValueError):
    pass


def _check_text(name: str, value: str) -> str:
    if not value or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise InstallerError(f"{name} must be nonempty text without control characters")
    return value


def _check_unit_path(name: str, value: str) -> str:
    """An absolute path written unquoted into a unit: no specifier, variable or word split."""
    _check_text(name, value)
    if not value.startswith("/"):
        raise InstallerError(f"{name} must be an absolute path")
    if any(ch.isspace() or ch in "%$\\\"'" for ch in value):
        raise InstallerError(f"{name} must not contain whitespace, quotes, % or $")
    return value


def systemd_quote(value: str) -> str:
    """Quote one ExecStart/Environment word: no specifier or variable expansion."""
    _check_text("unit argument", value)
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("%", "%%")
        .replace("$", "$$")
    )
    return f'"{escaped}"'


@dataclass(frozen=True)
class UnitPlan:
    name: str
    user: str
    group: str
    python: str
    path: str
    calendars: tuple[str, ...]
    persistent: bool
    settle_margin_seconds: int
    launcher_args: tuple[str, ...]
    work_deadline_seconds: int
    data_age_args: tuple[str, ...]
    data_age_calendars: tuple[str, ...]
    notify_env_file: str | None = None

    @property
    def series_timeout_seconds(self) -> int:
        return self.work_deadline_seconds + self.settle_margin_seconds

    @property
    def series_unit(self) -> str:
        return f"cre-series-{self.name}"

    @property
    def data_age_unit(self) -> str:
        return f"cre-data-age-{self.name}"


def _timer(description: str, unit: str, calendars: tuple[str, ...], persistent: bool) -> str:
    lines = [
        "[Unit]",
        f"Description={description}",
        "",
        "[Timer]",
        *(f"OnCalendar={calendar}" for calendar in calendars),
        # Persistent=true runs one catch-up start after the host was off or the
        # timer inactive at a scheduled time (several missed times collapse to
        # one). A trigger that fires while the service is still active is
        # skipped, never queued, which is the IgnoreNew overlap behavior.
        f"Persistent={'true' if persistent else 'false'}",
        "AccuracySec=1min",
        "RandomizedDelaySec=0",
        f"Unit={unit}.service",
        "",
        "[Install]",
        "WantedBy=timers.target",
        "",
    ]
    return "\n".join(lines)


def _service(
    description: str,
    plan: UnitPlan,
    command: list[str],
    timeout_start: int,
    *,
    notify_success: bool = False,
) -> str:
    hooks = []
    if plan.notify_env_file:
        hooks.append(f"OnFailure={NOTIFY_TEMPLATE}%n.service")
        if notify_success:
            # A separate weak dependency keeps Slack out of the collector's
            # environment and startup critical path.
            hooks.append(f"Wants={START_TEMPLATE}%n.service")
            hooks.append(f"OnSuccess={RESULT_TEMPLATE}%n.service")
    lines = [
        "[Unit]",
        f"Description={description}",
        # Ordering only: the launcher waits for the local API and never starts,
        # restarts or requires Docker.
        "After=network-online.target docker.service",
        "Wants=network-online.target",
        *hooks,
        "",
        "[Service]",
        "Type=oneshot",
        f"User={plan.user}",
        f"Group={plan.group}",
        f"WorkingDirectory={COLLECTOR_DIR}",
        "UMask=0077",
        "Environment=" + systemd_quote(f"PATH={plan.path}"),
        "Environment=PYTHONUNBUFFERED=1",
        "ExecStart=" + " ".join(systemd_quote(word) for word in command),
        f"TimeoutStartSec={timeout_start}",
        f"TimeoutStopSec={STOP_TIMEOUT_SECONDS}",
        # SIGTERM reaches the launcher, which forwards it once to the runner;
        # anything left after TimeoutStopSec gets SIGKILL across the cgroup.
        "KillMode=mixed",
        "KillSignal=SIGTERM",
        "Restart=no",
        "NoNewPrivileges=yes",
        "PrivateTmp=yes",
        "",
    ]
    return "\n".join(lines)


def _notify_template(plan: UnitPlan, *, starting: bool = False) -> str:
    # Started by the service hooks; it has no [Install] section, so nothing
    # can enable it. EnvironmentFile= has no "-" prefix: a missing webhook file
    # fails this unit loudly instead of skipping the alert.
    command = " ".join(systemd_quote(word) for word in (plan.python, str(FAILURE_NOTIFY), "--unit"))
    lines = [
        "[Unit]",
        "Description=CRE collector notification for %i",
        # Start alongside the producer even during boot. Ordering after the
        # oneshot itself would wait until the entire collection had ended.
        "After=network-online.target docker.service" if starting else f"After={START_TEMPLATE}%i.service",
        "",
        "[Service]",
        # Terminal hooks order after exec, never after the progress loop exits.
        "Type=exec" if starting else "Type=oneshot",
        *([f"RuntimeMaxSec={plan.series_timeout_seconds}"] if starting else []),
        f"User={plan.user}",
        f"Group={plan.group}",
        "UMask=0077",
        f"EnvironmentFile={plan.notify_env_file}",
        "Environment=PYTHONUNBUFFERED=1",
        # "%i" is the one word not passed through systemd_quote: the specifier
        # must expand to the triggering unit's name.
        f'ExecStart={command} "%i"' + (" --starting --follow" if starting else ""),
        f"TimeoutStartSec={NOTIFY_TIMEOUT_SECONDS}",
        "Restart=no",
        "NoNewPrivileges=yes",
        "PrivateTmp=yes",
        "",
    ]
    return "\n".join(lines)


def render_units(plan: UnitPlan) -> dict[str, str]:
    series_command = [plan.python, str(LAUNCHER), *plan.launcher_args]
    data_age_command = [plan.python, str(DATA_AGE_CHECK), *plan.data_age_args]
    units = {
        f"{plan.series_unit}.service": _service(
            f"CRE checkpoint series ({plan.name})",
            plan,
            series_command,
            plan.series_timeout_seconds,
            notify_success=True,
        ),
        f"{plan.series_unit}.timer": _timer(
            f"CRE checkpoint series schedule ({plan.name})",
            plan.series_unit,
            plan.calendars,
            plan.persistent,
        ),
        f"{plan.data_age_unit}.service": _service(
            f"CRE series data-age check ({plan.name})",
            plan,
            data_age_command,
            DATA_AGE_TIMEOUT_SECONDS,
        ),
        f"{plan.data_age_unit}.timer": _timer(
            f"CRE series data-age check schedule ({plan.name})",
            plan.data_age_unit,
            plan.data_age_calendars,
            False,
        ),
    }
    if plan.notify_env_file:
        # With the same target for both hooks, systemd 255 omits MONITOR_*
        # and the notifier cannot bind a result to its triggering invocation.
        template = _notify_template(plan)
        units[f"{NOTIFY_TEMPLATE}.service"] = template
        units[f"{RESULT_TEMPLATE}.service"] = template
        # Each schedule has its own deadline. A shared start template would
        # conflict on create-only installation of a second schedule.
        units[f"{START_TEMPLATE}{plan.series_unit}.service.service"] = _notify_template(plan, starting=True)
    return units


def _calendars(values: list[str], option: str) -> tuple[str, ...]:
    if not 1 <= len(values) <= MAX_CALENDAR_ENTRIES:
        raise InstallerError(f"{option} takes 1 to {MAX_CALENDAR_ENTRIES} entries")
    for value in values:
        if not CALENDAR_PATTERN.fullmatch(value) or value != value.strip():
            raise InstallerError(f"{option} has an unsupported calendar expression")
    if len(set(values)) != len(values):
        raise InstallerError(f"duplicate {option} entries")
    return tuple(values)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="install_systemd.py",
        description=__doc__.split("\n\n")[0],
        epilog="Launcher arguments follow a literal --, e.g. -- --expected-sha <sha> ...",
    )
    parser.add_argument("--name", required=True, help="unit suffix: cre-series-<name>")
    parser.add_argument("--user", required=True, help="non-root service user")
    parser.add_argument("--group", help="service group (default: the user name)")
    parser.add_argument("--on-calendar", action="append", required=True)
    parser.add_argument("--no-persistent", action="store_true",
                        help="drop missed starts instead of one catch-up run")
    parser.add_argument("--settle-margin-seconds", type=int, default=DEFAULT_SETTLE_MARGIN_SECONDS)
    parser.add_argument("--python", default=DEFAULT_PYTHON)
    parser.add_argument("--path", help=f"unit PATH, must contain node (default: node's dir + {DEFAULT_PATH})")
    parser.add_argument("--data-age-on-calendar", action="append")
    parser.add_argument("--data-age-max-hours", type=int, default=cre_data_age_check.DEFAULT_MAX_AGE_HOURS)
    parser.add_argument("--notify-env-file",
                        help="absolute path of a root-readable file holding SLACK_BOT_TOKEN or SLACK_WEBHOOK_URL; "
                             "reports series starts, results and data-age failures to Slack")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--output-dir", type=Path, help="write rendered files here for review")
    mode.add_argument("--install", action="store_true",
                      help="create-only copy into --systemd-dir and daemon-reload; enables nothing")
    parser.add_argument("--systemd-dir", type=Path, default=DEFAULT_SYSTEMD_DIR)
    parser.add_argument("--enable", action="store_true",
                        help="with --install: systemctl enable --now the series and data-age timers")
    return parser


def _default_path() -> str:
    node = shutil.which("node")
    directories = [str(Path(node).resolve().parent)] if node else []
    for entry in DEFAULT_PATH.split(":"):
        if entry not in directories:
            directories.append(entry)
    return ":".join(directories)


def plan_from_args(argv: list[str]) -> tuple[UnitPlan, argparse.Namespace]:
    if "--" not in argv:
        raise InstallerError("launcher arguments must follow a literal --")
    split = argv.index("--")
    args = build_parser().parse_args(argv[:split])
    launcher_args = tuple(argv[split + 1 :])
    _check_unit_path("the checkout path", str(COLLECTOR_DIR))
    if not NAME_PATTERN.fullmatch(args.name):
        raise InstallerError("--name must be lowercase letters, digits and hyphens")
    group = args.group or args.user
    for label, value in (("--user", args.user), ("--group", group)):
        if not ACCOUNT_PATTERN.fullmatch(value) or value == "root":
            raise InstallerError(f"{label} must be a non-root account name")
    if not args.python.startswith("/"):
        raise InstallerError("--python must be an absolute path")
    _check_text("--python", args.python)
    path = _check_text("--path", args.path or _default_path())
    if any(not entry.startswith("/") for entry in path.split(":")):
        raise InstallerError("--path entries must be absolute")
    low, high = SETTLE_MARGIN_BOUNDS
    if not low <= args.settle_margin_seconds <= high:
        raise InstallerError(f"--settle-margin-seconds must be between {low} and {high}")
    if args.enable and not args.install:
        raise InstallerError("--enable requires --install")
    try:
        invocation = cre_series_launcher.parse_invocation(list(launcher_args))
    except cre_series_launcher.LauncherUsageError as exc:
        raise InstallerError(f"launcher arguments: {exc}") from None
    if invocation.check_only:
        raise InstallerError("a scheduled unit cannot use --check-only")
    low_hours, high_hours = cre_data_age_check.MAX_AGE_HOURS_BOUNDS
    if not low_hours <= args.data_age_max_hours <= high_hours:
        raise InstallerError(f"--data-age-max-hours must be between {low_hours} and {high_hours}")
    notify_env_file = None
    if args.notify_env_file is not None:
        notify_env_file = _check_unit_path("--notify-env-file", args.notify_env_file)
        if os.path.normpath(notify_env_file) == os.path.normpath(invocation.env_file):
            # The alert unit must never load the database credential.
            raise InstallerError("--notify-env-file must not be the launcher --env-file")
    data_age_args = (
        "--max-age-hours", str(args.data_age_max_hours),
        "--sources", ",".join(invocation.sources),
    )
    plan = UnitPlan(
        name=args.name,
        user=args.user,
        group=group,
        python=args.python,
        path=path,
        calendars=_calendars(args.on_calendar, "--on-calendar"),
        persistent=not args.no_persistent,
        settle_margin_seconds=args.settle_margin_seconds,
        launcher_args=launcher_args,
        work_deadline_seconds=invocation.work_deadline_seconds,
        data_age_args=data_age_args,
        data_age_calendars=_calendars(
            args.data_age_on_calendar or ["*-*-* 06:00:00"], "--data-age-on-calendar"
        ),
        notify_env_file=notify_env_file,
    )
    return plan, args


def _validate_calendars_with_systemd(plan: UnitPlan) -> None:
    if shutil.which(SYSTEMD_ANALYZE) is None:
        return
    for calendar in (*plan.calendars, *plan.data_age_calendars):
        completed = subprocess.run(
            [SYSTEMD_ANALYZE, "calendar", calendar],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if completed.returncode != 0:
            raise InstallerError(f"systemd rejected calendar expression {calendar!r}")


def write_create_only(directory: Path, units: dict[str, str]) -> list[Path]:
    """Write every unit or none: refuse any existing file that differs."""
    directory.mkdir(parents=True, exist_ok=True)
    pending = []
    for filename, text in units.items():
        target = directory / filename
        if target.is_symlink():
            raise InstallerError(f"refusing symlinked unit path {target}")
        if target.exists():
            if target.read_text(encoding="utf-8") != text:
                raise InstallerError(f"{target} exists with different content; remove it deliberately first")
            continue
        pending.append((target, text))
    written = []
    for target, text in pending:
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
        written.append(target)
    return written


def _check_notify_env_file(path: str, service_uid: int) -> None:
    """Check metadata without reading the webhook before enabling notices."""
    try:
        info = os.lstat(path)
    except OSError:
        raise InstallerError("--notify-env-file does not exist") from None
    if not stat.S_ISREG(info.st_mode):
        raise InstallerError("--notify-env-file must be a regular file, not a link")
    if info.st_nlink != 1 or info.st_uid not in {0, service_uid}:
        raise InstallerError("--notify-env-file must be private to root or the service user")
    if stat.S_IMODE(info.st_mode) not in {0o600, 0o400}:
        raise InstallerError("--notify-env-file must be mode 0600 or 0400")


def _systemctl(*arguments: str) -> None:
    subprocess.run([SYSTEMCTL, *arguments], check=True)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        plan, args = plan_from_args(argv)
        _validate_calendars_with_systemd(plan)
        units = render_units(plan)
        if args.output_dir is not None:
            for path in write_create_only(args.output_dir, units):
                print(f"wrote {path}")
            return 0
        if not args.install:
            for filename, text in units.items():
                print(f"# ---- {filename} ----\n{text}")
            print("# Preview only: nothing was written, installed, enabled or started.")
            return 0
        try:
            account = pwd.getpwnam(plan.user)
        except KeyError:
            raise InstallerError(f"service user {plan.user!r} does not exist") from None
        if account.pw_uid == 0:
            raise InstallerError("the service user must not be uid 0")
        if plan.notify_env_file:
            _check_notify_env_file(plan.notify_env_file, account.pw_uid)
        for path in write_create_only(args.systemd_dir, units):
            print(f"installed {path}")
        _systemctl("daemon-reload")
        if args.enable:
            _systemctl("enable", "--now", f"{plan.series_unit}.timer", f"{plan.data_age_unit}.timer")
            print("enabled and started both timers")
        else:
            print("installed only: no timer was enabled or started (pass --enable after approval)")
        return 0
    except InstallerError as exc:
        print(f"install_systemd: {exc}", file=sys.stderr)
        return 2
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"install_systemd: {type(exc).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
