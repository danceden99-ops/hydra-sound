"""Subwoofer tuning with a measurement microphone (web page Calibrate -> Subwoofer Tuning).

plan.py       which channel is which sub, and the test setup that can only reach the subs
rig.py        plays and records; stops at once when something is wrong
mic.py        the microphone input of the interface: 48 V, gain, calibration file, loudness
sweep.py      sweeps, impulse responses, and how good they are
optimizer.py  finds delays, levels, polarity and EQ cuts from the impulse responses
session.py    the steps on the page, holding and returning playback, apply and undo

The woofers and tweeters are never measured, changed or connected to a test signal.
"""
