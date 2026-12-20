# Hydra Sound — Current Session State

**Updated:** 2026-12-20  
**Latest Release Tag:** `v6.0.1` (`3086b6b`)  
**Latest `main` Commit:** `f72bdce` (`Merge pull request #16 … docs/readme-room-eq-heading`; docs-only after `v6.0.1`)

> **Hardware status below was last verified on a real Master/Slave pair on `v4.0.18` (2026-12-17).**
> Everything since (`v4.0.19` – `v6.0.1`) has been through CI (Ruff, ShellCheck, 3060 unit tests, headless-browser UI smoke test) but is **not yet confirmed on the real boxes**. `v6.0.0`'s own release notes say the new interface was not tested on a Pi with a rear DBA node, REW and a real FIR. Treat first contact with v6 on the hardware as a verification step.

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

## Release History (`v4.0.9` – `v6.0.1`)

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

---

## Code Health (checked 2026-12-20 on `main` @ `f72bdce`)

- `ruff check backend/app backend/tests` (pinned `0.16.9`): clean. ShellCheck on `scripts/`: clean.
- `pytest backend/tests`: 3060 passed, 2 skipped.
- One Pydantic 2.11 deprecation warning (`payload.model_fields` on an instance in `update_volume_config`); fixed in PR #17 (`type(payload).model_fields`).
- The headless-Chrome UI smoke test (`tools/ui_e2e/smoke.sh`) runs in CI only.
