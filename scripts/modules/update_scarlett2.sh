#!/usr/bin/env bash
set -euo pipefail

# Hydra Sound — Install/Update optional geoffreybennett/scarlett2 CLI utility
# Used for Focusrite Scarlett MSD ("Easy Start") exit and firmware updates on Linux.

REPO="geoffreybennett/scarlett2"
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

echo "Checking latest release for $REPO..."
LATEST_TAG=$(curl -4 -sSL "https://api.github.com/repos/$REPO/releases/latest" | sed -n 's/.*"tag_name": *"\([^"]*\)".*/\1/p' | head -n 1 || true)
LATEST_TAG="${LATEST_TAG:-master}"
echo "Installing scarlett2 ($LATEST_TAG)..."

apt-get update -qq
apt-get install -y --no-install-recommends build-essential pkg-config git libasound2-dev libusb-1.0-0-dev libssl-dev

git clone --depth 1 --branch "$LATEST_TAG" "https://github.com/$REPO.git" "$TMP/scarlett2" 2>/dev/null \
  || git clone --depth 1 "https://github.com/$REPO.git" "$TMP/scarlett2"

cd "$TMP/scarlett2"
make -j"$(nproc)"
install -m 0755 scarlett2 /usr/local/bin/scarlett2
printf "%s\n" "$LATEST_TAG" > /usr/local/bin/scarlett2.version
chmod 0644 /usr/local/bin/scarlett2.version
echo "Installed scarlett2 $LATEST_TAG to /usr/local/bin/scarlett2"
