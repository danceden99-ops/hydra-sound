"""The expert 16i16 panel: every control can be set, but a dangerous or possibly wrong change is asked about first."""

from __future__ import annotations

import logging
import subprocess
from types import SimpleNamespace

import pytest
from app.main import app
from app.output import scarlett
from fastapi.testclient import TestClient

SOURCES = ["Off", "PCM 1", "PCM 2", "Analogue 1"]


def _enum(value: str, items=SOURCES) -> str:
    rows = "".join(f"  ; Item #{i} '{x}'\n" for i, x in enumerate(items))
    return f"  ; type=ENUMERATED,access=rw----W-,values=1,items={len(items)}\n{rows}  : values={items.index(value)}\n"


UNIT = {  # as `amixer cget` of a 16i16 4th Gen says it
    "Analogue 1 Playback Enum": _enum("PCM 1"),
    "Main Group Output 3 Source Playback Enum": _enum("PCM 1", SOURCES[1:]),
    "ADAT 2 Playback Enum": _enum("Off"),
    "Analogue 1 Playback Volume": "  ; type=INTEGER,access=rw---RW-,values=1,min=-127,max=0,step=1\n  : values=-30\n  | dBminmax-min=-127.00dB,max=0.00dB\n",
    "Mix A Input 01 Playback Volume": "  ; type=INTEGER,access=rw---RW-,values=1,min=0,max=32613,step=1\n  : values=4096\n  | dBlinear-min=-99999.99dB,max=12.00dB\n",
    "Line In 1 Phantom Power Capture Switch": "  ; type=BOOLEAN,access=rw----W-,values=1\n  : values=off\n",
    "Line In 1 Gain Capture Volume": "  ; type=INTEGER,access=rw---RW-,values=1,min=0,max=70,step=1\n  : values=11\n",
    "Line 1 Mute Playback Switch": "  ; type=BOOLEAN,access=rw----W-,values=1\n  : values=on\n",
    "Clock Source Clock Source": _enum("Internal", ["Internal", "S/PDIF", "ADAT"]),
    "Digital I/O Mode Capture Enum": _enum("ADAT", ["RCA", "Optical", "ADAT"]),
    "Something New Switch": "  ; type=BOOLEAN,access=rw----W-,values=1\n  : values=off\n",
}


@pytest.fixture
def writes(monkeypatch):
    done = []

    def run(cmd, **_k):
        name = cmd[4].removeprefix("name='").removesuffix("'")
        if cmd[3] == "cget":
            return SimpleNamespace(returncode=0 if name in UNIT else 1, stdout=UNIT.get(name, ""), stderr="")
        done.append((name, cmd[-1]))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(scarlett, "subprocess", SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired))
    return done


@pytest.mark.parametrize(("name", "value", "says"), [
    ("Analogue 1 Playback Enum", "PCM 2", "what line output 1 plays, from 'PCM 1' to 'PCM 2'"),
    ("Main Group Output 3 Source Playback Enum", "Analogue 1", "what line output 3 plays"),
    ("ADAT 2 Playback Enum", "PCM 2", "what ADAT output 2 plays"),
    ("Analogue 1 Playback Volume", "-10", "20 dB louder at once"),
    ("Mix A Input 01 Playback Volume", "32613", "18 dB louder at once"),
    ("Line In 1 Phantom Power Capture Switch", "on", "48 V"),
    ("Clock Source Clock Source", "ADAT", "stops playing until it gets that signal"),
    ("Digital I/O Mode Capture Enum", "RCA", "ADAT or S/PDIF can stop"),
    ("Something New Switch", "on", "does not know what 'Something New Switch' does"),
    # possibly wrong
    ("No Such Control", "on", "does not know a control called 'No Such Control'"),
    ("Analogue 1 Playback Enum", "PCM 99", "not one of the choices"),
    ("Analogue 1 Playback Volume", "5", "outside the range"),
])  # fmt: skip
def test_a_risky_change_is_asked_about_and_logged(writes, caplog, name, value, says) -> None:
    with caplog.at_level(logging.INFO):
        with pytest.raises(scarlett.Doubt) as asked:
            scarlett.by_hand(1, name, value)
        assert says in str(asked.value) and writes == []
        assert scarlett.by_hand(1, name, value, confirmed=True)["ok"] and writes == [(name, value)]
    assert [r.levelno for r in caplog.records] == [logging.INFO, logging.WARNING, logging.INFO]
    assert "after a warning" in caplog.text


@pytest.mark.parametrize(("name", "value"), [
    ("Analogue 1 Playback Enum", "Off"),  # silent
    ("Analogue 1 Playback Enum", "PCM 1"),  # as it is
    ("Analogue 1 Playback Volume", "-40"),  # quieter
    ("Analogue 1 Playback Volume", "-25"),  # a little louder
    ("Line In 1 Gain Capture Volume", "40"),
    ("Line In 1 Phantom Power Capture Switch", "off"),
    ("Line 1 Mute Playback Switch", "off"),
])  # fmt: skip
def test_a_harmless_change_is_just_made(writes, name, value) -> None:
    assert scarlett.by_hand(1, name, value)["ok"] and writes == [(name, value)]


def test_the_panel_gets_the_question(writes, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))
    body = {"card": 1, "control": "Analogue 1 Playback Enum", "value": "PCM 2"}
    with TestClient(app) as c:
        writes.clear()
        first = c.post("/api/v2/focusrite/control", json=body)
        assert first.status_code == 409 and "bass to a tweeter" in first.json()["detail"] and ("Analogue 1 Playback Enum", "PCM 2") not in writes
        assert c.post("/api/v2/focusrite/control", json={**body, "confirmed": True}).status_code == 200
    assert ("Analogue 1 Playback Enum", "PCM 2") in writes


def test_a_strange_name_never_reaches_the_shell(writes) -> None:
    assert scarlett.set_control(1, "x'; rm -rf /", "on", reason="test")["ok"] is False
    assert scarlett.by_hand(1, "x'; rm -rf /", "on", confirmed=True)["ok"] is False and writes == []
