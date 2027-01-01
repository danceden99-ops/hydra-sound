#!/usr/bin/env bash
# Starts the backend once per install profile on a scratch config and runs smoke.mjs against it.
# Needs: python deps from backend/requirements.txt, Chrome, and `npm ci`/`npm i` in this folder.
set -euo pipefail
cd "$(dirname "$0")/../.."
PORT="${PORT:-8791}"
fail=0
for profile in full standard lite dba_slave aes67_bridge; do
  tmp="$(mktemp -d)"
  printf '{"system": {"install_profile": "%s"}}' "$profile" > "$tmp/config.json"
  (cd backend && HYDRA_CONFIG_PATH="$tmp/config.json" exec python -m uvicorn app.main:app --port "$PORT" >"$tmp/server.log" 2>&1) &
  pid=$!
  for _ in $(seq 1 60); do curl -fs "http://localhost:$PORT/api/ui/manifest" >/dev/null 2>&1 && break; sleep 1; done
  if ! node tools/ui_e2e/smoke.mjs "http://localhost:$PORT" "$profile"; then
    fail=1
    echo "--- server log ($profile) ---"; tail -30 "$tmp/server.log"
  fi
  if [ "$profile" = full ] && ! { node tools/ui_e2e/confidence.mjs "http://localhost:$PORT" && node tools/ui_e2e/setup.mjs "http://localhost:$PORT" && node tools/ui_e2e/parity.mjs "http://localhost:$PORT" && node tools/ui_e2e/multichannel.mjs "http://localhost:$PORT" && node tools/ui_e2e/crossover.mjs "http://localhost:$PORT" && node tools/ui_e2e/profiles.mjs "http://localhost:$PORT" && node tools/ui_e2e/speaker.mjs "http://localhost:$PORT" && node tools/ui_e2e/lipsync.mjs "http://localhost:$PORT"; }; then
    fail=1
    echo "--- server log (parity) ---"; tail -30 "$tmp/server.log"
  fi
  kill "$pid" 2>/dev/null || true
  wait "$pid" 2>/dev/null || true
  rm -rf "$tmp"
done
tmp="$(mktemp -d)"  # a simulated 16i16 with the planned speakers
python tools/ui_e2e/audio_path_server.py "$PORT" "$tmp" >"$tmp/server.log" 2>&1 &
pid=$!
for _ in $(seq 1 60); do curl -fs "http://localhost:$PORT/api/ui/manifest" >/dev/null 2>&1 && break; sleep 1; done
if ! node tools/ui_e2e/audio-path.mjs "http://localhost:$PORT"; then
  fail=1
  echo "--- server log (audio path) ---"; tail -30 "$tmp/server.log"
fi
kill "$pid" 2>/dev/null || true
wait "$pid" 2>/dev/null || true
rm -rf "$tmp"
tmp="$(mktemp -d)"  # a DBA Master with a stand-in for REW
python tools/ui_e2e/rew_server.py "$PORT" "$tmp" >"$tmp/server.log" 2>&1 &
pid=$!
for _ in $(seq 1 60); do curl -fs "http://localhost:$PORT/api/ui/manifest" >/dev/null 2>&1 && break; sleep 1; done
if ! node tools/ui_e2e/rew.mjs "http://localhost:$PORT"; then
  fail=1
  echo "--- server log (rew) ---"; tail -30 "$tmp/server.log"
fi
kill "$pid" 2>/dev/null || true
wait "$pid" 2>/dev/null || true
rm -rf "$tmp"
tmp="$(mktemp -d)"  # the same with separate outputs: the list of sweeps and REW's Alignment Tool
python tools/ui_e2e/rew_server.py "$PORT" "$tmp" multi >"$tmp/server.log" 2>&1 &
pid=$!
for _ in $(seq 1 60); do curl -fs "http://localhost:$PORT/api/ui/manifest" >/dev/null 2>&1 && break; sleep 1; done
if ! node tools/ui_e2e/rew-align.mjs "http://localhost:$PORT"; then
  fail=1
  echo "--- server log (rew-align) ---"; tail -30 "$tmp/server.log"
fi
kill "$pid" 2>/dev/null || true
wait "$pid" 2>/dev/null || true
rm -rf "$tmp"
if command -v camilladsp >/dev/null 2>&1; then  # plays real sweeps through a simulated room
  tmp="$(mktemp -d)"
  python tools/ui_e2e/sub_tuning_server.py "$PORT" "$tmp" >"$tmp/server.log" 2>&1 &
  pid=$!
  for _ in $(seq 1 60); do curl -fs "http://localhost:$PORT/api/ui/manifest" >/dev/null 2>&1 && break; sleep 1; done
  if ! node tools/ui_e2e/sub-tuning.mjs "http://localhost:$PORT"; then
    fail=1
    echo "--- server log (sub-tuning) ---"; tail -30 "$tmp/server.log"
  fi
  kill "$pid" 2>/dev/null || true
  wait "$pid" 2>/dev/null || true
  rm -rf "$tmp"
fi
exit "$fail"
