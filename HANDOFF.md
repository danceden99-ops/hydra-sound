# Hydra Sound - Next Session Handoff

Read this with [SESSION.md](SESSION.md) when starting a fresh chat.  
**Updated:** 2026-12-25 for **`v7.3`** (built, not yet released or run on hardware).

---

## Where things stand

- **v7.5 audit fixes (pushed 2026-12-25, not on hardware):** prompt in `docs/code-audit-prompt.md`, one test per finding in `backend/tests/test_audit_v75.py`. New: `app/network/lan_guard.py` (own subnet only, no other websites), rear limiter (`dba.rear_limiter_*`, off by default, -2.5 dB for his Fosi V3 Mono on XLR), LFE low-pass per output, `config.json.good`. Leader and rear box both need this version for the limiter.
- **In `v7.3` (2026-12-25):** per output: **Mix to mono**, **Speaker EQ** (low cut, filters, L/R delay; `app/audio/speaker.py`), **Needs a low cut** mute; DSP profiles have **Fixed volume %** (movie level, only while the line input plays); every input / profile change mutes, then fades in (`volume/controller.py`, `audio/profile_switch.py`). See `docs/MULTICHANNEL.md`. Tested in the cloud with the real CamillaDSP on files; nothing run on hardware.
- `v7.0.1` is tagged and installed on the Master (`35ad56f`). Its built-in Latency Test passed on the real 16i16 in all three modes (2026-12-24), so the line input through Hydra works there.
- **In `v7.2.0` (2026-12-25):** the program log is now always kept in memory (last 2000 lines, about 0.4 MB); **Maintain → Logs & health → Keep the log on disk** (stored as `system.logging_enabled`) also writes it to `hydrasound.log`. Before this, "off" kept no log at all. Health events are now always logged.
- **In `v7.2.0` (2026-12-25):** the Cluster page shows each follower's audio output and Ready / Error (`app/network/output_status.py`); the Leader logs `follower status:` lines on change (errors as warnings). Followers must be updated to report it. It sees only whether the card is present and the AES67 receiver's status, not whether a DAC or amplifier is switched on. Not tried on hardware.
- **In `v7.2.0` (2026-12-25):** Home Assistant push has `sensor.<prefix>_profile` and a `profile` attribute; `docs/HOME_ASSISTANT_API_GUIDE.md` section 6 shows switching Music / Home Theater. Also fixed: the health sensor sent a whole object as its state. Not tried against a real Home Assistant.
- **In `v7.2.0` (2026-12-25):** `POST /api/remote/<action>` presses any IR action over the network (same handler as IR, `app/main.py`); `profile_cycle` now also updates linked followers. `docs/SOFABATON.md` explains the Sofabaton X2 setup. Not tried with a real X2.
- **In `v7.2.0` (2026-12-25):** the downloaded log has a Latency section (`app/system/latency_report.py`): last Latency Test (kept in `latency_results.json` beside the config, from the next test on), live DAC rate/period/buffer, and output delays. **Reminder, later:** line input mode and each AES67 subwoofer's timing from the follower (needs followers to send more).
- **`v7.2.0` is pushed and tagged** (2026-12-25; release build not checked from the cloud; not yet installed). Followers on older versions must be updated for follower status and the confidence tests.
- Maintain -> Confidence Tests (v7.2.0, 2026-12-25): AES67 network loop and ADAT loop between Leader and a Follower (30 s / 5 min / 1 h). Code: `backend/app/system/confidence.py`. Both units need the release. The ADAT loop has not run on hardware (the follower has no second 16i16).
- **ADAT loopback PASSED (2026-12-25):** 10 h on the Master's 16i16, 24 bit / 96 kHz S/MUX, 4 channels, spare 35 ft Toslink (same brand and length as in the wall): 0 wrong samples, jumps, signal losses or USB/Pi errors; loop adds 15 samples (0.16 ms). Script: `scripts/adat_loopback_test.py`. In the wall: 1 coax and 2 Toslink (one Toslink idle, not yet proven: move the 6i6 to nanoDIGI link onto it before buying the second 16i16).
- Master has a Scarlett 16i16 (4th Gen) and a Scarlett Solo (3rd Gen). The Solo is only there for the latency test.

- **v7.1.0 (Audio Setup page) is released** (pushed and tagged 2026-12-24). Not yet seen on the Pi. Data: `backend/app/layouts/`; page: `frontend/v2/views/configure/setup.js`; it saves only to `layouts.json` beside the config. No Switch button; no translator from a layout to Hydra settings yet.

## Do next, in order

1. **Install `v7.2.0`** on the Master and both followers; check the Cluster page, a 30 s AES67 confidence test, and Configure -> Audio Setup against the real wiring.
2. **Set up and check v7.3** (before the nanoDIGI can go). HSU output: mono, speaker EQ (Butterworth 18 dB/oct 15 Hz low cut, peak 18 Hz +6.5 dB Q1.3), right delay 1.65 ms, **Needs a low cut**. Tweeters: 200 Hz +2.5 dB Q1 and 400 Hz +1.5 dB Q1 as speaker EQ. Put the HSU speaker EQ in one place only. Set the Home Theater fixed volume with the HSU amp turned down, then measure levels again (mono is (L+R)/2 and may differ from the nanoDIGI). v7.4 (later): Pi 4 LFE/AES67 by mode, rear sub role, Switch button.
3. **After the switch to the 16i16:** enter the Yamaha distances from section 6.1 of the local latency document and confirm them with the calibration helper. Not before.

## Measured latency (2026-12-24)

Built-in Latency Test, `v7.0.1`, 16i16 line in to line out at 48 kHz, converters included, cable delay (1.08 ms) removed, five runs each, no chirps lost. Plain stereo: Room EQ and Multichannel off.

| Mode | Hydra adds | AVR distance |
|---|---|---|
| Lowest | 22.7 ms | 26 ft |
| Low (movies) | 40.6 ms | 46 ft |
| Standard (music) | 71.7 ms | 81 ft |

The local latency document (`.md` and `.docx`) has these values, the Yamaha distances and lip sync.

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
