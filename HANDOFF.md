# Hydra Sound — Next Session Handoff

Use this file alongside [SESSION.md](SESSION.md) when starting a fresh chat session.  
**Updated:** 2026-12-24 for **`v7.0.1`**.

---

## Immediate Next Checks / User Testing

0. **Install `v7.0.1` on Master, rear slave and EQ closet, then:**
   - Play a long playlist and check the ODROID `rear timing` lines: `jumps` should stay 0. DBA settings in use: 15.08 ms, +3.0 dB, inverted.
   - Try one regular AES67 sub: **Subwoofer receiver** on the sub box, Multichannel AES67 output on the Master, `Low` latency, low volume first.
   - Try Multichannel with the DBA on: clock source Input A at 96 kHz, 14 channels. The rear log should say `locked to the front DAC`. Tweeters disconnected until the high-pass is confirmed.
   - Try the delay optimizer (DBA wizard, step 5) with a rear sweep that has the mains muted.
   - Run **Calibrate → Latency Test** (Solo and 16i16 on the Master), then set the Yamaha distances and lip sync. On the real 16i16 so far (2026-12-24): setup, all rates and both cable directions work outside Hydra; the line input through Hydra is untested since its fix. Check the 16i16 as a normal output, the S/PDIF input and its clock.
   - Next: v7.1, the Audio Setup page drawn from a saved layout (plan in the project doc `claude/system-plan.md`).

1. **Update the Master (`192.168.121.158`), rear slave (`.112`, still on `v6.8.18`: it could not reach GitHub on 2026-12-23) and EQ closet (`.188`) to `v6.8.21`.** On the 16i16 try Direct Monitor with a source on inputs 1-2 (monitor level low first) and Transparent Pass-Through; on the 6i6 check the output strips.
2. **16i16 control dump and stream info** are in local `docs/16i16-controls.txt` / `docs/16i16-stream.txt` (playback channels: 18 at 44.1/48 kHz, 14 at 88.2/96, 10 at 176.4/192). Outputs 1-2 are in the Main group: reroute them with *Main Group 1/2*. Zero `Mix A Input 01` / `Mix B Input 02` (+9.5 dB on Pi playback) before connecting speakers.
3. **Audio through the 16i16:** Multichannel is off (normal for streaming). To use the 16i16 with Multichannel set 18 channels, S32_LE, fixed 48 kHz; the rear DBA feed is off while Multichannel is on. Multichannel inputs are stereo only (no 5.1/7.1 input).
4. **Max-volume audit done 2026-12-24 (v6.8.27).** The default maximum stays 70% (user decision 2026-12-24); raising it by hand to 100% must work (fixed v6.8.28). Open choice: whether the DBA link should run at 192 kHz. The `v6.4.0` list of 6 edge cases was never written down here; the audit covered every path again.

---

## Carried Over From v6.8.7 (status not recorded)

1. **Update all 3 nodes to `v6.8.7`** from **Cluster Manager** (`Update app`) or **Maintain → Updates**:
   - Master / Leader: Pi 5 (`192.168.121.158`)
   - Rear DBA Slave / Follower: ODROID-C2 (`192.168.121.112`)
   - EQ Closet Follower: Pi 4 (`192.168.121.188`, **Focusrite Scarlett 6i6 2nd Gen**)
2. **Test new `v6.8.5`–`v6.8.7` features on hardware:**
   - **Focusrite graphical console (`eq-closet`):** test Output device rescan (`hw:4,0`), Overview & Presets, interactive SVG Routing Patchbay, Mixer Matrix, I/O Strips, and Level Meters.
   - **Cluster Manager:** test clickable follower `ip:port` links, single consolidated `Network name`, and profile switching propagation (`Music (FIR)` ↔ `Home Theater (IIR)`).
   - **Read-only AVR Calibration Helper (`Calibrate → Calibration Plan`):** enter `192.168.121.199` (Yamaha, `Pattern 2`), click **1. Read & save baseline (before Hydra)**, verify active pattern (`Pattern 2`) and `90 ms` (`Auto`) lip-sync readout, and preview `35 ms` `low` mode table.
   - **Offline Calibration Docs:** click help links inside **DBA Wizard** and **Room EQ Wizard** to confirm `/help/<doc>.md` opens locally with anchor jump.
   - **IR Remote:** verify **`Mute (toggle)`**, discrete **`External Input ON/OFF`**, and discrete **`Profile: Music / Home Theater / Custom`**.
3. **Yamaha RX-A3060 Home Theater trial:**
   - Use **`low`** latency mode (`~26–42 ms`, IIR/crossover — no FIR on L/R during video).
   - Keep RX-A3060 `Pattern_2` baseline saved; remember **`80.0 ft` = earliest (least delay)** and **`1.0 ft` = latest (most delay)**.
   - Switch Lip Sync from **`Auto`** → **`Manual`** (`max(0, 90 − ΔT_hydra)` ≈ **`~55 ms`** for `35 ms` `low` mode).

---

## Open Issues

- Test on hardware: `v6.8.20` drain fix (send a new slave log after DBA playback). REW import from `192.168.121.218:4735` worked on 2026-12-23; its suggested trim (-2.8 dB) is not applied (active -1.5 dB).
- `test_aes67::test_stream_plays_and_reports_lifecycle` can fail on a heavily loaded machine (timing).
- No warning when the Multichannel device differs from the main output.
- Network names are reduced to hostname form (no capitals/spaces); user is OK with that.

---

## Known Minor Notes / Backlog

- `geoffreybennett/fcp-support/releases/latest` returns harmless `404` (no releases published yet; `httpx` silenced in `v6.8.3`).
- `squeezelite` runs with `-d all debug` (~`164.5 MB` RSS on Pi 5 Master); optional cleanup later if RAM reduction is needed.
- **Scarlett 16i16 (4th Gen)** is on the Master with `fcp-server`; Monitor Groups / Autogain / Safe strips are still untested.
- Denon/Marantz `Speaker Preset 1 / 2` auto-detection can be added once tested against a live 2020+ unit.

---

## Environment / Workflow Notes

- **Workspace:** `c:\My Drive\Projects\Antigravity_Projects\Hydra Sound` (git metadata in `c:\GitMetadata`).
- **GitHub repo:** `danceden99-ops/hydra-sound` (`gh` authenticated with `repo` and `workflow` scopes).
- **Windows PowerShell 5.1:** avoid `&&`/`||` chaining (use `;`), run `git push`/`pull`/`fetch` and `gh` with `BypassSandbox: true`.
- **Local Python:** stdlib `py_compile` and direct unit test imports work; `pytest`/`psutil`/`httpx` are not installed locally (full pytest runs in GitHub Actions CI).
- **JS syntax checks:** `node --check <file.js>`.
- **Local `.docx` builder:** zero-dependency script was in scratch dir; local `docs/Hydra Sound Latency System Requirements and Specs.docx` is rebuilt from `.md` + `docs/screenshots/`.
