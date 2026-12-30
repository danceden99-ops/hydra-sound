"""The script that picks the tests before a push must never pick too few for sound code."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("pick_tests", ROOT / "tools" / "pick_tests.py")
picker = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(picker)


def test_sound_shared_and_unknown_files_run_everything() -> None:
    for path in (
        "backend/app/output/engine.py",
        "backend/app/audio/camilladsp.py",
        "backend/app/config_sound.py",
        "backend/app/api/web_sound.py",
        "backend/app/api/web_backups.py",
        "backend/app/api/web_system.py",
        "backend/app/main.py",
        "backend/app/something_new.py",
        "backend/tests/conftest.py",
        "scripts/camilla_cdsp_config.sh",
        ".github/workflows/ci.yml",
        "tools/pick_tests.py",
    ):
        assert picker.pick([path])["group"] == "all", path
        assert picker.pick(["readme.md", path])["group"] == "all", path


def test_a_major_release_or_no_files_run_everything() -> None:
    assert picker.pick(["readme.md"], major=True)["group"] == "all"
    assert picker.pick([])["group"] == "all"


def test_a_quiet_change_runs_its_tests_and_the_safety_set() -> None:
    got = picker.pick(["backend/app/kiosk/status.py", "frontend/v2/app.js"])
    assert got["group"] == "targeted" and got["pages"]
    assert "test_kiosk.py" in got["tests"]
    assert set(picker.SAFETY_SET) <= set(got["tests"])
    assert not picker.pick(["docs/ARCHITECTURE.md"])["pages"]


def test_every_listed_file_exists() -> None:
    for name in picker.SAFETY_SET:
        assert (ROOT / "backend" / "tests" / name).is_file(), name
    for pattern in picker.NOT_SOUND:
        if "*" not in pattern:
            assert (ROOT / pattern).is_file(), pattern


def test_files_listed_as_quiet_send_no_sound_command() -> None:
    # the output checker may be read from anywhere; everything else in app.output sends sound
    sends = re.compile(r"app\.output(?!\s+import\s+watch)|app\.volume|volume_controller\.(?!hardware_error)|pipeline\.camilla")
    files = [p for pattern in picker.NOT_SOUND if pattern.startswith("backend/")
             for p in ROOT.glob(pattern.replace("/*", "/**/*.py"))]
    assert files
    for path in files:
        found = sends.search(path.read_text(encoding="utf-8"))
        assert not found, f"{path.relative_to(ROOT)} uses {found[0]}: take it off NOT_SOUND in tools/pick_tests.py"
