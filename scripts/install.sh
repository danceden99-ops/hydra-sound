#!/usr/bin/env bash
set -euo pipefail

# Hydra Sound — Raspberry Pi OS Lite (64-bit) / ARM64 Installer
# Installs core dependencies, ALSA loopback, Avahi (hydrasound.local), CamillaDSP, and systemd service.
# Usage: sudo bash scripts/install.sh [--profile full|standard|lite|dba-slave|aes67-bridge]

if [[ $EUID -ne 0 ]]; then
  echo "Please run as root: sudo bash scripts/install.sh [--profile full|standard|lite|dba-slave|aes67-bridge]"
  exit 1
fi

PROFILE="${HYDRA_PROFILE:-full}"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --profile)
      PROFILE="${2:-full}"
      shift 2
      ;;
    --profile=*)
      PROFILE="${1#*=}"
      shift
      ;;
    *)
      shift
      ;;
  esac
done
if [[ "$PROFILE" == "dba-slave" ]]; then
  PROFILE="dba_slave"
elif [[ "$PROFILE" == "aes67-bridge" ]]; then
  PROFILE="aes67_bridge"
fi
case "$PROFILE" in
  full|standard|lite|dba_slave|aes67_bridge) ;;
  *)
    echo "Invalid profile '$PROFILE' (expected 'full', 'standard', 'lite', 'dba-slave', or 'aes67-bridge')."
    exit 1
    ;;
esac
# Builds with the streaming renderers
STREAMING=0
case "$PROFILE" in full|standard|lite) STREAMING=1 ;; esac
echo "Installing Hydra Sound with profile: $PROFILE"

APP_DIR="/opt/hydrasound"
mkdir -p "$APP_DIR" /etc/hydrasound

apt-get update
APT_PKGS=(
  python3 python3-venv python3-pip
  alsa-utils libasound2-dev libasound2-plugins avahi-daemon avahi-utils libnss-mdns network-manager
  linuxptp ethtool
  curl git build-essential pkg-config iw
  fonts-droid-fallback  # Chinese, Japanese and Korean titles on the HDMI status screen
)
if [[ "$STREAMING" == 1 ]]; then
  APT_PKGS+=(shairport-sync gmediarender gstreamer1.0-alsa gstreamer1.0-plugins-good gstreamer1.0-plugins-bad)
fi
case "$PROFILE" in full|standard) APT_PKGS+=(ffmpeg) ;; esac  # Calibrate -> Lip Sync (iPhone)
apt-get install -y "${APT_PKGS[@]}"

# Use high-quality ALSA rate converter when ALSA plug is engaged (e.g. Loopback)
if [[ ! -f /etc/asound.conf ]] || ! grep -q "rate_converter" /etc/asound.conf; then
  echo 'defaults.pcm.rate_converter "speexrate_best"' >> /etc/asound.conf
fi

# Let Hydra Sound orchestrator manage shairport-sync & gmediarender (streaming builds)
if [[ "$STREAMING" == 1 ]]; then
  systemctl disable --now shairport-sync gmediarender || true
fi

# Enable ALSA Loopback for Dynamic DSP Mode
if ! grep -q "^snd-aloop" /etc/modules; then
  echo "snd-aloop" >> /etc/modules
fi
modprobe snd-aloop || true

# Set mDNS hostname to hydrasound.local and restart Avahi so it broadcasts immediately
hostnamectl set-hostname hydrasound
if grep -q "^127\.0\.1\.1" /etc/hosts; then
  sed -i "s/^127\.0\.1\.1.*/127.0.1.1\thydrasound/" /etc/hosts
else
  echo -e "127.0.1.1\thydrasound" >> /etc/hosts
fi
systemctl enable avahi-daemon
systemctl restart avahi-daemon

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

# Copy application files (including docs and .git for Web GUI release updates)
if [[ "$SRC_DIR" != "$APP_DIR" ]]; then
  cp -R "$SRC_DIR/backend" "$SRC_DIR/frontend" "$SRC_DIR/scripts" "$SRC_DIR/systemd" "$APP_DIR/"
  if [[ -d "$SRC_DIR/docs" ]]; then
    cp -R "$SRC_DIR/docs" "$APP_DIR/"
  fi
  if [[ -d "$SRC_DIR/.git" ]]; then
    cp -R "$SRC_DIR/.git" "$APP_DIR/"
  fi
fi
chmod +x "$APP_DIR"/scripts/*.sh "$APP_DIR"/scripts/modules/*.sh "$APP_DIR"/scripts/hooks/*.sh

# Python virtualenv
python3 -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install --upgrade pip
"$APP_DIR/venv/bin/pip" install -r "$APP_DIR/backend/requirements.txt"

# Lite must never compile on the Pi (the module update scripts check this file)
if [[ "$PROFILE" == "lite" ]]; then
  touch /etc/hydrasound/no-compile
else
  rm -f /etc/hydrasound/no-compile
fi

if [[ "$STREAMING" == 1 ]]; then
  # Install FLIRC utility (optional USB IR)
  curl -4 --connect-timeout 15 -sSL https://apt.flirc.tv/install.sh | bash || true

  # Install Spotify Connect (librespot), Qobuz Connect (pibuz), Slimproto (squeezelite)
  bash "$APP_DIR/scripts/modules/update_librespot.sh" || true
  bash "$APP_DIR/scripts/modules/update_pibuz.sh" || true
  # Slimproto (squeezelite) for Lyrion / Music Assistant / swyh-rs; off until enabled in the GUI
  if [[ "$PROFILE" != "lite" ]]; then
    bash "$APP_DIR/scripts/modules/update_squeezelite.sh" || true
  fi
fi
if [[ ( "$PROFILE" == "standard" || "$PROFILE" == "lite" ) && ! -f /etc/hydrasound/config.json ]]; then
  cat > /etc/hydrasound/config.json <<EOF
{
  "system": {
    "install_profile": "$PROFILE"
  }
}
EOF
fi
if [[ "$PROFILE" == "dba_slave" && ! -f /etc/hydrasound/config.json ]]; then
  cat > /etc/hydrasound/config.json <<'EOF'
{
  "system": {
    "install_profile": "dba_slave",
    "node_role": "slave_dba"
  }
}
EOF
elif [[ "$PROFILE" == "aes67_bridge" && ! -f /etc/hydrasound/config.json ]]; then
  cat > /etc/hydrasound/config.json <<'EOF'
{
  "system": {
    "install_profile": "aes67_bridge",
    "node_role": "standalone"
  },
  "eq": {
    "enabled": false,
    "active_preset_id": null
  }
}
EOF
fi
if ! bash "$APP_DIR/scripts/modules/update_camilladsp.sh"; then
  echo ""
  echo "*****************************************************************"
  echo "WARNING: CamillaDSP or the alsa_cdsp plugin failed to install."
  echo "DSP features (software volume, resampling, Room EQ) will run in the"
  echo "lower-quality Loopback fallback until this is fixed. Re-run:"
  echo "  sudo bash $APP_DIR/scripts/modules/update_camilladsp.sh"
  echo "*****************************************************************"
  echo ""
fi

# Install systemd service
cp "$APP_DIR/systemd/hydrasound.service" /etc/systemd/system/hydrasound.service
systemctl daemon-reload
systemctl enable --now hydrasound.service

echo "Hydra Sound installed! Open http://hydrasound.local:8000"
