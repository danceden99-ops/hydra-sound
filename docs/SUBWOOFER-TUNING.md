# Subwoofer Tuning

**Calibrate → Subwoofer Tuning**, in the Full build. Hydra plays bass sweeps through one subwoofer at a time, records
them with your measurement microphone, and works out settings that make all subwoofers fit together. Nothing is
changed until you press **Apply**, and **Undo** brings the old settings back.

## What you need

- Multichannel on, with the outputs on a **Scarlett 16i16 (4th Gen)** at a fixed 96 kHz (clock source Input A).
- At least one output with the role **Subwoofer**. A rear DBA sub is measured too, if one is paired.
- One free channel on the interface. Hydra uses it for exact timing; nothing has to be connected.
- A measurement microphone with an XLR plug, and its calibration file. Hydra switches 48V on and off by itself.
- Optional: a sound level meter with C weighting.
- Every output heard on its own speaker first (**Calibrate → Test Signals**, one amplifier at a time). Hydra cannot see a
  swapped cable. It asks once, and again when the channels change. A muted subwoofer output is not played: unmute it first.

## What is tuned, and what is not

| Speaker | Hydra may set |
|---|---|
| The subwoofers that are lined up with the main speakers (the first stereo sub output) | EQ cuts only. Their delays stay as you set them. |
| Other subwoofer outputs | Delay of each side, level, polarity, EQ cuts |
| Rear DBA sub | Delay, level, polarity, EQ cuts |
| Woofers, tweeters | Nothing. They get no test sound. |

Crossovers, low cuts, limiters and the maximum volume are never changed. No test signal is stronger than the maximum
volume lets music play. If the noise stays too quiet, raise the maximum volume.

## Before you start: the knobs on the subwoofers

Hydra cannot see or turn the knobs on a subwoofer or its amplifier. Whatever they do is part of what the microphone
hears. Set them first, then leave them alone.

| Control | Set it to | Why |
|---|---|---|
| Phase knob or switch | **0** | Hydra sets an exact delay instead. The knob is only a rough stand-in. |
| Low-pass (crossover) dial | **Off** or **LFE**. If there is no such setting: the highest frequency | Hydra has its own low-pass. Two in a row cut too much and add delay. |
| Gain or volume | The same on both subs of a pair, about the middle. Fine setting in step 4 | Hydra can lower a sub, but not raise it above 0 dB. |
| Speaker wires, for a passive sub with its own amplifier | + to + and − to −, unless you swapped them on purpose | A swap turns one sub around by 180 degrees. Hydra can only turn both subs of a pair together. |
| Built-in EQ or room correction | **Off** | It would change the sound after Hydra measured it. |
| Auto standby | **Always on**, if there is a choice | A sleeping sub would miss the start of a sweep. |
| DAC volume of a rear DBA sub | **100%**, or where it was when the DBA was tuned | Hydra sets its level. |

- Turn an amplifier **off** before you touch its speaker wires.
- Set the low-pass dial **before** you align the main speakers with the subs in REW. It changes the sub's timing.
- If you turn a dial from a low frequency to Off or LFE, turn the sub's gain down first. It can get louder.

## Steps

1. **Get ready.** Microphone at the main seat, ear height, pointing up, XLR cable to input 1 on the front of the 16i16.
   Knobs as in the table above. Tweeter amplifier off, subwoofer amplifiers on. Press **Start**. The music stops.
2. **Microphone.** Choose the calibration file. Play the noise, press **Louder** until it is about 75 dB, then move the
   gain until the bar ends between the green marks. Do not touch the gain knob on the 16i16 after that: Hydra stops.
3. **Loudness.** Type what your meter shows (C, Slow), next to the microphone. You can skip this if the calibration
   file has a sensitivity line. A value more than 10 dB off is refused, because the loudness stop depends on it.
4. **Match the sub levels.** Press **Compare all subs**. Hydra plays noise on each sub and says which gain knob to turn.
   Turn it, press **Again** for that sub, and repeat until the page says the levels fit:
   - both subs of a pair within 1 dB,
   - other subs able to play at least 3 dB louder than the ones lined up with the main speakers,
   - a rear DBA sub within 6 dB of them.

   Then mark the knobs with tape.
5. **Sweeps.** Press **Measure all subs**. Each sub plays twice. One place is enough for one listener. For two seats, or
   to keep an eye on another one, see "Microphone places" below.
6. **Result.** Press **Find the best settings**, look at the table and the graph, then **Apply**. **Check with a sweep**
   plays all subs together and compares the bass with what was worked out. The boost of a sub needs room that all
   outputs share, so Apply or Undo can make everything a little louder or quieter. Hydra says so, and asks before it
   gets louder.
7. Press **Resume music**.

To match the subs to the main speakers, see the next section.

Do this before you measure for Room EQ. If you change a sub's crossover or speaker EQ later, measure again.
Do the same after you turned a knob or swapped a wire: Hydra cannot notice that by itself.

## Matching the subs to the main speakers

Do it in this order. Steps 1 and 2 make the subs match each other; step 4 sets all of them against the main speakers.

1. **Lined-up pair against the woofers, by hand in REW:** level and delay of the subs next to the main speakers.
2. **The other subs against that pair:** **Compare all subs** (step 4 above), then tape the knobs.
3. **Measure:** **Measure all subs**, then take and add the three main speaker sweeps ([below](#sweeps-of-the-main-speakers-taken-by-hand)).
4. **Result:** choose **Bass level against the main speakers**, press **Find the best settings**, then **Apply**.

| Choice | Bass (25 to 80 Hz, subs and woofers together) against the main speakers (100 to 250 Hz) |
|---|---|
| Leave the sub levels as found (proposed at first) | Hydra does not aim at a level. It still shows where you are. |
| Level with the main speakers | The same average level |
| 3 dB or 6 dB above them | More bass, a matter of taste |

- All subs that play the front bass move by the same amount, so their blend stays as found. That includes the lined-up pair.
- Subs that play only the LFE channel in movies are left alone. Set their level with the receiver's test tone.
- Hydra cannot turn a sub above its own top level (0 dB, or +6 dB for the rear one). The result then says how much is
  missing: turn every sub amplifier up by that much and measure again.
- It is an average over one or two seats. Listen, and pick the choice you like.

## Microphone places

| Place | Use it for | How it counts |
|---|---|---|
| Main seat | Always | One listener: double. Two seats: the same as the second seat |
| A little to the left, a little to the right | One listener, optional, about 30 cm to each side | One listener: once each. Two seats: not at all |
| Second seat | Movies with two people | Two seats: the same as the main seat. One listener: not at all |
| Check seat | A seat that only must not get bad, such as the back row | It never steers the result (see below) |

- In the Result step, **Tune for** chooses between one listener and two seats alike. With the second seat measured, two
  seats is proposed for a movie profile and one listener for the music profile.
- **The check seat** only decides between settings that are practically equal for the seats that count, and only when you
  tune a movie profile or two seats. Hydra warns when that seat gets a clearly deeper hole, a higher peak, less even bass
  or a very different amount of bass.
- **Seat by seat** in the result shows every measured place, now and with the new settings.
- **You can measure more places after Apply** (v8.1.0 and later): Hydra keeps the settings each place was measured with.
- **To measure a place again**, choose it and press **Measure all subs**. The new sweeps replace the old ones there.
- With main speaker sweeps from REW: for two seats they are used only if both seats have them.

### One set of sweeps for everything

- Each sub is swept from **15 to 300 Hz**, the same range as your REW sweeps of the main speakers.
- While it is swept, its low-pass (crossover) is opened, the rear sub's too. The low cut, boosts and all protection stay
  on. Hydra works the real crossover in afterwards, so **you can change a sub's crossover later without new sweeps**: press
  **Find the best settings** again. After a change of the low cut or speaker EQ, measure again.
- Sweeps from v8.3 and earlier go on counting for Subwoofer Tuning. They end at 200 Hz and were made through the
  crossover, so MIMO-EQ needs new ones.
- More places can be chosen: **a little to the front, to the back, higher, lower**. They are for MIMO-EQ. Subwoofer Tuning
  shows them in the table and does not count them. The two ends of the sofa are kept for MIMO-EQ in movies, which is
  planned.

### Example: music for one seat, movies for two

1. Microphone at the main seat. **Measure all subs**, choose the music profile, **Find the best settings**, **Apply**.
2. Microphone at the other seat, choose **Second seat**, **Measure all subs**.
3. Optional: microphone in the back row, choose **Check seat**, **Measure all subs**.
4. **For DSP profile: Home Theater**, **Tune for: Two seats alike**, **Find the best settings**, **Apply**.

Music can be tuned again at any time: the second seat and the check seat do not change it.

### Floor plan (v8.1.0 and later)

With a floor plan loaded on **Calibrate → REW Sweeps**, you can click where the microphone stands. Hydra saves that
with the sweeps as a note. It never changes a calculation.

## STOP

The red **STOP** button stays at the top of the page while a session is open. The **Esc** key does the same. The sound
ends at once, the rear sub is muted, and the music stays off until you press **Resume music**. Until then no player, line
input, remote control or profile switch can start sound.

Hydra also stops by itself when:

- anything but zeros is seen on a woofer or tweeter channel. At Start Hydra proves that it can see them: a few samples of
  -126 dBFS, far below hearing, go to each of those channels,
- it gets louder than 90 dB at the microphone,
- the microphone input is overloaded, or no sound is heard from a sub,
- the page that started the sound is closed or loses its connection (after 15 seconds), also when another page is open,
- the interface stops recording, or the recording freezes (after half a second),
- the gain, 48V or the routing inside the 16i16 is changed,
- the noise has played for 5 minutes without a press of a button.

After 30 minutes without use the microphone input is switched off and put back. The music stays off until you press
**Resume music**.

**Undo** goes back one Apply at a time, up to five. Settings you changed yourself after Apply stay as you set them.

If the box restarts during a session, the microphone input, the rear sub and playback are put back at the next start.

## With REW (optional, free version)

- **Send Hydra's sweeps to REW** puts them in REW's list. A new set replaces the ones Hydra sent before. Other
  measurements are not touched.
- **Compare one sub with a REW sweep** shows how far Hydra and REW are apart between 20 and 100 Hz.
- **Add your main speaker sweeps**: see below.

### Sweeps of the main speakers, taken by hand

Hydra never plays the woofers and tweeters. Above about 55 Hz the woofers play along with the subs, so without them in the
sum Hydra would tune something you never hear.

| Sound | Made even up to |
|---|---|
| LFE in movies (never goes to the woofers) | 80 Hz. No extra sweeps needed. With an LFE low-pass below 100 Hz: 55 Hz |
| Front left and right bass, music and movies | 55 Hz. **80 Hz with your main speaker sweeps** at every seat that counts |

**Where:** at the main seat for music, and for movies with one listener. For movies with two people also at the second
seat. The check seat does not need them.

**Three sweeps at each place, four for MIMO-EQ:**

| Sweep | Amplifiers on | Amplifiers off |
|---|---|---|
| 1. Left main speaker | Woofers and tweeters | Every subwoofer, the rear one too |
| 2. Right main speaker | Woofers and tweeters | Every subwoofer, the rear one too |
| 3. One subwoofer alone, for example the left one of the first pair | That subwoofer and the tweeters | Woofers and all other subwoofers |
| 4. Only for MIMO-EQ: a second subwoofer alone | That subwoofer and the tweeters | Woofers and all other subwoofers |

The third sweep ties REW's time and level to Hydra's. The fourth proves that the timing is right: both subs must give the
same delay, within 0.1 ms. The tweeters must be on in all of them: REW's timing chirp is 5 to
20 kHz.

**Settings in REW:**

- Range **15 to 300 Hz**. Full range is not needed. Hydra refuses a sweep that starts above 20 Hz or stops below 200 Hz.
- The acoustic timing reference, with the same reference speaker for all of them, the left and the right sweep
  included. The same level for all of them.
- Length 512k, or 256k with 2 repetitions.
- Room EQ off in Hydra. Do not change delays, levels or crossovers until the sweeps are added.
- The microphone exactly where it stood for Hydra's own sweeps of that place. Take these right after them, without moving
  it: press **Resume music** (it switches 48V off), then move only the plug.
- Turn the tweeter amplifier off again before the next Hydra sweeps.

**All places at once.** Hydra has to know what each sweep is. There are two ways, and you can mix them. Of two sweeps of the same
thing the newer one counts.

- **Click:** with **Follow REW** on, every sweep appears on **Calibrate → REW Sweeps**. Choose its speaker and the microphone's
  place there, in the list or on the floor plan. Click the microphone's place in step 5 of Subwoofer Tuning as well, on the same spot
  (within 6 inches). Higher and lower look the same on a floor plan, so give those a name in REW. For them the name counts, not the click.
- **Name:** give the sweep in REW one of these names; step 7 shows the list for your subs. Capital letters do not matter, and a
  take number at the end is fine.

| Microphone at | Names |
|---|---|
| Main seat | `seat - main left`, `seat - main right`, `seat - SVS left`, `seat - SVS right` |
| A little to the left | `left - main left`, `left - main right`, `left - SVS left`, `left - SVS right` |
| Other places | The same with `right`, `front`, `back`, `up`, `down` or `second` in front |

**Look in REW** says what is there and what is missing. **Add all places** adds every place that has its sweeps. A place that
does not fit is named with the reason, and the others are added all the same.

**One place by hand:** open step 7, choose where the microphone was, choose the sweeps, and press **Add them** while the DSP profile
is in use in which you took them. Press **Find the best settings** again. Hydra allows for a delay, level or polarity of
the woofers that is different in another profile or changed later. After a change of their crossover or EQ, take the
sweeps again.

Evening out 55 to 80 Hz can cost a little evenness below 55 Hz. Finding the exact blend at the crossover stays a manual
job in REW.

## What only you can change: wires, gains and positions

**By hand, under Result.** Hydra sets level and polarity for both subs of a pair together. After **Find the best settings** it
also works out whether one of the two would fit better the other way round, or 4 dB quieter. If that is clearly better, the
result says so. Switch the amplifier off before you swap + and −. Then measure all subs again.

**Another position for one sub.** Under step 5, open **Could one subwoofer stand somewhere else?**

1. Measure all subs first, with the sub where it stands now. Best at the main seat and about 30 cm to each side.
2. Move the sub. Do not change its gain, phase or wires.
3. Give the new position a name, such as "1 ft back", choose the microphone place and press **Measure only this subwoofer**.
   Repeat for the other microphone places. The microphone must stand exactly where it stood before.
4. Up to four positions can be tried, for one sub at a time. Press **Compare the positions**. Each one gets its own best tuning.
5. **Keep it here** replaces that sub's old sweeps. Places where the new position was not measured have to be measured again.
   **Put it back** deletes the tried positions.

## MIMO-EQ for music (optional, step 8)

**What it does.** In the normal tuning every sub has one delay, one level and up to three EQ cuts. With MIMO-EQ every sub gets
one FIR filter from the left and one from the right signal. They are worked out together, for all measured places at once,
so that the subs even out the bass and cancel what would ring on.

**What it does not do.**

- It plays for **streamed music only**, with the music profile. Movies and the line input keep the normal tuning. MIMO-EQ
  for movies and for the LFE channel is planned, not built.
- **Your main speakers are not filtered.** They are measured, and they play 15, 30 or 50 ms later, so that a sub can start
  before them.
- It never asks a front sub for more than 3 dB above what plain music asks, and the rear sub for nothing above it. Low cuts,
  boosts, the rear sub's own settings and all protection stay as they are.

| Range | What may help |
|---|---|
| Up to 60 Hz | All subs, for left and right alike |
| 60 to 80 Hz | Mono subs and the rear sub fade out. So does a left sub for the right signal, and the other way round |
| 80 to 120 Hz | Only a stereo sub on its own side |
| Above 120 Hz | Fades out until 150 Hz |

**How the filters are found.** Hydra starts from the settings in use, and from the best plain delay, level and polarity for
every single sub. From there it changes the filters step by step, as long as the score at all places gets better: how even
the bass is, how fast it dies away, and that it stays as loud as now. Bass that would be heard before the main speakers
costs points, and below about 20 Hz it hardly gets louder than today. The same sweeps always give the same filters.

**What to expect.** Calculated from REW sweeps in one real room, filters on the rear sub alone made the bass more even and let
it die away about 3 dB faster, also at places they were not made for. A plain delay could not do that. With all subs the gain is
larger in simulated rooms. It has not been heard in a real room yet.

**The safety rule.** With three places or more, Hydra finds the filters once more without each place and scores them there. If
they do not beat your normal tuning at those places, Hydra says so and does not offer them.

**Steps**

1. Finish the normal tuning first (steps 1 to 6) and press **Apply**. MIMO-EQ starts from it.
2. Measure all subs at the main seat, then about 30 cm to each side. Better: also 45 cm to the front and back and 30 cm
   higher and lower. Three places are the least that Hydra can test.
3. At **every** place take the four REW sweeps described above, without moving the microphone. Name them as in the list, then
   press **Add all places** once at the end.
4. Step 8: **Find the filters**. A Raspberry Pi 5 needs about 30 seconds for 3 places and 100 for 7. The page shows how far it is and
   says so when nothing happens for half a minute. Music can go on, and
   **Cancel** stops it. What was found before stays until the new search is finished. Look at the line **With MIMO-EQ, tested**: there
   each place was left out while the filters were found. That is what to expect a little beside the measured places.
5. Open the session again (**Start**), microphone at the main seat, and press **Check with a sweep** in step 8. The subs play
   through the real filter files, for the left and for the right signal. The main speakers stay silent. Between 22 and 80 Hz the
   result should be within 2 dB of what was worked out. This works before the filters are switched on.
6. **Use these filters**. Then switch between **MIMO-EQ on** and **Normal tuning** while music plays.
7. Check left and right with the main speakers in REW, played through Hydra like music.

**When it stops by itself.** The filters fit only the settings they were made for. After a change of a sub's level, low cut or
speaker EQ, of the woofers' crossover, delay or level, of the rear sub's settings, or of the latency setting, Hydra plays
the normal tuning again and says why in step 8. Volume and Room EQ do not matter. The change can be a few dB louder or
quieter.

**Room EQ.** A FIR or Room EQ made with the normal tuning is wrong in the bass for MIMO-EQ, and the other way round. So make
two: one with the normal tuning, one with MIMO-EQ on. Choose the second one in step 8 under **Room EQ while MIMO-EQ plays**,
for each output: a preset, **Off**, or the normal one. Hydra changes over by itself. The normal Room EQ plays with the
normal tuning, for movies, for the line input, and whenever MIMO-EQ stops by itself. A preset that was deleted counts as Off.

**How much a box has to work.** `sudo /opt/hydrasound/venv/bin/python /opt/hydrasound/scripts/mimo_speed_test.py` shows how long
the search takes on this box and what the filters add while music plays. It plays nothing and changes nothing.

## DSP profiles

Settings are found for the profile in use. You can choose another one, such as Home Theater. Use a profile once before you
tune it. A result can only be applied to the profile it was found for.

Tune the music profile first (the one streaming sources use). For every other profile there is a choice:

| **... gets its own polarity, left/right delays and EQ cuts** | What Hydra sets for that profile |
|---|---|
| On (proposed) | Everything in "What is tuned" above, for this profile only. Music does not change, and movies do not have to be tuned again after you changed music. |
| Off | Delays, levels and the rear sub. Polarity, the difference between left and right delays, and EQ cuts are the ones Music has. Tune this profile again after you changed music. |

- **Never per profile:** low cuts, boosts (such as a sub's 18 Hz lift), crossovers, the mono setting and the speaker
  protection. They belong to the speaker.
- The EQ cuts of a tuning are marked **Room cut** in the speaker EQ on Output & DSP. You can tick that yourself for a cut
  that is there for the room. The next tuning replaces it. A boost cannot be a room cut.
- To go back to the shared settings, clear the box and tune again, or switch off **Own sub settings** under
  **Output & DSP → DSP profiles**. **Undo** works as well.

**Subs that play the LFE in movies** (output option **Plays the LFE in movies**, with the LFE on the line input): in the
movie profile they get only the LFE channel, not the front left and right bass. The search knows this. It sets their
delay so that they fit the other subs when a scene uses both, and leaves their level alone. Set that level first, with
the receiver's test tone and your sound level meter. The whole
order for movies is in [TWO-16I16.md](TWO-16I16.md), "Movies and the LFE channel".
