# Multichannel: 2 inputs, up to 6 output buses

Off by default. With it off, Hydra Sound is the usual one input to one output. Turn it on in **Configure → Output & DSP → Multichannel (2 in / 6 out)**.

Design background: [Hydra_Sound_Multichannel_Enhancement_Architecture.md](Hydra_Sound_Multichannel_Enhancement_Architecture.md).

> **Status (v6.4.0):** the generated CamillaDSP configs are checked with CamillaDSP 4.1.3's own validator in CI, and the settings, API and UI are tested. It has **not yet run on an RME Digiface or a remote AES67 bus**. The first real test will be the RME.

## What it does
- **Inputs.** **A** is the streaming sources (Spotify, Qobuz, AirPlay, DLNA, ...). **B** is the Line / S/PDIF / USB / Dante input. One plays at a time: the normal stream lock decides which, and activating Input B still takes over the output until it is released.
- **Routing grid (2 × up to 6).** It sets which buses each input plays to. A bus that the playing input doesn't feed is silent.
- **Output buses (up to 6).** Each bus has:
  - its destination: a **channel pair** on the multichannel device, or a **remote Hydra node over AES67**;
  - a **Room EQ preset** (Bus 1 uses the normal Room EQ setting);
  - **trim** (down to -40 dB), **delay**, **polarity** and **mute**.
- **One FIR bus.** Only one bus may use a FIR preset. Every other bus fed by the same input is delayed by the FIR's group delay (taps / 2 / rate), so all buses stay time-aligned. Each bus's own delay is added on top.
- **Master settings.** Bus 1's volume, maximum volume, USB speaker protection, resampling algorithm and DSP headroom apply to every bus. One master volume runs over all channels.
- **Clock source.**
  - *Follow the playing input:* the outputs run at the input's rate.
  - *Input A* or *Input B (fixed rate)*: the outputs always run at that input's rate and the other input is resampled. Use a fixed rate with the RME Digiface (its channel count changes with the rate) and whenever an AES67 bus exists (required).

## Active crossover (tweeter / woofer)
One stereo input can drive a two-way (or three-way) active speaker. For example, Input B goes to Bus 1 for the tweeters on channels 1–2 and to Bus 2 for the woofers on channels 3–4.

1. Route the input to both buses in the routing grid.
2. On each bus card, set **Crossover** to the driver it feeds: *Tweeter*, *Midrange*, *Woofer* or *Subwoofer*. A bus is **muted as soon as it joins a crossover**.
3. Turn on the bus's **High-pass** and/or **Low-pass** and choose the type, slope and frequency.
   - *Linkwitz-Riley* has orders 2/4/6/8 (12–48 dB/oct). A typical choice is LR4 (24 dB/oct) at the same frequency on both buses.
   - *Butterworth* has orders 1–8.
   - These are CamillaDSP's own crossover filters (`BiquadCombo`), applied first on the bus, before its Room EQ.
4. Set each driver's **trim** (sensitivity), **delay** (time alignment) and **polarity**. An LR2 crossover needs one driver inverted.
5. **Unmute** the buses and Apply. Start at a low volume.

### Tweeter protection
- **Tweeter buses:** a bus marked *Tweeter* gets audio only while its **high-pass is on and at or above 500 Hz**. A lower high-pass is close to full range for a tweeter, so it counts as missing. A low-pass does not protect a tweeter.
- **Other crossover buses** need at least one crossover filter on.
- **When protection applies,** the bus is left out of the routing, so its channels output digital silence, however the bus's own Muted switch is set. At the same time:
  - a red **"Tweeter protection: … is muted"** banner appears on every page;
  - the bus card and the live check explain why;
  - Apply shows a warning;
  - the log gets an `ERROR … Crossover protection: … is MUTED` line each time a CamillaDSP config is built;
  - `crossover_safety` in `/api/status` and `/ws/status` lists the protected buses.
- **Muted by default:** a bus that joins a crossover is saved **muted** even if the request says otherwise. It plays only once you unmute it *and* its filter is in place.
- **Turning multichannel off** is refused while any bus has a crossover role. With it off, the normal single output plays full range. Remove the crossover roles first, which you should only do once the drivers are disconnected or rewired.
- **Test signals.** With any crossover bus set up, including a subwoofer bus, test signals always play through CamillaDSP like a streaming source (Input A).
  - Input A's routing, the crossover filters, trim, polarity and the protection all apply. Crossover buses stay muted until their high-pass or low-pass is on.
  - **Calibrate → Test signals** shows a warning table: each bus, its driver, its output channels, its crossover filters, and whether the test signal plays there, is muted, is muted by protection, or isn't routed.
  - Each test signal logs this routing.
  - If a crossover is set up but multichannel processing is off (only possible by editing `config.json` by hand), test signals are refused, so they can't reach the drivers unfiltered.

## RME Digiface USB
1. Flash it once to **class-compliant mode** with RME's firmware tool on Windows or macOS.
2. Plug it into the Pi and choose it as the **Multichannel device**.
3. Set **Device channels** to what the card opens with at your rate. Each ADAT port carries 8 channels at 44.1/48 kHz and 4 at 88.2/96 kHz (S/MUX). Set the card's clock and sync with `alsamixer` (`-c DigifaceUSB`).
4. Use a fixed clock source at the rate you set the card to.
5. Give each local bus its channel pair (1–2, 3–4, ...).

## Remote buses (AES67)
- Each AES67 bus sends a stereo stream to its multicast group. On the remote Hydra box, set **Configure → Sources → AES67 receiver** to that group and port.
- **For a subwoofer,** turn on **Subwoofer receiver (low delay)** there. It plays a few milliseconds after this box's own speakers (**Play after the front speakers by**, 3 ms by default).
  - That box then plays nothing else and keeps its output open. PTP starts by itself on both boxes.
  - The sending box already applies the master volume, so set the subwoofer box's volume to 100%.
  - For an interface with more than two outputs (Scarlett 6i6 or 16i16), turn on Multichannel on the subwoofer box too, route Input A to a bus, and give that bus the channel pair of the subwoofer.
  - Use wired Ethernet. For video use the **Low** latency mode; **Lowest** leaves too little time for a remote subwoofer.
  - To check it, look for `[aes67] sub timing` in that box's log: it should say `locked to the front DAC`, with nothing lost or late.
- **How the audio gets there.** CamillaDSP plays to `hydra_out`, Hydra's own ALSA plugin (`scripts/native/pcm_hydratee.c`). It plays the device's channels and hands each remote bus's pair to that bus's AES67 sender at once, which also reports when this box's DAC plays which sample. No loopback and no reboot are needed.
- **Fallback.** If the plugin cannot be built or opened, `hydra_out` is an ALSA `multi` device with one loopback per remote bus, as in earlier releases. The log then says `the fast AES67 feed cannot be opened`, remote subwoofers play late, and the loopback needs `options snd-aloop timer_source=<card>` (written by Hydra, active after a reboot; see `loopback_clock.reboot_needed` in the API).
- The AES67 rate is the fixed output rate. The encoding (L24/L16) and packet time are under the multichannel settings.

## Rear DBA together with Multichannel
A DBA Master can use Multichannel and a crossover, and still feed its rear DBA node. No output carries the whole signal then, so Hydra gives the rear node a hidden pair of its own.

- **What the rear gets:** the playing input before the crossover, at the master volume, with the bass part of the front's Room EQ: the presets' PEQ filters of the first subwoofer bus, else the first woofer bus, else the first bus that isn't in a crossover. The rear node adds its own low-pass, delay, trim and PEQ as usual.
- **Timing:** the same as without Multichannel. The rear plays the link offset (3 ms) plus the DBA delay after this box's DAC. If one bus runs a FIR, the rear waits for it like the other buses.
- **The rates must match:** set the clock source to Input A (or Input B) at the DBA link's rate, 96 kHz by default. A Scarlett 16i16 has 14 channels at 96 kHz. At any other rate the rear is silent, and this page says why.
- **Tune it last:** set up the crossover and the front subwoofers first, then run the DBA wizard. Changing crossover filters, delays or trims in the bass afterwards means tuning the rear again.
- **For movies,** a DBA rear isn't what you want. In the Home Theater DSP profile, either switch the rear off, or make it a normal subwoofer: the profile keeps its own rear delay, trim, polarity and low-pass. The output rate is shared by all profiles, so leave it at 96 kHz.
- It needs Hydra's own ALSA plugin; with the loopback fallback the rear gets no audio.

## Seeing what runs
- **Configure → Output & DSP → View generated CamillaDSP YAML** shows the multichannel config for Input A. Use `GET /api/v2/multichannel/camilladsp.yml?input=input_b` for Input B.
- **Maintain → Logs & health → Active DSP → Inspect active filters** shows what CamillaDSP is actually running.
- Log lines start with `Multichannel` (settings, AES67 senders, loopback clock). Problems with the settings are logged when a config is generated.

## API
- `GET /api/v2/multichannel`: the settings, buses, layout, problems, AES67 sender status and loopback clock.
- `POST /api/v2/multichannel/check`: validates unsaved settings.
- `PUT /api/v2/multichannel`, or section `multichannel` of `POST /api/v2/apply`: saves and rebuilds the output. Settings with problems are refused with 422 and a readable list.

## Limits
- One input at a time. Two inputs playing to different buses at once is not implemented.
- One FIR bus.
- Crossover slopes are IIR (Butterworth / Linkwitz-Riley). A linear-phase FIR crossover per driver isn't possible, because only one bus can run FIR.
- A rear DBA slave is not offered multichannel.
