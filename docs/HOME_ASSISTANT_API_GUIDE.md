# Hydra Sound — Home Assistant REST API Programmer's Guide

**Applies to:** Hydra Sound `v4.0.23+` (Master, Standalone, and Rear DBA Slave nodes)

Hydra Sound integrates with **Home Assistant** on the same LAN using two complementary REST paths—requiring **no MQTT broker** and **no custom HACS integration**:

1. **Hydra → Home Assistant (REST API Push):** Hydra pushes live Now Playing, Volume, Audio Health, and DBA/PTP status directly to Home Assistant's `/api/states/<entity_id>` endpoint using a Long-Lived Access Token.
2. **Home Assistant → Hydra (REST Control API):** Home Assistant calls Hydra's HTTP REST API (`http://<HYDRA_IP>:8000/api/...`) via `rest_command`, `script`, and `automation` to control volume, mute, stream lock, DBA filters, and power.

---

## 1. Enabling REST Push in Hydra Sound

1. In Home Assistant, open your **Profile** (bottom-left) → **Security** → **Long-lived access tokens** → **Create token**, and copy the token.
2. In Hydra Sound's Web GUI, go to **System → Home Assistant Integration (REST API Push)**:
   - **Enable Home Assistant REST Push:** Checked
   - **Home Assistant URL:** `http://<HA_IP>:8123` (e.g., `http://192.168.121.50:8123`)
   - **Long-Lived Access Token:** Paste your token
   - **Entity Prefix:** `hydrasound` *(default; if you also enable push on a `slave_dba` node with `hydrasound`, Hydra automatically uses `hydrasound_slave` so Master and Slave entities do not collide)*
   - **Push Interval (seconds):** `10` (range `2–300`; changed states push within ~2 s)
3. Click **Save Home Assistant**, then **Test & Push Now**.

> **Note:** Entities pushed via `/api/states/...` appear in Home Assistant under **Developer Tools → States** and can be added to any dashboard, rather than under *Settings → Devices & Services*.

---

## 2. Entities & Attributes Pushed by Hydra Sound

Assuming the default prefix `hydrasound` on Master (and `hydrasound_slave` on Slave):

### `media_player.hydrasound`
- **State:** `playing` | `paused` | `idle`
- **Attributes:**
  - `friendly_name`: `"Hydra Sound"` (or `"Hydra Sound (DBA Slave)"`)
  - `source`: Active renderer (`qobuz`, `spotify`, `airplay`, `dlna`, `slimproto`, `vban`, `aes67`, etc.)
  - `media_title`, `media_artist`, `media_album_name`, `entity_picture`
  - `volume_level`: `0.0` – `1.0`
  - `is_volume_muted`: `true` | `false`
  - `volume_mode`: `disabled` | `hardware` | `software`
  - `sample_rate_hz`, `bit_depth`, `output_format`
  - `room_eq_preset`: Active Room EQ / FIR preset name or `"Off"`
  - `node_role`: `standalone` | `master` | `slave_dba`
  - `profile`: active DSP profile ID, or `"off"`

### `sensor.hydrasound_profile`
- **State:** active DSP profile ID (`music`, `home_theater`, or your own), or `off` while profiles are disabled
- **Attributes:** `profile_name`, `available_profiles`

### `sensor.hydrasound_health`
- **State:** `good` | `degraded` | `problem`
- **Attributes:**
  - `xruns`: Total XRUN count
  - `temp_c`: SoC temperature (°C)
  - `camilladsp_load`: CamillaDSP processing load (%)
  - `issues`: List of active warning/problem descriptions

### `sensor.hydrasound_dba` *(pushed when `node_role` is `master` or `slave_dba`)*
- **State (Master):** `active` (when `dba.enabled` and `AES67 TX` is running) | `standby`
- **State (Slave):** `receiving` (when `aes67` status is `connected`) | `listening`
- **Attributes (Common):**
  - `node_role`, `ptp_lock_state` (`MASTER_GM` / `SLAVE_LOCKED` / `ACQUIRING`), `ptp_offset_ns`
  - `rear_delay_ms`, `absorption_trim_db`, `lowpass_hz`, `polarity_inverted`
- **Attributes (Master-only):**
  - `slave_ip`, `slave_online`, `slave_ptp_lock`, `slave_aes67_status` (`connected` = receiving audio)
  - `aes67_tx_running`, `aes67_tx_packets`
- **Attributes (Slave-only):**
  - `master_ip`, `aes67_status`

---

## 3. Hydra Sound Control & Query REST API Reference

Base URL: `http://<HYDRA_IP>:8000` (all endpoints below are unauthenticated LAN endpoints).

| Action | Method & Path | JSON Body / Notes |
| :--- | :--- | :--- |
| Full system & stream status | `GET /api/status` | Returns `stream`, `volume`, `audio`, `system`, `audio_health`, `renderers`, `dba`, `ptp`, `slave_health` |
| DBA status & acoustics | `GET /api/dba/status` | Returns `node_role`, `ptp`, `dba`, `aes67_tx`, `slave_health`, `has_valid_filters` |
| Inspect CamillaDSP filters | `GET /api/audio/camilladsp/inspect` | Returns active pipeline, sample rate, and filter list |
| Set volume (`0–100`) | `POST /api/volume/set` | `{"volume": 45}` (clamped to `max_volume`) |
| Toggle mute | `POST /api/volume/mute` | No body required |
| List profiles & active one | `GET /api/v2/profiles` | Profile IDs, names and status |
| Switch DSP profile | `POST /api/v2/profiles/activate` | `{"id": "home_theater"}`; `409` if profiles are off or the ID is unknown. See section 6 |
| Release active stream lock | `POST /api/stream/release` | Frees the DAC from the current renderer |
| Reset XRUN counter | `POST /api/diagnostics/xruns/reset` | Clears XRUN count |
| Apply DBA to Master & Slave | `POST /api/dba/apply` | Enables DBA, starts `AES67 TX`, pushes profile to Slave |
| Clear & disable DBA filters | `POST /api/dba/clear` | Stops `AES67 TX` and clears rear DBA filters |
| Nudge DBA live parameters | `POST /api/dba/nudge` | `{"rear_delay_ms": 20.5, "absorption_trim_db": -3.0, "polarity_inverted": true}` |
| Run PTP Confidence Test | `POST /api/dba/confidence-test` | `{"target_ip": "192.168.121.112", "target_port": 8000, "samples": 10}` |
| Play / Stop test tone | `POST /api/audio/test-tone` | `{"mode": "sine", "freq_hz": 62.5}` or `{}` to stop |
| Reboot / Shutdown node | `POST /api/system/power` | `{"action": "reboot"}` or `{"action": "shutdown"}` |

---

## 4. Home Assistant `configuration.yaml` Examples

Replace `192.168.121.158` (Master) and `192.168.121.112` (Slave) with your node IPs.

```yaml
# configuration.yaml

rest_command:
  hydra_set_volume:
    url: "http://192.168.121.158:8000/api/volume/set"
    method: POST
    content_type: "application/json"
    payload: '{"volume": {{ volume | int }}}'

  hydra_toggle_mute:
    url: "http://192.168.121.158:8000/api/volume/mute"
    method: POST

  hydra_release_stream:
    url: "http://192.168.121.158:8000/api/stream/release"
    method: POST

  hydra_dba_apply:
    url: "http://192.168.121.158:8000/api/dba/apply"
    method: POST

  hydra_dba_clear:
    url: "http://192.168.121.158:8000/api/dba/clear"
    method: POST

  hydra_xruns_reset:
    url: "http://192.168.121.158:8000/api/diagnostics/xruns/reset"
    method: POST

  hydra_reboot_master:
    url: "http://192.168.121.158:8000/api/system/power"
    method: POST
    content_type: "application/json"
    payload: '{"action": "reboot"}'

  hydra_reboot_slave:
    url: "http://192.168.121.112:8000/api/system/power"
    method: POST
    content_type: "application/json"
    payload: '{"action": "reboot"}'

input_number:
  hydra_volume_slider:
    name: Hydra Sound Volume
    min: 0
    max: 70
    step: 1
    unit_of_measurement: "%"
    icon: mdi:volume-high
```

### Sample Scripts (`scripts.yaml`)

```yaml
hydra_set_volume_from_slider:
  alias: "Hydra: Apply Volume Slider"
  sequence:
    - action: rest_command.hydra_set_volume
      data:
        volume: "{{ states('input_number.hydra_volume_slider') | int }}"

hydra_night_listening:
  alias: "Hydra: Night Listening (Cap 30% & Bypass DBA)"
  sequence:
    - action: rest_command.hydra_set_volume
      data:
        volume: 30
    - action: rest_command.hydra_dba_clear
```

### Sample Automations (`automations.yaml`)

```yaml
# Keep the HA volume slider synced with Hydra's live volume
- alias: "Hydra: Sync Volume Slider from Master"
  trigger:
    - platform: state
      entity_id: media_player.hydrasound
      attribute: volume_level
  action:
    - action: input_number.set_value
      target:
        entity_id: input_number.hydra_volume_slider
      data:
        value: "{{ ((state_attr('media_player.hydrasound', 'volume_level') | float(0)) * 100) | round(0) }}"

# Push slider changes back to Hydra
- alias: "Hydra: Push Volume Slider to Master"
  trigger:
    - platform: state
      entity_id: input_number.hydra_volume_slider
  action:
    - action: script.hydra_set_volume_from_slider

# Alert if DBA Slave drops offline or loses AES67 RX while DBA is active
- alias: "Hydra: Alert on DBA Slave Fault"
  trigger:
    - platform: template
      value_template: >
        {{ is_state('sensor.hydrasound_dba', 'active') and
           (state_attr('sensor.hydrasound_dba', 'slave_online') != true or
            state_attr('sensor.hydrasound_dba', 'slave_aes67_status') != 'connected') }}
  for:
    seconds: 30
  action:
    - action: persistent_notification.create
      data:
        title: "Hydra Sound DBA Warning"
        message: >
          Rear DBA Slave ({{ state_attr('sensor.hydrasound_dba', 'slave_ip') }})
          is not locked/receiving AES67.
          Online={{ state_attr('sensor.hydrasound_dba', 'slave_online') }},
          PTP={{ state_attr('sensor.hydrasound_dba', 'slave_ptp_lock') }},
          AES67={{ state_attr('sensor.hydrasound_dba', 'slave_aes67_status') }}.
```

---

## 5. Home Assistant Lovelace Dashboard Examples

### A. Now Playing + DBA & Health Overview (`vertical-stack`)

```yaml
type: vertical-stack
cards:
  - type: media-control
    entity: media_player.hydrasound

  - type: markdown
    title: Hydra Sound — Audio & DBA Status
    content: >
      **Source:** {{ state_attr('media_player.hydrasound', 'source') or 'Idle' }}
      ({{ state_attr('media_player.hydrasound', 'sample_rate_hz') or '--' }} Hz /
      {{ state_attr('media_player.hydrasound', 'bit_depth') or '--' }}-bit)
      **Output:** {{ state_attr('media_player.hydrasound', 'output_format') or '--' }}
      **Room EQ:** {{ state_attr('media_player.hydrasound', 'room_eq_preset') or 'Off' }}
      **Health:** {{ states('sensor.hydrasound_health') | upper }}
      (XRUNs: {{ state_attr('sensor.hydrasound_health', 'xruns') }},
      Temp: {{ state_attr('sensor.hydrasound_health', 'temp_c') }} °C)

      ---
      **DBA:** {{ states('sensor.hydrasound_dba') | upper }}
      | **Master PTP:** {{ state_attr('sensor.hydrasound_dba', 'ptp_lock_state') }}
      **Slave ({{ state_attr('sensor.hydrasound_dba', 'slave_ip') }}):**
      Online={{ state_attr('sensor.hydrasound_dba', 'slave_online') }},
      PTP={{ state_attr('sensor.hydrasound_dba', 'slave_ptp_lock') }},
      AES67={{ state_attr('sensor.hydrasound_dba', 'slave_aes67_status') }}
      **Filters:** Delay {{ state_attr('sensor.hydrasound_dba', 'rear_delay_ms') }} ms,
      Trim {{ state_attr('sensor.hydrasound_dba', 'absorption_trim_db') }} dB,
      LPF {{ state_attr('sensor.hydrasound_dba', 'lowpass_hz') }} Hz
```

### B. Volume Slider & Quick Control Buttons

```yaml
type: vertical-stack
cards:
  - type: entities
    title: Hydra Sound Controls
    entities:
      - entity: input_number.hydra_volume_slider
      - entity: sensor.hydrasound_dba
      - entity: sensor.hydrasound_health

  - type: horizontal-stack
    cards:
      - type: button
        name: Mute
        icon: mdi:volume-mute
        tap_action:
          action: perform-action
          perform_action: rest_command.hydra_toggle_mute
      - type: button
        name: Release
        icon: mdi:stop-circle-outline
        tap_action:
          action: perform-action
          perform_action: rest_command.hydra_release_stream
      - type: button
        name: Apply DBA
        icon: mdi:sine-wave
        tap_action:
          action: perform-action
          perform_action: rest_command.hydra_dba_apply
      - type: button
        name: Clear DBA
        icon: mdi:close-circle-outline
        tap_action:
          action: perform-action
          perform_action: rest_command.hydra_dba_clear
```

---

## 6. Switching Profiles (Music / Home Theater)

A Home Assistant script can switch Hydra Sound between its DSP profiles.

**Before you start**
1. In Hydra, turn profiles on: **Configure → Output & DSP**. They are off by default, and while off the call is refused (`409`).
2. Send the call to the **Master (Leader)**. Followers switch with it only if you added profile linkage rules on **Configure → Cluster Manager**.
3. No token is needed. Any device on your network can make this call.

The built-in profile IDs are `music` and `home_theater`. To see yours, open `http://<HYDRA_IP>:8000/api/v2/profiles`.

Choosing the analog or S/PDIF line input in Hydra can also change the profile (by default to Home Theater).

### `configuration.yaml`

If you already have a `rest_command:` section, add `hydra_profile` under it; YAML allows each top-level key once.

```yaml
rest_command:
  hydra_profile:
    url: "http://192.168.121.158:8000/api/v2/profiles/activate"
    method: POST
    content_type: "application/json"
    payload: '{"id": "{{ profile }}"}'
```

### `scripts.yaml`

```yaml
hydra_music:
  alias: "Hydra: Music"
  icon: mdi:music
  sequence:
    - action: rest_command.hydra_profile
      data:
        profile: music

hydra_home_theater:
  alias: "Hydra: Home Theater"
  icon: mdi:theater
  sequence:
    - action: rest_command.hydra_profile
      data:
        profile: home_theater
```

Restart Home Assistant after editing, then run the scripts from **Settings → Automations & scenes → Scripts**.

### `automations.yaml` (optional)

Switch with the TV. Replace `media_player.tv` with your TV or AVR entity.

```yaml
- alias: "Hydra: Home Theater when the TV turns on"
  triggers:
    - trigger: state
      entity_id: media_player.tv
      from: "off"
  conditions:
    - condition: template
      value_template: "{{ trigger.to_state.state not in ['off', 'unavailable', 'unknown'] }}"
  actions:
    - action: script.hydra_home_theater

- alias: "Hydra: Music when the TV turns off"
  triggers:
    - trigger: state
      entity_id: media_player.tv
      to: "off"
  actions:
    - action: script.hydra_music
```

### Dashboard buttons

The last row shows the active profile. It needs the REST push from section 1.

```yaml
type: vertical-stack
cards:
  - type: horizontal-stack
    cards:
      - type: button
        name: Music
        icon: mdi:music
        tap_action:
          action: perform-action
          perform_action: script.hydra_music
      - type: button
        name: Home Theater
        icon: mdi:theater
        tap_action:
          action: perform-action
          perform_action: script.hydra_home_theater
  - type: entities
    entities:
      - entity: sensor.hydrasound_profile
        name: Active profile
```

---

## 7. MQTT Auto-Discovery (Device Card)

Hydra Sound includes a zero-dependency **MQTT 3.1.1 Auto-Discovery** publisher (`backend/app/network/ha_mqtt.py`) so it appears as a full **Device card** under **Settings → Devices & Services → MQTT** (no custom component or HA YAML required).

- **Default:** **Enabled** (`mqtt_enabled: true`). Toggle it off anytime under **Configure → Remote & HA → Home Assistant → Advanced**.
- **No traffic until configured:** Nothing is sent until **MQTT broker host** is filled in (e.g., your Mosquitto broker IP such as `192.168.121.122`).
- **Settings** (all under **Configure → Remote & HA → Home Assistant → Advanced**):
  - **MQTT Auto-Discovery** toggle (`mqtt_enabled`, default `on`)
  - **MQTT broker host** (`mqtt_host`), **port** (`1883`), **username** (`mqtt_user`), **TLS** (`mqtt_tls`), **discovery prefix** (`homeassistant`)
  - **Password** (`ha_mqtt_password`): stored in mode-`0600` `secrets.json`, never in `config.json` and excluded from backups.
- **Published Device & Entities** (availability topic `hydrasound/<prefix>/availability`, automatically publishes `offline` on clean shutdown):
  - `sensor.<prefix>_state` (Playback State)
  - `sensor.<prefix>_source` (Source)
  - `sensor.<prefix>_profile` (Active Profile)
  - `sensor.<prefix>_health` (Health)
  - `sensor.<prefix>_volume` (Volume `%`)
  - `sensor.<prefix>_sample_rate` (Sample Rate `Hz`)
  - `binary_sensor.<prefix>_muted` (Muted)
  - On a `slave_dba` node, `<prefix>` automatically defaults to `hydrasound_slave` so Master and Slave appear as two separate Devices in Home Assistant.

### Weekly Health & Utilization Digest via Home Assistant
When **Maintain → Reporting** has **Delivery Method** set to **Home Assistant notification**, Hydra posts the digest to `/api/services/persistent_notification/create` using your configured Home Assistant URL and token.
