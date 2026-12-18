"""Tests for disabling Linux USB audio autosuspend."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.audio.hotplug import disable_usb_audio_autosuspend


class TestUSBAudioAutosuspend(unittest.TestCase):
    def test_disable_usb_audio_autosuspend_updates_usb_sysfs_and_usbcore(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            usbcore = root / "usbcore_autosuspend"
            usbcore.write_text("2\n", encoding="utf-8")

            # Simulated sysfs USB hierarchy: .../usb1/1-1/1-1:1.0 -> sound/card2/device
            usb_dev = root / "devices" / "platform" / "usb1" / "1-1"
            usb_iface = usb_dev / "1-1:1.0"
            (usb_dev / "power").mkdir(parents=True)
            (usb_iface / "power").mkdir(parents=True)
            (usb_dev / "power" / "control").write_text("auto\n", encoding="utf-8")
            (usb_iface / "power" / "control").write_text("auto\n", encoding="utf-8")

            sys_sound = root / "sys_sound"
            card2 = sys_sound / "card2"
            card2.mkdir(parents=True)
            (card2 / "device").symlink_to(usb_iface)

            updated = disable_usb_audio_autosuspend(
                card_idx=2,
                sys_sound_dir=sys_sound,
                usbcore_autosuspend_path=usbcore,
            )

            self.assertEqual(usbcore.read_text(encoding="utf-8").strip(), "-1")
            self.assertEqual((usb_dev / "power" / "control").read_text(encoding="utf-8").strip(), "on")
            self.assertEqual((usb_iface / "power" / "control").read_text(encoding="utf-8").strip(), "on")
            self.assertEqual(len(updated), 3)

            # Second run is a no-op
            self.assertEqual(
                disable_usb_audio_autosuspend(
                    card_idx=2,
                    sys_sound_dir=sys_sound,
                    usbcore_autosuspend_path=usbcore,
                ),
                [],
            )


if __name__ == "__main__":
    unittest.main()
