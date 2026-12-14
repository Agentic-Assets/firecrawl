#!/usr/bin/env bash
# =============================================================================
# verify_host.sh - read-only readiness check for a host prepared by
# provision_host.sh. It leaves host configuration untouched, keeps probe files
# in private temporary directories, and never reads the credentials file,
# installs or enables a series timer, or writes to the database.
#
# Run as root on the server:
#   sudo bash verify_host.sh --sha <full-reviewed-sha> [--skip-stack] [--no-probe]
#
# Options:
#   --sha SHA      the reviewed commit the checkout must sit on (required)
#   --skip-stack   the stack was not provisioned (skips the API, ingress and probe checks)
#   --no-probe     skip the no-database collection probe (it fetches up to three public
#                  listings from Interra's direct feed and builds SQL without
#                  connecting. This also skips the separate local API smoke.)
#
# Exit codes: 0 every check passed, 1 at least one check failed, 2 bad arguments.
# =============================================================================
set -uo pipefail   # deliberately NOT -e: run every check and tally the results.

SERVICE_USER="cre"
SERVICE_HOME="/srv/cre"
CHECKOUT="$SERVICE_HOME/firecrawl"
COLLECTOR="$CHECKOUT/scripts/firecrawl-ops/cre_collector"
CRED_FILE="$SERVICE_HOME/.config/cre/equire.env"
MIN_COMPOSE="2.24.4"
NODE_MAJOR="24"
PROBE_SOURCE="interra-realty"
PROBE_LIMIT=3

SHA=""; SKIP_STACK=0; PROBE=1
while [ $# -gt 0 ]; do
  case "$1" in
    --sha)
      [ $# -ge 2 ] || { printf 'verify: --sha needs a value\n' >&2; exit 2; }
      SHA="$2"; shift 2 ;;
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
as_user() { runuser -u "$SERVICE_USER" -- env -i HOME="$SERVICE_HOME" PATH="/opt/node/bin:/usr/local/bin:/usr/bin:/bin" "$@"; }
version_ge() { [ "$(printf '%s\n%s\n' "$2" "$1" | sort -V | head -1)" = "$2" ]; }

verify_no_series_units() {
  local installed loaded
  # systemd 255 returns 1 for a glob with no matching unit files. Filter a
  # successful full query locally so pipefail still catches inspection errors.
  local filter='$1 ~ /^cre-(series|data-age)-.*[.](service|timer)$/'
  if ! installed=$(systemctl list-unit-files --full --no-legend --no-pager | awk "$filter") ||
     ! loaded=$(systemctl list-units --all --plain --full --no-legend --no-pager | awk "$filter"); then
    fail "could not inspect CRE scheduler state"
  elif [ -n "$installed" ] || [ -n "$loaded" ]; then
    fail "CRE series or data-age units are already installed or loaded"
    printf '%s\n' "$installed" "$loaded" | sed '/^$/d; s/^/         /'
  else
    pass "no series unit installed or scheduled (activation is a separate approved step)"
  fi
}

validate_interra_staging() {
  as_user python3 -I - "$PROBE_SOURCE" "$PROBE_LIMIT" "$1" "$2" <<'PY'
import json
import re
import sys
from pathlib import Path

source, limit, artifact_path, sql_path = sys.argv[1:]
artifact = json.loads(Path(artifact_path).read_text(encoding="utf-8"))
rows = artifact["listings"]
sources = artifact["sources"]
meta = artifact["runMeta"]
if (
    not 0 < len(rows) <= int(limit) or len(sources) != 1
    or meta.get("mode") != "full" or meta.get("transactions") != ["sale"]
    or meta.get("maxItemsPerSource") != int(limit) or meta.get("evidenceOnly")
):
    sys.exit("collection artifact does not match the bounded sale probe")
entry = sources[0]
if (
    entry.get("sourceKey") != source or entry.get("transaction") != "sale"
    or entry.get("supported") is not True or entry.get("error")
    or (entry.get("truncated") is True and len(rows) != int(limit))
    or entry.get("listingsCollected") != len(rows)
):
    sys.exit("collection artifact does not contain a successful Interra sale pass")
ids = set()
for row in rows:
    identity = row.get("id")
    if (
        row.get("sourceKey") != source or row.get("transactionMode") != "sale"
        or not isinstance(identity, str) or not re.fullmatch(r"[1-9][0-9]*", identity)
        or identity in ids
    ):
        sys.exit("collection artifact contains an invalid or duplicate Interra listing ID")
    ids.add(identity)

sql = Path(sql_path).read_text(encoding="utf-8")
stage = re.search(r"^COPY _stage \(slug, external_id,[^\n]*\) FROM stdin;\n(.*?)^\\\.$", sql, re.M | re.S)
staged = [line.split("\t", 2)[:2] for line in stage[1].rstrip("\n").split("\n")] if stage else []
if sorted(staged) != sorted([source, identity] for identity in ids):
    sys.exit("generated SQL did not stage exactly the collected Interra listing IDs")
print(f"{len(ids)} identified Interra sale listings staged")
PY
}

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
checkout_safe=1
for path in "$SERVICE_HOME" "$CHECKOUT" "$CHECKOUT/.git"; do
  if [ -L "$path" ] || [ ! -d "$path" ] || [ "$(stat -c '%u' "$path")" != 0 ] ||
     [ -n "$(find "$path" -maxdepth 0 -perm /022 -print)" ]; then
    fail "checkout path is not administrator-controlled: $path"
    checkout_safe=0
  fi
done
if [ "$checkout_safe" = 1 ]; then
  if ! untrusted=$(find "$CHECKOUT" \( -path "$COLLECTOR/node_modules" -o -path "$COLLECTOR/out" \) -prune -o \
       \( ! -user root -o \( ! -type l -perm /022 \) \) -print -quit) || [ -n "$untrusted" ]; then
    fail "checkout has an untrusted or unreadable path${untrusted:+: $untrusted}"
    checkout_safe=0
  fi
fi
if [ "$checkout_safe" = 1 ]; then
  head_sha=$(as_user git -C "$CHECKOUT" rev-parse HEAD 2>/dev/null || true)
  if [ "$head_sha" = "$SHA" ]; then
    pass "checkout at $SHA"
  else
    fail "checkout at ${head_sha:-unknown}, expected $SHA"
    checkout_safe=0
  fi
  if dirty=$(as_user git -C "$CHECKOUT" status --porcelain 2>/dev/null) && [ -z "$dirty" ]; then
    pass "checkout clean"
  else
    fail "checkout dirty or unreadable (the runner requires a clean tree)"
    checkout_safe=0
  fi
  if as_user git -C "$CHECKOUT" for-each-ref --format='%(objectname)' refs/remotes/origin/ | grep -Fx "$SHA" >/dev/null; then
    pass "reviewed SHA matches a local origin tracking tip"
  else
    fail "reviewed SHA has no matching local origin tracking tip"
    checkout_safe=0
  fi
fi
if [ ! -L "$COLLECTOR/node_modules" ] && as_user test -x "$COLLECTOR/node_modules/.bin/tsx"; then
  pass "collector's installed tsx is executable"
else
  fail "collector's installed tsx is missing or not executable (rerun provision_host.sh)"
  checkout_safe=0
fi

# ---------------------------------------------------------------------------
section "Slack chart support"
if as_user rsvg-convert --version >/dev/null 2>&1 &&
   as_user test -r /usr/share/fonts/truetype/dejavu/DejaVuSans.ttf; then
  pass "Slack chart renderer and font available"
else
  info "Slack charts need librsvg2-bin and fonts-dejavu-core. Text notifications remain available."
fi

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
REVIEW_DIR="$SERVICE_HOME/units-review/$SHA/daily"
for unit in cre-series-daily.service cre-series-daily.timer cre-data-age-daily.service cre-data-age-daily.timer; do
  [ -f "$REVIEW_DIR/$unit" ] && pass "rendered $unit" || fail "missing rendered $unit in $REVIEW_DIR"
done
verify_no_series_units

# ---------------------------------------------------------------------------
section "Launcher host admission (--check-only: samples memory/CPU, no API call, no dispatch)"
if [ "$checkout_safe" = 0 ]; then
  info "skipped (unverified checkout)"
else
  if out=$(as_user python3 "$COLLECTOR/linux/cre_series_launcher.py" --check-only 2>&1); then
    pass "launcher admits this host"
  else
    fail "launcher refused this host"
  fi
  printf '%s\n' "$out" | sed 's/^/         /'
fi

# ---------------------------------------------------------------------------
section "Firecrawl stack"
if [ "$SKIP_STACK" = 1 ] || [ "$checkout_safe" = 0 ]; then
  info "skipped (--skip-stack or unsafe checkout)"
else
  if enabled=$(systemctl is-enabled cre-firecrawl-stack.service 2>/dev/null) && [ "$enabled" = enabled ]; then
    pass "stack unit enabled at boot"
  else
    fail "cre-firecrawl-stack.service not confirmed enabled"
  fi
  if systemctl is-active --quiet cre-firecrawl-stack.service; then
    pass "stack unit active"
  else
    fail "cre-firecrawl-stack.service not confirmed active"
  fi
  # The unit starts `api` and its four dependencies only; FoundationDB is an
  # unused experimental NuQ backend and must not be running.
  COMPOSE=(docker compose -f docker-compose.yaml -f docker-compose.loopback.yaml)
  if running=$(cd "$CHECKOUT" && "${COMPOSE[@]}" ps --services --status running | sort | tr '\n' ' ' | sed 's/ $//') &&
     [ "$running" = "api nuq-postgres playwright-service rabbitmq redis" ]; then
    pass "running services are the five the collector needs"
  else
    fail "running services differ from api, nuq-postgres, playwright-service, rabbitmq, redis: ${running:-none}"
  fi
  if built_sha=$(cd "$CHECKOUT" && "${COMPOSE[@]}" exec -T api cat /app/BUILD_SHA) && [ "$built_sha" = "$SHA" ]; then
    pass "running API image has reviewed build SHA $SHA"
  else
    fail "running API image does not report the reviewed build SHA $SHA"
  fi
  if curl --disable --noproxy '*' -fsS -o /dev/null -m 5 http://127.0.0.1:3002/; then pass "API answers on 127.0.0.1:3002"; else fail "API not answering on 127.0.0.1:3002"; fi
  if binds=$(ss -ltnH '( sport = :3002 )' 2>/dev/null | awk '{print $4}' | sort -u) && [ "$binds" = '127.0.0.1:3002' ]; then
    pass "port 3002 bound to loopback only"
  else
    fail "port 3002 binding is not loopback-only: ${binds:-nothing listening}"
  fi
  if ingress=$(cd "$CHECKOUT" && python3 -I scripts/firecrawl-ops/firecrawl_ingress_check.py --api-url http://127.0.0.1:3002 2>&1) &&
     printf '%s\n' "$ingress" | grep -q '^Ingress: inspected API publications are loopback-only' &&
     ! printf '%s\n' "$ingress" | grep -q 'WARNING'; then
    pass "ingress check clean"
  else
    fail "ingress check did not confirm loopback-only API publication"
  fi
  printf '%s\n' "$ingress" | sed 's/^/         /'
fi

# ---------------------------------------------------------------------------
section "No-database collection probe"
if [ "$SKIP_STACK" = 1 ] || [ "$PROBE" = 0 ] || [ "$checkout_safe" = 0 ]; then
  info "skipped"
else
  if curl --disable --noproxy '*' -fsS --connect-timeout 5 --max-time 60 \
       -H 'Content-Type: application/json' -d '{"url":"https://www.iana.org/domains/reserved","formats":["markdown"],"maxAge":0}' \
       http://127.0.0.1:3002/v2/scrape | python3 -I -c '
import json, sys
response = json.load(sys.stdin)
data = response.get("data") or {}
markdown = data.get("markdown")
status = (data.get("metadata") or {}).get("statusCode")
sys.exit(not (response.get("success") is True and status == 200
              and isinstance(markdown, str) and "iana" in markdown.lower()
              and "rfc 2606" in markdown.lower()))'; then
    pass "local /v2/scrape returned the IANA reserved domains reference"
  else
    fail "local /v2/scrape did not return the IANA reference with HTTP 200"
  fi
  probe_dir=$(as_user mktemp -d /tmp/cre-verify.XXXXXX) || { fail "could not create a private probe directory"; exit 1; }
  probe_logs=$(mktemp -d /tmp/cre-verify-logs.XXXXXX) || { fail "could not create a private probe log directory"; exit 1; }
  if ! (cd "$COLLECTOR" && as_user env FIRECRAWL_API_URL=http://127.0.0.1:3002 \
          timeout 900 ./node_modules/.bin/tsx collect.ts --source="$PROBE_SOURCE" --transaction=sale \
          --max-items="$PROBE_LIMIT" --out="$probe_dir/probe.json") >"$probe_logs/collect.log" 2>&1; then
    fail "Interra probe collection failed (log $probe_logs/collect.log)"
  elif ! (cd "$COLLECTOR" && as_user python3 cre_ingest.py --in "$probe_dir/probe.json" \
          --dry-run --keep-artifacts "$probe_dir") >"$probe_logs/ingest.log" 2>&1; then
    fail "Interra ingest --dry-run failed (log $probe_logs/ingest.log)"
  elif result=$(validate_interra_staging "$probe_dir/probe.json" "$probe_dir/ingest.sql" 2>"$probe_logs/stage.log"); then
    pass "$result in the dry-run SQL without a database connection"
    info "probe artifacts at $probe_dir"
  else
    fail "dry-run SQL did not stage the collected Interra listings (log $probe_logs/stage.log)"
  fi
  if dirty=$(as_user git -C "$CHECKOUT" status --porcelain 2>/dev/null) && [ -z "$dirty" ]; then
    pass "checkout still clean after the probe"
  else
    fail "checkout dirty or unreadable after the probe"
  fi
fi

# ---------------------------------------------------------------------------
printf '\n%s passed, %s failed.\n' "$PASS" "$FAIL"
if [ "$FAIL" = 0 ]; then
  printf 'Ready for activation review. Nothing is scheduled and nothing has written to the database.\n'
  exit 0
fi
exit 1
