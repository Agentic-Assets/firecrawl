READ ~/AGENTS.md FIRST (skip if missing).

# linux Module

## Most Critical Rule

**Do not run `install_systemd.py --install` or `--enable`, or any production
launcher run, until Cayman's approval of the host, service owner, credentials,
observation window and rollback is recorded on the live refresh issue.**
Preview, `--output-dir`, `--check-only` and the data-age check are read-only.

**Sole writer.** The collector lock cannot serialize two machines. The cloud
host and the Windows desktop must never both be active writers; record the sole
writer on the live refresh issue before any production run.

**Cloud-blocked sources stay excluded.** `CLOUD_BLOCKED_SOURCE_KEYS` in
`cre_series_launcher.py` is the only list. Never add proxies, stealth or
anti-detection tooling, header spoofing or any other bot-check workaround. An
override needs the exact key plus a recorded reason.

## Boundaries

- Series only. The runner (`../cre_checkpoint_series.py`) owns the lock,
  checkout identity, CPU/memory watchdogs, work deadline and settlement; the
  launcher admits the start, pins the environment and propagates the exit.
- Use `scheduling.source_dependencies` for API admission. All-direct scopes record
  `not_required`; mixed scopes record `per_source` and leave holds to the matching
  shared runner. Preserve requested scope and every host, writer and settlement
  control. Stack-only scopes retain the bounded API wait.
- Pins and guard arguments mirror `../windows/Invoke-CreGuardedTier.ps1`;
  `tests/test_linux_series_launcher.py` fails when they drift apart.
- Never start, restart or require Docker; never read or print the env file;
  never pass a database URL on a command line; refuse root.
- Units are oneshot with no `Restart=`; the work timeout is `TimeoutStartSec`.
- The stack unit starts `api` only (its four dependencies follow); never an
  unnamed `up`. `docker-compose.lean.yaml` is opt-in and is adopted only after
  `lean_ab_trial.py --run` passes on the server. The service user has no Docker
  access, so the launcher sets `FIRECRAWL_HEALTHCHECK_DOCKER=skip` as host
  policy, apart from the Windows-identical pins.
- `provision_host.sh` stops short of activation and `verify_host.sh` is read-only:
  neither may install or enable a series unit, write a database credential or
  run a collection that writes to the database.

## Commands

```bash
python3 linux/cre_series_launcher.py --check-only
python3 linux/install_systemd.py --name <n> --user <u> --on-calendar '<cal>' -- <launcher args>  # preview
python3 linux/cre_data_age_check.py [--sources a,b] [--max-age-hours 36] [--json]
python3 -m pytest tests/test_linux_series_launcher.py tests/test_linux_systemd_install.py tests/test_linux_failure_notify.py tests/test_linux_host_scripts.py -q  # standalone clone, non-root
sudo bash linux/provision_host.sh --plan   # lists steps; a real run stops short of activation
sudo bash linux/verify_host.sh --sha <sha>  # read-only
```

Bootstrap, usage, missed-start behavior and rollback: [README.md](README.md).
Operator runbook: [Linux VPS (systemd)](../../../../docs/firecrawl-ops/references/guarded-incremental-tiers.md#linux-vps-systemd).
