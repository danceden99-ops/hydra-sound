# Hydra Sound — Current Session State

**Updated:** 2026-12-20  
**Latest Release Tag:** `v6.4.0` (commit `2ddc468f564c346d10cb124114147265682de46d`, PR #35 merge)  
**Latest `main` Commit:** `2ddc468` (this docs update lands after it)

> **Hardware status below was last verified on a real Master/Slave pair on `v4.0.18` (2026-12-17).**
> Everything since (`v4.0.19` – `v6.4.0`) has been through CI (Ruff, ShellCheck, 3130 unit tests incl. real `camilladsp --check`, headless-browser UI smoke test) but is **not yet confirmed on the real boxes** beyond the v6.1.1 log review below. Multichannel, RME Digiface, AES67 buses, crossovers with real drivers and the silence detection have never run on hardware.

---

## Hardware & Network Topology

| Role | Board / OS | IP / Hostname | Wired Interface & PTP | Audio Device |
| :--- | :--- | :--- | :--- | :--- |
| **Master** | Raspberry Pi 5 Model B Rev 1.0 (Debian 13 Trixie, kernel `6.18.65+rpt-rpi-2712`) | `192.168.121.158:8000` | `eth0` — Hardware PTP (`/dev/ptp0`, `eee_disabled=True`) | `hw:1,0` (SMSL USB Audio) |
| **Slave (DBA)** | Hardkernel ODROID-C2 (Armbian 26.11.3 resolute / Debian 13, kernel `6.18.65-current-meson64`) | `192.168.121.112:8000` (`hydrasound-odroid.local`) | `end0` — Software PTP (`no PHC`, `eee_disabled=True`, `step_threshold` enabled) | `hw:2,0` (SMSL USB Audio) |

RAM at `v4.0.18`: Master `8062 MB` total / `7% used`; Slave `1918 MB` total / `17% used`. Not re-measured on v6.

---

## Active DBA Configuration & Room Profile (as last applied, `v4.0.18`)

- **Room Dimensions:** `7.92 m × 3.96 m × 2.90 m` (26 ft × 13 ft × 9.5 ft), 1 rear sub
- **Room Modes (approx.):** `f1 ≈ 21.65 Hz`, `f2 ≈ 43.3 Hz`, `f3 ≈ 64.96 Hz`, height `h1 ≈ 59.1 Hz`, width `w1 ≈ 43.3 Hz`
- **REW Sweeps Loaded:** `L + L SVS + 2 HSU Subs BYP Dec 12.txt`, `R + R SVS + 2 HSU Subs BYP Dec 12.txt`
- **Active DBA Filters Applied:**
  - Delay: `20.46 ms`
  - Trim / Polarity: `-2.8 dB`, `180° Inverted` (`polarity_inverted=True`)
  - Low-Pass (LR24): `50.0 Hz`
  - Subsonic HPF (LR24): `22.0 Hz`
  - PEQ Bands: `2`
- **AES67 Transport:** `239.69.10.1:5004`, `96000 Hz`, `L24`, `1.00 ms ptime`, `3.0 ms` link offset
- Since `v6.0.0` the config is **format 2** (output buses; first start migrates `config.json` and keeps `config.json.v1.bak`) and calibration state lives in a new `calibration.json`. Confirm these DBA values survived the migration on the Master.

---

## Last Hardware Verification (`v4.0.18`)

- **Confidence Test (2026-12-17 14:58:04):** `verdict=WARN` (expected: ODROID-C2 uses software PTP), `SLAVE_LOCKED`, `slave_offset_ns=-3688.0`, `avg_rtt_ms=8.517`, `jitter_ms=0.421`, `loss_pct=0.0%`.
- **Master:** `AES67 TX started`, `PUT /api/dba/profile -> 200 OK`, steady 10 s heartbeats, CamillaDSP `4.1.3` + Qobuz gapless playback with zero errors after DBA Apply.
- **Slave:** non-AES67 renderers stopped, receiving `96 kHz, 24-bit, 2 ch`, **0 underruns, 0 overruns, 0 XRUNs, 0 errors**.

---

## Release History (`v4.0.9` – `v6.4.0`)

**v4.x (DBA bring-up and hardening)**
- `v4.0.9`–`v4.0.11`: SBC system/RAM/ALSA log headers, dynamic `eth0`/`end0` selection and IPv4 curl downloads in install scripts, auto-resolved wired PTP interface.
- `v4.0.12`: `ptp4l` `step_threshold` on `slave_dba`.
- `v4.0.13`: stop non-AES67 renderers in `slave_dba` mode.
- `v4.0.14`: CamillaDSP `Flat` dither and no unused `rate_adjust` in the Rear DBA pipeline; resampler UI clarified.
- `v4.0.15`: 10 s Master–Slave heartbeat; `SCHED_FIFO/60` for AES67 `aplay`.
- `v4.0.16`: fix `NaN` PEQ display; persistent **Currently Loaded Sweeps** readout.
- `v4.0.17`: OS memory optimizations (Wi-Fi/BT off, `zram`, `gpu_mem=16`) and **Minimal Slave Runtime Mode**.
- `v4.0.18`: auto-start Master DBA AES67 TX on boot; quiet 10 s Slave heartbeat.
- `v4.0.19`: cache PTP capabilities on the 10 s heartbeat (fixes the old cosmetic `PTP probe (end0)` log line); Ruff/ShellCheck fixes.
- `v4.0.20`: IPv4 curl with connect-timeout and 180 s timeout for release binary updates.
- `v4.0.21`–`v4.0.22`: auto-apply DBA filters when the pair is ready; Slave status pill green/red.
- `v4.0.23`: Home Assistant REST API push for Master and Slave (see `docs/HOME_ASSISTANT_API_GUIDE.md`).
- `v4.0.24`: preserve `node_role` on system save, persist REW sweeps, log role transitions.
- `v4.0.25`: auto-adjust DBA delay for active Front FIR latency; harden git fetch.
- `v4.0.26`: disable USB autosuspend, harden Slave auto-resync and atomic config writes.
- `v4.0.27`: `dba.rear_delay_ms` limit raised to 600 ms (FIR latency compensation).
- `v4.0.28`: DBA Rear Sub curve, relative ± dB axis, passband-accurate prediction.
- `v4.0.29`: slim `dba-slave` release profile; Audio Output exposed on the Slave GUI.

**v5.x**
- `v5.0.0`: Analog Line / S/PDIF input with bypass or DSP, AES67 TX forwarding, priority lock, IR learning.
- `v5.0.1`: preserve the active-input CamillaDSP pipeline; no S/PDIF option on analog-only devices.
- `v5.0.2`: slim `aes67-bridge` install and release profile.
- Room EQ is also disabled in the `dba_slave` profile; master-side slave trim documented.

**v6.x (new web interface)**
- `v6.0.0`: new interface — **Listen / Configure / Calibrate / Maintain**, one Apply bar (`POST /api/v2/apply`), Ctrl K settings search, calibration plan, DBA wizard, Room EQ wizard, test signals, temporary-settings ledger with **Restore now**, rear-delay budget, Qobuz now-playing metadata. Classic UI stays at `/classic/` (safety fixes only, to be removed later). Rollback: install `v5.0.2` from Updates. See `docs/RELEASE_NOTES_v6.0.0.md`.
- `v6.0.1`: calibration procedure docs published (links were 404); OS hard volume limit notice (`HYDRA_HARD_MAX_VOLUME`) in the new UI. See `docs/RELEASE_NOTES_v6.0.1.md`.

**v6.1 – v6.4 (v2 UI becomes the only UI; multichannel)**
- `v6.1.0` / `v6.1.1`: AES67 TX dither fix and click-drift rate matching (never on PTP-synced nodes, CPU guard), signal-flow page rework (settings panel below the flow, stream-lock text, DBA/PTP status banner). Notes: `docs/RELEASE_NOTES_v6.1.*.md`.
- `v6.2.0`: v2 reaches classic parity (input controls, DBA actions, Room EQ preview chart, USB safety banner, update notices); Master's DBA banner shows slave connected/in sync; non-blocking release install (the Slave web server froze ~4.5 min during install before).
- `v6.3.0`: **classic UI removed**. `/` and `/classic/*` redirect (308) to `/v2/`. Only `frontend/v2` exists.
- `v6.4.0`: (a) AES67 silence detection: ERROR log when peak < -96 dBFS for 10 s (Master TX while playing) / 30 s (Slave RX), repeats every 300 s, INFO on recovery. (b) **Multichannel**: 2 inputs, up to 4 output buses, routing grid, local (`channel_offset` pairs) or AES67 per bus, per-bus trim/delay/polarity/mute, clock source `follow_active`/`input_a`/`input_b`; default GUI stays 1-in/1-out until `multichannel.enabled`. (c) **Active crossover** per bus (roles tweeter/midrange/woofer/subwoofer, LR 2-8 / Butterworth 1-8) with **tweeter protection**: joining a crossover forces mute; a tweeter needs an enabled HPF >= 500 Hz or its bus is dropped from the mixer; other crossover buses need some crossover filter; multichannel cannot be switched off while crossover roles exist (422); test signals with a crossover must go through CamillaDSP (409 otherwise) and log their routing, the test-signal UI shows a routing warning table. Design: `docs/MULTICHANNEL.md`, `docs/Hydra_Sound_Multichannel_Enhancement_Architecture.md`, `docs/RELEASE_NOTES_v6.4.0.md`.

---

## Log Findings (v6.1.1 logs, before the v6.4.0 update)

- Master clean (no real XRUNs). Slave audio clean after restart (only ~3 min of data).
- Qobuz waits 10 s when the next track has a different rate (`drain deadline hit`), not fixed.
- Slave idle uvicorn CPU ~117%, not investigated.
- Unconfirmed whether the Slave applies the rear DBA filters (showed CamillaDSP not running / bit-perfect bypass). Check **Maintain -> Logs & health -> Active DSP** inspector.

---

## Code Health (checked 2026-12-20 on `main` @ `2ddc468`)

- `ruff check backend/app backend/tests` (pinned `0.16.9`): clean. ShellCheck on `scripts/` and `tools/ui_e2e/smoke.sh`: clean.
- `PYTHONPATH=backend CAMILLADSP_BIN=/path/to/camilladsp pytest backend/tests`: 3130 passed, 2 skipped. CI downloads CamillaDSP 4.1.3 and sets `CAMILLADSP_BIN`.
- `tools/ui_e2e/smoke.sh`: runs in CI on all 3 profiles (full 14 pages, dba_slave 9, aes67_bridge 10) plus `parity.mjs`, `multichannel.mjs`, `crossover.mjs` on the full profile.
- `ruff format` is not enforced; unformatted code on `main` is fine.
