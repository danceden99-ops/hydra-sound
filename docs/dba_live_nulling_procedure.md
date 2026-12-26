# Hydra Sound DBA — REW Measurement, Alignment & Live Nulling Procedure

> **Menu names are those of v8.2.0:** Calibrate → Calibration Plan · REW Sweeps · DBA Wizard · Room EQ Wizard · Test Signals; Configure → Network & DBA · Cluster Manager · Output & DSP.

This guide covers the complete workflow for calibrating a Rear Double Bass Array (DBA) in Hydra Sound:
1. **Measuring** your Front array (Mains + Front Subs) and Rear DBA Sub(s) in REW (both with and without an Acoustic Timing Reference).
2. **Computing & refining** Rear Delay and Absorption Trim via Hydra Sound's Automated REW Analyzer and/or REW's Alignment Tool.
3. **Live Nulling** in `0.1 ms` / `0.5 dB` steps at the Main Listening Position (MLP) and verifying the final result.

---

> **Full build with a Scarlett 16i16:** **Calibrate → Subwoofer Tuning** measures the rear sub and the other subwoofers itself and finds delay, level, polarity and EQ together, without this procedure ([SUBWOOFER-TUNING.md](SUBWOOFER-TUNING.md)).

---

## Part 1: Pre-Checks Before You Start

- **PTP & AES67 Link Stability:** In **Calibrate → DBA Wizard**, step 1 (Link check) must pass; its link badge stays at the top of every later step (also on **Configure → Network & DBA**). Confirm:
  `Slave: <IP> (ONLINE · SLAVE_LOCKED · AES67 RX)` and `AES67 TX: ON` with packets incrementing.
  *(The Slave keeps time with PTP and the Master's RTCP reports, so the rear sub stays aligned; its CamillaDSP delay is set to a fraction of a sample.)*
- **Lock Room EQ & Output Modes First:**
  - Set your Master **Room EQ** (e.g., `FIR DecayCore Gentle 1k` or Bypassed) **before** measuring and nulling. Hydra Sound automatically measures active linear-phase FIR latency (`front_extra_latency_ms`, up to `500 ms`) and adds it to `rear_delay_ms` (supported up to `600 ms`, `absorption_trim_db` range `-30.0` to `+6.0 dB`). If you toggle or switch FIR presets afterward, Hydra Sound automatically shifts `rear_delay_ms` by the FIR latency delta.
  - Keep any USB DAC/bridge filter or oversampling mode fixed before nulling—changing buffer or DSP settings afterward shifts `rear_dac_latency_ms`.
- **Mic & Volume Consistency:** Place a calibrated measurement mic (e.g., UMIK-1) at ear height at the MLP and keep it stationary for all sweeps. Set Hydra Sound to a consistent measurement volume (e.g., `65–75%`) and do not change it between sweeps. Avoid standing directly behind the mic where your body reflects bass.

---

## Part 2: REW Measurement Procedure (Fronts & Rear DBA)

> **Already have your REW measurements?** In **DBA Wizard step 4 (Measure)** tick **I already have my REW measurements: skip measuring** and go straight to step 5. The sweeps must have been taken as described below (Room EQ bypassed; the rear sub alone at `0 ms`, `0 dB`, normal polarity for Sweep 3; the other speakers silent). Hydra Sound keeps the sweeps from your last analysis, so you can analyze those again without uploading anything (see 3.1).

### 2.1 Capture the Front Sweeps
1. Mute or power off the **Rear DBA Sub(s)**.
2. In REW's **Measure** dialog, set **Range** to `15 Hz – 250 Hz` (or `15 Hz – 20 kHz` if you also want full-range data), `256k` or `512k` length.
3. **Sweep 1 — `Front Left + Front Subs`:**
   - **Output:** `Left` (Channel 1).
   - **Timing:** `Use acoustic timing reference` → **Ref Output:** `Left` (or `Right`) if using REW's Alignment Tool later, or `No timing reference` if only using Hydra Sound's analyzer.
4. **Sweep 2 — `Front Right + Front Subs`:**
   - **Output:** `Right` (Channel 2), using the same **Timing** setting and **Ref Output** as Sweep 1.

### 2.2 Capture Sweep 3 — `Rear DBA Sub Only`
To measure the Rear DBA Sub cleanly on its own, **all Front Subs and Front Woofers/Mains must be silent during the `15–250 Hz` sweep**. Choose **Method 1** if you want to use REW's Alignment Tool (needs phase/timing), or **Method 2** if you are only feeding Hydra Sound's Automated REW Analyzer.

#### Method 1: With Acoustic Timing Reference (Needed for REW's Alignment Tool)
REW's Acoustic Timing Reference sends a **`5–20 kHz` chirp** to your **Ref Output** channel, then sends the **`15–250 Hz` sweep** to your **Output** channel. Because Hydra Sound's Rear DBA Slave (in standard Mono DBA mode) sums `L + R` and applies a Low-Pass Filter (`50–80 Hz`), it naturally ignores the `5–20 kHz` chirp. Use **Left** for the chirp and **Right** for the bass sweep:

1. **Mute all Front Subs:** Power off or mute all Front Subs (plate amps).
2. **Mute ONLY the Right Front Main:** Disconnect the **Right** RCA/XLR input at your power amp (or turn preamp Balance full Left, or power off the Right monoblock). Leave the **Left** Front Main **ON**—it will only play the brief `5–20 kHz` timing chirp.
3. **Let the wizard set the rear sub:** in DBA Wizard step 4 (Measure) press **Set the rear sub for its sweep**: Rear Delay `0.0 ms`, Absorption Trim `0.0 dB`, polarity normal. Hydra records your values and puts them back (accepting the analysis replaces them).
4. **Configure REW's Measure Window:**
   - **Output:** `Right` (Channel 2)
   - **Timing:** `Use acoustic timing reference` → **Ref Output:** `Left` (Channel 1)
   - **Range:** `15 Hz – 250 Hz`
5. **Run the Sweep:** REW chirps out of the **Left** main speaker, then sweeps `15–250 Hz` into **Right**, driving **only the Rear DBA Sub**.

> **Important:** Do **not** leave both Front Mains on while only muting Front Subs—main speakers still produce output in the `45–250 Hz` band, which will mix with the Rear DBA sweep and corrupt the measurement.

#### Method 2: No Timing Reference (Simpler — For Hydra Sound's Analyzer Only)
Hydra Sound's **Automated REW `.txt` Sweep Analyzer** only uses the **SPL magnitude** (`30–80 Hz` average) from `Rear DBA Raw (.txt, optional)` to calculate `absorption_trim_db`—it does not use phase/timing from that file.

1. Power off or mute **all Front Subs** AND your **main speaker power amp** (both Front Mains off).
2. In DBA Wizard step 4 press **Set the rear sub for its sweep** (Rear Delay `0.0 ms`, Absorption Trim `0.0 dB`, polarity normal; put back automatically).
3. In REW, set **Timing** to **No timing reference** and sweep `15–120 Hz` on a single channel (`Left` or `Right`, matching the single-channel level of Sweeps 1 and 2).

---

## Part 3: Automated Baseline & REW Alignment

### 3.1 Hydra Sound Automated REW `.txt` Sweep Analyzer
1. In REW, export each of the 3 sweeps via **File → Export → Export measurement as text** (`.txt`). Skip this if the sweeps are already stored on Hydra Sound (the Analyze step then shows their file names).
2. In **DBA Wizard step 5 (Analyze)**, either click **Analyze the stored sweeps** (shown when sweeps are already on the box), or upload files, which replace the stored ones:
   - Upload Sweep 1 to **Sweep 1: Left + subs (.txt)**
   - Upload Sweep 2 to **Sweep 2: Right + subs (.txt)**
   - Upload Sweep 3 to **Sweep 3: Rear DBA raw (.txt, optional)**
   - Click **Analyze**, check the values and the chart, then **Accept and apply to master and rear node**.
3. Hydra Sound calculates (and applies when you accept):
   - **Rear Delay (`rear_delay_ms`):** Detects your longitudinal `f1` mode from the combined `L+R` sweeps, infers effective acoustic room length, and factors in `front_extra_latency_ms` (FIR), `aes67_link_offset_ms`, and `rear_dac_latency_ms`.
   - **Absorption Trim (`absorption_trim_db`):** Compares the `30–80 Hz` average SPL of **Rear DBA Raw** against the **Front** average and targets **`-2.5 dB` below the front array**.
   - **Low-Pass & Subsonic HPF:** Sets recommended LPF (and `22 Hz` 24 dB/oct subsonic HPF if asymmetric/output-limited rear sub is enabled).

### 3.2 Refining Gain & Delay Directly in REW (Optional, Requires Method 1)
1. **Check Gain Match (`All SPL` tab):**
   - Overlay **Front (L+R)** and **Rear DBA Raw** with `1/6` octave smoothing.
   - Across `30–80 Hz`, aim for the Rear DBA (with `absorption_trim_db` applied) to sit **`2 to 4 dB` below** the combined Front curve.
2. **Check Delay & Phase (`Alignment Tool`):**
   - Open **Controls → Alignment Tool**, select **Front (L+R)** as Measurement A and **Rear DBA Raw** as Measurement B, and check **Invert polarity** on B.
   - Adjust the delay slider around Hydra Sound's baseline (`±5 ms` in `0.5 ms` steps) and look for the delay where the **`f1` longitudinal peak** flattens most smoothly without creating a deep suckout nearby.

### 3.3 Delay Optimizer (Recommended, Requires Method 1)
Instead of the analyzer, Hydra Sound can search delay, trim and polarity itself. It reads the impulse responses straight from REW over the network, so nothing has to be exported.

1. **Three sweeps, one setup:** Sweeps 1, 2 and 3 as in Part 2, all with `Use acoustic timing reference` and the **same Ref Output**, the same volume, the same microphone position, and Room EQ bypassed. Mute the mains for the rear sweep; the reference speaker may only play the chirp.
2. **Start REW's API** (**Preferences → API**, or start REW with `-api -host "0.0.0.0"` when it runs on another computer).
3. In **DBA Wizard step 5 (Analyze)**, connect to REW and pick the three sweeps under **Delay optimizer**.
4. Check **Rear settings during the rear sweep**. They must be the settings that were active for Sweep 3 (`0 ms`, `0 dB`, normal when the wizard set the rear sub).
5. Press **Find the best settings**, look at the table and chart, then **Apply delay, trim and polarity**. The low-pass, subsonic filter and PEQ are left alone. **About as good** shows how exact the delay needs to be.
6. **Check it:** turn every speaker back on, sweep one side with the DBA on, connect to REW again and press **Compare with the prediction**. A difference up to `2 dB` counts as a match.

It scores how even the bass is from `22` to `55 Hz` and how much bass is left `0.1`-`0.6 s` after the direct sound, at the one microphone position. The sweeps stay on Hydra Sound, so **Run again on the saved sweeps** works without REW. Measure again after moving a sub, a speaker or the seat, or after changing the rear filters.

---

## Part 4: Step-by-Step Live Nulling Procedure

Live nulling fine-tunes **Rear Delay (ms)** and **Absorption Trim (dB)** in real time against the room's standing wave at the MLP.

1. **Restore All Speakers & Confirm Polarity:** Turn all Front Subs and Front Mains back on (DBA Wizard step 6 lists each one you muted; press **Done** for each). Confirm polarity shows **inverted** (accepting the analysis re-inverts it; the subsonic HPF is set by the analysis for a single sealed rear sub).
2. **Pick the Target Tone:**
   In DBA Wizard step 6 click **Play f1** (or **Play 2·f1** if your rear sub has cleaner output there, or a custom frequency to target a specific modal peak—or use REW's Signal Generator). The same tones are in **Calibrate → Test Signals**.
3. **Establish the Reference Level:**
   Watch REW's RTA / SPL meter in **Slow** or averaged mode (e.g., C-weighted SPL or a narrow RTA window with overlap so the readout doesn't jitter).
4. **Coarse Bracket First:**
   Before using `0.1 ms` nudges, use the **−1 ms / +1 ms** bracket buttons in both directions to see which direction deepens the dip. If the level only rises, check the link badge (`SLAVE_LOCKED · AES67 RX`) and that polarity shows inverted.
5. **Nudge Delay in `0.1 ms` Steps:**
   Use the **−0.1 ms / +0.1 ms** buttons in step 6 until the meter hits a clear minimum. Pause a couple of seconds after each step so the room's standing wave settles. *(Each nudge pushes live to the Slave and saves automatically.)*
6. **Iterate Trim (`0.5 dB`) & Delay (`0.1 ms`):**
   Complete cancellation needs both timing and amplitude to match. Use the **−0.5 dB / +0.5 dB** trim buttons to deepen the trough, then re-check `0.1 ms` delay—stop if you approach your rear sub's excursion or limiting ceiling.
7. **Confirm True Cancellation vs. False Null:**
   Before stopping the tone, press **Check for a false null** (it un-inverts the rear sub for a moment). The non-inverted level should be noticeably *higher* than the inverted level; if it *drops*, you are 180° out of the right delay window. Answer the question on screen: Hydra re-inverts the rear sub and, for a false null, offers the half-period shift at `f1`. Then click **Stop tone**.

---

## Part 5: Post-Null Verification & Gotchas

- **Run a Verification Sweep (`Front + Rear DBA Active`):**
  With everything active, run a fresh REW sweep across `15–250 Hz` at the exact same mic position and volume. Compare **`Front Only`** vs. **`Front + Rear DBA Active`** in REW:
  - **`All SPL`:** The main longitudinal mode peak (`f1`, and `2*f1` if within the LPF) should drop cleanly (`5–12+ dB`).
  - **`Waterfall` / `Spectrogram`:** Bass decay tails in the `30–80 Hz` band should shorten significantly.
  - *Gotcha:* Do **not** upload this combined verification sweep to the analyzer (DBA Wizard step 5) unless you want Hydra Sound to overwrite your live-nulled rear delay and trim with fresh sweep estimates. The wizard warns and asks before it does.
- **Automatic Persistence & Backup:**
  - Every nudge automatically saves to `/etc/hydrasound/config.json` and syncs to the Slave (and `SlaveHealthMonitor` automatically re-syncs the Slave if it ever drifts or reboots).
  - Finish the wizard (step 7 puts back everything it changed except the Room EQ bypass, which is held for the FIR measurement) and press **Save a backup**, or use **Maintain → Backup** (save on the box or download).

---

## Part 6: Additional Steps for 2 or 4 Rear DBA Subs (`rear_sub_count = 2` or `4`)

Hydra Sound supports `rear_sub_count` values of `1`, `2`, or `4`. When running **2 Rear DBA Subs** (placed at `1/4` and `3/4` width along the back wall; for 4 subs, a `2×2` grid on the back wall), Hydra Sound still drives both Slave output channels (`[0, 1]`) with a **single shared `rear_delay_ms` and `absorption_trim_db`**. Because the rear subs must act together as one coherent plane wave—and because `rear_sub_count = 2` doubles `planar_cutoff_hz` (allowing `recommended_lowpass_hz` up to `80–150 Hz`)—add these four adjustments to the workflow above:

1. **Pre-Step — Match the Two Rear Subs to Each Other First:**
   - Set both rear subs to the exact same polarity, bypass any onboard plate-amp LPF (let Hydra Sound handle the LPF), and set identical physical gain knobs (if identical models).
   - Measure **Rear-Left only** and **Rear-Right only** in REW (`15–120 Hz` from the MLP): their `30–80 Hz` average SPL should match within `~1 dB`. If they are different sub models or asymmetric in corner loading, adjust the physical gain knob on the hotter sub so they match.
   - Turn **both** rear subs on together and verify they sum cleanly (`+3 to +6 dB` over a single sub) with no phase cancellation notch between them.
2. **Measure Both Rear Subs Together for Sweep 3 (`Rear DBA Raw`):**
   - Leave **both** rear subs active when capturing **Rear DBA Raw** (Method 1 or Method 2) so Hydra Sound's analyzer calculates `absorption_trim_db` from their combined `+3 to +6 dB` output.
3. **Live Null Both `f1` and `2*f1`:**
   - Null **`f1`** (**Play f1**) first using `0.1 ms` delay and `0.5 dB` trim steps.
   - Then cross-check **`2*f1`** (**Play 2·f1**): with 2 rear subs forming a true plane wave up through `2*f1`, both modes should null at nearly the same `Rear Delay (ms)`. If they differ slightly due to room asymmetry, choose the delay that gives the cleanest combined reduction across both modes.
4. **Verify Seat-to-Seat Consistency:**
   - After nulling at the MLP, take 1–2 quick verification sweeps (or pink-noise RTA checks) **2–3 ft left and right of the MLP** to confirm the `30–80 Hz` modal peaks dropped uniformly across the seating area without off-axis suckouts.

