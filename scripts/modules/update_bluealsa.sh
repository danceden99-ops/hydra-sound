#!/usr/bin/env bash
# scripts/modules/update_bluealsa.sh
# Compiles and installs bluez-alsa with SBC, SBC-XQ, aptX, aptX HD, and AAC support.
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
  echo "[ERROR] This installation script must be run as root."
  exit 1
fi

export DEBIAN_FRONTEND=noninteractive
ASSET_URL="https://github.com/danceden99-ops/hydra-sound/releases/latest/download/bluealsa-arm64.tar.gz"
SHA_URL="${ASSET_URL}.sha256"

install_systemd_and_bluez() {
  cat << 'EOF' > /etc/systemd/system/bluealsa.service
[Unit]
Description=Bluez-ALSA A2DP Audio Sink Engine
Documentation=https://github.com/Arkq/bluez-alsa
After=bluetooth.service sound.target
Requires=bluetooth.service
Wants=sound.target

[Service]
Type=dbus
BusName=org.bluealsa
ExecStart=/usr/bin/bluealsa -p a2dp-sink --sbc-quality=xq --syslog
Restart=on-failure
RestartSec=3s
ProtectSystem=full
ProtectHome=true
CapabilityBoundingSet=CAP_NET_ADMIN CAP_SYS_NICE

[Install]
WantedBy=multi-user.target
EOF

  if [[ -f /etc/bluetooth/main.conf ]]; then
    if ! grep -q "^Class = 0x200414" /etc/bluetooth/main.conf; then
      sed -i 's/^#\?Class =.*/Class = 0x200414/' /etc/bluetooth/main.conf || true
    fi
  fi

  if [[ ! -f /etc/dbus-1/system.d/bluealsa.conf ]]; then
    mkdir -p /etc/dbus-1/system.d
    cat << 'EOF' > /etc/dbus-1/system.d/bluealsa.conf
<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-BUS Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <policy user="root">
    <allow own_prefix="org.bluealsa"/>
    <allow send_destination="org.bluealsa"/>
  </policy>
  <policy group="audio">
    <allow send_destination="org.bluealsa"/>
  </policy>
  <policy context="default">
    <allow send_destination="org.bluealsa"/>
  </policy>
</busconfig>
EOF
  fi

  mkdir -p /var/lib/bluealsa /usr/var/lib/bluealsa
  systemctl daemon-reload
  systemctl reload dbus || true
  systemctl enable --now bluetooth.service
  systemctl restart bluealsa.service || systemctl enable --now bluealsa.service
}

# Fast path: use prebuilt ARM64 bundle on initial install (or unless PREFER_SOURCE=1)
if [[ "${PREFER_SOURCE:-0}" != "1" ]] && [[ "$(uname -m)" == "aarch64" ]] && { ! command -v bluealsa >/dev/null 2>&1 || [[ -f /etc/hydrasound/no-compile ]]; }; then
  echo "==> Checking for prebuilt bluez-alsa ARM64 bundle..."
  TMP_DIR=$(mktemp -d)
  if curl -4 --connect-timeout 15 -fsSL "$ASSET_URL" -o "$TMP_DIR/bluealsa-arm64.tar.gz" \
    && curl -4 --connect-timeout 15 -fsSL "$SHA_URL" -o "$TMP_DIR/bluealsa-arm64.tar.gz.sha256" \
    && (cd "$TMP_DIR" && sha256sum -c bluealsa-arm64.tar.gz.sha256); then
    echo "==> Installing runtime dependencies (bluez, libsbc1)..."
    apt-get update && apt-get install -y --no-install-recommends bluez libsbc1
    mkdir -p "$TMP_DIR/extract" /etc/dbus-1/system.d
    tar -xzf "$TMP_DIR/bluealsa-arm64.tar.gz" -C "$TMP_DIR/extract"
    # temp name + rename: overwriting a running binary fails with "Text file busy"
    for f in "$TMP_DIR/extract"/bluealsa*; do
      n=$(basename "$f")
      cp -a "$f" "/usr/bin/.$n.new" && mv -f "/usr/bin/.$n.new" "/usr/bin/$n"
    done
    rm -f /usr/bin/bluealsa.conf /usr/bin/bluealsa.version
    chmod +x /usr/bin/bluealsa /usr/bin/bluealsa-aplay /usr/bin/bluealsa-cli 2>/dev/null || true
    for f in "$TMP_DIR/extract"/lib*.so*; do
      n=$(basename "$f")
      cp -a "$f" "/usr/lib/.$n.new" && mv -f "/usr/lib/.$n.new" "/usr/lib/$n"
    done
    if [[ -f "$TMP_DIR/extract/bluealsa.conf" ]]; then
      cp -a "$TMP_DIR/extract/bluealsa.conf" /etc/dbus-1/system.d/bluealsa.conf
    fi
    ldconfig
    rm -rf "$TMP_DIR"
    install_systemd_and_bluez
    echo "==> Installed prebuilt bluez-alsa: $(/usr/bin/bluealsa --version 2>&1 | head -n 1)"
    exit 0
  fi
  rm -rf "$TMP_DIR"
  echo "==> Prebuilt bundle unavailable; building from source..."
fi

# A Lite install (1 GB board) never compiles on the Pi: that runs out of memory.
if [[ -f /etc/hydrasound/no-compile ]]; then
  echo "ERROR: the prebuilt download failed, and this box does not build from source. Try again later." >&2
  exit 1
fi

SRC_DIR="/usr/local/src/bluealsa-build"
rm -rf "${SRC_DIR}"
mkdir -p "${SRC_DIR}"

echo "==> Step 1: Installing system build dependencies..."
apt-get update
apt-get install -y --no-install-recommends \
  autoconf \
  automake \
  bluez \
  build-essential \
  cmake \
  git \
  libasound2-dev \
  libbluetooth-dev \
  libdbus-1-dev \
  libglib2.0-dev \
  libsbc-dev \
  libsndfile1-dev \
  libtool \
  pkg-config

echo "==> Step 2: Compiling libfdk-aac (AAC codec)..."
cd "${SRC_DIR}"
git clone --depth 1 https://github.com/mstorsjo/fdk-aac.git
cd fdk-aac
autoreconf -fiv
./configure --prefix=/usr --disable-static
make -j"$(nproc)"
make install
ldconfig

echo "==> Step 3: Compiling libopenaptx (aptX & aptX HD codecs)..."
cd "${SRC_DIR}"
git clone --depth 1 https://github.com/Arkq/openaptx.git
cd openaptx
mkdir -p build && cd build
cmake -DCMAKE_INSTALL_PREFIX=/usr -DCMAKE_INSTALL_LIBDIR=lib -DENABLE_SHARED=ON -DENABLE_STATIC=OFF ..
make -j"$(nproc)"
make install
ldconfig

export PKG_CONFIG_PATH="/usr/lib/pkgconfig:/usr/lib/aarch64-linux-gnu/pkgconfig:/usr/local/lib/pkgconfig:${PKG_CONFIG_PATH:-}"
if ! pkg-config --exists openaptx; then
  PC_FILE="$(find /usr -name 'openaptx.pc' 2>/dev/null | head -n1 || true)"
  if [[ -n "${PC_FILE}" ]]; then
    PC_DIR="$(dirname "${PC_FILE}")"
    export PKG_CONFIG_PATH="${PC_DIR}:${PKG_CONFIG_PATH}"
  fi
fi

echo "==> Step 4: Compiling bluez-alsa (4.x branch)..."
cd "${SRC_DIR}"
BLUEALSA_TAG=$(git ls-remote --tags --refs https://github.com/Arkq/bluez-alsa.git 'v4.*' '4.*' \
  | sed -E 's|.*refs/tags/||' \
  | grep -E '^v?4\.[0-9]+(\.[0-9]+)*$' \
  | sort -V | tail -n 1 || true)
BLUEALSA_TAG="${BLUEALSA_TAG:-v4.3.1}"
echo "==> Selected bluez-alsa tag: ${BLUEALSA_TAG}"
git clone --depth 1 --branch "${BLUEALSA_TAG}" https://github.com/Arkq/bluez-alsa.git || \
  git clone --depth 1 --branch v4.3.1 https://github.com/Arkq/bluez-alsa.git
cd bluez-alsa
autoreconf -fiv
./configure \
  --prefix=/usr \
  --sysconfdir=/etc \
  --enable-aplay \
  --enable-cli \
  --enable-aac \
  --enable-aptx \
  --enable-aptx-hd
make -j"$(nproc)"
make install
ldconfig

echo "==> Step 5: Installing systemd unit & BlueZ defaults..."
install_systemd_and_bluez

echo "==> Validating bluealsa..."
/usr/bin/bluealsa --version || true
echo "==> bluez-alsa successfully deployed."
