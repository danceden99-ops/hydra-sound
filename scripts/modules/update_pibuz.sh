#!/usr/bin/env bash
set -euo pipefail
# Modular installer/updater for Qobuz Connect (pibuz)
ASSET_URL="https://github.com/danceden99-ops/hydra-sound/releases/latest/download/hydra-sound-arm64-binaries.tar.gz"
SHA_URL="${ASSET_URL}.sha256"

# Prefer the Hydra Sound prebuilt ARM64 bundle (built in CI with current Rust).
# Set PREFER_SOURCE=1 to compile directly from PhilipVinc/pibuz instead.
if [[ "${PREFER_SOURCE:-0}" != "1" ]] && [[ "$(uname -m)" == "aarch64" ]]; then
  TMP_DIR=$(mktemp -d)
  if curl -4 --connect-timeout 15 -fsSL "$ASSET_URL" -o "$TMP_DIR/hydra-sound-arm64-binaries.tar.gz" \
    && curl -4 --connect-timeout 15 -fsSL "$SHA_URL" -o "$TMP_DIR/hydra-sound-arm64-binaries.tar.gz.sha256" \
    && (cd "$TMP_DIR" && sha256sum -c hydra-sound-arm64-binaries.tar.gz.sha256); then
    tar -xzf "$TMP_DIR/hydra-sound-arm64-binaries.tar.gz" -C /usr/local/bin pibuz
    chmod +x /usr/local/bin/pibuz
    rm -rf "$TMP_DIR"
    echo "Updated pibuz from prebuilt ARM64 bundle: $(/usr/local/bin/pibuz --version 2>&1 | head -n 1)"
    exit 0
  fi
  rm -rf "$TMP_DIR"
fi

# A Lite install (1 GB board) never compiles on the Pi: that runs out of memory.
if [[ -f /etc/hydrasound/no-compile ]]; then
  echo "ERROR: the prebuilt download failed, and this box does not build from source. Try again later." >&2
  exit 1
fi

export HOME="${HOME:-/root}"
apt-get update -qq
apt-get install -y --no-install-recommends libasound2-dev pkg-config curl git build-essential

# Ensure rustc >= 1.89 (Debian Trixie apt ships 1.85.1, too old for pibuz v2.10+).
NEED_RUSTUP=0
if ! command -v cargo >/dev/null 2>&1 || ! command -v rustc >/dev/null 2>&1; then
  NEED_RUSTUP=1
else
  RUST_VER=$(rustc --version | awk '{print $2}')
  RUST_MINOR=$(echo "$RUST_VER" | cut -d. -f2)
  if [[ "$RUST_MINOR" -lt 89 ]]; then
    echo "System rustc $RUST_VER is older than 1.89; installing rustup stable..."
    NEED_RUSTUP=1
  fi
fi

if [[ "$NEED_RUSTUP" == "1" ]]; then
  curl -4 --connect-timeout 15 -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal --default-toolchain stable
  export PATH="$HOME/.cargo/bin:$PATH"
fi

CARGO_BIN_DIR="${CARGO_HOME:-$HOME/.cargo}/bin"
CARGO_CMD="$(command -v cargo)"
# PhilipVinc/pibuz publishes git tags rather than GitHub Releases.
LATEST_TAG=$(curl -4 --connect-timeout 15 -fsSL "https://api.github.com/repos/PhilipVinc/pibuz/tags?per_page=1" \
  | sed -n 's/.*"name": *"\([^"]*\)".*/\1/p' | head -n 1 || true)
if [[ -n "$LATEST_TAG" ]]; then
  "$CARGO_CMD" install --git https://github.com/PhilipVinc/pibuz --tag "$LATEST_TAG" --force
else
  "$CARGO_CMD" install --git https://github.com/PhilipVinc/pibuz --force
fi
ln -sf "$CARGO_BIN_DIR/pibuz" /usr/local/bin/pibuz
echo "Updated pibuz: $(/usr/local/bin/pibuz --version 2>&1 | head -n 1)"
