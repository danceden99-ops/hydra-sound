import logging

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
