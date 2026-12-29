#!/usr/bin/env bash
set -euo pipefail
# Called by alsa_cdsp with: <format> <rate> <channels>
RAW_FMT="${1:-S32LE}"
RATE="${2:-44100}"
CHANNELS="${3:-2}"

case "$RAW_FMT" in
  S16LE|S16_LE) FMT="S16_LE" ;;
  S24LE|S24_LE) FMT="S24_4_RJ_LE" ;;
  S24_3LE|S24LE3|S24_3_LE) FMT="S24_3_LE" ;;
  S32LE|S32_LE) FMT="S32_LE" ;;
  FLOATLE|FLOAT32LE|F32_LE) FMT="F32_LE" ;;
  FLOAT64LE|F64_LE) FMT="F64_LE" ;;
  *) FMT="$RAW_FMT" ;;
esac

CFG_DIR="/etc/hydrasound"
if [[ -n "${HYDRA_CONFIG_PATH:-}" ]]; then
  CFG_DIR="$(dirname "$HYDRA_CONFIG_PATH")"
fi

TMPL="${CFG_DIR}/camilladsp_in.yml"
OUT="${CFG_DIR}/camilladsp.yml"

CHUNKSIZE=2048
if [[ "$RATE" -le 48000 ]]; then
  CHUNKSIZE=1024
elif [[ "$RATE" -gt 96000 ]]; then
  CHUNKSIZE=4096
fi
# DSP profile latency mode: Hydra writes "# hydra-chunk-divisor: N" into the template (2 = low, 4 = lowest).
DIV="$(sed -n 's/^# hydra-chunk-divisor: \([0-9][0-9]*\)$/\1/p' "$TMPL" | head -n 1)"
if [[ -n "$DIV" && "$DIV" -gt 1 ]]; then
  CHUNKSIZE=$(( CHUNKSIZE / DIV ))
  if [[ "$CHUNKSIZE" -lt 64 ]]; then CHUNKSIZE=64; fi
fi

sed \
  -e "s/\\\$format\\\$/${FMT}/g" \
  -e "s/\\\$samplerate\\\$/${RATE}/g" \
  -e "s/\\\$channels\\\$/${CHANNELS}/g" \
  -e "s/\\\$chunksize\\\$/${CHUNKSIZE}/g" \
  "$TMPL" > "$OUT"

# CamillaDSP starts at the volume in its state file (0 dB without one), and the limit in the config
# only takes hold after the volume ramp, about 0.1 s. So never let it start above the limit: with a missing,
# damaged or too loud volume it starts muted.
# The volume comes from Hydra's own file, fresh for each start. CamillaDSP's state file is no source for it:
# CamillaDSP rewrites that by itself and can leave it empty or with an old mute when it is closed.
STATE="${CFG_DIR}/camilladsp_state.yml"
WANTED="${CFG_DIR}/hydra_volume.yml"
LIMIT="$(sed -n 's/^ *limit: \(-\{0,1\}[0-9.]*\)$/\1/p' "$TMPL" | head -n 1)"
if [[ -n "$LIMIT" ]]; then
  START="$(awk '/^volume:/ {f = 1; next} /^[a-z]/ {f = 0} f && /^ *- / {if (++n == 2) {print $2; exit}}' "$WANTED" 2>/dev/null || true)"
  if ! awk -v v="$START" -v l="$LIMIT" 'BEGIN {exit !(v ~ /^-?[0-9]+(\.[0-9]+)?$/ && v + 0 <= l + 0.01)}'; then
    echo "Hydra Sound: no usable volume in ${WANTED} (found '${START}', limit ${LIMIT} dB): this stream starts muted" >&2
    printf 'config_path: %s\nmute:\n- false\n- true\n- false\n- false\n- false\nvolume:\n- 0.0\n- -80.0\n- 0.0\n- 0.0\n- 0.0\n' "$OUT" > "${STATE}.new" && mv "${STATE}.new" "$STATE"
    WANTED=""
  fi
fi
if [[ -n "$WANTED" && -f "$WANTED" ]]; then
  cp "$WANTED" "${STATE}.new" && mv "${STATE}.new" "$STATE"
fi

# "Stop unsafe setups" (Maintain, Confidence Tests): only a setup that Hydra's output checker has approved may be heard.
# Its stamp is the checksum of the template (app/output/stamp.py). Also when Hydra itself does not run.
# Muted here is CamillaDSP's main volume: Hydra's volume buttons do not undo it, and it works without a volume filter.
if grep -Eq '"stop_unsafe": *true' "${HYDRA_CONFIG_PATH:-${CFG_DIR}/config.json}" 2>/dev/null; then
  setup_sum() {  # of the template and of the FIR files it names
    {
      sed -E '/^  (chunksize|target_level): /d' "$1"
      sed -nE 's/^ +filename: //p' "$1" | tr -d "'" | while IFS= read -r FIR; do
        if [[ -r "$FIR" ]]; then sha256sum < "$FIR" | cut -d ' ' -f 1; else echo missing; fi
      done
    } | sha256sum | cut -d ' ' -f 1
  }
  if ! grep -qx "$(setup_sum "$TMPL")" "${TMPL%.yml}.ok" 2>/dev/null; then
    echo "Hydra Sound: the output checker has not approved ${TMPL}: this stream starts muted" >&2
    printf 'config_path: %s\nmute:\n- true\n- true\n- false\n- false\n- false\nvolume:\n- 0.0\n- -80.0\n- 0.0\n- 0.0\n- 0.0\n' "$OUT" > "${STATE}.new" && mv "${STATE}.new" "$STATE"
  fi
fi

# Bypass Synchronous resampler when capture rate already matches target samplerate
if grep -qE "^  samplerate: ${RATE}$" "$OUT" && grep -qE "^  capture_samplerate: ${RATE}$" "$OUT"; then
  sed -i -e '/^  resampler:/{N;d;}' -e '/^  capture_samplerate:/d' "$OUT"
fi
