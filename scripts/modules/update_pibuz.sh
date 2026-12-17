#!/usr/bin/env bash
set -euo pipefail
# Modular installer/updater for Qobuz Connect (pibuz)
ASSET_URL="https://github.com/danceden99-ops/hydra-sound/releases/latest/download/hydra-sound-arm64-binaries.tar.gz"
SHA_URL="${ASSET_URL}.sha256"

# Only use the Hydra Sound prebuilt bundle for initial installation (when pibuz is absent);
# PhilipVinc/pibuz does not publish prebuilt ARM64 assets, so updates must compile from source.
if [[ "${PREFER_SOURCE:-0}" != "1" ]] && [[ "$(uname -m)" == "aarch64" ]] && ! command -v pibuz >/dev/null 2>&1; then
  TMP_DIR=$(mktemp -d)
  if curl -4 --connect-timeout 15 -fsSL "$ASSET_URL" -o "$TMP_DIR/hydra-sound-arm64-binaries.tar.gz" \
    && curl -4 --connect-timeout 15 -fsSL "$SHA_URL" -o "$TMP_DIR/hydra-sound-arm64-binaries.tar.gz.sha256" \
    && (cd "$TMP_DIR" && sha256sum -c hydra-sound-arm64-binaries.tar.gz.sha256); then
    tar -xzf "$TMP_DIR/hydra-sound-arm64-binaries.tar.gz" -C /usr/local/bin pibuz
    chmod +x /usr/local/bin/pibuz
    rm -rf "$TMP_DIR"
    echo "Installed prebuilt pibuz binary."
    exit 0
  fi
  rm -rf "$TMP_DIR"
fi

export HOME="${HOME:-/root}"
if ! command -v cargo >/dev/null 2>&1; then
  apt-get update && apt-get install -y cargo rustc libasound2-dev pkg-config
fi
CARGO_BIN_DIR="${CARGO_HOME:-$HOME/.cargo}/bin"
LATEST_TAG=$(curl -4 --connect-timeout 15 -fsSL https://api.github.com/repos/PhilipVinc/pibuz/releases/latest \
  | sed -n 's/.*"tag_name": *"\([^"]*\)".*/\1/p' | head -n 1 || true)
if [[ -n "$LATEST_TAG" ]]; then
  cargo install --git https://github.com/PhilipVinc/pibuz --tag "$LATEST_TAG" --force
else
  cargo install --git https://github.com/PhilipVinc/pibuz --force
fi
ln -sf "$CARGO_BIN_DIR/pibuz" /usr/local/bin/pibuz
echo "Updated pibuz: $(/usr/local/bin/pibuz --version 2>&1 | head -n 1)"
