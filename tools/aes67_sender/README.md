# Hydra AES67 Test Sender

A tiny Windows tool for testing Hydra Sound's **AES67 receiver**. It is not a virtual sound card: it sends a
1 kHz tone, pink noise or a WAV file as an AES67 (RTP multicast, L16/L24) stream, and gives you the SDP for Hydra.

## Use it

1. Download `HydraAES67Sender.exe` (GitHub Releases, or the *Build Windows AES67 Test Sender* workflow artifact).
   Windows SmartScreen may warn because the file is unsigned: *More info > Run anyway*.
2. Pick **Built-in sender** (nothing to install) or **FFmpeg** (uses your ffmpeg; it checks PATH and the usual install folders, then offers to
   **search the PC** for it, or you can pick the folder containing `ffmpeg.exe` yourself), choose the audio, and click **Start sending**.
3. In Hydra: Hydra's AES67 settings, enable it, then either
   * pick the stream from the **SAP** dropdown (keep *Announce with SAP* ticked), or
   * click **Copy SDP** here and paste it into Hydra's SDP box.
4. Hydra plays it when the stream arrives and releases the output 3 s after you click Stop.

* *Send from* must be the PC's address on the same network as the Pi (matters if you have Wi-Fi and Ethernet).
* A unicast Pi address as the destination works too, if multicast is blocked on your switch/Wi-Fi.
* There is no PTP clock; Hydra uses a jitter buffer, so this checks the receiver, not sample-accurate sync.
* WAV files: 16/24/32-bit PCM at 44.1/48/88.2/96 kHz (REW exports work). The stream takes the file's rate and channels.

## Run from source / build the exe

    python aes67_sender.py            # GUI
    python aes67_sender.py --cli --help

`build_exe.bat` builds `dist\HydraAES67Sender.exe` with PyInstaller. GitHub Actions does the same on every `v*` tag.
