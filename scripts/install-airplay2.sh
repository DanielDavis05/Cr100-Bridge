#!/bin/bash
# Build and configure AirPlay 2 binaries (nqptp + shairport-sync --with-airplay-2),
# Avahi interface isolation, and multi-instance D-Bus policy for CR100 Bridge.
# Safe to run from install.sh or standalone on existing Pis updating via dev:
#   sudo cr100-bridge install-airplay2
#   sudo /opt/cr100-bridge/current/scripts/install-airplay2.sh [--check] [--force]
set -Eeuo pipefail

NQPTP_REPO='https://github.com/mikebrady/nqptp.git'
NQPTP_REF='1.2.9'
SHAIRPORT_REPO='https://github.com/mikebrady/shairport-sync.git'
SHAIRPORT_REF='5.6.3'
AVAHI_CONF='/etc/avahi/avahi-daemon.conf'
DBUS_POLICY='/etc/dbus-1/system.d/cr100-bridge-shairport-sync.conf'
DENIED_IFACES='sonos0,wlan0,mon0'

CHECK=0
FORCE=0
while (($#)); do
  case "$1" in
    --check) CHECK=1; shift ;;
    --force) FORCE=1; shift ;;
    --help|-h)
      cat <<'EOF'
Usage: sudo install-airplay2.sh [--check] [--force]
  --check   Read-only check of AirPlay 2 readiness; exit 0 if ready, 1 otherwise.
  --force   Rebuild nqptp and shairport-sync even if already installed.
EOF
      exit 0 ;;
    *) echo "Unknown argument: $1" >&2; exit 2 ;;
  esac
done

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
TOOLS_DIR=$(cd "$SCRIPT_DIR/../tools" && pwd)

if ((CHECK)); then
  python3 - "$TOOLS_DIR" <<'PY'
import json, sys
sys.path.insert(0, sys.argv[1])
from cast_airplay import probe_airplay2
info = probe_airplay2()
print(json.dumps(info, indent=2))
sys.exit(0 if info.get('available') else 1)
PY
  exit $?
fi

((EUID == 0)) || { echo 'Run with sudo.' >&2; exit 1; }

export DEBIAN_FRONTEND=noninteractive
apt-get update
EXTRA_PKGS=()
if apt-cache show systemd-dev >/dev/null 2>&1; then
  EXTRA_PKGS+=(systemd-dev)
fi
apt-get install -y \
  build-essential git autoconf automake libtool pkg-config \
  avahi-daemon libavahi-client-dev dbus libglib2.0-dev \
  libpopt-dev libconfig-dev libasound2-dev libssl-dev libsoxr-dev \
  libplist-dev libplist-utils libsodium-dev \
  libavutil-dev libavcodec-dev libavformat-dev libswresample-dev \
  uuid-dev libgcrypt20-dev xxd "${EXTRA_PKGS[@]}"

# Keep Avahi off the CR100 SonosNet TAP and dedicated Nexmon radio interfaces.
AVAHI_CHANGED=$(python3 - "$AVAHI_CONF" "$DENIED_IFACES" <<'PY'
from pathlib import Path
import re, sys

conf = Path(sys.argv[1])
wanted = [x.strip() for x in sys.argv[2].split(',') if x.strip()]
text = conf.read_text(encoding='utf-8') if conf.exists() else '[server]\n'
lines = text.splitlines()
out = []
in_server = False
seen_server = False
replaced = False

def merge_denied(existing):
    items = [x.strip() for x in existing.split(',') if x.strip()]
    for iface in wanted:
        if iface not in items:
            items.append(iface)
    return ','.join(items)

for line in lines:
    stripped = line.strip()
    if stripped.startswith('[') and stripped.endswith(']'):
        if in_server and not replaced:
            out.append('deny-interfaces=' + ','.join(wanted))
            replaced = True
        in_server = stripped.lower() == '[server]'
        if in_server:
            seen_server = True
        out.append(line)
        continue
    if in_server and re.match(r'^#?\s*deny-interfaces\s*=', stripped):
        if stripped.startswith('#'):
            out.append('deny-interfaces=' + ','.join(wanted))
        else:
            _, _, rhs = stripped.partition('=')
            out.append('deny-interfaces=' + merge_denied(rhs))
        replaced = True
        continue
    out.append(line)

if in_server and not replaced:
    out.append('deny-interfaces=' + ','.join(wanted))
    replaced = True
if not seen_server:
    out.extend(['', '[server]', 'deny-interfaces=' + ','.join(wanted)])

new_text = '\n'.join(out).rstrip() + '\n'
if not conf.exists() or new_text != text:
    conf.parent.mkdir(parents=True, exist_ok=True)
    conf.write_text(new_text, encoding='utf-8')
    print('1')
else:
    print('0')
PY
)
if [[ "$AVAHI_CHANGED" == "1" ]] || ! systemctl is-active --quiet avahi-daemon; then
  systemctl enable avahi-daemon
  systemctl restart avahi-daemon
fi

# Allow multiple nametagged shairport-sync instances (org.gnome.ShairportSync.cr100_s*) on D-Bus.
DBUS_WANT='<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-BUS Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <policy user="root">
    <allow own="org.gnome.ShairportSync"/>
    <allow own_prefix="org.gnome.ShairportSync"/>
    <allow send_destination="org.gnome.ShairportSync"/>
    <allow send_destination_prefix="org.gnome.ShairportSync"/>
    <allow receive_sender="org.gnome.ShairportSync"/>
  </policy>
  <policy context="default">
    <allow send_destination="org.gnome.ShairportSync"/>
    <allow send_destination_prefix="org.gnome.ShairportSync"/>
  </policy>
</busconfig>'
install -d -m 755 "$(dirname "$DBUS_POLICY")"
if [[ ! -f "$DBUS_POLICY" || "$(cat "$DBUS_POLICY")" != "$DBUS_WANT" ]]; then
  printf '%s\n' "$DBUS_WANT" > "$DBUS_POLICY"
  chmod 644 "$DBUS_POLICY"
  systemctl reload dbus 2>/dev/null || true
fi

NEED_NQPTP=$FORCE
if ((NEED_NQPTP == 0)); then
  if [[ -x /usr/local/bin/nqptp ]]; then
    NQ_VER=$(/usr/local/bin/nqptp -V 2>&1 || true)
    [[ "$NQ_VER" == *"$NQPTP_REF"* ]] || NEED_NQPTP=1
  else
    NEED_NQPTP=1
  fi
fi

NEED_SHAIRPORT=$FORCE
if ((NEED_SHAIRPORT == 0)); then
  if [[ -x /usr/local/bin/shairport-sync ]]; then
    VER=$(/usr/local/bin/shairport-sync -V 2>&1 || true)
    if [[ "$VER" != *"$SHAIRPORT_REF"* || "$VER" != *AirPlay2* || "$VER" != *stdout* || "$VER" != *metadata* || "$VER" != *dbus* ]]; then
      NEED_SHAIRPORT=1
    fi
  else
    NEED_SHAIRPORT=1
  fi
fi

BUILD_DIR=$(mktemp -d)
trap 'rm -rf "$BUILD_DIR"' EXIT
JOBS=$(nproc 2>/dev/null || echo 2)

if ((NEED_NQPTP)); then
  echo "Building nqptp ($NQPTP_REF)..."
  git clone --depth 1 --branch "$NQPTP_REF" "$NQPTP_REPO" "$BUILD_DIR/nqptp"
  (
    cd "$BUILD_DIR/nqptp"
    autoreconf -fi
    ./configure --with-systemd-startup
    make -j"$JOBS"
    make install
  )
fi

if ((NEED_SHAIRPORT)); then
  echo "Building shairport-sync ($SHAIRPORT_REF, AirPlay 2)..."
  git clone --depth 1 --branch "$SHAIRPORT_REF" "$SHAIRPORT_REPO" "$BUILD_DIR/shairport-sync"
  (
    cd "$BUILD_DIR/shairport-sync"
    autoreconf -fi
    ./configure \
      --sysconfdir=/etc \
      --with-alsa \
      --with-stdout \
      --with-pipe \
      --with-soxr \
      --with-avahi \
      --with-ssl=openssl \
      --with-metadata \
      --with-dbus-interface \
      --with-airplay-2 \
      --with-systemd
    make -j"$JOBS"
    make install
  )
fi

systemctl daemon-reload
systemctl enable --now nqptp.service
# CR100 Bridge spawns isolated per-speaker AirPlay 2 instances; keep the stock unit disabled.
systemctl disable --now shairport-sync.service 2>/dev/null || true

echo 'AirPlay 2 setup complete:'
/usr/local/bin/shairport-sync -V
