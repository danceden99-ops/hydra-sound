# Hydra Sound Release Notes

Major feature history for Hydra Sound across releases `1.x` through `10.x`, derived from repository tags and commit history.

Each section lists the date of the first tagged release in that major series, the tag range covered, and the major feature updates introduced across that series.

## Summary

| Major Version | First Release | Date | Latest Tag in Series | Headline |
| :--- | :--- | :--- | :--- | :--- |
| **1.x** | `v1.0.0` | 2026-11-25 | `v1.0.15` (2026-11-27) | Core multi-protocol audio streamer, CamillaDSP, volume safety, and Web GUI |
| **2.x** | `v2.0.1`* | 2026-11-27 | `v2.0.30` (2026-12-12) | Room EQ (REW/rePhase FIR), diagnostics, OS tooling, and network audio (VBAN/AES67) |
| **3.x** | `v3.0.0` | 2026-12-12 | `v3.0.14` (2026-12-13) | Slimproto (squeezelite), Bluetooth A2DP, Dante/USB capture, and live filter swaps |
| **4.x** | `v4.0.0` | 2026-12-15 | `v4.0.29` (2026-12-19) | PTP-synchronized Double Bass Array (DBA), Master/Slave pairing, and Home Assistant |
| **5.x** | `v5.0.0` | 2026-12-19 | `v5.0.2` (2026-12-19) | Analog Line/S/PDIF input, AES67 forwarding, priority override, and `aes67-bridge` profile |
| **6.x** | `v6.0.0` | 2026-12-20 | `v6.8.29` (2026-12-24) | Web UI v2, multichannel crossover, Focusrite console, AVR helper, and low-delay rear DBA |
| **7.x** | `v7.0.0` | 2026-12-24 | `v7.6.2` (2026-12-25) | Self-configuring interfaces, Audio Setup page, Standard/Lite builds, and two 16i16s over ADAT |
| **8.x** | `v8.0.0` | 2026-12-25 | `v8.8.6` (2026-12-29) | Subwoofer Tuning, MIMO-EQ, REW Sweeps, HDMI Status Screen, kept 16i16 settings, and expanded diagnostics |
| **9.x** | `v9.0.0` | 2026-12-29 | `v9.12.4` (2027-01-01) | Audio Path Check, 16i16 loop tests, output checker, Weekly Health Digest, HA MQTT Discovery, FIR & Stress tests |
| **10.x** | `v10.0.0` | 2027-01-01 | `v10.3.0` (2027-01-02) | Lip sync measured at the seat with an iPhone, and served to mpv; a stress test that can be trusted |

\* *No `v2.0.0` tag exists; the initial v2.0 commit (`e8aecbd`) and the first tagged release (`v2.0.1`) are both dated 2026-11-27.*

---

## 1.x — Core Streamer & Volume Safety

- **First release:** `v1.0.0` — **2026-11-25**
- **Range:** `v1.0.0` – `v1.0.15` (2026-11-27)

### Major Features
- **Initial Hydra Sound platform (`v1.0.0`):** Raspberry Pi streaming audio appliance with Web GUI and CamillaDSP audio pipeline.
- **ARM64 prebuilt release binaries (`v1.0.1`–`v1.0.9`):** GitHub Actions builds for `librespot` / `go-librespot` and `pibuz` (Qobuz), with Zeroconf (`with-libmdns`), `gmediarender` ALSA fixes, and no-cache headers for Web GUI assets.
- **Live status badges (`v1.0.3`):** Real-time renderer connection status indicators in the Web GUI.
- **24-bit S/PDIF dither (`v1.0.10`):** Optional 24-bit dither setting integrated into the Web GUI and CamillaDSP pipeline.
- **Qobuz bidirectional volume sync (`v1.0.11`–`v1.0.13`):** Two-way volume synchronization and `volume_mode` configuration for `pibuz`, feedback-loop prevention, update coalescing, and hardware-mixer availability warnings.
- **Expanded logging & DSP quality (`v1.0.14`–`v1.0.15`):** 2,000-entry rolling log file (`Rolling500FileHandler`), locking fixes, `alsa_cdsp` DSP quality improvements, and format probing fixes.

---

## 2.x — Room EQ, System Tooling & Network Audio

- **First release:** `v2.0.1` — **2026-11-27** (initial v2.0 commit `e8aecbd`: 2026-11-27)
- **Range:** `v2.0.1` – `v2.0.30` (2026-12-12)

### Major Features
- **Room EQ & FIR convolution (`v2.0.1`):** REW filter and measurement import, Auto-EQ solver, rePhase FIR convolution, and responsive Hybrid Web GUI (`v2.0.2`).
- **Audio & OS health diagnostics (`v2.0.11`–`v2.0.14`):** Raspberry Pi audio optimizations, hardware/firmware info for Pi 4/5, live OS update console, active Wi-Fi signal display, and health checks.
- **Backup, restore & SSH management (`v2.0.15`):** Web GUI SSH controls plus full config and Room EQ backup/restore.
- **Network speed & audio quality test (`v2.0.16`–`v2.0.18`):** Latency/jitter testing, router ping, Wi-Fi power-save controls, and speed test logging.
- **Updater & volume safety (`v2.0.9`–`v2.0.10`):** Fixed Spotify/Qobuz module updates with logging; automatic ALSA hardware mixer reset to unity when switching to software volume mode.
- **DLNA playback detection & CI (`v2.0.20`–`v2.0.23`):** Now Playing detection for `gmediarender` DLNA streams, Ruff linting pinned in CI, and CamillaDSP `S24_3LE` fixes.
- **Network audio receivers (`v2.0.24`–`v2.0.30`):** Native VBAN and AES67 receivers sharing network-audio code, test tone WAV uploads, and a Windows AES67 test sender.

---

## 3.x — Expanded Inputs, Renderers & Live Filter Swaps

- **First release:** `v3.0.0` — **2026-12-12**
- **Range:** `v3.0.0` – `v3.0.14` (2026-12-13)

### Major Features
- **Slimproto renderer (`v3.0.0`):** Integrated `squeezelite` support with DLNA hardening, cleaner logs, and diagnostic log headers.
- **Seamless Room EQ / FIR updates (`v3.0.0`):** Live filter swapping inside the running CamillaDSP instance without restarting playback.
- **Selective renderer restarts & GUI polish (`v3.0.0`–`v3.0.3`):** Restart only changed renderers on save, unsaved-changes warnings, orphaned CamillaDSP cleanup, and original impulse filename display per FIR channel.
- **Bluetooth & USB/Dante inputs (`v3.0.4`–`v3.0.5`):** Bluetooth A2DP sink and Dante AVIO USB capture bridge with full input lifecycle logging.

---

## 4.x — Double Bass Array (DBA) & PTP Synchronization

- **First release:** `v4.0.0` — **2026-12-15**
- **Range:** `v4.0.0` – `v4.0.29` (2026-12-19)

### Major Features
- **PTP-synchronized Double Bass Array (`v4.0.0`):** Master/Slave DBA architecture with IEEE 1588 PTP synchronization and confidence tests.
- **Discovery, pairing & Slave runtime (`v4.0.1`–`v4.0.13`, `v4.0.17`–`v4.0.22`):** UDP DBA discovery beacon, manual IP pairing, hardware/software PTP fallback (`eth0`/`end0`, Debian Trixie `ethtool -T` parsing), `ptp4l` step threshold, Master–Slave health heartbeat, auto-start AES67 TX, Minimal Slave Runtime Mode, and Master-side green/red Slave status indicator.
- **DBA filters, charts & inspector (`v4.0.6`–`v4.0.8`, `v4.0.16`, `v4.0.28`):** REW filter breakdown/chart, Rear Sub curve with relative ±dB axis, passband-accurate prediction, persistent loaded sweeps readout, Now Playing DBA/PTP strip, and CamillaDSP inspector.
- **Real-time audio & OS tuning (`v4.0.14`–`v4.0.15`, `v4.0.17`, `v4.0.26`):** `SCHED_FIFO/60` priority for AES67 `aplay`, Flat dither for Rear DBA pipeline, `zram`/`gpu_mem`/Wi-Fi/BT memory optimizations, and USB autosuspend disabled.
- **Front FIR delay compensation (`v4.0.25`, `v4.0.27`):** Automatic rear DBA delay adjustment for active Front FIR latency, raising `dba.rear_delay_ms` limit to 600 ms.
- **Home Assistant integration (`v4.0.23`):** REST API push integration for both Master and Slave nodes.
- **Dedicated `dba-slave` release profile (`v4.0.29`):** Slim release build for rear DBA nodes exposing Audio Output controls.

---

## 5.x — Analog/S/PDIF Inputs & AES67 Bridge

- **First release:** `v5.0.0` — **2026-12-19**
- **Range:** `v5.0.0` – `v5.0.2` (2026-12-19)

### Major Features
- **Analog Line & S/PDIF input (`v5.0.0`):** Capture routing with bypass or DSP modes, AES67 forwarding, priority override lock, and IR input controls.
- **Relay & device gating fixes (`v5.0.1`):** Fixed `relay_dsp` shutdown on settings reload and gated the S/PDIF option on compatible analog capture devices.
- **`aes67-bridge` release profile (`v5.0.2`):** Purpose-built profile with Line/S/PDIF/USB I/O, AES67 TX/RX, and volume/bit-perfect controls without streaming renderers or EQ/FIR.

---

## 6.x — Web UI v2, Multichannel, Focusrite & Low-Delay DBA

- **First release:** `v6.0.0` — **2026-12-20**
- **Range:** `v6.0.0` – `v6.8.29` (2026-12-24)

### Major Features
- **Web UI v2 & `config_version: 2` (`v6.0.0`–`v6.3.0`):** Complete UI overhaul featuring signal flow diagram, Now Playing (including Qobuz artwork/metadata), settings search, schema-generated fields, output buses (`/api/v2`), Room EQ and DBA wizards, calibration ledger, and temporary-settings tracker. Classic UI retired in `v6.3.0`.
- **AES67 quality & clock recovery (`v6.1.0`–`v6.1.1`, `v6.3.x`):** TPDF dither for `S32 → L24` AES67 TX, bit-exact-until-needed sender rate matching (disabled on PTP nodes), and AES67 silence detection/logging.
- **Multichannel & active crossover (`v6.4.0`–`v6.5.0`):** 2-input, up to 4-output bus routing with active crossover and tweeter protection.
- **DBA wizard & DSP profiles (`v6.5.0`–`v6.6.0`):** Skip-measure with stored sweeps, feet/meters display, Master `phc2sys -O 37`, Music / Home Theater DSP profiles, and per-profile CamillaDSP latency modes (`standard` / `low` / `lowest`).
- **Focusrite Scarlett integration & console (`v6.7.0`, `v6.8.4`–`v6.8.5`, `v6.8.19`–`v6.8.21`):** Detection and sync controls for Solo 3rd Gen, 6i6 2nd Gen, and 16i16 4th Gen (`fcp-server`); hardware snapshots (save/load/delete/JSON); and a 5-tab graphical console with SVG routing patchbay, mixer matrix, I/O strips, and live meters.
- **Cluster Manager & AVR Calibration Helper (`v6.8.0`–`v6.8.7`):** Multi-unit LAN Leader/Follower management, offline `/help/<doc>.md` viewer, discrete IR controls, and read-only Yamaha/Denon/Marantz AVR Calibration Helper.
- **REW Web Services API (`v6.8.18`, `v6.8.20`):** Direct REW API integration with Base64 array import.
- **Low-delay rear DBA & fast Master tee (`v6.8.23`–`v6.8.27`):** `pcm_hydratee` fast tee, RTCP play-time reports, dedicated `rear_engine` locked to the front DAC, AES67 subwoofer receiver mode, DBA delay optimizer, multi-output FIR alignment, and maximum-volume safety audit fixes.
- **Many-channel line input & latency test (`v6.8.29`):** Support for 16i16 multi-channel capture and line-in to line-out latency measurement script.

---

## 7.x — Self-Configuring Interfaces, Builds & Dual-16i16 ADAT

- **First release:** `v7.0.0` — **2026-12-24**
- **Range:** `v7.0.0` – `v7.6.2` (2026-12-25)

### Major Features
- **Interfaces as data & guided latency test (`v7.0.0`–`v7.0.1`):** Automatic interface setup via `interfaces.py`, unified `/api/v2/line-input` with S/PDIF clock following/restoration, guided 48 kHz latency test runner, and fix for silent line input under software volume.
- **Audio Setup page (`v7.1.0`):** Dedicated setup view drawn from saved hardware layouts.
- **Confidence tests & remote controls (`v7.2.0`):** Expanded confidence tests, network remote buttons, and follower output status.
- **Per-output DSP & safety (`v7.3.0`):** Per-output mono and speaker EQ, low-cut safety, fixed movie volume, and muted profile switching.
- **Standard & Lite install profiles (`v7.4.0`):** Formalized Standard and Lite builds with build comparison documentation.
- **Two Focusrite 16i16s over ADAT (`v7.5.0`–`v7.6.2`):** Dual-16i16 ADAT layout support, rear DBA mute, rear limiter, PTP confidence test, layout backup, setup diagnostics, USB DAC logging, and 16i16 monitor group fixes.

---

## 8.x — Subwoofer Tuning, MIMO-EQ, REW Sweeps & Status Screen

- **First release:** `v8.0.0` — **2026-12-25**
- **Range:** `v8.0.0` – `v8.8.6` (2026-12-29)

### Major Features
- **Subwoofer Tuning (`v8.0.0`–`v8.0.1`, `v8.2.0`):** Guided workflow to measure every subwoofer with a mic on the 16i16 and configure them together up to 80 Hz, separate movie settings and two-seat tuning, manual main speaker sweep integration, LFE channel tuning, and v8.0.0 audit fixes.
- **Audio Path & wiring warnings (`v8.1.0`, `v8.2.1`):** Live "What plays" diagram rendered from actual settings with wiring warnings, plus clearing rear sub EQ cuts and longer in-memory logs on larger boards.
- **REW Sweeps integration (`v8.1.0`):** Sweeps captured from a running REW instance appear in Hydra, labelled, listed, and usable directly in calibration (off by default; never triggers a sweep).
- **Floor Plan (`v8.1.0`, `v8.2.2`):** Interactive room map to record mic positions and measured speakers (annotation only; highlights all active subs for speaker + subs sweeps).
- **HDMI Status Screen (`v8.2.0`–`v8.2.1`, `v8.4.0`–`v8.5.0`):** Any box can display the main box's live status on an attached HDMI display, with automatic main-box discovery, background timers, sleep/wake/dim controls, and bright/dim/sleep/wake event logging.
- **MIMO-EQ (`v8.3.0`–`v8.5.0`):** Multi-input/multi-output bass EQ for music using one shared set of bass sweeps across tuning methods, direct sound-scoring optimization, advice for manual hardware adjustments, and Yamaha YPAO vs. Hydra movie EQ comparison.
- **MIMO-EQ finished for music (`v8.6.0`):** Check sweep through the real filters before they are switched on, its own Room EQ per output while MIMO-EQ plays, REW sweeps of the main speakers taken over by name or floor plan click for all places at once, and a search that shows progress and can be cancelled (30 s for 3 places on a Raspberry Pi 5).
- **Status screen read from across the room (`v8.6.0`):** Larger cover art and volume number, which flashes while the volume changes; a flashing red MUTE when muted.
- **Rear subwoofer dropouts fixed (`v8.6.1`):** A short busy moment on the rear box no longer restarts its audio engine and costs seconds of silence.
- **16i16 settings kept (`v8.7.0`):** Both 16i16s are checked every minute and when they come back; wrong settings are put back and logged.
- **More from REW (`v8.7.0`):** Guided list of sweeps that mutes the right outputs and puts them back, automatic repeat check, rear timing stored with each sweep, warnings for another mic file or a clock jump, and delays taken over from REW's Alignment Tool with Apply and Undo.
- **No 10 s gap between Qobuz tracks (`v8.7.0`):** Hydra builds its own `alsa_cdsp` plugin, so a change of sample rate no longer costs 10 seconds of silence, and playback goes on after an underrun.
- **Expanded diagnostic logs (`v8.8.0`):** The downloaded log's Setup section now reports DSP profiles, MIMO-EQ state/scores, multichannel routing/crossovers/Room EQ/FIR details, volume settings, cross-box sample-rate and version-mismatch checks, live Focusrite `48V`/gain controls, REW Sweeps/floor plan/Subwoofer Tuning status, AVR `last_read`, IR/Home Assistant status (no tokens), recent `WARNING`/`ERROR` and `MARK` lines, Audio Path warnings, system health (`systemctl`/throttling/`dmesg`/network/multicast), parallel follower/slave health and last 10 log lines (logging `did not respond` if unreachable), secret-safe recent config diffs, and the last 25 GUI/API actions.
- **XRUN warnings (`v8.8.3`, `v8.8.4`):** each counted CamillaDSP XRUN is logged with its context (`XRUN detail`). The underrun of the old CamillaDSP running out at the end of a track, before a sample-rate change, is logged but no longer counted, so it no longer turns the health status red.
- **Quieter diagnostics (`v8.8.4`):** information lines from the players (Qobuz and others) are logged as INFO instead of WARNING, and the PTP master no longer warns that NTP is also steering its clock (PTP takes its time from that clock).
- **Rear audio gaps (`v8.8.5`):** the rear box logs each gap in the audio it receives: its length, whether packets were lost or the Master sent nothing, and the level just before and after.
- **Silence after a sample rate change fixed (`v8.8.6`):** CamillaDSP could start muted and stay muted, because its own state file was also Hydra's memory for the volume, and CamillaDSP left that file empty or with an old mute when a stream closed. The volume and mute for each start now come from a file only Hydra writes. This includes the restarts a rear or subwoofer box makes by itself.
- **Cooling in the log (`v8.8.6`):** every five minutes CPU temperature, CPU use, clock, fan speed and fan power (average, lowest, highest), and a summary per run in the log header.
- **Rear box statistics (`v8.8.6`):** each stall is logged with its cause and what else kept the box busy. One line an hour and a summary in the log header give stalls, how close the rear was to its right time, USB interrupts and errors, and the PTP offset, so that two boards can be compared.

---

## 9.x — Audio Path Check, Loop Tests & Output Safety

- **First release:** `v9.0.0` — **2026-12-29**
- **Range:** `v9.0.0` – `v9.12.4` (2027-01-01)

### Major Features
- **Audio Path Check (`v9.0.0`):** Maintain → Confidence Tests plays test signals through the box's own settings, start script and CamillaDSP into memory and compares the result with a separate calculation from the settings: routing, response, level, polarity, delay, bass at the tweeters, noise and distortion, clipping at the maximum volume, sample rate conversion, and the volume a stream starts with. No sound reaches a speaker and music keeps playing. It also runs on a rear DBA box or a follower, and the result is in the log.
- **The same check on every code change (`v9.0.0`):** healthy example systems must pass, and deliberate faults must be found. A track is also played through the real ALSA plugin and must arrive sample for sample. The GitHub tests now run the audio and safety tests that were skipped there before.
- **"24-bit in 32" output works (`v9.0.0`):** with this Multichannel output format CamillaDSP refused the settings, so nothing played.
- **FIR on one side only (`v9.0.0`):** the other side now waits for as long as the filter really takes. Before, it waited half the filter's length, which is right for linear-phase filters only.
- **16i16 loop tests (`v9.1.0`):** Maintain → Confidence Tests lists the tests that are possible with the connected Scarlett 16i16, and you choose which to run. Without a cable: the loop inside the 16i16 (real playback over USB, compared sample by sample) and sample rate changes. With a cable: S/PDIF, each output socket, analog noise, hum, distortion and response, and the timing of the rear box's DAC. Hydra reads the 16i16's settings and names every cable, from which socket to which, before you start and again at each step.
- **Speakers are muted during the loop tests (`v9.1.0`):** a warning names every output that will be muted, and they stay listed while the tests run. All outputs of the 16i16 are switched off and read back before anything plays; if one does not switch off, nothing plays. A cable step switches on only its own socket and begins with a very quiet tone. Everything comes back afterwards, also after a crash or power cut.
- **Line input path check (`v9.1.0`):** the same check as for music, for the TV or AVR input: its profile, routing and LFE channel. In memory, nothing is muted.
- **Start of a stream (`v9.1.0`):** found by the new loop test. Just after a stream began, CamillaDSP could run out of data for a moment although more was waiting, and then outputs with a delay or FIR (subwoofers, rear feed) played the wrong moment for about 50 ms. Hydra's `alsa_cdsp` plugin no longer lets that happen. The lower latency modes were more sensitive to it.
- **Rear box statistics (`v9.1.0`):** "rear stats since" in the log header covers the whole run again; it started anew after every hourly line. Two lines about stalls are worded more clearly.
- **Output checker (`v9.2.0`):** Hydra Sound now reads every speaker setup it makes, for players, the line input, EQ changes while playing, the rear box and Subwoofer Tuning. It looks for outputs without the maximum volume, missing crossovers or low cuts, bass at a tweeter, boosts and levels that are too high, and sound where there should be none. It only reports, unless you turn on the switch below. The result is in Maintain → Confidence Tests, in the log (`[output check]`) and in the header of a downloaded log, on every box.
- **Switch "Stop unsafe setups" (`v9.2.0`), off by default:** Maintain → Confidence Tests, on each box. When on, an unsafe speaker setup starts muted, and the page, the health status and the log say why. The volume buttons do not undo that. An unsafe Room EQ change is not used: the old EQ plays on. Approved setups get a checksum that is compared at every start of a stream, so a setup that was changed by hand, or never checked, starts muted too, also after a crash or a power cut.
- **One place for everything the speakers get (`v9.2.0`):** all code that sends a volume, a speaker setup, a 16i16 setting or a test signal now lives in one package (`app/output`). An automated test fails when any other code tries to. Nothing about the sound changed: the setups for all example systems are the same as before, byte for byte.
- **Warnings on the 16i16 page (`v9.2.0`):** you can still set every control. Hydra Sound asks first when a change could harm speakers or equipment, or looks wrong: another source on an output, more than 6 dB louder at once, 48 V phantom power, the clock source, the digital mode, or a value the 16i16 does not offer. What you confirm is in the log.
- **Audio Path Check with everything muted (`v9.2.0`):** with a rear DBA box and every speaker output muted by its protection, the check expected two channels too few and reported a fault that was none.
- **Rear sub silent after the Master restarted (`v9.2.0`):** a Raspberry Pi starts with an old time until the internet corrects it. The Master's network clock did not follow that correction; it crept after it, for hours, and the rear box with it. It now jumps with it within a few seconds. A Master without internet still starts.
- **The rear box plays on when its clock is set (`v9.2.0`):** before, its receiver stopped watching its own DAC after its clock was set back, or restarted after it was set forward. Now a clock jump is not heard, also while music plays.
- **A wrong rear clock is reported (`v9.2.0`):** the rear box logs a warning with the number of seconds, and its timing line no longer says that "the Master sends no DAC timing" in that case. The Master shows it in its health status (red), on the status screen, in Home Assistant and in the "Rear slave" line.
- **Less memory on a rear or sub box (`v9.2.1`):** on a Raspberry Pi 5 the low-delay receiver held about 420 MB, most of it memory that numpy's math library only reserves and the receiver never uses. It now keeps in memory what it uses, and its program code, so it does not wait for the SD card while playing.
- **Audio Path Check at a very low maximum volume (`v9.2.2`):** at a few percent, the response of each output was judged on one single frequency (for a subwoofer 0 Hz), so a fault could pass, and now and then it warned for nothing. It now compares averages over neighbouring frequencies there.
- **Memory measured (`v9.2.2`):** the low-delay receiver on a Raspberry Pi 5 1 GB takes 76 MB with `v9.2.1` (417 MB before); the box uses about 380 MB.
- **Network time follows the box's role (`v9.2.3`):** "Tune the OS for PTP" switched network time off on any box, and it stayed off. A Pi without a battery clock then fell further behind with every restart and could not update. Network time is now off only on a rear or sub box while PTP sets its clock, and only until the next boot. A box left that way is repaired when Hydra starts. A box whose clock stays unsynced for 5 minutes shows a yellow health warning.
- **Smaller source files (`v9.3.0`):** nothing changes in use: the web addresses, the saved settings and the speaker setups for all example systems are the same as before. The web interface's server code is split by topic, and the settings that decide what the speakers get have their own file (step 5 of the output safety design).
- **Fewer tests where no sound code changed (`v9.4.0`):** `tools/pick_tests.py` reads which files changed and says which tests to run before a push: all of them for sound code and for any file it does not know, otherwise the tests of the changed files and a safety set. GitHub still runs everything on every push (step 6 of the output safety design).
- **Weekly Health & Utilization Digest (`v9.5.0`):** `Maintain → Reporting` (Master/Standard/Full profiles only; hidden on `lite`, `dba_slave`, and `aes67_bridge`). RAM-first weekly telemetry accumulator (`app/reporting/collector.py`, flushed once/24 h and on shutdown), deterministic **GREEN / YELLOW / RED** HTML + plain-text + JSON digest (`digest.py`, cached in `/run/hydrasound`), preferred **Direct SMTP** delivery (`secrets.json`, mode `0600`, excluded from backups) plus Home Assistant notification bridge and local preview (`delivery.py`), IDLE-only scheduler that optionally auto-runs stale **safe network confidence tests (`ptp` and `aes67` only — never `adat`)** (`scheduler.py`), multi-node fleet health rollup (`fleet.py`), deduplicated warnings & dirty-config backup detection, opt-in rate-limited critical alerts with recovery follow-up (`alerts.py`), and best-effort `mmc-utils` flash wear probes & semi-annual maintenance reminders (`probes.py`).
- **Send Email Report Now & SMTP logging (`v9.5.1`):** Adds **Send Email Report Now** (`POST /api/v2/reporting/send-now`) in **Maintain → Reporting** and `[reporting]` logs for SMTP connection attempts, STARTTLS/SSL success/failure, HA delivery, and weekly deferral (passwords never logged).
- **Home Assistant MQTT Auto-Discovery (`v9.6.0`, `3883431`):** Zero-dependency pure-Python MQTT 3.1.1 client (`app/network/ha_mqtt.py`) publishing retained HA discovery payloads under one shared Device card (`state`, `source`, `profile`, `health`, `volume`, `sample_rate`, `muted`, availability topic, `hydrasound_slave` auto-prefix). Enabled by default once **MQTT broker host** is set; password stored in mode-`0600` `secrets.json`. Documented in `docs/HOME_ASSISTANT_API_GUIDE.md` section 7. Includes Ruff lint fixes (`test_ha_mqtt.py`) and `home_assistant` MQTT keys added to `test_config_v2.py` `ADDED_KEYS`.
- **Movie-mode outputs, DAC persistence & CI cancel fix (`v9.7.0`, `8002f12`):** Equipment-room 16i16 outputs 1 and 2 copy 3 and 4 in movie mode (`863484a`); choosing another DAC survives a restart and the log names the DAC in use (`6dbace4`); `.github/workflows/ci.yml` changed `if: always()` to `if: ${{ !cancelled() }}` so cancelled runs stop cleanly (`8002f12`).
- **MQTT password/test badges, Audio Path Check feedback & REW probe (`v9.8.0`, `b10a28f`):** Masked **MQTT password** input with Save/Clear (`PUT /api/system/home-assistant/mqtt-password`, mode-`0600` `secrets.json`) and separate **REST / MQTT Good / Fail / Skipped** badges on **Test connection** (`probe_mqtt_connection()` + live MQTT status line); inline pass/warn/fail banner (with reasons) and toasts inside **Audio Path Check** (`confidence.js`); **Test REW** button and auto-probe on IP/URL change (`POST /api/rew/link/check`, `rew-sweeps.js`); guarded `dsp_check._fit()` against silent/zero-weight channels (`invalid value encountered in divide` / `ZeroDivisionError`).
- **MQTT health/version fixes, quieter `mdns_sd` logs & thermals (`v9.9.0`, `82292fb`):** Fixed `sensor.hydra_sound_health` to read `overall["level"]` mapped via `_HEALTH_STATES` (`good` / `degraded` / `problem`) instead of `"None"`, and fixed MQTT `sw_version` to read `cluster_version_info` instead of FastAPI's static `"6.0.1"` fallback (`c2b170e`); downgraded benign `qobuz` `mdns_sd::service_daemon` shutdown race lines (`exit:` / `unregister: ... sending on a closed channel`) to `INFO` so they stop filling the log header and weekly email report (`817ed9e`); added current **CPU temp (°F)**, **RP1 temp (°F)**, and **Fan speed** to **Logs & Health → This box** (`82292fb`).
- **Read current AVR settings & panel search (`v9.10.0`):** the AVR calibration helper (Calibrate → Calibration Plan) has a new step **1. Read current settings** that shows Lip Sync mode (Auto/Manual) and delay, speaker distances and, on a Yamaha, speaker sizes, YPAO and sound settings, without changing the saved baseline; the earlier steps are now 2 to 4. The settings search now also finds panels and tools, not only pages and settings (for example "avr", "yamaha", "lip sync", "scarlett"), and the interface test fails if a panel heading cannot be found.
- **Follow grandmaster clock for standalone boxes (`v9.11.0`, `6e963dd`):** added `ptp.follow_grandmaster` (off by default) in **Configure → Network & sync → PTP clock (IEEE 1588)** (and settings search). A `standalone` box can slave its clock to the PTP grandmaster (`ptp4l` hardware timestamping + `phc2sys -S 0.1`, runtime-pausing `systemd-timesyncd` while active) without enabling DBA slave mode or changing audio routing, line input, or DSP. Confirmed on the closet Raspberry Pi 5 across reboot (`offsetFromMaster 62 ns`, `NTP services also steering the clock: none`).
- **16i16 loop-check pacing & short-capture guard (`v9.11.1`, `bef150f`):** guarded `dsp_check.noise()` against short live captures (reports clean `FAIL` instead of crashing with `ValueError`) and ensured `LivePath.stream()` waits for full playback duration on real `Recorder` runs (`test_noise_reports_fail_on_short_capture` added).
- **FIR load test, Stress test, 16i16 start-order fix & USB layout guide (`v9.12.0`, `a9529cd`–`e48a430`):**
  - **16i16 `Implicit Feedback Mode: Yes` fix (`loop_check.py`):** hardware testing on Pi 5 + Scarlett 16i16 (4th Gen) proved opening `arecord` before `CamillaDSP` playback caused `PB: device stalled` every ~42 ms (`stalls=6–7`). `LivePath.play()` and `_in_one()` now start `aplay`/`CamillaDSP` first and launch `arecord` ~0.3 s later (`stalls=0`).
  - **FIR load & thermal confidence test (`fir`, `1 min` / `5 min`):** runs continuous 2-channel 65,536-tap FFT overlap-save FIR convolution in memory with all speakers muted (`AudioHold`), monitoring CPU load, CPU/RP1 temperatures (°C/°F), fan speed/power, clock MHz, and firmware throttling.
  - **Combined Stress test (`stress`, `1 min` / `5 min` / `60 min`):** runs all non-cable confidence tests simultaneously (`dsp`, `fir`, `aes67`, `ptp`, and `adat` when two 16i16s are ready) with speakers muted, logging every transition and updating **`Last result (live)`** every 2 seconds.
  - **USB port layout documentation (`docs/USB-PORT-LAYOUT.md`, `readme.md`):** documents Pi 5 dual-controller isolation (`xhci-hcd.0` vs `xhci-hcd.1`), `Implicit Feedback Mode` findings, and a ready-to-run verification bash script.
  - **Search index (`settings_index.py`):** added panel search entries for **FIR load & thermal test** and **Stress test**.
- **FIR thermal import & 16i16 loop-check start order (`v9.12.1`, `33bcdd4`):** fixed `fir_stress.sample_thermals()` to import `get_cpu_temperature_c` from `app.system.monitor` (added unmocked `test_sample_thermals_real()`); added `--period-time=20000` and `0.8 s` drain sleep in `Recorder` / `LivePath.play()`, reset `self.short` per `play()`, aligned `_silent_start()` to the padded `play_x`, and applied the `aplay`-before-`arecord` start order to every track in `_in_one()`. All 12 sample-rate change tracks passed on Master hardware.
- **16i16 USB EOF tail pad (`v9.12.2`, `b3635bc`):** added a `0.25 s` trailing silence pad in `LivePath.play()` so CamillaDSP's deterministic ~5,055-sample EOF buffer drop discards silence instead of the end of the signal, plus a `ch lo-hi` length diagnostic in `_same()`. **USB both ways** passed bit-perfect (`480,000 / 480,000` samples, all 24 bits) on Master hardware.
- **`_compare()` lag alignment (`v9.12.3`, `a8c9efa`):** seeded `loop_check._compare()` from both signals' starts (`begin_a - begin_b`) instead of assuming zero leading padding. Verified on Master hardware: **Live sound** passed (`10 s on 14 channels are the same as worked out in memory, sample by sample. No gap`), **60 s Stress test** passed 5/5 (`60,000 / 60,000` AES67 packets, `0.5 us` PTP, ADAT 0 errors, CPU `49.6 °C` max), and **5-min Stress test** passed 5/5 (`300,000 / 300,000` AES67 packets, `0.4 us` PTP, ADAT 0 errors, `170 blocks/s` FIR, CPU `47.4 °C avg / 50.7 °C max`, RP1 `55.5 °C max`, fan `1,281 rpm (29%)`, zero throttling).
- **Live stress badges & `Start of a stream` alignment (`v9.12.4`, `028ca99`):** added a neutral `running` badge state (`confidence.js` / `confidence.py`) so pending/running sub-tests in `_fir()` and `_stress()` no longer show yellow `Warning`, tolerated normal in-flight packets (`stats.lost > 25`) during live AES67 polling while keeping the final verdict strict (0 lost / 0 damaged), and aligned `dsp_check.start()` measurement windows to each signal's tone start with clearer warning text. CI 5/5 green.
- **Bass shakers on the equipment-room 16i16 (`v9.7.0`):** an option in its monitor makes line outputs 1 and 2 play a copy of outputs 3 and 4 while the Master is in a movie profile, and stay off for music or when the Master is not heard. Off unless you turn it on. Not yet tried on the real units.
- **Choosing another DAC sticks (`v9.7.0`):** after switching outputs, the next restart could move the sound back to the DAC chosen before, while the page still showed the new one. Hydra now takes the DAC's identity from the DAC itself, refuses a choice made from an out-of-date list, and no longer mistakes the computer's USB controller name for the serial number of a DAC that has none. The log now names the DAC at each start and each change, and warns when the chosen one is missing.

---

## 10.x — Lip Sync with an iPhone

- **First release:** `v10.0.0` — **2027-01-01**

### Major Features
- **Lip Sync (iPhone) (`v10.0.0`):** a new, optional page **Calibrate → Lip Sync (iPhone)** in the Full and Standard builds. A phone films a test clip at the seat, and Hydra works out how early or late the sound is for every start of the clip. Nothing about the sound changes, and the other calibration procedures stay as they are. Guide: [docs/LIP-SYNC.md](docs/LIP-SYNC.md).
  - *Test clips:* 23.976, 29.97 and 59.94 fps with Dolby Digital, Dolby Digital Plus or PCM, made on the box. For Atmos, TrueHD and DTS, a track of your own file is used unchanged, and finished clips can be added several at once.
  - *Result:* kept for each player, frame rate and sound format, and compared with the limits of ITU-R BT.1359 (45 ms early to 125 ms late) and a goal of 25 ms. The page shows one value for the AV receiver, or says why no single value is enough, and an `audio-delay` for each sound format for mpv. You enter the values yourself.
  - *AV receiver:* its Lip Sync value during the recording is read from a Yamaha or typed in. A value that cannot be read is never taken as 0.
  - *Needs ffmpeg:* part of new installs; on a box that is updated, install it once with a button on the page.
  - *Tested with* simulated phones and with real iPhone 17 recordings of a Roku Ultra, mpv, a Yamaha RX-A3060 and an Epson projector. Not yet run on a Raspberry Pi.
- **mpv asks for its delay (`v10.1.0`):** Hydra serves the measured lip-sync delay as JSON (`/api/lipsync/mpv`), and a Lua script for mpv, downloaded from the page, asks for it with every film, also when Jellyfin MPV Shim starts it. Only the same sound format at the same frame rate counts; anything else, or a box that is off, gives 0 ms. The Yamaha's present Lip Sync value is taken into account. Test clips play without a delay, unless **Check mode** is on.
- **Cast the test clips (`v10.1.0`):** with a Jellyfin server's address and API key, the page finds the players that can be controlled, starts a clip on one 3 times in a row, fills in the form afterwards, and warns when Jellyfin converts the sound. The key is kept in `secrets.json` only.
- **Watch an HDFury (`v10.1.0`):** with its IP address, Hydra notes what goes to the screen while a clip plays (resolution, frame rate, HDR, Dolby Vision, lost signals), keeps it with the result, and warns when the screen did not run at the clip's frame rate. Read only.
- **A stress test that can be trusted (`v10.2.0`):**
  - *Stop* ends every part at once. Before, the ADAT part went on until its time was up, with the speakers off. If one part broke, playback could come back while the ADAT part was still running; now it waits.
  - *Honest results:* a USB or Pi error is no longer a pass (one under 1 ms in an hour is a warning, more is a failure). What could not be tested says "Not tested", a run that you end says "Stopped", and missing optical cables are not a failure.
  - *Late packets count:* the AES67 loop now sends a stream like the one for the rear box (96 kHz, same priority mark), reports packets later than 32 ms, and says when this unit's own sender was held up. A large number of late packets is a failure.
  - *Proof:* before it counts, the test sends a wrong bit, a missing, a damaged and a late packet on purpose, and must find them.
  - *Each USB or Pi error explains itself:* time, length, what came instead, whether it happened while playing or recording (with the optical cables), and what the system reported. It is in the log and on the page.
  - *All numbers are kept*, one file per run, in `confidence_runs` beside the settings (the last 50).
- **USB test with the 16i16 (`v10.2.0`):** 5 minutes, 1 hour or 8 hours on any box with a 16i16, without a cable or a second unit. All its outputs, the optical one too, are off during the test.
- **Test the connections (`v10.2.0`):** **Test connection** buttons for Jellyfin and the HDFury on the Lip Sync page try what you typed, before or after saving. For the HDFury it says whether it answers and which picture it sees. For Jellyfin it tries the address and the API key. It says "Success" with the server's name, version and number of players, or "Failed" with what is wrong: address, port, certificate or key.
- **Measured or estimated (`v10.3.0`):** every delay on Signal Flow, Calibration Plan, the AVR helper and Logs & health now says whether it was measured, estimated or calculated.
  - *The Latency Test counts:* its saved result for the present latency mode replaces the estimate. If it was done with another interface than the one that plays now, it is used but marked as an estimate.
  - *Better estimate:* without a Latency Test, the front delay left out one block and the sound card, 12 to 29 ms in all. In Low it said 21 ms where 41 ms had been measured, so the AVR Lip Sync value came out about 19 ms too high. It is now within 1.5 ms of the measurement in all three modes, on the one interface we measured.
  - *AVR helper:* it says where Hydra's delay comes from, and warns when none is known instead of silently using 0 ms.
- **Latency Test with a Scarlett 16i16 (`v10.3.0`):** the 16i16 measures itself, without a second interface. Guide: [docs/LATENCY-TEST.md](docs/LATENCY-TEST.md).
  - *Without a cable:* line input to output with your real settings, for each DSP profile and latency mode, over several starts, and each output against its settings.
  - *With cables:* the 16i16's converters, the DAC on the S/PDIF output, the rear box's DAC, the optical link, the whole movie path through two 16i16s, and the AV receiver's center against the front speakers, with a clip to play. The page lists the cables and asks for one step at a time.
  - *Safe:* all outputs are off and read back first, one socket is on at a time, and the noise is about 68 dB below full level.
  - *Not yet run on a real 16i16:* tested with the real CamillaDSP on a simulated sound card.
