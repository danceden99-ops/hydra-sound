# Hydra Sound v6.1.1

Fixes from the first `v6.1.0` boot on the Master / rear Slave pair, plus a clearer signal-flow page.

## Fixes
- **Rate matching no longer runs on a DBA Slave** (`PR #23`). On the Slave it switched on right after boot, before PTP had locked, and kept cycling; the audio dropouts seen on the Slave happened within about a second of it switching on. It is now off for every PTP-synced node, locked or not. Standalone AES67 and VBAN keep it (setting `rate_match`, on by default).
- **CPU guard for rate matching.** If correcting needs more than 40% of real time on a slow CPU, it switches itself off for that stream and logs a warning. The session summary now logs correction episodes, seconds spent correcting and the peak load.
- **bluealsa update "Text file busy"** (`PR #23`). The update copied over a running binary and failed; it now copies to a temporary name and renames it into place.

## Interface
- **Signal flow** (`PR #24`)
  - The page uses the full width. The selected block's settings panel opens underneath the flow, only when a block is clicked (click it again to close). On a tablet the flow was squeezed into a narrow column and stacked vertically.
  - **DBA/PTP status line** under the source chips on a master or rear slave, for example `Rear slave · PTP SLAVE_LOCKED · offset 32209 ns · PTP Deterministic`.
  - **Stream lock box** now shows which source holds the output and the rule for a second source (`Qobuz Connect holds output`, `paused · releases in 42 s`, `USB input locked`). It used to reflect only the USB-priority flag, so it said "Free" while something was playing.
  - The Source panel no longer repeats Now playing; it links to Now playing and Configure → Sources.

## Not verified on hardware
The rate-matching change and the CPU guard have not been measured on an ODROID-C2 or a Pi. If a VBAN or standalone AES67 receiver misbehaves, set `renderers.vban.rate_match` or `renderers.aes67.rate_match` to false first.

## Upgrading
Install **v6.1.1** from **Maintain → Updates** (classic: **System → Releases**) or with `git pull` on the box. All settings are kept.
