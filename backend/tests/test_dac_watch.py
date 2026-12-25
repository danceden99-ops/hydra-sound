import asyncio
import logging
import time
from pathlib import Path
from types import SimpleNamespace

from app.audio import dac_watch, hotplug
from app.config import HydraConfig

STREAM = """SMSL SMSL USB AUDIO at usb-xhci-1, high speed : USB Audio

Playback:
  Status: Running
    Interface = 1
    Altset = 2
    Momentary freq = 96000 Hz (0xc.0000)
  Interface 1
    Altset 1
    Format: S16_LE
    Channels: 2
  Interface 1
    Altset 2
    Format: S32_LE
    Channels: 2
"""


def _dirs(tmp_path: Path, monkeypatch, stream: str = STREAM):
    proc, sys_sound = tmp_path / "proc", tmp_path / "sys"
    (proc / "card2" / "pcm0p" / "sub0").mkdir(parents=True)
    (proc / "card2" / "usbid").write_text("152a:0000\n")
    (proc / "card2" / "id").write_text("AUDIO\n")
    (proc / "card2" / "stream0").write_text(stream)
    (proc / "card2" / "pcm0p" / "sub0" / "hw_params").write_text("format: S32_LE\nrate: 96000 (96000/1)\n")
    (tmp_path / "usbdev" / "1-1:1.0").mkdir(parents=True)
    (tmp_path / "usbdev" / "power").mkdir()
    (tmp_path / "usbdev" / "power" / "control").write_text("on\n")
    (sys_sound / "card2").mkdir(parents=True)
    (sys_sound / "card2" / "device").symlink_to(tmp_path / "usbdev" / "1-1:1.0")
    monkeypatch.setattr("app.system.dac_status.PROC_ASOUND", proc)
    return proc, sys_sound


def test_state_of_a_playing_dac(tmp_path: Path, monkeypatch) -> None:
    proc, sys_sound = _dirs(tmp_path, monkeypatch)
    info = dac_watch.state("hw:2,0", proc, sys_sound)
    assert dac_watch.describe(info) == (
        "AUDIO (152a:0000): playing S32_LE at 96000 Hz (USB altset 2); USB power control on"
    )
    assert not dac_watch.is_dsd(info)
    assert dac_watch.state("hw:7,0", proc, sys_sound) == {"present": False}
    assert dac_watch.state("hdmi:CARD=x,DEV=0", proc, sys_sound) is None


def test_changes_are_logged_once_and_dsd_is_an_error(tmp_path: Path, monkeypatch, caplog) -> None:
    proc, sys_sound = _dirs(tmp_path, monkeypatch, STREAM.replace("S32_LE", "DSD_U32_BE"))
    watch = dac_watch.Watch()
    with caplog.at_level(logging.INFO, logger="app.audio.dac_watch"):
        watch.look(dac_watch.state("hw:2,0", proc, sys_sound))
        watch.look(dac_watch.state("hw:2,0", proc, sys_sound))
        watch.look({"present": False})
    assert [r.levelname for r in caplog.records] == ["ERROR", "WARNING"]
    assert "DSD_U32_BE" in caplog.records[0].getMessage()
    assert caplog.records[1].getMessage() == "[dac] not connected"


def test_dac_off_at_startup_is_restored_after_a_pause(tmp_path: Path, monkeypatch) -> None:
    """The DAC is switched on after Hydra started: it is restored, and only after it had time to start."""
    events = [SimpleNamespace(action="add", sys_name="card2")]
    fake = SimpleNamespace(
        Context=lambda: None,
        Monitor=SimpleNamespace(
            from_netlink=lambda ctx: SimpleNamespace(
                filter_by=lambda **kw: None,
                poll=lambda timeout: events.pop() if events else time.sleep(0.01),
            )
        ),
    )
    monkeypatch.setitem(__import__("sys").modules, "pyudev", fake)
    monkeypatch.setattr(hotplug, "PROC_ASOUND", tmp_path)
    monkeypatch.setattr(hotplug, "USB_SETTLE_S", 0.3)
    monkeypatch.setattr(hotplug, "disable_usb_audio_autosuspend", lambda card: [])
    monkeypatch.setattr(hotplug, "find_device_by_identity", lambda **kw: "hw:2,0")
    cfg = HydraConfig()
    cfg.audio.device_id = "hw:2,0"
    restored: list[float] = []

    async def go() -> float:
        monitor = hotplug.USBHotplugMonitor()

        async def nothing(c) -> None:
            pass

        async def reconnect(c, device) -> None:
            restored.append(time.monotonic())

        start = time.monotonic()
        monitor.start(asyncio.get_running_loop(), lambda: cfg, nothing, reconnect)
        for _ in range(300):
            if restored:
                break
            await asyncio.sleep(0.01)
        monitor.stop()
        return start

    start = asyncio.run(go())
    assert restored and restored[0] - start >= 0.3
