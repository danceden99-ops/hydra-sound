# Hydra Sound v6.4.0

This release also contains the silence detection on the DBA AES67 link prepared as v6.3.1, which was not tagged separately; see [RELEASE_NOTES_v6.3.1.md](RELEASE_NOTES_v6.3.1.md). In short: the Master and the Slave log an **ERROR** when the AES67 link carries only digital silence while music plays. The Master's rear-slave line shows `receiving silence` or the received peak level. The "slave receiving" checks now accept the `connected` status a real Slave reports.

**Multichannel: 2 inputs, up to 4 output buses.** Off by default: with it off, nothing changes and the interface stays one input / one output. See [MULTICHANNEL.md](MULTICHANNEL.md).

## New
- **Configure → Output & DSP → Multichannel (2 in / 4 out).**
  - **Inputs:** Input A is the streaming sources and Input B is the Line / S/PDIF / USB input. One plays at a time.
  - **Routing:** a 2 × 4 grid sets which buses each input plays to.
  - **Buses:** up to 4. Each is a channel pair on a multichannel interface (first target: RME Digiface USB) or a stereo AES67 stream to a remote Hydra node, with its own Room EQ preset, trim, delay, polarity and mute.
  - **Clock:** a clock-source choice (follow the playing input, or a fixed rate from Input A or B).
  - **Checks as you edit:** channel clashes, more than one FIR bus, a FIR made for another rate, and AES67 buses without a fixed rate.
- **FIR alignment.** Only one bus runs FIR convolution, and the other buses get its group delay automatically.
- **Master settings.** Bus 1's volume, speaker protection and headroom apply to every bus. There is one master volume.
- **Signal flow** shows "Outputs: N output buses" when it is on.
- **API:** `GET/PUT /api/v2/multichannel`, `POST /api/v2/multichannel/check`, `GET /api/v2/multichannel/camilladsp.yml`, and section `multichannel` in `/api/v2/apply`.
- **CI** now checks the generated multichannel configs with CamillaDSP 4.1.3 (`camilladsp --check`).

## Active crossovers with tweeter protection
On multichannel buses; see [MULTICHANNEL.md](MULTICHANNEL.md#active-crossover-tweeter--woofer).

- **Crossover role per bus:** *Tweeter*, *Midrange*, *Woofer* or *Subwoofer* (Configure → Output & DSP → Multichannel, on each bus card).
- **Crossover filters:**
  - a high-pass and a low-pass per bus, using CamillaDSP's crossover filters (`BiquadCombo`);
  - Linkwitz-Riley at orders 2/4/6/8, or Butterworth at orders 1–8, at any frequency;
  - they run first on the bus, before its Room EQ;
  - the existing per-bus trim, delay and polarity handle driver level, time alignment and LR2 polarity.
- **Muted by default:** a bus that joins a crossover is saved muted, and the server enforces this. It plays only once the user unmutes it *and* its crossover filter is set.
- **Tweeter protection:**
  - A tweeter bus without an enabled high-pass at or above 500 Hz, or any other crossover bus without a crossover filter, is left out of the routing, so its channels output digital silence.
  - The user is told everywhere: a red banner on every page, the bus card, the live check, a warning after Apply, an `ERROR` log line and `crossover_safety` in the status.
  - Multichannel can't be turned off while crossover buses exist, because the single output would then play full range.
- **Test signals with a crossover:**
  - With any crossover or subwoofer bus set up, test signals go through CamillaDSP and follow Input A's routing, the crossover filters and the protection.
  - Crossover buses stay muted until a high-pass or low-pass is on.
  - **Calibrate → Test signals** warns that a crossover is loaded and shows, for each bus, the driver, the output channels, the filters and whether the test signal plays there, is muted or is muted by protection.
  - Each test signal logs the routing.
  - If a crossover exists but multichannel processing is off, test signals are refused.
- **CI** runs `camilladsp --check` on crossover configs too.

## Not verified on hardware
The generated configs pass CamillaDSP 4.1.3's validator, and the settings, API and UI are tested. None of it has played through an RME Digiface, to a remote AES67 bus or into real crossover drivers yet. With a crossover, start at very low volume and measure each driver before raising the level. The ALSA `multi` output used for AES67 buses depends on the loopback following the card's clock (`snd-aloop timer_source`, set by Hydra and active after a reboot). Watch for xruns there first.

## Upgrading
Install **v6.4.0** from **Maintain → Updates**, Slave first, then the Master. Nothing changes until multichannel is turned on. Then play music for a few minutes and save both logs: they show whether the rear sub is being sent audio or silence.
