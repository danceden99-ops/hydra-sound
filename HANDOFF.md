# Hydra Sound — Next Session Handoff

Use this file alongside [SESSION.md](SESSION.md) when starting a fresh chat session.

---

## Immediate Next Checks / User Testing

1. **Test 60–65 Hz Room Mode with Single Rear Sub (No Code Change Needed First):**
   - Currently `compute_room_acoustics()` in `backend/app/audio/dba_pipeline.py` clamps 1-sub rear `recommended_lowpass_hz` to `50.0–80.0 Hz` (`50.0 Hz` for `7.92 m × 3.96 m × 2.90 m`).
   - Next test: raise **Low-Pass** in the DBA UI from `50 Hz` to `75 Hz` or `80 Hz`, click **Apply DBA**, and measure with REW at the listening position:
     - If 60–65 Hz drops cleanly (from longitudinal `f3 ≈ 65 Hz`), keep LPF at `75–80 Hz`.
     - If it doesn't improve or shifts nearby response (vertical `h1 ≈ 59.1 Hz` / tangential modes), return DBA LPF to `50–60 Hz` and treat 60–65 Hz with Front Room EQ.

2. **Long-Session Verification on `v4.0.18`:**
   - Confirm Slave (`192.168.121.112`) stays stable across multi-hour playlists and reboots, and verify Master auto-starts `AES67 TX` on reboot cleanly.
   - Optionally enable **Minimal Slave Runtime Mode** + **OS Memory Optimizations** on the ODROID-C2 if not yet toggled on.

---

## Known Minor Issues / Code Backlog

1. **Cosmetic 10s `PTP probe (end0)` Log Line on Slave:**
   - In `backend/app/api/routes.py` (`dba_confidence_probe`), `hasattr(state.ptp_manager, "get_capabilities")` evaluates to `False` because `PTPManager` (`backend/app/network/ptp.py`) exposes capabilities via `get_status_dict()["capabilities"]` rather than `get_capabilities()`.
   - As a result, Master heartbeats (`?heartbeat=true`) still trigger `probe_hardware_timestamping` on the Slave every 10s. Add `PTPManager.get_capabilities()` (cached) or read from `get_status_dict()` in the next release.

2. **Optional Audio-Quality Enhancements (Reviewed, Not Yet Implemented):**
   - `backend/app/renderers/aes67_tx.py` (`encode_pcm_to_aes67`): truncates S32 to L24 without dither/rounding (~`-144 dBFS`, low audibility).
   - `backend/app/renderers/netaudio.py`: clock drift is now followed by `ratematch.RateMatcher` (config `rate_match`, default on; not used for PTP-locked AES67/DBA). Drop/silence remains the fallback for bursts and stalls. NOT yet hardware-verified — if a VBAN/AES67 receiver misbehaves, set `renderers.vban.rate_match` / `renderers.aes67.rate_match` to false first.
   - Surface a "not bit-perfect" warning flag when a quantized hardware mixer without a dB scale is below 100%, and probe `hw:` vs `plughw:`/`plug:` conversions explicitly.

---

## Git / Repo Notes

- `readme.md` (lowercase filename in git) was updated and pushed in commit `d431642`.
- Note: `HANDOFF.md` and `SESSION.md` were created locally in the workspace root; commit/push them only if you want them tracked in GitHub.
