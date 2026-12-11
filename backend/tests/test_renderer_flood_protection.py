"""A renderer that spams the same error must not flood Hydra's log or loop forever."""

import logging
from unittest.mock import MagicMock

from app.renderers.dlna import DLNARenderer

FLOOD = (
    "ERROR [2026-12-11 21:51:57.865044 | gstreamer] alsasink0: Error: Error outputting "
    "to audio device. The device has been disconnected."
)


def test_repeated_lines_are_logged_a_few_times_then_summarised(caplog):
    r = DLNARenderer()
    with caplog.at_level(logging.WARNING, logger="app.renderers.base"):
        allowed = [r._allow_repeat(FLOOD.replace("865044", f"{i:06d}")) for i in range(500)]
        r._flush_repeats()
    assert allowed.count(True) == r.REPEAT_FREE
    assert any("repeated 497 more times" in m for m in caplog.messages)


def test_different_messages_are_not_suppressed():
    r = DLNARenderer()
    assert r._allow_repeat("alpha") and r._allow_repeat("beta") and r._allow_repeat("alpha")


def test_burst_of_disconnects_restarts_renderer_once():
    r = DLNARenderer()
    proc = MagicMock()
    r._proc = proc
    assert r._is_output_failure(FLOOD)
    for _ in range(500):
        r._note_output_failure(proc)
    assert proc.terminate.call_count == 500 // r.FAILURE_BURST


def test_few_disconnects_do_not_restart():
    r = DLNARenderer()
    proc = MagicMock()
    r._proc = proc
    for _ in range(r.FAILURE_BURST - 1):
        r._note_output_failure(proc)
    proc.terminate.assert_not_called()


def test_unrelated_line_is_not_an_output_failure():
    assert not DLNARenderer()._is_output_failure("INFO [x | transport] TransportState: PLAYING")
