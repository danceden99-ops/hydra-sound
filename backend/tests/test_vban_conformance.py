"""VBAN protocol conformance and upstream-tracking tests.

The golden values below are a deliberately independent copy of the VBAN layout (from
https://github.com/quiniouben/vban, src/vban/vban.h). If the receiver's protocol code
drifts from them, these tests fail. Set VBAN_UPSTREAM_DIR to a checkout of the upstream
repo to also compare against its current header (the weekly CI workflow does this, which
is how a protocol change upstream gets noticed).
"""

from __future__ import annotations

import logging
import os
import re
import struct
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.audio import vban
from app.main import app
from app.system import monitor

GOLDEN_SR_LIST = [
    6000, 12000, 24000, 48000, 96000, 192000, 384000,
    8000, 16000, 32000, 64000, 128000, 256000, 512000,
    11025, 22050, 44100, 88200, 176400, 352800, 705600,
]  # fmt: skip


def test_constants_match_spec() -> None:
    assert list(vban.SR_LIST) == GOLDEN_SR_LIST
    assert vban.HEADER_SIZE == 28  # 4 magic + 4 format + 16 name + 4 counter
    assert vban.STREAM_NAME_SIZE == 16
    assert vban.MAX_PACKET_SIZE == 1464
    assert vban.DEFAULT_PORT == 6980


def test_golden_packet_decodes_exactly() -> None:
    """Hand-assembled bytes per the spec: every header field at its documented offset."""
    header = bytearray()
    header += b"VBAN"  # 0-3 magic
    header += bytes([0x03])  # 4: SR index 3 = 48000 Hz, sub-protocol 0 (audio)
    header += bytes([0x01])  # 5: samples per frame - 1  -> 2 frames
    header += bytes([0x01])  # 6: channels - 1           -> 2 channels
    header += bytes([0x01])  # 7: 16-bit integer, PCM codec
    header += b"Stream1".ljust(16, b"\x00")  # 8-23 name
    header += struct.pack("<I", 0x01020304)  # 24-27 frame counter, little endian
    samples = struct.pack("<hhhh", 1, -1, 32767, -32768)
    pkt = vban.parse_packet(bytes(header) + samples)
    assert pkt is not None
    assert (pkt.sample_rate, pkt.frames, pkt.channels) == (48000, 2, 2)
    assert pkt.stream_name == "Stream1" and pkt.counter == 0x01020304
    assert pkt.payload == samples
    assert pkt.player_format == (48000, 2, "S16_LE")


def test_sample_formats_match_spec() -> None:
    """format_bit & 7 selects the sample format; payload size must equal frames*ch*width."""
    widths = {0: 1, 1: 2, 2: 3, 3: 4, 4: 4, 5: 8}
    alsa = {0: "S8", 1: "S16_LE", 2: "S24_3LE", 3: "S32_LE", 4: "S32_LE", 5: "S32_LE"}
    for fmt, width in widths.items():
        data = (
            b"VBAN" + bytes([3, 0, 1, fmt]) + b"x".ljust(16, b"\x00")
            + struct.pack("<I", 0) + b"\x00" * (2 * width)
        )  # fmt: skip
        pkt = vban.parse_packet(data)
        assert pkt is not None, fmt
        assert pkt.player_format[2] == alsa[fmt]
        assert vban.parse_packet(data + b"\x00") is None  # wrong payload size
    for unsupported in (6, 7):  # 12/10-bit packed integers
        data = b"VBAN" + bytes([3, 0, 1, unsupported]) + b"x".ljust(16, b"\x00") + b"\x00" * 12
        assert vban.parse_packet(data) is None


def test_every_sample_rate_index_decodes() -> None:
    for index, rate in enumerate(GOLDEN_SR_LIST):
        data = b"VBAN" + bytes([index, 0, 0, 1]) + b"x".ljust(16, b"\x00") + b"\x00" * 6
        pkt = vban.parse_packet(data)
        assert pkt is not None and pkt.sample_rate == rate


@pytest.mark.skipif(
    not os.environ.get("VBAN_UPSTREAM_DIR"),
    reason="set VBAN_UPSTREAM_DIR to an upstream quiniouben/vban checkout",
)
def test_matches_current_upstream_header() -> None:
    header = Path(os.environ["VBAN_UPSTREAM_DIR"]) / "src" / "vban" / "vban.h"
    text = header.read_text(encoding="utf-8", errors="replace")

    def define(name: str) -> str:
        m = re.search(rf"#define\s+{name}\s+(.+)", text)
        assert m, f"{name} missing from upstream vban.h"
        return m.group(1)

    assert define("VBAN_HEADER_SIZE").strip() == "(4 + 4 + 16 + 4)" and vban.HEADER_SIZE == 28
    assert int(define("VBAN_STREAM_NAME_SIZE")) == vban.STREAM_NAME_SIZE
    assert int(define("VBAN_PROTOCOL_MAX_SIZE").split("/*")[0]) == vban.MAX_PACKET_SIZE
    assert define("VBAN_HEADER_FOURC").strip().strip("'") == "NABV"  # 'VBAN' little endian

    sr_block = re.search(r"VBanSRList\[[^\]]*\]\s*=\s*\{(.*?)\}", text, re.DOTALL)
    assert sr_block, "VBanSRList missing from upstream vban.h"
    upstream_sr = [int(x) for x in re.findall(r"\d+", sr_block.group(1))]
    assert upstream_sr == list(vban.SR_LIST)

    fmt_block = re.search(r"enum VBanBitResolution\s*\{(.*?)\}", text, re.DOTALL)
    names = re.findall(r"VBAN_BITFMT_(\w+)", fmt_block.group(1))
    assert names[:6] == ["8_INT", "16_INT", "24_INT", "32_INT", "32_FLOAT", "64_FLOAT"]
    size_block = re.search(r"VBanBitResolutionSize\[[^\]]*\]\s*=\s*\{(.*?)\}", text, re.DOTALL)
    assert [int(x) for x in re.findall(r"\d+", size_block.group(1))][:6] == [1, 2, 3, 4, 4, 8]


# ------------------------------------------------------- upstream tracking


def test_version_comparison() -> None:
    assert monitor.version_tuple("v2.10.1") == (2, 10, 1)
    assert monitor.version_tuple("2.2") == (2, 2)
    assert monitor.version_tuple("nightly") is None
    assert monitor.is_newer_version("v2.10.0", "v2.9.9")  # numeric, not string, compare
    assert monitor.is_newer_version("v3.0.0", vban.REVIEWED_UPSTREAM_VERSION)
    assert not monitor.is_newer_version("v2.2.0", "v2.2.0")
    assert not monitor.is_newer_version("v2.1.0", "v2.2.0")
    assert not monitor.is_newer_version(None, "v2.2.0")
    assert not monitor.is_newer_version("garbage", "v2.2.0")


@pytest.fixture(autouse=True)
def _clean_upstream_state():
    monitor._upstream_cache.clear()
    monitor._upstream_warned.clear()
    yield
    monitor._upstream_cache.clear()
    monitor._upstream_warned.clear()


@pytest.mark.asyncio
async def test_status_flags_newer_release_once_and_caches(monkeypatch, caplog) -> None:
    calls = []

    async def fake_latest(repo: str):
        calls.append(repo)
        return "v2.3.0"

    monkeypatch.setattr(monitor, "check_github_latest_tag", fake_latest)
    with caplog.at_level(logging.WARNING, logger=monitor.logger.name):
        first = await monitor.get_upstream_review_status("quiniouben/vban", "v2.2.0")
        second = await monitor.get_upstream_review_status("quiniouben/vban", "v2.2.0")
        forced = await monitor.get_upstream_review_status("quiniouben/vban", "v2.2.0", force=True)
    assert first == second == forced
    assert first["newer_available"] is True and first["latest_version"] == "v2.3.0"
    assert len(calls) == 2  # second call served from cache, forced call re-queried
    warnings = [r for r in caplog.records if "newer release" in r.getMessage()]
    assert len(warnings) == 1  # one log alert per new upstream version


@pytest.mark.asyncio
async def test_status_up_to_date_and_lookup_failure(monkeypatch) -> None:
    async def same(repo: str):
        return "v2.2.0"

    monkeypatch.setattr(monitor, "check_github_latest_tag", same)
    ok = await monitor.get_upstream_review_status("a/b", "v2.2.0")
    assert ok["newer_available"] is False and ok["checked"] is True

    async def down(repo: str):
        return None

    monkeypatch.setattr(monitor, "check_github_latest_tag", down)
    fail = await monitor.get_upstream_review_status("c/d", "v2.2.0")
    assert fail["checked"] is False and fail["newer_available"] is False  # no false alarm


@pytest.mark.asyncio
async def test_tag_lookup_falls_back_to_tags_when_no_release(monkeypatch) -> None:
    class Resp:
        def __init__(self, code, data):
            self.status_code, self._data = code, data

        def json(self):
            return self._data

    class FakeClient:
        def __init__(self, *a, **k): ...
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False
        async def get(self, url, **kw):
            if url.endswith("/releases/latest"):
                return Resp(404, {})
            names = ["v2.1.0", "v2.10.0", "v2.2.0", "nightly", "latest"]
            return Resp(200, [{"name": n} for n in names])

    monkeypatch.setattr(monitor.httpx, "AsyncClient", FakeClient)
    assert await monitor.check_github_latest_tag("quiniouben/vban") == "v2.10.0"


@pytest.mark.asyncio
async def test_modules_list_has_info_only_vban_row(monkeypatch) -> None:
    async def newer(repo: str):
        return "v9.0.0"

    monkeypatch.setattr(monitor, "check_github_latest_tag", newer)
    monkeypatch.setattr(monitor, "check_github_latest_release", newer)
    monkeypatch.setattr(monitor, "_check_apt_package_versions", lambda pkg: (None, None))
    from app.renderers.vban import VBANRenderer

    rows = await monitor.check_all_module_updates({"vban": VBANRenderer()})
    row = next(r for r in rows if r["id"] == "vban")
    assert row["info_only"] is True and row["update_available"] is True
    assert row["latest_version"] == "v9.0.0" and row["update_script"] == ""
    assert vban.REVIEWED_UPSTREAM_VERSION in row["installed_version"]


def test_api_endpoint_reports_upstream_status(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HYDRA_CONFIG_PATH", str(tmp_path / "config.json"))

    async def newer(repo: str):
        return "v2.3.0"

    monkeypatch.setattr(monitor, "check_github_latest_tag", newer)
    with TestClient(app) as client:
        res = client.get("/api/modules/vban-upstream").json()
    assert res["newer_available"] is True
    assert res["reviewed_version"] == vban.REVIEWED_UPSTREAM_VERSION
    assert res["repo"] == "quiniouben/vban"
