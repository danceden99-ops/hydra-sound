# Hydra Sound v6.0.0: the new web interface

v6 replaces the single-page settings UI with a new interface organised by what you are doing: **Listen**, **Configure**, **Calibrate** and **Maintain**. It is now the default at the box's address. The classic interface stays available at `/classic/` (safety fixes only) and will be removed in a later release.

## Highlights
- **Signal flow home page** and a phone-friendly **Now playing** (volume, mute, Room EQ, lock).
- **One Apply bar for every setting.** Edits wait until Apply, each one says what it does (*live*, *restarts audio*, *restarts source*, *restarts sync*, *network change*), and everything is applied in one request (`POST /api/v2/apply`). An invalid value applies nothing and names the field.
- **Calibrate**
  - **Calibration plan**: the four stages of the DBA & FIR procedure, with live checks and "out of date" when an earlier stage changes.
  - **DBA wizard**: link check, room & subs, prepare, measure (Method 1/2), REW analysis, live null with the false-null check, verify & save.
  - **Room EQ wizard**: REW filters, auto-EQ or FIR; shows the FIR latency added to the rear delay.
  - **Test signals**: f1 / 2·f1 tones, band-limited pink noise, your WAV files.
- **Temporary-settings ledger.** Anything a calibration changes for a while (rear delay/trim/polarity, Room EQ bypass, measurement volume, and the physical steps you must undo) is recorded with its normal value and put back. Both interfaces show a banner with **Restore now** until it is.
- **Guards from the procedures.** The analyzer will not overwrite live-nulled delay/trim without confirmation, and a FIR measurement cannot be marked while Room EQ is on (no double EQ).
- **Rear-delay budget.** Shows how the rear delay is made up: travel time + FIR compensation − link offset − DAC latency + tuning.
- **Settings search.** Press **Ctrl K** (or `/`) to find any setting; it opens the page and highlights the field.
- **Generated settings.** New config options appear automatically in the forms (marked *auto*).
- **Maintain**: Updates, Backup, Logs & health and System (incl. Wi-Fi, OS tuning, SSH, power) in the new UI.
- **Qobuz** now shows the playing song's title, artist, album and artwork.

## Upgrading
- Install v6.0.0 from **Updates** (classic: System → Releases) or with git on the box. Settings are kept.
- **Config format 2.** The first start migrates `config.json` to output buses (Bus 1 = your current output) and keeps the old file as `config.json.v1.bak`. Sound and settings are unchanged; the classic UI and API keep working.
- **Interface.** Boxes that never chose an interface open the new one. To keep the classic one, choose it in **Maintain → System → Interface** (or open `/classic/`); that choice is remembered.
- New state file `calibration.json` beside `config.json` (calibration ledger and plan).

## Rolling back
Install v5.0.2 from Updates. The v5 code reads the classic sections that v6 keeps in `config.json` as a mirror, so settings carry back.

## Not yet verified on real hardware at release time
The new interface was tested end-to-end in a browser against the real backend (185 automated checks across all three install profiles), but not on a Pi with a rear DBA node, REW and a real FIR. Please report anything odd with the log download from **Logs & health**.
