#!/usr/bin/env bash
# scripts/modules/update_shanocast.sh
# Clones and builds experimental Google Cast receiver (rgerganov/shanocast -> openscreen cast_receiver).
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
  echo "[ERROR] This installation script must be run as root."
  exit 1
fi

export DEBIAN_FRONTEND=noninteractive
SRC_DIR="/usr/local/src/shanocast-build"
rm -rf "${SRC_DIR}"
mkdir -p "${SRC_DIR}"

echo "==> Step 1: Installing openscreen/shanocast build dependencies..."
apt-get update
apt-get install -y --no-install-recommends \
  clang \
  generate-ninja \
  git \
  libavcodec-dev \
  libavformat-dev \
  libavutil-dev \
  libsdl2-dev \
  libswresample-dev \
  lld \
  ninja-build \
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
git apply ../shanocast/shanocast.patch

if [[ -f build/config/sysroot.gni ]]; then
  sed -i 's/sysroot_platform = "bullseye"/sysroot_platform = ""/' build/config/sysroot.gni || true
fi
if [[ -f build/config/BUILD.gn ]]; then
  sed -i 's/--target=aarch64-linux-gnu//g' build/config/BUILD.gn || true
fi

echo "==> Step 5: Configuring with gn and building cast_receiver with ninja..."
gn gen out/Default --args='is_clang=true cast_allow_developer_certificate=true have_ffmpeg=true have_libsdl2=true treat_warnings_as_errors=false'
ninja -C out/Default cast_receiver

echo "==> Step 6: Installing /usr/local/bin/shanocast (${SHANO_COMMIT})..."
install -m 0755 out/Default/cast_receiver /usr/local/bin/shanocast
printf '%s\n' "${SHANO_COMMIT}" > /usr/local/bin/shanocast.version

echo "==> shanocast (${SHANO_COMMIT}) successfully built and installed."
