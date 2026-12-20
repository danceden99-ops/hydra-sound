# Hydra Sound v6.1.0

Audio quality, diagnostic logging, and stability updates on top of `v6.0.1`.

## Highlights
- **Adaptive rate matching for VBAN & standalone AES67** (`PR #22`): eliminates periodic drop/silence glitches from sender/DAC clock drift using adaptive rate matching (`ratematch.py`).
- **Dithered S32 → L24 in AES67 TX** (`PR #21`): applies TPDF dither when converting 32-bit PCM to 24-bit AES67 L24 instead of truncating.
- **v6 diagnostic logging** (`PR #19`): logs v6 Apply actions, calibration ledger changes, plan marks, and test-tone playback for easier debugging.
- **Fixes & maintenance:**
  - Read `model_fields` from the model class to clear the Pydantic 2.11 deprecation warning (`PR #17`).
  - Seed the pink-noise source in `test_aes67_sender.py` to remove a flaky peak check (`PR #20`).
  - Documentation updates: Room & Speaker EQ heading (`PR #16`), refreshed `SESSION.md` / `HANDOFF.md` (`PR #18`), and `.gitignore` cleanup.
  - Marked `scripts/camilla_cdsp_config.sh` executable.

## Upgrading
Install **v6.1.0** from **Maintain → Updates** (classic: **System → Releases**) or with `git pull` on the box. All settings are kept.
