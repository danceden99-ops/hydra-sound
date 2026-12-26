# Status screen on HDMI

Plug a monitor or TV into a Hydra box. After a few seconds it shows the status of your system. It is a display only: no touch, mouse or keyboard.

## What it shows

- What plays: source, title, artist, album, cover and volume.
- The signal path: source, room correction, volume and outputs. With a FIR filter in use, its name is shown.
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

## Screen saver

After 10 minutes the sentence "no active hydrasound sessions" moves slowly over a black screen. The 10 minutes start again when:

- music plays or is paused, or the line input carries sound
- somebody uses the main box's web page
- the volume, mute or profile changes, for example with a remote

A line input that is switched on but silent does not count as a session. The main box decides, so all displays change together.

During normal use the picture moves by a few pixels every two minutes. This protects displays that can burn in.

## Settings

**Maintain → System → Status screen on HDMI**

- The switch turns the status screen on or off for this box. It is on after an update.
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

The first line is written when Hydra starts without a display. The second comes about 20 seconds after the picture appears. The numbers here are examples. A downloaded log also has one line at the top with the state at that moment.

## If the display stays dark

1. Open **Maintain → System** on the box with the display and read the line under **Status screen on HDMI**.
2. "No display is plugged in": check the cable, and that the display is switched on and set to the right input. Some displays only answer while they are on.
3. "No display output that Hydra can use": the display driver is off. On a Raspberry Pi, `/boot/firmware/config.txt` needs the line `dtoverlay=vc4-kms-v3d`. Restart after you add it.
4. Look for `[display]` in **Maintain → Logs & Health**.
