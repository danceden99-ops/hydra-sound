# Hydra Sound

**Headless, Bit-Perfect Audiophile Network Audio Renderer for Raspberry Pi 4/5 & ARM64 SBCs**

Hydra Sound turns a Raspberry Pi 4, Raspberry Pi 5, or compatible ARM64 SBC (such as Hardkernel ODROID-C2 running Armbian/Debian 13) into a discoverable, high-resolution LAN audio renderer with a modern Web GUI, **Dynamic Bypass** bit-perfect ALSA output, optional 64-bit float DSP (32-bit+ software volume & Sinc/SoX resampling), IR remote control (FLIRC USB & GPIO), PTP-synchronized Double Bass Array (DBA) support, and modular streaming protocol adapters.

> **Primary Goal:** Highest possible sound quality via bit-perfect ALSA hardware pass-through (`hw:X,Y`) by default.

---

## Web interface

![Hydra Sound web interface: the Signal Flow page of the Full build, with the menu on the left and the path from source to output](docs/images/signal-flow.png)

*The Full build, **Listen → Signal Flow**: the path from source to output, the rear DBA branch, delays, enabled sources and clock status. The menu differs a little between builds and versions.*

Open `http://hydrasound.local/`. Organized as **Listen** (Signal Flow, Now Playing), **Configure** (Sources, Output & DSP, Network & DBA, Cluster Manager, Remote & HA), **Calibrate** (Calibration Plan, DBA Wizard, Subwoofer Tuning, Room EQ Wizard, Test Signals, Latency Test, Lip Sync) and **Maintain** (Updates, Backup, Logs & Health, Confidence Tests, System). Press **Ctrl K** to search every setting. Edits are collected in an Apply bar that says what each change does before anything is applied. Calibration help links open offline local copies served at `/help/<doc>.md` (synced automatically on app updates). See [docs/dba_and_fir_calibration_procedure.md](docs/dba_and_fir_calibration_procedure.md).

The interface also includes:
- **Audio Path** — **Configure → Audio Path** shows what plays where. **What plays** draws your real settings as a picture: each input, the outputs it plays on, the socket, the cable and the speaker, with the filters and levels of the part you click. Its controls open underneath (crossover, speaker EQ, delay and level for a speaker; routing and the line input for an input), with the same checks and Apply bar as on Output & DSP. It follows the DSP profile in use, can preview another one without switching, and marks changes you have not applied yet. **Cables and ports** draws a saved layout: each box's sockets with numbered cables to tick off. Tick **My system is wired like this** on a layout and Hydra warns when a setting does not match the wiring, for example a tweeter output on the woofer socket. It comes with the layouts **Current** and **Planned 16i16** as examples, and exports and imports layout files (without room tuning). The page is in the menu when an interface with several outputs is connected or Multichannel is on; a switch under **Output & DSP → Multichannel** shows it always. It changes no audio setting, except for its **Switch to this profile** button.
- **Interfaces that set themselves up** — choose a Scarlett 16i16 or 6i6 as the output device like any DAC. Hydra connects its jacks, silences its internal mixer and shows a small box: Ready, or what is wrong. Its own routing and mixer are behind **Expert**.
- **One switch for the line input** — **Configure → Sources → Line / USB input**: pick what is connected (front or back jacks, S/PDIF coax or optical) and switch it on. The interface follows a digital source's clock while it plays.
- **Subwoofer Tuning (Full build)** — **Calibrate → Subwoofer Tuning** measures every subwoofer by itself with a microphone on input 1 of a Scarlett 16i16 (4th Gen), then works out delays, levels, polarity and up to three EQ cuts for the front subs and the rear DBA sub together. Movies can have their own subwoofer settings, tuned for two seats, with a check of a third one. Apply, check with a sweep, or undo. Woofers and tweeters get no test sound, and a big STOP button ends the sound at once. No REW needed; the free REW can be used to compare. See [docs/SUBWOOFER-TUNING.md](docs/SUBWOOFER-TUNING.md).
- **MIMO-EQ for music (Full build, optional)** — the last step of Subwoofer Tuning gives every subwoofer one FIR filter from left and one from right, worked out together from sweeps at several places around the seat, for more even bass that dies away faster. Main speakers are not filtered; movies keep the normal tuning. Simulated only so far. See [SUBWOOFER-TUNING.md](docs/SUBWOOFER-TUNING.md).
- **Latency Test** — **Calibrate → Latency Test** measures the delay from line input to output. A Scarlett 16i16 (4th Gen) measures itself with your real settings, without a cable, and with a few cables also its converters, a DAC on S/PDIF, the optical link, a second 16i16 and the AV receiver's center ([docs/LATENCY-TEST.md](docs/LATENCY-TEST.md)). Any other interface is measured with a second USB interface and two cables. Your settings come back afterwards. Measured on a Raspberry Pi 5 with a Scarlett 16i16 at 48 kHz: about 23 ms in Lowest, 41 ms in Low and 72 ms in Standard.
- **Audio Path Check** — **Maintain → Confidence Tests** checks that what leaves CamillaDSP is what your settings say. Test signals go through the box's real settings, start script and CamillaDSP into memory, and the result is compared with a separate calculation from the settings: routing, crossovers, EQ, FIR, levels, polarity, delays, bass at the tweeters, noise, clipping at the maximum volume, and the volume a stream starts with. Nothing goes to a speaker, so the amps can stay on, and music keeps playing. It also checks a rear DBA box or a follower. It does not check cables, DACs or the line input (the loop tests below do). With DSP off it reports bit-perfect playback.
- **Output checker** — reads every speaker setup that Hydra Sound makes and says when one looks unsafe: no maximum volume, a missing crossover or low cut, bass at a tweeter, a boost or level that is too high, sound on an output that should be silent. It only reports, until you turn on "Stop unsafe setups" on that box: then an unsafe setup starts muted. See **Maintain → Confidence Tests**, or look for `[output check]` in the log.
- **16i16 loop tests** — **Maintain → Confidence Tests**, with a Scarlett 16i16 (4th Gen) connected. Hydra plays and the 16i16 records what really comes out. Choose the tests to run:
  - *No cable:* the loop inside the 16i16 (ALSA, plugin, CamillaDSP and USB at real speed, compared sample by sample), sample rate changes, and the line input path with its profile and LFE (in memory).
  - *With a cable:* S/PDIF bit by bit, each output socket (right speaker channel, no bass at a tweeter's socket), analog sound quality (noise, hum, distortion, response), and the timing of the rear box's DAC. Hydra lists which cable goes from which socket to which, and waits at each step. Any step can be left out.
  - *Safety:* a warning names the outputs that will be muted. Every output of the 16i16 is off for the whole run, except the one socket under test, and everything is put back afterwards, also after a power cut.
- **Confidence Tests** — **Maintain → Confidence Tests**, on the cluster Leader, checks the link to a Follower for 30 seconds, 5 minutes or 1 hour. The AES67 network loop sends a stream like the one for the rear box, counts lost, damaged and late packets (over 32 ms) and times the round trip while music keeps playing. The ADAT loop (two Scarlett 16i16s, an optical cable each way) stops playback, checks every sample, then puts routing, line input and profile back. Also includes the **FIR load & thermal test** (`1 min` / `5 min`, continuous 2-ch 65,536-tap FFT convolution in memory with speakers muted) and the combined **Stress test** (`1 min` / `5 min` / `60 min`, running Audio Path Check, FIR load & thermals, AES67 loop, PTP clock, USB to the 16i16 and the ADAT link simultaneously with live result updates; what cannot be tested is marked "Not tested"). The **USB test with the 16i16** (`5 min` / `1 hour` / `8 hours`) checks every sample on the way inside the 16i16, without a cable or a second unit.
- **Multichannel & Active Crossovers** — up to 2 inputs and 4 output buses (local or AES67) with per-bus crossovers and tweeter protection ([docs/MULTICHANNEL.md](docs/MULTICHANNEL.md)). While Multichannel is on, **Signal Flow** and its settings warn about setups where streaming music cannot play (channel count or rate the device cannot open, device missing, streaming not routed) or is not ideal (some rates will not play, resampling, rear DBA feed off, only one stereo output).
- **DSP Profiles & Latency Modes** — per-profile `standard` / `low` / `lowest` CamillaDSP block sizes for Music (FIR) vs. Home Theater (IIR).
- **Focusrite Scarlett Graphical Console** — supports **Solo (3rd Gen)**, **6i6 (2nd Gen)**, and **16i16 (4th Gen via `fcp-server`)** with Overview & Presets, Snapshot Save/Load/Download/Upload JSON, interactive SVG Routing Patchbay, Mixer Matrix with stereo-link, I/O Channel Strips, and live Level Meters. You can set every control; Hydra Sound asks first when a change could harm speakers or equipment or looks wrong (another source on an output, a large jump in level, 48 V, the clock source, the digital mode), and logs what you confirm.
- **Cluster Manager** — multi-unit LAN Leader/Follower discovery, clickable follower `ip:port` links, remote `Update app`, and automatic profile linkage/propagation. Each follower also shows its audio output device as **Ready** or **Error** (not connected, or the AES67 receiver cannot play), and the Leader writes it to its log when it changes (`[cluster] follower status:`). The follower needs a version with this too; older ones show "not reported".
- **Consolidated `Network name`** — one RFC-1123 name set in **Configure → Network & DBA** drives `.local`/SSH, all 7 streaming renderers, and Cluster Manager.
- **Discrete IR Commands** — `Volume +/−`, `Mute (toggle)`, discrete `External Input ON/OFF`, and discrete `Profile: Music / Home Theater / Custom`.
- **Follower output status** — the Cluster page shows each Follower's audio output and Ready or Error.
- **Two Scarlett 16i16s over ADAT** — a second unit in another room brings the AV receiver's front pair and LFE to the Master and plays the subwoofer feed coming back, with its own Hydra box watching it ([docs/TWO-16I16.md](docs/TWO-16I16.md)). Not yet tried on two real units.
- **Mute rear** — **Configure → Network & DBA** on the DBA Master switches the rear subwoofer's sound off and on. It stays muted until you unmute it; both boxes need this version.
- **PTP clock test & standalone PTP slave** — **Maintain → Confidence Tests** scans for running followers and DBA slaves that use PTP and checks the clock of the one you pick. Standalone boxes can also slave their clock to the grandmaster (`ptp.follow_grandmaster` under **Configure → Network & sync → PTP clock**) without enabling DBA slave mode.
- **Status screen on HDMI** — plug a monitor or TV into any box and it shows what plays, the signal path with the name of the active FIR filter, the volume and the state of every box. All boxes show the main box's status. No touch or mouse. After 10 quiet minutes a moving sentence protects the display. See [docs/STATUS-SCREEN.md](docs/STATUS-SCREEN.md).
- **Network remote buttons** — every IR action is also `POST /api/remote/<action>` (no body), for Sofabaton X2 and other IP remotes. Setup: [docs/SOFABATON.md](docs/SOFABATON.md).
- **Read-Only AVR Calibration Helper** — optional alternate workflow in **Calibrate → Calibration Plan** for **Yamaha (RX-A/RX-V, auto-detects `Pattern_Sel`)** and **Denon/Marantz** AVRs: **Read current settings** shows Lip Sync mode and delay, speaker distances and (Yamaha) YPAO and sound settings without saving anything; the other steps read speaker distances and Lip Sync and show a Before/After summary table for manual entry. It never writes to the AVR.
- **Lip Sync with an iPhone (Full and Standard, optional)** — **Calibrate → Lip Sync (iPhone)** measures at your seat how early or late the sound is, from a phone video of a test clip. It covers the whole chain from player to screen and speakers, compares every start with the broadcast limits for each player, frame rate and sound format, and shows the delay to enter in the AV receiver or in mpv, or says why no delay is enough. It can start the clip on a Jellyfin player, watch the picture through an HDFury, and give mpv the right delay for each film through a small script. See [docs/LIP-SYNC.md](docs/LIP-SYNC.md).
- **Weekly Health & Utilization Digest** — **Maintain → Reporting** (Full/Standard builds): RAM-first weekly telemetry, deterministic **GREEN / YELLOW / RED** HTML + plain-text email digest, preferred **Direct SMTP** delivery (`secrets.json`, mode `0600`), Home Assistant notification bridge, **Send Email Report Now** button with full SMTP/delivery logging, optional IDLE-only auto-run of safe network confidence tests (`ptp` & `aes67` only), opt-in rate-limited critical alerts, and best-effort flash-wear probes.
- **Home Assistant REST Push & MQTT Auto-Discovery** — **Configure → Remote & HA**: pushes playback/profile/health entities to HA's REST API, plus zero-dependency **MQTT 3.1.1 Auto-Discovery** (enabled by default once a broker host is set) so Hydra Sound appears as a full Device card under **Settings → Devices & Services → MQTT**. See [docs/HOME_ASSISTANT_API_GUIDE.md](docs/HOME_ASSISTANT_API_GUIDE.md).
- **Lengths** (DBA wizard room dimensions) default to **feet**; switch to meters under **Maintain → System → Length unit**.

---

## Features

- **Audio Output Selection & Capabilities:** Selectable via Web GUI between **USB DAC**, **HDMI**, or built-in audio interfaces (note: Raspberry Pi 5 has HDMI and USB/HAT only), with live **Show Device Capabilities** (`hw_params` & ALSA mixer probing). Selecting an output device automatically probes its `Playback:` rates and bit depths, disables unsupported resampling choices, and marks the highest-quality rate and bit depth with `★ Recommended`.
- **Test Tone & REW Test Files:** On the Audio tab, play the built-in 440 Hz tone or **upload WAV files made with REW's signal generator** (pink noise, measurement sweeps, etc.) and pick one from the **Test Signal** drop-down. Up to **10 files** with unique names (case-insensitive; duplicates are refused until you delete one) are stored in a `test_tones` folder next to `config.json`. Accepted files are mono or stereo, 16/24/32-bit PCM or 32-bit float (including WAVE_FORMAT_EXTENSIBLE), 8 kHz – 384 kHz, up to 50 MB each; files are validated on upload and playback stops on the Stop button or when the file ends.
  - **Same path as normal audio:** test files play through the live pipeline target, so the current **resampling**, **volume mode**, **max-volume limit** (including `HYDRA_HARD_MAX_VOLUME`), **Room EQ/FIR** and USB speaker protection all apply. If the output device rejects a file's format or rate, the error from `aplay` is shown in the UI.
  - **Safe by default:** test playback volume is capped at **50 %**. Tick **Allow test volume above 50 %** to use your current volume instead; it is still clamped to the max safety volume. In *Volume: Disabled* mode (no volume control) a confirmation warns that the signal plays at its own level, so set REW's output level conservatively.
- **Dynamic Bypass Audio Pipeline:**
  - **Bit-Perfect Mode (Default):** When Resampling is off and Volume is set to *Disabled* or *Hardware*, audio streams bypass all mixing and DSP directly to ALSA `hw:X,Y` (automatically resolving ALSA card IDs and `plughw`/`hdmi` IEC958 framing for Raspberry Pi `vc4-hdmi` outputs), matching the source bit depth, sample rate, and channel count bit-for-bit.
  - **DSP Mode (Optional):** When *Software Volume*, *Resampling*, or *Room EQ* is enabled, streams route through `alsa_cdsp` (or `snd-aloop` fallback) → **CamillaDSP 4.x** (64-bit floating-point internal processing) with selectable target sample rate (44.1 kHz – 384 kHz), bit depth (16/24/32-bit, `S24_3_LE` / `S24_4_RJ_LE` for 24-bit), `Synchronous` FFT resampling in `alsa_cdsp` mode (the GUI **Resampling Algorithm** profile applies to `AsyncSinc` in Loopback fallback and USB Bridge modes), and dynamic per-rate chunking.
    - **Own build of the `alsa_cdsp` plugin:** Hydra compiles `scripts/native/pcm_cdsp.c` on the box, once. It fixes 10 seconds of silence between Qobuz tracks with different sample rates, and silence for the rest of a track after a short interruption. If it can't be built, the installed plugin is used and the log says so.
    - **Seamless Room EQ changes:** switching Room EQ on/off or loading a different EQ/FIR profile while a stream plays no longer drops the stream (no need to re-cast from Qobuz etc.). Hydra fades the master volume to silence, swaps only the EQ/FIR filters inside the running CamillaDSP (output device, sample rate and format are untouched), waits until CamillaDSP is running again and fades back up to your volume, still limited by the max-volume setting. It needs *Software Volume* with `alsa_cdsp`; with hardware volume or if the swap fails, Hydra falls back to the previous behaviour (restart the renderers), which also restores the volume.
- **Supported Streaming Protocols:**
  - **Spotify Connect** (`go-librespot` primary with `librespot` fallback) — Zeroconf or username/password auth, Now Playing album art, and bidirectional Spotify app volume sync.
  - **Qobuz Connect** (`pibuz`) — Native LAN discovery & Hi-Res FLAC up to 24-bit/192 kHz via direct ALSA backend.
  - **Apple AirPlay 1** (`shairport-sync`) — Lossless 16-bit/44.1 kHz ALAC.
  - **DLNA / UPnP** (`gmrender-resurrect`) — Bit-perfect Hi-Res PCM/FLAC. Each unit advertises its own stable device UUID (derived from `/etc/machine-id`, so it survives renames and restarts and two Hydra units on one LAN no longer look like the same renderer), and play/pause/stop events are retried if delivery to the app fails so a lost "stop" cannot leave the stream lock stuck. The DLNA control point's own volume slider is applied in software by GStreamer and is not synced with Hydra's volume; leave it at 100 %.
  - **Slimproto player** (`squeezelite`, optional, **off by default**) — Hydra Sound shows up as a Squeezebox player for **Lyrion Music Server (LMS)**, **Music Assistant**, and **[swyh-rs](https://github.com/dheijl/swyh-rs)** (which speaks Slimproto directly and needs no Lyrion server). Bit-perfect FLAC/PCM up to 32-bit / 768 kHz written straight to the DAC, plus optional **DSD over PCM (DoP)**.
    - **Using it:** enable it on the **Services & Updates** tab. With a server on the LAN the player is found automatically (or enter `host[:port]`); then pick **Hydra Sound** as the player in Lyrion / Music Assistant. With swyh-rs, choose the *Slimproto* output and select Hydra Sound.
    - **Volume:** squeezelite applies the server's player volume in software on top of Hydra's volume. For bit-perfect playback set the player to **fixed 100 % volume** in your server (in Lyrion look for the fixed-output / digital volume setting under *Player Settings → Audio*; the exact label varies by version). Hydra logs a warning when the server lowers it.
    - **Player identity:** the player's MAC address is derived from `/etc/machine-id`, so Lyrion keeps its name, settings and sync group across restarts, and Ethernet/Wi-Fi changes.
    - **Stream Lock & Now Playing:** takes part like any other renderer (play/pause/stop, incoming codec and sample rate). The DAC is released after the idle time you set (default 5 s). Track titles and cover art come from the server, not from the audio stream, so Now Playing shows the codec and rate only.
    - **Not synced:** Hydra's volume is not pushed back to the server, and squeezelite's multi-room sync is not exposed in the GUI.
    - **Updates:** squeezelite publishes no GitHub Releases, so Hydra compares the installed build number (`squeezelite -t`) with upstream `master` and shows **Update available** on the Services tab. Nothing updates silently: one click installs the prebuilt bundle if it already carries the newest build, otherwise builds upstream from source on the Pi (a few minutes). The previous binary is kept as `/usr/local/bin/squeezelite.prev` and a binary that fails to start is rolled back automatically. A weekly GitHub Action (`squeezelite-upstream`) fails when upstream moves past the build pinned in `scripts/modules/squeezelite.pin`, which is the cue to review and bump the release bundle.
  - **VBAN Receiver** (built in, optional, **off by default**) — Receives uncompressed network audio from Voicemeeter or any [VBAN](https://github.com/quiniouben/vban) emitter on the LAN (PCM 8/16/24/32-bit integer or 32/64-bit float, 6 kHz – 705.6 kHz). Enable it on the **Services & Updates** tab, then in the sender set the destination IP to Hydra Sound, the same UDP port (default `6980`) and the same stream name.
    - **Settings:** UDP port, stream name (max 16 characters; empty accepts any), optional **sender IP** filter, and a **network buffer** (20–1000 ms) that absorbs network jitter at the cost of delay.
    - **Integrates like any other renderer:** joins the Stream Lock (it waits while another source plays and takes over when the output frees, without stealing it in *Last-Wins* mode), appears in Now Playing with its sample rate and bit depth, and uses the current resampling, volume (max-volume limit), Room EQ and USB speaker protection settings.
    - **Robust streaming:** lost packets are replaced by silence to keep timing, late/duplicate packets are dropped, sample-rate or format changes are followed automatically, and the DAC is released after 3 s without packets. Streams with more than 2 channels play channels 1–2. There is no adaptive resampling, so very long streams may see an occasional tiny glitch from sender/DAC clock drift (logged).
    - **Security:** VBAN has no authentication. Keep it on trusted networks or set a sender IP.
    - **Upstream tracking:** the receiver is implemented inside Hydra (nothing to install or update). The Services tab shows a banner, and the module list a *Upstream newer - review* row, when `quiniouben/vban` publishes a release newer than the one Hydra was last reviewed against; a weekly GitHub Action also compares the protocol against the upstream header.
  - **AES67 Receiver** (built in, optional, **off by default**) — Receives AES67 / RTP network audio (L16 or L24 PCM, 44.1–192 kHz) from Dante devices in AES67 mode, RAVENNA, Livewire+ and other AES67 gear. It needs no kernel module or PTP daemon: it joins the stream's multicast group and plays it through the normal output path.
    - **Choosing a stream:** paste the stream's **SDP**, pick one from the list of streams **announced on the network (SAP)**, or enter the multicast group, port, encoding, sample rate and channel count by hand. Optional **sender IP** and **network interface** (for multi-NIC setups), and a **network buffer** (10–1000 ms).
    - **Discovery & stream following:** SAP announcements (224.2.127.254:9875) fill the stream list and expire after 10 minutes without a refresh. The receiver validates the sender IP (if set), RTP payload type and frame size, follows a single sender (SSRC) and ignores a second one while the first is active. Settings are checked when saved and a clear "Not saved: …" message explains a rejected SDP.
    - **Startup note:** with DSP active, CamillaDSP takes a few seconds to start when a stream begins, so the first seconds of a stream can be skipped while the buffer catches up (logged as a jitter-buffer overrun). This is the same for VBAN.
    - **Same integration as VBAN:** Stream Lock (waits while another source plays, never steals the output in *Last-Wins* mode), Now Playing with rate and bit depth, current resampling, volume (max-volume limit), Room EQ and USB speaker protection. Lost packets are detected from the RTP timestamps and replaced by silence; duplicate/late packets are dropped; the DAC is released after 3 s without packets. Streams with more than two channels play one stereo pair (choose the first channel in the settings).
    - **Limits & PTP modes:** Standalone AES67 listening uses a jitter buffer with **no PTP clock lock** (for general listening; an occasional tiny glitch from sender/DAC clock drift is logged). For **sample-synchronous, PTP-locked AES67** (such as the Master/Slave DBA workflow), Hydra Sound uses `linuxptp` in either **hardware PTP** mode (supported on the **Raspberry Pi 5** series via `/dev/ptp0`) or **software PTP** mode (automatic fallback on boards without a PHC, such as Pi 4 or ODROID-C2) — see [PTP Hardware vs. Software & Expected Accuracy](#ptp-synchronized-double-bass-array-dba-workflow). Only L16/L24 over IPv4 RTP/AVP is supported; AM824/L32, IPv6 and encrypted/SRTP streams are rejected with a message. **Do not run AES67 multicast or PTP over Wi-Fi** — wireless latency and jitter are far too high for reliable lock and dropout-free playback; use wired Ethernet. AES67 has no authentication: keep it on trusted networks or set a sender IP.
  - **Google Cast** (`shanocast`) — *Optional, disabled by default in Web GUI.*
  - **Dante AVIO USB / USB Audio Capture Input** (built in, optional, **off by default**) — For **hardware IEEE 1588v2 PTP-locked Dante and AES67** audio input, connect an **Audinate Dante AVIO 2x2 USB Adapter** to the Pi and route it through Hydra Sound's CamillaDSP `AsyncSinc` (`enable_rate_adjust`) capture-to-playback bridge so the Dante PTP clock and your DAC's local clock stay synchronized with zero slips.
    - **Recommended Dante USB adapters (only one needed):**
      - **Audinate Dante AVIO 2CH USB-C I/O Adapter (`ADP-USBC-AU-2x2`)** — 2x2 channels, 24-bit / 48 kHz, driverless Linux `snd-usb-audio`, PoE or USB-bus powered (PoE switch recommended for galvanic isolation).
      - **Audinate Dante AVIO 2CH USB-A I/O Adapter (`ADP-USB-AU-2x2`)** — Identical 2x2 / 48 kHz UAC audio engine with an integrated USB Type-A connector.
      - *Not compatible for USB capture:* Analog Dante AVIO adapters (`ADP-DAI-AU-1X0`, `ADP-DAO-AU-0X1`) and the Dante AVIO Bluetooth adapter (`ADP-BT-AU-2X1`) have no USB audio interface.
    - **Using it:** enable **Dante AVIO USB / USB Audio Capture Input** on the **Services & Updates** tab (auto-detects Dante AVIO or pick a USB capture device), save, and click **Route Input**. Joins the Stream Lock, Now Playing, Room EQ/FIR, and Volume safety limits.
  - **Bluetooth A2DP Receiver** (`bluez-alsa`, optional, **off by default**) — Turns the Raspberry Pi's onboard Bluetooth radio into a local A2DP sink without PulseAudio or PipeWire, supporting **SBC**, **SBC-XQ** (up to 551 kbps), **aptX**, **aptX HD** (24-bit / 48 kHz), and **AAC** (aptX Low Latency is not supported on Pi Bluetooth).
    - **Installing & using it:** click **Update Available / Reinstall** on the **Bluetooth (A2DP)** row under *Installed Modules & Upstream Releases* in **Services & Updates** (or run `sudo bash scripts/modules/update_bluealsa.sh`) to compile `bluez-alsa` with `libopenaptx` and `libfdk-aac`, then enable **Bluetooth A2DP Receiver**, save, and click **Pair Device (60s)**. Uses Dynamic Bypass when DSP is off. On Pi 4/5, wired Ethernet or 5 GHz Wi-Fi is recommended to avoid 2.4 GHz RF contention with Bluetooth.
- **USB DAC Hotplug & Stable Identity (`pyudev`):**
  - Matches USB DACs by USB serial number and ALSA card ID rather than fragile numeric `hw:X,0` indices across reboots or replugs.
  - Automatically mutes and stops renderers on USB DAC unplug, and safely re-arms speaker protection + restores the pipeline on replug.
  - Waits a few seconds for a DAC that has just powered up to settle, restores one that was off when Hydra started, and logs its USB state (`[dac]` lines).
- **Configurable Stream Lock & Soft Release:**
  - **Stream Lock Policy** (configurable in the **Renderers** tab):
    - `Preempt When Paused` *(Default)* — Protects active playback, while allowing another renderer to take over immediately as soon as the current stream is paused.
    - `Last-Wins (Auto-Switch)` — Pressing Play on any renderer immediately takes over the output.
    - `Strict (First-Come-First-Serve)` — Holds the lock until Stop/Disconnect or Pause Timeout expires.
  - **Soft Release:** When the configurable **Pause Timeout** (`5s`–`3600s`, default `60s`) expires, Hydra Sound releases the logical stream lock without restarting the renderer process, keeping Spotify/Qobuz Connect sessions alive on your phone/tablet.
- **Flexible Volume Control & Client Sync:**
  - **Disabled:** 0 dB pass-through for downstream preamps/DACs/AVRs (with USB DAC speaker-protection mute until confirmed).
  - **Hardware:** Controls the ALSA hardware mixer (`amixer -M`) on USB DACs/HATs (e.g. XMOS UAC2), with live warning banner if no usable mixer exists.
  - **Software (32-bit+):** Real-time CamillaDSP WebSocket `Aux1` fader gain (`SetFaderVolume` / `SetFaderMute`).
  - Configurable **Logarithmic** or **Linear** curve, **Power-On Volume**, **Max Volume Limit**, and **Step Size**, with bidirectional volume sync to `go-librespot` (Spotify Connect) and `pibuz` (Qobuz Connect `external`/`locked` modes).
- **Room & Speaker EQ (Off by Default):**
  - **Bit-Perfect Default:** Room EQ is **Off** on fresh installs and never engages CamillaDSP unless explicitly enabled in the Web GUI.
  - **Hybrid Web GUI:** Compact `Room EQ: [ Off ▾ ]` A/B switcher on the main dashboard plus a dedicated **Room EQ** tab with preset management, per-channel (`Both` / `Left` / `Right`) parametric Biquad editor (`Peaking`, `LowShelf`, `HighShelf`, `Lowpass`, `Highpass`), per-channel delay (`ms`), and a live `20 Hz – 20 kHz` frequency-response preview chart.
  - **REW Filter & Measurement Import + Auto-EQ:** Import REW CamillaDSP YAML or Filter `.txt` exports directly, fetch measurements over the LAN via REW's Web Services API (port `4735`), or upload REW `.txt`/`.frd` measurements to generate cut-biased, null-safe Biquad filters against **Harman In-Room** or **Flat** targets using variable octave smoothing (`1/12`, `1/6`, `1/3`).
    - To make REW accessible over the LAN for remote API access from Hydra Sound, start REW on Windows with:
      ```powershell
      & "C:\Program Files\REW\roomeqwizard.exe" -api -host "0.0.0.0"
      ```
    - With `0.0.0.0`, any device on the network can read and control REW, so use it only on a trusted home network.
  - **REW Sweeps (live link):** **Calibrate → REW Sweeps**, off by default. Switch on **Follow REW** and new sweeps appear in Hydra by themselves. Before you press Start, Hydra checks REW's timing reference, range, level and loudness stop, and whether its own outputs are set for that sweep. REW does not know which speaker is measured or where the microphone is, so you say so, before or after the sweep: speaker, microphone position (main seat or another place), DBA on or off, FIR / Room EQ on or off. Labelled and new sweeps are kept on the box, up to 100, and can be deleted there. In the DBA Wizard, Subwoofer Tuning and the Room EQ Wizard you can then choose a sweep kept on Hydra, one that is open in REW, or **Take a new sweep**. Hydra only reads from REW: it never starts a sweep and never changes or deletes anything there.
  - **Floor plan:** load a floor plan of your room (a JSON file) on **Calibrate → REW Sweeps**. You can then click on it to say where the microphone was and which speaker a sweep measured, also next to the sweep choices in the calibration pages and for Subwoofer Tuning's own sweeps. The place is saved with the sweep as a note. It is never used in a calculation: delays always come from the timing inside the sweeps. The plan is included in backups. A speaker on the plan can also list, under `also`, sweeps it sounds in without being their subject, so that a "speaker + subs" sweep highlights every sub that plays. There is no plan editor yet; `tools/ui_e2e/room.json` shows the format.
  - **FIR Convolution (rePhase / DecayCore):** Import mono/stereo `.wav`, `.txt`, or `.bin` FIR impulses from rePhase or DecayCore (up to 65,536 taps) for speaker phase/amplitude linearization, with automatic `AsyncSinc` sample-rate alignment when stream rates differ.
  - **FIR Compatibility Check:** Choosing a file runs a dry-run check that flags unsupported WAV encodings, too many taps, wrong text/bin formats, mono-for-stereo imports, left/right sample-rate or timing mismatches, high latency, truncated filters, clipping and large boosts. Each problem comes with how to fix it in the exporting tool; blocking problems stop the import.
  - **Fail-Closed Headroom Protection:** Automatically prepends negative headroom `Gain` (`-(max_boost + 0.1) dB`) ahead of EQ, plus the configurable **DSP Headroom** (default 3 dB, see below), and applies `Flat` TPDF `Dither` at the end of CamillaDSP's 64-bit float pipeline. There is no hard limiter: any remaining over is reported as clipped samples in the status bar.
- **IR Remote Control (FLIRC & GPIO Learning):**
  - **FLIRC USB** with `flirc_util` status/learning in the Web GUI (Volume+, Volume-, Mute, Clear) and a built-in `/dev/input/event*` HID key listener (150ms debounce) wired directly to `VolumeController`.
  - **GPIO IR Receiver** with Web GUI-selectable BCM GPIO pin (`dtoverlay=gpio-ir`), automatic kernel IR protocol activation (`nec`, `rc-5`, `rc-6`, `sony`, `jvc`, etc.), native Web GUI scancode learning (with 2-frame consensus filtering, repeat draining, and duplicate-button protection), and a live **IR Activity Log**.
- **Live Telemetry, Networking & Web GUI:**
  - Real-time WebSocket status for **Now Playing** metadata, live renderer connection badges (`Connected`, `Ready`, `Error`, `Stopped`), incoming vs. outgoing bit depth/sample rate/format, CPU load, and Raspberry Pi temperature.
  - **Color-coded audio health status bar** (green / yellow / red) with CamillaDSP processing load, an XRUN (dropout) counter, and Raspberry Pi power/throttling flags — see [Status Bar & Audio Health Monitoring](#status-bar--audio-health-monitoring).
  - Zero-config mDNS access at `http://hydrasound.local:8000` with live interface/IP summary, dynamic wired interface selection (`eth0`, `end0`, etc.), **DHCP / Static IP**, and **Wi-Fi** scan/country/connect (`nmcli`).
- **System Updater, Power Control & SD-Safe Logging:**
  - **Web GUI Release & Branch Updater:** Check GitHub Releases (or `main`) and install updates + restart `hydrasound.service` directly from the **System** tab without SSH, plus per-module upstream updates in the **Renderers** tab.
  - **Program log:** the latest lines are always kept in memory: up to 10,000 (4 MB at most), or 2,000 (1 MB at most) on a 1 GB board. If they are not kept on disk, a reboot or shutdown saves them once, whether you start it from the page or over SSH: **Logs & Health → Log before the last restart**. The optional **Keep the log on disk** setting also keeps them in `hydrasound.log` (batched appends, periodic compaction), with View, Download, and Clear controls — disk logging is **off by default** to prevent SD card wear, toggleable live under **Maintain → Logs & health**.
  - **Readable by default:** each renderer's own output is filtered so routine chatter (Qobuz position ticks and queue dumps, DLNA UPnP event XML, squeezelite protocol packets) stays out of the log, a single line is capped at 600 characters, and floods of one repeating message are summarised. Warnings, errors, format/rate changes and play/pause/stop transitions are always kept. Renderers log lifecycle lines like `[slimproto] state: playing`, `[slimproto] track start: FLAC 96000 Hz`, `[slimproto] connected to server …` and `[dlna] advertising as … with device uuid …`.
  - **Bug-report-ready downloads:** the downloaded `hydrasound.log` starts with a `#` header giving the Hydra version/commit, Pi model and OS, installed module builds (including squeezelite's build options), which renderers are enabled with their non-secret settings and their live status. Passwords and account names are never included.
  - **Cooling in the log:** a `[cooling]` line every five minutes with CPU temperature, CPU use, clock, fan speed and fan power (average, lowest, highest), and a summary per run in the header of the download. Fan readings need a fan on the board's own fan connector.
  - **Rear box statistics:** a DBA rear node or subwoofer receiver logs every stall with its cause, every gap in the received audio, and an hourly `[rear stats]` line: stalls, how much of the time the sound was within 0.25, 0.5 and 1 ms of its right place, USB interrupts and errors, and PTP offset. The header of the download has the same for the whole run, so two boards can be compared.
  - **Network time follows the box's role:** it is off only on a rear or sub box while PTP sets that box's clock, and on for every other box. Nothing needs setting.
  - **Reduced SD-Card Writes During Playback:** The systemd journal is kept in RAM (`Storage=volatile`, capped at 64 MB; set `system.volatile_journal: false` in `config.json` to keep it on disk), the CamillaDSP log lives in `/run/hydrasound/`, and the Qobuz (`pibuz`) playback cache is reduced to 256 MB in RAM (`/dev/shm/hydrasound-cache`). RAM-only logs are cleared on reboot.
  - Safe **Reboot** and **Shutdown** buttons for headless operation.

---

**Unsaved-changes warning:** if you edit settings on the Audio, Volume, Services, IR or Network tab and have not pressed that tab's save button, the tab shows an orange dot, switching tabs asks for confirmation, and closing or reloading the page triggers the browser's own "leave site?" prompt. The dot clears once the save succeeds.

## Volume Safety & Max-Limit Protections

Hydra Sound is designed to **fail closed** so a misconfiguration, reboot, or hotplug event never sends unexpected full-scale audio to your speakers:

- **Single Central Clamp Under Async Lock:** Every volume mutation (`apply_power_on`, `set_volume`, `step_volume`, `apply`, and Web GUI `PUT /api/config/volume`) executes under `VolumeController._lock` (`asyncio.Lock`), enforcing `0..max_volume` consistently across Web GUI, IR remote, and Spotify Connect client sync while preserving mute state across settings saves.
- **Independent Environment Hard Cap:** Setting `HYDRA_HARD_MAX_VOLUME` (0–100) in the service environment enforces an un-overridable ceiling above the Web GUI configuration, reflected in `VolumeController`, CamillaDSP's YAML `limit`, and the Web GUI slider `max` (`effective_max_volume`).
- **Safe Power-On, Mode/Curve Switch & Idle Reset:** On boot, device change, or USB DAC replug, volume resets to the clamped `power_on_volume` rather than restoring a potentially loud previous session, and hardware mixers are attenuated *before* renderers start. Switching between **Logarithmic** and **Linear** curves or between **Hardware** and **Software** volume modes automatically resets `max_volume` to a safe default (`70%` Log / `25%` Linear) with an explicit confirmation alert; after **2 hours** of paused/stopped idle time, volume above `70%` (Log) or `25%` (Linear) is also lowered automatically.
- **Fail-Closed CamillaDSP Startup, Rate-Change Re-apply & YAML Ceiling:** In Software Volume mode, CamillaDSP launches with `--gain=-80.0 --mute --gain1=-80.0 --mute1` (muting both `Main` and `Aux1`) and only unmutes once the WebSocket connection applies the clamped level. The `Aux1` `Volume` filter embeds `limit` (in dB) directly in YAML using the unified `percent_to_db()` curve, reloads automatically if `max_volume` or `curve` changes, and re-applies volume immediately after any sample-rate restart.
- **Sysfs/Procfs USB DAC Speaker Protection (Disabled Mode):** USB DACs are detected via `/proc/asound/cardX/usbid` and `/sys/class/sound/cardX/device` (even if the model name omits `"usb"`), engaging a `-80.0 dB` muted CamillaDSP `safety_mute` stage in Disabled mode until you explicitly click **I Confirm — Unmute 0 dB Pass-Through** in the Web GUI. This confirmation automatically re-arms if you change devices or unplug/replug the USB DAC.
- **Hardware Mixer Capability Validation & dB Scaling:** In Hardware mode, non-volume controls (such as `clock`, `source`, `sync`, or `mic` controls) are filtered out and `amixer sget` verifies `pvolume` capability. When the mixer reports a dB scale, Hydra Sound applies explicit `dB` values matching the selected `logarithmic`/`linear` curve; if a device has no usable playback mixer (e.g. HDMI) or `amixer` fails, an explicit warning banner is surfaced in the Web GUI instead of silently failing open.
- **Test Signals & Network Audio Obey the Same Limits:** Test tone/REW file playback and the VBAN and AES67 receivers play through the normal output path, so the central max-volume clamp, `HYDRA_HARD_MAX_VOLUME`, and USB speaker protection apply to them too. Test playback is additionally capped at 50 % unless you explicitly opt out (still limited by max volume). VBAN and AES67 ship disabled and can be locked to a single sender IP.

---

## Audio Quality & Signal Purity Architecture

Every stage of the Hydra Sound pipeline is engineered to preserve bit-perfect integrity when bypass is possible and maximize precision when DSP is required:

- **Auto Bit-Perfect Bypass (Default):** When Resampling is off and Volume Mode is `Disabled` (confirmed) or `Hardware`, CamillaDSP and the ALSA Loopback are completely bypassed—renderers open the DAC directly (`hw:X,Y`, or `hdmi:CARD=X,DEV=Y` with IEC958 framing for Raspberry Pi HDMI across `go-librespot`, `librespot`, `pibuz`, `shairport-sync`, and `gmediarender`).
- **64-Bit Float Internal Precision:** When Software Volume or Resampling is active, audio routes into CamillaDSP's `float64` engine (whose 53-bit mantissa holds 32-bit integer PCM losslessly at 0 dB).
- **Dynamic Native-Rate DSP (`alsa_cdsp`) with Loopback Fallback:** When `alsa_cdsp` (`libasound_module_pcm_cdsp.so`) is installed, renderers open `pcm.camilladsp` directly so Qobuz (44.1 / 96 / 192 kHz), DLNA, Spotify, and AirPlay all enter CamillaDSP at their **exact native sample rate** with zero intermediate ALSA resampling—while `hydra_volume.yml` (the start volume, written only by Hydra) + WebSocket `SetFaderVolume` + YAML `limit` preserve full max-volume enforcement across every stream start and rate change. If `alsa_cdsp` is absent, Hydra Sound falls back to `snd-aloop` with `speexrate_best`; this fallback can resample streams in the ALSA plug layer before CamillaDSP, so the installer now fails loudly when the plugin is missing and the status bar shows a yellow **DSP** warning while the fallback is in use.
- **DAC-Aware Playback Format Selection:** Without resampling, Hydra Sound inspects only the `Playback:` section of `/proc/asound/cardX/stream0` (mapping `S24_3LE` → `S24_3_LE` and `S24_LE` → `S24_4_RJ_LE`) and `hw_params` to select the highest supported format (`S32_LE` > `S24_3_LE` > `S24_4_RJ_LE` > `S16_LE`) so 32-bit DACs receive native `S32_LE` while 16/24-bit DACs never truncate or fail.
- **DSP Headroom & `Dither` (Including 24-bit Link Dither):** Resampling and EQ can create inter-sample peaks above 0 dBFS. When either is active, Hydra Sound keeps **DSP Headroom** (default 3 dB, 0–12 dB in the Web GUI) free with a negative `Gain`. In Software volume mode this is folded into the volume's max limit, so nothing extra is added when the max is already that far below 0 dB (e.g. 70% Logarithmic ≈ −10.9 dB). The headroom only ever attenuates and never raises level above the max-volume setting. Whenever DSP targets 16-bit or 24-bit output, `Flat` TPDF `Dither` is applied before integer truncation. If the device only accepts `S32_LE` (for example the SMSL PO100 and other XMOS USB-to-S/PDIF bridges), a 16/24-bit target is carried in `S32_LE` and dithered to the requested depth. **24-bit Dither on 32-bit Output** is **on by default**: S/PDIF and Toslink carry at most 24 bits, and 24-bit TPDF dither (≈ −141 dBFS) is inaudible on true 32-bit DACs. The Now Playing outgoing format shows e.g. `32-bit / 96.0 kHz / S32_LE · 24-bit dithered`.
- **Bit-Transparent Renderer Settings:** `go-librespot` runs with `external_volume: true` (zero digital sample attenuation inside Spotify) and `normalisation_disabled: true` (Spotify **Loudness Normalisation** is an opt-in toggle in the Renderers tab; output stays capped by Max Volume either way), `librespot` fallback uses `select_best_pcm_format()` to pass `--format S32 --dither none` or `--format S24_3 --dither none --volume-ctrl fixed` on >16-bit DACs, `pibuz` binds its control API to `127.0.0.1:8182` and applies `external` / `locked` volume mode + `alsa` output after startup, `shairport-sync` uses `ignore_volume_control = "yes"` and `output_rate = 44100`, and `gmediarender` initializes at `0 dB` and, when the installed build supports `--gstout-audiopipe`, outputs through `audioconvert ! audioresample quality=10 ! alsasink` so any unavoidable conversion uses GStreamer's best resampler (both elements are passthrough when the device accepts the stream). Note: a DLNA control point's own volume slider is applied by GStreamer in software; leave it at 100% for bit-perfect playback.
- **Fail-Closed Binary Verification:** Release tarballs and module updates verify `.sha256` checksums before extracting binaries onto the Pi.

---

## Status Bar & Audio Health Monitoring

The status bar at the top of the Web GUI shows how well the Pi is delivering audio **right now**. It updates every second and is graded by the backend into one overall level, so the bar and the program log always agree:

| Bar color | Health readout | Meaning |
| :--- | :--- | :--- |
| 🟢 Green | `GOOD` | Every readout is healthy. Audio is reaching the DAC intact and on time. |
| 🟡 Yellow | `DEGRADED` | Something has happened recently or is close to a limit. Playback is probably fine now, but the margin is reduced and it is worth investigating. |
| 🔴 Red | `PROBLEM` | A condition that causes, or is very likely to cause, audible faults is happening now. |

The overall color is the worst level of any readout. Readouts with a problem are also colored individually; hover over **Health** for the list of current issues, or over any readout for its details.

### What the readouts measure

**Why this matters for sound:** with a USB DAC, the Pi only has to deliver the right samples on time. If it does, the sound is the same whether the Pi is idle or busy. The faults these readouts catch are the ones that *are* audible: clicks, pops, dropouts, gaps, and distortion from clipping.

| Readout | What it measures | 🟡 Yellow | 🔴 Red | Impact on audio |
| :--- | :--- | :--- | :--- | :--- |
| **XRUNs** | Count of audio buffer underruns/overruns since start (or last reset), taken from renderer output (e.g. `XRUN OCCURRED`) and CamillaDSP's own playback-underrun messages. | A dropout in the last 10 minutes | A dropout in the last 60 seconds | An XRUN means the audio buffer ran empty before new samples arrived. It is heard as a click, pop, or short gap. This is the most direct measure of audible glitches. |
| **DSP** | CamillaDSP processing load: the share of each audio period spent on DSP (resampling, EQ, FIR, volume). Shows `idle` when CamillaDSP isn't running. | Load ≥ 50%, any clipped samples, or DSP running via the Loopback fallback (alsa_cdsp missing) | Load ≥ 80% | High load leaves little time to absorb other system activity, so dropouts become likely. **Clipped samples** mean the signal exceeded 0 dBFS inside DSP (usually EQ boost) and was flattened, which is heard as harsh distortion. Lower the preamp/EQ gain if this appears. |
| **Power** | `vcgencmd get_throttled` firmware flags: undervoltage, ARM frequency capping, throttling, and soft temperature limit. | Any of these happened since boot (flags stay set until reboot) | Any of these is happening now | Undervoltage can cause USB resets that drop the DAC, or brown-out noise on bus-powered DACs. Throttling slows the CPU mid-stream and can cause dropouts under DSP load. Use the official 27 W (5.1 V / 5 A) supply and adequate cooling. |
| **Temp** | SoC temperature. | ≥ 75 °C | ≥ 82 °C | Heat itself doesn't affect audio, but the Pi 5 firmware starts throttling around 85 °C, which leads to the risks above. Fit the active cooler or a heatsink. |
| **Health** (system) | Renderer processes reporting errors, hardware-volume (mixer) failures, and the clock not synced with network time. | Any renderer in an error state, a hardware-volume error, or a clock not synced for 5 minutes | — | A renderer in error may not stream at all. A hardware-volume error means volume changes aren't reaching the DAC. |
| **CPU** | Overall CPU use. Informational only; not graded. | — | — | — |

Notes:

- **XRUN status recovers on its own:** the bar returns to green 10 minutes after the last dropout. The XRUN **count** stays visible until you click it to reset.
- **The count is per log line, not per audible event:** one dropout can produce several XRUN lines in a short burst, so treat the count as "how often", not an exact tally of clicks.
- **Power flags clear only on reboot.** A yellow Power readout after a single brief undervoltage stays yellow until the next reboot, by design, so a weak power supply isn't missed.
- **What isn't covered:** faults inside the DAC itself, network stalls that pause a stream without an XRUN (for example a renderer re-buffering), and analog problems such as ground-loop hum.

### Reporting a bug

1. Open **Maintain → Logs & health**. The log is already being kept in memory; turn on **Keep the log on disk** only if the problem may restart or crash the box. For a Slimproto problem also tick *Log everything squeezelite prints* on the Slimproto service (it logs squeezelite's full protocol output, minus its once-a-second keepalive lines; turn it off again afterwards).
2. Reproduce the problem, then **Download** the log (`hydrasound.log`) from the same tab. The header already says what was running.
3. Open an issue at [github.com/danceden99-ops/hydra-sound/issues](https://github.com/danceden99-ops/hydra-sound/issues) and attach the log, plus which server you use (Lyrion version, Music Assistant, swyh-rs) and what you expected.

### Health events in the program log

Hydra Sound always records yellow and red events in the program log, which is kept in memory (and in `hydrasound.log` too when **Keep the log on disk** is on). Nothing is written to the SD card while that setting is off. A background check runs every 2 seconds, so events are captured even when no browser is open.

An event is logged when a new problem appears, when an existing one gets worse, or when new XRUNs occur. A problem that simply continues is not logged repeatedly, and a single `Recovered` line is written when everything returns to green. Each event is numbered (`[health#N]`) and logged at `WARNING` (yellow) or `ERROR` (red), followed by a snapshot of what was running at that moment:

- **stream:** active source, play state, and incoming → outgoing bit depth / sample rate / format
- **pipeline:** DSP or bit-perfect, output device, volume mode, resampling, EQ
- **camilladsp:** state, processing load, clipped samples
- **xruns:** total and per-source counts
- **system:** memory, temperature, throttle flags, load average
- **renderers:** status of each enabled renderer
- **top processes:** the busiest processes by CPU, with memory and scheduling class (e.g. `OTHER`, `FIFO/5`)

To limit log volume, a full snapshot is written at most every 30 seconds unless the status gets worse. Example:

```
[ERROR] app.health: [health#4] Status RED (+3 new XRUNs) — RED: Audio dropout (XRUN) from airplay 2s ago; YELLOW: Since boot: undervoltage
[ERROR] app.health: [health#4] stream: source=airplay state=playing in=16bit/44100Hz out=32bit/96000Hz
[ERROR] app.health: [health#4] camilladsp: state=Running load=12.4 clipped=0
[ERROR] app.health: [health#4] top processes:
...
```

---

## Open-Source Audio Quality & Protocol Limitations

Most services rely on open-source protocol implementations, so please note these prerequisites and limitations. **VBAN** and **AES67** are the exception: they are implemented natively inside Hydra Sound from the published specifications and need no third-party library or module to install or update.

| Service | Module | Prerequisites | Audio Quality & Limitations |
| :--- | :--- | :--- | :--- |
| **Spotify Connect** | `librespot` | Spotify Premium | Capped at **320 kbps Ogg Vorbis**. Spotify's Lossless FLAC tier uses proprietary PlayPlay DRM that open-source clients cannot decrypt. |
| **Qobuz Connect** | `pibuz` | Qobuz subscription | Supports **bit-perfect Hi-Res FLAC up to 24-bit / 192 kHz**. Community reverse-engineered; may require module updates if Qobuz changes protocol. |
| **Apple AirPlay** | `shairport-sync` | Apple / AirPlay sender | Configured for **AirPlay 1** for **lossless 16-bit / 44.1 kHz ALAC** (AirPlay 2 often transcodes to 256 kbps AAC). |
| **DLNA / UPnP** | `gmrender-resurrect` | UPnP control point | Open standard; **bit-perfect PCM/FLAC** up to DAC hardware limits. |
| **Slimproto** | `squeezelite` (GPLv3) | Lyrion Music Server, Music Assistant or swyh-rs on the LAN | **Bit-perfect FLAC/PCM up to 32-bit / 768 kHz**; MP3, AAC, Ogg, Opus, ALAC and WMA are decoded locally. **DSD over PCM (DoP)** needs a DoP-capable DAC and a server that sends DSD. Server-side volume is applied in software (set the player to fixed 100 %); sample-rate changes between tracks reopen the DAC (a brief gap). Titles and artwork are not available to Hydra. Slimproto has no authentication. |
| **Google Cast** | `shanocast` | Chrome / Cast sender | **Disabled by default.** Google Cast requires Google-signed hardware DRM certificates; native mobile apps frequently reject unofficial receivers. Best-effort for desktop Chrome tab casting only. |
| **VBAN** | native (built in, VB-Audio VBAN spec) | A VBAN emitter such as Voicemeeter | **Uncompressed PCM only:** 8/16/24/32-bit integer and 32/64-bit float. **Sample rates 6 kHz – 705.6 kHz** (the 21 rates defined by VBAN: 6, 8, 11.025, 12, 16, 22.05, 24, 32, 44.1, 48, 64, 88.2, 96, 128, 176.4, 192, 256, 352.8, 384, 512 and 705.6 kHz), up to 256 channels per packet with channels 1–2 played. 24-bit and 16-bit integer streams are passed through unchanged; float is converted to 32-bit integer, so there is no resolution beyond 32 bit. The 12/10-bit packed formats, the VBCA/VBCV codecs and the text/serial sub-protocols are not supported. A packet carries at most 256 frames (about 1436 bytes) and the protocol has no authentication or clock sync. What reaches the DAC is still limited by the DAC and your resampling/EQ settings. |
| **AES67** | native (built in, AES67-2018 / RTP RFC 3550 / SDP RFC 4566 / SAP RFC 2974) | An AES67 sender (Dante in AES67 mode, RAVENNA, Livewire+ …) on the same network | **L16 and L24 PCM over IPv4 RTP/AVP, 44.1 / 48 / 88.2 / 96 / 176.4 / 192 kHz**, 1–64 channels (one stereo pair is played; choose the first channel). 16- and 24-bit are passed through unchanged. L32, AM824, IPv6 and encrypted (SRTP) streams are rejected, and there is no PTP clock lock: a jitter buffer (10–1000 ms) absorbs timing and clock drift, so it is not sample-synchronous with other AES67 devices. Multicast is unreliable over Wi-Fi, so use Ethernet. |
| **Dante AVIO USB / USB In** | native (`snd-usb-audio` + CamillaDSP `AsyncSinc`) | Audinate Dante AVIO 2x2 USB (`ADP-USBC-AU-2x2` or `ADP-USB-AU-2x2`) or UAC capture device | **Hardware PTP-locked Dante / AES67** at **24-bit / 48 kHz** (or UAC device's native rate). Always routes through CamillaDSP `AsyncSinc` (`enable_rate_adjust`) to bridge capture and DAC clock domains cleanly. |
| **Bluetooth (A2DP)** | `bluez-alsa` (`libopenaptx`, `libfdk-aac`) | Built-in Pi Bluetooth + `scripts/modules/update_bluealsa.sh` | **SBC** (328 kbps), **SBC-XQ** (up to 551 kbps), **aptX** (352 kbps), **aptX HD** (24-bit/48 kHz, 576 kbps), and **AAC** (256–320 kbps). aptX LL is unsupported. |

---

## Quick Start (Raspberry Pi 4 / 5 & ARM64 SBCs)

1. Flash **Raspberry Pi OS Lite (64-bit)** (Debian Bookworm or newer) — or **Armbian Minimal (CLI) / Debian 13** on compatible ARM64 SBCs such as ODROID-C2 — and boot your board. *(Use a **Minimal / Lite** image rather than Desktop so PipeWire/PulseAudio does not compete for exclusive bit-perfect ALSA access.)*
2. *(Optional)* Enable SSH if you are running headless (either in Raspberry Pi Imager or via `sudo raspi-config` → **Interface Options** → **SSH**).
3. *(ODROID-C2 / Armbian)* If your network does not have working IPv6 routing, `curl` / GitHub downloads can stall on IPv6 before falling back. Disable IPv6 before installing (and persist it across reboots):
   ```bash
   sudo tee /etc/sysctl.d/99-disable-ipv6.conf >/dev/null <<'EOF'
   net.ipv6.conf.all.disable_ipv6 = 1
   net.ipv6.conf.default.disable_ipv6 = 1
   EOF
   sudo sysctl --system
   ```
4. Update OS packages to the latest versions and install `git` (plus `linuxptp` and `ethtool` if using PTP-synchronized Double Bass Array / AES67):
   ```bash
   sudo apt-get update
   sudo apt-get upgrade -y
   sudo apt-get install -y git
   sudo apt-get install -y linuxptp ethtool avahi-utils
   ```
5. Clone the repository and run the installer. Pick your build in this table and use its install command. [docs/BUILDS.md](docs/BUILDS.md) compares the builds: features and memory needed.

   | Build | Install command |
   |---|---|
   | Full | `sudo bash scripts/install.sh` |
   | DBA Slave | `sudo bash scripts/install.sh --profile dba-slave` |
   | AES67 Bridge | `sudo bash scripts/install.sh --profile aes67-bridge` |
   | Standard (2-channel DAC or HDMI) | `sudo bash scripts/install.sh --profile standard` |
   | Lite (1 GB Raspberry Pi 5) | `sudo bash scripts/install.sh --profile lite` |

   ```bash
   git clone https://github.com/danceden99-ops/hydra-sound.git
   cd hydra-sound
   <install command from the table>
   ```

   For example, to install the Full build:

   ```bash
   git clone https://github.com/danceden99-ops/hydra-sound.git
   cd hydra-sound
   sudo bash scripts/install.sh
   ```

   > **Changing the build on a box that is already installed:** the installer keeps an existing `/etc/hydrasound/config.json`, and the build is recorded in that file. Running it again with another `--profile` does not change the build. Start from a fresh OS image.

   > **Prebuilt ARM64 Binaries:** For `full` installs, `install.sh` installs system audio packages (`shairport-sync`, `gmediarender`, `camilladsp`) and downloads prebuilt ARM64 binaries for **Spotify Connect (`librespot`)**, **Qobuz Connect (`pibuz`)** and the **Slimproto player (`squeezelite`)** from GitHub Releases (compiled in the cloud via GitHub Actions), so setup typically completes in **~1–2 minutes** without compiling Rust on the Raspberry Pi.
6. Open the Web GUI from any device on your LAN:
   ```text
   http://hydrasound.local:8000
   ```
   > **Dual-Pi Double Bass Array (DBA) Boot & Hostname Note:** If you are setting up a **Master + Rear DBA Slave** pair on the same LAN, boot the **Master Pi first** so it claims `http://hydrasound.local:8000`, and boot the **Slave Pi second** (Avahi will temporarily assign it `http://hydrasound-2.local:8000`, or you can find its IP in your router / the Master's **DBA Subwoofer** tab). Then open the Slave's Web GUI, go to the **Network** tab, change its **Hostname** from `hydrasound` to `hydrasound-dba`, and save/reboot so future boots always resolve cleanly as `http://hydrasound.local:8000` (Master) and `http://hydrasound-dba.local:8000` (Slave) regardless of boot order.

For full technical details, see [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

### Recommended USB Port Layout (Raspberry Pi 5)

A Raspberry Pi 5 has **two independent USB controllers** (`xhci-hcd.0` and `xhci-hcd.1`). When connecting more than one USB audio device (for example a **Scarlett 16i16 4th Gen** and a stereo USB DAC like an **SMSL**), plug them into **different port banks** so each gets its own controller (low-speed HID devices like a Flirc receiver are fine alongside either). Avoid unpowered USB hubs. Note also that the Scarlett 16i16 (4th Gen) uses USB **`Implicit Feedback Mode: Yes`**, so any full-duplex test/tool using `arecord` + `CamillaDSP` on the same 16i16 must start playback before capture to avoid `PB: device stalled`. See [docs/USB-PORT-LAYOUT.md](docs/USB-PORT-LAYOUT.md) for the full layout table and verification script.

---

## PTP-Synchronized Double Bass Array (DBA) Workflow

> **Hardware vs. Software PTP & Expected Accuracy:** Hydra Sound runs `linuxptp` (IEEE 1588v2) in hardware timestamping mode when a PTP Hardware Clock (PHC) is available, and automatically falls back to software timestamping otherwise (with `step_threshold` enabled on the Slave to snap large initial clock offsets). When the Master's system clock is set, for example by the internet time shortly after a start, the PTP clocks follow it at once and the rear box plays on. If the clocks of the Master and a rear box still differ, the rear box's log and the Master's health status say so, with the number of seconds.
>
> | PTP Mode | Example Hardware | Typical Clock Offset Range | Notes |
> | :--- | :--- | :--- | :--- |
> | **Hardware PTP** (`SOF_TIMESTAMPING_TX/RX_HARDWARE`) | **Raspberry Pi 5 series** (`eth0`, `/dev/ptp0`) | **< 1 µs** (typically ~100–500 ns) | Timestamps packets in the Ethernet controller hardware; immune to OS scheduling jitter and best for phase-accurate AES67 / DBA. |
> | **Software PTP** (`SOF_TIMESTAMPING_TX/RX_SOFTWARE`) | Raspberry Pi 4, ODROID-C2 (`end0`, no PHC) | **~2–50 µs** (up to low hundreds of µs under load) | More than accurate enough for sub-millisecond bass/DBA alignment (at 96 kHz, 1 sample ≈ 10.4 µs; at 48 kHz, 1 sample ≈ 20.8 µs). |
> | **Wi-Fi (Not Advised)** | Any wireless interface | Milliseconds+ (unstable) | **Running PTP over Wi-Fi is not advised.** Wireless contention, power-saving, latency spikes, and jitter fall outside the range needed for consistent PTP lock and performance. |
>
> **Wired Gigabit Ethernet with Energy-Efficient Ethernet (EEE) disabled** is strongly recommended on both nodes for stable PTP lock and reliable AES67 multicast delivery.

1. **First, configure the Rear Slave node:**
   - Open the Slave's Web GUI → **Configure → Network & sync**.
   - Set the **Node role** to rear slave, turn on **IEEE 1588v2 PTP synchronization** (and **PTP OS & RT tuning**) and Apply (Hydra auto-detects `eth0` / `end0`).
   - *(Recommended for 1–2 GB RAM Slave SBCs like ODROID-C2 or 1 GB Pi 5)*: Enable **Minimal Slave Runtime Mode** (hides unused UI tabs and strips non-essential UI overhead) and the **OS Memory Optimizations** (disable Wi-Fi/Bluetooth radios, enable `zram` compressed swap, and set `gpu_mem=16` on Raspberry Pi).
   - In `slave_dba` mode, Hydra automatically stops all non-AES67 renderers and runs only the AES67 receiver elevated to `SCHED_FIFO/60` real-time priority. Pairing controls are disabled on the Slave so all pairing and DSP control happen from the Master.
2. **Do all remaining configuration and control from the Master node:**
   - Open the Master's Web GUI → **Configure → Network & sync**, set the **Node role** to master, turn on **IEEE 1588v2 PTP synchronization** and Apply.
   - Press **Scan for slaves** (or enter the Slave IP manually) and pair the rear node.
   - Click **Run PTP confidence test** to verify hardware/software PTP timestamping, EEE Off, link latency/jitter, and `SLAVE_LOCKED` (typically settles in 5–15 seconds). Once paired, the Master polls the Slave every 10 seconds to monitor link health, PTP lock state, and offset.
   - Once synced, the Slave Web GUI automatically simplifies: Master-managed tabs (**Audio & DSP**, **Room EQ**, **Volume Settings**, **Services & Updates**, **IR Remote**) are locked/hidden, and on **Now Playing** only **AES67** remains active while other streaming service badges are greyed out.
   - Run **Calibrate → DBA wizard**. Step 2 takes the room dimensions (**in feet** by default; **meters** if you change **Maintain → System → Length unit**). Step 4 (Measure) walks through the REW sweeps, or you can tick **I already have my REW measurements: skip measuring** if you measured before. Step 5 (Analyze) takes the three REW `.txt` sweeps, or analyzes the sweeps **already stored on Hydra Sound** (they persist on the box together with their file names, so you can re-run the analysis without measuring or uploading again). Accepting the analysis applies the filters to Master and Slave. The active filters are listed under **Maintain → Logs & health → Active DSP**.
   - **REW Measurement Order (DBA First, Room EQ / FIR Second):** Always take the Left/Right REW sweeps used for the DBA Analyzer with **Room EQ / FIR bypassed (Off)** so the analyzer sees the room's true uncorrected longitudinal modes and avoids double-correcting bass peaks. Once DBA delay, trim, and LPF are finalized and active, take a fresh REW measurement to generate your Front **Room EQ / FIR** preset so it only corrects what remains after DBA.
   - **Delay Optimizer (Analyze step):** Reads three sweeps from REW over the LAN (front left, front right, and the rear sub alone, all with the same acoustic timing reference and volume), tries thousands of rear delay, trim and polarity settings in software, and recommends the one with the most even and shortest bass at the listening position. Sweeps taken without a timing reference are refused, and noisy ones give a warning. After applying it, one more sweep checks the prediction. The sweeps stay on the box, so it can be run again without measuring.
   - **DBA Together With a Crossover (Multichannel):** The rear DBA node also works with Multichannel and an active crossover on. Set the clock source to Input A at 96 kHz. FIR presets work on several outputs at once, for example the same one on tweeters and woofers. See [docs/MULTICHANNEL.md](docs/MULTICHANNEL.md).
   - **AES67 Subwoofers Without DBA:** On a box that only feeds a subwoofer, turn on **Configure → Sources → AES67 → Subwoofer receiver (low delay)**. See [docs/MULTICHANNEL.md](docs/MULTICHANNEL.md).
   - **REW Remote API Access Over LAN (Windows):** To make REW accessible on your local network for remote API access, launch REW with:
     ```bat
     "C:\Program Files\REW\roomeqwizard.exe" -api -host "0.0.0.0"
     ```
   - **Reboot Persistence:** Both Master and Slave roles, pairing, and active DBA state persist across reboots—the Master automatically restarts `linuxptp` and Master DBA AES67 TX on boot, and the Slave automatically rejoins PTP sync and listens for the AES67 stream.
   - To return to normal non-DBA listening, turn DBA off on the Master (**Configure → Network & sync**); this also deletes the saved sweeps and filters.

---

## Security & Credentials

There is no password. Instead, the web interface and its API answer only devices on **the same network as the box's own network card** (wired or Wi-Fi), and they refuse requests that come from another website open in a browser. To allow another network, such as a VPN, add it under **Configure → Network & DBA → LAN → Also allow these networks** (advanced). Anyone on your own network can still change every setting. Open the box by its IP address or its `.local` name.

> **Recommended:** Use **Zeroconf / LAN Discovery** (enabled by default) for **Spotify Connect** and **Qobuz Connect** instead of entering your username and password in the Web GUI. With Zeroconf, your phone or desktop app authenticates directly with the service and streams to Hydra Sound over your local network—so your account credentials are **never stored** on the Raspberry Pi.

---

## Development & Testing

`python3 tools/pick_tests.py` says which tests to run before a push, from the files you changed. Sound code, and any file it does not know, gets the full suite; pages, the status screen, logging, diagnostics, network discovery and documents get their own tests and a small safety set. Add `--major` for a new first version number. GitHub runs everything on every push; wait for it to pass before tagging.

Run the unit test suite locally (Python 3.11+):

```bash
python -m venv .venv
source .venv/bin/activate  # or .venv\Scripts\activate on Windows
pip install -r backend/requirements.txt
pytest backend/tests -v
# With CamillaDSP 4 on the PATH, libasound2-dev, alsa-utils and gcc installed, the tests that play real audio run too.
```

VBAN protocol conformance can also be checked against a current upstream checkout (this is what the weekly `vban-upstream` workflow does):

```bash
git clone https://github.com/quiniouben/vban /tmp/vban-upstream
VBAN_UPSTREAM_DIR=/tmp/vban-upstream pytest backend/tests/test_vban_conformance.py -v
```

Slimproto: `backend/tests/test_slimproto_renderer.py` parses log lines captured from a real squeezelite run, and the weekly `squeezelite-upstream` workflow builds the pinned commit and fails when upstream `master` is newer (see `scripts/modules/squeezelite.pin`).

The AES67 receiver has no upstream project to track; its parsers and the receive path are covered by `backend/tests/test_aes67.py`, which also does a real multicast loopback test (skipped where the environment cannot join a multicast group).

### AES67 Test Sender (Windows `HydraAES67Sender.exe`)

**Purpose:** a small test utility, in `tools/aes67_sender/`, for trying Hydra's AES67 receiver without AES67 hardware. It sends a 1 kHz tone, pink noise or a looping WAV file (for example a REW export) as an AES67 multicast or unicast stream, shows the SDP to paste into Hydra, and can announce the stream via SAP so it appears in Hydra's stream list. It has two modes: a **built-in sender** (pure Python, nothing to install) and an **FFmpeg** mode that uses your ffmpeg (it checks PATH and the usual install folders, then offers to search the PC, or lets you pick the folder containing `ffmpeg.exe`). The `.exe` is built by the `aes67-sender` GitHub Action on each `v*` release tag and attached to that release, or you can build it with `tools/aes67_sender/build_exe.bat`.

**Limitations:** this is a receiver test tool, **not** a virtual sound card: it cannot capture Windows audio or other applications and has no PTP clock, no receiving, and no multichannel routing. Packets are paced by the PC's own clock, so it proves Hydra can receive and play a stream, not sample-accurate sync or compatibility with real Dante/RAVENNA gear. It supports L16/L24 at 44.1/48/88.2/96 kHz, and WAV files must be 16/24/32-bit integer PCM at one of those rates. The `.exe` is unsigned, so Windows SmartScreen shows a warning (*More info → Run anyway*). It is not installed on or used by the Pi.

After reviewing a newer upstream release, bump `REVIEWED_UPSTREAM_VERSION` in `backend/app/audio/vban.py`. Tests that exercise the real audio player are skipped automatically when `alsa-utils` is not installed.

---

## Acknowledgments & Open-Source Credits

Hydra Sound would not be possible without the extraordinary work of the open-source audio community. We extend our sincere gratitude to the authors, maintainers, and contributors of the core streaming and DSP projects that power Hydra Sound:

- **[go-librespot](https://github.com/devgianlu/go-librespot)** (`devgianlu/go-librespot`) — Spotify Connect daemon with REST/WebSocket metadata, album artwork, and bidirectional volume sync.
- **[librespot](https://github.com/librespot-org/librespot)** (`librespot-org/librespot`) — Open-source Spotify Connect client library (fallback).
- **[pibuz](https://github.com/PhilipVinc/pibuz)** (`PhilipVinc/pibuz`) — Bit-perfect Qobuz Connect headless receiver.
- **[shairport-sync](https://github.com/mikebrady/shairport-sync)** (`mikebrady/shairport-sync`) — High-precision Apple AirPlay audio player.
- **[gmrender-resurrect](https://github.com/hzeller/gmrender-resurrect)** (`hzeller/gmrender-resurrect`) — Lightweight DLNA / UPnP media renderer.
- **[squeezelite](https://github.com/ralph-irving/squeezelite)** (`ralph-irving/squeezelite`, GPLv3; originally by Adrian Smith) — The Slimproto player behind Hydra's Lyrion / Music Assistant / swyh-rs support, including DSD over PCM. Hydra Sound runs it as a separate program and does not modify it.
- **[swyh-rs](https://github.com/dheijl/swyh-rs)** (`dheijl/swyh-rs`) — "Stream What You Hear" sender used to test the Slimproto player without a Lyrion server.
- **[shanocast](https://github.com/rgerganov/shanocast)** (`rgerganov/shanocast`) — Open-source Google Cast receiver implementation.
- **[CamillaDSP](https://github.com/HEnquist/camilladsp)** (`HEnquist/camilladsp`) — High-precision 64-bit floating-point DSP and resampling engine.
- **[AES67 / RFC 3550 / RFC 4566 / RFC 2974](https://www.aes.org/publications/standards/search.cfm?docID=96)** — The AES67 standard, RTP, SDP and SAP specifications Hydra's built-in AES67 receiver implements (the kernel-driver based [aes67-linux-daemon](https://github.com/bondagit/aes67-linux-daemon) was evaluated and not used, to avoid a custom kernel module).
- **[VBAN](https://github.com/quiniouben/vban)** (`quiniouben/vban`) — Reference implementation of VB-Audio's VBAN network audio protocol that Hydra's built-in VBAN receiver follows.
- **[bluez-alsa](https://github.com/Arkq/bluez-alsa)** (`Arkq/bluez-alsa`), **[openaptx](https://github.com/Arkq/openaptx)**, & **[fdk-aac](https://github.com/mstorsjo/fdk-aac)** — Direct BlueZ ALSA A2DP sink with SBC-XQ, aptX, aptX HD, and AAC support.

### Supporting Libraries & Tooling

- **[pyudev](https://github.com/pyudev/pyudev)** — Linux `libudev` bindings powering USB DAC hotplug detection and stable serial/card-ID identity.
- **[FastAPI](https://fastapi.tiangolo.com/)**, **[Uvicorn](https://www.uvicorn.org/)**, & **[Pydantic](https://docs.pydantic.dev/)** — Async REST/WebSocket API, static Web GUI serving, and typed configuration validation.
- **[websockets](https://websockets.readthedocs.io/)**, **[httpx](https://www.python-httpx.org/)**, **[PyYAML](https://pyyaml.org/)**, & **[psutil](https://github.com/giampaolo/psutil)** — CamillaDSP/`go-librespot` WebSocket control, GitHub release/update queries, YAML config generation, and system telemetry.
- **[alsa-plugins](https://github.com/alsa-project/alsa-plugins)** (`speexrate_best`) — High-quality ALSA rate conversion fallback when ALSA `plug` is engaged.
- **[Ruff](https://docs.astral.sh/ruff/)**, **[ShellCheck](https://www.shellcheck.net/)**, & **[pytest](https://docs.pytest.org/)** — Python/shell linting and automated unit testing in CI.

Thank you to everyone who dedicates their time to building and maintaining these open-source tools for the audiophile and Linux communities.

---

## License

Released under the [MIT License](LICENSE).
