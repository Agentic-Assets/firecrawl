#!/usr/bin/env bash
# =============================================================================
# provision_host.sh - prepare a fresh Ubuntu 24.04 server for the CRE series.
#
# Automates the README "Ubuntu 24.04 bootstrap" and stops short of activation:
# it installs and starts the Firecrawl stack (loopback only), installs the
# collector, renders the series units into a review folder, and creates an
# EMPTY credentials file. It never installs or enables a series timer, never
# writes a database credential, never runs a collection that writes to the
# database, and never prints a secret. Activation stays a separate, approved
# step (linux/README.md).
#
# Run as root on the new server, from a copy of this file:
#   sudo bash provision_host.sh --sha <full-reviewed-sha> [options]
#
# Options:
#   --sha SHA            reviewed commit to check out (required, 40 hex)
#   --bundle FILE        clone from a git bundle copied to the server instead
#                        of GitHub (no GitHub credential on the host)
#   --repo-url URL       optional GitHub SSH URL for a private fork
#   --swap-gib N         swap file size, 0 to skip (default 4)
#   --skip-stack         do not build or start the Firecrawl stack
#   --plan               print the steps and exit without changing anything
#
# The default public checkout uses HTTPS without a GitHub key. For private
# SSH clones only, print a PUBLIC deploy key and exit 3 if access is missing.
# Add that key to the repository as a read-only deploy key, then rerun.
#
# Every step is idempotent; rerunning after a failure resumes safely.
# Exit codes: 0 done, 1 failed step, 2 bad arguments, 3 waiting on deploy key.
# =============================================================================
set -Eeuo pipefail
umask 022

SERVICE_USER="cre"
SERVICE_HOME="/srv/cre"
CHECKOUT="$SERVICE_HOME/firecrawl"
COLLECTOR_REL="scripts/firecrawl-ops/cre_collector"
CRED_DIR="$SERVICE_HOME/.config/cre"
REVIEW_DIR="$SERVICE_HOME/units-review"
PROVISION_DIR="/etc/cre-provision"
PILOT_SOURCES="cushman-wakefield,lee-associates,svn"
STACK_UNIT="/etc/systemd/system/cre-firecrawl-stack.service"
LOG_DIR="/var/log/cre-provision"
PUBLIC_URL="https://github.com/Agentic-Assets/firecrawl.git"
REPO_URL="$PUBLIC_URL"
DOCKER_KEY_FPR="9DC858229FC7DD38854AE2D88D81803C0EBFCD88"
MIN_COMPOSE="2.24.4"
GITHUB_HOST_KEY="github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
NODE_MAJOR="24"

SHA=""; BUNDLE=""; SWAP_GIB=4; SKIP_STACK=0; PLAN=0

usage() { sed -n '2,32p' "$0"; }
die() { printf 'provision: %s\n' "$1" >&2; exit "${2:-1}"; }
step() { printf '\n== %s ==\n' "$1"; }
ok() { printf '  OK   %s\n' "$1"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --sha|--bundle|--repo-url|--swap-gib) [ $# -ge 2 ] || die "$1 needs a value" 2 ;;
  esac
  case "$1" in
    --sha) SHA="${2:-}"; shift 2 ;;
    --bundle) BUNDLE="${2:-}"; shift 2 ;;
    --repo-url) REPO_URL="${2:-}"; shift 2 ;;
    --swap-gib) SWAP_GIB="${2:-}"; shift 2 ;;
    --skip-stack) SKIP_STACK=1; shift ;;
    --plan) PLAN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown argument: $1" 2 ;;
  esac
done

[[ "$SHA" =~ ^[0-9a-f]{40}$ ]] || die "--sha must be a full 40-character commit" 2
[[ "$SWAP_GIB" =~ ^[0-9]{1,2}$ ]] || die "--swap-gib must be 0 to 99" 2
if [ -n "$BUNDLE" ]; then
  [[ "$BUNDLE" = /* ]] || die "--bundle must be an absolute path" 2
fi
[[ "$REPO_URL" = "$PUBLIC_URL" || "$REPO_URL" =~ ^git@github\.com:[A-Za-z0-9._-]+/[A-Za-z0-9._-]+\.git$ ]] \
  || die "--repo-url must be a github.com SSH URL" 2

if [ "$PLAN" = 1 ]; then
  cat <<EOF
Plan (nothing changed):
 1. Check Ubuntu 24.04, root, memory, disk
 2. apt: base packages, Slack chart renderer and fonts, unattended security upgrades
 3. Docker Engine + compose plugin from Docker's signed apt repo (key $DOCKER_KEY_FPR)
 4. Node $NODE_MAJOR from nodejs.org, SHA-256 checked, in /opt/node
 5. Swap file ${SWAP_GIB} GiB (0 skips)
 6. Firewall: deny incoming except SSH
 7. Service user '$SERVICE_USER' (no sudo, no Docker access), protected home $SERVICE_HOME
 8. Administrator-owned checkout $CHECKOUT at $SHA (${BUNDLE:-$REPO_URL})
 9. Collector Node dependencies (cre_setup.sh --no-smoke)
10. Firecrawl stack built and started, API bound to 127.0.0.1:3002 only,
    started at boot by cre-firecrawl-stack.service$( [ "$SKIP_STACK" = 1 ] && echo ' (SKIPPED)')
11. Empty credentials file $CRED_DIR/equire.env (0600), not filled
12. Series units rendered for $PILOT_SOURCES in $REVIEW_DIR, not installed or enabled
EOF
  exit 0
fi

[ "$(id -u)" = 0 ] || die "run as root (sudo bash provision_host.sh ...)" 2
mkdir -p "$LOG_DIR"; chmod 0700 "$LOG_DIR"
LOG="$LOG_DIR/provision-$(date -u +%Y%m%dT%H%M%SZ).log"
exec > >(tee -a "$LOG") 2>&1
trap 'printf "\nprovision: failed at line %s (log %s)\n" "$LINENO" "$LOG" >&2' ERR
export DEBIAN_FRONTEND=noninteractive

as_user() { runuser -u "$SERVICE_USER" -- env HOME="$SERVICE_HOME" PATH="/opt/node/bin:/usr/local/bin:/usr/bin:/bin" "$@"; }
version_ge() { [ "$(printf '%s\n%s\n' "$2" "$1" | sort -V | head -1)" = "$2" ]; }

require_clean_checkout() {
  local dirty
  dirty=$(as_user git -C "$CHECKOUT" status --porcelain) && [ -z "$dirty" ] ||
    die "checkout dirty or unreadable by the service user"
}

require_admin_dir() {
  [ ! -L "$1" ] && [ -d "$1" ] && [ "$(stat -c '%u' "$1")" = 0 ] &&
    [ -z "$(find "$1" -maxdepth 0 -perm /022 -print)" ] ||
    die "refusing non-admin directory $1; preserve existing state and use a fresh host"
}

require_admin_checkout() {
  local untrusted
  require_admin_dir "$CHECKOUT"
  require_admin_dir "$CHECKOUT/.git"
  untrusted=$(find "$CHECKOUT" \
    \( -path "$CHECKOUT/$COLLECTOR_REL/node_modules" -o -path "$CHECKOUT/$COLLECTOR_REL/out" \) -prune -o \
    \( ! -user root -o \( ! -type l -perm /022 \) \) -print -quit)
  [ -z "$untrusted" ] || die "checkout has a non-admin path: $untrusted"
}

at_origin_tip() {
  git -C "$CHECKOUT" for-each-ref --format='%(objectname)' refs/remotes/origin/ | grep -Fx "$SHA" >/dev/null
}

require_no_series_units() {
  local installed loaded
  # systemd 255 returns 1 for a glob with no matching unit files. Filter a
  # successful full query locally so pipefail still catches inspection errors.
  local filter='$1 ~ /^cre-(series|data-age)-.*[.](service|timer)$/'
  installed=$(systemctl list-unit-files --full --no-legend --no-pager | awk "$filter") &&
    loaded=$(systemctl list-units --all --plain --full --no-legend --no-pager | awk "$filter") ||
    die "could not inspect CRE scheduler state"
  [ -z "$installed" ] && [ -z "$loaded" ] ||
    die "CRE series or data-age units are installed or loaded; provisioning requires a host before scheduler activation"
}

# ---------------------------------------------------------------------------
step "1. Host checks"
. /etc/os-release
[ "${ID:-}" = ubuntu ] && [ "${VERSION_ID:-}" = "24.04" ] || die "needs Ubuntu 24.04 (found ${PRETTY_NAME:-unknown})"
[ "$(uname -m)" = x86_64 ] || die "needs x86_64 (Node tarball and images assume amd64)"
mem_kib=$(awk '/^MemTotal:/ {print $2}' /proc/meminfo)
[ "$mem_kib" -ge $((7 * 1024 * 1024)) ] || die "needs at least 8 GB memory (found $((mem_kib / 1024)) MiB); the launcher's start floor is 4 GiB free"
disk_kib=$(df -Pk / | awk 'NR==2 {print $4}')
[ "$disk_kib" -ge $((40 * 1024 * 1024)) ] || die "needs at least 40 GB free on / for images and run artifacts"
if [ -e "$SERVICE_HOME" ] || [ -L "$SERVICE_HOME" ]; then require_admin_dir "$SERVICE_HOME"; fi
if [ -e "$CHECKOUT" ] || [ -L "$CHECKOUT" ]; then require_admin_checkout; fi
if [ -e "$PROVISION_DIR" ] || [ -L "$PROVISION_DIR" ]; then require_admin_dir "$PROVISION_DIR"; fi
require_no_series_units
ok "Ubuntu 24.04, $((mem_kib / 1024 / 1024)) GiB memory, $((disk_kib / 1024 / 1024)) GiB free"

# ---------------------------------------------------------------------------
step "2. Base packages"
apt-get update -q
apt-get install -y -q ca-certificates curl git gnupg iproute2 python3 postgresql-client ufw \
  unattended-upgrades xz-utils util-linux openssh-client librsvg2-bin fonts-dejavu-core
dpkg-reconfigure -f noninteractive unattended-upgrades >/dev/null
ok "base packages and unattended security upgrades"

# ---------------------------------------------------------------------------
step "3. Docker Engine"
if ! command -v docker >/dev/null 2>&1; then
  install -d -m 0755 /etc/apt/keyrings
  curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc.tmp
  fpr=$(gpg --show-keys --with-colons /etc/apt/keyrings/docker.asc.tmp | awk -F: '/^fpr:/ {print $10; exit}')
  [ "$fpr" = "$DOCKER_KEY_FPR" ] || { rm -f /etc/apt/keyrings/docker.asc.tmp; die "Docker apt key fingerprint mismatch"; }
  mv /etc/apt/keyrings/docker.asc.tmp /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
  printf 'deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu %s stable\n' \
    "$VERSION_CODENAME" > /etc/apt/sources.list.d/docker.list
  apt-get update -q
  apt-get install -y -q docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi
systemctl enable --now docker >/dev/null
compose_v=$(docker compose version --short | sed 's/^v//')
version_ge "$compose_v" "$MIN_COMPOSE" || die "docker compose $compose_v is older than $MIN_COMPOSE"
ok "docker $(docker version --format '{{.Server.Version}}'), compose $compose_v"

# ---------------------------------------------------------------------------
step "4. Node $NODE_MAJOR"
if ! [ -x /opt/node/bin/node ] || [ "$(/opt/node/bin/node -p 'process.versions.node.split(".")[0]')" != "$NODE_MAJOR" ]; then
  tmp=$(mktemp -d)
  base="https://nodejs.org/dist/latest-v${NODE_MAJOR}.x"
  curl -fsSL "$base/SHASUMS256.txt" -o "$tmp/SHASUMS256.txt"
  tarball=$(awk '$2 ~ /^node-v[0-9.]+-linux-x64\.tar\.xz$/ {print $2; exit}' "$tmp/SHASUMS256.txt")
  [ -n "$tarball" ] || die "no linux-x64 tarball listed for Node $NODE_MAJOR"
  curl -fsSL "$base/$tarball" -o "$tmp/$tarball"
  (cd "$tmp" && grep " $tarball\$" SHASUMS256.txt | sha256sum -c --status) || die "Node tarball checksum mismatch"
  rm -rf /opt/node.new && mkdir -p /opt/node.new
  tar -xJf "$tmp/$tarball" -C /opt/node.new --strip-components=1
  rm -rf /opt/node && mv /opt/node.new /opt/node
  rm -rf "$tmp"
  printf 'node %s from %s (sha256 checked)\n' "$tarball" "$base" > /opt/node/PROVENANCE
fi
for b in node npm npx; do ln -sf "/opt/node/bin/$b" "/usr/local/bin/$b"; done
ok "node $(/opt/node/bin/node --version) ($(cat /opt/node/PROVENANCE 2>/dev/null || echo preinstalled))"

# ---------------------------------------------------------------------------
step "5. Swap"
if [ "$SWAP_GIB" -gt 0 ]; then
  if ! swapon --show=NAME --noheadings | grep -qx /swapfile; then
    if [ ! -e /swapfile ]; then
      swap_tmp=$(mktemp /swapfile.XXXXXX)
      trap 'rm -f "$swap_tmp"' EXIT
      fallocate -l "${SWAP_GIB}G" "$swap_tmp"
      mkswap "$swap_tmp" >/dev/null
      mv -n "$swap_tmp" /swapfile
      [ ! -e "$swap_tmp" ] || die "another process created /swapfile"
      trap - EXIT
    fi
    swapon /swapfile
  fi
  grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
  sysctl -q vm.swappiness=10
  echo 'vm.swappiness=10' > /etc/sysctl.d/90-cre-swap.conf
fi
swap_size=$(swapon --show=SIZE --noheadings | head -1)
ok "swap: ${swap_size:-none}"

# ---------------------------------------------------------------------------
step "6. Firewall"
ss -H -lnt '( sport = :22 )' | grep -q . || die "verify SSH on port 22 before enabling ufw"
ufw default deny incoming >/dev/null
ufw default allow outgoing >/dev/null
ufw allow OpenSSH >/dev/null
ufw --force enable >/dev/null
ok "ufw active: incoming denied except SSH (the API's loopback bind is the control for 3002)"

# ---------------------------------------------------------------------------
step "7. Service user"
if ! id "$SERVICE_USER" >/dev/null 2>&1; then
  adduser --system --group --home "$SERVICE_HOME" --no-create-home --shell /bin/bash "$SERVICE_USER" >/dev/null
fi
id -nG "$SERVICE_USER" | tr ' ' '\n' | grep -qx docker && die "$SERVICE_USER must not be in the docker group"
id -nG "$SERVICE_USER" | tr ' ' '\n' | grep -qxE 'sudo|admin' && die "$SERVICE_USER must not have sudo"
install -d -m 0750 -o root -g "$SERVICE_USER" "$SERVICE_HOME"
install -d -m 0700 -o "$SERVICE_USER" -g "$SERVICE_USER" "$SERVICE_HOME/.npm"
ok "$SERVICE_USER (no sudo, not in docker), administrator-owned home $SERVICE_HOME"

# ---------------------------------------------------------------------------
step "8. Checkout at $SHA"
install -d -m 0700 "$PROVISION_DIR"
if [ -n "$BUNDLE" ]; then
  [ -r "$BUNDLE" ] || die "bundle not readable: $BUNDLE"
  install -m 0600 "$BUNDLE" "$PROVISION_DIR/source.bundle"
fi
export GIT_SSH_COMMAND="ssh -i $PROVISION_DIR/id_ed25519 -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile=$PROVISION_DIR/known_hosts"
if [ ! -d "$CHECKOUT/.git" ]; then
  if [ -n "$BUNDLE" ]; then
    git clone --no-checkout "$PROVISION_DIR/source.bundle" "$CHECKOUT"
  elif [ "$REPO_URL" = "$PUBLIC_URL" ]; then
    GIT_TERMINAL_PROMPT=0 git clone --no-checkout --depth 1 --no-single-branch "$PUBLIC_URL" "$CHECKOUT"
  else
    if [ ! -f "$PROVISION_DIR/id_ed25519" ]; then
      ssh-keygen -q -t ed25519 -N '' -C "cre-listings-host deploy key (read-only)" -f "$PROVISION_DIR/id_ed25519"
    fi
    # Pin GitHub's published ed25519 host key instead of trusting a first scan.
    # Fingerprint SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU, as listed
    # on docs.github.com ("GitHub's SSH key fingerprints").
    printf '%s\n' "$GITHUB_HOST_KEY" > "$PROVISION_DIR/known_hosts"
    if ! git clone --no-checkout "$REPO_URL" "$CHECKOUT"; then
      printf '\nAdd this PUBLIC key to the repository as a read-only deploy key\n'
      printf '(GitHub > repository Settings > Deploy keys > Add deploy key, leave write access off),\n'
      printf 'then rerun this script with the same arguments:\n\n'
      cat "$PROVISION_DIR/id_ed25519.pub"
      exit 3
    fi
  fi
fi
if ! at_origin_tip; then git -C "$CHECKOUT" fetch --quiet origin; fi
at_origin_tip || die "reviewed commit $SHA is not an origin branch tip; provide a bundle with that branch tip or an updated reviewed revision"
git -C "$CHECKOUT" -c advice.detachedHead=false checkout --quiet "$SHA"
unset GIT_SSH_COMMAND
require_admin_checkout
git config --file "$SERVICE_HOME/.gitconfig" --replace-all safe.directory "$CHECKOUT"
require_clean_checkout
ok "$CHECKOUT at $(as_user git -C "$CHECKOUT" rev-parse HEAD)"

# ---------------------------------------------------------------------------
step "9. Collector dependencies"
for name in node_modules out; do
  path="$CHECKOUT/$COLLECTOR_REL/$name"
  [ ! -L "$path" ] || die "refusing symlinked collector directory $path"
  install -d -m 0700 -o "$SERVICE_USER" -g "$SERVICE_USER" "$path"
done
setup_args=(--no-smoke)
dependency_hash=$(sha256sum "$CHECKOUT/$COLLECTOR_REL/package-lock.json" | awk '{print $1}')
if [ ! -d "$CHECKOUT/$COLLECTOR_REL/node_modules/.bin" ] ||
   [ "$(cat "$PROVISION_DIR/collector-dependencies.sha256" 2>/dev/null || true)" != "$dependency_hash" ]; then
  setup_args+=(--reinstall)
fi
as_user bash "$CHECKOUT/$COLLECTOR_REL/cre_setup.sh" "${setup_args[@]}" || die "cre_setup.sh reported a hard failure"
printf '%s\n' "$dependency_hash" > "$PROVISION_DIR/collector-dependencies.sha256"
require_clean_checkout
ok "collector dependencies installed; checkout still clean"

# ---------------------------------------------------------------------------
step "10. Firecrawl stack (loopback only)"
COMPOSE=(docker compose -f docker-compose.yaml -f docker-compose.loopback.yaml)
if [ "$SKIP_STACK" = 0 ]; then
  (cd "$CHECKOUT" && "${COMPOSE[@]}" config --quiet)
  (cd "$CHECKOUT" && "${COMPOSE[@]}" build --build-arg "GIT_SHA=$SHA" api)
  (cd "$CHECKOUT" && "${COMPOSE[@]}" build playwright-service nuq-postgres)
  require_no_series_units
  cat > "$STACK_UNIT.new" <<EOF
[Unit]
Description=Firecrawl stack for the CRE collector (API on 127.0.0.1:3002)
Requires=docker.service
After=docker.service network-online.target
Wants=network-online.target

[Service]
Type=oneshot
RemainAfterExit=yes
WorkingDirectory=$CHECKOUT
ExecStart=/usr/bin/docker compose -f docker-compose.yaml -f docker-compose.loopback.yaml up -d --no-build api
ExecStop=/usr/bin/docker compose -f docker-compose.yaml -f docker-compose.loopback.yaml stop
TimeoutStartSec=600
TimeoutStopSec=180

[Install]
WantedBy=multi-user.target
EOF
  mv "$STACK_UNIT.new" "$STACK_UNIT"
  systemctl daemon-reload
  systemctl enable cre-firecrawl-stack.service >/dev/null
  if systemctl is-active --quiet cre-firecrawl-stack.service; then
    # Starting an already active oneshot does not reconcile the rebuilt image.
    (cd "$CHECKOUT" && "${COMPOSE[@]}" up -d --no-build api)
  else
    systemctl start cre-firecrawl-stack.service
  fi
  if ! built_sha=$(cd "$CHECKOUT" && "${COMPOSE[@]}" exec -T api cat /app/BUILD_SHA) || [ "$built_sha" != "$SHA" ]; then
    die "running Firecrawl API image does not report the reviewed build SHA $SHA"
  fi
  for _ in $(seq 1 90); do
    curl --disable --noproxy '*' -fsS -o /dev/null -m 2 http://127.0.0.1:3002/ && break
    sleep 2
  done
  curl --disable --noproxy '*' -fsS -o /dev/null -m 2 http://127.0.0.1:3002/ || die "Firecrawl API did not answer on 127.0.0.1:3002"
  if ! binds=$(ss -ltnH '( sport = :3002 )' | awk '{print $4}' | sort -u) || [ "$binds" != '127.0.0.1:3002' ]; then
    die "could not confirm that port 3002 is bound to loopback only"
  fi
  ok "stack running; API at $SHA answers on 127.0.0.1:3002 only; starts at boot"
else
  ok "skipped (--skip-stack)"
fi

# ---------------------------------------------------------------------------
step "11. Credentials placeholder"
install -d -m 0750 -o root -g "$SERVICE_USER" "$SERVICE_HOME/.config"
install -d -m 0700 -o "$SERVICE_USER" -g "$SERVICE_USER" "$CRED_DIR"
if [ ! -e "$CRED_DIR/equire.env" ]; then
  install -m 0600 -o "$SERVICE_USER" -g "$SERVICE_USER" /dev/null "$CRED_DIR/equire.env"
fi
ok "$CRED_DIR/equire.env exists (0600, owner $SERVICE_USER); left as is, never printed"

# ---------------------------------------------------------------------------
step "12. Series units rendered for review"
install -d -m 0750 -o "$SERVICE_USER" -g "$SERVICE_USER" "$REVIEW_DIR"
as_user python3 "$CHECKOUT/$COLLECTOR_REL/linux/install_systemd.py" \
  --name daily --user "$SERVICE_USER" --on-calendar '*-*-* 07:30:00 UTC' \
  --path /opt/node/bin:/usr/local/bin:/usr/bin:/bin \
  --output-dir "$REVIEW_DIR/$SHA/daily" \
  -- --expected-sha "$SHA" --work-deadline-seconds 21600 --acknowledge-database-writes \
  --env-file "$CRED_DIR/equire.env" --sources "$PILOT_SOURCES" --pipeline
ok "rendered into $REVIEW_DIR/$SHA/daily; NOT installed, NOT enabled"

printf '\nProvisioning finished. Nothing is scheduled and nothing has written to the database.\n'
printf 'Next: run linux/verify_host.sh, then the approved activation steps in linux/README.md.\n'
printf 'Log: %s\n' "$LOG"
