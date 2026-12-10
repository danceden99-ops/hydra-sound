"""Network speed & audio-streaming quality test.

Runs from the Hydra Sound host itself (so it measures the network path the
audio actually uses) against Cloudflare's public speed-test endpoints, with a
public file host as a fallback for download-only measurements.

Measures: idle latency, jitter, packet loss (failed probes), sustained
download/upload throughput and its stability, latency under load
(bufferbloat), and Wi-Fi link quality when available. Results are turned into
a plain-language verdict for glitch-free high-quality audio streaming.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import socket
import statistics
import subprocess
import time
from typing import Any, Dict, List, Optional

import httpx
import psutil

logger = logging.getLogger("hydrasound.speedtest")
logger.setLevel(logging.INFO)  # reach the file log (when enabled) regardless of root level

CF_BASE = "https://speed.cloudflare.com"
ALT_DOWNLOAD_URL = "https://proof.ovh.net/files/100Mb.dat"

IDLE_PROBES = 20
LOAD_SECONDS_DOWN = 8.0
LOAD_SECONDS_UP = 6.0
RAMP_UP_SECONDS = 1.5  # ignore TCP slow-start when computing sustained rates
SAMPLE_INTERVAL = 0.25

# Approximate steady bandwidth each audio source needs (Mbit/s).
AUDIO_PROFILES = [
    {"id": "spotify", "label": "Spotify (320 kbps)", "mbps": 0.4, "internet": True},
    {"id": "cd", "label": "CD quality lossless (16/44.1)", "mbps": 1.5, "internet": True},
    {"id": "hires96", "label": "Hi-Res 24-bit / 96 kHz", "mbps": 4.6, "internet": True},
    {"id": "hires192", "label": "Hi-Res 24-bit / 192 kHz (Qobuz max)", "mbps": 9.2, "internet": True},
]
HEADROOM = 4.0  # sustained throughput should be >= HEADROOM x the stream rate

_state_lock = asyncio.Lock()
_state: Dict[str, Any] = {
    "running": False,
    "phase": "idle",
    "progress": 0,
    "message": "",
    "result": None,
    "error": "",
    "finished_at": None,
}
_task: Optional[asyncio.Task] = None


# --------------------------------------------------------------------------
# Pure helpers (unit-tested)
# --------------------------------------------------------------------------
def percentile(values: List[float], pct: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    k = (len(s) - 1) * pct / 100.0
    lo, hi = int(k), min(int(k) + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def latency_stats(samples: List[Optional[float]]) -> Dict[str, Any]:
    """samples: round-trip times in ms, None for a failed probe."""
    ok = [s for s in samples if s is not None]
    total = len(samples)
    loss = 100.0 * (total - len(ok)) / total if total else 100.0
    if len(ok) < 2:
        return {"count": total, "loss_pct": round(loss, 1), "min_ms": None, "avg_ms": None,
                "median_ms": None, "p95_ms": None, "max_ms": None, "jitter_ms": None, "stdev_ms": None}
    diffs = [abs(b - a) for a, b in zip(ok, ok[1:])]
    return {
        "count": total,
        "loss_pct": round(loss, 1),
        "min_ms": round(min(ok), 1),
        "avg_ms": round(statistics.fmean(ok), 1),
        "median_ms": round(statistics.median(ok), 1),
        "p95_ms": round(percentile(ok, 95), 1),
        "max_ms": round(max(ok), 1),
        "jitter_ms": round(statistics.fmean(diffs), 1),  # mean |RTT[n]-RTT[n-1]|
        "stdev_ms": round(statistics.pstdev(ok), 1),
    }


def throughput_stats(samples_mbps: List[float]) -> Dict[str, Any]:
    """samples_mbps: instantaneous rates measured after ramp-up."""
    if not samples_mbps:
        return {"avg_mbps": 0.0, "median_mbps": 0.0, "p10_mbps": 0.0, "peak_mbps": 0.0, "stability": 0.0}
    med = statistics.median(samples_mbps)
    p10 = percentile(samples_mbps, 10)
    return {
        "avg_mbps": round(statistics.fmean(samples_mbps), 1),
        "median_mbps": round(med, 1),
        "p10_mbps": round(p10, 1),  # rate sustained 90% of the time
        "peak_mbps": round(max(samples_mbps), 1),
        "stability": round(p10 / med, 2) if med > 0 else 0.0,  # 1.0 = perfectly steady
    }


def _level(value: Optional[float], good: float, warn: float, higher_is_better: bool = False) -> str:
    if value is None:
        return "bad"
    if higher_is_better:
        return "good" if value >= good else "warn" if value >= warn else "bad"
    return "good" if value <= good else "warn" if value <= warn else "bad"


def build_verdict(
    idle: Dict[str, Any],
    down: Dict[str, Any],
    up: Optional[Dict[str, Any]],
    loaded: Dict[str, Any],
    wifi: Optional[Dict[str, Any]],
    local: Optional[Dict[str, Any]] = None,
    iface_type: Optional[str] = None,
) -> Dict[str, Any]:
    """Grade the link. 'core' checks drive the grade; 'minor' ones (internet
    distance latency/jitter) barely matter for buffered streaming and only
    lower the grade when they are clearly bad."""
    checks: List[Dict[str, str]] = []

    def add(name: str, level: str, detail: str, weight: str = "core") -> None:
        checks.append({"name": name, "level": level, "detail": detail, "weight": weight})

    med = idle.get("median_ms")
    add("Internet latency", _level(med, 75, 150), f"{med} ms to speed-test server" if med is not None else "no response", "minor")
    jit = idle.get("jitter_ms")
    add("Internet jitter", _level(jit, 10, 30), f"{jit} ms average variation" if jit is not None else "n/a", "minor")
    loss = idle.get("loss_pct", 100.0)
    add("Packet loss", _level(loss, 0.0, 2.0), f"{loss}% of probes failed")
    if local and local.get("avg_ms") is not None:
        lat_good, lat_warn = (10, 25) if iface_type == "wifi" else (5, 20)  # Wi-Fi is inherently slower
        add("Router latency", _level(local["avg_ms"], lat_good, lat_warn), f"{local['avg_ms']} ms to {local['gateway']}")
        add("Router jitter", _level(local["jitter_ms"], 3, 10), f"{local['jitter_ms']} ms variation to router")
        add("Router packet loss", _level(local["loss_pct"], 0.0, 2.0), f"{local['loss_pct']}% lost to router")
    p10 = down.get("p10_mbps", 0.0)
    add("Sustained download", _level(p10, 40, 15, True), f"{p10} Mbps held 90% of the time")
    stab = down.get("stability", 0.0)
    add("Throughput stability", _level(stab, 0.6, 0.35, True), f"{int(stab * 100)}% steady")
    if loaded.get("median_ms") is not None and med is not None:
        bloat = round(max(0.0, loaded["median_ms"] - med), 1)
        add("Latency under load", _level(bloat, 50, 150), f"+{bloat} ms when the link is busy")
    if up is not None:
        add("Upload", _level(up.get("p10_mbps", 0.0), 5, 1, True), f"{up.get('median_mbps', 0)} Mbps median", "minor")
    if wifi and wifi.get("signal_dbm") is not None:
        add("Wi-Fi signal", _level(wifi["signal_dbm"], -67, -75, True), f"{wifi['signal_dbm']} dBm on {wifi['interface']}")

    core_bad = sum(1 for c in checks if c["level"] == "bad" and c["weight"] == "core")
    minor_bad = sum(1 for c in checks if c["level"] == "bad" and c["weight"] == "minor")
    core_warn = sum(1 for c in checks if c["level"] == "warn" and c["weight"] == "core")
    if core_bad:
        grade = "Poor"
    elif minor_bad or core_warn >= 2:
        grade = "Fair"
    elif core_warn == 1:
        grade = "Good"
    else:
        grade = "Excellent"

    by = {c["name"]: c["level"] for c in checks}
    formats = []
    realtime_risky = (
        loss > 2 or stab < 0.35
        or by.get("Router jitter") == "bad" or by.get("Router packet loss") == "bad"
    )
    for prof in AUDIO_PROFILES:
        needed = prof["mbps"] * HEADROOM
        if p10 >= needed and not realtime_risky:
            status = "ok"
        elif p10 >= prof["mbps"] * 1.5:
            status = "marginal"
        else:
            status = "fail"
        formats.append({"id": prof["id"], "label": prof["label"], "needs_mbps": prof["mbps"], "status": status})

    tips: List[str] = []
    if wifi and wifi.get("power_save") is True:
        tips.append("Wi-Fi power saving is ON, which causes latency spikes. Turn it off in Network > Wi-Fi Network Settings.")
    if by.get("Wi-Fi signal") in ("warn", "bad"):
        tips.append("Wi-Fi signal is weak. Move the Pi or access point closer, or use Ethernet.")
    local_bad = any(by.get(k, "good") != "good" for k in ("Router latency", "Router jitter", "Router packet loss"))
    if local_bad:
        if iface_type == "wifi":
            tips.append("Unstable link to your router: use wired Ethernet or move to a less congested Wi-Fi channel/5 GHz band.")
        else:
            tips.append("Unstable link to your router: check the Ethernet cable, switch or powerline adapter between the Pi and router.")
    if by.get("Packet loss") != "good":
        tips.append("Packets are being lost on the way to the internet. Check your router and ISP connection.")
    if by.get("Latency under load") in ("warn", "bad"):
        tips.append("Latency spikes when the link is busy (bufferbloat). Enable SQM/Smart Queue on your router.")
    if by.get("Sustained download") != "good" or by.get("Throughput stability") != "good":
        tips.append("Throughput is low or uneven. Check other devices using the connection and your ISP plan.")
    if not tips:
        tips.append("Network looks suitable for glitch-free high-resolution streaming.")

    summaries = {
        "Excellent": "Excellent: ready for glitch-free hi-res audio.",
        "Good": "Good: should stream hi-res audio reliably; one minor weakness noted.",
        "Fair": "Fair: lossless streaming may occasionally buffer or glitch.",
        "Poor": "Poor: expect dropouts or glitches with high-quality streams.",
    }
    return {"grade": grade, "summary": summaries[grade], "checks": checks, "formats": formats, "tips": tips}


# --------------------------------------------------------------------------
# Network interface selection
# --------------------------------------------------------------------------
def _is_wifi(name: str) -> bool:
    return os.path.isdir(f"/sys/class/net/{name}/wireless") or name.startswith(("wlan", "wl"))


def list_test_interfaces() -> Dict[str, Any]:
    """Connected interfaces (up, with an IPv4 address) usable for the test.

    Ethernet is listed first and is the default when connected.
    """
    items: List[Dict[str, Any]] = []
    try:
        addrs = psutil.net_if_addrs()
        stats = psutil.net_if_stats()
    except Exception:
        return {"interfaces": [], "default": None}
    for name, al in addrs.items():
        if name == "lo" or name.startswith(("docker", "veth", "br-", "virbr", "tun", "tap")):
            continue
        st = stats.get(name)
        if not st or not st.isup:
            continue
        ip = next((a.address for a in al if a.family == socket.AF_INET and not a.address.startswith("169.254.")), None)
        if not ip:
            continue
        wifi = _is_wifi(name)
        items.append({"name": name, "type": "wifi" if wifi else "ethernet", "ip": ip,
                      "link_mbps": st.speed or None})
    items.sort(key=lambda i: (i["type"] != "ethernet", i["name"]))
    return {"interfaces": items, "default": items[0]["name"] if items else None}


def _resolve_interface(requested: Optional[str]) -> Optional[Dict[str, Any]]:
    info = list_test_interfaces()
    if requested:
        for i in info["interfaces"]:
            if i["name"] == requested:
                return i
        raise ValueError(f"Interface '{requested}' is not connected.")
    return info["interfaces"][0] if info["interfaces"] else None


def _make_client(iface: Optional[Dict[str, Any]], **kwargs: Any) -> httpx.AsyncClient:
    """HTTP client whose traffic is pinned to the selected interface."""
    if iface:
        opts = []
        if hasattr(os, "geteuid") and os.geteuid() == 0 and hasattr(socket, "SO_BINDTODEVICE"):
            opts.append((socket.SOL_SOCKET, socket.SO_BINDTODEVICE, iface["name"].encode()))
        kwargs["transport"] = httpx.AsyncHTTPTransport(
            local_address=iface["ip"], socket_options=opts or None,
            limits=kwargs.pop("limits", None) or httpx.Limits(),
        )
    return httpx.AsyncClient(**kwargs)

# --------------------------------------------------------------------------
# Wi-Fi link quality (best effort)
# --------------------------------------------------------------------------
def get_wifi_link_info(only_iface: Optional[str] = None) -> Optional[Dict[str, Any]]:
    if not shutil.which("iw"):
        return None
    try:
        out = subprocess.run(["iw", "dev"], capture_output=True, text=True, timeout=3).stdout
        for iface in re.findall(r"Interface\s+(\S+)", out):
            if only_iface and iface != only_iface:
                continue
            link = subprocess.run(["iw", "dev", iface, "link"], capture_output=True, text=True, timeout=3).stdout
            if "Not connected" in link or not link.strip():
                continue
            sig = re.search(r"signal:\s*(-?\d+)\s*dBm", link)
            rate = re.search(r"tx bitrate:\s*([\d.]+)\s*MBit/s", link)
            ssid = re.search(r"SSID:\s*(.+)", link)
            ps = subprocess.run(["iw", "dev", iface, "get", "power_save"], capture_output=True, text=True, timeout=3).stdout
            ps_m = re.search(r"Power save:\s*(on|off)", ps, re.IGNORECASE)
            return {
                "interface": iface,
                "power_save": (ps_m.group(1).lower() == "on") if ps_m else None,
                "ssid": ssid.group(1).strip() if ssid else "",
                "signal_dbm": int(sig.group(1)) if sig else None,
                "link_mbps": float(rate.group(1)) if rate else None,
            }
    except Exception:
        logger.debug("Wi-Fi link query failed", exc_info=True)
    return None


# --------------------------------------------------------------------------
# Network measurement
# --------------------------------------------------------------------------
def _set(phase: str, progress: int, message: str) -> None:
    _state.update(phase=phase, progress=progress, message=message)


async def _tcp_rtt(target_ip: str, iface: Optional[Dict[str, Any]], port: int = 443) -> Optional[float]:
    """Pure network round-trip: time for a TCP handshake (no HTTP/server time)."""
    loop = asyncio.get_running_loop()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setblocking(False)
    try:
        if iface:
            if hasattr(os, "geteuid") and os.geteuid() == 0 and hasattr(socket, "SO_BINDTODEVICE"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, iface["name"].encode())
            sock.bind((iface["ip"], 0))
        t0 = time.perf_counter()
        await asyncio.wait_for(loop.sock_connect(sock, (target_ip, port)), timeout=4.0)
        return (time.perf_counter() - t0) * 1000.0
    except Exception:
        return None
    finally:
        sock.close()


async def _tcp_series(target_ip: str, iface: Optional[Dict[str, Any]], count: int, gap: float) -> List[Optional[float]]:
    out: List[Optional[float]] = []
    for _ in range(count):
        out.append(await _tcp_rtt(target_ip, iface))
        await asyncio.sleep(gap)
    return out


def get_gateway_ping(iface_name: str, count: int = 10) -> Optional[Dict[str, Any]]:
    """ICMP ping to the default gateway on the chosen interface (local-network quality)."""
    if not shutil.which("ping") or not shutil.which("ip"):
        return None
    try:
        route = subprocess.run(["ip", "-4", "route", "show", "default", "dev", iface_name],
                               capture_output=True, text=True, timeout=3).stdout
        m = re.search(r"default via (\S+)", route)
        if not m:
            return None
        gw = m.group(1)
        out = subprocess.run(["ping", "-c", str(count), "-i", "0.2", "-W", "1", "-I", iface_name, gw],
                             capture_output=True, text=True, timeout=count * 1.5 + 6).stdout
        loss = re.search(r"([\d.]+)% packet loss", out)
        rtt = re.search(r"=\s*([\d.]+)/([\d.]+)/([\d.]+)/([\d.]+)\s*ms", out)
        if not loss:
            return None
        res: Dict[str, Any] = {"gateway": gw, "loss_pct": float(loss.group(1)), "min_ms": None,
                               "avg_ms": None, "max_ms": None, "jitter_ms": None}
        if rtt:
            res.update(min_ms=float(rtt.group(1)), avg_ms=float(rtt.group(2)),
                       max_ms=float(rtt.group(3)), jitter_ms=float(rtt.group(4)))
        return res
    except Exception:
        logger.debug("Gateway ping failed", exc_info=True)
        return None


async def _run_load(
    kind: str, seconds: float, streams: int, target_ip: Optional[str], use_alt: bool,
    iface: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    counter = {"bytes": 0}
    stop_at = time.perf_counter() + seconds
    timeout = httpx.Timeout(15.0, read=15.0)
    limits = httpx.Limits(max_connections=streams + 1)
    chunk = os.urandom(65536)

    async def body(size: int):
        sent = 0
        while sent < size:
            n = min(len(chunk), size - sent)
            sent += n
            counter["bytes"] += n
            yield chunk[:n]

    async def worker(client: httpx.AsyncClient) -> None:
        while time.perf_counter() < stop_at:
            try:
                if kind == "down":
                    url = ALT_DOWNLOAD_URL if use_alt else f"{CF_BASE}/__down?bytes=25000000"
                    async with client.stream("GET", url) as r:
                        r.raise_for_status()
                        async for part in r.aiter_bytes(65536):
                            counter["bytes"] += len(part)
                            if time.perf_counter() >= stop_at:
                                return
                else:
                    size = 2_000_000
                    r = await client.post(
                        f"{CF_BASE}/__up",
                        content=body(size),
                        headers={"Content-Length": str(size), "Content-Type": "application/octet-stream"},
                    )
                    r.raise_for_status()
            except Exception:
                await asyncio.sleep(0.2)

    rates: List[float] = []
    loaded_pings: List[Optional[float]] = []

    async def pinger() -> None:
        while time.perf_counter() < stop_at:
            if not target_ip:
                return
            loaded_pings.append(await _tcp_rtt(target_ip, iface))
            await asyncio.sleep(0.3)

    async def sampler() -> None:
        start = time.perf_counter()
        last_t, last_b = start, 0
        while time.perf_counter() < stop_at:
            await asyncio.sleep(SAMPLE_INTERVAL)
            now = time.perf_counter()
            b = counter["bytes"]
            mbps = (b - last_b) * 8 / 1e6 / (now - last_t)
            if now - start >= RAMP_UP_SECONDS:
                rates.append(mbps)
            last_t, last_b = now, b
            frac = min(1.0, (now - start) / seconds)
            base, span = (20, 40) if kind == "down" else (65, 25)
            _set("download" if kind == "down" else "upload", int(base + span * frac),
                 f"{'Download' if kind == 'down' else 'Upload'}: {mbps:.0f} Mbps")

    async with _make_client(iface, timeout=timeout, limits=limits) as client:
        await asyncio.gather(sampler(), pinger(), *[worker(client) for _ in range(streams)])

    return {"throughput": throughput_stats(rates), "loaded": latency_stats(loaded_pings)}


def log_result_summary(result: Dict[str, Any]) -> None:
    """Write the test results to the program log (stored only if file logging is enabled)."""
    def f(v: Any, unit: str = "") -> str:
        return "n/a" if v is None else f"{v}{unit}"

    iface = result.get("interface") or {}
    lat, down, up = result["latency"], result["download"], result.get("upload")
    loaded, local, wifi, verdict = result["latency_under_load"], result.get("local"), result.get("wifi"), result["verdict"]
    parts = [
        f"interface={iface.get('name', 'default')} ({iface.get('type', '?')})",
        f"grade={verdict['grade']}",
        f"download={f(down['median_mbps'], ' Mbps')} (sustained {f(down['p10_mbps'], ' Mbps')}, stability {int(down['stability'] * 100)}%)",
        f"upload={f(up['median_mbps'], ' Mbps') if up else 'n/a'}",
        f"latency={f(lat['median_ms'], ' ms')} (min {f(lat['min_ms'])}, p95 {f(lat['p95_ms'])})",
        f"jitter={f(lat['jitter_ms'], ' ms')}",
        f"loss={f(lat['loss_pct'], '%')}",
        f"loaded_latency={f(loaded.get('median_ms'), ' ms')}",
    ]
    if local:
        parts.append(f"router={f(local.get('avg_ms'), ' ms')} jitter {f(local.get('jitter_ms'), ' ms')} loss {f(local.get('loss_pct'), '%')}")
    if wifi:
        ps = wifi.get("power_save")
        parts.append(f"wifi={f(wifi.get('signal_dbm'), ' dBm')} {f(wifi.get('link_mbps'), ' Mbps')} power_save={'on' if ps else 'off' if ps is not None else 'unknown'}")
    logger.info("Network test complete: %s", "; ".join(parts))
    for c in verdict["checks"]:
        if c["level"] != "good":
            logger.warning("Network test %s: %s - %s", c["level"].upper(), c["name"], c["detail"])
    for fmt in verdict["formats"]:
        if fmt["status"] != "ok":
            logger.warning("Network test: %s is %s for streaming", fmt["label"], fmt["status"])


async def _run_test(iface: Optional[Dict[str, Any]] = None) -> None:
    try:
        logger.info("Network test started on %s", iface["name"] if iface else "default route")
        _set("latency", 2, f"Measuring latency and jitter on {iface['name']}…" if iface else "Measuring latency and jitter…")
        try:
            target_ip: Optional[str] = await asyncio.to_thread(socket.gethostbyname, "speed.cloudflare.com")
        except OSError:
            target_ip = None
        idle_samples = await _tcp_series(target_ip, iface, IDLE_PROBES, 0.1) if target_ip else [None] * IDLE_PROBES
        idle = latency_stats(idle_samples)
        use_alt = idle["median_ms"] is None  # Cloudflare unreachable
        if use_alt:
            logger.warning("Cloudflare speed endpoint unreachable; using alternate download host")

        local = None
        if iface:
            _set("local", 12, "Pinging local router…")
            local = await asyncio.to_thread(get_gateway_ping, iface["name"])

        _set("download", 20, "Measuring download speed…")
        down_res = await _run_load("down", LOAD_SECONDS_DOWN, 4, target_ip, use_alt, iface)
        up_res = None
        if not use_alt:
            _set("upload", 65, "Measuring upload speed…")
            up_res = await _run_load("up", LOAD_SECONDS_UP, 3, target_ip, False, iface)

        if down_res["throughput"]["median_mbps"] <= 0 and idle["median_ms"] is None:
            raise RuntimeError("could not reach any speed-test server. Check the internet connection/DNS.")

        _set("analysis", 95, "Analysing results…")
        wifi = None
        if iface is None or iface["type"] == "wifi":
            wifi = await asyncio.to_thread(get_wifi_link_info, iface["name"] if iface else None)
        loaded = down_res["loaded"]
        verdict = build_verdict(idle, down_res["throughput"], up_res["throughput"] if up_res else None, loaded, wifi,
                                local, iface["type"] if iface else None)
        _state["result"] = {
            "server": "alternate download host" if use_alt else "Cloudflare (speed.cloudflare.com)",
            "interface": iface,
            "latency": idle,
            "download": down_res["throughput"],
            "upload": up_res["throughput"] if up_res else None,
            "latency_under_load": loaded,
            "local": local,
            "wifi": wifi,
            "verdict": verdict,
            "timestamp": time.time(),
        }
        _state["error"] = ""
        _set("done", 100, "Test complete.")
        log_result_summary(_state["result"])
    except Exception as exc:  # pragma: no cover - defensive
        logger.exception("Network test failed")
        _state["error"] = f"Speed test failed: {exc}"
        _set("error", 0, _state["error"])
    finally:
        _state["running"] = False
        _state["finished_at"] = time.time()


async def start_speed_test(interface: Optional[str] = None) -> Dict[str, Any]:
    global _task
    async with _state_lock:
        if _state["running"]:
            return {"ok": True, "already_running": True}
        try:
            iface = _resolve_interface(interface)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        _state.update(running=True, result=None, error="", finished_at=None)
        _set("latency", 1, "Starting…")
        _task = asyncio.create_task(_run_test(iface))
    return {"ok": True}


def get_speed_test_status() -> Dict[str, Any]:
    return dict(_state)
