# REW Sweeps

**Calibrate → REW Sweeps** follows REW on another PC. Hydra only reads from REW. You press Start there yourself.

## Before the sweep: a list, one after the other

Open **A list of sweeps, one after the other** and press **Start this list**.

- Hydra names the next sweep, labels it and mutes the outputs that must be silent. The tweeters stay on, because they
  play REW's timing chirp.
- When the sweep arrives from REW, Hydra goes on to the next one. **Do the last one again** and **Skip this one** are there
  if you need them.
- At the end, or with **Stop**, everything plays as before. That also happens after a power cut, when the DSP profile
  changes, or after 45 minutes without a sweep. An output that you had muted yourself stays muted.
- If REW plays through the AV receiver, switch the line input on **before** you start the list.
- Set the microphone's place in the box below. It stays for the whole list.

## After the sweep: what Hydra checks

| Check | What it means |
|---|---|
| Repeat | Two sweeps with the same speaker, place and settings are compared by themselves. Good: within 0.1 ms, 0.5 dB, and 1.5 dB in the shape. |
| Rear sub | How far the rear box was from the right time during the sweep. More than 0.3 ms: take it again. Needs this version on the rear box too. |
| Microphone file | Another file than for the sweep before. |
| Clock | REW's clock correction jumped by more than 3 ppm: usually a USB fault, or another way of playing the sweep. |

**Compare with…** on a kept sweep compares any two by hand.

## A delay from REW's Alignment Tool

For tweeters to woofers, and for the front subs to the woofers.

1. Make both sweeps with **Follow REW** on, so that Hydra knows the delays at that time.
2. In REW open the **Alignment Tool**. **A** stays, **B** is the one to shift. Find the best delay.
3. Press **Aligned sum** in REW. It appears in Hydra under **Take over a delay from REW's Alignment Tool**.
4. Press **Check it**. Hydra works out from the sum itself how much later or earlier B plays, and whether it is inverted. If
   that does not fit REW's own note, Hydra refuses it.
5. Say which outputs played in B, look at the changes, press **Apply**. **Undo** puts the old delays back.
6. Sweep both together to see whether it is right.

- If B has to play **earlier**, all other outputs and the rear sub play later instead. They keep their timing to each other.
- **Also in …** sets the same in your other DSP profiles, if they had the same delay before.
- Hydra never changes a level here. If you changed the gain in REW too, set the trim yourself.
- Do this before Subwoofer Tuning and MIMO-EQ. They belong to the delays they were made with.
