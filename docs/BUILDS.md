# Hydra Sound builds

Standard and Lite are new in v7.4 and have not been tried on hardware yet.

## Features

| Feature | Full | Standard | Lite | DBA Slave | AES67 Bridge |
|---|---|---|---|---|---|
| Spotify, Qobuz, AirPlay, DLNA, Bluetooth | Yes | Yes | Yes | No | No |
| Squeezelite, Google Cast, VBAN | Yes | Yes | No | No | No |
| AES67 receiver | Yes | Yes | Yes | Rear feed only | Yes |
| Line / S/PDIF / USB input | Yes | Yes | No | No | Yes |
| 2-channel DAC or HDMI output | Yes | Yes | Yes | Yes | Yes |
| Audio Path page (picture of inputs, outputs and cables; needs an interface with several outputs) | Yes | No | No | No | No |
| Focusrite panel (interface detected) | Yes | No | No | Yes | Yes |
| Multichannel and active crossovers | Yes | No | No | No | No |
| Volume control | Yes | Yes | Yes | Set from the Master | Yes |
| Room EQ / FIR | Yes | Yes | Yes | No | No |
| Mono and Speaker EQ | Yes | Yes | Yes | No | No |
| Double Bass Array (DBA) | Yes | Yes | No | Rear sub | No |
| Calibration wizards | Yes | Yes | No | No | No |
| Latency Test | Yes | No | No | No | No |
| Confidence tests | Yes | Yes | No | Yes | Yes |
| Test signals | Yes | Yes | Yes | Yes | No |
| Cluster Manager | Yes | Yes | No | Yes | Yes |
| IR remote, Home Assistant | Yes | Yes | Yes | No | Yes |
| Updates, backup, logs | Yes | Yes | Yes | Yes | Yes |
| Status screen on HDMI | Yes | Yes | Yes | Yes | Yes |

## Memory

| Build | Memory at idle | Recommended board RAM | Source of the figure |
|---|---|---|---|
| Full | about 540 MB | 2 GB or more | Measured on a Raspberry Pi 5 8 GB: all sources except Google Cast, squeezelite debug logging on |
| Standard | about 540 MB | 2 GB or more | Estimate: same services as Full |
| Lite | about 370 MB | 1 GB | Estimate from the Full measurement |
| DBA Slave | about 400 MB | 1 GB | Estimate: a Raspberry Pi 5 1 GB used 695 MB with v9.1.0, about 330 MB of it held by the receiver without being used (fixed in v9.2.1) |
| AES67 Bridge | about 290 MB | 1 GB | Estimate from the Full measurement |

The status screen on HDMI adds about 60 MB, only while a display is plugged in. If a box runs out of memory, Linux ends the status screen first, not the music.

Lite never compiles software on the Pi: if a prebuilt download fails, try again later. In Standard and Lite, a Scarlett that is chosen as the output is still set up automatically, but there are no Focusrite screens.

These are idle figures. Playback uses more. The Qobuz cache is also held in RAM: up to 256 MB, or 64 MB on Lite.

AES67 needs wired Ethernet.

## Install

Start from a fresh Raspberry Pi OS Lite (64-bit) image and follow [Quick Start](../readme.md#quick-start-raspberry-pi-4--5--arm64-sbcs), then run one of:

```bash
git clone https://github.com/danceden99-ops/hydra-sound.git
cd hydra-sound
sudo bash scripts/install.sh                          # Full
sudo bash scripts/install.sh --profile standard       # Standard
sudo bash scripts/install.sh --profile lite           # Lite (1 GB Raspberry Pi 5)
sudo bash scripts/install.sh --profile dba-slave      # DBA Slave
sudo bash scripts/install.sh --profile aes67-bridge   # AES67 Bridge
```
