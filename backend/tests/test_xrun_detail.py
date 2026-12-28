import logging
from datetime import datetime

import pytest
from app.renderers.base import child_log_level
from app.system import diagnostics


def test_a_counted_xrun_is_logged_with_its_context(tmp_path, caplog, monkeypatch):
    monkeypatch.setattr(diagnostics, "_last_drain_at", None)
    path = tmp_path / "camilladsp.log"
    path.write_text("2026-12-28 07:45:00.000000 INFO CamillaDSP version 4\n")
    watcher = diagnostics.CamillaLogWatcher(path)
    watcher.poll()  # skips what is already there
    with path.open("a") as fh:
        fh.write("2026-12-28 07:45:01.000000 INFO before\n")
        fh.write("2026-12-28 07:45:02.500000 WARN PB: Prepare playback after buffer underrun\n")
    diagnostics.XRUNS.reset()
    with caplog.at_level(logging.WARNING, logger=diagnostics.__name__):
        watcher.poll()
    assert diagnostics.XRUNS.snapshot()["by_source"] == {"camilladsp": 1}
    assert "running 2.50 s" in caplog.text
    assert "last drain: none seen" in caplog.text
    assert "INFO before" in caplog.text and "buffer underrun" in caplog.text
    diagnostics.XRUNS.reset()


@pytest.mark.parametrize(
    ("started", "drain", "underrun", "counted"),
    [
        # The real one of 2026-12-28: 900 s old, 0.17 s after the drain began.
        ("12:31:57.000000", "12:46:57.675000", "12:46:57.849613", 0),
        # A new CamillaDSP that underruns while starting up is still counted.
        ("12:46:57.500000", "12:46:57.675000", "12:46:57.900000", 1),
        # So is an underrun well after a drain, or one just before it.
        ("12:31:57.000000", "12:46:50.000000", "12:46:57.849613", 1),
        ("12:31:57.000000", "12:46:58.000000", "12:46:57.849613", 1),
    ],
)
def test_the_old_track_running_out_is_not_counted(tmp_path, monkeypatch, started, drain, underrun, counted):
    day = "2026-12-28"
    monkeypatch.setattr(diagnostics, "_last_drain_at", datetime.fromisoformat(f"{day} {drain}"))
    path = tmp_path / "camilladsp.log"
    path.write_text(f"{day} {started} INFO CamillaDSP version 4\n")
    watcher = diagnostics.CamillaLogWatcher(path)
    watcher.poll()
    with path.open("a") as fh:
        fh.write(f"{day} {underrun} WARN PB: wait underrun, trying to recover.\n")
    diagnostics.XRUNS.reset()
    watcher.poll()
    assert diagnostics.XRUNS.snapshot()["total"] == counted
    diagnostics.XRUNS.reset()


@pytest.mark.parametrize(
    ("line", "level"),
    [
        ("2026-12-28 09:41:08.217 INFO  pibuz::qconnect [QConnect] connecting", logging.INFO),
        ('time="2026-12-28T09:41:08Z" level=info msg="ready"', logging.INFO),
        ("2026-12-28 09:41:08.217 WARN  qbz_player::player [Audio] thin margin", logging.WARNING),
        ("2026-12-28 09:41:08.217 ERROR qbz_player::player INFO lost", logging.WARNING),
        ("CDSP Plugin ERROR: XRUN OCCURRED!", logging.WARNING),
        ("Something went wrong", logging.WARNING),
    ],
)
def test_a_players_information_lines_are_not_warnings(line, level):
    assert child_log_level(line) == level
