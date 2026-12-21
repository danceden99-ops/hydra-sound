# Hydra Sound v6.5.3

## New DBA Master tee (the rear subwoofer feed)
v6.5.1–6.5.2 copied the Master's audio to the AES67 sender through the ALSA loopback, played
in lockstep with the DAC. With the loopback clocked from the DAC (`timer_source`), it only ran while
the DAC played. So:
- the sender's `arecord` failed at boot (DAC idle) and quit without any log line, and nothing was ever
  sent to the Slave (the Slave showed "idle" and "nothing playing");
- CamillaDSP gave up on the DAC + loopback output after a few seconds to a minute ("giving up after 100
  write attempts"), and Qobuz then stopped with "No such device".

v6.5.3 drops the loopback for DBA. `hydra_dba_out` is now the DAC with ALSA's `file` plugin on top:
every frame that goes to the DAC is also piped to `scripts/dba_tee_sink.py`, which hands it to the
AES67 sender over a Unix socket (`/run/hydrasound/dba_tee.sock`). The copy is clocked by the DAC
itself, so there is no second clock and no drift between front and rear. The sink never blocks the
DAC: if the sender is busy it holds up to 1 s of audio, then drops (and counts) audio rather than
stalling playback.

- The old loopback clock file Hydra wrote (`/etc/modprobe.d/hydra-aloop.conf`, DBA version) is removed
  automatically; snd-aloop returns to its own timer at the next reboot. A reboot is not needed for the new tee.
- **Check the rear timing after updating.** The rear audio now leaves the Master at a slightly different
  point than the loopback did. Re-run the DBA confidence/measurement check before trusting the alignment.

## Safety net: music always keeps playing
- If CamillaDSP aborts while playing through the tee, the Master turns the tee off, plays to the DAC
  only, and restarts the players (log: `DBA Master: CamillaDSP failed while playing through the DAC +
  AES67 tee ... Switching to the DAC only`). The tee stays off until Hydra Sound restarts.
- As before, if the tee cannot be opened at startup, playback goes to the DAC alone.
- When the AES67 sender records from an ALSA device (`arecord`) and that process exits, the exit code
  and its error message are now logged instead of failing silently.

## Logging for testing the new tee
- `DBA Master tee test: ok (DAC + AES67 copy opened; sink ...)` at startup, or the reason and a diagnosis.
- `AES67 TX tee: hydra-dba-tee[pid]: tee open: 96000 Hz, 2 ch, 32-bit` / `tee closed after ...: forwarded
  Xs of audio, dropped Ys` — one pair per CamillaDSP stream, from the sink.
- `AES67 TX tee: audio started ...` / `audio stopped (...) after Xs: N packets, largest gap between tee chunks`
  and a progress line every 60 s while streaming (packets, seconds of audio, peak level).
- A warning (once) if the DAC plays at a rate other than the AES67 link rate; that audio is not sent.
- Log download header: new `dba tee` section (tee state, startup/runtime failures, sink script, socket,
  sender source and receive counters).
