"""Timing log of the DBA rear node: how late the audio really leaves its DAC.

One ``RearTimingMonitor`` lives as long as one stream. It only reads counters and
/proc/asound; it never touches the audio.

delay = (now - RTP timestamp of the next frame to hand to the player)
        + (frames handed to the player - frames the DAC has played)
"""

from __future__ import annotations

import json
import logging
import threading
import time

from app.system.dac_status import read_dac_status

logger = logging.getLogger(__name__)

SAMPLE_EVERY_S = 1.0
REPORT_EVERY_S = 10.0
CHANGE_MS = 2.0
CHANGE_MIN_GAP_S = 5.0
DSP_CHECK_AFTER_S = 4.0


def _rtp_age_ms(rtp_timestamp: int, rate: int, now_ns: int) -> float:
    now_rtp = ((now_ns * rate) // 1_000_000_000) & 0xFFFFFFFF
    diff = (now_rtp - rtp_timestamp) & 0xFFFFFFFF
    if diff >= 0x80000000:
        diff -= 0x100000000
    return diff * 1000.0 / rate


class RearTimingMonitor:
    def __init__(self, tag: str, rate: int, device_id: str, dsp_delay_ms: float, check_dsp=None) -> None:
        self.tag = tag
        self.rate = rate
        self.device_id = device_id
        self.dsp_delay_ms = dsp_delay_ms
        self._check_dsp = check_dsp
        self.opened = time.monotonic()
        self._next_sample = 0.0
        self._next_report = 0.0
        self._last_report = 0.0
        self._last_total: float | None = None
        self.last_text = ""  # the last measured delay, for the Leader and the downloaded log
        self._trigger = ""
        self._restarts = 0
        self._ages = [0, 0.0, 0.0, 0.0]  # count, sum, min, max of packet age on arrival
        self._said_unreadable = False

    def on_packet(self, rtp_timestamp: int) -> None:
        age = _rtp_age_ms(rtp_timestamp, self.rate, time.clock_gettime_ns(time.CLOCK_REALTIME))
        a = self._ages
        a[2] = age if not a[0] else min(a[2], age)
        a[3] = age if not a[0] else max(a[3], age)
        a[0] += 1
        a[1] += age

    def _take_packet_ages(self) -> str:
        n, total, lo, hi = self._ages
        self._ages = [0, 0.0, 0.0, 0.0]
        if not n:
            return "no packets"
        return f"packets arrive {lo:.0f}/{total / n:.0f}/{hi:.0f} ms (min/avg/max) after their timestamp"

    def tick(self, now: float, session, rollup) -> None:
        if now < self._next_sample:
            return
        # Look often until the DAC has started (start-up time), then once a second.
        self._next_sample = now + (SAMPLE_EVERY_S if self._trigger else 0.1)
        if self._check_dsp is not None and now - self.opened >= DSP_CHECK_AFTER_S:
            check, self._check_dsp = self._check_dsp, None
            threading.Thread(target=check, daemon=True, name="rear-dsp-check").start()
        st = read_dac_status(self.device_id)
        if st is None:
            if not self._said_unreadable and now - self.opened > 5.0:
                self._said_unreadable = True
                logger.info(
                    "[%s] rear timing: DAC position of %s cannot be read, so the delay is not measured (%s)",
                    self.tag, self.device_id, self._take_packet_ages(),
                )
            return
        if not st.running:
            return
        if not self._trigger:
            self._trigger = st.trigger_time
            logger.info(
                "[%s] rear timing: DAC running %.0f ms or less after the player was opened "
                "(rate %d Hz, period %d, buffer %d frames)",
                self.tag, (now - self.opened) * 1000, st.rate, st.period_size, st.buffer_size,
            )
        elif st.trigger_time != self._trigger:
            self._trigger = st.trigger_time
            self._restarts += 1
            rollup.add("DAC restart", 0.0)
        next_ts, handed, buffered, starving = session.timing_snapshot()
        if next_ts is None or starving:
            return
        dac_ms = (st.appl_ptr - st.hw_ptr) * 1000.0 / self.rate
        if self._restarts or (st.rate and st.rate != self.rate):
            total = None
        else:
            age = _rtp_age_ms(next_ts, self.rate, time.clock_gettime_ns(time.CLOCK_REALTIME))
            total = age + (handed - st.hw_ptr) * 1000.0 / self.rate
        changed = (
            total is not None
            and self._last_total is not None
            and abs(total - self._last_total) > CHANGE_MS
            and now - self._last_report >= CHANGE_MIN_GAP_S
        )
        if not changed and now < self._next_report:
            return
        self._next_report = now + REPORT_EVERY_S
        self._last_report = now
        if total is None:
            self.last_text = ""
            why = "the DAC was restarted" if self._restarts else f"the DAC runs at {st.rate} Hz, not {self.rate} Hz"
            logger.info(
                "[%s] rear timing: delay not measurable (%s); DAC buffer %.1f ms; %s",
                self.tag, why, dac_ms, self._take_packet_ages(),
            )
            return
        was = f" (was {self._last_total:.1f})" if changed else ""
        self._last_total = total
        self.last_text = (
            f"rear audio leaves its DAC {total:.1f} ms after the Master's timestamp, "
            f"plus the {self.dsp_delay_ms:.2f} ms DBA delay"
        )
        buffer_ms = buffered * 1000.0 / self.rate
        logger.info(
            "[%s] rear timing: audio leaves this DAC %.1f ms%s after the Master's timestamp "
            "(receive buffer %.1f, DAC buffer %.1f), plus the %.2f ms DBA delay setting; %s. "
            "To compare with the front speakers add the Master's 'tee timing' figure",
            self.tag, total, was, buffer_ms, dac_ms, self.dsp_delay_ms, self._take_packet_ages(),
        )


def check_running_rear_dsp(cfg) -> None:
    """Log whether the running rear CamillaDSP has the saved settings."""
    try:
        from app.audio import camilladsp as cd
        from app.audio.dba_pipeline import rear_dsp_differences
        from websockets.sync.client import connect

        saved = cd.build_camilladsp_config(cfg.audio, cfg.volume, use_alsa_cdsp=True)
        with connect(f"ws://127.0.0.1:{cd.CAMILLA_WS_PORT}", open_timeout=1.0, close_timeout=0.5) as ws:
            ws.send(json.dumps("GetConfigJson"))
            running = json.loads(json.loads(ws.recv(timeout=3.0))["GetConfigJson"]["value"])
        diffs = rear_dsp_differences(saved, running)
        if diffs:
            logger.warning("DBA rear MISMATCH: the running DSP is not using the saved settings: %s", "; ".join(diffs[:8]))
        else:
            d = cfg.dba
            logger.info(
                "DBA rear: running DSP matches the saved settings (delay %.2f ms, trim %+.1f dB, polarity %s)",
                d.rear_delay_ms, d.absorption_trim_db, "inverted" if d.polarity_inverted else "normal",
            )
    except Exception as exc:  # a logging aid must never disturb playback
        logger.debug("rear DSP check unavailable: %s", exc)
