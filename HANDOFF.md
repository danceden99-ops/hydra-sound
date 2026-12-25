# Hydra Sound - Next Session Handoff

Read this with [SESSION.md](SESSION.md) when starting a fresh chat.  
**Updated:** 2026-12-24 for **`v7.1.0`**.

---

## Where things stand

- `v7.0.1` is committed and pushed (`35ad56f`). The user creates the tag himself, then installs.
- Nothing from `v7.0.0` / `v7.0.1` has been proven end to end on hardware: the line input through Hydra has not played on the real 16i16 since its fix.
- Master has a Scarlett 16i16 (4th Gen) and a Scarlett Solo (3rd Gen). The Solo is only there for the latency test.

- **v7.1.0 (Audio Setup page) is committed and pushed** (approved 2026-12-24); the user creates the tag. Not yet run on the Pi. Data: `backend/app/layouts/`; page: `frontend/v2/views/configure/setup.js`; it saves only to `layouts.json` beside the config. No Switch button; no translator from a layout to Hydra settings yet.

## Do next, in order

1. **After `v7.0.1` is installed:** run **Calibrate → Latency Test** (16i16 input 1 gain nearly all the way down, output knob all the way up; start with the single cable when asked). Ask for the log.
2. **Then update** the local latency document (`docs/Hydra Sound Latency System Requirements and Specs.md` and `.docx`) with the measured values, and give the Yamaha distances and lip sync.
3. **After `v7.1.0` is installed:** check **Configure → Audio Setup** against the real wiring. Then v7.2 (see project doc `claude/todo.md`; plan in `claude/system-plan.md`).

## Measured latency (2026-12-24)

16i16 line in to line out at 48 kHz, v7.0.1 engine settings run by a script, Solo's own delay (about 1 ms) removed. Confirm with the built-in test.

| Mode | Hydra adds | AVR distance |
|---|---|---|
| Lowest | about 23 ms | 26 ft |
| Low (movies) | about 39 ms | 44 ft |
| Standard (music) | about 72 ms | 81 ft |

## Still to check on hardware

- ODROID `rear timing` lines over a long playlist: `jumps 0`, `late 0`, `queue 32 ms`. DBA in use: 15.08 ms, +3.0 dB, inverted.
- A regular AES67 sub (**Subwoofer receiver**) and Multichannel AES67 outputs on the low-delay path.
- Multichannel with the DBA on; FIR on tweeters and woofers together (`DSP load`). Tweeters disconnected until their high-pass is confirmed.
- DBA delay optimizer (DBA wizard step 5) with a rear sweep that has the mains muted.
- Maximum volume: default 70%, raising it by hand to 100% must work.
- 16i16 as a normal stereo output, S/PDIF input and clock following.
- Closet 6i6 input 1 is saved on **Inst** (input 2 on Line); changing it changes the calibrated level.

## Known issues

- One latency run in Standard lost chirps twice for an unknown reason (not repeated in 60+ chirps).
- On the Pi 5, a 16i16 at 96 kHz loses every second USB packet while the Solo also runs. Alone, or at 48 kHz, it is fine.
- The 16i16 is silent for about 2 s after a sample rate change.
- `test_aes67::test_stream_plays_and_reports_lifecycle` can fail on a loaded machine (timing).
- No warning when the Multichannel device differs from the main output.
- `squeezelite` runs with `-d all debug` (about 164 MB on the Pi 5).

## How the user likes to work

- Plain language and exact steps. The GUI should be simple; keep the Focusrite mixer hidden. He needs no 48V or microphones.
- Commit and push **only when he approves**. He creates the tags; give him the PowerShell commands.
- He switches AI models himself.
- Releases take about 15 minutes to build, so test as much as possible first (SSH scripts he pastes into PuTTY, user `rootly`).

## Environment / workflow notes

- **Code on his PC:** `C:\My Drive\Projects\Antigravity_Projects\Hydra Sound` (git metadata in `C:\GitMetadata`). Repo: `danceden99-ops/hydra-sound`.
- **Never commit** `docs/16i16-controls.txt`, `docs/16i16-stream.txt`, `docs/6i6-controls.txt` or `rew_export/`. The latency document and `docs/screenshots/` are gitignored and stay local.
- **Windows PowerShell 5.1:** no `&&`/`||` (use `;`). Keep each file's line endings.
- **Tests:** full `pytest`, `ruff` and the UI checks run in the cloud workspace and in GitHub Actions; the PC has no `pytest`.
- **The cloud workspace cannot reach his LAN.** He runs hardware checks himself. Never ask for passwords.
