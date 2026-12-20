# Hydra Sound — Multichannel Enhancement Architecture (2 Stereo In / 4 Stereo Out)

**Status:** Implemented in `v6.4.0`, with the decisions below. Not yet verified on multichannel hardware. How to use it: [MULTICHANNEL.md](MULTICHANNEL.md).  
**Baseline:** `v5.0.0` (`6f08541`)  
**Date:** 2026-12-19 (design), 2026-12-20 (implemented)

> **Decisions taken when implementing (v6.4.0):**
> - **One input at a time.** Input A = the streaming sources, Input B = the Line / S/PDIF / USB / Dante input; the existing stream lock decides which plays, and the routing grid decides which buses it feeds. Two inputs playing to different buses at the same time is not implemented.
> - **Outputs:** up to 4 stereo buses, each either a channel pair on one multichannel device (first target: **RME Digiface USB** in class-compliant mode) or a stereo **AES67** stream to a remote Hydra node (per bus).
> - **Clock source:** `follow_active` (outputs run at the playing input's rate), or `input_a` / `input_b` (fixed rate; the other input is resampled). AES67 buses require a fixed rate.
> - **Config:** Phase 1 reused v6's output-bus schema (`outputs`, config format 2) and added `multichannel` plus per-bus routing fields. Existing files are unchanged and multichannel is off by default.
> - The GUI section below refers to the v2 interface (`frontend/v2`); the classic interface was removed in v6.3.0.

---

## 1. Goal & Scope

Expand Hydra Sound in a future release to support:
- **2 Stereo Inputs** (4 input channels total) — e.g., streaming renderer, analog line-in, S/PDIF digital input, USB/Dante AVIO.
- **4 Stereo Outputs** (8 output channels total) — e.g., Main Speakers, DBA / Subwoofers, Secondary Zones.
- **Routing Matrix (`2×4` stereo / `4×8` channel)** allowing the user to route any input to any output bus.
- **Per-Output Room EQ / Processing** so each stereo output bus can run its own EQ preset, delay, polarity, gain, or DBA filter chain.

---

## 2. Key Design Assumptions & Constraints

These constraints dramatically simplify both the software architecture and Raspberry Pi 5 CPU requirements:

1. **FIR Convolution Limited to One Stereo Output:**
   - Only one stereo output bus (typically the Main Speakers) runs heavy linear-phase FIR convolution (e.g., 65,536 taps @ 96 kHz).
   - The remaining 3 stereo output buses (6 channels) run lightweight processing such as standard IIR/Biquad Room EQ, DBA filters (delay, LPF/HPF, polarity, absorption trim), gain/mute, and dither.
2. **Single Clock Domain Across Outputs:**
   - All outputs share one clock reference, synced to either the **user-selected input** or the **currently active input** of the two inputs.
   - Multi-output hardware is assumed to be a single multi-channel interface/DAC (e.g., 8-channel USB DAC/interface or HAT) **or** distributed via **AES67 + IEEE 1588v2 PTP** to remote Hydra nodes (extending the existing Master + Rear DBA Slave pattern).
   - Independent unsynchronized USB DAC crystals inside one CamillaDSP instance are **not** the primary target; if needed in the future, they require either per-DAC CamillaDSP instances with async resampling or PTP-synced AES67 nodes.
3. **Preserve Bit-Perfect / Bypass Principles:**
   - When DSP is not required for a single-output path, Dynamic Bypass remains the baseline behavior.

---

## 3. Current Codebase Readiness (`v5.0.0`)

### What Already Fits Cleanly
- **CamillaDSP 4.x Engine:** Natively supports arbitrary multi-channel `mixers` matrices, multi-channel devices, and independent per-channel `filters` / `pipeline` stages (`0..7`).
- **Config Isolation:** `build_camilladsp_config()` and `build_camilladsp_bridge_config()` in `backend/app/audio/camilladsp.py` already centralize YAML generation.
- **EQ Preset Model:** `EQPreset` in `backend/app/config.py` already models per-channel biquads, delays, and FIR impulses and can be referenced per output bus.
- **Distributed Sync Precedent:** Existing AES67 TX + `linuxptp` + Master/Slave DBA architecture already provides a proven path when outputs live on separate SBCs/DACs.
- **Single-Owner Capture Relay:** The `v5.0.0` `_CaptureRelay` pattern in `backend/app/renderers/usb_input.py` shows how to safely own capture hardware without ALSA double-open conflicts.

### Current Single-Stereo Assumptions to Refactor
| Module | Current Assumption | Future Change Needed |
| :--- | :--- | :--- |
| `backend/app/config.py` | Single `AudioOutputConfig` (`device_id`), single `RoomEQConfig.active_preset_id` (`left`/`right`), single `USBInputConfig` | Add `inputs: list[InputSlotConfig]` (2 slots), `outputs: list[OutputBusConfig]` (4 stereo buses with per-bus `eq_preset_id` / role), and `matrix` routing map |
| `backend/app/audio/camilladsp.py` | Hardcoded `channels: 2` and `channels: [0, 1]`; no `mixers` block generation | Emit multi-channel `devices` (`4 in / 8 out`), a CamillaDSP `mixers` block for the `2×4` routing matrix, and per-bus filter/EQ/delay/FIR pipelines |
| `backend/app/orchestrator/manager.py` | Single `StreamInfo` and single lock owner (`active_source`) | Track active input slots (`input_a`, `input_b`), active clock master selection, and priority override behavior per slot |
| `backend/app/renderers/usb_input.py` | Single `USBInputRenderer` / `_CaptureRelay` instance | Generalize to support 2 configurable input slots (streaming + Line/S/PDIF/USB/Dante) |
| `frontend/index.html` & `frontend/app.js` | Single input card, single Room EQ switcher | Add `2×4` routing matrix grid UI, clock-source selector, and per-output Room EQ preset selector |

---

## 4. Raspberry Pi 5 CPU, RAM & I/O Feasibility

**Hardware:** Raspberry Pi 5 (4× Cortex-A76 @ 2.4 GHz, NEON SIMD, USB 3.0)

With FIR limited to **one stereo output** and **one clock domain**:

| Workload | Estimated Pi 5 CPU Impact | Assessment |
| :--- | :--- | :--- |
| **1× Stereo FIR** (e.g., 65,536 taps @ 96 kHz) | Same as current `v5.0.0` single-stereo load | Baseline (already proven on Pi 5) |
| **3× Stereo IIR Room EQ / DBA** (6 ch: biquads, delay, LPF/HPF, polarity, gain) | ~3–8% total | Trivial |
| **`4×8` Routing Matrix + Volume + Dither** | ~1–2% total | Negligible |
| **Resampling (`AsyncSinc` / `Synchronous`)** | ~2–8% (single clock domain avoids 4× concurrent async resamplers) | Comfortable |
| **RAM** | Tens of MB for `float64` buffers & 1 stereo 65k-tap FIR | Non-issue (2/4/8 GB Pi 5) |
| **USB Bandwidth** | 4 ch in + 8 ch out @ 96 kHz / 32-bit (< 5 MB/s) | Non-issue on USB 3.0 |

**Rule of Thumb:** If heavy FIR is later expanded to all 4 stereo outputs (8 channels @ 65k taps / 96 kHz), expect roughly **4×** the current single-stereo CamillaDSP `DSP` load percentage on the status bar. Keep total steady-state load well under the **50% yellow** / **80% red** health thresholds, and use the Pi 5 Active Cooler to avoid thermal throttling (82–85 °C).

---

## 5. Early High-Level Pipeline Design

```text
  [ Input A (Stereo, ch 0–1) ] ──┐
                                 ├─► CamillaDSP `mixers` ─► Output Bus 1 (ch 0–1): FIR + IIR / Main
  [ Input B (Stereo, ch 2–3) ] ──┘    (2×4 Routing Grid)  ├─► Output Bus 2 (ch 2–3): IIR / DBA (+ delay comp)
                                                          ├─► Output Bus 3 (ch 4–5): IIR / Zone (+ delay comp)
                                                          └─► Output Bus 4 (ch 6–7): IIR / Zone (+ delay comp)
                                                                      │
                                                                      ▼
                                                       8-ch DAC / Interface (or AES67 TX)
```

### Critical Implementation Details to Remember
1. **Automatic FIR Group-Delay Alignment:**
   - A 65,536-tap linear-phase FIR on Output Bus 1 introduces substantial fixed latency (e.g., ~`85 ms` at 96 kHz, matching Hydra's existing `front_extra_latency_ms` calculation).
   - Sibling outputs playing simultaneously (e.g., DBA or sub/auxiliary zones fed from the same input) must automatically receive matching `Delay` compensation so all outputs remain time-aligned.
2. **Clock Master Selection:**
   - Support two modes:
     - **Explicit:** User picks `Input A` or `Input B` as the clock master.
     - **Follow Active:** Automatically tracks whichever input is currently active.
3. **Volume & Safety Limits:**
   - Master volume, `HYDRA_HARD_MAX_VOLUME`, `dsp_headroom_db`, and USB speaker-protection mute should apply cleanly across all enabled output buses (with optional per-bus trim dB).
   - Headroom (`eq_headroom`) should be computed independently per output bus based on that bus's active EQ/FIR preset.
4. **Backward Compatibility:**
   - Existing `config.json` files (1 input / 1 stereo output) should auto-migrate cleanly into `Bus 1` with zero behavior change for single-stereo users.

---

## 6. Candidate Hardware & Linux Driver Support

Both candidate USB audio interfaces have strong native Linux kernel support on the Pi 5's **`6.18.x`** kernel:

| Interface | Linux Driver & Min Kernel | I/O Channels | Fit for 2 Stereo In / 4 Stereo Out | Setup Notes & Caveats |
| :--- | :--- | :--- | :--- | :--- |
| **RME Digiface USB** | Native `snd-usb-audio` + ALSA controls (**kernel 6.12+**) | **32 in / 34 out** (4× optical ADAT/S/PDIF + stereo phones/line out) | **Excellent** — covers 2-in / 4-out with major headroom | Requires one-time flash to **Class-Compliant (CC) mode** using RME Firmware Update Tool on Windows/macOS. Exposes native ALSA controls for **clock source, input sync status, sample rate, and S/PDIF/ADAT format**. No TotalMix FX on Linux (CamillaDSP handles routing/EQ). Digital-only main I/O requires external optical S/PDIF or ADAT DACs/ADCs for analog gear. |
| **Focusrite Scarlett 6i6 (2nd Gen)** | Native `snd-usb-audio` + `scarlett2` mixer driver (**kernel 6.7+**) | **6 in / 6 out** (4 analog + 2 S/PDIF in; 4 analog line + 2 S/PDIF out) | **Partial** — **3 stereo outputs max** (headphone outs share internal mixer rather than adding a 4th independent bus) | Plug-and-play on kernel 6.7+. Controllable headless via `alsamixer` (or `alsa-scarlett-gui` on desktop). For 4 truly independent stereo output buses (8 ch out) on Focusrite, consider **Scarlett 18i8 / 18i20** instead. |

---

## 7. Suggested Implementation Phases (When Ready)

1. **Phase 1 — Config Schema & Migration:** Define `InputSlotConfig`, `OutputBusConfig`, and `MatrixConfig` alongside backward-compatible defaults/migration.
2. **Phase 2 — CamillaDSP Multi-Channel Generator:** Extend `build_camilladsp_config()` to emit `mixers`, multi-channel pipelines, per-bus `EQPreset` filters, per-bus headroom, and automatic FIR latency compensation on sibling buses.
3. **Phase 3 — Dual Input Orchestration & Clocking:** Generalize `StreamOrchestrator` and `USBInputRenderer` for 2 inputs, priority locking, and clock-source selection (`explicit` / `follow_active`).
4. **Phase 4 — Web GUI:** Add a `2×4` routing matrix grid, per-output Room EQ preset dropdowns, per-output trim/mute controls, and clock-source selection.
5. **Phase 5 — Verification:** Unit tests for generated CamillaDSP YAML (`mixers`, channel routing, delay alignment, headroom), followed by live Pi 5 DSP-load and latency/phase measurements.
