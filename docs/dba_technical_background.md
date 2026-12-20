# Hydra Sound — Double Bass Array (DBA) Technical Background

This document summarizes the acoustic physics and DSP timing principles behind Hydra Sound's Rear DBA implementation.

---

## 1. How a DBA Works (Plane-Wave Absorption)
In a conventional room, bass from the front speakers/subs travels to the rear wall, reflects back, and bounces between front and rear walls—creating **longitudinal standing waves** (`f1 = c / (2L)`, `f2 = 2*f1`, `f3 = 3*f1`) with large SPL peaks, deep cancellation nulls, and long decay tails.

A **Double Bass Array (DBA)** turns the rear wall into an active acoustic absorber:
1. The front wave travels past the listening area once (you hear the clean **first-arrival** bass).
2. At the exact moment the front wave reaches the rear wall (`t_transit_ms = room_length_m / 343.0 * 1000`), the Rear DBA sub(s) fire **180° out of phase (`Invert Polarity`)** and slightly attenuated (`absorption_trim_db`, typically `-2.5 dB`).
3. The rear wave cancels the rear-wall reflection before it can bounce back into the room, eliminating longitudinal standing waves and tightening bass decay across the seating area.

---

## 2. Effect on Modal vs. Non-Modal Frequencies

### Below the Planar Cutoff (`f < f_max_hz`)
- **At modal peaks (`f1`, `2*f1`, etc.):** Canceling the reflection pulls constructive standing-wave peaks down cleanly (`5–12+ dB`).
- **At modal nulls/dips:** Removing the out-of-phase reflection fills in destructive cancellation suckouts.
- **At non-modal frequencies:** You still hear the direct front wave normally, while the rear-wall bounce is absorbed. Steady-state SPL drops slightly (`~1–3 dB` due to less boundary reinforcement—easily shaped afterward by your Room EQ target curve), and Waterfall decay shortens for cleaner, tighter bass.
- **Over-damping risk:** If `absorption_trim_db` is set too high (louder than the arriving front wave), the rear sub over-cancels and radiates its own backward wave, which can thin out non-modal bass. Hydra Sound's REW analyzer targets **`-2.5 dB` below the front array** to avoid over-damping.

### Above the Planar Cutoff (`f > f_max_hz`)
- A rear array only acts as a flat **plane wave** up to the frequency where wavelength becomes comparable to the spacing between rear subs:
  `f_max_hz = 343.0 / (2 * max(dx, dy))`
- Above `f_max_hz`, the rear sub(s) no longer absorb uniformly across the room width and can create **uneven comb filtering (new peaks and dips)** at non-modal frequencies, especially off-axis.
- **1 Rear Sub (`dx = room_width`):** Planar cutoff is typically `~38–50 Hz`; Hydra Sound recommends keeping `lowpass_hz` conservative (`~50–80 Hz`) to avoid degrading upper-bass seats.
- **2 Rear Subs (`dx = room_width / 2`, at `1/4` and `3/4` width):** Halving `dx` **doubles `planar_cutoff_hz`** (e.g., `~75–80+ Hz`), letting the DBA cleanly absorb both `f1` and `2*f1` across the entire seating width.
- **Above `lowpass_hz`:** The Slave's Linkwitz-Riley LPF (`12/24/48 dB/oct`) rolls off the Rear DBA completely so Front Mains and Front Subs handle upper bass and midrange alone.

---

## 3. Hydra Sound Master/Slave Timing & FIR Compensation

Hydra Sound keeps the Rear DBA Slave locked to the Master via **PTP + AES67** (`SLAVE_LOCKED · AES67 RX`, CamillaDSP `enable_rate_adjust: False`, `subsample: True` delay).

The Rear DBA delay budget (`compute_rear_dba_delay_ms`) is:

```text
rear_delay_ms = (room_length_m / 343.0 * 1000)
              + front_extra_latency_ms
              - aes67_link_offset_ms
              - rear_dac_latency_ms
```

- **`front_extra_latency_ms` (`v4.0.25+`):** When linear-phase Room EQ FIR impulses are enabled on the Master, Hydra Sound automatically measures the FIR impulse peak latency and adds it to `rear_delay_ms` (supported up to `600 ms` in `v4.0.27+`), keeping the Fronts and Rear DBA time-aligned whether FIR is active or bypassed.
- **Calibration Order (`docs/dba_and_fir_calibration_procedure.md`):** Always calibrate DBA **first** (with Room EQ bypassed), then measure the post-DBA response at the MLP to generate DecayCore FIR filters, and finally load the FIR preset so Hydra Sound automatically compensates its latency.

---

## 4. Interpreting the Hydra Sound DBA Analysis Graph

The **Automated REW `.txt` Sweep Analyzer** plots three curves normalized to `0 dB` (your Front L+R passband mean) across `15–250 Hz`:

1. **Front L+R (Amber):** Your measured combined Left + Right + Front Subs response before DBA.
2. **DBA Rear (Green):** The Rear DBA Sub's output with `absorption_trim_db`, the `22 Hz` Subsonic HPF (when enabled), and the `24 dB/oct` Linkwitz-Riley LPF applied:
   - *Why it looks like a smooth bandpass arc (without `Rear DBA Raw` uploaded):* Electrically, a DBA does **not** send inverted modal EQ spikes. It sends a **flat, broadband, band-limited bass signal**—delayed by `t_transit` and inverted `180°`—so that cancellation of `f1` and `2*f1` happens **acoustically in the air** at the rear wall.
   - *With `Rear DBA Raw (.txt)` uploaded:* The Green curve shows your Rear DBA sub's **actual measured in-room response** (including its own room-boundary peaks/dips) shaped by the HPF, LPF, and trim.
3. **Predicted Active (Cyan):** The predicted **combined** room response (Front + Rear DBA active):
   - **Below `lowpass_hz`:** Smooths longitudinal modal peaks and fills dips around the `20 Hz – lowpass_hz` bass passband baseline (preserving your front subs' physical shelf level minus `~1.5 dB` of boundary-gain reduction).
   - **Above `lowpass_hz`:** Because the Rear DBA LPF rolls off the rear sub above `lowpass_hz`, the Cyan line tracks directly on top of the Amber line—confirming upper-bass frequencies are untouched by the DBA.

