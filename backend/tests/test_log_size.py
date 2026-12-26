"""The in-memory log: longer on boards with RAM to spare, unchanged on a 1 GB board."""

import logging

from app.system.logger import (
    LARGE_LOG,
    SMALL_LOG,
    Rolling500FileHandler,
    log_limits,
    total_ram_bytes,
)

MIB = 1024**2


def _record(text):
    return logging.LogRecord("t", logging.INFO, __file__, 1, text, None, None)


def test_a_1_gb_board_keeps_2000_lines_in_1_mib():
    assert log_limits(906 * MIB) == SMALL_LOG == (2000, MIB)  # a 1 GB Pi as Linux reports it
    assert log_limits(None) == SMALL_LOG


def test_bigger_boards_keep_more():
    for ram in (1850 * MIB, 3795 * MIB, 8000 * MIB):  # ODROID-C2, Pi 4 4 GB, Pi 5 8 GB
        assert log_limits(ram) == LARGE_LOG == (10000, 4 * MIB)


def test_ram_is_read_from_meminfo(tmp_path):
    info = tmp_path / "meminfo"
    info.write_text("MemTotal:         927744 kB\nMemFree: 1 kB\n", encoding="utf-8")
    assert total_ram_bytes(info) == 927744 * 1024
    assert total_ram_bytes(tmp_path / "missing") is None


def test_both_limits_drop_the_oldest_lines(tmp_path):
    handler = Rolling500FileHandler(tmp_path / "a.log", max_entries=3, max_chars=100)
    for text in ("one", "two", "three", "four"):
        handler.emit(_record(text))
    assert handler.get_lines() == ["two", "three", "four"]
    handler.emit(_record("x" * 98))
    assert handler.get_lines() == ["x" * 98]
    handler.emit(_record("y" * 500))  # one line longer than the whole budget is still kept
    assert handler.get_lines() == ["y" * 500]
    handler.clear()
    handler.emit(_record("five"))
    assert handler.get_lines() == ["five"]


def test_a_saved_log_is_read_back_within_the_limits(tmp_path):
    path = tmp_path / "a.log"
    path.write_text("".join(f"line {i:03d}\n" for i in range(50)), encoding="utf-8")
    handler = Rolling500FileHandler(path, max_entries=10, max_chars=40, persistent=True)
    assert handler.get_lines() == [f"line {i:03d}" for i in range(45, 50)]
