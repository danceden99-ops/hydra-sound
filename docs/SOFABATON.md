# Hydra Sound with the Sofabaton X2

Two ways to control Hydra Sound from a Sofabaton X2: **infrared** (Hydra's IR receiver) and **network** (the X2 hub calls Hydra over your LAN). You can use both at once, button by button.

> Network buttons need a Hydra Sound release that includes `/api/remote/...`. The network setup below has not yet been tried on a real X2; the app's wording may differ slightly.

## Which to use

| | Infrared | Network |
|---|---|---|
| Needs | IR receiver on Hydra, and line of sight or an IR blaster | X2 hub and Hydra on the same network |
| Holding a button (volume) | Works as set up today | Not verified: the hub may send only one request |
| Unreachable or refused | Nothing happens | Nothing happens on the remote; Hydra's log says why |

A sensible mix: network for **profiles** and **line input**, infrared for **volume**.

## Before you start

1. Give the Hydra Sound master a fixed address (a DHCP reservation in your router). This page uses `192.168.121.158`.
2. Connect the X2 hub to Wi-Fi. It uses **2.4 GHz** and does not work on a guest network. It must be able to reach port 8000 on the master.
3. For profile buttons, turn profiles on: **Configure → Output & DSP**. They are off by default.
4. For volume and mute buttons, Volume Mode must not be **Disabled**.

## Network addresses

Every button is a **POST** to `http://192.168.121.158:8000/api/remote/<action>`. No body, no header, no password.

| Action | What it does |
|---|---|
| `vol_up`, `vol_down` | One volume step (your step size, default 2%), up to your maximum volume |
| `mute_on`, `mute_off` | Mute or unmute; safe to repeat, so use these in macros and activities |
| `mute` | Toggle mute |
| `profile_music` | Switch to the Music profile |
| `profile_home_theater` | Switch to the Home Theater profile |
| `profile_custom` | Switch to the custom profile chosen on **Configure → Remote & HA** |
| `profile_cycle` | Next profile |
| `input_select` | Play the line / S/PDIF / USB input |
| `input_release` | Stop the input and give the output back to streaming |
| `input_toggle` | Switch between those two |

Profile buttons sent to the **master** also switch followers that have a linkage rule (**Configure → Cluster Manager**).

## Set up the X2

In the Sofabaton app:

1. **Add a device → Wi-Fi → IP control.** Name it `Hydra Sound`.
2. Add one command for each button you want: method **POST**, the URL from the table, headers and body left empty. For example `http://192.168.121.158:8000/api/remote/profile_music`.
3. Assign the commands to remote keys, or to steps of an activity.
4. Sync the remote, then press each button once and check the result in Hydra.

### Example activities

| Activity | Start steps for Hydra Sound |
|---|---|
| Listen to music | `profile_music`, `input_release`, `mute_off` |
| Watch a movie | `profile_home_theater`, `input_select`, `mute_off` |
| All off | `mute_on` |

Leave out `input_select` and `input_release` if your TV or AVR does not play through Hydra's input.

## Sending both infrared and network

A macro may send the same command both ways, so that at least one arrives.

- **Safe to send twice:** `profile_music`, `profile_home_theater`, `profile_custom`, `mute_on`, `mute_off`, `input_select`, `input_release`. Profile switches that are already done are ignored.
- **Never send twice:** `mute`, `input_toggle`, `profile_cycle` (the second undoes or skips past the first), `vol_up` and `vol_down` (two steps).
- A second send covers a command that got **lost**. It does not repair a switch that arrived but failed; check **Maintain → Logs & health**.

## Test from a PC first

Windows PowerShell:

```powershell
Invoke-RestMethod -Method Post http://192.168.121.158:8000/api/remote/mute
```

Run it twice to mute and unmute. The reply shows `ok`, the volume and the mute state.

## If a button does nothing

- Look at **Maintain → Logs & health** for a line starting `Network`, for example `Network profile_music -> activate(music)`.
- **No line:** the request did not arrive, or the action name is misspelled. Check the URL and that the hub's Wi-Fi reaches the master.
- The PowerShell test shows the reason for a refusal:
  - *DSP profiles are off*: turn profiles on.
  - *No matching DSP profile*: the profile was renamed or removed. For `profile_custom`, choose one on **Configure → Remote & HA**.
  - *Volume mode is Disabled*: change the volume mode.
  - *Unknown action* (404): check the spelling in the URL.
  - *Not Found* on a correct spelling: this Hydra release is older and does not have network buttons yet.

## Infrared

Infrared keeps working as before. Learn the keys on **Configure → Remote & HA**. The network actions above have the same names and do the same things as the infrared keys.

## Also possible: through Home Assistant

The X2 can talk to Home Assistant over MQTT, and Home Assistant can call Hydra. See [HOME_ASSISTANT_API_GUIDE.md](HOME_ASSISTANT_API_GUIDE.md), section 6. It adds one more thing that has to be running, so direct network buttons are simpler.

## Security

These addresses have no password, like the rest of Hydra's control API. Keep Hydra on your home network and do not forward port 8000 from the internet.
