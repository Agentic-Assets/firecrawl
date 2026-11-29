#!/usr/bin/env bash
# =============================================================================
# verify_host.sh - read-only readiness check for a host prepared by
# provision_host.sh. It changes nothing on the host, never reads or prints the
# credentials file's contents, never installs or enables a series timer and
# never writes to the database.
#
# Run as root on the server:
#   sudo bash verify_host.sh --sha <full-reviewed-sha> [--skip-stack] [--no-probe]
#
# Options:
#   --sha SHA      the reviewed commit the checkout must sit on (required)
#   --skip-stack   the stack was not provisioned (skips the API, ingress and probe checks)
#   --no-probe     skip the no-database collection probe (it fetches three public
#                  listings from interra-realty through the local Firecrawl API
#                  and builds the ingest SQL with --dry-run, which never connects)
#
# Exit codes: 0 every check passed, 1 at least one check failed, 2 bad arguments.
# =============================================================================
set -uo pipefail   # deliberately NOT -e: run every check and tally the results.

SERVICE_USER="cre"
SERVICE_HOME="/srv/cre"
CHECKOUT="$SERVICE_HOME/firecrawl"
COLLECTOR="$CHECKOUT/scripts/firecrawl-ops/cre_collector"
CRED_FILE="$SERVICE_HOME/.config/cre/equire.env"
REVIEW_DIR="$SERVICE_HOME/units-review/daily"
MIN_COMPOSE="2.24.4"
NODE_MAJOR="24"
PROBE_SOURCE="interra-realty"

SHA=""; SKIP_STACK=0; PROBE=1
while [ $# -gt 0 ]; do
  case "$1" in
    --sha) SHA="${2:-}"; shift 2 ;;
    --skip-stack) SKIP_STACK=1; shift ;;
    --no-probe) PROBE=0; shift ;;
    -h|--help) sed -n '2,19p' "$0"; exit 0 ;;
    *) printf 'verify: unknown option %s\n' "$1" >&2; exit 2 ;;
  esac
done
[[ "$SHA" =~ ^[0-9a-f]{40}$ ]] || { printf 'verify: --sha must be a lowercase full 40-character commit\n' >&2; exit 2; }
[ "$(id -u)" = 0 ] || { printf 'verify: run as root (docker and systemd checks need it)\n' >&2; exit 2; }

PASS=0; FAIL=0
pass() { printf '  PASS %s\n' "$1"; PASS=$((PASS + 1)); }
fail() { printf '  FAIL %s\n' "$1"; FAIL=$((FAIL + 1)); }
info() { printf '  ---- %s\n' "$1"; }
section() { printf '\n== %s ==\n' "$1"; }
as_user() { runuser -u "$SERVICE_USER" -- env HOME="$SERVICE_HOME" PATH="/opt/node/bin:/usr/local/bin:/usr/bin:/bin" "$@"; }
version_ge() { [ "$(printf '%s\n%s\n' "$2" "$1" | sort -V | head -1)" = "$2" ]; }

# ---------------------------------------------------------------------------
section "Host"
. /etc/os-release
[ "${ID:-}" = ubuntu ] && [ "${VERSION_ID:-}" = "24.04" ] && pass "Ubuntu 24.04" || fail "not Ubuntu 24.04 (${PRETTY_NAME:-unknown})"
if id "$SERVICE_USER" >/dev/null 2>&1; then
  groups_of=$(id -nG "$SERVICE_USER" | tr ' ' '\n')
  if printf '%s\n' "$groups_of" | grep -qxE 'docker|sudo|admin'; then
    fail "$SERVICE_USER is in the docker or sudo group"
  else
    pass "$SERVICE_USER exists, no sudo, not in docker"
  fi
else
  fail "service user $SERVICE_USER missing"
fi
node_v=$(/opt/node/bin/node --version 2>/dev/null || true)
[ "${node_v#v}" != "$node_v" ] && [ "${node_v#v$NODE_MAJOR.}" != "$node_v" ] && pass "node $node_v" || fail "node $NODE_MAJOR not at /opt/node (found ${node_v:-none})"
if docker info >/dev/null 2>&1; then pass "docker daemon answers"; else fail "docker daemon not answering"; fi
compose_v=$(docker compose version --short 2>/dev/null | sed 's/^v//')
[ -n "$compose_v" ] && version_ge "$compose_v" "$MIN_COMPOSE" && pass "docker compose $compose_v" || fail "docker compose ${compose_v:-missing} is older than $MIN_COMPOSE"

# ---------------------------------------------------------------------------
section "Checkout"
head_sha=$(as_user git -C "$CHECKOUT" rev-parse HEAD 2>/dev/null || true)
[ "$head_sha" = "$SHA" ] && pass "checkout at $SHA" || fail "checkout at ${head_sha:-unknown}, expected $SHA"
dirty=$(as_user git -C "$CHECKOUT" status --porcelain 2>/dev/null | wc -l)
[ "$dirty" = 0 ] && pass "checkout clean" || fail "checkout has $dirty changed paths (the runner refuses a dirty tree)"
[ -d "$COLLECTOR/node_modules" ] && pass "collector dependencies installed" || fail "collector node_modules missing (rerun provision_host.sh)"

# ---------------------------------------------------------------------------
section "Credentials file (metadata only)"
if [ -f "$CRED_FILE" ]; then
  meta=$(stat -c '%a %U' "$CRED_FILE")
  case "$meta" in
    "600 $SERVICE_USER"|"400 $SERVICE_USER") pass "$CRED_FILE mode and owner: $meta" ;;
    *) fail "$CRED_FILE mode/owner is $meta (needs 0600 or 0400, owner $SERVICE_USER)" ;;
  esac
  if [ -s "$CRED_FILE" ]; then info "credentials file is filled (contents not read)"; else info "credentials file is empty: activation adds the database credential"; fi
else
  fail "$CRED_FILE missing"
fi

# ---------------------------------------------------------------------------
section "Series units (rendered, not active)"
for unit in cre-series-daily.service cre-series-daily.timer cre-data-age-daily.service cre-data-age-daily.timer; do
  [ -f "$REVIEW_DIR/$unit" ] && pass "rendered $unit" || fail "missing rendered $unit in $REVIEW_DIR"
done
active_timers=$(systemctl list-timers --all --no-legend 2>/dev/null | grep -oE 'cre-(series|data-age)-[A-Za-z0-9_-]+\.timer' | sort -u)
installed=$(ls /etc/systemd/system 2>/dev/null | grep -E '^cre-(series|data-age)-' || true)
if [ -z "$active_timers" ] && [ -z "$installed" ]; then
  pass "no series unit installed or scheduled (activation is a separate approved step)"
else
  fail "series units already installed or scheduled: $(printf '%s ' $installed $active_timers)"
fi

# ---------------------------------------------------------------------------
section "Launcher host admission (--check-only: samples memory/CPU, no API call, no dispatch)"
if out=$(as_user python3 "$COLLECTOR/linux/cre_series_launcher.py" --check-only 2>&1); then
  pass "launcher admits this host"
else
  fail "launcher refused this host"
fi
printf '%s\n' "$out" | sed 's/^/         /'

# ---------------------------------------------------------------------------
section "Firecrawl stack"
if [ "$SKIP_STACK" = 1 ]; then
  info "skipped (--skip-stack)"
else
  [ "$(systemctl is-enabled cre-firecrawl-stack.service 2>/dev/null)" = enabled ] && pass "stack unit enabled at boot" || fail "cre-firecrawl-stack.service not enabled"
  [ "$(systemctl is-active cre-firecrawl-stack.service 2>/dev/null)" = active ] && pass "stack unit active" || fail "cre-firecrawl-stack.service not active"
  # The unit starts `api` and its four dependencies only; FoundationDB is an
  # unused experimental NuQ backend and must not be running.
  running=$(cd "$CHECKOUT" && docker compose -f docker-compose.yaml -f docker-compose.loopback.yaml ps --services --status running 2>/dev/null | sort | tr '\n' ' ' | sed 's/ $//')
  if [ "$running" = "api nuq-postgres playwright-service rabbitmq redis" ]; then
    pass "running services are the five the collector needs"
  else
    fail "running services differ from api, nuq-postgres, playwright-service, rabbitmq, redis: ${running:-none}"
  fi
  if curl -fsS -o /dev/null -m 5 http://127.0.0.1:3002/; then pass "API answers on 127.0.0.1:3002"; else fail "API not answering on 127.0.0.1:3002"; fi
  binds=$(ss -ltnH '( sport = :3002 )' 2>/dev/null | awk '{print $4}' | sort -u)
  if [ -n "$binds" ] && ! printf '%s\n' "$binds" | grep -vqE '^127\.0\.0\.1:3002$'; then
    pass "port 3002 bound to loopback only"
  else
    fail "port 3002 binding is not loopback-only: ${binds:-nothing listening}"
  fi
  ingress=$(cd "$CHECKOUT" && python3 scripts/firecrawl-ops/firecrawl_ingress_check.py --api-url http://127.0.0.1:3002 2>&1)
  if printf '%s\n' "$ingress" | grep -q 'WARNING'; then fail "ingress check raised a warning"; else pass "ingress check clean"; fi
  printf '%s\n' "$ingress" | sed 's/^/         /'
fi

# ---------------------------------------------------------------------------
section "No-database collection probe"
if [ "$SKIP_STACK" = 1 ] || [ "$PROBE" = 0 ]; then
  info "skipped"
else
  probe_dir=$(as_user mktemp -d /tmp/cre-verify.XXXXXX)
  if as_user bash -c "cd '$COLLECTOR' && FIRECRAWL_API_URL=http://127.0.0.1:3002 timeout 900 npx tsx collect.ts --source=$PROBE_SOURCE --transaction=sale --max-items=3 --out='$probe_dir/probe.json'" >"$probe_dir.collect.log" 2>&1 \
     && [ -s "$probe_dir/probe.json" ]; then
    pass "collected up to 3 $PROBE_SOURCE listings through the local API"
  else
    fail "probe collection failed (log $probe_dir.collect.log)"
  fi
  if [ -s "$probe_dir/probe.json" ]; then
    if as_user bash -c "cd '$COLLECTOR' && python3 cre_ingest.py --in '$probe_dir/probe.json' --dry-run" >"$probe_dir.ingest.log" 2>&1; then
      pass "ingest --dry-run built SQL without connecting"
    else
      fail "ingest --dry-run failed (log $probe_dir.ingest.log)"
    fi
  fi
  dirty=$(as_user git -C "$CHECKOUT" status --porcelain 2>/dev/null | wc -l)
  [ "$dirty" = 0 ] && pass "checkout still clean after the probe" || fail "the probe left $dirty changed paths in the checkout"
fi

# ---------------------------------------------------------------------------
printf '\n%s passed, %s failed.\n' "$PASS" "$FAIL"
if [ "$FAIL" = 0 ]; then
  printf 'Ready for activation review. Nothing is scheduled and nothing has written to the database.\n'
  exit 0
fi
exit 1
