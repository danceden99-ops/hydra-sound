"""Choosing another DAC must survive a restart (card numbers move, names and serials do not)."""

from pathlib import Path

import pytest
from app.api import web_sound
from app.audio import alsa, hotplug
from app.config import HydraConfig
from fastapi.testclient import TestClient

SMSL, GEN = "SMSL USB AUDIO", "Scarlett 16i16 4th Gen"


def _card(number: int, name: str) -> alsa.AudioDevice:
    return alsa.AudioDevice(f"hw:{number},0", number, 0, name, name, "usb", [])


def _plug(monkeypatch, *cards):
    """cards: (number, card name, long name, serial)."""
    devices = [_card(n, long) for n, _, long, _ in cards]
    ids = {str(n): (short, serial) for n, short, _, serial in cards}
    for module in (alsa, hotplug, web_sound):
        monkeypatch.setattr(module, "list_audio_devices", lambda: devices, raising=False)
    monkeypatch.setattr(hotplug, "get_usb_device_identity", lambda c: ids.get(str(c), ("", "")))
    monkeypatch.setattr(alsa, "get_usb_device_identity", lambda c: ids.get(str(c), ("", "")))
    monkeypatch.setattr(alsa, "resolve_card_id", lambda c: ids.get(str(c), (str(c), ""))[0])


def _on_smsl() -> HydraConfig:
    cfg = HydraConfig()
    cfg.audio.device_id, cfg.audio.device_name = "hw:1,0", SMSL
    cfg.audio.alsa_card_id, cfg.audio.usb_serial = "AUDIO", "xhci-hcd.0"  # as stored by older versions
    return cfg


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("HYDRA_CONFIG", str(tmp_path / "config.json"))
    monkeypatch.setattr(web_sound, "set_up_if_new", lambda *a: None)
    from app.main import app

    with TestClient(app) as c:
        app.state.config_store.save(_on_smsl())
        yield c, app.state.config_store


def test_a_newly_chosen_dac_is_still_chosen_after_a_restart(client, monkeypatch, caplog):
    caplog.set_level("INFO")
    c, store = client
    _plug(monkeypatch, (1, "Gen", GEN, "G1"), (2, "AUDIO", SMSL, ""))
    body = store.get().audio.model_dump() | {"device_id": "hw:1,0", "device_name": GEN}  # old identity sent along
    assert c.put("/api/config/audio", json=body).status_code == 200
    cfg = store.get()
    assert (cfg.audio.alsa_card_id, cfg.audio.usb_serial) == ("Gen", "G1")

    _plug(monkeypatch, (1, "AUDIO", SMSL, ""), (2, "Gen", GEN, "G1"))  # numbers swap at the restart
    hotplug.reconcile_audio_device_identity(cfg)
    assert (cfg.audio.device_id, cfg.audio.device_name) == ("hw:2,0", GEN)
    assert f"Output changed from {SMSL}" in caplog.text and f"Output in use: {GEN} (hw:2,0" in caplog.text


def test_a_choice_from_an_out_of_date_list_is_refused(client, monkeypatch):
    c, store = client
    _plug(monkeypatch, (1, "AUDIO", SMSL, ""), (2, "Gen", GEN, "G1"))
    body = store.get().audio.model_dump() | {"device_id": "hw:1,0", "device_name": GEN}
    reply = c.put("/api/config/audio", json=body)
    assert reply.status_code == 409 and "Scan devices" in reply.json()["detail"]
    assert store.get().audio.device_name == SMSL


def test_a_dac_that_is_off_keeps_its_identity(monkeypatch, caplog):
    cfg = _on_smsl()
    cfg.audio.usb_serial = ""
    _plug(monkeypatch, (1, "Gen", GEN, "G1"))  # the SMSL is off and the 16i16 has taken its number
    hotplug.reconcile_audio_device_identity(cfg)
    assert (cfg.audio.alsa_card_id, cfg.audio.usb_serial) == ("AUDIO", "")
    assert "Chosen output is not there" in caplog.text and f"belongs to {GEN}" in caplog.text


def test_the_usb_controllers_name_is_not_a_dacs_serial(tmp_path, monkeypatch):
    usb = tmp_path / "xhci-hcd.0" / "usb1"
    interface = usb / "1-1" / "1-1:1.0"
    interface.mkdir(parents=True)
    (usb / "serial").write_text("xhci-hcd.0\n")
    monkeypatch.setattr(alsa, "resolve_card_id", lambda c: "AUDIO")
    monkeypatch.setattr(alsa, "Path", lambda p: interface if str(p).startswith("/sys/class") else Path(p))
    assert alsa.get_usb_device_identity(1) == ("AUDIO", "")
    (usb / "1-1" / "serial").write_text("REAL123\n")
    assert alsa.get_usb_device_identity(1) == ("AUDIO", "REAL123")
