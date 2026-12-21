# DSP profiles: Music and Home Theater

Off by default. Turn them on in **Configure → Output & DSP → DSP profiles**.

A DSP profile is a named set of DSP settings. There are two to start with, **Music** and **Home Theater**; you can rename them and add up to eight in total.

## What a profile remembers
- **Per output (bus):** the Room EQ / FIR preset, trim, delay, and whether the output is on or muted. This includes AES67 buses.
- **Multichannel routing:** which buses each input plays to.
- **Latency:** the CamillaDSP block size.
  - *Standard* is ~21 ms blocks, the long blocks a FIR needs to run efficiently.
  - *Low* is ~11 ms.
  - *Lowest* is ~5 ms.
  - CamillaDSP keeps about two blocks queued, so Low and Lowest cut Hydra's own delay to roughly a half and a quarter.
- **Resampling:** keep as set, off (play at the source rate), or on.
- **DBA Master only:**
  - Whether the rear subwoofer gets audio at all.
  - The rear sub's own DSP: delay, trim, polarity, low-pass, high-pass and PEQ. The same sub can be a DBA sub for music (inverted, absorption trim, modal PEQ) and a plain subwoofer for video (normal polarity, its own delay and PEQ). Hydra pushes the active profile's set to the Slave on every switch.

## What a profile never changes
Crossover roles and filters, bus destinations (channel pairs, AES67 groups) and devices. Tweeter protection can't change with a switch. It is also enforced every time a CamillaDSP config is built.

## How you edit a profile
- You edit the normal settings pages; the profiles page only holds the per-profile latency, resampling and rear-sub on/off.
- Whatever you change while a profile is active (a Room EQ preset, a bus's delay, the rear sub's PEQ, ...) is kept in that profile. Switching away saves it there, and switching back restores it.
- The first time a profile becomes active it keeps the current per-output settings. Set them the way you want for that profile, and they stick from then on.

## When a profile switches
- **A line input is selected** from the web UI or the IR input keys: Analog and S/PDIF each load the profile mapped to them. By default both map to Home Theater, and you can change that (a turntable on Analog could stay on Music).
- **The input is released:** back to the default profile (Music, unless you choose another). Hydra also starts in the default profile, since no input is selected at startup.
- **Manually:**
  - the **Profile** selector on Now playing and Signal flow;
  - *Switch now* on the profiles page;
  - the IR **profile key**, which cycles through the profiles (FLIRC: F9; GPIO: learn "DSP profile" under Configure → Remote).
  - A manual choice holds until an input is selected or released.

A switch while streaming restarts the players, as an EQ change does. A switch while a line input plays restarts the input.

## Home theater setup (lip-sync)
1. In Home Theater, choose **Low** or **Lowest** latency and an **IIR** Room EQ preset on the front buses (no FIR). A FIR's own delay is half its length: tens to hundreds of ms. Hydra warns if a FIR stays active with a short latency.
2. Measure Hydra's front L/R delay against the AVR's center channel (REW impulse timing). Add that delay to the center, surrounds and heights in the AVR's distance settings (1 ms ≈ 0.343 m). The AVR's lip-sync setting then aligns the picture.
3. Re-check the DBA rear sub's timing in each profile. The front latency and the rear sub's delay are per profile.

## On a DBA Master
The line input now also feeds the rear sub, through the same DAC + AES67 tee as streaming, at the AES67 rate. If a profile turns the rear sub off, the Master plays the line input at its own rate (lowest latency).

## Logs
- `DSP profile: music -> home_theater (spdif input selected): latency standard -> low; bus1.eq 'DecayCore' FIR -> 'HT IIR'; dba.polarity_inverted True -> False; ...`
- `DSP profile now: profile 'Home Theater' (home_theater); latency low: 512-frame blocks at 48000 Hz (10.7 ms, ~21 ms queued); ...`
- `DSP profile: rear sub settings pushed to Slave ...`, plus a warning for a FIR with short blocks.
- `/api/status` and `/ws/status` carry `dsp_profile` (active profile, latency, warnings).

### DSP load and underruns (v6.6.1)
While audio plays, Hydra records how close the Pi is to its limit for the active profile and block size:
- `DSP load [Home Theater, low, 512-frame blocks = 10.7 ms at 48000 Hz] running, 60s: CamillaDSP load avg 12.3% max 18.0%; queue min 410 avg 520 frames; Pi CPU avg 9.1% max 21.4% (busiest core max 38.0%); underruns +0; clipped +0; temp max 55.1 C`
  - first line about 15 s after audio starts, then every 60 s; a final `ended (...)` line when audio stops or the profile, latency or sample rate changes.
  - Becomes a WARNING with a hint when load max reaches 60% (thin) or 80% (close to the limit), a core reaches 90%, or an underrun happened.
- `DSP underrun +1 (total 4) [profile ...] after 95s of audio: CamillaDSP load 71.5%, queue 120 frames, Pi CPU ..., temp ...`: one WARNING per new underrun, with the state at that moment.
- `GET /api/v2/profiles` carries `load` (current window, last finished window, assessment); the profiles page shows it as one line.
- Only counters and percentages are logged.

## API
- `GET /api/v2/profiles`: settings, status, summary.
- `PUT /api/v2/profiles`: on/off, default profile, input map, names, and each profile's latency / resampling / rear sub on-off. Changes to the active profile apply at once.
- `POST /api/v2/profiles/activate` `{"id": "home_theater"}`: switch now.
