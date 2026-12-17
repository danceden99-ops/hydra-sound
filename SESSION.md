# Hydra Sound — Current Session State

**Updated:** 2026-12-17  
**Latest Release Tag:** `v4.0.18` (`8c5b3f3`)  
**Latest `main` Commit:** `d431642` (`docs: update README for v4.0.18 baseline and ODROID-C2 IPv6 setup`)

---

## Hardware & Network Topology

| Role | Board / OS | IP / Hostname | Wired Interface & PTP | Audio Device | RAM Usage (v4.0.18) |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Master** | Raspberry Pi 5 Model B Rev 1.0 (Debian 13 Trixie, kernel `6.18.65+rpt-rpi-2712`) | `192.168.121.158:8000` | `eth0` — Hardware PTP (`/dev/ptp0`, `eee_disabled=True`) | `hw:1,0` (SMSL USB Audio) | `8062 MB` total, `7522 MB` avail (`7%` used) |
| **Slave (DBA)** | Hardkernel ODROID-C2 (Armbian 26.11.3 resolute / Debian 13, kernel `6.18.65-current-meson64`) | `192.168.121.112:8000` (`hydrasound-odroid.local`) | `end0` — Software PTP (`no PHC`, `eee_disabled=True`, `step_threshold` enabled) | `hw:2,0` (SMSL USB Audio) | `1918 MB` total, `1589 MB` avail (`17%` used) |

---

## Active DBA Configuration & Room Profile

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

---

## Verification Status (`v4.0.18`)

- **Confidence Test (`14:58:04`):** `verdict=WARN` (expected because ODROID-C2 uses software PTP), `SLAVE_LOCKED`, `slave_offset_ns=-3688.0`, `avg_rtt_ms=8.517`, `jitter_ms=0.421`, `loss_pct=0.0%`.
- **Master (`hydrasound(160).log`):** `AES67 TX started`, `PUT /api/dba/profile -> 200 OK`, continuous 10s `?heartbeat=true -> 200 OK`, CamillaDSP `4.1.3` + Qobuz gapless playback running cleanly with zero errors after DBA Apply.
- **Slave (`hydrasound(161).log`):** Non-AES67 renderers stopped, receiving `96 kHz, 24-bit, 2 ch` from `192.168.121.158`, **0 underruns, 0 overruns, 0 XRUNs, 0 errors**.

---

## Recent Releases Summary (`v4.0.9` – `v4.0.18`)

- `v4.0.9`–`v4.0.11`: SBC system/RAM/ALSA log headers, dynamic `eth0`/`end0` interface selection & IPv4 curl downloads in install scripts, auto-resolved wired PTP interface.
- `v4.0.12`: `ptp4l` `step_threshold` enabled on `slave_dba` to snap large initial offsets.
- `v4.0.13`: Stop non-AES67 renderers in `slave_dba` mode (AES67 receiver only).
- `v4.0.14`: CamillaDSP `Flat` dither + disable unused `rate_adjust` in Rear DBA pipeline; clarify resampler UI (`alsa_cdsp` uses `Synchronous` FFT; GUI profile applies to Loopback/USB Bridge).
- `v4.0.15`: 10s Master–Slave health heartbeat & `SCHED_FIFO/60` real-time priority for AES67 `aplay`.
- `v4.0.16`: Fix `NaN` PEQ display and add persistent **Currently Loaded Sweeps** readout.
- `v4.0.17`: OS memory optimizations (Wi-Fi/BT disable, `zram`, `gpu_mem=16`) and **Minimal Slave Runtime Mode**.
- `v4.0.18`: Auto-start Master DBA AES67 TX on boot and quiet 10s Slave heartbeat.
