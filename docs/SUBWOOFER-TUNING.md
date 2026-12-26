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

## What is tuned, and what is not

| Speaker | Hydra may set |
|---|---|
| The subwoofers that are lined up with the main speakers (the first stereo sub output) | EQ cuts only. Their delays stay as you set them. |
| Other subwoofer outputs | Delay of each side, level, polarity, EQ cuts |
| Rear DBA sub | Delay, level, polarity, EQ cuts |
| Woofers, tweeters | Nothing. They get no test sound. |

Crossovers, low cuts, limiters and the maximum volume are never changed.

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
   gain until the bar ends between the green marks.
3. **Loudness.** Type what your meter shows (C, Slow), next to the microphone. You can skip this if the calibration
   file has a sensitivity line.
4. **Match the sub levels.** Press **Compare all subs**. Hydra plays noise on each sub and says which gain knob to turn.
   Turn it, press **Again** for that sub, and repeat until the page says the levels fit:
   - both subs of a pair within 1 dB,
   - other subs able to play at least 3 dB louder than the ones lined up with the main speakers,
   - a rear DBA sub within 6 dB of them.

   Then mark the knobs with tape.
5. **Sweeps.** Press **Measure all subs**. Each sub plays twice. If you like, repeat with the microphone about 30 cm to
   the left and to the right. The main seat counts double.
6. **Result.** Press **Find the best settings**, look at the table and the graph, then **Apply**. **Check with a sweep**
   plays all subs together and compares the bass with what was worked out.
7. Press **Resume music**.

Do this before you measure for Room EQ. If you change a sub's crossover or speaker EQ later, measure again.
Do the same after you turned a knob or swapped a wire: Hydra cannot notice that by itself.

## STOP

The red **STOP** button stays at the top of the page while a session is open. The **Esc** key does the same. The sound
ends at once, the rear sub is muted, and the music stays off until you press **Resume music**.

Hydra also stops by itself when:

- anything but zeros is seen on a woofer or tweeter channel,
- it gets louder than 90 dB at the microphone,
- the microphone input is overloaded, or no sound is heard from a sub,
- the page is closed or loses its connection while something plays (after 15 seconds),
- the interface stops recording.

If the box restarts during a session, the microphone input, the rear sub and playback are put back at the next start.

## With REW (optional, free version)

- **Send Hydra's sweeps to REW** puts them in REW's list. A new set replaces the ones Hydra sent before. Other
  measurements are not touched.
- **Compare one sub with a REW sweep** shows how far Hydra and REW are apart between 20 and 100 Hz.
- **Add your main speaker sweeps** lets the search see the main speakers as well. Take three sweeps by hand in REW, with
  the acoustic timing reference and Room EQ off: left main speaker, right main speaker, and one subwoofer alone. That
  subwoofer ties REW's time and level to Hydra's.
  - Range **15 to 300 Hz** is enough. Length 512k, or 256k with 2 repetitions.
  - The same level, microphone place and reference speaker for all three.
  - The tweeter amplifier must be **on**: REW's timing chirp is 5 to 20 kHz. Turn it off again before Hydra's sweeps.
  - Hydra uses the main speakers in the sum but tunes only 22 to 55 Hz. Blending the subwoofers with the main speakers
    around the crossover stays a manual job in REW.

## DSP profiles

Settings are found for the profile in use. You can choose another one, such as Home Theater. Then only delays, levels
and the rear sub are set, because EQ cuts and polarity belong to the speakers and are shared by all profiles. Use that
profile once before you tune it.

**Subs that play the LFE in movies** (output option **Plays the LFE in movies**, with the LFE on the line input): in the
movie profile they get only the LFE channel, not the front left and right bass. The search knows this. It sets their
delay so that they fit the other subs when a scene uses both, and leaves their level alone. Set that level first, with
the receiver's test tone and your sound level meter. The whole
order for movies is in [TWO-16I16.md](TWO-16I16.md), "Movies and the LFE channel".
