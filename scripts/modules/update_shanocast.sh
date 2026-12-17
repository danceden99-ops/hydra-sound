#!/usr/bin/env bash
# scripts/modules/update_shanocast.sh
# Clones and builds experimental Google Cast receiver (rgerganov/shanocast -> openscreen cast_receiver).
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
  echo "[ERROR] This installation script must be run as root."
  exit 1
fi

export DEBIAN_FRONTEND=noninteractive
ASSET_URL="https://github.com/danceden99-ops/hydra-sound/releases/latest/download/shanocast-arm64.tar.gz"
SHA_URL="${ASSET_URL}.sha256"

# Fast path: use prebuilt ARM64 bundle on initial install (or unless PREFER_SOURCE=1)
if [[ "${PREFER_SOURCE:-0}" != "1" ]] && [[ "$(uname -m)" == "aarch64" ]] && ! command -v shanocast >/dev/null 2>&1; then
  echo "==> Checking for prebuilt shanocast ARM64 bundle..."
  TMP_DIR=$(mktemp -d)
  if curl -4 --connect-timeout 15 -fsSL "$ASSET_URL" -o "$TMP_DIR/shanocast-arm64.tar.gz" \
    && curl -4 --connect-timeout 15 -fsSL "$SHA_URL" -o "$TMP_DIR/shanocast-arm64.tar.gz.sha256" \
    && (cd "$TMP_DIR" && sha256sum -c shanocast-arm64.tar.gz.sha256); then
    echo "==> Installing runtime dependencies (SDL2, FFmpeg libs)..."
    apt-get update && apt-get install -y --no-install-recommends \
      libsdl2-2.0-0 libavcodec61 libavformat61 libavutil59 libswresample5 || true
    tar -xzf "$TMP_DIR/shanocast-arm64.tar.gz" -C /usr/local/bin shanocast shanocast.version
    chmod +x /usr/local/bin/shanocast
    rm -rf "$TMP_DIR"
    echo "==> Installed prebuilt shanocast: $(cat /usr/local/bin/shanocast.version 2>/dev/null || echo ok)"
    exit 0
  fi
  rm -rf "$TMP_DIR"
  echo "==> Prebuilt bundle unavailable; building from source..."
fi

SRC_DIR="/usr/local/src/shanocast-build"
rm -rf "${SRC_DIR}"
mkdir -p "${SRC_DIR}"

echo "==> Step 1: Installing openscreen/shanocast build dependencies..."
apt-get update
apt-get install -y --no-install-recommends \
  build-essential \
  generate-ninja \
  git \
  libavcodec-dev \
  libavformat-dev \
  libavutil-dev \
  libsdl2-dev \
  libswresample-dev \
  ninja-build \
  patch \
  pkg-config \
  python3

if ! command -v gn >/dev/null 2>&1; then
  echo "[ERROR] 'gn' (generate-ninja) binary not found after apt install."
  exit 1
fi

echo "==> Step 2: Cloning rgerganov/shanocast..."
cd "${SRC_DIR}"
git clone --depth 1 https://github.com/rgerganov/shanocast.git
SHANO_COMMIT="$(git -C shanocast rev-parse --short=7 HEAD)"
echo "shanocast commit: ${SHANO_COMMIT}"

echo "==> Step 3: Cloning Chromium openscreen (with submodules)..."
git clone https://chromium.googlesource.com/openscreen
cd openscreen
git checkout 934f2462ad01c407a596641dbc611df49e2017b4
git submodule update --init --recursive --depth 1

echo "==> Step 4: Applying shanocast.patch..."
patch -p1 < ../shanocast/shanocast.patch

if [[ -f build/config/sysroot.gni ]]; then
  sed -i 's/sysroot_platform = "bullseye"/sysroot_platform = ""/' build/config/sysroot.gni || true
fi
if [[ -f build/config/BUILD.gn ]]; then
  sed -i 's/--target=aarch64-linux-gnu//g' build/config/BUILD.gn || true
fi
find build -type f \( -name "*.gn" -o -name "*.gni" \) -exec sed -i 's/"-Werror"/"-Wno-error"/g' {} + || true

echo "==> Step 5: Configuring with gn and building cast_receiver with ninja..."
gn gen out/Default --args='is_clang=false cast_allow_developer_certificate=true have_ffmpeg=true have_libsdl2=true'
ninja -C out/Default cast_receiver

echo "==> Step 6: Installing /usr/local/bin/shanocast (${SHANO_COMMIT})..."
install -m 0755 out/Default/cast_receiver /usr/local/bin/shanocast
printf '%s\n' "${SHANO_COMMIT}" > /usr/local/bin/shanocast.version

echo "==> shanocast (${SHANO_COMMIT}) successfully built and installed."
