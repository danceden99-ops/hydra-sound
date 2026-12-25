Audit the Hydra Sound code. This is a read-only audit: don't change, commit
or push anything until I approve.

Read first: HANDOFF.md, SESSION.md, claude/current-setup.md,
claude/system-plan.md, claude/todo.md and docs/TWO-16I16.md. Audit the working
copy on my PC, which includes any uncommitted changes.

1. Max volume safety, in every mode, build profile and node role. Trace every
   way volume can change (web, IR, network remote, Home Assistant, streaming
   apps, cluster sync, profile switch, config restore or import) and confirm
   none can exceed the limit.
2. Transitions: boot, restart, crash, power cut, USB replug, source takeover,
   line input on/off, sample rate change, DSP reload, app update. Look for
   loud bursts, pops, or outputs coming up unmuted.
3. Gain structure: mute, clipping and level at every stage, including EQ/FIR
   headroom, crossover, mono sum, LFE, resampling and dither. Dither only
   once, at the final output.
4. Paths that bypass CamillaDSP or the volume control: bit-perfect bypass,
   test tones, calibration, confidence tests, interface internal mixers, and
   the equipment-room 16i16, which has no volume control of its own.
5. Speaker protection: tweeters never get full range, the passive subs always
   have their low cut, and a failed or partial config stays silent.
6. Bit-perfect: list every source and mode, say whether it is bit-perfect,
   and name what breaks it. Check that the UI says the same.
7. Quality with DSP on: processing resolution, output bit depth, resampler
   choice, needless conversions, sample rate matching across ADAT and AES67.
8. Timing: delay alignment between mains, SVS, HSU and rear sub in both
   music and movie mode, and clock drift between boxes.
9. Failures: unplugged device, lost network or ADAT clock, follower offline,
   corrupt config. Each should end quiet and be reported.
10. Who on the home network can change volume or settings without a password.

Prove findings where you can: run the generated CamillaDSP configs with test
signals and measure peak level and bit accuracy. Don't rely on reading the
code or on existing tests passing.

Report findings ranked by risk (speaker or hearing damage first), each with
file and line, how it happens, evidence, and a proposed fix. Mark each as
proven, likely or needs hardware. List what you checked and found OK, and
what you could not check.
