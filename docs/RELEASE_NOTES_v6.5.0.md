# Hydra Sound v6.5.0 (draft)

Draft written before tagging; the owner decides the final version number and tags. Not yet tested on the real Master/Slave pair.

## DBA wizard
- **Skip measuring.** In step 4 (Measure) tick *I already have my REW measurements: skip measuring*. The stepper shows `4. Measure (skipped)`.
- **Stored sweeps.** Step 5 (Analyze) lists the REW sweeps already kept on the box and offers **Analyze the stored sweeps**. Uploading files still works and replaces the stored ones. API: `GET /api/dba/sweeps`; `POST /api/dba/analyze` with `use_saved`.
- **Feet by default.** Room dimensions in the wizard are in feet. **Maintain → System → Length unit** switches to meters. Values are still stored in metres.

## PTP clock fix (Master)
- The Master's `phc2sys` now runs with `-O 37`, so the clock on the wire is TAI. Before, a software-timestamping Slave ended up exactly 37 s behind the Master (`date -u` on both boxes in the v6.4.0 test, twice).
- `Started linuxptp`, the `ptp4l` command and the `phc2sys` command are logged with the interface actually used (`end0`, not the configured `eth0`).

## Diagnostics for the open DBA problems
Maintain → Logs & health → Download log now starts with a **DBA / PTP diagnostics** block:
- this box's UTC time and the kernel's TAI-UTC offset, and the paired box's clock difference;
- the running `ptp4l`, `phc2sys`, `camilladsp`, `aplay`/`arecord` processes and their arguments;
- the `ptp4l` config, `pmc` TIME_PROPERTIES_DATA_SET / TIME_STATUS_NP / PARENT_DATA_SET / CURRENT_DATA_SET, and `ethtool -T`;
- the ALSA loopback substream states, which processes hold `/dev/snd/pcm*`, `/etc/modprobe.d/hydra-aloop.conf` and `/etc/asound.conf`, and the CamillaDSP `devices` section.

New `GET /api/dba/clock` returns the box's clock for that comparison.

## Volume safety
- **Volume: Disabled** always shows a warning to set the listening limit downstream (preamp, amplifier or receiver), on every output type, not only USB.
- Switching from *Disabled* to *Hardware* or *Software* now lowers the maximum volume to the safe value (70% logarithmic, 25% linear), as hardware-to-software already did.
- The CamillaDSP speaker-protection mute is now applied only to USB DACs, matching the "unmute" confirmation banner. Before, a non-USB output with volume disabled and DSP active could be muted with no way to unmute it.
- `POST /api/volume/confirm-usb-disabled` returns 409 unless the volume mode is Disabled.
- `PUT /api/config/renderers` runs under the volume lock.
- **Hardware mixer failure while playing now fails safe.** The volume switches to Software (CamillaDSP), the maximum volume drops to the safe value, a WARNING is logged, and the GUI shows a banner and a message until you pick a volume mode again. Before, bypass mode left the audio at its last level.

## Known open
- **The rear sub still receives silence** (the Master's CamillaDSP does not write to `hw:Loopback,0,1`). Not fixed here; the new diagnostics are meant to confirm the cause on the hardware first.
