# Lip Sync with an iPhone

**Calibrate → Lip Sync (iPhone)** is optional. It measures at your seat how early or late the sound is, and works out
what to set. It measures the whole chain at once: player, AV receiver, projector or TV, and Hydra Sound.

The other procedures stay as they are. The **AVR calibration helper** works out a Lip Sync value from distances; this page
measures it. If you use both, take the measured value.

Hydra changes nothing by itself. You enter the values in the AV receiver or in the player.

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
  shows the line for `mpv.conf`.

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
low priority). Tests with simulated phones: `backend/tests/test_lipsync.py`. Log lines start with `[lipsync]`.
