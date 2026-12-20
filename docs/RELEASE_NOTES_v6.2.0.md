# Hydra Sound v6.2.0

The v2 interface now has the features the classic interface still had that it lacked, a fix for the Slave's web page freezing during an update, and Master/Slave status on the signal-flow page.

## Fixes
- **Installing a release no longer freezes the web server** (`PR #27`). The download ran inside the server's main loop, so a slow or stalled `git fetch` (up to 2 x 180 s) blocked the API. On the DBA Slave the Master reported it unreachable for about 4.5 minutes during the v6.1.1 install. It now runs on its own thread. Audio was not affected.

## Signal flow (`PR #26`)
- More space between the source chips and the DBA/PTP banner.
- On a **master**, a second line shows the paired rear slave: connected, PTP in sync with its offset, whether it is receiving AES67, and the round-trip time. A green dot means connected, locked and receiving; amber means offline, unlocked or not receiving. It is based on the Master's own 10-second check of the Slave, so it can lag a few seconds. It shows the Slave's IP address (there is no stored name).

## v2 interface: parity with classic (`PR #28`)
- **Configure -> Sources, Line / S/PDIF / USB input:** Activate Input (Override) / Release to Streaming, Refresh capture devices, a live status line (mode, rate, bits, AES67 packets sent), S/PDIF disabled on analog-only interfaces (such as the Scarlett Solo USB), and sample rate / bit depth disabled while S/PDIF is selected.
- **Configure -> Network & sync, DBA actions:** Run PTP confidence test, Apply DBA to master and slave, Disable and clear DBA filters (master); Exit slave mode / switch to full mode (slave).
- **Calibrate -> Room EQ:** a 20 Hz - 20 kHz response preview in the filter editor and in the wizard's import, turn-on and verify steps. FIR presets show a note instead.
- **Speaker-protection banner:** a USB DAC with Volume mode = Disabled stays muted until confirmed. A red banner with the confirm button now stays on every page until you do, instead of only the one-off prompt after Apply.
- **Maintain -> Updates:** the VBAN "upstream newer, review" notice and a firmware **Check again** button.

## Not verified on hardware
The new buttons were tested in a browser against mocked responses only. Activating the input, DBA apply/clear and exit-slave have not been run on a Master or Slave. Still open from v6.1.1: whether the Slave applies the rear DBA filters (its health lines show CamillaDSP not running), the Slave's idle CPU, and the roughly 10 s of silence on Qobuz when the next track has a different sample rate.

## Upgrading
Install **v6.2.0** from **Maintain -> Updates** (classic: **System -> Releases**), Slave first, then the Master. All settings are kept.
