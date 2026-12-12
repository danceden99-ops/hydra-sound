# Hydra Sound — System Architecture & Design

## 1. Design Philosophy
Hydra Sound is a headless, audiophile-grade network audio renderer for **Raspberry Pi 4 and 5** (64-bit Raspberry Pi OS Lite). Its primary objective is **bit-perfect, highest-quality audio reproduction** with modular, independently updatable streaming protocol adapters.

---

## 2. Dynamic Bypass Audio Pipeline

To guarantee bit-perfect playback by default while still supporting 32-bit+ software volume and high-precision resampling when requested, Hydra Sound uses a **Dynamic Bypass** architecture:

```
                         ┌─────────────────────────────────────────┐
  Active Renderer        │  Bit-Perfect Mode                       │
  (librespot, pibuz,     │  (Resampling=OFF & Volume=Disabled/HW)  │──► ALSA hw:X,Y (Direct DAC/HDMI)
   shairport-sync,       └─────────────────────────────────────────┘
   gmrender, shanocast)
                         ┌─────────────────────────────────────────┐
                         │  DSP Mode                               │
                         │  (Software Volume OR Resampling=ON)     │──► ALSA Loopback (hw:Loopback,0,0)
                         └─────────────────────────────────────────┘         │
                                                                             ▼
                                                                     CamillaDSP (64-bit float internal)
                                                                     - 32-bit+ Precision Volume
                                                                     - Sinc / SoX Resampler
                                                                             │
                                                                             ▼
                                                                     ALSA hw:X,Y (Direct DAC/HDMI)
```

- **Bit-Perfect Mode:** Renderers write directly to the selected ALSA hardware device (`hw:X,Y`) with zero mixing, zero resampling, and zero software gain. Sample rate, bit depth, and channel count match the source stream bit-for-bit.
- **DSP Mode:** When **Software Volume** or **Resampling** is enabled in the Web GUI, Hydra Sound automatically routes the active renderer to `hw:Loopback,0,0` (via kernel `snd-aloop`) and launches **CamillaDSP** to process audio in 64-bit floating-point precision before outputting to `hw:X,Y` at the target bit depth (e.g., `S32_LE`, `S24_LE`).

---

## 3. First-Come-First-Serve Stream Orchestrator

Only one streaming protocol may own the audio output at a time:

1. **IDLE:** All enabled renderers advertise on the LAN (`Avahi` / mDNS).
2. **ACTIVE (Playing):** When a renderer receives a stream, it notifies the Orchestrator (`/api/internal/event`). The Orchestrator locks the audio output to that renderer. Incoming streams from other renderers are rejected/paused until the lock is released.
3. **PAUSED (Timeout):** If the active client pauses playback, a configurable **Pause Timeout** timer starts (e.g., 60 seconds).
   - If the client resumes before timeout -> returns to **ACTIVE**.
   - If the client hits **Stop**, disconnects, or the pause timer expires -> the active renderer's playback is stopped cleanly and the lock returns to **IDLE**.

> **DLNA note:** `gmediarender` has no event-hook option, so `DLNARenderer` runs it with `--logfile=stdout` and watches the `TransportState` lines (`PLAYING`, `PAUSED_PLAYBACK`, `STOPPED`) it prints. Each change is posted to `/api/internal/event` as `play` / `pause` / `stop`, with the codec taken from the stream URL's file extension. Sample rate and bit depth are not logged by gmediarender, so DLNA shows no incoming rate. DLNA cannot be blocked by the stream lock, because it starts playing before Hydra hears about it. Each unit advertises its own UPnP UUID (derived from `/etc/machine-id`, passed as `--uuid`) so several Hydra units on one LAN are distinct renderers instead of sharing gmediarender's built-in static id; the option is skipped on a gmediarender that lacks it. Events to the orchestrator are retried briefly on connection errors and 5xx answers, so a momentary failure cannot leave a lost `stop` holding the stream lock. A DLNA controller's volume slider acts on gmediarender's own software volume and is not synced with Hydra's volume.

> **Slimproto note:** `SlimprotoRenderer` runs `squeezelite` (the reference Slimproto player, GPLv3, unmodified) as a child process writing straight to the ALSA target, with `-C <idle>` so it releases the DAC when idle and `-m` set to a MAC derived from `/etc/machine-id` so a server recognises the player across restarts. squeezelite has no hook interface, so the adapter starts it with `-d slimproto=debug -d output=info -d stream=info -d decode=info` and follows its log: `strm command s/p/u/q/f` (server commands) and `STAT: STMs/STMp/STMr/STMu` (status it reports) become `play` / `pause` / `stop` events; the codec comes from `codec open: 'x'` and the incoming rate from `track start sample rate: N`. A server starting the next track sends flush/stop immediately followed by start, so a stop is only reported if no start follows within 0.75 s; a rate or codec change in a gapless transition is sent as a `metadata` event (a second `play` would restart the DSP pipeline). Because the log is the interface, the pinned squeezelite version's line formats are covered by tests built from captured output, and the weekly `squeezelite-upstream` workflow flags upstream changes. Server volume arrives as an `audg` gain applied by squeezelite in software (outside Hydra's volume control), so the adapter warns when it is below unity. squeezelite has no GitHub Releases: the installed build number (`squeezelite -t`) is compared with `squeezelite.h` on upstream `master` through the adapter's `check_upstream()` hook, and `scripts/modules/update_squeezelite.sh` installs the bundled binary or builds from source, keeping `squeezelite.prev` for rollback.

> **VBAN note:** `VBANRenderer` (a subclass of the shared `NetworkAudioRenderer` in `app/renderers/netaudio.py`) is implemented inside Hydra (no external binary; protocol per [quiniouben/vban](https://github.com/quiniouben/vban)) so it can see stream start/stop. It listens on a UDP port, validates VBAN PCM packets (optionally filtered by stream name and sender IP) and, on the first valid packet, asks the Orchestrator for the stream lock with a `play` event (rate and bit depth included). If another source holds the lock it drops the stream and re-checks `GET /api/internal/stream-lock` about once a second, so it never steals the lock in `last_wins` mode. While it owns the lock, audio goes through a bounded jitter buffer into `aplay` (raw PCM on stdin, wrapped in `plug`) on the same ALSA target as every other renderer; lost packets (frame-counter gaps) become silence, an overfull buffer drops the oldest audio, and a rate/format change restarts the player and sends a `metadata` event. After 3 s without packets it closes the player (freeing the DAC) and sends `stop`.

> **AES67 note:** `AES67Renderer` is the second `NetworkAudioRenderer` subclass, so the stream-lock handshake, jitter buffer, `aplay` player, idle timeout and `play`/`metadata`/`stop` events are exactly the VBAN ones (`app/renderers/netaudio.py`); only the protocol differs (`app/audio/aes67.py`: RTP v2 parsing, SDP/SAP parsing, big-endian L16/L24 to little-endian conversion). It binds a UDP socket to the stream's multicast group and joins it (optionally on a chosen interface), validates RTP payload type, whole-frame payloads and the optional sender IP, follows a single SSRC (a second sender is ignored while the first is active; a silent one is replaced), and detects loss from RTP timestamp gaps (silence fill) and duplicates/late packets (dropped). There is no PTP clock: the DAC clock drives playback and the bounded jitter buffer absorbs drift. A separate thread listens for SAP announcements (224.2.127.254:9875) and keeps a list of playable streams served by `GET /api/aes67/streams` for the settings page.

---

## 4. Volume Control & Bidirectional Client Sync

Three selectable volume modes:
1. **Disabled:** Full-scale 0 dB output; volume handled by downstream pre-amp/DAC/AVR.
2. **Hardware:** Adjusts the ALSA hardware mixer (`amixer`) on the USB DAC or HDMI interface.
3. **Software (32-bit+):** Adjusts CamillaDSP master gain in 64-bit float / 32-bit integer output precision.

Features:
- **Curves:** Selectable **Logarithmic** (perceptually linear dB scale) or **Linear** mapping.
- **Limits & Steps:** Configurable Power-On Volume, Maximum Volume Limit, and Step Size (%).
- **Client App Sync:** When volume changes via Web GUI or IR remote, the Orchestrator pushes the updated volume level back to the active renderer so the native app's volume slider stays synchronized. This is implemented for Spotify (`librespot`) and Qobuz (`pibuz`), which also report slider changes back to Hydra; AirPlay and DLNA sliders are not synced.

---

## 5. Open-Source Limitations & Prerequisites

| Service | Open-Source Module | Prerequisites | Audio Quality & Limitations |
| :--- | :--- | :--- | :--- |
| **Spotify Connect** | `librespot` | Spotify Premium account | Capped at **320 kbps Ogg Vorbis**. Spotify Lossless FLAC uses proprietary PlayPlay DRM that open-source clients cannot decrypt. |
| **Qobuz Connect** | `pibuz` | Qobuz subscription | Supports **bit-perfect Hi-Res FLAC up to 24-bit / 192 kHz**. Community reverse-engineered; may require module updates if Qobuz changes protocol. |
| **Apple AirPlay** | `shairport-sync` | Apple device / AirPlay sender | Configured for **AirPlay 1** by default for **lossless 16-bit / 44.1 kHz ALAC**. (AirPlay 2 often transcodes to 256 kbps AAC). |
| **DLNA / UPnP** | `gmrender-resurrect` | Local media server / control point | Open standard; **bit-perfect PCM/FLAC** up to DAC hardware limits. |
| **Slimproto** | `squeezelite` | Lyrion Music Server, Music Assistant or swyh-rs | **Bit-perfect FLAC/PCM** up to 32-bit / 768 kHz and optional DoP DSD; server volume is applied in software (use fixed 100 %); titles/artwork not available to Hydra; no authentication. |
| **Google Cast** | `shanocast` *(Optional, Disabled by default)* | Chrome / Cast sender | Proprietary Google certificate DRM blocks most native mobile apps (YouTube Music, Android Cast); best-effort for Chrome tab casting only. |

---

## 6. Modularity & Upstream Updates
Each streaming renderer is wrapped by an independent adapter in `backend/app/renderers/` and paired with an isolated install/update script in `scripts/modules/`. The Web GUI periodically checks GitHub Releases for newer versions of `librespot`, `pibuz`, `shairport-sync`, `gmrender-resurrect`, `shanocast`, and `camilladsp`, surfacing update notifications and one-click update triggers. `squeezelite` publishes no GitHub Releases, so its adapter overrides `check_upstream()` to compare build numbers with upstream `master`; the release bundle is built from the commit pinned in `scripts/modules/squeezelite.pin`.
