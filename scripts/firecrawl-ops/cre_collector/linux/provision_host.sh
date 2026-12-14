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
#   --repo-url URL       SSH clone URL (default git@github.com:Agentic-Assets/firecrawl.git)
#   --swap-gib N         swap file size, 0 to skip (default 4)
#   --skip-stack         do not build or start the Firecrawl stack
#   --plan               print the steps and exit without changing anything
#
# GitHub path: on first run the script creates a read-only deploy key for the
# service user, prints the PUBLIC key and exits 3 if the clone is refused.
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
PILOT_SOURCES="cushman-wakefield,lee-associates,marcus-millichap,svn"
STACK_UNIT="/etc/systemd/system/cre-firecrawl-stack.service"
LOG_DIR="/var/log/cre-provision"
REPO_URL="git@github.com:Agentic-Assets/firecrawl.git"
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
[[ "$REPO_URL" =~ ^git@github\.com:[A-Za-z0-9._-]+/[A-Za-z0-9._-]+\.git$ ]] \
  || die "--repo-url must be a github.com SSH URL" 2

if [ "$PLAN" = 1 ]; then
  cat <<EOF
Plan (nothing changed):
 1. Check Ubuntu 24.04, root, memory, disk
 2. apt: base packages, unattended security upgrades
 3. Docker Engine + compose plugin from Docker's signed apt repo (key $DOCKER_KEY_FPR)
 4. Node $NODE_MAJOR from nodejs.org, SHA-256 checked, in /opt/node
 5. Swap file ${SWAP_GIB} GiB (0 skips)
 6. Firewall: deny incoming except SSH
 7. Service user '$SERVICE_USER' (no sudo, not in the docker group), home $SERVICE_HOME
 8. Checkout $CHECKOUT at $SHA (${BUNDLE:-$REPO_URL})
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

# ---------------------------------------------------------------------------
step "1. Host checks"
. /etc/os-release
[ "${ID:-}" = ubuntu ] && [ "${VERSION_ID:-}" = "24.04" ] || die "needs Ubuntu 24.04 (found ${PRETTY_NAME:-unknown})"
[ "$(uname -m)" = x86_64 ] || die "needs x86_64 (Node tarball and images assume amd64)"
mem_kib=$(awk '/^MemTotal:/ {print $2}' /proc/meminfo)
[ "$mem_kib" -ge $((7 * 1024 * 1024)) ] || die "needs at least 8 GB memory (found $((mem_kib / 1024)) MiB); the launcher's start floor is 4 GiB free"
disk_kib=$(df -Pk / | awk 'NR==2 {print $4}')
[ "$disk_kib" -ge $((40 * 1024 * 1024)) ] || die "needs at least 40 GB free on / for images and run artifacts"
ok "Ubuntu 24.04, $((mem_kib / 1024 / 1024)) GiB memory, $((disk_kib / 1024 / 1024)) GiB free"

# ---------------------------------------------------------------------------
step "2. Base packages"
apt-get update -q
apt-get install -y -q ca-certificates curl git gnupg iproute2 python3 postgresql-client ufw \
  unattended-upgrades xz-utils util-linux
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
if [ "$SWAP_GIB" -gt 0 ] && ! swapon --show=NAME --noheadings | grep -qx /swapfile; then
  [ -f /swapfile ] || { fallocate -l "${SWAP_GIB}G" /swapfile; chmod 600 /swapfile; mkswap /swapfile >/dev/null; }
  swapon /swapfile
  grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
  sysctl -q vm.swappiness=10
  echo 'vm.swappiness=10' > /etc/sysctl.d/90-cre-swap.conf
fi
swap_size=$(swapon --show=SIZE --noheadings | head -1)
ok "swap: ${swap_size:-none}"

# ---------------------------------------------------------------------------
step "6. Firewall"
ufw default deny incoming >/dev/null
ufw default allow outgoing >/dev/null
ufw allow OpenSSH >/dev/null
ufw --force enable >/dev/null
ok "ufw active: incoming denied except SSH (the API's loopback bind is the control for 3002)"

# ---------------------------------------------------------------------------
step "7. Service user"
if ! id "$SERVICE_USER" >/dev/null 2>&1; then
  adduser --system --group --home "$SERVICE_HOME" --shell /bin/bash "$SERVICE_USER" >/dev/null
fi
id -nG "$SERVICE_USER" | tr ' ' '\n' | grep -qx docker && die "$SERVICE_USER must not be in the docker group"
id -nG "$SERVICE_USER" | tr ' ' '\n' | grep -qxE 'sudo|admin' && die "$SERVICE_USER must not have sudo"
chown "$SERVICE_USER:$SERVICE_USER" "$SERVICE_HOME"; chmod 0750 "$SERVICE_HOME"
ok "$SERVICE_USER (no sudo, not in docker), home $SERVICE_HOME"

# ---------------------------------------------------------------------------
step "8. Checkout at $SHA"
if [ ! -d "$CHECKOUT/.git" ]; then
  if [ -n "$BUNDLE" ]; then
    [ -r "$BUNDLE" ] || die "bundle not readable: $BUNDLE"
    install -m 0644 "$BUNDLE" "$SERVICE_HOME/source.bundle"
    as_user git clone --no-checkout "$SERVICE_HOME/source.bundle" "$CHECKOUT"
  else
    install -d -m 0700 -o "$SERVICE_USER" -g "$SERVICE_USER" "$SERVICE_HOME/.ssh"
    if [ ! -f "$SERVICE_HOME/.ssh/id_ed25519" ]; then
      as_user ssh-keygen -q -t ed25519 -N '' -C "cre-listings-host deploy key (read-only)" -f "$SERVICE_HOME/.ssh/id_ed25519"
    fi
    # Pin GitHub's published ed25519 host key instead of trusting a first scan.
    # Fingerprint SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU, as listed
    # on docs.github.com ("GitHub's SSH key fingerprints").
    as_user sh -c "printf '%s\n' '$GITHUB_HOST_KEY' > '$SERVICE_HOME/.ssh/known_hosts'"
    if ! as_user env GIT_SSH_COMMAND="ssh -o BatchMode=yes -o StrictHostKeyChecking=yes" \
         git clone --no-checkout "$REPO_URL" "$CHECKOUT"; then
      rm -rf "$CHECKOUT"
      printf '\nAdd this PUBLIC key to the repository as a read-only deploy key\n'
      printf '(GitHub > repository Settings > Deploy keys > Add deploy key, leave write access off),\n'
      printf 'then rerun this script with the same arguments:\n\n'
      cat "$SERVICE_HOME/.ssh/id_ed25519.pub"
      exit 3
    fi
  fi
fi
as_user git -C "$CHECKOUT" cat-file -e "$SHA^{commit}" 2>/dev/null \
  || as_user env GIT_SSH_COMMAND="ssh -o BatchMode=yes" git -C "$CHECKOUT" fetch --quiet origin \
  || true
as_user git -C "$CHECKOUT" cat-file -e "$SHA^{commit}" || die "commit $SHA is not in the source"
as_user git -C "$CHECKOUT" -c advice.detachedHead=false checkout --quiet "$SHA"
[ -z "$(as_user git -C "$CHECKOUT" status --porcelain)" ] || die "checkout is dirty; the runner refuses a dirty tree"
ok "$CHECKOUT at $(as_user git -C "$CHECKOUT" rev-parse HEAD)"

# ---------------------------------------------------------------------------
step "9. Collector dependencies"
as_user bash "$CHECKOUT/$COLLECTOR_REL/cre_setup.sh" --no-smoke || die "cre_setup.sh reported a hard failure"
[ -z "$(as_user git -C "$CHECKOUT" status --porcelain)" ] || die "collector setup dirtied the checkout"
ok "collector dependencies installed; checkout still clean"

# ---------------------------------------------------------------------------
step "10. Firecrawl stack (loopback only)"
COMPOSE=(docker compose -f docker-compose.yaml -f docker-compose.loopback.yaml)
if [ "$SKIP_STACK" = 0 ]; then
  (cd "$CHECKOUT" && "${COMPOSE[@]}" config --quiet)
  (cd "$CHECKOUT" && "${COMPOSE[@]}" build)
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
  systemctl enable --now cre-firecrawl-stack.service >/dev/null
  for _ in $(seq 1 90); do
    curl -fsS -o /dev/null -m 2 http://127.0.0.1:3002/ && break
    sleep 2
  done
  curl -fsS -o /dev/null -m 2 http://127.0.0.1:3002/ || die "Firecrawl API did not answer on 127.0.0.1:3002"
  if ss -ltnH '( sport = :3002 )' | awk '{print $4}' | grep -vqE '^127\.0\.0\.1:3002$'; then
    die "port 3002 is published beyond loopback"
  fi
  ok "stack running; API answers on 127.0.0.1:3002 only; starts at boot"
else
  ok "skipped (--skip-stack)"
fi

# ---------------------------------------------------------------------------
step "11. Credentials placeholder"
install -d -m 0700 -o "$SERVICE_USER" -g "$SERVICE_USER" "$SERVICE_HOME/.config" "$CRED_DIR"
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
  --output-dir "$REVIEW_DIR/daily" \
  -- --expected-sha "$SHA" --work-deadline-seconds 21600 --acknowledge-database-writes \
  --env-file "$CRED_DIR/equire.env" --sources "$PILOT_SOURCES" --pipeline
ok "rendered into $REVIEW_DIR/daily; NOT installed, NOT enabled"

printf '\nProvisioning finished. Nothing is scheduled and nothing has written to the database.\n'
printf 'Next: run linux/verify_host.sh, then the approved activation steps in linux/README.md.\n'
printf 'Log: %s\n' "$LOG"
