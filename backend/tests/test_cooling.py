"""Temperature and fan lines in the log."""

import pytest
from app.system import cooling


@pytest.fixture
def pi5(tmp_path):
    def put(path: str, text: str) -> None:
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text + "\n")

    put("class/hwmon/hwmon0/name", "cpu_thermal")
    put("class/hwmon/hwmon1/name", "rp1_adc")
    put("class/hwmon/hwmon1/temp1_input", "51200")
    put("class/hwmon/hwmon2/name", "pwmfan")
    put("class/hwmon/hwmon2/fan1_input", "2950")
    put("class/hwmon/hwmon2/pwm1", "75")
    put("class/thermal/cooling_device0/type", "pwm-fan")
    put("class/thermal/cooling_device0/cur_state", "1")
    put("class/thermal/cooling_device0/max_state", "4")
    put("devices/system/cpu/cpu0/cpufreq/scaling_cur_freq", "1500000")
    return tmp_path


def test_a_line_every_five_minutes_and_a_summary(pi5, caplog) -> None:
    log = cooling.CoolingLog(pi5)
    assert log.summary() == []
    with caplog.at_level("INFO"):
        for i in range(301):
            log.sample(50.0 + (i >= 150) * 12, 10.0, True, now=1000.0 + i * 2)
    lines = [r.getMessage() for r in caplog.records]
    assert len(lines) == 2
    assert "last 5 min" in lines[0] and "CPU 50.1 (50.0 to 62.0) C" in lines[0]
    assert "fan 2950 (2950 to 2950) rpm, power 29 (29 to 29)%" in lines[0]
    assert "RP1 chip 51.2" in lines[0] and "clock 1500" in lines[0]
    assert "music playing 100%" in lines[0] and "fan level now 1 of 4" in lines[0]
    head = log.summary()
    assert "CPU 56.0 (50.0 to 62.0) C" in head[0]
    assert "60 C or more for 5 min, 70 C or more for 0 min" in head[1]


def test_a_board_without_a_fan_reading(tmp_path) -> None:
    log = cooling.CoolingLog(tmp_path)
    log.sample(42.0, None, False, now=0.0)
    log.sample(None, None, False, now=2.0)
    assert "no fan reading" in log.summary()[0] and "clock" not in log.summary()[0]


def test_a_stopped_fan_is_a_reading(pi5) -> None:
    (pi5 / "class/hwmon/hwmon2/fan1_input").write_text("0\n")
    assert cooling.read_fan(pi5)["rpm"] == 0
