# Hydra Sound v6.6.1

## DSP load and underrun logging (new)
Shows how much headroom the Pi has at each latency setting, so Low / Lowest can be judged on real numbers.

- **Periodic line** (first about 15 s after audio starts, then every 60 s): CamillaDSP processing load (avg / max), playback queue (min / avg frames), Pi CPU (avg / max and the busiest core), underruns, clipped samples, temperature and Pi power/throttle flags, labelled with the profile and block size.
- **Final line** when audio stops or the profile, latency or sample rate changes, so each profile's record stays separate.
- **Underrun warning** for every new underrun, with load, queue, CPU and temperature at that moment.
- **Hints:** a WARNING when load max reaches 60% (thin) or 80% (close to the limit), when a core reaches 90%, or after any underrun.
- **UI / API:** one line on the DSP profiles page and `load` in `GET /api/v2/profiles`.
- Reads CPU from `/proc/stat` with its own counters, so the GUI's CPU meter is not affected. Nothing but counters and percentages is logged.

## For testing
Play a film on the Home Theater profile (Low, IIR) for 10+ minutes, then send the Master log lines starting `DSP load [` and `DSP underrun`.
