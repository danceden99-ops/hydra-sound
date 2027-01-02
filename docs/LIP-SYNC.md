# Lip Sync with an iPhone

**Calibrate → Lip Sync (iPhone)** is optional. It measures at your seat how early or late the sound is, and works out
what to set. It measures the whole chain at once: player, AV receiver, projector or TV, and Hydra Sound.

The other procedures stay as they are. The **AVR calibration helper** works out a Lip Sync value from distances; this page
measures it. If you use both, take the measured value.

Hydra changes nothing by itself. You enter the values in the AV receiver or in the player, or mpv asks Hydra for its own
(see below).

Full and Standard builds only. The page needs the free program ffmpeg. New installs have it; on a box that was updated, press
**Install ffmpeg** on the page once.

## The steps

1. **Make a test clip** for each frame rate and sound format you use. Hydra makes Dolby Digital, Dolby Digital Plus and PCM.
   For Atmos, TrueHD and DTS, give it a file that has such a track, for example the noise from a test disc. The track is
   used unchanged. Finished clips, also several at once, are added as they are. Clips stay on the box when Hydra is updated;
   they are not in the backup. Copy them to where your player finds them.

   Hydra does not come with Atmos, TrueHD or DTS clips: they cannot be made without licensed software, and test files of
   others may not be passed on freely.
2. **Film the screen** from your seat: 1080p at 60 fps, Auto FPS off. Volume down before the first start. Lock the exposure on
   the white picture (press and hold until AE/AF LOCK). Start the clip at least 3 times in one video.
3. **Send the recording.** Say which clip and player it was, and what Lip Sync was set to on the AV receiver. Hydra can read
   that from a Yamaha. Measuring takes about as long as the recording. Music goes on.
4. **Enter the value** that the page shows, and record once more to check it.

## Playing the clips from Hydra (Jellyfin, from v10.1)

Hydra can start a clip on a Jellyfin player, 3 times in a row, so you only hold the phone.

1. Open **Connections**. Enter the address of your Jellyfin server, and an API key that you make there (Dashboard, API Keys).
   The key stays on the box, is in no backup, and is never shown again. **Test connection** tries what you typed, saved or
   not, and says what is wrong: the address or the key.
2. Copy the clips into a Jellyfin library and let Jellyfin scan it. Hydra finds them by their size or file name.
3. Open the Jellyfin app on the player. Press **Find players**, choose the player and the clip.
4. Start recording, press **Cast the clip 3 times**, and lock the phone on the white picture.
5. When it is done, the form is filled in. Send the video.

It works with apps that Jellyfin can control, such as Jellyfin MPV Shim, and JellyRock on a Roku (2.23 or newer; a server with
https needs JellyRock's server plugin). Hydra warns when Jellyfin converts the clip's sound, because then another format is
measured.

## Watching an HDFury (from v10.1)

Enter its IP address under **Connections**. **Test connection** says whether it answers and which picture it sees. While a clip is cast, or after **Watch the picture while I film**, Hydra reads what
goes to the screen once a second: resolution, frame rate, HDR and lost signals. It is kept with the result, and Hydra warns
when the screen did not run at the clip's frame rate. Hydra never changes anything on the HDFury. Tried with a Vertex2.

## mpv asks Hydra for the delay (from v10.1)

mpv can need a different delay for each sound format. With a small script it asks Hydra each time it opens a film.

1. Press **Download hydra_lipsync.lua** and save the file in mpv's `scripts` folder (Windows: `%APPDATA%\mpv\scripts`). Your
   box's address is in it already, as your browser reached it. If the name ends in `.local` and mpv waits long, open Hydra by its
   IP address and download the script again.
2. Remove any `audio-delay=` line from `mpv.conf`.

- **Only what you measured counts.** Another sound format, another frame rate, or a box that is off means 0 ms. The script never
  guesses and never holds up a film.
- **The AV receiver's present value is taken into account** when Hydra knows a Yamaha's address. Otherwise Hydra uses the value
  from your newest measurement.
- **Test clips play with 0 ms**, so that you measure the undelayed chain. To check a delay, switch on **Check mode**, film
  once more, and switch it off.
- Settings of the script, if you need them, go into `script-opts/hydra_lipsync.conf`: `url`, `timeout` (seconds), `osd` (yes/no).

For your own scripts, both addresses answer in JSON:

| Address | Answer |
|---|---|
| `/api/lipsync/mpv?fps=23.976&codec=truehd&profile=Dolby%20TrueHD%20%2B%20Dolby%20Atmos&bitstream=yes` | `delay` in seconds, `delay_ms`, `found`, `reason` (`ok`, `not measured`, `test clip`) |
| `/api/lipsync/mpv/table?avr_ms=0` | every measured delay at once |

`bitstream=no` means that mpv decodes the sound itself; that counts as PCM.

## What the result means

- **Early** means the sound comes before the picture, **late** after it.
- **Good:** every start is within 25 ms.
- **Within limits:** at most 45 ms early or 125 ms late, the limits of ITU-R BT.1359 that most people do not notice.
- Players do not start with the same timing each time. Differences of 20 to 50 ms between starts are common. No setting
  removes them, so Hydra judges the whole range and not the average.

## Why one value is often not enough

- **The sound format matters.** An AV receiver can need much longer for Atmos than for Dolby Digital. On a Yamaha RX-A3060 we
  measured 80 to 90 ms.
- **The frame rate matters.** Projectors and TVs hold some pictures back. At 24 pictures a second these take longer than at 60.
- **A delay can only make sound later.** If the sound is late already, the picture has to wait: a slower picture setting on the
  projector or TV. Or play that film on another player.
- **mpv can do both.** `audio-delay` takes a value for each sound format, also a negative one (sound earlier). The page
  shows the line for `mpv.conf`, or a script lets mpv ask for it.

## When to measure again

After a change of Hydra's latency mode or FIR for movies, whether film sound goes through Hydra, the AV receiver's sound
settings or distances, or the projector's picture mode. Results from before such a change of Hydra are kept, marked
**older setup**, and not counted. Hydra cannot see the other changes: delete those results yourself.

## How exact is it?

- Simulated recordings with a known offset came out right within 2 ms on average, 6 ms at worst.
- Within one start the readings differ by less than 1 ms on real iPhone recordings.
- The phone itself adds a few ms. 3 ms was measured on an iPhone 17 with a clap, and is taken off. Other phones may differ by
  a few ms. You can change it under **Phone correction**.

## If it does not work

| Message | What to do |
|---|---|
| The video has 24 or 30 pictures a second | Set 1080p at 60 fps and switch Auto FPS off. |
| No white flashes, or only a few | The screen must fill the middle of the picture. Record until after the last flash. |
| The flashes are there, but not the sound | Turn the volume up, or choose the clip that was played. |
| This looks like another clip | Choose the clip that was played. |
| The flashes came unevenly | The screen did not run at the clip's frame rate. Switch on the player's frame rate matching. |

Photos on the iPhone makes videos smaller when you choose them on a web page, and that spoils the timing. Use AirDrop, a cable,
iCloud Drive or Google Drive, or choose the video from **Files**.

## For developers

`app/lipsync`: `clips.py` makes the clips, `analyze.py` reads a recording, `advice.py` judges the results, `store.py` keeps them
in `lipsync.json` (in the backup), `runner.py` holds the one upload and the one running job (`job.py`, a process of its own at
low priority), `jellyfin.py` casts, `hdfury.py` watches, `mpv.py` and `hydra_lipsync.lua` serve mpv. Tests:
`backend/tests/test_lipsync.py` with simulated phones, `test_lipsync_devices.py` with a stand-in for Jellyfin and a real mpv. Log lines start with `[lipsync]`.
