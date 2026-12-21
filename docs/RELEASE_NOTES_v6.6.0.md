# Hydra Sound v6.6.0

## DSP profiles: Music and Home Theater (new)
Separate DSP settings for music and for video, switched automatically by the input. See [PROFILES.md](PROFILES.md).

- **Off by default:** nothing changes until you turn it on under Configure → Output & DSP → DSP profiles.
- **What each profile remembers:**
  - per-output Room EQ / FIR preset, trim, delay and on/off (AES67 buses included);
  - the multichannel routing;
  - resampling;
  - a **latency setting**: Standard ~21 ms blocks, Low ~11 ms, Lowest ~5 ms;
  - on a DBA Master, the rear subwoofer: on/off plus its own delay, trim, polarity, filters and PEQ. The same sub can be a DBA sub for music and a plain subwoofer for video.
- **Never switched:** crossover filters and roles, so tweeter protection can't change.
- **Editing:** whatever you change while a profile is active stays with that profile.
- **Automatic switching:** selecting Analog or S/PDIF (web UI or IR) loads that input's profile (both default to Home Theater). Releasing the input returns to Music, and Hydra starts in Music.
- **Manual switching:** a Profile selector on Now playing / Signal flow, and an IR key that cycles profiles (FLIRC F9, or learn it for GPIO).
- **DBA:**
  - On every switch the Master recomputes the rear delay from the front FIR latency and pushes the rear-sub settings to the Slave.
  - The line input on a DBA Master now also feeds the rear sub, through the v6.5.3 tee.
- Logs name every change on a switch. A warning appears if a FIR stays on with a short latency setting.

## Multichannel
- Up to **6** output buses (was 4).

## For testing
- Turn profiles on, select the S/PDIF or Analog input, and check the log for the `DSP profile:` lines.
- Measure Hydra's front delay against the AVR center in Home Theater, then set the AVR distances. Re-check the DBA rear timing in each profile.
