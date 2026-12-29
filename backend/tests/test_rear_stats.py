"""Hourly statistics of a rear box, with the counters of the user's ODROID-C2."""

import pytest
from app.system import rear_stats

ROW = """           CPU0       CPU1       CPU2       CPU3
 25: {usb}          0          0          0    GICv2  63 Level     c9100000.usb, dwc2_hsotg:usb1
 29:   {eth}          0          0          0    GICv2  40 Level     end0
IPI0:   123   45   67   89       Rescheduling interrupts
"""


@pytest.fixture
def odroid(tmp_path):
    def put(usb: int, eth: int, cpu0: str, worker: int, freq: int) -> None:
        (tmp_path / "interrupts").write_text(ROW.format(usb=usb, eth=eth))
        (tmp_path / "stat").write_text(f"cpu  1 2 3 4 5 6 7 0 0 0\ncpu0 {cpu0} 0 0 0\ncpu1 10 0 0 90 0 0 0 0 0 0\nintr 5\n")
        (tmp_path / "42").mkdir(exist_ok=True)
        (tmp_path / "42/stat").write_text(f"42 (kworker/0:1 x) S 1 1 1 0 -1 0 0 0 0 0 {worker} 0 0 0 20 0 1 0 5 0")
        (tmp_path / "stream0").write_text(f"Playback:\n  Status: Running\n    Momentary freq = {freq} Hz (0xc.0030)\n")

    put(3471228126, 65676129, "1688417 37974 481882 43917739 1877 4496473 1150619", 100, 96006)
    return tmp_path, put


def test_counters_and_the_busiest_program(odroid) -> None:
    proc, put = odroid
    stats = rear_stats.RearStats(proc)
    stats.sample(proc, now=0.0)
    put(3471380438, 65679155, "1688676 37974 481920 43918300 1877 4496572 1150656", 600, 95998)
    assert "kworker/0:1 x" in stats.busiest(set(), now=10.0) and stats.busiest({42}, now=10.0) == ""
    stats.sample(proc, now=10.0)
    text = stats.summary()[0]
    assert "USB interrupts 15231 per second, 100% of them on core 0, which spends 13.7% of its time on interrupts" in text
    assert "DAC asked for 95998 to 96006 Hz" in text


def test_one_line_an_hour(tmp_path, caplog) -> None:
    stats = rear_stats.RearStats(tmp_path)
    assert stats.summary() == []
    with caplog.at_level("INFO"):
        for i in range(361):
            stall = {"pauses": 1, "wait_ms": 24.0, "causes": {"woke": 1}, "spells": [2.5]} if i % 36 == 5 else {}
            stats.timing({"score_s": [10, 9, 9.5, 10], "dac_noise_ms": 3.5, "dac_refused": 2, **stall}, now=i * 10.0)
            stats.ptp(-17_000, 152_000, now=i * 10.0)
    lines = [r.getMessage() for r in caplog.records]
    assert len(lines) == 1
    assert "last 60 min: 60 min played; stalls 10 (10.0 per hour played), longest 24 ms, cause: woken late by the system 10" in lines[0]
    assert "within 0.25 ms 90.00%, 0.5 ms 95.00%, 1 ms 100.00% of the time; more than 0.5 ms off 10 time(s), longest 2.5 s" in lines[0]
    assert "PTP clock offset typically 17 us, at worst 17 us, path delay 152 us" in lines[0]


def test_the_header_covers_the_whole_run(tmp_path, monkeypatch, caplog) -> None:
    clock = iter(["2026-12-29 10:02", "2026-12-29 11:03", "2026-12-29 12:04"])
    monkeypatch.setattr(rear_stats.time, "strftime", lambda _f: next(clock))
    stats = rear_stats.RearStats(tmp_path)
    with caplog.at_level("INFO"):
        for i in range(541):  # an hour and a half
            stats.timing({"pauses": 1, "wait_ms": 40.0 if i == 5 else 24.0, "causes": {"own": 1}} if i % 90 == 5 else {}, now=i * 10.0)
    assert len(caplog.records) == 1 and "last 60 min: 60 min played; stalls 4 " in caplog.records[0].getMessage()
    assert stats.summary()[0].startswith("rear stats since 2026-12-29 10:02: 90 min played; stalls 6 (4.0 per hour played), longest 40 ms")


@pytest.mark.parametrize(
    ("text", "trouble"),
    [
        ("usb 1-1.1: USB disconnect, device number 20", True),
        ("usb 1-1.1: new high-speed USB device number 21 using dwc2", True),
        ("usb 1-1.1: reset high-speed USB device number 2 using xhci_hcd", True),
        ("usb 1-1.1: Product: SMSL USB AUDIO", False),
        ("end0: Link is Down, error", False),
    ],
)
def test_kernel_messages_about_usb(text, trouble) -> None:
    assert rear_stats.is_usb_trouble(text) is trouble
