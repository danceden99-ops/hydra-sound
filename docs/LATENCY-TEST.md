# Latency Test

**Calibrate → Latency Test** measures how long sound takes from Hydra's line input to its outputs, and what the devices around it
add. The results replace the estimates on Calibration Plan, Signal Flow and Logs & health.

There are two ways:

- **With a Scarlett 16i16 (4th Gen), from v10.3.** It measures itself, with your real settings. Most of this page is about it.
- **With any other interface:** a second USB interface, such as a Scarlett Solo, plays short chirps and records them. Plain
  stereo at 48 kHz. The page shows the two cables step by step.

## How it works with a 16i16

Hydra's line input starts as in use, and very quiet noise is added inside it. A copy of the noise leaves on a channel that nothing
else uses. The 16i16 sends that channel back into the line input, inside the unit or through your cables. So the noise goes round,
weaker each time, and the time of one round is the delay.

- **Each start of a stream is a little different,** by 1 to 2 ms. Hydra's own delay is therefore measured over several starts and
  shown with its range.
- **What a cable, a DAC or an optical link adds is exact** to about 0.01 ms in simulation, because the unit records the sound inside and the
  returning sound at the same moment.

**Tried so far:** with the real CamillaDSP on a simulated sound card. Not yet on a real 16i16.

## What you can measure, and the cables

Nothing has to be plugged in before the start. Hydra mutes all outputs, then asks for one step at a time. You can leave steps out.

| Measurement | Cables |
|---|---|
| **Hydra and every output:** each DSP profile, the three latency modes, and how far each output is behind | None |
| **The 16i16's converters** | 1 patch cable 1/4″ to 1/4″ (TRS or TS): Line output 3 → Line input 5 |
| **Tweeter DAC on S/PDIF,** such as a FiiO Warmer | The patch cable above first. Then a coax digital cable RCA to RCA (75 ohm): S/PDIF output → the DAC's coax input, and an RCA to 1/4″ TS cable: the DAC's left output → Line input 5 |
| **Rear box's DAC** | 1 cable from the DAC's left output (RCA) to 1/4″ TS, long enough to reach: → Line input 5 |
| **Optical link** | 1 Toslink cable: Optical Out → Optical In of the same 16i16 |
| **Movie path to the equipment-room subs** | 2 Toslink cables, one each way between the two units, and the patch cable on the second unit: its Line output 3 → its Line input 1 |
| **Movie path to the front speakers** | The same 2 Toslink cables, and the patch cable from this unit's Line output 3 → the second unit's Line input 1 |
| **Center against front, from the AV receiver** | 2 RCA to 1/4″ TS cables: the receiver's Front Left pre-out → Line input 1, its Center pre-out → Line input 5. And the patch cable: Line output 1 → Line input 6 |

**For everything together:** 1 patch cable 1/4″ to 1/4″ (at least as long as the way between the two units), 2 RCA to 1/4″ TS cables,
1 coax digital cable, and 2 Toslink cables. Use ordinary cables: no microphone or speaker cables.

## Before you start

1. Unplug or switch off the amplifiers behind the sockets you use. The test noise is very quiet, about 68 dB below full level.
2. Turn the gain knobs of inputs 1 and 2 all the way down, 48V off.
3. **Both 16i16s:** the second one is connected by USB to its own Hydra box, with the **Equipment-room 16i16 monitor** on and Ready.
   It must show that its clock is locked. Otherwise nothing comes back.
4. **AV receiver:** download the clip "Center against front" from the page and play it on the player that is connected to the receiver,
   when Hydra says so. Receiver on Straight, volume about -20 dB.

## The results

- **Hydra, [profile], [mode]:** from input to output inside the unit, without converters. ± is half the range of the starts.
- **The same, after 45 seconds:** Hydra evens out its buffer slowly while it plays, so a long film can end up a little different.
- **Input to [output]:** the total for that output, with its crossover, EQ, FIR and delays.
- **Converters:** add this to Hydra's own delay for the time from socket to socket.
- **S/PDIF DAC after the line outputs:** how much later (+) the DAC plays than the 16i16's line outputs.
- **Front left after the center:** compared with what your speaker distances need, if the AVR calibration helper has saved them. It says by
  how many feet to change the center in the receiver. The clip comes in Dolby Digital, Dolby Digital Plus and PCM; Hydra cannot make Atmos or DTS.

Repeat the test after a change of latency mode, sample rate, FIR or interface. The newest result of each measurement is kept.

**Not measurable with cables:** the picture, and how long a receiver takes to decode a sound format. Use
**Calibrate → Lip Sync (iPhone)** for those ([LIP-SYNC.md](LIP-SYNC.md)).

## Safety

Every output of the 16i16 is switched off and read back before anything plays. If one does not obey, the test stops. A cable
step switches on the one socket it names. If the sound comes back far too loud, the test stops at once. Your settings come back at the end, also
after a crash or a power cut.

## If it does not work

| Message | What to do |
|---|---|
| The quiet test noise did not come back | Check the two sockets that the step names. Line input 5 is on the back. |
| The noise did not go round inside the 16i16 | Run **Maintain → Confidence Tests → Loop inside the 16i16** and send the log. |
| No test sound came from the center | The receiver must be on Straight and play the clip. Check the Center pre-out. |
| Hydra could not find out how many channels the 16i16 has | Restart Hydra Sound with the 16i16 connected. |

## For developers

`app/system/latency_loop.py` measures, in a process of its own; `latency_steps.py` has the offer, the cable steps and the result; `center_clip.py`
makes the clip. It runs as the confidence test `latency` and shares the muting and the cable steps with the 16i16 loop tests. Tests:
`test_latency_loop.py` with a simulated sound card in real time (`simcard.c`), and `test_latency_steps.py`.
