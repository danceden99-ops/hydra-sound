# Multichannel: 2 inputs, up to 4 output buses

Off by default. With it off, Hydra Sound is the usual one input to one output. Turn it on in **Configure → Output & DSP → Multichannel (2 in / 4 out)**.

Design background: [Hydra_Sound_Multichannel_Enhancement_Architecture.md](Hydra_Sound_Multichannel_Enhancement_Architecture.md).

> **Status (v6.4.0):** the generated CamillaDSP configs are checked with CamillaDSP 4.1.3's own validator in CI, and the settings, API and UI are tested. It has **not yet run on an RME Digiface or a remote AES67 bus**. The first real test will be the RME.

## What it does
- **Inputs.** **A** is the streaming sources (Spotify, Qobuz, AirPlay, DLNA, ...). **B** is the Line / S/PDIF / USB / Dante input. One plays at a time: the normal stream lock decides which, and activating Input B still takes over the output until it is released.
- **Routing grid (2 × 4).** It sets which buses each input plays to. A bus that the playing input doesn't feed is silent.
- **Output buses (up to 4).** Each bus has:
  - its destination: a **channel pair** on the multichannel device, or a **remote Hydra node over AES67**;
  - a **Room EQ preset** (Bus 1 uses the normal Room EQ setting);
  - **trim** (down to -40 dB), **delay**, **polarity** and **mute**.
- **One FIR bus.** Only one bus may use a FIR preset. Every other bus fed by the same input is delayed by the FIR's group delay (taps / 2 / rate), so all buses stay time-aligned. Each bus's own delay is added on top.
- **Master settings.** Bus 1's volume, maximum volume, USB speaker protection, resampling algorithm and DSP headroom apply to every bus. One master volume runs over all channels.
- **Clock source.**
  - *Follow the playing input:* the outputs run at the input's rate.
  - *Input A* or *Input B (fixed rate)*: the outputs always run at that input's rate and the other input is resampled. Use a fixed rate with the RME Digiface (its channel count changes with the rate) and whenever an AES67 bus exists (required).

## RME Digiface USB
1. Flash it once to **class-compliant mode** with RME's firmware tool on Windows or macOS.
2. Plug it into the Pi and choose it as the **Multichannel device**.
3. Set **Device channels** to what the card opens with at your rate. Each ADAT port carries 8 channels at 44.1/48 kHz and 4 at 88.2/96 kHz (S/MUX). Set the card's clock and sync with `alsamixer` (`-c DigifaceUSB`).
4. Use a fixed clock source at the rate you set the card to.
5. Give each local bus its channel pair (1–2, 3–4, ...).

## Remote buses (AES67)
- Each AES67 bus sends a stereo stream to its multicast group. On the remote Hydra box, set **Configure → Sources → AES67 receiver** to that group and port.
- On the Master, the bus's audio leaves CamillaDSP through the ALSA loopback (`hw:Loopback,0,N`, N = 2, 3, ...). That bus's AES67 sender records it from `hw:Loopback,1,N`. CamillaDSP plays to `hydra_out`, an ALSA `multi` device (the multichannel device plus those loopbacks), written to `/etc/asound.conf`.
- The loopback must run on the output card's clock, or the two drift apart and the output glitches. Hydra writes `options snd-aloop timer_source=<card>` to `/etc/modprobe.d/hydra-aloop.conf`. It takes effect after a **reboot**; the multichannel API reports `loopback_clock.reboot_needed` until then.
- The AES67 rate is the fixed output rate. The encoding (L24/L16) and packet time are under the multichannel settings.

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
- A rear DBA slave is not offered multichannel. The DBA link keeps working as before on a master.
