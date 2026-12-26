#!/bin/bash
# Raspberry Pi / Kali installer. Also works via: curl <raw-install-url> | sudo bash -s -- --repo <https-url> --ref <tag-or-sha>
set -Eeuo pipefail
umask 077

usage() {
  cat <<'EOF'
Usage: sudo ./install.sh [--source DIR] [--no-start]
       curl <raw-install-url> | sudo bash -s -- --repo <https-url> [--ref <tag-or-sha>]
       ./install.sh --check

Supports Raspberry Pi 4 Model B and 3 Model B+, 64-bit Kali, systemd, and an upstream
connection that does not use wlan0. Onboard wlan0 is reserved for the CR100.
  --check         Read-only platform/network preflight; no installation.
  --no-start      Install and enable services without starting them now.
  --skip-airplay  Skip building nqptp and shairport-sync (AirPlay 2) during install.
  --source DIR    Install a local source tree (default: directory containing this file).
--repo URL    Fetch a Git repository when using the streamed installer.
--ref REF     Branch, tag or commit to fetch (default: master).
EOF
}
die() { echo "Error: $*" >&2; exit 1; }
SOURCE='' REPO='' REF=master CHECK=0 START=1 AIRPLAY=1
while (($#)); do
  case "$1" in
    --source|--repo|--ref)
      (($# >= 2)) || die "Missing value for $1"
      case "$1" in --source) SOURCE=$2 ;; --repo) REPO=$2 ;; --ref) REF=$2 ;; esac
      shift 2 ;;
    --check) CHECK=1; shift ;;
    --no-start) START=0; shift ;;
    --skip-airplay) AIRPLAY=0; shift ;;
    --help|-h) usage; exit 0 ;;
    *) die "Unknown argument: $1" ;;
  esac
done
[[ -z "$SOURCE" || -z "$REPO" ]] || die 'Choose --source or --repo.'
[[ $(uname -s) == Linux ]] || die 'Only Kali Linux on a supported Raspberry Pi is supported.'
# shellcheck source=/dev/null
. /etc/os-release
[[ ${ID:-} == kali ]] || die 'Only Kali is supported. Raspberry Pi OS support is planned separately.'
[[ $(uname -m) == aarch64 ]] || die 'Use a 64-bit Kali image (aarch64).'
# Early gate for the streamed installer, which runs before any source exists.
# tools/radio_platform.py is the registry; test_install.py keeps this list equal to it.
SUPPORTED_BOARDS='raspberrypi,4-model-b raspberrypi,3-model-b-plus'
[[ -r /proc/device-tree/compatible ]] || die 'This machine has no device tree; a supported Raspberry Pi is required.'
MODEL=$(tr -d '\0' < /proc/device-tree/model)
BOARD=$(tr '\0' '\n' < /proc/device-tree/compatible | head -n 1)
[[ " $SUPPORTED_BOARDS " == *" $BOARD "* ]] || die "Unsupported board: $MODEL ($BOARD)"
[[ -d /run/systemd/system ]] || die 'Boot Kali with systemd before installing.'
command -v ip >/dev/null || die 'Install iproute2 before running preflight.'
python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' || die 'Python 3.11 or newer is required.'

check_uplink() {
  local route device has_uplink=0 client=${SSH_CONNECTION%% *}
  while IFS= read -r route; do
    device=$(awk '{for (i=1;i<=NF;i++) if ($i=="dev") print $(i+1)}' <<< "$route")
    [[ -z "$device" || "$device" == wlan0 ]] || has_uplink=1
  done < <(ip -4 route show default)
  ((has_uplink)) || die 'Connect Ethernet (or a second adapter) first; wlan0 is needed for the CR100.'
  if [[ -n "$client" ]]; then
    route=$(ip route get "$client")
    [[ " $route " != *' dev wlan0 '* ]] || die 'This SSH connection uses wlan0. Reconnect using the wired/second-adapter address first.'
  fi
  if ip -4 route show default | awk '{for (i=1;i<=NF;i++) if ($i=="dev" && $(i+1)=="wlan0") found=1} END {exit !found}'; then
    die 'A default route still uses wlan0. Disconnect its Wi-Fi connection before installing.'
  fi
  python3 - <<'PY'
import ipaddress, json, subprocess
network = ipaddress.ip_network('192.168.69.0/24')
for route in json.loads(subprocess.check_output(['ip', '-j', '-4', 'route', 'show', 'table', 'main'])):
    dst = route.get('dst', 'default')
    if dst != 'default' and route.get('dev') != 'sonos0' and ipaddress.ip_network(dst, strict=False).overlaps(network):
        raise SystemExit('The upstream network overlaps 192.168.69.0/24. Change the upstream subnet first.')
PY
}
SSH_CONNECTION=${SSH_CONNECTION:-}
check_uplink
echo "Platform preflight passed: $MODEL / Kali / aarch64"
((CHECK)) && exit 0
((EUID == 0)) || die 'Run with sudo: sudo ./install.sh (or pipe to sudo bash).'
exec 9>/run/cr100-bridge-install.lock
flock -n 9 || die 'Another CR100 installer is running.'
ROOT=/opt/cr100-bridge
CURRENT=$ROOT/current
[[ ! -e "$ROOT/.restart-pending.json" ]] || die 'A bridge update is awaiting restart verification or recovery.'
if [[ -z "$REPO" ]]; then
  if [[ -z "$SOURCE" ]]; then
    SCRIPT=${BASH_SOURCE[0]:-}
    [[ -n "$SCRIPT" && -f "$SCRIPT" ]] || die 'For a piped installer, supply --repo https://... and optionally --ref.'
    SOURCE=$(cd "$(dirname "$SCRIPT")" && pwd)
  fi
  SOURCE=$(cd "$SOURCE" && pwd)
  [[ -f "$SOURCE/tools/distribution.py" ]] || die 'The source is not a complete CR100 bridge checkout.'
else
  [[ "$REPO" == https://* ]] || die '--repo must use HTTPS.'
fi

TEMP=$(mktemp -d)
trap 'rm -rf "$TEMP"' EXIT
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y ca-certificates git python3 python3-venv python3-pip iproute2 iw \
  dnsmasq-base libpcap0.8t64 ethtool rfkill kmod dkms build-essential ffmpeg tzdata
if [[ -n "$REPO" ]]; then
  git init -q "$TEMP/source"
  git -C "$TEMP/source" remote add origin "$REPO"
  git -C "$TEMP/source" fetch --depth=1 origin "$REF"
  git -C "$TEMP/source" checkout -q --detach FETCH_HEAD
  SOURCE=$TEMP/source
fi
[[ -f "$SOURCE/tools/distribution.py" ]] || die 'The source is not a complete CR100 bridge checkout.'

# A piped installer has no checkout of its own. When the explicitly selected
# tag and the host both predate the shared helper, use that tag's installer.
if [[ -z ${BASH_SOURCE[0]:-} && ! -f "$SOURCE/tools/release_install.py" &&
      ! -f "$CURRENT/tools/release_install.py" && -f "$SOURCE/install.sh" ]]; then
  legacy_args=(--source "$SOURCE")
  if ((!START)); then legacy_args+=(--no-start); fi
  if ((!AIRPLAY)) && [[ -f "$SOURCE/scripts/install-airplay2.sh" ]]; then legacy_args+=(--skip-airplay); fi
  exec 9>&-  # The bundled installer acquires its own lock.
  bash "$SOURCE/install.sh" "${legacy_args[@]}"
  exit 0
fi

# The source's registry says what this board's radio needs: packages, DKMS module, firmware patch.
radio_field() { python3 "$SOURCE/tools/radio_platform.py" --board "$BOARD" --field "$1"; }
RADIO=$(radio_field radio) || die "This release does not support $MODEL ($BOARD)."
read -ra RADIO_PACKAGES <<< "$(radio_field packages)"
RADIO_DKMS=$(radio_field dkms_module)
RADIO_PATCH=$(radio_field firmware_patch)
echo "Radio: $(radio_field description) [$RADIO]"
# Do not change kernels automatically. DKMS needs headers for the kernel actually booted.
if [[ -n "$RADIO_DKMS" && ! -e /lib/modules/$(uname -r)/build/Makefile ]]; then
  apt-cache show "linux-headers-$(uname -r)" >/dev/null 2>&1 || \
    die "No headers for $(uname -r). Update Kali's kernel/headers, reboot, then rerun the installer."
  apt-get install -y "linux-headers-$(uname -r)"
fi
((${#RADIO_PACKAGES[@]} == 0)) || apt-get install -y "${RADIO_PACKAGES[@]}"
if [[ -n "$RADIO_DKMS" ]]; then
  dkms status | awk -v kernel="$(uname -r)" -v module="$RADIO_DKMS/" \
    'index($0, module) == 1 && index($0, kernel ",") && /: installed/ {found=1} END {exit !found}' || \
    die "The $RADIO_DKMS DKMS driver is not installed for the running kernel. Check dkms status."
fi
check_uplink

install -d -m 755 "$ROOT" "$ROOT/releases"
install -d -m 700 /var/lib/cr100-bridge

# Install the cleanup trap before creating the candidate. Early build errors
# have no activation to restore. Incomplete rollback keeps the recovery files.
RELEASE='' BACKUP='' ROLLBACK=0
finish_install() {
  local status=$?
  trap - EXIT
  trap '' HUP INT TERM
  set +e
  if ((ROLLBACK)) && ! restore_activation; then
    echo "Rollback incomplete. Saved activation files retained at $BACKUP" >&2
  else
    [[ -z "$BACKUP" ]] || rm -rf -- "$BACKUP"
    if ((status != 0)) && [[ -n "$RELEASE" && ! "$RELEASE" -ef "$CURRENT" ]]; then
      rm -rf -- "$RELEASE"
    fi
  fi
  rm -rf -- "$TEMP"
  exit "$status"
}
trap finish_install EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

RELEASE=$(mktemp -d "$ROOT/releases/release-XXXXXXXX")
: > "$RELEASE/.preparing"
python3 "$SOURCE/tools/distribution.py" --copy "$RELEASE"
chmod -R go-w "$RELEASE"
python3 -m venv "$RELEASE/.venv"
"$RELEASE/.venv/bin/python" -m pip install --disable-pip-version-check -r "$RELEASE/requirements.txt"
HELPER=$RELEASE/tools/release_install.py
# An explicitly selected older release may predate the shared helper.
if [[ ! -f "$HELPER" ]]; then
  # Pin the helper to the old release before switching the current symlink.
  HELPER=$(readlink -e "$CURRENT/tools/release_install.py" 2>/dev/null || true)
  if [[ ! -f "$HELPER" && -n ${BASH_SOURCE[0]:-} ]]; then
    HELPER=$(readlink -e "$(dirname "${BASH_SOURCE[0]}")/tools/release_install.py" || true)
  fi
  [[ -f "$HELPER" ]] || die "Use the installer bundled with this older release."
fi
python3 "$HELPER" check "$RELEASE"

if [[ -f "$RELEASE/scripts/install-airplay2.sh" ]]; then
  chmod 755 "$RELEASE/scripts/install-airplay2.sh"
  if ((AIRPLAY)); then "$RELEASE/scripts/install-airplay2.sh"; fi
fi
PAIR_STATE=$(systemctl show -p ActiveState --value cr100-pair.service 2>/dev/null || true)
if [[ "$PAIR_STATE" == active || "$PAIR_STATE" == activating || "$PAIR_STATE" == deactivating ]]; then
  die 'Pairing is in progress. Wait for it to finish and rerun installation.'
fi
# Patch only the exact supported package image, retaining its alternatives links
# and a private original backup. The bridge supervisor verifies running firmware.
[[ -z "$RADIO_PATCH" ]] || "$RELEASE/.venv/bin/python" "$RELEASE/$RADIO_PATCH" --apply
# Existing configuration, tokens, passwords and pairing state are never overwritten.
if [[ ! -e /var/lib/cr100-bridge/bridge-config.json ]]; then
  install -m 600 "$RELEASE/config/bridge-config.example.json" /var/lib/cr100-bridge/bridge-config.json
fi

# Snapshot the activation files, including the links created by WantedBy=multi-user.target.
# Keep the saved current link on the same filesystem so rollback is an atomic rename.
OLD_RELEASE=$(readlink -e "$CURRENT" 2>/dev/null || true)
[[ ! -e "$CURRENT" || -L "$CURRENT" ]] || die "$CURRENT is not a symlink."
BACKUP=$(mktemp -d "$ROOT/.activation-XXXXXXXX")
FILES_CHANGED=0
START_ATTEMPTED=0
NM_CHANGED=0
NM_MANAGED=''
RUNNING=()
HOST_FILES=(/usr/local/bin/cr100-bridge
            /etc/NetworkManager/conf.d/99-cr100-bridge.conf
            /etc/systemd/system/multi-user.target.wants/cr100-{bridge,webui}.service)
for unit in "$RELEASE"/systemd/*.service; do
  HOST_FILES+=("/etc/systemd/system/${unit##*/}")
done

restore_activation() {
  local failed=0 file unit check=web
  echo 'Activation failed. Restoring the previous installation.' >&2
  if ((START_ATTEMPTED)); then
    systemctl stop cr100-bridge.service cr100-webui.service || failed=1
  fi
  if ((FILES_CHANGED)); then
    if [[ -L "$BACKUP/current" ]]; then
      mv -Tf "$BACKUP/current" "$CURRENT" || failed=1
    else
      rm -f "$CURRENT" || failed=1
    fi
    for file in "${HOST_FILES[@]}"; do
      if [[ -e "$BACKUP$file" || -L "$BACKUP$file" ]]; then
        cp -aT --remove-destination "$BACKUP$file" "$file" || failed=1
      else
        rm -f "$file" || failed=1
      fi
    done
    systemctl daemon-reload || failed=1
    if systemctl is-active --quiet NetworkManager; then
      if ((NM_CHANGED)); then nmcli general reload conf || failed=1; fi
      if [[ -n "$NM_MANAGED" ]]; then nmcli device set wlan0 managed "$NM_MANAGED" || failed=1; fi
    fi
  fi
  # Start independently so a broken radio cannot prevent recovery of the Web UI.
  if ((${#RUNNING[@]})); then
    for unit in "${RUNNING[@]}"; do
      systemctl start "$unit" || failed=1
    done
    if [[ -n "$OLD_RELEASE" && "$CURRENT" -ef "$OLD_RELEASE" &&
          " ${RUNNING[*]} " == *" cr100-webui.service "* ]]; then
      if [[ " ${RUNNING[*]} " == *" cr100-bridge.service "* ]]; then check=ready; fi
      python3 "$HELPER" "$check" "$OLD_RELEASE" || failed=1
    fi
  fi
  return "$failed"
}

if [[ -L "$CURRENT" ]]; then cp -a "$CURRENT" "$BACKUP/current"; fi
for file in "${HOST_FILES[@]}"; do
  [[ ! -d "$file" ]] || die "Unexpected directory at $file"
  if [[ -e "$file" || -L "$file" ]]; then cp -a --parents "$file" "$BACKUP"; fi
done
if systemctl is-active --quiet NetworkManager; then
  NM_MANAGED=$(LC_ALL=C nmcli -g GENERAL.NM-MANAGED device show wlan0 || true)
  case "$NM_MANAGED" in yes|no) ;; *) NM_MANAGED='' ;; esac
fi
for unit in cr100-radio.service cr100-webui.service cr100-bridge.service; do
  state=$(systemctl is-active "$unit" || true)
  case "$state" in
    active|activating|reloading) RUNNING+=("$unit") ;;
    inactive|failed|unknown) ;;
    *) die "Cannot safely upgrade while $unit state is '$state'." ;;
  esac
done
ln -s "$RELEASE" "$BACKUP/new"
ROLLBACK=1
if ((${#RUNNING[@]})); then systemctl stop "${RUNNING[@]}"; fi
FILES_CHANGED=1
mv -Tf "$BACKUP/new" "$CURRENT"
install -m 755 "$RELEASE/scripts/cr100-bridge" /usr/local/bin/cr100-bridge
install -m 644 "$RELEASE"/systemd/*.service /etc/systemd/system/
# Keep NetworkManager off the radio and Sonos interfaces.
# Reload only its configuration, and only when the drop-in changes: a full `nmcli general reload`
# also rewrites /etc/resolv.conf from NetworkManager's own DNS list, which wipes a resolver it
# doesn't own (Tailscale, dhcpcd) and leaves the Pi unable to resolve names until that owner
# rewrites the file.
NM_CONF_DIR=/etc/NetworkManager/conf.d
NM_CONF="$NM_CONF_DIR/99-cr100-bridge.conf"
NM_WANT='[device-cr100-bridge]
match-device=interface-name:wlan0;interface-name:mon0;interface-name:sonos0
managed=0'
install -d -m 755 "$NM_CONF_DIR"
NM_CHANGED=0
if [[ ! -f "$NM_CONF" || "$(cat "$NM_CONF")" != "$NM_WANT" ]]; then
  NM_CHANGED=1
  rm -f "$NM_CONF"
  printf '%s\n' "$NM_WANT" > "$NM_CONF"
fi
if systemctl is-active --quiet NetworkManager; then
  if ((NM_CHANGED)); then nmcli general reload conf; fi
  nmcli device set wlan0 managed no
fi
# End NetworkManager setup.
systemctl daemon-reload
systemctl enable cr100-webui.service cr100-bridge.service
if [[ -n "$OLD_RELEASE" ]]; then
  printf 'Previous application release retained at %s\n' "$OLD_RELEASE"
fi
if ((START)); then
  START_ATTEMPTED=1
  systemctl restart cr100-webui.service
  python3 "$HELPER" web "$RELEASE"
  # The restarting supervisor prepares and verifies the radio on every attempt.
  systemctl start cr100-bridge.service
  # A first installation can require a reboot to load newly patched firmware.
  if [[ -n "$OLD_RELEASE" ]]; then python3 "$HELPER" ready "$RELEASE"; fi
fi
rm -f "$RELEASE/.preparing"
ROLLBACK=0
python3 "$HELPER" prune "$RELEASE" "$OLD_RELEASE"
ip -o -4 addr show scope global | awk '$2 != "wlan0" && $2 != "mon0" && $2 != "sonos0" {split($4,a,"/"); print "Web UI: http://" a[1] ":8080"}'
echo 'Set your web password, choose the speaker source, select speakers, then pair from Controllers.'
echo 'CLI pairing: sudo cr100-bridge pair'
