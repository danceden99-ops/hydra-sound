# Hydra Sound — System Architecture & Design

## 1. Design Philosophy
Hydra Sound is a headless, audiophile-grade network audio system for small Linux boards (**Raspberry Pi 4 and 5**, and smaller boards such as the ODROID-C2 as a rear subwoofer box), running 64-bit Raspberry Pi OS Lite or similar. It aims at **bit-perfect, highest-quality playback** when no processing is asked for, with modular, independently updatable streaming adapters. One install is one of five builds (Full, Standard, Lite, DBA Slave, AES67 Bridge; see [BUILDS.md](BUILDS.md)).

The program is a FastAPI service (`backend/app`, run by systemd) with a browser interface in plain JavaScript (`frontend/v2`). Settings are kept in one `config.json`. There is no password: only devices on the box's own network, and no other website, may talk to it.

---

## 2. Dynamic Bypass Audio Pipeline

```
                         ┌─────────────────────────────────────────┐
  Active source          │  Bit-Perfect Mode (nothing to process)  │──► ALSA hw:X,Y (DAC / HDMI)
                         └─────────────────────────────────────────┘
                         ┌─────────────────────────────────────────┐
                         │  DSP Mode                               │──► alsa_cdsp plugin
                         └─────────────────────────────────────────┘    (fallback: ALSA Loopback)
                                                                             │
                                                                             ▼
                                                                     CamillaDSP (64-bit float)
                                                                             │
                                                                             ▼
                                                                     ALSA hw:X,Y
```

- **Bit-Perfect Mode:** sources write straight to the chosen ALSA device (`hw:X,Y`): no mixing, resampling or software gain.
- **DSP Mode** is used when any of these is true: resampling or software volume is on; Room EQ is active; the output has a mono mix, speaker EQ or low-cut protection; a USB safety mute is needed; Multichannel is on; or the box is a DBA Master, a DBA rear node or a low-delay AES67 subwoofer receiver.

Room EQ (with its presets and DSP profiles) and **speaker EQ** are kept apart: speaker EQ is what a speaker needs in any room, and Room EQ never changes it.

---

## 3. First-Come-First-Serve Stream Orchestrator

Only one source may own the audio output at a time:

1. **IDLE:** the enabled sources advertise on the network.
2. **ACTIVE:** a source that starts playing notifies the Orchestrator (`/api/internal/event`), which locks the output to it.
3. **PAUSED:** after the **Pause Timeout** (default 60 seconds), or on Stop or disconnect, the lock is released.

The **lock mode** decides what a second source may do: take over a paused one (`preempt_paused`, default), nothing (`strict`), or take over at once (`last_wins`).

Sources: Spotify Connect, Qobuz Connect, AirPlay, DLNA, Google Cast (optional), Slimproto, Bluetooth, VBAN, AES67, and a line, S/PDIF or USB input.

> **DLNA note:** `gmediarender` has no event-hook option, so `DLNARenderer` runs it with `--logfile=stdout` and watches the `TransportState` lines (`PLAYING`, `PAUSED_PLAYBACK`, `STOPPED`) it prints. Each change is posted to `/api/internal/event` as `play` / `pause` / `stop`, with the codec taken from the stream URL's file extension. Sample rate and bit depth are not logged by gmediarender, so DLNA shows no incoming rate. DLNA cannot be blocked by the stream lock, because it starts playing before Hydra hears about it. Each unit advertises its own UPnP UUID (derived from `/etc/machine-id`, passed as `--uuid`) so several Hydra units on one LAN are distinct renderers instead of sharing gmediarender's built-in static id; the option is skipped on a gmediarender that lacks it. Events to the orchestrator are retried briefly on connection errors and 5xx answers, so a momentary failure cannot leave a lost `stop` holding the stream lock. A DLNA controller's volume slider acts on gmediarender's own software volume and is not synced with Hydra's volume.

> **Slimproto note:** `SlimprotoRenderer` runs `squeezelite` (the reference Slimproto player, GPLv3, unmodified) as a child process writing straight to the ALSA target, with `-C <idle>` so it releases the DAC when idle and `-m` set to a MAC derived from `/etc/machine-id` so a server recognises the player across restarts. squeezelite has no hook interface, so the adapter starts it with `-d slimproto=debug -d output=info -d stream=info -d decode=info` and follows its log: `strm command s/p/u/q/f` (server commands) and `STAT: STMs/STMp/STMr/STMu` (status it reports) become `play` / `pause` / `stop` events; the codec comes from `codec open: 'x'` and the incoming rate from `track start sample rate: N`. A server starting the next track sends flush/stop immediately followed by start, so a stop is only reported if no start follows within 0.75 s; a rate or codec change in a gapless transition is sent as a `metadata` event (a second `play` would restart the DSP pipeline). Because the log is the interface, the pinned squeezelite version's line formats are covered by tests built from captured output, and the weekly `squeezelite-upstream` workflow flags upstream changes. Server volume arrives as an `audg` gain applied by squeezelite in software (outside Hydra's volume control), so the adapter warns when it is below unity. squeezelite has no GitHub Releases: the installed build number (`squeezelite -t`) is compared with `squeezelite.h` on upstream `master` through the adapter's `check_upstream()` hook, and `scripts/modules/update_squeezelite.sh` installs the bundled binary or builds from source, keeping `squeezelite.prev` for rollback.

> **VBAN note:** `VBANRenderer` (a subclass of the shared `NetworkAudioRenderer` in `app/renderers/netaudio.py`) is implemented inside Hydra (no external binary; protocol per [quiniouben/vban](https://github.com/quiniouben/vban)) so it can see stream start/stop. It listens on a UDP port, validates VBAN PCM packets (optionally filtered by stream name and sender IP) and, on the first valid packet, asks the Orchestrator for the stream lock with a `play` event (rate and bit depth included). If another source holds the lock it drops the stream and re-checks `GET /api/internal/stream-lock` about once a second, so it never steals the lock in `last_wins` mode. While it owns the lock, audio goes through a bounded jitter buffer into `aplay` (raw PCM on stdin, wrapped in `plug`) on the same ALSA target as every other renderer; lost packets (frame-counter gaps) become silence, an overfull buffer drops the oldest audio, and a rate/format change restarts the player and sends a `metadata` event. After 3 s without packets it closes the player (freeing the DAC) and sends `stop`.

> **AES67 note:** `AES67Renderer` is the second `NetworkAudioRenderer` subclass, so the stream-lock handshake, jitter buffer, `aplay` player, idle timeout and `play`/`metadata`/`stop` events are exactly the VBAN ones (`app/renderers/netaudio.py`); only the protocol differs (`app/audio/aes67.py`: RTP v2 parsing, SDP/SAP parsing, big-endian L16/L24 to little-endian conversion). It binds a UDP socket to the stream's multicast group and joins it (optionally on a chosen interface), validates RTP payload type, whole-frame payloads and the optional sender IP, follows a single SSRC (a second sender is ignored while the first is active; a silent one is replaced), and detects loss from RTP timestamp gaps (silence fill) and duplicates/late packets (dropped). This receiver does not use a PTP clock: the DAC clock drives playback and the bounded jitter buffer absorbs drift. (The DBA rear node and low-delay subwoofers use a different, clock-locked receiver, section 6.) A separate thread listens for SAP announcements (224.2.127.254:9875) and keeps a list of playable streams served by `GET /api/aes67/streams` for the settings page.

---

## 4. Volume Control & Bidirectional Client Sync

Three selectable volume modes:
1. **Disabled:** Full-scale 0 dB output; volume handled by downstream pre-amp/DAC/AVR.
2. **Hardware:** Adjusts the ALSA hardware mixer (`amixer`) on the USB DAC or HDMI interface.
3. **Software (32-bit+):** Adjusts CamillaDSP master gain in 64-bit float / 32-bit integer output precision.

Features:
- **Start volume:** each new CamillaDSP (one per stream and sample rate) starts with the volume and mute in `hydra_volume.yml`. Only Hydra writes that file; `scripts/camilla_cdsp_config.sh` (on a rear box `output/start_volume.py`, from the receiver) copies it to CamillaDSP's state file (`camilladsp_state.yml`) for every start and starts muted if it is missing or above the limit. The state file itself is never read as a source: CamillaDSP rewrites it and can leave it empty or with an old mute.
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

## 6. More than one box, and more than two channels

- **Double Bass Array (DBA):** the Master sends its audio as PTP-synchronized AES67 (`renderers/aes67_tx.py`) to a rear node. The rear node runs `renderers/rear_engine.py`, a separate low-delay process: it picks each sample by time, from the Master's RTCP reports and both clocks, and feeds CamillaDSP with the rear sub's delay, polarity, trim, filters and EQ.
- **Network time (`system/time_sync.py`):** `PTPManager` switches `systemd-timesyncd`/`chrony` off (a `--runtime` mask) only while this box is a PTP slave with PTP running, and on for every other box. The PTP OS tuning does not touch it.
- **Clock jumps:** NTP sets the Master's system clock, `phc2sys -S 0.1` makes the NIC clock follow a jump (`network/ptp.py`, `phc2sys_command`), and `ptp4l` sets the rear. In `rear_engine.py`, `Engine.now()` never jumps: it compares the system clock with the monotonic one and moves its origin, so use it and never `time.time()` there. Reports more than 0.5 s off are refused (`clock_off` event). The Master compares both clocks every 10 s (`SlaveHealthMonitor._check_clock`). Tests: `tests/test_clock_step.py`.
- **Multichannel:** up to 2 inputs and 6 output buses with crossovers and tweeter protection, on local channels or sent over AES67 ([MULTICHANNEL.md](MULTICHANNEL.md)).
- **DSP profiles:** named sets such as Music and Home Theater, switched by the line input, the web page, a remote or Home Assistant ([PROFILES.md](PROFILES.md)).
- **Cluster Manager:** a Leader lists Followers and switches their linked profiles.
- **Two Scarlett 16i16s over ADAT:** the box beside the second unit only watches and sets its routing (`audio/equipment.py`, [TWO-16I16.md](TWO-16I16.md)).

---

## 7. Measurement and status

- **DBA Wizard** and delay optimizer (`audio/dba_analyzer.py`, `audio/dba_optimizer.py`) work from REW sweeps.
- **Subwoofer Tuning** (`measure/`) plays and records its own bass sweeps through a measurement microphone and finds delay, level, polarity and EQ for all subwoofers ([SUBWOOFER-TUNING.md](SUBWOOFER-TUNING.md)).
- **MIMO-EQ** (`measure/mimo.py` finds the filters with a search that scores evenness, decay, level and early bass at all places, starting from the settings in use, `audio/mimo_play.py` puts them into the multichannel config): two FIR filters per subwoofer channel, one from left and one from right, for streamed music only. `mimo_play.problem` decides on every config build whether they still fit the settings; if not, the normal tuning plays. `MimoConfig.room_eq` names the Room EQ of each output while the filters play (`mimo_play.with_room_eq`, applied at build time only). The search runs in its own low-priority process (`measure/mimo_job.py`), so it can be cancelled and leaves the music alone. The check sweep (`Session.mimo_check`) uses the config that music gets, with the main speakers' channels taken out of the first mixer.
- **Audio Path**, confidence tests and health events show what is wired and what is running.
- **Audio Path Check** (`system/dsp_check.py`, started by `system/dsp_job.py`): runs the box's own CamillaDSP template (or `camilladsp.yml` on a box with the low-delay receiver) through the real start script and CamillaDSP on a private copy in memory, with files in place of the player and the sound card. `system/dsp_expected.py` predicts every output from `config.json` alone and must never call the code that builds the CamillaDSP config. **When a setting that changes the sound is added, it needs a line there too**, or the check fails on boxes that use it. The same engine runs in the test suite, with healthy example systems and deliberate faults (`tests/test_dsp_check.py`).
- **Output checker** (`app/output/`), step 1 of the output safety design: `checker.py` follows the sound through a finished CamillaDSP setup and lists what is unsafe: an output that misses the volume control or its limit, a boost above it, a tweeter or sub without its filters, an output much louder than set, sound where none belongs, another sound card. It must not call the code that builds setups. What the settings ask for comes from `dsp_expected.py`, so a new sound setting needs its line there. `watch.py` runs it in one background thread wherever a setup is made (`engine.py`, `pipeline.py`, `measure/rig.py`) and reports: log (`[output check]`), log header, Maintain -> Confidence Tests. A new way to start CamillaDSP must call `watch.setup`. Tests: `tests/test_output_check.py`.
- **Stop unsafe setups** (`output_check.stop_unsafe`, off by default), step 3: `watch.setup` and the others then wait and return why a setup is refused. Refused means: CamillaDSP starts with its **main** volume muted (Hydra only ever moves Aux1, so nothing else undoes it, and it works without a volume filter); a live change raises `OutputRefused` before anything is touched. `stamp.py` keeps the checksum of the approved setup and its FIR files in `camilladsp_in.ok` (players) and `camilladsp.ok` (rear box); `scripts/camilla_cdsp_config.sh` and `put_start_volume` compare it before every start. `digest` and `setup_sum` in the script must stay the same. Write such a setup only through `_put_setup`. Tests: `tests/test_output_stop.py`.
- **Output package** (`app/output/`), steps 2 and 4: the only code that changes what the speakers get. `engine.py` starts CamillaDSP and sends setups, volume and mute (`CamillaDSPManager`; the builders stay in `audio/camilladsp.py` and have no effect by themselves), `volume.py` is the volume controller, `start_volume.py` the start rule of the rear box, `scarlett.py` writes 16i16 controls (`set_control(..., reason=)`; the expert panel uses `by_hand`, which raises `Doubt` for a risky or wrong change until it is confirmed), `test_signal.py` has the rules for test tones. `tests/test_output_boundary.py` fails when code outside sends such a command (no exceptions) or starts a player in a place that is not in its `APPROVED` list. It does not see a command name built from pieces, or a player that is not in `PLAYERS`.
- **File layout**, step 5: `api/routes.py` only collects the `api/web_*.py` files (sound, DBA, EQ, REW, system, logs, backups, network, shared helpers). Settings that decide what the speakers get are in `config_sound.py`; `config.py` offers them too. Next to `audio/camilladsp.py` (building a setup): `camilladsp_levels.py` (volume levels, word formats) and `camilladsp_process.py` (the program and its leftovers).
- **Loop tests with a 16i16** (`system/loop_tests.py`: what is possible, cable steps, the run; `system/loop_unit.py`: the 16i16's settings; `system/loop_check.py`: the sound, in a process of its own): real playback through ALSA, Hydra's plugins, the start script and CamillaDSP, on a private copy of the settings, recorded by the 16i16. The feeds to other boxes end inside the test. `loop_unit.Guard` holds the safety rules: save the settings to `loop_test_restore.json`, switch every output off, read back, and only then play; one socket at a time comes on. `confidence.recover` puts the settings back after a crash. `dsp_job.line_job` checks the line input path in memory. The tests run on a simulated 16i16 (`tests/loop_sim.py`) with the real ALSA and CamillaDSP.
- **Latency Test with a 16i16** (`system/latency_steps.py`: offer, cable steps, results; `system/latency_loop.py`: the measurement, in a process of its own): runs in `LoopRun` like the loop tests. The line input's own CamillaDSP setup gets a Dither filter as a noise source and a copy of the input on a free channel; ALSA's `file` plugin records both directions. The result goes to `latency_results.json`, which `calibration.front_delay_budget` uses ([LATENCY-TEST.md](LATENCY-TEST.md)).
- **Stress and USB test** (`system/confidence.py`, `scripts/adat_loopback_test.py`): the script plays known numbers and follows them on two ways back, inside the 16i16 (USB and the Pi) and over the optical link, which is a fixed number of frames longer. That difference tells an error made while playing from one made while recording. It ends with a `DATA {json}` line for Hydra. Both the script and the network loop first send faults on purpose and must find them. Every part of the stress test runs in `part()`, so one that breaks fails alone, and playback comes back only after all have ended. `ConfidenceRunner.has_16i16` keeps the watchers of the 16i16 away. A part that did not run is `skip`, a run that the user ended is `stop`; neither is ever a pass. Full results: `confidence_runs/` beside `config.json`. Tests: `tests/test_adat_script.py`, `tests/test_stress_run.py`.
- **Hydra's `alsa_cdsp` plugin must never let CamillaDSP's input run empty while a player has more to give.** CamillaDSP waits two chunks, then fills the chunk up with zeros and sends them through all filters and delays. `test_cdsp_plugin.py` checks this behind a delay filter.
- **Statistics in the log:** `system/cooling.py` (temperature and fan) and `system/rear_stats.py` (how steadily a rear box plays; `LoopWatch` in `renderers/rear_engine.py` finds the cause of each stall).
- **Lip Sync (iPhone)** (`lipsync/`) makes test clips, and measures from a phone's video how early or late the sound is. It sends no sound and changes no setting; ffmpeg runs in a low-priority process of its own (`lipsync/job.py`) ([LIP-SYNC.md](LIP-SYNC.md)).
- **Status screen on HDMI** (`kiosk/`): a separate low-priority program draws straight to the display driver (no desktop or browser), and every box shows the main box's status ([STATUS-SCREEN.md](STATUS-SCREEN.md)).

---

## 8. Modularity & Upstream Updates
Each streaming renderer is wrapped by an independent adapter in `backend/app/renderers/` and paired with an isolated install/update script in `scripts/modules/`. The Web GUI periodically checks GitHub Releases for newer versions of `librespot`, `pibuz`, `shairport-sync`, `gmrender-resurrect`, `shanocast`, and `camilladsp`, surfacing update notifications and one-click update triggers. `squeezelite` publishes no GitHub Releases, so its adapter overrides `check_upstream()` to compare build numbers with upstream `master`; the release bundle is built from the commit pinned in `scripts/modules/squeezelite.pin`.
