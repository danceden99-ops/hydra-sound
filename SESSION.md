# Hydra Sound — Current Session State

**Updated:** 2026-12-25  
**Latest Release Tag:** `v7.2.0`  
**Master has a Scarlett 16i16 (4th Gen)**, plus a Scarlett Solo (3rd Gen) cabled to it for the latency test only. `v7.0.1` is installed; its Latency Test measured Standard 71.7 ms, Low 40.6 ms, Lowest 22.7 ms (line in to line out, 48 kHz, 2026-12-24). Next steps: [HANDOFF.md](HANDOFF.md).

---

**v7.3 (pushed as `bc64567` 2026-12-25, not tagged, not on hardware):** mono and speaker EQ per output, low-cut mute, fixed movie level while the line input plays, mute and fade-in at every input / profile change. Tests: `backend/tests/test_v73.py`, `tools/ui_e2e/speaker.mjs`.

**v7.5 (pushed 2026-12-25, not tagged, not on hardware): two 16i16s over ADAT**, see `docs/TWO-16I16.md`. Equipment-room monitor: `backend/app/audio/equipment.py`; ADAT input with LFE: `audio/interfaces.py` catalog and `audio/multichannel.py` (`lfe_channel`); tests `test_equipment_monitor.py`, `test_adat_lfe.py`.

**v7.4 (built 2026-12-25, not on hardware): Standard and Lite install profiles**, see `docs/BUILDS.md`. Rules: `backend/app/features.py`; tests: `backend/tests/test_profiles_standard_lite.py`. Lite memory (370 MB idle) is still an estimate.

**In v7.2.0: the program log is always kept in memory; "Keep the log on disk" is the optional file** (`app/system/logger.py`, `system.logging_enabled`).

**In v7.2.0: followers report their audio output and Ready / Error** (Cluster page and Leader log; `app/network/output_status.py`).

**In v7.2.0: Home Assistant profile sensor, profile-switching examples in the guide, health sensor fix.**

**In v7.2.0: network remote buttons `/api/remote/<action>` and `docs/SOFABATON.md`.**

**In v7.2.0: latency section in the downloaded log.**

Maintain -> Confidence Tests (v7.2.0, 2026-12-25): AES67 network loop and ADAT loop between Leader and a Follower (30 s / 5 min / 1 h). Code: `backend/app/system/confidence.py`. Both units need the release. The ADAT loop has not run on hardware (the follower has no second 16i16).

**ADAT loopback PASSED (2026-12-25):** 10 h on the Master's 16i16, 24 bit / 96 kHz S/MUX, 4 channels, spare 35 ft Toslink (same brand and length as in the wall): 0 wrong samples, jumps, signal losses or USB/Pi errors; loop adds 15 samples (0.16 ms). Script: `scripts/adat_loopback_test.py`. In the wall: 1 coax and 2 Toslink (one Toslink idle, not yet proven: move the 6i6 to nanoDIGI link onto it before buying the second 16i16).

**v7.1.0 (Audio Setup page) is released** (tagged by the user). It shows and saves layouts only. Not yet seen on the Pi.

---

## Hardware & Network Topology

| Role | Board / OS | IP / Hostname | Wired Interface & PTP | Audio Device |
| :--- | :--- | :--- | :--- | :--- |
| **Master / Leader** | Raspberry Pi 5 Model B Rev 1.0 (8 GB RAM, kernel `6.18.65+rpt-rpi-2712`) | `192.168.121.158:8000` (`hydrasound-master`) | `eth0` — Hardware PTP (`/dev/ptp0`, `eee_disabled=True`) | `hw:1,0` (SMSL USB Audio) |
| **Rear DBA Slave / Follower** | Hardkernel ODROID-C2 (2 GB RAM, kernel `6.18.65-current-meson64`) | `192.168.121.112:8000` (`hydrasound-odroid`) | `end0` — Software PTP (`no PHC`, `eee_disabled=True`) | `hw:2,0` (SMSL USB Audio) |
| **EQ Closet Follower** | Raspberry Pi 4 Model B Rev 1.1 (4 GB RAM, kernel `6.18.65+rpt-rpi-v8`) | `192.168.121.188:8000` (`hydrasound-eq-closet`) | `eth0` — Wired GigE (SW PTP) | `hw:4,0` (**Focusrite Scarlett 6i6 2nd Gen USB**) |
| **Home Theater AVR** | **Yamaha RX-A3060** | `192.168.121.199` | Wired LAN | `Pattern_2` active, Lip Sync `Auto` / `90 ms` |

- **Switches:** `[pfSense / Proxmox / Wi-Fi APs] ⇄ [Netgear GS305E (boundary, IGMP Snooping)] ⇄ [Pi 4 Front Subs + TP-Link TL-SG108 (HT room)] ⇄ [Pi 5 Master + ODROID-C2 Rear DBA]`. Keep GS305E on the boundary (documented in local `docs/AES67_router_switch_configuration.md`).
- **Focusrite lineup:** Scarlett Solo (3rd Gen), Scarlett 6i6 (2nd Gen), Scarlett **16i16 (4th Gen)** (requires `fcp-server`).
- **Measured RAM (Pi 5 Master, all sources except Google Cast, idle):** `537 MiB` total used (`squeezelite` `164.5 MB` with `-d all debug`, `uvicorn` `102.9 MB`, `pibuz` `24.3 MB`, `go-librespot` `23.3 MB`, `shairport-sync` `17.7 MB`, `gmediarender` `13.1 MB`, `bluealsa` + `bluealsa-aplay` `9.5 MB`, `avahi` `5.6 MB`, `ptp4l` + `phc2sys` `4.0 MB`). ODROID-C2 steady at `~20%` RAM across a 2-hour endurance test.

---

## DBA rear delay (fixed in v6.8.23, confirmed on hardware)
Until v6.8.22 the rear sub played about 520 ms after the fronts (REW and logs agree). v6.8.23: the Master copies audio to AES67 when it is handed to the DAC (`scripts/native/pcm_hydratee.c`, built on the box by `app/audio/native.py`) and sends RTCP sender reports with the front DAC play time; the rear runs `rear_engine.py` (own process, DAC kept open, about 32 ms queued, locked to the front DAC). Both fall back to the old path and log why. `HYDRA_DISABLE_FAST_TEE=1` / `HYDRA_REAR_ENGINE=0` switch them off.

- DBA tuned 2026-12-24 at the main listening position (REW): rear delay 15.08 ms, trim +3.0 dB, polarity inverted, DO100 volume 100%. PEQ unchanged.
- Rear jumps over 1 ms: PTP is fine; the ODROID reads its own DAC position 3-8 ms late at times. v6.8.25 only covered short bursts; they last for seconds. v6.8.27 fits the clock over minutes (`ClockLine`). Simulated only: confirm `jumps 0`, `late 0` and `queue 32 ms` in a long ODROID run.
- The older receiver (`netaudio.py`) never gets a PTP lock flag, so it does not time playback by PTP. Regular AES67 subs should use **Subwoofer receiver** (`renderers.aes67.sub_receiver`) instead.
- Front FIR with DBA (v6.8.26): the rear copy already contains the FIR, so its latency is no longer added. A delay saved by v6.8.25 or older is corrected once at start (`drop_front_fir_compensation`); `front_extra_latency_ms` stays 0.
- v6.8.26: a receiver stall of about 16 ms made CamillaDSP pad half a block with silence, after which the rear played 5.3 ms late until a restart (since v6.8.23, not logged). The engine now writes whole blocks only and corrects any leftover (`lined up again` in the log).
- DBA with Multichannel (v6.8.26): `multichannel.dba_tap_active` adds a hidden pair for the rear (input before the crossover, bass bus PEQ, master volume). Needs the outputs at the DBA link rate and the hydratee plugin. Simulated only.
- Plan: replace the nanoDIGI with the 16i16 (Multichannel, 14 channels, 96 kHz): line outputs 1-4 tweeters and woofers, headphone output SVS subs, one S/PDIF pair (optical) HSU subs in the closet, rear DBA over AES67. Coax and optical S/PDIF are one pair, not two. Tune the DBA again afterwards.
- v6.8.25, not yet run on hardware: the low-delay receiver for regular AES67 subs, and the same fast feed for the Multichannel AES67 outputs (`hydratee` with `slave_channels` and one socket per bus; falls back to ALSA `multi` + loopback).
- v6.8.25 delay optimizer (`app/audio/dba_optimizer.py`, `/api/dba/optimize`, DBA wizard step 5): adds the rear sweep to the front sweeps in software and scores 1/6-octave unevenness (22-55 Hz) plus late bass (0.1-0.25 s and 0.25-0.6 s). On the 2026-12-24 sweeps it predicts all four DBA-on sweeps within 0.5 dB and recommends 13.25 ms, +1.5 dB (11.25-15.75 ms about as good); the 15.08 ms, +3 dB in use scores practically the same.
- Room: 26 ft (7.92 m) long between cinder-block walls; 13 ft wide in front, 14.5 ft at the back, with one thin drywall side wall.

---

## Recent Release History (`v6.5.0` – `v7.0.1`)

- **`v6.5.0` – `v6.5.3`:** DBA wizard skip-measure & stored sweeps, feet/meters setting, Master `phc2sys -O 37`, DBA/PTP diagnostics log block, DBA tee sink (`dba_tee`), volume safety fixes.
- **`v6.6.0`:** DSP profiles (`Music` / `Home Theater`) with per-profile CamillaDSP `latency_mode` (`standard` / `low` / `lowest`).
- **`v6.7.0`:** Focusrite Scarlett (2nd/3rd/4th Gen) detection, clock/sync controls, `update_scarlett2.sh`, `update_fcp.sh`.
- **`v6.8.0` – `v6.8.2`:** Multi-unit LAN Leader/Follower **Cluster Manager** (`cluster.py`, `cluster.js`), renamed `Network & sync` → `Network & DBA`, `Node role` → `DBA role`, fixed `api.js` `del()`.
- **`v6.8.3`:** `libssl-dev` fix in `update_scarlett2.sh`; silenced `httpx`/`httpcore` `INFO` noise and unchanged 30 s DBA sync logs; renamed `Update` → `Update app`.
- **`v6.8.4`:** Focusrite hardware snapshots (`save`/`load`/`delete`), `update_pibuz.sh` fix (prebuilt ARM64 + `/tags` + `rustup`), `update_bluealsa.sh` D-Bus/storage fix.
- **`v6.8.5` (`cc026cd`):** Full **Focusrite graphical console** (5 tabs: Overview & Presets, interactive SVG Routing Patchbay, Mixer Matrix with stereo-link, I/O Channel Strips, live Level Meters) with explicit **Solo 3rd Gen**, **6i6 2nd Gen**, and **16i16 4th Gen** profiles; snapshot Download/Upload JSON; **Scan devices & capabilities** button in `output.js`; USB/Focusrite log headers; 60 s Cluster Manager update timeout.
- **`v6.8.6` (`2b7e234`):** Clickable follower `ip:port` links in Cluster Manager; discrete IR commands (inputs & profiles, `Profile: Custom`); local offline `/help/<doc>.md` viewer for calibration docs + `docs/` copied in `install.sh`; Title Case section names; single consolidated **`Network name`** (`network.hostname`).
- **`v6.8.7` (`e0a9d29`):** Restored **`Mute (toggle)`** IR command; strictly **read-only AVR Calibration Helper** (Yamaha `RX-A / RX-V` + Denon/Marantz) inside **Calibrate → Calibration Plan** with live-verified Yamaha **`Pattern_Sel`** detection, `Lipsync` + `Mode` reading, Before/After table, clipping warnings, and friendly error handling.
- **`v6.8.8` – `v6.8.13`:** front delay budget, peak/CPU health, FCP wording, slave local volume and max-trim ceiling, gain-staging and CamillaDSP logging.
- **`v6.8.14` – `v6.8.18`:** private CPU reader, AES67 startup drain and slave drift matching, tweeter series cap helper, FCP install fixes, REW Web Services API.
- **`v6.8.19`:** 16i16 4th Gen routing (outputs, mixer inputs, monitor group sources), `S/PDIF` sources accepted, Direct Monitor at -12 dB on Mix A/B only, one log line per preset/snapshot load. Tested against a simulated 16i16 only.
- **`v6.8.20`:** 16i16 clock source control name, output volume/mute strips, REW API import (Base64 arrays), AES67/VBAN startup drain no longer trims below target, test and lint fixes. Routing and parsing checked against the real 16i16 control dump, REW import against real REW data; not yet run on the Master.
- **`v6.8.21`:** 6i6 2nd Gen output strips and dB scale; 16i16 Direct Monitor uses the hard-wired analogue mixer inputs (19/20); locked controls read-only; no preset button highlighted; mixer ports can be hidden; Multichannel setup warnings. Not yet tried on hardware.
- **`v6.8.22`:** rear DBA settings (and the slave trim limit) now reach the running CamillaDSP; rear delay, Master tee timing, dropout and test-run log lines; `Mark log` button; repeated XRUN health lines summed; DBA wizard step 1 shows the rear checks more clearly. Run on Master and rear node.
- **`v6.8.23`:** low-delay DBA rear receiver locked to the front DAC, fast Master tee, RTCP play-time reports, automatic fallback; unchanged rear settings no longer rewritten every 30 s. Confirmed on Master and rear node with REW.
- **`v6.8.24`:** rear timing log shows the measured PTP clock offset (the old "PTP is not locked" text was a bug) and, for jumps, their size, timing noise per side and system clock rate.
- **`v6.8.25`:** AES67 subwoofer receiver mode, Multichannel AES67 outputs on the fast feed (no loopback, no reboot), rear jumps from late DAC readings refused, DBA delay optimizer. Tests, UI smoke and simulation only.
- **`v6.8.26`:** DBA together with Multichannel and a crossover; front FIR no longer counted twice in the rear delay; rear 5.3 ms offset after a stall fixed; an unplugged interface no longer switches the fast feed off. Tests, UI smoke and simulation only.
- **`v6.8.27`:** FIR on several Multichannel outputs; outputs line up to the FIR latency measured in the file (was taps / 2, wrong for mixed-phase FIRs: 341 instead of 85 ms); the rear feed runs the bass reference output's FIR. Checked with the real CamillaDSP, not yet on hardware. Rear receiver after the first hour on the ODROID with v6.8.25 (log 2026-12-24): block size goes back down after dropouts, one sender stall no longer makes the rear play late, clock lines are fitted over minutes so the 3-5 ms false DAC positions the ODROID reports for seconds no longer cause jumps. Max-volume audit: no stream starts above the limit (CamillaDSP ignores it for the first 0.1 s), hardware volume is not used with DBA or Multichannel, 0 dB confirmation is per Multichannel device, equal headroom on all buses.
- **`v6.8.28`:** the maximum volume can be raised to 100% again: a settings request with only `max_volume` was read as a mode change and capped at 70%. Volume handlers must only compare fields in `model_fields_set`.
- **`v6.8.29`:** the line input opens many-channel interfaces (16i16: 18/14/10 channels by rate) and takes inputs 1 and 2; `scripts/latency_test.py` measures line-in to line-out delay with a second interface; CPU reading no longer shows a false 100%; health snapshot lines are logged as INFO.
- **`v7.0.0`:** interfaces as data (`app/audio/interfaces.py`: jacks, channels, routing; base for saved layouts in v7.1). Plain stereo on a many-channel interface runs as one hidden bus (`multichannel.as_stereo_output`; `multichannel_config()` returns it, the user's Multichannel setting stays off). Interfaces are set up when newly chosen, never when they pass an input straight to an analog output (the closet 6i6). Line input: `/api/v2/line-input`, `input_port`, S/PDIF clock followed and restored (`interface_clock.json`). Latency test: `app/system/latency_run.py`; settings are kept in `latency_test_restore.json` until they are back. Focusrite panel only behind Expert.
- **`v7.0.1`:** the line input was silent with software volume (since 2026-11-26): CamillaDSP's main volume was started muted and never released; only Aux1 may start muted. Latency test runs at 48 kHz, says which cable or knob to check and logs why it failed. Finding on the Pi 5: with a Scarlett Solo and a 16i16 (96 kHz) running at once, every second USB packet of the 16i16 is lost; alone, or at 48 kHz, it is fine. It also stays silent for about 2 s after a rate change. Measured on the 16i16 with v7.0.1's engine settings (2026-12-24): Standard about 72 ms, Low 39 ms, Lowest 23 ms line in to line out. The health check now reports a line input that delivers too few samples.

---

## Local Gitignored Docs Created / Updated (`docs/`)

- `docs/Hydra Sound Latency System Requirements and Specs.md` & `.docx` (`v6.8.5+`, 4 embedded GUI screenshots, RX-A3060 `Pattern_2` distance/lip-sync tables, Section 7.1 YPAO/Audyssey read-only AVR sweep workflow)
- `docs/AES67_router_switch_configuration.md` (renamed from `aes67_pfsense_configuration.md`, added Section 5 Netgear GS305E boundary switch settings)
- `docs/Hydra Sound Memory Utilization Summary.md`
- `docs/Hydra Sound Multichannel Enhancement Architecture.md`
- `docs/screenshots/` (4 rendered v6.8.5 GUI PNGs)
- `docs/scarlett_16i16_4th_gen_user_guide_v1.1_en.pdf`
- `docs/http___192.168.121.199_Setup_.htm`
