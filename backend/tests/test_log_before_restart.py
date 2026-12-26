"""A log that is only in memory is put on disk before a reboot or shutdown."""

import logging
import subprocess
import time
from types import SimpleNamespace

import pytest
from app.main import app
from app.system import logger as log_mod
from app.system.logger import Rolling500FileHandler
from fastapi.testclient import TestClient


def _handler(tmp_path, persistent=False):
    handler = Rolling500FileHandler(tmp_path / "hydrasound.log", persistent=persistent)
    handler.emit(logging.LogRecord("t", logging.INFO, __file__, 1, "before the restart", None, None))
    return handler


def test_the_log_in_memory_is_saved_and_replaced(tmp_path):
    handler = _handler(tmp_path)
    assert handler.last_run_time() is None and list(tmp_path.iterdir()) == []
    path = handler.save_for_restart(["[camilladsp] last words"])
    assert path.read_text(encoding="utf-8") == "before the restart\n[camilladsp] last words\n"
    handler.clear()
    handler.save_for_restart()
    assert path.read_text(encoding="utf-8") == "" and [p.name for p in tmp_path.iterdir()] == ["hydrasound-last-run.log"]
    assert not handler.is_persistent() and time.time() - handler.last_run_time() < 60


def test_with_the_log_on_disk_only_that_file_is_brought_up_to_date(tmp_path):
    handler = _handler(tmp_path, persistent=True)
    assert handler.save_for_restart(["x"]) is None
    assert (tmp_path / "hydrasound.log").read_text(encoding="utf-8") == "before the restart\n" and handler.last_run_time() is None


def test_a_failed_save_keeps_the_older_file(tmp_path, monkeypatch):
    handler = _handler(tmp_path)
    path = handler.save_for_restart()
    monkeypatch.setattr(log_mod, "_to_disk", lambda _p: (_ for _ in ()).throw(OSError("no space left")))
    handler.clear()
    with pytest.raises(OSError):
        handler.save_for_restart()
    assert path.read_text(encoding="utf-8") == "before the restart\n"


@pytest.mark.parametrize(("answer", "stopping"), [("stopping\n", True), ("running\n", False), ("degraded\n", False)])
def test_a_reboot_from_anywhere_is_noticed(monkeypatch, answer, stopping):
    monkeypatch.setattr(log_mod.subprocess, "run", lambda *_a, **_k: SimpleNamespace(stdout=answer))
    assert log_mod.system_is_stopping() is stopping


def test_a_box_without_systemd(monkeypatch):
    def missing(*_a, **_k):
        raise FileNotFoundError("systemctl")

    monkeypatch.setattr(log_mod.subprocess, "run", missing)
    assert log_mod.system_is_stopping() is False


@pytest.fixture
def box(tmp_path, monkeypatch):
    """The app with a config folder of its own. Nothing is really rebooted."""
    ran = []
    real = subprocess.Popen
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, *a, **k: ran.append(cmd) if cmd[:1] == ["systemctl"] else real(cmd, *a, **k))
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    monkeypatch.setattr("app.main.system_is_stopping", lambda: False)
    app.state.powering_off = False
    yield SimpleNamespace(folder=tmp_path, ran=ran, file=tmp_path / "hydrasound-last-run.log")
    app.state.powering_off = False


def test_reboot_from_the_page_saves_the_log_first(box):
    with TestClient(app) as client:
        assert client.get("/api/system/logs/last-run").status_code == 404
        assert client.get("/api/system/logs").json()["last_run"] is None
        logging.getLogger("app.test").warning("just before the reboot")
        res = client.post("/api/system/power", json={"action": "reboot"}).json()
        assert res == {"ok": True, "action": "reboot", "log_saved": True}
        assert "just before the reboot" in box.file.read_text(encoding="utf-8") and box.ran == []  # saved before the command
        for _ in range(40):
            if box.ran:
                break
            time.sleep(0.05)
        assert box.ran == [["systemctl", "reboot"]]
        logging.getLogger("app.test").warning("last line while closing")
    assert "last line while closing" in box.file.read_text(encoding="utf-8")
    app.state.powering_off = False
    with TestClient(app) as client:  # after the restart
        assert client.get("/api/system/logs").json()["last_run"] and "last line while closing" in client.get("/api/system/logs/last-run").text


def test_a_full_card_does_not_stop_the_shutdown(box, monkeypatch):
    with TestClient(app) as client:
        monkeypatch.setattr(app.state.log_handler, "save_for_restart", lambda *_a: (_ for _ in ()).throw(OSError("no space left")))
        assert client.post("/api/system/power", json={"action": "shutdown"}).json()["log_saved"] is False
        time.sleep(0.8)
        assert box.ran == [["systemctl", "poweroff"]]


def test_an_app_restart_alone_writes_nothing(box):
    with TestClient(app) as client:
        client.get("/api/system/logs")
    assert not box.file.exists()


def test_a_reboot_over_ssh_saves_it_too(box, monkeypatch):
    monkeypatch.setattr("app.main.system_is_stopping", lambda: True)
    with TestClient(app):
        logging.getLogger("app.test").warning("before sudo reboot")
    assert "before sudo reboot" in box.file.read_text(encoding="utf-8")
