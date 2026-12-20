# Hydra Sound — Next Session Handoff

Use this file alongside [SESSION.md](SESSION.md) when starting a fresh chat session.
**Updated 2026-12-20 for `v6.0.1`.** Read [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) and the v6 release notes in `docs/` for design background.

---

## Immediate Next Checks / User Testing

1. **First contact with v6 on the real hardware (highest priority).**
   - Update the Slave first, then the Master, to `v6.0.1` (Maintain → Updates; classic: System → Releases). Rollback target is `v5.0.2`.
   - Confirm the config migrated cleanly (format 2, `config.json.v1.bak` kept, `calibration.json` created) and that the DBA values in `SESSION.md` (delay, trim, polarity, LPF, HPF, PEQ) are unchanged.
   - Run the **Calibrate → DBA wizard** link check, then the confidence test. Expect `SLAVE_LOCKED` and `verdict=WARN` (software PTP on the ODROID-C2). v6.0.0 was **not** tested against a real rear DBA node, REW or FIR, so report anything odd with the log download from **Maintain → Logs & health**.
   - Check the temporary-settings ledger returns to empty after a calibration (no stuck **Restore now** banner).

2. **Test 60–65 Hz room mode with the single rear sub (no code change needed first).**
   - `compute_room_acoustics()` in `backend/app/audio/dba_pipeline.py` clamps the 1-sub rear `recommended_lowpass_hz` to `50.0–80.0 Hz` (it recommends `50.0 Hz` for `7.92 m × 3.96 m × 2.90 m`).
   - Raise **Low-Pass** from `50 Hz` to `75`–`80 Hz`, apply, and measure with REW at the listening position:
     - If 60–65 Hz drops cleanly (longitudinal `f3 ≈ 65 Hz`), keep `75`–`80 Hz`.
     - If not, or if nearby response shifts (vertical `h1 ≈ 59.1 Hz` / tangential modes), return to `50`–`60 Hz` and treat 60–65 Hz with Front Room EQ.

3. **Long-session stability.** Re-run the multi-hour playlist and reboot test on `v6.0.1`: Slave (`192.168.121.112`) stays locked, and the Master auto-starts AES67 TX on reboot. Optionally enable **Minimal Slave Runtime Mode** and **OS Memory Optimizations** on the ODROID-C2 if not already on.

---

## Known Issues / Code Backlog

1. **AES67 TX truncates S32 to L24 with no dither or rounding** (`encode_pcm_to_aes67` in `backend/app/renderers/aes67_tx.py` takes the top 24 bits). About `-144 dBFS`, low audibility. Still unimplemented.
2. **Network audio renderers handle clock drift by dropping or silence-filling, not rate matching** (`backend/app/renderers/netaudio.py`: drops oldest audio when the jitter buffer overfills, writes silence when it runs dry). Adaptive rate matching (e.g. `AsyncSinc` / `enable_rate_adjust`) would avoid the occasional glitch. Standalone AES67 has no PTP lock by design; the PTP-locked Master/Slave path is unaffected.
3. **No "not bit-perfect" warning** for a quantized hardware mixer without a dB scale set below 100%, and no explicit probe of `hw:` vs `plughw:`/`plug:` conversions. (Not found in the code as of `v6.0.1`.)
4. **Classic UI is on a removal path.** It gets safety fixes only; any new work goes in `frontend/v2`.

**Resolved since the last handoff:**
- The 10 s cosmetic `PTP probe (end0)` log line on the Slave is fixed (`v4.0.19`: `PTPManager.get_capabilities()` exists and the heartbeat reads the cached value).
- The Pydantic `model_fields` deprecation warning is fixed in PR #17.

---

## Git / Repo Notes

- `HANDOFF.md` and `SESSION.md` are tracked in the repo root. `readme.md` has a lowercase filename in git.
- CI (`.github/workflows/ci.yml`): Ruff (pinned `0.16.9`, rules in `ruff.toml`), ShellCheck, `pytest backend/tests`, and a headless-Chrome UI smoke test of both interfaces on all install profiles. Run locally with `ruff check backend/app backend/tests` and `PYTHONPATH=backend pytest backend/tests`.
- Work goes through branches and pull requests into `main`; tags `vX.Y.Z` drive releases (`.github/workflows/release.yml`).
- Local-only (gitignored) UI v2 planning docs and Drive shortcuts exist on the owner's machine and are not in the repo.
