#!/usr/bin/env bash
set -euo pipefail
# Modular installer/updater for Spotify Connect (go-librespot + librespot fallback)
ASSET_URL="https://github.com/danceden99-ops/hydra-sound/releases/latest/download/hydra-sound-arm64-binaries.tar.gz"
SHA_URL="${ASSET_URL}.sha256"

if [[ "${PREFER_SOURCE:-0}" != "1" ]] && [[ "$(uname -m)" == "aarch64" ]]; then
  apt-get update && apt-get install -y libogg0 libvorbis0a libvorbisfile3 libmpg123-0 >/dev/null 2>&1 || true
  apt-get install -y libflac12 >/dev/null 2>&1 || apt-get install -y libflac14 >/dev/null 2>&1 || true

  # Prefer upstream go-librespot ARM64 release so module updates get the latest version immediately
  RELEASE_JSON=$(curl -4 --connect-timeout 15 -fsSL https://api.github.com/repos/devgianlu/go-librespot/releases/latest || true)
  GO_TAG=$(printf '%s\n' "$RELEASE_JSON" | sed -n 's/.*"tag_name": *"\([^"]*\)".*/\1/p' | head -n 1 || true)
  GO_URL=$(printf '%s\n' "$RELEASE_JSON" | grep -o 'https://[^"]*go-librespot_linux_arm64\.tar\.gz' | head -n 1 || true)

  if [[ -n "$GO_URL" ]]; then
    TMP_DIR=$(mktemp -d)
    if curl -4 --connect-timeout 15 -fsSL "$GO_URL" -o "$TMP_DIR/go-librespot.tar.gz"; then
      mkdir -p "$TMP_DIR/extract"
      tar -xzf "$TMP_DIR/go-librespot.tar.gz" -C "$TMP_DIR/extract"
      GO_BIN=$(find "$TMP_DIR/extract" -type f -name "go-librespot" | head -n 1 || true)
      if [[ -n "$GO_BIN" ]]; then
        install -m 755 "$GO_BIN" /usr/local/bin/go-librespot
        if [[ -n "$GO_TAG" ]]; then
          printf '%s\n' "$GO_TAG" > /usr/local/bin/go-librespot.version
        fi
        rm -rf "$TMP_DIR"
        echo "Updated go-librespot to ${GO_TAG:-latest}."
        exit 0
      fi
    fi
    rm -rf "$TMP_DIR"
  fi

  # Fallback to Hydra Sound prebuilt ARM64 bundle if upstream download fails
  TMP_DIR=$(mktemp -d)
  if curl -4 --connect-timeout 15 -fsSL "$ASSET_URL" -o "$TMP_DIR/hydra-sound-arm64-binaries.tar.gz" \
    && curl -4 --connect-timeout 15 -fsSL "$SHA_URL" -o "$TMP_DIR/hydra-sound-arm64-binaries.tar.gz.sha256" \
    && (cd "$TMP_DIR" && sha256sum -c hydra-sound-arm64-binaries.tar.gz.sha256); then
    tar -xzf "$TMP_DIR/hydra-sound-arm64-binaries.tar.gz" -C /usr/local/bin
    chmod +x /usr/local/bin/librespot /usr/local/bin/go-librespot 2>/dev/null || true
    if [[ ! -s /usr/local/bin/go-librespot.version ]] && [[ -n "$GO_TAG" ]]; then
      printf '%s\n' "$GO_TAG" > /usr/local/bin/go-librespot.version || true
    fi
    rm -rf "$TMP_DIR"
    echo "Installed prebuilt Spotify Connect binaries."
    exit 0
  fi
  rm -rf "$TMP_DIR"
fi

# A Lite install (1 GB board) never compiles on the Pi: that runs out of memory.
if [[ -f /etc/hydrasound/no-compile ]]; then
  echo "ERROR: the prebuilt download failed, and this box does not build from source. Try again later." >&2
  exit 1
fi

if ! command -v cargo >/dev/null 2>&1; then
  apt-get update && apt-get install -y cargo rustc libasound2-dev pkg-config
fi
CARGO_BIN_DIR="${CARGO_HOME:-$HOME/.cargo}/bin"
cargo install --git https://github.com/librespot-org/librespot --branch dev --locked --force --no-default-features --features "alsa-backend,rustls-tls-native-roots,with-libmdns"
ln -sf "$CARGO_BIN_DIR/librespot" /usr/local/bin/librespot
