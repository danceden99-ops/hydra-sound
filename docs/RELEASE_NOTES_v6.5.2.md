# Hydra Sound v6.5.2

## Fixes
- **Qobuz / Spotify / AirPlay would not play on a DBA Master (v6.5.1 regression).** CamillaDSP could not
  write to the new DAC + loopback output (`hydra_dba_out`) and the renderers then failed with "ALSA: No such device".
  The Master now test-opens that output before playing. If it cannot be opened, playback goes to the DAC alone
  and a warning is logged (the rear subwoofer stays silent until the tee works).
- The loopback clock is tied to the DAC's card name, not its number (a USB DAC can move from card 1 to 3).
- The DBA REW analysis refuses identical Left and Right sweep content, and its log line now shows the real recommended values.

## More logging (to find out why wizard values did not persist)
- Every config save that changes a DBA value logs `DBA config saved to disk (caller=..., role=...): field old -> new`.
- REW analysis logs where the sweeps came from (uploaded or stored) with size and fingerprint per file.
- Master logs the tee test result and whether `snd-aloop` is clocked from the DAC (`timer_source` now vs modprobe file).
- Log download: loopback substreams list only the open ones with real states, plus the clock check.
