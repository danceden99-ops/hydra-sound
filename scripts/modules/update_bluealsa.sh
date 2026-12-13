#!/usr/bin/env bash
# scripts/modules/update_bluealsa.sh
# Compiles and installs bluez-alsa with SBC, SBC-XQ, aptX, aptX HD, and AAC support.
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
  echo "[ERROR] This installation script must be run as root."
  exit 1
fi

export DEBIAN_FRONTEND=noninteractive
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
if ! pkg-config --exists libopenaptx; then
  PC_FILE="$(find /usr -name 'libopenaptx.pc' 2>/dev/null | head -n1 || true)"
  if [[ -n "${PC_FILE}" ]]; then
    export PKG_CONFIG_PATH="$(dirname "${PC_FILE}"):${PKG_CONFIG_PATH}"
  else
    export APTX_CFLAGS="-I/usr/include"
    export APTX_LIBS="-lopenaptx"
  fi
fi

echo "==> Step 4: Compiling bluez-alsa..."
cd "${SRC_DIR}"
git clone --depth 1 --branch v4.3.1 https://github.com/Arkq/bluez-alsa.git || \
  git clone --depth 1 https://github.com/Arkq/bluez-alsa.git
cd bluez-alsa
autoreconf -fiv
./configure \
  --prefix=/usr \
  --sysconfdir=/etc \
  --enable-aplay \
  --enable-cli \
  --enable-aac \
  --enable-aptx \
  --enable-aptx-hd \
  --with-libopenaptx
make -j"$(nproc)"
make install
ldconfig

echo "==> Step 5: Installing systemd unit & BlueZ defaults..."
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

systemctl daemon-reload
systemctl enable --now bluetooth.service
systemctl enable --now bluealsa.service

echo "==> Validating bluealsa..."
/usr/bin/bluealsa --version || true
echo "==> bluez-alsa successfully deployed."
