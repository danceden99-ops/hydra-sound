#!/usr/bin/env bash
set -euo pipefail

# Hydra Sound — Install/Update ffmpeg (Debian package).
# Needed only for Calibrate -> Lip Sync (iPhone): it makes the test clips and reads the phone's recordings.

apt-get update -qq
apt-get install -y --no-install-recommends ffmpeg
ffmpeg -version | head -n 1
