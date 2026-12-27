# Status screen on HDMI

Plug a monitor or TV into a Hydra box. After a few seconds it shows the status of your system. It is a display only: no touch, mouse or keyboard.

## What it shows

- What plays: a large cover, with source, title, artist and album beside it.
- The volume as a large number, made to be read from 12 ft away. It flashes twice a second while the volume changes and stands still about a second after the last change.
- When the sound is muted, a red MUTE flashes in place of the number until the sound is back.
- The signal path in small print: source, room correction, volume control and outputs. With a FIR filter in use, its name is shown.
- Every box in the system with a green dot, or a red cross and the reason.
- One line at the bottom right with the most important problem, or "No audio problems".

## Any box works

You can plug the display into any box. It always shows the main box's status:

| Box | What it shows |
|---|---|
| Master, leader or a single box | Its own status |
| Rear box (DBA slave) | The Master's status |
| Cluster follower | The leader's status |

All boxes need v8.2.0 or newer. If the main box does not answer, the display says so and tries again by itself.

## Sleep, wake and dimming

Each box decides for its own display.

| Box and profile | The display |
|---|---|
| Master, leader or single box, music | Awake while music streams, the line input carries sound, or somebody uses the web page. Asleep after 10 minutes without that. Paused music counts as idle. |
| Master, leader or single box, movie profile | 2 minutes bright, then 5 minutes dimmed, then asleep, also while the movie plays. A change of the settings or use of the web page starts this again. The volume does not. |
| Follower or rear box | Awake while sound passes through it, or somebody uses its page or the main box’s page. Asleep 1 minute after that. |

Leaving a movie profile returns to the music rules. A monitor that is playing the box's sound over HDMI is never dimmed or put to sleep. After a wake the picture can take a few seconds to appear.

"Somebody uses the web page" means a click, key or scroll. A page that is only left open does not count.

While a movie profile keeps the display asleep, it does not wake for a volume change or for mute.

## Settings

**Maintain → System → Status screen on HDMI**

- The switch turns the status screen on or off for this box. It is on after an update.
- **Put the display to sleep when idle:** off shows the moving sentence "no active hydrasound sessions" instead.
- **Colours of the dimmed screen:** one warm colour (the start setting), no colours, half, quarter, or full colours.
- **Backlight of the dimmed screen** and **of the bright screen:** only for monitors that allow it over HDMI (DDC/CI). The dimmed one is a share of the bright one. Your monitor's own level comes back when the screen is bright again, unless you set a bright level here.
- **Try the dimmed screen** and **Try the bright screen:** show the choices on the display for 30 seconds, also before you press Apply.
- The line below says whether a display is plugged in and working.
- **Show the picture here** shows the same picture in your browser, also without a display.

## Good to know

- The picture is 1920 x 1080. A 4K display enlarges it. A smaller display gets a smaller picture.
- While the status screen runs, the Linux text console is hidden on HDMI. Switch the status screen off to use a keyboard and the console there. SSH always works.
- If Hydra plays sound over HDMI, the status screen waits for a pause before it starts.
- It does not run together with a desktop. Use Raspberry Pi OS Lite.
- It needs about 60 MB of memory, only while a display is plugged in, and always gives way to the music.

## In the log

**Maintain → Logs & Health** shows when the status screen starts and stops, and the memory of the box each time:

```
[display] HDMI status screen: not active (no display plugged in). Memory: 470 of 8062 MB used.
[display] HDMI status screen: active on HDMI-A-1 (1920x1080). Memory: 530 of 8062 MB used with it on, about 471 MB without it (it uses 59 MB).
[display] HDMI status screen: not active (no display plugged in). Memory: 472 of 8062 MB used, 530 MB while it was on.
```

The first line is written when Hydra starts without a display. The second comes about 20 seconds after the picture appears. The numbers here are examples. A downloaded log also has two lines at the top with the state and the screen settings at that moment.

Every change of the screen is written once, with the reason. So a movie can be followed from start to sleep:

```
[display] Screen: bright (movie profile started)
[display] Screen: bright -> dim (movie timer, 2 minutes after: movie profile started)
[display] HDMI-A-1: backlight: asked for 3 of 100 (50% of the bright picture), the monitor reports 3
[display] Screen: dim -> sleep (movie timer, 7 minutes after: movie profile started)
[display] HDMI-A-1: the monitor is put to sleep
```

"Screen" lines are what Hydra decided. Lines with the socket's name (HDMI-A-1) are what was done on the monitor, or why it failed. The backlight lines show the level that was asked for and the one the monitor reports afterwards. A monitor that does not answer over DDC/CI is named once. Changed screen settings are written with their old and new values. These lines are only written on the box that has the display, except the settings.

## If the display stays dark

1. Open **Maintain → System** on the box with the display and read the line under **Status screen on HDMI**.
2. "No display is plugged in": check the cable, and that the display is switched on and set to the right input. Some displays only answer while they are on.
3. "No display output that Hydra can use": the display driver is off. On a Raspberry Pi, `/boot/firmware/config.txt` needs the line `dtoverlay=vc4-kms-v3d`. Restart after you add it.
4. Look for `[display]` in **Maintain → Logs & Health**.
