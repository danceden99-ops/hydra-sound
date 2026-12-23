#!/usr/bin/env bash
set -euo pipefail

# Hydra Sound — Install/Update optional geoffreybennett/fcp-support
# Required for mixer/routing control on large 4th Gen Focusrite Scarlett models (16i16, 18i16, 18i20).

REPO="geoffreybennett/fcp-support"
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

echo "Checking latest release for $REPO..."
LATEST_TAG=$(curl -4 -sSL "https://api.github.com/repos/$REPO/releases/latest" | sed -n 's/.*"tag_name": *"\([^"]*\)".*/\1/p' | head -n 1 || true)
LATEST_TAG="${LATEST_TAG:-main}"
echo "Installing fcp-support ($LATEST_TAG)..."

apt-get update -qq
apt-get install -y --no-install-recommends build-essential pkg-config git libasound2-dev libjson-c-dev

git clone --depth 1 --branch "$LATEST_TAG" "https://github.com/$REPO.git" "$TMP/fcp-support" 2>/dev/null \
  || git clone --depth 1 "https://github.com/$REPO.git" "$TMP/fcp-support"

cd "$TMP/fcp-support"
if [[ -f Makefile ]]; then
  make -j"$(nproc)"
  make install
  if command -v systemctl >/dev/null 2>&1; then
    systemctl daemon-reload || true
  fi
  if command -v udevadm >/dev/null 2>&1; then
    udevadm control --reload-rules || true
    udevadm trigger --subsystem-match=sound || true
  fi
fi
printf "%s\n" "$LATEST_TAG" > /usr/local/bin/fcp-server.version
chmod 0644 /usr/local/bin/fcp-server.version
echo "Installed fcp-support ($LATEST_TAG)."
