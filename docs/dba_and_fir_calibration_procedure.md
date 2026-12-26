# Hydra Sound — DBA & FIR Calibration Order of Operations

> **UI references are for the v6.8.5 interface** (Calibrate → Calibration plan · DBA wizard · Room EQ wizard · Test signals; Configure → Network & DBA · Cluster manager · Output & DSP). (The classic interface was removed in v6.3.0; **Network & sync** was renamed to **Network & DBA** in v6.8.2.)

When running both **Rear DBA** and **Front Room EQ (DecayCore FIR)** in Hydra Sound (`v6.8.5`, DBA latency compensation introduced in `v4.0.25+` / `v4.0.27`), **always calibrate DBA first, then measure with DBA active (and Room EQ bypassed) to generate your FIR `.wav` impulses.**

---

## Why DBA Must Come Before FIR

1. **DBA fixes room physics in the time domain:**
   DBA physically absorbs the rear-wall reflection, removing longitudinal modal ringing and spatial peaks/nulls *in the air*. Measuring without DBA causes DecayCore to waste filter power and headroom fighting room modes that DBA is about to eliminate.
2. **DecayCore needs the post-DBA bass response:**
   Once DBA is active, the `20–80 Hz` bass response and speaker-to-sub blend at the Main Listening Position (MLP) change significantly. Measuring **with DBA ON** lets DecayCore see the true post-DBA response and only correct what remains.
3. **FIR latency is compensated automatically (`v4.0.25+` / `v4.0.27`):**
   Even though you calibrate DBA with Room EQ bypassed, as soon as you load and enable your DecayCore FIR `.wav` files afterward, Hydra Sound automatically measures the FIR impulse peak latency (`front_extra_latency_ms`, up to `500 ms`), adds it to `rear_delay_ms` (supported up to `600 ms`), and pushes the updated delay to the Slave.

---

## Step-by-Step Calibration Sequence

### Phase 1 — Calibrate DBA (Room EQ = Bypassed)
1. Open **Calibrate → DBA wizard**. Step 3 (Prepare) bypasses **Room EQ** so measurements have zero FIR latency or pre-EQ, and keeps it bypassed for Phase 2. Hydra records what it changed and puts it back (Calibration plan → *Temporarily changed*).
   > **Tip:** with **Calibrate → REW Sweeps → Follow REW** on, Hydra checks REW's settings before you press Start, and each new sweep appears in the DBA Wizard by itself.
2. Capture your bass sweeps (`15–250 Hz`) in REW:
   - **Front Left + Front Subs**
   - **Front Right + Front Subs**
   - **Rear DBA Raw** (all rear subs active together if running 2 or 4 rear subs)
3. Run the analyzer (**DBA wizard step 5, Analyze**) and complete **Live Nulling** (step 6, `0.1 ms` delay / `0.5 dB` trim) following `docs/dba_live_nulling_procedure.md`.
4. Confirm with a **`Front + Rear DBA Active`** verification sweep that longitudinal modes (`f1`, and `2*f1` with 2 rear subs) and Waterfall decay are tightened.

### Phase 1b — Tune all subwoofers together, with the main speakers (Full build with a Scarlett 16i16)
**Calibrate → Subwoofer Tuning** measures every subwoofer itself, the rear DBA sub included, and finds their delays, levels, polarity and EQ cuts together. It replaces steps 2 to 4 of Phase 1. Your front left and right main speakers are never played by Hydra, so you add their sweeps by hand. With them the front bass is made even up to `80 Hz`, without them up to `55 Hz`. (The LFE in movies goes up to `80 Hz` without them.)

1. Align tweeters, woofers and the first pair of subs with each other in REW first. Room EQ stays bypassed.
2. Microphone at the main seat. In **Subwoofer Tuning**: match the levels, then **Measure all subs**.
3. **Leave the microphone where it is.** Press **Resume music** (it switches 48V off) and move only the microphone's plug to the interface that REW uses.
4. Take three sweeps in REW, all with **range `15–300 Hz`**, length `512k`, the **Acoustic Timing Reference**, the same reference speaker and the same level. Full range is not needed. Switch amplifiers on and off; do not change anything in Hydra:

   | Sweep | Amplifiers on | Amplifiers off |
   |---|---|---|
   | 1. **Left main speaker** | Woofers and tweeters | Every front and rear subwoofer |
   | 2. **Right main speaker** | Woofers and tweeters | Every front and rear subwoofer |
   | 3. **One subwoofer alone** (for example the left one of the first pair) | That subwoofer and the tweeters | Woofers and all other subwoofers |

   The third sweep ties REW's time and level to Hydra's. The tweeters stay on in all three for REW's timing chirp.
5. In step 7 of the page, **Add your main speaker sweeps**, say where the microphone was, choose the three sweeps and press **Add them**.
6. **Movies for two people:** repeat steps 2 to 5 with the microphone at the other seat, as **Second seat**.
7. Turn the tweeter amplifier off and all subwoofers on again. **Find the best settings**, **Apply**, **Check with a sweep**. The result says up to which frequency the bass was made even.

All details, the second seat and the check seat: [SUBWOOFER-TUNING.md](SUBWOOFER-TUNING.md).

### Phase 2 — Measure at MLP for DecayCore FIR (DBA = ON, Room EQ = Bypassed)
1. Leave **DBA Active** (the **Room EQ wizard**'s Measure step checks the link: `ONLINE · SLAVE_LOCKED · AES67 RX`, also shown on **Configure → Network & DBA**), with your final `rear_delay_ms` and `absorption_trim_db` loaded.
2. Keep **Room EQ = Off / Bypassed**. *(Never measure for a new FIR while an existing FIR preset is active, or you will double-EQ. Hydra refuses to mark the FIR measurement as taken while Room EQ is on.)*
3. In REW, run fresh **full-range (`15 Hz – 20 kHz`)** sweeps with **Acoustic Timing Reference** at the MLP (or your spatial average around the MLP):
   - **Left Full-Range** (`Left Main + Front Subs + Rear DBA`)
   - **Right Full-Range** (`Right Main + Front Subs + Rear DBA`)
4. Import those post-DBA Left and Right measurements into **DecayCore** and export your Left & Right `96 kHz` FIR `.wav` impulses (e.g., `DecayCore Gentle`).

### Phase 3 — Load FIR into Hydra Sound & Verify
1. In **Calibrate → Room EQ wizard**, path **C (FIR impulse)**, import the Left and Right `.wav` files, then press **Turn the new preset on**.
2. The wizard's **Turn on** step shows the measured FIR latency (`front_extra_latency_ms`) and the new `rear_delay_ms` sent to the rear node; the **rear-delay budget** on the Calibration plan shows the same arithmetic.
3. Run one final **Verification Sweep** in REW (`DBA ON + FIR ON`) for Left and Right to confirm the target curve, crossover blend, and bass decay look clean.
4. Save a backup: the wizard's last step, **Calibration plan → stage 4**, or **Maintain → Backup**.

> **DSP Profiles & Cluster Manager (`v6.5+` / `v6.8+`):** If you use **DSP Profiles** (e.g., *Music* vs. *Home Theater*), calibrate with the target profile active—`latency_mode` and `dba_rear_enabled` are stored per profile. On a multi-unit LAN configured in **Configure → Cluster manager**, switching profiles on the Leader can automatically switch linked Followers to their matching profile.
