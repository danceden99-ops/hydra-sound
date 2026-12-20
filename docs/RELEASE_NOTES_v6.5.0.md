# Hydra Sound v6.5.0

**Active crossovers with tweeter protection** on multichannel output buses. See [MULTICHANNEL.md](MULTICHANNEL.md#active-crossover-tweeter--woofer).

## New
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
The crossover configs pass CamillaDSP 4.1.3's validator, and the protection rules have unit and browser tests. None of it has driven real tweeters yet. Start at low volume, and measure each driver before raising the level.

## Upgrading
Install **v6.5.0** from **Maintain → Updates**. Nothing changes unless a bus is given a crossover role.
