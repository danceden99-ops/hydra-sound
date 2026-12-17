#!/usr/bin/env bash
set -euo pipefail
# Modular installer/updater for Slimproto (squeezelite, with DSD-over-PCM support).
#
# - Initial install: prebuilt Hydra Sound ARM64 bundle (fast, no compiler needed).
# - Update: the bundle when it already carries the newest upstream build, otherwise
#   compile upstream master from source (like the Qobuz module does).
# - The previous binary is kept as squeezelite.prev. A new binary that does not start
#   is rolled back automatically; to roll back by hand:
#       sudo mv /usr/local/bin/squeezelite.prev /usr/local/bin/squeezelite
#
# Environment: PREFER_SOURCE=1 forces a source build; SQUEEZELITE_REF=<commit|branch>
# builds that ref instead of upstream master.

ASSET_URL="https://github.com/danceden99-ops/hydra-sound/releases/latest/download/hydra-sound-arm64-binaries.tar.gz"
SHA_URL="${ASSET_URL}.sha256"
UPSTREAM_REPO_URL="https://github.com/ralph-irving/squeezelite"
HEADER_URL="https://raw.githubusercontent.com/ralph-irving/squeezelite/master/squeezelite.h"
BIN="${SQUEEZELITE_BIN:-/usr/local/bin/squeezelite}"
BACKUP="${BIN}.prev"
BUILD_OPTS="-DDSD -DRESAMPLE -DFFMPEG -DVISEXPORT -DOPUS -DUSE_SSL"

# "Squeezelite 2.0.0-1613, Copyright ..." -> "2.0.0-1613"
binary_version() {
  "$1" -t 2>&1 | sed -n 's/^Squeezelite \([0-9][0-9.]*-[0-9][0-9]*\).*/\1/p' | head -n 1
}

# Upstream build number: "2.0.0-1613" -> 1613 (empty when unknown).
build_number() {
  local v="${1:-}"
  [[ "$v" == *-* ]] && printf '%s\n' "${v##*-}" || true
}

# Version of upstream master, read from squeezelite.h (no tags/releases exist).
upstream_version() {
  local header major minor micro
  header=$(curl -4 --connect-timeout 15 -fsSL "$HEADER_URL" 2>/dev/null) || return 0
  major=$(printf '%s\n' "$header" | sed -n 's/^#define MAJOR_VERSION "\(.*\)"/\1/p' | head -n 1)
  minor=$(printf '%s\n' "$header" | sed -n 's/^#define MINOR_VERSION "\(.*\)"/\1/p' | head -n 1)
  micro=$(printf '%s\n' "$header" | sed -n 's/^#define MICRO_VERSION "\(.*\)"/\1/p' | head -n 1)
  if [[ -n "$major" && -n "$minor" && -n "$micro" ]]; then
    printf '%s.%s-%s\n' "$major" "$minor" "$micro"
  fi
}

# squeezelite loads its codec libraries at run time; a missing one only disables that
# codec. Package names differ between Debian releases, so each is tried independently.
install_runtime_libs() {
  apt-get update >/dev/null 2>&1 || true
  local group
  for group in \
    "libasound2t64 libasound2" \
    "libflac14 libflac12" \
    "libmad0" \
    "libvorbisfile3" \
    "libmpg123-0t64 libmpg123-0" \
    "libsoxr0" \
    "libopusfile0" \
    "libfaad2" \
    "libssl3t64 libssl3" \
    "libavformat61 libavformat59" ; do
    local pkg
    for pkg in $group; do
      if apt-get install -y --no-install-recommends "$pkg" >/dev/null 2>&1; then
        break
      fi
    done
  done
}

# Install $1 (a built binary) as $BIN, keeping the previous one; roll back on failure.
install_binary() {
  local src="$1" had_old=0
  chmod +x "$src"
  if ! "$src" -t >/dev/null 2>&1; then
    echo "ERROR: the new squeezelite binary does not run; keeping the current one." >&2
    return 1
  fi
  if [[ -x "$BIN" ]]; then
    cp -p "$BIN" "$BACKUP"
    had_old=1
  fi
  install -m 755 "$src" "$BIN"
  if ! "$BIN" -t >/dev/null 2>&1; then
    echo "ERROR: squeezelite does not start after install; rolling back." >&2
    if [[ "$had_old" == "1" ]]; then
      mv -f "$BACKUP" "$BIN"
    else
      rm -f "$BIN"
    fi
    return 1
  fi
  return 0
}

report() {
  local ver opts dsd="no"
  ver=$(binary_version "$BIN" || true)
  opts=$("$BIN" -? 2>&1 | sed -n 's/^Build options: *//p' | head -n 1 || true)
  [[ " $opts " == *" DSD "* ]] && dsd="yes"
  echo "$1 squeezelite ${ver:-unknown} (DSD support: $dsd)"
}

# Allow the functions above to be sourced (tests) without running the install.
if [[ "${BASH_SOURCE[0]}" != "$0" ]]; then
  return 0
fi

CLEANUP_DIRS=()
trap 'rm -rf "${CLEANUP_DIRS[@]}"' EXIT

INSTALLED_VER=""
if [[ -x "$BIN" ]]; then
  INSTALLED_VER=$(binary_version "$BIN" || true)
fi
UPSTREAM_VER=$(upstream_version || true)
INSTALLED_NUM=$(build_number "$INSTALLED_VER")
UPSTREAM_NUM=$(build_number "$UPSTREAM_VER")

if [[ -n "$INSTALLED_NUM" && -n "$UPSTREAM_NUM" && "$INSTALLED_NUM" -ge "$UPSTREAM_NUM" \
      && "${PREFER_SOURCE:-0}" != "1" && -z "${SQUEEZELITE_REF:-}" ]]; then
  echo "squeezelite ${INSTALLED_VER} is already the newest upstream build."
  exit 0
fi

install_runtime_libs

# --- 1. Hydra Sound prebuilt bundle (aarch64) --------------------------------------
if [[ "${PREFER_SOURCE:-0}" != "1" && -z "${SQUEEZELITE_REF:-}" ]] && [[ "$(uname -m)" == "aarch64" ]]; then
  TMP_DIR=$(mktemp -d)
  CLEANUP_DIRS+=("$TMP_DIR")
  if curl -4 --connect-timeout 15 -fsSL "$ASSET_URL" -o "$TMP_DIR/bundle.tar.gz" \
    && curl -4 --connect-timeout 15 -fsSL "$SHA_URL" -o "$TMP_DIR/bundle.tar.gz.sha256" \
    && (cd "$TMP_DIR" && sed 's|hydra-sound-arm64-binaries.tar.gz|bundle.tar.gz|' bundle.tar.gz.sha256 | sha256sum -c -) >/dev/null 2>&1; then
    mkdir -p "$TMP_DIR/x"
    tar -xzf "$TMP_DIR/bundle.tar.gz" -C "$TMP_DIR/x" squeezelite 2>/dev/null || true
    if [[ -f "$TMP_DIR/x/squeezelite" ]]; then
      chmod +x "$TMP_DIR/x/squeezelite"
      BUNDLE_VER=$(binary_version "$TMP_DIR/x/squeezelite" || true)
      BUNDLE_NUM=$(build_number "$BUNDLE_VER")
      # A fresh install takes whatever the bundle has; an update only takes it when it
      # is not older than upstream (otherwise the update would not fix anything).
      if [[ -z "$INSTALLED_VER" || -z "$UPSTREAM_NUM" || ( -n "$BUNDLE_NUM" && "$BUNDLE_NUM" -ge "$UPSTREAM_NUM" ) ]]; then
        if [[ -n "$INSTALLED_NUM" && -n "$BUNDLE_NUM" && "$BUNDLE_NUM" -le "$INSTALLED_NUM" ]]; then
          echo "squeezelite ${INSTALLED_VER} is already as new as the bundle."
          exit 0
        fi
        if install_binary "$TMP_DIR/x/squeezelite"; then
          report "Installed prebuilt"
          exit 0
        fi
      else
        echo "Bundle has squeezelite ${BUNDLE_VER:-?}, older than upstream ${UPSTREAM_VER}; building from source."
      fi
    fi
  fi
fi

# --- 2. Build from source ---------------------------------------------------------
apt-get install -y --no-install-recommends build-essential git ca-certificates pkg-config \
  libasound2-dev libflac-dev libmad0-dev libvorbis-dev libmpg123-dev libssl-dev \
  libsoxr-dev libopusfile-dev libfaad-dev libavformat-dev libavcodec-dev libavutil-dev

SRC_DIR=$(mktemp -d)
CLEANUP_DIRS+=("$SRC_DIR")
if [[ -n "${SQUEEZELITE_REF:-}" ]]; then
  git clone "$UPSTREAM_REPO_URL" "$SRC_DIR/squeezelite"
  git -C "$SRC_DIR/squeezelite" checkout "$SQUEEZELITE_REF"
else
  git clone --depth 1 "$UPSTREAM_REPO_URL" "$SRC_DIR/squeezelite"
fi
(
  cd "$SRC_DIR/squeezelite"
  CFLAGS="-Wall -fPIC -O2 -I/usr/include/opus" make -j"$(nproc)" OPTS="$BUILD_OPTS"
)
install_binary "$SRC_DIR/squeezelite/squeezelite"
report "Built and installed"
