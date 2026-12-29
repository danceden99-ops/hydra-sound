"""The 16i16 as a test instrument: speaker outputs off, proven off, and everything back afterwards."""

from __future__ import annotations

from types import SimpleNamespace

import dsp_systems as systems
import loop_sim
import pytest
from app.audio import interfaces
from app.system import loop_unit as lu


@pytest.fixture
def card(tmp_path, monkeypatch) -> loop_sim.Card:
    return loop_sim.Card(monkeypatch, tmp_path)


ALL = [f"Analogue {n}" for n in range(1, 9)] + ["S/PDIF 1", "S/PDIF 2"] + [f"ADAT {n}" for n in range(1, 9)]


def _playing(card) -> set[str]:
    """Outputs whose source is something that Hydra plays or an input."""
    quiet = f"PCM {lu.quiet_channel(lu.find(card.cfg))}"
    return {p for p in ALL if card.output(p) not in ("Off", quiet)}


def test_every_output_is_off_and_comes_back(card, tmp_path) -> None:
    card.cfg = systems.two_16i16(tmp_path)
    before = dict(card.now)
    guard = lu.Guard(lu.find(card.cfg), tmp_path)
    guard.silence()
    assert _playing(card) == set()
    assert all(card.now[f"Line {n} Mute Playback Switch"] == "on" for n in range(1, 9))
    guard.record()
    assert [card.now[f"PCM {n} Capture Enum"] for n in (1, 14)] == ["PCM 1", "PCM 14"]
    guard.silence()  # a second time must not save the test state
    assert guard.restore() == [] and card.now == before and not (tmp_path / lu.RESTORE).exists()


@pytest.mark.parametrize(("port", "open_"), [("Analogue 1", {"Analogue 1"}), ("Analogue 4", {"Analogue 4"}), ("S/PDIF 1", {"S/PDIF 1", "S/PDIF 2"}), ("S/PDIF 2", {"S/PDIF 1", "S/PDIF 2"})])
def test_only_the_named_socket_is_switched_on(card, tmp_path, port, open_) -> None:
    card.cfg = systems.two_16i16(tmp_path)
    unit = lu.find(card.cfg)
    guard = lu.Guard(unit, tmp_path)
    guard.silence()
    for s in unit.sockets:  # one after the other, as a run does
        if s.kind != "adat":
            guard.open_only(s)
    guard.open_only(next(s for s in unit.sockets if s.port == port))
    assert _playing(card) == open_
    if port == "S/PDIF 2":
        assert (card.output("S/PDIF 1"), card.output("S/PDIF 2")) == ("PCM 9", "PCM 10")


@pytest.mark.parametrize("stuck", ["Analogue 3 Playback Enum", "Line 2 Mute Playback Switch", "Main Group Output 1 Source Playback Enum", "ADAT 2 Playback Enum"])
def test_nothing_plays_when_an_output_cannot_be_switched_off(card, tmp_path, stuck) -> None:
    before = dict(card.now)
    card.stuck = {stuck}
    guard = lu.Guard(lu.find(systems.two_16i16(tmp_path)), tmp_path)
    with pytest.raises(lu.Unsafe, match="Nothing was played"):
        guard.silence()
    assert guard.restore() == [] and card.now == before


def test_after_a_crash_the_file_brings_everything_back(card, tmp_path) -> None:
    before = dict(card.now)
    unit = lu.find(systems.two_16i16(tmp_path))
    guard = lu.Guard(unit, tmp_path)
    guard.silence()
    guard.record({14: "Analogue 5"})
    guard.open_only(unit.sockets[2])
    del guard
    lu.Guard(unit, tmp_path).silence()  # another run before the recovery keeps the first file
    assert lu.put_back(4, tmp_path / lu.RESTORE) == [] and card.now == before
    assert lu.put_back(4, tmp_path / lu.RESTORE) == []


def test_what_does_not_come_back_is_named_and_the_file_stays(card, tmp_path) -> None:
    guard = lu.Guard(lu.find(systems.two_16i16(tmp_path)), tmp_path)
    guard.silence()
    card.stuck = {"Analogue 3 Playback Enum"}
    assert guard.restore() == ["Analogue 3 Playback Enum"] and guard.file.exists()
    card.stuck = set()
    assert guard.restore() == [] and not guard.file.exists()
    guard.file.write_text("{")
    assert "cannot be read" in guard.restore()[0]


def test_an_interface_that_hydra_does_not_play_through_is_only_borrowed(card, tmp_path) -> None:
    """As today: the SMSL DAC plays, the 16i16 is connected for tests."""
    cfg = systems.two_16i16(tmp_path)
    cfg.multichannel.device_id = "hw:7,0"
    unit = lu.find(cfg)
    assert not unit.own and not unit.cfg.dba.enabled and [s.port for s in unit.sockets] == ["Analogue 1", "Analogue 2"]
    names = lu.muted_names(unit)
    assert names[0].startswith("Line output 1 (back)") and "does not use" in names[-1]


def test_cables(card, tmp_path, monkeypatch) -> None:
    unit = lu.find(systems.two_16i16(tmp_path))
    spdif = next(s for s in unit.sockets if s.kind == "spdif")
    assert "RCA" in lu.cable(spdif, "")["kind"]
    phones = lu.Socket("Analogue 6", lu.socket_label("Analogue 6"), 6, "Subs right", "analog")
    c = lu.cable(phones, "Analogue 5")
    assert (c["from"], c["to"]) == ("Headphone output 1 (front)", "Line input 5 (back)") and "TRS" in c["note"] and lu.turned(phones)
    assert "knob" in lu.cable(unit.sockets[0], "Analogue 5") and "knob" not in lu.cable(unit.sockets[2], "Analogue 5")
    line = unit.cfg.renderers.usb_input
    line.enabled, line.device_id, line.input_port = True, "hw:4,0", "line_5_6"
    monkeypatch.setattr(interfaces, "input_jack", lambda *_a: SimpleNamespace(ports=("Analogue 5", "Analogue 6")))
    assert lu.spare_inputs(unit)[0] == "Analogue 3"


def test_reasons(card, tmp_path, monkeypatch) -> None:
    from app.audio import equipment

    card.now.clear()
    assert "FCP" in lu.find(systems.plain())
    monkeypatch.setattr(equipment, "find_card", lambda *_a: None)
    assert "No Scarlett" in lu.find(systems.plain())
