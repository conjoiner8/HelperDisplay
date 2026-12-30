#!/usr/bin/env bash
# HelperDisplay Phase 5 installer for Raspberry Pi OS (run as root).
#
# Installs OS packages, creates the unprivileged service user and directories,
# creates /etc/helperdisplay/secrets.env (root:helperdisplay 0640) for the RDM key,
# deploys the app into /opt/helperdisplay with a virtual environment, installs
# the default config only if none exists, creates an empty secrets.env template
# for the Rail Data Marketplace Consumer key, installs both systemd units and
# enables/starts them. Existing config/state/secrets are preserved on re-runs.

set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd)"

INSTALL_DIR="${INSTALL_DIR:-/opt/helperdisplay}"
DATA_DIR="${DATA_DIR:-/var/lib/helperdisplay}"
ETC_DIR="${ETC_DIR:-/etc/helperdisplay}"
SYSTEMD_DIR="${SYSTEMD_DIR:-/etc/systemd/system}"
SERVICE_USER="${SERVICE_USER:-helperdisplay}"
SERVICE_GROUP="${SERVICE_GROUP:-$SERVICE_USER}"

DRY_RUN=0
START_SERVICES=1
SKIP_APT=0
SKIP_HARDWARE_CHECKS=0

usage() {
  cat <<'EOF'
Usage: sudo bash deploy/install.sh [OPTIONS]

Options:
  --dry-run               Print actions without changing the system
  --no-start              Install and enable units but do not restart/start them
  --skip-apt              Skip apt-get package installation
  --skip-hardware-checks  Skip Raspberry Pi OS / SPI device checks
  -h, --help              Show this help

Environment overrides (mainly for dry-run/testing):
  INSTALL_DIR, DATA_DIR, ETC_DIR, SYSTEMD_DIR, SERVICE_USER, SERVICE_GROUP
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY_RUN=1 ;;
    --no-start) START_SERVICES=0 ;;
    --skip-apt) SKIP_APT=1 ;;
    --skip-hardware-checks) SKIP_HARDWARE_CHECKS=1 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

log() { printf '[helperdisplay] %s\n' "$*"; }
warn() { printf '[helperdisplay] WARNING: %s\n' "$*" >&2; }
die() { printf '[helperdisplay] ERROR: %s\n' "$*" >&2; exit 1; }

run() {
  if (( DRY_RUN )); then
    printf '[helperdisplay] DRY-RUN:'
    printf ' %q' "$@"
    printf '\n'
    return 0
  fi
  "$@"
}

require_root() {
  if (( DRY_RUN )); then
    return 0
  fi
  if (( EUID != 0 )); then
    die "Run as root: sudo bash $SCRIPT_DIR/install.sh"
  fi
}

check_platform() {
  if (( SKIP_HARDWARE_CHECKS )); then
    log "Skipping platform checks (--skip-hardware-checks)"
    return 0
  fi
  [[ "$(uname -s)" == "Linux" ]] || die "This installer must run on Raspberry Pi OS (Linux)."
  if [[ -r /etc/os-release ]]; then
    # shellcheck disable=SC1091
    . /etc/os-release
    case " ${ID:-} ${ID_LIKE:-} " in
      *debian*|*raspbian*|*raspberry*) ;;
      *) die "Unsupported OS (${PRETTY_NAME:-unknown}); expected Raspberry Pi OS (Debian-based)." ;;
    esac
  else
    warn "Could not read /etc/os-release; continuing with Linux checks."
  fi
}

check_spi() {
  if (( SKIP_HARDWARE_CHECKS )); then
    return 0
  fi
  if [[ -e /dev/spidev0.0 ]]; then
    log "SPI device /dev/spidev0.0 detected."
    return 0
  fi
  local config_file=""
  for candidate in /boot/firmware/config.txt /boot/config.txt; do
    if [[ -r "$candidate" ]]; then
      config_file="$candidate"
      break
    fi
  done
  if [[ -n "$config_file" ]] && grep -Eq '^[[:space:]]*dtparam=spi=on([[:space:]]|$)' "$config_file"; then
    warn "SPI is enabled in $config_file but /dev/spidev0.0 is not present yet. Reboot after installation and verify the panel."
    return 0
  fi
  die "SPI does not appear to be enabled. Add 'dtparam=spi=on' to /boot/firmware/config.txt (or use raspi-config), reboot, then re-run this installer."
}

install_packages() {
  if (( SKIP_APT )); then
    log "Skipping apt package installation (--skip-apt)."
    return 0
  fi
  command -v apt-get >/dev/null 2>&1 || die "apt-get is required to install OS packages (or use --skip-apt)."
  log "Installing OS packages (python3 venv/pip/dev, C toolchain + swig for lgpio)."
  run env DEBIAN_FRONTEND=noninteractive apt-get update
  run env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    python3 python3-venv python3-pip python3-dev build-essential swig

  # lgpio's Python binding links against the C library (-llgpio). Install the
  # runtime/dev packages when this OS image provides them; Trixie ships only
  # the versioned runtime library on some images, handled below.
  if apt-cache show liblgpio1 >/dev/null 2>&1; then
    log "Installing liblgpio1 runtime library."
    run env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends liblgpio1
  fi
  if apt-cache show liblgpio-dev >/dev/null 2>&1; then
    log "Installing liblgpio-dev headers/linker library."
    run env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends liblgpio-dev
  fi
}

ensure_lgpio_linker_name() {
  # pip builds lgpio from source and links with -llgpio, which needs the
  # unversioned liblgpio.so linker name. Some Raspberry Pi OS images (Trixie)
  # ship only liblgpio.so.1 without the -dev symlink. Provide it when safe.
  if (( DRY_RUN )); then
    log "DRY-RUN: ensure liblgpio.so linker library is available for lgpio build"
    return 0
  fi
  if ldconfig -p 2>/dev/null | grep -Eq 'liblgpio\.so([[:space:]]|$)'; then
    return 0
  fi
  local versioned=""
  versioned="$(ldconfig -p 2>/dev/null | awk '/liblgpio\.so\.1/ {print $NF; exit}')"
  if [[ -z "$versioned" ]]; then
    local candidate
    for candidate in /usr/lib/*-linux-gnu/liblgpio.so.1 /usr/local/lib/liblgpio.so.1 /lib/*-linux-gnu/liblgpio.so.1; do
      if [[ -e "$candidate" ]]; then
        versioned="$candidate"
        break
      fi
    done
  fi
  if [[ -n "$versioned" && -e "$versioned" ]]; then
    local libdir
    libdir="$(dirname "$versioned")"
    log "Creating linker symlink $libdir/liblgpio.so -> $versioned."
    run ln -sf "$versioned" "$libdir/liblgpio.so"
    run ldconfig
    return 0
  fi
  if [[ -e /usr/local/lib/liblgpio.so ]]; then
    run ldconfig
    return 0
  fi
  die "liblgpio C library was not found. Install liblgpio-dev (or the Raspberry Pi lgpio library from its source) and re-run this installer."
}

ensure_user_and_groups() {
  local group
  for group in spi gpio; do
    if ! getent group "$group" >/dev/null 2>&1; then
      log "Creating system group $group."
      run groupadd --system "$group"
    fi
  done
  if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
    log "Creating system user $SERVICE_USER (home $DATA_DIR)."
    run useradd --system --user-group --home-dir "$DATA_DIR" --shell /usr/sbin/nologin "$SERVICE_USER"
  else
    log "Service user $SERVICE_USER already exists."
  fi
  run usermod -aG "spi,gpio" "$SERVICE_USER"
}

install_application() {
  log "Installing HelperDisplay into $INSTALL_DIR."
  run install -d -m 0755 -o root -g root "$INSTALL_DIR"
  if (( DRY_RUN )); then
    log "DRY-RUN: copy application files from $REPO_DIR to $INSTALL_DIR (excluding .git/.venv/caches)"
  else
    tar -C "$REPO_DIR" \
      --exclude=.git \
      --exclude=.venv \
      --exclude=.pytest_cache \
      --exclude='__pycache__' \
      --exclude='*.pyc' \
      -cf - . | tar -C "$INSTALL_DIR" -xf -
    # Clean up any lgpio notification pipes left in the old working directory.
    rm -f "$INSTALL_DIR"/.lgd-nfy* 2>/dev/null || true
  fi
  if [[ ! -x "$INSTALL_DIR/.venv/bin/python" ]]; then
    log "Creating Python virtual environment at $INSTALL_DIR/.venv."
    run python3 -m venv "$INSTALL_DIR/.venv"
  fi
  run "$INSTALL_DIR/.venv/bin/python" -m pip install --upgrade pip setuptools wheel
  log "Installing the package and hardware extras (spidev, gpiozero, lgpio)."
  run "$INSTALL_DIR/.venv/bin/python" -m pip install --upgrade "${INSTALL_DIR}[hardware]"
}

install_config_and_secrets() {
  log "Preparing data directory $DATA_DIR."
  run install -d -m 0750 -o "$SERVICE_USER" -g "$SERVICE_GROUP" "$DATA_DIR"
  run install -d -m 0750 -o root -g "$SERVICE_GROUP" "$ETC_DIR"

  local config_file="$DATA_DIR/config.json"
  if [[ ! -f "$config_file" ]]; then
    local default_config="$INSTALL_DIR/src/helperdisplay/defaults/config.json"
    if [[ ! -f "$default_config" && -f "$REPO_DIR/src/helperdisplay/defaults/config.json" ]]; then
      default_config="$REPO_DIR/src/helperdisplay/defaults/config.json"
    fi
    log "Installing bundled default config at $config_file."
    run install -m 0640 -o "$SERVICE_USER" -g "$SERVICE_GROUP" "$default_config" "$config_file"
  else
    log "Keeping existing config at $config_file."
    run chown "$SERVICE_USER:$SERVICE_GROUP" "$config_file"
    run chmod 0640 "$config_file"
  fi

  local secrets_file="$ETC_DIR/secrets.env"
  if [[ ! -f "$secrets_file" ]]; then
    if (( DRY_RUN )); then
      log "DRY-RUN: create empty secrets env template at $secrets_file"
    else
      (
        umask 027
        cat > "$secrets_file" <<'EOF'
# HelperDisplay secrets - loaded by helperdisplay.service via EnvironmentFile=.
# Install the Rail Data Marketplace Consumer key here, then run:
#   sudo systemctl restart helperdisplay.service
# Never commit this file or paste the key into chat or the repository.
# HELPERDISPLAY_RDM_CONSUMER_KEY=
EOF
      )
      chown root:"$SERVICE_GROUP" "$secrets_file"
      chmod 0640 "$secrets_file"
      log "Created secrets env template at $secrets_file."
    fi
  else
    log "Keeping existing secrets file at $secrets_file."
    run chown root:"$SERVICE_GROUP" "$secrets_file"
    run chmod 0640 "$secrets_file"
  fi

  if [[ -f "$secrets_file" ]] && ! grep -q '^HELPERDISPLAY_RDM_CONSUMER_KEY=' "$secrets_file"; then
    warn "HELPERDISPLAY_RDM_CONSUMER_KEY is not configured yet; trains will show as not configured until it is added to $secrets_file and helperdisplay.service is restarted."
  fi
}

install_services() {
  log "Installing systemd units into $SYSTEMD_DIR."
  local unit
  for unit in helperdisplay.service helperdisplay-shutdown.service; do
    run install -m 0644 -o root -g root "$SCRIPT_DIR/systemd/$unit" "$SYSTEMD_DIR/$unit"
  done
  if command -v systemctl >/dev/null 2>&1; then
    run systemctl daemon-reload
    run systemctl enable helperdisplay.service helperdisplay-shutdown.service
    if (( START_SERVICES )); then
      log "Starting/restarting services."
      run systemctl restart helperdisplay.service helperdisplay-shutdown.service
    else
      log "Services enabled but not started (--no-start)."
    fi
  else
    warn "systemctl is unavailable; units were copied to $SYSTEMD_DIR but not enabled."
  fi
}

print_summary() {
  cat <<EOF

HelperDisplay installation complete.

  Application:  $INSTALL_DIR
  Config/state: $DATA_DIR/config.json
                $DATA_DIR/state.json
  Secrets env:  $ETC_DIR/secrets.env
  Systemd:      helperdisplay.service, helperdisplay-shutdown.service

Next steps:
  1. Open the web UI at http://<Pi-LAN-IP>:8080 (default port from config) from a
     phone or computer on the same LAN, or edit $DATA_DIR/config.json.
  2. Install the Rail Data Marketplace Consumer key in $ETC_DIR/secrets.env:
       HELPERDISPLAY_RDM_CONSUMER_KEY=your-key-here
     then run: sudo systemctl restart helperdisplay.service
     (Trains show "not configured" until the key is installed.)
  3. Verify services: sudo systemctl status helperdisplay.service \\
       helperdisplay-shutdown.service
  4. On-panel bring-up smoke test: sudo -u $SERVICE_USER \\
       $INSTALL_DIR/.venv/bin/python -m helperdisplay --hardware --panel-smoke
  5. A clean shutdown requires holding the GPIO 5 button for 3 seconds; wait for
     the "shutting down / safe to unplug" screen, then remove USB power.
EOF
}

require_root
check_platform
check_spi
install_packages
ensure_lgpio_linker_name
ensure_user_and_groups
install_application
install_config_and_secrets
install_services
print_summary
