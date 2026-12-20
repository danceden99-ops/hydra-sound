# Hydra Sound v6.3.1 (released as part of v6.4.0)

Detects, and logs as an error, when the rear DBA sub is being sent silence.

## Why
On the Master, the AES67 sender records the Master's post-DSP audio from the ALSA loopback (`hw:Loopback,1,1`). Nothing in Hydra Sound writes the Master's audio into the other end of that loopback (`hw:Loopback,0,1`), so on a stock install the sender transmits digital silence. The Slave still shows `Receiving 'AES67 stream'` with 0 packets lost, because the packets arrive. They just carry zeros. These checks make that visible. The fix itself (feeding the loopback) comes with the multichannel output work.

## New log lines
- **Master, AES67 sender:** it measures what it records, before encoding (the TX dither is never exactly zero). After 10 s of digital silence while a source is playing, it logs
  `ERROR app.audio.signal_monitor: AES67 TX (DBA link): only digital silence for 10 s while qobuz is playing. …` and names the likely cause. When audio returns it logs `audio present again`. The first audio after start logs `AES67 TX (DBA link): audio present (peak … dBFS)`.
- **Slave (any AES67 or VBAN receiver):** after 30 s of packets that carry only silence (lost-packet padding is not counted), it logs
  `ERROR app.audio.signal_monitor: [aes67] received audio: only digital silence for 30 s while receiving packets. …`
- **Master, its 10-second check of the Slave:** the Slave now reports the level it receives, so the Master's own log also shows
  `ERROR … DBA Slave 192.168.121.112 receives the AES67 stream but it is digital silence (45 s).`
  This works once both boxes run v6.3.1.

While the silence lasts, each error repeats every 5 minutes, so it stays in the rolling 500-line log. Anything below -96 dBFS counts as silence, so dither does not hide it.

## Interface
- Signal flow, Master's rear-slave line: shows `receiving silence (45 s)` with an amber dot, or `receiving AES67 · peak -14.2 dBFS`.
- **Fix:** that line (added in v6.2.0), the DBA wizard's link check and the Calibration plan's "AES67 RX" check looked for "RX" in the Slave's AES67 status, but a Slave reports `connected`. They showed the link as not receiving even when it was. They now accept `connected`.

## Upgrading
Install **v6.4.0** from **Maintain → Updates**, Slave first, then the Master. Play music for a minute, then save both logs.
